"""Executable Six-Principles Engineering & Clinical Reconciliation Suite (`medcare-reconcile-chain.v1`):
  check1 (账理相符): Biochemical endogenous identities (TBIL=DBIL+IBIL, TP=ALB+GLB, A/G, WBC=5-diff), 3D segment sum, & drain water-balance conservation
  check2 (账构相符): Pure VM-Core zero-GPU isolation, Zero-PHI repo hygiene, & GPU Worker Zero-Silent-Fallback gate
  check3 (账码相符): 100% MCP tool registry parity & review receipt denominator closure
  check4 (账署相符): Git HEAD <-> Installed Runtime <-> Remote GPU Worker SHA-256 <-> SOUL contract parity
  check5 (账实相符): Formula vs hospital-printed lab values & cross-modality (CT vs MR) 3D organ ratio parity
  check6 (账表相符): Cryptographic SHA-256 manifest verification across all deliverable HTML reports (zero 'working-tree' or stale commit)
"""
import datetime, errno, hashlib, json, os, re, sqlite3, stat, subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path
from . import clinical, evidence, plugin_loader, probe, sync, viewer
from .viewer import ENGINE_ROOT

MANIFEST_SCHEMA = "medcare-reconcile-chain.v1"
_MANIFEST_TAG_RE = re.compile(
    r'<script\s+type="application/json"\s+id="medcare-reconcile-manifest">\s*([\s\S]*?)\s*</script>\r?\n?',
    re.IGNORECASE,
)
_META_TRACK_FWD_RE = re.compile(
    r'<meta\b[^>]*\bname\s*=\s*["\']medcare-track["\'][^>]*\bcontent\s*=\s*["\']([^"\']+)["\'][^>]*>',
    re.IGNORECASE,
)
_META_TRACK_REV_RE = re.compile(
    r'<meta\b[^>]*\bcontent\s*=\s*["\']([^"\']+)["\'][^>]*\bname\s*=\s*["\']medcare-track["\'][^>]*>',
    re.IGNORECASE,
)
_LAN_IP_RE = re.compile(r"(?<!\d)(?:172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})(?!\d)")


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _read_bytes_cli(path: Path) -> bytes:
    from . import site_config
    raw = site_config.read_service_file(path, allow_privilege_escalation=True, interactive_sudo=False)
    if raw is None:
        raise FileNotFoundError(path)
    return raw


def engine_git_head() -> str:
    try:
        return subprocess.check_output(["git", "-C", str(ENGINE_ROOT), "rev-parse", "HEAD"], timeout=5).decode().strip()
    except Exception:
        return "unknown"


def compute_manifest_hash(payload: dict) -> str:
    clean = {k: v for k, v in payload.items() if k != "manifest_sha256"}
    canon = json.dumps(clean, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(canon)


def compute_records_sha256(files: dict) -> str:
    return _sha256_bytes(json.dumps(files, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _strip_manifest_block(txt: str) -> str:
    return _MANIFEST_TAG_RE.sub("", txt)


def _parse_decimal_strict(raw: str | int | float) -> Decimal | None:
    s = str(raw).strip() if raw is not None else ""
    if not s or not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _extract_source_decimal(raw_recorded: str, fallback_val: float) -> Decimal:
    m = re.search(r"[-+]?\d+(?:\.\d+)?", raw_recorded or "")
    if m:
        d = _parse_decimal_strict(m.group(0))
        if d is not None:
            return d
    return Decimal(str(fallback_val))


def _read_rel_nofollow_from_fd(dir_fd: int, rel_name: str, *, max_bytes: int = 16_000_000) -> bytes | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        ffd = os.open(rel_name, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden in state directory: {rel_name}") from exc
        raise
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular file forbidden in state directory: {rel_name}")
        if st.st_size > max_bytes:
            raise ValueError(f"state file exceeds size cap: {rel_name}")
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


def _read_catalog_bytes_pinned(
    *,
    state_dir: str | Path | None = None,
    state_fd: int | None = None,
    catalog_bytes: bytes | None = None,
) -> tuple[bytes | None, str | None]:
    if catalog_bytes is not None:
        return catalog_bytes, None
    if state_fd is not None:
        try:
            return _read_rel_nofollow_from_fd(state_fd, "catalog.json"), None
        except Exception as exc:
            return None, f"state/catalog.json read failed on pinned state_fd: {exc}"
    if state_dir:
        from . import packs
        st_p = Path(state_dir)
        try:
            sfd = packs._open_dir_fd_strict_nofollow(st_p, create=False)
        except FileNotFoundError:
            return None, None
        except PermissionError:
            try:
                return _read_bytes_cli(st_p / "catalog.json"), None
            except FileNotFoundError:
                return None, None
            except Exception as exc:
                return None, f"state/catalog.json service read failed: {exc}"
        except Exception as exc:
            return None, f"state_dir isolation check failed ({st_p}): {exc}"
        try:
            return _read_rel_nofollow_from_fd(sfd, "catalog.json"), None
        except Exception as exc:
            return None, f"state/catalog.json read failed: {exc}"
        finally:
            os.close(sfd)
    return None, None


_PHYS_MEAS_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)\s*(mm|cm|mL|ml|cm3|HU)\b(?!\s*/\s*(?:min|kg|h|d|L))")


def build_ground_truth_ledger(
    files: dict,
    commit: str,
    age: float | None = None,
    sex: str = "",
    state_dir: str | Path | None = None,
    *,
    state_fd: int | None = None,
    catalog_bytes: bytes | None = None,
) -> dict:
    """Build an authoritative claim-verification ledger from published patient files & pinned DICOM state."""
    from . import periop

    metrics: dict[str, dict] = {}
    labs_by_canon: dict[str, list[dict]] = {}
    rows = clinical.load_all_labs(files)
    for r in rows:
        c = r["canonical"]
        if not c or r["value"] is None:
            continue
        dec = _extract_source_decimal(r["result_as_recorded"], float(r["value"]))
        rec = dict(
            kind="source",
            max_tol="0",
            value=float(r["value"]),
            decimal=str(dec),
            raw_as_recorded=r["result_as_recorded"],
            unit=(r["unit"] or "").strip(),
            ref_range=(r["ref_range"] or "").strip(),
            flag=r["flag"] or "",
            comparator=r["comparator"] or "",
            source=r["record"],
            review=r["review"],
            date=r["date"],
            sample_time=r["sample_time"],
            canonical=c,
            test=(r.get("test") or "").strip(),
        )
        labs_by_canon.setdefault(c, []).append(rec)
        metrics[f"lab_row:{r['record']}"] = rec
        dkey = f"lab:{c}:{r['date']}"
        prev_d = metrics.get(dkey)
        variants = list(prev_d.get("variants", [prev_d])) if prev_d else []
        variants.append(rec)
        metrics[dkey] = dict(rec, variants=variants)
        if r["sample_time"]:
            dt_key_claim = f"lab:{c}:{r['date']}:{r['sample_time']}"
            prev_dt = metrics.get(dt_key_claim)
            dt_vars = list(prev_dt.get("variants", [prev_dt])) if prev_dt else []
            dt_vars.append(rec)
            metrics[dt_key_claim] = dict(rec, variants=dt_vars)
        lat_key = f"lab_latest:{c}"
        prev_lat = metrics.get(lat_key)
        if prev_lat and (prev_lat.get("date"), prev_lat.get("sample_time")) == (r["date"], r["sample_time"]):
            lat_vars = list(prev_lat.get("variants", [prev_lat])) + [rec]
            metrics[lat_key] = dict(rec, variants=lat_vars)
        else:
            metrics[lat_key] = dict(rec, variants=[rec])
        pk = f"lab_peak:{c}"
        if pk not in metrics or dec > Decimal(metrics[pk]["decimal"]):
            metrics[pk] = dict(rec, variants=[rec])
        elif dec == Decimal(metrics[pk]["decimal"]):
            pk_vars = list(metrics[pk].get("variants", [metrics[pk]])) + [rec]
            metrics[pk] = dict(rec, variants=pk_vars)
        if r["harmonized_value"] is not None:
            hv = round(float(r["harmonized_value"]), 4)
            hrec = dict(
                kind="derived",
                max_tol="0.05",
                value=hv,
                decimal=str(Decimal(str(hv))),
                unit=(r["harmonized_unit"] or "").strip(),
                source=r["record"],
                date=r["date"],
                sample_time=r["sample_time"],
                canonical=c,
                test=(r.get("test") or "").strip(),
            )
            hd_key = f"derived:lab_harmonized:{c}:{r['date']}"
            prev_hd = metrics.get(hd_key)
            hd_vars = list(prev_hd.get("variants", [prev_hd])) if prev_hd else []
            hd_vars.append(hrec)
            metrics[hd_key] = dict(hrec, variants=hd_vars)
            metrics[f"derived:lab_harmonized_latest:{c}"] = dict(hrec, variants=[hrec])

    metrics["derived:labs_total_rows"] = dict(
        kind="derived", max_tol="0", value=float(len(rows)), decimal=str(len(rows)), unit="", source="clinical.labs_overview"
    )
    if "lab_peak:tbil" in metrics and "lab_latest:tbil" in metrics:
        tbil_pk = max(metrics["lab_peak:tbil"]["value"], 1.0)
        tbil_cur = metrics["lab_latest:tbil"]["value"]
        pct_int = min(100, int(round((tbil_cur / tbil_pk) * 100)))
        metrics["derived:tbil_pct_of_peak"] = dict(
            kind="derived", max_tol="0.5", value=float(pct_int), decimal=str(pct_int), unit="%", source="family.tbil_pct_of_peak"
        )

    cov = clinical.clinical_overview(files, commit, age=age, sex=sex)
    prc = periop.perioperative_risk_card(files, commit, age=age, sex=sex)
    renal = cov["calculators"].get("renal_and_dosing") or {}
    if renal.get("ckd_epi_2021_egfr_ml_min_173m2") is not None:
        ev = renal["ckd_epi_2021_egfr_ml_min_173m2"]
        metrics["score:egfr"] = dict(
            kind="derived", max_tol="0.05", value=float(ev), decimal=str(Decimal(str(ev))),
            unit="mL/min/1.73m²", source="clinical_overview.ckd_epi_2021",
        )
    albi = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
    if albi.get("albi_score") is not None:
        av = albi["albi_score"]
        metrics["score:albi"] = dict(
            kind="derived", max_tol="0.05", value=float(av), decimal=str(Decimal(str(av))),
            unit="", source="clinical_overview.albi",
        )
    ni = cov["calculators"].get("nutrition_and_inflammation") or {}
    imm = ni.get("latest") or ((ni.get("trajectory") or [{}])[-1])
    pni_val = imm.get("pni_onodera") if imm.get("pni_onodera") is not None else imm.get("pni")
    if pni_val is not None:
        metrics["score:pni"] = dict(
            kind="derived", max_tol="0.05", value=float(pni_val), decimal=str(Decimal(str(pni_val))),
            unit="", source="clinical_overview.pni_onodera",
        )
    for skey, raw_sv, ssrc in (
        ("score:nrs2002", prc.get("nrs2002_and_espen_nutrition", {}).get("nrs2002_score"), "perioperative_risk_card.nrs2002"),
        ("score:caprini", prc.get("caprini_vte_risk", {}).get("score"), "perioperative_risk_card.caprini"),
        ("score:ariscat", prc.get("ariscat_pulmonary_risk", {}).get("score"), "perioperative_risk_card.ariscat"),
        ("score:rcri", prc.get("rcri_cardiac_risk", {}).get("score"), "perioperative_risk_card.rcri"),
    ):
        if raw_sv is not None:
            dec_s = str(int(raw_sv)) if float(raw_sv).is_integer() else str(Decimal(str(raw_sv)))
            metrics[skey] = dict(kind="derived", max_tol="0", value=float(raw_sv), decimal=dec_s, unit="", source=ssrc)

    file_lines = {fp: len(content.splitlines()) for fp, content in files.items()}
    imaging_measurements: set[tuple[Decimal, str]] = set()
    for fp, content in files.items():
        for m_pm in _PHYS_MEAS_RE.finditer(content):
            d_pm = _parse_decimal_strict(m_pm.group(1))
            if d_pm is not None:
                u_pm = m_pm.group(2)
                u_norm = "ml" if u_pm.lower() == "ml" else (u_pm.upper() if u_pm.upper() == "HU" else u_pm.lower())
                imaging_measurements.add((d_pm.normalize(), u_norm))

    dicom_series: dict[str, int] = {}
    dicom_series_meta: dict[str, dict] = {}
    cat_raw, catalog_error = _read_catalog_bytes_pinned(
        state_dir=state_dir, state_fd=state_fd, catalog_bytes=catalog_bytes
    )
    if cat_raw is not None and catalog_error is None:
        try:
            cat = json.loads(cat_raw.decode("utf-8"))
            raw_cat = cat.get("catalog") or cat.get("series") or []
            cat_items = list(raw_cat.values()) if isinstance(raw_cat, dict) else list(raw_cat)
            for s in cat_items:
                if not isinstance(s, dict):
                    continue
                fc = int(s.get("frames", 0))
                sid = str(s.get("series", ""))
                meta_entry = {
                    "series": sid,
                    "frames": fc,
                    "study_date": str(s.get("study_date", "")),
                    "series_number": str(s.get("series_number", "")),
                    "modality": str(s.get("modality", "")),
                    "slice_thickness_mm": s.get("slice_thickness_mm"),
                    "spacing_review": bool(s.get("spacing_review", False)),
                }
                if s.get("slice_thickness_mm") is not None:
                    d_th = _parse_decimal_strict(s["slice_thickness_mm"])
                    if d_th is not None:
                        imaging_measurements.add((d_th.normalize(), "mm"))
                if sid:
                    dicom_series[sid] = max(dicom_series.get(sid, 0), fc)
                    dicom_series_meta[sid] = meta_entry
                k2 = f"{s.get('study_date','')}:{s.get('series_number','')}"
                dicom_series[k2] = max(dicom_series.get(k2, 0), fc)
                dicom_series_meta.setdefault(k2, meta_entry)
        except Exception as exc:
            catalog_error = f"state/catalog.json malformed JSON: {exc}"

    return dict(
        metrics=metrics,
        labs_by_canon=labs_by_canon,
        file_lines=file_lines,
        dicom_series=dicom_series,
        dicom_series_meta=dicom_series_meta,
        imaging_measurements=imaging_measurements,
        catalog_error=catalog_error,
    )


_TAG_ATTR_RE = re.compile(r"<[a-zA-Z0-9]+\b[^>]*\bdata-mc-(?:claim|src|slice|lab-val)\s*=\s*['\"][^>]*>", re.IGNORECASE)
_KV_RE = re.compile(r"\b(data-mc-[a-z0-9_-]+)\s*=\s*['\"]([^'\"]*)['\"]", re.IGNORECASE)
_STRICT_TBL_RE = re.compile(r"<table\b[^>]*\bdata-mc-lab-table\s*=\s*['\"]strict['\"][^>]*>([\s\S]*?)</table>", re.IGNORECASE)
_TR_RE = re.compile(r"<tr\b[^>]*>([\s\S]*?)</tr>", re.IGNORECASE)
_TD_RE = re.compile(r"<td\b([^>]*)>([\s\S]*?)</td>", re.IGNORECASE)
_ASCII_NUM_RE = re.compile(r"[-+]?[0-9]+(?:\.[0-9]+)?")


_UNIT_SKIP_LOWER = frozenset({
    "—", "-", "未测", "未复测", "u/l", "μmol/l", "umol/l", "mmol/l", "g/l", "mg/l", "mg/dl", "g/dl",
    "ng/ml", "pg/ml", "iu/ml", "u/ml", "%", "s", "mmhg", "mm hg", "cm h2o", "mm h2o", "mg/l feu", "ng/ml feu",
    "10^9/l", "10⁹/l", "10^12/l", "10¹²/l",
    "ml/min/1.73m²", "ml/min/1.73m2", "ml/min", "g/l / u/l", "g/l / 10⁹/l", "— / mg/l", "u/ml / %", "比值",
})
_UNIT_TOKEN_RE = re.compile(
    r"^(μmol/L|umol/L|mmol/L|mg/dL|g/dL|g/L|mg/L|ng/mL|pg/mL|IU/mL|U/mL|U/L|10\^9/L|10⁹/L|10\^12/L|10¹²/L|mL/min/1\.73m²|mL/min/1\.73m2|mL/min|mmHg|%|s|比值)$",
    re.IGNORECASE,
)
_INLINE_REF_RE = re.compile(
    r"(?:[\[(（]\s*(?:ref(?:erence)?|参考(?:范围|区间)?)?\s*[:：]?\s*"
    r"((?:<=|≤|<|＜|>=|≥|>|＞)\s*[-+]?\d+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?\s*(?:–|—|-|~|～|至)\s*[-+]?\d+(?:\.\d+)?)"
    r"\s*[\])）])",
    re.IGNORECASE,
)


def _extract_vis_flag_safe(s: str) -> str:
    if "↑" in s:
        return "↑"
    if "↓" in s:
        return "↓"
    if re.search(r"(?<![A-Za-z/])H(?![A-Za-z/])", s):
        return "↑"
    if re.search(r"(?<![A-Za-z/])L(?![A-Za-z/])", s):
        return "↓"
    if any(k in s for k in ("阳性", "弱阳性")) and "阴性" not in s:
        return "pos"
    return ""


def _norm_ref_str(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).replace("–", "-").replace("—", "-").replace("～", "~").replace("＜", "<").replace("＞", ">")


def _extract_explicit_report_role(html_txt: str) -> tuple[str | None, str | None]:
    vals = {
        v.strip().lower()
        for v in (_META_TRACK_FWD_RE.findall(html_txt) + _META_TRACK_REV_RE.findall(html_txt))
        if v and v.strip()
    }
    if not vals:
        return None, None
    if len(vals) > 1:
        return None, f"conflicting multiple medcare-track role declarations: {sorted(vals)}"
    only = next(iter(vals))
    if only not in ("clinician_mdt", "family_guide"):
        return None, f"unsupported medcare-track role {only!r}"
    return only, None


_SCORE_ALIASES = {
    "score:egfr": ("估算肾小球滤过率", "肾小球滤过率", "egfr", "gfr"),
    "score:albi": ("albi",),
    "score:pni": ("onodera pni", "pni"),
    "score:nrs2002": ("nrs-2002", "nrs2002"),
    "score:caprini": ("caprini",),
    "score:ariscat": ("ariscat",),
    "score:rcri": ("rcri",),
}


def _norm_sup(s: str) -> str:
    return (s or "").replace("⁺", "+").replace("⁻", "-")


def _build_prose_claim_regex() -> tuple[re.Pattern, dict[str, str]]:
    label_to_key: dict[str, str] = {}
    ambiguous_short = {"磷", "钙", "镁", "氯", "钠", "钾", "p", "k", "ca", "mg", "na", "cl", "dd"}
    for canon, names in clinical.ALIASES.items():
        for nm in (canon, *names):
            s = nm.strip()
            if not s or s.lower() in ambiguous_short:
                continue
            if re.fullmatch(r"[A-Za-z0-9_+\-]+", s) and len(s) < 2:
                continue
            label_to_key[s.lower()] = f"lab:{canon}"
    for sk, snames in _SCORE_ALIASES.items():
        if sk == "score:pni":
            label_to_key["onodera pni"] = sk
            continue
        if sk == "score:egfr":
            for sn in ("估算肾小球滤过率", "肾小球滤过率", "egfr"):
                label_to_key[sn] = sk
            continue
        for sn in snames:
            label_to_key[sn.lower()] = sk
    sorted_labels = sorted(label_to_key.keys(), key=len, reverse=True)
    parts = []
    for lbl in sorted_labels:
        esc = re.escape(lbl)
        if re.fullmatch(r"[a-z0-9_+\- /]+", lbl):
            parts.append(rf"(?<![A-Za-z0-9_+-]){esc}(?![A-Za-z0-9_+-])")
        else:
            parts.append(esc)
    pat = re.compile(
        r"(?P<label>" + "|".join(parts) + r")"
        r"(?:\s*[（(][^)）]{1,16}[)）])?"
        r"\s*(?P<conn>为|是|达|当前(?:为)?|最新(?:为)?|峰值(?:为)?|实算(?:为)?|=|:|：|\bis\b|\bof\b|\bat\b|\s+)?"
        r"\s*(?P<cmp>≈|~|>=|<=|≥|≤|>|＞|<|＜)?\s*(?P<num>[-+]?\d+(?:\.\d+)?)"
        r"(?:\s*(?P<flag>[↑↓]))?"
        r"(?:\s*(?P<unit>(?:mg|ng|ug|μg|µg)/(?:mL|dL|L)\s+FEU|mL/min/1\.73m²|mL/min/1\.73m2|mL/min|"
        r"mm\s+Hg|mmHg|(?:cm|mm)\s+H(?:2|₂)O|kPa|μmol/L|umol/L|mmol/L|mg/dL|g/dL|g/L|mg/L|ng/mL|pg/mL|"
        r"IU/mL|U/mL|U/L|10\^9/L|10⁹/L|10\^12/L|10¹²/L|%|s|比值))?",
        re.IGNORECASE,
    )
    return pat, label_to_key


def _build_all_claim_label_regex() -> tuple[re.Pattern, dict[str, str]]:
    label_to_key: dict[str, str] = {}
    for canon, names in clinical.ALIASES.items():
        for nm in (canon, *names):
            s = _norm_sup(nm.strip())
            if s:
                label_to_key[s.lower()] = f"lab:{canon}"
    for sk, snames in _SCORE_ALIASES.items():
        for sn in snames:
            label_to_key[sn.lower()] = sk
    sorted_labels = sorted(label_to_key.keys(), key=len, reverse=True)
    parts = []
    for lbl in sorted_labels:
        esc = re.escape(lbl)
        if re.fullmatch(r"[a-z0-9_+\- /#]+", lbl):
            parts.append(rf"(?<![A-Za-z0-9_+-]){esc}(?![A-Za-z0-9_+-])")
        else:
            parts.append(esc)
    return re.compile(r"(?P<label>" + "|".join(parts) + r")", re.IGNORECASE), label_to_key


_PROSE_CLAIM_RE, _PROSE_LABEL_MAP = _build_prose_claim_regex()
_ALL_CLAIM_LABEL_RE, _ALL_CLAIM_LABEL_MAP = _build_all_claim_label_regex()
_PRE_LABEL_GROUP_JOIN_RE = re.compile(
    r"^(?:\s*[/\\|、&+·]\s*|\s*[()（）\[\]【】]\s*|\s*(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s*)$",
    re.IGNORECASE,
)
_POST_LABEL_GROUP_JOIN_RE = re.compile(
    r"^(?:\s*[/\\|、&+·,，]\s*|\s*[()（）\[\]【】]\s*|\s*(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s*|\s+)$",
    re.IGNORECASE,
)
_NEXT_PRE_TAIL_RE = re.compile(
    r"^\s*(?:[（(][^)）]{1,16}[)）]\s*)?"
    r"(?:为|是|达|当前(?:为)?|最新(?:为)?|峰值(?:为)?|实算(?:为)?|=|:|：|\bis\b|\bof\b|\bat\b)?\s*"
    r"(?:[≈~>=<≥≤＞＜]+\s*)?$",
    re.IGNORECASE,
)
_ZH_ITEM_FIELD_NOUN = (
    r"(?:(?:(?:检验|检查|化验|检测|测定|实验室|生化|临床|血常规|凝血|免疫|所属|对应|目标|实测|复核|复查|原单|报告|本项|该项)\s*)+"
    r"(?:项目|指标|科目|标注|标签|分析物|检测物|被测物|测定项|检验项|检查项|化验项|评分项|评分|名称|名|全称|简称|代码|代号|编码)"
    r"(?:\s*(?:名称|名|全称|简称|代码|代号|编码))?"
    r"|(?:项目|指标|科目|标注|标签|分析物|检测物|被测物|测定项|检验项|检查项|化验项|评分项)"
    r"(?:\s*(?:名称|名|全称|简称|代码|代号|编码)))"
)
_EN_ITEM_FIELD_NOUN = (
    r"(?<![A-Za-z0-9_])(?:"
    r"(?:(?:lab(?:oratory)?|clinical|target|source|bound|corresponding|measured|reported|assay)\s+)*"
    r"(?:analyte|biomarker|assay)(?:\s+(?:name|label|code|id|title|symbol|abbr(?:eviation)?))?s?|"
    r"(?:(?:lab(?:oratory)?|clinical|target|source|bound|corresponding|measured|reported|assay)\s+)+"
    r"(?:test|item|metric|parameter|indicator|marker|label)(?:\s+(?:name|label|code|id|title|symbol|abbr(?:eviation)?))?s?|"
    r"(?:test|item|metric|parameter|indicator|marker|label)\s+(?:name|label|code|title|symbol|abbr(?:eviation)?)s?"
    r")(?![A-Za-z0-9_])"
)
_ANY_ITEM_FIELD_NOUN = (
    rf"(?:{_ZH_ITEM_FIELD_NOUN}|{_EN_ITEM_FIELD_NOUN}"
    r"|(?:项目|指标|科目|标注|标签)"
    r"|(?<![A-Za-z0-9_])(?:test|item|metric|parameter|label)s?(?![A-Za-z0-9_]))"
)
_STRONG_ITEM_FIELD_CUE_RE = re.compile(
    rf"(?:{_ZH_ITEM_FIELD_NOUN}|{_EN_ITEM_FIELD_NOUN})\s*(?:[:：=＝]|为|是|系|指|即|\bis\b)\s*"
    r"|(?:项目|科目|标注|标签)\s*(?:[:：=＝]|为|是|系)\s*"
    r"|(?<![A-Za-z0-9_])(?:test|item|analyte|parameter|label)s?\s*[:=＝]\s*",
    re.IGNORECASE,
)
_BROAD_ITEM_FIELD_CUE_RE = re.compile(
    rf"(?:{_ZH_ITEM_FIELD_NOUN}|{_EN_ITEM_FIELD_NOUN})\s*(?:(?:[:：=＝]|为|是|系|指|即|\bis\b)\s*)?"
    rf"|(?:(?:项目|指标|科目|标注|标签)|(?<![A-Za-z0-9_])(?:test|item|metric|parameter|label)s?(?![A-Za-z0-9_]))\s*(?:[:：=＝]|为|是|系|指|即|\bis\b)\s*"
    r"|(?:^|[,，;；:：|\-—（(\[【〔])\s*(?:即|系|实为|对应|属)\s*[:：=＝]?\s*",
    re.IGNORECASE,
)
_DIRECT_POST_GAP_RE = re.compile(
    r"^\s*(?:[（(\[【〔]\s*)?(?:[:：=＝\-—·/、]\s*)?"
    rf"(?:{_ANY_ITEM_FIELD_NOUN}\s*(?:[:：=＝]|为|是|系|指|即|\bis\b)?\s*)?$",
    re.IGNORECASE,
)
_EXPLICIT_POST_CUE_RE = re.compile(
    r"^(?:\s*[（(\[【〔][^()（）\[\]【】〔〕]*[)）\]】〕])*\s*[,，;；。:：|\-—]+\s*"
    r"(?:[（(\[【〔]\s*)?"
    rf"(?:{_ANY_ITEM_FIELD_NOUN}\s*(?:[:：=＝]|为|是|系|指|即|\bis\b)|(?:即|系|实为|对应|为|是|属))\s*$",
    re.IGNORECASE,
)


def _collect_trailing_label_group(norm_txt: str, matches: list[re.Match]) -> list[re.Match]:
    if not matches:
        return []
    grp = [matches[-1]]
    for idx in range(len(matches) - 2, -1, -1):
        gap = norm_txt[matches[idx].end():grp[-1].start()]
        before_idx = norm_txt[:matches[idx].start()]
        in_open_par = sum(before_idx.count(c) for c in "(（[【") > sum(before_idx.count(c) for c in ")）]】")
        if _PRE_LABEL_GROUP_JOIN_RE.match(gap) or (in_open_par and re.match(r"^\s*[,，]\s*$", gap)):
            grp.append(matches[idx])
        else:
            break
    grp.reverse()
    return grp


def _collect_forward_label_group(norm_txt: str, matches: list[re.Match], start_idx: int = 0) -> list[re.Match]:
    if start_idx >= len(matches):
        return []
    grp = [matches[start_idx]]
    for mi in matches[start_idx + 1:]:
        igap = norm_txt[grp[-1].end():mi.start()]
        before_mi = norm_txt[:mi.start()]
        in_open_p = sum(before_mi.count(c) for c in "(（[【") > sum(before_mi.count(c) for c in ")）]】")
        igap_after_close = re.sub(r"^[\s)）\]】]+", "", igap)
        if (
            _POST_LABEL_GROUP_JOIN_RE.match(igap)
            or (in_open_p and re.match(r"^\s*[,，;；:：]\s*$", igap))
            or (igap_after_close and _EXPLICIT_POST_CUE_RE.match(igap_after_close))
        ):
            grp.append(mi)
        else:
            break
    return grp


def _resolve_exact_segment_label(seg: str) -> tuple[str, str] | None:
    clean = re.sub(r"^[\s'\"“”‘’`「」『』《》〈〉]+|[\s'\"“”‘’`「」『』《》〈〉.。]+$", "", _norm_sup(seg or ""))
    if not clean or clean.lower() == "p":
        return None
    direct = _ALL_CLAIM_LABEL_MAP.get(clean.lower(), "")
    if direct:
        return clean, direct
    canon = clinical.canonical_test(clean)
    return (clean, f"lab:{canon}") if canon else None


def _extract_explicit_item_annotations(raw_txt: str) -> tuple[list[tuple[str, str]], list[str], int]:
    norm_txt = _norm_sup(raw_txt or "")
    if not norm_txt.strip():
        return [], [], 0
    known_pairs: list[tuple[str, str]] = []
    unknown_names: list[str] = []
    max_end = 0
    for mc in _STRONG_ITEM_FIELD_CUE_RE.finditer(norm_txt):
        rest = norm_txt[mc.end():]
        m_stop = re.search(r"[;；。!！?？)）\]】〕|｜\n]", rest)
        span_raw = rest[:m_stop.start()] if m_stop else rest
        comma_parts = re.split(r"[,，]+", span_raw)
        kept_parts: list[str] = []
        used_len = 0
        pos_c = 0
        for idx_c, cp in enumerate(comma_parts):
            cp_s = cp.strip()
            m_pos = span_raw.find(cp, pos_c)
            end_c = (m_pos + len(cp)) if m_pos >= 0 else (pos_c + len(cp))
            pos_c = end_c + 1
            if not cp_s:
                continue
            if idx_c > 0 and (_STRONG_ITEM_FIELD_CUE_RE.search(cp_s) or (_resolve_exact_segment_label(cp_s) is None and not _ALL_CLAIM_LABEL_RE.search(cp_s))):
                break
            if re.match(r"^(?:[≈~>=<≥≤＞＜]+\s*)?[-+]?\d", cp_s):
                break
            kept_parts.append(cp_s)
            used_len = end_c
        if not kept_parts:
            continue
        max_end = max(max_end, mc.end() + used_len)
        for kp in kept_parts:
            sub_toks = [
                t.strip()
                for t in re.split(r"[/\\|、&+·]|(?:\s+(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s+)", kp, flags=re.IGNORECASE)
                if t.strip()
            ]
            for st in sub_toks:
                exact_hit = _resolve_exact_segment_label(st)
                if exact_hit is not None:
                    known_pairs.append(exact_hit)
                    continue
                inner_ms = list(_ALL_CLAIM_LABEL_RE.finditer(st))
                if inner_ms:
                    for im in inner_ms:
                        lk = _ALL_CLAIM_LABEL_MAP.get(im.group("label").lower(), "")
                        if lk:
                            known_pairs.append((im.group("label"), lk))
                elif not _ASCII_NUM_RE.search(st):
                    clean_u = re.sub(r"^[\s'\"“”‘’`「」『』《》〈〉]+|[\s'\"“”‘’`「」『』《》〈〉.。]+$", "", st)
                    if clean_u:
                        unknown_names.append(clean_u)

    ambig_1ch = {"磷", "钙", "镁", "氯", "钠", "钾"}
    for mb in _BROAD_ITEM_FIELD_CUE_RE.finditer(norm_txt):
        rest_b = norm_txt[mb.end():]
        ms_b = list(_ALL_CLAIM_LABEL_RE.finditer(rest_b))
        if ms_b and ms_b[0].start() == 0:
            l0 = ms_b[0].group("label")
            after_l0 = rest_b[ms_b[0].end():ms_b[0].end() + 1]
            if l0 in ambig_1ch and after_l0 and "\u4e00" <= after_l0 <= "\u9fff":
                continue
            fgrp = _collect_forward_label_group(rest_b, ms_b, 0)
            max_end = max(max_end, mb.end() + fgrp[-1].end())
            for fm in fgrp:
                lk = _ALL_CLAIM_LABEL_MAP.get(fm.group("label").lower(), "")
                if lk:
                    known_pairs.append((fm.group("label"), lk))
    return known_pairs, unknown_names, max_end


def _extract_attached_paren_annotations(after_txt: str) -> tuple[list[tuple[str, str]], list[str], int]:
    norm_txt = _norm_sup(after_txt or "")
    known_pairs: list[tuple[str, str]] = []
    unknown_names: list[str] = []
    pos = 0
    while pos < len(norm_txt):
        m_p = re.match(r"^\s*[（(\[【〔]([^()（）\[\]【】〔〕]*)[)）\]】〕]", norm_txt[pos:])
        if not m_p:
            break
        par_inner = m_p.group(1).strip()
        pos += m_p.end()
        if not par_inner:
            continue
        kp_e, un_e, _ = _extract_explicit_item_annotations(par_inner)
        known_pairs.extend(kp_e)
        unknown_names.extend(un_e)
        whole_hit = _resolve_exact_segment_label(par_inner)
        if whole_hit is not None:
            known_pairs.append(whole_hit)
            continue
        for seg in re.split(
            r"[,，;；|｜/\\、]+|(?:\s+(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s+)",
            par_inner,
            flags=re.IGNORECASE,
        ):
            seg_s = seg.strip()
            if not seg_s:
                continue
            hit = _resolve_exact_segment_label(seg_s)
            if hit is not None:
                known_pairs.append(hit)
            elif re.search(r"[:：=＝]", seg_s):
                rhs = re.split(r"[:：=＝]", seg_s)[-1].strip()
                for sub in re.split(r"[/\\|、]+", rhs):
                    sub_hit = _resolve_exact_segment_label(sub)
                    if sub_hit is not None:
                        known_pairs.append(sub_hit)
    return known_pairs, unknown_names, pos


def _label_matches_claim(lbl_key: str, ckey: str, truth: dict) -> bool:
    if not lbl_key:
        return False
    if ckey.startswith("lab") or ckey.startswith("derived:lab_harmonized"):
        exp_c = truth.get("canonical", "")
        if lbl_key == f"lab:{exp_c}":
            return True
        return exp_c == "egfr" and lbl_key == "score:egfr"
    if ckey.startswith("score:"):
        if lbl_key == ckey:
            return True
        return ckey == "score:egfr" and lbl_key == "lab:egfr"
    if ckey == "derived:tbil_pct_of_peak":
        return lbl_key == "lab:tbil"
    return False


_HTML_BLOCK_TAGS = frozenset({
    "p", "div", "li", "ul", "ol", "dl", "dt", "dd", "table", "thead", "tbody", "tfoot",
    "tr", "td", "th", "caption", "figure", "figcaption", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer",
    "aside", "main", "nav", "br", "hr",
})
_TRAILING_UNIT_EXPR_RE = re.compile(
    r"^\s*(?:[↑↓]\s*)?(?:[\[(（]\s*)?"
    r"(?P<uexpr>"
    r"mL\s*/\s*min\s*/\s*1\.73\s*m[²2]|mL\s*/\s*min|"
    r"[×x*]?\s*10\s*(?:\^9|⁹|\^12|¹²|\^6|⁶|\^3|³)\s*/\s*[A-Za-zμµ]+|"
    r"(?:mg|ng|ug|μg|µg)\s*/\s*(?:mL|dL|L)\s+FEU\b|"
    r"mm\s+Hg\b|(?:cm|mm)\s+H(?:2|₂)O\b|(?:beats?|breaths?)\s*/\s*min\b|次\s*/\s*分|"
    r"(?!(?:and/or|w/o|s/p|c/o|h/o)\b)[A-Za-zμµ%°℃][A-Za-z0-9μµ²³⁹¹⁰^._]{0,9}(?:\s*/\s*[A-Za-z0-9μµ²³⁹¹⁰^._]{1,10})+|"
    r"(?:mol|mmol|umol|μmol|µmol|nmol|pmol|meq|mg|ug|μg|µg|ng|pg|fg|kg|g|ml|dl|l|iu|miu|uiu|μiu|ku|u|mmhg|kpa|hpa|bpm|mm|cm|hu|sec|ms|s)(?![A-Za-z0-9_/-])|"
    r"%|‰|℃|°C|°F|比值"
    r")",
    re.IGNORECASE,
)
_COL_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?$")


def _extract_trailing_unit_expr(after_txt: str) -> str:
    m = _TRAILING_UNIT_EXPR_RE.match(after_txt or "")
    return re.sub(r"\s+", " ", m.group("uexpr")).strip() if m else ""


def _normalize_lab_row_src(src: str) -> str | None:
    fp, sep, loc = (src or "").strip().partition("#")
    if not fp or not sep:
        return None
    m_r = re.fullmatch(r"(?:row|l|line)?\s*(\d+)", loc.strip(), re.IGNORECASE)
    return f"{fp}#row{int(m_r.group(1))}" if m_r else None


def _extract_dom_audit_data(html_txt: str) -> tuple[list[tuple[dict[str, str], str]], list[dict], list[dict]]:
    from html.parser import HTMLParser

    class _DomAuditParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[dict] = []
            self.items: list[tuple[dict[str, str], str]] = []
            self.tables: list[dict] = []
            self.prose_runs: list[dict] = []
            self._cur_prose_frags: list[dict] = []

        def _in_skip_tag(self) -> bool:
            return any(n["tag"] in ("script", "style", "head", "title") for n in self.stack)

        def _flush_prose_run(self) -> None:
            if not self._cur_prose_frags:
                return
            frags = self._cur_prose_frags
            self._cur_prose_frags = []
            full_txt = "".join(f["text"] for f in frags)
            if not full_txt.strip():
                return
            spans: list[tuple[int, int, int | None, bool]] = []
            pos = 0
            for f in frags:
                ln = len(f["text"])
                co = f["claim_order"]
                sl = f["in_slice"]
                if (co is not None or sl) and ln > 0:
                    if spans and spans[-1][1] == pos and spans[-1][2] == co and spans[-1][3] == sl:
                        spans[-1] = (spans[-1][0], pos + ln, co, sl)
                    else:
                        spans.append((pos, pos + ln, co, sl))
                pos += ln
            self.prose_runs.append({
                "text": full_txt,
                "in_caption": any(f["in_caption"] for f in frags),
                "in_table_cell": any(f["in_table_cell"] for f in frags),
                "in_strict_table": any(f["in_strict_table"] for f in frags),
                "anchored_spans": spans,
            })

        _TABLE_STRUCT_TAGS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption"})

        def _in_cell_or_caption(self) -> bool:
            return any(
                n["tag"] in ("td", "th", "figcaption")
                or "fig-cap" in n["attrs"].get("class", "")
                or n["attrs"].get("data-mc-role", "").lower() == "caption"
                for n in self.stack
            )

        def _emit_block_sep(self) -> None:
            for node in self.stack:
                if node["tracked"] and node["buf"] and not node["buf"][-1][-1:].isspace():
                    node["buf"].append(" ")
                if "cell" in node and node["cell"]["buf"] and not node["cell"]["buf"][-1][-1:].isspace():
                    node["cell"]["buf"].append(" ")
            if (
                self._cur_prose_frags
                and self._cur_prose_frags[-1]["text"]
                and not self._cur_prose_frags[-1]["text"][-1:].isspace()
            ):
                last_f = self._cur_prose_frags[-1]
                self._cur_prose_frags.append({
                    "text": " ",
                    "claim_order": None,
                    "in_slice": False,
                    "in_caption": last_f["in_caption"],
                    "in_table_cell": last_f["in_table_cell"],
                    "in_strict_table": last_f["in_strict_table"],
                })

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            inline_styled = bool(
                t not in self._TABLE_STRUCT_TAGS
                and re.search(r"(?:^|;)\s*display\s*:\s*inline", amap.get("style", ""), re.IGNORECASE)
            )
            if t in _HTML_BLOCK_TAGS and not inline_styled:
                if t in self._TABLE_STRUCT_TAGS or not self._in_cell_or_caption():
                    self._flush_prose_run()
                else:
                    self._emit_block_sep()
            tracked = any(
                k in amap for k in ("data-mc-claim", "data-mc-src", "data-mc-slice", "data-mc-lab-val", "data-mc-ref")
            )
            order_idx = len(self.items)
            inh_src = ""
            if "data-mc-claim" in amap and not amap.get("data-mc-src"):
                for anc in reversed(self.stack):
                    anc_s = anc["attrs"].get("data-mc-src", "")
                    if anc_s and anc["tag"] in ("td", "th", "tr", "p", "li", "span", "strong", "b", "em", "i", "div"):
                        inh_src = anc_s
                        break
            eff_amap = dict(amap, _inherited_src=inh_src) if inh_src else amap
            node = {
                "tag": t, "attrs": eff_amap, "tracked": tracked, "buf": [],
                "order": order_idx, "inline_styled": inline_styled,
            }
            if tracked:
                self.items.append((eff_amap, ""))
            if t == "table":
                node["tbl"] = {"attrs": amap, "rows": []}
            elif t == "tr":
                for anc in reversed(self.stack):
                    if "tbl" in anc:
                        row_obj = {"cells": []}
                        node["tr"] = row_obj
                        anc["tbl"]["rows"].append(row_obj)
                        break
            elif t in ("th", "td"):
                for anc in reversed(self.stack):
                    if "tr" in anc:
                        cell_obj = {
                            "tag": t, "attrs": amap, "buf": [],
                            "child_claims": [], "child_refs": [], "anchor_orders": [],
                            "claim_orders": [order_idx] if amap.get("data-mc-claim") else [],
                        }
                        if tracked:
                            cell_obj["anchor_orders"].append(order_idx)
                        node["cell"] = cell_obj
                        anc["tr"]["cells"].append(cell_obj)
                        break
            if tracked and t not in ("th", "td"):
                for anc in reversed(self.stack):
                    if "cell" in anc:
                        anc["cell"]["anchor_orders"].append(order_idx)
                        if amap.get("data-mc-claim"):
                            anc["cell"]["claim_orders"].append(order_idx)
                        break
            if amap.get("data-mc-claim") and t not in ("th", "td"):
                for anc in reversed(self.stack):
                    if "cell" in anc:
                        anc["cell"]["child_claims"].append(amap["data-mc-claim"])
                        break
            if "data-mc-ref" in amap:
                for anc in reversed(self.stack):
                    if "cell" in anc:
                        anc["cell"]["child_refs"].append(amap["data-mc-ref"])
                        break
            self.stack.append(node)

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in _HTML_BLOCK_TAGS:
                if t in self._TABLE_STRUCT_TAGS or not self._in_cell_or_caption():
                    self._flush_prose_run()
                else:
                    self._emit_block_sep()
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            if any(k in amap for k in ("data-mc-claim", "data-mc-src", "data-mc-slice", "data-mc-lab-val", "data-mc-ref")):
                order_idx = len(self.items)
                self.items.append((amap, ""))
                for anc in reversed(self.stack):
                    if "cell" in anc:
                        anc["cell"]["anchor_orders"].append(order_idx)
                        if amap.get("data-mc-claim"):
                            anc["cell"]["claim_orders"].append(order_idx)
                        break

        def handle_data(self, data: str) -> None:
            if self._in_skip_tag():
                return
            for node in self.stack:
                if node["tracked"]:
                    node["buf"].append(data)
                if "cell" in node:
                    node["cell"]["buf"].append(data)
            in_strict_tbl = any(
                n["tag"] == "table" and n["attrs"].get("data-mc-lab-table", "").lower() == "strict"
                for n in self.stack
            )
            in_verbatim_q = any(
                n["attrs"].get("data-mc-verbatim", "").lower() in ("1", "true", "yes")
                or n["attrs"].get("data-mc-evidence-role", "").lower() == "hospital_verbatim"
                for n in self.stack
            )
            if in_verbatim_q:
                self._flush_prose_run()
                return
            claim_node = next((n for n in reversed(self.stack) if "data-mc-claim" in n["attrs"]), None)
            in_slice = any("data-mc-slice" in n["attrs"] for n in self.stack)
            in_cap = any(
                n["tag"] == "figcaption"
                or "fig-cap" in n["attrs"].get("class", "")
                or n["attrs"].get("data-mc-role", "").lower() == "caption"
                for n in self.stack
            )
            in_td = any(n["tag"] in ("td", "th") for n in self.stack)
            self._cur_prose_frags.append({
                "text": data,
                "claim_order": claim_node["order"] if claim_node is not None else None,
                "in_slice": in_slice,
                "in_caption": in_cap,
                "in_table_cell": in_td,
                "in_strict_table": in_strict_tbl,
            })

        def handle_endtag(self, tag: str) -> None:
            t_low = tag.lower()
            popped = None
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx]["tag"] == t_low:
                    popped = self.stack.pop(idx)
                    break
            was_inline = bool(popped and popped.get("inline_styled"))
            if t_low in _HTML_BLOCK_TAGS and not was_inline:
                if t_low in self._TABLE_STRUCT_TAGS or not self._in_cell_or_caption():
                    self._flush_prose_run()
                else:
                    self._emit_block_sep()
            if popped is not None:
                if popped["tracked"]:
                    self.items[popped["order"]] = (popped["attrs"], "".join(popped["buf"]).strip())
                if "tbl" in popped:
                    self.tables.append(popped["tbl"])

    parser = _DomAuditParser()
    parser.feed(_strip_manifest_block(html_txt))
    parser._flush_prose_run()
    for rem_node in reversed(parser.stack):
        if rem_node["tracked"]:
            parser.items[rem_node["order"]] = (rem_node["attrs"], "".join(rem_node["buf"]).strip())
        if "tbl" in rem_node:
            parser.tables.append(rem_node["tbl"])
    return parser.items, parser.tables, parser.prose_runs


def _extract_anchor_elements_with_text(html_txt: str) -> list[tuple[dict[str, str], str]]:
    items, _, _ = _extract_dom_audit_data(html_txt)
    return items


def _parse_visible_claim_details_ext(vis_txt: str) -> tuple[Decimal | None, str, str, str, str, str, str | None]:
    clean = re.sub(r"\s+", " ", (vis_txt or "")).strip()
    if not clean:
        return None, "", "", "", "", "", "empty visible text"
    vis_ref = ""
    m_ref = _INLINE_REF_RE.search(clean)
    if m_ref:
        vis_ref = _norm_ref_str(m_ref.group(1))
        clean = (clean[:m_ref.start()] + " " + clean[m_ref.end():]).strip()

    vis_lead = ""
    m_lead = re.match(
        r"^(?P<pfx>(?:≥|<=|>=|≤|>|＞|<|＜|≈|~)?)\s*(?P<num>[-+]?\d+(?:\.\d+)?)\s*(?P<tail>.*)$",
        clean,
    )
    if not m_lead:
        m_any = re.search(r"(?P<cmp>≥|<=|>=|≤|>|＞|<|＜|≈|~)?\s*(?P<num>[-+]?\d+(?:\.\d+)?)", clean)
        if not m_any:
            return None, "", "", "", vis_ref, "", f"no visible numeric value in '{clean[:40]}'"
        all_nums = _ASCII_NUM_RE.findall(clean)
        if len(all_nums) > 1:
            return None, "", "", "", vis_ref, "", f"multiple conflicting numbers in visible text '{clean[:40]}'"
        vis_lead = clean[:m_any.start()].strip()
        dec = _parse_decimal_strict(m_any.group("num"))
        raw_c = m_any.group("cmp") or ""
        cmp_n = {"＞": ">", "＜": "<", "≥": ">=", "≤": "<=", "~": "≈"}.get(raw_c, raw_c)
        tail = clean[m_any.end():].strip()
    else:
        dec = _parse_decimal_strict(m_lead.group("num"))
        raw_c = m_lead.group("pfx") or ""
        cmp_n = {"＞": ">", "＜": "<", "≥": ">=", "≤": "<=", "~": "≈"}.get(raw_c, raw_c)
        tail = m_lead.group("tail").strip()

    if dec is None:
        return None, "", "", "", vis_ref, vis_lead, f"invalid decimal value in '{clean[:40]}'"

    vis_flag = _extract_vis_flag_safe(tail)
    tail_no_flag = re.sub(r"^(?:[↑↓]+|(?<![A-Za-z/])[HL](?![A-Za-z/]))\s*", "", tail).strip()
    tail_scrub = re.sub(
        r"(?:10\^9/L|10⁹/L|10\^12/L|10¹²/L|mL/min/1\.73m²|mL/min/1\.73m2|cm\s*H(?:2|₂)O|mm\s*H(?:2|₂)O)",
        "",
        tail_no_flag,
        flags=re.IGNORECASE,
    )
    extra_nums = _ASCII_NUM_RE.findall(tail_scrub)
    if extra_nums:
        return None, cmp_n, vis_flag, "", vis_ref, vis_lead, f"ambiguous multiple numbers in visible cell '{clean[:40]}'"

    cand_u = tail_no_flag.strip(" ()（）[],，;；")
    vis_unit = cand_u
    return dec, cmp_n, vis_flag, vis_unit, vis_ref, vis_lead, None


def _parse_visible_claim_details(vis_txt: str) -> tuple[Decimal | None, str, str, str, str, str | None]:
    dec, cmp_n, vis_flag, vis_unit, vis_ref, _, err = _parse_visible_claim_details_ext(vis_txt)
    return dec, cmp_n, vis_flag, vis_unit, vis_ref, err


def _parse_table_row_label_and_unit(c0_txt: str, *, has_unit_col: bool) -> tuple[str, str, list[str], str]:
    work = (c0_txt or "").strip()
    parens: list[str] = []
    while True:
        m_p = re.search(r"[（(\[【]([^()（）\[\]【】]+)[)）\]】]\s*$", work)
        if not m_p:
            break
        parens.append(m_p.group(1).strip())
        work = work[:m_p.start()].strip()

    row_paren_unit = ""
    analyte_parens = parens
    if parens:
        g0 = parens[0]
        g0_norm = _norm_sup(g0)
        g0_canon = clinical.canonical_test(g0_norm)
        g0_score = _ALL_CLAIM_LABEL_MAP.get(g0_norm.lower(), "")
        if not g0_canon and not g0_score.startswith("score:") and not _ALL_CLAIM_LABEL_RE.search(g0_norm):
            if not has_unit_col or (_extract_trailing_unit_expr(g0) == g0):
                row_paren_unit = g0
                analyte_parens = parens[1:]

    base_canon = clinical.canonical_test(_norm_sup(work))
    if not base_canon and not row_paren_unit:
        base_canon = clinical.canonical_test(_norm_sup(c0_txt))
    paren_canons: list[str] = []
    for gp in analyte_parens:
        gp_norm = _norm_sup(gp)
        c_whole = clinical.canonical_test(gp_norm)
        if c_whole:
            paren_canons.append(c_whole)
        else:
            for m_gp in _ALL_CLAIM_LABEL_RE.finditer(gp_norm):
                k_gp = _ALL_CLAIM_LABEL_MAP.get(m_gp.group("label").lower(), "")
                if k_gp.startswith("lab:"):
                    paren_canons.append(k_gp.split(":", 1)[1])
    return work, base_canon, paren_canons, row_paren_unit


def _parse_visible_claim_number(vis_txt: str) -> tuple[float | None, str | None]:
    dec, _, _, _, _, err = _parse_visible_claim_details(vis_txt)
    return (float(dec) if dec is not None else None), err


def verify_html_claims_against_ledger(html_txt: str, ledger: dict) -> tuple[list[dict], list[str]]:
    """Verify every `data-mc-claim`, `data-mc-src`, `data-mc-slice` anchor with exact tol=0.0 on source values,
    unit/ref-range/abnormal-flag parity, explicit derived separation, strict table cell `data-mc-claim` enforcement,
    and visible prose / figure-caption numeric verification."""
    verified, violations = [], []
    if ledger.get("catalog_error"):
        violations.append(str(ledger["catalog_error"]))
    metrics = ledger["metrics"]
    labs_by_canon = ledger.get("labs_by_canon") or {}
    file_lines = ledger["file_lines"]
    dicom_series = ledger["dicom_series"]
    dicom_meta = ledger.get("dicom_series_meta") or {}
    imaging_meas = ledger.get("imaging_measurements") or set()

    anchor_items, tables, prose_runs = _extract_dom_audit_data(html_txt)
    role_meta, _ = _extract_explicit_report_role(html_txt)
    is_strict_paper = role_meta is not None or ('class="paper"' in html_txt)

    trailing_unit_by_order: dict[int, str] = {}
    trailing_flag_by_order: dict[int, str] = {}
    prose_ctx_by_order: dict[int, dict] = {}
    for pr in prose_runs:
        seg_txt = pr["text"]
        anc_list = [sp for sp in (pr.get("anchored_spans") or []) if sp[2] is not None]
        prev_consumed_end = 0
        for idx_sp, (sp_start, sp_end, c_ord, _) in enumerate(anc_list):
            assert c_ord is not None
            raw_after_all = seg_txt[sp_end:]
            ext_u = _extract_trailing_unit_expr(raw_after_all)
            if ext_u:
                trailing_unit_by_order[c_ord] = ext_u
            pos_after = sp_end
            ext_f = ""
            m_f0 = re.match(r"^\s*([↑↓]+)", seg_txt[pos_after:])
            if m_f0:
                ext_f = m_f0.group(1)
            m_au = _TRAILING_UNIT_EXPR_RE.match(seg_txt[pos_after:])
            if m_au:
                pos_after += m_au.end()
            else:
                if m_f0:
                    pos_after += m_f0.end()
                m_su = re.match(r"^\s*(?:分|pts?|points?|行)\b", seg_txt[pos_after:], re.IGNORECASE)
                if m_su:
                    pos_after += m_su.end()
            m_f1 = re.match(r"^\s*([↑↓]+)", seg_txt[pos_after:])
            if m_f1:
                if not ext_f:
                    ext_f = m_f1.group(1)
                pos_after += m_f1.end()
            if ext_f:
                trailing_flag_by_order[c_ord] = ext_f
            m_ir = re.match(r"^\s*" + _INLINE_REF_RE.pattern, seg_txt[pos_after:], re.IGNORECASE)
            if m_ir:
                pos_after += m_ir.end()

            prev_bound = max(prev_consumed_end, anc_list[idx_sp - 1][1] if idx_sp > 0 else 0)
            next_start = anc_list[idx_sp + 1][0] if idx_sp + 1 < len(anc_list) else len(seg_txt)
            local_before = seg_txt[prev_bound:sp_start]
            full_before = seg_txt[:sp_start]
            after_start = min(pos_after, next_start)
            after_u_rest = seg_txt[after_start:next_start]

            local_norm = _norm_sup(local_before)
            full_norm = _norm_sup(full_before)
            local_matches = list(_ALL_CLAIM_LABEL_RE.finditer(local_norm))
            full_matches = list(_ALL_CLAIM_LABEL_RE.finditer(full_norm))
            local_pre_grp = _collect_trailing_label_group(local_norm, local_matches)
            local_trimmed = re.sub(r"[\s:：=为是达当前最新峰值实算约≈~>=<≥≤＞＜]+$", "", local_norm)
            m_pre_par = re.search(r"((?:\s*[（(\[【][^()（）\[\]【】]*[)）\]】])+)\s*$", local_trimmed)
            pre_par_pairs: list[tuple[str, str]] = []
            pre_par_unknowns: list[str] = []
            pre_head_grp: list[re.Match] = []
            if m_pre_par:
                head_before_par = local_trimmed[:m_pre_par.start()]
                pre_head_grp = _collect_trailing_label_group(
                    head_before_par, list(_ALL_CLAIM_LABEL_RE.finditer(head_before_par))
                )
                pre_par_pairs, pre_par_unknowns, _ = _extract_attached_paren_annotations(m_pre_par.group(1))
            local_clause_before = re.split(r"[。!！?？\n]+", local_before)[-1]
            pre_exp_pairs, pre_exp_unknowns, _ = _extract_explicit_item_annotations(local_clause_before)

            inner_vis = anchor_items[c_ord][1] if c_ord < len(anchor_items) else ""
            has_local_pre = (
                bool(local_pre_grp)
                or bool(pre_head_grp)
                or bool(pre_exp_pairs)
                or bool(_ALL_CLAIM_LABEL_RE.search(_norm_sup(inner_vis)))
            )

            after_norm = _norm_sup(after_u_rest)
            after_matches = list(_ALL_CLAIM_LABEL_RE.finditer(after_norm))
            has_next = idx_sp + 1 < len(anc_list)
            cand_post_matches = after_matches
            after_cand_end = len(after_norm)
            if has_next and after_matches and _NEXT_PRE_TAIL_RE.match(after_norm[after_matches[-1].end():]):
                next_grp = _collect_trailing_label_group(after_norm, after_matches)
                next_grp_start = len(after_matches) - len(next_grp)
                gap_before_next = after_norm[:after_matches[next_grp_start].start()]
                in_parens_next = bool(next_grp_start == 0 and re.match(r"^\s*[（(\[【]", gap_before_next))
                clause_brk_next = bool(re.search(r"[,，;；。!！?？\n]", gap_before_next))
                if not in_parens_next and (next_grp_start > 0 or has_local_pre or clause_brk_next):
                    cand_post_matches = after_matches[:next_grp_start]
                    after_cand_end = after_matches[next_grp_start].start()

            after_cand_slice = after_norm[:after_cand_end]
            trailing_par_pairs, par_unknowns, par_consumed_end = _extract_attached_paren_annotations(after_cand_slice)
            sent_parts = re.split(r"[。!！?？\n]+", after_cand_slice)
            post_exp_pairs, post_exp_unknowns, post_exp_end = _extract_explicit_item_annotations(sent_parts[0])
            for extra_sent in sent_parts[1:]:
                if re.match(r"^\s*(?:[（(\[【]\s*)?(?:" + _STRONG_ITEM_FIELD_CUE_RE.pattern + r")", extra_sent, re.IGNORECASE):
                    ep2, eu2, _ = _extract_explicit_item_annotations(extra_sent)
                    post_exp_pairs.extend(ep2)
                    post_exp_unknowns.extend(eu2)

            post_ms: list[re.Match] = []
            if cand_post_matches:
                m0 = cand_post_matches[0]
                gap0 = after_norm[:m0.start()]
                unlabeled_comma_attach = (
                    not has_local_pre
                    and not full_matches
                    and bool(re.match(r"^\s*[,，:：\-—]\s*$", gap0))
                )
                bare_trailing_label_only = (
                    not has_next
                    and bool(re.match(r"^\s*[,，;；]\s*$", gap0))
                    and bool(re.match(r"^\s*[.。!！?？;；)）\]】]*$", after_norm[cand_post_matches[-1].end():]))
                )
                if _DIRECT_POST_GAP_RE.match(gap0) or _EXPLICIT_POST_CUE_RE.match(gap0) or unlabeled_comma_attach or bare_trailing_label_only:
                    post_ms = _collect_forward_label_group(after_norm, cand_post_matches, 0)

            consumed_rel = max(
                par_consumed_end,
                post_exp_end,
                post_ms[-1].end() if post_ms else 0,
            )
            prev_consumed_end = min(next_start, after_start + consumed_rel) if consumed_rel > 0 else after_start

            is_cell_only = pr["in_table_cell"] and not pr["in_caption"]
            has_any_post = bool(post_ms or trailing_par_pairs or post_exp_pairs or par_unknowns or post_exp_unknowns)
            base_pre_ms = (
                local_pre_grp
                if is_cell_only
                else (
                    local_pre_grp
                    if local_pre_grp
                    else (_collect_trailing_label_group(full_norm, full_matches) if (full_matches and not has_any_post) else [])
                )
            )
            pre_labels = [
                (m.group("label"), _ALL_CLAIM_LABEL_MAP.get(m.group("label").lower(), ""))
                for m in [*pre_head_grp, *base_pre_ms]
            ] + pre_par_pairs + pre_exp_pairs
            post_labels = [
                (m.group("label"), _ALL_CLAIM_LABEL_MAP.get(m.group("label").lower(), ""))
                for m in post_ms
            ] + post_exp_pairs
            explicit_unknown_items = [*pre_par_unknowns, *pre_exp_unknowns, *par_unknowns, *post_exp_unknowns]

            prose_ctx_by_order[c_ord] = {
                "before_text": local_before if is_cell_only else full_before,
                "after_text": after_u_rest,
                "pre_labels": pre_labels,
                "post_labels": post_labels,
                "trailing_par_labels": trailing_par_pairs,
                "explicit_unknown_items": explicit_unknown_items,
                "in_caption": pr["in_caption"],
                "in_table_cell": pr["in_table_cell"],
            }

    col_dt_by_order: dict[int, tuple[str, str]] = {}
    cell_src_by_order: dict[int, str] = {}
    table_ctx_by_order: dict[int, dict] = {}
    for tbl in tables:
        is_strict_tbl = tbl["attrs"].get("data-mc-lab-table", "").lower() == "strict"
        label_col: int = 0
        unit_col: int | None = None
        ref_col: int | None = None
        write_cols: set[int] = set()
        date_cols: dict[int, tuple[str, str]] = {}
        for r_obj in tbl["rows"]:
            cells = r_obj["cells"]
            if cells and all(c["tag"] == "th" for c in cells):
                for cidx, th_c in enumerate(cells):
                    th_txt_raw = re.sub(r"\s+", " ", "".join(th_c["buf"])).strip()
                    th_txt = th_txt_raw.lower()
                    m_cdt = _COL_DATETIME_RE.match(th_txt_raw)
                    if m_cdt:
                        date_cols[cidx] = (m_cdt.group(1), m_cdt.group(2) or "")
                    if th_txt in ("单位", "unit", "units"):
                        unit_col = cidx
                    elif any(k in th_txt for k in ("参考", "区间", "ref", "range")):
                        ref_col = cidx
                    elif any(k in th_txt for k in ("手填", "handwritten")):
                        write_cols.add(cidx)
                    elif any(k in th_txt for k in ("检验项目", "检查项目", "项目", "指标", "analyte", "lab test", "test")):
                        label_col = cidx
                break

        for r_obj in tbl["rows"]:
            cells = r_obj["cells"]
            if len(cells) < 2 or all(c["tag"] == "th" for c in cells):
                continue
            row_claims: list[str] = []
            for c_item in cells:
                if c_item["attrs"].get("data-mc-claim"):
                    row_claims.append(c_item["attrs"]["data-mc-claim"])
                row_claims.extend(c_item["child_claims"])
            row_lab_truths = [
                metrics[ck] for ck in row_claims
                if ck in metrics and metrics[ck].get("kind") == "source" and ck.startswith("lab")
            ]

            eff_lbl_col = label_col if label_col < len(cells) else 0
            c0_txt = re.sub(r"\s+", " ", "".join(cells[eff_lbl_col]["buf"])).strip()
            unit_cell_txt = (
                re.sub(r"\s+", " ", "".join(cells[unit_col]["buf"])).strip()
                if (unit_col is not None and unit_col < len(cells))
                else ""
            )
            ref_cell_txt = (
                re.sub(r"\s+", " ", "".join(cells[ref_col]["buf"])).strip()
                if (ref_col is not None and ref_col < len(cells))
                else ""
            )

            for cidx, cell in enumerate(cells):
                cattrs = cell["attrs"]
                plain = re.sub(r"\s+", " ", "".join(cell["buf"])).strip()
                c_claim_cnt = len(cell.get("claim_orders") or [])
                for a_ord in cell.get("anchor_orders") or []:
                    if cidx in date_cols:
                        col_dt_by_order[a_ord] = date_cols[cidx]
                    if cattrs.get("data-mc-src"):
                        cell_src_by_order.setdefault(a_ord, cattrs["data-mc-src"])
                    if cidx != eff_lbl_col:
                        table_ctx_by_order[a_ord] = {
                            "label_txt": c0_txt,
                            "has_unit_col": unit_col is not None,
                            "unit_cell_txt": unit_cell_txt,
                            "has_ref_col": ref_col is not None,
                            "ref_cell_txt": ref_cell_txt,
                            "is_strict_tbl": is_strict_tbl,
                            "in_date_col": cidx in date_cols,
                            "cell_plain": plain,
                            "cell_claim_count": c_claim_cnt,
                        }
                if cidx == eff_lbl_col:
                    continue
                c_cls = cattrs.get("class", "")
                if cidx in write_cols or "col-write" in c_cls or "write-cell" in c_cls:
                    continue
                if cidx == unit_col:
                    continue
                if cidx == ref_col:
                    if plain and plain not in ("—", "-"):
                        if not row_lab_truths and "data-mc-ref" not in cattrs and not cell["child_refs"]:
                            violations.append(f"unanchored reference range cell '{plain[:32]}' in lab table")
                    continue

                if not is_strict_tbl:
                    continue
                if not plain or plain.lower() in _UNIT_SKIP_LOWER:
                    continue
                has_claim_anchor = bool(cattrs.get("data-mc-claim") or cell["child_claims"])
                if re.search(r"\d", plain) and not has_claim_anchor:
                    violations.append(
                        f"unverified numeric cell in strict lab table (missing data-mc-claim; data-mc-src alone is insufficient): '{plain[:40]}'"
                    )

    for item_order, (attrs, vis_txt) in enumerate(anchor_items):
        src = attrs.get("data-mc-src", "") or cell_src_by_order.get(item_order, "") or attrs.get("_inherited_src", "")
        if attrs.get("data-mc-src", ""):
            raw_src_chk = attrs["data-mc-src"]
            fp, _, loc = raw_src_chk.partition("#")
            if fp not in file_lines:
                violations.append(f"broken source file reference '{raw_src_chk}' (not in snapshot)")
            elif loc:
                nums = [int(n) for n in re.findall(r"\d+", loc)]
                max_ln = file_lines[fp]
                if nums and (min(nums) < 1 or max(nums) > max_ln):
                    violations.append(f"out-of-range source line '{raw_src_chk}' (valid 1..{max_ln})")

        slc = attrs.get("data-mc-slice", "")
        if slc:
            if not dicom_series:
                violations.append(f"unverifiable DICOM slice anchor '{slc}' (imaging catalog missing or empty)")
            else:
                parts = slc.split(":")
                try:
                    if len(parts) == 3:
                        skey, fnum = f"{parts[0]}:{parts[1]}", int(parts[2])
                    elif len(parts) == 2:
                        skey, fnum = parts[0], int(parts[1])
                    else:
                        skey, fnum = "", 0
                except ValueError:
                    skey, fnum = "", 0
                if skey not in dicom_series:
                    violations.append(f"unknown DICOM series reference '{slc}'")
                elif not (1 <= fnum <= dicom_series[skey]):
                    violations.append(f"out-of-bounds DICOM slice '{slc}' (series has 1..{dicom_series[skey]} frames)")
                else:
                    smeta = dicom_meta.get(skey) or {}
                    m_fc = re.search(r"(\d+)\s*(?:帧|frames?)\b", vis_txt, re.IGNORECASE)
                    if m_fc and int(m_fc.group(1)) != dicom_series[skey]:
                        violations.append(
                            f"DICOM slice cell frame-count mismatch on '{slc}': visible {m_fc.group(1)} != catalog {dicom_series[skey]}"
                        )
                    m_th = re.search(r"[（(]\s*(\d+(?:\.\d+)?)\s*mm\s*[)）]", vis_txt, re.IGNORECASE)
                    if m_th and smeta.get("slice_thickness_mm") is not None:
                        d_vis_th = _parse_decimal_strict(m_th.group(1))
                        d_cat_th = _parse_decimal_strict(smeta["slice_thickness_mm"])
                        if d_vis_th is not None and d_cat_th is not None and d_vis_th != d_cat_th:
                            violations.append(
                                f"DICOM slice thickness mismatch on '{slc}': visible {d_vis_th}mm != catalog {d_cat_th}mm"
                            )

        ckey = attrs.get("data-mc-claim", "")
        has_lab_val = "data-mc-lab-val" in attrs
        if has_lab_val and not ckey:
            violations.append(f"data-mc-lab-val='{attrs['data-mc-lab-val']}' missing paired data-mc-claim key")
            continue
        if not ckey:
            continue
        if ckey not in metrics:
            violations.append(f"unbacked claim key '{ckey}' not found in ground-truth ledger")
            continue

        truth = metrics[ckey]
        cand_truths = list(truth.get("variants") or [truth])

        if has_lab_val and "data-mc-val" in attrs:
            d_lv = _parse_decimal_strict(attrs["data-mc-lab-val"])
            d_mv = _parse_decimal_strict(attrs["data-mc-val"])
            if d_lv is None or d_mv is None:
                violations.append(f"claim '{ckey}' has non-numeric data-mc-lab-val/data-mc-val")
                continue
            if d_lv != d_mv:
                violations.append(
                    f"claim '{ckey}' conflicting data-mc-lab-val ({attrs['data-mc-lab-val']}) vs data-mc-val ({attrs['data-mc-val']})"
                )
                continue

        if truth.get("kind") == "source" and not src:
            violations.append(
                f"direct source claim '{ckey}' missing required record-specific data-mc-src='<csv>#row<N>' provenance anchor"
            )
            continue
        if ckey.startswith("derived:lab_harmonized") and not src and len(cand_truths) > 1:
            violations.append(
                f"claim '{ckey}' is ambiguous across multiple same-day records and requires data-mc-src='<csv>#row<N>'"
            )
            continue

        if src and (truth.get("kind") == "source" or ckey.startswith("derived:lab_harmonized")):
            norm_row_src = _normalize_lab_row_src(src)
            if norm_row_src is None:
                violations.append(
                    f"claim '{ckey}' has non-record-specific data-mc-src='{src}' (expected '<csv>#row<N>')"
                )
                continue
            row_truth = metrics.get(f"lab_row:{norm_row_src}")
            if row_truth is None:
                violations.append(
                    f"claim '{ckey}' data-mc-src='{src}' does not resolve to any lab record in ground-truth ledger"
                )
                continue
            if truth.get("canonical") and row_truth.get("canonical") != truth.get("canonical"):
                violations.append(
                    f"claim '{ckey}' source row '{src}' belongs to analyte '{row_truth.get('canonical')}', not '{truth.get('canonical')}'"
                )
                continue
            bound_cands = [
                ct for ct in cand_truths
                if ct.get("source") == norm_row_src
                and ct.get("date") == row_truth.get("date")
                and ct.get("sample_time") == row_truth.get("sample_time")
            ]
            if not bound_cands:
                exp_ids = [(ct.get("source"), ct.get("date"), ct.get("sample_time")) for ct in cand_truths]
                violations.append(
                    f"claim '{ckey}' record/timestamp mismatch against data-mc-src='{src}': "
                    f"claim binds to {exp_ids}, whereas '{src}' is ({row_truth.get('date')}, {row_truth.get('sample_time')})"
                )
                continue
            cand_truths = bound_cands
            truth = bound_cands[0]

        want_dt = attrs.get("data-mc-date", "")
        want_tm = attrs.get("data-mc-sample-time", "") or attrs.get("data-mc-time", "")
        col_dt = col_dt_by_order.get(item_order)
        if col_dt and truth.get("kind") == "source" and ckey.startswith("lab"):
            col_d, col_t = col_dt
            col_cands = [
                ct for ct in cand_truths
                if ct.get("date") == col_d and (not col_t or ct.get("sample_time") == col_t)
            ]
            if not col_cands:
                violations.append(
                    f"claim '{ckey}' date/time {[(ct.get('date'), ct.get('sample_time')) for ct in cand_truths]} "
                    f"contradicts table column header '{col_d}{(' ' + col_t) if col_t else ''}'"
                )
                continue
            cand_truths = col_cands
            truth = col_cands[0]
        if (want_dt or want_tm) and (truth.get("kind") == "source" or ckey.startswith("derived:lab_harmonized")):
            dt_cands = [
                ct for ct in cand_truths
                if (not want_dt or ct.get("date") == want_dt)
                and (not want_tm or ct.get("sample_time") == want_tm)
            ]
            if not dt_cands:
                violations.append(
                    f"claim '{ckey}' date/time attribute ({want_dt!r}, {want_tm!r}) does not match bound record(s) "
                    f"{[(ct.get('source'), ct.get('date'), ct.get('sample_time')) for ct in cand_truths]}"
                )
                continue
            cand_truths = dt_cands
            truth = dt_cands[0]

        raw_v = attrs["data-mc-lab-val"] if has_lab_val else attrs.get("data-mc-val", "")
        claimed_dec = _parse_decimal_strict(raw_v)
        if claimed_dec is None:
            violations.append(f"claim '{ckey}' has non-numeric declared value '{raw_v}'")
            continue

        is_source_claim = truth.get("kind") == "source"
        marked_derived = (
            attrs.get("data-mc-claim-kind", "").strip().lower() == "derived"
            or attrs.get("data-mc-derived", "").strip().lower() in ("1", "true", "yes")
        )
        claim_ok = True

        if is_source_claim:
            if marked_derived:
                violations.append(f"direct source claim '{ckey}' cannot be marked as derived")
                claim_ok = False
            if "data-mc-tol" in attrs:
                d_tol = _parse_decimal_strict(attrs["data-mc-tol"])
                if d_tol is None or d_tol != Decimal("0"):
                    violations.append(
                        f"direct source claim '{ckey}' forbids non-zero report tolerance data-mc-tol={attrs['data-mc-tol']!r} (exact tol=0.0 enforced)"
                    )
                    claim_ok = False
            eff_tol = Decimal("0")
        else:
            max_tol = Decimal(str(truth.get("max_tol", "0.05")))
            if not marked_derived:
                violations.append(
                    f"derived/calculated claim '{ckey}' must be explicitly marked with data-mc-claim-kind='derived'"
                )
                claim_ok = False
            if "data-mc-tol" in attrs:
                d_tol = _parse_decimal_strict(attrs["data-mc-tol"])
                if d_tol is None or d_tol < Decimal("0") or d_tol > max_tol:
                    violations.append(
                        f"derived claim '{ckey}' data-mc-tol={attrs['data-mc-tol']!r} exceeds bounded rounding cap {max_tol}"
                    )
                    claim_ok = False
                    eff_tol = max_tol
                else:
                    eff_tol = d_tol
            else:
                eff_tol = max_tol

        vis_dec, vis_cmp, vis_flag, vis_unit, vis_ref, vis_lead, vis_err = _parse_visible_claim_details_ext(vis_txt)
        ext_vis_unit = trailing_unit_by_order.get(item_order, "")
        ext_vis_flag = trailing_flag_by_order.get(item_order, "")
        if ext_vis_flag and not vis_flag:
            vis_flag = ext_vis_flag
        eff_vis_unit = vis_unit or ext_vis_unit
        if vis_unit and ext_vis_unit and ext_vis_unit != vis_unit:
            violations.append(
                f"claim '{ckey}' conflicting inner visible unit {vis_unit!r} vs trailing unit {ext_vis_unit!r}"
            )
            claim_ok = False
        tctx = table_ctx_by_order.get(item_order)
        if (
            tctx is not None
            and tctx.get("cell_claim_count") == 1
            and tctx.get("cell_plain")
            and (tctx["is_strict_tbl"] or tctx["in_date_col"] or not re.search(r"[,，;；。!！?？]", tctx["cell_plain"]))
        ):
            c_dec, c_cmp, c_flag, c_unit, c_ref, c_lead, c_err = _parse_visible_claim_details_ext(tctx["cell_plain"])
            if c_dec is None:
                violations.append(f"claim '{ckey}' whole-cell visible check failed ({c_err}) in '{tctx['cell_plain'][:40]}'")
                claim_ok = False
            else:
                if c_unit:
                    if eff_vis_unit and eff_vis_unit != c_unit:
                        violations.append(
                            f"claim '{ckey}' conflicting anchor unit {eff_vis_unit!r} vs whole-cell unit {c_unit!r}"
                        )
                        claim_ok = False
                    eff_vis_unit = eff_vis_unit or c_unit
                if c_flag and not vis_flag:
                    vis_flag = c_flag
                if c_cmp and not vis_cmp:
                    vis_cmp = c_cmp
                if c_ref and not vis_ref:
                    vis_ref = c_ref
                if c_lead and not vis_lead:
                    vis_lead = c_lead
        if vis_dec is None:
            violations.append(f"claim '{ckey}' visible value check failed ({vis_err}) vs declared {claimed_dec}")
            claim_ok = False
        elif vis_dec != claimed_dec:
            violations.append(
                f"claim '{ckey}' visible number tampered: visible '{vis_txt[:32]}' ({vis_dec}) != declared {claimed_dec}"
            )
            claim_ok = False

        is_lab_claim = ckey.startswith("lab") or ckey.startswith("derived:lab_harmonized")
        raw_test_low = (truth.get("test") or "").strip().lower()
        vis_lead_clean = re.sub(r"[\s:：=为是达当前最新峰值实算约]+$", "", vis_lead or "").strip()
        vis_lead_matched = False
        if vis_lead_clean:
            lead_norm = _norm_sup(vis_lead_clean)
            lead_ms = _collect_trailing_label_group(lead_norm, list(_ALL_CLAIM_LABEL_RE.finditer(lead_norm)))
            lead_head_ms: list[re.Match] = []
            lead_par_pairs: list[tuple[str, str]] = []
            lead_par_unks: list[str] = []
            m_lp = re.search(r"((?:\s*[（(\[【][^()（）\[\]【】]*[)）\]】])+)\s*$", lead_norm)
            if m_lp:
                lh_txt = lead_norm[:m_lp.start()]
                lead_head_ms = _collect_trailing_label_group(lh_txt, list(_ALL_CLAIM_LABEL_RE.finditer(lh_txt)))
                lead_par_pairs, lead_par_unks, _ = _extract_attached_paren_annotations(m_lp.group(1))
            lead_exp_pairs, lead_exp_unks, _ = _extract_explicit_item_annotations(vis_lead_clean)
            lead_pairs = [
                (m.group("label"), _ALL_CLAIM_LABEL_MAP.get(m.group("label").lower(), ""))
                for m in [*lead_head_ms, *lead_ms]
            ] + lead_par_pairs + lead_exp_pairs
            lead_bad = [
                (rl, lk) for rl, lk in lead_pairs if lk and not _label_matches_claim(lk, ckey, truth)
            ]
            lead_bad_unk = [
                u for u in [*lead_par_unks, *lead_exp_unks] if not (is_lab_claim and raw_test_low and u.lower() == raw_test_low)
            ]
            if lead_bad or lead_bad_unk:
                bad_disp = lead_bad[0][0] if lead_bad else lead_bad_unk[0]
                violations.append(
                    f"claim '{ckey}' visible label '{bad_disp[:32]}' inside anchor does not match bound metric ({truth.get('source', ckey)})"
                )
                claim_ok = False
            elif lead_pairs and any(lk for _, lk in lead_pairs):
                vis_lead_matched = True
            elif is_lab_claim and raw_test_low and raw_test_low in vis_lead_clean.lower():
                vis_lead_matched = True
            elif is_lab_claim:
                violations.append(
                    f"claim '{ckey}' visible label '{vis_lead_clean[:32]}' inside anchor does not match bound metric ({truth.get('source', ckey)})"
                )
                claim_ok = False

        if tctx is not None:
            row_lbl = tctx["label_txt"]
            work_lbl, base_canon, paren_canons, row_p_unit = _parse_table_row_label_and_unit(
                row_lbl, has_unit_col=tctx["has_unit_col"]
            )
            row_exp_pairs, row_exp_unks, _ = _extract_explicit_item_annotations(row_lbl)
            for r_raw, r_key in row_exp_pairs:
                if r_key and not _label_matches_claim(r_key, ckey, truth):
                    violations.append(
                        f"table row explicit item label '{r_raw[:32]}' ({r_key}) contradicts claim '{ckey}'"
                    )
                    claim_ok = False
            for r_unk in row_exp_unks:
                if not (is_lab_claim and raw_test_low and r_unk.lower() == raw_test_low):
                    violations.append(
                        f"table row explicit item label '{r_unk[:32]}' contradicts claim '{ckey}'"
                    )
                    claim_ok = False
            if is_lab_claim:
                exp_canon = truth.get("canonical", "")
                if not base_canon and (not raw_test_low or work_lbl.strip().lower() != raw_test_low):
                    violations.append(
                        f"table row label '{row_lbl[:36]}' does not match bound analyte '{exp_canon}' ({truth['source']})"
                    )
                    claim_ok = False
                elif base_canon and base_canon != exp_canon:
                    violations.append(
                        f"table row analyte mismatch in '{row_lbl[:36]}': row label '{base_canon}' != source '{exp_canon}' ({truth['source']})"
                    )
                    claim_ok = False
                for pc in paren_canons:
                    if pc != exp_canon:
                        violations.append(
                            f"table row abbreviation mismatch in '{row_lbl[:36]}': '{pc}' != source '{exp_canon}' ({truth['source']})"
                        )
                        claim_ok = False
                if row_p_unit and row_p_unit != (truth.get("unit") or ""):
                    violations.append(
                        f"unit mismatch in table row '{row_lbl[:32]}': row declares '{row_p_unit}' != source '{truth.get('unit', '')}' ({truth['source']})"
                    )
                    claim_ok = False
                u_cell = tctx["unit_cell_txt"]
                if tctx["has_unit_col"] and u_cell and u_cell not in ("—", "-") and u_cell != (truth.get("unit") or ""):
                    violations.append(
                        f"unit column mismatch: HTML shows '{u_cell}' != source '{truth.get('unit', '')}' ({truth['source']})"
                    )
                    claim_ok = False
                if is_source_claim and tctx["has_ref_col"]:
                    r_cell = tctx["ref_cell_txt"]
                    if r_cell and r_cell not in ("—", "-"):
                        if _norm_ref_str(r_cell) != _norm_ref_str(truth.get("ref_range", "")):
                            violations.append(
                                f"reference-range mismatch: HTML shows '{r_cell}' != source '{truth.get('ref_range', '')}' ({truth['source']})"
                            )
                            claim_ok = False
                    elif tctx["is_strict_tbl"] and truth.get("ref_range"):
                        violations.append(
                            f"missing source reference range {truth['ref_range']!r} in reference-range column"
                        )
                        claim_ok = False
            elif ckey.startswith("score:"):
                r_ms = list(_ALL_CLAIM_LABEL_RE.finditer(_norm_sup(row_lbl)))
                r_keys = [_ALL_CLAIM_LABEL_MAP.get(m.group("label").lower(), "") for m in r_ms]
                if r_keys and (
                    not any(_label_matches_claim(rk, ckey, truth) for rk in r_keys if rk)
                    or any(not _label_matches_claim(rk, ckey, truth) for rk in r_keys if rk)
                ):
                    violations.append(
                        f"table row score label '{row_lbl[:36]}' contradicts claim '{ckey}'"
                    )
                    claim_ok = False

        pctx = prose_ctx_by_order.get(item_order)
        if pctx is not None:
            pre_lbls = pctx["pre_labels"]
            post_lbls = pctx["post_labels"]
            tpar_lbls = pctx["trailing_par_labels"]
            exp_unks = pctx["explicit_unknown_items"]
            require_prose_lbl = not pctx["in_table_cell"] or pctx["in_caption"]
            for unk_item in exp_unks:
                if not (is_lab_claim and raw_test_low and unk_item.lower() == raw_test_low):
                    violations.append(
                        f"prose/caption explicit item label '{unk_item}' contradicts claim '{ckey}' ({truth.get('source', ckey)})"
                    )
                    claim_ok = False
            if is_lab_claim:
                for tpar_raw, tpar_k in tpar_lbls:
                    if tpar_k and not _label_matches_claim(tpar_k, ckey, truth):
                        violations.append(
                            f"prose/caption trailing analyte '{tpar_raw}' ({tpar_k}) contradicts claim '{ckey}' ({truth['source']})"
                        )
                        claim_ok = False
                for n_raw, n_key in pre_lbls:
                    if n_key and not _label_matches_claim(n_key, ckey, truth):
                        violations.append(
                            f"prose/caption analyte mismatch: visible label '{n_raw}' ({n_key}) != claim '{ckey}' ({truth['source']})"
                        )
                        claim_ok = False
                for post_raw, post_key in post_lbls:
                    if post_key and not _label_matches_claim(post_key, ckey, truth):
                        violations.append(
                            f"prose/caption post-value analyte mismatch: visible label '{post_raw}' ({post_key}) != claim '{ckey}' ({truth['source']})"
                        )
                        claim_ok = False
                if require_prose_lbl:
                    pre_ok = bool(pre_lbls) and all(_label_matches_claim(nk, ckey, truth) for _, nk in pre_lbls if nk)
                    post_ok = bool(post_lbls) and all(_label_matches_claim(pk, ckey, truth) for _, pk in post_lbls if pk)
                    tpar_ok = bool(tpar_lbls) and all(_label_matches_claim(tk, ckey, truth) for _, tk in tpar_lbls if tk)
                    after_no_brk = pctx["after_text"].split("，")[0].split(",")[0].split("；")[0].split(";")[0].split("。")[0]
                    raw_ok = bool(
                        raw_test_low
                        and (raw_test_low in pctx["before_text"].lower() or raw_test_low in after_no_brk.lower())
                    )
                    if not (pre_ok or vis_lead_matched or post_ok or tpar_ok or raw_ok):
                        violations.append(
                            f"prose/caption claim '{ckey}' lacks matching visible analyte label around value '{vis_txt[:24]}' ({truth['source']})"
                        )
                        claim_ok = False
            else:
                for n_raw, n_key in [*pre_lbls, *tpar_lbls, *post_lbls]:
                    if n_key and not _label_matches_claim(n_key, ckey, truth):
                        violations.append(
                            f"prose/caption metric label '{n_raw}' ({n_key}) contradicts claim '{ckey}'"
                        )
                        claim_ok = False

        truth_decs = [Decimal(str(ct["decimal"])) for ct in cand_truths]
        diff = min(abs(claimed_dec - td) for td in truth_decs)
        vis_diff = min(abs(vis_dec - td) for td in truth_decs) if vis_dec is not None else Decimal("0")
        if diff > eff_tol or vis_diff > eff_tol:
            violations.append(
                f"claim mismatch on '{ckey}': HTML shows {vis_dec if vis_dec is not None else raw_v} (attr {claimed_dec}) "
                f"vs ledger {truth['decimal']} ({truth['source']}, diff={max(diff, vis_diff)} > tol={eff_tol})"
            )
            claim_ok = False

        if is_source_claim:
            val_cands = [ct for ct in cand_truths if Decimal(str(ct["decimal"])) == claimed_dec] or [truth]

            def _record_meta_errors(ct: dict) -> list[str]:
                m_errs: list[str] = []
                exp_flag = ct.get("flag", "")
                exp_cmp = ct.get("comparator", "")
                exp_unit = ct.get("unit", "")
                exp_ref = ct.get("ref_range", "")
                if "data-mc-flag" in attrs:
                    attr_f = _extract_vis_flag_safe(attrs["data-mc-flag"]) or attrs["data-mc-flag"].strip()
                    if attr_f != exp_flag:
                        m_errs.append(f"claim '{ckey}' abnormal-flag attribute mismatch: {attrs['data-mc-flag']!r} != source {exp_flag!r}")
                if vis_dec is not None and vis_flag != exp_flag:
                    m_errs.append(f"claim '{ckey}' visible abnormal-flag mismatch: visible '{vis_txt[:32]}' (flag={vis_flag!r}) != source {exp_flag!r}")
                if vis_dec is not None and vis_cmp != exp_cmp:
                    m_errs.append(f"claim '{ckey}' comparator mismatch: visible {vis_cmp!r} != source {exp_cmp!r}")
                if "data-mc-unit" in attrs and attrs["data-mc-unit"].strip() != exp_unit:
                    m_errs.append(f"claim '{ckey}' data-mc-unit mismatch: {attrs['data-mc-unit']!r} != source {exp_unit!r}")
                if eff_vis_unit and eff_vis_unit != exp_unit:
                    m_errs.append(f"claim '{ckey}' visible unit mismatch: {eff_vis_unit!r} != source {exp_unit!r}")
                if "data-mc-ref" in attrs and _norm_ref_str(attrs["data-mc-ref"]) != _norm_ref_str(exp_ref):
                    m_errs.append(f"claim '{ckey}' data-mc-ref mismatch: {attrs['data-mc-ref']!r} != source {exp_ref!r}")
                if vis_ref and _norm_ref_str(vis_ref) != _norm_ref_str(exp_ref):
                    m_errs.append(f"claim '{ckey}' visible reference-range mismatch: {vis_ref!r} != source {exp_ref!r}")
                return m_errs

            matched_ct = next((ct for ct in val_cands if not _record_meta_errors(ct)), None)
            if matched_ct is None:
                violations.extend(_record_meta_errors(val_cands[0]))
                claim_ok = False
                matched_ct = val_cands[0]
            truth = matched_ct
        else:
            exp_d_unit = truth.get("unit", "")
            if "data-mc-unit" in attrs and attrs["data-mc-unit"].strip() != exp_d_unit:
                violations.append(f"derived claim '{ckey}' unit mismatch: {attrs['data-mc-unit']!r} != {exp_d_unit!r}")
                claim_ok = False
            if eff_vis_unit:
                if exp_d_unit and eff_vis_unit != exp_d_unit:
                    violations.append(f"derived claim '{ckey}' visible unit mismatch: {eff_vis_unit!r} != {exp_d_unit!r}")
                    claim_ok = False
                elif not exp_d_unit and eff_vis_unit.lower() not in ("分", "pts", "pt", "points", "行"):
                    violations.append(f"derived claim '{ckey}' unexpected visible unit {eff_vis_unit!r} on dimensionless metric")
                    claim_ok = False

        if claim_ok and vis_dec is not None:
            verified.append(dict(
                claim=ckey,
                kind=truth.get("kind", "source"),
                value=float(claimed_dec),
                visible=float(vis_dec),
                truth=truth["value"],
                source=src or truth["source"],
            ))

    # Prose & figure-caption numeric claim verification across full inline-concatenated visible runs
    for pr in prose_runs:
        seg = pr["text"]
        in_cap = pr["in_caption"]
        anc_spans = pr.get("anchored_spans") or []

        def _overlaps_anchored(s_idx: int, e_idx: int, *, include_slice: bool = False) -> bool:
            return any(
                (co is not None or (include_slice and sl)) and max(s_idx, a0) < min(e_idx, a1)
                for a0, a1, co, sl in anc_spans
            )

        if in_cap or (is_strict_paper and not pr["in_table_cell"]):
            for m_pm in _PHYS_MEAS_RE.finditer(seg):
                if _overlaps_anchored(m_pm.start(1), m_pm.end(1), include_slice=True):
                    continue
                d_pm = _parse_decimal_strict(m_pm.group(1))
                u_pm = m_pm.group(2)
                u_norm = "ml" if u_pm.lower() == "ml" else (u_pm.upper() if u_pm.upper() == "HU" else u_pm.lower())
                if d_pm is not None and (d_pm.normalize(), u_norm) not in imaging_meas:
                    violations.append(
                        f"unbacked {'figure-caption' if in_cap else 'prose'} quantitative measurement '{m_pm.group(0)}' not found in ledger"
                    )
        if (pr["in_table_cell"] or pr.get("in_strict_table")) and not in_cap:
            continue
        for m_pc in _PROSE_CLAIM_RE.finditer(seg):
            if _overlaps_anchored(m_pc.start("num"), m_pc.end("num"), include_slice=False):
                continue
            conn = (m_pc.group("conn") or "")
            unit_p = (m_pc.group("unit") or "").strip()
            cmp_p = (m_pc.group("cmp") or "").strip()
            flag_p = (m_pc.group("flag") or "").strip()
            num_s = m_pc.group("num")
            after_seg = seg[m_pc.end():m_pc.end() + 24]
            if not unit_p:
                unit_p = _extract_trailing_unit_expr(after_seg)
            if not conn.strip() and not unit_p and not cmp_p and not flag_p:
                if not conn:
                    continue
            if cmp_p and re.match(r"^\s*(?:分|点|pts?)?\s*(?:提示|建议|需|考虑|属于|定义为|indicates|suggests)", after_seg, re.IGNORECASE):
                continue
            if re.match(r"^\s*[-/]\s*\d", after_seg):
                continue
            d_pc = _parse_decimal_strict(num_s)
            if d_pc is None:
                continue
            lbl_key = _PROSE_LABEL_MAP.get(m_pc.group("label").lower(), "")
            disp_m = (m_pc.group(0) + (" " + unit_p if unit_p and unit_p not in m_pc.group(0) else "")).strip()
            if lbl_key.startswith("lab:"):
                canon = lbl_key.split(":", 1)[1]
                c_recs = labs_by_canon.get(canon) or []
                if not c_recs:
                    violations.append(
                        f"unbacked prose/caption lab claim '{disp_m}' (analyte '{canon}' absent from ledger)"
                    )
                    continue
                exact_hit = next(
                    (
                        cr for cr in c_recs
                        if Decimal(str(cr["decimal"])) == d_pc
                        and (not unit_p or unit_p == cr["unit"])
                        and (not flag_p or flag_p == cr["flag"])
                    ),
                    None,
                )
                if exact_hit is None:
                    violations.append(
                        f"prose/caption lab value/unit/flag mismatch '{disp_m}' against ground-truth ledger"
                    )
                elif is_strict_paper or in_cap:
                    violations.append(
                        f"unanchored clinical numeric claim in {'figure caption' if in_cap else 'prose'} "
                        f"(wrap in data-mc-claim): '{disp_m}'"
                    )
            elif lbl_key.startswith("score:"):
                if lbl_key not in metrics:
                    violations.append(f"unbacked prose/caption score claim '{disp_m}' ({lbl_key} absent from ledger)")
                    continue
                st_rec = metrics[lbl_key]
                st_tol = Decimal(str(st_rec.get("max_tol", "0.05")))
                st_unit = st_rec.get("unit", "")
                if abs(d_pc - Decimal(str(st_rec["decimal"]))) > st_tol or (unit_p and unit_p != st_unit):
                    violations.append(
                        f"prose/caption score mismatch '{disp_m}' != ledger {st_rec['decimal']} {st_unit} ({lbl_key})"
                    )
                elif is_strict_paper or in_cap:
                    violations.append(
                        f"unanchored score claim in {'figure caption' if in_cap else 'prose'} "
                        f"(wrap in data-mc-claim): '{disp_m}'"
                    )

    return verified, violations


def stamp_html_report_manifest(
    html_path: str | Path,
    report_id: str,
    records_commit: str,
    imaging_token: str = "not_applicable",
    engine_head: str = "",
    core_tools_count: int | None = None,
    total_tools_count: int | None = None,
    files: dict | None = None,
    age: float | None = None,
    sex: str = "",
    state_dir: str | Path | None = None,
    profile: str | None = None,
    profile_root: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """Embed or refresh a cryptographic `medcare-reconcile-chain.v1` JSON manifest (with body_sha256 & claim verification)."""
    if not records_commit or records_commit == "working-tree":
        raise ValueError("check6 forbids stamping reports with uncommitted 'working-tree' records")
    from . import profiles as prof_mod
    norm_prof = prof_mod.validate_slug(profile) if profile else None
    p = Path(html_path).resolve(strict=True)
    txt = p.read_text(encoding="utf-8")
    e_head = engine_head or engine_git_head()
    c_cnt = core_tools_count if core_tools_count is not None else len(probe.CORE_TOOLS)
    t_cnt = total_tools_count if total_tools_count is not None else (c_cnt + 6)
    rec_sha = compute_records_sha256(files) if files is not None else None

    old_m = _MANIFEST_TAG_RE.search(txt)
    if old_m:
        try:
            old_mf = json.loads(old_m.group(1))
        except Exception as exc:
            raise ValueError(f"{p.name} contains malformed existing manifest: {exc}") from exc
        if old_mf.get("profile") != norm_prof:
            raise ValueError(
                f"{p.name} is bound to profile {old_mf.get('profile')!r}, refusing to stamp for {norm_prof!r}"
            )
        if workspace_id and old_mf.get("workspace_id") and old_mf.get("workspace_id") != workspace_id:
            raise ValueError(f"{p.name} belongs to another workspace, refusing to stamp")
        if profile_root and old_mf.get("profile_root") and old_mf.get("profile_root") != profile_root:
            raise ValueError(f"{p.name} profile_root mismatch ({old_mf.get('profile_root')!r} != {profile_root!r})")
        if rec_sha and old_mf.get("records_sha256") and old_mf.get("records_commit") == records_commit and old_mf.get("records_sha256") != rec_sha:
            raise ValueError(f"{p.name} patient records_sha256 mismatch at commit {records_commit[:12]}, refusing to overwrite patient provenance")

    # Synchronize human-visible commit / engine stamps in footers if present
    txt = re.sub(r"commit=[0-9a-f]{8,40}(\.\.\.)?", f"commit={records_commit[:12]}...", txt)
    txt = re.sub(r"commit=working-tree", f"commit={records_commit[:16]}", txt)
    txt = re.sub(r"MedCare Engine v\d+\s*\([0-9a-f]{7,12}\)\s*·\s*\d+\s*Verified MCP Tools",
                 f"MedCare Engine v9 ({e_head[:7]}) · {t_cnt} Verified MCP Tools", txt)

    role_meta, role_err = _extract_explicit_report_role(txt)
    if role_err:
        raise ValueError(f"{p.name} has invalid medcare-track metadata: {role_err}")

    claims_cnt = 0
    src_claims_cnt = 0
    eff_files = files
    if eff_files is None and state_dir is not None:
        rec_p = Path(state_dir) / "records.json"
        if rec_p.is_file() and not rec_p.is_symlink():
            try:
                snap_d = json.loads(rec_p.read_text(encoding="utf-8"))
                if isinstance(snap_d.get("files"), dict):
                    eff_files = snap_d["files"]
            except Exception:
                pass
    if eff_files is not None:
        ledger = build_ground_truth_ledger(eff_files, records_commit, age=age, sex=sex, state_dir=state_dir)
        ver_claims, claim_errs = verify_html_claims_against_ledger(txt, ledger)
        if claim_errs:
            raise ValueError(f"{p.name} failed ground-truth claim reconciliation before stamping: {claim_errs}")
        claims_cnt = len(ver_claims)
        src_claims_cnt = sum(1 for c in ver_claims if c.get("kind") == "source")

    clean_body = _strip_manifest_block(txt)
    body_sha = _sha256_bytes(clean_body.encode("utf-8"))

    manifest = dict(
        schema=MANIFEST_SCHEMA,
        report_id=report_id,
        records_commit=records_commit,
        imaging_token=imaging_token or "not_applicable",
        engine_head=e_head,
        core_tools_count=c_cnt,
        total_tools_count=t_cnt,
        body_sha256=body_sha,
        claims_verified_count=claims_cnt,
        source_claims_verified_count=src_claims_cnt,
        stamped_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    if role_meta is not None:
        manifest["report_role"] = role_meta
    if rec_sha is not None:
        manifest["records_sha256"] = rec_sha
    if norm_prof is not None:
        manifest["profile"] = norm_prof
    if profile_root is not None:
        manifest["profile_root"] = profile_root
    if workspace_id is not None:
        manifest["workspace_id"] = workspace_id
    manifest["manifest_sha256"] = compute_manifest_hash(manifest)
    block = f'<script type="application/json" id="medcare-reconcile-manifest">\n{json.dumps(manifest, ensure_ascii=False, indent=2)}\n</script>'

    if "</body>" in clean_body:
        out_txt = clean_body.replace("</body>", f"{block}\n</body>", 1)
    else:
        out_txt = clean_body + "\n" + block + "\n"

    p.write_text(out_txt, encoding="utf-8")
    return manifest


# ==================== CHECK 1: 账理相符 ====================
def check1_conservation(
    files: dict,
    state_dir: str | Path | None = None,
    *,
    state_fd: int | None = None,
) -> dict:
    rows = clinical.load_all_labs(files)
    violations = []
    identities_checked = 0

    by_batch: dict[tuple[str, str], dict[str, dict]] = {}
    for r in rows:
        if r["specimen"] == "血液" and r["canonical"] and r["value"] is not None and r["status"] == "exact":
            by_batch.setdefault((r["date"], r["sample_time"]), {})[r["canonical"]] = r

    for (dt, tm), b in sorted(by_batch.items()):
        # 1. TBIL == DBIL + IBIL
        if all(k in b for k in ("tbil", "dbil", "ibil")):
            tb = clinical._to_umol_bilirubin(b["tbil"])
            db = clinical._to_umol_bilirubin(b["dbil"])
            ib = clinical._to_umol_bilirubin(b["ibil"])
            if tb is not None and db is not None and ib is not None:
                identities_checked += 1
                resid = abs(tb - (db + ib))
                tol = max(1.8, 0.04 * tb)
                if resid > tol:
                    violations.append(f"{dt} {tm} bilirubin conservation failed: TBIL({tb}) != DBIL({db}) + IBIL({ib}), residual={resid:.2f}")

        # 2. TP == ALB + GLB and A/G == ALB / GLB
        if all(k in b for k in ("tp", "alb", "glb")):
            tp = b["tp"]["harmonized_value"] or b["tp"]["value"]
            alb = clinical._to_gl_albumin(b["alb"])
            glb = b["glb"]["harmonized_value"] or b["glb"]["value"]
            if tp and alb and glb:
                identities_checked += 1
                resid_tp = abs(tp - (alb + glb))
                if resid_tp > 0.9:
                    violations.append(f"{dt} {tm} protein conservation failed: TP({tp}) != ALB({alb}) + GLB({glb}), residual={resid_tp:.2f}")
                if "ag_ratio" in b and glb > 0:
                    identities_checked += 1
                    ag_calc = alb / glb
                    ag_rec = b["ag_ratio"]["value"]
                    if abs(ag_calc - ag_rec) > 0.09:
                        violations.append(f"{dt} {tm} A/G ratio mismatch: ALB/GLB={ag_calc:.2f} vs recorded {ag_rec}")

        # 3. WBC == 5-part differential absolute sum
        if all(k in b for k in ("wbc", "neut", "lymph", "mono", "eos", "baso")):
            if all("10" in b[k]["primary_unit"] for k in ("wbc", "neut", "lymph", "mono", "eos", "baso")):
                identities_checked += 1
                diff_sum = sum(b[k]["value"] for k in ("neut", "lymph", "mono", "eos", "baso"))
                resid_wbc = abs(b["wbc"]["value"] - diff_sum)
                if resid_wbc > 0.30:
                    violations.append(f"{dt} {tm} WBC 5-diff sum mismatch: WBC={b['wbc']['value']} vs sum={diff_sum:.2f}")

    # 4. Drain cumulative non-summation check
    vitals = clinical._read_optional_csv(files, "records/vitals_io.csv")
    events = clinical._read_optional_csv(files, "records/events.csv")
    surv = clinical.evaluate_postop_drain_surveillance(vitals, rows, events)
    for ch in surv["drain_channels"]:
        for day in ch["daily_trajectory"]:
            if day["effective_24h_or_peak_cum_ml"] is not None and day["effective_24h_or_peak_cum_ml"] < 0:
                violations.append(f"negative drain volume on {day['date']} in {ch['tube']}")

    # 5. 3D Couinaud Segmental Volume Sum Conservation (if cached)
    seg_checks = 0
    has_ts_dir = False
    if state_fd is not None:
        try:
            ts_st = os.stat("totalseg", dir_fd=state_fd, follow_symlinks=False)
            if stat.S_ISLNK(ts_st.st_mode):
                violations.append("symlink forbidden at state/totalseg")
            else:
                has_ts_dir = stat.S_ISDIR(ts_st.st_mode)
        except FileNotFoundError:
            has_ts_dir = False
    elif state_dir:
        sdir_cand = Path(state_dir) / "totalseg"
        has_ts_dir = not sdir_cand.is_symlink() and sdir_cand.is_dir() and os.access(sdir_cand, os.R_OK)

    if has_ts_dir and state_dir:
        sdir = Path(state_dir) / "totalseg"
        if os.access(sdir, os.R_OK):
            import SimpleITK as sitk
            for sub in sorted(sdir.rglob("*_liver_segments*")):
                if not sub.is_dir():
                    continue
                seg_files = sorted(sub.glob("liver_segment_*.nii.gz"))
                if len(seg_files) >= 2:
                    vols = []
                    for sf in seg_files:
                        im = sitk.ReadImage(str(sf))
                        sp = im.GetSpacing()
                        cnt = int((sitk.GetArrayViewFromImage(im) > 0).sum())
                        vols.append(cnt * float(sp[0] * sp[1] * sp[2]) / 1000.0)
                    tot_v = sum(vols)
                    if tot_v > 0:
                        pct_sum = sum(round(v / tot_v * 100.0, 2) for v in vols)
                        seg_checks += 1
                        if abs(pct_sum - 100.0) > 0.5:
                            violations.append(f"segmental fraction sum {pct_sum}% != 100% in {sub.name}")

    return dict(
        principle="check1_conservation (账理相符)",
        verdict="PASS" if not violations else "FAIL",
        biochemical_identities_verified=identities_checked,
        drain_channels_verified=surv["drain_channels_count"],
        liver_segment_partitions_verified=seg_checks,
        violations=violations,
    )


def load_engine_repo_snapshot(
    *,
    eng_fd: int | None = None,
) -> tuple[dict[str, bytes], list[str], list[str]]:
    from . import packs, planner

    skip_d = frozenset({".git", ".venv", "venv", "__pycache__", "build", "dist"})
    close_fd = False
    fd = eng_fd
    if fd is None:
        fd = packs._open_dir_fd_strict_nofollow(ENGINE_ROOT, create=False)
        close_fd = True
    try:
        reg_files, symlinks, irregulars = planner.scan_tree_at_fd(fd, "", skip_dirs=skip_d)
        blobs: dict[str, bytes] = {}
        for rel_p in reg_files:
            if rel_p.endswith(".egg-info") or any(seg.endswith(".egg-info") for seg in Path(rel_p).parts):
                continue
            raw_b = planner.read_rel_bytes_at_fd(fd, ENGINE_ROOT, rel_p, max_bytes=32_000_000)
            if raw_b is not None:
                blobs[rel_p] = raw_b
        return blobs, symlinks, irregulars
    finally:
        if close_fd and fd is not None:
            os.close(fd)


# ==================== CHECK 2: 账构相符 ====================
def check2_architecture(
    repo_blobs: dict[str, bytes] | None = None,
    *,
    eng_fd: int | None = None,
    repo_symlinks: list[str] | None = None,
    repo_irregulars: list[str] | None = None,
) -> dict:
    import ast

    violations = []
    gpu_pkg_word = "totalseg" + "mentator"
    torch_imp_word = "import " + "torch"
    forbidden_gpu_roots = {"to" + "rch", gpu_pkg_word, "cupy", "triton", "pycuda"}
    pem_hdr = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    rsa_hdr = "-----BEGIN " + "PRIVATE KEY-----"

    if repo_blobs is None:
        blobs, symlinks, irregulars = load_engine_repo_snapshot(eng_fd=eng_fd)
    else:
        blobs = repo_blobs
        symlinks = list(repo_symlinks or [])
        irregulars = list(repo_irregulars or [])

    for sym_rel in symlinks:
        if sym_rel.startswith("src/medcare_engine/"):
            violations.append(f"symlink forbidden in VM Core directory: {Path(sym_rel).name}")
        violations.append(f"symlink forbidden in engine repo: {sym_rel}")
    for irr_rel in irregulars:
        violations.append(f"non-regular file forbidden in engine repo: {irr_rel}")

    # 1. Pure VM-Core zero-GPU coupling (literal + AST import graph check from pinned blobs)
    core_rels = sorted(
        rel for rel in blobs
        if rel.startswith("src/medcare_engine/") and "/" not in rel[len("src/medcare_engine/"):] and rel.endswith(".py")
    )
    for rel in core_rels:
        fname = Path(rel).name
        src_txt = blobs[rel].decode("utf-8", errors="replace")
        low = src_txt.lower()
        if gpu_pkg_word in low or torch_imp_word in low:
            violations.append(f"GPU dependency leaked into VM Core file: {fname}")
            continue
        try:
            tree = ast.parse(src_txt, filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0].lower() in forbidden_gpu_roots:
                            violations.append(f"AST GPU import '{alias.name}' leaked into VM Core file: {fname}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".")[0].lower() in forbidden_gpu_roots:
                        violations.append(f"AST GPU from-import '{node.module}' leaked into VM Core file: {fname}")
        except SyntaxError as exc:
            violations.append(f"syntax error in VM Core file {fname}: {exc}")

    # 2. Zero-PHI & zero private LAN IP / private key / DICOM binary in engine repository (reusing pinned blobs)
    scanned_files = 0
    for rel, raw in sorted(blobs.items()):
        scanned_files += 1
        if len(raw) >= 132 and raw[128:132] == b"DICM":
            violations.append(f"raw DICOM binary found in engine repo: {rel}")
            continue
        p_rel = Path(rel)
        if p_rel.name in ("test_engine.py", "reconcile.py") or p_rel.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
            continue
        txt = raw.decode("utf-8", errors="replace")
        if pem_hdr in txt or rsa_hdr in txt:
            violations.append(f"private key block found in {rel}")
        if _LAN_IP_RE.search(txt):
            violations.append(f"hardcoded private LAN IP found in {rel}")

    # 3. GPU Worker Zero-Silent-Fallback check (reusing pinned worker blob)
    worker_raw = blobs.get("plugins/gpu/medcare_gpu_plugin/worker.py")
    zero_fallback_ok = False
    if worker_raw is not None:
        w_txt = worker_raw.decode("utf-8", errors="replace")
        zero_fallback_ok = 'dev = "cpu"' not in w_txt and "Zero-Fallback gate" in w_txt
        if not zero_fallback_ok:
            violations.append("GPU worker.py violates Zero-Silent-Fallback (contains silent CPU fallback or lacks Zero-Fallback gate)")
    else:
        violations.append("missing plugins/gpu/medcare_gpu_plugin/worker.py")

    return dict(
        principle="check2_architecture (账构相符)",
        verdict="PASS" if not violations else "FAIL",
        vm_core_modules_checked=len(core_rels),
        repo_files_scanned=scanned_files,
        zero_silent_fallback_enforced=zero_fallback_ok,
        violations=violations,
    )


# ==================== CHECK 3: 账码相符 ====================
def check3_code_coverage(state_dir: str | Path | None = None, enabled_plugins: list[str] | None = None) -> dict:
    from . import server
    violations = []
    old_env = os.environ.get("MEDCARE_PLUGINS")
    try:
        os.environ["MEDCARE_PLUGINS"] = ",".join(enabled_plugins) if enabled_plugins else "off"
        srv = server.build_mcp_server()
        reg_tools = set(srv._tool_manager._tools.keys())
    finally:
        if old_env is None:
            os.environ.pop("MEDCARE_PLUGINS", None)
        else:
            os.environ["MEDCARE_PLUGINS"] = old_env

    avail = plugin_loader.discover_plugins()
    expected = set(probe.CORE_TOOLS)
    for pname in (enabled_plugins or []):
        if pname in avail:
            expected.update(avail[pname].get("tools", []))

    if reg_tools != expected:
        violations.append(f"MCP registered tools mismatch: missing={sorted(expected - reg_tools)}, extra={sorted(reg_tools - expected)}")

    rounds_checked = 0
    if state_dir:
        rdb = Path(state_dir) / "rounds.sqlite"
        if rdb.is_file() and os.access(rdb, os.R_OK):
            with sqlite3.connect(rdb) as c:
                has_jobs = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
                if has_jobs:
                    for rname, tot in c.execute("SELECT run, total FROM jobs").fetchall():
                        grid_sum = c.execute("SELECT COALESCE(SUM(n), 0) FROM pages WHERE run=? AND mode='grid'", (rname,)).fetchone()[0]
                        rounds_checked += 1
                        if tot != grid_sum:
                            violations.append(f"review run {rname} grid denominator mismatch: jobs.total={tot} vs sum(grid.n)={grid_sum}")

    return dict(
        principle="check3_code_coverage (账码相符)",
        verdict="PASS" if not violations else "FAIL",
        core_tools_expected=len(probe.CORE_TOOLS),
        registered_tools_count=len(reg_tools),
        coverage_pct=round(len(reg_tools & expected) / max(len(expected), 1) * 100.0, 2),
        review_runs_checked=rounds_checked,
        violations=violations,
    )


# ==================== CHECK 4: 账署相符 ====================
def check4_deployment_parity(
    patient_dir: str | Path | None = None,
    install_dest: str | Path | None = None,
    vm_config: str | Path | None = None,
    bot_soul: str | Path | None = None,
    profile: str | None = None,
) -> dict:
    violations = []
    checks_done = {}

    from . import profiles as prof_mod, site_config
    cfg_dict = None
    cfg_load_failed = False
    has_explicit_cfg = bool(vm_config or os.environ.get("MEDCARE_VM_CONFIG", "").strip())
    eff_vm_cfg_path = site_config.resolve_vm_config_path(install_dest, vm_config) if (install_dest or has_explicit_cfg) else None
    if eff_vm_cfg_path is not None:
        try:
            cfg_dict = site_config.load_vm_config(
                eff_vm_cfg_path, allow_privilege_escalation=True, interactive_sudo=False
            )
            if cfg_dict is None and vm_config:
                raise FileNotFoundError(f"VM config not found: {eff_vm_cfg_path}")
        except Exception as exc:
            cfg_load_failed = True
            violations.append(f"VM config validation failed at {eff_vm_cfg_path}: {exc}")
    # 1. Check SOUL.md template tool count contract
    tpl_soul = ENGINE_ROOT / "templates/orca-bot/SOUL.md"
    n_core = len(probe.CORE_TOOLS)
    if tpl_soul.is_file():
        stxt = tpl_soul.read_text(encoding="utf-8")
        if f"{n_core}" not in stxt:
            violations.append(f"templates/orca-bot/SOUL.md does not declare current {n_core} VM-Core tool count")
        checks_done["template_soul_contract"] = "checked"

    if bot_soul and Path(bot_soul).is_file():
        btxt = Path(bot_soul).read_text(encoding="utf-8")
        if f"{n_core}" not in btxt:
            violations.append(f"live bot SOUL.md ({bot_soul}) tool count out of sync with {n_core} VM-Core tools")
        checks_done["live_bot_soul_contract"] = "checked"

    # 2. Installed runtime SHA-256 parity (when install_dest provided)
    if install_dest:
        dest = Path(install_dest)
        mismatched = []
        compared = 0
        for src_f in sorted((ENGINE_ROOT / "src/medcare_engine").glob("*.py")):
            dst_f = dest / "src/medcare_engine" / src_f.name
            try:
                b_dst = _read_bytes_cli(dst_f)
                compared += 1
                if _sha256_bytes(src_f.read_bytes()) != _sha256_bytes(b_dst):
                    mismatched.append(f"src/medcare_engine/{src_f.name}")
            except Exception as exc:
                mismatched.append(f"src/medcare_engine/{src_f.name} ({exc})")
        for src_f in sorted((ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin").glob("*.py")):
            dst_f = dest / "plugins/gpu/medcare_gpu_plugin" / src_f.name
            try:
                b_dst = _read_bytes_cli(dst_f)
                compared += 1
                if _sha256_bytes(src_f.read_bytes()) != _sha256_bytes(b_dst):
                    mismatched.append(f"plugins/gpu/{src_f.name}")
            except Exception as exc:
                mismatched.append(f"plugins/gpu/{src_f.name} ({exc})")
        try:
            b_srv = site_config.read_service_file(
                dest / "serve", allow_privilege_escalation=True, interactive_sudo=False
            )
            if b_srv is not None:
                compared += 1
                if _sha256_bytes((ENGINE_ROOT / "scripts/serve.sh").read_bytes()) != _sha256_bytes(b_srv):
                    mismatched.append("serve")
        except Exception as exc:
            mismatched.append(f"serve ({exc})")
        checks_done["installed_files_compared"] = compared
        if mismatched:
            violations.append(f"installed runtime SHA-256 drift at {dest}: {mismatched}")

        # 2b. Always verify launcher-served snapshot & routing provenance on install_dest (even without patient_dir)
        served_prof = None
        served_rec = None
        served_obj = None
        if not cfg_load_failed:
            try:
                served_prof, served_rec, _ = prof_mod.resolve_vm_runtime(
                    dest,
                    vm_config_dict=(cfg_dict or {}),
                    explicit_profile=profile,
                    allow_privilege_escalation=True,
                    interactive_sudo=False,
                )
                checks_done["served_records_path"] = str(served_rec)
                rec_raw = _read_bytes_cli(served_rec)
                served_obj = json.loads(rec_raw.decode("utf-8"))
                prof_mod.verify_vm_snapshot_provenance(
                    served_obj,
                    dest,
                    served_prof,
                    str(served_rec),
                    allow_privilege_escalation=True,
                    interactive_sudo=False,
                )
                checks_done["published_records_commit"] = served_obj.get("commit")
                if served_prof is not None:
                    checks_done["published_records_profile"] = served_prof
            except Exception as exc:
                violations.append(f"served snapshot provenance check failed at {dest}: {exc}")

        # 2c. When patient_dir Git checkout is also provided, verify parity against patient Git HEAD & workspace
        if patient_dir and (Path(patient_dir) / ".git").exists() and not cfg_load_failed:
            try:
                repo_root = sync.patient_root(patient_dir)
                git_head = sync.head(repo_root)
                sel = prof_mod.effective_selector(profile)
                cfg_prof = prof_mod.validate_slug(str(cfg_dict["profile"])) if (cfg_dict and cfg_dict.get("profile")) else None
                if sel is not None and cfg_prof is not None and sel != cfg_prof:
                    raise ValueError(f"profile selector {sel!r} disagrees with VM config profile {cfg_prof!r}")
                eff_prof, rel_root = prof_mod.resolve_profile_in_git(
                    repo_root, git_head, sel or cfg_prof, reject_untracked_disk_manifest=True, use_env=False
                )
            except Exception as exc:
                violations.append(f"unable to resolve profile against patient Git HEAD: {exc}")
                eff_prof = None
                rel_root = "."
                git_head = None
            if git_head is not None:
                raw_rec_path = (dest / "profiles" / eff_prof / "records.json") if eff_prof else (dest / "records.json")
                try:
                    rec_path = raw_rec_path.resolve(strict=False)
                    if served_prof != eff_prof or served_rec != rec_path:
                        violations.append(
                            f"launcher serve target ({served_prof!r} -> {served_rec}) disagrees with refreshed target ({eff_prof!r} -> {rec_path})"
                        )
                    elif served_obj is not None:
                        prof_mod.verify_vm_snapshot_provenance(
                            served_obj,
                            dest,
                            eff_prof,
                            str(rec_path),
                            expected_profile_root=rel_root,
                            expected_workspace_id=(prof_mod.workspace_id_for(repo_root) if eff_prof else None),
                            allow_privilege_escalation=True,
                            interactive_sudo=False,
                        )
                        if served_obj.get("commit") != git_head:
                            violations.append(f"published {rec_path} commit ({served_obj.get('commit')}) != patient Git HEAD ({git_head})")
                except (OSError, RuntimeError, Exception) as exc:
                    violations.append(f"unable to verify {raw_rec_path} against patient Git HEAD: {exc}")

    # 3. Remote GPU Worker SHA-256 parity (when vm_config has gpu ssh enabled)
    if cfg_dict and "gpu" in (cfg_dict.get("plugins") or []):
        try:
            cfg = cfg_dict
            if "gpu" in (cfg.get("plugins") or []):
                import sys
                gpu_dir = str(ENGINE_ROOT / "plugins/gpu")
                if gpu_dir not in sys.path:
                    sys.path.insert(0, gpu_dir)
                from medcare_gpu_plugin import client as gpu_client
                gcfg = (cfg.get("plugin_configs") or {}).get("gpu") or {}
                # If key is owned by mcview and current operator has sudo privileges, run status via sudo -u mcview if needed
                try:
                    st = gpu_client.status(gcfg)
                except Exception:
                    out = subprocess.check_output([
                        "sudo", "-n", "-u", "mcview",
                        str(Path(install_dest or "/opt/medcare") / "venv/bin/python"),
                        "-c",
                        f"import json, sys; sys.path.insert(0, {json.dumps(str(Path(install_dest or '/opt/medcare') / 'src'))}); sys.path.insert(0, {json.dumps(str(Path(install_dest or '/opt/medcare') / 'plugins/gpu'))}); from medcare_gpu_plugin import client; print(json.dumps(client.status({json.dumps(gcfg)})))"
                    ], timeout=25)
                    st = json.loads(out.decode("utf-8"))
                local_w_sha = _sha256_bytes((ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin/worker.py").read_bytes())
                rem_w_sha = st.get("worker_sha256")
                checks_done["local_worker_sha256"] = local_w_sha
                checks_done["remote_worker_sha256"] = rem_w_sha
                if rem_w_sha != local_w_sha:
                    violations.append(f"remote GPU worker.py SHA-256 ({rem_w_sha}) != repo worker.py SHA-256 ({local_w_sha})")
        except Exception as exc:
            violations.append(f"GPU worker parity check failed: {exc}")

    return dict(
        principle="check4_deployment_parity (账署相符)",
        verdict="PASS" if not violations else "FAIL",
        details=checks_done,
        violations=violations,
    )


# ==================== CHECK 5: 账实相符 ====================
def check5_empirical_ground_truth(
    files: dict,
    commit: str,
    state_dir: str | Path | None = None,
    token: str = "",
    age: float | None = None,
    sex: str = "",
) -> dict:
    violations = []
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex)
    rows = clinical.load_all_labs(files)
    empirical_checks = []

    # 1. Calculated eGFR vs hospital-printed eGFR (if both available on latest date)
    calc_egfr = (cov["calculators"].get("renal_and_dosing") or {}).get("ckd_epi_2021_egfr_ml_min_173m2")
    printed_egfr_rows = [r for r in rows if r["specimen"] == "血液" and r["canonical"] == "egfr" and r["value"] is not None]
    if calc_egfr is not None and printed_egfr_rows:
        p_egfr = printed_egfr_rows[-1]["value"]
        diff_egfr = round(abs(calc_egfr - p_egfr), 2)
        empirical_checks.append({"metric": "eGFR_calculated_vs_printed", "calculated": calc_egfr, "printed": p_egfr, "abs_diff": diff_egfr})
        if diff_egfr > 15.0:
            violations.append(f"calculated CKD-EPI eGFR ({calc_egfr}) diverges >15 from printed eGFR ({p_egfr})")

    # 2. Cross-modality CT vs MR Couinaud Left-Lobe FLR% & Bilateral Kidney Ratio (if cached)
    if state_dir and token:
        tdir = Path(state_dir) / "totalseg" / token
        if tdir.is_dir() and os.access(tdir, os.R_OK):
            import SimpleITK as sitk

            def _seg_vols(sub_p: Path, only_stems: set[str] | None = None) -> dict[str, float]:
                res = {}
                for mp in sorted(sub_p.glob("*.nii.gz")):
                    stem = mp.name[:-7]
                    if only_stems is not None and stem not in only_stems:
                        continue
                    im = sitk.ReadImage(str(mp))
                    sp = im.GetSpacing()
                    cnt = int((sitk.GetArrayViewFromImage(im) > 0).sum())
                    if cnt > 0:
                        res[stem] = cnt * float(sp[0] * sp[1] * sp[2]) / 1000.0
                return res

            ct_ls = [d for d in tdir.glob("*_liver_segments") if not d.name.endswith("_mr")]
            mr_ls = list(tdir.glob("*_liver_segments_mr"))
            if ct_ls and mr_ls:
                v_ct = _seg_vols(ct_ls[0])
                v_mr = _seg_vols(mr_ls[0])
                if v_ct and v_mr:
                    flr_ct = sum(v for k, v in v_ct.items() if any(t in k for t in ("_1", "_2", "_3", "_4"))) / sum(v_ct.values()) * 100.0
                    flr_mr = sum(v for k, v in v_mr.items() if any(t in k for t in ("_1", "_2", "_3", "_4"))) / sum(v_mr.values()) * 100.0
                    diff_flr = round(abs(flr_ct - flr_mr), 2)
                    empirical_checks.append({"metric": "cross_modal_left_lobe_flr_pct", "ct_pct": round(flr_ct, 1), "mr_pct": round(flr_mr, 1), "abs_diff_pct": diff_flr})
                    if diff_flr > 6.0:
                        violations.append(f"CT vs MR left-lobe FLR% divergence {diff_flr}% > 6.0%")

            ct_tot = [d for d in tdir.glob("*_total") if not d.name.endswith("_mr")]
            mr_tot = list(tdir.glob("*_total_mr"))
            if ct_tot and mr_tot:
                vt_c = _seg_vols(ct_tot[0], only_stems={"kidney_left", "kidney_right"})
                vt_m = _seg_vols(mr_tot[0], only_stems={"kidney_left", "kidney_right"})
                if all(k in vt_c for k in ("kidney_left", "kidney_right")) and all(k in vt_m for k in ("kidney_left", "kidney_right")):
                    kr_c = vt_c["kidney_left"] / vt_c["kidney_right"]
                    kr_m = vt_m["kidney_left"] / vt_m["kidney_right"]
                    diff_kr = round(abs(kr_c - kr_m), 3)
                    empirical_checks.append({"metric": "cross_modal_kidney_LR_ratio", "ct_ratio": round(kr_c, 3), "mr_ratio": round(kr_m, 3), "abs_diff": diff_kr})
                    if diff_kr > 0.20:
                        violations.append(f"CT vs MR kidney L/R ratio divergence {diff_kr} > 0.20")

    return dict(
        principle="check5_empirical_ground_truth (账实相符)",
        verdict="PASS" if not violations else "FAIL",
        empirical_comparisons=empirical_checks,
        violations=violations,
    )


# ==================== HTML LAYOUT & TYPESETTING AUDIT ====================
def audit_html_layout(
    target_path: str | Path,
    browser_cjk: bool = False,
    max_printable_px: int = 1054,
    zero_layer: bool = False,
) -> dict:
    """Audit medical HTML deliverables for Zero-Layer Flat Paper compliance (no modals,
    lightboxes, tabs, collapsibles, or click-to-reveal handlers), SVG XML validity,
    invalid SVG height='auto', vertical SVG text collisions, print-color preservation,
    and (optionally) real-CJK headless browser DOM/SVG getBBox() overlaps and overflows."""
    import xml.etree.ElementTree as ET
    from html.parser import HTMLParser

    tp = Path(target_path).resolve()
    html_files = [tp] if tp.is_file() else sorted(p for p in tp.glob("*.html") if p.is_file())
    if not html_files:
        return dict(verdict="FAIL", files_checked=0, reports=[], violations=[f"no .html files found at {tp}"])

    violations = []
    reports = []
    svg_re = re.compile(r"<svg[\s\S]*?</svg>", re.IGNORECASE)
    bad_svg_h_re = re.compile(r"<svg[^>]*\bheight\s*=\s*['\"]auto['\"]", re.IGNORECASE)
    onclick_re = re.compile(r"\bonclick\s*=", re.IGNORECASE)
    details_re = re.compile(r"<\s*(?:details|summary)\b", re.IGNORECASE)
    exec_script_re = re.compile(r"<script(?![^>]*type\s*=\s*['\"]application/json['\"])[^>]*>", re.IGNORECASE)
    multilayer_cls_re = re.compile(r"class\s*=\s*['\"][^'\"]*\b(?:lightbox|modal|tab-pane|topbar)\b", re.IGNORECASE)

    for hp in html_files:
        txt = hp.read_text(encoding="utf-8")
        file_issues = []
        parser = HTMLParser()
        parser.feed(txt)

        if ('class="sheet"' in txt or 'class="paper"' in txt) and "print-color-adjust" not in txt:
            file_issues.append("missing print-color-adjust: exact for print fidelity")
        if bad_svg_h_re.search(txt):
            file_issues.append("invalid SVG attribute height='auto' (use CSS style='width:100%;height:auto;display:block;')")

        if zero_layer:
            if onclick_re.search(txt):
                file_issues.append("zero-layer violation: found onclick= handler (all content must be flat & visible without clicks)")
            if details_re.search(txt):
                file_issues.append("zero-layer violation: found <details>/<summary> collapsible tag")
            if exec_script_re.search(txt):
                file_issues.append("zero-layer violation: found executable <script> block (only inert application/json manifest allowed)")
            if multilayer_cls_re.search(txt):
                file_issues.append("zero-layer violation: found multi-layer UI component (.lightbox / .modal / .tab-pane / .topbar)")

        svgs = svg_re.findall(txt)
        for si, sblock in enumerate(svgs):
            try:
                root = ET.fromstring(sblock)
            except Exception as exc:
                file_issues.append(f"svg[{si}] XML parse error: {exc}")
                continue
            t_nodes = []
            for el in root.iter():
                tag = el.tag.split("}")[-1]
                if tag == "text":
                    try:
                        tx = float(el.attrib.get("x", "0"))
                        ty = float(el.attrib.get("y", "0"))
                        fs = float(re.sub(r"[^0-9.]", "", el.attrib.get("font-size", "10")) or 10.0)
                        anc = el.attrib.get("text-anchor", "start")
                        label = "".join(el.itertext()).strip()
                        if label:
                            t_nodes.append((tx, ty, fs, anc, label))
                    except ValueError:
                        pass
            for i in range(len(t_nodes)):
                for j in range(i + 1, len(t_nodes)):
                    x1, y1, fs1, a1, l1 = t_nodes[i]
                    x2, y2, fs2, a2, l2 = t_nodes[j]
                    if a1 == a2 and abs(x1 - x2) < 6.0 and 0 < abs(y1 - y2) < max(fs1, fs2) * 1.32:
                        file_issues.append(f"svg[{si}] vertical text collision: '{l1}' (y={y1}) vs '{l2}' (y={y2})")

        for fi in file_issues:
            violations.append(f"{hp.name}: {fi}")
        reports.append(dict(file=hp.name, svgs_checked=len(svgs), static_issues=file_issues))

    if browser_cjk and html_files:
        import http.server, shutil, socketserver, tempfile, threading
        cjk_reg = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
        cjk_bold = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
        orca_bin = os.environ.get("ORCA_CLI_COMMAND", "orca")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            a4_files = [hp for hp in html_files if any(k in hp.read_text(encoding="utf-8") for k in ('class="sheet"', 'class="paper"'))]
            for hp in a4_files:
                shutil.copy(hp, tdir / hp.name)
            has_font = cjk_reg.is_file()
            if has_font:
                os.symlink(cjk_reg, tdir / "cjk-reg.ttc")
                os.symlink(cjk_bold if cjk_bold.is_file() else cjk_reg, tdir / "cjk-bold.ttc")

            class _Quiet(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **kw):
                    super().__init__(*a, directory=str(tdir), **kw)
                def log_message(self, *a):
                    pass

            if a4_files:
                srv = socketserver.TCPServer(("127.0.0.1", 0), _Quiet)
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                tab_id = None
                try:
                    cr = json.loads(subprocess.check_output([orca_bin, "tab", "create", "--headless", "--url", "about:blank", "--json"], text=True, timeout=15))
                    tab_id = cr["result"]["browserPageId"]
                    font_js = (
                        "const f1=new FontFace('CJKCheck','url(/cjk-reg.ttc)',{weight:'400'});"
                        "const f2=new FontFace('CJKCheck','url(/cjk-bold.ttc)',{weight:'700'});"
                        "await f1.load();await f2.load();document.fonts.add(f1);document.fonts.add(f2);"
                        "const st=document.createElement('style');"
                        "st.textContent='*,svg text{font-family:CJKCheck,sans-serif!important;}';"
                        "document.head.appendChild(st);await document.fonts.ready;"
                    ) if has_font else ""
                    eval_js = f"""(async()=>{{
                      {font_js}
                      const iss=[];
                      const sheets=Array.from(document.querySelectorAll('.sheet')).map((el,i)=>{{
                        const ih=Math.round(el.firstElementChild.getBoundingClientRect().height+el.lastElementChild.getBoundingClientRect().height+10);
                        if(ih>{max_printable_px}) iss.push(`page ${{i+1}} innerPrintH=${{ih}}px > {max_printable_px}px`);
                        return {{page:i+1,innerPrintH:ih}};
                      }});
                      document.querySelectorAll('svg').forEach((svg,si)=>{{
                        const vb=svg.viewBox.baseVal; if(!vb||!vb.width) return;
                        const bxs=Array.from(svg.querySelectorAll('text')).map(t=>{{const b=t.getBBox();return {{t:t.textContent.trim(),x:b.x,y:b.y,r:b.x+b.width,btm:b.y+b.height}};}});
                        bxs.forEach(b=>{{if(b.x<-1||b.y<-1||b.r>vb.width+1||b.btm>vb.height+1) iss.push(`svg[${{si}}] out-of-viewBox: ${{b.t}}`);}});
                        for(let i=0;i<bxs.length;i++) for(let j=i+1;j<bxs.length;j++){{
                          const a=bxs[i],b=bxs[j];
                          if(a.x<b.r-1&&a.r>b.x+1&&a.y<b.btm-1&&a.btm>b.y+1) iss.push(`svg[${{si}}] bbox overlap: '${{a.t}}' vs '${{b.t}}'`);
                        }}
                      }});
                      document.querySelectorAll('*').forEach(el=>{{
                        if(!el.ownerSVGElement&&el.tagName.toLowerCase()!=='svg'&&el.scrollWidth>el.clientWidth+2&&getComputedStyle(el).overflowX!=='hidden'&&el.tagName!=='HTML'&&el.tagName!=='BODY')
                          iss.push(`horiz_overflow on ${{el.tagName}}.${{el.className}} (${{el.scrollWidth}}>${{el.clientWidth}})`);
                      }});
                      document.querySelectorAll('.doc-header,.doc-head,.paper-head,.step-head,.sec-bar,.sec-head,.q-top,.sum-head,.page-foot,.foot,.paper-foot').forEach(bar=>{{
                        const ch=Array.from(bar.children);
                        if(ch.length===2){{
                          const g=Math.round(ch[1].getBoundingClientRect().left-ch[0].getBoundingClientRect().right);
                          if(g<8) iss.push(`flex_collision on .${{bar.className}} (gap=${{g}}px)`);
                        }}
                      }});
                      if({1 if zero_layer else 0}){{
                        document.querySelectorAll('*').forEach(el=>{{
                          const cs=getComputedStyle(el);
                          if(cs.display==='none'&&el.tagName!=='SCRIPT'&&el.tagName!=='STYLE'&&el.tagName!=='HEAD'&&el.tagName!=='META'&&el.tagName!=='TITLE')
                            iss.push(`zero_layer hidden element ${{el.tagName}}.${{el.className}}`);
                        }});
                      }}
                      return {{sheets,iss}};
                    }})()"""
                    for hp in a4_files:
                        subprocess.check_output([orca_bin, "goto", "--page", tab_id, "--url", f"http://127.0.0.1:{port}/{hp.name}"], text=True, timeout=15)
                        raw_ev = subprocess.check_output([orca_bin, "eval", "--page", tab_id, "--expression", eval_js], text=True, timeout=30).strip()
                        ev = json.loads(raw_ev)
                        for bi in ev["iss"]:
                            violations.append(f"{hp.name} [browser-cjk]: {bi}")
                        for r in reports:
                            if r["file"] == hp.name:
                                r["browser_sheets"] = ev["sheets"]
                                r["browser_issues"] = ev["iss"]
                finally:
                    if tab_id:
                        subprocess.run([orca_bin, "tab", "close", "--page", tab_id], capture_output=True, timeout=10)
                    srv.shutdown()

    return dict(
        verdict="PASS" if not violations else "FAIL",
        files_checked=len(html_files),
        browser_cjk_enabled=browser_cjk,
        max_printable_px=max_printable_px,
        reports=reports,
        violations=violations,
    )


def audit_html_layout_map(
    html_texts: dict[str, str],
    *,
    zero_layer: bool = False,
) -> dict:
    import xml.etree.ElementTree as ET
    from html.parser import HTMLParser

    violations: list[str] = []
    reports: list[dict] = []
    svg_re = re.compile(r"<svg[\s\S]*?</svg>", re.IGNORECASE)
    bad_svg_h_re = re.compile(r"<svg[^>]*\bheight\s*=\s*['\"]auto['\"]", re.IGNORECASE)
    onclick_re = re.compile(r"\bonclick\s*=", re.IGNORECASE)
    details_re = re.compile(r"<\s*(?:details|summary)\b", re.IGNORECASE)
    exec_script_re = re.compile(r"<script(?![^>]*type\s*=\s*['\"]application/json['\"])[^>]*>", re.IGNORECASE)
    multilayer_cls_re = re.compile(r"class\s*=\s*['\"][^'\"]*\b(?:lightbox|modal|tab-pane|topbar)\b", re.IGNORECASE)

    for fname, txt in sorted(html_texts.items()):
        file_issues: list[str] = []
        parser = HTMLParser()
        parser.feed(txt)

        if ('class="sheet"' in txt or 'class="paper"' in txt) and "print-color-adjust" not in txt:
            file_issues.append("missing print-color-adjust: exact for print fidelity")
        if bad_svg_h_re.search(txt):
            file_issues.append("invalid SVG attribute height='auto' (use CSS style='width:100%;height:auto;display:block;')")

        if zero_layer or ('class="paper"' in txt):
            if onclick_re.search(txt):
                file_issues.append("zero-layer violation: found onclick= handler (all content must be flat & visible without clicks)")
            if details_re.search(txt):
                file_issues.append("zero-layer violation: found <details>/<summary> collapsible tag")
            if exec_script_re.search(txt):
                file_issues.append("zero-layer violation: found executable <script> block (only inert application/json manifest allowed)")
            if multilayer_cls_re.search(txt):
                file_issues.append("zero-layer violation: found multi-layer UI component (.lightbox / .modal / .tab-pane / .topbar)")

        svgs = svg_re.findall(txt)
        for si, sblock in enumerate(svgs):
            try:
                root = ET.fromstring(sblock)
            except Exception as exc:
                file_issues.append(f"svg[{si}] XML parse error: {exc}")
                continue
            t_nodes = []
            for el in root.iter():
                tag = el.tag.split("}")[-1]
                if tag == "text":
                    try:
                        tx = float(el.attrib.get("x", "0"))
                        ty = float(el.attrib.get("y", "0"))
                        fs = float(re.sub(r"[^0-9.]", "", el.attrib.get("font-size", "10")) or 10.0)
                        anc = el.attrib.get("text-anchor", "start")
                        label = "".join(el.itertext()).strip()
                        if label:
                            t_nodes.append((tx, ty, fs, anc, label))
                    except ValueError:
                        pass
            for i in range(len(t_nodes)):
                for j in range(i + 1, len(t_nodes)):
                    x1, y1, fs1, a1, l1 = t_nodes[i]
                    x2, y2, fs2, a2, l2 = t_nodes[j]
                    if a1 == a2 and abs(x1 - x2) < 6.0 and 0 < abs(y1 - y2) < max(fs1, fs2) * 1.32:
                        file_issues.append(f"svg[{si}] vertical text collision: '{l1}' (y={y1}) vs '{l2}' (y={y2})")

        for fi in file_issues:
            violations.append(f"{fname}: {fi}")
        reports.append(dict(file=fname, svgs_checked=len(svgs), static_issues=file_issues))

    return dict(
        verdict="PASS" if not violations else "FAIL",
        files_checked=len(html_texts),
        reports=reports,
        violations=violations,
    )


def check6_report_manifests_map(
    html_texts: dict[str, str],
    *,
    expected_commit: str,
    expected_token: str = "",
    expected_engine_head: str = "",
    files: dict | None = None,
    age: float | None = None,
    sex: str = "",
    state_dir: str | Path | None = None,
    state_fd: int | None = None,
    catalog_bytes: bytes | None = None,
    ledger: dict | None = None,
    expected_profile: str | None = None,
    expected_profile_root: str | None = None,
    expected_workspace_id: str | None = None,
    require_records_sha: bool = False,
    require_case_binding: bool = False,
) -> dict:
    from . import profiles as prof_mod
    norm_exp_prof = prof_mod.validate_slug(expected_profile) if expected_profile else None
    violations: list[str] = []
    if not html_texts:
        return dict(principle="check6_report_manifests (账表相符)", verdict="FAIL", verified_reports=[], violations=["no .html deliverables provided"])

    eff_ledger = ledger
    if eff_ledger is None and files is not None:
        eff_ledger = build_ground_truth_ledger(
            files, expected_commit, age=age, sex=sex, state_dir=state_dir, state_fd=state_fd, catalog_bytes=catalog_bytes
        )
    exp_rec_sha = compute_records_sha256(files) if files is not None else None
    verified = []
    total_claims_verified = 0

    for fname, txt in sorted(html_texts.items()):
        m = _MANIFEST_TAG_RE.search(txt)
        if not m:
            violations.append(f"{fname}: missing embedded medcare-reconcile-manifest JSON block")
            continue
        try:
            mf = json.loads(m.group(1))
        except Exception as exc:
            violations.append(f"{fname}: malformed manifest JSON ({exc})")
            continue
        if mf.get("schema") != MANIFEST_SCHEMA:
            violations.append(f"{fname}: unsupported schema {mf.get('schema')}")
        expect_sig = compute_manifest_hash(mf)
        if mf.get("manifest_sha256") != expect_sig:
            violations.append(f"{fname}: manifest_sha256 cryptographic signature mismatch!")
        if mf.get("body_sha256"):
            actual_body_sha = _sha256_bytes(_strip_manifest_block(txt).encode("utf-8"))
            if actual_body_sha != mf["body_sha256"]:
                violations.append(f"{fname}: HTML body tampered after stamping (body_sha256 mismatch)!")
        else:
            violations.append(f"{fname}: missing body_sha256 in manifest")
        rc = mf.get("records_commit", "")
        if not rc or rc in ("none", "working-tree"):
            violations.append(f"{fname}: forbidden uncommitted '{rc or 'empty'}' anchor")
        elif expected_commit and rc != expected_commit:
            violations.append(f"{fname}: stale records_commit ({rc[:12]} != {expected_commit[:12]})")
        if mf.get("profile") != norm_exp_prof:
            violations.append(f"{fname}: report profile mismatch (manifest={mf.get('profile')!r}, expected={norm_exp_prof!r})")
        if expected_profile_root is not None and (require_case_binding or norm_exp_prof is not None or mf.get("profile_root") is not None):
            if mf.get("profile_root") != expected_profile_root:
                violations.append(f"{fname}: report profile_root mismatch ({mf.get('profile_root')!r} != {expected_profile_root!r})")
        if expected_workspace_id is not None and (require_case_binding or norm_exp_prof is not None or mf.get("workspace_id") is not None):
            if mf.get("workspace_id") != expected_workspace_id:
                violations.append(f"{fname}: report workspace case binding missing or mismatched ({mf.get('workspace_id')!r} != {expected_workspace_id!r})")
        if exp_rec_sha is not None and (require_case_binding or require_records_sha or norm_exp_prof is not None or mf.get("records_sha256") is not None):
            if mf.get("records_sha256") != exp_rec_sha:
                violations.append(f"{fname}: patient records_sha256 content digest missing or mismatched")
        role_dom, role_err = _extract_explicit_report_role(txt)
        if role_err:
            violations.append(f"{fname}: {role_err}")
        elif mf.get("report_role") is not None and mf.get("report_role") != role_dom:
            violations.append(f"{fname}: manifest report_role {mf.get('report_role')!r} != HTML meta role {role_dom!r}")
        elif require_case_binding and (role_dom is None or mf.get("report_role") != role_dom):
            violations.append(f"{fname}: deliverable missing explicit report_role binding in HTML <meta name=\"medcare-track\"> and manifest")
        if expected_token and mf.get("imaging_token") not in (expected_token, "not_applicable"):
            violations.append(f"{fname}: stale imaging_token ({str(mf.get('imaging_token'))[:12]} != {expected_token[:12]})")
        if expected_engine_head and mf.get("engine_head") != expected_engine_head:
            violations.append(f"{fname}: stale engine_head ({str(mf.get('engine_head'))[:8]} != {expected_engine_head[:8]})")

        claims_cnt = mf.get("claims_verified_count", 0)
        src_claims_cnt = mf.get("source_claims_verified_count", 0)
        if eff_ledger is not None:
            ver_claims, claim_errs = verify_html_claims_against_ledger(txt, eff_ledger)
            for ce in claim_errs:
                violations.append(f"{fname}: {ce}")
            claims_cnt = len(ver_claims)
            src_claims_cnt = sum(1 for c in ver_claims if c.get("kind") == "source")
            total_claims_verified += claims_cnt

        verified.append(dict(
            file=fname,
            report_id=mf.get("report_id"),
            report_role=role_dom,
            records_commit=rc[:12],
            claims_verified=claims_cnt,
            source_claims_verified=src_claims_cnt,
            manifest_sha256=str(mf.get("manifest_sha256", ""))[:16],
        ))

    return dict(
        principle="check6_report_manifests (账表相符)",
        verdict="PASS" if not violations else "FAIL",
        reports_checked=len(html_texts),
        total_claims_verified=total_claims_verified,
        verified_reports=verified,
        violations=violations,
    )


# ==================== CHECK 6: 账表相符 ====================
def check6_report_manifests(
    reports_dir: str | Path,
    expected_commit: str,
    expected_token: str = "",
    expected_engine_head: str = "",
    files: dict | None = None,
    age: float | None = None,
    sex: str = "",
    state_dir: str | Path | None = None,
    expected_profile: str | None = None,
    expected_profile_root: str | None = None,
    expected_workspace_id: str | None = None,
) -> dict:
    from . import profiles as prof_mod
    norm_exp_prof = prof_mod.validate_slug(expected_profile) if expected_profile else None
    violations = []
    rdir = Path(reports_dir).resolve()
    if not rdir.is_dir():
        return dict(principle="check6_report_manifests (账表相符)", verdict="FAIL", verified_reports=[], violations=[f"reports_dir not found: {rdir}"])
    html_files = sorted(p for p in rdir.glob("*.html") if p.is_file())
    if not html_files:
        return dict(principle="check6_report_manifests (账表相符)", verdict="FAIL", verified_reports=[], violations=[f"no .html deliverables in {rdir}"])

    ledger = build_ground_truth_ledger(files, expected_commit, age=age, sex=sex, state_dir=state_dir) if files is not None else None
    exp_rec_sha = compute_records_sha256(files) if files is not None else None

    verified = []
    total_claims_verified = 0
    for hp in html_files:
        txt = hp.read_text(encoding="utf-8")
        m = _MANIFEST_TAG_RE.search(txt)
        if not m:
            violations.append(f"{hp.name}: missing embedded medcare-reconcile-manifest JSON block")
            continue
        try:
            mf = json.loads(m.group(1))
        except Exception as exc:
            violations.append(f"{hp.name}: malformed manifest JSON ({exc})")
            continue
        if mf.get("schema") != MANIFEST_SCHEMA:
            violations.append(f"{hp.name}: unsupported schema {mf.get('schema')}")
        expect_sig = compute_manifest_hash(mf)
        if mf.get("manifest_sha256") != expect_sig:
            violations.append(f"{hp.name}: manifest_sha256 cryptographic signature mismatch!")
        if mf.get("body_sha256"):
            actual_body_sha = _sha256_bytes(_strip_manifest_block(txt).encode("utf-8"))
            if actual_body_sha != mf["body_sha256"]:
                violations.append(f"{hp.name}: HTML body tampered after stamping (body_sha256 mismatch)!")
        rc = mf.get("records_commit", "")
        if not rc or rc == "working-tree":
            violations.append(f"{hp.name}: forbidden uncommitted 'working-tree' anchor")
        elif expected_commit and rc != expected_commit:
            violations.append(f"{hp.name}: stale records_commit ({rc[:12]} != {expected_commit[:12]})")
        if mf.get("profile") != norm_exp_prof:
            violations.append(f"{hp.name}: report profile mismatch (manifest={mf.get('profile')!r}, expected={norm_exp_prof!r})")
        if expected_profile_root is not None and (norm_exp_prof is not None or mf.get("profile_root") is not None):
            if mf.get("profile_root") != expected_profile_root:
                violations.append(f"{hp.name}: report profile_root mismatch ({mf.get('profile_root')!r} != {expected_profile_root!r})")
        if expected_workspace_id is not None and (norm_exp_prof is not None or mf.get("workspace_id") is not None):
            if mf.get("workspace_id") != expected_workspace_id:
                violations.append(f"{hp.name}: report workspace provenance mismatch")
        if exp_rec_sha is not None and (norm_exp_prof is not None or mf.get("records_sha256") is not None):
            if mf.get("records_sha256") != exp_rec_sha:
                violations.append(f"{hp.name}: patient records_sha256 content digest mismatch")
        if expected_token and mf.get("imaging_token") not in (expected_token, "not_applicable"):
            violations.append(f"{hp.name}: stale imaging_token ({mf.get('imaging_token')[:12]} != {expected_token[:12]})")
        if expected_engine_head and mf.get("engine_head") != expected_engine_head:
            violations.append(f"{hp.name}: stale engine_head ({mf.get('engine_head')[:8]} != {expected_engine_head[:8]})")

        claims_cnt = mf.get("claims_verified_count", 0)
        if ledger is not None:
            ver_claims, claim_errs = verify_html_claims_against_ledger(txt, ledger)
            for ce in claim_errs:
                violations.append(f"{hp.name}: {ce}")
            claims_cnt = len(ver_claims)
            total_claims_verified += claims_cnt

        verified.append(dict(
            file=hp.name,
            report_id=mf.get("report_id"),
            records_commit=rc[:12],
            claims_verified=claims_cnt,
            manifest_sha256=mf.get("manifest_sha256", "")[:16],
        ))

    return dict(
        principle="check6_report_manifests (账表相符)",
        verdict="PASS" if not violations else "FAIL",
        reports_checked=len(html_files),
        total_claims_verified=total_claims_verified,
        verified_reports=verified,
        violations=violations,
    )


def run_all_six_checks(
    files: dict,
    commit: str,
    state_dir: str | Path | None = None,
    token: str = "",
    patient_dir: str | Path | None = None,
    install_dest: str | Path | None = None,
    vm_config: str | Path | None = None,
    bot_soul: str | Path | None = None,
    reports_dir: str | Path | None = None,
    enabled_plugins: list[str] | None = None,
    age: float | None = None,
    sex: str = "",
    profile: str | None = None,
) -> dict:
    c1 = check1_conservation(files, state_dir=state_dir)
    c2 = check2_architecture()
    c3 = check3_code_coverage(state_dir=state_dir, enabled_plugins=enabled_plugins)
    c4 = check4_deployment_parity(patient_dir=patient_dir, install_dest=install_dest, vm_config=vm_config, bot_soul=bot_soul, profile=profile)
    c5 = check5_empirical_ground_truth(files, commit, state_dir=state_dir, token=token, age=age, sex=sex)
    checks = [c1, c2, c3, c4, c5]
    if reports_dir:
        from . import profiles as prof_mod
        exp_prof = None
        exp_root = None
        exp_ws = None
        if patient_dir:
            try:
                rroot = sync.patient_root(patient_dir)
                exp_ws = prof_mod.workspace_id_for(rroot)
                if (rroot / ".git").exists() and not sync.git(rroot, "status", "--porcelain", "-z"):
                    exp_prof, exp_root = prof_mod.resolve_profile_in_git(
                        rroot, sync.head(rroot), profile, reject_untracked_disk_manifest=True
                    )
                else:
                    exp_prof, pdir = prof_mod.resolve_profile(rroot, profile)
                    exp_root = "." if pdir == rroot else pdir.relative_to(rroot).as_posix()
            except Exception as exc:
                checks.append(dict(
                    principle="check6_report_manifests (账表相符)",
                    verdict="FAIL",
                    verified_reports=[],
                    violations=[f"unable to resolve patient context for check6: {exc}"],
                ))
                reports_dir = None
        else:
            exp_prof = prof_mod.effective_selector(profile)
        if reports_dir:
            c6 = check6_report_manifests(
                reports_dir, expected_commit=commit, expected_token=token,
                expected_engine_head=engine_git_head(), files=files, age=age, sex=sex, state_dir=state_dir,
                expected_profile=exp_prof, expected_profile_root=exp_root, expected_workspace_id=exp_ws,
            )
            checks.append(c6)
    overall_pass = all(c["verdict"] == "PASS" for c in checks)
    summary_payload = dict(
        schema=MANIFEST_SCHEMA,
        overall_verdict="PASS" if overall_pass else "FAIL",
        passed_count=sum(1 for c in checks if c["verdict"] == "PASS"),
        total_checks=len(checks),
        records_commit=commit,
        imaging_token=token or None,
        engine_head=engine_git_head(),
        checks=checks,
    )
    summary_payload["reconcile_chain_sha256"] = _sha256_bytes(json.dumps(summary_payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return summary_payload
