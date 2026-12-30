"""Declarative CPU-first & optional GPU specialty model pack registry, case inspector, installer, and runner."""
import contextlib, csv, datetime, errno, hashlib, importlib.util, io, json, os, platform, re, shlex, shutil, stat, subprocess, sys, tempfile, urllib.error, urllib.parse, urllib.request
from pathlib import Path
import pydicom
from . import profiles, sync
from .viewer import ENGINE_ROOT

CATALOG_SCHEMA = "medcare-packs-catalog.v1"
STATE_SCHEMA = "medcare-packs-state.v1"
MANIFEST_SCHEMA = "medcare-models-manifest.v1"
LEDGER_SCHEMA = "medcare-models-ledger.v1"
INSTALL_SCHEMA = "medcare-pack-install.v1"
ACTIONS_SCHEMA = "medcare-pack-actions.v1"
RUN_RECEIPT_SCHEMA = "medcare-pack-run-receipt.v1"
PACKS_STATE_FILENAME = "packs.json"
MODELS_MANIFEST_FILENAME = "medcare_models_manifest.json"
MODELS_LEDGER_FILENAME = "LEDGER.json"
SHA256SUMS_FILENAME = "SHA256SUMS"
PACK_EXIT_OK = 0
PACK_EXIT_RUNTIME_UNAVAILABLE = 3
PACK_EXIT_ADAPTER_FAILED = 4
VALID_DISPATCH_MODES = ("builtin_core", "builtin_cpu_ocr", "subprocess_cpu", "gpu_worker", "subprocess_gpu")
REQUIRED_PACK_IDS = (
    "core-cpu",
    "voice-clinic-cpu",
    "research-rag-cpu",
    "hepatobiliary-gpu",
    "spine-mri-gpu",
    "dental-cbct-gpu",
    "general-multimodal-gpu",
)
PACK_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,47}\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
VALID_TIERS = ("cpu", "gpu")
VALID_HARDWARE_TIERS = ("auto", "cpu", "gpu-16g", "gpu-24g", "uma-128g")
HARDWARE_RANK = {"cpu": 0, "gpu-16g": 1, "gpu-24g": 2, "uma-32g": 2, "uma-64g": 3, "uma-128g": 4}
EXPLICIT_HARDWARE_PROFILES = {
    "cpu": {"detected_tier": "cpu", "memory_architecture": "cpu", "memory_source": "declared", "host_ram_gib": 16.0, "vram_gib": 0.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-16g": {"detected_tier": "gpu-16g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 32.0, "vram_gib": 16.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-24g": {"detected_tier": "gpu-24g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 32.0, "vram_gib": 24.0, "uma_gib": 0.0, "source": "explicit"},
    "uma-128g": {"detected_tier": "uma-128g", "memory_architecture": "unified_uma", "memory_source": "declared", "host_ram_gib": 128.0, "vram_gib": 0.0, "uma_gib": 128.0, "source": "explicit"},
}
VALID_LICENSE_CLASSES = (
    "commercial_ok",
    "attribution_required",
    "lgpl_subprocess",
    "non_commercial_research_only",
    "gated_terms_required",
)
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
RESEARCH_EXTS = {".bib", ".ris", ".nbib"}
SHARED_MODEL_ROOT_EXAMPLE = "/mnt/models/medcare"

_TEMPLATE_MARKERS = ("example-slip-01", "example-note", "示例部位", "待匹配光盘或只读到报告")
_SPECIALTY_ALIASES = {
    "hepatobiliary": "hepatobiliary", "hpb": "hepatobiliary", "liver": "hepatobiliary",
    "pancreas": "hepatobiliary", "biliary": "hepatobiliary", "abdomen": "hepatobiliary", "abdominal": "hepatobiliary",
    "spine": "spine", "spinal": "spine", "orthopedics": "spine", "neurosurgery": "spine",
    "dental": "dental", "stomatology": "dental", "cbct": "dental", "opg": "dental",
    "oral": "dental", "maxillofacial": "dental", "craniofacial": "dental",
    "voice": "voice", "audio": "voice", "asr": "voice", "outpatient": "voice", "consultation-asr": "voice",
    "research": "research", "rag": "research", "literature": "research", "biostatistics": "research", "radiomics": "research",
    "general": "general", "multimodal": "general",
}
_SPECIALTY_REGEXES = {
    "hepatobiliary": re.compile(
        r"(?:\b(?:hepat(?:ic|obiliary|ocellular|oma)?|liver|biliary|bile\s+duct|cholang(?:io\w*)?|gallbladder|"
        r"pancrea(?:s|tic|titis|toduodenectomy)?|pdac|ipmn|mrcp|portal\s+vein|couinaud|abdom(?:en|inal)|whipple|"
        r"pivka(?:-ii)?|ca19-9)\b|肝|胆囊|胆管|胆道|胰腺|胰管|门静脉|壶腹|黄疸|上腹|全腹|腹部)",
        re.IGNORECASE,
    ),
    "spine": re.compile(
        r"(?:\b(?:spine|spinal|vertebra(?:e|l)?|intervertebral|\bdiscs?\b|herniated\s+disk|lumbar|sacral|"
        r"(?:cervical|thoracic)\s+(?:spine|vertebra\w*|discs?|mri|ct|myelopathy|radiculopathy|spondyl\w*|stenosis)|"
        r"(?:spinal|canal|foraminal|lumbar)\s+stenosis|pfirrmann|modic|listhesis|spondyl(?:osis|olisthesis|olysis)?|"
        r"[ctl]-spine|c[1-7]-c[2-7]|t\d{1,2}-t\d{1,2}|l[1-5]-(?:l[2-5]|s1))\b|"
        r"脊柱|颈椎|胸椎|腰椎|骶椎|椎间盘|椎体|椎管|髓核|黄韧带|脊髓|滑脱)",
        re.IGNORECASE,
    ),
    "dental": re.compile(
        r"(?:\b(?:cbct|dental|dentition|tooth|teeth|mandib(?:le|ular)|maxill(?:a|ary|ofacial)|"
        r"orthopantomogram|panoramic\s+(?:x-ray|radiograph|dental)|opg|periapical|periodont\w*|"
        r"dental\s+implants?|alveolar\s+(?:bone|nerve|canal)|inferior\s+alveolar|craniofacial|toothfairy\w*)\b|"
        r"口腔|牙齿|牙位|牙槽|颌面|下颌|上颌|全景片|曲面断层|根尖|种植牙|智齿|阻生齿|阻生牙)",
        re.IGNORECASE,
    ),
    "research": re.compile(
        r"(?:\b(?:pubmed|pmid|medcpt|clinicaltrials|nct\d{6,8}|kaplan-meier|lifelines|tableone|pyradiomics|"
        r"cohort\s+(?:study|analysis)|meta-analysis|systematic\s+review)\b|文献检索|队列研究|生存分析|临床研究)",
        re.IGNORECASE,
    ),
}


def _catalog_path() -> Path:
    local = Path(__file__).resolve().parent / "packs_catalog.json"
    if local.is_file():
        return local
    return ENGINE_ROOT / "src/medcare_engine/packs_catalog.json"


def _pack_noncommercial_models(pack: dict) -> list[dict]:
    return [m for m in pack.get("models", []) if m.get("license_classification") == "non_commercial_research_only"]


def _pack_gated_models(pack: dict) -> list[dict]:
    return [m for m in pack.get("models", []) if m.get("license_classification") == "gated_terms_required"]


def is_noncommercial_env_enabled() -> bool:
    return os.environ.get("MEDCARE_ALLOW_NONCOMMERCIAL", "").strip().lower() in ("1", "true", "yes")


def model_base_id(model_id: str) -> str:
    return str(model_id or "").split(":", 1)[0].strip()


def model_slug(model_id: str) -> str:
    base = model_base_id(model_id).lower().replace("/", "--")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", base) or ".." in base:
        raise ValueError(f"unsafe model_id for slug: {model_id!r}")
    return base


def model_rev_tag(pinned_revision: str) -> str:
    rev = str(pinned_revision or "").strip()
    if rev == "builtin":
        return "builtin"
    if rev.lower().startswith("doi:10.5281/zenodo."):
        zid = rev.split("zenodo.", 1)[1].strip()
        if zid.isdigit():
            return f"zenodo{zid}"
    if re.fullmatch(r"[0-9a-fA-F]{12,64}", rev):
        return rev[:8].lower()
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", rev).strip("-")
    if not clean or ".." in clean:
        raise ValueError(f"unsafe pinned_revision: {pinned_revision!r}")
    return clean


def assert_strict_dir_no_symlinks(raw_path: str | Path, *, expand_user: bool = True) -> Path:
    """Validate every path component from root '/' down to raw_path before calling resolve().

    Note on OS boundary: ancestor components above the workspace/model root are verified at entry;
    all relative reads inside the root additionally use kernel openat(2) per-segment O_DIRECTORY|O_NOFOLLOW
    descriptor traversal (`_open_rel_nofollow_fd`).
    """
    raw_s = "" if raw_path is None else str(raw_path)
    if (not raw_s or (expand_user and not raw_s.strip())
            or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s):
        raise ValueError(f"invalid directory path: {raw_path!r}")
    p = Path(raw_s).expanduser() if expand_user else Path(raw_s)
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    cur = Path(p.anchor)
    for idx, part in enumerate(p.parts[1:]):
        cur = cur / part
        if cur.is_symlink():
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                cur = cur.resolve(strict=False)
                continue
            raise ValueError(f"symlink component forbidden in path: {cur}")
    if not cur.exists() or not cur.is_dir():
        raise ValueError(f"directory does not exist: {raw_path!r}")
    resolved = cur.resolve(strict=True)
    if resolved == Path("/") or any(resolved == Path(sp) or resolved.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")):
        raise ValueError(f"unsafe system directory forbidden: {resolved}")
    if not os.access(resolved, os.R_OK | os.X_OK):
        raise ValueError(f"directory is not readable: {resolved}")
    return resolved


def _open_rel_nofollow_fd(base_dir: Path, rel_path: str | Path) -> int:
    """Traverse rel_path relative to base_dir segment-by-segment via openat(O_DIRECTORY | O_NOFOLLOW)."""
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative file path: {rel_path!r}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(str(base_dir), os.O_RDONLY | o_dir | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden at root: {base_dir}") from exc
        raise
    try:
        for seg in parts[:-1]:
            try:
                next_dfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {base_dir / rel}") from exc
                raise
            os.close(dfd)
            dfd = next_dfd
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden in path: {base_dir / rel}") from exc
            raise
        return ffd
    finally:
        os.close(dfd)


def _read_rel_regular_bytes(base_dir: Path, rel_path: str | Path, max_bytes: int = 2_000_000) -> bytes | None:
    profiles.assert_no_symlinks_in_relpath(base_dir, rel_path)
    try:
        fd = _open_rel_nofollow_fd(base_dir, rel_path)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {base_dir / rel_path}")
        if st.st_size > max_bytes:
            raise ValueError(f"file exceeds size cap ({st.st_size} > {max_bytes}): {base_dir / rel_path}")
        chunks = []
        rem = st.st_size
        while rem > 0:
            buf = os.read(fd, min(65536, rem))
            if not buf:
                break
            chunks.append(buf)
            rem -= len(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _sha256_rel_nofollow(base_dir: Path, rel_path: str | Path) -> str:
    profiles.assert_no_symlinks_in_relpath(base_dir, rel_path)
    try:
        fd = _open_rel_nofollow_fd(base_dir, rel_path)
    except FileNotFoundError as exc:
        raise ValueError(f"missing expected model artifact: {base_dir / rel_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise ValueError(f"artifact must be a non-empty regular file: {base_dir / rel_path}")
        h = hashlib.sha256()
        while True:
            buf = os.read(fd, 1024 * 1024)
            if not buf:
                break
            h.update(buf)
        return h.hexdigest()
    finally:
        os.close(fd)


def write_models_manifest(
    model_root: str | Path,
    pack_ids: list[str] | tuple[str, ...] | None = None,
) -> dict:
    root = assert_strict_dir_no_symlinks(model_root)
    if root == ENGINE_ROOT or root.is_relative_to(ENGINE_ROOT):
        raise ValueError("model_root must reside outside the medcare engine repository")
    cat_ids = {p["id"] for p in load_catalog()["packs"]}
    v_packs = list(pack_ids or sorted(cat_ids - {"core-cpu"}))
    for pid in v_packs:
        if pid not in cat_ids:
            raise ValueError(f"unknown pack_id {pid!r} for models manifest")
    files_map: dict[str, str] = {}

    def _scan(cur_d: Path) -> None:
        with os.scandir(cur_d) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if entry.is_symlink():
                    raise ValueError(f"symlink forbidden inside model_root: {entry.path}")
                ep = Path(entry.path)
                if entry.name in (MODELS_MANIFEST_FILENAME, MODELS_LEDGER_FILENAME, SHA256SUMS_FILENAME) and cur_d == root:
                    continue
                if entry.name.startswith(".") and entry.is_file(follow_symlinks=False):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    _scan(ep)
                elif entry.is_file(follow_symlinks=False):
                    rel = ep.relative_to(root).as_posix()
                    files_map[rel] = _sha256_rel_nofollow(root, rel)

    _scan(root)
    if not files_map:
        raise ValueError(f"cannot build {MODELS_MANIFEST_FILENAME}: no model artifact files found in {root}")
    payload = {
        "schema": MANIFEST_SCHEMA,
        "verified_packs": v_packs,
        "files": files_map,
    }
    dst = root / MODELS_MANIFEST_FILENAME
    if dst.is_symlink():
        raise ValueError(f"symlink forbidden: {dst}")
    raw_mf = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_p = root / f".{MODELS_MANIFEST_FILENAME}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    fd = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        os.write(fd, raw_mf)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.chmod(tmp_p, 0o644)
        if dst.is_symlink():
            raise ValueError(f"symlink forbidden: {dst}")
        os.replace(tmp_p, dst)
    except Exception:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            tmp_p.unlink()
        raise
    return payload


def verify_model_root_manifest(root: Path, pack_id: str | None = None) -> dict:
    mf_bytes = _read_rel_regular_bytes(root, MODELS_MANIFEST_FILENAME)
    if mf_bytes is not None:
        data = json.loads(mf_bytes.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
            raise ValueError(f"invalid {MODELS_MANIFEST_FILENAME} schema in {root}")
        files = data.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError(f"{MODELS_MANIFEST_FILENAME} in {root} must declare non-empty 'files' SHA-256 map")
        v_packs = data.get("verified_packs")
        if v_packs is not None:
            if not isinstance(v_packs, list) or any(not isinstance(x, str) for x in v_packs):
                raise ValueError(f"invalid verified_packs in {root / MODELS_MANIFEST_FILENAME}")
            if pack_id and pack_id != "core-cpu" and pack_id not in v_packs:
                raise ValueError(f"--model-root manifest at {root} does not cover pack {pack_id!r}")
        for rel_p, exp_sha in files.items():
            if not isinstance(rel_p, str) or not isinstance(exp_sha, str) or not SHA256_RE.fullmatch(exp_sha.lower()):
                raise ValueError(f"invalid artifact entry in {root / MODELS_MANIFEST_FILENAME}: {rel_p!r}")
            actual_sha = _sha256_rel_nofollow(root, rel_p)
            if actual_sha != exp_sha.lower():
                raise ValueError(f"SHA-256 mismatch for model artifact {rel_p!r} in {root}")
        return {"format": MANIFEST_SCHEMA, "verified_files": len(files)}

    lg_bytes = _read_rel_regular_bytes(root, MODELS_LEDGER_FILENAME, max_bytes=8_000_000)
    if lg_bytes is not None:
        data = json.loads(lg_bytes.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != LEDGER_SCHEMA:
            raise ValueError(f"invalid {MODELS_LEDGER_FILENAME} schema in {root}")
        checked = 0
        for m in data.get("downloaded_models") or []:
            slug = str(m.get("local_slug") or "").strip()
            for f_ent in m.get("files") or []:
                rel_f = str(f_ent.get("path") or "").strip()
                exp_sha = str(f_ent.get("sha256") or "").strip().lower()
                if not slug or not rel_f or not SHA256_RE.fullmatch(exp_sha):
                    raise ValueError(f"malformed file entry in {root / MODELS_LEDGER_FILENAME}")
                cand_rel = f"weights/{slug}/{rel_f}"
                if _sha256_rel_nofollow(root, cand_rel) != exp_sha:
                    raise ValueError(f"SHA-256 mismatch for ledger artifact {cand_rel!r} in {root}")
                checked += 1
        if checked == 0:
            raise ValueError(f"{MODELS_LEDGER_FILENAME} in {root} contains zero verified model files")
        return {"format": LEDGER_SCHEMA, "verified_files": checked}

    raise ValueError(
        f"--model-root {root} lacks a verified {MODELS_MANIFEST_FILENAME} (or {MODELS_LEDGER_FILENAME}) checksum manifest"
    )


def validate_catalog_data(data: dict) -> dict:
    if not isinstance(data, dict) or data.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"invalid packs catalog schema (expected {CATALOG_SCHEMA!r})")
    raw_packs = data.get("packs")
    if not isinstance(raw_packs, list) or not raw_packs:
        raise ValueError("packs catalog 'packs' must be a non-empty list")
    seen: set[str] = set()
    validated: list[dict] = []
    for item in raw_packs:
        if not isinstance(item, dict):
            raise ValueError("pack entry must be an object")
        pid = str(item.get("id") or "").strip()
        if not PACK_ID_RE.fullmatch(pid):
            raise ValueError(f"invalid pack id: {pid!r}")
        if pid in seen:
            raise ValueError(f"duplicate pack id: {pid!r}")
        seen.add(pid)
        tier = item.get("tier")
        if tier not in VALID_TIERS:
            raise ValueError(f"pack {pid!r} invalid tier {tier!r}")
        min_hw = item.get("min_hardware_tier")
        if min_hw not in HARDWARE_RANK:
            raise ValueError(f"pack {pid!r} invalid min_hardware_tier {min_hw!r}")
        lic = item.get("license_classification")
        if lic not in VALID_LICENSE_CLASSES:
            raise ValueError(f"pack {pid!r} invalid license_classification {lic!r}")
        for num_key in ("disk_gb", "ram_peak_gib", "vram_peak_gib", "uma_peak_gib"):
            val = item.get(num_key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                raise ValueError(f"pack {pid!r} invalid {num_key}: {val!r}")
        if tier == "cpu" and (float(item["vram_peak_gib"]) != 0.0 or min_hw != "cpu"):
            raise ValueError(f"cpu pack {pid!r} must have 0 VRAM and min_hardware_tier='cpu'")
        specs = item.get("specialties")
        mods = item.get("modalities")
        models = item.get("models")
        if not isinstance(specs, list) or not specs or any(not isinstance(s, str) or not s.strip() for s in specs):
            raise ValueError(f"pack {pid!r} must declare non-empty specialties")
        if not isinstance(mods, list) or not mods or any(not isinstance(m, str) or not m.strip() for m in mods):
            raise ValueError(f"pack {pid!r} must declare non-empty modalities")
        if not isinstance(models, list) or not models:
            raise ValueError(f"pack {pid!r} must declare non-empty models")
        py_pkgs = item.get("python_packages") or []
        if not isinstance(py_pkgs, list) or any(not isinstance(x, str) or not x.strip() for x in py_pkgs):
            raise ValueError(f"pack {pid!r} has invalid python_packages")
        for m in models:
            if not isinstance(m, dict) or not m.get("model_id") or not m.get("pinned_revision") or not m.get("spdx_license"):
                raise ValueError(f"pack {pid!r} contains incomplete model entry: {m!r}")
            if m.get("license_classification") not in VALID_LICENSE_CLASSES:
                raise ValueError(f"model {m.get('model_id')!r} has invalid license_classification")
            if m.get("min_hardware_tier", min_hw) not in HARDWARE_RANK:
                raise ValueError(f"model {m.get('model_id')!r} has invalid min_hardware_tier")
            disp = m.get("dispatch")
            if disp is not None:
                if not isinstance(disp, dict) or disp.get("mode") not in VALID_DISPATCH_MODES or not str(disp.get("action") or "").strip():
                    raise ValueError(f"model {m.get('model_id')!r} has invalid dispatch metadata")
        nc_models = _pack_noncommercial_models(item)
        gt_models = _pack_gated_models(item)
        has_nc = (lic == "non_commercial_research_only") or bool(nc_models)
        has_gt = (lic == "gated_terms_required") or bool(gt_models)
        enriched = dict(
            item,
            python_packages=list(py_pkgs),
            contains_noncommercial=has_nc,
            noncommercial_models=[m["model_id"] for m in nc_models],
            contains_gated_terms=has_gt,
            gated_terms_models=[m["model_id"] for m in gt_models],
        )
        validated.append(enriched)
    missing = [req for req in REQUIRED_PACK_IDS if req not in seen]
    if missing:
        raise ValueError(f"packs catalog missing required verified packs: {missing}")
    return {
        "schema": CATALOG_SCHEMA,
        "shared_model_root_example": str(data.get("shared_model_root_example") or SHARED_MODEL_ROOT_EXAMPLE),
        "packs": validated,
    }


def load_catalog() -> dict:
    raw = json.loads(_catalog_path().read_text(encoding="utf-8"))
    return validate_catalog_data(raw)


def normalize_specialty(specialty: str | None) -> str | None:
    if specialty is None or str(specialty).strip() == "":
        return None
    key = str(specialty).strip().lower().replace("_", "-")
    if key not in _SPECIALTY_ALIASES:
        raise ValueError(f"unsupported specialty {specialty!r}; choose from {sorted(set(_SPECIALTY_ALIASES.values()))}")
    return _SPECIALTY_ALIASES[key]


def validate_model_root(model_root: str | Path | None, *, pack_id: str | None = None) -> str | None:
    if model_root is None or model_root == "":
        return None
    resolved = assert_strict_dir_no_symlinks(model_root)
    if resolved == ENGINE_ROOT or resolved.is_relative_to(ENGINE_ROOT):
        raise ValueError("--model-root must reside outside the medcare engine repository")
    allowed_env = os.environ.get("MEDCARE_ALLOWED_MODEL_ROOTS", "").strip()
    if allowed_env:
        allowed_roots = [assert_strict_dir_no_symlinks(x.strip()) for x in allowed_env.split(":") if x.strip()]
        if not allowed_roots or not any(resolved == ar or resolved.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f"--model-root {resolved} is outside approved MEDCARE_ALLOWED_MODEL_ROOTS")
    verify_model_root_manifest(resolved, pack_id=pack_id)
    return str(resolved)


def _resolve_case_state_dir(case_dir: str | Path | None, profile: str | None = None) -> tuple[Path, str | None, Path, Path]:
    raw_target = case_dir if (case_dir is not None and str(case_dir) != "") else os.environ.get("MEDCARE_PATIENT_DIR", "")
    if not raw_target:
        raise ValueError("patient directory required (pass path or set MEDCARE_PATIENT_DIR)")
    # Validate ALL ancestor components for symlinks BEFORE sync.patient_root calls resolve()
    checked_root = assert_strict_dir_no_symlinks(raw_target)
    repo_dir = sync.patient_root(checked_root)
    if repo_dir == ENGINE_ROOT or repo_dir.is_relative_to(ENGINE_ROOT):
        raise ValueError("patient workspace must reside outside the medcare program repository")
    eff_prof, pdir = profiles.resolve_profile(repo_dir, profile)
    state_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
    return repo_dir, eff_prof, pdir, state_dir


def validated_runtime_state_dir() -> Path:
    """Validate the exact MEDCARE_HOME path (matching viewer.home() without strip/expanduser divergence) before resolve()."""
    from . import viewer
    raw_env = os.environ.get("MEDCARE_HOME")
    raw_p = Path(raw_env) if raw_env is not None else (Path.home() / ".local/share/medcare")
    raw_s = str(raw_p)
    if not raw_s or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        raise ValueError(f"invalid MEDCARE_HOME path: {raw_env!r}")
    if ".." in raw_p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden in MEDCARE_HOME: {raw_env!r}")
    p = raw_p if raw_p.is_absolute() else (Path.cwd() / raw_p)
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden in MEDCARE_HOME: {raw_env!r}")
    cur = Path(p.anchor)
    for idx, part in enumerate(p.parts[1:]):
        cur = cur / part
        if cur.is_symlink():
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                cur = cur.resolve(strict=False)
                continue
            raise ValueError(f"symlink component forbidden in MEDCARE_HOME: {cur}")
    h = viewer.home()
    if h != cur.resolve(strict=True):
        raise ValueError(f"MEDCARE_HOME changed during resolution: {cur} -> {h}")
    return assert_strict_dir_no_symlinks(h, expand_user=False)


_STOP_PROFILE_ANCESTORS = frozenset({
    Path("/"), Path("/tmp"), Path("/var/tmp"), Path("/private/tmp"), Path("/private/var/tmp"),
    Path("/proc"), Path("/sys"), Path("/dev"), Path("/home"), Path("/Users"), Path("/root"),
})


def _find_enclosing_profile_workspace(st_dir: Path) -> Path | None:
    uid = os.getuid()
    for anc in st_dir.parents:
        if anc == Path(anc.anchor) or anc in _STOP_PROFILE_ANCESTORS:
            break
        try:
            anc_st = anc.lstat()
        except OSError:
            break
        if stat.S_ISLNK(anc_st.st_mode) or not stat.S_ISDIR(anc_st.st_mode) or anc_st.st_uid != uid:
            break
        pf = anc / "profiles.json"
        try:
            pf_st = pf.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(pf_st.st_mode) or not stat.S_ISREG(pf_st.st_mode):
            raise ValueError(f"invalid profiles.json (symlink or non-regular file): {pf}")
        if pf_st.st_uid != uid:
            break
        return assert_strict_dir_no_symlinks(anc, expand_user=False)
    return None


def resolve_runtime_context(explicit_profile: str | None = None, *, need_inbox: bool = False) -> dict:
    """Resolve the single authoritative runtime (profile, state_dir, inbox_dir) context.

    Guarantees non-commercial consent checks (`packs.json`) and `inbox/` reads always bind
    to the exact same active profile, including custom manifest profile roots and default-profile fallback.
    """
    exp_slug = profiles.validate_slug(explicit_profile) if (explicit_profile is not None and explicit_profile != "") else None
    has_home_env = os.environ.get("MEDCARE_HOME") is not None
    base_state = validated_runtime_state_dir() if has_home_env else None

    pat_raw = os.environ.get("MEDCARE_PATIENT_DIR")
    if pat_raw is not None and pat_raw != "":
        repo_dir = assert_strict_dir_no_symlinks(pat_raw, expand_user=False)
        case_root = sync.patient_root(repo_dir)
        sel = exp_slug if exp_slug is not None else profiles.effective_selector(None)
        eff_prof, prof_dir = profiles.resolve_profile(case_root, sel)
        default_st = profiles.default_state_dir(case_root, eff_prof, prof_dir)
        legacy_global_st = (case_root / "state").resolve(strict=False)
        target_prof_st = default_st.resolve(strict=False)
        if eff_prof is not None:
            if base_state is None or base_state == legacy_global_st or base_state == target_prof_st:
                default_st.mkdir(mode=0o700, parents=True, exist_ok=True)
                st_dir = assert_strict_dir_no_symlinks(default_st, expand_user=False)
            elif base_state.is_relative_to(case_root):
                raise ValueError(f"MEDCARE_HOME {base_state} mismatches active profile {eff_prof!r} state {target_prof_st}")
            else:
                st_dir = base_state
        elif base_state is not None:
            st_dir = base_state
        else:
            default_st.mkdir(mode=0o700, parents=True, exist_ok=True)
            st_dir = assert_strict_dir_no_symlinks(default_st, expand_user=False)
        inbox_dir = profiles.assert_no_symlinks_in_relpath(prof_dir, "inbox") if need_inbox else None
        return {"profile": eff_prof, "state_dir": st_dir, "inbox_dir": inbox_dir}

    inst_dest = os.environ.get("MEDCARE_INSTALL_DEST", "")
    vm_cfg_p = os.environ.get("MEDCARE_VM_CONFIG", "")
    raw_mnt = os.environ.get("MEDCARE_MOUNT", "")
    has_vm_cfg = bool(vm_cfg_p and Path(vm_cfg_p).is_file())
    if has_vm_cfg:
        from . import site_config
        vc = site_config.load_vm_config(vm_cfg_p)
        if vc and vc.get("mount"):
            raw_mnt = str(vc["mount"])

    if inst_dest or has_vm_cfg or raw_mnt:
        if exp_slug is not None:
            eff_prof = exp_slug
        elif inst_dest or has_vm_cfg:
            eff_prof, _, _ = profiles.resolve_vm_runtime(inst_dest or None, vm_config=vm_cfg_p or None)
        else:
            env_p = os.environ.get("MEDCARE_PROFILE", "")
            eff_prof = profiles.validate_slug(env_p) if env_p else None
        st_dir = base_state if base_state is not None else validated_runtime_state_dir()
        inbox_dir = None
        if raw_mnt:
            mnt_dir = assert_strict_dir_no_symlinks(raw_mnt, expand_user=False)
            prof_marker = mnt_dir / "PROFILE"
            try:
                pm_st = prof_marker.lstat()
            except FileNotFoundError:
                pm_st = None
            if pm_st is not None:
                if stat.S_ISLNK(pm_st.st_mode) or not stat.S_ISREG(pm_st.st_mode) or pm_st.st_size > 64:
                    raise ValueError("invalid PROFILE marker on mount")
                export_prof = profiles.validate_slug(prof_marker.read_text(encoding="utf-8").strip())
            else:
                export_prof = None

            if eff_prof is None:
                if export_prof is not None:
                    raise ValueError(f"mount bound to profile {export_prof!r}, cannot use in unprofiled mode")
                if (mnt_dir / "profiles.json").exists() or (mnt_dir / "profiles").exists():
                    raise ValueError("multi-profile mount requires an active profile")
                if need_inbox:
                    inbox_dir = profiles.assert_no_symlinks_in_relpath(mnt_dir, "inbox")
            elif export_prof is not None:
                if export_prof != eff_prof:
                    raise ValueError(f"mount bound to {export_prof!r} != active profile {eff_prof!r}")
                if need_inbox:
                    inbox_dir = profiles.assert_no_symlinks_in_relpath(mnt_dir, "inbox")
            elif (mnt_dir / "profiles.json").exists():
                eff_prof, p_dir = profiles.resolve_profile(mnt_dir, eff_prof)
                if need_inbox:
                    inbox_dir = profiles.assert_no_symlinks_in_relpath(p_dir, "inbox")
            elif need_inbox:
                inbox_dir = profiles.assert_no_symlinks_in_relpath(mnt_dir, f"profiles/{eff_prof}/inbox")
        elif need_inbox:
            raise ValueError("VM runtime has no mounted inbox configured")
        return {"profile": eff_prof, "state_dir": st_dir, "inbox_dir": inbox_dir}

    st_dir = base_state if base_state is not None else validated_runtime_state_dir()
    sel = exp_slug if exp_slug is not None else profiles.effective_selector(None)

    enc_root = _find_enclosing_profile_workspace(st_dir)
    if enc_root is not None:
        if st_dir == (enc_root / "state").resolve(strict=False):
            eff_prof, prof_dir = profiles.resolve_profile(enc_root, sel)
            prof_st = profiles.default_state_dir(enc_root, eff_prof, prof_dir)
            prof_st.mkdir(mode=0o700, parents=True, exist_ok=True)
            eff_state = assert_strict_dir_no_symlinks(prof_st, expand_user=False)
            inbox_dir = profiles.assert_no_symlinks_in_relpath(prof_dir, "inbox") if need_inbox else None
            return {"profile": eff_prof, "state_dir": eff_state, "inbox_dir": inbox_dir}

        if sel is not None:
            eff_prof, prof_dir = profiles.resolve_profile(enc_root, sel)
            expected_st = profiles.default_state_dir(enc_root, eff_prof, prof_dir).resolve(strict=False)
            if st_dir != expected_st:
                raise ValueError(f"active profile {eff_prof!r} state {expected_st} mismatches MEDCARE_HOME {st_dir}")
            inbox_dir = profiles.assert_no_symlinks_in_relpath(prof_dir, "inbox") if need_inbox else None
            return {"profile": eff_prof, "state_dir": st_dir, "inbox_dir": inbox_dir}

        manifest = profiles.load_manifest(enc_root)
        matched_slugs = [
            slug
            for slug, entry in (manifest.get("profiles") or {}).items()
            if profiles.default_state_dir(
                enc_root, slug, profiles.resolve_rel_root(enc_root, entry["root"])
            ).resolve(strict=False) == st_dir
        ]
        if len(matched_slugs) != 1:
            raise ValueError(f"MEDCARE_HOME {st_dir} does not match a unique profile state directory in {enc_root / 'profiles.json'}")
        eff_prof, prof_dir = profiles.resolve_profile(enc_root, matched_slugs[0])
        inbox_dir = profiles.assert_no_symlinks_in_relpath(prof_dir, "inbox") if need_inbox else None
        return {"profile": eff_prof, "state_dir": st_dir, "inbox_dir": inbox_dir}

    case_root = assert_strict_dir_no_symlinks(st_dir.parent, expand_user=False)
    if sel is not None:
        raise ValueError(f"profile {sel!r} requested, but {case_root / 'profiles.json'} does not exist")
    inbox_dir = profiles.assert_no_symlinks_in_relpath(case_root, "inbox") if need_inbox else None
    return {"profile": None, "state_dir": st_dir, "inbox_dir": inbox_dir}


def active_runtime_profile(explicit_profile: str | None = None) -> str | None:
    return resolve_runtime_context(explicit_profile, need_inbox=False)["profile"]


def _validate_packs_state_payload(st: dict, sf: Path, expected_profile: str | None, check_profile: bool = True) -> tuple[list[str], dict[str, dict]]:
    if not isinstance(st, dict) or st.get("schema") != STATE_SCHEMA:
        raise ValueError(f"invalid packs state schema in {sf} (expected {STATE_SCHEMA!r})")
    if check_profile and st.get("profile") != expected_profile:
        raise ValueError(f"packs state profile mismatch in {sf}: expected {expected_profile!r}, got {st.get('profile')!r}")
    by_id = {p["id"]: p for p in load_catalog()["packs"]}
    raw_en = st.get("enabled_packs")
    raw_cfgs = st.get("pack_configs") or {}
    if not isinstance(raw_en, list) or not isinstance(raw_cfgs, dict):
        raise ValueError(f"malformed enabled_packs or pack_configs in {sf}")
    configs: dict[str, dict] = {}
    for k, v in raw_cfgs.items():
        if not isinstance(k, str) or k not in by_id or not isinstance(v, dict):
            raise ValueError(f"invalid pack_configs entry {k!r} in {sf}")
        configs[k] = dict(v)
    enabled = ["core-cpu"]
    for pid in raw_en:
        if not isinstance(pid, str) or pid not in by_id:
            raise ValueError(f"unknown pack {pid!r} in {sf}")
        if by_id[pid]["contains_noncommercial"]:
            pcfg = configs.get(pid)
            if not isinstance(pcfg, dict) or pcfg.get("allow_noncommercial") is not True:
                raise ValueError(
                    f"non-commercial pack {pid!r} in {sf} lacks explicit allow_noncommercial=true acknowledgment"
                )
        if pid not in enabled:
            enabled.append(pid)
    return enabled, configs


def read_packs_state(case_dir: str | Path, profile: str | None = None) -> dict:
    _, eff_prof, _, state_dir = _resolve_case_state_dir(case_dir, profile)
    sf = profiles.assert_no_symlinks_in_relpath(state_dir, PACKS_STATE_FILENAME)
    enabled = ["core-cpu"]
    configs: dict[str, dict] = {}
    if state_dir.exists():
        raw_b = _read_rel_regular_bytes(state_dir, PACKS_STATE_FILENAME)
        if raw_b is not None:
            st = json.loads(raw_b.decode("utf-8"))
            enabled, configs = _validate_packs_state_payload(st, sf, eff_prof, check_profile=True)
    return {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "state_file": str(sf),
        "enabled_packs": enabled,
        "pack_configs": configs,
    }


def require_state_noncommercial_opt_in(
    state_dir: str | Path,
    pack_id: str,
    *,
    expected_profile: str | None = None,
    strict_profile: bool = False,
) -> dict:
    st_root = assert_strict_dir_no_symlinks(state_dir, expand_user=False)
    if st_root == ENGINE_ROOT or st_root.is_relative_to(ENGINE_ROOT):
        raise ValueError("patient state directory must reside outside engine repository")
    sf = profiles.assert_no_symlinks_in_relpath(st_root, PACKS_STATE_FILENAME)
    raw_b = _read_rel_regular_bytes(st_root, PACKS_STATE_FILENAME)
    if raw_b is None:
        raise PermissionError(
            f"non-commercial model blocked: pack {pack_id!r} is not enabled with --allow-noncommercial in {sf}"
        )
    st = json.loads(raw_b.decode("utf-8"))
    want_prof = (
        profiles.validate_slug(expected_profile) if expected_profile is not None else None
    ) if strict_profile else active_runtime_profile(expected_profile)
    try:
        enabled, configs = _validate_packs_state_payload(st, sf, want_prof, check_profile=True)
    except ValueError as exc:
        raise PermissionError(f"non-commercial state validation failed: {exc}") from exc
    if pack_id not in enabled or configs.get(pack_id, {}).get("allow_noncommercial") is not True:
        raise PermissionError(
            f"non-commercial model blocked: pack {pack_id!r} requires explicit `medcare pack enable <case_dir> {pack_id} --allow-noncommercial`"
        )
    return configs[pack_id]


def list_packs(tier: str = "all", case_dir: str | Path | None = None, profile: str | None = None) -> dict:
    if tier not in ("cpu", "gpu", "all"):
        raise ValueError(f"unsupported tier {tier!r}; expected cpu|gpu|all")
    cat = load_catalog()
    enabled_set = {"core-cpu"}
    eff_prof = None
    if case_dir:
        st = read_packs_state(case_dir, profile=profile)
        enabled_set = set(st["enabled_packs"])
        eff_prof = st["profile"]
    items = [
        dict(pk, enabled=(pk["id"] in enabled_set))
        for pk in cat["packs"]
        if tier == "all" or pk["tier"] == tier
    ]
    out = {
        "schema": cat["schema"],
        "tier_filter": tier,
        "count": len(items),
        "shared_model_root_example": cat["shared_model_root_example"],
        "packs": items,
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def inspect_pack(pack_id: str) -> dict:
    pid = str(pack_id or "").strip()
    cat = load_catalog()
    for pk in cat["packs"]:
        if pk["id"] == pid:
            return dict(pk, shared_model_root_example=cat["shared_model_root_example"])
    valid = [p["id"] for p in cat["packs"]]
    raise ValueError(f"unknown pack {pack_id!r}; available packs: {valid}")


def _discrete_tier_label(vram_gib_unrounded: float) -> str:
    if vram_gib_unrounded >= 24.0:
        return "gpu-24g"
    if vram_gib_unrounded >= 16.0:
        return "gpu-16g"
    if vram_gib_unrounded > 0.0:
        return "gpu-sub16g"
    return "cpu"


def _uma_tier_label(uma_gib_unrounded: float) -> str:
    if uma_gib_unrounded >= 128.0:
        return "uma-128g"
    if uma_gib_unrounded >= 64.0:
        return "uma-64g"
    if uma_gib_unrounded >= 32.0:
        return "uma-32g"
    if uma_gib_unrounded > 0.0:
        return "uma-sub32g"
    return "cpu"


def _verified_uma_from_sysfs(host_ram_gib_unrounded: float | None) -> tuple[float, str] | None:
    proc_gpus = Path("/proc/driver/nvidia/gpus")
    if not proc_gpus.is_dir():
        return None
    for info_f in sorted(proc_gpus.glob("*/information")):
        try:
            txt = info_f.read_text(encoding="utf-8", errors="ignore").lower()
            if ("gb10" in txt or "grace blackwell" in txt or "integrated" in txt) and host_ram_gib_unrounded and host_ram_gib_unrounded > 0.0:
                # Host RAM is measured via /proc/meminfo, while usable UMA pool (90% headroom) is an estimate
                return host_ram_gib_unrounded * 0.90, "estimated"
        except Exception:
            continue
    return None


def _read_host_ram_gib() -> float | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) / (1024.0 * 1024.0)
                break
    return None


def detect_hardware_tier() -> dict:
    prof_json = os.environ.get("MEDCARE_HARDWARE_PROFILE_JSON", "").strip()
    if prof_json:
        raw_p = json.loads(prof_json)
        arch = str(raw_p.get("memory_architecture") or "cpu")
        if arch not in ("cpu", "discrete_vram", "unified_uma"):
            raise ValueError(f"invalid memory_architecture in MEDCARE_HARDWARE_PROFILE_JSON: {arch!r}")
        vram = float(raw_p.get("vram_gib", 0.0))
        uma = float(raw_p.get("uma_gib", 0.0))
        hram = float(raw_p.get("host_ram_gib", 16.0))
        msrc = str(raw_p.get("memory_source") or "declared")
        if msrc not in ("measured", "estimated", "declared"):
            raise ValueError(f"invalid memory_source: {msrc!r}")
        if arch == "unified_uma":
            tier = _uma_tier_label(uma)
        elif arch == "discrete_vram":
            tier = _discrete_tier_label(vram)
        else:
            tier = "cpu"
        return {
            "detected_tier": tier,
            "memory_architecture": arch,
            "memory_source": msrc,
            "host_ram_gib": hram,
            "vram_gib": vram,
            "uma_gib": uma,
            "source": "MEDCARE_HARDWARE_PROFILE_JSON",
        }

    env_hw = os.environ.get("MEDCARE_HARDWARE_TIER", "").strip().lower()
    if env_hw and env_hw in EXPLICIT_HARDWARE_PROFILES:
        return dict(EXPLICIT_HARDWARE_PROFILES[env_hw], source="MEDCARE_HARDWARE_TIER")

    ram_gib = _read_host_ram_gib()
    has_nv = Path("/dev/nvidiactl").exists() or Path("/proc/driver/nvidia/gpus").is_dir()
    if has_nv:
        nv_smi = shutil.which("nvidia-smi")
        if nv_smi:
            try:
                out = subprocess.check_output(
                    [nv_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                    timeout=3, stderr=subprocess.DEVNULL,
                ).decode("utf-8", errors="ignore").strip()
                discrete_mibs: list[float] = []
                saw_na_mem = False
                gpu_names: list[str] = []
                for ln in out.splitlines():
                    cols = [c.strip() for c in ln.split(",")]
                    if cols:
                        gpu_names.append(cols[0])
                    mem_s = cols[1] if len(cols) >= 2 else cols[0]
                    if mem_s.replace(".", "", 1).isdigit():
                        discrete_mibs.append(float(mem_s))
                    elif "n/a" in mem_s.lower() or "not supported" in mem_s.lower():
                        saw_na_mem = True
                if discrete_mibs:
                    # Strictly unrounded MiB -> GiB conversion before threshold comparison
                    exact_vram = max(discrete_mibs) / 1024.0
                    return {
                        "detected_tier": _discrete_tier_label(exact_vram),
                        "memory_architecture": "discrete_vram",
                        "memory_source": "measured",
                        "host_ram_gib": ram_gib,
                        "vram_gib": exact_vram,
                        "uma_gib": 0.0,
                        "gpu_names": gpu_names,
                        "source": "nvidia-smi",
                    }
                if saw_na_mem:
                    uma_res = _verified_uma_from_sysfs(ram_gib)
                    if uma_res is not None:
                        uma_cap, uma_msrc = uma_res
                        return {
                            "detected_tier": _uma_tier_label(uma_cap),
                            "memory_architecture": "unified_uma",
                            "memory_source": uma_msrc,
                            "host_ram_gib": ram_gib,
                            "vram_gib": 0.0,
                            "uma_gib": uma_cap,
                            "gpu_names": gpu_names,
                            "source": "sysfs_verified_uma",
                        }
            except Exception:
                pass
        uma_sysfs = _verified_uma_from_sysfs(ram_gib)
        if uma_sysfs is not None and platform.machine() == "aarch64":
            uma_cap, uma_msrc = uma_sysfs
            return {
                "detected_tier": _uma_tier_label(uma_cap),
                "memory_architecture": "unified_uma",
                "memory_source": uma_msrc,
                "host_ram_gib": ram_gib,
                "vram_gib": 0.0,
                "uma_gib": uma_cap,
                "source": "sysfs_verified_uma",
            }
    return {
        "detected_tier": "cpu",
        "memory_architecture": "cpu",
        "memory_source": "measured" if ram_gib is not None else "estimated",
        "host_ram_gib": ram_gib,
        "vram_gib": 0.0,
        "uma_gib": 0.0,
        "source": "cpu_default",
    }


def _check_pack_hardware_fit(pack: dict, hw: dict) -> tuple[bool, str | None]:
    hram = hw.get("host_ram_gib")
    arch = hw["memory_architecture"]
    if pack["tier"] == "cpu":
        if hram is not None and hram < float(pack["ram_peak_gib"]):
            return False, f"requires >= {pack['ram_peak_gib']} GiB host RAM (detected {hram:.3f} GiB)"
        return True, None
    if arch == "unified_uma":
        uma = float(hw.get("uma_gib") or 0.0)
        req_uma = max(float(pack["uma_peak_gib"]), float(pack["ram_peak_gib"])) if pack["id"] != "general-multimodal-gpu" else 12.0
        if uma < req_uma:
            return False, f"requires >= {req_uma} GiB unified memory (detected {uma:.3f} GiB UMA)"
        return True, None
    if arch == "discrete_vram":
        vram = float(hw.get("vram_gib") or 0.0)
        req_vram = float(pack["vram_peak_gib"])
        if vram < req_vram:
            return False, f"requires >= {req_vram} GiB discrete VRAM (detected {vram:.3f} GiB VRAM)"
        if hram is not None and hram < float(pack["ram_peak_gib"]):
            return False, f"requires >= {pack['ram_peak_gib']} GiB host RAM (detected {hram:.3f} GiB RAM)"
        return True, None
    return False, f"requires GPU ({pack['vram_peak_gib']} GiB VRAM or {pack['uma_peak_gib']} GiB UMA); current host is CPU-only"


def _scaled_models_for_hardware(pack: dict, hw: dict) -> list[dict]:
    arch = hw["memory_architecture"]
    vram = float(hw.get("vram_gib") or 0.0)
    uma = float(hw.get("uma_gib") or 0.0)
    hram = hw.get("host_ram_gib")
    out = []
    for m in pack["models"]:
        v_req = float(m.get("vram_req_gib", 0.0 if pack["tier"] == "cpu" else m["peak_mem_gib"]))
        u_req = float(m.get("uma_req_gib", m["peak_mem_gib"]))
        if v_req == 0.0 and m.get("min_hardware_tier", "cpu") == "cpu":
            fits = True if hram is None else (hram >= float(m["peak_mem_gib"]))
        elif arch == "unified_uma":
            fits = uma >= u_req
        elif arch == "discrete_vram":
            fits = vram >= v_req
        else:
            fits = False
        out.append({
            "model_id": m["model_id"],
            "pinned_revision": m["pinned_revision"],
            "spdx_license": m["spdx_license"],
            "license_classification": m["license_classification"],
            "peak_mem_gib": m["peak_mem_gib"],
            "vram_req_gib": v_req,
            "uma_req_gib": u_req,
            "optional": bool(m.get("optional", False)),
            "hardware_fit": fits,
        })
    return out


def _collect_index_signals(idx_data, modalities: set[str], text_blobs: list[str]) -> None:
    if isinstance(idx_data, dict):
        for m in idx_data.get("modalities") or []:
            if isinstance(m, str) and m.strip():
                modalities.add(m.strip().upper())
        for key in ("catalog", "series", "studies", "items"):
            sub = idx_data.get(key)
            if isinstance(sub, dict):
                for v in sub.values():
                    _collect_index_signals(v, modalities, text_blobs)
            elif isinstance(sub, list):
                for v in sub:
                    _collect_index_signals(v, modalities, text_blobs)
        for mod_k in ("modality", "Modality"):
            mv = idx_data.get(mod_k)
            if isinstance(mv, str) and mv.strip():
                modalities.add(mv.strip().upper())
        for txt_k in ("description", "SeriesDescription", "StudyDescription", "body_part", "BodyPartExamined", "region", "protocol", "specialty"):
            tv = idx_data.get(txt_k)
            if isinstance(tv, str) and tv.strip():
                text_blobs.append(tv.strip())
    elif isinstance(idx_data, list):
        for item in idx_data:
            _collect_index_signals(item, modalities, text_blobs)


def _walk_checked_tree(base_root: Path, rel_sub: str) -> tuple[list[str], list[Path]]:
    sub_dir = profiles.assert_no_symlinks_in_relpath(base_root, rel_sub)
    if not sub_dir.exists():
        return [], []
    if not sub_dir.is_dir():
        raise ValueError(f"expected directory at {sub_dir}")
    dir_names: list[str] = []
    rel_files: list[Path] = []

    def _recurse(cur: Path) -> None:
        with os.scandir(cur) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if entry.is_symlink():
                    raise ValueError(f"symlink forbidden in patient path: {entry.path}")
                if entry.name.startswith("."):
                    continue
                ep = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    dir_names.append(entry.name)
                    _recurse(ep)
                elif entry.is_file(follow_symlinks=False):
                    rel_files.append(ep.relative_to(base_root))

    _recurse(sub_dir)
    return dir_names, rel_files


def inspect_case(case_dir: str | Path, profile: str | None = None) -> dict:
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    for sub in ("records", "imaging", "inbox", "raw"):
        profiles.assert_no_symlinks_in_relpath(pdir, sub)

    modalities: set[str] = set()
    specialties: set[str] = set()
    text_blobs: list[str] = []
    audio_files = 0
    research_files = 0
    dicom_files = 0

    if state_dir.exists():
        for idx_name in ("imaging_index.json", "catalog.json"):
            raw_idx = _read_rel_regular_bytes(state_dir, idx_name, max_bytes=8_000_000)
            if raw_idx is not None:
                try:
                    _collect_index_signals(json.loads(raw_idx.decode("utf-8")), modalities, text_blobs)
                except Exception:
                    pass

    raw_dirs, raw_rels = _walk_checked_tree(pdir, "raw")
    text_blobs.extend(raw_dirs)
    sampled_dcm = 0
    for rel_entry in raw_rels:
        ext = rel_entry.suffix.lower()
        text_blobs.append(rel_entry.stem)
        if ext in AUDIO_EXTS:
            audio_files += 1
        elif ext in (".dcm", ".dicom") or rel_entry.name == "DICOMDIR":
            dicom_files += 1
            if ext in (".dcm", ".dicom") and sampled_dcm < 8:
                sampled_dcm += 1
                try:
                    raw_hdr = _read_rel_regular_bytes(pdir, rel_entry, max_bytes=4_000_000)
                    if raw_hdr is not None:
                        ds = pydicom.dcmread(io.BytesIO(raw_hdr), stop_before_pixels=True, force=False)
                        mod = str(ds.get("Modality") or "").strip().upper()
                        if mod:
                            modalities.add(mod)
                        for tag in ("BodyPartExamined", "StudyDescription", "SeriesDescription", "ProtocolName"):
                            val = str(ds.get(tag) or "").strip()
                            if val:
                                text_blobs.append(val)
                except Exception:
                    pass

    _, inbox_rels = _walk_checked_tree(pdir, "inbox")
    for base_d, rel_list in ((pdir, inbox_rels), *(([(state_dir, _walk_checked_tree(state_dir, "drafts")[1])] if state_dir.exists() else []))):
        for rel_f in rel_list:
            ext = rel_f.suffix.lower()
            text_blobs.append(rel_f.stem)
            if ext in AUDIO_EXTS:
                audio_files += 1
            elif ext in RESEARCH_EXTS:
                research_files += 1
            elif ext in (".txt", ".md", ".csv"):
                try:
                    raw_t = _read_rel_regular_bytes(base_d, rel_f, max_bytes=256_000)
                    if raw_t is not None:
                        text_blobs.append(raw_t.decode("utf-8", errors="ignore"))
                except ValueError as exc:
                    if "exceeds size cap" not in str(exc):
                        raise

    _, rec_rels = _walk_checked_tree(pdir, "records")
    _, img_rels = _walk_checked_tree(pdir, "imaging")
    for rf in [*rec_rels, *img_rels]:
        if rf.suffix.lower() in AUDIO_EXTS:
            audio_files += 1
        elif rf.suffix.lower() in RESEARCH_EXTS:
            research_files += 1

    raw_csv_b = _read_rel_regular_bytes(pdir, "imaging/index.csv", max_bytes=512_000)
    if raw_csv_b is not None:
        for row in csv.DictReader(io.StringIO(raw_csv_b.decode("utf-8", errors="ignore"))):
            line_join = " ".join(str(v or "") for v in row.values())
            if any(m in line_join for m in _TEMPLATE_MARKERS):
                continue
            mod = str(row.get("modality") or "").strip().upper()
            if mod:
                modalities.add(mod)
            text_blobs.append(line_join)

    for rel_doc in ("records/timeline.md", "imaging/reports.md", "records/events.csv", "records/exams.csv", "records/labs/results.csv", "records/pathology.csv"):
        raw_doc = _read_rel_regular_bytes(pdir, rel_doc, max_bytes=512_000)
        if raw_doc is not None:
            for ln in raw_doc.decode("utf-8", errors="ignore").splitlines():
                if any(m in ln for m in _TEMPLATE_MARKERS) or "待录入" in ln:
                    continue
                if rel_doc.endswith(".csv") and ln.startswith(("date,", "drug_name,", "report_id,")):
                    continue
                text_blobs.append(ln)

    corpus = "\n".join(text_blobs)
    if audio_files > 0:
        modalities.add("AUDIO")
        specialties.add("voice")
    if research_files > 0:
        specialties.add("research")
    if re.search(r"\bcbct\b", corpus, re.IGNORECASE):
        modalities.add("CBCT")
    if re.search(r"(?:\b(?:opg|orthopantomogram)\b|曲面断层|全景片)", corpus, re.IGNORECASE):
        modalities.add("OPG")
    if modalities & {"PX", "IO", "CBCT", "OPG"}:
        specialties.add("dental")

    for spec_name, rx in _SPECIALTY_REGEXES.items():
        if rx.search(corpus):
            specialties.add(spec_name)

    return {
        "case_dir": str(repo_dir),
        "profile": eff_prof,
        "resolved_profile_dir": str(pdir),
        "state_dir": str(state_dir),
        "detected_modalities": sorted(modalities),
        "detected_specialties": sorted(specialties),
        "audio_files_count": audio_files,
        "research_files_count": research_files,
        "dicom_files_sampled": dicom_files,
    }


def _raw_pack_argv(
    case_arg: str,
    pack_id: str,
    profile: str | None,
    has_nc: bool,
    allow_noncommercial: bool,
    model_root: str | None = None,
) -> list[str] | None:
    if has_nc and not allow_noncommercial:
        return None
    argv = ["./bin/medcare", "pack", "enable", case_arg, pack_id]
    if profile:
        argv.extend(["--profile", profile])
    if has_nc and allow_noncommercial:
        argv.append("--allow-noncommercial")
    if model_root:
        argv.extend(["--model-root", model_root])
    return argv


def _quote_argv(argv: list[str] | None, has_placeholder_case: bool) -> str | None:
    if argv is None:
        return None
    if not has_placeholder_case:
        return shlex.join(argv)
    return " ".join("<case_dir>" if tok == "<case_dir>" else shlex.quote(tok) for tok in argv)


def recommend_packs(
    case_dir: str | Path | None = None,
    *,
    profile: str | None = None,
    hardware: str = "auto",
    specialty: str | None = None,
    allow_noncommercial: bool = False,
) -> dict:
    if hardware not in VALID_HARDWARE_TIERS:
        raise ValueError(f"unsupported --hardware {hardware!r}; expected one of {VALID_HARDWARE_TIERS}")
    norm_spec = normalize_specialty(specialty)
    hw_probe = detect_hardware_tier() if hardware == "auto" else dict(EXPLICIT_HARDWARE_PROFILES[hardware])
    eff_hw = hw_probe["detected_tier"]

    inspection = inspect_case(case_dir, profile=profile) if case_dir else None
    eff_prof = inspection["profile"] if inspection else (profiles.effective_selector(profile))
    enabled_now = set(read_packs_state(case_dir, profile=profile)["enabled_packs"]) if case_dir else {"core-cpu"}
    has_placeholder_case = inspection is None
    case_arg = inspection["case_dir"] if inspection else "<case_dir>"

    active_specs = set(inspection["detected_specialties"]) if inspection else set()
    active_mods = set(inspection["detected_modalities"]) if inspection else set()
    if norm_spec:
        active_specs.add(norm_spec)

    cat = load_catalog()
    by_id = {p["id"]: p for p in cat["packs"]}
    matched: list[tuple[str, list[str]]] = [
        ("core-cpu", ["Built-in pure-CPU deterministic clinical, 16-bit DICOM & check1..check6 foundation (0 GPU)"]),
    ]
    if "voice" in active_specs or "AUDIO" in active_mods:
        matched.append(("voice-clinic-cpu", ["Clinic consultation audio (.mp3/.wav/.m4a/.flac/.ogg) or voice specialty detected"]))
    if "research" in active_specs:
        matched.append(("research-rag-cpu", ["Clinical literature RAG, PubMed/MedCPT, or cohort biostatistics workflow detected"]))
    if "hepatobiliary" in active_specs:
        matched.append(("hepatobiliary-gpu", ["Hepatobiliary/pancreatic/abdominal CT/MR surgical & Couinaud FLR% workflow matched"]))
    if "spine" in active_specs:
        matched.append(("spine-mri-gpu", ["Spine MRI/CT multi-structure segmentation & degenerative grading workflow matched"]))
    if "dental" in active_specs or (active_mods & {"CBCT", "OPG", "PX", "IO"}):
        matched.append(("dental-cbct-gpu", ["Dental/craniofacial 3D CBCT or OPG dentition & mandibular canal (IAN) workflow matched"]))

    has_imaging = bool(active_mods & {"CT", "MR", "US", "DX", "CR", "CBCT", "OPG", "PX", "IO"})
    has_gpu_hw = hw_probe["memory_architecture"] in ("discrete_vram", "unified_uma")
    if "general" in active_specs or has_imaging or (not active_specs and has_gpu_hw):
        matched.append((
            "general-multimodal-gpu",
            [f"Universal promptable segmentation & multimodal triage scaled to {hw_probe['memory_architecture']} ({eff_hw})"],
        ))

    recommended: list[dict] = []
    optional_gpu_upgrades: list[dict] = []
    for pid, reasons in matched:
        pk = by_id[pid]
        fits_hw, hw_gap = _check_pack_hardware_fit(pk, hw_probe)
        has_nc = pk["contains_noncommercial"]
        lic_ok = (not has_nc) or allow_noncommercial
        act_ready = fits_hw and lic_ok
        lic_warn = None
        lic_notice = None
        if has_nc:
            nc_names = ", ".join(pk["noncommercial_models"])
            lic_warn = (
                f"Contains non-commercial research weights ({nc_names}). "
                "Commercial use is prohibited without separate upstream licensing."
            )
            if not allow_noncommercial:
                lic_notice = (
                    f"Command withheld until non-commercial research eligibility is confirmed for {nc_names}; "
                    "pass --allow-noncommercial (and set MEDCARE_ALLOW_NONCOMMERCIAL=1 on GPU worker) if eligible."
                )
        elif pk["license_classification"] == "gated_terms_required":
            lic_warn = "Optional Google MedGemma / MedSigLIP models require accepting HAI-DEF terms on Hugging Face."
        elif pk["license_classification"] == "lgpl_subprocess":
            lic_warn = "LGPL-3.0 component runs via isolated CLI subprocess boundary."

        cand_argv = _raw_pack_argv(case_arg, pid, eff_prof, has_nc, allow_noncommercial)
        cand_sh_argv = _raw_pack_argv(case_arg, pid, eff_prof, has_nc, allow_noncommercial, model_root=SHARED_MODEL_ROOT_EXAMPLE)
        # Emit executable enable_command ONLY when activation_ready is True; use preconfigure_command when license-consented but hardware-deferred
        en_argv = cand_argv if act_ready else None
        sh_argv = cand_sh_argv if act_ready else None
        precfg_cmd = _quote_argv(cand_argv, has_placeholder_case) if (not fits_hw and lic_ok) else None

        entry = {
            "id": pid,
            "title": pk["title"],
            "tier": pk["tier"],
            "built_in": pk["built_in"],
            "already_enabled": pid in enabled_now,
            "hardware_fit": fits_hw,
            "hardware_gap_reason": hw_gap,
            "min_hardware_tier": pk["min_hardware_tier"],
            "disk_gb": pk["disk_gb"],
            "ram_peak_gib": pk["ram_peak_gib"],
            "vram_peak_gib": pk["vram_peak_gib"],
            "uma_peak_gib": pk["uma_peak_gib"],
            "license_classification": pk["license_classification"],
            "contains_noncommercial": has_nc,
            "requires_allow_noncommercial": has_nc,
            "required_opt_in_flag": "--allow-noncommercial" if (has_nc and not allow_noncommercial) else None,
            "activation_ready": act_ready,
            "license_warning": lic_warn,
            "license_notice": lic_notice,
            "matched_reasons": reasons,
            "scaled_models": _scaled_models_for_hardware(pk, hw_probe),
            "enable_argv": en_argv,
            "enable_command": _quote_argv(en_argv, has_placeholder_case),
            "shared_model_root_command": _quote_argv(sh_argv, has_placeholder_case),
            "preconfigure_command": precfg_cmd,
        }
        if fits_hw:
            recommended.append(entry)
        else:
            optional_gpu_upgrades.append(entry)

    recommended.sort(key=lambda x: (0 if x["tier"] == "cpu" else 1, 0 if x["built_in"] else 1))
    for idx, item in enumerate(recommended, start=1):
        item["priority"] = idx

    out = {
        "schema": "medcare-pack-recommendation.v1",
        "hardware_requested": hardware,
        "effective_hardware_tier": eff_hw,
        "hardware_probe": hw_probe,
        "specialty_requested": norm_spec,
        "allow_noncommercial": allow_noncommercial,
        "case_inspection": inspection,
        "recommended_packs": recommended,
        "optional_gpu_upgrades": optional_gpu_upgrades,
        "shared_model_root_instructions": (
            f"Mount a shared read-only model directory (e.g. {SHARED_MODEL_ROOT_EXAMPLE}) containing a verified "
            f"{MODELS_MANIFEST_FILENAME} checksum manifest, pass --model-root {shlex.quote(SHARED_MODEL_ROOT_EXAMPLE)} "
            f"on `medcare pack enable`, and set MEDCARE_MODEL_ROOT={shlex.quote(SHARED_MODEL_ROOT_EXAMPLE)} on GPU workers."
        ),
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def enable_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
    allow_noncommercial: bool = False,
    model_root: str | Path | None = None,
) -> dict:
    pk = inspect_pack(pack_id)
    if pk["contains_noncommercial"] and not allow_noncommercial:
        nc_str = ", ".join(pk["noncommercial_models"]) or pk["id"]
        raise ValueError(
            f"pack {pk['id']!r} includes non-commercial research models ({nc_str}); "
            "re-run with --allow-noncommercial to acknowledge non-commercial terms"
        )
    valid_mroot = validate_model_root(model_root, pack_id=pk["id"])
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    cur = read_packs_state(repo_dir, profile=eff_prof)

    enabled = list(cur["enabled_packs"])
    if pk["id"] not in enabled:
        enabled.append(pk["id"])
    cfgs = dict(cur["pack_configs"])
    entry_cfg = {
        "enabled_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tier": pk["tier"],
        "license_classification": pk["license_classification"],
        "allow_noncommercial": bool(allow_noncommercial) if pk["contains_noncommercial"] else False,
    }
    if valid_mroot is not None:
        entry_cfg["model_root"] = valid_mroot
    elif pk["id"] in cfgs and "model_root" in cfgs[pk["id"]]:
        entry_cfg["model_root"] = cfgs[pk["id"]]["model_root"]
    cfgs[pk["id"]] = entry_cfg

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    sf = profiles.assert_no_symlinks_in_relpath(state_dir, PACKS_STATE_FILENAME)
    payload = {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "enabled_packs": enabled,
        "pack_configs": cfgs,
    }
    with tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(payload, tf, ensure_ascii=False, indent=2)
        tf.write("\n")
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, sf)

    out = {
        "action": "enabled",
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "execution_scope": "workspace_pack_state",
        "worker_runtime_switch_required": "MEDCARE_ALLOW_NONCOMMERCIAL=1" if pk["contains_noncommercial"] else None,
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "state_file": str(sf),
        "enabled_packs": enabled,
        "pack_config": entry_cfg,
        "requires_plugin": pk.get("requires_plugin"),
        "license_classification": pk["license_classification"],
        "license_note": pk["license_note"],
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def disable_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
) -> dict:
    pk = inspect_pack(pack_id)
    if pk["built_in"]:
        raise ValueError(f"cannot disable built-in base pack {pk['id']!r}")
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    sf = profiles.assert_no_symlinks_in_relpath(state_dir, PACKS_STATE_FILENAME)
    enabled = ["core-cpu"]
    cfgs: dict[str, dict] = {}
    if state_dir.exists():
        raw_b = _read_rel_regular_bytes(state_dir, PACKS_STATE_FILENAME)
        if raw_b is not None:
            raw_st = json.loads(raw_b.decode("utf-8"))
            rem_st = dict(
                raw_st,
                enabled_packs=[x for x in (raw_st.get("enabled_packs") or []) if x != pk["id"]],
                pack_configs={k: v for k, v in (raw_st.get("pack_configs") or {}).items() if k != pk["id"]},
            )
            enabled, cfgs = _validate_packs_state_payload(rem_st, sf, eff_prof, check_profile=True)

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    payload = {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "enabled_packs": enabled,
        "pack_configs": cfgs,
    }
    with tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(payload, tf, ensure_ascii=False, indent=2)
        tf.write("\n")
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, sf)

    out = {
        "action": "disabled",
        "pack_id": pk["id"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "state_file": str(sf),
        "enabled_packs": enabled,
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def format_pack_list(res: dict) -> str:
    lines = [f"MedCare Model Packs (tier={res['tier_filter']}, count={res['count']}):"]
    for pk in res["packs"]:
        mem = (
            f"RAM ~{pk['ram_peak_gib']} GiB, 0 GPU"
            if pk["tier"] == "cpu"
            else f"VRAM ~{pk['vram_peak_gib']} GiB / UMA ~{pk['uma_peak_gib']} GiB"
        )
        st = "BUILT-IN" if pk["built_in"] else ("ENABLED" if pk.get("enabled") else "OPTIONAL")
        lines.append(
            f"  - {pk['id']} [{pk['tier'].upper()} | {st}] ({pk['disk_gb']} GB disk, {mem}, license={pk['license_classification']})"
        )
        lines.append(f"    Specialties: {', '.join(pk['specialties'])} | Modalities: {', '.join(pk['modalities'])}")
    lines.append(f"Shared read-only model root example: --model-root {shlex.quote(res['shared_model_root_example'])}")
    return "\n".join(lines)


def format_pack_inspect(pk: dict) -> str:
    lines = [
        f"Pack: {pk['id']} — {pk['title']}",
        f"Tier: {pk['tier']} (min_hardware={pk['min_hardware_tier']}, built_in={pk['built_in']})",
        f"Footprint: {pk['disk_gb']} GB disk | RAM {pk['ram_peak_gib']} GiB | VRAM {pk['vram_peak_gib']} GiB | UMA {pk['uma_peak_gib']} GiB",
        f"License: {pk['license_classification']} (contains_noncommercial={pk['contains_noncommercial']})",
        f"Note: {pk['license_note']}",
        f"Specialties: {', '.join(pk['specialties'])}",
        f"Modalities: {', '.join(pk['modalities'])}",
        "Verified Models:",
    ]
    for m in pk["models"]:
        opt = " [optional]" if m.get("optional") else ""
        lines.append(
            f"  * {m['model_id']}{opt} @ {m['pinned_revision']} ({m['spdx_license']}, {m['license_classification']}, {m['disk_gb']} GB, peak {m['peak_mem_gib']} GiB)"
        )
    return "\n".join(lines)


def format_recommendations(res: dict) -> str:
    hw = res["hardware_probe"]
    lines = [
        f"MedCare Pack Recommendations (tier={res['effective_hardware_tier']}, arch={hw['memory_architecture']}, "
        f"source={hw['memory_source']}, vram={hw['vram_gib']:.2f} GiB, uma={hw['uma_gib']:.2f} GiB):"
    ]
    insp = res.get("case_inspection")
    if insp:
        prof_s = f" [profile={insp['profile']}]" if insp.get("profile") else ""
        lines.append(
            f"Case: {insp['case_dir']}{prof_s} | Modalities={insp['detected_modalities'] or ['none']} | Specialties={insp['detected_specialties'] or ['general']}"
        )
    for item in res["recommended_packs"]:
        lines.append(
            f"  {item['priority']}. {item['id']} [{item['tier'].upper()}] — {item['title']} (license={item['license_classification']})"
        )
        if item["enable_command"]:
            lines.append(f"     Enable: {item['enable_command']}")
        else:
            lines.append(f"     License gate: {item['license_notice']}")
        if item.get("license_warning"):
            lines.append(f"     License warning: {item['license_warning']}")
    if res["optional_gpu_upgrades"]:
        lines.append("Deferred GPU Pack Upgrades (insufficient local GPU/UMA capacity):")
        for item in res["optional_gpu_upgrades"]:
            gap = f" [{item['hardware_gap_reason']}]" if item.get("hardware_gap_reason") else ""
            if item.get("preconfigure_command"):
                cmd_desc = f"preconfigure for remote GPU worker: {item['preconfigure_command']}"
            elif item.get("required_opt_in_flag"):
                cmd_desc = f"requires {item['required_opt_in_flag']} after confirming research eligibility"
            else:
                cmd_desc = "attach qualifying GPU worker first"
            lines.append(f"  - {item['id']}{gap}: {cmd_desc}")
            if item.get("license_warning"):
                lines.append(f"    License warning: {item['license_warning']}")
    lines.append(f"Shared Model Library: {res['shared_model_root_instructions']}")
    return "\n".join(lines)


def format_pack_mutation(res: dict) -> str:
    prof_s = f" (profile={res['profile']})" if res.get("profile") else ""
    lines = [
        f"Pack {res['pack_id']} {res['action']} for {res['case_dir']}{prof_s}",
        f"State file: {res['state_file']}",
        f"Enabled packs: {', '.join(res['enabled_packs'])}",
    ]
    cfg = res.get("pack_config") or {}
    if cfg.get("model_root"):
        lines.append(f"Model root: {cfg['model_root']}")
    if res.get("worker_runtime_switch_required"):
        lines.append(
            f"Runtime gate: workspace pack state recorded; non-commercial GPU inference also requires {res['worker_runtime_switch_required']} on the GPU worker."
        )
    if res.get("requires_plugin"):
        plg_cmd = shlex.join(["./bin/medcare", "plugin", "enable", res["case_dir"], res["requires_plugin"]])
        lines.append(f"Note: requires plugin '{res['requires_plugin']}' (`{plg_cmd}`).")
    return "\n".join(lines)


_SECRET_ENV_KEYS = ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
_HF_TOK_RE = re.compile(r"\bhf_[A-Za-z0-9]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_SHA256SUM_LINE_RE = re.compile(r"\A([0-9a-fA-F]{64})(?:  | \*|\t)(.+)\Z")
_TOKEN_SERIES_RE = re.compile(r"\A([0-9a-f]{16,64}):([A-Za-z0-9_.-]{1,64})\Z")


def _scrub_secrets(text: str) -> str:
    out = str(text or "")
    for k in _SECRET_ENV_KEYS:
        val = os.environ.get(k, "").strip()
        if val:
            out = out.replace(val, "[REDACTED]")
    out = _HF_TOK_RE.sub("[REDACTED]", out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    return out


def _normalize_safe_relpath(raw_rel: str | Path) -> str:
    raw_s = "" if raw_rel is None else str(raw_rel)
    if not raw_s or not raw_s.strip() or raw_s.startswith("/") or "\\" in raw_s or any(ord(c) < 32 or ord(c) == 127 for c in raw_s):
        raise ValueError(f"unsafe relative path: {raw_rel!r}")
    rel = Path(raw_s)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path traversal: {raw_rel!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative path: {raw_rel!r}")
    return "/".join(parts)


def _validate_prospective_path_no_symlinks(
    raw_path: str | Path,
    *,
    allow_inside_engine: bool = False,
) -> Path:
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s or not raw_s.strip() or "\\" in raw_s or any(ord(c) < 32 or ord(c) == 127 for c in raw_s):
        raise ValueError(f"invalid filesystem path: {raw_path!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    cur = Path(p.anchor)
    missing_tail: list[str] = []
    for idx, part in enumerate(p.parts[1:]):
        if missing_tail:
            missing_tail.append(part)
            continue
        nxt = cur / part
        try:
            st = nxt.lstat()
        except FileNotFoundError:
            missing_tail.append(part)
            continue
        if stat.S_ISLNK(st.st_mode):
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                cur = nxt.resolve(strict=False)
                continue
            raise ValueError(f"symlink component forbidden in path: {nxt}")
        cur = nxt
    resolved_base = cur.resolve(strict=True) if cur != Path(p.anchor) else cur
    final = resolved_base.joinpath(*missing_tail) if missing_tail else resolved_base
    if final == Path("/") or any(final == Path(sp) or final.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")):
        raise ValueError(f"unsafe system path forbidden: {final}")
    if not allow_inside_engine and (final == ENGINE_ROOT or final.is_relative_to(ENGINE_ROOT)):
        raise ValueError(f"target path must reside outside the medcare engine repository: {final}")
    return final


def _enforce_allowed_model_roots_prospective(target: Path) -> None:
    allowed_env = os.environ.get("MEDCARE_ALLOWED_MODEL_ROOTS", "").strip()
    if allowed_env:
        allowed_roots = [assert_strict_dir_no_symlinks(x.strip()) for x in allowed_env.split(":") if x.strip()]
        if not allowed_roots or not any(target == ar or target.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f"target model root {target} is outside approved MEDCARE_ALLOWED_MODEL_ROOTS")


def _ensure_dir_nofollow(target_dir: Path, mode: int = 0o755) -> Path:
    validated = _validate_prospective_path_no_symlinks(target_dir, allow_inside_engine=False)
    cur = Path(validated.anchor)
    for idx, part in enumerate(validated.parts[1:]):
        nxt = cur / part
        try:
            st = nxt.lstat()
            if stat.S_ISLNK(st.st_mode):
                if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                    cur = nxt.resolve(strict=False)
                    continue
                raise ValueError(f"symlink component forbidden in path: {nxt}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"non-directory component in path: {nxt}")
        except FileNotFoundError:
            os.mkdir(nxt, mode)
        cur = nxt
    return assert_strict_dir_no_symlinks(cur, expand_user=False)


def _atomic_write_file_nofollow(dst_path: Path, raw_bytes: bytes, *, mode: int = 0o644) -> Path:
    clean_dst = _validate_prospective_path_no_symlinks(dst_path, allow_inside_engine=False)
    parent = _ensure_dir_nofollow(clean_dst.parent, mode=0o700 if mode == 0o600 else 0o755)
    try:
        ex_st = clean_dst.lstat()
        if stat.S_ISLNK(ex_st.st_mode) or not stat.S_ISREG(ex_st.st_mode):
            raise ValueError(f"refusing to overwrite symlink or non-regular file: {clean_dst}")
    except FileNotFoundError:
        pass
    tmp_p = parent / f".{clean_dst.name}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    fd = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        mv = memoryview(raw_bytes)
        off = 0
        while off < len(mv):
            n = os.write(fd, mv[off:])
            if n <= 0:
                raise OSError(errno.EIO, "short write")
            off += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.chmod(tmp_p, mode)
        if clean_dst.is_symlink():
            raise ValueError(f"symlink forbidden at destination: {clean_dst}")
        os.replace(tmp_p, clean_dst)
    except Exception:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            tmp_p.unlink()
        raise
    return clean_dst


def _copy_rel_file_nofollow(src_root: Path, src_rel: str, dst_root: Path, dst_rel: str) -> str:
    norm_src = _normalize_safe_relpath(src_rel)
    norm_dst = _normalize_safe_relpath(dst_rel)
    profiles.assert_no_symlinks_in_relpath(src_root, norm_src)
    dst_full = dst_root / norm_dst
    dst_parent = _ensure_dir_nofollow(dst_full.parent, mode=0o755)
    try:
        ex_st = dst_full.lstat()
        if stat.S_ISLNK(ex_st.st_mode) or not stat.S_ISREG(ex_st.st_mode):
            raise ValueError(f"symlink or non-regular file forbidden in target_root: {dst_full}")
        existing_sha = _sha256_rel_nofollow(dst_root, norm_dst)
    except FileNotFoundError:
        existing_sha = None

    sfd = _open_rel_nofollow_fd(src_root, norm_src)
    tmp_p = dst_parent / f".{dst_full.name}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    dfd = -1
    try:
        st_in = os.fstat(sfd)
        if not stat.S_ISREG(st_in.st_mode) or st_in.st_size <= 0:
            raise ValueError(f"source model artifact must be a non-empty regular file: {src_root / norm_src}")
        dfd = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        h = hashlib.sha256()
        copied = 0
        while True:
            buf = os.read(sfd, 1024 * 1024)
            if not buf:
                break
            h.update(buf)
            mv = memoryview(buf)
            off = 0
            while off < len(mv):
                n = os.write(dfd, mv[off:])
                if n <= 0:
                    raise OSError(errno.EIO, "short write")
                off += n
            copied += len(buf)
        if copied != st_in.st_size:
            raise ValueError(f"concurrent size change while staging {src_root / norm_src}")
        digest = h.hexdigest()
        if existing_sha is not None and existing_sha != digest:
            raise ValueError(f"conflicting artifact digest at {dst_full} (refusing to clobber existing verified file)")
        os.fsync(dfd)
        os.close(dfd)
        dfd = -1
        os.chmod(tmp_p, 0o644)
        if dst_full.is_symlink():
            raise ValueError(f"symlink forbidden in target_root: {dst_full}")
        os.replace(tmp_p, dst_full)
        return digest
    except Exception:
        if dfd >= 0:
            os.close(dfd)
        with contextlib.suppress(FileNotFoundError):
            tmp_p.unlink()
        raise
    finally:
        os.close(sfd)


def _parse_sha256sums_nofollow(base_dir: Path, rel_sums: str = SHA256SUMS_FILENAME) -> dict[str, str] | None:
    raw = _read_rel_regular_bytes(base_dir, rel_sums, max_bytes=16_000_000)
    if raw is None:
        return None
    out: dict[str, str] = {}
    for lineno, raw_ln in enumerate(raw.decode("utf-8").splitlines(), start=1):
        ln = raw_ln.strip("\r")
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = _SHA256SUM_LINE_RE.match(ln)
        if not m:
            raise ValueError(f"malformed {SHA256SUMS_FILENAME} entry at line {lineno} in {base_dir / rel_sums}")
        sha_hex = m.group(1).lower()
        norm_rel = _normalize_safe_relpath(m.group(2))
        if norm_rel in out and out[norm_rel] != sha_hex:
            raise ValueError(f"conflicting {SHA256SUMS_FILENAME} digests for {norm_rel!r}")
        out[norm_rel] = sha_hex
    if not out:
        raise ValueError(f"empty {SHA256SUMS_FILENAME} in {base_dir}")
    return out


def _model_candidate_relpaths(m: dict) -> tuple[str, list[str], set[str]]:
    slug = model_slug(m["model_id"])
    rev_tag = model_rev_tag(m["pinned_revision"])
    base_id = model_base_id(m["model_id"])
    canonical = f"{slug}/{rev_tag}"
    raw_rev = str(m["pinned_revision"]).strip()
    cands = [canonical]
    if re.fullmatch(r"[0-9a-fA-F]{12,64}", raw_rev):
        cands.append(f"{slug}/{raw_rev.lower()}")
    if "/" in base_id and ".." not in base_id:
        cands.extend([f"{base_id}/{rev_tag}", base_id])
    cands.extend([slug, f"weights/{slug}"])
    preserve_native: set[str] = set()
    for al in m.get("archive_aliases") or []:
        norm_al = _normalize_safe_relpath(al)
        if norm_al not in cands:
            cands.append(norm_al)
        if not norm_al.startswith("wasserth--"):
            preserve_native.add(norm_al)
    dedup: list[str] = []
    for c in cands:
        if c not in dedup:
            dedup.append(c)
    return canonical, dedup, preserve_native


def _scan_rel_subtree_files_nofollow(base_dir: Path, rel_sub: str) -> list[str]:
    norm_sub = _normalize_safe_relpath(rel_sub)
    sub_path = profiles.assert_no_symlinks_in_relpath(base_dir, norm_sub)
    if not sub_path.exists():
        return []
    if not sub_path.is_dir():
        raise ValueError(f"expected directory for model subtree: {sub_path}")
    found: list[str] = []

    def _walk(cur: Path) -> None:
        with os.scandir(cur) as it:
            for ent in sorted(it, key=lambda e: e.name):
                if ent.is_symlink():
                    raise ValueError(f"symlink forbidden in model source tree: {ent.path}")
                ep = Path(ent.path)
                if ent.name.startswith(".") and ent.is_file(follow_symlinks=False):
                    continue
                if ent.is_dir(follow_symlinks=False):
                    _walk(ep)
                elif ent.is_file(follow_symlinks=False):
                    found.append(ep.relative_to(base_dir).as_posix())
                else:
                    raise ValueError(f"special non-regular file forbidden in model source tree: {ent.path}")

    _walk(sub_path)
    return found


def _locate_model_in_root_nofollow(root_dir: Path, m: dict) -> tuple[str, str, list[str]] | None:
    canonical, cands, preserve_native = _model_candidate_relpaths(m)
    for cand in cands:
        files = _scan_rel_subtree_files_nofollow(root_dir, cand)
        data_files = [f for f in files if Path(f).name != SHA256SUMS_FILENAME]
        if data_files:
            dst_sub = cand if cand in preserve_native else canonical
            return cand, dst_sub, data_files
    return None


def build_pack_manifest(
    model_root: str | Path,
    pack_ids: list[str] | tuple[str, ...] | None = None,
) -> dict:
    mf = write_models_manifest(model_root, pack_ids=pack_ids)
    verified_root = validate_model_root(model_root)
    assert verified_root is not None
    return {
        "schema": MANIFEST_SCHEMA,
        "model_root": verified_root,
        "manifest_file": str(Path(verified_root) / MODELS_MANIFEST_FILENAME),
        "verified_packs": mf["verified_packs"],
        "verified_files_count": len(mf["files"]),
        "files": mf["files"],
    }


def _http_get_bytes(url: str, *, hf_token: str | None = None, max_bytes: int = 16_000_000) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"upstream download requires https URL: {url!r}")
    headers = {"User-Agent": "medcare-pack-installer/2.0"}
    if hf_token and parsed.netloc.endswith("huggingface.co"):
        headers["Authorization"] = f"Bearer {hf_token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"upstream metadata response exceeded {max_bytes} bytes")
            return data
    except Exception as exc:
        raise RuntimeError(_scrub_secrets(f"upstream request failed for {url}: {exc}")) from None


def _stream_https_to_file(
    url: str,
    dst_file: Path,
    *,
    hf_token: str | None = None,
    expected_sha256: str | None = None,
    expected_md5: str | None = None,
) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"upstream download requires https URL: {url!r}")
    headers = {"User-Agent": "medcare-pack-installer/2.0"}
    if hf_token and parsed.netloc.endswith("huggingface.co"):
        headers["Authorization"] = f"Bearer {hf_token}"
    req = urllib.request.Request(url, headers=headers)
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    h_sha = hashlib.sha256()
    h_md5 = hashlib.md5() if expected_md5 else None
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=300) as resp, open(dst_file, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                h_sha.update(chunk)
                if h_md5 is not None:
                    h_md5.update(chunk)
                total += len(chunk)
    except Exception as exc:
        raise RuntimeError(_scrub_secrets(f"upstream download failed for {url}: {exc}")) from None
    if total <= 0:
        raise RuntimeError(f"upstream returned empty artifact for {url}")
    got_sha = h_sha.hexdigest()
    if expected_sha256 and got_sha != expected_sha256.lower():
        raise ValueError(f"upstream SHA-256 mismatch for {dst_file.name}: expected {expected_sha256}, got {got_sha}")
    if expected_md5 and h_md5 is not None and h_md5.hexdigest() != expected_md5.lower():
        raise ValueError(f"upstream MD5 mismatch for {dst_file.name}")
    return got_sha


def _download_model_from_upstream(m: dict, stage_model_dir: Path, *, hf_token: str | None = None) -> int:
    upstream = str(m["upstream"]).rstrip("/")
    rev = str(m["pinned_revision"]).strip()
    if upstream.startswith("https://huggingface.co/"):
        repo_id = upstream[len("https://huggingface.co/"):].strip("/")
        if importlib.util.find_spec("huggingface_hub") is not None:
            import huggingface_hub
            try:
                huggingface_hub.snapshot_download(
                    repo_id=repo_id,
                    revision=rev,
                    local_dir=str(stage_model_dir),
                    token=hf_token or None,
                )
            except Exception as exc:
                raise RuntimeError(_scrub_secrets(f"HuggingFace download failed for {repo_id}@{rev}: {exc}")) from None
            cache_sub = stage_model_dir / ".cache"
            if cache_sub.exists():
                shutil.rmtree(cache_sub)
            cnt = len(_scan_rel_subtree_files_nofollow(stage_model_dir.parent, stage_model_dir.name))
            if cnt <= 0:
                raise RuntimeError(f"no files downloaded for {repo_id}@{rev}")
            return cnt

        tree_url = f"https://huggingface.co/api/models/{repo_id}/tree/{urllib.parse.quote(rev, safe='')}?recursive=true"
        entries = json.loads(_http_get_bytes(tree_url, hf_token=hf_token))
        if not isinstance(entries, list) or not entries:
            raise RuntimeError(f"empty upstream file tree for {repo_id}@{rev}")
        downloaded = 0
        for ent in entries:
            if not isinstance(ent, dict) or ent.get("type") != "file":
                continue
            rpath = _normalize_safe_relpath(str(ent.get("path") or ""))
            if Path(rpath).name.startswith("."):
                continue
            lfs = ent.get("lfs") if isinstance(ent.get("lfs"), dict) else None
            exp_sha = str(lfs.get("oid") or "") if lfs else None
            if exp_sha and not SHA256_RE.fullmatch(exp_sha.lower()):
                exp_sha = None
            f_url = f"https://huggingface.co/{repo_id}/resolve/{urllib.parse.quote(rev, safe='')}/{urllib.parse.quote(rpath, safe='/')}"
            _stream_https_to_file(f_url, stage_model_dir / rpath, hf_token=hf_token, expected_sha256=exp_sha)
            downloaded += 1
        if downloaded <= 0:
            raise RuntimeError(f"zero regular files downloaded for {repo_id}@{rev}")
        return downloaded

    if upstream.startswith("https://zenodo.org/records/"):
        rec_id = upstream.rsplit("/", 1)[-1].strip()
        if not rec_id.isdigit():
            raise ValueError(f"invalid Zenodo record URL: {upstream!r}")
        rec_doc = json.loads(_http_get_bytes(f"https://zenodo.org/api/records/{rec_id}"))
        z_files = rec_doc.get("files") or []
        if not z_files:
            raise RuntimeError(f"Zenodo record {rec_id} contains no downloadable files")
        downloaded = 0
        for zf in z_files:
            key = _normalize_safe_relpath(str(zf.get("key") or ""))
            dl_url = str((zf.get("links") or {}).get("self") or "")
            chk = str(zf.get("checksum") or "")
            exp_sha = chk.split(":", 1)[1] if chk.startswith("sha256:") else None
            exp_md5 = chk.split(":", 1)[1] if chk.startswith("md5:") else None
            _stream_https_to_file(dl_url, stage_model_dir / key, expected_sha256=exp_sha, expected_md5=exp_md5)
            downloaded += 1
        return downloaded

    if upstream.startswith("https://github.com/"):
        gh_repo = upstream[len("https://github.com/"):].strip("/")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", rev):
            raise ValueError(f"GitHub upstream {gh_repo} requires 40-char pinned commit SHA, got {rev!r}")
        tar_url = f"https://codeload.github.com/{gh_repo}/tar.gz/{rev}"
        _stream_https_to_file(tar_url, stage_model_dir / f"source-{rev[:8]}.tar.gz")
        return 1

    raise ValueError(f"unsupported upstream endpoint for {m['model_id']!r}: {upstream!r}")


def _match_model_in_list(models: list[dict], selector: str) -> dict | None:
    sel = str(selector or "").strip()
    if not sel or ".." in sel or sel.startswith("/") or "\\" in sel:
        return None
    sel_low = sel.lower()
    for m in models:
        mid = m["model_id"]
        if sel == mid or sel_low in (mid.lower(), model_base_id(mid).lower(), model_slug(mid)):
            return m
    return None


def install_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
    source_root: str | Path | None = None,
    target_root: str | Path | None = None,
    from_upstream: bool = False,
    include_optional: bool = False,
    model_filter: str | None = None,
    allow_noncommercial: bool = False,
    accept_gated_terms: bool = False,
    enable: bool = False,
    dry_run: bool = False,
) -> dict:
    pk = inspect_pack(pack_id)
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    has_src = source_root is not None and str(source_root).strip() != ""
    if has_src and from_upstream:
        raise ValueError("pass either --source-root or --from-upstream, not both")
    src_dir = assert_strict_dir_no_symlinks(source_root) if has_src else None

    raw_dst = target_root if (target_root is not None and str(target_root).strip() != "") else (state_dir / "models")
    dst_dir = _validate_prospective_path_no_symlinks(raw_dst, allow_inside_engine=False)
    _enforce_allowed_model_roots_prospective(dst_dir)

    cand_models = list(pk["models"])
    if model_filter:
        matched_m = _match_model_in_list(cand_models, model_filter)
        if matched_m is None:
            raise ValueError(f"model {model_filter!r} not found in pack {pk['id']!r}")
        cand_models = [matched_m]

    missing_flags: list[str] = []
    if pk["contains_noncommercial"] and not allow_noncommercial:
        missing_flags.append("--allow-noncommercial")
    if pk["contains_gated_terms"] and not accept_gated_terms:
        missing_flags.append("--accept-gated-terms")
    license_checks = {
        "pack_license_classification": pk["license_classification"],
        "contains_noncommercial": pk["contains_noncommercial"],
        "noncommercial_models": pk["noncommercial_models"],
        "allow_noncommercial_passed": bool(allow_noncommercial),
        "contains_gated_terms": pk["contains_gated_terms"],
        "gated_terms_models": pk["gated_terms_models"],
        "accept_gated_terms_passed": bool(accept_gated_terms),
        "gates_satisfied": len(missing_flags) == 0,
        "missing_flags": missing_flags,
    }

    plan_models = []
    for m in cand_models:
        canon_sub = "builtin" if pk["built_in"] else f"{model_slug(m['model_id'])}/{model_rev_tag(m['pinned_revision'])}"
        plan_models.append({
            "model_id": m["model_id"],
            "upstream": m["upstream"],
            "pinned_revision": m["pinned_revision"],
            "spdx_license": m["spdx_license"],
            "license_classification": m["license_classification"],
            "optional": bool(m.get("optional", False)),
            "disk_gb": m["disk_gb"],
            "target_subdir": canon_sub,
            "target_path": "builtin" if pk["built_in"] else str(dst_dir / canon_sub),
        })

    if dry_run:
        out_plan = {
            "schema": INSTALL_SCHEMA,
            "status": "DRY_RUN",
            "pack_id": pk["id"],
            "tier": pk["tier"],
            "case_dir": str(repo_dir),
            "resolved_profile_dir": str(pdir),
            "source_mode": "source_root" if src_dir else ("upstream" if from_upstream else ("builtin" if pk["built_in"] else "plan_only")),
            "source_root": str(src_dir) if src_dir else None,
            "target_root": None if pk["built_in"] else str(dst_dir),
            "python_packages": pk["python_packages"],
            "models": plan_models,
            "license_checks": license_checks,
            "will_enable": bool(enable),
            "filesystem_writes": 0,
            "network_calls": 0,
        }
        if eff_prof is not None:
            out_plan["profile"] = eff_prof
        return out_plan

    # Hard-gates BEFORE any staging, network calls, or target directory creation
    if pk["contains_noncommercial"] and not allow_noncommercial:
        nc_str = ", ".join(pk["noncommercial_models"]) or pk["id"]
        raise PermissionError(
            f"pack {pk['id']!r} contains non-commercial research models ({nc_str}); "
            "pass --allow-noncommercial before staging or downloading weights"
        )
    if pk["contains_gated_terms"] and not accept_gated_terms:
        gt_str = ", ".join(pk["gated_terms_models"]) or pk["id"]
        raise PermissionError(
            f"pack {pk['id']!r} contains gated-terms models ({gt_str}); "
            "accept upstream terms and pass --accept-gated-terms before staging or downloading weights"
        )

    if pk["built_in"]:
        en_res = enable_pack(repo_dir, pk["id"], profile=eff_prof) if enable else None
        out_bi = {
            "schema": INSTALL_SCHEMA,
            "status": "INSTALLED",
            "pack_id": pk["id"],
            "tier": pk["tier"],
            "case_dir": str(repo_dir),
            "source_mode": "builtin",
            "target_root": None,
            "manifest_file": None,
            "python_packages": pk["python_packages"],
            "staged_models": [m["model_id"] for m in cand_models],
            "skipped_optional_models": [],
            "staged_files_count": 0,
            "sha256sums_verified": False,
            "validated_model_root": True,
            "enabled": bool(enable),
            "enable_result": en_res,
        }
        if eff_prof is not None:
            out_bi["profile"] = eff_prof
        return out_bi

    if src_dir is None and not from_upstream:
        raise ValueError(f"pack {pk['id']!r} install requires --source-root <dir> or --from-upstream (or --dry-run)")

    existing_packs: list[str] = []
    if dst_dir.exists():
        checked_dst = assert_strict_dir_no_symlinks(dst_dir, expand_user=False)
        existing_mf_b = _read_rel_regular_bytes(checked_dst, MODELS_MANIFEST_FILENAME)
        if existing_mf_b is not None:
            verify_model_root_manifest(checked_dst)
            existing_doc = json.loads(existing_mf_b.decode("utf-8"))
            existing_packs = [x for x in (existing_doc.get("verified_packs") or []) if isinstance(x, str)]

    staged_models: list[str] = []
    skipped_optional: list[str] = []
    staged_files_count = 0
    sums_verified = False

    if src_dir is not None:
        top_sums = _parse_sha256sums_nofollow(src_dir)
        copy_ops: list[tuple[str, str]] = []
        for m in cand_models:
            located = _locate_model_in_root_nofollow(src_dir, m)
            if located is None:
                if m.get("optional") and not include_optional and not model_filter:
                    skipped_optional.append(m["model_id"])
                    continue
                raise ValueError(
                    f"required model {m['model_id']!r} (rev {m['pinned_revision']}) not found in --source-root {src_dir}"
                )
            src_sub, dst_sub, src_rel_files = located
            local_sums = None
            if top_sums is None:
                local_sums = _parse_sha256sums_nofollow(src_dir, f"{src_sub}/{SHA256SUMS_FILENAME}")

            if top_sums is not None:
                sums_verified = True
                expected_under_sub = {k for k in top_sums if k == src_sub or k.startswith(f"{src_sub}/")}
                missing_from_disk = sorted(expected_under_sub - set(src_rel_files))
                if missing_from_disk:
                    raise ValueError(f"missing source files declared in {SHA256SUMS_FILENAME}: {missing_from_disk[:3]}")
                for srel in src_rel_files:
                    if srel not in top_sums:
                        raise ValueError(f"unlisted source file {srel!r} missing from {src_dir / SHA256SUMS_FILENAME}")
                    actual_sha = _sha256_rel_nofollow(src_dir, srel)
                    if actual_sha != top_sums[srel]:
                        raise ValueError(f"SHA-256 mismatch for source artifact {srel!r} in {src_dir}")
            elif local_sums is not None:
                sums_verified = True
                rel_set = {Path(srel).relative_to(src_sub).as_posix() for srel in src_rel_files}
                missing_local = sorted(set(local_sums) - rel_set)
                if missing_local:
                    raise ValueError(f"missing source files declared in {src_sub}/{SHA256SUMS_FILENAME}: {missing_local[:3]}")
                for srel in src_rel_files:
                    inner = Path(srel).relative_to(src_sub).as_posix()
                    if inner not in local_sums:
                        raise ValueError(f"unlisted source file {inner!r} missing from {src_sub}/{SHA256SUMS_FILENAME}")
                    if _sha256_rel_nofollow(src_dir, srel) != local_sums[inner]:
                        raise ValueError(f"SHA-256 mismatch for source artifact {srel!r} in {src_dir}")
            else:
                for srel in src_rel_files:
                    _sha256_rel_nofollow(src_dir, srel)

            for srel in src_rel_files:
                inner_rel = Path(srel).relative_to(src_sub).as_posix()
                copy_ops.append((srel, f"{dst_sub}/{inner_rel}"))
            staged_models.append(m["model_id"])

        _ensure_dir_nofollow(dst_dir, mode=0o755)
        for srel, drel in copy_ops:
            _copy_rel_file_nofollow(src_dir, srel, dst_dir, drel)
            staged_files_count += 1
    else:
        if any(os.environ.get(k, "").strip().lower() in ("1", "true", "yes") for k in ("HF_HUB_OFFLINE", "MEDCARE_OFFLINE")):
            raise RuntimeError("cannot run --from-upstream while HF_HUB_OFFLINE or MEDCARE_OFFLINE is enabled; pass --source-root")
        hf_tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip() or None
        models_to_dl = [m for m in cand_models if (not m.get("optional")) or include_optional or bool(model_filter)]
        skipped_optional = [m["model_id"] for m in cand_models if m not in models_to_dl]
        with tempfile.TemporaryDirectory(prefix="mcpack_dl_") as tmp_dl_s:
            tmp_dl = Path(tmp_dl_s)
            os.chmod(tmp_dl, 0o700)
            dl_ops: list[tuple[str, str]] = []
            for m in models_to_dl:
                canon_sub = f"{model_slug(m['model_id'])}/{model_rev_tag(m['pinned_revision'])}"
                m_stage = tmp_dl / canon_sub
                m_stage.mkdir(parents=True, exist_ok=True)
                _download_model_from_upstream(m, m_stage, hf_token=hf_tok)
                rel_files = _scan_rel_subtree_files_nofollow(tmp_dl, canon_sub)
                if not rel_files:
                    raise RuntimeError(f"upstream download produced zero verifiable files for {m['model_id']}")
                for r_f in rel_files:
                    dl_ops.append((r_f, r_f))
                staged_models.append(m["model_id"])
            _ensure_dir_nofollow(dst_dir, mode=0o755)
            for srel, drel in dl_ops:
                _copy_rel_file_nofollow(tmp_dl, srel, dst_dir, drel)
                staged_files_count += 1
        sums_verified = True

    merged_packs = list(dict.fromkeys([*existing_packs, pk["id"]]))
    mf_payload = write_models_manifest(dst_dir, pack_ids=merged_packs)
    verified_target = validate_model_root(dst_dir, pack_id=pk["id"])
    assert verified_target is not None

    en_res = (
        enable_pack(
            repo_dir,
            pk["id"],
            profile=eff_prof,
            allow_noncommercial=allow_noncommercial,
            model_root=verified_target,
        )
        if enable
        else None
    )
    out = {
        "schema": INSTALL_SCHEMA,
        "status": "INSTALLED",
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "source_mode": "source_root" if src_dir else "upstream",
        "source_root": str(src_dir) if src_dir else None,
        "target_root": verified_target,
        "manifest_file": str(Path(verified_target) / MODELS_MANIFEST_FILENAME),
        "verified_packs": mf_payload["verified_packs"],
        "python_packages": pk["python_packages"],
        "staged_models": staged_models,
        "skipped_optional_models": skipped_optional,
        "staged_files_count": staged_files_count,
        "manifest_files_count": len(mf_payload["files"]),
        "sha256sums_verified": sums_verified,
        "validated_model_root": True,
        "license_checks": license_checks,
        "enabled": bool(enable),
        "enable_result": en_res,
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


_CPU_SUBPROCESS_ADAPTER_SCRIPT = r"""
import importlib.util, json, os, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
mods = req.get("runtime_modules") or []
missing = [m for m in mods if importlib.util.find_spec(m) is None]
if missing:
    sys.stdout.write(json.dumps({
        "ok": False,
        "reason": "missing_runtime",
        "missing_modules": missing,
        "worker_pid": os.getpid(),
    }))
    sys.exit(3)

action = req["action"]
model_target = req.get("model_dir") or req["model_id"]
in_path = req["input_path"]

if action == "asr_faster_whisper":
    import faster_whisper
    mdl = faster_whisper.WhisperModel(model_target, device="cpu", compute_type="int8", local_files_only=True)
    segs, info = mdl.transcribe(in_path)
    seg_list = [str(getattr(s, "text", s)).strip() for s in segs]
    res = {
        "transcript": " ".join(x for x in seg_list if x),
        "segments_count": len(seg_list),
        "language": str(getattr(info, "language", "unknown")),
    }
elif action == "asr_sensevoice":
    import funasr
    mdl = funasr.AutoModel(model=model_target, device="cpu", disable_update=True)
    out = mdl.generate(input=in_path) or []
    texts = [str(it.get("text", "")).strip() for it in out if isinstance(it, dict)]
    res = {"transcript": " ".join(x for x in texts if x), "segments_count": len(out)}
elif action == "embed_transformers_cls":
    import transformers
    raw_txt = Path(in_path).read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_txt)
        texts = parsed if isinstance(parsed, list) else (parsed.get("texts") or parsed.get("queries") or [raw_txt])
    except Exception:
        texts = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()] or [raw_txt]
    texts = [str(t) for t in texts[:64]]
    tok = transformers.AutoTokenizer.from_pretrained(model_target, local_files_only=True)
    mdl = transformers.AutoModel.from_pretrained(model_target, local_files_only=True)
    enc = tok(texts, padding=True, truncation=True, return_tensors="pt")
    out = mdl(**enc)
    last_h = getattr(out, "last_hidden_state", out[0])
    cls_vec = last_h[:, 0, :]
    dim = int(cls_vec.shape[-1])
    res = {"texts_encoded": len(texts), "embedding_dim": dim}
else:
    raise ValueError(f"unsupported CPU adapter action: {action!r}")

sys.stdout.write(json.dumps({
    "ok": True,
    "worker_pid": os.getpid(),
    "offline_enforced": os.environ.get("HF_HUB_OFFLINE") == "1",
    "action": action,
    "result": res,
}))
"""


def _pack_action_entries(pk: dict) -> list[dict]:
    entries = [dict(m) for m in pk["models"]]
    if pk["id"] == "core-cpu":
        entries.append({
            "model_id": "RapidAI/RapidOCR",
            "upstream": "https://github.com/RapidAI/RapidOCR",
            "pinned_revision": "v1.4.4",
            "spdx_license": "Apache-2.0",
            "license_classification": "commercial_ok",
            "optional": False,
            "min_hardware_tier": "cpu",
            "role": "Built-in offline CPU ONNXRuntime row-aligned medical document OCR",
            "dispatch": {
                "mode": "builtin_cpu_ocr",
                "action": "ocr_inbox_cpu",
                "runtime_modules": ["rapidocr_onnxruntime"],
                "input_kind": "image_file",
            },
        })
    elif pk["id"] == "hepatobiliary-gpu":
        entries.append({
            "model_id": "RapidAI/RapidOCR",
            "upstream": "https://github.com/RapidAI/RapidOCR",
            "pinned_revision": "v1.4.4",
            "spdx_license": "Apache-2.0",
            "license_classification": "commercial_ok",
            "optional": False,
            "min_hardware_tier": "cpu",
            "role": "Stateless GPU worker row-aligned medical document OCR",
            "dispatch": {
                "mode": "gpu_worker",
                "action": "ocr",
                "runtime_modules": ["rapidocr_onnxruntime"],
                "input_kind": "inbox_image",
            },
        })
    return entries


def _resolve_input_spec_no_symlinks(raw_input: str, profile_dir: Path) -> tuple[str | None, Path | None]:
    val = str(raw_input or "").strip()
    if not val:
        return None, None
    if "\\" in val or any(ord(c) < 32 or ord(c) == 127 for c in val):
        raise ValueError(f"invalid --input value: {raw_input!r}")
    m_ts = _TOKEN_SERIES_RE.match(val)
    if m_ts:
        return val, None
    cand = _validate_prospective_path_no_symlinks(val, allow_inside_engine=True)
    if not cand.exists() and not Path(val).is_absolute():
        inbox_cand = profiles.assert_no_symlinks_in_relpath(profile_dir, f"inbox/{_normalize_safe_relpath(val)}")
        if inbox_cand.exists():
            cand = inbox_cand
    try:
        st = cand.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"--input file does not exist: {raw_input!r}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"--input must be a non-symlink regular file (or <token>:<series>): {cand}")
    return str(cand), cand


def _resolve_adapter_python() -> str:
    raw_py = os.environ.get("MEDCARE_PACK_PYTHON", "").strip()
    if not raw_py:
        return sys.executable
    if "\\" in raw_py or any(ord(c) < 32 or ord(c) == 127 for c in raw_py) or ".." in Path(raw_py).parts:
        raise ValueError(f"unsafe MEDCARE_PACK_PYTHON: {raw_py!r}")
    p = Path(raw_py).expanduser()
    if not p.is_file() or not os.access(p, os.X_OK):
        raise ValueError(f"MEDCARE_PACK_PYTHON is not an executable file: {raw_py!r}")
    return str(p)


def _clean_subprocess_env(*, allow_nc: bool, verified_mroot: str | None) -> dict[str, str]:
    sub_env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
    sub_env["HF_HUB_OFFLINE"] = "1"
    sub_env["TRANSFORMERS_OFFLINE"] = "1"
    sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    sub_env["MEDCARE_ALLOW_NONCOMMERCIAL"] = "1" if allow_nc else "0"
    if verified_mroot:
        sub_env["MEDCARE_MODEL_ROOT"] = verified_mroot
    return sub_env


def run_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
    list_actions: bool = False,
    model: str | None = None,
    input_path: str | None = None,
    output_path: str | None = None,
    model_root: str | Path | None = None,
    task: str | None = None,
    dry_run: bool = False,
    allow_noncommercial: bool = False,
) -> dict:
    pk = inspect_pack(pack_id)
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    st = read_packs_state(repo_dir, profile=eff_prof)
    actions = _pack_action_entries(pk)

    if list_actions:
        if model_root:
            validate_model_root(model_root, pack_id=pk["id"])
        act_items = []
        for idx, ent in enumerate(actions):
            disp = ent["dispatch"]
            act_items.append({
                "model_id": ent["model_id"],
                "default": idx == 0,
                "optional": bool(ent.get("optional", False)),
                "pinned_revision": ent["pinned_revision"],
                "spdx_license": ent["spdx_license"],
                "license_classification": ent["license_classification"],
                "dispatch_mode": disp["mode"],
                "action": disp["action"],
                "input_kind": disp.get("input_kind", "file"),
                "runtime_modules": disp.get("runtime_modules", []),
                "role": ent.get("role", ""),
            })
        out_ls = {
            "schema": ACTIONS_SCHEMA,
            "status": "LIST_ACTIONS",
            "exit_code": PACK_EXIT_OK,
            "pack_id": pk["id"],
            "tier": pk["tier"],
            "case_dir": str(repo_dir),
            "pack_enabled": pk["id"] in st["enabled_packs"],
            "contains_noncommercial": pk["contains_noncommercial"],
            "python_packages": pk["python_packages"],
            "actions_count": len(act_items),
            "actions": act_items,
        }
        if eff_prof is not None:
            out_ls["profile"] = eff_prof
        return out_ls

    if pk["id"] not in st["enabled_packs"]:
        raise PermissionError(
            f"pack {pk['id']!r} is disabled for workspace {repo_dir}; enable it first via `medcare pack enable`"
        )

    sel_model = _match_model_in_list(actions, model) if (model and str(model).strip()) else actions[0]
    if sel_model is None:
        valid_ids = [a["model_id"] for a in actions]
        raise ValueError(f"unknown --model {model!r} for pack {pk['id']!r}; choose from {valid_ids}")

    needs_nc = pk["contains_noncommercial"] or sel_model["license_classification"] == "non_commercial_research_only"
    if needs_nc:
        require_state_noncommercial_opt_in(state_dir, pk["id"], expected_profile=eff_prof, strict_profile=True)
        if not allow_noncommercial:
            raise PermissionError(
                f"pack {pk['id']!r} / model {sel_model['model_id']!r} requires explicit --allow-noncommercial on `medcare pack run`"
            )

    raw_mroot = (
        str(model_root).strip()
        if (model_root is not None and str(model_root).strip() != "")
        else str((st["pack_configs"].get(pk["id"]) or {}).get("model_root") or os.environ.get("MEDCARE_MODEL_ROOT", "")).strip()
    )
    verified_mroot = validate_model_root(raw_mroot, pack_id=pk["id"]) if raw_mroot else None
    resolved_model_dir: str | None = None
    if verified_mroot and sel_model["pinned_revision"] != "builtin" and sel_model["model_id"] != "RapidAI/RapidOCR":
        loc = _locate_model_in_root_nofollow(Path(verified_mroot), sel_model)
        if loc is not None:
            resolved_model_dir = str(Path(verified_mroot) / loc[0])

    disp = sel_model["dispatch"]
    eff_task = str(task or "").strip() or disp.get("default_task")
    in_spec, in_file = _resolve_input_spec_no_symlinks(input_path or "", pdir) if (input_path and str(input_path).strip()) else (None, None)
    out_file = _validate_prospective_path_no_symlinks(output_path, allow_inside_engine=False) if (output_path and str(output_path).strip()) else None

    base_receipt = {
        "schema": RUN_RECEIPT_SCHEMA,
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "model_id": sel_model["model_id"],
        "pinned_revision": sel_model["pinned_revision"],
        "spdx_license": sel_model["spdx_license"],
        "license_classification": sel_model["license_classification"],
        "dispatch_mode": disp["mode"],
        "action": disp["action"],
        "task": eff_task,
        "verified_model_root": verified_mroot,
        "resolved_model_dir": resolved_model_dir,
        "input": in_spec,
        "output": str(out_file) if out_file else None,
        "python_packages": pk["python_packages"],
        "license_gate": {
            "noncommercial_required": needs_nc,
            "workspace_opt_in": needs_nc,
            "cli_allow_noncommercial": bool(allow_noncommercial),
            "worker_env_required": "MEDCARE_ALLOW_NONCOMMERCIAL=1" if needs_nc else None,
            "worker_noncommercial_env_set": is_noncommercial_env_enabled(),
        },
    }
    if eff_prof is not None:
        base_receipt["profile"] = eff_prof

    if dry_run:
        return dict(base_receipt, status="DRY_RUN", exit_code=PACK_EXIT_OK)

    if disp["mode"] != "builtin_core" and in_spec is None:
        raise ValueError(f"--input is required to execute {sel_model['model_id']!r} ({disp['action']})")

    if disp["mode"] == "builtin_core":
        if needs_nc and not is_noncommercial_env_enabled():
            raise PermissionError("non-commercial run blocked: set MEDCARE_ALLOW_NONCOMMERCIAL=1")
        from . import clinical
        doc_paths = sync.docs_on_disk(pdir)
        files = {dp: profiles.assert_no_symlinks_in_relpath(pdir, dp).read_text(encoding="utf-8") for dp in doc_paths}
        ov = clinical.clinical_overview(files, "working-tree")
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=False,
            result={"labs_total_rows": ov.get("labs_summary", {}).get("total_rows", 0), "documents_loaded": len(files)},
        )
    elif disp["mode"] == "builtin_cpu_ocr":
        assert in_file is not None
        if importlib.util.find_spec("rapidocr_onnxruntime") is None:
            return dict(
                base_receipt,
                status="RUNTIME_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                missing_runtime=["rapidocr_onnxruntime"],
                diagnostic="Optional CPU OCR runtime `rapidocr-onnxruntime` is not installed; install via `pip install rapidocr-onnxruntime==1.4.4`.",
            )
        from . import intake_local
        txt = intake_local._ocr_image_bytes(in_file.read_bytes(), in_file.suffix.lower())
        cands = intake_local.extract_candidate_lab_rows(txt)
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=False,
            result={"extracted_chars": len(txt), "candidate_lab_rows_count": len(cands), "candidate_lab_rows": cands},
        )
    elif disp["mode"] == "subprocess_cpu":
        if needs_nc and not is_noncommercial_env_enabled():
            raise PermissionError("non-commercial run blocked: set MEDCARE_ALLOW_NONCOMMERCIAL=1")
        assert in_file is not None
        if verified_mroot and resolved_model_dir is None:
            raise ValueError(
                f"model {sel_model['model_id']!r} subtree not found under verified --model-root {verified_mroot}"
            )
        adapter_py = _resolve_adapter_python()
        req_obj = {
            "schema": "medcare-pack-adapter-request.v1",
            "pack_id": pk["id"],
            "model_id": sel_model["model_id"],
            "pinned_revision": sel_model["pinned_revision"],
            "action": disp["action"],
            "runtime_modules": disp.get("runtime_modules") or [],
            "model_dir": resolved_model_dir,
            "input_path": str(in_file),
        }
        proc = subprocess.run(
            [adapter_py, "-B", "-c", _CPU_SUBPROCESS_ADAPTER_SCRIPT],
            input=json.dumps(req_obj).encode("utf-8"),
            env=_clean_subprocess_env(allow_nc=(needs_nc and allow_noncommercial), verified_mroot=verified_mroot),
            capture_output=True,
            timeout=300,
            check=False,
        )
        if proc.returncode == PACK_EXIT_RUNTIME_UNAVAILABLE:
            err_doc = json.loads(proc.stdout.decode("utf-8")) if proc.stdout else {}
            miss = err_doc.get("missing_modules") or disp.get("runtime_modules") or []
            return dict(
                base_receipt,
                status="RUNTIME_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                adapter_pid=err_doc.get("worker_pid"),
                missing_runtime=miss,
                diagnostic=(
                    f"Optional CPU pack runtime {miss} is not installed in {adapter_py}. "
                    f"Install packages {pk['python_packages']} in an isolated venv and set MEDCARE_PACK_PYTHON."
                ),
            )
        if proc.returncode != 0:
            stderr_tail = _scrub_secrets((proc.stderr or proc.stdout).decode("utf-8", errors="replace")[-400:])
            return dict(
                base_receipt,
                status="ADAPTER_FAILED",
                exit_code=PACK_EXIT_ADAPTER_FAILED,
                diagnostic=f"Isolated CPU subprocess adapter exited {proc.returncode}: {stderr_tail}",
            )
        child = json.loads(proc.stdout.decode("utf-8"))
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=True,
            adapter_pid=child.get("worker_pid"),
            offline_enforced=bool(child.get("offline_enforced")),
            result=child.get("result") or {},
        )
    else:
        from . import plugin_loader
        avail = plugin_loader.discover_plugins()
        if "gpu" not in avail:
            return dict(
                base_receipt,
                status="GPU_WORKER_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                missing_runtime=["plugins/gpu"],
                diagnostic="Optional GPU plugin directory (`plugins/gpu`) not found.",
            )
        gpu_pdir = str(Path(avail["gpu"]["path"]).resolve())
        if gpu_pdir not in sys.path:
            sys.path.insert(0, gpu_pdir)
        from medcare_gpu_plugin import client as gpu_client
        gpu_res = gpu_client.dispatch_pack_gpu_run(
            state_dir=state_dir,
            profile_dir=pdir,
            profile=eff_prof,
            pack=pk,
            model_entry=sel_model,
            dispatch=disp,
            task=eff_task,
            input_spec=in_spec,
            input_file=in_file,
            verified_model_root=verified_mroot,
            resolved_model_dir=resolved_model_dir,
            needs_noncommercial=needs_nc,
            allow_noncommercial=allow_noncommercial,
            adapter_python=_resolve_adapter_python(),
            sub_env=_clean_subprocess_env(allow_nc=(needs_nc and allow_noncommercial), verified_mroot=verified_mroot),
        )
        if int(gpu_res.get("exit_code", 0)) != PACK_EXIT_OK:
            return dict(base_receipt, **gpu_res)
        receipt = dict(base_receipt, **gpu_res)

    if out_file is not None and receipt.get("exit_code") == PACK_EXIT_OK:
        _atomic_write_file_nofollow(out_file, (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)
    return receipt


def format_pack_manifest(res: dict) -> str:
    return (
        f"Verified model root manifest written: {res['manifest_file']}\n"
        f"  Verified packs: {', '.join(res['verified_packs'])}\n"
        f"  Verified files: {res['verified_files_count']}"
    )


def format_pack_install(res: dict) -> str:
    if res["status"] == "DRY_RUN":
        lc = res["license_checks"]
        lines = [
            f"MedCare Pack Install Plan [DRY-RUN]: {res['pack_id']} ({res['tier'].upper()})",
            f"  Workspace: {res['case_dir']}",
            f"  Target model root: {res['target_root'] or 'builtin (no external weights)'}",
            f"  Python packages: {', '.join(res['python_packages']) or 'builtin'}",
            f"  License gates satisfied: {lc['gates_satisfied']}"
            + (f" (missing: {', '.join(lc['missing_flags'])})" if lc["missing_flags"] else ""),
            "  Pinned Models:",
        ]
        for m in res["models"]:
            opt = " [optional]" if m["optional"] else ""
            lines.append(f"    - {m['model_id']}{opt} @ {m['pinned_revision']} ({m['spdx_license']}) -> {m['target_path']}")
        return "\n".join(lines)
    lines = [
        f"MedCare Pack Installed: {res['pack_id']} ({res['source_mode']})",
        f"  Target model root: {res['target_root'] or 'builtin'}",
        f"  Staged models ({len(res['staged_models'])}): {', '.join(res['staged_models'])}",
        f"  Staged files: {res['staged_files_count']} (SHA256SUMS verified={res['sha256sums_verified']})",
        f"  Enabled in workspace: {res['enabled']}",
    ]
    if res.get("manifest_file"):
        lines.append(f"  Manifest: {res['manifest_file']}")
    return "\n".join(lines)


def format_pack_run(res: dict) -> str:
    if res.get("schema") == ACTIONS_SCHEMA:
        lines = [
            f"MedCare Pack Actions: {res['pack_id']} (enabled={res['pack_enabled']}, count={res['actions_count']}):"
        ]
        for act in res["actions"]:
            dtag = " [default]" if act["default"] else ""
            lines.append(
                f"  - {act['model_id']}{dtag} [{act['dispatch_mode']}:{act['action']}] ({act['spdx_license']}, input={act['input_kind']})"
            )
        return "\n".join(lines)
    lines = [
        f"MedCare Pack Run [{res['status']}]: {res['pack_id']} -> {res['model_id']} ({res['dispatch_mode']}:{res['action']})",
        f"  License: {res['spdx_license']} ({res['license_classification']})",
    ]
    if res.get("verified_model_root"):
        lines.append(f"  Verified model root: {res['verified_model_root']}")
    if res.get("diagnostic"):
        lines.append(f"  Diagnostic: {res['diagnostic']}")
    if res.get("output") and res["exit_code"] == PACK_EXIT_OK and res["status"] == "SUCCEEDED":
        lines.append(f"  Output written: {res['output']}")
    return "\n".join(lines)
