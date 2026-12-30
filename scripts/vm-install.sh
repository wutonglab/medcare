#!/usr/bin/env bash
# Dedicated Debian/Ubuntu VM production installer (read-only NFSv4.1 + unprivileged mcview SSH stdio).
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $EUID == 0 && ( $# == 4 || ( $# == 1 && ${1:-} == --prepare ) ) ]] || { echo "usage: sudo bash scripts/vm-install.sh EXPORT BOT_IPV4 PUBKEY WHEEL_DIR"; exit 2; }
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset PYTHONPATH PYTHONHOME
[[ -x /sbin/mount.nfs4 && -x /usr/sbin/sshd ]]
python3 -I -c 'import sys; assert sys.version_info[:2] >= (3, 11)'
DEST_DIR="${MEDCARE_INSTALL_DEST:-/opt/medcare}"
STATE_DIR="${MEDCARE_STATE_DIR:-/var/lib/medcare}"
MOUNT_DIR="${MEDCARE_MOUNT:-/mnt/medcare}"
CFG_FILE="${MEDCARE_VM_CONFIG:-/etc/medcare.json}"

if id mcview >/dev/null 2>&1; then
  [[ -f "$DEST_DIR/.managed" ]]
else
  useradd --system --user-group --no-create-home -d /var/lib/medcare-login -s /bin/sh mcview
fi
install -d -o root -g mcview -m 0750 "$DEST_DIR" "$DEST_DIR/src/medcare_engine" /var/lib/medcare-login /var/lib/medcare-login/.ssh
touch "$DEST_DIR/.managed"
install -d -o mcview -g mcview -m 0700 "$STATE_DIR"
if [[ $# == 1 ]]; then
  id mcview
  exit 0
fi

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
[[ $3 == /* && $4 == /* && -d $4 ]]
PYTHONPATH="$PWD/src" python3 -I -c '
import sys
from pathlib import Path
from medcare_engine import site_config
export, ip, pub, mount, serve, out = sys.argv[1:]
files = site_config.server_vm_files(export, ip, pub, mount_where=mount, serve_cmd=serve)
p = Path(out)
for k, v in files.items():
    (p / k).write_text(v)
' "$1" "$2" "$3" "$MOUNT_DIR" "$DEST_DIR/serve" "$tmp"

if ! mountpoint -q "$MOUNT_DIR"; then
  install -d -m 0755 "$MOUNT_DIR"
  [[ -z "$(ls -A "$MOUNT_DIR")" ]]
fi
UNIT_NAME="$(echo "${MOUNT_DIR#/}" | tr '/' '-').mount"
install -m 0644 "$tmp/$UNIT_NAME" /etc/systemd/system/
install -m 0640 -g mcview "$tmp/medcare.json" "$CFG_FILE"
systemctl daemon-reload
systemctl enable --now "$UNIT_NAME"
umask 022
python3 -I -m venv "$DEST_DIR/venv"
"$DEST_DIR/venv/bin/python" -I -m pip --isolated install --only-binary=:all: --no-index --find-links "$4" -r requirements.txt
"$DEST_DIR/venv/bin/python" -I -m pip check
install -m 0640 -g mcview src/medcare_engine/*.py src/medcare_engine/*.json "$DEST_DIR/src/medcare_engine/"
if [[ -d plugins ]]; then
  cp -r plugins "$DEST_DIR/"
  chown -R root:mcview "$DEST_DIR/plugins"
  chmod -R u=rwX,g=rX,o= "$DEST_DIR/plugins"
fi
install -m 0750 -g mcview scripts/serve.sh "$DEST_DIR/serve"
install -m 0644 "$tmp/authorized_keys" /var/lib/medcare-login/.ssh/authorized_keys
echo "MedCare VM runtime installed at $DEST_DIR. Publish patient records and audit DICOMs before enabling client."
