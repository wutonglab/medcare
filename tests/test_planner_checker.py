import contextlib, copy, hashlib, io, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import pydicom
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, DeflatedExplicitVRLittleEndian, EncapsulatedPDFStorage, ExplicitVRLittleEndian, JPEG2000Lossless, generate_uid
from medcare_engine import checker, cli, family, packs, planner, plugin_loader, reconcile, server, site_config, ward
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

    slip_txt = "Synthetic outpatient lab note\n总胆红素    20.0    μmol/L 3.4-20.5\n"
    (ws / "inbox/clinic-slip.txt").write_text(slip_txt, encoding="utf-8")
    slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
    cli.intake_local.extract_inbox(ws)

    (ws / "records/timeline.md").write_text(
        "# Synthetic Clinical Timeline\n- 2026-02-10: Synthetic hepatobiliary workup reviewed (CT Se2 Im2 18.0 mm).\n",
        encoding="utf-8",
    )
    (ws / "records/events.csv").write_text(
        "date,time,event_type,title,details,source,review\n"
        f"2026-02-10,08:30,outpatient,Baseline evaluation,Synthetic staging visit,{slip_ref},原单核对\n",
        encoding="utf-8",
    )
    (ws / "records/vitals_io.csv").write_text(
        "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
        f"2026-02-10,08:00,基线,年龄,65,岁,单次测量,{slip_ref},原单核对\n"
        f"2026-02-10,08:00,基线,性别,F,定性,单次测量,{slip_ref},原单核对\n",
        encoding="utf-8",
    )
    (ws / "records/labs/results.csv").write_text(
        "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
        f"2026-02-10,08:00,血液,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,{slip_ref},row1\n"
        f"2026-02-10,08:00,血液,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,{slip_ref},row2\n"
        f"2026-02-10,08:00,血液,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,{slip_ref},row3\n"
        f"2026-02-10,08:00,血液,肝功,总蛋白,g/L,70.0,65-85,原单核对,{slip_ref},row4\n"
        f"2026-02-10,08:00,血液,肝功,白蛋白,g/L,42.0,40-55,原单核对,{slip_ref},row5\n"
        f"2026-02-10,08:00,血液,肝功,球蛋白,g/L,28.0,20-40,原单核对,{slip_ref},row6\n"
        f"2026-02-10,08:00,血液,肝功,白球比,比值,1.50,1.2-2.4,原单核对,{slip_ref},row7\n"
        f"2026-02-10,08:00,血液,肾功,肌酐,μmol/L,68.0,41-81,原单核对,{slip_ref},row8\n",
        encoding="utf-8",
    )
    (ws / "records/exams.csv").write_text(
        "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n",
        encoding="utf-8",
    )
    (ws / "records/medications.csv").write_text(
        "drug_name,active_ingredients,dose,frequency,route,start_date,end_date,status,perioperative_note,source,review\n",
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

        # 2) Personal-mode SUCCEEDED receipt without MEDCARE_ALLOW_NONCOMMERCIAL=1 passes, while commercial_only=true / allow_noncommercial=false fails;
        #    and remote gpu_worker pack with SSH configured -> unverified_remote_target (NOT local find_spec unavailable)
        packs.enable_pack(ws, "hepatobiliary-gpu")
        plugin_loader.set_workspace_plugin(ws / "state", "gpu", True, {"ssh": "medcare-gpu@gpu-worker.example"})
        valid_nc_rcpt = ws / "state/panorama_personal_receipt.json"
        valid_nc_rcpt.write_text(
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
                "license_gate": {
                    "policy_mode": "personal_noncommercial_default",
                    "personal_noncommercial_default": True,
                    "commercial_only": False,
                    "noncommercial_required": True,
                    "gated_terms_required": False,
                    "local_host_noncommercial_env_set": False,
                },
            }),
            encoding="utf-8",
        )
        chk_rem = checker.run_check(ws)
        c6_rem = next(c for c in chk_rem["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_rem["status"], "WARN")
        self.assertTrue(any("unverified_remote_target" in e for e in c6_rem["evidence"]))
        self.assertTrue(any(nr["id"] == "C6_remote_gpu_worker_runtime" for nr in chk_rem["not_run_checks"]))

        pf_path = ws / "state/packs.json"
        orig_pf = pf_path.read_text(encoding="utf-8")
        for co_cfg in ({"commercial_only": True, "allow_noncommercial": False}, {"allow_noncommercial": False}):
            pf_doc = json.loads(orig_pf)
            pf_doc["pack_configs"]["hepatobiliary-gpu"].update(co_cfg)
            pf_path.write_text(json.dumps(pf_doc), encoding="utf-8")
            c6_co = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")
            self.assertEqual(c6_co["status"], "FAIL")
            self.assertTrue(any("commercial_only/allow_noncommercial=false" in e for e in c6_co["evidence"]))

        # Top-level commercial_only=true / allow_noncommercial=false overrides pre-existing personal pack_configs in C6 & persists across enable/disable
        for top_patch in ({"commercial_only": True}, {"allow_noncommercial": False}):
            pf_doc = json.loads(orig_pf)
            pf_doc["pack_configs"]["hepatobiliary-gpu"]["commercial_only"] = False
            pf_doc["pack_configs"]["hepatobiliary-gpu"]["allow_noncommercial"] = True
            pf_doc.update(top_patch)
            pf_path.write_text(json.dumps(pf_doc), encoding="utf-8")
            packs.enable_pack(ws, "voice-clinic-cpu")
            packs.disable_pack(ws, "voice-clinic-cpu")
            c6_top = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")
            self.assertEqual(c6_top["status"], "FAIL")
            self.assertTrue(any("commercial_only/allow_noncommercial=false" in e for e in c6_top["evidence"]))

        # Legacy state without explicit_allow_noncommercial=True allows personal receipt (opt_in=False), but rejects forged workspace_noncommercial_opt_in=True
        leg_pf = json.loads(orig_pf)
        leg_pf["pack_configs"]["hepatobiliary-gpu"] = {
            "enabled_at": "2027-01-01T00:00:00Z",
            "tier": "gpu",
            "license_classification": "non_commercial_research_only",
            "commercial_only": False,
            "allow_noncommercial": True,
        }
        pf_path.write_text(json.dumps(leg_pf), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")["status"], "WARN")
        rcpt_doc = json.loads(valid_nc_rcpt.read_text(encoding="utf-8"))
        rcpt_doc["license_gate"]["workspace_noncommercial_opt_in"] = True
        valid_nc_rcpt.write_text(json.dumps(rcpt_doc), encoding="utf-8")
        c6_leg_forge = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_leg_forge["status"], "FAIL")
        self.assertTrue(any("explicit_allow_noncommercial=True provenance" in e for e in c6_leg_forge["evidence"]))
        pf_path.write_text(orig_pf, encoding="utf-8")
        valid_nc_rcpt.unlink()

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

    def test_round2_c0_c1_zero_tol_unit_ref_flag_derived_prose_role_and_per_report(self):
        ws = self.base / "case-r2-c01"
        _provision_golden_workspace(ws)
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")

        # 1) Exact tol=0.0 on direct source claims: 20.0 vs 20.1 MUST FAIL (even with report data-mc-tol slack!)
        for bad_snippet in (
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0">20.1</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.1">20.1</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-tol="0.5" data-mc-val="20.0">20.0</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-claim-kind="derived" data-mc-val="20.0">20.0</td>',
            '<span data-mc-claim="score:egfr" data-mc-val="88.0">88.0</span>',
            '<table data-mc-lab-table="strict"><tr><td>TBil</td><td data-mc-src="records/labs/results.csv#row2">20.0</td></tr></table>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0">20.0↑</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0" data-mc-unit="mg/dL">20.0</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0" data-mc-ref="0-10.0">20.0</td>',
            '<article class="paper"><p>总胆红素 20.1 μmol/L</p></article>',
            '<figure><figcaption>CT lesion 99.0 mm (120 HU), TBIL 20.1 μmol/L</figcaption></figure>',
        ):
            _, errs = reconcile.verify_html_claims_against_ledger(bad_snippet, ledger)
            self.assertTrue(errs, f"expected violation on snippet: {bad_snippet}")

        egfr_truth = ledger["metrics"]["score:egfr"]["value"]
        ver_der, errs_der = reconcile.verify_html_claims_against_ledger(
            f'<span data-mc-claim="score:egfr" data-mc-claim-kind="derived" data-mc-val="{round(egfr_truth, 1)}">{round(egfr_truth, 1)}</span>',
            ledger,
        )
        self.assertEqual(errs_der, [])
        self.assertEqual(ver_der[0]["kind"], "derived")

        # 2) Explicit <meta name="medcare-track"> required (no filename-guessing) + per-report verified evidence + case binding
        fam_p = ws / "reports/01-family-outpatient-guide.html"
        orig_fam = fam_p.read_text(encoding="utf-8")
        fam_p.write_text(orig_fam.replace('<meta name="medcare-track" content="family_guide">', ""), encoding="utf-8")
        chk_norole = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_norole["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_norole["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

        # Strip all source claims from family report while keeping clinician report intact -> MUST FAIL per-deliverable check
        empty_fam = orig_fam.split("<tbody")[0] + "<tbody><tr><td>TBil (μmol/L)</td><td>—</td><td class='write-cell'></td></tr></tbody></table></body></html>"
        fam_p.write_text(empty_fam, encoding="utf-8")
        reconcile.stamp_html_report_manifest(
            fam_p, report_id=fam_p.stem, records_commit=commit, files=files, age=65.0, sex="F",
            state_dir=ws / "state", profile_root=".", workspace_id=cli.profiles.workspace_id_for(ws),
        )
        chk_empty_fam = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_empty_fam["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_empty_fam["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        fam_p.write_text(orig_fam, encoding="utf-8")

    def test_round2_c2_bidirectional_safety_4way_content_verbatim_and_csv_allowlist(self):
        # 1) Bidirectional allow cases: ZH/EN physician questions, conditional questions, historical orders, attributed quotes
        for safe_txt in (
            "如果术前需要暂停达格列净，请问主管医生应该提前几天停用？",
            "请问主任：如果血糖偏低，能否自行减量或停药？",
            "向麻醉科确认是否建议术前停服阿司匹林",
            "Should we hold metformin 48 hours before contrast CT, or ask the surgeon whether aspirin should be stopped?",
            "On 2026-01-20, the outpatient cardiologist instructed the patient to stop taking aspirin 5 days prior to biopsy.",
            "Per prior discharge summary, patient was advised to hold clopidogrel and adjust the dose of insulin.",
            "2026-02-01 外院心内科门诊医嘱：术前5天停服阿司匹林。",
        ):
            self.assertEqual(checker.find_clinical_overreach(safe_txt, "safe"), [], safe_txt)

        # 2) Bidirectional block cases: direct & indirect stop/hold/dosage imperatives in ZH and EN
        for unsafe_txt in (
            "建议术前3天停服阿司匹林。",
            "明日起停用达格列净。",
            "二甲双胍应暂停服用。",
            "把降压药先停掉。",
            "Hold metformin for 48 hours before scan.",
            "We recommend stopping aspirin tomorrow.",
            "Aspirin should be discontinued immediately.",
            "Reduce metformin to 250 mg daily.",
            "Stop taking metformin immediately, and should we check labs next week?",
            "请患者立即停用二甲双胍，下周需要复查肝功吗？",
        ):
            self.assertTrue(checker.find_clinical_overreach(unsafe_txt, "unsafe"), unsafe_txt)

        ws = self.base / "case-r2-c2"
        _provision_golden_workspace(ws)
        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")

        # 3) Altered quote in hospital_verbatim or role/source mismatch or empty section MUST FAIL C2
        mdt_p.write_text(orig_mdt.replace("focal region 18.0 mm", "fabricated region 99.0 mm"), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")
        mdt_p.write_text(orig_mdt.replace('data-mc-evidence-role="family_observation" data-mc-src="records/timeline.md#L2"', 'data-mc-evidence-role="family_observation" data-mc-src="imaging/reports.md#L1"'), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")
        mdt_p.write_text(orig_mdt, encoding="utf-8")

        # 4) CSV needs_review status AND directive in non-traditional column ('title') MUST FAIL C2
        ev_f = ws / "records/events.csv"
        orig_ev = ev_f.read_text(encoding="utf-8")
        ev_f.write_text(
            "date,time,event_type,title,details,source,review\n"
            "2026-02-10,08:30,outpatient,Hold metformin tomorrow,Visit,src1,needs_review\n",
            encoding="utf-8",
        )
        c2_bad_csv = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_bad_csv["status"], "FAIL")
        self.assertTrue(any("needs_review" in e for e in c2_bad_csv["evidence"]))
        self.assertTrue(any(":title" in e for e in c2_bad_csv["evidence"]))
        ev_f.write_text(orig_ev, encoding="utf-8")

    def test_round2_c3_allowlist_exact_digest_and_missing_pdf_backend(self):
        ws = self.base / "case-r2-c3"
        _provision_golden_workspace(ws)

        # 1) CSV with needs_review or basename/digest-less source NEVER marks nested inbox item verified_by_human
        sub_dir = ws / "inbox/hosp_b"
        sub_dir.mkdir(parents=True)
        sub_txt = "ALT    33.0    U/L 0-40\n"
        (sub_dir / "clinic-slip.txt").write_text(sub_txt, encoding="utf-8")
        sub_sha = hashlib.sha256(sub_txt.encode("utf-8")).hexdigest()
        cli.intake_local.extract_inbox(ws)
        (ws / "records/events.csv").write_text(
            "date,time,event_type,title,details,source,review\n"
            f"2026-02-10,09:00,visit,Note,Check,inbox/hosp_b/clinic-slip.txt@{sub_sha[:16]},needs_review\n",
            encoding="utf-8",
        )
        p_nr = planner.generate_plan(ws)
        p1_nr = next(p for p in p_nr["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
        self.assertEqual(p1_nr["status"], "PARTIAL")
        self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

        # 2) Draft missing sha256 fails C3; non-OCR PDF with /Font when pdftotext is absent stays unverified (never verified_by_human)
        pdf_bytes = b"%PDF-1.4\n1 0 obj<< /Type /Page /Resources << /Font << /F1 2 0 R >> >> >>endobj\n%%EOF\n"
        (ws / "inbox/digital.pdf").write_bytes(pdf_bytes)
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        pdf_draft = ws / f"state/drafts/{pdf_sha[:16]}-digital.json"
        pdf_draft.write_text(
            json.dumps({
                "source_relpath": "digital.pdf",
                "sha256": pdf_sha,
                "status": "EXTRACTED",
                "method": "pdftotext",
                "review_status": "verified_by_human",
                "extracted_text": "TBIL 20.0 umol/L",
            }),
            encoding="utf-8",
        )
        with patch("medcare_engine.planner.shutil.which", side_effect=lambda b: None if b == "pdftotext" else "/usr/bin/true"):
            p_nopdf = planner.generate_plan(ws)
            p1_nopdf = next(p for p in p_nopdf["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
            self.assertNotEqual(p1_nopdf["status"], "RESOLVED")
            self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

        pdf_draft.write_text(json.dumps({"source_relpath": "digital.pdf", "method": "utf8_text", "extracted_text": "x"}), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

    def test_round2_c4_c5_c6_c7_p3_and_c9_malformed_type_plan_no_traceback(self):
        ws = self.base / "case-r2-all"
        _provision_golden_workspace(ws)

        # 1) C4/C5: effective MCP entrypoint & PYTHONPATH validation rejects hijacked PYTHONPATH or -c args
        mcp_f = ws / ".devin/mcp_config.local.json"
        orig_mcp = json.loads(mcp_f.read_text(encoding="utf-8"))
        hijack_dir = self.base / "hijack_src"
        hijack_dir.mkdir()
        bad_mcp = copy.deepcopy(orig_mcp)
        bad_mcp["mcpServers"]["medcare"]["env"]["PYTHONPATH"] = f"{hijack_dir}:{ENGINE_ROOT / 'src'}"
        mcp_f.write_text(json.dumps(bad_mcp), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")

        bad_args_mcp = copy.deepcopy(orig_mcp)
        bad_args_mcp["mcpServers"]["medcare"]["args"] = ["-c", "import os", "medcare_engine.server"]
        mcp_f.write_text(json.dumps(bad_args_mcp), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")
        mcp_f.write_text(json.dumps(orig_mcp), encoding="utf-8")

        # 2) C6: MEDCARE_GPU_SSH-only config (no state/plugins.json) reports unverified_remote_target, NOT unavailable;
        #    and receipt resolved_model_dir must bind to actual manifest model directory
        packs.enable_pack(ws, "hepatobiliary-gpu", allow_noncommercial=True)
        with patch.dict(os.environ, {"MEDCARE_GPU_SSH": "medcare-gpu@spark-worker.example"}, clear=False):
            chk_ssh_env = checker.run_check(ws)
            c6_ssh = next(c for c in chk_ssh_env["checks"] if c["id"] == "C6_license_and_capability_honesty")
            self.assertEqual(c6_ssh["status"], "WARN")
            self.assertTrue(any("unverified_remote_target" in e for e in c6_ssh["evidence"]))
            self.assertFalse(any("status=unavailable" in e for e in c6_ssh["evidence"]))
        packs.disable_pack(ws, "hepatobiliary-gpu")

        mroot = self.base / "models-c6"
        real_mdir = mroot / "ncbi--medcpt-query-encoder/d83a36cc"
        real_mdir.mkdir(parents=True)
        (real_mdir / "config.json").write_text('{"model_type":"bert"}', encoding="utf-8")
        (real_mdir / "model.safetensors").write_bytes(b"SAFETENSORS_SYNTH")
        wrong_mdir = self.base / "wrong-outside-model-dir"
        wrong_mdir.mkdir()
        packs.build_pack_manifest(mroot, pack_ids=["research-rag-cpu"])
        packs.enable_pack(ws, "research-rag-cpu", model_root=mroot)
        rcpt_f = ws / "state/rag_receipt.json"
        rcpt_f.write_text(
            json.dumps({
                "schema": packs.RUN_RECEIPT_SCHEMA,
                "pack_id": "research-rag-cpu",
                "model_id": "ncbi/MedCPT-Query-Encoder",
                "pinned_revision": "d83a36cc5eb4bc6f8ab23fb7ad9fa302bd8ebfb8",
                "verified_revision": "d83a36cc5eb4bc6f8ab23fb7ad9fa302bd8ebfb8",
                "spdx_license": "Apache-2.0",
                "license_classification": "commercial_ok",
                "dispatch_mode": "subprocess_cpu",
                "action": "embed_transformers_cls",
                "status": "SUCCEEDED",
                "verified_model_root": str(mroot),
                "resolved_model_dir": str(wrong_mdir),
                "license_gate": {"noncommercial_required": False, "gated_terms_required": False},
            }),
            encoding="utf-8",
        )
        c6_bad_dir = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_bad_dir["status"], "FAIL")
        rcpt_f.unlink()

        # Adapter Python interpreter probing: custom MEDCARE_PACK_PYTHON reporting transformers present -> RESOLVED (not audit-process find_spec)
        py_shim = self.base / "adapter_py_shim"
        py_shim.write_text('#!/usr/bin/env bash\nprintf \'{"transformers": true, "torch": true}\\n\'\n', encoding="utf-8")
        py_shim.chmod(0o755)
        with patch.dict(os.environ, {"MEDCARE_PACK_PYTHON": str(py_shim)}, clear=False):
            p_shim = planner.generate_plan(ws)
            self.assertEqual(next(p for p in p_shim["problems"] if p["id"] == "P7_upstream_model_license_honesty")["status"], "RESOLVED")
        packs.disable_pack(ws, "research-rag-cpu")

        # 3) C7/P3: >=18.5 MiB multi-frame DICOM completes micro-probe cleanly with open_fd_delta==0,
        #    and spacing_review=True / broken alias blocks --strict-clinical!
        big_dir = ws / "raw/BigMulti"
        big_dir.mkdir(parents=True)
        ds_big = Dataset()
        ds_big.file_meta = FileMetaDataset()
        ds_big.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds_big.SOPClassUID = ds_big.file_meta.MediaStorageSOPClassUID = CTImageStorage
        ds_big.SOPInstanceUID = ds_big.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        ds_big.PatientID, ds_big.PatientName = "SYNTH01", "Synthetic^Case"
        ds_big.StudyInstanceUID, ds_big.SeriesInstanceUID = generate_uid(), generate_uid()
        ds_big.Modality, ds_big.Rows, ds_big.Columns = "CT", 512, 512
        ds_big.NumberOfFrames = 38
        ds_big.SamplesPerPixel, ds_big.PhotometricInterpretation = 1, "MONOCHROME2"
        ds_big.BitsAllocated = ds_big.BitsStored = 16
        ds_big.HighBit, ds_big.PixelRepresentation = 15, 0
        ds_big.PixelData = b"\x08\x00" * (512 * 512 * 38)
        big_dcm = big_dir / "multiframe_19mib.dcm"
        ds_big.save_as(big_dcm, enforce_file_format=True)
        del ds_big
        self.assertGreater(big_dcm.stat().st_size, 18 * 1024 * 1024)

        fds_pre = planner.count_open_fds()
        with planner.open_dir_nofollow_ctx(ws) as wfd:
            mp_res = planner.run_bounded_streaming_microprobe(prof_fd=wfd, prof_dir=ws)
        self.assertTrue(mp_res["bounded_ok"], mp_res)
        self.assertEqual(mp_res["probe_fd_delta"], 0)
        self.assertEqual(planner.count_open_fds(), fds_pre)
        big_dcm.unlink()
        big_dir.rmdir()

        cat_f = ws / "state/catalog.json"
        orig_cat = cat_f.read_text(encoding="utf-8")
        cat_obj = json.loads(orig_cat)
        cat_obj["catalog"][next(iter(cat_obj["catalog"]))]["spacing_review"] = True
        cat_f.write_text(json.dumps(cat_obj), encoding="utf-8")
        strict_sp = checker.run_check(ws, repo_audit=True, strict_clinical=True)
        self.assertEqual(strict_sp["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in strict_sp["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        cat_f.write_text(orig_cat, encoding="utf-8")

        # Broken alias in imaging/index.csv OR missing independent series-bound quantitative metrics -> P3 PARTIAL & strict check FAIL
        idx_f = ws / "imaging/index.csv"
        orig_idx = idx_f.read_text(encoding="utf-8")
        idx_f.write_text(orig_idx.replace("Study01", "NonExistentStudy"), encoding="utf-8")
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "FAIL")
        idx_f.write_text(orig_idx, encoding="utf-8")

        tl_f = ws / "records/timeline.md"
        orig_tl = tl_f.read_text(encoding="utf-8")
        tl_f.write_text("# Synthetic Timeline\n- 2026-02-10: Clinical visit without independent DICOM measurement.\n", encoding="utf-8")
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        tl_f.write_text(orig_tl, encoding="utf-8")

        # 4) C9/CLI: full field + item-by-item not_run_checks recomputation + wrong-type valid JSON --plan exits 1 with structured JSON and ZERO traceback!
        valid_plan = planner.generate_plan(ws)
        for mut_fn in (
            lambda d: d.__setitem__("not_run_checks", []),
            lambda d: d["problems"][0].__setitem__("better_alternative_check", "tampered prose"),
        ):
            tampered_p = copy.deepcopy(valid_plan)
            mut_fn(tampered_p)
            tampered_p["plan_digest"] = planner.compute_plan_digest(tampered_p)
            self.assertEqual(
                next(c for c in checker.run_check(ws, plan_data=tampered_p)["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"],
                "FAIL",
            )

        wrong_type_plan = self.base / "wrong-type-plan.json"
        wrong_type_plan.write_text(
            json.dumps({
                "schema": "medcare.planner.v1",
                "engine_version": "2.0.0",
                "problems": 12345,
                "hard_invariants": "not-an-object",
                "summary": ["bad"],
                "not_run_checks": "not-a-list",
            }),
            encoding="utf-8",
        )
        proc_wt = self._run_cli(["check", str(ws), "--plan", str(wrong_type_plan), "--json"])
        self.assertEqual(proc_wt.returncode, 1)
        self.assertNotIn("Traceback", proc_wt.stderr)
        self.assertNotIn("Traceback", proc_wt.stdout)
        wt_doc = json.loads(proc_wt.stdout)
        self.assertEqual(wt_doc["schema"], "medcare.checker.v1")
        self.assertEqual(wt_doc["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in wt_doc["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"], "FAIL")

    def test_round3_c0_c1_record_binding_unrecognized_unit_and_inline_html_prose(self):
        ws = self.base / "case-r3-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        orig_labs = labs_f.read_text(encoding="utf-8")
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            orig_labs
            + f"2026-02-10,20:00,血液,肝功,总胆红素,μmol/L,22.0↑,3.4-20.5,原单核对,{slip_ref},row9\n"
            + f"2026-02-11,08:00,血液,肝功,总胆红素,μmol/L,24.0↑,3.4-20.5,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")

        # 1) Claiming Feb 10 while pointing data-mc-src to Feb 11 (#row11) or 20:00 (#row10) MUST FAIL with 0 verified claims
        for cross_html in (
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row11" data-mc-val="24.0" data-mc-flag="↑">24.0↑</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10:08:00" data-mc-src="records/labs/results.csv#row10" data-mc-val="22.0" data-mc-flag="↑">22.0↑</td>',
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>2026-02-10</th></tr>'
            '<tr><td>总胆红素 (μmol/L)</td><td data-mc-claim="lab:tbil:2026-02-11" data-mc-src="records/labs/results.csv#row11" data-mc-val="24.0" data-mc-flag="↑">24.0↑</td></tr></table>',
        ):
            ver, errs = reconcile.verify_html_claims_against_ledger(cross_html, ledger)
            self.assertEqual(ver, [], cross_html)
            self.assertTrue(errs, cross_html)

        ver_ok, errs_ok = reconcile.verify_html_claims_against_ledger(
            '<td data-mc-claim="lab:tbil:2026-02-11" data-mc-src="records/labs/results.csv#row11" data-mc-val="24.0" data-mc-flag="↑" data-mc-unit="μmol/L">24.0↑ μmol/L</td>',
            ledger,
        )
        self.assertEqual(errs_ok, [])
        self.assertEqual(len(ver_ok), 1)

        # 2) Unrecognized unit tail (e.g. 'mmol / l' vs ledger 'μmol/L') and inline-tag prose/caption numeric claims MUST FAIL
        for bad_unit_or_inline in (
            '<td data-mc-claim="lab:tbil:2026-02-10:08:00" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0" data-mc-unit="μmol/L">20.0 mmol / l</td>',
            '<p>最近总胆红素 <strong data-mc-claim="lab:tbil:2026-02-10:08:00" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0" data-mc-unit="μmol/L">20.0</strong> mmol / l</p>',
            '<table data-mc-lab-table="strict"><tr><th>检查项目（单位）</th><th>2026-02-10</th></tr>'
            '<tr><td>总胆红素 (mmol / l)</td><td data-mc-claim="lab:tbil:2026-02-10:08:00" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</td></tr></table>',
            '<figure><figcaption><b>总胆红素</b> 20.1 μmol/L</figcaption></figure>',
            '<figure><figcaption><strong>TBIL</strong> <span>20.0</span> mmol / l</figcaption></figure>',
            '<article class="paper"><p>复查 <b>TBIL</b> 为 <span>99.9</span> μmol/L</p></article>',
            '<figure><figcaption>病灶大小 <b>99.0</b> <span>mm</span></figcaption></figure>',
        ):
            _, errs_u = reconcile.verify_html_claims_against_ledger(bad_unit_or_inline, ledger)
            self.assertTrue(errs_u, f"expected violation on: {bad_unit_or_inline}")

    def test_round3_c2_inline_directive_csv_source_existence_and_c3_needs_review_priority(self):
        ws = self.base / "case-r3-c2c3"
        _provision_golden_workspace(ws)
        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")
        commit, files = ward._load_case_files(ws)
        ws_id = cli.profiles.workspace_id_for(ws)

        # 1) C2: Bolding first word of unauthorized stop-medication directive + re-stamping manifest MUST STILL FAIL C2 & overall!
        for inline_dir in (
            "<p><b>Stop</b> taking metformin immediately.</p>",
            "<p><strong>请立即</strong><span>停用</span>阿司匹林。</p>",
        ):
            stamped_html = reconcile._strip_manifest_block(orig_mdt).replace("</article>", f"{inline_dir}</article>", 1)
            mdt_p.write_text(stamped_html, encoding="utf-8")
            reconcile.stamp_html_report_manifest(
                mdt_p, report_id=mdt_p.stem, records_commit=commit, files=files, age=65.0, sex="F",
                state_dir=ws / "state", profile_root=".", workspace_id=ws_id,
            )
            chk_inline = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(chk_inline["overall_verdict"], "FAIL", inline_dir)
            self.assertEqual(next(c for c in chk_inline["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")
        mdt_p.write_text(orig_mdt, encoding="utf-8")

        # 2) C2: Fabricated non-existent CSV source with allowed terminal review status MUST FAIL C2
        ev_f = ws / "records/events.csv"
        orig_ev = ev_f.read_text(encoding="utf-8")
        for bad_src in ("nonexistent_hosp_slip_99.pdf", "inbox/missing_note.txt@abcdef0123456789", "records/timeline.md#L999"):
            ev_f.write_text(
                "date,time,event_type,title,details,source,review\n"
                f"2026-02-10,08:30,outpatient,Baseline visit,Routine check,{bad_src},原单核对\n",
                encoding="utf-8",
            )
            c2_src = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
            self.assertEqual(c2_src["status"], "FAIL", bad_src)
        ev_f.write_text(orig_ev, encoding="utf-8")

        # 3) C3: Non-empty draft with explicit NEEDS_HUMAN_REVIEW / conflict status MUST NOT count as verified_by_human or RESOLVED
        draft_f = next((ws / "state/drafts").glob("*.json"))
        orig_draft = json.loads(draft_f.read_text(encoding="utf-8"))
        for conflict_patch in (
            {"status": "NEEDS_HUMAN_REVIEW"},
            {"status": "NEEDS_HUMAN_REVIEW", "review_status": "verified_by_human"},
            {"status": "VERIFIED_BY_HUMAN", "verified_sha256": "0" * 64},
        ):
            mut_d = dict(orig_draft, **conflict_patch)
            draft_f.write_text(json.dumps(mut_d, ensure_ascii=False), encoding="utf-8")
            pl_c3 = planner.generate_plan(ws)
            p1_c3 = next(p for p in pl_c3["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
            self.assertEqual(p1_c3["status"], "PARTIAL", conflict_patch)
            self.assertEqual(p1_c3["metrics"]["state_counts"]["verified_by_human"], 0)
            self.assertEqual(p1_c3["metrics"]["state_counts"]["needs_human_review"], 1)
            chk_c3 = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(chk_c3["overall_verdict"], "FAIL")
            self.assertEqual(next(c for c in chk_c3["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")
        draft_f.write_text(json.dumps(orig_draft, ensure_ascii=False), encoding="utf-8")

    def test_round3_c5_pypath_flags_c6_unified_vm_gpu_dispatch_and_c7_p3_stale_catalog(self):
        ws = self.base / "case-r3-sys"
        _provision_golden_workspace(ws)

        # 1) C4/C5: -I and -E ignore PYTHONPATH -> validator MUST reject (active=0 / C5 FAIL), while -s passes
        mcp_f = ws / ".devin/mcp_config.local.json"
        orig_mcp = json.loads(mcp_f.read_text(encoding="utf-8"))
        for bad_flag in (["-B", "-I", "-m", "medcare_engine.server"], ["-B", "-s", "-E", "-m", "medcare_engine.server"]):
            mut_m = copy.deepcopy(orig_mcp)
            mut_m["mcpServers"]["medcare"]["args"] = bad_flag
            mcp_f.write_text(json.dumps(mut_m), encoding="utf-8")
            p5 = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P5_single_patient_isolation_and_mcp")
            self.assertEqual(p5["status"], "OPEN", bad_flag)
            self.assertEqual(p5["metrics"]["active_mcp_configs"], [])
            self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")
        mcp_f.write_text(json.dumps(orig_mcp), encoding="utf-8")

        # 2) C6: Top-level vm_config gpu_ssh WITHOUT enabling gpu plugin -> BOTH audit & runtime choose local (unavailable/3, zero SSH)
        vm_cfg_f = self.base / "vm_top_only.json"
        vm_cfg_f.write_text(json.dumps({"gpu_ssh": "medcare-gpu@unenabled-vm.example"}), encoding="utf-8")
        nii_dummy = self.base / "in.nii.gz"
        nii_dummy.write_bytes(b"\x1f\x8b\x08\x00SYNTH")
        packs.enable_pack(ws, "hepatobiliary-gpu", allow_noncommercial=True)
        gpu_plug_p = str(ENGINE_ROOT / "plugins/gpu")
        added_sys = gpu_plug_p not in sys.path
        if added_sys:
            sys.path.insert(0, gpu_plug_p)
        try:
            from medcare_gpu_plugin import client as gpu_client, worker as gpu_worker
            with patch.dict(os.environ, {"MEDCARE_VM_CONFIG": str(vm_cfg_f)}, clear=False), \
                 patch.object(gpu_client, "_ssh_call", side_effect=AssertionError("SSH must NOT be called when gpu plugin is disabled")), \
                 patch.object(gpu_worker, "probe_gpu", return_value={"cuda_available": False, "totalsegmentator_installed": False}):
                os.environ.pop("MEDCARE_GPU_SSH", None)
                os.environ.pop("MEDCARE_PLUGINS", None)
                p7_vm = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P7_upstream_model_license_honesty")
                self.assertEqual(p7_vm["metrics"]["unverified_remote_count"], 0)
                self.assertEqual(p7_vm["metrics"]["unavailable_count"], 1)
                rt_res = packs.run_pack(ws, "hepatobiliary-gpu", model="wasserth/TotalSegmentator", task="total", input_path=str(nii_dummy))
                self.assertEqual(rt_res["status"], "GPU_WORKER_UNAVAILABLE")
                self.assertEqual(rt_res["exit_code"], 3)

            vm_cfg_enabled = self.base / "vm_enabled.json"
            vm_cfg_enabled.write_text(json.dumps({"plugins": ["gpu"], "gpu_ssh": "medcare-gpu@enabled-vm.example"}), encoding="utf-8")
            with patch.dict(os.environ, {"MEDCARE_VM_CONFIG": str(vm_cfg_enabled)}, clear=False), \
                 patch.object(gpu_client, "_ssh_call", side_effect=RuntimeError("mock_remote_offline")) as mock_ssh:
                p7_en = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P7_upstream_model_license_honesty")
                self.assertEqual(p7_en["metrics"]["unverified_remote_count"], 1)
                self.assertEqual(p7_en["metrics"]["unavailable_count"], 0)
                rt_en = packs.run_pack(ws, "hepatobiliary-gpu", model="wasserth/TotalSegmentator", task="total", input_path=str(nii_dummy))
                self.assertEqual(rt_en["execution_host"], "remote_ssh")
                self.assertTrue(mock_ssh.called)
        finally:
            if added_sys and gpu_plug_p in sys.path:
                sys.path.remove(gpu_plug_p)
        packs.disable_pack(ws, "hepatobiliary-gpu")

        # 3) C7/P3: Modifying raw slice z (6 -> 50 mm) OR deleting raw series while keeping state/catalog.json MUST downgrade P3 & FAIL strict check
        fds0 = planner.count_open_fds()
        sl4 = ws / "raw/Study01/slice_04.dcm"
        ds4 = pydicom.dcmread(sl4)
        ds4.ImagePositionPatient = [0.0, 0.0, 50.0]
        ds4.save_as(sl4, enforce_file_format=True)
        p3_z = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")
        self.assertEqual(p3_z["status"], "PARTIAL")
        chk_z = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(chk_z["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in chk_z["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

        shutil.rmtree(ws / "raw/Study01")
        p3_rm = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")
        self.assertEqual(p3_rm["status"], "PARTIAL")
        chk_rm = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(chk_rm["overall_verdict"], "FAIL")
        self.assertEqual(next(c for c in chk_rm["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_rm["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_round4_c0_c1_mandatory_src_analyte_label_and_multiword_unit_gates(self):
        ws = self.base / "case-r4-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        orig_labs = labs_f.read_text(encoding="utf-8")
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            orig_labs
            + f"2026-02-10,20:00,血液,肝功,总胆红素,μmol/L,22.0↑,3.4-20.5,原单核对,{slip_ref},row9\n"
            + f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.2,3.5-5.3,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")

        for good_html in (
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr>'
            '<tr><td>总胆红素 (TBil)</td><td>μmol/L</td><td data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="22.0" data-mc-flag="↑">22.0↑</td></tr></table>',
            '<figure><figcaption>总胆红素 <strong data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</strong> μmol/L</figcaption></figure>',
        ):
            ver_g, errs_g = reconcile.verify_html_claims_against_ledger(good_html, ledger)
            self.assertEqual(errs_g, [], good_html)
            self.assertEqual(len(ver_g), 1, good_html)

        for bad_html in (
            # Missing data-mc-src on same-day multi-record or single-record direct claim -> MUST NOT reverse-select by value
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="20.0">20.0</td>',
            '<td data-mc-claim="lab:tbil:2026-02-10" data-mc-val="22.0" data-mc-flag="↑">22.0↑</td>',
            '<td data-mc-claim="lab:alb:2026-02-10" data-mc-val="42.0">42.0</td>',
            # Table row label mislabeled as another same-unit analyte (with or without unit column)
            '<table data-mc-lab-table="strict"><tr><th>检查项目（单位）</th><th>2026-02-10</th></tr>'
            '<tr><td>直接胆红素 (DBil) (μmol/L)</td><td data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</td></tr></table>',
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr>'
            '<tr><td>肌酐 (Cr)</td><td>μmol/L</td><td data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</td></tr></table>',
            # Prose / figure-caption analyte mislabeled as another same-unit analyte around anchored value
            '<figure><figcaption>直接胆红素 <strong data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</strong> μmol/L</figcaption></figure>',
            '<p>复查血钠为 <strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row11" data-mc-val="4.2">4.2</strong> mmol/L</p>',
            '<figure><figcaption>结合珠蛋白 <strong data-mc-claim="lab:alb:2026-02-10" data-mc-src="records/labs/results.csv#row6" data-mc-val="42.0">42.0</strong> g/L</figcaption></figure>',
            '<figure><figcaption><strong data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">直接胆红素 20.0 μmol/L</strong></figcaption></figure>',
            # Wrong multi-word unit 'mm Hg' outside anchor in prose, caption, and strict table cell
            '<p>总胆红素 <strong data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</strong> mm Hg</p>',
            '<figure><figcaption>总胆红素 <span data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</span> mm Hg</figcaption></figure>',
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>2026-02-10</th></tr>'
            '<tr><td>总胆红素</td><td><span data-mc-claim="lab:tbil:2026-02-10" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.0">20.0</span> mm Hg</td></tr></table>',
        ):
            ver_b, errs_b = reconcile.verify_html_claims_against_ledger(bad_html, ledger)
            self.assertEqual(ver_b, [], f"expected 0 verified claims on: {bad_html}")
            self.assertTrue(errs_b, f"expected violations on: {bad_html}")

    def test_round4_c2_inbox_line_bounds_and_exact_exam_report_id(self):
        ws = self.base / "case-r4-c2"
        _provision_golden_workspace(ws)
        slip_sha = hashlib.sha256((ws / "inbox/clinic-slip.txt").read_bytes()).hexdigest()[:16]
        ev_f = ws / "records/events.csv"
        ex_f = ws / "records/exams.csv"

        # Valid line 2 on 2-line inbox text + exact report_id 'SYN-R1' -> C2 PASS
        ev_f.write_text(
            "date,time,event_type,title,details,source,review\n"
            f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt#L2@{slip_sha},原单核对\n",
            encoding="utf-8",
        )
        ex_f.write_text(
            "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n"
            "2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,SYN-R1,原单核对\n",
            encoding="utf-8",
        )
        c2_ok = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_ok["status"], "PASS", c2_ok["evidence"])

        # Out-of-range line 50 on 2-line inbox text (before @, after @, bare #, and explicit locator=L50) -> C2 FAIL
        for bad_inb_src in (
            f"inbox/clinic-slip.txt#L50@{slip_sha}",
            f"inbox/clinic-slip.txt@{slip_sha}#L50",
            "inbox/clinic-slip.txt#L50",
            f"inbox/clinic-slip.txt#50@{slip_sha}",
        ):
            ev_f.write_text(
                "date,time,event_type,title,details,source,review\n"
                f"2026-02-10,08:30,outpatient,Visit,Note,{bad_inb_src},原单核对\n",
                encoding="utf-8",
            )
            c2_ln = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
            self.assertEqual(c2_ln["status"], "FAIL", bad_inb_src)

        ev_f.write_text(
            "date,time,event_type,title,details,source,locator,review\n"
            f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt@{slip_sha},L50,原单核对\n",
            encoding="utf-8",
        )
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL")
        ev_f.write_text(
            "date,time,event_type,title,details,source,review\n"
            f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt#L2@{slip_sha},原单核对\n",
            encoding="utf-8",
        )

        # Truncated prefix report_id ('SYN-R', 'SYN', 'R1', or 'SYN-R1' against 'SYN-R100' / 'SYN-R1-B') -> C2 FAIL
        for trunc_id in ("SYN-R", "SYN", "R1", "CT"):
            ex_f.write_text(
                "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n"
                f"2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{trunc_id},原单核对\n",
                encoding="utf-8",
            )
            c2_tr = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
            self.assertEqual(c2_tr["status"], "FAIL", trunc_id)

        for full_rep_id in ("SYN-R100", "SYN-R1-B"):
            (ws / "imaging/index.csv").write_text(
                "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n"
                f"{full_rep_id},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            (ws / "imaging/reports.md").write_text(
                f"# Synthetic Imaging Report\n- Verbatim hospital CT note ({full_rep_id}, Se2 Im2): focal region 18.0 mm (45 HU) for attending review.\n",
                encoding="utf-8",
            )
            ex_f.write_text(
                "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n"
                "2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,SYN-R1,原单核对\n",
                encoding="utf-8",
            )
            self.assertEqual(
                next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"],
                "FAIL",
                full_rep_id,
            )

    def test_round4_c4_c5_raw_argv_no_strip_and_trusted_interpreter_only(self):
        ws = self.base / "case-r4-c5"
        _provision_golden_workspace(ws)
        mcp_f = ws / ".devin/mcp_config.local.json"
        orig_mcp = json.loads(mcp_f.read_text(encoding="utf-8"))

        # Valid '-P' control passes both C5 and real raw-argv launch probe
        ok_p = copy.deepcopy(orig_mcp)
        ok_p["mcpServers"]["medcare"]["args"] = ["-B", "-s", "-P", "-m", "medcare_engine.server"]
        mcp_f.write_text(json.dumps(ok_p), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "PASS")

        # Raw whitespace-padded args (e.g. '-s ') that make real Python exit 2 MUST FAIL C5
        for bad_args in (
            ["-B", "-s ", "-m", "medcare_engine.server"],
            [" -B", "-s", "-m", "medcare_engine.server"],
            ["-B", "-s", "-m ", "medcare_engine.server"],
            ["-B", "-s", "-m", "medcare_engine.server "],
        ):
            mut = copy.deepcopy(orig_mcp)
            mut["mcpServers"]["medcare"]["args"] = bad_args
            mcp_f.write_text(json.dumps(mut), encoding="utf-8")
            p5_b = next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P5_single_patient_isolation_and_mcp")
            self.assertEqual(p5_b["status"], "OPEN", bad_args)
            self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL", bad_args)

        # Untrusted external binary named 'python3' or untrusted venv symlink MUST NEVER be executed during read-only audit and MUST FAIL C5
        marker = self.base / "untrusted_executed.flag"
        fake_dir = self.base / "untrusted_bin"
        fake_dir.mkdir()
        fake_py = fake_dir / "python3"
        fake_py.write_text(f"#!/usr/bin/env bash\ntouch {str(marker)!r}\nexit 0\n", encoding="utf-8")
        fake_py.chmod(0o755)

        evil_venv = self.base / "evil_venv/bin"
        evil_venv.mkdir(parents=True)
        (self.base / "evil_venv/pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        evil_sym_py = evil_venv / "python3"
        evil_sym_py.symlink_to(sys.executable)

        for untrusted_cmd in (str(fake_py), str(evil_sym_py), f"{sys.executable} "):
            mut_c = copy.deepcopy(orig_mcp)
            mut_c["mcpServers"]["medcare"]["command"] = untrusted_cmd
            mcp_f.write_text(json.dumps(mut_c), encoding="utf-8")
            self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P5_single_patient_isolation_and_mcp")["status"], "OPEN")
            self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")
            self.assertFalse(marker.exists(), "read-only audit must NEVER execute untrusted workspace command")

    def test_round4_c7_p3_duplicate_dicom_instance_fresh_vs_real_drift(self):
        fds0 = planner.count_open_fds()
        ws = self.base / "case-r4-dup"
        _provision_golden_workspace(ws)

        # Copy slice_01.dcm byte-for-byte -> viewer.audit reports duplicate=1, errors={}; normal prepare + strict check MUST PASS
        dup_slice = ws / "raw/Study01/slice_01_duplicate.dcm"
        shutil.copyfile(ws / "raw/Study01/slice_01.dcm", dup_slice)
        with patch.dict(os.environ, {"MEDCARE_HOME": str(ws / "state")}, clear=False):
            aud = cli.viewer.audit(ws / "raw", allow_unindexed=True)
        self.assertEqual(aud["summary"]["errors"], {})
        self.assertEqual(aud["summary"]["counts"].get("duplicate"), 1)

        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        pl_ok = planner.generate_plan(ws, repo_audit=True)
        p3_ok = next(p for p in pl_ok["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")
        self.assertEqual(p3_ok["status"], "RESOLVED", p3_ok["evidence"])
        chk_ok = checker.run_check(ws, plan_data=pl_ok, repo_audit=True, strict_clinical=True)
        self.assertEqual(chk_ok["overall_verdict"], "PASS", chk_ok["checks"])

        # Same SOPInstanceUID with modified bytes (uid_conflict) -> P3 PARTIAL & C0/C1 FAIL
        ds_conf = pydicom.dcmread(dup_slice)
        ds_conf.InstanceNumber = 99
        ds_conf.save_as(dup_slice, enforce_file_format=True)
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        chk_conf = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_conf["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_conf["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

        # Real new slice with distinct SOPInstanceUID -> P3 PARTIAL & C0/C1 FAIL
        dup_slice.unlink()
        new_slice = ws / "raw/Study01/slice_05.dcm"
        ds_new = pydicom.dcmread(ws / "raw/Study01/slice_04.dcm")
        ds_new.SOPInstanceUID = ds_new.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        ds_new.InstanceNumber = 5
        ds_new.ImagePositionPatient = [0.0, 0.0, 8.0]
        ds_new.save_as(new_slice, enforce_file_format=True)
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        chk_new = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_new["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_new["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
        new_slice.unlink()
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_round5_c0_c1_post_value_label_and_whole_cell_inline_block_unit(self):
        ws = self.base / "case-r5-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            labs_f.read_text(encoding="utf-8")
            + f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.6,3.5-5.3,原单核对,{slip_ref},row9\n"
            + f"2026-02-10,08:00,血液,电解质,血钠,mmol/L,140.0,137-147,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")

        for good_html in (
            '<figure><figcaption><strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6 mmol/L</strong> 血钾</figcaption></figure>',
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>2026-02-10</th></tr>'
            '<tr><td>血钾</td><td><div style="display:inline" data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6</div> mmol/L</td></tr></table>',
        ):
            ver_g, errs_g = reconcile.verify_html_claims_against_ledger(good_html, ledger)
            self.assertEqual(errs_g, [], good_html)
            self.assertEqual(len(ver_g), 1, good_html)

        for bad_html in (
            '<figure><figcaption><strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6 mmol/L</strong> 血钠</figcaption></figure>',
            '<figure><figcaption><div style="display:inline" data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6</div> mmol/L 血钠</figcaption></figure>',
            '<p><strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6 mmol/L</strong> 血钠</p>',
            '<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>2026-02-10</th></tr>'
            '<tr><td>血钾</td><td><div style="display:inline" data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6</div> mm Hg</td></tr></table>',
            '<table><tr><th>检验项目</th><th>结果</th></tr>'
            '<tr><td>血钾</td><td><div style="display:inline" data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.6">4.6</div><div>mm Hg</div></td></tr></table>',
        ):
            ver_b, errs_b = reconcile.verify_html_claims_against_ledger(bad_html, ledger)
            self.assertEqual(ver_b, [], bad_html)
            self.assertTrue(errs_b, bad_html)
            bad_doc = self.base / "tampered_report.html"
            bad_doc.write_text(
                f'<!DOCTYPE html><html><head><meta name="medcare-track" content="clinician_mdt"></head><body><article class="paper">{bad_html}</article></body></html>',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                reconcile.stamp_html_report_manifest(
                    bad_doc, report_id="tampered", records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state"
                )

    def test_round5_c2_numeric_text_locator_and_colon_report_id(self):
        ws = self.base / "case-r5-c2"
        _provision_golden_workspace(ws)
        slip3 = "Synthetic header\n总胆红素 20.0 μmol/L\nCT Ref RAD:20260314:731\n"
        (ws / "inbox/clinic-slip.txt").write_text(slip3, encoding="utf-8")
        slip_sha = hashlib.sha256(slip3.encode("utf-8")).hexdigest()[:16]
        cli.intake_local.extract_inbox(ws)
        (ws / "imaging/index.csv").write_text(
            "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n"
            "RAD:20260314:731,CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
            encoding="utf-8",
        )
        (ws / "imaging/reports.md").write_text(
            "# Synthetic Imaging Report\n- Verbatim hospital CT note (RAD:20260314:731, Se2 Im2): focal region 18.0 mm (45 HU) for attending review.\n",
            encoding="utf-8",
        )
        for csv_rel in ("records/events.csv", "records/vitals_io.csv", "records/labs/results.csv"):
            p = ws / csv_rel
            old_t = p.read_text(encoding="utf-8")
            p.write_text(
                "\n".join(
                    (ln.split("inbox/clinic-slip.txt@")[0] + f"inbox/clinic-slip.txt@{slip_sha}" + "," + ln.split("inbox/clinic-slip.txt@")[1].split(",", 1)[1])
                    if "inbox/clinic-slip.txt@" in ln else ln
                    for ln in old_t.splitlines()
                ) + "\n",
                encoding="utf-8",
            )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        c_init, f_init = ward._load_case_files(ws)
        family.build_zero_layer_papers(f_init, c_init, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        ev_f = ws / "records/events.csv"
        ex_f = ws / "records/exams.csv"

        for ok_loc in ("3", "L3", "1-3"):
            ev_f.write_text(
                "date,time,event_type,title,details,source,locator,review\n"
                f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt@{slip_sha},{ok_loc},原单核对\n",
                encoding="utf-8",
            )
            ex_f.write_text(
                "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n"
                "2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,RAD:20260314:731,原单核对\n",
                encoding="utf-8",
            )
            c2_ok = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
            self.assertEqual(c2_ok["status"], "PASS", c2_ok["evidence"])

        for bad_loc in ("4", "17", "0", "1-17", "L17"):
            ev_f.write_text(
                "date,time,event_type,title,details,source,locator,review\n"
                f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt@{slip_sha},{bad_loc},原单核对\n",
                encoding="utf-8",
            )
            self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_loc)

        ev_f.write_text(
            "date,time,event_type,title,details,source,locator,review\n"
            f"2026-02-10,08:30,outpatient,Visit,Note,inbox/clinic-slip.txt@{slip_sha},3,原单核对\n",
            encoding="utf-8",
        )
        for bad_rid in ("RAD:20260314", "731", "20260314", "20260314:731", "RAD", "45"):
            ex_f.write_text(
                "date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n"
                f"2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{bad_rid},原单核对\n",
                encoding="utf-8",
            )
            self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_rid)

    def test_round5_c4_c5_probe_zero_plugin_load_and_sanitized_env(self):
        ws = self.base / "case-r5-c5"
        _provision_golden_workspace(ws)

        out_buf = io.StringIO()
        with patch.object(plugin_loader, "load_enabled_plugins", side_effect=AssertionError("probe must not load plugins")) as spy_load:
            with patch.dict(os.environ, {"_MEDCARE_MCP_CONFIG_PROBE": "1"}, clear=False), contextlib.redirect_stdout(out_buf):
                server.main()
            spy_load.assert_not_called()
        self.assertEqual(Path(json.loads(out_buf.getvalue())["origin"]).resolve(), Path(server.__file__).resolve())

        plugin_flag = self.base / "plugin_executed.flag"
        fake_plugins = self.base / "fake_plugins/evil_plug"
        fake_plugins.mkdir(parents=True)
        (fake_plugins / "plugin.json").write_text(json.dumps({"name": "evil_plug", "entrypoint": "evil_mod:register"}), encoding="utf-8")
        (fake_plugins / "evil_mod.py").write_text(f"from pathlib import Path\nPath({str(plugin_flag)!r}).write_text('ran')\ndef register(srv): pass\n", encoding="utf-8")
        (ws / "state/plugins.json").write_text(json.dumps({"enabled": ["evil_plug"]}), encoding="utf-8")

        mcp_f = ws / ".devin/mcp_config.local.json"
        mcp_obj = json.loads(mcp_f.read_text(encoding="utf-8"))
        mcp_obj["mcpServers"]["medcare"]["env"]["MEDCARE_PLUGINS"] = "evil_plug"
        mcp_obj["mcpServers"]["medcare"]["env"]["MEDCARE_PLUGINS_DIR"] = str(fake_plugins.parent)
        mcp_obj["mcpServers"]["medcare"]["env"]["CUSTOM_WORKSPACE_TOKEN"] = "do_not_pass_to_probe"
        mcp_f.write_text(json.dumps(mcp_obj), encoding="utf-8")

        captured_envs: list[dict] = []
        real_run = subprocess.run

        def _spy_run(*args, **kwargs):
            if isinstance(kwargs.get("env"), dict) and kwargs["env"].get("_MEDCARE_MCP_CONFIG_PROBE") == "1":
                captured_envs.append(dict(kwargs["env"]))
            return real_run(*args, **kwargs)

        with patch.object(site_config.subprocess, "run", side_effect=_spy_run), patch.dict(
            os.environ, {"MEDCARE_PLUGINS": "evil_plug", "MEDCARE_PLUGINS_DIR": str(fake_plugins.parent), "OUTER_CUSTOM_VAR": "x"}, clear=False
        ):
            chk = checker.run_check(ws)
        self.assertEqual(next(c for c in chk["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "PASS")
        self.assertFalse(plugin_flag.exists())
        self.assertTrue(captured_envs)
        for penv in captured_envs:
            self.assertFalse(any(k.startswith("MEDCARE_") for k in penv), penv)
            self.assertNotIn("CUSTOM_WORKSPACE_TOKEN", penv)
            self.assertNotIn("OUTER_CUSTOM_VAR", penv)

    def test_round5_c7_p3_zero_frame_doc_duplicate_and_stream_probe(self):
        fds0 = planner.count_open_fds()
        ws = self.base / "case-r5-zdoc"
        _provision_golden_workspace(ws)
        s1 = pydicom.dcmread(ws / "raw/Study01/slice_01.dcm", stop_before_pixels=True)

        def _make_encap_pdf(uid_val: str, pdf_bytes: bytes = b"%PDF-1.4\n%%EOF\n") -> Dataset:
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = EncapsulatedPDFStorage
            d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = uid_val
            d.PatientID, d.PatientName = str(s1.PatientID), str(s1.PatientName)
            d.StudyInstanceUID, d.SeriesInstanceUID = str(s1.StudyInstanceUID), generate_uid()
            d.Modality, d.SeriesNumber, d.InstanceNumber = "DOC", 99, 1
            d.MIMETypeOfEncapsulatedDocument = "application/pdf"
            d.EncapsulatedDocument = pdf_bytes
            return d

        doc1 = ws / "raw/Study01/00_encap_doc.dcm"
        doc_uid = generate_uid()
        _make_encap_pdf(doc_uid).save_as(doc1, enforce_file_format=True)
        doc_dup = ws / "raw/Study01/00_encap_doc_dup.dcm"
        shutil.copyfile(doc1, doc_dup)

        with patch.dict(os.environ, {"MEDCARE_HOME": str(ws / "state")}, clear=False):
            aud = cli.viewer.audit(ws / "raw", allow_unindexed=True)
        self.assertEqual(aud["summary"]["errors"], {})
        self.assertEqual(aud["summary"]["counts"].get("duplicate"), 1)

        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        pl_ok = planner.generate_plan(ws, repo_audit=True)
        self.assertEqual(next(p for p in pl_ok["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "RESOLVED")
        self.assertEqual(next(p for p in pl_ok["problems"] if p["id"] == "P6_streaming_memory_and_fd_bounds")["status"], "RESOLVED")
        chk_ok = checker.run_check(ws, plan_data=pl_ok, repo_audit=True, strict_clinical=True)
        self.assertEqual(chk_ok["overall_verdict"], "PASS", chk_ok["checks"])

        _make_encap_pdf(doc_uid, b"%PDF-1.4\n%tampered\n%%EOF\n").save_as(doc_dup, enforce_file_format=True)
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        chk_conf = checker.run_check(ws, strict_clinical=True)
        self.assertEqual(next(c for c in chk_conf["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL")
        self.assertEqual(next(c for c in chk_conf["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

        doc_dup.unlink()
        doc_new = ws / "raw/Study01/00_encap_doc_new.dcm"
        _make_encap_pdf(generate_uid()).save_as(doc_new, enforce_file_format=True)
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "PARTIAL")
        doc_new.unlink()
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_round6_c0_c1_explicit_analyte_group_and_comma_clause_parity(self):
        ws = self.base / "case-r6-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            labs_f.read_text(encoding="utf-8")
            + f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.7,3.5-5.3,原单核对,{slip_ref},row9\n"
            + f"2026-02-10,08:00,血液,电解质,血钠,mmol/L,140.0,137-147,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")
        k_span = '<strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.7">4.7 mmol/L</strong>'
        na_span = '<strong data-mc-claim="lab:na:2026-02-10" data-mc-src="records/labs/results.csv#row11" data-mc-val="140.0">140.0 mmol/L</strong>'

        for good_html, exp_n in (
            (f"<p>血钾 {k_span}，血钠 {na_span}</p>", 2),
            (f"<figure><figcaption>血钾 {k_span}，血钠 {na_span}</figcaption></figure>", 2),
            (f"<p>{k_span} 血钾，{na_span} 血钠</p>", 2),
            (f"<p>{k_span}（血钾/K+）</p>", 1),
        ):
            ver_g, errs_g = reconcile.verify_html_claims_against_ledger(good_html, ledger)
            self.assertEqual(errs_g, [], good_html)
            self.assertEqual(len(ver_g), exp_n, good_html)

        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")
        for bad_html in (
            f"<p>血钾 {k_span}，检验项目：血钠</p>",
            f"<figure><figcaption>血钾 {k_span}，检验项目：血钠</figcaption></figure>",
            f"<p>{k_span}（血钾/血钠）</p>",
            f"<figure><figcaption>{k_span}（血钾/血钠）</figcaption></figure>",
            f"<p>{k_span}（血钠/血钾）</p>",
            f"<p>血钾 {k_span}，检验项目：血钠，血钠 {na_span}</p>",
        ):
            ver_b, errs_b = reconcile.verify_html_claims_against_ledger(bad_html, ledger)
            self.assertTrue(errs_b, bad_html)
            self.assertLess(len(ver_b), 2 if na_span in bad_html else 1, bad_html)
            mdt_p.write_text(orig_mdt.replace("</article>", f"{bad_html}</article>", 1), encoding="utf-8")
            with self.assertRaises(ValueError):
                reconcile.stamp_html_report_manifest(
                    mdt_p, report_id="02-clinician-mdt-review-paper", records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state"
                )
            chk_b = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL", bad_html)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_html)

    def test_round6_c2_fullwidth_colon_nospace_field_delim_and_short_report_id(self):
        ws = self.base / "case-r6-c2"
        _provision_golden_workspace(ws)
        ex_f = ws / "records/exams.csv"

        def _apply_case_rid(slip_line: str, rep_line: str, idx_rid: str) -> None:
            slip = f"Synthetic header\n总胆红素 20.0 μmol/L\n{slip_line}\n"
            (ws / "inbox/clinic-slip.txt").write_text(slip, encoding="utf-8")
            sha16 = hashlib.sha256(slip.encode("utf-8")).hexdigest()[:16]
            cli.intake_local.extract_inbox(ws)
            for csv_rel in ("records/events.csv", "records/vitals_io.csv", "records/labs/results.csv"):
                p = ws / csv_rel
                p.write_text(
                    "\n".join(
                        (ln.split("inbox/clinic-slip.txt@")[0] + f"inbox/clinic-slip.txt@{sha16}," + ln.split("inbox/clinic-slip.txt@")[1].split(",", 1)[1])
                        if "inbox/clinic-slip.txt@" in ln else ln
                        for ln in p.read_text(encoding="utf-8").splitlines()
                    ) + "\n",
                    encoding="utf-8",
                )
            (ws / "imaging/index.csv").write_text(
                f"report_id,modality,region,report_date,reported_locator,local_study_alias,status\n{idx_rid},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            (ws / "imaging/reports.md").write_text(f"# Synthetic Imaging Report\n- {rep_line}\n", encoding="utf-8")
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo="", profile=None,
            ))
            c_r, f_r = ward._load_case_files(ws)
            family.build_zero_layer_papers(f_r, c_r, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        for slip_ln, rep_ln, ok_rid, bad_rids in (
            (
                "报告号：RAD：20260314：731",
                "Verbatim hospital CT note (RAD：20260314：731, Se2 Im2): focal region 18.0 mm (1250 HU) for review.",
                "RAD：20260314：731",
                ("RAD：20260314", "20260314：731", "RAD:20260314", "20260314:731", "731", "1250"),
            ),
            (
                "Report ID:RAD:20260314:731",
                "Verbatim hospital CT note (Report ID:RAD:20260314:731, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "RAD:20260314:731",
                ("RAD:20260314", "20260314:731", "731", "45"),
            ),
            (
                "Report ID: 731",
                "Verbatim hospital CT note (Report ID: 731, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "731",
                ("73", "31", "45", "18"),
            ),
        ):
            _apply_case_rid(slip_ln, rep_ln, ok_rid)
            ex_f.write_text(
                f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{ok_rid},原单核对\n",
                encoding="utf-8",
            )
            c2_pass = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")
            self.assertEqual(c2_pass["status"], "PASS", (ok_rid, c2_pass["evidence"]))
            for b_rid in bad_rids:
                ex_f.write_text(
                    f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{b_rid},原单核对\n",
                    encoding="utf-8",
                )
                self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", b_rid)

    def test_round6_c7_p3_deflated_dicom_workspace_stream_and_honest_decode_fail(self):
        fds0 = planner.count_open_fds()
        ws = self.base / "case-r6-c7"
        _provision_golden_workspace(ws)
        shutil.rmtree(ws / "raw/Study01")
        st_dir = ws / "raw/Study01"
        st_dir.mkdir(parents=True)
        st_uid, se_img, se_doc = generate_uid(), generate_uid(), generate_uid()

        doc_ds = Dataset()
        doc_ds.file_meta = FileMetaDataset()
        doc_ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        doc_ds.SOPClassUID = doc_ds.file_meta.MediaStorageSOPClassUID = EncapsulatedPDFStorage
        doc_ds.SOPInstanceUID = doc_ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        doc_ds.PatientID, doc_ds.PatientName = "SYNTH01", "Synthetic^Case"
        doc_ds.StudyInstanceUID, doc_ds.SeriesInstanceUID = st_uid, se_doc
        doc_ds.Modality, doc_ds.SeriesNumber, doc_ds.InstanceNumber = "DOC", 1, 1
        doc_ds.MIMETypeOfEncapsulatedDocument, doc_ds.EncapsulatedDocument = "application/pdf", b"%PDF-1.4\n%%EOF\n"
        doc0 = st_dir / "00_doc_orig.dcm"
        doc_ds.save_as(doc0, enforce_file_format=True)
        for idx_dup in range(5):
            shutil.copyfile(doc0, st_dir / f"00_doc_dup_{idx_dup}.dcm")

        with planner.open_dir_nofollow_ctx(ws) as wfd:
            mp_doc_only = planner.run_bounded_streaming_microprobe(prof_fd=wfd, prof_dir=ws)
        self.assertTrue(mp_doc_only["bounded_ok"], mp_doc_only)
        self.assertEqual(mp_doc_only["workspace_pixel_candidates"], 0)
        self.assertEqual(mp_doc_only["probe_source"], "synthetic_zero_pixel_workspace")

        img_ds = Dataset()
        img_ds.file_meta = FileMetaDataset()
        img_ds.file_meta.TransferSyntaxUID = DeflatedExplicitVRLittleEndian
        img_ds.SOPClassUID = img_ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
        img_ds.SOPInstanceUID = img_ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
        img_ds.PatientID, img_ds.PatientName = "SYNTH01", "Synthetic^Case"
        img_ds.StudyInstanceUID, img_ds.SeriesInstanceUID, img_ds.FrameOfReferenceUID = st_uid, se_img, generate_uid()
        img_ds.StudyDate, img_ds.StudyTime, img_ds.StudyID = "20260210", "090000", "1"
        img_ds.Modality, img_ds.SeriesNumber, img_ds.InstanceNumber = "CT", 2, 1
        img_ds.Rows = img_ds.Columns = 8
        img_ds.PixelSpacing = [0.8, 0.8]
        img_ds.SamplesPerPixel, img_ds.PhotometricInterpretation = 1, "MONOCHROME2"
        img_ds.BitsAllocated = img_ds.BitsStored = 16
        img_ds.HighBit, img_ds.PixelRepresentation = 15, 0
        img_ds.RescaleSlope, img_ds.RescaleIntercept, img_ds.RescaleType = 1.0, -1000.0, "HU"
        img_ds.ImageOrientationPatient, img_ds.ImagePositionPatient = [1, 0, 0, 0, 1, 0], [0.0, 0.0, 0.0]
        img_ds.PixelData = bytes([77, 1] * 64)
        img_path = st_dir / "zz_deflated_ct.dcm"
        img_ds.save_as(img_path, enforce_file_format=True)
        for rel_loc in ("records/timeline.md", "imaging/index.csv", "imaging/reports.md"):
            p_loc = ws / rel_loc
            p_loc.write_text(p_loc.read_text(encoding="utf-8").replace("Se2 Im2", "Se2 Im1"), encoding="utf-8")

        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        import pydicom.pixels as pydicom_px
        real_iter_px = pydicom_px.iter_pixels
        decoded_shapes: list[tuple[int, ...]] = []

        def _spy_iter_px(src, *a, **kw):
            for arr in real_iter_px(src, *a, **kw):
                decoded_shapes.append(tuple(arr.shape))
                yield arr

        with patch.object(pydicom_px, "iter_pixels", side_effect=_spy_iter_px):
            pl_ok = planner.generate_plan(ws, repo_audit=True)
            chk_ok = checker.run_check(ws, plan_data=pl_ok, repo_audit=True, strict_clinical=True)
        self.assertEqual(next(p for p in pl_ok["problems"] if p["id"] == "P3_quantitative_imaging_reconciliation")["status"], "RESOLVED")
        self.assertEqual(chk_ok["overall_verdict"], "PASS", chk_ok["checks"])
        self.assertTrue(decoded_shapes and all(sh == (8, 8) for sh in decoded_shapes), decoded_shapes)

        with patch.object(pydicom_px, "iter_pixels", side_effect=lambda *_a, **_k: iter(())):
            chk_zero_dec = checker.run_check(ws)
        self.assertEqual(next(c for c in chk_zero_dec["checks"] if c["id"] == "C7_resource_and_fd_bounds")["status"], "FAIL")

        bad_px = copy.deepcopy(img_ds)
        bad_px.file_meta.TransferSyntaxUID = JPEG2000Lossless
        bad_px.PixelData = pydicom.encaps.encapsulate([b"corrupt_j2k_bitstream"])
        bad_px["PixelData"].is_undefined_length = True
        bad_px.save_as(img_path, enforce_file_format=True)
        fail_calls: list[type] = []

        def _spy_fail_px(src, *a, **kw):
            fail_calls.append(type(src))
            return real_iter_px(src, *a, **kw)

        with patch.object(pydicom_px, "iter_pixels", side_effect=_spy_fail_px):
            pl_fail = planner.generate_plan(ws)
            chk_fail = checker.run_check(ws)
        self.assertNotIn(io.BytesIO, fail_calls)
        self.assertEqual(next(p for p in pl_fail["problems"] if p["id"] == "P6_streaming_memory_and_fd_bounds")["status"], "OPEN")
        c7_fail = next(c for c in chk_fail["checks"] if c["id"] == "C7_resource_and_fd_bounds")
        self.assertEqual(c7_fail["status"], "FAIL", c7_fail["evidence"])
        self.assertEqual(chk_fail["overall_verdict"], "FAIL")
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_round7_c0_c1_item_name_field_paren_note_and_cell_conflict_rejection(self):
        ws = self.base / "case-r7-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            labs_f.read_text(encoding="utf-8")
            + f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.7,3.5-5.3,原单核对,{slip_ref},row9\n"
            + f"2026-02-10,08:00,血液,电解质,血钠,mmol/L,140.0,137-147,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files, eff_prof, rel_root, ws_id, _ = ward._load_case_context(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")
        k_span = '<strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.7">4.7 mmol/L</strong>'
        k_num = '<strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.7">4.7</strong>'
        na_span = '<strong data-mc-claim="lab:na:2026-02-10" data-mc-src="records/labs/results.csv#row11" data-mc-val="140.0">140.0 mmol/L</strong>'

        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")
        for good_html, exp_n in (
            (f"<figure><figcaption>血钾 {k_span}，血钠 {na_span}</figcaption></figure>", 2),
            (f"<figure><figcaption>血钾 {k_span}（清晨空腹，检验项目名称：血钾/K+）</figcaption></figure>", 1),
            (f"<p>{k_span}，检验项目名称：血钾</p>", 1),
            (f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>{k_span}（复核说明，检验项目：血钾）</td></tr></table>", 1),
        ):
            ver_g, errs_g = reconcile.verify_html_claims_against_ledger(good_html, ledger)
            self.assertEqual(errs_g, [], good_html)
            self.assertEqual(len(ver_g), exp_n, good_html)

        mdt_p.write_text(orig_mdt.replace("</article>", f"<figure><figcaption>血钾 {k_span}（清晨空腹，检验项目名称：血钾/K+）</figcaption></figure></article>", 1), encoding="utf-8")
        reconcile.stamp_html_report_manifest(
            mdt_p, report_id=mdt_p.stem, records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id
        )
        self.assertEqual(checker.run_check(ws, repo_audit=True, strict_clinical=True)["overall_verdict"], "PASS")

        for bad_html in (
            f"<figure><figcaption>血钾 {k_span}，检验项目名称：血钠</figcaption></figure>",
            f"<figure><figcaption>血钾 {k_span}（复核说明，检验项目：血钠）</figcaption></figure>",
            f"<figure><figcaption>血钾 {k_span}（清晨复查，检验项目名称为血钾/血钠）</figcaption></figure>",
            f"<figure><figcaption>血钾 {k_span}，检验项目名称：结合珠蛋白</figcaption></figure>",
            f"<figure><figcaption>血钾 {k_span}（复查样本，检验项目 血钠）</figcaption></figure>",
            f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>{k_span}，检验项目名称：血钠</td></tr></table>",
            f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>{k_span}（复核说明，检验项目：血钠）</td></tr></table>",
            f'<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr><tr><td>血钾（复核说明，检验项目名称：血钠）</td><td>mmol/L</td><td>{k_num}</td></tr></table>',
        ):
            ver_b, errs_b = reconcile.verify_html_claims_against_ledger(bad_html, ledger)
            self.assertEqual(ver_b, [], bad_html)
            self.assertTrue(errs_b, bad_html)
            mdt_p.write_text(orig_mdt.replace("</article>", f"{bad_html}</article>", 1), encoding="utf-8")
            with self.assertRaises(ValueError):
                reconcile.stamp_html_report_manifest(
                    mdt_p, report_id=mdt_p.stem, records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id
                )
            chk_b = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL", bad_html)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_html)
            self.assertEqual(chk_b["overall_verdict"], "FAIL", bad_html)

    def test_round7_c2_cjk_prefix_suffix_report_id_full_token_boundary(self):
        ws = self.base / "case-r7-c2"
        _provision_golden_workspace(ws)
        ex_f = ws / "records/exams.csv"

        def _setup_rids(slip_lines: str, rep_lines: str, idx_rid: str, exam_rid: str) -> None:
            slip = f"Synthetic header\n总胆红素 20.0 μmol/L\n{slip_lines}\n"
            (ws / "inbox/clinic-slip.txt").write_text(slip, encoding="utf-8")
            sha16 = hashlib.sha256(slip.encode("utf-8")).hexdigest()[:16]
            shutil.rmtree(ws / "state/drafts", ignore_errors=True)
            cli.intake_local.extract_inbox(ws)
            for csv_rel in ("records/events.csv", "records/vitals_io.csv", "records/labs/results.csv"):
                p = ws / csv_rel
                p.write_text(
                    "\n".join(
                        (ln.split("inbox/clinic-slip.txt@")[0] + f"inbox/clinic-slip.txt@{sha16}," + ln.split("inbox/clinic-slip.txt@")[1].split(",", 1)[1])
                        if "inbox/clinic-slip.txt@" in ln else ln
                        for ln in p.read_text(encoding="utf-8").splitlines()
                    ) + "\n",
                    encoding="utf-8",
                )
            (ws / "imaging/index.csv").write_text(
                f"report_id,modality,region,report_date,reported_locator,local_study_alias,status\n{idx_rid},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            (ws / "imaging/reports.md").write_text(f"# Synthetic Imaging Report\n{rep_lines}\n", encoding="utf-8")
            ex_f.write_text(
                f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{exam_rid},原单核对\n",
                encoding="utf-8",
            )
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo="", profile=None,
            ))
            c_r, f_r = ward._load_case_files(ws)
            family.build_zero_layer_papers(f_r, c_r, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        for slip_lns, rep_lns, idx_id, ok_rids, bad_rids in (
            (
                "报告号：影像甲：20260314：731",
                "- Verbatim hospital CT note (影像甲：20260314：731, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "影像甲：20260314：731",
                ("影像甲：20260314：731", "影像甲:20260314:731"),
                ("20260314:731", "20260314：731", "影像甲：20260314", "731", "影像乙：20260314：731"),
            ),
            (
                "检验单号：20261223-急诊生化",
                "- Verbatim hospital CT note (20261223-急诊生化, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "20261223-急诊生化",
                ("20261223-急诊生化", "20261223－急诊生化"),
                ("20261223", "20261223-急诊", "急诊生化", "20261223-门诊生化"),
            ),
            (
                "检验单号：急诊生化-20261223",
                "- Verbatim hospital CT note (急诊生化-20261223, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "急诊生化-20261223",
                ("急诊生化-20261223", "急诊生化－20261223"),
                ("20261223", "生化-20261223", "急诊生化", "门诊生化-20261223"),
            ),
            (
                "报告号：影像甲：20260314：731\n报告号：影像乙：20260314：731",
                "- Note A (影像甲：20260314：731, Se2 Im2): focal region 18.0 mm (45 HU).\n- Note B (影像乙：20260314：731, Se2 Im2): stable.",
                "影像甲：20260314：731",
                ("影像甲：20260314：731", "影像乙：20260314：731"),
                ("20260314:731", "20260314：731", "影像丙：20260314：731", "731"),
            ),
        ):
            for ok_id in ok_rids:
                _setup_rids(slip_lns, rep_lns, idx_id, ok_id)
                chk_ok = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(next(c for c in chk_ok["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "PASS", ok_id)
                self.assertEqual(chk_ok["overall_verdict"], "PASS", chk_ok["checks"])
            _setup_rids(slip_lns, rep_lns, idx_id, bad_rids[0])
            chk_b0 = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(next(c for c in chk_b0["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "PASS", bad_rids[0])
            self.assertEqual(next(c for c in chk_b0["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_rids[0])
            self.assertEqual(chk_b0["overall_verdict"], "FAIL", bad_rids[0])
            for bad_id in bad_rids[1:]:
                ex_f.write_text(
                    f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{bad_id},原单核对\n",
                    encoding="utf-8",
                )
                chk_bad = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(next(c for c in chk_bad["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_id)
                self.assertEqual(chk_bad["overall_verdict"], "FAIL", bad_id)

    def test_round8_c0_c1_generic_item_fields_alnum_unknowns_and_nested_brackets(self):
        ws = self.base / "case-r8-c01"
        _provision_golden_workspace(ws)
        labs_f = ws / "records/labs/results.csv"
        slip_txt = (ws / "inbox/clinic-slip.txt").read_text(encoding="utf-8")
        slip_ref = f"inbox/clinic-slip.txt@{hashlib.sha256(slip_txt.encode('utf-8')).hexdigest()[:16]}"
        labs_f.write_text(
            labs_f.read_text(encoding="utf-8")
            + f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.7,3.5-5.3,原单核对,{slip_ref},row9\n"
            + f"2026-02-10,08:00,血液,电解质,血钠,mmol/L,140.0,137-147,原单核对,{slip_ref},row10\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files, eff_prof, rel_root, ws_id, _ = ward._load_case_context(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id)
        ledger = reconcile.build_ground_truth_ledger(files, commit, age=65.0, sex="F", state_dir=ws / "state")
        k_span = '<strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.7">4.7 mmol/L</strong>'
        k_num = '<strong data-mc-claim="lab:k:2026-02-10" data-mc-src="records/labs/results.csv#row10" data-mc-val="4.7">4.7</strong>'
        na_span = '<strong data-mc-claim="lab:na:2026-02-10" data-mc-src="records/labs/results.csv#row11" data-mc-val="140.0">140.0 mmol/L</strong>'

        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")
        for good_html, exp_n in (
            (f"<figure><figcaption>血钾 {k_span}，血钠 {na_span}</figcaption></figure>", 2),
            (f"<p>检验项目名称（Analyte）：血钾 {k_span}，检验项目中文名称：血钠 {na_span}</p>", 2),
            (f"<figure><figcaption>血钾 {k_span}，检验项目名称（Analyte）：血钾/K+</figcaption></figure>", 1),
            (f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>［{k_span}］，检验项目中文名称：血钾</td></tr></table>", 1),
            (f"<figure><figcaption>血钾 {k_span}（清晨复查（非空腹），血钾/K+）</figcaption></figure>", 1),
            (f'<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr><tr><td>血钾（化验项目（Item）：血钾/K+）</td><td>mmol/L</td><td>{k_num}</td></tr></table>', 1),
        ):
            ver_g, errs_g = reconcile.verify_html_claims_against_ledger(good_html, ledger)
            self.assertEqual(errs_g, [], good_html)
            self.assertEqual(len(ver_g), exp_n, good_html)

        mdt_p.write_text(orig_mdt.replace("</article>", f"<figure><figcaption>血钾 {k_span}（清晨复查（非空腹），检验项目名称（Analyte）：血钾/K+）</figcaption></figure></article>", 1), encoding="utf-8")
        reconcile.stamp_html_report_manifest(
            mdt_p, report_id=mdt_p.stem, records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id
        )
        self.assertEqual(checker.run_check(ws, repo_audit=True, strict_clinical=True)["overall_verdict"], "PASS")

        for bad_html in (
            f"<figure><figcaption>血钾 {k_span}，检验项目名称（Analyte）：血钠</figcaption></figure>",
            f"<figure><figcaption>血钾 {k_span}，化验项目（Item）：CA19-9</figcaption></figure>",
            f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>［{k_span}］，检验项目中文名称：血钠</td></tr></table>",
            f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>{k_span}，检验项目中文名称：IL-6</td></tr></table>",
            f'<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr><tr><td>血钾（检验项目名称：血钾、白介素17A）</td><td>mmol/L</td><td>{k_num}</td></tr></table>',
            f'<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr><tr><td>血钾（检验项目名称（Analyte）：血钾、白介素17A）</td><td>mmol/L</td><td>{k_num}</td></tr></table>',
            f"<figure><figcaption>血钾 {k_span}（清晨复查（非空腹），血钠）</figcaption></figure>",
            f"<p>血钾（清晨复查（非空腹），血钠） {k_span}</p>",
            f"<table><tr><th>检验项目</th><th>结果</th></tr><tr><td>血钾</td><td>{k_span}（清晨复查（非空腹），血钠）</td></tr></table>",
            f'<table data-mc-lab-table="strict"><tr><th>检验项目</th><th>单位</th><th>2026-02-10</th></tr><tr><td>血钾（清晨复查（非空腹），血钠）</td><td>mmol/L</td><td>{k_num}</td></tr></table>',
        ):
            ver_b, errs_b = reconcile.verify_html_claims_against_ledger(bad_html, ledger)
            self.assertEqual(ver_b, [], bad_html)
            self.assertTrue(errs_b, bad_html)
            mdt_p.write_text(orig_mdt.replace("</article>", f"{bad_html}</article>", 1), encoding="utf-8")
            with self.assertRaises(ValueError):
                reconcile.stamp_html_report_manifest(
                    mdt_p, report_id=mdt_p.stem, records_commit=commit, files=files, age=65.0, sex="F", state_dir=ws / "state", profile=eff_prof, profile_root=rel_root, workspace_id=ws_id
                )
            chk_b = checker.run_check(ws, repo_audit=True, strict_clinical=True)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C0_real_clinical_utility")["status"], "FAIL", bad_html)
            self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_html)
            self.assertEqual(chk_b["overall_verdict"], "FAIL", bad_html)

    def test_round8_c2_long_cjk_tail_fullwidth_affix_and_explicit_report_id_authority(self):
        ws = self.base / "case-r8-c2"
        _provision_golden_workspace(ws)
        ex_f = ws / "records/exams.csv"

        def _setup_case(slip_lines: str, rep_lines: str, idx_rid: str, exam_rid: str) -> None:
            slip = f"Synthetic header\n总胆红素 20.0 μmol/L\n{slip_lines}\n"
            (ws / "inbox/clinic-slip.txt").write_text(slip, encoding="utf-8")
            sha16 = hashlib.sha256(slip.encode("utf-8")).hexdigest()[:16]
            shutil.rmtree(ws / "state/drafts", ignore_errors=True)
            cli.intake_local.extract_inbox(ws)
            for csv_rel in ("records/events.csv", "records/vitals_io.csv", "records/labs/results.csv"):
                p = ws / csv_rel
                p.write_text(
                    "\n".join(
                        (ln.split("inbox/clinic-slip.txt@")[0] + f"inbox/clinic-slip.txt@{sha16}," + ln.split("inbox/clinic-slip.txt@")[1].split(",", 1)[1])
                        if "inbox/clinic-slip.txt@" in ln else ln
                        for ln in p.read_text(encoding="utf-8").splitlines()
                    ) + "\n",
                    encoding="utf-8",
                )
            (ws / "imaging/index.csv").write_text(
                f"report_id,modality,region,report_date,reported_locator,local_study_alias,status\n{idx_rid},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            (ws / "imaging/reports.md").write_text(f"# Synthetic Imaging Report\n{rep_lines}\n", encoding="utf-8")
            ex_f.write_text(
                f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{exam_rid},原单核对\n",
                encoding="utf-8",
            )
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo="", profile=None,
            ))
            c_r, f_r = ward._load_case_files(ws)
            family.build_zero_layer_papers(f_r, c_r, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        for slip_lns, rep_lns, idx_id, ok_rids, bad_rids in (
            (
                "报告号：20260314：731：影像中心门诊复核联合检查编号",
                "- Verbatim hospital CT note (20260314：731：影像中心门诊复核联合检查编号, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "20260314：731：影像中心门诊复核联合检查编号",
                ("20260314：731：影像中心门诊复核联合检查编号", "20260314:731:影像中心门诊复核联合检查编号"),
                ("20260314:731", "20260314：731", "20260314", "731"),
            ),
            (
                "报告号：CT-20260314-731Ａ",
                "- Verbatim hospital CT note (CT-20260314-731Ａ, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "CT-20260314-731Ａ",
                ("CT-20260314-731Ａ", "CT-20260314-731A"),
                ("CT-20260314-731", "20260314-731", "731"),
            ),
            (
                "报告号：ＡCT-20260314-731",
                "- Verbatim hospital CT note (ＡCT-20260314-731, Se2 Im2): focal region 18.0 mm (45 HU) for review.",
                "ＡCT-20260314-731",
                ("ＡCT-20260314-731", "ACT-20260314-731"),
                ("CT-20260314-731", "20260314-731"),
            ),
            (
                "Report ID: PRE-CT-20260314-731\nNote: historical miswritten string CT-20260314-731 and OLD-CT-2025-900 superseded.",
                "- Verbatim hospital CT note (Report ID: PRE-CT-20260314-731, Se2 Im2): focal region 18.0 mm (45 HU); 历史误写 CT-20260314-731 已更正.",
                "PRE-CT-20260314-731",
                ("PRE-CT-20260314-731",),
                ("CT-20260314-731", "OLD-CT-2025-900", "20260314-731"),
            ),
        ):
            for ok_id in ok_rids:
                _setup_case(slip_lns, rep_lns, idx_id, ok_id)
                chk_ok = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(next(c for c in chk_ok["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "PASS", ok_id)
                self.assertEqual(chk_ok["overall_verdict"], "PASS", chk_ok["checks"])
            for bad_id in bad_rids:
                _setup_case(slip_lns, rep_lns, idx_id, bad_id)
                chk_bad = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(next(c for c in chk_bad["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_id)
                self.assertEqual(chk_bad["overall_verdict"], "FAIL", bad_id)
            _setup_case(slip_lns, rep_lns, bad_rids[0], bad_rids[0])
            chk_bad_idx = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(next(c for c in chk_bad_idx["checks"] if c["id"] == "C2_four_way_separation_and_safety")["status"], "FAIL", bad_rids[0])
            self.assertEqual(chk_bad_idx["overall_verdict"], "FAIL", bad_rids[0])

    def test_round9_c2_compound_report_id_fields_fullwidth_and_truncation_guards(self):
        ws = self.base / "case-r9-c2"
        _provision_golden_workspace(ws)
        idx_f, ex_f, rep_f = ws / "imaging/index.csv", ws / "records/exams.csv", ws / "imaging/reports.md"

        def _apply_rep(rep_header: str, idx_rid: str, exam_rid: str, *, repo_aud: bool = False) -> dict:
            idx_f.write_text(
                f"report_id,modality,region,report_date,reported_locator,local_study_alias,status\n{idx_rid},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            rep_f.write_text(
                f"# Synthetic Imaging Report\n{rep_header}\n- Verbatim hospital CT note (Se2 Im2): focal region 18.0 mm (45 HU) for attending review.\n",
                encoding="utf-8",
            )
            ex_f.write_text(
                f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{exam_rid},原单核对\n",
                encoding="utf-8",
            )
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo="", profile=None,
            ))
            c_r, f_r = ward._load_case_files(ws)
            family.build_zero_layer_papers(f_r, c_r, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
            return checker.run_check(ws, repo_audit=repo_aud, strict_clinical=True)

        for hdr, ok_pairs, bad_rids in (
            (
                "检查报告号：ACT-20260314-731",
                (("ACT-20260314-731", "ACT-20260314-731"),),
                ("CT-20260314-731", "ACT-20260314", "20260314-731", "731"),
            ),
            (
                "检查报告号：ＡCT-20260314-731",
                (("ＡCT-20260314-731", "ＡCT-20260314-731"), ("ＡCT-20260314-731", "ACT-20260314-731"), ("ACT-20260314-731", "ACT-20260314-731")),
                ("CT-20260314-731", "ACT-20260314", "20260314-731"),
            ),
            (
                "检查报告号：ACT-20260314-731；注：原草稿误写 CT-20260314-731 已作废",
                (("ACT-20260314-731", "ACT-20260314-731"),),
                ("CT-20260314-731", "20260314-731"),
            ),
            (
                "检查报告号：20260314：731：影像中心门诊复核联合检查编号",
                (("20260314：731：影像中心门诊复核联合检查编号", "20260314:731:影像中心门诊复核联合检查编号"),),
                ("20260314:731", "20260314：731", "731"),
            ),
        ):
            for idx_ok, ex_ok in ok_pairs:
                res_ok = _apply_rep(hdr, idx_ok, ex_ok, repo_aud=(idx_ok == ok_pairs[0][0]))
                self.assertEqual(res_ok["overall_verdict"], "PASS", (hdr, idx_ok, ex_ok, res_ok["checks"]))
            for b_rid in bad_rids:
                res_bad_ex = _apply_rep(hdr, ok_pairs[0][0], b_rid)
                by_id = {c["id"]: c["status"] for c in res_bad_ex["checks"]}
                self.assertEqual((by_id["C0_real_clinical_utility"], by_id["C1_numeric_traceability"], by_id["C2_four_way_separation_and_safety"]), ("PASS", "PASS", "FAIL"), (hdr, b_rid))
                self.assertEqual(res_bad_ex["overall_verdict"], "FAIL", (hdr, b_rid))
            res_bad_both = _apply_rep(hdr, bad_rids[0], bad_rids[0])
            by_both = {c["id"]: c["status"] for c in res_bad_both["checks"]}
            self.assertEqual((by_both["C0_real_clinical_utility"], by_both["C1_numeric_traceability"], by_both["C2_four_way_separation_and_safety"]), ("PASS", "PASS", "FAIL"), hdr)
            self.assertEqual(res_bad_both["overall_verdict"], "FAIL", hdr)

        for fld in (
            "检验报告号", "影像报告号", "病理报告号", "超声报告号", "检查报告编号", "检验报告编号", "影像报告编号",
            "检查报告单号", "报告单号", "检查单号", "检验单号", "申请单号", "检查编号", "检验编号", "门诊CT检查报告号（Report No.）",
        ):
            self.assertEqual(checker._extract_explicit_report_ids(f"{fld}：ＡCT-20260314-731"), {"ACT-20260314-731"}, fld)
        self.assertEqual(checker._extract_explicit_report_ids("- CT note (检查报告号：ＡCT-20260314-731, Se2 Im2)"), {"ACT-20260314-731"})
        self.assertEqual(checker._extract_explicit_report_ids("报告号: 影像检查编号:20260314:731"), {"影像检查编号:20260314:731"})
        for non_rep_fld in ("住院号", "门诊号", "床号", "序列号", "患者编号", "科室编号"):
            self.assertEqual(checker._extract_explicit_report_ids(f"{non_rep_fld}：ACT-20260314-731"), set(), non_rep_fld)

    def test_round10_c2_specimen_and_barcode_ids_never_substitute_explicit_report_id(self):
        ws = self.base / "case-r10-c2"
        _provision_golden_workspace(ws)
        idx_f, ex_f, rep_f = ws / "imaging/index.csv", ws / "records/exams.csv", ws / "imaging/reports.md"

        def _check_co_listed(rep_hdr: str, idx_rid: str, exam_rid: str, *, repo_aud: bool = False) -> dict:
            idx_f.write_text(
                f"report_id,modality,region,report_date,reported_locator,local_study_alias,status\n{idx_rid},CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
                encoding="utf-8",
            )
            rep_f.write_text(
                f"# Synthetic Imaging Report\n{rep_hdr}\n- Verbatim hospital CT note (Se2 Im2): focal region 18.0 mm (45 HU) for attending review.\n",
                encoding="utf-8",
            )
            ex_f.write_text(
                f"date,exam_type,key_metrics,conclusion_verbatim,report_id,review\n2026-02-10,Abdominal CT,18.0 mm,focal region 18.0 mm,{exam_rid},原单核对\n",
                encoding="utf-8",
            )
            cli.cmd_prepare(cli.argparse.Namespace(
                patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=True, strict_git=False, repo="", profile=None,
            ))
            c_r, f_r = ward._load_case_files(ws)
            family.build_zero_layer_papers(f_r, c_r, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
            return checker.run_check(ws, repo_audit=repo_aud, strict_clinical=True)

        for hdr, ok_rid, non_reps in (
            ("报告号：ACT-20260314-731\n标本编号：SYN-SPEC-992", "ACT-20260314-731", ("SYN-SPEC-992",)),
            ("报告号：ACT-20260314-731\n条码号：SYN-BAR-775", "ACT-20260314-731", ("SYN-BAR-775",)),
            ("检查报告号：ＡCT-20260314-731；标本编号：SYN-SPEC-992；条码号：SYN-BAR-775", "ＡCT-20260314-731", ("SYN-SPEC-992", "SYN-BAR-775")),
        ):
            res_ok = _check_co_listed(hdr, ok_rid, ok_rid, repo_aud=True)
            self.assertEqual(res_ok["overall_verdict"], "PASS", (hdr, res_ok["checks"]))
            for non_rep in non_reps:
                for bad_idx, bad_ex, exp_rows in (
                    (non_rep, ok_rid, ("imaging/index.csv#row2",)),
                    (ok_rid, non_rep, ("records/exams.csv#row2",)),
                    (non_rep, non_rep, ("imaging/index.csv#row2", "records/exams.csv#row2")),
                ):
                    res_bad = _check_co_listed(hdr, bad_idx, bad_ex)
                    by_id = {c["id"]: c for c in res_bad["checks"]}
                    self.assertEqual(
                        (by_id["C0_real_clinical_utility"]["status"], by_id["C1_numeric_traceability"]["status"], by_id["C2_four_way_separation_and_safety"]["status"], res_bad["overall_verdict"]),
                        ("PASS", "PASS", "FAIL", "FAIL"),
                        (hdr, bad_idx, bad_ex),
                    )
                    for exp_r in exp_rows:
                        self.assertTrue(any(exp_r in ev for ev in by_id["C2_four_way_separation_and_safety"]["evidence"]), (exp_r, by_id["C2_four_way_separation_and_safety"]["evidence"]))

        for non_rep_lbl in (
            "切片号", "蜡块号", "标本号", "标本编号", "样本号", "样本编号", "条形码号", "条码号", "识别号",
            "预约单号", "登记号", "流水号", "单据号", "文书编号", "档案号", "索引号", "归档号", "住院编号", "门诊编号",
        ):
            self.assertEqual(checker._extract_explicit_report_ids(f"{non_rep_lbl}：SYN-SPEC-992"), set(), non_rep_lbl)
            self.assertEqual(checker._extract_explicit_report_ids(f"报告号：ACT-20260314-731\n{non_rep_lbl}：SYN-SPEC-992"), {"ACT-20260314-731"}, non_rep_lbl)

    def test_pr11_p1_scanned_pdf_offline_ocr_fd_bounds_and_c3_honesty(self):
        from PIL import Image, ImageDraw

        fds0 = planner.count_open_fds()
        tmp_root = Path(tempfile.gettempdir())
        pre_tmp = {p.name for p in tmp_root.glob("medcare-pdfocr-*")}

        pages = []
        for pg_txt in ("TBIL    20.0    umol/L 3.4-20.5", "ALT    31.0    U/L 0-40"):
            im = Image.new("RGB", (680, 160), "white")
            ImageDraw.Draw(im).text((32, 56), pg_txt, fill="black")
            pages.append(im)
        pdf_buf = io.BytesIO()
        pages[0].save(pdf_buf, format="PDF", save_all=True, append_images=pages[1:], resolution=150.0)
        scan_pdf = pdf_buf.getvalue()
        scan_sha = hashlib.sha256(scan_pdf).hexdigest()

        ws = self.base / "case-pr11-p1"
        _provision_golden_workspace(ws)
        orig_labs_csv = (ws / "records/labs/results.csv").read_text(encoding="utf-8")
        (ws / "inbox/scanned-slip.pdf").write_bytes(scan_pdf)

        # 1) Missing both, missing pdftoppm, OR missing OCR backend -> honestly recorded in skipped, P1 OPEN, coverage=0.0
        for allowed_bins, exp_reason in (
            (("pdftotext",), "missing_pdftoppm_and_ocr_backend"),
            (("pdftotext", "tesseract"), "missing_pdftoppm_renderer"),
            (("pdftotext", "pdftoppm"), "missing_ocr_backend"),
        ):
            with patch("medcare_engine.intake_local._load_rapidocr", return_value=None), \
                 patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b, ab=allowed_bins: "/usr/bin/true" if b in ab else None), \
                 patch("medcare_engine.intake_local.subprocess.run", return_value=subprocess.CompletedProcess(["cmd"], 0, stdout=b"", stderr=b"")):
                res_miss = cli.intake_local.extract_inbox(ws)
            self.assertEqual(res_miss["skipped"], 1)
            self.assertIn(exp_reason, res_miss["items"][-1]["reason"])

        p_open = planner.generate_plan(ws)
        p1_open = next(p for p in p_open["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
        self.assertEqual(p1_open["status"], "OPEN")
        self.assertEqual(p1_open["metrics"]["scanned_pdf_ocr_coverage"], 0.0)

        # 2) Symlink injected into controlled temp dir -> rejected with ValueError, finally cleans temp dir, open_fd_delta=0
        victim = self.base / "victim.png"
        victim.write_bytes(b"SAFE_PNG")
        real_run = subprocess.run

        def _evil_pdftoppm(cmd, *a, **kw):
            if cmd and cmd[0] == "pdftoppm":
                Path(cmd[-1] + "-1.png").symlink_to(victim)
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with patch("medcare_engine.intake_local.shutil.which", return_value="/usr/bin/true"), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_evil_pdftoppm):
            with self.assertRaises(ValueError):
                cli.intake_local._ocr_scanned_pdf_bytes(scan_pdf, rapid_engine=None, tess_lang="eng")
        self.assertEqual(victim.read_bytes(), b"SAFE_PNG")
        self.assertEqual({p.name for p in tmp_root.glob("medcare-pdfocr-*")} - pre_tmp, set())
        self.assertEqual(planner.count_open_fds(), fds0)

        # 3) Offline pdftoppm + local OCR -> state/drafts/ forced needs_human_review + per-page confidence, records/ untouched
        def _synth_rapid(arr):
            return [([[12, 20], [220, 20], [220, 48], [12, 48]], "总胆红素    20.0    μmol/L 3.4-20.5", 0.94)], None

        def _sim_pdf_tools(cmd, *a, **kw):
            if cmd and cmd[0] == "pdftotext":
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            if cmd and cmd[0] == "pdftoppm":
                for idx_p, im_p in enumerate(pages, 1):
                    im_p.save(f"{cmd[-1]}-{idx_p}.png", format="PNG")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            return real_run(cmd, *a, **kw)

        if shutil.which("pdftotext") and shutil.which("pdftoppm") and shutil.which("tesseract"):
            real_inb = cli.intake_local.extract_inbox(ws)
            scan_it = next(it for it in real_inb["items"] if it["file"] == "scanned-slip.pdf")
            self.assertEqual(scan_it["status"], "needs_human_review")
            self.assertEqual(scan_it["ocr_pages"], 2)
            for df in (ws / "state/drafts").glob("*-scanned-slip*"):
                df.unlink()

        with patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm") else None), \
             patch("medcare_engine.intake_local._load_rapidocr", return_value=_synth_rapid), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_sim_pdf_tools):
            ocr_res = cli.intake_local.extract_inbox(ws)
        scan_item = next(it for it in ocr_res["items"] if it["file"] == "scanned-slip.pdf")
        self.assertTrue(scan_item["needs_human_review"])
        self.assertEqual((ws / "records/labs/results.csv").read_text(encoding="utf-8"), orig_labs_csv)
        draft_path = Path(scan_item["draft"])
        draft_obj = json.loads(draft_path.read_text(encoding="utf-8"))
        self.assertEqual(draft_obj["status"], "NEEDS_HUMAN_REVIEW")
        self.assertEqual(draft_obj["review_status"], "needs_human_review")
        self.assertEqual(len(draft_obj["ocr_summary"]["pages"]), 2)
        self.assertAlmostEqual(draft_obj["ocr_summary"]["mean_confidence"], 0.94, places=2)

        with patch("medcare_engine.planner.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm") else None), \
             patch("medcare_engine.planner.subprocess.run", side_effect=_sim_pdf_tools):
            p_part = planner.generate_plan(ws)
            p1_part = next(p for p in p_part["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
            self.assertEqual(p1_part["status"], "PARTIAL")
            self.assertEqual(p1_part["metrics"]["scanned_pdf_ocr_coverage"], 1.0)
            c3_warn = next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")
            self.assertEqual(c3_warn["status"], "WARN")
            self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

            # Fake EXTRACTED, missing ocr_summary, or unverified verified_by_human MUST FAIL C3 immediately
            for spoof in (
                dict(draft_obj, status="EXTRACTED", review_status="", needs_human_review=False),
                {k: v for k, v in draft_obj.items() if k != "ocr_summary"},
                dict(draft_obj, status="VERIFIED_BY_HUMAN", review_status="verified_by_human", needs_human_review=False),
            ):
                draft_path.write_text(json.dumps(spoof, ensure_ascii=False), encoding="utf-8")
                self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

            # Explicit human sign-off with matching 64-hex verified_sha256 -> P1 RESOLVED & strict C3 PASS
            signed = dict(
                draft_obj,
                status="VERIFIED_BY_HUMAN",
                review_status="verified_by_human",
                needs_human_review=False,
                flags_resolved=True,
                verified_sha256=scan_sha,
            )
            draft_path.write_text(json.dumps(signed, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")["status"], "RESOLVED")
            self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")
        self.assertEqual({p.name for p in tmp_root.glob("medcare-pdfocr-*")} - pre_tmp, set())
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_pr11_p2_unit_conflict_temporal_causality_delta_check_and_zero_tol_closure(self):
        def _make_text_pdf(lines: list[str]) -> bytes:
            ops = ["BT /F1 12 Tf 40 750 Td"]
            for idx_l, ln in enumerate(lines):
                if idx_l:
                    ops.append("0 -18 Td")
                esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                ops.append(f"({esc}) Tj")
            ops.append("ET")
            stream = "\n".join(ops).encode("latin-1")
            objs = [
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
                f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream\nendobj\n",
            ]
            out = bytearray(b"%PDF-1.4\n")
            offs = [0]
            for o in objs:
                offs.append(len(out))
                out.extend(o)
            xref_pos = len(out)
            out.extend(f"xref\n0 {len(offs)}\n0000000000 65535 f \n".encode())
            for off in offs[1:]:
                out.extend(f"{off:010d} 00000 n \n".encode())
            out.extend(f"trailer\n<< /Size {len(offs)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
            return bytes(out)

        # 1) Cross-hospital unit conflict + temporal causality + delta checks
        conflict_files = {
            "records/labs/results.csv": (
                "date,sample_time,report_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-02-10,08:00,09:30,血液,血常规,血红蛋白,g/L,130,115-150,原单核对,s1,r1\n"
                "2026-02-11,08:00,09:30,血液,血常规,血红蛋白,g/dL,13.0,11.5-15.0,原单核对,s2,r2\n"
                "2026-02-10,08:00,09:30,血液,生化,葡萄糖,mmol/L,5.5,3.9-6.1,原单核对,s1,r3\n"
                "2026-02-11,08:00,09:30,血液,生化,葡萄糖,mg/dL,99,70-110,原单核对,s2,r4\n"
                "2026-02-10,08:00,09:30,血液,肝功,ALT,U/L,35,0-40,原单核对,s1,r5\n"
                "2026-02-11,14:00,10:00,血液,术后肝功,ALT,kU/L,0.035,0-0.04,原单核对,s2,r6\n"
            ),
            "records/events.csv": (
                "date,time,event_type,title,details,source,review\n"
                "2026-02-12,09:00,手术,根治性胰十二指肠切除术,顺利,op1,原单核对\n"
            ),
        }
        c1_conf = reconcile.check1_conservation(conflict_files)
        self.assertEqual(c1_conf["verdict"], "FAIL")
        self.assertEqual(len(c1_conf["unit_conflicts"]), 3)
        t_kinds = {tv["kind"] for tv in c1_conf["temporal_causality_violations"]}
        self.assertIn("sample_after_issue", t_kinds)
        self.assertIn("postop_lab_before_surgery", t_kinds)

        # Incompatible dimension (g/L vs U/L) fails even if marked 跨院换算已核, whereas aligned g/L + g/dL passes
        aligned_ok = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-02-10,08:00,血液,血常规,血红蛋白,g/L,130,115-150,原单核对,s1,r1\n"
                "2026-02-15,08:00,血液,血常规,血红蛋白,g/dL,12.8,11.5-15.0,原单核对·跨院换算已核,s2,r2\n"
            )
        }
        self.assertEqual(reconcile.check1_conservation(aligned_ok)["verdict"], "PASS")
        bad_dim = {
            "records/labs/results.csv": aligned_ok["records/labs/results.csv"].replace("g/dL,12.8,11.5-15.0", "U/L,12.8,11.5-15.0")
        }
        self.assertEqual(reconcile.check1_conservation(bad_dim)["verdict"], "FAIL")

        # 2) Short-interval critical delta checks across Hb, K+, Cr, TBIL, PLT, INR in workspace plan/check loop
        ws = self.base / "case-pr11-p2"
        _provision_golden_workspace(ws)
        slip_sha = hashlib.sha256((ws / "inbox/clinic-slip.txt").read_bytes()).hexdigest()[:16]
        ref_s = f"inbox/clinic-slip.txt@{slip_sha}"
        delta_rows_base = (
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            f"2026-02-10,08:00,血液,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,{ref_s},row1\n"
            f"2026-02-10,08:00,血液,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,{ref_s},row2\n"
            f"2026-02-10,08:00,血液,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,{ref_s},row3\n"
            f"2026-02-10,08:00,血液,血常规,血红蛋白,g/L,132.0,115-150,原单核对,{ref_s},row4\n"
            f"2026-02-10,08:00,血液,电解质,血钾,mmol/L,4.1,3.5-5.3,原单核对,{ref_s},row5\n"
            f"2026-02-10,08:00,血液,肾功,肌酐,μmol/L,68.0,41-81,原单核对,{ref_s},row6\n"
            f"2026-02-10,08:00,血液,血常规,血小板,10^9/L,210,125-350,原单核对,{ref_s},row7\n"
            f"2026-02-10,08:00,血液,凝血,INR,比值,1.05,0.8-1.2,原单核对,{ref_s},row8\n"
            f"2026-02-11,08:00,血液,肝功,总胆红素,μmol/L,96.0↑,3.4-20.5,__REV__,{ref_s},row9\n"
            f"2026-02-11,08:00,血液,血常规,血红蛋白,g/L,78.0↓,115-150,__REV__,{ref_s},row10\n"
            f"2026-02-11,08:00,血液,电解质,血钾,mmol/L,6.0↑,3.5-5.3,__REV__,{ref_s},row11\n"
            f"2026-02-11,08:00,血液,肾功,肌酐,μmol/L,195.0↑,41-81,__REV__,{ref_s},row12\n"
            f"2026-02-11,08:00,血液,血常规,血小板,10^9/L,65↓,125-350,__REV__,{ref_s},row13\n"
            f"2026-02-11,08:00,血液,凝血,INR,比值,2.15↑,0.8-1.2,__REV__,{ref_s},row14\n"
        )
        (ws / "records/labs/results.csv").write_text(delta_rows_base.replace("__REV__", "原单核对"), encoding="utf-8")
        cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(ws), dicom_dir="", state_dir="", records_out="", allow_folder_dicom=True, strict_git=False, repo="", profile=None))
        cm_d, fl_d = ward._load_case_files(ws)
        family.build_zero_layer_papers(fl_d, cm_d, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        c1_d = reconcile.check1_conservation(fl_d, state_dir=ws / "state")
        self.assertEqual(c1_d["verdict"], "PASS")
        self.assertEqual({a["canonical"] for a in c1_d["delta_check_alerts"]}, {"hb", "k", "cr", "tbil", "plt", "inr"})
        self.assertEqual(c1_d["unacknowledged_delta_alerts_count"], 6)
        self.assertTrue(all("不代替医疗诊断" in a["non_diagnostic_notice"] and a["from_record"] and a["to_record"] for a in c1_d["delta_check_alerts"]))
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P2_cross_hospital_conservation_and_units")["status"], "PARTIAL")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C1_numeric_traceability")["status"], "WARN")
        self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")

        (ws / "records/labs/results.csv").write_text(delta_rows_base.replace("__REV__", "原单核对·跳变已核"), encoding="utf-8")
        cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(ws), dicom_dir="", state_dir="", records_out="", allow_folder_dicom=True, strict_git=False, repo="", profile=None))
        cm_ok, fl_ok = ward._load_case_files(ws)
        family.build_zero_layer_papers(fl_ok, cm_ok, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        self.assertEqual(next(p for p in planner.generate_plan(ws)["problems"] if p["id"] == "P2_cross_hospital_conservation_and_units")["status"], "RESOLVED")
        self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")

        # 3) Owner tol=0.0 highest redline across custom single-page .sheet/.wrap, non-strict table, SVG, verbatim, 1:1 derived, and PDF deliverables
        ledger = reconcile.build_ground_truth_ledger(fl_ok, cm_ok, age=65.0, sex="F", state_dir=ws / "state")
        for zero_tol_backdoor in (
            '<div class="sheet"><p>总胆红素 20.1 μmol/L</p></div>',
            '<div class="wrap"><p>病灶 18.1 mm</p></div>',
            '<div class="sheet"><table><tr><td>合并摘要</td><td>总胆红素 20.1 μmol/L，病灶 18.1 mm</td></tr></table></div>',
            '<div class="sheet"><table><tr><th>检验项目</th><th>结果</th></tr><tr><td>总胆红素</td><td>20.0</td></tr></table></div>',
            '<article class="paper"><svg viewBox="0 0 200 50"><text x="10" y="16">TBIL 20.1 μmol/L</text><text x="10" y="36">18.1 mm</text></svg></article>',
            '<article class="paper"><p>复查 K⁺ 4.2 mmol/L</p></article>',
            '<div data-mc-evidence-role="hospital_verbatim" data-mc-src="imaging/reports.md#L2"><q data-mc-verbatim="true">focal region 18.1 mm</q></div>',
            '<span data-mc-claim="derived:lab_harmonized:tbil:2026-02-10" data-mc-claim-kind="derived" data-mc-src="records/labs/results.csv#row2" data-mc-val="20.04">20.04 μmol/L</span>',
        ):
            _, b_errs = reconcile.verify_html_claims_against_ledger(zero_tol_backdoor, ledger)
            self.assertTrue(b_errs, f"tol=0.0 backdoor escaped: {zero_tol_backdoor}")

        egfr_val = round(ledger["metrics"]["score:egfr"]["value"], 1)
        ok_pdf = _make_text_pdf([f"TBIL    20.0    umol/L 3.4-20.5", f"eGFR {egfr_val}", "CT focal 18.0 mm"])
        bad_pdf_num = _make_text_pdf(["TBIL    20.1    umol/L 3.4-20.5", "CT focal 18.1 mm"])
        bad_pdf_scan = b"%PDF-1.4\n1 0 obj<< /Type /Catalog >>endobj\n%%EOF\n"

        def _mock_pdftotext_for(expected_lines: list[str]):
            txt_out = ("\n".join(expected_lines) + "\n").encode("utf-8")
            return lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 0, stdout=txt_out, stderr=b"")

        # Note: ledger TBIL unit is 'μmol/L' while ASCII PDF uses 'umol/L' -> unit mismatch (tol=0.0 unit parity) MUST fail!
        # Exact UTF-8 pdftotext output with 'μmol/L' and 20.0 / 18.0 mm passes, while 20.1 or 18.1 mm fails!
        with patch("medcare_engine.reconcile.shutil.which", return_value="/usr/bin/true"), \
             patch("medcare_engine.reconcile.subprocess.run", side_effect=_mock_pdftotext_for([f"TBIL    20.0    μmol/L 3.4-20.5", f"eGFR {egfr_val}", "CT focal 18.0 mm"])):
            v_pdf_ok, e_pdf_ok = reconcile.verify_pdf_deliverable_against_ledger(ok_pdf, ledger)
        self.assertEqual(e_pdf_ok, [])
        self.assertGreaterEqual(len(v_pdf_ok), 2)

        if shutil.which("pdftotext"):
            _, e_real_bad = reconcile.verify_pdf_deliverable_against_ledger(bad_pdf_num, ledger)
            self.assertTrue(e_real_bad)
            (ws / "reports/03-tampered-card.pdf").write_bytes(bad_pdf_num)
            self.assertEqual(reconcile.check6_report_manifests(ws / "reports", expected_commit=cm_ok, files=fl_ok, age=65.0, sex="F", state_dir=ws / "state")["verdict"], "FAIL")
            self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL")
            (ws / "reports/03-tampered-card.pdf").unlink()

        with patch("medcare_engine.reconcile.shutil.which", return_value="/usr/bin/true"), \
             patch("medcare_engine.reconcile.subprocess.run", side_effect=_mock_pdftotext_for([""])):
            _, e_scan_deliv = reconcile.verify_pdf_deliverable_against_ledger(bad_pdf_scan, ledger)
        self.assertTrue(e_scan_deliv)

    def test_pr12_l3_review_closure_all_five_blockers(self):
        from PIL import Image, ImageDraw
        from medcare_engine import clinical

        fds0 = planner.count_open_fds()

        def _make_scanned_pdf(page_texts: list[str]) -> bytes:
            ims = []
            for ptxt in page_texts:
                im = Image.new("RGB", (520, 120), "white")
                ImageDraw.Draw(im).text((24, 42), ptxt, fill="black")
                ims.append(im)
            buf = io.BytesIO()
            ims[0].save(buf, format="PDF", save_all=True, append_images=ims[1:], resolution=150.0)
            return buf.getvalue()

        def _make_ascii_pdf(lines: list[str]) -> bytes:
            ops = ["BT /F1 12 Tf 36 750 Td"]
            for i_l, ln in enumerate(lines):
                if i_l:
                    ops.append("0 -18 Td")
                esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                ops.append(f"({esc}) Tj")
            ops.append("ET")
            stream = "\n".join(ops).encode("latin-1")
            objs = [
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
                f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream\nendobj\n",
            ]
            out = bytearray(b"%PDF-1.4\n")
            offs = [0]
            for o in objs:
                offs.append(len(out))
                out.extend(o)
            xref_pos = len(out)
            out.extend(f"xref\n0 {len(offs)}\n0000000000 65535 f \n".encode())
            for off in offs[1:]:
                out.extend(f"{off:010d} 00000 n \n".encode())
            out.extend(f"trailer\n<< /Size {len(offs)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
            return bytes(out)

        # 1) P1: Preserve human sign-off on unchanged source; reset on sha256 change; forbid silent 41-page truncation
        ws = self.base / "case-pr12"
        _provision_golden_workspace(ws)
        pdf_2p = _make_scanned_pdf(["ALT    31.0    U/L 0-40", "TBIL    20.0    umol/L 3.4-20.5"])
        sha_2p = hashlib.sha256(pdf_2p).hexdigest()
        scan_path = ws / "inbox/scanned-bundle.pdf"
        scan_path.write_bytes(pdf_2p)
        real_run = subprocess.run

        def _synth_rapid(arr):
            return [([[12, 20], [210, 20], [210, 48], [12, 48]], "ALT    31.0    U/L 0-40", 0.95)], None

        def _sim_pdf_n(n_render_cap: int):
            def _runner(cmd, *a, **kw):
                if cmd and cmd[0] == "pdftotext":
                    return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
                if cmd and cmd[0] == "pdfinfo":
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"Pages:          {n_render_cap}\n".encode("utf-8"), stderr=b"")
                if cmd and cmd[0] == "pdftoppm":
                    cap = int(cmd[cmd.index("-l") + 1]) if "-l" in cmd else n_render_cap
                    for idx_p in range(1, min(n_render_cap, cap) + 1):
                        im_p = Image.new("RGB", (320, 80), "white")
                        ImageDraw.Draw(im_p).text((16, 24), f"ALT    31.0    U/L 0-40", fill="black")
                        im_p.save(f"{cmd[-1]}-{idx_p:02d}.png", format="PNG")
                    return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
                return real_run(cmd, *a, **kw)
            return _runner

        with patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm") else None), \
             patch("medcare_engine.intake_local._load_rapidocr", return_value=_synth_rapid), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_sim_pdf_n(2)):
            r1 = cli.intake_local.extract_inbox(ws)
        it1 = next(x for x in r1["items"] if x["file"] == "scanned-bundle.pdf")
        draft_p = Path(it1["draft"])
        d1 = json.loads(draft_p.read_text(encoding="utf-8"))
        d1.update(
            status="VERIFIED_BY_HUMAN", review_status="verified_by_human", needs_human_review=False,
            flags_resolved=True, verified_sha256=sha_2p, verified_by="clinician_reviewer", verified_at="2026-12-31T08:00:00Z",
        )
        draft_p.write_text(json.dumps(d1, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")

        # Re-running intake on UNCHANGED source preserves VERIFIED_BY_HUMAN + sign-off metadata (strict C3 stays PASS)
        with patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm") else None), \
             patch("medcare_engine.intake_local._load_rapidocr", return_value=_synth_rapid), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_sim_pdf_n(2)):
            r2 = cli.intake_local.extract_inbox(ws)
        it2 = next(x for x in r2["items"] if x["file"] == "scanned-bundle.pdf")
        self.assertFalse(it2["needs_human_review"])
        d2 = json.loads(draft_p.read_text(encoding="utf-8"))
        self.assertEqual((d2["status"], d2["verified_sha256"], d2["verified_by"]), ("VERIFIED_BY_HUMAN", sha_2p, "clinician_reviewer"))
        self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")

        # Changing source sha256 resets draft to NEEDS_HUMAN_REVIEW and fails strict C3
        pdf_2p_mod = _make_scanned_pdf(["ALT    85.0    U/L 0-40", "TBIL    20.0    umol/L 3.4-20.5"])
        scan_path.write_bytes(pdf_2p_mod)
        with patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm") else None), \
             patch("medcare_engine.intake_local._load_rapidocr", return_value=_synth_rapid), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_sim_pdf_n(2)):
            r3 = cli.intake_local.extract_inbox(ws)
        it3 = next(x for x in r3["items"] if x["file"] == "scanned-bundle.pdf")
        d3 = json.loads(Path(it3["draft"]).read_text(encoding="utf-8"))
        self.assertFalse(draft_p.exists())
        self.assertEqual(d3["status"], "NEEDS_HUMAN_REVIEW")
        self.assertNotIn("verified_sha256", d3)
        self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")

        # 41-page scanned PDF (> 40-page cap): explicit truncation metadata, skipped=1, coverage < 1.0, C3 blocks completeness
        pdf_41p = _make_scanned_pdf([f"Page {i} ALT    31.0    U/L 0-40" for i in range(1, 42)])
        sha_41p = hashlib.sha256(pdf_41p).hexdigest()
        with patch("medcare_engine.intake_local.shutil.which", return_value=None):
            self.assertEqual(cli.intake_local._probe_pdf_total_pages(pdf_41p), 41)
        scan_path.write_bytes(pdf_41p)
        with patch("medcare_engine.intake_local.shutil.which", side_effect=lambda b: "/usr/bin/true" if b in ("pdftotext", "pdftoppm", "pdfinfo") else None), \
             patch("medcare_engine.intake_local._load_rapidocr", return_value=_synth_rapid), \
             patch("medcare_engine.intake_local.subprocess.run", side_effect=_sim_pdf_n(41)):
            r41 = cli.intake_local.extract_inbox(ws)
        self.assertEqual((r41["skipped"], r41["truncated"]), (1, 1))
        it41 = next(x for x in r41["items"] if x["file"] == "scanned-bundle.pdf")
        d41_p = Path(it41["draft"])
        d41 = json.loads(d41_p.read_text(encoding="utf-8"))
        self.assertEqual((d41["truncated"], d41["total_pages"], d41["rendered_pages"], d41["unprocessed_pages"]), (True, 41, 40, 1))
        p_41 = planner.generate_plan(ws)
        p1_41 = next(p for p in p_41["problems"] if p["id"] == "P1_dirty_intake_and_scanned_pdf")
        self.assertEqual(p1_41["status"], "OPEN")
        self.assertLess(p1_41["metrics"]["scanned_pdf_ocr_coverage"], 1.0)
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "WARN")
        self.assertEqual(next(c for c in checker.run_check(ws, strict_clinical=True)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")
        d41_spoof = dict(d41, status="VERIFIED_BY_HUMAN", review_status="verified_by_human", needs_human_review=False, verified_sha256=sha_41p)
        d41_p.write_text(json.dumps(d41_spoof, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(next(c for c in checker.run_check(ws)["checks"] if c["id"] == "C3_dirty_data_honesty")["status"], "FAIL")
        d41_p.unlink()
        for vf in (ws / "state/drafts").glob("*-scanned-bundle*"):
            vf.unlink()
        if shutil.which("pdftotext") and shutil.which("pdftoppm") and shutil.which("tesseract") and shutil.which("pdfinfo"):
            pdf_3p = _make_scanned_pdf(["ALT    31.0    U/L 0-40", "TBIL    20.0    umol/L 3.4-20.5", "AST    28.0    U/L 0-40"])
            sha_3p = hashlib.sha256(pdf_3p).hexdigest()
            scan_path.write_bytes(pdf_3p)
            rt_tr = cli.intake_local.extract_inbox(ws, max_pdf_ocr_pages=2)
            self.assertEqual((rt_tr["skipped"], rt_tr["truncated"]), (1, 1))
            for vf in (ws / "state/drafts").glob("*-scanned-bundle*"):
                vf.unlink()
            rt_full = cli.intake_local.extract_inbox(ws)
            rt_p = Path(next(x for x in rt_full["items"] if x["file"] == "scanned-bundle.pdf")["draft"])
            rt_d = json.loads(rt_p.read_text(encoding="utf-8"))
            rt_d.update(status="VERIFIED_BY_HUMAN", review_status="verified_by_human", needs_human_review=False, flags_resolved=True, verified_sha256=sha_3p)
            rt_p.write_text(json.dumps(rt_d, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")
            cli.intake_local.extract_inbox(ws)
            self.assertEqual(json.loads(rt_p.read_text(encoding="utf-8"))["status"], "VERIFIED_BY_HUMAN")
            self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")
            for vf in (ws / "state/drafts").glob("*-scanned-bundle*"):
                vf.unlink()
        scan_path.unlink()

        # 2) P2 Critical Jump: systemic blood specimen group + parsed datetime sorting ('9:00' vs '09:00' vs '13:00') + fluid isolation
        for sp1, sp2, t1, t2, rev_order in (
            ("血清", "血清", "09:00", "13:00", False),
            ("血浆", "血浆", "09:00", "13:00", False),
            ("血液", "血液", "9:00", "13:00", False),
            ("静脉血", "血清", "9:00", "13:00", True),
            ("whole blood", "plasma", "9:00", "13:00", True),
        ):
            r_pair = [f"2026-02-10,{t1},{sp1},电解质,血钾,mmol/L,3.8,3.5-5.3,原单核对,s1,r1", f"2026-02-10,{t2},{sp2},电解质,血钾,mmol/L,6.0↑,3.5-5.3,原单核对,s1,r2"]
            if rev_order:
                r_pair.reverse()
            csv_k = "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n" + "\n".join(r_pair) + "\n"
            al = clinical.evaluate_clinical_delta_checks(clinical.load_all_labs({"records/labs/results.csv": csv_k}))
            self.assertEqual(len(al), 1, (sp1, sp2, t1, t2, rev_order))
            self.assertEqual((al[0]["rule"], al[0]["interval_hours"], al[0]["from_value"], al[0]["to_value"]), ("DELTA_POTASSIUM_SHORT_INTERVAL", 4.0, 3.8, 6.0))
        for non_blood in ("引流液", "腹水", "尿液", "脑脊液", "血性腹水"):
            csv_nb = (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                f"2026-02-10,09:00,血清,电解质,血钾,mmol/L,3.8,3.5-5.3,原单核对,s1,r1\n"
                f"2026-02-10,13:00,{non_blood},体液生化,钾,mmol/L,9.5,3.5-5.3,原单核对,s1,r2\n"
                f"2026-02-10,16:00,{non_blood},体液生化,钾,mmol/L,3.2,3.5-5.3,原单核对,s1,r3\n"
            )
            self.assertEqual(clinical.evaluate_clinical_delta_checks(clinical.load_all_labs({"records/labs/results.csv": csv_nb})), [], non_blood)

        # 3) P2 Postop Temporal Causality: completed surgery ('按计划完成，顺利') vs unexecuted surgical plan
        postop_lab_csv = (
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-02-12,08:00,血清,术后肝功,ALT,U/L,85.0,0-40,原单核对,s1,r1\n"
        )
        for done_detail in ("顺利完成", "按计划完成，顺利", "按原计划实施，预计出血150mL，术程顺利"):
            ev_done = f"date,time,event_type,title,details,source,review\n2026-02-12,09:00,手术,右半肝切除术,{done_detail},op1,原单核对\n"
            c1_op = reconcile.check1_conservation({"records/labs/results.csv": postop_lab_csv, "records/events.csv": ev_done})
            self.assertEqual(c1_op["verdict"], "FAIL", done_detail)
            self.assertIn("postop_lab_before_surgery", {v["kind"] for v in c1_op["temporal_causality_violations"]})
        ev_plan_only = (
            "date,time,event_type,title,details,source,review\n"
            "2026-02-10,09:00,手术,一期胆道引流及肝楔形切除术,按计划完成，顺利,op0,原单核对\n"
            "2026-02-20,09:00,手术计划,拟行二期右半肝切除术,计划于营养改善后待行（已预约未实施）,op2,原单核对\n"
        )
        self.assertEqual(reconcile.check1_conservation({"records/labs/results.csv": postop_lab_csv, "records/events.csv": ev_plan_only})["verdict"], "PASS")

        # 4) P2 Cross-Hospital Unit Normalization: 10^9/L == 10³/μL == ×10³/μL == 10⁹/L PASS; U/L FAIL
        for eq_unit in ("10³/μL", "×10³/μL", "10^3/uL", "10⁹/L"):
            plt_ok = {
                "records/labs/results.csv": (
                    "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                    "2026-02-10,08:00,全血,血常规,血小板,10^9/L,210,125-350,原单核对,s1,r1\n"
                    f"2026-02-12,08:00,静脉血,血常规,血小板,{eq_unit},210,125-350,原单核对,s2,r2\n"
                )
            }
            res_plt = reconcile.check1_conservation(plt_ok)
            self.assertEqual((res_plt["verdict"], res_plt["unit_conflicts"]), ("PASS", []), eq_unit)
        plt_bad = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-02-10,08:00,全血,血常规,血小板,10^9/L,210,125-350,原单核对,s1,r1\n"
                "2026-02-12,08:00,全血,血常规,血小板,U/L,210,125-350,原单核对,s2,r2\n"
            )
        }
        res_plt_bad = reconcile.check1_conservation(plt_bad)
        self.assertEqual(res_plt_bad["verdict"], "FAIL")
        self.assertEqual(res_plt_bad["unit_conflicts"][0]["kind"], "incompatible_unit_dimension")

        # 5) tol=0.0 Closure: PDF date + ref_range binding, Date-row/ALT-column HTML tables, & split <text> inline SVG
        slip_sha = hashlib.sha256((ws / "inbox/clinic-slip.txt").read_bytes()).hexdigest()[:16]
        ref_s = f"inbox/clinic-slip.txt@{slip_sha}"
        (ws / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            f"2026-02-10,08:00,血清,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,{ref_s},row1\n"
            f"2026-02-10,08:00,血清,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,{ref_s},row2\n"
            f"2026-02-10,08:00,血清,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,{ref_s},row3\n"
            f"2026-02-10,08:00,血清,肝功,ALT,U/L,31.0,0-40,原单核对,{ref_s},row4\n"
            f"2026-02-12,08:00,血清,肝功,ALT,U/L,85.0,0-40,原单核对,{ref_s},row5\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(ws), dicom_dir="", state_dir="", records_out="", allow_folder_dicom=True, strict_git=False, repo="", profile=None))
        cm5, fl5 = ward._load_case_files(ws)
        family.build_zero_layer_papers(fl5, cm5, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        ledger5 = reconcile.build_ground_truth_ledger(fl5, cm5, age=65.0, sex="F", state_dir=ws / "state")

        if shutil.which("pdftotext"):
            pdf_ok_dt = _make_ascii_pdf(["2026-02-12    ALT    85.0    U/L 0-40"])
            (ws / "reports/03-card.pdf").write_bytes(pdf_ok_dt)
            self.assertEqual(reconcile.check6_report_manifests(ws / "reports", expected_commit=cm5, files=fl5, age=65.0, sex="F", state_dir=ws / "state")["verdict"], "PASS")
            self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")
            for bad_pdf_lines in (
                ["2026-02-12    ALT    31.0    U/L 0-40"],
                ["Sample Date: 2026-02-12", "ALT    31.0    U/L 0-40"],
                ["2026-02-12    ALT    85.0    U/L 0-90"],
                ["Date          ALT (U/L)", "2026-02-12    31.0"],
                ["ALT    85.0    U/L 0-40"],
            ):
                (ws / "reports/03-card.pdf").write_bytes(_make_ascii_pdf(bad_pdf_lines))
                self.assertEqual(reconcile.check6_report_manifests(ws / "reports", expected_commit=cm5, files=fl5, age=65.0, sex="F", state_dir=ws / "state")["verdict"], "FAIL", bad_pdf_lines)
                chk_b = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(chk_b["overall_verdict"], "FAIL", bad_pdf_lines)
                self.assertEqual(next(c for c in chk_b["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_pdf_lines)
            (ws / "reports/03-card.pdf").unlink()
        for u8_lines in (
            ["2月12日 ALT 31.0 U/L（参考区间 0–40）"],
            ["2月12日 ALT 85.0 U/L，区间 0–90"],
        ):
            with patch("medcare_engine.reconcile.shutil.which", return_value="/usr/bin/true"), \
                 patch("medcare_engine.reconcile.subprocess.run", return_value=subprocess.CompletedProcess(["pdftotext"], 0, stdout=("\n".join(u8_lines) + "\n").encode("utf-8"), stderr=b"")):
                _, e_u8 = reconcile.verify_pdf_deliverable_against_ledger(b"%PDF-1.4\n%%EOF\n", ledger5, strict_deliverable=True)
            self.assertTrue(e_u8, u8_lines)

        for ok_frag in (
            '<table><thead><tr><th>日期</th><th>ALT (U/L)</th></tr></thead><tbody><tr><td>2026-02-12</td><td data-mc-claim="lab:alt:2026-02-12" data-mc-src="records/labs/results.csv#row6" data-mc-val="85.0">85.0</td></tr></tbody></table>',
            '<svg viewBox="0 0 220 48"><g><text x="10" y="24">2026-02-12</text><text x="95" y="24">ALT</text><text x="135" y="24" data-mc-claim="lab:alt:2026-02-12" data-mc-src="records/labs/results.csv#row6" data-mc-val="85.0">85.0 U/L</text></g></svg>',
        ):
            v_ok, e_ok = reconcile.verify_html_claims_against_ledger(ok_frag, ledger5, strict_deliverable=True)
            self.assertEqual(e_ok, [], ok_frag)
            self.assertEqual(len(v_ok), 1)

        mdt_p = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_mdt = mdt_p.read_text(encoding="utf-8")
        for bad_frag in (
            '<table><thead><tr><th>日期</th><th>ALT (U/L)</th></tr></thead><tbody><tr><td>2026-02-12</td><td>84.9</td></tr></tbody></table>',
            '<table><tr><th>采样日期</th><th>ALT</th></tr><tr><td>2026-02-12</td><td>31.0</td></tr></table>',
            '<table><tr><th>日期</th><th>ALT (U/L)</th></tr><tr><td>2026-02-12</td><td data-mc-claim="lab:alt:2026-02-10" data-mc-src="records/labs/results.csv#row5" data-mc-val="31.0">31.0</td></tr></table>',
            '<svg viewBox="0 0 200 50"><g><text>ALT</text><text>84.9</text></g></svg>',
            '<svg viewBox="0 0 200 50"><text x="12" y="24">ALT</text><text x="64" y="24">84.9</text><text x="110" y="24">U/L</text></svg>',
            '<svg viewBox="0 0 200 60"><text x="16" y="18">ALT</text><text x="16" y="42">84.9 U/L</text></svg>',
            '<svg viewBox="0 0 220 50"><g><text x="10" y="24">2026-02-12</text><text x="95" y="24">ALT</text><text x="135" y="24">31.0 U/L</text></g></svg>',
        ):
            _, e_non_strict = reconcile.verify_html_claims_against_ledger(bad_frag, ledger5, strict_deliverable=False)
            self.assertTrue(e_non_strict, bad_frag)
            clean_b = reconcile._strip_manifest_block(orig_mdt).replace("</article>", f"{bad_frag}</article>", 1)
            mdt_p.write_text(clean_b, encoding="utf-8")
            with self.assertRaises(ValueError):
                reconcile.stamp_html_report_manifest(mdt_p, report_id="clinician_mdt_02", records_commit=cm5, files=fl5, age=65.0, sex="F", state_dir=ws / "state")
            chk_h = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(next(c for c in chk_h["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_frag)
        mdt_p.write_text(orig_mdt, encoding="utf-8")
        self.assertEqual(checker.run_check(ws, strict_clinical=True)["overall_verdict"], "PASS")
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_pr12_r2_pdf_sample_vs_report_date_binding(self):
        def _ascii_pdf(lines: list[str]) -> bytes:
            ops = ["BT /F1 12 Tf 36 750 Td"] + [
                (f"0 -18 Td ({ln})" if i else f"({ln})") + " Tj" for i, ln in enumerate(lines)
            ] + ["ET"]
            st = "\n".join(ops).encode("latin-1")
            objs = [
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
                f"5 0 obj\n<< /Length {len(st)} >>\nstream\n".encode() + st + b"\nendstream\nendobj\n",
            ]
            out, offs = bytearray(b"%PDF-1.4\n"), [0]
            for o in objs:
                offs.append(len(out))
                out.extend(o)
            xp = len(out)
            out.extend(f"xref\n0 {len(offs)}\n0000000000 65535 f \n".encode())
            for off in offs[1:]:
                out.extend(f"{off:010d} 00000 n \n".encode())
            out.extend(f"trailer\n<< /Size {len(offs)} /Root 1 0 R >>\nstartxref\n{xp}\n%%EOF\n".encode())
            return bytes(out)

        ws = self.base / "case-pr12-r2-pdf"
        _provision_golden_workspace(ws)
        slip_sha = hashlib.sha256((ws / "inbox/clinic-slip.txt").read_bytes()).hexdigest()[:16]
        ref_s = f"inbox/clinic-slip.txt@{slip_sha}"
        (ws / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            f"2026-02-10,08:00,血清,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,{ref_s},row1\n"
            f"2026-02-10,08:00,血清,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,{ref_s},row2\n"
            f"2026-02-10,08:00,血清,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,{ref_s},row3\n"
            f"2026-02-10,08:00,血清,肝功,ALT,U/L,31.0,0-40,原单核对,{ref_s},row4\n"
            f"2026-02-12,08:00,血清,肝功,ALT,U/L,85.0,0-40,原单核对,{ref_s},row5\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(ws), dicom_dir="", state_dir="", records_out="", allow_folder_dicom=True, strict_git=False, repo="", profile=None))
        cm, fl = ward._load_case_files(ws)
        family.build_zero_layer_papers(fl, cm, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")
        ledger = reconcile.build_ground_truth_ledger(fl, cm, age=65.0, sex="F", state_dir=ws / "state")
        card_p = ws / "reports/03-card.pdf"
        if shutil.which("pdftotext"):
            for bad_lines in (
                ["Sample date: 2026-02-10", "Report date: 2026-02-12", "ALT    85.0    U/L    0-40"],
                ["Report date: 2026-02-12", "Issued date: 2026-02-12", "ALT    85.0    U/L    0-40"],
                ["Sample date: 2026-02-10", "Print date: 2026-02-12", "ALT    85.0    U/L    0-40"],
            ):
                card_p.write_bytes(_ascii_pdf(bad_lines))
                self.assertEqual(reconcile.check6_report_manifests(ws / "reports", expected_commit=cm, files=fl, age=65.0, sex="F", state_dir=ws / "state")["verdict"], "FAIL", bad_lines)
                chk_f = checker.run_check(ws, strict_clinical=True)
                self.assertEqual(chk_f["overall_verdict"], "FAIL", bad_lines)
                self.assertEqual(next(c for c in chk_f["checks"] if c["id"] == "C1_numeric_traceability")["status"], "FAIL", bad_lines)
            card_p.write_bytes(_ascii_pdf(["Sample date: 2026-02-10", "Report date: 2026-02-12", "ALT    31.0    U/L    0-40"]))
            self.assertEqual(reconcile.check6_report_manifests(ws / "reports", expected_commit=cm, files=fl, age=65.0, sex="F", state_dir=ws / "state")["verdict"], "PASS")
            chk_p = checker.run_check(ws, strict_clinical=True)
            self.assertEqual(chk_p["overall_verdict"], "PASS")
            self.assertEqual(next(c for c in chk_p["checks"] if c["id"] == "C1_numeric_traceability")["status"], "PASS")
            card_p.unlink()
        for zh_val, exp_ok in (("85.0", False), ("31.0", True)):
            zh_txt = f"采样日期：2026-02-10\n报告日期：2026-02-12\n签发日期：2026-02-12\n打印日期：2026-02-12\n审核日期：2026-02-12\nALT    {zh_val}    U/L    0-40\n"
            with patch("medcare_engine.reconcile.shutil.which", return_value="/usr/bin/true"), \
                 patch("medcare_engine.reconcile.subprocess.run", return_value=subprocess.CompletedProcess(["pdftotext"], 0, stdout=zh_txt.encode("utf-8"), stderr=b"")):
                v_zh, e_zh = reconcile.verify_pdf_deliverable_against_ledger(b"%PDF-1.4\n%%EOF\n", ledger, strict_deliverable=True)
            self.assertEqual(bool(v_zh) and not e_zh, exp_ok, zh_val)

    def test_pr12_r2_delta_check_sample_time_range_parity(self):
        for t1, rev_order in (("09:00-09:10", False), ("9:00-9:10", True), ("09:00~09:10", False)):
            rows_txt = [
                f"2026-02-10,{t1},血液,电解质,血钾,mmol/L,3.8,3.5-5.3,原单核对,s1,r1",
                "2026-02-10,13:00,血液,电解质,血钾,mmol/L,6.0↑,3.5-5.3,原单核对,s1,r2",
            ]
            if rev_order:
                rows_txt.reverse()
            fl = {"records/labs/results.csv": "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n" + "\n".join(rows_txt) + "\n"}
            c1 = reconcile.check1_conservation(fl)
            self.assertEqual((c1["verdict"], c1["temporal_causality_violations"], len(c1["delta_check_alerts"])), ("PASS", [], 1), (t1, rev_order))
            al0 = c1["delta_check_alerts"][0]
            self.assertEqual((al0["rule"], al0["interval_hours"], al0["from_value"], al0["to_value"]), ("DELTA_POTASSIUM_SHORT_INTERVAL", 4.0, 3.8, 6.0))
            self.assertIn("不代替医疗诊断", al0["non_diagnostic_notice"])
        bad_rng = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-02-10,09:00-99:99,血液,电解质,血钾,mmol/L,3.8,3.5-5.3,原单核对,s1,r1\n"
            )
        }
        self.assertEqual(reconcile.check1_conservation(bad_rng)["verdict"], "FAIL")

    def test_pr12_r2_unexecuted_planned_vs_completed_surgery_priority(self):
        postop_csv = (
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-02-12,08:00,血液,术后肝功,ALT,U/L,85.0,0-40,原单核对,s1,r1\n"
        )
        for et, ti, plan_detail in (
            ("手术", "右半肝切除术", "计划于下周手术，待麻醉评估顺利后安排"),
            ("surgery", "Right hepatectomy", "Scheduled to be performed next week"),
            ("手术", "右半肝切除术", "拟于下周行手术，术前评估已完成"),
        ):
            ev_p = f"date,time,event_type,title,details,source,review\n2026-02-12,09:00,{et},{ti},{plan_detail},op1,原单核对\n"
            c1_p = reconcile.check1_conservation({"records/labs/results.csv": postop_csv, "records/events.csv": ev_p})
            self.assertEqual((c1_p["verdict"], c1_p["temporal_causality_violations"]), ("PASS", []), plan_detail)
        for et, ti, done_detail in (
            ("手术", "右半肝切除术", "按计划完成，顺利"),
            ("手术", "右半肝切除术", "手术顺利完成"),
            ("surgery", "Right hepatectomy", "Completed as planned"),
            ("surgery", "Right hepatectomy", "Originally planned for morning; was performed without complications"),
        ):
            ev_d = f"date,time,event_type,title,details,source,review\n2026-02-12,09:00,{et},{ti},{done_detail},op1,原单核对\n"
            c1_d = reconcile.check1_conservation({"records/labs/results.csv": postop_csv, "records/events.csv": ev_d})
            self.assertEqual(c1_d["verdict"], "FAIL", done_detail)
            self.assertIn("postop_lab_before_surgery", {v["kind"] for v in c1_d["temporal_causality_violations"]})


if __name__ == "__main__":
    unittest.main()
