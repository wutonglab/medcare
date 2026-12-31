"""Hospital Department Multi-Bed Case Sandbox Router, Tamper-Evident Hash-Chained Audit Log,
Morning Ward-Round Dashboard, and Standardized 16:9 MDT Conference Slide Deck Generator."""
import datetime, hashlib, html as html_lib, json, os, re
from pathlib import Path
from . import cli, clinical, oncology_icu, sync

_CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


def _append_audit_log(ward_dir: Path, action: str, case_id: str = "", details: dict | None = None) -> dict:
    log_file = ward_dir / "audit_chain.jsonl"
    prev_hash = "0" * 64
    seq = 1
    if log_file.exists():
        lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last = json.loads(lines[-1])
            prev_hash = last["entry_hash"]
            seq = int(last["seq"]) + 1
    payload = dict(
        seq=seq,
        ts_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        actor_uid=os.getuid(),
        action=action,
        case_id=case_id,
        details=details or {},
        prev_hash=prev_hash,
    )
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    payload["entry_hash"] = hashlib.sha256(canon).hexdigest()
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    os.chmod(log_file, 0o600)
    return payload


def verify_audit_chain(ward_dir: Path) -> dict:
    log_file = ward_dir / "audit_chain.jsonl"
    if not log_file.exists():
        return {"valid": True, "entries": 0}
    prev = "0" * 64
    lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for idx, ln in enumerate(lines, 1):
        rec = json.loads(ln)
        if rec.get("seq") != idx or rec.get("prev_hash") != prev:
            raise ValueError(f"audit_chain broken at seq {idx}")
        saved_hash = rec.pop("entry_hash")
        expect_hash = hashlib.sha256(json.dumps(rec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if saved_hash != expect_hash:
            raise ValueError(f"audit_chain hash tamper detected at seq {idx}")
        prev = saved_hash
    return {"valid": True, "entries": len(lines), "head_hash": prev}


def init_ward(ward_dir: str | Path, department_name: str = "肝胆胰外科中心") -> dict:
    wdir = Path(ward_dir).resolve()
    wdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(wdir, 0o700)
    cases_dir = wdir / "cases"
    cases_dir.mkdir(mode=0o700, exist_ok=True)
    meta_f = wdir / "ward.json"
    if not meta_f.exists():
        meta_f.write_text(json.dumps({"department": department_name, "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(meta_f, 0o600)
    entry = _append_audit_log(wdir, "ward_init", details={"department": department_name})
    return {"ward_dir": str(wdir), "department": department_name, "audit_head": entry["entry_hash"]}


def add_case(ward_dir: str | Path, case_id: str, bed_label: str = "") -> dict:
    wdir = Path(ward_dir).resolve(strict=True)
    if not _CASE_ID_RE.match(case_id):
        raise ValueError("case_id must match [A-Za-z0-9_-]{1,48}")
    cdir = wdir / "cases" / case_id
    res = cli.cmd_init(cli.argparse.Namespace(patient_dir=str(cdir), orca_bot_dir="", server_name=f"medcare_{case_id}"))
    os.chmod(cdir, 0o700)
    (cdir / "case_meta.json").write_text(json.dumps({"case_id": case_id, "bed_label": bed_label or case_id}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    entry = _append_audit_log(wdir, "case_add", case_id=case_id, details={"bed_label": bed_label or case_id})
    return {"case_id": case_id, "case_dir": str(cdir), "audit_seq": entry["seq"], **res}


def verify_ward_isolation(ward_dir: str | Path) -> dict:
    """Verify strict 0700 directory isolation, intact hash-chained audit log, and zero cross-bed DICOM PatientID collision."""
    wdir = Path(ward_dir).resolve(strict=True)
    if wdir.stat().st_mode & 0o077:
        raise PermissionError("ward root must be mode 0700")
    audit_res = verify_audit_chain(wdir)
    cases_dir = wdir / "cases"
    seen_dicom_identities: dict[tuple, str] = {}
    checked_cases = []
    if cases_dir.is_dir():
        for cdir in sorted(cases_dir.iterdir()):
            if not cdir.is_dir() or cdir.name.startswith("."):
                continue
            if cdir.is_symlink() or (cdir.stat().st_mode & 0o077):
                raise PermissionError(f"case sandbox {cdir.name} must be non-symlink mode 0700")
            state_dir = cdir / "state"
            if state_dir.is_dir():
                for aud in sorted(state_dir.glob("*.audit")):
                    batch = json.loads(aud.read_bytes())
                    for ident in batch.get("report", {}).get("identities", []):
                        key = tuple(ident)
                        if key in seen_dicom_identities and seen_dicom_identities[key] != cdir.name:
                            raise ValueError(f"CRITICAL cross-case DICOM identity collision between {seen_dicom_identities[key]} and {cdir.name}")
                        seen_dicom_identities[key] = cdir.name
            checked_cases.append(cdir.name)
    _append_audit_log(wdir, "verify_isolation", details={"cases_checked": len(checked_cases)})
    return {"isolated": True, "cases_checked": checked_cases, "audit": audit_res}


def _compute_local_digest(pdir: Path, paths: list[str]) -> tuple[str, dict]:
    from . import profiles as prof_mod
    records = {}
    h = hashlib.sha256()
    for p in paths:
        fp = prof_mod.assert_no_symlinks_in_relpath(pdir, p)
        blob = fp.read_bytes()
        if sync.allowed(p):
            sync.validate(p, blob)
        records[p] = blob.decode("utf-8")
        h.update(p.encode() + b"\0" + blob + b"\0")
    return "local-" + h.hexdigest()[:34], records


def _load_case_context(cdir: Path, records_json: str = "", profile: str | None = None) -> tuple[str, dict, str | None, str, str, Path]:
    from . import profiles as prof_mod
    repo_root = sync.patient_root(cdir)
    ws_id = prof_mod.workspace_id_for(repo_root)
    git_clean = False
    git_commit = ""
    if (repo_root / ".git").exists():
        try:
            if not sync.git(repo_root, "status", "--porcelain", "-z"):
                git_clean = True
                git_commit = sync.head(repo_root)
        except Exception:
            git_clean = False
    if git_clean:
        eff_profile, rel_root = prof_mod.resolve_profile_in_git(
            repo_root, git_commit, profile, reject_untracked_disk_manifest=True
        )
        pdir = prof_mod.resolve_rel_root(repo_root, rel_root)
    else:
        eff_profile, pdir = prof_mod.resolve_profile(repo_root, profile)
        rel_root = "." if pdir == repo_root else pdir.relative_to(repo_root).as_posix()

    if records_json:
        from . import reconcile
        rj = Path(records_json)
        if rj.is_symlink():
            raise ValueError(f"symlink forbidden: {rj}")
        d = json.loads(reconcile._read_bytes_cli(rj).decode("utf-8"))
        prof_mod.verify_snapshot_profile(
            d, eff_profile, str(rj),
            expected_profile_root=rel_root,
            expected_workspace_id=ws_id,
        )
        if eff_profile is not None and "workspace_id" not in d:
            raise ValueError(f"snapshot {rj} missing workspace_id provenance for profile {eff_profile!r}")
        snap_commit = str(d["commit"])
        if snap_commit.startswith("local-"):
            exp_local, disk_files = _compute_local_digest(pdir, sync.docs_on_disk(pdir))
            if snap_commit != exp_local or d["files"] != disk_files:
                raise ValueError(f"snapshot {rj} content/digest does not match patient workspace {repo_root}")
        else:
            if not (repo_root / ".git").exists():
                raise ValueError(f"snapshot {rj} references Git commit {snap_commit[:12]} not present in non-Git workspace")
            try:
                sync.git(repo_root, "cat-file", "-e", snap_commit + "^{commit}")
            except Exception as exc:
                raise ValueError(f"snapshot {rj} commit {snap_commit[:12]} does not belong to workspace {repo_root}") from exc
            c_prof, c_rel_root = prof_mod.resolve_profile_in_git(repo_root, snap_commit, eff_profile)
            c_prefix = "" if c_rel_root == "." else (c_rel_root + "/")
            c_files = {
                p: sync.git(repo_root, "show", snap_commit + ":" + c_prefix + p).decode("utf-8")
                for p in sync.docs_in_git(repo_root, snap_commit, prefix=c_prefix)
            }
            if c_prof != eff_profile or c_rel_root != rel_root or d["files"] != c_files:
                raise ValueError(f"snapshot {rj} files do not match commit {snap_commit[:12]} for patient {eff_profile or 'legacy'}")
        return snap_commit, d["files"], eff_profile, rel_root, ws_id, pdir

    snap_state = prof_mod.default_state_dir(repo_root, eff_profile, pdir)
    snap = prof_mod.assert_no_symlinks_in_relpath(snap_state, "records.json") if snap_state.exists() else (snap_state / "records.json")
    if snap.is_symlink():
        raise ValueError(f"symlink forbidden: {snap}")
    if snap.is_file():
        d = json.loads(snap.read_text(encoding="utf-8"))
        prof_mod.verify_snapshot_profile(
            d, eff_profile, str(snap),
            expected_profile_root=rel_root,
            expected_workspace_id=(ws_id if eff_profile is not None else None),
        )
        if eff_profile is not None and "workspace_id" not in d:
            raise ValueError(f"snapshot {snap} missing workspace_id provenance for profile {eff_profile!r}")
        return d["commit"], d["files"], eff_profile, rel_root, ws_id, pdir

    if git_clean:
        rel_prefix = "" if rel_root == "." else (rel_root + "/")
        git_files = {
            p: sync.git(repo_root, "show", git_commit + ":" + rel_prefix + p).decode("utf-8")
            for p in sync.docs_in_git(repo_root, git_commit, prefix=rel_prefix)
        }
        return git_commit, git_files, eff_profile, rel_root, ws_id, pdir

    paths = sync.docs_on_disk(pdir)
    return (
        "working-tree",
        {p: prof_mod.assert_no_symlinks_in_relpath(pdir, p).read_text(encoding="utf-8") for p in paths},
        eff_profile,
        rel_root,
        ws_id,
        pdir,
    )


def _load_case_files(cdir: Path, records_json: str = "", profile: str | None = None) -> tuple[str, dict]:
    commit, files, _, _, _, _ = _load_case_context(cdir, records_json=records_json, profile=profile)
    return commit, files


def build_ward_round_board_html(ward_dir: str | Path, out_html: str | Path) -> dict:
    """Generate a Hospital Department Morning Ward-Round Risk-Ranked Dashboard HTML across all active sandboxes."""
    wdir = Path(ward_dir).resolve(strict=True)
    verify_ward_isolation(wdir)
    wmeta = json.loads((wdir / "ward.json").read_text(encoding="utf-8")) if (wdir / "ward.json").is_file() else {"department": "肝胆胰外科中心"}
    cases_dir = wdir / "cases"
    cards = []

    for cdir in sorted(cases_dir.iterdir()) if cases_dir.is_dir() else []:
        if not cdir.is_dir() or cdir.name.startswith("."):
            continue
        cmeta = json.loads((cdir / "case_meta.json").read_text(encoding="utf-8")) if (cdir / "case_meta.json").is_file() else {"case_id": cdir.name, "bed_label": cdir.name}
        commit, files = _load_case_files(cdir)
        if "records/labs/results.csv" not in files:
            continue
        cov = clinical.clinical_overview(files, commit)
        onc = oncology_icu.oncology_icu_overview(files, commit)

        all_alerts = (
            [{"src": "药安", **a} for a in cov.get("drug_lab_safety_alerts", [])] +
            [{"src": "引流", "severity": a["severity"], "rule": a["rule"], "findings": [a["finding"]]} for a in cov.get("postop_drain_surveillance", {}).get("surveillance_alerts", [])] +
            [{"src": "感染", "severity": a["severity"], "rule": a["rule"], "findings": [a["finding"]]} for a in onc.get("infection_stewardship", {}).get("stewardship_alerts", [])] +
            [{"src": "重症", "severity": a["severity"], "rule": a["rule"], "findings": [a["finding"]]} for a in onc.get("icu_organ_and_metabolic_support", {}).get("icu_alerts", [])]
        )
        crit_n = sum(1 for a in all_alerts if a.get("severity") == "critical")
        high_n = sum(1 for a in all_alerts if a.get("severity") == "high")
        mod_n = sum(1 for a in all_alerts if a.get("severity") == "moderate")
        rank_score = crit_n * 100 + high_n * 15 + mod_n * 3

        albi = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
        nutr = (cov["calculators"].get("nutrition_and_inflammation") or {}).get("latest") or {}
        drains = cov.get("postop_drain_surveillance", {}).get("drain_channels", [])
        drain_txt = "；".join(f"{d['tube']}: {d['latest']['effective_24h_or_peak_cum_ml']}mL" for d in drains if d.get("latest") and d["latest"].get("effective_24h_or_peak_cum_ml") is not None) or "—"

        cards.append(dict(
            rank_score=rank_score,
            case_id=cdir.name,
            bed=cmeta.get("bed_label", cdir.name),
            crit_n=crit_n,
            high_n=high_n,
            tbil=albi.get("tbil_umol_L", "—"),
            alb=albi.get("alb_g_L", "—"),
            albi_str=f"{albi.get('albi_score', '—')} ({albi.get('albi_grade', '')})" if albi else "—",
            pni=nutr.get("pni_onodera", "—"),
            kdigo=onc["icu_organ_and_metabolic_support"]["kdigo_aki_screen"]["status"],
            drain_txt=drain_txt,
            top_alerts=[(a["severity"], a["rule"], (a.get("findings") or [""])[0]) for a in all_alerts if a.get("severity") in ("critical", "high", "moderate")][:4],
        ))

    cards.sort(key=lambda x: (-x["rank_score"], x["bed"]))
    rows_tr = []
    for c in cards:
        badge_cls = "b-crit" if c["crit_n"] else ("b-high" if c["high_n"] else "b-ok")
        badge_txt = f"危急 {c['crit_n']} / 高危 {c['high_n']}" if (c["crit_n"] or c["high_n"]) else "平稳观察"
        al_items = "".join(f"<li><strong>[{html_lib.escape(sev.upper())}] {html_lib.escape(rl)}</strong>: {html_lib.escape(msg[:120])}</li>" for sev, rl, msg in c["top_alerts"])
        rows_tr.append(f"""
        <tr>
          <td><strong>{html_lib.escape(c['bed'])}</strong><br><span style="color:#64748b;font-size:11px">{html_lib.escape(c['case_id'])}</span></td>
          <td><span class="badge {badge_cls}">{badge_txt}</span></td>
          <td>TBil: <strong>{c['tbil']}</strong><br>Alb: {c['alb']} g/L<br>ALBI: {html_lib.escape(str(c['albi_str']))}</td>
          <td>PNI: <strong>{c['pni']}</strong><br>肾功: {html_lib.escape(c['kdigo'])}</td>
          <td>{html_lib.escape(c['drain_txt'])}</td>
          <td><ul style="margin:0;padding-left:15px;font-size:11.5px">{al_items or '<li>无活动性高危规则触发</li>'}</ul></td>
        </tr>""")

    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>{html_lib.escape(wmeta['department'])} · 晨交班危重风险分级查房看板</title>
<style>
  body {{ font-family: "Noto Sans CJK SC", "PingFang SC", sans-serif; background:#f1f5f9; color:#0f172a; margin:0; padding:20px; }}
  .head {{ background:#0c3559; color:#fff; padding:14px 20px; border-radius:8px; display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border-radius:8px; overflow:hidden; box-shadow:0 3px 12px rgba(0,0,0,0.07); font-size:12.5px; }}
  th, td {{ border:1px solid #cbd5e1; padding:8px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#e2e8f0; }}
  .badge {{ display:inline-block; padding:3px 8px; border-radius:4px; font-weight:700; font-size:11.5px; }}
  .b-crit {{ background:#fee2e2; color:#991b1b; border:1px solid #f87171; }}
  .b-high {{ background:#ffedd5; color:#9a3412; border:1px solid #fb923c; }}
  .b-ok {{ background:#dcfce7; color:#166534; }}
</style></head><body>
<div class="head">
  <div><h2 style="margin:0;font-size:18px">{html_lib.escape(wmeta['department'])} · 全科晨交班危重预警与引流动态总览</h2><div style="font-size:12px;opacity:0.85;margin-top:3px">各床位命名空间 0700 物理隔离 · 防串片校验通过 · 按危急度自动置顶</div></div>
  <div style="font-size:12.5px">在管病例数：<strong>{len(cards)}</strong></div>
</div>
<table>
  <thead><tr><th style="width:10%">床号 / ID</th><th style="width:11%">风险分级</th><th style="width:16%">肝功与储备</th><th style="width:14%">营养与肾功</th><th style="width:17%">最新各路引流</th><th>主任查房重点关注警报（确定性规则引擎输出）</th></tr></thead>
  <tbody>{''.join(rows_tr)}</tbody>
</table></body></html>"""
    out = Path(out_html).resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    os.chmod(out, 0o600)
    _append_audit_log(wdir, "build_round_board", details={"cases": len(cards), "out": str(out)})
    return {"html_path": str(out), "cases_ranked": len(cards), "critical_cases": sum(1 for c in cards if c["crit_n"] > 0)}


def build_mdt_deck_html(
    patient_dir: str | Path,
    out_html: str | Path,
    case_title: str = "肝胆胰疑难病例多学科联合讨论（MDT）结构化简报",
    age: float | None = None,
    sex: str = "",
    weight_kg: float | None = None,
    height_cm: float | None = None,
    records_json: str = "",
    imaging_token: str = "not_applicable",
    profile: str | None = None,
) -> dict:
    """Generate a standardized 16:9 widescreen Hospital MDT Conference Slide Deck HTML from a verified patient workspace."""
    pdir = sync.patient_root(patient_dir)
    commit, files, eff_prof, rel_root, ws_id, prof_dir = _load_case_context(
        pdir, records_json=records_json, profile=profile
    )
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    onc = oncology_icu.oncology_icu_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)

    ev_rows = "".join(
        f"<tr><td><strong>{html_lib.escape(e.get('date',''))}</strong></td><td>{html_lib.escape(e.get('event_type',''))}</td><td>{html_lib.escape(e.get('title',''))}</td><td>{html_lib.escape(e.get('details',''))}</td></tr>"
        for e in cov.get("events", [])[-8:]
    )
    from . import reconcile as rec_mod
    abn_rows_list = []
    for a in cov["lab_summary"]["latest_abnormals"][:12]:
        parsed_abn = clinical.parse_lab_value(a["raw"], a["unit"])
        if parsed_abn["value"] is not None:
            dec_abn = rec_mod._extract_source_decimal(a["raw"], float(parsed_abn["value"]))
            td_abn = (
                f"<td style='color:#991b1b;font-weight:700' data-mc-claim=\"lab_row:{html_lib.escape(a['record'])}\" "
                f"data-mc-val=\"{dec_abn}\" data-mc-src=\"{html_lib.escape(a['record'])}\" "
                f"data-mc-unit=\"{html_lib.escape(a['unit'])}\" data-mc-flag=\"{html_lib.escape(parsed_abn['flag'])}\">"
                f"{html_lib.escape(a['raw'])}</td>"
            )
        else:
            td_abn = f"<td style='color:#991b1b;font-weight:700'>{html_lib.escape(a['raw'])}</td>"
        abn_rows_list.append(
            f"<tr><td>{html_lib.escape(a['dt'])}</td><td><strong>{html_lib.escape(a['test'])}</strong></td>"
            f"{td_abn}<td>{html_lib.escape(a['unit'])}</td><td>{html_lib.escape(a.get('review',''))}</td></tr>"
        )
    abn_rows = "".join(abn_rows_list)
    exam_rows = "".join(
        f"<tr><td>{html_lib.escape(ex.get('date',''))}</td><td><strong>{html_lib.escape(ex.get('exam_type',''))}</strong></td><td>{html_lib.escape(ex.get('key_metrics',''))}</td><td>{html_lib.escape(ex.get('conclusion_verbatim',''))}</td></tr>"
        for ex in cov.get("specialist_exams", [])
    )

    vol_doc = files.get("records/updates/2026-12-21-3d-volumetry-and-v5-review.md") or ""
    vol_lines = [ln.strip() for ln in vol_doc.splitlines() if ln.strip().startswith("| **")][:7]
    vol_html = "<ul style='font-size:15px;line-height:1.55'>" + "".join(f"<li>{html_lib.escape(ln.strip('| '))}</li>" for ln in vol_lines) + "</ul>" if vol_lines else "<p>详见原始 DICOM 定量工作站或附加三维交互视图。</p>"

    albi_lat = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
    meld_lat = (cov["calculators"].get("meld_liver_severity") or {}).get("latest") or {}
    pni_lat = (cov["calculators"].get("nutrition_and_inflammation") or {}).get("latest") or {}
    renal = cov["calculators"].get("renal_and_dosing") or {}

    safety_lis = []
    for a in cov.get("drug_lab_safety_alerts", []):
        safety_lis.append(f"<li><strong>[{html_lib.escape(a['severity'].upper())} · {html_lib.escape(a['drug'] or '')}]</strong> {html_lib.escape(' '.join(a['findings']))}</li>")
    for a in cov.get("postop_drain_surveillance", {}).get("surveillance_alerts", []):
        safety_lis.append(f"<li><strong>[引流监护 · {html_lib.escape(a['rule'])}]</strong> {html_lib.escape(a['finding'])}</li>")
    for a in onc.get("infection_stewardship", {}).get("stewardship_alerts", []):
        safety_lis.append(f"<li><strong>[抗感染 · {html_lib.escape(a['rule'])}]</strong> {html_lib.escape(a['finding'])}</li>")

    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>{html_lib.escape(case_title)}</title>
<style>
  * {{ box-sizing:border-box; margin:0; padding:0; }}
  body {{ font-family:"Noto Sans CJK SC","PingFang SC","Microsoft YaHei",sans-serif; background:#0f172a; color:#0f172a; overflow:hidden; }}
  .deck {{ width:100vw; height:100vh; display:flex; align-items:center; justify-content:center; }}
  .slide {{
    display:none; width:min(96vw, 170.6vh); height:min(54vw, 96vh);
    background:#fff; border-radius:10px; padding:28px 36px;
    box-shadow:0 16px 48px rgba(0,0,0,0.45); flex-direction:column; justify-content:space-between; overflow-y:auto;
  }}
  .slide.active {{ display:flex; }}
  .s-head {{ border-bottom:3px solid #0c3559; padding-bottom:10px; display:flex; justify-content:space-between; align-items:flex-end; }}
  .s-head h1 {{ font-size:24px; color:#0c3559; }}
  .s-body {{ flex:1; padding:16px 0; overflow-y:auto; }}
  .s-foot {{ border-top:1px solid #cbd5e1; padding-top:8px; display:flex; justify-content:space-between; font-size:12.5px; color:#64748b; }}
  table {{ width:100%; border-collapse:collapse; font-size:13.5px; margin-top:6px; }}
  th, td {{ border:1px solid #cbd5e1; padding:6px 9px; text-align:left; }}
  th {{ background:#f1f5f9; color:#0c3559; }}
  .kpi-row {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:14px; }}
  .kpi {{ background:#eff6ff; border-top:4px solid #0c3559; padding:10px 14px; border-radius:6px; }}
  .kpi .k-lbl {{ font-size:12.5px; color:#475569; font-weight:700; }}
  .kpi .k-val {{ font-size:20px; color:#0c3559; font-weight:800; margin-top:3px; }}
  .nav {{ position:fixed; bottom:16px; right:24px; display:flex; gap:8px; z-index:20; }}
  .nav button {{ background:#2563eb; color:#fff; border:none; padding:7px 14px; border-radius:6px; font-weight:700; cursor:pointer; }}
  @media print {{
    body {{ background:#fff; overflow:visible; }}
    .deck {{ display:block; width:auto; height:auto; }}
    .slide {{ display:flex !important; width:100%; height:auto; page-break-after:always; box-shadow:none; }}
    .nav {{ display:none; }}
  }}
</style></head><body>
<div class="deck">
  <div class="slide active">
    <div class="s-head"><h1>1 / 4 · 病程时间轴与关键医疗事件总览</h1><span style="font-size:13px;color:#0f766e;font-weight:700">{html_lib.escape(case_title)}</span></div>
    <div class="s-body">
      <div class="kpi-row">
        <div class="kpi"><div class="k-lbl">检验数据规模</div><div class="k-val"><span data-mc-claim="derived:labs_total_rows" data-mc-claim-kind="derived" data-mc-val="{cov['lab_summary']['total_rows']}">{cov['lab_summary']['total_rows']}</span> 行 / {cov['lab_summary']['total_tracks']} 轨</div></div>
        <div class="kpi"><div class="k-lbl">最新 ALBI 肝储备</div><div class="k-val">{f'<span data-mc-claim="score:albi" data-mc-claim-kind="derived" data-mc-val="{albi_lat["albi_score"]}">{albi_lat["albi_score"]}</span>' if albi_lat.get('albi_score') is not None else '—'} ({albi_lat.get('albi_grade','—')})</div></div>
        <div class="kpi"><div class="k-lbl">MELD-Na / eGFR</div><div class="k-val">{meld_lat.get('meld_na','—')} / {f'<span data-mc-claim="score:egfr" data-mc-claim-kind="derived" data-mc-val="{renal["ckd_epi_2021_egfr_ml_min_173m2"]}">{renal["ckd_epi_2021_egfr_ml_min_173m2"]}</span>' if renal.get('ckd_epi_2021_egfr_ml_min_173m2') is not None else '—'}</div></div>
        <div class="kpi"><div class="k-lbl">Onodera PNI 营养指数</div><div class="k-val">{f'<span data-mc-claim="score:pni" data-mc-claim-kind="derived" data-mc-val="{pni_lat["pni_onodera"]}">{pni_lat["pni_onodera"]}</span>' if pni_lat.get('pni_onodera') is not None else '—'}</div></div>
      </div>
      <table><thead><tr><th style="width:14%">日期</th><th style="width:16%">事件类别</th><th style="width:28%">医疗里程碑</th><th>关键记录详情（区分院方原文与家属计划）</th></tr></thead><tbody>{ev_rows}</tbody></table>
    </div>
    <div class="s-foot"><span>快照锚点：commit={html_lib.escape(commit[:16])}</span><span>按键盘 ← / → 键切换幻灯片 · Ctrl+P 支持全套打印</span></div>
  </div>

  <div class="slide">
    <div class="s-head"><h1>2 / 4 · 专科检查基线与最新异常检验透视</h1><span style="font-size:13px;color:#475569">保留原单位、近似符(≈)与待核标记</span></div>
    <div class="s-body">
      <h3 style="color:#0c3559;margin-bottom:4px;font-size:16px">A. 心肺血管与超声专科检查摘要</h3>
      <table><thead><tr><th style="width:13%">日期</th><th style="width:18%">检查项目</th><th style="width:34%">客观定量指标</th><th>报告原文结论</th></tr></thead><tbody>{exam_rows}</tbody></table>
      <h3 style="color:#0c3559;margin:12px 0 4px;font-size:16px">B. 近期重点异常检验指标</h3>
      <table><thead><tr><th>采样时间</th><th>检验项目</th><th>记录结果</th><th>单位</th><th>核验状态</th></tr></thead><tbody>{abn_rows}</tbody></table>
    </div>
    <div class="s-foot"><span>第 2 / 4 页 · 检验与心肺功能基线</span><span>临床解读以主诊团队核实原单为准</span></div>
  </div>

  <div class="slide">
    <div class="s-head"><h1>3 / 4 · 多模态影像与三维器官/肝段定量摘要</h1><span style="font-size:13px;color:#0f766e">16-bit DICOM + 3D Segmentation + SimpleITK</span></div>
    <div class="s-body">
      <div style="background:#f8fafc;border-left:4px solid #0f766e;padding:12px 16px;border-radius:6px;margin-bottom:12px">
        <h3 style="color:#0c3559;margin-bottom:6px;font-size:16.5px">双模态三维体积与外科解剖核心测值（非诊断性算法辅助）</h3>
        {vol_html}
      </div>
      <p style="font-size:13.5px;color:#475569">注：肿瘤可切除性分级、血管外膜受累及虚拟切面须由肝胆胰外科与放射科专家结合院内 IQQA 平台、术中超声及冰冻病理最终确认。</p>
    </div>
    <div class="s-foot"><span>第 3 / 4 页 · 多模态定量影像与三维体积</span><span>配套文件：02-A4四页外科报告 &amp; 03-离线WebGL三维可旋转模型</span></div>
  </div>

  <div class="slide">
    <div class="s-head"><h1>4 / 4 · 围术期药理安全、引流监护与 MDT 讨论决策单</h1><span style="font-size:13px;color:#991b1b;font-weight:700">主动安全拦截与术后重症预案</span></div>
    <div class="s-body">
      <div style="background:#fef2f2;border:1px solid #fca5a5;border-left:5px solid #991b1b;padding:14px 18px;border-radius:6px">
        <h3 style="color:#991b1b;margin-bottom:8px;font-size:17px">确定性药-检交叉、营养与引流规则引擎预警项</h3>
        <ul style="padding-left:20px;font-size:14.5px;line-height:1.6">{''.join(safety_lis) or '<li>当前无高危药检冲突</li>'}</ul>
      </div>
    </div>
    <div class="s-foot"><span>第 4 / 4 页 · MDT 决策与围术期风险闭环</span><span>MedCare Department Assistant Engine v6</span></div>
  </div>
</div>
<div class="nav">
  <button onclick="go(-1)">◀ 上一页</button>
  <button onclick="go(1)">下一页 ▶</button>
  <button onclick="window.print()">打印讲义</button>
</div>
<script>
let cur = 0;
const slides = document.querySelectorAll('.slide');
function go(d) {{
  slides[cur].classList.remove('active');
  cur = (cur + d + slides.length) % slides.length;
  slides[cur].classList.add('active');
}}
window.addEventListener('keydown', e => {{
  if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') go(1);
  if (e.key === 'ArrowLeft' || e.key === 'PageUp') go(-1);
}});
</script></body></html>"""
    out = Path(out_html).resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    os.chmod(out, 0o600)
    if commit and commit != "working-tree":
        from . import profiles as prof_mod, reconcile
        p_st = prof_mod.default_state_dir(pdir, eff_prof, prof_dir)
        reconcile.stamp_html_report_manifest(
            out, report_id="mdt_deck_16x9", records_commit=commit, imaging_token=imaging_token,
            files=files, age=age, sex=sex, state_dir=str(p_st) if p_st.is_dir() else None,
            profile=eff_prof, profile_root=rel_root, workspace_id=ws_id,
        )
    return {"html_path": str(out), "slides": 4, "commit": commit}
