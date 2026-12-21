"""Pure CPU Virtual-Machine 3D medical imaging compute engine (SimpleITK C++).

Zero GPU or CUDA dependencies: runs natively on any standard Linux/macOS CPU VM.
Provides 3D Mattes-MI rigid/deformable registration, 3D connected-seed segmentation with
exact Maurer Euclidean vessel-tumor surface clearance, and CT L3 body composition analysis.
"""
import math, re
from pathlib import Path
import numpy as np
import SimpleITK as sitk
from PIL import Image
from . import evidence, viewer

_MASK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ANATOMY_PALETTE = {
    "aorta": (239, 68, 68),
    "superior_mesenteric_artery": (249, 115, 22),
    "celiac_trunk": (251, 146, 60),
    "portal_vein_and_splenic_vein": (56, 189, 248),
    "inferior_vena_cava": (37, 99, 235),
    "liver_vessels": (14, 165, 233),
    "pancreas": (250, 204, 21),
    "duodenum": (192, 132, 252),
    "stomach": (167, 139, 250),
    "gallbladder": (52, 211, 153),
    "common_bile_duct": (16, 185, 129),
    "liver": (34, 197, 94),
    "spleen": (236, 72, 153),
    "kidney_right": (45, 212, 191),
    "kidney_left": (94, 234, 212),
    "liver_tumor": (244, 63, 94),
    "primary_lesion": (244, 63, 94),
    "primary_tumor": (244, 63, 94),
    "lesion": (244, 63, 94),
}
_FALLBACK_COLORS = (
    (56, 189, 248), (250, 204, 21), (52, 211, 153), (244, 63, 94),
    (192, 132, 252), (251, 146, 60), (45, 212, 191), (163, 230, 53),
    (96, 165, 250), (248, 113, 113), (232, 121, 249), (253, 224, 71),
)


def _color_for_structure(name: str, idx: int) -> tuple[int, int, int]:
    low = name.lower()
    if low in _ANATOMY_PALETTE:
        return _ANATOMY_PALETTE[low]
    if any(k in low for k in ("tumor", "lesion", "mass", "nodule")):
        return (244, 63, 94)
    if "artery" in low or "aorta" in low:
        return (239, 68, 68)
    if "vein" in low or "vena" in low or "vessel" in low:
        return (56, 189, 248)
    return _FALLBACK_COLORS[idx % len(_FALLBACK_COLORS)]


def slice_lps_grid(g: dict, row: dict) -> np.ndarray | None:
    try:
        o, a_vec, b_vec = evidence.geometry(g, row)
    except ValueError:
        return None
    rows_px, cols_px = row["size"]
    ys = np.arange(rows_px, dtype=np.float32)
    xs = np.arange(cols_px, dtype=np.float32)
    return o + ys[:, None, None] * b_vec + xs[None, :, None] * a_vec


def _discover_mask_files(token: str, src_series: str, overlay_task: str) -> list[tuple[str, str, Path]]:
    h = viewer.home()
    search_dirs: list[tuple[str, Path]] = [
        ("custom", h / "masks" / token / f"{src_series}_custom"),
    ]
    tseg_root = h / "totalseg" / token
    if overlay_task and overlay_task != "auto":
        if not _MASK_NAME_RE.match(overlay_task):
            raise ValueError("invalid overlay_task")
        search_dirs.append((overlay_task, tseg_root / f"{src_series}_{overlay_task}"))
        search_dirs.append((f"{overlay_task}_fast", tseg_root / f"{src_series}_{overlay_task}_fast"))
    else:
        for t in ("panther_mr", "panorama_resenc", "monai_pancreas", "total", "total_mr", "liver_vessels", "liver_segments", "liver_segments_mr", "lung_nodules", "tissue_types", "tissue_types_mr"):
            search_dirs.append((t, tseg_root / f"{src_series}_{t}"))
            search_dirs.append((f"{t}_fast", tseg_root / f"{src_series}_{t}_fast"))
    search_dirs.append(("saved", h / "saved_masks" / token))
    seen: set[str] = set()
    found: list[tuple[str, str, Path]] = []
    for task_label, d in search_dirs:
        if not d.is_dir():
            continue
        for mp in sorted(d.glob("*.nii.gz")):
            if mp.is_file() and not mp.is_symlink():
                sname = mp.name[:-7]
                if sname not in seen and _MASK_NAME_RE.match(sname):
                    seen.add(sname)
                    found.append((sname, task_label, mp))
    return found


def render_mask_overlays(
    base_im: Image.Image,
    P_lps: np.ndarray | None,
    token: str,
    series: str,
    overlay_masks: list[str] | None,
    overlay_task: str = "auto",
    overlay_alpha: float = 0.22,
    overlay_series: str = "",
) -> tuple[Image.Image, list[dict]]:
    if not overlay_masks:
        return base_im, []
    if P_lps is None:
        raise ValueError("3D calibrated CT/MR spatial geometry required for mask overlay")
    if not 0.0 <= overlay_alpha <= 0.85:
        raise ValueError("overlay_alpha must be between 0.0 and 0.85")
    req = [str(m).strip() for m in overlay_masks if str(m).strip()]
    if not req or any(not _MASK_NAME_RE.match(m) for m in req):
        raise ValueError("invalid overlay_masks names")
    src_ser = (overlay_series or series).strip()
    if not _MASK_NAME_RE.match(src_ser):
        raise ValueError("invalid overlay_series")

    candidates = _discover_mask_files(token, src_ser, overlay_task)
    if not candidates:
        raise ValueError(f"no cached 3D masks found for series {src_ser} (run segment_3d with save_as or gpu_segment_organs first)")
    want_all = ("all" in req)
    if not want_all:
        req_set = set(req)
        candidates = [c for c in candidates if c[0] in req_set]
        order_idx = {name: i for i, name in enumerate(req)}
        candidates.sort(key=lambda c: order_idx.get(c[0], 999))

    rgb = np.asarray(base_im.convert("RGB"), dtype=np.float32).copy()
    h_px, w_px = rgb.shape[:2]
    if P_lps.shape[:2] != (h_px, w_px):
        raise ValueError("LPS coordinate grid mismatch with rendered image dimensions")

    projected: list[tuple[str, str, np.ndarray]] = []
    for sname, task_lbl, mp in candidates:
        m_img = sitk.ReadImage(str(mp))
        m_arr = sitk.GetArrayViewFromImage(m_img) > 0
        if not m_arr.any():
            continue
        origin_m = np.array(m_img.GetOrigin(), dtype=np.float64)
        spacing_m = np.array(m_img.GetSpacing(), dtype=np.float64)
        dir_m = np.array(m_img.GetDirection(), dtype=np.float64).reshape(3, 3)
        ijk = np.rint((P_lps - origin_m) @ (dir_m / spacing_m[None, :])).astype(np.int32)
        nz, ny, nx = m_arr.shape
        ix, iy, iz = ijk[..., 0], ijk[..., 1], ijk[..., 2]
        valid = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny) & (iz >= 0) & (iz < nz)
        if not valid.any():
            continue
        m2d = np.zeros((h_px, w_px), dtype=bool)
        m2d[valid] = m_arr[iz[valid], iy[valid], ix[valid]]
        if int(m2d.sum()) > 0:
            projected.append((sname, task_lbl, m2d))

    if want_all:
        projected.sort(key=lambda x: int(x[2].sum()), reverse=True)
        projected = projected[:12]

    rendered = []
    for idx, (sname, task_lbl, m2d) in enumerate(projected):
        col = np.array(_color_for_structure(sname, idx), dtype=np.float32)
        up = np.pad(m2d[1:, :], ((0, 1), (0, 0)), constant_values=False)
        dn = np.pad(m2d[:-1, :], ((1, 0), (0, 0)), constant_values=False)
        lf = np.pad(m2d[:, 1:], ((0, 0), (0, 1)), constant_values=False)
        rt = np.pad(m2d[:, :-1], ((0, 0), (1, 0)), constant_values=False)
        edge1 = m2d & ~(up & dn & lf & rt)
        e_up = np.pad(edge1[1:, :], ((0, 1), (0, 0)), constant_values=False)
        e_dn = np.pad(edge1[:-1, :], ((1, 0), (0, 0)), constant_values=False)
        e_lf = np.pad(edge1[:, 1:], ((0, 0), (0, 1)), constant_values=False)
        e_rt = np.pad(edge1[:, :-1], ((0, 0), (1, 0)), constant_values=False)
        contour = m2d & (edge1 | e_up | e_dn | e_lf | e_rt)
        fill_only = m2d & ~contour
        if overlay_alpha > 0 and fill_only.any():
            rgb[fill_only] = rgb[fill_only] * (1.0 - overlay_alpha) + col * overlay_alpha
        if contour.any():
            rgb[contour] = rgb[contour] * 0.08 + col * 0.92
        rendered.append(dict(
            structure=sname,
            source_task=task_lbl,
            source_series=src_ser,
            rgb=[int(c) for c in col],
            pixels_on_plane=int(m2d.sum()),
            contour_pixels=int(contour.sum()),
        ))

    out_im = Image.fromarray(np.clip(np.rint(rgb), 0, 255).astype(np.uint8), mode="RGB")
    return out_im, rendered


def build_sitk_volume(db: dict, g: dict, s0: int = 0, s1: int | None = None) -> tuple[sitk.Image, bool]:
    rows = g["rows"]
    s1 = len(rows) if s1 is None else min(len(rows), s1)
    if s0 < 0 or s1 - s0 < 1 or any(r["count"] != 1 for r in rows[s0:s1]):
        raise ValueError("valid single-frame slice range required")
    first = rows[s0]
    o0, a_vec, b_vec = evidence.geometry(g, first)
    dy, dx = first["spacing"]
    u = a_vec / dx
    v = b_vec / dy
    cross = np.cross(u, v)
    cross = cross / np.linalg.norm(cross)
    if s1 - s0 >= 2:
        o_last, _, _ = evidence.geometry(g, rows[s1 - 1])
        c_vec = (o_last - o0) / (s1 - s0 - 1)
        dz = float(np.linalg.norm(c_vec))
        sign = 1.0 if float(np.dot(cross, c_vec)) >= 0 else -1.0
        w_ortho = cross * sign
    else:
        dz = float(g.get("dz_mm") or g.get("slice_thickness_mm") or 1.0)
        w_ortho = cross

    rows_px, cols_px = first["size"]
    vol = np.empty((s1 - s0, rows_px, cols_px), dtype=np.float32)
    is_hu = False
    root = Path(db["root"])
    for idx, r in enumerate(rows[s0:s1]):
        d_dcm, arr = viewer.modality_values(viewer.checked(root, r), 0)
        vol[idx] = arr
        if idx == 0:
            is_hu = (str(d_dcm.get("RescaleType") or "") == "HU" or
                     (g["modality"] == "CT" and "LOCALIZER" not in g.get("image_type", []) and
                      ("RescaleSlope" in d_dcm or d_dcm.get("PixelRepresentation") == 1)))

    img = sitk.GetImageFromArray(vol)
    img.SetOrigin(o0.tolist())
    img.SetSpacing([float(dx), float(dy), float(dz)])
    img.SetDirection(np.column_stack((u, v, w_ortho)).ravel().tolist())
    return img, is_hu


def _crop_around_lps(img: sitk.Image, center_lps: np.ndarray, roi_mm: float) -> sitk.Image:
    size = img.GetSize()
    spacing = np.array(img.GetSpacing(), dtype=float)
    c_idx = np.array(img.TransformPhysicalPointToContinuousIndex(center_lps.tolist()), dtype=float)
    half_vox = np.maximum(np.ceil((roi_mm / 2.0) / spacing).astype(int), [8, 8, 2])
    start = np.clip(np.floor(c_idx).astype(int) - half_vox, 0, np.array(size) - 1)
    end = np.clip(np.floor(c_idx).astype(int) + half_vox + 1, 1, np.array(size))
    crop_size = np.maximum(end - start, 1)
    for ax in range(3):
        if start[ax] + crop_size[ax] > size[ax]:
            crop_size[ax] = size[ax] - start[ax]
    return sitk.RegionOfInterest(img, [int(x) for x in crop_size], [int(x) for x in start])


def register_3d(token: str, fixed_series: str, moving_series: str, number: int, x: int, y: int, mode: str = "rigid", roi_mm: float = 70.0) -> dict:
    if mode not in ("rigid", "bspline") or not 20.0 <= roi_mm <= 300.0:
        raise ValueError("mode must be 'rigid' or 'bspline' and roi_mm 20-300")
    db = evidence.index(token)
    gf = db["catalog"][fixed_series]
    gm = db["catalog"][moving_series]
    if gf["order"] != "spatial" or gm["order"] != "spatial" or len(gf["rows"]) < 3 or len(gm["rows"]) < 3:
        raise ValueError("both fixed_series and moving_series must be verified 3D spatial stacks (>=3 slices)")
    if not (1 <= number <= len(gf["rows"])):
        raise ValueError("slice number out of range")

    rf = gf["rows"][number - 1]
    rows_px, cols_px = rf["size"]
    if not (0 <= x < cols_px and 0 <= y < rows_px):
        raise ValueError("x/y out of bounds")
    of, af, bf = evidence.geometry(gf, rf)
    P_fixed = of + af * x + bf * y

    dz_f = float(gf.get("dz_mm") or 2.0)
    half_z_f = max(4, int(math.ceil((roi_mm / 2.0) / max(dz_f, 0.5))))
    sf0 = max(0, number - 1 - half_z_f)
    sf1 = min(len(gf["rows"]), number + half_z_f)
    fixed_full, _ = build_sitk_volume(db, gf, sf0, sf1)

    best_m_idx = 0
    best_dist = 1e9
    for idx_m, rm in enumerate(gm["rows"]):
        om, am, bm = evidence.geometry(gm, rm)
        um, vm = am / rm["spacing"][1], bm / rm["spacing"][0]
        nm = np.cross(um, vm)
        d_mm = abs(float(np.dot(P_fixed - om, nm)))
        if d_mm < best_dist:
            best_dist = d_mm
            best_m_idx = idx_m
    dz_m = float(gm.get("dz_mm") or 2.0)
    half_z_m = max(4, int(math.ceil(((roi_mm + 30.0) / 2.0) / max(dz_m, 0.5))))
    sm0 = max(0, best_m_idx - half_z_m)
    sm1 = min(len(gm["rows"]), best_m_idx + half_z_m + 1)
    moving_sub_stack, _ = build_sitk_volume(db, gm, sm0, sm1)

    fixed_roi = _crop_around_lps(fixed_full, P_fixed, roi_mm)
    moving_roi = _crop_around_lps(moving_sub_stack, P_fixed, roi_mm + 24.0)
    if min(fixed_roi.GetSize()) < 4 or min(moving_roi.GetSize()) < 4:
        raise ValueError("insufficient 3D overlap between fixed and moving volumes around target point")

    naive_cidx = moving_sub_stack.TransformPhysicalPointToContinuousIndex(P_fixed.tolist())
    naive_slice = int(round(naive_cidx[2])) + sm0 + 1
    naive_xy = [int(round(naive_cidx[0])), int(round(naive_cidx[1]))]

    R = sitk.ImageRegistrationMethod()
    R.SetMetricAsMattesMutualInformation(numberOfHistogramBins=32)
    f_vox = int(np.prod(fixed_roi.GetSize()))
    if f_vox <= 250_000:
        R.SetMetricSamplingStrategy(R.NONE)
    else:
        R.SetMetricSamplingStrategy(R.RANDOM)
        R.SetMetricSamplingPercentage(0.25, seed=42)
    R.SetInterpolator(sitk.sitkLinear)

    same_for = bool(rf.get("reference") and rf.get("reference") == gm["rows"][0].get("reference"))
    if same_for:
        base_tx = sitk.VersorRigid3DTransform()
        base_tx.SetCenter(P_fixed.tolist())
    else:
        base_tx = sitk.CenteredTransformInitializer(
            fixed_roi, moving_roi, sitk.VersorRigid3DTransform(),
            sitk.CenteredTransformInitializerFilter.GEOMETRY,
        )

    metric_before = float(R.MetricEvaluate(fixed_roi, moving_roi))
    best_dz = 0.0
    best_seed_mi = metric_before
    base_trans = np.array(base_tx.GetTranslation(), dtype=float)
    for dz_cand in (-12.0, -8.0, -4.0, -2.0, 2.0, 4.0, 8.0, 12.0):
        cand_tx = sitk.VersorRigid3DTransform(base_tx)
        cand_tx.SetTranslation((base_trans + np.array([0.0, 0.0, dz_cand])).tolist())
        R.SetMovingInitialTransform(cand_tx)
        try:
            m_val = float(R.MetricEvaluate(fixed_roi, moving_roi))
            if m_val < best_seed_mi:
                best_seed_mi = m_val
                best_dz = dz_cand
        except Exception:
            continue
    R.SetMovingInitialTransform(sitk.Transform(3, sitk.sitkIdentity))
    init_tx = sitk.VersorRigid3DTransform(base_tx)
    init_tx.SetTranslation((base_trans + np.array([0.0, 0.0, best_dz])).tolist())

    R.SetInitialTransform(init_tx, inPlace=False)
    R.SetOptimizerAsRegularStepGradientDescent(
        learningRate=1.5, minStep=0.01, numberOfIterations=120,
        relaxationFactor=0.5, gradientMagnitudeTolerance=1e-5,
    )
    R.SetOptimizerScalesFromPhysicalShift()
    R.SetShrinkFactorsPerLevel(shrinkFactors=[2, 1])
    R.SetSmoothingSigmasPerLevel(smoothingSigmas=[1.0, 0.0])
    R.SmoothingSigmasAreSpecifiedInPhysicalUnitsOn()
    rigid_tx = R.Execute(fixed_roi, moving_roi)
    final_tx = rigid_tx
    metric_after = float(R.GetMetricValue())
    stop_desc = R.GetOptimizerStopConditionDescription()

    if mode == "bspline" and all(s >= 6 for s in fixed_roi.GetSize()):
        R_bs = sitk.ImageRegistrationMethod()
        R_bs.SetMetricAsMattesMutualInformation(numberOfHistogramBins=32)
        R_bs.SetMetricSamplingStrategy(R_bs.RANDOM)
        R_bs.SetMetricSamplingPercentage(0.25, seed=42)
        R_bs.SetInterpolator(sitk.sitkLinear)
        R_bs.SetMovingInitialTransform(rigid_tx)
        bs_tx = sitk.BSplineTransformInitializer(fixed_roi, [3, 3, 3], order=3)
        R_bs.SetInitialTransform(bs_tx, inPlace=True)
        R_bs.SetOptimizerAsGradientDescentLineSearch(
            learningRate=0.5, numberOfIterations=35,
            convergenceMinimumValue=1e-6, convergenceWindowSize=5,
        )
        R_bs.SetOptimizerScalesFromPhysicalShift()
        bs_out = R_bs.Execute(fixed_roi, moving_roi)
        bs_metric = float(R_bs.GetMetricValue())
        if bs_metric <= metric_after:
            comp = sitk.CompositeTransform(3)
            comp.AddTransform(rigid_tx)
            comp.AddTransform(bs_out)
            final_tx = comp
            metric_after = bs_metric
            stop_desc = R_bs.GetOptimizerStopConditionDescription()

    P_moving = np.array(final_tx.TransformPoint(P_fixed.tolist()), dtype=float)
    reg_cidx = moving_sub_stack.TransformPhysicalPointToContinuousIndex(P_moving.tolist())
    reg_slice_exact = float(reg_cidx[2]) + sm0 + 1.0
    reg_slice = int(np.clip(round(reg_slice_exact), 1, len(gm["rows"])))
    reg_xy = [int(round(reg_cidx[0])), int(round(reg_cidx[1]))]
    m_rows_px, m_cols_px = gm["rows"][reg_slice - 1]["size"]
    in_bounds = bool(0 <= reg_xy[0] < m_cols_px and 0 <= reg_xy[1] < m_rows_px)
    shift_lps = P_moving - P_fixed

    return dict(
        token=token,
        mode=mode,
        fixed=dict(series=fixed_series, modality=gf["modality"], number=number, xy=[x, y], patient_lps_mm=np.round(P_fixed, 2).tolist()),
        moving_unregistered=dict(series=moving_series, modality=gm["modality"], number=naive_slice, xy=naive_xy),
        moving_registered=dict(
            series=moving_series,
            modality=gm["modality"],
            number=reg_slice,
            number_exact=round(reg_slice_exact, 2),
            xy=reg_xy,
            xy_exact=[round(float(reg_cidx[0]), 2), round(float(reg_cidx[1]), 2)],
            patient_lps_mm=np.round(P_moving, 2).tolist(),
            source=gm["rows"][reg_slice - 1]["sha256"],
            in_bounds=in_bounds,
        ),
        respiratory_or_motion_shift=dict(
            delta_lps_mm=np.round(shift_lps, 2).tolist(),
            magnitude_mm=round(float(np.linalg.norm(shift_lps)), 2),
        ),
        quality=dict(
            mattes_mi_before=round(metric_before, 4),
            mattes_mi_after=round(metric_after, 4),
            mi_improved=bool(metric_after < metric_before),
            optimizer_status=stop_desc,
        ),
        warning="3D local Mutual-Information registration for breath-hold compensation; verify anatomical landmarks visually on target frame.",
    )


def _segment_seed_mask(
    sub_img: sitk.Image,
    seeds_lps: list[np.ndarray],
    lower: float | None,
    upper: float | None,
    multiplier: float,
    max_radius_mm: list[float] | None = None,
) -> sitk.Image:
    seed_indices = []
    sz = sub_img.GetSize()
    for p in seeds_lps:
        idx = sub_img.TransformPhysicalPointToIndex(p.tolist())
        if all(0 <= idx[k] < sz[k] for k in range(3)):
            seed_indices.append(tuple(int(v) for v in idx))
    if not seed_indices:
        raise ValueError("seed points outside cropped ROI")
    work_img = sub_img
    ellip_mask_arr = None
    if max_radius_mm is not None:
        if len(max_radius_mm) != 3 or any(float(r) <= 1.0 for r in max_radius_mm):
            raise ValueError("max_radius_mm must be [rx_mm, ry_mm, rz_mm] > 1.0")
        rx, ry, rz = [float(v) for v in max_radius_mm]
        c_lps = np.mean(np.stack(seeds_lps, axis=0), axis=0)
        origin = np.array(sub_img.GetOrigin(), dtype=np.float32)
        sp = np.array(sub_img.GetSpacing(), dtype=np.float32)
        direction = np.array(sub_img.GetDirection(), dtype=np.float32).reshape(3, 3)
        M = direction * sp[None, :]
        zz, yy, xx = np.mgrid[0:sz[2], 0:sz[1], 0:sz[0]]
        P = origin + np.stack([xx, yy, zz], axis=-1).astype(np.float32) @ M.T
        d_rel = P - c_lps[None, None, None, :]
        ellip_mask_arr = ((d_rel[..., 0] / rx) ** 2 + (d_rel[..., 1] / ry) ** 2 + (d_rel[..., 2] / rz) ** 2) <= 1.0
        arr_mod = sitk.GetArrayFromImage(sub_img).astype(np.float32)
        arr_mod[~ellip_mask_arr] = -99999.0
        work_img = sitk.GetImageFromArray(arr_mod)
        work_img.CopyInformation(sub_img)

    if lower is not None and upper is not None:
        mask = sitk.ConnectedThreshold(work_img, seedList=seed_indices, lower=float(lower), upper=float(upper), replaceValue=1)
    else:
        smooth = sitk.CurvatureFlow(image1=work_img, timeStep=0.0625, numberOfIterations=3)
        mask = sitk.ConfidenceConnected(smooth, seedList=seed_indices, numberOfIterations=2, multiplier=float(multiplier), initialNeighborhoodRadius=1, replaceValue=1)
    mask = sitk.BinaryMorphologicalClosing(mask, [1, 1, 1])
    mask = sitk.BinaryFillhole(mask)
    if ellip_mask_arr is not None:
        m_arr = (sitk.GetArrayFromImage(mask) > 0) & ellip_mask_arr
        out_m = sitk.GetImageFromArray(m_arr.astype(np.uint8))
        out_m.CopyInformation(sub_img)
        return out_m
    return mask


def _mask_shape_stats(mask: sitk.Image, intensity_img: sitk.Image) -> dict:
    arr_m = sitk.GetArrayViewFromImage(mask) > 0
    vox = int(arr_m.sum())
    if vox == 0:
        raise ValueError("3D seed segmentation produced 0 voxels; adjust seed position or [lower, upper] intensity bounds")
    sp = mask.GetSpacing()
    vol_mm3 = float(vox * sp[0] * sp[1] * sp[2])
    vals = sitk.GetArrayViewFromImage(intensity_img)[arr_m]
    lsf = sitk.LabelShapeStatisticsImageFilter()
    lsf.ComputeFeretDiameterOn()
    lsf.Execute(mask)
    p5, p50, p95 = np.percentile(vals, [5, 50, 95])
    return dict(
        voxels=vox,
        volume_mm3=round(vol_mm3, 2),
        volume_ml=round(vol_mm3 / 1000.0, 3),
        feret_max_diameter_mm=round(float(lsf.GetFeretDiameter(1)), 2),
        equiv_spherical_diameter_mm=round(float(2.0 * lsf.GetEquivalentSphericalRadius(1)), 2),
        elongation=round(float(lsf.GetElongation(1)), 3),
        centroid_lps_mm=[round(float(c), 2) for c in lsf.GetCentroid(1)],
        intensity=dict(mean=round(float(vals.mean()), 2), std=round(float(vals.std()), 2), p5=round(float(p5), 2), median=round(float(p50), 2), p95=round(float(p95), 2)),
    )


def segment_3d(
    token: str,
    series: str,
    seeds: list[list[float]],
    lower: float | None = None,
    upper: float | None = None,
    confidence_multiplier: float = 2.2,
    roi_mm: float = 100.0,
    target_seeds: list[list[float]] | None = None,
    target_lower: float | None = None,
    target_upper: float | None = None,
    save_as: str = "",
    target_save_as: str = "",
    max_radius_mm: list[float] | None = None,
) -> dict:
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["order"] != "spatial" or g["spacing_review"] or len(g["rows"]) < 3:
        raise ValueError("verified 3D spatial stack (>=3 slices) required")
    if not seeds:
        raise ValueError("seeds=[[slice_number, x, y], ...] required")
    if not 30.0 <= roi_mm <= 300.0:
        raise ValueError("roi_mm must be 30-300")
    for label in (save_as, target_save_as):
        if label and not _MASK_NAME_RE.match(label):
            raise ValueError("save_as / target_save_as must match [A-Za-z0-9_-]{1,64}")

    def to_lps_list(pts):
        out = []
        for pt in pts or []:
            if len(pt) != 3:
                raise ValueError("each point must be [slice_number, x, y]")
            num, px, py = int(pt[0]), float(pt[1]), float(pt[2])
            if not 1 <= num <= len(g["rows"]):
                raise ValueError("slice number out of bounds")
            r = g["rows"][num - 1]
            if not (0 <= px < r["size"][1] and 0 <= py < r["size"][0]):
                raise ValueError("pixel out of bounds")
            o, a, b = evidence.geometry(g, r)
            out.append(o + a * px + b * py)
        return out

    p_seeds = to_lps_list(seeds)
    p_tseeds = to_lps_list(target_seeds) if target_seeds else []
    all_pts = p_seeds + p_tseeds
    center_lps = np.mean(np.stack(all_pts, axis=0), axis=0)
    span_extra = float(np.max(np.linalg.norm(np.stack(all_pts, axis=0) - center_lps, axis=1)) * 2.0) if len(all_pts) > 1 else 0.0
    eff_roi = min(320.0, max(roi_mm, span_extra + 40.0))

    mid_slice = int(round(np.mean([pt[0] for pt in (seeds + (target_seeds or []))])))
    dz = float(g.get("dz_mm") or 2.0)
    half_z = max(4, int(math.ceil((eff_roi / 2.0) / max(dz, 0.5))))
    s0 = max(0, mid_slice - 1 - half_z)
    s1 = min(len(g["rows"]), mid_slice + half_z)
    full_sub, is_hu = build_sitk_volume(db, g, s0, s1)
    crop_img = _crop_around_lps(full_sub, center_lps, eff_roi)

    mask_primary = _segment_seed_mask(crop_img, p_seeds, lower, upper, confidence_multiplier, max_radius_mm=max_radius_mm)
    primary_stats = _mask_shape_stats(mask_primary, crop_img)
    custom_dir = viewer.home() / "masks" / token / f"{series}_custom"
    if save_as:
        custom_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        sitk.WriteImage(sitk.Cast(mask_primary, sitk.sitkUInt8), str(custom_dir / f"{save_as}.nii.gz"), useCompression=True)
        primary_stats["saved_mask_name"] = save_as
    result = dict(
        token=token,
        series=series,
        engine="simpleitk_cpu_3d_seed_region",
        unit="HU" if is_hu else (g.get("scale_note") or "modality_lut"),
        primary_structure=primary_stats,
    )

    if p_tseeds:
        mask_target = _segment_seed_mask(crop_img, p_tseeds, target_lower, target_upper, confidence_multiplier)
        target_stats = _mask_shape_stats(mask_target, crop_img)
        if target_save_as:
            custom_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            sitk.WriteImage(sitk.Cast(mask_target, sitk.sitkUInt8), str(custom_dir / f"{target_save_as}.nii.gz"), useCompression=True)
            target_stats["saved_mask_name"] = target_save_as
        dist_from_target = sitk.SignedMaurerDistanceMap(mask_target, insideIsPositive=False, squaredDistance=False, useImageSpacing=True)
        d_arr = sitk.GetArrayViewFromImage(dist_from_target)
        prim_contour = sitk.BinaryContour(mask_primary)
        c_mask = sitk.GetArrayViewFromImage(prim_contour) > 0
        if not c_mask.any():
            c_mask = sitk.GetArrayViewFromImage(mask_primary) > 0
        surf_dists = np.maximum(d_arr[c_mask], 0.0)
        sp = crop_img.GetSpacing()
        approx_face_area = float((sp[0] * sp[1] + sp[1] * sp[2] + sp[0] * sp[2]) / 3.0)
        contact_vox = int((surf_dists <= 1.0).sum())
        overlap_vox = int(((sitk.GetArrayViewFromImage(mask_primary) > 0) & (sitk.GetArrayViewFromImage(mask_target) > 0)).sum())
        result["target_structure"] = target_stats
        result["surface_relationship_3d"] = dict(
            min_surface_clearance_mm=0.0 if overlap_vox > 0 else round(float(surf_dists.min()), 2),
            p5_surface_distance_mm=round(float(np.percentile(surf_dists, 5)), 2),
            median_surface_distance_mm=round(float(np.percentile(surf_dists, 50)), 2),
            contact_voxels_le_1mm=contact_vox,
            estimated_abutment_area_mm2=round(contact_vox * approx_face_area, 1),
            abutment_detected=bool(overlap_vox > 0 or float(surf_dists.min()) <= 1.0),
        )
    result["warning"] = "SimpleITK CPU 3D connected-region & Maurer Euclidean surface distance; verify low-contrast boundaries with radiologist."
    return result


def body_composition(token: str, series: str, number: int, height_cm: float | None = None) -> dict:
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["modality"] != "CT" or not 1 <= number <= len(g["rows"]):
        raise ValueError("CT slice required for Hounsfield body composition analysis")
    r = g["rows"][number - 1]
    if len(r["spacing"]) != 2 or min(r["spacing"]) <= 0:
        raise ValueError("calibrated PixelSpacing required")
    _d_dcm, arr = viewer.modality_values(viewer.checked(Path(db["root"]), r), 0)
    dy, dx = r["spacing"]
    px_area_cm2 = float(dx * dy) / 100.0

    bin_body = sitk.GetImageFromArray((arr >= -250.0).astype(np.uint8))
    cc = sitk.RelabelComponent(sitk.ConnectedComponent(bin_body), sortByObjectSize=True)
    torso = sitk.BinaryFillhole(sitk.Cast(cc == 1, sitk.sitkUInt8))
    torso_mask = sitk.GetArrayFromImage(torso) > 0
    if int(torso_mask.sum()) < 100:
        raise ValueError("unable to isolate torso cross-section on selected slice")

    fat_mask = torso_mask & (arr >= -190.0) & (arr <= -30.0)
    total_fat_cm2 = round(float(fat_mask.sum()) * px_area_cm2, 2)

    erode_px = max(3, int(round(12.0 / min(dx, dy))))
    inner_core = sitk.GetArrayFromImage(sitk.BinaryErode(torso, [erode_px, erode_px])) > 0
    sat_outer_cm2 = round(float((fat_mask & ~inner_core).sum()) * px_area_cm2, 2)
    vat_inner_cm2 = round(float((fat_mask & inner_core).sum()) * px_area_cm2, 2)

    rows_px, cols_px = arr.shape
    ys_b, xs_b = np.where(torso_mask)
    y_min, y_max = int(ys_b.min()), int(ys_b.max())
    y_mid = (y_min + y_max) // 2
    bone_mask = torso_mask & (arr >= 220.0)
    post_bone = bone_mask.copy()
    post_bone[:y_mid, :] = False
    if post_bone.any():
        by, bx = np.where(post_bone)
        vert_y = int(np.percentile(by, 25))
        vert_x = int(np.median(bx))
    else:
        vert_y = int(y_min + 0.62 * (y_max - y_min))
        vert_x = int(np.median(xs_b))

    span_x = int(round(85.0 / dx))
    paraspinal_roi = np.zeros_like(torso_mask)
    paraspinal_roi[vert_y:y_max + 1, max(0, vert_x - span_x):min(cols_px, vert_x + span_x)] = True
    paraspinal_muscle = paraspinal_roi & torso_mask & (arr >= -29.0) & (arr <= 150.0)
    ps_vals = arr[paraspinal_muscle]
    ps_area_cm2 = round(float(paraspinal_muscle.sum()) * px_area_cm2, 2)
    ps_smd_hu = round(float(ps_vals.mean()), 1) if ps_vals.size >= 20 else None

    all_lean_mask = torso_mask & (arr >= -29.0) & (arr <= 150.0)
    all_lean_cm2 = round(float(all_lean_mask.sum()) * px_area_cm2, 2)

    myosteatosis_flag = None
    if ps_smd_hu is not None:
        myosteatosis_flag = "low_muscle_attenuation_possible_myosteatosis (<35 HU)" if ps_smd_hu < 35.0 else "preserved_muscle_density (>=35 HU)"

    return dict(
        token=token,
        series=series,
        number=number,
        source=r["sha256"],
        position_z_mm=r.get("position"),
        torso_cross_section_cm2=round(float(torso_mask.sum()) * px_area_cm2, 1),
        adipose_tissue_minus190_to_minus30_HU=dict(
            total_adipose_cm2=total_fat_cm2,
            estimated_visceral_core_cm2=vat_inner_cm2,
            estimated_subcutaneous_rim_cm2=sat_outer_cm2,
            visceral_to_subcutaneous_ratio=round(vat_inner_cm2 / sat_outer_cm2, 2) if sat_outer_cm2 > 1.0 else None,
        ),
        paraspinal_psoas_skeletal_muscle=dict(
            area_cm2=ps_area_cm2,
            mean_attenuation_smd_HU=ps_smd_hu,
            myosteatosis_screen=myosteatosis_flag,
            paraspinal_index_cm2_m2=round(ps_area_cm2 / ((height_cm / 100.0) ** 2), 2) if height_cm and height_cm > 0 else None,
        ),
        whole_slice_minus29_to_150_HU_lean_area_cm2=all_lean_cm2,
        warning="Verify slice is at L3 vertebra. On contrast-enhanced CT, use paraspinal_psoas_skeletal_muscle SMD/area to avoid visceral organ contrast overlap.",
    )


def _find_cached_mask(token: str, series: str, mask_name: str) -> sitk.Image | None:
    for sname, _tlbl, mp in _discover_mask_files(token, series, "auto"):
        if sname == mask_name:
            return sitk.ReadImage(str(mp))
    return None


def _point_to_lps(g: dict, pt: list[float]) -> np.ndarray:
    if len(pt) < 3:
        raise ValueError("point must be [slice_number, x, y]")
    num, px, py = int(pt[0]), float(pt[1]), float(pt[2])
    if not 1 <= num <= len(g["rows"]):
        raise ValueError(f"slice {num} out of bounds (1..{len(g['rows'])})")
    r = g["rows"][num - 1]
    if not (0 <= px < r["size"][1] and 0 <= py < r["size"][0]):
        raise ValueError("pixel x/y out of bounds")
    o, a, b = evidence.geometry(g, r)
    return o + a * px + b * py


def vessel_invasion_3d(
    token: str,
    series: str,
    tumor_mask: str = "",
    tumor_seeds: list[list[float]] | None = None,
    tumor_lower: float | None = None,
    tumor_upper: float | None = None,
    vessel_mask: str = "",
    vessel_seeds: list[list[float]] | None = None,
    vessel_lower: float = 115.0,
    vessel_upper: float = 650.0,
    vessel_max_radius_mm: list[float] | None = None,
    tumor_max_radius_mm: list[float] | None = None,
    vessel_type: str = "auto",
    contact_gap_mm: float = 1.5,
    roi_mm: float = 90.0,
) -> dict:
    """NCCN 360-degree vascular circumferential contact-angle (0..360 deg), abutment length (mm) & luminal stenosis (%) profiler."""
    if not 0.3 <= contact_gap_mm <= 6.0:
        raise ValueError("contact_gap_mm must be between 0.3 and 6.0 mm")
    db = evidence.index(token)
    g = db["catalog"][series]
    if g["order"] != "spatial" or g["spacing_review"] or len(g["rows"]) < 3:
        raise ValueError("verified 3D spatial stack (>=3 slices) required")

    t_img_cached = _find_cached_mask(token, series, tumor_mask) if tumor_mask else None
    v_img_cached = _find_cached_mask(token, series, vessel_mask) if vessel_mask else None
    if t_img_cached is None and not tumor_seeds:
        raise ValueError("provide existing tumor_mask name or tumor_seeds=[[slice,x,y],...]")
    if v_img_cached is None and not vessel_seeds:
        raise ValueError("provide existing vessel_mask name or vessel_seeds=[[slice,x,y],...]")

    pts_lps = [_point_to_lps(g, p) for p in (tumor_seeds or []) + (vessel_seeds or [])]
    if pts_lps:
        center_lps = np.mean(np.stack(pts_lps, axis=0), axis=0)
        mid_sl = int(round(np.mean([p[0] for p in (tumor_seeds or []) + (vessel_seeds or [])])))
    else:
        lsf_tmp = sitk.LabelShapeStatisticsImageFilter()
        lsf_tmp.Execute(sitk.Cast(t_img_cached > 0, sitk.sitkUInt8))
        center_lps = np.array(lsf_tmp.GetCentroid(1), dtype=float)
        best_i, best_d = 0, 1e9
        for idx_r, r_item in enumerate(g["rows"]):
            o_r, a_r, b_r = evidence.geometry(g, r_item)
            n_r = np.cross(a_r / r_item["spacing"][1], b_r / r_item["spacing"][0])
            d_r = abs(float(np.dot(center_lps - o_r, n_r)))
            if d_r < best_d:
                best_d, best_i = d_r, idx_r
        mid_sl = best_i + 1

    dz = float(g.get("dz_mm") or 1.5)
    half_z = max(6, int(math.ceil((roi_mm / 2.0) / max(dz, 0.5))))
    s0 = max(0, mid_sl - 1 - half_z)
    s1 = min(len(g["rows"]), mid_sl + half_z)
    sub_vol, _ = build_sitk_volume(db, g, s0, s1)
    ref_grid = _crop_around_lps(sub_vol, center_lps, roi_mm)

    if t_img_cached is not None:
        t_img = sitk.Resample(sitk.Cast(t_img_cached > 0, sitk.sitkUInt8), ref_grid, sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
    else:
        t_img = _segment_seed_mask(ref_grid, [_point_to_lps(g, p) for p in tumor_seeds], tumor_lower, tumor_upper, 2.2, max_radius_mm=tumor_max_radius_mm)

    if v_img_cached is not None:
        v_img = sitk.Resample(sitk.Cast(v_img_cached > 0, sitk.sitkUInt8), ref_grid, sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
    else:
        v_img = _segment_seed_mask(ref_grid, [_point_to_lps(g, p) for p in vessel_seeds], vessel_lower, vessel_upper, 2.0, max_radius_mm=vessel_max_radius_mm)

    t_arr = sitk.GetArrayViewFromImage(t_img) > 0
    v_arr = sitk.GetArrayViewFromImage(v_img) > 0
    if not t_arr.any() or not v_arr.any():
        raise ValueError("tumor or vessel mask empty inside local 3D ROI; check seed points or intensity thresholds")

    sp = ref_grid.GetSpacing()  # [dx, dy, dz]
    dx, dy, dz_sp = float(sp[0]), float(sp[1]), float(sp[2])

    dist_3d = sitk.SignedMaurerDistanceMap(v_img, insideIsPositive=False, squaredDistance=False, useImageSpacing=True)
    d3_arr = sitk.GetArrayViewFromImage(dist_3d)
    overlap_3d = int((t_arr & v_arr).sum())
    min_3d_clearance = 0.0 if overlap_3d > 0 else round(float(max(0.0, d3_arr[t_arr].min())), 2)

    vtype = vessel_type.lower().strip()
    if vtype not in ("artery", "vein"):
        v_hint = (vessel_mask or "").lower()
        vtype = "artery" if ("artery" in v_hint or "aorta" in v_hint or "celiac" in v_hint or "sma" in v_hint) else "vein"

    slice_profiles = []
    non_contact_diams = []
    contact_diams = []
    max_angle = 0.0
    max_contig_arc = 0.0
    peak_slice = None
    contact_slices_count = 0

    for iz in range(v_arr.shape[0]):
        vm = v_arr[iz]
        if int(vm.sum()) < 3:
            continue
        area_mm2 = float(vm.sum()) * dx * dy
        eq_diam = 2.0 * math.sqrt(area_mm2 / math.pi)
        vy, vx = np.nonzero(vm)
        cx_mm, cy_mm = float(vx.mean()) * dx, float(vy.mean()) * dy

        # 2D boundary pixels of vessel lumen
        up = np.pad(vm[1:, :], ((0, 1), (0, 0)), constant_values=False)
        dn = np.pad(vm[:-1, :], ((1, 0), (0, 0)), constant_values=False)
        lf = np.pad(vm[:, 1:], ((0, 0), (0, 1)), constant_values=False)
        rt = np.pad(vm[:, :-1], ((0, 0), (1, 0)), constant_values=False)
        v_edge = vm & ~(up & dn & lf & rt)
        ey, ex = np.nonzero(v_edge)
        if len(ex) == 0:
            ey, ex = vy, vx

        tm = t_arr[iz]
        angle_deg = 0.0
        contig_deg = 0.0
        min_2d_gap = None
        if tm.any():
            t2d_img = sitk.GetImageFromArray(tm.astype(np.uint8))
            t2d_img.SetSpacing([dx, dy])
            d2d = sitk.GetArrayViewFromImage(sitk.SignedMaurerDistanceMap(t2d_img, insideIsPositive=False, squaredDistance=False, useImageSpacing=True))
            edge_dists = np.maximum(d2d[ey, ex], 0.0)
            min_2d_gap = round(float(edge_dists.min()), 2)
            thetas = np.arctan2(ey * dy - cy_mm, ex * dx - cx_mm)  # -pi..pi
            bins = np.clip(((thetas + math.pi) / (2.0 * math.pi) * 72.0).astype(int), 0, 71)
            pop_ring = np.zeros(72, dtype=bool)
            hit_ring = np.zeros(72, dtype=bool)
            for b_i, d_val in zip(bins, edge_dists):
                pop_ring[b_i] = True
                if d_val <= contact_gap_mm:
                    hit_ring[b_i] = True
            pop_cnt = int(pop_ring.sum())
            hit_cnt = int(hit_ring.sum())
            if pop_cnt > 0 and hit_cnt > 0:
                angle_deg = round(360.0 * hit_cnt / pop_cnt, 1)
                # Compute longest contiguous contacted arc across populated angular sectors
                active_hits = hit_ring[pop_ring]
                doubled = np.concatenate([active_hits, active_hits])
                best_run, cur_run = 0, 0
                for flag in doubled:
                    cur_run = (cur_run + 1) if flag else 0
                    best_run = max(best_run, min(cur_run, pop_cnt))
                contig_deg = round(360.0 * best_run / pop_cnt, 1)

        # Map local iz back to global 1-based slice index in series
        p_vox_lps = np.array(ref_grid.TransformIndexToPhysicalPoint([int(round(vx.mean())), int(round(vy.mean())), int(iz)]), dtype=float)
        # Nearest slice in g["rows"][s0:s1]
        global_slice = s0 + 1 + int(round((p_vox_lps[2] - g["rows"][s0]["origin"][2]) / max(dz, 0.2)))
        global_slice = int(np.clip(global_slice, 1, len(g["rows"])))

        if angle_deg > 0:
            contact_slices_count += 1
            contact_diams.append(eq_diam)
            if angle_deg > max_angle:
                max_angle = angle_deg
                max_contig_arc = contig_deg
                peak_slice = global_slice
        else:
            non_contact_diams.append(eq_diam)

        slice_profiles.append(dict(
            slice_number=global_slice,
            vessel_area_mm2=round(area_mm2, 1),
            equiv_diameter_mm=round(eq_diam, 2),
            contact_angle_deg=angle_deg,
            contiguous_arc_deg=contig_deg,
            min_inplane_gap_mm=min_2d_gap,
        ))

    ref_diam = float(np.percentile(non_contact_diams, 75)) if len(non_contact_diams) >= 2 else (float(np.percentile([p["equiv_diameter_mm"] for p in slice_profiles], 85)) if slice_profiles else 0.0)
    min_contact_diam = min(contact_diams) if contact_diams else ref_diam
    stenosis_pct = round(max(0.0, (1.0 - min_contact_diam / ref_diam) * 100.0), 1) if ref_diam > 0 and contact_diams else 0.0
    contact_len_mm = round(contact_slices_count * dz_sp, 1)

    if max_angle <= 0.0:
        nccn_cat = "no_contact_0deg_clear_plane (NCCN Resectable)"
    elif max_angle <= 180.0:
        if vtype == "artery":
            nccn_cat = "arterial_abutment_le_180deg (NCCN Borderline Resectable screen)"
        else:
            nccn_cat = "venous_abutment_le_180deg_with_narrowing (NCCN Borderline Resectable screen)" if stenosis_pct >= 25.0 else "venous_abutment_le_180deg_preserved_lumen (NCCN Resectable; prepare vascular control)"
    else:
        if vtype == "artery":
            nccn_cat = "arterial_encasement_gt_180deg (NCCN Locally Advanced / Unresectable screen)"
        else:
            nccn_cat = "venous_encasement_gt_180deg (NCCN Borderline / Venous Reconstruction screen)"

    return dict(
        token=token,
        series=series,
        vessel_type=vtype,
        contact_gap_threshold_mm=contact_gap_mm,
        min_3d_surface_clearance_mm=min_3d_clearance,
        max_circumferential_contact_deg=max_angle,
        max_contiguous_arc_deg=max_contig_arc,
        peak_contact_slice=peak_slice,
        longitudinal_contact_length_mm=contact_len_mm,
        reference_vessel_diameter_mm=round(ref_diam, 2),
        min_contact_zone_diameter_mm=round(min_contact_diam, 2),
        estimated_luminal_narrowing_pct=stenosis_pct,
        nccn_geometric_interface_screen=nccn_cat,
        profiled_slices_count=len(slice_profiles),
        contact_slices=[p for p in slice_profiles if p["contact_angle_deg"] > 0][:25],
        warning="Algorithmic 360-degree circumferential contact & lumen profile; confirm perivascular fat/desmoplastic planes with attending HPB surgeon and radiologist.",
    )


def liver_territory_3d(
    token: str,
    series: str,
    plane_points: list[list[float]] | None = None,
    keep_side: str = "left",
    territory_seeds: list[dict] | None = None,
    weight_kg: float | None = None,
    height_cm: float | None = None,
) -> dict:
    """3D virtual hepatectomy transection plane FLR% / sFLR% / FLR:BW% calculator & 3D Voronoi vascular territory volumetry."""
    db = evidence.index(token)
    g = db["catalog"][series]
    liver_img = _find_cached_mask(token, series, "liver")
    if liver_img is None:
        seg_imgs = [_find_cached_mask(token, series, f"liver_segment_{i}") for i in range(1, 9)]
        seg_imgs = [im for im in seg_imgs if im is not None]
        if not seg_imgs:
            raise ValueError("cached liver or liver_segment_1..8 masks required (run gpu_segment_organs first)")
        acc = sitk.Cast(seg_imgs[0] > 0, sitk.sitkUInt8)
        for im in seg_imgs[1:]:
            acc = acc | sitk.Cast(im > 0, sitk.sitkUInt8)
        liver_img = acc

    l_arr = sitk.GetArrayViewFromImage(liver_img) > 0
    vox_cnt = int(l_arr.sum())
    if vox_cnt == 0:
        raise ValueError("empty liver mask")
    sp = liver_img.GetSpacing()
    vox_ml = float(sp[0] * sp[1] * sp[2]) / 1000.0
    tlv_ml = round(vox_cnt * vox_ml, 2)

    origin = np.array(liver_img.GetOrigin(), dtype=np.float64)
    direction = np.array(liver_img.GetDirection(), dtype=np.float64).reshape(3, 3)
    M = direction * np.array(sp, dtype=np.float64)[None, :]
    lz, ly, lx = np.nonzero(l_arr)
    liver_lps = origin + np.column_stack([lx, ly, lz]) @ M.T  # (N_vox, 3)

    slv_ml = None
    if weight_kg and height_cm and weight_kg > 0 and height_cm > 0:
        bsa = math.sqrt(height_cm * weight_kg / 3600.0)
        slv_ml = round(706.2 * bsa + 2.4, 1)  # Urata standard liver volume formula

    out = dict(
        token=token,
        series=series,
        total_liver_volume_ml=tlv_ml,
        urata_standard_liver_volume_ml=slv_ml,
    )

    if plane_points:
        if len(plane_points) != 3:
            raise ValueError("plane_points requires exactly 3 [slice, x, y] points defining the virtual resection plane")
        P0, P1, P2 = [_point_to_lps(g, pt) for pt in plane_points]
        normal = np.cross(P1 - P0, P2 - P0)
        n_norm = float(np.linalg.norm(normal))
        if n_norm < 1e-5:
            raise ValueError("collinear plane_points")
        normal = normal / n_norm
        signed_d = (liver_lps - P0[None, :]) @ normal
        pos_mask = signed_d >= 0.0
        neg_mask = ~pos_mask
        ks = keep_side.lower().strip()
        if ks == "left":
            # In DICOM LPS, +X is Patient Left
            rem_mask = pos_mask if (pos_mask.any() and (not neg_mask.any() or liver_lps[pos_mask, 0].mean() >= liver_lps[neg_mask, 0].mean())) else neg_mask
        elif ks == "right":
            rem_mask = pos_mask if (pos_mask.any() and (not neg_mask.any() or liver_lps[pos_mask, 0].mean() <= liver_lps[neg_mask, 0].mean())) else neg_mask
        elif ks == "larger":
            rem_mask = pos_mask if int(pos_mask.sum()) >= int(neg_mask.sum()) else neg_mask
        else:
            rem_mask = pos_mask

        rem_ml = round(int(rem_mask.sum()) * vox_ml, 2)
        res_ml = round(tlv_ml - rem_ml, 2)
        flr_pct = round(rem_ml / tlv_ml * 100.0, 1)
        sflr_pct = round(rem_ml / slv_ml * 100.0, 1) if slv_ml else None
        flr_bw = round(rem_ml / (weight_kg * 10.0), 2) if weight_kg and weight_kg > 0 else None

        vessel_img = _find_cached_mask(token, series, "liver_vessels")
        hazard_ml = None
        if vessel_img is not None:
            v_res = sitk.Resample(sitk.Cast(vessel_img > 0, sitk.sitkUInt8), liver_img, sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
            vz, vy, vx = np.nonzero(sitk.GetArrayViewFromImage(v_res) > 0)
            if len(vz):
                v_lps = origin + np.column_stack([vx, vy, vz]) @ M.T
                v_dist = np.abs((v_lps - P0[None, :]) @ normal)
                hazard_ml = round(int((v_dist <= 5.0).sum()) * vox_ml, 2)

        out["virtual_hepatectomy"] = dict(
            keep_side=ks,
            remnant_flr_ml=rem_ml,
            resected_liver_ml=res_ml,
            flr_of_tlv_pct=flr_pct,
            standardized_sflr_pct=sflr_pct,
            flr_to_body_weight_pct=flr_bw,
            vessels_within_5mm_of_plane_ml=hazard_ml,
            phlf_safety_screen=dict(
                normal_parenchyma_threshold_30pct=("adequate" if flr_pct >= 30.0 else "insufficient_flr_risk"),
                cholestatic_or_injured_threshold_40pct=("adequate" if flr_pct >= 40.0 else "below_40pct_cholestatic_caution"),
            ),
        )

    if territory_seeds:
        seed_names = []
        seed_pts = []
        for item in territory_seeds:
            seed_names.append(str(item.get("name") or f"territory_{len(seed_names)+1}"))
            seed_pts.append(_point_to_lps(g, item["point"]))
        S = np.stack(seed_pts, axis=0)  # (K, 3)
        # Vectorized 3D physical Voronoi tessellation across all liver voxels
        d2 = np.sum((liver_lps[:, None, :] - S[None, :, :]) ** 2, axis=2)  # (N_vox, K)
        nearest = np.argmin(d2, axis=1)
        territories = []
        for k_i, tname in enumerate(seed_names):
            cnt_k = int((nearest == k_i).sum())
            vol_k = round(cnt_k * vox_ml, 2)
            territories.append(dict(
                territory=tname,
                seed_lps_mm=[round(float(c), 2) for c in S[k_i]],
                volume_ml=vol_k,
                fraction_pct=round(vol_k / tlv_ml * 100.0, 1),
            ))
        out["voronoi_vascular_territories"] = territories

    out["warning"] = "Virtual plane & 3D Voronoi territory volumetry are geometric approximations; validate inflow/outflow pedicles on hospital IQQA workstation and intraoperative ultrasound."
    return out


def export_3d_scene(
    token: str,
    series: str,
    out_html: str,
    structures: list[str] | None = None,
    tubular_paths: list[dict] | None = None,
    target_pitch_mm: float = 2.2,
    out_stl: str = "",
    title: str = "三维可交互肝胆胰外科手术规划辅助视图（离线 WebGL）",
    clinical_notes: list[str] | None = None,
) -> dict:
    """Export cached 3D organ/vessel/tumor masks & tubular duct/vessel paths into a zero-dependency 360-degree rotatable WebGL HTML viewer (and optional binary STL)."""
    from . import mesh3d
    db = evidence.index(token)
    g = db["catalog"][series]
    available = {sname: (tlbl, mp) for sname, tlbl, mp in _discover_mask_files(token, series, "auto")}

    default_order = [
        "liver_segment_1", "liver_segment_2", "liver_segment_3", "liver_segment_4",
        "liver_segment_5", "liver_segment_6", "liver_segment_7", "liver_segment_8",
        "liver", "liver_vessels", "gallbladder", "pancreas", "duodenum",
        "portal_vein_and_splenic_vein", "inferior_vena_cava", "aorta",
        "spleen", "kidney_right", "kidney_left", "primary_tumor", "primary_lesion",
    ]
    if structures:
        chosen = [s for s in structures if s in available]
    else:
        has_segs = any(f"liver_segment_{i}" in available for i in range(1, 9))
        chosen = [s for s in default_order if s in available and not (has_segs and s == "liver")]
    if not chosen and not tubular_paths:
        raise ValueError("no matching cached 3D masks or tubular_paths available to export")

    cn_labels = {
        "liver": "肝脏 (Liver)",
        "liver_segment_1": "肝 S1 尾状叶", "liver_segment_2": "肝 S2 左外上段",
        "liver_segment_3": "肝 S3 左外下段", "liver_segment_4": "肝 S4 左内叶",
        "liver_segment_5": "肝 S5 右前下段", "liver_segment_6": "肝 S6 右后下段",
        "liver_segment_7": "肝 S7 右后上段", "liver_segment_8": "肝 S8 右前上段",
        "liver_vessels": "肝内血管树 (Hepatic/Portal Branches)",
        "gallbladder": "胆囊 (Gallbladder)",
        "pancreas": "胰腺实质 (Pancreas)",
        "duodenum": "十二指肠C框 (Duodenum)",
        "portal_vein_and_splenic_vein": "门静脉-脾静脉主干 (PV-SV)",
        "inferior_vena_cava": "下腔静脉及肾静脉汇入部 (IVC)",
        "aorta": "腹主动脉 (Aorta)",
        "spleen": "脾脏 (Spleen)",
        "kidney_right": "右肾 (Right Kidney)",
        "kidney_left": "左肾 (Left Kidney)",
        "primary_tumor": "主病灶靶区 (Primary Mass ROI)",
        "primary_lesion": "主病灶靶区 (Primary Lesion)",
    }

    meshes = []
    for idx, sname in enumerate(chosen):
        _tlbl, mp = available[sname]
        m_img = sitk.ReadImage(str(mp))
        m_arr = sitk.GetArrayViewFromImage(m_img) > 0
        cnt = int(m_arr.sum())
        if cnt < 8:
            continue
        sp = m_img.GetSpacing()
        vol_ml = round(cnt * float(sp[0] * sp[1] * sp[2]) / 1000.0, 2)
        pitch_use = min(target_pitch_mm, 1.4) if any(k in sname for k in ("vein", "vena", "aorta", "vessel", "tumor", "lesion", "gallbladder", "duodenum")) else target_pitch_mm
        verts, faces = mesh3d.extract_surface_net_mesh(m_img, target_pitch_mm=pitch_use, smooth_iters=6)
        if len(faces) == 0:
            continue
        is_liver = sname.startswith("liver") and sname != "liver_vessels" and "tumor" not in sname
        default_op = 0.28 if is_liver else (0.55 if sname in ("pancreas", "duodenum", "kidney_right", "kidney_left", "spleen") else 0.96)
        meshes.append(dict(
            name=sname,
            label=cn_labels.get(sname, sname),
            verts=verts,
            faces=faces,
            rgb=list(_color_for_structure(sname, idx)),
            opacity=default_op,
            volume_ml=vol_ml,
            group="liver" if is_liver else "anatomy",
        ))

    for t_idx, tp in enumerate(tubular_paths or []):
        tname = str(tp.get("name") or f"tube_{t_idx+1}")
        tlabel = str(tp.get("label") or tname)
        pts_raw = tp.get("points") or []
        pts_lps = np.stack([_point_to_lps(g, p[:3]) for p in pts_raw], axis=0)
        radii = [float(p[3]) for p in pts_raw] if len(pts_raw[0]) >= 4 else float(tp.get("radius_mm", 4.0))
        verts_t, faces_t = mesh3d.build_tube_mesh_lps(pts_lps, radii, sides=18)
        rgb_t = list(tp.get("rgb") or _color_for_structure(tname, len(meshes) + t_idx))
        meshes.append(dict(
            name=tname,
            label=tlabel,
            verts=verts_t,
            faces=faces_t,
            rgb=rgb_t,
            opacity=float(tp.get("opacity", 0.98)),
            volume_ml=tp.get("volume_ml"),
            group="tubular",
        ))

    if not meshes:
        raise ValueError("0 valid 3D surface meshes extracted")

    html_path = mesh3d.build_interactive_webgl_html(meshes, Path(out_html), title=title, clinical_notes=clinical_notes)
    stl_written = str(mesh3d.export_binary_stl(meshes, Path(out_stl))) if out_stl else None
    return dict(
        token=token,
        series=series,
        html_path=str(html_path),
        html_bytes=html_path.stat().st_size,
        stl_path=stl_written,
        structures_exported=[dict(name=m["name"], label=m["label"], volume_ml=m["volume_ml"], triangles=int(len(m["faces"]))) for m in meshes],
        total_triangles=sum(int(len(m["faces"])) for m in meshes),
        warning="Self-contained offline 3D WebGL mesh for anatomical orientation only; not cleared for surgical navigation.",
    )


# ==================== 7. 3D MRCP / VASCULAR ROTATIONAL MIP & MINIP ====================
def mip_3d(
    token: str,
    series: str,
    mode: str = "mip",
    angle_deg: float = 0.0,
    slab_mm: float = 0.0,
    pitch_mm: float = 1.0,
    center: float | None = None,
    width: float | None = None,
) -> tuple[dict, bytes]:
    """3D Rotational Maximum / Minimum Intensity Projection (3D MRCP cholangiopancreatography, CTA vascular tree, or MinIP bile duct/airway)."""
    db = evidence.index(token)
    g = db["catalog"][series]
    img, _ = build_sitk_volume(db, g, 0, len(g["rows"]))
    proj_mode = mode.lower().strip()
    if proj_mode not in ("mip", "minip"):
        raise ValueError("mode must be 'mip' or 'minip'")
    pitch = float(np.clip(pitch_mm, 0.5, 3.0))

    # Build physical bounding box in LPS space and rotate projection ray around Superior-Inferior (Z) axis
    sz = img.GetSize()
    corners = [
        np.array(img.TransformIndexToPhysicalPoint((ix, iy, iz)), dtype=float)
        for ix in (0, sz[0] - 1) for iy in (0, sz[1] - 1) for iz in (0, sz[2] - 1)
    ]
    pts = np.stack(corners, axis=0)
    center_lps = pts.mean(axis=0)
    span = pts.max(axis=0) - pts.min(axis=0)
    diag_xy = float(math.hypot(span[0], span[1]))
    span_z = max(float(span[2]), 10.0)

    rad = math.radians(float(angle_deg))
    u_dir = np.array([math.cos(rad), math.sin(rad), 0.0], dtype=float)      # horizontal image X
    ray_dir = np.array([-math.sin(rad), math.cos(rad), 0.0], dtype=float)   # AP projection ray
    v_dir = np.array([0.0, 0.0, -1.0], dtype=float)                         # cranial -> caudal image Y

    nx = max(32, int(math.ceil(diag_xy / pitch)))
    ny = max(32, int(math.ceil(span_z / pitch)))
    eff_depth = float(slab_mm) if slab_mm and slab_mm > 0 else diag_xy
    nr = max(8, int(math.ceil(eff_depth / max(pitch, 1.0))))

    origin_grid = center_lps - u_dir * (0.5 * (nx - 1) * pitch) - ray_dir * (0.5 * (nr - 1) * max(pitch, 1.0)) - v_dir * (0.5 * (ny - 1) * pitch)
    direction_mat = np.column_stack((u_dir, ray_dir, v_dir)).flatten().tolist()

    bg_val = float(sitk.GetArrayViewFromImage(img).min()) if proj_mode == "mip" else float(sitk.GetArrayViewFromImage(img).max())
    resampled = sitk.Resample(
        img,
        [nx, nr, ny],  # SimpleITK [X=horiz, Y=ray, Z=vert] -> numpy [ny, nr, nx]
        sitk.Transform(),
        sitk.sitkLinear,
        origin_grid.tolist(),
        [pitch, max(pitch, 1.0), pitch],
        direction_mat,
        bg_val,
        sitk.sitkFloat32,
    )
    vol = sitk.GetArrayFromImage(resampled)  # [ny, nr, nx]
    proj = vol.max(axis=1) if proj_mode == "mip" else vol.min(axis=1)

    if center is None or width is None:
        lo_p, hi_p = (10.0, 99.8) if proj_mode == "mip" else (0.5, 92.0)
        lo, hi = np.percentile(proj, [lo_p, hi_p])
        c_val = 0.5 * (lo + hi)
        w_val = max(float(hi - lo), 2.0)
        w_mode = f"auto_{proj_mode}_percentile"
    else:
        c_val, w_val, w_mode = float(center), float(width), "manual"

    u8 = viewer.window_uint8(proj, c_val, w_val, invert=False)
    png_bytes = evidence.png(Image.fromarray(u8))
    meta = dict(
        token=token,
        series=series,
        modality=g["modality"],
        description=g["description"],
        projection_mode=proj_mode.upper(),
        angle_deg=round(float(angle_deg), 1),
        slab_mm=round(eff_depth, 1),
        pitch_mm=pitch,
        image_size=[int(proj.shape[1]), int(proj.shape[0])],
        intensity_range=[round(float(proj.min()), 2), round(float(proj.max()), 2)],
        window=dict(mode=w_mode, center=round(c_val, 2), width=round(w_val, 2)),
        warning="3D rotational MIP/MinIP projection for ductal/vascular overview only; verify luminal strictures on native thin slices.",
    )
    return meta, png_bytes


# ==================== 8. LONGITUDINAL 3D RECIST 1.1 & DOUBLING TIME ====================
def longitudinal_recist_3d(
    token_t0: str,
    series_t0: str,
    seed_t0: list[float],
    lower: float,
    upper: float,
    token_t1: str = "",
    series_t1: str = "",
    seed_t1: list[float] | None = None,
    days_elapsed: float = 0.0,
    max_radius_mm: float = 30.0,
    roi_mm: float = 80.0,
) -> dict:
    """Automated baseline vs follow-up 3D registration-linked target lesion tracking (RECIST 1.1 diameter % change, 3D volume % change, & Schwartz TVDT)."""
    t1_tok = token_t1 or token_t0
    if not series_t1:
        raise ValueError("series_t1 required for longitudinal comparison")
    rad_vec = [float(max_radius_mm)] * 3 if (max_radius_mm and max_radius_mm > 0) else None

    seg0 = segment_3d(
        token_t0, series_t0, seeds=[seed_t0], lower=lower, upper=upper,
        roi_mm=roi_mm, max_radius_mm=rad_vec,
    )
    d0 = float(seg0["primary_structure"]["feret_max_diameter_mm"])
    v0 = float(seg0["primary_structure"]["volume_ml"])

    reg_info = None
    eff_seed_t1 = seed_t1
    if eff_seed_t1 is None and t1_tok == token_t0:
        reg = register_3d(
            token_t0, series_t0, series_t1,
            number=int(round(seed_t0[0])), x=float(seed_t0[1]), y=float(seed_t0[2]),
            mode="rigid", roi_mm=roi_mm,
        )
        mr = reg["moving_registered"]
        eff_seed_t1 = [float(mr["number"]), float(mr["xy"][0]), float(mr["xy"][1])]
        reg_info = dict(respiratory_or_motion_shift=reg.get("respiratory_or_motion_shift"), projected_seed_t1=eff_seed_t1)
    elif eff_seed_t1 is None:
        eff_seed_t1 = list(seed_t0)

    try:
        seg1 = segment_3d(
            t1_tok, series_t1, seeds=[eff_seed_t1], lower=lower, upper=upper,
            roi_mm=roi_mm, max_radius_mm=rad_vec,
        )
        d1 = float(seg1["primary_structure"]["feret_max_diameter_mm"])
        v1 = float(seg1["primary_structure"]["volume_ml"])
    except ValueError:
        d1, v1 = 0.0, 0.0

    diam_pct = round((d1 - d0) / max(d0, 1e-6) * 100.0, 1)
    vol_pct = round((v1 - v0) / max(v0, 1e-6) * 100.0, 1)
    abs_diam_delta = round(d1 - d0, 2)

    if v1 <= 0.001 or d1 <= 0.1:
        recist_cat = "CR (Complete Disappearance in Threshold Window)"
    elif diam_pct <= -30.0:
        recist_cat = "PR (Partial Response: diameter decrease >= 30%)"
    elif diam_pct >= 20.0 and abs_diam_delta >= 5.0:
        recist_cat = "PD (Progressive Disease: diameter increase >= 20% and >= 5 mm)"
    else:
        recist_cat = "SD (Stable Disease: neither PR nor PD criteria met)"

    tvdt_days = None
    if days_elapsed > 0 and v0 > 0 and v1 > v0 * 1.02:
        tvdt_days = round(float(days_elapsed * math.log(2.0) / math.log(v1 / v0)), 1)

    return dict(
        baseline=dict(token=token_t0, series=series_t0, seed=seed_t0, max_diameter_mm=d0, volume_ml=v0),
        followup=dict(token=t1_tok, series=series_t1, seed=eff_seed_t1, max_diameter_mm=d1, volume_ml=v1),
        registration=reg_info,
        diameter_change_mm=abs_diam_delta,
        diameter_change_pct=diam_pct,
        volume_change_ml=round(v1 - v0, 3),
        volume_change_pct=vol_pct,
        recist_1_1_single_lesion_category=recist_cat,
        schwartz_volume_doubling_time_days=tvdt_days,
        warning="Single-target 3D geometric comparison; formal clinical RECIST 1.1 requires radiologist sum-of-diameters and new-lesion review.",
    )


# ==================== 9. MULTI-MODEL ENSEMBLE CONSENSUS & UNCERTAINTY HALO ====================
def _register_cross_series_mask(
    token: str,
    ref_series: str,
    ref_img: sitk.Image,
    src_series: str,
    src_mask_img: sitk.Image,
    guide_organ: str = "pancreas",
) -> tuple[sitk.Image, dict]:
    """Align a 3D mask from `src_series` (e.g. 12-10 MRI) onto `ref_img` (e.g. 12-11 CT) via 3D organ distance-map rigid registration."""
    ref_guide = None
    for cand in (guide_organ, "panorama_pancreas", "pancreas_parenchyma"):
        ref_guide = _find_cached_mask(token, ref_series, cand)
        if ref_guide is not None:
            break
    src_guide = None
    for cand in ("mr_pancreas_whole", guide_organ, "mr_pancreas_parenchyma"):
        src_guide = _find_cached_mask(token, src_series, cand)
        if src_guide is not None:
            break

    if ref_guide is not None and src_guide is not None:
        rg_bin = sitk.Cast(ref_guide > 0, sitk.sitkUInt8)
        sg_bin = sitk.Cast(src_guide > 0, sitk.sitkUInt8)
        lsf_r = sitk.LabelShapeStatisticsImageFilter()
        lsf_r.Execute(rg_bin)
        lsf_s = sitk.LabelShapeStatisticsImageFilter()
        lsf_s.Execute(sg_bin)
        c_ref = np.array(lsf_r.GetCentroid(1), dtype=float)
        c_src = np.array(lsf_s.GetCentroid(1), dtype=float)

        init_tx = sitk.VersorRigid3DTransform()
        init_tx.SetCenter(c_ref.tolist())
        init_tx.SetTranslation((c_src - c_ref).tolist())

        # Refine 6-DOF rigid alignment on physical mm Signed Maurer Distance Maps of the guide organ
        d_ref = sitk.Clamp(sitk.SignedMaurerDistanceMap(rg_bin, insideIsPositive=False, squaredDistance=False, useImageSpacing=True), sitk.sitkFloat32, -25.0, 40.0)
        d_src = sitk.Clamp(sitk.SignedMaurerDistanceMap(sg_bin, insideIsPositive=False, squaredDistance=False, useImageSpacing=True), sitk.sitkFloat32, -25.0, 40.0)
        R = sitk.ImageRegistrationMethod()
        R.SetMetricAsMeanSquares()
        R.SetMetricSamplingStrategy(R.RANDOM)
        R.SetMetricSamplingPercentage(0.15, seed=42)
        R.SetInterpolator(sitk.sitkLinear)
        R.SetInitialTransform(init_tx, inPlace=False)
        R.SetOptimizerAsRegularStepGradientDescent(learningRate=1.0, minStep=0.01, numberOfIterations=80, gradientMagnitudeTolerance=1e-4)
        R.SetOptimizerScalesFromPhysicalShift()
        final_tx = R.Execute(d_ref, d_src)
        reg_meta = {"method": "3d_organ_distance_map_rigid", "guide_organ": guide_organ, "centroid_shift_lps_mm": np.round(c_src - c_ref, 2).tolist()}
    else:
        db = evidence.index(token)
        src_vol, _ = build_sitk_volume(db, db["catalog"][src_series], 0, len(db["catalog"][src_series]["rows"]))
        init_tx = sitk.CenteredTransformInitializer(ref_img, src_vol, sitk.VersorRigid3DTransform(), sitk.CenteredTransformInitializerFilter.GEOMETRY)
        R = sitk.ImageRegistrationMethod()
        R.SetMetricAsMattesMutualInformation(numberOfHistogramBins=32)
        R.SetMetricSamplingStrategy(R.RANDOM)
        R.SetMetricSamplingPercentage(0.10, seed=42)
        R.SetInterpolator(sitk.sitkLinear)
        R.SetInitialTransform(init_tx, inPlace=False)
        R.SetOptimizerAsRegularStepGradientDescent(learningRate=1.0, minStep=0.02, numberOfIterations=60)
        R.SetOptimizerScalesFromPhysicalShift()
        final_tx = R.Execute(sitk.Cast(ref_img, sitk.sitkFloat32), sitk.Cast(src_vol, sitk.sitkFloat32))
        reg_meta = {"method": "3d_mattes_mi_rigid"}

    warped = sitk.Resample(
        sitk.Cast(src_mask_img > 0, sitk.sitkUInt8),
        ref_img,
        final_tx,
        sitk.sitkNearestNeighbor,
        0,
        sitk.sitkUInt8,
    )
    return warped, reg_meta


def ensemble_uncertainty_3d(
    token: str,
    series: str,
    mask_names: list[str],
    cross_series_masks: list[dict] | None = None,
    save_prefix: str = "ensemble",
) -> dict:
    """Compute voxel-wise multi-model / cross-modality (CT+MR) consensus core, uncertain surgical margin halo, pairwise Dice & HD95 (mm)."""
    total_requested = len(mask_names or []) + len(cross_series_masks or [])
    if total_requested < 2:
        raise ValueError("at least 2 total masks required for ensemble uncertainty quantification")
    db = evidence.index(token)
    g = db["catalog"][series]
    ref_img, _ = build_sitk_volume(db, g, 0, len(g["rows"]))
    sp = ref_img.GetSpacing()
    vox_ml = float(sp[0] * sp[1] * sp[2]) / 1000.0

    sdir = viewer.home() / "masks" / token / f"{series}_custom"
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)

    loaded_imgs = []
    loaded_arrs = []
    loaded_labels = []
    per_model = []
    cross_reg_logs = []

    for mname in (mask_names or []):
        m_raw = _find_cached_mask(token, series, mname)
        if m_raw is None:
            raise ValueError(f"cached mask '{mname}' not found for series {series}")
        m_res = sitk.Resample(
            sitk.Cast(m_raw > 0, sitk.sitkUInt8), ref_img, sitk.Transform(),
            sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8,
        )
        arr = sitk.GetArrayFromImage(m_res) > 0
        cnt = int(arr.sum())
        loaded_imgs.append(m_res)
        loaded_arrs.append(arr)
        loaded_labels.append(mname)
        per_model.append({"mask": mname, "series": series, "voxels": cnt, "volume_ml": round(cnt * vox_ml, 3)})

    for cm in (cross_series_masks or []):
        src_sid = str(cm.get("series") or "").strip()
        src_mname = str(cm.get("mask") or "").strip()
        g_organ = str(cm.get("guide_organ") or "pancreas").strip()
        m_src = _find_cached_mask(token, src_sid, src_mname)
        if m_src is None:
            raise ValueError(f"cross-series mask '{src_mname}' not found on series {src_sid}")
        m_warped, r_log = _register_cross_series_mask(token, series, ref_img, src_sid, m_src, guide_organ=g_organ)
        reg_tag = f"{src_mname}_reg"
        sitk.WriteImage(m_warped, str(sdir / f"{reg_tag}.nii.gz"), useCompression=True)
        arr = sitk.GetArrayFromImage(m_warped) > 0
        cnt = int(arr.sum())
        loaded_imgs.append(m_warped)
        loaded_arrs.append(arr)
        loaded_labels.append(reg_tag)
        per_model.append({"mask": reg_tag, "source_series": src_sid, "voxels": cnt, "volume_ml": round(cnt * vox_ml, 3)})
        cross_reg_logs.append({"mask": reg_tag, "source_series": src_sid, **r_log})

    k = len(loaded_arrs)
    votes = sum(a.astype(np.uint8) for a in loaded_arrs)
    maj_thr = (k // 2) + 1
    unanimous = votes == k
    majority = votes >= maj_thr
    union_m = votes >= 1
    halo = union_m & (~majority if k >= 3 else ~unanimous)

    saved_files = []
    for tag, b_arr in [(f"{save_prefix}_core", majority), (f"{save_prefix}_halo", halo), (f"{save_prefix}_unanimous", unanimous)]:
        if int(b_arr.sum()) > 0:
            im_out = sitk.GetImageFromArray(b_arr.astype(np.uint8))
            im_out.CopyInformation(ref_img)
            sitk.WriteImage(im_out, str(sdir / f"{tag}.nii.gz"), useCompression=True)
            saved_files.append(tag)

    # Pairwise Dice & 95th-percentile Hausdorff distance (HD95 mm)
    pairwise = []
    for i in range(k):
        for j in range(i + 1, k):
            inter = int((loaded_arrs[i] & loaded_arrs[j]).sum())
            denom = int(loaded_arrs[i].sum() + loaded_arrs[j].sum())
            dice = round(2.0 * inter / denom, 4) if denom > 0 else 1.0
            hd95 = None
            if int(loaded_arrs[i].sum()) > 0 and int(loaded_arrs[j].sum()) > 0:
                d_i = np.abs(sitk.GetArrayFromImage(sitk.SignedMaurerDistanceMap(loaded_imgs[i], insideIsPositive=False, squaredDistance=False, useImageSpacing=True)))
                d_j = np.abs(sitk.GetArrayFromImage(sitk.SignedMaurerDistanceMap(loaded_imgs[j], insideIsPositive=False, squaredDistance=False, useImageSpacing=True)))
                b_i = sitk.GetArrayFromImage(sitk.BinaryContour(loaded_imgs[i])) > 0
                b_j = sitk.GetArrayFromImage(sitk.BinaryContour(loaded_imgs[j])) > 0
                if b_i.any() and b_j.any():
                    s_dists = np.concatenate([d_j[b_i], d_i[b_j]])
                    hd95 = round(float(np.percentile(s_dists, 95.0)), 2)
            pairwise.append({"pair": f"{loaded_labels[i]} vs {loaded_labels[j]}", "dice": dice, "hd95_mm": hd95})

    vols = [m["volume_ml"] for m in per_model]
    mean_v = float(np.mean(vols))
    cv_pct = round(float(np.std(vols) / max(mean_v, 1e-6) * 100.0), 1)

    return dict(
        token=token,
        series=series,
        models_count=k,
        per_model_volumes=per_model,
        cross_modality_registrations=cross_reg_logs,
        unanimous_core_ml=round(int(unanimous.sum()) * vox_ml, 3),
        majority_consensus_core_ml=round(int(majority.sum()) * vox_ml, 3),
        union_envelope_ml=round(int(union_m.sum()) * vox_ml, 3),
        uncertainty_margin_halo_ml=round(int(halo.sum()) * vox_ml, 3),
        volume_cv_pct=cv_pct,
        pairwise_agreement=pairwise,
        saved_masks=saved_files,
        warning="Ensemble consensus core highlights high-agreement tumor center; uncertainty halo marks inter-model boundary divergence requiring careful surgical margin / frozen-section verification.",
    )
