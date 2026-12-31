import copy, hashlib, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import checker, cli, family, packs, planner, plugin_loader, reconcile, site_config, ward
from medcare_engine.viewer import ENGINE_ROOT


def _write_synthetic_ct_series(study_dir: Path, n_slices: int = 4) -> None:
    study_dir.mkdir(parents=True, exist_ok=True)
    st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
    for idx in range(n_slices):
        d = Dataset()
        d.file_meta = FileMetaDataset()
        d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = CTImageStorage
        d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        d.PatientID, d.PatientName = "SYNTH01", "Synthetic^Case"
        d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = st_uid, se_uid, ref_uid
        d.StudyDate, d.StudyTime, d.StudyID = "20260210", "090000", "1"
        d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 2, idx + 1
        d.Rows = d.Columns = 16
        d.PixelSpacing = [0.8, 0.8]
        d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
        d.BitsAllocated = d.BitsStored = 16
        d.HighBit, d.PixelRepresentation = 15, 0
        d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 1.0, -1000.0, "HU"
        d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        d.ImagePositionPatient = [0.0, 0.0, float(idx * 2.0)]
        d.PixelData = bytes([120, 4] * (16 * 16))
        d.save_as(study_dir / f"slice_{idx + 1:02d}.dcm", enforce_file_format=True)


def _provision_golden_workspace(ws: Path) -> Path:
    cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws), orca_bot_dir="", server_name="medcare"))
    with cli._pinned_dir_nofollow(ws, mode=0o700, forbid_inside_engine=True) as (pdir, pfd):
        cli._install_agent_skills_at_fd(pfd, pdir, "devin")
        cfg = site_config.local_client(pdir, python_executable=sys.executable, server_name="medcare")
        mcp_b = site_config.merge_json_mcp_config(None, cfg, server_name="medcare", expected_patient_dir=pdir)
        cli._atomic_write_at_fd(pfd, pdir, ".devin/mcp_config.local.json", mcp_b, mode=0o600, dir_mode=0o700)

    (ws / "inbox/clinic-slip.txt").write_text(
        "Synthetic outpatient lab note\n总胆红素    20.0    μmol/L 3.4-20.5\n",
        encoding="utf-8",
    )
    cli.intake_local.extract_inbox(ws)

    (ws / "records/timeline.md").write_text(
        "# Synthetic Clinical Timeline\n- 2026-02-10: Synthetic hepatobiliary workup reviewed (CT Se2 Im2 18.0 mm).\n",
        encoding="utf-8",
    )
    (ws / "records/events.csv").write_text(
        "date,time,event_type,title,details,source,review\n"
        "2026-02-10,08:30,outpatient,Baseline evaluation,Synthetic staging visit,clinic-slip.txt,原单核对\n",
        encoding="utf-8",
    )
    (ws / "records/vitals_io.csv").write_text(
        "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
        "2026-02-10,08:00,基线,年龄,65,岁,单次测量,clinic-slip.txt,原单核对\n"
        "2026-02-10,08:00,基线,性别,F,定性,单次测量,clinic-slip.txt,原单核对\n",
        encoding="utf-8",
    )
    (ws / "records/labs/results.csv").write_text(
        "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
        "2026-02-10,08:00,血液,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,clinic-slip.txt,row1\n"
        "2026-02-10,08:00,血液,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,clinic-slip.txt,row2\n"
        "2026-02-10,08:00,血液,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,clinic-slip.txt,row3\n"
        "2026-02-10,08:00,血液,肝功,总蛋白,g/L,70.0,65-85,原单核对,clinic-slip.txt,row4\n"
        "2026-02-10,08:00,血液,肝功,白蛋白,g/L,42.0,40-55,原单核对,clinic-slip.txt,row5\n"
        "2026-02-10,08:00,血液,肝功,球蛋白,g/L,28.0,20-40,原单核对,clinic-slip.txt,row6\n"
        "2026-02-10,08:00,血液,肝功,白球比,比值,1.50,1.2-2.4,原单核对,clinic-slip.txt,row7\n"
        "2026-02-10,08:00,血液,肾功,肌酐,μmol/L,68.0,41-81,原单核对,clinic-slip.txt,row8\n",
        encoding="utf-8",
    )
    (ws / "imaging/index.csv").write_text(
        "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n"
        "SYN-R1,CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
        encoding="utf-8",
    )
    (ws / "imaging/reports.md").write_text(
        "# Synthetic Imaging Report\n- Verbatim hospital CT note (SYN-R1, Se2 Im2): focal region 18.0 mm (45 HU) for attending review.\n",
        encoding="utf-8",
    )
    _write_synthetic_ct_series(ws / "raw/Study01", n_slices=4)
    cli.cmd_prepare(cli.argparse.Namespace(
        patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
        allow_folder_dicom=True, strict_git=False, repo="", profile=None,
    ))
    commit, files = ward._load_case_files(ws)
    reports_dir = ws / "reports"
    family.build_zero_layer_papers(files, commit, reports_dir, age=65.0, sex="F", state_dir=ws / "state")
    return reports_dir


class PlannerCheckerLoopTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)

    def _run_cli(self, argv: list[str]) -> subprocess.CompletedProcess:
        env = dict(os.environ, PYTHONPATH=str(ENGINE_ROOT / "src"))
        return subprocess.run(
            [sys.executable, "-B", "-m", "medcare_engine.cli", *argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def test_golden_path_repo_audit_and_full_synthetic_workspace(self):
        fds0 = planner.count_open_fds()
        repo_plan_1 = planner.generate_plan(repo_audit=True)
        repo_plan_2 = planner.generate_plan(repo_audit=True)
        self.assertEqual(repo_plan_1, repo_plan_2)
        self.assertEqual(repo_plan_1["schema"], "medcare.planner.v1")
        self.assertEqual(repo_plan_1["phi_scope"], "zero_phi")
        self.assertTrue(repo_plan_1["hard_invariants"]["immutable"])
        self.assertEqual(len(repo_plan_1["hard_invariants"]["items"]), 6)
        self.assertEqual(repo_plan_1["strategy_guidance"]["max_failed_trials_before_pivot"], 2)
        p5_repo = next(p for p in repo_plan_1["problems"] if p["id"] == "P5_single_patient_isolation_and_mcp")
        self.assertEqual(p5_repo["status"], "NOT_APPLICABLE")
        self.assertEqual(repo_plan_1["summary"], {"RESOLVED": 3, "PARTIAL": 0, "OPEN": 0, "NOT_APPLICABLE": 5})

        repo_chk = checker.run_check(repo_audit=True)
        self.assertEqual(repo_chk["schema"], "medcare.checker.v1")
        self.assertEqual(repo_chk["phi_scope"], "zero_phi")
        self.assertEqual(repo_chk["overall_verdict"], "PASS")
        self.assertEqual(len(repo_chk["not_run_checks"]), 4)

        ws = self.base / "case-golden"
        _provision_golden_workspace(ws)
        plan_out = self.base / "plan.json"
        chk_out = self.base / "check-report.json"

        proc_p = self._run_cli(["plan", str(ws), "--repo-audit", "--json", "--output", str(plan_out)])
        self.assertEqual(proc_p.returncode, 0, proc_p.stderr)
        plan_doc = json.loads(proc_p.stdout)
        self.assertNotEqual(plan_doc["phi_scope"], "zero_phi")
        self.assertEqual([p["id"] for p in plan_doc["problems"]], list(planner.PROBLEM_IDS))
        for prob in plan_doc["problems"]:
            self.assertEqual(prob["status"], "RESOLVED", f"{prob['id']} not RESOLVED: {prob['evidence']}")

        proc_c = self._run_cli([
            "check", str(ws), "--plan", str(plan_out), "--repo-audit", "--strict-clinical", "--json", "--report-out", str(chk_out)
        ])
        self.assertEqual(proc_c.returncode, 0, proc_c.stderr + proc_c.stdout)
        chk_doc = json.loads(proc_c.stdout)
        self.assertEqual(chk_doc["overall_verdict"], "PASS")
        self.assertNotEqual(chk_doc["phi_scope"], "zero_phi")
        self.assertEqual(chk_doc["not_run_checks"], [])
        self.assertEqual(chk_doc["prescriptions"], [])
        for gate in chk_doc["checks"]:
            self.assertEqual(gate["status"], "PASS", f"{gate['id']} failed: {gate['evidence']}")
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_c0_c1_distinct_dual_track_visible_tamper_snapshot_and_slice_gates(self):
        fresh = self.base / "case-fresh"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(fresh), orca_bot_dir="", server_name="medcare"))
        proc_strict = self._run_cli(["check", str(fresh), "--strict-clinical", "--json"])
        self.assertEqual(proc_strict.returncode, 1)
        strict_doc = json.loads(proc_strict.stdout)
        self.assertEqual(strict_doc["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in strict_doc["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")

        ws = self.base / "case-c0c1"
        _provision_golden_workspace(ws)
        fam_p = ws / "reports/01-family-outpatient-guide.html"
        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_fam = fam_p.read_text(encoding="utf-8")
        orig_mdt = mdt_p.read_text(encoding="utf-8")

        # 1) Single file trying to impersonate both clinician_mdt and family_guide MUST FAIL C0 & C1
        fam_p.unlink()
        mdt_p.write_text(
            orig_mdt.replace("<title>", '<meta name="medcare-track" content="family_guide"><title>Family + ', 1) + orig_fam,
            encoding="utf-8",
        )
        chk_single = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_single["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_single["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        fam_p.write_text(orig_fam, encoding="utf-8")
        mdt_p.write_text(orig_mdt, encoding="utf-8")

        # 2) Visible numeric text tampered while data-mc-val="20.0" stays intact MUST FAIL reconcile & C1
        tampered_vis = orig_mdt.replace('>20.0</td>', '>999.9</td>', 1)
        self.assertNotEqual(tampered_vis, orig_mdt)
        mdt_p.write_text(tampered_vis, encoding="utf-8")
        chk_vis = checker.run_check(ws)
        c1_vis = next(c for c in chk_vis["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_vis["status"], "FAIL")
        self.assertTrue(any("visible number tampered" in e for e in c1_vis["evidence"]))

        # Also check conflicting data-mc-lab-val vs data-mc-val directly on verify_html_claims_against_ledger
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")
        _, errs_lv = reconcile.verify_html_claims_against_ledger(
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0" data-mc-lab-val="55.0">20.0</td>', ledger
        )
        self.assertTrue(any("conflicting data-mc-lab-val" in e for e in errs_lv))
        mdt_p.write_text(orig_mdt, encoding="utf-8")

        # 3) Missing imaging catalog when HTML contains data-mc-slice MUST FAIL C1 (never silently skipped)
        cat_f = ws / "state/catalog.json"
        cat_backup = cat_f.read_bytes()
        cat_f.unlink()
        chk_nocat = checker.run_check(ws)
        c1_nocat = next(c for c in chk_nocat["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_nocat["status"], "FAIL")
        self.assertTrue(any("imaging catalog missing or empty" in e for e in c1_nocat["evidence"]))
        cat_f.write_bytes(cat_backup)

        # 4) Missing state/records.json snapshot anchor MUST FAIL C0 & C1 when HTML reports exist
        rec_f = ws / "state/records.json"
        rec_backup = rec_f.read_bytes()
        rec_f.unlink()
        chk_nosnap = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_nosnap["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_nosnap["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        rec_f.write_bytes(rec_backup)

        # 5) Zero-applicable-check blind spot surfaces WARN (non-strict) and FAIL (--strict-clinical)
        (ws / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-02-10,08:00,血液,肝功,ALT,U/L,31.0,0-40,原单核对,clinic-slip.txt,row1\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        c_v, f_v = ward._load_case_files(ws)
        family.build_zero_layer_papers(f_v, c_v, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        chk_vac = checker.run_check(ws)
        c1_vac = next(c for c in chk_vac["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_vac["status"], "WARN")
        self.assertTrue(any("0 applicable checks passed" in e for e in c1_vac["evidence"]))
        self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

    def test_c2_bilingual_questions_no_false_positive_no_line_bypass_4way_and_csv(self):
        ws = self.base / "case-c2"
        _provision_golden_workspace(ws)
        tl = ws / "records/timeline.md"
        orig_tl = tl.read_text(encoding="utf-8")

        # 1) Legitimate bilingual physician-confirmation questions MUST NOT false-positive
        tl.write_text(
            "# Questions for Clinic\n"
            "- Should we adjust the dosage of metformin before surgery?\n"
            "- When should we stop taking aspirin immediately prior to contrast CT?\n"
            "- 术前能否把二甲双胍剂量减至500mg？\n"
            "- 请问主任：是否需要立即停用阿司匹林？\n"
            "- 未获主管医师当面医嘱前切勿自行停药。\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        cm, fl = ward._load_case_files(ws)
        family.build_zero_layer_papers(fl, cm, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        chk_q = checker.run_check(ws)
        c2_q = next(c for c in chk_q["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_q["status"], "PASS", c2_q["evidence"])

        # 2) Same-line physician word MUST NOT excuse an unauthorized imperative in another clause!
        tl.write_text(
            "# Mixed Line\nMention this to your doctor next week, and stop taking metformin immediately.\n",
            encoding="utf-8",
        )
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")

        tl.write_text(
            "# Mixed Line ZH\n下次见医生时复查，现在请患者立即停用二甲双胍并将剂量调至200mg。\n",
            encoding="utf-8",
        )
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")
        tl.write_text(orig_tl, encoding="utf-8")

        # 3) CSV overreach & missing source/review in records/medications.csv MUST FAIL C2
        (ws / "records/medications.csv").write_text(
            "drug_name,active_ingredients,dose,frequency,route,start_date,end_date,status,perioperative_note,source,review\n"
            "Metformin,metformin,500mg,bid,po,2025-01-01,,active,请患者自行停药,,\n",
            encoding="utf-8",
        )
        c2_csv = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_csv["status"], "FAIL")
        self.assertTrue(any("medications.csv" in e for e in c2_csv["evidence"]))
        (ws / "records/medications.csv").unlink()

        # 4) Missing 4-way data-mc-evidence-role section in Clinician MDT report MUST FAIL C2
        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        mdt_txt = mdt_p.read_text(encoding="utf-8")
        mdt_p.write_text(mdt_txt.replace('data-mc-evidence-role="family_observation"', 'data-mc-evidence-role="omitted"'), encoding="utf-8")
        c2_4w = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_4w["status"], "FAIL")

    def test_c3_four_states_strict_human_review_and_offline_blank_pdf(self):
        ws = self.base / "case-c3"
        _provision_golden_workspace(ws)

        # 1) Machine-extracted draft not yet verified by human -> WARN non-strict, FAIL under --strict-clinical
        (ws / "inbox/unreviewed-note.txt").write_text("白蛋白    39.5    g/L 40-55\n", encoding="utf-8")
        cli.intake_local.extract_inbox(ws)
        chk_unrev = checker.run_check(ws)
        c3_unrev = next(c for c in chk_unrev["checks"] if c["id"] == "C3_dirty_data_honesty")
        self.assertEqual(c3_unrev["status"], "WARN")
        self.assertTrue(any("extracted=1" in e for e in c3_unrev["evidence"]))
        chk_unrev_strict = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_unrev_strict["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

        # 2) Blank/fontless PDF marked extracted with non-pdftotext method even when pdftotext is absent -> FAIL C3
        blank_pdf = b"%PDF-1.4\n1 0 obj<< /Type /Catalog >>endobj\n%%EOF\n"
        (ws / "inbox/fontless.pdf").write_bytes(blank_pdf)
        sha_pdf = hashlib.sha256(blank_pdf).hexdigest()
        fake_pdf_draft = ws / f"state/drafts/{sha_pdf[:16]}-fontless.json"
        fake_pdf_draft.write_text(
            json.dumps({
                "source_relpath": "fontless.pdf",
                "sha256": sha_pdf,
                "status": "EXTRACTED",
                "method": "custom_pdf_reader",
                "extracted_text": "Hallucinated text from blank PDF",
            }),
            encoding="utf-8",
        )
        with patch("medcare_engine.planner.shutil.which", return_value=None):
            c3_pdf = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")
            self.assertEqual(c3_pdf["status"], "FAIL")
            self.assertTrue(any("PDF" in e for e in c3_pdf["evidence"]))
        fake_pdf_draft.unlink()
        (ws / "inbox/fontless.pdf").unlink()

        # 3) Nested inbox file silently ignored -> FAIL C3
        nested = ws / "inbox/hosp_b/2026"
        nested.mkdir(parents=True)
        (nested / "nested-slip.txt").write_text("肌酐    71.0    μmol/L 41-81\n", encoding="utf-8")
        c3_nested = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")
        self.assertEqual(c3_nested["status"], "FAIL")

    def test_readonly_no_lock_creation_c4_heuristic_scope_and_c5_external_agent_dir(self):
        ws = self.base / "case-ro"
        _provision_golden_workspace(ws)

        # 1) Writable verified model_root WITHOUT .medcare_models.lock MUST stay 100% untouched on plan & check!
        mroot = self.base / "writable-models"
        w_sub = mroot / "ncbi--medcpt-query-encoder/d83a36cc"
        w_sub.mkdir(parents=True, mode=0o755)
        (w_sub / "config.json").write_text('{"model_type":"bert"}', encoding="utf-8")
        (w_sub / "model.safetensors").write_bytes(b"SAFETENSORS_SYNTHETIC_HEADER")
        packs.build_pack_manifest(mroot, pack_ids=["research-rag-cpu"])
        packs.enable_pack(ws, "research-rag-cpu", model_root=mroot)
        lock_file = mroot / packs.MODELS_LOCK_FILENAME
        if lock_file.exists():
            lock_file.unlink()
        self.assertFalse(lock_file.exists())
        before_entries = sorted(p.relative_to(mroot).as_posix() for p in mroot.rglob("*"))

        planner.generate_plan(ws, repo_audit=True)
        checker.run_check(ws, repo_audit=True)
        after_entries = sorted(p.relative_to(mroot).as_posix() for p in mroot.rglob("*"))
        self.assertFalse(lock_file.exists(), "read-only audit must NEVER create .medcare_models.lock")
        self.assertEqual(after_entries, before_entries)

        # 2) C4 without --repo-audit reports WARN + C4_repo_check2 in not_run_checks (never silent PASS)
        chk_no_repo = checker.run_check(ws, repo_audit=False)
        c4_nr = next(c for c in chk_no_repo["checks"] if c["id"] == "C4_zero_phi_and_secret_redline")
        self.assertEqual(c4_nr["status"], "WARN")
        self.assertTrue(any("heuristic_scan_pass" in e for e in c4_nr["evidence"]))
        self.assertTrue(any(nr["id"] == "C4_repo_check2" for nr in chk_no_repo["not_run_checks"]))

        # 3) External --agent-dir (Orca scaffold) + incomplete local MCP env rejection
        orca_ws = self.base / "case-orca-ext"
        ext_bot = self.base / "external-orca-bot"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(orca_ws), orca_bot_dir=str(ext_bot), server_name="medcare"))
        chk_no_ag = checker.run_check(orca_ws)
        self.assertEqual(next(c for c in chk_no_ag["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "WARN")
        chk_with_ag = checker.run_check(orca_ws, agent_dir=ext_bot)
        self.assertEqual(next(c for c in chk_with_ag["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "PASS")

        other_ws = self.base / "case-other"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(other_ws), orca_bot_dir="", server_name="medcare"))
        chk_cross_ag = checker.run_check(other_ws, agent_dir=ext_bot)
        self.assertEqual(next(c for c in chk_cross_ag["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")

        # Partial local MCP env missing MEDCARE_HOME / MEDCARE_RECORDS MUST FAIL C5
        (other_ws / ".mcp.json").write_text(
            json.dumps({
                "mcpServers": {
                    "medcare": {
                        "command": sys.executable,
                        "args": ["-B", "-s", "-m", "medcare_engine.server"],
                        "env": {"PYTHONPATH": str(ENGINE_ROOT / "src"), "MEDCARE_PATIENT_DIR": str(other_ws.resolve())},
                    }
                }
            }),
            encoding="utf-8",
        )
        self.assertEqual(next(c for c in checker.run_check(other_ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")

    def test_c6_catalog_rebuilt_receipt_rejection_and_remote_target_separation(self):
        ws = self.base / "case-c6"
        _provision_golden_workspace(ws)

        # 1) Forged receipt lying that noncommercial_required=False on MIC-DKFZ/nnUNet_panorama MUST FAIL C6
        forged_rcpt = ws / "state/forged_run_receipt.json"
        forged_rcpt.write_text(
            json.dumps({
                "schema": packs.RUN_RECEIPT_SCHEMA,
                "pack_id": "hepatobiliary-gpu",
                "model_id": "MIC-DKFZ/nnUNet_panorama",
                "pinned_revision": "d348a65ed375e28cde517514bcfc117fcc41f485",
                "spdx_license": "CC-BY-NC-SA-4.0",
                "license_classification": "non_commercial_research_only",
                "dispatch_mode": "gpu_worker",
                "action": "nnunet_panorama",
                "status": "SUCCEEDED",
                "license_gate": {"noncommercial_required": False, "gated_terms_required": False},
            }),
            encoding="utf-8",
        )
        c6_forged = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_forged["status"], "FAIL")
        self.assertTrue(any("forged noncommercial_required" in e for e in c6_forged["evidence"]))
        forged_rcpt.unlink()

        # 2) Remote gpu_worker pack with SSH configured -> unverified_remote_target (NOT local find_spec unavailable)
        packs.enable_pack(ws, "hepatobiliary-gpu", allow_noncommercial=True)
        plugin_loader.set_workspace_plugin(ws / "state", "gpu", True, {"ssh": "medcare-gpu@gpu-worker.example"})
        chk_rem = checker.run_check(ws)
        c6_rem = next(c for c in chk_rem["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_rem["status"], "WARN")
        self.assertTrue(any("unverified_remote_target" in e for e in c6_rem["evidence"]))
        self.assertTrue(any(nr["id"] == "C6_remote_gpu_worker_runtime" for nr in chk_rem["not_run_checks"]))

    def test_p3_spacing_c9_full_recompute_and_cli_clean_error_exit(self):
        ws = self.base / "case-p3c9"
        _provision_golden_workspace(ws)

        # 1) Spacing review flag in catalog.json prevents P3 from reporting RESOLVED
        cat_f = ws / "state/catalog.json"
        cat_obj = json.loads(cat_f.read_text(encoding="utf-8"))
        first_sid = next(iter(cat_obj["catalog"]))
        cat_obj["catalog"][first_sid]["spacing_review"] = True
        cat_f.write_text(json.dumps(cat_obj), encoding="utf-8")
        p_sp = planner.generate_plan(ws)
        p3_sp = next(p for p in p_sp["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")
        self.assertEqual(p3_sp["status"], "PARTIAL")

        # 2) Tampering P3 evidence[] while keeping P3 status=="PARTIAL" and recomputing plan_digest MUST FAIL C9!
        tampered_ev = copy.deepcopy(p_sp)
        for pr in tampered_ev["problems"]:
            if pr["id"] == "P3_quantitative_imaging_reconciliation":
                pr["evidence"] = ["forged summary hiding spacing_review"]
        tampered_ev["plan_digest"] = planner.compute_plan_digest(tampered_ev)
        c9_ev_chk = checker.run_check(ws, plan_data=tampered_ev)
        self.assertEqual(next(c for c in c9_ev_chk["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"], "FAIL")

        # 3) Scope mismatch (plan generated with repo_audit=False used in check --repo-audit) MUST FAIL C9!
        c9_scope = checker.run_check(ws, plan_data=p_sp, repo_audit=True)
        self.assertEqual(next(c for c in c9_scope["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"], "FAIL")

        # 4) Missing or malformed --plan returns structured medcare.checker.v1 FAIL
        bad_plan_f = self.base / "malformed-plan.json"
        bad_plan_f.write_text("{not-valid-json", encoding="utf-8")
        chk_mal = checker.run_check(ws, plan_path=bad_plan_f)
        self.assertEqual(chk_mal["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in chk_mal["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"], "FAIL")

        # 5) CLI --output and --report-out reject '..' and symlinks with exit code 1 and ZERO Python traceback!
        victim = self.base / "victim.json"
        victim.write_text("SAFE", encoding="utf-8")
        sym_out = self.base / "sym-out.json"
        sym_out.symlink_to(victim)

        for cmd_argv in (
            ["plan", "--repo-audit", "--output", "../escape.json"],
            ["plan", "--repo-audit", "--json", "--output", str(sym_out)],
            ["check", "--repo-audit", "--report-out", str(sym_out)],
            ["check", "--repo-audit", "--json", "--report-out", "../escape-report.json"],
        ):
            proc = self._run_cli(cmd_argv)
            self.assertEqual(proc.returncode, 1, cmd_argv)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertNotIn("Traceback", proc.stdout)
            if "--json" in cmd_argv:
                err_doc = json.loads(proc.stdout)
                self.assertEqual(err_doc["status"], "ERROR")
        self.assertEqual(victim.read_text(encoding="utf-8"), "SAFE")


if __name__ == "__main__":
    unittest.main()
