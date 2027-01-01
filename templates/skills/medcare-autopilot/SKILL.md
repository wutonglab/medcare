---
name: medcare-autopilot
description: Master closed-loop clinical pipeline orchestrator (medcare plan / check C0-C9) from isolated single-patient intake and conservation checks to specialty pack routing, verified Zero-Layer HTML papers, and Zero-PHI mobile visit cards (build-cards).
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# MedCare v2.1 Autopilot — Closed-Loop Clinical Pipeline

Use this master orchestrator whenever an end user, clinician, or engineer asks to onboard a patient case, evaluate cross-specialty records/DICOMs, or deliver verified clinical papers and mobile visit cards.

## Three-Scenario Evaluation Standard (Select Entry Profile First)
- **Scenario 1 — Complex Multi-Hospital Surgical / Hepatobiliary Case**: Multi-phase 16-bit CT/MR + longitudinal labs + post-op drains in an isolated case directory; runs all 36 CPU core tools plus optional `hepatobiliary-gpu` (only after explicit `--allow-noncommercial` confirmation) and delivers verified MDT + Family Zero-Layer papers.
- **Scenario 2 — Another Relative / Different Specialty (Spine MRI, Dental CBCT, Clinic Audio)**: Provision a separate `0700` workspace (`~/medcare-cases/case-02` or `medcare ward init <ward_dir>` + `ward add-case` + `ward check-isolation`; note `ward` `0700` isolates files/DICOM identities on disk rather than same-UID OS processes—see `docs/DEPLOY-VM.md` for VM/UID isolation) and route on demand to `spine-mri-gpu`, `dental-cbct-gpu`, or `voice-clinic-cpu`.
- **Scenario 3 — Zero-GPU Friend / Colleague on a Laptop (`8–16 GiB RAM`, `0 GPU`)**: Run `bash scripts/setup.sh` and `./bin/medcare demo`. UTF-8 `.txt/.md/.csv` notes and 16-bit `.dcm` exports work immediately; before dropping PDFs or lab photos into `inbox/`, install local backends (`poppler-utils` `pdftotext` extracts embedded PDF text layers only and does **not** OCR scanned PDF pages; use `pip install rapidocr-onnxruntime==1.4.4` or `tesseract-ocr` + `tesseract-ocr-chi-sim` for lab photos or rasterized pages).

## Stage 0 — Deterministic Problem Planning (`medcare plan`)
Run `./bin/medcare plan <case_dir> --json --output <case_dir>/state/plan.json` (add `--repo-audit` when maintaining the engine) to inspect `P1`–`P8` (`inbox/` skipped PDFs/OCR, cross-hospital units & `check1` applicable counts, DICOM reconciliation, dual-track reports, `0700`/MCP isolation, streaming FD bounds, pack license honesty, and cleanroom skill sync) under a 2-strike pivot circuit breaker (`max_failed_trials_before_pivot: 2`).

## Stage 1 — Strict Single-Patient Isolated Workspace (`medcare up` / `medcare ward`)
1. **Never** place patient data inside the `medcare` engine repository. Create each patient workspace outside the repo (or under a `0700` `medcare ward` sandbox verified by `./bin/medcare ward check-isolation <ward_dir>`).
2. Run `./bin/medcare up <case_dir> --agent <devin|cursor|claude|codex|orca>` to scaffold `0700` `inbox/`, `raw/`, and `state/`, merge MCP config (`.codex/config.toml` for Codex; `orca-bot/` scaffold for Orca, refusing cross-case rebinding), install all 6 built-in Skills via per-file `O_NOFOLLOW` replacement under a pinned `root_fd`, and probe MCP registration + representative calls.

## Stage 2 — Offline Intake & `check1` Conservation Audit (`inbox/` + `reconcile check1`)
1. Place hospital PDFs, lab photos, or notes into `<case_dir>/inbox/` (including nested subfolders) and DICOM CDs (`DICOMDIR`) or `.dcm` folders into `<case_dir>/raw/<Study>/`, then re-run `./bin/medcare up <case_dir> --agent <cli>`. **Always inspect `intake_status`, `inbox_skipped`, and `inbox_skipped_files` separately from MCP `status: "READY"`** so scanned/image-only PDFs (no embedded text layer) or files missing `pdftotext`/OCR backends are never silently missed.
2. Merge reviewed rows (`medcare add-labs` / `intake-commit`) and run `./bin/medcare reconcile check1 <case_dir>`. `check1` verifies **4 biochemical identity types** (`TBIL=DBIL+IBIL`, `TP=ALB+GLB`, `A/G=ALB/GLB`, `WBC` 5-part differential sum), plus **separate post-op drain non-negativity** and **optional cached Couinaud liver segment sum** (`100% ± 0.5%`). Because `check1` can pass vacuously when `0` panels apply, **always verify non-zero applicable counts (`biochemical_identities_verified`, `drain_channels_verified`, `liver_segment_partitions_verified`) before citing `PASS` as clinical evidence**.

## Stage 3 — Modality & Hardware-Aware On-Demand Pack Routing (`medcare-pack-ops`)
1. Run `./bin/medcare pack recommend <case_dir> --hardware auto` (invoke `medcare-pack-ops` for detailed flags).
2. **Never bypass license guardrails**: obtain explicit user confirmation before passing `--allow-noncommercial` or `--accept-gated-terms`, then run `medcare pack install ... --enable` (or `medcare pack enable`).

## Stage 4 — Deterministic 36-Tool CPU Physics + Optional Specialty Pack Execution
1. Query the 36 pure-CPU MCP tools (`patient_files`, `clinical_overview`, `labs_overview`, `perioperative_risk_card`, `studies`, `locate`, `register_3d`, `quant_3d`, `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `mpr`, `cpr`, `export_3d_scene`, `export_dicom_seg`)—**zero LLM mental math** on physiological scores or 16-bit `HU/ADC/PDFF` voxels.
2. When specialty packs or the stateless GPU plugin (`42` tools total) are enabled, run `./bin/medcare pack run <case_dir> <pack_id> ...` or `gpu_*` MCP tools and verify `model_source`, `resolved_model_dir`, and `verified_revision`.

## Stage 5 — Frontier LLM Clinical Synthesis (Strict 4-Way Evidence Separation)
Follow `clinical-review` to strictly separate: (1) **Hospital verbatim reports** (`commit + file + line`, noting unconfirmed histology if unbiopsied), (2) **Patient/family observations**, (3) **Non-diagnostic 16-bit DICOM & model measurements** (`token + series + frame`, disclosing registration/seed/inter-model spread), and (4) **Questions for attending surgeons, radiologists, anesthesiologists & pathologists**. Redact caller-side PHI from any OCR text before it enters an online LLM/agent.

## Stage 6 — Three-Track Deliverables: Zero-Layer Papers & Mobile Cards (`build-papers` + `verify-all` + `build-cards`)
1. Follow `medical-report-typesetting` to generate and gate both the **Clinician MDT Reference Brief** and **Family Plain-Language Guide** (`./bin/medcare build-papers <case_dir> --out-dir <case_dir>/reports --age <age> --sex <M|F>`, `./bin/medcare verify-all <case_dir> --reports-dir <case_dir>/reports --age <age> --sex <M|F>` `6/6 PASS`, and `./bin/medcare check-layout <case_dir>/reports --zero-layer --browser-cjk` `PASS`).
2. When mobile clinic/care cards are requested, compile a declarative JSON deck into a `0700`/`0600` private directory via `./bin/medcare build-cards <spec.json> --out <case_dir>/cards [--export-prompts <prompts.json>] [--render-png] --json` (independently gated by `build-cards`'s deterministic heuristic clinical-humility regex pre-screen `clinical_humility_heuristic_check: "passed"` with `requires_human_clinical_signoff: true`, allowlist-only `scene_preset` + `slot_01` prompt export, `<= 2` `exams` item guard, graceful `fallback_svg_html` fallback, and `medcare check-layout <case_dir>/cards --zero-layer`; note `medcare check` audits workspace records/MCP/packs and `reports/` rather than `cards/`).

## Final Gate — Bypass-Proof Soul-Searching Audit (`medcare check`)
Run `./bin/medcare check <case_dir> --plan <case_dir>/state/plan.json --strict-clinical --json` (plus `--repo-audit` on engine changes). Require `overall_verdict: "PASS"` across all 10 hard gates (`C0` real clinical utility, `C1` non-vacuous numeric traceability, `C2` 4-way separation & zero dosage overreach, `C3` dirty-data honesty, `C4` Zero-PHI/secret redline, `C5` single-patient MCP isolation, `C6` license & capability honesty, `C7` zero FD leak, `C8` cleanroom skill/version parity, and `C9` anti-spoof plan/doc reconciliation). If any gate fails twice in a row, feed `calibration_feedback` back into Stage 0 (`medcare plan`) and pivot rather than retrying blindly.
