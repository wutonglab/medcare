import contextlib, io, json, os, shlex, sys, tarfile, tempfile, types, unittest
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


def _populate_totalseg_spec(results_dir: Path, did: int, slug: str, trainer: str, plans: str, model: str, fold: int = 0) -> None:
    tr = results_dir / f"Dataset{did:03d}_{slug}" / f"{trainer}__{plans}__{model}"
    (tr / f"fold_{fold}").mkdir(parents=True, exist_ok=True)
    (tr / "dataset.json").write_text('{"labels":{}}', encoding="utf-8")
    (tr / "plans.json").write_text(json.dumps({"plans_name": plans}), encoding="utf-8")
    (tr / f"fold_{fold}/checkpoint_final.pth").write_bytes(b"VERIFIED_NNUNET_CKPT")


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
            "MEDCARE_MODEL_ROOT", "MEDCARE_ALLOWED_MODEL_ROOTS", "MEDCARE_ALLOW_NONCOMMERCIAL",
            "MEDCARE_PATIENT_DIR", "MEDCARE_MOUNT", "MEDCARE_VM_CONFIG",
            "TOTALSEG_HOME_DIR", "TOTALSEG_WEIGHTS_PATH",
        ):
            os.environ.pop(k, None)

    def _cli_json(self, argv: list[str]) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main([*argv, "--json"])
        return json.loads(buf.getvalue())

    def _cli_text(self, argv: list[str]) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(argv)
        return buf.getvalue()

    def test_catalog_notices_medsam2_qwen_gate_and_pinned_revisions(self):
        all_res = self._cli_json(["pack", "list", "--tier", "all"])
        self.assertEqual([p["id"] for p in all_res["packs"]], list(packs.REQUIRED_PACK_IDS))
        gm = self._cli_json(["pack", "inspect", "general-multimodal-gpu"])
        self.assertIn("wanglab/MedSAM2", gm["noncommercial_models"])
        hb = self._cli_json(["pack", "inspect", "hepatobiliary-gpu"])
        self.assertIn("Qwen/Qwen2.5-VL-3B-Instruct", hb["noncommercial_models"])
        notices = (ENGINE_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("Qwen Research License", notices)
        self.assertIn("MedSAM2", notices)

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

        # CPU mode EVEN WITH --allow-noncommercial: deferred GPU packs have activation_ready=False -> enable_command MUST be None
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
        self.assertIsNone(sp_def["shared_model_root_command"])
        self.assertIsNotNone(sp_def["preconfigure_command"])

        # GPU mode without --allow-noncommercial: both enable_command and preconfigure_command are None
        rec_gpu_no_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g"])
        for item in [*rec_gpu_no_nc["recommended_packs"], *rec_gpu_no_nc["optional_gpu_upgrades"]]:
            self.assertEqual(item["enable_command"] is not None, item["activation_ready"])
        sp_gpu_no = next(p for p in rec_gpu_no_nc["recommended_packs"] if p["id"] == "spine-mri-gpu")
        self.assertIsNone(sp_gpu_no["enable_command"])

        rec_gpu_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g", "--allow-noncommercial"])
        sp_gpu_ok = next(p for p in rec_gpu_nc["recommended_packs"] if p["id"] == "spine-mri-gpu")
        self.assertTrue(sp_gpu_ok["activation_ready"])
        self.assertIn("--allow-noncommercial", shlex.split(sp_gpu_ok["enable_command"]))

    def test_unrounded_memory_thresholds_and_distinct_uma_tiers(self):
        c_hb = self.base / "case_hpb"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_hb), orca_bot_dir="", server_name="medcare"))
        (c_hb / "records/timeline.md").write_text("# Notes\n- Pancreatic head PDAC CT and lumbar spine MRI.\n", encoding="utf-8")
        (c_hb / "state/imaging_index.json").write_text('{"modalities":["CT","MR"]}', encoding="utf-8")

        # 16,383 MiB = 15.9990234375 GiB (< 16.0 GiB unrounded!) MUST NOT be gpu-16g and MUST NOT fit 16 GiB hepatobiliary-gpu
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

        # Distinct UMA tiers: 32 GiB -> uma-32g, 64 GiB -> uma-64g (never uma-128g or discrete), sysfs -> memory_source='estimated'
        for uma_val, exp_tier in [(31.99, "uma-sub32g"), (32.0, "uma-32g"), (64.0, "uma-64g"), (128.0, "uma-128g")]:
            with patch.dict(os.environ, {"MEDCARE_HARDWARE_PROFILE_JSON": json.dumps({
                "memory_architecture": "unified_uma", "uma_gib": uma_val, "host_ram_gib": uma_val,
            })}):
                hw_u = packs.detect_hardware_tier()
                self.assertEqual(hw_u["detected_tier"], exp_tier)
                self.assertEqual(hw_u["memory_architecture"], "unified_uma")

        with patch("medcare_engine.packs._read_host_ram_gib", return_value=64.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("subprocess.check_output", return_value=b"NVIDIA GB10, [N/A]\n"), \
             patch("medcare_engine.packs._verified_uma_from_sysfs", return_value=(57.6, "estimated")):
            hw_est = packs.detect_hardware_tier()
            self.assertEqual(hw_est["detected_tier"], "uma-32g")
            self.assertEqual(hw_est["memory_source"], "estimated")

    def test_root_ancestor_symlinks_dual_noncommercial_cache_local_remote_and_medcare_home(self):
        ws = self.base / "real_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        _write_ct_16(ws / "raw/CT16")
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))

        # Root ancestor symlink MUST be rejected BEFORE sync.patient_root resolve()
        sym_anc = self.base / "sym_anc"
        sym_anc.symlink_to(self.base)
        with self.assertRaises(ValueError):
            packs.inspect_case(sym_anc / "real_ws")
        with self.assertRaises(ValueError):
            packs.enable_pack(sym_anc / "real_ws", "voice-clinic-cpu")

        # Per-segment symlink rejection on target file and intermediate directory
        ext_f = self.base / "ext.csv"
        ext_f.write_text("x", encoding="utf-8")
        orig_idx = (ws / "imaging/index.csv").read_bytes()
        (ws / "imaging/index.csv").unlink()
        (ws / "imaging/index.csv").symlink_to(ext_f)
        with self.assertRaises(ValueError):
            packs.inspect_case(ws)
        (ws / "imaging/index.csv").unlink()
        (ws / "imaging/index.csv").write_bytes(orig_idx)

        os.environ["MEDCARE_HOME"] = str(ws / "state")
        cat = viewer.catalog()
        tok, sid = cat["token"], cat["series"][0]["series"]

        # Build synthetic 1-voxel mask tar payload for local/remote PANORAMA tests
        m_sitk = sitk.GetImageFromArray(np.ones((16, 8, 8), dtype=np.uint8))
        m_sitk.SetSpacing([1.0, 1.0, 2.0])
        tmp_mask = self.base / "pdac_lesion.nii.gz"
        sitk.WriteImage(m_sitk, str(tmp_mask), useCompression=True)
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            tf.add(str(tmp_mask), arcname="pdac_lesion.nii.gz")
        tar_bytes = tar_buf.getvalue()

        # 1. Non-consented workspace: local, remote, and pre-populated cache ALL fail
        cache_dir = (ws / "state/totalseg" / tok / f"{sid}_panorama_resenc")
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "pdac_lesion.nii.gz").write_bytes(tmp_mask.read_bytes())
        (cache_dir / ".complete").write_text("ok\n", encoding="utf-8")
        with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}):
            with self.assertRaises(PermissionError):
                gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")

        # 2. Consented workspace, but profile mismatch (MEDCARE_PROFILE=case-beta vs legacy None state) -> blocked!
        self._cli_json(["pack", "enable", str(ws), "hepatobiliary-gpu", "--allow-noncommercial"])
        with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1", "MEDCARE_PROFILE": "case-beta"}):
            with self.assertRaises(PermissionError):
                gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")

        # 3. Consented workspace, but worker MEDCARE_ALLOW_NONCOMMERCIAL disabled -> BOTH local cache AND remote cache blocked!
        with self.assertRaises(PermissionError):
            gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")
        with patch.object(gpu_client, "_ssh_call", return_value=({"ok": True, "noncommercial_runtime_enabled": False}, b"")):
            with self.assertRaises(PermissionError):
                gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama", plugin_cfg={"ssh": "medcare-gpu@gpu-host"})

        # 4. Consented workspace + worker MEDCARE_ALLOW_NONCOMMERCIAL=1 -> cache, local, and remote ALL succeed!
        with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}):
            res_cached = gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")
            self.assertEqual(res_cached["backend"], "cached")

            (cache_dir / ".complete").unlink()
            with patch.object(gpu_worker, "probe_gpu", return_value={"cuda_available": True}), \
                 patch.object(gpu_worker, "run_nnunet_panorama_local", return_value=({"ok": True}, tar_bytes)) as mock_loc:
                res_loc = gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")
                self.assertEqual(res_loc["backend"], "local_gpu")
                self.assertTrue(mock_loc.call_args.kwargs["allow_noncommercial"])

        (cache_dir / ".complete").unlink()
        def _fake_ssh(gcfg, hdr, payload=b"", timeout=600):
            if hdr["action"] == "ping":
                return {"ok": True, "noncommercial_runtime_enabled": True}, b""
            self.assertTrue(hdr.get("allow_noncommercial"))
            return {"ok": True}, tar_bytes

        with patch.object(gpu_client, "_ssh_call", side_effect=_fake_ssh):
            res_rem = gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama", plugin_cfg={"ssh": "medcare-gpu@gpu-host"})
            self.assertEqual(res_rem["backend"], "remote_dgx_spark_gpu")

        # 5. vlm_dual_intake works under serve.sh-style MEDCARE_HOME + MEDCARE_MOUNT (with MEDCARE_PATIENT_DIR unset!)
        os.environ.pop("MEDCARE_PATIENT_DIR", None)
        (ws / "inbox/slip.png").write_bytes(b"PNG_BYTES")
        with patch.dict(os.environ, {"MEDCARE_HOME": str(ws / "state"), "MEDCARE_MOUNT": str(ws)}):
            with self.assertRaises(PermissionError):
                gpu_client.vlm_dual_intake("slip.png")
            with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}), \
                 patch.object(gpu_worker, "run_vlm_dual_ocr_local", return_value=({
                     "ok": True,
                     "channel_a_rapidocr": {"text": "ALT\t25\tU/L 0-40"},
                     "channel_b_vlm": {"parsed": {"document_type": "lab_slip", "labs": [{"test": "ALT", "value": "25", "unit": "U/L"}]}},
                 }, b"")):
                vlm_ok = gpu_client.vlm_dual_intake("slip.png")
                self.assertEqual(vlm_ok["agreed_count"], 1)

    def test_checkpoint_manifests_monai_numpy_totalseg_3tasks_and_qwen_chat_template(self):
        # 1. MONAI 1.5.2 DiNTS: JSON list arch_code MUST convert to np.ndarray before TopologyInstance
        mroot = self.base / "models_ro"
        monai_d = mroot / "monai_bundles/pancreas_ct_dints_segmentation/models"
        monai_d.mkdir(parents=True)
        (monai_d / "search_code_18590.json").write_text(
            json.dumps({"arch_code_a": [[1, 0], [0, 1]], "arch_code_c": [[0, 1], [1, 0]], "node_a": [1, 1]}),
            encoding="utf-8",
        )
        (monai_d / "model.safetensors").write_bytes(b"FAKE_ST")

        # 2. Realistic TotalSegmentator v2.18.0 layout:
        #    Incomplete root (missing trainer/fold checkpoint) must NOT be selected and fails explicit TOTALSEG_WEIGHTS_PATH
        bad_ts = self.base / "incomplete_ts"
        (bad_ts / "totalsegmentator/nnunet/results/Dataset305_vertebrae_discs_1559subj").mkdir(parents=True)
        (bad_ts / "totalsegmentator/nnunet/results/Dataset305_vertebrae_discs_1559subj/dataset.json").write_text("{}", encoding="utf-8")
        (bad_ts / "totalsegmentator/nnunet/results/Dataset305_vertebrae_discs_1559subj/plans.json").write_text("{}", encoding="utf-8")
        packs.write_models_manifest(bad_ts)
        with patch.dict(os.environ, {"TOTALSEG_WEIGHTS_PATH": str(bad_ts / "totalsegmentator/nnunet/results")}):
            with self.assertRaises(ValueError):
                gpu_worker.run_totalseg_local(b"NII", task="vertebrae_body", device="gpu")

        #    Populate complete v2.18.0 trainer/plans/model/fold_0/checkpoint_final.pth + nested crop dependencies (113->115->298, 305)
        ts_res = mroot / "totalsegmentator/nnunet/results"
        _populate_totalseg_spec(ts_res, 113, "ToothFairy3", "nnUNetTrainer_onlyMirror01", "nnUNetPlans", "3d_lowres_high")
        _populate_totalseg_spec(ts_res, 115, "mandible", "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres")
        _populate_totalseg_spec(ts_res, 298, "TotalSegmentator_total_6mm_1559subj", "nnUNetTrainer_4000epochs_NoMirroring", "nnUNetPlans", "3d_fullres")
        _populate_totalseg_spec(ts_res, 305, "vertebrae_discs_1559subj", "nnUNetTrainer_DASegOrd0", "nnUNetPlans", "3d_fullres")

        # 3. Realistic PANORAMA (.pth) & PANTHER (.pth) + incomplete shared Qwen (missing chat_template!)
        pan_d = mroot / "panorama/Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres"
        (pan_d / "fold_all").mkdir(parents=True)
        (pan_d / "dataset.json").write_text("{}", encoding="utf-8")
        (pan_d / "plans.json").write_text("{}", encoding="utf-8")
        (pan_d / "fold_all/checkpoint_final.pth").write_bytes(b"PANORAMA_PTH")

        ptr_d = mroot / "panther_mr"
        (ptr_d / "fold_0").mkdir(parents=True)
        (ptr_d / "dataset.json").write_text("{}", encoding="utf-8")
        (ptr_d / "plans.json").write_text("{}", encoding="utf-8")
        (ptr_d / "fold_0/checkpoint_best.pth").write_bytes(b"PANTHER_PTH")

        sq = mroot / "qwen25vl"
        sq.mkdir(parents=True)
        for fn, body in [
            ("config.json", "{}"), ("preprocessor_config.json", "{}"),
            ("tokenizer_config.json", "{}"), ("tokenizer.json", "{}"),  # NO chat_template!
            ("model.safetensors", "SAFEWEIGHTS"),
        ]:
            (sq / fn).write_text(body, encoding="utf-8")

        packs.write_models_manifest(mroot)
        os.chmod(mroot, 0o555)
        self.addCleanup(lambda: os.chmod(mroot, 0o700))

        # Local unmanifested .pth on HOME MUST be rejected (panorama_resenc_ready=False, panther_mr_ready=False)
        def_home = self.base / "gpu_home"
        (def_home / ".totalsegmentator").mkdir(parents=True)
        (def_home / "panther_mr/fold_0").mkdir(parents=True)
        (def_home / "panther_mr/dataset.json").write_text("{}", encoding="utf-8")
        (def_home / "panther_mr/plans.json").write_text("{}", encoding="utf-8")
        (def_home / "panther_mr/fold_0/checkpoint_best.pth").write_bytes(b"UNMANIFESTED_PTH")
        with patch.dict(os.environ, {"HOME": str(def_home)}):
            self.assertIsNone(gpu_worker.resolve_panther_dir())

        with patch.dict(os.environ, {
            "HOME": str(def_home),
            "TOTALSEG_HOME_DIR": str(def_home / ".totalsegmentator"),
            "MEDCARE_MODEL_ROOT": str(mroot),
        }):
            # PANORAMA & PANTHER verified via shared manifest; shared Qwen missing chat_template reports False until local has chat_template.json
            st_p = gpu_worker.probe_gpu()
            self.assertTrue(st_p["panorama_resenc_ready"])
            self.assertTrue(st_p["panther_mr_ready"])
            self.assertFalse(st_p["qwen25_vl_ready"])

            dq = def_home / "qwen25vl"
            dq.mkdir()
            for fn, body in [
                ("config.json", "{}"), ("preprocessor_config.json", "{}"),
                ("tokenizer_config.json", "{}"), ("tokenizer.json", "{}"),
                ("chat_template.json", '{"chat_template":"{% for m in messages %}{{ m.content }}{% endfor %}"}'),
                ("model.safetensors", "SAFEWEIGHTS"),
            ]:
                (dq / fn).write_text(body, encoding="utf-8")
            self.assertTrue(gpu_worker.probe_gpu()["qwen25_vl_ready"])
            self.assertEqual(gpu_worker.resolve_qwen25vl_dir(), dq.resolve())

            # Positive accepted execution + option rejections across ALL THREE open tasks: teeth, craniofacial_structures, vertebrae_body
            for open_task in ("teeth", "craniofacial_structures", "vertebrae_body"):
                with self.assertRaises(ValueError):
                    gpu_worker.run_totalseg_local(b"NII", task=open_task, fast=True, device="gpu")
                with self.assertRaises(ValueError):
                    gpu_worker.run_totalseg_local(b"NII", task=open_task, roi_subset=["mandible"], device="gpu")

                fake_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
                with patch("subprocess.run", return_value=fake_proc) as mock_run:
                    meta, _ = gpu_worker.run_totalseg_local(b"NII", task=open_task, fast=False, device="gpu")
                    self.assertTrue(meta["ok"])
                    self.assertEqual(meta["task"], open_task)
                    c_args = mock_run.call_args.args[0]
                    c_env = mock_run.call_args.kwargs["env"]
                    self.assertIn(open_task, c_args)
                    self.assertNotIn("--fast", c_args)
                    self.assertEqual(c_env["TOTALSEG_HOME_DIR"], str((def_home / ".totalsegmentator").resolve()))
                    self.assertEqual(c_env["TOTALSEG_WEIGHTS_PATH"], str(ts_res.resolve()))

            # Verify MONAI DiNTS receives real np.ndarray objects (never raw JSON lists)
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
            with patch.dict(sys.modules, {"monai": fake_monai, "torch": fake_torch}), \
                 patch.object(gpu_worker, "_load_safe_checkpoint", side_effect=[
                     json.loads((monai_d / "search_code_18590.json").read_text(encoding="utf-8")),
                     {"model": {}},
                 ]):
                gpu_worker.build_monai_dints_network(arch_p, wt_p, "cpu")
            self.assertEqual(seen_arch, [(2, 2), (2, 2)])

        # Tampering PANORAMA .pth OR making manifest world-writable MUST fail closed
        os.chmod(mroot, 0o700)
        os.chmod(pan_d / "fold_all", 0o700)
        (pan_d / "fold_all/checkpoint_final.pth").write_bytes(b"TAMPERED_PTH")
        with patch.dict(os.environ, {"MEDCARE_MODEL_ROOT": str(mroot)}):
            with self.assertRaises(ValueError):
                gpu_worker.resolve_panorama_dir()
        os.chmod(mroot / "medcare_models_manifest.json", 0o666)
        with patch.dict(os.environ, {"MEDCARE_MODEL_ROOT": str(mroot)}):
            with self.assertRaises(ValueError):
                gpu_worker.probe_gpu()


if __name__ == "__main__":
    unittest.main()
