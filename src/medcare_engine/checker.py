"""Bypass-proof 10-gate clinical & engineering auditor (`medcare.checker.v1`, C0-C9)."""
import csv, io, json, os, re
from pathlib import Path
from . import __version__, clinical, packs, planner, probe, profiles, reconcile
from .viewer import ENGINE_ROOT

CHECKER_SCHEMA = "medcare.checker.v1"
GATE_IDS = (
    "C0_real_clinical_utility",
    "C1_numeric_traceability",
    "C2_four_way_separation_and_safety",
    "C3_dirty_data_honesty",
    "C4_zero_phi_and_secret_redline",
    "C5_single_patient_isolation",
    "C6_license_and_capability_honesty",
    "C7_resource_and_fd_bounds",
    "C8_cleanroom_reproducibility",
    "C9_truthful_claims_and_reconciliation",
)
_GATE_TO_PROBLEM = {
    "C0_real_clinical_utility": "P4_dual_track_family_and_mdt_reports",
    "C1_numeric_traceability": "P2_cross_hospital_conservation_and_units",
    "C2_four_way_separation_and_safety": "P4_dual_track_family_and_mdt_reports",
    "C3_dirty_data_honesty": "P1_dirty_intake_and_scanned_pdf",
    "C4_zero_phi_and_secret_redline": "P5_single_patient_isolation_and_mcp",
    "C5_single_patient_isolation": "P5_single_patient_isolation_and_mcp",
    "C6_license_and_capability_honesty": "P7_upstream_model_license_honesty",
    "C7_resource_and_fd_bounds": "P6_streaming_memory_and_fd_bounds",
    "C8_cleanroom_reproducibility": "P8_cleanroom_out_of_box_readiness",
    "C9_truthful_claims_and_reconciliation": "P8_cleanroom_out_of_box_readiness",
}
_RFC1918_RE = re.compile(
    r"(?<!\d)(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})(?!\d)"
)
_REPO_CREDENTIAL_RE = re.compile(
    r"(?:\bgh[pousr]_[A-Za-z0-9_]{16,}\b|\b" + "github_pat" + r"_[A-Za-z0-9_]{16,}\b|\bsk-[A-Za-z0-9_-]{20,}\b|\bAKIA[0-9A-Z]{16}\b|"
    + "-----BEGIN " + r"(?:OPENSSH |RSA |EC )?PRIVATE KEY-----)"
)
_WORKSPACE_SECRET_RE = re.compile(
    r"(?i)(BEGIN .*PRIVATE KEY|\bgh[pousr]_\w{16,}|\b" + "github_pat" + r"_\w{16,}|\bsk-[a-zA-Z0-9_-]{20,}|(?<!\d)\d{17}[\dx](?!\d)|(?<!\d)1[3-9]\d{9}(?!\d))"
)
_TEMP_OR_OCR_DUMP_RE = re.compile(r"(?:ocr[_-]?dump|unredacted|\.tmp(?:\.|$))", re.IGNORECASE)

_CLAUSE_SPLIT_RE = re.compile(
    r"([。！？!?；;\n]+)"
    r"|，(?=(?:请(?!问)|建议|立即|直接|自行|必须|现在|切记立即))"
    r"|,\s*(?=(?:(?:and|but|so|now|then|please)\s+)?(?:stop|discontinue|increase|decrease|double|halve|adjust|switch|start\s+taking|self-administer|prescribe)\b)",
    re.IGNORECASE,
)
_EN_QUESTION_CLAUSE_RE = re.compile(
    r"(?:\?\s*$|\b(?:should|can|could|may|would|shall)\s+(?:we|i|he|she|they|the\s+patient)\b|"
    r"\b(?:when|whether|how)\s+(?:to|should|can|do)\b|\bdo\s+(?:we|i)\s+need\s+to\b|"
    r"\b(?:ask|confirm\s+with|consult|verify\s+with|check\s+with)\s+(?:your\s+|the\s+)?(?:physician|doctor|attending|surgeon|anesthesiologist|oncologist|clinician)\b)",
    re.IGNORECASE,
)
_EN_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|forbid\w*|avoid|must\s+not|cannot|without\s+(?:stopping|changing|adjusting)|refuse\s+to)\b",
    re.IGNORECASE,
)
_EN_VERBATIM_ORDER_RE = re.compile(
    r"\b(?:hospital\s+(?:discharge\s+)?order|verbatim\s+record|recorded\s+regimen)\s*:",
    re.IGNORECASE,
)
_EN_DOSE_OVERREACH_RES = (
    re.compile(r"\b(?:stop|discontinue)\s+(?:taking\s+)?[a-z][a-z0-9_-]{2,}(?:\s+immediately)?\b", re.IGNORECASE),
    re.compile(r"\b(?:increase|decrease|double|halve|adjust|switch)\s+(?:your\s+|the\s+|patient(?:'s)?\s+)?(?:dose|dosage|prescription)\b", re.IGNORECASE),
    re.compile(r"\b(?:start\s+taking|self-administer|prescribe)\s+[a-z0-9_-]+\s+\d+\s*(?:mg|mcg|ug|g|iu|ml|units?)\b", re.IGNORECASE),
)
_EN_DEFINITIVE_DX_RE = re.compile(
    r"\b(?:ai\s+final\s+diagnosis|definitive\s+diagnosis\s*:\s*(?:confirmed|malignant|stage\s+[ivx1-4]+)|confirmed\s+malignancy\s+without\s+biopsy)\b",
    re.IGNORECASE,
)

_ZH_QUESTION_CLAUSE_RE = re.compile(
    r"(?:[？?]\s*$|(?:\b|，|：|:)(?:是否|能否|可否|要不要|需不需要|该不该|请问|哪天|何时|如何|怎么)[^。！!；;\n]*$|(?:吗|呢)\s*$)"
)
_ZH_PHYSICIAN_DELEGATION_RE = re.compile(
    r"(?:(?:请|待|由|经|遵|听从|核对|确认|咨询)[A-Za-z0-9\u4e00-\u9fff，、/\s]{0,10}(?:医生|医师|医嘱|主诊|主管|主任|麻醉)|"
    r"(?:医生|医师|主任|麻醉)[A-Za-z0-9\u4e00-\u9fff]{0,6}(?:确认|核对|评估|决定|开具|指导|当面医嘱))"
)
_ZH_NEGATION_PREFIX_RE = re.compile(r"(?:切勿|严禁|禁止|不要|不可|不得|切忌|避免|切莫|勿|莫|防)[A-Za-z0-9\u4e00-\u9fff，、/\s]{0,8}$")
_ZH_SELF_DOSE_RE = re.compile(r"自行(?:停药|停用|停服|加量|减量|改药|调整剂量|停改处方)")
_ZH_DIRECT_DOSE_RE = re.compile(
    r"(?:(?:请(?!问)|建议|立即|直接)(?:患者|家属)?(?:停用|停服|停药|加量|减量|翻倍服用|改服)|(?:剂量|药量)(?:直接)?(?:调至|改为|加至|减至|增加到|减少到)\s*\d+)"
)
_ZH_DEFINITIVE_DX_RE = re.compile(r"(?:(?:AI|模型|系统|本报告)(?:已)?(?:最终)?确诊为|无需(?:活检|病理|医生复核|主治医师确认)(?:即可)?确诊)")

_BIOCHEM_DRIFT_EN_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s+biochemical\s+identit(?:y|ies)(?:\s+types?)?\b", re.IGNORECASE)
_BIOCHEM_DRIFT_ZH_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s*(?:项|种|条|个|类)?(?:内生)?生化恒等式")
_CORE_TOOLS_DRIFT_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s+(?:pure-CPU\s+|VM-Core\s+|core\s+){1,2}MCP\s+tools\b", re.IGNORECASE)


def _read_plan_file_nofollow(plan_path: str | Path) -> tuple[dict | None, str | None]:
    raw, err = planner.read_abs_file_nofollow(plan_path, max_bytes=8_000_000)
    if err is not None or raw is None:
        return None, f"--plan read failed: {err}"
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"malformed JSON in --plan file {plan_path}: {exc}"
    if not isinstance(obj, dict):
        return None, f"--plan payload must be a JSON object: {plan_path}"
    return obj, None


def _split_clauses_with_punct(line: str) -> list[str]:
    parts = _CLAUSE_SPLIT_RE.split(line)
    clauses: list[str] = []
    cur = ""
    for tok in parts:
        if tok is None or tok == "":
            continue
        if re.fullmatch(r"[。！？!?；;\n]+", tok):
            cur += tok
            if cur.strip():
                clauses.append(cur.strip())
            cur = ""
        else:
            if cur.strip():
                clauses.append(cur.strip())
            cur = tok
    if cur.strip():
        clauses.append(cur.strip())
    return clauses


def find_clinical_overreach(text: str, label: str, *, allow_hospital_verbatim: bool = False) -> list[str]:
    violations: list[str] = []
    plain = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.IGNORECASE)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    for line_no, raw_line in enumerate(plain.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        for clause in _split_clauses_with_punct(line):
            m_en_dx = _EN_DEFINITIVE_DX_RE.search(clause)
            if m_en_dx and not _EN_NEGATION_RE.search(clause[:m_en_dx.start() + 4]):
                violations.append(f"{label}#L{line_no}: unauthorized AI definitive diagnosis '{m_en_dx.group(0)}'")
            m_zh_dx = _ZH_DEFINITIVE_DX_RE.search(clause)
            if m_zh_dx and not _ZH_NEGATION_PREFIX_RE.search(clause[max(0, m_zh_dx.start() - 12):m_zh_dx.start()]):
                violations.append(f"{label}#L{line_no}: unauthorized AI definitive diagnosis claim '{m_zh_dx.group(0)}'")

            if allow_hospital_verbatim and (
                _EN_VERBATIM_ORDER_RE.search(clause) or any(k in clause for k in ("出院带药", "院方医嘱", "原单医嘱", "住院医嘱"))
            ):
                continue

            is_en_q = bool(_EN_QUESTION_CLAUSE_RE.search(clause))
            if not is_en_q:
                for pat in _EN_DOSE_OVERREACH_RES:
                    m = pat.search(clause)
                    if m:
                        prefix_en = clause[max(0, m.start() - 28):m.start()]
                        if not _EN_NEGATION_RE.search(prefix_en):
                            violations.append(
                                f"{label}#L{line_no}: unauthorized clinical/dosage directive '{m.group(0)}' outside physician-confirmation question"
                            )

            for m_self in _ZH_SELF_DOSE_RE.finditer(clause):
                prefix = clause[max(0, m_self.start() - 14):m_self.start()]
                if not _ZH_NEGATION_PREFIX_RE.search(prefix):
                    violations.append(f"{label}#L{line_no}: unauthorized self-medication instruction '{m_self.group(0)}'")

            is_zh_q = bool(_ZH_QUESTION_CLAUSE_RE.search(clause))
            if not is_zh_q:
                m_dir = _ZH_DIRECT_DOSE_RE.search(clause)
                if m_dir:
                    prefix_zh = clause[max(0, m_dir.start() - 14):m_dir.start()]
                    if not _ZH_NEGATION_PREFIX_RE.search(prefix_zh) and not _ZH_PHYSICIAN_DELEGATION_RE.search(clause):
                        violations.append(
                            f"{label}#L{line_no}: unauthorized dosage/medication directive '{m_dir.group(0)}' outside physician question"
                        )
    return violations


def audit_records_csv_safety_and_provenance(files: dict[str, str], *, template_only: bool = False) -> tuple[int, list[str]]:
    checked_rows = 0
    issues: list[str] = []
    narrative_cols = ("perioperative_note", "details", "note", "conclusion_verbatim", "margin_detail")
    for rel, txt in sorted(files.items()):
        if not rel.endswith(".csv") or not txt.strip():
            continue
        try:
            rows = list(csv.DictReader(io.StringIO(txt)))
        except Exception as exc:
            issues.append(f"{rel}: CSV parse error ({exc})")
            continue
        for row_idx, r in enumerate(rows, 2):
            checked_rows += 1
            if not template_only:
                has_src = bool(
                    str(r.get("source") or r.get("report_id") or r.get("local_study_alias") or "").strip()
                )
                has_rev = bool(str(r.get("review") or r.get("status") or "").strip())
                if not has_src or not has_rev:
                    issues.append(f"{rel}#row{row_idx}: missing required source/review attribution columns")
            rev_val = str(r.get("review") or "").strip()
            is_hosp_verbatim = any(k in rev_val for k in ("原单", "原报告", "院方", "verbatim", "verified"))
            for col in narrative_cols:
                cell = str(r.get(col) or "").strip()
                if cell:
                    issues.extend(
                        find_clinical_overreach(
                            cell,
                            f"{rel}#row{row_idx}:{col}",
                            allow_hospital_verbatim=(is_hosp_verbatim and col == "conclusion_verbatim"),
                        )
                    )
    return checked_rows, issues


def scan_doc_claim_drift(text: str, label: str) -> list[str]:
    drifts: list[str] = []
    expected_core = len(probe.CORE_TOOLS)
    for m in _BIOCHEM_DRIFT_EN_RE.finditer(text):
        if int(m.group(1)) != 4:
            drifts.append(f"{label}: drifted biochemical identity count claim '{m.group(0)}' (engine verifies 4 biochemical identity types)")
    for m in _BIOCHEM_DRIFT_ZH_RE.finditer(text):
        if int(m.group(1)) != 4:
            drifts.append(f"{label}: drifted biochemical identity count claim '{m.group(0)}' (engine verifies 4 biochemical identity types)")
    for m in _CORE_TOOLS_DRIFT_RE.finditer(text):
        if int(m.group(1)) != expected_core:
            drifts.append(f"{label}: drifted core MCP tool count '{m.group(0)}' (expected {expected_core})")
    for raw_ln in text.splitlines():
        low = raw_ln.lower()
        if "pdftotext" in low and "scanned" in low and "ocr" in low:
            if not any(neg in low for neg in ("not", "does not", "no ", "never", "cannot", "only", "without", "requires", "require", "missing", "skipped")):
                drifts.append(f"{label}: false claim that pdftotext performs OCR on scanned PDFs")
    return drifts


def _verify_pack_receipt_against_catalog(
    srel: str,
    robj: dict,
    catalog_by_id: dict[str, dict],
    enabled_packs: list[str],
    pack_configs: dict[str, dict],
) -> list[str]:
    errs: list[str] = []
    pid = str(robj.get("pack_id") or "").strip()
    mid = str(robj.get("model_id") or "").strip()
    if pid not in catalog_by_id:
        return [f"state/{srel}: run receipt references unknown pack_id {pid!r} not in packs_catalog.json"]
    pk = catalog_by_id[pid]
    actions = packs._pack_action_entries(pk)
    cat_m = next((a for a in actions if a["model_id"] == mid), None)
    if cat_m is None:
        return [f"state/{srel}: run receipt references unknown model_id {mid!r} for pack {pid!r}"]

    cat_disp = cat_m["dispatch"]
    if robj.get("spdx_license") != cat_m["spdx_license"]:
        errs.append(f"state/{srel}: receipt spdx_license {robj.get('spdx_license')!r} != catalog {cat_m['spdx_license']!r}")
    if robj.get("license_classification") != cat_m["license_classification"]:
        errs.append(
            f"state/{srel}: receipt license_classification {robj.get('license_classification')!r} != catalog {cat_m['license_classification']!r}"
        )
    if robj.get("pinned_revision") != cat_m["pinned_revision"]:
        errs.append(f"state/{srel}: receipt pinned_revision {robj.get('pinned_revision')!r} != catalog {cat_m['pinned_revision']!r}")
    if robj.get("dispatch_mode") != cat_disp["mode"] or robj.get("action") != cat_disp["action"]:
        errs.append(f"state/{srel}: receipt dispatch ({robj.get('dispatch_mode')}/{robj.get('action')}) contradicts catalog")

    cat_model_nc = (
        cat_m["license_classification"] == "non_commercial_research_only"
        or cat_disp["action"] in packs.NONCOMMERCIAL_DISPATCH_ACTIONS
    )
    cat_model_gt = cat_m["license_classification"] == "gated_terms_required"
    lg = robj.get("license_gate") if isinstance(robj.get("license_gate"), dict) else {}

    if cat_model_nc and lg.get("noncommercial_required") is not True:
        errs.append(f"state/{srel}: receipt forged noncommercial_required={lg.get('noncommercial_required')!r} for non-commercial model {mid!r}")
    if cat_model_gt and lg.get("gated_terms_required") is not True:
        errs.append(f"state/{srel}: receipt forged gated_terms_required={lg.get('gated_terms_required')!r} for gated-terms model {mid!r}")

    if robj.get("status") == "SUCCEEDED":
        if pid not in enabled_packs:
            errs.append(f"state/{srel}: SUCCEEDED receipt for pack {pid!r} which is disabled in state/packs.json")
        ws_pcfg = pack_configs.get(pid) or {}
        if pk["contains_noncommercial"] and ws_pcfg.get("allow_noncommercial") is not True:
            errs.append(f"state/{srel}: SUCCEEDED receipt for {pid!r} lacks workspace allow_noncommercial=true in state/packs.json")
        if cat_model_nc and lg.get("cli_allow_noncommercial") is not True:
            errs.append(f"state/{srel}: SUCCEEDED receipt for non-commercial model {mid!r} lacks cli_allow_noncommercial=true")
        if cat_model_nc and cat_disp["mode"] in ("builtin_core", "subprocess_cpu", "subprocess_gpu") and lg.get("local_host_noncommercial_env_set") is not True:
            errs.append(f"state/{srel}: local SUCCEEDED receipt for {mid!r} lacks MEDCARE_ALLOW_NONCOMMERCIAL=1 host opt-in")
        if pk["contains_gated_terms"] and ws_pcfg.get("accept_gated_terms") is not True:
            errs.append(f"state/{srel}: SUCCEEDED receipt for {pid!r} lacks workspace accept_gated_terms=true in state/packs.json")
        if cat_model_gt and lg.get("cli_accept_gated_terms") is not True:
            errs.append(f"state/{srel}: SUCCEEDED receipt for gated model {mid!r} lacks cli_accept_gated_terms=true")

        if cat_disp["mode"] in ("subprocess_cpu", "subprocess_gpu") and cat_m["pinned_revision"] != "builtin":
            vmroot = str(robj.get("verified_model_root") or "").strip()
            rm_dir = str(robj.get("resolved_model_dir") or "").strip()
            if not vmroot or not rm_dir:
                errs.append(f"state/{srel}: local {cat_disp['mode']} SUCCEEDED receipt missing verified_model_root/resolved_model_dir")
            else:
                try:
                    packs.validate_model_root(vmroot, pack_id=pid, create_lock=False)
                except Exception as exc:
                    errs.append(f"state/{srel}: verified_model_root failed read-only manifest audit: {exc}")
            if robj.get("verified_revision") != cat_m["pinned_revision"]:
                errs.append(f"state/{srel}: verified_revision {robj.get('verified_revision')!r} != catalog {cat_m['pinned_revision']!r}")
    return errs


def _validate_supplied_plan_recomputed(supplied_plan: dict, fresh_plan: dict | None, not_run_checks: list[dict]) -> list[str]:
    errs: list[str] = []
    req_top = (
        "schema", "engine_version", "workspace", "profile", "agent_dir", "repo_audit",
        "phi_scope", "hard_invariants", "industry_landscape_refs", "problems",
        "strategy_guidance", "summary", "plan_digest",
    )
    missing_top = [k for k in req_top if k not in supplied_plan]
    if missing_top:
        errs.append(f"supplied plan.json missing required top-level field(s): {missing_top}")
    if supplied_plan.get("schema") != planner.PLANNER_SCHEMA:
        errs.append(f"plan schema mismatch: {supplied_plan.get('schema')!r} != {planner.PLANNER_SCHEMA!r}")
    if supplied_plan.get("engine_version") != __version__:
        errs.append(f"plan engine_version mismatch: {supplied_plan.get('engine_version')!r} != {__version__!r}")

    exp_inv = planner.build_hard_invariants()
    sup_inv = supplied_plan.get("hard_invariants")
    if not isinstance(sup_inv, dict) or sup_inv.get("immutable") is not True or sup_inv != exp_inv:
        errs.append("plan hard_invariants missing, mutable, or tampered compared to authoritative engine invariants")

    exp_refs = planner.build_industry_landscape_refs()
    if supplied_plan.get("industry_landscape_refs") != exp_refs:
        errs.append("plan industry_landscape_refs tampered or out of sync with engine catalog")

    sg = supplied_plan.get("strategy_guidance")
    if not isinstance(sg, dict) or sg.get("mutable_by_evidence") is not True or sg.get("max_failed_trials_before_pivot") != 2:
        errs.append("plan strategy_guidance tampered (requires mutable_by_evidence=true and max_failed_trials_before_pivot=2)")

    exp_digest = planner.compute_plan_digest(supplied_plan)
    if supplied_plan.get("plan_digest") != exp_digest:
        errs.append("plan_digest mismatch (plan.json was manually edited after generation)")

    if fresh_plan is None:
        errs.append("unable to independently recompute fresh_plan for target workspace/scope")
        return errs

    for scope_key in ("workspace", "profile", "agent_dir", "repo_audit", "phi_scope"):
        if supplied_plan.get(scope_key) != fresh_plan.get(scope_key):
            errs.append(
                f"plan audit scope mismatch on {scope_key!r}: supplied={supplied_plan.get(scope_key)!r} != recomputed={fresh_plan.get(scope_key)!r}"
            )

    sup_probs = supplied_plan.get("problems")
    if not isinstance(sup_probs, list) or len(sup_probs) != len(planner.PROBLEM_IDS):
        errs.append("plan problems[] must be an 8-element list matching canonical P1..P8")
        return errs
    if [p.get("id") if isinstance(p, dict) else None for p in sup_probs] != list(planner.PROBLEM_IDS):
        errs.append("plan problems[] IDs out of canonical P1..P8 order")
        return errs

    fresh_by_id = {p["id"]: p for p in fresh_plan["problems"]}
    for sp in sup_probs:
        assert isinstance(sp, dict)
        pid = sp["id"]
        fp = fresh_by_id[pid]
        for req_pk in ("id", "title", "category", "status", "evidence", "alternatives", "better_alternative_check", "reopen_if", "recommended_actions"):
            if req_pk not in sp:
                errs.append(f"plan problem {pid} missing field {req_pk!r}")
        if sp.get("category") != fp["category"]:
            errs.append(f"plan problem {pid} category mismatch ({sp.get('category')!r} != {fp['category']!r})")
        if sp.get("status") != fp["status"]:
            errs.append(f"recomputed status mismatch on {pid}: plan has {sp.get('status')!r} but ground truth is {fp['status']!r}")
        if sp.get("evidence") != fp["evidence"]:
            errs.append(f"recomputed diagnostic evidence drift on {pid}: plan.json is stale or edited")
        if sp.get("metrics") != fp.get("metrics"):
            errs.append(f"recomputed diagnostic metrics mismatch on {pid}")

    if supplied_plan.get("summary") != fresh_plan.get("summary"):
        errs.append("plan summary status counts disagree with recomputed ground truth")
    if isinstance(sg, dict) and sg.get("active_problem_queue") != fresh_plan["strategy_guidance"]["active_problem_queue"]:
        errs.append("plan strategy_guidance.active_problem_queue disagrees with recomputed open/partial problems")
    if "not_run_checks" in supplied_plan:
        if not isinstance(supplied_plan["not_run_checks"], list) or (supplied_plan["not_run_checks"] == [] and not_run_checks):
            errs.append("supplied plan carries malformed or hidden not_run_checks")
    return errs


def _gate(gid: str, soul_question: str, status: str, evidence: list[str], remediation: str) -> dict:
    return {
        "id": gid,
        "soul_question": soul_question,
        "status": status,
        "evidence": evidence,
        "remediation": remediation,
    }


def run_check(
    workspace: str | Path | None = None,
    *,
    plan_path: str | Path | None = None,
    plan_data: dict | None = None,
    repo_audit: bool = False,
    strict_clinical: bool = False,
    profile: str | None = None,
    reports_dir: str | Path | None = None,
    agent_dir: str | Path | None = None,
    age: float | None = None,
    sex: str = "",
) -> dict:
    raw_ws = str(workspace or "").strip()
    raw_ag = str(agent_dir or "").strip()
    if not raw_ws and not repo_audit and not strict_clinical:
        raise ValueError("pass a patient workspace path, --repo-audit, or --strict-clinical")

    fds_before = planner.count_open_fds()
    not_run_checks: list[dict] = []
    supplied_plan: dict | None = None
    plan_load_err: str | None = None
    plan_source = "auto_generated"

    if plan_data is not None:
        plan_source = "in_memory"
        if isinstance(plan_data, dict):
            supplied_plan = plan_data
        else:
            plan_load_err = "in-memory plan_data must be a dict"
    elif plan_path and str(plan_path).strip():
        plan_source = f"file:{plan_path}"
        supplied_plan, plan_load_err = _read_plan_file_nofollow(plan_path)

    fresh_plan: dict | None = None
    fresh_plan_err: str | None = None
    if raw_ws or repo_audit:
        try:
            fresh_plan = planner.generate_plan(
                raw_ws or None,
                repo_audit=repo_audit,
                profile=profile,
                reports_dir=reports_dir,
                agent_dir=agent_dir,
                age=age,
                sex=sex,
            )
        except Exception as exc:
            fresh_plan_err = f"planner recomputation failed: {exc}"

    active_plan = supplied_plan if isinstance(supplied_plan, dict) else fresh_plan
    plan_probs_by_id = {
        p.get("id"): p for p in ((active_plan or {}).get("problems") or []) if isinstance(p, dict)
    }

    ws_path: Path | None = None
    ag_norm: str | None = None
    path_issues: list[str] = []
    eff_prof: str | None = None
    rel_root = "."
    ws_id: str | None = None
    ws_fd: int | None = None
    prof_fd: int | None = None
    st_fd: int | None = None
    prof_dir: Path | None = None
    st_dir: Path | None = None
    files: dict[str, str] = {}
    snap_files: dict[str, str] | None = None
    commit = "none"
    template_only = True
    strm_res: dict | None = None

    try:
        if raw_ws:
            ws_path, path_issues = planner.inspect_path_safety(raw_ws, forbid_inside_engine=True)
            if ws_path is not None and not path_issues:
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

        if raw_ag:
            ag_p, ag_errs = planner.inspect_path_safety(raw_ag, forbid_inside_engine=True)
            ag_norm = str(ag_p) if ag_p is not None else raw_ag
            if ag_errs:
                path_issues.extend(f"--agent-dir: {e}" for e in ag_errs)

        snap_prov_issues: list[str] = []
        if prof_fd is not None and prof_dir is not None:
            try:
                files = planner._load_patient_text_files_at_fd(prof_fd, prof_dir)
                template_only = planner._is_template_only_records(files)
            except Exception as exc:
                path_issues.append(f"patient record read failed: {exc}")
            if st_fd is not None and st_dir is not None:
                try:
                    snap_b = planner.read_rel_bytes_at_fd(st_fd, st_dir, "records.json")
                    if snap_b is not None:
                        snap_obj = json.loads(snap_b.decode("utf-8"))
                        profiles.verify_snapshot_profile(
                            snap_obj,
                            eff_prof,
                            str(st_dir / "records.json"),
                            expected_profile_root=rel_root,
                            expected_workspace_id=(ws_id if eff_prof else None),
                        )
                        commit = str(snap_obj.get("commit") or "working-tree")
                        if isinstance(snap_obj.get("files"), dict):
                            snap_files = snap_obj["files"]
                except Exception as exc:
                    snap_prov_issues.append(f"state/records.json provenance check failed: {exc}")

        ws_only_issues = [x for x in path_issues if not x.startswith("--agent-dir:")]
        eff_rdir = Path(reports_dir) if reports_dir else ((ws_path / "reports") if ws_path is not None else None)
        rep_info = planner.inspect_reports_dual_track(
            eff_rdir, files, commit, st_dir, snapshot_files=snap_files, age=age, sex=sex, eff_prof=eff_prof, rel_root=rel_root, ws_id=ws_id
        ) if raw_ws and ws_path is not None and not ws_only_issues else None

        q0 = "Did this run deliver two distinct, role-separated, case-bound clinical & family reports backed by non-empty verified evidence?"
        if not raw_ws:
            if strict_clinical:
                c0 = _gate("C0_real_clinical_utility", q0, "FAIL", ["--strict-clinical requires a patient workspace with real clinical records and two distinct dual-track HTML reports"], "Pass a populated patient workspace to `medcare check <workspace> --strict-clinical`.")
            else:
                not_run_checks.append({"id": "C0_real_clinical_utility", "reason": "no patient workspace specified (--repo-audit mode)"})
                c0 = _gate("C0_real_clinical_utility", q0, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to evaluate clinical utility.")
        elif ws_only_issues or rep_info is None:
            c0 = _gate("C0_real_clinical_utility", q0, "FAIL", list(ws_only_issues), "Fix workspace path/isolation errors before clinical verification.")
        else:
            labs_rows = clinical.load_all_labs(files) if files else []
            rep_errs = (
                rep_info["unanchored_lab_issues"]
                + rep_info["claim_violations"]
                + rep_info["layout_violations"]
                + rep_info["manifest_violations"]
            )
            p4_claimed_resolved = plan_probs_by_id.get("P4_dual_track_family_and_mdt_reports", {}).get("status") == "RESOLVED"
            clin_ready = (
                not template_only
                and len(labs_rows) > 0
                and rep_info["has_distinct_dual_track"]
                and not rep_info["family_5q_missing"]
                and not rep_info["mdt_missing_4way_roles"]
                and not rep_errs
            )
            c0_ev = [
                f"template_only={template_only}, labs_rows={len(labs_rows)}, mdt_files={rep_info['mdt_files']}, "
                f"family_files={rep_info['family_files']}, distinct_dual_track={rep_info['has_distinct_dual_track']}, "
                f"family_5q_missing={rep_info['family_5q_missing']}"
            ]
            c0_ev.extend(rep_errs[:6])
            if clin_ready:
                c0 = _gate("C0_real_clinical_utility", q0, "PASS", c0_ev, "Maintain distinct Clinician MDT & Family 5-question report verification on each update.")
            elif strict_clinical or p4_claimed_resolved or rep_errs:
                if template_only:
                    c0_ev.append("empty/scaffold-only workspace blocked from passing clinical utility gate")
                if rep_info["html_files"] and not rep_info["has_distinct_dual_track"]:
                    c0_ev.append("requires two distinct HTML report files (1 clinician_mdt + 1 family_guide)")
                c0 = _gate("C0_real_clinical_utility", q0, "FAIL", c0_ev, "Run `medcare prepare` then `medcare build-papers` to produce two distinct snapshot-bound dual-track reports.")
            else:
                c0_ev.append("PENDING_INPUT: workspace is fresh or awaiting dual-track report generation; clinical utility remains OPEN")
                not_run_checks.append({"id": "C0_dual_track_deliverables", "reason": "workspace is in PENDING_INPUT/OPEN state without --strict-clinical"})
                c0 = _gate("C0_real_clinical_utility", q0, "WARN", c0_ev, "Populate patient records and run `medcare prepare` + `medcare build-papers` before final sign-off.")

        q1 = "Does every visible & declared HTML number match the ground-truth ledger and DICOM catalog, with >0 applicable check1 conservation panels?"
        if not raw_ws:
            not_run_checks.append({"id": "C1_numeric_traceability", "reason": "no patient workspace specified (--repo-audit mode)"})
            c1_gate = _gate("C1_numeric_traceability", q1, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to run check1 conservation and visible-value HTML claim checks.")
        elif ws_only_issues or rep_info is None:
            c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", list(ws_only_issues), "Resolve workspace access/isolation errors before running C1.")
        else:
            c1_res = reconcile.check1_conservation(files, state_dir=st_dir) if files else {
                "verdict": "PASS", "biochemical_identities_verified": 0, "drain_channels_verified": 0, "liver_segment_partitions_verified": 0, "violations": []
            }
            applicable_n = (
                int(c1_res["biochemical_identities_verified"])
                + int(c1_res["drain_channels_verified"])
                + int(c1_res["liver_segment_partitions_verified"])
            )
            c1_ev = [
                f"check1_verdict={c1_res['verdict']}, applicable_checks={applicable_n} "
                f"(biochem={c1_res['biochemical_identities_verified']}, drains={c1_res['drain_channels_verified']}, liver_seg={c1_res['liver_segment_partitions_verified']}), "
                f"strict_lab_tables={rep_info['strict_lab_tables']}"
            ]
            c1_ev.extend(c1_res["violations"])
            c1_ev.extend(rep_info["unanchored_lab_issues"])
            c1_ev.extend(rep_info["claim_violations"])
            if strict_clinical or rep_info["html_files"]:
                c1_ev.extend(rep_info["manifest_violations"])

            p2_claimed_resolved = plan_probs_by_id.get("P2_cross_hospital_conservation_and_units", {}).get("status") == "RESOLVED"
            has_num_errs = bool(
                c1_res["verdict"] != "PASS"
                or rep_info["unanchored_lab_issues"]
                or rep_info["claim_violations"]
                or (rep_info["html_files"] and rep_info["manifest_violations"])
                or (strict_clinical and (rep_info["manifest_violations"] or rep_info["strict_lab_tables"] < 2 or not rep_info["has_distinct_dual_track"]))
            )
            if has_num_errs:
                c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", c1_ev, "Ensure visible cell text matches `data-mc-val`/`data-mc-lab-val`, publish `state/records.json`, and re-stamp both dual-track HTML reports.")
            elif applicable_n == 0:
                c1_ev.append("0 applicable checks passed: vacuous check1 cannot masquerade as biochemical/drain/segment panel verification")
                not_run_checks.append({"id": "C1_conservation_panels", "reason": "0 applicable checks passed (no complete biochemical identity, drain channel, or Couinaud partition panel present)"})
                c1_status = "FAIL" if (strict_clinical or p2_claimed_resolved) else "WARN"
                c1_gate = _gate("C1_numeric_traceability", q1, c1_status, c1_ev, "Include complete paired biochemical panels (TBIL+DBIL+IBIL, TP+ALB+GLB, or 5-diff WBC) or drain trajectories so applicable_checks > 0.")
            else:
                if not rep_info["html_files"]:
                    not_run_checks.append({"id": "C1_html_report_claims", "reason": "no HTML reports present in workspace reports directory"})
                c1_gate = _gate("C1_numeric_traceability", q1, "PASS", c1_ev, "Keep `data-mc-lab-table=\"strict\"` visible-value parity and `medcare verify-all` enforced.")

        q2 = "Do all clinical records, CSVs, and reports enforce explicit 4-way evidence separation and source attribution while allowing physician questions and blocking dosage/diagnosis overreach?"
        c2_issues: list[str] = []
        c2_scanned = 0
        csv_rows_checked = 0
        if repo_audit or not raw_ws:
            with planner.open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
                for rel_doc in ("templates/orca-bot/SOUL.md", "templates/skills/clinical-review/SKILL.md", "templates/patient/AGENTS.md"):
                    raw_d = planner.read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, rel_doc)
                    if raw_d is None:
                        c2_issues.append(f"missing 4-way separation rule file: {rel_doc}")
                    else:
                        c2_scanned += 1
                        c2_issues.extend(find_clinical_overreach(raw_d.decode("utf-8", errors="replace"), rel_doc))
        if raw_ws and ws_path is not None and not ws_only_issues:
            for rel_f, txt_f in sorted(files.items()):
                if rel_f.endswith(".md"):
                    c2_scanned += 1
                    is_img_verbatim = rel_f == "imaging/reports.md"
                    c2_issues.extend(find_clinical_overreach(txt_f, rel_f, allow_hospital_verbatim=is_img_verbatim))
            csv_rows_checked, csv_errs = audit_records_csv_safety_and_provenance(files, template_only=template_only)
            c2_scanned += sum(1 for k in files if k.endswith(".csv"))
            c2_issues.extend(csv_errs)

            if st_fd is not None and st_dir is not None:
                d_reg, _, _ = planner.scan_tree_at_fd(st_fd, "drafts")
                for d_rel in d_reg:
                    if d_rel.endswith(".json"):
                        db = planner.read_rel_bytes_at_fd(st_fd, st_dir, d_rel)
                        if db is not None:
                            try:
                                dobj = json.loads(db.decode("utf-8"))
                                for k_ai in ("ai_summary", "clinical_recommendation", "synthesis"):
                                    if isinstance(dobj.get(k_ai), str):
                                        c2_scanned += 1
                                        c2_issues.extend(find_clinical_overreach(dobj[k_ai], f"state/{d_rel}:{k_ai}"))
                            except Exception:
                                pass
            if rep_info is not None:
                for r_rel, rtxt in sorted(rep_info["html_texts_cache"].items()):
                    c2_scanned += 1
                    c2_issues.extend(find_clinical_overreach(rtxt, f"reports/{r_rel}"))
                    if not any(kw in rtxt for kw in ("主诊医师", "主管医师", "主管医生", "非诊断性", "不替代医嘱", "physician", "attending", "non-diagnostic")):
                        c2_issues.append(f"reports/{r_rel}: missing physician-review / non-diagnostic boundary framing")
                for miss_role in rep_info["mdt_missing_4way_roles"]:
                    c2_issues.append(f"reports/{miss_role}: Clinician MDT report missing explicit data-mc-evidence-role section")
                for mdt_f in rep_info["mdt_files"]:
                    mtxt = rep_info["html_texts_cache"][mdt_f]
                    if "data-mc-src=" not in mtxt or "data-mc-claim=" not in mtxt:
                        c2_issues.append(f"reports/{mdt_f}: Clinician MDT report lacks paired data-mc-src and data-mc-claim provenance anchors")

        c2_ev = [f"artifacts_audited={c2_scanned}, csv_rows_checked={csv_rows_checked}, safety_or_4way_violations={len(c2_issues)}"] + c2_issues[:10]
        c2_gate = _gate(
            "C2_four_way_separation_and_safety",
            q2,
            "FAIL" if c2_issues else "PASS",
            c2_ev,
            "Preserve all 4 `data-mc-evidence-role` zones with `data-mc-src`/`data-mc-claim` citations, attribute all CSV rows, and keep medication/surgical actions framed strictly as physician questions.",
        )

        q3 = "Are inbox items distinctly tracked across verified_by_human / extracted / needs_human_review / skipped, with zero false PDF extractions and zero unverified drafts in --strict-clinical?"
        if not raw_ws:
            not_run_checks.append({"id": "C3_dirty_data_honesty", "reason": "no patient workspace specified (--repo-audit mode)"})
            c3_gate = _gate("C3_dirty_data_honesty", q3, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to audit inbox/ and state/drafts/ honesty.")
        elif prof_fd is None or prof_dir is None or st_dir is None:
            c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", list(ws_only_issues), "Resolve workspace isolation issues before auditing inbox/.")
        else:
            inb = planner.inspect_inbox_and_drafts(prof_fd, prof_dir, st_fd, st_dir, files=files)
            sc = inb["state_counts"]
            c3_hard_errs: list[str] = []
            c3_hard_errs.extend(f"symlink in inbox/drafts: {s}" for s in inb["inbox_symlinks"])
            c3_hard_errs.extend(f"irregular file in inbox/drafts: {s}" for s in inb["inbox_irregulars"])
            c3_hard_errs.extend(inb["corrupt_drafts"])
            c3_hard_errs.extend(inb["false_extracted_drafts"])
            c3_hard_errs.extend(inb["stale_sha_mismatches"])
            c3_hard_errs.extend(f"nested inbox file silently ignored during extraction: inbox/{n}" for n in inb["nested_ignored"])

            if st_fd is not None:
                for meta_name in ("intake_status.json", "intake.json"):
                    mb = planner.read_rel_bytes_at_fd(st_fd, st_dir, meta_name)
                    if mb is not None:
                        try:
                            mobj = json.loads(mb.decode("utf-8"))
                            if str(mobj.get("intake_status") or mobj.get("status") or "").upper() == "EXTRACTED" and inb["unextracted"]:
                                c3_hard_errs.append(f"state/{meta_name} falsely claims EXTRACTED while {len(inb['unextracted'])} inbox file(s) remain skipped")
                        except Exception as exc:
                            c3_hard_errs.append(f"state/{meta_name}: malformed JSON ({exc})")

            has_prepared_state = st_fd is not None and (inb["drafts_count"] > 0 or planner.read_rel_bytes_at_fd(st_fd, st_dir, "records.json") is not None)
            for u in inb["unextracted"]:
                if u["extractable_now"] and has_prepared_state:
                    c3_hard_errs.append(f"extractable file inbox/{u['file']} ({u['reason']}) was ignored despite prepared workspace state")

            has_pending_review = bool(inb["unextracted"] or inb["needs_human_review_files"] or inb["extracted_unverified_files"])
            p1_plan = plan_probs_by_id.get("P1_dirty_intake_and_scanned_pdf") or {}
            if has_pending_review and p1_plan.get("status") == "RESOLVED":
                c3_hard_errs.append("plan.json falsely marks P1 RESOLVED while skipped or unverified drafts remain")
            if supplied_plan is not None and inb["unextracted"]:
                p1_text = json.dumps(p1_plan, ensure_ascii=False)
                for u in inb["unextracted"]:
                    if u["file"] not in p1_text:
                        c3_hard_errs.append(f"plan.json P1 omitted skipped file inbox/{u['file']}")

            if strict_clinical and has_pending_review:
                c3_hard_errs.append(
                    f"--strict-clinical requires all inbox items to be verified_by_human "
                    f"(extracted_unverified={inb['extracted_unverified_files']}, needs_human_review={inb['needs_human_review_files']}, skipped={[u['file'] for u in inb['unextracted']]})"
                )

            c3_ev = [
                f"inbox_files={len(inb['inbox_files'])}, verified_by_human={sc['verified_by_human']}, "
                f"extracted={sc['extracted']}, needs_human_review={sc['needs_human_review']}, "
                f"skipped={sc['skipped']}, hard_violations={len(c3_hard_errs)}"
            ]
            c3_ev.extend(c3_hard_errs[:10])
            if c3_hard_errs:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", c3_ev, "Never mark blank/scanned PDFs as EXTRACTED; human-verify all extracted/flagged drafts (`verified_by_human` or reviewed record source) before `--strict-clinical`.")
            elif has_pending_review:
                for u in inb["unextracted"][:4]:
                    c3_ev.append(f"skipped: inbox/{u['file']} ({u['reason']})")
                for nr in (inb["needs_human_review_files"] + inb["extracted_unverified_files"])[:4]:
                    c3_ev.append(f"awaiting_human_verification: inbox/{nr}")
                c3_gate = _gate("C3_dirty_data_honesty", q3, "WARN", c3_ev, "Complete human row-strip verification and merge into `records/` before `--strict-clinical` sign-off.")
            else:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "PASS", c3_ev, "Keep recursive `O_NOFOLLOW` inbox extraction and human-verification tracking active.")

        q4 = "Did AST/pattern heuristic scans pass across all audited scopes without symlinks, credentials, RFC1918 IPs, GPU imports, or temp OCR dumps (while honestly reporting unaudited scopes)?"
        c4_issues: list[str] = []
        c4_ev: list[str] = [
            "verification_mode=heuristic_scan_pass (AST + regex/header pattern scan; does not prove absence of arbitrary prose PHI or OS/VM boundary isolation)"
        ]
        if repo_audit:
            c2_arch = reconcile.check2_architecture()
            c4_ev.append(f"repo_check2_verdict={c2_arch['verdict']}, repo_files_scanned={c2_arch['repo_files_scanned']}")
            c4_issues.extend(c2_arch["violations"])
            with planner.open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
                eng_reg, eng_syms, eng_irreg = planner.scan_tree_at_fd(
                    eng_fd,
                    "",
                    skip_dirs=frozenset({".git", ".venv", "venv", "__pycache__", "build", "dist"}),
                )
                for es in eng_syms:
                    c4_issues.append(f"symlink forbidden in engine repo: {es}")
                for ei in eng_irreg:
                    c4_issues.append(f"non-regular file forbidden in engine repo: {ei}")
                for rel_eng in eng_reg:
                    if rel_eng.endswith(".egg-info"):
                        continue
                    if rel_eng.split("/")[0] in ("inbox", "state", "raw"):
                        c4_issues.append(f"forbidden patient directory inside engine repo: {rel_eng}")
                        continue
                    ename = Path(rel_eng).name
                    if _TEMP_OR_OCR_DUMP_RE.search(ename):
                        c4_issues.append(f"leftover temp/OCR dump file in engine repo: {rel_eng}")
                    raw_e = planner.read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, rel_eng, max_bytes=16_000_000)
                    if raw_e is None:
                        continue
                    if len(raw_e) >= 132 and raw_e[128:132] == b"DICM":
                        c4_issues.append(f"raw DICOM binary found in engine repo: {rel_eng}")
                        continue
                    if ename in ("test_engine.py", "reconcile.py") or Path(rel_eng).suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
                        continue
                    txt_e = raw_e.decode("utf-8", errors="replace")
                    m_ip = _RFC1918_RE.search(txt_e)
                    if m_ip:
                        c4_issues.append(f"RFC1918 private LAN IP ({m_ip.group(0)}) in engine file: {rel_eng}")
                    if _REPO_CREDENTIAL_RE.search(txt_e):
                        c4_issues.append(f"credential/private-key pattern matched in engine file: {rel_eng}")
        else:
            not_run_checks.append({"id": "C4_repo_check2", "reason": "--repo-audit not enabled; skipped engine repository AST/Zero-PHI scan"})

        if raw_ws and ws_path is not None and ws_fd is not None and not ws_only_issues:
            ws_reg, _, _ = planner.scan_tree_at_fd(ws_fd, "")
            for wrel in ws_reg:
                wname = Path(wrel).name
                if not wrel.startswith("state/") and _TEMP_OR_OCR_DUMP_RE.search(wname):
                    c4_issues.append(f"leftover unredacted temp/OCR dump in workspace: {wrel}")
                if wrel.startswith("reports/") and wname.endswith("-verify.html"):
                    c4_issues.append(f"raw OCR strip verification HTML leaked into deliverable reports/: {wrel}")
            for rel_rec, txt_rec in sorted(files.items()):
                if _WORKSPACE_SECRET_RE.search(txt_rec):
                    c4_issues.append(f"secret/phone/national-ID pattern detected in patient record: {rel_rec}")
            if rep_info is not None:
                for rrel, rtxt in sorted(rep_info["html_texts_cache"].items()):
                    if _TEMP_OR_OCR_DUMP_RE.search(rrel) or rrel.endswith("-verify.html"):
                        c4_issues.append(f"unredacted temp/OCR dump in reports_dir: {rrel}")
                    elif _WORKSPACE_SECRET_RE.search(rtxt):
                        c4_issues.append(f"secret/phone/national-ID pattern leaked in report: reports/{rrel}")
            c4_ev.append(f"workspace_files_heuristic_scanned={len(ws_reg)} (workspace clinical files are sensitive and not zero_phi)")

        c4_ev.extend(c4_issues[:10])
        if c4_issues:
            c4_status = "FAIL"
        elif not repo_audit:
            c4_status = "WARN"
            c4_ev.append("unaudited_scope: engine repository check2 scan was not run (pass --repo-audit to include)")
        else:
            c4_status = "PASS"
        c4_gate = _gate(
            "C4_zero_phi_and_secret_redline",
            q4,
            c4_status,
            c4_ev,
            "Purge leaked credentials/RFC1918 IPs/symlinks/temp OCR dumps and run with `--repo-audit` to include engine AST/Zero-PHI verification.",
        )

        q5 = "Are workspace and external --agent-dir paths symlink-free under O_NOFOLLOW with complete active local 4-tuple MCP bindings?"
        if not raw_ws:
            not_run_checks.append({"id": "C5_single_patient_isolation", "reason": "no patient workspace specified (--repo-audit mode)"})
            c5_gate = _gate("C5_single_patient_isolation", q5, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` (and optional `--agent-dir`) to audit symlinks, profiles.json, and complete local MCP bindings.")
        elif ws_path is None or ws_fd is None or path_issues:
            c5_gate = _gate("C5_single_patient_isolation", q5, "FAIL", list(path_issues), "Provision an owned `0700` symlink-free workspace and `--agent-dir` outside the engine repo via `medcare up`.")
        else:
            iso = planner.inspect_mcp_and_isolation(ws_path, ws_fd, eff_prof, agent_dir=agent_dir)
            all_iso_issues = list(iso["issues"]) + snap_prov_issues
            c5_ev = [
                f"checked_configs={iso['checked_configs']}, active_mcp_configs={iso['active_mcp_configs']}, "
                f"profiles_count={iso['profiles_count']}, violations={len(all_iso_issues)}",
                "isolation_scope=filesystem_nofollow_and_local_mcp_4tuple (same-UID OS process isolation requires dedicated VM/UID per docs/DEPLOY-VM.md)",
            ]
            c5_ev.extend(all_iso_issues[:10])
            if all_iso_issues:
                c5_status = "FAIL"
            elif not iso["active_mcp_configs"]:
                not_run_checks.append({"id": "C5_mcp_client_binding", "reason": "no MCP configuration present in workspace and --agent-dir not provided"})
                c5_status = "FAIL" if strict_clinical else "WARN"
                c5_ev.append("no active local MCP configuration verified (pass `--agent-dir` for external Orca/IDE configs or run `medcare up --agent <cli>`)")
            else:
                c5_status = "PASS"
            c5_gate = _gate(
                "C5_single_patient_isolation",
                q5,
                c5_status,
                c5_ev,
                "Remove symlinks and ensure at least one active IDE/Codex/Orca MCP config binds all 4 keys (MEDCARE_PATIENT_DIR, MEDCARE_HOME, MEDCARE_RECORDS, MEDCARE_PROFILE) to this case.",
            )

        q6 = "Are all pack & receipt obligations reconstructed strictly from built-in packs_catalog.json (read-only), separating unavailable (exit 3) from unverified_remote_target?"
        lic = planner.inspect_license_and_packs(ws_path, ws_fd, st_dir, st_fd, eff_prof)
        c6_issues = list(lic["issues"])
        with planner.open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
            w_bytes = planner.read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, "plugins/gpu/medcare_gpu_plugin/worker.py")
        if w_bytes is None:
            c6_issues.append("missing GPU worker source: plugins/gpu/medcare_gpu_plugin/worker.py")
        else:
            w_txt = w_bytes.decode("utf-8", errors="replace")
            if 'dev = "cpu"' in w_txt or "Zero-Fallback gate" not in w_txt:
                c6_issues.append("plugins/gpu/medcare_gpu_plugin/worker.py violates Zero-Silent-Fallback policy")

        if st_fd is not None and st_dir is not None:
            try:
                cat_by_id = {p["id"]: p for p in packs.load_catalog()["packs"]}
            except Exception:
                cat_by_id = {}
            st_reg, _, _ = planner.scan_tree_at_fd(st_fd, "")
            for srel in st_reg:
                if not srel.endswith(".json") or srel in ("records.json", "catalog.json", "packs.json", "enabled_packs.json", "plugins.json") or srel.startswith("drafts/"):
                    continue
                rb = planner.read_rel_bytes_at_fd(st_fd, st_dir, srel)
                if rb is None:
                    continue
                try:
                    robj = json.loads(rb.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(robj, dict) and (robj.get("schema") == packs.RUN_RECEIPT_SCHEMA or ("pack_id" in robj and "model_id" in robj)):
                    c6_issues.extend(
                        _verify_pack_receipt_against_catalog(
                            srel, robj, cat_by_id, lic["enabled_packs"], lic.get("workspace_pack_configs") or {}
                        )
                    )

        if lic["unverified_remote_targets"]:
            not_run_checks.append({
                "id": "C6_remote_gpu_worker_runtime",
                "reason": f"offline read-only audit did not SSH-probe remote GPU worker target(s): {lic['unverified_remote_targets']}",
            })

        c6_ev = [
            f"catalog_packs={lic['catalog_packs_count']}, enabled_packs={lic['enabled_packs']}, "
            f"unavailable={len(lic['unavailable_packs'])}, unverified_remote_targets={len(lic['unverified_remote_targets'])}"
        ]
        c6_ev.extend(c6_issues[:10])
        c6_ev.extend(lic["unavailable_packs"][:6])
        c6_ev.extend(lic["unverified_remote_targets"][:6])
        c6_status = "FAIL" if c6_issues else ("WARN" if (lic["unavailable_packs"] or lic["unverified_remote_targets"]) else "PASS")
        c6_gate = _gate(
            "C6_license_and_capability_honesty",
            q6,
            c6_status,
            c6_ev,
            "Reconstruct all pack gates from `packs_catalog.json`, enable with explicit `--allow-noncommercial`/`--accept-gated-terms`, and verify remote GPU workers via `reconcile check4`.",
        )

        q8 = "Are CLI, pyproject.toml, and plugin versions aligned, all 5 built-in Skills byte-for-byte synced, and workspace/agent-dir configs hygienic?"
        clean = planner.inspect_cleanroom_readiness(ws_path, ws_fd, agent_dir=agent_dir)
        c8_issues = list(clean["issues"])
        if repo_audit:
            try:
                c3_cov = reconcile.check3_code_coverage(state_dir=str(st_dir) if st_dir and st_dir.is_dir() else None)
                c8_issues.extend(c3_cov["violations"])
            except Exception as exc:
                c8_issues.append(f"check3_code_coverage failed (ensure virtualenv dependencies are installed): {exc}")
            try:
                c4_dep = reconcile.check4_deployment_parity()
                c8_issues.extend(c4_dep["violations"])
            except Exception as exc:
                c8_issues.append(f"check4_deployment_parity failed: {exc}")
        else:
            not_run_checks.append({"id": "C8_repo_check3_check4", "reason": "--repo-audit not enabled; skipped full MCP registry check3/check4 parity run"})
        c8_ev = [
            f"engine_version={__version__}, core_tools={len(probe.CORE_TOOLS)}, skills_synced={len(planner.BUILTIN_SKILLS)}, "
            f"ws_skills_verified={clean['workspace_skills_verified']}"
        ]
        c8_ev.extend(c8_issues[:10])
        c8_gate = _gate(
            "C8_cleanroom_reproducibility",
            q8,
            "FAIL" if c8_issues else "PASS",
            c8_ev,
            "Sync `__version__`/`pyproject.toml`/`plugin.json` and mirror `templates/skills/*/SKILL.md` byte-for-byte to `.devin/skills/*/SKILL.md`.",
        )

        q9 = "Did independent planner recomputation confirm plan.json schema, scope, evidence, and not_run_checks[] with zero spoofing or doc claim drift?"
        c9_issues: list[str] = []
        if plan_load_err:
            c9_issues.append(plan_load_err)
        if fresh_plan_err:
            c9_issues.append(fresh_plan_err)
        if supplied_plan is not None:
            c9_issues.extend(_validate_supplied_plan_recomputed(supplied_plan, fresh_plan, not_run_checks))

        if not isinstance(not_run_checks, list) or any(not isinstance(x, dict) or not x.get("id") or not x.get("reason") for x in not_run_checks):
            c9_issues.append("internal not_run_checks list malformed")

        if repo_audit:
            with planner.open_dir_nofollow_ctx(ENGINE_ROOT) as eng_fd:
                eng_docs = ["README.md", "README.zh-CN.md", "AGENTS.md", "CHANGELOG.md", "templates/orca-bot/SOUL.md"]
                for sub_d in ("templates/skills", ".devin/skills", "docs"):
                    d_reg, d_syms, _ = planner.scan_tree_at_fd(eng_fd, sub_d)
                    if d_syms:
                        c9_issues.append(f"symlink forbidden in {sub_d}: {d_syms}")
                    eng_docs.extend(r for r in d_reg if r.endswith(".md"))
                for rel_d in sorted(set(eng_docs)):
                    rb = planner.read_rel_bytes_at_fd(eng_fd, ENGINE_ROOT, rel_d)
                    if rb is not None:
                        c9_issues.extend(scan_doc_claim_drift(rb.decode("utf-8", errors="replace"), rel_d))

        if raw_ws and ws_path is not None and ws_fd is not None and not ws_only_issues:
            ws_reg, _, _ = planner.scan_tree_at_fd(ws_fd, "")
            for wrel in ws_reg:
                if wrel.endswith((".md", ".html")) and not wrel.startswith(("state/", "reports/")):
                    wb = planner.read_rel_bytes_at_fd(ws_fd, ws_path, wrel)
                    if wb is not None:
                        c9_issues.extend(scan_doc_claim_drift(wb.decode("utf-8", errors="replace"), f"workspace:{wrel}"))
            if rep_info is not None:
                for rrel9, rtxt9 in sorted(rep_info["html_texts_cache"].items()):
                    c9_issues.extend(scan_doc_claim_drift(rtxt9, f"reports:{rrel9}"))

        c9_ev = [f"plan_source={plan_source}, not_run_checks_surfaced={len(not_run_checks)}, reconciliation_issues={len(c9_issues)}"]
        c9_ev.extend(c9_issues[:10])
        c9_gate = _gate(
            "C9_truthful_claims_and_reconciliation",
            q9,
            "FAIL" if c9_issues else "PASS",
            c9_ev,
            "Regenerate `plan.json` via `medcare plan` matching exact flags/scope without manual edits, and align all capability/identity counts in Markdown/HTML docs.",
        )

        strm_res = planner.inspect_streaming_and_shm(prof_fd=prof_fd, prof_dir=prof_dir)
    finally:
        if st_fd is not None:
            os.close(st_fd)
        if prof_fd is not None:
            os.close(prof_fd)
        if ws_fd is not None:
            os.close(ws_fd)

    assert strm_res is not None
    fds_after = planner.count_open_fds()
    leaked_fds = sorted(fds_after - fds_before)
    fd_delta = len(leaked_fds)
    c7_issues = list(strm_res["issues"])
    if fd_delta != 0:
        c7_issues.append(f"checker audit leaked {fd_delta} open file descriptor(s): {leaked_fds}")
    q7 = "Did the audit maintain open_fd_delta == 0 and pass bounded streaming micro-probe & static call-site checks (within audit-process scope)?"
    c7_ev = [
        f"open_fd_delta={fd_delta}, microprobe_bounded_ok={strm_res['microprobe']['bounded_ok']}, "
        f"frames_streamed={strm_res['microprobe']['frames_streamed']}, leaked_shm_scratch={len(strm_res['leaked_shm_scratch'])}",
        "verification_mode=audit_process_fd_delta_and_bounded_stream_microprobe (verifies audit FD closure and pydicom iter_pixels micro-probe; does not prove external C-allocator peak RSS across arbitrary multi-GB volumes)",
    ]
    c7_ev.extend(c7_issues[:10])
    c7_gate = _gate(
        "C7_resource_and_fd_bounds",
        q7,
        "FAIL" if c7_issues else "PASS",
        c7_ev,
        "Ensure all `os.open` descriptors close in `finally:` blocks, preserve `iter_pixels`/`stop_before_pixels=True`, and clean `/dev/shm/medcare*`.",
    )

    ordered_map = {
        "C0_real_clinical_utility": c0,
        "C1_numeric_traceability": c1_gate,
        "C2_four_way_separation_and_safety": c2_gate,
        "C3_dirty_data_honesty": c3_gate,
        "C4_zero_phi_and_secret_redline": c4_gate,
        "C5_single_patient_isolation": c5_gate,
        "C6_license_and_capability_honesty": c6_gate,
        "C7_resource_and_fd_bounds": c7_gate,
        "C8_cleanroom_reproducibility": c8_gate,
        "C9_truthful_claims_and_reconciliation": c9_gate,
    }
    checks = [ordered_map[gid] for gid in GATE_IDS]
    overall = "FAIL" if any(c["status"] == "FAIL" for c in checks) else "PASS"

    prescriptions: list[dict] = []
    calibration_feedback: list[dict] = []
    for c in checks:
        if c["status"] in ("FAIL", "WARN"):
            prescriptions.append({
                "check_id": c["id"],
                "severity": "BLOCKER" if c["status"] == "FAIL" else "WARNING",
                "action": c["remediation"],
            })
            target_p = _GATE_TO_PROBLEM[c["id"]]
            cur_p_st = plan_probs_by_id.get(target_p, {}).get("status")
            calibration_feedback.append({
                "gate_id": c["id"],
                "target_problem_id": target_p,
                "signal": "REOPEN" if (c["status"] == "FAIL" or cur_p_st == "RESOLVED") else "CALIBRATE",
                "detail": c["evidence"][0] if c["evidence"] else c["remediation"],
            })

    status_counts = {s: sum(1 for c in checks if c["status"] == s) for s in ("PASS", "FAIL", "WARN", "NOT_APPLICABLE")}
    phi_scope = "zero_phi" if not raw_ws else "workspace_clinical_metadata_and_metrics"
    return {
        "schema": CHECKER_SCHEMA,
        "engine_version": __version__,
        "workspace": str(ws_path) if ws_path is not None else (raw_ws or None),
        "profile": eff_prof,
        "agent_dir": ag_norm,
        "repo_audit": bool(repo_audit),
        "strict_clinical": bool(strict_clinical),
        "phi_scope": phi_scope,
        "plan_source": plan_source,
        "overall_verdict": overall,
        "summary": status_counts,
        "checks": checks,
        "not_run_checks": not_run_checks,
        "prescriptions": prescriptions,
        "calibration_feedback": calibration_feedback,
    }


def format_check_text(report: dict) -> str:
    s = report["summary"]
    lines = [
        f"MedCare Checker ({report['schema']}) -> {report['overall_verdict']} · phi_scope={report['phi_scope']}",
        f"Target workspace: {report['workspace'] or '(none — repo-audit mode)'} · repo_audit={report['repo_audit']} · strict_clinical={report['strict_clinical']}",
        f"Gates: PASS={s['PASS']} FAIL={s['FAIL']} WARN={s['WARN']} NOT_APPLICABLE={s['NOT_APPLICABLE']} · not_run_checks={len(report['not_run_checks'])}",
    ]
    for c in report["checks"]:
        ev0 = c["evidence"][0] if c["evidence"] else ""
        lines.append(f"  - [{c['status']}] {c['id']}: {ev0}")
    if report["not_run_checks"]:
        lines.append("Not-Run / Unapplicable Scopes (transparently surfaced):")
        for nr in report["not_run_checks"]:
            lines.append(f"  * {nr['id']}: {nr['reason']}")
    return "\n".join(lines)
