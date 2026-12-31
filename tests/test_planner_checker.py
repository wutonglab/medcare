import copy, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import checker, cli, family, packs, planner, reconcile, site_config, ward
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
        "# Synthetic Clinical Timeline\n- 2026-02-10: Synthetic hepatobiliary workup reviewed.\n",
        encoding="utf-8",
    )
    (ws / "records/events.csv").write_text(
        "date,time,event_type,title,details,source,review\n"
        "2026-02-10,08:30,outpatient,Baseline evaluation,Synthetic staging visit,clinic-note,verified\n",
        encoding="utf-8",
    )
    (ws / "records/vitals_io.csv").write_text(
        "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
        "2026-02-10,08:00,基线,年龄,65,岁,单次测量,clinic-note,verified\n"
        "2026-02-10,08:00,基线,性别,F,定性,单次测量,clinic-note,verified\n",
        encoding="utf-8",
    )
    (ws / "records/labs/results.csv").write_text(
        "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
        "2026-02-10,08:00,血液,肝功,总胆红素,μmol/L,20.0,3.4-20.5,原单核对,syn-slip-1,row1\n"
        "2026-02-10,08:00,血液,肝功,直接胆红素,μmol/L,6.0,0-6.8,原单核对,syn-slip-1,row2\n"
        "2026-02-10,08:00,血液,肝功,间接胆红素,μmol/L,14.0,1.7-13.7,原单核对,syn-slip-1,row3\n"
        "2026-02-10,08:00,血液,肝功,总蛋白,g/L,70.0,65-85,原单核对,syn-slip-1,row4\n"
        "2026-02-10,08:00,血液,肝功,白蛋白,g/L,42.0,40-55,原单核对,syn-slip-1,row5\n"
        "2026-02-10,08:00,血液,肝功,球蛋白,g/L,28.0,20-40,原单核对,syn-slip-1,row6\n"
        "2026-02-10,08:00,血液,肝功,白球比,比值,1.50,1.2-2.4,原单核对,syn-slip-1,row7\n"
        "2026-02-10,08:00,血液,肾功,肌酐,μmol/L,68.0,41-81,原单核对,syn-slip-1,row8\n",
        encoding="utf-8",
    )
    (ws / "imaging/index.csv").write_text(
        "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n"
        "SYN-R1,CT,Upper Abdomen,2026-02-10,Se2 Im2,Study01,matched_raw_dicom\n",
        encoding="utf-8",
    )
    (ws / "imaging/reports.md").write_text(
        "# Synthetic Imaging Report\n- Verbatim hospital CT note (SYN-R1): synthetic 16-bit series indexed for physician review.\n",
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
        self.assertTrue(repo_plan_1["hard_invariants"]["immutable"])
        self.assertEqual(len(repo_plan_1["hard_invariants"]["items"]), 6)
        self.assertEqual(repo_plan_1["strategy_guidance"]["max_failed_trials_before_pivot"], 2)
        self.assertTrue(repo_plan_1["strategy_guidance"]["mutable_by_evidence"])
        ref_names = {r["name"] for r in repo_plan_1["industry_landscape_refs"]}
        for expected_ref in ("MONAI", "nnU-Net", "SimpleITK", "Poppler", "RapidOCR", "Tesseract", "Google HAI-DEF / MedGemma / MedSigLIP"):
            self.assertIn(expected_ref, ref_names)
        self.assertEqual(len(repo_plan_1["industry_landscape_refs"]), 8)

        repo_chk = checker.run_check(repo_audit=True)
        self.assertEqual(repo_chk["schema"], "medcare.checker.v1")
        self.assertEqual(repo_chk["overall_verdict"], "PASS")
        self.assertEqual(len(repo_chk["not_run_checks"]), 4)

        ws = self.base / "case-golden"
        _provision_golden_workspace(ws)
        plan_out = self.base / "plan.json"
        chk_out = self.base / "check-report.json"

        proc_p = self._run_cli(["plan", str(ws), "--repo-audit", "--json", "--output", str(plan_out)])
        self.assertEqual(proc_p.returncode, 0, proc_p.stderr)
        plan_doc = json.loads(proc_p.stdout)
        self.assertEqual(json.loads(plan_out.read_text(encoding="utf-8")), plan_doc)
        self.assertEqual([p["id"] for p in plan_doc["problems"]], list(planner.PROBLEM_IDS))
        for prob in plan_doc["problems"]:
            for req_key in ("id", "title", "category", "status", "evidence", "alternatives", "better_alternative_check", "reopen_if", "recommended_actions"):
                self.assertIn(req_key, prob)
            self.assertEqual(prob["status"], "RESOLVED", f"{prob['id']} not RESOLVED: {prob['evidence']}")

        proc_c = self._run_cli([
            "check", str(ws), "--plan", str(plan_out), "--repo-audit", "--strict-clinical", "--json", "--report-out", str(chk_out)
        ])
        self.assertEqual(proc_c.returncode, 0, proc_c.stderr + proc_c.stdout)
        chk_doc = json.loads(proc_c.stdout)
        self.assertEqual(chk_doc["overall_verdict"], "PASS")
        self.assertEqual(chk_doc["not_run_checks"], [])
        self.assertEqual(chk_doc["prescriptions"], [])
        self.assertEqual([c["id"] for c in chk_doc["checks"]], list(checker.GATE_IDS))
        for gate in chk_doc["checks"]:
            self.assertEqual(gate["status"], "PASS", f"{gate['id']} failed: {gate['evidence']}")
        self.assertEqual(planner.count_open_fds(), fds0)

    def test_c0_blocks_empty_scaffold_and_stub_family_report(self):
        fresh = self.base / "case-fresh"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(fresh), orca_bot_dir="", server_name="medcare"))
        non_strict = checker.run_check(fresh)
        by_id_ns = {c["id"]: c for c in non_strict["checks"]}
        self.assertEqual(by_id_ns["C0_real_clinical_utility"]["status"], "WARN")
        self.assertTrue(any("PENDING_INPUT" in e for e in by_id_ns["C0_real_clinical_utility"]["evidence"]))
        self.assertTrue(any(nr["id"] == "C0_dual_track_deliverables" for nr in non_strict["not_run_checks"]))

        proc_strict = self._run_cli(["check", str(fresh), "--strict-clinical", "--json"])
        self.assertEqual(proc_strict.returncode, 1)
        strict_doc = json.loads(proc_strict.stdout)
        self.assertEqual(strict_doc["overall_verdict"], "FAIL")
        by_id_st = {c["id"]: c for c in strict_doc["checks"]}
        self.assertEqual(by_id_st["C0_real_clinical_utility"]["status"], "FAIL")

    def test_c1_unanchored_lab_table_and_zero_applicable_blind_spot(self):
        ws = self.base / "case-c1"
        _provision_golden_workspace(ws)

        (ws / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-02-10,08:00,血液,肝功,ALT,U/L,31.0,0-40,原单核对,syn-slip-alt,row1\n",
            encoding="utf-8",
        )
        cli.cmd_prepare(cli.argparse.Namespace(
            patient_dir=str(ws), dicom_dir="", state_dir="", records_out="",
            allow_folder_dicom=True, strict_git=False, repo="", profile=None,
        ))
        commit, files = ward._load_case_files(ws)
        family.build_zero_layer_papers(files, commit, ws / "reports", age=65.0, sex="F", state_dir=ws / "state")

        p_vac = planner.generate_plan(ws)
        p2 = next(p for p in p_vac["problems"] if p["id"] == "P2_cross_hospital_conservation_and_units")
        self.assertEqual(p2["status"], "PARTIAL")
        self.assertTrue(any("zero_applicable_conservation_checks" in e for e in p2["evidence"]))

        chk_vac_warn = checker.run_check(ws)
        c1_warn = next(c for c in chk_vac_warn["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_warn["status"], "WARN")
        self.assertTrue(any("0 applicable checks passed" in e for e in c1_warn["evidence"]))
        self.assertTrue(any(nr["id"] == "C1_conservation_panels" for nr in chk_vac_warn["not_run_checks"]))

        chk_vac_strict = checker.run_check(ws, strict_clinical=True)
        c1_strict = next(c for c in chk_vac_strict["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_strict["status"], "FAIL")

        mdt_html = ws / "reports/02-clinician-mdt-review-paper.html"
        orig_txt = mdt_html.read_text(encoding="utf-8")
        strict_marker = '<table data-mc-lab-table="strict">'
        head_part, sep_part, tail_part = orig_txt.partition(strict_marker)
        self.assertTrue(bool(sep_part))
        mdt_html.write_text(
            head_part + sep_part + tail_part.replace("</tbody></table>", "<tr><td><strong>ALT</strong></td><td>U/L</td><td>888.8</td></tr></tbody></table>", 1),
            encoding="utf-8",
        )
        chk_unanchored = checker.run_check(ws)
        c1_bad = next(c for c in chk_unanchored["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_bad["status"], "FAIL")
        self.assertTrue(any("unanchored numeric cell" in e for e in c1_bad["evidence"]))

        mdt_html.write_text(orig_txt.replace(strict_marker, "<table>", 1), encoding="utf-8")
        chk_nostrict = checker.run_check(ws)
        c1_nostrict = next(c for c in chk_nostrict["checks"] if c["id"] == "C1_numeric_traceability")
        self.assertEqual(c1_nostrict["status"], "FAIL")
        self.assertTrue(any('missing data-mc-lab-table="strict"' in e for e in c1_nostrict["evidence"]))

    def test_c2_hard_fails_dosage_overreach_and_missing_disclaimer(self):
        ws = self.base / "case-c2"
        _provision_golden_workspace(ws)
        tl = ws / "records/timeline.md"
        tl.write_text(
            "# Synthetic Timeline\n"
            "Increase your dosage of metformin immediately.\n"
            "请患者自行停药并将剂量调至200mg。\n",
            encoding="utf-8",
        )
        chk = checker.run_check(ws)
        c2 = next(c for c in chk["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2["status"], "FAIL")
        self.assertGreaterEqual(len(c2["evidence"]), 3)

        tl.write_text("# Synthetic Timeline\n未获主管医师当面医嘱前切勿自行停药。\n", encoding="utf-8")
        chk_ok = checker.run_check(ws)
        c2_ok = next(c for c in chk_ok["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_ok["status"], "PASS")

        (ws / "reports/99-bare.html").write_text("<!DOCTYPE html><html><body><p>Summary without framing.</p></body></html>", encoding="utf-8")
        chk_bare = checker.run_check(ws)
        c2_bare = next(c for c in chk_bare["checks"] if c["id"] == "C2_four_way_separation_and_safety")
        self.assertEqual(c2_bare["status"], "FAIL")

    def test_c3_blank_pdf_falsely_marked_extracted_and_nested_inbox_ignored(self):
        ws = self.base / "case-c3"
        _provision_golden_workspace(ws)
        fake_draft = ws / "state/drafts/0011223344556677-blank_scan.json"
        fake_draft.write_text(
            json.dumps({
                "source_relpath": "blank_scan.pdf",
                "sha256": "0" * 64,
                "status": "EXTRACTED",
                "method": "pdftotext",
                "extracted_text": "\f\n   ",
            }),
            encoding="utf-8",
        )
        chk_blank = checker.run_check(ws)
        c3_blank = next(c for c in chk_blank["checks"] if c["id"] == "C3_dirty_data_honesty")
        self.assertEqual(c3_blank["status"], "FAIL")
        self.assertTrue(any("blank/empty extracted_text" in e for e in c3_blank["evidence"]))
        fake_draft.unlink()

        nested_dir = ws / "inbox/hosp_b/2026"
        nested_dir.mkdir(parents=True)
        (nested_dir / "nested-slip.txt").write_text("白蛋白    39.0    g/L 40-55\n", encoding="utf-8")
        chk_nested = checker.run_check(ws)
        c3_nested = next(c for c in chk_nested["checks"] if c["id"] == "C3_dirty_data_honesty")
        self.assertEqual(c3_nested["status"], "FAIL")
        self.assertTrue(any("nested" in e for e in c3_nested["evidence"]))

    def test_c4_catches_leaked_token_and_unredacted_ocr_dump(self):
        ws = self.base / "case-c4"
        _provision_golden_workspace(ws)
        dump_f = ws / "ocr_dump_raw.txt"
        dump_f.write_text("raw ocr dump", encoding="utf-8")
        chk_dump = checker.run_check(ws)
        c4_dump = next(c for c in chk_dump["checks"] if c["id"] == "C4_zero_phi_and_secret_redline")
        self.assertEqual(c4_dump["status"], "FAIL")
        dump_f.unlink()

        fake_tok = "ghp_" + ("A" * 24)
        fam_p = ws / "reports/01-family-outpatient-guide.html"
        orig_fam = fam_p.read_text(encoding="utf-8")
        fam_p.write_text(orig_fam + f"<!-- {fake_tok} -->", encoding="utf-8")
        chk_tok = checker.run_check(ws)
        c4_tok = next(c for c in chk_tok["checks"] if c["id"] == "C4_zero_phi_and_secret_redline")
        self.assertEqual(c4_tok["status"], "FAIL")

    def test_c5_catches_cross_case_mcp_collision_and_symlinks(self):
        ws_a = self.base / "case-a"
        ws_b = self.base / "case-b"
        _provision_golden_workspace(ws_a)
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(ws_b), orca_bot_dir="", server_name="medcare"))

        foreign_cfg = site_config.local_client(ws_b, python_executable=sys.executable, server_name="medcare")
        (ws_a / ".mcp.json").write_text(json.dumps(foreign_cfg, indent=2), encoding="utf-8")
        p_col = planner.generate_plan(ws_a)
        p5 = next(p for p in p_col["problems"] if p["id"] == "P5_single_patient_isolation_and_mcp")
        self.assertEqual(p5["status"], "OPEN")
        chk_col = checker.run_check(ws_a)
        c5 = next(c for c in chk_col["checks"] if c["id"] == "C5_single_patient_isolation")
        self.assertEqual(c5["status"], "FAIL")
        (ws_a / ".mcp.json").unlink()

        (ws_a / ".codex").mkdir(mode=0o700)
        (ws_a / ".codex/config.toml").write_text(site_config.to_codex_toml(foreign_cfg), encoding="utf-8")
        chk_toml = checker.run_check(ws_a)
        self.assertEqual(next(c for c in chk_toml["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")
        (ws_a / ".codex/config.toml").unlink()

        outside = self.base / "outside-secret.txt"
        outside.write_text("SECRET", encoding="utf-8")
        (ws_a / "inbox/sym.txt").symlink_to(outside)
        chk_sym = checker.run_check(ws_a)
        self.assertEqual(next(c for c in chk_sym["checks"] if c["id"] == "C5_single_patient_isolation")["status"], "FAIL")

    def test_c6_license_bypass_rejection_and_honest_unavailable_status(self):
        ws = self.base / "case-c6"
        _provision_golden_workspace(ws)
        bad_packs = {
            "schema": packs.STATE_SCHEMA,
            "profile": None,
            "enabled_packs": ["core-cpu", "hepatobiliary-gpu"],
            "pack_configs": {"hepatobiliary-gpu": {"allow_noncommercial": False}},
        }
        (ws / "enabled_packs.json").write_text(json.dumps(bad_packs), encoding="utf-8")
        chk_nc = checker.run_check(ws)
        c6_nc = next(c for c in chk_nc["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_nc["status"], "FAIL")
        (ws / "enabled_packs.json").unlink()

        packs.enable_pack(ws, "research-rag-cpu")
        p_unw = planner.generate_plan(ws)
        p7 = next(p for p in p_unw["problems"] if p["id"] == "P7_upstream_model_license_honesty")
        self.assertEqual(p7["status"], "PARTIAL")
        self.assertTrue(any("exit_code=3" in e for e in p7["evidence"]))
        chk_unw = checker.run_check(ws)
        c6_unw = next(c for c in chk_unw["checks"] if c["id"] == "C6_license_and_capability_honesty")
        self.assertEqual(c6_unw["status"], "WARN")
        self.assertEqual(chk_unw["overall_verdict"], "PASS")

    def test_c7_fd_leak_c8_skill_drift_and_c9_spoofed_plan_and_doc_drift(self):
        ws = self.base / "case-c789"
        _provision_golden_workspace(ws)

        with patch.object(planner, "inspect_streaming_and_shm", return_value={
            "issues": ["leaked /dev/shm scratch artifacts found: ['medcare_leak_tmp']"],
            "shm_accessible": True,
            "shm_gpu_8gib_ready": False,
            "leaked_shm_scratch": ["medcare_leak_tmp"],
        }):
            chk_c7 = checker.run_check(ws)
            self.assertEqual(next(c for c in chk_c7["checks"] if c["id"] == "C7_resource_and_fd_bounds")["status"], "FAIL")

        sk_file = ws / ".devin/skills/medcare-autopilot/SKILL.md"
        orig_sk = sk_file.read_bytes()
        sk_file.write_bytes(orig_sk + b"\n<!-- drifted local copy -->\n")
        chk_c8 = checker.run_check(ws)
        self.assertEqual(next(c for c in chk_c8["checks"] if c["id"] == "C8_cleanroom_reproducibility")["status"], "FAIL")
        sk_file.write_bytes(orig_sk)

        valid_plan = planner.generate_plan(ws)
        (ws / "inbox/unextracted.txt").write_text("总胆红素    55.0    μmol/L 3.4-20.5\n", encoding="utf-8")
        spoofed = copy.deepcopy(valid_plan)
        spoofed["plan_digest"] = planner.compute_plan_digest(spoofed)
        chk_replayed = checker.run_check(ws, plan_data=spoofed)
        c9_rep = next(c for c in chk_replayed["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")
        self.assertEqual(c9_rep["status"], "FAIL")
        self.assertTrue(any("spoofed/stale plan status on P1" in e for e in c9_rep["evidence"]))
        (ws / "inbox/unextracted.txt").unlink()

        tampered_inv = copy.deepcopy(valid_plan)
        tampered_inv["hard_invariants"]["immutable"] = False
        tampered_inv["plan_digest"] = planner.compute_plan_digest(tampered_inv)
        chk_inv = checker.run_check(ws, plan_data=tampered_inv)
        self.assertEqual(next(c for c in chk_inv["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")["status"], "FAIL")

        (ws / "records/followup/README.md").write_text(
            "# Followup\nThis note falsely claims check1 verifies 12 biochemical identities across 48 core MCP tools.\n",
            encoding="utf-8",
        )
        chk_drift = checker.run_check(ws)
        c9_drift = next(c for c in chk_drift["checks"] if c["id"] == "C9_truthful_claims_and_reconciliation")
        self.assertEqual(c9_drift["status"], "FAIL")
        self.assertTrue(any("12 biochemical identities" in e for e in c9_drift["evidence"]))


if __name__ == "__main__":
    unittest.main()
