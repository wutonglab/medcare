#!/usr/bin/env bash
# Provision 1x NVIDIA DGX Spark (GB10 Grace Blackwell aarch64 / x86_64 CUDA) as a Stateless Zero-PHI MedCare GPU Plugin Worker
# Usage on the GPU host:
#   sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_ED25519_PUBKEY_FILE> [--prewarm-weights]
set -euo pipefail
umask 077

[[ $EUID == 0 && $# -ge 2 ]] || {
  echo "Usage: sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_PUBKEY_FILE> [--prewarm-weights]"
  exit 2
}

CALLER_IP="$1"
PUBKEY_FILE="$2"
PREWARM="${3:-}"
DEST_DIR="${MEDCARE_GPU_DEST:-/opt/medcare-gpu}"
TOTALSEG_HOME_TARGET="${TOTALSEG_HOME_DIR:-$DEST_DIR/totalseg-home}"
PLUGIN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

[[ -f "$PUBKEY_FILE" ]] || { echo "Public key file not found: $PUBKEY_FILE"; exit 2; }
ssh-keygen -lf "$PUBKEY_FILE" >/dev/null

echo "[1/5] Checking system architecture and NVIDIA Blackwell/CUDA runtime..."
ARCH="$(uname -m)"
echo "  Architecture: $ARCH"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

echo "[2/5] Creating unprivileged stateless worker account (medcare-gpu)..."
if ! id medcare-gpu >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home -d /var/lib/medcare-gpu-login -s /bin/sh medcare-gpu
fi
install -d -o root -g medcare-gpu -m 0750 "$DEST_DIR" "$DEST_DIR/medcare_gpu_plugin" /var/lib/medcare-gpu-login /var/lib/medcare-gpu-login/.ssh
install -d -o medcare-gpu -g medcare-gpu -m 0700 "$DEST_DIR/weights" "$TOTALSEG_HOME_TARGET"

echo "[3/5] Building isolated Python environment with CUDA PyTorch, SimpleITK 2.5.8, TotalSegmentator 2.18.0 & RapidOCR..."
umask 022
python3 -m venv "$DEST_DIR/venv"
"$DEST_DIR/venv/bin/pip" install --no-cache-dir --upgrade pip
if [[ "$ARCH" == "aarch64" ]]; then
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir "torch==2.13.0+cu130" torchvision --index-url https://download.pytorch.org/whl/cu130
else
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir torch torchvision
fi
"$DEST_DIR/venv/bin/pip" install --no-cache-dir -r "$PLUGIN_ROOT/requirements-gpu-node.txt"
"$DEST_DIR/venv/bin/python" -c 'import torch; assert torch.cuda.is_available(); y = torch.nn.Conv3d(1, 2, 3).cuda()(torch.randn(1, 1, 8, 8, 8, device="cuda")); print("CUDA 3D Conv OK on:", torch.cuda.get_device_name(0), tuple(y.shape))'

echo "[4/5] Installing stateless Zero-PHI worker entrypoint & restricted OpenSSH key..."
printf '"""Worker package."""\n' > "$DEST_DIR/medcare_gpu_plugin/__init__.py"
chmod 0640 "$DEST_DIR/medcare_gpu_plugin/__init__.py"
chgrp medcare-gpu "$DEST_DIR/medcare_gpu_plugin/__init__.py"
install -m 0640 -g medcare-gpu "$PLUGIN_ROOT/medcare_gpu_plugin/worker.py" "$DEST_DIR/medcare_gpu_plugin/worker.py"
sudo -u medcare-gpu PYTHONPATH="$DEST_DIR" "$DEST_DIR/venv/bin/python" -c '
import sys
from medcare_gpu_plugin.worker import ensure_totalseg_runtime_config
ensure_totalseg_runtime_config(sys.argv[1], sys.argv[2])
' "$TOTALSEG_HOME_TARGET" "$DEST_DIR/weights"

cat > "$DEST_DIR/run-worker" <<EOF
#!/bin/sh
set -eu
[ -z "\${SSH_ORIGINAL_COMMAND:-}" ] || exit 126
umask 077
export HOME="$DEST_DIR/weights"
export TOTALSEG_HOME_DIR="\${TOTALSEG_HOME_DIR:-$TOTALSEG_HOME_TARGET}"
export PYTHONPATH="$DEST_DIR"
exec "$DEST_DIR/venv/bin/python" -B -s -m medcare_gpu_plugin.worker
EOF
chown root:medcare-gpu "$DEST_DIR/run-worker"
chmod 0750 "$DEST_DIR/run-worker"

PUBKEY_CLEAN="$(awk '{print $1, $2}' "$PUBKEY_FILE")"
SELF_IPS="$(hostname -I | tr ' ' ',' | sed 's/,$//')"
printf 'restrict,from="%s,%s",command="%s/run-worker" %s\n' "$CALLER_IP" "$SELF_IPS" "$DEST_DIR" "$PUBKEY_CLEAN" > /var/lib/medcare-gpu-login/.ssh/authorized_keys
chown root:medcare-gpu /var/lib/medcare-gpu-login/.ssh/authorized_keys
chmod 0640 /var/lib/medcare-gpu-login/.ssh/authorized_keys

if [[ "$PREWARM" == "--prewarm-weights" ]]; then
  echo "[5/5] Pre-downloading all open Apache-2.0 TotalSegmentator v2.18.0 task weights (fail-fast) and verifying SHA-256 manifest..."
  PYTHONPATH="$DEST_DIR" "$DEST_DIR/venv/bin/python" -c '
import sys
from medcare_gpu_plugin.worker import verify_existing_models_manifest
verify_existing_models_manifest(sys.argv[1])
' "$DEST_DIR/weights"
  sudo -u medcare-gpu PYTHONPATH="$DEST_DIR" TOTALSEG_HOME_DIR="$TOTALSEG_HOME_TARGET" TOTALSEG_WEIGHTS_PATH="$DEST_DIR/weights/.totalsegmentator/nnunet/results" "$DEST_DIR/venv/bin/python" -c '
from totalsegmentator.libs import download_pretrained_weights
from medcare_gpu_plugin.worker import OPEN_PREWARM_TASK_IDS
for tid in OPEN_PREWARM_TASK_IDS:
    download_pretrained_weights(tid)
'
  PYTHONPATH="$DEST_DIR" "$DEST_DIR/venv/bin/python" -c '
import sys
from medcare_gpu_plugin.worker import verify_open_totalseg_prewarm
res = verify_open_totalseg_prewarm(sys.argv[1])
print("Verified open TotalSegmentator tasks (" + str(res["manifest_files"]) + " SHA-256 files):", ", ".join(res["verified_open_tasks"]))
print("NOTE — NOT prewarmed (upstream TotalSegmentator license required):", ", ".join(res["not_prewarmed_licensed_tasks"]))
print("NOTE — NOT prewarmed (provision separately via MEDCARE_MODEL_ROOT + medcare_models_manifest.json): nnunet_panorama, nnunet_panther_mr, monai_pancreas_tumor, merlin_3d, qwen25vl, torchxrayvision")
' "$DEST_DIR/weights"
  chown root:medcare-gpu "$DEST_DIR/weights/medcare_models_manifest.json"
  chmod 0640 "$DEST_DIR/weights/medcare_models_manifest.json"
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
