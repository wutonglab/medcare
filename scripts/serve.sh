#!/bin/sh
set -eu
[ -z "${SSH_ORIGINAL_COMMAND:-}" ] || exit 126
umask 077
SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
DEST_DIR="${MEDCARE_INSTALL_DEST:-$SELF_DIR}"
INST_NAME="$(basename "$DEST_DIR")"
STATE_DIR="${MEDCARE_STATE_DIR:-/var/lib/$INST_NAME}"
CFG_FILE="${MEDCARE_VM_CONFIG:-/etc/$INST_NAME.json}"
MOUNT_DIR="${MEDCARE_MOUNT:-/mnt/$INST_NAME}"
SERVER_NAME="${MEDCARE_SERVER_NAME:-$INST_NAME}"
LOGIN_DIR="/var/lib/${INST_NAME}-login"
[ -d "$LOGIN_DIR" ] || LOGIN_DIR="/var/lib/medcare-login"
cd "$DEST_DIR"
exec /usr/bin/env -i HOME="$LOGIN_DIR" PATH=/usr/bin:/bin LANG=C.UTF-8 \
 PYTHONPATH="$DEST_DIR/src" MEDCARE_HOME="$STATE_DIR" MEDCARE_RECORDS="$DEST_DIR/records.json" \
 MEDCARE_VM_CONFIG="$CFG_FILE" MEDCARE_MOUNT="$MOUNT_DIR" MEDCARE_SERVER_NAME="$SERVER_NAME" \
 "$DEST_DIR/venv/bin/python" -B -s -m medcare_engine.server
