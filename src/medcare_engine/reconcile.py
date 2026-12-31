"""Executable Six-Principles Engineering & Clinical Reconciliation Suite (`medcare-reconcile-chain.v1`):
  check1 (账理相符): Biochemical endogenous identities (TBIL=DBIL+IBIL, TP=ALB+GLB, A/G, WBC=5-diff), 3D segment sum, & drain water-balance conservation
  check2 (账构相符): Pure VM-Core zero-GPU isolation, Zero-PHI repo hygiene, & GPU Worker Zero-Silent-Fallback gate
  check3 (账码相符): 100% MCP tool registry parity & review receipt denominator closure
  check4 (账署相符): Git HEAD <-> Installed Runtime <-> Remote GPU Worker SHA-256 <-> SOUL contract parity
  check5 (账实相符): Formula vs hospital-printed lab values & cross-modality (CT vs MR) 3D organ ratio parity
  check6 (账表相符): Cryptographic SHA-256 manifest verification across all deliverable HTML reports (zero 'working-tree' or stale commit)
"""
import datetime, hashlib, json, os, re, sqlite3, subprocess
from pathlib import Path
from . import clinical, evidence, plugin_loader, probe, sync, viewer
from .viewer import ENGINE_ROOT

MANIFEST_SCHEMA = "medcare-reconcile-chain.v1"
_MANIFEST_TAG_RE = re.compile(
    r'<script\s+type="application/json"\s+id="medcare-reconcile-manifest">\s*([\s\S]*?)\s*</script>\r?\n?',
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


def build_ground_truth_ledger(
    files: dict,
    commit: str,
    age: float | None = None,
    sex: str = "",
    state_dir: str | Path | None = None,
) -> dict:
    """Build an authoritative claim-verification ledger from published patient files & audited DICOM state."""
    from . import periop

    metrics: dict[str, dict] = {}
    rows = clinical.load_all_labs(files)
    for r in rows:
        c = r["canonical"]
        v = r["harmonized_value"] if r["harmonized_value"] is not None else r["value"]
        if not c or v is None:
            continue
        rec = dict(value=float(v), raw_value=float(r["value"]), unit=r["unit"], source=r["record"], review=r["review"])
        metrics[f"lab:{c}:{r['date']}"] = dict(value=float(r["value"]), harmonized=float(v), source=r["record"])
        metrics[f"lab_latest:{c}"] = rec
        pk = f"lab_peak:{c}"
        if pk not in metrics or float(r["value"]) >= metrics[pk]["value"]:
            metrics[pk] = dict(value=float(r["value"]), harmonized=float(v), source=r["record"])

    cov = clinical.clinical_overview(files, commit, age=age, sex=sex)
    prc = periop.perioperative_risk_card(files, commit, age=age, sex=sex)
    renal = cov["calculators"].get("renal_and_dosing") or {}
    if renal.get("ckd_epi_2021_egfr_ml_min_173m2") is not None:
        metrics["score:egfr"] = dict(value=float(renal["ckd_epi_2021_egfr_ml_min_173m2"]), source="clinical_overview.ckd_epi_2021")
    albi = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
    if albi.get("albi_score") is not None:
        metrics["score:albi"] = dict(value=float(albi["albi_score"]), source="clinical_overview.albi")
    ni = cov["calculators"].get("nutrition_and_inflammation") or {}
    imm = ni.get("latest") or ((ni.get("trajectory") or [{}])[-1])
    pni_val = imm.get("pni_onodera") if imm.get("pni_onodera") is not None else imm.get("pni")
    if pni_val is not None:
        metrics["score:pni"] = dict(value=float(pni_val), source="clinical_overview.pni_onodera")
    if prc.get("nrs2002_and_espen_nutrition", {}).get("nrs2002_score") is not None:
        metrics["score:nrs2002"] = dict(value=float(prc["nrs2002_and_espen_nutrition"]["nrs2002_score"]), source="perioperative_risk_card.nrs2002")
    if prc.get("caprini_vte_risk", {}).get("score") is not None:
        metrics["score:caprini"] = dict(value=float(prc["caprini_vte_risk"]["score"]), source="perioperative_risk_card.caprini")
    if prc.get("ariscat_pulmonary_risk", {}).get("score") is not None:
        metrics["score:ariscat"] = dict(value=float(prc["ariscat_pulmonary_risk"]["score"]), source="perioperative_risk_card.ariscat")
    if prc.get("rcri_cardiac_risk", {}).get("score") is not None:
        metrics["score:rcri"] = dict(value=float(prc["rcri_cardiac_risk"]["score"]), source="perioperative_risk_card.rcri")

    file_lines = {fp: len(content.splitlines()) for fp, content in files.items()}
    dicom_series: dict[str, int] = {}
    if state_dir:
        cat_f = Path(state_dir) / "catalog.json"
        try:
            cat = json.loads(_read_bytes_cli(cat_f).decode("utf-8"))
            raw_cat = cat.get("catalog") or cat.get("series") or []
            cat_items = list(raw_cat.values()) if isinstance(raw_cat, dict) else list(raw_cat)
            for s in cat_items:
                if not isinstance(s, dict):
                    continue
                fc = int(s.get("frames", 0))
                sid = str(s.get("series", ""))
                if sid:
                    dicom_series[sid] = max(dicom_series.get(sid, 0), fc)
                k2 = f"{s.get('study_date','')}:{s.get('series_number','')}"
                dicom_series[k2] = max(dicom_series.get(k2, 0), fc)
        except Exception:
            pass

    return dict(metrics=metrics, file_lines=file_lines, dicom_series=dicom_series)


_TAG_ATTR_RE = re.compile(r"<[a-zA-Z0-9]+\b[^>]*\bdata-mc-(?:claim|src|slice|lab-val)\s*=\s*['\"][^>]*>", re.IGNORECASE)
_KV_RE = re.compile(r"\b(data-mc-[a-z0-9_-]+)\s*=\s*['\"]([^'\"]*)['\"]", re.IGNORECASE)
_STRICT_TBL_RE = re.compile(r"<table\b[^>]*\bdata-mc-lab-table\s*=\s*['\"]strict['\"][^>]*>([\s\S]*?)</table>", re.IGNORECASE)
_TR_RE = re.compile(r"<tr\b[^>]*>([\s\S]*?)</tr>", re.IGNORECASE)
_TD_RE = re.compile(r"<td\b([^>]*)>([\s\S]*?)</td>", re.IGNORECASE)
_ASCII_NUM_RE = re.compile(r"[-+]?[0-9]+(?:\.[0-9]+)?")


def _extract_anchor_elements_with_text(html_txt: str) -> list[tuple[dict[str, str], str]]:
    from html.parser import HTMLParser

    class _AnchorParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[dict] = []
            self.items: list[tuple[dict[str, str], str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            tracked = any(k in amap for k in ("data-mc-claim", "data-mc-src", "data-mc-slice", "data-mc-lab-val"))
            node = {"tag": tag.lower(), "attrs": amap, "tracked": tracked, "buf": [], "order": len(self.items)}
            if tracked:
                self.items.append((amap, ""))
            self.stack.append(node)

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            if any(k in amap for k in ("data-mc-claim", "data-mc-src", "data-mc-slice", "data-mc-lab-val")):
                self.items.append((amap, ""))

        def handle_data(self, data: str) -> None:
            for node in self.stack:
                if node["tracked"]:
                    node["buf"].append(data)

        def handle_endtag(self, tag: str) -> None:
            t_low = tag.lower()
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx]["tag"] == t_low:
                    popped = self.stack.pop(idx)
                    if popped["tracked"]:
                        self.items[popped["order"]] = (popped["attrs"], "".join(popped["buf"]).strip())
                    break

    parser = _AnchorParser()
    parser.feed(_strip_manifest_block(html_txt))
    for rem_node in reversed(parser.stack):
        if rem_node["tracked"]:
            parser.items[rem_node["order"]] = (rem_node["attrs"], "".join(rem_node["buf"]).strip())
    return parser.items


def _parse_visible_claim_number(vis_txt: str) -> tuple[float | None, str | None]:
    clean = re.sub(r"\s+", " ", (vis_txt or "")).strip()
    if not clean:
        return None, "empty visible text"
    pv = clinical.parse_lab_value(clean).get("value")
    nums = _ASCII_NUM_RE.findall(clean)
    if pv is not None:
        if len(nums) > 1:
            vals = [float(n) for n in nums]
            if max(abs(v - float(pv)) for v in vals) > 1e-6:
                return None, f"ambiguous multiple numbers in visible cell '{clean[:40]}'"
        return float(pv), None
    if len(nums) == 1:
        return float(nums[0]), None
    if not nums:
        return None, f"no visible numeric value in '{clean[:40]}'"
    return None, f"multiple conflicting numbers in visible text '{clean[:40]}'"


def verify_html_claims_against_ledger(html_txt: str, ledger: dict) -> tuple[list[dict], list[str]]:
    """Verify every `data-mc-claim`, `data-mc-src`, `data-mc-slice` anchor, visible cell number parity,
    AND zero untagged numeric data cells inside any `<table data-mc-lab-table='strict'>`."""
    verified, violations = [], []
    metrics = ledger["metrics"]
    file_lines = ledger["file_lines"]
    dicom_series = ledger["dicom_series"]
    unit_skip = {
        "—", "-", "未测", "未复测", "u/l", "μmol/l", "umol/l", "mmol/l", "g/l", "mg/l", "mg/dl",
        "ng/ml", "pg/ml", "iu/ml", "u/ml", "%", "s", "mmhg", "10^9/l", "10⁹/l", "10^12/l", "10¹²/l",
        "ml/min/1.73m²", "ml/min", "g/l / u/l", "g/l / 10⁹/l", "— / mg/l", "u/ml / %",
    }

    for tbody in _STRICT_TBL_RE.findall(html_txt):
        for tr_inner in _TR_RE.findall(tbody):
            tds = _TD_RE.findall(tr_inner)
            if len(tds) < 2:
                continue
            for td_attrs, td_inner in tds[1:]:
                full_td = f"<td{td_attrs}>{td_inner}</td>"
                if "col-write" in td_attrs or "write-cell" in td_attrs:
                    continue
                plain = re.sub(r"<[^>]+>", "", td_inner).strip()
                if not plain or plain.lower() in unit_skip:
                    continue
                if re.search(r"\d", plain) and "data-mc-claim=" not in full_td and "data-mc-src=" not in full_td:
                    violations.append(f"unverified numeric cell in strict lab table (missing data-mc-claim): '{plain[:40]}'")

    for attrs, vis_txt in _extract_anchor_elements_with_text(html_txt):
        src = attrs.get("data-mc-src", "")
        if src:
            fp, _, loc = src.partition("#")
            if fp not in file_lines:
                violations.append(f"broken source file reference '{src}' (not in snapshot)")
            elif loc:
                nums = [int(n) for n in re.findall(r"\d+", loc)]
                max_ln = file_lines[fp]
                if nums and (min(nums) < 1 or max(nums) > max_ln):
                    violations.append(f"out-of-range source line '{src}' (valid 1..{max_ln})")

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

        ckey = attrs.get("data-mc-claim", "")
        has_lab_val = "data-mc-lab-val" in attrs
        if has_lab_val and not ckey:
            violations.append(f"data-mc-lab-val='{attrs['data-mc-lab-val']}' missing paired data-mc-claim key")
            continue
        if ckey:
            if ckey not in metrics:
                violations.append(f"unbacked claim key '{ckey}' not found in ground-truth ledger")
                continue
            if has_lab_val and "data-mc-val" in attrs:
                try:
                    if abs(float(attrs["data-mc-lab-val"]) - float(attrs["data-mc-val"])) > 1e-6:
                        violations.append(
                            f"claim '{ckey}' conflicting data-mc-lab-val ({attrs['data-mc-lab-val']}) vs data-mc-val ({attrs['data-mc-val']})"
                        )
                        continue
                except ValueError:
                    violations.append(f"claim '{ckey}' has non-numeric data-mc-lab-val/data-mc-val")
                    continue
            raw_v = attrs["data-mc-lab-val"] if has_lab_val else attrs.get("data-mc-val", "")
            try:
                claimed_v = float(raw_v)
            except ValueError:
                violations.append(f"claim '{ckey}' has non-numeric declared value '{raw_v}'")
                continue
            tol = float(attrs.get("data-mc-tol", "0.15"))
            vis_v, vis_err = _parse_visible_claim_number(vis_txt)
            vis_ok = True
            if vis_v is None:
                violations.append(f"claim '{ckey}' visible value check failed ({vis_err}) vs declared {claimed_v}")
                vis_ok = False
            elif abs(vis_v - claimed_v) > max(tol, 1e-6):
                violations.append(
                    f"claim '{ckey}' visible number tampered: visible '{vis_txt[:32]}' ({vis_v}) != declared {claimed_v}"
                )
                vis_ok = False
            truth = metrics[ckey]
            candidates = [truth["value"]]
            if "harmonized" in truth:
                candidates.append(truth["harmonized"])
            diff = min(abs(claimed_v - tv) for tv in candidates)
            vis_diff = min(abs(vis_v - tv) for tv in candidates) if vis_v is not None else 0.0
            if diff > tol or vis_diff > tol:
                violations.append(
                    f"claim mismatch on '{ckey}': HTML shows {vis_v if vis_v is not None else raw_v} (attr {claimed_v}) vs ledger {truth['value']} ({truth['source']}, diff={max(diff, vis_diff):.3f} > tol={tol})"
                )
            elif vis_ok:
                verified.append(dict(claim=ckey, value=claimed_v, visible=vis_v, truth=truth["value"], source=src or truth["source"]))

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

    claims_cnt = 0
    if files is not None:
        ledger = build_ground_truth_ledger(files, records_commit, age=age, sex=sex, state_dir=state_dir)
        ver_claims, claim_errs = verify_html_claims_against_ledger(txt, ledger)
        if claim_errs:
            raise ValueError(f"{p.name} failed ground-truth claim reconciliation before stamping: {claim_errs}")
        claims_cnt = len(ver_claims)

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
        stamped_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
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
def check1_conservation(files: dict, state_dir: str | Path | None = None) -> dict:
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
    if state_dir:
        sdir = Path(state_dir) / "totalseg"
        if sdir.is_dir() and os.access(sdir, os.R_OK):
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


# ==================== CHECK 2: 账构相符 ====================
def check2_architecture() -> dict:
    import ast

    violations = []
    gpu_pkg_word = "totalseg" + "mentator"
    torch_imp_word = "import " + "torch"
    forbidden_gpu_roots = {"to" + "rch", gpu_pkg_word, "cupy", "triton", "pycuda"}
    pem_hdr = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    rsa_hdr = "-----BEGIN " + "PRIVATE KEY-----"

    # 1. Pure VM-Core zero-GPU coupling (literal + AST import graph check)
    core_dir = ENGINE_ROOT / "src/medcare_engine"
    core_files = sorted(p for p in core_dir.glob("*.py") if not p.is_symlink())
    for sym_p in sorted(core_dir.glob("*.py")):
        if sym_p.is_symlink():
            violations.append(f"symlink forbidden in VM Core directory: {sym_p.name}")
    for pf in core_files:
        src_txt = pf.read_text(encoding="utf-8")
        low = src_txt.lower()
        if gpu_pkg_word in low or torch_imp_word in low:
            violations.append(f"GPU dependency leaked into VM Core file: {pf.name}")
            continue
        try:
            tree = ast.parse(src_txt, filename=pf.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0].lower() in forbidden_gpu_roots:
                            violations.append(f"AST GPU import '{alias.name}' leaked into VM Core file: {pf.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".")[0].lower() in forbidden_gpu_roots:
                        violations.append(f"AST GPU from-import '{node.module}' leaked into VM Core file: {pf.name}")
        except SyntaxError as exc:
            violations.append(f"syntax error in VM Core file {pf.name}: {exc}")

    # 2. Zero-PHI & zero private LAN IP / private key / DICOM binary / symlink in engine repository
    scanned_files = 0
    for p in sorted(ENGINE_ROOT.rglob("*")):
        if any(part in p.parts for part in (".git", ".venv", "venv", "__pycache__")):
            continue
        if p.is_symlink():
            violations.append(f"symlink forbidden in engine repo: {p.relative_to(ENGINE_ROOT)}")
            continue
        if p.is_file():
            if not os.access(p, os.R_OK):
                continue
            scanned_files += 1
            raw = p.read_bytes()
            if len(raw) >= 132 and raw[128:132] == b"DICM":
                violations.append(f"raw DICOM binary found in engine repo: {p.relative_to(ENGINE_ROOT)}")
                continue
            if p.name in ("test_engine.py", "reconcile.py") or p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
                continue
            txt = raw.decode("utf-8", errors="replace")
            if pem_hdr in txt or rsa_hdr in txt:
                violations.append(f"private key block found in {p.relative_to(ENGINE_ROOT)}")
            if _LAN_IP_RE.search(txt):
                violations.append(f"hardcoded private LAN IP found in {p.relative_to(ENGINE_ROOT)}")

    # 3. GPU Worker Zero-Silent-Fallback check
    worker_f = ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin/worker.py"
    if worker_f.is_file():
        w_txt = worker_f.read_text(encoding="utf-8")
        if 'dev = "cpu"' in w_txt or "Zero-Fallback gate" not in w_txt:
            violations.append("GPU worker.py violates Zero-Silent-Fallback (contains silent CPU fallback or lacks Zero-Fallback gate)")
    else:
        violations.append("missing plugins/gpu/medcare_gpu_plugin/worker.py")

    return dict(
        principle="check2_architecture (账构相符)",
        verdict="PASS" if not violations else "FAIL",
        vm_core_modules_checked=len(core_files),
        repo_files_scanned=scanned_files,
        zero_silent_fallback_enforced=("Zero-Fallback gate" in worker_f.read_text(encoding="utf-8") if worker_f.is_file() else False),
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
    expected_profile: str | None = None,
    expected_profile_root: str | None = None,
    expected_workspace_id: str | None = None,
    require_records_sha: bool = False,
) -> dict:
    from . import profiles as prof_mod
    norm_exp_prof = prof_mod.validate_slug(expected_profile) if expected_profile else None
    violations: list[str] = []
    if not html_texts:
        return dict(principle="check6_report_manifests (账表相符)", verdict="FAIL", verified_reports=[], violations=["no .html deliverables provided"])

    ledger = build_ground_truth_ledger(files, expected_commit, age=age, sex=sex, state_dir=state_dir) if files is not None else None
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
        if expected_profile_root is not None and (norm_exp_prof is not None or mf.get("profile_root") is not None):
            if mf.get("profile_root") != expected_profile_root:
                violations.append(f"{fname}: report profile_root mismatch ({mf.get('profile_root')!r} != {expected_profile_root!r})")
        if expected_workspace_id is not None and (norm_exp_prof is not None or mf.get("workspace_id") is not None):
            if mf.get("workspace_id") != expected_workspace_id:
                violations.append(f"{fname}: report workspace provenance mismatch")
        if exp_rec_sha is not None and (require_records_sha or norm_exp_prof is not None or mf.get("records_sha256") is not None):
            if mf.get("records_sha256") != exp_rec_sha:
                violations.append(f"{fname}: patient records_sha256 content digest mismatch")
        if expected_token and mf.get("imaging_token") not in (expected_token, "not_applicable"):
            violations.append(f"{fname}: stale imaging_token ({str(mf.get('imaging_token'))[:12]} != {expected_token[:12]})")
        if expected_engine_head and mf.get("engine_head") != expected_engine_head:
            violations.append(f"{fname}: stale engine_head ({str(mf.get('engine_head'))[:8]} != {expected_engine_head[:8]})")

        claims_cnt = mf.get("claims_verified_count", 0)
        if ledger is not None:
            ver_claims, claim_errs = verify_html_claims_against_ledger(txt, ledger)
            for ce in claim_errs:
                violations.append(f"{fname}: {ce}")
            claims_cnt = len(ver_claims)
            total_claims_verified += claims_cnt

        verified.append(dict(
            file=fname,
            report_id=mf.get("report_id"),
            records_commit=rc[:12],
            claims_verified=claims_cnt,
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
