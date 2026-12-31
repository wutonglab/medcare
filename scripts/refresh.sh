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
if [[ -n "$EFF_PROFILE" ]]; then
  [[ "$EFF_PROFILE" =~ ^[a-z0-9][a-z0-9_-]{0,47}$ ]] || { echo "invalid effective profile slug: $EFF_PROFILE" >&2; exit 2; }
fi
set +e
"$PY" -B -c '
import errno, os, secrets, stat, sys

dest_path, rec_src, rt_src, eff_prof = sys.argv[1:5]
o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)
euid = os.geteuid()
caller_gids = {os.getegid(), *os.getgroups()}

try:
    st_dest = os.lstat(dest_path)
except FileNotFoundError:
    sys.exit(10)
except PermissionError:
    sys.exit(10)

if stat.S_ISLNK(st_dest.st_mode) or not stat.S_ISDIR(st_dest.st_mode):
    sys.stderr.write(f"refusing non-directory or symlink publish destination: {dest_path}\n")
    sys.exit(2)

dest_gid = st_dest.st_gid
can_chgrp = dest_gid in caller_gids
has_setgid = bool(st_dest.st_mode & stat.S_ISGID)

def _dir_writable_by_owner(st: os.stat_result) -> bool:
    return (
        st.st_uid == euid
        and (st.st_mode & 0o300) == 0o300
        and not (st.st_mode & 0o002)
        and not (st.st_mode & stat.S_ISVTX)
    )

if not _dir_writable_by_owner(st_dest) or not (can_chgrp or has_setgid):
    sys.exit(10)

try:
    dest_fd = os.open(dest_path, os.O_RDONLY | o_dir | o_nofollow)
except OSError as exc:
    if exc.errno == errno.ELOOP:
        sys.stderr.write(f"refusing symlink publish destination: {dest_path}\n")
        sys.exit(2)
    sys.exit(10)

def _check_existing_subdir(parent_fd: int, name: str) -> int | None:
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except PermissionError:
        sys.exit(10)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        sys.stderr.write(f"refusing non-directory or symlink publish subdir: {name}\n")
        sys.exit(2)
    if not _dir_writable_by_owner(st) or st.st_gid != dest_gid or not (can_chgrp or bool(st.st_mode & stat.S_ISGID)):
        sys.exit(10)
    try:
        fd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            sys.stderr.write(f"refusing symlink publish subdir: {name}\n")
            sys.exit(2)
        sys.exit(10)
    fst = os.fstat(fd)
    if not _dir_writable_by_owner(fst) or fst.st_gid != dest_gid or not (can_chgrp or bool(fst.st_mode & stat.S_ISGID)):
        os.close(fd)
        sys.exit(10)
    return fd

def _ensure_subdir(parent_fd: int, name: str, inherit_setgid: bool) -> int:
    fd = _check_existing_subdir(parent_fd, name)
    if fd is not None:
        return fd
    try:
        os.mkdir(name, 0o750, dir_fd=parent_fd)
    except FileExistsError:
        pass
    fd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=parent_fd)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISDIR(fst.st_mode) or fst.st_uid != euid:
            raise PermissionError(f"unexpected ownership on created subdir {name}")
        if can_chgrp and fst.st_gid != dest_gid:
            os.fchown(fd, -1, dest_gid)
            fst = os.fstat(fd)
        want_mode = 0o2750 if (inherit_setgid and can_chgrp) else None
        if want_mode is not None and (fst.st_mode & 0o7777) != want_mode:
            os.fchmod(fd, want_mode)
            fst = os.fstat(fd)
        elif can_chgrp and (fst.st_mode & 0o777) != 0o750:
            os.fchmod(fd, 0o750)
            fst = os.fstat(fd)
        if (
            fst.st_gid != dest_gid
            or (fst.st_mode & 0o050) != 0o050
            or (fst.st_mode & 0o007) != 0
            or (not can_chgrp and not (fst.st_mode & stat.S_ISGID))
        ):
            raise PermissionError(f"unable to preserve group/mode on created subdir {name}")
        return fd
    except Exception:
        os.close(fd)
        raise

def _check_target_regular_or_missing(parent_fd: int, target_name: str) -> None:
    try:
        tst = os.lstat(target_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode):
        sys.stderr.write(f"refusing symlink or non-regular target file: {target_name}\n")
        sys.exit(2)

def _atomic_install(parent_fd: int, target_name: str, src_path: str) -> None:
    _check_target_regular_or_missing(parent_fd, target_name)
    with open(src_path, "rb") as sf:
        data = sf.read()
    tmp_name = f".{target_name}.next.{os.getpid()}.{secrets.token_hex(6)}"
    tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=parent_fd)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(tfd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        fst = os.fstat(tfd)
        if can_chgrp and fst.st_gid != dest_gid:
            os.fchown(tfd, -1, dest_gid)
            fst = os.fstat(tfd)
        os.fchmod(tfd, 0o640)
        os.fsync(tfd)
        fst = os.fstat(tfd)
        if fst.st_gid != dest_gid or (fst.st_mode & 0o777) != 0o640:
            raise PermissionError(f"unable to preserve group={dest_gid} mode=0640 on {target_name}")
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        try:
            os.fsync(parent_fd)
        except OSError:
            pass
    except BaseException:
        if tfd >= 0:
            try:
                os.close(tfd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name, dir_fd=parent_fd)
        except OSError:
            pass
        raise

profs_fd = -1
target_fd = -1
try:
    fst_dest = os.fstat(dest_fd)
    if not _dir_writable_by_owner(fst_dest) or fst_dest.st_gid != dest_gid:
        sys.exit(10)
    # Pre-check existing subdirs and target files before mutating anything.
    _check_target_regular_or_missing(dest_fd, "active_profile.json")
    if eff_prof:
        chk_p = _check_existing_subdir(dest_fd, "profiles")
        if chk_p is not None:
            try:
                chk_t = _check_existing_subdir(chk_p, eff_prof)
                if chk_t is not None:
                    try:
                        _check_target_regular_or_missing(chk_t, "records.json")
                    finally:
                        os.close(chk_t)
            finally:
                os.close(chk_p)
    else:
        _check_target_regular_or_missing(dest_fd, "records.json")
    old_umask = os.umask(0o027)
    try:
        if eff_prof:
            profs_fd = _ensure_subdir(dest_fd, "profiles", has_setgid)
            target_fd = _ensure_subdir(profs_fd, eff_prof, has_setgid)
            _atomic_install(target_fd, "records.json", rec_src)
        else:
            _atomic_install(dest_fd, "records.json", rec_src)
        _atomic_install(dest_fd, "active_profile.json", rt_src)
    finally:
        os.umask(old_umask)
finally:
    for fd in (target_fd, profs_fd, dest_fd):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
' "$DEST_DIR" "$tmp/records.json" "$tmp/active_profile.json" "$EFF_PROFILE"
DIRECT_RC=$?
set -e
if [[ $DIRECT_RC == 0 ]]; then
  if [[ -n "$EFF_PROFILE" ]]; then
    echo "Published to $DEST_DIR/profiles/$EFF_PROFILE/records.json (profile=$EFF_PROFILE). Verify patient_files.commit on the client."
  else
    echo "Published to $DEST_DIR/records.json. Verify patient_files.commit on the client."
  fi
  exit 0
elif [[ $DIRECT_RC != 10 ]]; then
  exit "$DIRECT_RC"
fi
sudo install -d -o root -g mcview -m 0750 "$DEST_DIR"
if [[ -n "$EFF_PROFILE" ]]; then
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
