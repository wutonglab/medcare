"""Hospital standards interoperability: HL7 FHIR R4 Bundle ingestion (Patient/Observation/Medication/Procedure/DiagnosticReport)
and DICOMweb WADO-RS multipart/related unpacker with strict single-patient identity gating."""
import csv, io, json, os, re
from email import message_from_bytes
from email.policy import default as default_email_policy
from pathlib import Path
import pydicom
from . import clinical, sync


def _read_or_init_csv(path: Path, header: list[str]) -> list[list[str]]:
    if path.is_symlink():
        raise ValueError(f"symlink forbidden in patient records: {path}")
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    return rows[1:] if len(rows) > 1 else []


def _write_validated_csv(pdir: Path, rel: str, header: list[str], rows: list[list[str]]) -> None:
    from . import profiles as prof_mod
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    raw = buf.getvalue().encode("utf-8")
    sync.validate(rel, raw)
    dest = prof_mod.assert_no_symlinks_in_relpath(pdir, rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)


def _fhir_coding_display(concept: dict | None) -> str:
    if not isinstance(concept, dict):
        return ""
    if concept.get("text"):
        return str(concept["text"]).strip()
    for c in concept.get("coding") or []:
        if c.get("display"):
            return str(c["display"]).strip()
        if c.get("code"):
            return str(c["code"]).strip()
    return ""


def _split_iso_dt(iso_str: str) -> tuple[str, str]:
    s = (iso_str or "").strip()
    if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s):
        d = s[:10]
        m = re.search(r"T(\d{2}:\d{2}(?::\d{2})?)", s)
        return d, (m.group(1) if m else "")
    return "", ""


def _safe_study_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.strip()
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or len(name) > 128
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        or Path(name).parts != (name,)
    ):
        raise ValueError(f"invalid study_name {name!r}: must be a single safe directory basename")
    return name


def import_fhir_bundle(
    patient_dir: str | Path,
    bundle_or_path: dict | str | Path,
    source_label: str = "fhir-r4",
    profile: str | None = None,
) -> dict:
    """Deterministically import an HL7 FHIR R4 Bundle into a single-patient MedCare workspace."""
    from . import profiles as prof_mod
    repo_root = sync.patient_root(patient_dir)
    eff_prof, pdir = prof_mod.resolve_profile(repo_root, profile)
    sync.docs_on_disk(pdir)
    if isinstance(bundle_or_path, (str, Path)):
        bundle = json.loads(Path(bundle_or_path).read_text(encoding="utf-8"))
    else:
        bundle = dict(bundle_or_path)
    if bundle.get("resourceType") != "Bundle":
        raise ValueError("FHIR resourceType must be 'Bundle'")

    entries = [e.get("resource") for e in (bundle.get("entry") or []) if isinstance(e, dict) and isinstance(e.get("resource"), dict)]
    patients = [r for r in entries if r.get("resourceType") == "Patient"]
    pat_ids = {str(p.get("id") or "") for p in patients if p.get("id")}
    subj_refs = set()
    for r in entries:
        subj = r.get("subject") or r.get("patient")
        if isinstance(subj, dict) and subj.get("reference"):
            ref = str(subj["reference"]).split("/")[-1]
            if ref:
                subj_refs.add(ref)
    if len(pat_ids) > 1 or len(subj_refs) > 1 or (pat_ids and subj_refs and not subj_refs.issubset(pat_ids)):
        raise ValueError("multi-patient or mismatched subject references rejected by single-patient gate")

    lab_hdr = ["date", "sample_time", "specimen", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"]
    lab_rows = _read_or_init_csv(prof_mod.assert_no_symlinks_in_relpath(pdir, "records/labs/results.csv"), lab_hdr)
    seen_labs = {(r[0], r[1], r[2], clinical.canonical_test(r[4]) or r[4], r[6]) for r in lab_rows if len(r) >= 7}

    vitals_rows = _read_or_init_csv(prof_mod.assert_no_symlinks_in_relpath(pdir, "records/vitals_io.csv"), sync.VITALS_HEADER)
    meds_rows = _read_or_init_csv(prof_mod.assert_no_symlinks_in_relpath(pdir, "records/medications.csv"), sync.MED_HEADER)
    events_rows = _read_or_init_csv(prof_mod.assert_no_symlinks_in_relpath(pdir, "records/events.csv"), sync.EVENTS_HEADER)
    exams_rows = _read_or_init_csv(prof_mod.assert_no_symlinks_in_relpath(pdir, "records/exams.csv"), sync.EXAMS_HEADER)

    counts = {"labs": 0, "vitals": 0, "medications": 0, "events": 0, "exams": 0}

    for pat in patients:
        bdate = str(pat.get("birthDate") or "").strip()
        gender = str(pat.get("gender") or "").strip().lower()
        if gender in ("female", "male"):
            today_d = "2026-01-01"
            vitals_rows.append([today_d, "", "体征", "性别", "女" if gender == "female" else "男", "定性", "单次测量", source_label, "FHIR导入"])
            counts["vitals"] += 1
        if re.match(r"^\d{4}-\d{2}-\d{2}$", bdate):
            pass

    for res in entries:
        rtype = res.get("resourceType")
        rid = str(res.get("id") or "")
        if rtype == "Observation":
            d_str, t_str = _split_iso_dt(res.get("effectiveDateTime") or res.get("issued") or "")
            if not d_str:
                continue
            cats = " ".join(_fhir_coding_display(c).lower() for c in (res.get("category") or []))
            test_name = _fhir_coding_display(res.get("code"))
            if not test_name:
                continue
            vq = res.get("valueQuantity") or {}
            if "value" in vq:
                val_str = str(vq["value"])
                unit_str = str(vq.get("unit") or vq.get("code") or "定性").strip()
            elif res.get("valueString"):
                val_str = str(res["valueString"]).strip()
                unit_str = "定性"
            else:
                continue
            interp = " ".join(_fhir_coding_display(x).upper() for x in (res.get("interpretation") or []))
            if any(flag in interp for flag in ("H", "HH", "HIGH")) and "↑" not in val_str:
                val_str += "↑"
            elif any(flag in interp for flag in ("L", "LL", "LOW")) and "↓" not in val_str:
                val_str += "↓"

            if "vital" in cats or test_name in ("身高", "体重", "Body height", "Body weight", "Body Weight", "Body Height"):
                item_cn = "身高" if "height" in test_name.lower() else ("体重" if "weight" in test_name.lower() else test_name)
                vitals_rows.append([d_str, t_str, "体征", item_cn, val_str, unit_str, "单次测量", source_label, "FHIR导入"])
                counts["vitals"] += 1
            else:
                ref_str = ""
                rr_list = res.get("referenceRange") or []
                if rr_list and isinstance(rr_list[0], dict):
                    lo = (rr_list[0].get("low") or {}).get("value")
                    hi = (rr_list[0].get("high") or {}).get("value")
                    if lo is not None and hi is not None:
                        ref_str = f"{lo}-{hi}"
                    elif hi is not None:
                        ref_str = f"<{hi}"
                spec_str = _fhir_coding_display(res.get("specimen")) or ("引流液" if "drain" in test_name.lower() or "引流" in test_name else "血液")
                sig = (d_str, t_str, spec_str, clinical.canonical_test(test_name) or test_name, val_str)
                if sig not in seen_labs:
                    seen_labs.add(sig)
                    lab_rows.append([d_str, t_str, spec_str, "FHIR检验", test_name, unit_str, val_str, ref_str, "FHIR导入", source_label, rid])
                    counts["labs"] += 1

        elif rtype in ("MedicationStatement", "MedicationRequest"):
            med_name = _fhir_coding_display(res.get("medicationCodeableConcept"))
            if not med_name:
                continue
            status_raw = str(res.get("status") or "active").lower()
            st_cn = "在服" if status_raw in ("active", "intended") else "已停用"
            dosage_list = res.get("dosage") or res.get("dosageInstruction") or []
            dose_txt = str(dosage_list[0].get("text") or "") if dosage_list and isinstance(dosage_list[0], dict) else ""
            d_start, _ = _split_iso_dt((res.get("effectivePeriod") or {}).get("start") or res.get("authoredOn") or "")
            meds_rows.append([med_name, med_name, dose_txt or "医嘱剂量", "", "医嘱", d_start, "", st_cn, "", source_label, "FHIR导入"])
            counts["medications"] += 1

        elif rtype == "Procedure":
            d_str, t_str = _split_iso_dt(res.get("performedDateTime") or (res.get("performedPeriod") or {}).get("start") or "")
            title = _fhir_coding_display(res.get("code"))
            if d_str and title:
                events_rows.append([d_str, t_str, "临床操作/手术", title, "", source_label, "FHIR导入"])
                counts["events"] += 1

        elif rtype == "DiagnosticReport":
            d_str, _ = _split_iso_dt(res.get("effectiveDateTime") or res.get("issued") or "")
            ex_type = _fhir_coding_display(res.get("code"))
            concl = str(res.get("conclusion") or "").strip()
            if d_str and ex_type and concl:
                exams_rows.append([d_str, ex_type, "", concl, rid, "FHIR导入"])
                counts["exams"] += 1

    if counts["labs"]:
        _write_validated_csv(pdir, "records/labs/results.csv", lab_hdr, lab_rows)
    if counts["vitals"]:
        _write_validated_csv(pdir, "records/vitals_io.csv", sync.VITALS_HEADER, vitals_rows)
    if counts["medications"]:
        _write_validated_csv(pdir, "records/medications.csv", sync.MED_HEADER, meds_rows)
    if counts["events"]:
        _write_validated_csv(pdir, "records/events.csv", sync.EVENTS_HEADER, events_rows)
    if counts["exams"]:
        _write_validated_csv(pdir, "records/exams.csv", sync.EXAMS_HEADER, exams_rows)

    out = {"patient_dir": str(pdir), "imported": counts}
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def unpack_dicomweb_multipart(raw_bytes: bytes, content_type: str, out_study_dir: str | Path) -> dict:
    """Unpack a standard DICOMweb WADO-RS multipart/related response into out_study_dir with single-patient identity check."""
    if "multipart/related" not in (content_type or "").lower():
        raise ValueError("Content-Type must be multipart/related for DICOMweb WADO-RS")
    mime_blob = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_bytes
    msg = message_from_bytes(mime_blob, policy=default_email_policy)
    parts = [p.get_payload(decode=True) for p in msg.iter_parts() if p.get_payload(decode=True)]
    if not parts:
        raise ValueError("no binary DICOM parts found in multipart payload")

    raw_dest = Path(out_study_dir)
    if raw_dest.is_symlink() or raw_dest.parent.is_symlink():
        raise ValueError(f"symlink forbidden for DICOMweb output: {out_study_dir}")
    dest = raw_dest.resolve()
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    identities = set()
    saved = 0
    for idx, payload in enumerate(parts, 1):
        ds = pydicom.dcmread(io.BytesIO(payload), stop_before_pixels=True)
        pid = str(ds.get("PatientID") or "").strip()
        pname = str(ds.get("PatientName") or "").strip()
        identities.add((pid, pname))
        if len(identities) > 1:
            raise ValueError("mixed PatientID/PatientName inside DICOMweb stream rejected")
        out_f = dest / f"wado_{idx:05d}.dcm"
        if out_f.is_symlink():
            raise ValueError(f"symlink forbidden: {out_f}")
        out_f.write_bytes(payload)
        os.chmod(out_f, 0o600)
        saved += 1
    return {"study_dir": str(dest), "instances_saved": saved}


def import_nifti_volume(
    patient_dir: str | Path,
    nifti_path: str | Path,
    study_name: str = "imported_nifti",
    modality: str = "CT",
    patient_id: str = "LOCAL_CASE_01",
    study_date: str = "20260101",
    series_description: str = "Imported NIfTI 3D Stack",
    profile: str | None = None,
) -> dict:
    """Convert an external 3D `.nii` / `.nii.gz` scientific volume into physical-LPS-aligned Part-10 DICOM slices."""
    import numpy as np
    import SimpleITK as sitk
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, MRImageStorage, generate_uid
    from . import profiles as prof_mod

    repo_root = sync.patient_root(patient_dir)
    eff_prof, pdir = prof_mod.resolve_profile(repo_root, profile)
    safe_study = _safe_study_name(study_name)
    src = Path(nifti_path).resolve(strict=True)
    img = sitk.ReadImage(str(src))
    arr = sitk.GetArrayFromImage(img)  # [Z, Y, X]
    if arr.ndim != 3 or arr.shape[0] < 1:
        raise ValueError("3D NIfTI volume required")

    sp = img.GetSpacing()  # [dx, dy, dz]
    direction = np.array(img.GetDirection(), dtype=float).reshape(3, 3)
    row_cos = direction[:, 0].tolist()
    col_cos = direction[:, 1].tolist()
    orient = [round(float(v), 6) for v in (row_cos + col_cos)]

    dest = prof_mod.assert_no_symlinks_in_relpath(pdir, Path("raw") / safe_study)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    for_uid = generate_uid()
    sop_cls = CTImageStorage if modality.upper() == "CT" else MRImageStorage

    intercept = -1024.0 if modality.upper() == "CT" and float(arr.min()) < 0 else 0.0
    stored_all = np.clip(np.rint(arr.astype(float) - intercept), 0, 65535).astype(np.uint16)

    for iz in range(arr.shape[0]):
        pos_lps = img.TransformIndexToPhysicalPoint((0, 0, int(iz)))
        meta = FileMetaDataset()
        sop_uid = generate_uid()
        meta.MediaStorageSOPClassUID = sop_cls
        meta.MediaStorageSOPInstanceUID = sop_uid
        meta.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(dest / f"slice_{iz+1:04d}.dcm"), {}, file_meta=meta, preamble=b"\0" * 128)
        ds.SOPClassUID = sop_cls
        ds.SOPInstanceUID = sop_uid
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.FrameOfReferenceUID = for_uid
        ds.PatientID = patient_id
        ds.PatientName = patient_id
        ds.Modality = modality.upper()
        ds.StudyDate = study_date
        ds.SeriesNumber = "1"
        ds.InstanceNumber = str(iz + 1)
        ds.SeriesDescription = series_description
        ds.ImageType = ["DERIVED", "PRIMARY", "AXIAL"]
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.SamplesPerPixel = 1
        ds.Rows, ds.Columns = int(arr.shape[1]), int(arr.shape[2])
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PixelSpacing = [f"{float(sp[1]):.6f}", f"{float(sp[0]):.6f}"]
        ds.SliceThickness = f"{float(sp[2]):.6f}"
        ds.ImageOrientationPatient = [f"{v:.6f}" for v in orient]
        ds.ImagePositionPatient = [f"{float(v):.6f}" for v in pos_lps]
        if modality.upper() == "CT":
            ds.RescaleSlope = "1.0"
            ds.RescaleIntercept = f"{intercept:.1f}"
            ds.RescaleType = "HU"
        ds.PixelData = stored_all[iz].tobytes()
        out_f = dest / f"slice_{iz+1:04d}.dcm"
        ds.save_as(str(out_f), enforce_file_format=True)
        os.chmod(out_f, 0o600)

    out = {"study_dir": str(dest), "slices_written": int(arr.shape[0]), "modality": modality.upper(), "spacing_mm": list(sp)}
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out
