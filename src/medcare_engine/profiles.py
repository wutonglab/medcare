"""Backward-compatible multi-profile manifest (`medcare-profiles.v1`) and deterministic identity triage router."""
import datetime, hashlib, json, math, os, re, stat, tempfile
from pathlib import Path
from . import sync
from .viewer import ENGINE_ROOT

SCHEMA = "medcare-profiles.v1"
MANIFEST_FILENAME = "profiles.json"
VM_ROUTING_SCHEMA = "medcare-vm-routing.v1"
VM_ROUTING_FILENAME = "active_profile.json"
SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,47}\Z")
_NAME_SEP_RE = re.compile(r"[\s^·•]+")
_RESERVED_TOP_DIRS = {"records", "imaging", "raw", "state", "inbox", ".git"}

_SCAFFOLD_FILES = (
    ("records/timeline.md", "# 病程与临床事件时间线\n"),
    ("records/followup/README.md", "# 随访与待补证清单\n"),
    ("records/labs/results.csv", ",".join(sync.LAB_HEADERS[3]) + "\n"),
    ("records/medications.csv", ",".join(sync.MED_HEADER) + "\n"),
    ("records/events.csv", ",".join(sync.EVENTS_HEADER) + "\n"),
    ("records/vitals_io.csv", ",".join(sync.VITALS_HEADER) + "\n"),
    ("records/exams.csv", ",".join(sync.EXAMS_HEADER) + "\n"),
    ("records/updates/.gitkeep", ""),
    ("imaging/index.csv", "report_id,modality,region,report_date,reported_locator,local_study_alias,status\n"),
    ("imaging/reports.md", "# 影像学书面报告摘录\n"),
)


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise ValueError(f"invalid profile slug {slug!r}: must match ^[a-z0-9][a-z0-9_-]{{0,47}}$")
    return slug


_CONTAINER_TIER_ENV_VALUES = frozenset({"auto", "lite", "standard", "full"})


def effective_selector(explicit_profile: str | None = None, *, use_env: bool = True) -> str | None:
    if explicit_profile is not None and explicit_profile != "":
        return validate_slug(explicit_profile)
    if use_env:
        pat_prof = os.environ.get("MEDCARE_PATIENT_PROFILE")
        if pat_prof is not None and pat_prof != "":
            return validate_slug(pat_prof)
        env_val = os.environ.get("MEDCARE_PROFILE")
        if env_val is not None and env_val != "":
            if os.environ.get("MEDCARE_CONTAINER", "").strip() == "1" and env_val.strip().lower() in _CONTAINER_TIER_ENV_VALUES:
                return None
            return validate_slug(env_val)
    return None


def workspace_id_for(repo_dir: str | Path) -> str:
    root = _resolve_repo_root(repo_dir, strict=True)
    return hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:24]


def normalize_sex(sex: str | None) -> str:
    if sex is None:
        return ""
    s = str(sex).strip().lower()
    if not s or s in ("u", "unknown", "未知"):
        return ""
    if s in ("m", "male", "男", "男性"):
        return "M"
    if s in ("f", "female", "女", "女性"):
        return "F"
    raise ValueError(f"unsupported sex value {sex!r}: expected M/F")


def _canon_name(name: str | None) -> str:
    if not isinstance(name, str):
        return ""
    return _NAME_SEP_RE.sub("", name.strip()).casefold()


def _check_year(val, label: str) -> int:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid {label}: {val!r}")
    fv = float(val)
    if not math.isfinite(fv):
        raise ValueError(f"non-finite {label}: {val!r}")
    yr = int(val)
    if yr < 1900 or yr > 2100 or fv != yr:
        raise ValueError(f"{label} out of range [1900..2100]: {val!r}")
    return yr


def _check_age(val) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid age: {val!r}")
    fv = float(val)
    if not math.isfinite(fv) or fv < 0.0 or fv > 130.0:
        raise ValueError(f"invalid or non-finite age: {val!r}")
    return fv


def verify_dir_identity(path: str | Path, expected_dev_ino: tuple[int, int]) -> None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"symlink or non-directory forbidden: {path}")
    if (st.st_dev, st.st_ino) != expected_dev_ino:
        raise ValueError(f"workspace directory identity changed during operation: {path}")


def assert_no_symlinks_in_relpath(
    base_root: Path,
    rel_path: str | Path,
    *,
    expected_root_id: tuple[int, int] | None = None,
) -> Path:
    if expected_root_id is not None:
        verify_dir_identity(base_root, expected_root_id)
    elif Path(base_root).is_symlink():
        raise ValueError(f"symlink forbidden: {base_root}")
    root_res = Path(base_root).resolve(strict=False)
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    cur = root_res
    for part in rel.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink forbidden in patient path: {cur}")
    resolved = cur.resolve(strict=False)
    if resolved != root_res and not resolved.is_relative_to(root_res):
        raise ValueError(f"path escapes root {root_res}: {rel_path!r}")
    return resolved


def _validate_rel_root_syntax(raw_root: str) -> str:
    if (
        not isinstance(raw_root, str)
        or not raw_root
        or "\0" in raw_root
        or "\\" in raw_root
        or ":" in raw_root
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_root)
    ):
        raise ValueError(f"invalid profile root: {raw_root!r}")
    if raw_root == ".":
        return "."
    if raw_root.startswith("/") or raw_root.endswith("/"):
        raise ValueError(f"unsafe profile root path: {raw_root!r}")
    parts = raw_root.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise ValueError(f"unsafe profile root path: {raw_root!r}")
    if parts[0] in _RESERVED_TOP_DIRS:
        raise ValueError(f"profile root cannot reside inside reserved directory {parts[0]!r}: {raw_root!r}")
    return "/".join(parts)


def resolve_rel_root(repo_root: Path, rel_root: str) -> Path:
    if Path(repo_root).is_symlink():
        raise ValueError(f"symlink forbidden for patient repo: {repo_root}")
    root_res = Path(repo_root).resolve(strict=False)
    norm = _validate_rel_root_syntax(rel_root)
    if norm == ".":
        return root_res
    resolved = assert_no_symlinks_in_relpath(root_res, norm)
    if resolved == root_res or not resolved.is_relative_to(root_res):
        raise ValueError(f"profile root escapes repository: {rel_root!r}")
    return resolved


def validate_manifest_data(data: dict, repo_root: Path | None = None) -> dict:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"invalid profiles.json schema (expected {SCHEMA!r})")
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, dict):
        raise ValueError("profiles.json 'profiles' must be an object")
    seen_roots: dict[str, str] = {}
    non_dot_paths: list[tuple[str, Path]] = []
    out_profiles: dict[str, dict] = {}
    for slug, entry in raw_profiles.items():
        validate_slug(slug)
        if not isinstance(entry, dict):
            raise ValueError(f"profile entry {slug!r} must be an object")
        norm_root = _validate_rel_root_syntax(entry.get("root"))
        if repo_root is not None:
            resolve_rel_root(repo_root, norm_root)
        if norm_root in seen_roots:
            raise ValueError(f"duplicate profile root {norm_root!r} between {seen_roots[norm_root]!r} and {slug!r}")
        seen_roots[norm_root] = slug
        if norm_root != ".":
            rp = Path(norm_root)
            for other_slug, other_rp in non_dot_paths:
                if rp.is_relative_to(other_rp) or other_rp.is_relative_to(rp):
                    raise ValueError(f"overlapping profile roots between {other_slug!r} and {slug!r}")
            non_dot_paths.append((slug, rp))
        ident = entry.get("identity") or {}
        if not isinstance(ident, dict):
            raise ValueError(f"profile {slug!r} 'identity' must be an object")
        id_name = str(ident.get("name") or "").strip()
        if not id_name:
            raise ValueError(f"profile {slug!r} identity.name is required")
        id_sex = normalize_sex(ident.get("sex", ""))
        raw_by = ident.get("birth_year")
        id_by = _check_year(raw_by, "birth_year") if raw_by is not None else None
        raw_aliases = ident.get("aliases") or []
        if not isinstance(raw_aliases, list) or any(not isinstance(a, str) for a in raw_aliases):
            raise ValueError(f"profile {slug!r} identity.aliases must be a list of strings")
        aliases = [a.strip() for a in raw_aliases if a.strip()]
        out_profiles[slug] = {
            "root": norm_root,
            "display_label": str(entry.get("display_label") or id_name),
            "identity": {
                "name": id_name,
                "sex": id_sex,
                "birth_year": id_by,
                "aliases": aliases,
            },
            "created_at": entry.get("created_at"),
        }
    dflt = data.get("default_profile")
    if dflt == "":
        dflt = None
    if dflt is not None:
        validate_slug(dflt)
        if dflt not in out_profiles:
            raise ValueError(f"default_profile {dflt!r} not found in profiles")
    return {"schema": SCHEMA, "default_profile": dflt, "profiles": out_profiles}


def verify_snapshot_profile(
    data: dict,
    expected_profile: str | None,
    source_desc: str = "records.json",
    *,
    expected_profile_root: str | None = None,
    expected_workspace_id: str | None = None,
) -> dict:
    if not isinstance(data, dict) or "commit" not in data or "files" not in data or not isinstance(data["files"], dict):
        raise ValueError(f"malformed snapshot {source_desc}: missing commit or files")
    if expected_profile is not None:
        validate_slug(expected_profile)
    if "profile" in data:
        snap_prof = data["profile"]
        if snap_prof is None:
            raise ValueError(f"malformed snapshot {source_desc}: null profile field forbidden")
        validate_slug(snap_prof)
    else:
        snap_prof = None
    if snap_prof != expected_profile:
        raise ValueError(
            f"snapshot profile mismatch in {source_desc}: expected {expected_profile!r}, got {snap_prof!r}"
        )
    if expected_profile_root is not None and "profile_root" in data and data["profile_root"] != expected_profile_root:
        raise ValueError(
            f"snapshot profile_root mismatch in {source_desc}: expected {expected_profile_root!r}, got {data['profile_root']!r}"
        )
    if expected_workspace_id is not None and "workspace_id" in data and data["workspace_id"] != expected_workspace_id:
        raise ValueError(
            f"snapshot workspace provenance mismatch in {source_desc}: foreign workspace snapshot rejected"
        )
    return data


def read_vm_config_profile(
    vm_config: str | Path | None,
    *,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> str | None:
    from . import site_config
    cfg = site_config.load_vm_config(
        vm_config,
        allow_privilege_escalation=allow_privilege_escalation,
        interactive_sudo=interactive_sudo,
    )
    if not cfg:
        return None
    raw = cfg.get("profile")
    if raw is None or raw == "":
        return None
    return validate_slug(str(raw))


def _load_vm_routing_file(
    dest: Path,
    *,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> dict | None:
    from . import site_config
    rt_file = dest / VM_ROUTING_FILENAME
    raw = site_config.read_service_file(
        rt_file,
        allow_privilege_escalation=allow_privilege_escalation,
        interactive_sudo=interactive_sudo,
    )
    if raw is None:
        return None
    rt = json.loads(raw.decode("utf-8"))
    if not isinstance(rt, dict) or rt.get("schema") != VM_ROUTING_SCHEMA or rt.get("mode") not in ("legacy", "profile"):
        raise ValueError(f"malformed {rt_file}")
    return rt


def verify_vm_snapshot_provenance(
    data: dict,
    install_dest: str | Path | None,
    expected_profile: str | None,
    source_desc: str = "records.json",
    *,
    expected_profile_root: str | None = None,
    expected_workspace_id: str | None = None,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> dict:
    exp_root = expected_profile_root
    exp_ws = expected_workspace_id
    exp_commit = None
    if install_dest:
        dp = Path(install_dest)
        if dp.is_symlink():
            raise ValueError(f"symlink forbidden for install_dest: {dp}")
        rt = _load_vm_routing_file(
            dp.resolve(strict=False),
            allow_privilege_escalation=allow_privilege_escalation,
            interactive_sudo=interactive_sudo,
        )
        if rt is not None:
            if expected_profile is None:
                if rt.get("mode") != "legacy":
                    raise ValueError(f"routing mode mismatch in {dp / VM_ROUTING_FILENAME}: expected legacy")
                if rt.get("commit"):
                    exp_commit = rt["commit"]
            else:
                if rt.get("mode") != "profile":
                    raise ValueError(f"routing mode mismatch in {dp / VM_ROUTING_FILENAME}: expected profile")
                pmeta = (rt.get("profiles") or {}).get(expected_profile)
                if not isinstance(pmeta, dict):
                    raise ValueError(f"profile {expected_profile!r} missing from {dp / VM_ROUTING_FILENAME}")
                rt_root = pmeta.get("profile_root")
                rt_ws = pmeta.get("workspace_id")
                exp_commit = pmeta.get("commit")
                if exp_root is not None and rt_root and rt_root != exp_root:
                    raise ValueError(f"routing profile_root mismatch ({rt_root!r} != {exp_root!r})")
                if exp_ws is not None and rt_ws and rt_ws != exp_ws:
                    raise ValueError("routing workspace_id mismatch")
                exp_root = exp_root or rt_root
                exp_ws = exp_ws or rt_ws
        elif expected_profile is not None:
            raise ValueError(f"missing {dp / VM_ROUTING_FILENAME} for profiled snapshot {expected_profile!r}")
    verify_snapshot_profile(
        data,
        expected_profile,
        source_desc,
        expected_profile_root=exp_root,
        expected_workspace_id=exp_ws,
    )
    if expected_profile is not None and ("workspace_id" not in data or "profile_root" not in data):
        raise ValueError(f"snapshot {source_desc} missing profile_root/workspace_id provenance")
    if exp_commit and data.get("commit") != exp_commit:
        raise ValueError(f"snapshot {source_desc} commit ({data.get('commit')}) != {VM_ROUTING_FILENAME} commit ({exp_commit})")
    return data


def resolve_vm_runtime(
    install_dest: str | Path | None = None,
    *,
    vm_config: str | Path | None = None,
    vm_config_dict: dict | None = None,
    explicit_profile: str | None = None,
    state_dir: str | Path | None = None,
    use_env: bool = True,
    allow_privilege_escalation: bool = False,
    interactive_sudo: bool = False,
) -> tuple[str | None, Path | None, Path]:
    from . import site_config
    env_prof = effective_selector(explicit_profile, use_env=use_env)
    if vm_config_dict is not None:
        raw_c = vm_config_dict.get("profile")
        cfg_prof = validate_slug(str(raw_c)) if (raw_c is not None and raw_c != "") else None
    else:
        cfg_path = site_config.resolve_vm_config_path(install_dest, vm_config)
        cfg_prof = read_vm_config_profile(
            cfg_path,
            allow_privilege_escalation=allow_privilege_escalation,
            interactive_sudo=interactive_sudo,
        )
    if env_prof is not None and cfg_prof is not None and env_prof != cfg_prof:
        raise ValueError(f"profile selector {env_prof!r} disagrees with VM config profile {cfg_prof!r}")

    dest: Path | None = None
    rt_mode: str | None = None
    rt_default: str | None = None
    if install_dest:
        dp = Path(install_dest)
        if dp.is_symlink():
            raise ValueError(f"symlink forbidden for install_dest: {dp}")
        dest = dp.resolve(strict=False)
        rt = _load_vm_routing_file(
            dest,
            allow_privilege_escalation=allow_privilege_escalation,
            interactive_sudo=interactive_sudo,
        )
        if rt is not None:
            rt_mode = rt["mode"]
            if rt.get("default_profile") is not None and rt.get("default_profile") != "":
                rt_default = validate_slug(str(rt["default_profile"]))
        elif site_config.service_dir_exists(
            dest / "profiles",
            allow_privilege_escalation=allow_privilege_escalation,
            interactive_sudo=interactive_sudo,
        ):
            if env_prof is None and cfg_prof is None:
                raise ValueError(f"profiled installation at {dest} missing {VM_ROUTING_FILENAME} and explicit profile")
            rt_mode = "profile"

    cand = env_prof or cfg_prof or rt_default
    if rt_mode == "legacy" and cand is not None:
        raise ValueError(f"legacy VM installation cannot serve profile {cand!r}")
    if rt_mode == "profile" and cand is None:
        raise ValueError("profile-mode VM installation requires an active profile (set MEDCARE_PROFILE, vm_config profile, or manifest default_profile)")

    eff_prof = validate_slug(cand) if cand is not None else None
    inst_name = dest.name if dest is not None else "medcare"
    if state_dir:
        sp = Path(state_dir)
        if sp.is_symlink():
            raise ValueError(f"symlink forbidden for state_dir: {sp}")
        eff_state = sp.resolve(strict=False)
    elif eff_prof is not None:
        eff_state = Path(f"/var/lib/{inst_name}/profiles/{eff_prof}")
    else:
        eff_state = Path(f"/var/lib/{inst_name}")

    if dest is None:
        rec_path = None
    elif eff_prof is not None:
        rec_path = dest / "profiles" / eff_prof / "records.json"
    else:
        rec_path = dest / "records.json"
    return eff_prof, rec_path, eff_state


def _resolve_repo_root(repo_dir: str | Path, strict: bool = True) -> Path:
    p = Path(repo_dir)
    if p.is_symlink():
        raise ValueError(f"symlink forbidden for patient repo: {p}")
    return p.resolve(strict=strict)


def load_manifest(repo_dir: str | Path) -> dict:
    repo_root = _resolve_repo_root(repo_dir, strict=True)
    mf = repo_root / MANIFEST_FILENAME
    if mf.is_symlink():
        raise ValueError(f"symlink forbidden: {mf}")
    if not mf.exists():
        return {"schema": SCHEMA, "default_profile": None, "profiles": {}}
    data = json.loads(mf.read_text(encoding="utf-8"))
    return validate_manifest_data(data, repo_root=repo_root)


def load_manifest_from_git_tree(repo_root: Path, tree_or_commit: str, reject_untracked_disk_manifest: bool = False) -> dict:
    ls_out = sync.git(repo_root, "ls-tree", "-z", tree_or_commit, "--", MANIFEST_FILENAME)
    if not ls_out:
        disk_mf = repo_root / MANIFEST_FILENAME
        if reject_untracked_disk_manifest and (disk_mf.exists() or disk_mf.is_symlink()):
            raise ValueError("untracked or ignored profiles.json on disk forbidden in strict Git mode")
        return {"schema": SCHEMA, "default_profile": None, "profiles": {}}
    if not ls_out.startswith(b"100644 blob "):
        raise ValueError("profiles.json must be a regular non-executable Git blob")
    blob = sync.git(repo_root, "show", f"{tree_or_commit}:{MANIFEST_FILENAME}")
    if not blob or len(blob) > 512_000 or b"\0" in blob:
        raise ValueError("invalid profiles.json blob")
    s = blob.decode("utf-8")
    if sync.SECRET_RE.search(s):
        raise ValueError("possible credential, phone or identity number in profiles.json")
    return validate_manifest_data(json.loads(s))


def resolve_profile_in_git(
    repo_dir: str | Path,
    commit: str,
    profile: str | None = None,
    reject_untracked_disk_manifest: bool = False,
    *,
    use_env: bool = True,
) -> tuple[str | None, str]:
    repo_root = _resolve_repo_root(repo_dir, strict=True)
    sel = effective_selector(profile, use_env=use_env)
    manifest = load_manifest_from_git_tree(
        repo_root, commit, reject_untracked_disk_manifest=reject_untracked_disk_manifest
    )
    if sel is None:
        dflt = manifest["default_profile"]
        if dflt:
            return dflt, manifest["profiles"][dflt]["root"]
        return None, "."
    if sel not in manifest["profiles"]:
        raise ValueError(f"unknown profile {sel!r} in Git commit {commit[:12]}")
    return sel, manifest["profiles"][sel]["root"]


def resolve_profile(
    repo_dir: str | Path,
    profile: str | None = None,
    *,
    use_env: bool = True,
) -> tuple[str | None, Path]:
    repo_root = _resolve_repo_root(repo_dir, strict=True)
    sel = effective_selector(profile, use_env=use_env)
    manifest = load_manifest(repo_root)
    if sel is None:
        dflt = manifest["default_profile"]
        if dflt:
            return dflt, resolve_rel_root(repo_root, manifest["profiles"][dflt]["root"])
        return None, repo_root
    if sel not in manifest["profiles"]:
        raise ValueError(f"unknown profile {sel!r} in {repo_root}")
    return sel, resolve_rel_root(repo_root, manifest["profiles"][sel]["root"])


def resolve_profile_dir(repo_dir: str | Path, profile: str | None = None) -> Path:
    return resolve_profile(repo_dir, profile)[1]


def default_state_dir(repo_root: Path, eff_profile: str | None, pdir: Path) -> Path:
    if eff_profile is None:
        return assert_no_symlinks_in_relpath(repo_root, "state")
    if pdir == repo_root:
        return assert_no_symlinks_in_relpath(repo_root, f"state/profiles/{eff_profile}")
    return assert_no_symlinks_in_relpath(pdir, "state")


def _file_status(pdir: Path) -> dict:
    for base in ("records", "imaging"):
        if (pdir / base).is_symlink():
            raise ValueError(f"symlink forbidden in patient records: {pdir / base}")
    return {
        "dir_exists": pdir.is_dir(),
        "labs_results_csv": (pdir / "records/labs/results.csv").is_file() and not (pdir / "records/labs/results.csv").is_symlink(),
        "timeline_md": (pdir / "records/timeline.md").is_file() and not (pdir / "records/timeline.md").is_symlink(),
        "medications_csv": (pdir / "records/medications.csv").is_file() and not (pdir / "records/medications.csv").is_symlink(),
        "events_csv": (pdir / "records/events.csv").is_file() and not (pdir / "records/events.csv").is_symlink(),
        "vitals_io_csv": (pdir / "records/vitals_io.csv").is_file() and not (pdir / "records/vitals_io.csv").is_symlink(),
        "exams_csv": (pdir / "records/exams.csv").is_file() and not (pdir / "records/exams.csv").is_symlink(),
        "imaging_index_csv": (pdir / "imaging/index.csv").is_file() and not (pdir / "imaging/index.csv").is_symlink(),
        "imaging_reports_md": (pdir / "imaging/reports.md").is_file() and not (pdir / "imaging/reports.md").is_symlink(),
        "core_complete": all((pdir / rel).is_file() and not (pdir / rel).is_symlink() for rel in sync.TRACKED),
    }


def list_profiles(repo_dir: str | Path) -> dict:
    repo_root = _resolve_repo_root(repo_dir, strict=True)
    mf = repo_root / MANIFEST_FILENAME
    if mf.is_symlink():
        raise ValueError(f"symlink forbidden: {mf}")
    mf_exists = mf.is_file()
    manifest = load_manifest(repo_root)
    items = []
    for slug, entry in manifest["profiles"].items():
        pdir = resolve_rel_root(repo_root, entry["root"])
        items.append({
            "slug": slug,
            "root": entry["root"],
            "resolved_dir": str(pdir),
            "is_default": slug == manifest["default_profile"],
            "display_label": entry["display_label"],
            "identity": entry["identity"],
            "created_at": entry["created_at"],
            "files": _file_status(pdir),
        })
    return {
        "schema": SCHEMA,
        "repo_dir": str(repo_root),
        "manifest_exists": mf_exists,
        "default_profile": manifest["default_profile"],
        "legacy_root": _file_status(repo_root),
        "profiles": items,
    }


def init_profile(
    repo_dir: str | Path,
    slug: str,
    *,
    name: str,
    sex: str = "",
    birth_year: int | None = None,
    display_label: str = "",
    root: str | None = None,
    set_default: bool = False,
    aliases: list[str] | tuple[str, ...] | None = None,
) -> dict:
    validate_slug(slug)
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("profile identity name is required")
    norm_sex = normalize_sex(sex)
    norm_by = _check_year(birth_year, "birth_year") if birth_year is not None else None
    repo_root = _resolve_repo_root(repo_dir, strict=False)
    if repo_root.is_relative_to(ENGINE_ROOT):
        raise ValueError("create patient workspace outside the medcare program repository")
    repo_root.mkdir(mode=0o700, parents=True, exist_ok=True)

    manifest = load_manifest(repo_root)
    prev = manifest["profiles"].get(slug)
    if root is None or root == "":
        rel_root = prev["root"] if prev else f"profiles/{slug}"
    else:
        rel_root = _validate_rel_root_syntax(root)
    target_dir = resolve_rel_root(repo_root, rel_root)

    for other_slug, other_entry in manifest["profiles"].items():
        if other_slug != slug and other_entry["root"] == rel_root:
            raise ValueError(f"root {rel_root!r} already registered to profile {other_slug!r}")
        if other_slug == slug and other_entry["root"] != rel_root:
            raise ValueError(f"profile {slug!r} already registered with root {other_entry['root']!r}")

    check_dirs = ("records", "records/labs", "records/followup", "records/updates", "imaging")
    for sub in check_dirs:
        assert_no_symlinks_in_relpath(target_dir, sub)
    for rel, _ in _SCAFFOLD_FILES:
        assert_no_symlinks_in_relpath(target_dir, rel)
    if rel_root != ".":
        for p_sub in ("inbox", "raw", "state"):
            assert_no_symlinks_in_relpath(target_dir, p_sub)

    created_files: list[str] = []
    skip_root_scaffold = (
        rel_root == "."
        and (target_dir / "records").is_dir()
        and (target_dir / "imaging").is_dir()
        and all((target_dir / r).is_file() for r in sync.TRACKED)
    )
    if skip_root_scaffold:
        sync.docs_on_disk(target_dir)
    else:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if rel_root != ".":
            for p_sub in ("inbox", "raw", "state"):
                (target_dir / p_sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in ("records/labs", "records/followup", "records/updates", "imaging"):
            (target_dir / sub).mkdir(mode=0o755, parents=True, exist_ok=True)
        for rel, body in _SCAFFOLD_FILES:
            dst = assert_no_symlinks_in_relpath(target_dir, rel)
            if not dst.exists():
                dst.write_text(body, encoding="utf-8")
                created_files.append(rel)

    merged_aliases: list[str] = list(prev["identity"]["aliases"]) if prev else []
    for a in (aliases or []):
        ca = str(a).strip()
        if ca and ca not in merged_aliases:
            merged_aliases.append(ca)
    eff_sex = norm_sex if norm_sex else (prev["identity"]["sex"] if prev else "")
    eff_by = norm_by if norm_by is not None else (prev["identity"]["birth_year"] if prev else None)
    clean_label = str(display_label).strip()
    eff_label = clean_label if clean_label else (prev["display_label"] if prev else clean_name)

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "root": rel_root,
        "display_label": eff_label,
        "identity": {
            "name": clean_name,
            "sex": eff_sex,
            "birth_year": eff_by,
            "aliases": merged_aliases,
        },
        "created_at": prev["created_at"] if (prev and prev.get("created_at")) else now_iso,
    }
    manifest["profiles"][slug] = entry
    if set_default or (manifest["default_profile"] is None and rel_root == "."):
        manifest["default_profile"] = slug

    validated = validate_manifest_data(manifest, repo_root=repo_root)
    mf_path = repo_root / MANIFEST_FILENAME
    if mf_path.is_symlink():
        raise ValueError(f"symlink forbidden: {mf_path}")
    with tempfile.NamedTemporaryFile(dir=repo_root, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(validated, tf, ensure_ascii=False, indent=2)
        tf.write("\n")
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, mf_path)

    return {
        "slug": slug,
        "root": rel_root,
        "profile_dir": str(target_dir),
        "default_profile": validated["default_profile"],
        "profile": entry,
        "created_files": created_files,
        "manifest_path": str(mf_path),
    }


def _age_consistent_with_birth_year(age_val: float, birth_yr: int, ref_yr: int) -> bool:
    if ref_yr < birth_yr:
        return False
    span = ref_yr - birth_yr
    if span == 0:
        return age_val == 0.0 if age_val == int(age_val) else (0.0 <= age_val < 1.0)
    if age_val == int(age_val):
        return (span - 1) <= int(age_val) <= span
    return float(span - 1) < age_val < float(span + 1)


def triage_identity(
    repo_dir: str | Path,
    *,
    name: str,
    sex: str = "",
    birth_year: int | None = None,
    age: int | float | None = None,
    as_of_year: int | None = None,
) -> dict:
    q_name = _canon_name(name)
    if not q_name:
        raise ValueError("name is required for identity triage")
    q_sex = normalize_sex(sex)
    q_by = _check_year(birth_year, "birth_year") if birth_year is not None else None
    q_age = _check_age(age) if age is not None else None
    ref_year = _check_year(as_of_year, "as_of_year") if as_of_year is not None else datetime.date.today().year

    repo_root = _resolve_repo_root(repo_dir, strict=True)
    manifest = load_manifest(repo_root)

    name_matches: list[str] = []
    for slug, entry in manifest["profiles"].items():
        ident = entry["identity"]
        names = [ident["name"], *ident.get("aliases", [])]
        if any(_canon_name(n) == q_name for n in names if n):
            name_matches.append(slug)

    if not name_matches:
        return {
            "status": "UNKNOWN",
            "verdict": "UNKNOWN",
            "blocked": True,
            "profile": None,
            "resolved_dir": None,
            "candidates": [],
            "reasons": [f"no registered profile matches name {name!r}"],
        }

    compatible: list[str] = []
    conflict_reasons: list[str] = []
    conflicted_slugs: list[str] = []

    for slug in name_matches:
        ident = manifest["profiles"][slug]["identity"]
        errs: list[str] = []
        if q_age is not None:
            max_valid_by = min(2100, ref_year)
            if max_valid_by < 1900 or not any(
                _age_consistent_with_birth_year(q_age, by_c, ref_year)
                for by_c in range(max(1900, ref_year - int(q_age) - 1), max_valid_by + 1)
            ):
                errs.append(f"age {age} is impossible in reference year {ref_year}")
        if q_by is not None and q_age is not None and not _age_consistent_with_birth_year(q_age, q_by, ref_year):
            errs.append(
                f"internal birth_year/age contradiction on input: birth_year={q_by} vs age={age} in {ref_year}"
            )
        p_sex = normalize_sex(ident.get("sex", ""))
        if q_sex and p_sex and q_sex != p_sex:
            errs.append(f"sex mismatch for profile '{slug}': input {q_sex} != registered {p_sex}")
        p_by = ident.get("birth_year")
        if p_by is not None:
            if q_by is not None and q_by != int(p_by):
                errs.append(
                    f"birth_year mismatch for profile '{slug}': input {q_by} != registered {p_by}"
                )
            if q_age is not None and not _age_consistent_with_birth_year(q_age, int(p_by), ref_year):
                errs.append(
                    f"age mismatch for profile '{slug}': age {age} (as of {ref_year}) incompatible with birth_year {p_by}"
                )
        if errs:
            conflicted_slugs.append(slug)
            conflict_reasons.extend(errs)
        else:
            compatible.append(slug)

    if len(compatible) == 1:
        matched = compatible[0]
        rdir = resolve_rel_root(repo_root, manifest["profiles"][matched]["root"])
        return {
            "status": "MATCHED",
            "verdict": "MATCHED",
            "blocked": False,
            "profile": matched,
            "resolved_dir": str(rdir),
            "candidates": [matched],
            "reasons": [],
        }
    if len(compatible) >= 2:
        return {
            "status": "AMBIGUOUS",
            "verdict": "AMBIGUOUS",
            "blocked": True,
            "profile": None,
            "resolved_dir": None,
            "candidates": compatible,
            "reasons": [f"name {name!r} matches multiple compatible profiles: {compatible}"],
        }
    return {
        "status": "CONFLICT",
        "verdict": "CONFLICT",
        "blocked": True,
        "profile": None,
        "resolved_dir": None,
        "candidates": conflicted_slugs,
        "reasons": conflict_reasons,
    }
