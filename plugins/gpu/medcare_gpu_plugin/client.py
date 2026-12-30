"""Client dispatcher for the optional MedCare GPU Plugin (local CUDA or remote stateless DGX Spark SSH worker)."""
import io, os, stat, subprocess, tarfile, tempfile
from pathlib import Path
import numpy as np
import SimpleITK as sitk
from medcare_engine import compute3d, evidence, intake_local, packs, profiles, site_config, sync, viewer
from . import worker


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
    proc = subprocess.run(cmd, input=in_buf.getvalue(), capture_output=True, timeout=timeout, check=False)
    if not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"GPU worker SSH failed (exit {proc.returncode}): {err}")
    meta, out_pay = worker.read_packet(io.BytesIO(proc.stdout))
    if not meta.get("ok"):
        raise RuntimeError(meta.get("error", "remote GPU worker error"))
    return meta, out_pay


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


def _resolve_inbox_dir(
    active_profile: str | None = None,
    validated_state_dir: Path | None = None,
) -> Path:
    prof = packs.active_runtime_profile(active_profile)
    pat_env = os.environ.get("MEDCARE_PATIENT_DIR", "").strip()
    if pat_env:
        repo_dir = packs.assert_strict_dir_no_symlinks(pat_env)
        _, prof_dir = profiles.resolve_profile(sync.patient_root(repo_dir), prof)
        return profiles.assert_no_symlinks_in_relpath(prof_dir, "inbox")

    raw_mnt = os.environ.get("MEDCARE_MOUNT", "").strip()
    vm_cfg_p = os.environ.get("MEDCARE_VM_CONFIG", "").strip()
    if vm_cfg_p and Path(vm_cfg_p).is_file():
        vc = site_config.load_vm_config(vm_cfg_p)
        if vc and vc.get("mount"):
            raw_mnt = str(vc["mount"]).strip()
    if raw_mnt:
        mnt_dir = packs.assert_strict_dir_no_symlinks(raw_mnt)
        prof_marker = mnt_dir / "PROFILE"
        try:
            pm_st = prof_marker.lstat()
        except FileNotFoundError:
            pm_st = None
        if pm_st is not None:
            if stat.S_ISLNK(pm_st.st_mode) or not stat.S_ISREG(pm_st.st_mode) or pm_st.st_size > 64:
                raise ValueError("invalid PROFILE marker on mount")
            export_prof = profiles.validate_slug(prof_marker.read_text(encoding="utf-8").strip())
        else:
            export_prof = None

        if prof is None:
            if export_prof is not None:
                raise ValueError(f"mount bound to profile {export_prof!r}, cannot use in unprofiled mode")
            if (mnt_dir / "profiles.json").exists() or (mnt_dir / "profiles").exists():
                raise ValueError("multi-profile mount requires an active profile")
            return profiles.assert_no_symlinks_in_relpath(mnt_dir, "inbox")
        if export_prof is not None:
            if export_prof != prof:
                raise ValueError(f"mount bound to {export_prof!r} != active profile {prof!r}")
            return profiles.assert_no_symlinks_in_relpath(mnt_dir, "inbox")
        if (mnt_dir / "profiles.json").exists():
            _, p_dir = profiles.resolve_profile(mnt_dir, prof)
            return profiles.assert_no_symlinks_in_relpath(p_dir, "inbox")
        return profiles.assert_no_symlinks_in_relpath(mnt_dir, f"profiles/{prof}/inbox")

    st_dir = validated_state_dir or packs.validated_runtime_state_dir()
    if prof is None:
        case_root = packs.assert_strict_dir_no_symlinks(st_dir.parent)
        if (case_root / "profiles.json").exists():
            _, p_dir = profiles.resolve_profile(case_root, None)
            return profiles.assert_no_symlinks_in_relpath(p_dir, "inbox")
        return profiles.assert_no_symlinks_in_relpath(case_root, "inbox")
    if st_dir.name == prof and st_dir.parent.name == "profiles" and st_dir.parent.parent.name == "state":
        case_root = packs.assert_strict_dir_no_symlinks(st_dir.parents[2])
        _, p_dir = profiles.resolve_profile(case_root, prof)
        return profiles.assert_no_symlinks_in_relpath(p_dir, "inbox")
    prof_root = packs.assert_strict_dir_no_symlinks(st_dir.parent)
    return profiles.assert_no_symlinks_in_relpath(prof_root, "inbox")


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
    st_dir = packs.validated_runtime_state_dir()
    inbox = _resolve_inbox_dir(validated_state_dir=st_dir)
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
        st_dir = packs.validated_runtime_state_dir()
        packs.require_state_noncommercial_opt_in(st_dir, "hepatobiliary-gpu")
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
            "nnunet_panther_mr": "CC-BY-4.0 (DKFZ PANTHER 1st-Place Winner)",
        }
        id_map = {
            "monai_pancreas_tumor": "monai_pancreas_ct_dints_v0.5.2",
            "nnunet_panorama": "nnUNet_PANORAMA_ResEncUNetL_LancetOncol2026",
            "nnunet_panther_mr": "nnUNet_PANTHER_Task1_T1CE_MRI_ResEncUNetL_MedIA2026",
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
    st_dir = packs.validated_runtime_state_dir()
    active_prof = packs.active_runtime_profile()
    packs.require_state_noncommercial_opt_in(st_dir, "hepatobiliary-gpu", expected_profile=active_prof)
    _require_worker_noncommercial_ready(gcfg, "vlm_dual_ocr")
    inbox = _resolve_inbox_dir(active_profile=active_prof, validated_state_dir=st_dir)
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
