"""Pluggable GPU Accelerator Extension for MedCare (`plugins/gpu`)."""
from . import client

PLUGIN_TOOLS = frozenset({
    "gpu_status", "gpu_segment_organs", "gpu_ocr_inbox_image",
    "gpu_specialist_models", "gpu_merlin_3d_findings", "gpu_vlm_dual_intake",
})


def register_tools(mcp, plugin_cfg: dict | None = None) -> None:
    cfg = dict(plugin_cfg or {})

    @mcp.tool(structured_output=False)
    def gpu_status() -> dict:
        """[GPU Plugin] Check local CUDA or remote NVIDIA DGX Spark stateless GPU worker readiness, memory, and installed models."""
        return client.status(cfg)

    @mcp.tool(structured_output=False)
    def gpu_segment_organs(
        token: str,
        series: str,
        task: str = "total",
        roi_subset: list[str] | None = None,
        fast: bool = False,
        query_point: list[float] | None = None,
    ) -> dict:
        """[GPU Plugin] 3D TotalSegmentator deep-learning segmentation (open Apache-2.0 tasks: total 117 CT organs, total_mr 50 MR organs, liver_segments Couinaud FLR%, liver_vessels, lung_nodules, lung_vessels, pleural_pericard_effusion, vertebrae_body, vertebrae_mr, teeth, craniofacial_structures; tissue_types requires upstream TotalSegmentator license) with optional 3D distance to query_point=[slice,x,y]."""
        return client.segment_organs(
            token, series, task=task, roi_subset=roi_subset,
            fast=fast, query_point=query_point, plugin_cfg=cfg,
        )

    @mcp.tool(structured_output=False)
    def gpu_ocr_inbox_image(relpath: str) -> dict:
        """[GPU Plugin] Row-aligned OCR & structured candidate lab extraction for <patient_dir>/inbox/<relpath> via stateless GPU worker."""
        return client.ocr_inbox_image(relpath, plugin_cfg=cfg)

    @mcp.tool(structured_output=False)
    def gpu_specialist_models(
        token: str,
        series: str,
        model_type: str = "nnunet_panorama",
        number: int = 1,
        bbox: list[int] | None = None,
    ) -> dict:
        """[GPU Plugin] Run specialist open-source models: 'nnunet_panorama' (Lancet Oncology 2026 CT 6-class PDAC+ducts+vessels), 'nnunet_panther_mr' (MedIA 2026 PANTHER Task 1 winning team's single-fold T1w CE MRI pancreatic tumor+parenchyma checkpoint, CC-BY-4.0), 'monai_pancreas_tumor' (Apache-2.0 DiNTS), 'xray_18_pathologies' (TorchXRayVision), or 'box_guided_2d'."""
        return client.run_specialist_model(
            token, series, model_type=model_type, number=number, bbox=bbox, plugin_cfg=cfg,
        )

    @mcp.tool(structured_output=False)
    def gpu_merlin_3d_findings(
        token: str,
        series: str,
        custom_findings: list[str] | None = None,
    ) -> dict:
        """[GPU Plugin] Stanford Merlin (Nature 2026, MIT License) 3D Abdominal CT Vision-Language Foundation Model whole-volume zero-shot second-reader screening across 20+ abdominal/thoracoabdominal findings."""
        return client.merlin_3d_findings(token, series, custom_findings=custom_findings, plugin_cfg=cfg)

    @mcp.tool(structured_output=False)
    def gpu_vlm_dual_intake(relpath: str) -> dict:
        """[GPU Plugin] Offline Dual-Channel Medical Document Consensus Reader: combines RapidOCR bounding-box table extraction (Channel A) + local Qwen2.5-VL-3B-Instruct multimodal VLM (Channel B, Apache-2.0) in /dev/shm and flags any single-digit discrepancy."""
        return client.vlm_dual_intake(relpath, plugin_cfg=cfg)
