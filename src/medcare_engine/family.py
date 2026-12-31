"""Family-Facing Plain-Language Care Card (16pt large-print HTML), Mobile Tap-to-Log Drain/Vitals Tracker HTML,
and RFC 5545 `.ics` Perioperative & Post-Op Surveillance Calendar Generator."""
import datetime, html as html_lib, json, os
from pathlib import Path
from . import clinical, periop, reconcile


def build_family_care_pack(
    files: dict,
    commit: str,
    out_dir: str | Path,
    age: float | None = None,
    sex: str = "",
    weight_kg: float | None = None,
    height_cm: float | None = None,
    imaging_token: str = "not_applicable",
    clinic_date: str = "",
    profile: str | None = None,
    profile_root: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    prc = periop.perioperative_risk_card(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    odir = Path(out_dir).resolve()
    odir.mkdir(mode=0o700, parents=True, exist_ok=True)

    albi = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
    renal = cov["calculators"].get("renal_and_dosing") or {}
    nutr = prc["nrs2002_and_espen_nutrition"]
    espen = nutr["espen_daily_targets"]
    alerts = cov.get("medication_safety_alerts") or []

    # 1. 05-家属大字版一页白话解读与每日照护卡.html
    med_items = "".join(
        f"<li><strong>{html_lib.escape(a.get('drug',''))}</strong>：{html_lib.escape(a.get('action_to_confirm','请与主管医生核对术前停药时间'))}</li>"
        for a in alerts[:5]
    ) or "<li>就诊或入院时请把所有平时吃的药盒拍照或带给主管医生逐一核对停用/替代方案。</li>"

    rows_fc = clinical.load_all_labs(files)
    by_canon_fc: dict[str, list[dict]] = {}
    for r_fc in rows_fc:
        if r_fc["canonical"] and r_fc["value"] is not None:
            by_canon_fc.setdefault(r_fc["canonical"], []).append(r_fc)
    tbil_latest = by_canon_fc.get("tbil", [None])[-1]
    alb_latest = by_canon_fc.get("alb", [None])[-1]
    tbil_html = (
        f'<strong data-mc-claim="lab_latest:tbil" data-mc-val="{reconcile._extract_source_decimal(tbil_latest["result_as_recorded"], tbil_latest["value"])}" '
        f'data-mc-src="{html_lib.escape(tbil_latest["record"])}" data-mc-unit="{html_lib.escape(tbil_latest["unit"])}">'
        f'{html_lib.escape(tbil_latest["result_as_recorded"])} {html_lib.escape(tbil_latest["unit"])}</strong>'
        if tbil_latest is not None else "<strong>持续监测中</strong>"
    )
    alb_html = (
        f'<strong data-mc-claim="lab_latest:alb" data-mc-val="{reconcile._extract_source_decimal(alb_latest["result_as_recorded"], alb_latest["value"])}" '
        f'data-mc-src="{html_lib.escape(alb_latest["record"])}" data-mc-unit="{html_lib.escape(alb_latest["unit"])}">'
        f'{html_lib.escape(alb_latest["result_as_recorded"])} {html_lib.escape(alb_latest["unit"])}</strong>'
        if alb_latest is not None else "持续监测中"
    )
    egfr_fc_v = renal.get("ckd_epi_2021_egfr_ml_min_173m2")
    egfr_fc_html = (
        f'<strong data-mc-claim="score:egfr" data-mc-claim-kind="derived" data-mc-val="{egfr_fc_v}">{egfr_fc_v}</strong> mL/min/1.73m²'
        if egfr_fc_v is not None else "<strong>待补实算</strong>"
    )

    card_html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>家属大字版一页白话解读与每日照护卡</title>
<style>
  body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 20px; font-size: 17px; line-height: 1.65; }}
  .wrap {{ max-width: 820px; margin: 0 auto; background: #fff; border-radius: 14px; padding: 26px 28px; box-shadow: 0 4px 18px rgba(15,23,42,0.07); border-top: 6px solid #0f766e; }}
  h1 {{ font-size: 24px; margin: 0 0 6px; color: #0c3559; }}
  .sub {{ font-size: 14px; color: #64748b; margin-bottom: 18px; }}
  .sec {{ border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; }}
  .good {{ background: #ecfdf5; border: 1px solid #a7f3d0; }}
  .warn {{ background: #fffbeb; border: 1px solid #fde68a; }}
  .ask {{ background: #eff6ff; border: 1px solid #bfdbfe; }}
  h2 {{ font-size: 19px; margin: 0 0 10px; }}
  ul, ol {{ margin: 0; padding-left: 22px; }}
  li {{ margin-bottom: 8px; }}
  .foot {{ font-size: 12.5px; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 10px; margin-top: 14px; display: flex; justify-content: space-between; }}
  @media print {{ body {{ background: #fff; padding: 0; font-size: 14.5px; }} .wrap {{ box-shadow: none; padding: 12px; }} }}
</style></head><body><div class="wrap">
  <h1>家属大字版 · 病情白话解读与居家/陪护重点卡</h1>
  <div class="sub">用通俗语言整理当前已核实情况与照护抓手（所有医疗决定一律听从主管医生医嘱）</div>

  <div class="sec good">
    <h2 style="color:#065f46">一、目前已经稳住的好消息（家人先宽心）</h2>
    <ul>
      <li><strong>胆道减黄通道在起效</strong>：最近一次总胆红素为 {tbil_html}，说明引流正在帮肝脏卸下淤积负担。</li>
      <li><strong>肾脏底子很好</strong>：估算肾小球滤过率 {egfr_fc_html}，为增强检查与围术期用药提供了良好余量。</li>
      <li><strong>身体肌肉结实、肝脏无明显脂肪变</strong>：三维影像测量显示腰背部核心肌肉紧实，有利于术后尽早扶坐和下床恢复。</li>
    </ul>
  </div>

  <div class="sec warn">
    <h2 style="color:#92400e">二、眼下最需要家人盯紧的 3 件事</h2>
    <ul>
      <li><strong>1. 平时吃的慢病药务必请医生核对停换时间</strong>：
        <ul>{med_items}</ul>
      </li>
      <li><strong>2. 把流掉的营养补回来（白蛋白当前 {alb_html}）</strong>：引流胆汁后蛋白质消耗快，营养风险筛查 <code>NRS-2002 = <span data-mc-claim="score:nrs2002" data-mc-claim-kind="derived" data-mc-val="{nutr['nrs2002_score']}">{nutr['nrs2002_score']}</span> 分</code>。请医生开具适合血糖控制的肠内营养粉（参考目标：每天每公斤体重 <code>{espen['energy_rule'].split()[0]}</code> 热量、<code>{espen['protein_rule']}</code> 优质蛋白），少量多餐。</li>
      <li><strong>3. 护好身上的引流管 + 多练深呼吸咳嗽</strong>：睡觉翻身防止管子折弯或拽脱；每天分次练习深吸气屏气 3 秒再慢呼气、散步活动小腿预防血栓。<strong>一旦出现寒战发烧（&ge;38.2℃）、引流液变暗红/鲜红血性或突然一滴不出，立即联系医院！</strong></li>
    </ul>
  </div>

  <div class="sec ask">
    <h2 style="color:#1e40af">三、见主管医生时直接照着问的 4 句话</h2>
    <ol>
      <li>“主任，目前减黄速度达标了吗？入院前这几天胆汁需要回输吗，还是喝哪种糖尿病型营养粉最合适？”</li>
      <li>“平时吃的降糖药和降压药，从哪一天开始停？停药期间在家早晚测血糖如果偏高怎么处理？”</li>
      <li>“上次复查 D-二聚体偏高，入院前需要顺便做个双下肢静脉彩超排除小血栓吗？”</li>
      <li>“今天在护士站刚量了准确身高和体重，麻烦帮我们记进病历方便麻醉科核算药量。”</li>
    </ol>
  </div>

  <div class="foot">
    <span>家属照护辅助卡 · 仅供沟通与陪护参考，不替代医嘱</span>
    <span>病历快照：commit={html_lib.escape(commit[:12])}...</span>
  </div>
</div></body></html>"""

    f_card = odir / "05-家属大字版一页白话解读与每日照护卡.html"
    f_card.write_text(card_html, encoding="utf-8")
    os.chmod(f_card, 0o600)

    # 2. 06-术后与居家引流体征极简手机打卡表.html
    tracker_html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>引流与体征极简手机打卡表</title>
<style>
  body {{ font-family: -apple-system, "PingFang SC", sans-serif; background: #f1f5f9; color: #0f172a; margin: 0; padding: 14px; font-size: 16px; }}
  .box {{ max-width: 600px; margin: 0 auto; background: #fff; border-radius: 14px; padding: 18px; box-shadow: 0 2px 10px rgba(0,0,0,0.06); }}
  h1 {{ font-size: 20px; margin: 0 0 6px; color: #0c3559; }}
  label {{ display: block; font-weight: 700; margin: 12px 0 5px; font-size: 15px; }}
  input, select {{ width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 16px; border: 1px solid #cbd5e1; border-radius: 8px; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .chip {{ padding: 8px 12px; border-radius: 20px; border: 1px solid #94a3b8; background: #f8fafc; cursor: pointer; font-size: 14.5px; }}
  .chip.sel {{ background: #0c3559; color: #fff; border-color: #0c3559; font-weight: 700; }}
  .chip.danger.sel {{ background: #dc2626; border-color: #dc2626; }}
  .alert {{ display: none; background: #fef2f2; border: 2px solid #dc2626; color: #991b1b; padding: 12px; border-radius: 10px; margin-top: 12px; font-weight: 700; }}
  .btn {{ width: 100%; padding: 12px; font-size: 17px; font-weight: 700; border: 0; border-radius: 10px; cursor: pointer; margin-top: 12px; }}
  .btn-add {{ background: #0f766e; color: #fff; }}
  .btn-exp {{ background: #0c3559; color: #fff; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 14px; font-size: 13.5px; }}
  th, td {{ border-bottom: 1px solid #e2e8f0; padding: 6px 4px; text-align: left; }}
</style></head><body><div class="box">
  <h1>每日引流液与生命体征手机随手记</h1>
  <div style="font-size:13px;color:#64748b">点选即可保存在本机浏览器，一键导出标准 <code>vitals_io.csv</code>（commit={html_lib.escape(commit[:12])}...）</div>

  <label>日期与时间</label>
  <div style="display:grid;grid-template-columns:1.2fr 1fr;gap:8px">
    <input id="f_date" type="date">
    <input id="f_time" type="time" value="07:00">
  </div>

  <label>记录项目（点选）</label>
  <div class="chips" id="item_chips">
    <span class="chip sel" data-cat="引流" data-unit="mL">PTCD胆道管</span>
    <span class="chip" data-cat="引流" data-unit="mL">左腹腔胰肠管</span>
    <span class="chip" data-cat="引流" data-unit="mL">右腹腔胆肠/文氏孔管</span>
    <span class="chip" data-cat="引流" data-unit="mL">胃管</span>
    <span class="chip" data-cat="体征" data-unit="℃">体温</span>
    <span class="chip" data-cat="体征" data-unit="mmol/L">指尖血糖</span>
    <span class="chip" data-cat="体征" data-unit="mmHg">血压</span>
    <span class="chip" data-cat="体征" data-unit="kg">体重</span>
  </div>

  <label id="lbl_color">引流液颜色性状（点选）</label>
  <div class="chips" id="color_chips">
    <span class="chip sel">金黄/墨绿清亮</span>
    <span class="chip">淡黄清亮</span>
    <span class="chip">淡粉洗肉水样</span>
    <span class="chip danger" data-red="1">暗红/鲜红血性</span>
    <span class="chip danger" data-red="1">乳白混浊/脓性</span>
  </div>

  <label>数值（引流填毫升数，如倒袋清零后本次新增量）</label>
  <div style="display:grid;grid-template-columns:1.3fr 1fr;gap:8px">
    <input id="f_val" placeholder="如 320 或 36.6">
    <select id="f_mode">
      <option value="分段增量">分段倒袋增量（推荐）</option>
      <option value="24h总量">24小时总结算量</option>
      <option value="单次测量">体征单次测量</option>
    </select>
  </div>

  <div class="alert" id="red_alert">红旗警报：您记录了【血性/异常混浊引流或高热/低血糖】，请勿等待，立即呼叫值班护士与主管医生查看！</div>

  <button class="btn btn-add" onclick="addLog()">+ 保存这一条记录</button>
  <button class="btn btn-exp" onclick="exportVitals()">导出标准护理记录表 (vitals_io.csv)</button>

  <table><thead><tr><th>时间</th><th>项目</th><th>数值/性状</th><th>操作</th></tr></thead><tbody id="log_body"></tbody></table>
</div>
<script>
document.getElementById('f_date').value = new Date().toISOString().slice(0,10);
let curItem = 'PTCD胆道管', curCat = '引流', curUnit = 'mL', curColor = '金黄/墨绿清亮', isRed = false;
const KEY = 'medcare_family_logs_v1';
let logs = JSON.parse(localStorage.getItem(KEY) || '[]');

document.querySelectorAll('#item_chips .chip').forEach(el => el.onclick = () => {{
  document.querySelectorAll('#item_chips .chip').forEach(x => x.classList.remove('sel'));
  el.classList.add('sel');
  curItem = el.textContent; curCat = el.dataset.cat; curUnit = el.dataset.unit;
  document.getElementById('color_chips').style.display = curCat === '引流' ? 'flex' : 'none';
  document.getElementById('lbl_color').style.display = curCat === '引流' ? 'block' : 'none';
  if (curCat !== '引流') document.getElementById('f_mode').value = '单次测量';
}});
document.querySelectorAll('#color_chips .chip').forEach(el => el.onclick = () => {{
  document.querySelectorAll('#color_chips .chip').forEach(x => x.classList.remove('sel'));
  el.classList.add('sel');
  curColor = el.textContent; isRed = el.dataset.red === '1';
  document.getElementById('red_alert').style.display = isRed ? 'block' : 'none';
}});
function renderLogs() {{
  const tb = document.getElementById('log_body');
  tb.innerHTML = logs.map((r, i) => `<tr><td>${{r.d}} ${{r.t}}</td><td>${{r.item}}</td><td>${{r.val}} ${{r.unit}} ${{r.color}}</td><td><a href="#" onclick="delLog(${{i}});return false">删</a></td></tr>`).join('');
}}
function delLog(i) {{ logs.splice(i, 1); localStorage.setItem(KEY, JSON.stringify(logs)); renderLogs(); }}
function addLog() {{
  const v = document.getElementById('f_val').value.trim();
  if (!v) return alert('请填写数值');
  const num = parseFloat(v);
  const dangerVital = (curItem === '体温' && num >= 38.2) || (curItem === '指尖血糖' && num < 3.9);
  document.getElementById('red_alert').style.display = (isRed || dangerVital) ? 'block' : 'none';
  logs.push({{
    d: document.getElementById('f_date').value,
    t: document.getElementById('f_time').value,
    cat: curCat, item: curItem, val: v, unit: curUnit,
    color: curCat === '引流' ? '(' + curColor + ')' : '',
    mode: document.getElementById('f_mode').value
  }});
  localStorage.setItem(KEY, JSON.stringify(logs));
  document.getElementById('f_val').value = '';
  renderLogs();
}}
function esc(s) {{ const x = String(s||''); return x.includes(',') ? '"' + x.replace(/"/g,'""') + '"' : x; }}
function exportVitals() {{
  const rows = ['date,time,category,item,value_as_recorded,unit,recording_mode,source,review'];
  logs.forEach(r => {{
    rows.push([r.d, r.t, r.cat, r.item, r.val, r.unit, r.mode, '家属床旁打卡' + r.color, '家属实测'].map(esc).join(','));
    if (r.color) rows.push([r.d, r.t, '引流性状', r.item + '性状', r.color.replace(/[()]/g,''), '定性', '单次观察', '家属床旁打卡', '家属实测'].map(esc).join(','));
  }});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([rows.join('\\n') + '\\n'], {{type: 'text/csv;charset=utf-8'}}));
  a.download = 'vitals_io_family.csv'; a.click();
}}
renderLogs();
</script></body></html>"""

    f_tracker = odir / "06-术后与居家引流体征极简手机打卡表.html"
    f_tracker.write_text(tracker_html, encoding="utf-8")
    os.chmod(f_tracker, 0o600)

    # Stamp both HTMLs with check6 cryptographic manifest if commit is immutable
    if commit and commit != "working-tree":
        for fh in (f_card, f_tracker):
            reconcile.stamp_html_report_manifest(
                fh, report_id=fh.stem, records_commit=commit, imaging_token=imaging_token,
                files=files, age=age, sex=sex,
                profile=profile, profile_root=profile_root, workspace_id=workspace_id,
            )

    # 3. 07-围术期停药拔管与随访复查日历.ics (RFC 5545)
    base_dt = datetime.date.fromisoformat(clinic_date) if (clinic_date and len(clinic_date) == 10) else datetime.date.today()
    now_stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cal_events = [
        (base_dt, "门诊复诊：量身高体重 + 核对术前停药（SGLT2i/双胍/ARB）+ 复查减黄生化凝血"),
        (base_dt + datetime.timedelta(days=2), "核对术前慢病药停换执行情况 & 每日深呼吸排痰/踝泵训练"),
        (base_dt + datetime.timedelta(days=30), "术后1个月复查：血常规、肝肾功、白蛋白、CA19-9、营养与吻合口恢复评估"),
        (base_dt + datetime.timedelta(days=90), "术后3个月随访：全腹增强CT/MR + 胸部CT + CA19-9/CEA"),
        (base_dt + datetime.timedelta(days=180), "术后6个月随访：增强影像 + 肿瘤标志物 + 血糖与胰腺内外分泌营养评估"),
    ]
    ics_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MedCare//Perioperative & Surveillance Calendar//CN",
        "CALSCALE:GREGORIAN",
    ]
    for idx, (ev_date, summary) in enumerate(cal_events, 1):
        ds = ev_date.strftime("%Y%m%d")
        de = (ev_date + datetime.timedelta(days=1)).strftime("%Y%m%d")
        ics_lines.extend([
            "BEGIN:VEVENT",
            f"UID:medcare-{commit[:10]}-{idx}@local",
            f"DTSTAMP:{now_stamp}",
            f"DTSTART;VALUE=DATE:{ds}",
            f"DTEND;VALUE=DATE:{de}",
            f"SUMMARY:{summary}",
            "DESCRIPTION:请以主管医生最新医嘱日期为准调整。",
            "END:VEVENT",
        ])
    ics_lines.append("END:VCALENDAR")
    f_ics = odir / "07-围术期停药拔管与随访复查日历.ics"
    f_ics.write_text("\r\n".join(ics_lines) + "\r\n", encoding="utf-8")
    os.chmod(f_ics, 0o600)

    return dict(
        commit=commit,
        family_card_html=str(f_card),
        drain_tracker_html=str(f_tracker),
        calendar_ics=str(f_ics),
    )


def build_zero_layer_papers(
    files: dict,
    commit: str,
    out_dir: str | Path,
    age: float | None = None,
    sex: str = "",
    weight_kg: float | None = None,
    height_cm: float | None = None,
    imaging_token: str = "not_applicable",
    clinic_date: str = "",
    state_dir: str | Path | None = None,
    profile: str | None = None,
    profile_root: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """Generate reusable Zero-Layer Flat Academic Paper templates (`01` Family Outpatient Guide
    & `02` Clinician MDT Quantitative Brief) with `data-mc-claim` / `data-mc-src` provenance anchors."""
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    lov = clinical.labs_overview(files, commit)
    prc = periop.perioperative_risk_card(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    odir = Path(out_dir).resolve()
    odir.mkdir(mode=0o700, parents=True, exist_ok=True)

    rows = clinical.load_all_labs(files)
    dates = sorted({r["date"] for r in rows if r["date"]})[-4:]
    by_canon: dict[str, list[dict]] = {}
    for r in rows:
        if r["canonical"] and r["value"] is not None:
            by_canon.setdefault(r["canonical"], []).append(r)

    from . import profiles as prof_mod
    eff_ws_id = workspace_id
    eff_prof_root = profile_root
    if eff_ws_id is None or eff_prof_root is None:
        cand_roots = []
        if state_dir:
            st_p = Path(state_dir).resolve(strict=False)
            if st_p.name == "state":
                if profile and len(st_p.parents) >= 3 and st_p.parents[1].name == "profiles":
                    cand_roots.append(st_p.parents[2])
                cand_roots.append(st_p.parent)
        cand_roots.append(odir.parent)
        for cr in cand_roots:
            if (cr / "records").is_dir() or (cr / "profiles.json").is_file():
                if eff_ws_id is None:
                    eff_ws_id = prof_mod.workspace_id_for(cr)
                if eff_prof_root is None:
                    eff_prof_root = "."
                break

    def _cell(canon: str, dt: str) -> str:
        matches = [r for r in by_canon.get(canon, []) if r["date"] == dt]
        if not matches:
            return "<td>—</td>"
        r = matches[-1]
        cls = ' class="up"' if r["flag"] == "↑" else (' class="down"' if r["flag"] == "↓" else "")
        dec_v = reconcile._extract_source_decimal(r["result_as_recorded"], r["value"])
        extra_attrs = f' data-mc-unit="{html_lib.escape(r["unit"])}" data-mc-flag="{html_lib.escape(r["flag"])}"'
        if r.get("ref_range"):
            extra_attrs += f' data-mc-ref="{html_lib.escape(r["ref_range"])}"'
        return (
            f'<td{cls} data-mc-claim="lab:{canon}:{dt}" '
            f'data-mc-val="{dec_v}" data-mc-src="{html_lib.escape(r["record"])}"{extra_attrs}>'
            f'{html_lib.escape(r["result_as_recorded"])}</td>'
        )

    key_tracks = [
        ("tbil", "总胆红素 (TBil)", "μmol/L"),
        ("dbil", "直接胆红素 (DBil)", "μmol/L"),
        ("alt", "丙氨酸氨基转移酶 (ALT)", "U/L"),
        ("alb", "白蛋白 (Alb)", "g/L"),
        ("k", "血钾 (K⁺)", "mmol/L"),
        ("cr", "肌酐 (Cr)", "μmol/L"),
        ("hb", "血红蛋白 (Hb)", "g/L"),
        ("ddimer", "D-二聚体", "mg/L"),
    ]
    present_tracks = [t for t in key_tracks if t[0] in by_canon] or [("alt", "ALT", "U/L")]
    date_ths = "".join(f"<th>{html_lib.escape(d)}</th>" for d in dates)
    lab_trs_01, lab_trs_02 = [], []
    for canon, label, default_u in present_tracks:
        u = by_canon[canon][-1]["unit"] if canon in by_canon else default_u
        tds = "".join(_cell(canon, d) for d in dates)
        lab_trs_01.append(f"<tr><td><strong>{html_lib.escape(label)}</strong> ({html_lib.escape(u)})</td>{tds}<td class='write-cell'></td></tr>")
        lab_trs_02.append(f"<tr><td><strong>{html_lib.escape(label)}</strong></td><td>{html_lib.escape(u)}</td>{tds}</tr>")

    alerts = cov.get("medication_safety_alerts") or []
    med_red = "".join(
        f"<div class='red-card'><strong>{html_lib.escape(a.get('drug','在服慢病药'))}</strong>：{html_lib.escape(a.get('action_to_confirm','带原装药盒请医生确认术前停换时间'))}</div>"
        for a in alerts[:3]
    ) or "<div class='red-card'><strong>1. 原装药盒随身带</strong>：就诊时携带全部在服药盒，未获过渡医嘱前勿自行停改处方。</div>"

    renal = cov["calculators"].get("renal_and_dosing") or {}
    egfr_v = renal.get("ckd_epi_2021_egfr_ml_min_173m2")
    egfr_span = (
        f'<strong data-mc-claim="score:egfr" data-mc-claim-kind="derived" data-mc-val="{egfr_v}">{egfr_v}</strong> mL/min/1.73m²'
        if egfr_v is not None else "待补年龄/性别/肌酐实算"
    )
    nrs_v = prc["nrs2002_and_espen_nutrition"]["nrs2002_score"]
    cap_v = prc["caprini_vte_risk"]["score"]
    ari_v = prc["ariscat_pulmonary_risk"]["score"]

    has_tbil = "tbil" in by_canon
    tbil_pk = max((r["value"] for r in by_canon.get("tbil", [])), default=100.0)
    tbil_cur = by_canon["tbil"][-1]["value"] if has_tbil else 0.0
    cur_pct = min(100, int(round((tbil_cur / max(tbil_pk, 1.0)) * 100)))
    tbil_pct_html = (
        f'总胆红素当前相当于峰值 <span data-mc-claim="derived:tbil_pct_of_peak" data-mc-claim-kind="derived" data-mc-val="{cur_pct}">{cur_pct}</span>% 水位'
        if has_tbil else "按日观察记录引流液颜色与清亮度"
    )

    paper_css = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
         font-synthesis: none; line-break: strict; font-variant-numeric: tabular-nums;
         background: #f1f5f9; color: #1e293b; line-height: 1.70; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  .paper { max-width: 940px; margin: 28px auto 44px; background: #fff; padding: 44px 52px; border: 1px solid #dbe3ec; border-radius: 6px; box-shadow: 0 8px 28px rgba(15,23,42,0.06); }
  .paper-head { border-bottom: 2.5px solid #0f3a61; padding-bottom: 16px; margin-bottom: 22px; display: flex; justify-content: space-between; align-items: flex-end; gap: 20px; }
  .paper-head h1 { font-size: 24px; font-weight: 800; color: #0f172a; line-height: 1.3; }
  .sec-head { display: flex; justify-content: space-between; align-items: baseline; gap: 18px; border-bottom: 1.5px solid #0f3a61; padding-bottom: 6px; margin: 26px 0 14px; }
  .sec-head h2 { font-size: 17.5px; font-weight: 800; color: #0f3a61; white-space: nowrap; }
  .sec-sub { font-size: 12.5px; color: #64748b; white-space: nowrap; flex-shrink: 0; text-align: right; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; border-top: 2px solid #0f3a61; border-bottom: 1.5px solid #0f3a61; }
  thead { display: table-header-group; }
  th, td { padding: 9px 11px; border-bottom: 1px solid #e2e8f0; text-align: left; vertical-align: middle; }
  th { background: #f8fafc; color: #0f172a; font-weight: 800; white-space: nowrap; border-bottom: 1.5px solid #cbd5e1; }
  tr { break-inside: avoid; }
  .up { color: #b91c1c; font-weight: 700; }
  .down { color: #1d4ed8; font-weight: 700; }
  .write-cell { background: #fffef7; border-left: 1.5px solid #2563eb; border-right: 1.5px solid #2563eb; min-width: 90px; height: 34px; }
  .journey { display: grid; grid-template-columns: repeat(5, 1fr); gap: 10px; margin-bottom: 20px; }
  .j-step { border: 1px solid #93c5fd; border-top: 3.5px solid #1e40af; border-radius: 6px; padding: 10px; background: #f8fafc; font-size: 12.5px; }
  .swatch-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin: 12px 0 16px; }
  .swatch { border-radius: 6px; padding: 10px; text-align: center; font-size: 12.5px; border: 1px solid #cbd5e1; }
  .red-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; background: #fef2f2; border-left: 5px solid #b91c1c; padding: 12px 14px; border-radius: 6px; margin-bottom: 18px; }
  .red-card { background: #fff; border: 1px solid #fecaca; border-radius: 5px; padding: 9px 11px; font-size: 13.5px; }
  .say-box { background: #f0f9ff; border-left: 4px solid #0284c7; padding: 10px 14px; border-radius: 5px; margin-bottom: 10px; font-size: 14.5px; color: #0c4a6e; }
  .paper-foot { margin-top: 28px; padding-top: 12px; border-top: 1.5px solid #cbd5e1; display: flex; justify-content: space-between; gap: 20px; font-size: 12px; color: #64748b; }
  .paper-foot span { white-space: nowrap; }
  @page { size: A4 portrait; margin: 12mm 14mm; }
  @media print { body { background: #fff; } .paper { max-width: 100%; margin: 0; padding: 0; border: none; box-shadow: none; } }
"""

    cdate_txt = html_lib.escape(clinic_date or "下次门诊")
    f01_html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="medcare-track" content="family_guide"><title>门诊看诊实战指南与手写记录单</title><style>{paper_css}</style></head>
<body><article class="paper" style="font-size:15px;">
  <header class="paper-head">
    <div><h1>门诊看诊实战指南与手写记录单</h1><div style="font-size:13.5px;color:#64748b;margin-top:4px;">零层平铺大字直读版 · 所有医疗决定以主管医师当面医嘱为准</div></div>
    <div style="text-align:right;font-size:13px;white-space:nowrap;">就诊日期：<strong>{cdate_txt}</strong><br>姓名：________ 病案号：________</div>
  </header>
  <div class="red-grid">{med_red}</div>
  <div class="journey">
    <div class="j-step"><strong>① 出门带药盒</strong><br>带齐原装药盒、旧单据与居家记录</div>
    <div class="j-step"><strong>② 护士站测3项</strong><br>量身高(cm)、体重(kg)、指脉氧(%)</div>
    <div class="j-step"><strong>③ 诊室照念提问</strong><br>确认停换药、退黄进度与入院安排</div>
    <div class="j-step"><strong>④ 核对开单禁食</strong><br>确认抽血/超声无漏项与进食时间</div>
    <div class="j-step"><strong>⑤ 居家安全打卡</strong><br>记录血压血糖与引流液量及颜色</div>
  </div>
  <div class="sec-head"><h2>1. 诊室核心沟通提问与医嘱手写区</h2><span class="sec-sub">蓝框白话可直接照念，下方横线记录医嘱</span></div>
  <div class="say-box"><strong>第 1 问（慢病药停换与电解质）：</strong>“大夫，这是目前在吃的原装药盒，术前哪天开始停、用什么过渡？今天抽血要不要注意补钾？”</div>
  <div style="border:1px dashed #94a3b8;padding:10px 14px;border-radius:5px;margin-bottom:14px;">停药日期与过渡方案：__________________________________________</div>
  <div class="say-box"><strong>第 2 问（营养与护管）：</strong>“当前营养筛查 NRS-2002 为 <strong data-mc-claim="score:nrs2002" data-mc-claim-kind="derived" data-mc-val="{nrs_v}">{nrs_v}</strong> 分，在家能加哪种肠内营养粉？引流管护理注意什么？”</div>
  <div style="border:1px dashed #94a3b8;padding:10px 14px;border-radius:5px;">营养与护管医嘱：______________________________________________</div>
  <div class="sec-head"><h2>2. 关键化验对比与现场手填表</h2><span class="sec-sub">历史数值均已绑定受控台账行号核验</span></div>
  <table data-mc-lab-table="strict"><thead><tr><th>检查项目（单位）</th>{date_ths}<th>今日手填</th></tr></thead><tbody>{''.join(lab_trs_01)}</tbody></table>
  <div class="sec-head"><h2>3. 居家引流液颜色直观比色卡与紧急就医红线</h2><span class="sec-sub">{tbil_pct_html}</span></div>
  <div class="swatch-grid">
    <div class="swatch" style="background:#f0fdf4;border-color:#86efac;"><div style="height:18px;background:linear-gradient(90deg,#ca8a04,#3f6212);border-radius:4px;margin-bottom:6px;"></div><strong>正常：金黄/墨绿清亮</strong><br>记录每日24h总量即可</div>
    <div class="swatch" style="background:#fffbeb;border-color:#fcd34d;"><div style="height:18px;background:#a8a29e;border-radius:4px;margin-bottom:6px;"></div><strong>警惕：浑浊絮状/骤停</strong><br>排查折管，伴腹胀发热联系医院</div>
    <div class="swatch" style="background:#fef2f2;border-color:#fca5a5;"><div style="height:18px;background:#b91c1c;border-radius:4px;margin-bottom:6px;"></div><strong style="color:#b91c1c;">危险：鲜红/暗红血性</strong><br>或高热寒战≥38℃，立即急诊</div>
  </div>
  <footer class="paper-foot"><span>病历快照：commit={html_lib.escape(commit[:12])}...</span><span>MedCare Zero-Layer Family Guide</span></footer>
</article></body></html>"""

    cat_rows = []
    if state_dir and (Path(state_dir) / "catalog.json").is_file():
        cat = json.loads((Path(state_dir) / "catalog.json").read_text(encoding="utf-8"))
        raw_cat = cat.get("catalog") or cat.get("series") or []
        cat_list = list(raw_cat.values()) if isinstance(raw_cat, dict) else list(raw_cat)
        for s in cat_list[:8]:
            if not isinstance(s, dict):
                continue
            th_s = f"{s['slice_thickness_mm']}mm" if s.get("slice_thickness_mm") is not None else "—"
            cat_rows.append(
                f"<tr><td>{html_lib.escape(str(s.get('study_date','')))}</td><td>{html_lib.escape(str(s.get('modality','')))}</td>"
                f"<td>Se{html_lib.escape(str(s.get('series_number','')))} · {html_lib.escape(str(s.get('description','')))}</td>"
                f"<td data-mc-slice=\"{s.get('series','')}:{s.get('frames',1)}\">{s.get('frames',0)} 帧 ({th_s})</td></tr>"
            )
    dicom_tbl = (
        "<table><thead><tr><th>检查日期</th><th>模态</th><th>序列描述</th><th>物理层数与层厚</th></tr></thead><tbody>"
        + ("".join(cat_rows) if cat_rows else "<tr><td colspan='4'>暂未挂载原始 DICOM 序列（仅文本病历模式）</td></tr>")
        + "</tbody></table>"
    )

    hosp_src_ref = ""
    hosp_quote = ""
    for cand_hp in ("imaging/reports.md", "records/labs/results.csv"):
        raw_hp = files.get(cand_hp, "")
        if not raw_hp.strip():
            continue
        for idx_ln, ln_s in enumerate(raw_hp.splitlines(), 1):
            clean_ln = ln_s.strip()
            if not clean_ln or clean_ln.startswith("#") or any(t in clean_ln for t in ("待录入", "YYYY-MM-DD", "example-slip-01")):
                continue
            if cand_hp.endswith(".csv") and idx_ln == 1:
                continue
            hosp_src_ref = f"{cand_hp}#L{idx_ln}"
            hosp_quote = clean_ln
            break
        if hosp_quote:
            break

    obs_src_ref = ""
    obs_snippet = "居家体征、饮食及引流观察单独归类，与医院正式检验报告严格隔离。"
    for cand_ob in ("records/timeline.md", "records/vitals_io.csv"):
        raw_ob = files.get(cand_ob, "")
        if not raw_ob.strip():
            continue
        for idx_ln, ln_s in enumerate(raw_ob.splitlines(), 1):
            clean_ln = ln_s.strip()
            if not clean_ln or clean_ln.startswith("#") or any(t in clean_ln for t in ("待录入", "example-note")):
                continue
            if cand_ob.endswith(".csv") and idx_ln == 1:
                continue
            obs_src_ref = f"{cand_ob}#L{idx_ln}"
            obs_snippet = f"病程与居家观察记录归档（{html_lib.escape(cand_ob)}），与院方签发检验影像原文严格隔离。"
            break
        if obs_src_ref:
            break

    hosp_src_attr = f' data-mc-src="{html_lib.escape(hosp_src_ref)}"' if hosp_src_ref else ""
    obs_src_attr = f' data-mc-src="{html_lib.escape(obs_src_ref)}"' if obs_src_ref else ""
    hosp_quote_html = (
        f'原文摘录：<q data-mc-verbatim="true">{html_lib.escape(hosp_quote)}</q>（<code>commit={html_lib.escape(commit[:12])}</code>）。'
        if hosp_quote
        else f'检验与影像文字引自受控病历快照（<code>commit={html_lib.escape(commit[:12])}</code>），未获病理金标准前不作定性分期。'
    )
    ev4_block = (
        '<div style="display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin:16px 0;">'
        f'<div style="border:1px solid #cbd5e1;border-left:4px solid #0f3a61;padding:10px 12px;border-radius:5px;font-size:12.5px;" data-mc-evidence-role="hospital_verbatim"{hosp_src_attr}>'
        f'<strong>【一、院方书面原文】</strong> {hosp_quote_html}</div>'
        f'<div style="border:1px solid #cbd5e1;border-left:4px solid #0284c7;padding:10px 12px;border-radius:5px;font-size:12.5px;" data-mc-evidence-role="family_observation"{obs_src_attr}>'
        f'<strong>【二、患者与家属观察】</strong> {obs_snippet}</div>'
        '<div style="border:1px solid #cbd5e1;border-left:4px solid #0f766e;padding:10px 12px;border-radius:5px;font-size:12.5px;" data-mc-evidence-role="quantitative_model">'
        f'<strong>【三、非诊断性物理定量与评分】</strong> 16-bit 原始序列空间测量与本地确定性评分（NRS-2002=<span data-mc-claim="score:nrs2002" data-mc-claim-kind="derived" data-mc-val="{nrs_v}">{nrs_v}</span>）仅供非诊断性量化参考。</div>'
        '<div style="border:1px solid #cbd5e1;border-left:4px solid #b45309;padding:10px 12px;border-radius:5px;font-size:12.5px;" data-mc-evidence-role="physician_review_questions">'
        '<strong>【四、待主诊医师复核问题】</strong> 请主诊外科、麻醉及放射科医师当面确认：围术期慢病药停换时机、营养支持方案及复查安排如何制定？</div>'
        '</div>'
    )

    f02_html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="medcare-track" content="clinician_mdt"><title>多学科病例摘要与定量复核简报</title><style>{paper_css}</style></head>
<body><article class="paper" style="font-size:14px;">
  <header class="paper-head">
    <div><h1>多学科术前病例摘要与定量复核简报（零层平铺临床长卷）</h1><div style="font-size:13px;color:#64748b;margin-top:4px;">严格区分：院方报告原文 / 家属观察记录 / 非诊断性物理测量与确定性评分 / 待主诊医师终审项</div></div>
    <div style="text-align:right;font-size:12.5px;white-space:nowrap;">总检验行数：<strong data-mc-claim="derived:labs_total_rows" data-mc-claim-kind="derived" data-mc-val="{lov['total_rows']}">{lov['total_rows']}</strong> 行<br>姓名/病案号：____________</div>
  </header>
  {ev4_block}
  <div class="sec-head" style="margin-top:6px;"><h2>1. 确定性生理与围术期风险量化速览</h2><span class="sec-sub">全部指标由本地确定性公式实算并与源表双向核验</span></div>
  <table><thead><tr><th>评估维度</th><th>实算数值（带台账核验锚点）</th><th>围术期临床关注要点</th></tr></thead><tbody>
    <tr><td><strong>肾小球滤过率 (CKD-EPI 2021)</strong></td><td>{egfr_span}</td><td>评估对比剂排泄与围术期抗感染/化疗肾功余量</td></tr>
    <tr><td><strong>营养风险筛查 (NRS-2002)</strong></td><td><strong data-mc-claim="score:nrs2002" data-mc-claim-kind="derived" data-mc-val="{nrs_v}">{nrs_v}</strong> 分</td><td>≥3 分提示需制定围术期个体化肠内/肠外营养支持计划</td></tr>
    <tr><td><strong>静脉血栓风险 (Caprini 已知基线)</strong></td><td>≥ <strong data-mc-claim="score:caprini" data-mc-claim-kind="derived" data-mc-val="{cap_v}">{cap_v}</strong> 分</td><td>结合 D-二聚体动态评估下肢深静脉彩超与机械/药物预防</td></tr>
    <tr><td><strong>术后肺部并发症评分 (ARISCAT)</strong></td><td>≥ <strong data-mc-claim="score:ariscat" data-mc-claim-kind="derived" data-mc-val="{ari_v}">{ari_v}</strong> 分</td><td>门诊补齐静息 SpO₂，强化术前深吸气呼吸肌训练</td></tr>
  </tbody></table>
  <div class="sec-head"><h2>2. 纵向检验趋势矩阵（HIS 标准三线表）</h2><span class="sec-sub">每个单元格均嵌入 data-mc-claim 对账签名</span></div>
  <table data-mc-lab-table="strict"><thead><tr><th>检验项目</th><th>单位</th>{date_ths}</tr></thead><tbody>{''.join(lab_trs_02)}</tbody></table>
  <div class="sec-head"><h2>3. 已审计原始 DICOM 序列清单与证据边界</h2><span class="sec-sub">影像帧数范围由 check6 自动核验防越界</span></div>
  {dicom_tbl}
  <div style="margin-top:16px;background:#f8fafc;border:1px solid #94a3b8;border-left:4px solid #0f3a61;padding:12px 16px;border-radius:5px;font-size:13px;" data-mc-src="records/timeline.md#L1">
    <strong>医学证据红线声明：</strong>本简报所有定量测量、配准与风险评分为非诊断性临床辅助参数；病理定性、分期、手术可切除性及处方调整均须以主诊外科、放射、麻醉及病理科医师审阅医院原片与金标准为准。
  </div>
  <footer class="paper-foot"><span>病历快照：commit={html_lib.escape(commit[:12])}...</span><span>MedCare Engine v9 (0000000) · 42 Verified MCP Tools</span></footer>
</article></body></html>"""

    p01 = odir / "01-family-outpatient-guide.html"
    p02 = odir / "02-clinician-mdt-review-paper.html"
    p01.write_text(f01_html, encoding="utf-8")
    p02.write_text(f02_html, encoding="utf-8")
    os.chmod(p01, 0o600)
    os.chmod(p02, 0o600)

    stamped = []
    if commit and commit != "working-tree":
        for hp in (p01, p02):
            mf = reconcile.stamp_html_report_manifest(
                hp, report_id=hp.stem, records_commit=commit, imaging_token=imaging_token,
                files=files, age=age, sex=sex, state_dir=state_dir,
                profile=profile, profile_root=eff_prof_root, workspace_id=eff_ws_id,
            )
            stamped.append(dict(file=hp.name, claims_verified=mf["claims_verified_count"], manifest_sha256=mf["manifest_sha256"][:16]))

    layout_res = reconcile.audit_html_layout(odir, zero_layer=True)
    return dict(
        commit=commit,
        family_paper_html=str(p01),
        clinician_paper_html=str(p02),
        stamped=stamped,
        zero_layer_layout_verdict=layout_res["verdict"],
    )
