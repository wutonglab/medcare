# MedCare · 零隐私单患者/科室级病历治理与定量三维 DICOM 阅片 MCP 引擎

**[English](README.md)** | **简体中文** · **[系统总体结构与隐私安全方案](docs/ARCHITECTURE.md)** · **[第三方开源致谢与学术引用](THIRD_PARTY_NOTICES.md)** · **开源协议：Apache-2.0**

**MedCare** 是一套面向临床复核、外科术前规划与家庭病程管理的开源 **Zero-PHI（代码仓零患者隐私）** 医疗证据引擎。它通过 **Model Context Protocol (MCP)** 将前沿大模型 / 智能体（Orca Bot、Claude Code、Devin、Cursor、Codex）与**本地确定性医学公式、16-bit 原始 DICOM 物理测绘、三维呼吸弹性配准及可选无状态 `/dev/shm` 深度学习分割**严密结合——让大模型只负责多学科逻辑推理与医患双体裁沟通，绝不凭记忆口算数值，也绝不接触未脱敏原始光盘。

> **临床与合规免责声明**：本项目系按 `Apache-2.0` 协议开源的医工交叉研究与临床信息整理辅助工具（`"AS IS"`），**不属于**获批医疗器械（NMPA / FDA / CE），任何定量参数、分割轮廓或风险评分均**不可**替代主诊医师、放射科、麻醉科及病理科基于医院原片与组织学金标准的临床决策。

---

## 一、使用前需要准备什么？（虚拟机配置、GPU 显存门槛与数据安全保障）

### （a）虚拟机 / 主机准备要求（纯虚机核心版 —— **0 GPU 即可满血运行**）
MedCare 内部严格拆分为**「36 项纯虚拟机核心（`src/medcare_engine/`）」**与**「6 项可插拔 GPU 扩展包（`plugins/gpu/`）」**。没有显卡同样可以完整使用全部核心能力：

| 部署形态 | 虚拟机 / 主机配置要求 | 磁盘空间 | 可运行能力与安全等级 |
|---|---|---|---|
| **单虚机 / 个人电脑开箱版** | 1 台 Linux（Ubuntu 22.04/24.04）或 macOS 虚机/主机 · `2–4 vCPU` · **`8–16 GiB 内存`** · Python `3.11+` | 约 `30 GB SSD`（另加患者 DICOM 光盘体积） | 完整运行 **36 项核心 MCP 工具**：全量化验纵向矩阵、12 组生化恒等式守恒验账、围术期风险卡、16-bit 原像素（HU/ADC/PDFF）定量、`SimpleITK` 三维呼吸弹性配准、360° 血管接触角、MPR/CPR、标准 `DICOM-SEG` 与离线 3D WebGL 模型导出。 |
| **高安全双 VM 生产隔离版** *(可选，见 [`docs/DEPLOY-VM.md`](docs/DEPLOY-VM.md))* | **MedCare VM**（`4 vCPU / 16 GiB RAM`）+ **Storage VM**（`NFSv4.1 ro,root_squash` 只读影像专卷） | `30–60 GB` 主控盘 + 可扩容只读影像卷（每套薄层 CT/MR 约 `1.3 GB`） | MCP 运行于无特权账户 `mcview`，配合 `OpenSSH ForceCommand` 锁定唯一只读入口（越权命令一律 `exit 126` 拒绝），从文件系统层杜绝原始 DICOM 被覆写或误删。 |

### （b）可选 GPU 插件最小资源要求（逐个开源项目拆解与整体选型）
若具备本地 CUDA 显卡或远端 **NVIDIA DGX Spark** 节点，执行一行 `./bin/medcare plugin enable <病历目录> gpu` 即可动态挂载 **6 项重算力工具**（总计 **42 项 MCP 工具**）。

由于 GPU Worker 采用**「按需短生命周期子进程串行执行」**机制——每次仅加载当前请求的 **1 个**模型，在 `/dev/shm` 内存盘跑完回传后**进程立即退出，显存与 `/dev/shm` 100% 归零释放**（生成的三维 `.nii.gz` 掩膜仅约 `100 MiB` 缓存在 CPU 虚机毫秒级复用），**项目整体 GPU 容量需求仅取决于单项最高峰，而非 8 个模型简单累加**：

| 整体硬件档位 | 独立显卡方案（显存 + 系统主存分离） | 统一内存方案（UMA：CPU/GPU/`/dev/shm` 共享池） | 适用场景与磁盘占用 |
|---|---|---|---|
| **档位 0：纯虚机核心版** | **`0 GiB` 显存**（无需显卡） | 主控虚机 `8–16 GiB` 普通内存即可 | 运行全部 36 项核心工具及已缓存三维掩膜的轮廓叠加与网格导出。 |
| **档位 1：全功能最低门槛** | **`16 GiB` 独立显存**（如 RTX 4080 / A4000 / T4 / L4）+ 主机 **`32 GiB` 内存**（`/dev/shm >= 8G`） | **`32 GiB` 统一内存** | 串行跑通**全部 8 大开源 AI 模型**；预热全套权重与 CUDA 环境仅需约 **`25 GB` 磁盘**（患者数据落盘恒为 **`0` 字节**）。 |
| **档位 2：推荐生产甜点配置** | **`24 GiB` 独立显存**（如 RTX 3090 / 4090 / L4 / A10G）+ 主机 `32–64 GiB` 内存 | **`64 – 128 GB` 统一内存** *(如 **`NVIDIA DGX Spark GB10`，实测可用 `121.69 GiB`**，峰值占比 `< 15%`)* | 面对 700+ 层胸腹盆连扫薄层 CT 仍可全设备 GPU 高斯拼接零降级，单套全器官分割耗时 `15–55s`。 |
| **档位 3：科室多床位常驻并发** | **`48 GiB` 独立显存**（如 L40S / RTX 6000 Ada） | **`>= 64 GiB` 统一内存** | 供未来将 8 模型全部常驻显存预热 + 多路并发（常驻权重 `~19 GiB` + 并发激活 `~22 GiB` ≈ `41 GiB`）。 |

**八大开源 GPU 项目逐项峰值需求** *(基准：506 层 `512×512×506` 1.0mm CT / 80 层 3.0T MR，已含 `~0.9 GiB` CUDA Context)*：
1. **`DKFZ nnUNet_panorama`**（`ResEncUNet-L`，6 类 CT 胰胆管与肿瘤分割，全 GPU 拼接）：独立显存 **`9.5–12.5 GiB`** ｜ 统一内存 **`13.0–16.5 GiB`** *(全系统最高峰)*
2. **`TotalSegmentator v2`**（117 类 CT / 50 类 MR / Couinaud 肝八段）：独立显存 **`7.5–10.5 GiB`**（`--fast` 仅 `3.5–4.5 GiB`）｜ 统一内存 **`11.5–14.5 GiB`**
3. **`Qwen2.5-VL-3B-Instruct`**（`BF16 + SDPA` 离线化验单视觉核验）：独立显存 **`8.5–10.2 GiB`** ｜ 统一内存 **`10.0–11.8 GiB`**
4. **`DKFZ PANTHER Task 1`**（T1w 动态增强核磁肿瘤分割）：独立显存 **`5.5–7.5 GiB`** ｜ 统一内存 **`7.5–9.5 GiB`**
5. **`MONAI DiNTS`**（`96³` 滑窗 `sw_batch=8`，CT 胰腺与肿瘤）：独立显存 **`5.0–6.8 GiB`** ｜ 统一内存 **`8.0–10.5 GiB`**
6. **`Stanford Merlin 3D`**（全卷 CT 20+ 征象零样本防漏二审）：独立显存 **`3.8–5.2 GiB`** ｜ 统一内存 **`5.5–7.0 GiB`**
7. **`TorchXRayVision`**（18 类胸部平片筛查）：独立显存 **`0.9–1.3 GiB`** ｜ 统一内存 **`1.5–2.0 GiB`**
8. **`RapidOCR` (ONNXRuntime)**（高速行对齐单据版面识别，默认 CPU）：独立显存 **`0 GiB`** ｜ 统一内存 **`0.5–0.9 GiB`**

### （c）患者数据安全是怎么保障的？（七重纵深隐私防线）
1. **程序与数据物理分仓**：患者工作目录强制建在代码仓外部（如 `~/medcare-cases/case-01`），`.gitignore` 与 CI 门禁双重拦截任何 `.dcm`、私钥或内网 IP 进入代码仓；
2. **DICOM 哈希去标识与烧录条遮罩**：检查与序列映射为不可逆 SHA-256 匿名代号（原始路径表 `0600` 锁在本地状态目录，不暴露给 MCP）；`sr_summary` 自动剥离姓名与 UID，彩超/造影自动裁剪顶部烧录姓名栏；
3. **GPU 节点纯内存 `/dev/shm` 零落盘**：主控虚机先在内存剥离 **100% DICOM 患者标签**转为纯几何体素流，直传 GPU 节点的 `/dev/shm` 内存盘（`0700`）并在 `finally` 块即时擦除，**GPU 硬盘患者残留恒为 `0` 字节**；
4. **纸质单据本地离线双通道识读**：`inbox/` 内的拍照化验单由本地 `OpenCV + RapidOCR + Qwen2.5-VL-3B` 离线核对，绝不上传外部商业云 OCR；
5. **在线大模型最小脱敏暴露**：在线大模型无法直接读取 `inbox/` 原图或原始光盘文件，仅能通过受控 MCP 工具读取脱敏指标与去标识切片，打印版报告姓名与病案号栏留白供线下手填；
6. **只读存储挂载与受限 SSH 沙箱**：生产环境采用 `NFSv4.1 ro,root_squash` 只读挂载与 `OpenSSH ForceCommand` 单向锁定；
7. **财务六原则密码学签名链（`check1..check6`）**：自动校验生化内生恒等式与报告 `SHA-256` 不可变快照签名，严禁脏数据签发。

---

## 二、3 步开箱即用黄金路径（交给 Agent 或自己敲均可）

### 方式 A：直接把仓库交给您的 AI Agent（零手动配置）
在 **Claude Code、Devin、Orca Bot、Cursor 或 Codex** 中直接发送这一句话：
> *“请克隆 `https://github.com/wutonglab/medcare.git`，按根目录 `AGENTS.md` 执行 `bash scripts/setup.sh` 和 `./bin/medcare demo` 验证环境，然后运行 `./bin/medcare up ~/medcare-cases/case-01` 帮我建好病例目录，并告诉我把报告和 DICOM 片子放进哪个文件夹。”*

### 方式 B：自己执行 3 条黄金命令

```bash
# 第 1 步：克隆仓库并一键完成环境搭建 + 36 工具合成病例自检（约 20 秒，无需任何真实病历）：
git clone https://github.com/wutonglab/medcare.git
cd medcare
bash scripts/setup.sh
./bin/medcare demo

# 第 2 步：在仓库外部初始化患者专属目录（自动生成放文件指南与 Agent MCP 配置）：
./bin/medcare up ~/medcare-cases/case-01 --agent claude   # 可选：orca | devin | claude | cursor | codex

# 第 3 步：把资料直接丢进对应文件夹，再跑一次 medcare up 即可读取：
#   - 医院 PDF 报告、化验单照片  --> 放进 ~/medcare-cases/case-01/inbox/
#   - 医院光盘或云胶片 .dcm 文件夹 --> 放进 ~/medcare-cases/case-01/raw/<检查目录名>/
#   - 核对后的时间轴与化验 CSV   --> 放进 ~/medcare-cases/case-01/records/ 与 imaging/
./bin/medcare up ~/medcare-cases/case-01 --agent claude
```

`medcare up` 会**全自动**完成：`inbox/` 离线草稿提取、自动识别标准 `DICOMDIR` 光盘或纯 `.dcm` 文件夹（甚至自动归整散落在 `raw/` 顶层的 `.dcm` 文件）、建立脱敏三维空间索引、写入对应 Agent 的 MCP 配置与三大标准 Skill（`medcare-onboarding`、`clinical-review`、`medical-report-typesetting`），并执行 `probe` 端到端健康验收。

---

## 三、完整 42 项 MCP 工具总表（36 纯虚机核心 + 6 可选 GPU 插件）

- **纯虚机核心 36 项（零 GPU 依赖）**：涵盖 `patient_files`、`patient_text`、`labs`、`labs_overview`、`clinical_overview`、`perioperative_risk_card`、`oncology_icu_overview`、`family_care_pack`、`reconcile_audit`、`studies`、`locate`、`sheet`、`frame`、`roi`、`sr_summary`、`coverage`、`review_page`、`review_status`、`quant`、`quant_3d`、`spatial`、`align`、`register_3d`、`segment_3d`、`mpr`、`cpr`、`mip_3d`、`xray_chest_abdomen`、`vessel_invasion_3d`、`liver_territory_3d`、`body_composition`、`longitudinal_recist_3d`、`enhancement_and_radiomics_3d`、`ensemble_uncertainty_3d`、`export_3d_scene`、`export_dicom_seg`。
- **可选 GPU 插件 6 项（按需热插拔）**：`gpu_status`、`gpu_segment_organs`、`gpu_specialist_models`、`gpu_merlin_3d_findings`、`gpu_vlm_dual_intake`、`gpu_ocr_inbox_image`。

---

## 四、深入文档、第三方社区致谢与开源许可证

- **[《MedCare 系统总体结构与隐私安全设计方案》](docs/ARCHITECTURE.md)** · **[《5 分钟快速上手指南》](docs/QUICKSTART.md)** · **[《GPU 插件手册》](plugins/gpu/README.md)** · **[《高安全双 VM 部署手册》](docs/DEPLOY-VM.md)**
- **[《第三方开源组件与学术论文引用清单（THIRD_PARTY_NOTICES.md）》](THIRD_PARTY_NOTICES.md)**：完整致谢并引用 `TotalSegmentator`、`nnU-Net v2`、`DKFZ PANORAMA`（*注：上游预训练权重为 `CC-BY-NC-4.0` 非商业科研/个人许可*）、`DKFZ PANTHER`（`CC-BY-4.0`）、`Stanford Merlin`、`MONAI`、`TorchXRayVision`、`Qwen2.5-VL`、`RapidOCR`、`SimpleITK`、`pydicom`、`highdicom`、`OpenCV` 与 `mcp`。本仓库仅分发原创引擎源码，不打包分发任何第三方模型权重文件。
- **开源许可证**：本项目源码采用 **[Apache License 2.0](LICENSE)** 授权发布。欢迎参阅 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [SECURITY.md](SECURITY.md) 参与共建。
