"""Multi-Phase 3D Registration-Linked Enhancement Kinetics (Time-Intensity Curve / TIC)
and IBSI-Aligned 3D Morphological, First-Order & GLCM Texture Radiomics."""
import math
import numpy as np
import SimpleITK as sitk
from . import compute3d, evidence


def _compute_3d_radiomics(vol_img: sitk.Image, mask_img: sitk.Image) -> dict:
    v_arr = sitk.GetArrayFromImage(vol_img).astype(np.float64)
    m_arr = sitk.GetArrayFromImage(mask_img) > 0
    cnt = int(m_arr.sum())
    if cnt < 4:
        raise ValueError("lesion mask requires >=4 voxels for 3D radiomics")

    sp = vol_img.GetSpacing()
    vox_vol_mm3 = float(sp[0] * sp[1] * sp[2])
    vol_mm3 = cnt * vox_vol_mm3
    vol_ml = vol_mm3 / 1000.0

    lsf = sitk.LabelShapeStatisticsImageFilter()
    lsf.ComputeFeretDiameterOn()
    lsf.Execute(sitk.Cast(mask_img > 0, sitk.sitkUInt8))
    perim_mm2 = float(lsf.GetPerimeter(1))
    feret_mm = float(lsf.GetFeretDiameter(1))
    elong = float(lsf.GetElongation(1))
    sphericity = float((math.pi ** (1.0 / 3.0)) * ((6.0 * vol_mm3) ** (2.0 / 3.0)) / max(perim_mm2, 1e-6))
    sphericity = min(max(sphericity, 0.0), 1.0)

    vals = v_arr[m_arr]
    mean_v = float(vals.mean())
    std_v = float(vals.std())
    p10, p25, p50, p75, p90 = [float(x) for x in np.percentile(vals, [10, 25, 50, 75, 90])]
    zc = vals - mean_v
    skew = float((zc ** 3).mean() / max(std_v ** 3, 1e-8)) if std_v > 1e-5 else 0.0
    kurt = float((zc ** 4).mean() / max(std_v ** 4, 1e-8)) if std_v > 1e-5 else 0.0

    # First-order Shannon entropy & uniformity (16-bin histogram)
    vmin, vmax = float(vals.min()), float(vals.max())
    if vmax - vmin < 1e-5:
        ent_1d, unif_1d = 0.0, 1.0
        glcm_ent, glcm_idm, glcm_con = 0.0, 1.0, 0.0
    else:
        hist, _ = np.histogram(vals, bins=16, range=(vmin, vmax))
        p_hist = hist.astype(np.float64) / max(cnt, 1)
        p_nz = p_hist[p_hist > 0]
        ent_1d = float(-(p_nz * np.log2(p_nz)).sum())
        unif_1d = float((p_nz ** 2).sum())

        # 3D 3-axis symmetric Gray-Level Co-occurrence Matrix (16 gray levels)
        q_vol = np.clip(np.floor((v_arr - vmin) / (vmax - vmin + 1e-6) * 16.0), 0, 15).astype(np.int32)
        glcm = np.zeros((16, 16), dtype=np.float64)
        for sl_a, sl_b in [
            ((slice(None), slice(None), slice(0, -1)), (slice(None), slice(None), slice(1, None))),
            ((slice(None), slice(0, -1), slice(None)), (slice(None), slice(1, None), slice(None))),
            ((slice(0, -1), slice(None), slice(None)), (slice(1, None), slice(None), slice(None))),
        ]:
            valid = m_arr[sl_a] & m_arr[sl_b]
            if valid.any():
                qa, qb = q_vol[sl_a][valid], q_vol[sl_b][valid]
                np.add.at(glcm, (qa, qb), 1.0)
                np.add.at(glcm, (qb, qa), 1.0)
        tot_pairs = float(glcm.sum())
        if tot_pairs > 0:
            P = glcm / tot_pairs
            ii, jj = np.meshgrid(np.arange(16), np.arange(16), indexing="ij")
            pnz = P[P > 0]
            glcm_ent = float(-(pnz * np.log2(pnz)).sum())
            glcm_idm = float((P / (1.0 + (ii - jj) ** 2)).sum())
            glcm_con = float((P * ((ii - jj) ** 2)).sum())
        else:
            glcm_ent, glcm_idm, glcm_con = ent_1d, unif_1d, 0.0

    return dict(
        shape_3d=dict(
            voxels=cnt,
            volume_ml=round(vol_ml, 3),
            surface_area_mm2=round(perim_mm2, 1),
            surface_to_volume_ratio_mm_inv=round(perim_mm2 / max(vol_mm3, 1e-6), 4),
            sphericity=round(sphericity, 4),
            feret_max_diameter_mm=round(feret_mm, 2),
            elongation=round(elong, 3),
        ),
        first_order_intensity=dict(
            mean=round(mean_v, 2),
            median=round(p50, 2),
            std=round(std_v, 2),
            p10=round(p10, 2),
            p90=round(p90, 2),
            iqr_p75_p25=round(p75 - p25, 2),
            skewness=round(skew, 3),
            kurtosis=round(kurt, 3),
            shannon_entropy_bits=round(ent_1d, 4),
            uniformity=round(unif_1d, 4),
        ),
        glcm_3d_texture=dict(
            gray_levels=16,
            joint_entropy_bits=round(glcm_ent, 4),
            homogeneity_idm=round(glcm_idm, 4),
            contrast=round(glcm_con, 4),
        ),
    )


def enhancement_and_radiomics_3d(
    token: str,
    reference_series: str,
    target_point: list[float],
    lesion_mask: str = "",
    sphere_radius_mm: float = 6.0,
    parenchyma_point: list[float] | None = None,
    phases: list[dict] | None = None,
    registration_mode: str = "rigid",
) -> dict:
    """Compute IBSI-aligned 3D shape/texture radiomics AND 3D registration-compensated multi-phase Time-Intensity Curve (TIC)."""
    db = evidence.index(token)
    g_ref = db["catalog"][reference_series]
    ref_img, is_hu = compute3d.build_sitk_volume(db, g_ref, 0, len(g_ref["rows"]))
    p_lps = compute3d._point_to_lps(g_ref, target_point)

    if lesion_mask:
        m_raw = compute3d._find_cached_mask(token, reference_series, lesion_mask)
        if m_raw is None:
            raise ValueError(f"cached lesion_mask '{lesion_mask}' not found")
        m_img = sitk.Resample(
            sitk.Cast(m_raw > 0, sitk.sitkUInt8), ref_img, sitk.Transform(),
            sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8,
        )
    else:
        # Build 3D physical sphere ROI around target_point
        sz = ref_img.GetSize()
        sp = ref_img.GetSpacing()
        cidx = ref_img.TransformPhysicalPointToContinuousIndex(p_lps.tolist())
        zz, yy, xx = np.ogrid[:sz[2], :sz[1], :sz[0]]
        d2 = ((xx - cidx[0]) * sp[0]) ** 2 + ((yy - cidx[1]) * sp[1]) ** 2 + ((zz - cidx[2]) * sp[2]) ** 2
        sph = (d2 <= float(sphere_radius_mm) ** 2).astype(np.uint8)
        m_img = sitk.GetImageFromArray(sph)
        m_img.CopyInformation(ref_img)

    rad_stats = _compute_3d_radiomics(ref_img, m_img)

    # Multi-phase Time-Intensity Curve (with automatic 3D respiratory registration across phases)
    phase_list = phases or [{"name": "reference", "series": reference_series}]
    tic_curve = []
    par_lps = compute3d._point_to_lps(g_ref, parenchyma_point) if parenchyma_point else None

    for ph in phase_list:
        ph_name = str(ph.get("name") or ph.get("series"))
        ph_sid = str(ph.get("series") or reference_series)
        g_ph = db["catalog"][ph_sid]
        ph_img, _ = compute3d.build_sitk_volume(db, g_ph, 0, len(g_ph["rows"]))

        shift_mm = [0.0, 0.0, 0.0]
        if ph_sid != reference_series:
            try:
                reg = compute3d.register_3d(
                    token, reference_series, ph_sid,
                    number=int(round(target_point[0])), x=float(target_point[1]), y=float(target_point[2]),
                    mode=registration_mode, roi_mm=70.0,
                )
                shift_mm = reg["respiratory_or_motion_shift"]["delta_lps_mm"]
            except Exception:
                shift_mm = [0.0, 0.0, 0.0]

        # Sample spherical 3D ROI at motion-corrected LPS coordinate in ph_img
        p_ph = p_lps + np.array(shift_mm, dtype=float)
        c_ph = ph_img.TransformPhysicalPointToContinuousIndex(p_ph.tolist())
        sp_p = ph_img.GetSpacing()
        sz_p = ph_img.GetSize()
        r_eff = max(float(sphere_radius_mm), 3.0)
        x0, x1 = max(0, int(c_ph[0] - r_eff / sp_p[0] - 1)), min(sz_p[0], int(c_ph[0] + r_eff / sp_p[0] + 2))
        y0, y1 = max(0, int(c_ph[1] - r_eff / sp_p[1] - 1)), min(sz_p[1], int(c_ph[1] + r_eff / sp_p[1] + 2))
        z0, z1 = max(0, int(c_ph[2] - r_eff / sp_p[2] - 1)), min(sz_p[2], int(c_ph[2] + r_eff / sp_p[2] + 2))
        full_arr_p = sitk.GetArrayFromImage(ph_img)
        arr_p = full_arr_p[z0:z1, y0:y1, x0:x1]
        zz, yy, xx = np.ogrid[z0:z1, y0:y1, x0:x1]
        sub_m = (((xx - c_ph[0]) * sp_p[0]) ** 2 + ((yy - c_ph[1]) * sp_p[1]) ** 2 + ((zz - c_ph[2]) * sp_p[2]) ** 2) <= r_eff ** 2
        if not sub_m.any():
            continue
        l_vals = arr_p[sub_m]

        par_mean = None
        if par_lps is not None:
            pp_ph = par_lps + np.array(shift_mm, dtype=float)
            cp = ph_img.TransformPhysicalPointToContinuousIndex(pp_ph.tolist())
            px, py, pz = int(round(cp[0])), int(round(cp[1])), int(round(cp[2]))
            if 1 <= px < sz_p[0] - 1 and 1 <= py < sz_p[1] - 1 and 0 <= pz < sz_p[2]:
                par_patch = full_arr_p[pz, py - 1:py + 2, px - 1:px + 2]
                par_mean = round(float(par_patch.mean()), 2)

        l_mean = round(float(l_vals.mean()), 2)
        tic_curve.append(dict(
            phase=ph_name,
            series=ph_sid,
            registration_shift_lps_mm=shift_mm,
            lesion_mean=l_mean,
            lesion_median=round(float(np.median(l_vals)), 2),
            lesion_p10_p90=[round(float(np.percentile(l_vals, 10)), 1), round(float(np.percentile(l_vals, 90)), 1)],
            reference_parenchyma_mean=par_mean,
            lesion_to_parenchyma_ratio=(round(l_mean / par_mean, 3) if (par_mean and par_mean > 1.0) else None),
        ))

    # Kinetic pattern classification
    kinetic_pattern = "single_phase_only"
    if len(tic_curve) >= 2:
        means = [pt["lesion_mean"] for pt in tic_curve]
        amp = max(means) - min(means)
        if amp < 10.0 and is_hu:
            kinetic_pattern = "minimal_or_non_enhancing (<10 HU delta — evaluate for cyst/necrosis/fluid)"
        elif means[-1] >= means[-2] - 4.0 and means[-1] > means[0] + 12.0:
            kinetic_pattern = "progressive_delayed_retention (gradual contrast retention — characteristic of desmoplastic/fibrotic stroma such as PDAC, cholangiocarcinoma, or focal fibrosis)"
        elif len(means) >= 3 and means[1] == max(means) and (means[1] - means[-1]) >= 15.0:
            kinetic_pattern = "arterial_wash_in_and_washout (hypervascular peak with venous/delayed washout — evaluate for PanNET/HCC/hypervascular lesion)"
        else:
            kinetic_pattern = "intermediate_plateau_enhancement"

    return dict(
        token=token,
        reference_series=reference_series,
        unit="HU" if is_hu else "modality_lut_signal",
        radiomics_3d=rad_stats,
        multi_phase_tic=tic_curve,
        kinetic_pattern_classification=kinetic_pattern,
        warning="3D IBSI radiomics & registration-linked multi-phase enhancement curve are quantitative imaging biomarkers, not standalone histological diagnosis.",
    )
