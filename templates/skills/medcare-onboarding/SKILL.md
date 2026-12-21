---
name: medcare-onboarding
description: Bootstrap a new MedCare deployment, initialize a single-patient drop-in workspace, ingest raw DICOMs/PDFs, and wire up MCP tools.
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# MedCare Agent Bootstrap & Patient Workspace Onboarding Playbook

When a user hands you the `medcare` repository and asks you to deploy it, verify the environment, or set up a workspace to read their medical reports and DICOM studies, follow this **exact deterministic Golden Path**:

## Step 1 — Bootstrap & Verify the Engine (Zero Patient Data Needed)
1. Ensure Python `3.11+` is available, then build `.venv` and run the synthetic regression suite:
   ```bash
   bash scripts/setup.sh
   ```
2. (Optional 5-second end-to-end showcase) Run the synthetic 36-tool demo workspace:
   ```bash
   ./bin/medcare demo
   ```

## Step 2 — Create or Update a Patient Workspace (`medcare up` Golden Path)
1. **Always create patient workspaces OUTSIDE the `medcare` program repository** (e.g. `~/medcare-cases/case-01`).
2. Run the single idempotent Golden-Path command:
   ```bash
   ./bin/medcare up ~/medcare-cases/case-01 --agent devin   # or: orca | claude | cursor | codex
   ```
3. Tell the user (or copy files they pointed you to) into the two drop-in folders:
   - **`~/medcare-cases/case-01/inbox/`**: Drop PDF discharge notes, lab slip photos, or text notes here.
   - **`~/medcare-cases/case-01/raw/<StudyName>/`**: Drop hospital DICOM CDs (`DICOMDIR` + `DICOM/`) or plain exported `.dcm` folders here.
4. Re-run `./bin/medcare up ~/medcare-cases/case-01 --agent devin`:
   - Automatically extracts `inbox/` into `state/drafts/` offline;
   - Automatically detects `DICOMDIR` vs plain `.dcm` folders (and even groups loose `raw/*.dcm` files into `raw/imported_study/`) to build de-identified `state/catalog.json`;
   - Validates & publishes `state/records.json` and verifies all 36 (or 42) MCP tools via `probe`.

## Step 3 — Optional Production VM Isolation & Optional GPU Plugin
- **No GPU available?** Stop here — all **36 VM-Core MCP tools** run 100% on CPU (`8–16 GiB RAM`).
- **Have a local CUDA GPU (`>=16 GiB VRAM`, `24 GiB` recommended) or remote NVIDIA DGX Spark (`>=32 GiB` Unified Memory)?**
  See `plugins/gpu/README.md` (`sudo bash plugins/gpu/scripts/dgx-spark-setup.sh ...` then `./bin/medcare plugin enable ~/medcare-cases/case-01 gpu ...`) to unlock the **6 stateless `/dev/shm` zero-residue deep-learning tools** (42 tools total).
- **Need multi-user / read-only NFSv4.1 + restricted SSH production isolation?**
  Follow `docs/DEPLOY-VM.md` (`scripts/vm-install.sh` + `scripts/refresh.sh` + `scripts/admin.sh`).

## Step 4 — Mandatory Privacy & Clinical Safety Redlines
- **Zero-PHI in Code Repo**: Never copy real patient files, `.dcm` slices, private keys, or LAN IPs into the `medcare` repository.
- **Evidence Four-Way Separation**: Always separate (1) Hospital verbatim reports, (2) Family/patient notes, (3) Quantitative DICOM/algorithmic measurements, and (4) Questions for the attending physician / pathologist. Never present algorithmic output as a definitive clinical diagnosis or alter prescriptions without physician orders.
