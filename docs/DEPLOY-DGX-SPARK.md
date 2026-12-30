# NVIDIA DGX Spark (GB10 · CUDA 13.0 · Python 3.12) Stateless Worker Guide

Reference guide for deploying the Zero-PHI MedCare GPU Plugin Worker on an **NVIDIA DGX Spark** (`GB10` `sm_121`, `aarch64`, Ubuntu 24.04, CUDA `13.0`, Python `3.12`, `128 GB` / `121.69 GiB` usable unified memory).

## 1. Root vs Non-Root (`--user-mode`) Provisioning

- **System-isolated mode (default, requires `sudo`)**: provisions `/opt/medcare-gpu`, creates the unprivileged `medcare-gpu` system user, and writes `/var/lib/medcare-gpu-login/.ssh/authorized_keys`:
  ```bash
  sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <MEDCARE_VM_IP> /path/to/gpu_client_id.pub --prewarm-weights
  ```
- **Non-root developer mode (`--user-mode`, zero `sudo` required)**: provisions `$HOME/medcare-gpu` (`0750`) and updates `~/.ssh/authorized_keys` via `0600` `O_NOFOLLOW` temp + `authorized_keys.bak` (rejecting reuse of existing interactive keys; `.authorized_keys.medcare.lock` `flock(LOCK_EX)` guarantees zero lost updates across concurrent installer runs sharing the lock, while concurrent external non-locking editors are best-effort detected via pre-replace `lstat` retry):
  ```bash
  bash plugins/gpu/scripts/dgx-spark-setup.sh --user-mode <MEDCARE_VM_IP> /path/to/gpu_client_id.pub --prewarm-weights
  ./bin/medcare plugin enable ~/medcare-cases/case-01 gpu --gpu-ssh <DEV_USER>@<DGX_SPARK_IP> --gpu-key ~/.ssh/gpu_client_id --gpu-known-hosts ~/.ssh/gpu_known_hosts
  ```
- Generated `run-worker` rejects any `SSH_ORIGINAL_COMMAND` (`exit 126`), sets `umask 077`, and exports literal-quoted `PATH="$DEST_DIR/venv/bin:/usr/local/bin:/usr/bin:/bin"`, `TOTALSEG_HOME_DIR`, optional `MEDCARE_MODEL_ROOT` (only when configured at install time), `HF_HUB_OFFLINE=1`, and `TRANSFORMERS_OFFLINE=1`.

## 2. Verified `cu130` `aarch64` Triplet, Transitive Pins & Air-Gapped `BiomedCLIP`

- **Matched CUDA 13.0 PyTorch Triplet + Constraints**: PyTorch's `cu130` `aarch64` wheel index publishes `torchaudio` up to `2.11.0+cu130`. `dgx-spark-setup.sh` installs `torch==2.11.0+cu130 torchvision==0.26.0+cu130 torchaudio==2.11.0+cu130` and writes `$DEST_DIR/pip-constraints.txt` (`-c`) so subsequent `pip install` runs (e.g. `funasr` `SenseVoiceSmall` `WavFrontend` C++ ABI) never overwrite CUDA wheels with CPU PyPI packages.
- **GB10 Transitive Compatibility Pins (`plugins/gpu/requirements-gpu-node.txt`)**: `kornia>=0.7,<0.9` (`totalspineseg==20260730` imports `from kornia.core import Tensor`, removed in `kornia>=0.10`) and `av>=12,<17` (`faster-whisper==1.2.1` passes `metadata_errors="ignore"` to `av.open()`, removed in `av>=19`).
- **100% Air-Gapped `BiomedCLIP` Local `BertConfig` Tip**: Upstream `BiomedCLIP-PubMedBERT_256-vit_base_patch16_224` sets `hf_model_name` / `hf_tokenizer_name` in `open_clip_config.json` to `"microsoft/BiomedNLP-BiomedBERT-base-uncased-abstract"`, causing `open_clip` to contact `huggingface.co` even with local weights. For air-gapped (`HF_HUB_OFFLINE=1`) loading under `O_NOFOLLOW` manifest verification, write a local `BertConfig` `config.json` (`vocab_size=30522`, `hidden_size=768`, `num_hidden_layers=12`) beside hardlinked `open_clip_pytorch_model.bin` + tokenizer files and point `hf_model_name` / `hf_tokenizer_name` to that local directory before building `medcare_models_manifest.json`.

## 3. Measured GB10 Synthetic Zero-PHI Reference Benchmarks

Executed 100% air-gapped (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`) on synthetic inputs in `/dev/shm` (`0` bytes patient data, `0` `/dev/shm` residual files across all runs):

| Suite / Model | Device | Synthetic Input & Latency | Peak CUDA Alloc | `/dev/shm` Residuals |
|---|---|---|---:|---:|
| `TotalSegmentator v2.18.0` (`vertebrae_body`) | GB10 CUDA | `80³` `1.5mm` CT: **`5.81 s`** | `1,127 MiB` | `0` |
| `TotalSegmentator v2.18.0` (`teeth` / `craniofacial_structures`) | GB10 CUDA | `80³` `1.0mm`: **`23.93 s`** / **`12.44 s`** | `1,333` / `277 MiB` | `0` |
| `TotalSegmentator v2.18.0` (`total` full·fast / `total_mr` fast) | GB10 CUDA | `64³`: **`18.27 s`** · **`14.31 s`** / **`5.64 s`** | `1,349 MiB` | `0` |
| `DentalSegmentator` (`Dataset111` `nnUNetv2`) | GB10 CUDA | `96³` `0.5mm` CBCT: **`3.17 s`** | `1,233 MiB` | `0` |
| `TotalSpineSeg` (`r20260730` Step 1+2 LGPL CLI) | GB10 CUDA | `96³` MR E2E: **`10.18 s`** | `4,247 MiB` (`4.15 GiB`) | `0` |
| `MedSAM` (`medsam_vit_b` 2D box prompt) | GB10 CUDA | `1024×1024` slice: **`241.2 ms`** | `3,126 MiB` | `0` |
| `BiomedCLIP` (`PubMedBERT_256-vit_base_patch16_224`) | GB10 CUDA | `4` images × `5` prompts: **`50.8 ms`** | `806 MiB` | `0` |
| `SenseVoiceSmall` (`FunAudioLLM`) | GB10 CUDA | `15.44s` EN+ZH WAV: **`81.3 ms`** (`RTF=0.0053`) | `945 MiB` | `0` |
| `faster-whisper-small` (`CTranslate2` INT8) | Armv9 CPU | `8.63s` EN / `6.81s` ZH MP3: **`1.16 s`** / **`1.02 s`** | `0 MiB` | `0` |
| `NCBI MedCPT` (`Query` + `Article`) & `RapidOCR` (`ONNX`) | CUDA / CPU | `3×3` RAG: **`72.3 ms`** · `720×240` slip: **`407.4 ms`** | `852` / `0 MiB` | `0` |

Peak single-task CUDA allocation across all 10 suites is **`4.15 GiB`** (`4,246.51 MiB`) and peak process RSS is **`4.43 GiB`** (**`< 4%`** of `121.69 GiB` usable unified memory).
