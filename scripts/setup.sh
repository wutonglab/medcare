#!/usr/bin/env bash
# One-command local environment bootstrap and self-test for MedCare.
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
python3 -c 'import sys; assert sys.version_info[:2] >= (3, 11), "Python 3.11+ required"'
VENV="${MEDCARE_VENV:-$ROOT/.venv}"
python3 -m venv "$VENV"
if [[ -n "${MEDCARE_WHEEL_DIR:-}" && -d "${MEDCARE_WHEEL_DIR}" ]]; then
  "$VENV/bin/python" -m pip --isolated install --only-binary=:all: --no-index --find-links "$MEDCARE_WHEEL_DIR" -r requirements.txt
else
  "$VENV/bin/python" -m pip install -r requirements.txt
fi
"$VENV/bin/python" -m pip check
PYTHONPATH="$ROOT/src" "$VENV/bin/python" -m unittest discover -s tests -v
echo "MedCare environment ready: $VENV"
