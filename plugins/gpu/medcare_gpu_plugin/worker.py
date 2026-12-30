"""Stateless, Zero-PHI GPU coprocessor worker (runs on NVIDIA DGX Spark or any CUDA node over restricted SSH stdio)."""
import contextlib, hashlib, io, json, os, platform, shutil, statistics, struct, subprocess, sys, tarfile, tempfile
from pathlib import Path

ALLOWED_TASKS = {
    "total", "total_mr", "liver_vessels", "liver_segments", "liver_segments_mr",
    "lung_nodules", "lung_vessels", "pleural_pericardial_effusion",
    "tissue_types", "tissue_types_mr", "body", "body_mr", "vertebrae_mr",
    "vertebrae_body", "teeth", "craniofacial_structures",
}


def _default_weights_root() -> Path:
    return Path(os.environ.get("HOME", "/opt/medcare-gpu/weights"))


def _weights_root() -> Path:
    raw = os.environ.get("MEDCARE_MODEL_ROOT", "").strip()
    if raw and "\0" not in raw and "\\" not in raw:
        p = Path(raw).expanduser()
        if ".." not in p.parts and not p.is_symlink() and p.is_dir():
            return p.resolve()
    return _default_weights_root()


def _resolve_weight_path(rel_path: str) -> Path:
    mroot = _weights_root()
    for cand in (mroot / rel_path, mroot / "weights" / rel_path, _default_weights_root() / rel_path):
        if cand.exists():
            return cand
    return mroot / rel_path


def read_packet(stream) -> tuple[dict, bytes]:
    hdr_len_b = stream.read(4)
    if len(hdr_len_b) < 4:
        raise EOFError("missing packet header")
    (hdr_len,) = struct.unpack(">I", hdr_len_b)
    if hdr_len > 1_000_000:
        raise ValueError("oversized header")
    header = json.loads(stream.read(hdr_len).decode("utf-8"))
    pay_len = int(header.get("payload_bytes", 0))
    if not 0 <= pay_len <= 1_500_000_000:
        raise ValueError("invalid payload size")
    payload = stream.read(pay_len) if pay_len else b""
    if len(payload) != pay_len:
        raise EOFError("truncated payload")
    return header, payload


def write_packet(stream, meta: dict, payload: bytes = b"") -> None:
    meta = dict(meta, payload_bytes=len(payload))
    hdr_b = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    stream.write(struct.pack(">I", len(hdr_b)))
    stream.write(hdr_b)
    if payload:
        stream.write(payload)
    stream.flush()


def probe_gpu() -> dict:
    cuda_ok = False
    dev_name = ""
    vram_gb = None
    try:
        import torch
        cuda_ok = bool(torch.cuda.is_available())
        if cuda_ok:
            dev_name = torch.cuda.get_device_name(0)
            vram_gb = round(torch.cuda.get_device_properties(0).total_memory / (1024 ** 3), 2)
    except Exception:
        pass
    has_totalseg = bool(shutil.which("TotalSegmentator"))
    if not has_totalseg:
        try:
            import totalsegmentator  # noqa: F401
            has_totalseg = True
        except Exception:
            pass
    has_rapidocr = False
    try:
        import rapidocr_onnxruntime  # noqa: F401
        has_rapidocr = True
    except Exception:
        pass
    has_monai = False
    try:
        import monai  # noqa: F401
        has_monai = True
    except Exception:
        pass
    has_xray = False
    try:
        import torchxrayvision  # noqa: F401
        has_xray = True
    except Exception:
        pass
    has_merlin = False
    try:
        import merlin  # noqa: F401
        has_merlin = True
    except Exception:
        pass
    w_root = _weights_root()
    has_panorama = (_resolve_weight_path("panorama/Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres/fold_all/checkpoint_final.safetensors")).is_file()
    has_panther_mr = (_resolve_weight_path("panther_mr/fold_0/checkpoint_best.pth")).is_file()
    has_qwen_vl = (_resolve_weight_path("qwen25vl/config.json")).is_file()
    return dict(
        ok=True,
        arch=platform.machine(),
        hostname=platform.node(),
        cuda_available=cuda_ok,
        gpu_device=dev_name,
        unified_or_vram_gb=vram_gb,
        model_root=str(w_root),
        totalsegmentator_installed=has_totalseg,
        monai_installed=has_monai,
        torchxrayvision_installed=has_xray,
        merlin_3d_vlm_installed=has_merlin,
        panorama_resenc_ready=has_panorama,
        panther_mr_ready=has_panther_mr,
        qwen25_vl_ready=has_qwen_vl,
        rapidocr_installed=has_rapidocr,
        worker_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )


def _shm_dir() -> Path | None:
    p = Path("/dev/shm")
    return p if p.is_dir() and os.access(p, os.W_OK) else None


def run_totalseg_local(nii_bytes: bytes, task: str, fast: bool = False, roi_subset: list[str] | None = None, device: str = "gpu") -> tuple[dict, bytes]:
    if task not in ALLOWED_TASKS:
        raise ValueError(f"unsupported segmentation task: {task}")
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcgpu_") as tmp:
        d = Path(tmp)
        os.chmod(d, 0o700)
        in_nii = d / "anon_input.nii.gz"
        out_dir = d / "masks"
        out_dir.mkdir(mode=0o700)
        in_nii.write_bytes(nii_bytes)

        exe = shutil.which("TotalSegmentator")
        if exe:
            cmd = [exe, "-i", str(in_nii), "-o", str(out_dir), "--task", task, "--device", device]
        else:
            cmd = [sys.executable, "-m", "totalsegmentator.bin.TotalSegmentator", "-i", str(in_nii), "-o", str(out_dir), "--task", task, "--device", device]
        if fast:
            cmd.append("--fast")
        if roi_subset:
            safe_rois = [r for r in roi_subset if r.replace("_", "").isalnum()]
            if safe_rois:
                cmd.extend(["--roi_subset", *safe_rois])

        sub_env = None
        if not os.environ.get("TOTALSEG_HOME_DIR"):
            for ts_cand in (
                _weights_root() / ".totalsegmentator",
                _weights_root() / "totalsegmentator",
                _weights_root() / "weights/.totalsegmentator",
            ):
                if ts_cand.is_dir():
                    sub_env = dict(os.environ, TOTALSEG_HOME_DIR=str(ts_cand))
                    break

        proc = subprocess.run(cmd, capture_output=True, timeout=600, check=False, env=sub_env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")[-600:]
            raise RuntimeError(f"TotalSegmentator failed (exit {proc.returncode}): {err}")

        tar_buf = io.BytesIO()
        mask_files = sorted(p for p in out_dir.glob("*.nii.gz") if p.is_file())
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for mp in mask_files:
                tf.add(mp, arcname=mp.name)
        return dict(ok=True, task=task, masks_count=len(mask_files)), tar_buf.getvalue()


def run_ocr_local(img_bytes: bytes, suffix: str = ".png") -> tuple[dict, bytes]:
    from rapidocr_onnxruntime import RapidOCR
    ext = suffix if suffix in (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp") else ".png"
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcocr_") as tmp:
        d = Path(tmp)
        os.chmod(d, 0o700)
        img_p = d / f"doc{ext}"
        img_p.write_bytes(img_bytes)
        engine = RapidOCR()
        res, _ = engine(str(img_p))
        if not res:
            return dict(ok=True, lines_count=0, text=""), b""
        items, heights = [], []
        for box, txt, sc in res:
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            heights.append(max(max(ys) - min(ys), 6.0))
            items.append(((min(ys) + max(ys)) / 2.0, min(xs), txt.strip(), [min(xs), min(ys), max(xs), max(ys)], float(sc)))
        tol = max(statistics.median(heights) * 0.55, 6.0) if heights else 10.0
        items.sort(key=lambda t: t[0])
        rows: list[list[tuple]] = []
        for it in items:
            if not rows or abs(it[0] - statistics.mean(x[0] for x in rows[-1])) > tol:
                rows.append([it])
            else:
                rows[-1].append(it)
        lines = []
        row_boxes = []
        for row in rows:
            row.sort(key=lambda t: t[1])
            line_txt = "\t".join(t[2] for t in row if t[2])
            if line_txt:
                lines.append(line_txt)
                row_boxes.append(dict(
                    text=line_txt,
                    bbox=[round(min(t[3][0] for t in row), 1), round(min(t[3][1] for t in row), 1),
                          round(max(t[3][2] for t in row), 1), round(max(t[3][3] for t in row), 1)],
                    min_confidence=round(min(t[4] for t in row), 3),
                ))
        text = "\n".join(lines)
        return dict(ok=True, lines_count=len(lines), text=text, row_boxes=row_boxes), b""


def run_monai_pancreas_tumor_local(nii_bytes: bytes, device: str = "gpu") -> tuple[dict, bytes]:
    """Run Apache-2.0 MONAI `pancreas_ct_dints_segmentation` 3D bundle in /dev/shm (Label 1 = pancreas_parenchyma, Label 2 = pancreatic_tumor)."""
    import numpy as np
    import SimpleITK as sitk
    import torch
    import monai
    from monai.inferers import sliding_window_inference
    from monai.transforms import Compose, EnsureChannelFirstd, Invertd, LoadImaged, Orientationd, ScaleIntensityRanged, Spacingd

    bundle_root = _resolve_weight_path("monai_bundles/pancreas_ct_dints_segmentation")
    if not (bundle_root / "models/model.pt").is_file():
        from monai.bundle import download
        dl_base = bundle_root.parent if os.access(bundle_root.parent, os.W_OK) else (_default_weights_root() / "monai_bundles")
        dl_base.mkdir(parents=True, exist_ok=True)
        download(name="pancreas_ct_dints_segmentation", bundle_dir=str(dl_base), progress=False)
        bundle_root = dl_base / "pancreas_ct_dints_segmentation"

    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    arch_ckpt = torch.load(str(bundle_root / "models/search_code_18590.pt"), map_location=dev, weights_only=False)
    dints_space = monai.networks.nets.TopologyInstance(
        channel_mul=1, num_blocks=12, num_depths=4, use_downsample=True,
        arch_code=[arch_ckpt["arch_code_a"], arch_ckpt["arch_code_c"]], device=dev,
    )
    net = monai.networks.nets.DiNTS(
        dints_space=dints_space, in_channels=1, num_classes=3,
        use_downsample=True, node_a=torch.as_tensor(arch_ckpt["node_a"]),
    ).to(dev)
    ckpt = torch.load(str(bundle_root / "models/model.pt"), map_location=dev, weights_only=False)
    net.load_state_dict(ckpt.get("model", ckpt))
    net.eval()

    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcmonai_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_nii = tmp / "input.nii.gz"
        in_nii.write_bytes(nii_bytes)

        pre = Compose([
            LoadImaged(keys=["image"]),
            EnsureChannelFirstd(keys=["image"]),
            Orientationd(keys=["image"], axcodes="RAS"),
            Spacingd(keys=["image"], pixdim=(1.0, 1.0, 1.0), mode="bilinear"),
            ScaleIntensityRanged(keys=["image"], a_min=-87.0, a_max=199.0, b_min=0.0, b_max=1.0, clip=True),
        ])
        data = pre({"image": str(in_nii)})
        inp = data["image"].unsqueeze(0).to(dev)
        with torch.no_grad(), torch.amp.autocast(device_type=dev.type, enabled=(dev.type == "cuda")):
            logits = sliding_window_inference(inp, roi_size=(96, 96, 96), sw_batch_size=8, predictor=net, overlap=0.5)
            probs = torch.softmax(logits, dim=1)
        data["pred"] = probs[0].cpu()
        inv = Invertd(keys="pred", transform=pre, orig_keys="image", nearest_interp=False, to_tensor=True)
        out_d = inv(data)
        seg_xyz = torch.argmax(out_d["pred"], dim=0).numpy().astype(np.uint8)

        ref_sitk = sitk.ReadImage(str(in_nii))
        seg_zyx = np.transpose(seg_xyz, (2, 1, 0))
        if seg_zyx.shape != sitk.GetArrayViewFromImage(ref_sitk).shape:
            raise RuntimeError(f"inverted shape {seg_zyx.shape} != reference {sitk.GetArrayViewFromImage(ref_sitk).shape}")

        tar_buf = io.BytesIO()
        exported = []
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for lbl_val, m_name in [(1, "pancreas_parenchyma.nii.gz"), (2, "pancreatic_tumor.nii.gz")]:
                sub_arr = (seg_zyx == lbl_val).astype(np.uint8)
                if int(sub_arr.sum()) == 0:
                    continue
                m_sitk = sitk.GetImageFromArray(sub_arr)
                m_sitk.CopyInformation(ref_sitk)
                out_f = tmp / m_name
                sitk.WriteImage(m_sitk, str(out_f), useCompression=True)
                tf.add(str(out_f), arcname=m_name)
                exported.append(m_name)
        t_bytes = tar_buf.getvalue()
        return {"ok": True, "model": "monai_pancreas_ct_dints_v0.5.2", "license": "Apache-2.0", "masks": exported, "payload_bytes": len(t_bytes)}, t_bytes


def run_xray_18_local(png_bytes: bytes) -> tuple[dict, bytes]:
    """Run Apache-2.0 TorchXRayVision 18-pathology chest radiograph screening in memory."""
    import numpy as np
    from PIL import Image
    import torch
    import torchxrayvision as xrv

    os.environ.setdefault("MPLCONFIGDIR", "/dev/shm")
    im = Image.open(io.BytesIO(png_bytes)).convert("L").resize((224, 224))
    arr = np.array(im, dtype=np.float32)
    arr = xrv.datasets.normalize(arr, 255.0)[None, None, :, :]
    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    model = xrv.models.DenseNet(weights="densenet121-res224-all").to(dev)
    model.eval()
    with torch.no_grad():
        preds = model(torch.from_numpy(arr).to(dev))[0].cpu().numpy()
    scores = [{"pathology": p, "probability": round(float(s), 4)} for p, s in zip(model.pathologies, preds) if p]
    scores.sort(key=lambda x: x["probability"], reverse=True)
    return {"ok": True, "model": "torchxrayvision_densenet121_all", "license": "Apache-2.0", "scores": scores}, b""


PANORAMA_LABELS = {
    1: "pdac_lesion.nii.gz",
    2: "panorama_veins.nii.gz",
    3: "panorama_arteries.nii.gz",
    4: "panorama_pancreas.nii.gz",
    5: "pancreatic_duct.nii.gz",
    6: "common_bile_duct.nii.gz",
}

DEFAULT_MERLIN_FINDINGS = [
    "intrahepatic and extrahepatic biliary ductal dilatation",
    "pancreatic head or uncinate process mass",
    "pancreatic duct dilatation",
    "gallbladder distension",
    "gallstones or choledocholithiasis",
    "focal hepatic mass or liver metastasis",
    "hepatic steatosis or fatty liver",
    "cirrhosis or nodular liver contour",
    "portal vein or superior mesenteric vein thrombosis",
    "splenomegaly",
    "ascites or free intraperitoneal fluid",
    "retroperitoneal or peripancreatic lymphadenopathy",
    "pleural effusion",
    "bibasilar pulmonary atelectasis",
    "hydronephrosis",
    "simple renal cyst",
    "adrenal nodule or hyperplasia",
    "abdominal aortic atherosclerosis",
    "bowel obstruction",
    "peritoneal carcinomatosis",
]


def run_nnunet_panorama_local(nii_bytes: bytes, device: str = "gpu") -> tuple[dict, bytes]:
    """Run DKFZ PANORAMA ResEncUNet-L (Lancet Oncology 2026) 6-class 3D segmentation in /dev/shm."""
    import numpy as np
    import SimpleITK as sitk
    import torch
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor

    m_folder = _resolve_weight_path("panorama/Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres")
    if not (m_folder / "fold_all/checkpoint_final.safetensors").is_file():
        raise RuntimeError(f"PANORAMA ResEncUNet-L checkpoint not found at {m_folder}")

    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcpan_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_dir = tmp / "in"
        out_dir = tmp / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        in_f = in_dir / "case_0000.nii.gz"
        in_f.write_bytes(nii_bytes)

        predictor = nnUNetPredictor(
            tile_step_size=0.5,
            use_gaussian=True,
            use_mirroring=False,
            perform_everything_on_device=(dev.type == "cuda"),
            device=dev,
            verbose=False,
            verbose_preprocessing=False,
            allow_tqdm=False,
        )
        predictor.initialize_from_trained_model_folder(
            str(m_folder), use_folds=("all",), checkpoint_name="checkpoint_final.safetensors",
        )
        predictor.predict_from_files(
            [[str(in_f)]], [str(out_dir / "case.nii.gz")],
            save_probabilities=False, overwrite=True,
            num_processes_preprocessing=1, num_processes_segmentation_export=1,
        )
        seg_sitk = sitk.ReadImage(str(out_dir / "case.nii.gz"))
        seg_arr = sitk.GetArrayViewFromImage(seg_sitk)

        tar_buf = io.BytesIO()
        exported = []
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for lbl_val, fname in PANORAMA_LABELS.items():
                sub = (seg_arr == lbl_val).astype(np.uint8)
                if int(sub.sum()) == 0:
                    continue
                m_im = sitk.GetImageFromArray(sub)
                m_im.CopyInformation(seg_sitk)
                out_p = tmp / fname
                sitk.WriteImage(m_im, str(out_p), useCompression=True)
                tf.add(str(out_p), arcname=fname)
                exported.append(fname)
        tb = tar_buf.getvalue()
        return {"ok": True, "model": "nnUNet_PANORAMA_ResEncUNetL_fold_all", "license": "CC-BY-NC-4.0 (research/personal)", "masks": exported, "payload_bytes": len(tb)}, tb


def run_nnunet_panther_mr_local(nii_bytes: bytes, device: str = "gpu") -> tuple[dict, bytes]:
    """Run DKFZ PANTHER Challenge 1st-Place Winner (CC-BY-4.0, MedIA 2026) T1w CE MRI Pancreatic Tumor 3D ResEncUNet-L in /dev/shm."""
    import numpy as np
    import SimpleITK as sitk
    import torch
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor

    w_root = _resolve_weight_path("panther_mr")
    if not (w_root / "fold_0/checkpoint_best.pth").is_file():
        raise RuntimeError(f"PANTHER MRI checkpoint not found at {w_root}")

    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcpanther_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        ext_tr = tmp / "ext_trainer"
        ext_tr.mkdir(mode=0o700)
        (ext_tr / "nnUNetTrainer1e3.py").write_text(
            "from nnunetv2.training.nnUNetTrainer.nnUNetTrainer import nnUNetTrainer\n"
            "class nnUNetTrainer1e3(nnUNetTrainer):\n    pass\n",
            encoding="utf-8",
        )
        os.environ["nnUNet_extTrainer"] = str(ext_tr)
        in_dir = tmp / "in"
        out_dir = tmp / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        in_f = in_dir / "case_0000.nii.gz"
        in_f.write_bytes(nii_bytes)

        predictor = nnUNetPredictor(
            tile_step_size=0.5,
            use_gaussian=True,
            use_mirroring=False,
            perform_everything_on_device=(dev.type == "cuda"),
            device=dev,
            verbose=False,
            verbose_preprocessing=False,
            allow_tqdm=False,
        )
        predictor.initialize_from_trained_model_folder(
            str(w_root), use_folds=(0,), checkpoint_name="checkpoint_best.pth",
        )
        predictor.predict_from_files(
            [[str(in_f)]], [str(out_dir / "case.nii.gz")],
            save_probabilities=False, overwrite=True,
            num_processes_preprocessing=1, num_processes_segmentation_export=1,
        )
        seg_sitk = sitk.ReadImage(str(out_dir / "case.nii.gz"))
        seg_arr = sitk.GetArrayFromImage(seg_sitk)

        tar_buf = io.BytesIO()
        exported = []
        mask_defs = [
            ("mr_pancreatic_tumor.nii.gz", (seg_arr == 1)),
            ("mr_pancreas_parenchyma.nii.gz", (seg_arr == 2)),
            ("mr_pancreas_whole.nii.gz", (seg_arr == 1) | (seg_arr == 2)),
        ]
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for fname, b_arr in mask_defs:
                sub = b_arr.astype(np.uint8)
                if int(sub.sum()) == 0:
                    continue
                m_im = sitk.GetImageFromArray(sub)
                m_im.CopyInformation(seg_sitk)
                out_p = tmp / fname
                sitk.WriteImage(m_im, str(out_p), useCompression=True)
                tf.add(str(out_p), arcname=fname)
                exported.append(fname)
        tb = tar_buf.getvalue()
        return {"ok": True, "model": "nnUNet_PANTHER_Task1_T1CE_MRI_ResEncUNetL", "license": "CC-BY-4.0", "masks": exported, "payload_bytes": len(tb)}, tb


def run_merlin_3d_local(nii_bytes: bytes, custom_findings: list[str] | None = None) -> tuple[dict, bytes]:
    """Run Stanford Merlin (Nature 2026, MIT License) 3D Abdominal CT Foundation VLM zero-shot finding screen in /dev/shm."""
    import torch
    from merlin import Merlin
    from merlin.data.monai_transforms import ImageTransforms

    findings = [str(f).strip() for f in (custom_findings or DEFAULT_MERLIN_FINDINGS) if str(f).strip()][:32]
    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")

    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcmerlin_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_nii = tmp / "scan.nii.gz"
        in_nii.write_bytes(nii_bytes)

        vol_t = ImageTransforms({"image": str(in_nii)})["image"].unsqueeze(0).to(dev)
        model = Merlin().to(dev)
        model.eval()

        pos_prompts = [f"there is {f}." for f in findings]
        neg_prompts = [f"no {f}." for f in findings]
        all_prompts = pos_prompts + neg_prompts

        with torch.no_grad():
            img_feat, _ehr_feat, txt_feat = model(vol_t, all_prompts)
            scale = model.model.logit_scale.exp().clamp(max=100.0)
            sims = (img_feat @ txt_feat.T)[0]  # [2N]
            n = len(findings)
            pos_s = sims[:n]
            neg_s = sims[n:]
            logits_pair = torch.stack([scale * pos_s, scale * neg_s], dim=-1)
            probs = torch.softmax(logits_pair, dim=-1)[:, 0].cpu().numpy()
            pos_raw = pos_s.cpu().numpy()
            neg_raw = neg_s.cpu().numpy()

        ranked = []
        for idx, f_name in enumerate(findings):
            ranked.append(dict(
                finding=f_name,
                contrastive_probability=round(float(probs[idx]), 4),
                cosine_pos=round(float(pos_raw[idx]), 4),
                cosine_neg=round(float(neg_raw[idx]), 4),
                cosine_margin=round(float(pos_raw[idx] - neg_raw[idx]), 4),
            ))
        ranked.sort(key=lambda x: x["contrastive_probability"], reverse=True)
        return {"ok": True, "model": "stanford_merlin_3d_vlm_nature2026", "license": "MIT", "findings": ranked}, b""


def run_vlm_dual_ocr_local(img_bytes: bytes, suffix: str = ".png") -> tuple[dict, bytes]:
    """Run offline Dual-Channel Consensus Extraction: Channel A (RapidOCR) + Channel B (Qwen2.5-VL-3B-Instruct Apache-2.0) in /dev/shm."""
    import re
    import torch
    from PIL import Image
    from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration

    ocr_meta, _ = run_ocr_local(img_bytes, suffix=suffix)
    w_root = _resolve_weight_path("qwen25vl")
    if not (w_root / "config.json").is_file():
        raise RuntimeError(f"Qwen2.5-VL-3B-Instruct weights not found at {w_root}")

    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if dev.type == "cuda" else torch.float32
    os.environ.setdefault("TRITON_CACHE_DIR", "/dev/shm/mc_triton")
    processor = AutoProcessor.from_pretrained(str(w_root), min_pixels=256 * 28 * 28, max_pixels=1280 * 28 * 28)
    model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
        str(w_root), torch_dtype=dtype, attn_implementation="sdpa",
    ).to(dev)
    model.eval()

    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    prompt = (
        "Read this medical document carefully. Output ONLY valid JSON with keys: "
        '{"document_type": "lab_slip|pathology|operative|imaging|other", '
        '"date": "YYYY-MM-DD or empty", '
        '"labs": [{"test": "exact test name", "value": "exact numeric/string result", "unit": "unit"}], '
        '"key_findings": "concise verbatim summary"}. Do not guess unreadable digits.'
    )
    messages = [{"role": "user", "content": [{"type": "image", "image": im}, {"type": "text", "text": prompt}]}]
    text_in = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = processor(text=[text_in], images=[im], padding=True, return_tensors="pt").to(dev)
    with torch.no_grad():
        gen_ids = model.generate(**inputs, max_new_tokens=768, do_sample=False)
    gen_trim = [out_ids[len(in_ids):] for in_ids, out_ids in zip(inputs.input_ids, gen_ids)]
    raw_vlm = processor.batch_decode(gen_trim, skip_special_tokens=True)[0].strip()

    vlm_json = {}
    m_j = re.search(r"\{[\s\S]*\}", raw_vlm)
    if m_j:
        try:
            vlm_json = json.loads(m_j.group(0))
        except Exception:
            vlm_json = {"raw_output": raw_vlm}

    return {
        "ok": True,
        "channel_a_rapidocr": ocr_meta,
        "channel_b_vlm": {"model": "Qwen2.5-VL-3B-Instruct", "license": "Apache-2.0", "parsed": vlm_json, "raw": raw_vlm},
    }, b""


def handle_one(header: dict, payload: bytes) -> tuple[dict, bytes]:
    action = header.get("action")
    if action == "ping":
        return probe_gpu(), b""
    if action == "totalseg":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_totalseg_local(
            payload,
            task=str(header.get("task", "total")),
            fast=bool(header.get("fast", False)),
            roi_subset=header.get("roi_subset"),
            device=dev,
        )
    if action == "monai_pancreas_tumor":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_monai_pancreas_tumor_local(payload, device=dev)
    if action == "nnunet_panorama":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_nnunet_panorama_local(payload, device=dev)
    if action == "nnunet_panther_mr":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_nnunet_panther_mr_local(payload, device=dev)
    if action == "merlin_3d":
        info = probe_gpu()
        if not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: Merlin 3D VLM requires CUDA on GPU worker")
        return run_merlin_3d_local(payload, custom_findings=header.get("custom_findings"))
    if action == "vlm_dual_ocr":
        return run_vlm_dual_ocr_local(payload, suffix=str(header.get("suffix", ".png")))
    if action == "xray_18":
        return run_xray_18_local(payload)
    if action == "ocr":
        return run_ocr_local(payload, suffix=str(header.get("suffix", ".png")))
    raise ValueError(f"unknown gpu worker action: {action}")


def main():
    os.umask(0o077)
    if os.environ.get("SSH_ORIGINAL_COMMAND"):
        sys.exit(126)
    raw_out = sys.stdout.buffer
    try:
        header, payload = read_packet(sys.stdin.buffer)
        with contextlib.redirect_stdout(sys.stderr):
            meta, out_bytes = handle_one(header, payload)
        write_packet(raw_out, meta, out_bytes)
    except Exception as exc:
        write_packet(raw_out, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, b"")
        sys.exit(1)


if __name__ == "__main__":
    main()
