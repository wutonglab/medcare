"""Generate MCP configurations for local single-machine mode or restricted-SSH VM mode."""
import ipaddress, json, os, re, stat, subprocess, sys
from pathlib import Path
from .viewer import ENGINE_ROOT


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


def load_vm_config(vm_config: str | Path | None) -> dict | None:
    if vm_config is None or str(vm_config).strip() == "":
        return None
    p = Path(vm_config)
    try:
        st = p.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"symlink forbidden for VM config: {p}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"VM config must be a regular file: {p}")
    raw = p.read_bytes()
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
