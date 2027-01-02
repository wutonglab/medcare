# MedCare — Agent Playbook & Repository Rules

This file guides AI Coding & Clinical Agents (Devin, Claude Code, Orca Bot, Cursor, Codex) for **both** (A) deploying MedCare & onboarding a user's patient files out-of-the-box, and (B) maintaining the `medcare` open-source engine.

---

## Part A: User & Agent Out-of-the-Box Deployment Guide (Golden Path)

If the user asks you to **"set up MedCare"**, **"deploy this repo"**, or **"analyze patient labs / PDFs / DICOMs"**, follow these 4 deterministic steps:

### 1. Bootstrap & Self-Test (`< 30s`, Zero Patient Data Needed)
```bash
bash scripts/setup.sh          # Creates .venv, installs core CPU dependencies, runs full unit test suite
./bin/medcare demo             # Runs a 100% synthetic 3D CT + lab showcase across all 36 core MCP tools
```
- **Host / VM Minimums (Pure VM Core)**: Linux or macOS, Python `3.11+`, `2–4 vCPU`, `8–16 GiB RAM`, `30 GB` disk, **`0 GPU` required**.

### 2. Initialize a Patient Workspace & Drop Files In (`medcare up`)
**CRITICAL**: Always create patient workspaces **outside** this Git repository (e.g., `~/medcare-cases/case-01`).
```bash
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # Options: orca | devin | claude | cursor | codex | none
```
Place (or ask the user to place) raw materials into the generated folders inside `~/medcare-cases/case-01/`:
- **`inbox/`** → Drop hospital PDF reports, lab slip photos/screenshots, or plain-text notes (extracted 100% offline into `state/drafts/`).
- **`raw/<StudyFolder>/`** → Drop hospital DICOM CDs (`raw/CD01/DICOMDIR`...) or exported cloud-film `.dcm` folders (`raw/CT_2026/*.dcm`).
- **`records/` & `imaging/`** → Populate reviewed Markdown (`records/timeline.md`, `imaging/reports.md`) and CSVs (`records/labs/results.csv`, `records/medications.csv`, `records/vitals_io.csv`, `records/events.csv`, `records/exams.csv`), then re-run:
```bash
./bin/medcare up ~/medcare-cases/case-01 --agent claude
```
`medcare up` recursively extracts `inbox/` drafts (note `pdftotext` extracts embedded PDF text layers only and does not OCR scanned PDF pages; scanned/blank PDFs or files missing `poppler-utils` `pdftotext` or `rapidocr-onnxruntime`/`tesseract-ocr` are surfaced in `inbox_skipped` / `inbox_skipped_files` separately from MCP `READY`), detects `DICOMDIR` vs folder DICOMs, builds de-identified 3D indexes, merges MCP config (`.mcp.json`, `.devin/mcp_config.local.json`, `.cursor/mcp.json`, `.codex/config.toml`, or an `orca-bot/` configuration scaffold — refusing cross-case rebinding across all MedCare entries under `flock`), installs all 6 built-in Agent Skills (`medcare-autopilot`, `medcare-onboarding`, `medcare-pack-ops`, `clinical-review`, `medical-report-typesetting`, `hospital-portal-intake`) via per-file `O_NOFOLLOW` replacement under one pinned workspace `root_fd`, and runs `probe` to verify MCP tool registration and representative calls.

### 3. Specialty- & Hardware-Aware Model Packs & Optional Stateless GPU Plugin
Run the case-inspection recommender to see prioritized CPU-first (`core-cpu`, `voice-clinic-cpu`, `research-rag-cpu`) and optional GPU (`hepatobiliary-gpu`, `spine-mri-gpu`, `dental-cbct-gpu`, `general-multimodal-gpu`) packs matched to present case files and hardware (`auto | cpu | gpu-16g | gpu-24g | uma-128g`):
```bash
./bin/medcare pack list --tier all
./bin/medcare pack recommend ~/medcare-cases/case-01
./bin/medcare pack enable ~/medcare-cases/case-01 voice-clinic-cpu --model-root /mnt/models/medcare
```
- **License & Shared Model Library Guardrails**: Personal/family non-commercial mode is the default—selecting, enabling, and running the best hardware-fitting clinical models across `S1`–`S12` (`hepatobiliary-gpu` `PANORAMA`/`Qwen2.5-VL-3B`, `spine-mri-gpu` `SpineNet`, `general-multimodal-gpu` `MedSAM2`/`MedSigLIP-448`/`MedGemma`) without extra flags while preserving truthful SPDX metadata (`--allow-noncommercial` and `--accept-gated-terms` remain backward-compatible; pass `--commercial-only` or set `MEDCARE_COMMERCIAL_ONLY=1` / `MEDCARE_ALLOW_NONCOMMERCIAL=0` to enforce commercial-only filtering). Shared `--model-root` requires a SHA-256 checksum-verified `medcare_models_manifest.json` or `LEDGER.json` (`SHA256SUMS` alone is rejected). Multi-profile workspaces accept `--profile <slug>`.
- **Unified All-in-One Container Deployment** (`core` & `all-in-one` targets with resource-adaptive `lite|standard|full` startup, `:8088` reports, `:3389` `medcare/medcare` RDP, and `127.0.0.1:9223` CDP): follow [`docs/DEPLOY-CONTAINER.md`](docs/DEPLOY-CONTAINER.md).
- **High-Isolation Dual-VM Deployment** (`MedCare VM` + read-only NFSv4.1 `Storage VM` + `OpenSSH ForceCommand`): follow [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md).
- **Optional Stateless GPU Plugin (`plugins/gpu` · unlocks 6 deep-learning tools -> 42 MCP tools total)**:
  - **Minimum GPU Memory**: `16 GiB` discrete VRAM (`24 GiB` recommended, + `32 GiB` host RAM with `/dev/shm >= 8 GiB`) OR `32 GiB` Unified Memory (`64–128 GB` recommended, e.g., NVIDIA DGX Spark GB10). Set `MEDCARE_MODEL_ROOT=/mnt/models/medcare` on the GPU worker for shared read-only weights.
  - Setup & hot-plug instructions: [`plugins/gpu/README.md`](plugins/gpu/README.md).

### 4. Standardized Cross-Specialty Review & Dual-Track Reporting Skills
- Follow the 4-step end-to-end journey: **(1) Digital hospital records/cloud-film/CD intake → (2) Agent-driven pure-CPU base setup (`medcare up`) → (3) `medcare pack recommend` specialty- & hardware-aware pack activation → (4) Standardized dual-track Clinician MDT Reference & Patient/Family Communication Reports** (`medcare build-papers` + `medcare verify-all`), bridging IT/AI engineers and clinical teams.
- Invoke [`medcare-autopilot`](templates/skills/medcare-autopilot/SKILL.md) for the master 6-stage clinical pipeline and [`medcare-pack-ops`](templates/skills/medcare-pack-ops/SKILL.md) for hardware probing, `pack install/manifest/enable/run`, and license guardrails.
- Invoke [`clinical-review`](templates/skills/clinical-review/SKILL.md) for the 6-step multi-disciplinary clinical & quantitative DICOM review SOP (strict 4-way separation of hospital text, family notes, non-diagnostic DICOM measurements, and physician questions).
- Invoke [`medical-report-typesetting`](templates/skills/medical-report-typesetting/SKILL.md) and run `./bin/medcare check-layout <html_or_dir> --zero-layer` whenever generating HTML reports.

---

## Part B: Engine Repository Contribution & Zero-PHI Rules

- **Strict Zero-PHI Redline**: This repository is a public, reusable open-source engine. **NEVER** commit real patient text, labs, DICOM slices, screenshots, RFC1918 private LAN IPs, SSH/API keys, or case-specific identifiers here. All unit tests must synthesize fixtures dynamically in `tempfile`.
- **Pure VM-Core Decoupling**: `src/medcare_engine/` must remain 100% free of `torch`, `CUDA`, or GPU-only packages (enforced by `./bin/medcare reconcile check2`). All GPU code belongs strictly under `plugins/gpu/`.
- **Mandatory Pre-Push Verification**: After modifying `src/`, `plugins/`, `bin/`, or `scripts/`, always run:
  ```bash
  PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
  PYTHONPATH=src .venv/bin/python tests/loopback.py
  ./bin/medcare reconcile check2
  ```
