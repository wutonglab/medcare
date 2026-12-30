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
REQ_PROFILE="$(PYTHONPATH="$ROOT/src" "$PY" -B -c '
import sys
from medcare_engine import profiles, site_config
env_p = profiles.effective_selector(None, use_env=True)
cfg_path = site_config.resolve_vm_config_path(sys.argv[1])
cfg_p = profiles.read_vm_config_profile(cfg_path, allow_privilege_escalation=True, interactive_sudo=True)
if env_p is not None and cfg_p is not None and env_p != cfg_p:
    sys.stderr.write(f"MEDCARE_PROFILE ({env_p}) disagrees with VM config profile ({cfg_p})\n")
    sys.exit(2)
print(env_p or cfg_p or "")
' "$DEST_DIR")"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
PYTHONPATH="$ROOT/src" "$PY" -B -m medcare_engine.cli sync "$PATIENT_DIR" pull --repo "$EXPECTED_REPO" >/dev/null
PUB_ARGS=("$tmp/records.json" --patient-dir "$PATIENT_DIR" --repo "$EXPECTED_REPO")
if [[ -n "$REQ_PROFILE" ]]; then
  PUB_ARGS+=(--profile "$REQ_PROFILE")
fi
PUB_JSON="$(PYTHONPATH="$ROOT/src" "$PY" -B -m medcare_engine.gateway publish "${PUB_ARGS[@]}")"
echo "$PUB_JSON"
EFF_PROFILE="$(PYTHONPATH="$ROOT/src" "$PY" -B -c '
import json, sys
from pathlib import Path
from medcare_engine import profiles, sync
pub = json.loads(sys.argv[1])
repo_root = sync.patient_root(sys.argv[2])
snap_data = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
dest_dir = Path(sys.argv[4])
mf = profiles.load_manifest_from_git_tree(repo_root, pub["commit"], reject_untracked_disk_manifest=True)
eff = pub.get("profile")
prev_profs = {}
old_rt = profiles._load_vm_routing_file(dest_dir, allow_privilege_escalation=True, interactive_sudo=True)
if old_rt and old_rt.get("mode") == "profile" and isinstance(old_rt.get("profiles"), dict):
    prev_profs = dict(old_rt["profiles"])
if eff:
    prev_profs[eff] = {
        "commit": snap_data["commit"],
        "profile_root": snap_data.get("profile_root"),
        "workspace_id": snap_data.get("workspace_id"),
    }
rt = {
    "schema": profiles.VM_ROUTING_SCHEMA,
    "mode": "profile" if eff else "legacy",
    "default_profile": mf["default_profile"] if eff else None,
}
if eff:
    rt["profiles"] = prev_profs
else:
    rt["commit"] = snap_data["commit"]
Path(sys.argv[5]).write_text(json.dumps(rt) + "\n", encoding="utf-8")
print(eff or "")
' "$PUB_JSON" "$PATIENT_DIR" "$tmp/records.json" "$DEST_DIR" "$tmp/active_profile.json")"
sudo install -d -o root -g mcview -m 0750 "$DEST_DIR"
if [[ -n "$EFF_PROFILE" ]]; then
  [[ "$EFF_PROFILE" =~ ^[a-z0-9][a-z0-9_-]{0,47}$ ]] || { echo "invalid effective profile slug: $EFF_PROFILE" >&2; exit 2; }
  TARGET_DIR="$DEST_DIR/profiles/$EFF_PROFILE"
  sudo install -d -o root -g mcview -m 0750 "$DEST_DIR/profiles" "$TARGET_DIR"
  sudo install -o root -g mcview -m 0640 "$tmp/records.json" "$TARGET_DIR/records.next"
  sudo mv -fT "$TARGET_DIR/records.next" "$TARGET_DIR/records.json"
  sudo install -o root -g mcview -m 0640 "$tmp/active_profile.json" "$DEST_DIR/active_profile.next"
  sudo mv -fT "$DEST_DIR/active_profile.next" "$DEST_DIR/active_profile.json"
  echo "Published to $TARGET_DIR/records.json (profile=$EFF_PROFILE). Verify patient_files.commit on the client."
else
  sudo install -o root -g mcview -m 0640 "$tmp/records.json" "$DEST_DIR/records.next"
  sudo mv -fT "$DEST_DIR/records.next" "$DEST_DIR/records.json"
  sudo install -o root -g mcview -m 0640 "$tmp/active_profile.json" "$DEST_DIR/active_profile.next"
  sudo mv -fT "$DEST_DIR/active_profile.next" "$DEST_DIR/active_profile.json"
  echo "Published to $DEST_DIR/records.json. Verify patient_files.commit on the client."
fi
