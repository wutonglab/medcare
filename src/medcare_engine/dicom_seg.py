"""Standard Multi-Frame Binary DICOM Segmentation (`DICOM SEG`, SOPClassUID 1.2.840.10008.5.1.4.1.1.66.4)
exporter using MIT-licensed `highdicom` for seamless PACS / 3D Slicer / ITK-SNAP / OHIF interoperability."""
import contextlib, io, os, sys
from pathlib import Path
import numpy as np
import pydicom
import SimpleITK as sitk
from . import compute3d, evidence, viewer


def export_dicom_seg(
    token: str,
    series: str,
    structures: list[str],
    out_dcm_path: str | Path = "",
    overlay_task: str = "auto",
    series_description: str = "MedCare 3D Segmentation",
) -> dict:
    """Export one or more 3D NIfTI masks aligned to `series` as a standard multi-frame binary DICOM-SEG (.dcm) file."""
    import highdicom as hd
    from pydicom.sr.codedict import codes

    if not structures:
        raise ValueError("at least 1 structure name required for DICOM-SEG export")
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["order"] != "spatial" or len(g["rows"]) < 2:
        raise ValueError("verified spatial 3D DICOM series required for DICOM-SEG")

    root = Path(db["root"])
    ref_img, _ = compute3d.build_sitk_volume(db, g, 0, len(g["rows"]))
    dz_str = f"{float(ref_img.GetSpacing()[2]):.6f}"
    source_datasets = []
    for r in g["rows"]:
        ds = pydicom.dcmread(io.BytesIO(viewer.checked(root, r)), stop_before_pixels=True)
        for t2_tag in ("PatientName", "PatientID", "PatientBirthDate", "PatientSex", "StudyID", "StudyDate", "StudyTime", "AccessionNumber", "ReferringPhysicianName"):
            if not hasattr(ds, t2_tag):
                setattr(ds, t2_tag, "")
        if not getattr(ds, "SliceThickness", None):
            ds.SliceThickness = dz_str
        source_datasets.append(ds)

    seg_arrays = []
    seg_descriptions = []
    exported_info = []

    for idx, sname in enumerate(structures, 1):
        m_raw = compute3d._find_cached_mask(token, series, sname)
        if m_raw is None:
            raise ValueError(f"cached mask '{sname}' not found for series {series}")
        m_res = sitk.Resample(
            sitk.Cast(m_raw > 0, sitk.sitkUInt8), ref_img, sitk.Transform(),
            sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8,
        )
        arr_zyx = (sitk.GetArrayFromImage(m_res) > 0)
        vox_cnt = int(arr_zyx.sum())
        if vox_cnt == 0:
            continue
        seg_arrays.append(arr_zyx)

        is_lesion = any(k in sname.lower() for k in ("tumor", "lesion", "pdac", "halo", "core", "nodule"))
        prop_cat = codes.SCT.MorphologicallyAbnormalStructure if is_lesion else codes.SCT.AnatomicalStructure
        prop_type = codes.SCT.Mass if is_lesion else codes.SCT.Organ

        desc = hd.seg.SegmentDescription(
            segment_number=len(seg_descriptions) + 1,
            segment_label=sname[:64],
            segmented_property_category=prop_cat,
            segmented_property_type=prop_type,
            algorithm_type=hd.seg.SegmentAlgorithmTypeValues.AUTOMATIC,
            algorithm_identification=hd.AlgorithmIdentificationSequence(
                name="MedCare-3D-Engine",
                version="v9.0",
                family=codes.DCM.ArtificialIntelligence,
            ),
        )
        seg_descriptions.append(desc)
        sp = ref_img.GetSpacing()
        exported_info.append(dict(
            segment_number=len(seg_descriptions),
            structure=sname,
            voxels=vox_cnt,
            volume_ml=round(vox_cnt * float(sp[0] * sp[1] * sp[2]) / 1000.0, 2),
        ))

    if not seg_arrays:
        raise ValueError("0 non-empty masks matched requested structures")

    # Trim to active non-empty Z-slab so large 500-slice scans produce compact, fast DICOM-SEG objects
    mask_stack_full = np.stack(seg_arrays, axis=-1).astype(bool)
    active_z = np.where(mask_stack_full.any(axis=(1, 2, 3)))[0]
    z0, z1 = int(active_z.min()), int(active_z.max()) + 1
    source_sub = source_datasets[z0:z1]
    mask_stack = mask_stack_full[z0:z1]

    with contextlib.redirect_stdout(sys.stderr):
        seg_ds = hd.seg.Segmentation(
            source_images=source_sub,
            pixel_array=mask_stack,
            segmentation_type=hd.seg.SegmentationTypeValues.BINARY,
            segment_descriptions=seg_descriptions,
            series_instance_uid=hd.UID(),
            series_number=950,
            sop_instance_uid=hd.UID(),
            instance_number=1,
            manufacturer="MedCare Open-Source Engine",
            manufacturer_model_name="MedCare-DICOM-SEG-v9",
            software_versions="9.0",
            device_serial_number="LOCAL-ZERO-PHI",
            series_description=series_description[:64],
        )

    if out_dcm_path:
        out_p = Path(out_dcm_path).resolve()
    else:
        sdir = viewer.home() / "dicom_seg"
        sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        out_p = sdir / f"{series[:16]}_seg.dcm"
    out_p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seg_ds.save_as(str(out_p))
    os.chmod(out_p, 0o600)

    return dict(
        token=token,
        referenced_series=series,
        dicom_seg_path=str(out_p),
        file_bytes=out_p.stat().st_size,
        sop_class_uid=str(seg_ds.SOPClassUID),
        segments_count=len(exported_info),
        segments=exported_info,
        warning="Standard DICOM-SEG object for PACS/OHIF/3D-Slicer overlay; not cleared for autonomous clinical diagnosis.",
    )
