import asyncio, contextlib, io, json, math, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import SimpleITK as sitk
from pydicom import Dataset, FileMetaDataset
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import cli, family, gateway, plotter, probe, profiles, reconcile, server, site_config, sync, viewer, ward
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


def _write_ct_study(study_dir: Path, pid: str = "SYN01", pname: str = "Synthetic^One", as_fileset: bool = False) -> None:
    st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
    fs = FileSet() if as_fileset else None
    if not as_fileset:
        study_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(2):
        d = Dataset()
        d.file_meta = FileMetaDataset()
        d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = CTImageStorage
        d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        d.PatientID, d.PatientName = pid, pname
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
        if fs is not None:
            fs.add(d)
        else:
            d.save_as(study_dir / f"im_{idx + 1}.dcm", enforce_file_format=True)
    if fs is not None:
        fs.write(study_dir)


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

    def test_legacy_exact_keys_and_immutable_partial_git_report_path(self):
        pdir = self.base / "legacy_case"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))
        self.assertFalse((pdir / "profiles.json").exists())
        self.assertEqual(profiles.load_manifest(pdir), {"schema": "medcare-profiles.v1", "default_profile": None, "profiles": {}})

        snap_out = self.base / "legacy_records.json"
        res = sync.publish_snapshot(pdir, snap_out)
        self.assertEqual(set(res.keys()), {"commit", "files", "snapshot"})
        payload = json.loads(snap_out.read_text(encoding="utf-8"))
        self.assertEqual(set(payload.keys()), {"commit", "files"})

        # Round-2 #6: clean legacy Git repo with ONLY labs + timeline (no imaging/) passes render-reports
        partial_leg = self.base / "partial_legacy_git"
        (partial_leg / "records/labs").mkdir(parents=True)
        (partial_leg / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-03-01,08:00,血液,生化,总胆红素,μmol/L,20.0,3.4-20.5,已核,s1,1\n",
            encoding="utf-8",
        )
        (partial_leg / "records/timeline.md").write_text("# Legacy Partial Timeline\n", encoding="utf-8")
        leg_sha = _git_init_and_commit(partial_leg, "labs and timeline only")
        rep_leg = self.base / "rep_partial_leg"
        bp = self._run_cli(["build-papers", str(partial_leg), "--out-dir", str(rep_leg), "--age", "65", "--sex", "M"])
        self.assertEqual(bp["commit"], leg_sha)
        rnd = self._run_cli(["render-reports", str(partial_leg), "--reports-dir", str(rep_leg), "--age", "65", "--sex", "M"])
        self.assertEqual(rnd["records_commit"], leg_sha)
        self.assertEqual(rnd["check6_verdict"], "PASS")

        # Round-4 #3: Legacy import-dicomweb & import-nifti accept ordinary spaced basenames while blocking traversal
        tmp_dcm = self.base / "tmp_study"
        _write_ct_study(tmp_dcm)
        dcm_bytes = next(tmp_dcm.glob("*.dcm")).read_bytes()
        wado_leg = self.base / "wado_leg.bin"
        wado_leg.write_bytes(b"--b1\r\nContent-Type: application/dicom\r\n\r\n" + dcm_bytes + b"\r\n--b1--\r\n")
        nii_leg = self.base / "leg_vol.nii.gz"
        sitk.WriteImage(sitk.GetImageFromArray(np.zeros((2, 8, 8), dtype=np.int16)), str(nii_leg))

        dw_sp = self._run_cli([
            "import-dicomweb", str(pdir), str(wado_leg),
            "--content-type", 'multipart/related; type="application/dicom"; boundary=b1',
            "--study-name", "CT 2026 Abdomen",
        ])
        self.assertEqual(dw_sp["instances_saved"], 1)
        self.assertTrue((pdir / "raw/CT 2026 Abdomen/wado_00001.dcm").is_file())
        ni_sp = self._run_cli(["import-nifti", str(pdir), str(nii_leg), "--study-name", "MR 2026 Liver"])
        self.assertEqual(ni_sp["slices_written"], 2)
        self.assertTrue((pdir / "raw/MR 2026 Liver/slice_0001.dcm").is_file())
        for bad_study in ("", "   ", ".", "..", "../evil", "a/b", "a\\b", "bad\nname"):
            with self.assertRaises(ValueError):
                self._run_cli(["import-nifti", str(pdir), str(nii_leg), "--study-name", bad_study])

    def test_selector_precedence_foreign_snapshot_and_mdt_cross_patient_provenance(self):
        repo = self.base / "family_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        (repo / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-03-01,08:00,血液,生化,总胆红素,μmol/L,18.0,3.4-20.5,已核,alpha_slip,1\n",
            encoding="utf-8",
        )
        (repo / "records/events.csv").write_text(
            "date,time,event_type,title,details,source,review\n"
            "2026-03-02,10:00,手术,Alpha专属手术,Alpha详情,alpha_op,已核\n",
            encoding="utf-8",
        )
        (repo / "records/timeline.md").write_text("# CaseAlpha Root\n- Alpha-only marker\n", encoding="utf-8")
        _write_ct_study(repo / "raw/AlphaStudy")
        self._run_cli(["prepare", str(repo), "--allow-folder-dicom"])

        # Set Alpha as manifest DEFAULT, Beta as secondary
        self._run_cli(["profile", "init", str(repo), "case-alpha", "--name", "CaseAlpha", "--sex", "M", "--birth-year", "1956", "--root", ".", "--set-default"])
        self._run_cli(["profile", "init", str(repo), "case-beta", "--name", "CaseBeta", "--sex", "F", "--birth-year", "1958"])
        beta_dir = repo / "profiles/case-beta"
        (beta_dir / "records/timeline.md").write_text("# CaseBeta Secondary\n- Beta-only marker\n", encoding="utf-8")

        # Round-2 #3: With manifest default = case-alpha and MEDCARE_PROFILE=case-beta, intake-commit writes to Beta
        batch_beta = self.base / "beta_batch.csv"
        batch_beta.write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-04-10,07:30,血液,生化,总胆红素,μmol/L,92.5↑,3.4-20.5,已核,beta_slip,1\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"MEDCARE_PROFILE": "case-beta"}):
            inc_res = self._run_cli([
                "intake-commit", str(repo),
                "--from-labs-csv", str(batch_beta),
                "--event", "2026-04-10,09:00,门诊,Beta复诊,Beta里程碑,beta_note,已核",
            ])
            self.assertEqual(inc_res["profile"], "case-beta")
            # Explicit --profile overrides MEDCARE_PROFILE
            self.assertEqual(profiles.resolve_profile(repo, "case-alpha")[0], "case-alpha")
        self.assertNotIn("beta_slip", (repo / "records/labs/results.csv").read_text(encoding="utf-8"))
        self.assertNotIn("Beta复诊", (repo / "records/events.csv").read_text(encoding="utf-8"))
        self.assertIn("beta_slip", (beta_dir / "records/labs/results.csv").read_text(encoding="utf-8"))
        self.assertIn("Beta复诊", (beta_dir / "records/events.csv").read_text(encoding="utf-8"))

        # Round-3 #3: import-fhir, import-dicomweb, import-nifti, and extract-inbox honor MEDCARE_PROFILE
        fhir_p = self.base / "bundle_beta.json"
        fhir_p.write_text(json.dumps({
            "resourceType": "Bundle",
            "entry": [{
                "resource": {
                    "resourceType": "MedicationStatement",
                    "id": "m1",
                    "status": "active",
                    "medicationCodeableConcept": {"text": "BetaOnlyDrug"},
                }
            }],
        }), encoding="utf-8")
        nii_p = self.base / "beta_vol.nii.gz"
        sitk.WriteImage(sitk.GetImageFromArray(np.zeros((2, 8, 8), dtype=np.int16)), str(nii_p))
        dcm_one = next((repo / "raw/AlphaStudy").glob("*.dcm")).read_bytes()
        wado_p = self.base / "beta_wado.bin"
        wado_p.write_bytes(b"--b1\r\nContent-Type: application/dicom\r\n\r\n" + dcm_one + b"\r\n--b1--\r\n")
        (beta_dir / "inbox/note.txt").write_text("总胆红素    88.0↑    μmol/L 3.4-20.5\n", encoding="utf-8")
        with patch.dict(os.environ, {"MEDCARE_PROFILE": "case-beta"}):
            fh_res = self._run_cli(["import-fhir", str(repo), str(fhir_p)])
            self.assertEqual(fh_res["profile"], "case-beta")
            dw_res = self._run_cli([
                "import-dicomweb", str(repo), str(wado_p),
                "--content-type", 'multipart/related; type="application/dicom"; boundary=b1',
                "--study-name", "WadoBeta",
            ])
            self.assertEqual(dw_res["profile"], "case-beta")
            ni_res = self._run_cli(["import-nifti", str(repo), str(nii_p), "--study-name", "NiiBeta"])
            self.assertEqual(ni_res["profile"], "case-beta")
            inb_res = self._run_cli(["extract-inbox", str(repo)])
            self.assertEqual(inb_res["profile"], "case-beta")
            self.assertEqual(inb_res["processed"], 1)
        self.assertNotIn("BetaOnlyDrug", (repo / "records/medications.csv").read_text(encoding="utf-8"))
        self.assertIn("BetaOnlyDrug", (beta_dir / "records/medications.csv").read_text(encoding="utf-8"))
        self.assertFalse((repo / "raw/WadoBeta").exists())
        self.assertFalse((repo / "raw/NiiBeta").exists())
        self.assertTrue((beta_dir / "raw/WadoBeta/wado_00001.dcm").is_file())
        self.assertTrue((beta_dir / "raw/NiiBeta/slice_0001.dcm").is_file())
        shutil.rmtree(beta_dir / "raw/WadoBeta")
        shutil.rmtree(beta_dir / "raw/NiiBeta")

        prep_beta = self._run_cli(["prepare", str(repo), "--profile", "case-beta", "--allow-folder-dicom"])
        self.assertFalse(prep_beta["imaging"]["indexed"])

        git_sha = _git_init_and_commit(repo, "commit alpha and beta")

        # Round-2 #2a & Round-3 #2: Snapshot from a DIFFERENT workspace with SAME slug rejected by ward AND MCP server
        foreign_ws = self.base / "foreign_repo"
        profiles.init_profile(foreign_ws, "case-beta", name="ForeignBeta", sex="F", birth_year=1958, set_default=True)
        _git_init_and_commit(foreign_ws, "foreign init")
        foreign_snap = self.base / "foreign_beta.json"
        sync.publish_snapshot(foreign_ws, foreign_snap, profile="case-beta")
        with self.assertRaises(ValueError):
            ward._load_case_files(repo, records_json=str(foreign_snap), profile="case-beta")
        mcp_srv = server.build_mcp_server()
        mcp_pf = mcp_srv._tool_manager._tools["patient_files"].fn
        with patch.dict(os.environ, {
            "MEDCARE_PATIENT_DIR": str(repo),
            "MEDCARE_PROFILE": "case-beta",
            "MEDCARE_RECORDS": str(foreign_snap),
        }, clear=False):
            os.environ.pop("MEDCARE_INSTALL_DEST", None)
            os.environ.pop("MEDCARE_VM_CONFIG", None)
            with self.assertRaises(ValueError):
                mcp_pf()

        # Round-2 #2b: Alpha MDT deck stamped from the SAME Git commit MUST FAIL Beta check6 & render-reports
        alpha_deck_dir = self.base / "alpha_deck_only"
        alpha_deck_dir.mkdir()
        self._run_cli(["mdt-deck", str(repo), "--out", str(alpha_deck_dir / "deck.html"), "--profile", "case-alpha"])
        self.assertIn("Alpha专属手术", (alpha_deck_dir / "deck.html").read_text(encoding="utf-8"))
        beta_files = ward._load_case_files(repo, profile="case-beta")[1]
        c6_cross = reconcile.check6_report_manifests(
            alpha_deck_dir, expected_commit=git_sha, files=beta_files,
            expected_profile="case-beta", expected_profile_root="profiles/case-beta",
            expected_workspace_id=profiles.workspace_id_for(repo),
        )
        self.assertEqual(c6_cross["verdict"], "FAIL")
        with self.assertRaises(ValueError):
            self._run_cli(["render-reports", str(repo), "--reports-dir", str(alpha_deck_dir), "--profile", "case-beta"])

        # Proper Beta papers + deck pass render-reports & verify-all cleanly
        rep_b = self.base / "reports_beta"
        self._run_cli(["build-papers", str(repo), "--out-dir", str(rep_b), "--age", "68", "--sex", "F", "--profile", "case-beta"])
        rnd = self._run_cli(["render-reports", str(repo), "--reports-dir", str(rep_b), "--rebuild-mdt-file", "mdt.html", "--age", "68", "--sex", "F", "--profile", "case-beta"])
        self.assertEqual(rnd["check6_verdict"], "PASS")
        val = self._run_cli(["verify-all", str(repo), "--reports-dir", str(rep_b), "--age", "68", "--sex", "F", "--profile", "case-beta"])
        self.assertEqual(val["overall_verdict"], "PASS")

    def test_quoted_custom_root_refresh_legacy_vm_config_serve_and_vm_imaging_isolation(self):
        # Round-2 #7: custom root with quotes and spaces in folder name publishes strictly via git ls-tree -z
        repo = self.base / "quoted_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        (repo / "records/timeline.md").write_text("# Old Legacy Alpha\n", encoding="utf-8")
        sha_leg = _git_init_and_commit(repo, "legacy alpha")

        dest_dir = self.base / "opt_medcare"
        dest_dir.mkdir(mode=0o750)
        os.chmod(self.base, 0o755)
        os.chmod(dest_dir, 0o750)
        # Seed stale legacy Alpha records.json in $DEST_DIR AND legacy medcare.json WITHOUT "profile"
        sync.publish_snapshot(repo, dest_dir / "records.json")
        vm_cfg = self.base / "medcare_legacy.json"
        mnt_dir = self.base / "mnt_medcare"
        (mnt_dir / "raw").mkdir(parents=True)
        (mnt_dir / "GENERATION").write_text("gen-01\n", encoding="utf-8")
        _write_ct_study(mnt_dir / "raw/CD01", pid="ALPHA_VM", pname="Alpha^VM", as_fileset=True)
        vm_cfg.write_text(json.dumps({"source": "storage:/exp", "mount": str(mnt_dir)}), encoding="utf-8")

        # Transition repo to multi-profile with a Git-quoted custom root name ("cases/Unit \"B\" 2") as default
        quoted_root = 'cases/Unit "B" 2'
        profiles.init_profile(repo, "case-beta", name="CaseBeta", root=quoted_root, set_default=True)
        (repo / quoted_root / "records/timeline.md").write_text("# Fresh Profile Beta Marker\n", encoding="utf-8")
        sha_beta = _git_init_and_commit(repo, "add quoted beta profile")

        # Round-2 #1: Run refresh.sh -> serve.sh with the OLD legacy medcare.json (no "profile" key!)
        bin_shim = self.base / "shim"
        bin_shim.mkdir()
        sudo_shim = bin_shim / "sudo"
        vroot_runner = (
            "def _run_vroot(cmd, log_p=''):\n"
            "    ci = cmd.index('-c')\n"
            "    code, c_args = cmd[ci + 1], cmd[ci + 2:]\n"
            "    wrap = (\n"
            "        \"import json, os, sys\\n\"\n"
            "        \"lp, code = sys.argv[1], sys.argv[2]; sys.argv = ['-c', *sys.argv[3:]]\\n\"\n"
            "        \"ofstat, ofchown, omkdir = os.fstat, os.fchown, os.mkdir; vown, ev = {}, []\\n\"\n"
            "        \"os.geteuid = lambda: 0\\n\"\n"
            "        \"def vmkdir(p, mode=0o777, *, dir_fd=None):\\n\"\n"
            "        \"    omkdir(p, mode, dir_fd=dir_fd)\\n\"\n"
            "        \"    st = os.lstat(p, dir_fd=dir_fd); vown[(st.st_dev, st.st_ino)] = (0, st.st_gid)\\n\"\n"
            "        \"def vfchown(fd, u, g):\\n\"\n"
            "        \"    st = ofstat(fd); k = (st.st_dev, st.st_ino)\\n\"\n"
            "        \"    cu, cg = vown.get(k, (st.st_uid, st.st_gid))\\n\"\n"
            "        \"    nu, ng = (cu if u < 0 else u), (cg if g < 0 else g)\\n\"\n"
            "        \"    vown[k] = (nu, ng); ev.append({'ino': st.st_ino, 'uid': nu, 'gid': ng})\\n\"\n"
            "        \"def vfstat(fd):\\n\"\n"
            "        \"    st = ofstat(fd); k = (st.st_dev, st.st_ino)\\n\"\n"
            "        \"    if k in vown:\\n\"\n"
            "        \"        l = list(st); l[4], l[5] = vown[k]; return os.stat_result(l)\\n\"\n"
            "        \"    return st\\n\"\n"
            "        \"os.mkdir, os.fchown, os.fstat = vmkdir, vfchown, vfstat\\n\"\n"
            "        \"try:\\n\"\n"
            "        \"    exec(compile(code, '<vroot>', 'exec'), {'__name__': '__main__'})\\n\"\n"
            "        \"finally:\\n\"\n"
            "        \"    if lp: open(lp, 'w', encoding='utf-8').write(json.dumps(ev))\\n\"\n"
            "    )\n"
            "    return subprocess.call([sys.executable, '-c', wrap, log_p, code, *c_args])\n"
        )
        sudo_shim.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            + vroot_runner
            + "args = sys.argv[1:]\n"
            "while args and args[0] == '-n': args = args[1:]\n"
            "if args[:2] == ['-u', 'mcview']:\n"
            "    cmd = args[2:]\n"
            "    if cmd and cmd[0] == '--': cmd = cmd[1:]\n"
            "    sys.exit(subprocess.call(cmd))\n"
            "elif args and args[0] == '--':\n"
            "    sys.exit(_run_vroot(args[1:]))\n"
            "sys.exit(2)\n",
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
        for src_f in (ENGINE_ROOT / "src/medcare_engine").glob("*.py"):
            dst_f = dest_dir / "src/medcare_engine" / src_f.name
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            dst_f.write_bytes(src_f.read_bytes())
        for src_f in (ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin").glob("*.py"):
            dst_f = dest_dir / "plugins/gpu/medcare_gpu_plugin" / src_f.name
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            dst_f.write_bytes(src_f.read_bytes())
        serve_bin = dest_dir / "serve"
        serve_bin.write_bytes((ENGINE_ROOT / "scripts/serve.sh").read_bytes())
        serve_bin.chmod(0o755)

        import pwd
        svc_user_for_test = "mcview"
        try:
            pwd.getpwnam("mcview")
        except KeyError:
            svc_user_for_test = pwd.getpwuid(os.getuid()).pw_name
        env_ref = {
            **os.environ,
            "PATH": f"{bin_shim}:{os.environ.get('PATH', '')}",
            "MEDCARE_PYTHON": sys.executable,
            "MEDCARE_INSTALL_DEST": str(dest_dir),
            "MEDCARE_VM_CONFIG": str(vm_cfg),
            "MEDCARE_SERVICE_USER": svc_user_for_test,
        }
        env_ref.pop("MEDCARE_PROFILE", None)
        ref_run = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env=env_ref, capture_output=True, text=True,
        )
        self.assertEqual(ref_run.returncode, 0, ref_run.stdout + ref_run.stderr)
        # Old legacy $DEST_DIR/records.json still has sha_leg, yet serve.sh MUST serve sha_beta (Beta)!
        self.assertEqual(json.loads((dest_dir / "records.json").read_text(encoding="utf-8"))["commit"], sha_leg)
        c4_ok = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir, vm_config=vm_cfg)
        self.assertEqual(c4_ok["verdict"], "PASS", c4_ok["violations"])

        vm_state = self.base / "vm_state"
        vm_state.mkdir(mode=0o700)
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
        }, expected=sha_beta), 60))
        self.assertEqual(prb_vm["commit"], sha_beta)

        # Removing active_profile.json makes check4 & serve fail closed instead of serving stale legacy Alpha!
        saved_rt = (dest_dir / "active_profile.json").read_bytes()
        (dest_dir / "active_profile.json").unlink()
        c4_fail = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir, vm_config=vm_cfg)
        self.assertEqual(c4_fail["verdict"], "FAIL")
        (dest_dir / "active_profile.json").write_bytes(saved_rt)

        profiles.init_profile(repo, "case-alpha", name="CaseAlpha", root=".")
        sha_c2 = _git_init_and_commit(repo, "register alpha alongside beta")
        subprocess.run(["git", "push", str(bare), "main:refs/heads/main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Round-4 #2 & Round-5: Interrupted refresh (records.json at sha_c2 while active_profile.json still at sha_beta)
        # MUST fail MCP, check4 with patient_dir, AND VM-only check4 WITHOUT patient_dir!
        sync.publish_snapshot(repo, dest_dir / "profiles/case-beta/records.json", profile="case-beta")
        srv_vm = server.build_mcp_server()
        pf_vm = srv_vm._tool_manager._tools["patient_files"].fn
        with patch.dict(os.environ, {
            "MEDCARE_INSTALL_DEST": str(dest_dir),
            "MEDCARE_VM_CONFIG": str(vm_cfg),
            "MEDCARE_RECORDS": str(dest_dir / "profiles/case-beta/records.json"),
        }, clear=False):
            os.environ.pop("MEDCARE_PATIENT_DIR", None)
            os.environ.pop("MEDCARE_PROFILE", None)
            with self.assertRaises(ValueError):
                pf_vm()
        c4_interrupted = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir, vm_config=vm_cfg)
        self.assertEqual(c4_interrupted["verdict"], "FAIL")
        c4_vm_only_interrupted = reconcile.check4_deployment_parity(install_dest=dest_dir, vm_config=vm_cfg)
        self.assertEqual(c4_vm_only_interrupted["verdict"], "FAIL")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm_c4:
            cli.main(["reconcile", "check4", "--install-dest", str(dest_dir), "--vm-config", str(vm_cfg)])
        self.assertEqual(cm_c4.exception.code, 1)

        ref_run2 = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env=env_ref, capture_output=True, text=True, check=True,
        )
        self.assertEqual(ref_run2.returncode, 0)
        self.assertEqual(
            reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir, vm_config=vm_cfg)["verdict"],
            "PASS",
        )
        self.assertEqual(
            reconcile.check4_deployment_parity(install_dest=dest_dir, vm_config=vm_cfg)["verdict"],
            "PASS",
        )
        rec_beta = dest_dir / "profiles/case-beta/records.json"
        saved_rec_beta = rec_beta.read_bytes()
        rec_beta.unlink()
        rec_beta.symlink_to(rec_beta)
        try:
            c4_loop = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir, vm_config=vm_cfg)
            self.assertEqual(c4_loop["verdict"], "FAIL")
        finally:
            rec_beta.unlink()
            rec_beta.write_bytes(saved_rec_beta)
        cfg_alpha_vm = self.base / "medcare_alpha_vm.json"
        cfg_alpha_vm.write_text(json.dumps({"source": "storage:/exp", "mount": str(mnt_dir), "profile": "case-alpha"}), encoding="utf-8")
        with patch.dict(os.environ, {"MEDCARE_VM_CONFIG": str(cfg_alpha_vm)}, clear=False):
            os.environ.pop("MEDCARE_PROFILE", None)
            c4_env_mismatch = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir)
            self.assertEqual(c4_env_mismatch["verdict"], "FAIL")

        # Round-4 #1 & Round-3 #1b: Non-root operator with mode-enforcing sudo shim (0640/0750 root:mcview unreadable directly to operator)
        acl_file = self.base / "mcview_acl.json"
        acl_map: dict[str, int] = {str(vm_cfg): 0o640}
        for p in sorted(dest_dir.rglob("*")):
            acl_map[str(p)] = 0o750 if (p.is_dir() or p.name == "serve") else 0o640
        acl_map[str(dest_dir)] = 0o750
        acl_file.write_text(json.dumps(acl_map), encoding="utf-8")

        def _lock_for_operator():
            cur_acl = json.loads(acl_file.read_text(encoding="utf-8"))
            for kp in sorted(cur_acl, key=lambda s: (-s.count("/"), -len(s))):
                if os.path.lexists(kp):
                    os.chmod(kp, 0)

        def _unlock_all():
            if not acl_file.exists():
                return
            cur_acl = json.loads(acl_file.read_text(encoding="utf-8"))
            for kp in sorted(cur_acl, key=lambda s: (s.count("/"), len(s))):
                if os.path.lexists(kp):
                    os.chmod(kp, 0o700 if (cur_acl[kp] & 0o100) else 0o600)

        self.addCleanup(_unlock_all)
        strict_sudo = bin_shim / "sudo"
        strict_sudo.write_text(
            f"#!{sys.executable}\n"
            "import json, os, shutil, subprocess, sys\n"
            + vroot_runner
            + f"ACL = {str(acl_file)!r}\n"
            "acl = json.loads(open(ACL, encoding='utf-8').read())\n"
            "def unlock():\n"
            "    for k in sorted(acl, key=lambda s: (s.count('/'), len(s))):\n"
            "        if os.path.lexists(k): os.chmod(k, acl[k])\n"
            "def lock():\n"
            "    for k in sorted(acl, key=lambda s: (-s.count('/'), -len(s))):\n"
            "        if os.path.lexists(k): os.chmod(k, 0)\n"
            "args = sys.argv[1:]\n"
            "while args and args[0] == '-n': args = args[1:]\n"
            "unlock()\n"
            "rc = 0\n"
            "try:\n"
            "    if args[:2] == ['-u', 'mcview']:\n"
            "        cmd = args[2:]\n"
            "        if cmd and cmd[0] == '--': cmd = cmd[1:]\n"
            "        rc = subprocess.call(cmd)\n"
            "    elif args and args[0] == '--':\n"
            "        rc = _run_vroot(args[1:])\n"
            f"        for root, dirs, files in os.walk({str(dest_dir)!r}):\n"
            "            acl.setdefault(os.path.abspath(root), 0o750)\n"
            "            for d in dirs: acl.setdefault(os.path.abspath(os.path.join(root, d)), 0o750)\n"
            "            for f in files: acl.setdefault(os.path.abspath(os.path.join(root, f)), 0o640)\n"
            "    elif args and args[0] == 'install':\n"
            "        is_dir = '-d' in args\n"
            "        mode = 0o750 if is_dir else 0o640\n"
            "        pos = []\n"
            "        i = 1\n"
            "        while i < len(args):\n"
            "            if args[i] == '-d': i += 1\n"
            "            elif args[i] in ('-o', '-g', '-m'):\n"
            "                if args[i] == '-m': mode = int(args[i + 1], 8)\n"
            "                i += 2\n"
            "            else: pos.append(args[i]); i += 1\n"
            "        if is_dir:\n"
            "            for d in pos:\n"
            "                os.makedirs(d, exist_ok=True)\n"
            "                acl[os.path.abspath(d)] = mode\n"
            "        else:\n"
            "            shutil.copyfile(pos[0], pos[1])\n"
            "            acl[os.path.abspath(pos[1])] = mode\n"
            "    elif args and args[0] == 'mv':\n"
            "        pos = [x for x in args[1:] if not x.startswith('-')]\n"
            "        src_a, dst_a = os.path.abspath(pos[0]), os.path.abspath(pos[1])\n"
            "        os.replace(src_a, dst_a)\n"
            "        acl[dst_a] = acl.pop(src_a, 0o640)\n"
            "    open(ACL, 'w', encoding='utf-8').write(json.dumps(acl))\n"
            "finally:\n"
            "    lock()\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        strict_sudo.chmod(0o755)
        _lock_for_operator()
        with self.assertRaises(PermissionError):
            vm_cfg.read_bytes()
        with self.assertRaises(PermissionError):
            os.listdir(dest_dir)

        # Operator runs refresh.sh TWICE & check4 while vm_cfg and dest_dir are unreadable to operator (simulated 0750 root:mcview via op_py shim)
        op_py = bin_shim / "op_python"
        op_py.write_text(
            f"#!{sys.executable}\n"
            "import json, os, stat, sys\n"
            f"DEST_INODE = {os.stat(dest_dir).st_ino!r}\n"
            f"ACL_FILE = {str(acl_file)!r}\n"
            "_orig_fstat, _orig_lstat = os.fstat, os.lstat\n"
            "def _virt(st):\n"
            "    if st.st_ino == DEST_INODE and stat.S_IMODE(st.st_mode) == 0:\n"
            "        mode = json.loads(open(ACL_FILE, encoding='utf-8').read()).get("
            f"{str(dest_dir)!r}, 0o750)\n"
            "        vals = list(st)\n"
            "        vals[stat.ST_MODE] = stat.S_IFDIR | mode\n"
            "        vals[stat.ST_UID] = 0\n"
            "        return os.stat_result(vals)\n"
            "    return st\n"
            "os.fstat = lambda fd: _virt(_orig_fstat(fd))\n"
            "os.lstat = lambda p, *a, **k: _virt(_orig_lstat(p, *a, **k))\n"
            "args = sys.argv[1:]\n"
            "while args and args[0] == '-B': args = args[1:]\n"
            "if args and args[0] == '-c':\n"
            "    code = args[1]\n"
            "    sys.argv = ['-c'] + args[2:]\n"
            "    exec(compile(code, '<op_py>', 'exec'), {'__name__': '__main__'})\n"
            "elif args and args[0] == '-m':\n"
            "    import runpy\n"
            "    mod = args[1]\n"
            "    sys.argv = [mod] + args[2:]\n"
            "    runpy.run_module(mod, run_name='__main__', alter_sys=True)\n"
            "else:\n"
            "    os.execv(sys.executable, [sys.executable] + sys.argv[1:])\n",
            encoding="utf-8",
        )
        op_py.chmod(0o755)
        env_op = {**env_ref, "MEDCARE_PYTHON": str(op_py)}
        for _ in range(2):
            r_op = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_op, capture_output=True, text=True,
            )
            self.assertEqual(r_op.returncode, 0, r_op.stdout + r_op.stderr)
        with patch.dict(os.environ, {"PATH": env_ref["PATH"], "MEDCARE_VM_CONFIG": str(vm_cfg)}, clear=False):
            os.environ.pop("MEDCARE_PROFILE", None)
            c4_op = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir)
            self.assertEqual(c4_op["verdict"], "PASS", c4_op["violations"])
            c4_op_vm_only = reconcile.check4_deployment_parity(install_dest=dest_dir)
            self.assertEqual(c4_op_vm_only["verdict"], "PASS", c4_op_vm_only["violations"])

        # Truly unreadable 0000 config (NOT readable even by mcview!) MUST still fail closed across load_vm_config, refresh.sh, serve.sh & check4
        unreadable_cfg = self.base / "medcare_unreadable.json"
        unreadable_cfg.write_text(json.dumps({"source": "storage:/exp", "mount": str(mnt_dir), "profile": "case-alpha"}), encoding="utf-8")
        unreadable_cfg.chmod(0o000)
        try:
            with patch.dict(os.environ, {"PATH": env_ref["PATH"]}, clear=False):
                with self.assertRaises(PermissionError):
                    site_config.load_vm_config(unreadable_cfg)
                with self.assertRaises(PermissionError):
                    site_config.load_vm_config(unreadable_cfg, allow_privilege_escalation=True)
                bad_ref = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env={**env_op, "MEDCARE_VM_CONFIG": str(unreadable_cfg)},
                    capture_output=True, text=True,
                )
                self.assertNotEqual(bad_ref.returncode, 0)
                with patch.dict(os.environ, {"MEDCARE_VM_CONFIG": str(unreadable_cfg)}, clear=False):
                    c4_unread = reconcile.check4_deployment_parity(patient_dir=repo, install_dest=dest_dir)
                    self.assertEqual(c4_unread["verdict"], "FAIL")
            _unlock_all()
            bad_srv = subprocess.run(
                [str(serve_bin)],
                env={"MEDCARE_INSTALL_DEST": str(dest_dir), "MEDCARE_PYTHON": sys.executable, "MEDCARE_VM_CONFIG": str(unreadable_cfg)},
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad_srv.returncode, 0)
        finally:
            unreadable_cfg.chmod(0o600)
            _unlock_all()

        # Round-2 #4 & Round-3 #4: VM imaging catalog isolation + zero fallback to unscoped legacy raw dir
        shared_st = self.base / "shared_img_state"
        shared_st.mkdir(mode=0o700)
        fake_findmnt = json.dumps({"filesystems": [{
            "target": str(mnt_dir), "source": "storage:/exp", "fstype": "nfs4",
            "options": "ro,nosuid,nodev,noexec,vers=4.1",
        }]}).encode("utf-8")
        vm_cfg_gamma = self.base / "medcare_gamma.json"
        vm_cfg_gamma.write_text(json.dumps({"source": "storage:/exp", "mount": str(mnt_dir), "profile": "case-gamma"}), encoding="utf-8")
        with patch.dict(os.environ, {"MEDCARE_HOME": str(shared_st), "MEDCARE_VM_CONFIG": str(vm_cfg)}, clear=False):
            os.environ.pop("MEDCARE_PROFILE", None)
            os.environ.pop("MEDCARE_INSTALL_DEST", None)
            with patch.object(subprocess, "check_output", return_value=fake_findmnt):
                aud_a = gateway.audit()
                gateway.approve(aud_a["token"])
                self.assertEqual(viewer.catalog()["total"], 1)
                # Switch to Beta with SAME shared state override -> MUST fail closed!
                os.environ["MEDCARE_PROFILE"] = "case-beta"
                with self.assertRaises(ValueError):
                    viewer.catalog()
                # Round-3 #4: Explicit profile in VM config with missing profiles/case-gamma/raw MUST NOT fall back to unscoped mnt_dir/raw!
                os.environ.pop("MEDCARE_PROFILE", None)
                os.environ["MEDCARE_VM_CONFIG"] = str(vm_cfg_gamma)
                with self.assertRaises(ValueError):
                    gateway.storage()
                # Dedicated per-patient export bound via mnt_dir/PROFILE marker succeeds ONLY for matching profile
                (mnt_dir / "PROFILE").write_text("case-gamma\n", encoding="utf-8")
                self.assertEqual(gateway.storage()["profile"], "case-gamma")
                os.environ["MEDCARE_VM_CONFIG"] = str(vm_cfg)
                with self.assertRaises(ValueError):
                    gateway.storage()
                (mnt_dir / "PROFILE").unlink()
                # Provision isolated mount/profiles/case-beta/raw -> Beta audit/approve succeeds cleanly
                os.environ["MEDCARE_PROFILE"] = "case-beta"
                _write_ct_study(mnt_dir / "profiles/case-beta/raw/CD01", pid="BETA_VM", pname="Beta^VM", as_fileset=True)
                aud_b = gateway.audit()
                gateway.approve(aud_b["token"])
                self.assertEqual(viewer.catalog()["total"], 1)
                os.environ["MEDCARE_PROFILE"] = "case-alpha"
                with self.assertRaises(ValueError):
                    viewer.catalog()

    def test_triage_strict_years_birthday_bounds_nan_and_alias_demographic_preservation(self):
        repo = self.base / "triage_repo"
        profiles.init_profile(repo, "case-alpha", name="CaseAlpha", sex="M", birth_year=1956, aliases=["Alpha^Case"])
        profiles.init_profile(repo, "case-beta", name="CaseBeta", sex="F", birth_year=1960, display_label="Beta Label")

        upd = profiles.init_profile(repo, "case-beta", name="CaseBeta", aliases=["BetaAlias"])
        self.assertEqual(upd["profile"]["identity"]["sex"], "F")
        self.assertEqual(upd["profile"]["identity"]["birth_year"], 1960)
        self.assertEqual(upd["profile"]["display_label"], "Beta Label")
        self.assertEqual(profiles.triage_identity(repo, name="BetaAlias", sex="M")["status"], "CONFLICT")

        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", sex="男", birth_year=1956)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", birth_year=1957)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=69, as_of_year=2026)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=70, as_of_year=2026)["status"], "MATCHED")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=68, as_of_year=2026)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="Alpha Case", age=71, as_of_year=2026)["status"], "CONFLICT")
        self.assertEqual(profiles.triage_identity(repo, name="CaseAlpha", age=0, as_of_year=1955)["status"], "CONFLICT")
        profiles.init_profile(repo, "case-noyear", name="CaseNoYear")
        self.assertEqual(profiles.triage_identity(repo, name="CaseNoYear", age=10, as_of_year=1900)["status"], "CONFLICT")

        for bad_age in (math.nan, math.inf, -math.inf, True):
            with self.assertRaises(ValueError):
                profiles.triage_identity(repo, name="CaseAlpha", age=bad_age)

        self.assertEqual(profiles.triage_identity(repo, name="CaseGamma")["status"], "UNKNOWN")
        profiles.init_profile(repo, "case-dup-1", name="CaseShared", sex="F", birth_year=1955)
        profiles.init_profile(repo, "case-dup-2", name="CaseShared", sex="F", birth_year=1985)
        self.assertEqual(profiles.triage_identity(repo, name="CaseShared", sex="F")["status"], "AMBIGUOUS")
        self.assertEqual(profiles.triage_identity(repo, name="CaseShared", sex="F", birth_year=1985)["profile"], "case-dup-2")

    def test_slug_root_linked_records_and_plotter_symlink_rejection(self):
        repo = self.base / "sec_repo"
        repo.mkdir()
        for bad in ("", ".", "..", "../evil", "a/b", "a\\b", "CaseUpper", "-lead", "_lead", "a" * 49, "ok\n"):
            with self.assertRaises(ValueError):
                profiles.validate_slug(bad)
        for bad_root in ("../outside", "/tmp/outside", "profiles/../../outside", "a\\b", "records/sub", "raw/sub", "state/sub", ".git/sub", "cases/a:b"):
            with self.assertRaises(ValueError):
                profiles.init_profile(repo, "case-sec", name="CaseSec", root=bad_root)

        outside = self.base / "outside_dir"
        outside.mkdir()
        (outside / "results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-03-01,08:00,血液,生化,总胆红素,μmol/L,50.0,3.4-20.5,已核,s1,1\n",
            encoding="utf-8",
        )

        # Round-2 #5: plotter.plot_labs & CLI plot-labs reject symlinked lab CSV / records directory
        plt_case = self.base / "plot_case"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(plt_case), orca_bot_dir="", server_name="medcare"))
        (plt_case / "records/labs/results.csv").unlink()
        (plt_case / "records/labs/results.csv").symlink_to(outside / "results.csv")
        with self.assertRaises(ValueError):
            plotter.plot_labs(plt_case, ["总胆红素"], self.base / "out.png")
        with self.assertRaises(ValueError):
            self._run_cli(["plot-labs", str(plt_case), "--tests", "总胆红素", "--out", str(self.base / "out2.png")])

        shutil.rmtree(plt_case / "records")
        (plt_case / "records").symlink_to(outside)
        with self.assertRaises(ValueError):
            sync.docs_on_disk(plt_case)
        with self.assertRaises(ValueError):
            plotter.plot_labs(plt_case, ["总胆红素"], self.base / "out3.png")

        p_link = repo / "profiles/case-link/records"
        p_link.mkdir(parents=True)
        (p_link / "labs").symlink_to(outside)
        with self.assertRaises(ValueError):
            profiles.init_profile(repo, "case-link", name="CaseLink")

    def test_refresh_sh_direct_publish_without_sudo_and_symlink_guard(self):
        repo = self.base / "nosudo_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        (repo / "records/timeline.md").write_text("# Direct No-Sudo Legacy\n", encoding="utf-8")
        sha_leg = _git_init_and_commit(repo, "legacy commit")
        bare = self.base / "nosudo_origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/org/synth.git"], cwd=repo, check=True)
        subprocess.run(["git", "push", str(bare), "main:refs/heads/main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        bin_shim = self.base / "nosudo_shim"
        bin_shim.mkdir()
        sudo_log = self.base / "sudo_called.log"
        sudo_shim = bin_shim / "sudo"
        sudo_shim.write_text(
            f"#!/usr/bin/env bash\necho \"$*\" >> {str(sudo_log)!r}\nexit 99\n",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        gh_shim = bin_shim / "gh"
        gh_shim.write_text("#!/usr/bin/env bash\necho 'org/synth true'\n", encoding="utf-8")
        gh_shim.chmod(0o755)
        git_shim = bin_shim / "git"
        git_shim.write_text(
            f"#!/usr/bin/env bash\nargs=()\nfor a in \"$@\"; do\n"
            f"  if [[ \"$a\" == \"origin\" && \" $* \" == *\" fetch \"* ]]; then args+=(\"{bare}\"); else args+=(\"$a\"); fi\n"
            f"done\nexec /usr/bin/git \"${{args[@]}}\"\n",
            encoding="utf-8",
        )
        git_shim.chmod(0o755)

        import grp, pwd

        dest_dir = self.base / "owned_dest"
        dest_dir.mkdir(mode=0o750)
        os.chmod(dest_dir, 0o2750)
        dest_gid = os.lstat(dest_dir).st_gid
        dest_group_name = grp.getgrgid(dest_gid).gr_name
        cur_user_name = pwd.getpwuid(os.getuid()).pw_name
        other_groups = [g for g in grp.getgrall() if g.gr_gid != dest_gid and cur_user_name not in g.gr_mem]
        self.assertTrue(other_groups, "need a distinct system group for mismatch check")
        other_group_name = other_groups[0].gr_name
        self.assertNotEqual(other_groups[0].gr_gid, dest_gid)
        vm_cfg = self.base / "owned_vm.json"
        vm_cfg.write_text(json.dumps({"source": "storage:/exp", "mount": str(self.base / "mnt")}), encoding="utf-8")
        vm_cfg.chmod(0o640)
        env_ref = {
            **os.environ,
            "PATH": f"{bin_shim}:{os.environ.get('PATH', '')}",
            "MEDCARE_PYTHON": sys.executable,
            "MEDCARE_INSTALL_DEST": str(dest_dir),
            "MEDCARE_VM_CONFIG": str(vm_cfg),
            "MEDCARE_SERVICE_USER": cur_user_name,
            "MEDCARE_READER_GROUP": dest_group_name,
        }
        env_ref.pop("MEDCARE_PROFILE", None)

        # 1. Legacy single-profile refresh on owner-writable 2750 dest MUST invoke zero sudo
        r1 = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env=env_ref, capture_output=True, text=True,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertFalse(sudo_log.exists(), "sudo must not be invoked for owner-writable dest")
        rec_f = dest_dir / "records.json"
        rt_f = dest_dir / "active_profile.json"
        self.assertEqual(json.loads(rec_f.read_text(encoding="utf-8"))["commit"], sha_leg)
        self.assertEqual(os.lstat(rec_f).st_mode & 0o777, 0o640)
        self.assertEqual(os.lstat(rt_f).st_mode & 0o777, 0o640)
        self.assertEqual(os.lstat(rec_f).st_gid, dest_gid)
        self.assertEqual(os.lstat(rt_f).st_gid, dest_gid)

        # 2. Multi-profile refresh MUST invoke zero sudo and preserve exact 2750 on both subdirs + 0640/gid on files
        profiles.init_profile(repo, "case-alpha", name="CaseAlpha", root=".")
        sha_p = _git_init_and_commit(repo, "enable profile")
        subprocess.run(["git", "push", str(bare), "main:refs/heads/main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        r2 = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env=env_ref, capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertFalse(sudo_log.exists(), "sudo must not be invoked for profile refresh on owner-writable dest")
        prof_rec = dest_dir / "profiles/case-alpha/records.json"
        self.assertEqual(json.loads(prof_rec.read_text(encoding="utf-8"))["commit"], sha_p)
        self.assertEqual(os.lstat(prof_rec).st_mode & 0o777, 0o640)
        self.assertEqual(os.lstat(prof_rec).st_gid, dest_gid)
        self.assertEqual(os.lstat(rt_f).st_gid, dest_gid)
        self.assertEqual(os.lstat(dest_dir / "profiles").st_mode & 0o7777, 0o2750)
        self.assertEqual(os.lstat(dest_dir / "profiles/case-alpha").st_mode & 0o7777, 0o2750)

        # 3. Symlink dest (including trailing slash & symlink ancestor), symlink targets, FIFO, and corrupt routing MUST exit 2 with zero sudo
        sym_dest = self.base / "sym_dest"
        sym_dest.symlink_to(dest_dir)
        for bad_dest in (str(sym_dest), str(sym_dest) + "/", str(sym_dest / "profiles")):
            r_sym = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env={**env_ref, "MEDCARE_INSTALL_DEST": bad_dest}, capture_output=True, text=True,
            )
            self.assertEqual(r_sym.returncode, 2, f"{bad_dest}: {r_sym.stdout}{r_sym.stderr}")
            self.assertFalse(sudo_log.exists())

        rec_saved = prof_rec.read_bytes()
        prof_rec.unlink()
        prof_rec.symlink_to(self.base / "outside_records.json")
        try:
            for check_env in (env_ref, {**env_ref, "MEDCARE_READER_GROUP": other_group_name}):
                r_sym_rec = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env=check_env, capture_output=True, text=True,
                )
                self.assertEqual(r_sym_rec.returncode, 2, r_sym_rec.stdout + r_sym_rec.stderr)
                self.assertFalse(sudo_log.exists())
                self.assertFalse((self.base / "outside_records.json").exists())
        finally:
            prof_rec.unlink()
            prof_rec.write_bytes(rec_saved)

        rt_saved = rt_f.read_bytes()
        rt_f.unlink()
        rt_f.symlink_to(self.base / "outside_target.json")
        try:
            r_sym_rt = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_sym_rt.returncode, 2, r_sym_rt.stdout + r_sym_rt.stderr)
            self.assertFalse(sudo_log.exists())
            self.assertFalse((self.base / "outside_target.json").exists())
        finally:
            rt_f.unlink()
            rt_f.write_bytes(rt_saved)

        rt_f.unlink()
        os.mkfifo(rt_f)
        try:
            r_fifo = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_fifo.returncode, 2, r_fifo.stdout + r_fifo.stderr)
            self.assertFalse(sudo_log.exists())
        finally:
            rt_f.unlink()
            rt_f.write_bytes(rt_saved)

        for corrupt_body in (b"{broken", json.dumps({"schema": profiles.VM_ROUTING_SCHEMA, "mode": "bogus"}).encode("utf-8")):
            rt_f.write_bytes(corrupt_body)
            try:
                r_bad_rt = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env=env_ref, capture_output=True, text=True,
                )
                self.assertEqual(r_bad_rt.returncode, 2, r_bad_rt.stdout + r_bad_rt.stderr)
                self.assertEqual(rt_f.read_bytes(), corrupt_body)
                self.assertFalse(sudo_log.exists())
            finally:
                rt_f.write_bytes(rt_saved)

        # 4. Unsafe/unreadable directory modes (2770, 0700 even with wrong group), root/top-level/double-slash dest, and untraversable ancestor MUST fail closed (exit 2, zero sudo)
        for bad_dest in ("/", "//", "/opt"):
            r_top = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env={**env_ref, "MEDCARE_INSTALL_DEST": bad_dest}, capture_output=True, text=True,
            )
            self.assertEqual(r_top.returncode, 2, f"{bad_dest}: {r_top.stdout}{r_top.stderr}")
            self.assertFalse(sudo_log.exists())

        other_users = [u for u in pwd.getpwall() if u.pw_uid not in (0, os.getuid())]
        if other_users:
            untrav_parent = self.base / "private_0700"
            untrav_parent.mkdir(mode=0o700)
            os.chmod(untrav_parent, 0o700)
            untrav_dest = untrav_parent / "deploy"
            untrav_dest.mkdir(mode=0o750)
            os.chmod(untrav_dest, 0o2750)
            r_anc = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env={**env_ref, "MEDCARE_INSTALL_DEST": str(untrav_dest), "MEDCARE_SERVICE_USER": other_users[0].pw_name, "MEDCARE_READER_GROUP": ""},
                capture_output=True, text=True,
            )
            self.assertEqual(r_anc.returncode, 2, r_anc.stdout + r_anc.stderr)
            self.assertFalse(sudo_log.exists())

        for bad_mode in (0o2770, 0o0700):
            os.chmod(dest_dir, bad_mode)
            try:
                for check_env in (env_ref, {**env_ref, "MEDCARE_READER_GROUP": other_group_name}):
                    r_mode = subprocess.run(
                        ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                        env=check_env, capture_output=True, text=True,
                    )
                    self.assertEqual(r_mode.returncode, 2, f"mode {oct(bad_mode)}: {r_mode.stdout}{r_mode.stderr}")
                    self.assertFalse(sudo_log.exists())
            finally:
                os.chmod(dest_dir, 0o2750)

        # Unreadable non-0750 leaf dirs (0100 and 0000, O_PATH probe branch) MUST fail closed BEFORE VM config sudo lookup
        for bad_unreadable in (0o0100, 0o0000):
            os.chmod(dest_dir, bad_unreadable)
            os.chmod(vm_cfg, 0o0000)
            try:
                r_unreadable = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env=env_ref, capture_output=True, text=True,
                )
                self.assertEqual(r_unreadable.returncode, 2, f"mode {oct(bad_unreadable)}: {r_unreadable.stdout}{r_unreadable.stderr}")
                self.assertFalse(sudo_log.exists(), f"preflight must reject unreadable {oct(bad_unreadable)} leaf before sudo")
            finally:
                os.chmod(dest_dir, 0o2750)
                os.chmod(vm_cfg, 0o0640)

        # Unsafe routing/records/profile targets MUST fail closed in preflight BEFORE VM config sudo lookup
        saved_rt_pre = rt_f.read_bytes()
        saved_top_rec = (dest_dir / "records.json").read_bytes()
        saved_prof_rec = prof_rec.read_bytes()
        os.chmod(vm_cfg, 0o0000)
        try:
            rt_f.unlink()
            rt_f.symlink_to(self.base / "escaped_pre.json")
            r_rt_sym = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_rt_sym.returncode, 2, r_rt_sym.stdout + r_rt_sym.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject symlink active_profile.json before sudo")

            rt_f.unlink()
            os.mkfifo(rt_f)
            r_rt_fifo = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_rt_fifo.returncode, 2, r_rt_fifo.stdout + r_rt_fifo.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject FIFO active_profile.json before sudo")

            rt_f.unlink()
            rt_f.write_text("{bad json", encoding="utf-8")
            r_rt_badjson = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_rt_badjson.returncode, 2, r_rt_badjson.stdout + r_rt_badjson.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject corrupt active_profile.json before sudo")

            rt_f.write_text(json.dumps({"schema": "medcare.active_profile.v999", "mode": "profile"}), encoding="utf-8")
            r_rt_badschema = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_rt_badschema.returncode, 2, r_rt_badschema.stdout + r_rt_badschema.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject unknown schema in active_profile.json before sudo")

            rt_f.write_bytes(saved_rt_pre)
            top_rec = dest_dir / "records.json"
            top_rec.unlink()
            top_rec.symlink_to(self.base / "escaped_top_rec.json")
            r_top_sym = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_ref, capture_output=True, text=True,
            )
            self.assertEqual(r_top_sym.returncode, 2, r_top_sym.stdout + r_top_sym.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject symlink records.json before sudo")
            top_rec.unlink()
            top_rec.write_bytes(saved_top_rec)

            env_prof_pre = {**env_ref, "MEDCARE_PROFILE": "case-alpha"}
            prof_rec.unlink()
            prof_rec.symlink_to(self.base / "escaped_prof_rec.json")
            r_prec_sym = subprocess.run(
                ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                env=env_prof_pre, capture_output=True, text=True,
            )
            self.assertEqual(r_prec_sym.returncode, 2, r_prec_sym.stdout + r_prec_sym.stderr)
            self.assertFalse(sudo_log.exists(), "preflight must reject symlink profiles/<slug>/records.json before sudo")
            prof_rec.unlink()
            prof_rec.write_bytes(saved_prof_rec)

            # Unreadable-but-searchable profiles/<slug> (O_RDONLY -> EACCES, O_PATH succeeds) MUST still catch POSIX ACL and symlink records.json before sudo
            if hasattr(os, "O_PATH") and hasattr(os, "listxattr"):
                opath_py = bin_shim / "opath_subdir_python"
                opath_py.write_text(
                    f"#!{sys.executable}\n"
                    "import errno, os, sys\n"
                    "_orig_open = os.open\n"
                    "_orig_listxattr = os.listxattr\n"
                    "o_path = getattr(os, 'O_PATH', 0)\n"
                    "def _wrap_open(path, flags, *a, **k):\n"
                    "    if path == 'case-alpha' and not (o_path and (flags & o_path)):\n"
                    "        raise PermissionError(errno.EACCES, 'simulated unreadable subdir')\n"
                    "    return _orig_open(path, flags, *a, **k)\n"
                    "os.open = _wrap_open\n"
                    "if os.environ.get('MEDCARE_TEST_INJECT_OPATH_ACL') == '1':\n"
                    "    def _wrap_xattr(target):\n"
                    "        if isinstance(target, str) and target.startswith('/proc/self/fd/'):\n"
                    "            fd = int(target.rsplit('/', 1)[1])\n"
                    f"            if os.fstat(fd).st_ino == {os.stat(dest_dir / 'profiles' / 'case-alpha').st_ino!r}:\n"
                    "                return ['system.posix_acl_access']\n"
                    "        return _orig_listxattr(target)\n"
                    "    os.listxattr = _wrap_xattr\n"
                    "args = sys.argv[1:]\n"
                    "while args and args[0] == '-B': args = args[1:]\n"
                    "if args and args[0] == '-c':\n"
                    "    code = args[1]\n"
                    "    sys.argv = ['-c'] + args[2:]\n"
                    "    exec(compile(code, '<opath_py>', 'exec'), {'__name__': '__main__'})\n"
                    "else:\n"
                    "    os.execv(sys.executable, [sys.executable] + sys.argv[1:])\n",
                    encoding="utf-8",
                )
                opath_py.chmod(0o755)
                r_opath_acl = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env={**env_prof_pre, "MEDCARE_PYTHON": str(opath_py), "MEDCARE_TEST_INJECT_OPATH_ACL": "1"},
                    capture_output=True, text=True,
                )
                self.assertEqual(r_opath_acl.returncode, 2, r_opath_acl.stdout + r_opath_acl.stderr)
                self.assertIn("POSIX ACL", r_opath_acl.stderr)
                self.assertFalse(sudo_log.exists(), "preflight must reject POSIX ACL on unreadable profiles/<slug> via O_PATH before sudo")

                prof_rec.unlink()
                prof_rec.symlink_to(self.base / "escaped_prof_rec_opath.json")
                r_opath_sym = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env={**env_prof_pre, "MEDCARE_PYTHON": str(opath_py)},
                    capture_output=True, text=True,
                )
                self.assertEqual(r_opath_sym.returncode, 2, r_opath_sym.stdout + r_opath_sym.stderr)
                self.assertIn("symlink or non-regular target file", r_opath_sym.stderr)
                self.assertFalse(sudo_log.exists(), "preflight must reject symlink records.json under unreadable profiles/<slug> via O_PATH before sudo")
                prof_rec.unlink()
                prof_rec.write_bytes(saved_prof_rec)

            prof_dir = dest_dir / "profiles" / "case-alpha"
            prof_backup = dest_dir / "profiles" / ".case-alpha.bak"
            prof_dir.rename(prof_backup)
            try:
                prof_dir.symlink_to(self.base / "escaped_prof_dir")
                r_pdir_sym = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env=env_prof_pre, capture_output=True, text=True,
                )
                self.assertEqual(r_pdir_sym.returncode, 2, r_pdir_sym.stdout + r_pdir_sym.stderr)
                self.assertFalse(sudo_log.exists(), "preflight must reject symlink profiles/<slug> before sudo")
            finally:
                if prof_dir.is_symlink():
                    prof_dir.unlink()
                prof_backup.rename(prof_dir)
        finally:
            if rt_f.exists() or rt_f.is_symlink():
                rt_f.unlink()
            rt_f.write_bytes(saved_rt_pre)
            top_rec = dest_dir / "records.json"
            if top_rec.is_symlink():
                top_rec.unlink()
            if not top_rec.exists():
                top_rec.write_bytes(saved_top_rec)
            if prof_rec.is_symlink():
                prof_rec.unlink()
            if not prof_rec.exists():
                prof_rec.write_bytes(saved_prof_rec)
            os.chmod(vm_cfg, 0o0640)

        # POSIX ACL enumeration failures (ENOENT/EACCES/EPERM/EBADF) MUST fail closed with exit 2 and zero sudo
        if hasattr(os, "listxattr"):
            acl_err_py = bin_shim / "acl_err_python"
            acl_err_py.write_text(
                f"#!{sys.executable}\n"
                "import errno, os, sys\n"
                "err = getattr(errno, os.environ['MEDCARE_TEST_XATTR_ERR'])\n"
                "def _fail_xattr(target):\n"
                "    raise OSError(err, os.strerror(err))\n"
                "os.listxattr = _fail_xattr\n"
                "args = sys.argv[1:]\n"
                "while args and args[0] == '-B': args = args[1:]\n"
                "if args and args[0] == '-c':\n"
                "    code = args[1]\n"
                "    sys.argv = ['-c'] + args[2:]\n"
                "    exec(compile(code, '<acl_err_py>', 'exec'), {'__name__': '__main__'})\n"
                "else:\n"
                "    os.execv(sys.executable, [sys.executable] + sys.argv[1:])\n",
                encoding="utf-8",
            )
            acl_err_py.chmod(0o755)
            for err_name in ("ENOENT", "EACCES", "EPERM", "EBADF"):
                r_acl_err = subprocess.run(
                    ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
                    env={**env_ref, "MEDCARE_PYTHON": str(acl_err_py), "MEDCARE_TEST_XATTR_ERR": err_name},
                    capture_output=True, text=True,
                )
                self.assertEqual(r_acl_err.returncode, 2, f"{err_name}: {r_acl_err.stdout}{r_acl_err.stderr}")
                self.assertIn("failed checking extended attributes", r_acl_err.stderr)
                self.assertFalse(sudo_log.exists(), f"{err_name} must fail closed before sudo")

        # 5. Privileged fallback MUST require real root euid=0, reject unknown service user without writes, and enforce root:svc_gid on new content
        (repo / "records/timeline.md").write_text("# Fresh Commit For Privileged Fallback\n", encoding="utf-8")
        sha_p2 = _git_init_and_commit(repo, "second profile commit")
        subprocess.run(["git", "push", str(bare), "main:refs/heads/main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 5a. Non-root sudo shim MUST fail closed (exit 2) and NOT publish sha_p2
        sudo_shim.write_text(
            f"#!/usr/bin/env bash\necho \"$*\" >> {str(sudo_log)!r}\n"
            "if [[ \"$1\" == \"--\" ]]; then shift; exec \"$@\"; fi\nexit 99\n",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        r_nonroot = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env={**env_ref, "MEDCARE_READER_GROUP": other_group_name}, capture_output=True, text=True,
        )
        self.assertEqual(r_nonroot.returncode, 2, r_nonroot.stdout + r_nonroot.stderr)
        self.assertTrue(sudo_log.exists())
        self.assertEqual(json.loads(prof_rec.read_text(encoding="utf-8"))["commit"], sha_p)

        # 5b. Virtual-root sudo shim: unknown service user fails closed (exit 2, zero writes); valid service user publishes NEW sha_p2 with raw fchown(0, svc_primary_gid)
        cur_svc_primary_gid = pwd.getpwnam(cur_user_name).pw_gid
        chown_log = self.base / "vroot_chown.json"
        sudo_shim.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "def _run_vroot(cmd, log_p):\n"
            "    ci = cmd.index('-c')\n"
            "    code, c_args = cmd[ci + 1], cmd[ci + 2:]\n"
            "    wrap = (\n"
            "        \"import json, os, sys\\n\"\n"
            "        \"lp, code = sys.argv[1], sys.argv[2]; sys.argv = ['-c', *sys.argv[3:]]\\n\"\n"
            "        \"ofstat, ofchown = os.fstat, os.fchown; vown, ev = {}, []\\n\"\n"
            "        \"os.geteuid = lambda: 0\\n\"\n"
            "        \"def vfchown(fd, u, g):\\n\"\n"
            "        \"    st = ofstat(fd); k = (st.st_dev, st.st_ino)\\n\"\n"
            "        \"    cu, cg = vown.get(k, (st.st_uid, st.st_gid))\\n\"\n"
            "        \"    nu, ng = (cu if u < 0 else u), (cg if g < 0 else g)\\n\"\n"
            "        \"    vown[k] = (nu, ng); ev.append({'ino': st.st_ino, 'raw_uid': u, 'raw_gid': g, 'uid': nu, 'gid': ng})\\n\"\n"
            "        \"def vfstat(fd):\\n\"\n"
            "        \"    st = ofstat(fd); k = (st.st_dev, st.st_ino)\\n\"\n"
            "        \"    if k in vown:\\n\"\n"
            "        \"        l = list(st); l[4], l[5] = vown[k]; return os.stat_result(l)\\n\"\n"
            "        \"    return st\\n\"\n"
            "        \"os.fchown, os.fstat = vfchown, vfstat\\n\"\n"
            "        \"try:\\n\"\n"
            "        \"    exec(compile(code, '<vroot>', 'exec'), {'__name__': '__main__'})\\n\"\n"
            "        \"finally:\\n\"\n"
            "        \"    open(lp, 'w', encoding='utf-8').write(json.dumps(ev))\\n\"\n"
            "    )\n"
            "    return subprocess.call([sys.executable, '-c', wrap, log_p, code, *c_args])\n"
            "args = sys.argv[1:]\n"
            "while args and args[0] == '-n': args = args[1:]\n"
            f"if args and args[0] == '--': sys.exit(_run_vroot(args[1:], {str(chown_log)!r}))\n"
            "sys.exit(99)\n",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        def _tree_snapshot(root: Path):
            rst = os.lstat(root)
            entries = [(".", rst.st_mode, rst.st_uid, rst.st_gid, None)]
            for p in sorted(root.rglob("*")):
                st = os.lstat(p)
                body = p.read_bytes() if p.is_file() and not p.is_symlink() else None
                entries.append((str(p.relative_to(root)), st.st_mode, st.st_uid, st.st_gid, body))
            return entries

        pre_state = _tree_snapshot(dest_dir)
        r_nouser = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env={**env_ref, "MEDCARE_SERVICE_USER": "__medcare_no_such_user__", "MEDCARE_READER_GROUP": ""},
            capture_output=True, text=True,
        )
        self.assertEqual(r_nouser.returncode, 2, r_nouser.stdout + r_nouser.stderr)
        self.assertEqual(_tree_snapshot(dest_dir), pre_state)
        self.assertEqual(json.loads(chown_log.read_text(encoding="utf-8")), [])

        r_grp = subprocess.run(
            ["bash", str(ENGINE_ROOT / "scripts/refresh.sh"), str(repo), "org/synth"],
            env={**env_ref, "MEDCARE_READER_GROUP": other_group_name}, capture_output=True, text=True,
        )
        self.assertEqual(r_grp.returncode, 0, r_grp.stdout + r_grp.stderr)
        self.assertEqual(json.loads(prof_rec.read_text(encoding="utf-8"))["commit"], sha_p2)
        self.assertEqual(os.lstat(prof_rec).st_mode & 0o777, 0o640)
        self.assertEqual(os.lstat(rt_f).st_mode & 0o777, 0o640)
        chown_events = json.loads(chown_log.read_text(encoding="utf-8"))
        self.assertTrue(chown_events)
        self.assertTrue(all(e["raw_uid"] == 0 and e["raw_gid"] == cur_svc_primary_gid for e in chown_events))
        self.assertIn(os.lstat(prof_rec).st_ino, {e["ino"] for e in chown_events})
        self.assertIn(os.lstat(rt_f).st_ino, {e["ino"] for e in chown_events})
