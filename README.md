# MedCare

**Personal & Family Lifelong Medical Record Vault — Make Every 5-Minute Clinic Visit Count.**

**English** | **[简体中文](README.zh-CN.md)** · **[Quickstart](docs/QUICKSTART.md)** · **[Architecture](docs/ARCHITECTURE.md)** · **[DGX Spark Guide](docs/DEPLOY-DGX-SPARK.md)** · **[Third-Party Notices](THIRD_PARTY_NOTICES.md)** · **[Apache-2.0](LICENSE)**

`v2.1.0` · `Zero-PHI Local Vault` · `0 GPU Core (36 MCP Tools)` · `12 Slots / 24 Medical Models` · `16-Bit 3D DICOM` · `Devin | Cursor | Claude Code | Codex | Orca`

MedCare is a **personal and family lifelong medical record vault** built to organize **1, 3, 5, and 10–20+ years** of cross-hospital PDFs, lab slips, medications, cloud films, and 16-bit DICOM imaging in a private folder outside this repository (`~/medcare-cases/`). Powered by **36 pure-CPU MCP tools** (`0 GPU` required) and an optional stateless GPU plugin (**12 non-overlapping capability slots · 24 upstream medical models · +6 GPU tools = 42 MCP tools**), it bridges raw longitudinal records to calm family understanding, focused **5-minute clinic visits**, and source-traceable specialist previews.

```mermaid
flowchart LR
  subgraph Vault["Private Lifelong Vault (1–20+ Years)"]
    V1["Hospital PDFs & Lab Slips"]
    V2["Cloud Films & 16-Bit DICOM CDs"]
    V3["Meds, Surgeries & Clinic Notes"]
  end

  subgraph Engine["MedCare Local Engine (Zero-PHI)"]
    E1["36 Pure-CPU MCP Tools (0 GPU)"]
    E2["check1..check6 Parity (tol=0.0)"]
    E3["Optional Stateless GPU (12 Slots · 24 Models)"]
  end

  subgraph Outputs["Three-Tier Clinical Bridge"]
    T1["Tier 1 · Plain-Language Family Guide"]
    T2["Tier 2 · 5-Minute Clinic Visit Cards"]
    T3["Tier 3 · Specialist Clinical Brief + PACS Slices"]
  end

  Vault --> Engine --> Outputs
```

> **Non-Diagnostic Clinical Boundary:** MedCare is an open-source (`Apache-2.0`, `"AS IS"`) personal health record organization and quantitative imaging research aid. It is **not** a cleared medical device (FDA / NMPA / CE). Clinical diagnosis, staging, and treatment authority always belong to the attending physician.

---

## Why MedCare Exists — Two Real-World Pain Points

1. **General Consumer AI Cannot Hold Multi-Year, Multi-Modal Medical Data**
   Hospital IT is already mature: patients routinely download or carry home lab slips, PDF reports, cloud films, and 16-bit DICOM CDs across years and hospitals. Throwing scattered screenshots or fragments into general chat AI (such as ChatGPT or Doubao) fails structurally: context windows drop multi-year trajectories, LLMs hallucinate clinical arithmetic (`MELD-Na`, `ALBI`, `CKD-EPI 2021`) and cross-hospital unit conversions (`g/L` vs. `mg/L`), 8-bit screenshots destroy 16-bit `HU / ADC / PDFF` voxel physics, and fragmented replies turn raw numbers into misinterpretation and family anxiety.

2. **The "5-Minute Clinic Visit" Paradox**
   Even with top-tier specialists or international-department attending physicians, face-to-face outpatient time is usually **5–10 minutes**—often **under 5 minutes**. On one side of the desk sits a medical PhD with decades of clinical experience; on the other sits a patient or relative with zero medical training holding years of cross-hospital folders. Without structured preparation for both sides, precious clinic minutes are lost hunting through paper stacks instead of making clinical decisions.

---

## Three-Tier Mission

- **Tier 1 — Understand Your Own Records Without Misinterpretation**
  Honors the patient's right to know through deterministic local verification before any explanation is written. `reconcile check1` audits **4 biochemical identity types** (`TBil = DBil + IBil`, `TP = Alb + Glb`, `A/G`, and `WBC` 5-part differential sum, requiring non-zero applicable counts) alongside post-op drain checks, cross-hospital unit normalization, temporal causality (`specimen_date <= report_date`), and drug-lab washouts—producing a calm, stable, commonsense **Family Plain-Language Guide** (`build-papers` + `verify-all` at `tol=0.0` exact lab parity) that sharply lowers the misreading risk of ad-hoc public chatbots.

- **Tier 2 — Make Every "5-Minute Clinic Visit" Count**
  Compresses complex cross-hospital histories into scannable **5-Minute Visit Cards** (`medcare build-cards` -> `route | script | exams | notes | care` `1080px` mobile HTML/PNG cards in `0700`/`0600` private `cards/`). Cards cap diagnostic comparisons at `<= 2` items to avoid choice overload and are independently gated by `build-cards`'s deterministic clinical-humility regex pre-screen (`requires_human_clinical_signoff: true`) plus `medcare check-layout --zero-layer` (`medcare check` audits workspace records/MCP/packs and `reports/` rather than `cards/`), helping non-medical families bring 2–3 prioritized questions and answer physician history prompts in seconds.

- **Tier 3 — Evidence-Backed Rapid Clinical Preview for Top Specialists**
  Synthesizes **1 to 20+ years** of longitudinal labs, medications, operations, drains, and native **16-bit DICOM** studies (`SimpleITK` 3D B-spline respiratory registration, 360° vessel contact arcs, Couinaud liver segments, MPR/CPR, offline 3D WebGL, `DICOM-SEG`) into a zero-arithmetic-drift **Expert Clinical Brief** (`Clinician MDT Reference Brief`). Every datum carries exact source report IDs, timestamps, trend inflection points, and hospital **PACS series + slice anchors**, so specialists can audit a complex multi-year case accurately in minutes.

---

## Quick Start (`< 30s` Zero-GPU Bootstrap)

### Option A: One-Sentence Prompt for Your AI Agent
Paste into **Devin, Cursor, Claude Code, Codex, or Orca Bot**:
> *"Clone `https://github.com/wutonglab/medcare.git`, follow `AGENTS.md` to run `bash scripts/setup.sh` and `./bin/medcare demo`, then run `./bin/medcare up ~/medcare-cases/family-01` and tell me which folders to drop my PDFs and DICOMs into."*

### Option B: Three Terminal Steps

```bash
# 1. Bootstrap & self-test (< 30s, 0 GPU, runs a 100% synthetic 3D CT + lab showcase across 36 core MCP tools)
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. Initialize a private vault outside this repo, drop records into inbox/ & raw/<Study>/, and re-run up
./bin/medcare up ~/medcare-cases/family-01 --agent claude   # orca | devin | claude | cursor | codex | none
#    • Hospital PDFs, lab slip photos, notes  -->  ~/medcare-cases/family-01/inbox/
#    • Cloud-film .dcm folders or DICOM CDs   -->  ~/medcare-cases/family-01/raw/<StudyName>/
#    • Reviewed longitudinal CSVs & timeline  -->  ~/medcare-cases/family-01/records/ & imaging/
./bin/medcare up ~/medcare-cases/family-01 --agent claude

# 3. Generate verified Tier 1 & Tier 3 papers, C0–C9 closed-loop audit, and (with a card deck JSON) Tier 2 visit cards
./bin/medcare build-papers ~/medcare-cases/family-01 --out-dir ~/medcare-cases/family-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/family-01 --reports-dir ~/medcare-cases/family-01/reports --age 70 --sex F
./bin/medcare plan ~/medcare-cases/family-01 --output ~/medcare-cases/family-01/state/plan.json
./bin/medcare check ~/medcare-cases/family-01 --plan ~/medcare-cases/family-01/state/plan.json
# Once cards-spec.json is drafted (see medical-report-typesetting skill):
./bin/medcare build-cards ~/medcare-cases/family-01/cards-spec.json --out ~/medcare-cases/family-01/cards --json
```

`medcare up` extracts `inbox/` drafts offline (`pdftotext` reads embedded PDF text layers only and does not OCR scanned PDF pages; scanned PDFs automatically run bounded offline `pdftoppm`/`sips` + `RapidOCR`/`Tesseract` page OCR flagged `needs_human_review`, and missing backends surface in `inbox_skipped` separately from MCP `READY`), indexes de-identified 16-bit 3D volumes, merges workspace MCP config, installs all **5 built-in Agent Skills** (`medcare-autopilot`, `medcare-onboarding`, `medcare-pack-ops`, `clinical-review`, `medical-report-typesetting`) via per-file `O_NOFOLLOW` under a pinned `root_fd`, and probes all 36 (or 42) MCP tools.

---

## Technical Architecture & Verified Capability Stack

### 1. Pure-CPU Deterministic Core (`0 GPU` · `2–4 vCPU` · `8–16 GiB RAM`)
`src/medcare_engine/` runs on Linux or macOS (`Python 3.11+`, `~30 GB` disk) with **zero GPU dependencies** (`reconcile check2` statically bans `import torch`/CUDA). All **36 core MCP tools** execute locally in unit-tested Python—zero LLM mental math:
- **Longitudinal Records & Clinical Calculators (9)**: `patient_files`, `patient_text`, `labs`, `labs_overview`, `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit` (`CKD-EPI 2021`, `MELD-Na`, `ALBI`, `ARISCAT`, `RCRI`, `Caprini`, `NRS-2002`, `ISGPS`).
- **16-Bit DICOM Review & Dose Audit (9)**: `studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status`.
- **3D Physics, Registration & Surgical Planning (18)**: `quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen`, `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg`.

### 2. Optional Stateless GPU Plugin (`12` Capability Slots · `24` Medical Models · `+6` MCP Tools)
Enabling `plugins/gpu/` adds **6 MCP tools** (`gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` -> **42 MCP tools total**). `medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` maps **7 specialty packs** (`26` catalog entries = `23` external models + built-in `RapidOCR` = **24 distinct models**) onto **12 non-overlapping capability slots (`S1`–`S12`)** with pure-CPU `core-cpu` fallbacks and zero rival model duplication:
- **Stage 1 `intake`**: `S1` Offline Lab/Report OCR (`RapidOCR` / `Qwen2.5-VL-3B`) · `S2` Offline Clinic ASR (`faster-whisper-small`, `SenseVoiceSmall`, `faster-whisper-large-v3-turbo`).
- **Stage 2 `imaging`**: `S3` Whole-Body 3D CT/MR (`TotalSegmentator`) · `S4` Contrast CT Pancreas (`MONAI DiNTS` / `PANORAMA`) · `S5` Contrast MRI Pancreas (`PANTHER`) · `S6` Spine 3D Seg & Grading (`TotalSegmentator:vertebrae_body` / `TotalSpineSeg` + `SpineNet`) · `S7` Dental 3D CBCT (`DentalSegmentator` / `ToothFairy2` / `TotalSegmentator:teeth+craniofacial`) · `S8` Interactive Lesion Seg (`MedSAM` / `MedSAM2`; `box_guided_2d` is pure-CPU `OpenCV GrabCut`).
- **Stage 3 `screening`**: `S9` 3D CT Second-Reader (`Stanford Merlin`) & 2D CXR (`TorchXRayVision`) · `S10` Zero-Shot Plane Triage (`BiomedCLIP` / `MedSigLIP-448`).
- **Stage 4 `evidence_reasoning`**: `S11` Offline Guideline RAG (`MedCPT` Query+Article / `BAAI/bge-m3`) · `S12` Multimodal Clinical Pre-Screen (`MedGemma 1.5 4B` / `MedGemma 27B`).

**NVIDIA GB10 (DGX Spark) Offline Benchmark & Stateless Memory Profile:**
- **24/24 Offline-Benchmarked (`0` `/dev/shm` Residuals)**: All **24/24** surveyed models (**21 CUDA + 3 pure CPU**) have been strictly offline-benchmarked (`HF_HUB_OFFLINE=1`, synthetic Zero-PHI inputs) on NVIDIA GB10 / DGX Spark (`121.69 GiB` usable UMA) with **`0` `/dev/shm` residual files**. Across **23/24 non-27B models**, peak CUDA allocation is **`<= 8.18 GiB`** (`MedGemma 1.5 4B` `8.18 GiB`; `MedGemma 27B` BF16 `51.59 GiB`), while `packs_catalog.json` retains conservative full-volume clinical sizing ratings (`gpu-16g` / `gpu-24g`) for `500+`-slice studies.
- **Stateless Short-Process Design (`0 GiB` Idle VRAM)**: Remote SSH worker invocations (`run-worker` under `OpenSSH ForceCommand`, `exit 126` on shell commands) and `medcare pack run` subprocesses execute in short-lived on-demand processes whose CUDA memory is reclaimed immediately on exit—leaving **`0 GiB` idle VRAM** on shared hosts such as DGX Spark (whereas local in-process plugin calls execute inside the caller process)—and wipe `0700` `/dev/shm` scratch in `finally` (falling back to OS `tempdir` if `/dev/shm` is non-writable). Models `#1–#8` run via `worker.py` online MCP + local `medcare up`; `#9–#24` run via standalone offline CLI/scripts + `import-nifti`/`inbox/`.

| Pack ID | Compute | Hardware Tier | License Class | Primary Modality |
|---|---|---|---|---|
| `core-cpu` | CPU *(built-in)* | `cpu` (`0 GiB` VRAM) | `commercial_ok` | Labs, EHR, 16-bit 3D CT/MR |
| `voice-clinic-cpu` | CPU | `cpu` (`1.5G` RAM) | `attribution_required` | Clinic & ward-round audio |
| `research-rag-cpu` | CPU | `cpu` (`0.9–2.8G` RAM) | `commercial_ok` | Offline PubMed & ZH/EN RAG |
| `hepatobiliary-gpu` | GPU | `gpu-16g` / `gpu-24g` | `non_commercial_research_only`* | Abdominal CT/MR, CXR, slips |
| `spine-mri-gpu` | GPU | `gpu-16g` | `lgpl_subprocess`* | Whole-spine 3D MR/CT |
| `dental-cbct-gpu` | GPU | `gpu-16g`..`gpu-32g` | `attribution_required` | Dental & craniofacial CBCT |
| `general-multimodal-gpu` | GPU | `gpu-16g` / `uma-128g` | `gated_terms_required`* | MedSAM 2D/3D, CLIP, MedGemma |

**Personal & Family Focus, Zero Bundled Weights & License Honesty:** MedCare is built for personal and family health record management and clinical research with **zero bundled third-party model weights** and full upstream SPDX attribution in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) (`O_NOFOLLOW` SHA-256 `medcare_models_manifest.json` / `LEDGER.json` verification). `medcare pack enable <case_dir> <pack_id>` records pack state in `state/packs.json` without auto-downloading weights; packs containing non-commercial research weights (`hepatobiliary-gpu`, `spine-mri-gpu`, `general-multimodal-gpu`) require `--allow-noncommercial` (plus `MEDCARE_ALLOW_NONCOMMERCIAL=1` on the GPU worker for online actions `#2`/`#7`), and gated models require `--accept-gated-terms`:

```bash
./bin/medcare pack recommend ~/medcare-cases/family-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/family-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/family-01 hepatobiliary-gpu --allow-noncommercial   # add --accept-gated-terms on gated packs
```

---

## Four-Way Evidence Separation & Zero-PHI Vault Guarantees

- **Strict 4-Way Evidence Separation (`C2` Gate)**: Every clinical brief and family guide separates **(1) Verbatim hospital reports** (`commit + file + line`, flagging unbiopsied radiology impressions), **(2) Patient & family home observations**, **(3) Non-diagnostic 16-bit DICOM & model measurements** (`token + series + frame` + inter-model margin uncertainty halo), and **(4) Prioritized questions for the attending physician**—with zero automated drug dosing or clinical prescription overreach.
- **Physical Engine-vs.-Vault Separation (`C4`/`C5` Gates)**: Public `Apache-2.0` code never stores patient data; `reconcile check2` blocks `.dcm` binaries, private keys, and RFC1918 LAN IPs. Each family member uses an isolated `0700` workspace (`~/medcare-cases/member-01`, `medcare ward` multi-member boards, or `--profile <slug>`), or optional dual-VM read-only `NFSv4.1 ro,root_squash` storage ([`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md)).
- **De-Identified 3D Voxels & Caller-Side OCR Redaction**: 3D GPU tools strip DICOM tags in RAM and stream anonymous voxel arrays. Remote slip OCR (`gpu_ocr_inbox_image`, `gpu_vlm_dual_intake`) sends `inbox/` bytes to your trusted worker and returns unredacted text fields—use local CPU `medcare up` (`RapidOCR`) for zero-egress slips, and redact PHI on the caller side before sending any OCR text to online LLMs.

---

## Documentation, Upstream Citations & License

- **Guides**: [5-Minute Quickstart (`docs/QUICKSTART.md`)](docs/QUICKSTART.md) · [System Architecture (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md) · [DGX Spark GB10 Guide (`docs/DEPLOY-DGX-SPARK.md`)](docs/DEPLOY-DGX-SPARK.md) · [GPU Plugin (`plugins/gpu/README.md`)](plugins/gpu/README.md) · [Dual-VM Deployment (`docs/DEPLOY-VM.md`)](docs/DEPLOY-VM.md) · [Agent Playbook (`AGENTS.md`)](AGENTS.md) · [Changelog (`CHANGELOG.md`)](CHANGELOG.md)
- **Citations & Attribution**: [Third-Party Notices (`THIRD_PARTY_NOTICES.md`)](THIRD_PARTY_NOTICES.md) · [`CITATION.cff`](CITATION.cff) — full upstream repositories, SPDX licenses, code-vs.-weights boundaries, and peer-reviewed papers for all `24` external models and core libraries (`SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, `mcp`). Zero third-party model weights are distributed in this repository.
- **License & Governance**: [Apache License 2.0 (`LICENSE`)](LICENSE) · [Contributing (`CONTRIBUTING.md`)](CONTRIBUTING.md) · [Security Policy (`SECURITY.md`)](SECURITY.md)
