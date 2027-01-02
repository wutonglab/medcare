import contextlib, gc, hashlib, io, json, os, shutil, subprocess, tempfile, threading, tomllib, tracemalloc, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from pydicom import Dataset, FileMetaDataset
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
import medcare_engine
from medcare_engine import cli, site_config
from medcare_engine.viewer import ENGINE_ROOT


class ColleagueWorkflowTests(unittest.TestCase):
    def test_end_to_end_new_patient_drop_in_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pdir = base / "patient-alpha"
            botdir = base / "orca-bot-alpha"

            # 1. Colleague runs `medcare init` with `--orca-bot-dir`
            init_res = cli.cmd_init(cli.argparse.Namespace(
                patient_dir=str(pdir), orca_bot_dir=str(botdir), server_name="medcare"
            ))
            self.assertTrue((pdir / "records/timeline.md").is_file())
            self.assertTrue((pdir / "DROP_FILES_HERE.md").is_file())
            self.assertTrue((botdir / "SOUL.md").is_file())
            for sname in cli.BUILTIN_SKILLS:
                self.assertTrue((botdir / "skills" / sname / "SKILL.md").is_file())
                self.assertTrue((botdir / ".devin/skills" / sname / "SKILL.md").is_file())
            self.assertTrue((botdir / ".devin/mcp_config.local.json").is_file())
            self.assertEqual(len(init_res["orca_bot_files"]), 14)

            # 1a. Verify zero-PHI synthetic `medcare demo` and single-command `medcare up` Golden Path
            demo_res = cli.cmd_demo(cli.argparse.Namespace(target_dir=""))
            self.assertEqual(demo_res["status"], "PASS")
            self.assertEqual(demo_res["verified"]["core_tools"], 36)

            up_dir = base / "patient-up-golden"
            up_init = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(up_dir), agent="claude", agent_dir="", server_name="medcare"))
            self.assertEqual(up_init["status"], "READY")
            self.assertTrue((up_dir / ".mcp.json").is_file())
            self.assertEqual(len(up_init["skills_installed"]), 6)

            # 1b. Verify HTML layout & typesetting static audit gate catches SVG defects and passes clean A4 sheets
            bad_html = base / "bad.html"
            bad_html.write_text(
                '<!DOCTYPE html><html><body><div class="sheet">'
                '<svg viewBox="0 0 100 50" height="auto"><text x="10" y="12" font-size="12">A</text>'
                '<text x="10" y="18" font-size="12">B</text></svg></div></body></html>',
                encoding="utf-8",
            )
            from medcare_engine import reconcile
            bad_audit = reconcile.audit_html_layout(bad_html)
            self.assertEqual(bad_audit["verdict"], "FAIL")
            self.assertGreaterEqual(len(bad_audit["violations"]), 3)

            good_html = base / "good.html"
            good_html.write_text(
                '<!DOCTYPE html><html><head><style>body{print-color-adjust:exact;}</style></head>'
                '<body><div class="sheet"><svg viewBox="0 0 100 50" style="width:100%;height:auto;">'
                '<text x="10" y="14" font-size="10">Line1</text><text x="10" y="32" font-size="10">Line2</text>'
                '</svg></div></body></html>',
                encoding="utf-8",
            )
            good_audit = reconcile.audit_html_layout(good_html, zero_layer=True)
            self.assertEqual(good_audit["verdict"], "PASS")

            layered_html = base / "layered.html"
            layered_html.write_text(
                '<!DOCTYPE html><html><head><style>body{print-color-adjust:exact;}</style></head>'
                '<body><div class="paper"><button onclick="alert(1)">Click</button>'
                '<details><summary>More</summary>Hidden</details></div></body></html>',
                encoding="utf-8",
            )
            layered_audit = reconcile.audit_html_layout(layered_html, zero_layer=True)
            self.assertEqual(layered_audit["verdict"], "FAIL")
            self.assertGreaterEqual(len(layered_audit["violations"]), 2)

            # 2. Colleague drops a raw report note into inbox/ and extracts drafts offline
            (pdir / "inbox/clinic-note.txt").write_text(
                "Outpatient note: jaundice for 5 days.\n"
                "总胆红素    142.5↑    μmol/L 3.4-20.5\n",
                encoding="utf-8",
            )
            inb_res = cli.intake_local.extract_inbox(pdir)
            self.assertEqual(inb_res["processed"], 1)
            draft_payload = json.loads(Path(inb_res["items"][0]["draft"]).read_text(encoding="utf-8"))
            self.assertEqual(draft_payload["candidate_lab_rows_count"], 1)

            # 3. Colleague populates lab CSV & drops raw DICOM slices WITHOUT DICOMDIR into raw/Study01/
            (pdir / "records/labs/results.csv").write_text(
                "date,panel,test,unit,result_as_recorded,review,source,locator\n"
                "2026-05-01,生化,总胆红素,μmol/L,18.2,原单核对,slip1,1\n"
                "2026-05-10,生化,总胆红素,μmol/L,142.5↑,原单核对,slip2,1\n"
                "2026-05-15,生化,总胆红素,μmol/L,68.0↑,原单核对,slip3,1\n",
                encoding="utf-8",
            )
            study_dir = pdir / "raw/Study01"
            study_dir.mkdir(parents=True)
            st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
            for idx in range(4):
                d = Dataset()
                d.file_meta = FileMetaDataset()
                d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = CTImageStorage
                d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
                d.PatientID, d.PatientName = "CASE01", "Test^Colleague"
                d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = st_uid, se_uid, ref_uid
                d.StudyDate, d.StudyTime, d.StudyID = "20260510", "090000", "1"
                d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 2, idx + 1
                d.Rows = d.Columns = 16
                d.PixelSpacing = [0.8, 0.8]
                d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
                d.BitsAllocated = d.BitsStored = 16
                d.HighBit, d.PixelRepresentation = 15, 0
                d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 1.0, -1000.0, "HU"
                d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
                d.ImagePositionPatient = [0, 0, float(idx * 2)]
                d.PixelData = bytes([100, 4] * (16 * 16))
                d.save_as(study_dir / f"im_{idx + 1:02d}.dcm", enforce_file_format=True)

            # 4. Colleague runs `medcare prepare --allow-folder-dicom`
            prep_res = cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(pdir), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo=""
            ))
            self.assertTrue(prep_res["imaging"]["indexed"])
            self.assertEqual(prep_res["imaging"]["frames"], 4)
            self.assertTrue(prep_res["records"]["commit"].startswith("local-"))

            # 5. Colleague runs `medcare probe` in Pure VM Mode (36 core tools, 0 plugins)
            probe_res = cli.cmd_probe(cli.argparse.Namespace(
                patient_dir=str(pdir), server_name="medcare", expected_commit=prep_res["records"]["commit"]
            ))
            self.assertEqual(probe_res["core_tools"], 36)
            self.assertEqual(probe_res["tools"], 36)
            self.assertEqual(probe_res["plugins_active"], [])
            self.assertIsNone(probe_res["gpu_plugin"])
            self.assertEqual(probe_res["labs"], 3)
            self.assertEqual(probe_res["tracks"], 1)
            self.assertEqual(probe_res["series"], 1)
            self.assertTrue(probe_res["png"])

            # 5a. Hot-plug optional GPU Plugin -> probe automatically validates 42 tools (36 Core + 6 GPU), then hot-unplug back to 36 VM tools
            cli.plugin_loader.set_workspace_plugin(pdir / "state", "gpu", True)
            probe_gpu = cli.cmd_probe(cli.argparse.Namespace(
                patient_dir=str(pdir), server_name="medcare", expected_commit=prep_res["records"]["commit"]
            ))
            self.assertEqual(probe_gpu["tools"], 42)
            self.assertEqual(len(probe_gpu["plugins_active"]), 6)
            self.assertTrue(probe_gpu["gpu_plugin"]["ok"])
            cli.plugin_loader.set_workspace_plugin(pdir / "state", "gpu", False)
            probe_vm_again = cli.cmd_probe(cli.argparse.Namespace(
                patient_dir=str(pdir), server_name="medcare", expected_commit=prep_res["records"]["commit"]
            ))
            self.assertEqual(probe_vm_again["tools"], 36)
            self.assertEqual(probe_vm_again["plugins_active"], [])

            # 5b. Colleague appends a batch CSV via `medcare add-labs` (deduplicates existing + adds new)
            batch = base / "batch.csv"
            batch.write_text(
                "date,panel,test,unit,result_as_recorded,ref_range,review,source\n"
                "2026-05-15,生化,总胆红素,μmol/L,68.0↑,,原单核对,slip3\n"
                "2026-05-18,生化,总胆红素,μmol/L,35.0↑,3.4-20.5,原单核对,slip4\n",
                encoding="utf-8",
            )
            merge_res = cli.cmd_add_labs(cli.argparse.Namespace(patient_dir=str(pdir), from_csv=str(batch)))
            self.assertEqual(merge_res["added"], 1)
            self.assertEqual(merge_res["skipped_exact_duplicates"], 1)
            self.assertEqual(merge_res["total_rows"], 4)

            # 5c. Build Zero-Layer Paper templates (`build-papers`) & test `check6` body tamper + claim mismatch interception
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(pdir), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo=""
            ))
            from medcare_engine import family, ward
            snap_commit, snap_files = ward._load_case_files(pdir)
            rdir = base / "paper-reports"
            bp = family.build_zero_layer_papers(
                snap_files, snap_commit, rdir, age=70.0, sex="F", state_dir=pdir / "state"
            )
            self.assertEqual(bp["zero_layer_layout_verdict"], "PASS")
            c6_ok = reconcile.check6_report_manifests(
                rdir, expected_commit=snap_commit, expected_engine_head=reconcile.engine_git_head(),
                files=snap_files, age=70.0, sex="F", state_dir=pdir / "state",
            )
            self.assertEqual(c6_ok["verdict"], "PASS")
            self.assertGreaterEqual(c6_ok["total_claims_verified"], 8)

            # Tamper 1 digit OR insert an untagged wild number in strict lab table -> check6 MUST FAIL!
            p02_path = Path(bp["clinician_paper_html"])
            orig_p02 = p02_path.read_text(encoding="utf-8")
            p02_path.write_text(orig_p02.replace('data-mc-val="142.5"', 'data-mc-val="999.9"', 1), encoding="utf-8")
            c6_tamper = reconcile.check6_report_manifests(
                rdir, expected_commit=snap_commit, expected_engine_head=reconcile.engine_git_head(),
                files=snap_files, age=70.0, sex="F", state_dir=pdir / "state",
            )
            self.assertEqual(c6_tamper["verdict"], "FAIL")
            self.assertTrue(any("body_sha256" in v for v in c6_tamper["violations"]))
            self.assertTrue(any("claim mismatch" in v for v in c6_tamper["violations"]))

            # Strip data-mc-claim from a numeric cell -> strict lab table guard catches untagged number!
            untagged = orig_p02.replace('data-mc-claim="lab:tbil:2026-05-01" data-mc-val="18.2" data-mc-src="records/labs/results.csv#row2"', "", 1)
            p02_path.write_text(untagged, encoding="utf-8")
            c6_untagged = reconcile.check6_report_manifests(
                rdir, expected_commit=snap_commit, expected_engine_head=reconcile.engine_git_head(),
                files=snap_files, age=70.0, sex="F", state_dir=pdir / "state",
            )
            self.assertEqual(c6_untagged["verdict"], "FAIL")
            self.assertTrue(any("unverified numeric cell" in v for v in c6_untagged["violations"]))
            p02_path.write_text(orig_p02, encoding="utf-8")

            # 6. Verify Codex TOML config generation
            toml_str = site_config.to_codex_toml(site_config.local_client(pdir))
            self.assertIn("[mcp_servers.medcare]", toml_str)

            # 7. Verify longitudinal trend plotting if matplotlib is available
            try:
                import matplotlib  # noqa: F401
            except ImportError:
                return
            from medcare_engine import plotter
            chart = plotter.plot_labs(pdir, ["总胆红素"], pdir / "state/trends.png")
            with Image.open(io.BytesIO(chart.read_bytes())) as im:
                self.assertEqual(im.format, "PNG")

    def test_v2_version_alignment_and_repo_skill_mirror_parity(self):
        self.assertEqual(medcare_engine.__version__, "2.2.0")
        ver_buf = io.StringIO()
        with contextlib.redirect_stdout(ver_buf), self.assertRaises(SystemExit) as cm_ver:
            cli.main(["--version"])
        self.assertEqual(cm_ver.exception.code, 0)
        self.assertEqual(ver_buf.getvalue().strip(), "medcare 2.2.0")

        pyproj = tomllib.loads((ENGINE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproj["project"]["version"], "2.2.0")
        self.assertEqual(json.loads((ENGINE_ROOT / "plugins/gpu/plugin.json").read_text(encoding="utf-8"))["version"], "2.2.0")
        self.assertEqual(json.loads((ENGINE_ROOT / "plugins/browser/plugin.json").read_text(encoding="utf-8"))["version"], "2.2.0")
        cff_txt = (ENGINE_ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertIn('version: "2.2.0"', cff_txt)
        self.assertIn('date-released: "2027-01-03"', cff_txt)
        self.assertIn("## [2.2.0] - 2027-01-03", (ENGINE_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))

        wf_path = ENGINE_ROOT / ".github/workflows/release-container.yml"
        self.assertTrue(wf_path.is_file())
        wf_txt = wf_path.read_text(encoding="utf-8")
        for req_tok in (
            "actions/checkout@v4",
            "docker/setup-buildx-action@v3",
            "docker/login-action@v3",
            "docker/build-push-action@v6",
            "target: core",
            "target: all-in-one",
            "org.opencontainers.image.licenses=Apache-2.0",
        ):
            self.assertIn(req_tok, wf_txt)
        in_run_block = False
        run_indent = 0
        for ln in wf_txt.splitlines():
            stripped = ln.lstrip(" ")
            indent = len(ln) - len(stripped)
            if in_run_block:
                if stripped and indent <= run_indent:
                    in_run_block = False
                else:
                    self.assertNotIn("${{", ln, f"unsafe expression interpolation inside run block: {ln}")
            if not in_run_block and stripped.startswith("run:"):
                in_run_block = True
                run_indent = indent
                after_run = stripped[len("run:"):].strip()
                if after_run not in ("|", ">", "|-", ">-"):
                    self.assertNotIn("${{", after_run)
                    in_run_block = False

        tpl_names = sorted(p.parent.name for p in (ENGINE_ROOT / "templates/skills").glob("*/SKILL.md"))
        dev_names = sorted(p.parent.name for p in (ENGINE_ROOT / ".devin/skills").glob("*/SKILL.md"))
        self.assertEqual(tpl_names, sorted(cli.BUILTIN_SKILLS))
        self.assertEqual(dev_names, tpl_names)
        for sname in tpl_names:
            self.assertEqual(
                (ENGINE_ROOT / "templates/skills" / sname / "SKILL.md").read_bytes(),
                (ENGINE_ROOT / ".devin/skills" / sname / "SKILL.md").read_bytes(),
            )

    def test_up_installs_all_five_skills_for_all_clis_and_rejects_symlinks(self):
        expected_layout = {
            "devin": ([".devin/skills"], ".devin/mcp_config.local.json"),
            "claude": ([".claude/skills"], ".mcp.json"),
            "cursor": ([".cursor/skills"], ".cursor/mcp.json"),
            "codex": ([".codex/skills"], ".codex/config.toml"),
            "orca": (["orca-bot/skills", "orca-bot/.devin/skills"], "orca-bot/.devin/mcp_config.local.json"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for agent, (skill_roots, mcp_rel) in expected_layout.items():
                cdir = base / f"case-{agent}"
                res = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(cdir), agent=agent, agent_dir="", server_name="medcare"))
                self.assertEqual(res["status"], "READY")
                mcp_path = cdir / mcp_rel
                self.assertTrue(mcp_path.is_file())
                self.assertEqual(mcp_path.stat().st_mode & 0o777, 0o600)
                if agent == "codex":
                    self.assertFalse((cdir / ".agents/skills").exists())
                    self.assertIn("medcare", tomllib.loads(mcp_path.read_text(encoding="utf-8"))["mcp_servers"])
                self.assertEqual(len(res["skills_installed"]), 6 * len(skill_roots))
                for sroot in skill_roots:
                    for sname in cli.BUILTIN_SKILLS:
                        sf = cdir / sroot / sname / "SKILL.md"
                        self.assertTrue(sf.is_file() and not sf.is_symlink())
                        self.assertEqual(sf.read_bytes(), (ENGINE_ROOT / "templates/skills" / sname / "SKILL.md").read_bytes())

            none_res = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(base / "case-none"), agent="none", agent_dir="", server_name="medcare"))
            self.assertEqual(none_res["skills_installed"], [])

            victim_dir = base / "outside-dir"
            victim_dir.mkdir(mode=0o700)
            victim_file = base / "victim.txt"
            victim_file.write_text("UNTOUCHED", encoding="utf-8")
            dangling_target = base / "must-not-exist.md"

            # 1) Symlinked skill root / skill subdir
            sym_dir_case = base / "sym-dir-case"
            (sym_dir_case / ".claude").mkdir(parents=True)
            (sym_dir_case / ".claude/skills").symlink_to(victim_dir)
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(sym_dir_case), agent="claude", agent_dir="", server_name="medcare"))
            self.assertEqual(list(victim_dir.iterdir()), [])

            # 2) Live symlink at target SKILL.md
            sym_live_case = base / "sym-live-case"
            (sym_live_case / ".devin/skills/medcare-autopilot").mkdir(parents=True)
            (sym_live_case / ".devin/skills/medcare-autopilot/SKILL.md").symlink_to(victim_file)
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(sym_live_case), agent="devin", agent_dir="", server_name="medcare"))
            self.assertEqual(victim_file.read_text(encoding="utf-8"), "UNTOUCHED")

            # 3) Dangling symlink at target SKILL.md + Orca scaffold symlink + symlinked agent_dir
            sym_dangling_case = base / "sym-dangling-case"
            (sym_dangling_case / ".codex/skills/medcare-pack-ops").mkdir(parents=True)
            (sym_dangling_case / ".codex/skills/medcare-pack-ops/SKILL.md").symlink_to(dangling_target)
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(sym_dangling_case), agent="codex", agent_dir="", server_name="medcare"))
            self.assertFalse(dangling_target.exists())

            sym_orca_case = base / "sym-orca-case"
            (sym_orca_case / "orca-bot").mkdir(parents=True)
            (sym_orca_case / "orca-bot/skills").symlink_to(victim_dir)
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(sym_orca_case), agent="orca", agent_dir="", server_name="medcare"))

            sym_agent_root = base / "sym-agent-root"
            sym_agent_root.symlink_to(victim_dir)
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(base / "clean-case"), agent="cursor", agent_dir=str(sym_agent_root), server_name="medcare"))

    def test_pinned_root_fd_orca_rebind_codex_merge_and_inbox_skipped(self):
        def _tree_digests(root: Path) -> dict[str, str]:
            return {
                p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(root.rglob("*")) if p.is_file()
            }

        # 1a) REAL unstubbed cmd_up: swapping the PATIENT ROOT directory itself during intake/index MUST fail closed & leave other_case untouched!
        with tempfile.TemporaryDirectory() as rtmp:
            rbase = Path(rtmp)
            case_orig = rbase / "case-orig"
            case_other = rbase / "case-other"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(case_orig), orca_bot_dir="", server_name="medcare"))
            (case_orig / "inbox/orig.txt").write_text("AST  55  U/L 0-40\n", encoding="utf-8")
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(case_other), orca_bot_dir="", server_name="medcare"))
            (case_other / "records/timeline.md").write_text("# Other Patient Untouched\n", encoding="utf-8")
            (case_other / "inbox/other.txt").write_text("DO NOT EXTRACT\n", encoding="utf-8")
            other_before = _tree_digests(case_other)

            orig_extract = cli.intake_local.extract_inbox

            def _swap_patient_root_during_intake(*a, **kw):
                res_e = orig_extract(*a, **kw)
                os.rename(case_orig, rbase / "case-orig-displaced")
                os.rename(case_other, case_orig)
                return res_e

            with patch.object(cli.intake_local, "extract_inbox", side_effect=_swap_patient_root_during_intake):
                with self.assertRaises(ValueError):
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_orig), agent="claude", agent_dir="", server_name="medcare"))
            self.assertEqual(_tree_digests(case_orig), other_before)

            # Also verify child MCP server in REAL probe rejects a patient root swap occurring right before stdio spawn!
            os.rename(case_orig, case_other)
            os.rename(rbase / "case-orig-displaced", case_orig)
            orig_probe_fn = cli.probe.probe

            async def _swap_before_mcp_spawn(*pa, **pkw):
                os.rename(case_orig, rbase / "case-orig-displaced-2")
                os.rename(case_other, case_orig)
                return await orig_probe_fn(*pa, **pkw)

            with patch.object(cli.probe, "probe", side_effect=_swap_before_mcp_spawn):
                with self.assertRaises(RuntimeError) as cm_prb:
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_orig), agent="claude", agent_dir="", server_name="medcare"))
            self.assertIn("patient workspace root identity changed", str(cm_prb.exception))
            self.assertEqual(_tree_digests(case_orig), other_before)

            # 1a-ii) Mid-snapshot write-phase AND mid-DICOM-index write-phase root replacement MUST fail closed without touching case_other!
            os.rename(case_orig, case_other)
            os.rename(rbase / "case-orig-displaced-2", case_orig)
            raw_ct = case_orig / "raw/CT01"
            raw_ct.mkdir(parents=True, exist_ok=True)
            st_u, se_u, rf_u = generate_uid(), generate_uid(), generate_uid()
            for idx_s in range(2):
                ds = Dataset()
                ds.file_meta = FileMetaDataset()
                ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                ds.SOPClassUID = ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
                ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
                ds.PatientID, ds.PatientName = "ORIG_PT", "Orig^Case"
                ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.FrameOfReferenceUID = st_u, se_u, rf_u
                ds.StudyDate, ds.StudyTime, ds.StudyID = "20261201", "090000", "1"
                ds.Modality, ds.SeriesNumber, ds.InstanceNumber = "CT", 1, idx_s + 1
                ds.Rows = ds.Columns = 8
                ds.PixelSpacing = [1.0, 1.0]
                ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
                ds.BitsAllocated = ds.BitsStored = 16
                ds.HighBit, ds.PixelRepresentation = 15, 0
                ds.RescaleSlope, ds.RescaleIntercept, ds.RescaleType = 1.0, -1000.0, "HU"
                ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
                ds.ImagePositionPatient = [0, 0, float(idx_s * 2)]
                ds.PixelData = bytes([100, 4] * 64)
                ds.save_as(raw_ct / f"im_{idx_s + 1:02d}.dcm", enforce_file_format=True)

            orig_docs_fd = cli.sync._docs_from_dir_fd

            def _swap_mid_snapshot_write(pfd):
                blobs = orig_docs_fd(pfd)
                os.rename(case_orig, rbase / "case-orig-displaced-snap")
                os.rename(case_other, case_orig)
                return blobs

            with patch.object(cli.sync, "_docs_from_dir_fd", side_effect=_swap_mid_snapshot_write):
                with self.assertRaises(ValueError):
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_orig), agent="none", agent_dir="", server_name="medcare"))
            self.assertEqual(_tree_digests(case_orig), other_before)

            os.rename(case_orig, case_other)
            os.rename(rbase / "case-orig-displaced-snap", case_orig)
            orig_read_rel_dcm = cli.viewer.pipeline._read_rel_bytes_at_fd
            swapped_once = False

            def _swap_mid_dicom_index(bfd, rpath):
                nonlocal swapped_once
                blob = orig_read_rel_dcm(bfd, rpath)
                if not swapped_once and rpath.endswith("im_02.dcm"):
                    swapped_once = True
                    os.rename(case_orig, rbase / "case-orig-displaced-idx")
                    os.rename(case_other, case_orig)
                return blob

            with patch.object(cli.viewer.pipeline, "_read_rel_bytes_at_fd", side_effect=_swap_mid_dicom_index):
                with self.assertRaises(ValueError):
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_orig), agent="none", agent_dir="", server_name="medcare"))
            self.assertEqual(_tree_digests(case_orig), other_before)

        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "cmd_probe", return_value={"core_tools": 36, "tools": 36}):
            base = Path(tmp)
            victim = base / "victim"
            victim.mkdir(mode=0o700)

            # 1b) Pinned agent root_fd + world-writable rejection
            agent_ws = base / "mutable-agent-ws"
            agent_ws.mkdir(mode=0o700)
            moved_ws = base / "moved-real-ws"
            orig_install = cli._install_agent_skills_at_fd

            def _swap_during_provision(tfd, tdir, ag):
                res_s = orig_install(tfd, tdir, ag)
                os.rename(agent_ws, moved_ws)
                agent_ws.symlink_to(victim)
                return res_s

            with patch.object(cli, "_install_agent_skills_at_fd", side_effect=_swap_during_provision):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(base / "case-pin"), agent="cursor", agent_dir=str(agent_ws), server_name="medcare"))
            self.assertEqual(list(victim.iterdir()), [])
            self.assertTrue((moved_ws / ".cursor/mcp.json").is_file())

            ww_dir = base / "world-writable"
            ww_dir.mkdir(mode=0o700)
            os.chmod(ww_dir, 0o777)
            try:
                with self.assertRaises(PermissionError):
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(ww_dir), agent="none", agent_dir="", server_name="medcare"))
            finally:
                os.chmod(ww_dir, 0o700)

            # 2) Cross-case guard across ALL MedCare server names (JSON + Codex + Orca), custom skill preservation & concurrent flock safety
            shared_orca = base / "shared-orca"
            case1, case2 = base / "orca-c1", base / "orca-c2"
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case1), agent="orca", agent_dir=str(shared_orca), server_name="medcare"))
            mcp_f = shared_orca / ".devin/mcp_config.local.json"
            doc1 = json.loads(mcp_f.read_text(encoding="utf-8"))
            doc1["customSetting"] = True
            doc1["mcpServers"]["other_srv"] = {"command": "echo", "args": ["ok"]}
            mcp_f.write_text(json.dumps(doc1), encoding="utf-8")
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case1), agent="orca", agent_dir=str(shared_orca), server_name="medcare"))
            merged_orca = json.loads(mcp_f.read_text(encoding="utf-8"))
            self.assertTrue(merged_orca["customSetting"])
            self.assertIn("other_srv", merged_orca["mcpServers"])

            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case2), agent="orca", agent_dir=str(shared_orca), server_name="medcare_alt"))
            self.assertIn(str(case1.resolve()), (shared_orca / "SOUL.md").read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(mcp_f.read_text(encoding="utf-8"))["mcpServers"]["medcare"]["env"]["MEDCARE_PATIENT_DIR"],
                str(case1.resolve()),
            )

            ide_claude = base / "shared-claude-ide"
            (ide_claude / ".claude/skills/user-custom").mkdir(parents=True, mode=0o700)
            (ide_claude / ".claude/skills/user-custom/SKILL.md").write_text("custom", encoding="utf-8")
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case1), agent="claude", agent_dir=str(ide_claude), server_name="medcare_a"))
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case2), agent="claude", agent_dir=str(ide_claude), server_name="medcare_b"))
            self.assertEqual((ide_claude / ".claude/skills/user-custom/SKILL.md").read_text(encoding="utf-8"), "custom")
            self.assertEqual(set(json.loads((ide_claude / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]), {"medcare_a"})

            # Same-repo multi-profile cross-patient refusal (same server name, different server name, and legacy missing-profile entry)
            mp_repo = base / "mp-repo"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(mp_repo), orca_bot_dir="", server_name="medcare"))
            cli.profiles.init_profile(mp_repo, "case-alpha", name="Alpha", sex="M", birth_year=1960, root=".", set_default=True)
            cli.profiles.init_profile(mp_repo, "case-beta", name="Beta", sex="F", birth_year=1964)
            mp_ide = base / "mp-ide"
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="claude", agent_dir=str(mp_ide), server_name="medcare", profile="case-alpha"))
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="claude", agent_dir=str(mp_ide), server_name="medcare", profile="case-alpha"))
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="claude", agent_dir=str(mp_ide), server_name="medcare", profile="case-beta"))
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="claude", agent_dir=str(mp_ide), server_name="medcare_beta", profile="case-beta"))
            mp_orca = base / "mp-orca"
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="orca", agent_dir=str(mp_orca), server_name="medcare", profile="case-alpha"))
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="orca", agent_dir=str(mp_orca), server_name="medcare", profile="case-beta"))
            leg_ide = base / "leg-ide"
            leg_ide.mkdir(mode=0o700)
            (leg_ide / ".mcp.json").write_text(json.dumps({
                "mcpServers": {"medcare": {"command": "python3", "args": ["-m", "medcare_engine.server"], "env": {"MEDCARE_PATIENT_DIR": str(mp_repo.resolve())}}}
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mp_repo), agent="claude", agent_dir=str(leg_ide), server_name="medcare", profile="case-beta"))

            # Concurrent Orca provisioning race: flock(LOCK_EX) guarantees 1 winner, 1 ValueError, and zero SOUL/MCP split-brain!
            race_orca = base / "race-orca"
            race_orca.mkdir(mode=0o700)
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(case2), orca_bot_dir="", server_name="medcare"))
            barrier = threading.Barrier(2, timeout=10)
            outcomes: list[str] = []

            def _race_worker(cdir: Path, sname: str) -> None:
                barrier.wait()
                try:
                    with cli._pinned_dir_nofollow(race_orca, mode=0o700) as (bd, bfd):
                        cli._provision_orca_scaffold_at_fd(bfd, bd, cdir.resolve(), server_name=sname)
                    outcomes.append(f"ok:{cdir.name}")
                except ValueError:
                    outcomes.append(f"rejected:{cdir.name}")

            t1 = threading.Thread(target=_race_worker, args=(case1, "medcare_1"))
            t2 = threading.Thread(target=_race_worker, args=(case2, "medcare_2"))
            t1.start(); t2.start(); t1.join(10); t2.join(10)
            self.assertEqual(sum(x.startswith("ok:") for x in outcomes), 1)
            self.assertEqual(sum(x.startswith("rejected:") for x in outcomes), 1)
            winner_dir = str((case1 if "ok:orca-c1" in outcomes else case2).resolve())
            self.assertIn(winner_dir, (race_orca / "SOUL.md").read_text(encoding="utf-8"))
            race_servers = json.loads((race_orca / ".devin/mcp_config.local.json").read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual([v["env"]["MEDCARE_PATIENT_DIR"] for v in race_servers.values()], [winner_dir])

            # 3) Codex .codex/config.toml refresh preserves operator enabled=false, disabled_tools, per-tool [mcp_servers.medcare.tools.*], custom env & comments
            codex_ws = base / "codex-case"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(codex_ws), orca_bot_dir="", server_name="medcare"))
            (codex_ws / ".codex").mkdir(parents=True, mode=0o700)
            (codex_ws / ".codex/config.toml").write_text(
                '# user codex config\nmodel = "gpt-5-codex"\napproval_policy = "never"\n\n'
                '[features]\nunified_exec = true\n\n[mcp_servers.other]\ncommand = "true"\nargs = []\n\n'
                '[mcp_servers.medcare]\n# operator safety lock\nenabled = false\ndisabled_tools = ["export_dicom_seg"]\n'
                'startup_timeout_sec = 45\ncommand = "/stale/python"\nargs = ["-m", "stale"]\n\n'
                f'[mcp_servers.medcare.env]\n# custom operator env\nCUSTOM_OP = "keep"\nMEDCARE_PATIENT_DIR = {json.dumps(str(codex_ws.resolve()))}\n\n'
                '[mcp_servers.medcare.tools.patient_files]\n# per-tool approval override\napproval_mode = "approve"\n',
                encoding="utf-8",
            )
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(codex_ws), agent="codex", agent_dir="", server_name="medcare"))
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(codex_ws), agent="codex", agent_dir="", server_name="medcare"))
            raw_toml = (codex_ws / ".codex/config.toml").read_text(encoding="utf-8")
            parsed_toml = tomllib.loads(raw_toml)
            for cmt in ("# user codex config", "# operator safety lock", "# custom operator env", "# per-tool approval override"):
                self.assertIn(cmt, raw_toml)
            self.assertEqual(parsed_toml["model"], "gpt-5-codex")
            self.assertTrue(parsed_toml["features"]["unified_exec"])
            self.assertEqual(parsed_toml["mcp_servers"]["other"]["command"], "true")
            mc_srv = parsed_toml["mcp_servers"]["medcare"]
            self.assertFalse(mc_srv["enabled"])
            self.assertEqual(mc_srv["disabled_tools"], ["export_dicom_seg"])
            self.assertEqual(mc_srv["startup_timeout_sec"], 45)
            self.assertNotEqual(mc_srv["command"], "/stale/python")
            self.assertEqual(mc_srv["env"]["CUSTOM_OP"], "keep")
            self.assertEqual(mc_srv["env"]["MEDCARE_PATIENT_DIR"], str(codex_ws.resolve()))
            self.assertEqual(mc_srv["tools"]["patient_files"]["approval_mode"], "approve")
            if shutil.which("codex"):
                ch = base / "codex-home"
                ch.mkdir(mode=0o700)
                (ch / "config.toml").write_text(f'[projects.{json.dumps(str(codex_ws.resolve()))}]\ntrust_level = "trusted"\n', encoding="utf-8")
                disc = subprocess.run(["codex", "mcp", "list", "--json"], cwd=codex_ws, env={**os.environ, "CODEX_HOME": str(ch)}, capture_output=True, text=True, timeout=20, check=True)
                by_name = {s["name"]: s for s in json.loads(disc.stdout)}
                self.assertEqual(set(by_name), {"medcare", "other"})
                self.assertFalse(by_name["medcare"]["enabled"])
            with self.assertRaises(ValueError):
                cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case2), agent="codex", agent_dir=str(codex_ws), server_name="medcare_second"))

            # 4) Nested-only inbox scan + scanned/blank image-only PDF skip + missing OCR/PDF backend skip
            nested_ws = base / "nested-inbox-case"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(nested_ws), orca_bot_dir="", server_name="medcare"))
            (nested_ws / "inbox/2026-12/sub").mkdir(parents=True)
            (nested_ws / "inbox/2026-12/sub/note.txt").write_text("ALT  42  U/L 0-40\n", encoding="utf-8")
            up_nested = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(nested_ws), agent="none", agent_dir="", server_name="medcare"))
            self.assertEqual(up_nested["intake_status"], "EXTRACTED")
            self.assertEqual(up_nested["inbox_extracted"], 1)
            self.assertEqual(up_nested["inbox_skipped"], 0)

            if shutil.which("pdftotext"):
                scan_pdf_ws = base / "scanned-pdf-case"
                cli.cmd_init(cli.argparse.Namespace(patient_dir=str(scan_pdf_ws), orca_bot_dir="", server_name="medcare"))
                pdf_buf = io.BytesIO()
                Image.new("RGB", (64, 64), (255, 255, 255)).save(pdf_buf, format="PDF")
                (scan_pdf_ws / "inbox/scanned_only.pdf").write_bytes(pdf_buf.getvalue())
                up_scan = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(scan_pdf_ws), agent="none", agent_dir="", server_name="medcare"))
                self.assertEqual(up_scan["intake_status"], "PARTIAL_SKIPPED")
                self.assertEqual(up_scan["inbox_extracted"], 0)
                self.assertEqual(up_scan["inbox_skipped"], 1)
                self.assertIn("pdf_no_embedded_text_layer_needs_ocr", up_scan["inbox_skipped_files"][0]["reason"])

            skip_ws = base / "skip-case"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(skip_ws), orca_bot_dir="", server_name="medcare"))
            (skip_ws / "inbox/note.txt").write_text("ALT  42  U/L 0-40\n", encoding="utf-8")
            (skip_ws / "inbox/slip.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (skip_ws / "inbox/report.pdf").write_bytes(b"%PDF-1.4\n")
            with patch("medcare_engine.intake_local._load_rapidocr", return_value=None), \
                 patch("medcare_engine.intake_local.shutil.which", return_value=None):
                up_sk = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(skip_ws), agent="none", agent_dir="", server_name="medcare"))
            self.assertEqual(up_sk["status"], "READY")
            self.assertEqual(up_sk["intake_status"], "PARTIAL_SKIPPED")
            self.assertEqual(up_sk["inbox_extracted"], 1)
            self.assertEqual(up_sk["inbox_skipped"], 2)
            self.assertEqual([x["file"] for x in up_sk["inbox_skipped_files"]], ["report.pdf", "slip.png"])
            self.assertIn("intake_warning", up_sk)

            # 5) Verify raw_fd in-memory DICOMDIR disc indexing through cmd_up
            dd_ws = base / "dicomdir-case"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(dd_ws), orca_bot_dir="", server_name="medcare"))
            fs = FileSet()
            dd_st, dd_se = generate_uid(), generate_uid()
            for idx_f in range(2):
                d = Dataset()
                d.file_meta = FileMetaDataset()
                d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                d.SOPClassUID = CTImageStorage
                d.SOPInstanceUID = generate_uid()
                d.PatientID, d.PatientName = "DD_PT", "Disc^Patient"
                d.StudyInstanceUID, d.SeriesInstanceUID = dd_st, dd_se
                d.StudyDate, d.StudyTime, d.StudyID = "20261201", "100000", "1"
                d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 1, idx_f + 1
                d.Rows = d.Columns = 4
                d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
                d.BitsAllocated = d.BitsStored = 16
                d.HighBit, d.PixelRepresentation = 15, 0
                d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
                d.ImagePositionPatient = [0, 0, float(idx_f)]
                d.PixelData = bytes(32)
                fs.add(d)
            fs.write(dd_ws / "raw/CD01")
            up_dd = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(dd_ws), agent="none", agent_dir="", server_name="medcare"))
            self.assertTrue(up_dd["imaging"]["indexed"])
            self.assertEqual(up_dd["imaging"]["frames"], 2)

            # 6) Bounded O(1-slice) memory & zero open-FD leak on multi-slice 16-bit CT (>16 MiB volume)
            mem_ws = base / "bounded-mem-ct"
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(mem_ws), orca_bot_dir="", server_name="medcare"))
            ct32_dir = mem_ws / "raw/CT32"
            ct32_dir.mkdir(parents=True)
            m_st, m_se, m_rf = generate_uid(), generate_uid(), generate_uid()
            slice_payload = bytes([120, 4] * (512 * 512))  # 512 KiB per slice -> >16 MiB across 32 slices
            for idx_m in range(32):
                dm = Dataset()
                dm.file_meta = FileMetaDataset()
                dm.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                dm.SOPClassUID = dm.file_meta.MediaStorageSOPClassUID = CTImageStorage
                dm.SOPInstanceUID = dm.file_meta.MediaStorageSOPInstanceUID = generate_uid()
                dm.PatientID, dm.PatientName = "MEM_PT", "Bounded^CT"
                dm.StudyInstanceUID, dm.SeriesInstanceUID, dm.FrameOfReferenceUID = m_st, m_se, m_rf
                dm.StudyDate, dm.StudyTime, dm.StudyID = "20261201", "110000", "1"
                dm.Modality, dm.SeriesNumber, dm.InstanceNumber = "CT", 1, idx_m + 1
                dm.Rows = dm.Columns = 512
                dm.PixelSpacing = [0.7, 0.7]
                dm.SamplesPerPixel, dm.PhotometricInterpretation = 1, "MONOCHROME2"
                dm.BitsAllocated = dm.BitsStored = 16
                dm.HighBit, dm.PixelRepresentation = 15, 0
                dm.RescaleSlope, dm.RescaleIntercept, dm.RescaleType = 1.0, -1000.0, "HU"
                dm.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
                dm.ImagePositionPatient = [0, 0, float(idx_m * 1.5)]
                dm.PixelData = slice_payload
                dm.save_as(ct32_dir / f"im_{idx_m + 1:03d}.dcm", enforce_file_format=True)
            del slice_payload
            gc.collect()

            has_proc_fd = Path("/proc/self/fd").is_dir()
            raw_root_p = mem_ws / "raw"
            rfd = os.open(str(raw_root_p), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                fds_pre_scan = set(os.listdir("/proc/self/fd")) if has_proc_fd else set()
                tracemalloc.start()
                try:
                    tracemalloc.reset_peak()
                    scan_res = cli.viewer.pipeline.scan(raw_root_p, allow_unindexed=True, raw_fd=rfd)
                    _, peak_alloc = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                fds_post_scan = set(os.listdir("/proc/self/fd")) if has_proc_fd else set()
            finally:
                os.close(rfd)
            self.assertEqual(scan_res["summary"]["frames"], 32)
            self.assertGreater(scan_res["summary"]["bytes"], 16 * 1024 * 1024)
            self.assertLess(peak_alloc, 5 * 1024 * 1024)
            if has_proc_fd:
                self.assertEqual(fds_post_scan, fds_pre_scan)
                fds_pre_up = set(os.listdir("/proc/self/fd"))
                up_mem = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(mem_ws), agent="claude", agent_dir="", server_name="medcare"))
                fds_post_up = set(os.listdir("/proc/self/fd"))
                self.assertEqual(up_mem["imaging"]["frames"], 32)
                self.assertEqual(fds_post_up, fds_pre_up)
