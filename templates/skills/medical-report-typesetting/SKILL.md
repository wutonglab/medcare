---
name: medical-report-typesetting
description: Zero-Layer Flat Academic Paper HTML typesetting, 4-stage Zero-PHI mobile visit/care card workflow (medcare build-cards), full-clarity inline medical figures, and real-CJK DOM/SVG collision inspection gate.
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# 医学文档「零层平铺 · 学术期刊 Paper 版式」排版规范与自动质检门禁

在生成或修改任何医学临床简报、家属门诊手册或项目架构文档的 HTML 文件时，必须严格贯彻**「零层平铺（Zero-Layer Flat Paper）」**核心设计哲学：**使用 HTML 的价值在于像顶级医学期刊（*The Lancet / NEJM* 全文阅读页）一样美观、舒展、易读，而不是做成多层级网页应用——任何需要点击才能查看的折叠层、页签或放大弹窗都会导致关键临床信息被遗漏！**

---

## 一、头号铁律：100% 零层平铺（Zero-Layer Flat Architecture）

所有文档型 HTML 交付件必须满足以下 **5 个零容忍禁令**（由 `medcare check-layout --zero-layer` 自动拦截）：

1. **零点击展开 / 零弹窗灯箱**：严禁使用 `.lightbox`、`.modal`、`<details>`、`<summary>`、手风琴折叠或“点击图片放大”交互——**所有影像原片、三维掩膜配图、标尺矢量图与数据表格必须直接在正文原位以高清晰度大幅面平铺展示**，读者不碰鼠标向下自然滚动即可 100% 读完全部细节。
2. **零多页签跳转栏 / 零按钮控件**：严禁放置悬浮深色分页导航条（`.topbar`）、Tab 切换页（`.tab-pane`）或任何 `onclick=` 按钮；严禁包含任何可执行业务 `<script>`（唯一允许的 `<script>` 仅为 `check6` 验签所需的静态 `<script type="application/json" id="medcare-reconcile-manifest">` 数据块）。
3. **零隐藏元素与零局部滚动条**：页面内不得存在任何 `display: none` 的隐藏业务节点，也不得在卡片或表格外包裹局部 `overflow-y: auto/scroll` 滚动盒截断内容。
4. **单篇连续学术长卷（`<article class="paper">`）**：不再人为切割固定高度的 `.sheet` 卡片框去挤压字号，而是采用**居中白纸连续学术论文长卷**（`max-width: 920px`，`padding: 46px 54px`，柔和纸张阴影）；打印时通过 `@page { size: A4 portrait; margin: 12mm 14mm; }` 与 `tr, figure, .card, .q-block, .callout { break-inside: avoid; }`、`thead { display: table-header-group; }` 实现自然优雅分页与表头自动续印。
5. **黄金阅读字号与呼吸感**：
   - 正文与列表字号 **`14px`–`15px`**（彻底告别 `<12px` 的缩印小字墙），行高 **`1.68`–`1.75`**，章节间距 `28px–34px`；
   - 表格采用**医学期刊三线表/细框表风格**（顶部 `2px` 粗线、底部 `1.5px` 实线、行间浅灰细线、单元格内边距 `9px 12px`、数字 `tabular-nums` 等宽对齐）。

---

## 二、不同受众的 Paper 内容编排顺序

### 1. 呈外科主任/临床专家团队简报（《中华外科杂志》/ *Lancet* 临床病例长卷范式）
按临床专家从宏观决策到微观证据的线性阅读动线一气呵成向下平铺：
1. **论文题头与结构化病例摘要栏（Title & Case Metadata Strip）**：医院科室眉栏、主标题、呈送对象、4 格核心病历要素（患者基本情况 / 主诉与出院诊断 / 前期处置与合并症 / 拟请评估四级术式）及 4 节点横向病程时间轴；
2. **第 1 节｜临床与影像核心复核结论（Executive Summary）**：2×2 舒展卡片分条呈现（原发灶与单管征 / 可切除性血管与淋巴结 / 肝储备与高危胰瘘表型 / 围术期 4 项内科与麻醉短板），配右上角证据来源微标签（`[院方报告]` `[原片实测]` `[多模型互证]` `[家属核对]` `[截图≈待核]`），正文零英文神经网络黑话；紧接**提请主任团队审定的 5 项决策勾选表**；
3. **第 2 节｜外科关键解剖标尺、四大血管关系矩阵与重建条件表**：宽幅纵向 Z 轴毫米标尺图 + 一行一血管矩阵（附精确医院 PACS `Series + 层号`）+ 切缘与三吻合口条件表；
4. **第 3 节｜原始 16-bit DICOM、三维解剖掩膜与胆管 CPR 大幅面原位图谱**：2 列 × 3 行大幅面高清图框（单图高 `280–310px`），无需点击直接看清每一处血管间隙与引线标注；
5. **第 4 节｜纵向检验趋势总表、分水岭曲线与围术期多学科评估表**：住院 HIS 式纵向化验单（红 `↑` 蓝 `↓` 醒目标注）+ 双栏矢量趋势图 + 药理/营养/心肺/血栓核对表；
6. **第 5 节｜定量影像动力学（TIC）、跨模型一致性谱与方法学边界说明**：多期呼吸配准强化曲线表 + 异构开源模型体积与切缘不确定性环对照表 + 配套 `DICOM-SEG / WebGL` 与严格医学证据红线声明。

### 2. 家属门诊看诊与照护手写单（`15px` 大字单页直读长卷范式）
按看诊当天时间顺序平铺，一顺到底不翻折：
1. **题头与置顶 3 张白话保底红卡**（带原装药盒不私自停药 / 问清换管禁食 / 补打模糊旧单）；
2. **出门清点打钩表 + 护士站必测 3 项大号填数格**（身高、体重、指脉氧）；
3. **进诊室顺序提问卡（第 1～6 问）**：每题均由**浅蓝底大字「直接照着念给医生听的话」**与**高行距（`≥28px`）宽敞手写医嘱线/勾选框**上下平铺组成；
4. **既有资料核对与面诊请示表**（带齐外院旧片/原单供医生核验 vs 请接诊医生评估是否重拍或加查）→ **今日新化验手填对比表** → **入院前 4 天大格居家安全打卡表** → **底部急诊红线框**。

---

## 三、低级排版错误防呆硬规则与交付前强制验收流水线

1. **防左右文字粘连**：所有 `display: flex; justify-content: space-between` 标题栏/页脚必须显式设 `gap: 16px–24px`，右侧副文本设 `flex-shrink: 0; white-space: nowrap; text-align: right`。
2. **防徽章竖折与表头孤字**：徽章（`.badge / .tag / .src / .pill`）与表头 `<th>` 设 `white-space: nowrap; flex-shrink: 0`（移动端 `@media (max-width: 860px)` 自动恢复折行）。
3. **图表拒绝“文字塞框”与未渲染字符画（Visual Illustrations over Text-Stuffed Boxes）**：
   - 严禁在 Markdown 中使用未渲染的 `+-+` ASCII 字符框代替架构图，严禁在 SVG 矩形框内堆砌大段说明句子（变成“装满文字的方框”）；
   - 遵循 `technical-illustrations` 视觉语法：系统架构图须使用可一眼辨识角色的图形符号（光盘、锁、公式模块、GPU 内存盘、单向管道），解剖关系须配空间解剖示意图（如冠状位胆胰管与邻近血管关系图），家属指南须配流程动线图与直观比色卡；
   - GitHub 文档插图统一输出高分辨率 PNG 存入 `docs/assets/` 并经无头浏览器截图逐图人工核验；自包含 HTML 报告优先内嵌已渲染校验的离线 `data:image/png;base64,...` 科学图板，彻底消除跨操作系统字体漂移导致的标注压线。
4. **防 SVG 报错与文字重叠**：严禁写非法属性 `<svg height="auto">`（统一用 `style="width:100%;height:auto;display:block;"`）；SVG 同列双行 `<text>` 基线间距必须 `>= 1.65 × font-size`。
5. **交付前强制一键跑通四重门禁（无头模式 `--headless` 严禁弹桌面窗口）**：
   ```bash
   # 1) 零层平铺检查 + SVG 语法校验 + 真实全宽 NotoSansCJK 字体注入 DOM/SVG 零碰撞与零横向溢出审计：
   ~/medcare/bin/medcare check-layout <html_file_or_dir> --zero-layer --browser-cjk

   # 2) 重刷不可变快照签名并跑通六原则全量对账（6/6 PASS）：
   ~/medcare/bin/medcare render-reports <patient_dir> --reports-dir <reports_dir> --records-json <records.json> --imaging-token <token>
   ~/medcare/bin/medcare reconcile all <patient_dir> --reports-dir <reports_dir> ...
   ```

---

## 四、手机端看诊与居家照护卡四阶段闭环（`medcare build-cards`）

面向患者与家属在诊间手持手机快速查看的场景，严禁直接把提示词丢给生图模型硬画中文海报（会导致小字糊团、中文错别字、满屏粗体 AI 廉价感、隐私外泄及检查项选择过载），必须走确定性四阶段流水线：

1. **阶段 1｜临床谦逊启发式初筛与人工签核边界（严禁替医生下开单或否决重拍指令）**：将看诊要点拆为 `route | script | exams | notes | care` 单主题卡片 JSON；检查与沟通页默认定位必须为**「带齐既有客观资料 + 提出 2–3 个请医生面诊判断的问题」**，并强制附不可移除的客观免责边界。基层或外院旧片的清晰度、层厚或序列可能本身不达标，是否重拍核磁/CT 或加拍其他检查必须完全由接诊医生当面看片判断——引擎 `validate_card_clinical_humility` 对卡片与画廊可见渲染文本执行**确定性启发式正则初筛**（输出诚实边界字段 `clinical_humility_heuristic_check: "passed"` 与 `requires_human_clinical_signoff: true`，不宣称对任意自然语言语义做形式化完备证明，最终临床范围与开单决策须经人工/接诊医师签核），且 `kind: "exams"` 默认限制 `<= 2` 条精简请示项（超限阻断，显式 `--allow-extra-exams` 才放行并记告警）。
2. **阶段 2｜Zero-PHI 固定白名单场景枚举外发（`SCENE_PRESETS` + `slot_01`）**：真实患者文案与自定义标识 100% 隔离在本机私有 `0700`/`0600` 产物内；导出外部生图提示词（`--export-prompts`）时严禁外发任何本地自由文本或自定义卡片 ID，仅允许输出内置 `scene_preset` 白名单抽象英文场景常量与顺序槽位号（`slot_01`、`slot_02`）并自动附 `zero text, no words, no numbers, no watermark`。
3. **阶段 3｜`medcare build-cards` v4 三级视觉层级与 `0700`/`0600` 私有发布**：经固定目录描述符（`O_NOFOLLOW`）原子输出 `0700` 目录与 `0600` 权限的 `1080px` 宽单卡（`card-01-<slug>.html`）、单文件手机画廊（`index.html`）与 `manifest.json`：`62px` 主标题 `<h1>`、右侧 `300px` 紧凑插画槽（`object-fit: contain`）、彩色粗体 `42px` 独立 **L1 行动标题行**、常规字重 `400` `35px` 深灰蓝 **L2 正文**、稀疏暖琥珀色 **L3 重点高亮**（`==关键词==`），高度紧贴内容零留白。
4. **阶段 4｜`0700` 私有暂存 `@2x` 渲染、完整 PNG 校验与优雅降级**：配置 `--image-studio <cli>`（或 `MEDCARE_IMAGE_STUDIO_CLI`）并加 `--render-png` 时，在 `0700` 私有暂存区内执行两遍紧致高度渲染（`lint` 取 `canvas.h + 8` → `render --scale 2 --lint`）并完整校验 PNG 块链/IHDR/IDAT/IEND 后以 `0600` 发布；若插画缺失、渲染器不可用或 Chromium 失败，自动优雅降级为完整可复现的 `fallback_svg_html`（清理旧残留并写入结构化 `warnings`）：
   ```bash
   ~/medcare/bin/medcare build-cards <spec.json> --out <cards_dir> --export-prompts <prompts.json> --render-png --json
   ~/medcare/bin/medcare check-layout <cards_dir> --zero-layer
   ```
