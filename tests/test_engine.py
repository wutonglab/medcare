import io, json, math, os, re, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from pydicom import Dataset, FileMetaDataset, Sequence, dcmread
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, EnhancedSRStorage, ExplicitVRLittleEndian, MRImageStorage, generate_uid
from medcare_engine import clinical, compute3d, demo, evidence, gateway, plugin_loader, plotter, rounds, site_config, sync, viewer
from medcare_engine.viewer import ENGINE_ROOT


class EngineAndHygieneTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        demo.fixture(self.d)
        cat = viewer.catalog()
        self.token = cat["token"]
        self.sid = cat["series"][0]["series"]

    def test_zero_phi_and_no_case_leak_in_repo(self):
        lan_re = re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b")
        extra = os.environ.get("MEDCARE_FORBIDDEN_PATTERNS", "").strip()
        extra_re = re.compile(extra) if extra else None
        pem_hdr = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
        rsa_hdr = "-----BEGIN " + "PRIVATE KEY-----"
        for p in sorted(ENGINE_ROOT.rglob("*")):
            if any(part in p.parts for part in (".git", ".venv", "venv", "__pycache__", "build", "dist")) or p.suffix == ".egg-info":
                continue
            if p.is_file():
                raw = p.read_bytes()
                self.assertFalse(len(raw) >= 132 and raw[128:132] == b"DICM", f"Raw DICOM binary found in {p}")
                if p.name in ("test_engine.py", "reconcile.py") or p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
                    continue
                txt = raw.decode("utf-8", errors="replace")
                self.assertNotIn(pem_hdr, txt, f"Private key found in {p}")
                self.assertNotIn(rsa_hdr, txt, f"Private key found in {p}")
                m = lan_re.search(txt)
                self.assertIsNone(m, f"Hardcoded RFC1918 LAN IP {m.group(0) if m else ''} found in {p}")
                if extra_re:
                    me = extra_re.search(txt)
                    self.assertIsNone(me, f"Forbidden pattern {me.group(0) if me else ''} found in {p}")

    def test_quant_align_tilted_mpr_and_sr_redaction(self):
        raw = self.d / "multi"
        fs = FileSet()
        study, ref = generate_uid(), generate_uid()
        ax_ser, cor_ser, sr_ser = generate_uid(), generate_uid(), generate_uid()
        theta = math.radians(0.3)
        u = [math.cos(theta), 0.0, math.sin(theta)]
        v = [0.0, 1.0, 0.0]
        n_vec = [-math.sin(theta), 0.0, math.cos(theta)]
        for idx in range(4):
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = CTImageStorage
            d.SOPInstanceUID = generate_uid()
            d.PatientID, d.PatientName = "TEST", "Synthetic"
            d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = study, ax_ser, ref
            d.StudyDate, d.StudyTime, d.StudyID = "20260101", "120000", "1"
            d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 10, idx + 1
            d.Rows = d.Columns = 8
            d.PixelSpacing = [1.0, 1.0]
            d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
            d.BitsAllocated = d.BitsStored = 16
            d.HighBit, d.PixelRepresentation = 15, 0
            d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 2.0, -1000.0, "HU"
            d.ImageOrientationPatient = [*u, *v]
            d.ImagePositionPatient = [2.0 * idx * c for c in n_vec]
            arr = viewer.np.full((8, 8), 500 + 10 * idx, dtype="<u2")
            arr[2:6, 2:6] = 600 + 50 * idx
            d.PixelData = arr.tobytes()
            fs.add(d)
        for idx in range(4):
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = CTImageStorage
            d.SOPInstanceUID = generate_uid()
            d.PatientID, d.PatientName = "TEST", "Synthetic"
            d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = study, cor_ser, ref
            d.StudyDate, d.StudyTime, d.StudyID = "20260101", "120000", "1"
            d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 20, idx + 1
            d.Rows = d.Columns = 8
            d.PixelSpacing = [1.0, 1.0]
            d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
            d.BitsAllocated = d.BitsStored = 16
            d.HighBit, d.PixelRepresentation = 15, 0
            d.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 0.0, -1.0]
            d.ImagePositionPatient = [0.0, float(idx * 2), 6.0]
            d.PixelData = viewer.np.zeros((8, 8), dtype="<u2").tobytes()
            fs.add(d)
        sr = Dataset()
        sr.file_meta = FileMetaDataset()
        sr.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        sr.SOPClassUID = EnhancedSRStorage
        sr.SOPInstanceUID = generate_uid()
        sr.PatientID, sr.PatientName = "TEST", "Synthetic"
        sr.StudyInstanceUID, sr.SeriesInstanceUID = study, sr_ser
        sr.StudyDate, sr.StudyTime, sr.StudyID = "20260101", "120000", "1"
        sr.Modality, sr.SeriesNumber, sr.InstanceNumber = "SR", 99, 1
        sr.CompletionFlag, sr.VerificationFlag = "COMPLETE", "UNVERIFIED"
        sr.ContentDate, sr.ContentTime = "20260101", "120000"
        t_cn = Dataset(); t_cn.CodeValue = "113704"; t_cn.CodingSchemeDesignator = "DCM"; t_cn.CodeMeaning = "Projection X-Ray Dose"
        sr.ConceptNameCodeSequence = Sequence([t_cn])
        num_item = Dataset(); num_item.ValueType = "NUM"
        cn = Dataset(); cn.CodeMeaning = "Total Fluoro Time"
        num_item.ConceptNameCodeSequence = Sequence([cn])
        mv = Dataset(); mv.NumericValue = "120"
        mu = Dataset(); mu.CodeValue = "s"
        mv.MeasurementUnitsCodeSequence = Sequence([mu])
        num_item.MeasuredValueSequence = Sequence([mv])
        phi_item = Dataset(); phi_item.ValueType = "PNAME"
        pcn = Dataset(); pcn.CodeMeaning = "Patient Name"
        phi_item.ConceptNameCodeSequence = Sequence([pcn])
        phi_item.PersonName = "Hidden^Name"
        sr.ContentSequence = Sequence([num_item, phi_item])
        fs.add(sr)
        fs.write(raw / "CD01")

        tok = viewer.audit(raw)["token"]
        viewer.build(tok)
        cat = viewer.catalog()
        by_num = {g["series_number"]: g["series"] for g in cat["series"]}
        ax_id, cor_id = by_num["10"], by_num["20"]
        q = evidence.quant(tok, ax_id, 3, 2, 2, 4, 4, "rect")
        self.assertEqual(q["stats"]["mean"], 400.0)
        self.assertEqual(q["unit"], "HU")
        self.assertEqual(q["homogeneity"], "homogeneous")
        q_het = evidence.quant(tok, ax_id, 3, 0, 0, 8, 8, "rect")
        self.assertEqual(q_het["homogeneity"], "heterogeneous_check_partial_volume")
        sp_3d = evidence.spatial(tok, ax_id, 1, 2, 2, x2=2, y2=2, number2=4)
        self.assertFalse(sp_3d["in_plane"])
        self.assertAlmostEqual(sp_3d["distance_mm"], 6.0, places=3)
        meta, png = evidence.mpr(tok, ax_id, "coronal", 3, 200, 600, slab=2, mode="mip")
        self.assertAlmostEqual(meta["tilt_deg"], 0.3, places=2)
        Image.open(io.BytesIO(png)).verify()
        # Non-axial coronal stack resliced into axial & sagittal via 3D LPS affine trilinear engine
        cor_to_ax_meta, cor_to_ax_png = evidence.mpr(tok, cor_id, "axial", 2, 0, 200, slab=2, mode="mean")
        self.assertEqual(cor_to_ax_meta["method"], "3d_lps_affine_trilinear")
        Image.open(io.BytesIO(cor_to_ax_png)).verify()
        # Curved Planar Reformation (cpr) & 3D Volumetric Radiomics (quant_3d)
        cpr_meta, cpr_png = evidence.cpr(tok, ax_id, [[1, 1, 1], [2, 3, 3], [4, 6, 6]], 200, 600, fov_mm=12.0, step_mm=1.0, slab=2, mode="mip")
        self.assertEqual(cpr_meta["method"], "3d_curved_planar_reformation")
        self.assertGreater(cpr_meta["total_length_mm"], 8.0)
        Image.open(io.BytesIO(cpr_png)).verify()
        q3 = evidence.quant_3d(tok, ax_id, 3, 2, 2, 4, 4, z_span=4, shape="box")
        self.assertEqual(q3["voxels"], 64)
        self.assertAlmostEqual(q3["volume_mm3"], 128.0, places=2)
        self.assertIn("enhancing_parenchyma_70_160HU", q3["hu_compartments"])
        al = evidence.align(tok, ax_id, 1, 3, 4, cor_id)
        self.assertEqual(al["match"]["number"], 3)
        srs = json.dumps(evidence.sr_summary(tok))
        self.assertIn("120 s", srs)
        self.assertNotIn("Hidden", srs)

    def test_strict_lab_parsing_overview_and_deterministic_calculators(self):
        # 1. Partial/corrupted decimals like '.42' inside prose must NEVER parse as 42.0
        bad_k = clinical.parse_lab_value("↓，首位不清，末两位 .42", "mmol/L")
        self.assertIsNone(bad_k["value"])
        self.assertEqual(bad_k["status"], "non_numeric")
        self.assertEqual(bad_k["flag"], "↓")
        self.assertEqual(plotter.parse_numeric("↓，首位不清，末两位 .42"), (None, False))

        # 2. Composite dual count/percent strings parse primary absolute count cleanly
        dual = clinical.parse_lab_value("0.75↓ ／ 13.80↓", "10⁹/L ／ %")
        self.assertAlmostEqual(dual["value"], 0.75)
        self.assertEqual(dual["primary_unit"], "10⁹/L")
        self.assertAlmostEqual(dual["secondary"]["value"], 13.8)
        self.assertEqual(dual["flag"], "↓")

        # 3. Full longitudinal overview, ionized-vs-total Ca shift alert, and deterministic calculators
        files = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-06-01,08:00,血液,生化,总胆红素,μmol/L,200.0↑,3.4-20.5,已核,s1,1\n"
                "2026-06-06,06:30,血液,生化,总胆红素,μmol/L,100.0↑,3.4-20.5,已核,s2,1\n"
                "2026-06-06,06:30,血液,生化,直接胆红素,μmol/L,80.0↑,0-6.8,已核,s2,2\n"
                "2026-06-01,08:00,血液,生化,白蛋白,g/L,44.0,40-55,已核,s1,3\n"
                "2026-06-06,06:30,血液,生化,白蛋白,g/L,35.0↓,40-55,已核,s2,3\n"
                "2026-06-06,06:30,血液,生化,肌酐,μmol/L,60.0,41-73,已核,s2,4\n"
                "2026-06-06,06:30,血液,生化,尿素,mmol/L,6.0,2.6-7.5,已核,s2,5\n"
                "2026-06-06,06:30,血液,生化,钠,mmol/L,140.0,137-147,已核,s2,6\n"
                "2026-06-06,06:30,血液,生化,氯,mmol/L,104.0,99-110,已核,s2,7\n"
                "2026-06-06,06:30,血液,生化,二氧化碳,mmol/L,19.0↓,22-29,已核,s2,8\n"
                "2026-06-01,08:00,血液,生化,钙,mmol/L,1.22,1.09-1.35,已核,s1,9\n"
                "2026-06-06,06:30,血液,生化,钙,mmol/L,2.20,2.11-2.52,已核,s2,9\n"
                "2026-06-06,06:30,血液,生化,AST,U/L,80↑,13-35,已核,s2,10\n"
                "2026-06-06,06:30,血液,生化,ALT,U/L,100↑,7-40,已核,s2,11\n"
                "2026-06-06,06:30,血液,血常规,血小板,10⁹/L,200,125-350,已核,s2,12\n"
                "2026-06-06,06:30,血液,血常规,中性粒细胞,10⁹/L ／ %,4.0 ／ 75.0,1.8-6.3,已核,s2,13\n"
                "2026-06-06,06:30,血液,血常规,淋巴细胞,10⁹/L ／ %,0.8↓ ／ 15.0↓,1.1-3.2,已核,s2,14\n"
                "2026-06-06,06:30,血液,凝血,国际标准化比值 INR,比值,1.10,0.8-1.2,已核,s2,15\n"
                "2026-06-06,06:30,血液,生化,血淀粉酶,U/L,60,35-135,已核,s2,16\n"
                "2026-06-06,08:00,腹腔引流液,引流生化,引流液淀粉酶,U/L,300↑,,已核,s2,17\n"
                "2026-06-01,08:00,血液,生化,前白蛋白,g/L,0.21,0.20-0.40,已核,s1,18\n"
                "2026-06-06,06:30,血液,生化,前白蛋白,mg/L,180↓,200-400,已核,s2,18\n"
                "2026-06-01,08:00,血液,肿标,PIVKA-II,mAU/mL,130↑,<40,已核,s1,19\n"
            ),
            "records/medications.csv": (
                "drug_name,active_ingredients,dose,frequency,route,start_date,end_date,status,perioperative_note,source,review\n"
                "示例SGLT2复方片,达格列净10mg+二甲双胍1000mg,1片,每日早1次,口服,2026-01-01,,在服,术前需评估停药防eDKA,note1,已核\n"
                "示例维生素K1,维生素K1,10mg,住院医嘱,注射,2026-06-02,2026-06-05,已停用,,note2,已核\n"
            ),
            "records/events.csv": (
                "date,time,event_type,title,details,source,review\n"
                "2026-06-03,13:00,介入引流,胆道外引流置管,置入引流管减黄,note_ev,已核\n"
                "2026-06-07,,出院管理,带引流管出院,出院随访,note_ev2,已核\n"
                "2026-06-15,(计划),计划手术,预计根治手术,计划入院,note_ev3,待核\n"
            ),
            "records/vitals_io.csv": (
                "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
                "2026-06-06,07:00,体征,体重,60,kg,单次测量,note1,已核\n"
            ),
        }
        for path, body in files.items():
            sync.validate(path, body.encode("utf-8"))

        # Bilingual synonym search works ('TBIL' matches '总胆红素')
        ov_tbil = clinical.labs_overview(files, "c1", query="TBIL")
        self.assertEqual(ov_tbil["total_tracks"], 1)
        self.assertEqual(ov_tbil["series"][0]["delta_prev"]["rate_per_day"], -20.0)
        self.assertAlmostEqual(ov_tbil["series"][0]["latest"]["x_uln"], 4.88, places=2)

        # Assay reference-range shift caught on Calcium (1.09-1.35 vs 2.11-2.52)
        ov_all = clinical.labs_overview(files, "c1")
        shift_tests = [x["test"] for x in ov_all["quality_alerts"]["assay_or_range_shifts"]]
        self.assertIn("钙", shift_tests)

        # Deterministic clinical scores & ISGPS drain/serum amylase ratio
        cov = clinical.clinical_overview(files, "c1", age=70, sex="F", height_cm=160)
        calcs = cov["calculators"]
        self.assertIn("albi_liver_reserve", calcs)
        self.assertEqual(calcs["albi_liver_reserve"]["latest"]["dbil_to_tbil_ratio"], 0.8)
        self.assertIn("meld_liver_severity", calcs)
        self.assertIn("ckd_epi_2021_egfr_ml_min_173m2", calcs["renal_and_dosing"])
        self.assertIn("cockcroft_gault_crcl_ml_min", calcs["renal_and_dosing"])
        self.assertAlmostEqual(calcs["fib4_index"]["fib4"], 2.8, places=2)
        self.assertEqual(calcs["acid_base_anion_gap"]["latest"]["anion_gap_mmol_L"], 17.0)
        self.assertIsNotNone(calcs["acid_base_anion_gap"]["latest"]["alert"])
        self.assertAlmostEqual(calcs["nutrition_and_inflammation"]["latest"]["pni_onodera"], 39.0, places=2)
        self.assertTrue(calcs["isgps_pancreatic_fistula_screen"]["exceeds_3x_threshold"])
        self.assertEqual(calcs["isgps_pancreatic_fistula_screen"]["drain_to_serum_ratio"], 5.0)
        self.assertEqual(cov["medications"]["active_count"], 1)
        self.assertEqual(len(cov["medications"]["perioperative_alerts"]), 1)
        # Cross-unit harmonization on Prealbumin (0.21 g/L -> 180 mg/L = -0.03 g/L)
        ov_pa = clinical.labs_overview(files, "c1", query="PA")
        self.assertTrue(ov_pa["series"][0]["delta_prev"]["harmonized"])
        self.assertAlmostEqual(ov_pa["series"][0]["delta_prev"]["delta"], -0.03, places=3)
        # Deterministic Drug-Lab Safety Rules & Event-Anchored Pre/Post Divergence
        rules_hit = {a["rule"] for a in cov["drug_lab_safety_alerts"]}
        self.assertIn("SGLT2I_PERIOP_EDKA_SCREEN", rules_hit)
        self.assertIn("BIGUANIDE_CONTRAST_SURGERY_HOLD", rules_hit)
        self.assertIn("EXOGENOUS_VITAMIN_K_CONFOUNDER", rules_hit)
        ev_dyn = cov["event_anchored_dynamics"]
        self.assertEqual(ev_dyn["anchor_date"], "2026-06-03")
        self.assertIn("tbil", {m["canonical"] for m in ev_dyn["improving_metrics"]})
        self.assertIn("alb", {m["canonical"] for m in ev_dyn["diverging_or_watch_metrics"]})

    def test_receipts_and_split(self):
        r = "unit-run"
        text, _ = rounds.step(r)
        msg, _ = rounds.step(r, text.split()[0] + ":split")
        self.assertIn('"n":2', msg)
        for _ in range(2):
            with rounds.closing(rounds.connect()) as c:
                p = c.execute("select * from pages where run=? and state='out'", (r,)).fetchone()
            rounds.step(r, p["ticket"] + ":" + "".join(d + "0" for d in p["digits"]))
        self.assertTrue(rounds.status(r)["receipts_complete"])

    def test_simpleitk_registration_3d_surface_clearance_body_comp_and_gpu_protocol(self):
        import tarfile
        import SimpleITK as sitk
        raw = self.d / "reg3d"
        fs = FileSet()
        study, ref = generate_uid(), generate_uid()
        fix_uid, mov_uid = generate_uid(), generate_uid()
        # Build two 12-slice 32x32 CT stacks where moving stack has a +4.0 mm (+2 slices) respiratory shift of a high-HU nodule
        for ser_num, ser_uid, z_shift_vox in [(1, fix_uid, 0), (2, mov_uid, 2)]:
            for idx in range(12):
                d = Dataset()
                d.file_meta = FileMetaDataset()
                d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                d.SOPClassUID = CTImageStorage
                d.SOPInstanceUID = generate_uid()
                d.PatientID, d.PatientName = "TEST", "Synthetic"
                d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = study, ser_uid, ref
                d.StudyDate, d.StudyTime, d.StudyID = "20260101", "120000", "1"
                d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", ser_num, idx + 1
                d.Rows = d.Columns = 32
                d.PixelSpacing = [1.0, 1.0]
                d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
                d.BitsAllocated = d.BitsStored = 16
                d.HighBit, d.PixelRepresentation = 15, 0
                d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 1.0, -1000.0, "HU"
                d.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
                d.ImagePositionPatient = [0.0, 0.0, float(idx * 2.0)]
                arr = viewer.np.zeros((32, 32), dtype="<u2")  # -1000 HU air outside
                arr[4:28, 4:28] = 900  # -100 HU adipose torso
                arr[20:26, 10:22] = 1050  # +50 HU posterior paraspinal muscle
                arr[18:20, 14:18] = 1350  # +350 HU vertebral bone
                # Primary lesion centered at z = 4 + z_shift_vox, x=12..15, y=10..13 (+120 HU)
                if (3 + z_shift_vox) <= idx <= (6 + z_shift_vox):
                    arr[10:14, 12:16] = 1120
                # Adjacent vessel at x=20..22, y=10..13 (+220 HU) -> exact 4.0 mm X gap from x=15 to x=20!
                if 2 <= idx <= 9:
                    arr[10:14, 20:23] = 1220
                d.PixelData = arr.tobytes()
                fs.add(d)
        fs.write(raw / "CD01")
        tok = viewer.audit(raw)["token"]
        viewer.build(tok)
        by_num = {g["series_number"]: g["series"] for g in viewer.catalog()["series"]}
        fix_id, mov_id = by_num["1"], by_num["2"]

        # 1. 3D Rigid & B-Spline registration recovers the +4.0 mm (+2 slices) respiratory Z shift using local organ ROI
        reg = compute3d.register_3d(tok, fix_id, mov_id, number=5, x=14, y=12, mode="rigid", roi_mm=20.0)
        self.assertIn(reg["moving_registered"]["number"], (6, 7, 8))
        self.assertGreater(reg["respiratory_or_motion_shift"]["delta_lps_mm"][2], 2.0)
        reg_bs = compute3d.register_3d(tok, fix_id, mov_id, number=5, x=14, y=12, mode="bspline", roi_mm=20.0)
        self.assertTrue(reg_bs["moving_registered"]["in_bounds"])

        # 2. 3D Dual-Structure Seed Segmentation + Maurer Exact Surface-to-Surface Clearance + Mask Save (Pure CPU VM Core)
        seg = compute3d.segment_3d(
            tok, fix_id,
            seeds=[[5, 13, 11]], lower=90.0, upper=160.0,
            target_seeds=[[5, 21, 11]], target_lower=180.0, target_upper=260.0,
            roi_mm=60.0,
            save_as="primary_lesion",
            target_save_as="adjacent_vein",
        )
        self.assertEqual(seg["primary_structure"]["voxels"], 64)
        self.assertEqual(seg["primary_structure"]["saved_mask_name"], "primary_lesion")
        self.assertAlmostEqual(seg["surface_relationship_3d"]["min_surface_clearance_mm"], 4.0, delta=1.1)
        self.assertFalse(seg["surface_relationship_3d"]["abutment_detected"])

        # 3. L3 Body Composition isolates torso, adipose & posterior paraspinal muscle SMD
        bc = compute3d.body_composition(tok, fix_id, number=5, height_cm=160.0)
        self.assertGreater(bc["adipose_tissue_minus190_to_minus30_HU"]["total_adipose_cm2"], 1.0)
        self.assertAlmostEqual(bc["paraspinal_psoas_skeletal_muscle"]["mean_attenuation_smd_HU"], 50.0, delta=5.0)

        # 4. Verify VM Core / GPU Plugin boundary + Pluggable GPU Plugin (`plugins/gpu`)
        for py_file in sorted((ENGINE_ROOT / "src/medcare_engine").glob("*.py")):
            self.assertNotIn("totalsegmentator", py_file.read_text(encoding="utf-8").lower())

        avail = plugin_loader.discover_plugins()
        self.assertIn("gpu", avail)
        import sys
        gpu_dir = str(ENGINE_ROOT / "plugins/gpu")
        if gpu_dir not in sys.path:
            sys.path.insert(0, gpu_dir)
        from medcare_gpu_plugin import client as gpu_client, worker as gpu_worker

        buf = io.BytesIO()
        gpu_worker.write_packet(buf, {"action": "ping"}, b"")
        buf.seek(0)
        hdr, pay = gpu_worker.read_packet(buf)
        meta, out_p = gpu_worker.handle_one(hdr, pay)
        self.assertTrue(meta["ok"])
        self.assertEqual(out_p, b"")

        # Simulate cached TotalSegmentator Couinaud liver_segments masks inside GPU Plugin
        cache_dir = viewer.home() / "totalseg" / tok / f"{fix_id}_liver_segments"
        cache_dir.mkdir(parents=True, exist_ok=True)
        m_s2 = viewer.np.zeros((12, 32, 32), dtype="uint8")
        m_s2[2:6, 8:16, 8:16] = 1  # 256 voxels
        m_s8 = viewer.np.zeros((12, 32, 32), dtype="uint8")
        m_s8[2:10, 8:16, 16:24] = 1  # 512 voxels
        for name, arr_m in [("liver_segment_2.nii.gz", m_s2), ("liver_segment_8.nii.gz", m_s8)]:
            im_m = sitk.GetImageFromArray(arr_m)
            im_m.SetSpacing([1.0, 1.0, 2.0])
            sitk.WriteImage(im_m, str(cache_dir / name), useCompression=True)
        tseg = gpu_client.segment_organs(tok, fix_id, task="liver_segments", query_point=[5, 20, 12])
        self.assertEqual(tseg["plugin"], "gpu")
        self.assertEqual(tseg["segmented_structures_count"], 2)
        self.assertAlmostEqual(tseg["couinaud_flr_summary"]["left_lateral_flr_pct"], 33.3, delta=0.2)

        # 5. Pure VM Core 3D Mask Contour/Fill Overlay on frame, coronal MPR, and curved CPR (combines custom + cached 3D masks)
        f_meta, f_png = viewer.view(
            tok, fix_id, 5, 1, 100, 400,
            overlay_masks=["liver_segment_2", "liver_segment_8", "primary_lesion", "adjacent_vein"],
        )
        self.assertEqual(len(f_meta["frames"][0]["overlays"]), 4)
        with Image.open(io.BytesIO(f_png)) as im_ov:
            self.assertEqual(im_ov.mode, "RGB")
        mpr_ov_meta, mpr_ov_png = evidence.mpr(
            tok, fix_id, "coronal", 12, 100, 400,
            overlay_masks=["liver_segment_8", "primary_lesion"],
        )
        self.assertEqual(len(mpr_ov_meta["overlays"]), 2)
        with Image.open(io.BytesIO(mpr_ov_png)) as im_mpr_ov:
            self.assertEqual(im_mpr_ov.mode, "RGB")
        cpr_ov_meta, cpr_ov_png = evidence.cpr(
            tok, fix_id, [[3, 13, 11], [6, 20, 12]], 100, 400, fov_mm=20.0, step_mm=1.0,
            overlay_masks=["all"],
        )
        self.assertGreaterEqual(len(cpr_ov_meta["overlays"]), 2)
        with Image.open(io.BytesIO(cpr_ov_png)) as im_cpr_ov:
            self.assertEqual(im_cpr_ov.mode, "RGB")

    def test_whipple_postop_multi_drain_and_sentinel_bleed_surveillance(self):
        files = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-07-01,06:00,血液,血常规,血红蛋白,g/L,126,115-150,已核,s1,1\n"
                "2026-07-04,06:00,血液,血常规,血红蛋白,g/L,98↓,115-150,已核,s2,1\n"
                "2026-07-04,06:00,血液,生化,血淀粉酶,U/L,65,35-115,已核,s2,2\n"
                "2026-07-04,06:00,血液,生化,总胆红素,μmol/L,25.0↑,3.4-20.5,已核,s2,3\n"
                "2026-07-04,08:00,左腹腔胰肠引流液,引流生化,引流液淀粉酶,U/L,820↑,,已核,s2,4\n"
                "2026-07-04,08:00,右腹腔文氏孔引流液,引流生化,总胆红素,μmol/L,120.0↑,,已核,s2,5\n"
                "2026-07-05,08:00,肠系膜根部引流液,引流生化,甘油三酯,mmol/L,2.1↑,,已核,s3,6\n"
            ),
            "records/events.csv": (
                "date,time,event_type,title,details,source,review\n"
                "2026-07-01,09:00-17:30,根治手术,胰十二指肠切除术(Whipple),出血200mL,op_note,已核\n"
                "2026-07-10,,出院管理,带腹腔引流管出院随访,定期复查,dc_note,已核\n"
            ),
            "records/vitals_io.csv": (
                "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
                "2026-07-01,07:00,体征,身高,160,cm,单次测量,n1,已核\n"
                "2026-07-01,07:00,体征,体重,56,kg,单次测量,n1,已核\n"
                "2026-07-01,07:00,体征,年龄,71,岁,单次测量,n1,已核\n"
                "2026-07-01,07:00,体征,性别,女,定性,单次测量,n1,已核\n"
                "2026-07-03,07:00,腹腔引流,左腹腔胰肠引流管早段,80 (淡黄清亮),mL,分段增量,n2,已核\n"
                "2026-07-03,19:00,腹腔引流,左腹腔胰肠引流管晚段,120 (淡黄),mL,分段增量,n2,已核\n"
                "2026-07-04,07:00,腹腔引流,左腹腔胰肠引流管24h总量,20 (浑浊),mL,24h增量,n3,已核\n"
                "2026-07-06,14:00,腹腔引流,右腹腔文氏孔引流管,45 (暗红色血性液体),mL,分段增量,n4,已核\n"
            ),
        }
        cov = clinical.clinical_overview(files, "c-postop")
        self.assertAlmostEqual(cov["calculators"]["anthropometrics"]["bmi_kg_m2"], 21.875, delta=0.02)
        surv = cov["postop_drain_surveillance"]
        self.assertEqual(surv["anchor_date"], "2026-07-01")
        self.assertEqual(surv["anchor_type"], "surgical_resection")
        self.assertEqual(surv["drain_channels_count"], 2)
        by_tube = {c["tube"]: c for c in surv["drain_channels"]}
        # Incremental segments on 2026-07-03 (80 + 120 = 200 mL) summed accurately; 2026-07-04 dropped to 20 mL
        self.assertEqual(by_tube["左腹腔胰肠引流管"]["daily_trajectory"][0]["effective_24h_or_peak_cum_ml"], 200.0)
        rules = {a["rule"] for a in surv["surveillance_alerts"]}
        self.assertIn("ISGPS_LATE_PPH_SENTINEL_BLEED_ALERT", rules)
        self.assertIn("ISGPS_POPF_SCREEN", rules)
        self.assertIn("ISGLS_BILE_LEAK_SCREEN", rules)
        self.assertIn("ISGPS_CHYLE_LEAK_SCREEN", rules)
        self.assertIn("DRAIN_ABRUPT_DROP_OCCLUSION_CHECK", rules)
        self.assertIn("ACUTE_HEMOGLOBIN_DROP_PPH_SCREEN", rules)

    def test_mount_gate(self):
        m = dict(target="/mnt/medcare", source="host:/export", fstype="nfs4", options="ro,nosuid,nodev,noexec,vers=4.1")
        gateway.inspect_mount("host:/export", m, mount_target="/mnt/medcare")
        with self.assertRaises(ValueError):
            gateway.inspect_mount("host:/export", dict(m, options="rw,nosuid,nodev,noexec,vers=4.1"), mount_target="/mnt/medcare")
