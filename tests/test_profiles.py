import contextlib, io, json, math, os, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import cli, family, gateway, profiles, reconcile, server, sync, ward
from medcare_engine.viewer import ENGINE_ROOT


def _git_init_and_commit(repo: Path, msg: str = "init") -> str:
    if not (repo / ".git").exists():
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", msg],
        cwd=repo, check=True, stdout=subprocess.DEVNULL,
    )
    return sync.head(repo)


class MultiProfileAndTriageTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)

    def _run_cli(self, argv: list[str]) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(argv)
        return json.loads(buf.getvalue())

    def test_legacy_exact_keys_and_backward_compat_without_profiles_json(self):
        pdir = self.base / "legacy_case"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))
        self.assertFalse((pdir / "profiles.json").exists())
        self.assertEqual(profiles.load_manifest(pdir), {"schema": "medcare-profiles.v1", "default_profile": None, "profiles": {}})
        self.assertEqual(profiles.resolve_profile_dir(pdir), pdir.resolve())

        snap_out = self.base / "legacy_records.json"
        res = sync.publish_snapshot(pdir, snap_out)
        # Blocker 8: exact legacy key sets without "profile: null"
        self.assertEqual(set(res.keys()), {"commit", "files", "snapshot"})
        payload = json.loads(snap_out.read_text(encoding="utf-8"))
        self.assertEqual(set(payload.keys()), {"commit", "files"})
        self.assertIn("records/labs/results.csv", payload["files"])
        with self.assertRaises(ValueError):
            profiles.resolve_profile_dir(pdir, "unregistered")

    def test_coexistence_default_beta_report_isolation_intake_and_imaging_separation(self):
        repo = self.base / "family_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        alpha_labs = (
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-03-01,08:00,血液,生化,总胆红素,μmol/L,18.0,3.4-20.5,已核,alpha_slip,1\n"
        )
        (repo / "records/labs/results.csv").write_text(alpha_labs, encoding="utf-8")
        (repo / "records/timeline.md").write_text("# CaseAlpha Root\n- Alpha-only marker\n", encoding="utf-8")

        # Write a legacy root snapshot AND root DICOM study BEFORE profiles.json exists
        sync.publish_snapshot(repo, repo / "state/records.json")
        study_dir = repo / "raw/AlphaStudy"
        study_dir.mkdir(parents=True)
        st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
        for idx in range(2):
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = CTImageStorage
            d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
            d.PatientID, d.PatientName = "ALPHA01", "Synthetic^Alpha"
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
            d.save_as(study_dir / f"im_{idx + 1}.dcm", enforce_file_format=True)
        self._run_cli(["prepare", str(repo), "--allow-folder-dicom"])
        self.assertTrue((repo / "state/catalog.json").is_file())

        # Register Alpha at "." and Beta at "profiles/case-beta" as DEFAULT
        self._run_cli(["profile", "init", str(repo), "case-alpha", "--name", "CaseAlpha", "--sex", "M", "--birth-year", "1956", "--root", "."])
        self._run_cli(["profile", "init", str(repo), "case-beta", "--name", "CaseBeta", "--sex", "F", "--birth-year", "1958", "--set-default"])
        beta_dir = repo / "profiles/case-beta"
        (beta_dir / "records/timeline.md").write_text("# CaseBeta Secondary\n- Beta-only marker\n", encoding="utf-8")

        # Blocker 3: intake-commit with Beta as manifest default must write BOTH labs and events to Beta only
        batch_beta = self.base / "beta_batch.csv"
        batch_beta.write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-04-10,07:30,血液,生化,总胆红素,μmol/L,92.5↑,3.4-20.5,已核,beta_slip,1\n",
            encoding="utf-8",
        )
        inc_res = self._run_cli([
            "intake-commit", str(repo),
            "--from-labs-csv", str(batch_beta),
            "--event", "2026-04-10,09:00,门诊,Beta复诊,Beta里程碑,beta_note,已核",
        ])
        self.assertEqual(inc_res["profile"], "case-beta")
        self.assertNotIn("beta_slip", (repo / "records/labs/results.csv").read_text(encoding="utf-8"))
        self.assertNotIn("Beta复诊", (repo / "records/events.csv").read_text(encoding="utf-8"))
        self.assertIn("beta_slip", (beta_dir / "records/labs/results.csv").read_text(encoding="utf-8"))
        self.assertIn("Beta复诊", (beta_dir / "records/events.csv").read_text(encoding="utf-8"))

        # Blocker 4: prepare --profile case-beta must NOT index root AlphaStudy or reuse root state/catalog.json
        prep_beta = self._run_cli(["prepare", str(repo), "--profile", "case-beta", "--allow-folder-dicom"])
        self.assertFalse(prep_beta["imaging"]["indexed"])
        self.assertFalse((beta_dir / "state/catalog.json").exists())

        # Blocker 2: ward._load_case_files with profile=None MUST read default Beta, NOT Alpha's legacy state/records.json
        _, loaded_default = ward._load_case_files(repo)
        self.assertIn("Beta-only marker", loaded_default["records/timeline.md"])
        self.assertNotIn("Alpha-only marker", json.dumps(loaded_default))

        # Blocker 2: explicit --records-json pointing to Alpha's legacy snapshot MUST be rejected for Beta
        with self.assertRaises(ValueError):
            ward._load_case_files(repo, records_json=str(repo / "state/records.json"))
        with self.assertRaises(ValueError):
            self._run_cli(["reconcile", "check1", "--records-json", str(beta_dir / "state/records.json")])

        git_sha = _git_init_and_commit(repo, "commit both profiles")
        snap_a = self.base / "snap_alpha.json"
        snap_b = self.base / "snap_beta.json"
        sync.publish_snapshot(repo, snap_a, profile="case-alpha")
        sync.publish_snapshot(repo, snap_b, profile="case-beta")
        rep_b = self.base / "reports_beta"
        family.build_zero_layer_papers(json.loads(snap_b.read_text(encoding="utf-8"))["files"], git_sha, rep_b, age=68.0, sex="F")
        with self.assertRaises(ValueError):
            self._run_cli([
                "render-reports", str(repo), "--reports-dir", str(rep_b),
                "--records-json", str(snap_a), "--profile", "case-beta",
            ])
        rnd = self._run_cli(["render-reports", str(repo), "--reports-dir", str(rep_b), "--age", "68", "--sex", "F", "--profile", "case-beta"])
        self.assertEqual(rnd["check6_verdict"], "PASS")
        val = self._run_cli(["verify-all", str(repo), "--reports-dir", str(rep_b), "--age", "68", "--sex", "F", "--profile", "case-beta"])
        self.assertEqual(val["overall_verdict"], "PASS")

    def test_strict_git_manifest_binding_custom_roots_and_refresh_serve_parity(self):
        # Blocker 6 & 9: custom root in committed manifest works with review/inspect/strict_git; ignored manifest rejected
        repo = self.base / "custom_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        sha0 = _git_init_and_commit(repo, "base legacy")

        # Git-ignored profiles.json on disk must be rejected in strict_git mode AND must not spoof HEAD SHA locally
        excl = repo / ".git/info/exclude"
        excl.write_text("profiles.json\ncases/\n", encoding="utf-8")
        profiles.init_profile(repo, "case-custom", name="CaseCustom", root="cases/custom", set_default=True)
        (repo / "cases/custom/records/timeline.md").write_text("# Custom Marker\n", encoding="utf-8")
        self.assertEqual(sync.git(repo, "status", "--porcelain"), b"")
        with patch.object(sync, "fetch", return_value=sha0):
            with self.assertRaises(ValueError):
                sync.publish_snapshot(repo, self.base / "bad_strict.json", strict_git=True, expected_repo="org/synth")
        local_snap = sync.publish_snapshot(repo, self.base / "local_untracked.json")
        self.assertTrue(local_snap["commit"].startswith("local-"))

        # Remove ignore, validate review/inspect on custom root & reject unregistered path
        excl.write_text("", encoding="utf-8")
        (repo / "cases/unregistered/records").mkdir(parents=True)
        (repo / "cases/unregistered/records/timeline.md").write_text("# Rogue\n", encoding="utf-8")
        with patch.object(sync, "fetch", return_value=sha0):
            with self.assertRaises(ValueError):
                sync.review(repo, ["profiles.json", "cases/unregistered/records/timeline.md"], expected_repo="org/synth")
        import shutil
        shutil.rmtree(repo / "cases/unregistered")
        custom_paths = ["profiles.json"] + [f"cases/custom/{p}" for p in sorted(sync.docs_on_disk(repo / "cases/custom"))] + ["cases/custom/records/updates/.gitkeep"]
        with patch.object(sync, "fetch", return_value=sha0), contextlib.redirect_stdout(io.StringIO()):
            appr = sync.review(repo, custom_paths, expected_repo="org/synth")
        self.assertEqual(len(appr), 64)
        sha1 = _git_init_and_commit(repo, "commit custom profile")

        # Blocker 1: refresh.sh with no MEDCARE_PROFILE writes manifest default to $DEST_DIR/profiles/case-custom/records.json
        bin_shim = self.base / "shim"
        bin_shim.mkdir()
        sudo_shim = bin_shim / "sudo"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$1\" == \"install\" && \"$2\" == \"-d\" ]]; then shift 2; while [[ \"$1\" == -* ]]; do shift 2; done; mkdir -p \"$@\";\n"
            "elif [[ \"$1\" == \"install\" ]]; then shift; while [[ \"$1\" == -* ]]; do shift 2; done; cp \"$1\" \"$2\";\n"
            "elif [[ \"$1\" == \"mv\" ]]; then shift; mv \"$@\"; fi\n",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        gh_shim = bin_shim / "gh"
        gh_shim.write_text("#!/usr/bin/env bash\necho 'org/synth true'\n", encoding="utf-8")
        gh_shim.chmod(0o755)
        bare = self.base / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/org/synth.git"], cwd=repo, check=True)
        subprocess.run(["git", "push", str(bare), "main:refs/heads/main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git_shim = bin_shim / "git"
        git_shim.write_text(
            f"#!/usr/bin/env bash\n"
            f"args=()\n"
            f"for a in \"$@\"; do\n"
            f"  if [[ \"$a\" == \"origin\" && \" $* \" == *\" fetch \"* ]]; then args+=(\"{bare}\"); else args+=(\"$a\"); fi\n"
            f"done\n"
            f"exec /usr/bin/git \"${{args[@]}}\"\n",
            encoding="utf-8",
        )
        git_shim.chmod(0o755)
        dest_dir = self.base / "opt_medcare"
        dest_dir.mkdir()
        import sys
        env_ref = {
            **os.environ,
            "PATH": f"{bin_shim}:{os.environ.get('PATH', '')}",
            "MEDCARE_PYTHON": sys.executable,
            "MEDCARE_INSTALL_DEST": str(dest_dir),
        }
        env_ref.pop("MEDCARE_PROFILE", None)
        ref_run = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env=env_ref, capture_output=True, text=True,
        )
        self.assertEqual(ref_run.returncode, 0, ref_run.stdout + ref_run.stderr)
        pub_file = dest_dir / "profiles/case-custom/records.json"
        self.assertTrue(pub_file.is_file(), ref_run.stdout + ref_run.stderr)
        self.assertFalse((dest_dir / "records.json").exists())

        # Blocker 1 & 2: server.py and check4 validate snapshot profile identity and reject mismatches
        for src_f in (ENGINE_ROOT / "src/medcare_engine").glob("*.py"):
            dst_f = dest_dir / "src/medcare_engine" / src_f.name
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            dst_f.write_bytes(src_f.read_bytes())
        for src_f in (ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin").glob("*.py"):
            dst_f = dest_dir / "plugins/gpu/medcare_gpu_plugin" / src_f.name
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            dst_f.write_bytes(src_f.read_bytes())
        c4_ok = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir)
        self.assertEqual(c4_ok["verdict"], "PASS", c4_ok["violations"])

        srv = server.build_mcp_server()
        pf_fn = srv._tool_manager._tools["patient_files"].fn
        vm_cfg = self.base / "medcare_vm.json"
        vm_cfg.write_text(json.dumps({"source": "h:/exp", "mount": "/mnt/medcare", "profile": "case-custom"}), encoding="utf-8")
        with patch.dict(os.environ, {"MEDCARE_RECORDS": str(pub_file), "MEDCARE_VM_CONFIG": str(vm_cfg)}, clear=False):
            os.environ.pop("MEDCARE_PROFILE", None)
            os.environ.pop("MEDCARE_PATIENT_DIR", None)
            self.assertEqual(pf_fn()["commit"], sha1)
        # Mismatch: legacy server given profile snapshot OR profile server given wrong snapshot -> ValueError
        with patch.dict(os.environ, {"MEDCARE_RECORDS": str(pub_file)}, clear=False):
            for k in ("MEDCARE_PROFILE", "MEDCARE_VM_CONFIG", "MEDCARE_PATIENT_DIR"):
                os.environ.pop(k, None)
            with self.assertRaises(ValueError):
                pf_fn()
        with patch.dict(os.environ, {"MEDCARE_RECORDS": str(pub_file), "MEDCARE_PROFILE": "other-slug"}, clear=False):
            with self.assertRaises(ValueError):
                pf_fn()
        serve_bin = dest_dir / "serve"
        serve_bin.write_bytes((ENGINE_ROOT / "scripts/serve.sh").read_bytes())
        serve_bin.chmod(0o755)
        vm_state = self.base / "vm_state"
        vm_state.mkdir(mode=0o700)
        import asyncio
        from medcare_engine import probe
        prb_vm = asyncio.run(asyncio.wait_for(probe.probe({
            "mcpServers": {
                "medcare": {
                    "command": str(serve_bin),
                    "args": [],
                    "env": {
                        "MEDCARE_INSTALL_DEST": str(dest_dir),
                        "MEDCARE_PYTHON": sys.executable,
                        "MEDCARE_VM_CONFIG": str(vm_cfg),
                        "MEDCARE_STATE_DIR": str(vm_state),
                    },
                }
            }
        }, expected=sha1), 60))
        self.assertEqual(prb_vm["commit"], sha1)
        self.assertEqual(prb_vm["core_tools"], 36)

    def test_triage_strict_years_birthday_bounds_nan_and_alias_demographic_preservation(self):
        repo = self.base / "triage_repo"
        profiles.init_profile(repo, "case-alpha", name="CaseAlpha", sex="M", birth_year=1956, aliases=["Alpha^Case"])
        profiles.init_profile(repo, "case-beta", name="CaseBeta", sex="F", birth_year=1960, display_label="Beta Label")

        # Blocker 7d: alias-only update must NOT erase omitted sex/birth_year/display_label
        upd = profiles.init_profile(repo, "case-beta", name="CaseBeta", aliases=["BetaAlias"])
        self.assertEqual(upd["profile"]["identity"]["sex"], "F")
        self.assertEqual(upd["profile"]["identity"]["birth_year"], 1960)
        self.assertEqual(upd["profile"]["display_label"], "Beta Label")
        self.assertEqual(profiles.triage_identity(repo, name="BetaAlias", sex="M")["status"], "CONFLICT")

        # Blocker 7a: exact agreement required between two explicit birth_years (diff=1 must CONFLICT)
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", sex="男", birth_year=1956)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", birth_year=1957)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", birth_year=1955)["status"], "CONFLICT")

        # Blocker 7b: only ages consistent with birthday uncertainty in ref_year allowed; impossible ages CONFLICT
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=69, as_of_year=2026)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=70, as_of_year=2026)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=68, as_of_year=2026)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=71, as_of_year=2026)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", age=0, as_of_year=1955)["status"], "CONFLICT")
        profiles.init_profile(repo, "case-noyear", name="CaseNoYear")
        self.assertEqual(profiles.triage_identity(repo, name="CaseNoYear", age=10, as_of_year=1900)["status"], "CONFLICT")

        # Blocker 7c: reject non-finite ages (NaN, inf, -inf) and booleans
        for bad_age in (math.nan, math.inf, -math.inf, True):
            with self.assertRaises(ValueError):
                profiles.triage_identity(repo, name="CaseAlpha", age=bad_age)

        # UNKNOWN and AMBIGUOUS
        self.assertEqual(profiles.triage_identity(repo, name="CaseGamma")["status"], "UNKNOWN")
        profiles.init_profile(repo, "case-dup-1", name="CaseShared", sex="F", birth_year=1955)
        profiles.init_profile(repo, "case-dup-2", name="CaseShared", sex="F", birth_year=1985)
        self.assertEqual(profiles.triage_identity(repo, name="CaseShared", sex="F")["status"], "AMBIGUOUS")
        self.assertEqual(profiles.triage_identity(repo, name="CaseShared", sex="F", birth_year=1985)["profile"], "case-dup-2")

    def test_slug_root_and_linked_record_directory_rejection(self):
        repo = self.base / "sec_repo"
        repo.mkdir()
        for bad in ("", ".", "..", "../evil", "a/b", "a\\b", "CaseUpper", "-lead", "_lead", "a" * 49, "ok\n"):
            with self.assertRaises(ValueError):
                profiles.validate_slug(bad)
        for bad_root in ("../outside", "/tmp/outside", "profiles/../../outside", "a\\b", "records/sub", "raw/sub", "state/sub", ".git/sub"):
            with self.assertRaises(ValueError):
                profiles.init_profile(repo, "case-sec", name="CaseSec", root=bad_root)

        outside = self.base / "outside_dir"
        outside.mkdir()
        (outside / "timeline.md").write_text("# Secret\n", encoding="utf-8")

        # Blocker 5a: symlinked base records/ or imaging/ rejected by docs_on_disk & publish_snapshot
        leg = self.base / "linked_legacy"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(leg), orca_bot_dir="", server_name="medcare"))
        import shutil
        shutil.rmtree(leg / "records")
        (leg / "records").symlink_to(outside)
        with self.assertRaises(ValueError):
            sync.docs_on_disk(leg)
        with self.assertRaises(ValueError):
            sync.publish_snapshot(leg, self.base / "out.json")

        # Blocker 5b: pre-existing linked subdirectory under profile target rejected by init_profile
        p_link = repo / "profiles/case-link/records"
        p_link.mkdir(parents=True)
        (p_link / "labs").symlink_to(outside)
        with self.assertRaises(ValueError):
            profiles.init_profile(repo, "case-link", name="CaseLink")
        self.assertFalse((outside / "results.csv").exists())
