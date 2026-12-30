#!/bin/sh
set -eu
[ -z "${SSH_ORIGINAL_COMMAND:-}" ] || exit 126
umask 077
SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
DEST_DIR="${MEDCARE_INSTALL_DEST:-$SELF_DIR}"
INST_NAME="$(basename "$DEST_DIR")"
STATE_DIR="${MEDCARE_STATE_DIR:-}"
CFG_FILE="${MEDCARE_VM_CONFIG:-/etc/$INST_NAME.json}"
MOUNT_DIR="${MEDCARE_MOUNT:-/mnt/$INST_NAME}"
SERVER_NAME="${MEDCARE_SERVER_NAME:-$INST_NAME}"
PY_BIN="${MEDCARE_PYTHON:-$DEST_DIR/venv/bin/python}"
LOGIN_DIR="/var/lib/${INST_NAME}-login"
[ -d "$LOGIN_DIR" ] || LOGIN_DIR="/var/lib/medcare-login"
eval "$(PYTHONPATH="$DEST_DIR/src" "$PY_BIN" -B -s -c '
import shlex, sys
from medcare_engine.profiles import resolve_vm_runtime
prof, rec, st = resolve_vm_runtime(
    sys.argv[1], vm_config=sys.argv[2], explicit_profile=sys.argv[3] or None, state_dir=sys.argv[4] or None, use_env=False
)
print("EFF_PROF=" + shlex.quote(prof or ""))
print("EFF_REC=" + shlex.quote(str(rec)))
print("EFF_STATE=" + shlex.quote(str(st)))
' "$DEST_DIR" "$CFG_FILE" "${MEDCARE_PROFILE:-}" "$STATE_DIR")"
RECORDS_FILE="${MEDCARE_RECORDS:-$EFF_REC}"
cd "$DEST_DIR"
if [ -n "$EFF_PROF" ]; then
  exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
   PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$EFF_STATE" MEDCARE_RECORDS="$RECORDS_FILE" \
   MEDCARE_PROFILE="$EFF_PROF" MEDCARE_INSTALL_DEST="$DEST_DIR" MEDCARE_VM_CONFIG="$CFG_FILE" \
   MEDCARE_MOUNT="$MOUNT_DIR" MEDCARE_SERVER_NAME="$SERVER_NAME" \
   "$PY_BIN" -B -s -m medcare_engine.server
fi
exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
 PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$EFF_STATE" MEDCARE_RECORDS="$RECORDS_FILE" \
 MEDCARE_INSTALL_DEST="$DEST_DIR" MEDCARE_VM_CONFIG="$CFG_FILE" \
 MEDCARE_MOUNT="$MOUNT_DIR" MEDCARE_SERVER_NAME="$SERVER_NAME" \
 "$PY_BIN" -B -s -m medcare_engine.server
