"""Deterministic pure VM-Core clinical & engineering problem planner (`medcare.planner.v1`)."""
import contextlib, copy, csv, datetime, errno, hashlib, importlib.util, io, json, logging, os, re, shutil, stat, subprocess, sys, tomllib, tracemalloc, zlib
from pathlib import Path
from . import __version__, clinical, intake_local, packs, plugin_loader, portal_index, probe, profiles, reconcile, site_config, sync
from .viewer import ENGINE_ROOT

PLANNER_SCHEMA = "medcare.planner.v1"
PROBLEM_IDS = (
    "P1_dirty_intake_and_scanned_pdf",
    "P2_cross_hospital_conservation_and_units",
    "P3_quantitative_imaging_reconciliation",
    "P4_dual_track_family_and_mdt_reports",
    "P5_single_patient_isolation_and_mcp",
    "P6_streaming_memory_and_fd_bounds",
    "P7_upstream_model_license_honesty",
    "P8_cleanroom_out_of_box_readiness",
)
BUILTIN_SKILLS = (
    "medcare-autopilot",
    "medcare-onboarding",
    "medcare-pack-ops",
    "clinical-review",
    "medical-report-typesetting",
    "hospital-portal-intake",
)
_TS_TITLE = "TotalSeg" + "mentator"
_SOUL_PATIENT_RE = re.compile(r"当前患者数据目录\*\*：`([^`\r\n]+)`")
_TEMPLATE_MARKERS = ("example-slip-01", "example-note", "示例部位", "待匹配光盘或只读到报告", "待录入")
VERIFIED_DOCUMENT_REVIEW_STATUSES = frozenset({
    "verified_by_human",
    "human_verified",
    "clinician_verified",
    "verified",
    "hospital_verbatim",
    "原单核对",
    "原报告核对",
    "原图切片核对",
    "病历核对",
    "出院小结核对",
    "病理原单核对",
    "人工核对",
    "人工已核",
    "已核对",
    "已核",
    "跳变已核",
    "急变已核",
    "复测已核",
    "复测确认",
    "跨院换算已核",
    "单位换算已核",
    "换算对齐",
    "delta_verified",
    "delta_checked",
    "unit_aligned",
    "unit_harmonized_verified",
})
VERIFIED_CSV_REVIEW_STATUSES = VERIFIED_DOCUMENT_REVIEW_STATUSES | frozenset({"家属实测"})
VERIFIED_IMAGING_INDEX_STATUSES = frozenset({
    "matched_raw_dicom",
    "matched_dicom",
    "matched",
    "verified",
    "report_only_verified",
    "已匹配",
    "已匹配原片",
    "已核对",
    "原单核对",
    "已核",
})
_SHA256_FULL_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{16,64}$")
_FAMILY_5Q_GROUPS = (
    ("condition", ("当前", "状况", "病情", "化验对比", "胆红素", "condition", "status")),
    ("nutrition_gap", ("NRS-2002", "营养", "白蛋白", "nutrition", "albumin")),
    ("preop_intake", ("营养粉", "饮食", "多吃", "补钾", "enteral", "diet")),
    ("safety_precautions", ("停药", "停换", "紧急就医", "危险", "注意事项", "护管", "safety", "washout")),
    ("surgical_decision", ("手术", "入院", "主管医师", "主管医生", "照念提问", "surgery", "attending")),
)
_META_TRACK_RE = re.compile(
    r'<meta\b[^>]*\bname\s*=\s*["\']medcare-track["\'][^>]*\bcontent\s*=\s*["\']([^"\']+)["\'][^>]*>',
    re.IGNORECASE,
)
_META_TRACK_REV_RE = re.compile(
    r'<meta\b[^>]*\bcontent\s*=\s*["\']([^"\']+)["\'][^>]*\bname\s*=\s*["\']medcare-track["\'][^>]*>',
    re.IGNORECASE,
)
_EVIDENCE_ROLE_RE = re.compile(
    r'\bdata-mc-evidence-role\s*=\s*["\']([a-z0-9_-]+)["\']',
    re.IGNORECASE,
)
_QUANT_RECONCILE_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:mm|cm|mL|ml|HU)\b|\bSe\d+\s*Im\d+\b|data-mc-slice\s*=)",
    re.IGNORECASE,
)


def count_open_fds() -> set[str]:
    proc_fd = Path("/proc/self/fd")
    if proc_fd.is_dir():
        return set(os.listdir(proc_fd))
    open_set: set[str] = set()
    for fd in range(0, 256):
        try:
            os.fstat(fd)
            open_set.add(str(fd))
        except OSError:
            pass
    return open_set


def read_abs_file_nofollow(raw_path: str | Path, *, max_bytes: int = 8_000_000) -> tuple[bytes | None, str | None]:
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        return None, f"invalid file path syntax: {raw_path!r}"
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        return None, f"unsafe parent traversal '..' forbidden: {raw_path!r}"
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        return None, f"unsafe parent traversal '..' forbidden: {raw_path!r}"
    parts = list(p.parts[1:])
    if not parts:
        return None, f"expected regular file path, got root: {raw_path!r}"

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.open(str(Path(p.anchor)), os.O_RDONLY | o_dir)
    cur_label = Path(p.anchor)
    try:
        for idx, seg in enumerate(parts[:-1]):
            cur_label = cur_label / seg
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except FileNotFoundError:
                return None, f"parent directory not found: {cur_label}"
            except OSError as exc:
                if exc.errno == errno.ELOOP and sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc"):
                    res_root = cur_label.resolve(strict=True)
                    nfd = os.open(str(res_root), os.O_RDONLY | o_dir | o_nofollow)
                    cur_label = res_root
                elif exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    return None, f"symlink or non-directory component forbidden in path: {cur_label}"
                else:
                    return None, f"unable to traverse directory {cur_label}: {exc}"
            os.close(dfd)
            dfd = nfd

        leaf = parts[-1]
        target_label = cur_label / leaf
        try:
            ffd = os.open(leaf, os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except FileNotFoundError:
            return None, f"file not found: {target_label}"
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, f"symlink forbidden at file: {target_label}"
            return None, f"unable to open file {target_label}: {exc}"
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                return None, f"non-regular file forbidden: {target_label}"
            if st.st_size > max_bytes:
                return None, f"file exceeds size cap ({st.st_size} > {max_bytes}): {target_label}"
            chunks: list[bytes] = []
            rem = st.st_size
            while rem > 0:
                b = os.read(ffd, min(65536, rem))
                if not b:
                    break
                chunks.append(b)
                rem -= len(b)
            return b"".join(chunks), None
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)


def inspect_path_safety(
    raw_path: str | Path,
    *,
    forbid_inside_engine: bool = True,
) -> tuple[Path | None, list[str]]:
    issues: list[str] = []
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        return None, [f"invalid directory path syntax: {raw_path!r}"]
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        return None, [f"unsafe parent traversal '..' forbidden: {raw_path!r}"]
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        return None, [f"unsafe parent traversal '..' forbidden: {raw_path!r}"]

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    my_uid = os.geteuid()
    dfd = os.open(str(Path(p.anchor)), os.O_RDONLY | o_dir)
    cur = Path(p.anchor)
    try:
        for idx, part in enumerate(p.parts[1:]):
            nxt = cur / part
            try:
                nfd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except FileNotFoundError:
                return None, [f"directory path does not exist: {nxt}"]
            except OSError as exc:
                if exc.errno == errno.ELOOP and sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                    res_r = nxt.resolve(strict=True)
                    nfd = os.open(str(res_r), os.O_RDONLY | o_dir | o_nofollow)
                    nxt = res_r
                elif exc.errno == errno.ELOOP:
                    return None, [f"symlink component forbidden in directory path: {nxt}"]
                elif exc.errno == errno.ENOTDIR:
                    return None, [f"non-directory component in path: {nxt}"]
                else:
                    return None, [f"unable to open path component {nxt}: {exc}"]
            st = os.fstat(nfd)
            if st.st_uid not in (my_uid, 0):
                issues.append(f"foreign directory ownership forbidden (uid={st.st_uid} != {my_uid}): {nxt}")
            is_leaf = idx == len(p.parts) - 2
            if is_leaf:
                if st.st_mode & 0o002:
                    issues.append(f"world-writable directory forbidden: {nxt}")
            elif (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                issues.append(f"non-sticky world-writable ancestor directory forbidden: {nxt}")
            os.close(dfd)
            dfd = nfd
            cur = nxt

        proc_fd = Path(f"/proc/self/fd/{dfd}")
        resolved = Path(os.readlink(proc_fd)) if proc_fd.exists() else cur.resolve(strict=True)
    finally:
        os.close(dfd)

    if resolved == Path("/") or any(resolved == Path(sp) or resolved.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")):
        issues.append(f"unsafe system directory forbidden: {resolved}")
        return None, issues
    if forbid_inside_engine and (resolved == ENGINE_ROOT or resolved.is_relative_to(ENGINE_ROOT)):
        issues.append(f"patient/agent directory must reside outside medcare engine repository: {resolved}")
    return resolved, issues


@contextlib.contextmanager
def open_dir_nofollow_ctx(abs_dir: Path):
    fd = packs._open_dir_fd_strict_nofollow(abs_dir, create=False)
    try:
        yield fd
    finally:
        os.close(fd)


def read_rel_bytes_at_fd(root_fd: int, root_label: Path, rel_path: str | Path, *, max_bytes: int = 8_000_000) -> bytes | None:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        return None
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(root_fd)
    try:
        for seg in parts[:-1]:
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {root_label / rel}") from exc
                raise
            os.close(dfd)
            dfd = nfd
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden at file: {root_label / rel}") from exc
            raise
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular file forbidden: {root_label / rel}")
            if st.st_size > max_bytes:
                raise ValueError(f"file exceeds size cap ({st.st_size} > {max_bytes}): {root_label / rel}")
            chunks: list[bytes] = []
            rem = st.st_size
            while rem > 0:
                buf = os.read(ffd, min(65536, rem))
                if not buf:
                    break
                chunks.append(buf)
                rem -= len(buf)
            return b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)


def scan_tree_at_fd(
    root_fd: int,
    rel_sub: str = "",
    *,
    skip_dirs: frozenset[str] = frozenset({".git", "__pycache__"}),
    skip_files: frozenset[str] = frozenset({".DS_Store"}),
) -> tuple[list[str], list[str], list[str]]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    reg_files: list[str] = []
    symlinks: list[str] = []
    irregulars: list[str] = []

    start_fd = os.dup(root_fd)
    try:
        if rel_sub:
            parts = [pt for pt in Path(rel_sub).parts if pt not in ("", ".")]
            cur_rel = ""
            for seg in parts:
                cur_rel = f"{cur_rel}/{seg}" if cur_rel else seg
                try:
                    nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=start_fd)
                except FileNotFoundError:
                    return [], [], []
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        return [], [cur_rel], []
                    if exc.errno == errno.ENOTDIR:
                        return [], [], [cur_rel]
                    raise
                os.close(start_fd)
                start_fd = nfd

        def _walk(cur_fd: int, prefix: str) -> None:
            os.lseek(cur_fd, 0, os.SEEK_SET)
            with os.scandir(cur_fd) as it:
                entries = sorted(it, key=lambda e: e.name)
            for ent in entries:
                if ent.name in skip_files:
                    continue
                if ent.name in skip_dirs and not ent.is_symlink():
                    continue
                rel = f"{prefix}/{ent.name}" if prefix else ent.name
                if ent.is_symlink():
                    symlinks.append(rel)
                    continue
                if ent.is_dir(follow_symlinks=False):
                    try:
                        sfd = os.open(ent.name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            symlinks.append(rel)
                            continue
                        raise
                    try:
                        _walk(sfd, rel)
                    finally:
                        os.close(sfd)
                elif ent.is_file(follow_symlinks=False):
                    reg_files.append(rel)
                else:
                    irregulars.append(rel)

        _walk(start_fd, rel_sub.strip("/"))
        return sorted(reg_files), sorted(symlinks), sorted(irregulars)
    finally:
        os.close(start_fd)


def build_hard_invariants() -> dict:
    return {
        "immutable": True,
        "items": [
            {
                "id": "INV1_zero_phi_engine_boundary",
                "title": "Zero-PHI & Pure VM-Core Engine Boundary",
                "rule": "Engine repository contains zero patient text/DICOMs/RFC1918 LAN IPs/credentials and zero GPU/CUDA imports in src/medcare_engine/; patient workspace outputs are scoped separately and never marked zero_phi.",
                "gate": "C4_zero_phi_and_secret_redline",
            },
            {
                "id": "INV2_four_way_evidence_separation",
                "title": "Strict 4-Way Clinical Evidence Separation",
                "rule": "Strictly separate hospital verbatim text, patient/family observations, non-diagnostic 16-bit DICOM/model measurements, and physician review questions; forbid AI definitive diagnosis or dosage-change imperatives.",
                "gate": "C2_four_way_separation_and_safety",
            },
            {
                "id": "INV3_numeric_provenance",
                "title": "End-to-End Visible & Declared Numeric Provenance",
                "rule": "All clinical report lab tables enforce data-mc-lab-table=\"strict\" with visible cell text matching declared data-mc-val/data-mc-lab-val and ledger truth, verified DICOM slice coordinates, and non-zero check1 applicable counts.",
                "gate": "C1_numeric_traceability",
            },
            {
                "id": "INV4_streaming_io_and_zero_fd_leak",
                "title": "O(1 Slice) Streaming DICOM I/O & Zero FD Leak",
                "rule": "DICOM indexing/scanning streams frame-by-frame via iter_pixels and stop_before_pixels=True with bounded micro-probe verification and open_fd_delta == 0 in audit runs.",
                "gate": "C7_resource_and_fd_bounds",
            },
            {
                "id": "INV5_license_and_capability_honesty",
                "title": "Catalog-Rebuilt Upstream License & Capability Honesty",
                "rule": "Reconstruct license/consent obligations strictly from built-in packs_catalog.json (--allow-noncommercial, --accept-gated-terms, read-only SHA-256 manifest verification) and separate unavailable (exit 3) from unverified_remote_target.",
                "gate": "C6_license_and_capability_honesty",
            },
            {
                "id": "INV6_single_patient_root_fd_and_mcp_isolation",
                "title": "Single-Patient Pinned root_fd & Complete Local 4-Tuple MCP Isolation",
                "rule": "All workspace and external --agent-dir reads use per-segment openat(O_NOFOLLOW) and verify complete active local 4-tuple MCP bindings (MEDCARE_PATIENT_DIR, MEDCARE_PROFILE, MEDCARE_HOME, MEDCARE_RECORDS).",
                "gate": "C5_single_patient_isolation",
            },
        ],
    }


def build_industry_landscape_refs() -> list[dict]:
    return [
        {
            "name": _TS_TITLE,
            "domain": "3D multi-organ CT/MR, Couinaud liver segments, vertebrae & teeth segmentation",
            "integration_tier": "optional_pack",
            "license_posture": "Apache-2.0",
            "reuse_vs_build": "Borrow pinned v2.18.0 upstream weights in GPU packs instead of training custom organ segmenters; build only deterministic LPS geometry/volume conservation checks.",
        },
        {
            "name": "MONAI",
            "domain": "3D pancreatic parenchyma & tumor DiNTS CT segmentation bundles",
            "integration_tier": "optional_pack",
            "license_posture": "Apache-2.0",
            "reuse_vs_build": "Borrow peer-reviewed MONAI Model Zoo bundles on the stateless GPU worker; build only zero-fallback dispatch and DICOM-SEG export glue.",
        },
        {
            "name": "nnU-Net",
            "domain": "Self-configuring 3D medical segmentation (PANTHER T1CE MRI, PANORAMA, Dental/ToothFairy2)",
            "integration_tier": "optional_pack",
            "license_posture": "Apache-2.0 framework; dataset-specific CC-BY-4.0 / CC-BY-NC-SA-4.0 weights",
            "reuse_vs_build": "Reuse upstream nnUNetv2 inference CLI/runners directly; build strict per-weight non-commercial hard gates (--allow-noncommercial) and SHA-256 manifest verification.",
        },
        {
            "name": "SimpleITK",
            "domain": "Pure-CPU C++ 3D Mattes-MI registration, Maurer distance maps, MPR/CPR & NIfTI I/O",
            "integration_tier": "vm_core",
            "license_posture": "Apache-2.0",
            "reuse_vs_build": "Reuse SimpleITK C++ spatial primitives in Pure VM Core (zero GPU required); build deterministic 360-degree vessel-contact and Couinaud territory calculators.",
        },
        {
            "name": "Poppler",
            "domain": "Offline embedded PDF text-layer extraction (pdftotext -layout)",
            "integration_tier": "vm_core",
            "license_posture": "GPL CLI subprocess tool (OS package poppler-utils)",
            "reuse_vs_build": "Invoke pdftotext via clean stdin/stdout subprocess for digital PDFs; build explicit empty-text & font-object detection so scanned/blank PDFs never masquerade as extracted.",
        },
        {
            "name": "RapidOCR",
            "domain": "Offline ONNXRuntime PP-OCRv4 Chinese/English medical slip detection & recognition",
            "integration_tier": "vm_core_optional_and_pack",
            "license_posture": "Apache-2.0",
            "reuse_vs_build": "Reuse RapidOCR ONNX models for CPU/GPU OCR; build OpenCV perspective dewarping, 2-column hospital slip gutter splitting, and 1:1 row-strip verification HTML.",
        },
        {
            "name": "Tesseract",
            "domain": "Offline CLI OCR fallback (chi_sim+eng)",
            "integration_tier": "vm_core_optional",
            "license_posture": "Apache-2.0",
            "reuse_vs_build": "Reuse system tesseract-ocr binary as zero-Python-weight fallback when RapidOCR is absent; surface honest skipped_missing_tool status when neither OCR backend is installed.",
        },
        {
            "name": "Google HAI-DEF / MedGemma / MedSigLIP",
            "domain": "High-resolution 448px medical vision-language encoding & 4B/27B multimodal clinical reasoning",
            "integration_tier": "optional_pack",
            "license_posture": "LicenseRef-Google-HAI-DEF (gated terms acceptance required)",
            "reuse_vs_build": "Borrow official pinned Hugging Face revisions scaled by VRAM/UMA tier; build --accept-gated-terms consent enforcement and strict non-diagnostic 4-way evidence framing.",
        },
    ]


def compute_plan_digest(plan_payload: dict) -> str:
    clean = {k: v for k, v in plan_payload.items() if k != "plan_digest"}
    canon = json.dumps(clean, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()


def _is_template_only_records(files: dict[str, str]) -> bool:
    if not files:
        return True
    non_empty = 0
    for rel, txt in files.items():
        if rel.endswith(".gitkeep"):
            continue
        stripped = txt.strip()
        if not stripped:
            continue
        if any(m in stripped for m in _TEMPLATE_MARKERS):
            continue
        if rel.endswith(".csv"):
            rows = list(csv.reader(io.StringIO(stripped)))
            if len(rows) <= 1:
                continue
        non_empty += 1
    return non_empty == 0


def _load_patient_text_files_at_fd(prof_fd: int, prof_dir: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for base in ("records", "imaging"):
        reg, _, _ = scan_tree_at_fd(prof_fd, base)
        for rel in reg:
            if sync.snapshot_eligible(rel):
                raw = read_rel_bytes_at_fd(prof_fd, prof_dir, rel)
                if raw is not None:
                    files[rel] = raw.decode("utf-8", errors="replace")
    return files


def _all_review_parts_allowed(s: str, allowed: frozenset[str]) -> bool:
    parts = [p.strip() for p in re.split(r"[·,;，；|+]+", s) if p.strip()]
    return bool(parts) and all((p.lower() in allowed or p in allowed) for p in parts)


def is_verified_document_review_status(raw_rev: str) -> bool:
    s = (raw_rev or "").strip()
    if not s or any(m in s for m in _TEMPLATE_MARKERS):
        return False
    return _all_review_parts_allowed(s, VERIFIED_DOCUMENT_REVIEW_STATUSES)


def is_verified_csv_review_status(raw_rev: str, *, allow_family_log: bool = False) -> bool:
    s = (raw_rev or "").strip()
    if not s or any(m in s for m in _TEMPLATE_MARKERS):
        return False
    allowed = VERIFIED_CSV_REVIEW_STATUSES if allow_family_log else VERIFIED_DOCUMENT_REVIEW_STATUSES
    return _all_review_parts_allowed(s, allowed)


def _parse_inbox_source_and_digest(raw_src: str, row: dict) -> tuple[str, str]:
    s = (raw_src or "").strip()
    if not s or any(m in s for m in _TEMPLATE_MARKERS):
        return "", ""
    digest = str(row.get("source_sha256") or "").strip().lower()
    if "@" in s:
        base_s, _, cand_tail = s.rpartition("@")
        cand_d = cand_tail.partition("#")[0].strip().lower()
        if _SHA_PREFIX_RE.fullmatch(cand_d):
            s = base_s.strip()
            digest = digest or cand_d
    elif "#sha256=" in s.lower():
        idx_h = s.lower().rfind("#sha256=")
        cand_d = s[idx_h + 8:].partition("#")[0].strip().lower()
        if _SHA_PREFIX_RE.fullmatch(cand_d):
            s = s[:idx_h].strip()
            digest = digest or cand_d
    s = s.partition("#")[0].strip()
    if not digest:
        loc_s = str(row.get("locator") or row.get("handoff_line") or "").strip()
        m_loc = re.search(r"(?:@|sha256[=:])([0-9a-fA-F]{16,64})\b", loc_s)
        if m_loc:
            digest = m_loc.group(1).lower()
    norm_rel = s.replace("\\", "/").lstrip("./")
    if norm_rel.startswith("inbox/"):
        norm_rel = norm_rel[len("inbox/"):]
    if not norm_rel or ".." in Path(norm_rel).parts:
        return "", ""
    if digest and not _SHA_PREFIX_RE.fullmatch(digest):
        return norm_rel, "INVALID_DIGEST"
    return norm_rel, digest


def _collect_human_verified_sources(files: dict[str, str]) -> dict:
    verified_digests: dict[str, set[str]] = {}
    unverified_refs: set[str] = set()
    digestless_refs: set[str] = set()
    for rel, txt in files.items():
        if not rel.endswith(".csv") or rel == "imaging/index.csv" or not txt.strip():
            continue
        try:
            reader = csv.DictReader(io.StringIO(txt))
            for row in reader:
                raw_src = str(row.get("source") or row.get("report_id") or "").strip()
                src_rel, dig = _parse_inbox_source_and_digest(raw_src, row)
                if not src_rel:
                    continue
                rev = str(row.get("review") or "").strip()
                if not is_verified_document_review_status(rev):
                    unverified_refs.add(src_rel)
                    continue
                if not dig or dig == "INVALID_DIGEST":
                    digestless_refs.add(src_rel)
                    continue
                verified_digests.setdefault(src_rel, set()).add(dig)
        except Exception:
            continue
    return {
        "verified_digests": verified_digests,
        "unverified_refs": unverified_refs,
        "digestless_refs": digestless_refs,
    }


def inspect_inbox_and_drafts(
    prof_fd: int,
    prof_dir: Path,
    st_fd: int | None,
    st_dir: Path,
    files: dict[str, str] | None = None,
) -> dict:
    inbox_files_raw, inbox_syms, inbox_irreg = scan_tree_at_fd(prof_fd, "inbox")
    inbox_files = [
        r[len("inbox/"):] for r in inbox_files_raw
        if r.startswith("inbox/") and not Path(r).name.startswith(".")
    ]
    inbox_set = set(inbox_files)
    src_audit = _collect_human_verified_sources(files or {})
    csv_verified_digests = src_audit["verified_digests"]
    csv_unverified_refs = src_audit["unverified_refs"]
    csv_digestless_refs = src_audit["digestless_refs"]

    has_pdf = bool(shutil.which("pdftotext"))
    has_pdftoppm = bool(shutil.which("pdftoppm"))
    has_rapid = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    has_tess = bool(shutil.which("tesseract"))
    scanned_pdf_ocr_ready = bool(has_pdftoppm and (has_rapid or has_tess))

    inbox_sha_by_rel: dict[str, str] = {}
    inbox_bytes_by_rel: dict[str, bytes] = {}
    inbox_line_counts: dict[str, int] = {}
    inbox_csv_row_max: dict[str, int] = {}
    for rel in inbox_files:
        raw_in = read_rel_bytes_at_fd(prof_fd, prof_dir, f"inbox/{rel}", max_bytes=32_000_000) or b""
        inbox_bytes_by_rel[rel] = raw_in
        inbox_sha_by_rel[rel] = hashlib.sha256(raw_in).hexdigest()
        ext_in = Path(rel).suffix.lower()
        if ext_in not in (".pdf", *intake_local.IMAGE_EXTS):
            try:
                txt_in = raw_in.decode("utf-8")
            except UnicodeDecodeError:
                txt_in = None
            if txt_in is not None:
                inbox_line_counts[rel] = len(txt_in.splitlines())
                if ext_in == ".csv":
                    try:
                        inbox_csv_row_max[rel] = len(list(csv.DictReader(io.StringIO(txt_in)))) + 1
                    except Exception:
                        inbox_csv_row_max[rel] = 1

    draft_entries: list[dict] = []
    corrupt_drafts: list[str] = []
    false_extracted_drafts: list[str] = []
    stale_sha_mismatches: list[str] = []
    unverifiable_pdf_drafts: list[str] = []
    draft_by_rel: dict[str, dict] = {}
    draft_syms: list[str] = []
    draft_irreg: list[str] = []
    scanned_pdf_files: set[str] = set()
    scanned_pdf_ocr_files: set[str] = set()
    scanned_pdf_page_cov: dict[str, float] = {}
    truncated_drafts: list[str] = []
    truncated_files: set[str] = set()

    if st_fd is not None:
        d_reg, draft_syms, draft_irreg = scan_tree_at_fd(st_fd, "drafts")
        for d_rel in d_reg:
            if not d_rel.endswith(".json"):
                continue
            raw_b = read_rel_bytes_at_fd(st_fd, st_dir, d_rel)
            if raw_b is None:
                continue
            try:
                obj = json.loads(raw_b.decode("utf-8"))
            except Exception as exc:
                corrupt_drafts.append(f"{d_rel}: malformed JSON ({exc})")
                continue
            if not isinstance(obj, dict):
                corrupt_drafts.append(f"{d_rel}: draft payload must be JSON object")
                continue
            ext_txt = obj.get("extracted_text")
            src_rel = str(obj.get("source_relpath") or "").strip().replace("\\", "/").lstrip("./")
            if src_rel.startswith("inbox/"):
                src_rel = src_rel[len("inbox/"):]
            status_val = str(obj.get("status") or "EXTRACTED").strip().upper()
            rev_status = str(obj.get("review_status") or "").strip().lower()
            if not isinstance(ext_txt, str) or not ext_txt.strip():
                if status_val == "SKIPPED" or status_val.startswith("SKIPPED_"):
                    continue
                if status_val in ("NEEDS_REVIEW", "NEEDS_HUMAN_REVIEW", "PENDING_REVIEW", "CONFLICT") and src_rel and ".." not in Path(src_rel).parts:
                    draft_sha_empty = str(obj.get("sha256") or "").strip().lower()
                    empty_info = {
                        "draft_rel": d_rel,
                        "source_relpath": src_rel,
                        "sha256": draft_sha_empty,
                        "method": str(obj.get("method") or ""),
                        "extracted_chars": 0,
                        "candidate_lab_rows_count": 0,
                        "flagged_for_attention": 0,
                        "pdf_independently_reverified": False,
                        "disposition": "needs_human_review",
                    }
                    draft_entries.append(empty_info)
                    draft_by_rel[src_rel] = empty_info
                    continue
                false_extracted_drafts.append(f"{d_rel}: blank/empty extracted_text persisted as {status_val}")
                continue
            if not src_rel or ".." in Path(src_rel).parts:
                corrupt_drafts.append(f"{d_rel}: missing or unsafe source_relpath")
                continue

            draft_sha = str(obj.get("sha256") or "").strip().lower()
            has_valid_sha = bool(_SHA256_FULL_RE.fullmatch(draft_sha))
            if not has_valid_sha:
                corrupt_drafts.append(f"{d_rel}: missing or invalid 64-hex source sha256 digest")

            live_sha = inbox_sha_by_rel.get(src_rel, "")
            sha_matches_live = bool(has_valid_sha and src_rel in inbox_set and draft_sha == live_sha)
            if src_rel not in inbox_set:
                stale_sha_mismatches.append(f"{d_rel}: orphan draft references missing inbox/{src_rel}")
            elif has_valid_sha and draft_sha != live_sha:
                stale_sha_mismatches.append(f"inbox/{src_rel}: sha256 changed since draft {d_rel}")

            method_str = str(obj.get("method") or "")
            ver_sha_field = str(obj.get("verified_sha256") or "").strip().lower()
            term_draft_statuses = ("VERIFIED_BY_HUMAN", "HUMAN_VERIFIED", "CLINICIAN_VERIFIED")
            term_rev_statuses = ("verified_by_human", "human_verified", "clinician_verified")
            pdf_false = False
            pdf_unverifiable_backend = False
            if src_rel in inbox_set and Path(src_rel).suffix.lower() == ".pdf":
                raw_pdf = inbox_bytes_by_rel[src_rel]
                m_low = method_str.lower()
                is_ocr_m = any(k in m_low for k in ("ocr", "tesseract", "vlm"))
                is_offline_pdf_ocr = m_low in ("pdftoppm_rapidocr", "pdftoppm_tesseract")
                has_font = b"/Font" in raw_pdf
                has_xobj = (b"/Image" in raw_pdf) or (b"/XObject" in raw_pdf) or (b"/Contents" in raw_pdf)
                embedded_empty = False
                if has_pdf and raw_pdf.lstrip().startswith(b"%PDF-"):
                    out_p = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw_pdf, check=False, capture_output=True, timeout=30)
                    embedded_empty = (out_p.returncode != 0) or (not out_p.stdout.decode("utf-8", errors="replace").strip())
                is_scanned_pdf = (not has_font) or (has_pdf and embedded_empty)
                if not raw_pdf or not raw_pdf.lstrip().startswith(b"%PDF-"):
                    false_extracted_drafts.append(f"{d_rel}: invalid or 0-byte PDF marked extracted")
                    pdf_false = True
                elif not has_font and not has_xobj:
                    false_extracted_drafts.append(f"{d_rel}: blank PDF (zero /Font and zero /Image objects) marked extracted")
                    pdf_false = True
                elif is_scanned_pdf:
                    scanned_pdf_files.add(src_rel)
                    ocr_sum = obj.get("ocr_summary") if isinstance(obj.get("ocr_summary"), dict) else None
                    ocr_pages = ocr_sum.get("pages") if ocr_sum is not None else None
                    ocr_sum_ok = bool(
                        ocr_sum is not None
                        and ocr_sum.get("renderer") == "pdftoppm"
                        and isinstance(ocr_pages, list)
                        and len(ocr_pages) > 0
                        and all(
                            isinstance(pg, dict)
                            and isinstance(pg.get("mean_confidence"), (int, float))
                            and 0.0 <= float(pg["mean_confidence"]) <= 1.0
                            and isinstance(pg.get("min_confidence"), (int, float))
                            and 0.0 <= float(pg["min_confidence"]) <= 1.0
                            for pg in ocr_pages
                        )
                    )
                    probed_pgs = intake_local._probe_pdf_total_pages(raw_pdf) or 0
                    decl_total = int((ocr_sum or {}).get("total_pages") or obj.get("total_pages") or 0)
                    rend_pgs = int((ocr_sum or {}).get("rendered_pages") or (ocr_sum or {}).get("pages_rendered") or len(ocr_pages or ()))
                    eff_total = max(probed_pgs, decl_total, rend_pgs)
                    unproc_pgs = max(
                        int((ocr_sum or {}).get("unprocessed_pages") or obj.get("unprocessed_pages") or 0),
                        eff_total - rend_pgs,
                    )
                    is_trunc_pdf = bool(
                        obj.get("truncated") is True
                        or (ocr_sum is not None and ocr_sum.get("truncated") is True)
                        or unproc_pgs > 0
                        or (isinstance(ocr_pages, list) and eff_total > len(ocr_pages))
                    )
                    if not is_ocr_m:
                        false_extracted_drafts.append(
                            f"{d_rel}: blank/scanned PDF yielded no embedded text under pdftotext yet draft claims non-OCR method {method_str!r}"
                        )
                        pdf_false = True
                    elif not is_offline_pdf_ocr or not ocr_sum_ok:
                        false_extracted_drafts.append(
                            f"{d_rel}: scanned PDF OCR draft lacks verified offline pdftoppm page-level confidence provenance"
                        )
                        pdf_false = True
                    elif is_trunc_pdf and (
                        obj.get("truncated") is False
                        or (ocr_sum is not None and ocr_sum.get("truncated") is False)
                        or status_val == "EXTRACTED"
                        or status_val in term_draft_statuses
                        or rev_status in term_rev_statuses
                        or obj.get("needs_human_review") is False
                    ):
                        false_extracted_drafts.append(
                            f"{d_rel}: truncated scanned PDF ({rend_pgs}/{eff_total} pages rendered, {max(1, unproc_pgs)} unprocessed) falsely marked complete or human-verified"
                        )
                        pdf_false = True
                    elif is_trunc_pdf:
                        truncated_files.add(src_rel)
                        truncated_drafts.append(
                            f"{d_rel}: inbox/{src_rel} truncated at {rend_pgs}/{eff_total} pages ({max(1, unproc_pgs)} unprocessed page(s) skipped)"
                        )
                        scanned_pdf_page_cov[src_rel] = min(rend_pgs / max(eff_total, 1), 0.9999)
                    elif status_val == "EXTRACTED" and rev_status not in term_rev_statuses:
                        false_extracted_drafts.append(
                            f"{d_rel}: scanned PDF OCR draft falsely claims EXTRACTED instead of NEEDS_HUMAN_REVIEW"
                        )
                        pdf_false = True
                    elif (status_val in term_draft_statuses or rev_status in term_rev_statuses) and (
                        obj.get("needs_human_review") is True
                        or not _SHA256_FULL_RE.fullmatch(ver_sha_field)
                        or ver_sha_field != live_sha
                    ):
                        false_extracted_drafts.append(
                            f"{d_rel}: scanned PDF OCR draft claims human-verified without clearing needs_human_review and matching 64-hex verified_sha256"
                        )
                        pdf_false = True
                    else:
                        scanned_pdf_ocr_files.add(src_rel)
                        scanned_pdf_page_cov[src_rel] = 1.0
                elif not is_ocr_m and not has_pdf:
                    pdf_unverifiable_backend = True
                    unverifiable_pdf_drafts.append(
                        f"{d_rel}: non-OCR PDF inbox/{src_rel} cannot be independently re-verified without pdftotext backend"
                    )

            vis_ver = obj.get("visual_verification") if isinstance(obj.get("visual_verification"), dict) else {}
            flagged_n = int(vis_ver.get("flagged_for_attention") or 0)
            flags_resolved = obj.get("flags_resolved") is True

            csv_digs = csv_verified_digests.get(src_rel, set())
            if csv_digs and live_sha and any(not live_sha.startswith(d) for d in csv_digs):
                stale_sha_mismatches.append(f"inbox/{src_rel}: CSV source digest mismatch against current inbox file")
            explicit_pending_or_conflict = (
                status_val not in ("EXTRACTED", *term_draft_statuses)
                or (bool(rev_status) and rev_status not in term_rev_statuses)
                or obj.get("needs_human_review") is True
                or obj.get("truncated") is True
                or src_rel in truncated_files
                or obj.get("conflict") is True
                or obj.get("review_conflict") is True
                or (flagged_n > 0 and not flags_resolved)
                or (bool(ver_sha_field) and (not _SHA256_FULL_RE.fullmatch(ver_sha_field) or ver_sha_field != live_sha))
            )

            has_csv_blocker = (src_rel in csv_unverified_refs)
            explicit_draft_human_ok = (
                not explicit_pending_or_conflict
                and (rev_status in term_rev_statuses or status_val in term_draft_statuses)
                and (not ver_sha_field or ver_sha_field == live_sha)
            )
            explicit_csv_human_ok = (
                not explicit_pending_or_conflict
                and bool(csv_digs)
                and bool(live_sha)
                and all(live_sha.startswith(d) for d in csv_digs)
                and src_rel not in csv_digestless_refs
                and flagged_n == 0
            )

            if (
                explicit_pending_or_conflict
                or not has_valid_sha
                or not sha_matches_live
                or pdf_false
                or pdf_unverifiable_backend
                or has_csv_blocker
                or src_rel in csv_digestless_refs
            ):
                disposition = "needs_human_review"
            elif explicit_draft_human_ok or explicit_csv_human_ok:
                disposition = "verified_by_human"
            else:
                disposition = "extracted"

            draft_info = {
                "draft_rel": d_rel,
                "source_relpath": src_rel,
                "sha256": draft_sha,
                "method": method_str,
                "extracted_chars": len(ext_txt.strip()),
                "candidate_lab_rows_count": int(obj.get("candidate_lab_rows_count") or 0),
                "flagged_for_attention": flagged_n,
                "pdf_independently_reverified": not pdf_unverifiable_backend and not pdf_false,
                "disposition": disposition,
            }
            draft_entries.append(draft_info)
            if src_rel not in draft_by_rel or sha_matches_live:
                draft_by_rel[src_rel] = draft_info

    skipped_items: list[dict] = []
    nested_ignored: list[str] = []
    has_top_draft = any("/" not in k for k in draft_by_rel)

    for rel in inbox_files:
        if rel in draft_by_rel:
            continue
        raw_in = inbox_bytes_by_rel[rel]
        ext = Path(rel).suffix.lower()
        reason = "unextracted_pending_intake"
        extractable_now = False
        if ext in intake_local.TEXT_EXTS:
            if raw_in.decode("utf-8", errors="replace").strip():
                reason = "extractable_text_not_extracted"
                extractable_now = True
            else:
                reason = "empty_text_needs_review"
        elif ext == ".pdf":
            has_scan_obj = (b"/Image" in raw_in) or (b"/XObject" in raw_in) or (b"/Contents" in raw_in)
            if not raw_in or not raw_in.lstrip().startswith(b"%PDF-"):
                reason = "empty_or_invalid_pdf_needs_review"
            elif not has_pdf:
                if b"/Font" in raw_in:
                    reason = "missing_pdftotext_backend"
                else:
                    if has_scan_obj:
                        scanned_pdf_files.add(rel)
                    reason = (
                        "scanned_pdf_pending_offline_ocr_or_blank"
                        if scanned_pdf_ocr_ready
                        else ("scanned_pdf_missing_pdftoppm_renderer" if not has_pdftoppm else "scanned_pdf_missing_ocr_backend")
                    )
            else:
                out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw_in, check=False, capture_output=True, timeout=30)
                if out.returncode == 0 and out.stdout.decode("utf-8", errors="replace").strip():
                    reason = "embedded_text_pdf_not_extracted"
                    extractable_now = True
                else:
                    if has_scan_obj:
                        scanned_pdf_files.add(rel)
                    if not has_pdftoppm and not (has_rapid or has_tess):
                        reason = "scanned_pdf_missing_pdftoppm_and_ocr_backend"
                    elif not has_pdftoppm:
                        reason = "scanned_pdf_missing_pdftoppm_renderer"
                    elif not (has_rapid or has_tess):
                        reason = "scanned_pdf_missing_ocr_backend"
                    else:
                        reason = "scanned_pdf_pending_offline_ocr_or_blank"
        elif ext in intake_local.IMAGE_EXTS:
            reason = "image_slip_pending_ocr_or_empty" if (has_rapid or has_tess) else "image_slip_missing_ocr_backend"
        else:
            reason = f"unsupported_extension_{ext or 'none'}"

        is_nested = "/" in rel
        if is_nested and (has_top_draft or (draft_entries and extractable_now)):
            nested_ignored.append(rel)
        skipped_items.append({
            "file": rel,
            "disposition": "skipped",
            "nested": is_nested,
            "extractable_now": extractable_now,
            "reason": reason,
        })

    src_disps: dict[str, set[str]] = {}
    for d in draft_entries:
        src_disps.setdefault(d["source_relpath"], set()).add(d["disposition"])
    for d in draft_entries:
        ds = src_disps[d["source_relpath"]]
        if len(ds) > 1 or "needs_human_review" in ds:
            if "needs_human_review" in ds or len(ds) > 1:
                d["disposition"] = "needs_human_review"

    verified_list = sorted({d["source_relpath"] for d in draft_entries if d["disposition"] == "verified_by_human"})
    extracted_unverified = sorted({d["source_relpath"] for d in draft_entries if d["disposition"] == "extracted"})
    needs_review_list = sorted({d["source_relpath"] for d in draft_entries if d["disposition"] == "needs_human_review"})

    return {
        "inbox_files": inbox_files,
        "inbox_sha_by_rel": inbox_sha_by_rel,
        "inbox_line_counts": inbox_line_counts,
        "inbox_csv_row_max": inbox_csv_row_max,
        "inbox_symlinks": inbox_syms + draft_syms,
        "inbox_irregulars": inbox_irreg + draft_irreg,
        "drafts_count": len(draft_entries),
        "drafts": draft_entries,
        "state_counts": {
            "verified_by_human": len(verified_list),
            "extracted": len(extracted_unverified),
            "needs_human_review": len(needs_review_list),
            "skipped": len(skipped_items),
            "truncated": len(truncated_files),
        },
        "verified_by_human_files": sorted(verified_list),
        "extracted_unverified_files": sorted(extracted_unverified),
        "needs_human_review_files": sorted(needs_review_list),
        "corrupt_drafts": corrupt_drafts,
        "false_extracted_drafts": false_extracted_drafts,
        "stale_sha_mismatches": stale_sha_mismatches,
        "unverifiable_pdf_drafts": unverifiable_pdf_drafts,
        "truncated_drafts": truncated_drafts,
        "truncated_files": sorted(truncated_files),
        "unextracted": skipped_items,
        "nested_ignored": nested_ignored,
        "scanned_pdf_files": sorted(scanned_pdf_files),
        "scanned_pdf_ocr_files": sorted(scanned_pdf_ocr_files & scanned_pdf_files),
        "scanned_pdf_ocr_coverage": (
            round(
                sum(scanned_pdf_page_cov.get(f, 0.0) for f in scanned_pdf_files) / len(scanned_pdf_files),
                4,
            )
            if scanned_pdf_files
            else None
        ),
        "backends": {
            "pdftotext": has_pdf,
            "pdftoppm": has_pdftoppm,
            "rapidocr": has_rapid,
            "tesseract": has_tess,
            "scanned_pdf_ocr_ready": scanned_pdf_ocr_ready,
        },
    }


def _audit_mcp_dir_at_fd(
    base_dir: Path,
    base_fd: int,
    label_prefix: str,
    expected_spec: dict | None,
    ws_dir: Path,
    checked_configs: list[str],
    verified_mcp_configs: list[str],
    issues: list[str],
    *,
    is_external_agent_dir: bool = False,
) -> None:
    json_rels = [".mcp.json", ".cursor/mcp.json", ".vscode/mcp.json", ".devin/mcp_config.local.json"]
    if not is_external_agent_dir:
        json_rels.append("orca-bot/.devin/mcp_config.local.json")

    saw_mcp_in_base = False
    for rel_json in json_rels:
        disp_label = f"{label_prefix}{rel_json}"
        try:
            raw_b = read_rel_bytes_at_fd(base_fd, base_dir, rel_json)
        except Exception as exc:
            issues.append(f"{disp_label}: {exc}")
            continue
        if raw_b is None:
            continue
        checked_configs.append(disp_label)
        saw_mcp_in_base = True
        try:
            doc = json.loads(raw_b.decode("utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("MCP config must be a JSON object")
            srv_map = doc.get("mcpServers") if "mcpServers" in doc else doc.get("servers")
            if not isinstance(srv_map, dict):
                raise ValueError("mcpServers must be a JSON object")
            if expected_spec is None:
                raise ValueError("expected single-patient MCP spec unavailable")
            act_n = site_config.validate_complete_local_mcp_servers(
                srv_map,
                target_server_name="medcare",
                expected_spec=expected_spec,
                expected_patient_dir=ws_dir,
            )
            if act_n > 0:
                verified_mcp_configs.append(disp_label)
        except Exception as exc:
            issues.append(f"{disp_label} isolation check failed: {exc}")

    disp_toml = f"{label_prefix}.codex/config.toml"
    try:
        codex_b = read_rel_bytes_at_fd(base_fd, base_dir, ".codex/config.toml")
    except Exception as exc:
        issues.append(f"{disp_toml}: {exc}")
        codex_b = None
    if codex_b is not None:
        checked_configs.append(disp_toml)
        saw_mcp_in_base = True
        try:
            parsed = tomllib.loads(codex_b.decode("utf-8"))
            mcp_tbl = parsed.get("mcp_servers")
            if not isinstance(mcp_tbl, dict):
                raise ValueError("mcp_servers must be a TOML table")
            if expected_spec is None:
                raise ValueError("expected single-patient MCP spec unavailable")
            act_n = site_config.validate_complete_local_mcp_servers(
                mcp_tbl,
                target_server_name="medcare",
                expected_spec=expected_spec,
                expected_patient_dir=ws_dir,
            )
            if act_n > 0:
                verified_mcp_configs.append(disp_toml)
        except Exception as exc:
            issues.append(f"{disp_toml} isolation check failed: {exc}")

    soul_candidates = ["SOUL.md"] if is_external_agent_dir else ["orca-bot/SOUL.md"]
    for rel_soul in soul_candidates:
        disp_soul = f"{label_prefix}{rel_soul}"
        try:
            soul_b = read_rel_bytes_at_fd(base_fd, base_dir, rel_soul)
        except Exception as exc:
            issues.append(f"{disp_soul}: {exc}")
            continue
        if soul_b is None:
            continue
        checked_configs.append(disp_soul)
        soul_txt = soul_b.decode("utf-8", errors="replace")
        m = _SOUL_PATIENT_RE.search(soul_txt)
        norm_ws = str(ws_dir.resolve(strict=False))
        if m:
            bound = str(Path(m.group(1)).resolve(strict=False))
            if bound != norm_ws:
                issues.append(f"{disp_soul} bound to foreign case ({bound} != {norm_ws})")
        elif f"`{norm_ws}`" not in soul_txt:
            issues.append(f"{disp_soul} lacks binding to {norm_ws}")
        paired_mcp = ".devin/mcp_config.local.json" if is_external_agent_dir else "orca-bot/.devin/mcp_config.local.json"
        if f"{label_prefix}{paired_mcp}" not in verified_mcp_configs:
            issues.append(f"{disp_soul} exists without verified paired local MCP config ({label_prefix}{paired_mcp})")

    if is_external_agent_dir and not saw_mcp_in_base:
        issues.append(f"--agent-dir {base_dir} contains no MedCare MCP configuration (.mcp.json / .cursor/mcp.json / .devin/mcp_config.local.json / .codex/config.toml)")


def inspect_mcp_and_isolation(
    ws_dir: Path,
    ws_fd: int,
    eff_prof: str | None,
    *,
    agent_dir: str | Path | None = None,
) -> dict:
    issues: list[str] = []
    checked_configs: list[str] = []
    verified_mcp_configs: list[str] = []
    _, tree_syms, tree_irreg = scan_tree_at_fd(ws_fd, "")
    for sym in tree_syms:
        issues.append(f"symlink inside workspace forbidden: {sym}")
    for irr in tree_irreg:
        issues.append(f"non-regular file inside workspace forbidden: {irr}")

    try:
        mf = profiles.load_manifest(ws_dir)
        prof_count = len(mf.get("profiles", {}))
    except Exception as exc:
        issues.append(f"profiles.json validation failed: {exc}")
        prof_count = 0

    try:
        expected_cfg = site_config.local_client(ws_dir, python_executable=sys.executable, server_name="medcare", profile=eff_prof)
        expected_spec = expected_cfg["mcpServers"]["medcare"]
    except Exception as exc:
        issues.append(f"unable to build expected single-patient MCP spec: {exc}")
        expected_spec = None

    _audit_mcp_dir_at_fd(
        ws_dir, ws_fd, "", expected_spec, ws_dir, checked_configs, verified_mcp_configs, issues, is_external_agent_dir=False
    )

    raw_ag = str(agent_dir or "").strip()
    if raw_ag:
        ag_safe, ag_issues = inspect_path_safety(raw_ag, forbid_inside_engine=True)
        if ag_safe is None or ag_issues:
            issues.extend(f"--agent-dir: {x}" for x in ag_issues)
        else:
            with open_dir_nofollow_ctx(ag_safe) as ag_fd:
                _, ag_syms, ag_irreg = scan_tree_at_fd(ag_fd, "")
                for s in ag_syms:
                    issues.append(f"symlink inside --agent-dir forbidden: {s}")
                for ir in ag_irreg:
                    issues.append(f"non-regular file inside --agent-dir forbidden: {ir}")
                _audit_mcp_dir_at_fd(
                    ag_safe, ag_fd, "agent_dir:", expected_spec, ws_dir, checked_configs, verified_mcp_configs, issues, is_external_agent_dir=True
                )

    return {
        "issues": issues,
        "checked_configs": checked_configs,
        "active_mcp_configs": verified_mcp_configs,
        "profiles_count": prof_count,
        "tree_symlinks": tree_syms,
    }


def _classify_report_track_role(fname: str, txt: str) -> str:
    role, err = reconcile._extract_explicit_report_role(txt)
    if err is not None:
        return "ambiguous_combined"
    if role in ("clinician_mdt", "family_guide"):
        return role
    return "missing_explicit_role"


_HOSPITAL_SOURCE_PREFIXES = (
    "imaging/reports.md",
    "records/labs/",
    "records/exams.csv",
    "records/pathology.csv",
    "records/microbiology.csv",
    "records/molecular.csv",
    "records/medications.csv",
    "records/events.csv",
)
_OBSERVATION_SOURCE_PREFIXES = (
    "records/timeline.md",
    "records/vitals_io.csv",
    "records/followup/",
    "records/updates/",
)
_SECTION_HEAD_STRIP_RE = re.compile(
    r"^\s*(?:【[^】]{1,28}】|\[[^\]]{1,28}\]|(?:[1-4一二三四][\s.、:：]+)[^:：。]{1,24}[:：]?)\s*"
)


def audit_mdt_4way_sections(
    fname: str,
    html_txt: str,
    files: dict[str, str],
) -> tuple[list[str], list[str], list[dict]]:
    from html.parser import HTMLParser

    req_4way = ("hospital_verbatim", "family_observation", "quantitative_model", "physician_review_questions")

    class _RoleSectionParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[dict] = []
            self.sections: list[dict] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            role = amap.get("data-mc-evidence-role", "").lower()
            sec = None
            if role:
                sec = {
                    "role": role,
                    "srcs": [amap["data-mc-src"]] if amap.get("data-mc-src") else [],
                    "claims": [amap["data-mc-claim"]] if amap.get("data-mc-claim") else [],
                    "slices": [amap["data-mc-slice"]] if amap.get("data-mc-slice") else [],
                    "quotes": [],
                    "buf": [],
                }
                self.sections.append(sec)
            else:
                for anc in reversed(self.stack):
                    if anc["sec"] is not None:
                        s_cur = anc["sec"]
                        if amap.get("data-mc-src"):
                            s_cur["srcs"].append(amap["data-mc-src"])
                        if amap.get("data-mc-claim"):
                            s_cur["claims"].append(amap["data-mc-claim"])
                        if amap.get("data-mc-slice"):
                            s_cur["slices"].append(amap["data-mc-slice"])
                        break
            is_q = t == "q" or amap.get("data-mc-verbatim", "").lower() in ("1", "true", "yes")
            q_buf = [] if is_q else None
            self.stack.append({"tag": t, "sec": sec, "q_buf": q_buf})

        def handle_data(self, data: str) -> None:
            if any(n["tag"] in ("script", "style") for n in self.stack):
                return
            for n in self.stack:
                if n["sec"] is not None:
                    n["sec"]["buf"].append(data)
                if n["q_buf"] is not None:
                    n["q_buf"].append(data)

        def handle_endtag(self, tag: str) -> None:
            t_low = tag.lower()
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx]["tag"] == t_low:
                    popped = self.stack.pop(idx)
                    if popped["q_buf"] is not None:
                        q_txt = re.sub(r"\s+", " ", "".join(popped["q_buf"])).strip()
                        if q_txt:
                            for anc in reversed(self.stack):
                                if anc["sec"] is not None:
                                    anc["sec"]["quotes"].append(q_txt)
                                    break
                    break

    p = _RoleSectionParser()
    p.feed(reconcile._strip_manifest_block(html_txt))
    sections_out: list[dict] = []
    by_role: dict[str, list[dict]] = {}
    issues: list[str] = []

    for sec in p.sections:
        full_txt = re.sub(r"\s+", " ", "".join(sec["buf"])).strip()
        body_txt = _SECTION_HEAD_STRIP_RE.sub("", full_txt).strip()
        sec["full_text"] = full_txt
        sec["body_text"] = body_txt
        sections_out.append(sec)
        if sec["role"] not in req_4way:
            issues.append(f"{fname}: unknown data-mc-evidence-role={sec['role']!r}")
        else:
            by_role.setdefault(sec["role"], []).append(sec)

    missing_roles: list[str] = []
    has_non_template_hosp = any(
        any(fp == hp or fp.startswith(hp) for hp in _HOSPITAL_SOURCE_PREFIXES)
        and txt.strip()
        and not any(m in txt for m in _TEMPLATE_MARKERS)
        for fp, txt in files.items()
    )
    has_obs_files = any(
        any(fp == op or fp.startswith(op) for op in _OBSERVATION_SOURCE_PREFIXES) and txt.strip()
        for fp, txt in files.items()
    )

    for rname in req_4way:
        r_secs = by_role.get(rname) or []
        if not r_secs:
            missing_roles.append(f"{fname}:{rname}")
            continue
        if len(r_secs) > 1:
            issues.append(f"{fname}: duplicate data-mc-evidence-role={rname!r} sections ({len(r_secs)})")
        s0 = r_secs[0]
        btxt = s0["body_text"]
        if len(btxt) < 6:
            issues.append(f"{fname}: 4-way section '{rname}' is empty or contains only a heading label")
            continue

        srcs = [x.strip() for x in s0["srcs"] if x and x.strip()]
        if rname == "hospital_verbatim":
            if has_non_template_hosp and not srcs:
                issues.append(f"{fname}: 'hospital_verbatim' section missing data-mc-src reference to hospital records")
            for sr in srcs:
                fp, _, loc = sr.partition("#")
                if not any(fp == hp or fp.startswith(hp) for hp in _HOSPITAL_SOURCE_PREFIXES):
                    issues.append(f"{fname}: 'hospital_verbatim' cites non-hospital source '{sr}' (role/source mismatch)")
                    continue
                if fp in files:
                    src_lines = files[fp].splitlines()
                    nums = [int(n) for n in re.findall(r"\d+", loc)] if loc else []
                    if nums and 1 <= min(nums) and max(nums) <= len(src_lines):
                        target_slice = "\n".join(src_lines[min(nums) - 1:max(nums)])
                    else:
                        target_slice = files[fp]
                    norm_target = re.sub(r"\s+", " ", target_slice).strip()
                    quotes = list(s0["quotes"])
                    if not quotes:
                        quotes = [m_q.strip() for m_q in re.findall(r"[“\"]([^”\"\n]{4,})[”\"]", btxt) if m_q.strip()]
                    if has_non_template_hosp and not quotes:
                        issues.append(f"{fname}: 'hospital_verbatim' lacks verbatim hospital quote (<q data-mc-verbatim=\"true\">)")
                    for qt in quotes:
                        if qt not in norm_target:
                            issues.append(
                                f"{fname}: 'hospital_verbatim' quote '{qt[:40]}' does not match cited source '{sr}' verbatim"
                            )

        elif rname == "family_observation":
            if has_obs_files and not srcs:
                issues.append(f"{fname}: 'family_observation' section missing data-mc-src reference to patient/family records")
            for sr in srcs:
                fp = sr.partition("#")[0]
                if not any(fp == op or fp.startswith(op) for op in _OBSERVATION_SOURCE_PREFIXES):
                    issues.append(f"{fname}: 'family_observation' cites hospital-only source '{sr}' (role/source mismatch)")

        elif rname == "quantitative_model":
            for sr in srcs:
                fp = sr.partition("#")[0]
                if fp.startswith("records/followup/"):
                    issues.append(f"{fname}: 'quantitative_model' cites family followup note '{sr}' (role/source mismatch)")
            if not any(kw in s0["full_text"].lower() for kw in ("非诊断", "non-diagnostic", "量化参考", "辅助")):
                issues.append(f"{fname}: 'quantitative_model' missing explicit non-diagnostic framing")
            if files and not s0["claims"] and not s0["slices"]:
                issues.append(f"{fname}: 'quantitative_model' lacks verified quantitative data-mc-claim or data-mc-slice anchor")

        elif rname == "physician_review_questions":
            for sr in srcs:
                fp = sr.partition("#")[0]
                if fp in ("imaging/reports.md", "records/pathology.csv"):
                    issues.append(f"{fname}: 'physician_review_questions' cites hospital conclusion source '{sr}' (role/source mismatch)")
            has_q_mark = ("？" in btxt) or ("?" in btxt) or bool(
                re.search(r"(?:是否|能否|可否|如何|何时|哪天|请问|\b(?:should|whether|when|how)\b)", btxt, re.IGNORECASE)
            )
            if not has_q_mark:
                issues.append(f"{fname}: 'physician_review_questions' section contains no clinician review question")

    return missing_roles, issues, sections_out


def inspect_reports_dual_track(
    reports_dir: Path | None,
    files: dict[str, str],
    commit: str,
    state_dir: Path | None,
    *,
    st_fd: int | None = None,
    catalog_bytes: bytes | None = None,
    snapshot_files: dict[str, str] | None = None,
    age: float | None = None,
    sex: str = "",
    eff_prof: str | None = None,
    rel_root: str | None = None,
    ws_id: str | None = None,
) -> dict:
    empty_res = {
        "reports_dir": str(reports_dir) if reports_dir else None,
        "html_files": [],
        "mdt_files": [],
        "family_files": [],
        "ambiguous_combined_files": [],
        "has_mdt": False,
        "has_family": False,
        "has_distinct_dual_track": False,
        "family_5q_missing": [g[0] for g in _FAMILY_5Q_GROUPS],
        "mdt_missing_4way_roles": ["hospital_verbatim", "family_observation", "quantitative_model", "physician_review_questions"],
        "four_way_violations": [],
        "mdt_4way_sections": {},
        "strict_lab_tables": 0,
        "per_report_evidence": {},
        "unanchored_lab_issues": [],
        "claim_violations": [],
        "layout_violations": [],
        "manifest_violations": [],
        "html_texts_cache": {},
    }
    if reports_dir is None:
        return empty_res
    try:
        reports_dir.lstat()
    except FileNotFoundError:
        return empty_res

    r_safe, r_issues = inspect_path_safety(reports_dir, forbid_inside_engine=True)
    if r_safe is None or r_issues:
        bad = dict(empty_res, reports_dir=str(reports_dir))
        bad["unanchored_lab_issues"] = list(r_issues)
        bad["claim_violations"] = list(r_issues)
        bad["manifest_violations"] = list(r_issues)
        return bad

    html_names: list[str] = []
    html_texts: dict[str, str] = {}
    pdf_blobs: dict[str, bytes] = {}
    with open_dir_nofollow_ctx(r_safe) as rfd:
        reg, syms, irreg = scan_tree_at_fd(rfd, "")
        if syms or irreg:
            sym_errs = [f"symlink/irregular in reports_dir: {x}" for x in (syms + irreg)]
            bad = dict(empty_res, reports_dir=str(r_safe))
            bad["unanchored_lab_issues"] = sym_errs
            bad["claim_violations"] = sym_errs
            bad["manifest_violations"] = sym_errs
            return bad
        portal_excl, portal_errs = portal_index.load_verified_portal_outputs_tree_at_fd(rfd, r_safe, reg)
        if portal_errs:
            bad = dict(empty_res, reports_dir=str(r_safe))
            bad["unanchored_lab_issues"] = list(portal_errs)
            bad["claim_violations"] = list(portal_errs)
            bad["manifest_violations"] = list(portal_errs)
            return bad
        for rel in reg:
            low_rel = rel.lower()
            if low_rel.endswith(".html"):
                raw_h = read_rel_bytes_at_fd(rfd, r_safe, rel)
                if raw_h is not None:
                    if portal_index.is_verified_portal_bytes(rel, raw_h, portal_excl):
                        continue
                    html_names.append(rel)
                    html_texts[rel] = raw_h.decode("utf-8", errors="replace")
            elif low_rel.endswith(".pdf"):
                raw_p = read_rel_bytes_at_fd(rfd, r_safe, rel, max_bytes=32_000_000)
                if raw_p is not None:
                    pdf_blobs[rel] = raw_p

    mdt_files: list[str] = []
    family_files: list[str] = []
    ambiguous_files: list[str] = []
    strict_tbl_cnt = 0
    claim_violations: list[str] = []
    unanchored_issues: list[str] = []
    mdt_missing_4way: list[str] = []
    four_way_violations: list[str] = []
    mdt_4way_sections: dict[str, list[dict]] = {}
    per_report_evidence: dict[str, dict] = {}
    ledger = (
        reconcile.build_ground_truth_ledger(
            files, commit, age=age, sex=sex, state_dir=state_dir, state_fd=st_fd, catalog_bytes=catalog_bytes
        )
        if files else None
    )

    unit_tokens = {
        "—", "-", "未测", "未复测", "u/l", "μmol/l", "umol/l", "mmol/l", "g/l", "mg/l", "mg/dl",
        "ng/ml", "pg/ml", "iu/ml", "u/ml", "%", "s", "mmhg", "10^9/l", "10⁹/l", "10^12/l", "10¹²/l",
        "ml/min/1.73m²", "ml/min", "g/l / u/l", "g/l / 10⁹/l", "— / mg/l", "u/ml / %", "比值",
    }

    for name, txt in sorted(html_texts.items()):
        role = _classify_report_track_role(name, txt)
        if role == "ambiguous_combined":
            ambiguous_files.append(name)
            claim_violations.append(f"{name}: single HTML file cannot simultaneously claim multiple or invalid medcare-track roles")
        elif role == "missing_explicit_role":
            claim_violations.append(
                f"{name}: deliverable report missing explicit <meta name=\"medcare-track\" content=\"clinician_mdt|family_guide\"> role metadata (filename guessing forbidden)"
            )
        elif role == "clinician_mdt":
            mdt_files.append(name)
            miss_4w, iss_4w, secs_4w = audit_mdt_4way_sections(name, txt, files)
            mdt_missing_4way.extend(miss_4w)
            four_way_violations.extend(iss_4w)
            mdt_4way_sections[name] = secs_4w
        elif role == "family_guide":
            family_files.append(name)

        file_strict_tbls = 0
        tbls = re.findall(r"(<table\b[^>]*>)([\s\S]*?)(</table>)", txt, re.IGNORECASE)
        for open_tag, tbody, _ in tbls:
            is_strict = bool(re.search(r'\bdata-mc-lab-table\s*=\s*["\']strict["\']', open_tag, re.IGNORECASE))
            if is_strict:
                strict_tbl_cnt += 1
                file_strict_tbls += 1
                for tr_inner in reconcile._TR_RE.findall(tbody):
                    tds = reconcile._TD_RE.findall(tr_inner)
                    if len(tds) < 2:
                        continue
                    for td_attrs, td_inner in tds[1:]:
                        if "col-write" in td_attrs or "write-cell" in td_attrs or "data-mc-ref=" in td_attrs:
                            continue
                        plain = re.sub(r"<[^>]+>", "", td_inner).strip()
                        if not plain or plain.lower() in unit_tokens:
                            continue
                        full_td = f"<td{td_attrs}>{td_inner}</td>"
                        if re.search(r"\d", plain) and "data-mc-claim=" not in full_td:
                            unanchored_issues.append(f"{name}: unanchored numeric cell in strict lab table (requires data-mc-claim): '{plain[:40]}'")
            else:
                hdr_cells = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th\b[^>]*>([\s\S]*?)</th>", tbody, re.IGNORECASE)]
                hdr_plain = " ".join(hdr_cells)
                hdr_analytes = [reconcile._parse_table_header_analyte(hc) for hc in hdr_cells]
                if any(k in hdr_plain for k in ("检验项目", "检查项目（单位）", "Lab Test", "Analyte")) and re.search(r"<td\b[^>]*>[^<]*\d", tbody):
                    unanchored_issues.append(f"{name}: lab table missing data-mc-lab-table=\"strict\" attribute")
                for tr_inner in reconcile._TR_RE.findall(tbody):
                    tds = reconcile._TD_RE.findall(tr_inner)
                    if len(tds) < 2:
                        continue
                    c0_plain = re.sub(r"<[^>]+>", "", tds[0][1]).strip()
                    c0_label = re.sub(r"\([^)]*\)|（[^）]*）", "", c0_plain).strip()
                    if clinical.canonical_test(c0_label):
                        for td_attrs, td_inner in tds[1:]:
                            plain = re.sub(r"<[^>]+>", "", td_inner).strip()
                            if not plain or plain.lower() in unit_tokens:
                                continue
                            full_td = f"<td{td_attrs}>{td_inner}</td>"
                            if re.search(r"\d", plain) and "data-mc-claim=" not in full_td:
                                unanchored_issues.append(f"{name}: unanchored numeric cell for lab '{c0_label}' outside strict table (requires data-mc-claim): '{plain[:40]}'")
                    elif hdr_analytes and any(ha is not None and ha["canon"] for ha in hdr_analytes):
                        for col_i, (td_attrs, td_inner) in enumerate(tds):
                            ha = hdr_analytes[col_i] if col_i < len(hdr_analytes) else None
                            if ha is None or not ha["canon"]:
                                continue
                            plain = re.sub(r"<[^>]+>", "", td_inner).strip()
                            if not plain or plain.lower() in unit_tokens:
                                continue
                            full_td = f"<td{td_attrs}>{td_inner}</td>"
                            if re.search(r"\d", plain) and "data-mc-claim=" not in full_td:
                                unanchored_issues.append(f"{name}: unanchored numeric cell for lab '{ha['raw']}' in date-row table (requires data-mc-claim): '{plain[:40]}'")

        ver_claims_file: list[dict] = []
        if ledger is not None:
            ver_claims_file, errs = reconcile.verify_html_claims_against_ledger(txt, ledger, strict_deliverable=True)
            for e in errs:
                claim_violations.append(f"{name}: {e}")
        elif re.search(r"\bdata-mc-(?:claim|src|slice)\s*=", txt, re.IGNORECASE):
            claim_violations.append(f"{name}: contains data-mc-* anchors but patient ground-truth ledger is empty/missing")

        src_claims_n = sum(1 for c in ver_claims_file if c.get("kind") == "source")
        has_src_attr = bool(re.search(r'\bdata-mc-src\s*=\s*["\'][^"\']+["\']', txt, re.IGNORECASE))
        per_report_evidence[name] = {
            "role": role,
            "strict_lab_tables": file_strict_tbls,
            "verified_claims": len(ver_claims_file),
            "verified_source_claims": src_claims_n,
            "has_source_locator": has_src_attr,
        }
        if role in ("clinician_mdt", "family_guide"):
            if file_strict_tbls < 1:
                unanchored_issues.append(f"{name}: deliverable ({role}) missing required <table data-mc-lab-table=\"strict\">")
            if src_claims_n < 1 or not has_src_attr:
                claim_violations.append(
                    f"{name}: deliverable ({role}) lacks non-empty verified source evidence (verified_source_claims={src_claims_n}, has_src={has_src_attr})"
                )

    for pdf_name, raw_pdf_b in sorted(pdf_blobs.items()):
        if ledger is None:
            claim_violations.append(f"{pdf_name}: PDF deliverable present without ground-truth ledger")
        else:
            _, p_errs = reconcile.verify_pdf_deliverable_against_ledger(raw_pdf_b, ledger, label=pdf_name, strict_deliverable=True)
            claim_violations.extend(p_errs)

    paper_subset = {k: v for k, v in html_texts.items() if 'class="paper"' in v or 'class="sheet"' in v}
    layout_violations = reconcile.audit_html_layout_map(paper_subset, zero_layer=False)["violations"] if paper_subset else []

    best_fam_missing = [g[0] for g in _FAMILY_5Q_GROUPS]
    for ff in family_files:
        ftxt = html_texts[ff].lower()
        miss = [grp_name for grp_name, kws in _FAMILY_5Q_GROUPS if not any(kw.lower() in ftxt for kw in kws)]
        if len(miss) < len(best_fam_missing):
            best_fam_missing = miss

    manifest_violations: list[str] = []
    if html_names:
        if not commit or commit in ("none", "working-tree"):
            manifest_violations.append(
                "missing immutable snapshot anchor in state/records.json (run `medcare prepare` so HTML manifests bind to a verified commit)"
            )
        else:
            if snapshot_files is not None and reconcile.compute_records_sha256(files) != reconcile.compute_records_sha256(snapshot_files):
                manifest_violations.append(
                    "workspace records/ or imaging/ changed on disk since state/records.json snapshot was published (re-run `medcare prepare` and re-stamp reports)"
                )
            c6 = reconcile.check6_report_manifests_map(
                html_texts,
                expected_commit=commit,
                expected_engine_head=reconcile.engine_git_head(),
                files=files or None,
                age=age,
                sex=sex,
                state_dir=str(state_dir) if state_dir else None,
                state_fd=st_fd,
                catalog_bytes=catalog_bytes,
                ledger=ledger,
                expected_profile=eff_prof,
                expected_profile_root=rel_root,
                expected_workspace_id=ws_id,
                require_records_sha=True,
                require_case_binding=True,
            )
            manifest_violations.extend(c6["violations"])

    has_distinct_dual = bool(
        len(mdt_files) >= 1
        and len(family_files) >= 1
        and set(mdt_files).isdisjoint(set(family_files))
        and all(
            per_report_evidence.get(f, {}).get("verified_source_claims", 0) >= 1
            and per_report_evidence.get(f, {}).get("strict_lab_tables", 0) >= 1
            for f in (mdt_files + family_files)
        )
    )
    return {
        "reports_dir": str(r_safe),
        "html_files": html_names,
        "mdt_files": mdt_files,
        "family_files": family_files,
        "ambiguous_combined_files": ambiguous_files,
        "has_mdt": bool(mdt_files),
        "has_family": bool(family_files),
        "has_distinct_dual_track": has_distinct_dual,
        "family_5q_missing": best_fam_missing,
        "mdt_missing_4way_roles": mdt_missing_4way,
        "four_way_violations": four_way_violations,
        "mdt_4way_sections": mdt_4way_sections,
        "strict_lab_tables": strict_tbl_cnt,
        "per_report_evidence": per_report_evidence,
        "unanchored_lab_issues": unanchored_issues,
        "claim_violations": claim_violations,
        "layout_violations": layout_violations,
        "manifest_violations": manifest_violations,
        "html_texts_cache": html_texts,
    }


@contextlib.contextmanager
def _open_rel_file_stream_nofollow(root_fd: int, root_label: Path, rel_path: str):
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative path: {rel_path!r}")
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(root_fd)
    fobj = None
    try:
        for seg in parts[:-1]:
            nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                os.close(ffd)
                raise ValueError(f"non-regular file forbidden: {root_label / rel}")
            fobj = os.fdopen(ffd, "rb", buffering=65536)
        except Exception:
            if fobj is None:
                with contextlib.suppress(OSError):
                    os.close(ffd)
            raise
        yield fobj
    finally:
        if fobj is not None:
            fobj.close()
        os.close(dfd)


_PIXEL_TAG_PREFIXES = (
    b"\xe0\x7f\x10\x00",
    b"\xe0\x7f\x08\x00",
    b"\xe0\x7f\x09\x00",
    b"\x7f\xe0\x00\x10",
    b"\x7f\xe0\x00\x08",
    b"\x7f\xe0\x00\x09",
)


class _InflatingDicomStream(io.RawIOBase):
    def __init__(self, raw_fobj: io.BufferedReader | io.BytesIO, body_start: int, prefix_bytes: bytes) -> None:
        self._raw = raw_fobj
        self._body_start = body_start
        self._prefix = prefix_bytes
        self._plen = len(prefix_bytes)
        self._pos = 0
        self._window_cap = 2 * 1024 * 1024
        self._reset_inflater()

    def _reset_inflater(self) -> None:
        self._raw.seek(self._body_start)
        self._decomp = zlib.decompressobj(-zlib.MAX_WBITS)
        self._buf = bytearray()
        self._buf_start = self._plen
        self._eof = False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_SET:
            target = offset
        else:
            raise io.UnsupportedOperation("SEEK_END unsupported on deflated DICOM stream")
        if target < 0:
            raise ValueError("negative seek")
        self._pos = target
        return self._pos

    def _fill_until(self, end_pos: int) -> None:
        if end_pos <= self._plen:
            return
        if self._pos < self._buf_start and self._pos >= self._plen:
            self._reset_inflater()
        while not self._eof and (self._buf_start + len(self._buf)) < end_pos:
            if self._decomp.unconsumed_tail:
                chunk = self._decomp.decompress(self._decomp.unconsumed_tail, 65536)
            else:
                comp = self._raw.read(65536)
                if not comp:
                    chunk = self._decomp.flush()
                    if not self._decomp.eof:
                        raise zlib.error("incomplete or truncated deflated DICOM stream")
                    self._eof = True
                else:
                    chunk = self._decomp.decompress(comp, 65536)
            if chunk:
                self._buf.extend(chunk)
                keep_floor = max(self._plen, self._pos - 65536)
                if len(self._buf) > self._window_cap and keep_floor > self._buf_start:
                    drop = min(len(self._buf) - self._window_cap, keep_floor - self._buf_start)
                    if drop > 0:
                        del self._buf[:drop]
                        self._buf_start += drop
            if self._decomp.eof:
                self._eof = True

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        out = bytearray()
        if self._pos < self._plen:
            take = self._plen - self._pos if size < 0 else min(size, self._plen - self._pos)
            out.extend(self._prefix[self._pos:self._pos + take])
            self._pos += take
            if size >= 0:
                size -= take
                if size == 0:
                    return bytes(out)
        if size < 0:
            while not self._eof or self._pos < (self._buf_start + len(self._buf)):
                self._fill_until(self._pos + 65536)
                avail = (self._buf_start + len(self._buf)) - self._pos
                if avail <= 0:
                    break
                rel = self._pos - self._buf_start
                out.extend(self._buf[rel:rel + avail])
                self._pos += avail
            return bytes(out)
        self._fill_until(self._pos + size)
        avail = max(0, min(size, (self._buf_start + len(self._buf)) - self._pos))
        if avail > 0:
            rel = self._pos - self._buf_start
            out.extend(self._buf[rel:rel + avail])
            self._pos += avail
        return bytes(out)


def _open_dicom_pixel_stream(fobj: io.BufferedReader | io.BytesIO):
    from pydicom.filebase import DicomBytesIO
    from pydicom.filereader import _read_command_set_elements, _read_file_meta_info, read_preamble
    from pydicom.filewriter import write_file_meta_info
    from pydicom.uid import DeflatedExplicitVRLittleEndian, ExplicitVRLittleEndian

    fobj.seek(0)
    read_preamble(fobj, force=True)
    fmeta = _read_file_meta_info(fobj)
    _read_command_set_elements(fobj)
    body_off = fobj.tell()
    orig_meta = copy.deepcopy(fmeta)
    if str(orig_meta.get("TransferSyntaxUID", "")) == str(DeflatedExplicitVRLittleEndian):
        fm_copy = copy.deepcopy(fmeta)
        fm_copy.TransferSyntaxUID = ExplicitVRLittleEndian
        mbuf = DicomBytesIO()
        mbuf.is_little_endian = True
        mbuf.is_implicit_VR = False
        mbuf.write(b"\x00" * 128 + b"DICM")
        write_file_meta_info(mbuf, fm_copy, enforce_standard=True)
        return _InflatingDicomStream(fobj, body_off, mbuf.getvalue()), orig_meta
    fobj.seek(0)
    return fobj, orig_meta


def run_bounded_streaming_microprobe(prof_fd: int | None = None, prof_dir: Path | None = None) -> dict:
    import pydicom
    from pydicom import Dataset, FileMetaDataset
    from pydicom.pixels import iter_pixels
    from pydicom.uid import CTImageStorage, ExplicitVRBigEndian, ExplicitVRLittleEndian, ImplicitVRLittleEndian, generate_uid

    fds_pre = count_open_fds()
    raw_cand_relpaths: list[str] = []
    if prof_fd is not None and prof_dir is not None:
        raw_reg, _, _ = scan_tree_at_fd(prof_fd, "raw")
        for rpath in raw_reg:
            p_obj = Path(rpath)
            if p_obj.name.startswith(".") or p_obj.name.upper() == "DICOMDIR":
                continue
            raw_cand_relpaths.append(rpath)

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        workspace_frames_streamed = 0
        workspace_pixel_candidates = 0
        pixel_files_probed = 0
        pixel_decode_failures = 0
        dicom_header_failures = 0
        if raw_cand_relpaths and prof_fd is not None and prof_dir is not None:
            for rpath in raw_cand_relpaths:
                low_r = rpath.lower()
                by_name = low_r.endswith((".dcm", ".ima")) or "/dicom/" in low_r
                try:
                    with _open_rel_file_stream_nofollow(prof_fd, prof_dir, rpath) as fobj:
                        if not by_name:
                            fobj.seek(128)
                            if fobj.read(4) != b"DICM":
                                continue
                        stream, orig_meta = _open_dicom_pixel_stream(fobj)
                        hdr = pydicom.dcmread(stream, stop_before_pixels=True)
                        has_px_tag = stream.read(4) in _PIXEL_TAG_PREFIXES
                        sop_name = hdr.SOPClassUID.name if "SOPClassUID" in hdr else ""
                        rows_n = int(hdr.get("Rows", 0) or 0)
                        cols_n = int(hdr.get("Columns", 0) or 0)
                        mod_s = str(hdr.get("Modality", "")).upper()
                        is_px_image = has_px_tag or ("Image Storage" in sop_name) or rows_n > 0 or cols_n > 0
                        if not is_px_image:
                            del hdr
                            continue
                        workspace_pixel_candidates += 1
                        if pixel_files_probed >= 8:
                            del hdr
                            break
                        n_frames = int(hdr.get("NumberOfFrames", 1) or 0)
                        extra_kw: dict = {}
                        if "TransferSyntaxUID" not in orig_meta:
                            extra_kw["transfer_syntax_uid"] = (
                                ExplicitVRLittleEndian
                                if (not hdr.is_implicit_VR and hdr.is_little_endian)
                                else (ExplicitVRBigEndian if not hdr.is_little_endian else ImplicitVRLittleEndian)
                            )
                        del hdr
                        if not has_px_tag or rows_n <= 0 or cols_n <= 0 or n_frames < 1 or mod_s == "SR":
                            pixel_decode_failures += 1
                            continue
                        pydicom_log = logging.getLogger("pydicom")
                        prev_log_lvl = pydicom_log.level
                        pydicom_log.setLevel(logging.CRITICAL)
                        try:
                            stream.seek(0)
                            file_frames = 0
                            with contextlib.closing(iter_pixels(stream, **extra_kw)) as px_iter:
                                for frame_arr in px_iter:
                                    if getattr(frame_arr, "size", 0) <= 0:
                                        raise ValueError("empty pixel frame")
                                    workspace_frames_streamed += 1
                                    file_frames += 1
                                    del frame_arr
                                    if file_frames >= 4:
                                        break
                            if file_frames < 1:
                                pixel_decode_failures += 1
                            else:
                                pixel_files_probed += 1
                        except Exception:
                            pixel_decode_failures += 1
                        finally:
                            pydicom_log.setLevel(prev_log_lvl)
                except Exception:
                    dicom_header_failures += 1

        has_ws_imaging = workspace_pixel_candidates > 0 or dicom_header_failures > 0
        if has_ws_imaging:
            probe_source = "workspace"
            frames_streamed = workspace_frames_streamed
        else:
            probe_source = "synthetic_repo_probe" if prof_fd is None else "synthetic_zero_pixel_workspace"
            frames_streamed = 0
            st_u, se_u = generate_uid(), generate_uid()
            for _ in range(4):
                ds = Dataset()
                ds.file_meta = FileMetaDataset()
                ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
                ds.SOPClassUID = ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
                ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
                ds.PatientID, ds.PatientName = "PROBE", "Stream^Probe"
                ds.StudyInstanceUID, ds.SeriesInstanceUID = st_u, se_u
                ds.Modality, ds.Rows, ds.Columns = "CT", 32, 32
                ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
                ds.BitsAllocated = ds.BitsStored = 16
                ds.HighBit, ds.PixelRepresentation = 15, 0
                ds.PixelData = b"\x10\x00" * (32 * 32)
                buf = io.BytesIO()
                ds.save_as(buf, enforce_file_format=True)
                del ds
                buf.seek(0)
                hdr = pydicom.dcmread(buf, stop_before_pixels=True)
                _ = str(hdr.get("Modality", ""))
                del hdr
                buf.seek(0)
                with contextlib.closing(iter_pixels(buf)) as syn_iter:
                    for frame_arr in syn_iter:
                        frames_streamed += 1
                        del frame_arr
                buf.close()
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()

    fds_post = count_open_fds()
    probe_fd_delta = len(fds_post - fds_pre)
    bounded_ok = (
        peak_bytes < 32 * 1024 * 1024
        and frames_streamed >= 1
        and pixel_decode_failures == 0
        and dicom_header_failures == 0
        and probe_fd_delta == 0
        and (not has_ws_imaging or workspace_frames_streamed >= 1)
    )
    return {
        "bounded_ok": bounded_ok,
        "frames_streamed": frames_streamed,
        "workspace_pixel_candidates": workspace_pixel_candidates,
        "workspace_frames_streamed": workspace_frames_streamed,
        "pixel_decode_failures": pixel_decode_failures,
        "dicom_header_failures": dicom_header_failures,
        "probe_source": probe_source,
        "probe_fd_delta": probe_fd_delta,
        "peak_under_32mib": peak_bytes < 32 * 1024 * 1024,
    }


def inspect_streaming_and_shm(prof_fd: int | None = None, prof_dir: Path | None = None) -> dict:
    issues: list[str] = []
    with open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
        pipe_b = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, "src/medcare_engine/pipeline.py") or b""
        view_b = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, "src/medcare_engine/viewer.py") or b""
    pipe_txt = pipe_b.decode("utf-8", errors="replace")
    view_txt = view_b.decode("utf-8", errors="replace")
    if "iter_pixels" not in pipe_txt:
        issues.append("pipeline.py: missing O(1 slice) iter_pixels streaming scan")
    if "stop_before_pixels=True" not in view_txt:
        issues.append("viewer.py: missing stop_before_pixels=True in catalog builder")
    scan_block = pipe_txt.partition("def scan(")[2].partition("def ingest(")[0]
    if ".pixel_array" in scan_block:
        issues.append("pipeline.py: whole-volume .pixel_array call detected inside scan()")

    mprobe = run_bounded_streaming_microprobe(prof_fd=prof_fd, prof_dir=prof_dir)
    if not mprobe["bounded_ok"]:
        issues.append(f"streaming micro-probe exceeded bounds or leaked FD: {mprobe}")

    shm_path = Path("/dev/shm")
    shm_free_gib: float | None = None
    leaked_scratch: list[str] = []
    if shm_path.is_dir():
        try:
            stv = os.statvfs(shm_path)
            shm_free_gib = round((stv.f_bavail * stv.f_frsize) / (1024 ** 3), 2)
            my_uid = os.geteuid()
            with os.scandir(shm_path) as it:
                for ent in it:
                    if ent.name.startswith("medcare"):
                        try:
                            st = ent.stat(follow_symlinks=False)
                            if st.st_uid == my_uid:
                                leaked_scratch.append(ent.name)
                        except OSError:
                            pass
        except OSError:
            pass
    if leaked_scratch:
        issues.append(f"leaked /dev/shm scratch artifacts found: {sorted(leaked_scratch)}")
    return {
        "issues": issues,
        "shm_accessible": shm_path.is_dir(),
        "shm_gpu_8gib_ready": bool(shm_free_gib is not None and shm_free_gib >= 8.0),
        "leaked_shm_scratch": sorted(leaked_scratch),
        "microprobe": mprobe,
    }


def _probe_adapter_python_modules(adapter_py: str, mod_names: list[str]) -> dict[str, bool]:
    uniq = sorted({m.strip() for m in mod_names if m and m.strip()})
    if not uniq:
        return {}
    probe_code = (
        "import importlib.util, json, sys\n"
        "mods = json.loads(sys.argv[1])\n"
        "print(json.dumps({m: importlib.util.find_spec(m) is not None for m in mods}))\n"
    )
    try:
        proc = subprocess.run(
            [adapter_py, "-B", "-c", probe_code, json.dumps(uniq)],
            env=packs._clean_subprocess_env(allow_nc=False, verified_mroot=None),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip())
            if isinstance(parsed, dict):
                return {m: bool(parsed.get(m)) for m in uniq}
    except Exception:
        pass
    return {m: False for m in uniq}


def inspect_license_and_packs(
    ws_dir: Path | None,
    ws_fd: int | None,
    st_dir: Path | None,
    st_fd: int | None,
    eff_prof: str | None,
) -> dict:
    issues: list[str] = []
    unavailable_packs: list[str] = []
    unverified_remote_targets: list[str] = []
    enabled_packs = ["core-cpu"]

    try:
        cat = packs.load_catalog()
        by_id = {p["id"]: p for p in cat["packs"]}
    except Exception as exc:
        return {
            "issues": [f"packs_catalog.json validation failed: {exc}"],
            "unavailable_packs": [],
            "unverified_remote_targets": [],
            "enabled_packs": [],
            "catalog_packs_count": 0,
        }

    if packs.PACK_EXIT_RUNTIME_UNAVAILABLE != 3:
        issues.append(f"PACK_EXIT_RUNTIME_UNAVAILABLE drifted from 3 ({packs.PACK_EXIT_RUNTIME_UNAVAILABLE})")

    for req_nc in ("hepatobiliary-gpu", "spine-mri-gpu", "general-multimodal-gpu"):
        if not by_id.get(req_nc, {}).get("contains_noncommercial"):
            issues.append(f"catalog pack {req_nc!r} missing non-commercial classification")
    if not by_id.get("general-multimodal-gpu", {}).get("contains_gated_terms"):
        issues.append("catalog pack 'general-multimodal-gpu' missing gated_terms_required classification")

    if ws_dir is not None:
        try:
            pst = packs.read_packs_state(ws_dir, profile=eff_prof)
            enabled_packs = list(pst["enabled_packs"])
            cfgs = dict(pst["pack_configs"])
        except Exception as exc:
            issues.append(f"workspace state/packs.json license validation failed: {exc}")
            cfgs = {}

        extra_state_candidates: list[tuple[str, bytes | None]] = []
        if ws_fd is not None:
            try:
                extra_state_candidates.append(("enabled_packs.json", read_rel_bytes_at_fd(ws_fd, ws_dir, "enabled_packs.json")))
            except Exception as exc:
                issues.append(f"enabled_packs.json: {exc}")
        if st_fd is not None and st_dir is not None:
            try:
                extra_state_candidates.append(("state/enabled_packs.json", read_rel_bytes_at_fd(st_fd, st_dir, "enabled_packs.json")))
            except Exception as exc:
                issues.append(f"state/enabled_packs.json: {exc}")

        for label, raw_ep in extra_state_candidates:
            if raw_ep is None:
                continue
            try:
                ep_obj = json.loads(raw_ep.decode("utf-8"))
                ep_en, ep_cfgs = packs._validate_packs_state_payload(ep_obj, ws_dir / label, eff_prof, check_profile=True)
                for pid in ep_en:
                    if pid not in enabled_packs:
                        enabled_packs.append(pid)
                for k, v in ep_cfgs.items():
                    cfgs.setdefault(k, v)
            except Exception as exc:
                issues.append(f"{label} license/schema validation failed: {exc}")

        plg_obj: dict | None = None
        if st_fd is not None and st_dir is not None:
            try:
                plg_b = read_rel_bytes_at_fd(st_fd, st_dir, "plugins.json")
                if plg_b is not None:
                    parsed_plg = json.loads(plg_b.decode("utf-8"))
                    if isinstance(parsed_plg, dict):
                        plg_obj = parsed_plg
                    else:
                        issues.append("state/plugins.json must be a JSON object")
            except Exception as exc:
                issues.append(f"state/plugins.json parse error: {exc}")

        gpu_target = plugin_loader.resolve_effective_gpu_target(plg_obj)
        has_gpu_dir = gpu_target["plugin_dir_present"]
        gpu_ssh_target = gpu_target["ssh_target"]
        is_remote_gpu = gpu_target["is_remote_ssh"]

        adapter_py: str | None = None
        adapter_py_err: str | None = None
        try:
            adapter_py = packs._resolve_adapter_python()
        except Exception as exc:
            adapter_py_err = str(exc)
            issues.append(f"MEDCARE_PACK_PYTHON validation failed: {exc}")

        needed_local_mods: set[str] = set()
        for pid in enabled_packs:
            if pid == "core-cpu" or pid not in by_id:
                continue
            for m in by_id[pid].get("models", []):
                if m.get("optional"):
                    continue
                disp = m.get("dispatch") or {}
                dmode = disp.get("mode")
                if dmode in ("subprocess_cpu", "subprocess_gpu") or (dmode == "gpu_worker" and not is_remote_gpu):
                    needed_local_mods.update(disp.get("runtime_modules") or [])

        probed_mods = _probe_adapter_python_modules(adapter_py, sorted(needed_local_mods)) if (adapter_py and needed_local_mods) else {}

        local_hw_tier = None
        for pid in enabled_packs:
            if pid == "core-cpu" or pid not in by_id:
                continue
            pk = by_id[pid]
            pcfg = cfgs.get(pid) or {}
            mroot = str(pcfg.get("model_root") or "").strip()
            if mroot:
                try:
                    vmr = packs.validate_model_root(mroot, pack_id=pid, create_lock=False)
                    packs.verify_model_root_manifest(Path(vmr), pack_id=pid, create_lock=False)
                except Exception as exc:
                    issues.append(f"enabled pack {pid!r} model_root verification failed: {exc}")

            req_models = [m for m in pk.get("models", []) if not m.get("optional")]
            modes = {m.get("dispatch", {}).get("mode") for m in req_models}
            if modes == {"gpu_worker"}:
                if not has_gpu_dir:
                    unavailable_packs.append(f"{pid} (status=unavailable, exit_code=3: plugins/gpu directory missing)")
                elif is_remote_gpu:
                    unverified_remote_targets.append(
                        f"{pid} (status=unverified_remote_target: remote GPU worker {gpu_ssh_target!r} not probed during offline read-only audit)"
                    )
                else:
                    if local_hw_tier is None:
                        local_hw_tier = packs.detect_hardware_tier().get("detected_tier", "cpu")
                    miss_gw = [rm for m in req_models for rm in ((m.get("dispatch") or {}).get("runtime_modules") or []) if not probed_mods.get(rm, False)]
                    if local_hw_tier == "cpu" or miss_gw:
                        unavailable_packs.append(
                            f"{pid} (status=unavailable, exit_code=3: remote MEDCARE_GPU_SSH/ssh not configured and local GPU worker unavailable)"
                        )
            else:
                missing_local: list[str] = []
                if adapter_py_err:
                    missing_local.append("valid_MEDCARE_PACK_PYTHON")
                for m in req_models:
                    disp = m.get("dispatch") or {}
                    dmode = disp.get("mode")
                    if dmode == "gpu_worker":
                        if is_remote_gpu:
                            unverified_remote_targets.append(
                                f"{pid}:{m['model_id']} (status=unverified_remote_target: remote GPU worker {gpu_ssh_target!r})"
                            )
                        else:
                            if local_hw_tier is None:
                                local_hw_tier = packs.detect_hardware_tier().get("detected_tier", "cpu")
                            miss_m = [rm for rm in (disp.get("runtime_modules") or []) if not probed_mods.get(rm, False)]
                            if not has_gpu_dir or local_hw_tier == "cpu" or miss_m:
                                missing_local.append("gpu_worker_ssh_or_local_cuda")
                        continue
                    if dmode == "subprocess_gpu":
                        if local_hw_tier is None:
                            local_hw_tier = packs.detect_hardware_tier().get("detected_tier", "cpu")
                        if local_hw_tier == "cpu":
                            missing_local.append("local_gpu_device")
                    cli_bin = disp.get("cli_binary")
                    if cli_bin:
                        adapter_bin_dir = str(Path(adapter_py).parent) if adapter_py else ""
                        has_cli = bool(
                            (adapter_bin_dir and (Path(adapter_bin_dir) / cli_bin).is_file() and os.access(Path(adapter_bin_dir) / cli_bin, os.X_OK))
                            or shutil.which(cli_bin)
                        )
                        if not has_cli:
                            missing_local.append(f"cli:{cli_bin}")
                    for rmod in (disp.get("runtime_modules") or []):
                        if not probed_mods.get(rmod, False):
                            missing_local.append(rmod)
                if missing_local or not mroot:
                    unavailable_packs.append(
                        f"{pid} (status=unavailable, exit_code=3: missing_local={sorted(set(missing_local))}, model_root_configured={bool(mroot)})"
                    )

    return {
        "issues": issues,
        "unavailable_packs": unavailable_packs,
        "unverified_remote_targets": unverified_remote_targets,
        "enabled_packs": enabled_packs,
        "catalog_packs_count": len(cat["packs"]),
        "workspace_pack_configs": cfgs if ws_dir is not None else {},
    }


def inspect_cleanroom_readiness(
    ws_dir: Path | None,
    ws_fd: int | None,
    *,
    agent_dir: str | Path | None = None,
) -> dict:
    issues: list[str] = []
    skill_blobs: dict[str, bytes] = {}
    with open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
        pyproj_b = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, "pyproject.toml")
        plug_b = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, "plugins/gpu/plugin.json")
        tpl_reg, tpl_syms, _ = scan_tree_at_fd(eng_fd, "templates/skills")
        dev_reg, dev_syms, _ = scan_tree_at_fd(eng_fd, ".devin/skills")
        if tpl_syms or dev_syms:
            issues.append(f"symlink forbidden in engine skills directories: {tpl_syms + dev_syms}")
        tpl_found = sorted({Path(r).parts[2] for r in tpl_reg if len(Path(r).parts) == 4 and r.endswith("/SKILL.md")})
        dev_found = sorted({Path(r).parts[2] for r in dev_reg if len(Path(r).parts) == 4 and r.endswith("/SKILL.md")})
        if tpl_found != sorted(BUILTIN_SKILLS):
            issues.append(f"templates/skills mismatch: {tpl_found} != {sorted(BUILTIN_SKILLS)}")
        if dev_found != sorted(BUILTIN_SKILLS):
            issues.append(f".devin/skills mismatch: {dev_found} != {sorted(BUILTIN_SKILLS)}")
        for sname in BUILTIN_SKILLS:
            tb = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, f"templates/skills/{sname}/SKILL.md")
            db = read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, f".devin/skills/{sname}/SKILL.md")
            if tb is None or db is None or tb != db:
                issues.append(f"skill drift between templates/skills/{sname}/SKILL.md and .devin/skills/{sname}/SKILL.md")
            elif tb is not None:
                skill_blobs[sname] = tb

    if pyproj_b is None:
        issues.append("missing pyproject.toml")
    else:
        py_ver = tomllib.loads(pyproj_b.decode("utf-8")).get("project", {}).get("version")
        if py_ver != __version__:
            issues.append(f"version drift: __version__={__version__!r} != pyproject.toml={py_ver!r}")
    if plug_b is None:
        issues.append("missing plugins/gpu/plugin.json")
    else:
        pl_ver = json.loads(plug_b.decode("utf-8")).get("version")
        if pl_ver != __version__:
            issues.append(f"version drift: __version__={__version__!r} != plugin.json={pl_ver!r}")

    if len(probe.CORE_TOOLS) != 36:
        issues.append(f"unexpected CORE_TOOLS count: {len(probe.CORE_TOOLS)} != 36")

    ws_skill_checked = 0
    ws_snapshot_ready = False

    def _check_skill_roots(base_d: Path, base_f: int, label_pfx: str, roots: tuple[str, ...]) -> int:
        cnt = 0
        for sroot in roots:
            reg, syms, _ = scan_tree_at_fd(base_f, sroot)
            if syms:
                issues.append(f"symlink forbidden in {label_pfx}{sroot}: {syms}")
            for sname, exp_b in skill_blobs.items():
                rel_sk = f"{sroot}/{sname}/SKILL.md"
                if rel_sk in reg:
                    cnt += 1
                    wb = read_rel_bytes_at_fd(base_f, base_d, rel_sk)
                    if wb != exp_b:
                        issues.append(f"installed skill drift at {label_pfx}{rel_sk} (re-run `medcare up` to sync)")
        return cnt

    if ws_dir is not None and ws_fd is not None:
        ws_skill_checked += _check_skill_roots(
            ws_dir, ws_fd, "", (".devin/skills", ".claude/skills", ".cursor/skills", ".codex/skills", "orca-bot/skills", "orca-bot/.devin/skills")
        )
        rec_b = read_rel_bytes_at_fd(ws_fd, ws_dir, "state/records.json")
        ws_snapshot_ready = rec_b is not None

    raw_ag = str(agent_dir or "").strip()
    if raw_ag:
        ag_safe, ag_iss = inspect_path_safety(raw_ag, forbid_inside_engine=True)
        if ag_safe is not None and not ag_iss:
            with open_dir_nofollow_ctx(ag_safe) as ag_fd:
                ws_skill_checked += _check_skill_roots(
                    ag_safe, ag_fd, "agent_dir:", ("skills", ".devin/skills", ".claude/skills", ".cursor/skills", ".codex/skills")
                )

    return {
        "issues": issues,
        "workspace_skills_verified": ws_skill_checked,
        "workspace_snapshot_ready": ws_snapshot_ready,
    }


_PHYS_METRIC_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mm|cm|mL|ml|cm3|HU|ADC)\b")
_SE_IM_LOC_RE = re.compile(r"\bSe\s*(\d+)(?:\s*Im\s*(\d+))?\b", re.IGNORECASE)


def _verify_raw_dicom_member_stream(
    prof_fd: int,
    prof_dir: Path,
    rel_path: str,
) -> tuple[str | None, dict | None, str | None]:
    import numpy as np
    import pydicom
    from . import viewer

    try:
        with _open_rel_file_stream_nofollow(prof_fd, prof_dir, rel_path) as fobj:
            h = hashlib.sha256()
            while True:
                chunk = fobj.read(65536)
                if not chunk:
                    break
                h.update(chunk)
            fobj.seek(0)
            stream, meta = _open_dicom_pixel_stream(fobj)
            ds = pydicom.dcmread(stream, stop_before_pixels=True)
            has_px_tag = stream.read(4) in _PIXEL_TAG_PREFIXES
            uid_s = str(ds.get("SOPInstanceUID", ""))
            cls_s = str(ds.get("SOPClassUID", ""))
            orient = viewer.vec(ds, "ImageOrientationPatient")
            origin = viewer.vec(ds, "ImagePositionPatient")
            spacing = viewer.vec(ds, "PixelSpacing")
            size = [int(ds.Rows), int(ds.Columns)] if ("Rows" in ds and "Columns" in ds) else []
            count = int(ds.get("NumberOfFrames", 1))
            pos_z = None
            if count == 1 and len(orient) == 6 and len(origin) == 3:
                norm_v = np.cross(orient[:3], orient[3:])
                if np.isclose(np.linalg.norm(norm_v), 1.0, atol=1e-3):
                    pos_z = float(np.dot(norm_v, origin))
            return h.hexdigest(), {
                "uid": uid_s,
                "sop_class_uid": cls_s,
                "meta_uid": str(meta.get("MediaStorageSOPInstanceUID", uid_s)) if meta is not None else uid_s,
                "meta_class_uid": str(meta.get("MediaStorageSOPClassUID", cls_s)) if meta is not None else cls_s,
                "transfer_syntax_uid": (
                    str(meta.get("TransferSyntaxUID", pydicom.uid.ImplicitVRLittleEndian))
                    if meta is not None else str(pydicom.uid.ImplicitVRLittleEndian)
                ),
                "study_uid": str(ds.get("StudyInstanceUID", "")),
                "series_uid": str(ds.get("SeriesInstanceUID", "")),
                "modality": str(ds.get("Modality", "")),
                "sop_name": ds.SOPClassUID.name if "SOPClassUID" in ds else "",
                "has_image_shape": ("Rows" in ds or "Columns" in ds),
                "has_pixel_data": has_px_tag,
                "patient_identity": (
                    str(ds.get("PatientID", "")),
                    str(ds.get("PatientName", "")),
                    str(ds.get("PatientBirthDate", "")),
                    str(ds.get("IssuerOfPatientID", "")),
                ),
                "orient": orient,
                "origin": origin,
                "spacing": spacing,
                "size": size,
                "count": count,
                "position": pos_z,
                "slice_thickness_mm": viewer.first(ds.get("SliceThickness")),
            }, None
    except Exception as exc:
        return None, None, str(exc)


def inspect_imaging_reconciliation(
    prof_fd: int | None,
    prof_dir: Path | None,
    st_fd: int | None,
    st_dir: Path | None,
    files: dict[str, str],
    rep_info: dict | None,
    *,
    catalog_bytes: bytes | None = None,
    template_only: bool = False,
) -> dict:
    raw_reg, raw_syms, raw_irreg = scan_tree_at_fd(prof_fd, "raw") if prof_fd is not None else ([], [], [])
    dcm_files = [r for r in raw_reg if not Path(r).name.startswith(".")]
    live_raw_set = {r[len("raw/"):] for r in dcm_files if r.startswith("raw/")}
    raw_study_folders = {
        Path(r[len("raw/"):]).parts[0]
        for r in raw_reg
        if r.startswith("raw/") and len(Path(r[len("raw/"):]).parts) >= 2
    }

    cat_map: dict[str, dict] = {}
    cat_sr_list: list[dict] = []
    cat_obj: dict | None = None
    catalog_err: str | None = None
    cat_b = catalog_bytes
    if cat_b is None and st_fd is not None and st_dir is not None:
        try:
            cat_b = read_rel_bytes_at_fd(st_fd, st_dir, "catalog.json")
        except Exception as exc:
            catalog_err = f"state/catalog.json read error: {exc}"
    if cat_b is not None:
        try:
            parsed_cat = json.loads(cat_b.decode("utf-8"))
            cat_obj = parsed_cat if isinstance(parsed_cat, dict) else None
            raw_cat = cat_obj.get("catalog") if cat_obj is not None else None
            if isinstance(raw_cat, dict):
                cat_map = {str(k): v for k, v in raw_cat.items() if isinstance(v, dict)}
                if isinstance(cat_obj.get("sr"), list):
                    cat_sr_list = [x for x in cat_obj["sr"] if isinstance(x, dict)]
            else:
                catalog_err = "state/catalog.json missing valid 'catalog' mapping"
        except Exception as exc:
            catalog_err = f"state/catalog.json parse error: {exc}"

    cat_series_n = len(cat_map)
    spacing_series: list[str] = []
    stale_catalog_issues: list[str] = []
    stale_series_ids: set[str] = set()
    indexed_raw_rels: set[str] = set()
    indexed_uid_to_sha: dict[str, str] = {}
    indexed_identities: set[tuple[str, str, str, str]] = set()
    by_alias: dict[str, list[dict]] = {}
    by_se_num: dict[str, list[dict]] = {}

    root_mismatch = False
    if prof_dir is not None and cat_obj is not None and cat_obj.get("root"):
        exp_raw_root = str((prof_dir / "raw").resolve(strict=False))
        got_raw_root = str(Path(str(cat_obj["root"])).resolve(strict=False))
        if got_raw_root != exp_raw_root:
            root_mismatch = True
            stale_catalog_issues.append(
                f"state/catalog.json root {got_raw_root!r} does not match workspace raw directory {exp_raw_root!r}"
            )

    for sid, g in sorted(cat_map.items()):
        if g.get("spacing_review"):
            spacing_series.append(sid)
        series_stale = root_mismatch
        g_rows = g.get("rows") if isinstance(g.get("rows"), list) else []
        live_zs: list[float] = []
        if prof_fd is not None and prof_dir is not None:
            if not g_rows:
                series_stale = True
                stale_catalog_issues.append(f"series {sid}: catalog entry contains zero member rows")
            for r_item in g_rows:
                rpath = str(r_item.get("path") or "").strip() if isinstance(r_item, dict) else ""
                if not rpath or ".." in Path(rpath).parts:
                    series_stale = True
                    stale_catalog_issues.append(f"series {sid}: invalid member path {rpath!r}")
                    continue
                indexed_raw_rels.add(rpath)
                if rpath not in live_raw_set:
                    series_stale = True
                    stale_catalog_issues.append(f"series {sid}: indexed raw member 'raw/{rpath}' is missing on disk")
                    continue
                got_sha, got_hdr, h_err = _verify_raw_dicom_member_stream(prof_fd, prof_dir, f"raw/{rpath}")
                if h_err is not None or got_sha is None or got_hdr is None:
                    series_stale = True
                    stale_catalog_issues.append(f"series {sid}: raw member 'raw/{rpath}' unreadable ({h_err})")
                    continue
                exp_sha = str(r_item.get("sha256") or "").strip().lower()
                if not _SHA256_FULL_RE.fullmatch(exp_sha) or got_sha != exp_sha:
                    series_stale = True
                    stale_catalog_issues.append(f"series {sid}: raw member 'raw/{rpath}' sha256 changed since catalog build")
                else:
                    if got_hdr.get("uid"):
                        indexed_uid_to_sha[got_hdr["uid"]] = got_sha
                    if got_hdr.get("patient_identity") and got_hdr["patient_identity"][0]:
                        indexed_identities.add(got_hdr["patient_identity"])
                cat_or = [round(float(x), 5) for x in (g.get("orientation") or [])]
                got_or = [round(float(x), 5) for x in got_hdr["orient"]]
                cat_og = [round(float(x), 5) for x in (r_item.get("origin") or [])]
                got_og = [round(float(x), 5) for x in got_hdr["origin"]]
                cat_sp = [round(float(x), 5) for x in (r_item.get("spacing") or [])]
                got_sp = [round(float(x), 5) for x in got_hdr["spacing"]]
                cat_th, got_th = g.get("slice_thickness_mm"), got_hdr["slice_thickness_mm"]
                th_diff = (cat_th is not None or got_th is not None) and (
                    cat_th is None or got_th is None or round(float(cat_th), 5) != round(float(got_th), 5)
                )
                if (
                    got_or != cat_or
                    or got_og != cat_og
                    or got_sp != cat_sp
                    or got_hdr["size"] != list(r_item.get("size") or [])
                    or got_hdr["count"] != int(r_item.get("count", 0))
                    or th_diff
                ):
                    series_stale = True
                    stale_catalog_issues.append(
                        f"series {sid}: raw member 'raw/{rpath}' slice geometry/dimensions drifted from state/catalog.json"
                    )
                if got_hdr["position"] is not None:
                    live_zs.append(got_hdr["position"])
            zs_uniq = sorted({round(z, 3) for z in live_zs})
            if len(zs_uniq) >= 4:
                import numpy as np
                steps = np.diff(zs_uniq)
                if float(max(steps)) > 1.5 * float(np.median(steps)):
                    if sid not in spacing_series:
                        spacing_series.append(sid)
                    if not g.get("spacing_review"):
                        series_stale = True
                        stale_catalog_issues.append(
                            f"series {sid}: live raw DICOM z-step irregularity requires spacing_review=True (catalog is stale)"
                        )

        if series_stale:
            stale_series_ids.add(sid)
            continue

        se_s = str(g.get("series_number", "")).strip()
        if se_s:
            by_se_num.setdefault(se_s, []).append(g)
        by_alias.setdefault(sid, []).append(g)
        st_hash = str(g.get("study", "")).strip()
        if st_hash:
            by_alias.setdefault(st_hash, []).append(g)
        folders_for_g: set[str] = set()
        for r_item in g_rows:
            if isinstance(r_item, dict) and r_item.get("path"):
                rparts = Path(str(r_item["path"])).parts
                if rparts:
                    folders_for_g.add(rparts[0])
        for fld in sorted(folders_for_g):
            if prof_fd is None or fld in raw_study_folders:
                by_alias.setdefault(fld, []).append(g)
                if se_s:
                    by_alias.setdefault(f"{fld}:Se{se_s}", []).append(g)

    if prof_fd is not None and prof_dir is not None:
        from . import pipeline, viewer

        for sr_item in cat_sr_list:
            sr_path = str(sr_item.get("path") or "").strip()
            if not sr_path or ".." in Path(sr_path).parts:
                stale_catalog_issues.append(f"catalog SR entry has invalid path {sr_path!r}")
                continue
            indexed_raw_rels.add(sr_path)
            if sr_path not in live_raw_set:
                stale_catalog_issues.append(f"catalog SR member 'raw/{sr_path}' is missing on disk")
                continue
            sr_sha, sr_hdr, sr_err = _verify_raw_dicom_member_stream(prof_fd, prof_dir, f"raw/{sr_path}")
            if sr_err is not None or sr_sha is None or sr_sha != str(sr_item.get("sha256") or "").strip().lower():
                stale_catalog_issues.append(f"catalog SR member 'raw/{sr_path}' changed since catalog build")
            elif sr_hdr is not None:
                if sr_hdr.get("uid"):
                    indexed_uid_to_sha[sr_hdr["uid"]] = sr_sha
                if sr_hdr.get("patient_identity") and sr_hdr["patient_identity"][0]:
                    indexed_identities.add(sr_hdr["patient_identity"])

        if cat_series_n > 0 or cat_sr_list:
            dicomdir_expected_by_disc: dict[str, dict[str, tuple[str, str, str, str, str, str]]] = {}
            for dname in sorted(raw_study_folders):
                if f"{dname}/DICOMDIR" not in live_raw_set:
                    continue
                try:
                    import pydicom
                    with _open_rel_file_stream_nofollow(prof_fd, prof_dir, f"raw/{dname}/DICOMDIR") as f_dd:
                        dd_ds = pydicom.dcmread(f_dd)
                    dd_refs, dd_exp = pipeline._parse_dicomdir_in_memory(dd_ds)
                    disc_live = {
                        Path(*Path(rx).parts[1:]).as_posix()
                        for rx in live_raw_set
                        if Path(rx).parts and Path(rx).parts[0] == dname and len(Path(rx).parts) >= 2
                    }
                    miss_dd = sorted(dd_refs - disc_live)
                    if miss_dd:
                        stale_catalog_issues.append(
                            f"raw/{dname}/DICOMDIR: missing referenced DICOM member(s) {miss_dd[:3]}"
                        )
                    dicomdir_expected_by_disc[dname] = dd_exp
                except Exception as exc:
                    stale_catalog_issues.append(f"raw/{dname}/DICOMDIR: parse/validation failed ({exc})")
                    dicomdir_expected_by_disc[dname] = {}

            tok_s = str(cat_obj.get("token") or "") if cat_obj is not None else ""
            if st_fd is not None and st_dir is not None and _SHA256_FULL_RE.fullmatch(tok_s):
                aud_rows: list = []
                with contextlib.suppress(Exception):
                    aud_b = read_rel_bytes_at_fd(st_fd, st_dir, f"{tok_s}.audit", max_bytes=32_000_000)
                    if aud_b is not None and hashlib.sha256(aud_b).hexdigest() == tok_s:
                        aud_rows = (json.loads(aud_b.decode("utf-8")).get("report") or {}).get("rows") or []
                for ar in aud_rows:
                    if not isinstance(ar, dict) or viewer.classify_audit_row_for_catalog(ar) != "skip_zero_frame_instance":
                        continue
                    zf_path = str(ar.get("path") or "").strip()
                    if not zf_path or ".." in Path(zf_path).parts:
                        stale_catalog_issues.append(f"audited zero-frame DICOM entry has invalid path {zf_path!r}")
                        continue
                    indexed_raw_rels.add(zf_path)
                    if zf_path not in live_raw_set:
                        stale_catalog_issues.append(f"audited zero-frame DICOM member 'raw/{zf_path}' is missing on disk")
                        continue
                    zf_sha, zf_hdr, zf_err = _verify_raw_dicom_member_stream(prof_fd, prof_dir, f"raw/{zf_path}")
                    exp_zf_sha = str(ar.get("sha256") or "").strip().lower()
                    if (
                        zf_err is not None
                        or zf_sha is None
                        or zf_hdr is None
                        or zf_sha != exp_zf_sha
                        or zf_hdr["has_pixel_data"]
                        or zf_hdr["modality"] == "SR"
                        or "Image Storage" in zf_hdr["sop_name"]
                        or zf_hdr["has_image_shape"]
                    ):
                        stale_catalog_issues.append(f"audited zero-frame DICOM member 'raw/{zf_path}' changed or invalid since audit")
                        continue
                    cls_zf = viewer.classify_unindexed_raw_dicom_header(
                        zf_hdr, zf_sha, indexed_uid_to_sha=indexed_uid_to_sha, indexed_identities=indexed_identities
                    )
                    if cls_zf not in ("unindexed_instance", "duplicate"):
                        stale_catalog_issues.append(f"audited zero-frame DICOM member 'raw/{zf_path}' failed validation ({cls_zf})")
                        continue
                    zf_parts = Path(zf_path).parts
                    if len(zf_parts) >= 2 and zf_parts[0] in dicomdir_expected_by_disc:
                        zf_rel_dd = Path(*zf_parts[1:]).as_posix()
                        zf_dd_id = (
                            zf_hdr["uid"], zf_hdr["sop_class_uid"], zf_hdr["transfer_syntax_uid"],
                            zf_hdr["study_uid"], zf_hdr["series_uid"], zf_hdr["patient_identity"][0],
                        )
                        if dicomdir_expected_by_disc[zf_parts[0]].get(zf_rel_dd) != zf_dd_id:
                            stale_catalog_issues.append(f"raw/{zf_path}: DICOM header conflicts with raw/{zf_parts[0]}/DICOMDIR")
                            continue
                    indexed_uid_to_sha[zf_hdr["uid"]] = zf_sha
                    if zf_hdr.get("patient_identity") and zf_hdr["patient_identity"][0]:
                        indexed_identities.add(zf_hdr["patient_identity"])

            for un_r in sorted(live_raw_set - indexed_raw_rels):
                rparts = Path(un_r).parts
                if len(rparts) < 2:
                    stale_catalog_issues.append(f"raw/{un_r}: unexpected loose file at raw/ root")
                    continue
                disc_name = rparts[0]
                rel_in_disc = Path(*rparts[1:]).as_posix()
                if rel_in_disc == "DICOMDIR":
                    continue
                has_dd = disc_name in dicomdir_expected_by_disc
                dd_exp_map = dicomdir_expected_by_disc.get(disc_name, {})
                is_dcm_cand = (
                    rel_in_disc in dd_exp_map
                    or Path(un_r).suffix.lower() in (".dcm", ".ima")
                    or rel_in_disc.upper().startswith("DICOM/")
                )
                if not is_dcm_cand:
                    with contextlib.suppress(Exception), _open_rel_file_stream_nofollow(prof_fd, prof_dir, f"raw/{un_r}") as f_un:
                        f_un.seek(128)
                        is_dcm_cand = f_un.read(4) == b"DICM"
                if not is_dcm_cand:
                    continue
                if has_dd and rel_in_disc not in dd_exp_map:
                    stale_catalog_issues.append(
                        f"raw/{un_r}: unindexed DICOM file not listed in raw/{disc_name}/DICOMDIR"
                    )
                    continue
                un_sha, un_hdr, un_err = _verify_raw_dicom_member_stream(prof_fd, prof_dir, f"raw/{un_r}")
                if un_err is not None or un_sha is None or un_hdr is None:
                    stale_catalog_issues.append(
                        f"raw/{un_r}: unreadable/corrupt raw DICOM file absent from state/catalog.json ({un_err})"
                    )
                    continue
                if has_dd:
                    got_dd_id = (
                        un_hdr["uid"],
                        un_hdr["sop_class_uid"],
                        un_hdr["transfer_syntax_uid"],
                        un_hdr["study_uid"],
                        un_hdr["series_uid"],
                        un_hdr["patient_identity"][0],
                    )
                    if dd_exp_map.get(rel_in_disc) != got_dd_id:
                        stale_catalog_issues.append(
                            f"raw/{un_r}: DICOM header conflicts with raw/{disc_name}/DICOMDIR"
                        )
                        continue
                cls_un = viewer.classify_unindexed_raw_dicom_header(
                    un_hdr,
                    un_sha,
                    indexed_uid_to_sha=indexed_uid_to_sha,
                    indexed_identities=indexed_identities,
                )
                if cls_un == "duplicate":
                    continue
                stale_catalog_issues.append(
                    f"raw/{un_r}: unindexed raw DICOM file ({cls_un}) absent from state/catalog.json"
                )

    has_cached_masks = False
    if st_fd is not None:
        m_reg, _, _ = scan_tree_at_fd(st_fd, "masks")
        ts_reg, _, _ = scan_tree_at_fd(st_fd, "totalseg")
        has_cached_masks = any(f.endswith((".nii.gz", ".nii", ".json")) for f in (m_reg + ts_reg))

    idx_csv = files.get("imaging/index.csv", "")
    matched_index_rows = 0
    unmatched_index_rows = 0
    alias_issues: list[str] = []
    relevant_spacing_series: set[str] = set(spacing_series)

    if idx_csv.strip():
        for r_idx, ir in enumerate(csv.DictReader(io.StringIO(idx_csv)), 2):
            st_col = str(ir.get("status") or "").strip()
            reg_col = str(ir.get("region") or "").strip()
            mod_col = str(ir.get("modality") or "").strip().upper()
            loc_col = str(ir.get("reported_locator") or "").strip()
            alias_col = str(ir.get("local_study_alias") or "").strip()
            if any(m in (st_col + " " + reg_col) for m in _TEMPLATE_MARKERS):
                unmatched_index_rows += 1
                continue
            st_ok = st_col.lower() in VERIFIED_IMAGING_INDEX_STATUSES or st_col in VERIFIED_IMAGING_INDEX_STATUSES
            if not st_ok:
                unmatched_index_rows += 1
                alias_issues.append(f"imaging/index.csv#row{r_idx}: unverified status {st_col!r}")
                continue
            if cat_series_n == 0 and st_col.lower() in ("report_only_verified",):
                matched_index_rows += 1
                continue
            if not alias_col or alias_col not in by_alias:
                unmatched_index_rows += 1
                alias_issues.append(
                    f"imaging/index.csv#row{r_idx}: local_study_alias {alias_col!r} does not map to any indexed series in state/catalog.json"
                )
                continue
            cands = by_alias[alias_col]
            if mod_col:
                cands = [g for g in cands if str(g.get("modality", "")).upper() == mod_col]
                if not cands:
                    unmatched_index_rows += 1
                    alias_issues.append(
                        f"imaging/index.csv#row{r_idx}: alias {alias_col!r} has no indexed {mod_col} series in state/catalog.json"
                    )
                    continue
            m_loc = _SE_IM_LOC_RE.search(loc_col)
            if m_loc:
                want_se = m_loc.group(1)
                want_im = int(m_loc.group(2)) if m_loc.group(2) else None
                se_cands = [g for g in cands if str(g.get("series_number", "")) == want_se]
                if not se_cands:
                    unmatched_index_rows += 1
                    alias_issues.append(
                        f"imaging/index.csv#row{r_idx}: locator '{loc_col}' series Se{want_se} not found under alias {alias_col!r}"
                    )
                    continue
                if want_im is not None and not any(1 <= want_im <= int(g.get("frames", 0)) for g in se_cands):
                    unmatched_index_rows += 1
                    alias_issues.append(
                        f"imaging/index.csv#row{r_idx}: locator '{loc_col}' frame Im{want_im} out of bounds for alias {alias_col!r}"
                    )
                    continue
                cands = se_cands
            for g in cands:
                if g.get("spacing_review"):
                    relevant_spacing_series.add(str(g.get("series", "")))
            matched_index_rows += 1

    rep_md = files.get("imaging/reports.md", "")
    has_real_img_report = bool(rep_md.strip()) and not any(m in rep_md for m in ("待录入", "YYYY-MM-DD"))

    # Independent quantitative reconciliation must come from masks/totalseg or independent review records/HTML bound to an actual indexed series
    has_independent_record_quant = False
    for r_fp, r_txt in files.items():
        if r_fp == "imaging/reports.md" or not r_txt.strip() or any(m in r_txt for m in _TEMPLATE_MARKERS):
            continue
        if not (r_fp == "records/timeline.md" or r_fp == "records/exams.csv" or r_fp.startswith("records/updates/")):
            continue
        for ln in r_txt.splitlines():
            if not _PHYS_METRIC_RE.search(ln):
                continue
            for m_se in _SE_IM_LOC_RE.finditer(ln):
                se_cands = by_se_num.get(m_se.group(1), [])
                im_val = int(m_se.group(2)) if m_se.group(2) else 1
                if any(1 <= im_val <= int(g.get("frames", 0)) for g in se_cands):
                    has_independent_record_quant = True
                    break
            if not has_independent_record_quant and any(sid in ln for sid in cat_map if sid not in stale_series_ids):
                has_independent_record_quant = True
            if has_independent_record_quant:
                break
        if has_independent_record_quant:
            break

    has_independent_html_quant = False
    if rep_info and not rep_info.get("claim_violations") and not stale_series_ids:
        for mdt_secs in (rep_info.get("mdt_4way_sections") or {}).values():
            for sec in mdt_secs:
                if sec["role"] == "quantitative_model" and sec["slices"] and _PHYS_METRIC_RE.search(sec["body_text"]):
                    has_independent_html_quant = True

    has_quant_evidence = bool(has_cached_masks or has_independent_record_quant or has_independent_html_quant)
    spacing_flags = len(spacing_series)

    ev = [
        f"raw_files={len(dcm_files)}, indexed_series={cat_series_n}, spacing_review_flags={spacing_flags}, "
        f"stale_catalog_issues={len(stale_catalog_issues)}, matched_index_rows={matched_index_rows}, "
        f"imaging_reports_populated={has_real_img_report}, independent_quant_evidence={has_quant_evidence}"
    ]
    if catalog_err:
        ev.append(catalog_err)
    if raw_syms or raw_irreg:
        ev.append(f"symlinks/irregulars in raw/: {raw_syms + raw_irreg}")
    for st_iss in stale_catalog_issues[:6]:
        ev.append(f"stale_catalog: {st_iss}")
    if spacing_flags > 0:
        ev.append(
            f"spacing_review=True on {spacing_flags} series ({sorted(relevant_spacing_series)}): irregular z-step forbids unreviewed 3D volumetric sign-off"
        )
    for ai in alias_issues[:6]:
        ev.append(ai)
    if unmatched_index_rows > 0 and cat_series_n > 0 and not alias_issues:
        ev.append(f"imaging/index.csv has {unmatched_index_rows} unmatched/template study row(s)")

    has_relevant_imaging = bool(
        dcm_files or cat_series_n > 0 or has_real_img_report or matched_index_rows > 0 or alias_issues or stale_catalog_issues
    )
    if raw_syms or raw_irreg or catalog_err or (dcm_files and cat_series_n == 0):
        status = "OPEN"
    elif cat_series_n > 0 and (
        bool(stale_catalog_issues)
        or spacing_flags > 0
        or matched_index_rows == 0
        or unmatched_index_rows > 0
        or bool(alias_issues)
        or not has_real_img_report
        or not has_quant_evidence
    ):
        status = "PARTIAL"
    elif cat_series_n == 0 and (has_real_img_report or alias_issues) and unmatched_index_rows > 0:
        status = "PARTIAL"
    elif cat_series_n == 0 and template_only:
        status = "OPEN"
    elif cat_series_n == 0 and not template_only:
        status = "NOT_APPLICABLE"
        ev.append("text-only clinical case (no raw DICOM studies present)")
    else:
        status = "RESOLVED"

    return {
        "status": status,
        "has_relevant_imaging": has_relevant_imaging,
        "raw_files_count": len(dcm_files),
        "raw_symlinks": raw_syms + raw_irreg,
        "catalog_error": catalog_err,
        "stale_catalog_issues": stale_catalog_issues,
        "valid_aliases": sorted(by_alias.keys()),
        "indexed_series_count": cat_series_n,
        "spacing_review_flags": spacing_flags,
        "spacing_review_series": sorted(relevant_spacing_series),
        "matched_index_rows": matched_index_rows,
        "unmatched_index_rows": unmatched_index_rows,
        "alias_issues": alias_issues,
        "imaging_reports_populated": has_real_img_report,
        "quant_reconciliation_evidence": has_quant_evidence,
        "evidence": ev,
    }


def _make_problem(
    pid: str,
    title: str,
    category: str,
    status: str,
    evidence: list[str],
    alternatives: list[str],
    better_alternative_check: str,
    reopen_if: str,
    recommended_actions: list[str],
    metrics: dict | None = None,
) -> dict:
    out = {
        "id": pid,
        "title": title,
        "category": category,
        "status": status,
        "evidence": evidence,
        "alternatives": alternatives,
        "better_alternative_check": better_alternative_check,
        "reopen_if": reopen_if,
        "recommended_actions": recommended_actions,
    }
    if metrics is not None:
        out["metrics"] = metrics
    return out


def generate_plan(
    workspace: str | Path | None = None,
    *,
    repo_audit: bool = False,
    profile: str | None = None,
    reports_dir: str | Path | None = None,
    agent_dir: str | Path | None = None,
    age: float | None = None,
    sex: str = "",
) -> dict:
    raw_ws = str(workspace or "").strip()
    raw_ag = str(agent_dir or "").strip()
    if not raw_ws and not repo_audit:
        raise ValueError("pass a patient workspace path and/or --repo-audit")

    fds_before = count_open_fds()
    ws_path: Path | None = None
    ag_norm: str | None = None
    path_issues: list[str] = []
    eff_prof: str | None = None
    rel_root = "."
    ws_id: str | None = None

    if raw_ws:
        cand_p = Path(raw_ws).expanduser()
        if not cand_p.is_absolute():
            cand_p = Path.cwd() / cand_p
        try:
            cand_p.lstat()
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"workspace directory not found: {raw_ws}") from exc
        ws_path, path_issues = inspect_path_safety(raw_ws, forbid_inside_engine=True)

    if raw_ag:
        ag_p, ag_errs = inspect_path_safety(raw_ag, forbid_inside_engine=True)
        ag_norm = str(ag_p) if ag_p is not None else raw_ag
        if ag_errs:
            path_issues.extend(f"--agent-dir: {e}" for e in ag_errs)

    ws_fd: int | None = None
    prof_fd: int | None = None
    st_fd: int | None = None
    prof_dir: Path | None = None
    st_dir: Path | None = None

    try:
        if ws_path is not None and not [x for x in path_issues if not x.startswith("--agent-dir:")]:
            ws_fd = packs._open_dir_fd_strict_nofollow(ws_path, create=False)
            try:
                eff_prof, prof_dir = profiles.resolve_profile(ws_path, profile)
                rel_root = "." if prof_dir == ws_path else prof_dir.relative_to(ws_path).as_posix()
                ws_id = profiles.workspace_id_for(ws_path)
                st_dir = profiles.default_state_dir(ws_path, eff_prof, prof_dir)
                prof_fd = packs._open_dir_fd_strict_nofollow(prof_dir, create=False)
                if st_dir.exists() and not st_dir.is_symlink():
                    st_fd = packs._open_dir_fd_strict_nofollow(st_dir, create=False)
            except Exception as exc:
                path_issues.append(f"profile resolution failed: {exc}")

        files: dict[str, str] = {}
        snap_files: dict[str, str] | None = None
        cat_bytes_pinned: bytes | None = None
        commit = "none"
        template_only = True
        plan_not_run_checks: list[dict] = []
        iso_res: dict | None = None
        if prof_fd is not None and prof_dir is not None:
            try:
                files = _load_patient_text_files_at_fd(prof_fd, prof_dir)
                template_only = _is_template_only_records(files)
            except Exception as exc:
                path_issues.append(f"patient record scan failed: {exc}")
            if st_fd is not None and st_dir is not None:
                try:
                    snap_b = read_rel_bytes_at_fd(st_fd, st_dir, "records.json")
                    if snap_b is not None:
                        snap_obj = json.loads(snap_b.decode("utf-8"))
                        commit = str(snap_obj.get("commit") or "working-tree")
                        if isinstance(snap_obj.get("files"), dict):
                            snap_files = snap_obj["files"]
                except Exception as exc:
                    path_issues.append(f"state/records.json read failed: {exc}")
                with contextlib.suppress(Exception):
                    cat_bytes_pinned = read_rel_bytes_at_fd(st_fd, st_dir, "catalog.json")

        if not raw_ws:
            plan_not_run_checks.append({"id": "P1_dirty_intake_and_scanned_pdf", "reason": "no patient workspace specified (--repo-audit mode)"})
            p1 = _make_problem(
                "P1_dirty_intake_and_scanned_pdf",
                "Dirty Hospital Intake, Scanned PDFs & Lab Slip OCR Review",
                "clinical",
                "NOT_APPLICABLE",
                ["no patient workspace specified (--repo-audit mode)"],
                ["Poppler pdftotext for digital PDFs + RapidOCR/Tesseract for scanned pages", "Cloud OCR API (rejected: violates Zero-PHI offline boundary)"],
                "Local Poppler pdftotext + offline RapidOCR row-strip HTML verification preserves 100% Zero-PHI privacy while surfacing blank/scanned PDFs honestly.",
                "Any new file is dropped into <workspace>/inbox/ or OCR backend availability changes.",
                ["Pass a patient workspace to `medcare plan <workspace>` before clinical intake."],
            )
        elif prof_fd is None or prof_dir is None or st_dir is None:
            p1 = _make_problem(
                "P1_dirty_intake_and_scanned_pdf",
                "Dirty Hospital Intake, Scanned PDFs & Lab Slip OCR Review",
                "clinical",
                "OPEN",
                path_issues or ["workspace unreadable due to isolation/path error"],
                ["Fix workspace path/symlink isolation before running intake"],
                "Pinned O_NOFOLLOW workspace descriptors prevent symlink traversal during intake.",
                "Workspace root or inbox/ is modified.",
                ["Resolve workspace path isolation issues reported in P5 first."],
            )
        else:
            inb = inspect_inbox_and_drafts(prof_fd, prof_dir, st_fd, st_dir, files=files)
            sc = inb["state_counts"]
            cov_s = inb["scanned_pdf_ocr_coverage"]
            p1_ev = [
                f"inbox_files={len(inb['inbox_files'])}, verified_by_human={sc['verified_by_human']}, "
                f"extracted_unverified={sc['extracted']}, needs_human_review={sc['needs_human_review']}, "
                f"skipped={sc['skipped']}, truncated={sc['truncated']}",
                f"backends: pdftotext={inb['backends']['pdftotext']}, pdftoppm={inb['backends']['pdftoppm']}, "
                f"rapidocr={inb['backends']['rapidocr']}, tesseract={inb['backends']['tesseract']}, "
                f"scanned_pdf_ocr_coverage={cov_s if cov_s is not None else 'n/a'} ({len(inb['scanned_pdf_ocr_files'])}/{len(inb['scanned_pdf_files'])})",
            ]
            for bad in (
                inb["false_extracted_drafts"]
                + inb["corrupt_drafts"]
                + inb["stale_sha_mismatches"]
                + inb["unverifiable_pdf_drafts"]
                + inb["truncated_drafts"]
                + inb["inbox_symlinks"]
            ):
                p1_ev.append(bad)
            for u in inb["unextracted"][:8]:
                p1_ev.append(f"skipped inbox/{u['file']}: {u['reason']}")
            for nr in inb["needs_human_review_files"][:6]:
                p1_ev.append(f"needs_human_review: inbox/{nr}")
            for eu in inb["extracted_unverified_files"][:6]:
                p1_ev.append(f"extracted_awaiting_human_review: inbox/{eu}")

            if inb["unverifiable_pdf_drafts"]:
                plan_not_run_checks.append({
                    "id": "P1_pdf_backend_reverification",
                    "reason": "pdftotext backend unavailable; non-OCR PDF drafts kept unverified",
                })

            if (
                inb["false_extracted_drafts"]
                or inb["corrupt_drafts"]
                or inb["stale_sha_mismatches"]
                or inb["inbox_symlinks"]
                or inb["unextracted"]
                or inb["truncated_drafts"]
            ):
                p1_st = "OPEN"
                p1_act = [
                    "Run `./bin/medcare up <case_dir>` or `./bin/medcare extract-inbox <case_dir>` and inspect `inbox_skipped_files` (split or render unprocessed pages for any truncated multi-page scanned PDF).",
                    "For scanned/image-only PDFs or lab photos, install `rapidocr-onnxruntime==1.4.4` or `tesseract-ocr` and verify row strips before merging.",
                ]
            elif inb["needs_human_review_files"] or inb["extracted_unverified_files"] or inb["unverifiable_pdf_drafts"]:
                p1_st = "PARTIAL"
                p1_act = [
                    "Human-verify extracted drafts against original hospital slips and merge into `records/` (citing `inbox/<relpath>@<sha256>` with reviewed status) or mark `review_status: \"verified_by_human\"`."
                ]
            elif template_only:
                p1_st = "OPEN"
                p1_ev.append("workspace contains only scaffold template placeholders; awaiting real clinical records or inbox files")
                p1_act = ["Drop hospital PDFs/slips/notes into `<case_dir>/inbox/` and run `./bin/medcare up <case_dir>`."]
            else:
                p1_st = "RESOLVED"
                p1_act = ["Re-run `./bin/medcare extract-inbox <case_dir>` whenever new files arrive in `inbox/`."]
            p1 = _make_problem(
                "P1_dirty_intake_and_scanned_pdf",
                "Dirty Hospital Intake, Scanned PDFs & Lab Slip OCR Review",
                "clinical",
                p1_st,
                p1_ev,
                ["Poppler pdftotext + RapidOCR ONNX column-aware OCR + 1:1 row-strip human check", "Blind VLM end-to-end transcription (rejected: decimal/unit hallucination risk)"],
                "Hybrid pdftotext + column-aware RapidOCR with mandatory human row-strip verification beats unverified VLM transcription on hospital lab slips.",
                "Any new file enters `inbox/`, `sha256` changes, or any draft remains unverified.",
                p1_act,
                metrics={
                    "inbox_files_count": len(inb["inbox_files"]),
                    "state_counts": sc,
                    "unextracted_files": [u["file"] for u in inb["unextracted"]],
                    "truncated_files": inb["truncated_files"],
                    "false_extracted_count": len(inb["false_extracted_drafts"]),
                    "unverifiable_pdf_count": len(inb["unverifiable_pdf_drafts"]),
                    "scanned_pdf_count": len(inb["scanned_pdf_files"]),
                    "scanned_pdf_ocr_count": len(inb["scanned_pdf_ocr_files"]),
                    "scanned_pdf_ocr_coverage": inb["scanned_pdf_ocr_coverage"],
                },
            )

        if not raw_ws:
            plan_not_run_checks.append({"id": "P2_cross_hospital_conservation_and_units", "reason": "no patient workspace specified (--repo-audit mode)"})
            p2 = _make_problem(
                "P2_cross_hospital_conservation_and_units",
                "Cross-Hospital Lab Unit Harmonization, Chronology & Check1 Conservation",
                "clinical",
                "NOT_APPLICABLE",
                ["no patient workspace specified (--repo-audit mode)"],
                ["Deterministic Python unit conversion + 4 biochemical identity checks + drain/segment conservation", "LLM mental unit conversion (rejected: arithmetic error risk)"],
                "Deterministic unit tables + `reconcile check1` with explicit applicable-count reporting eliminates silent vacuous passes.",
                "New rows are added to `records/labs/results.csv`, `records/vitals_io.csv`, or `records/events.csv`.",
                ["Run `./bin/medcare reconcile check1 <case_dir>` after populating patient labs."],
            )
        else:
            rows = clinical.load_all_labs(files) if files else []
            integ = clinical.check_lab_plausibility_and_duplicates(rows) if rows else {"duplicate_timepoint_entries": [], "plausibility_outliers": []}
            c1 = reconcile.check1_conservation(files, state_dir=st_dir, state_fd=st_fd) if files else {
                "verdict": "PASS", "biochemical_identities_verified": 0, "drain_channels_verified": 0,
                "liver_segment_partitions_verified": 0, "unit_conflicts": [], "temporal_causality_violations": [],
                "delta_check_alerts": [], "unacknowledged_delta_alerts_count": 0, "violations": [],
            }
            applicable_n = int(c1["biochemical_identities_verified"]) + int(c1["drain_channels_verified"]) + int(c1["liver_segment_partitions_verified"])
            delta_alerts = c1.get("delta_check_alerts") or []
            unack_deltas = int(c1.get("unacknowledged_delta_alerts_count", 0))
            unharmonized_shifts: list[str] = []
            by_track: dict[tuple[str, str], list[dict]] = {}
            for r in rows:
                by_track.setdefault((r["specimen"], r["canonical"] or r["test"]), []).append(r)
            for (_, tkey), pts in sorted(by_track.items()):
                note, ok_h = clinical._detect_assay_shift(pts)
                if note and not ok_h:
                    unharmonized_shifts.append(f"{tkey}: {note}")
            chrono_issues: list[str] = []
            ev_csv = files.get("records/events.csv", "")
            prev_ev_dt = ""
            if ev_csv.strip():
                for idx_e, er in enumerate(list(csv.DictReader(io.StringIO(ev_csv))), 2):
                    dt_s = (er.get("date") or "").strip()
                    try:
                        d_obj = datetime.date.fromisoformat(dt_s)
                        if d_obj.year < 1970 or d_obj.year > 2100:
                            chrono_issues.append(f"records/events.csv#row{idx_e}: implausible event year {dt_s}")
                    except ValueError:
                        chrono_issues.append(f"records/events.csv#row{idx_e}: invalid ISO date {dt_s!r}")
                        continue
                    if prev_ev_dt and dt_s < prev_ev_dt:
                        chrono_issues.append(f"records/events.csv#row{idx_e}: out-of-order event date {dt_s} < {prev_ev_dt}")
                    prev_ev_dt = dt_s

            p2_ev = [
                f"labs_rows={len(rows)}, check1_verdict={c1['verdict']}, applicable_checks={applicable_n} "
                f"(biochem={c1['biochemical_identities_verified']}, drains={c1['drain_channels_verified']}, liver_seg={c1['liver_segment_partitions_verified']}), "
                f"unit_conflicts={len(c1.get('unit_conflicts', ()))}, temporal_violations={len(c1.get('temporal_causality_violations', ()))}, "
                f"delta_alerts={len(delta_alerts)} (unacknowledged={unack_deltas})"
            ]
            p2_ev.extend(c1["violations"])
            p2_ev.extend(unharmonized_shifts)
            p2_ev.extend(chrono_issues)
            for out_l in integ["plausibility_outliers"]:
                p2_ev.append(f"plausibility_outlier: {out_l['record']} {out_l['test']}={out_l['raw']} {out_l['unit']}")
            for da in delta_alerts[:8]:
                p2_ev.append(
                    f"delta_check_alert ({'ack' if da['acknowledged_in_review'] else 'needs_review'}): "
                    f"{da['test']} {da['from_value']} -> {da['to_value']} {da['unit']} in {da['interval_hours']}h "
                    f"({da['from_record']} -> {da['to_record']}) — {da['non_diagnostic_notice']}"
                )
            if applicable_n == 0:
                p2_ev.append("zero_applicable_conservation_checks: check1 passed vacuously with 0 applicable panels")

            if c1["verdict"] != "PASS" or unharmonized_shifts or chrono_issues or integ["plausibility_outliers"] or template_only or not rows:
                p2_st = "OPEN"
                p2_act = ["Verify cross-hospital units/dates/timestamps in `records/labs/results.csv` and `records/events.csv`, then re-run `./bin/medcare reconcile check1 <case_dir>`."]
            elif applicable_n == 0 or unack_deltas > 0:
                p2_st = "PARTIAL"
                p2_act = [
                    "Verify short-interval critical delta-check alerts against original slips (annotate `跳变已核` if clinically confirmed) and ensure complete paired conservation panels so `applicable_checks > 0`."
                ]
            else:
                p2_st = "RESOLVED"
                p2_act = ["Maintain `medcare add-labs` / `intake-commit` conservation gating on every lab update."]
            p2 = _make_problem(
                "P2_cross_hospital_conservation_and_units",
                "Cross-Hospital Lab Unit Harmonization, Chronology & Check1 Conservation",
                "clinical",
                p2_st,
                p2_ev,
                ["Deterministic unit conversion + 4 endogenous biochemical identities + chronological audit", "Unchecked raw string concatenation across hospitals (rejected: 10x/1000x unit errors)"],
                "Explicit unit harmonization plus non-zero `check1` applicable-count verification catches decimal/unit flips before scoring.",
                "Any lab/vital/event CSV changes or `applicable_checks` drops to 0.",
                p2_act,
                metrics={
                    "labs_rows": len(rows),
                    "check1_verdict": c1["verdict"],
                    "applicable_checks": applicable_n,
                    "biochemical_identities_verified": int(c1["biochemical_identities_verified"]),
                    "drain_channels_verified": int(c1["drain_channels_verified"]),
                    "liver_segment_partitions_verified": int(c1["liver_segment_partitions_verified"]),
                    "unit_conflicts_count": len(c1.get("unit_conflicts", ())),
                    "temporal_causality_violations_count": len(c1.get("temporal_causality_violations", ())),
                    "delta_check_alerts_count": len(delta_alerts),
                    "unacknowledged_delta_alerts_count": unack_deltas,
                },
            )

        eff_rdir = Path(reports_dir) if reports_dir else ((ws_path / "reports") if ws_path is not None else None)
        rep_info = inspect_reports_dual_track(
            eff_rdir, files, commit, st_dir, st_fd=st_fd, catalog_bytes=cat_bytes_pinned,
            snapshot_files=snap_files, age=age, sex=sex, eff_prof=eff_prof, rel_root=rel_root, ws_id=ws_id,
        ) if raw_ws and ws_path is not None and ws_fd is not None else None

        if not raw_ws:
            plan_not_run_checks.append({"id": "P3_quantitative_imaging_reconciliation", "reason": "no patient workspace specified (--repo-audit mode)"})
            p3 = _make_problem(
                "P3_quantitative_imaging_reconciliation",
                "16-Bit DICOM Indexing & Radiologist-vs-Quantitative Reconciliation",
                "clinical",
                "NOT_APPLICABLE",
                ["no patient workspace specified (--repo-audit mode)"],
                ["Pure-CPU pydicom Modality-LUT + SimpleITK 3D geometry + optional GPU segmentation packs", "8-bit JPEG screenshot visual guessing (rejected: destroys HU/ADC physics)"],
                "Native 16-bit Modality-LUT + SimpleITK registration in VM Core provides exact mm/HU coordinates with optional GPU pack escalation.",
                "New DICOM studies arrive in `raw/` or `imaging/reports.md` changes.",
                ["Index DICOM studies with `./bin/medcare up <case_dir>` and reconcile against `imaging/reports.md`."],
            )
        else:
            img_rec = inspect_imaging_reconciliation(
                prof_fd, prof_dir, st_fd, st_dir, files, rep_info,
                catalog_bytes=cat_bytes_pinned, template_only=template_only,
            )
            p3_st = img_rec["status"]
            if p3_st == "NOT_APPLICABLE":
                plan_not_run_checks.append({"id": "P3_dicom_imaging", "reason": "text-only clinical case (no raw DICOM studies present)"})
            if p3_st == "OPEN":
                p3_act = (
                    ["Run `./bin/medcare prepare <case_dir> --allow-folder-dicom` (or `medcare up`) to audit and index `raw/` DICOM studies."]
                    if img_rec["raw_files_count"] > 0
                    else ["Place DICOM studies under `<case_dir>/raw/<Study>/` and hospital imaging text in `imaging/reports.md`."]
                )
            elif p3_st == "PARTIAL":
                p3_act = [
                    "Inspect any `spacing_review` series slice-by-slice, verify `local_study_alias` in `imaging/index.csv` maps to actual indexed series, and record independent series-bound quantitative `mm/HU/mL` metrics."
                ]
            elif p3_st == "NOT_APPLICABLE":
                p3_act = ["If DICOM CDs/cloud films become available, drop into `raw/<Study>/` and re-run `medcare up`."]
            else:
                p3_act = ["Verify `data-mc-slice` coordinates via `verify-all` whenever imaging reports update."]
            p3 = _make_problem(
                "P3_quantitative_imaging_reconciliation",
                "16-Bit DICOM Indexing & Radiologist-vs-Quantitative Reconciliation",
                "clinical",
                p3_st,
                img_rec["evidence"],
                ["SimpleITK 3D registration/quant_3d + TotalSeg/MONAI/nnU-Net packs", "Manual slice eyeballing without spatial z-step verification (rejected)"],
                "Combining SimpleITK deterministic 3D geometry with matched `imaging/index.csv` and verbatim hospital radiology text prevents single-source blind spots.",
                "New files enter `raw/`, `spacing_review` triggers, or `imaging/reports.md` is updated.",
                p3_act,
                metrics={
                    "raw_files_count": img_rec["raw_files_count"],
                    "indexed_series_count": img_rec["indexed_series_count"],
                    "spacing_review_flags": img_rec["spacing_review_flags"],
                    "matched_index_rows": img_rec["matched_index_rows"],
                    "alias_issues_count": len(img_rec["alias_issues"]),
                    "imaging_reports_populated": img_rec["imaging_reports_populated"],
                    "quant_reconciliation_evidence": img_rec["quant_reconciliation_evidence"],
                },
            )

        if not raw_ws:
            plan_not_run_checks.append({"id": "P4_dual_track_family_and_mdt_reports", "reason": "no patient workspace specified (--repo-audit mode)"})
            p4 = _make_problem(
                "P4_dual_track_family_and_mdt_reports",
                "Dual-Track Clinician MDT Brief & Family 5-Core-Questions Zero-Layer Reports",
                "clinical",
                "NOT_APPLICABLE",
                ["no patient workspace specified (--repo-audit mode)"],
                ["Zero-Layer Flat Academic Paper HTML (`build-papers` + `verify-all`)", "Interactive tabbed/modal SPA HTML (rejected: hides clinical warnings on print/mobile)"],
                "Zero-Layer single-scroll HTML with `data-mc-lab-table=\"strict\"` and cryptographic SHA-256 manifests guarantees print & mobile parity.",
                "Patient records, imaging index, or HTML templates change.",
                ["Generate dual-track papers with `./bin/medcare build-papers` and gate with `./bin/medcare verify-all`."],
            )
        elif rep_info is None:
            p4 = _make_problem(
                "P4_dual_track_family_and_mdt_reports",
                "Dual-Track Clinician MDT Brief & Family 5-Core-Questions Zero-Layer Reports",
                "clinical",
                "OPEN",
                path_issues or ["workspace unreadable"],
                ["Fix workspace isolation errors before building reports"],
                "Reports must bind to a verified single-patient workspace snapshot.",
                "Workspace path or records change.",
                ["Fix P5 workspace errors first."],
            )
        else:
            p4_ev = [
                f"html_reports={len(rep_info['html_files'])}, mdt_files={rep_info['mdt_files']}, family_files={rep_info['family_files']}, "
                f"distinct_dual_track={rep_info['has_distinct_dual_track']}, strict_lab_tables={rep_info['strict_lab_tables']}, "
                f"family_5q_missing={rep_info['family_5q_missing']}, mdt_missing_4way={rep_info['mdt_missing_4way_roles']}"
            ]
            all_rep_errs = (
                rep_info["unanchored_lab_issues"]
                + rep_info["claim_violations"]
                + rep_info["four_way_violations"]
                + rep_info["layout_violations"]
                + rep_info["manifest_violations"]
            )
            p4_ev.extend(all_rep_errs[:10])
            if not rep_info["html_files"] or all_rep_errs:
                p4_st = "OPEN"
                p4_act = [
                    "Run `./bin/medcare prepare <case_dir>` followed by `./bin/medcare build-papers <case_dir> --out-dir <case_dir>/reports --age <age> --sex <M|F>`.",
                    "Gate deliverables with `./bin/medcare verify-all <case_dir> --reports-dir <case_dir>/reports` and `check-layout --zero-layer`.",
                ]
            elif (
                not rep_info["has_distinct_dual_track"]
                or rep_info["family_5q_missing"]
                or rep_info["mdt_missing_4way_roles"]
                or rep_info["strict_lab_tables"] == 0
                or template_only
            ):
                p4_st = "PARTIAL" if not template_only else "OPEN"
                p4_act = ["Generate two distinct HTML files (Clinician MDT 4-way brief + Family 5-question guide) from real reviewed records with `data-mc-lab-table=\"strict\"`."]
            else:
                p4_st = "RESOLVED"
                p4_act = ["Re-stamp and run `medcare verify-all` after any clinical record commit."]
            p4 = _make_problem(
                "P4_dual_track_family_and_mdt_reports",
                "Dual-Track Clinician MDT Brief & Family 5-Core-Questions Zero-Layer Reports",
                "clinical",
                p4_st,
                p4_ev,
                ["Dual-track Zero-Layer HTML (`01` Family 5-question guide + `02` Clinician MDT brief) gated by check6", "Single combined file or hand-typed table (rejected: conflates audiences & bypasses visible-value ledger audit)"],
                "Two distinct role-tagged Zero-Layer papers backed by one `data-mc-claim` visible-value ledger serve clinicians and families without numeric drift.",
                "Any record commit advances or HTML report body changes.",
                p4_act,
                metrics={
                    "html_count": len(rep_info["html_files"]),
                    "mdt_files": rep_info["mdt_files"],
                    "family_files": rep_info["family_files"],
                    "has_distinct_dual_track": rep_info["has_distinct_dual_track"],
                    "family_5q_missing": rep_info["family_5q_missing"],
                    "mdt_missing_4way_roles": rep_info["mdt_missing_4way_roles"],
                    "strict_lab_tables": rep_info["strict_lab_tables"],
                },
            )

        if not raw_ws:
            plan_not_run_checks.append({"id": "P5_single_patient_isolation_and_mcp", "reason": "no patient workspace specified (--repo-audit mode)"})
            p5 = _make_problem(
                "P5_single_patient_isolation_and_mcp",
                "Single-Patient Symlink-Free Workspace & Complete Local 4-Tuple MCP Isolation",
                "engineering",
                "NOT_APPLICABLE",
                ["no patient workspace specified (--repo-audit mode); single-patient filesystem & MCP binding verification requires a target workspace"],
                ["Per-case `0700` directory + pinned `root_fd` + complete 4-tuple MCP check + VM UID boundary", "Shared multi-patient database table in one MCP server (rejected: cross-patient PHI bleed risk)"],
                "Physical directory + complete 4-tuple local MCP binding (with dedicated VM/UID per docs/DEPLOY-VM.md for OS isolation) prevents cross-case bleed.",
                "A patient workspace or `--agent-dir` is provisioned or modified.",
                ["Pass `<case_dir>` (and `--agent-dir <dir>` when using external Orca/IDE configs) to audit single-patient isolation."],
            )
        elif ws_path is None or ws_fd is None or path_issues:
            p5 = _make_problem(
                "P5_single_patient_isolation_and_mcp",
                "Single-Patient Symlink-Free Workspace & Complete Local 4-Tuple MCP Isolation",
                "engineering",
                "OPEN",
                list(path_issues),
                ["Create a `0700` symlink-free directory outside the engine repo via `medcare up`"],
                "Kernel `openat(O_NOFOLLOW)` + complete 4-tuple MCP validation blocks cross-case symlink and config collisions.",
                "Workspace directory permissions, symlinks, or MCP configs change.",
                ["Move workspace outside engine repo, remove all symlinks, `chmod 0700 <case_dir>`, and re-run `medcare up`."],
            )
        else:
            iso_res = inspect_mcp_and_isolation(ws_path, ws_fd, eff_prof, agent_dir=agent_dir)
            iso = iso_res
            p5_ev = [
                f"checked_configs={iso['checked_configs']}, active_mcp_configs={iso['active_mcp_configs']}, "
                f"profiles_count={iso['profiles_count']}, issues={len(iso['issues'])}"
            ]
            p5_ev.extend(iso["issues"])
            if iso["issues"]:
                p5_st = "OPEN"
                p5_act = ["Fix MCP cross-case/incomplete binding or remove symlinks in workspace/`--agent-dir`, then re-run `medcare check`."]
            elif not iso["active_mcp_configs"]:
                p5_st = "PARTIAL"
                p5_ev.append("no active MCP client configuration found in workspace (pass `--agent-dir` if external or run `medcare up --agent <cli>`)")
                plan_not_run_checks.append({"id": "P5_mcp_client_binding", "reason": "no MCP configuration present in workspace and --agent-dir not provided"})
                p5_act = ["Wire single-patient MCP config via `medcare up <case_dir> --agent <cli>` or pass `--agent-dir <dir>` to audit external config."]
            else:
                p5_st = "RESOLVED"
                p5_act = ["Keep one isolated workspace/MCP binding per patient (note: OS-level process isolation requires dedicated VM/UID per docs/DEPLOY-VM.md)."]
            p5 = _make_problem(
                "P5_single_patient_isolation_and_mcp",
                "Single-Patient Symlink-Free Workspace & Complete Local 4-Tuple MCP Isolation",
                "engineering",
                p5_st,
                p5_ev,
                ["Pinned `root_fd` + complete 4-tuple local MCP validation + `0700` permissions", "Partial env MCP entries omitting MEDCARE_HOME/MEDCARE_RECORDS (rejected: falls back to shared ~/.local/share/medcare)"],
                "Requiring all 4 local MCP env keys across workspace and external `--agent-dir` configs prevents shared-state fallback and cross-case exposure.",
                "Any IDE/Codex/Orca MCP file or `profiles.json` is edited.",
                p5_act,
                metrics={"checked_configs": iso["checked_configs"], "active_mcp_configs": iso["active_mcp_configs"], "issues_count": len(iso["issues"])},
            )

        strm = inspect_streaming_and_shm(prof_fd=prof_fd, prof_dir=prof_dir)
        lic = inspect_license_and_packs(ws_path, ws_fd, st_dir, st_fd, eff_prof)
        clean = inspect_cleanroom_readiness(ws_path, ws_fd, agent_dir=agent_dir)
    finally:
        if st_fd is not None:
            os.close(st_fd)
        if prof_fd is not None:
            os.close(prof_fd)
        if ws_fd is not None:
            os.close(ws_fd)

    if not repo_audit:
        plan_not_run_checks.append({"id": "repo_architecture_and_doc_audit", "reason": "--repo-audit not enabled; skipped engine repository check2/check3/check4 scan"})
    if lic["unverified_remote_targets"]:
        plan_not_run_checks.append({
            "id": "P7_remote_gpu_worker_runtime",
            "reason": f"offline read-only audit did not SSH-probe remote GPU worker target(s): {lic['unverified_remote_targets']}",
        })

    fds_after = count_open_fds()
    fd_delta = len(fds_after - fds_before)
    p6_issues = list(strm["issues"])
    if fd_delta != 0:
        p6_issues.append(f"planner leaked {fd_delta} open file descriptor(s): {sorted(fds_after - fds_before)}")
    p6_ev = [
        f"streaming_checks_issues={len(p6_issues)}, open_fd_delta={fd_delta}, "
        f"microprobe_bounded_ok={strm['microprobe']['bounded_ok']}, shm_accessible={strm['shm_accessible']}, "
        f"leaked_shm_scratch={len(strm['leaked_shm_scratch'])}"
    ]
    p6_ev.extend(p6_issues)
    p6 = _make_problem(
        "P6_streaming_memory_and_fd_bounds",
        "Streaming DICOM I/O Call-Paths, Bounded Micro-Probe & Zero FD Leak",
        "engineering",
        "OPEN" if p6_issues else "RESOLVED",
        p6_ev,
        ["Per-slice `pydicom.pixels.iter_pixels` + `stop_before_pixels=True` + bounded micro-probe + scoped FD cleanup", "Loading whole 3D DICOM series pixel arrays into RAM during indexing (rejected: OOM on 2,000-slice CT)"],
        "Streaming slice-by-slice validation plus `tracemalloc` micro-probe and `try/finally` `os.close` verifies audit-process `open_fd_delta == 0`.",
        "`pipeline.py`/`viewer.py` I/O changes or `/dev/shm` accumulates `medcare*` scratch files.",
        ["Remove leaked `/dev/shm/medcare*` files and restore `iter_pixels` / FD `finally` closures."] if p6_issues else ["Verify `open_fd_delta == 0` via `medcare check` before every release."],
        metrics={
            "open_fd_delta": fd_delta,
            "microprobe_bounded_ok": strm["microprobe"]["bounded_ok"],
            "shm_gpu_8gib_ready": strm["shm_gpu_8gib_ready"],
            "leaked_shm_scratch_count": len(strm["leaked_shm_scratch"]),
        },
    )

    p7_ev = [
        f"catalog_packs={lic['catalog_packs_count']}, enabled_packs={lic['enabled_packs']}, "
        f"issues={len(lic['issues'])}, unavailable={len(lic['unavailable_packs'])}, "
        f"unverified_remote_targets={len(lic['unverified_remote_targets'])}"
    ]
    p7_ev.extend(lic["issues"])
    p7_ev.extend(lic["unavailable_packs"])
    p7_ev.extend(lic["unverified_remote_targets"])
    if lic["issues"]:
        p7_st = "OPEN"
        p7_act = ["Enable restricted packs only via `medcare pack enable` with explicit `--allow-noncommercial` / `--accept-gated-terms` and SHA-256 verified `--model-root`."]
    elif lic["unavailable_packs"] or lic["unverified_remote_targets"]:
        p7_st = "PARTIAL"
        p7_act = ["Install missing local pack runtimes/weights (honest exit 3 when unavailable) or run live GPU worker parity check (`reconcile check4`) for remote targets."]
    else:
        p7_st = "RESOLVED"
        p7_act = ["Keep pinned model revisions and read-only SHA-256 manifests enforced via `medcare pack manifest`."]
    p7 = _make_problem(
        "P7_upstream_model_license_honesty",
        "Catalog-Rebuilt Model License Gates & Target-Aware Capability Honesty",
        "engineering",
        p7_st,
        p7_ev,
        ["Catalog-rebuilt `--allow-noncommercial` + `--accept-gated-terms` + read-only SHA-256 manifest + target-aware exit 3 / remote status", "Trusting self-declared receipt flags or inferring remote GPU modules from local CPU VM (rejected)"],
        "Rebuilding license obligations from built-in `packs_catalog.json` and separating local `unavailable` from `unverified_remote_target` prevents false claims.",
        "`packs_catalog.json`, `state/packs.json`, `enabled_packs.json`, `state/plugins.json`, or `--model-root` changes.",
        p7_act,
        metrics={
            "enabled_packs": lic["enabled_packs"],
            "issues_count": len(lic["issues"]),
            "unavailable_count": len(lic["unavailable_packs"]),
            "unverified_remote_count": len(lic["unverified_remote_targets"]),
        },
    )

    p8_ev = [
        f"engine_version={__version__}, core_tools={len(probe.CORE_TOOLS)}, builtin_skills={len(BUILTIN_SKILLS)}, "
        f"ws_skills_verified={clean['workspace_skills_verified']}, ws_snapshot_ready={clean['workspace_snapshot_ready']}"
    ]
    p8_ev.extend(clean["issues"])
    if clean["issues"]:
        p8_st = "OPEN"
        p8_act = ["Align `__version__` with `pyproject.toml`/`plugin.json` and sync `templates/skills/*/SKILL.md` with `.devin/skills/*/SKILL.md`."]
    elif raw_ws and not clean["workspace_snapshot_ready"]:
        p8_st = "PARTIAL"
        p8_act = ["Run `./bin/medcare up <case_dir>` to publish `state/records.json`, wire MCP, and verify 36 core tools via `probe`."]
    else:
        p8_st = "RESOLVED"
        p8_act = ["Run `./bin/medcare check --repo-audit` in CI to preserve out-of-the-box reproducibility."]
    p8 = _make_problem(
        "P8_cleanroom_out_of_box_readiness",
        "Cleanroom Out-of-the-Box Version Alignment, 5-Skill Sync & MCP Probe Readiness",
        "engineering",
        p8_st,
        p8_ev,
        ["Single-command `medcare up` + byte-synced `templates/skills` <-> `.devin/skills` + automated `probe`", "Manual copy-paste of JSON/TOML configs and drifted skill copies (rejected: onboarding breakage)"],
        "Deterministic `medcare up` provisioning under `flock` + byte-identical skill mirrors guarantees cleanroom onboarding across all 5 CLIs.",
        "Engine version bumps, any `SKILL.md` edits, or MCP tool list changes.",
        p8_act,
        metrics={"issues_count": len(clean["issues"]), "workspace_snapshot_ready": clean["workspace_snapshot_ready"]},
    )

    problems = [p1, p2, p3, p4, p5, p6, p7, p8]
    status_counts = {s: sum(1 for pr in problems if pr["status"] == s) for s in ("RESOLVED", "PARTIAL", "OPEN", "NOT_APPLICABLE")}
    phi_scope = "zero_phi" if not raw_ws else "workspace_clinical_metadata_and_metrics"
    payload = {
        "schema": PLANNER_SCHEMA,
        "engine_version": __version__,
        "workspace": str(ws_path) if ws_path is not None else (raw_ws or None),
        "profile": eff_prof,
        "agent_dir": ag_norm,
        "repo_audit": bool(repo_audit),
        "phi_scope": phi_scope,
        "hard_invariants": build_hard_invariants(),
        "industry_landscape_refs": build_industry_landscape_refs(),
        "problems": problems,
        "strategy_guidance": {
            "mutable_by_evidence": True,
            "max_failed_trials_before_pivot": 2,
            "circuit_breaker_rule": "Halt repeated retries after 2 failed attempts on the same blocker; ingest Checker calibration_feedback, re-run `medcare plan`, and pivot to a verified deterministic or upstream alternative.",
            "active_problem_queue": [pr["id"] for pr in problems if pr["status"] in ("OPEN", "PARTIAL")],
        },
        "summary": status_counts,
        "not_run_checks": plan_not_run_checks,
    }
    payload["plan_digest"] = compute_plan_digest(payload)
    return payload


def validate_output_path_nofollow(output_path: str | Path) -> Path:
    return packs._validate_prospective_path_no_symlinks(output_path, allow_inside_engine=False)


def write_json_output_nofollow(output_path: str | Path, payload: dict) -> Path:
    dst = validate_output_path_nofollow(output_path)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return packs._atomic_write_file_nofollow(dst, raw, mode=0o600)


def format_plan_text(plan: dict) -> str:
    s = plan["summary"]
    lines = [
        f"MedCare Planner ({plan['schema']}) · engine v{plan['engine_version']} · phi_scope={plan['phi_scope']}",
        f"Target workspace: {plan['workspace'] or '(none — repo-audit mode)'} · repo_audit={plan['repo_audit']}",
        f"Summary: RESOLVED={s['RESOLVED']} PARTIAL={s['PARTIAL']} OPEN={s['OPEN']} NOT_APPLICABLE={s['NOT_APPLICABLE']}",
        f"Circuit breaker: max_failed_trials_before_pivot={plan['strategy_guidance']['max_failed_trials_before_pivot']} (mutable_by_evidence={plan['strategy_guidance']['mutable_by_evidence']})",
        "Problems:",
    ]
    for pr in plan["problems"]:
        ev0 = pr["evidence"][0] if pr["evidence"] else ""
        lines.append(f"  - [{pr['status']}] {pr['id']} ({pr['category']}): {ev0}")
    return "\n".join(lines)
