import io, json, tempfile, unittest
from pathlib import Path
import numpy as np
import SimpleITK as sitk
from PIL import Image, ImageDraw
from pydicom import Dataset, FileMetaDataset
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from medcare_engine import compute3d, intake_local, interop, oncology_icu, sync, viewer, ward


class DepartmentV6SuiteTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)

    def test_vessel_360_contact_liver_voronoi_flr_and_offline_webgl_3d_export(self):
        state = self.base / "state"
        state.mkdir(mode=0o700)
        import os
        old_home = os.environ.get("MEDCARE_HOME")
        os.environ["MEDCARE_HOME"] = str(state)
        self.addCleanup(lambda: os.environ.__setitem__("MEDCARE_HOME", old_home) if old_home else os.environ.pop("MEDCARE_HOME", None))

        raw = self.base / "raw"
        fs = FileSet()
        st_uid, se_uid, ref_uid = generate_uid(), generate_uid(), generate_uid()
        # Create a 16-slice 48x48 synthetic CT stack (1mm isotropic)
        # Vessel cylinder at center (x=24, y=24, radius=4mm, +220 HU); Tumor abutting right semicircle on slices 5..10 (+90 HU)
        yy, xx = np.mgrid[0:48, 0:48]
        v_circle = ((xx - 24) ** 2 + (yy - 24) ** 2) <= 4.2 ** 2
        # Tumor wraps ~110-140 deg on the +X side (xx >= 26) against the vessel wall
        t_crescent = (((xx - 24) ** 2 + (yy - 24) ** 2) > 4.2 ** 2) & (((xx - 24) ** 2 + (yy - 24) ** 2) <= 9.0 ** 2) & (xx >= 26)
        for idx in range(16):
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = CTImageStorage
            d.SOPInstanceUID = generate_uid()
            d.PatientID, d.PatientName = "SYNTH_V6", "Synthetic^Dept"
            d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = st_uid, se_uid, ref_uid
            d.StudyDate, d.StudyTime, d.StudyID = "20260801", "100000", "1"
            d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 1, idx + 1
            d.Rows = d.Columns = 48
            d.PixelSpacing = [1.0, 1.0]
            d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
            d.BitsAllocated = d.BitsStored = 16
            d.HighBit, d.PixelRepresentation = 15, 0
            d.RescaleSlope, d.RescaleIntercept, d.RescaleType = 1.0, -1000.0, "HU"
            d.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
            d.ImagePositionPatient = [0.0, 0.0, float(idx * 1.0)]
            arr = np.full((48, 48), 930, dtype="<u2")  # -70 HU fat background
            arr[v_circle] = 1220  # +220 HU contrast vessel
            if 5 <= idx <= 10:
                arr[t_crescent] = 1090  # +90 HU abutting tumor
            d.PixelData = arr.tobytes()
            fs.add(d)
        fs.write(raw / "CD01")
        tok = viewer.audit(raw)["token"]
        viewer.build(tok)
        sid = viewer.catalog()["series"][0]["series"]

        # 1. 360-degree vascular circumferential contact angle & NCCN classification
        inv = compute3d.vessel_invasion_3d(
            tok, sid,
            tumor_seeds=[[8, 30, 24]], tumor_lower=60.0, tumor_upper=130.0,
            vessel_seeds=[[8, 24, 24]], vessel_lower=170.0, vessel_upper=300.0,
            vessel_type="artery", contact_gap_mm=1.6, roi_mm=44.0,
        )
        self.assertGreater(inv["max_circumferential_contact_deg"], 60.0)
        self.assertLessEqual(inv["max_circumferential_contact_deg"], 185.0)
        self.assertEqual(inv["longitudinal_contact_length_mm"], 6.0)
        self.assertIn("Borderline", inv["nccn_geometric_interface_screen"])

        # 2. Liver 3D Voronoi vascular territories & virtual hepatectomy FLR% / sFLR%
        tseg_dir = state / "totalseg" / tok / f"{sid}_total"
        tseg_dir.mkdir(parents=True, exist_ok=True)
        liv = np.zeros((16, 48, 48), dtype="uint8")
        liv[2:14, 10:38, 8:40] = 1  # X spans 8..39 (left >=24, right <24)
        liv_img = sitk.GetImageFromArray(liv)
        liv_img.SetSpacing([1.0, 1.0, 1.0])
        sitk.WriteImage(liv_img, str(tseg_dir / "liver.nii.gz"), useCompression=True)

        terr = compute3d.liver_territory_3d(
            tok, sid,
            plane_points=[[3, 20, 12], [3, 20, 35], [12, 20, 20]],
            keep_side="left",
            territory_seeds=[{"name": "right_portal", "point": [8, 14, 24]}, {"name": "left_portal", "point": [8, 34, 24]}],
            weight_kg=60.0, height_cm=165.0,
        )
        self.assertGreater(terr["virtual_hepatectomy"]["flr_of_tlv_pct"], 55.0)
        self.assertEqual(len(terr["voronoi_vascular_territories"]), 2)
        self.assertAlmostEqual(sum(t["fraction_pct"] for t in terr["voronoi_vascular_territories"]), 100.0, delta=0.5)

        # 3. Export zero-dependency offline WebGL 3D scene + binary STL
        out_html = self.base / "scene3d.html"
        out_stl = self.base / "scene3d.stl"
        sc = compute3d.export_3d_scene(
            tok, sid, out_html=str(out_html), out_stl=str(out_stl),
            structures=["liver"],
            tubular_paths=[{"name": "sma_trunk", "label": "SMA主干", "radius_mm": 3.5, "points": [[2, 24, 24], [14, 24, 24]]}],
        )
        self.assertTrue(out_html.is_file())
        self.assertTrue(out_stl.is_file())
        self.assertGreater(sc["total_triangles"], 100)
        html_txt = out_html.read_text(encoding="utf-8")
        self.assertIn("webgl", html_txt.lower())
        self.assertNotIn("https://", html_txt)  # 100% zero external CDN!

    def test_oncology_ptnm_mtb_bug_drug_mismatch_and_icu_kdigo_sofa(self):
        files = {
            "records/labs/results.csv": (
                "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
                "2026-08-01,06:00,血液,生化,肌酐,μmol/L,55.0,41-73,已核,s1,1\n"
                "2026-08-03,06:00,血液,生化,肌酐,μmol/L,125.0↑,41-73,已核,s2,1\n"
                "2026-08-03,06:00,血液,生化,总胆红素,μmol/L,68.0↑,3.4-20.5,已核,s2,2\n"
                "2026-08-03,06:00,血液,生化,白蛋白,g/L,36.0↓,40-55,已核,s2,3\n"
                "2026-08-03,06:00,血液,血常规,血小板,10⁹/L,92↓,125-350,已核,s2,4\n"
                "2026-08-03,06:00,血液,生化,葡萄糖,mmol/L,3.4↓,3.9-6.1,已核,s2,5\n"
            ),
            "records/vitals_io.csv": (
                "date,time,category,item,value_as_recorded,unit,recording_mode,source,review\n"
                "2026-08-01,08:00,体征,身高,162,cm,单次测量,n1,已核\n"
                "2026-08-01,08:00,体征,体重,54,kg,单次测量,n1,已核\n"
                "2026-08-03,09:00,体征,血压,84/50,mmHg,单次测量,n2,已核\n"
                "2026-08-11,08:00,胃肠减压,胃管,180,mL,24h增量,n3,已核\n"
            ),
            "records/events.csv": (
                "date,time,event_type,title,details,source,review\n"
                "2026-08-01,09:00,手术,根治性胰十二指肠切除术,顺利,op1,已核\n"
            ),
            "records/medications.csv": (
                "drug_name,active_ingredients,dose,frequency,route,start_date,end_date,status,perioperative_note,source,review\n"
                "头孢曲松钠,头孢曲松,2g,q24h,静滴,2026-08-01,,在服,,ord1,已核\n"
            ),
            "records/pathology.csv": (
                "date,specimen_type,tumor_site,histology,tumor_size_mm,pT,positive_ln,examined_ln,pM,min_margin_mm,margin_detail,lvi,pni_invasion,ihc_markers,source,review\n"
                "2026-08-08,Whipple大标本,远端胆总管,中分化腺癌,28,T2,2,16,M0,0.6,后腹膜SMV沟切缘0.6mm,阳性,阳性,CK7+/CK19+/SMAD4+,path1,已核\n"
            ),
            "records/molecular.csv": (
                "date,assay,gene_or_biomarker,variant,classification,vaf_or_tmb,source,review\n"
                "2026-08-12,NGS_520,BRCA2,p.S1982Rfs*22,致病性突变,48%,ngs1,已核\n"
                "2026-08-12,NGS_520,UGT1A1,*28/*28,纯合变异,,ngs1,已核\n"
            ),
            "records/microbiology.csv": (
                "date,specimen,organism,colony_count,antibiotic,susceptibility,mic,source,review\n"
                "2026-08-04,胆汁引流液,产ESBL大肠埃希菌,+++,头孢曲松,R,>=64,mic1,已核\n"
                "2026-08-04,胆汁引流液,屎肠球菌,++,万古霉素,S,<=1,mic1,已核\n"
            ),
        }
        for p, txt in files.items():
            sync.validate(p, txt.encode("utf-8"))

        onc = oncology_icu.oncology_icu_overview(files, "c-v6", age=71, sex="F")
        st = onc["pathology_staging"][0]
        self.assertEqual(st["pN"], "pN1")
        self.assertEqual(st["ajcc_8th_stage_group"], "Stage IIB")
        self.assertIn("R1_microscopic", st["resection_margin_status"])

        mtb = onc["molecular_and_systemic_regimens"]
        self.assertEqual(mtb["actionable_alterations_count"], 1)
        self.assertTrue(any("UGT1A1" in f for f in mtb["pharmacogenomic_alerts"]))

        inf_rules = {a["rule"] for a in onc["infection_stewardship"]["stewardship_alerts"]}
        self.assertIn("CRITICAL_BUG_DRUG_RESISTANCE_MISMATCH", inf_rules)
        self.assertIn("INTRINSIC_ENTEROCOCCUS_CEPHALOSPORIN_GAP", inf_rules)

        icu = onc["icu_organ_and_metabolic_support"]
        self.assertEqual(icu["kdigo_aki_screen"]["stage"], 2)
        self.assertIn("ISGPS_DGE_Grade_B", icu["isgps_dge_screen"])
        icu_rules = {a["rule"] for a in icu["icu_alerts"]}
        self.assertIn("CRITICAL_HYPOGLYCEMIA_ALERT", icu_rules)
        self.assertIn("HEMODYNAMIC_HYPOTENSION_MAP_LT65", icu_rules)

    def test_visual_verification_html_fhir_dicomweb_and_ward_sandbox_isolation(self):
        # 1. Visual row-strip verification HTML flags suspicious '.42' row
        im = Image.new("RGB", (400, 120), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        dr.text((12, 18), "K+   .42 L   mmol/L  3.5-5.3", fill=(0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        vhtml = self.base / "verify.html"
        vres = intake_local.build_visual_verification_html(
            buf.getvalue(),
            [{"text": "钾\t.42↓\tmmol/L 3.5-5.3", "bbox": [8, 12, 360, 44], "min_confidence": 0.72}],
            vhtml,
            source_relpath="slip.png",
        )
        self.assertEqual(vres["flagged_for_attention"], 1)
        self.assertTrue(vhtml.is_file())

        # 2. Department Ward Multi-Bed Sandbox + FHIR R4 Import + Ward Round Board + MDT Deck
        wdir = self.base / "hpb_ward"
        ward.init_ward(wdir, department_name="测试肝胆胰中心")
        c1 = ward.add_case(wdir, "case_01", bed_label="12床")
        ward.add_case(wdir, "case_02", bed_label="15床")

        fhir_bundle = {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": [
                {"resource": {"resourceType": "Patient", "id": "P001", "gender": "female"}},
                {"resource": {
                    "resourceType": "Observation", "id": "obs1",
                    "subject": {"reference": "Patient/P001"},
                    "effectiveDateTime": "2026-08-10T07:30:00Z",
                    "code": {"text": "总胆红素"},
                    "valueQuantity": {"value": 168.5, "unit": "μmol/L"},
                    "interpretation": [{"text": "H"}],
                    "referenceRange": [{"low": {"value": 3.4}, "high": {"value": 20.5}}],
                }},
                {"resource": {
                    "resourceType": "MedicationStatement", "id": "med1",
                    "subject": {"reference": "Patient/P001"},
                    "status": "active",
                    "medicationCodeableConcept": {"text": "达格列净片"},
                }},
            ],
        }
        imp = interop.import_fhir_bundle(c1["case_dir"], fhir_bundle)
        self.assertEqual(imp["imported"]["labs"], 1)
        self.assertEqual(imp["imported"]["medications"], 1)

        iso = ward.verify_ward_isolation(wdir)
        self.assertTrue(iso["isolated"])
        self.assertEqual(len(iso["cases_checked"]), 2)

        board_html = self.base / "round_board.html"
        brd = ward.build_ward_round_board_html(wdir, board_html)
        self.assertEqual(brd["cases_ranked"], 2)
        self.assertTrue(board_html.is_file())

        mdt_html = self.base / "mdt_deck.html"
        mdt = ward.build_mdt_deck_html(c1["case_dir"], mdt_html)
        self.assertEqual(mdt["slides"], 4)
        self.assertTrue(mdt_html.is_file())

    def test_six_principles_reconcile_and_periop_risk_card(self):
        from medcare_engine import cli, periop, reconcile, sync

        pdir = self.base / "case_reconcile"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))

        # Write a biochemically consistent lab panel (TBIL=100, DBIL=70, IBIL=30; TP=70, ALB=42, GLB=28, A/G=1.50)
        (pdir / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-09-01,08:00:00,血液,生化,总胆红素,μmol/L,100.0↑,3.4-20.5,已核,slip1,1\n"
            "2026-09-01,08:00:00,血液,生化,直接胆红素,μmol/L,70.0↑,0-6.8,已核,slip1,2\n"
            "2026-09-01,08:00:00,血液,生化,间接胆红素,μmol/L,30.0↑,0-13.7,已核,slip1,3\n"
            "2026-09-01,08:00:00,血液,生化,总蛋白,g/L,70.0,65-85,已核,slip1,4\n"
            "2026-09-01,08:00:00,血液,生化,白蛋白,g/L,42.0,40-55,已核,slip1,5\n"
            "2026-09-01,08:00:00,血液,生化,球蛋白,g/L,28.0,20-40,已核,slip1,6\n"
            "2026-09-01,08:00:00,血液,生化,白球比,比值,1.50,1.2-2.4,已核,slip1,7\n"
            "2026-09-01,08:00:00,血液,生化,肌酐,μmol/L,50.0,41-73,已核,slip1,8\n"
            "2026-09-01,08:00:00,血液,血常规,血红蛋白,g/L,115,115-150,已核,slip1,9\n",
            encoding="utf-8",
        )
        snap = sync.publish_snapshot(pdir, pdir / "state/records.json")
        commit = snap["commit"]
        files = {p: (pdir / p).read_text(encoding="utf-8") for p in sync.docs_on_disk(pdir)}

        # Verify perioperative_risk_card (ARISCAT 41 pts for 71yo upper abdominal >3h surgery, NRS-2002 >=3)
        prc = periop.perioperative_risk_card(files, commit, age=71, sex="F", weight_kg=56.0, height_cm=160.0)
        self.assertEqual(prc["ariscat_pulmonary_risk"]["score"], 41)
        self.assertTrue(prc["nrs2002_and_espen_nutrition"]["nutritional_risk_positive"])
        self.assertEqual(prc["nrs2002_and_espen_nutrition"]["espen_daily_targets"]["daily_kcal_range"], [1400, 1680])

        # Stamp a deliverable HTML report and run full check1..check6 reconciliation
        rep_dir = self.base / "reports"
        rep_dir.mkdir()
        rep_html = rep_dir / "01-test-report.html"
        rep_html.write_text("<html><body><p>commit=working-tree</p></body></html>", encoding="utf-8")
        reconcile.stamp_html_report_manifest(rep_html, report_id="01-test", records_commit=commit)

        full_ok = reconcile.run_all_six_checks(files, commit, reports_dir=rep_dir)
        self.assertEqual(full_ok["overall_verdict"], "PASS")
        self.assertEqual(full_ok["passed_count"], 6)

        # Inject an OCR typo violating TBIL = DBIL + IBIL -> check1 MUST catch and FAIL!
        bad_files = dict(files)
        bad_files["records/labs/results.csv"] = files["records/labs/results.csv"].replace("70.0↑", "15.0↑")
        c1_bad = reconcile.check1_conservation(bad_files)
        self.assertEqual(c1_bad["verdict"], "FAIL")
        self.assertTrue(any("bilirubin conservation failed" in v for v in c1_bad["violations"]))

        # Simulate stale commit on HTML report -> check6 MUST catch and FAIL!
        c6_stale = reconcile.check6_report_manifests(rep_dir, expected_commit="deadbeef" * 5)
        self.assertEqual(c6_stale["verdict"], "FAIL")

    def test_v8_multimodal_rgb_burned_in_nifti_opencv_2col_and_family_pack(self):
        import io, os
        import pydicom
        from pydicom.dataset import FileDataset, FileMetaDataset
        from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid
        from medcare_engine import cli, compute3d, family, intake_local, interop, viewer

        # 1. Test RGB Ultrasound / VR + BurnedInAnnotation="YES" automatic top-banner redaction
        meta = FileMetaDataset()
        sop_uid = generate_uid()
        meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
        meta.MediaStorageSOPInstanceUID = sop_uid
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset("us.dcm", {}, file_meta=meta, preamble=b"\0" * 128)
        ds.SOPClassUID = SecondaryCaptureImageStorage
        ds.SOPInstanceUID = sop_uid
        ds.Modality = "US"
        ds.PhotometricInterpretation = "RGB"
        ds.SamplesPerPixel = 3
        ds.PlanarConfiguration = 0
        ds.BitsAllocated = 8
        ds.BitsStored = 8
        ds.HighBit = 7
        ds.PixelRepresentation = 0
        ds.BurnedInAnnotation = "YES"
        ds.Rows, ds.Columns = 100, 120
        rgb_arr = np.full((100, 120, 3), 200, dtype=np.uint8)
        ds.PixelData = rgb_arr.tobytes()
        buf = io.BytesIO()
        ds.save_as(buf, enforce_file_format=True)

        im_us, w_meta = viewer.render(buf.getvalue(), 0)
        self.assertEqual(im_us.mode, "RGB")
        self.assertEqual(w_meta["burned_in_redacted_top_pct"], 10.0)
        # Top 10 rows MUST be blacked out (0), lower sector rows preserved (200)
        us_out = np.array(im_us)
        self.assertEqual(int(us_out[:9].max()), 0)
        self.assertEqual(int(us_out[50, 60, 0]), 200)

        # 2. Test 2-column lab slip non-corruption + 7-class pathology/nursing clinical document extractor
        two_col_items = [
            (20.0, 20.0, "白细胞", [20, 14, 70, 26], 0.99),
            (20.0, 100.0, "6.5", [100, 14, 140, 26], 0.99),
            (20.0, 340.0, "血小板", [340, 14, 390, 26], 0.99),
            (20.0, 420.0, "210", [420, 14, 460, 26], 0.99),
            (50.0, 20.0, "血红蛋白", [20, 44, 80, 56], 0.99),
            (50.0, 100.0, "128", [100, 44, 140, 56], 0.99),
            (50.0, 340.0, "中性粒细胞", [340, 44, 405, 56], 0.99),
            (50.0, 420.0, "4.1", [420, 44, 460, 56], 0.99),
        ]
        lines, _, col_meta = intake_local.cluster_ocr_boxes_column_aware(two_col_items, img_width=600.0)
        self.assertEqual(col_meta["columns_detected"], 2)
        self.assertEqual(len(lines), 4)
        self.assertIn("白细胞\t6.5", lines[0])
        self.assertNotIn("血小板", lines[0])

        path_cls = intake_local.classify_and_extract_clinical_doc("2026-10-05 石蜡病理诊断：胰头导管腺癌，肿物大小 2.8×2.2 cm，切缘阴性，淋巴结转移 1/16。")
        self.assertEqual(path_cls["document_type"], "pathology_report")
        self.assertEqual(path_cls["structured_fields"]["tumor_max_size_mm"], 28.0)
        self.assertEqual(path_cls["structured_fields"]["ln_examined"], 16)

        # 3. Test NIfTI import + 3D MRCP MIP + Family Care Pack (.html + .ics)
        pdir = self.base / "case_v8"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))
        vol = np.zeros((10, 32, 32), dtype=np.int16)
        vol[3:7, 14:18, 8:24] = 850  # bright simulated bile duct on MRCP
        s_img = sitk.GetImageFromArray(vol)
        s_img.SetSpacing([1.0, 1.0, 1.5])
        nii_p = self.base / "mrcp_sim.nii.gz"
        sitk.WriteImage(s_img, str(nii_p))
        imp_nii = interop.import_nifti_volume(pdir, nii_p, study_name="mrcp_study", modality="MR")
        self.assertEqual(imp_nii["slices_written"], 10)

        prep = cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(pdir), allow_folder_dicom=True, state_dir="", records_out="", strict_git=False, repo="", dicom_dir=""))
        tok = prep["imaging"]["token"]
        old_h = os.environ.get("MEDCARE_HOME")
        os.environ["MEDCARE_HOME"] = str(pdir / "state")
        try:
            sid = viewer.catalog()["series"][0]["series"]
            mip_meta, mip_png = compute3d.mip_3d(tok, sid, mode="mip", angle_deg=20.0)
            self.assertEqual(mip_meta["projection_mode"], "MIP")
            self.assertGreater(len(mip_png), 100)
        finally:
            if old_h is None:
                os.environ.pop("MEDCARE_HOME", None)
            else:
                os.environ["MEDCARE_HOME"] = old_h

        (pdir / "records/labs/results.csv").write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-10-01,08:00:00,血液,生化,总胆红素,μmol/L,95.0↑,3.4-20.5,已核,s1,1\n"
            "2026-10-01,08:00:00,血液,生化,白蛋白,g/L,41.0,40-55,已核,s1,2\n"
            "2026-10-01,08:00:00,血液,生化,肌酐,μmol/L,48.0,41-73,已核,s1,3\n",
            encoding="utf-8",
        )
        snap = cli.sync.publish_snapshot(pdir, pdir / "state/records.json")
        files = {p: (pdir / p).read_text(encoding="utf-8") for p in cli.sync.docs_on_disk(pdir)}
        fam_out = family.build_family_care_pack(files, snap["commit"], self.base / "fam_out", age=71, sex="F", clinic_date="2026-12-23")
        self.assertTrue(Path(fam_out["family_card_html"]).is_file())
        self.assertTrue(Path(fam_out["drain_tracker_html"]).is_file())
        self.assertIn("BEGIN:VCALENDAR", Path(fam_out["calendar_ics"]).read_text(encoding="utf-8"))

    def test_v9_radiomics_tic_ensemble_uncertainty_and_dicom_seg_export(self):
        import os
        import pydicom
        from medcare_engine import cli, compute3d, dicom_seg, interop, radiomics, viewer

        pdir = self.base / "case_v9"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))
        vol = np.full((12, 32, 32), 40, dtype=np.int16)
        vol[4:9, 12:20, 12:20] = 95
        s_img = sitk.GetImageFromArray(vol)
        s_img.SetSpacing([1.0, 1.0, 1.5])
        nii_p = self.base / "ct_v9.nii.gz"
        sitk.WriteImage(s_img, str(nii_p))
        interop.import_nifti_volume(pdir, nii_p, study_name="ct_study", modality="CT")
        prep = cli.cmd_prepare(cli.argparse.Namespace(patient_dir=str(pdir), allow_folder_dicom=True, state_dir="", records_out="", strict_git=False, repo="", dicom_dir=""))
        tok = prep["imaging"]["token"]

        old_h = os.environ.get("MEDCARE_HOME")
        os.environ["MEDCARE_HOME"] = str(pdir / "state")
        try:
            sid = viewer.catalog()["series"][0]["series"]
            compute3d.segment_3d(tok, sid, seeds=[[6, 16, 16]], lower=70.0, upper=120.0, roi_mm=40.0, save_as="m_core")
            compute3d.segment_3d(tok, sid, seeds=[[6, 16, 16]], lower=20.0, upper=120.0, roi_mm=40.0, max_radius_mm=[6.0, 6.0, 6.0], save_as="m_wide")

            # 1. Multi-model & cross-series ensemble uncertainty halo
            ens = compute3d.ensemble_uncertainty_3d(
                tok, sid, mask_names=["m_core"],
                cross_series_masks=[{"series": sid, "mask": "m_wide", "guide_organ": "m_wide"}],
                save_prefix="test_ens",
            )
            self.assertEqual(ens["models_count"], 2)
            self.assertEqual(len(ens["cross_modality_registrations"]), 1)
            self.assertGreater(ens["unanimous_core_ml"], 0.0)
            self.assertGreaterEqual(ens["uncertainty_margin_halo_ml"], 0.0)

            # 2. 3D IBSI Radiomics + Multi-Phase TIC
            rad = radiomics.enhancement_and_radiomics_3d(
                tok, sid, target_point=[6, 16, 16], lesion_mask="m_core",
                phases=[{"name": "venous", "series": sid}],
            )
            self.assertGreater(rad["radiomics_3d"]["shape_3d"]["sphericity"], 0.1)
            self.assertEqual(len(rad["multi_phase_tic"]), 1)

            # 3. Standard DICOM-SEG export (`1.2.840.10008.5.1.4.1.1.66.4`)
            seg_out = dicom_seg.export_dicom_seg(tok, sid, structures=["m_core", "test_ens_core"])
            self.assertEqual(seg_out["sop_class_uid"], "1.2.840.10008.5.1.4.1.1.66.4")
            ds_seg = pydicom.dcmread(seg_out["dicom_seg_path"], stop_before_pixels=True)
            self.assertEqual(str(ds_seg.Modality), "SEG")
        finally:
            if old_h is None:
                os.environ.pop("MEDCARE_HOME", None)
            else:
                os.environ["MEDCARE_HOME"] = old_h
