"""Generate MCP configurations for local single-machine mode or restricted-SSH VM mode."""
import copy, datetime, ipaddress, json, os, re, stat, subprocess, sys, tomllib
from pathlib import Path
from .viewer import ENGINE_ROOT


_MCVIEW_READ_PY = (
    "import os, stat, sys\n"
    "p = sys.argv[1]\n"
    "try:\n"
    "    st = os.lstat(p)\n"
    "except FileNotFoundError:\n"
    "    sys.exit(40)\n"
    "except PermissionError:\n"
    "    sys.exit(43)\n"
    "if stat.S_ISLNK(st.st_mode):\n"
    "    sys.exit(41)\n"
    "if not stat.S_ISREG(st.st_mode):\n"
    "    sys.exit(42)\n"
    "try:\n"
    "    with open(p, 'rb') as f:\n"
    "        sys.stdout.buffer.write(f.read())\n"
    "except PermissionError:\n"
    "    sys.exit(43)\n"
)

_MCVIEW_DIR_PY = (
    "import os, stat, sys\n"
    "p = sys.argv[1]\n"
    "try:\n"
    "    st = os.lstat(p)\n"
    "except FileNotFoundError:\n"
    "    sys.exit(40)\n"
    "except PermissionError:\n"
    "    sys.exit(43)\n"
    "if stat.S_ISLNK(st.st_mode):\n"
    "    sys.exit(41)\n"
    "sys.exit(0 if stat.S_ISDIR(st.st_mode) else 42)\n"
)


def _system_python3() -> str:
    return "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else "python3"


def read_service_file(
    path: str | Path,
    *,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> bytes | None:
    p = Path(path)
    need_sudo = False
    try:
        st = p.lstat()
    except FileNotFoundError:
        return None
    except PermissionError:
        if not allow_privilege_escalation:
            raise
        need_sudo = True
    if not need_sudo:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink forbidden: {p}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"expected regular file: {p}")
        try:
            return p.read_bytes()
        except PermissionError:
            if not allow_privilege_escalation:
                raise
            need_sudo = True
    cmd = [
        "sudo", *([] if interactive_sudo else ["-n"]), "-u", "mcview", "--",
        _system_python3(), "-I", "-c", _MCVIEW_READ_PY, str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=15)
    if proc.returncode == 0:
        return proc.stdout
    if proc.returncode == 40:
        return None
    if proc.returncode == 41:
        raise ValueError(f"symlink forbidden: {p}")
    if proc.returncode == 42:
        raise ValueError(f"expected regular file: {p}")
    raise PermissionError(f"unable to read protected file {p} via mcview service boundary: {proc.stderr.decode('utf-8', errors='replace').strip()}")


def service_dir_exists(
    path: str | Path,
    *,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> bool:
    p = Path(path)
    try:
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink forbidden: {p}")
        return stat.S_ISDIR(st.st_mode)
    except FileNotFoundError:
        return False
    except PermissionError:
        if not allow_privilege_escalation:
            raise
    cmd = [
        "sudo", *([] if interactive_sudo else ["-n"]), "-u", "mcview", "--",
        _system_python3(), "-I", "-c", _MCVIEW_DIR_PY, str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=15)
    if proc.returncode == 0:
        return True
    if proc.returncode in (40, 42):
        return False
    if proc.returncode == 41:
        raise ValueError(f"symlink forbidden: {p}")
    raise PermissionError(f"unable to inspect protected directory {p} via mcview service boundary")


def resolve_vm_config_path(
    install_dest: str | Path | None = None,
    vm_config: str | Path | None = None,
) -> Path:
    if vm_config is not None and str(vm_config).strip() != "":
        return Path(vm_config)
    env_cfg = os.environ.get("MEDCARE_VM_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg)
    dest_str = str(install_dest).strip() if install_dest else os.environ.get("MEDCARE_INSTALL_DEST", "").strip()
    inst_name = Path(dest_str).name if dest_str else "medcare"
    return Path(f"/etc/{inst_name}.json")


def load_vm_config(
    vm_config: str | Path | None,
    *,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> dict | None:
    if vm_config is None or str(vm_config).strip() == "":
        return None
    p = Path(vm_config)
    raw = read_service_file(
        p,
        allow_privilege_escalation=allow_privilege_escalation,
        interactive_sudo=interactive_sudo,
    )
    if raw is None:
        return None
    cfg = json.loads(raw.decode("utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"malformed VM config: {p}")
    raw_prof = cfg.get("profile")
    if raw_prof is not None and raw_prof != "":
        from . import profiles as prof_mod
        prof_mod.validate_slug(str(raw_prof))
    return cfg


def address(host):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host) or ".." in host:
        raise ValueError("expected IPv4 or DNS name")
    return host


def source(value):
    host, sep, path = value.partition(":")
    address(host)
    if not sep or not re.fullmatch(r"(/[a-zA-Z0-9._-]+)+", path) or set(path.split("/")) & {".", ".."}:
        raise ValueError("dedicated NFS export required")
    return value


def server_vm_files(export, bot_ip, pub, mount_where="/mnt/medcare", serve_cmd="/opt/medcare/serve", profile=None):
    source(export)
    ip = ipaddress.IPv4Address(bot_ip)
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError("specific source host required")
    key = Path(pub).read_text().strip()
    if not re.fullmatch(r"ssh-ed25519 [a-zA-Z0-9+/=]+(?: [^\r\n]*)?", key):
        raise ValueError("one Ed25519 public key only")
    subprocess.run(["ssh-keygen", "-lf", str(pub)], check=True, stdout=subprocess.DEVNULL)
    key = " ".join(key.split()[:2])
    unit_name = mount_where.strip("/").replace("/", "-") + ".mount"
    mount = f"""[Unit]
Description=MedCare private read only images
Wants=network-online.target
After=network-online.target

[Mount]
What={export}
Where={mount_where}
Type=nfs4
Options=ro,vers=4.1,hard,nodev,nosuid,noexec,_netdev
TimeoutSec=45

[Install]
WantedBy=multi-user.target
"""
    auth = f'restrict,from="{ip}",command="{serve_cmd}" {key}\n'
    vm_cfg = {"source": export, "mount": mount_where}
    if profile:
        from . import profiles as prof_mod
        vm_cfg["profile"] = prof_mod.validate_slug(profile)
    return {
        unit_name: mount,
        "authorized_keys": auth,
        "medcare.json": json.dumps(vm_cfg),
    }


def ssh_client(host, key, known, user="mcview", port=22, server_name="medcare"):
    host = address(host)
    files = [Path(p).resolve(strict=True) for p in (key, known)]
    if files[0].stat().st_mode & 0o077 or any(not p.is_file() or not re.fullmatch(r"[/a-zA-Z0-9_.-]+", str(p)) for p in files):
        raise ValueError("use dedicated private key and safe paths")
    target = host if port == 22 else f"[{host}]:{port}"
    subprocess.run(["ssh-keygen", "-F", target, "-f", str(files[1])], check=True, stdout=subprocess.DEVNULL)
    args = ["-F", "/dev/null", "-T", "-p", str(port), "-i", str(files[0])]
    for opt in ["BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none",
                "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=/dev/null",
                "UserKnownHostsFile=" + str(files[1]), "ClearAllForwardings=yes",
                "ConnectTimeout=10", "ServerAliveInterval=20", "ServerAliveCountMax=3"]:
        args += ["-o", opt]
    return {"mcpServers": {server_name: {"command": "/usr/bin/ssh", "args": args + [user + "@" + host]}}}


def local_client(patient_dir, python_executable=None, server_name="medcare", profile=None):
    raw_p = Path(patient_dir)
    if raw_p.is_symlink():
        raise ValueError(f"symlink forbidden: {patient_dir}")
    repo_root = raw_p.resolve(strict=True)
    from . import profiles as prof_mod
    eff_prof, pdir = prof_mod.resolve_profile(repo_root, profile)
    state_dir = prof_mod.default_state_dir(repo_root, eff_prof, pdir)
    records_file = state_dir / "records.json"
    py = os.path.abspath(python_executable or sys.executable)
    src_dir = str((ENGINE_ROOT / "src").resolve())
    env = {
        "PYTHONPATH": src_dir,
        "MEDCARE_PATIENT_DIR": str(repo_root),
        "MEDCARE_HOME": str(state_dir),
        "MEDCARE_RECORDS": str(records_file),
        "MEDCARE_SERVER_NAME": server_name,
    }
    if eff_prof is not None:
        env["MEDCARE_PROFILE"] = eff_prof
    return {
        "mcpServers": {
            server_name: {
                "command": py,
                "args": ["-B", "-s", "-m", "medcare_engine.server"],
                "env": env,
            }
        }
    }


MEDCARE_MANAGED_ENV_KEYS = (
    "PYTHONPATH",
    "MEDCARE_PATIENT_DIR",
    "MEDCARE_HOME",
    "MEDCARE_RECORDS",
    "MEDCARE_SERVER_NAME",
    "MEDCARE_PROFILE",
)


def to_codex_toml(config, server_name="medcare"):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(server_name)):
        raise ValueError(f"invalid Codex MCP server_name: {server_name!r}")
    spec = config["mcpServers"][server_name]
    lines = [
        f"[mcp_servers.{server_name}]",
        "command = " + json.dumps(spec["command"]),
        "args = " + json.dumps(spec["args"]),
        "startup_timeout_sec = 30",
        "tool_timeout_sec = 180",
    ]
    if spec.get("env"):
        lines.append(f"[mcp_servers.{server_name}.env]")
        for k, v in sorted(spec["env"].items()):
            lines.append(f"{k} = {json.dumps(v)}")
    return "\n".join(lines)


def _is_medcare_mcp_entry(sname: str, sdef: dict, *, target_server_name: str) -> bool:
    if sname == target_server_name:
        return True
    s_env = sdef.get("env") if isinstance(sdef.get("env"), dict) else {}
    if any(str(k).startswith("MEDCARE_") for k in s_env):
        return True
    s_args = sdef.get("args") if isinstance(sdef.get("args"), list) else []
    arg_blob = " ".join(str(a) for a in s_args)
    return "medcare_engine.server" in arg_blob or "/medcare/serve" in arg_blob


def _validate_existing_medcare_servers(
    servers: dict,
    *,
    target_server_name: str,
    expected_spec: dict,
    expected_patient_dir: str | Path | None,
) -> None:
    exp_env = expected_spec.get("env") if isinstance(expected_spec.get("env"), dict) else {}
    raw_exp_pdir = exp_env.get("MEDCARE_PATIENT_DIR") or expected_patient_dir
    if not raw_exp_pdir:
        return
    exp_pdir = str(Path(str(raw_exp_pdir)).resolve(strict=False))
    exp_prof = (
        (str(exp_env["MEDCARE_PROFILE"]).strip() or None)
        if ("MEDCARE_PROFILE" in exp_env and exp_env["MEDCARE_PROFILE"] is not None)
        else None
    )
    exp_home = str(Path(str(exp_env["MEDCARE_HOME"])).resolve(strict=False)) if exp_env.get("MEDCARE_HOME") else None
    exp_recs = str(Path(str(exp_env["MEDCARE_RECORDS"])).resolve(strict=False)) if exp_env.get("MEDCARE_RECORDS") else None

    for sname, sdef in servers.items():
        if not isinstance(sdef, dict) or not _is_medcare_mcp_entry(sname, sdef, target_server_name=target_server_name):
            continue
        has_binding_or_transport = bool(sdef.get("command") or sdef.get("args") or sdef.get("env"))
        if not has_binding_or_transport:
            continue
        s_env = sdef.get("env") if isinstance(sdef.get("env"), dict) else {}
        cur_pdir = str(Path(str(s_env["MEDCARE_PATIENT_DIR"])).resolve(strict=False)) if s_env.get("MEDCARE_PATIENT_DIR") else None
        cur_prof = (
            (str(s_env["MEDCARE_PROFILE"]).strip() or None)
            if ("MEDCARE_PROFILE" in s_env and s_env["MEDCARE_PROFILE"] is not None)
            else None
        )
        cur_home = str(Path(str(s_env["MEDCARE_HOME"])).resolve(strict=False)) if s_env.get("MEDCARE_HOME") else None
        cur_recs = str(Path(str(s_env["MEDCARE_RECORDS"])).resolve(strict=False)) if s_env.get("MEDCARE_RECORDS") else None

        if cur_pdir is None and cur_home is None and cur_recs is None:
            raise ValueError(
                f"MCP server {sname!r} has an unscoped/remote binding; refusing to bind {exp_pdir}"
            )
        if cur_pdir is not None and cur_pdir != exp_pdir:
            raise ValueError(
                f"MCP server {sname!r} is already bound to another case ({cur_pdir} != {exp_pdir}); refusing to expose multiple cases"
            )
        if cur_prof != exp_prof:
            raise ValueError(
                f"MCP server {sname!r} profile binding ({cur_prof!r}) conflicts with target profile ({exp_prof!r}); refusing cross-patient rebind"
            )
        if cur_home is not None and exp_home is not None and cur_home != exp_home:
            raise ValueError(
                f"MCP server {sname!r} state directory ({cur_home}) conflicts with target state ({exp_home}); refusing cross-patient rebind"
            )
        if cur_recs is not None and exp_recs is not None and cur_recs != exp_recs:
            raise ValueError(
                f"MCP server {sname!r} records path ({cur_recs}) conflicts with target records ({exp_recs}); refusing cross-patient rebind"
            )


_SAFE_PY_PRE_M_FLAGS = frozenset({"-B", "-s", "-u", "-P", "-O", "-OO"})
_FORBIDDEN_MCP_ENV_KEYS = frozenset({
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "PYTHONHOME",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "BASH_ENV",
    "_MEDCARE_MCP_CONFIG_PROBE",
})


def _stat_safe_owner_perms(p: Path, *, root_only: bool = False) -> bool:
    try:
        lst = p.lstat()
        st = p.stat()
    except OSError:
        return False
    if (st.st_mode & 0o022) != 0:
        return False
    if hasattr(os, "getuid"):
        allowed_uids = {0} if root_only else {os.getuid(), 0}
        if lst.st_uid not in allowed_uids or st.st_uid not in allowed_uids:
            return False
    return True


def _is_trusted_local_python_interpreter(cmd_p: Path, resolved_cmd: Path) -> bool:
    try:
        cand_entry = cmd_p.parent.resolve(strict=True) / cmd_p.name
    except OSError:
        return False

    for rt_py in (sys.executable, getattr(sys, "_base_executable", "")):
        if not rt_py:
            continue
        rt_p = Path(rt_py)
        if not rt_p.exists():
            continue
        try:
            rt_entry = rt_p.parent.resolve(strict=True) / rt_p.name
            rt_res = rt_p.resolve(strict=True)
        except OSError:
            continue
        if cand_entry == rt_entry:
            return True
        if cand_entry == rt_res and not (cand_entry.parent.parent / "pyvenv.cfg").exists():
            return True

    try:
        eng_venv = ENGINE_ROOT.resolve(strict=True) / ".venv"
    except OSError:
        eng_venv = None
    if eng_venv is not None and eng_venv.is_dir() and not eng_venv.is_symlink() and _stat_safe_owner_perms(eng_venv):
        for bdir_name in ("bin", "Scripts"):
            bdir = eng_venv / bdir_name
            if bdir.is_dir() and not bdir.is_symlink() and _stat_safe_owner_perms(bdir):
                try:
                    if cand_entry.parent == bdir.resolve(strict=True) and _stat_safe_owner_perms(cmd_p):
                        return True
                except OSError:
                    continue

    if str(cand_entry.parent) in ("/usr/bin", "/bin") and not cmd_p.parent.is_symlink():
        if (
            _stat_safe_owner_perms(cand_entry.parent, root_only=True)
            and _stat_safe_owner_perms(cmd_p, root_only=True)
            and _stat_safe_owner_perms(resolved_cmd, root_only=True)
            and not (cand_entry.parent.parent / "pyvenv.cfg").exists()
        ):
            return True
    return False


def _validate_effective_python_entrypoint_and_search_root(
    sname: str,
    sdef: dict,
    *,
    expected_spec: dict,
    exp_pdir: str,
) -> None:
    for net_key in ("url", "httpUrl", "sseUrl", "wsUrl"):
        if sdef.get(net_key):
            raise ValueError(
                f"MCP server {sname!r} uses non-local network transport ({net_key}); uncovered remote transport cannot pass local isolation"
            )
    transport = sdef.get("transport")
    if transport is not None and (
        not isinstance(transport, str)
        or transport != transport.strip()
        or transport.lower() not in ("", "stdio")
    ):
        raise ValueError(f"MCP server {sname!r} unsupported non-stdio transport {transport!r}")

    cmd = sdef.get("command")
    raw_args = sdef.get("args")
    if (
        not isinstance(cmd, str)
        or not cmd
        or cmd != cmd.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in cmd)
        or not isinstance(raw_args, list)
    ):
        raise ValueError(f"MCP server {sname!r} lacks valid raw executable command/args")

    cmd_p = Path(cmd)
    if not cmd_p.is_absolute() or ".." in cmd_p.parts:
        raise ValueError(f"MCP server {sname!r} command must be an absolute path without '..': {cmd!r}")
    if not os.path.isfile(cmd_p) or not os.access(cmd_p, os.X_OK):
        raise ValueError(f"MCP server {sname!r} command is not an existing executable binary: {cmd!r}")
    py_name_re = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
    resolved_cmd = cmd_p.resolve(strict=True)
    if not py_name_re.match(cmd_p.name) or not py_name_re.match(resolved_cmd.name):
        raise ValueError(
            f"MCP server {sname!r} command {cmd!r} is not a direct Python interpreter entrypoint"
        )

    if any(not isinstance(a, str) for a in raw_args):
        raise ValueError(f"MCP server {sname!r} args must all be strings")
    if any(
        not a or a != a.strip() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in a)
        for a in raw_args
    ):
        raise ValueError(
            f"MCP server {sname!r} args contain empty, whitespace-padded, or invalid raw element(s): {raw_args!r}"
        )
    arg_strs = list(raw_args)
    if "-m" not in arg_strs:
        raise ValueError(
            f"MCP server {sname!r} does not launch via '-m medcare_engine.server' (remote/custom transport requires separate VM audit)"
        )
    m_idx = arg_strs.index("-m")
    pre_flags = arg_strs[:m_idx]
    post_args = arg_strs[m_idx + 1:]
    pypath_ignoring = [
        f for f in pre_flags
        if f in ("-I", "-E") or (f.startswith("-") and not f.startswith("--") and any(c in f[1:] for c in ("I", "E")))
    ]
    if pypath_ignoring:
        raise ValueError(
            f"MCP server {sname!r} passes Python flag(s) {pypath_ignoring} that ignore PYTHONPATH, breaking engine module resolution"
        )
    bad_flags = [f for f in pre_flags if f not in _SAFE_PY_PRE_M_FLAGS]
    if bad_flags:
        raise ValueError(f"MCP server {sname!r} contains disallowed interpreter arguments before -m: {bad_flags}")
    if "-s" not in pre_flags:
        raise ValueError(f"MCP server {sname!r} missing '-s' user-site isolation flag before -m")
    if post_args != ["medcare_engine.server"]:
        raise ValueError(
            f"MCP server {sname!r} effective module entrypoint must be ['medcare_engine.server'], got {post_args!r}"
        )

    s_env = sdef.get("env")
    if not isinstance(s_env, dict):
        raise ValueError(f"MCP server {sname!r} missing required isolated env mapping")
    bad_env = sorted(k for k in s_env if str(k) in _FORBIDDEN_MCP_ENV_KEYS)
    if bad_env:
        raise ValueError(f"MCP server {sname!r} defines forbidden module/loader injection env key(s): {bad_env}")

    exp_env = expected_spec.get("env") if isinstance(expected_spec.get("env"), dict) else {}
    exp_src = Path(str(exp_env.get("PYTHONPATH") or (ENGINE_ROOT / "src"))).resolve(strict=True)
    raw_pypath = s_env.get("PYTHONPATH")
    if not isinstance(raw_pypath, str) or not raw_pypath or raw_pypath != raw_pypath.strip():
        raise ValueError(f"MCP server {sname!r} missing or whitespace-padded local isolation env key 'PYTHONPATH'")
    raw_segments = raw_pypath.split(os.pathsep)
    if any(not seg or seg != seg.strip() or seg == "." for seg in raw_segments):
        raise ValueError(f"MCP server {sname!r} PYTHONPATH contains empty, whitespace-padded, or relative '.' segment")
    resolved_segments: list[Path] = []
    for seg in raw_segments:
        sp = Path(seg)
        if not sp.is_absolute() or ".." in sp.parts:
            raise ValueError(f"MCP server {sname!r} PYTHONPATH entry must be absolute without '..': {seg!r}")
        cur = Path(sp.anchor)
        for idx_pt, part in enumerate(sp.parts[1:]):
            cur = cur / part
            if cur.is_symlink():
                if sys.platform == "darwin" and idx_pt == 0 and part in ("var", "tmp", "etc"):
                    cur = cur.resolve(strict=True)
                    continue
                raise ValueError(f"MCP server {sname!r} symlink forbidden in PYTHONPATH component: {cur}")
        if not cur.is_dir():
            raise ValueError(f"MCP server {sname!r} PYTHONPATH directory does not exist: {sp}")
        resolved_segments.append(cur.resolve(strict=True))

    if resolved_segments != [exp_src]:
        raise ValueError(
            f"MCP server {sname!r} effective PYTHONPATH {[str(x) for x in resolved_segments]} != expected engine root {[str(exp_src)]}"
        )
    srv_entry = exp_src / "medcare_engine" / "server.py"
    if srv_entry.is_symlink() or not srv_entry.is_file():
        raise ValueError(f"MCP server {sname!r} module entrypoint missing or symlinked at {srv_entry}")

    eff_cwd: str | None = None
    for cwd_key in ("cwd", "workingDirectory", "working_directory"):
        if cwd_key in sdef and sdef[cwd_key] is not None:
            raw_cwd = sdef[cwd_key]
            if not isinstance(raw_cwd, str) or not raw_cwd or raw_cwd != raw_cwd.strip():
                raise ValueError(f"MCP server {sname!r} invalid {cwd_key}: {raw_cwd!r}")
            cwd_p = Path(raw_cwd)
            if not cwd_p.is_absolute() or ".." in cwd_p.parts or cwd_p.is_symlink() or not cwd_p.is_dir():
                raise ValueError(f"MCP server {sname!r} invalid {cwd_key}: {sdef[cwd_key]!r}")
            cwd_res = cwd_p.resolve(strict=True)
            if str(cwd_res) not in (exp_pdir, str(ENGINE_ROOT.resolve(strict=True))):
                raise ValueError(f"MCP server {sname!r} {cwd_key} ({cwd_res}) outside bound workspace/engine")
            if (cwd_res / "medcare_engine").exists() or (cwd_res / "medcare_engine.py").exists():
                raise ValueError(f"MCP server {sname!r} {cwd_key} ({cwd_res}) shadows medcare_engine package")
            eff_cwd = str(cwd_res)

    if not _is_trusted_local_python_interpreter(cmd_p, resolved_cmd):
        raise ValueError(
            f"MCP server {sname!r} command {cmd!r} is outside trusted Python interpreters; refusing to execute untrusted external binary"
        )

    probe_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("PYTHON", "MEDCARE_", "LD_", "DYLD_"))
    }
    probe_env.update({str(k): str(v) for k, v in s_env.items() if v is not None})
    probe_env["PYTHONDONTWRITEBYTECODE"] = "1"
    probe_env["_MEDCARE_MCP_CONFIG_PROBE"] = "1"
    run_cwd = eff_cwd or (exp_pdir if Path(exp_pdir).is_dir() else str(ENGINE_ROOT))
    proc = subprocess.run(
        [cmd, *raw_args],
        stdin=subprocess.DEVNULL,
        env=probe_env,
        cwd=run_cwd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError(
            f"MCP server {sname!r} effective launch configuration failed under raw argv (exit {proc.returncode})"
        )
    p_info = json.loads(proc.stdout.strip().splitlines()[-1])
    if (p_info.get("argv") or [None])[1:] != []:
        raise ValueError(
            f"MCP server {sname!r} forwarded unexpected trailing argv to medcare_engine.server: {p_info.get('argv')}"
        )
    norm_sys_path = [str(Path(p).resolve(strict=False)) for p in (p_info.get("sys_path") or []) if p]
    if str(exp_src) not in norm_sys_path:
        raise ValueError(
            f"MCP server {sname!r} effective sys.path omits expected engine root {str(exp_src)!r}"
        )
    got_origin = p_info.get("origin")
    if not got_origin or Path(str(got_origin)).resolve(strict=True) != srv_entry.resolve(strict=True):
        raise ValueError(
            f"MCP server {sname!r} effective medcare_engine.server resolves to {got_origin!r} != {str(srv_entry)!r}"
        )


def validate_complete_local_mcp_servers(
    servers: dict,
    *,
    target_server_name: str,
    expected_spec: dict,
    expected_patient_dir: str | Path | None,
) -> int:
    if not isinstance(servers, dict):
        raise ValueError("MCP servers table must be a mapping")
    _validate_existing_medcare_servers(
        servers,
        target_server_name=target_server_name,
        expected_spec=expected_spec,
        expected_patient_dir=expected_patient_dir,
    )
    exp_env = expected_spec.get("env") if isinstance(expected_spec.get("env"), dict) else {}
    exp_pdir = str(Path(str(exp_env.get("MEDCARE_PATIENT_DIR") or expected_patient_dir)).resolve(strict=False))
    exp_home = str(Path(str(exp_env["MEDCARE_HOME"])).resolve(strict=False)) if exp_env.get("MEDCARE_HOME") else None
    exp_recs = str(Path(str(exp_env["MEDCARE_RECORDS"])).resolve(strict=False)) if exp_env.get("MEDCARE_RECORDS") else None
    exp_prof = (
        (str(exp_env["MEDCARE_PROFILE"]).strip() or None)
        if ("MEDCARE_PROFILE" in exp_env and exp_env["MEDCARE_PROFILE"] is not None)
        else None
    )

    matched = 0
    active = 0
    for sname, sdef in servers.items():
        if not isinstance(sdef, dict) or not _is_medcare_mcp_entry(sname, sdef, target_server_name=target_server_name):
            continue
        matched += 1
        if sdef.get("enabled") is False:
            continue
        _validate_effective_python_entrypoint_and_search_root(
            sname, sdef, expected_spec=expected_spec, exp_pdir=exp_pdir
        )
        s_env = sdef["env"]
        for req_k in ("PYTHONPATH", "MEDCARE_PATIENT_DIR", "MEDCARE_HOME", "MEDCARE_RECORDS"):
            if not isinstance(s_env.get(req_k), str) or not s_env[req_k] or s_env[req_k] != s_env[req_k].strip():
                raise ValueError(f"MCP server {sname!r} missing or whitespace-padded local isolation env key {req_k!r}")
        if "MEDCARE_PROFILE" in s_env and s_env["MEDCARE_PROFILE"] is not None:
            if not isinstance(s_env["MEDCARE_PROFILE"], str) or s_env["MEDCARE_PROFILE"] != s_env["MEDCARE_PROFILE"].strip():
                raise ValueError(f"MCP server {sname!r} invalid whitespace-padded MEDCARE_PROFILE {s_env['MEDCARE_PROFILE']!r}")
        cur_pdir = str(Path(str(s_env["MEDCARE_PATIENT_DIR"])).resolve(strict=False))
        cur_home = str(Path(str(s_env["MEDCARE_HOME"])).resolve(strict=False))
        cur_recs = str(Path(str(s_env["MEDCARE_RECORDS"])).resolve(strict=False))
        cur_prof = (
            (str(s_env["MEDCARE_PROFILE"]).strip() or None)
            if ("MEDCARE_PROFILE" in s_env and s_env["MEDCARE_PROFILE"] is not None)
            else None
        )
        if cur_pdir != exp_pdir:
            raise ValueError(f"MCP server {sname!r} MEDCARE_PATIENT_DIR mismatch ({cur_pdir} != {exp_pdir})")
        if exp_home is not None and cur_home != exp_home:
            raise ValueError(f"MCP server {sname!r} MEDCARE_HOME mismatch ({cur_home} != {exp_home})")
        if exp_recs is not None and cur_recs != exp_recs:
            raise ValueError(f"MCP server {sname!r} MEDCARE_RECORDS mismatch ({cur_recs} != {exp_recs})")
        if cur_prof != exp_prof:
            raise ValueError(f"MCP server {sname!r} MEDCARE_PROFILE mismatch ({cur_prof!r} != {exp_prof!r})")
        active += 1

    if matched == 0:
        raise ValueError("no MedCare MCP server entry present in configuration")
    if active == 0:
        raise ValueError("all MedCare MCP server entries are disabled (enabled=false)")
    return active


def merge_json_mcp_config(
    existing_bytes: bytes | None,
    new_cfg: dict,
    *,
    server_name: str = "medcare",
    expected_patient_dir: str | Path | None = None,
    strict_any_medcare_server: bool = True,
) -> bytes:
    if existing_bytes is None or not existing_bytes.strip():
        return (json.dumps(new_cfg, indent=2) + "\n").encode("utf-8")
    try:
        doc = json.loads(existing_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"malformed existing MCP JSON config: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("existing MCP JSON config must be a JSON object")
    servers = doc.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("existing mcpServers field must be a JSON object")
    new_spec = new_cfg["mcpServers"][server_name]
    _validate_existing_medcare_servers(
        servers, target_server_name=server_name, expected_spec=new_spec, expected_patient_dir=expected_patient_dir
    )
    old_spec = servers.get(server_name)
    if isinstance(old_spec, dict):
        merged_entry = dict(old_spec)
        merged_entry["command"] = new_spec["command"]
        merged_entry["args"] = new_spec["args"]
        if new_spec.get("env") or isinstance(old_spec.get("env"), dict):
            old_env = {
                k: v for k, v in (old_spec.get("env") if isinstance(old_spec.get("env"), dict) else {}).items()
                if k not in MEDCARE_MANAGED_ENV_KEYS
            }
            old_env.update(new_spec.get("env") or {})
            merged_entry["env"] = old_env
    else:
        merged_entry = new_spec
    merged_servers = dict(servers)
    merged_servers[server_name] = merged_entry
    merged_doc = dict(doc)
    merged_doc["mcpServers"] = merged_servers
    return (json.dumps(merged_doc, indent=2) + "\n").encode("utf-8")


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def _toml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, list):
        return "[" + ", ".join(_toml_scalar(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(ik)} = {_toml_scalar(iv)}" for ik, iv in v.items()) + " }"
    raise TypeError(f"unsupported TOML value type: {type(v)!r}")


def _header_key_path(line: str) -> list[str] | None:
    s = line.strip()
    if not s.startswith("["):
        return None
    try:
        parsed = tomllib.loads(s + "\n")
    except Exception:
        return None
    path: list[str] = []
    cur = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        k, nxt = next(iter(cur.items()))
        path.append(k)
        if isinstance(nxt, list) and len(nxt) == 1 and isinstance(nxt[0], dict):
            cur = nxt[0]
        else:
            cur = nxt
    return path or None


def _advance_toml_lex(line: str, state: dict) -> tuple[int | None, int | None]:
    """Advance multiline-string & bracket state across `line`; return (eq_idx, comment_idx) at top-level depth."""
    i, n = 0, len(line)
    eq_idx: int | None = None
    comment_idx: int | None = None
    while i < n:
        ml = state["ml"]
        if ml is not None:
            if ml == '"""':
                if line[i] == "\\":
                    i += 2
                    continue
                if line.startswith('"""', i):
                    j = i + 3
                    while j < n and line[j] == '"' and (j - i) < 5:
                        j += 1
                    state["ml"] = None
                    i = j
                    continue
            else:
                if line.startswith("'''", i):
                    j = i + 3
                    while j < n and line[j] == "'" and (j - i) < 5:
                        j += 1
                    state["ml"] = None
                    i = j
                    continue
            i += 1
            continue

        ch = line[i]
        if line.startswith('"""', i):
            state["ml"] = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            state["ml"] = "'''"
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                elif line[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == "'":
            i += 1
            while i < n and line[i] != "'":
                i += 1
            i += 1
            continue
        if ch == "#":
            if state["depth"] == 0 and comment_idx is None:
                comment_idx = i
            break
        if ch in "[{":
            state["depth"] += 1
        elif ch in "]}" and state["depth"] > 0:
            state["depth"] -= 1
        elif ch == "=" and state["depth"] == 0 and eq_idx is None:
            eq_idx = i
        i += 1
    return eq_idx, comment_idx


def _parse_lhs_key_path(lhs: str) -> list[str]:
    parsed = tomllib.loads(f"{lhs} = 0\n")
    path: list[str] = []
    cur = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        k, cur = next(iter(cur.items()))
        path.append(k)
    return path


def _scan_toml_sections(txt: str) -> list[dict]:
    raw_lines = txt.splitlines(keepends=True)
    sections: list[dict] = [{"header_path": [], "header_line": "", "items": []}]
    state = {"ml": None, "depth": 0}
    idx = 0
    while idx < len(raw_lines):
        line = raw_lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            sections[-1]["items"].append({"kind": "raw", "lines": [line]})
            idx += 1
            continue
        if stripped.startswith("["):
            hpath = _header_key_path(line)
            if hpath is not None:
                sections.append({"header_path": hpath, "header_line": line, "items": []})
                idx += 1
                continue
        eq_idx, comment_idx = _advance_toml_lex(line, state)
        stmt_lines = [line]
        last_comment_idx = comment_idx
        idx += 1
        while idx < len(raw_lines) and (state["ml"] is not None or state["depth"] > 0):
            nxt = raw_lines[idx]
            _, c_idx = _advance_toml_lex(nxt, state)
            stmt_lines.append(nxt)
            last_comment_idx = c_idx
            idx += 1
        kpath = _parse_lhs_key_path(line[:eq_idx].strip()) if eq_idx is not None else []
        inline_comment = ""
        if last_comment_idx is not None and state["ml"] is None and state["depth"] == 0:
            inline_comment = stmt_lines[-1][last_comment_idx:].rstrip("\r\n")
        sections[-1]["items"].append({
            "kind": "kv",
            "key_path": kpath,
            "lines": stmt_lines,
            "inline_comment": inline_comment,
        })
    return sections


def _insert_items_before_trailing_blanks(items: list[dict], new_lines: list[str]) -> None:
    if not new_lines:
        return
    pos = len(items)
    while pos > 0 and items[pos - 1]["kind"] == "raw" and not items[pos - 1]["lines"][0].strip():
        pos -= 1
    for ln in new_lines:
        items.insert(pos, {"kind": "raw", "lines": [ln]})
        pos += 1


def merge_codex_config_toml(
    existing_bytes: bytes | None,
    new_cfg: dict,
    *,
    server_name: str = "medcare",
    expected_patient_dir: str | Path | None = None,
) -> bytes:
    block = to_codex_toml(new_cfg, server_name=server_name)
    spec = new_cfg["mcpServers"][server_name]
    if existing_bytes is None or not existing_bytes.strip():
        return (block + "\n").encode("utf-8")
    try:
        existing_txt = existing_bytes.decode("utf-8")
        before = tomllib.loads(existing_txt)
    except Exception as exc:
        raise ValueError(f"malformed existing .codex/config.toml: {exc}") from exc

    mcp_tbl = before.get("mcp_servers")
    if mcp_tbl is not None and not isinstance(mcp_tbl, dict):
        raise ValueError("existing .codex/config.toml mcp_servers must be a table")
    if isinstance(mcp_tbl, dict):
        _validate_existing_medcare_servers(
            mcp_tbl, target_server_name=server_name, expected_spec=spec, expected_patient_dir=expected_patient_dir
        )

    old_srv = copy.deepcopy((mcp_tbl or {}).get(server_name)) if isinstance((mcp_tbl or {}).get(server_name), dict) else {}
    old_env = old_srv.get("env") if isinstance(old_srv.get("env"), dict) else {}
    desired_env = {k: v for k, v in old_env.items() if k not in MEDCARE_MANAGED_ENV_KEYS}
    desired_env.update(spec.get("env") or {})

    expected_srv = dict(old_srv)
    expected_srv["command"] = spec["command"]
    expected_srv["args"] = spec["args"]
    expected_srv.setdefault("startup_timeout_sec", 30)
    expected_srv.setdefault("tool_timeout_sec", 180)
    if desired_env:
        expected_srv["env"] = desired_env
    else:
        expected_srv.pop("env", None)
    expected_after = copy.deepcopy(before)
    expected_after.setdefault("mcp_servers", {})[server_name] = expected_srv

    nl = "\r\n" if "\r\n" in existing_txt else "\n"
    sections = _scan_toml_sections(existing_txt)
    srv_path = ["mcp_servers", server_name]
    env_path = ["mcp_servers", server_name, "env"]
    descendant_subkeys = {
        sec["header_path"][2]
        for sec in sections
        if len(sec["header_path"]) >= 3 and sec["header_path"][:2] == srv_path and sec["header_path"][2] != "env"
    }

    # Strip only inline server table or MedCare-owned dotted definitions outside dedicated [mcp_servers.<server_name>] sections
    for sec in sections:
        hp = sec["header_path"]
        if hp in ([], ["mcp_servers"]):
            filtered = []
            for it in sec["items"]:
                if it["kind"] == "kv":
                    full_kp = [*hp, *it["key_path"]]
                    if full_kp[:2] == srv_path and (
                        len(full_kp) == 2 or full_kp[2] in ("command", "args", "startup_timeout_sec", "tool_timeout_sec", "env")
                    ):
                        continue
                filtered.append(it)
            sec["items"] = filtered

    srv_sec = next((s for s in sections if s["header_path"] == srv_path), None)
    env_sec = next((s for s in sections if s["header_path"] == env_path), None)

    def _fmt_kv(k: str, val, comment: str = "") -> str:
        sfx = f"  {comment}" if comment else ""
        return f"{_toml_key(k)} = {_toml_scalar(val)}{sfx}{nl}"

    if srv_sec is not None:
        seen_main: set[str] = set()
        new_items: list[dict] = []
        for it in srv_sec["items"]:
            if it["kind"] != "kv":
                new_items.append(it)
                continue
            kp = it["key_path"]
            if kp and kp[0] == "env":
                continue
            if len(kp) == 1 and kp[0] in ("command", "args"):
                seen_main.add(kp[0])
                new_items.append({"kind": "raw", "lines": [_fmt_kv(kp[0], expected_srv[kp[0]], it["inline_comment"])]})
            else:
                if kp:
                    seen_main.add(kp[0])
                new_items.append(it)
        srv_sec["items"] = new_items
        missing_main = []
        for req_k in ("command", "args", "startup_timeout_sec", "tool_timeout_sec"):
            if req_k not in seen_main:
                missing_main.append(_fmt_kv(req_k, expected_srv[req_k]))
        for extra_k, extra_v in expected_srv.items():
            if (
                extra_k not in ("command", "args", "startup_timeout_sec", "tool_timeout_sec", "env")
                and extra_k not in seen_main
                and extra_k not in descendant_subkeys
                and not isinstance(extra_v, dict)
            ):
                missing_main.append(_fmt_kv(extra_k, extra_v))
        _insert_items_before_trailing_blanks(srv_sec["items"], missing_main)
    else:
        srv_lines = [_fmt_kv("command", expected_srv["command"]), _fmt_kv("args", expected_srv["args"])]
        for k in ("startup_timeout_sec", "tool_timeout_sec"):
            srv_lines.append(_fmt_kv(k, expected_srv[k]))
        for extra_k, extra_v in expected_srv.items():
            if (
                extra_k not in ("command", "args", "startup_timeout_sec", "tool_timeout_sec", "env")
                and extra_k not in descendant_subkeys
                and not isinstance(extra_v, dict)
            ):
                srv_lines.append(_fmt_kv(extra_k, extra_v))
        first_desc_idx = next(
            (i for i, s in enumerate(sections) if len(s["header_path"]) >= 3 and s["header_path"][:2] == srv_path),
            None,
        )
        srv_sec = {
            "header_path": srv_path,
            "header_line": f"[mcp_servers.{_toml_key(server_name)}]{nl}",
            "items": [{"kind": "raw", "lines": [ln]} for ln in srv_lines],
        }
        if first_desc_idx is not None:
            prev_sec = sections[first_desc_idx - 1]
            if prev_sec["header_line"] or prev_sec["items"]:
                prev_sec["items"].append({"kind": "raw", "lines": [nl]})
            srv_sec["items"].append({"kind": "raw", "lines": [nl]})
            sections.insert(first_desc_idx, srv_sec)
        else:
            if sections and (sections[-1]["header_line"] or sections[-1]["items"]):
                sections[-1]["items"].append({"kind": "raw", "lines": [nl]})
            sections.append(srv_sec)

    if desired_env:
        if env_sec is not None:
            seen_env: set[str] = set()
            new_env_items: list[dict] = []
            for it in env_sec["items"]:
                if it["kind"] != "kv":
                    new_env_items.append(it)
                    continue
                kp = it["key_path"]
                if len(kp) == 1 and kp[0] in MEDCARE_MANAGED_ENV_KEYS:
                    if kp[0] in desired_env:
                        seen_env.add(kp[0])
                        new_env_items.append({"kind": "raw", "lines": [_fmt_kv(kp[0], desired_env[kp[0]], it["inline_comment"])]})
                else:
                    if len(kp) == 1:
                        seen_env.add(kp[0])
                    new_env_items.append(it)
            env_sec["items"] = new_env_items
            missing_env = [_fmt_kv(ek, desired_env[ek]) for ek in sorted(desired_env) if ek not in seen_env]
            _insert_items_before_trailing_blanks(env_sec["items"], missing_env)
        else:
            srv_idx = sections.index(srv_sec)
            srv_sec["items"].append({"kind": "raw", "lines": [nl]})
            env_sec = {
                "header_path": env_path,
                "header_line": f"[mcp_servers.{_toml_key(server_name)}.env]{nl}",
                "items": [{"kind": "raw", "lines": [_fmt_kv(ek, desired_env[ek])]} for ek in sorted(desired_env)],
            }
            sections.insert(srv_idx + 1, env_sec)
    elif env_sec is not None:
        sections.remove(env_sec)

    out_chunks: list[str] = []
    for sec in sections:
        if sec["header_line"]:
            if out_chunks and not out_chunks[-1].endswith(("\n", "\r")):
                out_chunks.append(nl)
            out_chunks.append(sec["header_line"])
        for it in sec["items"]:
            out_chunks.extend(it["lines"])
    merged_txt = "".join(out_chunks)
    if not merged_txt.endswith(("\n", "\r")):
        merged_txt += nl
    try:
        after = tomllib.loads(merged_txt)
    except Exception as exc:
        raise ValueError(f"unable to merge .codex/config.toml safely without stripping comments: {exc}") from exc
    if after != expected_after:
        raise ValueError("Codex .codex/config.toml merge post-condition mismatch (unsupported inline/dotted table layout)")
    return merged_txt.encode("utf-8")
