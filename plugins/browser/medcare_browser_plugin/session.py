"""Single-host isolated Docker session lifecycle & zero-write RDP/CDP healthcheck (`plugins/browser`).

Security invariants:
  - Pure `subprocess.run` list `argv` (`shell=False` everywhere)
  - CDP binds to `127.0.0.1` by default and NEVER permits wildcard `0.0.0.0` / `::`
  - Auto-generated per-session RDP password written via `O_CREAT | O_EXCL | O_NOFOLLOW` (`0600`)
    and mounted read-only at `/run/medcare-browser/rdp-password` (NEVER in argv, env, or logs)
  - Strict `O_DIRECTORY | O_NOFOLLOW` case workspace mounts (`inbox/`, `raw/`, `state/browser-profile/<session>/`)
    outside `ENGINE_ROOT`
"""
from __future__ import annotations

import contextlib, datetime, errno, hashlib, ipaddress, json, os, re, secrets, shutil, socket, stat, subprocess, sys, time
from pathlib import Path
from medcare_engine import profiles, sync, viewer
from medcare_engine.viewer import ENGINE_ROOT
from . import cdp

SESSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
BUILD_ARG_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]{0,5}[mMgG]$")
SCREEN_RES_RE = re.compile(r"^[0-9]{3,4}x[0-9]{3,4}$")
ASCII_SECRET_RE = re.compile(r"^[!-~]{16,128}$")

DEFAULT_IMAGE = "medcare/browser-session:latest"
DEFAULT_RDP_BIND = "127.0.0.1"
DEFAULT_CDP_BIND = "127.0.0.1"
DEFAULT_RDP_PORT = 13389
DEFAULT_CDP_PORT = 19222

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
    raw = (bind_addr or "").strip()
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
    raw = (bind_addr or "").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError(f"invalid --rdp-bind IP address: {bind_addr!r}") from exc
    if ip.is_multicast:
        raise ValueError(f"multicast --rdp-bind {raw!r} forbidden")
    return str(ip)


def validate_proxy_url(proxy: str) -> str:
    raw = (proxy or "").strip()
    if not raw:
        return ""
    if any(ord(c) <= 32 or ord(c) == 127 for c in raw):
        raise ValueError("proxy URL must not contain whitespace or control characters")
    import urllib.parse
    sp = urllib.parse.urlsplit(raw)
    if sp.scheme not in ("http", "https", "socks5", "socks5h"):
        raise ValueError(f"unsupported proxy scheme {sp.scheme!r}; use http, https, socks5, or socks5h")
    if sp.username or sp.password or "@" in sp.netloc:
        raise PermissionError("proxy URL must not embed credentials on command line")
    if not sp.hostname or not sp.port:
        raise ValueError("proxy URL must specify host:port")
    return raw


def _assert_owned_dir_stat(st: os.stat_result, label: Path | str) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"non-directory component in path: {label}")
    my_uid = os.geteuid()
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
    try:
        for idx, part in enumerate(p.parts[1:]):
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
            _assert_owned_dir_stat(os.fstat(nfd), next_label)
            os.close(cur_fd)
            cur_fd = nfd
            cur_path = next_label

        leaf_st = os.fstat(cur_fd)
        if leaf_st.st_mode & 0o002:
            raise PermissionError(f"world-writable case directory forbidden: {cur_path}")
        proc_fd = Path(f"/proc/self/fd/{cur_fd}")
        canon = Path(os.readlink(proc_fd)) if proc_fd.exists() else cur_path.resolve(strict=True)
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
        for seg in parts:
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
            _assert_owned_dir_stat(os.fstat(nfd), cur)
            os.close(dfd)
            dfd = nfd
        if enforce_private_leaf:
            os.fchmod(dfd, mode)
        return cur, dfd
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
    case_id = hashlib.sha256(str(prof_p).encode("utf-8")).hexdigest()[:10]
    return {
        "case_root": canon_root,
        "profile": eff_prof,
        "profile_dir": prof_p,
        "state_dir": st_p,
        "inbox_dir": inbox_p,
        "raw_dir": raw_p,
        "case_id": case_id,
    }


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


def _require_docker_binary(docker_bin: str = "docker") -> str:
    resolved = shutil.which(docker_bin) if "/" not in docker_bin else (docker_bin if os.access(docker_bin, os.X_OK) else None)
    if not resolved:
        raise RuntimeError(
            f"Docker CLI ({docker_bin!r}) is not installed or not in PATH. "
            "Install Docker Engine to run isolated headed-browser sessions, or connect to an existing local CDP endpoint."
        )
    return resolved


def _ensure_rdp_password_file(sess_fd: int, sess_dir: Path, *, reuse_password: bool = False) -> Path:
    pw_path = sess_dir / "rdp-password"
    if reuse_password:
        existing = read_regular_at_fd(sess_fd, "rdp-password", max_bytes=512)
        if existing is not None:
            st = os.stat("rdp-password", dir_fd=sess_fd, follow_symlinks=False)
            if stat.S_IMODE(st.st_mode) in (0o600, 0o400):
                try:
                    decoded = existing.decode("ascii").strip("\r\n")
                except UnicodeDecodeError:
                    decoded = ""
                if ASCII_SECRET_RE.fullmatch(decoded):
                    return pw_path
    fresh_secret = secrets.token_urlsafe(18)
    atomic_write_secret_at_fd(sess_fd, "rdp-password", (fresh_secret + "\n").encode("ascii"), mode=0o600)
    del fresh_secret
    return pw_path


def _scrub_profile_crash_marker(profile_dir: Path) -> None:
    if not profile_dir.exists() or profile_dir.is_symlink():
        return
    with open_pinned_case_dir(profile_dir, create=False) as (prof_p, prof_fd):
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(lock_name, dir_fd=prof_fd)
        try:
            _, def_fd = walk_subdir_nofollow(prof_fd, prof_p, ["Default"], create=False)
        except FileNotFoundError:
            return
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
    base_url, _, _ = cdp.validate_cdp_endpoint(cdp_url)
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

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise RuntimeError(f"docker build failed (exit {proc.returncode}): {tail}")
    return {"ok": True, "image": image, "context_dir": str(image_dir)}


def _inspect_container(docker: str, cname: str) -> dict | None:
    proc = subprocess.run(
        [docker, "inspect", cname],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if f"No such object: {cname}" in err or f"No such container: {cname}" in err:
            return None
        raise RuntimeError(f"docker inspect {cname} failed: {err[:300]}")
    arr = json.loads(proc.stdout or "[]")
    return arr[0] if isinstance(arr, list) and arr else None


def _graceful_flush_root_chrome(docker: str, cname: str) -> None:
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
    subprocess.run(
        [docker, "exec", "--user", "1000:1000", cname, "python3", "-c", flush_py],
        capture_output=True,
        text=True,
        timeout=12,
        check=False,
    )


def build_docker_run_argv(
    *,
    docker_bin: str,
    container_name: str,
    image: str,
    case_id: str,
    session: str,
    rdp_bind: str,
    rdp_port: int,
    cdp_bind: str,
    cdp_port: int,
    profile_dir: Path,
    inbox_dir: Path,
    raw_dir: Path,
    pass_file: Path,
    url: str,
    ephemeral: bool,
    proxy: str = "",
    cpus: str = "2.0",
    memory: str = "4g",
    shm_size: str = "2g",
    screen_res: str = "1920x1080",
) -> list[str]:
    cmd = [
        docker_bin,
        "run",
        "-d",
        "--name", container_name,
        "--label", "medcare.plugin=browser",
        "--label", f"medcare.case_id={case_id}",
        "--label", f"medcare.session={session}",
        "--label", f"medcare.rdp_port={rdp_port}",
        "--label", f"medcare.cdp_port={cdp_port}",
        "--label", f"medcare.ephemeral={'true' if ephemeral else 'false'}",
        "--shm-size", shm_size,
        "--cpus", str(cpus),
        "--memory", memory,
        "--cap-add", "SYS_ADMIN",
        "-p", f"{rdp_bind}:{rdp_port}:3389",
        "-p", f"{cdp_bind}:{cdp_port}:9223",
        "-v", f"{profile_dir}:/data/profile:rw",
        "-v", f"{inbox_dir}:/data/inbox:rw",
        "-v", f"{raw_dir}:/data/raw:rw",
        "-v", f"{pass_file}:/run/medcare-browser/rdp-password:ro",
        "-e", "RDP_PASS_FILE=/run/medcare-browser/rdp-password",
        "-e", f"SCREEN_RES={screen_res}",
        "-e", f"INITIAL_URL={url}",
    ]
    if proxy:
        cmd.extend(["-e", f"BROWSER_PROXY={proxy}"])
    cmd.append(image)
    return cmd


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
    recreate: bool = False,
    profile: str | None = None,
    allow_nonloopback_cdp: bool = False,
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

    cdp_probe_host = "127.0.0.1" if eff_cdp_bind in ("127.0.0.1", "::1") else eff_cdp_bind
    fmt_cdp_host = f"[{cdp_probe_host}]" if ":" in cdp_probe_host else cdp_probe_host
    cdp_url = f"http://{fmt_cdp_host}:{cdp_port}"
    if url != "about:blank":
        cdp.validate_navigation_url(url, cdp_url=cdp_url)

    layout = resolve_case_layout(case_dir, profile=profile, create=True)
    docker = _require_docker_binary(docker_bin)
    cname = container_name_for(layout["case_id"], sess)

    existing = _inspect_container(docker, cname)
    if existing is not None:
        state_obj = existing.get("State") or {}
        is_running = bool(state_obj.get("Running"))
        if is_running and not recreate:
            raise RuntimeError(
                f"browser session {sess!r} is already running in container {cname}; pass --recreate or run `medcare portal stop` first"
            )
        stop_session(case_dir, session=sess, ephemeral=False, profile=profile, docker_bin=docker)

    with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
        prof_dir, prof_fd = walk_subdir_nofollow(
            st_fd, st_p, ["browser-profile", sess], create=True, mode=0o700, enforce_private_leaf=True
        )
        os.close(prof_fd)
        sess_dir, sess_fd = walk_subdir_nofollow(
            st_fd, st_p, ["browser-sessions", sess], create=True, mode=0o700, enforce_private_leaf=True
        )
        try:
            pass_file = _ensure_rdp_password_file(sess_fd, sess_dir, reuse_password=reuse_password)
        finally:
            os.close(sess_fd)

    _scrub_profile_crash_marker(prof_dir)

    argv = build_docker_run_argv(
        docker_bin=docker,
        container_name=cname,
        image=image,
        case_id=layout["case_id"],
        session=sess,
        rdp_bind=eff_rdp_bind,
        rdp_port=rdp_port,
        cdp_bind=eff_cdp_bind,
        cdp_port=cdp_port,
        profile_dir=prof_dir,
        inbox_dir=layout["inbox_dir"],
        raw_dir=layout["raw_dir"],
        pass_file=pass_file,
        url=url,
        ephemeral=ephemeral,
        proxy=eff_proxy,
        cpus=f"{cpus_val:g}",
        memory=memory,
        shm_size=shm_size,
        screen_res=screen_res,
    )

    proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"docker run failed for {cname} (exit {proc.returncode}): {err}")
    container_id = (proc.stdout or "").strip()[:64]

    rdp_probe_host = "127.0.0.1" if eff_rdp_bind in ("0.0.0.0", "::", "127.0.0.1", "::1") else eff_rdp_bind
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
        subprocess.run([docker, "stop", "-t", "5", cname], capture_output=True, timeout=15, check=False)
        subprocess.run([docker, "rm", cname], capture_output=True, timeout=15, check=False)
        if ephemeral:
            with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p2, st_fd2):
                _, bp_fd = walk_subdir_nofollow(st_fd2, st_p2, ["browser-profile"], create=True, mode=0o700)
                try:
                    _rmtree_at_fd_nofollow(bp_fd, sess, st_p2 / "browser-profile" / sess)
                finally:
                    os.close(bp_fd)
        raise RuntimeError(f"browser session {cname} failed readiness probe (fail-closed): {last_probe}")

    meta = {
        "schema": "medcare.browser_session.v1",
        "session": sess,
        "container_name": cname,
        "container_id": container_id,
        "image": image,
        "case_dir": str(layout["profile_dir"]),
        "profile": layout["profile"],
        "inbox_dir": str(layout["inbox_dir"]),
        "raw_dir": str(layout["raw_dir"]),
        "profile_dir": str(prof_dir),
        "rdp_bind": eff_rdp_bind,
        "rdp_port": rdp_port,
        "rdp_endpoint": f"{eff_rdp_bind}:{rdp_port}",
        "rdp_password_file": str(pass_file),
        "cdp_bind": eff_cdp_bind,
        "cdp_port": cdp_port,
        "cdp_url": cdp_url,
        "initial_url": url,
        "ephemeral": bool(ephemeral),
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "probe": last_probe,
    }
    with open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
        _, sess_fd = walk_subdir_nofollow(st_fd, st_p, ["browser-sessions", sess], create=True, mode=0o700)
        try:
            atomic_write_secret_at_fd(
                sess_fd, "session.json", (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600
            )
        finally:
            os.close(sess_fd)

    return {"ok": True, "status": "RUNNING", **meta}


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
                stop_proc = subprocess.run(
                    [resolved_docker, "stop", "-t", "15", cname],
                    capture_output=True, text=True, timeout=25, check=False,
                )
                if stop_proc.returncode != 0:
                    raise RuntimeError(f"docker stop failed for {cname}: {(stop_proc.stderr or '').strip()[:300]}")
            rm_proc = subprocess.run(
                [resolved_docker, "rm", cname],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if rm_proc.returncode != 0 and f"No such container: {cname}" not in (rm_proc.stderr or ""):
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
        ps_cmd = [resolved_docker, "ps", "-a", "--filter", "label=medcare.plugin=browser", "--format", "{{json .}}"]
        if layout is not None:
            ps_cmd[4:4] = ["--filter", f"label=medcare.case_id={layout['case_id']}"]
        if sess_filter:
            ps_cmd[4:4] = ["--filter", f"label=medcare.session={sess_filter}"]
        proc = subprocess.run(ps_cmd, capture_output=True, text=True, timeout=15, check=False)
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
                        sessions_out.append({
                            "session": sname,
                            "container_name": cname,
                            "running": bool(cinfo and cinfo.get("state") == "running"),
                            "container_state": cinfo.get("state", "absent") if cinfo else "absent",
                            "rdp_endpoint": meta.get("rdp_endpoint"),
                            "rdp_password_file": meta.get("rdp_password_file"),
                            "cdp_url": meta.get("cdp_url"),
                            "ephemeral": bool(meta.get("ephemeral")),
                            "profile_dir": meta.get("profile_dir"),
                        })
                finally:
                    os.close(bs_fd)

    for cname, cinfo in sorted(containers_by_name.items()):
        if cname not in seen_containers:
            sessions_out.append({
                "session": sess_filter or cname,
                "container_name": cname,
                "running": cinfo.get("state") == "running",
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
