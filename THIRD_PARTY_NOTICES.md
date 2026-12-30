# Third-Party Open-Source Notices & Academic Attribution

MedCare stands on the shoulders of the open-source medical imaging, scientific Python, and clinical AI research communities. **This repository distributes only MedCare's own source code under the Apache-2.0 License; it does NOT bundle or redistribute any third-party pre-trained model weights.**

When users optionally enable the GPU plugin (`plugins/gpu`), weights are fetched directly from their official upstream repositories under each upstream author's license terms. If you publish academic work or clinical research assisted by MedCare, please cite the relevant upstream foundational papers listed below alongside MedCare.

---

## 1. Core VM Runtime & Medical Standard Libraries (Always Installed)

| Component | Upstream Repository | License | Role in MedCare |
|---|---|---|---|
| **Model Context Protocol Python SDK (`mcp`)** | https://github.com/modelcontextprotocol/python-sdk | MIT | Typed JSON-RPC stdio MCP server & client verification probe |
| **`pydicom` & `pylibjpeg` / `pyjpegls`** | https://github.com/pydicom/pydicom | MIT | 16-bit multi-frame Enhanced CT/MR, ultrasound RGB/YBR, XA & DICOM SR parsing |
| **`highdicom`** | https://github.com/ImagingDataCommons/highdicom | MIT | Standards-compliant multi-frame binary `DICOM-SEG` export (`Bridgehead` / IDC) |
| **`SimpleITK` (ITK)** | https://github.com/SimpleITK/SimpleITK | Apache-2.0 | 3D rigid & B-spline deformable respiratory registration, Maurer surface distance & morphology |
| **`OpenCV` (`opencv-python-headless`)** | https://github.com/opencv/opencv | Apache-2.0 | Document perspective rectification, 2-column lab slip de-interleaving & burned-in header masking |
| **`NumPy` & `Pillow`** | https://github.com/numpy/numpy · https://github.com/python-pillow/Pillow | BSD-3-Clause / MIT-CMU | Native Modality-LUT rescaling, 3D IBSI shape/GLCM radiomics, Voronoi vascular territories & Dual Surface Nets WebGL meshes |

---

## 2. Optional GPU Plugin Models & Frameworks (`plugins/gpu`)

> **Important Commercial vs. Research Licensing Note:**
> Core GPU components (`TotalSegmentator`, `nnU-Net v2`, `DKFZ PANTHER`, `MONAI DiNTS`, `Stanford Merlin`, `TorchXRayVision`, `RapidOCR`) carry permissive licenses (`Apache-2.0`, `MIT`, or `CC-BY-4.0`). By contrast, **`MIC-DKFZ/nnUNet_panorama` (`Dataset147_PANORAMA` weights: `CC-BY-NC-SA-4.0`; training cohort data: `CC-BY-NC-4.0`)**, **`Qwen2.5-VL-3B-Instruct` pretrained weights (`Qwen Research License`; repository code is `Apache-2.0`)**, **`wanglab/MedSAM2` pretrained weights** (model card restricts weights to research/educational use), and **`spinetools/SpineNet`** (`LICENCE.md` restricts **both code and pretrained weights** to non-commercial academic research) are hard-gated behind `--allow-noncommercial` plus worker `MEDCARE_ALLOW_NONCOMMERCIAL=1`. Commercial deployments must leave these non-commercial components disabled (relying on permissive `TotalSegmentator`, `MONAI DiNTS`, `PANTHER`, `Merlin`, and `RapidOCR`, or substituting an `Apache-2.0` checkpoint such as `Qwen2.5-VL-7B-Instruct`) or obtain separate commercial licenses from the upstream rightsholders.

| Model / Project | Upstream Source | SPDX License | Key Academic Reference |
|---|---|---|---|
| **1. `TotalSegmentator v2`** | https://github.com/wasserth/TotalSegmentator | Apache-2.0 | Wasserthal, J. et al. *TotalSegmentator: Robust Segmentation of 104 Anatomic Structures in CT Images.* **Radiology: Artificial Intelligence** 5(5), e230024 (2023); Akinci D'Antonoli, T. et al. *TotalSegmentator MRI.* **Radiology** (2024). |
| **2. `nnU-Net v2` Framework** | https://github.com/MIC-DKFZ/nnUNet | Apache-2.0 | Isensee, F. et al. *nnU-Net: a self-configuring method for deep learning-based biomedical image segmentation.* **Nature Methods** 18, 203–211 (2021); Isensee, F. et al. *nnU-Net Revisited: A Call for Rigorous Validation in 3D Medical Image Segmentation.* **MICCAI** (2024). |
| **3. `MIC-DKFZ/nnUNet_panorama`** | https://huggingface.co/MIC-DKFZ/nnUNet_panorama | **CC-BY-NC-SA-4.0** *(Weights; Data: CC-BY-NC-4.0)* | Alves, N. et al. *Artificial intelligence and radiologists in pancreatic cancer detection using standard of care CT scans (PANORAMA).* **The Lancet Oncology** 27(1), 116–124 (2026). |
| **4. `DKFZ PANTHER Task 1` (T1w CE MRI)** | https://zenodo.org/records/17212158 · https://panther.grand-challenge.org | **CC-BY-4.0** | Amiri, S. / MIC-DKFZ et al. *PANTHER Challenge: Pancreatic Tumor Segmentation on Diagnostic T1w Contrast-Enhanced MRI.* **Medical Image Analysis** (2026). |
| **5. `MONAI` & `DiNTS` Pancreas Bundle** | https://github.com/Project-MONAI/MONAI · https://github.com/Project-MONAI/model-zoo | Apache-2.0 | Cardoso, M. J. et al. *MONAI: An open-source framework for deep learning in healthcare.* arXiv:2211.02701; He, Y. et al. *DiNTS: Differentiable Neural Network Topology Search for 3D Medical Image Segmentation.* **CVPR** (2021). |
| **6. `Stanford Merlin` 3D CT Foundation VLM** | https://github.com/StanfordMIMI/Merlin | MIT | Blankemeier, L. et al. *Merlin: A Vision Language Foundation Model for 3D Computed Tomography.* **Nature** (2026). |
| **7. `TorchXRayVision`** | https://github.com/mlmed/torchxrayvision | Apache-2.0 | Cohen, J. P. et al. *TorchXRayVision: A library of chest X-ray datasets and models.* **MIDL** (2022). |
| **8. `Qwen2.5-VL-3B-Instruct`** | https://github.com/QwenLM/Qwen2.5-VL · https://huggingface.co/Qwen/Qwen2.5-VL-3B-Instruct | Apache-2.0 *(Code)* / **Qwen Research License** *(3B Weights: Non-Commercial)* | Bai, S. et al. *Qwen2.5-VL Technical Report.* arXiv:2502.13923 (2025). |
| **9. `RapidOCR` (ONNXRuntime)** | https://github.com/RapidAI/RapidOCR | Apache-2.0 | RapidAI Community (based on PaddleOCR PP-OCRv4 architecture, Apache-2.0). |

---

## 3. Clinical Calculators & Guideline References

Deterministic formulas in `src/medcare_engine/` (`clinical.py`, `periop.py`, `oncology_icu.py`, `radiomics.py`) implement published peer-reviewed equations:
- **CKD-EPI 2021 Race-Free Creatinine eGFR**: Inker, L. A. et al., *NEJM* 385, 1737–1749 (2021).
- **ALBI Score**: Johnson, P. J. et al., *Journal of Clinical Oncology* 33(6), 550–558 (2015).
- **MELD-Na**: Kim, W. R. et al., *NEJM* 359, 1018–1026 (2008).
- **Onodera Prognostic Nutritional Index (PNI)**: Onodera, T. et al., *Jpn J Surg* 14, 342–346 (1984).
- **ARISCAT Postoperative Pulmonary Risk**: Canet, J. et al., *Anesthesiology* 113, 1338–1350 (2010).
- **Lee Revised Cardiac Risk Index (RCRI)**: Lee, T. H. et al., *Circulation* 100, 1043–1049 (1999).
- **Caprini VTE Risk Score**: Caprini, J. A., *Disease-a-Month* 51, 70–78 (2005).
- **NRS-2002 & ESPEN Surgical Nutrition**: Kondrup, J. et al., *Clinical Nutrition* 22, 415–421 (2003); Weimann, A. et al., *Clinical Nutrition* 40, 4745–4761 (2021).
- **ISGPS Postoperative Pancreatic Fistula (POPF), PPH & DGE Definitions**: Bassi, C. et al., *Surgery* 161, 584–591 (2017); Wente, M. N. et al., *Surgery* 142, 20–28 & 761–768 (2007).
- **IBSI Radiomics Biomarker Standardization**: Zwanenburg, A. et al., *Radiology* 295(2), 328–338 (2020).
