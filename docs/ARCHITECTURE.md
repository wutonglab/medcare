# MedCare v2.0 系统总体架构、24 模型作战手册与零隐私安全设计方案

> **核心判断（SCQA 摘要）**：临床多学科复核同时需要跨院化验与影像的毫米级物理测绘及零患者隐私外泄保障（**情境**）。通用大模型直接读截图存在医学公式心算错误、丢失 16-bit 体素物理值及公网传片泄密三大硬伤，而传统重耦合医疗 AI 栈又强制依赖昂贵显卡且混杂非商用科研权重（**冲突**）。如何在一套零隐私开源底座上兼顾零显卡开箱可用与跨专科重算力扩展（**问题**）？**MedCare v2.0 采用「纯 CPU 36 工具常驻控制面 + 只读共享模型/DICOM 存储层 + `/dev/shm` 瞬时无状态 GPU 协处理节点」三层解耦架构，由 Agent 通过 `medcare pack` 按需调度 `N=7` 个声明式专科包与 `N=24` 款固定版本开源医学模型（其中 `16/24` 已完成真机或生产基准验证，`8/24` 含 3 款 Google HAI-DEF 模型已完成全文件 SHA-256 验签入库只读共享库、待 GB10 冒烟实测），实现零显卡可跑、重算力零磁盘残留与医患双受众零层平铺报告交付（答案）。**

---

## 一、纯 CPU 36 工具控制面与无状态 GPU 三层解耦，零显卡可跑且按需挂载 7 大专科包（N=7）

![MedCare v2.0 三层解耦拓扑与 7 包按需架构图](assets/medcare-architecture-zh.png)

### 1. 三层物理隔离将常驻内存压至 2.0 GiB，GPU 节点患者数据磁盘残留恒为 0 字节

| 架构层级 | 标准硬件与环境隔离 | 实测资源水位与缓存属性 | 核心工程职责与刚性安全边界 |
|---|---|---|---|
| **第 1 层：纯 CPU 36 工具常驻控制面**<br>（`Pure-CPU Control Plane`） | `2–4` vCPU（`x86_64`/`aarch64`）+ `8–16 GiB` RAM + `30–60 GB` SSD；纯科学计算依赖（`check2` 静态门禁严禁 `import torch`） | 常驻内存约 `2.0 GiB`；控制面**零本地模型权重**；三维 `.nii.gz` 掩膜缓存在 `0700` 状态目录（每例约 `80–120 MiB`）供纯 CPU 毫秒级复用 | 以无特权账户运行受控 MCP 服务端（`OpenSSH ForceCommand` 锁死唯一入口，越权附加命令返回 `exit 126`），执行 **36 项确定性临床计算、16-bit DICOM 物理值、`SimpleITK` 三维弹性配准、360° 血管接触角、MPR/CPR/WebGL、`DICOM-SEG` 与 `check1..check6` 对账门禁**。 |
| **第 2 层：只读共享模型库与 DICOM 存储层**<br>（`Read-Only Shared Storage`） | 独立存储专卷导出两类只读面：① 原始影像卷（`NFSv4.1 ro,root_squash`）；② 共享模型正本库（如 `/mnt/models/medcare`） | 多期薄层 CT/MR 光盘约 `5–10 GiB`/例；只读模型库已入库 **17 套模型目录（共 1,688 个文件 SHA-256 全绿）** | ① **原始 DICOM 物理防覆写**：经 `admin.sh audit/approve` 映射为不可逆 SHA-256 匿名 `token`（原始路径锁于仓外 `0600` 表）；② **模型正本内核级防篡改**：经 `openat(O_DIRECTORY \| O_NOFOLLOW)` 禁软链遍历并逐文件核验 `medcare_models_manifest.json`。 |
| **第 3 层：按需瞬时无状态 GPU 协处理节点**<br>（`Ephemeral Stateless GPU Worker`） | `NVIDIA DGX Spark`（`GB10` `sm_121`、`aarch64`、CUDA `13.0`、Python `3.12`、**`121.69 GiB` 可用统一内存**）或任意 `>=16 GiB` CUDA 独显节点 | 支持系统态 `/opt/medcare-gpu` 或免 `sudo` `--user-mode`（`$HOME/medcare-gpu`）；GB10 实测单任务最高 CUDA 分配仅 **`4.15 GiB`**（占 `121.69 GiB` 基线的 `3.4%`，共 10 套基准） | **彻底无状态运行**：不挂载病历仓与原片盘；`run-worker` 强制 `umask 077`、`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`，在 `/dev/shm`（`0700`）接收剥离全部身份标签的纯体素流，单次子进程退出即擦除，**磁盘与内存盘残留恒为 `0` 字节**。 |

### 2. Agent 通过四步声明式命令自动匹配病例模态、硬件容量与非商用许可证门禁

```bash
# 1) 纯 CPU 零门槛初始化与离线索引（自动抽取 inbox/ PDF 与拍单草稿，索引 raw/ DICOMDIR 或云胶片 .dcm，就绪 36 项核心 MCP 工具）：
./bin/medcare up ~/medcare-cases/case-01 --agent devin          # 可选：orca | devin | claude | cursor | codex | none

# 2) 病例模态 + 主机算力自适应推荐（扫描 imaging_index、DICOM 头部位/模态、音频/文献后缀及主机 RAM/VRAM/GB10 sysfs UMA）：
./bin/medcare pack recommend ~/medcare-cases/case-01 --hardware auto --json

# 3) 装包前审计固定版本清单（核对精确 model_id、pinned_revision、SPDX 许可证、VRAM/UMA 峰值与非商用/受控门禁属性）：
./bin/medcare pack inspect spine-mri-gpu

# 4) 绑定共享只读模型库按需启用（非商用科研包须显式传入 --allow-noncommercial；GPU 包按需挂载 plugins/gpu）：
./bin/medcare pack enable ~/medcare-cases/case-01 voice-clinic-cpu --model-root /mnt/models/medcare
./bin/medcare pack enable ~/medcare-cases/case-01 hepatobiliary-gpu --model-root /mnt/models/medcare --allow-noncommercial
./bin/medcare plugin enable ~/medcare-cases/case-01 gpu --gpu-ssh <USER>@<GPU_HOST> --gpu-key ~/.ssh/gpu_id --gpu-known-hosts ~/.ssh/gpu_known_hosts
```

- **CPU 优先推荐与许可证扣留机制**：`medcare pack recommend` 始终优先排列纯 CPU 包（`core-cpu` 默认常驻；检出 `.mp3/.wav/.m4a/.flac/.ogg` 推荐 `voice-clinic-cpu`；检出 `.bib/.ris/.nbib` 或队列科研词推荐 `research-rag-cpu`），随后按解剖部位与 DICOM `Modality` 匹配 4 个专科 GPU 包（`N=7` 包）。当前主机算力不足时自动转入 `optional_gpu_upgrades` 并给出预配置命令；包含非商用科研权重且未传 `--allow-noncommercial` 时自动扣留执行命令并输出合规告警。

---

## 二、24 款开源医学模型覆盖六大临床模态：16 款已实测通过、8 款已验签入库待冒烟（N=24）

### 1. 七大跨专科模型包精确对齐目录元数据，覆盖 26 条分包登记项（N=7 包）

| 模型包 ID | 算力层与插件 | 磁盘（基础/全选） | 峰值 RAM / VRAM / UMA | 最低档位 | 许可证分类 | 覆盖专科与触发模态 |
|---|---|---:|---|---:|---|---|
| **`core-cpu`** *(内置)* | CPU · 无插件 | `0.30 GB` | `2.0` / `0` / `0 GiB` | `cpu` | `commercial_ok` | 全科通用、围术期、肿瘤、家属沟通（`CT/MR/US/DX/CR/XA/SR/PT/LABS/EHR`） |
| **`voice-clinic-cpu`** | CPU · 无插件 | `1.43 GB` (`+1.62 GB`) | `1.5` / `0` / `1.8 GiB` | `cpu` | `attribution_required` | 门诊问诊、口腔椅旁沟通、查房离线语音转写（`AUDIO`） |
| **`research-rag-cpu`** | CPU · 无插件 | `1.76 GB` (`+4.59 GB`) | `0.9` / `0` / `1.2 GiB` | `cpu` | `commercial_ok` | 临床文献循证 RAG、生存分析与影像组学队列统计（`TEXT/EHR/LABS/CT/MR`） |
| **`hepatobiliary-gpu`** | GPU · `plugins/gpu` | `13.20 GB` | `16.0` / `16.0` / `32.0 GiB` | `gpu-16g` | `non_commercial_research_only`* | 肝胆胰脾腹盆外科三维重建、残肝比 `FLR%`、胸片与双路拍单核对（`CT/MR/DX/CR/IMAGE_OCR`） |
| **`spine-mri-gpu`** | GPU · `plugins/gpu` | `3.22 GB` | `6.0` / `4.0` / `4.0 GiB` | `gpu-16g` | `lgpl_subprocess`* | 脊柱骨科/神外颈胸腰椎与椎间盘、椎管、脊髓分割及退变分级（`MR/CT`） |
| **`dental-cbct-gpu`** | GPU · `plugins/gpu` | `2.45 GB` | `12.0` / `12.0` / `12.0 GiB` | `gpu-16g` | `attribution_required` | 口腔颌面种植、阻生智齿与下牙槽神经管（IAN）净距测算（`CBCT/CT/OPG/PX/IO`） |
| **`general-multimodal-gpu`** | GPU · `plugins/gpu` | `2.31 GB` (`69.37 GB`) | `6.0` / `10.0` / `58.5 GiB` | `gpu-16g` | `gated_terms_required`* | 跨模态提示框分割、零样本模态/切面分诊与大容量本地医疗多模态 VLM（全模态） |

*口径核对：`src/medcare_engine/packs_catalog.json` 共登记 **26 条分包目录项**，精确对应 `core-cpu` 的 **36 项纯 CPU 确定性工具**与下方 **24 款独立开源医学 AI 模型**（`TotalSegmentator v2.18.0` 按肝胆全器官、脊柱椎体、口腔颅颌面分列 3 条目录项；`RapidOCR` 作为内置 Apache-2.0 离线版面识别底座与 `Qwen2.5-VL-3B` 组成双通道核验）。*

### 2. 24 款模型按在线 MCP 与隔离 CLI 双轨调用，逐项绑定实测延迟、显存与许可红线（N=24）

- **调用通道边界**：#1–#8 已直接封装为 `plugins/gpu` 的 **6 个在线 MCP 工具**（及 `medcare up` 离线抽取）；#9–#24 由 `medcare pack enable` 完成工作区许可证门禁与 `--model-root` SHA-256 清单验签（`execution_scope="workspace_pack_state"`，写入 `state/packs.json`），当前经隔离 `venv` 的 **外部 Pack CLI / Python 脚本**读取验签权重执行，再通过 `medcare import-nifti` / `add-labs` / `inbox/` 回流主控引擎。
- **验证状态分母（共 N=24 款 AI 模型）**：**`(a)` GB10 CUDA 13.0 断网合成零 PHI 基准实测通过**（`10/24` 款，`/dev/shm` 残留文件均为 `0`）｜**`(b)` 前期肝胆胰全流程部署实测通过**（`6/24` 款，另含 #1/#8 与 `(a)` 双重验证，合计 **`16/24` 款已实测验证**）｜**`(c)` 开放/科研模型已入只读共享库完成 SHA-256 验签、待 GB10 冒烟实测**（`5/24` 款）｜**`(d)` Google HAI-DEF 条款已签署并完成 SHA-256 验签入库只读共享库、待 GB10 冒烟实测**（`3/24` 款）。

| # | 模型名称、上游 ID 与锁定版本（有什么模型） | 所属包 | 专科/模态与 Agent 触发时机（什么时候用） | 当前调用方式（怎么用：MCP 工具 vs Pack CLI/脚本） | 算力档位、目录峰值与 GB10 实测性能（算力与显存） | SPDX 许可证与合规红线 | 验证状态 |
|---:|---|---|---|---|---|---|---|
| **底座** | **`medcare-core-36-tools`**<br>`wutonglab/medcare-core-36-tools` (`builtin`) | `core-cpu` | 所有病例默认必启：纵向检验守恒、围术期风险卡、16-bit HU/ADC/PDFF、`SimpleITK` 三维配准、360° 血管接触角、MPR/CPR/WebGL、`DICOM-SEG` | `medcare up` 自动挂载 **36 项纯 CPU MCP 工具**（`clinical_overview`、`register_3d`、`vessel_invasion_3d` 等） | `cpu`（`0` GPU）· `0.3 GB` 盘 · `2.0 GiB` RAM | `Apache-2.0`（`commercial_ok`，商用无限制） | **`(a)+(b)`** 32 项单测、SSH 回环与生产实测通过 |
| **1** | **`TotalSegmentator v2.18.0`**<br>`wasserth/TotalSegmentator` (`184fa476`) | `hepatobiliary-gpu`<br>`spine-mri-gpu`<br>`dental-cbct-gpu` | ① 胸腹盆 `CT/MR` 117/50 类全器官、Couinaud 肝八段 `FLR%`、肝肺血管与胸腔积液；② 脊柱 `CT/MR` 椎体（`vertebrae_body`/`vertebrae_mr`）；③ 口腔 `CBCT/CT` 77 类 FDI 牙位/牙髓/修复体（`teeth`）与颅颌面骨（`craniofacial_structures`） | **`plugins/gpu` MCP**：`gpu_segment_organs(token, series, task="total"\|"total_mr"\|"liver_segments"\|"vertebrae_body"\|"teeth"\|"craniofacial_structures", fast=...)`（后三项按 v2.18.0 契约禁用 `fast`/`roi_subset`） | `gpu-16g` · 盘 `2.4+0.85 GB` · 目录峰值 `10.5 GiB` VRAM / `14.5 GiB` UMA；**GB10 实测**：`vertebrae_body`(`80³`) **`5.81 s` / `1,127 MiB`**；`teeth`/`cranio`(`80³`) **`23.93 s`(`1,333 MiB`) / `12.44 s`(`277 MiB`)**；`total` full·fast / `total_mr` fast(`64³`) **`18.27 s`·`14.31 s` / `5.64 s` (`1,349 MiB`)** | `Apache-2.0`（`commercial_ok`；`tissue_types`/`tissue_types_mr` 需上游独立许可，默认不预热） | **`(a)+(b)`** GB10 CUDA 13.0 合成实测 + 肝胆生产实测通过 |
| **2** | **`PANORAMA` (`ResEncUNet-L`)**<br>`MIC-DKFZ/nnUNet_panorama` (`d348a65e`) | `hepatobiliary-gpu` *(可选)* | 薄层增强腹部 `CT`（`>=16` 层）疑似胰腺导管腺癌（PDAC）、胆总管/主胰管扩张及胰周动静脉受累评估（6 类同步分割） | **`plugins/gpu` MCP**：`gpu_specialist_models(token, series, model_type="nnunet_panorama")`（支持免 pickle `.safetensors` 加载） | `gpu-16g` · `1.6 GB` 盘 · **`12.5 GiB` VRAM / `16.5 GiB` UMA**（506 层 1mm CT 全设备高斯滑窗最高峰） | **`CC-BY-NC-SA-4.0`**（`non_commercial_research_only`；双门禁：`--allow-noncommercial` + Worker `MEDCARE_ALLOW_NONCOMMERCIAL=1`） | **`(b)`** 前期肝胆胰 3D CT 部署实测通过 |
| **3** | **`PANTHER Task 1`**<br>`MIC-DKFZ/PANTHER_Task1_T1CE_MRI` (`zenodo.17212158`) | `hepatobiliary-gpu` | 动态增强 `T1w CE MRI`（`>=16` 层）胰腺肿瘤与实质零种子三维分割，并与 CT 掩膜做跨模态配准及 `ensemble_uncertainty_3d` 切缘不确定性环融合 | **`plugins/gpu` MCP**：`gpu_specialist_models(token, series, model_type="nnunet_panther_mr")` | `gpu-16g` · `1.1 GB` 盘 · **`7.5 GiB` VRAM / `9.5 GiB` UMA** | `CC-BY-4.0`（`attribution_required`，单折 `fold_0` 开源权重，需署名） | **`(b)`** 前期肝胆胰增强 MR 部署实测通过 |
| **4** | **`MONAI DiNTS`**<br>`MONAI/pancreas_ct_dints_segmentation` (`8527b960`) | `hepatobiliary-gpu` | 腹部 `CT`（`>=16` 层）需商用友好协议的胰腺实质与肿瘤异构 NAS 分割，或与 `PANORAMA`/`PANTHER` 构建多模型体素投票共识核 | **`plugins/gpu` MCP**：`gpu_specialist_models(token, series, model_type="monai_pancreas_tumor")`（`weights_only=True` 安全反序列化） | `gpu-16g` · `0.25 GB` 盘 · **`6.8 GiB` VRAM / `10.5 GiB` UMA**（`96³` 滑窗 `sw_batch=8`） | `Apache-2.0`（`commercial_ok`） | **`(b)`** 前期肝胆胰 3D CT 部署实测通过 |
| **5** | **`Stanford Merlin 3D VLM`**<br>`stanfordmimi/Merlin` (`66dd0758`) | `hepatobiliary-gpu` | 全腹盆/胸腹薄层 `CT`（`>=16` 层）整卷 20+ 项腹部征象（胆管扩张、腹水、门脉血栓、淋巴结肿大、脂肪肝等）零样本独立二审防漏筛查 | **`plugins/gpu` MCP**：`gpu_merlin_3d_findings(token, series, custom_findings=...)` | `gpu-16g` · `1.2 GB` 盘 · **`5.2 GiB` VRAM / `7.0 GiB` UMA** | `MIT`（`commercial_ok`） | **`(b)`** 前期肝胆胰全卷 CT 二审实测通过 |
| **6** | **`TorchXRayVision`**<br>`mlmed/torchxrayvision` (`ca6de710`, `densenet121-res224-all`) | `hepatobiliary-gpu` | 术前或床旁胸部平片（`DX`/`CR`）18 类肺不张、胸腔积液、浸润与心影征象概率筛查，配合纯 CPU `xray_chest_abdomen` 确定性心胸比（CTR） | **`plugins/gpu` MCP**：`gpu_specialist_models(token, series, model_type="xray_18_pathologies", number=...)` | `gpu-16g`（亦支持 CPU）· `0.15 GB` 盘 · **`1.3 GiB` VRAM / `2.0 GiB` UMA** | `Apache-2.0`（`commercial_ok`） | **`(b)`** 前期围术期胸片筛查实测通过 |
| **7** | **`Qwen2.5-VL-3B-Instruct`**<br>`Qwen/Qwen2.5-VL-3B-Instruct` (`66285546`) | `hepatobiliary-gpu` *(可选)* | `inbox/` 复杂多栏拍照化验单、病理单或手术记录的离线第二通道视觉识读，与 `RapidOCR` 逐位交叉比对（单数字不一致即标红拦截） | **`plugins/gpu` MCP**：`gpu_vlm_dual_intake(relpath)`（Channel B，强制 `use_safetensors=True` + 原生 `SDPA`） | `gpu-16g` · `6.5 GB` 盘 · **`10.2 GiB` VRAM / `11.8 GiB` UMA**（`BF16`） | **`LicenseRef-Qwen-Research`**（`non_commercial_research_only` 3B 权重，代码 `Apache-2.0`；双门禁同 #2；商用可仅用 `RapidOCR` 或换 `7B` Apache-2.0） | **`(b)`** 前期双通道离线拍单对账实测通过 |
| **8** | **`RapidOCR` (`ONNXRuntime`)**<br>`RapidAI/RapidOCR` (`v1.4.4`, PP-OCRv4) | `core-cpu` /<br>`hepatobiliary-gpu` | 所有投递至 `inbox/` 的手机斜拍化验单与纸质报告：配合 `OpenCV` 四角透视拉平与阴影均衡，输出行对齐文本框及原单切片核对页 | **双入口就绪**：① 纯 CPU `medcare up`（`intake_local.py`）；② **`plugins/gpu` MCP** `gpu_ocr_inbox_image(relpath)` 及 `gpu_vlm_dual_intake`（Channel A） | `cpu` · `0.02 GB` 盘 · `0 GiB` VRAM / `0.9 GiB` RAM；**GB10 Armv9 CPU 实测**：`720×240` 化验单 **`407.4 ms` / `0 MiB` CUDA**（远端受限 SSH 端到端 `1.37 s`） | `Apache-2.0`（`commercial_ok`） | **`(a)+(b)`** GB10 合成基准 + 生产拍单实测通过 |
| **9** | **`TotalSpineSeg`**<br>`neuropoly/totalspineseg` (`b062b10e`, `r20260730`) | `spine-mri-gpu` | 脊柱外科/骨科/神外颈胸腰骶 `MR` 或 `CT` 多序列检查，逐节精细分割椎体、椎间盘、脊髓（spinal cord）与椎管（canal） | **Pack 独立 CLI 子进程**：`medcare pack enable <case> spine-mri-gpu` 后于 GPU `venv` 跨进程调用 `totalspineseg` CLI（锁 `kornia<0.9`），结果经 `medcare import-nifti` / `export_dicom_seg` 接入 | `gpu-16g` · `2.1 GB` 盘 · 目录 `3.5 GiB` VRAM/UMA；**GB10 实测**：`96³` MR Step 1+2 端到端 **`10.18 s`**（Step 1 `3.78 s` + Step 2 `2.88 s`）/ **`4,247 MiB`（`4.15 GiB`）Peak CUDA** | **`LGPL-3.0-only`**（`lgpl_subprocess`：严格走独立 CLI 子进程边界，零 Python 库静态/动态链接） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **10** | **`SpineNet`**<br>`spinetools/SpineNet` (`c8e7d84c`) | `spine-mri-gpu` *(可选)* | 学术科研场景下腰椎矢状位 `T2 MRI` 椎间盘退变自动分级（Pfirrmann 分级、中央管/椎间孔狭窄、椎体滑脱、Modic 终板改变） | **Pack 脚本调用**：`medcare pack enable <case> spine-mri-gpu --allow-noncommercial` 校验后，经 GPU 离线分级脚本读取验签权重输出 JSON | `gpu-16g` · `0.82 GB` 盘 · 目录峰值 **`2.2 GiB` VRAM / `2.2 GiB` UMA** | **`LicenseRef-SpineNet-Non-Commercial`**（`non_commercial_research_only`：**代码与权重均限非商用学术科研**，未开 `--allow-noncommercial` 硬拦截） | **`(c)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **11** | **`DentalSegmentator`**<br>`gaudot/SlicerDentalSegmentator` (`1e9cdb8e`, `Dataset111`) | `dental-cbct-gpu` | 口腔种植、正颌与颌面外科 `CBCT`/`CT`：分割上下颌骨、上下牙列及双侧下颌神经管（IAN），配合 `SimpleITK` Maurer 距离图测算牙根/植体距神经管毫米净距 | **Pack CLI 调用**：`medcare pack enable <case> dental-cbct-gpu` 后调用 GPU `venv` `nnUNetv2`（`Dataset111`）CLI 生成 `.nii.gz` 掩膜并导入 `MedCare`（与 #1 `teeth` 互证） | `gpu-16g` · `0.23 GB` 盘 · 目录 `4.2 GiB` VRAM/UMA；**GB10 实测**：`96³` `0.5mm` CBCT **`3.17 s`**（冷加载 `0.78 s`）/ **`1,233 MiB` Peak CUDA** | `Apache-2.0 AND CC-BY-4.0`（`attribution_required`，代码 Apache-2.0、权重 CC-BY-4.0 需署名） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **12** | **`ToothFairy2`**<br>`MIC-DKFZ/nnUNet_toothfairy2` (`226b649c`) | `dental-cbct-gpu` *(可选)* | 高分辨率口腔 `CBCT` 复杂修复病例：精细区分 42 类 FDI 单颗牙位编号、下牙槽神经、上颌窦、种植体、牙冠与固定桥 | **Pack CLI 调用**：`medcare pack enable <case> dental-cbct-gpu` 后经 `nnUNetv2` CLI 加载验签权重输出多标签 NIfTI 并由 `export_dicom_seg` 导出 | `gpu-16g` · `1.67 GB` 盘 · 目录峰值 **`8.5 GiB` VRAM / `8.5 GiB` UMA** | `CC-BY-SA-4.0`（`attribution_required`，衍生权重/掩膜须遵循相同方式共享与署名） | **`(c)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **13** | **`MedSAM` (`ViT-B`)**<br>`bowang-lab/MedSAM` (`zenodo.10689643`) | `general-multimodal-gpu` | 超出专科固定类别的罕见病灶或任意模态（`CT/MR/US/DX/OPG`）二维关键层面：由医生/Agent 给定边界框（Box Prompt）精确提取目标轮廓 | **Pack 脚本调用**：`medcare pack enable <case> general-multimodal-gpu` 后运行离线 `medsam_vit_b` 脚本（轻量 2D 框分割亦可直调 MCP `gpu_specialist_models(model_type="box_guided_2d")`） | `gpu-16g` · `0.38 GB` 盘 · 目录 `2.4 GiB`；**GB10 实测**：`1024×1024` 切片框提示推理 **`241.2 ms`**（合成病灶 `IoU=0.9817`）/ **`3,126 MiB` Peak CUDA** | `Apache-2.0 AND CC-BY-4.0`（`attribution_required`） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **14** | **`MedSAM2`**<br>`wanglab/MedSAM2` (`e4a6f35e`) | `general-multimodal-gpu` *(可选)* | 科研与教学场景下，对三维 `CT/MR` 体数据或动态超声序列单层提示后沿 Z 轴/时间轴自动记忆传播分割整颗病灶 | **Pack 脚本调用**：`medcare pack enable <case> general-multimodal-gpu --allow-noncommercial` 后调用离线三维记忆注意力传播脚本 | `gpu-16g` · `1.14 GB` 盘 · 目录峰值 **`3.6 GiB` VRAM / `3.6 GiB` UMA** | **`Apache-2.0 AND LicenseRef-MedSAM2-Research-Education-Only`**（`non_commercial_research_only`：权重限科研教学，受 `--allow-noncommercial` 门禁约束） | **`(c)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **15** | **`BiomedCLIP`**<br>`microsoft/BiomedCLIP-PubMedBERT_256-vit_base_patch16_224` (`9f341de2`) | `general-multimodal-gpu` | 患者混杂归档图像（未标模态截图、病理 H&E 切片、胸片、脑/腹 MRI）的离线零样本模态/解剖切面自动分诊与跨模态图文检索 | **Pack 脚本调用**：`medcare pack enable <case> general-multimodal-gpu` 后运行 `open_clip` 离线脚本（配本地硬链 `BertConfig` `config.json` 垫片，断网零外连） | `gpu-16g` · `0.79 GB` 盘 · 目录 `1.9 GiB`；**GB10 实测**：`4` 图 × `5` 提示词批量推理 **`50.8 ms`** / **`806 MiB` Peak CUDA** | `MIT`（`commercial_ok`） | **`(a)`** GB10 CUDA 13.0 断网合成基准实测通过 |
| **16** | **`SenseVoiceSmall`**<br>`FunAudioLLM/SenseVoiceSmall` (`e8033a3e`) | `voice-clinic-cpu` | 门诊问诊、术前谈话、口腔椅旁交代或查房录音（`.mp3/.wav/.m4a/.flac/.ogg`）离线高速多语种（中/英/粤/日/韩）转写草稿 | **Pack 脚本调用**：`medcare pack enable <case> voice-clinic-cpu` 后运行离线 `funasr` 转写脚本生成 `inbox/` 待核文本草稿 | `cpu`（`0` GPU 可跑）· `0.94 GB` 盘 · `1.5 GiB` RAM / `1.8 GiB` UMA；**GB10 CUDA 实测**：`15.44s` 中英混说音频 **`81.3 ms`**（`RTF=0.0053`，`190×` 实时）/ **`945 MiB` Peak CUDA** | `LicenseRef-FunASR-Model-1.1`（`attribution_required`，允许私有与商用部署，需保留署名） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **17** | **`faster-whisper-small`**<br>`Systran/faster-whisper-small` (`536b0662`) | `voice-clinic-cpu` | 无 GPU 笔记本或纯 CPU 虚机上的离线医疗语音转写兜底（`CTranslate2 INT8`/`FP16` + `av>=12,<17` 原生音频解码） | **Pack 脚本调用**：`medcare pack enable <case> voice-clinic-cpu` 后运行离线 `faster-whisper` CPU 转写脚本 | `cpu` · `0.49 GB` 盘 · `1.0 GiB` RAM / `1.2 GiB` UMA；**GB10 Armv9 CPU (`INT8`) 实测**：`8.63s` 英 / `6.81s` 中 MP3 **`1.16 s` / `1.02 s`（`0 MiB` CUDA）** | `MIT`（`commercial_ok`） | **`(a)`** GB10 Armv9 CPU 合成基准实测通过 |
| **18** | **`faster-whisper-large-v3-turbo`**<br>`mobiuslabsgmbh/faster-whisper-large-v3-turbo` (`0a363e91`) | `voice-clinic-cpu` *(可选)* | 具备 `>=16 GiB` GPU/UMA 时，针对浓重方言口音、远场嘈杂诊室多人对话的高精度语音转写升级选项 | **Pack 脚本调用**：`medcare pack enable <case> voice-clinic-cpu`（`recommend` 在 `gpu-16g+` 上自动标记 `hardware_fit=true`）+ `faster-whisper` CUDA 脚本 | `gpu-16g` · `1.62 GB` 盘 · 目录峰值 **`2.4 GiB` VRAM / `2.4 GiB` UMA** | `MIT`（`commercial_ok`） | **`(c)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **19** | **`NCBI MedCPT-Query-Encoder`**<br>`ncbi/MedCPT-Query-Encoder` (`d83a36cc`) | `research-rag-cpu` | 临床科研与罕见病例文献循证：将临床问题（PICOS）编码为基于 2.55 亿条 PubMed 点击日志训练的 `768` 维语义向量 | **Pack 脚本调用**：`medcare pack enable <case> research-rag-cpu` 后运行离线双塔检索脚本，联动 PubMed E-utilities / ClinicalTrials.gov v2 / OpenFDA | `cpu` · `0.88 GB` 盘 · `0.8 GiB` RAM / `0.8 GiB` UMA；**GB10 CUDA 实测**（与 #20 配对 `3×3` 检索矩阵）：**`72.3 ms`**（`Top-1=3/3`）/ **`852 MiB` Peak CUDA** | `CC0-1.0`（`commercial_ok`，美国国立医学图书馆公有领域） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **20** | **`NCBI MedCPT-Article-Encoder`**<br>`ncbi/MedCPT-Article-Encoder` (`d05a736d`) | `research-rag-cpu` | 与 #19 配对：离线编码本地 PubMed 摘要库、专科指南与去标识化队列摘要，配合 `pyradiomics`/`tableone`/`lifelines` 做科研统计 | **Pack 脚本调用**：`medcare pack enable <case> research-rag-cpu` 离线文献与指南向量化索引脚本 | `cpu` · `0.88 GB` 盘 · `0.9 GiB` RAM / `1.2 GiB` UMA；**GB10 CUDA 实测**（同上双塔联合）：**`72.3 ms` / `852 MiB` Peak CUDA** | `CC0-1.0`（`commercial_ok`） | **`(a)`** GB10 CUDA 13.0 合成基准实测通过 |
| **21** | **`BAAI/bge-m3`**<br>`BAAI/bge-m3` (`5617a9f6`) | `research-rag-cpu` *(可选)* | 同时检索中文国内诊疗规范（CSCO/中华医学会）与英文国际指南（NCCN/ESMO）的超长上下文（`8192` token）稠密+稀疏混合检索 | **Pack 脚本调用**：`medcare pack enable <case> research-rag-cpu`（`gpu-16g+` 可选加速）+ 本地 `transformers` 双语指南嵌入脚本 | `gpu-16g` · `4.59 GB` 盘 · 目录峰值 **`2.8 GiB` VRAM / `2.8 GiB` UMA** | `MIT`（`commercial_ok`） | **`(c)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **22** | **`MedSigLIP-448`**<br>`google/medsiglip-448` (`9cea28a1`) | `general-multimodal-gpu` *(可选)* | 需 `448×448` 高分辨率细节（细微胸片结节、皮肤镜、眼底或高倍病理切块）的离线医学图文特征提取与零样本分诊 | **Pack 脚本调用**：经 `medcare pack enable <case> general-multimodal-gpu` 验签共享只读库（`10` 文件，`3.52 GB`）后由本地 `transformers` 编码脚本调用 | `gpu-16g` · `3.52 GB` 盘 · 目录峰值 **`4.2 GiB` VRAM / `4.2 GiB` UMA** | **`LicenseRef-Google-HAI-DEF`**（`gated_terms_required`：须同意 Google HAI-DEF 条款） | **`(d)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **23** | **`MedGemma 1.5 4B`**<br>`google/medgemma-1.5-4b-it` (`91850547`) | `general-multimodal-gpu` *(可选)* | 完全物理断网（无公网大模型）环境下，在 `>=16 GiB` 独显或 `>=32 GiB` UMA 节点执行本地轻量放射/病理/病历多模态图文初筛问答 | **Pack 脚本调用**：经 `general-multimodal-gpu` 验签共享只读库（`15` 文件，`8.64 GB`）后由本地离线 `transformers` VLM 脚本执行 | `gpu-16g` · `8.64 GB` 盘 · 目录峰值 **`9.8 GiB` VRAM / `9.8 GiB` UMA** | **`LicenseRef-Google-HAI-DEF`**（`gated_terms_required`） | **`(d)`** 已入库只读共享库（待 GB10 冒烟实测） |
| **24** | **`MedGemma 27B`**<br>`google/medgemma-27b-it` (`2d3e00ea`) | `general-multimodal-gpu` *(可选)* | 大统一内存工作站（`uma-128g`，如 `DGX Spark`）或 `>=64 GiB` 多卡节点上的全离线重型纵向 EHR + 多模态影像综合推理（16G/24G 卡自动判 `hardware_fit=false`） | **Pack 脚本调用**：`medcare pack recommend --hardware uma-128g` 解锁容量门禁，读取共享只读库（`24` 文件，`54.90 GB`）运行离线 VLM 脚本 | `uma-128g` · `54.90 GB` 盘 · 目录峰值 **`58.5 GiB` VRAM / `58.5 GiB` UMA** | **`LicenseRef-Google-HAI-DEF`**（`gated_terms_required`） | **`(d)`** 已入库只读共享库（待 GB10 冒烟实测） |

---

## 三、瞬时短进程串行释放将总显存需求压至单模型峰值，四档硬件搭配七重防线闭环双轨交付

### 1. 按次短进程退出归零机制使 16 GiB 独显即可串行跑通 23 款模型（N=24）

![MedCare v2.0 24模型容量阶梯与GB10实测图](assets/medcare-gpu-memory-zh.png)

| 硬件档位（CLI `--hardware` / 探测档位） | 独立显卡方案（Discrete GPU） | 统一内存方案（UMA 一体机） | 可运行模型包范围与实测负载表现 |
|---|---|---|---|
| **档位 0：`--hardware cpu`**<br>（纯 CPU 零显卡版） | **`0 GiB` 显存**（无需任何 GPU） | 普通虚机 / 笔记本 **`8–16 GiB` RAM** | 完整运行 **`core-cpu`（36 项 MCP 工具 + 缓存三维掩膜叠加）+ `voice-clinic-cpu`（`SenseVoiceSmall` + `faster-whisper-small`）+ `research-rag-cpu`（`MedCPT` 双塔）**，峰值内存 `<= 2.0 GiB`。 |
| **档位 1：`--hardware gpu-16g`**<br>（探测 `gpu-16g` / `uma-32g`） | **`16 GiB` VRAM**（RTX 4080 / A4000 / T4 / L4）+ 主机 **`32 GiB` RAM**（`/dev/shm >= 8 GiB`） | **`32 GiB` 统一内存** | 串行跑通除 `MedGemma 27B` 外的 **`23/24` 款 AI 模型**（含 506 层 CT 最高峰 `PANORAMA` `12.5 GiB` VRAM / `16.5 GiB` UMA 与 `TotalSpineSeg` 实测 `4.15 GiB` CUDA）。 |
| **档位 2：`--hardware gpu-24g` / `uma-128g`**<br>（推荐甜点：探测 `gpu-24g` / `uma-64g` / `uma-128g`） | **`24 GiB` VRAM**（RTX 3090 / 4090 / L4 / A10G）+ 主机 `32–64 GiB` RAM | **`64 – 128 GB` 统一内存**（如 **`NVIDIA DGX Spark GB10`，实测可用 `121.69 GiB` UMA**） | 700+ 层超薄全腹 CT 全设备高斯拼接零降级（占 `121.69 GiB` UMA `<14%`）；**`uma-128g` 单机解锁全系 `24/24` 款模型（含 `MedGemma 27B` `58.5 GiB` UMA，余量 `>60 GiB`）**。 |
| **档位 3：科室多床位并发常驻档**<br>（`>= 48 GiB` VRAM / `uma-128g`） | **`>= 48 GiB` VRAM**（L40S / RTX 6000 Ada / H100）+ 主机 `64 GiB` RAM | **`>= 64 GiB`（推荐 `128 GB` DGX Spark）** | 支持高频专科分割与离线多模态模型预热常驻及科室多床位（`medcare ward`）2～3 路并发推理。 |

### 2. 关键架构取舍预先反驳与方法学适用边界

1. **为何默认采用「按次瞬时短进程」而非「24 模型长驻守护池」？** 若 24 款模型全部常驻，静态权重与激活峰值合计超 `110 GiB`。短进程虽在本地 PCIe NVMe 上引入 `0.35–2.05 s` 冷加载开销，但进程退出由操作系统内核强制回收全部 CUDA 显存与 `/dev/shm` 匿名体素（归零率 `100%`，共 10 套实测验证），将硬件门槛降至 `16 GiB` 独显，且生成的 `.nii.gz` 三维掩膜在控制面持久缓存供毫秒级复用；高频多床位场景可按档位 3 选配常驻池。
2. **为何 #9–#24 暂走外部 Pack CLI/脚本而非一次性塞入 20+ 个新 MCP 工具？** 将 MCP 暴露面收敛在 **42 个高频正交工具（36 核心 + 6 GPU）** 可避免智能体工具选择稀释，同时用进程边界天然隔离 `LGPL-3.0`（`TotalSpineSeg`）传染性与非商用科研代码（`SpineNet`）；当前局限是 #9–#24 需经 CLI 生成掩膜/文稿后再由 `medcare import-nifti` 或 `inbox/` 入库，后续按临床调用频次择优下沉至受限 Worker 动作。
3. **合成冒烟基准与真实薄层全卷临床耗时的物理边界**：GB10 实测矩阵中的 `50.8 ms`～`23.93 s` 与 `4.15 GiB` 峰值系基于 `64³`–`96³` 断网合成体数据的零 PHI 功能与内存清理基准；面对真实医院 `506–700` 层 `0.625–1.0 mm` 全腹盆增强 CT 时，3D `nnU-Net` 滑窗体素量放大约 `40–80` 倍，单卷耗时为 `15–55 s`、UMA 峰值为 `13.0–16.5 GiB`，两套口径已在上表并列呈现、严禁混用。

### 3. 内核级 O_NOFOLLOW 验签、双端许可证硬门禁与七重零隐私防线闭环医患双轨报告

![MedCare 四大标准业务数据流向图](assets/medcare-workflows-zh.png)

- **内核 `O_NOFOLLOW` 禁软链遍历 + 全文件 SHA-256 权重强验签**：`packs.py` 与 `worker.py` 从根路径起执行 `assert_strict_dir_no_symlinks`，并通过 `os.open(..., O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=...)` 逐段打开模型文件，遇软链即抛 `ELOOP`、遇组/全局可写清单（`st_mode & 0o022`）即阻断。针对 `nnU-Net v2` `.pth` `pickle` 反序列化风险，所有 `.pth/.pt` 必须通过 `medcare_models_manifest.json` SHA-256 校验方可加载（`Qwen2.5-VL` 强制 `.safetensors`，`MONAI` 强制 `weights_only=True`），`run-worker` 锁死 `HF_HUB_OFFLINE=1` 杜绝运行时联网拉取未审计权重。
- **五级许可证治理与非商用双端硬门禁**：`commercial_ok`（`Apache-2.0`/`MIT`/`CC0-1.0`）与 `attribution_required`（`CC-BY-4.0`/`CC-BY-SA-4.0`/`FunASR-1.1`）直接可用；`LGPL-3.0`（`TotalSpineSeg`）隔离于独立 CLI 子进程；非商用科研模型（`PANORAMA`、`Qwen2.5-VL-3B`、`SpineNet`、`MedSAM2`）强制要求**病例侧 `medcare pack enable ... --allow-noncommercial`（绑定活动 `profile` 落盘 `state/packs.json`）与 Worker 端 `MEDCARE_ALLOW_NONCOMMERCIAL=1` 同时开启**，缺一即抛 `PermissionError`。
- **七重零隐私防线与医患双受众「零层平铺 Paper」报告**：通过① 双仓物理隔离与 CI 阻断（`check2` 拦截 `DICM` 头、私钥与内网 IP）、② DICOM 不可逆 SHA-256 匿名 `token` 与超声烧录条遮罩、③ GPU `/dev/shm` 纯内存零落盘、④ 本地双路离线拍单与录音转写、⑤ 在线大模型最小脱敏暴露与打印留白、⑥ `NFSv4.1 ro,root_squash` 只读卷与 `ForceCommand`（含 `--user-mode` `flock` 原子锁）、⑦ 六原则密码学签名链（`check1..check6`），由 `medcare build-papers` + `verify-all` + `check-layout --zero-layer --browser-cjk` 输出零页签、零弹窗、零折叠的**《临床医生 MDT 参考简报》**（含精确 PACS 层号、切缘不确定性警戒环、离线 3D WebGL 与 `DICOM-SEG`）与**《患者及家属白话门诊沟通单》**（`15px` 大字提问卡、停换药与引流报警红线）。
