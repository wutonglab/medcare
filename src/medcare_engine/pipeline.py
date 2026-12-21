"""Local-only DICOM audit and explicit, verified ingestion (supports DICOMDIR discs and raw study folders)."""
import argparse, base64, hashlib, json, os, urllib.request
from pathlib import Path
from collections import Counter

URL = "http://127.0.0.1:18042"
LOCAL = Path(os.environ.get("MEDCARE_PACS_PRIVATE", Path.home() / ".local/share/medcare-pacs"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("PACS redirect refused")


def api(path, data=None, accept="*/*"):
    conf = json.loads((LOCAL / "config.json").read_text())
    token = base64.b64encode(("local:" + conf["RegisteredUsers"]["local"]).encode()).decode()
    req = urllib.request.Request(URL + path, data, {
        "Authorization": "Basic " + token, "Accept": accept, **({"Content-Type": "application/dicom"} if data is not None else {})})
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=120) as r:
        return r.read()


def probe():
    from urllib.error import HTTPError
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(URL + "/system", timeout=3)
    except HTTPError as exc:
        if exc.code != 401:
            raise
    else:
        raise RuntimeError("Authentication missing")
    version = json.loads(api("/system"))["Version"]
    if not isinstance(json.loads(api("/dicom-web/studies?limit=1")), list):
        raise RuntimeError("QIDO unavailable")
    if b"<html" not in api("/ohif/").lower():
        raise RuntimeError("OHIF unavailable")
    print("Orthanc", version, "auth/QIDO/OHIF OK")


def _bval(ds):
    el = ds.get((0x0018, 0x9087)) or ds.get((0x0019, 0x100c))
    if el is None or el.value in (None, ""):
        return ""
    v = el.value[0] if isinstance(el.value, (list, tuple)) or type(el.value).__name__ == "MultiValue" else el.value
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else str(f)
    except (TypeError, ValueError):
        return ""


def scan(root, allow_unindexed=False):
    import numpy as np
    import pydicom
    from pydicom.fileset import FileSet
    from pydicom.pixels import iter_pixels
    root = Path(root).resolve(strict=True)
    if LOCAL.resolve().is_relative_to(root):
        raise ValueError("Separate the input and output directories")
    rows, issues, seen, people, positions = [], [], {}, set(), {}
    series_owner = {}
    discs = [d for d in sorted(root.iterdir()) if not d.name.startswith(".")]
    for disc in discs:
        if disc.is_symlink() or not disc.is_dir():
            issues.append("unexpected_root_entry")
            continue
        expected = {}
        refs, found, files = set(), set(), {}
        def fail(e):
            raise e
        for folder, dirs, names in os.walk(disc, onerror=fail):
            dirs[:] = [dn for dn in dirs if not dn.startswith(".")]
            for n in sorted(dirs + names):
                if n.startswith("."):
                    continue
                p = Path(folder) / n
                if p.is_symlink():
                    issues.append("symlink")
                elif p.is_file():
                    files[p.relative_to(disc).as_posix()] = p
        has_dicomdir = "DICOMDIR" in files
        if has_dicomdir or not allow_unindexed:
            try:
                if not has_dicomdir:
                    raise ValueError("missing DICOMDIR")
                directory = pydicom.dcmread(disc / "DICOMDIR")
                for record in directory.DirectoryRecordSequence:
                    if "ReferencedFileID" in record:
                        parts = record.ReferencedFileID
                        if isinstance(parts, str):
                            parts = [parts]
                        if not parts or any(v in ("", ".", "..") or "/" in v or "\\" in v for v in parts):
                            raise ValueError("unsafe reference")
                        name = "/".join(parts)
                        if name in refs:
                            raise ValueError("duplicate directory entry")
                        refs.add(name)
                if not refs or not refs.issubset(files) or any(p.is_symlink() for p in disc.rglob("*")):
                    raise ValueError("missing or unsafe references")
                for entry in FileSet(directory):
                    rel = Path(entry.path).resolve(strict=True).relative_to(disc).as_posix()
                    expected[rel] = (
                        str(entry.SOPInstanceUID), str(entry.SOPClassUID),
                        str(entry.TransferSyntaxUID), str(entry.StudyInstanceUID),
                        str(entry.SeriesInstanceUID), str(entry.PatientID))
                if set(expected) != refs:
                    raise ValueError("index count")
            except Exception as e:
                issues.append("directory_" + type(e).__name__)
        for name, path in sorted(files.items()):
            raw = path.read_bytes()
            row = dict(path=str(path.relative_to(root)), size=len(raw), sha256=digest(raw), kind="other")
            rows.append(row)
            if name == "DICOMDIR":
                row["kind"] = "index"
                continue
            is_candidate = (name in refs or name.upper().startswith("DICOM/") or
                            raw[128:132] == b"DICM" or path.suffix.lower() in (".dcm", ".ima"))
            if not is_candidate:
                continue
            try:
                ds = pydicom.dcmread(path)
                uid = str(ds.SOPInstanceUID)
                meta_uid = str(ds.file_meta.get("MediaStorageSOPInstanceUID", uid))
                meta_cls = str(ds.file_meta.get("MediaStorageSOPClassUID", ds.SOPClassUID))
                syntax = str(ds.file_meta.get("TransferSyntaxUID", pydicom.uid.ImplicitVRLittleEndian))
                if not uid or uid != meta_uid or str(ds.SOPClassUID) != meta_cls:
                    raise ValueError("UID mismatch")
                identity = (uid, str(ds.SOPClassUID), syntax,
                            str(ds.StudyInstanceUID), str(ds.SeriesInstanceUID), str(ds.PatientID))
                if name in expected and identity != expected[name]:
                    issues.append("index_mismatch")
                    row["index_mismatch"] = True
                if not all(pydicom.uid.UID(v).is_valid for v in identity[:5]):
                    raise ValueError("invalid UID")
                if series_owner.setdefault(identity[4], identity[3]) != identity[3]:
                    issues.append("series_multiple_studies")
                people.add((str(ds.PatientID), str(ds.get("PatientName", "")), str(ds.get("PatientBirthDate", "")), str(ds.get("IssuerOfPatientID", ""))))
                row.update(uid=uid, study=str(ds.StudyInstanceUID), series=str(ds.SeriesInstanceUID),
                           modality=str(ds.Modality), syntax=syntax,
                           description=str(ds.get("SeriesDescription", "")), frames=0)
                if not ds.PatientID or not row["study"] or not row["series"]:
                    raise ValueError("missing identity")
                if any(k in ds for k in ("PixelData", "FloatPixelData", "DoubleFloatPixelData")):
                    row["frames"] = sum(1 for _ in iter_pixels(ds))
                    if row["frames"] != int(ds.get("NumberOfFrames", 1)):
                        raise ValueError("frame count")
                elif "Image Storage" in ds.SOPClassUID.name or "Rows" in ds or "Columns" in ds:
                    raise ValueError("missing pixel data")
                if row["frames"] == 1 and "ImagePositionPatient" in ds and "ImageOrientationPatient" in ds:
                    a = np.array(ds.ImageOrientationPatient, float)
                    z = float(np.dot(np.cross(a[:3], a[3:]), ds.ImagePositionPatient))
                    key = (row["series"], tuple(a), str(ds.get("TemporalPositionIdentifier", "")), str(ds.get("EchoNumbers", "")), _bval(ds))
                    positions.setdefault(key, set()).add(round(z, 3))
                found.add(name)
                row["kind"] = "instance"
                if uid in seen:
                    row["kind"] = "duplicate" if seen[uid] == row["sha256"] else "conflict"
                    if row["kind"] == "conflict":
                        issues.append("uid_conflict")
                seen[uid] = row["sha256"]
            except Exception as e:
                row.update(kind="failed", error=type(e).__name__)
                issues.append("read_or_decode")
        if has_dicomdir or not allow_unindexed:
            for key, values in [("missing", refs - found), ("unindexed", found - refs)]:
                if values:
                    issues.append(key)
                    rows.append(dict(kind=key, disc=disc.name, paths=sorted(values)))
    if len(people) != 1 or not seen:
        issues.append("identity_or_empty")
    gaps = []
    for key, zs in positions.items():
        if len(zs) >= 4:
            steps = np.diff(sorted(zs))
            if max(steps) > 1.5 * np.median(steps):
                gaps.append(key[0])
    valid = [r for r in rows if r["kind"] == "instance"]
    summary = dict(discs=len(discs), files=sum("size" in r for r in rows),
        bytes=sum(r.get("size", 0) for r in rows), counts=dict(Counter(r["kind"] for r in rows)),
        studies=len({r["study"] for r in valid}), series=len({r["series"] for r in valid}),
        frames=sum(r["frames"] for r in valid), spacing_flags=len(gaps),
        mode="folder" if allow_unindexed else "dicomdir", errors=dict(Counter(issues)))
    inventory = {}
    for r in valid:
        group = inventory.setdefault(r["series"], dict(study=r["study"], modality=r["modality"],
            description=r["description"], instances=0, frames=0, spacing_review=r["series"] in gaps))
        group["instances"] += 1
        group["frames"] += r["frames"]
    per_disc = []
    for disc in discs:
        subset = [r for r in rows if r.get("path", "").startswith(disc.name + "/")]
        per_disc.append(dict(disc=disc.name, files=len(subset), bytes=sum(r["size"] for r in subset),
                             counts=dict(Counter(r["kind"] for r in subset))))
    summary["per_disc"] = per_disc
    return dict(summary=summary, series_inventory=inventory, rows=rows, spacing_review=gaps, identities=sorted(people))


def ingest(root, report, request=api):
    if report["summary"]["errors"]:
        raise ValueError("audit failed")
    for row in report["rows"]:
        if "sha256" in row:
            src = (root / row["path"]).resolve(strict=True)
            if not src.is_relative_to(root.resolve()) or digest(src.read_bytes()) != row["sha256"]:
                raise ValueError("preflight source mismatch")
    counts = Counter()
    for row in report["rows"]:
        if row["kind"] != "instance":
            continue
        path = (root / row["path"]).resolve(strict=True)
        if not path.is_relative_to(root.resolve()):
            raise ValueError("outside source")
        data = path.read_bytes()
        if digest(data) != row["sha256"]:
            raise ValueError("source changed")
        result = json.loads(request("/instances", data))
        if result["Status"] not in ("Success", "AlreadyStored"):
            raise RuntimeError("store failed")
        if digest(request("/instances/" + result["ID"] + "/file")) != row["sha256"]:
            raise RuntimeError("readback mismatch")
        counts[result["Status"]] += 1
    return dict(counts)


def reconcile(report, request=api):
    if report["summary"]["errors"]:
        raise ValueError("audit failed")
    wanted = {r["uid"]: r["sha256"] for r in report["rows"] if r["kind"] == "instance"}
    verified = set()
    for oid in json.loads(request("/instances")):
        base = "/instances/" + oid
        uid = json.loads(request(base))["MainDicomTags"]["SOPInstanceUID"]
        if uid not in wanted:
            continue
        if uid in verified or digest(request(base + "/file")) != wanted[uid]:
            raise RuntimeError("duplicate UID or byte mismatch")
        verified.add(uid)
    if len(verified) != len(wanted):
        raise RuntimeError("missing instances: " + str(len(wanted) - len(verified)))
    return {"verified": len(verified)}
