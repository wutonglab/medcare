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
- **Catalog & Pack Inspection**:
  ```bash
  ./bin/medcare pack list --tier all --json
  ./bin/medcare pack inspect <pack_id> --json
  ```
- **Case & Hardware Probing (`recommend`)**:
  ```bash
  ./bin/medcare pack recommend <case_dir> --hardware auto --json   # auto | cpu | gpu-16g | gpu-24g | uma-128g
  ```
  `recommend` inspects workspace modalities (`CT`, `MR`, `AUDIO`, `.bib`/`.ris`) and unrounded host/GPU memory (`memory_source`: `measured` via sysfs/`nvidia-smi`, `estimated`, or `declared` via `MEDCARE_HARDWARE_PROFILE_JSON`). It is strictly advisory—never auto-downloading weights or bypassing license flags (`activation_ready: false` emits `preconfigure_command` only).

## 2. Weight Staging (`--source-root` vs `--from-upstream`) & Manifest Verification
- **Air-Gapped / Read-Only Archive Staging (`--source-root`)**:
  ```bash
  ./bin/medcare pack install <case_dir> <pack_id> --source-root <archive_dir> [--target-root <model_root>] [--model <model_id>] [--include-optional] [--enable] [--dry-run] --json
  ```
  Traverses `<model_slug>/<rev_tag>/` via kernel `openat(O_DIRECTORY|O_NOFOLLOW)`, rejects symlinks, `..` traversal, source-only tarballs, and mismatched `SHA256SUMS`, stages atomically under persistent `flock(LOCK_EX)` (`.medcare_models.lock`) with `fsync` rollback on failure, and writes `medcare_models_manifest.json`.
- **Pinned Official Upstream Fetch (`--from-upstream`)**:
  ```bash
  ./bin/medcare pack install <case_dir> <pack_id> --from-upstream [--target-root <model_root>] [--enable] [--dry-run] --json
  ```
  Downloads pinned HuggingFace commit SHAs or Zenodo DOIs over stdlib HTTPS while stripping `Authorization` headers across cross-host redirects (rejects GitHub source-only repos such as `neuropoly/totalspineseg`). Respect `MEDCARE_ALLOWED_MODEL_ROOTS` when configured.
- **Standalone Manifest & State Registration**:
  - `./bin/medcare pack manifest <model_root> [--pack <pack_id>] --json` regenerates and verifies `medcare_models_manifest.json`.
  - `./bin/medcare pack enable <case_dir> <pack_id> [--model-root <dir>] --json` writes `<case_dir>/state/packs.json` only; when `--model-root` is supplied, it requires a symlink-free directory with non-world-writable `medcare_models_manifest.json` or `LEDGER.json` (`SHA256SUMS` alone is rejected).

## 3. License & Gated-Terms Hard Guardrails
- **Non-Commercial Research Gate (`--allow-noncommercial`)**: Required on `install`, `enable`, and `run` for packs containing `non_commercial_research_only` models (`hepatobiliary-gpu`: `PANORAMA`, `Qwen2.5-VL-3B`; `spine-mri-gpu`: `SpineNet`; `general-multimodal-gpu`: `MedSAM2`). Always obtain explicit user confirmation first; runtime execution additionally requires `MEDCARE_ALLOW_NONCOMMERCIAL=1` on the executing GPU worker / local `subprocess_gpu` host.
- **Upstream Gated-Terms Gate (`--accept-gated-terms`)**: Required after upstream terms acceptance (e.g., `LicenseRef-Google-HAI-DEF` for `MedSigLIP-448` and `MedGemma` `4B`/`27B` in `general-multimodal-gpu`).
- **Process Isolation (`lgpl_subprocess` / `subprocess_cpu`)**: `LGPL-3.0-only` CLIs (`totalspineseg`) and offline CPU adapters execute in isolated child processes with `HF_TOKEN` scrubbed and `HF_HUB_OFFLINE=1`.

## 4. Pack Execution & Honest Runtime / Provenance Diagnostics (`pack run`)
```bash
./bin/medcare pack run <case_dir> <pack_id> --list-actions --json
./bin/medcare pack run <case_dir> <pack_id> [--model <model_id>] [--input <path_or_token:series>] [--output <out_path>] [--dry-run] --json
```
- **Deterministic Exit Codes**: `0` = `SUCCEEDED` or `DRY_RUN` (`remote_readiness: "unchecked_in_dry_run"`); `3` = `RUNTIME_UNAVAILABLE` / `GPU_WORKER_UNAVAILABLE` / `unavailable` (missing optional Python module/CLI binary via `MEDCARE_PACK_PYTHON`, missing required `.pth` checkpoint, or unimplemented extension adapter—never masked as exit `0`); `4` = `ADAPTER_FAILED` (secret-scrubbed runtime/SSH error).
- **Provenance Honesty**: Always inspect `model_source` (`builtin_engine`, `verified_local_model_root`, `upstream_package_loader`, `remote_worker_managed`, or `cached_workspace_mask`), `resolved_model_dir`, and `verified_revision` (`null` when served by a remote worker, upstream package loader, or cached workspace mask) before citing exact weight revisions.
