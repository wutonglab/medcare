---
name: clinical-review
description: Single-patient multi-disciplinary clinical & quantitative DICOM surgical review workflow using the 42 MedCare MCP tools (36 VM Core + 6 optional GPU Plugin).
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# MedCare 跨专科临床病历与原片定量复核标准作业流（SOP · v10）

面向**数字病历/云胶片/光盘归集 → 纯 CPU 确定性建库（`medcare up`）→ `medcare pack recommend` 专科与算力自适应按需挂载 → 医患双轨标准参考报告交付**全链路，当需要对肝胆胰腹盆、脊柱、口腔颌面等多专科病例进行系统分析或医工协同展示时，按以下 6 步执行：

## 1. 锁定不可变病历快照、专科模型包状态与确定性围术期评分
1. 先按需执行 `medcare pack recommend <case_dir>` 核查当前病例匹配的 CPU 优先包（`core-cpu`、`voice-clinic-cpu` 离线问诊转写、`research-rag-cpu` 文献与队列统计）及可选专科 GPU 包（`hepatobiliary-gpu`、`spine-mri-gpu`、`dental-cbct-gpu`、`general-multimodal-gpu`）与许可证边界；调用 `patient_files` 记录 `commit`；调用 `clinical_overview`、`labs_overview` 与 `perioperative_risk_card`（传入已知 `age`、`sex`、`weight_kg`、`height_cm`），一次性获取全量化验纵向流式矩阵、确定性生理与围术期量表（`ALBI`、`MELD-Na`、`CKD-EPI eGFR`、`CrCl`、`FIB-4`、`阴离子间隙 AG`、`Onodera PNI`、`ARISCAT`、`Lee RCRI`、`Caprini`、`NRS-2002 / ESPEN`）、在服药围术期警报及术后多管路引流监护状态。
2. 用 `patient_text` 核查 `records/timeline.md`、`imaging/reports.md`、`records/medications.csv`、`records/vitals_io.csv` 及 `records/updates/` 原文细节，严格区分采样时间、签发时间、手术时间与家属口述时间，识别压缩截图带 `≈` 待核项与药物干扰（如维生素 K1 对 PIVKA-II、SGLT2i 达格列净对正常血糖酮症 eDKA、甘草酸制剂对血钾的影响）。

## 2. 书面影像报告与原始 16-bit DICOM 序列对账
1. 调用 `studies` 获取 `token` 并核对检查日期、模态、方位、层厚、像素间距、`b_value` 与 `scale_note`；有结构化报告时调用 `sr_summary`。
2. 对书面报告点名的图号（如 `Se5 Im38`），先用 `locate` 映射候选帧号，再用 `frame` / `sheet` 调阅原矩阵图像肉眼核实解剖标志，严禁将不同序列相同序号直接当作同一空间层面。

## 3. 原像素物理定量、三维呼吸配准与多模型交叉验证
1. **跨期相/跨模态三维配准**：同参考系用 `align` 投射，存在屏气错位时调用 `register_3d`（`rigid` / `bspline`）消除膈肌与脏器呼吸位移。
2. **跨专科多模型分割与切缘/神经管距不确定性量化**：调用 `quant`、`quant_3d`、`segment_3d`、`vessel_invasion_3d`（72 扇区 360° 接触角）、`liver_territory_3d`（门脉 Voronoi 流域与虚拟切肝）、`body_composition`（CT L3 骨骼肌密度与内脏脂肪）及 `enhancement_and_radiomics_3d`（多期强化曲线 `TIC` 与 3D IBSI 组学）；挂载 `gpu` 插件时可按专科调用 `gpu_segment_organs`（含开放 `Apache-2.0` 任务 `total`、`total_mr`、`liver_segments`、`vertebrae_body`、`vertebrae_mr`、`teeth` 77 类牙位、`craniofacial_structures`）、`gpu_specialist_models`（`nnunet_panorama` / `nnunet_panther_mr` / `monai_pancreas_tumor`）与 `ensemble_uncertainty_3d` 生成跨模态共识核心与外围不确定性警戒环，并通过 `gpu_merlin_3d_findings` 执行全卷独立防漏核查。
3. **三维重建与标准导出**：用 `mpr`、`mip_3d`、`cpr` 生成带解剖轮廓叠加的关键切面，按需调用 `export_3d_scene`（离线 WebGL 旋转网格）与 `export_dicom_seg`（国际标准二进制 `DICOM-SEG`）。

## 4. 证据四分法与医学边界校准
所有结论必须严格分栏标注，禁止将算法测量或零样本筛查分值包装为确定性临床诊断：
1. **医院书面报告原文**（引述具体报告号与原文用词，未取活检时明确写明组织学与分期未确认）；
2. **家属口述记录与沟通计划**（标明待门诊医嘱或药盒核实）；
3. **原始 DICOM 几何与多模型非诊断性定量观察**（如实披露种子/包络敏感性、跨设备配准偏置及模型间 `Dice / HD95` 分歧）；
4. **提请主诊外科、放射科、麻醉科及病理科终审确认的问题清单**。

## 5. 跨专科医患双轨标准参考 HTML 报告排版与质检
若任务涉及生成或更新双轨报告（面向临床团队与医工交流的《MDT 临床参考简报》+ 面向患者与家属的《门诊沟通大字手写单》），**必须同步调用 `medical-report-typesetting` Skill**，支持 `medcare build-papers` 自动生成并在交付前跑通 `medcare check-layout --browser-cjk` 零碰撞与 A4 净高防断页检测。

## 6. 终审快照回查与六原则签名对账
结束前重读 `patient_files` 与 `studies` 确认版本未变；涉及数据入库或报告更新时运行 `medcare reconcile all` 确保 `check1..check6` 6/6 全项 `PASS`。
