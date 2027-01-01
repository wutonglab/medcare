---
name: medcare-pack-ops
description: Operator playbook for hardware tier probing, medcare pack list/recommend/inspect/install/manifest/enable/run, archive vs upstream staging, license guardrails, and honest runtime provenance diagnostics.
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# MedCare Pack Operations — Hardware Probing, Staging, License Gates & Provenance

Use this operator playbook to discover, stage, verify, enable, and execute MedCare's 7 declarative specialty packs (`core-cpu`, `voice-clinic-cpu`, `research-rag-cpu`, `hepatobiliary-gpu`, `spine-mri-gpu`, `dental-cbct-gpu`, `general-multimodal-gpu` · `24` distinct external models; zero weights bundled in Git).

## 1. Hardware Tier Probing & Advisory Recommendation
- **Catalog, Inspection & Probing**:
  ```bash
  ./bin/medcare pack list --tier all --json
  ./bin/medcare pack inspect <pack_id> --json
  ./bin/medcare pack recommend <case_dir> --hardware auto --json   # auto | cpu | gpu-16g | gpu-24g | gpu-32g | gpu-64g | uma-128g
  ```
  `recommend` inspects case modalities (`CT`, `MR`, `AUDIO`, `.bib`/`.ris`) and unrounded host/GPU memory (`memory_source`: `measured` via sysfs/`nvidia-smi`, `estimated`, or `declared` via `MEDCARE_HARDWARE_PROFILE_JSON`). It is strictly advisory—never auto-downloading weights. By default (`personal_noncommercial_default`), all hardware-fitting clinical models are activation-ready (or emit `preconfigure_command` when deferred solely by hardware tier); **when `--commercial-only` (`MEDCARE_COMMERCIAL_ONLY=1` / `MEDCARE_ALLOW_NONCOMMERCIAL=0`) is set, mixed packs remain activation-ready for their commercial/attribution models while `non_commercial_research_only` models are excluded across `recommend`, `install`, `enable`, and `run`**.
- **12-Slot Capability × Hardware-Tier Pipeline (`pipeline_slot_plan`)**:
  `recommend` also emits `pipeline_slot_plan` (`medcare-pipeline-slot-plan.v1`), mapping `25` external catalog entries (`23` distinct external models + built-in `RapidOCR` = `24` surveyed models) across `12` non-overlapping capability slots (`S1`–`S12`) in `4` stages (`intake`: `S1` Lab/Report OCR, `S2` Clinic ASR; `imaging`: `S3` Whole-Body 3D Base, `S4` CT Pancreas, `S5` MRI Pancreas, `S6` Spine Seg+Grading, `S7` Dental CBCT, `S8` Interactive Lesion Seg; `screening`: `S9` 3D CT + 2D CXR, `S10` Zero-Shot Plane Triage; `evidence_reasoning`: `S11` Guideline/PubMed RAG, `S12` Multimodal Clinical Reasoning Pre-Screen). Each slot retains an executable pure-CPU `core-cpu` `cpu_fallback` and selects at most one active option per task/sub-role (`S2`/`S11` `subprocess_cpu` options scale by host RAM with `0` VRAM; `S6` `segmentation`+`grading`, `S9` `ct_3d_second_reader`+`cxr_2d_screening`; `S7` scales `4.2G -> 8.5G -> 10.5G` across `gpu-16g -> gpu-24g -> gpu-32g+`; `S12` scales `MedGemma 1.5 4B` on `gpu-16g..gpu-32g` to `MedGemma 27B` on `gpu-64g`/`uma-128g` when both VRAM/UMA and host RAM satisfy model requirements).

## 2. Weight Staging (`--source-root` vs `--from-upstream`) & Manifest Rules
- **Archive Staging (`--source-root`)**: `./bin/medcare pack install <case_dir> <pack_id> --source-root <archive_dir> [--target-root <model_root>] [--model <model_id>] [--include-optional] [--enable] [--dry-run] --json` traverses `<model_slug>/<rev_tag>/` via `openat(O_DIRECTORY|O_NOFOLLOW)`, rejects symlinks, `..` traversal, and source-only tarballs, **compares source `SHA256SUMS` if present** (computing SHA-256 while staging when absent), and atomically updates `medcare_models_manifest.json` under `flock(LOCK_EX)` (`.medcare_models.lock`) with `fsync` rollback.
- **Pinned Upstream Fetch (`--from-upstream`)**: `./bin/medcare pack install <case_dir> <pack_id> --from-upstream [--target-root <model_root>] [--enable] [--dry-run] --json` fetches pinned HuggingFace commit SHAs or Zenodo DOIs over stdlib HTTPS while stripping `Authorization` across cross-host redirects (rejects GitHub source-only repos such as `neuropoly/totalspineseg`). Respects `MEDCARE_ALLOWED_MODEL_ROOTS` when set.
- **Manifest Generation vs `--model-root` Preflight**:
  - `./bin/medcare pack manifest <model_root> [--pack <pack_id>] --json` computes `medcare_models_manifest.json` checksums from files already on disk (integrity baseline after staging, not upstream origin proof by itself).
  - `./bin/medcare pack enable <case_dir> <pack_id> [--model-root <dir>] --json` writes `<case_dir>/state/packs.json`; when `--model-root` is passed, it requires a symlink-free directory with non-world-writable `medcare_models_manifest.json` or `LEDGER.json` (**`SHA256SUMS` alone is rejected**).

## 3. License Guardrails & Subprocess Boundaries
- **Personal Default & Commercial-Only Filter (`--commercial-only`)**: Personal/family non-commercial use is enabled by default on `recommend`, `install`, `enable`, `run`, and GPU workers while preserving honest SPDX metadata (`--allow-noncommercial` and `--accept-gated-terms` remain backward-compatible; combining `--commercial-only` + `--allow-noncommercial` fails cleanly). Pass `--commercial-only` or set `MEDCARE_COMMERCIAL_ONLY=1` (`MEDCARE_ALLOW_NONCOMMERCIAL=0`) to block `non_commercial_research_only` models (`PANORAMA`, `Qwen2.5-VL-3B`, `SpineNet`, `MedSAM2`).
- **Upstream Gated Terms (`LicenseRef-Google-HAI-DEF`)**: Preserved transparently in catalog/receipts for `MedSigLIP-448` and `MedGemma` `4B`/`27B` in `general-multimodal-gpu`.
- **Subprocess Controls (`lgpl_subprocess` / `subprocess_cpu`)**: `totalspineseg` (`LGPL-3.0-only`) and offline CPU adapters run in child processes with `HF_TOKEN` scrubbed, `HF_HUB_OFFLINE=1`, and Python socket guards (**best-effort offline defense-in-depth, not an OS/kernel network isolation boundary**).

## 4. Pack Execution & Honest Runtime / Provenance Diagnostics (`pack run`)
```bash
./bin/medcare pack run <case_dir> <pack_id> --list-actions --json
./bin/medcare pack run <case_dir> <pack_id> [--model <model_id>] [--input <path_or_token:series>] [--output <out_path>] [--dry-run] --json
```
- **Exit Codes & Statuses**: `--list-actions` exits `0` with `status: "LIST_ACTIONS"`. Execution receipts exit `0` (`SUCCEEDED` or `DRY_RUN` with `remote_readiness: "unchecked_in_dry_run"`), `3` (`RUNTIME_UNAVAILABLE` / `GPU_WORKER_UNAVAILABLE` / `unavailable`, including missing `MEDCARE_PACK_PYTHON` modules, missing `.pth` checkpoints, or unwired extension adapters), or `4` (`ADAPTER_FAILED` with secret-scrubbed diagnostics); input/consent validation errors exit non-zero (`1`/`2`) outside runtime receipt codes.
- **Provenance Honesty**: Inspect `model_source` (`builtin_engine`, `verified_local_model_root`, `upstream_package_loader`, `worker_default_weights`, `remote_worker_managed`, or `cached_workspace_mask`), `resolved_model_dir`, and `verified_revision` (`null` when served from remote/default worker weights, upstream package loaders, or cached workspace masks) before citing weight revisions.
