import contextlib, io, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from medcare_engine import cli, packs, profiles
from medcare_engine.viewer import ENGINE_ROOT

GPU_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/gpu").resolve())
if GPU_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, GPU_PLUGIN_DIR)
from medcare_gpu_plugin import worker as gpu_worker  # noqa: E402


class ModelPacksAndGpuExpansionTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MEDCARE_PROFILE", None)
        os.environ.pop("MEDCARE_HARDWARE_TIER", None)
        os.environ.pop("MEDCARE_MODEL_ROOT", None)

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

    def test_catalog_validation_list_and_inspect_modes(self):
        all_res = self._cli_json(["pack", "list", "--tier", "all"])
        self.assertEqual(all_res["count"], 7)
        ids = [p["id"] for p in all_res["packs"]]
        self.assertEqual(ids, list(packs.REQUIRED_PACK_IDS))

        cpu_res = self._cli_json(["pack", "list", "--tier", "cpu"])
        self.assertEqual([p["id"] for p in cpu_res["packs"]], ["core-cpu", "voice-clinic-cpu", "research-rag-cpu"])
        gpu_res = self._cli_json(["pack", "list", "--tier", "gpu"])
        self.assertEqual(
            [p["id"] for p in gpu_res["packs"]],
            ["hepatobiliary-gpu", "spine-mri-gpu", "dental-cbct-gpu", "general-multimodal-gpu"],
        )

        txt_ls = self._cli_text(["pack", "list", "--tier", "cpu"])
        self.assertIn("voice-clinic-cpu", txt_ls)
        self.assertIn("--model-root /mnt/models/medcare", txt_ls)

        sp = self._cli_json(["pack", "inspect", "spine-mri-gpu"])
        self.assertEqual(sp["license_classification"], "lgpl_subprocess")
        self.assertTrue(sp["contains_noncommercial"])
        self.assertIn("spinetools/SpineNet", sp["noncommercial_models"])
        txt_in = self._cli_text(["pack", "inspect", "dental-cbct-gpu"])
        self.assertIn("gaudot/SlicerDentalSegmentator", txt_in)

        bad_cat = packs.load_catalog()
        bad_cat["packs"] = bad_cat["packs"][1:]
        with self.assertRaises(ValueError):
            packs.validate_catalog_data(bad_cat)
        with self.assertRaises(ValueError):
            self._cli_json(["pack", "inspect", "nonexistent-pack"])

    def test_specialty_and_hardware_scaled_recommendations(self):
        # 1. CPU-only case with clinic audio (.m4a) + PubMed literature (.bib) + dental CBCT note
        c_cpu = self.base / "case_cpu"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_cpu), orca_bot_dir="", server_name="medcare"))
        (c_cpu / "inbox/outpatient_note.m4a").write_bytes(b"FAKEAUDIO")
        (c_cpu / "inbox/cohort_refs.bib").write_text("@article{ref2026, title={PubMed survival cohort}}\n", encoding="utf-8")
        (c_cpu / "imaging/reports.md").write_text("# 报告\n- 口腔颌面 CBCT 示下颌管与智齿根尖毗邻。\n", encoding="utf-8")

        rec_cpu = self._cli_json(["pack", "recommend", str(c_cpu), "--hardware", "cpu"])
        self.assertEqual(
            [p["id"] for p in rec_cpu["recommended_packs"]],
            ["core-cpu", "voice-clinic-cpu", "research-rag-cpu"],
        )
        self.assertIn("dental-cbct-gpu", [p["id"] for p in rec_cpu["optional_gpu_upgrades"]])
        human_rec = self._cli_text(["pack", "recommend", str(c_cpu), "--hardware", "cpu"])
        self.assertIn("voice-clinic-cpu", human_rec)
        self.assertIn("dental-cbct-gpu", human_rec)

        # 2. Spine MRI via state/imaging_index.json across gpu-16g vs uma-128g scaling
        c_sp = self.base / "case_spine"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(c_sp), orca_bot_dir="", server_name="medcare"))
        (c_sp / "state/imaging_index.json").write_text(
            json.dumps({"series": [{"modality": "MR", "description": "Lumbar Spine Sagittal T2 Pfirrmann L4-L5"}]}),
            encoding="utf-8",
        )
        rec_16g = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g"])
        rec_ids_16 = [p["id"] for p in rec_16g["recommended_packs"]]
        self.assertEqual(rec_ids_16[0], "core-cpu")
        self.assertIn("spine-mri-gpu", rec_ids_16)
        self.assertIn("general-multimodal-gpu", rec_ids_16)

        sp_entry = next(p for p in rec_16g["recommended_packs"] if p["id"] == "spine-mri-gpu")
        self.assertFalse(sp_entry["activation_ready"])
        self.assertIn("--allow-noncommercial", sp_entry["enable_command"])
        rec_16g_nc = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "gpu-16g", "--allow-noncommercial"])
        sp_entry_nc = next(p for p in rec_16g_nc["recommended_packs"] if p["id"] == "spine-mri-gpu")
        self.assertTrue(sp_entry_nc["activation_ready"])

        gm_16 = {m["model_id"]: m["hardware_fit"] for m in next(p for p in rec_16g["recommended_packs"] if p["id"] == "general-multimodal-gpu")["scaled_models"]}
        self.assertTrue(gm_16["google/medgemma-1.5-4b-it"])
        self.assertFalse(gm_16["google/medgemma-27b-it"])

        rec_uma = self._cli_json(["pack", "recommend", str(c_sp), "--hardware", "uma-128g"])
        gm_uma = {m["model_id"]: m["hardware_fit"] for m in next(p for p in rec_uma["recommended_packs"] if p["id"] == "general-multimodal-gpu")["scaled_models"]}
        self.assertTrue(gm_uma["google/medgemma-27b-it"])

    def test_noncommercial_gate_model_root_validation_and_multiprofile_isolation(self):
        ws = self.base / "multi_ws"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
        profiles.init_profile(ws, "case-alpha", name="SyntheticAlpha", sex="M", birth_year=1960, root=".", set_default=True)
        profiles.init_profile(ws, "case-beta", name="SyntheticBeta", sex="F", birth_year=1964)
        (ws / "profiles/case-beta/inbox/visit.ogg").write_bytes(b"OGG_SYNTH")

        # Hard-block non-commercial packs unless --allow-noncommercial is explicitly passed
        for nc_pack in ("hepatobiliary-gpu", "spine-mri-gpu"):
            with self.assertRaises(ValueError):
                self._cli_json(["pack", "enable", str(ws), nc_pack])
        self.assertFalse((ws / "state/profiles/case-alpha/packs.json").exists())

        # Validate --model-root: allow read-only shared dir, reject non-existent / file / '..' / symlink / engine repo
        ro_models = self.base / "shared_models_ro"
        ro_models.mkdir(mode=0o755)
        os.chmod(ro_models, 0o555)
        self.addCleanup(lambda: os.chmod(ro_models, 0o700))

        bad_file = self.base / "not_a_dir.txt"
        bad_file.write_text("x", encoding="utf-8")
        sym_models = self.base / "sym_models"
        sym_models.symlink_to(ro_models)
        for bad_root in (
            str(self.base / "missing_dir"),
            str(bad_file),
            f"{ro_models}/../shared_models_ro",
            str(sym_models),
            str(ENGINE_ROOT / "src"),
        ):
            with self.assertRaises(ValueError):
                self._cli_json(["pack", "enable", str(ws), "voice-clinic-cpu", "--model-root", bad_root])

        # Enable on case-beta ONLY; verify zero cross-profile leakage into case-alpha
        en_beta = self._cli_json([
            "pack", "enable", str(ws), "spine-mri-gpu",
            "--profile", "case-beta", "--allow-noncommercial", "--model-root", str(ro_models),
        ])
        self.assertEqual(en_beta["profile"], "case-beta")
        self.assertIn("spine-mri-gpu", en_beta["enabled_packs"])
        self.assertEqual(en_beta["pack_config"]["model_root"], str(ro_models.resolve()))
        self.assertTrue((ws / "profiles/case-beta/state/packs.json").is_file())
        self.assertFalse((ws / "state/profiles/case-alpha/packs.json").exists())

        ls_alpha = self._cli_json(["pack", "list", "--case-dir", str(ws), "--profile", "case-alpha"])
        self.assertFalse(next(p for p in ls_alpha["packs"] if p["id"] == "spine-mri-gpu")["enabled"])
        ls_beta = self._cli_json(["pack", "list", "--case-dir", str(ws), "--profile", "case-beta"])
        self.assertTrue(next(p for p in ls_beta["packs"] if p["id"] == "spine-mri-gpu")["enabled"])

        rec_beta = self._cli_json(["pack", "recommend", str(ws), "--profile", "case-beta", "--hardware", "cpu"])
        self.assertIn("voice-clinic-cpu", [p["id"] for p in rec_beta["recommended_packs"]])
        self.assertIn("--profile case-beta", rec_beta["recommended_packs"][1]["enable_command"])

        # Disable optional pack; forbid disabling built-in core-cpu
        dis_beta = self._cli_json(["pack", "disable", str(ws), "spine-mri-gpu", "--profile", "case-beta"])
        self.assertEqual(dis_beta["enabled_packs"], ["core-cpu"])
        with self.assertRaises(ValueError):
            self._cli_json(["pack", "disable", str(ws), "core-cpu", "--profile", "case-beta"])

    def test_gpu_worker_allowed_tasks_and_model_root_resolution(self):
        for open_task in ("teeth", "craniofacial_structures", "vertebrae_body"):
            self.assertIn(open_task, gpu_worker.ALLOWED_TASKS)
        with self.assertRaises(ValueError):
            gpu_worker.run_totalseg_local(b"fake", task="coronary_arteries_unapproved")

        mroot = self.base / "ro_gpu_weights"
        (mroot / "qwen25vl").mkdir(parents=True)
        (mroot / "qwen25vl/config.json").write_text("{}", encoding="utf-8")
        (mroot / ".totalsegmentator").mkdir(parents=True)

        with patch.dict(os.environ, {"MEDCARE_MODEL_ROOT": str(mroot)}, clear=False):
            os.environ.pop("TOTALSEG_HOME_DIR", None)
            info = gpu_worker.probe_gpu()
            self.assertEqual(info["model_root"], str(mroot.resolve()))
            self.assertTrue(info["qwen25_vl_ready"])

            fake_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
            with patch("subprocess.run", return_value=fake_proc) as mock_run:
                meta, _ = gpu_worker.run_totalseg_local(b"NII", task="teeth", fast=True, device="gpu")
                self.assertTrue(meta["ok"])
                self.assertEqual(meta["task"], "teeth")
                called_env = mock_run.call_args.kwargs.get("env")
                self.assertIsNotNone(called_env)
                self.assertEqual(called_env["TOTALSEG_HOME_DIR"], str((mroot / ".totalsegmentator").resolve()))

        # Unsafe traversal in MEDCARE_MODEL_ROOT falls back cleanly to default HOME root
        fallback_home = self.base / "default_gpu_home"
        fallback_home.mkdir()
        with patch.dict(os.environ, {"HOME": str(fallback_home), "MEDCARE_MODEL_ROOT": f"{mroot}/../evil"}):
            self.assertEqual(gpu_worker._weights_root(), fallback_home)


if __name__ == "__main__":
    unittest.main()
