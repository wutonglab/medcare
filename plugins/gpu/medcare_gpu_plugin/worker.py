"""Stateless, Zero-PHI GPU coprocessor worker (runs on NVIDIA DGX Spark or any CUDA node over restricted SSH stdio).

Checkpoint Integrity Contract:
  - Qwen2.5-VL loads strictly from local `.safetensors` shards (`use_safetensors=True, local_files_only=True`).
  - MONAI DiNTS loads strictly from verified `.json`/`.safetensors` or `weights_only=True` checkpoints.
  - Because upstream nnU-Net v2.8.0 (`nnUNetPredictor`) deserializes `.pth` checkpoints via PyTorch pickle,
    ALL `.pth`/`.pt` checkpoints (PANORAMA, PANTHER, MONAI `.pt`, and shared TotalSegmentator `.pth` weights)
    MUST pass cryptographic SHA-256 verification against a non-world-writable `medcare_models_manifest.json`
    inside a symlink-free validated model root before downstream loading is permitted.
"""
import contextlib, errno, hashlib, io, json, os, platform, re, shutil, stat, statistics, struct, subprocess, sys, tarfile, tempfile, zipfile
from pathlib import Path

ALLOWED_TASKS = {
    "total", "total_mr", "liver_vessels", "liver_segments", "liver_segments_mr",
    "lung_nodules", "lung_vessels", "pleural_pericard_effusion", "pleural_pericardial_effusion",
    "tissue_types", "tissue_types_mr", "body", "body_mr", "vertebrae_mr",
    "vertebrae_body", "teeth", "craniofacial_structures",
}
TOTALSEG_CLI_TASK_ALIASES = {
    "pleural_pericardial_effusion": "pleural_pericard_effusion",
}
# Tasks in TotalSegmentator v2.18.0 `commercial_models` (map_to_binary.py:852-858) require a separate upstream license key
# and are NOT downloaded by default --prewarm-weights.
LICENSED_TOTALSEG_TASKS = frozenset({"tissue_types", "tissue_types_mr"})
OPEN_PREWARM_TOTALSEG_TASKS = (
    "total", "total_mr", "body", "body_mr", "liver_vessels", "liver_segments", "liver_segments_mr",
    "lung_nodules", "lung_vessels", "pleural_pericard_effusion", "vertebrae_mr",
    "vertebrae_body", "craniofacial_structures", "teeth",
)
# Exact open/unlicensed dataset IDs required by OPEN_PREWARM_TOTALSEG_TASKS (default + --fast + 6mm/3mm crop models) in v2.18.0:
OPEN_PREWARM_TASK_IDS = (
    291, 292, 293, 294, 295, 297, 298, 299, 300,
    850, 851, 852, 597, 598, 8, 570, 576, 913, 117, 315, 756, 305, 115, 113,
)
FAST_ALLOWED_TASKS = {"total", "total_mr", "body", "body_mr", "lung_vessels", "vertebrae_mr"}
ROI_SUBSET_ALLOWED_TASKS = {"total", "total_mr"}
NONCOMMERCIAL_WORKER_ACTIONS = {"nnunet_panorama", "vlm_dual_ocr"}
MODELS_MANIFEST_FILENAME = "medcare_models_manifest.json"
MODELS_LOCK_FILENAME = ".medcare_models.lock"
MANIFEST_SCHEMA = "medcare-models-manifest.v1"
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")

_CROP_CT_6MM = (298, "nnUNetTrainer_4000epochs_NoMirroring", "nnUNetPlans", "3d_fullres", (0,))
_CROP_CT_3MM = (297, "nnUNetTrainer_4000epochs_NoMirroring", "nnUNetPlans", "3d_fullres", (0,))
_CROP_MR_3MM = (852, "nnUNetTrainer_2000epochs_NoMirroring", "nnUNetPlans", "3d_fullres", (0,))

# Exact (task_id, trainer, plans, model, folds) tuples per TotalSegmentator v2.18.0 map_tasks_config.py + python_api.py
TOTALSEG_TASK_SPECS: dict[tuple[str, bool], tuple[tuple[int, str, str, str, tuple[int, ...] | None], ...]] = {
    ("total", False): tuple((tid, "nnUNetTrainerNoMirroring", "nnUNetPlans", "3d_fullres", (0,)) for tid in (291, 292, 293, 294, 295)),
    ("total", True): (_CROP_CT_3MM,),
    ("total_mr", False): tuple((tid, "nnUNetTrainer_2000epochs_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)) for tid in (850, 851)),
    ("total_mr", True): (_CROP_MR_3MM,),
    ("body", False): ((299, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", (0,)),),
    ("body", True): ((300, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", (0,)),),
    ("body_mr", False): ((597, "nnUNetTrainer_DASegOrd0", "nnUNetPlans", "3d_fullres", (0,)),),
    ("body_mr", True): ((598, "nnUNetTrainer_DASegOrd0", "nnUNetPlans", "3d_fullres", (0,)),),
    ("liver_vessels", False): ((8, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", (0,)), _CROP_CT_6MM),
    ("liver_segments", False): ((570, "nnUNetTrainerNoMirroring", "nnUNetPlans", "3d_fullres", (0,)), _CROP_CT_6MM),
    ("liver_segments_mr", False): ((576, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)), _CROP_MR_3MM),
    ("lung_nodules", False): ((913, "nnUNetTrainer_MOSAIC_1k_QuarterLR_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)), _CROP_CT_6MM),
    ("lung_vessels", False): ((117, "nnUNetTrainerSkeletonRecall", "nnUNetPlans", "3d_fullres", (0,)), _CROP_CT_3MM),
    ("lung_vessels", True): ((117, "nnUNetTrainerSkeletonRecall", "nnUNetPlans", "3d_fullres", (0,)), _CROP_CT_3MM),
    ("pleural_pericard_effusion", False): ((315, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", None), _CROP_CT_6MM),
    ("pleural_pericardial_effusion", False): ((315, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", None), _CROP_CT_6MM),
    ("tissue_types", False): ((481, "nnUNetTrainer", "nnUNetPlans", "3d_fullres", (0,)),),
    ("tissue_types_mr", False): ((925, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)),),
    ("vertebrae_mr", False): ((756, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)),),
    ("vertebrae_mr", True): ((756, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)),),
    ("vertebrae_body", False): ((305, "nnUNetTrainer_DASegOrd0", "nnUNetPlans", "3d_fullres", (0,)),),
    ("craniofacial_structures", False): (
        (115, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)),
        _CROP_CT_6MM,
    ),
    ("teeth", False): (
        (113, "nnUNetTrainer_onlyMirror01", "nnUNetPlans", "3d_lowres_high", (0,)),
        (115, "nnUNetTrainer_DASegOrd0_NoMirroring", "nnUNetPlans", "3d_fullres", (0,)),
        _CROP_CT_6MM,
    ),
}
TASK_WEIGHT_IDS: dict[str, tuple[int, ...]] = {
    tname: tuple(spec[0] for spec in TOTALSEG_TASK_SPECS[(tname, False)])
    for tname in sorted(ALLOWED_TASKS)
}


def validate_totalseg_options(
    task: str,
    fast: bool = False,
    roi_subset: list[str] | None = None,
) -> list[str]:
    if task not in ALLOWED_TASKS:
        raise ValueError(f"unsupported segmentation task: {task}")
    if fast and task not in FAST_ALLOWED_TASKS:
        raise ValueError(f"TotalSegmentator v2.18.0 task {task!r} does not support fast=True (--fast)")
    if roi_subset is not None:
        if not isinstance(roi_subset, list):
            raise ValueError("roi_subset must be a list of structure names")
        if roi_subset and task not in ROI_SUBSET_ALLOWED_TASKS:
            raise ValueError(
                f"TotalSegmentator v2.18.0 task {task!r} does not support roi_subset "
                f"(supported only on {sorted(ROI_SUBSET_ALLOWED_TASKS)})"
            )
        clean: list[str] = []
        for r in roi_subset:
            if not isinstance(r, str) or not r.strip() or not r.replace("_", "").isalnum():
                raise ValueError(f"invalid roi_subset structure name: {r!r}")
            clean.append(r)
        return clean
    return []


def is_worker_commercial_only() -> bool:
    if os.environ.get("MEDCARE_COMMERCIAL_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("MEDCARE_ALLOW_NONCOMMERCIAL", "").strip().lower() in ("0", "false", "no"):
        return True
    return False


def is_worker_noncommercial_enabled() -> bool:
    return not is_worker_commercial_only()


def require_worker_noncommercial_opt_in(
    action: str,
    caller_acknowledged: bool = True,
    *,
    commercial_only: bool = False,
) -> None:
    if commercial_only or not caller_acknowledged:
        raise PermissionError(
            f"Non-commercial action {action!r} blocked: commercial-only policy enforced by caller"
        )
    if not is_worker_noncommercial_enabled():
        raise PermissionError(
            f"Non-commercial action {action!r} blocked on GPU worker: commercial-only policy enforced "
            "(MEDCARE_COMMERCIAL_ONLY=1 or MEDCARE_ALLOW_NONCOMMERCIAL=0)"
        )


def _assert_strict_dir_no_symlinks(raw_path: str | Path, *, allow_dev_shm: bool = False) -> Path:
    raw_s = str(raw_path or "")
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or (os.name == "nt" and "\\" in raw_s):
        raise ValueError(f"invalid directory path: {raw_path!r}")
    p = Path(raw_s).expanduser()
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
    shm_root = Path("/dev/shm")
    in_allowed_shm = allow_dev_shm and resolved != shm_root and resolved.is_relative_to(shm_root)
    if not in_allowed_shm and (
        resolved == Path("/")
        or any(resolved == Path(sp) or resolved.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev"))
    ):
        raise ValueError(f"unsafe system directory forbidden: {resolved}")
    if not os.access(resolved, os.R_OK | os.X_OK):
        raise ValueError(f"directory is not readable: {resolved}")
    return resolved


def _assert_no_symlinks_rel(base_root: Path, rel_path: str | Path) -> Path:
    if base_root.is_symlink():
        raise ValueError(f"symlink forbidden: {base_root}")
    root_res = base_root.resolve(strict=False)
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    cur = root_res
    for part in rel.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink forbidden in model path: {cur}")
    resolved = cur.resolve(strict=False)
    if resolved != root_res and not resolved.is_relative_to(root_res):
        raise ValueError(f"model path escapes root {root_res}: {rel_path!r}")
    return resolved


def _open_rel_nofollow_fd(base_dir: Path, rel_path: str | Path) -> int:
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
                    raise ValueError(f"symlink or non-directory forbidden in model path: {base_dir / rel}") from exc
                raise
            os.close(dfd)
            dfd = next_dfd
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden in model path: {base_dir / rel}") from exc
            raise
        return ffd
    finally:
        os.close(dfd)


def _read_rel_bytes_nofollow(base_dir: Path, rel_path: str | Path, max_bytes: int = 8_000_000, check_manifest_perms: bool = False) -> bytes | None:
    _assert_no_symlinks_rel(base_dir, rel_path)
    try:
        fd = _open_rel_nofollow_fd(base_dir, rel_path)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {base_dir / rel_path}")
        if check_manifest_perms:
            if st.st_uid not in (0, os.getuid()):
                raise ValueError(f"untrusted manifest owner uid={st.st_uid} on {base_dir / rel_path}")
            if st.st_mode & 0o022:
                raise ValueError(f"manifest must not be group/world writable: {base_dir / rel_path}")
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


def _sha256_rel_nofollow(base_dir: Path, rel_path: str | Path) -> str | None:
    _assert_no_symlinks_rel(base_dir, rel_path)
    try:
        fd = _open_rel_nofollow_fd(base_dir, rel_path)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise ValueError(f"model artifact must be a non-empty regular file: {base_dir / rel_path}")
        h = hashlib.sha256()
        while True:
            buf = os.read(fd, 1024 * 1024)
            if not buf:
                break
            h.update(buf)
        return h.hexdigest()
    finally:
        os.close(fd)


def _load_manifest_map(root: Path, *, required: bool) -> dict[str, str] | None:
    raw_b = _read_rel_bytes_nofollow(root, MODELS_MANIFEST_FILENAME, check_manifest_perms=True)
    if raw_b is None:
        if required:
            raise ValueError(f"model root {root} missing verified {MODELS_MANIFEST_FILENAME}")
        return None
    data = json.loads(raw_b.decode("utf-8"))
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise ValueError(f"invalid {MODELS_MANIFEST_FILENAME} schema in {root}")
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError(f"{MODELS_MANIFEST_FILENAME} in {root} must declare non-empty 'files' map")
    out: dict[str, str] = {}
    for rel_k, sha_v in files.items():
        if not isinstance(rel_k, str) or not isinstance(sha_v, str) or not SHA256_RE.fullmatch(sha_v.lower()):
            raise ValueError(f"invalid manifest entry {rel_k!r} in {root / MODELS_MANIFEST_FILENAME}")
        _assert_no_symlinks_rel(root, rel_k)
        out[Path(rel_k).as_posix()] = sha_v.lower()
    return out


_MUTABLE_TOTALSEG_CONFIG_RELS = frozenset({
    "config.json",
    ".totalsegmentator/config.json",
    "totalsegmentator/config.json",
})


def _is_mutable_totalseg_runtime_file(rel_path: str | Path) -> bool:
    norm = Path(rel_path).as_posix()
    return norm in _MUTABLE_TOTALSEG_CONFIG_RELS or norm.endswith("/.totalsegmentator/config.json")


def _hash_and_verify_artifact_with_stat_nofollow(
    base_dir: Path, rel_path: str | Path
) -> tuple[str, tuple[int, int, int, int]] | None:
    """Open rel_path ONCE via O_RDONLY|O_NOFOLLOW and compute SHA-256 + (for .pth) PyTorch ZIP/CRC + stat signature on that exact fd."""
    _assert_no_symlinks_rel(base_dir, rel_path)
    try:
        fd = _open_rel_nofollow_fd(base_dir, rel_path)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fobj:
        st_before = os.fstat(fobj.fileno())
        if not stat.S_ISREG(st_before.st_mode) or st_before.st_size <= 0:
            raise ValueError(f"model artifact must be a non-empty regular file: {base_dir / rel_path}")
        sig_before = (st_before.st_dev, st_before.st_ino, st_before.st_size, st_before.st_mtime_ns)
        h = hashlib.sha256()
        total_read = 0
        while True:
            buf = fobj.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
            total_read += len(buf)
        if total_read != st_before.st_size:
            raise ValueError(f"concurrent size change during SHA-256 read on {base_dir / rel_path}")
        if str(rel_path).endswith(".pth"):
            fobj.seek(0)
            if not zipfile.is_zipfile(fobj):
                raise ValueError(f"corrupted or truncated PyTorch ZIP checkpoint: {base_dir / rel_path}")
            fobj.seek(0)
            try:
                with zipfile.ZipFile(fobj, "r") as zf:
                    names = zf.namelist()
                    if not names or not any(n == "data.pkl" or n.endswith("/data.pkl") for n in names):
                        raise ValueError(f"invalid PyTorch archive layout (missing data.pkl): {base_dir / rel_path}")
                    bad = zf.testzip()
                    if bad is not None:
                        raise ValueError(f"CRC mismatch on member {bad!r} in PyTorch checkpoint: {base_dir / rel_path}")
            except zipfile.BadZipFile as exc:
                raise ValueError(f"corrupted PyTorch ZIP checkpoint {base_dir / rel_path}: {exc}") from exc
        st_after = os.fstat(fobj.fileno())
        sig_after = (st_after.st_dev, st_after.st_ino, st_after.st_size, st_after.st_mtime_ns)
        if sig_after != sig_before:
            raise ValueError(f"concurrent modification detected while verifying {base_dir / rel_path}")
        return h.hexdigest(), sig_after


def _hash_and_verify_artifact_nofollow(base_dir: Path, rel_path: str | Path) -> str | None:
    res = _hash_and_verify_artifact_with_stat_nofollow(base_dir, rel_path)
    return res[0] if res is not None else None


def _assert_snapshot_entry_unchanged(base_dir: Path, rel_path: str, expected_sig: tuple[int, int, int, int]) -> None:
    _assert_no_symlinks_rel(base_dir, rel_path)
    target = base_dir / rel_path
    try:
        st = target.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"scanned model artifact {rel_path!r} disappeared before manifest publish") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"scanned model artifact {rel_path!r} is no longer a regular file")
    if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != expected_sig:
        raise ValueError(f"scanned model artifact {rel_path!r} changed before manifest publish")


def _verify_snapshot_unchanged(root: Path, stat_sigs: dict[str, tuple[int, int, int, int]]) -> None:
    for rel_k, sig in sorted(stat_sigs.items()):
        _assert_snapshot_entry_unchanged(root, rel_k, sig)


def _load_existing_immutable_baseline(root: Path) -> dict[str, str] | None:
    mf_cand = _assert_no_symlinks_rel(root, MODELS_MANIFEST_FILENAME)
    try:
        mf_cand.lstat()
    except FileNotFoundError:
        return None
    existing_mf = _load_manifest_map(root, required=True)
    assert existing_mf is not None
    return {
        rel_k: expected_sha.lower()
        for rel_k, expected_sha in existing_mf.items()
        if not _is_mutable_totalseg_runtime_file(rel_k)
    }


def verify_existing_models_manifest(root_dir: str | Path) -> dict[str, str] | None:
    """If medcare_models_manifest.json exists, verify every immutable registered file via single-fd SHA-256 + ZIP/CRC."""
    root = _assert_strict_dir_no_symlinks(root_dir)
    baseline = _load_existing_immutable_baseline(root)
    if baseline is None:
        return None
    for rel_k, expected_sha in sorted(baseline.items()):
        actual_sha = _hash_and_verify_artifact_nofollow(root, rel_k)
        if actual_sha is None:
            raise ValueError(
                f"registered model artifact {rel_k!r} missing from {root}; refusing to overwrite {MODELS_MANIFEST_FILENAME}"
            )
        if actual_sha.lower() != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch on registered model artifact {rel_k!r} in {root} "
                f"(expected {expected_sha}, got {actual_sha}); refusing to overwrite {MODELS_MANIFEST_FILENAME}"
            )
    return baseline


def _scan_worker_models_snapshot(root: Path) -> tuple[dict[str, str], dict[str, tuple[int, int, int, int]]]:
    baseline = _load_existing_immutable_baseline(root)
    files_map: dict[str, str] = {}
    stat_sigs: dict[str, tuple[int, int, int, int]] = {}

    def _walk(rel_dir: str):
        cur_p = _assert_no_symlinks_rel(root, rel_dir) if rel_dir else root
        with os.scandir(cur_p) as it:
            entries = sorted(it, key=lambda e: e.name)
        for ent in entries:
            if ent.is_symlink():
                raise ValueError(f"symlink forbidden in model root: {ent.path}")
            child_rel = f"{rel_dir}/{ent.name}" if rel_dir else ent.name
            if (
                child_rel in (MODELS_MANIFEST_FILENAME, MODELS_LOCK_FILENAME)
                or ent.name.startswith(f".{MODELS_MANIFEST_FILENAME}.tmp.")
                or _is_mutable_totalseg_runtime_file(child_rel)
            ):
                continue
            if ent.is_dir(follow_symlinks=False):
                _walk(child_rel)
            elif ent.is_file(follow_symlinks=False):
                res = _hash_and_verify_artifact_with_stat_nofollow(root, child_rel)
                if res is None:
                    raise ValueError(f"model file disappeared during scan: {root / child_rel}")
                files_map[child_rel], stat_sigs[child_rel] = res

    _walk("")
    if baseline is not None:
        for rel_k, expected_sha in sorted(baseline.items()):
            cand_sha = files_map.get(rel_k)
            if cand_sha is None:
                raise ValueError(
                    f"registered model artifact {rel_k!r} missing from {root}; refusing to overwrite {MODELS_MANIFEST_FILENAME}"
                )
            if cand_sha.lower() != expected_sha:
                raise ValueError(
                    f"SHA-256 mismatch on registered model artifact {rel_k!r} in {root} "
                    f"(expected {expected_sha}, got {cand_sha}); refusing to overwrite {MODELS_MANIFEST_FILENAME}"
                )
    if not files_map:
        raise ValueError(f"no non-empty model files found in {root}")
    return files_map, stat_sigs


def _scan_worker_models_map(root: Path) -> dict[str, str]:
    return _scan_worker_models_snapshot(root)[0]


def _write_all_and_fsync(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.EIO, f"short write ({written}/{total} bytes written)")
        written += n
    os.fsync(fd)


def _atomic_write_models_manifest(
    root: Path,
    files_map: dict[str, str],
    stat_sigs: dict[str, tuple[int, int, int, int]] | None = None,
) -> dict:
    payload = {
        "schema": MANIFEST_SCHEMA,
        "files": files_map,
    }
    raw_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    mf_path = root / MODELS_MANIFEST_FILENAME
    tmp_path = root / f".{MODELS_MANIFEST_FILENAME}.tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o640)
    try:
        try:
            _write_all_and_fsync(fd, raw_bytes)
        finally:
            os.close(fd)
        if stat_sigs is not None:
            _verify_snapshot_unchanged(root, stat_sigs)
        os.replace(tmp_path, mf_path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            tmp_path.unlink()
        raise
    return payload


def build_worker_models_manifest(root_dir: str | Path) -> dict:
    """Verify existing manifest digests + .pth ZIP integrity, then atomically write medcare_models_manifest.json (0640)."""
    root = _assert_strict_dir_no_symlinks(root_dir)
    files_map, stat_sigs = _scan_worker_models_snapshot(root)
    return _atomic_write_models_manifest(root, files_map, stat_sigs=stat_sigs)


def _enforce_allowed_roots(mroot: Path) -> None:
    allowed_env = os.environ.get("MEDCARE_ALLOWED_MODEL_ROOTS", "").strip()
    if allowed_env:
        allowed_roots = [_assert_strict_dir_no_symlinks(x.strip()) for x in allowed_env.split(":") if x.strip()]
        if not allowed_roots or not any(mroot == ar or mroot.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f"model root {mroot} is outside MEDCARE_ALLOWED_MODEL_ROOTS")


def _default_weights_root() -> Path:
    return Path(os.environ.get("HOME", "/opt/medcare-gpu/weights"))


def _shared_model_root_and_manifest() -> tuple[Path | None, dict[str, str] | None]:
    raw = os.environ.get("MEDCARE_MODEL_ROOT", "").strip()
    if not raw:
        return None, None
    mroot = _assert_strict_dir_no_symlinks(raw)
    _enforce_allowed_roots(mroot)
    mf = _load_manifest_map(mroot, required=True)
    return mroot, mf


def _weights_root() -> Path:
    mroot, _ = _shared_model_root_and_manifest()
    return mroot if mroot is not None else _default_weights_root()


def _candidate_roots() -> list[tuple[Path, str, dict[str, str] | None, bool]]:
    """Return ordered (base_root, rel_prefix, manifest_map, is_shared_root) search roots."""
    out: list[tuple[Path, str, dict[str, str] | None, bool]] = []
    mroot, mf = _shared_model_root_and_manifest()
    if mroot is not None:
        out.append((mroot, "", mf, True))
        if _assert_no_symlinks_rel(mroot, "weights").is_dir():
            out.append((mroot, "weights/", mf, True))
    def_raw = _default_weights_root()
    if not def_raw.is_symlink() and def_raw.is_dir():
        try:
            def_clean = _assert_strict_dir_no_symlinks(def_raw)
            def_mf = _load_manifest_map(def_clean, required=False)
            out.append((def_clean, "", def_mf, False))
        except ValueError as exc:
            if "manifest" in str(exc) or "SHA-256" in str(exc) or "symlink" in str(exc):
                raise
    return out


def _verify_file_in_root(
    base_root: Path,
    rel_from_base: str,
    mf: dict[str, str] | None,
    require_manifest: bool,
) -> Path | None:
    actual_sha = _sha256_rel_nofollow(base_root, rel_from_base)
    if actual_sha is None:
        return None
    norm_rel = Path(rel_from_base).as_posix()
    if mf is not None and norm_rel in mf:
        if actual_sha != mf[norm_rel]:
            raise ValueError(f"SHA-256 mismatch for model artifact {norm_rel!r} in {base_root}")
    elif require_manifest:
        return None if mf is None else _raise_unlisted(norm_rel, base_root)
    return _assert_no_symlinks_rel(base_root, norm_rel)


def _raise_unlisted(norm_rel: str, base_root: Path):
    raise ValueError(f"unverified artifact {norm_rel!r} in {base_root} missing from {MODELS_MANIFEST_FILENAME}")


def _resolve_qwen_chat_template(base_root: Path, rel_dir: str, mf: dict[str, str] | None, req_mf: bool) -> str | None:
    """Follow Transformers v4.51.3 AutoProcessor file-existence priority: chat_template.jinja -> chat_template.json.

    If chat_template.jinja exists on disk, Transformers selects it unconditionally over chat_template.json;
    therefore an empty, whitespace-only, or unverified chat_template.jinja MUST reject this directory
    rather than falling back to chat_template.json.
    """
    jinja_path = _assert_no_symlinks_rel(base_root, f"{rel_dir}/chat_template.jinja")
    if jinja_path.exists():
        try:
            jinja_f = _verify_file_in_root(base_root, f"{rel_dir}/chat_template.jinja", mf, req_mf)
            if jinja_f is None:
                return None
            raw_j = _read_rel_bytes_nofollow(base_root, f"{rel_dir}/chat_template.jinja")
            if raw_j is None:
                return None
            tmpl = raw_j.decode("utf-8", errors="strict")
            return tmpl if tmpl.strip() else None
        except Exception:
            return None
    ct_f = _verify_file_in_root(base_root, f"{rel_dir}/chat_template.json", mf, req_mf)
    if ct_f is not None:
        raw_ct = _read_rel_bytes_nofollow(base_root, f"{rel_dir}/chat_template.json")
        if raw_ct is not None:
            try:
                ct_obj = json.loads(raw_ct.decode("utf-8"))
                if isinstance(ct_obj, dict) and isinstance(ct_obj.get("chat_template"), str) and ct_obj["chat_template"].strip():
                    return ct_obj["chat_template"]
            except Exception:
                pass
    return None


def resolve_qwen25vl_bundle() -> tuple[Path, str] | None:
    for base_root, prefix, mf, is_shared in _candidate_roots():
        rel_dir = f"{prefix}qwen25vl"
        cdir = _assert_no_symlinks_rel(base_root, rel_dir)
        if not cdir.is_dir():
            continue
        req_cfgs = ("config.json", "preprocessor_config.json", "tokenizer_config.json")
        if any(_verify_file_in_root(base_root, f"{rel_dir}/{fn}", mf, is_shared) is None for fn in req_cfgs):
            continue
        has_tok = (
            _verify_file_in_root(base_root, f"{rel_dir}/tokenizer.json", mf, is_shared) is not None
            or _verify_file_in_root(base_root, f"{rel_dir}/vocab.json", mf, is_shared) is not None
        )
        chat_tmpl = _resolve_qwen_chat_template(base_root, rel_dir, mf, is_shared) if has_tok else None
        if not has_tok or chat_tmpl is None:
            continue
        if _verify_file_in_root(base_root, f"{rel_dir}/model.safetensors", mf, is_shared) is not None:
            return cdir, chat_tmpl
        idx_f = _verify_file_in_root(base_root, f"{rel_dir}/model.safetensors.index.json", mf, is_shared)
        if idx_f is not None:
            raw_idx = _read_rel_bytes_nofollow(base_root, f"{rel_dir}/model.safetensors.index.json")
            idx_obj = json.loads(raw_idx.decode("utf-8")) if raw_idx else None
            wmap = idx_obj.get("weight_map") if isinstance(idx_obj, dict) else None
            if isinstance(wmap, dict) and wmap:
                shards = sorted(set(wmap.values()))
                if all(
                    isinstance(sh, str)
                    and sh.endswith(".safetensors")
                    and "/" not in sh
                    and ".." not in sh
                    and _verify_file_in_root(base_root, f"{rel_dir}/{sh}", mf, is_shared) is not None
                    for sh in shards
                ):
                    return cdir, chat_tmpl
    return None


def resolve_qwen25vl_dir() -> Path | None:
    b = resolve_qwen25vl_bundle()
    return b[0] if b is not None else None


def resolve_panorama_dir() -> tuple[Path, str] | None:
    """Resolve MIC-DKFZ/nnUNet_panorama folder; verifies `.safetensors` (preferred) or `.pth` against trusted SHA-256 manifest."""
    sub = "panorama/Dataset147_PANORAMA/nnUNetTrainer__nnUNetResEncUNetLPlans__3d_fullres"
    for base_root, prefix, mf, _is_shared in _candidate_roots():
        if mf is None:
            continue
        rel_dir = f"{prefix}{sub}"
        cdir = _assert_no_symlinks_rel(base_root, rel_dir)
        if not cdir.is_dir():
            continue
        if any(_verify_file_in_root(base_root, f"{rel_dir}/{fn}", mf, True) is None for fn in ("dataset.json", "plans.json")):
            continue
        for ckpt_fn in ("checkpoint_final.safetensors", "checkpoint_final.pth"):
            if _verify_file_in_root(base_root, f"{rel_dir}/fold_all/{ckpt_fn}", mf, True) is not None:
                return cdir, ckpt_fn
    return None


def resolve_panther_dir() -> tuple[Path, str] | None:
    """Resolve DKFZ PANTHER nnU-Net v2 folder; verifies `.safetensors` or `.pth` against trusted SHA-256 manifest."""
    for base_root, prefix, mf, _is_shared in _candidate_roots():
        if mf is None:
            continue
        rel_dir = f"{prefix}panther_mr"
        cdir = _assert_no_symlinks_rel(base_root, rel_dir)
        if not cdir.is_dir():
            continue
        if any(_verify_file_in_root(base_root, f"{rel_dir}/{fn}", mf, True) is None for fn in ("dataset.json", "plans.json")):
            continue
        for ckpt_fn in ("checkpoint_best.safetensors", "checkpoint_best.pth"):
            if _verify_file_in_root(base_root, f"{rel_dir}/fold_0/{ckpt_fn}", mf, True) is not None:
                return cdir, ckpt_fn
    return None


def resolve_monai_bundle_dir() -> tuple[Path, Path, Path] | None:
    sub = "monai_bundles/pancreas_ct_dints_segmentation"
    for base_root, prefix, mf, is_shared in _candidate_roots():
        rel_dir = f"{prefix}{sub}"
        cdir = _assert_no_symlinks_rel(base_root, rel_dir)
        if not cdir.is_dir():
            continue
        arch_f = _verify_file_in_root(base_root, f"{rel_dir}/models/search_code_18590.json", mf, is_shared)
        if arch_f is None and mf is not None:
            arch_f = _verify_file_in_root(base_root, f"{rel_dir}/models/search_code_18590.pt", mf, True)
        wt_f = _verify_file_in_root(base_root, f"{rel_dir}/models/model.safetensors", mf, is_shared)
        if wt_f is None and mf is not None:
            wt_f = _verify_file_in_root(base_root, f"{rel_dir}/models/model.pt", mf, True)
        if arch_f is not None and wt_f is not None:
            return cdir, arch_f, wt_f
    return None


def ensure_totalseg_runtime_config(
    target_home_dir: str | Path,
    legacy_weights_root: str | Path | None = None,
) -> Path:
    """Idempotently prepare $TOTALSEG_HOME_DIR/config.json via atomic create-only os.link publish.

    - Never overwrites or truncates any already-existing target config.json (even if 0 bytes or concurrently written).
    - On upgrade, migrates legacy weights/.totalsegmentator/config.json (or weights/config.json) via O_NOFOLLOW,
      preserving send_usage_stats, prediction_counter, license_number, and custom keys.
    - On fresh install, initializes send_usage_stats=false so telemetry is never silently enabled.
    """
    t_raw = Path(target_home_dir).expanduser()
    if not t_raw.exists() and t_raw.parent.is_dir() and not t_raw.parent.is_symlink() and os.access(t_raw.parent, os.W_OK | os.X_OK):
        t_raw.mkdir(mode=0o700, exist_ok=True)
    dst_dir = _assert_strict_dir_no_symlinks(t_raw, allow_dev_shm=True)
    dst_cfg = dst_dir / "config.json"
    try:
        dst_st = dst_cfg.lstat()
    except FileNotFoundError:
        dst_st = None
    if dst_st is not None:
        if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISREG(dst_st.st_mode):
            raise ValueError(f"invalid TotalSegmentator config file: {dst_cfg}")
        return dst_cfg

    cfg_out: dict | None = None
    if legacy_weights_root is not None:
        try:
            wroot = _assert_strict_dir_no_symlinks(legacy_weights_root)
        except Exception:
            wroot = None
        if wroot is not None and wroot != dst_dir:
            for rel_cand in (".totalsegmentator/config.json", "totalsegmentator/config.json", "config.json"):
                try:
                    raw_b = _read_rel_bytes_nofollow(wroot, rel_cand, max_bytes=65536)
                except Exception:
                    continue
                if raw_b is None:
                    continue
                try:
                    parsed = json.loads(raw_b.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(parsed, dict):
                    cfg_out = dict(parsed)
                    break

    if cfg_out is None:
        cfg_out = {}
    cfg_out.setdefault("totalseg_id", "totalseg_MEDCARE0")
    cfg_out.setdefault("send_usage_stats", False)
    cfg_out.setdefault("prediction_counter", 0)
    cfg_out.setdefault("statistics_disclaimer_shown", True)

    payload_bytes = (json.dumps(cfg_out, indent=4) + "\n").encode("utf-8")
    tmp_cfg = dst_dir / f".config.json.tmp.{os.getpid()}.{id(cfg_out)}"
    fd = os.open(tmp_cfg, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            _write_all_and_fsync(fd, payload_bytes)
        finally:
            os.close(fd)
        try:
            os.link(tmp_cfg, dst_cfg)
        except FileExistsError:
            check_st = dst_cfg.lstat()
            if stat.S_ISLNK(check_st.st_mode) or not stat.S_ISREG(check_st.st_mode):
                raise ValueError(f"invalid TotalSegmentator config file: {dst_cfg}")
            return dst_cfg
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp_cfg.unlink()
    return dst_cfg


def _writable_totalseg_home(tmp_dir: Path) -> Path:
    env_home = os.environ.get("TOTALSEG_HOME_DIR", "").strip()
    mroot, _ = _shared_model_root_and_manifest()
    wroot = _default_weights_root()
    default_sep_home = wroot.parent / "totalseg-home"
    cands = ([env_home] if env_home else []) + ([str(default_sep_home)] if wroot != Path("/") else [])
    for raw_cand in cands:
        try:
            p = Path(raw_cand).expanduser()
            if ".." in p.parts or p.is_symlink():
                continue
            p_res = p.resolve(strict=False)
            if mroot is not None and (p_res == mroot or p_res.is_relative_to(mroot)):
                continue
            if not env_home and (p_res == wroot.resolve(strict=False) or p_res.is_relative_to(wroot.resolve(strict=False))):
                continue
            if p.is_dir() and os.access(p, os.W_OK | os.X_OK):
                resolved_p = p.resolve(strict=True)
                ensure_totalseg_runtime_config(resolved_p, wroot)
                return resolved_p
            if env_home and not p.exists() and p.parent.is_dir() and not p.parent.is_symlink() and os.access(p.parent, os.W_OK | os.X_OK):
                p.mkdir(mode=0o700, exist_ok=True)
                resolved_p = p.resolve(strict=True)
                ensure_totalseg_runtime_config(resolved_p, wroot)
                return resolved_p
        except Exception:
            continue
    shm_home = tmp_dir / ".totalseg_home"
    shm_home.mkdir(mode=0o700, exist_ok=True)
    ensure_totalseg_runtime_config(shm_home, wroot)
    return shm_home


def _required_specs_for_totalseg(task: str, fast: bool, roi_subset: list[str] | None) -> list[tuple[int, str, str, str, tuple[int, ...] | None]]:
    specs = list(TOTALSEG_TASK_SPECS.get((task, fast), ()))
    if roi_subset:
        crop_spec = _CROP_MR_3MM if task.endswith("_mr") else _CROP_CT_6MM
        if crop_spec not in specs:
            specs.append(crop_spec)
    return specs


def _dataset_specs_present_in_results_dir(
    base_root: Path,
    rel_results: str,
    specs: list[tuple[int, str, str, str, tuple[int, ...] | None]],
    mf: dict[str, str],
    *,
    snapshot_sigs: dict[str, tuple[int, int, int, int]] | None = None,
) -> bool:
    def _has_verified(rel_f: str) -> bool:
        norm = Path(rel_f).as_posix()
        if snapshot_sigs is not None:
            if norm not in mf:
                return False
            _assert_snapshot_entry_unchanged(base_root, norm, snapshot_sigs[norm])
            return True
        return _verify_file_in_root(base_root, norm, mf, True) is not None

    rdir = _assert_no_symlinks_rel(base_root, rel_results)
    if not rdir.is_dir():
        return False
    entries: list[str] = []
    with os.scandir(rdir) as it:
        for e in it:
            if e.is_symlink():
                raise ValueError(f"symlink forbidden in TotalSegmentator weights: {e.path}")
            if e.is_dir(follow_symlinks=False):
                entries.append(e.name)
    for did, trainer, plans, model, folds in specs:
        pref = f"Dataset{did:03d}_"
        matches = [n for n in sorted(entries) if n.startswith(pref)]
        if not matches:
            return False
        ds_rel = f"{rel_results}/{matches[0]}" if rel_results else matches[0]
        tr_rel = f"{ds_rel}/{trainer}__{plans}__{model}"
        tr_dir = _assert_no_symlinks_rel(base_root, tr_rel)
        if not tr_dir.is_dir():
            return False
        if any(not _has_verified(f"{tr_rel}/{fn}") for fn in ("dataset.json", "plans.json")):
            return False
        if folds is not None:
            for f_idx in folds:
                if not _has_verified(f"{tr_rel}/fold_{f_idx}/checkpoint_final.pth"):
                    return False
        else:
            fold_dirs: list[str] = []
            with os.scandir(tr_dir) as fit:
                for fe in fit:
                    if fe.is_symlink():
                        raise ValueError(f"symlink forbidden in fold path: {fe.path}")
                    if fe.is_dir(follow_symlinks=False) and fe.name.startswith("fold_") and fe.name != "fold_all":
                        fold_dirs.append(fe.name)
            if not fold_dirs or any(
                not _has_verified(f"{tr_rel}/{fd}/checkpoint_final.pth")
                for fd in sorted(fold_dirs)
            ):
                return False
    return True


def verify_open_totalseg_prewarm(
    weights_root: str | Path,
    rel_results: str = ".totalsegmentator/nnunet/results",
    tasks: tuple[str, ...] = OPEN_PREWARM_TOTALSEG_TASKS,
) -> dict:
    """Verify existing manifest digests, PyTorch ZIP structure, and every open TotalSegmentator task on single-fd snapshot BEFORE writing."""
    root = _assert_strict_dir_no_symlinks(weights_root)
    candidate_mf, stat_sigs = _scan_worker_models_snapshot(root)
    missing: list[str] = []
    for tname in tasks:
        modes = (False, True) if tname in FAST_ALLOWED_TASKS else (False,)
        for fast_flag in modes:
            specs = _required_specs_for_totalseg(tname, fast_flag, ["spleen"] if tname in ROI_SUBSET_ALLOWED_TASKS else None)
            if not _dataset_specs_present_in_results_dir(root, rel_results, specs, candidate_mf, snapshot_sigs=stat_sigs):
                missing.append(f"{tname}(fast={fast_flag})")
    if missing:
        raise RuntimeError(
            f"Prewarm incomplete: missing verified TotalSegmentator v2.18.0 checkpoint_final.pth for {', '.join(missing)}"
        )
    _atomic_write_models_manifest(root, candidate_mf, stat_sigs=stat_sigs)
    return {
        "verified_open_tasks": list(tasks),
        "not_prewarmed_licensed_tasks": sorted(LICENSED_TOTALSEG_TASKS),
        "manifest_files": len(candidate_mf),
    }


def _locate_manifest_for_weights_dir(wp_clean: Path) -> tuple[Path, str, dict[str, str]]:
    for anc in (wp_clean, *list(wp_clean.parents)[:4]):
        if anc == Path("/") or any(anc == Path(sp) for sp in ("/proc", "/sys", "/dev")):
            break
        try:
            anc_clean = _assert_strict_dir_no_symlinks(anc)
        except Exception:
            break
        mf = _load_manifest_map(anc_clean, required=False)
        if mf is not None:
            rel = "" if wp_clean == anc_clean else wp_clean.relative_to(anc_clean).as_posix()
            return anc_clean, rel, mf
    raise ValueError(f"TOTALSEG_WEIGHTS_PATH {wp_clean} lacks a verified {MODELS_MANIFEST_FILENAME}")


def resolve_totalseg_env(
    tmp_dir: Path,
    task: str,
    fast: bool = False,
    roi_subset: list[str] | None = None,
) -> dict[str, str]:
    clean_rois = validate_totalseg_options(task, fast=fast, roi_subset=roi_subset)
    specs = _required_specs_for_totalseg(task, fast, clean_rois)
    sub_env = dict(os.environ)
    writable_home = _writable_totalseg_home(tmp_dir)
    sub_env["TOTALSEG_HOME_DIR"] = str(writable_home)

    explicit_wp = os.environ.get("TOTALSEG_WEIGHTS_PATH", "").strip()
    if explicit_wp:
        wp_clean = _assert_strict_dir_no_symlinks(explicit_wp)
        _enforce_allowed_roots(wp_clean)
        mf_root, rel_wp, mf = _locate_manifest_for_weights_dir(wp_clean)
        if specs and not _dataset_specs_present_in_results_dir(mf_root, rel_wp, specs, mf):
            raise ValueError(
                f"TOTALSEG_WEIGHTS_PATH {wp_clean} missing verified TotalSegmentator v2.18.0 checkpoints for task={task!r}"
            )
        sub_env["TOTALSEG_WEIGHTS_PATH"] = str(wp_clean)
        return sub_env

    mroot, mf = _shared_model_root_and_manifest()
    if mroot is not None and mf is not None and specs:
        for rel_cand in (
            "totalsegmentator/nnunet/results",
            ".totalsegmentator/nnunet/results",
            "totalsegmentator",
            "weights/totalsegmentator/nnunet/results",
            "weights/.totalsegmentator/nnunet/results",
        ):
            if _dataset_specs_present_in_results_dir(mroot, rel_cand, specs, mf):
                sub_env["TOTALSEG_WEIGHTS_PATH"] = str(_assert_no_symlinks_rel(mroot, rel_cand))
                return sub_env

    # Validate default local fallback root through the SAME structure + SHA-256 manifest verifier before spawning subprocess
    def_raw = _default_weights_root()
    if not def_raw.is_symlink() and def_raw.is_dir():
        def_clean = _assert_strict_dir_no_symlinks(def_raw)
        for mf_base_rel, res_rels in (
            ("", (".totalsegmentator/nnunet/results", "totalsegmentator/nnunet/results", "nnunet/results")),
            (".totalsegmentator", ("nnunet/results",)),
        ):
            mf_base = _assert_no_symlinks_rel(def_clean, mf_base_rel) if mf_base_rel else def_clean
            if not mf_base.is_dir():
                continue
            local_mf = _load_manifest_map(mf_base, required=False)
            if local_mf is None:
                continue
            for rel_c in res_rels:
                if _dataset_specs_present_in_results_dir(mf_base, rel_c, specs, local_mf):
                    sub_env["TOTALSEG_WEIGHTS_PATH"] = str(_assert_no_symlinks_rel(mf_base, rel_c))
                    return sub_env

    raise RuntimeError(
        f"No SHA-256 manifest-verified TotalSegmentator v2.18.0 checkpoints found for task={task!r}; "
        f"pre-stage verified weights and {MODELS_MANIFEST_FILENAME} (unverified fallback/auto-download is disabled)"
    )


def read_packet(stream) -> tuple[dict, bytes]:
    hdr_len_b = stream.read(4)
    if len(hdr_len_b) < 4:
        raise EOFError("missing packet header")
    (hdr_len,) = struct.unpack(">I", hdr_len_b)
    if hdr_len > 1_000_000:
        raise ValueError("oversized header")
    header = json.loads(stream.read(hdr_len).decode("utf-8"))
    pay_len = int(header.get("payload_bytes", 0))
    if not 0 <= pay_len <= 1_500_000_000:
        raise ValueError("invalid payload size")
    payload = stream.read(pay_len) if pay_len else b""
    if len(payload) != pay_len:
        raise EOFError("truncated payload")
    return header, payload


def write_packet(stream, meta: dict, payload: bytes = b"") -> None:
    meta = dict(meta, payload_bytes=len(payload))
    hdr_b = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    stream.write(struct.pack(">I", len(hdr_b)))
    stream.write(hdr_b)
    if payload:
        stream.write(payload)
    stream.flush()


def probe_gpu() -> dict:
    cuda_ok = False
    dev_name = ""
    vram_gb = None
    try:
        import torch
        cuda_ok = bool(torch.cuda.is_available())
        if cuda_ok:
            dev_name = torch.cuda.get_device_name(0)
            vram_gb = round(torch.cuda.get_device_properties(0).total_memory / (1024 ** 3), 2)
    except Exception:
        pass
    has_totalseg = bool(shutil.which("TotalSegmentator"))
    if not has_totalseg:
        try:
            import totalsegmentator  # noqa: F401
            has_totalseg = True
        except Exception:
            pass
    has_rapidocr = False
    try:
        import rapidocr_onnxruntime  # noqa: F401
        has_rapidocr = True
    except Exception:
        pass
    has_monai = False
    try:
        import monai  # noqa: F401
        has_monai = True
    except Exception:
        pass
    has_xray = False
    try:
        import torchxrayvision  # noqa: F401
        has_xray = True
    except Exception:
        pass
    has_merlin = False
    try:
        import merlin  # noqa: F401
        has_merlin = True
    except Exception:
        pass
    w_root = _weights_root()
    has_panorama = resolve_panorama_dir() is not None
    has_panther_mr = resolve_panther_dir() is not None
    has_qwen_vl = resolve_qwen25vl_dir() is not None
    has_monai_bundle = resolve_monai_bundle_dir() is not None
    return dict(
        ok=True,
        arch=platform.machine(),
        hostname=platform.node(),
        cuda_available=cuda_ok,
        gpu_device=dev_name,
        unified_or_vram_gb=vram_gb,
        model_root=str(w_root),
        noncommercial_runtime_enabled=is_worker_noncommercial_enabled(),
        totalsegmentator_installed=has_totalseg,
        monai_installed=has_monai,
        monai_pancreas_bundle_ready=has_monai_bundle,
        torchxrayvision_installed=has_xray,
        merlin_3d_vlm_installed=has_merlin,
        panorama_resenc_ready=has_panorama,
        panther_mr_ready=has_panther_mr,
        qwen25_vl_ready=has_qwen_vl,
        rapidocr_installed=has_rapidocr,
        worker_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )


def _shm_dir() -> Path | None:
    p = Path("/dev/shm")
    return p if p.is_dir() and os.access(p, os.W_OK) else None


def run_totalseg_local(nii_bytes: bytes, task: str, fast: bool = False, roi_subset: list[str] | None = None, device: str = "gpu") -> tuple[dict, bytes]:
    safe_rois = validate_totalseg_options(task, fast=fast, roi_subset=roi_subset)
    cli_task = TOTALSEG_CLI_TASK_ALIASES.get(task, task)
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcgpu_") as tmp:
        d = Path(tmp)
        os.chmod(d, 0o700)
        in_nii = d / "anon_input.nii.gz"
        out_dir = d / "masks"
        out_dir.mkdir(mode=0o700)
        in_nii.write_bytes(nii_bytes)

        sub_env = resolve_totalseg_env(d, task=task, fast=fast, roi_subset=safe_rois or None)
        exe = shutil.which("TotalSegmentator", path=sub_env.get("PATH"))
        if exe:
            cmd = [exe, "-i", str(in_nii), "-o", str(out_dir), "--task", cli_task, "--device", device]
        else:
            cmd = [sys.executable, "-m", "totalsegmentator.bin.TotalSegmentator", "-i", str(in_nii), "-o", str(out_dir), "--task", cli_task, "--device", device]
        if fast:
            cmd.append("--fast")
        if safe_rois:
            cmd.extend(["--roi_subset", *safe_rois])

        proc = subprocess.run(cmd, capture_output=True, timeout=600, check=False, env=sub_env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")[-600:]
            raise RuntimeError(f"TotalSegmentator failed (exit {proc.returncode}): {err}")

        tar_buf = io.BytesIO()
        mask_files = sorted(p for p in out_dir.glob("*.nii.gz") if p.is_file())
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for mp in mask_files:
                tf.add(mp, arcname=mp.name)
        return dict(ok=True, task=task, cli_task=cli_task, masks_count=len(mask_files)), tar_buf.getvalue()


def run_ocr_local(img_bytes: bytes, suffix: str = ".png") -> tuple[dict, bytes]:
    from rapidocr_onnxruntime import RapidOCR
    ext = suffix if suffix in (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp") else ".png"
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcocr_") as tmp:
        d = Path(tmp)
        os.chmod(d, 0o700)
        img_p = d / f"doc{ext}"
        img_p.write_bytes(img_bytes)
        engine = RapidOCR()
        res, _ = engine(str(img_p))
        if not res:
            return dict(ok=True, lines_count=0, text=""), b""
        items, heights = [], []
        for box, txt, sc in res:
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            heights.append(max(max(ys) - min(ys), 6.0))
            items.append(((min(ys) + max(ys)) / 2.0, min(xs), txt.strip(), [min(xs), min(ys), max(xs), max(ys)], float(sc)))
        tol = max(statistics.median(heights) * 0.55, 6.0) if heights else 10.0
        items.sort(key=lambda t: t[0])
        rows: list[list[tuple]] = []
        for it in items:
            if not rows or abs(it[0] - statistics.mean(x[0] for x in rows[-1])) > tol:
                rows.append([it])
            else:
                rows[-1].append(it)
        lines = []
        row_boxes = []
        for row in rows:
            row.sort(key=lambda t: t[1])
            line_txt = "\t".join(t[2] for t in row if t[2])
            if line_txt:
                lines.append(line_txt)
                row_boxes.append(dict(
                    text=line_txt,
                    bbox=[round(min(t[3][0] for t in row), 1), round(min(t[3][1] for t in row), 1),
                          round(max(t[3][2] for t in row), 1), round(max(t[3][3] for t in row), 1)],
                    min_confidence=round(min(t[4] for t in row), 3),
                ))
        text = "\n".join(lines)
        return dict(ok=True, lines_count=len(lines), text=text, row_boxes=row_boxes), b""


def _load_safe_checkpoint(path: Path, map_location):
    import numpy as np
    import torch
    ext = path.suffix.lower()
    if ext == ".json":
        raw = _read_rel_bytes_nofollow(path.parent, path.name)
        if raw is None:
            raise FileNotFoundError(path)
        return json.loads(raw.decode("utf-8"))
    if ext == ".safetensors":
        from safetensors.torch import load_file
        dev_str = str(map_location) if map_location is not None else "cpu"
        return load_file(str(path), device=dev_str)
    safe_ctx = contextlib.nullcontext()
    if hasattr(torch, "serialization") and hasattr(torch.serialization, "safe_globals"):
        allow_list = [np.ndarray, np.dtype]
        reconstruct = getattr(getattr(np, "_core", getattr(np, "core", None)), "multiarray", None)
        if reconstruct is not None and hasattr(reconstruct, "_reconstruct"):
            allow_list.append(reconstruct._reconstruct)
        for sc_mod in (getattr(np, "dtypes", None),):
            if sc_mod is not None:
                for attr in dir(sc_mod):
                    if attr.endswith("DType"):
                        allow_list.append(getattr(sc_mod, attr))
        safe_ctx = torch.serialization.safe_globals(allow_list)
    with safe_ctx:
        return torch.load(str(path), map_location=map_location, weights_only=True)


def _to_numpy_cpu(val, dtype=None):
    """Move CUDA/CPU PyTorch tensors to CPU via .detach().cpu() before NumPy conversion (per MONAI DiNTS inference.yaml)."""
    import numpy as np
    if hasattr(val, "detach"):
        val = val.detach().cpu().numpy()
    elif hasattr(val, "cpu") and hasattr(val, "numpy"):
        val = val.cpu().numpy()
    return np.asarray(val, dtype=dtype) if dtype is not None else np.asarray(val)


def build_monai_dints_network(arch_path: Path, wt_path: Path, dev):
    """Build & load MONAI 1.5.2 DiNTS network, moving arch_code tensors to CPU before NumPy conversion."""
    import numpy as np
    import torch
    import monai

    arch_ckpt = _load_safe_checkpoint(arch_path, map_location="cpu")
    arch_a = _to_numpy_cpu(arch_ckpt["arch_code_a"])
    arch_c = _to_numpy_cpu(arch_ckpt["arch_code_c"], dtype=np.int64)
    dints_space = monai.networks.nets.TopologyInstance(
        channel_mul=1, num_blocks=12, num_depths=4, use_downsample=True,
        arch_code=[arch_a, arch_c], device=dev,
    )
    node_a_val = arch_ckpt["node_a"]
    if hasattr(node_a_val, "detach"):
        node_a_val = node_a_val.detach().cpu()
    net = monai.networks.nets.DiNTS(
        dints_space=dints_space, in_channels=1, num_classes=3,
        use_downsample=True, node_a=torch.as_tensor(node_a_val),
    ).to(dev)
    ckpt = _load_safe_checkpoint(wt_path, map_location=dev)
    net.load_state_dict(ckpt.get("model", ckpt) if isinstance(ckpt, dict) else ckpt)
    net.eval()
    return net


def run_monai_pancreas_tumor_local(nii_bytes: bytes, device: str = "gpu") -> tuple[dict, bytes]:
    """Run Apache-2.0 MONAI `pancreas_ct_dints_segmentation` 3D bundle in /dev/shm using verified local bundle files only."""
    import numpy as np
    import SimpleITK as sitk
    import torch
    from monai.inferers import sliding_window_inference
    from monai.transforms import Compose, EnsureChannelFirstd, Invertd, LoadImaged, Orientationd, ScaleIntensityRanged, Spacingd

    resolved = resolve_monai_bundle_dir()
    if resolved is None:
        raise RuntimeError(
            "MONAI pancreas_ct_dints_segmentation bundle not found or unverified; pre-stage manifest-verified bundle files"
        )
    _bundle_root, arch_path, wt_path = resolved
    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    net = build_monai_dints_network(arch_path, wt_path, dev)

    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcmonai_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_nii = tmp / "input.nii.gz"
        in_nii.write_bytes(nii_bytes)

        pre = Compose([
            LoadImaged(keys=["image"]),
            EnsureChannelFirstd(keys=["image"]),
            Orientationd(keys=["image"], axcodes="RAS"),
            Spacingd(keys=["image"], pixdim=(1.0, 1.0, 1.0), mode="bilinear"),
            ScaleIntensityRanged(keys=["image"], a_min=-87.0, a_max=199.0, b_min=0.0, b_max=1.0, clip=True),
        ])
        data = pre({"image": str(in_nii)})
        inp = data["image"].unsqueeze(0).to(dev)
        with torch.no_grad(), torch.amp.autocast(device_type=dev.type, enabled=(dev.type == "cuda")):
            logits = sliding_window_inference(inp, roi_size=(96, 96, 96), sw_batch_size=8, predictor=net, overlap=0.5)
            probs = torch.softmax(logits, dim=1)
        data["pred"] = probs[0].cpu()
        inv = Invertd(keys="pred", transform=pre, orig_keys="image", nearest_interp=False, to_tensor=True)
        out_d = inv(data)
        seg_xyz = torch.argmax(out_d["pred"], dim=0).numpy().astype(np.uint8)

        ref_sitk = sitk.ReadImage(str(in_nii))
        seg_zyx = np.transpose(seg_xyz, (2, 1, 0))
        if seg_zyx.shape != sitk.GetArrayViewFromImage(ref_sitk).shape:
            raise RuntimeError(f"inverted shape {seg_zyx.shape} != reference {sitk.GetArrayViewFromImage(ref_sitk).shape}")

        tar_buf = io.BytesIO()
        exported = []
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for lbl_val, m_name in [(1, "pancreas_parenchyma.nii.gz"), (2, "pancreatic_tumor.nii.gz")]:
                sub_arr = (seg_zyx == lbl_val).astype(np.uint8)
                if int(sub_arr.sum()) == 0:
                    continue
                m_sitk = sitk.GetImageFromArray(sub_arr)
                m_sitk.CopyInformation(ref_sitk)
                out_f = tmp / m_name
                sitk.WriteImage(m_sitk, str(out_f), useCompression=True)
                tf.add(str(out_f), arcname=m_name)
                exported.append(m_name)
        t_bytes = tar_buf.getvalue()
        return {"ok": True, "model": "monai_pancreas_ct_dints_v0.5.2", "license": "Apache-2.0", "masks": exported, "payload_bytes": len(t_bytes)}, t_bytes


def run_xray_18_local(png_bytes: bytes) -> tuple[dict, bytes]:
    """Run Apache-2.0 TorchXRayVision 18-pathology chest radiograph screening in memory."""
    import numpy as np
    from PIL import Image
    import torch
    import torchxrayvision as xrv

    os.environ.setdefault("MPLCONFIGDIR", "/dev/shm")
    im = Image.open(io.BytesIO(png_bytes)).convert("L").resize((224, 224))
    arr = np.array(im, dtype=np.float32)
    arr = xrv.datasets.normalize(arr, 255.0)[None, None, :, :]
    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    model = xrv.models.DenseNet(weights="densenet121-res224-all").to(dev)
    model.eval()
    with torch.no_grad():
        preds = model(torch.from_numpy(arr).to(dev))[0].cpu().numpy()
    scores = [{"pathology": p, "probability": round(float(s), 4)} for p, s in zip(model.pathologies, preds) if p]
    scores.sort(key=lambda x: x["probability"], reverse=True)
    return {"ok": True, "model": "torchxrayvision_densenet121_all", "license": "Apache-2.0", "scores": scores}, b""


PANORAMA_LABELS = {
    1: "pdac_lesion.nii.gz",
    2: "panorama_veins.nii.gz",
    3: "panorama_arteries.nii.gz",
    4: "panorama_pancreas.nii.gz",
    5: "pancreatic_duct.nii.gz",
    6: "common_bile_duct.nii.gz",
}

DEFAULT_MERLIN_FINDINGS = [
    "intrahepatic and extrahepatic biliary ductal dilatation",
    "pancreatic head or uncinate process mass",
    "pancreatic duct dilatation",
    "gallbladder distension",
    "gallstones or choledocholithiasis",
    "focal hepatic mass or liver metastasis",
    "hepatic steatosis or fatty liver",
    "cirrhosis or nodular liver contour",
    "portal vein or superior mesenteric vein thrombosis",
    "splenomegaly",
    "ascites or free intraperitoneal fluid",
    "retroperitoneal or peripancreatic lymphadenopathy",
    "pleural effusion",
    "bibasilar pulmonary atelectasis",
    "hydronephrosis",
    "simple renal cyst",
    "adrenal nodule or hyperplasia",
    "abdominal aortic atherosclerosis",
    "bowel obstruction",
    "peritoneal carcinomatosis",
]


_SAFETENSORS_NP_DTYPES = {
    "F64": "<f8", "F32": "<f4", "F16": "<f2", "I64": "<i8", "I32": "<i4",
    "I16": "<i2", "I8": "<i1", "U8": "<u1", "BOOL": "|b1",
}


def _decode_nnunet_tagged_json(obj, get_tensor, torch_mod=None):
    import collections, numpy as np
    if isinstance(obj, list):
        return [_decode_nnunet_tagged_json(v, get_tensor, torch_mod) for v in obj]
    if not isinstance(obj, dict):
        return obj
    tag = obj.get("$type")
    if tag is None:
        return {k: _decode_nnunet_tagged_json(v, get_tensor, torch_mod) for k, v in obj.items()}
    if tag == "tensor":
        return get_tensor(obj["name"])
    if tag == "tuple":
        return tuple(_decode_nnunet_tagged_json(v, get_tensor, torch_mod) for v in obj["items"])
    if tag in ("dict", "OrderedDict"):
        items = [(_decode_nnunet_tagged_json(k, get_tensor, torch_mod), _decode_nnunet_tagged_json(v, get_tensor, torch_mod)) for k, v in obj["items"]]
        if tag == "dict":
            return dict(items)
        od = collections.OrderedDict(items)
        for k, v in _decode_nnunet_tagged_json(obj.get("attributes", {}), get_tensor, torch_mod).items():
            setattr(od, k, v)
        return od
    if tag == "ndarray" and "tensor" in obj:
        t = _decode_nnunet_tagged_json(obj["tensor"], get_tensor, torch_mod)
        return t.detach().cpu().numpy() if hasattr(t, "detach") else np.asarray(t)
    if tag in ("numpy", "numpy_list", "ndarray"):
        dt = np.dtype(obj["dtype"])
        if tag == "numpy":
            return dt.type(obj["value"])
        if tag == "numpy_list":
            return [dt.type(v) for v in obj["values"]]
        return np.array(obj["values"], dtype=dt).reshape(obj["shape"])
    if tag == "torch.device":
        return torch_mod.device(obj["value"]) if torch_mod is not None else str(obj["value"])
    if tag == "torch.dtype":
        return getattr(torch_mod, obj["value"]) if torch_mod is not None else str(obj["value"])
    raise ValueError(f"unsupported nnUNet safetensors tag: {tag!r}")


def load_nnunet_safetensors_checkpoint(
    st_path: Path,
    keys: tuple[str, ...] | None = None,
    *,
    as_torch: bool = True,
) -> dict:
    """Decode an `nnunetv2-checkpoint` `.safetensors` file without pickle (compatible with nnU-Net v2.8.0 and hub)."""
    import numpy as np
    torch_mod = None
    if as_torch:
        import torch as torch_mod

    raw = _read_rel_bytes_nofollow(st_path.parent, st_path.name, max_bytes=1_500_000_000)
    if raw is None or len(raw) < 8:
        raise ValueError(f"invalid or missing safetensors file: {st_path}")
    (hdr_len,) = struct.unpack("<Q", raw[:8])
    if hdr_len <= 0 or 8 + hdr_len > len(raw):
        raise ValueError(f"corrupt safetensors header length in {st_path}")
    header = json.loads(raw[8:8 + hdr_len].decode("utf-8"))
    data_base = 8 + hdr_len
    raw_meta = header.get("__metadata__") or {}
    meta = {}
    for k, v in raw_meta.items():
        try:
            meta[k] = json.loads(v)
        except Exception:
            meta[k] = v
    if meta.get("format") != "nnunetv2-checkpoint":
        raise ValueError(f"{st_path} is not an nnunetv2-checkpoint safetensors file")
    if int(meta.get("format_version", 0)) > 1:
        raise ValueError(f"unsupported nnunetv2-checkpoint format_version in {st_path}")

    cache = {}

    def _get_raw_bytes(t_name: str) -> tuple[dict, memoryview]:
        info = header.get(t_name)
        if not isinstance(info, dict):
            raise ValueError(f"missing tensor {t_name!r} in {st_path}")
        s_off, e_off = info["data_offsets"]
        return info, memoryview(raw)[data_base + int(s_off):data_base + int(e_off)]

    def _get_tensor(t_name: str):
        if t_name in cache:
            return cache[t_name]
        info, mv = _get_raw_bytes(t_name)
        dt_code = info["dtype"]
        shape = tuple(int(x) for x in info["shape"])
        if dt_code == "BF16":
            if torch_mod is None:
                arr = np.frombuffer(mv, dtype="<u2").copy().reshape(shape)
                cache[t_name] = arr
                return arr
            t = torch_mod.frombuffer(bytearray(mv), dtype=torch_mod.bfloat16).clone().reshape(shape)
            cache[t_name] = t
            return t
        np_dt = _SAFETENSORS_NP_DTYPES.get(dt_code)
        if np_dt is None:
            raise ValueError(f"unsupported safetensors dtype {dt_code!r} in {st_path}")
        arr = np.frombuffer(mv, dtype=np_dt).copy().reshape(shape)
        val = torch_mod.from_numpy(arr) if torch_mod is not None else arr
        cache[t_name] = val
        return val

    _, st_mv = _get_raw_bytes("__nnunet_checkpoint_state__")
    state_obj = json.loads(bytes(st_mv).decode("utf-8"))
    if keys is None:
        return _decode_nnunet_tagged_json(state_obj, _get_tensor, torch_mod)
    return {k: _decode_nnunet_tagged_json(state_obj[k], _get_tensor, torch_mod) for k in keys if k in state_obj}


def _initialize_nnunet_predictor(predictor, m_folder: Path, use_folds: tuple, ckpt_name: str) -> None:
    import importlib.util, inspect
    if ckpt_name.endswith(".pth") or importlib.util.find_spec("nnunetv2.utilities.checkpoints") is not None:
        predictor.initialize_from_trained_model_folder(
            str(m_folder), use_folds=use_folds, checkpoint_name=ckpt_name,
        )
        return

    from nnunetv2.utilities.find_objects import recursive_find_trainer_class_by_name
    from nnunetv2.utilities.label_handling.label_handling import determine_num_input_channels
    from nnunetv2.utilities.plans_handling.plans_handler import PlansManager

    dataset_json = json.loads(_read_rel_bytes_nofollow(m_folder, "dataset.json").decode("utf-8"))
    plans = json.loads(_read_rel_bytes_nofollow(m_folder, "plans.json").decode("utf-8"))
    plans_manager = PlansManager(plans)
    parameters = []
    trainer_name = None
    configuration_name = None
    mirror_axes = None
    for idx, f in enumerate(use_folds):
        f_tag = f if f == "all" else int(f)
        ck = load_nnunet_safetensors_checkpoint(
            m_folder / f"fold_{f_tag}" / ckpt_name,
            keys=("network_weights", "trainer_name", "init_args", "inference_allowed_mirroring_axes"),
            as_torch=True,
        )
        if idx == 0:
            trainer_name = ck["trainer_name"]
            configuration_name = ck["init_args"]["configuration"]
            mirror_axes = ck.get("inference_allowed_mirroring_axes")
        parameters.append(ck["network_weights"])

    cfg_mgr = plans_manager.get_configuration(configuration_name)
    in_ch = determine_num_input_channels(plans_manager, cfg_mgr, dataset_json)
    out_ch = plans_manager.get_label_manager(dataset_json).num_segmentation_heads
    trainer_cls = recursive_find_trainer_class_by_name(trainer_name)
    sig = inspect.signature(trainer_cls.build_network_architecture)
    if "plans_manager" in sig.parameters:
        net = trainer_cls.build_network_architecture(plans_manager, cfg_mgr, in_ch, out_ch, enable_deep_supervision=False)
    else:
        net = trainer_cls.build_network_architecture(
            cfg_mgr.network_arch_class_name, cfg_mgr.network_arch_init_kwargs,
            cfg_mgr.network_arch_init_kwargs_req_import, in_ch, out_ch, enable_deep_supervision=False,
        )
    net.load_state_dict(parameters[0])
    predictor.manual_initialization(net, plans_manager, cfg_mgr, parameters, dataset_json, trainer_name, mirror_axes)


def run_nnunet_panorama_local(
    nii_bytes: bytes,
    device: str = "gpu",
    allow_noncommercial: bool = True,
    commercial_only: bool = False,
) -> tuple[dict, bytes]:
    """Run MIC-DKFZ/nnUNet_panorama ResEncUNet-L (Lancet Oncology 2026, CC-BY-NC-SA-4.0) 6-class 3D segmentation in /dev/shm."""
    require_worker_noncommercial_opt_in(
        "nnunet_panorama",
        caller_acknowledged=bool(allow_noncommercial),
        commercial_only=bool(commercial_only),
    )
    import numpy as np
    import SimpleITK as sitk
    import torch
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor

    resolved = resolve_panorama_dir()
    if resolved is None:
        raise RuntimeError(
            "PANORAMA ResEncUNet-L SHA-256 manifest-verified checkpoint directory (fold_all/checkpoint_final.safetensors or .pth) not found"
        )
    m_folder, ckpt_name = resolved

    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcpan_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_dir = tmp / "in"
        out_dir = tmp / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        in_f = in_dir / "case_0000.nii.gz"
        in_f.write_bytes(nii_bytes)

        predictor = nnUNetPredictor(
            tile_step_size=0.5,
            use_gaussian=True,
            use_mirroring=False,
            perform_everything_on_device=(dev.type == "cuda"),
            device=dev,
            verbose=False,
            verbose_preprocessing=False,
            allow_tqdm=False,
        )
        _initialize_nnunet_predictor(predictor, m_folder, use_folds=("all",), ckpt_name=ckpt_name)
        predictor.predict_from_files(
            [[str(in_f)]], [str(out_dir / "case.nii.gz")],
            save_probabilities=False, overwrite=True,
            num_processes_preprocessing=1, num_processes_segmentation_export=1,
        )
        seg_sitk = sitk.ReadImage(str(out_dir / "case.nii.gz"))
        seg_arr = sitk.GetArrayViewFromImage(seg_sitk)

        tar_buf = io.BytesIO()
        exported = []
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for lbl_val, fname in PANORAMA_LABELS.items():
                sub = (seg_arr == lbl_val).astype(np.uint8)
                if int(sub.sum()) == 0:
                    continue
                m_im = sitk.GetImageFromArray(sub)
                m_im.CopyInformation(seg_sitk)
                out_p = tmp / fname
                sitk.WriteImage(m_im, str(out_p), useCompression=True)
                tf.add(str(out_p), arcname=fname)
                exported.append(fname)
        tb = tar_buf.getvalue()
        return {"ok": True, "model": "nnUNet_PANORAMA_ResEncUNetL_fold_all", "license": "CC-BY-NC-SA-4.0 (research/personal non-commercial)", "masks": exported, "payload_bytes": len(tb)}, tb


def run_nnunet_panther_mr_local(nii_bytes: bytes, device: str = "gpu") -> tuple[dict, bytes]:
    """Run DKFZ PANTHER Task 1 winning team's released single-fold (fold_0, CC-BY-4.0, MedIA 2026; not the 6-fold competition ensemble) T1w CE MRI Pancreatic Tumor 3D ResEncUNet-L in /dev/shm."""
    import numpy as np
    import SimpleITK as sitk
    import torch
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor

    resolved = resolve_panther_dir()
    if resolved is None:
        raise RuntimeError(
            "PANTHER MRI SHA-256 manifest-verified checkpoint directory (fold_0/checkpoint_best.pth) not found"
        )
    w_root, ckpt_name = resolved

    dev = torch.device("cuda:0" if (device == "gpu" and torch.cuda.is_available()) else "cpu")
    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcpanther_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        ext_tr = tmp / "ext_trainer"
        ext_tr.mkdir(mode=0o700)
        (ext_tr / "nnUNetTrainer1e3.py").write_text(
            "from nnunetv2.training.nnUNetTrainer.nnUNetTrainer import nnUNetTrainer\n"
            "class nnUNetTrainer1e3(nnUNetTrainer):\n    pass\n",
            encoding="utf-8",
        )
        os.environ["nnUNet_extTrainer"] = str(ext_tr)
        in_dir = tmp / "in"
        out_dir = tmp / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        in_f = in_dir / "case_0000.nii.gz"
        in_f.write_bytes(nii_bytes)

        predictor = nnUNetPredictor(
            tile_step_size=0.5,
            use_gaussian=True,
            use_mirroring=False,
            perform_everything_on_device=(dev.type == "cuda"),
            device=dev,
            verbose=False,
            verbose_preprocessing=False,
            allow_tqdm=False,
        )
        _initialize_nnunet_predictor(predictor, w_root, use_folds=(0,), ckpt_name=ckpt_name)
        predictor.predict_from_files(
            [[str(in_f)]], [str(out_dir / "case.nii.gz")],
            save_probabilities=False, overwrite=True,
            num_processes_preprocessing=1, num_processes_segmentation_export=1,
        )
        seg_sitk = sitk.ReadImage(str(out_dir / "case.nii.gz"))
        seg_arr = sitk.GetArrayFromImage(seg_sitk)

        tar_buf = io.BytesIO()
        exported = []
        mask_defs = [
            ("mr_pancreatic_tumor.nii.gz", (seg_arr == 1)),
            ("mr_pancreas_parenchyma.nii.gz", (seg_arr == 2)),
            ("mr_pancreas_whole.nii.gz", (seg_arr == 1) | (seg_arr == 2)),
        ]
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for fname, b_arr in mask_defs:
                sub = b_arr.astype(np.uint8)
                if int(sub.sum()) == 0:
                    continue
                m_im = sitk.GetImageFromArray(sub)
                m_im.CopyInformation(seg_sitk)
                out_p = tmp / fname
                sitk.WriteImage(m_im, str(out_p), useCompression=True)
                tf.add(str(out_p), arcname=fname)
                exported.append(fname)
        tb = tar_buf.getvalue()
        return {"ok": True, "model": "nnUNet_PANTHER_Task1_T1CE_MRI_ResEncUNetL_fold_0", "license": "CC-BY-4.0", "masks": exported, "payload_bytes": len(tb)}, tb


def run_merlin_3d_local(nii_bytes: bytes, custom_findings: list[str] | None = None) -> tuple[dict, bytes]:
    """Run Stanford Merlin (Nature 2026, MIT License) 3D Abdominal CT Foundation VLM zero-shot finding screen in /dev/shm."""
    import torch
    from merlin import Merlin
    from merlin.data.monai_transforms import ImageTransforms

    findings = [str(f).strip() for f in (custom_findings or DEFAULT_MERLIN_FINDINGS) if str(f).strip()][:32]
    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")

    with tempfile.TemporaryDirectory(dir=_shm_dir(), prefix="mcmerlin_") as tmp_s:
        tmp = Path(tmp_s)
        os.chmod(tmp, 0o700)
        in_nii = tmp / "scan.nii.gz"
        in_nii.write_bytes(nii_bytes)

        vol_t = ImageTransforms({"image": str(in_nii)})["image"].unsqueeze(0).to(dev)
        model = Merlin().to(dev)
        model.eval()

        pos_prompts = [f"there is {f}." for f in findings]
        neg_prompts = [f"no {f}." for f in findings]
        all_prompts = pos_prompts + neg_prompts

        with torch.no_grad():
            img_feat, _ehr_feat, txt_feat = model(vol_t, all_prompts)
            scale = model.model.logit_scale.exp().clamp(max=100.0)
            sims = (img_feat @ txt_feat.T)[0]  # [2N]
            n = len(findings)
            pos_s = sims[:n]
            neg_s = sims[n:]
            logits_pair = torch.stack([scale * pos_s, scale * neg_s], dim=-1)
            probs = torch.softmax(logits_pair, dim=-1)[:, 0].cpu().numpy()
            pos_raw = pos_s.cpu().numpy()
            neg_raw = neg_s.cpu().numpy()

        ranked = []
        for idx, f_name in enumerate(findings):
            ranked.append(dict(
                finding=f_name,
                contrastive_probability=round(float(probs[idx]), 4),
                cosine_pos=round(float(pos_raw[idx]), 4),
                cosine_neg=round(float(neg_raw[idx]), 4),
                cosine_margin=round(float(pos_raw[idx] - neg_raw[idx]), 4),
            ))
        ranked.sort(key=lambda x: x["contrastive_probability"], reverse=True)
        return {"ok": True, "model": "stanford_merlin_3d_vlm_nature2026", "license": "MIT", "findings": ranked}, b""


def run_vlm_dual_ocr_local(
    img_bytes: bytes,
    suffix: str = ".png",
    allow_noncommercial: bool = True,
    commercial_only: bool = False,
) -> tuple[dict, bytes]:
    """Run offline Dual-Channel Consensus Extraction: Channel A (RapidOCR) + Channel B (Qwen2.5-VL-3B-Instruct Qwen Research License) in /dev/shm."""
    require_worker_noncommercial_opt_in(
        "vlm_dual_ocr",
        caller_acknowledged=bool(allow_noncommercial),
        commercial_only=bool(commercial_only),
    )
    import torch
    from PIL import Image
    from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration

    ocr_meta, _ = run_ocr_local(img_bytes, suffix=suffix)
    q_bundle = resolve_qwen25vl_bundle()
    if q_bundle is None:
        raise RuntimeError("Qwen2.5-VL-3B-Instruct complete verified weights directory (including chat_template + safetensors) not found")
    w_root, validated_template = q_bundle

    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if dev.type == "cuda" else torch.float32
    os.environ.setdefault("TRITON_CACHE_DIR", "/dev/shm/mc_triton")
    processor = AutoProcessor.from_pretrained(
        str(w_root), min_pixels=256 * 28 * 28, max_pixels=1280 * 28 * 28, local_files_only=True,
    )
    model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
        str(w_root), torch_dtype=dtype, attn_implementation="sdpa", local_files_only=True, use_safetensors=True,
    ).to(dev)
    model.eval()

    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    prompt = (
        "Read this medical document carefully. Output ONLY valid JSON with keys: "
        '{"document_type": "lab_slip|pathology|operative|imaging|other", '
        '"date": "YYYY-MM-DD or empty", '
        '"labs": [{"test": "exact test name", "value": "exact numeric/string result", "unit": "unit"}], '
        '"key_findings": "concise verbatim summary"}. Do not guess unreadable digits.'
    )
    messages = [{"role": "user", "content": [{"type": "image", "image": im}, {"type": "text", "text": prompt}]}]
    text_in = processor.apply_chat_template(
        messages, chat_template=validated_template, tokenize=False, add_generation_prompt=True
    )
    inputs = processor(text=[text_in], images=[im], padding=True, return_tensors="pt").to(dev)
    with torch.no_grad():
        gen_ids = model.generate(**inputs, max_new_tokens=768, do_sample=False)
    gen_trim = [out_ids[len(in_ids):] for in_ids, out_ids in zip(inputs.input_ids, gen_ids)]
    raw_vlm = processor.batch_decode(gen_trim, skip_special_tokens=True)[0].strip()

    vlm_json = {}
    m_j = re.search(r"\{[\s\S]*\}", raw_vlm)
    if m_j:
        try:
            vlm_json = json.loads(m_j.group(0))
        except Exception:
            vlm_json = {"raw_output": raw_vlm}

    return {
        "ok": True,
        "channel_a_rapidocr": ocr_meta,
        "channel_b_vlm": {"model": "Qwen2.5-VL-3B-Instruct", "license": "LicenseRef-Qwen-Research", "parsed": vlm_json, "raw": raw_vlm},
    }, b""


def handle_one(header: dict, payload: bytes) -> tuple[dict, bytes]:
    action = header.get("action")
    if action == "ping":
        return probe_gpu(), b""
    if action == "totalseg":
        task = str(header.get("task", "total"))
        fast = bool(header.get("fast", False))
        roi_subset = header.get("roi_subset")
        validate_totalseg_options(task, fast=fast, roi_subset=roi_subset)
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_totalseg_local(
            payload,
            task=task,
            fast=fast,
            roi_subset=roi_subset,
            device=dev,
        )
    if action == "monai_pancreas_tumor":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_monai_pancreas_tumor_local(payload, device=dev)
    if action == "nnunet_panorama":
        caller_co = header.get("commercial_only") is True or header.get("allow_noncommercial") is False
        require_worker_noncommercial_opt_in(
            "nnunet_panorama",
            caller_acknowledged=not caller_co,
            commercial_only=caller_co,
        )
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_nnunet_panorama_local(payload, device=dev, allow_noncommercial=True)
    if action == "nnunet_panther_mr":
        dev = str(header.get("device", "gpu")).strip().lower()
        info = probe_gpu()
        if dev == "gpu" and not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: GPU execution requested (device='gpu'), but CUDA is unavailable on worker")
        return run_nnunet_panther_mr_local(payload, device=dev)
    if action == "merlin_3d":
        info = probe_gpu()
        if not info["cuda_available"]:
            raise RuntimeError("Zero-Fallback gate: Merlin 3D VLM requires CUDA on GPU worker")
        return run_merlin_3d_local(payload, custom_findings=header.get("custom_findings"))
    if action == "vlm_dual_ocr":
        caller_co = header.get("commercial_only") is True or header.get("allow_noncommercial") is False
        require_worker_noncommercial_opt_in(
            "vlm_dual_ocr",
            caller_acknowledged=not caller_co,
            commercial_only=caller_co,
        )
        return run_vlm_dual_ocr_local(payload, suffix=str(header.get("suffix", ".png")), allow_noncommercial=True)
    if action == "xray_18":
        return run_xray_18_local(payload)
    if action == "ocr":
        return run_ocr_local(payload, suffix=str(header.get("suffix", ".png")))
    raise ValueError(f"unknown gpu worker action: {action}")


def main():
    os.umask(0o077)
    if os.environ.get("SSH_ORIGINAL_COMMAND"):
        sys.exit(126)
    raw_out = sys.stdout.buffer
    try:
        header, payload = read_packet(sys.stdin.buffer)
        with contextlib.redirect_stdout(sys.stderr):
            meta, out_bytes = handle_one(header, payload)
        write_packet(raw_out, meta, out_bytes)
    except Exception as exc:
        write_packet(raw_out, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, b"")
        sys.exit(1)


if __name__ == "__main__":
    main()
