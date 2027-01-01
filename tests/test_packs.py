import contextlib, errno, hashlib, io, json, os, shlex, struct, subprocess, sys, tarfile, tempfile, threading, time, types, unittest, zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch
import numpy as np
import SimpleITK as sitk
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import cli, packs, profiles, viewer
from medcare_engine.viewer import ENGINE_ROOT

GPU_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/gpu").resolve())
if GPU_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, GPU_PLUGIN_DIR)
from medcare_gpu_plugin import client as gpu_client, worker as gpu_worker  # noqa: E402


def _write_ct_16(study_dir: Path) -> None:
    study_dir.mkdir(parents=True, exist_ok=True)
    st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
    for idx in range(16):
        d = Dataset()
        d.file_meta = FileMetaDataset()
        d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = CTImageStorage
        d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        d.PatientID, d.PatientName = "SYN16", "Synthetic^Sixteen"
        d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = st_uid, se_uid, ref_uid
        d.StudyDate, d.StudyTime, d.StudyID = "20260301", "090000", "1"
        d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 1, idx + 1
        d.Rows = d.Columns = 8
        d.PixelSpacing = [1.0, 1.0]
        d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
        d.BitsAllocated = d.BitsStored = 16
        d.HighBit, d.PixelRepresentation = 15, 0
        d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 1.0, -1000.0, "HU"
        d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        d.ImagePositionPatient = [0, 0, float(idx * 2)]
        d.PixelData = bytes([100, 4] * 64)
        d.save_as(study_dir / f"im_{idx + 1:02d}.dcm", enforce_file_format=True)


def _write_valid_pth_zip(out_path: Path, payload: bytes = b"VERIFIED_NNUNET_CKPT") -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("archive/version", "3\n")
        zf.writestr("archive/data.pkl", payload)
    out_path.write_bytes(buf.getvalue())


def _populate_totalseg_spec(results_dir: Path, did: int, slug: str, trainer: str, plans: str, model: str, fold: int = 0) -> None:
    tr = results_dir / f"Dataset{did:03d}_{slug}" / f"{trainer}__{plans}__{model}"
    (tr / f"fold_{fold}").mkdir(parents=True, exist_ok=True)
    (tr / "dataset.json").write_text('{"labels":{}}', encoding="utf-8")
    (tr / "plans.json").write_text(json.dumps({"plans_name": plans}), encoding="utf-8")
    _write_valid_pth_zip(tr / f"fold_{fold}/checkpoint_final.pth")


def _write_nnunet_safetensors(out_path: Path) -> None:
    """Write a spec-compliant `nnunetv2-checkpoint` `.safetensors` binary with F32 weights + tagged JSON state."""
    w_bytes = np.array([1.5, -2.0, 3.25, 0.5], dtype="<f4").tobytes()
    state_json = json.dumps({
        "trainer_name": "nnUNetTrainer",
        "init_args": {"configuration": "3d_fullres"},
        "inference_allowed_mirroring_axes": {"$type": "tuple", "items": [0, 1, 2]},
        "network_weights": {"$type": "OrderedDict", "items": [["conv.weight", {"$type": "tensor", "name": "conv.weight"}]]},
    }).encode("utf-8")
    header = {
        "__metadata__": {
            "format": json.dumps("nnunetv2-checkpoint"),
            "format_version": json.dumps(1),
            "trainer_name": json.dumps("nnUNetTrainer"),
        },
        "conv.weight": {"dtype": "F32", "shape": [2, 2], "data_offsets": [0, len(w_bytes)]},
        "__nnunet_checkpoint_state__": {"dtype": "U8", "shape": [len(state_json)], "data_offsets": [len(w_bytes), len(w_bytes) + len(state_json)]},
    }
    hdr_b = json.dumps(header).encode("utf-8")
    out_path.write_bytes(struct.pack("<Q", len(hdr_b)) + hdr_b + w_bytes + state_json)


class _FakeCudaTensor:
    """Simulates a CUDA tensor that raises TypeError on direct NumPy conversion unless .detach().cpu() is called first."""
    def __init__(self, arr, on_cuda: bool = True):
        self._arr = np.asarray(arr)
        self._on_cuda = on_cuda

    def detach(self):
        return _FakeCudaTensor(self._arr, on_cuda=self._on_cuda)

    def cpu(self):
        return _FakeCudaTensor(self._arr, on_cuda=False)

    def numpy(self):
        if self._on_cuda:
            raise TypeError("can't convert cuda:0 device type tensor to numpy. Use Tensor.cpu() first.")
        return self._arr

    def __array__(self, dtype=None):
        if self._on_cuda:
            raise TypeError("can't convert cuda:0 device type tensor to numpy. Use Tensor.cpu() first.")
        return np.asarray(self._arr, dtype=dtype) if dtype is not None else self._arr


class ModelPacksAndGpuExpansionTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in (
            "MEDCARE_PROFILE", "MEDCARE_HARDWARE_TIER", "MEDCARE_HARDWARE_PROFILE_JSON",
            "MEDCARE_MODEL_ROOT", "MEDCARE_ALLOWED_MODEL_ROOTS", "MEDCARE_ALLOW_NONCOMMERCIAL", "MEDCARE_COMMERCIAL_ONLY",
            "MEDCARE_PATIENT_DIR", "MEDCARE_MOUNT", "MEDCARE_VM_CONFIG", "MEDCARE_INSTALL_DEST",
            "TOTALSEG_HOME_DIR", "TOTALSEG_WEIGHTS_PATH", "MEDCARE_PACK_PYTHON",
            "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HF_HUB_OFFLINE", "MEDCARE_OFFLINE", "MEDCARE_GPU_SSH",
        ):
            os.environ.pop(k, None)

    def _cli_json(self, argv: list[str]) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main([*argv, "--json"])
        return json.loads(buf.getvalue())

    def test_catalog_notices_panorama_panther_spinenet_and_medsam2_metadata(self):
        all_res = self._cli_json(["pack", "list", "--tier", "all"])
        self.assertEqual([p["id"] for p in all_res["packs"]], list(packs.REQUIRED_PACK_IDS))
        gm = self._cli_json(["pack", "inspect", "general-multimodal-gpu"])
        self.assertIn("wanglab/MedSAM2", gm["noncommercial_models"])

        hb = self._cli_json(["pack", "inspect", "hepatobiliary-gpu"])
        by_m = {m["model_id"]: m for m in hb["models"]}
        self.assertEqual(by_m["MIC-DKFZ/nnUNet_panorama"]["spdx_license"], "CC-BY-NC-SA-4.0")
        self.assertEqual(by_m["MIC-DKFZ/nnUNet_panorama"]["pinned_revision"], "d348a65ed375e28cde517514bcfc117fcc41f485")
        self.assertEqual(by_m["MIC-DKFZ/PANTHER_Task1_T1CE_MRI"]["upstream"], "https://zenodo.org/records/17212158")

        sp = self._cli_json(["pack", "inspect", "spine-mri-gpu"])
        self.assertIn("code and pretrained weights", sp["license_note"])

        notices = (ENGINE_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("CC-BY-NC-SA-4.0", notices)
        self.assertIn("17212158", notices)
        self.assertNotIn("13715924", notices)
        self.assertIn("Qwen Research License", notices)
        self.assertIn("both code and pretrained weights", notices)

    def test_word_boundaries_shell_quoting_and_activation_vs_preconfigure(self):
        c_plain = self.base / "case with spaces $HOME"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_plain), orca_bot_dir="", server_name="medcare"))
        (c_plain / "records/timeline.md").write_text(
            "# Notes\n- Discharge instructions recorded after mobile visit; cervical lymph node benign; cardiac implant stable.\n",
            encoding="utf-8",
        )
        (c_plain / "inbox/visit.m4a").write_bytes(b"FAKEAUDIO")
        rec_plain = self._cli_json(["pack", "recommend", str(c_plain), "--hardware", "cpu"])
        self.assertEqual(rec_plain["case_inspection"]["detected_specialties"], ["voice"])
        vc_cmd = next(p for p in rec_plain["recommended_packs"] if p["id"] == "voice-clinic-cpu")["enable_command"]
        self.assertEqual(shlex.split(vc_cmd)[3], str(c_plain.resolve()))

        c_sp = self.base / "case spine"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_sp), orca_bot_dir="", server_name="medcare"))
        (c_sp / "state/imaging_index.json").write_text(
            json.dumps({"series": [{"modality": "MR", "description": "Lumbar Spine Sagittal T2 Pfirrmann L4-L5"}]}),
            encoding="utf-8",
        )
        rec_cpu_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "cpu", "--allow-noncommercial"])
        sp_def = next(p for p in rec_cpu_nc["optional_gpu_upgrades"] if p["id"] == "spine-mri-gpu")
        self.assertFalse(sp_def["activation_ready"])
        self.assertIsNone(sp_def["enable_command"])
        self.assertIsNotNone(sp_def["preconfigure_command"])

        rec_gpu_no_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g"])
        for item in [*rec_gpu_no_nc["recommended_packs"], *rec_gpu_no_nc["optional_gpu_upgrades"]]:
            self.assertEqual(item["enable_command"] is not None, item["activation_ready"])

    def test_unrounded_memory_thresholds_uma_tiers_and_declared_default(self):
        c_hb = self.base / "case_hpb"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_hb), orca_bot_dir="", server_name="medcare"))
        (c_hb / "records/timeline.md").write_text("# Notes\n- Pancreatic head PDAC CT and lumbar spine MRI.\n", encoding="utf-8")
        (c_hb / "state/imaging_index.json").write_text('{"modalities":["CT","MR"]}', encoding="utf-8")

        with patch("medcare_engine.packs._read_host_ram_gib", return_value=32.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("subprocess.check_output", return_value=b"GPU, 16383\n"):
            hw_edge = packs.detect_hardware_tier()
            self.assertEqual(hw_edge["detected_tier"], "gpu-sub16g")
            self.assertEqual(hw_edge["memory_source"], "measured")
            self.assertLess(hw_edge["vram_gib"], 16.0)
            rec_edge = packs.recommend_packs(c_hb, hardware="auto")
            self.assertIn("hepatobiliary-gpu", [p["id"] for p in rec_edge["optional_gpu_upgrades"]])

        # Operator MEDCARE_HARDWARE_PROFILE_JSON without memory_source MUST default to 'declared'
        for uma_val, exp_tier in [(31.99, "uma-sub32g"), (32.0, "uma-32g"), (64.0, "uma-64g"), (128.0, "uma-128g")]:
            with patch.dict(os.environ, {"MEDCARE_HARDWARE_PROFILE_JSON": json.dumps({
                "memory_architecture": "unified_uma", "uma_gib": uma_val, "host_ram_gib": uma_val,
            })}):
                hw_u = packs.detect_hardware_tier()
                self.assertEqual(hw_u["detected_tier"], exp_tier)
                self.assertEqual(hw_u["memory_source"], "declared")

        with patch("medcare_engine.packs._read_host_ram_gib", return_value=64.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("subprocess.check_output", return_value=b"NVIDIA GB10, [N/A]\n"), \
             patch("medcare_engine.packs._verified_uma_from_sysfs", return_value=(57.6, "estimated")):
            hw_est = packs.detect_hardware_tier()
            self.assertEqual(hw_est["detected_tier"], "uma-32g")
            self.assertEqual(hw_est["memory_source"], "estimated")

    def test_preresolve_medcare_home_dual_gates_and_multiprofile_mounted_vlm_ocr(self):
        ws = self.base / "real_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        _write_ct_16(ws / "raw/CT16")
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))

        sym_anc = self.base / "sym_anc"
        sym_anc.symlink_to(self.base)
        with self.assertRaises(ValueError):
            packs.inspect_case(sym_anc / "real_ws")

        os.environ["MEDCARE_HOME"] = str(ws / "state")
        cat = viewer.catalog()
        tok, sid = cat["token"], cat["series"][0]["series"]

        m_sitk = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.uint8))
        m_sitk.SetSpacing([1.0, 1.0, 2.0])
        tmp_mask = self.base / "pdac_lesion.nii.gz"
        sitk.WriteImage(m_sitk, str(tmp_mask), useCompression=True)
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            tf.add(str(tmp_mask), arcname="pdac_lesion.nii.gz")
        tar_bytes = tar_buf.getvalue()

        cache_dir = (ws / "state/totalseg" / tok / f"{sid}_panorama_resenc")
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "pdac_lesion.nii.gz").write_bytes(tmp_mask.read_bytes())
        (cache_dir / ".complete").write_text("ok\n", encoding="utf-8")

        # Pre-resolve MEDCARE_HOME ancestor symlink MUST fail BEFORE viewer.home() resolves it!
        self._cli_json(["pack", "enable", str(ws), "hepatobiliary-gpu"])
        with patch.dict(os.environ, {"MEDCARE_HOME": str(sym_anc / "real_ws/state")}):
            with self.assertRaises(ValueError):
                gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")

        # Personal/family default enables worker + local cache without extra flags; commercial-only env/remote disables it
        self.assertTrue(gpu_worker.is_worker_noncommercial_enabled())
        gpu_worker.require_worker_noncommercial_opt_in("nnunet_panorama")
        res_cached = gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")
        self.assertEqual(res_cached["backend"], "cached")
        self.assertTrue(res_cached["spdx_license"].startswith("CC-BY-NC-SA-4.0"))

        for co_env in ({"MEDCARE_COMMERCIAL_ONLY": "1"}, {"MEDCARE_ALLOW_NONCOMMERCIAL": "0"}):
            with patch.dict(os.environ, co_env):
                self.assertFalse(gpu_worker.is_worker_noncommercial_enabled())
                with self.assertRaises(PermissionError):
                    gpu_worker.require_worker_noncommercial_opt_in("nnunet_panorama")
                with self.assertRaises(PermissionError):
                    gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")
        with patch.object(gpu_client, "_ssh_call", return_value=({"ok": True, "noncommercial_runtime_enabled": False}, b"")):
            with self.assertRaises(PermissionError):
                gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama", plugin_cfg={"ssh": "medcare-gpu@gpu-host"})

        (cache_dir / ".complete").unlink()
        with patch.object(gpu_client, "_ssh_call", side_effect=lambda _g, hdr, _p=b"", timeout=600: (
            ({"ok": True, "noncommercial_runtime_enabled": True}, b"") if hdr["action"] == "ping" else ({"ok": True}, tar_bytes)
        )):
            res_rem = gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama", plugin_cfg={"ssh": "medcare-gpu@gpu-host"})
            self.assertEqual(res_rem["backend"], "remote_dgx_spark_gpu")

        # Multi-profile mounted vlm_dual_intake (MEDCARE_HOME + MEDCARE_MOUNT + MEDCARE_PROFILE, no MEDCARE_PATIENT_DIR):
        # MUST read mnt/profiles/case-beta/inbox/slip.png and NEVER leak top-level mnt/inbox/slip.png!
        mp_ws = self.base / "mp_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(mp_ws), orca_bot_dir="", server_name="medcare"))
        profiles.init_profile(mp_ws, "case-alpha", name="Alpha", sex="M", birth_year=1960, root=".", set_default=True)
        profiles.init_profile(mp_ws, "case-beta", name="Beta", sex="F", birth_year=1964, set_default=True)
        self._cli_json(["pack", "enable", str(mp_ws), "hepatobiliary-gpu", "--profile", "case-beta", "--allow-noncommercial"])

        mnt_root = self.base / "nfs_mount"
        (mnt_root / "inbox").mkdir(parents=True)
        (mnt_root / "inbox/slip.png").write_bytes(b"TOP_WRONG_SLIP")
        (mnt_root / "profiles/case-beta/inbox").mkdir(parents=True)
        (mnt_root / "profiles/case-beta/inbox/slip.png").write_bytes(b"BETA_ONLY_SLIP")

        seen_payloads = []
        def _fake_vlm(img_b, suffix=".png", allow_noncommercial=False):
            seen_payloads.append(img_b)
            return {
                "ok": True,
                "channel_a_rapidocr": {"text": "ALT\t42\tU/L 0-40"},
                "channel_b_vlm": {"parsed": {"document_type": "lab_slip", "labs": [{"test": "ALT", "value": "42", "unit": "U/L"}]}},
            }, b""

        with patch.dict(os.environ, {
            "MEDCARE_HOME": str(mp_ws / "profiles/case-beta/state"),
            "MEDCARE_MOUNT": str(mnt_root),
            "MEDCARE_PROFILE": "case-beta",
            "MEDCARE_ALLOW_NONCOMMERCIAL": "1",
        }), patch.object(gpu_worker, "run_vlm_dual_ocr_local", side_effect=_fake_vlm):
            vlm_beta = gpu_client.vlm_dual_intake("slip.png")
            self.assertEqual(vlm_beta["agreed_count"], 1)
            self.assertEqual(seen_payloads, [b"BETA_ONLY_SLIP"])

            # Dedicated PROFILE marker mismatch on mount MUST fail closed
            (mnt_root / "PROFILE").write_text("case-alpha\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                gpu_client.vlm_dual_intake("slip.png")

        # Local unmounted default-profile fallback (MEDCARE_HOME=<mp_ws>/state, NO MEDCARE_PROFILE/MOUNT/PATIENT_DIR):
        # Consent AND inbox MUST bind to the exact same default profile (`case-beta`), NEVER accepting unprofiled/alpha state!
        (mp_ws / "inbox").mkdir(exist_ok=True)
        (mp_ws / "inbox/slip.png").write_bytes(b"ALPHA_TOP_SLIP")
        (mp_ws / "profiles/case-beta/inbox").mkdir(parents=True, exist_ok=True)
        (mp_ws / "profiles/case-beta/inbox/slip.png").write_bytes(b"LOCAL_BETA_SLIP")
        self._cli_json(["pack", "disable", str(mp_ws), "hepatobiliary-gpu", "--profile", "case-beta"])
        self._cli_json(["pack", "enable", str(mp_ws), "hepatobiliary-gpu", "--profile", "case-alpha", "--allow-noncommercial"])
        (mp_ws / "state/packs.json").write_text(json.dumps({
            "schema": packs.STATE_SCHEMA,
            "profile": None,
            "enabled_packs": ["core-cpu", "hepatobiliary-gpu"],
            "pack_configs": {"hepatobiliary-gpu": {"allow_noncommercial": True}},
        }), encoding="utf-8")

        seen_payloads.clear()
        with patch.dict(os.environ, {"MEDCARE_HOME": str(mp_ws / "state"), "MEDCARE_ALLOW_NONCOMMERCIAL": "1"}):
            with self.assertRaises(PermissionError):
                gpu_client.vlm_dual_intake("slip.png")

        self._cli_json(["pack", "enable", str(mp_ws), "hepatobiliary-gpu", "--profile", "case-beta", "--allow-noncommercial"])
        with patch.dict(os.environ, {"MEDCARE_HOME": str(mp_ws / "state"), "MEDCARE_ALLOW_NONCOMMERCIAL": "1"}), \
             patch.object(gpu_worker, "run_vlm_dual_ocr_local", side_effect=_fake_vlm):
            vlm_def = gpu_client.vlm_dual_intake("slip.png")
            self.assertEqual(vlm_def["agreed_count"], 1)
            self.assertEqual(seen_payloads, [b"LOCAL_BETA_SLIP"])

        # Custom manifest profile root (`nested/custom`):
        # Case A (MEDCARE_PATIENT_DIR + legacy global MEDCARE_HOME=<mp_ws>/state) AND
        # Case B (no MEDCARE_PATIENT_DIR, direct MEDCARE_HOME=<mp_ws>/nested/custom/state + MEDCARE_PROFILE=case-custom)
        profiles.init_profile(mp_ws, "case-custom", name="Custom", sex="M", birth_year=1972, root="nested/custom", set_default=True)
        (mp_ws / "nested/custom/inbox").mkdir(parents=True, exist_ok=True)
        (mp_ws / "nested/custom/inbox/slip.png").write_bytes(b"CUSTOM_ROOT_SLIP")
        (mp_ws / "state/packs.json").write_text(json.dumps({
            "schema": packs.STATE_SCHEMA,
            "profile": None,
            "enabled_packs": ["core-cpu"],
            "pack_configs": {},
        }), encoding="utf-8")
        self._cli_json(["pack", "enable", str(mp_ws), "hepatobiliary-gpu", "--allow-noncommercial"])

        seen_payloads.clear()
        with patch.dict(os.environ, {
            "MEDCARE_PATIENT_DIR": str(mp_ws),
            "MEDCARE_HOME": str(mp_ws / "state"),
            "MEDCARE_ALLOW_NONCOMMERCIAL": "1",
        }), patch.object(gpu_worker, "run_vlm_dual_ocr_local", side_effect=_fake_vlm):
            res_ca = gpu_client.vlm_dual_intake("slip.png")
            self.assertEqual(res_ca["agreed_count"], 1)
            self.assertEqual(seen_payloads, [b"CUSTOM_ROOT_SLIP"])

        seen_payloads.clear()
        with patch.dict(os.environ, {
            "MEDCARE_HOME": str(mp_ws / "nested/custom/state"),
            "MEDCARE_PROFILE": "case-custom",
            "MEDCARE_ALLOW_NONCOMMERCIAL": "1",
        }), patch.object(gpu_worker, "run_vlm_dual_ocr_local", side_effect=_fake_vlm):
            res_cb = gpu_client.vlm_dual_intake("slip.png")
            self.assertEqual(res_cb["agreed_count"], 1)
            self.assertEqual(seen_payloads, [b"CUSTOM_ROOT_SLIP"])
        with patch.dict(os.environ, {
            "MEDCARE_HOME": str(mp_ws / "nested/custom/state"),
            "MEDCARE_PROFILE": "case-alpha",
            "MEDCARE_ALLOW_NONCOMMERCIAL": "1",
        }):
            with self.assertRaises(ValueError):
                gpu_client.vlm_dual_intake("slip.png")

        # Exact MEDCARE_HOME path consistency with viewer.home() (no expanduser/strip divergence on literal '~')
        tilde_cwd = self.base / "tilde_cwd"
        tilde_cwd.mkdir(mode=0o700)
        (tilde_cwd / "~").symlink_to(ws)
        old_cwd = os.getcwd()
        os.chdir(tilde_cwd)
        try:
            with patch.dict(os.environ, {"MEDCARE_HOME": "~/state"}):
                with self.assertRaises(ValueError):
                    packs.validated_runtime_state_dir()
        finally:
            os.chdir(old_cwd)

    def test_panorama_safetensors_dints_cuda_tensors_totalseg_fallback_and_qwen_processor_template(self):
        mroot = self.base / "models_ro"
        monai_d = mroot / "monai_bundles/pancreas_ct_dints_segmentation/models"
        monai_d.mkdir(parents=True)
        (monai_d / "search_code_18590.json").write_text(
            json.dumps({"arch_code_a": [[1, 0], [0, 1]], "arch_code_c": [[0, 1], [1, 0]], "node_a": [1, 1]}),
            encoding="utf-8",
        )
        (monai_d / "model.safetensors").write_bytes(b"FAKE_ST")

        # Populate teeth + craniofacial_structures (113->115->298) in shared mroot, but OMIT 305 (vertebrae_body) from mroot
        ts_res = mroot / "totalsegmentator/nnunet/results"
        _populate_totalseg_spec(ts_res, 113, "ToothFairy3", "nnUNetTrainer_onlyMirror01", "nnUNetPlans", "3d_lowres_high")
        _populate_totalseg_spec(ts_res, 115, "mandible", "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres")
        _populate_totalseg_spec(ts_res, 298, "TotalSegmentator_total_6mm_1559subj", "nnUNetTrainer_4000epochs_NoMirroring", "nnUNetPlans", "3d_fullres")

        # Real nnunetv2-checkpoint `checkpoint_final.safetensors` inside PANORAMA fold_all!
        pan_d = mroot / "panorama/Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres"
        (pan_d / "fold_all").mkdir(parents=True)
        (pan_d / "dataset.json").write_text("{}", encoding="utf-8")
        (pan_d / "plans.json").write_text("{}", encoding="utf-8")
        _write_nnunet_safetensors(pan_d / "fold_all/checkpoint_final.safetensors")

        ptr_d = mroot / "panther_mr"
        (ptr_d / "fold_0").mkdir(parents=True)
        (ptr_d / "dataset.json").write_text("{}", encoding="utf-8")
        (ptr_d / "plans.json").write_text("{}", encoding="utf-8")
        _write_valid_pth_zip(ptr_d / "fold_0/checkpoint_best.pth", b"PANTHER_PTH")

        # Shared Qwen has whitespace-only chat_template.jinja coexisting with valid chat_template.json:
        # Per Transformers v4.51.3 file-existence precedence, MUST reject sq (NEVER fall back to sq/chat_template.json)!
        sq = mroot / "qwen25vl"
        sq.mkdir(parents=True)
        for fn, body in [
            ("config.json", "{}"), ("preprocessor_config.json", "{}"),
            ("tokenizer_config.json", '{"chat_template":"{{ messages }}"}'), ("tokenizer.json", "{}"),
            ("chat_template.jinja", "   \n\t  "),
            ("chat_template.json", '{"chat_template":"{% for m in messages %}{{ m.content }}{% endfor %}"}'),
            ("model.safetensors", "SAFEWEIGHTS"),
        ]:
            (sq / fn).write_text(body, encoding="utf-8")

        packs.write_models_manifest(mroot)
        os.chmod(mroot, 0o555)
        self.addCleanup(lambda: os.chmod(mroot, 0o700))

        # Verify real safetensors binary checkpoint decoding without pickle
        decoded_ck = gpu_worker.load_nnunet_safetensors_checkpoint(
            pan_d / "fold_all/checkpoint_final.safetensors",
            keys=("network_weights", "trainer_name", "init_args", "inference_allowed_mirroring_axes"),
            as_torch=False,
        )
        self.assertEqual(decoded_ck["trainer_name"], "nnUNetTrainer")
        self.assertEqual(decoded_ck["init_args"]["configuration"], "3d_fullres")
        self.assertEqual(decoded_ck["inference_allowed_mirroring_axes"], (0, 1, 2))
        np.testing.assert_allclose(decoded_ck["network_weights"]["conv.weight"], np.array([[1.5, -2.0], [3.25, 0.5]], dtype=np.float32))

        def_home = self.base / "gpu_home"
        local_ts = def_home / ".totalsegmentator/nnunet/results"
        # Populate Dataset305 with ONLY checkpoint_final.safetensors (missing checkpoint_final.pth!) -> TotalSegmentator MUST reject!
        safets_fold = local_ts / "Dataset305_vertebrae_discs_1559subj/nnUNetTrainer_DASegOrd0__nnUNetPlans__3d_fullres/fold_0"
        safets_fold.mkdir(parents=True)
        (safets_fold.parent / "dataset.json").write_text("{}", encoding="utf-8")
        (safets_fold.parent / "plans.json").write_text("{}", encoding="utf-8")
        _write_nnunet_safetensors(safets_fold / "checkpoint_final.safetensors")

        with patch.dict(os.environ, {
            "HOME": str(def_home),
            "TOTALSEG_HOME_DIR": str(def_home / ".totalsegmentator"),
            "MEDCARE_MODEL_ROOT": str(mroot),
        }):
            st_p = gpu_worker.probe_gpu()
            self.assertTrue(st_p["panorama_resenc_ready"])
            self.assertEqual(gpu_worker.resolve_panorama_dir()[1], "checkpoint_final.safetensors")
            self.assertFalse(st_p["qwen25_vl_ready"])  # whitespace chat_template.jinja MUST NOT fall back to sq/chat_template.json!

            # Even WITH a valid manifest on def_home, safetensors-only TotalSegmentator Dataset305 (missing checkpoint_final.pth) MUST fail closed!
            gpu_worker.build_worker_models_manifest(def_home)
            with patch("subprocess.run") as mock_safets_only:
                with self.assertRaises(RuntimeError):
                    gpu_worker.run_totalseg_local(b"NII", task="vertebrae_body", fast=False, device="gpu")
                mock_safets_only.assert_not_called()

            # Add real checkpoint_final.pth + local qwen25vl with chat_template.json and regenerate worker manifest via build_worker_models_manifest!
            _write_valid_pth_zip(safets_fold / "checkpoint_final.pth", b"FAKE_PTH")
            dq = def_home / "qwen25vl"
            dq.mkdir()
            valid_qwen_tmpl = "{% for m in messages %}{{ m.content }}{% endfor %}"
            for fn, body in [
                ("config.json", "{}"), ("preprocessor_config.json", "{}"),
                ("tokenizer_config.json", "{}"), ("tokenizer.json", "{}"),
                ("chat_template.json", json.dumps({"chat_template": valid_qwen_tmpl})),
                ("model.safetensors", "SAFEWEIGHTS"),
            ]:
                (dq / fn).write_text(body, encoding="utf-8")
            gpu_worker.build_worker_models_manifest(def_home)

            self.assertTrue(gpu_worker.probe_gpu()["qwen25_vl_ready"])
            self.assertEqual(gpu_worker.resolve_qwen25vl_bundle(), (dq.resolve(), valid_qwen_tmpl))

            # Verify run_vlm_dual_ocr_local passes validated chat_template explicitly to processor.apply_chat_template
            seen_ct_kwargs = {}
            fake_proc_obj = MagicMock()
            fake_proc_obj.apply_chat_template.side_effect = lambda msgs, **kw: (seen_ct_kwargs.update(kw) or "PROMPT")
            fake_inputs = MagicMock(input_ids=[[1, 2]])
            fake_inputs.to.return_value = fake_inputs
            fake_proc_obj.return_value = fake_inputs
            fake_proc_obj.batch_decode.return_value = ['{"document_type":"lab_slip","labs":[]}']
            fake_vlm_mod = MagicMock()
            fake_vlm_mod.to.return_value = fake_vlm_mod
            fake_vlm_mod.generate.return_value = [[1, 2, 3]]
            fake_tf = types.SimpleNamespace(
                AutoProcessor=types.SimpleNamespace(from_pretrained=lambda *a, **k: fake_proc_obj),
                Qwen2_5_VLForConditionalGeneration=types.SimpleNamespace(from_pretrained=lambda *a, **k: fake_vlm_mod),
            )
            fake_pil = types.SimpleNamespace(Image=types.SimpleNamespace(open=lambda _b: MagicMock(convert=lambda _m: "IMG")))
            fake_t = types.SimpleNamespace(
                device=lambda d: types.SimpleNamespace(type=d.split(":")[0]),
                cuda=types.SimpleNamespace(is_available=lambda: False),
                bfloat16="bf16", float32="fp32",
                no_grad=lambda: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: False),
            )
            with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}), \
                 patch.dict(sys.modules, {"torch": fake_t, "PIL": fake_pil, "transformers": fake_tf}), \
                 patch.object(gpu_worker, "run_ocr_local", return_value=({"text": ""}, b"")):
                gpu_worker.run_vlm_dual_ocr_local(b"PNG", suffix=".png", allow_noncommercial=True)
            self.assertEqual(seen_ct_kwargs.get("chat_template"), valid_qwen_tmpl)

            for open_task, exp_wp in [
                ("teeth", ts_res.resolve()),
                ("craniofacial_structures", ts_res.resolve()),
                ("vertebrae_body", local_ts.resolve()),
            ]:
                with self.assertRaises(ValueError):
                    gpu_worker.run_totalseg_local(b"NII", task=open_task, fast=True, device="gpu")
                with self.assertRaises(ValueError):
                    gpu_worker.run_totalseg_local(b"NII", task=open_task, roi_subset=["mandible"], device="gpu")

                fake_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
                with patch("subprocess.run", return_value=fake_proc) as mock_run:
                    meta, _ = gpu_worker.run_totalseg_local(b"NII", task=open_task, fast=False, device="gpu")
                    self.assertTrue(meta["ok"])
                    c_env = mock_run.call_args.kwargs["env"]
                    self.assertEqual(c_env["TOTALSEG_HOME_DIR"], str((def_home / ".totalsegmentator").resolve()))
                    self.assertEqual(c_env["TOTALSEG_WEIGHTS_PATH"], str(exp_wp))

            # Verify MONAI DiNTS moves CUDA tensors via .detach().cpu() before NumPy conversion
            _, arch_p, wt_p = gpu_worker.resolve_monai_bundle_dir()
            seen_arch = []

            def _fake_topo(**kwargs):
                for arr in kwargs["arch_code"]:
                    self.assertIsInstance(arr, np.ndarray)
                    seen_arch.append(arr.shape)
                return "SPACE"

            fake_net = MagicMock()
            fake_net.to.return_value = fake_net
            fake_monai = types.SimpleNamespace(
                networks=types.SimpleNamespace(nets=types.SimpleNamespace(
                    TopologyInstance=_fake_topo,
                    DiNTS=lambda **kw: fake_net,
                ))
            )
            fake_torch = types.SimpleNamespace(as_tensor=lambda x: np.asarray(x))
            cuda_arch = {
                "arch_code_a": _FakeCudaTensor([[1, 0], [0, 1]], on_cuda=True),
                "arch_code_c": _FakeCudaTensor([[0, 1], [1, 0]], on_cuda=True),
                "node_a": _FakeCudaTensor([1, 1], on_cuda=True),
            }
            with patch.dict(sys.modules, {"monai": fake_monai, "torch": fake_torch}), \
                 patch.object(gpu_worker, "_load_safe_checkpoint", side_effect=[cuda_arch, {"model": {}}]):
                gpu_worker.build_monai_dints_network(arch_p, wt_p, "cuda:0")
            self.assertEqual(seen_arch, [(2, 2), (2, 2)])

        # Verify TotalSegmentator v2.18.0 open task IDs, lung_vessels=117 (not 258), licensed exclusion, and fail-fast prewarm verifier
        self.assertEqual([s[0] for s in gpu_worker.TOTALSEG_TASK_SPECS[("lung_vessels", False)]], [117, 297])
        self.assertIn(117, gpu_worker.OPEN_PREWARM_TASK_IDS)
        self.assertNotIn(258, gpu_worker.OPEN_PREWARM_TASK_IDS)
        self.assertNotIn(481, gpu_worker.OPEN_PREWARM_TASK_IDS)
        self.assertNotIn(925, gpu_worker.OPEN_PREWARM_TASK_IDS)
        for tname in gpu_worker.OPEN_PREWARM_TOTALSEG_TASKS:
            self.assertNotIn(tname, gpu_worker.LICENSED_TOTALSEG_TASKS)
            for f_mode in ((False, True) if tname in gpu_worker.FAST_ALLOWED_TASKS else (False,)):
                req_ids = {s[0] for s in gpu_worker._required_specs_for_totalseg(
                    tname, f_mode, ["spleen"] if tname in gpu_worker.ROI_SUBSET_ALLOWED_TASKS else None
                )}
                self.assertTrue(req_ids.issubset(set(gpu_worker.OPEN_PREWARM_TASK_IDS)), tname)

        setup_sh = (ENGINE_ROOT / "plugins/gpu/scripts/dgx-spark-setup.sh").read_text(encoding="utf-8")
        self.assertIn("OPEN_PREWARM_TASK_IDS", setup_sh)
        self.assertIn("verify_open_totalseg_prewarm", setup_sh)
        self.assertNotIn("skip weight", setup_sh)

        # Partial prewarm MUST fail closed without writing manifest; full 24-dataset prewarm succeeds,
        # and re-running on a truncated/corrupted cached 117/checkpoint_final.pth MUST fail non-zero,
        # preserve the existing trusted manifest untouched, and NEVER print Ready!
        pw_root = self.base / "prewarm_check"
        pw_res = pw_root / ".totalsegmentator/nnunet/results"
        _populate_totalseg_spec(pw_res, 117, "lung_airways_arteries_veins_282subj", "nnUNetTrainerSkeletonRecall", "nnUNetPlans", "3d_fullres")
        with self.assertRaises(RuntimeError):
            gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertFalse((pw_root / gpu_worker.MODELS_MANIFEST_FILENAME).exists())

        seen_dids = {117}
        for specs in gpu_worker.TOTALSEG_TASK_SPECS.values():
            for did, tr_name, pl_name, mod_name, _folds in specs:
                if did in gpu_worker.OPEN_PREWARM_TASK_IDS and did not in seen_dids:
                    _populate_totalseg_spec(pw_res, did, f"syn_{did}", tr_name, pl_name, mod_name)
                    seen_dids.add(did)
        self.assertEqual(seen_dids, set(gpu_worker.OPEN_PREWARM_TASK_IDS))

        pw_ok = gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertEqual(len(pw_ok["verified_open_tasks"]), len(gpu_worker.OPEN_PREWARM_TOTALSEG_TASKS))
        self.assertEqual(pw_ok["not_prewarmed_licensed_tasks"], ["tissue_types", "tissue_types_mr"])
        mf_file = pw_root / gpu_worker.MODELS_MANIFEST_FILENAME

        # Simulate mutable .totalsegmentator/config.json (including legacy manifest entry + prediction_counter 1 -> 2):
        # Prewarm rerun MUST succeed, migrate/prune .totalsegmentator/config.json out of manifest, and keep all 72 weight entries!
        mutable_cfg = pw_root / ".totalsegmentator/config.json"
        mutable_cfg.write_text('{"totalseg_id":"totalseg_TEST","send_usage_stats":false,"prediction_counter":1}', encoding="utf-8")
        legacy_doc = json.loads(mf_file.read_text(encoding="utf-8"))
        legacy_doc["files"][".totalsegmentator/config.json"] = "0" * 64  # stale digest from prediction_counter=0!
        mf_file.write_text(json.dumps(legacy_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        mutable_cfg.write_text('{"totalseg_id":"totalseg_TEST","send_usage_stats":false,"prediction_counter":2}', encoding="utf-8")

        self.assertIsNotNone(gpu_worker.verify_existing_models_manifest(pw_root))
        pw_migrated = gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertEqual(len(pw_migrated["verified_open_tasks"]), len(gpu_worker.OPEN_PREWARM_TOTALSEG_TASKS))
        migrated_doc = json.loads(mf_file.read_text(encoding="utf-8"))
        self.assertNotIn(".totalsegmentator/config.json", migrated_doc["files"])
        self.assertEqual(len(migrated_doc["files"]), 24 * 3)
        orig_mf_bytes = mf_file.read_bytes()

        # Verify idempotent runtime config migration on upgrade ($DEST_DIR/weights/.totalsegmentator/config.json -> $DEST_DIR/totalseg-home/config.json):
        # preserves send_usage_stats, prediction_counter, and license_number, never overwrites existing target config, and fresh install defaults telemetry off!
        upg_node = self.base / "upgrade_gpu_node"
        upg_weights = upg_node / "weights"
        upg_home = upg_node / "totalseg-home"
        (upg_weights / ".totalsegmentator").mkdir(parents=True)
        upg_home.mkdir(parents=True)
        (upg_weights / ".totalsegmentator/config.json").write_text(json.dumps({
            "totalseg_id": "totalseg_LEGACY99",
            "send_usage_stats": False,
            "prediction_counter": 42,
            "license_number": "aca_1234567890ABCD",
        }), encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(upg_weights)}, clear=False):
            os.environ.pop("TOTALSEG_HOME_DIR", None)
            os.environ.pop("MEDCARE_MODEL_ROOT", None)
            chosen_home = gpu_worker._writable_totalseg_home(self.base)
        self.assertEqual(chosen_home, upg_home.resolve())
        mig_cfg = json.loads((upg_home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(mig_cfg["totalseg_id"], "totalseg_LEGACY99")
        self.assertIs(mig_cfg["send_usage_stats"], False)
        self.assertEqual(mig_cfg["prediction_counter"], 42)
        self.assertEqual(mig_cfg["license_number"], "aca_1234567890ABCD")

        mig_cfg["prediction_counter"] = 99
        (upg_home / "config.json").write_text(json.dumps(mig_cfg), encoding="utf-8")
        gpu_worker.ensure_totalseg_runtime_config(upg_home, upg_weights)
        self.assertEqual(json.loads((upg_home / "config.json").read_text(encoding="utf-8"))["prediction_counter"], 99)

        fresh_home = self.base / "fresh_totalseg_home"
        fresh_home.mkdir()
        gpu_worker.ensure_totalseg_runtime_config(fresh_home, self.base / "nonexistent_weights")
        self.assertIs(json.loads((fresh_home / "config.json").read_text(encoding="utf-8"))["send_usage_stats"], False)

        # (a) Existing 0-byte target config.json MUST keep its exact inode and 0-byte content untouched (no O_TRUNC)!
        empty_home = self.base / "empty_target_home"
        empty_home.mkdir()
        empty_cfg = empty_home / "config.json"
        empty_cfg.write_bytes(b"")
        ino_before = empty_cfg.lstat().st_ino
        gpu_worker.ensure_totalseg_runtime_config(empty_home, upg_weights)
        self.assertEqual(empty_cfg.lstat().st_ino, ino_before)
        self.assertEqual(empty_cfg.read_bytes(), b"")
        self.assertEqual(list(empty_home.glob(".config.json.tmp.*")), [])

        # (b) Concurrent writer creating target config.json (prediction_counter=21) before os.link MUST NOT be rolled back!
        race_home = self.base / "race_target_home"
        race_home.mkdir()
        real_link = os.link

        def _concurrent_writer_before_link(src, dst, *a, **kw):
            Path(dst).write_text('{"totalseg_id":"totalseg_CONC","send_usage_stats":false,"prediction_counter":21}', encoding="utf-8")
            return real_link(src, dst, *a, **kw)

        with patch("os.link", side_effect=_concurrent_writer_before_link):
            gpu_worker.ensure_totalseg_runtime_config(race_home, upg_weights)
        self.assertEqual(json.loads((race_home / "config.json").read_text(encoding="utf-8"))["prediction_counter"], 21)
        self.assertEqual(list(race_home.glob(".config.json.tmp.*")), [])

        # (b2) Short write (stalled 0-byte return or EFBIG/RLIMIT_FSIZE mid-write) MUST fail without publishing partial config.json,
        # while multi-chunk partial writes loop cleanly to completion!
        short_home = self.base / "short_write_home"
        short_home.mkdir()
        real_os_write = os.write
        calls_zero = [0]

        def _stalled_short_write(fd, buf):
            calls_zero[0] += 1
            return real_os_write(fd, buf[:8]) if calls_zero[0] == 1 else 0

        with patch("os.write", side_effect=_stalled_short_write):
            with self.assertRaises(OSError):
                gpu_worker.ensure_totalseg_runtime_config(short_home, upg_weights)
        self.assertFalse((short_home / "config.json").exists())
        self.assertEqual(list(short_home.glob(".config.json.tmp.*")), [])

        calls_efbig = [0]

        def _efbig_mid_write(fd, buf):
            calls_efbig[0] += 1
            if calls_efbig[0] == 1:
                return real_os_write(fd, buf[:16])
            raise OSError(27, "File too large")

        with patch("os.write", side_effect=_efbig_mid_write):
            with self.assertRaises(OSError):
                gpu_worker.ensure_totalseg_runtime_config(short_home, upg_weights)
        self.assertFalse((short_home / "config.json").exists())
        self.assertEqual(list(short_home.glob(".config.json.tmp.*")), [])

        chunked_home = self.base / "chunked_write_home"
        chunked_home.mkdir()
        with patch("os.write", side_effect=lambda fd, buf: real_os_write(fd, buf[:7])):
            gpu_worker.ensure_totalseg_runtime_config(chunked_home, upg_weights)
        self.assertEqual(json.loads((chunked_home / "config.json").read_text(encoding="utf-8"))["prediction_counter"], 42)
        self.assertEqual(list(chunked_home.glob(".config.json.tmp.*")), [])

        # (c) Source & execute the ACTUAL production functions in dgx-spark-setup.sh (NO copy-paste!) across:
        # 1) default path, 2) explicit path containing spaces + '}' brace, and 3) relative path executed from another cwd,
        # verifying all 4 places (mkdir, config migration, run-worker entrypoint with conflicting env, and --prewarm-weights)!
        setup_script_path = ENGINE_ROOT / "plugins/gpu/scripts/dgx-spark-setup.sh"
        self.assertNotIn("MEDCARE_SETUP_NO_PRIV", setup_script_path.read_text(encoding="utf-8"))
        plugin_root_path = ENGINE_ROOT / "plugins/gpu"
        stub_site = self.base / "stub_totalseg_site"
        (stub_site / "totalsegmentator").mkdir(parents=True)
        (stub_site / "totalsegmentator/__init__.py").write_text("", encoding="utf-8")
        (stub_site / "totalsegmentator/libs.py").write_text(
            "import io, json, os, zipfile\n"
            "from pathlib import Path\n"
            "from medcare_gpu_plugin.worker import TOTALSEG_TASK_SPECS\n"
            "SPEC_BY_DID = {did: (tr, pl, mod) for sp in TOTALSEG_TASK_SPECS.values() for did, tr, pl, mod, _ in sp}\n"
            "def download_pretrained_weights(tid):\n"
            "    log_f = os.environ.get('MEDCARE_TEST_PREWARM_LOG')\n"
            "    if log_f:\n"
            "        Path(log_f).write_text(os.environ.get('TOTALSEG_HOME_DIR', ''), encoding='utf-8')\n"
            "    wdir = Path(os.environ['TOTALSEG_WEIGHTS_PATH'])\n"
            "    tr, pl, mod = SPEC_BY_DID[int(tid)]\n"
            "    fdir = wdir / f'Dataset{int(tid):03d}_syn' / f'{tr}__{pl}__{mod}' / 'fold_0'\n"
            "    fdir.mkdir(parents=True, exist_ok=True)\n"
            "    (fdir.parent / 'dataset.json').write_text('{}', encoding='utf-8')\n"
            "    (fdir.parent / 'plans.json').write_text(json.dumps({'plans_name': pl}), encoding='utf-8')\n"
            "    ck = fdir / 'checkpoint_final.pth'\n"
            "    if not ck.exists():\n"
            "        b = io.BytesIO()\n"
            "        with zipfile.ZipFile(b, 'w') as zf:\n"
            "            zf.writestr('archive/version', '3\\n')\n"
            "            zf.writestr('archive/data.pkl', b'OK')\n"
            "        ck.write_bytes(b.getvalue())\n",
            encoding="utf-8",
        )
        wrap_py = self.base / "wrap_python.sh"
        wrap_py.write_text(
            f"#!/usr/bin/env bash\n"
            f"if [[ -n \"${{MEDCARE_TEST_WORKER_ENV_LOG:-}}\" ]]; then\n"
            f"  printf '%s' \"${{TOTALSEG_HOME_DIR:-}}\" > \"$MEDCARE_TEST_WORKER_ENV_LOG\"\n"
            f"fi\n"
            f"if [[ -n \"${{MEDCARE_TEST_WORKER_ENV_JSON:-}}\" ]]; then\n"
            f"  {shlex.quote(sys.executable)} -c 'import json, os, sys; pathlib_w = open(sys.argv[1], \"w\", encoding=\"utf-8\"); json.dump({{k: os.environ.get(k, \"\") for k in (\"PATH\", \"HOME\", \"TOTALSEG_HOME_DIR\", \"MEDCARE_MODEL_ROOT\", \"HF_HUB_OFFLINE\", \"TRANSFORMERS_OFFLINE\")}}, pathlib_w); pathlib_w.close()' \"$MEDCARE_TEST_WORKER_ENV_JSON\"\n"
            f"fi\n"
            f"export PYTHONPATH=\"{stub_site}${{PYTHONPATH:+:$PYTHONPATH}}\"\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(wrap_py, 0o755)

        install_cwd = self.base / "install_cwd"
        other_cwd = self.base / "other_runtime_cwd"
        install_cwd.mkdir()
        other_cwd.mkdir()

        # Test-only bash shims for OS privilege primitives (`sudo`, `install`, `chown`, `chgrp`) so the unmodified
        # production functions (`run_as_gpu_user`, `create_gpu_runtime_dirs`, `install_worker_and_entrypoint`,
        # `run_prewarm_weights`) run verbatim AND log every privilege drop / SSH dir creation!
        test_priv_shims = (
            'sudo() { printf "sudo %s %s\\n" "$1" "$2" >> "$PRIV_LOG"; shift 2; "$@"; }; '
            'chown() { printf "chown %s\\n" "$1" >> "$PRIV_LOG"; }; '
            'chgrp() { printf "chgrp %s\\n" "$1" >> "$PRIV_LOG"; }; '
            'install() { '
            '  local args=(); '
            '  while [[ $# -gt 0 ]]; do '
            '    case "$1" in '
            '      -o|-g) printf "install %s %s\\n" "$1" "$2" >> "$PRIV_LOG"; shift 2 ;; '
            '      /var/lib/medcare-gpu-login*) printf "sshdir %s\\n" "$1" >> "$PRIV_LOG"; args+=("$DEST_DIR/ssh_stub${1#/var/lib/medcare-gpu-login}"); shift ;; '
            '      *) args+=("$1"); shift ;; '
            '    esac; '
            '  done; '
            '  command install "${args[@]}"; '
            '}; '
        )

        for mode_tag, raw_env_dir, exp_target, no_priv_val in [
            ("default", None, (self.base / "inst_default/totalseg-home").resolve(), "0"),
            ("special_brace", str(self.base / "custom dir } brace"), (self.base / "custom dir } brace").resolve(), "1"),
            ("relative_cwd", "rel sub/ts } home", (install_cwd / "rel sub/ts } home").resolve(), None),
        ]:
            dest_d = self.base / f"inst_{mode_tag}"
            (dest_d / "weights/.totalsegmentator").mkdir(parents=True)
            (dest_d / "weights/.totalsegmentator/config.json").write_text(
                '{"totalseg_id":"totalseg_INST","send_usage_stats":false,"prediction_counter":17,"license_number":"aca_INST1234567890"}',
                encoding="utf-8",
            )
            pw_log = self.base / f"pw_home_{mode_tag}.txt"
            wk_log = self.base / f"wk_home_{mode_tag}.txt"
            priv_log = self.base / f"priv_{mode_tag}.txt"
            sub_env = dict(
                os.environ,
                MEDCARE_GPU_DEST=str(dest_d),
                MEDCARE_TEST_PREWARM_LOG=str(pw_log),
                PRIV_LOG=str(priv_log),
            )
            if no_priv_val is None:
                sub_env.pop("MEDCARE_SETUP_NO_PRIV", None)
                sub_env.pop("USER_MODE", None)
            else:
                sub_env["MEDCARE_SETUP_NO_PRIV"] = no_priv_val
                sub_env["USER_MODE"] = no_priv_val
            if raw_env_dir is None:
                sub_env.pop("TOTALSEG_HOME_DIR", None)
            else:
                sub_env["TOTALSEG_HOME_DIR"] = raw_env_dir

            subprocess.run(
                [
                    "bash", "-c",
                    'set -euo pipefail; source "$1"; ' + test_priv_shims +
                    'resolve_gpu_setup_paths; create_gpu_runtime_dirs; '
                    'install_worker_and_entrypoint "$2" "$3"; run_prewarm_weights "$3"',
                    "--", str(setup_script_path), str(plugin_root_path), str(wrap_py),
                ],
                cwd=str(install_cwd), env=sub_env, capture_output=True, text=True, check=True,
            )
            # Even with MEDCARE_SETUP_NO_PRIV=0 or =1, production script MUST still drop privileges & create SSH login dirs!
            priv_lines = priv_log.read_text(encoding="utf-8")
            self.assertGreaterEqual(priv_lines.count("sudo -u medcare-gpu"), 2)
            self.assertIn("sshdir /var/lib/medcare-gpu-login/.ssh", priv_lines)
            self.assertIn("install -o medcare-gpu", priv_lines)
            # 1 & 2: directory created + legacy config migrated to exact resolved target
            inst_cfg = json.loads((exp_target / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(inst_cfg["prediction_counter"], 17)
            self.assertEqual(inst_cfg["license_number"], "aca_INST1234567890")
            self.assertIs(inst_cfg["send_usage_stats"], False)
            # 4: prewarm saw exact resolved target and published manifest
            self.assertEqual(pw_log.read_text(encoding="utf-8"), str(exp_target))
            self.assertTrue((dest_d / "weights/medcare_models_manifest.json").is_file())

            # 3: execute real generated run-worker from DIFFERENT cwd with CONFLICTING inherited TOTALSEG_HOME_DIR!
            pkt_in = io.BytesIO()
            gpu_worker.write_packet(pkt_in, {"action": "ping"}, b"")
            run_env = dict(
                os.environ,
                TOTALSEG_HOME_DIR=str(self.base / "CONFLICTING_STALE_ENV_DIR"),
                MEDCARE_TEST_WORKER_ENV_LOG=str(wk_log),
            )
            run_env.pop("SSH_ORIGINAL_COMMAND", None)
            rw_proc = subprocess.run(
                [str(dest_d / "run-worker")],
                input=pkt_in.getvalue(), cwd=str(other_cwd), env=run_env, capture_output=True, check=True,
            )
            resp_meta, _ = gpu_worker.read_packet(io.BytesIO(rw_proc.stdout))
            self.assertTrue(resp_meta["ok"])
            self.assertEqual(wk_log.read_text(encoding="utf-8"), str(exp_target))

            # Forced-command guard on generated run-worker still exits 126
            deny_proc = subprocess.run(
                [str(dest_d / "run-worker")],
                cwd=str(other_cwd), env=dict(run_env, SSH_ORIGINAL_COMMAND="id"), capture_output=True, check=False,
            )
            self.assertEqual(deny_proc.returncode, 126)

        # Verify pre-publish snapshot stability: if a scanned checkpoint disappears (directory still present) or mutates
        # after single-fd scan and before task check / atomic publish, prewarm MUST fail closed and leave existing manifest untouched!
        ckpt_117 = next(pw_res.glob("Dataset117_*/**/checkpoint_final.pth"))
        saved_117 = ckpt_117.read_bytes()
        real_scan = gpu_worker._scan_worker_models_snapshot

        def _scan_then_unlink(r):
            res = real_scan(r)
            ckpt_117.unlink()
            return res

        with patch.object(gpu_worker, "_scan_worker_models_snapshot", side_effect=_scan_then_unlink):
            with self.assertRaises(ValueError):
                gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertEqual(mf_file.read_bytes(), orig_mf_bytes)
        ckpt_117.write_bytes(saved_117)

        def _scan_then_mutate(r):
            res = real_scan(r)
            _write_valid_pth_zip(ckpt_117, b"POST_SCAN_MUTATION")
            return res

        with patch.object(gpu_worker, "_scan_worker_models_snapshot", side_effect=_scan_then_mutate):
            with self.assertRaises(ValueError):
                gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertEqual(mf_file.read_bytes(), orig_mf_bytes)
        ckpt_117.write_bytes(saved_117)

        ckpt_117.write_bytes(ckpt_117.read_bytes()[:20])  # non-empty truncated invalid ZIP!
        with self.assertRaises(ValueError):
            gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertEqual(mf_file.read_bytes(), orig_mf_bytes)  # trusted manifest NOT overwritten!

        prewarm_sim = subprocess.run(
            [
                "bash", "-c",
                'set -euo pipefail; "$1" -c "import sys; sys.path.insert(0, sys.argv[1]); '
                'from medcare_gpu_plugin.worker import verify_existing_models_manifest, verify_open_totalseg_prewarm; '
                'verify_existing_models_manifest(sys.argv[2]); verify_open_totalseg_prewarm(sys.argv[2])" '
                '"$2" "$3"; echo "MedCare GPU Plugin Worker Ready"',
                "--", sys.executable, GPU_PLUGIN_DIR, str(pw_root),
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(prewarm_sim.returncode, 0)
        self.assertNotIn("Ready", prewarm_sim.stdout + prewarm_sim.stderr)
        self.assertEqual(mf_file.read_bytes(), orig_mf_bytes)

        # Even on first run (no manifest yet), a non-empty truncated .pth MUST fail ZIP structural verification!
        mf_file.unlink()
        with self.assertRaises(ValueError):
            gpu_worker.verify_open_totalseg_prewarm(pw_root)
        self.assertFalse(mf_file.exists())

    def test_gb10_cu130_pins_pleural_cli_alias_and_user_mode_setup(self):
        reqs_txt = (ENGINE_ROOT / "plugins/gpu/requirements-gpu-node.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("kornia>=0.7,<0.9", reqs_txt)
        self.assertIn("av>=12,<17", reqs_txt)
        setup_path = ENGINE_ROOT / "plugins/gpu/scripts/dgx-spark-setup.sh"
        setup_txt = setup_path.read_text(encoding="utf-8")
        for wheel_pin in ("torch==2.11.0+cu130", "torchvision==0.26.0+cu130", "torchaudio==2.11.0+cu130"):
            self.assertIn(wheel_pin, setup_txt)
        self.assertIn('-c "$DEST_DIR/pip-constraints.txt"', setup_txt)

        # TotalSegmentator v2.18.0 task 315 resolution & pleural_pericardial_effusion -> pleural_pericard_effusion CLI mapping
        for eff_name in ("pleural_pericard_effusion", "pleural_pericardial_effusion"):
            self.assertIn(eff_name, gpu_worker.ALLOWED_TASKS)
            self.assertEqual(gpu_worker.TASK_WEIGHT_IDS[eff_name], (315, 298))
        eff_root = self.base / "eff_weights"
        eff_res = eff_root / ".totalsegmentator/nnunet/results"
        _populate_totalseg_spec(eff_res, 315, "thoraxCT", "nnUNetTrainer", "nnUNetPlans", "3d_fullres")
        _populate_totalseg_spec(eff_res, 298, "total_6mm", "nnUNetTrainer_4000epochs_NoMirroring", "nnUNetPlans", "3d_fullres")
        gpu_worker.build_worker_models_manifest(eff_root)
        fake_bin = self.base / "fake_venv_bin"
        fake_bin.mkdir()
        ts_exe = fake_bin / "TotalSegmentator"
        ts_exe.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
        ts_exe.chmod(0o755)
        with patch.dict(os.environ, {"HOME": str(eff_root), "TOTALSEG_HOME_DIR": str(self.base / "eff_ts_home"), "PATH": f"{fake_bin}:/usr/bin:/bin"}):
            for req_task in ("pleural_pericardial_effusion", "pleural_pericard_effusion"):
                with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")) as m_run:
                    meta, _ = gpu_worker.run_totalseg_local(b"NII", task=req_task, fast=False, device="gpu")
                    argv = m_run.call_args.args[0]
                    self.assertEqual(argv[0], str(ts_exe))
                    self.assertEqual(argv[argv.index("--task") + 1], "pleural_pericard_effusion")
                    self.assertEqual(meta["task"], req_task)
                    self.assertEqual(meta["cli_task"], "pleural_pericard_effusion")
                    self.assertEqual(m_run.call_args.kwargs["env"]["TOTALSEG_WEIGHTS_PATH"], str(eff_res.resolve()))

        # Default mode WITHOUT --user-mode MUST reject non-root even if env vars try to force user mode
        dev_key = self.base / "dev_id"
        wk_key = self.base / "wk_id"
        wk_key2 = self.base / "wk_id2"
        wk_key3 = self.base / "wk_id3"
        ext_key = self.base / "ext_id"
        for kp in (dev_key, wk_key, wk_key2, wk_key3, ext_key):
            subprocess.run(["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", str(kp)], check=True)
        if os.geteuid() != 0:
            no_flag = subprocess.run(
                ["bash", str(setup_path), "198.51.100.10", f"{wk_key}.pub"],
                env=dict(os.environ, USER_MODE="1", MEDCARE_USER_MODE="1", MEDCARE_SETUP_NO_PRIV="1"),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(no_flag.returncode, 2)
            self.assertIn("Usage:", no_flag.stdout + no_flag.stderr)

        # (1a & 2) Default --user-mode (NO MEDCARE_MODEL_ROOT) on $HOME containing spaces + single quote + literal backslash:
        #   - OpenSSH misc.c opt_dequote ONLY unescapes \" -> " (never \\ -> \); forced command launches via `/bin/sh -c` exit 0!
        #   - $HOME with trailing space keeps DEST_DIR and ~/.ssh/authorized_keys matched verbatim!
        #   - Unrepresentable worker path containing \" fails closed BEFORE any file write!
        import fcntl

        def _openssh_extract_command(ak_line: str) -> str:
            pos = ak_line.index('command="') + len("command=") + 1
            out = []
            while pos < len(ak_line) and ak_line[pos] != '"':
                if ak_line[pos] == "\\" and pos + 1 < len(ak_line) and ak_line[pos + 1] == '"':
                    pos += 1
                out.append(ak_line[pos])
                pos += 1
            self.assertLess(pos, len(ak_line))
            return "".join(out)

        bad_home = self.base / 'bad\\"home'
        bad_home.mkdir()
        bad_res = subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; resolve_gpu_setup_paths --user-mode', "--", str(setup_path)],
            env=dict(os.environ, HOME=str(bad_home)), capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertEqual(list(bad_home.iterdir()), [])
        bad_ak_res = subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; DEST_DIR="$HOME/medcare-gpu"; install_authorized_key 198.51.100.10 "$2" --user-mode',
             "--", str(setup_path), f"{wk_key}.pub"],
            env=dict(os.environ, HOME=str(bad_home)), capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(bad_ak_res.returncode, 0)
        self.assertEqual(list(bad_home.iterdir()), [])

        # C0/DEL control chars (TAB, DEL) in HOME and trailing LF in MEDCARE_GPU_DEST MUST fail non-zero with zero writes!
        zw_guard = self.base / "zero_write_ctrl"
        zw_guard.mkdir()
        clean_home = self.base / "clean_ctrl_home"
        clean_home.mkdir()
        full_user_flow = (
            'set -euo pipefail; source "$1"; resolve_gpu_setup_paths --user-mode; '
            'create_gpu_runtime_dirs --user-mode; install_authorized_key 198.51.100.10 "$2" --user-mode'
        )
        for bad_ctrl_env in (
            dict(os.environ, HOME=str(zw_guard / "home\ttab")),
            dict(os.environ, HOME=str(zw_guard / "home\x7fdel")),
            dict(os.environ, HOME=str(clean_home), MEDCARE_GPU_DEST=f"{zw_guard / 'dest_lf'}\n"),
            dict(os.environ, HOME=f"{clean_home}\n", MEDCARE_GPU_DEST=str(zw_guard / "clean_dest")),
        ):
            if "MEDCARE_GPU_DEST" not in bad_ctrl_env:
                bad_ctrl_env.pop("MEDCARE_GPU_DEST", None)
            ctrl_res = subprocess.run(
                ["bash", "-c", full_user_flow, "--", str(setup_path), f"{wk_key}.pub"],
                env=bad_ctrl_env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(ctrl_res.returncode, 0)
            self.assertEqual(list(zw_guard.iterdir()), [])
            self.assertEqual(list(clean_home.iterdir()), [])

        for bad_sys_home in (str(zw_guard / "sys\ttab"), str(zw_guard / "sys\x7fdel"), f"{clean_home}\n"):
            sys_res = subprocess.run(
                ["bash", "-c", 'set -euo pipefail; source "$1"; resolve_gpu_setup_paths; mkdir -p "$DEST_DIR"', "--", str(setup_path)],
                env=dict(os.environ, HOME=bad_sys_home, MEDCARE_GPU_DEST=str(zw_guard / "sys_dest"),
                         TOTALSEG_HOME_DIR=str(zw_guard / "sys_ts"), MEDCARE_MODEL_ROOT=str(zw_guard / "sys_mr")),
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(sys_res.returncode, 0)
            self.assertEqual(list(zw_guard.iterdir()), [])

        rel_sub = self.base / "rel_preflight_sub"
        rel_sub.mkdir()
        exp_rel_fix = str((self.base / "fixture").resolve())
        for m_flag in ("", "--user-mode"):
            rel_proc = subprocess.run(
                ["bash", "-c", f'set -euo pipefail; source "$1"; resolve_gpu_setup_paths {m_flag}; printf "%s\\n%s\\n%s\\n" "$DEST_DIR" "$TOTALSEG_HOME_TARGET" "$MODEL_ROOT_TARGET"',
                 "--", str(setup_path)],
                cwd=str(rel_sub),
                env=dict(os.environ, HOME=str(clean_home), MEDCARE_GPU_DEST="../fixture",
                         TOTALSEG_HOME_DIR="../fixture", MEDCARE_MODEL_ROOT="../fixture"),
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(rel_proc.stdout.splitlines(), [exp_rel_fix, exp_rel_fix, exp_rel_fix])

        user_home = self.base / "spark's \\ dev } home "
        (user_home / ".ssh").mkdir(parents=True, mode=0o755)
        orig_ak = "# existing fleet key\n" + Path(f"{dev_key}.pub").read_text(encoding="utf-8")
        ak_path = user_home / ".ssh/authorized_keys"
        ak_path.write_text(orig_ak, encoding="utf-8")
        env_json_out = self.base / "user_worker_env.json"
        u_wrap = self.base / "u_wrap_py.sh"
        u_wrap.write_text(
            f"#!/usr/bin/env bash\n"
            f"if [[ -n \"${{MEDCARE_TEST_WORKER_ENV_JSON:-}}\" ]]; then\n"
            f"  {shlex.quote(sys.executable)} -c 'import json, os, sys; f=open(sys.argv[1],\"w\",encoding=\"utf-8\"); "
            f"json.dump({{k: os.environ.get(k) for k in (\"PATH\",\"HOME\",\"TOTALSEG_HOME_DIR\",\"MEDCARE_MODEL_ROOT\",\"HF_HUB_OFFLINE\",\"TRANSFORMERS_OFFLINE\")}}, f); f.close()' \"$MEDCARE_TEST_WORKER_ENV_JSON\"\n"
            f"fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        u_wrap.chmod(0o755)
        u_env = dict(os.environ, HOME=str(user_home))
        u_env.pop("MEDCARE_GPU_DEST", None)
        u_env.pop("MEDCARE_MODEL_ROOT", None)
        no_priv_trap = 'sudo() { exit 99; }; chown() { exit 99; }; chgrp() { exit 99; }; '
        subprocess.run(
            [
                "bash", "-c",
                'set -euo pipefail; source "$1"; ' + no_priv_trap +
                'resolve_gpu_setup_paths --user-mode; create_gpu_runtime_dirs --user-mode; '
                'write_pip_constraints aarch64; install_worker_and_entrypoint "$2" "$3" --user-mode; '
                'install_authorized_key 198.51.100.10 "$4" --user-mode',
                "--", str(setup_path), str(ENGINE_ROOT / "plugins/gpu"), str(u_wrap), f"{wk_key}.pub",
            ],
            env=u_env, capture_output=True, text=True, check=True,
        )
        exp_dest = user_home / "medcare-gpu"
        self.assertTrue((exp_dest / "run-worker").is_file())
        self.assertFalse((self.base / str(user_home.name).strip()).exists())
        self.assertNotIn("MEDCARE_MODEL_ROOT", (exp_dest / "run-worker").read_text(encoding="utf-8"))
        self.assertEqual(
            (exp_dest / "pip-constraints.txt").read_text(encoding="utf-8").splitlines(),
            ["torch==2.11.0+cu130", "torchvision==0.26.0+cu130", "torchaudio==2.11.0+cu130"],
        )
        # Populate legacy nested .totalsegmentator/medcare_models_manifest.json (NO top-level weights/medcare_models_manifest.json!)
        leg_ts_dir = exp_dest / "weights/.totalsegmentator"
        _populate_totalseg_spec(leg_ts_dir / "nnunet/results", 299, "body", "nnUNetTrainer", "nnUNetPlans", "3d_fullres")
        gpu_worker.build_worker_models_manifest(leg_ts_dir)
        self.assertFalse((exp_dest / "weights/medcare_models_manifest.json").exists())
        (exp_dest / "venv/bin").mkdir(parents=True, exist_ok=True)
        (exp_dest / "venv/bin/TotalSegmentator").write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
        (exp_dest / "venv/bin/TotalSegmentator").chmod(0o755)

        ak_after_first = ak_path.read_text(encoding="utf-8")
        wk_line = next(ln for ln in ak_after_first.splitlines() if "medcare-stateless-worker" in ln)
        forced_shell_cmd = _openssh_extract_command(wk_line)
        self.assertEqual(shlex.split(forced_shell_cmd), [str(exp_dest / "run-worker")])
        pkt_body = io.BytesIO()
        gpu_worker.write_packet(pkt_body, {"action": "totalseg", "task": "body", "fast": False, "device": "cpu"}, b"NII")
        sh_env = dict(os.environ, PATH="/usr/bin:/bin", HF_HUB_OFFLINE="0", TRANSFORMERS_OFFLINE="0",
                      TOTALSEG_HOME_DIR="/stale", MEDCARE_TEST_WORKER_ENV_JSON=str(env_json_out))
        sh_env.pop("MEDCARE_MODEL_ROOT", None)
        sh_env.pop("SSH_ORIGINAL_COMMAND", None)
        rw = subprocess.run(["/bin/sh", "-c", forced_shell_cmd], input=pkt_body.getvalue(), env=sh_env, capture_output=True, check=True)
        ts_meta, _ = gpu_worker.read_packet(io.BytesIO(rw.stdout))
        self.assertTrue(ts_meta["ok"])
        exported = json.loads(env_json_out.read_text(encoding="utf-8"))
        self.assertTrue(exported["PATH"].startswith(f"{exp_dest / 'venv/bin'}:"))
        self.assertEqual(exported["HF_HUB_OFFLINE"], "1")
        self.assertEqual(exported["TRANSFORMERS_OFFLINE"], "1")
        self.assertIsNone(exported["MEDCARE_MODEL_ROOT"])
        self.assertEqual(exported["TOTALSEG_HOME_DIR"], str((exp_dest / "totalseg-home").resolve()))

        # (1b) Explicit MEDCARE_MODEL_ROOT at install time IS emitted and strictly rejects unverified roots!
        custom_mroot = self.base / "shared } models"
        custom_mroot.mkdir()
        exp_home = self.base / "explicit_mroot_home"
        exp_home.mkdir()
        exp_env = dict(u_env, HOME=str(exp_home), MEDCARE_MODEL_ROOT=str(custom_mroot))
        subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; ' + no_priv_trap +
             'resolve_gpu_setup_paths --user-mode; create_gpu_runtime_dirs --user-mode; install_worker_and_entrypoint "$2" "$3" --user-mode',
             "--", str(setup_path), str(ENGINE_ROOT / "plugins/gpu"), str(u_wrap)],
            env=exp_env, capture_output=True, text=True, check=True,
        )
        exp_rw = exp_home / "medcare-gpu/run-worker"
        self.assertIn("MEDCARE_MODEL_ROOT=", exp_rw.read_text(encoding="utf-8"))
        pkt_ping = io.BytesIO()
        gpu_worker.write_packet(pkt_ping, {"action": "ping"}, b"")
        unver_proc = subprocess.run([str(exp_rw)], input=pkt_ping.getvalue(), env=dict(sh_env, MEDCARE_MODEL_ROOT="/stale"), capture_output=True, check=False)
        self.assertNotEqual(unver_proc.returncode, 0)
        unver_meta, _ = gpu_worker.read_packet(io.BytesIO(unver_proc.stdout))
        self.assertFalse(unver_meta["ok"])
        self.assertIn("missing verified medcare_models_manifest.json", unver_meta["error"])
        _populate_totalseg_spec(custom_mroot / "totalsegmentator/nnunet/results", 299, "body", "nnUNetTrainer", "nnUNetPlans", "3d_fullres")
        packs.write_models_manifest(custom_mroot)
        ver_proc = subprocess.run([str(exp_rw)], input=pkt_ping.getvalue(), env=dict(sh_env, MEDCARE_MODEL_ROOT="/stale"), capture_output=True, check=True)
        ver_meta, _ = gpu_worker.read_packet(io.BytesIO(ver_proc.stdout))
        self.assertTrue(ver_meta["ok"])
        self.assertEqual(ver_meta["model_root"], str(custom_mroot.resolve()))

        # (3) Backup/mode + idempotent rerun + flock serialization + pre-replace lstat CAS retry against external writer
        bak_path = user_home / ".ssh/authorized_keys.bak"
        lock_path = user_home / ".ssh/.authorized_keys.medcare.lock"
        self.assertEqual(ak_path.lstat().st_mode & 0o777, 0o600)
        self.assertEqual(bak_path.lstat().st_mode & 0o777, 0o600)
        self.assertEqual(lock_path.lstat().st_mode & 0o777, 0o600)
        self.assertEqual(bak_path.read_text(encoding="utf-8"), orig_ak)
        self.assertIn(orig_ak.strip(), ak_after_first)
        self.assertEqual(ak_after_first.count("medcare-stateless-worker"), 1)

        ak_cmd = 'set -euo pipefail; source "$1"; resolve_gpu_setup_paths --user-mode; install_authorized_key 198.51.100.10 "$2" --user-mode'
        subprocess.run(["bash", "-c", ak_cmd, "--", str(setup_path), f"{wk_key}.pub"], env=u_env, capture_output=True, text=True, check=True)
        self.assertEqual(ak_path.read_text(encoding="utf-8").count("medcare-stateless-worker"), 1)

        # Hold .authorized_keys.medcare.lock while spawning two concurrent updaters so both contend & serialize without lost keys
        with open(lock_path, "r+b") as lkf:
            fcntl.flock(lkf.fileno(), fcntl.LOCK_EX)
            p1 = subprocess.Popen(["bash", "-c", ak_cmd, "--", str(setup_path), f"{wk_key2}.pub"], env=u_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p2 = subprocess.Popen(["bash", "-c", ak_cmd, "--", str(setup_path), f"{wk_key3}.pub"], env=u_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            fcntl.flock(lkf.fileno(), fcntl.LOCK_UN)
        p1.communicate(timeout=15)
        p2.communicate(timeout=15)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)

        # Simulate external non-locking writer mutating authorized_keys right after backup publish & before final adjacent lstat check
        race_site = self.base / "race_site"
        race_site.mkdir()
        marker_f = self.base / "race_once.flag"
        marker_f.write_text("1", encoding="utf-8")
        ext_pub_txt = Path(f"{ext_key}.pub").read_text(encoding="utf-8").strip() + "\n"
        (race_site / "sitecustomize.py").write_text(
            f"import os\n_orig_replace = os.replace\n"
            f"def _hook_replace(src, dst, *a, **kw):\n"
            f"    res = _orig_replace(src, dst, *a, **kw)\n"
            f"    if dst == 'authorized_keys.bak' and os.path.exists({str(marker_f)!r}):\n"
            f"        os.unlink({str(marker_f)!r})\n"
            f"        with open({str(ak_path)!r}, 'ab') as ef:\n"
            f"            ef.write({ext_pub_txt.encode('utf-8')!r}); ef.flush(); os.fsync(ef.fileno())\n"
            f"    return res\n"
            f"os.replace = _hook_replace\n",
            encoding="utf-8",
        )
        wk_key4 = self.base / "wk_id4"
        subprocess.run(["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", str(wk_key4)], check=True)
        subprocess.run(
            ["bash", "-c", ak_cmd, "--", str(setup_path), f"{wk_key4}.pub"],
            env=dict(u_env, PYTHONPATH=str(race_site)), capture_output=True, text=True, check=True,
        )
        merged_ak = ak_path.read_text(encoding="utf-8")
        for req_pub in (dev_key, wk_key, wk_key2, wk_key3, wk_key4, ext_key):
            self.assertIn(Path(f"{req_pub}.pub").read_text(encoding="utf-8").split()[1], merged_ak)
        self.assertIn(Path(f"{ext_key}.pub").read_text(encoding="utf-8").split()[1], bak_path.read_text(encoding="utf-8"))
        self.assertEqual(list((user_home / ".ssh").glob(".authorized_keys*tmp*")), [])

        reuse_err = subprocess.run(["bash", "-c", ak_cmd, "--", str(setup_path), f"{dev_key}.pub"], env=u_env, capture_output=True, text=True, check=False)
        self.assertNotEqual(reuse_err.returncode, 0)
        ak_saved = ak_path.read_text(encoding="utf-8")
        ak_path.unlink()
        ak_path.symlink_to(bak_path)
        sym_err = subprocess.run(["bash", "-c", ak_cmd, "--", str(setup_path), f"{wk_key}.pub"], env=u_env, capture_output=True, text=True, check=False)
        self.assertNotEqual(sym_err.returncode, 0)
        ak_path.unlink()
        ak_path.write_text(ak_saved, encoding="utf-8")

    def test_pack_install_golden_path_manifest_and_upstream_secret_scrub(self):
        import email, urllib.request, urllib.response
        ws = self.base / "install_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        src_arch = self.base / "ro_archive"
        sv_sub = "funaudiollm--sensevoicesmall/e8033a3e"
        fw_sub = "systran--faster-whisper-small/536b0662"
        (src_arch / sv_sub).mkdir(parents=True)
        (src_arch / fw_sub).mkdir(parents=True)
        (src_arch / sv_sub / "model.pt").write_bytes(b"SYN_SENSEVOICE_WEIGHTS")
        (src_arch / sv_sub / "config.yaml").write_text("model: sensevoice\n", encoding="utf-8")
        (src_arch / fw_sub / "model.bin").write_bytes(b"SYN_FASTER_WHISPER_INT8")
        (src_arch / fw_sub / "config.json").write_text('{"d_model":512}\n', encoding="utf-8")
        sums_lines = []
        for rel_f in (f"{sv_sub}/config.yaml", f"{sv_sub}/model.pt", f"{fw_sub}/config.json", f"{fw_sub}/model.bin"):
            digest = hashlib.sha256((src_arch / rel_f).read_bytes()).hexdigest()
            sums_lines.append(f"{digest}  {rel_f}")
        (src_arch / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

        dst_root = self.base / "staged_voice_models"
        dry = self._cli_json(["pack", "install", str(ws), "voice-clinic-cpu", "--source-root", str(src_arch), "--target-root", str(dst_root), "--dry-run"])
        self.assertEqual(dry["status"], "DRY_RUN")
        self.assertEqual(dry["filesystem_writes"], 0)
        self.assertEqual(dry["network_calls"], 0)
        self.assertFalse(dst_root.exists())
        self.assertIn("faster-whisper>=1.1.0", dry["python_packages"])
        self.assertTrue(dry["license_checks"]["gates_satisfied"])

        # Short-write resilience on single-pass held-dir_fd staging + manifest write
        real_os_write = os.write
        with patch("os.write", side_effect=lambda fd, b: real_os_write(fd, memoryview(b)[:7])):
            inst = self._cli_json(["pack", "install", str(ws), "voice-clinic-cpu", "--source-root", str(src_arch), "--target-root", str(dst_root), "--enable"])
        self.assertEqual(inst["status"], "INSTALLED")
        self.assertTrue(inst["sha256sums_verified"])
        self.assertTrue(inst["validated_model_root"])
        self.assertTrue(inst["enabled"])
        self.assertEqual(inst["staged_files_count"], 4)
        self.assertEqual(packs.validate_model_root(dst_root, pack_id="voice-clinic-cpu"), str(dst_root.resolve()))
        st = packs.read_packs_state(ws)
        self.assertIn("voice-clinic-cpu", st["enabled_packs"])
        self.assertEqual(st["pack_configs"]["voice-clinic-cpu"]["model_root"], str(dst_root.resolve()))

        # Disallowed root MUST be rejected BEFORE `pack manifest` writes any file
        allowed_dir = self.base / "allowed_mroot"
        allowed_dir.mkdir()
        rag_root = self.base / "rag_manual_root"
        (rag_root / "ncbi--medcpt-query-encoder/d83a36cc").mkdir(parents=True)
        (rag_root / "ncbi--medcpt-query-encoder/d83a36cc/model.safetensors").write_bytes(b"SYN_MEDCPT_Q")
        with patch.dict(os.environ, {"MEDCARE_ALLOWED_MODEL_ROOTS": str(allowed_dir)}):
            with self.assertRaises(ValueError):
                packs.build_pack_manifest(rag_root, pack_ids=["research-rag-cpu"])
        self.assertFalse((rag_root / packs.MODELS_MANIFEST_FILENAME).exists())

        mf_cli = self._cli_json(["pack", "manifest", str(rag_root), "--pack", "research-rag-cpu"])
        self.assertEqual(mf_cli["verified_files_count"], 1)
        self.assertEqual(packs.validate_model_root(rag_root, pack_id="research-rag-cpu"), str(rag_root.resolve()))

        # Native worker path alignment: MONAI stages directly into monai_bundles/pancreas_ct_dints_segmentation
        monai_src = self.base / "monai_src"
        (monai_src / "monai--pancreas_ct_dints_segmentation/8527b960/models").mkdir(parents=True)
        (monai_src / "monai--pancreas_ct_dints_segmentation/8527b960/models/search_code_18590.json").write_text("{}", encoding="utf-8")
        (monai_src / "monai--pancreas_ct_dints_segmentation/8527b960/models/model.safetensors").write_bytes(b"SAFE_DINTS")
        monai_dst = self.base / "monai_native_dst"
        self._cli_json([
            "pack", "install", str(ws), "hepatobiliary-gpu", "--model", "MONAI/pancreas_ct_dints_segmentation",
            "--source-root", str(monai_src), "--target-root", str(monai_dst), "--allow-noncommercial",
        ])
        self.assertTrue((monai_dst / "monai_bundles/pancreas_ct_dints_segmentation/models/model.safetensors").is_file())

        # Offline RedirectHandler test: HF_TOKEN sent to huggingface.co, STRIPPED on 302 redirect to cdn-lfs-us-1.huggingface.co!
        fake_blob = b"UPSTREAM_MEDCPT_SAFE_BYTES"
        fake_sha = hashlib.sha256(fake_blob).hexdigest()
        tree_bytes = json.dumps([{"type": "file", "path": "model.safetensors", "lfs": {"oid": fake_sha}}]).encode("utf-8")
        seen_hops: list[tuple[str, dict]] = []

        def _mk_http_resp(url: str, code: int, body: bytes, hdrs: dict | None = None):
            msg = email.message_from_string("".join(f"{k}: {v}\r\n" for k, v in (hdrs or {}).items()))
            r = urllib.response.addinfourl(io.BytesIO(body), msg, url, code=code)
            r.msg = msg
            return r

        def _fake_https_open(_self, req):
            hdr_low = {k.lower(): v for k, v in req.header_items()}
            seen_hops.append((req.full_url, hdr_low))
            if "/api/models/" in req.full_url:
                return _mk_http_resp(req.full_url, 200, tree_bytes)
            if req.full_url.startswith("https://huggingface.co/"):
                return _mk_http_resp(req.full_url, 302, b"", {"Location": "https://cdn-lfs-us-1.huggingface.co/repos/lfs_blob"})
            if req.full_url.startswith("https://cdn-lfs-us-1.huggingface.co/"):
                return _mk_http_resp(req.full_url, 200, fake_blob)
            raise AssertionError(f"unexpected URL: {req.full_url}")

        up_dst = self.base / "upstream_models"
        with patch.dict(os.environ, {"HF_TOKEN": "hf_TESTSECRET9999999999"}), \
             patch("importlib.util.find_spec", return_value=None), \
             patch.object(urllib.request.HTTPSHandler, "https_open", _fake_https_open):
            up_res = self._cli_json(["pack", "install", str(ws), "research-rag-cpu", "--from-upstream", "--model", "ncbi/MedCPT-Query-Encoder", "--target-root", str(up_dst)])
            self.assertNotIn("hf_TESTSECRET", json.dumps(up_res))
            self.assertEqual(packs.validate_model_root(up_dst, pack_id="research-rag-cpu"), str(up_dst.resolve()))
        self.assertEqual(len(seen_hops), 3)
        self.assertIn("authorization", seen_hops[1][1])
        self.assertNotIn("authorization", seen_hops[2][1])

        # Disallowed redirect host, HTTP downgrade, Zenodo external host rejection, MedSAM Zenodo weights_upstream, and hub endpoint="https://huggingface.co"
        for bad_loc in ("https://evil.example.com/model.safetensors", "http://huggingface.co/model.safetensors"):
            with patch("importlib.util.find_spec", return_value=None), \
                 patch.object(urllib.request.HTTPSHandler, "https_open", lambda _s, req, bl=bad_loc: (
                     _mk_http_resp(req.full_url, 200, tree_bytes) if "/api/models/" in req.full_url else _mk_http_resp(req.full_url, 302, b"", {"Location": bl})
                 )):
                with self.assertRaises(ValueError):
                    packs.install_pack(ws, "research-rag-cpu", from_upstream=True, model_filter="ncbi/MedCPT-Query-Encoder", target_root=self.base / "bad_redir")

        zen_bad_doc = json.dumps({"files": [{"key": "medsam_vit_b.pth", "links": {"self": "https://s3.external.example/medsam_vit_b.pth"}, "checksum": f"sha256:{fake_sha}"}]}).encode("utf-8")
        with patch.object(urllib.request.HTTPSHandler, "https_open", lambda _s, req: _mk_http_resp(req.full_url, 200, zen_bad_doc)):
            with self.assertRaises(ValueError):
                packs.install_pack(
                    ws, "general-multimodal-gpu", from_upstream=True, model_filter="bowang-lab/MedSAM",
                    target_root=self.base / "bad_zen", allow_noncommercial=True, accept_gated_terms=True,
                )

        zen_good_doc = json.dumps({"files": [{"key": "medsam_vit_b.pth", "links": {"self": "https://zenodo.org/api/records/10689643/files/medsam_vit_b.pth/content"}, "checksum": f"sha256:{fake_sha}"}]}).encode("utf-8")
        medsam_dst = self.base / "medsam_zen_dst"
        with patch.object(urllib.request.HTTPSHandler, "https_open", lambda _s, req: (
            _mk_http_resp(req.full_url, 200, zen_good_doc) if req.full_url.endswith("/10689643") else _mk_http_resp(req.full_url, 200, fake_blob)
        )):
            ms_ok = packs.install_pack(
                ws, "general-multimodal-gpu", from_upstream=True, model_filter="bowang-lab/MedSAM",
                target_root=medsam_dst, allow_noncommercial=True, accept_gated_terms=True,
            )
            self.assertEqual(ms_ok["staged_models"], ["bowang-lab/MedSAM"])

        # GitHub source-only repo MUST reject --from-upstream (never stage source tarball as weights)
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "spine-mri-gpu", from_upstream=True, model_filter="neuropoly/totalspineseg", target_root=self.base / "no_tar", allow_noncommercial=True)

        # Even when huggingface_hub is installed in sys.modules, upstream downloads MUST still use the unified stdlib RedirectHandler
        seen_hops.clear()
        forbid_hub = types.SimpleNamespace(snapshot_download=lambda **kw: (_ for _ in ()).throw(AssertionError("bypassed RedirectHandler")))
        with patch.dict(sys.modules, {"huggingface_hub": forbid_hub}), \
             patch.object(urllib.request.HTTPSHandler, "https_open", _fake_https_open):
            packs.install_pack(ws, "research-rag-cpu", from_upstream=True, model_filter="ncbi/MedCPT-Query-Encoder", target_root=self.base / "unified_hub_dst")
        self.assertEqual(len(seen_hops), 3)
        self.assertNotIn("authorization", seen_hops[2][1])

    def test_pack_install_security_symlinks_tamper_traversal_and_license_gates(self):
        ws = self.base / "sec_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        src = self.base / "sec_src"
        q_sub = "ncbi--medcpt-query-encoder/d83a36cc"
        a_sub = "ncbi--medcpt-article-encoder/d05a736d"
        for sub in (q_sub, a_sub):
            (src / sub).mkdir(parents=True)
            (src / sub / "model.safetensors").write_bytes(f"GOOD_{sub}".encode("utf-8"))
        good_sums = "\n".join(
            f"{hashlib.sha256((src / sub / 'model.safetensors').read_bytes()).hexdigest()}  {sub}/model.safetensors"
            for sub in (q_sub, a_sub)
        ) + "\n"
        (src / "SHA256SUMS").write_text(good_sums, encoding="utf-8")

        # 1) Personal default vs explicit flags vs --commercial-only / accept_gated_terms=False across install & enable
        dry_gm = self._cli_json(["pack", "install", str(ws), "general-multimodal-gpu", "--dry-run"])
        self.assertEqual(dry_gm["license_checks"]["missing_flags"], [])
        self.assertEqual(dry_gm["license_checks"]["effective_license_policy"], "personal_noncommercial_default")
        self.assertFalse(dry_gm["license_checks"]["allow_noncommercial_passed"])
        self.assertFalse(dry_gm["license_checks"]["accept_gated_terms_passed"])
        self.assertFalse(dry_gm["license_checks"]["upstream_terms_verified"])

        dry_gm_exp = self._cli_json([
            "pack", "install", str(ws), "general-multimodal-gpu", "--dry-run", "--allow-noncommercial", "--accept-gated-terms",
        ])
        self.assertTrue(dry_gm_exp["license_checks"]["allow_noncommercial_passed"])
        self.assertTrue(dry_gm_exp["license_checks"]["accept_gated_terms_passed"])
        self.assertFalse(dry_gm_exp["license_checks"]["upstream_terms_verified"])

        dry_gm_co = self._cli_json(["pack", "install", str(ws), "general-multimodal-gpu", "--dry-run", "--commercial-only"])
        self.assertEqual(dry_gm_co["license_checks"]["missing_flags"], [])
        self.assertEqual(dry_gm_co["license_checks"]["excluded_optional_models"], ["wanglab/MedSAM2"])
        dry_gm_co_all = self._cli_json([
            "pack", "install", str(ws), "general-multimodal-gpu", "--dry-run", "--include-optional", "--commercial-only",
        ])
        self.assertEqual(dry_gm_co_all["license_checks"]["missing_flags"], ["--allow-noncommercial"])

        nc_dst = self.base / "blocked_nc_dst"
        with self.assertRaises(PermissionError):
            packs.install_pack(ws, "hepatobiliary-gpu", source_root=src, target_root=nc_dst, model_filter="MIC-DKFZ/nnUNet_panorama", commercial_only=True)
        self.assertFalse(nc_dst.exists())

        gt_dst = self.base / "blocked_gt_dst"
        with self.assertRaises(PermissionError):
            packs.install_pack(ws, "general-multimodal-gpu", source_root=src, target_root=gt_dst, model_filter="google/medsiglip-448", accept_gated_terms=False)
        self.assertFalse(gt_dst.exists())

        # Contradictory --commercial-only + --allow-noncommercial fails cleanly across pack CLI subcommands
        for bad_argv in (
            ["pack", "recommend", "--commercial-only", "--allow-noncommercial"],
            ["pack", "enable", str(ws), "voice-clinic-cpu", "--commercial-only", "--allow-noncommercial"],
            ["pack", "install", str(ws), "voice-clinic-cpu", "--dry-run", "--commercial-only", "--allow-noncommercial"],
            ["pack", "run", str(ws), "core-cpu", "--dry-run", "--commercial-only", "--allow-noncommercial"],
        ):
            err_b = io.StringIO()
            with contextlib.redirect_stderr(err_b), self.assertRaises(SystemExit) as cm_bad:
                cli.main(bad_argv)
            self.assertNotEqual(cm_bad.exception.code, 0)
            self.assertIn("--commercial-only", err_b.getvalue())

        # 2) Reject source directories that contain only tarballs/README without loadable weights
        tar_only_src = self.base / "tar_only_src"
        (tar_only_src / q_sub).mkdir(parents=True)
        (tar_only_src / q_sub / "source-d83a36cc.tar.gz").write_bytes(b"FAKE_TARBALL")
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=tar_only_src, model_filter="ncbi/MedCPT-Query-Encoder", target_root=self.base / "tar_only_dst")

        # 3) Path traversal rejection (target_root, source_root, and SHA256SUMS '../outside')
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=f"{self.base}/sub/../escape")
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=f"{src}/../sec_src", target_root=self.base / "clean_t")
        (src / "SHA256SUMS").write_text(good_sums + ("0" * 64) + "  ../outside.bin\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=self.base / "trav_dst")
        (src / "SHA256SUMS").write_text(good_sums, encoding="utf-8")

        # 4) Tampered SHA-256 rejection with zero target artifacts written
        (src / a_sub / "model.safetensors").write_bytes(b"TAMPERED_PAYLOAD")
        tamper_dst = self.base / "tamper_dst"
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=tamper_dst)
        self.assertFalse(tamper_dst.exists())
        (src / a_sub / "model.safetensors").write_bytes(f"GOOD_{a_sub}".encode("utf-8"))

        # 5) Symlink / O_NOFOLLOW rejection + extra unverified file in staged model_root rejection
        outside_sec = self.base / "secret.txt"
        outside_sec.write_text("DO_NOT_STAGE", encoding="utf-8")
        sym_leaf = src / q_sub / "leak.bin"
        sym_leaf.symlink_to(outside_sec)
        sym_dst = self.base / "sym_leaf_dst"
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=sym_dst)
        self.assertFalse(sym_dst.exists())
        sym_leaf.unlink()

        sym_src = self.base / "sym_src_root"
        sym_src.symlink_to(src)
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=sym_src, target_root=self.base / "ok_dst")
        real_dst = self.base / "real_dst"
        real_dst.mkdir()
        sym_target = self.base / "sym_target_root"
        sym_target.symlink_to(real_dst)
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=sym_target)

        clean_mroot = self.base / "clean_rag_mroot"
        packs.install_pack(ws, "research-rag-cpu", source_root=src, target_root=clean_mroot)
        extra_f = clean_mroot / q_sub / "unlisted_extra_weights.bin"
        extra_f.write_bytes(b"UNVERIFIED_EXTRA")
        with self.assertRaises(ValueError):
            packs.validate_model_root(clean_mroot, pack_id="research-rag-cpu")

        # 6) Transactional multi-model install: conflict on 2nd model leaves existing root 100% valid & retryable!
        tx_mroot = self.base / "tx_rag_mroot"
        packs.install_pack(ws, "research-rag-cpu", source_root=src, model_filter="ncbi/MedCPT-Article-Encoder", target_root=tx_mroot)
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="research-rag-cpu"), str(tx_mroot.resolve()))
        conflict_src = self.base / "conflict_src"
        for sub, body in [(q_sub, b"NEW_QUERY_OK"), (a_sub, b"CONFLICTING_ARTICLE_BYTES")]:
            (conflict_src / sub).mkdir(parents=True)
            (conflict_src / sub / "model.safetensors").write_bytes(body)
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", source_root=conflict_src, target_root=tx_mroot)
        self.assertFalse((tx_mroot / q_sub).exists())
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="research-rag-cpu"), str(tx_mroot.resolve()))
        packs.install_pack(ws, "research-rag-cpu", source_root=conflict_src, model_filter="ncbi/MedCPT-Query-Encoder", target_root=tx_mroot)
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="research-rag-cpu"), str(tx_mroot.resolve()))

        # 7) LEDGER.json inventory boundary: rejects model directories outside verified weights/ inventory
        ledger_root = self.base / "ledger_mroot"
        fw_w = ledger_root / "weights/systran--faster-whisper-small"
        fw_w.mkdir(parents=True)
        (fw_w / "model.bin").write_bytes(b"LEDGER_FW")
        fw_sha = hashlib.sha256(b"LEDGER_FW").hexdigest()
        (ledger_root / "LEDGER.json").write_text(json.dumps({
            "schema": packs.LEDGER_SCHEMA,
            "downloaded_models": [{"local_slug": "systran--faster-whisper-small", "files": [{"path": "model.bin", "sha256": fw_sha}]}],
        }), encoding="utf-8")
        os.chmod(ledger_root / "LEDGER.json", 0o644)
        (ledger_root / q_sub).mkdir(parents=True)
        (ledger_root / q_sub / "model.safetensors").write_bytes(b"UNINVENTORIED_OUTSIDE_WEIGHTS")
        packs.enable_pack(ws, "research-rag-cpu")
        packs.enable_pack(ws, "voice-clinic-cpu")
        with self.assertRaises(ValueError):
            packs.run_pack(ws, "research-rag-cpu", model="ncbi/MedCPT-Query-Encoder", model_root=ledger_root, dry_run=True)
        lg_ok = packs.run_pack(ws, "voice-clinic-cpu", model="Systran/faster-whisper-small", model_root=ledger_root, dry_run=True)
        self.assertEqual(lg_ok["resolved_model_dir"], str(fw_w.resolve()))

        # 8) Concurrent installs on same target_root serialize via persistent flock(LOCK_EX) with zero lost updates;
        #    and MEDCARE_ALLOWED_MODEL_ROOTS pointing directly to an existing empty target directory succeeds!
        conc_src = self.base / "conc_src"
        sv_sub = "funaudiollm--sensevoicesmall/e8033a3e"
        fw_sub = "systran--faster-whisper-small/536b0662"
        for sub, fn in [(sv_sub, "model.pt"), (fw_sub, "model.bin"), (q_sub, "model.safetensors"), (a_sub, "model.safetensors")]:
            (conc_src / sub).mkdir(parents=True)
            (conc_src / sub / fn).write_bytes(f"CONC_{sub}".encode("utf-8"))

        approved_empty_dst = self.base / "approved_empty_dst"
        approved_empty_dst.mkdir()
        with patch.dict(os.environ, {"MEDCARE_ALLOWED_MODEL_ROOTS": str(approved_empty_dst)}):
            dry_app = packs.install_pack(ws, "research-rag-cpu", source_root=conc_src, target_root=approved_empty_dst, dry_run=True)
            self.assertEqual(dry_app["status"], "DRY_RUN")
            real_app = packs.install_pack(ws, "research-rag-cpu", source_root=conc_src, target_root=approved_empty_dst, enable=True)
            self.assertEqual(real_app["status"], "INSTALLED")
            self.assertEqual(packs.validate_model_root(approved_empty_dst, pack_id="research-rag-cpu"), str(approved_empty_dst.resolve()))
            with self.assertRaises(ValueError):
                packs.install_pack(ws, "research-rag-cpu", source_root=conc_src, target_root=self.base / "unapproved_sibling")

        conc_ws = self.base / "conc_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(conc_ws), orca_bot_dir="", server_name="medcare"))
        conc_root = self.base / "conc_mroot"
        packs.install_pack(conc_ws, "voice-clinic-cpu", source_root=conc_src, model_filter="FunAudioLLM/SenseVoiceSmall", target_root=conc_root)
        stage_barrier = threading.Barrier(2, timeout=10)
        orig_verify_loadable = packs._verify_loadable_model_files
        orig_write_mf = packs.write_models_manifest

        def _synced_verify_loadable(*args, **kwargs):
            orig_verify_loadable(*args, **kwargs)
            stage_barrier.wait()

        conc_results: list[dict] = []
        conc_errors: list[BaseException] = []
        mid_publish_threads: list[threading.Thread] = []

        def _mid_publish_enable() -> None:
            try:
                packs.enable_pack(conc_ws, "voice-clinic-cpu", model_root=conc_root)
            except BaseException as exc:  # pragma: no cover
                conc_errors.append(exc)

        def _hooked_write_mf(mroot, *args, **kwargs):
            if Path(mroot).resolve() == conc_root.resolve() and not mid_publish_threads:
                rt = threading.Thread(target=_mid_publish_enable)
                mid_publish_threads.append(rt)
                rt.start()
                time.sleep(0.03)
            return orig_write_mf(mroot, *args, **kwargs)

        def _worker_install(pid: str, mid: str) -> None:
            try:
                conc_results.append(packs.install_pack(conc_ws, pid, source_root=conc_src, model_filter=mid, target_root=conc_root, enable=True))
            except BaseException as exc:  # pragma: no cover
                conc_errors.append(exc)

        with patch.object(packs, "_verify_loadable_model_files", side_effect=_synced_verify_loadable), \
             patch.object(packs, "write_models_manifest", side_effect=_hooked_write_mf):
            t1 = threading.Thread(target=_worker_install, args=("voice-clinic-cpu", "Systran/faster-whisper-small"))
            t2 = threading.Thread(target=_worker_install, args=("research-rag-cpu", "ncbi/MedCPT-Query-Encoder"))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
            for rt in mid_publish_threads:
                rt.join(timeout=15)
        self.assertEqual(conc_errors, [])
        self.assertEqual([r["status"] for r in conc_results], ["INSTALLED", "INSTALLED"])
        self.assertEqual(packs.validate_model_root(conc_root, pack_id="voice-clinic-cpu"), str(conc_root.resolve()))
        self.assertEqual(packs.validate_model_root(conc_root, pack_id="research-rag-cpu"), str(conc_root.resolve()))
        conc_mf = json.loads((conc_root / packs.MODELS_MANIFEST_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(conc_mf["files"].keys()),
            sorted([f"{sv_sub}/model.pt", f"{fw_sub}/model.bin", f"{q_sub}/model.safetensors"]),
        )
        self.assertNotIn(packs.MODELS_LOCK_FILENAME, conc_mf["files"])
        self.assertEqual(gpu_worker.build_worker_models_manifest(conc_root)["files"], conc_mf["files"])
        self.assertEqual(set(packs.read_packs_state(conc_ws)["enabled_packs"]), {"core-cpu", "voice-clinic-cpu", "research-rag-cpu"})

        # 9) Post-replace directory fsync(EIO) rollback restores consistent manifest + inventory & allows clean retry!
        orig_fsync = os.fsync
        tx_ino = tx_mroot.stat().st_ino

        def _eio_after_mf_replace(fd: int) -> None:
            if os.fstat(fd).st_ino == tx_ino and (tx_mroot / packs.MODELS_MANIFEST_FILENAME).is_file():
                if sv_sub in (tx_mroot / packs.MODELS_MANIFEST_FILENAME).read_text(encoding="utf-8"):
                    raise OSError(errno.EIO, "simulated dir fsync EIO after manifest replace")
            orig_fsync(fd)

        with patch("os.fsync", side_effect=_eio_after_mf_replace), self.assertRaises(OSError) as cm_eio:
            packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="FunAudioLLM/SenseVoiceSmall", target_root=tx_mroot)
        self.assertEqual(cm_eio.exception.errno, errno.EIO)
        self.assertFalse((tx_mroot / sv_sub).exists())
        self.assertNotIn(sv_sub, (tx_mroot / packs.MODELS_MANIFEST_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="research-rag-cpu"), str(tx_mroot.resolve()))
        retry_ok = packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="FunAudioLLM/SenseVoiceSmall", target_root=tx_mroot)
        self.assertEqual(retry_ok["status"], "INSTALLED")
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="voice-clinic-cpu"), str(tx_mroot.resolve()))

        fresh_eio = self.base / "fresh_eio_dst"
        fresh_eio.mkdir()
        fresh_ino = fresh_eio.stat().st_ino

        def _eio_fresh_mf(fd: int) -> None:
            if os.fstat(fd).st_ino == fresh_ino and (fresh_eio / packs.MODELS_MANIFEST_FILENAME).is_file():
                raise OSError(errno.EIO, "simulated fresh dir fsync EIO")
            orig_fsync(fd)

        with patch("os.fsync", side_effect=_eio_fresh_mf), self.assertRaises(OSError):
            packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="FunAudioLLM/SenseVoiceSmall", target_root=fresh_eio)
        self.assertFalse((fresh_eio / packs.MODELS_MANIFEST_FILENAME).exists())
        self.assertFalse((fresh_eio / sv_sub).exists())
        self.assertEqual(
            packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="FunAudioLLM/SenseVoiceSmall", target_root=fresh_eio)["status"],
            "INSTALLED",
        )

        # Post-rename artifact parent-dir fsync(EIO) rollback cleans up the newly renamed file + parent dirs & allows retry!
        def _eio_after_artifact_replace(fd: int) -> None:
            fw_dir = tx_mroot / fw_sub
            if fw_dir.is_dir() and os.fstat(fd).st_ino == fw_dir.stat().st_ino and (fw_dir / "model.bin").is_file():
                raise OSError(errno.EIO, "simulated artifact parent dir fsync EIO after replace")
            orig_fsync(fd)

        with patch("os.fsync", side_effect=_eio_after_artifact_replace), self.assertRaises(OSError) as cm_art_eio:
            packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="Systran/faster-whisper-small", target_root=tx_mroot)
        self.assertEqual(cm_art_eio.exception.errno, errno.EIO)
        self.assertFalse((tx_mroot / fw_sub).exists())
        self.assertEqual(packs.validate_model_root(tx_mroot, pack_id="voice-clinic-cpu"), str(tx_mroot.resolve()))
        self.assertEqual(
            packs.install_pack(ws, "voice-clinic-cpu", source_root=conc_src, model_filter="Systran/faster-whisper-small", target_root=tx_mroot)["status"],
            "INSTALLED",
        )

        # 10) Legacy writable root (no pre-existing .medcare_models.lock) creates & holds LOCK_SH on first read so concurrent first install queues cleanly!
        legacy_root = self.base / "legacy_writable_mroot"
        (legacy_root / sv_sub).mkdir(parents=True)
        (legacy_root / sv_sub / "model.pt").write_bytes(b"LEGACY_SV")
        packs.write_models_manifest(legacy_root, pack_ids=["voice-clinic-cpu"])
        (legacy_root / packs.MODELS_LOCK_FILENAME).unlink()
        self.assertFalse((legacy_root / packs.MODELS_LOCK_FILENAME).exists())

        # Read-only directory (0555) without lock file still validates cleanly without write permission
        os.chmod(legacy_root, 0o555)
        try:
            self.assertEqual(packs.validate_model_root(legacy_root, pack_id="voice-clinic-cpu"), str(legacy_root.resolve()))
            self.assertFalse((legacy_root / packs.MODELS_LOCK_FILENAME).exists())
        finally:
            os.chmod(legacy_root, 0o755)

        orig_read_mf = packs._read_manifest_file_strict_perms
        leg_errors: list[BaseException] = []
        leg_install_res: list[dict] = []
        leg_writer_threads: list[threading.Thread] = []

        def _first_install_on_legacy() -> None:
            try:
                leg_install_res.append(packs.install_pack(conc_ws, "voice-clinic-cpu", source_root=conc_src, model_filter="Systran/faster-whisper-small", target_root=legacy_root))
            except BaseException as exc:  # pragma: no cover
                leg_errors.append(exc)

        def _hooked_legacy_read_mf(root: Path, filename: str, **kw):
            raw = orig_read_mf(root, filename, **kw)
            if root.resolve() == legacy_root.resolve() and filename == packs.MODELS_MANIFEST_FILENAME and not leg_writer_threads:
                wt = threading.Thread(target=_first_install_on_legacy)
                leg_writer_threads.append(wt)
                wt.start()
                time.sleep(0.03)
            return raw

        with patch.object(packs, "_read_manifest_file_strict_perms", side_effect=_hooked_legacy_read_mf):
            self.assertEqual(packs.validate_model_root(legacy_root, pack_id="voice-clinic-cpu"), str(legacy_root.resolve()))
            for wt in leg_writer_threads:
                wt.join(timeout=15)
        self.assertEqual(leg_errors, [])
        self.assertEqual([r["status"] for r in leg_install_res], ["INSTALLED"])
        self.assertTrue((legacy_root / packs.MODELS_LOCK_FILENAME).is_file())
        self.assertEqual(packs.validate_model_root(legacy_root, pack_id="voice-clinic-cpu"), str(legacy_root.resolve()))

    def test_pack_run_actions_gates_gpu_dispatch_and_isolated_cpu_subprocess(self):
        ws = self.base / "run_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        _write_ct_16(ws / "raw/CT16")
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        os.environ["MEDCARE_HOME"] = str(ws / "state")
        cat = viewer.catalog()
        tok, sid = cat["token"], cat["series"][0]["series"]

        hb_acts = self._cli_json(["pack", "run", str(ws), "hepatobiliary-gpu", "--list-actions"])
        self.assertFalse(hb_acts["pack_enabled"])
        self.assertEqual(hb_acts["actions_count"], 8)
        self.assertIn("RapidAI/RapidOCR", [a["model_id"] for a in hb_acts["actions"]])

        # Valid 3D NIfTI volume fixture for 3D actions
        vol_sitk = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.int16))
        vol_sitk.SetSpacing([1.0, 1.0, 2.0])
        nii_in = self.base / "syn_vol.nii.gz"
        sitk.WriteImage(vol_sitk, str(nii_in), useCompression=True)
        mask_sitk = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.uint8))
        mask_sitk.CopyInformation(vol_sitk)
        tmp_m_nii = self.base / "liver_segment_1.nii.gz"
        sitk.WriteImage(mask_sitk, str(tmp_m_nii), useCompression=True)
        mask_tar_buf = io.BytesIO()
        with tarfile.open(fileobj=mask_tar_buf, mode="w:gz") as mtf:
            mtf.add(str(tmp_m_nii), arcname="liver_segment_1.nii.gz")
        mask_tar_bytes = mask_tar_buf.getvalue()

        # 1) Disabled-pack rejection, personal-default vs explicit opt-in provenance, and workspace top-level policy override
        with self.assertRaises(PermissionError):
            packs.run_pack(ws, "spine-mri-gpu", dry_run=True)
        self._cli_json(["pack", "enable", str(ws), "hepatobiliary-gpu"])
        pan_dry = self._cli_json(["pack", "run", str(ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run"])
        self.assertEqual(pan_dry["status"], "DRY_RUN")
        self.assertEqual(pan_dry["license_gate"]["effective_license_policy"], "personal_noncommercial_default")
        self.assertFalse(pan_dry["license_gate"]["cli_allow_noncommercial"])
        self.assertFalse(pan_dry["license_gate"]["workspace_noncommercial_opt_in"])
        self.assertTrue(pan_dry["license_gate"]["noncommercial_required"])
        with self.assertRaises(PermissionError):
            self._cli_json(["pack", "run", str(ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run", "--commercial-only"])

        en_gm_def = self._cli_json(["pack", "enable", str(ws), "general-multimodal-gpu"])
        self.assertNotIn("accept_gated_terms", en_gm_def["pack_config"])
        self.assertFalse(en_gm_def["pack_config"]["explicit_accept_gated_terms"])
        sig_dry = self._cli_json(["pack", "run", str(ws), "general-multimodal-gpu", "--model", "google/medsiglip-448", "--dry-run"])
        self.assertEqual(sig_dry["status"], "DRY_RUN")
        self.assertEqual(sig_dry["license_gate"]["effective_license_policy"], "personal_noncommercial_default")
        self.assertFalse(sig_dry["license_gate"]["cli_accept_gated_terms"])
        self.assertFalse(sig_dry["license_gate"]["workspace_gated_terms_opt_in"])
        self.assertFalse(sig_dry["license_gate"]["upstream_terms_verified"])

        en_gm_exp = self._cli_json(["pack", "enable", str(ws), "general-multimodal-gpu", "--allow-noncommercial", "--accept-gated-terms"])
        self.assertIs(en_gm_exp["pack_config"]["accept_gated_terms"], True)
        sig_exp = self._cli_json(["pack", "run", str(ws), "general-multimodal-gpu", "--model", "google/medsiglip-448", "--dry-run", "--accept-gated-terms"])
        self.assertTrue(sig_exp["license_gate"]["cli_accept_gated_terms"])
        self.assertTrue(sig_exp["license_gate"]["workspace_gated_terms_opt_in"])
        self.assertEqual(sig_exp["license_gate"]["workspace_opt_in_provenance"]["gated_terms"], "explicit_cli_flag")
        self.assertFalse(sig_exp["license_gate"]["upstream_terms_verified"])
        with self.assertRaises(PermissionError):
            packs.run_pack(ws, "general-multimodal-gpu", model="google/medsiglip-448", dry_run=True, accept_gated_terms=False)

        # Legacy upgrade state (allow_noncommercial=true / accept_gated_terms=true WITHOUT explicit_* provenance fields)
        # MUST NOT report workspace_*_opt_in=True, while preserving personal-default execution
        pf_file = ws / "state/packs.json"
        saved_pf = pf_file.read_text(encoding="utf-8")
        leg_obj = json.loads(saved_pf)
        leg_obj["pack_configs"]["general-multimodal-gpu"] = {
            "enabled_at": "2027-01-01T00:00:00Z",
            "tier": "gpu",
            "license_classification": "gated_terms_required",
            "commercial_only": False,
            "allow_noncommercial": True,
            "accept_gated_terms": True,
        }
        pf_file.write_text(json.dumps(leg_obj), encoding="utf-8")
        sig_leg = self._cli_json(["pack", "run", str(ws), "general-multimodal-gpu", "--model", "google/medsiglip-448", "--dry-run"])
        self.assertEqual(sig_leg["status"], "DRY_RUN")
        self.assertEqual(sig_leg["license_gate"]["effective_license_policy"], "personal_noncommercial_default")
        self.assertFalse(sig_leg["license_gate"]["workspace_noncommercial_opt_in"])
        self.assertFalse(sig_leg["license_gate"]["workspace_gated_terms_opt_in"])
        self.assertEqual(
            sig_leg["license_gate"]["workspace_opt_in_provenance"],
            {"noncommercial": "unverified_legacy_state", "gated_terms": "unverified_legacy_state"},
        )
        pf_file.write_text(saved_pf, encoding="utf-8")

        # Workspace-level commercial_only=true / allow_noncommercial=false MUST override pre-existing personal pack_configs and persist across enable/disable
        for top_k, top_v in (("commercial_only", True), ("allow_noncommercial", False)):
            pf_obj = json.loads(saved_pf)
            pf_obj[top_k] = top_v
            pf_file.write_text(json.dumps(pf_obj), encoding="utf-8")
            with self.assertRaises(PermissionError):
                self._cli_json(["pack", "run", str(ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run"])
            packs.enable_pack(ws, "voice-clinic-cpu")
            packs.disable_pack(ws, "voice-clinic-cpu")
            persisted = json.loads(pf_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted.get(top_k), top_v)
            with self.assertRaises(PermissionError):
                self._cli_json(["pack", "run", str(ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run"])
        pf_file.write_text(saved_pf, encoding="utf-8")

        # Unimplemented GPU extension action MUST return status="unavailable" & exit 3 (with & without legacy flags)
        png_in = self.base / "slide.png"
        from PIL import Image
        Image.new("RGB", (16, 16), color=(10, 20, 30)).save(png_in)
        unimpl_buf = io.StringIO()
        with contextlib.redirect_stdout(unimpl_buf), self.assertRaises(SystemExit) as cm_unimpl:
            cli.main([
                "pack", "run", str(ws), "general-multimodal-gpu", "--model", "google/medsiglip-448",
                "--input", str(png_in), "--allow-noncommercial", "--accept-gated-terms", "--json",
            ])
        self.assertEqual(cm_unimpl.exception.code, 3)
        self.assertEqual(json.loads(unimpl_buf.getvalue())["status"], "unavailable")

        # Local subprocess_gpu permits personal default, and enforces local MEDCARE_COMMERCIAL_ONLY=1 / MEDCARE_ALLOW_NONCOMMERCIAL=0 even when MEDCARE_GPU_SSH is set!
        self._cli_json(["pack", "enable", str(ws), "spine-mri-gpu"])
        self.assertEqual(packs._clean_subprocess_env(allow_nc=True, verified_mroot=None)["MEDCARE_ALLOW_NONCOMMERCIAL"], "1")
        self.assertEqual(packs.run_pack(ws, "spine-mri-gpu", model="spinetools/SpineNet", input_path=str(nii_in))["exit_code"], 3)
        for co_env in ({"MEDCARE_COMMERCIAL_ONLY": "1"}, {"MEDCARE_ALLOW_NONCOMMERCIAL": "0"}):
            with patch.dict(os.environ, {"MEDCARE_GPU_SSH": "medcare-gpu@gpu-node", **co_env}), \
                 patch.object(gpu_client, "_ssh_call", return_value=({"ok": True, "noncommercial_runtime_enabled": True}, b"")):
                self.assertEqual(packs._clean_subprocess_env(allow_nc=True, verified_mroot=None)["MEDCARE_ALLOW_NONCOMMERCIAL"], "0")
                with self.assertRaises(PermissionError):
                    packs.run_pack(ws, "spine-mri-gpu", model="spinetools/SpineNet", input_path=str(nii_in))

        # 2) Input kind boundary enforcement (reject mismatched file types & outside-inbox images before SSH)
        bad_txt = self.base / "note.txt"
        bad_txt.write_text(" clinical query text\nsecond abstract line\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            packs.run_pack(ws, "hepatobiliary-gpu", model="wasserth/TotalSegmentator", input_path=str(bad_txt), allow_noncommercial=True)
        with self.assertRaises(ValueError):
            packs.run_pack(ws, "hepatobiliary-gpu", model="RapidAI/RapidOCR", input_path=str(png_in), allow_noncommercial=True)

        # 3) Voice & RAG CPU isolated subprocess adapters (real child PID, socket network block, and preserved RAG embeddings/similarity)
        src_cpu = self.base / "cpu_src"
        for sub, fn in [
            ("funaudiollm--sensevoicesmall/e8033a3e", "model.pt"),
            ("systran--faster-whisper-small/536b0662", "model.bin"),
            ("ncbi--medcpt-query-encoder/d83a36cc", "model.safetensors"),
            ("ncbi--medcpt-article-encoder/d05a736d", "model.safetensors"),
        ]:
            (src_cpu / sub).mkdir(parents=True)
            (src_cpu / sub / fn).write_bytes(b"SYN_WEIGHT")
        cpu_mroot = self.base / "cpu_mroot"
        self._cli_json(["pack", "install", str(ws), "voice-clinic-cpu", "--source-root", str(src_cpu), "--target-root", str(cpu_mroot), "--enable"])
        self._cli_json(["pack", "install", str(ws), "research-rag-cpu", "--source-root", str(src_cpu), "--target-root", str(cpu_mroot), "--enable"])

        wav_in = self.base / "consult.wav"
        wav_in.write_bytes(b"RIFF_SYN_AUDIO")
        dry_run_rec = self._cli_json(["pack", "run", str(ws), "voice-clinic-cpu", "--model", "Systran/faster-whisper-small", "--input", str(wav_in), "--dry-run"])
        self.assertEqual(dry_run_rec["status"], "DRY_RUN")
        self.assertEqual(dry_run_rec["remote_readiness"], "unchecked_in_dry_run")
        self.assertEqual(dry_run_rec["verified_revision"], "536b0662742c02347bc0e980a01041f333bce120")

        fake_site = self.base / "fake_site"
        fake_site.mkdir()
        (fake_site / "faster_whisper.py").write_text(
            "import errno, os, socket, types\nfrom pathlib import Path\n"
            "class WhisperModel:\n"
            "    def __init__(self, mdir, device='cpu', compute_type='int8', local_files_only=False):\n"
            "        assert local_files_only is True and 'HF_TOKEN' not in os.environ and (Path(mdir) / 'model.bin').is_file()\n"
            "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "        try:\n"
            "            assert s.connect_ex(('198.51.100.1', 443)) == errno.ENETUNREACH\n"
            "        finally:\n"
            "            s.close()\n"
            "    def transcribe(self, path):\n"
            "        return [types.SimpleNamespace(text='synthetic ward note')], types.SimpleNamespace(language='en')\n",
            encoding="utf-8",
        )
        (fake_site / "transformers.py").write_text(
            "import types\nfrom pathlib import Path\n"
            "class AutoTokenizer:\n"
            "    @staticmethod\n"
            "    def from_pretrained(mdir, local_files_only=False):\n"
            "        assert local_files_only is True and (Path(mdir) / 'model.safetensors').is_file()\n"
            "        return lambda texts, **kw: {'n': len(texts)}\n"
            "class _Vec3D:\n"
            "    def __init__(self, n):\n"
            "        self._d = [[[3.0, 4.0, 0.0, 0.0]] if i == 0 else [[0.0, 4.0, 3.0, 0.0]] for i in range(n)]\n"
            "    def __getitem__(self, idx):\n"
            "        return [r[0] for r in self._d]\n"
            "class AutoModel:\n"
            "    @staticmethod\n"
            "    def from_pretrained(mdir, local_files_only=False):\n"
            "        return lambda **enc: types.SimpleNamespace(last_hidden_state=_Vec3D(enc['n']))\n",
            encoding="utf-8",
        )
        out_receipt_p = self.base / "voice_receipt.json"
        rag_out_p = self.base / "rag_receipt.json"
        with patch.dict(os.environ, {"PYTHONPATH": f"{fake_site}:{ENGINE_ROOT / 'src'}", "HF_TOKEN": "hf_SHOULD_NOT_ENTER_SUBPROC"}):
            ok_rec = self._cli_json(["pack", "run", str(ws), "voice-clinic-cpu", "--model", "Systran/faster-whisper-small", "--input", str(wav_in), "--output", str(out_receipt_p)])
            rag_rec = self._cli_json(["pack", "run", str(ws), "research-rag-cpu", "--model", "ncbi/MedCPT-Query-Encoder", "--input", str(bad_txt), "--output", str(rag_out_p)])
        self.assertEqual(ok_rec["status"], "SUCCEEDED")
        self.assertNotEqual(ok_rec["adapter_pid"], os.getpid())
        self.assertEqual(rag_rec["result"]["embeddings"], [[0.6, 0.8, 0.0, 0.0], [0.0, 0.8, 0.6, 0.0]])
        self.assertEqual(rag_rec["result"]["cosine_similarity"], [[1.0, 0.64], [0.64, 1.0]])

        # 4) Real _ssh_call (mocking ONLY subprocess.run): token:series writes real .tar.gz, cached mask provenance + readable .nii,
        #    stderr secret scrubbed BEFORE 300-char truncation, and corrupt packet JSON caught as exit 4!
        ping_pkt = io.BytesIO()
        gpu_worker.write_packet(ping_pkt, {"ok": True, "noncommercial_runtime_enabled": True, "model_root": "/remote/verified/models", "worker_sha256": "a" * 64}, b"")
        seg_pkt = io.BytesIO()
        gpu_worker.write_packet(seg_pkt, {"ok": True, "task": "liver_segments", "masks_count": 1}, mask_tar_bytes)

        def _fake_ssh_subproc(cmd, input=b"", **kw):
            req_h, _ = gpu_worker.read_packet(io.BytesIO(input))
            out_b = ping_pkt.getvalue() if req_h["action"] == "ping" else seg_pkt.getvalue()
            return subprocess.CompletedProcess(cmd, 0, stdout=out_b, stderr=b"")

        ser_tar_out = self.base / "segmentation.tar.gz"
        with patch.dict(os.environ, {"MEDCARE_GPU_SSH": "medcare-gpu@gpu-node"}), \
             patch("medcare_gpu_plugin.client.subprocess.run", side_effect=_fake_ssh_subproc):
            ser_seg = self._cli_json([
                "pack", "run", str(ws), "hepatobiliary-gpu", "--model", "wasserth/TotalSegmentator",
                "--input", f"{tok}:{sid}", "--output", str(ser_tar_out), "--allow-noncommercial",
            ])
        self.assertEqual(ser_seg["status"], "SUCCEEDED")
        self.assertEqual(ser_seg["model_source"], "remote_worker_managed")
        self.assertIsNone(ser_seg["verified_revision"])
        self.assertTrue(tarfile.is_tarfile(ser_tar_out))
        with tarfile.open(ser_tar_out, "r:gz") as vtf:
            self.assertEqual(vtf.getnames(), ["liver_segment_1.nii.gz"])

        # Subsequent local cached token:series run with a new --model-root MUST report cached_workspace_mask (verified_revision=None) & write readable uncompressed .nii!
        ts_local_mroot = self.base / "ts_local_mroot"
        _populate_totalseg_spec(ts_local_mroot / "totalsegmentator/nnunet/results", 570, "liver_segments", "nnUNetTrainerNoMirroring", "nnUNetPlans", "3d_fullres")
        packs.write_models_manifest(ts_local_mroot, pack_ids=["hepatobiliary-gpu"])
        plain_nii_out = self.base / "cached_seg.nii"
        with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}), \
             patch.object(gpu_worker, "probe_gpu", return_value={"cuda_available": True, "totalsegmentator_installed": True}):
            cached_seg = self._cli_json([
                "pack", "run", str(ws), "hepatobiliary-gpu", "--model", "wasserth/TotalSegmentator",
                "--model-root", str(ts_local_mroot), "--input", f"{tok}:{sid}", "--output", str(plain_nii_out), "--allow-noncommercial",
            ])
        self.assertEqual(cached_seg["model_source"], "cached_workspace_mask")
        self.assertTrue(cached_seg["cached"])
        self.assertIsNone(cached_seg["verified_revision"])
        raw_nii_head = plain_nii_out.read_bytes()[:4]
        self.assertNotEqual(raw_nii_head[:2], b"\x1f\x8b")
        self.assertEqual(struct.unpack("<i", raw_nii_head)[0], 348)
        self.assertEqual(sitk.ReadImage(str(plain_nii_out)).GetSize(), (8, 8, 16))

        # Direct _ssh_call tests via subprocess.run: (a) secret across 300-byte stderr boundary scrubbed BEFORE slice; (b) bad JSON packet caught as exit 4
        boundary_tok = "hf_SSHREALBOUNDARY9876543210ABCDEF"
        ssh_stderr_b = (("P" * 280) + f"Bearer {boundary_tok} " + ("Q" * 290)).encode("utf-8")
        for bad_proc in (
            subprocess.CompletedProcess(["ssh"], 255, stdout=b"", stderr=ssh_stderr_b),
            subprocess.CompletedProcess(["ssh"], 0, stdout=struct.pack(">I", 12) + b"{bad-json!!!", stderr=ssh_stderr_b),
        ):
            ssh_err_buf = io.StringIO()
            with patch.dict(os.environ, {"MEDCARE_GPU_SSH": "medcare-gpu@gpu-node"}), \
                 patch("medcare_gpu_plugin.client.subprocess.run", return_value=bad_proc), \
                 contextlib.redirect_stdout(ssh_err_buf), self.assertRaises(SystemExit) as cm_ssh_err:
                cli.main(["pack", "run", str(ws), "hepatobiliary-gpu", "--model", "wasserth/TotalSegmentator", "--input", str(nii_in), "--allow-noncommercial", "--json"])
            self.assertEqual(cm_ssh_err.exception.code, 4)
            err_json_txt = ssh_err_buf.getvalue()
            self.assertNotIn("SSHREALBOUNDARY", err_json_txt)
            self.assertNotIn("9876543210ABCDEF", err_json_txt)
            self.assertEqual(json.loads(err_json_txt)["status"], "ADAPTER_FAILED")

        # 5) Dental nnUNetv2 & TotalSpineSeg CLI layouts: reject safetensors-only; require exact Dataset101+102 under nnUNet/results & package ONLY step2_output!
        self._cli_json(["pack", "enable", str(ws), "dental-cbct-gpu"])
        st_only_mroot = self.base / "st_only_dental"
        st_tr = st_only_mroot / "gaudot--slicerdentalsegmentator/1e9cdb8e/Dataset111_Dental/nnUNetTrainer__nnUNetPlans__3d_fullres"
        (st_tr / "fold_0").mkdir(parents=True)
        (st_tr / "dataset.json").write_text("{}", encoding="utf-8")
        (st_tr / "plans.json").write_text("{}", encoding="utf-8")
        _write_nnunet_safetensors(st_tr / "fold_0/checkpoint_final.safetensors")
        packs.write_models_manifest(st_only_mroot, pack_ids=["dental-cbct-gpu"])
        st_only_res = packs.run_pack(ws, "dental-cbct-gpu", model_root=st_only_mroot, input_path=str(nii_in))
        self.assertEqual(st_only_res["status"], "unavailable")
        self.assertEqual(st_only_res["exit_code"], 3)

        dental_mroot = self.base / "dental_mroot"
        ds111 = dental_mroot / "gaudot--slicerdentalsegmentator/1e9cdb8e/Dataset111_Dental/nnUNetTrainer__nnUNetPlans__3d_fullres"
        (ds111 / "fold_0").mkdir(parents=True)
        (ds111 / "dataset.json").write_text("{}", encoding="utf-8")
        (ds111 / "plans.json").write_text("{}", encoding="utf-8")
        _write_valid_pth_zip(ds111 / "fold_0/checkpoint_final.pth")
        packs.write_models_manifest(dental_mroot, pack_ids=["dental-cbct-gpu"])
        self._cli_json(["pack", "enable", str(ws), "dental-cbct-gpu", "--model-root", str(dental_mroot)])

        spine_mroot = self.base / "spine_mroot"
        tss_res = spine_mroot / "neuropoly--totalspineseg/b062b10e/nnUNet/results"
        _populate_totalseg_spec(tss_res, 101, "TotalSpineSeg_step1", "nnUNetTrainerDAExtGPU", "nnUNetPlans", "3d_fullres")
        _populate_totalseg_spec(tss_res, 102, "TotalSpineSeg_step2", "nnUNetTrainerDAExtGPU", "nnUNetPlans", "3d_fullres")
        (tss_res / "Dataset101_TotalSpineSeg_step1/nnUNetTrainerDAExtGPU__nnUNetPlans__3d_fullres/fold_0/checkpoint_final.pth").rename(
            tss_res / "Dataset101_TotalSpineSeg_step1/nnUNetTrainerDAExtGPU__nnUNetPlans__3d_fullres/fold_0/checkpoint_best.pth"
        )
        packs.write_models_manifest(spine_mroot, pack_ids=["spine-mri-gpu"])
        self._cli_json(["pack", "enable", str(ws), "spine-mri-gpu", "--model-root", str(spine_mroot), "--allow-noncommercial"])

        fake_gpu_site = self.base / "fake_gpu_site"
        fake_gpu_site.mkdir()
        (fake_gpu_site / "nnunetv2.py").write_text("", encoding="utf-8")
        (fake_gpu_site / "totalspineseg.py").write_text("", encoding="utf-8")
        (fake_gpu_site / "torch.py").write_text(
            "class cuda:\n    @staticmethod\n    def is_available(): return True\n", encoding="utf-8"
        )
        fake_cli_bin = self.base / "fake_cli_bin"
        fake_cli_bin.mkdir()
        nn_exe = fake_cli_bin / "nnUNetv2_predict"
        nn_exe.write_text(
            f"#!{sys.executable}\nimport errno, os, shutil, socket, sys\nfrom pathlib import Path\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "assert s.connect_ex(('198.51.100.1', 443)) == errno.ENETUNREACH; s.close()\n"
            "assert Path(os.environ['nnUNet_results']).joinpath('Dataset111_Dental').is_dir()\n"
            "assert '-chk' in sys.argv and sys.argv[sys.argv.index('-chk') + 1] == 'checkpoint_final.pth'\n"
            "out_d = Path(sys.argv[sys.argv.index('-o') + 1])\n"
            f"shutil.copy2({str(tmp_m_nii)!r}, out_d / 'case.nii.gz')\n",
            encoding="utf-8",
        )
        nn_exe.chmod(0o755)
        tss_exe = fake_cli_bin / "totalspineseg"
        tss_exe.write_text(
            f"#!{sys.executable}\nimport os, shutil, sys\nfrom pathlib import Path\n"
            "dd = Path(sys.argv[sys.argv.index('--data-dir') + 1])\n"
            "assert (dd / 'nnUNet/results/Dataset101_TotalSpineSeg_step1').is_dir() and (dd / 'nnUNet/results/Dataset102_TotalSpineSeg_step2').is_dir()\n"
            "out_d = Path(sys.argv[2])\n"
            "(out_d / 'step1_output').mkdir(parents=True); (out_d / 'step2_output').mkdir(parents=True)\n"
            f"shutil.copy2({str(tmp_m_nii)!r}, out_d / 'step1_output/intermediate_step1.nii.gz')\n"
            f"shutil.copy2({str(tmp_m_nii)!r}, out_d / 'step2_output/final_spine_seg.nii.gz')\n",
            encoding="utf-8",
        )
        tss_exe.chmod(0o755)
        dental_out_nii = self.base / "dental_mask.nii.gz"
        spine_out_tar = self.base / "spine_masks.tar.gz"
        with patch.dict(os.environ, {
            "PYTHONPATH": f"{fake_gpu_site}:{ENGINE_ROOT / 'src'}",
            "PATH": f"{fake_cli_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "MEDCARE_ALLOW_NONCOMMERCIAL": "1",
        }):
            for bad_tag, s1_slug, fold_idx in [("alt_ds", "AltStep1", 0), ("fold1_only", "TotalSpineSeg_step1", 1)]:
                bad_sp = self.base / f"bad_spine_{bad_tag}"
                bad_res = bad_sp / "neuropoly--totalspineseg/b062b10e/nnUNet/results"
                _populate_totalseg_spec(bad_res, 101, s1_slug, "nnUNetTrainerDAExtGPU", "nnUNetPlans", "3d_fullres", fold=fold_idx)
                _populate_totalseg_spec(bad_res, 102, "TotalSpineSeg_step2", "nnUNetTrainerDAExtGPU", "nnUNetPlans", "3d_fullres", fold=fold_idx)
                packs.write_models_manifest(bad_sp, pack_ids=["spine-mri-gpu"])
                bad_sp_res = packs.run_pack(ws, "spine-mri-gpu", model="neuropoly/totalspineseg", model_root=bad_sp, input_path=str(nii_in), allow_noncommercial=True)
                self.assertEqual(bad_sp_res["status"], "unavailable")
                self.assertEqual(bad_sp_res["exit_code"], 3)
                self.assertIn("Dataset101_TotalSpineSeg_step1", bad_sp_res["diagnostic"])
            den_ok = self._cli_json(["pack", "run", str(ws), "dental-cbct-gpu", "--input", f"{tok}:{sid}", "--output", str(dental_out_nii)])
            sp_ok = self._cli_json(["pack", "run", str(ws), "spine-mri-gpu", "--model", "neuropoly/totalspineseg", "--input", str(nii_in), "--output", str(spine_out_tar), "--allow-noncommercial"])
        self.assertEqual(den_ok["status"], "SUCCEEDED")
        self.assertEqual(dental_out_nii.read_bytes(), tmp_m_nii.read_bytes())
        self.assertEqual(sp_ok["status"], "SUCCEEDED")
        self.assertEqual(sp_ok["masks_persisted"], ["final_spine_seg.nii.gz"])
        with tarfile.open(spine_out_tar, "r:gz") as stf:
            self.assertEqual(stf.getnames(), ["final_spine_seg.nii.gz"])

    def test_live_archive_meta_markers_and_mixed_pack_noncommercial_scoping(self):
        ws = self.base / "live_reg_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))

        # (a) Shared read-only archive with .gitattributes/.DS_Store in SHA256SUMS + IT .sha256/.verified markers on disk
        it_src = self.base / "it_ro_archive"
        q_sub = "ncbi--medcpt-query-encoder/d83a36cc"
        (it_src / q_sub / "imgs").mkdir(parents=True)
        (it_src / q_sub / "model.safetensors").write_bytes(b"MEDCPT_REAL_SAFES")
        (it_src / q_sub / "config.json").write_text('{"hidden_size":768}\n', encoding="utf-8")
        (it_src / q_sub / ".gitattributes").write_text("*.safetensors filter=lfs\n", encoding="utf-8")
        (it_src / q_sub / "imgs/.DS_Store").write_bytes(b"DSSTORE")
        (it_src / q_sub / ".sha256").write_text("it-marker\n", encoding="utf-8")
        (it_src / q_sub / ".verified").write_text("verified-by-it\n", encoding="utf-8")
        sums_rels = (f"{q_sub}/.gitattributes", f"{q_sub}/imgs/.DS_Store", f"{q_sub}/config.json", f"{q_sub}/model.safetensors")
        sums_txt = "\n".join(
            f"{hashlib.sha256((it_src / rf).read_bytes()).hexdigest()}  {rf}" for rf in sums_rels
        ) + "\n"
        (it_src / "SHA256SUMS").write_text(sums_txt, encoding="utf-8")

        dst_models = self.base / "it_staged_models"
        inst = self._cli_json([
            "pack", "install", str(ws), "research-rag-cpu", "--model", "ncbi/MedCPT-Query-Encoder",
            "--source-root", str(it_src), "--target-root", str(dst_models), "--enable",
        ])
        self.assertEqual(inst["status"], "INSTALLED")
        self.assertTrue(inst["sha256sums_verified"])
        self.assertEqual(inst["staged_files_count"], 2)
        self.assertEqual(packs.validate_model_root(dst_models, pack_id="research-rag-cpu"), str(dst_models.resolve()))
        mf_files = sorted(json.loads((dst_models / packs.MODELS_MANIFEST_FILENAME).read_text(encoding="utf-8"))["files"])
        self.assertEqual(mf_files, [f"{q_sub}/config.json", f"{q_sub}/model.safetensors"])

        # Real weight tamper, missing config, and extra unlisted weight MUST still hard-fail
        (it_src / q_sub / "model.safetensors").write_bytes(b"TAMPERED_SAFES")
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", model_filter="ncbi/MedCPT-Query-Encoder", source_root=it_src, target_root=self.base / "bad_tamper")
        (it_src / q_sub / "model.safetensors").write_bytes(b"MEDCPT_REAL_SAFES")
        (it_src / q_sub / "config.json").unlink()
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", model_filter="ncbi/MedCPT-Query-Encoder", source_root=it_src, target_root=self.base / "bad_missing")
        (it_src / q_sub / "config.json").write_text('{"hidden_size":768}\n', encoding="utf-8")
        (it_src / q_sub / "rogue.bin").write_bytes(b"UNLISTED")
        with self.assertRaises(ValueError):
            packs.install_pack(ws, "research-rag-cpu", model_filter="ncbi/MedCPT-Query-Encoder", source_root=it_src, target_root=self.base / "bad_rogue")
        (it_src / q_sub / "rogue.bin").unlink()

        # Legacy verified destination containing .verified/.sha256 manifest entries MUST reinstall & merge cleanly
        (dst_models / q_sub / ".verified").write_text("legacy-verified\n", encoding="utf-8")
        (dst_models / q_sub / ".sha256").write_text("legacy-sha\n", encoding="utf-8")
        legacy_mf = packs.write_models_manifest(dst_models, pack_ids=["research-rag-cpu"])
        self.assertIn(f"{q_sub}/.verified", legacy_mf["files"])
        reinst = packs.install_pack(ws, "research-rag-cpu", model_filter="ncbi/MedCPT-Query-Encoder", source_root=it_src, target_root=dst_models, enable=True)
        self.assertEqual(reinst["status"], "INSTALLED")
        self.assertEqual(packs.validate_model_root(dst_models, pack_id="research-rag-cpu"), str(dst_models.resolve()))
        post_mf_files = json.loads((dst_models / packs.MODELS_MANIFEST_FILENAME).read_text(encoding="utf-8"))["files"]
        self.assertIn(f"{q_sub}/.verified", post_mf_files)
        self.assertIn(f"{q_sub}/.sha256", post_mf_files)

        # Candidate with local SHA256SUMS + markers but missing payload MUST fail immediately without alias fallback
        local_src = self.base / "local_sums_no_fallback"
        (local_src / q_sub).mkdir(parents=True)
        (local_src / q_sub / ".gitattributes").write_text("*.safetensors filter=lfs\n", encoding="utf-8")
        (local_src / q_sub / ".verified").write_text("verified\n", encoding="utf-8")
        (local_src / q_sub / "SHA256SUMS").write_text(f"{'a' * 64}  model.safetensors\n", encoding="utf-8")
        fb_alias = local_src / "weights/ncbi--medcpt-query-encoder"
        fb_alias.mkdir(parents=True)
        (fb_alias / "model.safetensors").write_bytes(b"UNPINNED_FALLBACK_WEIGHTS")
        no_fb_dst = self.base / "no_fb_dst"
        with self.assertRaisesRegex(ValueError, "missing source files declared"):
            packs.install_pack(ws, "research-rag-cpu", model_filter="ncbi/MedCPT-Query-Encoder", source_root=local_src, target_root=no_fb_dst)
        self.assertFalse(no_fb_dst.exists())

        # (b) Personal default enables without flags; commercial-only enables commercial subset while blocking non-commercial models
        self._cli_json(["pack", "enable", str(ws), "dental-cbct-gpu", "--commercial-only"])
        self._cli_json(["pack", "enable", str(ws), "spine-mri-gpu", "--allow-noncommercial"])
        self._cli_json(["pack", "enable", str(ws), "hepatobiliary-gpu"])

        vol = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.int16))
        vol.SetSpacing([1.0, 1.0, 2.0])
        nii_in = self.base / "mix_ct.nii.gz"
        sitk.WriteImage(vol, str(nii_in), useCompression=True)
        m_img = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.uint8))
        m_img.CopyInformation(vol)
        m_nii = self.base / "vertebrae_body.nii.gz"
        sitk.WriteImage(m_img, str(m_nii), useCompression=True)
        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
            tf.add(str(m_nii), arcname="vertebrae_body.nii.gz")
        slip_png = ws / "inbox/slip.png"
        from PIL import Image
        Image.new("RGB", (32, 32), color=(255, 255, 255)).save(slip_png)

        def _mock_remote_no_nc(_gcfg, hdr, _pay=b"", timeout=600):
            if hdr["action"] == "ping":
                return {"ok": True, "noncommercial_runtime_enabled": False, "model_root": "/remote/weights", "worker_sha256": "b" * 64}, b""
            if hdr["action"] == "ocr":
                return {"ok": True, "lines_count": 1, "text": "ALT\t40.0\tU/L 7-40", "row_boxes": []}, b""
            return {"ok": True, "task": hdr.get("task", "total"), "masks_count": 1}, tbuf.getvalue()

        out_vert = self.base / "out_vert.nii.gz"
        out_tot = self.base / "out_total.nii"
        with patch.dict(os.environ, {"MEDCARE_GPU_SSH": "nvidia@gpu-worker"}), \
             patch.object(gpu_client, "_ssh_call", side_effect=_mock_remote_no_nc):
            vert_ok = self._cli_json([
                "pack", "run", str(ws), "spine-mri-gpu", "--model", "wasserth/TotalSegmentator:vertebrae_body",
                "--input", str(nii_in), "--output", str(out_vert), "--allow-noncommercial",
            ])
            tot_ok = self._cli_json([
                "pack", "run", str(ws), "hepatobiliary-gpu", "--model", "wasserth/TotalSegmentator",
                "--task", "total", "--input", str(nii_in), "--output", str(out_tot),
            ])
            ocr_ok = self._cli_json([
                "pack", "run", str(ws), "hepatobiliary-gpu", "--model", "RapidAI/RapidOCR",
                "--input", str(slip_png), "--allow-noncommercial",
            ])
            self.assertEqual(vert_ok["status"], "SUCCEEDED")
            self.assertFalse(vert_ok["license_gate"]["noncommercial_required"])
            self.assertTrue(vert_ok["license_gate"]["workspace_noncommercial_opt_in"])
            self.assertTrue(vert_ok["license_gate"]["cli_allow_noncommercial"])
            self.assertFalse(tot_ok["license_gate"]["workspace_noncommercial_opt_in"])
            self.assertFalse(tot_ok["license_gate"]["cli_allow_noncommercial"])
            self.assertEqual(tot_ok["status"], "SUCCEEDED")
            self.assertEqual(ocr_ok["status"], "SUCCEEDED")
            for nc_pack, nc_model, nc_in in (
                ("hepatobiliary-gpu", "MIC-DKFZ/nnUNet_panorama", nii_in),
                ("hepatobiliary-gpu", "Qwen/Qwen2.5-VL-3B-Instruct", slip_png),
            ):
                with self.assertRaises(PermissionError):
                    packs.run_pack(ws, nc_pack, model=nc_model, input_path=str(nc_in))
            with patch.dict(os.environ, {"MEDCARE_COMMERCIAL_ONLY": "1"}):
                with self.assertRaises(PermissionError):
                    packs.run_pack(ws, "spine-mri-gpu", model="spinetools/SpineNet", input_path=str(nii_in))

    def test_pipeline_slots_zero_orphan_bijection_and_hardware_tier_scaling(self):
        cat = packs.load_catalog()
        ext_entries = [m["model_id"] for pk in cat["packs"] for m in pk["models"] if m["model_id"] != packs.BUILTIN_CORE_MODEL_ID]
        distinct_bases = {packs.model_base_id(m) for m in ext_entries} | {packs.BUILTIN_RAPIDOCR_MODEL_ID}
        self.assertEqual(len(ext_entries), 25)
        self.assertEqual(len(distinct_bases), 24)

        slots = cat["pipeline_slots"]
        self.assertEqual([s["slot_id"] for s in slots], [f"S{i}" for i in range(1, 13)])
        self.assertEqual(
            [s["stage"] for s in slots],
            ["intake"] * 2 + ["imaging"] * 6 + ["screening"] * 2 + ["evidence_reasoning"] * 2,
        )
        mapped = [mid for s in slots for opt in s["options"] for mid in opt["model_ids"]]
        self.assertEqual(len(mapped), len(set(mapped)))
        self.assertEqual(set(mapped), set(ext_entries))
        self.assertIn(packs.BUILTIN_RAPIDOCR_MODEL_ID, slots[0]["cpu_fallback"]["model_ids"])
        for s in slots:
            self.assertEqual(s["cpu_fallback"]["vram_req_gib"], 0.0)
            self.assertEqual(s["cpu_fallback"]["pack_id"], "core-cpu")

        # Tampered orphan, duplicate RapidOCR in S8 fallback, undeclared fallback model, and fake GPU tier on subprocess_cpu all fail closed
        raw_cat_txt = (ENGINE_ROOT / "src/medcare_engine/packs_catalog.json").read_text(encoding="utf-8")
        bad_orphan = json.loads(raw_cat_txt)
        bad_orphan["pipeline_slots"][-1]["options"].pop()
        with self.assertRaisesRegex(ValueError, "orphans"):
            packs.validate_catalog_data(bad_orphan)

        bad_dup_ocr = json.loads(raw_cat_txt)
        bad_dup_ocr["pipeline_slots"][7]["cpu_fallback"]["model_ids"].append(packs.BUILTIN_RAPIDOCR_MODEL_ID)
        with self.assertRaisesRegex(ValueError, "S1"):
            packs.validate_catalog_data(bad_dup_ocr)

        bad_undecl = json.loads(raw_cat_txt)
        bad_undecl["pipeline_slots"][7]["cpu_fallback"]["model_ids"].append("synthetic/undeclared-fallback-model")
        with self.assertRaisesRegex(ValueError, "undeclared"):
            packs.validate_catalog_data(bad_undecl)

        bad_exec = json.loads(raw_cat_txt)
        bad_exec["pipeline_slots"][1]["options"][-1]["min_hardware_tier"] = "gpu-16g"
        with self.assertRaisesRegex(ValueError, "CPU-dispatched"):
            packs.validate_catalog_data(bad_exec)

        # Honest core-cpu fallbacks for S8 (no false GrabCut claim) and S11 (offline local evidence review, no external web APIs)
        self.assertIn("roi/quant/quant_3d/segment_3d", slots[7]["cpu_fallback"]["label"])
        self.assertIn("optional gpu plugin", slots[7]["cpu_fallback"]["label"])
        self.assertIn("zero network", slots[10]["cpu_fallback"]["label"])
        self.assertNotIn("E-utilities", slots[10]["cpu_fallback"]["label"])

        # Discrete nvidia-smi auto-detection cleanly distinguishes gpu-32g and gpu-64g
        for mib_b, exp_t in ((b"RTX 5090, 32768\n", "gpu-32g"), (b"H100, 81920\n", "gpu-64g")):
            with patch("medcare_engine.packs._read_host_ram_gib", return_value=128.0), \
                 patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
                 patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
                 patch("subprocess.check_output", return_value=mib_b):
                self.assertEqual(packs.detect_hardware_tier()["detected_tier"], exp_t)

        def _by_slot(plan: dict) -> dict[str, dict]:
            out = {s["slot_id"]: s for s in plan["slots"]}
            for s in plan["slots"]:
                if s["selection_policy"] == "single_best":
                    self.assertLessEqual(len(s["selected_options"]), 1)
                    self.assertLessEqual(sum(1 for o in s["available_options"] if o["selected"]), 1)
                else:
                    sr_seen = [o["sub_role"] for o in s["selected_options"]]
                    self.assertEqual(len(sr_seen), len(set(sr_seen)))
                    for sr in s["sub_roles"]:
                        self.assertLessEqual(sum(1 for o in sr["available_options"] if o["selected"]), 1)
            return out

        # 1. CPU RAM ladder honesty (subprocess_cpu S2 & S11 step cleanly across 0.8G -> 1.2G -> 2.0G -> 16G RAM with 0 VRAM)
        for ram_g, exp_s2, exp_s11 in (
            (0.8, None, None),
            (1.2, ["Systran/faster-whisper-small"], ["ncbi/MedCPT-Query-Encoder", "ncbi/MedCPT-Article-Encoder"]),
            (2.0, ["FunAudioLLM/SenseVoiceSmall"], ["ncbi/MedCPT-Query-Encoder", "ncbi/MedCPT-Article-Encoder"]),
        ):
            with patch.dict(os.environ, {"MEDCARE_HARDWARE_PROFILE_JSON": json.dumps({
                "memory_architecture": "cpu", "host_ram_gib": ram_g,
            })}):
                p_low = _by_slot(self._cli_json(["pack", "recommend", "--hardware", "auto"])["pipeline_slot_plan"])
                self.assertEqual(p_low["S2"]["selected_option"]["model_ids"] if p_low["S2"]["selected_option"] else None, exp_s2)
                self.assertEqual(p_low["S11"]["selected_option"]["model_ids"] if p_low["S11"]["selected_option"] else None, exp_s11)

        p_cpu = _by_slot(self._cli_json(["pack", "recommend", "--hardware", "cpu"])["pipeline_slot_plan"])
        self.assertEqual(p_cpu["S2"]["selected_option"]["model_ids"], ["mobiuslabsgmbh/faster-whisper-large-v3-turbo"])
        self.assertEqual(p_cpu["S2"]["selected_option"]["vram_req_gib"], 0.0)
        self.assertEqual(p_cpu["S11"]["selected_option"]["model_ids"], ["BAAI/bge-m3"])
        self.assertEqual(p_cpu["S11"]["selected_option"]["vram_req_gib"], 0.0)
        for fb_sid in ("S1", "S3", "S4", "S5", "S6", "S7", "S8", "S9", "S10", "S12"):
            self.assertEqual(p_cpu[fb_sid]["selected_mode"], "cpu_fallback")
            self.assertIsNone(p_cpu[fb_sid]["selected_option"])

        # Discrete GPU with 64G VRAM but only 8G host RAM MUST reject s12-medgemma-27b (ram_req_gib=58.5) on --hardware auto
        with patch.dict(os.environ, {"MEDCARE_HARDWARE_PROFILE_JSON": json.dumps({
            "memory_architecture": "discrete_vram", "vram_gib": 64.0, "host_ram_gib": 8.0,
        })}):
            rec_low_ram_gpu = self._cli_json(["pack", "recommend", "--hardware", "auto", "--accept-gated-terms"])
            p_low_ram_gpu = _by_slot(rec_low_ram_gpu["pipeline_slot_plan"])
            s12_27b = next(o for o in p_low_ram_gpu["S12"]["available_options"] if o["option_id"] == "s12-medgemma-27b")
            self.assertFalse(s12_27b["hardware_fit"])
            self.assertIn("host RAM", s12_27b["hardware_gap_reason"])
            self.assertEqual(p_low_ram_gpu["S12"]["selected_mode"], "cpu_fallback")

        # 2. gpu-16g personal/family default selects best clinical models across S1-S12 without extra flags;
        #    explicit --commercial-only / MEDCARE_COMMERCIAL_ONLY=1 / MEDCARE_ALLOW_NONCOMMERCIAL=0 cleanly fall back
        rec_16_def = self._cli_json(["pack", "recommend", "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
        self.assertEqual(rec_16_def["policy_mode"], "personal_noncommercial_default")
        self.assertFalse(rec_16_def["commercial_only"])
        hb_rec = next(p for p in rec_16_def["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
        self.assertTrue(hb_rec["activation_ready"])
        self.assertTrue(hb_rec["contains_noncommercial"])
        self.assertIn("CC-BY-NC-SA-4.0", json.dumps(hb_rec["scaled_models"]))
        self.assertIsNotNone(hb_rec["license_warning"])
        self.assertIsNotNone(hb_rec["license_notice"])

        p_16_full = _by_slot(rec_16_def["pipeline_slot_plan"])
        self.assertEqual(p_16_full["S1"]["selected_option"]["model_ids"], ["Qwen/Qwen2.5-VL-3B-Instruct"])
        self.assertEqual(p_16_full["S2"]["selected_option"]["model_ids"], ["mobiuslabsgmbh/faster-whisper-large-v3-turbo"])
        self.assertEqual(p_16_full["S3"]["selected_option"]["execution_preset"], "fast")
        self.assertEqual(p_16_full["S4"]["selected_option"]["model_ids"], ["MIC-DKFZ/nnUNet_panorama"])
        self.assertEqual(p_16_full["S5"]["selected_option"]["model_ids"], ["MIC-DKFZ/PANTHER_Task1_T1CE_MRI"])
        self.assertEqual([o["model_ids"][0] for o in p_16_full["S6"]["selected_options"]], ["neuropoly/totalspineseg", "spinetools/SpineNet"])
        self.assertEqual(p_16_full["S7"]["selected_option"]["model_ids"], ["gaudot/SlicerDentalSegmentator"])
        self.assertEqual(p_16_full["S8"]["selected_option"]["model_ids"], ["wanglab/MedSAM2"])
        self.assertEqual([o["model_ids"][0] for o in p_16_full["S9"]["selected_options"]], ["stanfordmimi/Merlin", "mlmed/torchxrayvision"])
        self.assertEqual(p_16_full["S10"]["selected_option"]["model_ids"], ["google/medsiglip-448"])
        self.assertEqual(p_16_full["S11"]["selected_option"]["model_ids"], ["BAAI/bge-m3"])
        self.assertEqual(p_16_full["S12"]["selected_option"]["model_ids"], ["google/medgemma-1.5-4b-it"])

        for co_mode in ("cli", "env_co", "env_nc0"):
            ctx_env = (
                {"MEDCARE_COMMERCIAL_ONLY": "1"} if co_mode == "env_co"
                else ({"MEDCARE_ALLOW_NONCOMMERCIAL": "0"} if co_mode == "env_nc0" else {})
            )
            cli_extra = ["--commercial-only"] if co_mode == "cli" else []
            co_ws = self.base / f"e2e_co_{co_mode}"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(co_ws), orca_bot_dir="", server_name="medcare"))
            with patch.dict(os.environ, ctx_env):
                rec_co = self._cli_json(["pack", "recommend", str(co_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary", *cli_extra])
                self.assertTrue(rec_co["commercial_only"], co_mode)
                hb_co = next(p for p in rec_co["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
                self.assertTrue(hb_co["activation_ready"], co_mode)
                self.assertIsNotNone(hb_co["enable_command"], co_mode)
                p_16_com = _by_slot(rec_co["pipeline_slot_plan"])
                self.assertEqual(p_16_com["S1"]["selected_mode"], "cpu_fallback")
                self.assertEqual(p_16_com["S4"]["selected_option"]["model_ids"], ["MONAI/pancreas_ct_dints_segmentation"])
                self.assertEqual([o["model_ids"][0] for o in p_16_com["S6"]["selected_options"]], ["neuropoly/totalspineseg"])
                self.assertEqual(p_16_com["S8"]["selected_option"]["model_ids"], ["bowang-lab/MedSAM"])
                self._cli_json(["pack", "enable", str(co_ws), "hepatobiliary-gpu", *cli_extra])
                inst_monai = self._cli_json([
                    "pack", "install", str(co_ws), "hepatobiliary-gpu", "--model", "MONAI/pancreas_ct_dints_segmentation", "--dry-run", *cli_extra,
                ])
                self.assertTrue(inst_monai["license_checks"]["gates_satisfied"])
                run_monai = self._cli_json([
                    "pack", "run", str(co_ws), "hepatobiliary-gpu", "--model", "MONAI/pancreas_ct_dints_segmentation", "--dry-run", *cli_extra,
                ])
                self.assertEqual(run_monai["status"], "DRY_RUN")
                self.assertTrue(run_monai["license_gate"]["commercial_only"])
                with self.assertRaises(PermissionError):
                    self._cli_json(["pack", "run", str(co_ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run", *cli_extra])

            # Persisted pack-level --commercial-only MUST be honored by subsequent flagless `pack recommend` (GPU -> MONAI DiNTS, CPU -> cpu_fallback)
            rec_persisted_gpu = self._cli_json(["pack", "recommend", str(co_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
            hb_persisted = next(p for p in rec_persisted_gpu["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
            pan_scaled = next(m for m in hb_persisted["scaled_models"] if m["model_id"] == "MIC-DKFZ/nnUNet_panorama")
            self.assertFalse(pan_scaled["license_eligible"], co_mode)
            self.assertEqual(_by_slot(rec_persisted_gpu["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MONAI/pancreas_ct_dints_segmentation"])
            self.assertEqual(_by_slot(rec_persisted_gpu["pipeline_slot_plan"])["S1"]["selected_mode"], "cpu_fallback")
            rec_persisted_cpu = self._cli_json(["pack", "recommend", str(co_ws), "--hardware", "cpu", "--specialty", "hepatobiliary"])
            self.assertEqual(_by_slot(rec_persisted_cpu["pipeline_slot_plan"])["S4"]["selected_mode"], "cpu_fallback")
            # Explicit --allow-noncommercial overrides pack-level persisted commercial_only in recommend preview
            rec_override = self._cli_json(["pack", "recommend", str(co_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary", "--allow-noncommercial"])
            self.assertEqual(_by_slot(rec_override["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MIC-DKFZ/nnUNet_panorama"])

        # Persisted top-level commercial_only=true and allow_noncommercial=false in state/packs.json MUST also be honored by flagless `pack recommend`
        top_ws = self.base / "persisted_top_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(top_ws), orca_bot_dir="", server_name="medcare"))
        self._cli_json(["pack", "enable", str(top_ws), "hepatobiliary-gpu"])
        top_pf = top_ws / "state/packs.json"
        base_top_doc = json.loads(top_pf.read_text(encoding="utf-8"))
        for top_patch in ({"commercial_only": True}, {"allow_noncommercial": False}):
            doc_t = json.loads(json.dumps(base_top_doc))
            doc_t.update(top_patch)
            top_pf.write_text(json.dumps(doc_t), encoding="utf-8")
            rec_top_gpu = self._cli_json(["pack", "recommend", str(top_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
            self.assertFalse(rec_top_gpu["allow_noncommercial"])
            hb_top = next(p for p in rec_top_gpu["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
            self.assertFalse(next(m for m in hb_top["scaled_models"] if m["model_id"] == "MIC-DKFZ/nnUNet_panorama")["license_eligible"])
            self.assertEqual(_by_slot(rec_top_gpu["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MONAI/pancreas_ct_dints_segmentation"])
            rec_top_cpu = self._cli_json(["pack", "recommend", str(top_ws), "--hardware", "cpu", "--specialty", "hepatobiliary"])
            self.assertEqual(_by_slot(rec_top_cpu["pipeline_slot_plan"])["S4"]["selected_mode"], "cpu_fallback")

        # Persisted pack-level allow_noncommercial=false (with commercial_only=false): executing the recommended
        # Enable command MUST preserve allow_noncommercial=false so PANORAMA stays ineligible across recommend/install/run!
        pk_nc_ws = self.base / "persisted_pk_nc_false_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pk_nc_ws), orca_bot_dir="", server_name="medcare"))
        packs.enable_pack(pk_nc_ws, "hepatobiliary-gpu", allow_noncommercial=False, commercial_only=False)
        rec_before = self._cli_json(["pack", "recommend", str(pk_nc_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
        hb_before = next(p for p in rec_before["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
        self.assertEqual(_by_slot(rec_before["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MONAI/pancreas_ct_dints_segmentation"])
        self.assertFalse(next(m for m in hb_before["scaled_models"] if m["model_id"] == "MIC-DKFZ/nnUNet_panorama")["license_eligible"])
        en_tokens = shlex.split(hb_before["enable_command"])
        self.assertEqual(en_tokens[:2], ["./bin/medcare", "pack"])
        en_after_res = self._cli_json(en_tokens[1:])
        self.assertFalse(en_after_res["pack_config"]["noncommercial_permitted"])
        self.assertIs(en_after_res["pack_config"]["allow_noncommercial"], False)
        rec_after = self._cli_json(["pack", "recommend", str(pk_nc_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
        hb_after = next(p for p in rec_after["recommended_packs"] if p["id"] == "hepatobiliary-gpu")
        self.assertEqual(_by_slot(rec_after["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MONAI/pancreas_ct_dints_segmentation"])
        self.assertFalse(next(m for m in hb_after["scaled_models"] if m["model_id"] == "MIC-DKFZ/nnUNet_panorama")["license_eligible"])
        inst_pan_after = self._cli_json(["pack", "install", str(pk_nc_ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run"])
        self.assertFalse(inst_pan_after["license_checks"]["gates_satisfied"])
        with self.assertRaises(PermissionError):
            self._cli_json(["pack", "run", str(pk_nc_ws), "hepatobiliary-gpu", "--model", "MIC-DKFZ/nnUNet_panorama", "--dry-run"])
        # Explicit --allow-noncommercial on `pack enable` cleanly lifts the pack-level restriction when requested
        self._cli_json(["pack", "enable", str(pk_nc_ws), "hepatobiliary-gpu", "--allow-noncommercial"])
        rec_lifted = self._cli_json(["pack", "recommend", str(pk_nc_ws), "--hardware", "gpu-16g", "--specialty", "hepatobiliary"])
        self.assertEqual(_by_slot(rec_lifted["pipeline_slot_plan"])["S4"]["selected_option"]["model_ids"], ["MIC-DKFZ/nnUNet_panorama"])

        p_16_perm = _by_slot(packs.build_pipeline_slot_plan(hardware="gpu-16g", commercial_only=True, accept_gated_terms=False, allow_lgpl_subprocess=False))
        self.assertEqual([o["model_ids"][0] for o in p_16_perm["S6"]["selected_options"]], ["wasserth/TotalSegmentator:vertebrae_body"])
        self.assertEqual(p_16_perm["S10"]["selected_option"]["model_ids"], ["microsoft/BiomedCLIP-PubMedBERT_256-vit_base_patch16_224"])
        self.assertEqual(p_16_perm["S12"]["selected_mode"], "cpu_fallback")

        # Backward-compatible --allow-noncommercial / --accept-gated-terms flags still succeed cleanly
        p_16_compat = _by_slot(self._cli_json([
            "pack", "recommend", "--hardware", "gpu-16g", "--allow-noncommercial", "--accept-gated-terms",
        ])["pipeline_slot_plan"])
        self.assertEqual(p_16_compat["S4"]["selected_option"]["model_ids"], ["MIC-DKFZ/nnUNet_panorama"])

        # 3. Tier scaling across gpu-24g -> gpu-32g -> gpu-64g / uma-128g out-of-the-box without extra flags
        p_24 = _by_slot(self._cli_json(["pack", "recommend", "--hardware", "gpu-24g"])["pipeline_slot_plan"])
        self.assertEqual(p_24["S3"]["selected_option"]["execution_preset"], "full")
        self.assertEqual(p_24["S7"]["selected_option"]["model_ids"], ["MIC-DKFZ/nnUNet_toothfairy2"])
        self.assertEqual(p_24["S12"]["selected_option"]["model_ids"], ["google/medgemma-1.5-4b-it"])

        p_32 = _by_slot(self._cli_json(["pack", "recommend", "--hardware", "gpu-32g"])["pipeline_slot_plan"])
        self.assertEqual(p_32["S7"]["selected_option"]["model_ids"], ["wasserth/TotalSegmentator:teeth+craniofacial_structures"])
        self.assertEqual(p_32["S12"]["selected_option"]["model_ids"], ["google/medgemma-1.5-4b-it"])

        for hi_tier in ("gpu-64g", "uma-128g"):
            p_hi = _by_slot(self._cli_json(["pack", "recommend", "--hardware", hi_tier])["pipeline_slot_plan"])
            self.assertEqual(p_hi["S7"]["selected_option"]["model_ids"], ["wasserth/TotalSegmentator:teeth+craniofacial_structures"])
            self.assertEqual(p_hi["S12"]["selected_option"]["model_ids"], ["google/medgemma-27b-it"])


if __name__ == "__main__":
    unittest.main()
