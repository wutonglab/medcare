# MedCare

**Personal & Family Lifelong Medical Record Vault — Make Every 5-Minute Clinic Visit Count.**

**English** | **[简体中文](README.zh-CN.md)** · **[Quickstart](docs/QUICKSTART.md)** · **[Architecture](docs/ARCHITECTURE.md)** · **[DGX Spark Guide](docs/DEPLOY-DGX-SPARK.md)** · **[Third-Party Notices](THIRD_PARTY_NOTICES.md)** · **[Apache-2.0](LICENSE)**

`v2.2.0` · `Zero-PHI Engine Repo` · `0700 Local Vault` · `0 GPU Core (36 MCP Tools)` · `12 Slots / 24 Medical Models` · `16-Bit 3D DICOM` · `Devin | Cursor | Claude Code | Codex | Orca`

MedCare is an open-source engine (`Apache-2.0`, zero patient data in this repository) for building a **personal and family lifelong medical record vault** outside the code repo (`~/medcare-cases/`), organizing **1, 3, 5, and 10–20+ years** of cross-hospital PDFs, lab slips, medications, cloud films, and 16-bit DICOM imaging. Powered by **36 pure-CPU MCP tools** (`0 GPU` required) and an optional stateless GPU plugin (**12 non-overlapping capability slots · 24 surveyed medical models · +6 GPU tools = 42 MCP tools**), it turns raw records—either **one-shot** before an appointment or **asynchronously** whenever new results arrive—into **three stable, template-driven continuous reports**.

```mermaid
flowchart LR
  subgraph Vault["Private 0700 Local Vault (Real Patient Records · 1–20+ Yrs)"]
    V1["Hospital PDFs & Lab Slips"]
    V2["Cloud Films & 16-Bit DICOM CDs"]
    V3["Meds, Surgeries & Home Logs"]
  end

  subgraph Engine["MedCare Zero-PHI Engine (Local CPU + Optional Trusted GPU)"]
    E1["36 Pure-CPU MCP Tools (0 GPU)"]
    E2["check1..check6 + C0–C9 Audit"]
    E3["12-Slot / 24-Model Pack Planner"]
  end

  subgraph Outputs["Three Stable, Template-Driven Continuous Reports"]
    T1["Tier 1 · Family Plain-Language Guide (01 HTML)"]
    T2["Tier 2 · 5-Minute Clinic Visit Cards (Mobile HTML / opt. PNG)"]
    T3["Tier 3 · Specialist Clinical Brief (02 HTML + Curated PACS)"]
  end

  Vault --> Engine --> Outputs
```

> **Non-Diagnostic Clinical Boundary:** MedCare is an open-source (`Apache-2.0`, `"AS IS"`) personal health record organization and quantitative imaging research aid. It is **not** a cleared medical device (FDA / NMPA / CE). Clinical diagnosis, staging, and treatment authority always belong to the attending physician.

---

## Why MedCare Exists — Two Real-World Pain Points

1. **General Consumer AI Cannot Hold Multi-Year, Multi-Modal Medical Data**
   Hospital IT is already mature: patients routinely download or carry home lab slips, PDF reports, cloud films, and 16-bit DICOM CDs across years and hospitals. Throwing scattered screenshots or fragments into general chat AI (such as ChatGPT or Doubao) fails structurally: context windows drop multi-year trajectories, LLMs hallucinate clinical arithmetic (`MELD-Na`, `ALBI`, `CKD-EPI 2021`) and cross-hospital unit conversions (`g/L` vs. `mg/L`), 8-bit screenshots destroy 16-bit `HU / ADC / PDFF` voxel physics, and ad-hoc replies fuel misinterpretation and family anxiety.

2. **The "5-Minute Clinic Visit" Paradox**
   In high-volume specialist outpatient clinics (such as major urban tertiary teaching hospitals), a typical consultation slot—even in specialist or international clinics—often leaves only **5–10 minutes** (frequently **under 5 minutes**) of face-to-face time. Across the desk sits a medical PhD with decades of clinical experience; on this side sits a patient or relative with zero medical training holding years of cross-hospital folders. Without structured preparation on both sides, precious clinic minutes vanish into hunting for old slips instead of making clinical decisions.

---

## Three-Tier Mission — Three Stable, Continuous Reports

Whenever new labs, prescriptions, clinic notes, or DICOM studies enter `~/medcare-cases/<case>/` (run one-shot via `medcare up`, or incrementally over the years via `medcare intake-commit` / `add-labs` + `render-reports` / `build-papers` / `build-cards` and the 6 built-in Agent Skills), MedCare maintains three fixed-layout deliverables:

- **Tier 1 — Understand Your Own Records Without Misinterpretation** -> *Family Plain-Language Guide (`01-family-outpatient-guide.html`)*
  Honors the patient's right to know by pairing deterministic local calculators and `tol=0.0` source-verified lab tables (`build-papers` + `verify-all`) with calm, stable, commonsense plain-language context—dramatically lowering the risk of misreading fragmented public-model answers.

- **Tier 2 — Make Every "5-Minute Clinic Visit" Count** -> *5-Minute Clinic Visit Cards (`cards/index.html` + `card-*.html`)*
  Compresses sprawling cross-hospital histories into a scannable `1080px` mobile card deck (`medcare build-cards` across `route | script | exams | notes | care`, with optional `@2x` PNGs via `--render-png`) so non-medical families bring 2–3 prioritized questions and answer physician history prompts in seconds.

- **Tier 3 — Evidence-Backed Rapid Clinical Preview for Top Specialists** -> *Specialist Clinical Brief (`02-clinician-mdt-review-paper.html`)*
  Combines `build-papers`'s deterministic baseline (physiological/perioperative scores, recent verified lab matrix, 4-way evidence sections, and audited DICOM series list) with Agent/clinician-assembled **1–20+ year** trajectories and MCP-measured 16-bit DICOM/PACS slice references (`clinical-review` skill + `render-reports`), letting specialists preview a complex case accurately in minutes.

---

## Quick Start (Zero-GPU Core)

### Option A: One-Sentence Prompt for Your AI Agent
Paste into **Devin, Cursor, Claude Code, Codex, or Orca Bot** (set `--agent` to match your CLI: `devin | cursor | claude | codex | orca`; omitting `--agent` configures `devin` by default):
> *"Clone `https://github.com/wutonglab/medcare.git`, follow `AGENTS.md` to run `bash scripts/setup.sh` and `./bin/medcare demo`, then run `./bin/medcare up ~/medcare-cases/family-01 --agent claude` and tell me which folders to drop my PDFs and DICOMs into."*

### Option B: Three Terminal Steps

```bash
# 1. Bootstrap .venv + full unit-test suite (setup.sh), then run the ~5–10s synthetic 36-tool showcase (demo, 0 GPU)
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. Initialize a 0700 vault outside this repo; drop raw files into inbox/ & raw/<Study>/,
#    replace template placeholders in records/ & imaging/ with reviewed entries, and re-run up
./bin/medcare up ~/medcare-cases/family-01 --agent claude   # orca | devin | claude | cursor | codex | none
#    • Hospital PDFs, lab slip photos, notes  -->  ~/medcare-cases/family-01/inbox/
#    • Cloud-film .dcm folders or DICOM CDs   -->  ~/medcare-cases/family-01/raw/<StudyName>/
#    • Human-reviewed CSVs (incl. age/sex in records/vitals_io.csv) & imaging/reports.md
./bin/medcare up ~/medcare-cases/family-01 --agent claude

# 3. Build & audit Tier 1 + Tier 3 papers (reads age/sex from reviewed records/vitals_io.csv; if overriding via
#    example --age 70 --sex F, pass identical --age/--sex flags to all four commands below so eGFR matches)
./bin/medcare build-papers ~/medcare-cases/family-01 --out-dir ~/medcare-cases/family-01/reports
./bin/medcare verify-all ~/medcare-cases/family-01 --reports-dir ~/medcare-cases/family-01/reports
./bin/medcare plan ~/medcare-cases/family-01 --output ~/medcare-cases/family-01/state/plan.json
./bin/medcare check ~/medcare-cases/family-01 --plan ~/medcare-cases/family-01/state/plan.json

# Once cards-spec.json is drafted (see medical-report-typesetting skill), compile & audit Tier 2 mobile HTML cards:
./bin/medcare build-cards ~/medcare-cases/family-01/cards-spec.json --out ~/medcare-cases/family-01/cards --json
./bin/medcare check-layout ~/medcare-cases/family-01/cards --zero-layer
```

`medcare up` extracts `inbox/` drafts offline (`pdftotext` reads embedded PDF text layers only and does not OCR scanned PDF pages; scanned PDFs require Poppler `pdftoppm` + local `RapidOCR`/`Tesseract` for bounded offline page OCR flagged `needs_human_review`, and without `pdftoppm` or an OCR backend they are skipped and surfaced in `inbox_skipped` separately from MCP `READY`), indexes raw 16-bit DICOMs, merges workspace MCP config, installs all **6 built-in Agent Skills** (`medcare-autopilot`, `medcare-onboarding`, `medcare-pack-ops`, `clinical-review`, `medical-report-typesetting`, `hospital-portal-intake`) via per-file `O_NOFOLLOW` under a pinned `root_fd`, and runs `probe` (verifying 36- or 42-tool registration, representative core read/frame calls, and `gpu_status` only when the GPU plugin is enabled—without running `#1–#8` GPU model inference).

### Option C: Unified All-in-One Container & Report Portal (`docker compose` / GHCR)
Run all **36 pure-CPU MCP tools**, the **Unified Report Portal v2** (`http://<host>:8088/`, bound to `127.0.0.1:8088` by default in stock Compose and isolated in `/run/medcare/portal` so `/data/reports` stays pure for fail-closed verification), headless Chrome CJK layout checks (`check-layout --browser-cjk`), and isolated headed-Chrome + loopback `medcare/medcare` RDP (`127.0.0.1:13389`) + localhost CDP (`127.0.0.1:9223`) inside one resource-adaptive container (`auto | lite | standard | full`; release images published on `v*` tags to `ghcr.io/wutonglab/medcare:<tag>` and `:core-<tag>`, with `:latest` and `:core` tracking stable releases only—see [`docs/DEPLOY-CONTAINER.md`](docs/DEPLOY-CONTAINER.md)):

```bash
mkdir -p ~/medcare-data/cases ~/medcare-data/reports && chmod 700 ~/medcare-data/cases ~/medcare-data/reports
MEDCARE_CASES_HOST_DIR=~/medcare-data/cases MEDCARE_REPORTS_HOST_DIR=~/medcare-data/reports \
  HOST_UID="$(id -u)" HOST_GID="$(id -g)" docker compose up -d
# Versioned tags publish to ghcr.io/wutonglab/medcare:<tag> (:latest and :core track stable releases only).
# Non-loopback RDP or raw `docker run` requires a 0600 6–8 char custom secret mount; see docs/DEPLOY-CONTAINER.md.
```

---

## Technical Architecture & Capability Stack

### 1. Pure-CPU Deterministic Core (`0 GPU` · `2–4 vCPU` · `8–16 GiB RAM`)
`src/medcare_engine/` runs on Linux or macOS (`Python 3.11+`, `~30 GB` disk) with **zero GPU dependencies** (`reconcile check2` statically bans `import torch`/CUDA). All **36 core MCP tools** execute locally in unit-tested Python (`medcare demo` exercises all 36 tools end-to-end on synthetic data):
- **Longitudinal Records & Clinical Calculators (9)**: `patient_files`, `patient_text`, `labs`, `labs_overview`, `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit` (`CKD-EPI 2021`, `MELD-Na`, `ALBI`, `ARISCAT`, `RCRI`, `Caprini`, `NRS-2002`, `ISGPS`, plus perioperative medication washout alerts).
- **16-Bit DICOM Review & Dose Audit (9)**: `studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status`.
- **3D Physics, Registration & Surgical Planning (18)**: `quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen`, `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg`.

### 2. Optional Stateless GPU Plugin (`12` Capability Slots · `24` Surveyed Models · `+6` MCP Tools)
Enabling `plugins/gpu/` adds **6 MCP tools** (`gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` -> **42 MCP tools total**). `medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` is a pure-CPU read-only planner (requiring neither model weights nor an enabled GPU plugin): across `packs_catalog.json`'s `26` entries in **7 packs**—subtracting built-in `core-cpu` (`25` external entries) and merging `TotalSegmentator`'s 3 task entries into **`23` distinct catalog models**, plus built-in `RapidOCR` outside the catalog = **24 surveyed models**—it selects **12 non-overlapping capability slots (`S1`–`S12`)** with pure-CPU `core-cpu` fallbacks and zero rival duplication:
- **Stage 1 `intake`**: `S1` Offline Lab/Report OCR (`RapidOCR` / `Qwen2.5-VL-3B`) · `S2` Offline Clinic ASR (`faster-whisper-small`, `SenseVoiceSmall`, `faster-whisper-large-v3-turbo`).
- **Stage 2 `imaging`**: `S3` Whole-Body 3D CT/MR (`TotalSegmentator`) · `S4` Contrast CT Pancreas (`MONAI DiNTS` / `PANORAMA`) · `S5` Contrast MRI Pancreas (`PANTHER`) · `S6` Spine 3D Seg & Grading (`TotalSegmentator:vertebrae_body` / `TotalSpineSeg` + `SpineNet`) · `S7` Dental 3D CBCT (`DentalSegmentator` / `ToothFairy2` / `TotalSegmentator:teeth+craniofacial_structures`) · `S8` Interactive Lesion Seg (`MedSAM` / `MedSAM2`; `box_guided_2d` is pure-CPU `OpenCV GrabCut` in `plugins/gpu`).
- **Stage 3 `screening`**: `S9` 3D CT Second-Reader (`Stanford Merlin`) & 2D CXR (`TorchXRayVision`) · `S10` Zero-Shot Plane Triage (`BiomedCLIP` / `MedSigLIP-448`).
- **Stage 4 `evidence_reasoning`**: `S11` Offline Guideline RAG (`MedCPT` Query+Article / `BAAI/bge-m3`) · `S12` Multimodal Clinical Pre-Screen (`MedGemma 1.5 4B` / `MedGemma 27B`).

**DGX Spark (NVIDIA GB10) Measured Receipts vs. Catalog-Rated Budgets ([`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)):**
- **`18/24` Empirically Measured on Air-Gapped GB10 (`75.0%`, `N=24`)**: Tested offline (`HF_HUB_OFFLINE=1`) on synthetic Zero-PHI inputs on DGX Spark GB10 (`121.69 GiB` total unified memory / `~118 GiB` pre-run available UMA; `0` `/dev/shm` residuals across measured runs when `/dev/shm` is writable): **`15` on GB10 CUDA 13.0** (`#19+#20` `MedCPT` Query+Article measured jointly at `0.83 GiB`) + **`3` on Armv9 Grace CPU at `0 GiB` CUDA** (`RapidOCR`, `faster-whisper-small`, `faster-whisper-large-v3-turbo`), peaking at **`MedGemma 27B` BF16 `51.59 GiB` (`52,833.14 MiB`) CUDA allocated**, **`MedGemma 1.5 4B` `8.18 GiB`**, and **`<= 4.15 GiB` across the remaining `16` measured models** (`TotalSpineSeg` `4.15 GiB`).
- **`6/24` Wired & Catalog-Rated (`25.0%`, `N=24`, `#2–#7`)**: `PANORAMA`, `PANTHER`, `MONAI DiNTS`, `Merlin`, `TorchXRayVision`, and `Qwen2.5-VL-3B` are wired and unit-tested in `worker.py` under `packs_catalog.json` VRAM/UMA ratings (`1.3–12.5 GiB` VRAM / `2.0–16.5 GiB` UMA), with shared-library staging and same-methodology GB10 synthetic Zero-PHI benchmark receipts pending.
- **Stateless Short-Process Design (`0 GiB` Idle VRAM)**: Remote SSH worker calls (`run-worker` under `OpenSSH ForceCommand`, `exit 126` on shell commands) and `medcare pack run` subprocesses exit immediately after inference—leaving **`0 GiB` idle VRAM** on shared hosts such as DGX Spark (whereas local in-process plugin calls run inside the caller process)—and clean `0700` `/dev/shm` scratch in `finally` (falling back to OS `tempdir` if `/dev/shm` is non-writable). Models `#1–#8` run via `worker.py` + local `medcare up`; `#9–#24` run via `pack run` or standalone offline CLI/scripts + `import-nifti`/`inbox/`.

| Pack ID | Compute | Hardware Tier | License Class | Primary Modality |
|---|---|---|---|---|
| `core-cpu` | CPU *(built-in)* | `cpu` (`0 GiB` VRAM) | `commercial_ok` | Labs, EHR, 16-bit 3D CT/MR |
| `voice-clinic-cpu` | CPU | `cpu` (`1.5G` RAM) | `attribution_required` | Clinic & ward-round audio |
| `research-rag-cpu` | CPU | `cpu` (`0.9–2.8G` RAM) | `commercial_ok` | Offline PubMed & ZH/EN RAG |
| `hepatobiliary-gpu` | GPU | `gpu-16g` / `gpu-24g` | `non_commercial_research_only`* | Abdominal CT/MR, CXR, slips |
| `spine-mri-gpu` | GPU | `gpu-16g` | `lgpl_subprocess`* | Whole-spine 3D MR/CT |
| `dental-cbct-gpu` | GPU | `gpu-16g`..`gpu-32g` | `attribution_required` | Dental & craniofacial CBCT |
| `general-multimodal-gpu` | GPU | `gpu-16g` / `uma-128g` | `gated_terms_required`* | MedSAM 2D/3D, CLIP, MedGemma |

**Zero Bundled Weights, Manifest Scope & License Policy:** This repository distributes **zero** third-party model weights; all `24` upstream models and SPDX terms are documented in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). `medcare pack enable <case_dir> <pack_id>` writes `state/packs.json` only (checking `medcare_models_manifest.json` or `LEDGER.json` via `O_NOFOLLOW` when `--model-root <dir>` is passed). On the GPU worker, shared `MEDCARE_MODEL_ROOT` requires `medcare_models_manifest.json` and `#1 TotalSegmentator`, `#2 PANORAMA`, `#3 PANTHER` (plus MONAI `.pt` fallback) always verify SHA-256 against it; local safe-format `#4 MONAI DiNTS` (`JSON+safetensors`) and `#7 Qwen2.5-VL-3B` verify entries when a manifest is present; **`#5 Merlin` and `#6 TorchXRayVision` call upstream loaders directly without repository manifest checks** (`#9–#24` verify manifests when staged/run via `pack install`/`pack run --model-root`). Personal/family non-commercial mode (`personal_noncommercial_default`) is enabled by default across `recommend`, `install`, `enable`, `run`, and GPU workers while preserving truthful SPDX metadata and binding upstream terms such as `LicenseRef-Google-HAI-DEF` (`--allow-noncommercial` and `--accept-gated-terms` remain backward-compatible; pass `--commercial-only` or set `MEDCARE_COMMERCIAL_ONLY=1` / `MEDCARE_ALLOW_NONCOMMERCIAL=0` to block `non_commercial_research_only` models and fall back to commercial/attribution or CPU options):

```bash
./bin/medcare pack recommend ~/medcare-cases/family-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/family-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/family-01 hepatobiliary-gpu   # optional: --model-root <dir> | --commercial-only
```

---

## Verification, Evidence Separation & Privacy Boundaries

- **Report Scope vs. Curated Synthesis (`check1..check6` & `C0`–`C9`)**: `reconcile check1` checks **4 biochemical identity types** (`TBil = DBil + IBil`, `TP = Alb + Glb`, `A/G`, and `WBC` 5-part differential sum), post-op drain non-negativity, optional cached Couinaud segment sum, cross-hospital unit conflicts, temporal causality (`specimen_date <= report_date`), and delta-check alerts; `check1` can pass vacuously when `0` panels apply, whereas non-empty clinical evidence (`> 0` applicable panels) is enforced by **`medcare check --strict-clinical` (`C1`)**. `build-papers` automatically populates deterministic risk scores, the **most recent 4 lab dates** (`data-mc-lab-table="strict"`, verified at `tol=0.0` exact recorded string-and-value parity by `check5`/`check6`), and **up to 8 audited DICOM series rows** (separate from `data-mc-src` lab anchors); longer multi-year inflection narratives and lesion-specific **PACS series + slice anchors** (`locate`, `quant_3d`, `vessel_invasion_3d`) are assembled and human-verified via `clinical-review` and re-stamped with `render-reports`.
- **4-Way Evidence Separation (`C2`) & Card Guardrails (`build-cards`)**: `medcare check` `C2` audits both HTML papers for non-diagnostic framing and zero prescription/dosage overreach, and specifically requires the **Clinician MDT Brief (`02`)** to carry all 4 `data-mc-evidence-role` zones (`hospital_verbatim` `<q>`, `family_observation`, `quantitative_model`, `physician_review_questions`) plus paired `data-mc-src`/`data-mc-claim` attributes. `medcare build-cards` outputs `N` HTML cards + `index.html` + `manifest.json` (`0` PNGs unless `--render-png` and an `image-studio` renderer are used; `medcare check` does not audit `cards/`), caps `kind="exams"` cards at `<= 2` items by default, runs a heuristic clinical-humility regex pre-screen, and sets `requires_human_clinical_signoff: true` as an operator review reminder (not completed clinical sign-off).
- **Zero-PHI Engine Repo vs. Trusted-Boundary Patient Vault (`C4`/`C5`)**: Public code in this repo contains zero PHI (`reconcile check2` blocks `.dcm` binaries, private keys, and RFC1918 LAN IPs), whereas `~/medcare-cases/` stores **real patient records** inside `0700` local directories (`medcare ward`, `--profile <slug>`, or read-only `NFSv4.1 ro,root_squash` in [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md)). 3D/2D GPU serialization strips DICOM/NIfTI/EXIF header tags while **preserving voxel intensities, 3D geometry, and raster pixels**—it does **not** strip burned-in pixel text or reconstructable facial anatomy, and remote slip OCR (`gpu_ocr_inbox_image`, `gpu_vlm_dual_intake`) transmits raw `inbox/` bytes and returns unredacted text. Always point GPU workers only to **trusted local or private-network hosts**, use local CPU `medcare up` (`RapidOCR`) for zero-egress slips, and redact PHI on the caller side before any external online LLM call.

---

## Documentation, Upstream Citations & License

- **Guides**: [5-Minute Quickstart (`docs/QUICKSTART.md`)](docs/QUICKSTART.md) · [Unified Container Guide (`docs/DEPLOY-CONTAINER.md`)](docs/DEPLOY-CONTAINER.md) · [System Architecture (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md) · [DGX Spark GB10 Guide (`docs/DEPLOY-DGX-SPARK.md`)](docs/DEPLOY-DGX-SPARK.md) · [GPU Plugin (`plugins/gpu/README.md`)](plugins/gpu/README.md) · [Dual-VM Deployment (`docs/DEPLOY-VM.md`)](docs/DEPLOY-VM.md) · [Agent Playbook (`AGENTS.md`)](AGENTS.md) · [Changelog (`CHANGELOG.md`)](CHANGELOG.md)
- **Citations & Attribution**: [Third-Party Notices (`THIRD_PARTY_NOTICES.md`)](THIRD_PARTY_NOTICES.md) · [`CITATION.cff`](CITATION.cff) — full upstream repositories, SPDX licenses, code-vs.-weights boundaries, and peer-reviewed papers for all `24` external models and core libraries (`SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, `mcp`). Zero third-party model weights are distributed in this repository.
- **License & Governance**: [Apache License 2.0 (`LICENSE`)](LICENSE) · [Contributing (`CONTRIBUTING.md`)](CONTRIBUTING.md) · [Security Policy (`SECURITY.md`)](SECURITY.md)
