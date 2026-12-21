"""Isolated synthetic MCP preflight. Zero real patient data, Git or NFS dependencies."""
import json, os, tempfile
from pathlib import Path
from pydicom import Dataset, FileMetaDataset
from pydicom.fileset import FileSet
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid
from . import viewer


def fixture(folder: Path):
    raw_cd = folder / "raw/CD01"
    fs = FileSet()
    study, series, ref = generate_uid(), generate_uid(), generate_uid()
    for n, z in enumerate([0, 1, 2, 3], 1):
        d = Dataset()
        d.file_meta = FileMetaDataset()
        d.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        d.SOPClassUID = CTImageStorage
        d.SOPInstanceUID = generate_uid()
        d.PatientID, d.PatientName = "SYNTHETIC", "Demo^Case"
        d.StudyInstanceUID, d.SeriesInstanceUID, d.FrameOfReferenceUID = study, series, ref
        d.StudyDate, d.StudyTime, d.StudyID = "20260101", "120000", "1"
        d.Modality, d.SeriesNumber, d.InstanceNumber = "CT", 1, n
        d.Rows, d.Columns = 64, 96
        d.PixelSpacing = [1.0, 0.5]
        d.SamplesPerPixel, d.PhotometricInterpretation = 1, "MONOCHROME2"
        d.BitsAllocated = d.BitsStored = 16
        d.HighBit, d.PixelRepresentation = 15, 0
        d.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        d.ImagePositionPatient = [0, 0, z]
        d.PixelData = (viewer.np.arange(64 * 96, dtype="<u2") + n).tobytes()
        fs.add(d)
    fs.write(raw_cd)
    records = folder / "records.json"
    labs = "date,panel,test,unit,result_as_recorded,review,source,locator\n2026-01-01,biochem,ALT,U/L,22,synthetic,demo,1\n"
    records.write_text(json.dumps({
        "commit": "synthetic",
        "files": {
            "records/timeline.md": "# Synthetic Case\n",
            "records/labs/results.csv": labs,
            "records/followup/README.md": "# Followup\n",
            "imaging/index.csv": "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n",
            "imaging/reports.md": "# Imaging Reports\n",
        },
    }))
    os.environ["MEDCARE_RECORDS"] = str(records)
    os.environ["MEDCARE_HOME"] = str(folder / "state")
    os.environ.pop("MEDCARE_VM_CONFIG", None)
    viewer.build(viewer.audit(folder / "raw")["token"])


def main():
    os.umask(0o077)
    from . import server
    with tempfile.TemporaryDirectory() as d:
        fixture(Path(d))
        server.mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
