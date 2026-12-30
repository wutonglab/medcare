#!/usr/bin/env bash
# Provision 1x NVIDIA DGX Spark (GB10 Grace Blackwell aarch64 / x86_64 CUDA) as a Stateless Zero-PHI MedCare GPU Plugin Worker
# Usage on the GPU host:
#   sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_ED25519_PUBKEY_FILE> [--prewarm-weights]
set -euo pipefail

resolve_gpu_setup_paths() {
  local raw_dest="${MEDCARE_GPU_DEST:-/opt/medcare-gpu}"
  DEST_DIR="$(python3 -c 'import os, sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$raw_dest")"
  local raw_ts_home="${TOTALSEG_HOME_DIR:-$DEST_DIR/totalseg-home}"
  TOTALSEG_HOME_TARGET="$(python3 -c 'import os, sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$raw_ts_home")"
  WEIGHTS_DIR="$DEST_DIR/weights"
  TOTALSEG_WEIGHTS_TARGET="$WEIGHTS_DIR/.totalsegmentator/nnunet/results"
}

run_as_gpu_user() {
  if [[ -n "${MEDCARE_SETUP_NO_PRIV:-}" ]]; then
    "$@"
  else
    sudo -u medcare-gpu "$@"
  fi
}

create_gpu_runtime_dirs() {
  if [[ -n "${MEDCARE_SETUP_NO_PRIV:-}" ]]; then
    install -d -m 0750 "$DEST_DIR" "$DEST_DIR/medcare_gpu_plugin"
    install -d -m 0700 "$WEIGHTS_DIR" "$TOTALSEG_HOME_TARGET"
  else
    install -d -o root -g medcare-gpu -m 0750 "$DEST_DIR" "$DEST_DIR/medcare_gpu_plugin" /var/lib/medcare-gpu-login /var/lib/medcare-gpu-login/.ssh
    install -d -o medcare-gpu -g medcare-gpu -m 0700 "$WEIGHTS_DIR" "$TOTALSEG_HOME_TARGET"
  fi
}

install_worker_and_entrypoint() {
  local plugin_root="$1"
  local py_bin="$2"
  printf '"""Worker package."""\n' > "$DEST_DIR/medcare_gpu_plugin/__init__.py"
  chmod 0640 "$DEST_DIR/medcare_gpu_plugin/__init__.py"
  if [[ -z "${MEDCARE_SETUP_NO_PRIV:-}" ]]; then
    chgrp medcare-gpu "$DEST_DIR/medcare_gpu_plugin/__init__.py"
    install -m 0640 -g medcare-gpu "$plugin_root/medcare_gpu_plugin/worker.py" "$DEST_DIR/medcare_gpu_plugin/worker.py"
  else
    install -m 0640 "$plugin_root/medcare_gpu_plugin/worker.py" "$DEST_DIR/medcare_gpu_plugin/worker.py"
  fi

  run_as_gpu_user env PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import ensure_totalseg_runtime_config
ensure_totalseg_runtime_config(sys.argv[1], sys.argv[2])
' "$TOTALSEG_HOME_TARGET" "$WEIGHTS_DIR"

  {
    printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' '[ -z "${SSH_ORIGINAL_COMMAND:-}" ] || exit 126' 'umask 077'
    printf 'export HOME=%q\n' "$WEIGHTS_DIR"
    printf 'export TOTALSEG_HOME_DIR=%q\n' "$TOTALSEG_HOME_TARGET"
    printf 'export PYTHONPATH=%q\n' "$DEST_DIR"
    printf 'exec %q -B -s -m medcare_gpu_plugin.worker\n' "$py_bin"
  } > "$DEST_DIR/run-worker"

  if [[ -z "${MEDCARE_SETUP_NO_PRIV:-}" ]]; then
    chown root:medcare-gpu "$DEST_DIR/run-worker"
  fi
  chmod 0750 "$DEST_DIR/run-worker"
}

run_prewarm_weights() {
  local py_bin="$1"
  echo "[5/5] Pre-downloading all open Apache-2.0 TotalSegmentator v2.18.0 task weights (fail-fast) and verifying SHA-256 manifest..."
  PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import verify_existing_models_manifest
verify_existing_models_manifest(sys.argv[1])
' "$WEIGHTS_DIR"
  run_as_gpu_user env PYTHONPATH="$DEST_DIR" TOTALSEG_HOME_DIR="$TOTALSEG_HOME_TARGET" TOTALSEG_WEIGHTS_PATH="$TOTALSEG_WEIGHTS_TARGET" "$py_bin" -c '
from totalsegmentator.libs import download_pretrained_weights
from medcare_gpu_plugin.worker import OPEN_PREWARM_TASK_IDS
for tid in OPEN_PREWARM_TASK_IDS:
    download_pretrained_weights(tid)
'
  PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import verify_open_totalseg_prewarm
res = verify_open_totalseg_prewarm(sys.argv[1])
print("Verified open TotalSegmentator tasks (" + str(res["manifest_files"]) + " SHA-256 files):", ", ".join(res["verified_open_tasks"]))
print("NOTE — NOT prewarmed (upstream TotalSegmentator license required):", ", ".join(res["not_prewarmed_licensed_tasks"]))
print("NOTE — NOT prewarmed (provision separately via MEDCARE_MODEL_ROOT + medcare_models_manifest.json): nnunet_panorama, nnunet_panther_mr, monai_pancreas_tumor, merlin_3d, qwen25vl, torchxrayvision")
' "$WEIGHTS_DIR"
  if [[ -z "${MEDCARE_SETUP_NO_PRIV:-}" ]]; then
    chown root:medcare-gpu "$WEIGHTS_DIR/medcare_models_manifest.json"
  fi
  chmod 0640 "$WEIGHTS_DIR/medcare_models_manifest.json"
}

main() {
  umask 077
  [[ $EUID == 0 && $# -ge 2 ]] || {
    echo "Usage: sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_PUBKEY_FILE> [--prewarm-weights]"
    exit 2
  }

  local caller_ip="$1"
  local pubkey_file="$2"
  local prewarm="${3:-}"
  local plugin_root
  plugin_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  resolve_gpu_setup_paths

  [[ -f "$pubkey_file" ]] || { echo "Public key file not found: $pubkey_file"; exit 2; }
  ssh-keygen -lf "$pubkey_file" >/dev/null

  echo "[1/5] Checking system architecture and NVIDIA Blackwell/CUDA runtime..."
  local arch
  arch="$(uname -m)"
  echo "  Architecture: $arch"
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

  echo "[2/5] Creating unprivileged stateless worker account (medcare-gpu)..."
  if ! id medcare-gpu >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home -d /var/lib/medcare-gpu-login -s /bin/sh medcare-gpu
  fi
  create_gpu_runtime_dirs

  echo "[3/5] Building isolated Python environment with CUDA PyTorch, SimpleITK 2.5.8, TotalSegmentator 2.18.0 & RapidOCR..."
  umask 022
  python3 -m venv "$DEST_DIR/venv"
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir --upgrade pip
  if [[ "$arch" == "aarch64" ]]; then
    "$DEST_DIR/venv/bin/pip" install --no-cache-dir "torch==2.13.0+cu130" torchvision --index-url https://download.pytorch.org/whl/cu130
  else
    "$DEST_DIR/venv/bin/pip" install --no-cache-dir torch torchvision
  fi
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir -r "$plugin_root/requirements-gpu-node.txt"
  "$DEST_DIR/venv/bin/python" -c 'import torch; assert torch.cuda.is_available(); y = torch.nn.Conv3d(1, 2, 3).cuda()(torch.randn(1, 1, 8, 8, 8, device="cuda")); print("CUDA 3D Conv OK on:", torch.cuda.get_device_name(0), tuple(y.shape))'

  echo "[4/5] Installing stateless Zero-PHI worker entrypoint & restricted OpenSSH key..."
  install_worker_and_entrypoint "$plugin_root" "$DEST_DIR/venv/bin/python"

  local pubkey_clean self_ips
  pubkey_clean="$(awk '{print $1, $2}' "$pubkey_file")"
  self_ips="$(hostname -I | tr ' ' ',' | sed 's/,$//')"
  printf 'restrict,from="%s,%s",command="%s/run-worker" %s\n' "$caller_ip" "$self_ips" "$DEST_DIR" "$pubkey_clean" > /var/lib/medcare-gpu-login/.ssh/authorized_keys
  chown root:medcare-gpu /var/lib/medcare-gpu-login/.ssh/authorized_keys
  chmod 0640 /var/lib/medcare-gpu-login/.ssh/authorized_keys

  if [[ "$prewarm" == "--prewarm-weights" ]]; then
    run_prewarm_weights "$DEST_DIR/venv/bin/python"
  else
    echo "[5/5] Skipping weight prewarm (no weights or medcare_models_manifest.json installed yet; pass --prewarm-weights or mount verified MEDCARE_MODEL_ROOT before offline inference)."
  fi

  echo "================================================================="
  echo "MedCare GPU Plugin Worker Ready at $DEST_DIR!"
  echo "Enable on MedCare VM via CLI:"
  echo "  ./bin/medcare plugin enable ~/cases/patient-01 gpu --gpu-ssh medcare-gpu@<THIS_GPU_IP> --gpu-key ~/.ssh/gpu_id --gpu-known-hosts ~/.ssh/gpu_known_hosts"
  echo "Or in /etc/medcare.json:"
  echo "  \"plugins\": [\"gpu\"], \"plugin_configs\": {\"gpu\": {\"ssh\": \"medcare-gpu@<THIS_GPU_IP>\", \"ssh_key\": \"...\", \"known_hosts\": \"...\"}}"
  echo "================================================================="
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
