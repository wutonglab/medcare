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
set +e
PYTHONPATH="$ROOT/src" "$PY" -B -c '
import errno, grp, json, os, re, secrets, shutil, stat, subprocess, sys
from pathlib import Path
from medcare_engine import profiles, site_config, sync

pub_raw, patient_dir, rec_src, dest_raw, rt_src, eff_out = sys.argv[1:7]
pub = json.loads(pub_raw)
repo_root = sync.patient_root(patient_dir)
snap_data = json.loads(Path(rec_src).read_text(encoding="utf-8"))
mf = profiles.load_manifest_from_git_tree(repo_root, pub["commit"], reject_untracked_disk_manifest=True)
eff = pub.get("profile") or ""
if eff and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", eff):
    sys.stderr.write(f"invalid effective profile slug: {eff}\n")
    sys.exit(2)
Path(eff_out).write_text(eff + "\n", encoding="utf-8")

o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)
euid = os.geteuid()
caller_gids = {os.getegid(), *os.getgroups()}
reader_group = (os.environ.get("MEDCARE_READER_GROUP") or "mcview").strip()
try:
    expected_gid = grp.getgrnam(reader_group).gr_gid
except KeyError:
    expected_gid = None

def _normalize_dest(raw: str) -> tuple[str, list[str]]:
    if not raw or "\x00" in raw:
        sys.stderr.write(f"invalid publish destination: {raw!r}\n")
        sys.exit(2)
    trimmed = raw.rstrip("/") if raw != "/" else "/"
    abs_p = trimmed if trimmed.startswith("/") else os.path.join(os.getcwd(), trimmed)
    segs = [s for s in abs_p.split("/") if s and s != "."]
    if ".." in segs:
        sys.stderr.write(f"refusing parent traversal in publish destination: {raw}\n")
        sys.exit(2)
    norm = "/" + "/".join(segs)
    return norm, segs

def _open_pinned_dest(raw: str) -> tuple[int | None, str, str]:
    norm, segs = _normalize_dest(raw)
    cur_fd = os.open("/", os.O_RDONLY | o_dir)
    try:
        for idx, seg in enumerate(segs):
            is_darwin_root_link = (sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc"))
            flags = os.O_RDONLY | o_dir | (0 if is_darwin_root_link else o_nofollow)
            try:
                nxt = os.open(seg, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                os.close(cur_fd)
                return None, norm, "missing"
            except PermissionError:
                os.close(cur_fd)
                return None, norm, "permission"
            except OSError as exc:
                os.close(cur_fd)
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    sys.stderr.write(f"refusing symlink or non-directory component in publish destination: {raw}\n")
                    sys.exit(2)
                sys.stderr.write(f"failed opening publish destination {raw}: {exc}\n")
                sys.exit(2)
            os.close(cur_fd)
            cur_fd = nxt
        return cur_fd, norm, "open"
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise

def _load_routing_from_fd(dir_fd: int, dest_norm: str) -> dict | None:
    try:
        rfd = os.open("active_profile.json", os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except PermissionError:
        try:
            return profiles._load_vm_routing_file(Path(dest_norm), allow_privilege_escalation=True, interactive_sudo=True)
        except ValueError as exc:
            sys.stderr.write(f"{exc}\n")
            sys.exit(2)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            sys.stderr.write("refusing symlink routing file: active_profile.json\n")
            sys.exit(2)
        sys.stderr.write(f"failed opening routing file: {exc}\n")
        sys.exit(2)
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode):
            sys.stderr.write("refusing non-regular routing file: active_profile.json\n")
            sys.exit(2)
        with os.fdopen(rfd, "r", encoding="utf-8") as fh:
            rfd = -1
            data = json.load(fh)
        if isinstance(data, dict) and data.get("schema") == profiles.VM_ROUTING_SCHEMA:
            return data
        return None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass

def _check_dir_safety(st: os.stat_result, label: str) -> None:
    if not stat.S_ISDIR(st.st_mode):
        sys.stderr.write(f"refusing non-directory publish path: {label}\n")
        sys.exit(2)
    if (st.st_mode & 0o022) != 0 or (st.st_mode & stat.S_ISVTX) != 0:
        sys.stderr.write(f"refusing unsafe group/world-writable or sticky publish directory {label} (mode={oct(st.st_mode & 0o7777)})\n")
        sys.exit(2)

def _dir_direct_eligible(st: os.stat_result, label: str) -> bool:
    _check_dir_safety(st, label)
    if expected_gid is None or st.st_uid != euid or st.st_gid != expected_gid:
        return False
    mode_bits = stat.S_IMODE(st.st_mode)
    if mode_bits not in (0o750, 0o2750):
        sys.stderr.write(f"refusing direct publish on {label} with mode {oct(mode_bits)} (expected 0750 or 2750)\n")
        sys.exit(2)
    return (expected_gid in caller_gids) or bool(st.st_mode & stat.S_ISGID)

def _check_target_regular_or_missing(parent_fd: int, target_name: str) -> None:
    try:
        tst = os.lstat(target_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode):
        sys.stderr.write(f"refusing symlink or non-regular target file: {target_name}\n")
        sys.exit(2)

def _inspect_existing_subdir(parent_fd: int, name: str) -> tuple[int | None, bool, bool]:
    # Returns (fd_or_None, direct_eligible, needs_priv_check)
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, True, False
    except PermissionError:
        return None, False, True
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        sys.stderr.write(f"refusing non-directory or symlink publish subdir: {name}\n")
        sys.exit(2)
    _check_dir_safety(st, name)
    eligible = _dir_direct_eligible(st, name)
    try:
        fd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=parent_fd)
    except PermissionError:
        return None, False, True
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            sys.stderr.write(f"refusing symlink or non-directory publish subdir: {name}\n")
            sys.exit(2)
        sys.stderr.write(f"failed opening publish subdir {name}: {exc}\n")
        sys.exit(2)
    fst = os.fstat(fd)
    eligible = _dir_direct_eligible(fst, name) and eligible
    return fd, eligible, False

_PRIV_CHECK_PY = r"""
import errno, os, stat, sys
dest, eff = sys.argv[1], sys.argv[2]
o_nf = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)
segs = [s for s in dest.split("/") if s and s != "."]
cur = os.open("/", os.O_RDONLY | o_dir)
try:
    for idx, seg in enumerate(segs):
        fl = os.O_RDONLY | o_dir | (0 if (sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc")) else o_nf)
        try:
            nxt = os.open(seg, fl, dir_fd=cur)
        except FileNotFoundError:
            sys.exit(0)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                sys.stderr.write(f"refusing symlink or non-directory component in {dest}\n")
                sys.exit(2)
            sys.stderr.write(f"privileged precheck error: {exc}\n")
            sys.exit(3)
        os.close(cur)
        cur = nxt
    def chk_dir(st, label):
        if not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o022) != 0 or (st.st_mode & stat.S_ISVTX) != 0:
            sys.stderr.write(f"refusing unsafe publish directory {label}\n")
            sys.exit(2)
    def chk_reg(pfd, name):
        try:
            st = os.lstat(name, dir_fd=pfd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            sys.stderr.write(f"refusing symlink or non-regular target file: {name}\n")
            sys.exit(2)
    chk_dir(os.fstat(cur), dest)
    chk_reg(cur, "active_profile.json")
    if eff:
        try:
            pfd = os.open("profiles", os.O_RDONLY | o_dir | o_nf, dir_fd=cur)
        except FileNotFoundError:
            sys.exit(0)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                sys.stderr.write("refusing symlink or non-directory publish subdir: profiles\n")
                sys.exit(2)
            raise
        try:
            chk_dir(os.fstat(pfd), "profiles")
            try:
                tfd = os.open(eff, os.O_RDONLY | o_dir | o_nf, dir_fd=pfd)
            except FileNotFoundError:
                sys.exit(0)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    sys.stderr.write(f"refusing symlink or non-directory publish subdir: {eff}\n")
                    sys.exit(2)
                raise
            try:
                chk_dir(os.fstat(tfd), eff)
                chk_reg(tfd, "records.json")
            finally:
                os.close(tfd)
        finally:
            os.close(pfd)
    else:
        chk_reg(cur, "records.json")
finally:
    os.close(cur)
"""

def _verify_privileged_targets(dest_norm: str, eff_prof: str) -> None:
    sudo_bin = shutil.which("sudo")
    sys_py = site_config._system_python3()
    if not sudo_bin or not sys_py:
        return
    proc = subprocess.run(
        [sudo_bin, "-u", "mcview", "--", sys_py, "-I", "-c", _PRIV_CHECK_PY, dest_norm, eff_prof],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode == 2:
        sys.stderr.write(proc.stderr or "refusing unsafe privileged publish target\n")
        sys.exit(2)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or f"privileged precheck failed (rc={proc.returncode})\n")
        sys.exit(2)

def _ensure_subdir(parent_fd: int, name: str, inherit_setgid: bool, dest_gid: int, can_chgrp: bool) -> int:
    fd, eligible, _ = _inspect_existing_subdir(parent_fd, name)
    if fd is not None:
        if not eligible:
            os.close(fd)
            raise PermissionError(f"subdir {name} not eligible for direct publish")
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
        want_mode = 0o2750 if (inherit_setgid and can_chgrp) else (0o750 if can_chgrp else None)
        if want_mode is not None and stat.S_IMODE(fst.st_mode) != want_mode:
            os.fchmod(fd, want_mode)
            fst = os.fstat(fd)
        if (
            fst.st_gid != dest_gid
            or stat.S_IMODE(fst.st_mode) not in (0o750, 0o2750)
            or (not can_chgrp and not (fst.st_mode & stat.S_ISGID))
        ):
            raise PermissionError(f"unable to preserve group/mode on created subdir {name}")
        return fd
    except Exception:
        os.close(fd)
        raise

def _atomic_install(parent_fd: int, target_name: str, src_path: str, dest_gid: int, can_chgrp: bool) -> None:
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

dest_fd, dest_norm, open_state = _open_pinned_dest(dest_raw)
profs_fd = -1
target_fd = -1
try:
    if dest_fd is not None:
        old_rt = _load_routing_from_fd(dest_fd, dest_norm)
    elif open_state == "permission":
        try:
            old_rt = profiles._load_vm_routing_file(Path(dest_norm), allow_privilege_escalation=True, interactive_sudo=True)
        except ValueError as exc:
            sys.stderr.write(f"{exc}\n")
            sys.exit(2)
    else:
        old_rt = None

    prev_profs = {}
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
    Path(rt_src).write_text(json.dumps(rt) + "\n", encoding="utf-8")

    if dest_fd is None:
        if open_state == "permission":
            _verify_privileged_targets(dest_norm, eff)
        sys.exit(10)

    fst_dest = os.fstat(dest_fd)
    direct_ok = _dir_direct_eligible(fst_dest, dest_norm)
    needs_priv_check = False
    _check_target_regular_or_missing(dest_fd, "active_profile.json")
    if eff:
        chk_p, p_ok, p_priv = _inspect_existing_subdir(dest_fd, "profiles")
        direct_ok = direct_ok and p_ok
        needs_priv_check = needs_priv_check or p_priv
        if chk_p is not None:
            try:
                chk_t, t_ok, t_priv = _inspect_existing_subdir(chk_p, eff)
                direct_ok = direct_ok and t_ok
                needs_priv_check = needs_priv_check or t_priv
                if chk_t is not None:
                    try:
                        _check_target_regular_or_missing(chk_t, "records.json")
                    finally:
                        os.close(chk_t)
            finally:
                os.close(chk_p)
    else:
        _check_target_regular_or_missing(dest_fd, "records.json")

    if not direct_ok:
        if needs_priv_check:
            _verify_privileged_targets(dest_norm, eff)
        sys.exit(10)

    dest_gid = fst_dest.st_gid
    can_chgrp = dest_gid in caller_gids
    has_setgid = bool(fst_dest.st_mode & stat.S_ISGID)
    old_umask = os.umask(0o027)
    try:
        if eff:
            profs_fd = _ensure_subdir(dest_fd, "profiles", has_setgid, dest_gid, can_chgrp)
            target_fd = _ensure_subdir(profs_fd, eff, has_setgid, dest_gid, can_chgrp)
            _atomic_install(target_fd, "records.json", rec_src, dest_gid, can_chgrp)
        else:
            _atomic_install(dest_fd, "records.json", rec_src, dest_gid, can_chgrp)
        _atomic_install(dest_fd, "active_profile.json", rt_src, dest_gid, can_chgrp)
    finally:
        os.umask(old_umask)
finally:
    for fd in (target_fd, profs_fd, dest_fd):
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
' "$PUB_JSON" "$PATIENT_DIR" "$tmp/records.json" "$DEST_DIR" "$tmp/active_profile.json" "$tmp/eff_profile"
DIRECT_RC=$?
set -e
EFF_PROFILE="$(cat "$tmp/eff_profile" 2>/dev/null || true)"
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
