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


def merge_json_mcp_config(
    existing_bytes: bytes | None,
    new_cfg: dict,
    *,
    server_name: str = "medcare",
    expected_patient_dir: str | Path | None = None,
    strict_any_medcare_server: bool = False,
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
    exp_pdir = str(Path(expected_patient_dir).resolve(strict=False)) if expected_patient_dir else None
    if exp_pdir:
        for sname, sdef in servers.items():
            if not isinstance(sdef, dict):
                continue
            s_env = sdef.get("env") if isinstance(sdef.get("env"), dict) else {}
            bound = s_env.get("MEDCARE_PATIENT_DIR")
            if bound and (sname == server_name or strict_any_medcare_server):
                if str(Path(str(bound)).resolve(strict=False)) != exp_pdir:
                    raise ValueError(
                        f"MCP config server {sname!r} is already bound to another case ({bound} != {exp_pdir}); refusing to rebind"
                    )
    merged_servers = dict(servers)
    merged_servers[server_name] = new_cfg["mcpServers"][server_name]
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
        if v and all(isinstance(x, dict) for x in v):
            raise TypeError("array of tables handled at table level")
        return "[" + ", ".join(_toml_scalar(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(ik)} = {_toml_scalar(iv)}" for ik, iv in v.items()) + " }"
    raise TypeError(f"unsupported TOML value type: {type(v)!r}")


def _dump_toml_doc(data: dict) -> str:
    out: list[str] = []

    def _emit_table(prefix: list[str], tbl: dict) -> None:
        scalars, subtables, aot = [], [], []
        for k, v in tbl.items():
            if isinstance(v, dict):
                subtables.append((k, v))
            elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                aot.append((k, v))
            else:
                scalars.append((k, v))
        if prefix and (scalars or (not subtables and not aot)):
            if out:
                out.append("")
            out.append("[" + ".".join(_toml_key(p) for p in prefix) + "]")
        for k, v in scalars:
            out.append(f"{_toml_key(k)} = {_toml_scalar(v)}")
        for k, v in subtables:
            _emit_table([*prefix, k], v)
        for k, items in aot:
            hdr = "[[" + ".".join(_toml_key(p) for p in [*prefix, k]) + "]]"
            for item in items:
                if out:
                    out.append("")
                out.append(hdr)
                _emit_table([], item)

    _emit_table([], data)
    return "\n".join(out) + "\n"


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


def merge_codex_config_toml(
    existing_bytes: bytes | None,
    new_cfg: dict,
    *,
    server_name: str = "medcare",
    expected_patient_dir: str | Path | None = None,
) -> bytes:
    block = to_codex_toml(new_cfg, server_name=server_name)
    new_srv_doc = tomllib.loads(block + "\n")["mcp_servers"][server_name]
    if existing_bytes is None or not existing_bytes.strip():
        return (block + "\n").encode("utf-8")
    try:
        existing_txt = existing_bytes.decode("utf-8")
        before = tomllib.loads(existing_txt)
    except Exception as exc:
        raise ValueError(f"malformed existing .codex/config.toml: {exc}") from exc
    exp_pdir = str(Path(expected_patient_dir).resolve(strict=False)) if expected_patient_dir else None
    mcp_tbl = before.get("mcp_servers")
    if mcp_tbl is not None and not isinstance(mcp_tbl, dict):
        raise ValueError("existing .codex/config.toml mcp_servers must be a table")
    if exp_pdir and isinstance(mcp_tbl, dict):
        old_srv = mcp_tbl.get(server_name)
        if isinstance(old_srv, dict) and isinstance(old_srv.get("env"), dict):
            bound = old_srv["env"].get("MEDCARE_PATIENT_DIR")
            if bound and str(Path(str(bound)).resolve(strict=False)) != exp_pdir:
                raise ValueError(
                    f".codex/config.toml mcp_servers.{server_name} is already bound to another case ({bound} != {exp_pdir}); refusing to rebind"
                )
    expected_after = copy.deepcopy(before)
    expected_after.setdefault("mcp_servers", {})[server_name] = new_srv_doc

    kept_lines: list[str] = []
    skip_section = False
    for raw_line in existing_txt.splitlines():
        hpath = _header_key_path(raw_line)
        if hpath is not None:
            skip_section = len(hpath) >= 2 and hpath[0] == "mcp_servers" and hpath[1] == server_name
        if not skip_section:
            kept_lines.append(raw_line)
    prefix_txt = "\n".join(kept_lines).rstrip()
    candidate = (f"{prefix_txt}\n\n{block}\n" if prefix_txt else f"{block}\n")
    try:
        if tomllib.loads(candidate) == expected_after:
            return candidate.encode("utf-8")
    except Exception:
        pass
    fallback = _dump_toml_doc(expected_after)
    if tomllib.loads(fallback) != expected_after:
        raise RuntimeError("Codex TOML merge verification failed")
    return fallback.encode("utf-8")
