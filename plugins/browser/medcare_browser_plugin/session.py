"""Single-host isolated Docker session lifecycle & zero-write RDP/CDP healthcheck (`plugins/browser`).

Security invariants:
  - Pure `subprocess.run` list `argv` (`shell=False` everywhere)
  - CDP binds to `127.0.0.1` by default and NEVER permits wildcard `0.0.0.0` / `::`
  - Dedicated ICC-disabled Docker bridge network (`medcare-browser-isolated`, `enable_icc=false`)
    so sibling containers cannot cross-connect to another case's CDP proxy
  - Loopback-only default RDP credentials (`medcare` / `medcare`, 7 ASCII chars within TigerVNC VncAuth's
    8-char limit; refused on non-loopback `--rdp-bind`) with 6..8 char overrides via `MEDCARE_RDP_PASSWORD`,
    `--rdp-password-file`, existing `0600` `rdp-password` (`--reuse-password` retains legacy >8-char files),
    or `--random-password` (8 chars via `secrets.choice`), written via `O_CREAT | O_EXCL | O_NOFOLLOW` (`0600`),
    stripped from child Docker CLI env, and mounted read-only at `/run/medcare-browser/rdp-password`
  - Pinned `O_DIRECTORY | O_NOFOLLOW` directory descriptors held open across `docker run`,
    passing `MEDCARE_EXPECTED_MOUNTS` (`st_dev:st_ino` for all 4 mounts) verified inside
    `entrypoint.sh` BEFORE `Xvnc`, `xrdp`, or `google-chrome-stable` can touch any mount
  - `verify_bound_case_session` reconciles BOTH `9223/tcp` (CDP) and `3389/tcp` (RDP)
    published bindings against `session.json` and returns container-derived endpoints
  - Host caller UID/GID passed into container (`HOST_UID`/`HOST_GID`) so bind-mounted `0700`
    case directories NEVER change ownership on non-1000 hosts
"""
from __future__ import annotations

import contextlib, datetime, errno, fcntl, hashlib, ipaddress, json, os, re, secrets, shutil, socket, stat, subprocess, sys, time
from pathlib import Path
from medcare_engine import profiles, sync, viewer
from medcare_engine.viewer import ENGINE_ROOT
from . import cdp

SESSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
BUILD_ARG_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]{0,5}[mMgG]$")
SCREEN_RES_RE = re.compile(r"^[0-9]{3,4}x[0-9]{3,4}$")
RDP_PASSWORD_RE = re.compile(r"^[!-~]{6,8}$")
LEGACY_RDP_PASSWORD_RE = re.compile(r"^[!-~]{6,128}$")
ASCII_SECRET_RE = RDP_PASSWORD_RE
RDP_RANDOM_PASSWORD_LENGTH = 8
RDP_RANDOM_CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!#$%&*+-=@_^~"

DEFAULT_IMAGE = "medcare/browser-session:latest"
ISOLATED_NETWORK_NAME = "medcare-browser-isolated"
DEFAULT_RDP_USERNAME = "medcare"
DEFAULT_RDP_PASSWORD = "medcare"
DEFAULT_RDP_BIND = "127.0.0.1"
DEFAULT_CDP_BIND = "127.0.0.1"
DEFAULT_RDP_PORT = 13389
DEFAULT_CDP_PORT = 19222
CONTAINER_RUNTIME_STATUS_PATH = Path("/run/medcare/runtime-status.json")
ALLOWED_PASSWORD_SOURCES = frozenset({
    "default",
    "env:MEDCARE_RDP_PASSWORD",
    "password_file",
    "existing_password_file",
    "random_generated",
})

# MS-RDPBCGR 2.2.1.1 Client X.224 Connection Request PDU (TPKT v3, len=19, CR=0xE0, RDP_NEG_REQ SSL|HYBRID)
X224_CONNECTION_REQUEST = b"\x03\x00\x00\x13\x0e\xe0\x00\x00\x00\x01\x00\x01\x00\x08\x00\x03\x00\x00\x00"


def validate_session_id(session: str) -> str:
    s = (session or "").strip()
    if not SESSION_ID_RE.fullmatch(s):
        raise ValueError(f"invalid session id {session!r}; must match {SESSION_ID_RE.pattern}")
    return s


def validate_port(port: int, label: str = "port") -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError(f"{label} must be an integer in 1024..65535 (got {port!r})")
    return port


def validate_cdp_bind(bind_addr: str, *, allow_nonloopback_cdp: bool = False) -> str:
    raw = (bind_addr or "").strip().strip("[]")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError(f"invalid --cdp-bind IP address: {bind_addr!r}") from exc
    if ip.is_unspecified:
        raise PermissionError(
            f"wildcard --cdp-bind {raw!r} is forbidden; CDP must never bind to 0.0.0.0 or :: for medical session privacy"
        )
    if not ip.is_loopback and not allow_nonloopback_cdp:
        raise PermissionError(
            f"non-loopback --cdp-bind {raw!r} refused by default; use 127.0.0.1 so only local MedCare Agent can attach"
        )
    return str(ip)


def validate_rdp_bind(bind_addr: str) -> str:
    raw = (bind_addr or "").strip().strip("[]")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError(f"invalid --rdp-bind IP address: {bind_addr!r}") from exc
    if ip.is_multicast:
        raise ValueError(f"multicast --rdp-bind {raw!r} forbidden")
    return str(ip)


def is_loopback_rdp_bind(bind_addr: str) -> bool:
    eff = validate_rdp_bind(bind_addr)
    return ipaddress.ip_address(eff).is_loopback


def _enforce_nonloopback_password_policy(rdp_bind: str, effective_password: str) -> None:
    eff = validate_rdp_bind(rdp_bind)
    if not ipaddress.ip_address(eff).is_loopback and effective_password == DEFAULT_RDP_PASSWORD:
        raise PermissionError(
            f"public default RDP preset {DEFAULT_RDP_PASSWORD!r} is forbidden on non-loopback --rdp-bind {eff!r}; "
            "supply a non-default 6..8 character credential via --rdp-password-file, MEDCARE_RDP_PASSWORD, or --random-password"
        )


def _format_host_port(host_ip: str, port: int) -> str:
    clean = (host_ip or "").strip().strip("[]")
    fmt_host = f"[{clean}]" if ":" in clean else clean
    return f"{fmt_host}:{int(port)}"


def _derive_probe_host(bind_ip: str) -> str:
    """Derive probe target preserving exact IPv4 vs IPv6 address family (`0.0.0.0`->`127.0.0.1`, `::`->`::1`)."""
    raw = (bind_ip or "").strip().strip("[]")
    if not raw or raw == "0.0.0.0":
        return "127.0.0.1"
    ip = ipaddress.ip_address(raw)
    if ip.is_unspecified:
        return "::1" if ip.version == 6 else "127.0.0.1"
    return str(ip)


def format_cdp_url_from_bind(cdp_bind: str, cdp_port: int) -> str:
    return f"http://{_format_host_port(cdp_bind, cdp_port)}"


def validate_proxy_url(proxy: str) -> str:
    raw = (proxy or "").strip()
    if not raw:
        return ""
    if any(ord(c) <= 32 or ord(c) == 127 for c in raw) or "," in raw or ";" in raw:
        raise ValueError("proxy URL must be a single proxy without whitespace, commas, or control characters")
    import urllib.parse
    sp = urllib.parse.urlsplit(raw)
    if sp.scheme != "http":
        raise ValueError(
            f"unsupported proxy scheme {sp.scheme!r}; only 'http://host:port' is supported so connection-time IP filtering remains enforced"
        )
    if sp.username or sp.password or "@" in sp.netloc:
        raise PermissionError("proxy URL must not embed credentials on command line")
    if (sp.path and sp.path != "/") or sp.query or sp.fragment:
        raise ValueError("proxy URL must not include path, query, or fragment")
    if not sp.hostname or not sp.port or not (1 <= int(sp.port) <= 65535):
        raise ValueError("proxy URL must specify host:port")
    p_host = sp.hostname.strip().lower().rstrip(".")
    if p_host in cdp.METADATA_HOSTNAMES or p_host.endswith(".internal"):
        raise PermissionError(f"proxy host {p_host!r} blocked by SSRF policy")
    p_ip = cdp._parse_ip_any_form(p_host)
    if p_ip is not None and cdp._is_unconditionally_forbidden_ip(p_ip):
        raise PermissionError(f"proxy IP {p_host!r} blocked by SSRF policy")
    if cdp._is_loopback_host(p_host) and int(sp.port) in (3389, 5900, 9222, 9223, 9224):
        raise PermissionError(f"proxy port {sp.port} conflicts with reserved browser container ports")
    return f"http://{_format_host_port(p_host, int(sp.port))}"


def _effective_browser_ugid() -> tuple[int, int]:
    uid = os.getuid()
    gid = os.getgid()
    if uid <= 0 or gid <= 0:
        return 1000, 1000
    return uid, gid


def _resolve_fd_canonical_path(fd: int, fallback: Path) -> Path:
    if sys.platform.startswith("linux"):
        proc_link = f"/proc/self/fd/{fd}"
        if os.path.exists(proc_link):
            resolved = Path(os.readlink(proc_link))
            st_fd = os.fstat(fd)
            st_path = os.lstat(resolved)
            if stat.S_ISLNK(st_path.st_mode) or (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                raise ValueError(f"pinned descriptor path replaced or symlinked during setup: {resolved}")
            return resolved
    elif sys.platform == "darwin":
        f_getpath = getattr(fcntl, "F_GETPATH", 50)
        raw = fcntl.fcntl(fd, f_getpath, bytes(1024))
        resolved = Path(raw.split(b"\x00", 1)[0].decode("utf-8"))
        st_fd = os.fstat(fd)
        st_path = os.lstat(resolved)
        if stat.S_ISLNK(st_path.st_mode) or (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            raise ValueError(f"pinned descriptor path replaced or symlinked during setup: {resolved}")
        return resolved
    st_fd = os.fstat(fd)
    st_fb = os.lstat(fallback)
    if stat.S_ISLNK(st_fb.st_mode) or (st_fd.st_dev, st_fd.st_ino) != (st_fb.st_dev, st_fb.st_ino):
        raise ValueError(f"pinned descriptor identity mismatch at {fallback}")
    return fallback


def _assert_owned_dir_stat(st: os.stat_result, label: Path | str, *, is_leaf: bool = False) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"non-directory component in path: {label}")
    my_uid = os.geteuid()
    if is_leaf:
        if my_uid != 0 and st.st_uid != my_uid:
            raise PermissionError(f"case directory ownership mismatch (uid={st.st_uid} != {my_uid}): {label}")
        if st.st_mode & 0o022:
            raise PermissionError(f"group/world-writable case directory forbidden: {label}")
    else:
        if st.st_uid not in (my_uid, 0):
            raise PermissionError(f"foreign directory ownership forbidden (uid={st.st_uid} != {my_uid}): {label}")
        if (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
            raise PermissionError(f"world-writable directory forbidden: {label}")


@contextlib.contextmanager
def open_pinned_case_dir(raw_path: str | Path, *, create: bool = False):
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        raise ValueError(f"invalid patient case path: {raw_path!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    cand = p.resolve(strict=False)
    if cand == Path("/") or any(cand == Path(sp) or cand.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")):
        raise ValueError(f"unsafe system directory forbidden: {cand}")
    if cand.is_relative_to(ENGINE_ROOT):
        raise ValueError("patient case workspace must reside outside the medcare engine repository")

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(p.anchor, os.O_RDONLY | o_dir)
    cur_path = Path(p.anchor)
    parts_tail = p.parts[1:]
    try:
        for idx, part in enumerate(parts_tail):
            is_last = idx == len(parts_tail) - 1
            next_label = cur_path / part
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc") and next_label.is_symlink():
                res_root = next_label.resolve(strict=True)
                nfd = os.open(str(res_root), os.O_RDONLY | o_dir | o_nofollow)
                os.close(cur_fd)
                cur_fd = nfd
                cur_path = res_root
                continue
            try:
                nfd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                try:
                    nfd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError(f"symlink or non-directory forbidden in path: {next_label}") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {next_label}") from exc
                raise
            if create and is_last:
                os.fchmod(nfd, 0o700)
            _assert_owned_dir_stat(os.fstat(nfd), next_label, is_leaf=is_last)
            os.close(cur_fd)
            cur_fd = nfd
            cur_path = next_label

        canon = _resolve_fd_canonical_path(cur_fd, cur_path)
        if canon.is_relative_to(ENGINE_ROOT):
            raise ValueError("patient case workspace must reside outside the medcare engine repository")
        yield canon, cur_fd
    finally:
        os.close(cur_fd)


def walk_subdir_nofollow(
    root_fd: int,
    root_path: Path,
    parts: list[str] | tuple[str, ...],
    *,
    create: bool = False,
    mode: int = 0o700,
    enforce_private_leaf: bool = False,
) -> tuple[Path, int]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(root_fd)
    cur = root_path
    try:
        for idx, seg in enumerate(parts):
            is_last = idx == len(parts) - 1
            if not seg or seg in (".", "..") or "/" in seg or "\\" in seg:
                raise ValueError(f"unsafe relative segment {seg!r}")
            cur = cur / seg
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(seg, mode, dir_fd=dfd)
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {cur}") from exc
                raise
            if enforce_private_leaf and is_last:
                os.fchmod(nfd, mode)
            _assert_owned_dir_stat(os.fstat(nfd), cur, is_leaf=is_last)
            os.close(dfd)
            dfd = nfd
        canon_cur = _resolve_fd_canonical_path(dfd, cur)
        return canon_cur, dfd
    except BaseException:
        os.close(dfd)
        raise


def atomic_write_secret_at_fd(dir_fd: int, filename: str, payload: bytes, *, mode: int = 0o600) -> None:
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise ValueError(f"invalid filename: {filename!r}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"symlink or non-regular file forbidden: {filename}")
    except FileNotFoundError:
        pass
    tmp_name = f".{filename}.new.{os.getpid()}.{secrets.token_hex(6)}"
    old_umask = os.umask(0o077)
    tfd = -1
    try:
        tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dir_fd)
        os.fchmod(tfd, mode)
        mv = memoryview(payload)
        while mv:
            mv = mv[os.write(tfd, mv):]
        os.fsync(tfd)
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    except BaseException:
        if tfd >= 0:
            os.close(tfd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise
    finally:
        os.umask(old_umask)


def read_regular_at_fd(dir_fd: int, filename: str, *, max_bytes: int = 1_048_576) -> bytes | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        ffd = os.open(filename, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden: {filename}") from exc
        raise
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular file forbidden: {filename}")
        if os.geteuid() != 0 and st.st_uid != os.geteuid():
            raise PermissionError(f"foreign file ownership forbidden: {filename}")
        if st.st_size > max_bytes:
            raise ValueError(f"file exceeds size cap: {filename}")
        chunks: list[bytes] = []
        rem = st.st_size
        while rem > 0:
            b = os.read(ffd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        return b"".join(chunks)
    finally:
        os.close(ffd)


def _rmtree_at_fd_nofollow(parent_fd: int, name: str, label: Path) -> None:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    dfd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=parent_fd)
    try:
        with os.scandir(dfd) as it:
            entries = list(it)
        for ent in entries:
            if ent.is_dir(follow_symlinks=False):
                _rmtree_at_fd_nofollow(dfd, ent.name, label / ent.name)
            else:
                os.unlink(ent.name, dir_fd=dfd)
    finally:
        os.close(dfd)
    os.rmdir(name, dir_fd=parent_fd)


def resolve_case_layout(case_dir: str | Path, *, profile: str | None = None, create: bool = False) -> dict:
    with open_pinned_case_dir(case_dir, create=create) as (canon_root, root_fd):
        eff_prof, prof_dir = profiles.resolve_profile(canon_root, profiles.effective_selector(profile))
        st_dir = profiles.default_state_dir(canon_root, eff_prof, prof_dir)
        prof_rel = [] if prof_dir == canon_root else list(prof_dir.relative_to(canon_root).parts)
        st_rel = list(st_dir.relative_to(canon_root).parts)
        prof_p, prof_fd = walk_subdir_nofollow(root_fd, canon_root, prof_rel, create=create, mode=0o700)
        try:
            inbox_p, inbox_fd = walk_subdir_nofollow(prof_fd, prof_p, ["inbox"], create=create, mode=0o700, enforce_private_leaf=create)
            os.close(inbox_fd)
            raw_p, raw_fd = walk_subdir_nofollow(prof_fd, prof_p, ["raw"], create=create, mode=0o700, enforce_private_leaf=create)
            os.close(raw_fd)
        finally:
            os.close(prof_fd)
        st_p, st_fd = walk_subdir_nofollow(root_fd, canon_root, st_rel, create=create, mode=0o700, enforce_private_leaf=create)
        os.close(st_fd)
    case_sha256 = hashlib.sha256(str(prof_p).encode("utf-8")).hexdigest()
    return {
        "case_root": canon_root,
        "profile": eff_prof,
        "profile_dir": prof_p,
        "state_dir": st_p,
        "inbox_dir": inbox_p,
        "raw_dir": raw_p,
        "case_id": case_sha256[:10],
        "case_sha256": case_sha256,
    }


def format_expected_mounts_env(expected_ids: dict[str, tuple[int, int]]) -> str:
    prof_d, prof_i = expected_ids["browser_profile"]
    inb_d, inb_i = expected_ids["inbox"]
    raw_d, raw_i = expected_ids["raw"]
    pw_d, pw_i = expected_ids["pass_file"]
    return f"profile:{prof_d}:{prof_i},inbox:{inb_d}:{inb_i},raw:{raw_d}:{raw_i},rdp_pass:{pw_d}:{pw_i}"


@contextlib.contextmanager
def _pinned_session_mounts(
    case_dir: str | Path,
    sess: str,
    *,
    profile: str | None = None,
    rdp_bind: str = DEFAULT_RDP_BIND,
    reuse_password: bool = False,
    random_password: bool = False,
    rdp_password: str = "",
    rdp_password_file: str | Path | None = None,
):
    """Hold all directory & secret FDs open across `docker run` and emit exact `(st_dev, st_ino)` identities."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    opened_fds: list[int] = []
    try:
        with open_pinned_case_dir(case_dir, create=True) as (canon_root, root_fd):
            eff_prof, prof_dir_rel = profiles.resolve_profile(canon_root, profiles.effective_selector(profile))
            st_dir_rel = profiles.default_state_dir(canon_root, eff_prof, prof_dir_rel)
            prof_parts = [] if prof_dir_rel == canon_root else list(prof_dir_rel.relative_to(canon_root).parts)
            st_parts = list(st_dir_rel.relative_to(canon_root).parts)

            case_prof_p, case_prof_fd = walk_subdir_nofollow(root_fd, canon_root, prof_parts, create=True, mode=0o700)
            opened_fds.append(case_prof_fd)

            inbox_p, inbox_fd = walk_subdir_nofollow(
                case_prof_fd, case_prof_p, ["inbox"], create=True, mode=0o700, enforce_private_leaf=True
            )
            opened_fds.append(inbox_fd)

            raw_p, raw_fd = walk_subdir_nofollow(
                case_prof_fd, case_prof_p, ["raw"], create=True, mode=0o700, enforce_private_leaf=True
            )
            opened_fds.append(raw_fd)

            st_p, st_fd = walk_subdir_nofollow(
                root_fd, canon_root, st_parts, create=True, mode=0o700, enforce_private_leaf=True
            )
            opened_fds.append(st_fd)

            bprof_p, bprof_fd = walk_subdir_nofollow(
                st_fd, st_p, ["browser-profile", sess], create=True, mode=0o700, enforce_private_leaf=True
            )
            opened_fds.append(bprof_fd)

            sess_p, sess_fd = walk_subdir_nofollow(
                st_fd, st_p, ["browser-sessions", sess], create=True, mode=0o700, enforce_private_leaf=True
            )
            opened_fds.append(sess_fd)

            _scrub_profile_crash_marker_at_fd(bprof_fd)
            _, pw_source, is_default_creds = _ensure_rdp_password_file(
                sess_fd,
                sess_p,
                rdp_bind=rdp_bind,
                reuse_password=reuse_password,
                random_password=random_password,
                rdp_password=rdp_password,
                rdp_password_file=rdp_password_file,
            )

            pass_fd = os.open("rdp-password", os.O_RDONLY | o_nofollow, dir_fd=sess_fd)
            opened_fds.append(pass_fd)
            pst = os.fstat(pass_fd)
            if not stat.S_ISREG(pst.st_mode) or stat.S_IMODE(pst.st_mode) not in (0o600, 0o400):
                raise PermissionError("rdp-password must be a regular 0600/0400 file")

            def _snapshot_identities() -> dict[str, tuple[Path, tuple[int, int]]]:
                cur_pst = os.fstat(pass_fd)
                return {
                    "case_prof": (_resolve_fd_canonical_path(case_prof_fd, case_prof_p), (os.fstat(case_prof_fd).st_dev, os.fstat(case_prof_fd).st_ino)),
                    "inbox": (_resolve_fd_canonical_path(inbox_fd, inbox_p), (os.fstat(inbox_fd).st_dev, os.fstat(inbox_fd).st_ino)),
                    "raw": (_resolve_fd_canonical_path(raw_fd, raw_p), (os.fstat(raw_fd).st_dev, os.fstat(raw_fd).st_ino)),
                    "state": (_resolve_fd_canonical_path(st_fd, st_p), (os.fstat(st_fd).st_dev, os.fstat(st_fd).st_ino)),
                    "browser_profile": (_resolve_fd_canonical_path(bprof_fd, bprof_p), (os.fstat(bprof_fd).st_dev, os.fstat(bprof_fd).st_ino)),
                    "pass_file": (_resolve_fd_canonical_path(pass_fd, sess_p / "rdp-password"), (cur_pst.st_dev, cur_pst.st_ino)),
                }

            snap = _snapshot_identities()
            exp_ids = {k: v[1] for k, v in snap.items()}
            case_sha256 = hashlib.sha256(str(snap["case_prof"][0]).encode("utf-8")).hexdigest()
            bprof_sha256 = hashlib.sha256(str(snap["browser_profile"][0]).encode("utf-8")).hexdigest()
            yield {
                "profile": eff_prof,
                "case_prof_dir": snap["case_prof"][0],
                "inbox_dir": snap["inbox"][0],
                "raw_dir": snap["raw"][0],
                "state_dir": snap["state"][0],
                "browser_profile_dir": snap["browser_profile"][0],
                "pass_file": snap["pass_file"][0],
                "rdp_password_source": pw_source,
                "rdp_default_credentials": is_default_creds,
                "sess_fd": sess_fd,
                "case_id": case_sha256[:10],
                "case_sha256": case_sha256,
                "browser_profile_sha256": bprof_sha256,
                "expected_mounts_env": format_expected_mounts_env(exp_ids),
                "reverify": _snapshot_identities,
                "expected_ids": exp_ids,
            }
    finally:
        for fd in reversed(opened_fds):
            with contextlib.suppress(OSError):
                os.close(fd)


def resolve_active_workspace_case_dir(explicit_profile: str | None = None) -> tuple[Path, str | None]:
    pat_raw = os.environ.get("MEDCARE_PATIENT_DIR", "").strip()
    if pat_raw:
        with open_pinned_case_dir(pat_raw, create=False) as (canon, _):
            root = sync.patient_root(canon)
            return root, profiles.effective_selector(explicit_profile)
    st = viewer.home()
    if st.name == "state":
        return st.parent, explicit_profile
    if st.parent.name == "profiles" and st.parent.parent.name == "state":
        return st.parent.parent.parent, explicit_profile or st.name
    return st.parent, explicit_profile


def container_name_for(case_id: str, session: str) -> str:
    return f"medcare-browser-{case_id}-{session}"


def _sanitized_docker_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("MEDCARE_RDP_PASSWORD", None)
    return env


def _run_docker(
    cmd: list[str],
    *,
    timeout: int | float = 15,
    text: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=text,
        timeout=timeout,
        check=False,
        env=_sanitized_docker_env(),
    )


def _require_docker_binary(docker_bin: str = "docker") -> str:
    resolved = shutil.which(docker_bin) if "/" not in docker_bin else (docker_bin if os.access(docker_bin, os.X_OK) else None)
    if not resolved:
        raise RuntimeError(
            f"Docker CLI ({docker_bin!r}) is not installed or not in PATH. "
            "Install Docker Engine to run isolated headed-browser sessions, or connect to an existing local CDP endpoint."
        )
    return resolved


def _ensure_isolated_docker_network(docker: str, network_name: str = ISOLATED_NETWORK_NAME) -> str:
    insp = _run_docker([docker, "network", "inspect", network_name], timeout=15)
    if insp.returncode == 0:
        arr = json.loads(insp.stdout or "[]")
        if not isinstance(arr, list) or not arr:
            raise RuntimeError(f"docker network inspect {network_name} returned empty payload")
        opts = (arr[0].get("Options") or {}) if isinstance(arr[0], dict) else {}
        if str(opts.get("com.docker.network.bridge.enable_icc", "")).lower() != "false":
            raise PermissionError(
                f"existing Docker network {network_name!r} does not disable inter-container communication "
                "(com.docker.network.bridge.enable_icc=false required)"
            )
        return network_name

    create_proc = _run_docker(
        [
            docker,
            "network",
            "create",
            "--driver", "bridge",
            "--opt", "com.docker.network.bridge.enable_icc=false",
            "--label", "medcare.plugin=browser",
            network_name,
        ],
        timeout=20,
    )
    if create_proc.returncode != 0:
        insp2 = _run_docker([docker, "network", "inspect", network_name], timeout=10)
        if insp2.returncode == 0:
            arr2 = json.loads(insp2.stdout or "[]")
            opts2 = (arr2[0].get("Options") or {}) if (isinstance(arr2, list) and arr2) else {}
            if str(opts2.get("com.docker.network.bridge.enable_icc", "")).lower() == "false":
                return network_name
        err = (create_proc.stderr or create_proc.stdout or "").strip()[-300:]
        raise RuntimeError(f"failed to create isolated Docker network {network_name}: {err}")
    return network_name


def generate_random_rdp_password() -> str:
    return "".join(secrets.choice(RDP_RANDOM_CHARSET) for _ in range(RDP_RANDOM_PASSWORD_LENGTH))


def validate_rdp_password(raw_pw: str, *, label: str = "RDP password") -> str:
    pw = (raw_pw or "").strip("\r\n")
    if not RDP_PASSWORD_RE.fullmatch(pw):
        raise ValueError(
            f"invalid {label}; must be 6..8 printable ASCII non-whitespace characters "
            "(TigerVNC VncAuth honors at most 8 characters)"
        )
    return pw


def read_password_file_nofollow(raw_path: str | Path) -> str:
    p = Path(str(raw_path)).expanduser()
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), os.O_RDONLY | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden for --rdp-password-file: {p}") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"--rdp-password-file must be a regular file: {p}")
        if (st.st_mode & 0o077) != 0:
            raise PermissionError(f"--rdp-password-file must not be group/world accessible (expected 0600 or 0400): {p}")
        if st.st_size == 0 or st.st_size > 512:
            raise ValueError(f"--rdp-password-file size invalid (must be 1..512 bytes): {p}")
        raw = os.read(fd, 513)
    finally:
        os.close(fd)
    try:
        decoded = raw.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("--rdp-password-file must contain printable ASCII characters") from None
    return validate_rdp_password(decoded, label="--rdp-password-file")


def format_rdp_login_hint(
    rdp_endpoint: str,
    *,
    password_source: str,
    default_credentials: bool,
    rdp_password_file: str | Path | None = None,
) -> str:
    if default_credentials:
        return (
            f"Connect via Microsoft Remote Desktop to {rdp_endpoint} "
            f"— default login: {DEFAULT_RDP_USERNAME} / {DEFAULT_RDP_PASSWORD}"
        )
    loc = f" (stored in 0600 file {rdp_password_file})" if rdp_password_file else ""
    return (
        f"Connect via Microsoft Remote Desktop to {rdp_endpoint} "
        f"— username: {DEFAULT_RDP_USERNAME}, password source: {password_source}{loc}"
    )


def _ensure_rdp_password_file(
    sess_fd: int,
    sess_dir: Path,
    *,
    rdp_bind: str = DEFAULT_RDP_BIND,
    reuse_password: bool = False,
    random_password: bool = False,
    rdp_password: str = "",
    rdp_password_file: str | Path | None = None,
) -> tuple[Path, str, bool]:
    eff_rdp_bind = validate_rdp_bind(rdp_bind)
    pw_path = sess_dir / "rdp-password"
    if random_password and (rdp_password or (rdp_password_file is not None and str(rdp_password_file).strip())):
        raise ValueError("--random-password cannot be combined with custom RDP password overrides")

    if random_password:
        fresh_secret = generate_random_rdp_password()
        _enforce_nonloopback_password_policy(eff_rdp_bind, fresh_secret)
        atomic_write_secret_at_fd(sess_fd, "rdp-password", (fresh_secret + "\n").encode("ascii"), mode=0o600)
        del fresh_secret
        return pw_path, "random_generated", False

    if rdp_password_file is not None and str(rdp_password_file).strip():
        custom_pw = read_password_file_nofollow(rdp_password_file)
        _enforce_nonloopback_password_policy(eff_rdp_bind, custom_pw)
        atomic_write_secret_at_fd(sess_fd, "rdp-password", (custom_pw + "\n").encode("ascii"), mode=0o600)
        del custom_pw
        return pw_path, "password_file", False

    env_or_explicit = rdp_password if rdp_password else os.environ.get("MEDCARE_RDP_PASSWORD", "")
    if env_or_explicit:
        clean_pw = validate_rdp_password(env_or_explicit, label="MEDCARE_RDP_PASSWORD")
        _enforce_nonloopback_password_policy(eff_rdp_bind, clean_pw)
        atomic_write_secret_at_fd(sess_fd, "rdp-password", (clean_pw + "\n").encode("ascii"), mode=0o600)
        del clean_pw
        return pw_path, "env:MEDCARE_RDP_PASSWORD", False

    existing = read_regular_at_fd(sess_fd, "rdp-password", max_bytes=512)
    if existing is not None:
        st = os.stat("rdp-password", dir_fd=sess_fd, follow_symlinks=False)
        if stat.S_IMODE(st.st_mode) in (0o600, 0o400):
            try:
                decoded = existing.decode("ascii").strip("\r\n")
            except UnicodeDecodeError:
                decoded = ""
            if RDP_PASSWORD_RE.fullmatch(decoded):
                is_def = decoded == DEFAULT_RDP_PASSWORD
                _enforce_nonloopback_password_policy(eff_rdp_bind, decoded)
                return pw_path, ("default" if is_def else "existing_password_file"), is_def
            if LEGACY_RDP_PASSWORD_RE.fullmatch(decoded):
                if reuse_password:
                    is_def = decoded == DEFAULT_RDP_PASSWORD
                    _enforce_nonloopback_password_policy(eff_rdp_bind, decoded)
                    return pw_path, ("default" if is_def else "existing_password_file"), is_def
                raise ValueError(
                    "existing rdp-password exceeds 8-character TigerVNC VncAuth limit; "
                    "pass --reuse-password to retain legacy file or supply a 6..8 character password"
                )
        raise PermissionError("existing rdp-password file has invalid mode or contents")

    _enforce_nonloopback_password_policy(eff_rdp_bind, DEFAULT_RDP_PASSWORD)
    atomic_write_secret_at_fd(sess_fd, "rdp-password", (DEFAULT_RDP_PASSWORD + "\n").encode("ascii"), mode=0o600)
    return pw_path, "default", True


def _scrub_profile_crash_marker_at_fd(prof_fd: int) -> None:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(lock_name, dir_fd=prof_fd)
    try:
        def_fd = os.open("Default", os.O_RDONLY | o_dir | o_nofollow, dir_fd=prof_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("symlink or non-directory forbidden at browser-profile/Default") from exc
        raise
    try:
        raw = read_regular_at_fd(def_fd, "Preferences", max_bytes=8 * 1024 * 1024)
        if raw is None:
            return
        try:
            prefs = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        if not isinstance(prefs, dict):
            return
        p_sec = prefs.get("profile")
        if isinstance(p_sec, dict) and p_sec.get("exit_type") == "Crashed":
            p_sec["exit_type"] = "Normal"
            p_sec["exited_cleanly"] = True
            atomic_write_secret_at_fd(def_fd, "Preferences", json.dumps(prefs, ensure_ascii=False).encode("utf-8"), mode=0o600)
    finally:
        os.close(def_fd)


def _scrub_profile_crash_marker(profile_dir: Path) -> None:
    if not profile_dir.exists() or profile_dir.is_symlink():
        return
    with open_pinned_case_dir(profile_dir, create=False) as (_, prof_fd):
        _scrub_profile_crash_marker_at_fd(prof_fd)


def probe_rdp_x224(host: str, port: int, *, timeout: float = 5.0) -> dict:
    validate_port(port, "rdp_port")
    clean_host = (host or "").strip()
    if not clean_host:
        raise ValueError("rdp_host must be non-empty")
    t0 = time.monotonic()
    try:
        with socket.create_connection((clean_host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(X224_CONNECTION_REQUEST)
            hdr = bytearray()
            while len(hdr) < 4:
                chunk = sock.recv(4 - len(hdr))
                if not chunk:
                    return {"ok": False, "host": clean_host, "port": port, "error": "EOF reading TPKT header"}
                hdr.extend(chunk)
            if hdr[0] != 0x03 or hdr[1] != 0x00:
                return {"ok": False, "host": clean_host, "port": port, "error": f"invalid TPKT version header: {bytes(hdr).hex()}"}
            pkt_len = int.from_bytes(hdr[2:4], "big")
            if not (11 <= pkt_len <= 256):
                return {"ok": False, "host": clean_host, "port": port, "error": f"unexpected X.224 packet length: {pkt_len}"}
            body = bytearray()
            rem = pkt_len - 4
            while len(body) < rem:
                chunk = sock.recv(rem - len(body))
                if not chunk:
                    return {"ok": False, "host": clean_host, "port": port, "error": "EOF reading X.224 TPDU"}
                body.extend(chunk)
            tpdu_code = body[1] & 0xF0
            if tpdu_code != 0xD0:
                return {"ok": False, "host": clean_host, "port": port, "error": f"expected X.224 CC (0xD0), got 0x{tpdu_code:02x}"}
            neg_type = body[7] if len(body) >= 15 else None
            if neg_type == 0x03:
                fail_code = int.from_bytes(body[11:15], "little")
                return {"ok": False, "host": clean_host, "port": port, "error": f"RDP_NEG_FAILURE code=0x{fail_code:08x}"}
            selected_proto = int.from_bytes(body[11:15], "little") if (neg_type == 0x02 and len(body) >= 15) else 0
    except OSError as exc:
        return {"ok": False, "host": clean_host, "port": port, "error": str(exc)}

    return {
        "ok": True,
        "host": clean_host,
        "port": port,
        "protocol": "MS-RDPBCGR-X.224",
        "selected_security_protocol": selected_proto,
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def probe_cdp_headed(cdp_url: str, *, timeout: float = 5.0) -> dict:
    base_url, cdp_host, cdp_port = cdp.validate_cdp_endpoint(cdp_url)
    cdp_scheme = "https" if base_url.startswith("https://") else "http"
    t0 = time.monotonic()
    try:
        ver = cdp.cdp_http_json(base_url, "/json/version", method="GET", timeout=timeout)
    except Exception as exc:
        return {"ok": False, "url": base_url, "error": str(exc)}
    if not isinstance(ver, dict):
        return {"ok": False, "url": base_url, "error": "non-JSON /json/version response"}

    browser_str = str(ver.get("Browser") or "")
    ua_str = str(ver.get("User-Agent") or "")
    ws_url = str(ver.get("webSocketDebuggerUrl") or "")
    proto_ver = str(ver.get("Protocol-Version") or "")

    if not browser_str or not ws_url.startswith(("ws://", "wss://")):
        return {"ok": False, "url": base_url, "error": "missing Browser or webSocketDebuggerUrl in /json/version"}
    try:
        cdp.verify_ws_bound_to_cdp(ws_url, cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port)
    except Exception as exc:
        return {"ok": False, "url": base_url, "error": str(exc)}
    if "HeadlessChrome" in browser_str or "HeadlessChrome" in ua_str:
        return {"ok": False, "url": base_url, "headed": False, "error": "HeadlessChrome detected; headed desktop Chrome required"}

    return {
        "ok": True,
        "url": base_url,
        "headed": True,
        "browser": browser_str,
        "protocol_version": proto_ver,
        "ws_debugger_url_present": True,
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def probe_session(
    rdp_host: str = "127.0.0.1",
    rdp_port: int = DEFAULT_RDP_PORT,
    cdp_url: str = f"http://127.0.0.1:{DEFAULT_CDP_PORT}",
    *,
    timeout: float = 5.0,
) -> dict:
    rdp_res = probe_rdp_x224(rdp_host, rdp_port, timeout=timeout)
    cdp_res = probe_cdp_headed(cdp_url, timeout=timeout)
    return {
        "ok": bool(rdp_res.get("ok") and cdp_res.get("ok")),
        "rdp": rdp_res,
        "cdp": cdp_res,
    }


def build_image(
    *,
    image: str = DEFAULT_IMAGE,
    build_args: dict[str, str] | None = None,
    no_cache: bool = False,
    docker_bin: str = "docker",
    timeout: int = 1800,
) -> dict:
    if not IMAGE_TAG_RE.fullmatch(image or ""):
        raise ValueError(f"invalid container image tag: {image!r}")
    docker = _require_docker_binary(docker_bin)
    image_dir = Path(__file__).resolve().parent.parent / "image"
    if not (image_dir / "Dockerfile").is_file():
        raise FileNotFoundError(f"missing Dockerfile under {image_dir}")

    cmd = [docker, "build", "-t", image]
    if no_cache:
        cmd.append("--no-cache")
    for k, v in sorted((build_args or {}).items()):
        if not BUILD_ARG_KEY_RE.fullmatch(k):
            raise ValueError(f"invalid --build-arg key: {k!r}")
        if any(ord(c) < 32 or ord(c) == 127 for c in str(v)):
            raise ValueError(f"invalid control characters in --build-arg {k}")
        cmd.extend(["--build-arg", f"{k}={v}"])
    cmd.append(str(image_dir))

    proc = _run_docker(cmd, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise RuntimeError(f"docker build failed (exit {proc.returncode}): {tail}")
    return {"ok": True, "image": image, "context_dir": str(image_dir)}


def _inspect_container(docker: str, cname: str) -> dict | None:
    proc = _run_docker([docker, "inspect", cname], timeout=15)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        err_low = err.lower()
        cname_low = cname.lower()
        if f"no such object: {cname_low}" in err_low or f"no such container: {cname_low}" in err_low:
            return None
        raise RuntimeError(f"docker inspect {cname} failed: {err[:300]}")
    arr = json.loads(proc.stdout or "[]")
    return arr[0] if isinstance(arr, list) and arr else None


def _graceful_flush_root_chrome(docker: str, cname: str) -> None:
    b_uid, b_gid = _effective_browser_ugid()
    flush_py = (
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "def roots():\n"
        "  out = []\n"
        "  for p in Path('/proc').iterdir():\n"
        "    if not p.name.isdigit(): continue\n"
        "    try:\n"
        "      raw = (p / 'cmdline').read_bytes()\n"
        "    except OSError:\n"
        "      continue\n"
        "    if b'chrome' in raw and b'--type=' not in raw and b'cdp_proxy' not in raw:\n"
        "      out.append(int(p.name))\n"
        "  return out\n"
        "pids = roots()\n"
        "for pid in pids:\n"
        "  try: os.kill(pid, signal.SIGTERM)\n"
        "  except OSError: pass\n"
        "deadline = time.monotonic() + 8.0\n"
        "while time.monotonic() < deadline and roots():\n"
        "  time.sleep(0.2)\n"
    )
    _run_docker([docker, "exec", "--user", f"{b_uid}:{b_gid}", cname, "python3", "-c", flush_py], timeout=12)


def build_docker_run_argv(
    *,
    docker_bin: str,
    container_name: str,
    network_name: str,
    image: str,
    case_id: str,
    case_sha256: str,
    browser_profile_sha256: str,
    session: str,
    rdp_bind: str,
    rdp_port: int,
    cdp_bind: str,
    cdp_port: int,
    profile_dir: Path,
    inbox_dir: Path,
    raw_dir: Path,
    pass_file: Path,
    expected_mounts_env: str,
    host_uid: int,
    host_gid: int,
    url: str,
    ephemeral: bool,
    proxy: str = "",
    allow_private_network: bool = False,
    cpus: str = "2.0",
    memory: str = "4g",
    shm_size: str = "2g",
    screen_res: str = "1920x1080",
    rdp_password_source: str = "default",
) -> list[str]:
    src_label = rdp_password_source if rdp_password_source in ALLOWED_PASSWORD_SOURCES else "password_file"
    cmd = [
        docker_bin,
        "run",
        "-d",
        "--name", container_name,
        "--network", network_name,
        "--label", "medcare.plugin=browser",
        "--label", f"medcare.case_id={case_id}",
        "--label", f"medcare.case_sha256={case_sha256}",
        "--label", f"medcare.profile_sha256={browser_profile_sha256}",
        "--label", f"medcare.session={session}",
        "--label", f"medcare.rdp_port={rdp_port}",
        "--label", f"medcare.cdp_port={cdp_port}",
        "--label", f"medcare.ephemeral={'true' if ephemeral else 'false'}",
        "--shm-size", shm_size,
        "--cpus", str(cpus),
        "--memory", memory,
        "--cap-add", "SYS_ADMIN",
        "-p", f"{_format_host_port(rdp_bind, rdp_port)}:3389",
        "-p", f"{_format_host_port(cdp_bind, cdp_port)}:9223",
        "-v", f"{profile_dir}:/data/profile:rw",
        "-v", f"{inbox_dir}:/data/inbox:rw",
        "-v", f"{raw_dir}:/data/raw:rw",
        "-v", f"{pass_file}:/run/medcare-browser/rdp-password:ro",
        "-e", "RDP_PASS_FILE=/run/medcare-browser/rdp-password",
        "-e", f"MEDCARE_RDP_PASSWORD_SOURCE={src_label}",
        "-e", f"MEDCARE_RDP_BIND={rdp_bind}",
        "-e", f"MEDCARE_EXPECTED_MOUNTS={expected_mounts_env}",
        "-e", f"HOST_UID={host_uid}",
        "-e", f"HOST_GID={host_gid}",
        "-e", f"SCREEN_RES={screen_res}",
        "-e", f"INITIAL_URL={url}",
    ]
    if allow_private_network:
        cmd.extend(["-e", "MEDCARE_ALLOW_PRIVATE_NET=1"])
    if proxy:
        cmd.extend(["-e", f"BROWSER_PROXY={proxy}"])
    cmd.append(image)
    return cmd


def _verify_container_mounts_against_pinned(ins: dict, pinned: dict) -> None:
    post_snap = pinned["reverify"]()
    for k, (_, cur_id) in post_snap.items():
        if cur_id != pinned["expected_ids"][k]:
            raise RuntimeError(f"TOCTOU mount source changed during container launch: {k}")

    mounts = ins.get("Mounts")
    if isinstance(mounts, list) and mounts:
        by_dest = {str(m.get("Destination") or ""): str(m.get("Source") or "") for m in mounts if isinstance(m, dict)}
        expected_map = {
            "/data/profile": str(pinned["browser_profile_dir"]),
            "/data/inbox": str(pinned["inbox_dir"]),
            "/data/raw": str(pinned["raw_dir"]),
            "/run/medcare-browser/rdp-password": str(pinned["pass_file"]),
        }
        for dst, exp_src in expected_map.items():
            got_src = by_dest.get(dst, "")
            if got_src != exp_src:
                raise RuntimeError(f"container mount mismatch for {dst}: got {got_src!r}, expected {exp_src!r}")


def start_session(
    case_dir: str | Path,
    *,
    session: str = "default",
    url: str = "https://portal.example.org",
    rdp_bind: str = DEFAULT_RDP_BIND,
    rdp_port: int = DEFAULT_RDP_PORT,
    cdp_bind: str = DEFAULT_CDP_BIND,
    cdp_port: int = DEFAULT_CDP_PORT,
    ephemeral: bool = False,
    proxy: str = "",
    image: str = DEFAULT_IMAGE,
    cpus: float | str = 2.0,
    memory: str = "4g",
    shm_size: str = "2g",
    screen_res: str = "1920x1080",
    reuse_password: bool = False,
    random_password: bool = False,
    rdp_password: str = "",
    rdp_password_file: str | Path | None = None,
    recreate: bool = False,
    profile: str | None = None,
    allow_nonloopback_cdp: bool = False,
    allow_private_network: bool = False,
    ready_timeout: float = 30.0,
    docker_bin: str = "docker",
) -> dict:
    sess = validate_session_id(session)
    validate_port(rdp_port, "rdp_port")
    validate_port(cdp_port, "cdp_port")
    if rdp_port == cdp_port:
        raise ValueError("rdp_port and cdp_port must be distinct")
    eff_cdp_bind = validate_cdp_bind(cdp_bind, allow_nonloopback_cdp=allow_nonloopback_cdp)
    eff_rdp_bind = validate_rdp_bind(rdp_bind)
    eff_proxy = validate_proxy_url(proxy)
    if not IMAGE_TAG_RE.fullmatch(image or ""):
        raise ValueError(f"invalid image tag: {image!r}")
    if not MEMORY_LIMIT_RE.fullmatch(memory or ""):
        raise ValueError(f"invalid --memory limit {memory!r} (e.g. 4g, 2048m)")
    if not MEMORY_LIMIT_RE.fullmatch(shm_size or ""):
        raise ValueError(f"invalid --shm-size {shm_size!r} (e.g. 2g)")
    if not SCREEN_RES_RE.fullmatch(screen_res or ""):
        raise ValueError(f"invalid --screen-res {screen_res!r} (e.g. 1920x1080)")
    cpus_val = float(cpus)
    if cpus_val <= 0 or cpus_val > 64:
        raise ValueError(f"invalid --cpus {cpus!r}")

    cdp_url = format_cdp_url_from_bind(eff_cdp_bind, cdp_port)
    if url != "about:blank":
        cdp.validate_navigation_url(url, cdp_url=cdp_url, resolve_dns=False, allow_private_network=allow_private_network)

    if random_password and (rdp_password or (rdp_password_file is not None and str(rdp_password_file).strip())):
        raise ValueError("--random-password cannot be combined with custom RDP password overrides")
    if rdp_password_file is not None and str(rdp_password_file).strip():
        _enforce_nonloopback_password_policy(eff_rdp_bind, read_password_file_nofollow(rdp_password_file))
    else:
        preflight_pw = rdp_password if rdp_password else os.environ.get("MEDCARE_RDP_PASSWORD", "")
        if preflight_pw:
            _enforce_nonloopback_password_policy(
                eff_rdp_bind, validate_rdp_password(preflight_pw, label="MEDCARE_RDP_PASSWORD")
            )

    pre_layout = resolve_case_layout(case_dir, profile=profile, create=True)
    if not random_password and not (rdp_password_file is not None and str(rdp_password_file).strip()) and not (rdp_password or os.environ.get("MEDCARE_RDP_PASSWORD", "")):
        cand_existing = pre_layout["state_dir"] / "browser-sessions" / sess / "rdp-password"
        if not cand_existing.exists() and not is_loopback_rdp_bind(eff_rdp_bind):
            _enforce_nonloopback_password_policy(eff_rdp_bind, DEFAULT_RDP_PASSWORD)

    docker = _require_docker_binary(docker_bin)
    net_name = _ensure_isolated_docker_network(docker)
    cname = container_name_for(pre_layout["case_id"], sess)

    existing = _inspect_container(docker, cname)
    if existing is not None:
        state_obj = existing.get("State") or {}
        is_running = bool(state_obj.get("Running"))
        if is_running and not recreate:
            raise RuntimeError(
                f"browser session {sess!r} is already running in container {cname}; pass --recreate or run `medcare portal stop` first"
            )
        stop_session(case_dir, session=sess, ephemeral=False, profile=profile, docker_bin=docker)

    host_uid, host_gid = _effective_browser_ugid()
    with _pinned_session_mounts(
        case_dir,
        sess,
        profile=profile,
        rdp_bind=eff_rdp_bind,
        reuse_password=reuse_password,
        random_password=random_password,
        rdp_password=rdp_password,
        rdp_password_file=rdp_password_file,
    ) as pinned:
        if pinned["case_id"] != pre_layout["case_id"]:
            raise RuntimeError("case workspace identity changed before container launch")
        argv = build_docker_run_argv(
            docker_bin=docker,
            container_name=cname,
            network_name=net_name,
            image=image,
            case_id=pinned["case_id"],
            case_sha256=pinned["case_sha256"],
            browser_profile_sha256=pinned["browser_profile_sha256"],
            session=sess,
            rdp_bind=eff_rdp_bind,
            rdp_port=rdp_port,
            cdp_bind=eff_cdp_bind,
            cdp_port=cdp_port,
            profile_dir=pinned["browser_profile_dir"],
            inbox_dir=pinned["inbox_dir"],
            raw_dir=pinned["raw_dir"],
            pass_file=pinned["pass_file"],
            expected_mounts_env=pinned["expected_mounts_env"],
            host_uid=host_uid,
            host_gid=host_gid,
            url=url,
            ephemeral=ephemeral,
            proxy=eff_proxy,
            allow_private_network=allow_private_network,
            cpus=f"{cpus_val:g}",
            memory=memory,
            shm_size=shm_size,
            screen_res=screen_res,
            rdp_password_source=pinned["rdp_password_source"],
        )

        proc = _run_docker(argv, timeout=30)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"docker run failed for {cname} (exit {proc.returncode}): {err}")
        container_id = (proc.stdout or "").strip()[:64]

        ins_initial = _inspect_container(docker, cname)
        if ins_initial is None:
            raise RuntimeError(f"container {cname} vanished immediately after docker run")
        try:
            _verify_container_mounts_against_pinned(ins_initial, pinned)
        except BaseException:
            _run_docker([docker, "kill", cname], timeout=10, text=False)
            _run_docker([docker, "rm", cname], timeout=10, text=False)
            raise

        rdp_probe_host = _derive_probe_host(eff_rdp_bind)
        deadline = time.monotonic() + max(1.0, ready_timeout)
        last_probe: dict = {}
        ready = False
        while time.monotonic() < deadline:
            ins = _inspect_container(docker, cname)
            if ins is not None and not (ins.get("State") or {}).get("Running"):
                break
            last_probe = probe_session(rdp_probe_host, rdp_port, cdp_url, timeout=1.5)
            if last_probe.get("ok"):
                ready = True
                break
            time.sleep(0.35)

        if not ready:
            _run_docker([docker, "stop", "-t", "5", cname], timeout=15, text=False)
            _run_docker([docker, "rm", cname], timeout=15, text=False)
            if ephemeral:
                with open_pinned_case_dir(pinned["state_dir"], create=False) as (st_p2, st_fd2):
                    _, bp_fd = walk_subdir_nofollow(st_fd2, st_p2, ["browser-profile"], create=True, mode=0o700)
                    try:
                        _rmtree_at_fd_nofollow(bp_fd, sess, st_p2 / "browser-profile" / sess)
                    finally:
                        os.close(bp_fd)
            raise RuntimeError(f"browser session {cname} failed readiness probe (fail-closed): {last_probe}")

        rdp_ep_str = _format_host_port(eff_rdp_bind, rdp_port)
        login_hint = format_rdp_login_hint(
            rdp_ep_str,
            password_source=pinned["rdp_password_source"],
            default_credentials=pinned["rdp_default_credentials"],
            rdp_password_file=pinned["pass_file"],
        )
        meta = {
            "schema": "medcare.browser_session.v1",
            "session": sess,
            "container_name": cname,
            "container_id": container_id,
            "network": net_name,
            "image": image,
            "case_id": pinned["case_id"],
            "case_sha256": pinned["case_sha256"],
            "browser_profile_sha256": pinned["browser_profile_sha256"],
            "case_dir": str(pinned["case_prof_dir"]),
            "profile": pinned["profile"],
            "inbox_dir": str(pinned["inbox_dir"]),
            "raw_dir": str(pinned["raw_dir"]),
            "profile_dir": str(pinned["browser_profile_dir"]),
            "rdp_bind": eff_rdp_bind,
            "rdp_port": rdp_port,
            "rdp_endpoint": rdp_ep_str,
            "rdp_username": DEFAULT_RDP_USERNAME,
            "rdp_password_source": pinned["rdp_password_source"],
            "rdp_default_credentials": bool(pinned["rdp_default_credentials"]),
            "rdp_login_hint": login_hint,
            "rdp_password_file": str(pinned["pass_file"]),
            "cdp_bind": eff_cdp_bind,
            "cdp_port": cdp_port,
            "cdp_url": cdp_url,
            "initial_url": url,
            "ephemeral": bool(ephemeral),
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "probe": last_probe,
        }
        atomic_write_secret_at_fd(
            pinned["sess_fd"], "session.json", (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600
        )

    return {"ok": True, "status": "RUNNING", **meta}


def _reconcile_inspected_ports(cname: str, ins: dict, meta: dict) -> tuple[str, int, str]:
    """Verify BOTH `9223/tcp` (CDP) and `3389/tcp` (RDP) in `docker inspect` against `session.json` and derive endpoints."""
    labels = (ins.get("Config") or {}).get("Labels") or {}
    ports_map = (ins.get("NetworkSettings") or {}).get("Ports") or {}

    try:
        meta_cdp_bind = validate_cdp_bind(str(meta.get("cdp_bind") or ""), allow_nonloopback_cdp=True)
        meta_cdp_port = validate_port(int(meta.get("cdp_port") or 0), "cdp_port")
        meta_cdp_url, _, _ = cdp.validate_cdp_endpoint(str(meta.get("cdp_url") or ""), allow_nonloopback_cdp=True)
        meta_rdp_bind = validate_rdp_bind(str(meta.get("rdp_bind") or ""))
        meta_rdp_port = validate_port(int(meta.get("rdp_port") or 0), "rdp_port")
    except (ValueError, TypeError, PermissionError) as exc:
        raise PermissionError(f"invalid persisted endpoint metadata in session.json for {cname}: {exc}") from exc

    if str(labels.get("medcare.cdp_port") or "") != str(meta_cdp_port):
        raise PermissionError(f"container {cname} medcare.cdp_port label mismatch")
    if str(labels.get("medcare.rdp_port") or "") != str(meta_rdp_port):
        raise PermissionError(f"container {cname} medcare.rdp_port label mismatch")

    cdp_raw = ports_map.get("9223/tcp") or []
    cdp_pairs: set[tuple[str, int]] = set()
    for b in cdp_raw:
        if isinstance(b, dict) and b.get("HostPort"):
            cdp_pairs.add((validate_cdp_bind(str(b.get("HostIp") or ""), allow_nonloopback_cdp=True), validate_port(int(b["HostPort"]), "cdp_port")))
    if cdp_pairs != {(meta_cdp_bind, meta_cdp_port)}:
        raise PermissionError(
            f"container {cname} published 9223/tcp bindings {sorted(cdp_pairs)} != persisted {(meta_cdp_bind, meta_cdp_port)}"
        )
    inspected_cdp_bind, inspected_cdp_port = next(iter(cdp_pairs))
    derived_cdp_url = format_cdp_url_from_bind(inspected_cdp_bind, inspected_cdp_port)
    if meta_cdp_url != derived_cdp_url:
        raise PermissionError(
            f"persisted cdp_url {meta_cdp_url!r} disagrees with inspected 9223/tcp binding {derived_cdp_url!r}"
        )

    rdp_raw = ports_map.get("3389/tcp") or []
    rdp_pairs: set[tuple[str, int]] = set()
    for b in rdp_raw:
        if isinstance(b, dict) and b.get("HostPort"):
            rdp_pairs.add((validate_rdp_bind(str(b.get("HostIp") or "")), validate_port(int(b["HostPort"]), "rdp_port")))
    if not rdp_pairs:
        raise PermissionError(f"container {cname} has no published 3389/tcp RDP binding")
    if (meta_rdp_bind, meta_rdp_port) not in rdp_pairs:
        raise PermissionError(
            f"container {cname} published 3389/tcp bindings {sorted(rdp_pairs)} missing persisted {(meta_rdp_bind, meta_rdp_port)}"
        )
    if any(p != meta_rdp_port for _, p in rdp_pairs):
        raise PermissionError(f"container {cname} has conflicting 3389/tcp host ports: {sorted(rdp_pairs)}")
    if meta_rdp_bind not in ("0.0.0.0", "::") and rdp_pairs != {(meta_rdp_bind, meta_rdp_port)}:
        raise PermissionError(f"container {cname} has unexpected extra 3389/tcp host IP bindings: {sorted(rdp_pairs)}")
    if meta.get("rdp_endpoint") and str(meta["rdp_endpoint"]) != _format_host_port(meta_rdp_bind, meta_rdp_port):
        raise PermissionError(f"persisted rdp_endpoint {meta.get('rdp_endpoint')!r} disagrees with 3389/tcp binding")

    derived_rdp_host = _derive_probe_host(meta_rdp_bind)
    derived_rdp_port = meta_rdp_port
    return derived_rdp_host, derived_rdp_port, derived_cdp_url


def _read_in_container_browser_status(status_path: Path = CONTAINER_RUNTIME_STATUS_PATH) -> dict | None:
    """Read root-owned `/run/medcare/runtime-status.json` when executing inside the unified all-in-one container."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(status_path), os.O_RDONLY | o_nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o022) or st.st_size > 262144:
            return None
        if st.st_uid not in (0, os.geteuid()):
            return None
        raw = os.read(fd, 262144)
    finally:
        os.close(fd)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("schema") != "medcare.container_runtime.v1":
        return None
    return obj


def verify_bound_case_session(
    case_dir: str | Path,
    *,
    session: str = "default",
    profile: str | None = None,
    expected_cdp_url: str = "",
    expected_rdp_host: str = "",
    expected_rdp_port: int = 0,
    docker_bin: str = "docker",
) -> dict:
    """Strictly verify that a running browser session container is cryptographically bound to `case_dir`."""
    sess = validate_session_id(session)
    layout = resolve_case_layout(case_dir, profile=profile, create=False)
    expected_bprof = layout["state_dir"] / "browser-profile" / sess
    expected_bprof_sha = hashlib.sha256(str(expected_bprof).encode("utf-8")).hexdigest()

    rt_status = _read_in_container_browser_status()
    if rt_status is not None and sess == "default":
        b_svc = (rt_status.get("services") or {}).get("rdp_browser") or {}
        if (
            b_svc.get("enabled")
            and rt_status.get("state") == "READY"
            and rt_status.get("bound_case_sha256") == layout["case_sha256"]
            and rt_status.get("bound_case_dir") == str(layout["profile_dir"])
        ):
            in_cdp_url = str(b_svc.get("cdp_url") or "http://127.0.0.1:9223")
            in_rdp_host = "127.0.0.1"
            in_rdp_port = int(b_svc.get("rdp_port") or 3389)
            cdp.validate_cdp_endpoint(in_cdp_url)
            if expected_cdp_url:
                req_base, _, _ = cdp.validate_cdp_endpoint(expected_cdp_url, allow_nonloopback_cdp=True)
                if req_base != in_cdp_url:
                    raise PermissionError(
                        f"requested cdp_url {req_base!r} does not match active case bound session {in_cdp_url!r}"
                    )
            if expected_rdp_port and int(expected_rdp_port) != in_rdp_port:
                raise PermissionError(f"requested rdp_port {expected_rdp_port} != active case bound rdp_port {in_rdp_port}")
            if expected_rdp_host and expected_rdp_host.strip().strip("[]") != in_rdp_host:
                raise PermissionError(f"requested rdp_host {expected_rdp_host!r} != active case bound rdp_host {in_rdp_host!r}")
            return {
                "session": sess,
                "container_name": "in-container",
                "case_dir": layout["profile_dir"],
                "profile": layout["profile"],
                "rdp_host": in_rdp_host,
                "rdp_port": in_rdp_port,
                "cdp_url": in_cdp_url,
                "meta": {"mode": "in_container", "case_sha256": layout["case_sha256"]},
            }

    try:
        with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
            _, sfd = walk_subdir_nofollow(st_fd, st_p, ["browser-sessions", sess], create=False)
            try:
                raw_m = read_regular_at_fd(sfd, "session.json")
            finally:
                os.close(sfd)
    except FileNotFoundError as exc:
        raise PermissionError(
            f"no bound browser session {sess!r} exists for active case workspace ({layout['profile_dir']}); "
            "refusing fallback to shared default ports"
        ) from exc

    if not raw_m:
        raise PermissionError(f"missing session.json binding for browser session {sess!r} in {layout['state_dir']}")
    try:
        meta = json.loads(raw_m.decode("utf-8"))
    except Exception as exc:
        raise PermissionError(f"corrupt session.json binding for browser session {sess!r}") from exc
    if not isinstance(meta, dict):
        raise PermissionError(f"invalid session.json payload for browser session {sess!r}")

    cname = container_name_for(layout["case_id"], sess)
    if (
        meta.get("session") != sess
        or meta.get("container_name") != cname
        or meta.get("case_sha256") != layout["case_sha256"]
        or meta.get("case_dir") != str(layout["profile_dir"])
        or meta.get("profile") != layout["profile"]
        or meta.get("profile_dir") != str(expected_bprof)
    ):
        raise PermissionError(f"session.json binding mismatch for case {layout['profile_dir']} / session {sess!r}")

    docker = _require_docker_binary(docker_bin)
    ins = _inspect_container(docker, cname)
    if ins is None or not (ins.get("State") or {}).get("Running"):
        raise PermissionError(f"bound browser container {cname} is not running for active case workspace")

    labels = (ins.get("Config") or {}).get("Labels") or {}
    if (
        labels.get("medcare.plugin") != "browser"
        or labels.get("medcare.case_id") != layout["case_id"]
        or labels.get("medcare.case_sha256") != layout["case_sha256"]
        or labels.get("medcare.profile_sha256") != expected_bprof_sha
        or labels.get("medcare.session") != sess
    ):
        raise PermissionError(f"running container {cname} labels do not match active case/profile/session binding")

    mounts = ins.get("Mounts")
    if not isinstance(mounts, list):
        raise PermissionError(f"running container {cname} missing Mounts metadata")
    by_dest = {str(m.get("Destination") or ""): str(m.get("Source") or "") for m in mounts if isinstance(m, dict)}
    for dst, exp_src in (
        ("/data/profile", str(expected_bprof)),
        ("/data/inbox", str(layout["inbox_dir"])),
        ("/data/raw", str(layout["raw_dir"])),
    ):
        if by_dest.get(dst) != exp_src:
            raise PermissionError(f"running container {cname} mount {dst} ({by_dest.get(dst)!r}) != active case {exp_src!r}")

    derived_rdp_host, derived_rdp_port, derived_cdp_url = _reconcile_inspected_ports(cname, ins, meta)

    if expected_cdp_url:
        req_base, _, _ = cdp.validate_cdp_endpoint(expected_cdp_url, allow_nonloopback_cdp=True)
        if req_base != derived_cdp_url:
            raise PermissionError(
                f"requested cdp_url {req_base!r} does not match active case bound session {derived_cdp_url!r}"
            )
    if expected_rdp_port and int(expected_rdp_port) != derived_rdp_port:
        raise PermissionError(f"requested rdp_port {expected_rdp_port} != active case bound rdp_port {derived_rdp_port}")
    if expected_rdp_host and expected_rdp_host.strip().strip("[]") != derived_rdp_host:
        raise PermissionError(f"requested rdp_host {expected_rdp_host!r} != active case bound rdp_host {derived_rdp_host!r}")

    return {
        "session": sess,
        "container_name": cname,
        "case_dir": layout["profile_dir"],
        "profile": layout["profile"],
        "rdp_host": derived_rdp_host,
        "rdp_port": derived_rdp_port,
        "cdp_url": derived_cdp_url,
        "meta": meta,
    }


def stop_session(
    case_dir: str | Path,
    *,
    session: str = "default",
    ephemeral: bool = False,
    profile: str | None = None,
    docker_bin: str = "docker",
) -> dict:
    sess = validate_session_id(session)
    layout = resolve_case_layout(case_dir, profile=profile, create=False)
    cname = container_name_for(layout["case_id"], sess)

    recorded_ephemeral = False
    with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
        try:
            _, sess_fd = walk_subdir_nofollow(st_fd, st_p, ["browser-sessions", sess], create=False)
        except FileNotFoundError:
            sess_fd = None
        if sess_fd is not None:
            try:
                raw_meta = read_regular_at_fd(sess_fd, "session.json")
                if raw_meta:
                    with contextlib.suppress(Exception):
                        recorded_ephemeral = bool(json.loads(raw_meta.decode("utf-8")).get("ephemeral"))
            finally:
                os.close(sess_fd)

    eff_ephemeral = bool(ephemeral or recorded_ephemeral)
    container_stopped = False
    resolved_docker = shutil.which(docker_bin) if "/" not in docker_bin else (docker_bin if os.access(docker_bin, os.X_OK) else None)
    if resolved_docker:
        ins = _inspect_container(resolved_docker, cname)
        if ins is not None:
            if (ins.get("State") or {}).get("Running"):
                _graceful_flush_root_chrome(resolved_docker, cname)
                stop_proc = _run_docker([resolved_docker, "stop", "-t", "15", cname], timeout=25)
                if stop_proc.returncode != 0:
                    raise RuntimeError(f"docker stop failed for {cname}: {(stop_proc.stderr or '').strip()[:300]}")
            rm_proc = _run_docker([resolved_docker, "rm", cname], timeout=15)
            rm_err = (rm_proc.stderr or "").lower()
            if rm_proc.returncode != 0 and f"no such container: {cname.lower()}" not in rm_err and f"no such object: {cname.lower()}" not in rm_err:
                raise RuntimeError(f"docker rm failed for {cname}: {(rm_proc.stderr or '').strip()[:300]}")
            container_stopped = True

    prof_dir = layout["state_dir"] / "browser-profile" / sess
    wiped = False
    if eff_ephemeral:
        with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
            for sub_parent in ("browser-profile", "browser-sessions"):
                try:
                    _, p_fd = walk_subdir_nofollow(st_fd, st_p, [sub_parent], create=False)
                except FileNotFoundError:
                    continue
                try:
                    _rmtree_at_fd_nofollow(p_fd, sess, st_p / sub_parent / sess)
                finally:
                    os.close(p_fd)
        wiped = True
    else:
        _scrub_profile_crash_marker(prof_dir)

    return {
        "ok": True,
        "status": "STOPPED",
        "session": sess,
        "container_name": cname,
        "container_removed": container_stopped,
        "ephemeral_wiped": wiped,
    }


def status_sessions(
    case_dir: str | Path | None = None,
    *,
    session: str | None = None,
    profile: str | None = None,
    docker_bin: str = "docker",
) -> dict:
    sess_filter = validate_session_id(session) if session else None
    layout = resolve_case_layout(case_dir, profile=profile, create=False) if case_dir else None

    containers_by_name: dict[str, dict] = {}
    resolved_docker = shutil.which(docker_bin) if "/" not in docker_bin else (docker_bin if os.access(docker_bin, os.X_OK) else None)
    docker_available = bool(resolved_docker)
    if resolved_docker:
        ps_cmd = [resolved_docker, "ps", "-a", "--filter", "label=medcare.plugin=browser"]
        if layout is not None:
            ps_cmd.extend(["--filter", f"label=medcare.case_sha256={layout['case_sha256']}"])
        if sess_filter:
            ps_cmd.extend(["--filter", f"label=medcare.session={sess_filter}"])
        ps_cmd.extend(["--format", "{{json .}}"])
        proc = _run_docker(ps_cmd, timeout=15)
        if proc.returncode == 0:
            for ln in (proc.stdout or "").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                with contextlib.suppress(Exception):
                    row = json.loads(ln)
                    cname = str(row.get("Names") or "").strip()
                    if cname:
                        containers_by_name[cname] = {
                            "container_name": cname,
                            "container_id": str(row.get("ID") or ""),
                            "image": str(row.get("Image") or ""),
                            "state": str(row.get("State") or ""),
                            "status": str(row.get("Status") or ""),
                            "ports": str(row.get("Ports") or ""),
                        }

    sessions_out: list[dict] = []
    seen_containers: set[str] = set()
    if layout is not None and (layout["state_dir"] / "browser-sessions").exists():
        with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
            try:
                bs_p, bs_fd = walk_subdir_nofollow(st_fd, st_p, ["browser-sessions"], create=False)
            except FileNotFoundError:
                bs_fd = None
            if bs_fd is not None:
                try:
                    with os.scandir(bs_fd) as it:
                        names = sorted(e.name for e in it if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))
                    for sname in names:
                        if sess_filter and sname != sess_filter:
                            continue
                        _, sfd = walk_subdir_nofollow(bs_fd, bs_p, [sname], create=False)
                        try:
                            raw_m = read_regular_at_fd(sfd, "session.json")
                        finally:
                            os.close(sfd)
                        if not raw_m:
                            continue
                        try:
                            meta = json.loads(raw_m.decode("utf-8"))
                        except Exception:
                            continue
                        if not isinstance(meta, dict):
                            continue
                        cname = str(meta.get("container_name") or container_name_for(layout["case_id"], sname))
                        seen_containers.add(cname)
                        cinfo = containers_by_name.get(cname)
                        bound_info = None
                        if cinfo and cinfo.get("state") == "running" and resolved_docker:
                            try:
                                bound_info = verify_bound_case_session(case_dir, session=sname, profile=profile, docker_bin=resolved_docker)
                            except Exception:
                                bound_info = None
                        sessions_out.append({
                            "session": sname,
                            "container_name": cname,
                            "running": bool(cinfo and cinfo.get("state") == "running"),
                            "bound_verified": bound_info is not None,
                            "container_state": cinfo.get("state", "absent") if cinfo else "absent",
                            "rdp_endpoint": (
                                f"{bound_info['rdp_host']}:{bound_info['rdp_port']}"
                                if bound_info is not None
                                else meta.get("rdp_endpoint")
                            ),
                            "rdp_username": meta.get("rdp_username", DEFAULT_RDP_USERNAME),
                            "rdp_password_source": meta.get("rdp_password_source", "existing_password_file"),
                            "rdp_default_credentials": bool(meta.get("rdp_default_credentials", False)),
                            "rdp_login_hint": meta.get("rdp_login_hint"),
                            "rdp_password_file": meta.get("rdp_password_file"),
                            "cdp_url": bound_info["cdp_url"] if bound_info is not None else meta.get("cdp_url"),
                            "ephemeral": bool(meta.get("ephemeral")),
                            "profile_dir": meta.get("profile_dir"),
                        })
                finally:
                    os.close(bs_fd)

    rt_status = _read_in_container_browser_status()
    if rt_status is not None and (not sess_filter or sess_filter == "default"):
        b_svc = (rt_status.get("services") or {}).get("rdp_browser") or {}
        if b_svc.get("enabled"):
            bound_match = bool(
                layout is not None
                and rt_status.get("bound_case_sha256") == layout["case_sha256"]
            )
            if layout is None or bound_match:
                sessions_out.append({
                    "session": "default",
                    "container_name": "in-container",
                    "mode": "in_container",
                    "running": rt_status.get("state") == "READY",
                    "bound_verified": bound_match,
                    "container_state": str(rt_status.get("state") or "unknown").lower(),
                    "rdp_endpoint": f"127.0.0.1:{int(b_svc.get('rdp_port') or 3389)}",
                    "rdp_username": b_svc.get("rdp_username", DEFAULT_RDP_USERNAME),
                    "rdp_password_source": b_svc.get("rdp_password_source", "default"),
                    "rdp_default_credentials": bool(b_svc.get("rdp_default_credentials", False)),
                    "rdp_login_hint": b_svc.get("rdp_login_hint"),
                    "cdp_url": str(b_svc.get("cdp_url") or "http://127.0.0.1:9223"),
                    "profile_dir": b_svc.get("profile_dir"),
                })

    for cname, cinfo in sorted(containers_by_name.items()):
        if cname not in seen_containers:
            sessions_out.append({
                "session": sess_filter or cname,
                "container_name": cname,
                "running": cinfo.get("state") == "running",
                "bound_verified": False,
                "container_state": cinfo.get("state", "unknown"),
                "image": cinfo.get("image", ""),
                "ports": cinfo.get("ports", ""),
            })

    return {
        "ok": True,
        "plugin": "browser",
        "docker_available": docker_available,
        "case_dir": str(layout["profile_dir"]) if layout else None,
        "sessions_count": len(sessions_out),
        "sessions": sessions_out,
    }
