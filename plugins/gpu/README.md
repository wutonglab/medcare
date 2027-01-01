# MedCare GPU 算力扩展插件（`plugins/gpu`）

本目录为 `MedCare` 的**可选可插拔 GPU 扩展包**。

- **不使用本插件时**：主仓 `src/medcare_engine/` 作为 **100% 纯虚拟机核心（VM Core）** 独立运行，仅需普通 CPU 虚机即可完整提供 **36 个**临床全量化验、围术期风险卡、物理定量、`SimpleITK` 三维弹性配准、多模型不确定性环、`DICOM-SEG` 导出与六原则对账 MCP 工具，零 GPU 依赖、零冗余报错。
- **启用本插件后**：动态向 MCP 服务端额外注入 **6 个重算力深度学习与离线多模态工具**（总计 **42 个** MCP 工具），支持本机 CUDA 直连或通过受限 SSH 连接远端 **NVIDIA DGX Spark（GB10 Grace Blackwell，128 GB 统一内存）** 无状态 `/dev/shm` 零落盘协处理节点。

---

## 插件新增的 6 个专属 MCP 工具

| 工具名 | 能力说明 |
|---|---|
| `gpu_status` | 探测本机 CUDA 或远端 DGX Spark 协处理节点的架构（`aarch64`/`x86_64`）、GPU 型号、统一内存容量、`worker_sha256` 及 8 大开源模型就绪状态 |
| `gpu_segment_organs` | **3D `TotalSegmentator v2` 深度学习分割**：自动将 DICOM 剥离全部患者身份标签转为匿名三维矩阵流式送入 GPU `/dev/shm` 内存盘，默认支持开放 `Apache-2.0` 任务：`total`（117 类 CT 全器官血管）、`total_mr`（50 类 MR 器官）、`body` / `body_mr`、`liver_segments` / `liver_segments_mr`（Couinaud 肝八段体积与残肝比 `FLR%`）、`liver_vessels`、`lung_nodules`、`lung_vessels`（`v2.18.0` 任务 `117`）、`pleural_pericard_effusion`、`vertebrae_body` / `vertebrae_mr`（脊柱椎体）及 `teeth`（77 类牙位/牙髓/修复体）与 `craniofacial_structures`（颅颌面骨；按 `v2.18.0` 契约后三项拒绝 `--fast` 与 `roi_subset`）。注：`tissue_types`（`481`）与 `tissue_types_mr`（`925`）属上游需独立许可证任务，默认不预热 |
| `gpu_specialist_models` | **专科冠军分割与胸片模型簇**：支持 `nnunet_panorama`（*Lancet Oncol* 2026 6类 CT 胰胆管与肿瘤分割）、`nnunet_panther_mr`（*MedIA* 2026 PANTHER 第一名 T1w CE MRI 胰腺肿瘤分割）、`monai_pancreas_tumor`（MONAI DiNTS）与 `cxr_torchxrayvision`（18类胸片征象筛查） |
| `gpu_merlin_3d_findings` | **斯坦福 `Merlin`（*Nature* 2026）全卷 3D CT 基础模型独立二审**：对整套薄层腹部 CT 执行 20+ 项关键征象零样本视觉-语言对比防漏筛查 |
| `gpu_vlm_dual_intake` | **`Qwen2.5-VL-3B` + `RapidOCR` 本地离线双通道病历单据对账**：双路独立提取复杂化验单/报告数值并逐项交叉校验，不一致项自动拦截 |
| `gpu_ocr_inbox_image` | 调用 GPU 节点的行对齐版面 OCR 引擎提取 `inbox/` 复杂多栏化验单图片并输出结构化候选检验行（GPU 节点零文件残留） |

---

## GPU 显存（VRAM）与统一内存（UMA）需求速查

由于 Worker 采用**按需短生命周期无状态子进程串行执行**（单次仅加载 1 个模型，推理完毕进程退出即 100% 释放显存与 `/dev/shm`），**项目整体容量需求由单项最高峰决定，而非 8 个模型简单累加**：

- **各项目单项峰值（以 506 层 `1.0mm` 全腹盆 CT / 3.0T MR 为基准）**：
  1. `DKFZ nnUNet_panorama`（`ResEncUNet-L` 全设备 GPU 拼接）：独立显存 **`9.5–12.5 GiB`** ｜ 统一内存 **`13.0–16.5 GiB`**（全系统最高峰）
  2. `TotalSegmentator v2`（117 类 CT / 肝八段）：独立显存 **`7.5–10.5 GiB`**（`--fast` 模式 `3.5–4.5 GiB`）｜ 统一内存 **`11.5–14.5 GiB`**
  3. `Qwen2.5-VL-3B-Instruct`（`BF16 + SDPA`）：独立显存 **`8.5–10.2 GiB`** ｜ 统一内存 **`10.0–11.8 GiB`**
  4. `DKFZ PANTHER Task 1`（T1w CE MRI 肿瘤分割）：独立显存 **`5.5–7.5 GiB`** ｜ 统一内存 **`7.5–9.5 GiB`**
  5. `MONAI DiNTS`（`96³` 滑窗 `sw_batch=8`）：独立显存 **`5.0–6.8 GiB`** ｜ 统一内存 **`8.0–10.5 GiB`**
  6. `Stanford Merlin 3D`（全卷 CT 零样本二审）：独立显存 **`3.8–5.2 GiB`** ｜ 统一内存 **`5.5–7.0 GiB`**
  7. `TorchXRayVision`（2D 胸片 18 类）：独立显存 **`0.9–1.3 GiB`** ｜ 统一内存 **`1.5–2.0 GiB`**
  8. `RapidOCR`（ONNX 默认 CPU）：独立显存 **`0 GiB`** ｜ 统一内存 **`0.5–0.9 GiB`**
- **MedCare 整体硬件选型要求**：
  - **独立显卡（Discrete GPU）**：最低 **`16 GiB` VRAM**（推荐 **`24 GiB` VRAM**，如 RTX 3090/4090/L4/A10G）+ 主机系统内存 `>= 32 GiB`（保障 `/dev/shm >= 8 GiB`）；
  - **统一内存设备（UMA，如 NVIDIA DGX Spark GB10）**：最低 **`32 GiB` 统一内存**；在标称 **`128 GB`（实测可用 `121.69 GiB`）DGX Spark** 上，单任务整体峰值仅占 **`< 15%`**（即使未来改为 8 模型全部常驻 + 多床位并发，总占用约 `41 GiB` 亦绰绰有余）；
  - **模型权重静态磁盘空间**：8 项预热权重合计约 `13.2 GB`，连同 CUDA Python 环境总计仅需约 **`25 GB` 磁盘**（患者数据落盘恒为 **`0` 字节**）。

---

## 如何启用或拔除 GPU 插件

### 1. 在 GPU 节点（如 1 台 NVIDIA DGX Spark）一键安装无状态 Worker

```bash
git clone git@github.com:wutonglab/medcare.git
cd medcare
# 标准特权隔离部署（创建系统账户 medcare-gpu 与 /opt/medcare-gpu）：
sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <MEDCARE_VM_IP> /path/to/gpu_client_id.pub --prewarm-weights
# 无免密 sudo 的开发者账号用户态部署（安装至 $HOME/medcare-gpu 并原子追加 ~/.ssh/authorized_keys）：
bash plugins/gpu/scripts/dgx-spark-setup.sh --user-mode <MEDCARE_VM_IP> /path/to/gpu_client_id.pub --prewarm-weights
```
> `--prewarm-weights` 会严格预下载并逐项校验全部开放 `Apache-2.0` `TotalSegmentator v2.18.0` 任务的 `checkpoint_final.pth` 并写出 `medcare_models_manifest.json`（任一任务下载或校验失败即非零退出）；需上游独立许可的任务（`tissue_types` / `tissue_types_mr`）及第三方专科模型（`PANORAMA`、`PANTHER`、`MONAI DiNTS`、`Merlin`、`Qwen2.5-VL` 等）需另行配置至受信任 `MEDCARE_MODEL_ROOT` 并生成清单。NVIDIA DGX Spark GB10（`CUDA 13.0`、`aarch64`）用户态部署、依赖锁版、离线 `BiomedCLIP` 配置与合成零 PHI 基准参考见 [`docs/DEPLOY-DGX-SPARK.md`](../../docs/DEPLOY-DGX-SPARK.md)。

### 2. 在 MedCare 虚拟机一键插拔插件

- **单机/同事工作区模式**：
  ```bash
  # 查看可用插件与启用状态：
  ./bin/medcare plugin list ~/cases/patient-01

  # 启用 GPU 插件（连接远端 DGX Spark，或省略 --gpu-ssh 使用本机 GPU）：
  ./bin/medcare plugin enable ~/cases/patient-01 gpu \
    --gpu-ssh medcare-gpu@<DGX_SPARK_IP> \
    --gpu-key ~/.ssh/gpu_client_id \
    --gpu-known-hosts ~/.ssh/gpu_known_hosts

  # 端到端校验（自动校验 23 核心 + 3 GPU 插件 = 26 个工具）：
  ./bin/medcare probe ~/cases/patient-01

  # 随时一键拔除，瞬间退回纯 VM 23 工具模式：
  ./bin/medcare plugin disable ~/cases/patient-01 gpu
  ```

- **高隔离生产服务模式（`/etc/medcare.json`）**：
  在 `/etc/medcare.json` 中按需加入 `"plugins": ["gpu"]` 与 `"plugin_configs": {"gpu": {"ssh": "...", "ssh_key": "...", "known_hosts": "..."}}` 即可动态挂载；移除 `"plugins"` 字段即恢复纯 VM 模式。
- **共享只读模型库（`MEDCARE_MODEL_ROOT`）、权重哈希清单与个人默认 / 商用过滤策略**：
  模型目录（含本机与共享只读盘如 `/mnt/models/medcare`）中的全部 PyTorch/nnU-Net `.pth`/`.pt` 权重在送入下游加载器前均强制校验非全局可写的 `medcare_models_manifest.json` SHA-256 清单；Worker 自动分离可写配置目录 `TOTALSEG_HOME_DIR` 与只读权重目录 `TOTALSEG_WEIGHTS_PATH`（校验 `Dataset*/<trainer>__<plans>__<model>/fold_*/checkpoint_final.pth` 及嵌套裁剪依赖），不完整时平滑回退。面向个人/家庭照护默认启用非商用科研权重（`nnunet_panorama`、`vlm_dual_ocr` 等，须先在病例侧执行 `medcare pack enable <case> hepatobiliary-gpu`）；如需强制纯商用过滤，可在 CLI 传 `--commercial-only` 或在主机/Worker 设置 `MEDCARE_COMMERCIAL_ONLY=1`（或 `MEDCARE_ALLOW_NONCOMMERCIAL=0`）。
