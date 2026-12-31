"""Offline local inbox extractor (PDF via pdftotext, images via RapidOCR ONNX row-layout or tesseract fallback)
with heuristic lab-row candidate pre-parsing and 1:1 original-slip row-strip visual verification HTML."""
import base64, errno, hashlib, html as html_lib, io, json, os, re, secrets, shutil, stat, statistics, subprocess, tempfile
from pathlib import Path
import numpy as np
from PIL import Image

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
TEXT_EXTS = {".txt", ".md", ".csv"}
_SHA256_FULL_RE = re.compile(r"^[0-9a-f]{64}$")
_TERM_VERIFIED_STATUSES = ("VERIFIED_BY_HUMAN", "HUMAN_VERIFIED", "CLINICIAN_VERIFIED")
_TERM_VERIFIED_REV = ("verified_by_human", "human_verified", "clinician_verified")
_LAB_LINE_RE = re.compile(
    r"^\s*(?:\d{1,3}[\s.、]+)?(?P<test>[A-Za-z\u4e00-\u9fffα-ωΑ-Ω][A-Za-z0-9\u4e00-\u9fffα-ωΑ-Ω()（）/_+\-· ]{0,26}?)"
    r"(?:\t+|\s{2,})(?P<val>(?:≈|~|>=|<=|≥|≤|>|＞|<|＜)?[-+]?\d+(?:\.\d+)?(?:\s*[↑↓HL])?)"
    r"(?:\t+|\s+)(?:(?P<arrow>[↑↓HL])\s+)?(?P<rest>[^\r\n]{1,48})$"
)
_REF_TOKEN_RE = re.compile(r"((?:<=|≤|<|＜|>=|≥|>|＞)\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:–|—|-|~|～)\s*\d+(?:\.\d+)?)")


def extract_candidate_lab_rows(text: str) -> list[dict]:
    candidates = []
    for raw_line in (text or "").splitlines():
        m = _LAB_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        test = m.group("test").strip()
        if any(skip in test for skip in ("日期", "时间", "姓名", "年龄", "床号", "标本", "审核", "检验者", "电话")):
            continue
        val = m.group("val").strip()
        arrow = (m.group("arrow") or "").strip()
        if arrow and arrow not in val:
            val = val + arrow
        rest = m.group("rest").strip()
        ref_m = _REF_TOKEN_RE.search(rest)
        ref_range = ref_m.group(1).replace(" ", "") if ref_m else ""
        unit = (rest[:ref_m.start()] + " " + rest[ref_m.end():]).strip() if ref_m else rest
        unit = re.sub(r"\s+", " ", unit).strip(" |,;，；")
        if unit and len(unit) <= 24:
            candidates.append(dict(test=test, result_as_recorded=val, unit=unit, ref_range=ref_range))
    return candidates[:200]


def _load_rapidocr():
    try:
        from rapidocr_onnxruntime import RapidOCR
        return RapidOCR()
    except Exception:
        return None


def preprocess_document_image(img_bytes: bytes) -> tuple[bytes, dict]:
    """OpenCV document scanner pipeline: 4-corner paper perspective dewarping + uneven shadow normalization."""
    info = {"dewarped": False, "shadow_normalized": False}
    try:
        import cv2
    except Exception:
        return img_bytes, info
    arr_u8 = np.frombuffer(img_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(arr_u8, cv2.IMREAD_COLOR)
    if bgr is None or min(bgr.shape[:2]) < 80:
        return img_bytes, info
    H, W = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 50, 150)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    cnts = sorted(cnts, key=cv2.contourArea, reverse=True)[:5]

    for c in cnts:
        area = cv2.contourArea(c)
        if not (0.28 * W * H <= area <= 0.93 * W * H):
            continue
        peri = cv2.arcLength(c, True)
        approx = cv2.approxPolyDP(c, 0.025 * peri, True)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            pts = approx.reshape(4, 2).astype(np.float32)
            s = pts.sum(axis=1)
            diff = np.diff(pts, axis=1).reshape(-1)
            tl, br = pts[np.argmin(s)], pts[np.argmax(s)]
            tr, bl = pts[np.argmin(diff)], pts[np.argmax(diff)]
            top_ang = abs(np.degrees(np.arctan2(tr[1] - tl[1], max(tr[0] - tl[0], 1.0))))
            if top_ang >= 1.2:
                w_out = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl), 64))
                h_out = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl), 64))
                dst = np.array([[0, 0], [w_out - 1, 0], [w_out - 1, h_out - 1], [0, h_out - 1]], dtype=np.float32)
                M = cv2.getPerspectiveTransform(np.array([tl, tr, br, bl], dtype=np.float32), dst)
                bgr = cv2.warpPerspective(bgr, M, (w_out, h_out), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
                gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                info["dewarped"] = True
                info["skew_corrected_deg"] = round(float(top_ang), 2)
            break

    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (31, 31)))
    if float(bg.std()) > 22.0:
        norm_g = cv2.divide(gray, bg, scale=255)
        bgr = cv2.cvtColor(norm_g, cv2.COLOR_GRAY2BGR)
        info["shadow_normalized"] = True

    if info["dewarped"] or info["shadow_normalized"]:
        ok, enc = cv2.imencode(".png", bgr)
        if ok:
            return enc.tobytes(), info
    return img_bytes, info


def cluster_ocr_boxes_column_aware(items: list[tuple], img_width: float) -> tuple[list[str], list[dict], dict]:
    """Split 2-column hospital lab slips before y-row clustering to prevent cross-column merging, and deduplicate stitched rows."""
    if not items:
        return [], [], {"columns_detected": 1, "deduplicated_rows": 0}
    heights = [max(it[3][3] - it[3][1], 6.0) for it in items]
    tol = max(statistics.median(heights) * 0.55, 6.0)

    def _cluster_single_col(col_items: list[tuple]) -> list[list[tuple]]:
        col_items = sorted(col_items, key=lambda t: t[0])
        rows: list[list[tuple]] = []
        for it in col_items:
            if not rows or abs(it[0] - statistics.mean(x[0] for x in rows[-1])) > tol:
                rows.append([it])
            else:
                rows[-1].append(it)
        return rows

    col_groups = [items]
    detected_cols = 1
    if img_width > 240 and len(items) >= 4:
        best_gutter = None
        for frac in (0.46, 0.48, 0.50, 0.52, 0.54):
            gx = frac * img_width
            # Ignore full-width header/footer rows within top/bottom 12%
            body = [it for it in items if (it[3][2] - it[3][0]) < 0.72 * img_width]
            if len(body) < 4:
                break
            left = [it for it in body if it[3][2] <= gx + 4.0]
            right = [it for it in body if it[3][0] >= gx - 4.0]
            cross = len(body) - len(left) - len(right)
            if len(left) >= 2 and len(right) >= 2 and cross <= max(0, int(0.04 * len(body))):
                best_gutter = gx
                break
        if best_gutter is not None:
            hdrs = [it for it in items if it[3][0] < best_gutter < it[3][2]]
            left_col = [it for it in items if it not in hdrs and 0.5 * (it[3][0] + it[3][2]) < best_gutter]
            right_col = [it for it in items if it not in hdrs and 0.5 * (it[3][0] + it[3][2]) >= best_gutter]
            col_groups = [hdrs, left_col, right_col]
            detected_cols = 2

    out_lines = []
    row_boxes = []
    seen_recent = set()
    dedup_n = 0
    for grp in col_groups:
        if not grp:
            continue
        for row in _cluster_single_col(grp):
            row.sort(key=lambda t: t[1])
            line_txt = "\t".join(t[2] for t in row if t[2])
            if not line_txt:
                continue
            norm_sig = re.sub(r"\s+", " ", line_txt).strip()
            if len(norm_sig) >= 8 and norm_sig in seen_recent:
                dedup_n += 1
                continue
            seen_recent.add(norm_sig)
            out_lines.append(line_txt)
            row_boxes.append(dict(
                text=line_txt,
                bbox=[round(min(t[3][0] for t in row), 1), round(min(t[3][1] for t in row), 1),
                      round(max(t[3][2] for t in row), 1), round(max(t[3][3] for t in row), 1)],
                min_confidence=round(min(t[4] for t in row), 3),
            ))
    return out_lines, row_boxes, {"columns_detected": detected_cols, "deduplicated_rows": dedup_n}


def classify_and_extract_clinical_doc(text: str) -> dict:
    """Classify medical text into 7 clinical document categories and extract structured fields for pathology/exams/vitals/events."""
    txt = text or ""
    low = txt.lower()
    if any(k in txt for k in ("病理诊断", "切缘", "免疫组化", "腺癌", "淋巴结")) and any(k in txt for k in ("病理", "石蜡", "冰冻", "pT", "切缘")):
        doc_type = "pathology_report"
    elif any(k in txt for k in ("手术记录", "手术名称", "麻醉方式", "术中见", "置管术", "造影术")):
        doc_type = "operative_or_intervention_note"
    elif any(k in txt for k in ("射血分数", "LVEF", "超声描述", "超声提示", "门静脉主干", "彩色多普勒")):
        doc_type = "ultrasound_or_echo"
    elif any(k in txt for k in ("肺功能", "FEV1", "MVV", "窦性心律", "心电图", "QTc")):
        doc_type = "pulmonary_or_ecg"
    elif any(k in txt for k in ("引流液", "胰肠管", "胆肠管", "体温", "护理记录")):
        doc_type = "nursing_drain_vitals"
    elif any(k in txt for k in ("出院带药", "用法用量", "口服", "每日一次", "停药")):
        doc_type = "medication_discharge_order"
    else:
        doc_type = "lab_slip"

    extracted = {}
    dt_m = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", txt)
    if dt_m:
        extracted["detected_date"] = f"{dt_m.group(1)}-{int(dt_m.group(2)):02d}-{int(dt_m.group(3)):02d}"

    if doc_type == "pathology_report":
        sz_m = re.search(r"(\d+(?:\.\d+)?)\s*[×xX*]\s*(\d+(?:\.\d+)?)\s*(?:cm|mm)", txt)
        if sz_m:
            unit_mul = 10.0 if "cm" in sz_m.group(0).lower() else 1.0
            extracted["tumor_max_size_mm"] = round(max(float(sz_m.group(1)), float(sz_m.group(2))) * unit_mul, 1)
        ln_m = re.search(r"淋巴结[^0-9\n]{0,12}(\d+)\s*/\s*(\d+)", txt)
        if ln_m:
            extracted["ln_positive"] = int(ln_m.group(1))
            extracted["ln_examined"] = int(ln_m.group(2))
        if "切缘阴性" in txt or "未见癌" in txt:
            extracted["margin_hint"] = "R0_candidate"
    elif doc_type in ("ultrasound_or_echo", "pulmonary_or_ecg"):
        for label, pat in [
            ("LVEF_pct", r"(?:LVEF|射血分数)[^0-9\n]{0,8}(\d{2}(?:\.\d+)?)\s*%"),
            ("FEV1_L", r"FEV1[^0-9/\n]{0,8}(\d+(?:\.\d+)?)\s*L"),
            ("MVV_pct", r"MVV[^0-9\n]{0,12}(\d{2,3}(?:\.\d+)?)\s*%"),
            ("HR_bpm", r"(?:心率|HR)[^0-9\n]{0,6}(\d{2,3})\s*(?:次/分|bpm)?"),
            ("QTc_ms", r"QTc[^0-9\n]{0,6}(\d{3,4})\s*ms"),
        ]:
            m = re.search(pat, txt, re.IGNORECASE)
            if m:
                extracted[label] = float(m.group(1))
    elif doc_type == "nursing_drain_vitals":
        bp_m = re.search(r"(\d{2,3}/\d{2,3})\s*mmHg", txt, re.IGNORECASE)
        if bp_m:
            extracted["blood_pressure_mmHg"] = bp_m.group(1)
        dr_m = re.findall(r"([A-Za-z\u4e00-\u9fff]{1,8}(?:引流管|管))[^0-9\n]{0,10}(\d+(?:\.\d+)?)\s*m[lL]", txt)
        if dr_m:
            extracted["drain_volumes_ml"] = [{"tube": k, "volume_ml": float(v)} for k, v in dr_m]

    return {"document_type": doc_type, "structured_fields": extracted}


def _rapidocr_table_lines_with_boxes(engine, img_source: Path | bytes) -> tuple[str | None, list[dict], dict]:
    raw_bytes = img_source if isinstance(img_source, (bytes, bytearray)) else img_source.read_bytes()
    clean_bytes, prep_info = preprocess_document_image(raw_bytes)
    with Image.open(io.BytesIO(clean_bytes)) as im_opened:
        im = im_opened.convert("RGB")
    res, _ = engine(np.array(im))
    if not res:
        return "", [], prep_info
    items = []
    for box, txt, score in res:
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        x0 = min(xs)
        yc = (min(ys) + max(ys)) / 2.0
        items.append((yc, x0, txt.strip(), [min(xs), min(ys), max(xs), max(ys)], float(score)))
    out_lines, row_boxes, col_info = cluster_ocr_boxes_column_aware(items, float(im.size[0]))
    confs = [it[4] for it in items]
    return "\n".join(out_lines), row_boxes, {
        **prep_info,
        **col_info,
        "clean_bytes": clean_bytes,
        "mean_confidence": round(statistics.mean(confs), 4) if confs else 0.0,
        "min_confidence": round(min(confs), 4) if confs else 0.0,
    }


def _probe_tesseract_lang() -> str | None:
    if not shutil.which("tesseract"):
        return None
    out = subprocess.run(["tesseract", "--list-langs"], check=False, capture_output=True, timeout=10)
    if out.returncode == 0:
        langs = {ln.strip() for ln in out.stdout.decode("utf-8", errors="replace").splitlines()[1:] if ln.strip()}
        return "chi_sim+eng" if "chi_sim" in langs else "eng"
    return "chi_sim+eng"


def _tesseract_ocr_with_boxes(img_bytes: bytes, lang: str = "chi_sim+eng") -> tuple[str | None, list[dict], dict]:
    clean_b, prep_info = preprocess_document_image(img_bytes)
    with Image.open(io.BytesIO(clean_b)) as im_opened:
        img_w = float(im_opened.size[0])
    out = subprocess.run(["tesseract", "stdin", "stdout", "-l", lang, "tsv"], input=clean_b, check=False, capture_output=True, timeout=90)
    if out.returncode != 0 and lang != "eng":
        out = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "tsv"], input=clean_b, check=False, capture_output=True, timeout=90)
    if out.returncode != 0:
        return None, [], prep_info
    raw_out = out.stdout.decode("utf-8", errors="replace")
    if raw_out.startswith("level\tpage_num\t"):
        items = []
        for ln in raw_out.splitlines()[1:]:
            cols = ln.split("\t")
            if len(cols) < 12 or cols[0] != "5":
                continue
            txt = cols[11].strip()
            if not txt:
                continue
            try:
                x, y, w, h, conf = float(cols[6]), float(cols[7]), float(cols[8]), float(cols[9]), float(cols[10])
            except ValueError:
                continue
            c01 = round(max(0.0, min(1.0, conf / 100.0)), 4) if conf >= 0 else 0.5
            items.append((y + 0.5 * h, x, txt, [x, y, x + w, y + h], c01))
        out_lines, row_boxes, col_info = cluster_ocr_boxes_column_aware(items, img_w)
        confs = [it[4] for it in items]
        return "\n".join(out_lines), row_boxes, {
            **prep_info,
            **col_info,
            "clean_bytes": clean_b,
            "mean_confidence": round(statistics.mean(confs), 4) if confs else 0.0,
            "min_confidence": round(min(confs), 4) if confs else 0.0,
        }
    has_t = bool(raw_out.strip())
    return raw_out, [], {
        **prep_info,
        "clean_bytes": clean_b,
        "mean_confidence": 0.75 if has_t else 0.0,
        "min_confidence": 0.75 if has_t else 0.0,
    }


def _read_reg_file_in_dir_fd(dfd: int, name: str) -> bytes:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    ffd = os.open(name, os.O_RDONLY | o_nofollow, dir_fd=dfd)
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular file forbidden in controlled OCR temp directory: {name}")
        chunks, rem = [], st.st_size
        while rem > 0:
            b = os.read(ffd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        return b"".join(chunks)
    finally:
        os.close(ffd)


def _probe_pdf_total_pages(raw_pdf: bytes) -> int | None:
    if not raw_pdf or not raw_pdf.lstrip().startswith(b"%PDF-"):
        return None
    if shutil.which("pdfinfo"):
        try:
            out = subprocess.run(["pdfinfo", "-"], input=raw_pdf, check=False, capture_output=True, timeout=20)
        except OSError:
            out = None
        if out is not None and out.returncode == 0:
            m_pg = re.search(r"^\s*Pages:\s*(\d+)\s*$", out.stdout.decode("utf-8", errors="replace"), re.MULTILINE | re.IGNORECASE)
            if m_pg and int(m_pg.group(1)) > 0:
                return int(m_pg.group(1))
    counts = [int(x) for x in re.findall(rb"/Type\s*/Pages\b[\s\S]{0,240}?/Count\s+(\d+)", raw_pdf)]
    leaf_pages = len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", raw_pdf))
    best = max(max(counts, default=0), leaf_pages)
    return best if best > 0 else None


def _ocr_scanned_pdf_bytes(
    raw_pdf: bytes,
    *,
    rapid_engine,
    tess_lang: str | None,
    dpi: int = 200,
    max_pages: int = 40,
) -> tuple[str | None, str | None, dict | None, bytes, list[dict], str, str]:
    has_pdftoppm = bool(shutil.which("pdftoppm"))
    has_ocr = (rapid_engine is not None) or bool(tess_lang)
    if not has_pdftoppm and not has_ocr:
        return (
            None, None, None, b"", [], "skipped_needs_ocr_or_review",
            "pdf_no_embedded_text_layer_needs_ocr: missing_pdftoppm_and_ocr_backend (install poppler-utils pdftoppm and rapidocr-onnxruntime or tesseract-ocr)",
        )
    if not has_pdftoppm:
        return (
            None, None, None, b"", [], "skipped_needs_ocr_or_review",
            "pdf_no_embedded_text_layer_needs_ocr: missing_pdftoppm_renderer (install poppler-utils for pdftoppm offline page rendering)",
        )
    if not has_ocr:
        return (
            None, None, None, b"", [], "skipped_needs_ocr_or_review",
            "pdf_no_embedded_text_layer_needs_ocr: missing_ocr_backend (install rapidocr-onnxruntime or tesseract-ocr + tesseract-ocr-chi-sim)",
        )

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    tmp_dir = tempfile.mkdtemp(prefix="medcare-pdfocr-")
    tdfd = -1
    pages_meta: list[dict] = []
    page_blocks: list[str] = []
    nonempty_means: list[float] = []
    nonempty_mins: list[float] = []
    first_vis = b""
    first_boxes: list[dict] = []
    primary_backend = "rapidocr_onnxruntime" if rapid_engine is not None else "tesseract"

    try:
        tdfd = os.open(tmp_dir, os.O_RDONLY | o_dir | o_nofollow)
        st_td = os.fstat(tdfd)
        if not stat.S_ISDIR(st_td.st_mode) or (st_td.st_mode & 0o077) != 0 or st_td.st_uid != os.geteuid():
            raise ValueError("unsafe permissions or ownership on controlled OCR temp directory")
        _write_file_in_dir_fd(tdfd, "source.pdf", raw_pdf, mode=0o600)
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), "-l", str(max_pages), str(Path(tmp_dir) / "source.pdf"), str(Path(tmp_dir) / "page")],
            check=False,
            capture_output=True,
            timeout=120,
        )
        try:
            os.unlink("source.pdf", dir_fd=tdfd)
        except FileNotFoundError:
            pass
        if proc.returncode != 0:
            return None, None, None, b"", [], "skipped_needs_ocr_or_review", "pdf_no_embedded_text_layer_needs_ocr: pdftoppm_render_failed"

        os.lseek(tdfd, 0, os.SEEK_SET)
        with os.scandir(tdfd) as it:
            entries = list(it)
        page_files: list[tuple[int, str]] = []
        for ent in entries:
            if ent.is_symlink() or not ent.is_file(follow_symlinks=False):
                raise ValueError(f"symlink or non-regular file forbidden in controlled OCR temp directory: {ent.name}")
            m_pg = re.fullmatch(r"page-0*(\d+)\.png", ent.name)
            if m_pg:
                page_files.append((int(m_pg.group(1) or "1"), ent.name))
        page_files.sort(key=lambda t: t[0])
        if not page_files:
            return None, None, None, b"", [], "skipped_empty_text_needs_review", "pdf_no_embedded_text_layer_needs_ocr: zero_rendered_pages_needs_review"

        for pno, fname in page_files:
            pg_bytes = _read_reg_file_in_dir_fd(tdfd, fname)
            os.unlink(fname, dir_fd=tdfd)
            p_txt: str | None = None
            p_boxes: list[dict] = []
            p_mean, p_min = 0.0, 0.0
            p_vis = pg_bytes
            used_bk = primary_backend
            if rapid_engine is not None:
                try:
                    p_txt, p_boxes, r_meta = _rapidocr_table_lines_with_boxes(rapid_engine, pg_bytes)
                    p_vis = r_meta.pop("clean_bytes", pg_bytes)
                    p_mean = float(r_meta.get("mean_confidence", 0.0))
                    p_min = float(r_meta.get("min_confidence", 0.0))
                    used_bk = "rapidocr_onnxruntime"
                except Exception:
                    p_txt, p_boxes = None, []
            if (p_txt is None or not p_txt.strip()) and tess_lang:
                p_txt, p_boxes, t_meta = _tesseract_ocr_with_boxes(pg_bytes, lang=tess_lang)
                p_vis = t_meta.pop("clean_bytes", pg_bytes)
                p_mean = float(t_meta.get("mean_confidence", 0.0))
                p_min = float(t_meta.get("min_confidence", 0.0))
                used_bk = "tesseract"
                if rapid_engine is None:
                    primary_backend = "tesseract"
            clean_ptxt = (p_txt or "").strip()
            pages_meta.append({
                "page": pno,
                "ocr_backend": used_bk,
                "mean_confidence": round(p_mean, 4),
                "min_confidence": round(p_min, 4),
                "char_count": len(clean_ptxt),
                "box_count": len(p_boxes),
            })
            if clean_ptxt:
                nonempty_means.append(p_mean)
                nonempty_mins.append(p_min)
                page_blocks.append(f"--- [Page {pno} | confidence={p_mean:.3f}] ---\n{clean_ptxt}")
                if not first_vis and p_boxes:
                    first_vis = p_vis
                    first_boxes = p_boxes
    finally:
        if tdfd >= 0:
            try:
                os.lseek(tdfd, 0, os.SEEK_SET)
                with os.scandir(tdfd) as it_clean:
                    rem_entries = list(it_clean)
                for rem_e in rem_entries:
                    try:
                        if rem_e.is_dir(follow_symlinks=False):
                            os.rmdir(rem_e.name, dir_fd=tdfd)
                        else:
                            os.unlink(rem_e.name, dir_fd=tdfd)
                    except OSError:
                        pass
            finally:
                os.close(tdfd)
        try:
            os.rmdir(tmp_dir)
        except OSError:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if not page_blocks:
        return (
            None, None, None, b"", [], "skipped_empty_text_needs_review",
            "pdf_no_embedded_text_layer_needs_ocr: scanned_pdf_ocr_empty_text_needs_review (no readable text detected in rendered PDF pages)",
        )
    probed_total = _probe_pdf_total_pages(raw_pdf) or 0
    rendered_pages = len(pages_meta)
    total_pages = max(probed_total, rendered_pages)
    unprocessed_pages = max(0, total_pages - rendered_pages)
    is_truncated = unprocessed_pages > 0
    ocr_summary = {
        "renderer": "pdftoppm",
        "dpi": dpi,
        "ocr_backend": primary_backend,
        "max_pages_cap": max_pages,
        "total_pages": total_pages,
        "rendered_pages": rendered_pages,
        "pages_rendered": rendered_pages,
        "unprocessed_pages": unprocessed_pages,
        "truncated": is_truncated,
        "pages_with_text": len(nonempty_means),
        "mean_confidence": round(statistics.mean(nonempty_means), 4),
        "min_confidence": round(min(nonempty_mins), 4),
        "pages": pages_meta,
    }
    method = "pdftoppm_rapidocr" if primary_backend == "rapidocr_onnxruntime" else "pdftoppm_tesseract"
    return "\n\n".join(page_blocks), method, ocr_summary, first_vis, first_boxes, "", ""


def build_visual_verification_html(
    img_bytes: bytes,
    row_boxes: list[dict],
    out_html_path: Path,
    source_relpath: str = "slip.png",
    *,
    dir_fd: int | None = None,
) -> dict:
    """Generate a self-contained side-by-side 1:1 original-image row-strip verification HTML with 1-click 11-column CSV export."""
    with Image.open(io.BytesIO(img_bytes)) as im_opened:
        im = im_opened.convert("RGB")
    W, H = im.size
    rows_html = []
    flagged_count = 0
    cand_count = 0
    for idx, rb in enumerate(row_boxes, 1):
        txt = rb.get("text", "")
        cands = extract_candidate_lab_rows(txt)
        cand = cands[0] if cands else None
        if cand:
            cand_count += 1
        x0, y0, x1, y1 = rb.get("bbox", [0, 0, W, min(H, 40)])
        pad_x, pad_y = 10, 6
        crop_box = (max(0, int(x0) - pad_x), max(0, int(y0) - pad_y), min(W, int(x1) + pad_x), min(H, int(y1) + pad_y))
        strip = im.crop(crop_box)
        buf = io.BytesIO()
        strip.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        conf = float(rb.get("min_confidence", 1.0))
        val_txt = cand["result_as_recorded"] if cand else ""
        suspicious = conf < 0.88 or bool(re.search(r"(^|\s)\.\d+", txt)) or ("?" in txt)
        if suspicious:
            flagged_count += 1
        row_cls = "flag-row" if suspicious else ""
        badge = f'<span class="badge-warn">需重点肉眼核对 (置信度 {conf:.2f})</span>' if suspicious else f'<span class="badge-ok">置信度 {conf:.2f}</span>'
        rows_html.append(f"""
        <tr class="{row_cls}" data-cand="{'1' if cand else '0'}">
          <td>{idx}<br>{badge}</td>
          <td class="strip-cell"><img src="data:image/png;base64,{b64}" alt="row-{idx}"><div class="raw-ocr">{html_lib.escape(txt)}</div></td>
          <td><input type="checkbox" class="inc" {'checked' if cand else ''}></td>
          <td><input type="text" class="f-test" value="{html_lib.escape(cand['test'] if cand else '')}"></td>
          <td><input type="text" class="f-val" value="{html_lib.escape(val_txt)}"></td>
          <td><input type="text" class="f-unit" value="{html_lib.escape(cand['unit'] if cand else '')}"></td>
          <td><input type="text" class="f-ref" value="{html_lib.escape(cand['ref_range'] if cand else '')}"></td>
        </tr>""")

    page = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>化验单原图切片逐行同屏核验台 - {html_lib.escape(source_relpath)}</title>
<style>
  body {{ font-family: "Noto Sans CJK SC", "PingFang SC", sans-serif; background:#f1f5f9; color:#0f172a; margin:0; padding:18px; font-size:13px; }}
  .bar {{ background:#0f172a; color:#fff; padding:12px 16px; border-radius:8px; display:flex; flex-wrap:wrap; gap:12px; align-items:center; justify-content:space-between; margin-bottom:14px; }}
  .bar input {{ padding:5px 8px; border-radius:4px; border:1px solid #475569; font-size:12.5px; }}
  .bar button {{ background:#2563eb; color:#fff; border:none; padding:7px 14px; border-radius:6px; font-weight:700; cursor:pointer; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; box-shadow:0 2px 10px rgba(0,0,0,0.06); }}
  th, td {{ border:1px solid #cbd5e1; padding:6px 8px; vertical-align:middle; }}
  th {{ background:#e2e8f0; text-align:left; }}
  .flag-row {{ background:#fef2f2; }}
  .strip-cell img {{ max-width:460px; max-height:54px; display:block; border:1px solid #94a3b8; border-radius:3px; background:#fff; }}
  .raw-ocr {{ font-size:11px; color:#64748b; margin-top:3px; font-family:monospace; }}
  input[type="text"] {{ width:100%; box-sizing:border-box; padding:4px 6px; border:1px solid #94a3b8; border-radius:4px; font-size:12.5px; }}
  .badge-warn {{ display:inline-block; background:#fee2e2; color:#991b1b; font-size:10.5px; font-weight:700; padding:1px 5px; border-radius:3px; }}
  .badge-ok {{ display:inline-block; background:#dcfce7; color:#166534; font-size:10.5px; padding:1px 5px; border-radius:3px; }}
</style></head><body>
<div class="bar">
  <div><strong>原图微距切片同屏核验台</strong> · 源文件：{html_lib.escape(source_relpath)}（共 {len(row_boxes)} 行，自动预填 {cand_count} 项，低置信/疑似残缺 {flagged_count} 项）</div>
  <div>
    采样日期 <input id="g_date" type="text" placeholder="YYYY-MM-DD" value="2026-12-23" style="width:105px">
    时间 <input id="g_time" type="text" placeholder="08:00" style="width:68px">
    标本 <input id="g_spec" type="text" value="血液" style="width:68px">
    面板 <input id="g_panel" type="text" value="门诊复查" style="width:85px">
    <button onclick="exportCsv()">一键导出已核准 11 列 CSV</button>
  </div>
</div>
<table>
  <thead><tr><th style="width:95px">行号 / 置信度</th><th>原单 1:1 局部微距截图（防 .42 漏字盲区）</th><th style="width:42px">入库</th><th style="width:150px">检验项目 (test)</th><th style="width:120px">结果 (保留↑↓)</th><th style="width:95px">单位 (unit)</th><th style="width:120px">参考范围</th></tr></thead>
  <tbody>{''.join(rows_html)}</tbody>
</table>
<script>
function csvEsc(s) {{
  const v = String(s || '').trim();
  return (v.includes(',') || v.includes('"') || v.includes('\\n')) ? '"' + v.replace(/"/g, '""') + '"' : v;
}}
function exportCsv() {{
  const dt = document.getElementById('g_date').value.trim();
  const tm = document.getElementById('g_time').value.trim();
  const sp = document.getElementById('g_spec').value.trim() || '血液';
  const pn = document.getElementById('g_panel').value.trim() || '常规检验';
  const src = {json.dumps(source_relpath)};
  const lines = ['date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator'];
  document.querySelectorAll('tbody tr').forEach((tr, idx) => {{
    if (!tr.querySelector('.inc').checked) return;
    const t = tr.querySelector('.f-test').value;
    const v = tr.querySelector('.f-val').value;
    const u = tr.querySelector('.f-unit').value;
    const r = tr.querySelector('.f-ref').value;
    if (!t.trim() || !v.trim()) return;
    lines.push([dt, tm, sp, pn, t, u || '定性', v, r, '原图切片核对', src, 'row' + (idx+1)].map(csvEsc).join(','));
  }});
  const blob = new Blob([lines.join('\\n') + '\\n'], {{type: 'text/csv;charset=utf-8'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'verified-labs.csv';
  a.click();
}}
</script></body></html>"""
    out = Path(out_html_path).resolve(strict=False)
    if dir_fd is not None:
        _write_file_in_dir_fd(dir_fd, out.name, page.encode("utf-8"), mode=0o600)
    else:
        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        out.write_text(page, encoding="utf-8")
        os.chmod(out, 0o600)
    return dict(verification_html=str(out), total_ocr_rows=len(row_boxes), prefilled_candidates=cand_count, flagged_for_attention=flagged_count)


def _write_file_in_dir_fd(dfd: int, name: str, data: bytes, *, mode: int = 0o600) -> None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"symlink or non-regular draft file forbidden: {name}")
    except FileNotFoundError:
        pass
    tmp_name = f".{name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dfd)
    try:
        os.fchmod(tfd, mode)
        mv = memoryview(data)
        while mv:
            mv = mv[os.write(tfd, mv):]
        os.fsync(tfd)
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        os.fsync(dfd)
    except BaseException:
        if tfd >= 0:
            os.close(tfd)
        try:
            os.unlink(tmp_name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        raise


def _list_inbox_relpaths_at_fd(inbox_fd: int, inbox_label: Path) -> list[str]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    relpaths: list[str] = []

    def _walk(cur_dfd: int, rel_prefix: str) -> None:
        os.lseek(cur_dfd, 0, os.SEEK_SET)
        with os.scandir(cur_dfd) as it:
            entries = sorted(it, key=lambda e: e.name)
        for ent in entries:
            if ent.name.startswith("."):
                continue
            rel = f"{rel_prefix}/{ent.name}" if rel_prefix else ent.name
            if ent.is_symlink():
                raise ValueError(f"symlink forbidden in inbox: {inbox_label / rel}")
            if ent.is_dir(follow_symlinks=False):
                sfd = os.open(ent.name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_dfd)
                try:
                    _walk(sfd, rel)
                finally:
                    os.close(sfd)
            elif ent.is_file(follow_symlinks=False):
                relpaths.append(rel)

    _walk(inbox_fd, "")
    return sorted(relpaths)


def _read_inbox_file_at_fd(inbox_fd: int, inbox_label: Path, rel_path: str) -> bytes:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    parts = [pt for pt in Path(rel_path).parts if pt not in ("", ".")]
    dfd = os.dup(inbox_fd)
    try:
        for seg in parts[:-1]:
            nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular file forbidden in inbox: {inbox_label / rel_path}")
            chunks, rem = [], st.st_size
            while rem > 0:
                b = os.read(ffd, min(65536, rem))
                if not b:
                    break
                chunks.append(b)
                rem -= len(b)
            return b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)


def _norm_draft_relpath(raw_rel: object) -> str:
    s = str(raw_rel or "").strip().replace("\\", "/").lstrip("./")
    return s[len("inbox/"):] if s.startswith("inbox/") else s


def _has_valid_human_signoff(dobj: dict, expected_sha: str, expected_method: str) -> bool:
    d_sha = str(dobj.get("sha256") or "").strip().lower()
    v_sha = str(dobj.get("verified_sha256") or "").strip().lower()
    if not (_SHA256_FULL_RE.fullmatch(expected_sha) and d_sha == expected_sha and v_sha == expected_sha):
        return False
    if str(dobj.get("method") or "") != expected_method:
        return False
    ocr_s = dobj.get("ocr_summary") if isinstance(dobj.get("ocr_summary"), dict) else None
    if dobj.get("truncated") is True or (ocr_s is not None and ocr_s.get("truncated") is True):
        return False
    if dobj.get("needs_human_review") is True or dobj.get("conflict") is True or dobj.get("review_conflict") is True:
        return False
    st_u = str(dobj.get("status") or "EXTRACTED").strip().upper()
    rv_l = str(dobj.get("review_status") or "").strip().lower()
    if st_u not in ("EXTRACTED", *_TERM_VERIFIED_STATUSES):
        return False
    if rv_l and rv_l not in _TERM_VERIFIED_REV:
        return False
    if st_u not in _TERM_VERIFIED_STATUSES and rv_l not in _TERM_VERIFIED_REV:
        return False
    vis_v = dobj.get("visual_verification") if isinstance(dobj.get("visual_verification"), dict) else {}
    if int(vis_v.get("flagged_for_attention") or 0) > 0 and dobj.get("flags_resolved") is not True:
        return False
    ext_t = dobj.get("extracted_text")
    return isinstance(ext_t, str) and bool(ext_t.strip())


def _had_prior_signoff_or_review(dobj: dict) -> bool:
    st_u = str(dobj.get("status") or "").strip().upper()
    rv_l = str(dobj.get("review_status") or "").strip().lower()
    return bool(
        dobj.get("verified_sha256")
        or st_u in _TERM_VERIFIED_STATUSES
        or rv_l in _TERM_VERIFIED_REV
        or dobj.get("needs_human_review") is not None
    )


def _unlink_draft_pair_at_fd(dfd: int, json_name: str) -> None:
    targets = [json_name]
    if json_name.endswith(".json"):
        targets.append(f"{json_name[:-5]}-verify.html")
    for nm in targets:
        try:
            os.unlink(nm, dir_fd=dfd)
        except FileNotFoundError:
            pass


def extract_inbox(
    patient_dir: Path,
    state_dir: Path | None = None,
    *,
    root_fd: int | None = None,
    state_fd: int | None = None,
    max_pdf_ocr_pages: int = 40,
) -> dict:
    from . import profiles as prof_mod, sync
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    exp_id = (os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino) if root_fd is not None else None
    pdir = sync.patient_root(patient_dir, expected_root_id=exp_id)
    inbox = prof_mod.assert_no_symlinks_in_relpath(pdir, "inbox", expected_root_id=exp_id)
    if state_dir is not None:
        st_in = Path(state_dir)
        if st_in.is_symlink():
            raise ValueError(f"symlink forbidden for state_dir: {st_in}")
        st_root = st_in.resolve()
    else:
        st_root = prof_mod.assert_no_symlinks_in_relpath(pdir, "state", expected_root_id=exp_id)
    if state_fd is not None:
        st_l = os.lstat(st_root)
        st_f = os.fstat(state_fd)
        if (st_l.st_dev, st_l.st_ino) != (st_f.st_dev, st_f.st_ino):
            raise ValueError(f"state directory identity changed before inbox extraction: {st_root}")
        os.fchmod(state_fd, 0o700)
        try:
            os.mkdir("drafts", 0o700, dir_fd=state_fd)
        except FileExistsError:
            pass
        drafts_fd = os.open("drafts", os.O_RDONLY | o_dir | o_nofollow, dir_fd=state_fd)
        os.fchmod(drafts_fd, 0o700)
        drafts = st_root / "drafts"
    else:
        st_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        drafts = prof_mod.assert_no_symlinks_in_relpath(st_root, "drafts")
        drafts.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(drafts.parent, 0o700)
        os.chmod(drafts, 0o700)
        drafts_fd = os.open(str(drafts), os.O_RDONLY | o_dir | o_nofollow)

    try:
        inbox_fd = None
        try:
            if root_fd is not None:
                inbox_fd = os.open("inbox", os.O_RDONLY | o_dir | o_nofollow, dir_fd=root_fd)
            elif inbox.exists() or inbox.is_symlink():
                inbox_fd = os.open(str(inbox), os.O_RDONLY | o_dir | o_nofollow)
        except FileNotFoundError:
            return {"processed": 0, "skipped": 0, "drafts_dir": str(drafts), "items": []}
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f"symlink or non-directory forbidden for inbox: {inbox}") from exc
            raise
        if inbox_fd is None:
            return {"processed": 0, "skipped": 0, "drafts_dir": str(drafts), "items": []}
        try:
            relpaths = _list_inbox_relpaths_at_fd(inbox_fd, inbox)
            if not relpaths:
                return {"processed": 0, "skipped": 0, "drafts_dir": str(drafts), "items": []}

            has_pdf = bool(shutil.which("pdftotext"))
            tess_lang = _probe_tesseract_lang()
            has_ocr = bool(tess_lang)
            rapid_loaded = False
            rapid_engine = None
            processed, skipped, truncated_cnt = 0, 0, 0
            items, warnings = [], []

            existing_by_rel: dict[str, list[tuple[str, dict]]] = {}
            os.lseek(drafts_fd, 0, os.SEEK_SET)
            with os.scandir(drafts_fd) as it_dr:
                dr_entries = sorted(it_dr, key=lambda e: e.name)
            for dent in dr_entries:
                if dent.name.startswith(".") or not dent.name.endswith(".json") or dent.is_symlink() or not dent.is_file(follow_symlinks=False):
                    continue
                try:
                    d_obj = json.loads(_read_reg_file_in_dir_fd(drafts_fd, dent.name).decode("utf-8"))
                except Exception:
                    continue
                if isinstance(d_obj, dict):
                    d_rel = _norm_draft_relpath(d_obj.get("source_relpath"))
                    if d_rel:
                        existing_by_rel.setdefault(d_rel, []).append((dent.name, d_obj))

            for rel in relpaths:
                raw = _read_inbox_file_at_fd(inbox_fd, inbox, rel)
                src_name = Path(rel)
                ext = src_name.suffix.lower()
                sha = hashlib.sha256(raw).hexdigest()
                text = None
                method = None
                row_boxes = []
                layout_meta = {}
                ocr_summary = None
                force_needs_review = False
                vis_bytes = raw
                skip_status = "skipped_missing_tool_or_unsupported"
                skip_reason = f"unsupported_inbox_extension ({ext or 'no_ext'})"

                if ext in TEXT_EXTS:
                    decoded = raw.decode("utf-8", errors="replace")
                    if decoded.strip():
                        text = decoded
                        method = "utf8_text"
                    else:
                        skip_status = "skipped_empty_text_needs_review"
                        skip_reason = "empty_text_file_needs_review (file contains no non-whitespace text)"
                elif ext == ".pdf":
                    if not raw or not raw.lstrip().startswith(b"%PDF-"):
                        skip_status = "skipped_empty_text_needs_review"
                        skip_reason = "empty_or_invalid_pdf_needs_review"
                    elif has_pdf:
                        out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw, check=False, capture_output=True, timeout=60)
                        if out.returncode != 0:
                            skip_reason = "pdftotext_extraction_failed"
                        else:
                            pdf_txt = out.stdout.decode("utf-8", errors="replace")
                            if pdf_txt.strip():
                                text = pdf_txt
                                method = "pdftotext"
                            else:
                                if not rapid_loaded:
                                    rapid_engine = _load_rapidocr()
                                    rapid_loaded = True
                                text, method, ocr_summary, vis_bytes, row_boxes, skip_status, skip_reason = _ocr_scanned_pdf_bytes(
                                    raw, rapid_engine=rapid_engine, tess_lang=tess_lang, max_pages=max_pdf_ocr_pages
                                )
                                if text is not None:
                                    force_needs_review = True
                    else:
                        if b"/Font" in raw:
                            skip_reason = "missing_pdf_backend (install poppler-utils for pdftotext; extracts embedded text layers only)"
                        else:
                            if not rapid_loaded:
                                rapid_engine = _load_rapidocr()
                                rapid_loaded = True
                            text, method, ocr_summary, vis_bytes, row_boxes, skip_status, skip_reason = _ocr_scanned_pdf_bytes(
                                raw, rapid_engine=rapid_engine, tess_lang=tess_lang, max_pages=max_pdf_ocr_pages
                            )
                            if text is not None:
                                force_needs_review = True
                elif ext in IMAGE_EXTS:
                    if not rapid_loaded:
                        rapid_engine = _load_rapidocr()
                        rapid_loaded = True
                    if rapid_engine is not None:
                        try:
                            text, row_boxes, layout_meta = _rapidocr_table_lines_with_boxes(rapid_engine, raw)
                            vis_bytes = layout_meta.pop("clean_bytes", raw)
                            method = "rapidocr_opencv_column_aware"
                        except Exception:
                            text, row_boxes = None, []
                    if (text is None or not text.strip()) and has_ocr:
                        t_txt, t_boxes, layout_meta = _tesseract_ocr_with_boxes(raw, lang=tess_lang or "chi_sim+eng")
                        if t_txt is not None:
                            text = t_txt
                            row_boxes = t_boxes
                            vis_bytes = layout_meta.pop("clean_bytes", raw)
                            method = "tesseract_opencv_chi_sim_eng"
                    if text is None:
                        skip_reason = (
                            "missing_image_ocr_backend (install rapidocr-onnxruntime or tesseract-ocr + tesseract-ocr-chi-sim)"
                            if (rapid_engine is None and not has_ocr)
                            else "image_ocr_extraction_failed"
                        )
                    elif not text.strip():
                        text = None
                        skip_status = "skipped_empty_text_needs_review"
                        skip_reason = "image_ocr_empty_text_needs_review (no readable text detected in image)"

                raw = b""
                prior_list = existing_by_rel.get(rel, [])
                if text is None:
                    vis_bytes = b""
                    for old_nm, old_obj in prior_list:
                        if str(old_obj.get("sha256") or "").strip().lower() != sha:
                            _unlink_draft_pair_at_fd(drafts_fd, old_nm)
                    skipped += 1
                    items.append({"file": rel, "sha256": sha[:16], "status": skip_status, "reason": skip_reason})
                    continue

                out_name = f"{sha[:16]}-{src_name.stem}.json"
                out_path = drafts / out_name
                is_truncated = bool(ocr_summary and ocr_summary.get("truncated") is True)
                preserved_obj = next(
                    (
                        old_obj for _, old_obj in prior_list
                        if not is_truncated and _has_valid_human_signoff(old_obj, sha, method or "")
                    ),
                    None,
                )
                sha_changed_from_signed = any(
                    str(old_obj.get("sha256") or "").strip().lower() != sha and _had_prior_signoff_or_review(old_obj)
                    for _, old_obj in prior_list
                )
                for old_nm, _ in prior_list:
                    if old_nm != out_name:
                        _unlink_draft_pair_at_fd(drafts_fd, old_nm)

                cands = extract_candidate_lab_rows(text)
                doc_cls = classify_and_extract_clinical_doc(text)
                verify_info = None
                if (ext in IMAGE_EXTS or force_needs_review) and row_boxes and vis_bytes:
                    verify_html = drafts / f"{sha[:16]}-{src_name.stem}-verify.html"
                    verify_info = build_visual_verification_html(
                        vis_bytes, row_boxes, verify_html, source_relpath=rel, dir_fd=drafts_fd
                    )
                vis_bytes = b""
                payload = {
                    "source_relpath": rel,
                    "sha256": sha,
                    "method": method,
                    "document_classification": doc_cls,
                    "layout_preprocessing": layout_meta if ext in IMAGE_EXTS else None,
                    "candidate_lab_rows_count": len(cands),
                    "candidate_lab_rows": cands,
                    "visual_verification": verify_info,
                    "review_required": "Verify patient identity, sampling timestamps, specimen, units and reference ranges against original before writing to records/.",
                    "extracted_text": text,
                }
                if ocr_summary is not None:
                    payload["ocr_summary"] = ocr_summary
                    payload["truncated"] = bool(ocr_summary["truncated"])
                    payload["total_pages"] = int(ocr_summary["total_pages"])
                    payload["rendered_pages"] = int(ocr_summary["rendered_pages"])
                    payload["unprocessed_pages"] = int(ocr_summary["unprocessed_pages"])

                trunc_reason = ""
                if is_truncated and ocr_summary is not None:
                    trunc_reason = (
                        f"scanned_pdf_truncated: rendered {ocr_summary['rendered_pages']}/{ocr_summary['total_pages']} pages "
                        f"({ocr_summary['unprocessed_pages']} unprocessed page(s) skipped at max_pages={ocr_summary['max_pages_cap']})"
                    )
                    payload["status"] = "NEEDS_HUMAN_REVIEW"
                    payload["review_status"] = "needs_human_review"
                    payload["needs_human_review"] = True
                    payload["truncation_warning"] = trunc_reason
                elif preserved_obj is not None:
                    old_st = str(preserved_obj.get("status") or "").strip()
                    old_rv = str(preserved_obj.get("review_status") or "").strip()
                    payload["status"] = old_st if old_st.upper() in _TERM_VERIFIED_STATUSES else "VERIFIED_BY_HUMAN"
                    payload["review_status"] = old_rv if old_rv.lower() in _TERM_VERIFIED_REV else "verified_by_human"
                    payload["needs_human_review"] = False
                    payload["verified_sha256"] = sha
                    if "flags_resolved" in preserved_obj:
                        payload["flags_resolved"] = bool(preserved_obj["flags_resolved"])
                    if isinstance(preserved_obj.get("extracted_text"), str) and preserved_obj["extracted_text"].strip():
                        payload["extracted_text"] = preserved_obj["extracted_text"]
                    if isinstance(preserved_obj.get("candidate_lab_rows"), list):
                        payload["candidate_lab_rows"] = preserved_obj["candidate_lab_rows"]
                        payload["candidate_lab_rows_count"] = len(preserved_obj["candidate_lab_rows"])
                    for k_ex, v_ex in preserved_obj.items():
                        if k_ex not in payload:
                            payload[k_ex] = v_ex
                elif force_needs_review or sha_changed_from_signed:
                    payload["status"] = "NEEDS_HUMAN_REVIEW"
                    payload["review_status"] = "needs_human_review"
                    payload["needs_human_review"] = True

                _write_file_in_dir_fd(drafts_fd, out_name, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"), mode=0o600)
                item_rec = {"file": rel, "sha256": sha[:16], "method": method, "draft": str(out_path)}
                if is_truncated and ocr_summary is not None:
                    skipped += 1
                    truncated_cnt += 1
                    item_rec["status"] = "truncated_needs_human_review"
                    item_rec["needs_human_review"] = True
                    item_rec["truncated"] = True
                    item_rec["total_pages"] = ocr_summary["total_pages"]
                    item_rec["rendered_pages"] = ocr_summary["rendered_pages"]
                    item_rec["unprocessed_pages"] = ocr_summary["unprocessed_pages"]
                    item_rec["ocr_pages"] = ocr_summary["rendered_pages"]
                    item_rec["mean_confidence"] = ocr_summary["mean_confidence"]
                    item_rec["reason"] = trunc_reason
                    warnings.append({
                        "file": rel,
                        "reason": trunc_reason,
                        "total_pages": ocr_summary["total_pages"],
                        "rendered_pages": ocr_summary["rendered_pages"],
                        "unprocessed_pages": ocr_summary["unprocessed_pages"],
                    })
                else:
                    processed += 1
                    if preserved_obj is not None:
                        item_rec["status"] = "verified_by_human"
                        item_rec["needs_human_review"] = False
                        item_rec["verified_by_human"] = True
                    elif force_needs_review or sha_changed_from_signed:
                        item_rec["status"] = "needs_human_review"
                        item_rec["needs_human_review"] = True
                    if ocr_summary is not None:
                        item_rec["ocr_pages"] = ocr_summary["pages_rendered"]
                        item_rec["mean_confidence"] = ocr_summary["mean_confidence"]
                items.append(item_rec)
            return {
                "processed": processed,
                "skipped": skipped,
                "truncated": truncated_cnt,
                "warnings": warnings,
                "drafts_dir": str(drafts),
                "items": items,
            }
        finally:
            os.close(inbox_fd)
    finally:
        os.close(drafts_fd)
