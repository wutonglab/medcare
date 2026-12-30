"""Client dispatcher for the optional MedCare GPU Plugin (local CUDA or remote stateless DGX Spark SSH worker)."""
import contextlib, gzip, hashlib, io, json, os, stat, subprocess, tarfile, tempfile
from pathlib import Path
import numpy as np
import SimpleITK as sitk
from medcare_engine import compute3d, evidence, intake_local, packs, profiles, site_config, sync, viewer
from . import worker


class GpuWorkerProtocolError(RuntimeError):
    """Raised when the remote GPU SSH transport or packet framing/JSON reply fails."""


def resolve_gpu_config(plugin_cfg: dict | None = None) -> dict:
    p = dict(plugin_cfg or {})
    return {
        "ssh": os.environ.get("MEDCARE_GPU_SSH", p.get("ssh", "")).strip(),
        "ssh_key": os.environ.get("MEDCARE_GPU_SSH_KEY", p.get("ssh_key", "")).strip(),
        "known_hosts": os.environ.get("MEDCARE_GPU_KNOWN_HOSTS", p.get("known_hosts", "")).strip(),
        "ssh_port": str(os.environ.get("MEDCARE_GPU_SSH_PORT", p.get("ssh_port", ""))).strip(),
        "remote_cmd": os.environ.get("MEDCARE_GPU_REMOTE_CMD", p.get("remote_cmd", "")).strip(),
    }


def _ssh_call(gcfg: dict, header: dict, payload: bytes = b"", timeout: int = 600) -> tuple[dict, bytes]:
    target = gcfg["ssh"]
    if not target:
        raise RuntimeError("GPU SSH endpoint not configured")
    cmd = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10"]
    if gcfg["ssh_key"]:
        cmd.extend(["-i", gcfg["ssh_key"], "-o", "IdentitiesOnly=yes"])
    if gcfg["known_hosts"]:
        cmd.extend(["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={gcfg['known_hosts']}"])
    if gcfg["ssh_port"]:
        cmd.extend(["-p", gcfg["ssh_port"]])
    cmd.append(target)
    if gcfg["remote_cmd"]:
        cmd.append(gcfg["remote_cmd"])

    in_buf = io.BytesIO()
    worker.write_packet(in_buf, header, payload)
    try:
        proc = subprocess.run(cmd, input=in_buf.getvalue(), capture_output=True, timeout=timeout, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GpuWorkerProtocolError(
            packs._sanitize_and_truncate(f"GPU worker SSH transport error: {exc}", limit=300, tail=False)
        ) from None

    raw_stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    clean_stderr = packs._sanitize_and_truncate(raw_stderr, limit=300, tail=True)
    if not proc.stdout:
        raise GpuWorkerProtocolError(f"GPU worker SSH failed (exit {proc.returncode}): {clean_stderr}")
    try:
        meta, out_pay = worker.read_packet(io.BytesIO(proc.stdout))
        if not isinstance(meta, dict):
            raise ValueError("packet header JSON must be an object")
    except Exception as exc:
        pkt_err = packs._sanitize_and_truncate(str(exc), limit=200, tail=False)
        detail = f"{pkt_err} | stderr: {clean_stderr}" if clean_stderr else pkt_err
        raise GpuWorkerProtocolError(f"GPU worker protocol error (exit {proc.returncode}): {detail}") from None

    if not meta.get("ok"):
        raw_rem_err = str(meta.get("error") or "remote GPU worker error")
        raise RuntimeError(packs._sanitize_and_truncate(raw_rem_err, limit=400, tail=False))
    return packs._sanitize_obj(meta), out_pay


def status(plugin_cfg: dict | None = None) -> dict:
    gcfg = resolve_gpu_config(plugin_cfg)
    if gcfg["ssh"]:
        meta, _ = _ssh_call(gcfg, {"action": "ping"}, b"", timeout=20)
        return dict(plugin="gpu", mode="remote_ssh", target=gcfg["ssh"], **meta)
    local = worker.probe_gpu()
    return dict(plugin="gpu", mode="local", **local)


def _require_worker_noncommercial_ready(gcfg: dict, action: str) -> None:
    if gcfg["ssh"]:
        meta, _ = _ssh_call(gcfg, {"action": "ping"}, b"", timeout=20)
        if not meta.get("noncommercial_runtime_enabled"):
            raise PermissionError(
                f"Non-commercial action {action!r} blocked: remote GPU worker has MEDCARE_ALLOW_NONCOMMERCIAL disabled"
            )
    elif not worker.is_worker_noncommercial_enabled():
        raise PermissionError(
            f"Non-commercial action {action!r} blocked: set MEDCARE_ALLOW_NONCOMMERCIAL=1 on GPU worker to permit non-commercial weights or cached masks"
        )


def _resolve_inbox_dir(active_profile: str | None = None) -> Path:
    ctx = packs.resolve_runtime_context(active_profile, need_inbox=True)
    return ctx["inbox_dir"]


def segment_organs(
    token: str,
    series: str,
    task: str = "total",
    roi_subset: list[str] | None = None,
    fast: bool = False,
    query_point: list[float] | None = None,
    plugin_cfg: dict | None = None,
) -> dict:
    if task not in worker.ALLOWED_TASKS:
        raise ValueError(f"task must be one of {sorted(worker.ALLOWED_TASKS)}")
    worker.validate_totalseg_options(task, fast=fast, roi_subset=roi_subset)
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["order"] != "spatial" or g["spacing_review"] or len(g["rows"]) < 3:
        raise ValueError("verified 3D spatial stack (>=3 slices) required")

    q_lps = None
    if query_point is not None:
        if len(query_point) != 3:
            raise ValueError("query_point must be [slice_number, x, y]")
        qnum, qx, qy = int(query_point[0]), float(query_point[1]), float(query_point[2])
        if not 1 <= qnum <= len(g["rows"]):
            raise ValueError("query_point slice out of range")
        rq = g["rows"][qnum - 1]
        oq, aq, bq = evidence.geometry(g, rq)
        q_lps = oq + aq * qx + bq * qy

    cache_key = f"{series}_{task}" + ("_fast" if fast else "")
    cache_dir = viewer.home() / "totalseg" / token / cache_key
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    full_img, is_hu = compute3d.build_sitk_volume(db, g, 0, len(g["rows"]))

    existing_masks = sorted(cache_dir.glob("*.nii.gz"))
    full_done = (cache_dir / ".complete").is_file() or len(existing_masks) >= 50
    backend_used = "cached"
    gcfg = resolve_gpu_config(plugin_cfg)

    if not existing_masks or (roi_subset and not full_done and not all((cache_dir / f"{r}.nii.gz").is_file() for r in roi_subset)):
        with tempfile.TemporaryDirectory() as tmp:
            anon_nii = Path(tmp) / "anon.nii.gz"
            sitk.WriteImage(full_img, str(anon_nii), useCompression=True)
            nii_bytes = anon_nii.read_bytes()

        if gcfg["ssh"]:
            _meta, tar_bytes = _ssh_call(
                gcfg,
                {"action": "totalseg", "task": task, "fast": fast, "roi_subset": roi_subset, "device": "gpu"},
                nii_bytes,
            )
            backend_used = "remote_dgx_spark_gpu"
        else:
            local_info = worker.probe_gpu()
            if not local_info["totalsegmentator_installed"]:
                raise RuntimeError(
                    "GPU plugin enabled, but neither remote GPU SSH worker nor local TotalSegmentator is installed. "
                    "Configure gpu ssh endpoint via `medcare plugin enable <dir> gpu --gpu-ssh ...`."
                )
            dev = "gpu" if local_info["cuda_available"] else "cpu"
            _meta, tar_bytes = worker.run_totalseg_local(nii_bytes, task=task, fast=fast, roi_subset=roi_subset, device=dev)
            backend_used = f"local_{dev}"

        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile() and member.name.endswith(".nii.gz") and "/" not in member.name and not member.name.startswith("."):
                    (cache_dir / member.name).write_bytes(tf.extractfile(member).read())
        if not roi_subset:
            (cache_dir / ".complete").write_text("ok\n", encoding="utf-8")
        existing_masks = sorted(cache_dir.glob("*.nii.gz"))

    vol_arr = sitk.GetArrayViewFromImage(full_img)
    sp = full_img.GetSpacing()
    vox_vol_ml = float(sp[0] * sp[1] * sp[2]) / 1000.0

    structures = []
    for mp in existing_masks:
        name = mp.name[:-7]
        if roi_subset and name not in roi_subset:
            continue
        m_img = sitk.ReadImage(str(mp))
        m_arr = sitk.GetArrayViewFromImage(m_img) > 0
        cnt = int(m_arr.sum())
        if cnt == 0:
            continue
        vals = vol_arr[m_arr]
        entry = dict(
            structure=name,
            voxels=cnt,
            volume_ml=round(cnt * vox_vol_ml, 2),
            mean_intensity=round(float(vals.mean()), 2),
            median_intensity=round(float(np.median(vals)), 2),
        )
        if q_lps is not None:
            q_cidx = m_img.TransformPhysicalPointToContinuousIndex(q_lps.tolist())
            qx, qy, qz = float(q_cidx[0]), float(q_cidx[1]), float(q_cidx[2])
            sz = m_img.GetSize()
            qi = (int(round(qx)), int(round(qy)), int(round(qz)))
            if all(0 <= qi[k] < sz[k] for k in range(3)) and m_arr[qi[2], qi[1], qi[0]]:
                entry["distance_to_query_point_mm"] = 0.0
            else:
                zz, yy, xx = np.nonzero(m_arr)
                d2 = ((xx - qx) * sp[0]) ** 2 + ((yy - qy) * sp[1]) ** 2 + ((zz - qz) * sp[2]) ** 2
                entry["distance_to_query_point_mm"] = round(float(np.sqrt(d2.min())), 2)
        structures.append(entry)

    structures.sort(key=lambda x: x["volume_ml"], reverse=True)
    flr_summary = None
    if task in ("liver_segments", "liver_segments_mr") and structures:
        by_s = {s["structure"]: s["volume_ml"] for s in structures}
        tlv = sum(by_s.values())
        if tlv > 0:
            s23 = sum(v for k, v in by_s.items() if any(tag in k for tag in ("_2", "_3", "II", "III")) and "VIII" not in k and "VII" not in k and "IV" not in k)
            s14 = sum(v for k, v in by_s.items() if any(tag in k for tag in ("_1", "_2", "_3", "_4")))
            flr_summary = dict(
                total_segmented_liver_ml=round(tlv, 1),
                left_lateral_S2_S3_ml=round(s23, 1),
                left_lateral_flr_pct=round(s23 / tlv * 100.0, 1),
                left_lobe_S1_S4_ml=round(s14, 1),
                left_lobe_flr_pct=round(s14 / tlv * 100.0, 1),
            )

    return dict(
        token=token,
        series=series,
        plugin="gpu",
        backend=backend_used,
        task=task,
        unit="HU" if is_hu else "modality_lut",
        segmented_structures_count=len(structures),
        couinaud_flr_summary=flr_summary,
        structures=structures,
        warning="Automated TotalSegmentator 3D deep-learning masks; confirm surgical resection planes with attending team.",
    )


def ocr_inbox_image(relpath: str, plugin_cfg: dict | None = None) -> dict:
    ctx = packs.resolve_runtime_context(need_inbox=True)
    st_dir = ctx["state_dir"]
    inbox = ctx["inbox_dir"]
    target = profiles.assert_no_symlinks_in_relpath(inbox, relpath)
    if not target.is_file():
        raise ValueError("image must reside inside <patient_dir>/inbox/")
    raw = target.read_bytes()
    gcfg = resolve_gpu_config(plugin_cfg)
    if gcfg["ssh"]:
        meta, _ = _ssh_call(gcfg, {"action": "ocr", "suffix": target.suffix.lower()}, raw, timeout=120)
        backend = "remote_dgx_spark_gpu"
    else:
        meta, _ = worker.run_ocr_local(raw, suffix=target.suffix.lower())
        backend = "local"
    text = meta.get("text", "")
    row_boxes = meta.get("row_boxes") or []
    cands = intake_local.extract_candidate_lab_rows(text)
    verify_info = None
    if row_boxes:
        import hashlib
        sha16 = hashlib.sha256(raw).hexdigest()[:16]
        verify_html = st_dir / "drafts" / f"{sha16}-{target.stem}-verify.html"
        verify_info = intake_local.build_visual_verification_html(raw, row_boxes, verify_html, source_relpath=relpath)
    return dict(
        plugin="gpu",
        backend=backend,
        source_relpath=relpath,
        lines_count=meta.get("lines_count", 0),
        candidate_lab_rows_count=len(cands),
        candidate_lab_rows=cands,
        visual_verification=verify_info,
        extracted_text=text,
        warning="Verify patient identity, sampling timestamps, units and reference ranges against original slip before adding to records/.",
    )


def run_specialist_model(
    token: str,
    series: str,
    model_type: str = "monai_pancreas_tumor",
    number: int = 1,
    bbox: list[int] | None = None,
    plugin_cfg: dict | None = None,
) -> dict:
    """Dispatch open-source specialist models:
      - 'monai_pancreas_tumor' (Apache-2.0 3D DiNTS: separates pancreatic_tumor vs pancreas_parenchyma on CT)
      - 'xray_18_pathologies' (Apache-2.0 TorchXRayVision DenseNet-121: 18 chest X-ray pathology probabilities)
      - 'box_guided_2d' (Apache-2.0 OpenCV GrabCut universal bounding-box segmentation across US/MR/CT/XR)
    """
    mtype = model_type.strip().lower()
    gcfg = resolve_gpu_config(plugin_cfg)
    if mtype == "nnunet_panorama":
        ctx = packs.resolve_runtime_context(need_inbox=False)
        packs.require_state_noncommercial_opt_in(
            ctx["state_dir"], "hepatobiliary-gpu", expected_profile=ctx["profile"], strict_profile=True
        )
        _require_worker_noncommercial_ready(gcfg, mtype)
    db = evidence.index(token)
    g = db["catalog"][series]

    if mtype in ("monai_pancreas_tumor", "nnunet_panorama", "nnunet_panther_mr"):
        is_nc = mtype == "nnunet_panorama"
        req_mod = "MR" if mtype == "nnunet_panther_mr" else "CT"
        if g["modality"] != req_mod or g["order"] != "spatial" or len(g["rows"]) < 16:
            raise ValueError(f"{mtype} requires a 3D spatial {req_mod} series (>=16 slices)")
        cache_tag = {"monai_pancreas_tumor": "monai_pancreas", "nnunet_panorama": "panorama_resenc", "nnunet_panther_mr": "panther_mr"}[mtype]
        cache_dir = viewer.home() / "totalseg" / token / f"{series}_{cache_tag}"
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        saved_dir = viewer.home() / "saved_masks" / token
        saved_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        full_img, is_hu = compute3d.build_sitk_volume(db, g, 0, len(g["rows"]))

        if not (cache_dir / ".complete").is_file():
            with tempfile.TemporaryDirectory() as tmp:
                anon_nii = Path(tmp) / "anon_vol.nii.gz"
                sitk.WriteImage(full_img, str(anon_nii), useCompression=True)
                nii_bytes = anon_nii.read_bytes()
            if gcfg["ssh"]:
                req_hdr = {"action": mtype, "device": "gpu"}
                if is_nc:
                    req_hdr["allow_noncommercial"] = True
                meta, tar_bytes = _ssh_call(gcfg, req_hdr, nii_bytes, timeout=600)
                backend = "remote_dgx_spark_gpu"
            else:
                local_info = worker.probe_gpu()
                dev = "gpu" if local_info["cuda_available"] else "cpu"
                if mtype == "nnunet_panorama":
                    meta, tar_bytes = worker.run_nnunet_panorama_local(nii_bytes, device=dev, allow_noncommercial=True)
                elif mtype == "monai_pancreas_tumor":
                    meta, tar_bytes = worker.run_monai_pancreas_tumor_local(nii_bytes, device=dev)
                else:
                    meta, tar_bytes = worker.run_nnunet_panther_mr_local(nii_bytes, device=dev)
                backend = f"local_{dev}"
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile() and member.name.endswith(".nii.gz") and "/" not in member.name:
                        raw_m = tf.extractfile(member).read()
                        (cache_dir / member.name).write_bytes(raw_m)
                        (saved_dir / member.name).write_bytes(raw_m)
            (cache_dir / ".complete").write_text("ok\n", encoding="utf-8")
        else:
            backend = "cached"

        vol_arr = sitk.GetArrayFromImage(full_img)
        sp = full_img.GetSpacing()
        vox_ml = float(sp[0] * sp[1] * sp[2]) / 1000.0
        out_structs = []
        for mp in sorted(cache_dir.glob("*.nii.gz")):
            m_im = sitk.ReadImage(str(mp))
            m_arr = sitk.GetArrayFromImage(m_im) > 0
            cnt = int(m_arr.sum())
            if cnt == 0:
                continue
            zz, _, _ = np.nonzero(m_arr)
            vals = vol_arr[m_arr]
            out_structs.append(dict(
                structure=mp.name[:-7],
                voxels=cnt,
                volume_ml=round(cnt * vox_ml, 2),
                slice_span_1based=[int(zz.min()) + 1, int(zz.max()) + 1],
                mean_intensity=round(float(vals.mean()), 1),
                median_intensity=round(float(np.median(vals)), 1),
                unit="HU" if is_hu else "mr_signal",
            ))
        lic_map = {
            "monai_pancreas_tumor": "Apache-2.0",
            "nnunet_panorama": "CC-BY-NC-SA-4.0 (research/personal non-commercial)",
            "nnunet_panther_mr": "CC-BY-4.0 (DKFZ PANTHER Task 1 single-fold release)",
        }
        id_map = {
            "monai_pancreas_tumor": "monai_pancreas_ct_dints_v0.5.2",
            "nnunet_panorama": "nnUNet_PANORAMA_ResEncUNetL_fold_all",
            "nnunet_panther_mr": "nnUNet_PANTHER_Task1_T1CE_MRI_ResEncUNetL_fold_0",
        }
        return dict(
            token=token, series=series, model=id_map[mtype],
            spdx_license=lic_map[mtype], backend=backend, structures=out_structs,
            saved_mask_names=[s["structure"] for s in out_structs],
            warning="Automated 3D deep-learning CT/MRI pancreas/PDAC/duct/vessel segmentation; combine with ensemble_uncertainty_3d and confirm surgical planes with attending team.",
        )

    if mtype == "xray_18_pathologies":
        _, png_bytes = viewer.view(token, series, number, 1)
        if gcfg["ssh"]:
            meta, _ = _ssh_call(gcfg, {"action": "xray_18"}, png_bytes, timeout=120)
            backend = "remote_dgx_spark_gpu"
        else:
            meta, _ = worker.run_xray_18_local(png_bytes)
            backend = "local"
        return dict(
            token=token, series=series, number=number, model=meta["model"],
            spdx_license=meta["license"], backend=backend,
            top_findings=meta["scores"][:8], all_scores=meta["scores"],
            warning="Research chest radiograph screening probabilities (TorchXRayVision); not calibrated as standalone clinical diagnosis.",
        )

    if mtype == "box_guided_2d":
        import cv2
        from PIL import Image
        if not bbox or len(bbox) != 4:
            raise ValueError("bbox=[x, y, w, h] required for box_guided_2d")
        fmeta, png_bytes = viewer.view(token, series, number, 1)
        rgb = np.array(Image.open(io.BytesIO(png_bytes)).convert("RGB"))
        H, W = rgb.shape[:2]
        x, y, bw, bh = [int(v) for v in bbox]
        if min(bw, bh) < 4 or x < 0 or y < 0 or x + bw > W or y + bh > H:
            raise ValueError("invalid bbox for frame dimensions")
        mask = np.zeros((H, W), np.uint8)
        bgd = np.zeros((1, 65), np.float64)
        fgd = np.zeros((1, 65), np.float64)
        cv2.grabCut(rgb, mask, (x, y, bw, bh), bgd, fgd, 5, cv2.GC_INIT_WITH_RECT)
        fg = (mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD)
        px_cnt = int(fg.sum())
        sp2 = fmeta["frames"][0].get("spacing_mm") or []
        area_mm2 = round(px_cnt * float(sp2[0]) * float(sp2[1]), 2) if len(sp2) == 2 else None
        return dict(
            token=token, series=series, number=number, model="opencv_grabcut_2d",
            spdx_license="Apache-2.0", bbox=bbox, segmented_pixels=px_cnt,
            segmented_area_mm2=area_mm2,
            warning="2D bounding-box interactive foreground extraction; verify contour visually.",
        )

    raise ValueError("model_type must be 'nnunet_panorama', 'nnunet_panther_mr', 'monai_pancreas_tumor', 'xray_18_pathologies', or 'box_guided_2d'")


def merlin_3d_findings(
    token: str,
    series: str,
    custom_findings: list[str] | None = None,
    plugin_cfg: dict | None = None,
) -> dict:
    """Run Stanford Merlin (Nature 2026, MIT License) 3D Abdominal CT Foundation VLM whole-volume zero-shot second-reader screening."""
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["modality"] != "CT" or g["order"] != "spatial" or len(g["rows"]) < 16:
        raise ValueError("Merlin 3D VLM requires a verified 3D spatial CT series (>=16 slices)")
    full_img, _ = compute3d.build_sitk_volume(db, g, 0, len(g["rows"]))
    with tempfile.TemporaryDirectory() as tmp:
        anon_nii = Path(tmp) / "anon_ct.nii.gz"
        sitk.WriteImage(full_img, str(anon_nii), useCompression=True)
        nii_bytes = anon_nii.read_bytes()

    gcfg = resolve_gpu_config(plugin_cfg)
    if gcfg["ssh"]:
        meta, _ = _ssh_call(gcfg, {"action": "merlin_3d", "custom_findings": custom_findings}, nii_bytes, timeout=300)
        backend = "remote_dgx_spark_gpu"
    else:
        meta, _ = worker.run_merlin_3d_local(nii_bytes, custom_findings=custom_findings)
        backend = "local"

    findings = meta["findings"]
    elevated = [f for f in findings if f["contrastive_probability"] >= 0.55]
    return dict(
        token=token,
        series=series,
        model=meta["model"],
        spdx_license=meta["license"],
        backend=backend,
        elevated_findings_count=len(elevated),
        elevated_findings=elevated,
        all_screened_findings=findings,
        warning="Zero-shot 3D Vision-Language contrastive probabilities (Stanford Merlin, Nature 2026) act as a whole-volume second-reader checklist; verify every flagged finding on thin-slice native images.",
    )


def vlm_dual_intake(relpath: str, plugin_cfg: dict | None = None) -> dict:
    """Dual-channel consensus document reader: reconciles Channel A (RapidOCR) against Channel B (Qwen2.5-VL-3B-Instruct Qwen Research License)."""
    from medcare_engine import clinical
    gcfg = resolve_gpu_config(plugin_cfg)
    ctx = packs.resolve_runtime_context(need_inbox=True)
    packs.require_state_noncommercial_opt_in(
        ctx["state_dir"], "hepatobiliary-gpu", expected_profile=ctx["profile"], strict_profile=True
    )
    _require_worker_noncommercial_ready(gcfg, "vlm_dual_ocr")
    inbox = ctx["inbox_dir"]
    target = profiles.assert_no_symlinks_in_relpath(inbox, relpath)
    if not target.is_file():
        raise ValueError("image must reside inside <patient_dir>/inbox/")
    raw = target.read_bytes()
    if gcfg["ssh"]:
        meta, _ = _ssh_call(
            gcfg,
            {"action": "vlm_dual_ocr", "suffix": target.suffix.lower(), "allow_noncommercial": True},
            raw,
            timeout=180,
        )
        backend = "remote_dgx_spark_gpu"
    else:
        meta, _ = worker.run_vlm_dual_ocr_local(raw, suffix=target.suffix.lower(), allow_noncommercial=True)
        backend = "local"

    ch_a_text = (meta.get("channel_a_rapidocr") or {}).get("text", "")
    ch_a_rows = intake_local.extract_candidate_lab_rows(ch_a_text)
    ch_b_parsed = (meta.get("channel_b_vlm") or {}).get("parsed") or {}
    ch_b_labs = ch_b_parsed.get("labs") or []

    b_by_canon = {}
    for item in ch_b_labs:
        if isinstance(item, dict) and item.get("test"):
            c_key = clinical.canonical_test(str(item["test"])) or str(item["test"]).strip().lower()
            b_by_canon[c_key] = item

    consensus_rows = []
    discrepancies = 0
    for r_a in ch_a_rows:
        c_key = clinical.canonical_test(r_a["test"]) or r_a["test"].strip().lower()
        r_b = b_by_canon.get(c_key)
        pv_a = clinical.parse_lab_value(r_a["result_as_recorded"])["value"]
        pv_b = clinical.parse_lab_value(str(r_b.get("value", "")))["value"] if r_b else None
        if r_b is None:
            status_tag = "SINGLE_CHANNEL_OCR_ONLY"
            discrepancies += 1
        elif pv_a is not None and pv_b is not None and abs(pv_a - pv_b) <= 1e-4:
            status_tag = "DUAL_CHANNEL_AGREED"
        elif str(r_a["result_as_recorded"]).strip("↑↓ ") == str(r_b.get("value", "")).strip("↑↓ "):
            status_tag = "DUAL_CHANNEL_AGREED"
        else:
            status_tag = "DISCREPANCY_NEEDS_HUMAN_CHECK"
            discrepancies += 1
        consensus_rows.append(dict(
            test=r_a["test"],
            ocr_value=r_a["result_as_recorded"],
            vlm_value=(r_b.get("value") if r_b else None),
            unit=r_a["unit"],
            consensus_status=status_tag,
        ))

    return dict(
        source_relpath=relpath,
        backend=backend,
        vlm_document_type=ch_b_parsed.get("document_type"),
        vlm_key_findings=ch_b_parsed.get("key_findings"),
        total_compared=len(consensus_rows),
        agreed_count=sum(1 for x in consensus_rows if x["consensus_status"] == "DUAL_CHANNEL_AGREED"),
        discrepancies_flagged=discrepancies,
        consensus_rows=consensus_rows,
        vlm_all_extracted_labs=ch_b_labs,
        warning="Dual-channel OCR + VLM cross-verification; any DISCREPANCY_NEEDS_HUMAN_CHECK row must be verified on 1:1 original image strip.",
    )


_IMPLEMENTED_GPU_SUBPROCESS_ACTIONS = frozenset({"cli_totalspineseg", "cli_nnunet_predict"})

_OFFLINE_SITECUSTOMIZE = r"""
import errno, socket
_orig_sock = socket.socket
class _BlockedInetSocket(_orig_sock):
    def connect(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError(errno.ENETUNREACH, "MedCare offline GPU subprocess forbids outbound network access")
        return super().connect(*a, **kw)
    def connect_ex(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            return errno.ENETUNREACH
        return super().connect_ex(*a, **kw)
socket.socket = _BlockedInetSocket
socket.create_connection = lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.ENETUNREACH, "offline network disabled"))
"""

_GPU_SUBPROCESS_ADAPTER_SCRIPT = r"""
import base64, errno, importlib.util, io, json, os, shutil, socket, subprocess, sys, tarfile, tempfile
from pathlib import Path

_orig_sock = socket.socket
class _BlockedInetSocket(_orig_sock):
    def connect(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError(errno.ENETUNREACH, "MedCare offline GPU subprocess forbids outbound network access")
        return super().connect(*a, **kw)
    def connect_ex(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            return errno.ENETUNREACH
        return super().connect_ex(*a, **kw)
socket.socket = _BlockedInetSocket

req = json.loads(sys.stdin.read())
cli_bin = req.get("cli_binary") or ""
mods = req.get("runtime_modules") or []
missing = []
if cli_bin and shutil.which(cli_bin) is None:
    missing.append(cli_bin)
for m in mods:
    if importlib.util.find_spec(m) is None:
        missing.append(m)
if importlib.util.find_spec("torch") is None:
    missing.append("torch")
if missing:
    sys.stdout.write(json.dumps({
        "ok": False,
        "reason": "missing_runtime",
        "missing_runtime": missing,
        "worker_pid": os.getpid(),
    }))
    sys.exit(3)

import torch
if not torch.cuda.is_available():
    sys.stdout.write(json.dumps({
        "ok": False,
        "reason": "missing_cuda",
        "missing_runtime": ["cuda_gpu"],
        "worker_pid": os.getpid(),
    }))
    sys.exit(3)

action = req["action"]
in_path = req["input_path"]
model_dir = Path(req.get("model_dir") or "")
if not model_dir.is_dir():
    raise ValueError("verified local model_dir is required for offline GPU CLI subprocess")

shm = "/dev/shm" if (os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)) else None
with tempfile.TemporaryDirectory(dir=shm, prefix="mcgpu_ext_") as tmp_s:
    tmp = Path(tmp_s)
    os.chmod(tmp, 0o700)
    guard_dir = tmp / "netguard"
    guard_dir.mkdir(mode=0o700)
    (guard_dir / "sitecustomize.py").write_text(req["offline_sitecustomize"], encoding="utf-8")
    out_dir = tmp / "out"
    out_dir.mkdir(mode=0o700)

    child_env = dict(os.environ)
    old_pp = child_env.get("PYTHONPATH", "")
    child_env["PYTHONPATH"] = f"{guard_dir}:{old_pp}" if old_pp else str(guard_dir)
    child_env["HF_HUB_OFFLINE"] = "1"
    child_env["TRANSFORMERS_OFFLINE"] = "1"
    child_env["nnUNet_raw"] = str(tmp / "nn_raw")
    child_env["nnUNet_preprocessed"] = str(tmp / "nn_prep")
    (tmp / "nn_raw").mkdir(mode=0o700)
    (tmp / "nn_prep").mkdir(mode=0o700)

    if action == "cli_totalspineseg":
        tss_spec = req["cli_layout"]
        child_env["TOTALSPINESEG_DATA"] = tss_spec["data_dir"]
        child_env["nnUNet_results"] = tss_spec["results_dir"]
        proc = subprocess.run(
            [shutil.which(cli_bin), in_path, str(out_dir), "--data-dir", tss_spec["data_dir"]],
            env=child_env, capture_output=True, text=True, timeout=600, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"totalspineseg exited {proc.returncode}: {(proc.stderr or proc.stdout)}")
        step2_dir = out_dir / "step2_output"
        mask_paths = (
            sorted(p for p in step2_dir.glob("*.nii.gz") if p.is_file() and not p.is_symlink() and p.stat().st_size > 0)
            if step2_dir.is_dir() else []
        )
    elif action == "cli_nnunet_predict":
        did = int(req.get("dataset_id") or 111)
        nn_spec = req["cli_layout"]
        child_env["nnUNet_results"] = nn_spec["results_root"]
        in_dir = tmp / "in"
        in_dir.mkdir(mode=0o700)
        shutil.copy2(in_path, in_dir / "case_0000.nii.gz")
        proc = subprocess.run(
            [
                shutil.which(cli_bin),
                "-i", str(in_dir),
                "-o", str(out_dir),
                "-d", str(did),
                "-tr", nn_spec["trainer"],
                "-p", nn_spec["plans"],
                "-c", nn_spec["config"],
                "-f", nn_spec["fold"],
                "-chk", "checkpoint_final.pth",
            ],
            env=child_env, capture_output=True, text=True, timeout=600, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"nnUNetv2_predict exited {proc.returncode}: {(proc.stderr or proc.stdout)}")
        mask_paths = sorted(p for p in out_dir.glob("*.nii.gz") if p.is_file() and not p.is_symlink() and p.stat().st_size > 0)
    else:
        raise ValueError(f"unsupported GPU CLI action: {action!r}")

    if not mask_paths:
        raise RuntimeError(f"{action} produced zero final non-empty .nii.gz segmentation masks")
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        for mp in mask_paths:
            tf.add(str(mp), arcname=mp.name)
    tar_b64 = base64.b64encode(tar_buf.getvalue()).decode("ascii")
    result = {"masks_generated": [p.name for p in mask_paths], "masks_count": len(mask_paths)}

sys.stdout.write(json.dumps({
    "ok": True,
    "worker_pid": os.getpid(),
    "offline_guard": "best_effort_env_and_python_socket",
    "tar_gz_b64": tar_b64,
    "result": result,
}))
"""


def _find_nnunet_pth_trainer_specs(ds_dir: Path) -> list[tuple[str, str, str, str]]:
    """Return validated (trainer, plans, config, fold_arg) tuples with real fold_*/checkpoint_final.pth under ds_dir."""
    if not ds_dir.is_dir() or ds_dir.is_symlink():
        return []
    found: list[tuple[str, str, str, str]] = []
    with os.scandir(ds_dir) as it:
        tr_entries = sorted((e for e in it if not e.is_symlink() and e.is_dir(follow_symlinks=False)), key=lambda e: e.name)
    for tr_ent in tr_entries:
        parts = tr_ent.name.split("__")
        if len(parts) != 3 or not all(parts):
            continue
        tr_dir = Path(tr_ent.path)
        dj = tr_dir / "dataset.json"
        pj = tr_dir / "plans.json"
        if dj.is_symlink() or pj.is_symlink() or not dj.is_file() or not pj.is_file():
            continue
        fold_cands: list[str] = []
        for pref_fold in ("fold_0", "fold_all"):
            ck = tr_dir / pref_fold / "checkpoint_final.pth"
            if not (tr_dir / pref_fold).is_symlink() and not ck.is_symlink() and ck.is_file() and ck.stat().st_size > 0:
                fold_cands.append(pref_fold.split("_", 1)[1])
        if not fold_cands:
            with os.scandir(tr_dir) as fit:
                for fe in sorted(fit, key=lambda x: x.name):
                    if not fe.is_symlink() and fe.is_dir(follow_symlinks=False) and fe.name.startswith("fold_"):
                        ck = Path(fe.path) / "checkpoint_final.pth"
                        if not ck.is_symlink() and ck.is_file() and ck.stat().st_size > 0:
                            fold_cands.append(fe.name.split("_", 1)[1])
                            break
        if fold_cands:
            found.append((parts[0], parts[1], parts[2], fold_cands[0]))
    found.sort(key=lambda t: (0 if t[:3] == ("nnUNetTrainer", "nnUNetPlans", "3d_fullres") else 1, t))
    return found


def _validate_totalspineseg_dataset_dir(ds_dir: Path) -> bool:
    """Validate exact TotalSpineSeg dataset folder contract (totalspineseg/inference.py:249-268, 443-448, 727-734)."""
    if ds_dir.is_symlink() or not ds_dir.is_dir():
        return False
    tr_dirs_with_folds: list[Path] = []
    with os.scandir(ds_dir) as it:
        entries = sorted(it, key=lambda e: e.name)
    for ent in entries:
        if ent.is_symlink():
            return False
        if not ent.is_dir(follow_symlinks=False):
            continue
        tr_dir = Path(ent.path)
        with os.scandir(tr_dir) as fit:
            fold_ents = [fe for fe in fit if fe.name.startswith("fold_")]
        if not fold_ents:
            continue
        if any(fe.is_symlink() or not fe.is_dir(follow_symlinks=False) for fe in fold_ents):
            return False
        parts = tr_dir.name.split("__")
        if len(parts) != 3 or not all(parts):
            return False
        dj = tr_dir / "dataset.json"
        pj = tr_dir / "plans.json"
        fold0_dir = tr_dir / "fold_0"
        if dj.is_symlink() or pj.is_symlink() or fold0_dir.is_symlink():
            return False
        if not dj.is_file() or not pj.is_file() or dj.stat().st_size <= 0 or pj.stat().st_size <= 0 or not fold0_dir.is_dir():
            return False
        ckpt_best = fold0_dir / "checkpoint_best.pth"
        ckpt_final = fold0_dir / "checkpoint_final.pth"
        ckpt = ckpt_best if (ckpt_best.exists() or ckpt_best.is_symlink()) else ckpt_final
        if ckpt.is_symlink() or not ckpt.is_file() or ckpt.stat().st_size <= 0:
            return False
        tr_dirs_with_folds.append(tr_dir)
    return len(tr_dirs_with_folds) > 0


def _resolve_gpu_cli_local_layout(
    action: str,
    resolved_model_dir: str | None,
    dataset_id: int | None,
    verified_model_root: str | None,
) -> tuple[dict | None, str | None]:
    if not resolved_model_dir:
        return None, "requires verified local --model-root containing unpacked checkpoints"
    mdir = Path(resolved_model_dir)
    vroot = Path(verified_model_root) if verified_model_root else None
    if not mdir.is_dir() or mdir.is_symlink():
        return None, f"verified model directory does not exist: {mdir}"

    def _within_vroot(p: Path) -> bool:
        return vroot is None or p == vroot or p.is_relative_to(vroot)

    if action == "cli_totalspineseg":
        cand_pairs: list[tuple[Path, Path]] = [(mdir, mdir / "nnUNet/results")]
        if mdir.name == "results" and mdir.parent.name == "nnUNet" and _within_vroot(mdir.parent.parent):
            cand_pairs.append((mdir.parent.parent, mdir))
        for data_d, res_d in cand_pairs:
            if not _within_vroot(data_d) or data_d.is_symlink() or res_d.is_symlink() or not res_d.is_dir():
                continue
            s1_ok = _validate_totalspineseg_dataset_dir(res_d / "Dataset101_TotalSpineSeg_step1")
            s2_ok = _validate_totalspineseg_dataset_dir(res_d / "Dataset102_TotalSpineSeg_step2")
            if s1_ok and s2_ok:
                return {"data_dir": str(data_d), "results_dir": str(res_d)}, None
        return None, (
            f"TotalSpineSeg requires <data_dir>/nnUNet/results under {mdir} containing exact "
            "Dataset101_TotalSpineSeg_step1 and Dataset102_TotalSpineSeg_step2 with "
            "<Trainer>__<Plans>__<Config>/fold_0/checkpoint_{best,final}.pth"
        )

    if action == "cli_nnunet_predict":
        did = int(dataset_id or 111)
        pref = f"Dataset{did:03d}_"
        cand_roots = [mdir, mdir / "nnUNet_results", mdir / "results", mdir / "nnUNet/results"]
        if mdir.name.startswith(pref) and _within_vroot(mdir.parent):
            cand_roots.insert(0, mdir.parent)
        for rroot in cand_roots:
            if not _within_vroot(rroot) or rroot.is_symlink() or not rroot.is_dir():
                continue
            with os.scandir(rroot) as it:
                ds_matches = [
                    Path(e.path) for e in sorted(it, key=lambda x: x.name)
                    if not e.is_symlink() and e.is_dir(follow_symlinks=False) and e.name.startswith(pref)
                ]
            for ds_d in ds_matches:
                specs = _find_nnunet_pth_trainer_specs(ds_d)
                if specs:
                    tr, pl, cfg, fold_arg = specs[0]
                    return {
                        "results_root": str(rroot),
                        "dataset_dir": ds_d.name,
                        "trainer": tr,
                        "plans": pl,
                        "config": cfg,
                        "fold": fold_arg,
                    }, None
        return None, (
            f"stock nnUNetv2_predict requires <nnUNet_results>/{pref}*/<Trainer>__<Plans>__<Config>/fold_*/checkpoint_final.pth "
            f"under {mdir} (.safetensors-only or unextracted archives are unsupported)"
        )
    return None, f"unsupported CLI weight check for {action!r}"


def _sanitize_nifti_file_to_anon_bytes(nifti_file: Path) -> bytes:
    """Parse a 3D .nii/.nii.gz file via SimpleITK and re-serialize clean voxel + geometry-only NIfTI bytes (zero header extensions)."""
    low = nifti_file.name.lower()
    if not (low.endswith(".nii.gz") or low.endswith(".nii")):
        raise ValueError(f"3D GPU action requires a .nii or .nii.gz volume, got {nifti_file.name!r}")
    try:
        src_img = sitk.ReadImage(str(nifti_file))
    except Exception as exc:
        raise ValueError(f"invalid or unreadable NIfTI volume {nifti_file.name!r}: {exc}") from exc
    if src_img.GetDimension() < 3:
        raise ValueError(f"3D GPU action requires a 3D NIfTI volume (>=3D), got {src_img.GetDimension()}D in {nifti_file.name!r}")
    clean_img = sitk.GetImageFromArray(sitk.GetArrayFromImage(src_img))
    clean_img.SetSpacing(src_img.GetSpacing())
    clean_img.SetOrigin(src_img.GetOrigin())
    clean_img.SetDirection(src_img.GetDirection())
    with tempfile.TemporaryDirectory(dir=worker._shm_dir(), prefix="mc_clean_nii_") as tmp_s:
        tmp_p = Path(tmp_s)
        os.chmod(tmp_p, 0o700)
        anon_f = tmp_p / "anon_clean.nii.gz"
        sitk.WriteImage(clean_img, str(anon_f), useCompression=True)
        return anon_f.read_bytes()


def _sanitize_image_file_to_clean_png_bytes(img_file: Path) -> bytes:
    """Decode raster image via PIL and re-encode clean pixel-only PNG bytes (stripping EXIF/text metadata chunks)."""
    from PIL import Image
    if img_file.suffix.lower() not in packs.IMAGE_FILE_EXTS:
        raise ValueError(f"2D radiograph action requires an image file ({sorted(packs.IMAGE_FILE_EXTS)}), got {img_file.name!r}")
    try:
        with Image.open(img_file) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            return buf.getvalue()
    except Exception as exc:
        raise ValueError(f"invalid image file {img_file.name!r}: {exc}") from exc


def _pack_cached_masks_tar_bytes(cache_dir: Path) -> bytes:
    if not cache_dir.is_dir() or cache_dir.is_symlink():
        raise RuntimeError(f"segmentation mask cache directory missing: {cache_dir}")
    mask_files = sorted(p for p in cache_dir.glob("*.nii.gz") if not p.is_symlink() and p.is_file() and p.stat().st_size > 0)
    if not mask_files:
        raise RuntimeError(f"no non-empty .nii.gz masks generated in {cache_dir}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for mp in mask_files:
            tf.add(str(mp), arcname=mp.name)
    return buf.getvalue()


def _persist_segmentation_tar_bytes(
    tar_bytes: bytes,
    *,
    state_dir: Path,
    output_file: Path | None,
) -> dict:
    """Validate tar.gz segmentation masks and persist atomically via O_NOFOLLOW held dir_fd."""
    if not tar_bytes:
        raise RuntimeError("GPU segmentation worker returned empty mask payload")
    extracted_masks: list[tuple[str, bytes]] = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                raise ValueError(f"non-regular tar member forbidden in segmentation payload: {member.name!r}")
            if "/" in member.name or "\\" in member.name or ".." in member.name or member.name.startswith(".") or not member.name.endswith(".nii.gz"):
                raise ValueError(f"unsafe mask member name in segmentation payload: {member.name!r}")
            fobj = tf.extractfile(member)
            data = fobj.read() if fobj is not None else b""
            if not data:
                raise ValueError(f"empty mask member {member.name!r} in segmentation payload")
            extracted_masks.append((member.name, data))
    if not extracted_masks:
        raise RuntimeError("GPU segmentation worker returned archive with zero non-empty .nii.gz masks")

    wrote_direct_binary = False
    if output_file is not None:
        low_out = output_file.name.lower()
        if low_out.endswith((".tar.gz", ".tgz")):
            saved_p = packs._atomic_write_file_nofollow(output_file, tar_bytes, mode=0o600)
            art_sha = hashlib.sha256(tar_bytes).hexdigest()
            art_len = len(tar_bytes)
            wrote_direct_binary = True
        elif low_out.endswith(".nii.gz"):
            primary_gz = extracted_masks[0][1]
            saved_p = packs._atomic_write_file_nofollow(output_file, primary_gz, mode=0o600)
            if len(extracted_masks) > 1:
                packs._atomic_write_file_nofollow(output_file.parent / f"{output_file.name}.masks.tar.gz", tar_bytes, mode=0o600)
            art_sha = hashlib.sha256(primary_gz).hexdigest()
            art_len = len(primary_gz)
            wrote_direct_binary = True
        elif low_out.endswith(".nii"):
            uncompressed_nii = gzip.decompress(extracted_masks[0][1])
            if len(uncompressed_nii) < 352:
                raise RuntimeError("decompressed .nii mask payload is truncated (<352 bytes)")
            saved_p = packs._atomic_write_file_nofollow(output_file, uncompressed_nii, mode=0o600)
            if len(extracted_masks) > 1:
                packs._atomic_write_file_nofollow(output_file.parent / f"{output_file.name}.masks.tar.gz", tar_bytes, mode=0o600)
            art_sha = hashlib.sha256(uncompressed_nii).hexdigest()
            art_len = len(uncompressed_nii)
            wrote_direct_binary = True
        else:
            sidecar = output_file.parent / f"{output_file.stem}.masks.tar.gz"
            saved_p = packs._atomic_write_file_nofollow(sidecar, tar_bytes, mode=0o600)
            art_sha = hashlib.sha256(tar_bytes).hexdigest()
            art_len = len(tar_bytes)
    else:
        tar_sha = hashlib.sha256(tar_bytes).hexdigest()
        auto_dst = state_dir / "pack_runs" / f"masks-{tar_sha[:16]}.tar.gz"
        saved_p = packs._atomic_write_file_nofollow(auto_dst, tar_bytes, mode=0o600)
        art_sha = tar_sha
        art_len = len(tar_bytes)

    return {
        "artifact_path": str(saved_p),
        "artifact_sha256": art_sha,
        "artifact_bytes": art_len,
        "masks_persisted": [m[0] for m in extracted_masks],
        "output_written_binary": wrote_direct_binary,
    }


def dispatch_pack_gpu_run(
    *,
    state_dir: Path,
    profile_dir: Path,
    profile: str | None,
    pack: dict,
    model_entry: dict,
    dispatch: dict,
    task: str | None,
    input_spec: str | None,
    input_file: Path | None,
    output_file: Path | None,
    verified_model_root: str | None,
    resolved_model_dir: str | None,
    needs_noncommercial: bool,
    allow_noncommercial: bool,
    adapter_python: str,
    sub_env: dict[str, str],
) -> dict:
    import base64
    from medcare_engine import plugin_loader
    old_home = os.environ.get("MEDCARE_HOME")
    old_prof = os.environ.get("MEDCARE_PROFILE")
    old_mroot = os.environ.get("MEDCARE_MODEL_ROOT")
    try:
        os.environ["MEDCARE_HOME"] = str(state_dir)
        if profile is not None:
            os.environ["MEDCARE_PROFILE"] = profile
        else:
            os.environ.pop("MEDCARE_PROFILE", None)
        if verified_model_root:
            os.environ["MEDCARE_MODEL_ROOT"] = verified_model_root
        plg_state = plugin_loader.read_plugin_config()
        gcfg = resolve_gpu_config((plg_state.get("configs") or {}).get("gpu"))

        if dispatch["mode"] == "gpu_worker":
            act = dispatch["action"]
            eff_needs_nc = (
                bool(needs_noncommercial)
                or model_entry.get("license_classification") == "non_commercial_research_only"
                or act in worker.NONCOMMERCIAL_WORKER_ACTIONS
            )
            is_remote = bool(gcfg["ssh"])
            upstream_loader_actions = {"merlin_3d", "xray_18", "ocr"}
            remote_ping_meta: dict = {}

            if is_remote:
                try:
                    remote_ping_meta, _ = _ssh_call(gcfg, {"action": "ping"}, b"", timeout=20)
                except Exception as exc:
                    return {
                        "status": "ADAPTER_FAILED",
                        "exit_code": packs.PACK_EXIT_ADAPTER_FAILED,
                        "execution_host": "remote_ssh",
                        "resolved_model_dir": None,
                        "verified_revision": None,
                        "diagnostic": packs._sanitize_and_truncate(f"Remote GPU SSH worker ping failed: {exc}"),
                    }
                if eff_needs_nc and not remote_ping_meta.get("noncommercial_runtime_enabled"):
                    raise PermissionError(
                        f"Non-commercial action {act!r} blocked: remote GPU worker has MEDCARE_ALLOW_NONCOMMERCIAL disabled"
                    )
            else:
                if eff_needs_nc and not worker.is_worker_noncommercial_enabled():
                    raise PermissionError(
                        f"Non-commercial action {act!r} blocked on local host: set MEDCARE_ALLOW_NONCOMMERCIAL=1"
                    )
                local_probe = worker.probe_gpu()
                req_mods = dispatch.get("runtime_modules") or []
                missing = []
                if act != "ocr" and not local_probe["cuda_available"]:
                    missing.append("cuda_gpu_or_MEDCARE_GPU_SSH")
                if act == "totalseg" and not local_probe["totalsegmentator_installed"]:
                    missing.append("TotalSegmentator")
                elif act == "monai_pancreas_tumor" and not local_probe["monai_installed"]:
                    missing.append("monai")
                elif act == "xray_18" and not local_probe["torchxrayvision_installed"]:
                    missing.append("torchxrayvision")
                elif act == "merlin_3d" and not local_probe["merlin_3d_vlm_installed"]:
                    missing.append("merlin-vlm")
                elif act == "ocr" and not local_probe["rapidocr_installed"]:
                    missing.append("rapidocr-onnxruntime")
                if missing:
                    return {
                        "status": "GPU_WORKER_UNAVAILABLE",
                        "exit_code": packs.PACK_EXIT_RUNTIME_UNAVAILABLE,
                        "missing_runtime": missing or req_mods,
                        "diagnostic": (
                            f"GPU worker unavailable for {act!r} (missing: {missing}). "
                            "Attach a stateless GPU worker via `medcare plugin enable <workspace> gpu --gpu-ssh ...` "
                            "or install plugins/gpu/requirements-gpu-node.txt on a CUDA host."
                        ),
                    }
                if act not in upstream_loader_actions and verified_model_root and resolved_model_dir is None:
                    raise ValueError(
                        f"local GPU worker action {act!r} missing verified native model directory under --model-root {verified_model_root}"
                    )

            provenance = (
                {
                    "execution_host": "remote_ssh",
                    "model_source": "remote_worker_managed",
                    "local_model_root_used_by_runtime": False,
                    "remote_worker_model_root": remote_ping_meta.get("model_root"),
                    "remote_worker_sha256": remote_ping_meta.get("worker_sha256"),
                    "resolved_model_dir": None,
                    "verified_revision": None,
                }
                if is_remote
                else (
                    {
                        "execution_host": "local_gpu_worker",
                        "model_source": "upstream_package_loader",
                        "local_model_root_used_by_runtime": False,
                        "resolved_model_dir": None,
                        "verified_revision": None,
                    }
                    if act in upstream_loader_actions
                    else {
                        "execution_host": "local_gpu_worker",
                        "model_source": "verified_local_model_root" if resolved_model_dir else "worker_default_weights",
                        "local_model_root_used_by_runtime": bool(resolved_model_dir),
                        "resolved_model_dir": resolved_model_dir,
                        "verified_revision": model_entry["pinned_revision"] if resolved_model_dir else None,
                    }
                )
            )

            seg_actions = {"totalseg", "monai_pancreas_tumor", "nnunet_panorama", "nnunet_panther_mr"}

            # Pre-validate inputs BEFORE entering the runtime/protocol error boundary so ValueErrors remain caller input errors
            rel_in: str | None = None
            raw_pay = b""
            hdr: dict = {}
            if input_file is None and input_spec and ":" in input_spec:
                if act in ("ocr", "vlm_dual_ocr"):
                    raise ValueError(f"action {act!r} requires an inbox image file --input, got {input_spec!r}")
                if act == "totalseg":
                    worker.validate_totalseg_options(task or "total", fast=False, roi_subset=None)
            else:
                if input_file is None:
                    raise ValueError(f"--input required for GPU worker action {act!r}")
                if act in ("ocr", "vlm_dual_ocr"):
                    inbox_root = profiles.assert_no_symlinks_in_relpath(profile_dir, "inbox")
                    if not input_file.is_relative_to(inbox_root) or input_file.suffix.lower() not in packs.IMAGE_FILE_EXTS:
                        raise ValueError(
                            f"action {act!r} strictly requires a verified image inside {inbox_root}, got {input_file}"
                        )
                    rel_in = input_file.relative_to(inbox_root).as_posix()
                elif act == "xray_18":
                    raw_pay = _sanitize_image_file_to_clean_png_bytes(input_file)
                    hdr = {"action": "xray_18", "suffix": ".png"}
                elif act in (*seg_actions, "merlin_3d"):
                    if act == "totalseg" and task:
                        worker.validate_totalseg_options(task, fast=False, roi_subset=None)
                    raw_pay = _sanitize_nifti_file_to_anon_bytes(input_file)
                    hdr = {"action": act, "device": "gpu", "suffix": ".nii.gz"}
                    if task:
                        hdr["task"] = task
                    if eff_needs_nc and allow_noncommercial:
                        hdr["allow_noncommercial"] = True
                else:
                    raise ValueError(f"unsupported GPU worker action: {act!r}")

            try:
                if input_file is None and input_spec and ":" in input_spec:
                    tok, ser = input_spec.split(":", 1)
                    eff_t = task or "total"
                    if act == "totalseg":
                        out = segment_organs(tok, ser, task=eff_t, plugin_cfg=gcfg)
                        c_dir = viewer.home() / "totalseg" / tok / f"{ser}_{eff_t}"
                    elif act in ("monai_pancreas_tumor", "nnunet_panorama", "nnunet_panther_mr", "xray_18"):
                        mtype = "xray_18_pathologies" if act == "xray_18" else act
                        out = run_specialist_model(tok, ser, model_type=mtype, plugin_cfg=gcfg)
                        c_tags = {"monai_pancreas_tumor": "monai_pancreas", "nnunet_panorama": "panorama_resenc", "nnunet_panther_mr": "panther_mr"}
                        c_dir = (viewer.home() / "totalseg" / tok / f"{ser}_{c_tags[act]}") if act in c_tags else None
                    elif act == "merlin_3d":
                        out = merlin_3d_findings(tok, ser, plugin_cfg=gcfg)
                        c_dir = None
                    else:
                        raise ValueError(f"unsupported series action {act!r}")

                    eff_prov = dict(provenance)
                    if isinstance(out, dict) and out.get("backend") == "cached":
                        eff_prov = {
                            "execution_host": "workspace_cache",
                            "model_source": "cached_workspace_mask",
                            "cached": True,
                            "cache_dir": str(c_dir) if c_dir is not None else None,
                            "local_model_root_used_by_runtime": False,
                            "resolved_model_dir": None,
                            "verified_revision": None,
                        }
                    art_meta_ser: dict = {}
                    if act in seg_actions and c_dir is not None:
                        ser_tar_bytes = _pack_cached_masks_tar_bytes(c_dir)
                        art_meta_ser = _persist_segmentation_tar_bytes(ser_tar_bytes, state_dir=state_dir, output_file=output_file)
                    return dict(
                        eff_prov,
                        **art_meta_ser,
                        status="SUCCEEDED",
                        exit_code=packs.PACK_EXIT_OK,
                        isolated_subprocess=False,
                        backend=out.get("backend") if isinstance(out, dict) else None,
                        result=out,
                    )

                if rel_in is not None:
                    out = ocr_inbox_image(rel_in, plugin_cfg=gcfg) if act == "ocr" else vlm_dual_intake(rel_in, plugin_cfg=gcfg)
                    return dict(provenance, status="SUCCEEDED", exit_code=packs.PACK_EXIT_OK, isolated_subprocess=False, result=out)

                if is_remote:
                    meta, out_bytes = _ssh_call(gcfg, hdr, raw_pay, timeout=600)
                    backend = "remote_dgx_spark_gpu"
                else:
                    meta, out_bytes = worker.handle_one(hdr, raw_pay)
                    backend = "local_gpu_worker"

                art_meta: dict = {}
                if act in seg_actions:
                    art_meta = _persist_segmentation_tar_bytes(out_bytes, state_dir=state_dir, output_file=output_file)
                return dict(
                    provenance,
                    **art_meta,
                    status="SUCCEEDED",
                    exit_code=packs.PACK_EXIT_OK,
                    isolated_subprocess=False,
                    backend=backend,
                    result=dict(meta, returned_payload_bytes=len(out_bytes)),
                )
            except PermissionError:
                raise
            except ValueError as exc:
                if isinstance(exc, GpuWorkerProtocolError):
                    return dict(
                        provenance,
                        status="ADAPTER_FAILED",
                        exit_code=packs.PACK_EXIT_ADAPTER_FAILED,
                        diagnostic=packs._sanitize_and_truncate(f"GPU worker protocol failed for {act!r}: {exc}"),
                    )
                raise
            except Exception as exc:
                return dict(
                    provenance,
                    status="ADAPTER_FAILED",
                    exit_code=packs.PACK_EXIT_ADAPTER_FAILED,
                    diagnostic=packs._sanitize_and_truncate(f"GPU worker execution failed for {act!r}: {exc}"),
                )

        # Local subprocess_gpu mode: non-commercial policy MUST be checked on THIS local execution host (never remote SSH)!
        eff_sub_nc = (
            bool(needs_noncommercial)
            or model_entry.get("license_classification") == "non_commercial_research_only"
            or dispatch["action"] in worker.NONCOMMERCIAL_WORKER_ACTIONS
        )
        if eff_sub_nc and not worker.is_worker_noncommercial_enabled():
            raise PermissionError(
                f"Non-commercial GPU subprocess {dispatch['action']!r} blocked on local host: "
                "set MEDCARE_ALLOW_NONCOMMERCIAL=1 on the host executing inference"
            )

        act_sub = dispatch["action"]
        if act_sub not in _IMPLEMENTED_GPU_SUBPROCESS_ACTIONS:
            return {
                "status": "unavailable",
                "exit_code": packs.PACK_EXIT_RUNTIME_UNAVAILABLE,
                "execution_host": "local_subprocess",
                "reason": "adapter_not_implemented_in_engine",
                "diagnostic": (
                    f"In-tree `pack run` inference adapter for {model_entry['model_id']!r} ({act_sub}) is unavailable; "
                    f"run standalone inference against verified weights at {resolved_model_dir or '<--model-root>'} "
                    "and import outputs via `medcare import-nifti` or `inbox/`."
                ),
            }

        cli_layout, wt_err = _resolve_gpu_cli_local_layout(act_sub, resolved_model_dir, dispatch.get("dataset_id"), verified_model_root)
        if cli_layout is None:
            return {
                "status": "unavailable",
                "exit_code": packs.PACK_EXIT_RUNTIME_UNAVAILABLE,
                "execution_host": "local_subprocess",
                "missing_runtime": ["verified_local_weights"],
                "diagnostic": f"Offline local weights check failed for {model_entry['model_id']!r}: {wt_err}",
            }

        try:
            with contextlib.ExitStack() as stack:
                eff_in_file = input_file
                if eff_in_file is None and input_spec and ":" in input_spec:
                    tok, ser = input_spec.split(":", 1)
                    db = evidence.index(tok)
                    g = db["catalog"][ser]
                    full_img, _ = compute3d.build_sitk_volume(db, g, 0, len(g["rows"]))
                    tmp_in_d = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=worker._shm_dir(), prefix="mcgpu_in_")))
                    os.chmod(tmp_in_d, 0o700)
                    eff_in_file = tmp_in_d / "anon_series.nii.gz"
                    sitk.WriteImage(full_img, str(eff_in_file), useCompression=True)
                elif eff_in_file is not None:
                    clean_nii = _sanitize_nifti_file_to_anon_bytes(eff_in_file)
                    tmp_in_d = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=worker._shm_dir(), prefix="mcgpu_in_")))
                    os.chmod(tmp_in_d, 0o700)
                    eff_in_file = tmp_in_d / "anon_input.nii.gz"
                    eff_in_file.write_bytes(clean_nii)
                if eff_in_file is None:
                    raise ValueError("--input .nii/.nii.gz file or <token>:<series> required for GPU CLI subprocess adapter")
                req_obj = {
                    "schema": "medcare-pack-adapter-request.v1",
                    "pack_id": pack["id"],
                    "model_id": model_entry["model_id"],
                    "action": act_sub,
                    "cli_binary": dispatch.get("cli_binary"),
                    "dataset_id": dispatch.get("dataset_id"),
                    "runtime_modules": dispatch.get("runtime_modules") or [],
                    "model_dir": resolved_model_dir,
                    "cli_layout": cli_layout,
                    "input_path": str(eff_in_file),
                    "offline_sitecustomize": _OFFLINE_SITECUSTOMIZE,
                }
                proc = subprocess.run(
                    [adapter_python, "-B", "-c", _GPU_SUBPROCESS_ADAPTER_SCRIPT],
                    input=json.dumps(req_obj).encode("utf-8"),
                    env=sub_env,
                    capture_output=True,
                    timeout=600,
                    check=False,
                )
        except (ValueError, PermissionError):
            raise
        except Exception as exc:
            return {
                "status": "ADAPTER_FAILED",
                "exit_code": packs.PACK_EXIT_ADAPTER_FAILED,
                "execution_host": "local_subprocess",
                "diagnostic": packs._sanitize_and_truncate(f"GPU subprocess execution failed: {exc}"),
            }

        if proc.returncode == packs.PACK_EXIT_RUNTIME_UNAVAILABLE:
            try:
                err_doc = json.loads(proc.stdout.decode("utf-8", errors="replace")) if proc.stdout else {}
            except Exception:
                err_doc = {}
            miss = (err_doc.get("missing_runtime") if isinstance(err_doc, dict) else None) or dispatch.get("runtime_modules") or []
            return {
                "status": "RUNTIME_UNAVAILABLE",
                "exit_code": packs.PACK_EXIT_RUNTIME_UNAVAILABLE,
                "execution_host": "local_subprocess",
                "adapter_pid": err_doc.get("worker_pid") if isinstance(err_doc, dict) else None,
                "missing_runtime": miss,
                "diagnostic": (
                    f"GPU extension adapter for {model_entry['model_id']!r} unavailable (missing: {miss}). "
                    f"Run on a CUDA host with {pack['python_packages']} installed in MEDCARE_PACK_PYTHON."
                ),
            }
        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")
            err_tail = packs._sanitize_and_truncate(raw_err, limit=400, tail=True)
            return {
                "status": "ADAPTER_FAILED",
                "exit_code": packs.PACK_EXIT_ADAPTER_FAILED,
                "execution_host": "local_subprocess",
                "diagnostic": f"Isolated GPU subprocess adapter exited {proc.returncode}: {err_tail}",
            }
        try:
            child = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            if not isinstance(child, dict) or not child.get("ok") or "tar_gz_b64" not in child:
                raise RuntimeError("malformed GPU subprocess response JSON")
            tar_bytes = base64.b64decode(child["tar_gz_b64"])
            art_meta = _persist_segmentation_tar_bytes(tar_bytes, state_dir=state_dir, output_file=output_file)
        except Exception as exc:
            return {
                "status": "ADAPTER_FAILED",
                "exit_code": packs.PACK_EXIT_ADAPTER_FAILED,
                "execution_host": "local_subprocess",
                "diagnostic": packs._sanitize_and_truncate(f"Invalid GPU subprocess output payload: {exc}"),
            }
        return dict(
            art_meta,
            status="SUCCEEDED",
            exit_code=packs.PACK_EXIT_OK,
            execution_host="local_subprocess",
            model_source="verified_local_model_root",
            isolated_subprocess=True,
            adapter_pid=child.get("worker_pid"),
            offline_guard=child.get("offline_guard", "best_effort_env_and_python_socket"),
            result=child.get("result") or {},
        )
    finally:
        if old_home is None:
            os.environ.pop("MEDCARE_HOME", None)
        else:
            os.environ["MEDCARE_HOME"] = old_home
        if old_prof is None:
            os.environ.pop("MEDCARE_PROFILE", None)
        else:
            os.environ["MEDCARE_PROFILE"] = old_prof
        if old_mroot is None:
            os.environ.pop("MEDCARE_MODEL_ROOT", None)
        else:
            os.environ["MEDCARE_MODEL_ROOT"] = old_mroot
