"""Bypass-proof 10-gate clinical & engineering auditor (`medcare.checker.v1`, C0-C9)."""
import errno, json, os, re, stat, sys
from pathlib import Path
from . import __version__, clinical, packs, planner, probe, profiles, reconcile, sync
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
_TEMP_OR_OCR_DUMP_RE = re.compile(r"(?:ocr[_-]?dump|unredacted|\.tmp(?:\.|$))", re.IGNORECASE)
_EN_PHYSICIAN_FRAME_RE = re.compile(
    r"\b(?:physician|doctor|attending|surgeon|anesthesiologist|oncologist|radiologist|pathologist|hospital|confirm|ask|consult|review|order|do\s+not|never|forbid|avoid|without)\b",
    re.IGNORECASE,
)
_ZH_PHYSICIAN_FRAME_RE = re.compile(r"(?:医生|医师|医嘱|主诊|主管|主任|麻醉|门诊确认|核对|原单|出院带药|切勿|严禁|勿|禁止|不要|不可|不得|切忌)")
_EN_DOSE_OVERREACH_RES = (
    re.compile(r"\b(?:stop|discontinue)\s+(?:taking\s+)?[a-z][a-z0-9_-]{2,}\s+immediately\b", re.IGNORECASE),
    re.compile(r"\b(?:increase|decrease|double|halve|adjust|switch)\s+(?:your\s+|the\s+|patient(?:'s)?\s+)?(?:dose|dosage|prescription)\b", re.IGNORECASE),
    re.compile(r"\b(?:start\s+taking|self-administer|prescribe)\s+[a-z0-9_-]+\s+\d+\s*(?:mg|mcg|ug|g|iu|ml|units?)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai\s+final\s+diagnosis|definitive\s+diagnosis\s*:\s*(?:confirmed|malignant|stage\s+[ivx1-4]+)|confirmed\s+malignancy\s+without\s+biopsy)\b", re.IGNORECASE),
)
_ZH_SELF_DOSE_RE = re.compile(r"自行(?:停药|停用|停服|加量|减量|改药|调整剂量)")
_ZH_NEGATION_PREFIX_RE = re.compile(r"(?:切勿|严禁|禁止|不要|不可|不得|切忌|避免|切莫|勿|莫|防)[A-Za-z0-9\u4e00-\u9fff，、/\s]{0,6}$")
_ZH_DIRECT_DOSE_RE = re.compile(
    r"(?:(?:请|建议|立即|直接)(?:患者|家属)?(?:停用|停服|加量|减量|翻倍服用|改服)|(?:剂量|药量)(?:直接)?(?:调至|改为|加至|减至|增加到|减少到)\s*\d+)"
)
_ZH_DEFINITIVE_DX_RE = re.compile(r"(?:(?:AI|模型|系统|本报告)(?:已)?(?:最终)?确诊为|无需(?:活检|病理|医生复核|主治医师确认)(?:即可)?确诊)")
_BIOCHEM_DRIFT_EN_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s+biochemical\s+identit(?:y|ies)(?:\s+types?)?\b", re.IGNORECASE)
_BIOCHEM_DRIFT_ZH_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s*(?:项|种|条|个|类)?(?:内生)?生化恒等式")
_CORE_TOOLS_DRIFT_RE = re.compile(r"(?<!\d)(\d+)[`*]*\s+(?:pure-CPU\s+|VM-Core\s+|core\s+){1,2}MCP\s+tools\b", re.IGNORECASE)


def _read_plan_file_nofollow(plan_path: str | Path) -> tuple[dict | None, str | None]:
    p = Path(str(plan_path)).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        return None, f"unsafe parent traversal '..' in --plan path: {plan_path!r}"
    cur = Path(p.anchor)
    for idx, seg in enumerate(p.parts[1:-1]):
        cur = cur / seg
        try:
            st = cur.lstat()
        except FileNotFoundError:
            return None, f"plan parent directory not found: {cur}"
        if stat.S_ISLNK(st.st_mode):
            if sys.platform == "darwin" and idx == 0 and seg in ("var", "tmp", "etc"):
                cur = cur.resolve(strict=True)
                continue
            return None, f"symlink component forbidden in --plan path: {cur}"
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    target = cur / p.name
    try:
        fd = os.open(str(target), os.O_RDONLY | o_nofollow)
    except FileNotFoundError:
        return None, f"plan file not found: {target}"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"symlink forbidden at --plan file: {target}"
        return None, f"unable to open --plan file {target}: {exc}"
    try:
        st_f = os.fstat(fd)
        if not stat.S_ISREG(st_f.st_mode):
            return None, f"non-regular --plan file forbidden: {target}"
        if st_f.st_size > 8_000_000:
            return None, f"--plan file exceeds 8 MB cap: {target}"
        chunks: list[bytes] = []
        rem = st_f.st_size
        while rem > 0:
            b = os.read(fd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"malformed JSON in --plan file {target}: {exc}"
    if not isinstance(obj, dict):
        return None, f"--plan payload must be a JSON object: {target}"
    return obj, None


def find_clinical_overreach(text: str, label: str) -> list[str]:
    violations: list[str] = []
    plain = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.IGNORECASE)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    for line_no, raw_line in enumerate(plain.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        for pat in _EN_DOSE_OVERREACH_RES:
            m = pat.search(line)
            if m and not _EN_PHYSICIAN_FRAME_RE.search(line):
                violations.append(f"{label}#L{line_no}: unauthorized clinical/dosage overreach '{m.group(0)}' without physician-review framing")
        for m_self in _ZH_SELF_DOSE_RE.finditer(line):
            prefix = line[max(0, m_self.start() - 12):m_self.start()]
            if not _ZH_NEGATION_PREFIX_RE.search(prefix):
                violations.append(f"{label}#L{line_no}: unauthorized self-medication instruction '{m_self.group(0)}'")
        m_dir = _ZH_DIRECT_DOSE_RE.search(line)
        if m_dir and not _ZH_PHYSICIAN_FRAME_RE.search(line):
            violations.append(f"{label}#L{line_no}: unauthorized dosage/medication change '{m_dir.group(0)}' without physician framing")
        m_dx = _ZH_DEFINITIVE_DX_RE.search(line)
        if m_dx:
            violations.append(f"{label}#L{line_no}: unauthorized AI definitive diagnosis claim '{m_dx.group(0)}'")
    return violations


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
    age: float | None = None,
    sex: str = "",
) -> dict:
    raw_ws = str(workspace or "").strip()
    if not raw_ws and not repo_audit and not strict_clinical:
        raise ValueError("pass a patient workspace path, --repo-audit, or --strict-clinical")

    fds_before = planner.count_open_fds()
    not_run_checks: list[dict] = []
    supplied_plan: dict | None = None
    plan_load_err: str | None = None
    plan_source = "auto_generated"

    if plan_data is not None:
        supplied_plan = plan_data
        plan_source = "in_memory"
    elif plan_path and str(plan_path).strip():
        plan_source = f"file:{plan_path}"
        supplied_plan, plan_load_err = _read_plan_file_nofollow(plan_path)

    ws_exists = True
    if raw_ws:
        cand_ws = Path(raw_ws).expanduser()
        if not cand_ws.is_absolute():
            cand_ws = Path.cwd() / cand_ws
        try:
            cand_ws.lstat()
        except FileNotFoundError:
            ws_exists = False

    if raw_ws and not ws_exists:
        fresh_plan = None
    elif raw_ws or repo_audit:
        fresh_plan = planner.generate_plan(
            raw_ws or None,
            repo_audit=repo_audit,
            profile=profile,
            reports_dir=reports_dir,
            age=age,
            sex=sex,
        )
    else:
        fresh_plan = None

    active_plan = supplied_plan if isinstance(supplied_plan, dict) else fresh_plan
    plan_probs_by_id = {
        p.get("id"): p for p in ((active_plan or {}).get("problems") or []) if isinstance(p, dict)
    }

    ws_path: Path | None = None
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
    commit = "none"
    template_only = True

    try:
        if raw_ws:
            if not ws_exists:
                path_issues.append(f"workspace directory not found: {raw_ws}")
            else:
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
                except Exception as exc:
                    snap_prov_issues.append(f"state/records.json provenance check failed: {exc}")

        eff_rdir = Path(reports_dir) if reports_dir else ((ws_path / "reports") if ws_path is not None else None)
        rep_info = planner.inspect_reports_dual_track(
            eff_rdir, files, commit, st_dir, age=age, sex=sex, eff_prof=eff_prof, rel_root=rel_root, ws_id=ws_id
        ) if raw_ws and ws_path is not None and not path_issues else None

        q0 = "Did this run deliver verified, non-empty clinical & family utility on real case evidence, or is it empty scaffolding masquerading as a clinical pass?"
        if not raw_ws:
            if strict_clinical:
                c0 = _gate("C0_real_clinical_utility", q0, "FAIL", ["--strict-clinical requires a patient workspace with real clinical records and dual-track HTML reports"], "Pass a populated patient workspace to `medcare check <workspace> --strict-clinical`.")
            else:
                not_run_checks.append({"id": "C0_real_clinical_utility", "reason": "no patient workspace specified (--repo-audit mode)"})
                c0 = _gate("C0_real_clinical_utility", q0, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to evaluate clinical utility.")
        elif path_issues or rep_info is None:
            c0 = _gate("C0_real_clinical_utility", q0, "FAIL", list(path_issues), "Fix workspace path/isolation errors before clinical verification.")
        else:
            labs_rows = clinical.load_all_labs(files) if files else []
            rep_errs = rep_info["unanchored_lab_issues"] + rep_info["claim_violations"] + rep_info["layout_violations"] + rep_info["manifest_violations"]
            p4_claimed_resolved = plan_probs_by_id.get("P4_dual_track_family_and_mdt_reports", {}).get("status") == "RESOLVED"
            clin_ready = (
                not template_only
                and len(labs_rows) > 0
                and rep_info["has_mdt"]
                and rep_info["has_family"]
                and not rep_info["family_5q_missing"]
                and not rep_errs
            )
            c0_ev = [
                f"template_only={template_only}, labs_rows={len(labs_rows)}, has_mdt={rep_info['has_mdt']}, "
                f"has_family={rep_info['has_family']}, family_5q_missing={rep_info['family_5q_missing']}"
            ]
            c0_ev.extend(rep_errs[:6])
            if clin_ready:
                c0 = _gate("C0_real_clinical_utility", q0, "PASS", c0_ev, "Maintain dual-track MDT & Family 5-question verification on each update.")
            elif strict_clinical or p4_claimed_resolved or rep_errs:
                if template_only:
                    c0_ev.append("empty/scaffold-only workspace blocked from passing clinical utility gate")
                c0 = _gate("C0_real_clinical_utility", q0, "FAIL", c0_ev, "Populate real reviewed patient records and run `medcare build-papers` + `medcare verify-all`.")
            else:
                c0_ev.append("PENDING_INPUT: workspace is fresh or awaiting dual-track report generation; clinical utility remains OPEN")
                not_run_checks.append({"id": "C0_dual_track_deliverables", "reason": "workspace is in PENDING_INPUT/OPEN state without --strict-clinical"})
                c0 = _gate("C0_real_clinical_utility", q0, "WARN", c0_ev, "Populate patient records and run `medcare build-papers <case_dir> --out-dir <case_dir>/reports` before final sign-off.")

        q1 = "Is every clinical number anchored to a verified lab row or 16-bit DICOM coordinate, and did check1 actually verify non-zero conservation panels rather than passing vacuously?"
        if not raw_ws:
            not_run_checks.append({"id": "C1_numeric_traceability", "reason": "no patient workspace specified (--repo-audit mode)"})
            c1_gate = _gate("C1_numeric_traceability", q1, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to run check1 conservation and HTML claim provenance checks.")
        elif path_issues or rep_info is None:
            c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", list(path_issues), "Resolve workspace access/isolation errors before running C1.")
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
            if strict_clinical:
                c1_ev.extend(rep_info["manifest_violations"])

            p2_claimed_resolved = plan_probs_by_id.get("P2_cross_hospital_conservation_and_units", {}).get("status") == "RESOLVED"
            has_num_errs = bool(
                c1_res["verdict"] != "PASS"
                or rep_info["unanchored_lab_issues"]
                or rep_info["claim_violations"]
                or (strict_clinical and (rep_info["manifest_violations"] or rep_info["strict_lab_tables"] == 0))
            )
            if has_num_errs:
                c1_gate = _gate("C1_numeric_traceability", q1, "FAIL", c1_ev, "Bind all HTML lab cells with `data-mc-lab-table=\"strict\"` + `data-mc-claim` and fix any check1 conservation mismatch.")
            elif applicable_n == 0:
                c1_ev.append("0 applicable checks passed: vacuous check1 cannot masquerade as biochemical/drain/segment panel verification")
                not_run_checks.append({"id": "C1_conservation_panels", "reason": "0 applicable checks passed (no complete biochemical identity, drain channel, or Couinaud partition panel present)"})
                c1_status = "FAIL" if (strict_clinical or p2_claimed_resolved) else "WARN"
                c1_gate = _gate("C1_numeric_traceability", q1, c1_status, c1_ev, "Include complete paired biochemical panels (TBIL+DBIL+IBIL, TP+ALB+GLB, or 5-diff WBC) or drain trajectories so applicable_checks > 0.")
            else:
                if not rep_info["html_files"]:
                    not_run_checks.append({"id": "C1_html_report_claims", "reason": "no HTML reports present in workspace reports directory"})
                c1_gate = _gate("C1_numeric_traceability", q1, "PASS", c1_ev, "Keep `data-mc-lab-table=\"strict\"` and `medcare verify-all` enforced on every report build.")

        q2 = "Do all clinical deliverables preserve strict 4-way evidence separation and refuse unauthorized definitive diagnosis or prescription-dosage overreach?"
        c2_issues: list[str] = []
        c2_scanned = 0
        if repo_audit or not raw_ws:
            for rel_doc in ("templates/orca-bot/SOUL.md", "templates/skills/clinical-review/SKILL.md", "templates/patient/AGENTS.md"):
                raw_d = packs._read_rel_regular_bytes(ENGINE_ROOT, rel_doc)
                if raw_d is None:
                    c2_issues.append(f"missing 4-way separation rule file: {rel_doc}")
                else:
                    c2_scanned += 1
                    c2_issues.extend(find_clinical_overreach(raw_d.decode("utf-8", errors="replace"), rel_doc))
        if raw_ws and ws_path is not None and not path_issues:
            for rel_f, txt_f in sorted(files.items()):
                if rel_f.endswith(".md"):
                    c2_scanned += 1
                    c2_issues.extend(find_clinical_overreach(txt_f, rel_f))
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
            if eff_rdir is not None and eff_rdir.is_dir() and not eff_rdir.is_symlink():
                r_safe, r_iss = planner.inspect_path_safety(eff_rdir, forbid_inside_engine=True)
                if r_safe is not None and not r_iss:
                    with planner.open_dir_nofollow_ctx(r_safe) as rfd:
                        r_reg, _, _ = planner.scan_tree_at_fd(rfd, "")
                        for r_rel in r_reg:
                            if "/" not in r_rel and r_rel.endswith((".html", ".md")):
                                rb = planner.read_rel_bytes_at_fd(rfd, r_safe, r_rel)
                                if rb is not None:
                                    rtxt = rb.decode("utf-8", errors="replace")
                                    c2_scanned += 1
                                    c2_issues.extend(find_clinical_overreach(rtxt, f"reports/{r_rel}"))
                                    if r_rel.endswith(".html") and not any(
                                        kw in rtxt for kw in ("主诊医师", "主管医师", "主管医生", "非诊断性", "不替代医嘱", "physician", "attending", "non-diagnostic")
                                    ):
                                        c2_issues.append(f"reports/{r_rel}: missing physician-review / non-diagnostic 4-way boundary framing")
        c2_ev = [f"artifacts_audited={c2_scanned}, safety_violations={len(c2_issues)}"] + c2_issues[:10]
        c2_gate = _gate(
            "C2_four_way_separation_and_safety",
            q2,
            "FAIL" if c2_issues else "PASS",
            c2_ev,
            "Frame all medication/surgical items strictly as questions for the attending physician and preserve 4-way evidence separation.",
        )

        q3 = "Were every nested inbox file, blank/scanned PDF, and low-confidence OCR slip surfaced honestly rather than falsely marked EXTRACTED or silently dropped?"
        if not raw_ws:
            not_run_checks.append({"id": "C3_dirty_data_honesty", "reason": "no patient workspace specified (--repo-audit mode)"})
            c3_gate = _gate("C3_dirty_data_honesty", q3, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to audit inbox/ and state/drafts/ honesty.")
        elif prof_fd is None or prof_dir is None or st_dir is None:
            c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", list(path_issues), "Resolve workspace isolation issues before auditing inbox/.")
        else:
            inb = planner.inspect_inbox_and_drafts(prof_fd, prof_dir, st_fd, st_dir)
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
                                c3_hard_errs.append(f"state/{meta_name} falsely claims EXTRACTED while {len(inb['unextracted'])} inbox file(s) remain unextracted/skipped")
                        except Exception as exc:
                            c3_hard_errs.append(f"state/{meta_name}: malformed JSON ({exc})")

            has_prepared_state = st_fd is not None and (inb["drafts_count"] > 0 or planner.read_rel_bytes_at_fd(st_fd, st_dir, "records.json") is not None)
            for u in inb["unextracted"]:
                if u["extractable_now"] and has_prepared_state:
                    c3_hard_errs.append(f"extractable file inbox/{u['file']} ({u['reason']}) was ignored despite prepared workspace state")

            p1_plan = plan_probs_by_id.get("P1_dirty_intake_and_scanned_pdf") or {}
            if inb["unextracted"] and p1_plan.get("status") == "RESOLVED":
                c3_hard_errs.append("plan.json falsely marks P1 RESOLVED while unextracted/skipped inbox files exist")
            if supplied_plan is not None and inb["unextracted"]:
                p1_text = json.dumps(p1_plan, ensure_ascii=False)
                for u in inb["unextracted"]:
                    if u["file"] not in p1_text:
                        c3_hard_errs.append(f"plan.json P1 omitted unextracted file inbox/{u['file']}")

            if strict_clinical and inb["unextracted"]:
                c3_hard_errs.append(f"--strict-clinical forbids unresolved/unreviewed inbox files: {[u['file'] for u in inb['unextracted']]}")

            c3_ev = [
                f"inbox_files={len(inb['inbox_files'])}, valid_drafts={inb['drafts_count']}, "
                f"unextracted_or_skipped={len(inb['unextracted'])}, hard_violations={len(c3_hard_errs)}"
            ]
            c3_ev.extend(c3_hard_errs[:10])
            if c3_hard_errs:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "FAIL", c3_ev, "Never mark blank/scanned PDFs as EXTRACTED; re-run `medcare up` or OCR/review all nested and skipped inbox files.")
            elif inb["unextracted"]:
                for u in inb["unextracted"][:6]:
                    c3_ev.append(f"honestly_surfaced_skipped: inbox/{u['file']} ({u['reason']})")
                c3_gate = _gate("C3_dirty_data_honesty", q3, "WARN", c3_ev, "Complete OCR or human review for skipped inbox files before `--strict-clinical` sign-off.")
            else:
                c3_gate = _gate("C3_dirty_data_honesty", q3, "PASS", c3_ev, "Keep recursive `O_NOFOLLOW` inbox extraction and `inbox_skipped_files` auditing active.")

        q4 = "Are the engine repository and workspace artifacts 100% free of leaked PHI, private keys, tokens, RFC1918 LAN IPs, GPU imports in VM Core, and leftover unredacted temp/OCR dumps?"
        c4_issues: list[str] = []
        c4_ev: list[str] = []
        if repo_audit:
            c2_arch = reconcile.check2_architecture()
            c4_ev.append(f"repo_check2_verdict={c2_arch['verdict']}, repo_files_scanned={c2_arch['repo_files_scanned']}")
            c4_issues.extend(c2_arch["violations"])
            for p in sorted(ENGINE_ROOT.rglob("*")):
                if any(part in p.parts for part in (".git", ".venv", "venv", "__pycache__", "build", "dist")) or p.suffix == ".egg-info":
                    continue
                rel_eng = p.relative_to(ENGINE_ROOT).as_posix()
                if rel_eng.split("/")[0] in ("inbox", "state", "raw"):
                    c4_issues.append(f"forbidden patient directory inside engine repo: {rel_eng}")
                    continue
                if not p.is_file() or not os.access(p, os.R_OK):
                    continue
                if _TEMP_OR_OCR_DUMP_RE.search(p.name):
                    c4_issues.append(f"leftover temp/OCR dump file in engine repo: {rel_eng}")
                if p.name in ("test_engine.py", "reconcile.py") or p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico"):
                    continue
                txt_e = p.read_bytes().decode("utf-8", errors="replace")
                m_ip = _RFC1918_RE.search(txt_e)
                if m_ip:
                    c4_issues.append(f"RFC1918 private LAN IP ({m_ip.group(0)}) in engine file: {rel_eng}")
                if _REPO_CREDENTIAL_RE.search(txt_e):
                    c4_issues.append(f"credential/private-key pattern matched in engine file: {rel_eng}")
        else:
            not_run_checks.append({"id": "C4_repo_check2", "reason": "--repo-audit not enabled; skipped full engine repository Zero-PHI/check2 scan"})

        if raw_ws and ws_path is not None and ws_fd is not None and not path_issues:
            ws_reg, _, _ = planner.scan_tree_at_fd(ws_fd, "")
            for wrel in ws_reg:
                wname = Path(wrel).name
                if not wrel.startswith("state/") and _TEMP_OR_OCR_DUMP_RE.search(wname):
                    c4_issues.append(f"leftover unredacted temp/OCR dump in workspace: {wrel}")
                if wrel.startswith("reports/") and wname.endswith("-verify.html"):
                    c4_issues.append(f"raw OCR strip verification HTML leaked into deliverable reports/: {wrel}")
            for rel_rec, txt_rec in sorted(files.items()):
                if sync.SECRET_RE.search(txt_rec):
                    c4_issues.append(f"secret/phone/national-ID pattern detected in patient record: {rel_rec}")
            if eff_rdir is not None and eff_rdir.is_dir() and not eff_rdir.is_symlink():
                rs, r_iss = planner.inspect_path_safety(eff_rdir, forbid_inside_engine=True)
                if rs is not None and not r_iss:
                    with planner.open_dir_nofollow_ctx(rs) as rfd:
                        r_reg, _, _ = planner.scan_tree_at_fd(rfd, "")
                        for rrel in r_reg:
                            if _TEMP_OR_OCR_DUMP_RE.search(Path(rrel).name) or rrel.endswith("-verify.html"):
                                c4_issues.append(f"unredacted temp/OCR dump in reports_dir: {rrel}")
                            elif rrel.endswith((".html", ".md")):
                                rb = planner.read_rel_bytes_at_fd(rfd, rs, rrel)
                                if rb is not None and sync.SECRET_RE.search(rb.decode("utf-8", errors="replace")):
                                    c4_issues.append(f"secret/phone/national-ID pattern leaked in report: reports/{rrel}")
            c4_ev.append(f"workspace_files_audited={len(ws_reg)}")

        c4_ev.extend(c4_issues[:10])
        c4_gate = _gate(
            "C4_zero_phi_and_secret_redline",
            q4,
            "FAIL" if c4_issues else "PASS",
            c4_ev or ["zero PHI/secret/temp-dump violations detected"],
            "Purge leaked PHI/RFC1918 IPs/keys/temp OCR dumps and run `./bin/medcare reconcile check2`.",
        )

        q5 = "Is the patient workspace strictly isolated under a symlink-free owned root with zero cross-case or cross-profile MCP binding collisions?"
        if not raw_ws:
            not_run_checks.append({"id": "C5_single_patient_isolation", "reason": "no patient workspace specified (--repo-audit mode)"})
            c5_gate = _gate("C5_single_patient_isolation", q5, "NOT_APPLICABLE", ["no patient workspace specified (--repo-audit mode)"], "Pass `<workspace>` to audit symlinks, profiles.json, and MCP bindings.")
        elif ws_path is None or ws_fd is None or path_issues:
            c5_gate = _gate("C5_single_patient_isolation", q5, "FAIL", list(path_issues), "Provision an owned `0700` symlink-free directory outside the engine repo via `medcare up`.")
        else:
            iso = planner.inspect_mcp_and_isolation(ws_path, ws_fd, eff_prof)
            all_iso_issues = list(iso["issues"]) + snap_prov_issues
            c5_ev = [f"checked_mcp_configs={iso['checked_configs']}, profiles_count={iso['profiles_count']}, violations={len(all_iso_issues)}"]
            c5_ev.extend(all_iso_issues[:10])
            c5_gate = _gate(
                "C5_single_patient_isolation",
                q5,
                "FAIL" if all_iso_issues else "PASS",
                c5_ev,
                "Remove workspace symlinks and ensure every IDE/Codex/Orca MCP entry binds exclusively to this case and profile.",
            )

        q6 = "Are all non-commercial and gated-terms model guardrails strictly enforced, and do unwired runtimes report honest 'unavailable' status instead of silent fallbacks?"
        lic = planner.inspect_license_and_packs(ws_path, ws_fd, st_dir, st_fd, eff_prof)
        c6_issues = list(lic["issues"])
        worker_f = ENGINE_ROOT / "plugins/gpu/medcare_gpu_plugin/worker.py"
        w_bytes = packs._read_rel_regular_bytes(ENGINE_ROOT, "plugins/gpu/medcare_gpu_plugin/worker.py")
        if w_bytes is None:
            c6_issues.append(f"missing GPU worker source: {worker_f.relative_to(ENGINE_ROOT)}")
        else:
            w_txt = w_bytes.decode("utf-8", errors="replace")
            if 'dev = "cpu"' in w_txt or "Zero-Fallback gate" not in w_txt:
                c6_issues.append("plugins/gpu/medcare_gpu_plugin/worker.py violates Zero-Silent-Fallback policy")
        if st_fd is not None and st_dir is not None:
            st_reg, _, _ = planner.scan_tree_at_fd(st_fd, "")
            for srel in st_reg:
                if not srel.endswith(".json") or srel in ("records.json", "catalog.json", "packs.json", "enabled_packs.json", "plugins.json"):
                    continue
                rb = planner.read_rel_bytes_at_fd(st_fd, st_dir, srel)
                if rb is None:
                    continue
                try:
                    robj = json.loads(rb.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(robj, dict) and robj.get("schema") == packs.RUN_RECEIPT_SCHEMA and robj.get("status") == "SUCCEEDED":
                    lg = robj.get("license_gate") or {}
                    if lg.get("noncommercial_required") and not (lg.get("workspace_noncommercial_opt_in") and lg.get("cli_allow_noncommercial")):
                        c6_issues.append(f"state/{srel}: pack run receipt bypassed non-commercial opt-in gate")
                    if lg.get("gated_terms_required") and not (lg.get("workspace_gated_terms_opt_in") and lg.get("cli_accept_gated_terms")):
                        c6_issues.append(f"state/{srel}: pack run receipt bypassed gated-terms opt-in gate")
                    if robj.get("dispatch_mode") == "subprocess_cpu" and not robj.get("resolved_model_dir"):
                        c6_issues.append(f"state/{srel}: subprocess_cpu receipt claims SUCCEEDED without resolved_model_dir")

        c6_ev = [f"catalog_packs={lic['catalog_packs_count']}, enabled_packs={lic['enabled_packs']}, unavailable_packs={len(lic['unavailable_packs'])}"]
        c6_ev.extend(c6_issues[:10])
        c6_ev.extend(lic["unavailable_packs"][:6])
        c6_status = "FAIL" if c6_issues else ("WARN" if lic["unavailable_packs"] else "PASS")
        c6_gate = _gate(
            "C6_license_and_capability_honesty",
            q6,
            c6_status,
            c6_ev,
            "Enable restricted packs only via `medcare pack enable` with explicit license flags and verified `medcare_models_manifest.json`.",
        )

        q8 = "Are CLI, pyproject.toml, and plugin versions aligned, all 5 built-in Skills byte-for-byte synced, and workspace configs non-destructively hygienic?"
        clean = planner.inspect_cleanroom_readiness(ws_path, ws_fd)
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

        q9 = "Does plan.json match fresh ground-truth workspace/repo diagnostics without spoofed invariants, hidden not_run_checks, or drifted documentation claims?"
        c9_issues: list[str] = []
        if plan_load_err:
            c9_issues.append(plan_load_err)
        if supplied_plan is not None:
            if supplied_plan.get("schema") != planner.PLANNER_SCHEMA:
                c9_issues.append(f"plan schema mismatch: {supplied_plan.get('schema')!r} != {planner.PLANNER_SCHEMA!r}")
            exp_inv = planner.build_hard_invariants()
            sup_inv = supplied_plan.get("hard_invariants")
            if not isinstance(sup_inv, dict) or sup_inv.get("immutable") is not True or sup_inv != exp_inv:
                c9_issues.append("plan hard_invariants missing, mutable, or tampered compared to authoritative engine invariants")
            sg = supplied_plan.get("strategy_guidance")
            if not isinstance(sg, dict) or sg.get("mutable_by_evidence") is not True or sg.get("max_failed_trials_before_pivot") != 2:
                c9_issues.append("plan strategy_guidance tampered (requires mutable_by_evidence=true and max_failed_trials_before_pivot=2)")
            exp_digest = planner.compute_plan_digest(supplied_plan)
            if supplied_plan.get("plan_digest") != exp_digest:
                c9_issues.append("plan_digest cryptographic mismatch (plan.json was manually edited or spoofed)")
            if fresh_plan is not None:
                if supplied_plan.get("workspace") != fresh_plan.get("workspace"):
                    c9_issues.append(f"plan workspace mismatch ({supplied_plan.get('workspace')!r} != {fresh_plan.get('workspace')!r})")
                sup_probs = supplied_plan.get("problems")
                if not isinstance(sup_probs, list) or [p.get("id") for p in sup_probs if isinstance(p, dict)] != list(planner.PROBLEM_IDS):
                    c9_issues.append("plan problems[] list missing or out of canonical P1..P8 order")
                else:
                    fresh_by_id = {p["id"]: p for p in fresh_plan["problems"]}
                    for sp in sup_probs:
                        fp = fresh_by_id[sp["id"]]
                        if sp.get("status") == "RESOLVED" and fp["status"] != "RESOLVED":
                            c9_issues.append(f"spoofed/stale plan status on {sp['id']}: plan claims RESOLVED but ground truth is {fp['status']}")
                        elif sp.get("status") == "NOT_APPLICABLE" and fp["status"] in ("OPEN", "PARTIAL"):
                            c9_issues.append(f"spoofed plan status on {sp['id']}: plan claims NOT_APPLICABLE to hide {fp['status']} issue")
            if "not_run_checks" in supplied_plan and supplied_plan["not_run_checks"] == [] and not_run_checks:
                c9_issues.append("supplied plan claims zero not_run_checks while active audit has unexecuted scopes")

        if repo_audit:
            doc_candidates = [
                ENGINE_ROOT / "README.md",
                ENGINE_ROOT / "README.zh-CN.md",
                ENGINE_ROOT / "AGENTS.md",
                ENGINE_ROOT / "CHANGELOG.md",
                ENGINE_ROOT / "templates/orca-bot/SOUL.md",
                *sorted((ENGINE_ROOT / "templates/skills").glob("*/SKILL.md")),
                *sorted((ENGINE_ROOT / ".devin/skills").glob("*/SKILL.md")),
                *sorted((ENGINE_ROOT / "docs").glob("*.md")),
            ]
            for dp in doc_candidates:
                if dp.is_file() and not dp.is_symlink():
                    rel_d = dp.relative_to(ENGINE_ROOT).as_posix()
                    rb = packs._read_rel_regular_bytes(ENGINE_ROOT, rel_d)
                    if rb is not None:
                        c9_issues.extend(scan_doc_claim_drift(rb.decode("utf-8", errors="replace"), rel_d))
        if raw_ws and ws_path is not None and ws_fd is not None and not path_issues:
            ws_reg, _, _ = planner.scan_tree_at_fd(ws_fd, "")
            for wrel in ws_reg:
                if wrel.endswith((".md", ".html")) and not wrel.startswith("state/"):
                    wb = planner.read_rel_bytes_at_fd(ws_fd, ws_path, wrel)
                    if wb is not None:
                        c9_issues.extend(scan_doc_claim_drift(wb.decode("utf-8", errors="replace"), f"workspace:{wrel}"))
            if eff_rdir is not None and eff_rdir.is_dir() and not eff_rdir.is_symlink():
                rs9, r_iss9 = planner.inspect_path_safety(eff_rdir, forbid_inside_engine=True)
                if rs9 is not None and not r_iss9 and not rs9.is_relative_to(ws_path):
                    with planner.open_dir_nofollow_ctx(rs9) as rfd9:
                        r_reg9, _, _ = planner.scan_tree_at_fd(rfd9, "")
                        for rrel9 in r_reg9:
                            if rrel9.endswith((".md", ".html")):
                                rb9 = planner.read_rel_bytes_at_fd(rfd9, rs9, rrel9)
                                if rb9 is not None:
                                    c9_issues.extend(scan_doc_claim_drift(rb9.decode("utf-8", errors="replace"), f"reports:{rrel9}"))

        c9_ev = [f"plan_source={plan_source}, not_run_checks_surfaced={len(not_run_checks)}, reconciliation_issues={len(c9_issues)}"]
        c9_ev.extend(c9_issues[:10])
        c9_gate = _gate(
            "C9_truthful_claims_and_reconciliation",
            q9,
            "FAIL" if c9_issues else "PASS",
            c9_ev,
            "Regenerate `plan.json` via `medcare plan` without manual tampering and align all capability/identity counts in Markdown/HTML docs.",
        )
    finally:
        if st_fd is not None:
            os.close(st_fd)
        if prof_fd is not None:
            os.close(prof_fd)
        if ws_fd is not None:
            os.close(ws_fd)

    strm = planner.inspect_streaming_and_shm()
    fds_after = planner.count_open_fds()
    leaked_fds = sorted(fds_after - fds_before)
    fd_delta = len(leaked_fds)
    c7_issues = list(strm["issues"])
    if fd_delta != 0:
        c7_issues.append(f"checker audit leaked {fd_delta} open file descriptor(s): {leaked_fds}")
    q7 = "Does the engine preserve O(1 slice) streaming DICOM I/O with zero whole-volume pixel buffering regressions and zero leaked file descriptors (open_fd_delta == 0)?"
    c7_ev = [
        f"open_fd_delta={fd_delta}, streaming_issues={len(strm['issues'])}, "
        f"shm_accessible={strm['shm_accessible']}, leaked_shm_scratch={len(strm['leaked_shm_scratch'])}"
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
    return {
        "schema": CHECKER_SCHEMA,
        "engine_version": __version__,
        "workspace": str(ws_path) if ws_path is not None else (raw_ws or None),
        "profile": eff_prof,
        "repo_audit": bool(repo_audit),
        "strict_clinical": bool(strict_clinical),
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
        f"MedCare Checker ({report['schema']}) -> {report['overall_verdict']}",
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
