#!/usr/bin/env bash
# Production VM operator console for DICOM storage audit & approval.
set -euo pipefail
umask 077
DEST_DIR="${MEDCARE_INSTALL_DEST:-/opt/medcare}"
INST_NAME="$(basename "$DEST_DIR")"
STATE_DIR="${MEDCARE_STATE_DIR:-/var/lib/$INST_NAME}"
CFG_FILE="${MEDCARE_VM_CONFIG:-/etc/$INST_NAME.json}"
MOUNT_DIR="${MEDCARE_MOUNT:-/mnt/$INST_NAME}"
LOGIN_DIR="/var/lib/${INST_NAME}-login"
[[ -d "$LOGIN_DIR" ]] || LOGIN_DIR="/var/lib/medcare-login"
[[ ( $# == 1 && ${1:-} == audit ) || ( $# == 2 && ${1:-} == audit && ${2:-} == --allow-folder-dicom ) || ( $# == 2 && ${1:-} == approve && ${2:-} =~ ^[a-f0-9]{64}$ ) ]] || exit 2
sudo -u mcview -- /bin/sh -euc 'cd "$1" && exec /usr/bin/env -i HOME="$5" PATH=/usr/bin:/bin LANG=C.UTF-8 PYTHONPATH="$1/src" MEDCARE_HOME="$2" MEDCARE_VM_CONFIG="$3" MEDCARE_MOUNT="$4" "$1/venv/bin/python" -B -s -m medcare_engine.gateway "$6" ${7:+"$7"}' -- "$DEST_DIR" "$STATE_DIR" "$CFG_FILE" "$MOUNT_DIR" "$LOGIN_DIR" "${1}" "${2:-}"
