"""Optional plugin discovery, configuration, and dynamic MCP tool registration.

Core MedCare runs 100% on CPU virtual machines with zero GPU dependencies.
Optional compute plugins (such as `plugins/gpu`) are loaded ONLY when explicitly enabled.
"""
import importlib, json, os, re, sys, tempfile
from pathlib import Path
from . import viewer

PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def plugins_root() -> Path:
    env_dir = os.environ.get("MEDCARE_PLUGINS_DIR", "").strip()
    return Path(env_dir).resolve() if env_dir else (viewer.ENGINE_ROOT / "plugins").resolve()


def discover_plugins() -> dict[str, dict]:
    root = plugins_root()
    found = {}
    if not root.is_dir():
        return found
    for sub in sorted(root.iterdir()):
        manifest = sub / "plugin.json"
        if sub.is_dir() and not sub.is_symlink() and manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            name = str(data.get("name") or sub.name).strip()
            if PLUGIN_NAME_RE.fullmatch(name):
                found[name] = dict(data, name=name, path=str(sub))
    return found


def resolve_gpu_config(plugin_cfg: dict | None = None) -> dict:
    p = dict(plugin_cfg or {})
    return {
        "ssh": os.environ.get("MEDCARE_GPU_SSH", p.get("ssh", "")).strip(),
        "ssh_key": os.environ.get("MEDCARE_GPU_SSH_KEY", p.get("ssh_key", "")).strip(),
        "known_hosts": os.environ.get("MEDCARE_GPU_KNOWN_HOSTS", p.get("known_hosts", "")).strip(),
        "ssh_port": str(os.environ.get("MEDCARE_GPU_SSH_PORT", p.get("ssh_port", ""))).strip(),
        "remote_cmd": os.environ.get("MEDCARE_GPU_REMOTE_CMD", p.get("remote_cmd", "")).strip(),
    }


def resolve_effective_gpu_target(state_plugins_obj: dict | None = None) -> dict:
    enabled: list[str] = []
    configs: dict[str, dict] = {}
    if isinstance(state_plugins_obj, dict):
        for n in state_plugins_obj.get("enabled") or []:
            if PLUGIN_NAME_RE.fullmatch(str(n)) and str(n) not in enabled:
                enabled.append(str(n))
        for k, v in (state_plugins_obj.get("configs") or {}).items():
            if isinstance(v, dict):
                configs[str(k)] = dict(v)

    vm_cfg_path = os.environ.get("MEDCARE_VM_CONFIG", "").strip()
    if vm_cfg_path and Path(vm_cfg_path).is_file():
        try:
            vc = json.loads(Path(vm_cfg_path).read_text(encoding="utf-8"))
            for n in vc.get("plugins", []):
                if PLUGIN_NAME_RE.fullmatch(str(n)) and str(n) not in enabled:
                    enabled.append(str(n))
            for k, v in (vc.get("plugin_configs") or {}).items():
                if isinstance(v, dict):
                    configs.setdefault(str(k), {}).update(v)
            if "gpu_ssh" in vc:
                g_vc = configs.setdefault("gpu", {})
                for fk, tk in (
                    ("gpu_ssh", "ssh"),
                    ("gpu_ssh_key", "ssh_key"),
                    ("gpu_known_hosts", "known_hosts"),
                    ("gpu_ssh_port", "ssh_port"),
                    ("gpu_remote_cmd", "remote_cmd"),
                ):
                    if vc.get(fk):
                        g_vc.setdefault(tk, str(vc[fk]))
        except Exception:
            pass

    env_p = os.environ.get("MEDCARE_PLUGINS", "").strip()
    if env_p:
        if env_p.lower() in ("none", "off", "0"):
            enabled = []
        else:
            for tok in [x.strip() for x in env_p.split(",") if x.strip()]:
                if PLUGIN_NAME_RE.fullmatch(tok) and tok not in enabled:
                    enabled.append(tok)

    avail = discover_plugins()
    has_gpu_dir = "gpu" in avail
    gcfg = resolve_gpu_config(configs.get("gpu"))
    return {
        "plugin_dir_present": has_gpu_dir,
        "plugin_enabled": "gpu" in enabled,
        "gpu_config": gcfg,
        "ssh_target": gcfg["ssh"],
        "is_remote_ssh": bool(has_gpu_dir and gcfg["ssh"]),
    }


def _local_plugin_state_file() -> Path:
    return viewer.home() / "plugins.json"


def read_plugin_config() -> dict:
    enabled: list[str] = []
    configs: dict[str, dict] = {}

    # 1. Local patient workspace state (<MEDCARE_HOME>/plugins.json)
    try:
        sf = _local_plugin_state_file()
        if sf.is_file():
            st = json.loads(sf.read_text(encoding="utf-8"))
            for n in st.get("enabled", []):
                if PLUGIN_NAME_RE.fullmatch(str(n)) and n not in enabled:
                    enabled.append(str(n))
            for k, v in (st.get("configs") or {}).items():
                if isinstance(v, dict):
                    configs[str(k)] = dict(v)
    except Exception:
        pass

    # 2. Dedicated VM system config (/etc/medcare.json via MEDCARE_VM_CONFIG)
    vm_cfg_path = os.environ.get("MEDCARE_VM_CONFIG", "").strip()
    if vm_cfg_path and Path(vm_cfg_path).is_file():
        try:
            vc = json.loads(Path(vm_cfg_path).read_text(encoding="utf-8"))
            for n in vc.get("plugins", []):
                if PLUGIN_NAME_RE.fullmatch(str(n)) and n not in enabled:
                    enabled.append(str(n))
            for k, v in (vc.get("plugin_configs") or {}).items():
                if isinstance(v, dict):
                    configs.setdefault(str(k), {}).update(v)
            if "gpu_ssh" in vc and "gpu" in enabled:
                gcfg = configs.setdefault("gpu", {})
                for fk, tk in [("gpu_ssh", "ssh"), ("gpu_ssh_key", "ssh_key"), ("gpu_known_hosts", "known_hosts"), ("gpu_ssh_port", "ssh_port"), ("gpu_remote_cmd", "remote_cmd")]:
                    if vc.get(fk):
                        gcfg.setdefault(tk, str(vc[fk]))
        except Exception:
            pass

    # 3. Explicit environment override (MEDCARE_PLUGINS="gpu,...")
    env_p = os.environ.get("MEDCARE_PLUGINS", "").strip()
    if env_p:
        if env_p.lower() in ("none", "off", "0"):
            enabled = []
        else:
            for tok in [x.strip() for x in env_p.split(",") if x.strip()]:
                if PLUGIN_NAME_RE.fullmatch(tok) and tok not in enabled:
                    enabled.append(tok)

    return {"enabled": enabled, "configs": configs}


def set_workspace_plugin(patient_state_dir: Path, name: str, enable: bool, plugin_cfg: dict | None = None) -> dict:
    if not PLUGIN_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid plugin name: {name}")
    available = discover_plugins()
    if enable and name not in available:
        raise ValueError(f"unknown plugin '{name}'; available: {sorted(available)}")
    state_dir = Path(patient_state_dir).resolve()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    sf = state_dir / "plugins.json"
    cur = {"enabled": [], "configs": {}}
    if sf.is_file():
        cur = json.loads(sf.read_text(encoding="utf-8"))
    en = [x for x in cur.get("enabled", []) if x != name]
    if enable:
        en.append(name)
    cfgs = dict(cur.get("configs") or {})
    if plugin_cfg:
        cfgs.setdefault(name, {}).update({k: v for k, v in plugin_cfg.items() if v not in (None, "")})
    out = {"enabled": en, "configs": cfgs}
    with tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(out, tf, ensure_ascii=False, indent=2)
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, sf)
    return out


def load_enabled_plugins(mcp) -> list[dict]:
    cfg = read_plugin_config()
    if not cfg["enabled"]:
        return []
    available = discover_plugins()
    loaded = []
    for name in cfg["enabled"]:
        if name not in available:
            raise RuntimeError(f"enabled plugin '{name}' not found under {plugins_root()}")
        info = available[name]
        p_dir = str(Path(info["path"]).resolve())
        if p_dir not in sys.path:
            sys.path.insert(0, p_dir)
        pkg = str(info["package"])
        entry = str(info.get("entrypoint") or "register_tools")
        mod = importlib.import_module(pkg)
        fn = getattr(mod, entry)
        fn(mcp, cfg["configs"].get(name, {}))
        loaded.append({"name": name, "version": info.get("version", ""), "tools": info.get("tools", [])})
    return loaded
