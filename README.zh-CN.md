# MedCare · 零隐私临床病历治理与定量三维 DICOM 外科复核 MCP 引擎

**[English](README.md)** | **简体中文** · **[系统总体架构方案](docs/ARCHITECTURE.md)** · **[5分钟上手](docs/QUICKSTART.md)** · **[第三方开源与论文致谢](THIRD_PARTY_NOTICES.md)** · **协议：Apache-2.0**

**MedCare** 是一套面向临床医生、医工/AI 团队与患者家庭的开源 **Zero-PHI（代码仓零患者隐私）**、**CPU 优先**、支持**跨专科按需模型包（Model Packs）**的多模态医疗证据引擎，无缝接入 Devin、Cursor、Orca Bot、Claude Code 与 Codex 等智能体。

### 端到端四步标准闭环（连接临床一线与 AI 工程团队）
1. **数字病历与云胶片/光盘统一归集**：将医院电子报告 PDF、化验单拍图、门诊录音、云胶片 `.dcm` 目录或 DICOM 光盘放入代码仓外的本地隔离目录（`inbox/` 与 `raw/`）。
2. **Agent 驱动纯 CPU 零门槛建库**：`medcare up` 离线解析草稿、构建去标识 16-bit 三维空间索引，零 GPU 即可启用 **36 项确定性核心工具（`core-cpu`）**。
3. **`medcare pack recommend` 专科与算力自适应按需挂载**：自动识别病例模态（肝胆胰腹盆 CT/MR、脊柱 MRI、口腔颌面 CBCT/全景片、门诊问诊录音、科研文献检索）与主机硬件档位（`cpu | gpu-16g | gpu-24g | uma-128g`），推荐固定版本 CPU/GPU 模型包，内置非商用许可证硬门禁（`--allow-noncommercial`）与共享只读模型库校验（`--model-root /mnt/models/medcare`）。
4. **跨专科双轨标准参考报告与医工协同展示**：输出经 `check1..check6` 密码学签名的**《临床医生 MDT 参考简报》**与**《患者及家属门诊沟通单》**，为医院信息科/AI 工程师与各专科临床团队提供可复核的协作样板。

<p align="center">
  <img src="docs/assets/medcare-architecture-zh.png" alt="MedCare 四层协同拓扑与患者数据零外泄边界图" width="100%" />
</p>

> **临床与合规免责声明**：本项目系按 `Apache-2.0` 协议开源的临床信息整理与定量影像科研辅助工具（`"AS IS"`），**不属于**获批医疗器械（NMPA / FDA / CE），任何输出均**不可**替代主诊医师、放射科、麻醉科及病理科基于医院原片与病理金标准的临床决策。

---

## 一、MedCare 解决什么痛点？靠什么原理解决？

临床上如果直接把手机拍的化验单或 8 位微信截图塞进通用大模型聊天框，会撞上三个致命硬伤。MedCare 从架构底层逐一解决：

| 直接用通用大模型聊病历的三大痛点 | MedCare 的核心工程与医学解决原理 | 医生与患者家属直接拿到的成果 |
|---|---|---|
| **1. 医学算术幻觉与跨院单位错乱**<br>大模型心算 `MELD-Na / ALBI / eGFR` 易出错，常漏看跨院单位跳变（`g/L ↔ mg/L`）或慢病药术前停药窗口（如达格列净酮症风险）。 | **本地确定性临床公式与守恒对账引擎（36项CPU工具）**<br>所有生理量表、12 组内生生化恒等式（如 `TBil = DBil + IBil`）、药检冲突与术后胰瘘/哨兵出血规则均由确定性 Python 代码实算——**零大模型心算**。 | 经过恒等式验账的住院 HIS 式纵向化验总表、`ARISCAT / RCRI / Caprini / NRS-2002` 风险卡及家属门诊大字手写单。 |
| **2. 普通截图丢失 16-bit 物理值与三维空间**<br>截图丢失原始 `HU / ADC / PDFF` 定量，多期增强存在屏气错层，无法测算肿瘤与胰周血管的三维净距和接触弧度。 | **16-bit 原像素物理测绘 + 可选跨模态 3D AI 互证**<br>直读原始 DICOM 体素，用 `SimpleITK` 做三维呼吸弹性配准与 360° 血管接触角扫描，并融合 CT（`PANORAMA`）与 MR（`PANTHER`）生成**外科切缘不确定性警戒环**。 | 零层平铺 Paper 级外科主任简报（**附医院 PACS 精确序列与层号**）、免插件 360° 可旋转 **3D WebGL 模型**与标准 **`DICOM-SEG`**。 |
| **3. 上传原始光盘与拍单泄露患者隐私**<br>带姓名的住院单上传公有云 OCR 或把整套光盘发到公网会导致严重隐私泄露。 | **本地只读专卷 + GPU `/dev/shm` 纯内存零落盘**<br>拍单由本地 `RapidOCR + Qwen2.5-VL` 离线双路核对；发往 GPU 前先在内存剥离 **100% DICOM 身份标签**，全程在 `/dev/shm` 内存盘计算并即刻清零（**硬盘患者残留 = `0` 字节**）。 | 原始证据不出内网、不可覆写，每份交付件均带不可变 Git `commit` 与 `SHA-256` 密码学签名（`check1..check6`）。 |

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

# 2. 在代码仓外部创建患者独立目录（自动配置 Agent 的 MCP 与三大临床/排版 Skill）：
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # 可选：orca | devin | claude | cursor | codex

# 3. 把手头文件直接放进两个目录，再跑一次 medcare up 即自动读取：
#    • 医院 PDF 报告、化验单照片      -->  ~/medcare-cases/case-01/inbox/
#    • 医院光盘或云胶片 .dcm 文件夹   -->  ~/medcare-cases/case-01/raw/<检查名称>/
#    • 核对后的时间轴与结构化 CSV     -->  ~/medcare-cases/case-01/records/ 与 imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude

# 4. 自动检测病例专科模态与本机硬件档位，按需查看或启用 CPU / GPU 专科模型包：
./bin/medcare pack recommend ~/medcare-cases/case-01
./bin/medcare pack list --tier all

# 5. 一键生成跨专科双轨零层平铺《家属门诊沟通单》与《临床医生 MDT 参考简报》并全栈对账：
./bin/medcare build-papers ~/medcare-cases/case-01 --out-dir ~/medcare-cases/case-01/reports --age 70 --sex F
./bin/medcare verify-all ~/medcare-cases/case-01 --reports-dir ~/medcare-cases/case-01/reports --age 70 --sex F
```

### 七大跨专科声明式模型包（`medcare pack`）

| 模型包 ID | 算力层 | 峰值内存 / 显存 / 统一内存 | 许可证分级 | 适用专科与固定版本上游核心组件 |
|---|---|---|---|---|
| `core-cpu` | CPU（内置） | `2.0 GiB` RAM · `0` GPU | `commercial_ok` | 36 项确定性临床公式、16-bit DICOM 物理值、`SimpleITK` 配准、MPR/CPR/WebGL、`DICOM-SEG` 与 `check1..check6` |
| `voice-clinic-cpu` | CPU | `1.5 GiB` RAM · `0` GPU | `attribution_required` | 离线门诊/查房语音转写（`FunAudioLLM/SenseVoiceSmall` + `Systran/faster-whisper-small`） |
| `research-rag-cpu` | CPU | `0.9 GiB` RAM · `0` GPU | `commercial_ok` | `ncbi/MedCPT` 双编码器（`CC0` 公有领域）+ 确定性临床检索与 `PyRadiomics / tableone / lifelines` 队列统计 |
| `hepatobiliary-gpu` | GPU | `16+ GiB` VRAM / `32+ GiB` UMA | `non_commercial_research_only`* | 肝胆胰腹盆 CT/MR + 胸片 + 双路离线单据对账（含 *`PANORAMA CC-BY-NC-SA-4.0` 与 *`Qwen2.5-VL-3B` 科研许可门禁） |
| `spine-mri-gpu` | GPU | `4.0 GiB` VRAM / UMA | `lgpl_subprocess`* | 脊柱 MRI/CT（`neuropoly/totalspineseg` LGPL 子进程 + `vertebrae_body` Apache-2.0 + 可选代码与权重均限非商用科研的 *`SpineNet v2`） |
| `dental-cbct-gpu` | GPU | `12.0 GiB` VRAM / UMA | `attribution_required` | 口腔颌面 CBCT/全景片（`SlicerDentalSegmentator` + `TotalSegmentator` 77 类牙位/颅颌面骨 + 可选 `ToothFairy2`） |
| `general-multimodal-gpu` | GPU | `3.6–58.5 GiB`（按实际容量缩放） | `gated_terms_required`* | 交互分割 `MedSAM` + `BiomedCLIP` + 可选科研权重 *`MedSAM2` + 可选受控条款 `MedSigLIP-448` / `MedGemma`（`4B` / `27B`） |

*\*含非商用科研权重的模型包默认硬拦截，须显式传入 `--allow-noncommercial`（且 GPU Worker 显式开启 `MEDCARE_ALLOW_NONCOMMERCIAL=1`）；共享只读权重盘须含校验清单 `medcare_models_manifest.json` 并传 `--model-root /mnt/models/medcare`。*

---

## 三、硬件准备清单、GPU 显存可视化选型与七重隐私防线

### （a）虚拟机 / 主机要求（纯虚机核心版 **0 GPU 依赖**）
- **单机开箱版**：1 台 Linux（Ubuntu 22.04/24.04）或 macOS 虚机/电脑 · `2–4 vCPU` · **`8–16 GiB 内存`** · Python `3.11+` · 约 `30 GB SSD`（即可运行全部 **36 项核心 MCP 工具**）。
- **双 VM 高安全隔离版**（可选，见 [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md)）：`MedCare VM` + `Storage VM`（`NFSv4.1 ro,root_squash` 只读影像卷）+ `mcview` 低权限账户 + `OpenSSH ForceCommand` 锁定。

### （b）可选 GPU 插件显存 / 统一内存需求（逐项对比图与整体四档）

<p align="center">
  <img src="docs/assets/medcare-gpu-memory-zh.png" alt="八大开源模型显存与统一内存实测对比图" width="100%" />
</p>

由于 Worker 采用**按需短进程串行执行**（单次仅加载 1 个模型，算完退出即 100% 释放显存与 `/dev/shm`，约 `100 MiB` 掩膜缓存在 CPU 虚机永久复用），**项目整体 GPU 容量需求仅由单项最高峰决定**：
- **档位 0（不启用 GPU）**：**`0 GiB` 显存**；
- **档位 1（全功能最低门槛）**：独立显卡 **`16 GiB VRAM`**（如 RTX 4080 / A4000 / T4 / L4）+ 主机 **`32 GiB RAM`**（`/dev/shm >= 8G`），或统一内存 **`32 GiB UMA`**（8 项权重+环境仅占约 `25 GB` 磁盘，患者落盘 `0` 字节）；
- **档位 2（推荐甜点配置）**：独立显卡 **`24 GiB VRAM`**（如 RTX 3090 / 4090 / L4 / A10G），或 **`64–128 GB` 统一内存**（如 **`NVIDIA DGX Spark GB10`，可用 `121.69 GiB`**，峰值占比 `< 14%`）；
- **档位 3（科室多床位全常驻并发）**：独立显卡 **`48 GiB VRAM`**（L40S / RTX 6000 Ada）或 **`>= 64 GiB` 统一内存**（总峰值约 `41 GiB`）。

---

## 四、深入文档、社区开源致谢与许可证

- **[《系统总体结构与隐私安全设计方案（含高清架构与业务泳道图）》](docs/ARCHITECTURE.md)** · **[《5 分钟快速上手》](docs/QUICKSTART.md)** · **[《GPU 插件手册》](plugins/gpu/README.md)** · **[《双 VM 部署手册》](docs/DEPLOY-VM.md)**
- **[《第三方开源组件与学术论文引用清单（THIRD_PARTY_NOTICES.md）》](THIRD_PARTY_NOTICES.md)**：完整引用致谢 `TotalSegmentator`、`nnU-Net v2`、`MIC-DKFZ/nnUNet_panorama`（*注：上游权重为 `CC-BY-NC-SA-4.0` 非商用科研许可*）、`DKFZ PANTHER`（`CC-BY-4.0`）、`Stanford Merlin`、`MONAI`、`TorchXRayVision`、`Qwen2.5-VL`（*代码 `Apache-2.0`、3B 权重 `Qwen Research License`*）、`RapidOCR`、`SimpleITK`、`pydicom`、`highdicom`、`OpenCV` 与 `mcp`。本仓不打包分发任何第三方模型权重。
- **许可证**：**[Apache License 2.0](LICENSE)** · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
