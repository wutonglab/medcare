# MedCare

**个人与家庭终身医疗资料库 —— 用好「门诊 5 分钟」**

**[English](README.md)** | **简体中文** · **[5 分钟上手](docs/QUICKSTART.md)** · **[系统总体架构](docs/ARCHITECTURE.md)** · **[DGX Spark 部署](docs/DEPLOY-DGX-SPARK.md)** · **[第三方开源与致谢](THIRD_PARTY_NOTICES.md)** · **[Apache-2.0](LICENSE)**

`v2.2.0` · `Zero-PHI 开源引擎仓` · `0700 本地私密病历库` · `0 GPU 核心（36 项 MCP 工具）` · `12 槽位 / 24 款医学模型` · `16-Bit 三维 DICOM` · `Devin | Cursor | Claude Code | Codex | Orca`

MedCare 是一套开源引擎（`Apache-2.0`，代码仓零患者隐私数据），用于在代码仓外部构建**个人与家庭终身医疗资料库**（`~/medcare-cases/`），统一纳管跨医院、跨 **1 年、3 年、5 年乃至 10–20 年以上**的 PDF 报告、化验单、慢病用药、云胶片与 16-bit DICOM 光盘。依托 **36 项纯 CPU 核心 MCP 工具**（`0 GPU` 开箱即用）与可选无状态 GPU 插件（**12 个互不重叠能力槽位 · 24 款纳管医学模型 · +6 项 GPU 工具 = 42 项 MCP 工具**），无论是看诊前**一次性生成**，还是随新化验、新影像入库**异步持续刷新**，系统始终沉淀并更新**三份版式稳定的模板化常备报告**。

```mermaid
flowchart LR
  subgraph Vault["0700 本地私密病历库（真实家庭病历 · 1–20+ 年）"]
    V1["跨院 PDF 报告与化验单"]
    V2["云胶片与 16-Bit DICOM 光盘"]
    V3["用药、手术与居家观察"]
  end

  subgraph Engine["MedCare 零隐私开源引擎（本机 CPU + 可选受信任 GPU）"]
    E1["36 项纯 CPU MCP 工具（0 GPU）"]
    E2["check1..check6 + C0–C9 闭环审计"]
    E3["12 槽位 / 24 模型按需规划"]
  end

  subgraph Outputs["三份模板化持续演进的常备报告"]
    T1["第一层 · 家属通俗沟通单（01 HTML）"]
    T2["第二层 · 门诊 5 分钟看诊卡（手机 HTML / 可选 PNG）"]
    T3["第三层 · 医学专家快速预览简报（02 HTML + 人工核对 PACS）"]
  end

  Vault --> Engine --> Outputs
```

> **非诊断临床边界声明：** MedCare 系按 `Apache-2.0` 协议开源（`"AS IS"`）的个人健康资料治理与定量影像研究辅助工具，**不属于**获批医疗器械（NMPA / FDA / CE）。一切临床诊断、分期与治疗方案决定权始终归属主诊医师。

---

## 为什么需要 MedCare —— 两个真实的现实痛点

1. **通用聊天大模型装不下跨年、多模态的复杂病历**
   今天的医院信息化已十分成熟，患者完全可以把自己的化验单、PDF 检查报告、云胶片乃至整张 16-bit DICOM 光盘带回家或下载保存。但把碎片截图塞进通用消费级大模型（如豆包、ChatGPT）往往事与愿违：上下文装不下跨年多院病史，模型心算 `MELD-Na / ALBI / CKD-EPI 2021` 易出错、漏看跨院单位切换（`g/L` 与 `mg/L`），8 位截图直接丢失 16-bit `HU / ADC / PDFF` 原始体素物理值，碎片化回答极易引发严重误读与家庭焦虑。

2. **「门诊 5 分钟」的巨大信息落差**
   在高负荷的大型三甲医院专科门诊（乃至专家号、国际医疗部），单次面对面问诊窗口通常只有 **5–10 分钟**，许多时候**不足 5 分钟**。诊桌一侧是拥有数十年临床经验的医学博士，另一侧是毫无医学背景、怀抱厚厚一摞跨院资料袋的患者与家属。缺乏双向对齐的结构化准备，宝贵的几分钟往往消耗在翻找旧单据上，难以聚焦真正关键的临床决策。

---

## 三层递进宗旨 —— 三份稳定演进的常备报告

每当新的化验单、处方、门诊记录或 DICOM 影像进入 `~/medcare-cases/<case>/`（既可在就诊前经 `medcare up` 一次性归集生成，也可在多年随访中经 `medcare intake-commit` / `add-labs` 配合 `render-reports` / `build-papers` / `build-cards` 及 6 个内置 Agent Skill 异步增量刷新），MedCare 围绕固定模板持续维护三层交付物：

- **第一层 —— 正确认知数据，极大降低误解（尊重知情权）** -> *《患者及家属通俗沟通单》（`01-family-outpatient-guide.html`）*
  以本地确定性临床公式与 `tol=0.0` 原值精确核对的化验对比表（`build-papers` + `verify-all`）为底座，提供沉稳、一致、合乎医学常识的白话沟通单，大幅降低公网碎片问答带来的误读风险。

- **第二层 —— 用好「门诊 5 分钟」，降低医患沟通门槛** -> *「门诊 5 分钟」手机看诊卡（`cards/index.html` + `card-*.html`）*
  按声明式卡片规格编译 `1080px` 手机看诊卡组（`medcare build-cards`，含 `route | script | exams | notes | care` 五类 HTML 卡片，配置渲染器并加 `--render-png` 可同步导出 `@2x` PNG），帮助零医学背景的家属带着 2–3 个优先问题高效问诊、快速回应病史追问。

- **第三层 —— 为医学专家提供有事实、有化验依据、有原始出处的跨年病历快速预览** -> *《临床专家快速预览简报》（`02-clinician-mdt-review-paper.html`）*
  在 `build-papers` 自动生成的确定性基线（生理/围术期评分、近期验账化验表、四路证据分区与已审计 DICOM 序列目录）之上，结合 `clinical-review` Skill 与人工核对组装横跨 **1 至 20 年以上**的病程拐点及 MCP 实测 16-bit DICOM / **PACS 序列与层号锚点**（经 `render-reports` 重新签章验账），供专家在数分钟内准确审阅复杂跨年病例。

---

## 快速上手（纯 CPU 零显卡核心）

### 方式 A：复制一句话交给您的 AI Agent
在 **Devin、Cursor、Claude Code、Codex 或 Orca Bot** 中粘贴（请将 `--agent` 设为所用客户端 `devin | cursor | claude | codex | orca`；省略 `--agent` 时默认仅配置 `devin`）：
> *“请克隆 `https://github.com/wutonglab/medcare.git`，按 `AGENTS.md` 执行 `bash scripts/setup.sh` 和 `./bin/medcare demo` 完成自检，再运行 `./bin/medcare up ~/medcare-cases/family-01 --agent claude` 建好家庭资料库，并告诉我把 PDF 报告和 DICOM 影像放进哪个目录。”*

### 方式 B：终端三步执行

```bash
# 1. 创建 .venv 并跑通全量单测套件（setup.sh），随后运行约 5–10 秒的零隐私合成 36 工具演示（demo，0 GPU）
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. 在代码仓外创建 0700 私密病历库；放入 inbox/ 与 raw/<检查名>/，将 records/ 与 imaging/ 模板占位行
#    替换为人工核对记录后重跑 medcare up
./bin/medcare up ~/medcare-cases/family-01 --agent claude   # orca | devin | claude | cursor | codex | none
#    • 医院 PDF 报告、化验单照片、病程笔记  -->  ~/medcare-cases/family-01/inbox/
#    • 云胶片 .dcm 目录或医院 DICOM 光盘   -->  ~/medcare-cases/family-01/raw/<StudyName>/
#    • 已核对纵向 CSV（含 records/vitals_io.csv 年龄/性别）与 imaging/reports.md
./bin/medcare up ~/medcare-cases/family-01 --agent claude

# 3. 生成并审计第一/三层双轨报告（默认读取已核对 records/vitals_io.csv 中的年龄/性别；若在命令行用示例
#    --age 70 --sex F 覆写，以下四条命令须传入完全一致的 --age/--sex 参数以保持 eGFR 对账一致）
./bin/medcare build-papers ~/medcare-cases/family-01 --out-dir ~/medcare-cases/family-01/reports
./bin/medcare verify-all ~/medcare-cases/family-01 --reports-dir ~/medcare-cases/family-01/reports
./bin/medcare plan ~/medcare-cases/family-01 --output ~/medcare-cases/family-01/state/plan.json
./bin/medcare check ~/medcare-cases/family-01 --plan ~/medcare-cases/family-01/state/plan.json

# 编写或由 Agent 生成 cards-spec.json 后（见 medical-report-typesetting Skill），编译并校验第二层手机 HTML 看诊卡：
./bin/medcare build-cards ~/medcare-cases/family-01/cards-spec.json --out ~/medcare-cases/family-01/cards --json
./bin/medcare check-layout ~/medcare-cases/family-01/cards --zero-layer
```

`medcare up` 离线提取 `inbox/` 草稿（`pdftotext` 仅读取 PDF 内嵌文本层、不对扫描件执行 OCR；扫描版 PDF 须具备 Poppler `pdftoppm` 配合本地 `RapidOCR`/`Tesseract` 执行有界分页光栅化 OCR 并标 `needs_human_review`，缺少 `pdftoppm` 或 OCR 后端时将被跳过并单独列于 `inbox_skipped`、与 MCP `READY` 解耦），索引原始 16-bit DICOM，合并写入工作区 MCP 配置，在锁定 `root_fd` 下以单文件 `O_NOFOLLOW` 安装全部 **6 个内置 Agent Skill**（`medcare-autopilot`、`medcare-onboarding`、`medcare-pack-ops`、`clinical-review`、`medical-report-typesetting`、`hospital-portal-intake`），并执行 `probe`（校验 36 或 42 项工具注册、核心读取/首帧调用，以及在启用 GPU 插件时仅探测 `gpu_status`、不触发 `#1–#8` 模型推理）。

### 方式 C：统一 All-in-One 容器与报告门户（`docker compose` / GHCR）
单容器自适应运行（`auto | lite | standard | full`）全部 **36 项纯 CPU MCP 工具**、**统一报告门户 v2**（`http://<host>:8088/`，默认 Compose 绑定本机回环 `127.0.0.1:8088`，门户索引独立落于 `/run/medcare/portal` 以保持 `/data/reports` 临床验签纯净）、无头 Chrome 中文字体排版质检（`check-layout --browser-cjk`）以及隔离有头 Chrome + 本机回环默认 `medcare/medcare` RDP（`127.0.0.1:13389`）+ 本机 CDP（`127.0.0.1:9223`）；`v*` 发版标签自动推送预构建镜像至 `ghcr.io/wutonglab/medcare:<tag>` 与 `:core-<tag>`（`:latest` 与 `:core` 仅跟踪正式稳定版，详见 [`docs/DEPLOY-CONTAINER.md`](docs/DEPLOY-CONTAINER.md)）：

```bash
mkdir -p ~/medcare-data/cases ~/medcare-data/reports && chmod 700 ~/medcare-data/cases ~/medcare-data/reports
MEDCARE_CASES_HOST_DIR=~/medcare-data/cases MEDCARE_REPORTS_HOST_DIR=~/medcare-data/reports \
  HOST_UID="$(id -u)" HOST_GID="$(id -g)" docker compose up -d
# 发版标签同步发布至 ghcr.io/wutonglab/medcare:<tag>（:latest 与纯核 :core 仅跟踪正式稳定版）；
# 非回环 RDP 暴露或裸 `docker run` 须挂载 0600 权限的 6–8 位自定义口令文件，详见 docs/DEPLOY-CONTAINER.md。
```

---

## 技术架构与能力底座

### 1. 纯 CPU 确定性核心（`0 GPU` · `2–4 vCPU` · `8–16 GiB 内存`）
`src/medcare_engine/` 运行于 Linux 或 macOS（`Python 3.11+`，约 `30 GB` 磁盘），**零 GPU 依赖**（`reconcile check2` 静态禁止 `import torch`/CUDA）。全部 **36 项核心 MCP 工具**由本地受测 Python 代码确定性实算（`medcare demo` 在合成数据上端到端实跑全部 36 项工具）：
- **纵向病历与临床量表（9 项）**：`patient_files`, `patient_text`, `labs`, `labs_overview`, `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit`（含 `CKD-EPI 2021`, `MELD-Na`, `ALBI`, `ARISCAT`, `RCRI`, `Caprini`, `NRS-2002`, `ISGPS` 及围术期慢病药停药洗脱提醒）。
- **16-Bit DICOM 阅片与剂量审计（9 项）**：`studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status`.
- **三维物理测绘、弹性配准与外科规划（18 项）**：`quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen`, `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg`.

### 2. 可选无状态 GPU 插件（`12` 个能力槽位 · `24` 款纳管模型 · `+6` 项 MCP 工具）
启用 `plugins/gpu/` 后扩展 **6 项 MCP 工具**（`gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` -> **合计 42 项 MCP 工具**）。`medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` 为纯 CPU 只读规划命令（不加载模型权重、亦不要求预先启用 GPU 插件）：将 `packs_catalog.json` **7 大包**共 `26` 条目录项——扣除内置 `core-cpu` 底座（余 `25` 条外部项）并将 `TotalSegmentator` 三个分任务条目合并去重得 **`23` 款目录模型**，加目录外内置 `RapidOCR` 合计 **24 款纳管模型**——归并为 **12 个互不重叠的能力槽位（`S1`–`S12`）**，每槽均保底纯 CPU `core-cpu` 回退且零同类重复：
- **阶段一 `intake`**：`S1` 离线单据/报告 OCR（`RapidOCR` / `Qwen2.5-VL-3B`）· `S2` 离线门诊/查房语音转写（`faster-whisper-small`, `SenseVoiceSmall`, `faster-whisper-large-v3-turbo`）。
- **阶段二 `imaging`**：`S3` 全身 3D CT/MR 解剖底座（`TotalSegmentator`）· `S4` 增强 CT 胰腺肿瘤/血管（`MONAI DiNTS` / `PANORAMA`）· `S5` 增强 MRI 胰腺分割（`PANTHER`）· `S6` 全脊柱 3D 分割与退变分级（`TotalSegmentator:vertebrae_body` / `TotalSpineSeg` + `SpineNet`）· `S7` 口腔 3D CBCT（`DentalSegmentator` / `ToothFairy2` / `TotalSegmentator:teeth+craniofacial_structures`）· `S8` 交互病灶分割（`MedSAM` / `MedSAM2`；`box_guided_2d` 为 `plugins/gpu` 内纯 CPU `OpenCV GrabCut`）。
- **阶段三 `screening`**：`S9` 3D CT 全卷二审（`Stanford Merlin`）与 2D 胸片筛查（`TorchXRayVision`）· `S10` 零样本模态/切面分诊（`BiomedCLIP` / `MedSigLIP-448`）。
- **阶段四 `evidence_reasoning`**：`S11` 离线指南与文献 RAG（`MedCPT` 双编码器 / `BAAI/bge-m3`）· `S12` 离线多模态临床初筛（`MedGemma 1.5 4B` / `MedGemma 27B`）。

**DGX Spark（NVIDIA GB10）实测收据与目录额定预算分层（详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)）：**
- **`18/24` 款已完成断网 GB10 合成零 PHI 基准实测（`75.0%`，基线 `N=24`）**：在 DGX Spark GB10（总统一内存 `121.69 GiB` / 首轮测试前可用约 `118 GiB` UMA，`HF_HUB_OFFLINE=1`；`/dev/shm` 可写环境下受测运行后残留文件均为 `0`）上实测 **`15` 款 GB10 CUDA 13.0**（`#19+#20` `MedCPT` 双塔联合实测 `0.83 GiB`）+ **`3` 款 `0 GiB` CUDA 的 Armv9 Grace CPU 模型**（`RapidOCR`、`faster-whisper-small`、`faster-whisper-large-v3-turbo`），峰值分别为 **`MedGemma 27B` BF16 `51.59 GiB`（`52,833.14 MiB`）CUDA allocated**、**`MedGemma 1.5 4B` `8.18 GiB`**，**其余 `16` 款已实测模型均 `<= 4.15 GiB`**（`TotalSpineSeg` `4.15 GiB`）。
- **`6/24` 款代码已入 `worker.py`·按目录额定纳管（`25.0%`，基线 `N=24`，`#2–#7`）**：`PANORAMA`、`PANTHER`、`MONAI DiNTS`、`Merlin`、`TorchXRayVision` 与 `Qwen2.5-VL-3B` 已接入 `worker.py` 并通过单测，按 `packs_catalog.json` 目录额定 VRAM/UMA（`1.3–12.5 GiB` VRAM / `2.0–16.5 GiB` UMA）纳管，共享库入库与同口径 GB10 合成零 PHI 基准收据待补。
- **按需无状态短进程设计（空闲常驻显存 `0 GiB`）**：远端受限 SSH Worker 调用（`OpenSSH ForceCommand` 锁定 `run-worker`，非法命令返回 `exit 126`）与 `medcare pack run` 子进程在推理结束后立即退出回收 CUDA 显存——在 DGX Spark 等共享主机上保持 **`0 GiB` 空闲显存占用**（本机进程内插件调用则在调用方进程内执行）——并在 `finally` 中清理 `0700` `/dev/shm` 临时目录（若 `/dev/shm` 不可写则回退系统 `tempdir`）。`#1–#8` 经 `worker.py` 与本机 `medcare up` 调用；`#9–#24` 经 `pack run` 或独立离线 CLI/脚本配合 `import-nifti`/`inbox/` 回流。

| 模型包 ID | 算力层 | 推荐硬件档位 | 许可证分级 | 覆盖模态 |
|---|---|---|---|---|
| `core-cpu` | CPU（内置） | `cpu`（`0 GiB` 显存） | `commercial_ok` | 化验、病历、16-bit 3D CT/MR |
| `voice-clinic-cpu` | CPU | `cpu`（`1.5G` 内存） | `attribution_required` | 门诊与查房录音 |
| `research-rag-cpu` | CPU | `cpu`（`0.9–2.8G` 内存） | `commercial_ok` | 离线 PubMed 与中英双语 RAG |
| `hepatobiliary-gpu` | GPU | `gpu-16g` / `gpu-24g` | `non_commercial_research_only`* | 腹盆 CT/MR、胸片、化验单 |
| `spine-mri-gpu` | GPU | `gpu-16g` | `lgpl_subprocess`* | 全脊柱三维 MR/CT |
| `dental-cbct-gpu` | GPU | `gpu-16g`..`gpu-32g` | `attribution_required` | 口腔颌面三维 CBCT |
| `general-multimodal-gpu` | GPU | `gpu-16g` / `uma-128g` | `gated_terms_required`* | MedSAM 2D/3D、CLIP、MedGemma |

**零捆绑权重、哈希清单核验范围与许可证策略：** 本仓**不分发任何第三方模型权重**，全部 `24` 款上游模型的 SPDX 许可证与论文引用见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。`medcare pack enable <case_dir> <pack_id>` 仅写 `state/packs.json`（显式传入 `--model-root <dir>` 时以 `O_NOFOLLOW` 预检 `medcare_models_manifest.json` 或 `LEDGER.json`）。GPU Worker 运行时在共享根 `MEDCARE_MODEL_ROOT` 下强制要求 `medcare_models_manifest.json`，并对 `#1 TotalSegmentator`、`#2 PANORAMA`、`#3 PANTHER`（及 MONAI `.pt` 回退）始终强制校验 SHA-256；对本地安全格式候选 `#4 MONAI DiNTS`（`JSON+safetensors`）与 `#7 Qwen2.5-VL-3B` 在清单存在时校验已登记条目；**`#5 Merlin` 与 `#6 TorchXRayVision` 直调上游加载器、无本仓清单校验**（`#9–#24` 在经 `pack install`/`pack run --model-root` 纳管执行时核验清单）。面向个人/家庭场景默认启用 `personal_noncommercial_default`（跨 `recommend`、`install`、`enable`、`run` 与 GPU Worker 开箱直选硬件匹配的临床模型，同时完整保留上游 SPDX 元数据及 `LicenseRef-Google-HAI-DEF` 等约束条款；保留 `--allow-noncommercial` 与 `--accept-gated-terms` 向后兼容，传入 `--commercial-only` 或设 `MEDCARE_COMMERCIAL_ONLY=1` / `MEDCARE_ALLOW_NONCOMMERCIAL=0` 时严格拦截 `non_commercial_research_only` 模型并回退商用/署名或纯 CPU 替代项）：

```bash
./bin/medcare pack recommend ~/medcare-cases/family-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/family-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/family-01 hepatobiliary-gpu   # 可选：--model-root <dir> | --commercial-only
```

---

## 对账范围、四路证据分离与隐私边界

- **自动基线报告与人工组装边界（`check1..check6` 与 `C0`–`C9`）**：`reconcile check1` 校验 **4 类内生生化恒等式**（`TBil = DBil + IBil`、`TP = Alb + Glb`、`A/G`、`WBC` 五分类和）、术后引流非负、可选缓存肝段和、跨院单位冲突、检验时序因果（`specimen_date <= report_date`）及急变提醒；`check1` 在零适用面板时可空集通过，非空临床证据（适用面板 `> 0`）由 **`medcare check --strict-clinical`（`C1` 门禁）**强制执法（围术期停药洗脱提醒由 `clinical_overview` / `perioperative_risk_card` 计算，不在 `check1` 内）。`build-papers` 自动填入确定性评分、**最近 4 个检验日期**（`data-mc-lab-table="strict"` 由 `check5`/`check6` 按 `tol=0.0` 原记录字符串与数值零误差核对）及**最多 8 条已审计 DICOM 序列目录项**（与化验源锚点 `data-mc-src` 分列）；更长跨年病程拐点与具体病灶 **PACS 序列+层号锚点**（`locate`、`quant_3d`、`vessel_invasion_3d`）需经 `clinical-review` 人工/Agent 组装确认并用 `render-reports` 重新签章。
- **四路证据分离（`C2`）与手机卡契约（`build-cards`）**：`medcare check` `C2` 对双轨 HTML 均审计非诊断表述与零越界处方剂量，并专门要求**《临床专家快速预览简报》（`02`）**具备完整四路 `data-mc-evidence-role` 分区（院方原文 `<q>`、家属观察、非诊断性定量评分、待主诊医师复核问题）及成对 `data-mc-src`/`data-mc-claim` 锚点（不要求家属沟通单 `01` 拆为四区）。`medcare build-cards` 默认生成 `N` 张单卡 HTML + `index.html` + `manifest.json`（不传 `--render-png` 及可用 `image-studio` 渲染器时产 `0` 张 PNG；`medcare check` 不审计 `cards/`），`<= 2` 项上限默认仅作用于 `kind="exams"` 检查对比卡，内置确定性临床谦逊度正则初筛，并输出 `requires_human_clinical_signoff: true` 提示需人工审核（该字段不代表已完成医师签核）。
- **Zero-PHI 公开引擎仓 vs. 受信任边界私密病历库（`C4`/`C5`）**：本公开代码仓不含任何患者隐私（`reconcile check2` 拦截 `.dcm` 二进制、私钥与私有内网 IP），而 `~/medcare-cases/` 存放**真实家庭病历数据**，依赖 `0700` 本地目录隔离（支持 `medcare ward`、`--profile <slug>` 或 [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md) 双虚机只读 `NFSv4.1 ro,root_squash`）。三维/二维 GPU 传输虽剥离 DICOM/NIfTI/EXIF 头部标签，但**完整保留体素/像素灰度与三维空间几何**，不保证消除烧录文字或可重建面部解剖特征，且远端单据 OCR（`gpu_ocr_inbox_image`、`gpu_vlm_dual_intake`）发送 `inbox/` 原图并返回未自动去标识文本。影像与单据均须仅发往**受信任本机或私有内网 GPU Worker**；要求单据零出机时请仅用本机 CPU `medcare up`（`RapidOCR`），任何文本外发在线大模型前须由调用方先行脱敏。

---

## 深入文档、上游开源致谢与许可证

- **使用与部署指南**：[5 分钟快速上手（`docs/QUICKSTART.md`）](docs/QUICKSTART.md) · [统一容器化部署（`docs/DEPLOY-CONTAINER.md`）](docs/DEPLOY-CONTAINER.md) · [系统总体架构（`docs/ARCHITECTURE.md`）](docs/ARCHITECTURE.md) · [DGX Spark GB10 部署指南（`docs/DEPLOY-DGX-SPARK.md`）](docs/DEPLOY-DGX-SPARK.md) · [GPU 插件手册（`plugins/gpu/README.md`）](plugins/gpu/README.md) · [双 VM 高隔离部署（`docs/DEPLOY-VM.md`）](docs/DEPLOY-VM.md) · [Agent 运行手册（`AGENTS.md`）](AGENTS.md) · [版本更新日志（`CHANGELOG.md`）](CHANGELOG.md)
- **开源致谢与学术引用**：[第三方组件与论文引用清单（`THIRD_PARTY_NOTICES.md`）](THIRD_PARTY_NOTICES.md) · [`CITATION.cff`](CITATION.cff) —— 完整列出全部 `24` 款外部医学模型及核心库（`SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, `mcp`）的上游仓库、SPDX 许可证、代码/权重边界与同行评议论文。本仓不分发任何第三方模型权重。
- **许可证与社区治理**：[Apache License 2.0（`LICENSE`）](LICENSE) · [贡献指南（`CONTRIBUTING.md`）](CONTRIBUTING.md) · [安全策略（`SECURITY.md`）](SECURITY.md)
