"""Backward-compatible multi-profile manifest (`medcare-profiles.v1`) and deterministic identity triage router."""
import datetime, json, os, re, tempfile
from pathlib import Path
from . import sync
from .viewer import ENGINE_ROOT

SCHEMA = "medcare-profiles.v1"
MANIFEST_FILENAME = "profiles.json"
SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,47}\Z")
_NAME_SEP_RE = re.compile(r"[\s^·•]+")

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
    yr = int(val)
    if yr < 1900 or yr > 2100 or float(val) != yr:
        raise ValueError(f"{label} out of range [1900..2100]: {val!r}")
    return yr


def _resolve_inside_repo(repo_root: Path, rel_root: str) -> Path:
    if not isinstance(rel_root, str) or not rel_root or "\0" in rel_root or "\\" in rel_root:
        raise ValueError(f"invalid profile root: {rel_root!r}")
    if rel_root == ".":
        return repo_root
    rel_path = Path(rel_root)
    if rel_path.is_absolute() or ".." in rel_path.parts or "." in rel_path.parts:
        raise ValueError(f"unsafe profile root path: {rel_root!r}")
    cur = repo_root
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink forbidden in profile path: {cur}")
    resolved = (repo_root / rel_path).resolve(strict=False)
    if resolved == repo_root or not resolved.is_relative_to(repo_root):
        raise ValueError(f"profile root escapes repository: {rel_root!r}")
    return resolved


def validate_manifest_data(data: dict, repo_root: Path | None = None) -> dict:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"invalid profiles.json schema (expected {SCHEMA!r})")
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, dict):
        raise ValueError("profiles.json 'profiles' must be an object")
    seen_roots: dict[str, str] = {}
    out_profiles: dict[str, dict] = {}
    for slug, entry in raw_profiles.items():
        validate_slug(slug)
        if not isinstance(entry, dict):
            raise ValueError(f"profile entry {slug!r} must be an object")
        raw_root = entry.get("root")
        if not isinstance(raw_root, str) or not raw_root:
            raise ValueError(f"profile {slug!r} missing 'root'")
        norm_root = "." if raw_root == "." else Path(raw_root).as_posix()
        if repo_root is not None:
            _resolve_inside_repo(repo_root, norm_root)
        elif norm_root != ".":
            p = Path(norm_root)
            if p.is_absolute() or ".." in p.parts or "\\" in raw_root:
                raise ValueError(f"unsafe profile root {raw_root!r}")
        if norm_root in seen_roots:
            raise ValueError(f"duplicate profile root {norm_root!r} between {seen_roots[norm_root]!r} and {slug!r}")
        seen_roots[norm_root] = slug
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
    dflt = data.get("default_profile") or None
    if dflt is not None:
        validate_slug(dflt)
        if dflt not in out_profiles:
            raise ValueError(f"default_profile {dflt!r} not found in profiles")
    return {"schema": SCHEMA, "default_profile": dflt, "profiles": out_profiles}


def load_manifest(repo_dir: str | Path) -> dict:
    repo_root = Path(repo_dir).resolve(strict=True)
    mf = repo_root / MANIFEST_FILENAME
    if mf.is_symlink():
        raise ValueError(f"symlink forbidden: {mf}")
    if not mf.exists():
        return {"schema": SCHEMA, "default_profile": None, "profiles": {}}
    data = json.loads(mf.read_text(encoding="utf-8"))
    return validate_manifest_data(data, repo_root=repo_root)


def resolve_profile(repo_dir: str | Path, profile: str | None = None) -> tuple[str | None, Path]:
    repo_root = Path(repo_dir).resolve(strict=True)
    if profile is None or profile == "":
        manifest = load_manifest(repo_root)
        dflt = manifest["default_profile"]
        if dflt:
            return dflt, _resolve_inside_repo(repo_root, manifest["profiles"][dflt]["root"])
        return None, repo_root
    validate_slug(profile)
    manifest = load_manifest(repo_root)
    if profile not in manifest["profiles"]:
        raise ValueError(f"unknown profile {profile!r} in {repo_root}")
    return profile, _resolve_inside_repo(repo_root, manifest["profiles"][profile]["root"])


def resolve_profile_dir(repo_dir: str | Path, profile: str | None = None) -> Path:
    return resolve_profile(repo_dir, profile)[1]


def _file_status(pdir: Path) -> dict:
    return {
        "dir_exists": pdir.is_dir(),
        "labs_results_csv": (pdir / "records/labs/results.csv").is_file(),
        "timeline_md": (pdir / "records/timeline.md").is_file(),
        "medications_csv": (pdir / "records/medications.csv").is_file(),
        "events_csv": (pdir / "records/events.csv").is_file(),
        "vitals_io_csv": (pdir / "records/vitals_io.csv").is_file(),
        "exams_csv": (pdir / "records/exams.csv").is_file(),
        "imaging_index_csv": (pdir / "imaging/index.csv").is_file(),
        "imaging_reports_md": (pdir / "imaging/reports.md").is_file(),
        "core_complete": all((pdir / rel).is_file() for rel in sync.TRACKED),
    }


def list_profiles(repo_dir: str | Path) -> dict:
    repo_root = Path(repo_dir).resolve(strict=True)
    mf_exists = (repo_root / MANIFEST_FILENAME).is_file()
    manifest = load_manifest(repo_root)
    items = []
    for slug, entry in manifest["profiles"].items():
        pdir = _resolve_inside_repo(repo_root, entry["root"])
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
    repo_path = Path(repo_dir)
    if repo_path.is_symlink():
        raise ValueError(f"symlink forbidden for patient repo: {repo_path}")
    repo_root = repo_path.resolve()
    if repo_root.is_relative_to(ENGINE_ROOT):
        raise ValueError("create patient workspace outside the medcare program repository")
    repo_root.mkdir(mode=0o700, parents=True, exist_ok=True)

    rel_root = f"profiles/{slug}" if (root is None or root == "") else ("." if root == "." else Path(root).as_posix())
    target_dir = _resolve_inside_repo(repo_root, rel_root)

    manifest = load_manifest(repo_root)
    for other_slug, other_entry in manifest["profiles"].items():
        if other_slug != slug and other_entry["root"] == rel_root:
            raise ValueError(f"root {rel_root!r} already registered to profile {other_slug!r}")
        if other_slug == slug and other_entry["root"] != rel_root:
            raise ValueError(f"profile {slug!r} already registered with root {other_entry['root']!r}")

    created_files: list[str] = []
    skip_root_scaffold = (
        rel_root == "."
        and (target_dir / "records").is_dir()
        and (target_dir / "imaging").is_dir()
        and all((target_dir / r).is_file() for r in sync.TRACKED)
    )
    if not skip_root_scaffold:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in ("records/labs", "records/followup", "records/updates", "imaging"):
            (target_dir / sub).mkdir(mode=0o755, parents=True, exist_ok=True)
        for rel, body in _SCAFFOLD_FILES:
            dst = target_dir / rel
            if dst.is_symlink():
                raise ValueError(f"symlink forbidden in patient records: {dst}")
            if not dst.exists():
                dst.write_text(body, encoding="utf-8")
                created_files.append(rel)

    prev = manifest["profiles"].get(slug)
    merged_aliases: list[str] = list(prev["identity"]["aliases"]) if prev else []
    for a in (aliases or []):
        ca = str(a).strip()
        if ca and ca not in merged_aliases:
            merged_aliases.append(ca)
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "root": rel_root,
        "display_label": str(display_label).strip() or clean_name,
        "identity": {
            "name": clean_name,
            "sex": norm_sex,
            "birth_year": norm_by,
            "aliases": merged_aliases,
        },
        "created_at": prev["created_at"] if (prev and prev.get("created_at")) else now_iso,
    }
    manifest["profiles"][slug] = entry
    if set_default or (manifest["default_profile"] is None and rel_root == "."):
        manifest["default_profile"] = slug

    validated = validate_manifest_data(manifest, repo_root=repo_root)
    mf_path = repo_root / MANIFEST_FILENAME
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
    if age is not None:
        if isinstance(age, bool) or float(age) < 0 or float(age) > 130:
            raise ValueError(f"invalid age: {age!r}")
        q_age = float(age)
    else:
        q_age = None
    ref_year = _check_year(as_of_year, "as_of_year") if as_of_year is not None else datetime.date.today().year

    repo_root = Path(repo_dir).resolve(strict=True)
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
        if q_by is not None and q_age is not None:
            implied_self = ref_year - q_age
            if abs(implied_self - q_by) > 2.0:
                errs.append(
                    f"internal birth_year/age contradiction on input: birth_year={q_by} vs age={age} in {ref_year}"
                )
        p_sex = normalize_sex(ident.get("sex", ""))
        if q_sex and p_sex and q_sex != p_sex:
            errs.append(f"sex mismatch for profile '{slug}': input {q_sex} != registered {p_sex}")
        p_by = ident.get("birth_year")
        if p_by is not None:
            if q_by is not None and abs(q_by - int(p_by)) > 2:
                errs.append(
                    f"birth_year mismatch >2 years for profile '{slug}': input {q_by} vs registered {p_by} (diff={abs(q_by - int(p_by))})"
                )
            if q_age is not None:
                implied_by = ref_year - q_age
                diff = abs(implied_by - int(p_by))
                if diff > 2.0:
                    errs.append(
                        f"age mismatch >2 years for profile '{slug}': age {age} (as of {ref_year} -> ~{implied_by:.0f}) vs registered {p_by} (diff={diff:.1f})"
                    )
        if errs:
            conflicted_slugs.append(slug)
            conflict_reasons.extend(errs)
        else:
            compatible.append(slug)

    if len(compatible) == 1:
        matched = compatible[0]
        rdir = _resolve_inside_repo(repo_root, manifest["profiles"][matched]["root"])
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
