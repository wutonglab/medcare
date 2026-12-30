# MedCare

**English** | **[简体中文](README.zh-CN.md)** · **[System Architecture](docs/ARCHITECTURE.md)** · **[5-Min Quickstart](docs/QUICKSTART.md)** · **[Third-Party Citations](THIRD_PARTY_NOTICES.md)** · **License: Apache-2.0**

**MedCare** is an open-source, **Zero-PHI**, **CPU-first** clinical record governance, specialty-aware on-demand model pack platform, and quantitative 3D DICOM review **Model Context Protocol (MCP)** engine for clinicians, researchers, IT/AI teams, and patient families using AI Agents (Devin, Cursor, Orca Bot, Claude Code, Codex).

### End-to-End Clinical & AI-Clinician Journey
1. **Digital Hospital Intake**: Drop hospital PDFs, lab slip photos, outpatient audio notes, cloud-film `.dcm` exports, or DICOM CDs into an isolated local workspace (`inbox/` & `raw/`).
2. **Agent-Driven Pure-CPU Base Setup**: `medcare up` extracts local drafts, builds de-identified 16-bit 3D spatial indexes, and activates **36 deterministic CPU MCP tools** (`core-cpu`, **0 GPU required**).
3. **Specialty- & Hardware-Aware On-Demand Packs**: `medcare pack recommend` inspects case modalities (hepatobiliary CT/MR, spine MRI, dental CBCT/OPG, clinic audio, literature RAG) and host hardware (`cpu | gpu-16g | gpu-24g | uma-128g`) to recommend pinned CPU/GPU model packs with license guardrails (`--allow-noncommercial`) and shared read-only model roots (`--model-root /mnt/models/medcare`).
4. **Standardized Dual-Track Reference Reports & Showcase**: Generates provenance-signed (`check1..check6`) **Clinician MDT Reference Briefs** alongside **Patient/Family Plain-Language Guides**—giving IT/AI engineers and clinicians a concrete, zero-hallucination collaboration bridge across specialties.

<p align="center">
  <img src="docs/assets/medcare-architecture-en.png" alt="MedCare System Architecture and Zero-PHI Data Boundary" width="100%" />
</p>

> **Clinical & Regulatory Disclaimer:** MedCare is an open-source clinical informatics and quantitative imaging research aid (`"AS IS"` under Apache-2.0). It is **not** a cleared medical device (FDA / NMPA / CE) and never replaces primary review by attending physicians, radiologists, anesthesiologists, or histopathologists.

---

## 1. Why MedCare? (What Problem Does It Solve & How?)

Pasting lab slip photos or 8-bit CT screenshots directly into a general LLM fails in real clinical workflows for three fundamental reasons. MedCare fixes each one architecturally:

| Why Raw LLM Chat Fails on Medical Cases | How MedCare Solves It (Core Principle) | What Clinicians & Families Actually Get |
|---|---|---|
| **1. Arithmetic & Unit Hallucination**<br>LLMs miscalculate `MELD-Na / ALBI / eGFR`, miss cross-hospital unit flips (`g/L ↔ mg/L`), or overlook perioperative drug washouts (e.g., SGLT2i eDKA). | **Deterministic Local Clinical Engine (`36 CPU Tools`)**<br>All physiological scores, 12 biochemical conservation laws (`TBil = DBil + IBil`), drug-lab safety checks, and ISGPS multi-drain rules execute in unit-tested Python—**zero LLM mental math**. | Verified HIS-style longitudinal lab tables, `ARISCAT / RCRI / Caprini / NRS-2002` risk cards, and plain-language family outpatient checklists. |
| **2. 8-Bit Screenshots Lose 3D Anatomy**<br>Chat screenshots destroy 16-bit Hounsfield/ADC/PDFF values, suffer breath-hold slice shifts across phases, and cannot measure 3D vessel clearance. | **Native 16-Bit DICOM Physics + Optional 3D AI**<br>Reads native Modality-LUT voxels, runs `SimpleITK` 3D B-spline respiratory registration, scans 360° vessel contact angles, and fuses CT (`PANORAMA`) + MRI (`PANTHER`) masks into a **surgical margin uncertainty halo**. | Zero-layer surgeon MDT briefs with **exact hospital PACS slice numbers**, interactive offline 360° **WebGL 3D models**, and standard **`DICOM-SEG`** files. |
| **3. Cloud Upload Leaks Patient Privacy**<br>Uploading raw hospital discs or identified lab photos to external OCR/cloud APIs exposes PHI. | **Read-Only Vault + Stateless `/dev/shm` RAM**<br>Raw files stay local; lab photos run through **100% offline** `RapidOCR + Qwen2.5-VL`; DICOM tags are stripped in RAM before streaming to a GPU node's `/dev/shm` (**`0` bytes written to GPU disk**). | Complete peace of mind: reproducible, SHA-256 commit-signed evidence (`check1..check6`) with zero raw PHI leaving your environment. |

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

# 2. Create an isolated patient workspace outside the code repo (auto-wires your Agent's MCP & Skills):
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # Options: orca | devin | claude | cursor | codex

# 3. Drop your files into two folders and re-run `medcare up`:
#    • Hospital PDFs / lab slip photos  -->  ~/medcare-cases/case-01/inbox/
#    • DICOM CDs or .dcm folders        -->  ~/medcare-cases/case-01/raw/<StudyName>/
#    • Reviewed timeline & lab CSVs     -->  ~/medcare-cases/case-01/records/ & imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude

# 4. Inspect case modalities & hardware tier, then optionally enable specialty CPU/GPU packs:
./bin/medcare pack recommend ~/medcare-cases/case-01
./bin/medcare pack list --tier all

# 5. Auto-generate standardized dual-track Zero-Layer Family & Clinician Reference Papers + full verification:
./bin/medcare build-papers ~/medcare-cases/case-01 --out-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/case-01 --reports-dir ~/medcare-cases/case-01/reports --age 70 --sex F
```

`medcare up` automatically extracts offline `inbox/` drafts, detects standard `DICOMDIR` CDs vs. exported `.dcm` folders, builds de-identified 3D spatial indexes, installs 3 built-in Agent Skills (`medcare-onboarding`, `clinical-review`, `medical-report-typesetting`), and probes all 36 (or 42) MCP tools.

### Declarative Specialty & Modality Model Packs (`medcare pack`)

| Pack ID | Tier | Peak RAM / VRAM / UMA | License Class | Clinical Scope & Pinned Upstream Components |
|---|---|---|---|---|
| `core-cpu` | CPU *(built-in)* | `2.0 GiB` RAM · `0` GPU | `commercial_ok` | 36 deterministic clinical calculators, 16-bit DICOM physics, `SimpleITK` 3D registration, MPR/CPR/WebGL, `DICOM-SEG`, `check1..check6` |
| `voice-clinic-cpu` | CPU | `1.5 GiB` RAM · `0` GPU | `attribution_required` | Offline consultation/ward-round ASR (`FunAudioLLM/SenseVoiceSmall` + `Systran/faster-whisper-small`) |
| `research-rag-cpu` | CPU | `0.9 GiB` RAM · `0` GPU | `commercial_ok` | PubMed `ncbi/MedCPT` Query+Article encoders (`CC0-1.0`) + IBSI radiomics / `tableone` / `lifelines` |
| `hepatobiliary-gpu` | GPU | `16+ GiB` VRAM / `32+ GiB` UMA | `non_commercial_research_only`* | Hepatobiliary/PDAC CT/MR (`TotalSegmentator`, `MONAI DiNTS`, `PANTHER`, `Merlin`, *`Qwen2.5-VL-3B`, *`PANORAMA CC-BY-NC-SA-4.0`) |
| `spine-mri-gpu` | GPU | `4.0 GiB` VRAM / UMA | `lgpl_subprocess`* | Spine MRI/CT (`neuropoly/totalspineseg` LGPL-3.0 subprocess + `vertebrae_body` Apache-2.0 + optional *`SpineNet` non-commercial code & weights) |
| `dental-cbct-gpu` | GPU | `12.0 GiB` VRAM / UMA | `attribution_required` | Dental/craniofacial CBCT & OPG (`SlicerDentalSegmentator` + `TotalSegmentator` 77-class `teeth` & `craniofacial_structures` + optional `ToothFairy2`) |
| `general-multimodal-gpu` | GPU | `3.6–58.5 GiB` *(capacity-scaled)* | `gated_terms_required`* | Promptable `MedSAM` + `BiomedCLIP` + optional *`MedSAM2` (research/education weights) + optional gated `MedSigLIP-448` & `MedGemma` (`4B` / `27B`) |

*\*Packs containing non-commercial research weights are hard-blocked unless `--allow-noncommercial` is passed (and `MEDCARE_ALLOW_NONCOMMERCIAL=1` on the GPU worker). Pass `--model-root /mnt/models/medcare` (with a verified `medcare_models_manifest.json`) to mount a shared read-only weight library.*

---

## 3. Hardware Prerequisites, GPU Memory Sizing & Privacy Guarantees

### (a) Virtual Machine / Host Requirements (**0 GPU Required for Core**)

| Deployment Mode | Host / VM Spec | Disk Space | Capabilities |
|---|---|---|---|
| **Single-VM / Laptop Quickstart** | 1× Linux (Ubuntu 22.04/24.04) or macOS VM · `2–4 vCPU` · **`8–16 GiB RAM`** · Python `3.11+` | `~30 GB SSD` (+ DICOM study size) | Runs **all 36 Core MCP Tools** on pure CPU (`SimpleITK` registration, 16-bit physics, MPR/CPR, WebGL, `DICOM-SEG`, lab conservation). |
| **High-Isolation Dual-VM Production** *(Optional, [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md))* | **MedCare VM** (`4 vCPU / 16 GiB RAM`) + **Storage VM** (Read-Only `NFSv4.1 ro,root_squash`) | `30–60 GB` + DICOM NFS volume | Runs MCP under unprivileged user `mcview` behind `OpenSSH ForceCommand` (`exit 126` on shell injection); raw DICOMs are physically read-only. |

### (b) Optional GPU Plugin Memory Sizing (Per-Model & Overall)

<p align="center">
  <img src="docs/assets/medcare-gpu-memory-en.png" alt="Per-Model Peak GPU Memory and Hardware Tiers" width="100%" />
</p>

Because the GPU worker executes **one stateless ephemeral subprocess per call** in `/dev/shm` and exits immediately (freeing 100% of VRAM and `/dev/shm` while `.nii.gz` masks ~100 MiB stay cached on the CPU VM), **total GPU memory required equals `max(single model)` + headroom—NOT the sum of all 8 models**:

| Tier | Discrete GPU (VRAM + Host RAM) | Unified Memory (UMA Shared Pool) | Summary |
|---|---|---|---|
| **Tier 0: Pure CPU Core** | **`0 GiB` VRAM** | Host `8–16 GiB` RAM | All 36 Core MCP Tools + cached mask overlays. |
| **Tier 1: Minimum Full-Stack** | **`16 GiB` VRAM** (RTX 4080 / A4000 / T4 / L4) + **`32 GiB` Host RAM** (`/dev/shm >= 8G`) | **`32 GiB` Unified Memory** | Runs **all 8 GPU models** sequentially (`~25 GB` disk for weights + venv; **`0` bytes** patient disk residue). |
| **Tier 2: Recommended Sweet Spot** | **`24 GiB` VRAM** (RTX 3090 / 4090 / L4 / A10G) + `32–64 GiB` Host RAM | **`64 – 128 GB` Unified Memory** *(e.g., **NVIDIA DGX Spark GB10**, `121.69 GiB` usable — peak `< 14%`)* | Full-GPU Gaussian sliding-window stitching on 700+ slice 0.625mm scans (`15–55s` per volume). |
| **Tier 3: Multi-Bed Warm Daemon** | **`48 GiB` VRAM** (L40S / RTX 6000 Ada) | **`>= 64 GiB` Unified Memory** | Optional all-8-models warm-resident concurrency (`~41 GiB` peak). |

### (c) Seven-Layer Patient Data Security Summary
1. **Physical Repo Isolation**: Patient folders live outside this repo; CI & `.githooks/pre-commit` block `.dcm` binaries, private keys, and RFC1918 LAN IPs.
2. **Irreversible SHA-256 DICOM Tokens**: Original paths stay in a `0600` local map; `sr_summary` strips `PersonName`/`UID`; ultrasound burned-in headers are masked.
3. **Zero-Residue `/dev/shm` GPU Execution**: 100% of DICOM tags are stripped in RAM before streaming to `/dev/shm` (`0700`), wiped via `finally` (**`0` bytes on GPU SSD**).
4. **100% Local Dual-Channel Slip Intake**: `OpenCV + RapidOCR + Qwen2.5-VL-3B` verify lab slips offline without cloud OCR uploads.
5. **Minimal Frontier LLM Context**: Online LLMs read only de-identified tool outputs; HTML reports leave name/MRN blanks for offline handwriting.
6. **Read-Only NFS & `OpenSSH ForceCommand`**: Prevents raw study mutation and blocks arbitrary shell commands (`exit 126`).
7. **Six-Principles Cryptographic Chain (`check1..check6`)**: Every deliverable embeds a signed `medcare-reconcile-chain.v1` manifest.

---

## 4. Complete 42 MCP Tools (`36 VM Core + 6 Optional GPU Plugin`)

| Layer | Module | Tools |
|---|---|---|
| **Pure VM Core (36)** | Snapshot & Longitudinal Labs | `patient_files`, `patient_text`, `labs`, `labs_overview` |
| **Pure VM Core (36)** | Clinical, Periop, Oncology & Family | `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit` |
| **Pure VM Core (36)** | DICOM Review & Dose Audit | `studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status` |
| **Pure VM Core (36)** | 3D Physics, Registration & MPR/CPR | `quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen` |
| **Pure VM Core (36)** | Surgical Planning, Radiomics & Standards | `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg` |
| **GPU Plugin (+6)** | Stateless `/dev/shm` Foundation AI | `gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` |

---

## 5. Documentation, Upstream Citations & License

- **[System Architecture & Zero-PHI Design (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)** · **[5-Min Quickstart (`docs/QUICKSTART.md`)](docs/QUICKSTART.md)** · **[GPU Plugin (`plugins/gpu/README.md`)](plugins/gpu/README.md)** · **[Dual-VM Production (`docs/DEPLOY-VM.md`)](docs/DEPLOY-VM.md)**
- **[Third-Party Notices & Academic Citations (`THIRD_PARTY_NOTICES.md`)](THIRD_PARTY_NOTICES.md)** — Full citations and SPDX licenses for `TotalSegmentator`, `nnU-Net v2`, `MIC-DKFZ/nnUNet_panorama` (*upstream weights: `CC-BY-NC-SA-4.0` non-commercial*), `DKFZ PANTHER` (`CC-BY-4.0`), `Stanford Merlin`, `MONAI`, `TorchXRayVision`, `Qwen2.5-VL` (*code `Apache-2.0`, 3B weights `Qwen Research License`*), `RapidOCR`, `SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, and `mcp`. No third-party model weights are distributed in this repository.
- **License**: **[Apache License 2.0](LICENSE)** · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
