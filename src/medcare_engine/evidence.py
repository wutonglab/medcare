"""Source-linked display, 3D LPS affine trilinear MPR/CPR reslicing, and 2D/3D quantitative radiology helpers."""
import io, re
from pathlib import Path
import numpy as np
import pydicom
from PIL import Image
from . import viewer

REDACT_CONCEPTS = ("patient", "person", "name", "birth", "sex", "age", "accession", "operator",
                   "physician", "institution", "hospital", "address", "phone", "serial", "station", "uid")
SECRET_RE = re.compile(r"(?i)(BEGIN .*PRIVATE KEY|gh[pousr]_\w{20}|github_pat_|sk-[a-zA-Z0-9_-]{20}|(?<!\d)\d{17}[\dx](?!\d)|(?<!\d)1[3-9]\d{9}(?!\d))")


def index(token):
    db = viewer.load()
    if db["token"] != token:
        raise ValueError("stale index")
    return db


def locate(token, series_number, image_number, study="", offset=0):
    if offset < 0 or image_number <= 0:
        raise ValueError("positive instance number required")
    matches = []
    for sid, g in index(token)["catalog"].items():
        if (study and study != g["study"]) or g["series_number"] != str(series_number):
            continue
        n = 1
        for r in g["rows"]:
            if r["instance"] == image_number and r.get("has_instance"):
                matches.append(dict(study=g["study"], series=sid, first=n, count=r["count"], source=r["sha256"]))
            n += r["count"]
    return dict(token=token, total=len(matches), candidates=matches[offset:offset + 25],
                warning="DICOM InstanceNumber candidates only. Verify report numbering, study and phase.")


def png(im):
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def roi(token, series, number, x, y, w, h, center=None, width=None):
    db = index(token)
    i = number
    for r in db["catalog"][series]["rows"]:
        if i > r["count"]:
            i -= r["count"]
            continue
        rows, cols = r["size"]
        if min(i, w, h) < 1 or min(x, y) < 0 or x + w > cols or y + h > rows:
            raise ValueError("invalid bounds")
        im, window = viewer.render(viewer.checked(Path(db["root"]), r), i - 1, center, width)
        return dict(token=token, series=series, number=number, frame_in_file=i, source=r["sha256"],
            matrix=r["size"], window=window, xywh=[x, y, w, h]), png(im.crop((x, y, x + w, y + h)))
    raise ValueError("frame out of range")


def geometry(g, r):
    if (g["modality"] not in ("CT", "MR") or r["count"] != 1 or not r.get("reference")
            or len(r["origin"]) != 3 or len(r["spacing"]) != 2 or len(g["orientation"]) != 6):
        raise ValueError("single frame CT/MR geometry required")
    u, v = np.array(g["orientation"]).reshape(2, 3)
    dy, dx = r["spacing"]
    if (not np.isfinite([*u, *v, dy, dx, *r["origin"]]).all() or min(dx, dy) <= 0 or
            not np.allclose([u @ u, v @ v, u @ v], [1, 1, 0], atol=1e-5)):
        raise ValueError("invalid orientation or spacing")
    return np.array(r["origin"]), u * dx, v * dy


def spatial(token, series, number, x, y, x2=None, y2=None, number2=None):
    g = index(token)["catalog"][series]
    if not 1 <= number <= len(g["rows"]) or any(r["count"] != 1 for r in g["rows"]):
        raise ValueError("single-frame stack required")
    r = g["rows"][number - 1]
    def point_on(row_item, i, j):
        o_r, a_r, b_r = geometry(g, row_item)
        if i is None or j is None or not (0 <= i < row_item["size"][1] and 0 <= j < row_item["size"][0]):
            raise ValueError("invalid point")
        return o_r + a_r * i + b_r * j
    p = point_on(r, x, y)
    result = dict(token=token, series=series, number=number, source=r["sha256"], patient_mm=p.tolist(),
                  reference=r["reference"][:24], xy=[x, y], warning="Geometric only. No registration or motion correction.")
    if x2 is not None or y2 is not None:
        n2 = number if number2 is None else number2
        if not 1 <= n2 <= len(g["rows"]):
            raise ValueError("invalid second slice number")
        r2 = g["rows"][n2 - 1]
        if r2.get("reference") != r.get("reference"):
            raise ValueError("different FrameOfReferenceUID across slices")
        p2 = point_on(r2, x2, y2)
        result.update(second_xy=[x2, y2], distance_mm=float(np.linalg.norm(p2 - p)), in_plane=(n2 == number))
        if n2 != number:
            result.update(second_number=n2, second_source=r2["sha256"], second_patient_mm=p2.tolist(),
                          delta_lps_mm=np.round(p2 - p, 3).tolist())
    elif number2 is not None:
        raise ValueError("x2 and y2 required when number2 is set")
    return result


def _load_spatial_volume(db, g):
    rows = g["rows"]
    if not 3 <= len(rows) <= 1024 or g["order"] != "spatial" or g["spacing_review"] or len(g["orientation"]) != 6:
        raise ValueError("requires verified spatial stack (3-1024 slices)")
    first = rows[0]
    rows_px, cols_px = first["size"]
    if rows_px * cols_px * len(rows) > 800_000_000:
        raise ValueError("volume exceeds memory safety bound")
    o0, a_vec, b_vec = geometry(g, first)
    o_last, _, _ = geometry(g, rows[-1])
    c_vec = (o_last - o0) / (len(rows) - 1)
    for i, r in enumerate(rows):
        pos, _, _ = geometry(g, r)
        if any(r[k] != first[k] for k in ("size", "spacing", "reference")) or not np.allclose(pos, o0 + i * c_vec, atol=0.06, rtol=0):
            raise ValueError("inconsistent 3D affine slice grid")
    M = np.column_stack((a_vec, b_vec, c_vec))
    det_m = float(abs(np.linalg.det(M)))
    if det_m <= 1e-6:
        raise ValueError("degenerate 3D volume geometry")
    M_inv = np.linalg.inv(M)
    vol = np.empty((len(rows), rows_px, cols_px), dtype=np.float32)
    invert = False
    is_hu = False
    root = Path(db["root"])
    for idx, r in enumerate(rows):
        d_dcm, arr = viewer.modality_values(viewer.checked(root, r), 0)
        vol[idx] = arr
        if idx == 0:
            invert = (d_dcm.PhotometricInterpretation == "MONOCHROME1")
            is_hu = (str(d_dcm.get("RescaleType") or "") == "HU" or
                     (g["modality"] == "CT" and "LOCALIZER" not in g.get("image_type", []) and
                      ("RescaleSlope" in d_dcm or d_dcm.get("PixelRepresentation") == 1)))
    fill_val = -1000.0 if is_hu else float(np.percentile(vol, 1))
    return vol, o0, M, M_inv, det_m, invert, fill_val


def _trilinear_lps(vol: np.ndarray, o0: np.ndarray, M_inv: np.ndarray, P: np.ndarray, fill_val: float) -> np.ndarray:
    ijk = (P - o0) @ M_inv.T
    ix, iy, iz = ijk[..., 0], ijk[..., 1], ijk[..., 2]
    nz, ny, nx = vol.shape
    valid = (ix >= -1e-4) & (ix <= nx - 1 + 1e-4) & (iy >= -1e-4) & (iy <= ny - 1 + 1e-4) & (iz >= -1e-4) & (iz <= nz - 1 + 1e-4)
    ix_c = np.clip(ix, 0.0, nx - 1.0)
    iy_c = np.clip(iy, 0.0, ny - 1.0)
    iz_c = np.clip(iz, 0.0, nz - 1.0)
    x0 = np.floor(ix_c).astype(np.int32)
    y0 = np.floor(iy_c).astype(np.int32)
    z0 = np.floor(iz_c).astype(np.int32)
    x1 = np.minimum(x0 + 1, nx - 1)
    y1 = np.minimum(y0 + 1, ny - 1)
    z1 = np.minimum(z0 + 1, nz - 1)
    wx = (ix_c - x0).astype(np.float32)
    wy = (iy_c - y0).astype(np.float32)
    wz = (iz_c - z0).astype(np.float32)

    c000 = vol[z0, y0, x0]
    c100 = vol[z0, y0, x1]
    c010 = vol[z0, y1, x0]
    c110 = vol[z0, y1, x1]
    c001 = vol[z1, y0, x0]
    c101 = vol[z1, y0, x1]
    c011 = vol[z1, y1, x0]
    c111 = vol[z1, y1, x1]

    c00 = c000 * (1.0 - wx) + c100 * wx
    c10 = c010 * (1.0 - wx) + c110 * wx
    c01 = c001 * (1.0 - wx) + c101 * wx
    c11 = c011 * (1.0 - wx) + c111 * wx
    c0 = c00 * (1.0 - wy) + c10 * wy
    c1 = c01 * (1.0 - wy) + c11 * wy
    out = c0 * (1.0 - wz) + c1 * wz
    return np.where(valid, out, np.float32(fill_val))


def _apply_optional_overlays(im, p_grid, token, series, overlay_masks, overlay_task, overlay_alpha, overlay_series, meta):
    if not overlay_masks:
        return im, meta
    from . import compute3d
    im_ov, ovs = compute3d.render_mask_overlays(
        im, p_grid, token, series, overlay_masks,
        overlay_task=overlay_task, overlay_alpha=overlay_alpha, overlay_series=overlay_series,
    )
    meta = dict(
        meta,
        overlays=ovs,
        overlay_warning="Algorithmic 3D mask contour/fill overlay resampled in LPS coordinates; verify surgical boundaries on native unmasked slices.",
    )
    return im_ov, meta


def mpr(token, series, plane, line, center, width, slab=1, mode="slice",
        overlay_masks=None, overlay_task="auto", overlay_alpha=0.22, overlay_series=""):
    db = index(token)
    g = db["catalog"][series]
    rows = g["rows"]
    if (plane not in ("axial", "coronal", "sagittal", "stack") or mode not in ("slice", "mean", "mip", "minip")
            or not 1 <= slab <= 64 or (mode == "slice" and slab != 1)
            or not 3 <= len(rows) <= 2048 or g["order"] != "spatial" or g["spacing_review"] or len(g["orientation"]) != 6):
        raise ValueError("requires spatial stack (3-2048 slices) and valid plane/slab/mode")
    first = rows[0]
    o, a, b = geometry(g, first)
    u, v = np.array(g["orientation"]).reshape(2, 3)
    normal = np.cross(u, v)
    dz = (rows[-1]["position"] - first["position"]) / (len(rows) - 1)
    if dz <= 0:
        raise ValueError("invalid slice spacing")
    reduce_fn = {"slice": np.mean, "mean": np.mean, "mip": np.max, "minip": np.min}[mode]

    if plane == "stack":
        for i, r in enumerate(rows):
            pos, _, _ = geometry(g, r)
            if any(r[k] != first[k] for k in ("size", "spacing", "reference")) or not np.allclose(pos, o + i * dz * normal, atol=0.06, rtol=0):
                raise ValueError("inconsistent grid")
        limit = len(rows)
        rows_px, cols_px = first["size"]
        dy, dx = first["spacing"]
        height = round(rows_px * dy / dx) if not np.isclose(dy, dx) else rows_px
        if not (0 <= line < limit and 1 <= height <= 4096 and cols_px <= 4096) or rows_px * cols_px * slab > 800_000_000:
            raise ValueError("invalid line or size")
        s0 = max(0, min(line - (slab - 1) // 2, limit - slab)) if slab <= limit else 0
        s1 = min(limit, s0 + slab)
        planes = []
        invert = False
        for r in rows[s0:s1]:
            d_dcm, arr = viewer.modality_values(viewer.checked(Path(db["root"]), r), 0)
            invert = (d_dcm.PhotometricInterpretation == "MONOCHROME1")
            planes.append(arr)
        proj = reduce_fn(np.stack(planes, axis=0), axis=0)
        im = Image.fromarray(viewer.window_uint8(proj, center, width, invert))
        if im.size != (cols_px, height):
            im = im.resize((cols_px, height), Image.Resampling.BILINEAR)
        meta = dict(token=token, series=series, plane=plane, mode=mode, line=line,
                    slab=s1 - s0, frames_included=[s0 + 1, s1], slab_mm=round((s1 - s0) * dz, 3),
                    center=center, width=width, dz_mm=round(dz, 4), spacing_mm=first["spacing"],
                    warning="Modality-LUT slab projection for display only. Verify on source frames.")
        if overlay_masks:
            s_mid = (s0 + s1 - 1) / 2.0
            y_scale = (rows_px - 1) / max(height - 1, 1)
            ys = np.arange(height, dtype=np.float32) * y_scale
            xs = np.arange(cols_px, dtype=np.float32)
            p_grid = (o + s_mid * dz * normal) + ys[:, None, None] * b + xs[None, :, None] * a
            im, meta = _apply_optional_overlays(im, p_grid, token, series, overlay_masks, overlay_task, overlay_alpha, overlay_series, meta)
        return meta, png(im)

    near_axial_ortho = (plane in ("coronal", "sagittal") and u[0] >= 0.98 and v[1] >= 0.98 and normal[2] >= 0.98 and
                        all(any(r[k] != first[k] for k in ("size", "spacing", "reference")) is False and
                            np.allclose(geometry(g, r)[0], o + i * dz * normal, atol=0.05, rtol=0)
                            for i, r in enumerate(rows)))
    if near_axial_ortho:
        vertical = plane == "sagittal"
        limit, n = first["size"][::(-1 if vertical else 1)]
        pitch = float(np.linalg.norm(b if vertical else a))
        orth_pitch = float(np.linalg.norm(a if vertical else b))
        height = round(len(rows) * dz / pitch)
        if not (0 <= line < limit and 1 <= height <= 4096 and n <= 4096) or limit * n * len(rows) > 800_000_000:
            raise ValueError("invalid line or size")
        s0 = max(0, min(line - (slab - 1) // 2, limit - slab)) if slab <= limit else 0
        s1 = min(limit, s0 + slab)
        lines = []
        invert = False
        for r in reversed(rows):
            d_dcm, arr = viewer.modality_values(viewer.checked(Path(db["root"]), r), 0)
            invert = (d_dcm.PhotometricInterpretation == "MONOCHROME1")
            strip = arr[:, s0:s1] if vertical else arr[s0:s1, :]
            lines.append(reduce_fn(strip, axis=1 if vertical else 0))
        proj = np.stack(lines, axis=0)
        image = Image.fromarray(viewer.window_uint8(proj, center, width, invert)).resize((n, height), Image.Resampling.BILINEAR)
        tilt_deg = round(float(np.degrees(np.arccos(np.clip(normal[2], -1.0, 1.0)))), 3)
        meta = dict(token=token, series=series, plane=plane, mode=mode, line=line,
                    slab=s1 - s0, slab_lines=[s0, s1 - 1], slab_mm=round((s1 - s0) * orth_pitch, 3),
                    top_to_bottom=[len(rows), 1],
                    left_to_right="anterior to posterior" if vertical else "right to left (patient)",
                    center=center, width=width, dz_mm=round(dz, 4), pitch_mm=pitch, tilt_deg=tilt_deg,
                    warning="8-bit display interpolation only. Verify on source frames.")
        if overlay_masks:
            line_mid = (s0 + s1 - 1) / 2.0
            z_idx = (len(rows) - 1) * (1.0 - np.arange(height, dtype=np.float32) / max(height - 1, 1))
            h_idx = np.arange(n, dtype=np.float32)
            base_orig = o + (line_mid * a if vertical else line_mid * b)
            h_step = b if vertical else a
            p_grid = base_orig + z_idx[:, None, None] * (dz * normal) + h_idx[None, :, None] * h_step
            image, meta = _apply_optional_overlays(image, p_grid, token, series, overlay_masks, overlay_task, overlay_alpha, overlay_series, meta)
        return meta, png(image)

    vol, o0, M, M_inv, _det, invert, fill_val = _load_spatial_volume(db, g)
    nz, ny, nx = vol.shape
    corners_ijk = np.array([[cx, cy, cz] for cx in (0, nx - 1) for cy in (0, ny - 1) for cz in (0, nz - 1)], dtype=float)
    corners_lps = o0 + corners_ijk @ M.T
    lps_min, lps_max = corners_lps.min(axis=0), corners_lps.max(axis=0)
    span = np.maximum(lps_max - lps_min, 1e-3)
    base_pitch = min(first["spacing"][0], first["spacing"][1], float(np.linalg.norm(M[:, 2])))
    pitch = float(max(base_pitch, float(span.max()) / 1024.0))

    if plane == "axial":
        h_vec, v_vec, n_vec = np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, 1.0])
        origin_plane = np.array([lps_min[0], lps_min[1], lps_min[2]])
        w_mm, h_mm, n_mm = span[0], span[1], span[2]
        lr_desc, tb_desc = "right to left (patient)", "anterior to posterior"
    elif plane == "coronal":
        h_vec, v_vec, n_vec = np.array([1.0, 0.0, 0.0]), np.array([0.0, 0.0, -1.0]), np.array([0.0, 1.0, 0.0])
        origin_plane = np.array([lps_min[0], lps_min[1], lps_max[2]])
        w_mm, h_mm, n_mm = span[0], span[2], span[1]
        lr_desc, tb_desc = "right to left (patient)", "superior to inferior"
    else:
        h_vec, v_vec, n_vec = np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, -1.0]), np.array([1.0, 0.0, 0.0])
        origin_plane = np.array([lps_min[0], lps_min[1], lps_max[2]])
        w_mm, h_mm, n_mm = span[1], span[2], span[0]
        lr_desc, tb_desc = "anterior to posterior", "superior to inferior"

    out_w = max(2, int(round(w_mm / pitch)) + 1)
    out_h = max(2, int(round(h_mm / pitch)) + 1)
    n_total = max(1, int(round(n_mm / pitch)) + 1)
    if not 0 <= line < n_total:
        raise ValueError(f"line out of bounds (0..{n_total - 1}) for resampled {plane} volume")
    s0 = max(0, min(line - (slab - 1) // 2, n_total - slab)) if slab <= n_total else 0
    s1 = min(n_total, s0 + slab)

    xs = np.arange(out_w, dtype=np.float32) * pitch
    ys = np.arange(out_h, dtype=np.float32) * pitch
    base_grid = origin_plane + ys[:, None, None] * v_vec + xs[None, :, None] * h_vec
    slab_layers = []
    for s_idx in range(s0, s1):
        P_slice = base_grid + (s_idx * pitch) * n_vec
        slab_layers.append(_trilinear_lps(vol, o0, M_inv, P_slice, fill_val))
    proj = reduce_fn(np.stack(slab_layers, axis=0), axis=0)
    image = Image.fromarray(viewer.window_uint8(proj, center, width, invert))
    meta = dict(
        token=token, series=series, plane=plane, mode=mode, method="3d_lps_affine_trilinear",
        line=line, total_planes=n_total, slab=s1 - s0, slab_mm=round((s1 - s0) * pitch, 3),
        pitch_mm=round(pitch, 4), image_size=[out_w, out_h],
        left_to_right=lr_desc, top_to_bottom=tb_desc, center=center, width=width,
        warning="3D LPS trilinear reslicing for display/planning aid only. Verify on source frames.",
    )
    if overlay_masks:
        p_mid = base_grid + (((s0 + s1 - 1) / 2.0) * pitch) * n_vec
        image, meta = _apply_optional_overlays(image, p_mid, token, series, overlay_masks, overlay_task, overlay_alpha, overlay_series, meta)
    return meta, png(image)


def cpr(token, series, points, center, width, fov_mm=80.0, step_mm=0.8, slab=1, mode="slice",
        overlay_masks=None, overlay_task="auto", overlay_alpha=0.22, overlay_series=""):
    if (not isinstance(points, list) or not 2 <= len(points) <= 16 or mode not in ("slice", "mean", "mip", "minip")
            or not 1 <= slab <= 32 or (mode == "slice" and slab != 1)
            or not 10.0 <= fov_mm <= 400.0 or not 0.2 <= step_mm <= 5.0):
        raise ValueError("cpr requires 2-16 [number,x,y] points, fov_mm 10-400, step_mm 0.2-5.0, slab 1-32")
    db = index(token)
    g = db["catalog"][series]
    vol, o0, M, M_inv, _det, invert, fill_val = _load_spatial_volume(db, g)
    nz, ny, nx = vol.shape
    ctrl_lps = []
    for pt in points:
        if not isinstance(pt, (list, tuple)) or len(pt) != 3:
            raise ValueError("each point must be [slice_number, x, y]")
        num, px, py = int(pt[0]), float(pt[1]), float(pt[2])
        if not (1 <= num <= nz and 0 <= px < nx and 0 <= py < ny):
            raise ValueError(f"waypoint {pt} out of bounds")
        ctrl_lps.append(o0 + M @ np.array([px, py, float(num - 1)]))
    ctrl = np.stack(ctrl_lps, axis=0)
    diffs = np.diff(ctrl, axis=0)
    seg_lens = np.linalg.norm(diffs, axis=1)
    if np.any(seg_lens < 1e-3):
        raise ValueError("duplicate consecutive waypoints")
    cum_lens = np.concatenate(([0.0], np.cumsum(seg_lens)))
    total_len = float(cum_lens[-1])
    n_rows = int(round(total_len / step_mm)) + 1
    n_cols = int(round(fov_mm / step_mm))
    if n_cols % 2 == 0:
        n_cols += 1
    if n_rows < 2 or n_rows > 2048 or n_cols > 2048:
        raise ValueError("cpr dimensions out of bounds (adjust step_mm or fov_mm)")

    s_vals = np.linspace(0.0, total_len, n_rows)
    seg_idx = np.clip(np.searchsorted(cum_lens, s_vals, side="right") - 1, 0, len(seg_lens) - 1)
    local_t = (s_vals - cum_lens[seg_idx]) / seg_lens[seg_idx]
    C = ctrl[seg_idx] + local_t[:, None] * diffs[seg_idx]
    T = diffs[seg_idx] / seg_lens[seg_idx][:, None]

    chord = ctrl[-1] - ctrl[0]
    chord_u = chord / max(np.linalg.norm(chord), 1e-6)
    ref_axis = np.array([1.0, 0.0, 0.0]) if abs(chord_u[0]) < 0.85 else np.array([0.0, 1.0, 0.0])

    W = np.zeros_like(T)
    N = np.zeros_like(T)
    prev_w = None
    for idx in range(n_rows):
        t_v = T[idx]
        cand = (prev_w if prev_w is not None else ref_axis) - np.dot(prev_w if prev_w is not None else ref_axis, t_v) * t_v
        nrm = np.linalg.norm(cand)
        if nrm < 1e-5:
            alt = np.array([0.0, 1.0, 0.0]) if abs(t_v[1]) < 0.85 else np.array([0.0, 0.0, 1.0])
            cand = alt - np.dot(alt, t_v) * t_v
            nrm = np.linalg.norm(cand)
        w_v = cand / nrm
        if prev_w is not None and np.dot(w_v, prev_w) < 0:
            w_v = -w_v
        prev_w = w_v
        W[idx] = w_v
        N[idx] = np.cross(t_v, w_v)

    u_offs = (np.arange(n_cols, dtype=np.float32) - (n_cols // 2)) * step_mm
    base_grid = C[:, None, :] + u_offs[None, :, None] * W[:, None, :]
    reduce_fn = {"slice": np.mean, "mean": np.mean, "mip": np.max, "minip": np.min}[mode]
    slab_offs = (np.arange(slab, dtype=np.float32) - (slab - 1) / 2.0) * step_mm
    layers = [_trilinear_lps(vol, o0, M_inv, base_grid + off * N[:, None, :], fill_val) for off in slab_offs]
    proj = reduce_fn(np.stack(layers, axis=0), axis=0)
    im = Image.fromarray(viewer.window_uint8(proj, center, width, invert))
    waypoint_rows = [int(round(cl / total_len * (n_rows - 1))) for cl in cum_lens]
    meta = dict(
        token=token, series=series, mode=mode, method="3d_curved_planar_reformation",
        total_length_mm=round(total_len, 2), fov_mm=round((n_cols - 1) * step_mm, 2),
        step_mm=step_mm, slab=slab, slab_mm=round(slab * step_mm, 2),
        image_size=[n_cols, n_rows], centerline_col=n_cols // 2,
        waypoint_rows=waypoint_rows, waypoints_lps_mm=np.round(ctrl, 2).tolist(),
        center=center, width=width,
        warning="Curved/oblique planar reformation for ductal/vascular visualization only. Verify measurements on 3D source slices.",
    )
    if overlay_masks:
        im, meta = _apply_optional_overlays(im, base_grid, token, series, overlay_masks, overlay_task, overlay_alpha, overlay_series, meta)
    return meta, png(im)


def quant(token, series, number, x, y, w, h, shape="ellipse"):
    if shape not in ("ellipse", "rect"):
        raise ValueError("shape must be ellipse or rect")
    db = index(token)
    g = db["catalog"][series]
    i = number
    for r in g["rows"]:
        if i > r["count"]:
            i -= r["count"]
            continue
        rows, cols = r["size"]
        if min(i, w, h) < 1 or min(x, y) < 0 or x + w > cols or y + h > rows:
            raise ValueError("invalid bounds")
        d, arr = viewer.modality_values(viewer.checked(Path(db["root"]), r), i - 1)
        sub = arr[y:y + h, x:x + w]
        if shape == "rect":
            vals = sub.ravel()
        else:
            yy, xx = np.ogrid[:h, :w]
            cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
            ry, rx = max(h / 2.0, 0.5), max(w / 2.0, 0.5)
            vals = sub[((yy - cy) / ry) ** 2 + ((xx - cx) / rx) ** 2 <= 1.0 + 1e-9]
        p5, p25, p50, p75, p95 = np.percentile(vals, [5, 25, 50, 75, 95])
        is_hu = (str(d.get("RescaleType") or "") == "HU" or
                 (g["modality"] == "CT" and "LOCALIZER" not in g.get("image_type", []) and
                  ("RescaleSlope" in d or d.get("PixelRepresentation") == 1)))
        unit = "HU" if is_hu else (g.get("scale_note") or "modality_lut")
        area = round(float(vals.size * r["spacing"][0] * r["spacing"][1]), 3) if len(r["spacing"]) == 2 and min(r["spacing"]) > 0 else None
        mean_v, std_v = float(vals.mean()), float(vals.std())
        iqr_v = float(p75 - p25)
        cv_v = round(abs(std_v / mean_v), 3) if abs(mean_v) >= 1.0 else None
        is_hetero = vals.size >= 4 and ((is_hu and std_v > 25.0) or (not is_hu and abs(p50) >= 1.0 and iqr_v > 0.8 * abs(p50)))
        return dict(token=token, series=series, number=number, frame_in_file=i, source=r["sha256"],
                    matrix=r["size"], xywh=[x, y, w, h], shape=shape, pixels=int(vals.size), area_mm2=area,
                    modality=g["modality"], unit=unit, scale_note=g.get("scale_note", ""), b_value=g.get("b_value"),
                    stats=dict(mean=round(mean_v, 3), std=round(std_v, 3), iqr=round(iqr_v, 3), cv=cv_v,
                               min=round(float(vals.min()), 3), p5=round(float(p5), 3), p25=round(float(p25), 3),
                               median=round(float(p50), 3), p75=round(float(p75), 3), p95=round(float(p95), 3),
                               max=round(float(vals.max()), 3)),
                    homogeneity="heterogeneous_check_partial_volume" if is_hetero else "homogeneous",
                    warning="Native Modality-LUT statistics; verify calibration and partial-volume effects on original DICOM.")
    raise ValueError("frame out of range")


def quant_3d(token, series, number, x, y, w, h, z_span=5, shape="ellipsoid", min_val=None, max_val=None):
    if shape not in ("ellipsoid", "cylinder", "box") or not 1 <= z_span <= 128:
        raise ValueError("shape must be ellipsoid/cylinder/box and z_span 1-128")
    db = index(token)
    g = db["catalog"][series]
    rows = g["rows"]
    if g["order"] != "spatial" or g["spacing_review"] or any(r["count"] != 1 for r in rows) or not 1 <= number <= len(rows):
        raise ValueError("verified single-frame spatial stack required")
    first = rows[0]
    rows_px, cols_px = first["size"]
    if min(w, h) < 1 or min(x, y) < 0 or x + w > cols_px or y + h > rows_px:
        raise ValueError("invalid xywh bounds")
    s0 = max(0, min(number - 1 - (z_span - 1) // 2, len(rows) - z_span)) if z_span <= len(rows) else 0
    s1 = min(len(rows), s0 + z_span)
    nz = s1 - s0
    o_s0, a_vec, b_vec = geometry(g, rows[s0])
    if nz >= 2:
        o_s1, _, _ = geometry(g, rows[s1 - 1])
        c_vec = (o_s1 - o_s0) / (nz - 1)
        for i, r in enumerate(rows[s0:s1]):
            pos, _, _ = geometry(g, r)
            if any(r[k] != first[k] for k in ("size", "spacing", "reference")) or not np.allclose(pos, o_s0 + i * c_vec, atol=0.06, rtol=0):
                raise ValueError("inconsistent slice geometry in sub-volume")
        voxel_vol = float(abs(np.linalg.det(np.column_stack((a_vec, b_vec, c_vec)))))
    else:
        dz_fallback = g.get("dz_mm") or g.get("slice_thickness_mm") or 1.0
        voxel_vol = float(first["spacing"][0] * first["spacing"][1] * dz_fallback)

    sub_vol = np.empty((nz, h, w), dtype=np.float64)
    is_hu = False
    root = Path(db["root"])
    sources = []
    for idx, r in enumerate(rows[s0:s1]):
        d_dcm, arr = viewer.modality_values(viewer.checked(root, r), 0)
        sub_vol[idx] = arr[y:y + h, x:x + w]
        sources.append(r["sha256"][:16])
        if idx == 0:
            is_hu = (str(d_dcm.get("RescaleType") or "") == "HU" or
                     (g["modality"] == "CT" and "LOCALIZER" not in g.get("image_type", []) and
                      ("RescaleSlope" in d_dcm or d_dcm.get("PixelRepresentation") == 1)))

    if shape == "box":
        geom_mask = np.ones((nz, h, w), dtype=bool)
    else:
        zz, yy, xx = np.ogrid[:nz, :h, :w]
        cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
        ry, rx = max(h / 2.0, 0.5), max(w / 2.0, 0.5)
        in_2d = ((yy - cy) / ry) ** 2 + ((xx - cx) / rx) ** 2 <= 1.0 + 1e-9
        if shape == "cylinder" or nz == 1:
            geom_mask = np.broadcast_to(in_2d, (nz, h, w)).copy()
        else:
            cz, rz = (nz - 1) / 2.0, max(nz / 2.0, 0.5)
            geom_mask = (((zz - cz) / rz) ** 2 + ((yy - cy) / ry) ** 2 + ((xx - cx) / rx) ** 2) <= 1.0 + 1e-9

    envelope_voxels = int(geom_mask.sum())
    thresh_mask = geom_mask.copy()
    if min_val is not None:
        thresh_mask &= (sub_vol >= float(min_val))
    if max_val is not None:
        thresh_mask &= (sub_vol <= float(max_val))
    vals = sub_vol[thresh_mask]
    if vals.size == 0:
        raise ValueError("empty 3D ROI after threshold filtering")

    p5, p25, p50, p75, p95 = np.percentile(vals, [5, 25, 50, 75, 95])
    mean_v, std_v = float(vals.mean()), float(vals.std())
    skew_v = round(float(np.mean(((vals - mean_v) / std_v) ** 3)), 3) if std_v > 1e-6 else 0.0
    vol_mm3 = float(vals.size * voxel_vol)
    unit = "HU" if is_hu else (g.get("scale_note") or "modality_lut")

    compartments = None
    if is_hu:
        n_tot = vals.size
        zones = [
            ("low_attenuation_fluid_necrosis_lt30HU", vals < 30.0),
            ("hypoenhancing_solid_30_70HU", (vals >= 30.0) & (vals < 70.0)),
            ("enhancing_parenchyma_70_160HU", (vals >= 70.0) & (vals <= 160.0)),
            ("high_attenuation_calc_vessel_gt160HU", vals > 160.0),
        ]
        compartments = {
            name: dict(
                voxels=int(m.sum()),
                fraction_pct=round(float(m.sum()) / n_tot * 100.0, 1),
                volume_ml=round(float(m.sum()) * voxel_vol / 1000.0, 3),
            )
            for name, m in zones
        }

    return dict(
        token=token, series=series, slices_included=[s0 + 1, s1], xywh=[x, y, w, h],
        shape=shape, min_val=min_val, max_val=max_val,
        envelope_voxels=envelope_voxels, voxels=int(vals.size),
        voxel_volume_mm3=round(voxel_vol, 4),
        volume_mm3=round(vol_mm3, 2),
        volume_ml=round(vol_mm3 / 1000.0, 3),
        modality=g["modality"], unit=unit, b_value=g.get("b_value"),
        stats=dict(
            mean=round(mean_v, 3), std=round(std_v, 3), iqr=round(float(p75 - p25), 3),
            skewness=skew_v, min=round(float(vals.min()), 3), p5=round(float(p5), 3),
            p25=round(float(p25), 3), median=round(float(p50), 3), p75=round(float(p75), 3),
            p95=round(float(p95), 3), max=round(float(vals.max()), 3),
        ),
        hu_compartments=compartments,
        sources_prefix=sources,
        warning="Bounding-shape/threshold 3D volumetric estimate, not manual contour segmentation. Verify tumor boundaries with radiologist/IQQA.",
    )


def _project_series(P, ref, tid, gt):
    if any(r["count"] != 1 or r.get("reference") != ref for r in gt["rows"]):
        raise ValueError("different FrameOfReferenceUID or non-geometric stack")
    best = None
    for k, rt in enumerate(gt["rows"], 1):
        ot, at, bt = geometry(gt, rt)
        dy, dx = rt["spacing"]
        ut, vt = at / dx, bt / dy
        nt = np.cross(ut, vt)
        dist = float(np.dot(P - ot, nt))
        if best is None or abs(dist) < abs(best[0]):
            best = (dist, k, rt, ot, ut, vt, dx, dy)
    dist, k, rt, ot, ut, vt, dx, dy = best
    tx_f = float(np.dot(P - ot, ut) / dx)
    ty_f = float(np.dot(P - ot, vt) / dy)
    tx, ty = int(round(tx_f)), int(round(ty_f))
    return dict(series=tid, series_number=gt["series_number"], description=gt["description"],
                b_value=gt.get("b_value"), number=k, source=rt["sha256"],
                xy=[tx, ty], xy_exact=[round(tx_f, 2), round(ty_f, 2)],
                plane_offset_mm=round(abs(dist), 3), signed_offset_mm=round(dist, 3),
                in_bounds=bool(0 <= tx < rt["size"][1] and 0 <= ty < rt["size"][0]))


def align(token, series, number, x, y, target_series=""):
    db = index(token)
    gs = db["catalog"][series]
    if not 1 <= number <= len(gs["rows"]) or any(r["count"] != 1 for r in gs["rows"]):
        raise ValueError("single-frame geometric source stack required")
    rs = gs["rows"][number - 1]
    os_, as_, bs_ = geometry(gs, rs)
    if not (0 <= x < rs["size"][1] and 0 <= y < rs["size"][0]):
        raise ValueError("invalid point")
    P = os_ + as_ * x + bs_ * y
    ref = rs["reference"]
    base = dict(token=token, source_series=series, source_number=number, source_xy=[x, y],
                patient_mm=P.tolist(), reference=ref[:24],
                warning="Same FrameOfReferenceUID 3D crosshair only; breath-hold or motion shift possible — verify visually.")
    if target_series:
        gt = db["catalog"][target_series]
        return dict(base, match=_project_series(P, ref, target_series, gt))
    matches = []
    for tid, gt in sorted(db["catalog"].items(), key=lambda kv: (kv[1]["series_number"], kv[0])):
        if gt["modality"] in ("CT", "MR") and len(gt["orientation"]) == 6 and all(
                r["count"] == 1 and r.get("reference") == ref and len(r["origin"]) == 3 and len(r["spacing"]) == 2 for r in gt["rows"]):
            try:
                matches.append(_project_series(P, ref, tid, gt))
            except ValueError:
                continue
    return dict(base, total=len(matches), matches=matches)


def _walk_sr(seq, depth=0):
    items = []
    for node in seq:
        vt = str(node.get("ValueType", ""))
        cm = str(node.ConceptNameCodeSequence[0].get("CodeMeaning", "")) if "ConceptNameCodeSequence" in node and len(node.ConceptNameCodeSequence) else ""
        low = cm.lower()
        if vt in ("PNAME", "UIDREF") or any(w in low for w in REDACT_CONCEPTS):
            continue
        val = ""
        if vt == "NUM" and "MeasuredValueSequence" in node and len(node.MeasuredValueSequence):
            mv = node.MeasuredValueSequence[0]
            unit = str(mv.MeasurementUnitsCodeSequence[0].get("CodeValue", "")) if "MeasurementUnitsCodeSequence" in mv and len(mv.MeasurementUnitsCodeSequence) else ""
            val = f"{mv.get('NumericValue', '')} {unit}".strip()
        elif vt == "CODE" and "ConceptCodeSequence" in node and len(node.ConceptCodeSequence):
            val = str(node.ConceptCodeSequence[0].get("CodeMeaning", ""))
        elif vt in ("DATETIME", "DATE", "TIME"):
            raw = str(node.get("DateTime") or node.get("Date") or node.get("Time") or "")
            val = raw[:26] if re.fullmatch(r"[0-9.+-]{4,26}", raw) else ""
        elif vt == "TEXT":
            raw = str(node.get("TextValue") or "").strip()
            if len(raw) <= 64 and not SECRET_RE.search(raw) and re.fullmatch(r"[A-Za-z0-9 .,:/_()+-]+", raw):
                val = raw
        if (cm or val) and not SECRET_RE.search(cm + " " + val):
            items.append(dict(depth=depth, type=vt, concept=cm, value=val))
        if "ContentSequence" in node and depth < 5 and len(items) < 120:
            items.extend(_walk_sr(node.ContentSequence, depth + 1))
        if len(items) >= 120:
            break
    return items[:120]


def sr_summary(token, study="", offset=0):
    if offset < 0:
        raise ValueError("invalid offset")
    db = index(token)
    docs = [r for r in db.get("sr", []) if not study or r["study"] == study]
    out = []
    for r in docs[offset:offset + 10]:
        ds = pydicom.dcmread(io.BytesIO(viewer.checked(Path(db["root"]), r)), stop_before_pixels=True)
        title = str(ds.ConceptNameCodeSequence[0].get("CodeMeaning", "")) if "ConceptNameCodeSequence" in ds and len(ds.ConceptNameCodeSequence) else ""
        items = _walk_sr(ds.get("ContentSequence", [])) if "ContentSequence" in ds else []
        out.append(dict(study=r["study"], study_date=r["study_date"], series_number=r["series_number"],
                        description=r["description"], sop_name=r["sop_name"], title=title,
                        source=r["sha256"], items=items,
                        note="" if items else "No standard SR ContentSequence items (e.g. vendor protocol capsule)."))
    return dict(token=token, total=len(docs), reports=out,
                warning="De-identified technical SR summary only; personal/UID/free-text fields omitted.")
