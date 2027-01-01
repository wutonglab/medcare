# MedCare

**个人与家庭终身医疗资料库 —— 用好「门诊 5 分钟」**

**[English](README.md)** | **简体中文** · **[5 分钟上手](docs/QUICKSTART.md)** · **[系统总体架构](docs/ARCHITECTURE.md)** · **[DGX Spark 部署](docs/DEPLOY-DGX-SPARK.md)** · **[第三方开源与致谢](THIRD_PARTY_NOTICES.md)** · **[Apache-2.0](LICENSE)**

`v2.1.0` · `Zero-PHI 本地私密库` · `0 GPU 核心（36 项 MCP 工具）` · `12 槽位 / 24 款医学模型` · `16-Bit 三维 DICOM` · `Devin | Cursor | Claude Code | Codex | Orca`

MedCare 是面向个人与家庭的**终身医疗资料库**，专为跨医院、跨 **1 年、3 年、5 年乃至 10–20 年以上**的电子/纸质 PDF 报告、化验单、慢病用药、云胶片与 16-bit DICOM 光盘而建，所有真实病历统一存放在代码仓外的本地私密目录（`~/medcare-cases/`）。依托 **36 项纯 CPU 核心 MCP 工具**（`0 GPU` 开箱即用）与可选无状态 GPU 插件（**12 个互不重叠能力槽位 · 24 款上游医学模型 · +6 项 GPU 工具 = 42 项 MCP 工具**），把散乱的跨年资料转化为沉稳清晰的家属认知、聚焦高效的**门诊 5 分钟看诊卡**，以及可溯源至原始报告与 PACS 层号的医学专家快速预览简报。

```mermaid
flowchart LR
  subgraph Vault["个人与家庭终身病历库（1–20+ 年）"]
    V1["跨院 PDF 报告与化验单"]
    V2["云胶片与 16-Bit DICOM 光盘"]
    V3["用药、手术与门诊记录"]
  end

  subgraph Engine["MedCare 本地零隐私引擎"]
    E1["36 项纯 CPU MCP 工具（0 GPU）"]
    E2["check1..check6 零误差对账（tol=0.0）"]
    E3["可选无状态 GPU（12 槽位 · 24 模型）"]
  end

  subgraph Outputs["三层递进临床与家庭桥梁"]
    T1["第一层 · 家属通俗解读指南"]
    T2["第二层 · 门诊 5 分钟手机看诊卡"]
    T3["第三层 · 医学专家跨年病历快速预览"]
  end

  Vault --> Engine --> Outputs
```

> **非诊断临床边界声明：** MedCare 系按 `Apache-2.0` 协议开源（`"AS IS"`）的个人健康资料治理与定量影像研究辅助工具，**不属于**获批医疗器械（NMPA / FDA / CE）。一切临床诊断、分期与治疗方案决定权始终归属主诊医师。

---

## 为什么需要 MedCare —— 两个真实的现实痛点

1. **通用聊天大模型装不下跨年、多模态的复杂病历**
   今天的医院信息化已十分成熟，患者完全可以把自己的化验单、PDF 检查报告、云胶片乃至整张 16-bit DICOM 光盘带回家或下载保存。但把碎片截图塞进通用消费级大模型（如豆包、ChatGPT）往往事与愿违：上下文装不下跨年多院病史，模型心算 `MELD-Na / ALBI / CKD-EPI 2021` 易出错、漏看跨院单位切换（`g/L` 与 `mg/L`），8 位截图直接丢失 16-bit `HU / ADC / PDFF` 原始体素物理值，碎片化的问答极易引发严重误读与家庭焦虑。

2. **「门诊 5 分钟」的巨大信息落差**
   即便挂上顶尖三甲专家号或国际医疗部，真正面对面的门诊时间通常也只有 **5–10 分钟**，很多时候**不足 5 分钟**。诊桌一侧是拥有数十年临床经验的医学博士，另一侧是毫无医学背景、怀抱厚厚一摞跨院资料袋的患者与家属。缺乏双向对齐的结构化准备，宝贵的几分钟往往消耗在翻找旧化验单上，难以聚焦真正关键的临床决策。

---

## 三层递进宗旨

- **第一层 —— 正确认知数据，极大降低误解（尊重知情权）**
  所有解读建立在本地确定性验算之上：`reconcile check1` 先行校验 **4 类内生生化恒等式**（`TBil = DBil + IBil`、`TP = Alb + Glb`、`A/G`、`WBC` 五分类和，强制核验非零适用项计数）、术后引流非负校验、跨院单位归一、检验时序因果（`specimen_date <= report_date`）与慢病药停药洗脱期，再输出沉稳、合乎医学常识的**《患者及家属通俗沟通单》**（`build-papers` + `verify-all` 执行 `tol=0.0` 化验零误差核对），大幅降低公网碎片问答带来的误解。

- **第二层 —— 用好「门诊 5 分钟」，降低医患沟通门槛**
  将冗杂的跨院病程浓缩为一屏可读的**「门诊 5 分钟」手机看诊卡**（`medcare build-cards` -> 生成 `route | script | exams | notes | care` `1080px` 私有 `0700`/`0600` 手机卡片包 `cards/`）。看诊卡默认将对比检查项控制在 `<= 2` 项以防信息过载，由编译器内置确定性临床谦逊度正则初筛（强制 `requires_human_clinical_signoff: true`）与 `medcare check-layout --zero-layer` 独立把关（`medcare check` 审计工作区记录/MCP/模型包与 `reports/`，不审计 `cards/`），帮助零医学背景的家属带着 2–3 个核心问题高效问诊、秒级回应病史追问。

- **第三层 —— 为医学专家提供有事实、有化验依据、有原始出处的跨年病历快速预览**
  将横跨 **1 至 20 年以上**的纵向化验、用药调整、手术记录、引流曲线与原生 **16-bit DICOM** 影像（`SimpleITK` 三维呼吸弹性配准、360° 血管接触弧度、Couinaud 肝段流域、MPR/CPR、离线三维 WebGL、标准 `DICOM-SEG`）整合为零算术漂移的**《临床专家快速预览简报》**（`Clinician MDT Reference Brief`）。每个数值均绑定原始报告编号、采样时间戳、趋势拐点及医院 **PACS 精确序列与层号锚点**，让专家在数分钟内准确掌握复杂跨年病例全貌。

---

## 30 秒零显卡快速上手（Quick Start）

### 方式 A：复制一句话交给您的 AI Agent
在 **Devin、Cursor、Claude Code、Codex 或 Orca Bot** 中粘贴：
> *“请克隆 `https://github.com/wutonglab/medcare.git`，按 `AGENTS.md` 执行 `bash scripts/setup.sh` 和 `./bin/medcare demo` 完成自检，再运行 `./bin/medcare up ~/medcare-cases/family-01` 建好家庭资料库，并告诉我把 PDF 报告和 DICOM 影像放进哪个目录。”*

### 方式 B：终端三步执行

```bash
# 1. 环境引导与合成自检（< 30 秒，0 GPU，内置合成 3D CT + 化验全流程核验 36 项核心 MCP 工具）
git clone https://github.com/wutonglab/medcare.git && cd medcare
bash scripts/setup.sh && ./bin/medcare demo

# 2. 在代码仓外创建私密家庭病历库，放入 inbox/ 与 raw/<检查名>/ 后重跑 medcare up
./bin/medcare up ~/medcare-cases/family-01 --agent claude   # orca | devin | claude | cursor | codex | none
#    • 医院 PDF 报告、化验单照片、病程笔记  -->  ~/medcare-cases/family-01/inbox/
#    • 云胶片 .dcm 目录或医院 DICOM 光盘   -->  ~/medcare-cases/family-01/raw/<StudyName>/
#    • 核对后的纵向化验 CSV 与时间轴       -->  ~/medcare-cases/family-01/records/ 与 imaging/
./bin/medcare up ~/medcare-cases/family-01 --agent claude

# 3. 生成第一/三层双轨核验报告、执行 C0–C9 闭环审计，并在编写卡片 JSON 后编译第二层手机看诊卡
./bin/medcare build-papers ~/medcare-cases/family-01 --out-dir ~/medcare-cases/family-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/family-01 --reports-dir ~/medcare-cases/family-01/reports --age 70 --sex F
./bin/medcare plan ~/medcare-cases/family-01 --output ~/medcare-cases/family-01/state/plan.json
./bin/medcare check ~/medcare-cases/family-01 --plan ~/medcare-cases/family-01/state/plan.json
# 编写或由 Agent 生成 cards-spec.json 后（见 medical-report-typesetting Skill）：
./bin/medcare build-cards ~/medcare-cases/family-01/cards-spec.json --out ~/medcare-cases/family-01/cards --json
```

`medcare up` 全程离线提取 `inbox/` 草稿（`pdftotext` 仅读取 PDF 内嵌文本层、不对扫描件执行 OCR；扫描版 PDF 自动走有界本地 `pdftoppm`/`sips` + `RapidOCR`/`Tesseract` 分页光栅化 OCR 并标 `needs_human_review`，缺失后端的文件单独列于 `inbox_skipped`、与 MCP `READY` 解耦），建立去标识 16-bit 三维空间索引，合并写入工作区 MCP 配置，在锁定 `root_fd` 下以单文件 `O_NOFOLLOW` 安装全部 **5 个内置 Agent Skill**（`medcare-autopilot`、`medcare-onboarding`、`medcare-pack-ops`、`clinical-review`、`medical-report-typesetting`），并完成全部 36（或 42）项 MCP 工具探针校验。

---

## 技术架构与实测能力底座

### 1. 纯 CPU 确定性核心（`0 GPU` · `2–4 vCPU` · `8–16 GiB 内存`）
`src/medcare_engine/` 运行于 Linux 或 macOS（`Python 3.11+`，约 `30 GB` 磁盘），**零 GPU 依赖**（`reconcile check2` 静态禁止 `import torch`/CUDA）。全部 **36 项核心 MCP 工具**由本地受测 Python 代码确定性实算，杜绝大模型心算：
- **纵向病历与临床量表（9 项）**：`patient_files`, `patient_text`, `labs`, `labs_overview`, `clinical_overview`, `perioperative_risk_card`, `oncology_icu_overview`, `family_care_pack`, `reconcile_audit`（含 `CKD-EPI 2021`, `MELD-Na`, `ALBI`, `ARISCAT`, `RCRI`, `Caprini`, `NRS-2002`, `ISGPS`）。
- **16-Bit DICOM 阅片与剂量审计（9 项）**：`studies`, `locate`, `sheet`, `frame`, `roi`, `sr_summary`, `coverage`, `review_page`, `review_status`.
- **三维物理测绘、弹性配准与外科规划（18 项）**：`quant`, `quant_3d`, `spatial`, `align`, `register_3d`, `segment_3d`, `mpr`, `cpr`, `mip_3d`, `xray_chest_abdomen`, `vessel_invasion_3d`, `liver_territory_3d`, `body_composition`, `longitudinal_recist_3d`, `enhancement_and_radiomics_3d`, `ensemble_uncertainty_3d`, `export_3d_scene`, `export_dicom_seg`.

### 2. 可选无状态 GPU 插件（`12` 个能力槽位 · `24` 款医学模型 · `+6` 项 MCP 工具）
启用 `plugins/gpu/` 后扩展 **6 项 MCP 工具**（`gpu_status`, `gpu_segment_organs`, `gpu_specialist_models`, `gpu_merlin_3d_findings`, `gpu_vlm_dual_intake`, `gpu_ocr_inbox_image` -> **合计 42 项 MCP 工具**）。`medcare pack recommend [--hardware auto|cpu|gpu-16g|gpu-24g|gpu-32g|gpu-64g|uma-128g]` 将 **7 个声明式专科包**（`26` 条目录项 = `23` 款外部模型 + 内置 `RapidOCR` = **24 款独立模型**）归并为 **12 个互不重叠的能力槽位（`S1`–`S12`）**，每槽均保底纯 CPU `core-cpu` 回退且杜绝同类模型重复加载：
- **阶段一 `intake`**：`S1` 离线单据/报告 OCR（`RapidOCR` / `Qwen2.5-VL-3B`）· `S2` 离线门诊/查房语音转写（`faster-whisper-small`, `SenseVoiceSmall`, `faster-whisper-large-v3-turbo`）。
- **阶段二 `imaging`**：`S3` 全身 3D CT/MR 解剖底座（`TotalSegmentator`）· `S4` 增强 CT 胰腺肿瘤/血管（`MONAI DiNTS` / `PANORAMA`）· `S5` 增强 MRI 胰腺分割（`PANTHER`）· `S6` 全脊柱 3D 分割与退变分级（`TotalSegmentator:vertebrae_body` / `TotalSpineSeg` + `SpineNet`）· `S7` 口腔 3D CBCT（`DentalSegmentator` / `ToothFairy2` / `TotalSegmentator:teeth+craniofacial`）· `S8` 交互病灶分割（`MedSAM` / `MedSAM2`；在线 `box_guided_2d` 为纯 CPU `OpenCV GrabCut`）。
- **阶段三 `screening`**：`S9` 3D CT 全卷二审（`Stanford Merlin`）与 2D 胸片筛查（`TorchXRayVision`）· `S10` 零样本模态/切面分诊（`BiomedCLIP` / `MedSigLIP-448`）。
- **阶段四 `evidence_reasoning`**：`S11` 离线指南与文献 RAG（`MedCPT` 双编码器 / `BAAI/bge-m3`）· `S12` 离线多模态临床初筛（`MedGemma 1.5 4B` / `MedGemma 27B`）。

**NVIDIA GB10（DGX Spark）离线基准与无状态显存画像：**
- **24/24 全量断网基准实测（`/dev/shm` 零残留）**：全部 **24/24** 款纳管模型（**21 款 CUDA + 3 款纯 CPU**）均已在 NVIDIA GB10 / DGX Spark（可用统一内存 `121.69 GiB`）上完成 `HF_HUB_OFFLINE=1` 合成零 PHI 断网基准实测，运行后 **`/dev/shm` 残留文件全部为 `0`**。**23/24 款非 27B 模型实测峰值均 `<= 8.18 GiB` VRAM**（`MedGemma 1.5 4B` `8.18 GiB`；`MedGemma 27B` BF16 `51.59 GiB`），同时 `packs_catalog.json` 保留面向 `500+` 薄层临床大卷的保守档位额定预算（`gpu-16g` / `gpu-24g`）。
- **按需无状态短进程设计（空闲常驻显存 `0 GiB`）**：远端受限 SSH Worker 调用（`OpenSSH ForceCommand` 锁定 `run-worker`，非法命令返回 `exit 126`）与 `medcare pack run` 子进程均按次拉起短生命周期进程，推理结束即退出交还全部 CUDA 显存——在 DGX Spark 等共享算力主机上保持 **`0 GiB` 空闲显存占用**（本机进程内插件调用则在调用方当前进程内执行）——并在 `finally` 中清空 `0700` `/dev/shm` 临时目录（若目标机 `/dev/shm` 不可写则回退系统 `tempdir`）。`#1–#8` 经 `worker.py` 在线 MCP 与本机 `medcare up` 执行；`#9–#24` 经独立离线 CLI/脚本配合 `import-nifti`/`inbox/` 回流。

| 模型包 ID | 算力层 | 推荐硬件档位 | 许可证分级 | 覆盖模态 |
|---|---|---|---|---|
| `core-cpu` | CPU（内置） | `cpu`（`0 GiB` 显存） | `commercial_ok` | 化验、病历、16-bit 3D CT/MR |
| `voice-clinic-cpu` | CPU | `cpu`（`1.5G` 内存） | `attribution_required` | 门诊与查房录音 |
| `research-rag-cpu` | CPU | `cpu`（`0.9–2.8G` 内存） | `commercial_ok` | 离线 PubMed 与中英双语 RAG |
| `hepatobiliary-gpu` | GPU | `gpu-16g` / `gpu-24g` | `non_commercial_research_only`* | 腹盆 CT/MR、胸片、化验单 |
| `spine-mri-gpu` | GPU | `gpu-16g` | `lgpl_subprocess`* | 全脊柱三维 MR/CT |
| `dental-cbct-gpu` | GPU | `gpu-16g`..`gpu-32g` | `attribution_required` | 口腔颌面三维 CBCT |
| `general-multimodal-gpu` | GPU | `gpu-16g` / `uma-128g` | `gated_terms_required`* | MedSAM 2D/3D、CLIP、MedGemma |

**个人与家庭健康定位、零捆绑权重与上游许可证透明契约：** MedCare 面向个人与家庭健康档案管理及临床科研协作设计，代码仓**零捆绑分发任何第三方模型权重**，全部 `24` 款上游模型的完整 SPDX 许可证与论文引用公开于 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)（配合 `O_NOFOLLOW` 下 `medcare_models_manifest.json` / `LEDGER.json` SHA-256 校验）。`medcare pack enable <case_dir> <pack_id>` 仅在 `state/packs.json` 登记包状态、不自动下载权重；启用含非商用科研权重的包（`hepatobiliary-gpu`、`spine-mri-gpu`、`general-multimodal-gpu`）须显式传入 `--allow-noncommercial`（在线动作 `#2`/`#7` 另由 GPU Worker 核验 `MEDCARE_ALLOW_NONCOMMERCIAL=1`），门控模型须传入 `--accept-gated-terms`：

```bash
./bin/medcare pack recommend ~/medcare-cases/family-01
./bin/medcare pack list --tier all
./bin/medcare pack enable ~/medcare-cases/family-01 voice-clinic-cpu
./bin/medcare pack enable ~/medcare-cases/family-01 hepatobiliary-gpu --allow-noncommercial   # 门控包另加 --accept-gated-terms
```

---

## 四路证据严格分离与 Zero-PHI 隐私隔离防线

- **四路证据分离（`C2` 门禁）**：所有专家简报与家属指南强制区分 **① 医院原始报告原文**（锚定 `commit + 文件 + 行号`，未穿刺活检结论显式标注待病理确认）、**② 患者与家属居家观察记录**、**③ 非诊断性 16-bit DICOM 与模型物理测算**（锚定 `token + series + frame` 并披露跨模态切缘不确定性环）、**④ 拟向主诊医师请示的优先问题**，严禁自动开具处方剂量或越界下临床医嘱。
- **代码仓与私密病历库物理隔离（`C4`/`C5` 门禁）**：公开的 `Apache-2.0` 引擎仓绝不存放任何患者数据，`reconcile check2` 静态拦截 `.dcm` 二进制、私钥与私有内网 IP。每位家庭成员使用独立 `0700` 目录（`~/medcare-cases/member-01`、`medcare ward` 多成员隔离看板或 `--profile <slug>`），亦可部署双虚机 `NFSv4.1 ro,root_squash` 只读影像卷（见 [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md)）。
- **三维匿名体素流与单据调用方前置脱敏**：三维 GPU 工具在内存剥离 DICOM 身份标签后仅传输匿名体素矩阵。远端单据 OCR（`gpu_ocr_inbox_image`、`gpu_vlm_dual_intake`）会将 `inbox/` 原图发往受信任 Worker 并返回未自动去标识文本——需单据零出机时请仅用本机纯 CPU `medcare up`（`RapidOCR`），且任何 OCR 文本送入在线大模型前须由调用方完成脱敏。

---

## 深入文档、上游开源致谢与许可证

- **使用与部署指南**：[5 分钟快速上手（`docs/QUICKSTART.md`）](docs/QUICKSTART.md) · [系统总体架构（`docs/ARCHITECTURE.md`）](docs/ARCHITECTURE.md) · [DGX Spark GB10 部署指南（`docs/DEPLOY-DGX-SPARK.md`）](docs/DEPLOY-DGX-SPARK.md) · [GPU 插件手册（`plugins/gpu/README.md`）](plugins/gpu/README.md) · [双 VM 高隔离部署（`docs/DEPLOY-VM.md`）](docs/DEPLOY-VM.md) · [Agent 运行手册（`AGENTS.md`）](AGENTS.md) · [版本更新日志（`CHANGELOG.md`）](CHANGELOG.md)
- **开源致谢与学术引用**：[第三方组件与论文引用清单（`THIRD_PARTY_NOTICES.md`）](THIRD_PARTY_NOTICES.md) · [`CITATION.cff`](CITATION.cff) —— 完整列出全部 `24` 款外部医学模型及核心库（`SimpleITK`, `pydicom`, `highdicom`, `OpenCV`, `mcp`）的上游仓库、SPDX 许可证、代码/权重边界与同行评议论文。本仓不分发任何第三方模型权重。
- **许可证与社区治理**：[Apache License 2.0（`LICENSE`）](LICENSE) · [贡献指南（`CONTRIBUTING.md`）](CONTRIBUTING.md) · [安全策略（`SECURITY.md`）](SECURITY.md)
