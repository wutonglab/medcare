"""Storage VM gate and dedicated local operator actions. No model-accessible shell."""
import argparse, json, os, re, stat, subprocess, tempfile
from math import ceil
from pathlib import Path
from . import profiles, site_config, sync, viewer

MOUNT = Path(os.environ.get("MEDCARE_MOUNT", "/mnt/medcare"))
RAW = MOUNT / "raw"
CONFIG = Path(os.environ.get("MEDCARE_VM_CONFIG") or "/etc/medcare.json")


def _config_path() -> Path:
    return site_config.resolve_vm_config_path()


def inspect_mount(source, entry, mount_target=None):
    target = str(mount_target or MOUNT)
    if (entry.get("target") != target or entry.get("source") != source or
            entry.get("fstype") not in ("nfs", "nfs4")):
        raise ValueError("wrong mount")
    opts = set(entry["options"].split(","))
    if not {"ro", "nodev", "nosuid", "noexec", "vers=4.1"} <= opts or "rw" in opts or "soft" in opts:
        raise ValueError("unsafe mount flags")


def _active_vm_profile(cfg: dict) -> str | None:
    prof, _, _ = profiles.resolve_vm_runtime(
        os.environ.get("MEDCARE_INSTALL_DEST") or None,
        vm_config_dict=cfg,
    )
    return prof


def storage():
    cfg_p = _config_path()
    cfg = site_config.load_vm_config(cfg_p)
    if cfg is None:
        raise FileNotFoundError(f"VM config not found: {cfg_p}")
    prof = _active_vm_profile(cfg)
    mount = Path(cfg.get("mount", os.environ.get("MEDCARE_MOUNT", str(MOUNT))))
    prof_marker = mount / "PROFILE"
    try:
        pm_st = prof_marker.lstat()
    except FileNotFoundError:
        pm_st = None
    if pm_st is not None:
        if stat.S_ISLNK(pm_st.st_mode) or not stat.S_ISREG(pm_st.st_mode) or pm_st.st_size > 64:
            raise ValueError("invalid profile marker")
        export_prof = profiles.validate_slug(prof_marker.read_text(encoding="utf-8").strip())
    else:
        export_prof = None

    if prof is None:
        if export_prof is not None:
            raise ValueError(f"storage export bound to profile {export_prof!r}, cannot use in unprofiled mode")
        raw = mount / "raw"
    elif export_prof is not None:
        if export_prof != prof:
            raise ValueError(f"storage export bound to {export_prof!r} != active profile {prof!r}")
        raw = mount / "raw"
    else:
        if (mount / "profiles").is_symlink() or (mount / "profiles" / prof).is_symlink():
            raise ValueError("invalid raw directory")
        raw = mount / "profiles" / prof / "raw"
    data = subprocess.check_output(["findmnt", "--json", "--mountpoint", str(mount),
        "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"], timeout=10)
    rows = json.loads(data)["filesystems"]
    if len(rows) != 1:
        raise ValueError("ambiguous mount")
    inspect_mount(cfg["source"], rows[0], mount_target=mount)
    if rows[0].get("children") or raw.is_symlink() or not raw.is_dir() or raw.resolve() != raw:
        raise ValueError("invalid raw directory")
    marker = mount / "GENERATION"
    if marker.is_symlink() or marker.stat().st_size > 100:
        raise ValueError("invalid marker")
    generation = marker.read_text().strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", generation):
        raise ValueError("generation required")
    res = {"source": cfg["source"], "generation": generation, "raw": str(raw)}
    if prof is not None:
        res["profile"] = prof
    return res


def write_private(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(data, f)
    os.chmod(f.name, 0o600)
    os.replace(f.name, path)


def verify(path):
    binding = json.loads((path.parent / "approved.json").read_text(encoding="utf-8"))
    cat_meta = json.loads(path.read_text(encoding="utf-8"))
    st_info = storage()
    prof = st_info.get("profile")
    expected = {"source": st_info["source"], "generation": st_info["generation"]}
    if expected != binding.get("storage"):
        raise ValueError("new or wrong dataset, re-audit")
    if binding.get("profile") != prof or cat_meta.get("profile") != prof:
        raise ValueError("catalog profile mismatch, re-audit")
    if Path(cat_meta.get("root", "")) != Path(st_info["raw"]):
        raise ValueError("catalog source path mismatch, re-audit")
    st = path.stat()
    if binding.get("id") != [st.st_ino, st.st_mtime_ns, st.st_size]:
        raise ValueError("catalog changed, approve again")


def audit(allow_unindexed=False):
    before = storage()
    raw_dir = Path(before["raw"])
    result = viewer.audit(raw_dir, allow_unindexed=allow_unindexed)
    after = storage()
    if after != before:
        raise ValueError("storage changed during audit")
    pend = dict(
        token=result["token"],
        storage={"source": before["source"], "generation": before["generation"]},
    )
    if before.get("profile") is not None:
        pend["profile"] = before["profile"]
    write_private(viewer.home() / "pending.json", pend)
    return result


def approve(token):
    pending = json.loads((viewer.home() / "pending.json").read_text(encoding="utf-8"))
    st_info = storage()
    prof = st_info.get("profile")
    cur_storage = {"source": st_info["source"], "generation": st_info["generation"]}
    expected_pending = {"token": token, "storage": cur_storage}
    if prof is not None:
        expected_pending["profile"] = prof
    if pending != expected_pending:
        raise ValueError("audit mismatch")
    result = viewer.build(token, profile=prof)
    path = viewer.home() / "catalog.json"
    cat_meta = json.loads(path.read_text(encoding="utf-8"))
    if Path(cat_meta["root"]) != Path(st_info["raw"]) or cat_meta.get("profile") != prof or pending["storage"] != storage_pair():
        raise ValueError("source mismatch")
    st = path.stat()
    write_private(path.parent / "approved.json", dict(**pending, id=[st.st_ino, st.st_mtime_ns, st.st_size]))
    verify(path)
    return result


def storage_pair():
    s = storage()
    return {"source": s["source"], "generation": s["generation"]}


def publish(dest, patient_dir=None, expected_repo=None, strict_git=True, profile=None):
    eff_profile = profiles.effective_selector(profile)
    return sync.publish_snapshot(
        patient_dir, dest, strict_git=strict_git, expected_repo=expected_repo, profile=eff_profile
    )


def capacity(gib, monthly, months):
    if gib <= 0 or monthly < 0 or months <= 0:
        raise ValueError("invalid capacity input")
    return dict(raw_quota_gib=ceil((gib + monthly * months) / 0.8),
                excludes="backups, snapshots, concurrent staging", months=months)


def main(argv=None):
    os.umask(0o077)
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="action", required=True)
    p_aud = sub.add_parser("audit")
    p_aud.add_argument("--allow-folder-dicom", action="store_true")
    sub.add_parser("approve").add_argument("token")
    p_pub = sub.add_parser("publish")
    p_pub.add_argument("file", type=Path)
    p_pub.add_argument("--patient-dir", default=os.environ.get("MEDCARE_PATIENT_DIR"))
    p_pub.add_argument("--repo", default=os.environ.get("MEDCARE_EXPECTED_REMOTE"))
    p_pub.add_argument("--profile", default=os.environ.get("MEDCARE_PROFILE"))
    size = sub.add_parser("size")
    size.add_argument("current_gib", type=float)
    size.add_argument("monthly_growth_gib", type=float)
    size.add_argument("--months", type=int, default=6)
    a = p.parse_args(argv)
    if a.action == "size":
        result = capacity(a.current_gib, a.monthly_growth_gib, a.months)
    elif a.action == "publish":
        result = publish(a.file, patient_dir=a.patient_dir, expected_repo=a.repo, strict_git=True, profile=a.profile)
    elif a.action == "audit":
        result = audit(allow_unindexed=a.allow_folder_dicom)
    else:
        result = approve(a.token)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
