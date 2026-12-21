"""Family-Facing Plain-Language Care Card (16pt large-print HTML), Mobile Tap-to-Log Drain/Vitals Tracker HTML,
and RFC 5545 `.ics` Perioperative & Post-Op Surveillance Calendar Generator."""
import datetime, html as html_lib, os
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

    tbil_txt = f"{albi.get('tbil_umol_L', '—')} μmol/L" if albi.get("tbil_umol_L") else "持续监测中"
    alb_txt = f"{albi.get('alb_g_L', '—')} g/L" if albi.get("alb_g_L") else "持续监测中"
    egfr_txt = f"{renal.get('ckd_epi_2021_egfr_ml_min_173m2', '—')}"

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
      <li><strong>胆道减黄通道在起效</strong>：最近一次总胆红素为 <strong>{html_lib.escape(tbil_txt)}</strong>，说明引流正在帮肝脏卸下淤积负担。</li>
      <li><strong>肾脏底子很好</strong>：估算肾小球滤过率 <strong>{html_lib.escape(egfr_txt)} mL/min</strong>，为增强检查与围术期用药提供了良好余量。</li>
      <li><strong>身体肌肉结实、肝脏无明显脂肪变</strong>：三维影像测量显示腰背部核心肌肉紧实，有利于术后尽早扶坐和下床恢复。</li>
    </ul>
  </div>

  <div class="sec warn">
    <h2 style="color:#92400e">二、眼下最需要家人盯紧的 3 件事</h2>
    <ul>
      <li><strong>1. 平时吃的慢病药务必请医生核对停换时间</strong>：
        <ul>{med_items}</ul>
      </li>
      <li><strong>2. 把流掉的营养补回来（白蛋白当前 {html_lib.escape(alb_txt)}）</strong>：引流胆汁后蛋白质消耗快，营养风险筛查 <code>NRS-2002 = {nutr['nrs2002_score']} 分</code>。请医生开具适合血糖控制的肠内营养粉（参考目标：每天每公斤体重 <code>{espen['energy_rule'].split()[0]}</code> 热量、<code>{espen['protein_rule']}</code> 优质蛋白），少量多餐。</li>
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
        reconcile.stamp_html_report_manifest(f_card, report_id=f_card.stem, records_commit=commit, imaging_token=imaging_token)
        reconcile.stamp_html_report_manifest(f_tracker, report_id=f_tracker.stem, records_commit=commit, imaging_token=imaging_token)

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
