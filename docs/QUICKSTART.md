# 5-Minute Quickstart Guide (Human & Agent Golden Path)

This guide shows how to go from a fresh clone of `medcare` to analyzing a new patient case with **zero manual configuration**.

## 1. One-Time Environment Bootstrap (`~20s`)

```bash
git clone https://github.com/wutonglab/medcare.git
cd medcare
bash scripts/setup.sh
./bin/medcare demo
```

- Requires Linux or macOS with Python `3.11+` (`8–16 GiB RAM`, **`0 GPU` required** for all 36 core MCP tools).
- Optional OS packages on Ubuntu/Debian for offline PDF parsing, fallback Tesseract OCR, and CJK layout rendering:
  ```bash
  sudo apt-get install -y poppler-utils tesseract-ocr tesseract-ocr-chi-sim fonts-noto-cjk
  ```

## 2. Initialize a Patient Case Folder & Wire Up Your Agent (`medcare up`)

Always create patient folders **outside** the `medcare` repository (for example, `~/medcare-cases/case-001`):

```bash
./bin/medcare up ~/medcare-cases/case-001 --agent claude   # Options: orca | devin | claude | cursor | codex | none
```

## 3. Drop Patient Files Into Two Folders

1. **Hospital DICOM Studies** → Drop into `~/medcare-cases/case-001/raw/<StudyName>/`:
   - Standard hospital CD: `raw/CD01/DICOMDIR` + `DICOM/...`
   - Cloud-film download or USB `.dcm` folder (no `DICOMDIR`): `raw/CT_2026/*.dcm`
2. **Hospital PDF Reports & Lab Slip Photos** → Drop into `~/medcare-cases/case-001/inbox/` (extracted **100% offline** into `state/drafts/`).
3. **Reviewed Structured Timeline & CSVs** → Edit templates in `records/` (`timeline.md`, `labs/results.csv`, `medications.csv`, `vitals_io.csv`, `events.csv`, `exams.csv`) and `imaging/` (`reports.md`, `index.csv`).

## 4. Re-Run `medcare up` to Ingest, Index & Verify All 36 (or 42) Tools

```bash
./bin/medcare up ~/medcare-cases/case-001 --agent claude
```

`medcare up` automatically extracts `inbox/` drafts, detects `DICOMDIR` vs folder DICOMs, publishes `state/records.json` & de-identified `state/catalog.json`, writes your Agent's MCP config, and runs `probe` across all **36 VM-Core tools** (or **42 tools** if you enabled the optional GPU plugin via `./bin/medcare plugin enable ~/medcare-cases/case-001 gpu ...`).

## 5. Start Asking Multi-Disciplinary Clinical Questions

Open your Agent in the configured workspace and ask:
- *"Verify all synced clinical records and DICOM series, match reported slice numbers against native frames, and list any missing preoperative baseline tests."*
- *"Perform a 3-way review (surgical oncology, hepatopancreatobiliary surgery, perioperative medicine) using native 16-bit HU/ADC/PDFF values, 3D respiratory-registered phases, and 360° vessel contact profiles."*
