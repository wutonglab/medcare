"""Resource-adaptive container runtime detector, profile planner, and status writer (`medcare.container_runtime.v1`).

Pure-CPU Python stdlib module (zero GPU/browser third-party imports) supporting both
unified Docker containers (`core` and `all-in-one` targets) and Linux/macOS VMs.
"""
from __future__ import annotations

import contextlib, datetime, hashlib, ipaddress, json, os, re, secrets, shutil, stat
from collections.abc import Mapping
from pathlib import Path
from . import __version__, plugin_loader

SCHEMA = "medcare.container_runtime.v1"
VALID_RUNTIME_PROFILES = ("auto", "lite", "standard", "full")
CONTAINER_PROFILE_KEYWORDS = frozenset(VALID_RUNTIME_PROFILES)
MIN_STANDARD_RAM_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
MIN_STANDARD_SHM_BYTES = 512 * 1024 * 1024       # 512 MiB
DEFAULT_STATUS_PATH = Path("/run/medcare/runtime-status.json")
DEFAULT_MOUNT_PASS_FILE = Path("/run/medcare-browser/rdp-password")
DEFAULT_CASES_DIR = "/data/cases"
DEFAULT_REPORTS_DIR = "/data/reports"
DEFAULT_RDP_USERNAME = "medcare"
DEFAULT_RDP_PASSWORD = "medcare"
_CGROUP_UNLIMITED_BYTES = 1 << 58


def _parse_toggle(raw: str | None, name: str) -> bool | None:
    val = (raw or "").strip().lower()
    if not val or val == "auto":
        return None
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid {name}={raw!r}; expected auto|1|0|true|false")


def _read_text_safe(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def detect_container_mode(
    *,
    env: Mapping[str, str] | None = None,
    dockerenv_path: str | Path = "/.dockerenv",
    containerenv_path: str | Path = "/run/.containerenv",
    cgroup_path: str | Path = "/proc/1/cgroup",
) -> dict:
    environ = os.environ if env is None else env
    indicators: list[str] = []
    if environ.get("MEDCARE_CONTAINER", "").strip() == "1":
        indicators.append("env:MEDCARE_CONTAINER=1")
    if Path(dockerenv_path).exists():
        indicators.append(str(dockerenv_path))
    if Path(containerenv_path).exists():
        indicators.append(str(containerenv_path))
    cg_txt = _read_text_safe(cgroup_path) or ""
    if any(tok in cg_txt for tok in ("docker", "containerd", "kubepods", "libpod", "lxc")):
        indicators.append("proc_1_cgroup")
    return {
        "in_container": bool(indicators),
        "indicators": indicators,
    }


def detect_cpu_limit(
    *,
    host_cpus: int | None = None,
    cgroup_v2_cpu_max: str | Path = "/sys/fs/cgroup/cpu.max",
    cgroup_v1_quota: str | Path = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us",
    cgroup_v1_period: str | Path = "/sys/fs/cgroup/cpu/cpu.cfs_period_us",
) -> dict:
    logical_cpus = max(1, int(host_cpus if host_cpus is not None else (os.cpu_count() or 1)))
    quota_cpus: float | None = None
    source = "host_os"

    v2_raw = _read_text_safe(cgroup_v2_cpu_max)
    if v2_raw:
        parts = v2_raw.split()
        if len(parts) >= 2 and parts[0] != "max":
            with contextlib.suppress(ValueError, ZeroDivisionError):
                q, p = int(parts[0]), int(parts[1])
                if q > 0 and p > 0:
                    quota_cpus = round(q / p, 2)
                    source = "cgroup_v2"

    if quota_cpus is None:
        q_raw = _read_text_safe(cgroup_v1_quota)
        p_raw = _read_text_safe(cgroup_v1_period)
        if q_raw and p_raw:
            with contextlib.suppress(ValueError, ZeroDivisionError):
                q, p = int(q_raw), int(p_raw)
                if q > 0 and p > 0:
                    quota_cpus = round(q / p, 2)
                    source = "cgroup_v1"

    effective_cpus = round(min(float(logical_cpus), quota_cpus), 2) if quota_cpus is not None else float(logical_cpus)
    return {
        "effective_cpus": max(0.1, effective_cpus),
        "host_logical_cpus": logical_cpus,
        "cgroup_quota_cpus": quota_cpus,
        "source": source,
    }


def _host_ram_bytes(meminfo_path: str | Path = "/proc/meminfo") -> int:
    raw = _read_text_safe(meminfo_path)
    if raw:
        for line in raw.splitlines():
            if line.startswith("MemTotal:"):
                m = re.search(r"(\d+)", line)
                if m:
                    return int(m.group(1)) * 1024
    with contextlib.suppress(ValueError, OSError, AttributeError):
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    return 8 * 1024 * 1024 * 1024


def detect_memory_limit(
    *,
    meminfo_path: str | Path = "/proc/meminfo",
    cgroup_v2_mem_max: str | Path = "/sys/fs/cgroup/memory.max",
    cgroup_v1_mem_limit: str | Path = "/sys/fs/cgroup/memory/memory.limit_in_bytes",
) -> dict:
    host_bytes = max(1, _host_ram_bytes(meminfo_path))
    cgroup_bytes: int | None = None
    source = "host_os"

    v2_raw = _read_text_safe(cgroup_v2_mem_max)
    if v2_raw and v2_raw != "max":
        with contextlib.suppress(ValueError):
            val = int(v2_raw)
            if 0 < val < _CGROUP_UNLIMITED_BYTES:
                cgroup_bytes = val
                source = "cgroup_v2"

    if cgroup_bytes is None:
        v1_raw = _read_text_safe(cgroup_v1_mem_limit)
        if v1_raw:
            with contextlib.suppress(ValueError):
                val = int(v1_raw)
                if 0 < val < _CGROUP_UNLIMITED_BYTES:
                    cgroup_bytes = val
                    source = "cgroup_v1"

    eff_bytes = min(host_bytes, cgroup_bytes) if cgroup_bytes is not None else host_bytes
    return {
        "effective_bytes": eff_bytes,
        "effective_mib": round(eff_bytes / (1024 * 1024), 1),
        "effective_gib": round(eff_bytes / (1024 ** 3), 2),
        "host_bytes": host_bytes,
        "cgroup_limit_bytes": cgroup_bytes,
        "source": source,
    }


def detect_shm_size(shm_path: str | Path = "/dev/shm") -> dict:
    p = Path(shm_path)
    try:
        st = os.statvfs(str(p))
        total_bytes = int(st.f_blocks) * int(st.f_frsize)
        avail_bytes = int(st.f_bavail) * int(st.f_frsize)
    except OSError:
        return {"present": False, "path": str(p), "total_bytes": 0, "total_mib": 0.0, "avail_mib": 0.0}
    return {
        "present": True,
        "path": str(p),
        "total_bytes": total_bytes,
        "total_mib": round(total_bytes / (1024 * 1024), 1),
        "avail_mib": round(avail_bytes / (1024 * 1024), 1),
    }


def detect_browser_stack(
    *,
    image_target_path: str | Path = "/etc/medcare-image-target",
    env: Mapping[str, str] | None = None,
    which_fn=shutil.which,
    cdp_proxy_path: str | Path = "/usr/local/lib/medcare-browser/cdp_proxy.py",
) -> dict:
    environ = os.environ if env is None else env
    raw_target = (environ.get("MEDCARE_IMAGE_TARGET", "").strip() or (_read_text_safe(image_target_path) or "").strip()).lower()
    xvnc_ok = bool(which_fn("Xvnc"))
    xrdp_ok = bool(which_fn("xrdp"))
    openbox_ok = bool(which_fn("openbox"))
    chrome_bin = next(
        (b for b in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser") if which_fn(b)),
        None,
    )
    proxy_ok = Path(cdp_proxy_path).is_file() or (Path(__file__).resolve().parents[2] / "plugins/browser/image/cdp_proxy.py").is_file()
    stack_installed = bool(xvnc_ok and xrdp_ok and openbox_ok and chrome_bin and proxy_ok)
    if raw_target == "core":
        stack_installed = False
    image_target = raw_target if raw_target in ("core", "all-in-one") else ("all-in-one" if stack_installed else "core")
    return {
        "image_target": image_target,
        "browser_stack_installed": stack_installed,
        "chrome_binary": chrome_bin,
        "xvnc_installed": xvnc_ok,
        "xrdp_installed": xrdp_ok,
    }


def detect_remote_gpu(
    *,
    env: Mapping[str, str] | None = None,
    probe_live: bool = False,
    probe_timeout: int = 8,
) -> dict:
    environ = os.environ if env is None else env
    gcfg = plugin_loader.resolve_gpu_config(env=environ)
    ssh_target = gcfg["ssh"]
    ssh_key = gcfg["ssh_key"]
    key_present = bool(ssh_key and Path(ssh_key).is_file() and not Path(ssh_key).is_symlink())
    configured = bool(ssh_target)
    out = {
        "configured": configured,
        "ssh_target": ssh_target or None,
        "ssh_key_configured": bool(ssh_key),
        "ssh_key_present": key_present if ssh_key else None,
        "probed": False,
        "reachable": None,
        "detail": None,
    }
    if configured and probe_live:
        out["probed"] = True
        try:
            import sys
            gpu_dir = str((Path(__file__).resolve().parents[2] / "plugins/gpu").resolve())
            if gpu_dir not in sys.path:
                sys.path.insert(0, gpu_dir)
            from medcare_gpu_plugin import client as gpu_client
            meta, _ = gpu_client._ssh_call(gcfg, {"action": "ping"}, b"", timeout=max(2, int(probe_timeout)))
            out["reachable"] = True
            out["detail"] = {
                "cuda_available": meta.get("cuda_available"),
                "device_name": meta.get("device_name"),
                "worker_sha256": str(meta.get("worker_sha256") or "")[:16] or None,
            }
        except Exception as exc:
            out["reachable"] = False
            out["detail"] = str(exc)[:240]
    return out


def _resolve_password_source_hint(
    env: Mapping[str, str],
    *,
    default_mount_pass_file: str | Path | None = None,
) -> tuple[str, bool]:
    explicit_src = env.get("MEDCARE_RDP_PASSWORD_SOURCE", "").strip()
    if explicit_src:
        return explicit_src, explicit_src == "default"
    pass_file = env.get("RDP_PASS_FILE", "").strip() or env.get("MEDCARE_RDP_PASSWORD_FILE", "").strip()
    if not pass_file and default_mount_pass_file:
        try:
            mst = os.lstat(default_mount_pass_file)
            if stat.S_ISREG(mst.st_mode) and not stat.S_ISLNK(mst.st_mode) and mst.st_size > 0:
                pass_file = str(default_mount_pass_file)
        except OSError:
            pass
    if pass_file:
        try:
            lst = os.lstat(pass_file)
        except OSError:
            lst = None
        if lst is not None and stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode) and lst.st_size > 0:
            o_nofollow = getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(pass_file, os.O_RDONLY | o_nofollow)
                try:
                    raw_pw = os.read(fd, 513).decode("ascii", errors="replace").strip("\r\n")
                finally:
                    os.close(fd)
                if raw_pw == DEFAULT_RDP_PASSWORD:
                    return "default", True
            except PermissionError:
                return "password_file", False
            except OSError:
                pass
            return "password_file", False
    raw_env_pw = env.get("MEDCARE_RDP_PASSWORD", "").strip("\r\n")
    if raw_env_pw:
        if raw_env_pw == DEFAULT_RDP_PASSWORD:
            return "default", True
        return "env:MEDCARE_RDP_PASSWORD", False
    return "default", True


def resolve_runtime_plan(
    *,
    env: Mapping[str, str] | None = None,
    cpu_info: dict | None = None,
    mem_info: dict | None = None,
    shm_info: dict | None = None,
    container_info: dict | None = None,
    browser_info: dict | None = None,
    gpu_info: dict | None = None,
    probe_gpu: bool = False,
    state: str = "PLANNED",
    validate_rdp: bool = True,
    default_mount_pass_file: str | Path | None = None,
) -> dict:
    environ = os.environ if env is None else env
    raw_prof = (
        environ.get("MEDCARE_RUNTIME_PROFILE", "").strip()
        or environ.get("MEDCARE_CONTAINER_PROFILE", "").strip()
        or environ.get("MEDCARE_PROFILE", "").strip()
        or "auto"
    ).lower()
    if raw_prof not in VALID_RUNTIME_PROFILES:
        raise ValueError(
            f"invalid container runtime profile {raw_prof!r}; expected one of {', '.join(VALID_RUNTIME_PROFILES)}"
        )

    rep_override = _parse_toggle(environ.get("MEDCARE_ENABLE_REPORTS"), "MEDCARE_ENABLE_REPORTS")
    brw_override = _parse_toggle(environ.get("MEDCARE_ENABLE_BROWSER"), "MEDCARE_ENABLE_BROWSER")

    c_info = container_info if container_info is not None else detect_container_mode(env=environ)
    cpus = cpu_info if cpu_info is not None else detect_cpu_limit()
    mem = mem_info if mem_info is not None else detect_memory_limit()
    shm = shm_info if shm_info is not None else detect_shm_size()
    b_stack = browser_info if browser_info is not None else detect_browser_stack(env=environ)
    gpu = gpu_info if gpu_info is not None else detect_remote_gpu(env=environ, probe_live=probe_gpu)

    ram_ok = int(mem["effective_bytes"]) >= MIN_STANDARD_RAM_BYTES
    shm_ok = int(shm["total_bytes"]) >= MIN_STANDARD_SHM_BYTES
    stack_ok = bool(b_stack["browser_stack_installed"])
    hw_supports_browser = bool(stack_ok and ram_ok and shm_ok)

    reasons_low: list[str] = []
    if not stack_ok:
        reasons_low.append(f"image target '{b_stack['image_target']}' does not include desktop browser/xrdp packages")
    if not ram_ok:
        reasons_low.append(f"detected RAM {mem['effective_gib']:.2f} GiB < 4.00 GiB minimum")
    if not shm_ok:
        reasons_low.append(f"detected /dev/shm {shm['total_mib']:.1f} MiB < 512.0 MiB minimum")

    if raw_prof == "auto":
        if gpu["configured"]:
            selected = "full"
        elif hw_supports_browser:
            selected = "standard"
        else:
            selected = "lite"
    else:
        selected = raw_prof
        if selected == "standard" and not stack_ok and brw_override is not False:
            raise RuntimeError(
                "MEDCARE_PROFILE=standard requires the 'all-in-one' image target (current target is 'core' without xrdp/Chrome)"
            )

    enable_reports = True if rep_override is None else rep_override
    warnings: list[str] = []
    if brw_override is True:
        if not stack_ok:
            raise RuntimeError(
                "MEDCARE_ENABLE_BROWSER=1 requested, but desktop browser/xrdp packages are not installed in this 'core' image"
            )
        enable_browser = True
        if not ram_ok or not shm_ok:
            warnings.append(
                f"browser forced on despite constrained resources ({'; '.join(reasons_low)}); increase --memory 6g --shm-size 2g to avoid Chrome OOM"
            )
    elif brw_override is False:
        enable_browser = False
    else:
        if selected == "lite":
            enable_browser = False
        elif selected == "standard":
            enable_browser = stack_ok
            if enable_browser and (not ram_ok or not shm_ok):
                warnings.append(
                    f"MEDCARE_PROFILE=standard forced on low-resource host ({'; '.join(reasons_low)})"
                )
        else:  # full
            enable_browser = hw_supports_browser

    browser_disabled_reason = None
    how_to_enable_browser = None
    if not enable_browser:
        if brw_override is False:
            browser_disabled_reason = "explicitly disabled via MEDCARE_ENABLE_BROWSER=0"
        elif reasons_low:
            browser_disabled_reason = "; ".join(reasons_low)
        else:
            browser_disabled_reason = "profile set to 'lite' (pure-CPU low-memory mode)"
        how_to_enable_browser = (
            "Run the 'all-in-one' image with >= 4 GiB RAM & >= 512 MiB /dev/shm "
            "(recommended: --cpus 4 --memory 8g --shm-size 2g) or set MEDCARE_ENABLE_BROWSER=1"
        )

    cases_dir = environ.get("MEDCARE_CASES_DIR", DEFAULT_CASES_DIR).strip() or DEFAULT_CASES_DIR
    reports_dir = environ.get("MEDCARE_REPORTS_DIR", DEFAULT_REPORTS_DIR).strip() or DEFAULT_REPORTS_DIR
    reports_port = int(environ.get("MEDCARE_LAN_REPORTS_PORT", "8088").strip() or "8088")
    reports_bind = environ.get("MEDCARE_LAN_REPORTS_BIND", "0.0.0.0").strip() or "0.0.0.0"
    rdp_port = int(environ.get("MEDCARE_CONTAINER_RDP_PORT", "3389").strip() or "3389")
    cdp_port = int(environ.get("MEDCARE_CONTAINER_CDP_PORT", "9223").strip() or "9223")

    bound_case_raw = environ.get("MEDCARE_CASE_DIR", "").strip()
    bound_case_dir = str(Path(bound_case_raw).resolve(strict=False)) if bound_case_raw else None
    bound_case_sha = hashlib.sha256(bound_case_dir.encode("utf-8")).hexdigest() if bound_case_dir else None
    browser_profile_dir = (
        f"{bound_case_dir}/state/browser-profile/default"
        if bound_case_dir
        else f"{cases_dir.rstrip('/')}/.browser-profile/default"
    )

    pw_source: str | None = None
    is_default_pw: bool | None = None
    rdp_hint: str | None = None
    if enable_browser:
        eff_mount_pass = DEFAULT_MOUNT_PASS_FILE if (env is None and default_mount_pass_file is None) else default_mount_pass_file
        pw_source, is_default_pw = _resolve_password_source_hint(
            environ,
            default_mount_pass_file=eff_mount_pass,
        )
        if validate_rdp:
            raw_rdp_bind = (
                environ.get("MEDCARE_RDP_BIND", "").strip()
                or environ.get("RDP_BIND", "").strip()
                or environ.get("MEDCARE_RDP_HOST_BIND", "").strip()
            )
            rdp_bind_ip = None
            if raw_rdp_bind:
                clean_rdp_bind = raw_rdp_bind.strip("[]")
                try:
                    rdp_bind_ip = ipaddress.ip_address(clean_rdp_bind)
                except ValueError as exc:
                    raise ValueError(f"invalid MEDCARE_RDP_BIND/RDP_BIND address: {raw_rdp_bind!r}") from exc
                if rdp_bind_ip.is_multicast:
                    raise ValueError(f"multicast MEDCARE_RDP_BIND/RDP_BIND forbidden: {clean_rdp_bind!r}")
                if str(rdp_bind_ip) not in ("127.0.0.1", "::1") and is_default_pw:
                    raise PermissionError(
                        f"public default RDP preset {DEFAULT_RDP_PASSWORD!r} is forbidden on non-loopback RDP bind {rdp_bind_ip}; "
                        "mount a 0600 password file with a non-default 6..8 character credential at /run/medcare-browser/rdp-password:ro"
                    )
            allow_default_pw = environ.get("MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD", "").strip() == "1"
            if c_info["in_container"] and is_default_pw and (rdp_bind_ip is None or not allow_default_pw):
                raise PermissionError(
                    "unmanaged container RDP startup refuses the public default 'medcare' preset "
                    "(requires both loopback MEDCARE_RDP_BIND=127.0.0.1|::1 and MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD=1); "
                    "mount a 0600 custom 6..8 character password file at /run/medcare-browser/rdp-password:ro "
                    "or use stock docker-compose.yml"
                )
        if is_default_pw:
            rdp_hint = f"RDP port :{rdp_port} ready — default login: {DEFAULT_RDP_USERNAME} / {DEFAULT_RDP_PASSWORD}"
        else:
            rdp_hint = f"RDP port :{rdp_port} ready — username: {DEFAULT_RDP_USERNAME}, password source: {pw_source}"

    active_services = ["mcp_cli"]
    if enable_reports:
        active_services.append("lan_reports")
    if enable_browser:
        active_services.extend(["rdp_browser", "cdp_proxy"])
    if gpu["configured"]:
        active_services.append("remote_gpu")

    return {
        "schema": SCHEMA,
        "engine_version": __version__,
        "state": state,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "container": c_info,
        "image_target": b_stack["image_target"],
        "requested_profile": raw_prof,
        "selected_profile": selected,
        "resources": {
            "cpu": cpus,
            "memory": mem,
            "shm": shm,
        },
        "volumes": {
            "cases_dir": cases_dir,
            "reports_dir": reports_dir,
        },
        "bound_case_dir": bound_case_dir,
        "bound_case_sha256": bound_case_sha,
        "active_services": active_services,
        "services": {
            "mcp_cli": {
                "enabled": True,
                "core_tools": 36,
                "command": "docker exec --user \"$(id -u):$(id -g)\" medcare medcare up /data/cases/<case-id> --agent devin",
            },
            "lan_reports": {
                "enabled": enable_reports,
                "bind": reports_bind,
                "port": reports_port,
                "reports_dir": reports_dir,
                "url": f"http://127.0.0.1:{reports_port}" if enable_reports else None,
            },
            "rdp_browser": {
                "enabled": enable_browser,
                "rdp_port": rdp_port,
                "rdp_username": DEFAULT_RDP_USERNAME,
                "rdp_username_aliases": ["browser"],
                "rdp_password_source": pw_source if enable_browser else None,
                "rdp_default_credentials": is_default_pw if enable_browser else None,
                "rdp_login_hint": rdp_hint if enable_browser else None,
                "cdp_bind": "127.0.0.1",
                "cdp_port": cdp_port,
                "cdp_url": f"http://127.0.0.1:{cdp_port}" if enable_browser else None,
                "profile_dir": browser_profile_dir if enable_browser else None,
                "disabled_reason": browser_disabled_reason,
                "how_to_enable": how_to_enable_browser,
            },
            "remote_gpu": gpu,
        },
        "warnings": warnings,
    }


def write_runtime_status(status_path: str | Path, payload: dict, *, mode: int = 0o644) -> Path:
    dst = Path(status_path)
    dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.open(str(dst.parent), os.O_RDONLY | o_dir | o_nofollow)
    try:
        with contextlib.suppress(FileNotFoundError):
            st = os.stat(dst.name, dir_fd=dfd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"symlink or non-regular status file forbidden: {dst}")
        tmp_name = f".{dst.name}.next.{os.getpid()}.{secrets.token_hex(6)}"
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dfd)
        try:
            os.fchmod(tfd, mode)
            mv = memoryview(raw)
            while mv:
                mv = mv[os.write(tfd, mv):]
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            os.replace(tmp_name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            if tfd >= 0:
                os.close(tfd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)
    return dst


def read_runtime_status(status_path: str | Path = DEFAULT_STATUS_PATH) -> dict | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(status_path), os.O_RDONLY | o_nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o022) or st.st_size == 0 or st.st_size > 262144:
            return None
        if st.st_uid not in (0, os.geteuid()):
            return None
        raw = os.read(fd, 262145)
    finally:
        os.close(fd)
    if len(raw) > 262144:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA:
        return None
    return obj


def inspect_runtime(
    *,
    env: Mapping[str, str] | None = None,
    status_path: str | Path | None = None,
    probe_gpu: bool = False,
    probe_live: bool = False,
    state: str | None = None,
) -> dict:
    environ = os.environ if env is None else env
    explicit_status = str(status_path).strip() if status_path is not None else environ.get("MEDCARE_RUNTIME_STATUS", "").strip()
    eff_status = Path(explicit_status) if explicit_status else DEFAULT_STATUS_PATH
    if not probe_live and state is None:
        if explicit_status or detect_container_mode(env=environ)["in_container"]:
            persisted = read_runtime_status(eff_status)
            if persisted is not None:
                if probe_gpu:
                    persisted = dict(persisted)
                    svcs = dict(persisted.get("services") or {})
                    svcs["remote_gpu"] = detect_remote_gpu(env=environ, probe_live=True)
                    persisted["services"] = svcs
                return persisted
    return resolve_runtime_plan(env=env, probe_gpu=probe_gpu, state=state or "PLANNED")


def format_startup_banner(plan: dict) -> str:
    res = plan["resources"]
    cpu_s = f"{res['cpu']['effective_cpus']:g} vCPU ({res['cpu']['source']})"
    mem_s = f"{res['memory']['effective_gib']:.2f} GiB RAM ({res['memory']['source']})"
    shm_s = f"{res['shm']['total_mib']:.0f} MiB /dev/shm"
    rep = plan["services"]["lan_reports"]
    brw = plan["services"]["rdp_browser"]
    gpu = plan["services"]["remote_gpu"]
    vols = plan["volumes"]

    lines = [
        f"=== MedCare {plan['engine_version']} Container Runtime [{plan['state']}] ===",
        f"  Image / Mode     : {plan['image_target']} (in_container={plan['container']['in_container']})",
        f"  Detected Limits  : {cpu_s} | {mem_s} | {shm_s}",
        f"  Selected Profile : {plan['selected_profile']} (requested={plan['requested_profile']}) | services={','.join(plan['active_services'])}",
        f"  External Volumes : cases={vols['cases_dir']} | reports={vols['reports_dir']}",
    ]
    if rep["enabled"]:
        lines.append(f"  LAN Reports HTTP : {rep['bind']}:{rep['port']} -> {rep['reports_dir']}")
    else:
        lines.append("  LAN Reports HTTP : disabled (MEDCARE_ENABLE_REPORTS=0)")
    if brw["enabled"]:
        lines.append(f"  Portal RDP Login : {brw['rdp_login_hint']}")
        lines.append(f"  Localhost CDP    : {brw['cdp_url']} (strictly loopback-guarded, 0.0.0.0/external Host rejected 403)")
    else:
        lines.append(f"  Portal RDP/CDP   : OFF ({brw['disabled_reason']})")
        lines.append(f"                     Enable on demand: {brw['how_to_enable']}")
    if gpu["configured"]:
        reach = "READY" if gpu["reachable"] is True else ("UNREACHABLE" if gpu["reachable"] is False else "CONFIGURED")
        lines.append(f"  Remote GPU Node  : {reach} ({gpu['ssh_target']})")
    for w in plan.get("warnings") or []:
        lines.append(f"  WARNING          : {w}")
    return "\n".join(lines)
