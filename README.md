# MedCare

**English** | **[简体中文](README.zh-CN.md)** · **[System Architecture & Zero-PHI Design](docs/ARCHITECTURE.md)** · **[Third-Party Notices & Citations](THIRD_PARTY_NOTICES.md)** · **License: Apache-2.0**

**MedCare** is an open-source, **Zero-PHI** clinical record governance and quantitative 3D DICOM surgical review **Model Context Protocol (MCP)** engine. It pairs frontier AI Agents (Orca Bot, Claude Code, Devin, Cursor, Codex) with **deterministic medical calculators, 16-bit native DICOM physics, 3D deformable registration, and optional stateless `/dev/shm` foundation-model segmentation**—without ever letting an LLM guess arithmetic or exposing raw patient disks.

> **Clinical & Regulatory Disclaimer:** MedCare is an open-source clinical informatics and quantitative imaging research aid (`"AS IS"` under Apache-2.0). It is **not** a cleared medical device (FDA / NMPA / CE) and never replaces primary review by attending physicians, radiologists, anesthesiologists, or histopathologists.

---

## 1. What Do You Need? (Prerequisites, GPU Memory & Data Security)

### (a) Virtual Machine / Host Requirements (Pure VM Core — **0 GPU Required**)
MedCare strictly separates its **36-tool Pure VM Core (`src/medcare_engine/`)** from its **6-tool Optional GPU Plugin (`plugins/gpu/`)**. You do **not** need a GPU to use MedCare:

| Deployment Mode | Recommended Host / VM Spec | Storage Needed | What Runs Here |
|---|---|---|---|
| **Single-VM / Laptop Quickstart** | 1× Linux (Ubuntu 22.04/24.04) or macOS VM · `2–4 vCPU` · **`8–16 GiB RAM`** · Python `3.11+` | `~30 GB SSD` (plus size of your DICOM studies) | All **36 Core MCP Tools**: longitudinal lab matrices, 12 biochemical conservation checks, perioperative risk cards, 16-bit DICOM HU/ADC/PDFF quantification, `SimpleITK` 3D B-spline registration, 360° vessel contact profiling, MPR/CPR, `DICOM-SEG` & offline 3D WebGL export. |
| **High-Isolation Dual-VM Production** *(Optional, [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md))* | **MedCare VM** (`4 vCPU / 16 GiB RAM`) + **Storage VM** (Read-Only `NFSv4.1 ro,root_squash` DICOM volume) | `30–60 GB` VM + expandable DICOM volume (`~1.3 GB` per thin-slice CT/MR disc) | Runs MCP under an unprivileged OS user (`mcview`) locked behind `OpenSSH ForceCommand` (`exit 126` on any shell command injection) so raw DICOM discs can never be modified or deleted. |

### (b) Optional GPU Plugin Memory Requirements (Per-Project & Overall)
If you attach a local CUDA GPU or a remote **NVIDIA DGX Spark** node (`./bin/medcare plugin enable <case_dir> gpu`), MedCare unlocks **6 deep-learning & offline VLM tools** (**42 MCP tools total**).

Because the GPU worker executes **one stateless ephemeral subprocess per request** in `/dev/shm` (RAM disk) and exits immediately—freeing **100% of VRAM and `/dev/shm`** after caching compact `.nii.gz` masks (~100 MiB total) on the CPU VM—**overall project GPU memory is governed by `max(single model)`, NOT the sum of all 8 models**:

| Overall GPU Tier | Discrete GPU (Separate VRAM + Host RAM) | Unified Memory (UMA: CPU + GPU + `/dev/shm` Shared Pool) | Capabilities Unlocked |
|---|---|---|---|
| **Tier 0: Pure VM Core** | **`0 GiB` VRAM** (No GPU) | Host `8–16 GiB` RAM only | All **36 Core MCP Tools** + overlay/mesh/radiomics on any cached masks. |
| **Tier 1: Minimum Full-Stack** | **`16 GiB` VRAM** (e.g., RTX 4080 / A4000 / T4 / L4) + **`32 GiB` Host RAM** (`/dev/shm >= 8 GiB`) | **`32 GiB` Unified Memory** | Runs **all 8 open-source GPU models** sequentially on thin-slice CT/MR & lab photos (`~25 GB` disk for prewarmed weights + CUDA venv; **`0` bytes** patient disk residue). |
| **Tier 2: Recommended Production** | **`24 GiB` VRAM** (e.g., RTX 3090 / 4090 / L4 / A10G) + `32–64 GiB` Host RAM | **`64 – 128 GB` Unified Memory** *(e.g., **NVIDIA DGX Spark GB10**, `121.69 GiB` usable — peak `< 15%`)* | Zero-compromise full-GPU Gaussian sliding-window stitching even on 700+ slice 0.625mm chest-abdomen-pelvis scans (`15–55s` per volume). |
| **Tier 3: Multi-Bed Warm Resident** | **`48 GiB` VRAM** (e.g., L40S / RTX 6000 Ada) | **`>= 64 GiB` Unified Memory** | Optional future daemon keeping all 8 models resident simultaneously (`~19 GiB` weights + `~22 GiB` multi-stream activations ≈ `41 GiB`). |

**Per-Model Peak GPU Memory Breakdown** *(benchmarked on a 506-slice `512×512×506` 1.0mm CT / 80-slice 3.0T MR, including `~0.9 GiB` CUDA context)*:
1. **`DKFZ nnUNet_panorama`** (`ResEncUNet-L`, 6-class CT PDAC/duct/vessel, full-GPU stitching): **`9.5–12.5 GiB` VRAM** | **`13.0–16.5 GiB` UMA** *(system peak)*
2. **`TotalSegmentator v2`** (117-class CT / 50-class MR / Couinaud liver segments): **`7.5–10.5 GiB` VRAM** (`3.5–4.5 GiB` with `--fast`) | **`11.5–14.5 GiB` UMA**
3. **`Qwen2.5-VL-3B-Instruct`** (`BF16 + SDPA` offline medical slip verification): **`8.5–10.2 GiB` VRAM** | **`10.0–11.8 GiB` UMA**
4. **`DKFZ PANTHER Task 1`** (`ResEncUNet-L`, T1w CE MRI pancreatic tumor): **`5.5–7.5 GiB` VRAM** | **`7.5–9.5 GiB` UMA**
5. **`MONAI DiNTS`** (`96³` sliding window, `sw_batch=8`, CT pancreas/tumor): **`5.0–6.8 GiB` VRAM** | **`8.0–10.5 GiB` UMA**
6. **`Stanford Merlin 3D`** (whole-volume 3D CT 20+ finding zero-shot screen): **`3.8–5.2 GiB` VRAM** | **`5.5–7.0 GiB` UMA**
7. **`TorchXRayVision`** (`DenseNet121` 18-pathology chest X-ray): **`0.9–1.3 GiB` VRAM** | **`1.5–2.0 GiB` UMA**
8. **`RapidOCR` (ONNXRuntime)** (row-aligned offline slip OCR, CPU default): **`0 GiB` VRAM** | **`0.5–0.9 GiB` UMA**

### (c) How Is Patient Privacy Guaranteed? (7-Layer Defense-in-Depth)
1. **Strict Code vs. Data Physical Separation**: Patient files live strictly **outside** this repository (`~/medcare-cases/<id>`), with `inbox/`, `raw/`, and `state/` blocked by `.gitignore` and CI Zero-PHI scanners.
2. **De-Identified DICOM Hashing & Pixel Masking**: Study/Series UIDs are mapped to irreversible SHA-256 tokens (`0600` local map never exposed via MCP); `sr_summary` strips `PersonName`/`UID` tags; ultrasound/fluoroscopy top burned-in name bars are cropped/masked automatically.
3. **Zero-Residue `/dev/shm` GPU Coprocessing**: Before calling a GPU node, the CPU VM strips **100% of DICOM tags** in memory and streams anonymous voxel arrays over SSH into `/dev/shm` (RAM disk, `0700`), wiped in a `finally` block (**`0` bytes written to GPU SSD**).
4. **100% Offline Document OCR & VLM Cross-Check**: Lab photos in `inbox/` are processed locally (`OpenCV` + `RapidOCR` + local `Qwen2.5-VL-3B`)—never sent to third-party cloud OCR APIs.
5. **Minimal De-Identified Frontier LLM Context**: Online LLMs cannot browse `inbox/` or raw `/mnt` discs; they only invoke controlled read-only MCP tools returning de-identified metrics and slices, while printable HTML reports leave name/MRN blanks for offline handwriting.
6. **Read-Only Storage & Restricted SSH Sandbox**: Production NFS mounts use `ro,root_squash`, and SSH keys enforce `restrict,command="..."` (`exit 126` on any shell injection).
7. **Cryptographic Six-Principles Reconciliation (`check1..check6`)**: Every report embeds a tamper-evident `medcare-reconcile-chain.v1` SHA-256 manifest anchored to immutable Git `commit` and imaging `token`.

---

## 2. Out-of-the-Box Golden Path (3 Commands — Human or AI Agent)

### Option A: Hand It Straight to Your AI Agent (Zero Manual Config)
Paste this single prompt into **Claude Code, Devin, Orca Bot, Cursor, or Codex**:
> *"Clone `https://github.com/wutonglab/medcare.git`, follow `AGENTS.md` to run `bash scripts/setup.sh` and `./bin/medcare demo`, then run `./bin/medcare up ~/medcare-cases/case-01` and tell me which folder to drop my PDFs and DICOMs into."*

### Option B: Run the 3 Golden-Path Commands Yourself

```bash
# 1. Clone & bootstrap (.venv + 21 unit tests + synthetic 36-tool demo in ~20s):
git clone https://github.com/wutonglab/medcare.git
cd medcare
bash scripts/setup.sh
./bin/medcare demo

# 2. Initialize a patient workspace outside the repo (creates drop-in folders & MCP config):
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # or: orca | devin | cursor | codex

# 3. Drop your files into ~/medcare-cases/case-01/ and re-run `medcare up`:
#    - Put PDF reports / lab slip photos into:  ~/medcare-cases/case-01/inbox/
#    - Put DICOM CDs or .dcm folders into:      ~/medcare-cases/case-01/raw/<StudyName>/
#    - Edit structured timeline / CSVs in:      ~/medcare-cases/case-01/records/ & imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude
```

`medcare up` automatically extracts offline `inbox/` drafts, detects `DICOMDIR` vs plain `.dcm` folders (even grouping loose `raw/*.dcm` files automatically), builds de-identified 3D indexes, writes your Agent's MCP config + Skills (`clinical-review`, `medical-report-typesetting`, `medcare-onboarding`), and verifies all 36 (or 42) tools end-to-end.

---

## 3. Complete 42 MCP Tools Reference (`36 VM Core + 6 Optional GPU Plugin`)

### Pure VM Core Tools (`src/medcare_engine/` · 36 Tools · Zero GPU Required)

| Category | MCP Tool | Deterministic Capability |
|---|---|---|
| **Snapshot & Labs** | `patient_files`, `patient_text`, `labs`, `labs_overview` | Immutable `commit`-locked file listing, line-numbered text reader, synonym-aware lab search & full longitudinal matrix with unit-normalized slopes and reference-jump alerts |
| **Clinical & Periop Brains** | `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack` | Exact `ALBI / MELD-Na / CKD-EPI eGFR / CrCl / FIB-4 / AG / Onodera PNI`, drug-lab safety alerts (SGLT2i eDKA, metformin, ARB, K+), Whipple multi-drain ISGPS POPF/PPH surveillance, `ARISCAT / RCRI / Caprini / NRS-2002`, AJCC `pTNM`, `DPYD/UGT1A1` chemo dosing & family outpatient checklists |
| **Reconciliation Gate** | `reconcile_audit` | Executable Six-Principles audit (`check1` biochemical/segment conservation .. `check6` cryptographic report manifests) |
| **DICOM Navigation & Review** | `studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status` | Multi-phase/echo/`b`-value catalog, `Series/InstanceNumber` locator, 1–16 frame contact sheets, native 8-bit windowed frames with 3D mask contour overlays, 1:1 ROI crops, de-identified radiation dose SR & visual-challenge full-scan audit |
| **3D Physics, Registration & Surgical Planning** | `quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen` | Pre-windowing Modality-LUT stats (HU/ADC/PDFF/R2*), 3D Jacobian volume & 4-zone density sub-volumes, 3D LPS distance, cross-series projection, `SimpleITK` rigid/B-spline respiratory registration, Maurer 3D surface clearance, oblique MPR/CPR, rotational 3D MRCP MIP & chest cardiothoracic ratio (`CTR`) |
| **Radiomics, Surgical Masks & Standards** | `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg` | NCCN 72-sector 360° vessel contact angle & narrowing, virtual hepatectomy plane `FLR%` & portal Voronoi territories, CT L3 sarcopenia/VAT, 3D registered RECIST 1.1 follow-up, multi-phase TIC & 3D IBSI radiomics, multi-model consensus core & surgical margin uncertainty halo, offline 360° WebGL/STL & standard binary `DICOM-SEG` |

### Optional Stateless GPU Plugin Tools (`plugins/gpu/` · 6 Tools)

| MCP Tool | Stateless `/dev/shm` Capability |
|---|---|
| `gpu_status` | Probes CUDA/UMA capacity, architecture, `worker_sha256` parity & readiness of all 8 upstream models |
| `gpu_segment_organs` | 3D `TotalSegmentator v2` (`total` 117-class CT, `total_mr` 50-class MR, Couinaud `liver_segments` `FLR%`, `liver_vessels`, `lung_nodules`, `tissue_types`) |
| `gpu_specialist_models` | Specialist models: `nnunet_panorama` (*Lancet Oncol* 2026 6-class CT PDAC/CBD/PD/vessels), `nnunet_panther_mr` (*MedIA* 2026 1st-place T1w CE MRI tumor), `monai_pancreas_tumor` (`DiNTS`) & `cxr_torchxrayvision` |
| `gpu_merlin_3d_findings` | Stanford `Merlin` (*Nature* 2026) whole-volume 3D CT foundation VLM zero-shot second-reader screen across 20+ findings |
| `gpu_vlm_dual_intake` | Offline dual-channel document verification (`RapidOCR` + local `Qwen2.5-VL-3B-Instruct`) with digit-level discrepancy gating |
| `gpu_ocr_inbox_image` | High-speed row-aligned offline medical table OCR in `/dev/shm` with zero disk residue |

---

## 4. Documentation, Open-Source Attribution & License

- **[System Architecture & Zero-PHI Design (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)** — Full hardware/software stack, Online LLM + Orca Bot collaboration model, dataflows, GPU sizing & 7-layer privacy design.
- **[5-Minute Colleague Quickstart (`docs/QUICKSTART.md`)](docs/QUICKSTART.md)** · **[GPU Plugin Setup (`plugins/gpu/README.md`)](plugins/gpu/README.md)** · **[High-Isolation Dual-VM Deployment (`docs/DEPLOY-VM.md`)](docs/DEPLOY-VM.md)**
- **[Third-Party Notices & Academic Citations (`THIRD_PARTY_NOTICES.md`)](THIRD_PARTY_NOTICES.md)** — Complete credits and paper citations for `TotalSegmentator`, `nnU-Net v2`, `PANORAMA` (*CC-BY-NC-4.0 non-commercial weights*), `PANTHER` (*CC-BY-4.0*), `Stanford Merlin`, `MONAI`, `TorchXRayVision`, `Qwen2.5-VL`, `RapidOCR`, `SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, and `mcp`.
- **License**: MedCare source code is licensed under **[Apache License 2.0](LICENSE)**. See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
