# MedCare

**English** | **[简体中文](README.zh-CN.md)** · **[System Architecture](docs/ARCHITECTURE.md)** · **[5-Min Quickstart](docs/QUICKSTART.md)** · **[Third-Party Citations](THIRD_PARTY_NOTICES.md)** · **License: Apache-2.0**

**MedCare v2.1** is an open-source (`Apache-2.0`), **Zero-PHI**, **CPU-first** clinical record governance, specialty-aware model-pack orchestration (`N=7` packs · `24` distinct external models), and quantitative 16-bit 3D DICOM review **Model Context Protocol (MCP)** engine for clinicians, researchers, hospital IT/AI teams, and patient families working with AI Agents (**Devin, Cursor, Claude Code, Codex, Orca Bot**).

## Project Mission

MedCare is built on three explicit engineering and scientific commitments:
1. **Full Attribution & Zero-Bundling Respect for Upstream Medical AI**: This repository distributes **zero** third-party model weights. Every external segmentation, speech, retrieval, OCR, and multimodal model (`N=24` distinct models across `N=7` packs; see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)) is fetched or mounted read-only from its official upstream source with transparent SPDX license metadata (`personal_noncommercial_default` for personal/family care out-of-the-box, optional `--commercial-only` / `MEDCARE_COMMERCIAL_ONLY=1` filter, isolated `LGPL-3.0-only` CLI subprocesses, and upstream `LicenseRef-Google-HAI-DEF` disclosure).
2. **MedCare's Own Deterministic Clinical & Zero-PHI Engineering Build**: All clinical math, 16-bit DICOM physics, registration, privacy isolation, and report verification are clean-room `Apache-2.0` code built in this repository—**36 pure-CPU MCP tools** (`0` GPU required; `check2` statically bans `import torch`), **three-tier Zero-PHI isolation** (CPU control plane + read-only `NFSv4.1 ro,root_squash` DICOM & checksum-verified model root + stateless GPU worker), the **`check1..check6` cryptographic chain**, and **dual-track Zero-Layer flat HTML reports**.
3. **Agent-First Out-of-the-Box & Skill-ified Workflow**: Anyone cloning this repository can hand a single prompt to **Devin, Cursor, Claude Code, Codex, or Orca Bot**; `medcare up --agent <devin|cursor|claude|codex|orca>` merges workspace MCP server configs (including `.codex/config.toml` for Codex and an `orca-bot/` scaffold for Orca) and installs all **5 built-in Agent Skills** (`medcare-autopilot`, `medcare-onboarding`, `medcare-pack-ops`, `clinical-review`, `medical-report-typesetting`) from `templates/skills/` into each CLI's native discovery directory (`.devin/skills/`, `.cursor/skills/`, `.claude/skills/`, `.codex/skills/`, and `orca-bot/{skills,.devin/skills}/`) via per-file `O_NOFOLLOW` replacement under a pinned workspace `root_fd`.

| Scope | What We Cite (Upstream Community · Zero Weights Bundled) | What We Build (`wutonglab/medcare` · `Apache-2.0`) |
|---|---|---|
| **Clinical & 3D Core** | Peer-reviewed equations (`CKD-EPI 2021`, `MELD-Na`, `ALBI`, `ARISCAT`, `RCRI`, `Caprini`, `NRS-2002`, `ISGPS`, `IBSI`) & open libraries (`SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, `mcp`). | **36 pure-CPU MCP tools**: `check1` conservation audit (`4` biochemical identity types + separate drain & optional cached Couinaud segment checks, verified via non-zero applicable counts), drug-lab washout rules, native 16-bit `HU/ADC/PDFF` physics, 3D B-spline respiratory registration, 360° vessel contact arcs, MPR/CPR, offline WebGL, `DICOM-SEG`, and `medcare ward` `0700` multi-bed isolation boards. |
| **Specialty AI (`N=24`)** | **24 distinct upstream models** across **7 packs** (`TotalSegmentator`, `PANORAMA`*, `PANTHER`, `MONAI DiNTS`, `Merlin`, `TorchXRayVision`, `Qwen2.5-VL-3B`*, `RapidOCR`, `TotalSpineSeg`, `SpineNet`*, `DentalSegmentator`, `ToothFairy2`, `MedSAM`, `MedSAM2`*, `BiomedCLIP`, `SenseVoiceSmall`, `faster-whisper` `small`/`large-v3-turbo`, `MedCPT` `Query`/`Article`, `bge-m3`, `MedSigLIP-448`, `MedGemma` `4B`/`27B`). | Declarative **`medcare pack`** registry/recommender (`26` catalog entries), symlink-free `O_NOFOLLOW` checksum-verified `medcare_models_manifest.json`/`LEDGER.json` guards, personal-use best-model default + opt-in `--commercial-only` filter, restricted `OpenSSH ForceCommand` (`exit 126`), and stateless **+6 GPU MCP tools** (`42` total). |
| **Agent & Delivery** | Agent CLI ecosystems (`Devin`, `Cursor`, `Claude Code`, `Codex`, `Orca`). | One-command `setup.sh` + synthetic `demo`, `medcare up` drop-in intake (including offline scanned-PDF page-rasterized OCR fallback), `medcare plan` ↔ `medcare check` (`C0`–`C9`) closed-loop audit, **5 Agent Skills** (`templates/skills/`), `check1..check6` (`tol=0.0` lab parity, temporal causality & delta-check guards), and three-track **Clinician MDT Briefs + Family Guides + Zero-PHI Mobile Visit Cards** (`build-papers`, `verify-all`, `build-cards`). |

### End-to-End Clinical & AI-Clinician Journey
1. **Digital Hospital Intake**: Drop hospital PDFs (embedded text or scanned PDFs via local page-rasterized OCR), lab slip photos, outpatient audio notes, cloud-film `.dcm` exports, or DICOM CDs into an isolated workspace outside this repo (`inbox/` & `raw/`).
2. **Agent-Driven Pure-CPU Base Setup & Planning**: `medcare up` extracts local drafts offline, builds de-identified 16-bit 3D spatial indexes, and activates **36 deterministic CPU MCP tools** (`core-cpu`, **0 GPU required**); `medcare plan` inspects `P1`–`P8` readiness.
3. **Specialty- & Hardware-Aware On-Demand Packs**: `medcare pack recommend` inspects case modalities and hardware (`auto | cpu | gpu-16g | gpu-24g | gpu-32g | gpu-64g | uma-128g`) to select the best hardware-fitting clinical models across all 12 capability slots (`S1`–`S12`) by default for personal/family care (never auto-downloading weights; pass `--commercial-only` or set `MEDCARE_COMMERCIAL_ONLY=1` to exclude non-commercial models); `medcare pack enable` records pack state in `state/packs.json` (with optional `--model-root` checksum preflight).
4. **Three-Track Deliverables with Scoped Verification**: Generates SHA-256 checksum-verified (`check1..check6`, `tol=0.0` exact lab parity) **Clinician MDT Reference Briefs** and **Patient/Family Plain-Language Guides** (`verify-all`, audited with workspace intake/MCP/packs by `medcare check` `C0`–`C9`), alongside **v4 3-tier Mobile Clinic/Care Cards** (`medcare build-cards` -> `0700`/`0600` private `cards/`, independently gated by `build-cards`'s deterministic heuristic clinical-humility regex pre-screen with mandatory `requires_human_clinical_signoff: true`, allowlist-only `scene_preset` prompt export, `<= 2` `exams` item guard, and `medcare check-layout --zero-layer`; `medcare check` does not audit `cards/`).

![MedCare v2.0 Three-Tier Decoupled Architecture and 7-Pack Workflow](docs/assets/medcare-architecture-en.png)

> **Clinical & Regulatory Disclaimer:** MedCare is an open-source clinical informatics and quantitative imaging research aid (`"AS IS"` under Apache-2.0). It is **not** a cleared medical device (FDA / NMPA / CE) and never replaces primary review by attending physicians, radiologists, anesthesiologists, or histopathologists.

---

## 1. Why MedCare? (What Problem Does It Solve & How?)

Pasting lab slip photos or 8-bit CT screenshots directly into a general LLM fails in real clinical workflows for three fundamental reasons. MedCare fixes each one architecturally:

| Why Raw LLM Chat Fails on Medical Cases | How MedCare Solves It (Core Principle) | What Clinicians & Families Actually Get |
|---|---|---|
| **1. Arithmetic & Unit Hallucination**<br>LLMs miscalculate `MELD-Na / ALBI / eGFR`, miss cross-hospital unit flips (`g/L ↔ mg/L`), or overlook perioperative drug washouts (e.g., SGLT2i eDKA). | **Deterministic Local Clinical Engine (`36 CPU Tools`)**<br>All physiological scores, `check1` conservation checks (`4` biochemical identity types such as `TBil = DBil + IBil`, `TP = Alb + Glb`, `A/G`, `WBC` 5-diff sum—requiring non-zero applicable counts—plus separate drain checks), drug-lab safety rules, and ISGPS multi-drain surveillance execute in unit-tested Python—**zero LLM mental math**. | Verified HIS-style longitudinal lab tables, `ARISCAT / RCRI / Caprini / NRS-2002` risk cards, and plain-language family outpatient checklists. |
| **2. 8-Bit Screenshots Lose 3D Anatomy**<br>Chat screenshots destroy 16-bit Hounsfield/ADC/PDFF values, suffer breath-hold slice shifts across phases, and cannot measure 3D vessel clearance. | **Native 16-Bit DICOM Physics + Optional 3D AI**<br>Reads native Modality-LUT voxels, runs `SimpleITK` 3D B-spline respiratory registration, scans 360° vessel contact angles, and fuses CT (`PANORAMA`) + MRI (`PANTHER`) masks into a **surgical margin uncertainty halo**. | Zero-layer surgeon MDT briefs with **exact hospital PACS slice numbers**, interactive offline 360° **WebGL 3D models**, and standard **`DICOM-SEG`** files. |
| **3. Cloud Upload Leaks Patient Privacy**<br>Uploading raw hospital discs or identified lab photos to external OCR/cloud APIs exposes PHI. | **Read-Only Vault + Stateless Ephemeral GPU Worker**<br>Raw DICOMs stay read-only; 3D tools strip DICOM tags in RAM before streaming anonymous voxels to a stateless worker (`0700` `/dev/shm` preferred, OS `tempdir` fallback); slip OCR runs locally on CPU (`medcare up`) or over trusted SSH with caller-side redaction before any online LLM call. | Reproducible, SHA-256 checksum-verified evidence (`check1..check6`) with explicit per-path privacy boundaries and zero public cloud uploads of raw studies. |

---

## 2. Out-of-the-Box Quickstart (60 Seconds for Clinicians & Agents)

### Option A: One-Sentence Prompt for Your AI Agent (Recommended)
Paste this into **Claude Code, Orca Bot, Devin, Cursor, or Codex**:
> *"Clone `https://github.com/wutonglab/medcare.git`, follow `AGENTS.md` to run `bash scripts/setup.sh` and `./bin/medcare demo`, then run `./bin/medcare up ~/medcare-cases/case-01` and tell me which folder to drop my PDFs and DICOMs into."*

### Option B: Three Terminal Commands

```bash
# 1. Clone & verify environment (~20s, runs a 100% synthetic 3D CT + lab showcase — no patient data needed):
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. Create an isolated patient workspace outside the code repo (writes Agent MCP config & atomically installs all 5 Skills):
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # Options: orca | devin | claude | cursor | codex

# 3. Drop your files into two folders and re-run `medcare up`:
#    • Hospital PDFs / lab slip photos  -->  ~/medcare-cases/case-01/inbox/
#    • DICOM CDs or .dcm folders        -->  ~/medcare-cases/case-01/raw/<StudyName>/
#    • Reviewed timeline & lab CSVs     -->  ~/medcare-cases/case-01/records/ & imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude

# 4. Inspect case modalities & hardware tier, then optionally record specialty pack state (does not download weights):
./bin/medcare pack recommend ~/medcare-cases/case-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/case-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/case-01 hepatobiliary-gpu                             # optional: --model-root <dir> | --commercial-only
./bin/medcare pack enable ~/medcare-cases/case-01 spine-mri-gpu                                 # full examples: docs/ARCHITECTURE.md
./bin/medcare pack enable ~/medcare-cases/case-01 general-multimodal-gpu                        # personal/family default; upstream HAI-DEF terms apply

# 5. Generate verified Zero-Layer Family & Clinician Reference Papers, Mobile Visit Cards, and C0-C9 closed-loop check:
./bin/medcare build-papers ~/medcare-cases/case-01 --out-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/case-01 --reports-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare build-cards ~/medcare-cases/case-01/cards-spec.json --out ~/medcare-cases/case-01/cards --json
./bin/medcare plan ~/medcare-cases/case-01 --output ~/medcare-cases/case-01/state/plan.json
./bin/medcare check ~/medcare-cases/case-01 --plan ~/medcare-cases/case-01/state/plan.json
```

`medcare up` extracts local `inbox/` drafts recursively (note `pdftotext` reads embedded PDF text layers only and does not OCR scanned PDF pages; scanned PDFs fall back to bounded offline `pdftoppm`/`sips` + `RapidOCR`/`Tesseract` page OCR as `needs_human_review`, and files missing backends are surfaced in `inbox_skipped` separately from MCP `READY`), detects `DICOMDIR` CDs vs. exported `.dcm` folders, builds de-identified 3D spatial indexes, merges MCP config (`.mcp.json`, `.devin/mcp_config.local.json`, `.cursor/mcp.json`, `.codex/config.toml`, or the `orca-bot/` scaffold), installs all 5 built-in Skills (`medcare-autopilot`, `medcare-onboarding`, `medcare-pack-ops`, `clinical-review`, `medical-report-typesetting`) per file via `O_NOFOLLOW`, and probes MCP registration plus representative tool calls across all 36 (or 42) tools.

### Declarative Specialty & Modality Model Packs (`medcare pack` · `N=7` Packs, `26` Catalog Entries → `24` Models)

| Pack ID | Tier | Catalog Rated RAM / VRAM / UMA | License Class | Clinical Scope & Pinned Upstream Components |
|---|---|---|---|---|
| `core-cpu` | CPU *(built-in)* | `2.0` / `0` / `0 GiB` | `commercial_ok` | 36 deterministic clinical calculators, 16-bit DICOM physics, `SimpleITK` 3D registration, MPR/CPR/WebGL, `DICOM-SEG`, `check1..check6` (+ local `RapidOCR`) |
| `voice-clinic-cpu` | CPU | `1.5` / `0` / `1.8 GiB` *(opt `2.4G`)* | `attribution_required` | Offline consultation/ward-round ASR (`FunAudioLLM/SenseVoiceSmall` + `Systran/faster-whisper-small` + optional `faster-whisper-large-v3-turbo`) |
| `research-rag-cpu` | CPU | `0.9` / `0` / `1.2 GiB` *(opt `2.8G`)* | `commercial_ok` | PubMed `ncbi/MedCPT` Query+Article encoders (`NCBI Public Domain Notice`; catalog `CC0-1.0`) + optional `BAAI/bge-m3` + IBSI radiomics / `tableone` / `lifelines` |
| `hepatobiliary-gpu` | GPU | `16.0` / `16.0` / `32.0 GiB` | `non_commercial_research_only`* | Hepatobiliary/PDAC CT/MR (`TotalSegmentator`, `MONAI DiNTS`, `PANTHER`, `Merlin`, `TorchXRayVision`, `RapidOCR`, *`PANORAMA`, *`Qwen2.5-VL-3B`) |
| `spine-mri-gpu` | GPU | `6.0` / `4.0` / `4.0 GiB` | `lgpl_subprocess`* | Spine MRI/CT (`neuropoly/totalspineseg` `LGPL-3.0-only` CLI subprocess + `vertebrae_body` `Apache-2.0` + optional *`SpineNet` academic code & weights) |
| `dental-cbct-gpu` | GPU | `12.0` / `12.0` / `12.0 GiB` | `attribution_required` | Dental/craniofacial CBCT & OPG (`SlicerDentalSegmentator` + `TotalSegmentator` 77-class `teeth` & `craniofacial_structures` + optional `ToothFairy2`) |
| `general-multimodal-gpu` | GPU | `6.0` / `10.0` / `58.5 GiB` | `gated_terms_required`* | Promptable `MedSAM` + `BiomedCLIP` + optional *`MedSAM2` (research/education weights) + optional gated `MedSigLIP-448` & `MedGemma` (`4B` / `27B`) |

*Catalog & Gate Contract (`src/medcare_engine/packs_catalog.json`): `26` catalog entries minus `core-cpu` built-in tools and deduplicating `TotalSegmentator`'s 3 task entries = `23` catalog models + built-in `RapidOCR` = **`24` distinct models** (`#1–#8` wired into `worker.py` online MCP actions + local `medcare up`; `#9–#24` registered in workspace pack state and run via standalone offline CLI/scripts + `import-nifti`/`inbox/`, while online `box_guided_2d` is pure-CPU `OpenCV GrabCut`). `medcare pack enable` writes workspace state (`state/packs.json`) only—it does not automatically fetch or mount weights, and `--model-root <dir>` is optional (when passed, CLI preflight requires a symlink-free directory containing a non-world-writable `medcare_models_manifest.json` or `LEDGER.json`; `SHA256SUMS` alone is rejected). Personal/family non-commercial use is enabled by default across `recommend`, `enable`, `run`, and GPU workers while preserving exact upstream SPDX metadata (`--allow-noncommercial` and `--accept-gated-terms` remain accepted for compatibility); pass `--commercial-only` or set `MEDCARE_COMMERCIAL_ONLY=1` (`MEDCARE_ALLOW_NONCOMMERCIAL=0`) to block `non_commercial_research_only` models (`PANORAMA`, `Qwen2.5-VL-3B`, `SpineNet`, `MedSAM2`) and fall back cleanly to commercial/attribution options.*

### 12-Slot Capability × Hardware-Tier Pipeline (`pipeline_slots` · Zero Rival Duplication)

`medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` organizes `25` external catalog entries (`23` distinct external models + built-in `RapidOCR` = **`24` surveyed models**) into **12 non-overlapping capability slots (`S1`–`S12`) across 4 clinical stages**, always preserving an executable pure-CPU `core-cpu` fallback and selecting **at most one** active model option per task (or distinct modality/sub-role on `S6` and `S9`):
- **Stage 1 — `intake`**: **`S1` Offline Lab/Report OCR** (`cpu_fallback`: `RapidOCR` PP-OCRv4 + `check1` conservation; GPU research dual-check: `Qwen2.5-VL-3B`) · **`S2` Offline Clinic/Ward-Round ASR** (`cpu_fallback` plain-text note intake; `subprocess_cpu` RAM ladder: `faster-whisper-small` `1.0G` MIT → `SenseVoiceSmall` `1.5G` → `faster-whisper-large-v3-turbo` `2.4G` RAM, `0` VRAM).
- **Stage 2 — `imaging`**: **`S3` Whole-Body 3D CT/MR Anatomy Base** (`cpu_fallback`: 16-bit `HU/ADC/PDFF` + `SimpleITK` 3D registration; GPU: `TotalSegmentator` `fast` on `gpu-16g`, `full` on `gpu-24g+`) · **`S4` Contrast CT Pancreas** (`cpu_fallback`: multiphase HU & vessel geometry; GPU commercial: `MONAI DiNTS` `6.8G`; GPU research: `PANORAMA` 6-class `12.5G`) · **`S5` Contrast MRI Pancreas** (`cpu_fallback`: `ADC/PDFF/R2*` & dynamic curve; GPU: `PANTHER` Task 1 `7.5G`) · **`S6` Full-Spine 3D Seg & Grading** (`cpu_fallback`: sagittal/axial geometry & canal; GPU `segmentation` sub-role: `TotalSegmentator:vertebrae_body` `4.0G` Apache-2.0 or `TotalSpineSeg` `3.5G` LGPL CLI; GPU `grading` sub-role: `SpineNet` `2.2G` research) · **`S7` Dental 3D CBCT** *(optional; `cpu_fallback`: CBCT MPR/CPR; tiered `gpu-16g` `DentalSegmentator` `4.2G` → `gpu-24g` `ToothFairy2` `8.5G` → `gpu-32g+` `TotalSegmentator:teeth+craniofacial` `10.5G`)* · **`S8` Interactive Lesion Seg** (`cpu_fallback`: `core-cpu` `roi`/`quant`/`quant_3d`/`segment_3d` 16-bit ROI & caliper measurement, whereas `box_guided_2d` `OpenCV GrabCut` requires optional `gpu` plugin; GPU commercial 2D: `MedSAM` `2.4G`; GPU research 3D: `MedSAM2` `3.6G`).
- **Stage 3 — `screening`**: **`S9` 3D CT Second-Reader & 2D CXR Screening** (`cpu_fallback`: deterministic specialty checklist; `ct_3d_second_reader`: `Stanford Merlin` `5.2G`; `cxr_2d_screening`: `TorchXRayVision` `1.3G`) · **`S10` 2D Zero-Shot Plane Triage** *(optional; `cpu_fallback`: DICOM Tag routing; GPU light: `BiomedCLIP` `1.9G` MIT; GPU HD: `MedSigLIP-448` `4.2G` gated)*.
- **Stage 4 — `evidence_reasoning`**: **`S11` Offline Clinical Guideline & Literature RAG** (`cpu_fallback`: offline `core-cpu` local clinical record & 4-way evidence-anchor review with zero network; `subprocess_cpu` RAM ladder: coupled `MedCPT` Query+Article `0.9G` EN → `BAAI/bge-m3` `2.8G` ZH+EN, `0` VRAM) · **`S12` Multimodal Clinical Reasoning Pre-Screen** (`cpu_fallback`: deterministic calculators + 4-way separation; `gpu-16g..gpu-32g` gated: `MedGemma 1.5 4B` `9.8G`; `gpu-64g` / `uma-128g` gated: `MedGemma 27B` `58.5G` VRAM/UMA + host RAM).

---

## 3. Hardware Prerequisites, GPU Memory Sizing & Privacy Guarantees

### (a) Virtual Machine / Host Requirements (**0 GPU Required for Core**)

| Deployment Mode | Host / VM Spec | Disk Space | Capabilities |
|---|---|---|---|
| **Single-VM / Laptop Quickstart** | 1× Linux (Ubuntu 22.04/24.04) or macOS VM · `2–4 vCPU` · **`8–16 GiB RAM`** · Python `3.11+` | `~30 GB SSD` (+ DICOM study size) | Runs **all 36 Core MCP Tools** on pure CPU (`SimpleITK` registration, 16-bit physics, MPR/CPR, WebGL, `DICOM-SEG`, lab conservation). |
| **High-Isolation Dual-VM Production** *(Optional, [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md))* | **MedCare VM** (`4 vCPU / 16 GiB RAM`) + **Storage VM** (Read-Only `NFSv4.1 ro,root_squash`) | `30–60 GB` + DICOM NFS volume | Runs MCP under unprivileged user `mcview` behind `OpenSSH ForceCommand` (`exit 126` on shell injection); raw DICOMs are physically read-only. |

### (b) Optional GPU & Model Pack Memory Sizing (`18/24` GB10-Measured vs. `6/24` Catalog-Rated)

![MedCare v2.0 18 GB10-Measured vs 6 Catalog-Rated GPU Memory Chart](docs/assets/medcare-gpu-memory-en.png)

Because remote SSH GPU invocations run in short-lived worker processes whose CUDA memory is reclaimed on exit—whereas local client paths execute in-process without spawning a new SSH worker per call, and `gpu_vlm_dual_intake` combines `RapidOCR` + `Qwen2.5-VL-3B` in one workflow (while ~`80–120 MiB` `.nii.gz` masks cache on the CPU control plane)—**sequential GPU capacity is governed by the peak per serial workload rather than summing all `N=24` models**:
- **`18/24` Models (`75.0%`, `N=24`) Verified in Air-Gapped DGX Spark GB10 Synthetic Zero-PHI Runs** (`121.69 GiB` total / `~118 GiB` available UMA, `HF_HUB_OFFLINE=1`, `0` `/dev/shm` residuals): **`15` on GB10 CUDA 13.0** (`#19+#20` `MedCPT` Query+Article measured jointly at `851.52 MiB` / `0.83 GiB`) + **`3` on Armv9 Grace CPU at `0 GiB` CUDA** (standalone RSS: `RapidOCR` `1,089.42 MiB`, `faster-whisper-large-v3-turbo` `2,194.82 MiB`, `faster-whisper-small` combined-only run), peaking at **`MedGemma 27B` `51.59 GiB` (`52,833.14 MiB`) CUDA allocated (`3.78 tok/s`)** and **`MedGemma 1.5 4B` `8.18 GiB` (`18.30 tok/s`)**, with the **remaining `16` measured models `<= 4.15 GiB`** (`TotalSpineSeg` `4.15 GiB`).
- **`6/24` Models (`25.0%`, `N=24`, `#2–#7`: `PANORAMA`, `PANTHER`, `MONAI DiNTS`, `Merlin`, `TorchXRayVision`, `Qwen2.5-VL-3B`)**: wired and unit-tested in `worker.py` with **`packs_catalog.json` catalog-rated VRAM/UMA budgets** (`1.3–12.5 GiB` VRAM / `2.0–16.5 GiB` UMA), pending shared-library staging and synthetic Zero-PHI benchmark receipts.

| Tier (`--hardware`) | Discrete GPU (VRAM + Host RAM) | Unified Memory (UMA) | Verified Coverage & Catalog Design Scope |
|---|---|---|---|
| **Tier 0: `cpu`** | **`0 GiB` VRAM** | Host `8–16 GiB` RAM | All 36 Core MCP Tools + cached mask overlays + CPU-tier packs (`voice-clinic-cpu`, `research-rag-cpu`, local `RapidOCR`; `0 MiB` CUDA). |
| **Tier 1: `gpu-16g`** | **`16 GiB` VRAM** + **`32 GiB` Host RAM** (writable `/dev/shm >= 8 GiB` advised) | **`32 GiB` Unified Memory** | Covers all **17 non-27B measured models** sequentially (measured max `MedGemma 4B` `8.18 GiB`) and targets catalog-rated `#2–#7` (max `PANORAMA` `12.5G` VRAM / `16.5G` UMA; full-volume receipts pending). |
| **Tier 2: `gpu-24g` / `uma-128g`** | **`24 GiB` VRAM** + `32–64 GiB` Host RAM | **`64–128 GB` UMA** *(verified on **DGX Spark GB10** `121.69 GiB` total / `~118 GiB` avail)* | `24 GiB` discrete GPUs add thin-slice 3D sliding-window headroom; **GB10 (`uma-128g`) verified on `MedGemma 27B` BF16 (`52,833.14 MiB` / `51.59 GiB` alloc) plus 17 synthetic Zero-PHI models**. |
| **Tier 3: Department Headroom** *(planning)* | **`>= 48 GiB` VRAM** (`>= 80 GiB` planning rec. for 27B BF16) | **`>= 64–128 GB` UMA** *(planning rec.)* | Planning guidance only (*`48 GiB` VRAM cannot hold the GB10-measured `52,833.14 MiB` / `51.59 GiB` BF16 `MedGemma 27B` run; `>= 64 GiB` UMA and `>= 80 GiB` discrete VRAM are planning recommendations—not empirically verified minimums—and require runtime headroom plus target-hardware validation, or quantization; `medcare ward` provides `0700` multi-bed isolation boards, not a resident GPU scheduler*). |

### (c) Execution-Path Security, Manifest & Redaction Boundaries
1. **Physical Repo Isolation**: Patient folders live outside this repo; CI & `.githooks/pre-commit` (`check2`) block `.dcm` binaries, private keys, and RFC1918 LAN IPs.
2. **Irreversible SHA-256 DICOM Tokens**: Original paths stay in a `0600` local map; `sr_summary` strips `PersonName`/`UID`; ultrasound burned-in headers are masked.
3. **Conditional `/dev/shm` Ephemeral Scratch (`_shm_dir()`)**: `worker.py` creates `0700` scratch directories in `/dev/shm` when writable and wipes them in `finally` (`0` residuals across all `18/24` measured runs); **if `/dev/shm` is absent or non-writable, it falls back to the OS default `tempdir` (which may touch disk)**—verify `/dev/shm` permissions in production.
4. **3D De-Identified Voxels vs. Remote OCR Raw Bytes & Caller Redaction**: 3D tools (`gpu_segment_organs`, `PANORAMA`, `PANTHER`, `MONAI DiNTS`, `Merlin`) strip DICOM tags in RAM and transmit anonymous voxel arrays. Remote slip OCR tools (`gpu_ocr_inbox_image`, `gpu_vlm_dual_intake`) send raw `inbox/` image bytes to the trusted worker and return **unredacted** fields (`extracted_text` + `source_relpath` on single OCR; `source_relpath`, `vlm_key_findings`, `consensus_rows`, `vlm_all_extracted_labs` without `extracted_text` on dual VLM): use local CPU `medcare up` (`RapidOCR`) for zero-egress slips, and **redact OCR outputs on the caller side before sending to online LLMs**.
5. **CLI vs. Worker Checksum-Verified Manifest Scope**: Optional CLI `medcare pack enable --model-root <dir>` preflight accepts a non-world-writable `medcare_models_manifest.json` or `LEDGER.json` under a symlink-free root. At worker runtime (`O_NOFOLLOW`), shared `MEDCARE_MODEL_ROOT` requires `medcare_models_manifest.json`, and `TotalSegmentator` (#1), `PANORAMA` (#2), `PANTHER` (#3) (plus MONAI `.pt` fallback) always checksum-verify against `medcare_models_manifest.json`; default local safe-format candidates for `MONAI DiNTS` (#4 `JSON+safetensors`) and `Qwen2.5-VL` (#7) keep the manifest file optional and checksum-verify entries present in `medcare_models_manifest.json` when one exists; `Merlin` (#5) and `TorchXRayVision` (#6) invoke upstream loaders directly.
6. **Read-Only NFS & `OpenSSH ForceCommand`**: `NFSv4.1 ro,root_squash` prevents raw study mutation; `run-worker` rejects any `SSH_ORIGINAL_COMMAND` (`exit 126`).
7. **Six-Principles Cryptographic Chain (`check1..check6`)**: Every deliverable embeds a SHA-256 hash-verified `medcare-reconcile-chain.v1` manifest with strict cell-level lab claim verification.

---

## 4. Complete 42 MCP Tools (`36 VM Core + 6 Optional GPU Plugin`)

| Layer | Module | Tools |
|---|---|---|
| **Pure VM Core (36)** | Snapshot & Longitudinal Labs | `patient_files`, `patient_text`, `labs`, `labs_overview` |
| **Pure VM Core (36)** | Clinical, Periop, Oncology & Family | `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit` |
| **Pure VM Core (36)** | DICOM Review & Dose Audit | `studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status` |
| **Pure VM Core (36)** | 3D Physics, Registration & MPR/CPR | `quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen` |
| **Pure VM Core (36)** | Surgical Planning, Radiomics & Standards | `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg` |
| **GPU Plugin (+6)** | Stateless GPU & Local Slip AI | `gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` |

---

## 5. Documentation, Upstream Citations & License

- **[System Architecture & 24-Model Playbook (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)** · **[5-Min Quickstart (`docs/QUICKSTART.md`)](docs/QUICKSTART.md)** · **[DGX Spark GB10 Guide (`docs/DEPLOY-DGX-SPARK.md`)](docs/DEPLOY-DGX-SPARK.md)** · **[GPU Plugin (`plugins/gpu/README.md`)](plugins/gpu/README.md)** · **[Dual-VM Production (`docs/DEPLOY-VM.md`)](docs/DEPLOY-VM.md)**
- **[Third-Party Notices & Academic Citations (`THIRD_PARTY_NOTICES.md`)](THIRD_PARTY_NOTICES.md)** — Verified upstream repositories, upstream license terms alongside catalog literals, code-vs.-weights boundaries, and academic references for **all `24` distinct external models across `7` packs** (`TotalSegmentator`, `PANORAMA`, `PANTHER`, `MONAI DiNTS`, `Stanford Merlin`, `TorchXRayVision`, `Qwen2.5-VL-3B`, `RapidOCR`, `TotalSpineSeg`, `SpineNet`, `SlicerDentalSegmentator`, `ToothFairy2`, `MedSAM`, `MedSAM2`, `BiomedCLIP`, `SenseVoiceSmall`, `faster-whisper-small`, `faster-whisper-large-v3-turbo`, `MedCPT` `Query`/`Article`, `BAAI/bge-m3`, `MedSigLIP-448`, `MedGemma` `4B`/`27B`) plus `SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, and `mcp`. Zero third-party model weights are distributed in this repository.
- **License**: **[Apache License 2.0](LICENSE)** · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
