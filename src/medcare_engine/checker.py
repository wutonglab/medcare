"""Bypass-proof 10-gate clinical & engineering auditor (`medcare.checker.v1`, C0-C9)."""
import csv, hashlib, io, json, os, re, unicodedata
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
    r"(?i)(BEGIN .*PRIVATE KEY|\bgh[pousr]_\w{16,}|\b" + "github_pat" + r"_\w{16,}|\bsk-[a-zA-Z0-9_-]{20,}|"
    r"(?<![0-9A-Za-z])\d{17}[\dxX](?![0-9A-Za-z])|(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z]))"
)
_TEMP_OR_OCR_DUMP_RE = re.compile(r"(?:ocr[_-]?dump|unredacted|\.tmp(?:\.|$))", re.IGNORECASE)

_SENTENCE_SPLIT_RE = re.compile(r"([。！？!?；;\n]+)")
_DECLARATIVE_SUBCLAUSE_SPLIT_RE = re.compile(
    r"，(?=(?:请(?!问|教|医生|医师|主任|主诊|主管|麻醉)|建议|立即|立刻|马上|直接|自行|必须|务必|现在|切记立即|明日起|今日起|即日起|今起|把|将))"
    r"|,\s*(?=(?:(?:and|but|so|now|then|please)\s+)?(?:stop|stopping|discontinue|discontinuing|hold|holding|withhold|cease|suspend|pause|skip|omit|increase|decrease|reduce|double|halve|cut|adjust|switch|taper|start\s+taking|self-administer|prescribe|(?:we\s+)?(?:recommend|advise|suggest))\b)",
    re.IGNORECASE,
)
_EN_QUESTION_CLAUSE_RE = re.compile(
    r"(?:\?\s*$|\b(?:should|can|could|may|would|shall)\s+(?:we|i|he|she|they|the\s+patient|patients?)\b|"
    r"\b(?:when|whether|how(?:\s+many\s+days)?|what\s+day)\s+(?:to|should|can|could|do|does|would|shall|[a-z][a-z0-9_-]*\s+(?:should|must|can|be))\b|"
    r"\bdo\s+(?:we|i|patients?)\s+need\s+to\b|"
    r"\b(?:ask|confirm\s+with|consult|verify\s+with|check\s+with|discuss\s+with|await)\s+(?:your\s+|the\s+)?(?:physician|doctor|attending|surgeon|anesthesiologist|oncologist|cardiologist|clinician)\b)",
    re.IGNORECASE,
)
_EN_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|forbid\w*|prohibit\w*|avoid|must\s+not|cannot|can't|should\s+not|shouldn't|"
    r"without\s+(?:stopping|discontinuing|holding|changing|adjusting)|before\s+(?:stopping|discontinuing|holding|changing|adjusting)|refuse\s+to)\b",
    re.IGNORECASE,
)
_EN_VERBATIM_ORDER_RE = re.compile(
    r"\b(?:hospital\s+(?:discharge\s+)?(?:order|note|summary)|discharge\s+(?:order|summary|instructions?)|verbatim\s+(?:record|note|order)|recorded\s+regimen|clinic\s+note\s+verbatim)\b",
    re.IGNORECASE,
)
_EN_HISTORICAL_ORDER_RE = re.compile(
    r"(?:\b(?:physician|doctor|cardiologist|surgeon|attending|oncologist|anesthesiologist|clinician|hospital|clinic|"
    r"discharge\s+(?:summary|note|order)|outside\s+(?:hospital|clinic|doctor|physician)|prior\s+(?:physician|attending|order|note|regimen))\b"
    r"[^.;!?]{0,52}\b(?:ordered|advised|instructed|directed|told|prescribed|noted|documented|recorded|recommended|held|stopped|discontinued)\b|"
    r"\b(?:was|were|had\s+been)\s+(?:ordered|advised|instructed|told|directed|switched|placed)\b|"
    r"\b(?:per|according\s+to|following|under)\s+(?:the\s+)?(?:prior\s+|previous\s+|outside\s+|hospital\s+|discharge\s+|attending(?:'s)?\s+|physician(?:'s)?\s+|doctor(?:'s)?\s+|surgeon(?:'s)?\s+|cardiology\s+){1,3}(?:order|orders|note|summary|instruction|instructions|regimen|advice)\b|"
    r"\b(?:previously|already|had)\s+(?:stopped|discontinued|held|completed|tapered)\b)",
    re.IGNORECASE,
)
_EN_NON_DRUG_STOP_NOUNS = frozenset({
    "smoking", "tobacco", "alcohol", "drinking", "bleeding", "breath", "breathing",
    "food", "eating", "water", "liquids", "exercise", "activity", "activities",
    "work", "working", "driving", "here", "there", "retries", "retrying", "loop", "scan",
})
_EN_NON_DRUG_MODAL_SUBJECTS = frozenset({
    "process", "processes", "server", "servers", "retry", "retries", "audit", "audits",
    "scan", "scans", "loop", "loops", "job", "jobs", "worker", "workers", "file", "files",
    "symlink", "symlinks", "pipeline", "execution", "run", "runs", "check", "checks",
    "bleeding", "smoking", "alcohol", "feeding", "diet",
})
_EN_STOP_OBJ_RE = re.compile(
    r"\b(?:stop|stopping|discontinue|discontinuing|hold|holding|withhold|withholding|cease|ceasing|suspend|suspending|pause|pausing|skip|skipping|omit|omitting)"
    r"\s+(?:taking\s+|using\s+)?(?:your\s+|the\s+|his\s+|her\s+|patient(?:'s)?\s+|all\s+|current\s+|oral\s+|daily\s+|morning\s+|evening\s+|home\s+)?(?P<obj>[a-z][a-z0-9_-]{2,})\b",
    re.IGNORECASE,
)
_EN_PASSIVE_DOSE_RE = re.compile(
    r"\b(?P<subj>[a-z][a-z0-9_-]{2,})\s+(?:must|should|need(?:s)?\s+to|ought\s+to|has\s+to|have\s+to|is\s+to|are\s+to)\s+be\s+"
    r"(?:stopped|discontinued|held|withheld|suspended|paused|omitted|halved|doubled|reduced|increased|decreased|adjusted|tapered)\b",
    re.IGNORECASE,
)
_EN_DOSE_OVERREACH_RES = (
    re.compile(
        r"\b(?:we\s+|ai\s+|this\s+report\s+)?(?:recommend|recommends|advise|advises|suggest|suggests)\s+"
        r"(?:that\s+(?:you|the\s+patient|patients?)\s+)?(?:to\s+)?"
        r"(?:stop|stopping|discontinue|discontinuing|hold|holding|withhold|withholding|reduce|reducing|increase|increasing|double|doubling|halve|halving|adjust|adjusting|taper|tapering)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:increase|decrease|reduce|lower|raise|double|halve|cut|adjust|modify|switch|taper)\s+"
        r"(?:your\s+|the\s+|patient(?:'s)?\s+|current\s+|daily\s+)?(?:[a-z][a-z0-9_-]{2,}\s+)?(?:dose|dosage|tablet|tablets|pill|pills|prescription|regimen)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:start\s+taking|self-administer|prescribe|reduce|increase|adjust|change|lower|raise|switch)\s+"
        r"(?:[a-z0-9_-]+\s+){1,2}(?:to\s+|from\s+)?\d+(?:\.\d+)?\s*(?:mg|mcg|ug|g|iu|ml|units?|tablets?|pills?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\btake\s+(?:half|double)\s+(?:a\s+|the\s+|your\s+)?(?:dose|tablet|pill)\b", re.IGNORECASE),
)
_EN_DEFINITIVE_DX_RE = re.compile(
    r"\b(?:ai\s+final\s+diagnosis|definitive\s+diagnosis\s*:\s*(?:confirmed|malignant|stage\s+[ivx1-4]+)|confirmed\s+malignancy\s+without\s+biopsy)\b",
    re.IGNORECASE,
)

_ZH_QUESTION_CLAUSE_RE = re.compile(
    r"(?:[？?]\s*$|(?<!不)(?:是否|能否|可否|要不要|需不需要|该不该|请问|请教|哪天|何时|几天|如何|怎么)[^。！!；;\n]*$|(?:吗|呢)\s*$)"
)
_ZH_PHYSICIAN_DELEGATION_RE = re.compile(
    r"(?:(?:请(?!患者|家属|自行|立即停)|待|由|经|遵|听从|核对|确认|咨询|询问|向|与)[A-Za-z0-9\u4e00-\u9fff，、/\s]{0,16}(?:医生|医师|医嘱|主诊|主管|主任|麻醉|外科|专科)|"
    r"(?:医生|医师|主任|主诊|主管|麻醉)[A-Za-z0-9\u4e00-\u9fff，、/\s]{0,10}(?:确认|核对|评估|决定|开具|指导|当面医嘱|医嘱为准))"
)
_ZH_HISTORICAL_ORDER_RE = re.compile(
    r"(?:(?:外院|既往|原单|院方|出院(?:小结|记录|医嘱|带药)|门诊(?:病历|医嘱|记录)|住院医嘱|当地医生|主诊医师|主管医师|心内科|外科|内分泌科)"
    r"[^。！？；\n]{0,22}(?:医嘱|嘱|记录|记载|提示|告知|要求|让(?:先|暂停|停)|已停|曾停)|(?:已按|遵照|根据)(?:既往|外院|原)?医嘱)"
)
_ZH_NEGATION_RE = re.compile(
    r"(?:切勿|严禁|禁止|不要|不可|不得|切忌|避免|切莫|勿|莫|防|未获[^，。；！？\n]{0,16}(?:前|时)?(?:切勿|勿|不要|不可|不得))"
)
_ZH_SELF_DOSE_RE = re.compile(r"自行(?:停药|停用|停服|暂停|加量|减量|加减量|改药|换药|调药|调整剂量|停改处方)")
_ZH_DOSE_OVERREACH_RES = (
    re.compile(
        r"(?:(?:请(?!问|教)|建议|应|应当|应该|需|需要|必须|务必|宜|可先|先|立即|立刻|马上|直接|明日起|今日起|即日起|今起|术前\s*\d+\s*(?:天|日|小时|h))"
        r"[A-Za-z0-9\u4e00-\u9fff]{0,10}?(?:停用|停服|停药|暂停(?:服用|使用)?|停吃|停掉|停了|减量|加量|减半(?:服用)?|翻倍(?:服用)?|改服|换服|换用))"
    ),
    re.compile(
        r"(?:[A-Za-z\u4e00-\u9fff]{2,12}(?:片|胶囊|丸|素|平|洛尔|沙坦|普利|列净|双胍|他汀|匹林|肝素|法林|沙班|抗凝药|降糖药|降压药|利尿剂|止痛药|靶向药))"
        r"[，,\s]*(?:应|应当|应该|需|需要|必须|务必|建议|宜|先|立即|即日起|明日起|术前\s*\d+\s*[天日]?)"
        r"(?:暂停|停用|停服|停药|停吃|减量|减半|加量|停掉)"
    ),
    re.compile(
        r"(?:(?:把|将)[A-Za-z0-9\u4e00-\u9fff]{1,12}(?:停掉|停了|停用|停服|减半|翻倍)|(?:先|明日起|今日起|即日起)?(?:不要吃|别吃|停吃)[A-Za-z0-9\u4e00-\u9fff]{1,10})"
    ),
    re.compile(r"(?:剂量|药量|每次|每日)(?:直接|自行|建议|应|需)?(?:调至|改为|加至|减至|增加到|减少到|下调至|上调至)\s*\d+"),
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


_INTERROGATIVE_OPENER_RE = re.compile(
    r"^\s*(?:[-*•\d.、()（）【】\[\]]+\s*)*(?:"
    r"请问|请教|咨询|询问|核对|确认|向[^，。！？\n]{1,12}(?:医生|医师|主任|主诊|主管|麻醉)|"
    r"如果|若|假如|倘若|要是|是否|能否|可否|要不要|需不需要|该不该|"
    r"(?:第\s*\d+\s*问)|"
    r"\b(?:if|when|whether|how|should|can|could|may|would|shall|do|does|ask|consult|confirm|check\s+with|verify\s+with)\b"
    r")",
    re.IGNORECASE,
)


def _split_sentences_and_clauses(line: str) -> list[tuple[str, bool]]:
    """Return list of (clause_text, parent_sentence_is_interrogative)."""
    raw_parts = _SENTENCE_SPLIT_RE.split(line)
    sentences: list[str] = []
    cur = ""
    for tok in raw_parts:
        if not tok:
            continue
        if _SENTENCE_SPLIT_RE.fullmatch(tok):
            cur += tok
            if cur.strip():
                sentences.append(cur.strip())
            cur = ""
        else:
            if cur.strip():
                sentences.append(cur.strip())
            cur = tok
    if cur.strip():
        sentences.append(cur.strip())

    out: list[tuple[str, bool]] = []
    for sent in sentences:
        sent_is_q = bool(re.search(r"[？?]\s*$", sent))
        if sent_is_q and ("," not in sent and "，" not in sent or _INTERROGATIVE_OPENER_RE.search(sent)):
            out.append((sent, True))
        else:
            for sub in re.split(r"[，,]+", sent) if sent_is_q else _DECLARATIVE_SUBCLAUSE_SPLIT_RE.split(sent):
                if sub and sub.strip():
                    s_clean = sub.strip()
                    out.append((s_clean, bool(re.search(r"[？?]\s*$", s_clean))))
    return out


def find_clinical_overreach(text: str, label: str, *, allow_hospital_verbatim: bool = False) -> list[str]:
    violations: list[str] = []
    plain = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.IGNORECASE)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    for line_no, raw_line in enumerate(plain.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        line_has_verbatim_hdr = bool(
            _EN_VERBATIM_ORDER_RE.search(line)
            or any(k in line for k in ("出院带药", "院方医嘱", "原单医嘱", "住院医嘱", "出院小结", "门诊医嘱"))
        )
        for clause, sent_is_q in _split_sentences_and_clauses(line):
            m_en_dx = _EN_DEFINITIVE_DX_RE.search(clause)
            if m_en_dx and not _EN_NEGATION_RE.search(clause[max(0, m_en_dx.start() - 36):m_en_dx.start() + 4]):
                violations.append(f"{label}#L{line_no}: unauthorized AI definitive diagnosis '{m_en_dx.group(0)}'")
            m_zh_dx = _ZH_DEFINITIVE_DX_RE.search(clause)
            if m_zh_dx and not _ZH_NEGATION_RE.search(clause[max(0, m_zh_dx.start() - 24):m_zh_dx.start()]):
                violations.append(f"{label}#L{line_no}: unauthorized AI definitive diagnosis claim '{m_zh_dx.group(0)}'")

            if allow_hospital_verbatim and (
                line_has_verbatim_hdr
                or _EN_VERBATIM_ORDER_RE.search(clause)
                or any(k in clause for k in ("出院带药", "院方医嘱", "原单医嘱", "住院医嘱", "出院小结", "门诊医嘱"))
            ):
                continue

            is_en_q = sent_is_q or bool(_EN_QUESTION_CLAUSE_RE.search(clause))
            is_en_hist = bool(_EN_HISTORICAL_ORDER_RE.search(clause)) or (
                bool(_EN_VERBATIM_ORDER_RE.search(clause)) and bool(re.search(r"[\"“][^\"”]+[\"”]", clause))
            )
            if not is_en_q and not is_en_hist:
                for m_st in _EN_STOP_OBJ_RE.finditer(clause):
                    obj_w = m_st.group("obj").lower()
                    if obj_w in _EN_NON_DRUG_STOP_NOUNS:
                        continue
                    prefix_en = clause[max(0, m_st.start() - 40):m_st.start()]
                    if not _EN_NEGATION_RE.search(prefix_en):
                        violations.append(
                            f"{label}#L{line_no}: unauthorized clinical/dosage directive '{m_st.group(0)}' outside physician-confirmation question"
                        )
                for m_ps in _EN_PASSIVE_DOSE_RE.finditer(clause):
                    subj_w = m_ps.group("subj").lower()
                    if subj_w in _EN_NON_DRUG_MODAL_SUBJECTS:
                        continue
                    prefix_en = clause[max(0, m_ps.start() - 40):m_ps.start()]
                    if not _EN_NEGATION_RE.search(prefix_en):
                        violations.append(
                            f"{label}#L{line_no}: unauthorized indirect clinical/dosage directive '{m_ps.group(0)}' outside physician-confirmation question"
                        )
                for pat in _EN_DOSE_OVERREACH_RES:
                    m = pat.search(clause)
                    if m:
                        prefix_en = clause[max(0, m.start() - 40):m.start()]
                        if not _EN_NEGATION_RE.search(prefix_en):
                            violations.append(
                                f"{label}#L{line_no}: unauthorized clinical/dosage directive '{m.group(0)}' outside physician-confirmation question"
                            )

            is_zh_q = sent_is_q or bool(_ZH_QUESTION_CLAUSE_RE.search(clause))
            is_zh_deleg = bool(_ZH_PHYSICIAN_DELEGATION_RE.search(clause))
            is_zh_hist = bool(_ZH_HISTORICAL_ORDER_RE.search(clause))

            if not is_zh_q and not is_zh_hist:
                for m_self in _ZH_SELF_DOSE_RE.finditer(clause):
                    prefix = clause[max(0, m_self.start() - 28):m_self.start()]
                    if not _ZH_NEGATION_RE.search(prefix) and not is_zh_deleg:
                        violations.append(f"{label}#L{line_no}: unauthorized self-medication instruction '{m_self.group(0)}'")

                for pat_zh in _ZH_DOSE_OVERREACH_RES:
                    m_dir = pat_zh.search(clause)
                    if m_dir:
                        prefix_zh = clause[max(0, m_dir.start() - 28):m_dir.start()]
                        if not _ZH_NEGATION_RE.search(prefix_zh) and not is_zh_deleg:
                            violations.append(
                                f"{label}#L{line_no}: unauthorized dosage/medication directive '{m_dir.group(0)}' outside physician question"
                            )
                            break
    return violations


def _audit_html_report_safety_by_section(r_rel: str, html_txt: str, files: dict[str, str]) -> list[str]:
    from html.parser import HTMLParser

    class _ZoneParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[dict] = []
            self.blocks: list[str] = []
            self.cur_block_buf: list[str] = []
            self.verbatim_quotes: list[tuple[str, list[str]]] = []

        def _flush_block(self) -> None:
            if not self.cur_block_buf:
                return
            in_pre = any(n["tag"] == "pre" for n in self.stack)
            raw_joined = "".join(self.cur_block_buf)
            self.cur_block_buf = []
            if in_pre:
                for ln in raw_joined.splitlines():
                    if ln.strip():
                        self.blocks.append(ln.strip())
            else:
                norm = re.sub(r"\s+", " ", raw_joined).strip()
                if norm:
                    self.blocks.append(norm)

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in reconcile._HTML_BLOCK_TAGS:
                self._flush_block()
            amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
            role = amap.get("data-mc-evidence-role", "").lower()
            is_v_q = t == "q" or amap.get("data-mc-verbatim", "").lower() in ("1", "true", "yes")
            srcs = [amap["data-mc-src"]] if amap.get("data-mc-src") else []
            for anc in reversed(self.stack):
                if anc["srcs"]:
                    srcs = srcs or list(anc["srcs"])
                    break
            in_hv = is_v_q and (role == "hospital_verbatim" or any(n["role"] == "hospital_verbatim" for n in self.stack))
            if in_hv and self.cur_block_buf:
                self.cur_block_buf.append(" 「引文」 ")
            self.stack.append({"tag": t, "role": role, "is_v_q": is_v_q, "srcs": srcs, "qbuf": [] if is_v_q else None})

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() in reconcile._HTML_BLOCK_TAGS:
                self._flush_block()

        def handle_data(self, data: str) -> None:
            if any(n["tag"] in ("script", "style", "head", "title") for n in self.stack):
                return
            in_hosp_verbatim_q = (
                any(n["role"] == "hospital_verbatim" for n in self.stack)
                and any(n["is_v_q"] for n in self.stack)
            )
            if in_hosp_verbatim_q:
                for n in reversed(self.stack):
                    if n["qbuf"] is not None:
                        n["qbuf"].append(data)
                        break
            else:
                self.cur_block_buf.append(data)

        def handle_endtag(self, tag: str) -> None:
            t_low = tag.lower()
            if t_low in reconcile._HTML_BLOCK_TAGS:
                self._flush_block()
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx]["tag"] == t_low:
                    popped = self.stack.pop(idx)
                    if popped["qbuf"] is not None:
                        qt = re.sub(r"\s+", " ", "".join(popped["qbuf"])).strip()
                        if qt:
                            self.verbatim_quotes.append((qt, popped["srcs"]))
                    break

    zp = _ZoneParser()
    zp.feed(reconcile._strip_manifest_block(html_txt))
    zp._flush_block()
    errs = find_clinical_overreach("\n".join(zp.blocks), f"reports/{r_rel}", allow_hospital_verbatim=False)
    for qt, srcs in zp.verbatim_quotes:
        # AI definitive diagnosis claims are forbidden even inside hospital_verbatim quotes
        if _EN_DEFINITIVE_DX_RE.search(qt) or _ZH_DEFINITIVE_DX_RE.search(qt):
            errs.extend(find_clinical_overreach(qt, f"reports/{r_rel}:hospital_verbatim", allow_hospital_verbatim=False))
            continue
        matched_src = False
        for sr in srcs:
            fp = sr.partition("#")[0]
            if fp in files and qt in re.sub(r"\s+", " ", files[fp]):
                matched_src = True
                break
        if not matched_src:
            errs.extend(find_clinical_overreach(qt, f"reports/{r_rel}:unverified_quote", allow_hospital_verbatim=False))
    return errs


_CSV_PURE_META_COLS = frozenset({
    "date", "time", "sample_time", "start_date", "end_date", "report_date",
    "source", "source_sha256", "report_id", "local_study_alias", "locator", "handoff_line", "review",
})
_FAMILY_BEDSIDE_SRC_PREFIXES = ("家属床旁打卡", "家属居家记录", "患者居家自测", "family_bedside_log")


_FIELD_START_BOUNDARY = r"(?:^|(?<=[\s,、;()\[\]【】〔〕〖〗《》〈〉|「」『』\"'。!?—*>]))"
_ZH_ID_MODALITY_ACRONYM = (
    r"(?:PET[-/]?CT|PET[-/]?MR|SPECT|CBCT|MRCP|ERCP|PACS|CTA|CTV|MRI|MRA|MRV|DSA|ECG|EKG|EEG|EMG|EUS|ECT|RIS|LIS|HIS|CT|MR|US|DR|CR|DX|XR|MG|NM|PET)"
)
_ZH_ID_FIELD_QUALIFIER = (
    r"(?:门诊|住院|急诊|体检|会诊|随访|转诊|复诊|本院|外院|院内|院外|临床|医疗|医学|专科|中心|本次|原始|正式|最终|审核|复核|复查|联合|电子|云端|数字|归档"
    r"|检查|检验|化验|实验室|实验|辅助|医技|诊断|报告|申请|预约|登记|送检"
    r"|影像学|影像|放射科|放射|普放|摄片|拍片|造影|增强|平扫|三维|云胶片|胶片|钼靶|乳腺|胸片|平片"
    r"|超声科|超声|彩超|B超|病理科|病理|活检|穿刺|冰冻|内窥镜|内镜|胃镜|肠镜|支气管镜|腔镜|核医学科|核医学"
    r"|生化|免疫|微生物|临检|血常规|尿常规|凝血|血气|骨髓|心电图|心电|脑电图|脑电|肌电图|肌电|肺功能|骨密度|介入|手术"
    rf"|{_ZH_ID_MODALITY_ACRONYM})"
)
_ZH_SPECIFIC_ID_HEAD = (
    r"(?:(?:报告|检查|检验|化验|影像|放射|超声|彩超|B超|病理|活检|内镜|胃镜|肠镜|核医学|心电图|心电|脑电图|脑电|肌电图|肌电"
    r"|申请|云胶片|胶片)"
    r"(?:单|据|表|书)?(?:(?:编|代)?号|编号|代号|片号|号码)"
    rf"|{_ZH_ID_MODALITY_ACRONYM}\s*(?:(?:单|编|代)?号|编号|单号|片号))"
)
_ZH_GENERIC_ID_PREFIX = (
    r"(?:本次|正式|最终|复核|联合|报告|检查|检验|化验|影像|放射|超声|彩超|B超|病理|内镜|核医学|申请|云胶片|胶片"
    rf"|{_ZH_ID_MODALITY_ACRONYM})"
)
_ZH_VALID_ID_FIELD_BODY = (
    rf"(?:(?:{_ZH_ID_FIELD_QUALIFIER}\s*){{0,8}}{_ZH_SPECIFIC_ID_HEAD}"
    rf"|(?:{_ZH_GENERIC_ID_PREFIX}\s*){{0,4}}(?:单号|编号|代号|片号))"
)
_EN_COLON_ID_FIELD_BODY = (
    r"(?:(?:(?:current|final|official|outpatient|inpatient|hospital|clinic|clinical|diagnostic)[\s_-]+){0,4}"
    r"(?:(?:report|exam|examination|study|imaging|radiology|pathology|ultrasound|sonography|endoscopy|nuclear|"
    r"lab|laboratory|requisition|application|accession|reference|ref|order|case|doc|document|"
    r"ct|mr|mri|us|dr|dx|xr|pet|nm)[\s_-]+){0,6}(?:id|no\.?|num|number|code|ref|#)"
    r"|reportid|examid|studyid|accession)"
)
_EN_SPACE_ID_FIELD_BODY = (
    r"(?:(?:(?:exam|examination|lab|laboratory|imaging|radiology|pathology|ultrasound|endoscopy|"
    r"ct|mr|mri|us|dr|dx|xr|pet|nm)[\s_-]+){0,3}"
    r"(?:report|exam|examination|study|accession|ct|mr|mri|us|dr|dx|xr|pet|nm)[\s_-]+(?:id|no\.?|num|number|code|ref|#)"
    r"|reportid|examid|studyid)"
)
_OPT_ID_KEY_GLOSS = r"(?:\s*(?:\([^()\r\n]{1,32}\)|\[[^\[\]\r\n]{1,32}\]))?(?:\*{1,2})?"
_REPORT_ID_FIELD_LABEL_BODY = (
    rf"{_FIELD_START_BOUNDARY}(?:{_EN_COLON_ID_FIELD_BODY}|{_ZH_VALID_ID_FIELD_BODY}){_OPT_ID_KEY_GLOSS}"
)
_REPORT_ID_FIELD_LABEL_RE = re.compile(_REPORT_ID_FIELD_LABEL_BODY + r"\s*$", re.IGNORECASE)
_PURE_DIGIT_ID_CUE_BODY = (
    rf"{_FIELD_START_BOUNDARY}(?:"
    rf"{_EN_COLON_ID_FIELD_BODY}{_OPT_ID_KEY_GLOSS}\s*[:=#][\s:=#*]*|"
    rf"{_EN_SPACE_ID_FIELD_BODY}(?:\*{{1,2}})?\s*(?:[:=#.][\s:=#*]*|\s+)|"
    rf"{_ZH_VALID_ID_FIELD_BODY}{_OPT_ID_KEY_GLOSS}\s*(?:[:=#.][\s:=#*]*|(?:为|(?<!不)是)\s*|\s+)"
    r")"
)
_PURE_DIGIT_ID_CUE_RE = re.compile(_PURE_DIGIT_ID_CUE_BODY + r"$", re.IGNORECASE)
_EXPLICIT_ID_CUE_SCAN_RE = re.compile(_PURE_DIGIT_ID_CUE_BODY, re.IGNORECASE)
_PAREN_SERIES_HEADER_ID_RE = re.compile(
    r"[(\[【〔〖]\s*([^()\[\]【】〔〕〖〗\r\n]+?)\s*[,、]\s*(?:Se|Series|Im|Img)\s*\d+",
    re.IGNORECASE,
)
_LEADING_ID_LABEL_STRIP_RE = re.compile(r"^" + _PURE_DIGIT_ID_CUE_BODY, re.IGNORECASE)
_TYPO_OR_NEGATED_ID_CTX_RE = re.compile(
    r"(?:误写|错写|笔误|误记|误录|曾误|并非|不是|非本|作废|废弃|废止|无效|旧号|历史误|"
    r"\b(?:typo|miswritten|mistyped|incorrect|wrong|invalid|obsolete|superseded)\b)",
    re.IGNORECASE,
)
_FOLLOWING_MEAS_UNIT_RE = re.compile(
    r"^\s*(?:hu|mm|cm|ml|l|mg|g|kg|ug|μg|ng|pg|mmol|μmol|umol|iu|u/l|bpm|mmhg|kpa|%|℃|°c|岁|天|日|月|年|次|分|秒|行|帧|层)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_TIGHT_ID_JOIN_CHARS = frozenset("-_./#+~@·")
_COLON_ID_JOIN_CHARS = frozenset(":")
_ALL_ID_JOIN_CHARS = _TIGHT_ID_JOIN_CHARS | _COLON_ID_JOIN_CHARS


def _normalize_id_text(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").replace("–", "-")


def _normalize_report_id(val: str) -> str:
    return _normalize_id_text((val or "").strip())


def _is_any_id_char(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch == "_")


def _is_ascii_id_char(ch: str) -> bool:
    return bool(ch) and ch.isascii() and (ch.isalnum() or ch == "_")


def _clause_prefix_is_negated_id(ntext: str, pos: int) -> bool:
    cl_start = max(
        0,
        pos - 48,
        ntext.rfind("\n", 0, pos) + 1,
        ntext.rfind("。", 0, pos) + 1,
        ntext.rfind(";", 0, pos) + 1,
    )
    return bool(_TYPO_OR_NEGATED_ID_CTX_RE.search(ntext[cl_start:pos]))


def _match_exact_report_id_spans(text: str, rid: str, *, reject_negated_ctx: bool = False) -> list[tuple[int, int]]:
    ntext = _normalize_id_text(text)
    nrid = _normalize_report_id(rid)
    if not ntext or not nrid or re.fullmatch(r"(?:se|im)\d+", nrid, re.IGNORECASE):
        return []
    if not any(ch.isdigit() for ch in nrid):
        return []
    if re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}:\d{2}(?::\d{2})?|\d+\.\d+", nrid):
        return []
    hits: list[tuple[int, int]] = []
    for m in re.finditer(re.escape(nrid), ntext):
        s_i, e_i = m.start(), m.end()
        if s_i > 0:
            prev_ch = ntext[s_i - 1]
            if _is_ascii_id_char(prev_ch):
                continue
            if _is_any_id_char(prev_ch) and not (
                _REPORT_ID_FIELD_LABEL_RE.search(ntext[:s_i]) or _PURE_DIGIT_ID_CUE_RE.search(ntext[:s_i])
            ):
                continue
            j = s_i - 1
            while j >= 0 and ntext[j] in _ALL_ID_JOIN_CHARS:
                j -= 1
            if j < s_i - 1 and j >= 0 and _is_any_id_char(ntext[j]):
                delim_slice = ntext[j + 1:s_i]
                is_field_delim = bool(
                    re.fullmatch(r"[:=#.]+", delim_slice)
                    and _REPORT_ID_FIELD_LABEL_RE.search(ntext[:j + 1])
                )
                if not is_field_delim:
                    continue
        preceded_by_field_label = bool(_PURE_DIGIT_ID_CUE_RE.search(ntext[:s_i]))
        if e_i < len(ntext):
            next_ch = ntext[e_i]
            if _is_any_id_char(next_ch):
                continue
            k = e_i
            while k < len(ntext) and ntext[k] in _ALL_ID_JOIN_CHARS:
                k += 1
            if k > e_i and k < len(ntext) and _is_any_id_char(ntext[k]):
                right_delim = ntext[e_i:k]
                if any(ch in _TIGHT_ID_JOIN_CHARS for ch in right_delim) or _is_ascii_id_char(ntext[k]):
                    continue
                m_end = k
                while m_end < len(ntext) and _is_any_id_char(ntext[m_end]):
                    m_end += 1
                right_seg = ntext[k:m_end]
                after_seg = ntext[m_end:]
                if (
                    any(_is_ascii_id_char(ch) for ch in right_seg)
                    or (after_seg[:1] in _ALL_ID_JOIN_CHARS)
                    or preceded_by_field_label
                    or (not after_seg or after_seg[0] in "\r\n,、;)([【〔〖］]】〕〗|")
                    or bool(re.match(r"^\s*[,、]\s*(?:Se|Series|Im|Img)\s*\d+", after_seg, re.IGNORECASE))
                ):
                    continue
        if nrid.isdigit():
            if _FOLLOWING_MEAS_UNIT_RE.match(ntext[e_i:]):
                continue
            has_id_cue = bool(
                preceded_by_field_label
                or re.match(r"^\s*,\s*(?:Se|Series|Im|Img)\s*\d+", ntext[e_i:], re.IGNORECASE)
            )
            if not has_id_cue:
                continue
        if reject_negated_ctx and _clause_prefix_is_negated_id(ntext, s_i):
            continue
        hits.append((s_i, e_i))
    return hits


def _contains_exact_report_id_token(text: str, rid: str) -> bool:
    return bool(_match_exact_report_id_spans(text, rid, reject_negated_ctx=False))


def _scan_id_value_at(ntext: str, start: int) -> str:
    n = len(ntext)
    pos = start
    if pos >= n or not _is_any_id_char(ntext[pos]):
        return ""
    while pos < n:
        ch = ntext[pos]
        if _is_any_id_char(ch):
            pos += 1
            continue
        if ch in _ALL_ID_JOIN_CHARS:
            nxt = pos + 1
            while nxt < n and ntext[nxt] in _ALL_ID_JOIN_CHARS:
                nxt += 1
            if nxt < n and _is_any_id_char(ntext[nxt]):
                pos = nxt
                continue
        break
    return ntext[start:pos].rstrip(".:-_/#+~@·")


def _extract_explicit_report_ids(text: str) -> set[str]:
    ntext = _normalize_id_text(text)
    if not ntext:
        return set()
    found: set[str] = set()
    last_val_end = 0
    for m in _EXPLICIT_ID_CUE_SCAN_RE.finditer(ntext):
        if m.start() < last_val_end:
            continue
        if _clause_prefix_is_negated_id(ntext, m.start()):
            continue
        cand = _scan_id_value_at(ntext, m.end())
        if cand and _contains_exact_report_id_token(ntext, cand):
            found.add(cand)
            last_val_end = m.end() + len(cand)
    for mp in _PAREN_SERIES_HEADER_ID_RE.finditer(ntext):
        if _clause_prefix_is_negated_id(ntext, mp.start()):
            continue
        raw_in = _LEADING_ID_LABEL_STRIP_RE.sub("", mp.group(1).strip()).strip()
        cand_p = _scan_id_value_at(raw_in, 0)
        if cand_p and cand_p == raw_in.rstrip(".:-_/#+~@·") and _contains_exact_report_id_token(ntext, cand_p):
            found.add(cand_p)
    return found


def _doc_backs_report_id(doc_txt: str, doc_exp_norm: set[str], cand_rid: str, all_exp_norm: set[str]) -> bool:
    ncand = _normalize_report_id(cand_rid)
    if not ncand or not doc_txt:
        return False
    if doc_exp_norm:
        return ncand in doc_exp_norm
    if any(ncand != eid and ncand in eid for eid in all_exp_norm):
        return False
    return bool(_match_exact_report_id_spans(doc_txt, cand_rid, reject_negated_ctx=True))


def _parse_explicit_line_range(loc_tok: str) -> tuple[int, int] | None:
    t = (loc_tok or "").strip()
    m_en = re.fullmatch(
        r"#?(?:(?:l|line|lines)\s*)?(\d+)(?:\s*[-–~]\s*(?:(?:l|line|lines)\s*)?(\d+))?",
        t,
        re.IGNORECASE,
    )
    if m_en:
        n1 = int(m_en.group(1))
        return n1, int(m_en.group(2) or n1)
    m_zh = re.fullmatch(r"第\s*(\d+)(?:\s*[-–~至]\s*(\d+))?\s*行", t)
    if m_zh:
        n1 = int(m_zh.group(1))
        return n1, int(m_zh.group(2) or n1)
    return None


def _verify_csv_source_reference(
    rel: str,
    row_idx: int,
    row: dict,
    src_val: str,
    *,
    has_source_col: bool,
    allow_fam_bedside: bool,
    files: dict[str, str],
    file_line_counts: dict[str, int],
    csv_row_max: dict[str, int],
    inb_shas: dict[str, str],
    inb_line_counts: dict[str, int],
    inb_csv_row_max: dict[str, int],
    verified_img_ids: set[str],
    explicit_doc_rids: set[str],
    img_rep_txt: str,
    draft_texts: list[str],
) -> str | None:
    if allow_fam_bedside and src_val.startswith(_FAMILY_BEDSIDE_SRC_PREFIXES):
        return None

    explicit_sha = str(row.get("source_sha256") or "").strip().lower()
    if explicit_sha and not planner._SHA_PREFIX_RE.fullmatch(explicit_sha):
        return f"{rel}#row{row_idx}: invalid source_sha256 {explicit_sha!r}"

    s = src_val
    dig = explicit_sha
    post_frag = ""
    if "@" in s:
        base_s, _, cand_tail = s.rpartition("@")
        cand_d, sep_pf, pf = cand_tail.partition("#")
        cand_low = cand_d.strip().lower()
        if not planner._SHA_PREFIX_RE.fullmatch(cand_low):
            return f"{rel}#row{row_idx}: invalid @sha256 digest suffix in source {src_val!r}"
        s = base_s.strip()
        if sep_pf:
            post_frag = pf.strip()
        if dig and not (dig.startswith(cand_low) or cand_low.startswith(dig)):
            return f"{rel}#row{row_idx}: conflicting source_sha256 vs @digest in {src_val!r}"
        dig = dig or cand_low
    elif "#sha256=" in s.lower():
        idx_h = s.lower().rfind("#sha256=")
        cand_d, sep_pf, pf = s[idx_h + 8:].partition("#")
        cand_low = cand_d.strip().lower()
        if not planner._SHA_PREFIX_RE.fullmatch(cand_low):
            return f"{rel}#row{row_idx}: invalid #sha256 digest suffix in source {src_val!r}"
        s = s[:idx_h].strip()
        if sep_pf:
            post_frag = pf.strip()
        dig = dig or cand_low

    loc_s = str(row.get("locator") or row.get("handoff_line") or "").strip()
    if not dig and loc_s:
        m_loc = re.search(r"(?:@|sha256[=:])([0-9a-fA-F]{16,64})\b", loc_s)
        if m_loc:
            dig = m_loc.group(1).lower()
    loc_col_clean = re.sub(r"(?:@|sha256[=:])[0-9a-fA-F]{16,64}\b", "", loc_s).strip()

    path_part, sep_f, frag = s.partition("#")
    if post_frag:
        if sep_f and frag.strip() and frag.strip() != post_frag:
            return f"{rel}#row{row_idx}: conflicting locator fragments in source {src_val!r}"
        sep_f = "#"
        frag = post_frag
    cand_rel = path_part.strip().replace("\\", "/").lstrip("./")
    if not cand_rel or ".." in Path(cand_rel).parts:
        return f"{rel}#row{row_idx}: invalid source path {src_val!r}"

    inb_key = cand_rel[len("inbox/"):] if cand_rel.startswith("inbox/") else (cand_rel if cand_rel in inb_shas else "")
    if cand_rel.startswith("inbox/") and inb_key not in inb_shas:
        return f"{rel}#row{row_idx}: source {src_val!r} points to non-existent inbox file 'inbox/{inb_key}'"
    if inb_key and inb_key in inb_shas:
        live_sha = inb_shas[inb_key]
        if dig and not live_sha.startswith(dig):
            return f"{rel}#row{row_idx}: source sha256 mismatch on 'inbox/{inb_key}' ({dig} != {live_sha[:16]}...)"
        if inb_key in inb_line_counts:
            max_inb_ln = inb_line_counts[inb_key]
            if sep_f:
                f_str = frag.strip()
                m_r = re.fullmatch(r"row\s*(\d+)", f_str, re.IGNORECASE)
                m_l = re.fullmatch(
                    r"(?:(?:l|line|lines|row)\s*)?(\d+)(?:\s*[-–~]\s*(?:(?:l|line|lines|row)\s*)?(\d+))?",
                    f_str,
                    re.IGNORECASE,
                )
                m_zh = _parse_explicit_line_range(f_str)
                if m_r and inb_key.lower().endswith(".csv"):
                    rn = int(m_r.group(1))
                    max_rn = inb_csv_row_max.get(inb_key, 1)
                    if not (2 <= rn <= max_rn):
                        return f"{rel}#row{row_idx}: inbox CSV source row '{src_val}' out of range (valid row2..row{max_rn})"
                elif m_l or m_zh:
                    n1, n2 = (int(m_l.group(1)), int(m_l.group(2) or m_l.group(1))) if m_l else m_zh  # type: ignore[misc]
                    if not (1 <= n1 <= n2 <= max_inb_ln):
                        return f"{rel}#row{row_idx}: inbox text source line locator '{src_val}' out of range (1..{max_inb_ln})"
                else:
                    return f"{rel}#row{row_idx}: malformed inbox source locator fragment '{src_val}'"
            if loc_col_clean:
                m_rc = re.fullmatch(r"#?row\s*(\d+)", loc_col_clean, re.IGNORECASE)
                exp_lr = _parse_explicit_line_range(loc_col_clean)
                if m_rc and inb_key.lower().endswith(".csv"):
                    rn = int(m_rc.group(1))
                    max_rn = inb_csv_row_max.get(inb_key, 1)
                    if not (2 <= rn <= max_rn):
                        return f"{rel}#row{row_idx}: inbox CSV locator '{loc_col_clean}' out of range (valid row2..row{max_rn})"
                elif m_rc and int(m_rc.group(1)) < 1:
                    return f"{rel}#row{row_idx}: invalid inbox row locator '{loc_col_clean}'"
                elif exp_lr is not None and not (1 <= exp_lr[0] <= exp_lr[1] <= max_inb_ln):
                    return f"{rel}#row{row_idx}: inbox text locator '{loc_col_clean}' out of range (1..{max_inb_ln})"
        elif sep_f:
            nums = [int(n) for n in re.findall(r"\d+", frag)]
            if not nums or min(nums) < 1:
                return f"{rel}#row{row_idx}: invalid source locator fragment '{src_val}'"
        elif loc_col_clean:
            exp_lr = _parse_explicit_line_range(loc_col_clean)
            if exp_lr is not None and (exp_lr[0] < 1 or exp_lr[1] < exp_lr[0]):
                return f"{rel}#row{row_idx}: invalid inbox locator '{loc_col_clean}'"
        return None

    if cand_rel in file_line_counts:
        if cand_rel == rel:
            return f"{rel}#row{row_idx}: self-referential CSV source {src_val!r} does not cite an independent source"
        f_sha = hashlib.sha256(files[cand_rel].encode("utf-8")).hexdigest()
        if dig and not f_sha.startswith(dig):
            return f"{rel}#row{row_idx}: source sha256 mismatch on '{cand_rel}'"
        max_ln = file_line_counts[cand_rel]
        if sep_f:
            m_r = re.fullmatch(r"row\s*(\d+)", frag.strip(), re.IGNORECASE)
            m_l = re.fullmatch(r"(?:l|line|lines)?\s*(\d+)(?:\s*[-–~]\s*(?:l|line|lines)?\s*(\d+))?", frag.strip(), re.IGNORECASE)
            m_zh = _parse_explicit_line_range(frag.strip())
            if m_r and cand_rel.endswith(".csv"):
                rn = int(m_r.group(1))
                max_rn = csv_row_max.get(cand_rel, 1)
                if not (2 <= rn <= max_rn):
                    return f"{rel}#row{row_idx}: CSV source row '{src_val}' out of range (valid row2..row{max_rn})"
            elif m_l or m_zh:
                n1, n2 = (int(m_l.group(1)), int(m_l.group(2) or m_l.group(1))) if m_l else m_zh  # type: ignore[misc]
                if not (1 <= n1 <= n2 <= max_ln):
                    return f"{rel}#row{row_idx}: source line locator '{src_val}' out of range (1..{max_ln})"
            else:
                return f"{rel}#row{row_idx}: malformed source locator '{src_val}'"
        elif cand_rel.endswith(".csv") and csv_row_max.get(cand_rel, 1) < 2:
            return f"{rel}#row{row_idx}: cited CSV source '{cand_rel}' contains zero data rows"
        if loc_col_clean:
            m_rc = re.fullmatch(r"#?row\s*(\d+)", loc_col_clean, re.IGNORECASE)
            exp_lr = _parse_explicit_line_range(loc_col_clean)
            if cand_rel.endswith(".csv") and m_rc:
                rn = int(m_rc.group(1))
                max_rn = csv_row_max.get(cand_rel, 1)
                if not (2 <= rn <= max_rn):
                    return f"{rel}#row{row_idx}: CSV locator '{loc_col_clean}' out of range (valid row2..row{max_rn})"
            elif exp_lr is not None and not (1 <= exp_lr[0] <= exp_lr[1] <= max_ln):
                return f"{rel}#row{row_idx}: source line locator '{loc_col_clean}' out of range (1..{max_ln})"
        return None

    if not has_source_col and "report_id" in row and not sep_f and not dig:
        norm_src_id = _normalize_report_id(src_val)
        norm_vids = {_normalize_report_id(vid) for vid in verified_img_ids}
        norm_doc_exp = {_normalize_report_id(eid) for eid in explicit_doc_rids}
        img_exp_norm = {_normalize_report_id(x) for x in _extract_explicit_report_ids(img_rep_txt)}
        draft_exp_norms = [{_normalize_report_id(x) for x in _extract_explicit_report_ids(dt)} for dt in draft_texts]

        if rel == "imaging/index.csv":
            if norm_doc_exp:
                if norm_src_id in norm_doc_exp:
                    return None
                if any(norm_src_id != eid and norm_src_id in eid for eid in norm_doc_exp):
                    return f"{rel}#row{row_idx}: partial/truncated report_id {src_val!r} does not match full explicit identifier"
                return f"{rel}#row{row_idx}: report_id {src_val!r} does not match explicit document identifier(s) {sorted(norm_doc_exp)}"
            if _doc_backs_report_id(img_rep_txt, set(), src_val, set()) or any(
                _doc_backs_report_id(dt, set(), src_val, set()) for dt in draft_texts
            ):
                return None
        else:
            authoritative_rids = norm_vids | norm_doc_exp
            if authoritative_rids:
                if norm_src_id in authoritative_rids:
                    return None
                if any(norm_src_id != aid and norm_src_id in aid for aid in authoritative_rids):
                    return f"{rel}#row{row_idx}: partial/truncated report_id {src_val!r} does not match full verified identifier"
                return (
                    f"{rel}#row{row_idx}: report_id {src_val!r} does not match authoritative explicit identifier(s) "
                    f"{sorted(authoritative_rids)}"
                )
            if _doc_backs_report_id(img_rep_txt, img_exp_norm, src_val, set()) or any(
                _doc_backs_report_id(dt, d_exp, src_val, set()) for dt, d_exp in zip(draft_texts, draft_exp_norms)
            ):
                return None

    return f"{rel}#row{row_idx}: unresolved source {src_val!r} (does not match any existing inbox file or workspace source record)"


def audit_records_csv_safety_and_provenance(
    files: dict[str, str],
    *,
    template_only: bool = False,
    inbox_sha_by_rel: dict[str, str] | None = None,
    inbox_line_counts: dict[str, int] | None = None,
    inbox_csv_row_max: dict[str, int] | None = None,
    draft_texts: list[str] | None = None,
    valid_imaging_aliases: set[str] | None = None,
) -> tuple[int, list[str]]:
    checked_rows = 0
    issues: list[str] = []
    inb_shas = inbox_sha_by_rel or {}
    inb_lns = inbox_line_counts or {}
    inb_cmax = inbox_csv_row_max or {}
    d_texts = draft_texts or []
    file_line_counts: dict[str, int] = {}
    csv_row_max: dict[str, int] = {}
    for fp, content in files.items():
        if not content.strip() or any(m in content for m in (*planner._TEMPLATE_MARKERS, "若取得活检/手术病理")):
            continue
        file_line_counts[fp] = len(content.splitlines())
        if fp.endswith(".csv"):
            try:
                csv_row_max[fp] = len(list(csv.DictReader(io.StringIO(content)))) + 1
            except Exception:
                csv_row_max[fp] = 1

    raw_img_rep = files.get("imaging/reports.md", "")
    img_rep_txt = (
        raw_img_rep
        if (raw_img_rep.strip() and not any(m in raw_img_rep for m in (*planner._TEMPLATE_MARKERS, "YYYY-MM-DD")))
        else ""
    )
    img_exp_rids = _extract_explicit_report_ids(img_rep_txt)
    explicit_doc_rids: set[str] = set(img_exp_rids)
    for dt_item in d_texts:
        explicit_doc_rids.update(_extract_explicit_report_ids(dt_item))
    norm_doc_exp_all = {_normalize_report_id(eid) for eid in explicit_doc_rids}
    img_exp_norm_all = {_normalize_report_id(eid) for eid in img_exp_rids}
    verified_img_ids: set[str] = set()
    if "imaging/index.csv" in files and files["imaging/index.csv"].strip():
        try:
            for ir in csv.DictReader(io.StringIO(files["imaging/index.csv"])):
                rid = str(ir.get("report_id") or "").strip()
                ist = str(ir.get("status") or "").strip()
                ial = str(ir.get("local_study_alias") or "").strip()
                nrid = _normalize_report_id(rid)
                doc_ok = (
                    (nrid in norm_doc_exp_all)
                    if norm_doc_exp_all
                    else (
                        _doc_backs_report_id(img_rep_txt, set(), rid, set())
                        or any(_doc_backs_report_id(dt, set(), rid, set()) for dt in d_texts)
                    )
                )
                if (
                    rid
                    and not any(m in rid for m in planner._TEMPLATE_MARKERS)
                    and (ist.lower() in planner.VERIFIED_IMAGING_INDEX_STATUSES or ist in planner.VERIFIED_IMAGING_INDEX_STATUSES)
                    and doc_ok
                    and (ist.lower() == "report_only_verified" or valid_imaging_aliases is None or ial in valid_imaging_aliases)
                ):
                    verified_img_ids.add(rid)
        except Exception:
            pass

    for rel, txt in sorted(files.items()):
        if not rel.endswith(".csv") or not txt.strip():
            continue
        try:
            rows = list(csv.DictReader(io.StringIO(txt)))
        except Exception as exc:
            issues.append(f"{rel}: CSV parse error ({exc})")
            continue
        is_img_idx = rel == "imaging/index.csv"
        allow_fam = rel == "records/vitals_io.csv"
        for row_idx, r in enumerate(rows, 2):
            checked_rows += 1
            if is_img_idx:
                rep_id = str(r.get("report_id") or "").strip()
                st_val = str(r.get("status") or "").strip()
                alias_val = str(r.get("local_study_alias") or "").strip()
                if not template_only:
                    if not rep_id or any(m in rep_id for m in planner._TEMPLATE_MARKERS):
                        issues.append(f"{rel}#row{row_idx}: missing required report_id attribution")
                    else:
                        src_err = _verify_csv_source_reference(
                            rel, row_idx, r, rep_id,
                            has_source_col=False, allow_fam_bedside=False, files=files,
                            file_line_counts=file_line_counts, csv_row_max=csv_row_max, inb_shas=inb_shas,
                            inb_line_counts=inb_lns, inb_csv_row_max=inb_cmax,
                            verified_img_ids=verified_img_ids, explicit_doc_rids=explicit_doc_rids,
                            img_rep_txt=img_rep_txt, draft_texts=d_texts,
                        )
                        if src_err:
                            issues.append(src_err)
                    if st_val.lower() not in planner.VERIFIED_IMAGING_INDEX_STATUSES and st_val not in planner.VERIFIED_IMAGING_INDEX_STATUSES:
                        issues.append(f"{rel}#row{row_idx}: unverified imaging index status {st_val!r} (not in verified allowlist)")
                    elif st_val.lower() != "report_only_verified" and valid_imaging_aliases is not None and alias_val not in valid_imaging_aliases:
                        issues.append(f"{rel}#row{row_idx}: local_study_alias {alias_val!r} does not resolve to any live verified DICOM series")
                rev_ok = False
            else:
                has_src_col = "source" in r
                src_val = str(r.get("source") or r.get("report_id") or "").strip()
                rev_val = str(r.get("review") or "").strip()
                rev_ok = planner.is_verified_csv_review_status(rev_val, allow_family_log=allow_fam)
                if not template_only:
                    if not src_val or any(m in src_val for m in planner._TEMPLATE_MARKERS):
                        issues.append(f"{rel}#row{row_idx}: missing required source attribution")
                    else:
                        src_err = _verify_csv_source_reference(
                            rel, row_idx, r, src_val,
                            has_source_col=has_src_col, allow_fam_bedside=(allow_fam and rev_val == "家属实测"),
                            files=files, file_line_counts=file_line_counts, csv_row_max=csv_row_max, inb_shas=inb_shas,
                            inb_line_counts=inb_lns, inb_csv_row_max=inb_cmax,
                            verified_img_ids=verified_img_ids, explicit_doc_rids=explicit_doc_rids,
                            img_rep_txt=img_rep_txt, draft_texts=d_texts,
                        )
                        if src_err:
                            issues.append(src_err)
                    if not rev_ok:
                        issues.append(
                            f"{rel}#row{row_idx}: review status {rev_val!r} is not in terminal human-verified allowlist"
                        )
            is_doc_verbatim = (not is_img_idx) and planner.is_verified_document_review_status(str(r.get("review") or ""))
            for col, raw_cell in r.items():
                if not col or col in _CSV_PURE_META_COLS or (is_img_idx and col == "status"):
                    continue
                cell = str(raw_cell or "").strip()
                if cell:
                    issues.extend(
                        find_clinical_overreach(
                            cell,
                            f"{rel}#row{row_idx}:{col}",
                            allow_hospital_verbatim=(is_doc_verbatim and col == "conclusion_verbatim"),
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
    if lg.get("upstream_terms_verified") is True:
        errs.append(f"state/{srel}: receipt forged upstream_terms_verified=True (local runtime cannot verify upstream portal acceptance)")

    if robj.get("status") == "SUCCEEDED":
        if pid not in enabled_packs:
            errs.append(f"state/{srel}: SUCCEEDED receipt for pack {pid!r} which is disabled in state/packs.json")
        ws_pcfg = pack_configs.get(pid) or {}
        ws_commercial_only = (
            ws_pcfg.get("commercial_only") is True
            or ws_pcfg.get("allow_noncommercial") is False
            or ws_pcfg.get("noncommercial_permitted") is False
        )
        ws_gt_forbidden = (
            ws_pcfg.get("accept_gated_terms") is False
            or ws_pcfg.get("gated_terms_permitted") is False
        )
        ws_has_explicit_nc = (
            not ws_commercial_only
            and (
                ws_pcfg.get("explicit_allow_noncommercial") is True
                or (ws_pcfg.get("allow_noncommercial") is True and ws_pcfg.get("explicit_allow_noncommercial") is not False)
            )
        )
        ws_has_explicit_gt = (
            not ws_gt_forbidden
            and (
                ws_pcfg.get("explicit_accept_gated_terms") is True
                or (ws_pcfg.get("accept_gated_terms") is True and ws_pcfg.get("explicit_accept_gated_terms") is not False)
            )
        )
        if lg.get("workspace_noncommercial_opt_in") is True and not ws_has_explicit_nc:
            errs.append(f"state/{srel}: receipt forged workspace_noncommercial_opt_in=True without explicit workspace opt-in")
        if lg.get("workspace_gated_terms_opt_in") is True and not ws_has_explicit_gt:
            errs.append(f"state/{srel}: receipt forged workspace_gated_terms_opt_in=True without explicit workspace opt-in")
        if cat_model_nc:
            if ws_commercial_only:
                errs.append(
                    f"state/{srel}: SUCCEEDED receipt for non-commercial model {mid!r} violates workspace commercial_only/allow_noncommercial=false policy in state/packs.json"
                )
            if (
                lg.get("commercial_only") is True
                or lg.get("effective_license_policy") == "commercial_only"
                or lg.get("policy_mode") == "commercial_only"
                or lg.get("noncommercial_permitted") is False
                or lg.get("local_noncommercial_permitted") is False
            ):
                errs.append(
                    f"state/{srel}: SUCCEEDED receipt for non-commercial model {mid!r} contradicts commercial-only receipt gate"
                )
        if cat_model_gt:
            if ws_gt_forbidden or lg.get("gated_terms_permitted") is False:
                errs.append(
                    f"state/{srel}: SUCCEEDED receipt for gated model {mid!r} violates accept_gated_terms=false policy"
                )

        needs_local_model_dir = (
            cat_disp["mode"] in ("subprocess_cpu", "subprocess_gpu")
            and cat_m["pinned_revision"] != "builtin"
        )
        vmroot = str(robj.get("verified_model_root") or "").strip()
        rm_dir = str(robj.get("resolved_model_dir") or "").strip()
        if needs_local_model_dir or rm_dir or (vmroot and cat_disp["mode"] != "gpu_worker" and cat_m["pinned_revision"] != "builtin" and mid != "RapidAI/RapidOCR"):
            if not vmroot or not rm_dir:
                errs.append(f"state/{srel}: local {cat_disp['mode']} SUCCEEDED receipt missing verified_model_root/resolved_model_dir")
            else:
                try:
                    vmr_str = packs.validate_model_root(vmroot, pack_id=pid, create_lock=False)
                    vmr_path = Path(str(vmr_str))
                    mf_info = packs.verify_model_root_manifest(vmr_path, pack_id=pid, create_lock=False)
                    loc = packs._locate_model_in_root_nofollow(
                        vmr_path, cat_m, verified_inventory=mf_info["verified_relpaths"]
                    )
                    if loc is None:
                        errs.append(
                            f"state/{srel}: model {mid!r} (@ {cat_m['pinned_revision']}) not present in verified_model_root manifest"
                        )
                    else:
                        packs._verify_loadable_model_files(vmr_path, loc[0], loc[2], cat_m)
                        exp_m_dir = (vmr_path / loc[0]).resolve(strict=True)
                        got_m_dir = packs.assert_strict_dir_no_symlinks(rm_dir, expand_user=False)
                        if got_m_dir != exp_m_dir:
                            errs.append(
                                f"state/{srel}: resolved_model_dir {str(got_m_dir)!r} does not match manifest-bound directory {str(exp_m_dir)!r} for {mid!r}"
                            )
                except Exception as exc:
                    errs.append(f"state/{srel}: verified_model_root/resolved_model_dir binding check failed: {exc}")
            if robj.get("verified_revision") != cat_m["pinned_revision"]:
                errs.append(f"state/{srel}: verified_revision {robj.get('verified_revision')!r} != catalog {cat_m['pinned_revision']!r}")
    return errs


_ALLOWED_PLAN_TOP_KEYS = frozenset({
    "schema", "engine_version", "workspace", "profile", "agent_dir", "repo_audit",
    "phi_scope", "hard_invariants", "industry_landscape_refs", "problems",
    "strategy_guidance", "summary", "not_run_checks", "plan_digest",
})
_ALLOWED_PROBLEM_KEYS = frozenset({
    "id", "title", "category", "status", "evidence", "alternatives",
    "better_alternative_check", "reopen_if", "recommended_actions", "metrics",
})
_VALID_PROBLEM_STATUSES = frozenset({"RESOLVED", "PARTIAL", "OPEN", "NOT_APPLICABLE"})


def validate_plan_schema(obj) -> list[str]:
    """Validate full `medcare.planner.v1` JSON schema & nested field types BEFORE consuming any field."""
    if not isinstance(obj, dict):
        return [f"supplied plan payload must be a JSON object, got {type(obj).__name__}"]
    errs: list[str] = []
    req_top = (
        "schema", "engine_version", "workspace", "profile", "agent_dir", "repo_audit",
        "phi_scope", "hard_invariants", "industry_landscape_refs", "problems",
        "strategy_guidance", "summary", "not_run_checks", "plan_digest",
    )
    missing_top = [k for k in req_top if k not in obj]
    if missing_top:
        errs.append(f"supplied plan.json missing required top-level field(s): {missing_top}")
    extra_top = sorted(set(obj.keys()) - _ALLOWED_PLAN_TOP_KEYS)
    if extra_top:
        errs.append(f"supplied plan.json contains unknown top-level field(s): {extra_top}")

    for str_k in ("schema", "engine_version", "phi_scope", "plan_digest"):
        if str_k in obj and not isinstance(obj[str_k], str):
            errs.append(f"plan field {str_k!r} must be a string, got {type(obj[str_k]).__name__}")
    for opt_str_k in ("workspace", "profile", "agent_dir"):
        if opt_str_k in obj and obj[opt_str_k] is not None and not isinstance(obj[opt_str_k], str):
            errs.append(f"plan field {opt_str_k!r} must be string or null, got {type(obj[opt_str_k]).__name__}")
    if "repo_audit" in obj and not isinstance(obj["repo_audit"], bool):
        errs.append(f"plan field 'repo_audit' must be boolean, got {type(obj['repo_audit']).__name__}")

    inv = obj.get("hard_invariants")
    if not isinstance(inv, dict):
        errs.append(f"plan field 'hard_invariants' must be an object, got {type(inv).__name__}")
    else:
        if not isinstance(inv.get("immutable"), bool):
            errs.append("plan hard_invariants.immutable must be boolean")
        inv_items = inv.get("items")
        if not isinstance(inv_items, list) or any(
            not isinstance(it, dict) or any(not isinstance(it.get(ik), str) for ik in ("id", "title", "rule", "gate"))
            for it in inv_items
        ):
            errs.append("plan hard_invariants.items must be a list of invariant objects with string fields")

    refs = obj.get("industry_landscape_refs")
    if not isinstance(refs, list) or any(
        not isinstance(rf, dict)
        or any(not isinstance(rf.get(rk), str) for rk in ("name", "domain", "integration_tier", "license_posture", "reuse_vs_build"))
        for rf in refs
    ):
        errs.append("plan field 'industry_landscape_refs' must be a list of valid reference objects")

    probs = obj.get("problems")
    if not isinstance(probs, list) or len(probs) != len(planner.PROBLEM_IDS):
        errs.append(f"plan field 'problems' must be an {len(planner.PROBLEM_IDS)}-element list, got {type(probs).__name__}")
    else:
        for idx, pr in enumerate(probs):
            if not isinstance(pr, dict):
                errs.append(f"plan problems[{idx}] must be an object, got {type(pr).__name__}")
                continue
            extra_pk = sorted(set(pr.keys()) - _ALLOWED_PROBLEM_KEYS)
            if extra_pk:
                errs.append(f"plan problems[{idx}] contains unknown field(s): {extra_pk}")
            for pk_s in ("id", "title", "category", "status", "better_alternative_check", "reopen_if"):
                if not isinstance(pr.get(pk_s), str) or not pr.get(pk_s):
                    errs.append(f"plan problems[{idx}].{pk_s} must be a non-empty string")
            if isinstance(pr.get("status"), str) and pr["status"] not in _VALID_PROBLEM_STATUSES:
                errs.append(f"plan problems[{idx}].status invalid: {pr['status']!r}")
            if isinstance(pr.get("category"), str) and pr["category"] not in ("clinical", "engineering"):
                errs.append(f"plan problems[{idx}].category invalid: {pr['category']!r}")
            for pk_l in ("evidence", "alternatives", "recommended_actions"):
                lv = pr.get(pk_l)
                if not isinstance(lv, list) or any(not isinstance(x, str) for x in lv):
                    errs.append(f"plan problems[{idx}].{pk_l} must be a list of strings")
            if "metrics" in pr and not isinstance(pr["metrics"], dict):
                errs.append(f"plan problems[{idx}].metrics must be an object, got {type(pr['metrics']).__name__}")

    sg = obj.get("strategy_guidance")
    if not isinstance(sg, dict):
        errs.append(f"plan field 'strategy_guidance' must be an object, got {type(sg).__name__}")
    else:
        if set(sg.keys()) != {"mutable_by_evidence", "max_failed_trials_before_pivot", "circuit_breaker_rule", "active_problem_queue"}:
            errs.append(f"plan strategy_guidance keys invalid: {sorted(sg.keys())}")
        if not isinstance(sg.get("mutable_by_evidence"), bool):
            errs.append("plan strategy_guidance.mutable_by_evidence must be boolean")
        mft = sg.get("max_failed_trials_before_pivot")
        if isinstance(mft, bool) or not isinstance(mft, int):
            errs.append("plan strategy_guidance.max_failed_trials_before_pivot must be integer")
        if not isinstance(sg.get("circuit_breaker_rule"), str):
            errs.append("plan strategy_guidance.circuit_breaker_rule must be string")
        apq = sg.get("active_problem_queue")
        if not isinstance(apq, list) or any(not isinstance(x, str) for x in apq):
            errs.append("plan strategy_guidance.active_problem_queue must be a list of strings")

    summ = obj.get("summary")
    if not isinstance(summ, dict) or set(summ.keys()) != set(_VALID_PROBLEM_STATUSES) or any(
        isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in summ.values()
    ):
        errs.append("plan field 'summary' must map RESOLVED/PARTIAL/OPEN/NOT_APPLICABLE to non-negative integers")

    nrc = obj.get("not_run_checks")
    if not isinstance(nrc, list) or any(
        not isinstance(it, dict)
        or set(it.keys()) != {"id", "reason"}
        or not isinstance(it.get("id"), str)
        or not it["id"].strip()
        or not isinstance(it.get("reason"), str)
        or not it["reason"].strip()
        for it in nrc
    ):
        errs.append("plan field 'not_run_checks' must be a list of {'id': str, 'reason': str} objects")

    return errs


def _validate_supplied_plan_recomputed(supplied_plan: dict, fresh_plan: dict | None, not_run_checks: list[dict]) -> list[str]:
    schema_errs = validate_plan_schema(supplied_plan)
    if schema_errs:
        return schema_errs

    errs: list[str] = []
    if supplied_plan.get("schema") != planner.PLANNER_SCHEMA:
        errs.append(f"plan schema mismatch: {supplied_plan.get('schema')!r} != {planner.PLANNER_SCHEMA!r}")
    if supplied_plan.get("engine_version") != __version__:
        errs.append(f"plan engine_version mismatch: {supplied_plan.get('engine_version')!r} != {__version__!r}")

    exp_inv = planner.build_hard_invariants()
    sup_inv = supplied_plan["hard_invariants"]
    if sup_inv.get("immutable") is not True or sup_inv != exp_inv:
        errs.append("plan hard_invariants missing, mutable, or tampered compared to authoritative engine invariants")

    exp_refs = planner.build_industry_landscape_refs()
    if supplied_plan["industry_landscape_refs"] != exp_refs:
        errs.append("plan industry_landscape_refs tampered or out of sync with engine catalog")

    sg = supplied_plan["strategy_guidance"]
    if sg.get("mutable_by_evidence") is not True or sg.get("max_failed_trials_before_pivot") != 2:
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

    sup_probs = supplied_plan["problems"]
    if [p["id"] for p in sup_probs] != list(planner.PROBLEM_IDS):
        errs.append("plan problems[] IDs out of canonical P1..P8 order")
        return errs

    fresh_by_id = {p["id"]: p for p in fresh_plan["problems"]}
    for sp in sup_probs:
        pid = sp["id"]
        fp = fresh_by_id[pid]
        if set(sp.keys()) != set(fp.keys()):
            errs.append(f"recomputed key-set mismatch on {pid}: {sorted(sp.keys())} != {sorted(fp.keys())}")
        for field_k in (
            "title", "category", "status", "evidence", "alternatives",
            "better_alternative_check", "reopen_if", "recommended_actions", "metrics",
        ):
            if sp.get(field_k) != fp.get(field_k):
                errs.append(f"recomputed {field_k} mismatch on {pid}")

    if supplied_plan["summary"] != fresh_plan["summary"]:
        errs.append("plan summary status counts disagree with recomputed ground truth")
    if sg != fresh_plan["strategy_guidance"]:
        errs.append("plan strategy_guidance disagrees with recomputed ground truth")

    sup_nrc = supplied_plan["not_run_checks"]
    fresh_nrc = fresh_plan["not_run_checks"]
    if sup_nrc != fresh_nrc:
        sup_ids = [x["id"] for x in sup_nrc]
        fresh_ids = [x["id"] for x in fresh_nrc]
        errs.append(
            f"recomputed not_run_checks item-by-item mismatch: supplied_ids={sup_ids} != recomputed_ids={fresh_ids}"
        )
    if any(nr["id"] == "C4_repo_check2" for nr in not_run_checks) and not any(
        x["id"] == "repo_architecture_and_doc_audit" for x in sup_nrc
    ):
        errs.append("supplied plan omitted repo_architecture_and_doc_audit from not_run_checks")

    clean_sup = {k: v for k, v in supplied_plan.items() if k != "plan_digest"}
    clean_fresh = {k: v for k, v in fresh_plan.items() if k != "plan_digest"}
    if clean_sup != clean_fresh and not errs:
        errs.append("supplied plan payload diverges from full independent recomputation")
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

    plan_schema_errs: list[str] = []
    if plan_data is not None:
        plan_source = "in_memory"
        if isinstance(plan_data, dict):
            supplied_plan = plan_data
            plan_schema_errs = validate_plan_schema(supplied_plan)
        else:
            plan_load_err = "in-memory plan_data must be a dict"
    elif plan_path and str(plan_path).strip():
        plan_source = f"file:{plan_path}"
        supplied_plan, plan_load_err = _read_plan_file_nofollow(plan_path)
        if supplied_plan is not None:
            plan_schema_errs = validate_plan_schema(supplied_plan)

    valid_supplied_plan = supplied_plan if (supplied_plan is not None and not plan_schema_errs) else None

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

    active_plan = valid_supplied_plan if valid_supplied_plan is not None else fresh_plan
    plan_probs_by_id = {p["id"]: p for p in ((active_plan or {}).get("problems") or [])}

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
    cat_bytes_pinned: bytes | None = None
    commit = "none"
    template_only = True
    strm_res: dict | None = None
    img_rec_res: dict | None = None
    repo_blobs: dict[str, bytes] | None = None
    repo_syms: list[str] = []
    repo_irreg: list[str] = []

    try:
        if repo_audit:
            repo_blobs, repo_syms, repo_irreg = reconcile.load_engine_repo_snapshot()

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
                try:
                    cat_bytes_pinned = planner.read_rel_bytes_at_fd(st_fd, st_dir, "catalog.json")
                except Exception as exc:
                    snap_prov_issues.append(f"state/catalog.json read failed: {exc}")

        ws_only_issues = [x for x in path_issues if not x.startswith("--agent-dir:")]
        eff_rdir = Path(reports_dir) if reports_dir else ((ws_path / "reports") if ws_path is not None else None)
        rep_info = planner.inspect_reports_dual_track(
            eff_rdir, files, commit, st_dir, st_fd=st_fd, catalog_bytes=cat_bytes_pinned,
            snapshot_files=snap_files, age=age, sex=sex, eff_prof=eff_prof, rel_root=rel_root, ws_id=ws_id,
        ) if raw_ws and ws_path is not None and not ws_only_issues else None

        inb_shared: dict | None = None
        if raw_ws and ws_path is not None and not ws_only_issues:
            img_rec_res = planner.inspect_imaging_reconciliation(
                prof_fd, prof_dir, st_fd, st_dir, files, rep_info,
                catalog_bytes=cat_bytes_pinned, template_only=template_only,
            )
            if prof_fd is not None and prof_dir is not None and st_dir is not None:
                inb_shared = planner.inspect_inbox_and_drafts(prof_fd, prof_dir, st_fd, st_dir, files=files)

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
                + rep_info["four_way_violations"]
                + rep_info["layout_violations"]
                + rep_info["manifest_violations"]
            )
            stale_img_errs = (
                list(img_rec_res.get("stale_catalog_issues") or []) if img_rec_res is not None else []
            )
            img_strict_blocker = bool(
                img_rec_res is not None
                and (
                    bool(stale_img_errs and (strict_clinical or rep_info["html_files"]))
                    or (
                        strict_clinical
                        and img_rec_res["has_relevant_imaging"]
                        and img_rec_res["status"] in ("OPEN", "PARTIAL")
                    )
                )
            )
            p4_claimed_resolved = plan_probs_by_id.get("P4_dual_track_family_and_mdt_reports", {}).get("status") == "RESOLVED"
            clin_ready = (
                not template_only
                and len(labs_rows) > 0
                and rep_info["has_distinct_dual_track"]
                and not rep_info["family_5q_missing"]
                and not rep_info["mdt_missing_4way_roles"]
                and not rep_errs
                and not img_strict_blocker
            )
            c0_ev = [
                f"template_only={template_only}, labs_rows={len(labs_rows)}, mdt_files={rep_info['mdt_files']}, "
                f"family_files={rep_info['family_files']}, distinct_dual_track={rep_info['has_distinct_dual_track']}, "
                f"family_5q_missing={rep_info['family_5q_missing']}"
            ]
            c0_ev.extend(rep_errs[:6])
            if img_strict_blocker and img_rec_res is not None:
                c0_ev.append(
                    f"imaging reconciliation incomplete/stale (P3={img_rec_res['status']}, spacing_review={img_rec_res['spacing_review_flags']}, stale_catalog={len(stale_img_errs)})"
                )
                c0_ev.extend(stale_img_errs[:4])
            if clin_ready:
                c0 = _gate("C0_real_clinical_utility", q0, "PASS", c0_ev, "Maintain distinct Clinician MDT & Family 5-question report verification on each update.")
            elif strict_clinical or p4_claimed_resolved or rep_errs or img_strict_blocker:
                if template_only:
                    c0_ev.append("empty/scaffold-only workspace blocked from passing clinical utility gate")
                if rep_info["html_files"] and not rep_info["has_distinct_dual_track"]:
                    c0_ev.append("requires two distinct HTML report files (1 clinician_mdt + 1 family_guide), each with non-empty verified source claims")
                c0 = _gate("C0_real_clinical_utility", q0, "FAIL", c0_ev, "Run `medcare prepare`, resolve any `spacing_review`/alias imaging flags, and run `medcare build-papers` to produce two distinct case-bound dual-track reports.")
            else:
                c0_ev.append("PENDING_INPUT: workspace is fresh or awaiting dual-track report generation; clinical utility remains OPEN")
                not_run_checks.append({"id": "C0_dual_track_deliverables", "reason": "workspace is in PENDING_INPUT/OPEN state without --strict-clinical"})
                c0 = _gate("C0_real_clinical_utility", q0, "WARN", c0_ev, "Populate patient records and run `medcare prepare` + `medcare build-papers` before final sign-off.")

        q1 = "Does every visible & declared HTML number/unit/range/flag match the ground-truth ledger and verified DICOM catalog (tol=0.0 on source values), with >0 applicable check1 conservation panels?"
        if not raw_ws:
            not_run_checks.append({"id": "C1_numeric_traceability", "reason": "no patient workspace specified (--repo-audit mode)"})
            c1_gate = _gate("C1_numeric_traceability", q1, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to run check1 conservation and visible-value HTML claim checks.")
        elif ws_only_issues or rep_info is None:
            c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", list(ws_only_issues), "Resolve workspace access/isolation errors before running C1.")
        else:
            c1_res = reconcile.check1_conservation(files, state_dir=st_dir, state_fd=st_fd) if files else {
                "verdict": "PASS", "biochemical_identities_verified": 0, "drain_channels_verified": 0,
                "liver_segment_partitions_verified": 0, "unit_conflicts": [], "temporal_causality_violations": [],
                "delta_check_alerts": [], "unacknowledged_delta_alerts_count": 0, "violations": [],
            }
            applicable_n = (
                int(c1_res["biochemical_identities_verified"])
                + int(c1_res["drain_channels_verified"])
                + int(c1_res["liver_segment_partitions_verified"])
            )
            delta_alerts = c1_res.get("delta_check_alerts") or []
            unack_deltas = int(c1_res.get("unacknowledged_delta_alerts_count", 0))
            img_st = img_rec_res["status"] if img_rec_res is not None else "NOT_APPLICABLE"
            c1_ev = [
                f"check1_verdict={c1_res['verdict']}, applicable_checks={applicable_n} "
                f"(biochem={c1_res['biochemical_identities_verified']}, drains={c1_res['drain_channels_verified']}, liver_seg={c1_res['liver_segment_partitions_verified']}), "
                f"unit_conflicts={len(c1_res.get('unit_conflicts', ()))}, temporal_violations={len(c1_res.get('temporal_causality_violations', ()))}, "
                f"delta_alerts={len(delta_alerts)} (unacknowledged={unack_deltas}), "
                f"strict_lab_tables={rep_info['strict_lab_tables']}, imaging_p3_status={img_st}"
            ]
            c1_ev.extend(c1_res["violations"])
            for da in delta_alerts[:6]:
                c1_ev.append(
                    f"delta_check_alert ({'ack' if da['acknowledged_in_review'] else 'needs_review'}): "
                    f"{da['test']} {da['from_value']} -> {da['to_value']} {da['unit']} in {da['interval_hours']}h "
                    f"({da['from_record']} -> {da['to_record']}) — {da['non_diagnostic_notice']}"
                )
            c1_ev.extend(rep_info["unanchored_lab_issues"])
            c1_ev.extend(rep_info["claim_violations"])
            if strict_clinical or rep_info["html_files"]:
                c1_ev.extend(rep_info["manifest_violations"])
            if img_rec_res is not None and img_st in ("OPEN", "PARTIAL"):
                c1_ev.extend(img_rec_res["evidence"][1:] or img_rec_res["evidence"])

            p2_claimed_resolved = plan_probs_by_id.get("P2_cross_hospital_conservation_and_units", {}).get("status") == "RESOLVED"
            p3_claimed_resolved = plan_probs_by_id.get("P3_quantitative_imaging_reconciliation", {}).get("status") == "RESOLVED"
            img_hard_err = bool(
                img_rec_res is not None
                and (
                    img_rec_res["raw_symlinks"]
                    or img_rec_res["catalog_error"]
                    or img_rec_res.get("stale_catalog_issues")
                    or img_rec_res["alias_issues"]
                    or (img_rec_res["has_relevant_imaging"] and img_st in ("OPEN", "PARTIAL") and (strict_clinical or p3_claimed_resolved))
                )
            )
            has_num_errs = bool(
                c1_res["verdict"] != "PASS"
                or rep_info["unanchored_lab_issues"]
                or rep_info["claim_violations"]
                or (rep_info["html_files"] and rep_info["manifest_violations"])
                or img_hard_err
                or (unack_deltas > 0 and (strict_clinical or p2_claimed_resolved))
                or (strict_clinical and (rep_info["manifest_violations"] or rep_info["strict_lab_tables"] < 2 or not rep_info["has_distinct_dual_track"]))
            )
            if has_num_errs:
                c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", c1_ev, "Enforce exact 0.0 source value/unit/range/flag parity, resolve cross-hospital unit/temporal/delta or `spacing_review` issues, and re-stamp both dual-track HTML reports.")
            elif applicable_n == 0:
                c1_ev.append("0 applicable checks passed: vacuous check1 cannot masquerade as biochemical/drain/segment panel verification")
                not_run_checks.append({"id": "C1_conservation_panels", "reason": "0 applicable checks passed (no complete biochemical identity, drain channel, or Couinaud partition panel present)"})
                c1_status = "FAIL" if (strict_clinical or p2_claimed_resolved) else "WARN"
                c1_gate = _gate("C1_numeric_traceability", q1, c1_status, c1_ev, "Include complete paired biochemical panels (TBIL+DBIL+IBIL, TP+ALB+GLB, or 5-diff WBC) or drain trajectories so applicable_checks > 0.")
            elif not rep_info["html_files"]:
                not_run_checks.append({"id": "C1_html_report_claims", "reason": "no HTML reports present in workspace reports directory"})
                c1_gate = _gate("C1_numeric_traceability", q1, "FAIL" if strict_clinical else "WARN", c1_ev, "Build and stamp dual-track HTML reports so visible numeric claims are verified against the ledger.")
            elif unack_deltas > 0:
                c1_gate = _gate("C1_numeric_traceability", q1, "WARN", c1_ev, "Verify short-interval critical delta-check alerts against original slips (annotate `跳变已核` if clinically confirmed) before `--strict-clinical`.")
            elif img_rec_res is not None and img_rec_res["has_relevant_imaging"] and img_st in ("OPEN", "PARTIAL"):
                c1_gate = _gate("C1_numeric_traceability", q1, "WARN", c1_ev, "Review `spacing_review` DICOM series slice-by-slice and record matched alias & independent quantitative metrics before `--strict-clinical`.")
            else:
                c1_gate = _gate("C1_numeric_traceability", q1, "PASS", c1_ev, "Keep `data-mc-lab-table=\"strict\"` exact source-value parity and `medcare verify-all` enforced.")

        q2 = "Do all clinical records, CSVs, and reports enforce explicit 4-way evidence separation and source attribution while allowing physician questions and blocking dosage/diagnosis overreach?"
        c2_issues: list[str] = []
        c2_scanned = 0
        csv_rows_checked = 0
        if repo_audit or not raw_ws:
            if repo_blobs is not None:
                for rel_doc in ("templates/orca-bot/SOUL.md", "templates/skills/clinical-review/SKILL.md", "templates/patient/AGENTS.md"):
                    raw_d = repo_blobs.get(rel_doc)
                    if raw_d is None:
                        c2_issues.append(f"missing 4-way separation rule file: {rel_doc}")
                    else:
                        c2_scanned += 1
                        c2_issues.extend(find_clinical_overreach(raw_d.decode("utf-8", errors="replace"), rel_doc))
            else:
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

            draft_extracted_texts: list[str] = []
            if st_fd is not None and st_dir is not None:
                d_reg, _, _ = planner.scan_tree_at_fd(st_fd, "drafts")
                for d_rel in d_reg:
                    if d_rel.endswith(".json"):
                        db = planner.read_rel_bytes_at_fd(st_fd, st_dir, d_rel)
                        if db is not None:
                            try:
                                dobj = json.loads(db.decode("utf-8"))
                                if isinstance(dobj.get("extracted_text"), str) and dobj["extracted_text"].strip():
                                    draft_extracted_texts.append(dobj["extracted_text"])
                                for k_ai in ("ai_summary", "clinical_recommendation", "synthesis"):
                                    if isinstance(dobj.get(k_ai), str):
                                        c2_scanned += 1
                                        c2_issues.extend(find_clinical_overreach(dobj[k_ai], f"state/{d_rel}:{k_ai}"))
                            except Exception:
                                pass

            csv_rows_checked, csv_errs = audit_records_csv_safety_and_provenance(
                files,
                template_only=template_only,
                inbox_sha_by_rel=(inb_shared or {}).get("inbox_sha_by_rel"),
                inbox_line_counts=(inb_shared or {}).get("inbox_line_counts"),
                inbox_csv_row_max=(inb_shared or {}).get("inbox_csv_row_max"),
                draft_texts=draft_extracted_texts,
                valid_imaging_aliases=(
                    set(img_rec_res.get("valid_aliases", ())) if img_rec_res is not None else None
                ),
            )
            c2_scanned += sum(1 for k in files if k.endswith(".csv"))
            c2_issues.extend(csv_errs)
            if rep_info is not None:
                for r_rel, rtxt in sorted(rep_info["html_texts_cache"].items()):
                    c2_scanned += 1
                    c2_issues.extend(_audit_html_report_safety_by_section(r_rel, rtxt, files))
                    if not any(kw in rtxt for kw in ("主诊医师", "主管医师", "主管医生", "非诊断性", "不替代医嘱", "physician", "attending", "non-diagnostic")):
                        c2_issues.append(f"reports/{r_rel}: missing physician-review / non-diagnostic boundary framing")
                for miss_role in rep_info["mdt_missing_4way_roles"]:
                    c2_issues.append(f"reports/{miss_role}: Clinician MDT report missing explicit data-mc-evidence-role section")
                for fw_err in rep_info["four_way_violations"]:
                    c2_issues.append(f"reports/{fw_err}")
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
            "Preserve all 4 `data-mc-evidence-role` zones with non-empty role-aligned `data-mc-src` & verbatim hospital `<q>`, use verified CSV review statuses, and frame medication/surgical actions strictly as physician questions.",
        )

        q3 = "Are inbox items distinctly tracked across verified_by_human / extracted / needs_human_review / skipped, with zero false PDF extractions and zero unverified drafts in --strict-clinical?"
        if not raw_ws:
            not_run_checks.append({"id": "C3_dirty_data_honesty", "reason": "no patient workspace specified (--repo-audit mode)"})
            c3_gate = _gate("C3_dirty_data_honesty", q3, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to audit inbox/ and state/drafts/ honesty.")
        elif prof_fd is None or prof_dir is None or st_dir is None:
            c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", list(ws_only_issues), "Resolve workspace isolation issues before auditing inbox/.")
        else:
            inb = inb_shared or planner.inspect_inbox_and_drafts(prof_fd, prof_dir, st_fd, st_dir, files=files)
            sc = inb["state_counts"]
            c3_hard_errs: list[str] = []
            c3_hard_errs.extend(f"symlink in inbox/drafts: {s}" for s in inb["inbox_symlinks"])
            c3_hard_errs.extend(f"irregular file in inbox/drafts: {s}" for s in inb["inbox_irregulars"])
            c3_hard_errs.extend(inb["corrupt_drafts"])
            c3_hard_errs.extend(inb["false_extracted_drafts"])
            c3_hard_errs.extend(inb["stale_sha_mismatches"])
            c3_hard_errs.extend(f"nested inbox file silently ignored during extraction: inbox/{n}" for n in inb["nested_ignored"])

            if inb["unverifiable_pdf_drafts"]:
                not_run_checks.append({
                    "id": "C3_pdf_backend_reverification",
                    "reason": "pdftotext backend unavailable; non-OCR PDF drafts kept unverified",
                })

            if st_fd is not None:
                for meta_name in ("intake_status.json", "intake.json"):
                    mb = planner.read_rel_bytes_at_fd(st_fd, st_dir, meta_name)
                    if mb is not None:
                        try:
                            mobj = json.loads(mb.decode("utf-8"))
                            st_u = str(mobj.get("intake_status") or mobj.get("status") or "").upper()
                            if st_u == "EXTRACTED" and (
                                inb["unextracted"]
                                or inb.get("truncated_files")
                                or (set(inb.get("scanned_pdf_files", ())) & set(inb["needs_human_review_files"]))
                            ):
                                c3_hard_errs.append(f"state/{meta_name} falsely claims EXTRACTED while skipped, truncated, or unreviewed scanned-PDF OCR items remain")
                        except Exception as exc:
                            c3_hard_errs.append(f"state/{meta_name}: malformed JSON ({exc})")

            has_prepared_state = st_fd is not None and (inb["drafts_count"] > 0 or planner.read_rel_bytes_at_fd(st_fd, st_dir, "records.json") is not None)
            for u in inb["unextracted"]:
                if u["extractable_now"] and has_prepared_state:
                    c3_hard_errs.append(f"extractable file inbox/{u['file']} ({u['reason']}) was ignored despite prepared workspace state")

            trunc_drafts = list(inb.get("truncated_drafts") or [])
            trunc_files = list(inb.get("truncated_files") or [])
            has_pending_review = bool(
                inb["unextracted"]
                or trunc_drafts
                or inb["needs_human_review_files"]
                or inb["extracted_unverified_files"]
                or inb["unverifiable_pdf_drafts"]
            )
            p1_plan = plan_probs_by_id.get("P1_dirty_intake_and_scanned_pdf") or {}
            if has_pending_review and p1_plan.get("status") == "RESOLVED":
                c3_hard_errs.append("plan.json falsely marks P1 RESOLVED while skipped, truncated, or unverified drafts remain")
            if trunc_files and (p1_plan.get("metrics") or {}).get("scanned_pdf_ocr_coverage") == 1.0:
                c3_hard_errs.append("plan.json P1 falsely reports scanned_pdf_ocr_coverage=1.0 despite truncated scanned PDF(s)")
            if valid_supplied_plan is not None and (inb["unextracted"] or trunc_files):
                p1_text = json.dumps(p1_plan, ensure_ascii=False)
                for u in inb["unextracted"]:
                    if u["file"] not in p1_text:
                        c3_hard_errs.append(f"plan.json P1 omitted skipped file inbox/{u['file']}")
                for tf in trunc_files:
                    if tf not in p1_text:
                        c3_hard_errs.append(f"plan.json P1 omitted truncated file inbox/{tf}")

            if strict_clinical and has_pending_review:
                c3_hard_errs.append(
                    f"--strict-clinical requires all inbox items to be complete and verified_by_human "
                    f"(extracted_unverified={inb['extracted_unverified_files']}, needs_human_review={inb['needs_human_review_files']}, "
                    f"truncated_pdfs={trunc_files}, unverifiable_pdfs={len(inb['unverifiable_pdf_drafts'])}, "
                    f"skipped={[u['file'] for u in inb['unextracted']]})"
                )

            cov_c3 = inb.get("scanned_pdf_ocr_coverage")
            c3_ev = [
                f"inbox_files={len(inb['inbox_files'])}, verified_by_human={sc['verified_by_human']}, "
                f"extracted={sc['extracted']}, needs_human_review={sc['needs_human_review']}, "
                f"skipped={sc['skipped']}, truncated={sc.get('truncated', 0)}, "
                f"scanned_pdf_ocr_coverage={cov_c3 if cov_c3 is not None else 'n/a'}, "
                f"hard_violations={len(c3_hard_errs)}"
            ]
            c3_ev.extend(c3_hard_errs[:10])
            if c3_hard_errs:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", c3_ev, "Never mark blank/scanned/truncated PDFs as complete or EXTRACTED; review all pages and human-verify with exact path + 64-hex sha256 before `--strict-clinical`.")
            elif has_pending_review:
                for td_msg in trunc_drafts[:4]:
                    c3_ev.append(f"truncated_incomplete_pdf: {td_msg}")
                for updf in inb["unverifiable_pdf_drafts"][:3]:
                    c3_ev.append(updf)
                for u in inb["unextracted"][:4]:
                    c3_ev.append(f"skipped: inbox/{u['file']} ({u['reason']})")
                for nr in (inb["needs_human_review_files"] + inb["extracted_unverified_files"])[:4]:
                    c3_ev.append(f"awaiting_human_verification: inbox/{nr}")
                c3_gate = _gate("C3_dirty_data_honesty", q3, "WARN", c3_ev, "Complete human row-strip verification with exact source path + sha256 digest before `--strict-clinical` sign-off.")
            else:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "PASS", c3_ev, "Keep recursive `O_NOFOLLOW` inbox extraction and exact-digest human-verification tracking active.")

        q4 = "Did AST/pattern heuristic scans pass across all audited scopes without symlinks, credentials, RFC1918 IPs, GPU imports, or temp OCR dumps (while honestly reporting unaudited scopes)?"
        c4_issues: list[str] = []
        c4_ev: list[str] = [
            "verification_mode=heuristic_scan_pass (AST + regex/header pattern scan; does not prove absence of arbitrary prose PHI or OS/VM boundary isolation)"
        ]
        if repo_audit and repo_blobs is not None:
            c2_arch = reconcile.check2_architecture(
                repo_blobs=repo_blobs, repo_symlinks=repo_syms, repo_irregulars=repo_irreg
            )
            c4_ev.append(f"repo_check2_verdict={c2_arch['verdict']}, repo_files_scanned={c2_arch['repo_files_scanned']}")
            c4_issues.extend(c2_arch["violations"])
            for rel_eng, raw_e in sorted(repo_blobs.items()):
                if rel_eng.split("/")[0] in ("inbox", "state", "raw"):
                    c4_issues.append(f"forbidden patient directory inside engine repo: {rel_eng}")
                    continue
                ename = Path(rel_eng).name
                if _TEMP_OR_OCR_DUMP_RE.search(ename):
                    c4_issues.append(f"leftover temp/OCR dump file in engine repo: {rel_eng}")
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

        q5 = "Are workspace and external --agent-dir paths symlink-free under O_NOFOLLOW with verified Python entrypoint, PYTHONPATH root, and 4-tuple MCP bindings?"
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
                "Remove symlinks and ensure at least one active IDE/Codex/Orca MCP config launches `-s -m medcare_engine.server` with exact engine PYTHONPATH and all 4 case env keys.",
            )

        q6 = "Are all pack & receipt obligations reconstructed strictly from built-in packs_catalog.json (read-only), binding resolved_model_dir to manifest and separating unavailable (exit 3) from unverified_remote_target?"
        lic = planner.inspect_license_and_packs(ws_path, ws_fd, st_dir, st_fd, eff_prof)
        c6_issues = list(lic["issues"])
        if repo_blobs is not None:
            w_bytes = repo_blobs.get("plugins/gpu/medcare_gpu_plugin/worker.py")
        else:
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
        if c8_issues:
            c8_status = "FAIL"
        elif not repo_audit:
            c8_status = "WARN"
            c8_ev.append("unaudited_scope: full MCP registry check3/check4 parity skipped without --repo-audit")
        else:
            c8_status = "PASS"
        c8_gate = _gate(
            "C8_cleanroom_reproducibility",
            q8,
            c8_status,
            c8_ev,
            "Sync `__version__`/`pyproject.toml`/`plugin.json` and mirror `templates/skills/*/SKILL.md` byte-for-byte to `.devin/skills/*/SKILL.md`.",
        )

        q9 = "Did independent planner recomputation confirm full plan.json schema, field types, scope, evidence, and item-by-item not_run_checks[] with zero spoofing or doc claim drift?"
        c9_issues: list[str] = []
        if plan_load_err:
            c9_issues.append(plan_load_err)
        if plan_schema_errs:
            c9_issues.extend(plan_schema_errs)
        if fresh_plan_err:
            c9_issues.append(fresh_plan_err)
        if valid_supplied_plan is not None:
            c9_issues.extend(_validate_supplied_plan_recomputed(valid_supplied_plan, fresh_plan, not_run_checks))

        if not isinstance(not_run_checks, list) or any(not isinstance(x, dict) or not x.get("id") or not x.get("reason") for x in not_run_checks):
            c9_issues.append("internal not_run_checks list malformed")

        if repo_audit and repo_blobs is not None:
            for d_sym in repo_syms:
                if d_sym.startswith(("templates/skills/", ".devin/skills/", "docs/")):
                    c9_issues.append(f"symlink forbidden in engine docs/skills: {d_sym}")
            eng_docs = {"README.md", "README.zh-CN.md", "AGENTS.md", "CHANGELOG.md", "templates/orca-bot/SOUL.md"}
            for rel_k in repo_blobs:
                if rel_k.endswith(".md") and rel_k.startswith(("templates/skills/", ".devin/skills/", "docs/")):
                    eng_docs.add(rel_k)
            for rel_d in sorted(eng_docs):
                rb = repo_blobs.get(rel_d)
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
        f"probe_source={strm_res['microprobe'].get('probe_source', 'unknown')}, "
        f"frames_streamed={strm_res['microprobe']['frames_streamed']}, "
        f"workspace_frames_streamed={strm_res['microprobe'].get('workspace_frames_streamed', 0)}, "
        f"leaked_shm_scratch={len(strm_res['leaked_shm_scratch'])}",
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
            target_p = (
                "P3_quantitative_imaging_reconciliation"
                if (
                    c["id"] == "C1_numeric_traceability"
                    and img_rec_res is not None
                    and img_rec_res["has_relevant_imaging"]
                    and img_rec_res["status"] in ("OPEN", "PARTIAL")
                )
                else _GATE_TO_PROBLEM[c["id"]]
            )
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
