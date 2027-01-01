# MedCare · 零隐私临床病历治理与定量三维 DICOM 外科复核 MCP 引擎

**[English](README.md)** | **简体中文** · **[系统总体架构方案](docs/ARCHITECTURE.md)** · **[5分钟上手](docs/QUICKSTART.md)** · **[第三方开源与论文致谢](THIRD_PARTY_NOTICES.md)** · **协议：Apache-2.0**

**MedCare v2.1** 是一套面向临床医生、科研人员、医院信息科/AI 团队与患者家庭的开源（`Apache-2.0`）、**Zero-PHI（代码仓零患者隐私）**、**CPU 优先**、支持**跨专科按需模型包（`N=7` 包 · `24` 款独立外部模型）**与 16-bit 定量三维 DICOM 复核的 **Model Context Protocol（MCP）** 引擎，原生适配 **Devin、Cursor、Claude Code、Codex 与 Orca Bot**。

## 项目宗旨（Project Mission）

MedCare 立足三大工程与科研准则：
1. **充分致谢与零权重捆绑尊重上游医疗 AI**：本仓**不打包分发任何第三方模型权重**。全部 `N=24` 款外部模型（横跨 `N=7` 个专科包，完整出处与文献引用见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）均由用户从上游官方源按需拉取或经哈希校验通过（checksum-verified）的只读模型根挂载，完整透明保留上游 SPDX 许可证分类（面向个人/家庭照护默认直选硬件匹配的最高精度临床模型 `personal_noncommercial_default`，同时提供显式 `--commercial-only` / `MEDCARE_COMMERCIAL_ONLY=1` 纯商用过滤、独立 `LGPL-3.0-only` CLI 子进程及 `LicenseRef-Google-HAI-DEF` 条款披露）。
2. **自主构建确定性临床计算与零隐私工程底座**：本仓全部临床公式、16-bit 物理测绘、配准、隔离与对账均为自主编写的 `Apache-2.0` 确定性工程代码——含 **36 项纯 CPU 核心 MCP 工具**（`0` GPU 依赖，`check2` 静态严禁 `import torch`）、**Zero-PHI 三层解耦隔离**（纯 CPU 控制面 + 只读 `NFSv4.1 ro,root_squash` DICOM 与哈希校验模型根 + 无状态 GPU 节点）、**`check1..check6` 六原则密码学对账链**及**医患双轨零层平铺报告**。
3. **Agent 优先开箱即用与 Skill 化工作流**：任何人克隆本仓后只需将一句话交给 **Devin、Cursor、Claude Code、Codex 或 Orca Bot**，`medcare up --agent <devin|cursor|claude|codex|orca>` 无损合并写入工作区 MCP 配置（含 Codex `.codex/config.toml` 与 Orca `orca-bot/` 配置脚手架），并在锁定工作区 `root_fd` 下以单文件级 `O_NOFOLLOW` 替换将 `templates/skills/` 下全部 **5 个内置 Skill**（`medcare-autopilot`、`medcare-onboarding`、`medcare-pack-ops`、`clinical-review`、`medical-report-typesetting`）安装至各 CLI 原生发现目录（`.devin/skills/`、`.cursor/skills/`、`.claude/skills/`、`.codex/skills/` 及 `orca-bot/` 脚手架）。

| 维度 | 我们致谢引用的上游成果（零捆绑分发权重） | 我们自主构建的确定性底座（`wutonglab/medcare` · `Apache-2.0`） |
|---|---|---|
| **临床与三维核心** | 同行评议临床公式（`CKD-EPI 2021`、`MELD-Na`、`ALBI`、`ARISCAT`、`RCRI`、`Caprini`、`NRS-2002`、`ISGPS`、`IBSI`）与开源标准库（`SimpleITK`、`pydicom`、`highdicom`、`OpenCV`、`mcp`）。 | **36 项纯 CPU MCP 工具**：`check1` 守恒对账（`4` 类生化恒等式 + 独立引流非负校验 + 可选缓存肝段和校验，须核对适用计数非零）、慢病药洗脱冲突、16-bit `HU/ADC/PDFF` 物理值、`SimpleITK` 三维弹性配准、360° 血管接触角、MPR/CPR、离线 WebGL、`DICOM-SEG` 及 `medcare ward` `0700` 多床位隔离看板。 |
| **跨专科模型（`N=24`）** | **7 大包共 24 款独立外部模型**（`TotalSegmentator`、`PANORAMA`*、`PANTHER`、`MONAI DiNTS`、`Merlin`、`TorchXRayVision`、`Qwen2.5-VL-3B`*、`RapidOCR`、`TotalSpineSeg`、`SpineNet`*、`DentalSegmentator`、`ToothFairy2`、`MedSAM`、`MedSAM2`*、`BiomedCLIP`、`SenseVoiceSmall`、`faster-whisper` `small`/`large-v3-turbo`、`MedCPT` 双编码器、`bge-m3`、`MedSigLIP-448`、`MedGemma` `4B`/`27B`）。 | **`medcare pack` 声明式注册与硬件适配引擎**（`26` 条目录项）、`O_NOFOLLOW` 无软链 `medcare_models_manifest.json`/`LEDGER.json` 哈希校验、个人/家庭默认最优模型 + 可选 `--commercial-only` 过滤、受限 `OpenSSH ForceCommand`（`exit 126`）与 **+6 项无状态 GPU MCP 工具**（合计 `42` 项）。 |
| **Agent 与报告交付** | 主流 Agent CLI 运行时（`Devin`、`Cursor`、`Claude Code`、`Codex`、`Orca`）。 | `setup.sh` + 合成零隐私 `demo`、`medcare up` 离线归集（含扫描件 PDF 本地光栅化 OCR 兜底）、`medcare plan` ↔ `medcare check`（`C0`–`C9`）闭环审计、**5 大内置 Skill**、`check1..check6`（`tol=0.0` 化验零误差对账 + 时序因果/急变守卫）及**《临床医生 MDT 参考简报》+《家属门诊沟通单》+《Zero-PHI 手机看诊/照护卡》**三轨交付（`build-papers`、`verify-all`、`build-cards`）。 |

### 端到端四步工作流（连接临床一线与 AI 工程团队）
1. **数字病历与云胶片/光盘统一归集**：将医院电子/扫描版 PDF 报告（`pdftotext` 仅提取内嵌文本层、不对扫描件做 OCR，扫描件自动走本地 `pdftoppm`/`sips` + `RapidOCR`/`Tesseract` 分页光栅化并标 `needs_human_review`）、化验单拍图、门诊录音、云胶片 `.dcm` 目录或 DICOM 光盘放入代码仓外的本地隔离目录（`inbox/` 与 `raw/`）。
2. **Agent 驱动纯 CPU 零门槛建库与问题规划**：`medcare up` 离线解析草稿、构建去标识 16-bit 三维空间索引，零 GPU 启用 **36 项确定性核心工具（`core-cpu`）**；`medcare plan` 自动巡检 `P1`–`P8` 状态。
3. **`medcare pack` 专科与算力按需登记**：`medcare pack recommend` 检测病例模态与硬件档位（`auto | cpu | gpu-16g | gpu-24g | gpu-32g | gpu-64g | uma-128g`），面向个人/家庭照护默认选定 12 槽位（`S1`–`S12`）硬件可承载的最优临床模型（不自动下载权重；需纯商用合规时传 `--commercial-only` 或设 `MEDCARE_COMMERCIAL_ONLY=1`）；`medcare pack enable` 写入 `state/packs.json` 状态（可选 `--model-root` 哈希清单预检）。
4. **三轨交付与明确审计边界**：输出经 `check1..check6`（`tol=0.0` 精确验账）核验的**《临床医生 MDT 参考简报》**与**《患者及家属门诊沟通单》**（`verify-all`，连同工作区入库/MCP/模型包由 `medcare check` `C0`–`C9` 审计）；同时支持独立生成 **`0700`/`0600` 私有手机看诊/照护卡**（`medcare build-cards` -> `cards/`，由编译器自带的确定性启发式正则初筛 `clinical_humility_heuristic_check` + 强制人工/医师临床签核边界 `requires_human_clinical_signoff: true`、固定枚举 `scene_preset` 外发提示词白名单、默认 `<= 2` 项请示防过载及 `medcare check-layout --zero-layer` 独立把关；当前 `medcare check` 不审计 `cards/` 目录）。

![MedCare v2.0 三层解耦拓扑与 7 包按需架构图](docs/assets/medcare-architecture-zh.png)

> **临床与合规免责声明**：本项目系按 `Apache-2.0` 协议开源的临床信息整理与定量影像科研辅助工具（`"AS IS"`），**不属于**获批医疗器械（NMPA / FDA / CE），任何输出均**不可**替代主诊医师、放射科、麻醉科及病理科基于医院原片与病理金标准的临床决策。

---

## 一、MedCare 解决什么痛点？靠什么原理解决？

临床上如果直接把手机拍的化验单或 8 位微信截图塞进通用大模型聊天框，会撞上三个致命硬伤。MedCare 从架构底层逐一解决：

| 直接用通用大模型聊病历的三大痛点 | MedCare 的核心工程与医学解决原理 | 医生与患者家属直接拿到的成果 |
|---|---|---|
| **1. 医学算术幻觉与跨院单位错乱**<br>大模型心算 `MELD-Na / ALBI / eGFR` 易出错，常漏看跨院单位跳变（`g/L ↔ mg/L`）或慢病药术前停药窗口（如达格列净酮症风险）。 | **本地确定性临床公式与守恒对账引擎（36项CPU工具）**<br>所有生理量表、`check1` 守恒核验（`4` 类内生生化恒等式：`TBil = DBil + IBil`、`TP = Alb + Glb`、`A/G`、`WBC` 五分类和，零适用项 `PASS` 不代表已核验化验；另含独立引流与可选缓存肝段校验）、药检冲突与术后胰瘘/哨兵出血规则均由确定性 Python 代码实算——**零大模型心算**。 | 经过恒等式验账的住院 HIS 式纵向化验总表、`ARISCAT / RCRI / Caprini / NRS-2002` 风险卡及家属门诊大字手写单。 |
| **2. 普通截图丢失 16-bit 物理值与三维空间**<br>截图丢失原始 `HU / ADC / PDFF` 定量，多期增强存在屏气错层，无法测算肿瘤与胰周血管的三维净距和接触弧度。 | **16-bit 原像素物理测绘 + 可选跨模态 3D AI 互证**<br>直读原始 DICOM 体素，用 `SimpleITK` 做三维呼吸弹性配准与 360° 血管接触角扫描，并融合 CT（`PANORAMA`）与 MR（`PANTHER`）生成**外科切缘不确定性警戒环**。 | 零层平铺 Paper 级外科主任简报（**附医院 PACS 精确序列与层号**）、免插件 360° 可旋转 **3D WebGL 模型**与标准 **`DICOM-SEG`**。 |
| **3. 上传原始光盘与拍单泄露患者隐私**<br>带姓名的住院单上传公有云 OCR 或把整套光盘发到公网会导致严重隐私泄露。 | **本地只读专卷 + 无状态短进程 GPU 协处理**<br>三维工具在内存剥离 DICOM 身份标签后传输匿名体素流（优先使用可写 `/dev/shm` `0700` 临时目录，不可写时回退系统 `tempdir`）；拍单可走本机纯 CPU `RapidOCR` 零出机，或走受控内网双路核对并在外发在线大模型前由调用方完成脱敏。 | 原始影像只读防篡改、不出内网，每份交付件均带不可变 Git 提交与 `SHA-256` 哈希对账清单（`check1..check6`）。 |

---

## 二、60 秒开箱即用黄金路径（医生配 Agent 零门槛上手）

### 方式 A：复制一句话直接交给您的 AI Agent（最省事）
在 **Claude Code、Orca Bot、Devin、Cursor 或 Codex** 中直接粘贴：
> *“请克隆 `https://github.com/wutonglab/medcare.git`，按根目录 `AGENTS.md` 执行 `bash scripts/setup.sh` 和 `./bin/medcare demo` 验证环境，再运行 `./bin/medcare up ~/medcare-cases/case-01` 帮我建好病例目录，并告诉我把报告和 DICOM 片子放进哪个文件夹。”*

### 方式 B：终端执行 3 条确定性命令

```bash
# 1. 克隆并一键自检（约 20 秒，内置零隐私合成 3D CT + 化验演示，无需准备任何真实数据即可跑通全部 36 项核心工具）：
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. 在代码仓外部创建患者独立目录（自动写入 MCP 配置并以 O_NOFOLLOW 原子安装全部 5 个内置 Skill）：
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # 可选：orca | devin | claude | cursor | codex

# 3. 把手头文件直接放进两个目录，再跑一次 medcare up 即自动读取：
#    • 医院 PDF 报告、化验单照片      -->  ~/medcare-cases/case-01/inbox/
#    • 医院光盘或云胶片 .dcm 文件夹   -->  ~/medcare-cases/case-01/raw/<检查名称>/
#    • 核对后的时间轴与结构化 CSV     -->  ~/medcare-cases/case-01/records/ 与 imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude

# 4. 检测病例专科模态与硬件档位，按需登记专科包状态（仅写 state/packs.json，不自动下载或挂载权重）：
./bin/medcare pack recommend ~/medcare-cases/case-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/case-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/case-01 hepatobiliary-gpu                             # 可选：--model-root <dir> | --commercial-only
./bin/medcare pack enable ~/medcare-cases/case-01 spine-mri-gpu                                 # 完整命令见 docs/ARCHITECTURE.md
./bin/medcare pack enable ~/medcare-cases/case-01 general-multimodal-gpu                        # 个人/家庭默认开箱即用，上游 HAI-DEF 条款仍适用

# 5. 一键生成零层平铺《家属门诊沟通单》与《临床医生 MDT 参考简报》、手机看诊卡包及 C0-C9 闭环审计：
./bin/medcare build-papers ~/medcare-cases/case-01 --out-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/case-01 --reports-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare build-cards ~/medcare-cases/case-01/cards-spec.json --out ~/medcare-cases/case-01/cards --json
./bin/medcare plan ~/medcare-cases/case-01 --output ~/medcare-cases/case-01/state/plan.json
./bin/medcare check ~/medcare-cases/case-01 --plan ~/medcare-cases/case-01/state/plan.json
```

### 七大跨专科声明式模型包（`medcare pack` · `N=7` 包、`26` 条目录项 → `24` 款独立模型）

| 模型包 ID | 算力层 | 目录额定 RAM / VRAM / UMA | 许可证分级 | 适用专科与固定版本上游核心组件 |
|---|---|---|---|---|
| `core-cpu` | CPU（内置） | `2.0` / `0` / `0 GiB` | `commercial_ok` | 36 项确定性临床公式、16-bit DICOM 物理值、`SimpleITK` 配准、MPR/CPR/WebGL、`DICOM-SEG` 与 `check1..check6`（含本地 `RapidOCR`） |
| `voice-clinic-cpu` | CPU | `1.5` / `0` / `1.8 GiB`（可选 `2.4G`） | `attribution_required` | 离线门诊/查房语音转写（`FunAudioLLM/SenseVoiceSmall` + `Systran/faster-whisper-small` + 可选 `faster-whisper-large-v3-turbo`） |
| `research-rag-cpu` | CPU | `0.9` / `0` / `1.2 GiB`（可选 `2.8G`） | `commercial_ok` | `ncbi/MedCPT` 双编码器（上游 `NCBI Public Domain Notice`，目录标 `CC0-1.0`）+ 可选 `BAAI/bge-m3` + `PyRadiomics / tableone / lifelines` |
| `hepatobiliary-gpu` | GPU | `16.0` / `16.0` / `32.0 GiB` | `non_commercial_research_only`* | 肝胆胰腹盆 CT/MR + 胸片 + 离线单据核对（`TotalSegmentator`、`MONAI DiNTS`、`PANTHER`、`Merlin`、`TorchXRayVision`、`RapidOCR`、*`PANORAMA`、*`Qwen2.5-VL-3B`） |
| `spine-mri-gpu` | GPU | `6.0` / `4.0` / `4.0 GiB` | `lgpl_subprocess`* | 脊柱 MRI/CT（`neuropoly/totalspineseg` `LGPL-3.0-only` 独立 CLI 子进程 + `vertebrae_body` `Apache-2.0` + 可选代码与权重均限非商用科研的 *`SpineNet`） |
| `dental-cbct-gpu` | GPU | `12.0` / `12.0` / `12.0 GiB` | `attribution_required` | 口腔颌面 CBCT/全景片（`SlicerDentalSegmentator` + `TotalSegmentator` 77 类牙位/颅颌面骨 + 可选 `ToothFairy2`） |
| `general-multimodal-gpu` | GPU | `6.0` / `10.0` / `58.5 GiB` | `gated_terms_required`* | 交互分割 `MedSAM` + `BiomedCLIP` + 可选科研权重 *`MedSAM2` + 可选受控条款 `MedSigLIP-448` / `MedGemma`（`4B` / `27B`） |

*目录对账与门禁契约：`packs_catalog.json` 共 `26` 条目录项，扣除内置 `core-cpu` 工具底座并将 `TotalSegmentator` 三包分任务合并去重得 `23` 款目录模型，加内置 `RapidOCR` 合计 **`24` 款独立模型**（`#1–#8` 已接入 `worker.py` 在线 MCP 与 `medcare up`；`#9–#24` 登记工作区状态后经外部独立 CLI/脚本 + `import-nifti`/`inbox/` 回流，在线 `box_guided_2d` 实为纯 CPU `OpenCV GrabCut`）。`medcare pack enable` 仅写入病例状态 `state/packs.json`、不自动下载或挂载权重，`--model-root <dir>` 为可选项（传入时 CLI 预检要求无软链目录内含非全局可写的 `medcare_models_manifest.json` 或 `LEDGER.json`，仅含 `SHA256SUMS` 会被拒绝）；个人/家庭非商用模式在 `recommend`/`enable`/`run` 与 GPU Worker 中默认开启并完整披露上游 SPDX 许可证（保留 `--allow-noncommercial` 与 `--accept-gated-terms` 向后兼容），显式传入 `--commercial-only` 或设置 `MEDCARE_COMMERCIAL_ONLY=1`（或 `MEDCARE_ALLOW_NONCOMMERCIAL=0`）时严格拦截非商用模型（`PANORAMA`、`Qwen2.5-VL-3B`、`SpineNet`、`MedSAM2`）并平滑回退至商用/署名替代项。*

### 十二槽位能力归并与硬件自适应管线（`pipeline_slots` · 同类项零重复并发）

`medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` 将 `25` 条外部目录项（去重得 `23` 款独立外部模型 + 内置 `RapidOCR` = **`24` 款纳管模型**）按临床四阶段归并为 **12 个互不重叠的能力槽位（`S1`–`S12`）**，每个槽位均保底纯 CPU `core-cpu` 可执行回退，且同一任务（或 `S6`/`S9` 正交子角色）**最多仅选定 1 个**最优匹配模型，杜绝同类竞争模型重复加载：
- **阶段一 `intake`（入库归集）**：**`S1` 离线化验/报告 OCR**（`cpu_fallback`：`RapidOCR` PP-OCRv4 + `check1` 生化守恒；GPU 科研双路核对：`Qwen2.5-VL-3B`）· **`S2` 离线门诊/查房语音转写**（`cpu_fallback` 纯文本归集；`subprocess_cpu` 内存递进：`faster-whisper-small` `1.0G` MIT → `SenseVoiceSmall` `1.5G` → `faster-whisper-large-v3-turbo` `2.4G` RAM、`0` VRAM）。
- **阶段二 `imaging`（定量三维影像）**：**`S3` 全身 3D CT/MR 解剖与肝段/血管底座**（`cpu_fallback`：16-bit `HU/ADC/PDFF` + `SimpleITK` 三维配准；GPU：`TotalSegmentator` `gpu-16g` 走 `fast`、`gpu-24g+` 走 `full`）· **`S4` 增强 CT 胰腺肿瘤与导管/血管分割**（`cpu_fallback`：多期 HU 与血管接触几何；GPU 商用：`MONAI DiNTS` `6.8G`；GPU 科研全类：`PANORAMA` 6 类 `12.5G`）· **`S5` 增强 MRI 胰腺肿瘤分割**（`cpu_fallback`：`ADC/PDFF/R2*` 与动态曲线；GPU：`PANTHER` Task 1 `7.5G`）· **`S6` 全脊柱 3D 分割与退变分级**（`cpu_fallback`：矢/轴位几何与椎管测量；`segmentation` 子角色：`TotalSegmentator:vertebrae_body` `4.0G` Apache-2.0 或 `TotalSpineSeg` `3.5G` LGPL 子进程；`grading` 子角色：`SpineNet` `2.2G` 科研分级）· **`S7` 口腔 3D CBCT 分割**（可选专科；`cpu_fallback`：CBCT MPR/CPR；按档位递进 `gpu-16g` `DentalSegmentator` `4.2G` → `gpu-24g` `ToothFairy2` `8.5G` → `gpu-32g+` `TotalSegmentator:teeth+craniofacial` `10.5G`）· **`S8` 通用交互病灶分割**（`cpu_fallback`：`core-cpu` `roi`/`quant`/`quant_3d`/`segment_3d` 16-bit 定量与卡尺测量，注 `box_guided_2d` `OpenCV GrabCut` 须启用可选 `gpu` 插件；GPU 商用 2D：`MedSAM` `2.4G`；GPU 科研 3D 传播：`MedSAM2` `3.6G`）。
- **阶段三 `screening`（二审与分诊）**：**`S9` 胸腹 3D CT 二审与 2D 胸片筛查**（`cpu_fallback`：确定性专科核查表；3D CT 子角色：`Stanford Merlin` `5.2G`；2D 胸片子角色：`TorchXRayVision` `1.3G`）· **`S10` 2D 医学影像零样本模态/切面分诊**（可选；`cpu_fallback`：确定性 DICOM Tag 路由；GPU 轻量：`BiomedCLIP` `1.9G` MIT；GPU 高清：`MedSigLIP-448` `4.2G` 门控）。
- **阶段四 `evidence_reasoning`（循证与推理初筛）**：**`S11` 离线临床指南与文献 RAG**（`cpu_fallback`：离线 `core-cpu` 本地病历与四路证据锚点复核、零外网检索；`subprocess_cpu` 内存递进：`MedCPT` Query+Article 英文双塔耦合项 `0.9G` → `BAAI/bge-m3` 中英双语 `2.8G` RAM、`0` VRAM）· **`S12` 离线多模态临床推理初筛**（`cpu_fallback`：确定性临床公式 + 四路证据分离；`gpu-16g..gpu-32g` 门控：`MedGemma 1.5 4B` `9.8G`；`gpu-64g` / `uma-128g` 门控：`MedGemma 27B` `58.5G` VRAM/UMA 及主机内存同时满足）。

---

## 三、硬件准备清单、GPU 显存可视化选型与七重隐私防线

### （a）虚拟机 / 主机要求（纯虚机核心版 **0 GPU 依赖**）
- **单机开箱版**：1 台 Linux（Ubuntu 22.04/24.04）或 macOS 虚机/电脑 · `2–4 vCPU` · **`8–16 GiB 内存`** · Python `3.11+` · 约 `30 GB SSD`（即可运行全部 **36 项核心 MCP 工具**）。
- **双 VM 高安全隔离版**（可选，见 [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md)）：`MedCare VM` + `Storage VM`（`NFSv4.1 ro,root_squash` 只读影像卷）+ `mcview` 低权限账户 + `OpenSSH ForceCommand` 锁定。

### （b）可选 GPU 与模型包内存选型（`18/24` 款 GB10 零 PHI 实测 vs. `6/24` 款目录额定）

![MedCare v2.0 18款GB10实测与6款目录额定显存对比图](docs/assets/medcare-gpu-memory-zh.png)

远端 SSH GPU 调用采用按次短生命周期进程并在退出时交由内核回收 CUDA 显存（本机直连客户端路径在当前进程执行、不逐次新建 SSH Worker，且双路单据对账 `gpu_vlm_dual_intake` 在同一流程并用 `RapidOCR` + `Qwen2.5-VL-3B`，约 `80–120 MiB` `.nii.gz` 掩膜缓存在 CPU 控制面复用），因此**串行 GPU 容量由单次串行任务峰值决定，而非 `N=24` 款简单累加**：
- **`18/24` 款（`75.0%`，基线 `N=24`）已完成 DGX Spark GB10 断网合成零 PHI 基准实测**（总统一内存 `121.69 GiB` / 首轮可用约 `118 GiB`，`HF_HUB_OFFLINE=1`，受测运行后 `/dev/shm` 均 `0` 残留）：含 **`15` 款 GB10 CUDA 13.0**（其中 `#19+#20` `MedCPT` Query+Article 为双塔联合实测 `851.52 MiB` / `0.83 GiB`）与 **`3` 款 `0 GiB` CUDA 的 Armv9 Grace CPU 模型**（独立 RSS：`RapidOCR` `1,089.42 MiB`、`faster-whisper-large-v3-turbo` `2,194.82 MiB`；`faster-whisper-small` 首轮与 `SenseVoiceSmall` 合跑无独立 RSS），最高峰为 **`MedGemma 27B` `51.59 GiB`（`52,833.14 MiB`）CUDA allocated（`3.78 tok/s`）**与 **`MedGemma 1.5 4B` `8.18 GiB`（`18.30 tok/s`）**，**其余 `16` 款实测均 `<= 4.15 GiB`**（`TotalSpineSeg` `4.15 GiB`）。
- **`6/24` 款（`25.0%`，基线 `N=24`，`#2–#7`：`PANORAMA`、`PANTHER`、`MONAI DiNTS`、`Merlin`、`TorchXRayVision`、`Qwen2.5-VL-3B`）**：代码已接入 `worker.py` 并通过单测，按 **`packs_catalog.json` 目录额定 VRAM/UMA**（`1.3–12.5 GiB` VRAM / `2.0–16.5 GiB` UMA）纳管，共享库入库与合成零 PHI 基准收据待补。
- **四档硬件容量规划（严格区分实测值与规划建议）**：**档位 0（`cpu`）** `0 GiB` 显存运行 36 核心工具与 CPU 级模型包（`voice-clinic-cpu`、`research-rag-cpu` 及本地 `RapidOCR`）；**档位 1（`gpu-16g`）** 独显 `16 GiB VRAM` + 主机 `32 GiB RAM`（建议可写 `/dev/shm >= 8 GiB`）或 `32 GiB UMA`，满足已实测 17 款非 27B 模型串行峰值（最高 `8.18 GiB`）并按目录额定覆盖 `#2–#7`（大卷实测待补）；**档位 2（`gpu-24g` / `uma-128g`）** 独显 `24 GiB VRAM` 预留薄层滑窗余量，**DGX Spark GB10（总 UMA `121.69 GiB` / 可用约 `118 GiB`）已实测承载 `MedGemma 27B` BF16（`52,833.14 MiB` / 约 `51.59 GiB` allocated）及 17 款合成基准**；**档位 3（科室扩展规划档：`>=48 GiB` VRAM / `>=64–128 GB` UMA）** 为规划建议（*`48 GiB` 独显无法容纳实测 `52,833.14 MiB`（`51.59 GiB`）的 BF16 `MedGemma 27B`；若跑 BF16 `27B`，`>=64 GiB` UMA 或 `>=80 GiB` 独显属容量规划建议而非已实测最低门槛，须保留运行时余量并在目标硬件实测验证，或改用量化部署；现行 `medcare ward` 仅提供 `0700` 多床位隔离看板，不内置常驻 GPU 调度器*）。

### （c）按执行路径界定的临时目录、调用方 OCR 脱敏与哈希清单校验边界
- **条件化 `/dev/shm` 临时目录（`_shm_dir()`）**：`worker.py` 在 `/dev/shm` 存在且可写时优先创建 `0700` 临时目录并在 `finally` 清理；**若目标机无 `/dev/shm` 或不可写，会回退系统默认 `tempdir`（可能落盘）**，生产部署须巡检 `/dev/shm` 权限。
- **3D 匿名体素 vs. 远端单据原图传输与调用方前置脱敏**：三维分割/二审工具在内存剥离 DICOM 标签后仅发匿名体素；远端单据工具（`gpu_ocr_inbox_image`、`gpu_vlm_dual_intake`）会将 `inbox/` 原图字节发往受控 GPU Worker 且返回未自动去标识字段（单路返回 `extracted_text` 与 `source_relpath`；双路返回 `source_relpath`、`vlm_key_findings`、`consensus_rows`、`vlm_all_extracted_labs`，不含 `extracted_text`）。要求单据零出机时须仅用本机纯 CPU `medcare up`（`RapidOCR`），且**两路 OCR 输出送往在线大模型前均须由调用方先行脱敏**。
- **CLI 预检 vs. Worker 运行时哈希清单校验范围**：可选 CLI `pack enable --model-root <dir>` 预检接受无软链目录下的非全局可写 `medcare_models_manifest.json` 或 `LEDGER.json`；Worker 运行时（`O_NOFOLLOW`）在共享根 `MEDCARE_MODEL_ROOT` 下强制要求 `medcare_models_manifest.json`，且对 `TotalSegmentator`（#1）、`PANORAMA`（#2）、`PANTHER`（#3）（及 MONAI `.pt` 回退）始终强制校验 `medcare_models_manifest.json` SHA-256；对默认本地候选目录下的安全格式 `MONAI DiNTS`（#4 `JSON+safetensors`）与 `Qwen2.5-VL`（#7）不强制要求清单文件，仅在清单存在时校验清单内已登记条目；对 `Merlin`（#5）与 `TorchXRayVision`（#6）直调上游加载器。

---

## 四、深入文档、社区开源致谢与许可证

- **[《系统总体架构与 24 模型作战手册（docs/ARCHITECTURE.md）》](docs/ARCHITECTURE.md)** · **[《5 分钟快速上手》](docs/QUICKSTART.md)** · **[《DGX Spark GB10 部署指南》](docs/DEPLOY-DGX-SPARK.md)** · **[《GPU 插件手册》](plugins/gpu/README.md)** · **[《双 VM 部署手册》](docs/DEPLOY-VM.md)**
- **[《第三方开源组件与学术论文引用清单（THIRD_PARTY_NOTICES.md）》](THIRD_PARTY_NOTICES.md)**：完整收录 **7 大包全部 `24` 款独立外部模型**（`TotalSegmentator`、`PANORAMA`、`PANTHER`、`MONAI DiNTS`、`Stanford Merlin`、`TorchXRayVision`、`Qwen2.5-VL-3B`、`RapidOCR`、`TotalSpineSeg`、`SpineNet`、`SlicerDentalSegmentator`、`ToothFairy2`、`MedSAM`、`MedSAM2`、`BiomedCLIP`、`SenseVoiceSmall`、`faster-whisper-small`、`faster-whisper-large-v3-turbo`、`MedCPT` 双编码器、`BAAI/bge-m3`、`MedSigLIP-448`、`MedGemma` `4B`/`27B`）及 `SimpleITK`、`pydicom`、`highdicom`、`OpenCV`、`mcp` 的上游仓库、上游许可证与目录字面值区分、代码/权重边界及学术文献引用。本仓不打包分发任何第三方模型权重。
- **许可证**：**[Apache License 2.0](LICENSE)** · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
