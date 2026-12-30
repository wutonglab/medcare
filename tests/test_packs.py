import contextlib, io, json, os, shlex, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from medcare_engine import cli, demo, packs, profiles, viewer
from medcare_engine.viewer import ENGINE_ROOT

GPU_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/gpu").resolve())
if GPU_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, GPU_PLUGIN_DIR)
from medcare_gpu_plugin import client as gpu_client, worker as gpu_worker  # noqa: E402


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

    def test_catalog_medsam2_gate_and_pinned_revisions(self):
        all_res = self._cli_json(["pack", "list", "--tier", "all"])
        self.assertEqual([p["id"] for p in all_res["packs"]], list(packs.REQUIRED_PACK_IDS))
        self.assertEqual(len(self._cli_json(["pack", "list", "--tier", "cpu"])["packs"]), 3)
        self.assertEqual(len(self._cli_json(["pack", "list", "--tier", "gpu"])["packs"]), 4)

        gm = self._cli_json(["pack", "inspect", "general-multimodal-gpu"])
        self.assertTrue(gm["contains_noncommercial"])
        self.assertIn("wanglab/MedSAM2", gm["noncommercial_models"])

        hb = self._cli_json(["pack", "inspect", "hepatobiliary-gpu"])
        merlin_m = next(m for m in hb["models"] if m["model_id"] == "stanfordmimi/Merlin")
        self.assertEqual(merlin_m["pinned_revision"], "66dd07585de79e4d8d70d67806da88f3ccaa5a0c")
        for pk in all_res["packs"]:
            for m in pk["models"]:
                self.assertNotEqual(m["pinned_revision"], "v0.1.0")

        bad_cat = packs.load_catalog()
        bad_cat["packs"] = bad_cat["packs"][1:]
        with self.assertRaises(ValueError):
            packs.validate_catalog_data(bad_cat)

    def test_word_boundaries_shell_quoting_and_no_prefilled_consent(self):
        # 1. Word-boundary guard: "Discharge", "recorded", "cervical lymph node", "cardiac implant" must NOT trigger spine/dental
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

        # 2. Spine MRI case: without --allow-noncommercial, enable_command MUST be None (never pre-filled)
        c_sp = self.base / "case spine"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_sp), orca_bot_dir="", server_name="medcare"))
        (c_sp / "state/imaging_index.json").write_text(
            json.dumps({"series": [{"modality": "MR", "description": "Lumbar Spine Sagittal T2 Pfirrmann L4-L5"}]}),
            encoding="utf-8",
        )
        rec_16 = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g"])
        sp_e = next(p for p in rec_16["recommended_packs"] if p["id"] == "spine-mri-gpu")
        gm_e = next(p for p in rec_16["recommended_packs"] if p["id"] == "general-multimodal-gpu")
        self.assertFalse(sp_e["activation_ready"])
        self.assertIsNone(sp_e["enable_command"])
        self.assertIsNone(sp_e["enable_argv"])
        self.assertIsNone(gm_e["enable_command"])
        txt_no_nc = self._cli_text(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g"])
        self.assertNotIn("pack enable '", txt_no_nc.split("spine-mri-gpu")[1].split("general-multimodal-gpu")[0])

        rec_16_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g", "--allow-noncommercial"])
        sp_ok = next(p for p in rec_16_nc["recommended_packs"] if p["id"] == "spine-mri-gpu")
        self.assertTrue(sp_ok["activation_ready"])
        self.assertIn("--allow-noncommercial", shlex.split(sp_ok["enable_command"]))
        self.assertEqual(shlex.split(sp_ok["enable_command"])[3], str(c_sp.resolve()))

    def test_hardware_capacity_vs_architecture_separation(self):
        c_hb = self.base / "case_hpb"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_hb), orca_bot_dir="", server_name="medcare"))
        (c_hb / "records/timeline.md").write_text("# Notes\n- Pancreatic head PDAC CT and lumbar spine MRI.\n", encoding="utf-8")
        (c_hb / "state/imaging_index.json").write_text('{"modalities":["CT","MR"]}', encoding="utf-8")

        # 15 GiB discrete GPU must NOT be labeled gpu-16g and must NOT fit 16 GiB hepatobiliary-gpu
        with patch("medcare_engine.packs._read_host_ram_gib", return_value=32.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("subprocess.check_output", return_value=b"Tesla T4, 15360\n"):
            hw_15 = packs.detect_hardware_tier()
            self.assertEqual(hw_15["memory_architecture"], "discrete_vram")
            self.assertEqual(hw_15["vram_gib"], 15.0)
            self.assertEqual(hw_15["detected_tier"], "gpu-sub16g")
            rec_15 = packs.recommend_packs(c_hb, hardware="auto")
            self.assertIn("spine-mri-gpu", [p["id"] for p in rec_15["recommended_packs"]])
            self.assertIn("hepatobiliary-gpu", [p["id"] for p in rec_15["optional_gpu_upgrades"]])

        # 96 GiB discrete GPU must stay discrete_vram (NOT uma-128g), while fitting 58.5 GiB medgemma-27b-it by actual VRAM
        with patch("medcare_engine.packs._read_host_ram_gib", return_value=64.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("subprocess.check_output", return_value=b"NVIDIA RTX PRO 6000, 98304\n"):
            hw_96 = packs.detect_hardware_tier()
            self.assertEqual(hw_96["memory_architecture"], "discrete_vram")
            self.assertNotEqual(hw_96["detected_tier"], "uma-128g")
            rec_96 = packs.recommend_packs(c_hb, hardware="auto")
            gm_96 = {m["model_id"]: m["hardware_fit"] for m in next(p for p in rec_96["recommended_packs"] if p["id"] == "general-multimodal-gpu")["scaled_models"]}
            self.assertTrue(gm_96["google/medgemma-27b-it"])

        # aarch64 + /dev/nvidiactl + 128 GiB host RAM without verified sysfs UMA must fall back conservatively to cpu, not uma-128g
        with patch("medcare_engine.packs._read_host_ram_gib", return_value=128.0), \
             patch("pathlib.Path.exists", autospec=True, side_effect=lambda p: True if str(p) == "/dev/nvidiactl" else os.path.exists(p)), \
             patch("platform.machine", return_value="aarch64"), \
             patch("shutil.which", return_value=None), \
             patch("medcare_engine.packs._verified_uma_from_sysfs", return_value=None):
            hw_arm = packs.detect_hardware_tier()
            self.assertEqual(hw_arm["memory_architecture"], "cpu")
            self.assertEqual(hw_arm["uma_gib"], 0.0)

    def test_per_segment_case_symlinks_state_read_and_noncommercial_runtime_gates(self):
        ws = self.base / "ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        outside = self.base / "outside_secret.md"
        outside.write_text("Lumbar spine MRI L4-L5", encoding="utf-8")

        # Per-segment symlink rejection on target files and intermediate subdirectories
        orig_idx = (ws / "imaging/index.csv").read_bytes()
        (ws / "imaging/index.csv").unlink()
        (ws / "imaging/index.csv").symlink_to(outside)
        with self.assertRaises(ValueError):
            packs.inspect_case(ws)
        (ws / "imaging/index.csv").unlink()
        (ws / "imaging/index.csv").write_bytes(orig_idx)

        sh_labs = self.base / "ext_labs"
        sh_labs.mkdir()
        orig_res = (ws / "records/labs/results.csv").read_bytes()
        (ws / "records/labs/results.csv").unlink()
        (ws / "records/labs").rmdir()
        (ws / "records/labs").symlink_to(sh_labs)
        with self.assertRaises(ValueError):
            packs.inspect_case(ws)
        (ws / "records/labs").unlink()
        (ws / "records/labs").mkdir()
        (ws / "records/labs/results.csv").write_bytes(orig_res)

        # Hard-block all 3 non-commercial-bearing packs unless --allow-noncommercial is passed
        for nc_pack in ("hepatobiliary-gpu", "spine-mri-gpu", "general-multimodal-gpu"):
            with self.assertRaises(ValueError):
                self._cli_json(["pack", "enable", str(ws), nc_pack])

        # Reading tampered state/packs.json without allow_noncommercial=true MUST fail closed
        (ws / "state").mkdir(exist_ok=True)
        (ws / "state/packs.json").write_text(json.dumps({
            "schema": packs.STATE_SCHEMA,
            "profile": None,
            "enabled_packs": ["core-cpu", "hepatobiliary-gpu"],
            "pack_configs": {"hepatobiliary-gpu": {"allow_noncommercial": False}},
        }), encoding="utf-8")
        with self.assertRaises(ValueError):
            packs.read_packs_state(ws)
        self._cli_json(["pack", "disable", str(ws), "hepatobiliary-gpu"])

        # Runtime gate: client blocks cached/local/remote PANORAMA without workspace pack opt-in; worker blocks without MEDCARE_ALLOW_NONCOMMERCIAL=1
        d_case = self.base / "demo_case"
        demo.fixture(d_case)
        cat = viewer.catalog()
        tok, sid = cat["token"], cat["series"][0]["series"]
        fake_cache = viewer.home() / "totalseg" / tok / f"{sid}_panorama_resenc"
        fake_cache.mkdir(parents=True, exist_ok=True)
        (fake_cache / ".complete").write_text("ok\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            gpu_client.run_specialist_model(tok, sid, model_type="nnunet_panorama")

        with self.assertRaises(PermissionError):
            gpu_worker.handle_one({"action": "nnunet_panorama", "allow_noncommercial": True}, b"")
        with patch.dict(os.environ, {"MEDCARE_ALLOW_NONCOMMERCIAL": "1"}):
            with self.assertRaises(PermissionError):
                gpu_worker.handle_one({"action": "nnunet_panorama"}, b"")

    def test_manifest_verified_model_root_totalseg_options_and_qwen_fallback(self):
        # Verify zero weights_only=False or runtime monai.bundle.download in worker.py
        w_src = (ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin/worker.py").read_text(encoding="utf-8")
        self.assertNotIn("weights_only=False", w_src)
        self.assertNotIn("monai.bundle", w_src)

        ws = self.base / "ws_mroot"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        profiles.init_profile(ws, "case-alpha", name="SyntheticAlpha", sex="M", birth_year=1960, root=".", set_default=True)
        profiles.init_profile(ws, "case-beta", name="SyntheticBeta", sex="F", birth_year=1964)

        # Empty shared root without medcare_models_manifest.json MUST be rejected
        empty_ro = self.base / "empty_models"
        empty_ro.mkdir()
        with self.assertRaises(ValueError):
            self._cli_json(["pack", "enable", str(ws), "dental-cbct-gpu", "--model-root", str(empty_ro)])

        # Build verified read-only shared model root with TotalSegmentator teeth Dataset113 + Dataset115 AND incomplete qwen25vl
        mroot = self.base / "shared_ro"
        for dname in ("Dataset113_ToothFairy3", "Dataset115_mandible"):
            dd = mroot / "totalsegmentator/nnunet/results" / dname
            dd.mkdir(parents=True)
            (dd / "dataset.json").write_text('{"labels":{}}', encoding="utf-8")
            (dd / "plans.json").write_text('{"plans_name":"nnUNetPlans"}', encoding="utf-8")
        (mroot / "qwen25vl").mkdir(parents=True)
        (mroot / "qwen25vl/config.json").write_text('{"model_type":"qwen2_5_vl"}', encoding="utf-8")  # incomplete: no weights!
        packs.write_models_manifest(mroot, pack_ids=["dental-cbct-gpu", "spine-mri-gpu"])
        os.chmod(mroot, 0o555)
        self.addCleanup(lambda: os.chmod(mroot, 0o700))

        # Ancestor symlink at any depth MUST be rejected in both packs.py and worker.py
        anc_link = self.base / "anc_link"
        anc_link.symlink_to(self.base)
        for sym_cand in (anc_link / "shared_ro",):
            with self.assertRaises(ValueError):
                packs.validate_model_root(sym_cand, pack_id="dental-cbct-gpu")
            with patch.dict(os.environ, {"MEDCARE_MODEL_ROOT": str(sym_cand)}):
                with self.assertRaises(ValueError):
                    gpu_worker.probe_gpu()

        # Multi-profile enable on case-beta with verified read-only --model-root
        en_beta = self._cli_json(["pack", "enable", str(ws), "dental-cbct-gpu", "--profile", "case-beta", "--model-root", str(mroot)])
        self.assertEqual(en_beta["pack_config"]["model_root"], str(mroot.resolve()))
        self.assertFalse((ws / "state/profiles/case-alpha/packs.json").exists())

        # TotalSegmentator v2.18.0 options contract: teeth/craniofacial_structures/vertebrae_body reject fast=True & roi_subset
        for strict_task in ("teeth", "craniofacial_structures", "vertebrae_body"):
            with self.assertRaises(ValueError):
                gpu_worker.run_totalseg_local(b"NII", task=strict_task, fast=True, device="gpu")
            with self.assertRaises(ValueError):
                gpu_worker.run_totalseg_local(b"NII", task=strict_task, roi_subset=["mandible"], device="gpu")
        self.assertEqual(gpu_worker.validate_totalseg_options("total", fast=True, roi_subset=["liver"]), ["liver"])

        # Writable TOTALSEG_HOME_DIR separated from read-only TOTALSEG_WEIGHTS_PATH even when dgx-spark-setup.sh sets TOTALSEG_HOME_DIR;
        # incomplete shared qwen25vl falls back cleanly to complete default HOME/qwen25vl for BOTH probe and resolver
        def_home = self.base / "gpu_default_home"
        (def_home / ".totalsegmentator").mkdir(parents=True)
        with patch.dict(os.environ, {
            "HOME": str(def_home),
            "TOTALSEG_HOME_DIR": str(def_home / ".totalsegmentator"),
            "MEDCARE_MODEL_ROOT": str(mroot),
        }):
            # Incomplete shared qwen25vl + missing default qwen25vl -> probe MUST report qwen25_vl_ready=False
            self.assertFalse(gpu_worker.probe_gpu()["qwen25_vl_ready"])
            self.assertIsNone(gpu_worker.resolve_qwen25vl_dir())

            # Populate complete default qwen25vl (with multi-shard index) -> BOTH probe and resolver succeed via fallback
            dq = def_home / "qwen25vl"
            dq.mkdir()
            for fn, body in [
                ("config.json", "{}"), ("preprocessor_config.json", "{}"),
                ("tokenizer_config.json", "{}"), ("tokenizer.json", "{}"),
                ("model-00001-of-00001.safetensors", "SAFEWEIGHTS"),
                ("model.safetensors.index.json", '{"weight_map":{"w":"model-00001-of-00001.safetensors"}}'),
            ]:
                (dq / fn).write_text(body, encoding="utf-8")
            self.assertTrue(gpu_worker.probe_gpu()["qwen25_vl_ready"])
            self.assertEqual(gpu_worker.resolve_qwen25vl_dir(), dq.resolve())

            fake_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
            with patch("subprocess.run", return_value=fake_proc) as mock_run:
                meta, _ = gpu_worker.run_totalseg_local(b"NII", task="teeth", fast=False, device="gpu")
                self.assertTrue(meta["ok"])
                called_env = mock_run.call_args.kwargs["env"]
                self.assertEqual(called_env["TOTALSEG_HOME_DIR"], str((def_home / ".totalsegmentator").resolve()))
                self.assertEqual(called_env["TOTALSEG_WEIGHTS_PATH"], str((mroot / "totalsegmentator/nnunet/results").resolve()))

        # Tampering an artifact inside shared root MUST fail closed on SHA-256 verification
        os.chmod(mroot, 0o700)
        os.chmod(mroot / "qwen25vl", 0o700)
        (mroot / "qwen25vl/config.json").write_text('{"tampered":true}', encoding="utf-8")
        with self.assertRaises(ValueError):
            packs.validate_model_root(mroot, pack_id="dental-cbct-gpu")


if __name__ == "__main__":
    unittest.main()
