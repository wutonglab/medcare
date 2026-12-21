import json, shutil, tempfile, unittest
from pathlib import Path
from pydicom import Dataset, FileMetaDataset, dcmread
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, MRImageStorage, MultiFrameGrayscaleWordSecondaryCaptureImageStorage, RLELossless, generate_uid
from medcare_engine.pipeline import ingest, reconcile, scan


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cd = self.root / "CD01"
        fs = FileSet()
        study, series = generate_uid(), generate_uid()
        for n, z in enumerate([0, 1, 2, 3], 1):
            d = Dataset()
            d.file_meta = FileMetaDataset()
            d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
            d.SOPClassUID = CTImageStorage
            d.SOPInstanceUID = generate_uid()
            d.PatientID, d.PatientName = "TEST", "Synthetic"
            d.StudyInstanceUID, d.SeriesInstanceUID = study, series
            d.StudyDate, d.StudyTime, d.StudyID = "20260101", "120000", "1"
            d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 1, n
            d.Rows = d.Columns = 2
            d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
            d.BitsAllocated = d.BitsStored = 16
            d.HighBit, d.PixelRepresentation = 15, 0
            d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
            d.ImagePositionPatient = [0, 0, z]
            d.PixelData = bytes(8)
            fs.add(d)
        fs.write(self.cd)
        self.p = next(p for p in self.cd.rglob("*") if p.is_file() and p.name != "DICOMDIR")

    def test_replay_and_ingest(self):
        shutil.copytree(self.cd, self.root / "CD02")
        r = scan(self.root)
        self.assertEqual(r["summary"]["counts"]["duplicate"], 4)
        self.assertEqual(r["summary"]["frames"], 4)
        db = {}
        def mock(path, data=None):
            if data is None:
                return db[path.split("/")[2]]
            uid = str(hash(data))
            status = "AlreadyStored" if uid in db else "Success"
            db[uid] = data
            return json.dumps(dict(ID=uid, Status=status))
        self.assertEqual(ingest(self.root, r, mock), {"Success": 4})
        self.assertEqual(ingest(self.root, r, mock), {"AlreadyStored": 4})

    def test_missing_conflict_mixed_and_symlink(self):
        self.p.unlink()
        self.assertIn("missing", scan(self.root)["summary"]["errors"])

    def test_conflict(self):
        cd2 = self.root / "CD02"
        shutil.copytree(self.cd, cd2)
        p = cd2 / self.p.relative_to(self.cd)
        d = dcmread(p)
        d.PixelData = bytes([1] * 8)
        d.save_as(p)
        self.assertIn("uid_conflict", scan(self.root)["summary"]["errors"])

    def test_mixed_patient(self):
        d = dcmread(self.p)
        d.PatientID = "OTHER"
        d.save_as(self.p)
        self.assertIn("identity_or_empty", scan(self.root)["summary"]["errors"])

    def test_spacing_and_dwi_bval(self):
        cd2 = self.root / "CD02"
        fs = FileSet()
        series = generate_uid()
        inst = 1
        for b, zs in [(50.0, [0, 1, 2, 3]), (800.0, [0, 1, 2, 3])]:
            for z in zs:
                d = dcmread(self.p)
                d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = MRImageStorage
                d.SOPInstanceUID = d.file_meta.MediaStorageSOPInstanceUID = generate_uid()
                d.Modality, d.SeriesInstanceUID, d.InstanceNumber = "MR", series, inst
                d.ImagePositionPatient = [0, 0, z]
                d.DiffusionBValue = b
                fs.add(d)
                inst += 1
        fs.write(cd2)
        self.assertEqual(scan(self.root)["summary"]["spacing_flags"], 0)
        last = sorted(p for p in cd2.rglob("*") if p.is_file() and p.name != "DICOMDIR")[-1]
        d = dcmread(last)
        d.ImagePositionPatient = [0, 0, 10]
        d.save_as(last)
        self.assertEqual(scan(self.root)["summary"]["spacing_flags"], 1)

    def test_folder_export_without_dicomdir(self):
        raw_export = self.root / "folder_mode/Study01"
        raw_export.mkdir(parents=True)
        for idx, src in enumerate(sorted(p for p in self.cd.rglob("*") if p.is_file() and p.name != "DICOMDIR"), 1):
            shutil.copyfile(src, raw_export / f"slice_{idx:03d}.dcm")
        self.assertIn("directory_ValueError", scan(self.root / "folder_mode", allow_unindexed=False)["summary"]["errors"])
        ok = scan(self.root / "folder_mode", allow_unindexed=True)
        self.assertEqual(ok["summary"]["errors"], {})
        self.assertEqual(ok["summary"]["frames"], 4)
        self.assertEqual(ok["summary"]["mode"], "folder")

    def test_multiframe_rle_and_reconcile(self):
        d = dcmread(self.p)
        d.SOPClassUID = d.file_meta.MediaStorageSOPClassUID = MultiFrameGrayscaleWordSecondaryCaptureImageStorage
        d.NumberOfFrames = 2
        d.PixelData = bytes(range(16))
        d.compress(RLELossless)
        fs = FileSet()
        fs.add(d)
        fs.write(self.root / "CD02")
        r = scan(self.root)
        self.assertEqual(r["summary"]["errors"], {})
        self.assertEqual(r["summary"]["frames"], 6)
        rows = [x for x in r["rows"] if x["kind"] == "instance"]
        def get(path):
            if path == "/instances":
                return json.dumps(list(map(str, range(len(rows)))))
            row = rows[int(path.split("/")[2])]
            if path.endswith("/file"):
                return (self.root / row["path"]).read_bytes()
            return json.dumps({"MainDicomTags": {"SOPInstanceUID": row["uid"]}})
        self.assertEqual(reconcile(r, get), {"verified": 5})
