#!/usr/bin/env bash
# Production VM operator console for DICOM storage audit & approval.
set -euo pipefail
umask 077
DEST_DIR="${MEDCARE_INSTALL_DEST:-/opt/medcare}"
INST_NAME="$(basename "$DEST_DIR")"
STATE_DIR="${MEDCARE_STATE_DIR:-}"
CFG_FILE="${MEDCARE_VM_CONFIG:-/etc/$INST_NAME.json}"
MOUNT_DIR="${MEDCARE_MOUNT:-/mnt/$INST_NAME}"
PY_BIN="${MEDCARE_PYTHON:-$DEST_DIR/venv/bin/python}"
LOGIN_DIR="/var/lib/${INST_NAME}-login"
[[ -d "$LOGIN_DIR" ]] || LOGIN_DIR="/var/lib/medcare-login"
[[ ( $# == 1 && ${1:-} == audit ) || ( $# == 2 && ${1:-} == audit && ${2:-} == --allow-folder-dicom ) || ( $# == 2 && ${1:-} == approve && ${2:-} =~ ^[a-f0-9]{64}$ ) ]] || exit 2
sudo -u mcview -- /bin/sh -euc '
  DEST_DIR="$1"; REQ_STATE="$2"; CFG_FILE="$3"; MOUNT_DIR="$4"; LOGIN_DIR="$5"; PY_BIN="$6"; REQ_PROF="$7"; ACT="$8"; ARG="${9:-}"
  eval "$(PYTHONPATH="$DEST_DIR/src" "$PY_BIN" -B -s -c '\''
import shlex, sys
from medcare_engine.profiles import resolve_vm_runtime
prof, _, st = resolve_vm_runtime(
    sys.argv[1], vm_config=sys.argv[2], explicit_profile=sys.argv[3] or None, state_dir=sys.argv[4] or None, use_env=False
)
print("EFF_PROF=" + shlex.quote(prof or ""))
print("EFF_STATE=" + shlex.quote(str(st)))
'\'' "$DEST_DIR" "$CFG_FILE" "$REQ_PROF" "$REQ_STATE")"
  cd "$DEST_DIR"
  if [ -n "$EFF_PROF" ]; then
    exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
      PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$EFF_STATE" MEDCARE_PROFILE="$EFF_PROF" \
      MEDCARE_INSTALL_DEST="$DEST_DIR" MEDCARE_VM_CONFIG="$CFG_FILE" MEDCARE_MOUNT="$MOUNT_DIR" \
      "$PY_BIN" -B -s -m medcare_engine.gateway "$ACT" ${ARG:+"$ARG"}
  fi
  exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
    PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$EFF_STATE" \
    MEDCARE_INSTALL_DEST="$DEST_DIR" MEDCARE_VM_CONFIG="$CFG_FILE" MEDCARE_MOUNT="$MOUNT_DIR" \
    "$PY_BIN" -B -s -m medcare_engine.gateway "$ACT" ${ARG:+"$ARG"}
' -- "$DEST_DIR" "$STATE_DIR" "$CFG_FILE" "$MOUNT_DIR" "$LOGIN_DIR" "$PY_BIN" "${MEDCARE_PROFILE:-}" "${1}" "${2:-}"
