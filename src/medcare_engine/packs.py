"""Declarative CPU-first & optional GPU specialty model pack registry, case inspector, installer, and runner."""
import contextlib, csv, datetime, errno, fcntl, hashlib, importlib.util, io, json, os, platform, re, shlex, shutil, stat, subprocess, sys, tempfile, urllib.error, urllib.parse, urllib.request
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
PACKS_LOCK_FILENAME = ".medcare_packs.lock"
MODELS_MANIFEST_FILENAME = "medcare_models_manifest.json"
MODELS_LOCK_FILENAME = ".medcare_models.lock"
MODELS_LEDGER_FILENAME = "LEDGER.json"
SHA256SUMS_FILENAME = "SHA256SUMS"
PACK_EXIT_OK = 0
PACK_EXIT_RUNTIME_UNAVAILABLE = 3
PACK_EXIT_ADAPTER_FAILED = 4
VALID_DISPATCH_MODES = ("builtin_core", "builtin_cpu_ocr", "subprocess_cpu", "gpu_worker", "subprocess_gpu")
NONCOMMERCIAL_DISPATCH_ACTIONS = frozenset({"nnunet_panorama", "vlm_dual_ocr"})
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
VALID_HARDWARE_TIERS = ("auto", "cpu", "gpu-16g", "gpu-24g", "gpu-32g", "gpu-64g", "uma-128g")
HARDWARE_RANK = {
    "cpu": 0,
    "gpu-16g": 1,
    "gpu-24g": 2,
    "uma-32g": 2,
    "gpu-32g": 3,
    "uma-64g": 4,
    "gpu-64g": 4,
    "uma-128g": 5,
}
EXPLICIT_HARDWARE_PROFILES = {
    "cpu": {"detected_tier": "cpu", "memory_architecture": "cpu", "memory_source": "declared", "host_ram_gib": 16.0, "vram_gib": 0.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-16g": {"detected_tier": "gpu-16g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 32.0, "vram_gib": 16.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-24g": {"detected_tier": "gpu-24g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 32.0, "vram_gib": 24.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-32g": {"detected_tier": "gpu-32g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 64.0, "vram_gib": 32.0, "uma_gib": 0.0, "source": "explicit"},
    "gpu-64g": {"detected_tier": "gpu-64g", "memory_architecture": "discrete_vram", "memory_source": "declared", "host_ram_gib": 128.0, "vram_gib": 64.0, "uma_gib": 0.0, "source": "explicit"},
    "uma-128g": {"detected_tier": "uma-128g", "memory_architecture": "unified_uma", "memory_source": "declared", "host_ram_gib": 128.0, "vram_gib": 0.0, "uma_gib": 128.0, "source": "explicit"},
}
PIPELINE_SLOT_PLAN_SCHEMA = "medcare-pipeline-slot-plan.v1"
VALID_PIPELINE_STAGES = ("intake", "imaging", "screening", "evidence_reasoning")
REQUIRED_PIPELINE_SLOT_IDS = tuple(f"S{i}" for i in range(1, 13))
BUILTIN_CORE_MODEL_ID = "wutonglab/medcare-core-36-tools"
BUILTIN_RAPIDOCR_MODEL_ID = "RapidAI/RapidOCR"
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


_TRUTHY_ENV_VALUES = ("1", "true", "yes")
_FALSY_ENV_VALUES = ("0", "false", "no")


def is_commercial_only_env() -> bool:
    if os.environ.get("MEDCARE_COMMERCIAL_ONLY", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return True
    if os.environ.get("MEDCARE_ALLOW_NONCOMMERCIAL", "").strip().lower() in _FALSY_ENV_VALUES:
        return True
    return False


def is_noncommercial_env_enabled() -> bool:
    return not is_commercial_only_env()


def _resolve_license_policy(
    *,
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    commercial_only: bool = False,
) -> dict:
    eff_commercial_only = bool(commercial_only) or is_commercial_only_env()
    explicit_allow_nc = allow_noncommercial is True
    explicit_accept_gt = accept_gated_terms is True
    eff_allow_nc = False if (eff_commercial_only or allow_noncommercial is False) else True
    eff_accept_gt = False if accept_gated_terms is False else True
    eff_policy = (
        "commercial_only"
        if eff_commercial_only
        else ("explicit_restricted" if (not eff_allow_nc or not eff_accept_gt) else "personal_noncommercial_default")
    )
    return {
        "effective_license_policy": eff_policy,
        "commercial_only": eff_commercial_only,
        "eff_allow_nc": eff_allow_nc,
        "eff_accept_gt": eff_accept_gt,
        "explicit_allow_nc": explicit_allow_nc,
        "explicit_accept_gt": explicit_accept_gt,
    }


def _is_model_license_eligible(
    m: dict,
    *,
    allow_noncommercial: bool,
    accept_gated_terms: bool,
    allow_lgpl_subprocess: bool = True,
) -> bool:
    lic = m["license_classification"]
    if lic == "non_commercial_research_only" and not allow_noncommercial:
        return False
    if lic == "gated_terms_required" and not accept_gated_terms:
        return False
    if lic == "lgpl_subprocess" and not allow_lgpl_subprocess:
        return False
    return True


def _eligible_pack_models(
    pk: dict,
    *,
    allow_noncommercial: bool,
    accept_gated_terms: bool,
    allow_lgpl_subprocess: bool = True,
) -> tuple[list[dict], list[dict], list[dict]]:
    elig: list[dict] = []
    blocked_req: list[dict] = []
    blocked_opt: list[dict] = []
    for m in pk.get("models", []):
        if _is_model_license_eligible(
            m,
            allow_noncommercial=allow_noncommercial,
            accept_gated_terms=accept_gated_terms,
            allow_lgpl_subprocess=allow_lgpl_subprocess,
        ):
            elig.append(m)
        elif m.get("optional"):
            blocked_opt.append(m)
        else:
            blocked_req.append(m)
    return elig, blocked_req, blocked_opt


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


def _write_all_fd(fd: int, data: bytes | memoryview) -> None:
    mv = memoryview(data)
    off = 0
    total = len(mv)
    while off < total:
        n = os.write(fd, mv[off:])
        if n <= 0:
            raise OSError(errno.EIO, f"short write ({off}/{total} bytes written)")
        off += n


def _write_all_and_fsync_fd(fd: int, data: bytes | memoryview) -> None:
    _write_all_fd(fd, data)
    os.fsync(fd)


def _open_dir_fd_strict_nofollow(abs_dir: Path, *, create: bool = False, mode: int = 0o755) -> int:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    dfd = os.open(str(Path(abs_dir.anchor)), os.O_RDONLY | o_dir)
    try:
        for idx, seg in enumerate(abs_dir.parts[1:]):
            try:
                next_dfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(seg, mode, dir_fd=dfd)
                next_dfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno == errno.ELOOP and sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc"):
                    next_dfd = os.open(str((Path(abs_dir.anchor) / seg).resolve(strict=True)), os.O_RDONLY | o_dir | o_nofollow)
                elif exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory component forbidden in path: {abs_dir}") from exc
                else:
                    raise
            os.close(dfd)
            dfd = next_dfd
        return dfd
    except Exception:
        os.close(dfd)
        raise


def _atomic_write_in_dir_fd(
    dir_fd: int,
    filename: str,
    raw_bytes: bytes,
    *,
    mode: int = 0o644,
    best_effort_sync: bool = False,
) -> None:
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise ValueError(f"invalid atomic filename: {filename!r}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        ex_st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(ex_st.st_mode) or not stat.S_ISREG(ex_st.st_mode):
            raise ValueError(f"refusing to overwrite symlink or non-regular file: {filename}")
    except FileNotFoundError:
        pass
    tmp_name = f".{filename}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dir_fd)
    try:
        os.fchmod(tfd, mode)
        if best_effort_sync:
            _write_all_fd(tfd, raw_bytes)
            with contextlib.suppress(OSError):
                os.fsync(tfd)
        else:
            _write_all_and_fsync_fd(tfd, raw_bytes)
        os.close(tfd)
        tfd = -1
        try:
            post_st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(post_st.st_mode) or not stat.S_ISREG(post_st.st_mode):
                raise ValueError(f"symlink or non-regular file appeared at destination: {filename}")
        except FileNotFoundError:
            pass
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        if best_effort_sync:
            with contextlib.suppress(OSError):
                os.fsync(dir_fd)
        else:
            os.fsync(dir_fd)
    except Exception:
        if tfd >= 0:
            os.close(tfd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise


@contextlib.contextmanager
def _flock_in_dir_fd(dir_fd: int, lock_filename: str, *, mode: int = 0o600):
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        lfd = os.open(lock_filename, os.O_RDWR | os.O_CREAT | o_nofollow, mode, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden at lock file: {lock_filename}") from exc
        raise
    try:
        st = os.fstat(lfd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular lock file forbidden: {lock_filename}")
        if st.st_uid not in (0, os.getuid()):
            raise ValueError(f"untrusted lock file owner uid={st.st_uid}: {lock_filename}")
        if st.st_uid == os.getuid() and (st.st_mode & 0o777) != mode:
            os.fchmod(lfd, mode)
        elif st.st_mode & 0o022:
            raise ValueError(f"lock file must not be group/world writable: {lock_filename}")
        fcntl.flock(lfd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


@contextlib.contextmanager
def _shared_model_root_lock_if_present(root: Path, *, create_lock: bool = True):
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    r_dfd = _open_dir_fd_strict_nofollow(root, create=False)
    lfd = -1
    try:
        try:
            lfd = os.open(MODELS_LOCK_FILENAME, os.O_RDONLY | o_nofollow, dir_fd=r_dfd)
        except FileNotFoundError:
            if create_lock:
                try:
                    lfd = os.open(MODELS_LOCK_FILENAME, os.O_RDONLY | os.O_CREAT | o_nofollow, 0o644, dir_fd=r_dfd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ValueError(f"symlink forbidden at lock file: {root / MODELS_LOCK_FILENAME}") from exc
                    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                        lfd = -1
                    else:
                        raise
            else:
                lfd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden at lock file: {root / MODELS_LOCK_FILENAME}") from exc
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                lfd = -1
            else:
                raise
        if lfd >= 0:
            st = os.fstat(lfd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular lock file forbidden: {root / MODELS_LOCK_FILENAME}")
            if st.st_mode & 0o022:
                raise ValueError(f"lock file must not be group/world writable: {root / MODELS_LOCK_FILENAME}")
            fcntl.flock(lfd, fcntl.LOCK_SH)
        try:
            yield
        finally:
            if lfd >= 0:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        if lfd >= 0:
            os.close(lfd)
        os.close(r_dfd)


_IGNORED_MODEL_META_FILES = frozenset({".gitattributes", ".DS_Store"})
_IGNORED_SOURCE_META_FILES = _IGNORED_MODEL_META_FILES | frozenset({".sha256", ".verified"})


def _scan_model_root_regular_files_nofollow(root: Path, *, sub_rel: str = "") -> list[str]:
    start = profiles.assert_no_symlinks_in_relpath(root, sub_rel) if sub_rel else root
    if not start.exists():
        return []
    if not start.is_dir():
        raise ValueError(f"expected directory inside model_root: {start}")
    found: list[str] = []

    def _walk(cur_d: Path) -> None:
        with os.scandir(cur_d) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if entry.is_symlink():
                    raise ValueError(f"symlink forbidden inside model_root: {entry.path}")
                if entry.name.startswith(f".{MODELS_MANIFEST_FILENAME}.tmp."):
                    continue
                if cur_d == root and entry.name in (
                    MODELS_MANIFEST_FILENAME,
                    MODELS_LOCK_FILENAME,
                    MODELS_LEDGER_FILENAME,
                    SHA256SUMS_FILENAME,
                ):
                    continue
                if entry.name in _IGNORED_MODEL_META_FILES and entry.is_file(follow_symlinks=False):
                    continue
                ep = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    _walk(ep)
                elif entry.is_file(follow_symlinks=False):
                    found.append(ep.relative_to(root).as_posix())
                else:
                    raise ValueError(f"non-regular special file forbidden inside model_root: {entry.path}")

    _walk(start)
    return found


def write_models_manifest(
    model_root: str | Path,
    pack_ids: list[str] | tuple[str, ...] | None = None,
    *,
    _lock_held: bool = False,
) -> dict:
    root = assert_strict_dir_no_symlinks(model_root)
    if root == ENGINE_ROOT or root.is_relative_to(ENGINE_ROOT):
        raise ValueError("model_root must reside outside the medcare engine repository")
    allowed_env = os.environ.get("MEDCARE_ALLOWED_MODEL_ROOTS", "").strip()
    if allowed_env:
        allowed_roots = [assert_strict_dir_no_symlinks(x.strip()) for x in allowed_env.split(":") if x.strip()]
        if not allowed_roots or not any(root == ar or root.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f"model_root {root} is outside approved MEDCARE_ALLOWED_MODEL_ROOTS")
    cat_ids = {p["id"] for p in load_catalog()["packs"]}
    v_packs = list(pack_ids or sorted(cat_ids - {"core-cpu"}))
    for pid in v_packs:
        if pid not in cat_ids:
            raise ValueError(f"unknown pack_id {pid!r} for models manifest")
    root_dfd = _open_dir_fd_strict_nofollow(root, create=False)
    try:
        with (contextlib.nullcontext() if _lock_held else _flock_in_dir_fd(root_dfd, MODELS_LOCK_FILENAME, mode=0o644)):
            rel_list = _scan_model_root_regular_files_nofollow(root)
            files_map = {rel: _sha256_rel_nofollow(root, rel) for rel in rel_list}
            if not files_map:
                raise ValueError(f"cannot build {MODELS_MANIFEST_FILENAME}: no model artifact files found in {root}")
            payload = {
                "schema": MANIFEST_SCHEMA,
                "verified_packs": v_packs,
                "files": files_map,
            }
            raw_mf = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            _atomic_write_in_dir_fd(root_dfd, MODELS_MANIFEST_FILENAME, raw_mf, mode=0o644)
    finally:
        os.close(root_dfd)
    return payload


def _read_manifest_file_strict_perms(root: Path, filename: str, *, max_bytes: int = 8_000_000) -> bytes | None:
    profiles.assert_no_symlinks_in_relpath(root, filename)
    try:
        fd = _open_rel_nofollow_fd(root, filename)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {root / filename}")
        if st.st_uid not in (0, os.getuid()):
            raise ValueError(f"untrusted manifest owner uid={st.st_uid} on {root / filename}")
        if st.st_mode & 0o022:
            raise ValueError(f"manifest must not be group/world writable: {root / filename}")
        if st.st_size > max_bytes:
            raise ValueError(f"manifest exceeds size cap ({st.st_size} > {max_bytes}): {root / filename}")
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


def verify_model_root_manifest(
    root: Path,
    pack_id: str | None = None,
    *,
    _lock_held: bool = False,
    create_lock: bool = True,
) -> dict:
    with (contextlib.nullcontext() if _lock_held else _shared_model_root_lock_if_present(root, create_lock=create_lock)):
        return _verify_model_root_manifest_unlocked(root, pack_id=pack_id)


def _verify_model_root_manifest_unlocked(root: Path, pack_id: str | None = None) -> dict:
    mf_bytes = _read_manifest_file_strict_perms(root, MODELS_MANIFEST_FILENAME)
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
        norm_manifest_keys: set[str] = set()
        for rel_p, exp_sha in files.items():
            if not isinstance(rel_p, str) or not isinstance(exp_sha, str) or not SHA256_RE.fullmatch(exp_sha.lower()):
                raise ValueError(f"invalid artifact entry in {root / MODELS_MANIFEST_FILENAME}: {rel_p!r}")
            actual_sha = _sha256_rel_nofollow(root, rel_p)
            if actual_sha != exp_sha.lower():
                raise ValueError(f"SHA-256 mismatch for model artifact {rel_p!r} in {root}")
            norm_manifest_keys.add(Path(rel_p).as_posix())
        disk_files = set(_scan_model_root_regular_files_nofollow(root))
        unlisted = sorted(disk_files - norm_manifest_keys)
        if unlisted:
            raise ValueError(
                f"unverified extra file(s) in {root} not listed in {MODELS_MANIFEST_FILENAME}: {unlisted[:3]}"
            )
        return {
            "format": MANIFEST_SCHEMA,
            "verified_files": len(files),
            "verified_relpaths": frozenset(norm_manifest_keys),
        }

    lg_bytes = _read_manifest_file_strict_perms(root, MODELS_LEDGER_FILENAME, max_bytes=8_000_000)
    if lg_bytes is not None:
        data = json.loads(lg_bytes.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != LEDGER_SCHEMA:
            raise ValueError(f"invalid {MODELS_LEDGER_FILENAME} schema in {root}")
        checked = 0
        expected_ledger_rels: set[str] = set()
        for m in data.get("downloaded_models") or []:
            slug = str(m.get("local_slug") or "").strip()
            for f_ent in m.get("files") or []:
                rel_f = str(f_ent.get("path") or "").strip()
                exp_sha = str(f_ent.get("sha256") or "").strip().lower()
                if not slug or not rel_f or not SHA256_RE.fullmatch(exp_sha):
                    raise ValueError(f"malformed file entry in {root / MODELS_LEDGER_FILENAME}")
                cand_rel = Path(f"weights/{slug}/{rel_f}").as_posix()
                if _sha256_rel_nofollow(root, cand_rel) != exp_sha:
                    raise ValueError(f"SHA-256 mismatch for ledger artifact {cand_rel!r} in {root}")
                expected_ledger_rels.add(cand_rel)
                checked += 1
        if checked == 0:
            raise ValueError(f"{MODELS_LEDGER_FILENAME} in {root} contains zero verified model files")
        disk_weights = set(_scan_model_root_regular_files_nofollow(root, sub_rel="weights"))
        unlisted_lg = sorted(disk_weights - expected_ledger_rels)
        if unlisted_lg:
            raise ValueError(f"unverified extra file(s) in {root / 'weights'} not listed in {MODELS_LEDGER_FILENAME}: {unlisted_lg[:3]}")
        return {
            "format": LEDGER_SCHEMA,
            "verified_files": checked,
            "verified_relpaths": frozenset(expected_ledger_rels),
        }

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
            eff_up = str(m.get("weights_upstream") or m.get("upstream") or "").rstrip("/")
            rev_s = str(m["pinned_revision"]).strip()
            if eff_up.startswith("https://huggingface.co/"):
                if not re.fullmatch(r"[0-9a-f]{40}", rev_s):
                    raise ValueError(f"HuggingFace model {m['model_id']!r} must pin a 40-char lowercase commit SHA, got {rev_s!r}")
            elif eff_up.startswith("https://zenodo.org/records/"):
                z_id = eff_up.rsplit("/", 1)[-1]
                if not z_id.isdigit() or rev_s != f"doi:10.5281/zenodo.{z_id}":
                    raise ValueError(f"Zenodo model {m['model_id']!r} pin {rev_s!r} mismatches record {eff_up!r}")
            elif eff_up.startswith("https://github.com/"):
                if rev_s != "builtin" and not re.fullmatch(r"[0-9a-f]{40}", rev_s):
                    raise ValueError(f"GitHub model {m['model_id']!r} requires a 40-char commit SHA or weights_upstream, got {rev_s!r}")
            else:
                raise ValueError(f"unsupported catalog upstream URL on {m['model_id']!r}: {eff_up!r}")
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

    validated_slots: list[dict] = []
    if "pipeline_slots" in data:
        raw_slots = data.get("pipeline_slots")
        if not isinstance(raw_slots, list) or [s.get("slot_id") for s in raw_slots if isinstance(s, dict)] != list(REQUIRED_PIPELINE_SLOT_IDS):
            raise ValueError(f"packs catalog 'pipeline_slots' must declare ordered slots {list(REQUIRED_PIPELINE_SLOT_IDS)}")
        pack_models = {
            (pk["id"], m["model_id"]): m
            for pk in validated
            for m in pk["models"]
        }
        pack_action_mids = {
            pk["id"]: {m["model_id"] for m in _pack_action_entries(pk)}
            for pk in validated
        }
        all_external_mids = {
            m["model_id"]
            for pk in validated
            for m in pk["models"]
            if m["model_id"] != BUILTIN_CORE_MODEL_ID
        }
        seen_opt_ids: set[str] = set()
        mapped_ext_mids: list[str] = []
        rapidocr_slots: list[str] = []
        for sl in raw_slots:
            sid = sl["slot_id"]
            if sl.get("stage") not in VALID_PIPELINE_STAGES or not str(sl.get("title") or "").strip():
                raise ValueError(f"pipeline slot {sid!r} has invalid stage or title")
            pol = sl.get("selection_policy")
            if pol not in ("single_best", "dual_sub_role"):
                raise ValueError(f"pipeline slot {sid!r} invalid selection_policy {pol!r}")
            fb = sl.get("cpu_fallback")
            fb_mids = fb.get("model_ids") if isinstance(fb, dict) else None
            if (not isinstance(fb, dict) or not str(fb.get("option_id") or "").strip()
                    or fb.get("pack_id") != "core-cpu" or float(fb.get("vram_req_gib", -1)) != 0.0
                    or float(fb.get("uma_req_gib", -1)) != 0.0 or fb.get("license_classification") != "commercial_ok"
                    or not isinstance(fb_mids, list) or not fb_mids
                    or any(not isinstance(x, str) or not x.strip() for x in fb_mids)
                    or len(fb_mids) != len(set(fb_mids))):
                raise ValueError(f"pipeline slot {sid!r} must declare a pure-CPU core-cpu cpu_fallback with unique model_ids")
            if fb["option_id"] in seen_opt_ids:
                raise ValueError(f"duplicate pipeline option_id {fb['option_id']!r}")
            seen_opt_ids.add(fb["option_id"])
            allowed_fb_mids = pack_action_mids.get(fb["pack_id"], set())
            if BUILTIN_CORE_MODEL_ID not in fb_mids:
                raise ValueError(f"slot {sid!r} cpu_fallback must include {BUILTIN_CORE_MODEL_ID!r}")
            for fmid in fb_mids:
                if fmid not in allowed_fb_mids:
                    raise ValueError(
                        f"slot {sid!r} cpu_fallback references undeclared or cross-pack model_id {fmid!r} for pack {fb['pack_id']!r}"
                    )
                if fmid == BUILTIN_RAPIDOCR_MODEL_ID:
                    if sid != "S1":
                        raise ValueError(f"{BUILTIN_RAPIDOCR_MODEL_ID!r} must appear only in S1 cpu_fallback, found in {sid!r}")
                    rapidocr_slots.append(sid)
                elif fmid != BUILTIN_CORE_MODEL_ID:
                    raise ValueError(f"slot {sid!r} cpu_fallback contains unexpected non-core model_id {fmid!r}")
            if pol == "dual_sub_role":
                sroles = sl.get("sub_roles")
                if not isinstance(sroles, list) or len(sroles) < 2:
                    raise ValueError(f"dual_sub_role slot {sid!r} must declare >=2 sub_roles")
                valid_sr = {str(sr.get("sub_role") or "").strip() for sr in sroles if isinstance(sr, dict)}
                if "" in valid_sr or len(valid_sr) != len(sroles):
                    raise ValueError(f"slot {sid!r} has duplicate or empty sub_roles")
            else:
                valid_sr = {"primary"}
            opts = sl.get("options")
            if not isinstance(opts, list) or not opts:
                raise ValueError(f"pipeline slot {sid!r} must declare non-empty options")
            seen_ranks: set[tuple[str, int]] = set()
            for opt in opts:
                if not isinstance(opt, dict):
                    raise ValueError(f"slot {sid!r} option must be an object")
                oid = str(opt.get("option_id") or "").strip()
                sr = str(opt.get("sub_role") or "").strip()
                rnk = opt.get("rank")
                opk = str(opt.get("pack_id") or "").strip()
                mids = opt.get("model_ids")
                mhw = opt.get("min_hardware_tier")
                olic = opt.get("license_classification")
                if (not oid or oid in seen_opt_ids or sr not in valid_sr or isinstance(rnk, bool)
                        or not isinstance(rnk, int) or rnk < 1 or (sr, rnk) in seen_ranks
                        or mhw not in HARDWARE_RANK or olic not in VALID_LICENSE_CLASSES
                        or not isinstance(mids, list) or not mids or len(mids) != len(set(mids))):
                    raise ValueError(f"slot {sid!r} contains invalid option metadata: {opt!r}")
                seen_opt_ids.add(oid)
                seen_ranks.add((sr, rnk))
                for nk in ("ram_req_gib", "vram_req_gib", "uma_req_gib"):
                    nv = opt.get(nk)
                    if isinstance(nv, bool) or not isinstance(nv, (int, float)) or nv < 0:
                        raise ValueError(f"option {oid!r} invalid {nk}: {nv!r}")
                for mid in mids:
                    if mid in (BUILTIN_CORE_MODEL_ID, BUILTIN_RAPIDOCR_MODEL_ID):
                        raise ValueError(f"option {oid!r} cannot redeclare built-in fallback model {mid!r}")
                    cm = pack_models.get((opk, mid))
                    if cm is None:
                        raise ValueError(f"option {oid!r} references unknown ({opk!r}, {mid!r})")
                    if cm["license_classification"] != olic:
                        raise ValueError(f"option {oid!r} license {olic!r} mismatches catalog model {mid!r}")
                    dmode = (cm.get("dispatch") or {}).get("mode")
                    if dmode in ("subprocess_cpu", "builtin_cpu_ocr", "builtin_core"):
                        if mhw != "cpu" or float(opt["vram_req_gib"]) != 0.0:
                            raise ValueError(
                                f"CPU-dispatched option {oid!r} ({mid!r}, mode={dmode!r}) must set min_hardware_tier='cpu' and vram_req_gib=0.0"
                            )
                    elif dmode in ("gpu_worker", "subprocess_gpu"):
                        if mhw == "cpu" or float(opt["vram_req_gib"]) <= 0.0:
                            raise ValueError(
                                f"GPU-dispatched option {oid!r} ({mid!r}, mode={dmode!r}) must require a GPU tier and vram_req_gib > 0.0"
                            )
                    mapped_ext_mids.append(mid)
            validated_slots.append(dict(sl))
        dup_mids = sorted({m for m in mapped_ext_mids if mapped_ext_mids.count(m) > 1})
        orphan_mids = sorted(all_external_mids - set(mapped_ext_mids))
        if dup_mids or orphan_mids or rapidocr_slots != ["S1"]:
            raise ValueError(
                f"pipeline_slots coverage mismatch: duplicates={dup_mids}, orphans={orphan_mids}, "
                f"rapidocr_slots={rapidocr_slots}"
            )

    out_cat = {
        "schema": CATALOG_SCHEMA,
        "shared_model_root_example": str(data.get("shared_model_root_example") or SHARED_MODEL_ROOT_EXAMPLE),
        "packs": validated,
    }
    if validated_slots:
        out_cat["pipeline_slots"] = validated_slots
    return out_cat


def load_catalog() -> dict:
    raw = json.loads(_catalog_path().read_text(encoding="utf-8"))
    cat = validate_catalog_data(raw)
    if not cat.get("pipeline_slots"):
        raise ValueError("packs_catalog.json missing required 'pipeline_slots'")
    return cat


def normalize_specialty(specialty: str | None) -> str | None:
    if specialty is None or str(specialty).strip() == "":
        return None
    key = str(specialty).strip().lower().replace("_", "-")
    if key not in _SPECIALTY_ALIASES:
        raise ValueError(f"unsupported specialty {specialty!r}; choose from {sorted(set(_SPECIALTY_ALIASES.values()))}")
    return _SPECIALTY_ALIASES[key]


def validate_model_root(
    model_root: str | Path | None,
    *,
    pack_id: str | None = None,
    _lock_held: bool = False,
    create_lock: bool = True,
) -> str | None:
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
    verify_model_root_manifest(resolved, pack_id=pack_id, _lock_held=_lock_held, create_lock=create_lock)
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


_TOP_POLICY_KEYS = ("commercial_only", "allow_noncommercial", "accept_gated_terms")


def _validate_packs_state_full(
    st: dict,
    sf: Path,
    expected_profile: str | None,
    check_profile: bool = True,
) -> tuple[list[str], dict[str, dict], dict[str, dict], dict[str, bool]]:
    if not isinstance(st, dict) or st.get("schema") != STATE_SCHEMA:
        raise ValueError(f"invalid packs state schema in {sf} (expected {STATE_SCHEMA!r})")
    if check_profile and st.get("profile") != expected_profile:
        raise ValueError(f"packs state profile mismatch in {sf}: expected {expected_profile!r}, got {st.get('profile')!r}")
    by_id = {p["id"]: p for p in load_catalog()["packs"]}
    raw_en = st.get("enabled_packs")
    raw_cfgs = st.get("pack_configs") or {}
    if not isinstance(raw_en, list) or not isinstance(raw_cfgs, dict):
        raise ValueError(f"malformed enabled_packs or pack_configs in {sf}")
    top_overrides: dict[str, bool] = {}
    for tk in _TOP_POLICY_KEYS:
        if tk in st and st[tk] is not None:
            if not isinstance(st[tk], bool):
                raise ValueError(f"invalid {tk} in {sf}")
            top_overrides[tk] = st[tk]
    top_co = top_overrides.get("commercial_only")
    top_nc = top_overrides.get("allow_noncommercial")
    top_gt = top_overrides.get("accept_gated_terms")
    if top_co is True and top_nc is True:
        raise ValueError(f"contradictory commercial_only=true and allow_noncommercial=true in {sf}")

    def _apply_top_restrictions(cfg_d: dict) -> dict:
        out_c = dict(cfg_d)
        if top_co is True:
            out_c["commercial_only"] = True
            out_c["allow_noncommercial"] = False
            out_c["noncommercial_permitted"] = False
            out_c["effective_license_policy"] = "commercial_only"
        elif top_nc is False:
            out_c["allow_noncommercial"] = False
            out_c["noncommercial_permitted"] = False
            if out_c.get("effective_license_policy") == "personal_noncommercial_default":
                out_c["effective_license_policy"] = "explicit_restricted"
        if top_gt is False:
            out_c["accept_gated_terms"] = False
            out_c["gated_terms_permitted"] = False
            if out_c.get("effective_license_policy") == "personal_noncommercial_default":
                out_c["effective_license_policy"] = "explicit_restricted"
        return out_c

    raw_configs: dict[str, dict] = {}
    eff_configs: dict[str, dict] = {}
    for k, v in raw_cfgs.items():
        if not isinstance(k, str) or k not in by_id or not isinstance(v, dict):
            raise ValueError(f"invalid pack_configs entry {k!r} in {sf}")
        for bk in ("commercial_only", "allow_noncommercial", "accept_gated_terms", "noncommercial_permitted", "gated_terms_permitted", "explicit_allow_noncommercial", "explicit_accept_gated_terms"):
            if bk in v and v[bk] is not None and not isinstance(v[bk], bool):
                raise ValueError(f"invalid boolean field {bk!r} on pack_configs[{k!r}] in {sf}")
        if v.get("commercial_only") is True and v.get("allow_noncommercial") is True:
            raise ValueError(f"contradictory commercial_only=true and allow_noncommercial=true for {k!r} in {sf}")
        raw_configs[k] = dict(v)
        eff_configs[k] = _apply_top_restrictions(v)
    enabled = ["core-cpu"]
    for pid in raw_en:
        if not isinstance(pid, str) or pid not in by_id:
            raise ValueError(f"unknown pack {pid!r} in {sf}")
        if pid != "core-cpu" and pid not in eff_configs and (top_co is True or top_nc is False or top_gt is False):
            eff_configs[pid] = _apply_top_restrictions({})
        if pid not in enabled:
            enabled.append(pid)
    return enabled, eff_configs, raw_configs, top_overrides


def _validate_packs_state_payload(st: dict, sf: Path, expected_profile: str | None, check_profile: bool = True) -> tuple[list[str], dict[str, dict]]:
    enabled, eff_configs, _, _ = _validate_packs_state_full(st, sf, expected_profile, check_profile=check_profile)
    return enabled, eff_configs


def read_packs_state(case_dir: str | Path, profile: str | None = None) -> dict:
    _, eff_prof, _, state_dir = _resolve_case_state_dir(case_dir, profile)
    sf = profiles.assert_no_symlinks_in_relpath(state_dir, PACKS_STATE_FILENAME)
    enabled = ["core-cpu"]
    configs: dict[str, dict] = {}
    top_overrides: dict[str, bool] = {}
    if state_dir.exists():
        raw_b = _read_rel_regular_bytes(state_dir, PACKS_STATE_FILENAME)
        if raw_b is not None:
            st = json.loads(raw_b.decode("utf-8"))
            enabled, configs, _, top_overrides = _validate_packs_state_full(st, sf, eff_prof, check_profile=True)
    out = {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "state_file": str(sf),
        "enabled_packs": enabled,
        "pack_configs": configs,
    }
    out.update(top_overrides)
    return out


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
    if pack_id not in enabled:
        raise PermissionError(
            f"non-commercial model blocked: pack {pack_id!r} is disabled in {sf} (run `medcare pack enable <case_dir> {pack_id}`)"
        )
    pcfg = configs.get(pack_id) or {}
    if pcfg.get("commercial_only") is True or pcfg.get("allow_noncommercial") is False or pcfg.get("noncommercial_permitted") is False:
        raise PermissionError(
            f"non-commercial model blocked: pack {pack_id!r} has commercial_only / allow_noncommercial=false policy in {sf}"
        )
    return pcfg


def require_state_gated_terms_opt_in(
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
            f"gated-terms model blocked: pack {pack_id!r} is not enabled in {sf}"
        )
    st = json.loads(raw_b.decode("utf-8"))
    want_prof = (
        profiles.validate_slug(expected_profile) if expected_profile is not None else None
    ) if strict_profile else active_runtime_profile(expected_profile)
    try:
        enabled, configs = _validate_packs_state_payload(st, sf, want_prof, check_profile=True)
    except ValueError as exc:
        raise PermissionError(f"gated-terms state validation failed: {exc}") from exc
    if pack_id not in enabled:
        raise PermissionError(
            f"gated-terms model blocked: pack {pack_id!r} is disabled in {sf} (run `medcare pack enable <case_dir> {pack_id}`)"
        )
    pcfg = configs.get(pack_id) or {}
    if pcfg.get("accept_gated_terms") is False or pcfg.get("gated_terms_permitted") is False:
        raise PermissionError(
            f"gated-terms model blocked: pack {pack_id!r} has accept_gated_terms=false in {sf}"
        )
    return pcfg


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
    if vram_gib_unrounded >= 64.0:
        return "gpu-64g"
    if vram_gib_unrounded >= 32.0:
        return "gpu-32g"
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


def _scaled_models_for_hardware(
    pack: dict,
    hw: dict,
    *,
    allow_noncommercial: bool = True,
    accept_gated_terms: bool = True,
) -> list[dict]:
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
            fits = vram >= v_req and (hram is None or hram >= float(m["peak_mem_gib"]))
        else:
            fits = False
        lic_elig = _is_model_license_eligible(
            m, allow_noncommercial=allow_noncommercial, accept_gated_terms=accept_gated_terms
        )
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
            "license_eligible": lic_elig,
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
    lic_ok: bool,
    model_root: str | None = None,
    *,
    explicit_allow_nc: bool = False,
    explicit_accept_gt: bool = False,
    commercial_only: bool = False,
) -> list[str] | None:
    if not lic_ok:
        return None
    argv = ["./bin/medcare", "pack", "enable", case_arg, pack_id]
    if profile:
        argv.extend(["--profile", profile])
    if commercial_only:
        argv.append("--commercial-only")
    else:
        if explicit_allow_nc:
            argv.append("--allow-noncommercial")
        if explicit_accept_gt:
            argv.append("--accept-gated-terms")
    if model_root:
        argv.extend(["--model-root", model_root])
    return argv


def _quote_argv(argv: list[str] | None, has_placeholder_case: bool) -> str | None:
    if argv is None:
        return None
    if not has_placeholder_case:
        return shlex.join(argv)
    return " ".join("<case_dir>" if tok == "<case_dir>" else shlex.quote(tok) for tok in argv)


def _check_slot_option_hardware(opt: dict, hw: dict) -> tuple[bool, str | None]:
    arch = hw["memory_architecture"]
    det_tier = hw["detected_tier"]
    eff_rank = HARDWARE_RANK.get(det_tier, 0)
    min_tier = opt["min_hardware_tier"]
    req_rank = HARDWARE_RANK[min_tier]
    hram = hw.get("host_ram_gib")
    v_req = float(opt["vram_req_gib"])
    u_req = float(opt["uma_req_gib"])
    r_req = float(opt["ram_req_gib"])

    if v_req == 0.0 and min_tier == "cpu":
        if arch == "unified_uma":
            uma = float(hw.get("uma_gib") or 0.0)
            if uma < u_req:
                return False, f"requires >= {u_req} GiB UMA (detected {uma:.2f} GiB)"
        if hram is not None and hram < r_req:
            return False, f"requires >= {r_req} GiB host RAM (detected {hram:.2f} GiB)"
        return True, None
    if arch == "cpu":
        return False, f"requires GPU tier >= {min_tier} ({v_req} GiB VRAM / {u_req} GiB UMA); host is CPU-only"
    if eff_rank < req_rank:
        return False, f"requires hardware tier >= {min_tier} (detected {det_tier})"
    if arch == "unified_uma":
        uma = float(hw.get("uma_gib") or 0.0)
        if uma < u_req:
            return False, f"requires >= {u_req} GiB UMA (detected {uma:.2f} GiB)"
        return True, None
    vram = float(hw.get("vram_gib") or 0.0)
    if vram < v_req:
        return False, f"requires >= {v_req} GiB VRAM (detected {vram:.2f} GiB)"
    if hram is not None and hram < r_req:
        return False, f"requires >= {r_req} GiB host RAM (detected {hram:.2f} GiB)"
    return True, None


def _check_slot_option_license(
    opt: dict,
    *,
    allow_noncommercial: bool,
    accept_gated_terms: bool,
    allow_lgpl_subprocess: bool,
) -> tuple[bool, list[str]]:
    lic = opt["license_classification"]
    if lic == "non_commercial_research_only" and not allow_noncommercial:
        return False, ["--allow-noncommercial"]
    if lic == "gated_terms_required" and not accept_gated_terms:
        return False, ["--accept-gated-terms"]
    if lic == "lgpl_subprocess" and not allow_lgpl_subprocess:
        return False, ["--allow-lgpl-subprocess"]
    return True, []


def _effective_state_pack_policy(
    pol_info: dict,
    *,
    allow_noncommercial: bool | None,
    accept_gated_terms: bool | None,
    ws_state: dict | None = None,
    pack_configs: dict[str, dict] | None = None,
    pack_id: str | None = None,
) -> tuple[bool, bool, bool, str]:
    """Return (eff_allow_nc, eff_accept_gt, eff_commercial_only, effective_license_policy) honoring persisted state."""
    ws_top_co = bool(ws_state and ws_state.get("commercial_only") is True)
    ws_top_nc_off = ws_top_co or bool(ws_state and ws_state.get("allow_noncommercial") is False)
    ws_top_gt_off = bool(ws_state and ws_state.get("accept_gated_terms") is False)
    cfgs = pack_configs if pack_configs is not None else ((ws_state.get("pack_configs") if ws_state else None) or {})
    pcfg = (cfgs.get(pack_id) or {}) if pack_id else {}
    pk_co = pcfg.get("commercial_only") is True
    pk_nc_off = pk_co or (pcfg.get("allow_noncommercial") is False) or (pcfg.get("noncommercial_permitted") is False)
    pk_gt_off = (pcfg.get("accept_gated_terms") is False) or (pcfg.get("gated_terms_permitted") is False)

    if pol_info["commercial_only"] or ws_top_co:
        eff_co = True
        eff_nc = False
    elif ws_top_nc_off or allow_noncommercial is False:
        eff_co = pk_co
        eff_nc = False
    elif allow_noncommercial is True:
        eff_co = False
        eff_nc = True
    else:
        eff_co = pk_co
        eff_nc = not pk_nc_off

    if ws_top_gt_off or accept_gated_terms is False:
        eff_gt = False
    elif accept_gated_terms is True:
        eff_gt = True
    else:
        eff_gt = not pk_gt_off

    eff_pol = (
        "commercial_only"
        if eff_co
        else ("explicit_restricted" if (not eff_nc or not eff_gt) else "personal_noncommercial_default")
    )
    return eff_nc, eff_gt, eff_co, eff_pol


def build_pipeline_slot_plan(
    *,
    hardware: str = "auto",
    hw_probe: dict | None = None,
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    allow_lgpl_subprocess: bool = True,
    commercial_only: bool = False,
    ws_state: dict | None = None,
    pack_configs: dict[str, dict] | None = None,
    catalog: dict | None = None,
) -> dict:
    pol_info = _resolve_license_policy(
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
    )
    eff_allow_nc, eff_accept_gt, eff_commercial_only, eff_policy = _effective_state_pack_policy(
        pol_info,
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        ws_state=ws_state,
        pack_configs=pack_configs,
        pack_id=None,
    )
    if hw_probe is None:
        if hardware not in VALID_HARDWARE_TIERS:
            raise ValueError(f"unsupported --hardware {hardware!r}; expected one of {VALID_HARDWARE_TIERS}")
        hw = detect_hardware_tier() if hardware == "auto" else dict(EXPLICIT_HARDWARE_PROFILES[hardware])
    else:
        hw = dict(hw_probe)
    eff_hw = hw["detected_tier"]
    cat = catalog if catalog is not None else load_catalog()

    slots_out: list[dict] = []
    model_slot_count = 0
    for sl in cat["pipeline_slots"]:
        pol = sl["selection_policy"]
        sr_defs = (
            [dict(sr) for sr in sl["sub_roles"]]
            if pol == "dual_sub_role"
            else [{"sub_role": "primary", "title": sl["title"], "cpu_fallback_label": sl["cpu_fallback"]["label"]}]
        )
        eval_by_sr: dict[str, list[dict]] = {sr["sub_role"]: [] for sr in sr_defs}
        for opt in sorted(sl["options"], key=lambda o: (o["sub_role"], o["rank"])):
            opt_allow_nc, opt_accept_gt, _, _ = _effective_state_pack_policy(
                pol_info,
                allow_noncommercial=allow_noncommercial,
                accept_gated_terms=accept_gated_terms,
                ws_state=ws_state,
                pack_configs=pack_configs,
                pack_id=opt["pack_id"],
            )
            hw_ok, hw_gap = _check_slot_option_hardware(opt, hw)
            lic_ok, req_flags = _check_slot_option_license(
                opt,
                allow_noncommercial=opt_allow_nc,
                accept_gated_terms=opt_accept_gt,
                allow_lgpl_subprocess=allow_lgpl_subprocess,
            )
            presets = opt.get("tier_presets") or {}
            preset = presets.get(eff_hw, presets.get("default")) if presets else None
            ev = {
                "option_id": opt["option_id"],
                "sub_role": opt["sub_role"],
                "rank": opt["rank"],
                "label": opt["label"],
                "pack_id": opt["pack_id"],
                "model_ids": list(opt["model_ids"]),
                "min_hardware_tier": opt["min_hardware_tier"],
                "ram_req_gib": opt["ram_req_gib"],
                "vram_req_gib": opt["vram_req_gib"],
                "uma_req_gib": opt["uma_req_gib"],
                "spdx_license": opt["spdx_license"],
                "license_classification": opt["license_classification"],
                "hardware_fit": hw_ok,
                "hardware_gap_reason": hw_gap,
                "license_ok": lic_ok,
                "required_opt_in_flags": req_flags,
                "eligible": hw_ok and lic_ok,
                "selected": False,
                "selection_note": None,
            }
            if preset is not None:
                ev["execution_preset"] = preset
            eval_by_sr[opt["sub_role"]].append(ev)

        resolved_sub_roles: list[dict] = []
        active_options: list[dict] = []
        flat_ladder: list[dict] = []
        for sr in sr_defs:
            sr_key = sr["sub_role"]
            cands = eval_by_sr[sr_key]
            elig = [c for c in cands if c["eligible"]]
            winner = max(elig, key=lambda c: c["rank"]) if elig else None
            for c in cands:
                if winner is not None and c["option_id"] == winner["option_id"]:
                    c["selected"] = True
                    c["selection_note"] = "selected_best_fit"
                elif c["eligible"] and winner is not None:
                    c["selection_note"] = f"superseded_by:{winner['option_id']}"
                elif not c["license_ok"]:
                    c["selection_note"] = f"blocked_license:{','.join(c['required_opt_in_flags'])}"
                else:
                    c["selection_note"] = f"blocked_hardware:{c['hardware_gap_reason']}"
                flat_ladder.append(c)
            if winner is not None:
                active_options.append(winner)
            resolved_sub_roles.append({
                "sub_role": sr_key,
                "title": sr["title"],
                "cpu_fallback_label": sr["cpu_fallback_label"],
                "selected_mode": "model_option" if winner is not None else "cpu_fallback",
                "selected_option": winner,
                "available_options": cands,
            })

        slot_mode = "model_option" if active_options else "cpu_fallback"
        if slot_mode == "model_option":
            model_slot_count += 1
        slot_entry = {
            "slot_id": sl["slot_id"],
            "stage": sl["stage"],
            "title": sl["title"],
            "optional": bool(sl.get("optional", False)),
            "selection_policy": pol,
            "cpu_fallback": dict(sl["cpu_fallback"]),
            "selected_mode": slot_mode,
            "selected_option": active_options[0] if active_options else None,
            "selected_options": active_options,
            "available_options": flat_ladder,
        }
        if pol == "dual_sub_role":
            slot_entry["sub_roles"] = resolved_sub_roles
        slots_out.append(slot_entry)

    return {
        "schema": PIPELINE_SLOT_PLAN_SCHEMA,
        "stages": list(VALID_PIPELINE_STAGES),
        "effective_hardware_tier": eff_hw,
        "memory_architecture": hw["memory_architecture"],
        "effective_license_policy": eff_policy,
        "policy_mode": eff_policy,
        "commercial_only": eff_commercial_only,
        "allow_noncommercial": eff_allow_nc,
        "accept_gated_terms": eff_accept_gt,
        "explicit_allow_noncommercial": pol_info["explicit_allow_nc"],
        "explicit_accept_gated_terms": pol_info["explicit_accept_gt"],
        "allow_lgpl_subprocess": bool(allow_lgpl_subprocess),
        "slot_count": len(slots_out),
        "model_option_slots_count": model_slot_count,
        "cpu_fallback_slots_count": len(slots_out) - model_slot_count,
        "slots": slots_out,
    }


def recommend_packs(
    case_dir: str | Path | None = None,
    *,
    profile: str | None = None,
    hardware: str = "auto",
    specialty: str | None = None,
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    commercial_only: bool = False,
) -> dict:
    if hardware not in VALID_HARDWARE_TIERS:
        raise ValueError(f"unsupported --hardware {hardware!r}; expected one of {VALID_HARDWARE_TIERS}")
    pol_info = _resolve_license_policy(
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
    )
    eff_allow_nc = pol_info["eff_allow_nc"]
    eff_accept_gt = pol_info["eff_accept_gt"]
    eff_commercial_only = pol_info["commercial_only"]
    eff_policy = pol_info["effective_license_policy"]
    norm_spec = normalize_specialty(specialty)
    hw_probe = detect_hardware_tier() if hardware == "auto" else dict(EXPLICIT_HARDWARE_PROFILES[hardware])
    eff_hw = hw_probe["detected_tier"]

    inspection = inspect_case(case_dir, profile=profile) if case_dir else None
    eff_prof = inspection["profile"] if inspection else (profiles.effective_selector(profile))
    ws_state = read_packs_state(case_dir, profile=profile) if case_dir else None
    enabled_now = set(ws_state["enabled_packs"]) if ws_state else {"core-cpu"}
    eff_allow_nc, eff_accept_gt, eff_commercial_only, eff_policy = _effective_state_pack_policy(
        pol_info,
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        ws_state=ws_state,
        pack_id=None,
    )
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
        pk_allow_nc, pk_accept_gt, pk_co, pk_policy = _effective_state_pack_policy(
            pol_info,
            allow_noncommercial=allow_noncommercial,
            accept_gated_terms=accept_gated_terms,
            ws_state=ws_state,
            pack_id=pid,
        )
        fits_hw, hw_gap = _check_pack_hardware_fit(pk, hw_probe)
        has_nc = pk["contains_noncommercial"]
        has_gt = pk["contains_gated_terms"]
        elig_models, blocked_req, blocked_opt = _eligible_pack_models(
            pk, allow_noncommercial=pk_allow_nc, accept_gated_terms=pk_accept_gt
        )
        lic_ok = bool(elig_models) and not blocked_req
        act_ready = fits_hw and lic_ok
        lic_warn = None
        lic_notice = None
        if has_nc:
            nc_names = ", ".join(pk["noncommercial_models"])
            lic_warn = (
                f"Contains non-commercial research weights ({nc_names}). "
                "Personal/family & academic research use enabled by default; commercial use is prohibited without separate upstream licensing."
            )
            if not pk_allow_nc:
                if lic_ok:
                    lic_notice = (
                        f"Commercial-only / restricted policy active: non-commercial models ({nc_names}) are blocked; "
                        "commercial/attribution models in this pack remain runnable."
                    )
                else:
                    lic_notice = (
                        f"Command withheld under commercial-only policy ({nc_names} are non_commercial_research_only); "
                        "omit --commercial-only / MEDCARE_COMMERCIAL_ONLY for personal or academic research use."
                    )
            else:
                lic_notice = (
                    f"Personal/family non-commercial default active for {nc_names}; "
                    "pass --commercial-only (or set MEDCARE_COMMERCIAL_ONLY=1) to restrict to commercial-compatible models."
                )
        if has_gt:
            gt_names = ", ".join(pk["gated_terms_models"])
            gt_msg = f"Contains gated-terms weights ({gt_names}) governed by upstream terms (e.g. Google HAI-DEF)."
            lic_warn = f"{lic_warn} {gt_msg}" if lic_warn else gt_msg
            if not pk_accept_gt and not lic_ok:
                lic_notice = f"Command withheld until upstream gated terms are accepted for {gt_names}; pass --accept-gated-terms."
            elif not pk_accept_gt and lic_notice is None:
                lic_notice = f"Gated-terms models ({gt_names}) excluded; open commercial/attribution models remain runnable."
            elif lic_notice is None:
                lic_notice = f"Personal/family default active; upstream gated terms apply to {gt_names}."
        elif pk["license_classification"] == "lgpl_subprocess" and lic_warn is None:
            lic_warn = "LGPL-3.0 component runs via isolated CLI subprocess boundary."

        cand_argv = _raw_pack_argv(
            case_arg, pid, eff_prof, lic_ok,
            explicit_allow_nc=pol_info["explicit_allow_nc"],
            explicit_accept_gt=pol_info["explicit_accept_gt"],
            commercial_only=pk_co,
        )
        cand_sh_argv = _raw_pack_argv(
            case_arg, pid, eff_prof, lic_ok,
            model_root=SHARED_MODEL_ROOT_EXAMPLE,
            explicit_allow_nc=pol_info["explicit_allow_nc"],
            explicit_accept_gt=pol_info["explicit_accept_gt"],
            commercial_only=pk_co,
        )
        # Emit executable enable_command ONLY when activation_ready is True; use preconfigure_command when license-eligible but hardware-deferred
        en_argv = cand_argv if act_ready else None
        sh_argv = cand_sh_argv if act_ready else None
        precfg_cmd = _quote_argv(cand_argv, has_placeholder_case) if (not fits_hw and lic_ok) else None
        req_opt_flags = []
        if any(m["license_classification"] == "non_commercial_research_only" for m in blocked_req):
            req_opt_flags.append("--allow-noncommercial")
        if any(m["license_classification"] == "gated_terms_required" for m in blocked_req):
            req_opt_flags.append("--accept-gated-terms")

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
            "effective_license_policy": pk_policy,
            "commercial_only": pk_co,
            "contains_noncommercial": has_nc,
            "contains_gated_terms": has_gt,
            "requires_allow_noncommercial": has_nc,
            "requires_accept_gated_terms": has_gt,
            "required_opt_in_flag": " ".join(req_opt_flags) if req_opt_flags else None,
            "excluded_optional_models": [m["model_id"] for m in blocked_opt],
            "activation_ready": act_ready,
            "license_warning": lic_warn,
            "license_notice": lic_notice,
            "matched_reasons": reasons,
            "scaled_models": _scaled_models_for_hardware(
                pk, hw_probe, allow_noncommercial=pk_allow_nc, accept_gated_terms=pk_accept_gt
            ),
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

    slot_plan = build_pipeline_slot_plan(
        hardware=hardware,
        hw_probe=hw_probe,
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
        ws_state=ws_state,
        catalog=cat,
    )
    out = {
        "schema": "medcare-pack-recommendation.v1",
        "hardware_requested": hardware,
        "effective_hardware_tier": eff_hw,
        "hardware_probe": hw_probe,
        "specialty_requested": norm_spec,
        "effective_license_policy": eff_policy,
        "policy_mode": eff_policy,
        "commercial_only": eff_commercial_only,
        "allow_noncommercial": eff_allow_nc,
        "accept_gated_terms": eff_accept_gt,
        "explicit_allow_noncommercial": pol_info["explicit_allow_nc"],
        "explicit_accept_gated_terms": pol_info["explicit_accept_gt"],
        "case_inspection": inspection,
        "recommended_packs": recommended,
        "optional_gpu_upgrades": optional_gpu_upgrades,
        "pipeline_slot_plan": slot_plan,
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
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    commercial_only: bool = False,
    model_root: str | Path | None = None,
    _model_root_lock_held: bool = False,
) -> dict:
    pol_info = _resolve_license_policy(
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
    )
    eff_allow_nc = pol_info["eff_allow_nc"]
    eff_accept_gt = pol_info["eff_accept_gt"]
    eff_commercial_only = pol_info["commercial_only"]
    eff_policy = pol_info["effective_license_policy"]
    pk = inspect_pack(pack_id)
    elig_models, blocked_req, blocked_opt = _eligible_pack_models(
        pk, allow_noncommercial=eff_allow_nc, accept_gated_terms=eff_accept_gt
    )
    if not elig_models or blocked_req:
        blk_ids = ", ".join(m["model_id"] for m in blocked_req) or pk["id"]
        raise ValueError(
            f"pack {pk['id']!r} required models ({blk_ids}) are ineligible under {eff_policy} policy"
        )
    valid_mroot = validate_model_root(model_root, pack_id=pk["id"], _lock_held=_model_root_lock_held)
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)

    st_dfd = _open_dir_fd_strict_nofollow(state_dir, create=True, mode=0o700)
    try:
        os.fchmod(st_dfd, 0o700)
        with _flock_in_dir_fd(st_dfd, PACKS_LOCK_FILENAME):
            sf = profiles.assert_no_symlinks_in_relpath(state_dir, PACKS_STATE_FILENAME)
            raw_b = _read_rel_regular_bytes(state_dir, PACKS_STATE_FILENAME)
            if raw_b is not None:
                enabled, eff_cfgs, cfgs, top_overrides = _validate_packs_state_full(
                    json.loads(raw_b.decode("utf-8")), sf, eff_prof, check_profile=True
                )
            else:
                enabled, eff_cfgs, cfgs, top_overrides = ["core-cpu"], {}, {}, {}
            prev_raw_pcfg = cfgs.get(pk["id"]) or {}
            ws_st_view = dict(top_overrides, pack_configs=eff_cfgs)
            final_nc, final_gt, final_co, final_policy = _effective_state_pack_policy(
                pol_info,
                allow_noncommercial=allow_noncommercial,
                accept_gated_terms=accept_gated_terms,
                ws_state=ws_st_view,
                pack_configs=eff_cfgs,
                pack_id=pk["id"],
            )
            final_elig, final_blk_req, final_blk_opt = _eligible_pack_models(
                pk, allow_noncommercial=final_nc, accept_gated_terms=final_gt
            )
            if not final_elig or final_blk_req:
                blk_ids = ", ".join(m["model_id"] for m in final_blk_req) or pk["id"]
                raise ValueError(
                    f"pack {pk['id']!r} required models ({blk_ids}) blocked by workspace-level license policy in {sf}"
                )
            if pk["id"] not in enabled:
                enabled.append(pk["id"])
            exp_nc = (
                pol_info["explicit_allow_nc"] or (prev_raw_pcfg.get("explicit_allow_noncommercial") is True)
            ) and bool(final_nc)
            exp_gt = (
                pol_info["explicit_accept_gt"] or (prev_raw_pcfg.get("explicit_accept_gated_terms") is True)
            ) and bool(final_gt)
            entry_cfg: dict = {
                "enabled_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tier": pk["tier"],
                "license_classification": pk["license_classification"],
                "effective_license_policy": final_policy,
                "commercial_only": final_co,
                "noncommercial_permitted": bool(final_nc),
                "gated_terms_permitted": bool(final_gt),
                "explicit_allow_noncommercial": exp_nc,
                "explicit_accept_gated_terms": exp_gt,
                "excluded_models": [m["model_id"] for m in final_blk_opt],
            }
            if not final_nc:
                entry_cfg["allow_noncommercial"] = False
            elif exp_nc:
                entry_cfg["allow_noncommercial"] = True
            if not final_gt:
                entry_cfg["accept_gated_terms"] = False
            elif exp_gt:
                entry_cfg["accept_gated_terms"] = True
            if valid_mroot is not None:
                entry_cfg["model_root"] = valid_mroot
            elif pk["id"] in cfgs and "model_root" in cfgs[pk["id"]]:
                entry_cfg["model_root"] = cfgs[pk["id"]]["model_root"]
            cfgs[pk["id"]] = entry_cfg
            payload: dict = {
                "schema": STATE_SCHEMA,
                "profile": eff_prof,
                **top_overrides,
                "enabled_packs": enabled,
                "pack_configs": cfgs,
            }
            _atomic_write_in_dir_fd(
                st_dfd,
                PACKS_STATE_FILENAME,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                mode=0o600,
            )
    finally:
        os.close(st_dfd)

    out = {
        "action": "enabled",
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "execution_scope": "workspace_pack_state",
        "effective_license_policy": final_policy,
        "policy_mode": final_policy,
        "commercial_only": final_co,
        "worker_runtime_switch_required": None,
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
    st_dfd = _open_dir_fd_strict_nofollow(state_dir, create=True, mode=0o700)
    try:
        os.fchmod(st_dfd, 0o700)
        with _flock_in_dir_fd(st_dfd, PACKS_LOCK_FILENAME):
            raw_b = _read_rel_regular_bytes(state_dir, PACKS_STATE_FILENAME)
            if raw_b is not None:
                raw_st = json.loads(raw_b.decode("utf-8"))
                rem_st = dict(
                    raw_st,
                    enabled_packs=[x for x in (raw_st.get("enabled_packs") or []) if x != pk["id"]],
                    pack_configs={k: v for k, v in (raw_st.get("pack_configs") or {}).items() if k != pk["id"]},
                )
                enabled, _, cfgs, top_overrides = _validate_packs_state_full(rem_st, sf, eff_prof, check_profile=True)
            else:
                enabled, cfgs, top_overrides = ["core-cpu"], {}, {}
            payload = {
                "schema": STATE_SCHEMA,
                "profile": eff_prof,
                **top_overrides,
                "enabled_packs": enabled,
                "pack_configs": cfgs,
            }
            _atomic_write_in_dir_fd(
                st_dfd,
                PACKS_STATE_FILENAME,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                mode=0o600,
            )
    finally:
        os.close(st_dfd)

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
    if res.get("pipeline_slot_plan"):
        sp = res["pipeline_slot_plan"]
        lines.append(
            f"Pipeline Capability-Slot Plan ({sp['model_option_slots_count']}/{sp['slot_count']} model-backed, "
            f"{sp['cpu_fallback_slots_count']}/{sp['slot_count']} pure-CPU fallback):"
        )
        for sl in sp["slots"]:
            if sl["selected_mode"] == "cpu_fallback":
                sel_txt = f"cpu_fallback -> {sl['cpu_fallback']['label']}"
            elif sl["selection_policy"] == "dual_sub_role":
                parts = []
                for sr in sl["sub_roles"]:
                    if sr["selected_option"] is not None:
                        parts.append(f"{sr['sub_role']}={','.join(sr['selected_option']['model_ids'])}")
                    else:
                        parts.append(f"{sr['sub_role']}=cpu_fallback")
                sel_txt = f"model_option ({'; '.join(parts)})"
            else:
                opt = sl["selected_option"]
                pr = f" [preset={opt['execution_preset']}]" if opt.get("execution_preset") else ""
                sel_txt = f"model_option -> {' + '.join(opt['model_ids'])}{pr}"
            lines.append(f"  [{sl['slot_id']} | {sl['stage']}] {sl['title']}: {sel_txt}")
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


_SECRET_ENV_KEYS = (
    "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "GH_TOKEN",
)
_HF_TOK_RE = re.compile(r"\bhf_[A-Za-z0-9]{8,}\b")
_GH_TOK_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s\"'\],;]+")
_URL_CRED_RE = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@")
_PEM_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_SHA256SUM_LINE_RE = re.compile(r"\A([0-9a-fA-F]{64})(?:  | \*|\t)(.+)\Z")
_TOKEN_SERIES_RE = re.compile(r"\A([0-9a-f]{16,64}):([A-Za-z0-9_.-]{1,64})\Z")
LOADABLE_WEIGHT_EXTS = frozenset({".safetensors", ".pth", ".pt", ".bin", ".onnx", ".gguf", ".ckpt"})
IMAGE_FILE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"})
TEXT_INPUT_EXTS = frozenset({".txt", ".md", ".json", ".csv"})
MAX_UPSTREAM_REDIRECTS = 8


def _scrub_secrets(text: str) -> str:
    out = str(text or "")
    for k in _SECRET_ENV_KEYS:
        val = os.environ.get(k, "").strip()
        if val:
            out = out.replace(val, "[REDACTED]")
    out = _PEM_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _URL_CRED_RE.sub(r"\1[REDACTED]@", out)
    out = _HF_TOK_RE.sub("[REDACTED]", out)
    out = _GH_TOK_RE.sub("[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1 [REDACTED]", out)
    return out


def _sanitize_and_truncate(raw_text: str, limit: int = 400, *, tail: bool = True) -> str:
    """Scrub all credentials and secrets on the FULL untruncated text BEFORE slicing."""
    scrubbed = _scrub_secrets(str(raw_text or ""))
    if len(scrubbed) <= limit:
        return scrubbed
    return ("..." + scrubbed[-(limit - 3):]) if tail else (scrubbed[: limit - 3] + "...")


def _sanitize_obj(obj):
    if isinstance(obj, str):
        return _scrub_secrets(obj)
    if isinstance(obj, dict):
        return {_scrub_secrets(str(k)) if isinstance(k, str) else k: _sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_sanitize_obj(v) for v in obj)
    return obj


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
    dfd = _open_dir_fd_strict_nofollow(validated, create=True, mode=mode)
    os.close(dfd)
    return assert_strict_dir_no_symlinks(validated, expand_user=False)


def _atomic_write_file_nofollow(dst_path: Path, raw_bytes: bytes, *, mode: int = 0o600) -> Path:
    clean_dst = _validate_prospective_path_no_symlinks(dst_path, allow_inside_engine=False)
    parent_mode = 0o700 if (mode & 0o077) == 0 else 0o755
    parent_dfd = _open_dir_fd_strict_nofollow(clean_dst.parent, create=True, mode=parent_mode)
    try:
        _atomic_write_in_dir_fd(parent_dfd, clean_dst.name, raw_bytes, mode=mode)
    finally:
        os.close(parent_dfd)
    return clean_dst


def _open_rel_dir_fd_create_nofollow(root_dfd: int, rel_dir: str, *, mode: int = 0o755) -> int:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    cur_fd = os.dup(root_dfd)
    if not rel_dir or rel_dir == ".":
        return cur_fd
    try:
        for seg in _normalize_safe_relpath(rel_dir).split("/"):
            try:
                nxt_fd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(seg, mode, dir_fd=cur_fd)
                nxt_fd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory component forbidden in target subtree: {rel_dir!r}") from exc
                raise
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _sha256_in_dir_fd_nofollow(dir_fd: int, filename: str) -> str | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        ffd = os.open(filename, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden in target directory: {filename}") from exc
        raise
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise ValueError(f"target artifact must be a non-empty regular file: {filename}")
        h = hashlib.sha256()
        while True:
            buf = os.read(ffd, 1024 * 1024)
            if not buf:
                break
            h.update(buf)
        return h.hexdigest()
    finally:
        os.close(ffd)


def _stage_rel_file_nofollow(
    src_root: Path,
    src_rel: str,
    dst_root_fd: int,
    dst_rel: str,
    *,
    expected_sha256: str | None = None,
) -> str:
    """Single-pass O_NOFOLLOW stream into a held target dir_fd temp file, verifying expected_sha256 BEFORE os.replace."""
    norm_src = _normalize_safe_relpath(src_rel)
    norm_dst = _normalize_safe_relpath(dst_rel)
    profiles.assert_no_symlinks_in_relpath(src_root, norm_src)
    dst_parts = norm_dst.split("/")
    parent_rel = "/".join(dst_parts[:-1])
    leaf_name = dst_parts[-1]
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)

    sfd = _open_rel_nofollow_fd(src_root, norm_src)
    leaf_dfd = -1
    tfd = -1
    tmp_name = f".{leaf_name}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    try:
        st_before = os.fstat(sfd)
        if not stat.S_ISREG(st_before.st_mode) or st_before.st_size <= 0:
            raise ValueError(f"source model artifact must be a non-empty regular file: {src_root / norm_src}")
        sig_before = (st_before.st_dev, st_before.st_ino, st_before.st_size, st_before.st_mtime_ns)

        leaf_dfd = _open_rel_dir_fd_create_nofollow(dst_root_fd, parent_rel, mode=0o755)
        existing_sha = _sha256_in_dir_fd_nofollow(leaf_dfd, leaf_name)

        tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o644, dir_fd=leaf_dfd)
        os.fchmod(tfd, 0o644)
        h = hashlib.sha256()
        copied = 0
        while True:
            buf = os.read(sfd, 1024 * 1024)
            if not buf:
                break
            mv = memoryview(buf)
            off = 0
            while off < len(mv):
                n = os.write(tfd, mv[off:])
                if n <= 0:
                    raise OSError(errno.EIO, "short write while staging model artifact")
                off += n
            h.update(buf)
            copied += len(buf)
        st_after = os.fstat(sfd)
        sig_after = (st_after.st_dev, st_after.st_ino, st_after.st_size, st_after.st_mtime_ns)
        if copied != st_before.st_size or sig_after != sig_before:
            raise ValueError(f"concurrent modification detected while reading source artifact {src_root / norm_src}")

        digest = h.hexdigest()
        if expected_sha256 is not None and digest != expected_sha256.lower():
            raise ValueError(
                f"SHA-256 mismatch for source artifact {norm_src!r} in {src_root}: "
                f"expected {expected_sha256.lower()}, copied {digest}"
            )
        if existing_sha is not None and existing_sha != digest:
            raise ValueError(f"conflicting existing artifact digest for {norm_dst!r} in target model root")

        os.fsync(tfd)
        os.close(tfd)
        tfd = -1
        try:
            post_st = os.stat(leaf_name, dir_fd=leaf_dfd, follow_symlinks=False)
            if stat.S_ISLNK(post_st.st_mode) or not stat.S_ISREG(post_st.st_mode):
                raise ValueError(f"symlink or non-regular file appeared at destination: {norm_dst}")
        except FileNotFoundError:
            pass
        os.replace(tmp_name, leaf_name, src_dir_fd=leaf_dfd, dst_dir_fd=leaf_dfd)
        os.fsync(leaf_dfd)
        return digest
    except Exception:
        if tfd >= 0:
            os.close(tfd)
        if leaf_dfd >= 0:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=leaf_dfd)
        raise
    finally:
        if leaf_dfd >= 0:
            os.close(leaf_dfd)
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
        if Path(norm_rel).name in _IGNORED_SOURCE_META_FILES:
            continue
        if norm_rel in out and out[norm_rel] != sha_hex:
            raise ValueError(f"conflicting {SHA256SUMS_FILENAME} digests for {norm_rel!r}")
        out[norm_rel] = sha_hex
    if not out:
        raise ValueError(f"empty {SHA256SUMS_FILENAME} in {base_dir}")
    return out


def _preferred_target_subdir(m: dict) -> str:
    native = m.get("native_target_subdir")
    if native:
        return _normalize_safe_relpath(native)
    return f"{model_slug(m['model_id'])}/{model_rev_tag(m['pinned_revision'])}"


def _model_candidate_relpaths(m: dict) -> tuple[str, list[str]]:
    slug = model_slug(m["model_id"])
    rev_tag = model_rev_tag(m["pinned_revision"])
    base_id = model_base_id(m["model_id"])
    preferred_dst = _preferred_target_subdir(m)
    canonical = f"{slug}/{rev_tag}"
    raw_rev = str(m["pinned_revision"]).strip()
    cands = [preferred_dst, canonical]
    if re.fullmatch(r"[0-9a-fA-F]{12,64}", raw_rev):
        cands.append(f"{slug}/{raw_rev.lower()}")
    if "/" in base_id and ".." not in base_id:
        cands.extend([f"{base_id}/{rev_tag}", base_id])
    cands.extend([slug, f"weights/{slug}"])
    for al in m.get("archive_aliases") or []:
        norm_al = _normalize_safe_relpath(al)
        if norm_al not in cands:
            cands.append(norm_al)
    dedup: list[str] = []
    for c in cands:
        if c not in dedup:
            dedup.append(c)
    return preferred_dst, dedup


def _scan_rel_subtree_files_nofollow(
    base_dir: Path,
    rel_sub: str,
    *,
    ignored_meta: frozenset[str] = _IGNORED_MODEL_META_FILES,
) -> list[str]:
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
                if ent.name in ignored_meta and ent.is_file(follow_symlinks=False):
                    continue
                if ent.is_dir(follow_symlinks=False):
                    _walk(ep)
                elif ent.is_file(follow_symlinks=False):
                    found.append(ep.relative_to(base_dir).as_posix())
                else:
                    raise ValueError(f"special non-regular file forbidden in model source tree: {ent.path}")

    _walk(sub_path)
    return found


def _verify_loadable_model_files(base_dir: Path, rel_sub: str, rel_files: list[str], m: dict) -> None:
    """Verify the staged/resolved model directory contains real loadable weight artifacts (never a source tarball or archive-only stub)."""
    inners = [Path(f).relative_to(rel_sub).as_posix() for f in rel_files]
    weight_files = [
        fn for fn in inners
        if Path(fn).suffix.lower() in LOADABLE_WEIGHT_EXTS
        and not fn.lower().endswith((".tar.gz", ".tgz", ".zip"))
    ]
    if not weight_files:
        raise ValueError(
            f"model {m['model_id']!r} directory {base_dir / rel_sub} contains no loadable weight files "
            f"(expected one of {sorted(LOADABLE_WEIGHT_EXTS)}; source tarballs or unextracted archives are not loadable)"
        )
    act = (m.get("dispatch") or {}).get("action", "")
    inner_set = set(inners)
    if act == "monai_pancreas_tumor":
        has_arch = "models/search_code_18590.json" in inner_set or "models/search_code_18590.pt" in inner_set
        has_wt = "models/model.safetensors" in inner_set or "models/model.pt" in inner_set
        if not (has_arch and has_wt):
            raise ValueError(f"MONAI bundle at {base_dir / rel_sub} missing models/search_code_18590.(json|pt) or models/model.(safetensors|pt)")
    elif act == "nnunet_panther_mr":
        has_ck = "fold_0/checkpoint_best.safetensors" in inner_set or "fold_0/checkpoint_best.pth" in inner_set
        if not ({"dataset.json", "plans.json"}.issubset(inner_set) and has_ck):
            raise ValueError(f"PANTHER bundle at {base_dir / rel_sub} missing dataset.json, plans.json, or fold_0/checkpoint_best")
    elif act == "nnunet_panorama":
        pan_pref = "Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres"
        has_ck = f"{pan_pref}/fold_all/checkpoint_final.safetensors" in inner_set or f"{pan_pref}/fold_all/checkpoint_final.pth" in inner_set
        if not ({f"{pan_pref}/dataset.json", f"{pan_pref}/plans.json"}.issubset(inner_set) and has_ck):
            raise ValueError(f"PANORAMA bundle at {base_dir / rel_sub} missing Dataset147_PANORAMA fold_all checkpoint or plans")
    elif act == "vlm_dual_ocr":
        if not {"config.json", "preprocessor_config.json", "tokenizer_config.json"}.issubset(inner_set):
            raise ValueError(f"Qwen2.5-VL bundle at {base_dir / rel_sub} missing processor/model config JSON files")
        if not ("tokenizer.json" in inner_set or "vocab.json" in inner_set):
            raise ValueError(f"Qwen2.5-VL bundle at {base_dir / rel_sub} missing tokenizer.json/vocab.json")
        if not any(fn.endswith(".safetensors") for fn in inner_set):
            raise ValueError(f"Qwen2.5-VL bundle at {base_dir / rel_sub} requires .safetensors weights")
    elif act == "totalseg":
        if not any(fn.endswith("/checkpoint_final.pth") for fn in inner_set):
            raise ValueError(f"3D organ segmentation weights at {base_dir / rel_sub} require unpacked Dataset*/.../checkpoint_final.pth")


def _locate_model_in_root_nofollow(
    root_dir: Path,
    m: dict,
    *,
    verified_inventory: set[str] | frozenset[str] | None = None,
    ignored_meta: frozenset[str] = _IGNORED_MODEL_META_FILES,
    top_sums: dict[str, str] | None = None,
    match_checksum_dir: bool = False,
    allow_absent_optional: bool = False,
) -> tuple[str, str, list[str]] | None:
    preferred_dst, cands = _model_candidate_relpaths(m)
    norm_cands = [_normalize_safe_relpath(c) for c in cands]
    if allow_absent_optional and not any(
        profiles.assert_no_symlinks_in_relpath(root_dir, nc).exists() for nc in norm_cands
    ):
        return None
    for norm_cand in norm_cands:
        files = _scan_rel_subtree_files_nofollow(root_dir, norm_cand, ignored_meta=ignored_meta)
        data_files = [f for f in files if Path(f).name != SHA256SUMS_FILENAME]
        has_local_sums = match_checksum_dir and f"{norm_cand}/{SHA256SUMS_FILENAME}" in files
        has_top_sums = (
            match_checksum_dir
            and top_sums is not None
            and any(
                (k == norm_cand or k.startswith(f"{norm_cand}/")) and Path(k).name != SHA256SUMS_FILENAME
                for k in top_sums
            )
        )
        if data_files or has_local_sums or has_top_sums:
            if verified_inventory is not None:
                outside = sorted(set(data_files) - set(verified_inventory))
                if outside:
                    raise ValueError(
                        f"model directory {root_dir / norm_cand} contains file(s) outside verified manifest/ledger inventory: {outside[:3]}"
                    )
            return norm_cand, preferred_dst, data_files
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


def _url_origin_tuple(url: str) -> tuple[str, str, int]:
    p = urllib.parse.urlparse(url)
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").rstrip(".").lower()
    port = p.port if p.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def _is_trusted_hf_credential_origin(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    if p.username or p.password:
        return False
    return _url_origin_tuple(url) == ("https", "huggingface.co", 443)


def _assert_allowed_upstream_url(url: str, provider: str) -> urllib.parse.ParseResult:
    p = urllib.parse.urlparse(str(url or ""))
    if p.scheme.lower() != "https":
        raise ValueError(f"upstream transport requires https URL (got scheme {p.scheme!r})")
    if p.username or p.password:
        raise ValueError("upstream URL must not embed userinfo credentials")
    if p.port not in (None, 443):
        raise ValueError(f"upstream URL must use default HTTPS port 443 (got port {p.port})")
    host = (p.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("upstream URL missing hostname")
    if provider == "huggingface":
        ok = host in ("huggingface.co", "hf.co") or host.endswith(".huggingface.co") or host.endswith(".hf.co")
    elif provider == "zenodo":
        ok = host == "zenodo.org" or host.endswith(".zenodo.org")
    else:
        raise ValueError(f"unknown upstream provider: {provider!r}")
    if not ok:
        raise ValueError(f"disallowed upstream host {host!r} for provider {provider!r}")
    return p


class _ValidatedUpstreamRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, provider: str):
        super().__init__()
        self.provider = provider
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > MAX_UPSTREAM_REDIRECTS:
            raise ValueError(f"exceeded max upstream redirects ({MAX_UPSTREAM_REDIRECTS})")
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _assert_allowed_upstream_url(resolved_url, self.provider)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_url)
        if new_req is None:
            return None
        same_trusted_hf = (
            self.provider == "huggingface"
            and _url_origin_tuple(req.full_url) == _url_origin_tuple(resolved_url)
            and _is_trusted_hf_credential_origin(resolved_url)
        )
        if not same_trusted_hf:
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for k in [hk for hk in list(hdr_map.keys()) if hk.lower() in ("authorization", "cookie", "proxy-authorization")]:
                    del hdr_map[k]
        return new_req


def _build_upstream_opener(provider: str) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_ValidatedUpstreamRedirectHandler(provider))


def _prepare_upstream_request(url: str, *, provider: str, hf_token: str | None = None) -> urllib.request.Request:
    _assert_allowed_upstream_url(url, provider)
    req = urllib.request.Request(url, headers={"User-Agent": "medcare-pack-installer/2.0"})
    if hf_token and provider == "huggingface" and _is_trusted_hf_credential_origin(url):
        req.add_unredirected_header("Authorization", f"Bearer {hf_token}")
    return req


def _http_get_bytes(url: str, *, provider: str, hf_token: str | None = None, max_bytes: int = 16_000_000) -> bytes:
    req = _prepare_upstream_request(url, provider=provider, hf_token=hf_token)
    opener = _build_upstream_opener(provider)
    try:
        with opener.open(req, timeout=60) as resp:
            _assert_allowed_upstream_url(resp.geturl(), provider)
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"upstream metadata response exceeded {max_bytes} bytes")
            return data
    except ValueError as exc:
        raise ValueError(_sanitize_and_truncate(str(exc), limit=400, tail=False)) from None
    except Exception as exc:
        raise RuntimeError(_sanitize_and_truncate(f"upstream request failed for {url}: {exc}", limit=400, tail=False)) from None


def _stream_https_to_file(
    url: str,
    dst_file: Path,
    *,
    provider: str,
    hf_token: str | None = None,
    expected_sha256: str | None = None,
    expected_md5: str | None = None,
) -> str:
    req = _prepare_upstream_request(url, provider=provider, hf_token=hf_token)
    opener = _build_upstream_opener(provider)
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    h_sha = hashlib.sha256()
    h_md5 = hashlib.md5() if expected_md5 else None
    total = 0
    try:
        with opener.open(req, timeout=300) as resp, open(dst_file, "wb") as fh:
            _assert_allowed_upstream_url(resp.geturl(), provider)
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                h_sha.update(chunk)
                if h_md5 is not None:
                    h_md5.update(chunk)
                total += len(chunk)
    except ValueError as exc:
        raise ValueError(_sanitize_and_truncate(str(exc), limit=400, tail=False)) from None
    except Exception as exc:
        raise RuntimeError(_sanitize_and_truncate(f"upstream download failed for {url}: {exc}", limit=400, tail=False)) from None
    if total <= 0:
        raise RuntimeError(f"upstream returned empty artifact for {url}")
    got_sha = h_sha.hexdigest()
    if expected_sha256 and got_sha != expected_sha256.lower():
        raise ValueError(f"upstream SHA-256 mismatch for {dst_file.name}: expected {expected_sha256}, got {got_sha}")
    if expected_md5 and h_md5 is not None and h_md5.hexdigest() != expected_md5.lower():
        raise ValueError(f"upstream MD5 mismatch for {dst_file.name}")
    return got_sha


def _model_upstream_download_info(m: dict) -> tuple[bool, str | None, str]:
    eff_up = str(m.get("weights_upstream") or m["upstream"]).rstrip("/")
    rev = str(m["pinned_revision"]).strip()
    if rev == "builtin":
        return True, "builtin", eff_up
    if eff_up.startswith("https://huggingface.co/") and re.fullmatch(r"[0-9a-f]{40}", rev):
        return True, "huggingface", eff_up
    if eff_up.startswith("https://zenodo.org/records/"):
        rec_id = eff_up.rsplit("/", 1)[-1].strip()
        if rec_id.isdigit() and rev == f"doi:10.5281/zenodo.{rec_id}":
            return True, "zenodo", eff_up
    return False, None, eff_up


def _download_model_from_upstream(m: dict, stage_model_dir: Path, *, hf_token: str | None = None) -> int:
    supported, provider, eff_up = _model_upstream_download_info(m)
    rev = str(m["pinned_revision"]).strip()
    if not supported or provider is None:
        raise ValueError(
            f"model {m['model_id']!r} ({m['upstream']} @ {rev}) pins an upstream code commit without a direct "
            "HuggingFace/Zenodo weight bundle URL; pre-stage verified model weights and pass --source-root <dir>"
        )
    if provider == "huggingface":
        repo_id = eff_up[len("https://huggingface.co/"):].strip("/")
        tree_url = f"https://huggingface.co/api/models/{repo_id}/tree/{urllib.parse.quote(rev, safe='')}?recursive=true"
        entries = json.loads(_http_get_bytes(tree_url, provider="huggingface", hf_token=hf_token))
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
            _stream_https_to_file(f_url, stage_model_dir / rpath, provider="huggingface", hf_token=hf_token, expected_sha256=exp_sha)
            downloaded += 1
        if downloaded <= 0:
            raise RuntimeError(f"zero regular files downloaded for {repo_id}@{rev}")
        return downloaded

    if provider == "zenodo":
        rec_id = eff_up.rsplit("/", 1)[-1].strip()
        rec_doc = json.loads(_http_get_bytes(f"https://zenodo.org/api/records/{rec_id}", provider="zenodo"))
        z_files = rec_doc.get("files") or []
        if not z_files:
            raise RuntimeError(f"Zenodo record {rec_id} contains no downloadable files")
        downloaded = 0
        for zf in z_files:
            key = _normalize_safe_relpath(str(zf.get("key") or ""))
            dl_url = str((zf.get("links") or {}).get("self") or "")
            _assert_allowed_upstream_url(dl_url, "zenodo")
            chk = str(zf.get("checksum") or "")
            exp_sha = chk.split(":", 1)[1] if chk.startswith("sha256:") else None
            exp_md5 = chk.split(":", 1)[1] if chk.startswith("md5:") else None
            _stream_https_to_file(dl_url, stage_model_dir / key, provider="zenodo", expected_sha256=exp_sha, expected_md5=exp_md5)
            downloaded += 1
        return downloaded

    raise ValueError(f"unsupported upstream provider {provider!r} for {m['model_id']!r}")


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
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    commercial_only: bool = False,
    enable: bool = False,
    dry_run: bool = False,
) -> dict:
    pol_info = _resolve_license_policy(
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
    )
    pk = inspect_pack(pack_id)
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    st = read_packs_state(repo_dir, profile=eff_prof)
    eff_allow_nc, eff_accept_gt, eff_commercial_only, eff_policy = _effective_state_pack_policy(
        pol_info,
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        ws_state=st,
        pack_id=pk["id"],
    )
    has_src = source_root is not None and str(source_root).strip() != ""
    if has_src and from_upstream:
        raise ValueError("pass either --source-root or --from-upstream, not both")
    src_dir = assert_strict_dir_no_symlinks(source_root) if has_src else None

    raw_dst = target_root if (target_root is not None and str(target_root).strip() != "") else (state_dir / "models")
    dst_dir = _validate_prospective_path_no_symlinks(raw_dst, allow_inside_engine=False)
    _enforce_allowed_model_roots_prospective(dst_dir)

    all_models = list(pk["models"])
    excluded_policy_models: list[str] = []
    if model_filter:
        matched_m = _match_model_in_list(all_models, model_filter)
        if matched_m is None:
            raise ValueError(f"model {model_filter!r} not found in pack {pk['id']!r}")
        cand_models = [matched_m]
        checked_models = [matched_m]
    elif include_optional:
        cand_models = all_models
        checked_models = all_models
    else:
        cand_models = []
        for m in all_models:
            if not m.get("optional") or _is_model_license_eligible(
                m, allow_noncommercial=eff_allow_nc, accept_gated_terms=eff_accept_gt
            ):
                cand_models.append(m)
            else:
                excluded_policy_models.append(m["model_id"])
        checked_models = [m for m in all_models if not m.get("optional")]

    missing_flags: list[str] = []
    blocked_nc_models = [
        m["model_id"] for m in checked_models
        if m["license_classification"] == "non_commercial_research_only" and not eff_allow_nc
    ]
    blocked_gt_models = [
        m["model_id"] for m in checked_models
        if m["license_classification"] == "gated_terms_required" and not eff_accept_gt
    ]
    if blocked_nc_models:
        missing_flags.append("--allow-noncommercial")
    if blocked_gt_models:
        missing_flags.append("--accept-gated-terms")
    license_checks = {
        "pack_license_classification": pk["license_classification"],
        "effective_license_policy": eff_policy,
        "policy_mode": eff_policy,
        "commercial_only": eff_commercial_only,
        "contains_noncommercial": pk["contains_noncommercial"],
        "noncommercial_models": pk["noncommercial_models"],
        "noncommercial_permitted": bool(eff_allow_nc),
        "allow_noncommercial_passed": pol_info["explicit_allow_nc"],
        "contains_gated_terms": pk["contains_gated_terms"],
        "gated_terms_models": pk["gated_terms_models"],
        "gated_terms_permitted": bool(eff_accept_gt),
        "accept_gated_terms_passed": pol_info["explicit_accept_gt"],
        "upstream_terms_verified": False,
        "excluded_optional_models": excluded_policy_models,
        "gates_satisfied": len(missing_flags) == 0,
        "missing_flags": missing_flags,
    }

    plan_models = []
    for m in cand_models:
        dst_sub = "builtin" if pk["built_in"] else _preferred_target_subdir(m)
        up_ok, up_prov, eff_up = _model_upstream_download_info(m)
        plan_models.append({
            "model_id": m["model_id"],
            "upstream": m["upstream"],
            "weights_upstream": eff_up if up_ok else None,
            "upstream_download_supported": up_ok,
            "upstream_provider": up_prov,
            "pinned_revision": m["pinned_revision"],
            "spdx_license": m["spdx_license"],
            "license_classification": m["license_classification"],
            "optional": bool(m.get("optional", False)),
            "disk_gb": m["disk_gb"],
            "target_subdir": dst_sub,
            "target_path": "builtin" if pk["built_in"] else str(dst_dir / dst_sub),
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
        return _sanitize_obj(out_plan)

    # Hard-gates BEFORE any staging, network calls, or target directory creation
    if blocked_nc_models:
        nc_str = ", ".join(blocked_nc_models)
        raise PermissionError(
            f"pack {pk['id']!r} requested non-commercial research models ({nc_str}); "
            "blocked by commercial-only policy before staging or downloading weights"
        )
    if blocked_gt_models:
        gt_str = ", ".join(blocked_gt_models)
        raise PermissionError(
            f"pack {pk['id']!r} requested gated-terms models ({gt_str}); "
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
        return _sanitize_obj(out_bi)

    if src_dir is None and not from_upstream:
        raise ValueError(f"pack {pk['id']!r} install requires --source-root <dir> or --from-upstream (or --dry-run)")

    if dst_dir.exists():
        pre_dst = assert_strict_dir_no_symlinks(dst_dir, expand_user=False)
        if _read_manifest_file_strict_perms(pre_dst, MODELS_LEDGER_FILENAME) is not None:
            raise ValueError(
                f"refusing to mutate {MODELS_LEDGER_FILENAME}-managed root {pre_dst}; "
                "specify a dedicated --target-root directory"
            )

    staged_models: list[str] = []
    skipped_optional: list[str] = list(excluded_policy_models)
    staged_files_count = 0
    sums_verified = False

    # Phase 1: Stage and verify incoming model artifacts in a private temp dir (zero writes to target_root or its parent).
    with tempfile.TemporaryDirectory(prefix="mcpack_in_") as tmp_in_s:
        in_stage_dir = Path(tmp_in_s)
        os.chmod(in_stage_dir, 0o700)
        in_stage_dfd = os.open(
            str(in_stage_dir),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        incoming_map: dict[str, str] = {}
        try:
            if src_dir is not None:
                top_sums = _parse_sha256sums_nofollow(src_dir)
                for m in cand_models:
                    opt_skippable = bool(m.get("optional") and not include_optional and not model_filter)
                    located = _locate_model_in_root_nofollow(
                        src_dir,
                        m,
                        ignored_meta=_IGNORED_SOURCE_META_FILES,
                        top_sums=top_sums,
                        match_checksum_dir=True,
                        allow_absent_optional=opt_skippable,
                    )
                    if located is None:
                        if opt_skippable:
                            skipped_optional.append(m["model_id"])
                            continue
                        raise ValueError(
                            f"required model {m['model_id']!r} (rev {m['pinned_revision']}) not found in --source-root {src_dir}"
                        )
                    src_sub, dst_sub, src_rel_files = located
                    local_sums = _parse_sha256sums_nofollow(src_dir, f"{src_sub}/{SHA256SUMS_FILENAME}")
                    if top_sums is not None:
                        sums_verified = True
                        expected_under_sub = {
                            k for k in top_sums
                            if (k == src_sub or k.startswith(f"{src_sub}/")) and Path(k).name != SHA256SUMS_FILENAME
                        }
                        missing_from_disk = sorted(expected_under_sub - set(src_rel_files))
                        if missing_from_disk:
                            raise ValueError(f"missing source files declared in {SHA256SUMS_FILENAME}: {missing_from_disk[:3]}")
                    if local_sums is not None:
                        sums_verified = True
                        rel_set = {Path(srel).relative_to(src_sub).as_posix() for srel in src_rel_files}
                        missing_local = sorted({k for k in local_sums if Path(k).name != SHA256SUMS_FILENAME} - rel_set)
                        if missing_local:
                            raise ValueError(f"missing source files declared in {src_sub}/{SHA256SUMS_FILENAME}: {missing_local[:3]}")

                    staged_model_rels: list[str] = []
                    for srel in src_rel_files:
                        inner_rel = Path(srel).relative_to(src_sub).as_posix()
                        drel = f"{dst_sub}/{inner_rel}"
                        exp_sha: str | None = None
                        if top_sums is not None:
                            if srel not in top_sums:
                                raise ValueError(f"unlisted source file {srel!r} missing from {src_dir / SHA256SUMS_FILENAME}")
                            exp_sha = top_sums[srel]
                        if local_sums is not None:
                            if inner_rel not in local_sums:
                                raise ValueError(f"unlisted source file {inner_rel!r} missing from {src_sub}/{SHA256SUMS_FILENAME}")
                            if exp_sha is not None and exp_sha != local_sums[inner_rel]:
                                raise ValueError(f"conflicting {SHA256SUMS_FILENAME} digests for {srel!r}")
                            exp_sha = local_sums[inner_rel]
                        copied_sha = _stage_rel_file_nofollow(src_dir, srel, in_stage_dfd, drel, expected_sha256=exp_sha)
                        if drel in incoming_map and incoming_map[drel] != copied_sha:
                            raise ValueError(f"conflicting incoming artifact digest for {drel!r}")
                        incoming_map[drel] = copied_sha
                        staged_model_rels.append(drel)
                    _verify_loadable_model_files(in_stage_dir, dst_sub, staged_model_rels, m)
                    staged_models.append(m["model_id"])
            else:
                if any(os.environ.get(k, "").strip().lower() in ("1", "true", "yes") for k in ("HF_HUB_OFFLINE", "MEDCARE_OFFLINE")):
                    raise RuntimeError("cannot run --from-upstream while HF_HUB_OFFLINE or MEDCARE_OFFLINE is enabled; pass --source-root")
                models_to_dl = [m for m in cand_models if (not m.get("optional")) or include_optional or bool(model_filter)]
                skipped_optional = list(dict.fromkeys([*excluded_policy_models, *[m["model_id"] for m in cand_models if m not in models_to_dl]]))
                for m in models_to_dl:
                    up_ok, _prov, _eff = _model_upstream_download_info(m)
                    if not up_ok:
                        raise ValueError(
                            f"model {m['model_id']!r} ({m['upstream']} @ {m['pinned_revision']}) has no direct upstream weight "
                            "bundle endpoint; pre-stage verified weights and pass --source-root <dir>"
                        )
                if dst_dir.exists():
                    pre_dfd = _open_dir_fd_strict_nofollow(dst_dir, create=False)
                    try:
                        with _flock_in_dir_fd(pre_dfd, MODELS_LOCK_FILENAME, mode=0o644):
                            cur_dst = assert_strict_dir_no_symlinks(dst_dir, expand_user=False)
                            if _read_manifest_file_strict_perms(cur_dst, MODELS_MANIFEST_FILENAME) is not None:
                                verify_model_root_manifest(cur_dst, _lock_held=True)
                            elif _scan_model_root_regular_files_nofollow(cur_dst):
                                raise ValueError(
                                    f"target model root {cur_dst} contains unverified files without {MODELS_MANIFEST_FILENAME}; "
                                    "refusing to install over unverified directory"
                                )
                    finally:
                        os.close(pre_dfd)
                hf_tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip() or None
                with tempfile.TemporaryDirectory(prefix="mcpack_dl_") as tmp_dl_s:
                    tmp_dl = Path(tmp_dl_s)
                    os.chmod(tmp_dl, 0o700)
                    for m in models_to_dl:
                        dst_sub = _preferred_target_subdir(m)
                        m_dl_dir = tmp_dl / dst_sub
                        m_dl_dir.mkdir(parents=True, exist_ok=True)
                        _download_model_from_upstream(m, m_dl_dir, hf_token=hf_tok)
                        rel_files = _scan_rel_subtree_files_nofollow(tmp_dl, dst_sub)
                        if not rel_files:
                            raise RuntimeError(f"upstream download produced zero verifiable files for {m['model_id']}")
                        staged_model_rels = []
                        for r_f in rel_files:
                            copied_sha = _stage_rel_file_nofollow(tmp_dl, r_f, in_stage_dfd, r_f)
                            if r_f in incoming_map and incoming_map[r_f] != copied_sha:
                                raise ValueError(f"conflicting incoming artifact digest for {r_f!r}")
                            incoming_map[r_f] = copied_sha
                            staged_model_rels.append(r_f)
                        _verify_loadable_model_files(in_stage_dir, dst_sub, staged_model_rels, m)
                        staged_models.append(m["model_id"])
                sums_verified = True
        finally:
            os.close(in_stage_dfd)

        staged_files_count = len(incoming_map)

        # Phase 2: Acquire exclusive persistent flock inside target_root, re-read live manifest, check conflicts, publish, and enable atomically.
        dst_root_dfd = _open_dir_fd_strict_nofollow(dst_dir, create=True, mode=0o755)
        try:
            with _flock_in_dir_fd(dst_root_dfd, MODELS_LOCK_FILENAME, mode=0o644):
                checked_dst = assert_strict_dir_no_symlinks(dst_dir, expand_user=False)
                dfd_st, path_st = os.fstat(dst_root_dfd), checked_dst.lstat()
                if (dfd_st.st_dev, dfd_st.st_ino) != (path_st.st_dev, path_st.st_ino):
                    raise ValueError(f"concurrent directory replacement detected on {checked_dst}")
                existing_packs: list[str] = []
                existing_files_map: dict[str, str] = {}
                existing_mf_raw = _read_manifest_file_strict_perms(checked_dst, MODELS_MANIFEST_FILENAME)
                if existing_mf_raw is not None:
                    verify_model_root_manifest(checked_dst, _lock_held=True)
                    existing_doc = json.loads(existing_mf_raw.decode("utf-8"))
                    existing_packs = [x for x in (existing_doc.get("verified_packs") or []) if isinstance(x, str)]
                    existing_files_map = {Path(k).as_posix(): v.lower() for k, v in (existing_doc.get("files") or {}).items()}
                elif _read_manifest_file_strict_perms(checked_dst, MODELS_LEDGER_FILENAME) is not None:
                    raise ValueError(
                        f"refusing to mutate {MODELS_LEDGER_FILENAME}-managed root {checked_dst}; "
                        "specify a dedicated --target-root directory"
                    )
                elif _scan_model_root_regular_files_nofollow(checked_dst):
                    raise ValueError(
                        f"target model root {checked_dst} contains unverified files without {MODELS_MANIFEST_FILENAME}; "
                        "refusing to install over unverified directory"
                    )

                for drel, new_sha in sorted(incoming_map.items()):
                    if drel in existing_files_map and existing_files_map[drel] != new_sha:
                        raise ValueError(f"conflicting existing artifact digest for {drel!r} in target model root")

                merged_packs = list(dict.fromkeys([*existing_packs, pk["id"]]))
                expected_merged_files = dict(sorted({**existing_files_map, **incoming_map}.items()))
                pre_dirs = {
                    p.relative_to(checked_dst).as_posix()
                    for p in checked_dst.rglob("*")
                    if not p.is_symlink() and p.is_dir()
                }
                written_rels: list[str] = []
                manifest_attempted = False
                try:
                    for drel, new_sha in sorted(incoming_map.items()):
                        if drel not in existing_files_map:
                            written_rels.append(drel)
                            _stage_rel_file_nofollow(in_stage_dir, drel, dst_root_dfd, drel, expected_sha256=new_sha)
                    manifest_attempted = True
                    mf_payload = write_models_manifest(checked_dst, pack_ids=merged_packs, _lock_held=True)
                    if mf_payload["files"] != expected_merged_files:
                        raise ValueError("published manifest file map mismatch after atomic merge")
                    verified_target = validate_model_root(checked_dst, pack_id=pk["id"], _lock_held=True)
                    assert verified_target is not None
                except Exception:
                    if manifest_attempted:
                        if existing_mf_raw is not None:
                            with contextlib.suppress(Exception):
                                _atomic_write_in_dir_fd(
                                    dst_root_dfd,
                                    MODELS_MANIFEST_FILENAME,
                                    existing_mf_raw,
                                    mode=0o644,
                                    best_effort_sync=True,
                                )
                        else:
                            with contextlib.suppress(FileNotFoundError):
                                os.unlink(MODELS_MANIFEST_FILENAME, dir_fd=dst_root_dfd)
                            with contextlib.suppress(OSError):
                                os.fsync(dst_root_dfd)
                    for wrel in reversed(written_rels):
                        with contextlib.suppress(FileNotFoundError):
                            (checked_dst / wrel).unlink()
                    cur_dirs = {
                        p.relative_to(checked_dst).as_posix()
                        for p in checked_dst.rglob("*")
                        if not p.is_symlink() and p.is_dir()
                    }
                    for drel in sorted(cur_dirs - pre_dirs, key=lambda r: (-r.count("/"), r)):
                        with contextlib.suppress(OSError):
                            (checked_dst / drel).rmdir()
                    raise

                en_res = (
                    enable_pack(
                        repo_dir,
                        pk["id"],
                        profile=eff_prof,
                        allow_noncommercial=allow_noncommercial,
                        accept_gated_terms=accept_gated_terms,
                        commercial_only=eff_commercial_only,
                        model_root=verified_target,
                        _model_root_lock_held=True,
                    )
                    if enable
                    else None
                )
        finally:
            os.close(dst_root_dfd)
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
    return _sanitize_obj(out)


_CPU_SUBPROCESS_ADAPTER_SCRIPT = r"""
import errno, importlib.util, json, math, os, socket, sys
from pathlib import Path

_orig_socket = socket.socket
class _OfflineBlockedSocket(_orig_socket):
    def connect(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError(errno.ENETUNREACH, "MedCare offline pack adapter forbids network socket connect")
        return super().connect(*a, **kw)
    def connect_ex(self, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            return errno.ENETUNREACH
        return super().connect_ex(*a, **kw)
socket.socket = _OfflineBlockedSocket
socket.create_connection = lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.ENETUNREACH, "offline adapter network disabled"))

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
model_target = req.get("model_dir")
if not model_target or not os.path.isdir(model_target):
    raise ValueError("verified local model_dir required for offline CPU subprocess adapter")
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
    last_h = out.last_hidden_state if hasattr(out, "last_hidden_state") else out[0]
    cls_vec = last_h[:, 0, :]
    raw_rows = cls_vec.detach().cpu().tolist() if hasattr(cls_vec, "detach") else (cls_vec.tolist() if hasattr(cls_vec, "tolist") else [list(r) for r in cls_vec])
    norm_vecs = []
    for row in raw_rows:
        f_row = [float(v) for v in row]
        nrm = math.sqrt(sum(v * v for v in f_row)) or 1.0
        norm_vecs.append([round(v / nrm, 6) for v in f_row])
    dim = len(norm_vecs[0]) if norm_vecs else 0
    sim_mat = [
        [round(sum(a * b for a, b in zip(v_i, v_j)), 6) for v_j in norm_vecs]
        for v_i in norm_vecs
    ]
    res = {
        "texts_encoded": len(texts),
        "embedding_dim": dim,
        "embeddings": norm_vecs,
        "cosine_similarity": sim_mat,
    }
else:
    raise ValueError(f"unsupported CPU adapter action: {action!r}")

sys.stdout.write(json.dumps({
    "ok": True,
    "worker_pid": os.getpid(),
    "offline_guard": "best_effort_env_and_python_socket",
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


def _is_nifti_filename(p: Path) -> bool:
    low = p.name.lower()
    return low.endswith(".nii.gz") or low.endswith(".nii")


def _validate_input_for_kind(
    input_kind: str,
    in_spec: str | None,
    in_file: Path | None,
    profile_dir: Path,
) -> None:
    if input_kind == "workspace_records":
        return
    if in_spec is None:
        raise ValueError(f"--input is required for input_kind={input_kind!r}")
    is_tok_ser = in_file is None and bool(_TOKEN_SERIES_RE.match(in_spec))
    if input_kind == "audio_file":
        if in_file is None or in_file.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"audio action requires an audio file ({sorted(AUDIO_EXTS)}), got {in_spec!r}")
    elif input_kind == "text_or_json":
        if in_file is None or in_file.suffix.lower() not in TEXT_INPUT_EXTS:
            raise ValueError(f"text/RAG action requires a text or JSON file ({sorted(TEXT_INPUT_EXTS)}), got {in_spec!r}")
    elif input_kind == "inbox_image":
        inbox_root = profiles.assert_no_symlinks_in_relpath(profile_dir, "inbox")
        if in_file is None or not in_file.is_relative_to(inbox_root) or in_file.suffix.lower() not in IMAGE_FILE_EXTS:
            raise ValueError(
                f"inbox OCR/VLM action strictly requires an image ({sorted(IMAGE_FILE_EXTS)}) inside {inbox_root}, got {in_spec!r}"
            )
    elif input_kind == "image_file":
        if in_file is None or in_file.suffix.lower() not in IMAGE_FILE_EXTS:
            raise ValueError(f"image action requires a raster image file ({sorted(IMAGE_FILE_EXTS)}), got {in_spec!r}")
    elif input_kind == "dicom_frame_or_image":
        if not is_tok_ser and (in_file is None or in_file.suffix.lower() not in IMAGE_FILE_EXTS):
            raise ValueError(f"2D radiograph action requires <token>:<series> or an image file ({sorted(IMAGE_FILE_EXTS)}), got {in_spec!r}")
    elif input_kind in ("dicom_series_or_nifti", "nifti_volume", "dicom_or_nifti"):
        if not is_tok_ser and (in_file is None or not _is_nifti_filename(in_file)):
            raise ValueError(f"3D imaging action requires <token>:<series> or a .nii/.nii.gz volume, got {in_spec!r}")
    elif input_kind == "image_or_nifti":
        if not is_tok_ser and (in_file is None or (in_file.suffix.lower() not in IMAGE_FILE_EXTS and not _is_nifti_filename(in_file))):
            raise ValueError(f"action requires <token>:<series>, image, or .nii/.nii.gz input, got {in_spec!r}")
    elif input_kind == "image_or_text":
        allowed = IMAGE_FILE_EXTS | TEXT_INPUT_EXTS
        if in_file is None or in_file.suffix.lower() not in allowed:
            raise ValueError(f"multimodal action requires an image or text/JSON file, got {in_spec!r}")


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
    """Build scrubbed child environment respecting personal-use default and commercial-only overrides."""
    sub_env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
    sub_env["HF_HUB_OFFLINE"] = "1"
    sub_env["TRANSFORMERS_OFFLINE"] = "1"
    sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if allow_nc and is_noncommercial_env_enabled():
        sub_env["MEDCARE_ALLOW_NONCOMMERCIAL"] = "1"
        sub_env.pop("MEDCARE_COMMERCIAL_ONLY", None)
    else:
        sub_env["MEDCARE_ALLOW_NONCOMMERCIAL"] = "0"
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
    allow_noncommercial: bool | None = None,
    accept_gated_terms: bool | None = None,
    commercial_only: bool = False,
) -> dict:
    pol_info = _resolve_license_policy(
        allow_noncommercial=allow_noncommercial,
        accept_gated_terms=accept_gated_terms,
        commercial_only=commercial_only,
    )
    eff_allow_nc = pol_info["eff_allow_nc"]
    eff_accept_gt = pol_info["eff_accept_gt"]
    eff_commercial_only = pol_info["commercial_only"]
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
            "contains_gated_terms": pk["contains_gated_terms"],
            "python_packages": pk["python_packages"],
            "actions_count": len(act_items),
            "actions": act_items,
        }
        if eff_prof is not None:
            out_ls["profile"] = eff_prof
        return _sanitize_obj(out_ls)

    if pk["id"] not in st["enabled_packs"]:
        raise PermissionError(
            f"pack {pk['id']!r} is disabled for workspace {repo_dir}; enable it first via `medcare pack enable`"
        )

    sel_model = _match_model_in_list(actions, model) if (model and str(model).strip()) else actions[0]
    if sel_model is None:
        valid_ids = [a["model_id"] for a in actions]
        raise ValueError(f"unknown --model {model!r} for pack {pk['id']!r}; choose from {valid_ids}")

    ws_pcfg = st["pack_configs"].get(pk["id"]) or {}
    ws_co = (st.get("commercial_only") is True) or (ws_pcfg.get("commercial_only") is True)
    ws_nc_forbidden = (
        ws_co
        or (st.get("allow_noncommercial") is False)
        or (ws_pcfg.get("allow_noncommercial") is False)
        or (ws_pcfg.get("noncommercial_permitted") is False)
    )
    ws_gt_forbidden = (
        (st.get("accept_gated_terms") is False)
        or (ws_pcfg.get("accept_gated_terms") is False)
        or (ws_pcfg.get("gated_terms_permitted") is False)
    )
    if ws_co:
        eff_commercial_only = True
    if ws_nc_forbidden:
        eff_allow_nc = False
    if ws_gt_forbidden:
        eff_accept_gt = False
    eff_policy = (
        "commercial_only"
        if eff_commercial_only
        else ("explicit_restricted" if (not eff_allow_nc or not eff_accept_gt) else "personal_noncommercial_default")
    )

    disp = sel_model["dispatch"]
    needs_nc = (
        sel_model["license_classification"] == "non_commercial_research_only"
        or disp["action"] in NONCOMMERCIAL_DISPATCH_ACTIONS
    )
    if needs_nc:
        require_state_noncommercial_opt_in(state_dir, pk["id"], expected_profile=eff_prof, strict_profile=True)
        if not eff_allow_nc or not is_noncommercial_env_enabled():
            raise PermissionError(
                f"pack {pk['id']!r} / model {sel_model['model_id']!r} is non-commercial research only and blocked by commercial-only policy"
            )

    needs_gt = sel_model["license_classification"] == "gated_terms_required"
    if needs_gt:
        require_state_gated_terms_opt_in(state_dir, pk["id"], expected_profile=eff_prof, strict_profile=True)
        if not eff_accept_gt:
            raise PermissionError(
                f"pack {pk['id']!r} / model {sel_model['model_id']!r} requires --accept-gated-terms on `medcare pack run`"
            )

    raw_mroot = (
        str(model_root).strip()
        if (model_root is not None and str(model_root).strip() != "")
        else str((st["pack_configs"].get(pk["id"]) or {}).get("model_root") or os.environ.get("MEDCARE_MODEL_ROOT", "")).strip()
    )
    verified_mroot = validate_model_root(raw_mroot, pack_id=pk["id"]) if raw_mroot else None
    verified_inventory = verify_model_root_manifest(Path(verified_mroot), pack_id=pk["id"])["verified_relpaths"] if verified_mroot else None
    resolved_model_dir: str | None = None
    if verified_mroot and sel_model["pinned_revision"] != "builtin" and sel_model["model_id"] != "RapidAI/RapidOCR":
        loc = _locate_model_in_root_nofollow(Path(verified_mroot), sel_model, verified_inventory=verified_inventory)
        if loc is not None:
            _verify_loadable_model_files(Path(verified_mroot), loc[0], loc[2], sel_model)
            resolved_model_dir = str(Path(verified_mroot) / loc[0])

    input_kind = disp.get("input_kind", "file")
    eff_task = str(task or "").strip() or disp.get("default_task")
    in_spec, in_file = _resolve_input_spec_no_symlinks(input_path or "", pdir) if (input_path and str(input_path).strip()) else (None, None)
    if in_spec is not None:
        _validate_input_for_kind(input_kind, in_spec, in_file, pdir)
    out_file = _validate_prospective_path_no_symlinks(output_path, allow_inside_engine=False) if (output_path and str(output_path).strip()) else None
    is_seg_action = disp["action"] in ("totalseg", "monai_pancreas_tumor", "nnunet_panorama", "nnunet_panther_mr", "cli_totalspineseg", "cli_nnunet_predict")
    if out_file is not None and not is_seg_action and out_file.name.lower().endswith((".tar.gz", ".tgz", ".nii.gz", ".nii")):
        raise ValueError(f"--output for non-segmentation action {disp['action']!r} must be a JSON receipt file path, got {out_file.name!r}")

    verified_rev: str | None = (
        "builtin" if sel_model["pinned_revision"] == "builtin"
        else (sel_model["pinned_revision"] if resolved_model_dir is not None else None)
    )
    ws_explicit_nc_opt_in = (not ws_nc_forbidden) and (ws_pcfg.get("explicit_allow_noncommercial") is True)
    ws_explicit_gt_opt_in = (not ws_gt_forbidden) and (ws_pcfg.get("explicit_accept_gated_terms") is True)
    nc_opt_in_prov = (
        "restricted"
        if ws_nc_forbidden
        else (
            ("explicit_cli_flag" if ws_pcfg["explicit_allow_noncommercial"] else "personal_default_no_flag")
            if isinstance(ws_pcfg.get("explicit_allow_noncommercial"), bool)
            else ("unverified_legacy_state" if ws_pcfg.get("allow_noncommercial") is True else "personal_default_no_flag")
        )
    )
    gt_opt_in_prov = (
        "restricted"
        if ws_gt_forbidden
        else (
            ("explicit_cli_flag" if ws_pcfg["explicit_accept_gated_terms"] else "personal_default_no_flag")
            if isinstance(ws_pcfg.get("explicit_accept_gated_terms"), bool)
            else ("unverified_legacy_state" if ws_pcfg.get("accept_gated_terms") is True else "personal_default_no_flag")
        )
    )
    explicit_nc_env = os.environ.get("MEDCARE_ALLOW_NONCOMMERCIAL", "").strip().lower() in _TRUTHY_ENV_VALUES
    base_receipt = {
        "schema": RUN_RECEIPT_SCHEMA,
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "model_id": sel_model["model_id"],
        "catalog_pinned_revision": sel_model["pinned_revision"],
        "pinned_revision": sel_model["pinned_revision"],
        "verified_revision": verified_rev,
        "spdx_license": sel_model["spdx_license"],
        "license_classification": sel_model["license_classification"],
        "dispatch_mode": disp["mode"],
        "action": disp["action"],
        "input_kind": input_kind,
        "task": eff_task,
        "verified_model_root": verified_mroot,
        "resolved_model_dir": resolved_model_dir,
        "input": in_spec,
        "output": str(out_file) if out_file else None,
        "python_packages": pk["python_packages"],
        "license_gate": {
            "effective_license_policy": eff_policy,
            "policy_mode": eff_policy,
            "personal_noncommercial_default": eff_policy == "personal_noncommercial_default",
            "commercial_only": eff_commercial_only,
            "noncommercial_required": needs_nc,
            "noncommercial_permitted": bool(eff_allow_nc) and is_noncommercial_env_enabled(),
            "workspace_noncommercial_opt_in": ws_explicit_nc_opt_in,
            "cli_allow_noncommercial": pol_info["explicit_allow_nc"],
            "gated_terms_required": needs_gt,
            "gated_terms_permitted": bool(eff_accept_gt),
            "workspace_gated_terms_opt_in": ws_explicit_gt_opt_in,
            "cli_accept_gated_terms": pol_info["explicit_accept_gt"],
            "workspace_opt_in_provenance": {
                "noncommercial": nc_opt_in_prov,
                "gated_terms": gt_opt_in_prov,
            },
            "upstream_terms_verified": False,
            "worker_env_required": None,
            "local_host_noncommercial_env_set": explicit_nc_env,
            "local_noncommercial_permitted": is_noncommercial_env_enabled(),
        },
    }
    if eff_prof is not None:
        base_receipt["profile"] = eff_prof

    if dry_run:
        return _sanitize_obj(dict(
            base_receipt,
            status="DRY_RUN",
            exit_code=PACK_EXIT_OK,
            remote_readiness="unchecked_in_dry_run",
        ))

    _validate_input_for_kind(input_kind, in_spec, in_file, pdir)

    if disp["mode"] == "builtin_core":
        if needs_nc and not is_noncommercial_env_enabled():
            raise PermissionError("non-commercial run blocked on local host: set MEDCARE_ALLOW_NONCOMMERCIAL=1")
        from . import clinical
        doc_paths = sync.docs_on_disk(pdir)
        files = {dp: profiles.assert_no_symlinks_in_relpath(pdir, dp).read_text(encoding="utf-8") for dp in doc_paths}
        ov = clinical.clinical_overview(files, "working-tree")
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=False,
            model_source="builtin_engine",
            result={"labs_total_rows": ov.get("labs_summary", {}).get("total_rows", 0), "documents_loaded": len(files)},
        )
    elif disp["mode"] == "builtin_cpu_ocr":
        assert in_file is not None
        if importlib.util.find_spec("rapidocr_onnxruntime") is None:
            return _sanitize_obj(dict(
                base_receipt,
                status="RUNTIME_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                missing_runtime=["rapidocr_onnxruntime"],
                diagnostic="Optional CPU OCR runtime `rapidocr-onnxruntime` is not installed; install via `pip install rapidocr-onnxruntime==1.4.4`.",
            ))
        from . import intake_local
        txt = intake_local._ocr_image_bytes(in_file.read_bytes(), in_file.suffix.lower())
        cands = intake_local.extract_candidate_lab_rows(txt)
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=False,
            model_source="upstream_package_loader",
            verified_revision=None,
            result={"extracted_chars": len(txt), "candidate_lab_rows_count": len(cands), "candidate_lab_rows": cands},
        )
    elif disp["mode"] == "subprocess_cpu":
        if needs_nc and not is_noncommercial_env_enabled():
            raise PermissionError("non-commercial run blocked on local host: set MEDCARE_ALLOW_NONCOMMERCIAL=1")
        assert in_file is not None
        if resolved_model_dir is None:
            raise ValueError(
                f"offline CPU execution of {sel_model['model_id']!r} requires a verified local model directory "
                "(pass --model-root <verified_dir> or install with `medcare pack install ... --enable`)"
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
        try:
            proc = subprocess.run(
                [adapter_py, "-B", "-c", _CPU_SUBPROCESS_ADAPTER_SCRIPT],
                input=json.dumps(req_obj).encode("utf-8"),
                env=_clean_subprocess_env(allow_nc=(needs_nc and eff_allow_nc), verified_mroot=verified_mroot),
                capture_output=True,
                timeout=300,
                check=False,
            )
        except Exception as exc:
            return _sanitize_obj(dict(
                base_receipt,
                status="ADAPTER_FAILED",
                exit_code=PACK_EXIT_ADAPTER_FAILED,
                diagnostic=_sanitize_and_truncate(f"Failed to execute isolated CPU subprocess adapter: {exc}"),
            ))
        if proc.returncode == PACK_EXIT_RUNTIME_UNAVAILABLE:
            try:
                err_doc = json.loads(proc.stdout.decode("utf-8", errors="replace")) if proc.stdout else {}
            except Exception:
                err_doc = {}
            miss = (err_doc.get("missing_modules") if isinstance(err_doc, dict) else None) or disp.get("runtime_modules") or []
            return _sanitize_obj(dict(
                base_receipt,
                status="RUNTIME_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                adapter_pid=err_doc.get("worker_pid") if isinstance(err_doc, dict) else None,
                missing_runtime=miss,
                diagnostic=(
                    f"Optional CPU pack runtime {miss} is not installed in {adapter_py}. "
                    f"Install packages {pk['python_packages']} in an isolated venv and set MEDCARE_PACK_PYTHON."
                ),
            ))
        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")
            stderr_tail = _sanitize_and_truncate(raw_err, limit=400, tail=True)
            return _sanitize_obj(dict(
                base_receipt,
                status="ADAPTER_FAILED",
                exit_code=PACK_EXIT_ADAPTER_FAILED,
                diagnostic=f"Isolated CPU subprocess adapter exited {proc.returncode}: {stderr_tail}",
            ))
        try:
            child = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            if not isinstance(child, dict) or not child.get("ok"):
                raise RuntimeError("malformed CPU adapter response payload")
        except Exception as exc:
            return _sanitize_obj(dict(
                base_receipt,
                status="ADAPTER_FAILED",
                exit_code=PACK_EXIT_ADAPTER_FAILED,
                diagnostic=_sanitize_and_truncate(f"Invalid JSON response from CPU subprocess adapter: {exc}"),
            ))
        receipt = dict(
            base_receipt,
            status="SUCCEEDED",
            exit_code=PACK_EXIT_OK,
            isolated_subprocess=True,
            model_source="verified_local_model_root",
            adapter_pid=child.get("worker_pid"),
            offline_guard=child.get("offline_guard", "best_effort_env_and_python_socket"),
            result=child.get("result") or {},
        )
    else:
        from . import plugin_loader
        avail = plugin_loader.discover_plugins()
        if "gpu" not in avail:
            return _sanitize_obj(dict(
                base_receipt,
                status="GPU_WORKER_UNAVAILABLE",
                exit_code=PACK_EXIT_RUNTIME_UNAVAILABLE,
                missing_runtime=["plugins/gpu"],
                diagnostic="Optional GPU plugin directory (`plugins/gpu`) not found.",
            ))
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
            output_file=out_file,
            verified_model_root=verified_mroot,
            resolved_model_dir=resolved_model_dir,
            needs_noncommercial=needs_nc,
            allow_noncommercial=eff_allow_nc,
            commercial_only=eff_commercial_only,
            adapter_python=_resolve_adapter_python(),
            sub_env=_clean_subprocess_env(allow_nc=(needs_nc and eff_allow_nc), verified_mroot=verified_mroot),
        )
        if int(gpu_res.get("exit_code", 0)) != PACK_EXIT_OK:
            return _sanitize_obj(dict(base_receipt, **gpu_res))
        receipt = dict(base_receipt, **gpu_res)

    clean_receipt = _sanitize_obj(receipt)
    if out_file is not None and clean_receipt.get("exit_code") == PACK_EXIT_OK:
        if not clean_receipt.get("output_written_binary"):
            _atomic_write_file_nofollow(
                out_file,
                (json.dumps(clean_receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                mode=0o600,
            )
    return clean_receipt


def format_pack_manifest(res: dict) -> str:
    res = _sanitize_obj(res)
    return (
        f"Verified model root manifest written: {res['manifest_file']}\n"
        f"  Verified packs: {', '.join(res['verified_packs'])}\n"
        f"  Verified files: {res['verified_files_count']}"
    )


def format_pack_install(res: dict) -> str:
    res = _sanitize_obj(res)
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
            up_tag = "" if m["upstream_download_supported"] else " [requires --source-root]"
            lines.append(f"    - {m['model_id']}{opt}{up_tag} @ {m['pinned_revision']} ({m['spdx_license']}) -> {m['target_path']}")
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
    res = _sanitize_obj(res)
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
    if res.get("remote_readiness"):
        lines.append(f"  Remote readiness: {res['remote_readiness']}")
    if res.get("artifact_path"):
        lines.append(f"  Segmentation artifact: {res['artifact_path']} (sha256={res.get('artifact_sha256', '')[:16]}...)")
    if res.get("diagnostic"):
        lines.append(f"  Diagnostic: {res['diagnostic']}")
    if res.get("output") and res["exit_code"] == PACK_EXIT_OK and res["status"] == "SUCCEEDED":
        lines.append(f"  Output written: {res['output']}")
    return "\n".join(lines)
