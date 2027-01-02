"""Executable Six-Principles Engineering & Clinical Reconciliation Suite (`medcare-reconcile-chain.v1`):
  check1 (账理相符): Biochemical endogenous identities (TBIL=DBIL+IBIL, TP=ALB+GLB, A/G, WBC=5-diff), 3D segment sum, & drain water-balance conservation
  check2 (账构相符): Pure VM-Core zero-GPU isolation, Zero-PHI repo hygiene, & GPU Worker Zero-Silent-Fallback gate
  check3 (账码相符): 100% MCP tool registry parity & review receipt denominator closure
  check4 (账署相符): Git HEAD <-> Installed Runtime <-> Remote GPU Worker SHA-256 <-> SOUL contract parity
  check5 (账实相符): Formula vs hospital-printed lab values & cross-modality (CT vs MR) 3D organ ratio parity
  check6 (账表相符): Cryptographic SHA-256 manifest verification across all deliverable HTML reports (zero 'working-tree' or stale commit)
"""
import datetime, errno, hashlib, json, os, re, shutil, sqlite3, stat, subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path
from . import clinical, evidence, plugin_loader, portal_index, probe, sync, viewer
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
            s_sec_norm, s_bad_norm = _parse_clock_seconds(r["sample_time"])
            if s_sec_norm is not None and not s_bad_norm:
                hh_mm = f"{s_sec_norm // 3600:02d}:{(s_sec_norm % 3600) // 60:02d}"
                if hh_mm != r["sample_time"]:
                    alt_dt_claim = f"lab:{c}:{r['date']}:{hh_mm}"
                    prev_alt = metrics.get(alt_dt_claim)
                    alt_vars = list(prev_alt.get("variants", [prev_alt])) if prev_alt else []
                    alt_vars.append(rec)
                    metrics[alt_dt_claim] = dict(rec, variants=alt_vars)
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
            is_one_to_one = r.get("unit_factor") == 1.0
            hv = float(dec) if is_one_to_one else round(float(r["harmonized_value"]), 4)
            hrec = dict(
                kind="derived",
                max_tol="0" if is_one_to_one else "0.05",
                value=hv,
                decimal=str(dec) if is_one_to_one else str(Decimal(str(hv))),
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
        raw_files=dict(files),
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
    "10^9/l", "10⁹/l", "10^12/l", "10¹²/l", "10^3/ul", "10^3/μl", "10³/ul", "10³/μl",
    "ml/min/1.73m²", "ml/min/1.73m2", "ml/min", "g/l / u/l", "g/l / 10⁹/l", "— / mg/l", "u/ml / %", "比值",
})
_UNIT_TOKEN_RE = re.compile(
    r"^(μmol/L|umol/L|mmol/L|mg/dL|g/dL|g/L|mg/L|ng/mL|pg/mL|IU/mL|U/mL|U/L|10\^9/L|10⁹/L|10\^3/[uμµ]L|10³/[uμµ]L|10\^12/L|10¹²/L|mL/min/1\.73m²|mL/min/1\.73m2|mL/min|mmHg|%|s|比值)$",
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
    return re.sub(r"\s+", "", (s or "")).replace("–", "-").replace("—", "-").replace("−", "-").replace("～", "~").replace("＜", "<").replace("＞", ">")


def _ref_ranges_equal(obs_ref: str, exp_ref: str) -> bool:
    o_norm = _norm_ref_str(obs_ref)
    e_norm = _norm_ref_str(exp_ref)
    if not o_norm:
        return True
    if not e_norm:
        return False
    if o_norm == e_norm or o_norm.replace("~", "-").replace("至", "-") == e_norm.replace("~", "-").replace("至", "-"):
        return True
    m_oi = clinical._RANGE_INTERVAL_RE.match((obs_ref or "").strip())
    m_ei = clinical._RANGE_INTERVAL_RE.match((exp_ref or "").strip())
    if m_oi and m_ei:
        lo_o, hi_o = _parse_decimal_strict(m_oi.group(1)), _parse_decimal_strict(m_oi.group(2))
        lo_e, hi_e = _parse_decimal_strict(m_ei.group(1)), _parse_decimal_strict(m_ei.group(2))
        return lo_o is not None and hi_o is not None and lo_o == lo_e and hi_o == hi_e
    m_ob = clinical._RANGE_BOUND_RE.match((obs_ref or "").strip())
    m_eb = clinical._RANGE_BOUND_RE.match((exp_ref or "").strip())
    if m_ob and m_eb:
        op_map = {"≤": "<=", "＜": "<", "≥": ">=", "＞": ">"}
        op_o = op_map.get(m_ob.group(1), m_ob.group(1))
        op_e = op_map.get(m_eb.group(1), m_eb.group(1))
        b_o, b_e = _parse_decimal_strict(m_ob.group(2)), _parse_decimal_strict(m_eb.group(2))
        return op_o == op_e and b_o is not None and b_o == b_e
    return False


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


_CLAIM_NORM_TRANS = str.maketrans(
    "⁺＋⁻－０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "++--0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)


def _norm_sup(s: str) -> str:
    return (s or "").translate(_CLAIM_NORM_TRANS)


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
        r"IU/mL|U/mL|U/L|[×x*]?10\^9/L|[×x*]?10⁹/L|[×x*]?10\^3/[uμµ]L|[×x*]?10³/[uμµ]L|10\^12/L|10¹²/L|%|s|比值))?",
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
    r"^(?:\s*[/\\|｜、&+·]\s*|\s*[()（）\[\]［］【】〔〕〖〗]\s*|\s*(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s*)$",
    re.IGNORECASE,
)
_POST_LABEL_GROUP_JOIN_RE = re.compile(
    r"^(?:\s*[/\\|｜、&+·,，]\s*|\s*[()（）\[\]［］【】〔〕〖〗]\s*|\s*(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s*|\s+)$",
    re.IGNORECASE,
)
_NEXT_PRE_TAIL_RE = re.compile(
    r"^\s*(?:为|是|达|当前(?:为)?|最新(?:为)?|峰值(?:为)?|实算(?:为)?|=|:|：|\bis\b|\bof\b|\bat\b)?\s*"
    r"(?:[≈~>=<≥≤＞＜]+\s*)?$",
    re.IGNORECASE,
)

_OPEN_BRACKET_FAM = {"(": "r", "（": "r", "[": "s", "［": "s", "【": "s", "〔": "s", "〖": "s"}
_CLOSE_BRACKET_FAM = {")": "r", "）": "r", "]": "s", "］": "s", "】": "s", "〕": "s", "〗": "s"}


def _find_top_balanced_spans(s: str) -> list[tuple[int, int, int, int]]:
    spans: list[tuple[int, int, int, int]] = []
    stack: list[tuple[int, str]] = []
    for idx, ch in enumerate(s):
        fam_o = _OPEN_BRACKET_FAM.get(ch)
        if fam_o is not None:
            stack.append((idx, fam_o))
            continue
        fam_c = _CLOSE_BRACKET_FAM.get(ch)
        if fam_c is not None and stack:
            for pos_s in range(len(stack) - 1, -1, -1):
                if stack[pos_s][1] == fam_c:
                    o_idx, _ = stack[pos_s]
                    del stack[pos_s:]
                    if not stack:
                        spans.append((o_idx, idx + 1, o_idx + 1, idx))
                    break
    return spans


def _unclosed_bracket_depth(s: str) -> int:
    stack: list[str] = []
    for ch in s:
        fam_o = _OPEN_BRACKET_FAM.get(ch)
        if fam_o is not None:
            stack.append(fam_o)
            continue
        fam_c = _CLOSE_BRACKET_FAM.get(ch)
        if fam_c is not None and stack:
            for pos_s in range(len(stack) - 1, -1, -1):
                if stack[pos_s] == fam_c:
                    del stack[pos_s:]
                    break
    return len(stack)


def _strip_balanced_brackets(s: str) -> tuple[str, list[str]]:
    spans = _find_top_balanced_spans(s)
    if not spans:
        return re.sub(r"\s+", " ", s).strip(), []
    parts: list[str] = []
    inners: list[str] = []
    cur = 0
    for o_s, o_e, i_s, i_e in spans:
        parts.append(s[cur:o_s])
        inners.append(s[i_s:i_e])
        cur = o_e
    parts.append(s[cur:])
    return re.sub(r"\s+", " ", "".join(parts)).strip(), inners


def _consume_leading_bracket_groups(s: str) -> tuple[list[str], int]:
    spans = _find_top_balanced_spans(s)
    groups: list[str] = []
    pos = 0
    for o_s, o_e, i_s, i_e in spans:
        if s[pos:o_s].strip():
            break
        groups.append(s[i_s:i_e])
        pos = o_e
    return groups, pos


def _consume_trailing_bracket_groups(s: str) -> tuple[str, list[str]]:
    spans = _find_top_balanced_spans(s)
    groups_rev: list[str] = []
    end_pos = len(s)
    for o_s, o_e, i_s, i_e in reversed(spans):
        if s[o_e:end_pos].strip():
            break
        groups_rev.append(s[i_s:i_e])
        end_pos = o_s
    return s[:end_pos].strip(), groups_rev


def _split_top_level(s: str, sep_re: re.Pattern) -> list[tuple[str, int, int]]:
    spans = _find_top_balanced_spans(s)
    outside: list[tuple[int, int]] = []
    cur = 0
    for o_s, o_e, _, _ in spans:
        if cur < o_s:
            outside.append((cur, o_s))
        cur = o_e
    if cur < len(s):
        outside.append((cur, len(s)))
    cuts: list[tuple[int, int]] = []
    for iv_s, iv_e in outside:
        for m in sep_re.finditer(s, iv_s, iv_e):
            if m.start() < m.end():
                cuts.append((m.start(), m.end()))
    out: list[tuple[str, int, int]] = []
    seg_s = 0
    for c_s, c_e in cuts:
        out.append((s[seg_s:c_s], seg_s, c_s))
        seg_s = c_e
    out.append((s[seg_s:], seg_s, len(s)))
    return out


_ZH_STRONG_ITEM_HEADS = (
    "检验项目", "检查项目", "化验项目", "检测项目", "测定项目",
    "检验指标", "检查指标", "化验指标", "检测指标", "生化指标", "临床指标", "实验室指标",
    "分析物", "检测物", "被测物", "测定物", "待测物",
    "检验项", "检查项", "化验项", "测定项", "检测项", "指标项", "评分项",
    "生物标志物", "肿瘤标志物", "标志物", "标记物",
)
_ZH_BROAD_ITEM_HEADS = ("项目", "指标", "科目", "标注", "标签", "评分")
_ZH_NAMING_HEADS = ("名称", "全称", "简称", "代码", "代号", "编码", "缩写", "符号", "标识", "名")
_ZH_ITEM_STEMS = (
    "项目", "指标", "科目", "分析", "检测", "被测", "测定", "检验", "检查", "化验",
    "实验", "生化", "临床", "血常规", "凝血", "免疫", "电解质", "肝功", "肾功",
    "标志物", "标记物", "标注", "标签", "评分", "本项", "该项", "此项", "对应", "目标", "原单", "复核",
)
_ZH_NON_ITEM_TAILS = (
    "单位", "范围", "区间", "结果", "数值", "日期", "时间", "时刻", "方法", "仪器", "设备",
    "试剂", "标本", "样本", "科室", "病区", "医院", "医师", "医生", "姓名", "年龄", "性别",
    "床号", "住院号", "门诊号", "病历号", "报告号", "单号", "流水号", "编号", "结论",
    "诊断", "意见", "提示", "建议", "目标", "方案", "剂量", "频次", "途径", "状态",
    "备注", "说明", "来源", "行号", "层厚", "帧数", "颜色", "性状",
)
_ZH_NON_ITEM_ENTITY_STEMS = (
    "医院", "科室", "病区", "医生", "医师", "患者", "家属", "药物", "药品",
    "处方", "手术", "操作", "麻醉", "标本", "样本", "设备", "仪器", "文件", "目录", "路径",
)
_EN_STRONG_ITEM_NOUNS = frozenset({"analyte", "analytes", "biomarker", "biomarkers", "assay", "assays"})
_EN_BROAD_ITEM_NOUNS = _EN_STRONG_ITEM_NOUNS | frozenset({
    "test", "tests", "item", "items", "metric", "metrics",
    "parameter", "parameters", "indicator", "indicators", "marker", "markers", "label", "labels",
})
_EN_NAMING_NOUNS = frozenset({
    "name", "names", "title", "titles", "code", "codes",
    "symbol", "symbols", "abbr", "abbreviation", "abbreviations", "alias", "aliases",
})
_EN_NON_ITEM_WORDS = frozenset({
    "hospital", "clinic", "department", "ward", "doctor", "physician", "patient",
    "drug", "medication", "medicine", "surgery", "procedure", "specimen", "sample",
    "device", "instrument", "file", "path", "unit", "units", "range", "reference", "ref",
    "date", "time", "result", "results", "value", "values", "target", "method", "status",
})
_CLINICAL_CONTEXT_NOTE_RE = re.compile(
    r"^(?:(?:清晨|空腹|非空腹|餐前|餐后\s*\d*\s*(?:h|小时)?|睡前|夜间|晨起|术前|术后|入院|出院|门诊|急诊|病房|外院|本院|"
    r"复查|复核|复测|原单|核对|说明|备注|样本|标本|静脉血?|动脉血?|血清|血浆|全血|末梢血?|未溶血|无溶血|高值|稀释)[\s/、，,]*)+$"
    r"|^(?:说明|提示|显示|可见|表明|反映|用于|结合|考虑|建议|维持|平稳|稳定|正常)",
    re.IGNORECASE,
)
_UNLISTED_BIOMARKER_RE = re.compile(
    r"^(?:白(?:细胞)?介素\s*[-–]?\s*\d+[A-Za-z0-9\-]*|糖类抗原\s*\d+(?:-\d+)?|"
    r"(?:结合珠|铁|铜蓝|转铁|视黄醇结合|β2?[- ]?微球)蛋白|补体\s*C\d+[A-Za-z]?|"
    r"(?:IL|CA|CYFRA|MMP|CD|Ig[AGME]|TNF|IFN)\s*[-–]?\s*[0-9αβγA-Za-z+]+(?:-[0-9A-Za-z]+)?)$",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"[,，;；。!！?？\n]+")
_SENT_SPLIT_RE = re.compile(r"[;；。!！?？|｜\n]+")
_COMMA_SPLIT_RE = re.compile(r"[,，]+")
_COORD_SPLIT_RE = re.compile(
    r"[/\\|｜、&·]|(?:\s+(?:和|与|及|或|\band\b|\bor\b|\bvs\.?\b)\s+)|(?<=\S)\s+\+\s+(?=[A-Za-z\u4e00-\u9fff])",
    re.IGNORECASE,
)
_TOP_COPULA_RE = re.compile(r"(?:实为|对应|属于|(?<!不)是|为|系|指|即|\bis\b)", re.IGNORECASE)


def _is_item_field_key(raw_key: str, sep_kind: str = "punct") -> tuple[bool, list[str]]:
    trimmed = re.sub(r"^[\s,，;；:：|\-—·•*#]+|[\s,，;；:：|\-—·•*#]+$", "", _norm_sup(raw_key or ""))
    if not trimmed:
        return False, []
    stripped_key, key_glosses = _strip_balanced_brackets(trimmed)
    sk = stripped_key.strip()
    if not sk:
        if sep_kind == "punct" and key_glosses and any(_is_item_field_key(g, "punct")[0] for g in key_glosses):
            return True, key_glosses
        return False, key_glosses
    if _is_non_item_value_token(sk):
        return False, key_glosses

    sk_zh = re.sub(r"[\s/_\-·0-9]+", "", sk)
    if any("\u4e00" <= ch <= "\u9fff" for ch in sk_zh) and len(sk_zh) <= 24:
        if sk_zh.endswith(_ZH_NON_ITEM_TAILS):
            return False, key_glosses
        if any(ent in sk_zh for ent in _ZH_NON_ITEM_ENTITY_STEMS):
            return False, key_glosses
        if sk_zh.endswith(_ZH_STRONG_ITEM_HEADS):
            return True, key_glosses
        if sk_zh.endswith(_ZH_BROAD_ITEM_HEADS):
            if sep_kind in ("punct", "copula") or len(sk_zh) >= 3:
                return True, key_glosses
        if sk_zh.endswith(_ZH_NAMING_HEADS):
            has_stem = any(st in sk_zh for st in _ZH_ITEM_STEMS) or any(
                _is_item_field_key(g, "punct")[0] for g in key_glosses
            )
            if has_stem and (sep_kind in ("punct", "copula") or len(sk_zh) >= 4):
                return True, key_glosses

    if re.fullmatch(r"[A-Za-z][A-Za-z /_\-]{0,44}", sk):
        words = [w.lower() for w in re.split(r"[\s/_\-]+", sk) if w]
        if words and not any(w in _EN_NON_ITEM_WORDS for w in words):
            last_w = words[-1]
            if last_w not in ("report", "study", "series", "slice", "exam", "examination", "no", "num", "number"):
                if last_w in _EN_STRONG_ITEM_NOUNS and (sep_kind != "space" or len(words) >= 2 or last_w == "analyte"):
                    return True, key_glosses
                if last_w in _EN_BROAD_ITEM_NOUNS and (
                    sep_kind == "punct"
                    or (sep_kind == "copula" and len(words) >= 2)
                    or (sep_kind == "space" and len(words) >= 2)
                ):
                    return True, key_glosses
                if last_w in _EN_NAMING_NOUNS:
                    has_en_stem = any(
                        w in (_EN_BROAD_ITEM_NOUNS | {"lab", "laboratory", "clinical", "biochemical"})
                        for w in words[:-1]
                    ) or any(_is_item_field_key(g, "punct")[0] for g in key_glosses)
                    if has_en_stem and (sep_kind in ("punct", "copula") or len(words) >= 2):
                        return True, key_glosses
    return False, key_glosses


def _match_key_or_suffix(lhs: str, sep_kind: str) -> tuple[bool, list[str]]:
    ok, glosses = _is_item_field_key(lhs, sep_kind)
    if ok:
        return True, glosses
    parts = _split_top_level(lhs, re.compile(r"[\s\-—]+"))
    for idx_p in range(1, len(parts)):
        cand = lhs[parts[idx_p][1]:].strip()
        if cand:
            ok_c, gl_c = _is_item_field_key(cand, sep_kind)
            if ok_c:
                return True, gl_c
    return False, []


def _parse_item_field_clause(clause: str) -> tuple[str, list[str], str] | None:
    """Return `(mode, key_glosses, rhs)` where mode is `'explicit'` or `'broad_rel'`, or `None`."""
    c_norm = _norm_sup(clause or "").strip()
    if not c_norm:
        return None
    spans = _find_top_balanced_spans(c_norm)
    outside: list[tuple[int, int]] = []
    cur = 0
    for o_s, o_e, _, _ in spans:
        if cur < o_s:
            outside.append((cur, o_s))
        cur = o_e
    if cur < len(c_norm):
        outside.append((cur, len(c_norm)))

    for iv_s, iv_e in outside:
        for m_kv in re.finditer(r"[:：=＝]+", c_norm[iv_s:iv_e]):
            k_s = iv_s + m_kv.start()
            k_e = iv_s + m_kv.end()
            if k_s > 0 and k_e < len(c_norm) and c_norm[k_s - 1].isdigit() and c_norm[k_e].isdigit():
                continue
            lhs = c_norm[:k_s].strip()
            rhs = c_norm[k_e:].strip()
            ok_k, glosses = _match_key_or_suffix(lhs, "punct")
            if ok_k:
                return "explicit", glosses, rhs

    m_rel0 = re.match(r"^(?:即|系|实为|对应|属于?)\s*[:：=＝]?\s*(?P<rhs>\S[\s\S]*)$", c_norm)
    if m_rel0 and (not spans or spans[0][0] > 0):
        return "broad_rel", [], m_rel0.group("rhs").strip()

    for iv_s, iv_e in outside:
        for m_cp in _TOP_COPULA_RE.finditer(c_norm, iv_s, iv_e):
            lhs = c_norm[:m_cp.start()].strip()
            rhs = c_norm[m_cp.end():].strip()
            if lhs and rhs:
                ok_k, glosses = _match_key_or_suffix(lhs, "copula")
                if ok_k:
                    return "explicit", glosses, rhs

    for iv_s, iv_e in outside:
        for m_ws in re.finditer(r"\s+", c_norm[iv_s:iv_e]):
            w_s = iv_s + m_ws.start()
            w_e = iv_s + m_ws.end()
            lhs = c_norm[:w_s].strip()
            rhs = c_norm[w_e:].strip()
            if lhs and rhs:
                ok_k, glosses = _match_key_or_suffix(lhs, "space")
                if ok_k:
                    return "explicit", glosses, rhs
    return None


def _has_any_top_kv_sep(clause: str) -> bool:
    c_norm = _norm_sup(clause or "")
    for seg_txt, _, _ in _split_top_level(c_norm, re.compile(r"(?!x)x")):
        if re.search(r"(?<!\d)[:：=＝](?!\d)", _strip_balanced_brackets(seg_txt)[0]):
            return True
    return False


def _clean_item_token(seg: str) -> str:
    return re.sub(
        r"^[\s'\"“”‘’`「」『』《》〈〉]+|[\s'\"“”‘’`「」『』《》〈〉.。]+$",
        "",
        _norm_sup(seg or ""),
    )


def _resolve_exact_segment_label(seg: str) -> tuple[str, str] | None:
    clean = _clean_item_token(seg)
    if not clean or clean.lower() == "p":
        return None
    direct = _ALL_CLAIM_LABEL_MAP.get(clean.lower(), "")
    if direct:
        return clean, direct
    canon = clinical.canonical_test(clean)
    if canon:
        return clean, f"lab:{canon}"
    m_sp = re.match(r"^(?:血清|血浆|全血|静脉血|动脉血)\s*(.+)$", clean)
    if m_sp:
        sub_c = clinical.canonical_test(m_sp.group(1))
        if sub_c:
            return clean, f"lab:{sub_c}"
    return None


def _is_non_item_value_token(seg: str) -> bool:
    clean = _clean_item_token(seg)
    if not clean or clean.lower() in _UNIT_SKIP_LOWER or clean.lower() in ("n/a", "na", "none", "无"):
        return True
    if _UNIT_TOKEN_RE.match(clean) or _extract_trailing_unit_expr(clean) == clean:
        return True
    if re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?", clean):
        return True
    if re.fullmatch(r"\d{1,2}[:：]\d{2}(?:[:：]\d{2})?", clean):
        return True
    if clinical._RANGE_INTERVAL_RE.match(clean) or clinical._RANGE_BOUND_RE.match(clean):
        return True
    m_num = re.match(r"^(?:[≈~>=<≥≤＞＜]+\s*)?[-+]?\d+(?:\.\d+)?(?:\s*(?:[↑↓]+|\b[HL]\b))?\s*(?P<rest>.*)$", clean)
    if m_num:
        rest = m_num.group("rest").strip()
        if (
            not rest
            or rest.lower() in _UNIT_SKIP_LOWER
            or _UNIT_TOKEN_RE.match(rest)
            or _extract_trailing_unit_expr(rest) == rest
            or rest.lower() in ("分", "pts", "pt", "points", "行", "帧", "层", "岁", "天", "日")
        ):
            return True
    return False


def _parse_explicit_rhs_items(rhs_raw: str) -> tuple[list[tuple[str, str]], list[str]]:
    known: list[tuple[str, str]] = []
    unknowns: list[str] = []
    rhs = _norm_sup(rhs_raw or "").strip()
    if not rhs or _is_non_item_value_token(rhs):
        return known, unknowns
    whole = _resolve_exact_segment_label(rhs)
    if whole is not None:
        return [whole], []

    for tok_raw, _, _ in _split_top_level(rhs, _COORD_SPLIT_RE):
        tok = _clean_item_token(tok_raw)
        if not tok or _is_non_item_value_token(tok):
            continue
        exact = _resolve_exact_segment_label(tok)
        if exact is not None:
            known.append(exact)
            continue
        tok_no_conn = re.sub(
            r"(?:\s*(?:为|是|达|当前(?:为)?|最新(?:为)?|峰值(?:为)?|实算(?:为)?|=|\bis\b))?\s*[≈~>=<≥≤＞＜]*\s*$",
            "",
            tok,
            flags=re.IGNORECASE,
        ).strip()
        if tok_no_conn and tok_no_conn != tok:
            exact2 = _resolve_exact_segment_label(tok_no_conn)
            if exact2 is not None:
                known.append(exact2)
                continue
            tok = tok_no_conn
        m_val_tail = re.match(
            r"^(?P<head>\S.*?)(?:\s*(?:=|为|是)\s*|\s+)(?P<vtail>(?:[≈~>=<≥≤＞＜]+\s*)?[-+]?\d+(?:\.\d+)?(?:\s*[↑↓HL])?(?:\s+\S+)?)$",
            tok,
        )
        if m_val_tail and _is_non_item_value_token(m_val_tail.group("vtail")):
            head_tok = _clean_item_token(m_val_tail.group("head"))
            exact_h = _resolve_exact_segment_label(head_tok)
            if exact_h is not None:
                known.append(exact_h)
                continue
            tok = head_tok
        if not tok or _is_non_item_value_token(tok):
            continue
        base_tok, child_inners = _strip_balanced_brackets(tok)
        base_clean = _clean_item_token(base_tok)
        if base_clean and not _is_non_item_value_token(base_clean):
            b_hit = _resolve_exact_segment_label(base_clean)
            if b_hit is not None:
                known.append(b_hit)
            else:
                unknowns.append(base_clean)
        for ci in child_inners:
            ci_parsed = _parse_item_field_clause(ci)
            if ci_parsed is not None:
                kp_c, un_c = _inspect_annotation_group(ci)
            else:
                kp_c, un_c = _parse_explicit_rhs_items(ci)
            known.extend(kp_c)
            unknowns.extend(un_c)
    return known, unknowns


def _inspect_annotation_group(raw_txt: str) -> tuple[list[tuple[str, str]], list[str]]:
    norm_txt = _norm_sup(raw_txt or "").strip()
    if not norm_txt or _is_non_item_value_token(norm_txt):
        return [], []
    whole_hit = _resolve_exact_segment_label(norm_txt)
    if whole_hit is not None:
        return [whole_hit], []

    known_pairs: list[tuple[str, str]] = []
    unknown_names: list[str] = []
    ambig_1ch = {"磷", "钙", "镁", "氯", "钠", "钾"}
    in_explicit_rhs = False

    for cl_raw, _, _ in _split_top_level(norm_txt, _CLAUSE_SPLIT_RE):
        cl = cl_raw.strip()
        if not cl:
            continue
        parsed_kv = _parse_item_field_clause(cl)
        if parsed_kv is not None:
            mode, key_glosses, rhs = parsed_kv
            for kg in key_glosses:
                kg_hit = _resolve_exact_segment_label(kg)
                if kg_hit is not None:
                    known_pairs.append(kg_hit)
            if mode == "explicit":
                kp_r, un_r = _parse_explicit_rhs_items(rhs)
                known_pairs.extend(kp_r)
                unknown_names.extend(un_r)
                in_explicit_rhs = True
            else:
                rhs_hit = _resolve_exact_segment_label(rhs)
                if rhs_hit is not None:
                    known_pairs.append(rhs_hit)
                elif _UNLISTED_BIOMARKER_RE.match(_clean_item_token(rhs)):
                    unknown_names.append(_clean_item_token(rhs))
                else:
                    ms_r = list(_ALL_CLAIM_LABEL_RE.finditer(rhs))
                    if ms_r and ms_r[0].start() == 0:
                        l0 = ms_r[0].group("label")
                        after_l0 = rhs[ms_r[0].end():ms_r[0].end() + 1]
                        if not (l0 in ambig_1ch and after_l0 and "\u4e00" <= after_l0 <= "\u9fff"):
                            for fm in _collect_forward_label_group(rhs, ms_r, 0):
                                lk = _ALL_CLAIM_LABEL_MAP.get(fm.group("label").lower(), "")
                                if lk:
                                    known_pairs.append((fm.group("label"), lk))
                in_explicit_rhs = False
            continue

        if in_explicit_rhs:
            if _has_any_top_kv_sep(cl) or _CLINICAL_CONTEXT_NOTE_RE.search(_strip_balanced_brackets(cl)[0]):
                in_explicit_rhs = False
            else:
                kp_c, un_c = _parse_explicit_rhs_items(cl)
                known_pairs.extend(kp_c)
                unknown_names.extend(un_c)
                continue

        cl_hit = _resolve_exact_segment_label(cl)
        if cl_hit is not None:
            known_pairs.append(cl_hit)
            continue

        coord_parts = [p[0].strip() for p in _split_top_level(cl, _COORD_SPLIT_RE) if p[0].strip()]
        if len(coord_parts) >= 2 and not _is_non_item_value_token(cl):
            part_hits = [_resolve_exact_segment_label(pt) for pt in coord_parts]
            if any(h is not None for h in part_hits):
                for pt, ph in zip(coord_parts, part_hits):
                    if ph is not None:
                        known_pairs.append(ph)
                    else:
                        pt_base, pt_inners = _strip_balanced_brackets(pt)
                        pt_clean = _clean_item_token(pt_base)
                        if pt_clean and not _is_non_item_value_token(pt_clean) and not _CLINICAL_CONTEXT_NOTE_RE.search(pt_clean):
                            unknown_names.append(pt_clean)
                        for p_in in pt_inners:
                            kp_i, un_i = _inspect_annotation_group(p_in)
                            known_pairs.extend(kp_i)
                            unknown_names.extend(un_i)
                continue

        base_cl, child_inners = _strip_balanced_brackets(cl)
        base_clean = _clean_item_token(base_cl)
        if base_clean and not _is_non_item_value_token(base_clean):
            b_hit = _resolve_exact_segment_label(base_clean)
            if b_hit is not None:
                known_pairs.append(b_hit)
            elif _UNLISTED_BIOMARKER_RE.match(base_clean):
                unknown_names.append(base_clean)
            else:
                for m_b in _ALL_CLAIM_LABEL_RE.finditer(base_clean):
                    lb = m_b.group("label")
                    before_lb = base_clean[max(0, m_b.start() - 1):m_b.start()]
                    after_lb = base_clean[m_b.end():m_b.end() + 1]
                    if lb in ambig_1ch and (
                        (before_lb and "\u4e00" <= before_lb <= "\u9fff")
                        or (after_lb and "\u4e00" <= after_lb <= "\u9fff")
                    ):
                        continue
                    lk = _ALL_CLAIM_LABEL_MAP.get(lb.lower(), "")
                    if lk:
                        known_pairs.append((lb, lk))
        for ci in child_inners:
            kp_ch, un_ch = _inspect_annotation_group(ci)
            known_pairs.extend(kp_ch)
            unknown_names.extend(un_ch)

    return known_pairs, unknown_names


def _extract_explicit_item_annotations(
    raw_txt: str, *, inspect_brackets: bool = False
) -> tuple[list[tuple[str, str]], list[str], int]:
    norm_txt = _norm_sup(raw_txt or "")
    if not norm_txt.strip():
        return [], [], 0
    known_pairs: list[tuple[str, str]] = []
    unknown_names: list[str] = []
    max_end = 0
    ambig_1ch = {"磷", "钙", "镁", "氯", "钠", "钾"}

    m_lead_close = re.match(r"^[\s)）\]］】〕〗]+", norm_txt)
    scan_offset = m_lead_close.end() if m_lead_close else 0
    scan_txt = norm_txt[scan_offset:]

    for sent_raw, sent_s, _ in _split_top_level(scan_txt, _SENT_SPLIT_RE):
        if not sent_raw.strip():
            continue
        in_explicit_rhs = False
        for cl_raw, cl_s, cl_e in _split_top_level(sent_raw, _COMMA_SPLIT_RE):
            cl = cl_raw.strip()
            if not cl:
                continue
            abs_cl_end = scan_offset + sent_s + cl_e
            parsed_kv = _parse_item_field_clause(cl)
            if parsed_kv is not None:
                mode, key_glosses, rhs = parsed_kv
                for kg in key_glosses:
                    kg_hit = _resolve_exact_segment_label(kg)
                    if kg_hit is not None:
                        known_pairs.append(kg_hit)
                if mode == "explicit":
                    kp_r, un_r = _parse_explicit_rhs_items(rhs)
                    if kp_r or un_r:
                        known_pairs.extend(kp_r)
                        unknown_names.extend(un_r)
                        max_end = max(max_end, abs_cl_end)
                    in_explicit_rhs = True
                else:
                    rhs_hit = _resolve_exact_segment_label(rhs)
                    if rhs_hit is not None:
                        known_pairs.append(rhs_hit)
                        max_end = max(max_end, abs_cl_end)
                    else:
                        ms_r = list(_ALL_CLAIM_LABEL_RE.finditer(rhs))
                        if ms_r and ms_r[0].start() == 0:
                            l0 = ms_r[0].group("label")
                            after_l0 = rhs[ms_r[0].end():ms_r[0].end() + 1]
                            if not (l0 in ambig_1ch and after_l0 and "\u4e00" <= after_l0 <= "\u9fff"):
                                fgrp = _collect_forward_label_group(rhs, ms_r, 0)
                                max_end = max(max_end, abs_cl_end)
                                for fm in fgrp:
                                    lk = _ALL_CLAIM_LABEL_MAP.get(fm.group("label").lower(), "")
                                    if lk:
                                        known_pairs.append((fm.group("label"), lk))
                    in_explicit_rhs = False
                continue

            if in_explicit_rhs:
                if _has_any_top_kv_sep(cl) or _CLINICAL_CONTEXT_NOTE_RE.search(_strip_balanced_brackets(cl)[0]):
                    in_explicit_rhs = False
                else:
                    kp_c, un_c = _parse_explicit_rhs_items(cl)
                    if kp_c or un_c:
                        known_pairs.extend(kp_c)
                        unknown_names.extend(un_c)
                        max_end = max(max_end, abs_cl_end)
                    continue

            for o_s, o_e, i_s, i_e in _find_top_balanced_spans(cl_raw):
                inner_g = cl_raw[i_s:i_e]
                if inspect_brackets:
                    kp_g, un_g = _inspect_annotation_group(inner_g)
                else:
                    kp_g, un_g, _ = _extract_explicit_item_annotations(inner_g, inspect_brackets=False)
                if kp_g or un_g:
                    known_pairs.extend(kp_g)
                    unknown_names.extend(un_g)
                    max_end = max(max_end, scan_offset + sent_s + cl_s + o_e)

    return known_pairs, unknown_names, max_end


def _extract_attached_paren_annotations(after_txt: str) -> tuple[list[tuple[str, str]], list[str], int]:
    norm_txt = _norm_sup(after_txt or "")
    m_close = re.match(r"^[\s)）\]］】〕〗]+", norm_txt)
    offset = m_close.end() if m_close else 0
    groups, consumed = _consume_leading_bracket_groups(norm_txt[offset:])
    if not groups:
        return [], [], 0
    known_pairs: list[tuple[str, str]] = []
    unknown_names: list[str] = []
    for gp in groups:
        kp, un = _inspect_annotation_group(gp)
        known_pairs.extend(kp)
        unknown_names.extend(un)
    return known_pairs, unknown_names, offset + consumed


def _has_direct_post_gap(gap_txt: str) -> bool:
    rem = re.sub(r"^[\s)）\]］】〕〗]+", "", _norm_sup(gap_txt or ""))
    rem = re.sub(r"^(?:[（(\[［【〔〖]\s*)*(?:[:：=＝\-—·/、]\s*)?", "", rem).strip()
    if not rem:
        return True
    return _parse_item_field_clause(rem + "X") is not None


def _has_explicit_post_cue_gap(gap_txt: str) -> bool:
    rem = re.sub(r"^[\s)）\]］】〕〗]+", "", _norm_sup(gap_txt or ""))
    _, b_end = _consume_leading_bracket_groups(rem)
    rem = rem[b_end:]
    m_p = re.match(r"^\s*[,，;；。:：|\-—]+\s*(?:[（(\[［【〔〖]\s*)*(?P<cue>[\s\S]*)$", rem)
    if not m_p:
        return False
    cue = m_p.group("cue").strip()
    if not cue:
        return False
    if re.fullmatch(r"(?:即|系|实为|对应|为|是|属)\s*[:：=＝]?", cue):
        return True
    return _parse_item_field_clause(cue + "X") is not None


def _collect_trailing_label_group(norm_txt: str, matches: list[re.Match]) -> list[re.Match]:
    if not matches:
        return []
    grp = [matches[-1]]
    for idx in range(len(matches) - 2, -1, -1):
        gap = norm_txt[matches[idx].end():grp[-1].start()]
        in_open_par = _unclosed_bracket_depth(norm_txt[:matches[idx].start()]) > 0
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
        in_open_p = _unclosed_bracket_depth(norm_txt[:mi.start()]) > 0
        igap_after_close = re.sub(r"^[\s)）\]］】〕〗]+", "", igap)
        if (
            _POST_LABEL_GROUP_JOIN_RE.match(igap)
            or (in_open_p and re.match(r"^\s*[,，;；:：]\s*$", igap))
            or (igap_after_close and _has_explicit_post_cue_gap(igap_after_close))
        ):
            grp.append(mi)
        else:
            break
    return grp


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
    "aside", "main", "nav", "br", "hr", "svg", "text",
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
_COL_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}:\d{2}(?::\d{2})?))?$")
_FLEX_DATE_CELL_RE = re.compile(
    r"^\s*(?:(?P<y>20\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?|"
    r"(?P<m2>0?[1-9]|1[0-2])\s*月\s*(?P<d2>0?[1-9]|[12]\d|3[01])\s*日|"
    r"(?P<m3>0[1-9]|1[0-2])[-/.](?P<d3>0[1-9]|[12]\d|3[01]))"
    r"(?:\s+(?P<tm>\d{1,2}:\d{2}(?::\d{2})?))?\s*$"
)
_SVG_TRANSLATE_RE = re.compile(r"translate\(\s*([-+]?\d+(?:\.\d+)?)(?:[\s,]+([-+]?\d+(?:\.\d+)?))?\s*\)", re.IGNORECASE)


def _parse_svg_translate(transform_str: str) -> tuple[float, float]:
    tx, ty = 0.0, 0.0
    for m in _SVG_TRANSLATE_RE.finditer(transform_str or ""):
        tx += float(m.group(1))
        ty += float(m.group(2) or "0")
    return tx, ty


def _parse_svg_coord(raw_c: str | None) -> float | None:
    if not raw_c:
        return None
    m = re.match(r"^\s*([-+]?\d+(?:\.\d+)?)", raw_c)
    return float(m.group(1)) if m else None


def _resolve_flex_date_cell(raw_s: str, known_years: list[str]) -> tuple[str, str] | None:
    s = (raw_s or "").strip().replace("：", ":")
    m = _FLEX_DATE_CELL_RE.match(s)
    if not m:
        return None
    if m.group("y"):
        yr, mo, dy = int(m.group("y")), int(m.group("m")), int(m.group("d"))
    else:
        mo = int(m.group("m2") or m.group("m3"))
        dy = int(m.group("d2") or m.group("d3"))
        if len(known_years) == 1:
            yr = int(known_years[0])
        else:
            return f"UNRESOLVED_YEAR-{mo:02d}-{dy:02d}", (m.group("tm") or "")
    try:
        d_iso = datetime.date(yr, mo, dy).isoformat()
    except ValueError:
        return f"INVALID_DATE-{yr:04d}-{mo:02d}-{dy:02d}", (m.group("tm") or "")
    return d_iso, (m.group("tm") or "")


def _extract_trailing_unit_expr(after_txt: str) -> str:
    m = _TRAILING_UNIT_EXPR_RE.match(after_txt or "")
    return re.sub(r"\s+", " ", m.group("uexpr")).strip() if m else ""


def _normalize_lab_row_src(src: str) -> str | None:
    fp, sep, loc = (src or "").strip().partition("#")
    if not fp or not sep:
        return None
    m_r = re.fullmatch(r"(?:row|l|line)?\s*(\d+)", loc.strip(), re.IGNORECASE)
    return f"{fp}#row{int(m_r.group(1))}" if m_r else None


def _extract_dom_audit_data_with_quotes(
    html_txt: str,
) -> tuple[list[tuple[dict[str, str], str]], list[dict], list[dict], list[tuple[str, str]], list[list[dict]]]:
    from html.parser import HTMLParser

    class _DomAuditParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[dict] = []
            self.items: list[tuple[dict[str, str], str]] = []
            self.tables: list[dict] = []
            self.prose_runs: list[dict] = []
            self.verbatim_quotes: list[tuple[str, str]] = []
            self.svg_trees: list[list[dict]] = []
            self._cur_prose_frags: list[dict] = []
            self._next_g_id: int = 1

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
            for anc in reversed(self.stack):
                anc_s = anc["attrs"].get("data-mc-src", "")
                if anc_s and anc["tag"] in ("td", "th", "tr", "p", "li", "span", "strong", "b", "em", "i", "div", "section", "blockquote"):
                    inh_src = anc_s
                    break
            eff_amap = dict(amap, _inherited_src=inh_src) if (inh_src and not amap.get("data-mc-src")) else amap
            is_v_quote = (
                amap.get("data-mc-verbatim", "").lower() in ("1", "true", "yes")
                or (t == "q" and any(n["attrs"].get("data-mc-evidence-role", "").lower() == "hospital_verbatim" for n in self.stack))
            )
            if t == "tspan" and any(n["tag"] == "text" for n in self.stack):
                self._emit_block_sep()
            node = {
                "tag": t, "attrs": eff_amap, "tracked": tracked, "buf": [],
                "order": order_idx, "inline_styled": inline_styled,
                "v_quote_buf": [] if is_v_quote else None,
                "v_quote_src": amap.get("data-mc-src", "") or inh_src,
            }
            if t == "svg":
                tx_s, ty_s = _parse_svg_translate(amap.get("transform", ""))
                node["svg_texts"] = []
                node["svg_tx"] = tx_s
                node["svg_ty"] = ty_s
            elif t == "g":
                tx_g, ty_g = _parse_svg_translate(amap.get("transform", ""))
                node["g_id"] = self._next_g_id
                self._next_g_id += 1
                node["svg_tx"] = tx_g
                node["svg_ty"] = ty_g
            elif t == "text":
                svg_anc = next((n for n in reversed(self.stack) if "svg_texts" in n), None)
                if svg_anc is not None:
                    cum_tx = sum(float(n.get("svg_tx", 0.0)) for n in self.stack)
                    cum_ty = sum(float(n.get("svg_ty", 0.0)) for n in self.stack)
                    tx_t, ty_t = _parse_svg_translate(amap.get("transform", ""))
                    lx = _parse_svg_coord(amap.get("x"))
                    ly = _parse_svg_coord(amap.get("y"))
                    has_xy = (lx is not None or ly is not None or bool(amap.get("transform")))
                    g_path = tuple(int(n["g_id"]) for n in self.stack if "g_id" in n)
                    node["svg_text_rec"] = {
                        "buf": [],
                        "x": cum_tx + tx_t + (lx or 0.0),
                        "y": cum_ty + ty_t + (ly or 0.0),
                        "has_xy": has_xy,
                        "g_path": g_path,
                        "claim_orders": [order_idx] if amap.get("data-mc-claim") else [],
                        "in_slice": any("data-mc-slice" in n["attrs"] for n in self.stack) or ("data-mc-slice" in amap),
                        "in_caption": any(
                            n["tag"] == "figcaption"
                            or "fig-cap" in n["attrs"].get("class", "")
                            or n["attrs"].get("data-mc-role", "").lower() == "caption"
                            for n in self.stack
                        ),
                    }
                    for anc_c in reversed(self.stack):
                        if "data-mc-claim" in anc_c["attrs"] and not node["svg_text_rec"]["claim_orders"]:
                            node["svg_text_rec"]["claim_orders"].append(anc_c["order"])
                            break
            if tracked:
                self.items.append((eff_amap, ""))
            if t == "table":
                node["tbl"] = {"attrs": amap, "rows": []}
            elif t == "tr":
                for anc in reversed(self.stack):
                    if "tbl" in anc:
                        row_obj = {"cells": [], "in_thead": any(n["tag"] == "thead" for n in self.stack)}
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
                for anc in reversed(self.stack):
                    if "svg_text_rec" in anc:
                        anc["svg_text_rec"]["claim_orders"].append(order_idx)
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
                if "svg_text_rec" in node:
                    node["svg_text_rec"]["buf"].append(data)
                if node.get("v_quote_buf") is not None:
                    node["v_quote_buf"].append(data)
            in_strict_tbl = any(
                n["tag"] == "table" and n["attrs"].get("data-mc-lab-table", "").lower() == "strict"
                for n in self.stack
            )
            in_verbatim_q = any(n.get("v_quote_buf") is not None for n in self.stack)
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
                if "svg_text_rec" in popped:
                    st_rec = popped["svg_text_rec"]
                    st_clean = re.sub(r"\s+", " ", "".join(st_rec["buf"])).strip()
                    svg_anc = next((n for n in reversed(self.stack) if "svg_texts" in n), None)
                    if st_clean and svg_anc is not None:
                        svg_anc["svg_texts"].append({
                            "text": st_clean,
                            "x": st_rec["x"],
                            "y": st_rec["y"],
                            "has_xy": st_rec["has_xy"],
                            "g_path": st_rec["g_path"],
                            "dom_idx": len(svg_anc["svg_texts"]),
                            "claim_orders": list(st_rec["claim_orders"]),
                            "in_slice": st_rec["in_slice"],
                            "in_caption": st_rec["in_caption"],
                        })
                if "svg_texts" in popped and popped["svg_texts"]:
                    self.svg_trees.append(popped["svg_texts"])
                if popped.get("v_quote_buf") is not None:
                    vq_txt = re.sub(r"\s+", " ", "".join(popped["v_quote_buf"])).strip()
                    if vq_txt:
                        self.verbatim_quotes.append((vq_txt, popped.get("v_quote_src", "")))

    parser = _DomAuditParser()
    parser.feed(_strip_manifest_block(html_txt))
    parser._flush_prose_run()
    for rem_node in reversed(parser.stack):
        if rem_node["tracked"]:
            parser.items[rem_node["order"]] = (rem_node["attrs"], "".join(rem_node["buf"]).strip())
        if "tbl" in rem_node:
            parser.tables.append(rem_node["tbl"])
        if "svg_texts" in rem_node and rem_node["svg_texts"]:
            parser.svg_trees.append(rem_node["svg_texts"])
        if rem_node.get("v_quote_buf") is not None:
            vq_txt = re.sub(r"\s+", " ", "".join(rem_node["v_quote_buf"])).strip()
            if vq_txt:
                parser.verbatim_quotes.append((vq_txt, rem_node.get("v_quote_src", "")))
    return parser.items, parser.tables, parser.prose_runs, parser.verbatim_quotes, parser.svg_trees


def _extract_dom_audit_data(html_txt: str) -> tuple[list[tuple[dict[str, str], str]], list[dict], list[dict]]:
    items, tables, prose_runs, _, _ = _extract_dom_audit_data_with_quotes(html_txt)
    return items, tables, prose_runs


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
        r"(?:[×x*]?10\^9/L|[×x*]?10⁹/L|[×x*]?10\^3/[uμµ]L|[×x*]?10³/[uμµ]L|10\^12/L|10¹²/L|mL/min/1\.73m²|mL/min/1\.73m2|cm\s*H(?:2|₂)O|mm\s*H(?:2|₂)O)",
        "",
        tail_no_flag,
        flags=re.IGNORECASE,
    )
    extra_nums = _ASCII_NUM_RE.findall(tail_scrub)
    if extra_nums:
        return None, cmp_n, vis_flag, "", vis_ref, vis_lead, f"ambiguous multiple numbers in visible cell '{clean[:40]}'"

    cand_u = tail_no_flag.strip(" ()（）[]［］【】〔〕〖〗,，;；")
    vis_unit = cand_u
    return dec, cmp_n, vis_flag, vis_unit, vis_ref, vis_lead, None


def _parse_visible_claim_details(vis_txt: str) -> tuple[Decimal | None, str, str, str, str, str | None]:
    dec, cmp_n, vis_flag, vis_unit, vis_ref, _, err = _parse_visible_claim_details_ext(vis_txt)
    return dec, cmp_n, vis_flag, vis_unit, vis_ref, err


def _parse_table_row_label_and_unit(
    c0_txt: str, *, has_unit_col: bool
) -> tuple[str, str, list[str], list[tuple[str, str]], list[str], str]:
    work, parens = _consume_trailing_bracket_groups((c0_txt or "").strip())

    row_paren_unit = ""
    analyte_parens = parens
    if parens:
        g0 = parens[0]
        g0_norm = _norm_sup(g0)
        g0_hit = _resolve_exact_segment_label(g0_norm)
        g0_kp, g0_un = _inspect_annotation_group(g0)
        if g0_hit is None and not g0_kp and not g0_un and not _ALL_CLAIM_LABEL_RE.search(g0_norm):
            if not has_unit_col or (_extract_trailing_unit_expr(g0) == g0) or (g0.strip().lower() in _UNIT_SKIP_LOWER):
                row_paren_unit = g0
                analyte_parens = parens[1:]

    base_canon = clinical.canonical_test(_norm_sup(work))
    if not base_canon and not row_paren_unit and not analyte_parens:
        base_canon = clinical.canonical_test(_norm_sup(c0_txt))
    paren_canons: list[str] = []
    paren_pairs: list[tuple[str, str]] = []
    paren_unknowns: list[str] = []
    for gp in reversed(analyte_parens):
        kp_g, un_g = _inspect_annotation_group(gp)
        paren_pairs.extend(kp_g)
        paren_unknowns.extend(un_g)
        for _, l_key in kp_g:
            if l_key.startswith("lab:"):
                paren_canons.append(l_key.split(":", 1)[1])
    return work, base_canon, paren_canons, paren_pairs, paren_unknowns, row_paren_unit


def _parse_visible_claim_number(vis_txt: str) -> tuple[float | None, str | None]:
    dec, _, _, _, _, err = _parse_visible_claim_details(vis_txt)
    return (float(dec) if dec is not None else None), err


def _clock_times_match(t1: str, t2: str) -> bool:
    if not t1 or not t2:
        return (t1 or "").strip() == (t2 or "").strip()
    s1, b1 = _parse_clock_seconds(t1)
    s2, b2 = _parse_clock_seconds(t2)
    if s1 is not None and s2 is not None and not b1 and not b2:
        return s1 == s2
    return t1.strip() == t2.strip()


def _parse_table_header_analyte(hdr_txt: str) -> dict | None:
    clean = re.sub(r"\s+", " ", (hdr_txt or "")).strip()
    if not clean or clean.lower() in _UNIT_SKIP_LOWER:
        return None
    col_ref = ""
    m_ref = _INLINE_REF_RE.search(clean)
    if m_ref:
        col_ref = _norm_ref_str(m_ref.group(1))
        clean = (clean[:m_ref.start()] + " " + clean[m_ref.end():]).strip()
    work, base_canon, paren_canons, par_pairs, par_unks, col_unit = _parse_table_row_label_and_unit(
        clean, has_unit_col=False
    )
    if not base_canon and "/" in work and not clinical.canonical_test(_norm_sup(work)):
        lhs, _, rhs = work.rpartition("/")
        lhs_c = clinical.canonical_test(_norm_sup(lhs.strip()))
        rhs_u = rhs.strip()
        if lhs_c and (_UNIT_TOKEN_RE.match(rhs_u) or rhs_u.lower() in _UNIT_SKIP_LOWER):
            work, base_canon, col_unit = lhs.strip(), lhs_c, (col_unit or rhs_u)
    eff_canon = base_canon or (paren_canons[0] if len(set(paren_canons)) == 1 and not work.strip() else "")
    if not eff_canon and not base_canon and len(set(paren_canons)) == 1:
        # e.g. descriptive prefix with unique canonical abbreviation in parens, if work has no digits
        if not re.search(r"\d", work):
            eff_canon = paren_canons[0]
    score_key = ""
    if not eff_canon:
        w_norm = _norm_sup(work).strip().lower()
        hit_k = _ALL_CLAIM_LABEL_MAP.get(w_norm, "")
        if hit_k.startswith("score:"):
            score_key = hit_k
    if not eff_canon and not score_key:
        return None
    scrub_num = re.sub(
        r"(?:ca19-?9|ca-?125|il-?6|igg4|nrs-?2002|hba1c|ckd-?epi(?:\s*2021)?|10\^?\d+|10[⁰¹²³⁴⁵⁶⁷⁸⁹]+|1\.73m[²2])",
        "",
        work,
        flags=re.IGNORECASE,
    )
    if re.search(r"\d", scrub_num):
        return None
    lbl_key = f"lab:{eff_canon}" if eff_canon else score_key
    return {
        "raw": hdr_txt.strip(),
        "work": work,
        "canon": eff_canon,
        "score_key": score_key,
        "label_key": lbl_key,
        "unit": col_unit,
        "ref": col_ref,
        "paren_canons": paren_canons,
        "par_pairs": par_pairs,
        "par_unks": par_unks,
    }


def _verify_lab_candidate_against_ledger(
    canon: str,
    d_val: Decimal,
    labs_by_canon: dict[str, list[dict]],
    *,
    unit: str = "",
    flag: str = "",
    cmp_op: str = "",
    ref_range: str = "",
    bound_date: str = "",
    bound_time: str = "",
    require_date_if_multiday: bool = False,
    allow_peak: bool = False,
) -> tuple[dict | None, str | None]:
    c_recs = labs_by_canon.get(canon) or []
    if not c_recs:
        return None, f"analyte '{canon}' absent from ledger"
    norm_cmp = {"＞": ">", "＜": "<", "≥": ">=", "≤": "<=", "~": "≈"}.get(cmp_op or "", cmp_op or "")
    if allow_peak and not bound_date:
        max_dec = max(Decimal(str(cr["decimal"])) for cr in c_recs)
        cands = [cr for cr in c_recs if Decimal(str(cr["decimal"])) == max_dec]
    elif bound_date:
        cands = [cr for cr in c_recs if cr.get("date") == bound_date]
        if not cands:
            avail = sorted({cr.get("date", "") for cr in c_recs if cr.get("date")})
            return None, f"date mismatch for '{canon}': no ledger record on '{bound_date}' (available: {avail})"
        if bound_time:
            cands = [cr for cr in cands if _clock_times_match(cr.get("sample_time") or "", bound_time)]
            if not cands:
                return None, f"sample_time mismatch for '{canon}' on '{bound_date}' at '{bound_time}'"
        elif len({(cr["decimal"], _norm_ref_str(cr.get("ref_range") or "")) for cr in cands}) > 1:
            return None, f"ambiguous same-day '{canon}' records on '{bound_date}' without sample_time"
    else:
        distinct_dates = {cr.get("date") for cr in c_recs if cr.get("date")}
        distinct_vals = {(cr["decimal"], _norm_ref_str(cr.get("ref_range") or "")) for cr in c_recs}
        if require_date_if_multiday and len(distinct_dates) > 1 and len(distinct_vals) > 1:
            return None, f"unverifiable multi-date '{canon}' claim without bound sampling date across {sorted(distinct_dates)}"
        cands = c_recs

    u_clean = unit.strip()
    for cr in cands:
        if Decimal(str(cr["decimal"])) != d_val:
            continue
        if u_clean and u_clean != (cr.get("unit") or "").strip():
            continue
        if norm_cmp != (cr.get("comparator") or ""):
            continue
        if flag and flag != (cr.get("flag") or ""):
            continue
        if ref_range and not _ref_ranges_equal(ref_range, cr.get("ref_range") or ""):
            continue
        return cr, None
    ref0 = cands[0]
    return None, (
        f"expected {ref0['decimal']} {ref0.get('unit','')} (date={ref0.get('date','')}, "
        f"ref={ref0.get('ref_range','')!r}, flag={ref0.get('flag','')!r}, {ref0.get('source','')})"
    )


_PDF_INLINE_DATE_RE = re.compile(
    r"(?:(?P<y>20\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?|"
    r"(?<!\d)(?P<m2>0?[1-9]|1[0-2])\s*月\s*(?P<d2>0?[1-9]|[12]\d|3[01])\s*日|"
    r"(?:^\s*|(?<=\s)|(?<=[（(\[：:]))(?P<m3>0[1-9]|1[0-2])[-/](?P<d3>0[1-9]|[12]\d|3[01])(?=\s|[)）\]，,。；;]|$))"
    r"(?:\s+(?P<tm>\d{1,2}:\d{2}(?::\d{2})?))?"
)
_PDF_TRAILING_REF_RE = re.compile(
    r"^\s*(?:[,，·|/—\-]+\s*)?(?:[\[(（]?\s*(?:ref(?:erence)?(?:\s*range)?|参考(?:范围|区间|值)?|正常(?:范围|区间|值)?|区间)\s*[:：]?\s*"
    r"(?P<r1>(?:<=|≤|<|＜|>=|≥|>|＞)\s*[-+]?\d+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?\s*(?:–|—|−|-|~|～|至)\s*[-+]?\d+(?:\.\d+)?)\s*[\])）]?|"
    r"[\[(（]\s*(?P<r2>(?:<=|≤|<|＜|>=|≥|>|＞)\s*[-+]?\d+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?\s*(?:–|—|−|-|~|～|至)\s*[-+]?\d+(?:\.\d+)?)\s*[\])）]|"
    r"(?P<r3>(?:<=|≤|<|＜|>=|≥|>|＞)\s*[-+]?\d+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?\s*(?:–|—|−|-|~|～|至)\s*[-+]?\d+(?:\.\d+)?)(?=\s|$|[，,。；;]))",
    re.IGNORECASE,
)


def _extract_pdf_dates_in_text(txt: str, known_years: list[str]) -> list[tuple[str, str, int, int]]:
    out: list[tuple[str, str, int, int]] = []
    norm_c = (txt or "").replace("：", ":")
    for m in _PDF_INLINE_DATE_RE.finditer(norm_c):
        if m.group("y"):
            yr, mo, dy = int(m.group("y")), int(m.group("m")), int(m.group("d"))
        else:
            mo = int(m.group("m2") or m.group("m3"))
            dy = int(m.group("d2") or m.group("d3"))
            if len(known_years) == 1:
                yr = int(known_years[0])
            else:
                out.append((f"UNRESOLVED_YEAR-{mo:02d}-{dy:02d}", m.group("tm") or "", m.start(), m.end()))
                continue
        try:
            d_iso = datetime.date(yr, mo, dy).isoformat()
        except ValueError:
            d_iso = f"INVALID_DATE-{yr:04d}-{mo:02d}-{dy:02d}"
        out.append((d_iso, m.group("tm") or "", m.start(), m.end()))
    return out


def verify_html_claims_against_ledger(
    html_txt: str,
    ledger: dict,
    *,
    strict_deliverable: bool = False,
) -> tuple[list[dict], list[str]]:
    """Verify every `data-mc-claim`, `data-mc-src`, `data-mc-slice` anchor with exact tol=0.0 on source values,
    unit/ref-range/abnormal-flag parity, explicit derived separation, strict table cell `data-mc-claim` enforcement,
    and visible prose / figure-caption numeric verification."""
    verified, violations = [], []
    if ledger.get("catalog_error"):
        violations.append(str(ledger["catalog_error"]))
    metrics = ledger["metrics"]
    labs_by_canon = ledger.get("labs_by_canon") or {}
    file_lines = ledger["file_lines"]
    raw_files = ledger.get("raw_files") or {}
    dicom_series = ledger["dicom_series"]
    dicom_meta = ledger.get("dicom_series_meta") or {}
    imaging_meas = ledger.get("imaging_measurements") or set()

    anchor_items, tables, prose_runs, verbatim_quotes, svg_trees = _extract_dom_audit_data_with_quotes(html_txt)
    known_years = sorted(
        {
            cr["date"][:4]
            for recs in labs_by_canon.values()
            for cr in recs
            if isinstance(cr.get("date"), str) and len(cr["date"]) >= 4 and cr["date"][:4].isdigit()
        }
        | {
            m_yr.group(1)
            for fc in raw_files.values()
            for m_yr in re.finditer(r"\b(20\d{2})-\d{2}-\d{2}\b", fc or "")
        }
    )
    role_meta, _ = _extract_explicit_report_role(html_txt)
    is_strict_paper = (
        strict_deliverable
        or role_meta is not None
        or bool(re.search(r'class\s*=\s*["\'][^"\']*\b(?:paper|sheet|wrap|slide|deck|one-page|poster)\b', html_txt, re.IGNORECASE))
    )

    if raw_files and verbatim_quotes:
        norm_raw_files = {fp: re.sub(r"\s+", " ", fc).strip() for fp, fc in raw_files.items()}
        for vq_txt, vq_src in verbatim_quotes:
            if vq_src:
                v_fp, _, v_loc = vq_src.partition("#")
                if v_fp not in raw_files:
                    violations.append(f"verbatim quote cites missing source '{vq_src}': '{vq_txt[:36]}'")
                    continue
                src_lns = raw_files[v_fp].splitlines()
                l_nums = [int(n) for n in re.findall(r"\d+", v_loc)] if v_loc else []
                tgt_txt = (
                    re.sub(r"\s+", " ", "\n".join(src_lns[min(l_nums) - 1:max(l_nums)])).strip()
                    if (l_nums and 1 <= min(l_nums) and max(l_nums) <= len(src_lns))
                    else norm_raw_files[v_fp]
                )
                if vq_txt not in tgt_txt:
                    violations.append(f"tampered verbatim quote '{vq_txt[:36]}' does not match '{vq_src}' verbatim (tol=0.0)")
            elif not any(vq_txt in nfc for nfc in norm_raw_files.values()):
                violations.append(f"unbacked data-mc-verbatim quote '{vq_txt[:36]}' not found verbatim in patient records")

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
            local_trimmed = re.sub(r"[\s(（\[［【〔〖]+$", "", local_trimmed)
            head_before_par, pre_par_groups_rev = _consume_trailing_bracket_groups(local_trimmed)
            pre_par_pairs: list[tuple[str, str]] = []
            pre_par_unknowns: list[str] = []
            pre_head_grp: list[re.Match] = []
            if pre_par_groups_rev:
                pre_head_grp = _collect_trailing_label_group(
                    head_before_par, list(_ALL_CLAIM_LABEL_RE.finditer(head_before_par))
                )
                for gp_in in reversed(pre_par_groups_rev):
                    kp_p, un_p = _inspect_annotation_group(gp_in)
                    pre_par_pairs.extend(kp_p)
                    pre_par_unknowns.extend(un_p)
            tail_head_cl = _split_top_level(head_before_par, _CLAUSE_SPLIT_RE)[-1][0].strip()
            if tail_head_cl and len(_split_top_level(tail_head_cl, _COORD_SPLIT_RE)) >= 2:
                kp_th, un_th = _inspect_annotation_group(tail_head_cl)
                if kp_th and un_th:
                    pre_par_pairs.extend(kp_th)
                    pre_par_unknowns.extend(un_th)
            local_clause_before = _split_top_level(local_before, re.compile(r"[。!！?？\n]+"))[-1][0]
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
            if (
                has_next
                and after_matches
                and _NEXT_PRE_TAIL_RE.match(_strip_balanced_brackets(after_norm[after_matches[-1].end():])[0])
            ):
                next_grp = _collect_trailing_label_group(after_norm, after_matches)
                next_grp_start = len(after_matches) - len(next_grp)
                gap_before_next = after_norm[:after_matches[next_grp_start].start()]
                in_parens_next = _unclosed_bracket_depth(gap_before_next) > 0
                clause_brk_next = bool(re.search(r"[,，;；。!！?？\n]", gap_before_next))
                if not in_parens_next and (next_grp_start > 0 or has_local_pre or clause_brk_next):
                    cand_post_matches = after_matches[:next_grp_start]
                    after_cand_end = after_matches[next_grp_start].start()

            after_cand_slice = after_norm[:after_cand_end]
            trailing_par_pairs, par_unknowns, par_consumed_end = _extract_attached_paren_annotations(after_cand_slice)
            sent_parts = [sp[0] for sp in _split_top_level(after_cand_slice, re.compile(r"[。!！?？\n]+"))]
            post_exp_pairs, post_exp_unknowns, post_exp_end = _extract_explicit_item_annotations(sent_parts[0])
            for extra_sent in sent_parts[1:]:
                ex_inner = _strip_balanced_brackets(extra_sent)[0] or extra_sent
                if _parse_item_field_clause(ex_inner) is not None or _extract_explicit_item_annotations(extra_sent)[0]:
                    ep2, eu2, _ = _extract_explicit_item_annotations(extra_sent)
                    post_exp_pairs.extend(ep2)
                    post_exp_unknowns.extend(eu2)

            post_ms: list[re.Match] = []
            if cand_post_matches:
                m0 = cand_post_matches[0]
                gap0 = after_norm[:m0.start()]
                gap0_no_close = re.sub(r"^[\s)）\]］】〕〗]+", "", gap0)
                _, gap0_b_end = _consume_leading_bracket_groups(gap0_no_close)
                gap0_rem = gap0_no_close[gap0_b_end:]
                unlabeled_comma_attach = (
                    not has_local_pre
                    and not full_matches
                    and bool(re.match(r"^\s*[,，:：\-—]\s*$", gap0_rem))
                )
                bare_trailing_label_only = (
                    not has_next
                    and bool(re.match(r"^\s*[,，;；]\s*$", gap0_rem))
                    and bool(re.match(r"^\s*[.。!！?？;；)）\]］】〕〗]*$", after_norm[cand_post_matches[-1].end():]))
                )
                if _has_direct_post_gap(gap0) or _has_explicit_post_cue_gap(gap0) or unlabeled_comma_attach or bare_trailing_label_only:
                    post_ms = _collect_forward_label_group(after_norm, cand_post_matches, 0)
                    first_post_cl = _split_top_level(sent_parts[0], _CLAUSE_SPLIT_RE)[0][0].strip()
                    if first_post_cl and len(_split_top_level(first_post_cl, _COORD_SPLIT_RE)) >= 2:
                        kp_pc, un_pc = _inspect_annotation_group(first_post_cl)
                        if kp_pc and un_pc:
                            post_exp_pairs.extend(kp_pc)
                            post_exp_unknowns.extend(un_pc)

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
    svg_ref_by_order: dict[int, str] = {}

    for svg_nodes in svg_trees:
        classified_svg: list[dict] = []
        for tn in svg_nodes:
            raw_t = tn["text"]
            norm_t = _norm_sup(raw_t)
            has_self_claim = bool(_PROSE_CLAIM_RE.search(norm_t) or _PHYS_MEAS_RE.search(raw_t))
            if tn["claim_orders"] and _ALL_CLAIM_LABEL_RE.search(norm_t):
                has_self_claim = True
            if has_self_claim:
                continue
            dt_hit = _resolve_flex_date_cell(raw_t, known_years)
            if dt_hit is not None and not dt_hit[0].startswith(("INVALID_", "UNRESOLVED_")):
                classified_svg.append({**tn, "svg_kind": "date", "date_info": dt_hit})
                continue
            hdr_hit = _parse_table_header_analyte(raw_t)
            if hdr_hit is not None:
                classified_svg.append({**tn, "svg_kind": "label", "analyte_info": hdr_hit})
                continue
            if raw_t.lower() in _UNIT_SKIP_LOWER or _UNIT_TOKEN_RE.match(raw_t) or raw_t in ("mm", "cm", "mL", "ml", "cm3", "HU"):
                classified_svg.append({**tn, "svg_kind": "unit"})
                continue
            m_r_only = _INLINE_REF_RE.fullmatch(raw_t if raw_t[:1] in "([（" else f"({raw_t})")
            if m_r_only and _parse_decimal_strict(raw_t) is None:
                classified_svg.append({**tn, "svg_kind": "ref", "ref_str": m_r_only.group(1)})
                continue
            v_dec_s, _, _, _, _, v_lead_s, _ = _parse_visible_claim_details_ext(raw_t)
            if v_dec_s is not None and not v_lead_s:
                classified_svg.append({**tn, "svg_kind": "value", "v_dec": v_dec_s})

        axis_tick_idxs: set[int] = set()
        bare_vals = [
            (i, n) for i, n in enumerate(classified_svg)
            if n["svg_kind"] == "value" and n["has_xy"] and not n["claim_orders"] and _parse_decimal_strict(n["text"]) is not None
        ]
        for coord_k in ("x", "y"):
            buckets: dict[int, list[tuple[int, dict]]] = {}
            for i_b, n_b in bare_vals:
                buckets.setdefault(int(round(n_b[coord_k] / 2.0)), []).append((i_b, n_b))
            for b_list in buckets.values():
                if len(b_list) >= 3:
                    other_k = "y" if coord_k == "x" else "x"
                    b_sorted = sorted(b_list, key=lambda t: t[1][other_k])
                    nums_b = [float(t[1]["v_dec"]) for t in b_sorted]
                    diffs_b = [round(nums_b[j + 1] - nums_b[j], 6) for j in range(len(nums_b) - 1)]
                    if len(set(diffs_b)) == 1 and diffs_b[0] != 0:
                        axis_tick_idxs.update(t[0] for t in b_list)

        lbl_idxs = [i for i, n in enumerate(classified_svg) if n["svg_kind"] == "label"]
        val_idxs = [i for i, n in enumerate(classified_svg) if n["svg_kind"] == "value"]
        used_lbl: set[int] = set()
        used_val: set[int] = set()
        used_aux: set[int] = set()
        svg_pairs: list[tuple[int, int]] = []

        g_buckets: dict[int, list[int]] = {}
        for i_n, n in enumerate(classified_svg):
            if n["g_path"]:
                g_buckets.setdefault(n["g_path"][-1], []).append(i_n)
        for gid, g_members in g_buckets.items():
            g_lbls = [i for i in g_members if classified_svg[i]["svg_kind"] == "label"]
            g_vals = [i for i in g_members if classified_svg[i]["svg_kind"] == "value"]
            if len(g_lbls) == 1 and len(g_vals) == 1:
                svg_pairs.append((g_lbls[0], g_vals[0]))
                used_lbl.add(g_lbls[0])
                used_val.add(g_vals[0])

        cand_edges: list[tuple[float, int, int]] = []
        for li in lbl_idxs:
            if li in used_lbl:
                continue
            ln = classified_svg[li]
            for vi in val_idxs:
                if vi in used_val or vi in axis_tick_idxs:
                    continue
                vn = classified_svg[vi]
                same_g = bool(ln["g_path"] and vn["g_path"] and ln["g_path"][-1] == vn["g_path"][-1])
                g_bonus = 0.25 if same_g else 1.0
                if ln["has_xy"] and vn["has_xy"]:
                    dx = vn["x"] - ln["x"]
                    dy = vn["y"] - ln["y"]
                    if abs(dy) <= 28.0 and -15.0 <= dx <= 320.0:
                        cand_edges.append((g_bonus * ((max(0.0, dx) ** 2 + (dy * 2.0) ** 2) ** 0.5), li, vi))
                    elif abs(dx) <= 110.0 and -4.0 <= dy <= 120.0:
                        cand_edges.append((g_bonus * (((dx * 1.5) ** 2 + max(0.0, dy) ** 2) ** 0.5), li, vi))
                else:
                    ddom = vn["dom_idx"] - ln["dom_idx"]
                    if 0 < ddom <= 2 and not any(
                        classified_svg[k]["svg_kind"] in ("label", "value")
                        and ln["dom_idx"] < classified_svg[k]["dom_idx"] < vn["dom_idx"]
                        for k in range(len(classified_svg))
                    ):
                        cand_edges.append((g_bonus * float(ddom), li, vi))
        cand_edges.sort(key=lambda t: (t[0], t[1], t[2]))
        for _, li, vi in cand_edges:
            if li not in used_lbl and vi not in used_val:
                svg_pairs.append((li, vi))
                used_lbl.add(li)
                used_val.add(vi)

        svg_dates = [n for n in classified_svg if n["svg_kind"] == "date"]
        single_svg_dt = svg_dates[0]["date_info"] if len(svg_dates) == 1 else None

        for li, vi in svg_pairs:
            ln = classified_svg[li]
            vn = classified_svg[vi]
            ainfo = ln["analyte_info"]
            u_node = None
            r_node = None
            d_info = None
            for ai, an in enumerate(classified_svg):
                if ai in used_aux or an["svg_kind"] not in ("unit", "ref", "date"):
                    continue
                same_g_aux = bool(vn["g_path"] and an["g_path"] and vn["g_path"][-1] == an["g_path"][-1])
                adj_dom = 0 < (an["dom_idx"] - vn["dom_idx"]) <= 2
                near_xy = bool(
                    vn["has_xy"]
                    and an["has_xy"]
                    and (
                        (abs(an["y"] - vn["y"]) <= 22.0 and -10.0 <= (an["x"] - vn["x"]) <= 160.0)
                        or (abs(an["x"] - vn["x"]) <= 70.0 and 0.0 <= (an["y"] - vn["y"]) <= 48.0)
                    )
                )
                if an["svg_kind"] == "unit" and u_node is None and (same_g_aux or near_xy or (not vn["has_xy"] and adj_dom)):
                    u_node = an
                    used_aux.add(ai)
                elif an["svg_kind"] == "ref" and r_node is None and (same_g_aux or near_xy or (not vn["has_xy"] and adj_dom)):
                    r_node = an
                    used_aux.add(ai)
                elif an["svg_kind"] == "date" and d_info is None and (
                    same_g_aux
                    or (
                        vn["has_xy"]
                        and an["has_xy"]
                        and (abs(an["y"] - vn["y"]) <= 22.0 or abs(an["x"] - vn["x"]) <= 70.0)
                    )
                ):
                    d_info = an["date_info"]
            if d_info is None and single_svg_dt is not None:
                d_info = single_svg_dt

            if vn["claim_orders"]:
                for c_ord in vn["claim_orders"]:
                    p_entry = prose_ctx_by_order.setdefault(
                        c_ord,
                        {
                            "before_text": ln["text"],
                            "after_text": "",
                            "pre_labels": [],
                            "post_labels": [],
                            "trailing_par_labels": [],
                            "explicit_unknown_items": [],
                            "in_caption": vn["in_caption"],
                            "in_table_cell": False,
                        },
                    )
                    p_entry["pre_labels"].append((ainfo["work"] or ln["text"], ainfo["label_key"]))
                    p_entry["explicit_unknown_items"].extend(ainfo["par_unks"])
                    if u_node is not None and c_ord not in trailing_unit_by_order:
                        trailing_unit_by_order[c_ord] = u_node["text"]
                    elif ainfo["unit"] and c_ord not in trailing_unit_by_order:
                        trailing_unit_by_order[c_ord] = ainfo["unit"]
                    if r_node is not None:
                        svg_ref_by_order[c_ord] = r_node["ref_str"]
                    elif ainfo["ref"]:
                        svg_ref_by_order[c_ord] = ainfo["ref"]
                    if d_info is not None and c_ord not in col_dt_by_order:
                        col_dt_by_order[c_ord] = d_info
                continue

            if vn["in_slice"]:
                continue
            v_dec, v_cmp, v_flag, v_unit, v_ref, _, _ = _parse_visible_claim_details_ext(vn["text"])
            if v_dec is None:
                continue
            eff_u = v_unit or (u_node["text"] if u_node else "") or ainfo["unit"]
            eff_r = v_ref or (r_node["ref_str"] if r_node else "") or ainfo["ref"]
            eff_d, eff_t = d_info if d_info is not None else ("", "")
            disp_svg = f"{ln['text']} {vn['text']}" + (f" {u_node['text']}" if (u_node and not v_unit) else "")
            if ainfo["canon"]:
                hit_svg, err_svg = _verify_lab_candidate_against_ledger(
                    ainfo["canon"],
                    v_dec,
                    labs_by_canon,
                    unit=eff_u,
                    flag=v_flag,
                    cmp_op=v_cmp,
                    ref_range=eff_r,
                    bound_date=eff_d,
                    bound_time=eff_t,
                    require_date_if_multiday=is_strict_paper,
                )
                if hit_svg is None:
                    violations.append(f"SVG split <text> lab value/unit/range/date mismatch '{disp_svg}': {err_svg} (tol=0.0)")
                elif is_strict_paper or vn["in_caption"]:
                    violations.append(
                        f"unanchored clinical numeric claim in inline SVG split <text> (wrap in data-mc-claim): '{disp_svg}'"
                    )
            elif ainfo["score_key"]:
                skey_s = ainfo["score_key"]
                if skey_s not in metrics:
                    violations.append(f"unbacked SVG split <text> score claim '{disp_svg}' ({skey_s} absent from ledger)")
                else:
                    st_s = metrics[skey_s]
                    st_tol_s = Decimal(str(st_s.get("max_tol", "0.05")))
                    st_u_s = st_s.get("unit", "")
                    if abs(v_dec - Decimal(str(st_s["decimal"]))) > st_tol_s or (eff_u and eff_u != st_u_s):
                        violations.append(
                            f"SVG split <text> score mismatch '{disp_svg}' != ledger {st_s['decimal']} {st_u_s} ({skey_s})"
                        )
                    elif is_strict_paper or vn["in_caption"]:
                        violations.append(
                            f"unanchored score claim in inline SVG split <text> (wrap in data-mc-claim): '{disp_svg}'"
                        )

        for vi in val_idxs:
            if vi in used_val or vi in axis_tick_idxs:
                continue
            vn = classified_svg[vi]
            if vn["claim_orders"] or vn["in_slice"] or not (is_strict_paper or vn["in_caption"]):
                continue
            for ai, an in enumerate(classified_svg):
                if ai in used_aux or an["svg_kind"] != "unit" or an["text"] not in ("mm", "cm", "mL", "ml", "cm3", "HU"):
                    continue
                same_g_p = bool(vn["g_path"] and an["g_path"] and vn["g_path"][-1] == an["g_path"][-1])
                near_p = (
                    (vn["has_xy"] and an["has_xy"] and abs(an["y"] - vn["y"]) <= 20.0 and 0.0 <= (an["x"] - vn["x"]) <= 120.0)
                    or (not vn["has_xy"] and an["dom_idx"] == vn["dom_idx"] + 1)
                )
                if same_g_p or near_p:
                    u_pm_s = "ml" if an["text"].lower() == "ml" else (an["text"].upper() if an["text"].upper() == "HU" else an["text"].lower())
                    if (vn["v_dec"].normalize(), u_pm_s) not in imaging_meas:
                        violations.append(
                            f"unbacked inline SVG split <text> quantitative measurement '{vn['text']} {an['text']}' not found in ledger"
                        )
                    used_aux.add(ai)
                    break

    for tbl in tables:
        is_strict_tbl = tbl["attrs"].get("data-mc-lab-table", "").lower() == "strict"
        label_col: int = 0
        unit_col: int | None = None
        ref_col: int | None = None
        write_cols: set[int] = set()
        meta_cols: set[int] = set()
        date_row_cols: set[int] = set()
        time_row_cols: set[int] = set()
        date_cols: dict[int, tuple[str, str]] = {}
        analyte_cols: dict[int, dict] = {}
        header_row_idx: int | None = None

        for r_idx, r_obj in enumerate(tbl["rows"]):
            cells = r_obj["cells"]
            if not cells:
                continue
            cell_txts = [re.sub(r"\s+", " ", "".join(c["buf"])).strip() for c in cells]
            is_all_th = all(c["tag"] == "th" for c in cells)
            is_thead_row = bool(r_obj.get("in_thead"))
            has_col_analytes = len(cells) >= 2 and any(_parse_table_header_analyte(ct) is not None for ct in cell_txts[1:])
            c0_low = cell_txts[0].lower()
            is_td_hdr = (
                r_idx == 0
                and len(cells) >= 2
                and (
                    (cells[0]["tag"] == "th" and has_col_analytes)
                    or (
                        any(k in c0_low for k in ("日期", "采样", "时间", "检验项目", "检查项目", "项目", "指标", "date", "time", "analyte", "test"))
                        and (
                            has_col_analytes
                            or any(k in " ".join(cell_txts[1:]).lower() for k in ("结果", "数值", "单位", "参考", "result", "value", "unit", "range"))
                        )
                    )
                )
            )
            if is_all_th or is_thead_row or is_td_hdr:
                header_row_idx = r_idx
                for cidx, th_txt_raw in enumerate(cell_txts):
                    th_txt = th_txt_raw.lower()
                    res_cdt = _resolve_flex_date_cell(th_txt_raw, known_years)
                    if res_cdt is not None and not res_cdt[0].startswith("INVALID_"):
                        date_cols[cidx] = res_cdt
                        continue
                    if th_txt in ("单位", "unit", "units"):
                        unit_col = cidx
                    elif any(k in th_txt for k in ("参考", "区间", "ref", "range")):
                        ref_col = cidx
                    elif any(k in th_txt for k in ("手填", "handwritten")):
                        write_cols.add(cidx)
                    elif any(k in th_txt for k in ("检验项目", "检查项目", "项目", "指标", "评估维度", "analyte", "lab test", "test")):
                        label_col = cidx
                    elif any(k in th_txt for k in ("采样日期", "采样时间", "检验日期", "检查日期", "复查日期", "日期", "sample date", "sample time", "date")):
                        date_row_cols.add(cidx)
                        meta_cols.add(cidx)
                    elif th_txt in ("时间", "time"):
                        time_row_cols.add(cidx)
                        meta_cols.add(cidx)
                    elif any(k in th_txt for k in ("核验", "来源", "要点", "说明", "备注", "解读", "结论", "操作", "review", "source", "note", "comment", "remark", "action")):
                        meta_cols.add(cidx)
                    else:
                        ahdr = _parse_table_header_analyte(th_txt_raw)
                        if ahdr is not None:
                            analyte_cols[cidx] = ahdr
                break

        for r_idx, r_obj in enumerate(tbl["rows"]):
            cells = r_obj["cells"]
            if len(cells) < 2 or r_idx == header_row_idx or all(c["tag"] == "th" for c in cells):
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

            row_dt: tuple[str, str] | None = None
            cand_dt_cols = list(sorted(date_row_cols))
            if not cand_dt_cols and analyte_cols and 0 not in analyte_cols and 0 not in (unit_col, ref_col):
                cand_dt_cols = [0]
            for dc_i in cand_dt_cols:
                if dc_i >= len(cells):
                    continue
                dc_txt = re.sub(r"\s+", " ", "".join(cells[dc_i]["buf"])).strip()
                if not dc_txt or dc_txt in ("—", "-"):
                    continue
                res_rdt = _resolve_flex_date_cell(dc_txt, known_years)
                if res_rdt is not None:
                    r_d, r_t = res_rdt
                    if not r_t and time_row_cols:
                        for tc_i in sorted(time_row_cols):
                            if tc_i < len(cells):
                                tc_txt = re.sub(r"\s+", " ", "".join(cells[tc_i]["buf"])).strip()
                                if _parse_clock_seconds(tc_txt)[0] is not None:
                                    r_t = tc_txt
                                    break
                    row_dt = (r_d, r_t)
                    break
                if dc_i in date_row_cols or (analyte_cols and _parse_table_header_analyte(dc_txt) is None):
                    row_dt = (f"UNPARSEABLE_DATE:{dc_txt[:24]}", "")
                    break

            eff_lbl_col = label_col if label_col < len(cells) else 0
            c0_txt = re.sub(r"\s+", " ", "".join(cells[eff_lbl_col]["buf"])).strip()
            row_analyte_info = (
                _parse_table_header_analyte(c0_txt)
                if (eff_lbl_col not in analyte_cols and eff_lbl_col not in date_row_cols and eff_lbl_col not in time_row_cols)
                else None
            )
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
                acol_info = analyte_cols.get(cidx)
                eff_cell_dt = date_cols.get(cidx) or row_dt
                for a_ord in cell.get("anchor_orders") or []:
                    if eff_cell_dt is not None:
                        col_dt_by_order[a_ord] = eff_cell_dt
                    if cattrs.get("data-mc-src"):
                        cell_src_by_order.setdefault(a_ord, cattrs["data-mc-src"])
                    if acol_info is not None:
                        table_ctx_by_order[a_ord] = {
                            "label_txt": acol_info["raw"],
                            "has_unit_col": unit_col is not None,
                            "unit_cell_txt": unit_cell_txt,
                            "has_ref_col": bool(acol_info["ref"]) or (ref_col is not None),
                            "ref_cell_txt": acol_info["ref"] or ref_cell_txt,
                            "is_strict_tbl": is_strict_tbl,
                            "in_date_col": True,
                            "cell_plain": plain,
                            "cell_claim_count": c_claim_cnt,
                        }
                    elif cidx != eff_lbl_col and cidx not in date_row_cols and cidx not in time_row_cols:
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
                if cidx in date_row_cols or cidx in time_row_cols or (cidx == eff_lbl_col and acol_info is None):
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

                if not plain or plain.lower() in _UNIT_SKIP_LOWER:
                    continue
                has_claim_anchor = bool(cattrs.get("data-mc-claim") or cell["child_claims"])
                if not is_strict_tbl:
                    if cidx in meta_cols and acol_info is None:
                        continue
                    if acol_info is None and _resolve_flex_date_cell(plain, known_years) is not None:
                        continue
                    if re.search(r"\d", plain) and not has_claim_anchor:
                        tgt_info = acol_info or row_analyte_info
                        if tgt_info is not None:
                            t_dec, t_cmp, t_flag, t_unit, t_ref, t_lead, t_err = _parse_visible_claim_details_ext(plain)
                            if t_dec is None or t_lead:
                                if acol_info is not None or len(plain) <= 28:
                                    violations.append(
                                        f"unverifiable numeric cell '{plain[:40]}' for '{tgt_info['raw'][:28]}' in HTML table ({t_err or 'unexpected prefix'})"
                                    )
                                continue
                            eff_tu = t_unit or tgt_info["unit"] or unit_cell_txt
                            eff_tr = t_ref or tgt_info["ref"] or ref_cell_txt
                            b_d, b_t = eff_cell_dt if eff_cell_dt is not None else ("", "")
                            if tgt_info["canon"]:
                                hit_t, err_t = _verify_lab_candidate_against_ledger(
                                    tgt_info["canon"],
                                    t_dec,
                                    labs_by_canon,
                                    unit=eff_tu,
                                    flag=t_flag,
                                    cmp_op=t_cmp,
                                    ref_range=eff_tr,
                                    bound_date=b_d,
                                    bound_time=b_t,
                                    require_date_if_multiday=(is_strict_paper or acol_info is not None),
                                )
                                if hit_t is None:
                                    violations.append(
                                        f"HTML table lab mismatch for '{tgt_info['canon']}' ('{plain[:36]}'"
                                        f"{f' on {b_d}' if b_d else ''}): {err_t} (tol=0.0)"
                                    )
                                elif is_strict_paper:
                                    violations.append(
                                        f"unanchored numeric cell for lab '{tgt_info['canon']}' in table (missing data-mc-claim, tol=0.0): '{plain[:40]}'"
                                    )
                            elif tgt_info["score_key"]:
                                sk_t = tgt_info["score_key"]
                                if sk_t not in metrics:
                                    violations.append(f"unbacked HTML table score cell '{plain[:36]}' ({sk_t} absent from ledger)")
                                else:
                                    st_t = metrics[sk_t]
                                    tol_t = Decimal(str(st_t.get("max_tol", "0.05")))
                                    if abs(t_dec - Decimal(str(st_t["decimal"]))) > tol_t or (eff_tu and eff_tu != st_t.get("unit", "")):
                                        violations.append(
                                            f"HTML table score mismatch for '{sk_t}': '{plain[:36]}' != ledger {st_t['decimal']} {st_t.get('unit','')}"
                                        )
                                    elif is_strict_paper:
                                        violations.append(
                                            f"unanchored score cell for '{sk_t}' in table (missing data-mc-claim): '{plain[:40]}'"
                                        )
                    continue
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
                if ct.get("date") == col_d and (not col_t or _clock_times_match(ct.get("sample_time") or "", col_t))
            ]
            if not col_cands:
                violations.append(
                    f"claim '{ckey}' date/time {[(ct.get('date'), ct.get('sample_time')) for ct in cand_truths]} "
                    f"contradicts table/SVG date '{col_d}{(' ' + col_t) if col_t else ''}'"
                )
                continue
            cand_truths = col_cands
            truth = col_cands[0]
        if (want_dt or want_tm) and (truth.get("kind") == "source" or ckey.startswith("derived:lab_harmonized")):
            dt_cands = [
                ct for ct in cand_truths
                if (not want_dt or ct.get("date") == want_dt)
                and (not want_tm or _clock_times_match(ct.get("sample_time") or "", want_tm))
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
        vis_lead_clean = re.sub(r"^[\s(（\[［【〔〖]+$", "", vis_lead_clean)
        vis_lead_matched = False
        if vis_lead_clean:
            lead_norm = _norm_sup(vis_lead_clean)
            lead_ms = _collect_trailing_label_group(lead_norm, list(_ALL_CLAIM_LABEL_RE.finditer(lead_norm)))
            lh_txt, lp_groups_rev = _consume_trailing_bracket_groups(lead_norm)
            lead_head_ms: list[re.Match] = []
            lead_par_pairs: list[tuple[str, str]] = []
            lead_par_unks: list[str] = []
            if lp_groups_rev:
                lead_head_ms = _collect_trailing_label_group(lh_txt, list(_ALL_CLAIM_LABEL_RE.finditer(lh_txt)))
                for gp_lp in reversed(lp_groups_rev):
                    kp_lp, un_lp = _inspect_annotation_group(gp_lp)
                    lead_par_pairs.extend(kp_lp)
                    lead_par_unks.extend(un_lp)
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
            work_lbl, base_canon, paren_canons, row_par_pairs, row_par_unks, row_p_unit = _parse_table_row_label_and_unit(
                row_lbl, has_unit_col=tctx["has_unit_col"]
            )
            row_exp_pairs, row_exp_unks, _ = _extract_explicit_item_annotations(row_lbl)
            for r_raw, r_key in [*row_exp_pairs, *row_par_pairs]:
                if r_key and not _label_matches_claim(r_key, ckey, truth):
                    violations.append(
                        f"table row explicit item label '{r_raw[:32]}' ({r_key}) contradicts claim '{ckey}'"
                    )
                    claim_ok = False
            for r_unk in [*row_exp_unks, *row_par_unks]:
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
                        if not _ref_ranges_equal(r_cell, truth.get("ref_range", "")):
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
                if "data-mc-ref" in attrs and not _ref_ranges_equal(attrs["data-mc-ref"], exp_ref):
                    m_errs.append(f"claim '{ckey}' data-mc-ref mismatch: {attrs['data-mc-ref']!r} != source {exp_ref!r}")
                eff_vref = vis_ref or svg_ref_by_order.get(item_order, "")
                if eff_vref and not _ref_ranges_equal(eff_vref, exp_ref):
                    m_errs.append(f"claim '{ckey}' visible reference-range mismatch: {eff_vref!r} != source {exp_ref!r}")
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

        if in_cap or (is_strict_paper and not pr.get("in_strict_table")):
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
        if pr.get("in_strict_table") and not in_cap:
            continue
        seg_norm = _norm_sup(seg)
        for m_pc in _PROSE_CLAIM_RE.finditer(seg_norm):
            if _overlaps_anchored(m_pc.start("num"), m_pc.end("num"), include_slice=False):
                continue
            conn = (m_pc.group("conn") or "")
            unit_p = (m_pc.group("unit") or "").strip()
            cmp_p = (m_pc.group("cmp") or "").strip()
            flag_p = (m_pc.group("flag") or "").strip()
            num_s = m_pc.group("num")
            after_full_h = seg[m_pc.end():]
            after_seg = after_full_h[:24]
            u_end_h = 0
            if not unit_p:
                m_tuh = _TRAILING_UNIT_EXPR_RE.match(after_seg)
                if m_tuh:
                    unit_p = re.sub(r"\s+", " ", m_tuh.group("uexpr")).strip()
                    u_end_h = m_tuh.end()
            if not conn.strip() and not unit_p and not cmp_p and not flag_p:
                if not conn:
                    continue
            if cmp_p and re.match(r"^\s*(?:分|点|pts?)?\s*(?:提示|建议|需|考虑|属于|定义为|indicates|suggests)", after_seg, re.IGNORECASE):
                continue
            m_trh = _PDF_TRAILING_REF_RE.match(after_full_h[u_end_h:])
            prose_ref_h = (m_trh.group("r1") or m_trh.group("r2") or m_trh.group("r3") or "").strip() if m_trh else ""
            if not unit_p and not prose_ref_h and re.match(r"^\s*[-/]\s*\d", after_seg):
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
                before_cl_h = re.split(r"[;；。!！?？\n]", seg[:m_pc.start()])[-1]
                cl_dts_h = _extract_pdf_dates_in_text(before_cl_h, known_years)
                is_pk_h = bool(re.search(r"(?:峰值|最高)", before_cl_h + conn))
                b_d_h, b_t_h = (cl_dts_h[-1][0], cl_dts_h[-1][1]) if (cl_dts_h and not is_pk_h) else ("", "")
                exact_hit, err_ph = _verify_lab_candidate_against_ledger(
                    canon, d_pc, labs_by_canon,
                    unit=unit_p, flag=flag_p, cmp_op=cmp_p, ref_range=prose_ref_h,
                    bound_date=b_d_h, bound_time=b_t_h, allow_peak=is_pk_h,
                )
                if exact_hit is None:
                    violations.append(
                        f"prose/caption lab value/unit/flag/date mismatch '{disp_m}': {err_ph}"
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


_PDF_ROW_LAB_RE = re.compile(
    r"^\s*(?:\d{1,3}[\s.、]+)?(?P<test>[A-Za-z\u4e00-\u9fffα-ωΑ-Ω][A-Za-z0-9\u4e00-\u9fffα-ωΑ-Ω()（）/_+\-· ]{0,32}?)"
    r"(?:\t+|\s{2,})(?P<val>(?:≈|~|>=|<=|≥|≤|>|＞|<|＜)?[-+]?\d+(?:\.\d+)?(?:\s*[↑↓HL])?)"
    r"(?:(?:\t+|\s+)(?:(?P<arrow>[↑↓HL])\s+)?(?P<rest>[^\r\n]{1,64}))?\s*$"
)
_PDF_NON_SAMPLE_DATE_PREFIX_RE = re.compile(
    r"(?:"
    r"(?:检验报告|检查报告|出报告|报告|签发|打印|印制|审核|核准|批准|签字|发布|出单|生成|制表|导出|核收|接收|收标本|送达|开单|申请|入院|出院|出生)\s*(?:日期|时间)"
    r"|(?:报告|签发|打印|审核|核准|生成|制表|导出|发布)\s*[:=：]"
    r"|\b(?:date|time)\s+of\s+(?:report(?:ing)?|issue|issuance|print(?:ing)?|verif(?:ication|ying)|review|sign(?:ing)?|release)"
    r"|\b(?:report(?:ed|ing)?|issue(?:d)?|print(?:ed)?|verif(?:y|ied)|review(?:ed)?|audit(?:ed)?|sign(?:ed)?|"
    r"approv(?:al|ed)|releas(?:e|ed)|generat(?:ed)?|export(?:ed)?|publish(?:ed)?|receiv(?:ed)?|receipt|"
    r"admi(?:ssion|tted)|discharg(?:e|ed)|birth|dob)\s*(?:date|time|datetime|dt|at|on)\b"
    r"|\b(?:report(?:ed)?|issued|printed|verified|reviewed|signed|approved|released|generated|exported)\s*[:=：]"
    r")\s*[:=：\-—]?\s*$",
    re.IGNORECASE,
)
_PDF_SAMPLE_DATE_PREFIX_RE = re.compile(
    r"(?:"
    r"(?:采样|采检|标本(?:采集)?|样本(?:采集)?|采血|抽血|采集|送检)\s*(?:日期|时间)?"
    r"|(?:检验|检查|复查|化验|测定|检测)\s*(?:日期|时间)"
    r"|\b(?:date|time)\s+of\s+(?:sampl(?:e|ing)|specimen|collection|blood\s+draw|draw)"
    r"|\b(?:sampl(?:e|ed|ing)(?:\s+collection)?|specimen(?:\s+collection)?|collection|blood\s+draw|draw|"
    r"test(?:ing)?|assay)\s*(?:date|time|datetime|dt)\b"
    r"|\b(?:sampl(?:e|ed|ing)|collected|drawn)(?:\s+(?:on|at))?\s*[:=：]"
    r"|\b(?:collected|sampled|drawn)\s+(?:on|at)\b"
    r")\s*[:=：\-—]?\s*$",
    re.IGNORECASE,
)
_PDF_NON_SAMPLE_COL_HDR_RE = re.compile(
    r"^(?:(?:检验|出)?报告|签发|打印|审核|核准|生成|制表|导出|接收|核收)(?:日期|时间)?$"
    r"|^(?:report(?:ed|ing)?|issue(?:d)?|print(?:ed)?|verif(?:y|ied)|review(?:ed)?|generat(?:ed)?|export(?:ed)?)"
    r"(?:\s*(?:date|time|datetime|dt))?$",
    re.IGNORECASE,
)


def _extract_pdf_dates_with_roles(txt: str, known_years: list[str]) -> list[tuple[str, str, int, int, str]]:
    raw_dts = _extract_pdf_dates_in_text(txt, known_years)
    if not raw_dts:
        return []
    norm_c = (txt or "").replace("：", ":")
    out: list[tuple[str, str, int, int, str]] = []
    prev_end = 0
    for d_iso, tm_s, s_i, e_i in raw_dts:
        ln_start = norm_c.rfind("\n", 0, s_i) + 1
        seg_pre = norm_c[max(prev_end, ln_start, s_i - 64):s_i]
        if _PDF_NON_SAMPLE_DATE_PREFIX_RE.search(seg_pre):
            role = "non_sample"
        elif _PDF_SAMPLE_DATE_PREFIX_RE.search(seg_pre):
            role = "sample"
        else:
            role = "generic"
        out.append((d_iso, tm_s, s_i, e_i, role))
        prev_end = e_i
    return out


def verify_pdf_deliverable_against_ledger(
    pdf_bytes: bytes,
    ledger: dict,
    *,
    label: str = "report.pdf",
    strict_deliverable: bool = False,
) -> tuple[list[dict], list[str]]:
    """Verify deliverable PDF reports (single-page cards, body prose, tables, captions) with exact tol=0.0 on source values."""
    from . import intake_local

    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF-"):
        return [], [f"{label}: invalid or empty PDF deliverable"]
    if not shutil.which("pdftotext"):
        return [], [f"{label}: pdftotext backend unavailable; refusing unverified PDF deliverable"]
    out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=pdf_bytes, check=False, capture_output=True, timeout=60)
    if out.returncode != 0:
        return [], [f"{label}: pdftotext failed on PDF deliverable"]
    pdf_txt = out.stdout.decode("utf-8", errors="replace")
    if not pdf_txt.strip():
        return [], [f"{label}: PDF deliverable lacks verifiable embedded text layer (scanned/blank PDF deliverable forbidden)"]

    raw_files = ledger.get("raw_files") or {}
    norm_raw_vals = [re.sub(r"\s+", " ", fc).strip() for fc in raw_files.values() if fc]
    scrubbed = pdf_txt
    for m_q in re.finditer(r"(?:“([^”\n]{4,})”|\"([^\"\n]{4,})\"|「([^」\n]{4,})」)", pdf_txt):
        q_in = re.sub(r"\s+", " ", next(g for g in m_q.groups() if g is not None)).strip()
        if any(q_in in nfc for nfc in norm_raw_vals):
            scrubbed = scrubbed.replace(m_q.group(0), " ")

    verified: list[dict] = []
    violations: list[str] = []
    metrics = ledger["metrics"]
    labs_by_canon = ledger.get("labs_by_canon") or {}
    imaging_meas = ledger.get("imaging_measurements") or set()
    known_years = sorted(
        {
            cr["date"][:4]
            for recs in labs_by_canon.values()
            for cr in recs
            if isinstance(cr.get("date"), str) and len(cr["date"]) >= 4 and cr["date"][:4].isdigit()
        }
        | {
            m_yr.group(1)
            for fc in raw_files.values()
            for m_yr in re.finditer(r"\b(20\d{2})-\d{2}-\d{2}\b", fc or "")
        }
    )

    for m_pm in _PHYS_MEAS_RE.finditer(scrubbed):
        d_pm = _parse_decimal_strict(m_pm.group(1))
        u_pm = m_pm.group(2)
        u_norm = "ml" if u_pm.lower() == "ml" else (u_pm.upper() if u_pm.upper() == "HU" else u_pm.lower())
        if d_pm is not None:
            if (d_pm.normalize(), u_norm) not in imaging_meas:
                violations.append(f"{label}: unbacked PDF quantitative measurement '{m_pm.group(0)}' not in ledger (tol=0.0)")
            else:
                verified.append({"claim": f"imaging:{u_norm}", "kind": "source", "value": float(d_pm), "source": "imaging"})

    doc_dts_roled = _extract_pdf_dates_with_roles(scrubbed, known_years)
    all_doc_dates = {d_i for d_i, _, _, _, _ in doc_dts_roled if not d_i.startswith("INVALID_")}
    req_multiday = (
        strict_deliverable
        or len(all_doc_dates) > 1
        or any(r_i == "non_sample" for _, _, _, _, r_i in doc_dts_roled)
    )

    active_doc_date = ""
    active_doc_time = ""
    active_analyte_cols: list[dict | None] | None = None
    active_date_cols: list[tuple[str, str] | None] | None = None
    active_hdr_has_unit_col = False
    active_hdr_has_ref_col = False

    for raw_ln in scrubbed.splitlines():
        ln_strip = raw_ln.strip()
        if not ln_strip:
            active_analyte_cols = None
            active_date_cols = None
            continue

        cols = [c.strip() for c in re.split(r"\t+|\s{2,}", ln_strip) if c.strip()]
        if len(cols) >= 2:
            parsed_acols = [_parse_table_header_analyte(c) for c in cols]
            c0_low_p = cols[0].lower()
            if (
                any(k in c0_low_p for k in ("日期", "采样", "时间", "date", "time"))
                and sum(1 for a in parsed_acols[1:] if a is not None) >= 1
                and all(a is not None or any(k in cols[idx].lower() for k in ("时间", "备注", "核验", "time", "review", "note")) for idx, a in enumerate(parsed_acols[1:], 1))
            ):
                if _PDF_NON_SAMPLE_COL_HDR_RE.match(cols[0].strip()):
                    violations.append(f"{label}: PDF lab table cannot bind sampling dates from non-sampling column '{cols[0]}'")
                    active_analyte_cols = None
                    active_date_cols = None
                    continue
                active_analyte_cols = parsed_acols
                active_date_cols = None
                continue
            parsed_dcols = [_resolve_flex_date_cell(c, known_years) for c in cols]
            if (
                any(k in c0_low_p for k in ("检验项目", "检查项目", "项目", "指标", "analyte", "test"))
                and sum(1 for d in parsed_dcols[1:] if d is not None) >= 1
            ):
                active_date_cols = parsed_dcols
                active_analyte_cols = None
                active_hdr_has_unit_col = any(c.lower() in ("单位", "unit", "units") for c in cols[1:])
                active_hdr_has_ref_col = any(any(k in c.lower() for k in ("参考", "区间", "ref", "range")) for c in cols[1:])
                continue

        if active_analyte_cols is not None and len(cols) >= 2:
            rdt = _resolve_flex_date_cell(cols[0], known_years)
            if rdt is not None:
                if len(cols) != len(active_analyte_cols):
                    violations.append(f"{label}: PDF date-row table column count mismatch on '{ln_strip[:48]}'")
                    continue
                r_d, r_t = rdt
                for col_idx in range(1, len(cols)):
                    ainfo_p = active_analyte_cols[col_idx]
                    c_txt = cols[col_idx]
                    if ainfo_p is None or c_txt in ("—", "-"):
                        continue
                    v_d, v_c, v_f, v_u, v_r, v_ld, v_e = _parse_visible_claim_details_ext(c_txt)
                    if v_d is None or v_ld:
                        violations.append(f"{label}: unverifiable PDF table cell '{c_txt}' under '{ainfo_p['raw']}': {v_e or 'unexpected label'}")
                        continue
                    eff_u_p = v_u or ainfo_p["unit"]
                    eff_r_p = v_r or ainfo_p["ref"]
                    if ainfo_p["canon"]:
                        hit_p, err_p = _verify_lab_candidate_against_ledger(
                            ainfo_p["canon"], v_d, labs_by_canon,
                            unit=eff_u_p, flag=v_f, cmp_op=v_c, ref_range=eff_r_p,
                            bound_date=r_d, bound_time=r_t, require_date_if_multiday=True,
                        )
                        if hit_p is None:
                            violations.append(f"{label}: PDF date-row lab mismatch '{ainfo_p['raw']}={c_txt}' on {r_d}: {err_p} (tol=0.0)")
                        else:
                            verified.append({"claim": f"lab:{ainfo_p['canon']}", "kind": "source", "value": float(v_d), "source": hit_p["source"]})
                continue
            active_analyte_cols = None

        if active_date_cols is not None and len(cols) >= 2:
            r_ainfo = _parse_table_header_analyte(cols[0])
            if r_ainfo is not None and r_ainfo["canon"]:
                if len(cols) != len(active_date_cols):
                    violations.append(f"{label}: PDF item-row table column count mismatch on '{ln_strip[:48]}'")
                    continue
                row_u_p = r_ainfo["unit"]
                row_r_p = r_ainfo["ref"]
                for col_idx in range(1, len(cols)):
                    if active_date_cols[col_idx] is None:
                        c_aux = cols[col_idx]
                        if active_hdr_has_unit_col and (_UNIT_TOKEN_RE.match(c_aux) or c_aux.lower() in _UNIT_SKIP_LOWER):
                            row_u_p = row_u_p or c_aux
                        elif active_hdr_has_ref_col and intake_local._REF_TOKEN_RE.fullmatch(c_aux.replace(" ", "")):
                            row_r_p = row_r_p or c_aux
                for col_idx in range(1, len(cols)):
                    cdt = active_date_cols[col_idx]
                    if cdt is None or cols[col_idx] in ("—", "-"):
                        continue
                    v_d, v_c, v_f, v_u, v_r, v_ld, v_e = _parse_visible_claim_details_ext(cols[col_idx])
                    if v_d is None or v_ld:
                        violations.append(f"{label}: unverifiable PDF table cell '{cols[col_idx]}' for '{r_ainfo['raw']}'")
                        continue
                    hit_p, err_p = _verify_lab_candidate_against_ledger(
                        r_ainfo["canon"], v_d, labs_by_canon,
                        unit=v_u or row_u_p, flag=v_f, cmp_op=v_c, ref_range=v_r or row_r_p,
                        bound_date=cdt[0], bound_time=cdt[1], require_date_if_multiday=True,
                    )
                    if hit_p is None:
                        violations.append(f"{label}: PDF table lab mismatch '{r_ainfo['raw']}={cols[col_idx]}' on {cdt[0]}: {err_p} (tol=0.0)")
                    else:
                        verified.append({"claim": f"lab:{r_ainfo['canon']}", "kind": "source", "value": float(v_d), "source": hit_p["source"]})
                continue
            active_date_cols = None

        ln_dates_roled = _extract_pdf_dates_with_roles(ln_strip, known_years)
        sample_ln_dates = [d for d in ln_dates_roled if d[4] == "sample"]
        generic_ln_dates = [d for d in ln_dates_roled if d[4] == "generic"]
        cand_ln_dates = sample_ln_dates if sample_ln_dates else generic_ln_dates
        ambig_ln_dates = len(sample_ln_dates) > 1 or (
            len(sample_ln_dates) == 1 and bool(generic_ln_dates)
        ) or (not sample_ln_dates and len(generic_ln_dates) > 1)
        line_date = cand_ln_dates[0][0] if (len(cand_ln_dates) == 1 and not ambig_ln_dates) else ""
        line_time = cand_ln_dates[0][1] if (len(cand_ln_dates) == 1 and not ambig_ln_dates) else ""
        work_ln = ln_strip
        if len(cand_ln_dates) == 1 and not ambig_ln_dates:
            d0_s, d0_e, d0_r = cand_ln_dates[0][2], cand_ln_dates[0][3], cand_ln_dates[0][4]
            if d0_s == 0 or (d0_r == "sample" and _PDF_SAMPLE_DATE_PREFIX_RE.fullmatch(ln_strip[:d0_s].replace("：", ":"))):
                work_ln = ln_strip[d0_e:].strip(" \t|,-—:：")

        m_rl = _PDF_ROW_LAB_RE.match(work_ln)
        row_handled = False
        if m_rl:
            t_raw = m_rl.group("test").strip()
            t_dts_roled = _extract_pdf_dates_with_roles(t_raw, known_years)
            t_cands = [d for d in t_dts_roled if d[4] == "sample"] or [d for d in t_dts_roled if d[4] == "generic"]
            if len(t_cands) == 1 and not line_date and not ambig_ln_dates:
                line_date, line_time = t_cands[0][0], t_cands[0][1]
                t_raw = (t_raw[:t_cands[0][2]] + " " + t_raw[t_cands[0][3]:]).strip(" ()（）[],，:：")
            t_info = _parse_table_header_analyte(t_raw)
            if t_info is not None and t_info["canon"] and not any(sk in t_raw for sk in ("日期", "时间", "姓名", "年龄", "床号", "标本")):
                val_s = m_rl.group("val").strip()
                arr_s = (m_rl.group("arrow") or "").strip()
                if arr_s and arr_s not in val_s:
                    val_s += arr_s
                rest_s = (m_rl.group("rest") or "").strip()
                ref_m = intake_local._REF_TOKEN_RE.search(rest_s)
                cand_ref = ref_m.group(1).replace(" ", "") if ref_m else t_info["ref"]
                rem_u = ((rest_s[:ref_m.start()] + " " + rest_s[ref_m.end():]).strip() if ref_m else rest_s)
                rem_u = re.sub(r"\b(?:ref(?:erence)?|参考(?:范围|区间|值)?|正常(?:范围|区间)?|区间)\b", "", rem_u, flags=re.IGNORECASE)
                rem_u = re.sub(r"\s+", " ", rem_u).strip(" ()（）[]|,:;，：；")
                cand_unit = rem_u if len(rem_u) <= 24 else ""
                if not cand_unit:
                    cand_unit = t_info["unit"]
                parsed_c = clinical.parse_lab_value(val_s, cand_unit)
                if parsed_c["value"] is not None and (cand_unit or cand_ref):
                    d_cand = _extract_source_decimal(val_s, float(parsed_c["value"]))
                    eff_d = line_date or active_doc_date
                    eff_t = line_time if line_date else active_doc_time
                    if ambig_ln_dates:
                        violations.append(f"{label}: ambiguous multiple dates on PDF lab row '{ln_strip[:48]}'")
                    else:
                        hit_r, err_r = _verify_lab_candidate_against_ledger(
                            t_info["canon"], d_cand, labs_by_canon,
                            unit=cand_unit, flag=parsed_c["flag"], cmp_op=parsed_c["comparator"],
                            ref_range=cand_ref, bound_date=eff_d, bound_time=eff_t,
                            require_date_if_multiday=req_multiday,
                        )
                        if hit_r is None:
                            violations.append(
                                f"{label}: PDF tabular lab mismatch '{t_raw} {val_s} {cand_unit}{(' ' + cand_ref) if cand_ref else ''}'"
                                f"{f' on {eff_d}' if eff_d else ''}: {err_r} (tol=0.0)"
                            )
                        else:
                            verified.append({"claim": f"lab:{t_info['canon']}", "kind": "source", "value": float(d_cand), "source": hit_r["source"]})
                    row_handled = True

        if not row_handled:
            seg_norm = _norm_sup(ln_strip)
            had_prose_claim = False
            for m_pc in _PROSE_CLAIM_RE.finditer(seg_norm):
                conn = (m_pc.group("conn") or "")
                unit_p = (m_pc.group("unit") or "").strip()
                cmp_p = (m_pc.group("cmp") or "").strip()
                flag_p = (m_pc.group("flag") or "").strip()
                after_full = ln_strip[m_pc.end():]
                after_seg = after_full[:32]
                u_extra_end = 0
                if not unit_p:
                    m_tu = _TRAILING_UNIT_EXPR_RE.match(after_seg)
                    if m_tu:
                        unit_p = re.sub(r"\s+", " ", m_tu.group("uexpr")).strip()
                        u_extra_end = m_tu.end()
                if not conn.strip() and not unit_p and not cmp_p and not flag_p and not conn:
                    continue
                if cmp_p and re.match(r"^\s*(?:分|点|pts?)?\s*(?:提示|建议|需|考虑|属于|定义为|indicates|suggests)", after_seg, re.IGNORECASE):
                    continue
                after_unit_slice = after_full[u_extra_end:]
                m_tref = _PDF_TRAILING_REF_RE.match(after_unit_slice)
                prose_ref = (m_tref.group("r1") or m_tref.group("r2") or m_tref.group("r3") or "").strip() if m_tref else ""
                if not unit_p and not prose_ref and re.match(r"^\s*[-/]\s*\d", after_seg):
                    continue
                d_pc = _parse_decimal_strict(m_pc.group("num"))
                if d_pc is None:
                    continue
                had_prose_claim = True
                lbl_key = _PROSE_LABEL_MAP.get(m_pc.group("label").lower(), "")
                disp_m = (
                    m_pc.group(0)
                    + (" " + unit_p if unit_p and unit_p not in m_pc.group(0) else "")
                    + (f" [{prose_ref}]" if prose_ref else "")
                ).strip()
                if lbl_key.startswith("lab:"):
                    canon = lbl_key.split(":", 1)[1]
                    before_cl = re.split(r"[;；。!！?？]", ln_strip[:m_pc.start()])[-1]
                    cl_roled = _extract_pdf_dates_with_roles(before_cl, known_years)
                    cl_samples = [d for d in cl_roled if d[4] == "sample"]
                    cl_generics = [d for d in cl_roled if d[4] == "generic"]
                    cl_cands = cl_samples if cl_samples else cl_generics
                    is_peak_q = bool(re.search(r"(?:峰值|最高)", before_cl + conn))
                    if cl_cands and not is_peak_q:
                        eff_pd, eff_pt = cl_cands[-1][0], cl_cands[-1][1]
                    elif len(cand_ln_dates) == 1 and not ambig_ln_dates and not is_peak_q:
                        eff_pd, eff_pt = cand_ln_dates[0][0], cand_ln_dates[0][1]
                    elif not is_peak_q:
                        eff_pd, eff_pt = active_doc_date, active_doc_time
                    else:
                        eff_pd, eff_pt = "", ""
                    hit_pc, err_pc = _verify_lab_candidate_against_ledger(
                        canon, d_pc, labs_by_canon,
                        unit=unit_p, flag=flag_p, cmp_op=cmp_p, ref_range=prose_ref,
                        bound_date=eff_pd, bound_time=eff_pt,
                        require_date_if_multiday=(req_multiday and not is_peak_q),
                        allow_peak=is_peak_q,
                    )
                    if hit_pc is None:
                        violations.append(f"{label}: PDF lab mismatch '{disp_m}'{f' on {eff_pd}' if eff_pd else ''}: {err_pc} (tol=0.0)")
                    else:
                        verified.append({"claim": lbl_key, "kind": "source", "value": float(d_pc), "source": hit_pc["source"]})
                elif lbl_key.startswith("score:"):
                    if lbl_key not in metrics:
                        violations.append(f"{label}: unbacked PDF score claim '{disp_m}' ({lbl_key} absent from ledger)")
                        continue
                    st_rec = metrics[lbl_key]
                    st_tol = Decimal(str(st_rec.get("max_tol", "0.05")))
                    st_unit = st_rec.get("unit", "")
                    if abs(d_pc - Decimal(str(st_rec["decimal"]))) > st_tol or (unit_p and unit_p != st_unit):
                        violations.append(f"{label}: PDF score mismatch '{disp_m}' != ledger {st_rec['decimal']} {st_unit}")
                    else:
                        verified.append({"claim": lbl_key, "kind": "derived", "value": float(d_pc), "source": st_rec["source"]})

            if not had_prose_claim and sample_ln_dates:
                if len(sample_ln_dates) == 1 and not generic_ln_dates:
                    active_doc_date, active_doc_time = sample_ln_dates[0][0], sample_ln_dates[0][1]
                else:
                    active_doc_date, active_doc_time = "", ""

    if strict_deliverable and not verified and not violations and (labs_by_canon or imaging_meas):
        violations.append(f"{label}: PDF deliverable contains zero verifiable ground-truth clinical claims")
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


_GENERAL_UNIT_DIM_SCALE: dict[str, tuple[str, float]] = {
    "kg/l": ("mass_conc", 1000.0),
    "g/l": ("mass_conc", 1.0),
    "g/dl": ("mass_conc", 10.0),
    "mg/dl": ("mass_conc", 0.01),
    "mg/l": ("mass_conc", 0.001),
    "mg/lfeu": ("mass_conc", 0.001),
    "ug/ml": ("mass_conc", 0.001),
    "ug/l": ("mass_conc", 1e-6),
    "ng/ml": ("mass_conc", 1e-6),
    "ng/mlfeu": ("mass_conc", 1e-6),
    "pg/ml": ("mass_conc", 1e-9),
    "ng/l": ("mass_conc", 1e-9),
    "mol/l": ("molar_conc", 1000.0),
    "mmol/l": ("molar_conc", 1.0),
    "meq/l": ("molar_conc", 1.0),
    "umol/l": ("molar_conc", 0.001),
    "nmol/l": ("molar_conc", 1e-6),
    "pmol/l": ("molar_conc", 1e-9),
    "ku/l": ("activity_conc", 1000.0),
    "kiu/l": ("activity_conc", 1000.0),
    "u/ml": ("activity_conc", 1000.0),
    "iu/ml": ("activity_conc", 1000.0),
    "u/l": ("activity_conc", 1.0),
    "iu/l": ("activity_conc", 1.0),
    "mu/l": ("activity_conc", 0.001),
    "miu/ml": ("activity_conc", 1.0),
    "uiu/ml": ("activity_conc", 0.001),
    "10^12/l": ("num_conc", 1000.0),
    "10^6/ul": ("num_conc", 1000.0),
    "10^6/mm3": ("num_conc", 1000.0),
    "10^9/l": ("num_conc", 1.0),
    "10^3/ul": ("num_conc", 1.0),
    "10^3/mm3": ("num_conc", 1.0),
    "10^6/l": ("num_conc", 0.001),
    "/ul": ("num_conc", 0.001),
    "/mm3": ("num_conc", 0.001),
}
_UNIT_ALIGN_ACK_TOKENS = ("换算对齐", "跨院换算已核", "单位换算已核", "unit_aligned", "unit_harmonized_verified")
_INLINE_ISSUE_RE = re.compile(
    r"(?:签发(?:时间)?|报告(?:时间)?|审核(?:时间)?|issued(?:_at)?|report(?:_time|_datetime)?)\s*[:=：]\s*"
    r"(?:(?P<dt>\d{4}-\d{2}-\d{2})(?:[\sT]+(?P<tm>\d{1,2}:\d{2}(?::\d{2})?))?|(?P<tmonly>\d{1,2}:\d{2}(?::\d{2})?))",
    re.IGNORECASE,
)
_SURGICAL_EVENT_RE = re.compile(
    r"(?:手术|根治|切除|吻合|剖腹|开腹|腹腔镜|移植|\b(?:surgery|surgical|operation|resection|whipple|pancreatectomy|hepatectomy|gastrectomy|colectomy)\b)",
    re.IGNORECASE,
)
_SURGERY_COMPLETED_STATUS = frozenset({
    "completed", "done", "performed", "executed", "finished", "occurred",
    "已完成", "已实施", "已行", "已做", "已手术", "完成", "术后",
})
_SURGERY_UNEXECUTED_STATUS = frozenset({
    "planned", "scheduled", "pending", "proposed", "tentative", "cancelled", "canceled", "postponed", "deferred",
    "未实施", "未行", "计划", "计划中", "待行", "待定", "拟行", "预约", "已取消", "暂缓", "推迟",
})
_SURGERY_CANCELLED_RE = re.compile(
    r"(?:因故取消|手术取消|已取消|暂缓(?:手术)?|推迟(?:手术)?|延期(?:手术)?|未行(?:手术)?|未实施(?:手术)?|拒绝手术|放弃手术|"
    r"\b(?:cancell?ed|postponed|deferred|aborted\s+before\s+incision|not\s+(?:yet\s+)?performed|declined)\b)",
    re.IGNORECASE,
)
_SURGERY_NON_OP_DONE_SCRUB_RE = re.compile(
    r"(?:(?:术前|麻醉|心肺|营养)?(?:评估|检查|准备|会诊|讨论|谈话|签字|知情同意)(?:已)?(?:顺利)?(?:完成|通过)|"
    r"\b(?:to\s+be|will\s+be|not(?:\s+yet)?|never)\s+(?:completed|performed|executed|done|carried\s+out)\b|"
    r"\b(?:pre[-_ ]?op(?:erative)?|anesthesia|cardiac|preanesthetic|consent|workup|evaluation|assessment|clearance)"
    r"\s+(?:was\s+|is\s+|has\s+been\s+)?completed\b)",
    re.IGNORECASE,
)
_SURGERY_EXPLICIT_COMPLETED_RE = re.compile(
    r"(?:(?<![不未没])(?:已完成|已顺利完成|顺利完成|成功完成|已实施|已施行)|"
    r"按(?:原|既定)?计划(?:顺利)?(?:完成|实施|施行|进行|行)|"
    r"(?:手术|术程|手术过程)(?:已)?(?:顺利)?(?:完成|结束)|"
    r"(?:手术|术程|手术过程)顺利|(?<![不未拟待])已行|"
    r"术毕|关腹|安返(?:病房|ICU|恢复室)|转入(?:ICU|监护室|恢复室)|麻醉满意|术中见|术中出血|实际出血|"
    r"\b(?:completed(?:\s+as\s+(?:planned|scheduled))?|"
    r"(?:was|were|has\s+been|had\s+been|successfully)\s+(?:performed|completed|executed|done|carried\s+out)|"
    r"underwent|accomplished|tolerated\s+(?:the\s+procedure\s+)?well|"
    r"transferred\s+to\s+(?:pacu|icu|ward)|estimated\s+blood\s+loss)\b)",
    re.IGNORECASE,
)
_SURGERY_UNEXECUTED_PLAN_RE = re.compile(
    r"(?:拟行|拟于|拟定|拟择期|拟在|待行|待期|待排期|待安排|"
    r"待[^\n，,。；;]{0,24}?(?:后|时)?(?:安排|行|实施|手术|择期)|"
    r"择期(?:拟|行|安排|手术)|计划于|计划行|计划在|计划明日|计划下周|计划择期|原计划于|"
    r"预约(?:于|行|手术)?|已预约|预计于|预计行|预计在|预计明日|预计下周|尚未(?:行|实施|完成|手术)|"
    r"\b(?:plan(?:ned|ning)?\s+(?:for|to\b|on\b)|scheduled\s+(?:for|on|to\b)|"
    r"to\s+be\s+(?:performed|scheduled|completed|done|carried\s+out|undergone)|"
    r"will\s+(?:be\s+(?:performed|scheduled|done)|undergo)|"
    r"proposed|tentative|pending\s+surgery|awaiting\s+(?:surgery|clearance|evaluation)|booked\s+for)\b)",
    re.IGNORECASE,
)
_SURGERY_UNEXECUTED_HEAD_RE = re.compile(
    r"^\s*(?:拟|待|计划|预约|预计|\b(?:planned|scheduled|proposed|tentative|pending)\b)",
    re.IGNORECASE,
)
_POSTOP_MARKER_RE = re.compile(
    r"(?:术后|胰肠|胆肠|胃肠吻合|\b(?:post[-_ ]?op(?:erative)?|pod\s*\d*)\b)",
    re.IGNORECASE,
)
_POD_DAY_RE = re.compile(r"(?:术后\s*第?\s*(\d+)\s*[天日]|\bpod\s*(\d+)\b)", re.IGNORECASE)


def _is_unexecuted_planned_surgery(er: dict) -> bool:
    st_raw = (er.get("status") or er.get("state") or er.get("event_status") or "").strip().lower()
    if st_raw:
        if st_raw in _SURGERY_COMPLETED_STATUS:
            return False
        if st_raw in _SURGERY_UNEXECUTED_STATUS:
            return True
    tm_e = (er.get("time") or "").strip()
    et_e = (er.get("event_type") or "").strip()
    ti_e = (er.get("title") or "").strip()
    de_e = (er.get("details") or "").strip()
    td_scrub = _SURGERY_NON_OP_DONE_SCRUB_RE.sub(" ", f"{ti_e} {de_e}")
    has_explicit_completion = bool(_SURGERY_EXPLICIT_COMPLETED_RE.search(td_scrub))
    if _SURGERY_CANCELLED_RE.search(f"{et_e} {ti_e} {de_e}") and not has_explicit_completion:
        return True
    has_unexecuted_plan = bool(
        _SURGERY_UNEXECUTED_PLAN_RE.search(f"{tm_e} {et_e} {ti_e} {de_e}")
        or _SURGERY_UNEXECUTED_HEAD_RE.search(et_e)
        or _SURGERY_UNEXECUTED_HEAD_RE.search(ti_e)
        or re.search(r"(?:手术计划|治疗计划|\b(?:surgical|surgery|operative)\s+plan\b)", f"{et_e} {ti_e}", re.IGNORECASE)
        or tm_e.lower() in ("待定", "拟定", "待排期", "tbd", "pending", "planned", "scheduled")
    )
    if has_unexecuted_plan:
        return not has_explicit_completion
    return False


def _norm_unit_lookup(raw_u: str) -> str:
    return clinical.normalize_unit_token(raw_u)


def _parse_clock_seconds(tm_raw: str) -> tuple[int | None, bool]:
    return clinical.parse_clock_seconds(tm_raw)


def _parse_iso_datetime_str(raw_dt: str, fallback_date: str) -> tuple[str, int | None, bool]:
    s = (raw_dt or "").strip()
    if not s:
        return "", None, False
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[\sT]+(\d{1,2}:\d{2}(?::\d{2})?))?", s)
    if m:
        try:
            datetime.date.fromisoformat(m.group(1))
        except ValueError:
            return "", None, True
        if m.group(2):
            sec, bad = _parse_clock_seconds(m.group(2))
            return m.group(1), sec, bad
        return m.group(1), None, False
    sec_only, bad_only = _parse_clock_seconds(s)
    if sec_only is not None:
        return fallback_date, sec_only, False
    return "", None, bad_only


def audit_cross_hospital_unit_conflicts(rows: list[dict]) -> list[dict]:
    """Detect incompatible unit dimensions or unaligned cross-hospital unit scale shifts (e.g. g/L vs g/dL, mmol/L vs mg/dL, U/L vs kU/L)."""
    conflicts: list[dict] = []
    by_track: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        u_raw = (r.get("primary_unit") or r.get("unit") or "").strip()
        if not u_raw or u_raw in ("—", "-", "定性", "截图单位不清"):
            continue
        tkey = r["canonical"] or clinical._norm_key(r["test"])
        if tkey:
            spec_k = "血液" if clinical.is_systemic_blood_specimen(r["specimen"]) else r["specimen"]
            by_track.setdefault((spec_k, tkey), []).append(r)

    for (spec, tkey), pts in sorted(by_track.items()):
        canon = pts[0].get("canonical") or ""
        conv_tbl = clinical._UNIT_CONVERSIONS.get(canon, ("", {}))[1]
        norm_to_rows: dict[str, list[dict]] = {}
        for p in pts:
            nu = _norm_unit_lookup(p.get("primary_unit") or p.get("unit") or "")
            norm_to_rows.setdefault(nu, []).append(p)

        if len(norm_to_rows) >= 2:
            unit_meta: dict[str, tuple[str, float | None]] = {}
            for nu, u_rows in norm_to_rows.items():
                raw_pu = u_rows[0].get("primary_unit") or u_rows[0].get("unit") or nu
                f_canon = clinical.unit_conversion_factor(canon, raw_pu) if canon else None
                if f_canon is not None:
                    unit_meta[nu] = (f"canon:{canon}", float(f_canon))
                elif nu in _GENERAL_UNIT_DIM_SCALE:
                    unit_meta[nu] = _GENERAL_UNIT_DIM_SCALE[nu]
                else:
                    unit_meta[nu] = (f"raw:{nu}", None)

            dims = {dm[0] for dm in unit_meta.values()}
            raw_units_sorted = sorted({r.get("primary_unit") or r.get("unit") for r in pts})
            rec_locs = [pts[0]["record"], next(r["record"] for r in pts if _norm_unit_lookup(r.get("primary_unit") or r.get("unit") or "") != _norm_unit_lookup(pts[0].get("primary_unit") or pts[0].get("unit") or ""))]
            if len(dims) > 1 or any(dm[1] is None for dm in unit_meta.values()):
                conflicts.append({
                    "kind": "incompatible_unit_dimension",
                    "test": pts[0]["test"],
                    "canonical": canon,
                    "specimen": spec,
                    "units": raw_units_sorted,
                    "records": rec_locs,
                    "message": f"cross-hospital incompatible unit conflict on {pts[0]['test']} ({spec}): {raw_units_sorted} across {rec_locs}",
                })
                continue

            factors = [dm[1] for dm in unit_meta.values() if dm[1] is not None]
            if max(factors) / max(min(factors), 1e-12) > 1.0001:
                non_base_rows = [
                    r for r in pts
                    if unit_meta[_norm_unit_lookup(r.get("primary_unit") or r.get("unit") or "")][1] != 1.0
                ] or pts
                all_aligned = all(
                    bool((r.get("unit_aligned") or "").strip().lower() in ("1", "true", "yes", "aligned"))
                    or any(tok in (r.get("review") or "").lower() for tok in _UNIT_ALIGN_ACK_TOKENS)
                    for r in non_base_rows
                )
                ref_scale_bad = False
                base_hi = [
                    r["ref_bounds"]["high"] for r in pts
                    if r["ref_bounds"].get("high") and unit_meta[_norm_unit_lookup(r.get("primary_unit") or r.get("unit") or "")][1] == 1.0
                ]
                if base_hi:
                    b_med = base_hi[0]
                    for r in non_base_rows:
                        r_hi = r["ref_bounds"].get("high")
                        f_u = unit_meta[_norm_unit_lookup(r.get("primary_unit") or r.get("unit") or "")][1] or 1.0
                        if r_hi and f_u != 1.0 and abs(r_hi - b_med) / max(b_med, 1e-9) < 0.15:
                            ref_scale_bad = True
                if not all_aligned or ref_scale_bad:
                    conflicts.append({
                        "kind": "unaligned_unit_scale_conflict",
                        "test": pts[0]["test"],
                        "canonical": canon,
                        "specimen": spec,
                        "units": raw_units_sorted,
                        "records": rec_locs,
                        "message": (
                            f"cross-hospital unaligned unit conflict on {pts[0]['test']} ({spec}): "
                            f"units {raw_units_sorted} differ in scale across {rec_locs} without explicit alignment"
                        ),
                    })
    return conflicts


def audit_temporal_causality(files: dict, rows: list[dict]) -> list[dict]:
    """Verify sampling <= issue/report timestamps and post-operative records >= surgery start timestamp."""
    import csv, io

    issues: list[dict] = []
    surg_events: list[tuple[str, int | None, str]] = []
    ev_txt = files.get("records/events.csv", "")
    if ev_txt.strip():
        for idx_e, er in enumerate(csv.DictReader(io.StringIO(ev_txt)), 2):
            dt_e = (er.get("date") or "").strip()
            tm_e = (er.get("time") or "").strip()
            et_e = (er.get("event_type") or "").strip()
            ti_e = (er.get("title") or "").strip()
            de_e = (er.get("details") or "").strip()
            rec_e = f"records/events.csv#row{idx_e}"
            try:
                datetime.date.fromisoformat(dt_e)
            except ValueError:
                issues.append({"kind": "invalid_event_date", "record": rec_e, "message": f"{rec_e}: invalid ISO event date {dt_e!r}"})
                continue
            e_sec, e_bad = _parse_clock_seconds(tm_e)
            if e_bad:
                issues.append({"kind": "invalid_event_time", "record": rec_e, "message": f"{rec_e}: invalid clock time {tm_e!r}"})
            blob_e = f"{et_e} {ti_e}"
            if _SURGICAL_EVENT_RE.search(blob_e) and not _is_unexecuted_planned_surgery(er):
                surg_events.append((dt_e, e_sec, rec_e))

    surg_events.sort(key=lambda x: (x[0], x[1] if x[1] is not None else 0))
    index_surg = surg_events[0] if surg_events else None

    for r in rows:
        rec_r = r["record"]
        s_date = r["date"]
        s_sec, s_bad = _parse_clock_seconds(r.get("sample_time") or "")
        if s_bad:
            issues.append({"kind": "invalid_sample_time", "record": rec_r, "message": f"{rec_r}: invalid sample_time {r.get('sample_time')!r}"})
            continue

        iss_date, iss_sec, iss_bad = "", None, False
        if r.get("issued_at"):
            iss_date, iss_sec, iss_bad = _parse_iso_datetime_str(r["issued_at"], s_date)
        elif r.get("report_date") or r.get("report_time"):
            iss_date = r.get("report_date") or s_date
            try:
                datetime.date.fromisoformat(iss_date)
            except ValueError:
                iss_bad = True
            if r.get("report_time"):
                iss_sec, b_rt = _parse_clock_seconds(r["report_time"])
                iss_bad = iss_bad or b_rt
        else:
            m_in = _INLINE_ISSUE_RE.search(f"{r.get('locator', '')} {r.get('review', '')}")
            if m_in:
                iss_date = m_in.group("dt") or s_date
                tm_in = m_in.group("tm") or m_in.group("tmonly") or ""
                if tm_in:
                    iss_sec, iss_bad = _parse_clock_seconds(tm_in)
        if iss_bad:
            issues.append({"kind": "invalid_issue_timestamp", "record": rec_r, "message": f"{rec_r}: malformed report/issue timestamp"})
        elif iss_date:
            if s_date > iss_date or (s_date == iss_date and s_sec is not None and iss_sec is not None and s_sec > iss_sec):
                issues.append({
                    "kind": "sample_after_issue",
                    "record": rec_r,
                    "message": (
                        f"{rec_r} temporal causality violation: sampling timestamp ({s_date} {r.get('sample_time','')}) "
                        f"> report/issue timestamp ({iss_date} {r.get('report_time') or r.get('issued_at') or ''})"
                    ).strip(),
                })

        if index_surg is not None:
            sg_date, sg_sec, sg_rec = index_surg
            ctx_txt = f"{r.get('panel','')} {r.get('test','')} {r.get('specimen','')} {r.get('locator','')} {r.get('review','')}"
            has_explicit_postop = bool(re.search(r"(?:术后|\bpost[-_ ]?op(?:erative)?\b|\bpod\s*\d+\b)", ctx_txt, re.IGNORECASE))
            is_preop_note = bool(re.search(r"(?:术前|拟行|待行|\bpre[-_ ]?op(?:erative)?\b)", ctx_txt, re.IGNORECASE))
            if _POSTOP_MARKER_RE.search(ctx_txt) and (has_explicit_postop or not is_preop_note):
                if s_date < sg_date or (s_date == sg_date and s_sec is not None and sg_sec is not None and s_sec < sg_sec):
                    issues.append({
                        "kind": "postop_lab_before_surgery",
                        "record": rec_r,
                        "message": (
                            f"{rec_r} temporal causality violation: post-op lab ({s_date} {r.get('sample_time','')}) "
                            f"precedes surgery timestamp ({sg_date} from {sg_rec})"
                        ),
                    })
                else:
                    m_pod = _POD_DAY_RE.search(ctx_txt)
                    if m_pod:
                        pod_n = int(m_pod.group(1) or m_pod.group(2))
                        d_diff = (datetime.date.fromisoformat(s_date) - datetime.date.fromisoformat(sg_date)).days
                        if pod_n >= 1 and d_diff < pod_n:
                            issues.append({
                                "kind": "pod_day_causality_mismatch",
                                "record": rec_r,
                                "message": f"{rec_r} temporal causality violation: labeled POD{pod_n} on {s_date} but surgery was on {sg_date} (elapsed={d_diff}d)",
                            })

    if index_surg is not None:
        sg_date, sg_sec, sg_rec = index_surg
        vit_txt = files.get("records/vitals_io.csv", "")
        if vit_txt.strip():
            for idx_v, vr in enumerate(csv.DictReader(io.StringIO(vit_txt)), 2):
                v_dt = (vr.get("date") or "").strip()
                v_tm = (vr.get("time") or "").strip()
                v_ctx = f"{vr.get('category','')} {vr.get('item','')} {vr.get('source','')}"
                if _POSTOP_MARKER_RE.search(v_ctx):
                    v_sec, _ = _parse_clock_seconds(v_tm)
                    if v_dt and (v_dt < sg_date or (v_dt == sg_date and v_sec is not None and sg_sec is not None and v_sec < sg_sec)):
                        rec_v = f"records/vitals_io.csv#row{idx_v}"
                        issues.append({
                            "kind": "postop_vital_before_surgery",
                            "record": rec_v,
                            "message": f"{rec_v} temporal causality violation: post-op vital/drain ({v_dt} {v_tm}) precedes surgery ({sg_date} from {sg_rec})",
                        })
        path_txt = files.get("records/pathology.csv", "")
        if path_txt.strip():
            for idx_p, pr_row in enumerate(csv.DictReader(io.StringIO(path_txt)), 2):
                p_dt = (pr_row.get("date") or "").strip()
                p_sp = (pr_row.get("specimen_type") or "").strip()
                if p_dt and re.search(r"(?:根治|切除|大标本|术后|whipple|resection)", p_sp, re.IGNORECASE) and p_dt < sg_date:
                    rec_p = f"records/pathology.csv#row{idx_p}"
                    issues.append({
                        "kind": "resection_pathology_before_surgery",
                        "record": rec_p,
                        "message": f"{rec_p} temporal causality violation: surgical specimen pathology ({p_dt}) precedes surgery ({sg_date})",
                    })

    med_txt = files.get("records/medications.csv", "")
    if med_txt.strip():
        for idx_m, mr in enumerate(csv.DictReader(io.StringIO(med_txt)), 2):
            sd = (mr.get("start_date") or "").strip()
            ed = (mr.get("end_date") or "").strip()
            if len(sd) == 10 and len(ed) == 10 and sd > ed:
                rec_m = f"records/medications.csv#row{idx_m}"
                issues.append({
                    "kind": "medication_end_before_start",
                    "record": rec_m,
                    "message": f"{rec_m} temporal causality violation: start_date ({sd}) > end_date ({ed})",
                })
    return issues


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
    unit_conflicts = audit_cross_hospital_unit_conflicts(rows)
    for uc in unit_conflicts:
        violations.append(uc["message"])
    temporal_violations = audit_temporal_causality(files, rows)
    for tv in temporal_violations:
        violations.append(tv["message"])
    delta_alerts = clinical.evaluate_clinical_delta_checks(rows)
    unack_deltas = sum(1 for da in delta_alerts if not da.get("acknowledged_in_review"))

    by_batch: dict[tuple[str, str], dict[str, dict]] = {}
    for r in rows:
        if clinical.is_systemic_blood_specimen(r["specimen"]) and r["canonical"] and r["value"] is not None and r["status"] == "exact":
            s_sec_b, s_bad_b = _parse_clock_seconds(r["sample_time"])
            tm_b = f"{s_sec_b // 3600:02d}:{(s_sec_b % 3600) // 60:02d}" if (s_sec_b is not None and not s_bad_b) else r["sample_time"]
            by_batch.setdefault((r["date"], tm_b), {})[r["canonical"]] = r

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
            if all(b[k].get("harmonized_unit") == "10^9/L" and b[k].get("harmonized_value") is not None for k in ("wbc", "neut", "lymph", "mono", "eos", "baso")):
                identities_checked += 1
                diff_sum = sum(float(b[k]["harmonized_value"]) for k in ("neut", "lymph", "mono", "eos", "baso"))
                resid_wbc = abs(float(b["wbc"]["harmonized_value"]) - diff_sum)
                if resid_wbc > 0.30:
                    violations.append(f"{dt} {tm} WBC 5-diff sum mismatch: WBC={b['wbc']['harmonized_value']} vs sum={diff_sum:.2f}")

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
        unit_conflicts=unit_conflicts,
        temporal_causality_violations=temporal_violations,
        delta_check_alerts=delta_alerts,
        unacknowledged_delta_alerts_count=unack_deltas,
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


def _find_local_chrome_binary(which_fn=shutil.which) -> str | None:
    explicit = os.environ.get("MEDCARE_CHROME_BIN", "").strip()
    if explicit:
        if "/" in explicit:
            return explicit if os.access(explicit, os.X_OK) else None
        return which_fn(explicit)
    for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        resolved = which_fn(cand)
        if resolved:
            return resolved
    return None


def _chrome_needs_no_sandbox() -> bool:
    if os.geteuid() == 0 or os.environ.get("MEDCARE_CHROME_NO_SANDBOX", "").strip() == "1":
        return True
    unshare_bin = shutil.which("unshare")
    if unshare_bin:
        proc = subprocess.run([unshare_bin, "-Urn", "true"], capture_output=True, timeout=2, check=False)
        if proc.returncode != 0:
            return True
    return False


class _LoopbackCdpClient:
    """Minimal pure-stdlib RFC 6455 loopback WebSocket client for headless Chrome layout/PDF evaluation."""

    _WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, ws_url: str, *, timeout: float = 20.0) -> None:
        import base64, socket, struct, urllib.parse
        self._struct = struct
        sp = urllib.parse.urlsplit(ws_url)
        if sp.scheme != "ws" or sp.hostname not in ("127.0.0.1", "localhost") or not sp.port:
            raise ValueError(f"unsupported non-loopback CDP WebSocket URL: {ws_url}")
        self._sock = socket.create_connection(("127.0.0.1", int(sp.port)), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        exp_acc = base64.b64encode(hashlib.sha1((key + self._WS_GUID).encode("ascii")).digest()).decode("ascii")
        path_q = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
        req = (
            f"GET {path_q} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{sp.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                self.close()
                raise ConnectionError("EOF during headless Chrome WebSocket handshake")
            buf.extend(chunk)
        hdr_raw, rest = bytes(buf).split(b"\r\n\r\n", 1)
        hdr_txt = hdr_raw.decode("latin1")
        if " 101 " not in hdr_txt.splitlines()[0] or exp_acc not in hdr_txt:
            self.close()
            raise ConnectionError("invalid WebSocket 101 upgrade from headless Chrome")
        self._rx_buf = bytearray(rest)
        self._seq = 0
        self._events: list[dict] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise EOFError("unexpected EOF from headless Chrome WebSocket")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mkey = os.urandom(4)
        plen = len(payload)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if plen < 126:
            hdr.append(0x80 | plen)
        elif plen < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(self._struct.pack("!H", plen))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(self._struct.pack("!Q", plen))
        hdr.extend(mkey)
        masked = bytearray(payload)
        for i in range(plen):
            masked[i] ^= mkey[i & 3]
        self._sock.sendall(hdr + masked)

    def _recv_json(self) -> dict:
        fragments: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            op = b0 & 0x0F
            masked = bool(b1 & 0x80)
            plen = b1 & 0x7F
            if plen == 126:
                plen = self._struct.unpack("!H", self._read_exact(2))[0]
            elif plen == 127:
                plen = self._struct.unpack("!Q", self._read_exact(8))[0]
            mkey = self._read_exact(4) if masked else b""
            data = bytearray(self._read_exact(plen))
            if masked:
                for i in range(plen):
                    data[i] ^= mkey[i & 3]
            if op == 0x8:
                raise EOFError("headless Chrome closed WebSocket")
            if op == 0x9:
                self._send_frame(0xA, bytes(data))
                continue
            if op == 0xA:
                continue
            fragments.append(bytes(data))
            if fin:
                return json.loads(b"".join(fragments).decode("utf-8"))

    def call(self, method: str, params: dict | None = None, *, timeout: float = 30.0) -> dict:
        self._seq += 1
        req_id = self._seq
        self._sock.settimeout(timeout)
        self._send_frame(0x1, json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            msg = self._recv_json()
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self._events.append(msg)

    def wait_event(self, event_name: str, *, timeout: float = 15.0) -> dict:
        for idx, ev in enumerate(self._events):
            if ev.get("method") == event_name:
                return self._events.pop(idx)
        self._sock.settimeout(timeout)
        while True:
            msg = self._recv_json()
            if msg.get("method") == event_name:
                return msg
            if "method" in msg:
                self._events.append(msg)


def _eval_a4_files_via_headless_chrome(
    chrome_bin: str,
    a4_files: list[Path],
    http_port: int,
    eval_js: str,
    tdir: Path,
    *,
    export_pdf_dir: Path | None = None,
) -> tuple[dict[str, dict], list[str]]:
    import base64, contextlib, signal, socket, time, urllib.request

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = s.getsockname()[1]

    prof_dir = tdir / "headless-profile"
    prof_dir.mkdir(mode=0o700, exist_ok=True)
    chrome_tmp = tdir / "chrome-tmp"
    chrome_tmp.mkdir(mode=0o700, exist_ok=True)
    chrome_env = dict(os.environ)
    chrome_env.pop("MEDCARE_RDP_PASSWORD", None)
    chrome_env["TMPDIR"] = str(chrome_tmp)
    chrome_env["TEMP"] = str(chrome_tmp)
    chrome_env["TMP"] = str(chrome_tmp)
    cmd = [
        chrome_bin,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-extensions",
        "--disable-dev-shm-usage",
        "--window-size=1280,1600",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={prof_dir}",
    ]
    if _chrome_needs_no_sandbox():
        cmd.extend(["--no-sandbox", "--test-type"])
    cmd.append("about:blank")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=chrome_env,
        start_new_session=True,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    page_ws_url = ""
    try:
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err_tail = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")[-300:]
                raise RuntimeError(f"headless Chrome exited prematurely (code {proc.returncode}): {err_tail}")
            try:
                with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as resp:
                    tabs = json.loads(resp.read().decode("utf-8"))
                if isinstance(tabs, list):
                    for tab in tabs:
                        if isinstance(tab, dict) and tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"):
                            page_ws_url = str(tab["webSocketDebuggerUrl"])
                            break
                if page_ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.15)
        if not page_ws_url:
            raise RuntimeError("timed out waiting for local headless Chrome CDP target")

        results: dict[str, dict] = {}
        exported_pdfs: list[str] = []
        if export_pdf_dir is not None:
            export_pdf_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        ws = _LoopbackCdpClient(page_ws_url, timeout=20.0)
        try:
            ws.call("Page.enable")
            for hp in a4_files:
                ws._events.clear()
                ws.call("Page.navigate", {"url": f"http://127.0.0.1:{http_port}/{hp.name}"})
                ws.wait_event("Page.loadEventFired", timeout=15.0)
                ev_res = ws.call(
                    "Runtime.evaluate",
                    {"expression": eval_js, "awaitPromise": True, "returnByValue": True},
                    timeout=30.0,
                )
                val = (ev_res.get("result") or {}).get("value")
                if not isinstance(val, dict):
                    raise RuntimeError(f"unexpected Runtime.evaluate payload for {hp.name}: {ev_res!r}")
                results[hp.name] = val
                if export_pdf_dir is not None:
                    pdf_res = ws.call(
                        "Page.printToPDF",
                        {"printBackground": True, "preferCSSPageSize": True},
                        timeout=30.0,
                    )
                    pdf_bytes = base64.b64decode(str(pdf_res.get("data") or ""))
                    out_pdf = export_pdf_dir / f"{hp.stem}.pdf"
                    out_pdf.write_bytes(pdf_bytes)
                    os.chmod(out_pdf, 0o600)
                    exported_pdfs.append(str(out_pdf))
        finally:
            ws.close()
        return results, exported_pdfs
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=3)
        else:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
        if proc.stderr is not None:
            proc.stderr.close()


# ==================== HTML LAYOUT & TYPESETTING AUDIT ====================
def audit_html_layout(
    target_path: str | Path,
    browser_cjk: bool = False,
    max_printable_px: int = 1054,
    zero_layer: bool = False,
    export_pdf_dir: str | Path | None = None,
) -> dict:
    """Audit medical HTML deliverables for Zero-Layer Flat Paper compliance (no modals,
    lightboxes, tabs, collapsibles, or click-to-reveal handlers), SVG XML validity,
    invalid SVG height='auto', vertical SVG text collisions, print-color preservation,
    and (optionally) real-CJK headless browser DOM/SVG getBBox() overlaps and overflows."""
    import xml.etree.ElementTree as ET
    from html.parser import HTMLParser

    tp = Path(target_path).resolve()
    if tp.is_file():
        html_files = [tp]
    else:
        portal_excl, portal_errs = portal_index.load_verified_portal_outputs_in_dir(tp, recursive=False)
        if portal_errs:
            return dict(verdict="FAIL", files_checked=0, reports=[], violations=list(portal_errs))
        raw_html_files = sorted(p for p in tp.glob("*.html") if p.is_file() and not p.is_symlink())
        if zero_layer:
            html_files = [
                p for p in raw_html_files
                if not portal_index.is_verified_portal_bytes(p.name, p.read_bytes(), portal_excl)
            ]
        else:
            html_files = raw_html_files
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

    browser_backend_used: str | None = None
    exported_pdfs: list[str] = []
    if (browser_cjk or export_pdf_dir) and html_files:
        import http.server, socketserver, tempfile, threading
        cjk_reg = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
        cjk_bold = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
        orca_bin = os.environ.get("ORCA_CLI_COMMAND", "orca")
        pref_backend = (os.environ.get("MEDCARE_BROWSER_CJK_BACKEND", "auto").strip().lower() or "auto")
        if pref_backend not in ("auto", "orca", "chrome"):
            raise ValueError(f"invalid MEDCARE_BROWSER_CJK_BACKEND={pref_backend!r}; expected auto|orca|chrome")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            a4_files = [hp for hp in html_files if any(k in hp.read_text(encoding="utf-8") for k in ('class="sheet"', 'class="paper"'))]
            if export_pdf_dir and not a4_files:
                a4_files = list(html_files)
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

                srv = socketserver.TCPServer(("127.0.0.1", 0), _Quiet)
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                tab_id = None
                try:
                    orca_resolved = (
                        (orca_bin if os.access(orca_bin, os.X_OK) else None)
                        if "/" in orca_bin
                        else shutil.which(orca_bin)
                    )
                    chrome_resolved = _find_local_chrome_binary()
                    use_orca = False
                    if pref_backend in ("auto", "orca") and not export_pdf_dir and orca_resolved:
                        try:
                            cr = json.loads(subprocess.check_output(
                                [orca_resolved, "tab", "create", "--headless", "--url", "about:blank", "--json"],
                                text=True,
                                stderr=subprocess.DEVNULL,
                                timeout=15,
                            ))
                            tab_id = cr["result"]["browserPageId"]
                            use_orca = True
                        except Exception:
                            if pref_backend == "orca" or not chrome_resolved:
                                raise
                    elif pref_backend == "orca":
                        raise RuntimeError(f"Orca CLI ({orca_bin!r}) not found in PATH")

                    if use_orca:
                        browser_backend_used = "orca"
                        for hp in a4_files:
                            subprocess.check_output([orca_resolved, "goto", "--page", tab_id, "--url", f"http://127.0.0.1:{port}/{hp.name}"], text=True, timeout=15)
                            raw_ev = subprocess.check_output([orca_resolved, "eval", "--page", tab_id, "--expression", eval_js], text=True, timeout=30).strip()
                            ev = json.loads(raw_ev)
                            if browser_cjk:
                                for bi in ev["iss"]:
                                    violations.append(f"{hp.name} [browser-cjk]: {bi}")
                                for r in reports:
                                    if r["file"] == hp.name:
                                        r["browser_sheets"] = ev["sheets"]
                                        r["browser_issues"] = ev["iss"]
                    else:
                        if not chrome_resolved:
                            raise RuntimeError(
                                "neither Orca CLI nor local Chrome/Chromium (google-chrome-stable / chromium) is available for --browser-cjk"
                            )
                        browser_backend_used = "headless_chrome"
                        pdf_out = Path(export_pdf_dir).resolve() if export_pdf_dir else None
                        ev_map, exported_pdfs = _eval_a4_files_via_headless_chrome(
                            chrome_resolved, a4_files, port, eval_js, tdir, export_pdf_dir=pdf_out
                        )
                        if browser_cjk:
                            for hp in a4_files:
                                ev = ev_map[hp.name]
                                for bi in ev["iss"]:
                                    violations.append(f"{hp.name} [browser-cjk]: {bi}")
                                for r in reports:
                                    if r["file"] == hp.name:
                                        r["browser_sheets"] = ev["sheets"]
                                        r["browser_issues"] = ev["iss"]
                finally:
                    if tab_id:
                        subprocess.run([orca_resolved or orca_bin, "tab", "close", "--page", tab_id], capture_output=True, timeout=10)
                    srv.shutdown()
                    srv.server_close()

    out_res = dict(
        verdict="PASS" if not violations else "FAIL",
        files_checked=len(html_files),
        browser_cjk_enabled=browser_cjk,
        browser_cjk_backend=browser_backend_used,
        max_printable_px=max_printable_px,
        reports=reports,
        violations=violations,
    )
    if export_pdf_dir:
        out_res["exported_pdfs"] = exported_pdfs
    return out_res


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
            ver_claims, claim_errs = verify_html_claims_against_ledger(txt, eff_ledger, strict_deliverable=True)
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
    for sym_p in sorted(rdir.rglob("*")):
        if sym_p.is_symlink():
            violations.append(f"symlink forbidden in reports_dir: {sym_p.relative_to(rdir)}")
    portal_excl, portal_errs = portal_index.load_verified_portal_outputs_in_dir(rdir, recursive=True)
    violations.extend(portal_errs)
    html_files = [
        p for p in sorted(rdir.rglob("*.html"))
        if p.is_file()
        and not p.is_symlink()
        and not portal_index.is_verified_portal_bytes(p.relative_to(rdir).as_posix(), p.read_bytes(), portal_excl)
    ]
    pdf_files = sorted(p for p in rdir.rglob("*.pdf") if p.is_file() and not p.is_symlink())
    if not html_files and not pdf_files:
        return dict(principle="check6_report_manifests (账表相符)", verdict="FAIL", verified_reports=[], violations=[f"no .html deliverables in {rdir}"])
    if not html_files:
        violations.append(f"no stamped .html deliverables in {rdir} (found PDF-only deliverables without HTML manifest)")

    ledger = build_ground_truth_ledger(files, expected_commit, age=age, sex=sex, state_dir=state_dir) if files is not None else None
    exp_rec_sha = compute_records_sha256(files) if files is not None else None

    verified = []
    total_claims_verified = 0
    for pp in pdf_files:
        rel_pdf = pp.relative_to(rdir).as_posix()
        if ledger is None:
            violations.append(f"{rel_pdf}: cannot verify PDF deliverable tol=0.0 claims without patient ground-truth ledger")
        else:
            p_ver, p_errs = verify_pdf_deliverable_against_ledger(pp.read_bytes(), ledger, label=rel_pdf, strict_deliverable=True)
            violations.extend(p_errs)
            total_claims_verified += len(p_ver)
    for hp in html_files:
        rel_hp = hp.relative_to(rdir).as_posix()
        txt = hp.read_text(encoding="utf-8")
        m = _MANIFEST_TAG_RE.search(txt)
        if not m:
            violations.append(f"{rel_hp}: missing embedded medcare-reconcile-manifest JSON block")
            continue
        try:
            mf = json.loads(m.group(1))
        except Exception as exc:
            violations.append(f"{rel_hp}: malformed manifest JSON ({exc})")
            continue
        if mf.get("schema") != MANIFEST_SCHEMA:
            violations.append(f"{rel_hp}: unsupported schema {mf.get('schema')}")
        expect_sig = compute_manifest_hash(mf)
        if mf.get("manifest_sha256") != expect_sig:
            violations.append(f"{rel_hp}: manifest_sha256 cryptographic signature mismatch!")
        if mf.get("body_sha256"):
            actual_body_sha = _sha256_bytes(_strip_manifest_block(txt).encode("utf-8"))
            if actual_body_sha != mf["body_sha256"]:
                violations.append(f"{rel_hp}: HTML body tampered after stamping (body_sha256 mismatch)!")
        rc = mf.get("records_commit", "")
        if not rc or rc == "working-tree":
            violations.append(f"{rel_hp}: forbidden uncommitted 'working-tree' anchor")
        elif expected_commit and rc != expected_commit:
            violations.append(f"{rel_hp}: stale records_commit ({rc[:12]} != {expected_commit[:12]})")
        if mf.get("profile") != norm_exp_prof:
            violations.append(f"{rel_hp}: report profile mismatch (manifest={mf.get('profile')!r}, expected={norm_exp_prof!r})")
        if expected_profile_root is not None and (norm_exp_prof is not None or mf.get("profile_root") is not None):
            if mf.get("profile_root") != expected_profile_root:
                violations.append(f"{rel_hp}: report profile_root mismatch ({mf.get('profile_root')!r} != {expected_profile_root!r})")
        if expected_workspace_id is not None and (norm_exp_prof is not None or mf.get("workspace_id") is not None):
            if mf.get("workspace_id") != expected_workspace_id:
                violations.append(f"{rel_hp}: report workspace provenance mismatch")
        if exp_rec_sha is not None and (norm_exp_prof is not None or mf.get("records_sha256") is not None):
            if mf.get("records_sha256") != exp_rec_sha:
                violations.append(f"{rel_hp}: patient records_sha256 content digest mismatch")
        if expected_token and mf.get("imaging_token") not in (expected_token, "not_applicable"):
            violations.append(f"{rel_hp}: stale imaging_token ({mf.get('imaging_token')[:12]} != {expected_token[:12]})")
        if expected_engine_head and mf.get("engine_head") != expected_engine_head:
            violations.append(f"{rel_hp}: stale engine_head ({mf.get('engine_head')[:8]} != {expected_engine_head[:8]})")

        claims_cnt = mf.get("claims_verified_count", 0)
        if ledger is not None:
            ver_claims, claim_errs = verify_html_claims_against_ledger(txt, ledger, strict_deliverable=True)
            for ce in claim_errs:
                violations.append(f"{rel_hp}: {ce}")
            claims_cnt = len(ver_claims)
            total_claims_verified += claims_cnt

        verified.append(dict(
            file=rel_hp,
            report_id=mf.get("report_id"),
            records_commit=rc[:12],
            claims_verified=claims_cnt,
            manifest_sha256=mf.get("manifest_sha256", "")[:16],
        ))

    return dict(
        principle="check6_report_manifests (账表相符)",
        verdict="PASS" if not violations else "FAIL",
        reports_checked=len(html_files) + len(pdf_files),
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
