#!/usr/bin/env bash
# Atomically publish reviewed patient records from an external patient Git repo to production snapshot.
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ $EUID != 0 ]]
PATIENT_DIR="${1:-${MEDCARE_PATIENT_DIR:-}}"
EXPECTED_REPO="${2:-${MEDCARE_EXPECTED_REMOTE:-}}"
DEST_DIR="${MEDCARE_INSTALL_DEST:-/opt/medcare}"
[[ -n "$PATIENT_DIR" && -n "$EXPECTED_REPO" ]] || { echo "usage: MEDCARE_PATIENT_DIR=/path/to/patient MEDCARE_EXPECTED_REMOTE=owner/repo bash scripts/refresh.sh"; exit 2; }
if [[ -n "${MEDCARE_PROFILE:-}" ]]; then
  [[ "$MEDCARE_PROFILE" =~ ^[a-z0-9][a-z0-9_-]{0,47}$ ]] || { echo "invalid MEDCARE_PROFILE slug: $MEDCARE_PROFILE" >&2; exit 2; }
fi
PY="${MEDCARE_PYTHON:-$ROOT/.venv/bin/python}"
[[ -x "$PY" ]] || PY="python3"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
PYTHONPATH="$ROOT/src" "$PY" -B -m medcare_engine.cli sync "$PATIENT_DIR" pull --repo "$EXPECTED_REPO" >/dev/null
if [[ -n "${MEDCARE_PROFILE:-}" ]]; then
  PYTHONPATH="$ROOT/src" "$PY" -B -m medcare_engine.gateway publish "$tmp/records.json" --patient-dir "$PATIENT_DIR" --repo "$EXPECTED_REPO" --profile "$MEDCARE_PROFILE"
  TARGET_DIR="$DEST_DIR/profiles/$MEDCARE_PROFILE"
  sudo install -d -o root -g mcview -m 0750 "$DEST_DIR/profiles" "$TARGET_DIR"
  sudo install -o root -g mcview -m 0640 "$tmp/records.json" "$TARGET_DIR/records.next"
  sudo mv -fT "$TARGET_DIR/records.next" "$TARGET_DIR/records.json"
  echo "Published to $TARGET_DIR/records.json (profile=$MEDCARE_PROFILE). Verify patient_files.commit on the client."
else
  PYTHONPATH="$ROOT/src" "$PY" -B -m medcare_engine.gateway publish "$tmp/records.json" --patient-dir "$PATIENT_DIR" --repo "$EXPECTED_REPO"
  sudo install -o root -g mcview -m 0640 "$tmp/records.json" "$DEST_DIR/records.next"
  sudo mv -fT "$DEST_DIR/records.next" "$DEST_DIR/records.json"
  echo "Published to $DEST_DIR/records.json. Verify patient_files.commit on the client."
fi
