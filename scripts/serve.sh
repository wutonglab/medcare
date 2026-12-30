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
PROFILE="${MEDCARE_PROFILE:-}"
if [ -z "$PROFILE" ] && [ -r "$CFG_FILE" ]; then
  PROFILE="$("$PY_BIN" -B -s -c 'import json, sys; d = json.load(open(sys.argv[1], encoding="utf-8")); p = d.get("profile"); print("" if p is None else str(p))' "$CFG_FILE")"
fi
if [ -n "$PROFILE" ]; then
  PYTHONPATH="$DEST_DIR/src" "$PY_BIN" -B -s -c 'import sys; from medcare_engine.profiles import validate_slug; validate_slug(sys.argv[1])' "$PROFILE"
  RECORDS_FILE="${MEDCARE_RECORDS:-$DEST_DIR/profiles/$PROFILE/records.json}"
  [ -n "$STATE_DIR" ] || STATE_DIR="/var/lib/$INST_NAME/profiles/$PROFILE"
  cd "$DEST_DIR"
  exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
   PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$STATE_DIR" MEDCARE_RECORDS="$RECORDS_FILE" \
   MEDCARE_PROFILE="$PROFILE" MEDCARE_VM_CONFIG="$CFG_FILE" MEDCARE_MOUNT="$MOUNT_DIR" MEDCARE_SERVER_NAME="$SERVER_NAME" \
   "$PY_BIN" -B -s -m medcare_engine.server
fi
RECORDS_FILE="${MEDCARE_RECORDS:-$DEST_DIR/records.json}"
[ -n "$STATE_DIR" ] || STATE_DIR="/var/lib/$INST_NAME"
cd "$DEST_DIR"
exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
 PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$STATE_DIR" MEDCARE_RECORDS="$RECORDS_FILE" \
 MEDCARE_VM_CONFIG="$CFG_FILE" MEDCARE_MOUNT="$MOUNT_DIR" MEDCARE_SERVER_NAME="$SERVER_NAME" \
 "$PY_BIN" -B -s -m medcare_engine.server
