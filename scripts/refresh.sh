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
SVC_USER="${MEDCARE_SERVICE_USER:-mcview}"
READER_GROUP="${MEDCARE_READER_GROUP:-}"
SYS_PY="/usr/bin/python3"
[[ -x "$SYS_PY" ]] || SYS_PY="python3"

PUBLISH_PY=$(cat <<'PYEOF'
import errno, grp, json, os, pwd, re, secrets, stat, sys

mode, dest_raw, rec_src, meta_src, svc_user, reader_group = sys.argv[1:7]
is_preflight = (mode == "preflight")
is_priv = (mode == "privileged")
meta = {"schema": rec_src, "profile": meta_src} if is_preflight else json.loads(open(meta_src, "r", encoding="utf-8").read())
eff = meta.get("profile") or ""
if eff and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", eff):
    sys.stderr.write(f"invalid effective profile slug: {eff}\n")
    sys.exit(2)

o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)
o_nonblock = getattr(os, "O_NONBLOCK", 0)
o_path = getattr(os, "O_PATH", 0)
euid = os.geteuid()
caller_gids = {os.getegid(), *os.getgroups()}

svc_user = (svc_user or "mcview").strip()
reader_group = (reader_group or "").strip()
try:
    svc_pw = pwd.getpwnam(svc_user)
    svc_gids = {svc_pw.pw_gid} | {g.gr_gid for g in grp.getgrall() if svc_user in g.gr_mem}
    svc_primary_gid = svc_pw.pw_gid
except KeyError:
    svc_pw = None
    svc_gids = set()
    svc_primary_gid = None

if reader_group:
    try:
        req_gid = grp.getgrnam(reader_group).gr_gid
    except KeyError:
        req_gid = None
    expected_gid = req_gid if (req_gid is not None and req_gid in svc_gids) else None
else:
    expected_gid = svc_primary_gid

priv_gid = expected_gid if expected_gid is not None else svc_primary_gid
if is_priv:
    if euid != 0:
        sys.stderr.write("privileged publish requires root (euid=0)\n")
        sys.exit(2)
    if svc_pw is None or priv_gid is None:
        sys.stderr.write(f"unknown service user {svc_user!r}; refusing root publish without reader group\n")
        sys.exit(2)

def _normalize_dest(raw: str) -> tuple[str, list[str]]:
    if not raw or "\x00" in raw:
        sys.stderr.write(f"invalid publish destination: {raw!r}\n")
        sys.exit(2)
    if raw.startswith("/"):
        trimmed = raw.rstrip("/") or "/"
        abs_p = trimmed
    else:
        trimmed = raw.rstrip("/")
        abs_p = os.path.join(os.getcwd(), trimmed)
    segs = [s for s in abs_p.split("/") if s and s != "."]
    if ".." in segs or len(segs) < 2:
        sys.stderr.write(f"refusing root, top-level, or traversal publish destination: {raw}\n")
        sys.exit(2)
    return "/" + "/".join(segs), segs

def _reject_posix_acl(fd: int, label: str, *, is_opath: bool = False) -> None:
    if not hasattr(os, "listxattr"):
        return
    target = f"/proc/self/fd/{fd}" if is_opath else fd
    try:
        attrs = set(os.listxattr(target))
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENODATA):
            return
        sys.stderr.write(f"failed checking extended attributes on {label}: {exc}\n")
        sys.exit(2)
    if "system.posix_acl_access" in attrs or "system.posix_acl_default" in attrs:
        sys.stderr.write(f"refusing POSIX ACL on publish path: {label}\n")
        sys.exit(2)

def _svc_can_search_dir(st: os.stat_result) -> bool:
    if svc_pw is None:
        return False
    if svc_pw.pw_uid == 0:
        return True
    if st.st_uid == svc_pw.pw_uid:
        return bool(st.st_mode & 0o100)
    if st.st_gid in svc_gids:
        return bool(st.st_mode & 0o010)
    return bool(st.st_mode & 0o001)

def _check_ancestor_access(fd: int, label: str, *, is_opath: bool = False) -> None:
    if svc_pw is None:
        return
    if not _svc_can_search_dir(os.fstat(fd)):
        sys.stderr.write(f"service user {svc_user!r} cannot traverse ancestor {label!r}\n")
        sys.exit(2)
    _reject_posix_acl(fd, label, is_opath=is_opath)

def _check_dir_safety(st: os.stat_result, label: str, fd: int | None = None, *, is_opath: bool = False) -> None:
    if not stat.S_ISDIR(st.st_mode):
        sys.stderr.write(f"refusing non-directory publish path: {label}\n")
        sys.exit(2)
    mode_bits = stat.S_IMODE(st.st_mode)
    if mode_bits not in (0o750, 0o2750):
        sys.stderr.write(f"refusing publish directory {label} with mode {oct(mode_bits)} (expected 0750 or 2750)\n")
        sys.exit(2)
    if fd is not None:
        _reject_posix_acl(fd, label, is_opath=is_opath)

def _check_target_regular_or_missing(parent_fd: int, target_name: str) -> None:
    try:
        tst = os.lstat(target_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except PermissionError:
        if not is_priv:
            return
        sys.stderr.write(f"permission denied inspecting target file: {target_name}\n")
        sys.exit(2)
    if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode):
        sys.stderr.write(f"refusing symlink or non-regular target file: {target_name}\n")
        sys.exit(2)

def _dir_direct_eligible(st: os.stat_result, label: str, fd: int | None = None) -> bool:
    _check_dir_safety(st, label, fd=fd)
    if expected_gid is None or st.st_uid != euid or st.st_gid != expected_gid:
        return False
    return (expected_gid in caller_gids) or bool(st.st_mode & stat.S_ISGID)

def _open_pinned_dest(raw: str) -> tuple[int, str]:
    norm, segs = _normalize_dest(raw)
    root_is_opath = bool(o_path)
    cur_fd = os.open("/", (o_path or os.O_RDONLY) | o_dir)
    try:
        _check_ancestor_access(cur_fd, "/", is_opath=root_is_opath)
        for idx, seg in enumerate(segs):
            is_leaf = (idx == len(segs) - 1)
            is_darwin_root_link = (sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc"))
            use_opath = (not is_leaf) and bool(o_path)
            base_open = os.O_RDONLY if is_leaf else (o_path or os.O_RDONLY)
            flags = base_open | o_dir | (0 if is_darwin_root_link else o_nofollow)
            try:
                nxt = os.open(seg, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not is_priv:
                    sys.exit(10)
                if not is_leaf:
                    sys.stderr.write(f"refusing privileged publish: missing ancestor {seg!r} of {raw}\n")
                    sys.exit(2)
                pst = os.fstat(cur_fd)
                if pst.st_uid != 0 or not ((pst.st_mode & 0o022) == 0 or bool(pst.st_mode & stat.S_ISVTX)):
                    sys.stderr.write(f"refusing privileged mkdir under untrusted or writable parent for {raw}\n")
                    sys.exit(2)
                _check_ancestor_access(cur_fd, os.path.dirname(norm), is_opath=bool(o_path))
                os.mkdir(seg, 0o750, dir_fd=cur_fd)
                nxt = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                nst = os.fstat(nxt)
                if not stat.S_ISDIR(nst.st_mode) or nst.st_uid != euid:
                    os.close(nxt)
                    sys.stderr.write(f"unexpected ownership on newly created publish directory: {seg}\n")
                    sys.exit(2)
                _reject_posix_acl(nxt, seg)
                os.fchown(nxt, 0, priv_gid)
                os.fchmod(nxt, 0o750)
                nst = os.fstat(nxt)
                if nst.st_uid != 0 or nst.st_gid != priv_gid or stat.S_IMODE(nst.st_mode) != 0o750:
                    os.close(nxt)
                    sys.stderr.write(f"unable to enforce root:{priv_gid} 0750 on newly created {seg}\n")
                    sys.exit(2)
            except PermissionError:
                if not is_priv:
                    if is_leaf:
                        probe_fd = -1
                        try:
                            if o_path:
                                probe_fd = os.open(seg, o_path | o_dir | o_nofollow, dir_fd=cur_fd)
                                pst_leaf = os.fstat(probe_fd)
                                _check_dir_safety(pst_leaf, raw, fd=probe_fd, is_opath=True)
                            else:
                                pst_leaf = os.lstat(seg, dir_fd=cur_fd)
                                _check_dir_safety(pst_leaf, raw)
                        except OSError as pexc:
                            if pexc.errno in (errno.ELOOP, errno.ENOTDIR):
                                sys.stderr.write(f"refusing symlink or non-directory publish destination: {raw}\n")
                                sys.exit(2)
                        finally:
                            if probe_fd >= 0:
                                os.close(probe_fd)
                    sys.exit(10)
                sys.stderr.write(f"permission denied opening publish destination: {raw}\n")
                sys.exit(2)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    sys.stderr.write(f"refusing symlink or non-directory component in publish destination: {raw}\n")
                    sys.exit(2)
                sys.stderr.write(f"failed opening publish destination {raw}: {exc}\n")
                sys.exit(2)
            if not is_leaf:
                _check_ancestor_access(nxt, seg, is_opath=use_opath)
            os.close(cur_fd)
            cur_fd = nxt
        out = cur_fd
        cur_fd = -1
        return out, norm
    finally:
        if cur_fd >= 0:
            try:
                os.close(cur_fd)
            except OSError:
                pass

def _read_routing_pinned(dir_fd: int) -> dict | None:
    try:
        rfd = os.open("active_profile.json", os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except PermissionError:
        if not is_priv:
            sys.exit(10)
        sys.stderr.write("permission denied reading active_profile.json\n")
        sys.exit(2)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            sys.stderr.write("refusing symlink or non-regular routing file: active_profile.json\n")
            sys.exit(2)
        sys.stderr.write(f"failed opening active_profile.json: {exc}\n")
        sys.exit(2)
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode):
            sys.stderr.write("refusing non-regular routing file: active_profile.json\n")
            sys.exit(2)
        chunks = []
        while True:
            buf = os.read(rfd, 65536)
            if not buf:
                break
            chunks.append(buf)
        raw = b"".join(chunks)
    finally:
        try:
            os.close(rfd)
        except OSError:
            pass
    try:
        rt = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"malformed active_profile.json: {exc}\n")
        sys.exit(2)
    if not isinstance(rt, dict) or rt.get("schema") != meta["schema"] or rt.get("mode") not in ("legacy", "profile"):
        sys.stderr.write("malformed active_profile.json: invalid schema or mode\n")
        sys.exit(2)
    return rt

def _inspect_subdir(parent_fd: int, name: str) -> tuple[int | None, bool]:
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, True
    except PermissionError:
        if not is_priv:
            return None, False
        sys.stderr.write(f"permission denied inspecting publish subdir: {name}\n")
        sys.exit(2)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        sys.stderr.write(f"refusing non-directory or symlink publish subdir: {name}\n")
        sys.exit(2)
    _check_dir_safety(st, name)
    eligible = True if is_priv else _dir_direct_eligible(st, name)
    try:
        fd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=parent_fd)
    except PermissionError:
        if not is_priv:
            if not o_path:
                return None, False
            try:
                pfd = os.open(name, o_path | o_dir | o_nofollow, dir_fd=parent_fd)
            except OSError as pexc:
                if pexc.errno in (errno.ELOOP, errno.ENOTDIR):
                    sys.stderr.write(f"refusing symlink or non-directory publish subdir: {name}\n")
                    sys.exit(2)
                sys.stderr.write(f"failed pinning publish subdir {name}: {pexc}\n")
                sys.exit(2)
            try:
                pfst = os.fstat(pfd)
                _check_dir_safety(pfst, name, fd=pfd, is_opath=True)
            except BaseException:
                os.close(pfd)
                raise
            return pfd, False
        sys.stderr.write(f"permission denied opening publish subdir: {name}\n")
        sys.exit(2)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            sys.stderr.write(f"refusing symlink or non-directory publish subdir: {name}\n")
            sys.exit(2)
        sys.stderr.write(f"failed opening publish subdir {name}: {exc}\n")
        sys.exit(2)
    fst = os.fstat(fd)
    _check_dir_safety(fst, name, fd=fd)
    if not is_priv:
        eligible = _dir_direct_eligible(fst, name, fd=fd) and eligible
    return fd, eligible

def _ensure_subdir(parent_fd: int, name: str, inherit_setgid: bool, target_gid: int, can_chgrp: bool) -> int:
    fd, eligible = _inspect_subdir(parent_fd, name)
    if fd is not None:
        if not eligible:
            os.close(fd)
            sys.exit(10)
        if is_priv:
            os.fchown(fd, 0, target_gid)
            os.fchmod(fd, 0o750)
            fst = os.fstat(fd)
            if fst.st_uid != 0 or fst.st_gid != target_gid or stat.S_IMODE(fst.st_mode) != 0o750:
                os.close(fd)
                raise PermissionError(f"unable to enforce root:{target_gid} 0750 on {name}")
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
        _reject_posix_acl(fd, name)
        if is_priv:
            os.fchown(fd, 0, target_gid)
            os.fchmod(fd, 0o750)
            fst = os.fstat(fd)
            if fst.st_uid != 0 or fst.st_gid != target_gid or stat.S_IMODE(fst.st_mode) != 0o750:
                raise PermissionError(f"unable to enforce root:{target_gid} 0750 on {name}")
            return fd
        if can_chgrp and fst.st_gid != target_gid:
            os.fchown(fd, -1, target_gid)
            fst = os.fstat(fd)
        want_mode = 0o2750 if (inherit_setgid and can_chgrp) else (0o750 if can_chgrp else None)
        if want_mode is not None and stat.S_IMODE(fst.st_mode) != want_mode:
            os.fchmod(fd, want_mode)
            fst = os.fstat(fd)
        if (
            fst.st_gid != target_gid
            or stat.S_IMODE(fst.st_mode) not in (0o750, 0o2750)
            or (not can_chgrp and not (fst.st_mode & stat.S_ISGID))
        ):
            raise PermissionError(f"unable to preserve group/mode on created subdir {name}")
        return fd
    except BaseException:
        os.close(fd)
        raise

def _atomic_install_bytes(parent_fd: int, target_name: str, data: bytes, target_gid: int, can_chgrp: bool) -> None:
    _check_target_regular_or_missing(parent_fd, target_name)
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
        _reject_posix_acl(tfd, tmp_name)
        fst = os.fstat(tfd)
        if is_priv:
            os.fchown(tfd, 0, target_gid)
            os.fchmod(tfd, 0o640)
            os.fsync(tfd)
            fst = os.fstat(tfd)
            if fst.st_uid != 0 or fst.st_gid != target_gid or stat.S_IMODE(fst.st_mode) != 0o640:
                raise PermissionError(f"unable to enforce root:{target_gid} 0640 on {target_name}")
        else:
            if can_chgrp and fst.st_gid != target_gid:
                os.fchown(tfd, -1, target_gid)
                fst = os.fstat(tfd)
            os.fchmod(tfd, 0o640)
            os.fsync(tfd)
            fst = os.fstat(tfd)
            if fst.st_gid != target_gid or stat.S_IMODE(fst.st_mode) != 0o640:
                raise PermissionError(f"unable to preserve group={target_gid} mode=0640 on {target_name}")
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

dest_fd = -1
profs_fd = -1
target_fd = -1
try:
    dest_fd, dest_norm = _open_pinned_dest(dest_raw)
    fst_dest = os.fstat(dest_fd)
    _check_dir_safety(fst_dest, dest_norm, fd=dest_fd)
    _check_target_regular_or_missing(dest_fd, "active_profile.json")
    _check_target_regular_or_missing(dest_fd, "records.json")
    if is_preflight:
        chk_p, _ = _inspect_subdir(dest_fd, "profiles")
        if chk_p is not None:
            try:
                if eff:
                    chk_t, _ = _inspect_subdir(chk_p, eff)
                    if chk_t is not None:
                        try:
                            _check_target_regular_or_missing(chk_t, "records.json")
                        finally:
                            os.close(chk_t)
            finally:
                os.close(chk_p)
        _read_routing_pinned(dest_fd)
        sys.exit(0)
    direct_ok = True if is_priv else _dir_direct_eligible(fst_dest, dest_norm, fd=dest_fd)

    # Pre-check existing targets and subdirs before reading/mutating so unsafe paths fail closed with exit 2.
    if eff:
        chk_p, p_ok = _inspect_subdir(dest_fd, "profiles")
        direct_ok = direct_ok and p_ok
        if chk_p is not None:
            try:
                chk_t, t_ok = _inspect_subdir(chk_p, eff)
                direct_ok = direct_ok and t_ok
                if chk_t is not None:
                    try:
                        _check_target_regular_or_missing(chk_t, "records.json")
                    finally:
                        os.close(chk_t)
            finally:
                os.close(chk_p)
    else:
        _check_target_regular_or_missing(dest_fd, "records.json")

    if not is_priv and not direct_ok:
        sys.exit(10)

    # Read routing file and publish using the EXACT SAME pinned dest_fd.
    old_rt = _read_routing_pinned(dest_fd)
    prev_profs = {}
    if old_rt and old_rt.get("mode") == "profile" and isinstance(old_rt.get("profiles"), dict):
        prev_profs = dict(old_rt["profiles"])
    if eff:
        prev_profs[eff] = {
            "commit": meta["commit"],
            "profile_root": meta.get("profile_root"),
            "workspace_id": meta.get("workspace_id"),
        }
    rt = {
        "schema": meta["schema"],
        "mode": "profile" if eff else "legacy",
        "default_profile": meta["default_profile"] if eff else None,
    }
    if eff:
        rt["profiles"] = prev_profs
    else:
        rt["commit"] = meta["commit"]
    rt_bytes = (json.dumps(rt) + "\n").encode("utf-8")
    rec_bytes = open(rec_src, "rb").read()

    if is_priv:
        os.fchown(dest_fd, 0, priv_gid)
        os.fchmod(dest_fd, 0o750)
        fst_after = os.fstat(dest_fd)
        if fst_after.st_uid != 0 or fst_after.st_gid != priv_gid or stat.S_IMODE(fst_after.st_mode) != 0o750:
            raise PermissionError(f"unable to enforce root:{priv_gid} 0750 on {dest_norm}")
        target_gid = priv_gid
        can_chgrp = True
        has_setgid = False
    else:
        target_gid = fst_dest.st_gid
        can_chgrp = target_gid in caller_gids
        has_setgid = bool(fst_dest.st_mode & stat.S_ISGID)

    old_umask = os.umask(0o027)
    try:
        if eff:
            profs_fd = _ensure_subdir(dest_fd, "profiles", has_setgid, target_gid, can_chgrp)
            target_fd = _ensure_subdir(profs_fd, eff, has_setgid, target_gid, can_chgrp)
            _atomic_install_bytes(target_fd, "records.json", rec_bytes, target_gid, can_chgrp)
        else:
            _atomic_install_bytes(dest_fd, "records.json", rec_bytes, target_gid, can_chgrp)
        _atomic_install_bytes(dest_fd, "active_profile.json", rt_bytes, target_gid, can_chgrp)
    finally:
        os.umask(old_umask)
finally:
    for fd in (target_fd, profs_fd, dest_fd):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
PYEOF
)

ROUTING_SCHEMA="$(PYTHONPATH="$ROOT/src" "$PY" -B -c 'from medcare_engine import profiles; print(profiles.VM_ROUTING_SCHEMA)')"
set +e
"$PY" -B -c "$PUBLISH_PY" "preflight" "$DEST_DIR" "$ROUTING_SCHEMA" "${MEDCARE_PROFILE:-}" "$SVC_USER" "$READER_GROUP"
PRE_RC=$?
set -e
if [[ $PRE_RC != 0 && $PRE_RC != 10 ]]; then
  exit "$PRE_RC"
fi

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
import json, re, sys
from pathlib import Path
from medcare_engine import profiles, sync
pub = json.loads(sys.argv[1])
repo_root = sync.patient_root(sys.argv[2])
snap = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
mf = profiles.load_manifest_from_git_tree(repo_root, pub["commit"], reject_untracked_disk_manifest=True)
eff = pub.get("profile") or ""
if eff and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", eff):
    sys.stderr.write(f"invalid effective profile slug: {eff}\n")
    sys.exit(2)
meta = {
    "schema": profiles.VM_ROUTING_SCHEMA,
    "commit": snap["commit"],
    "profile": eff,
    "default_profile": mf["default_profile"] if eff else None,
    "profile_root": snap.get("profile_root"),
    "workspace_id": snap.get("workspace_id"),
}
Path(sys.argv[4]).write_text(json.dumps(meta) + "\n", encoding="utf-8")
print(eff)
' "$PUB_JSON" "$PATIENT_DIR" "$tmp/records.json" "$tmp/publish_meta.json")"

set +e
"$PY" -B -c "$PUBLISH_PY" "direct" "$DEST_DIR" "$tmp/records.json" "$tmp/publish_meta.json" "$SVC_USER" "$READER_GROUP"
DIRECT_RC=$?
set -e
if [[ $DIRECT_RC == 10 ]]; then
  sudo -- "$SYS_PY" -I -c "$PUBLISH_PY" "privileged" "$DEST_DIR" "$tmp/records.json" "$tmp/publish_meta.json" "$SVC_USER" "$READER_GROUP"
elif [[ $DIRECT_RC != 0 ]]; then
  exit "$DIRECT_RC"
fi

DEST_PRINT="${DEST_DIR%/}"
[[ -n "$DEST_PRINT" ]] || DEST_PRINT="/"
if [[ -n "$EFF_PROFILE" ]]; then
  echo "Published to $DEST_PRINT/profiles/$EFF_PROFILE/records.json (profile=$EFF_PROFILE). Verify patient_files.commit on the client."
else
  echo "Published to $DEST_PRINT/records.json. Verify patient_files.commit on the client."
fi
