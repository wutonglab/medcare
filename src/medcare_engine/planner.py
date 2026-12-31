"""Deterministic pure VM-Core clinical & engineering problem planner (`medcare.planner.v1`)."""
import contextlib, csv, datetime, errno, hashlib, importlib.util, io, json, os, re, shutil, stat, subprocess, sys, tomllib, tracemalloc
from pathlib import Path
from . import __version__, clinical, intake_local, packs, probe, profiles, reconcile, site_config, sync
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
)
_TS_TITLE = "TotalSeg" + "mentator"
_SOUL_PATIENT_RE = re.compile(r"当前患者数据目录\*\*：`([^`\r\n]+)`")
_TEMPLATE_MARKERS = ("example-slip-01", "example-note", "示例部位", "待匹配光盘或只读到报告", "待录入")
_UNVERIFIED_REVIEW_TOKENS = frozenset({"", "待核", "待复核", "pending", "unverified", "auto", "machine", "draft", "todo"})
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


def _collect_human_verified_sources(files: dict[str, str]) -> set[str]:
    verified: set[str] = set()
    for rel, txt in files.items():
        if not rel.endswith(".csv") or not txt.strip():
            continue
        try:
            reader = csv.DictReader(io.StringIO(txt))
            for row in reader:
                rev = str(row.get("review") or "").strip()
                if rev.lower() in _UNVERIFIED_REVIEW_TOKENS or any(m in rev for m in _TEMPLATE_MARKERS):
                    continue
                src = str(row.get("source") or row.get("report_id") or "").strip()
                if not src or any(m in src for m in _TEMPLATE_MARKERS):
                    continue
                verified.add(src)
                verified.add(Path(src).name)
                verified.add(Path(src).stem)
        except Exception:
            continue
    return verified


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
    verified_sources = _collect_human_verified_sources(files or {})
    draft_entries: list[dict] = []
    corrupt_drafts: list[str] = []
    false_extracted_drafts: list[str] = []
    draft_by_rel: dict[str, dict] = {}
    draft_syms: list[str] = []
    draft_irreg: list[str] = []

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
            src_rel = str(obj.get("source_relpath") or "").strip()
            status_val = str(obj.get("status") or "EXTRACTED").upper()
            if not isinstance(ext_txt, str) or not ext_txt.strip():
                if status_val not in ("SKIPPED", "NEEDS_REVIEW", "NEEDS_HUMAN_REVIEW") and not status_val.startswith("SKIPPED_"):
                    false_extracted_drafts.append(f"{d_rel}: blank/empty extracted_text persisted as {status_val}")
                continue
            if not src_rel:
                corrupt_drafts.append(f"{d_rel}: missing source_relpath")
                continue
            vis_ver = obj.get("visual_verification") if isinstance(obj.get("visual_verification"), dict) else {}
            flagged_n = int(vis_ver.get("flagged_for_attention") or 0)
            rev_status = str(obj.get("review_status") or "").strip().lower()
            flags_resolved = obj.get("flags_resolved") is True
            in_verified_records = any(
                tok in verified_sources
                for tok in (src_rel, f"inbox/{src_rel}", Path(src_rel).name, Path(src_rel).stem)
            )
            if (rev_status == "verified_by_human" and (flagged_n == 0 or flags_resolved)) or (
                in_verified_records and flagged_n == 0 and rev_status not in ("needs_review", "needs_human_review", "pending", "flagged")
            ):
                disposition = "verified_by_human"
            elif flagged_n > 0 or rev_status in ("needs_review", "needs_human_review", "pending", "flagged"):
                disposition = "needs_human_review"
            else:
                disposition = "extracted"

            draft_info = {
                "draft_rel": d_rel,
                "source_relpath": src_rel,
                "sha256": str(obj.get("sha256") or ""),
                "method": str(obj.get("method") or ""),
                "extracted_chars": len(ext_txt.strip()),
                "candidate_lab_rows_count": int(obj.get("candidate_lab_rows_count") or 0),
                "flagged_for_attention": flagged_n,
                "disposition": disposition,
            }
            draft_entries.append(draft_info)
            draft_by_rel[src_rel] = draft_info

    has_pdf = bool(shutil.which("pdftotext"))
    has_rapid = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    has_tess = bool(shutil.which("tesseract"))

    skipped_items: list[dict] = []
    stale_sha_mismatches: list[str] = []
    nested_ignored: list[str] = []
    has_top_draft = any("/" not in k for k in draft_by_rel)

    for rel in inbox_files:
        raw_in = read_rel_bytes_at_fd(prof_fd, prof_dir, f"inbox/{rel}", max_bytes=32_000_000) or b""
        sha_full = hashlib.sha256(raw_in).hexdigest()
        ext = Path(rel).suffix.lower()
        d_match = draft_by_rel.get(rel)
        if d_match is not None:
            if d_match["sha256"] and d_match["sha256"] != sha_full:
                stale_sha_mismatches.append(f"inbox/{rel}: sha256 changed since draft {d_match['draft_rel']}")
            if ext == ".pdf":
                m_low = d_match["method"].lower()
                is_ocr_m = any(k in m_low for k in ("ocr", "tesseract", "vlm"))
                has_font = b"/Font" in raw_in
                has_xobj = (b"/Image" in raw_in) or (b"/XObject" in raw_in)
                if not raw_in or not raw_in.lstrip().startswith(b"%PDF-"):
                    false_extracted_drafts.append(f"{d_match['draft_rel']}: invalid or 0-byte PDF marked extracted")
                elif not has_font and not has_xobj:
                    false_extracted_drafts.append(f"{d_match['draft_rel']}: blank PDF (zero /Font and zero /Image objects) marked extracted")
                elif not is_ocr_m and not has_font:
                    false_extracted_drafts.append(f"{d_match['draft_rel']}: image-only/fontless PDF marked extracted via non-OCR method {d_match['method']!r}")
                elif not is_ocr_m and has_pdf:
                    out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw_in, check=False, capture_output=True, timeout=30)
                    if out.returncode != 0 or not out.stdout.decode("utf-8", errors="replace").strip():
                        false_extracted_drafts.append(
                            f"{d_match['draft_rel']}: blank/scanned PDF yielded no embedded text under pdftotext yet draft claims EXTRACTED"
                        )
            continue

        reason = "unextracted_pending_intake"
        extractable_now = False
        if ext in intake_local.TEXT_EXTS:
            if raw_in.decode("utf-8", errors="replace").strip():
                reason = "extractable_text_not_extracted"
                extractable_now = True
            else:
                reason = "empty_text_needs_review"
        elif ext == ".pdf":
            if not raw_in or not raw_in.lstrip().startswith(b"%PDF-"):
                reason = "empty_or_invalid_pdf_needs_review"
            elif not has_pdf:
                reason = "missing_pdftotext_backend" if (b"/Font" in raw_in) else "scanned_or_blank_pdf_needs_ocr_or_review"
            else:
                out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw_in, check=False, capture_output=True, timeout=30)
                if out.returncode == 0 and out.stdout.decode("utf-8", errors="replace").strip():
                    reason = "embedded_text_pdf_not_extracted"
                    extractable_now = True
                else:
                    reason = "scanned_or_blank_pdf_needs_ocr_or_review"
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

    verified_list = [d["source_relpath"] for d in draft_entries if d["disposition"] == "verified_by_human"]
    extracted_unverified = [d["source_relpath"] for d in draft_entries if d["disposition"] == "extracted"]
    needs_review_list = [d["source_relpath"] for d in draft_entries if d["disposition"] == "needs_human_review"]

    return {
        "inbox_files": inbox_files,
        "inbox_symlinks": inbox_syms + draft_syms,
        "inbox_irregulars": inbox_irreg + draft_irreg,
        "drafts_count": len(draft_entries),
        "drafts": draft_entries,
        "state_counts": {
            "verified_by_human": len(verified_list),
            "extracted": len(extracted_unverified),
            "needs_human_review": len(needs_review_list),
            "skipped": len(skipped_items),
        },
        "verified_by_human_files": sorted(verified_list),
        "extracted_unverified_files": sorted(extracted_unverified),
        "needs_human_review_files": sorted(needs_review_list),
        "corrupt_drafts": corrupt_drafts,
        "false_extracted_drafts": false_extracted_drafts,
        "stale_sha_mismatches": stale_sha_mismatches,
        "unextracted": skipped_items,
        "nested_ignored": nested_ignored,
        "backends": {"pdftotext": has_pdf, "rapidocr": has_rapid, "tesseract": has_tess},
    }


def _audit_mcp_dir_at_fd(
    base_dir: Path,
    base_fd: int,
    label_prefix: str,
    expected_spec: dict | None,
    ws_dir: Path,
    checked_configs: list[str],
    issues: list[str],
    *,
    is_external_agent_dir: bool = False,
) -> None:
    json_rels = [".mcp.json", ".cursor/mcp.json", ".devin/mcp_config.local.json"]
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
            if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict):
                raise ValueError("mcpServers must be a JSON object")
            if expected_spec is not None:
                site_config.validate_complete_local_mcp_servers(
                    doc["mcpServers"],
                    target_server_name="medcare",
                    expected_spec=expected_spec,
                    expected_patient_dir=ws_dir,
                )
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
            if expected_spec is not None:
                site_config.validate_complete_local_mcp_servers(
                    mcp_tbl,
                    target_server_name="medcare",
                    expected_spec=expected_spec,
                    expected_patient_dir=ws_dir,
                )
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
        try:
            paired_b = read_rel_bytes_at_fd(base_fd, base_dir, paired_mcp)
        except Exception:
            paired_b = None
        if paired_b is None:
            issues.append(f"{disp_soul} exists without paired local MCP config ({label_prefix}{paired_mcp})")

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

    _audit_mcp_dir_at_fd(ws_dir, ws_fd, "", expected_spec, ws_dir, checked_configs, issues, is_external_agent_dir=False)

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
                _audit_mcp_dir_at_fd(ag_safe, ag_fd, "agent_dir:", expected_spec, ws_dir, checked_configs, issues, is_external_agent_dir=True)

    mcp_only_configs = [c for c in checked_configs if not c.endswith("SOUL.md")]
    return {
        "issues": issues,
        "checked_configs": checked_configs,
        "active_mcp_configs": mcp_only_configs,
        "profiles_count": prof_count,
        "tree_symlinks": tree_syms,
    }


def _classify_report_track_role(fname: str, txt: str) -> str:
    m1 = _META_TRACK_RE.findall(txt)
    m2 = _META_TRACK_REV_RE.findall(txt)
    meta_vals = {v.strip().lower() for v in (m1 + m2) if v.strip()}
    if len(meta_vals) > 1:
        return "ambiguous_combined"
    if meta_vals == {"clinician_mdt"}:
        return "clinician_mdt"
    if meta_vals == {"family_guide"}:
        return "family_guide"

    title_m = re.search(r"<title\b[^>]*>([\s\S]*?)</title>", txt, re.IGNORECASE)
    h1_m = re.search(r"<h1\b[^>]*>([\s\S]*?)</h1>", txt, re.IGNORECASE)
    head_sig = ((title_m.group(1) if title_m else "") + " " + (h1_m.group(1) if h1_m else "") + " " + fname).lower()
    is_mdt = any(k in head_sig for k in ("mdt", "clinician", "多学科", "临床长卷"))
    is_fam = any(k in head_sig for k in ("family", "outpatient-guide", "家属", "门诊看诊实战指南", "白话解读"))
    if is_mdt and is_fam:
        return "ambiguous_combined"
    if is_mdt:
        return "clinician_mdt"
    if is_fam:
        return "family_guide"
    return "other"


def inspect_reports_dual_track(
    reports_dir: Path | None,
    files: dict[str, str],
    commit: str,
    state_dir: Path | None,
    *,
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
        "strict_lab_tables": 0,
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
    with open_dir_nofollow_ctx(r_safe) as rfd:
        reg, syms, irreg = scan_tree_at_fd(rfd, "")
        if syms or irreg:
            sym_errs = [f"symlink/irregular in reports_dir: {x}" for x in (syms + irreg)]
            bad = dict(empty_res, reports_dir=str(r_safe))
            bad["unanchored_lab_issues"] = sym_errs
            bad["claim_violations"] = sym_errs
            bad["manifest_violations"] = sym_errs
            return bad
        for rel in reg:
            if "/" not in rel and rel.endswith(".html"):
                raw_h = read_rel_bytes_at_fd(rfd, r_safe, rel)
                if raw_h is not None:
                    html_names.append(rel)
                    html_texts[rel] = raw_h.decode("utf-8", errors="replace")

    mdt_files: list[str] = []
    family_files: list[str] = []
    ambiguous_files: list[str] = []
    strict_tbl_cnt = 0
    claim_violations: list[str] = []
    unanchored_issues: list[str] = []
    mdt_missing_4way: list[str] = []
    ledger = reconcile.build_ground_truth_ledger(files, commit, age=age, sex=sex, state_dir=state_dir) if files else None

    unit_tokens = {
        "—", "-", "未测", "未复测", "u/l", "μmol/l", "umol/l", "mmol/l", "g/l", "mg/l", "mg/dl",
        "ng/ml", "pg/ml", "iu/ml", "u/ml", "%", "s", "mmhg", "10^9/l", "10⁹/l", "10^12/l", "10¹²/l",
        "ml/min/1.73m²", "ml/min", "g/l / u/l", "g/l / 10⁹/l", "— / mg/l", "u/ml / %",
    }
    req_4way = ("hospital_verbatim", "family_observation", "quantitative_model", "physician_review_questions")

    for name, txt in sorted(html_texts.items()):
        role = _classify_report_track_role(name, txt)
        if role == "ambiguous_combined":
            ambiguous_files.append(name)
            claim_violations.append(f"{name}: single HTML file cannot simultaneously claim both clinician_mdt and family_guide roles")
        elif role == "clinician_mdt":
            mdt_files.append(name)
            roles_found = {r.lower() for r in _EVIDENCE_ROLE_RE.findall(txt)}
            for req_r in req_4way:
                if req_r not in roles_found:
                    mdt_missing_4way.append(f"{name}:{req_r}")
        elif role == "family_guide":
            family_files.append(name)

        tbls = re.findall(r"(<table\b[^>]*>)([\s\S]*?)(</table>)", txt, re.IGNORECASE)
        for open_tag, tbody, _ in tbls:
            is_strict = bool(re.search(r'\bdata-mc-lab-table\s*=\s*["\']strict["\']', open_tag, re.IGNORECASE))
            if is_strict:
                strict_tbl_cnt += 1
                for tr_inner in reconcile._TR_RE.findall(tbody):
                    tds = reconcile._TD_RE.findall(tr_inner)
                    if len(tds) < 2:
                        continue
                    for td_attrs, td_inner in tds[1:]:
                        if "col-write" in td_attrs or "write-cell" in td_attrs:
                            continue
                        plain = re.sub(r"<[^>]+>", "", td_inner).strip()
                        if not plain or plain.lower() in unit_tokens:
                            continue
                        full_td = f"<td{td_attrs}>{td_inner}</td>"
                        if re.search(r"\d", plain) and "data-mc-claim=" not in full_td and "data-mc-src=" not in full_td:
                            unanchored_issues.append(f"{name}: unanchored numeric cell in strict lab table '{plain[:40]}'")
            else:
                hdr_txt = " ".join(re.findall(r"<th\b[^>]*>([\s\S]*?)</th>", tbody, re.IGNORECASE))
                hdr_plain = re.sub(r"<[^>]+>", "", hdr_txt)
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
                            if re.search(r"\d", plain) and "data-mc-claim=" not in full_td and "data-mc-src=" not in full_td:
                                unanchored_issues.append(f"{name}: unanchored numeric cell for lab '{c0_label}' outside strict table: '{plain[:40]}'")

        if ledger is not None:
            _, errs = reconcile.verify_html_claims_against_ledger(txt, ledger)
            for e in errs:
                claim_violations.append(f"{name}: {e}")
        elif re.search(r"\bdata-mc-(?:claim|src|slice)\s*=", txt, re.IGNORECASE):
            claim_violations.append(f"{name}: contains data-mc-* anchors but patient ground-truth ledger is empty/missing")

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
                expected_profile=eff_prof,
                expected_profile_root=rel_root,
                expected_workspace_id=ws_id,
            )
            manifest_violations.extend(c6["violations"])

    has_distinct_dual = bool(mdt_files and family_files and set(mdt_files).isdisjoint(set(family_files)))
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
        "strict_lab_tables": strict_tbl_cnt,
        "unanchored_lab_issues": unanchored_issues,
        "claim_violations": claim_violations,
        "layout_violations": layout_violations,
        "manifest_violations": manifest_violations,
        "html_texts_cache": html_texts,
    }


def run_bounded_streaming_microprobe(prof_fd: int | None = None, prof_dir: Path | None = None) -> dict:
    import pydicom
    from pydicom import Dataset, FileMetaDataset
    from pydicom.pixels import iter_pixels
    from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

    fds_pre = count_open_fds()
    sample_blobs: list[bytes] = []
    if prof_fd is not None and prof_dir is not None:
        raw_reg, _, _ = scan_tree_at_fd(prof_fd, "raw")
        for rpath in raw_reg:
            if rpath.lower().endswith((".dcm", ".ima")):
                b = read_rel_bytes_at_fd(prof_fd, prof_dir, rpath, max_bytes=16_000_000)
                if b:
                    sample_blobs.append(b)
                if len(sample_blobs) >= 4:
                    break
    if not sample_blobs:
        st_u, se_u = generate_uid(), generate_uid()
        for idx in range(4):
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
            sample_blobs.append(buf.getvalue())

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        frames_streamed = 0
        for blob in sample_blobs:
            hdr = pydicom.dcmread(io.BytesIO(blob), stop_before_pixels=True)
            _ = str(hdr.get("Modality", ""))
            del hdr
            full_ds = pydicom.dcmread(io.BytesIO(blob))
            for frame_arr in iter_pixels(full_ds):
                frames_streamed += 1
                del frame_arr
            del full_ds
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()

    fds_post = count_open_fds()
    probe_fd_delta = len(fds_post - fds_pre)
    bounded_ok = peak_bytes < 32 * 1024 * 1024 and frames_streamed >= 1 and probe_fd_delta == 0
    return {
        "bounded_ok": bounded_ok,
        "frames_streamed": frames_streamed,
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

        gpu_plugin_enabled = False
        gpu_ssh_target = ""
        if st_fd is not None and st_dir is not None:
            try:
                plg_b = read_rel_bytes_at_fd(st_fd, st_dir, "plugins.json")
                if plg_b is not None:
                    plg_obj = json.loads(plg_b.decode("utf-8"))
                    gpu_plugin_enabled = "gpu" in (plg_obj.get("enabled") or [])
                    gpu_ssh_target = str(((plg_obj.get("configs") or {}).get("gpu") or {}).get("ssh") or "").strip()
            except Exception as exc:
                issues.append(f"state/plugins.json parse error: {exc}")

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
                if not gpu_plugin_enabled:
                    unavailable_packs.append(f"{pid} (status=unavailable, exit_code=3: gpu plugin not enabled in state/plugins.json)")
                elif not gpu_ssh_target:
                    unavailable_packs.append(f"{pid} (status=unavailable, exit_code=3: gpu worker SSH target not configured)")
                else:
                    unverified_remote_targets.append(
                        f"{pid} (status=unverified_remote_target: remote GPU worker {gpu_ssh_target!r} not probed during offline read-only audit)"
                    )
            else:
                missing_local: list[str] = []
                for m in req_models:
                    disp = m.get("dispatch") or {}
                    dmode = disp.get("mode")
                    if dmode == "gpu_worker":
                        if not gpu_plugin_enabled or not gpu_ssh_target:
                            missing_local.append("gpu_worker_ssh")
                        else:
                            unverified_remote_targets.append(
                                f"{pid}:{m['model_id']} (status=unverified_remote_target: remote GPU worker {gpu_ssh_target!r})"
                            )
                        continue
                    if dmode == "subprocess_gpu":
                        if local_hw_tier is None:
                            local_hw_tier = packs.detect_hardware_tier().get("detected_tier", "cpu")
                        if local_hw_tier == "cpu":
                            missing_local.append("local_gpu_device")
                    cli_bin = disp.get("cli_binary")
                    if cli_bin and not shutil.which(cli_bin):
                        missing_local.append(f"cli:{cli_bin}")
                    for rmod in (disp.get("runtime_modules") or []):
                        if importlib.util.find_spec(rmod) is None:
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
        commit = "none"
        template_only = True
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

        if not raw_ws:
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
            p1_ev = [
                f"inbox_files={len(inb['inbox_files'])}, verified_by_human={sc['verified_by_human']}, "
                f"extracted_unverified={sc['extracted']}, needs_human_review={sc['needs_human_review']}, skipped={sc['skipped']}",
                f"backends: pdftotext={inb['backends']['pdftotext']}, rapidocr={inb['backends']['rapidocr']}, tesseract={inb['backends']['tesseract']}",
            ]
            for bad in inb["false_extracted_drafts"] + inb["corrupt_drafts"] + inb["stale_sha_mismatches"] + inb["inbox_symlinks"]:
                p1_ev.append(bad)
            for u in inb["unextracted"][:8]:
                p1_ev.append(f"skipped inbox/{u['file']}: {u['reason']}")
            for nr in inb["needs_human_review_files"][:6]:
                p1_ev.append(f"needs_human_review: inbox/{nr}")
            for eu in inb["extracted_unverified_files"][:6]:
                p1_ev.append(f"extracted_awaiting_human_review: inbox/{eu}")

            if inb["false_extracted_drafts"] or inb["corrupt_drafts"] or inb["stale_sha_mismatches"] or inb["inbox_symlinks"] or inb["unextracted"]:
                p1_st = "OPEN"
                p1_act = [
                    "Run `./bin/medcare up <case_dir>` or `./bin/medcare extract-inbox <case_dir>` and inspect `inbox_skipped_files`.",
                    "For scanned/image-only PDFs or lab photos, install `rapidocr-onnxruntime==1.4.4` or `tesseract-ocr` and verify row strips before merging.",
                ]
            elif inb["needs_human_review_files"] or inb["extracted_unverified_files"]:
                p1_st = "PARTIAL"
                p1_act = [
                    "Human-verify extracted drafts against original hospital slips and merge into `records/` (citing the inbox source with reviewed status) or mark `review_status: \"verified_by_human\"`."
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
                    "false_extracted_count": len(inb["false_extracted_drafts"]),
                },
            )

        if not raw_ws:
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
            c1 = reconcile.check1_conservation(files, state_dir=st_dir) if files else {
                "verdict": "PASS", "biochemical_identities_verified": 0, "drain_channels_verified": 0, "liver_segment_partitions_verified": 0, "violations": []
            }
            applicable_n = int(c1["biochemical_identities_verified"]) + int(c1["drain_channels_verified"]) + int(c1["liver_segment_partitions_verified"])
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
                f"(biochem={c1['biochemical_identities_verified']}, drains={c1['drain_channels_verified']}, liver_seg={c1['liver_segment_partitions_verified']})"
            ]
            p2_ev.extend(c1["violations"])
            p2_ev.extend(unharmonized_shifts)
            p2_ev.extend(chrono_issues)
            for out_l in integ["plausibility_outliers"]:
                p2_ev.append(f"plausibility_outlier: {out_l['record']} {out_l['test']}={out_l['raw']} {out_l['unit']}")
            if applicable_n == 0:
                p2_ev.append("zero_applicable_conservation_checks: check1 passed vacuously with 0 applicable panels")

            if c1["verdict"] != "PASS" or unharmonized_shifts or chrono_issues or integ["plausibility_outliers"] or template_only or not rows:
                p2_st = "OPEN"
                p2_act = ["Verify cross-hospital units/dates in `records/labs/results.csv` and `records/events.csv`, then re-run `./bin/medcare reconcile check1 <case_dir>`."]
            elif applicable_n == 0:
                p2_st = "PARTIAL"
                p2_act = ["Record complete paired panels (e.g. TBIL+DBIL+IBIL, TP+ALB+GLB, or 5-part WBC) or drain rows so `check1` verifies >0 conservation identities."]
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
                },
            )

        eff_rdir = Path(reports_dir) if reports_dir else ((ws_path / "reports") if ws_path is not None else None)
        rep_info = inspect_reports_dual_track(
            eff_rdir, files, commit, st_dir, snapshot_files=snap_files, age=age, sex=sex, eff_prof=eff_prof, rel_root=rel_root, ws_id=ws_id
        ) if raw_ws and ws_path is not None and ws_fd is not None else None

        if not raw_ws:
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
            raw_reg, raw_syms, _ = scan_tree_at_fd(prof_fd, "raw") if prof_fd is not None else ([], [], [])
            dcm_files = [r for r in raw_reg if not Path(r).name.startswith(".")]
            cat_series_n = 0
            spacing_flags = 0
            has_cached_masks = False
            if st_fd is not None and st_dir is not None:
                cat_b = read_rel_bytes_at_fd(st_fd, st_dir, "catalog.json")
                if cat_b is not None:
                    cat_obj = json.loads(cat_b.decode("utf-8"))
                    cat_map = cat_obj.get("catalog") or {}
                    cat_series_n = len(cat_map)
                    spacing_flags = sum(1 for g in cat_map.values() if isinstance(g, dict) and g.get("spacing_review"))
                m_reg, _, _ = scan_tree_at_fd(st_fd, "masks")
                ts_reg, _, _ = scan_tree_at_fd(st_fd, "totalseg")
                has_cached_masks = bool(m_reg or ts_reg)

            idx_csv = files.get("imaging/index.csv", "")
            matched_index_rows = 0
            unmatched_index_rows = 0
            if idx_csv.strip():
                for ir in csv.DictReader(io.StringIO(idx_csv)):
                    st_col = str(ir.get("status") or "").strip()
                    reg_col = str(ir.get("region") or "").strip()
                    alias_col = str(ir.get("local_study_alias") or "").strip()
                    if any(m in (st_col + " " + reg_col) for m in _TEMPLATE_MARKERS):
                        unmatched_index_rows += 1
                    elif alias_col and not any(k in st_col.lower() for k in ("unmatched", "pending", "待匹配", "只读到报告")):
                        matched_index_rows += 1
                    else:
                        unmatched_index_rows += 1

            rep_md = files.get("imaging/reports.md", "")
            has_real_img_report = bool(rep_md.strip()) and not any(m in rep_md for m in ("待录入", "YYYY-MM-DD"))
            html_blob = "\n".join((rep_info or {}).get("html_texts_cache", {}).values())
            has_quant_evidence = bool(
                has_cached_masks
                or _QUANT_RECONCILE_RE.search(rep_md)
                or _QUANT_RECONCILE_RE.search(files.get("records/timeline.md", ""))
                or ("data-mc-slice=" in html_blob and not (rep_info or {}).get("claim_violations"))
            )

            p3_ev = [
                f"raw_files={len(dcm_files)}, indexed_series={cat_series_n}, spacing_review_flags={spacing_flags}, "
                f"matched_index_rows={matched_index_rows}, imaging_reports_populated={has_real_img_report}, quant_reconciliation_evidence={has_quant_evidence}"
            ]
            if raw_syms:
                p3_ev.append(f"symlinks in raw/: {raw_syms}")
            if spacing_flags > 0:
                p3_ev.append(f"spacing_review=True on {spacing_flags} series: irregular z-step forbids unreviewed 3D volumetric interpolation")
            if unmatched_index_rows > 0 and cat_series_n > 0:
                p3_ev.append(f"imaging/index.csv has {unmatched_index_rows} unmatched/template study row(s)")

            if raw_syms or (dcm_files and cat_series_n == 0):
                p3_st = "OPEN"
                p3_act = ["Run `./bin/medcare prepare <case_dir> --allow-folder-dicom` (or `medcare up`) to audit and index `raw/` DICOM studies."]
            elif cat_series_n > 0 and (spacing_flags > 0 or matched_index_rows == 0 or unmatched_index_rows > 0 or not has_real_img_report or not has_quant_evidence):
                p3_st = "PARTIAL"
                p3_act = [
                    "Inspect any `spacing_review` series slice-by-slice, match `local_study_alias` in `imaging/index.csv`, and record quantitative `mm/HU/mL` or `Se/Im` coordinates in `imaging/reports.md`."
                ]
            elif cat_series_n == 0 and template_only:
                p3_st = "OPEN"
                p3_act = ["Place DICOM studies under `<case_dir>/raw/<Study>/` and hospital imaging text in `imaging/reports.md`."]
            elif cat_series_n == 0 and not template_only:
                p3_st = "NOT_APPLICABLE"
                p3_ev.append("text-only clinical case (no raw DICOM studies present)")
                p3_act = ["If DICOM CDs/cloud films become available, drop into `raw/<Study>/` and re-run `medcare up`."]
            else:
                p3_st = "RESOLVED"
                p3_act = ["Verify `data-mc-slice` coordinates via `verify-all` whenever imaging reports update."]
            p3 = _make_problem(
                "P3_quantitative_imaging_reconciliation",
                "16-Bit DICOM Indexing & Radiologist-vs-Quantitative Reconciliation",
                "clinical",
                p3_st,
                p3_ev,
                ["SimpleITK 3D registration/quant_3d + TotalSeg/MONAI/nnU-Net packs", "Manual slice eyeballing without spatial z-step verification (rejected)"],
                "Combining SimpleITK deterministic 3D geometry with matched `imaging/index.csv` and verbatim hospital radiology text prevents single-source blind spots.",
                "New files enter `raw/`, `spacing_review` triggers, or `imaging/reports.md` is updated.",
                p3_act,
                metrics={
                    "raw_files_count": len(dcm_files),
                    "indexed_series_count": cat_series_n,
                    "spacing_review_flags": spacing_flags,
                    "matched_index_rows": matched_index_rows,
                    "imaging_reports_populated": has_real_img_report,
                    "quant_reconciliation_evidence": has_quant_evidence,
                },
            )

        if not raw_ws:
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
            iso = inspect_mcp_and_isolation(ws_path, ws_fd, eff_prof, agent_dir=agent_dir)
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
