# How to Drop Patient Files Here (30-Second Guide)

This folder is an **isolated single-patient workspace** located outside the `medcare` code repository. Raw binaries and local indexes are excluded from Git via `.gitignore`.

## 1. Where do I put files?

| What you have | Drop it into this folder | Notes |
|---|---|---|
| **Hospital PDF reports, lab slip photos, discharge summaries** | `inbox/` | Extracted **100% offline** into `state/drafts/` for review (never uploaded to cloud OCR). |
| **Hospital DICOM CDs or exported cloud-film `.dcm` folders** | `raw/<FolderOrCDName>/` | Put each CD or study in its own subfolder, e.g. `raw/CD01/DICOMDIR...` or `raw/CT_2026/*.dcm`. |
| **Reviewed clinical timeline & imaging text reports** | `records/timeline.md`, `imaging/reports.md` | Plain Markdown with line-level provenance. |
| **Structured labs, medications, vitals/drains, events, exams** | `records/labs/results.csv`, `records/medications.csv`, `records/vitals_io.csv`, `records/events.csv`, `records/exams.csv` | Preserve original units, reference ranges, and `↑/↓/≈` symbols. |

## 2. One command to ingest, index, wire up your AI Agent, and verify

After dropping new files into `inbox/` or `raw/` (or editing `records/`), run:

```bash
medcare up . --agent claude   # or: orca | devin | cursor | codex | none
```

`medcare up` automatically extracts offline `inbox/` drafts, detects `DICOMDIR` vs plain `.dcm` folders in `raw/`, builds de-identified 3D spatial & Modality-LUT indexes, writes your Agent's MCP configuration, and runs a full health check across all 36 VM-Core tools (or 42 tools when the optional `gpu` plugin is enabled).
