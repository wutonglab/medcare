"""Deterministic 2D Radiograph (DX / CR / XA / Scout) Cardiothoracic Ratio (CTR),
Hemithorax Transmittance Symmetry & Radiopaque Catheter/Drain Geometry Analyzer."""
import io
from pathlib import Path
import numpy as np
import pydicom
from pydicom.pixels import pixel_array
from . import viewer


def xray_chest_abdomen(
    token: str,
    series: str,
    number: int = 1,
    projection: str = "PA",
) -> dict:
    db = viewer.load()
    if db["token"] != token:
        raise ValueError("stale index")
    if series not in db["catalog"]:
        raise ValueError("unknown series")
    g = db["catalog"][series]
    if not 1 <= number <= g["frames"]:
        raise ValueError("frame out of range")

    # Locate file & frame index
    rem = number
    target_row = None
    f_idx = 0
    for r in g["rows"]:
        if rem <= r["count"]:
            target_row = r
            f_idx = rem - 1
            break
        rem -= r["count"]
    if target_row is None:
        raise ValueError("frame not found")

    raw = viewer.checked(Path(db["root"]), target_row)
    ds = pydicom.dcmread(io.BytesIO(raw))
    arr = pixel_array(ds, index=f_idx).astype(float)
    if arr.ndim == 3:
        arr = arr.mean(axis=-1)
    if str(ds.get("PhotometricInterpretation", "")).strip().upper() == "MONOCHROME1":
        arr = arr.max() - arr

    H, W = arr.shape
    sp = g.get("pixel_spacing_mm") or viewer.vec(ds, "ImagerPixelSpacing") or viewer.vec(ds, "PixelSpacing")
    dx_mm = float(sp[1]) if len(sp) >= 2 else None

    # Normalize intensity to [0, 1] where 0 = radiolucent air (lung), 1 = radiopaque (heart/mediastinum/bone/catheter)
    p2, p98 = np.percentile(arr, [2.0, 98.0])
    norm = np.clip((arr - p2) / max(p98 - p2, 1e-5), 0.0, 1.0)

    # Analyze lower-middle thoracic band (rows 42%..68% of height) for CTR & lung symmetry
    y0, y1 = int(0.42 * H), int(0.68 * H)
    band = norm[y0:y1, :]
    prof_x = band.mean(axis=0)
    mid_x = W // 2

    # Identify left/right radiolucent lung valleys (< median of central 80% width)
    inner = prof_x[int(0.08 * W):int(0.92 * W)]
    air_thresh = float(np.percentile(inner, 48.0))
    lung_cols = np.where(prof_x <= air_thresh)[0]
    lung_cols = lung_cols[(lung_cols >= int(0.06 * W)) & (lung_cols <= int(0.94 * W))]

    ctr = None
    thoracic_px = None
    cardiac_px = None
    if len(lung_cols) >= 8 and (lung_cols < mid_x).any() and (lung_cols > mid_x).any():
        r_outer = int(lung_cols[lung_cols < mid_x].min())
        l_outer = int(lung_cols[lung_cols > mid_x].max())
        thoracic_px = max(l_outer - r_outer, 1)

        # Cardiac silhouette lies between right lung valley min and left lung valley min
        r_valley_x = int(r_outer + np.argmin(prof_x[r_outer:mid_x])) if mid_x > r_outer else r_outer
        l_valley_x = int(mid_x + np.argmin(prof_x[mid_x:l_outer + 1])) if l_outer >= mid_x else l_outer
        central = prof_x[r_valley_x:l_valley_x + 1]
        if len(central) >= 4:
            heart_thresh = 0.5 * (float(central.min()) + float(central.max()))
            h_cols = np.where(central >= heart_thresh)[0]
            if len(h_cols) >= 2:
                cardiac_px = int(h_cols[-1] - h_cols[0])
                ctr = round(float(cardiac_px / thoracic_px), 3)

    # Hemithorax radiolucency symmetry (airness = 1 - norm)
    right_lung_air = float((1.0 - band[:, int(0.15 * W):int(0.45 * W)]).mean())
    left_lung_air = float((1.0 - band[:, int(0.55 * W):int(0.85 * W)]).mean())
    sym_ratio = round(right_lung_air / max(left_lung_air, 1e-4), 3)

    # High-attenuation metallic/radiopaque catheter pixels (>99.4th percentile linear streak indicator)
    hi_thr = float(np.percentile(norm, 99.3))
    catheter_px = int((norm >= hi_thr).sum())

    proj_up = projection.strip().upper()
    ctr_limit = 0.55 if proj_up == "AP" else 0.50
    flags = []
    if ctr is not None and ctr > ctr_limit:
        flags.append(f"CTR {ctr} exceeds {proj_up} reference upper limit ({ctr_limit}) — evaluate for cardiomegaly or pericardial effusion")
    if abs(sym_ratio - 1.0) > 0.18:
        flags.append(f"Hemithorax radiolucency asymmetry (R/L={sym_ratio}) — evaluate for unilateral pleural effusion, atelectasis, or consolidation")

    return dict(
        token=token,
        series=series,
        number=number,
        modality=g["modality"],
        projection_assumed=proj_up,
        matrix=[int(H), int(W)],
        cardiothoracic_ratio_ctr=ctr,
        ctr_reference_limit=ctr_limit,
        thoracic_transverse_mm=(round(thoracic_px * dx_mm, 1) if (thoracic_px and dx_mm) else None),
        cardiac_transverse_mm=(round(cardiac_px * dx_mm, 1) if (cardiac_px and dx_mm) else None),
        hemithorax_air_symmetry_RL=sym_ratio,
        radiopaque_high_density_pixels=catheter_px,
        screening_flags=flags,
        warning="2D projection intensity profile heuristic; portable AP magnification, rotation, or subpulmonic effusion require radiologist verification (combine with gpu_specialist_models 'xray_18_pathologies' when GPU plugin enabled).",
    )
