"""Zero-dependency 3D anatomical surface extraction (Dual Surface Nets + Taubin volume-preserving smoothing),
3D Frenet tubular centerline mesh generation, binary STL export, and offline WebGL1 360-degree surgical viewer."""
import base64, html as html_lib, json, math, os, struct
from pathlib import Path
import numpy as np
import SimpleITK as sitk


def _resample_mask_for_mesh(m_img: sitk.Image, target_pitch_mm: float = 2.0) -> sitk.Image:
    sp = np.array(m_img.GetSpacing(), dtype=float)
    sz = np.array(m_img.GetSize(), dtype=float)
    new_sp = np.maximum(sp, float(target_pitch_mm))
    new_sz = np.maximum(np.ceil(sz * sp / new_sp).astype(int), 2)
    f_img = sitk.Cast(m_img > 0, sitk.sitkFloat32)
    sigma = np.maximum(new_sp * 0.55, 0.4)
    f_smooth = sitk.SmoothingRecursiveGaussian(f_img, sigma.tolist())
    resampler = sitk.ResampleImageFilter()
    resampler.SetSize([int(x) for x in new_sz])
    resampler.SetOutputSpacing(new_sp.tolist())
    resampler.SetOutputOrigin(m_img.GetOrigin())
    resampler.SetOutputDirection(m_img.GetDirection())
    resampler.SetInterpolator(sitk.sitkLinear)
    resampler.SetDefaultPixelValue(0.0)
    return resampler.Execute(f_smooth)


def _taubin_smooth(verts: np.ndarray, faces: np.ndarray, iterations: int = 6, lam: float = 0.50, mu: float = -0.53) -> np.ndarray:
    if len(verts) == 0 or len(faces) == 0 or iterations <= 0:
        return verts
    n_v = len(verts)
    src = np.concatenate([faces[:, 0], faces[:, 1], faces[:, 2], faces[:, 1], faces[:, 2], faces[:, 0]])
    dst = np.concatenate([faces[:, 1], faces[:, 2], faces[:, 0], faces[:, 0], faces[:, 1], faces[:, 2]])
    deg = np.bincount(src, minlength=n_v).astype(np.float32)
    deg_safe = np.maximum(deg, 1.0)[:, None]
    v = verts.astype(np.float32, copy=True)
    for _ in range(iterations):
        for factor in (lam, mu):
            acc = np.zeros_like(v)
            np.add.at(acc, src, v[dst])
            avg = acc / deg_safe
            mask = deg > 0
            v[mask] = v[mask] + factor * (avg[mask] - v[mask])
    return v


def _compute_vertex_normals(verts: np.ndarray, faces: np.ndarray) -> np.ndarray:
    normals = np.zeros_like(verts, dtype=np.float32)
    if len(faces) == 0:
        return normals
    v0 = verts[faces[:, 0]]
    v1 = verts[faces[:, 1]]
    v2 = verts[faces[:, 2]]
    fn = np.cross(v1 - v0, v2 - v0)
    np.add.at(normals, faces[:, 0], fn)
    np.add.at(normals, faces[:, 1], fn)
    np.add.at(normals, faces[:, 2], fn)
    lens = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = np.where(lens > 1e-8, normals / np.maximum(lens, 1e-8), np.array([[0.0, 0.0, 1.0]], dtype=np.float32))
    return normals.astype(np.float32)


def extract_surface_net_mesh(m_img: sitk.Image, target_pitch_mm: float = 2.0, smooth_iters: int = 6) -> tuple[np.ndarray, np.ndarray]:
    """Extract a smooth, outward-oriented triangle mesh (LPS mm) from a binary SimpleITK mask using vectorized Dual Surface Nets."""
    field_img = _resample_mask_for_mesh(m_img, target_pitch_mm=target_pitch_mm)
    arr = np.pad(sitk.GetArrayFromImage(field_img), 1, mode="constant", constant_values=0.0)  # (Z+2, Y+2, X+2)
    inside = arr >= 0.45
    if not inside.any():
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32)

    # Active dual cells live at corners (z, y, x) in 0..N where the 2x2x2 cube straddles 0.45
    c000 = inside[:-1, :-1, :-1]
    c001 = inside[:-1, :-1, 1:]
    c010 = inside[:-1, 1:, :-1]
    c011 = inside[:-1, 1:, 1:]
    c100 = inside[1:, :-1, :-1]
    c101 = inside[1:, :-1, 1:]
    c110 = inside[1:, 1:, :-1]
    c111 = inside[1:, 1:, 1:]
    active = (c000 | c001 | c010 | c011 | c100 | c101 | c110 | c111) & ~(c000 & c001 & c010 & c011 & c100 & c101 & c110 & c111)
    az, ay, ax = np.nonzero(active)
    if len(az) == 0:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32)

    vid_grid = np.full(active.shape, -1, dtype=np.int32)
    vid_grid[az, ay, ax] = np.arange(len(az), dtype=np.int32)

    # Sub-voxel surface-net zero-crossing offset inside each active 2x2x2 cube
    vals = np.stack([
        arr[:-1, :-1, :-1][active], arr[:-1, :-1, 1:][active],
        arr[:-1, 1:, :-1][active], arr[:-1, 1:, 1:][active],
        arr[1:, :-1, :-1][active], arr[1:, :-1, 1:][active],
        arr[1:, 1:, :-1][active], arr[1:, 1:, 1:][active],
    ], axis=1)  # (N_active, 8)
    offs = np.array([
        [0, 0, 0], [0, 0, 1], [0, 1, 0], [0, 1, 1],
        [1, 0, 0], [1, 0, 1], [1, 1, 0], [1, 1, 1],
    ], dtype=np.float32)  # (z, y, x)
    weights = np.exp(-8.0 * np.abs(vals - 0.45)) + 1e-4
    weights /= weights.sum(axis=1, keepdims=True)
    sub_zyx = weights @ offs  # (N_active, 3) in [0, 1]
    # Account for the 1-voxel zero padding: unpadded continuous index = (coord - 1) + sub
    ijk = np.column_stack([
        ax.astype(np.float32) - 1.0 + sub_zyx[:, 2],
        ay.astype(np.float32) - 1.0 + sub_zyx[:, 1],
        az.astype(np.float32) - 1.0 + sub_zyx[:, 0],
    ])

    origin = np.array(field_img.GetOrigin(), dtype=np.float32)
    spacing = np.array(field_img.GetSpacing(), dtype=np.float32)
    direction = np.array(field_img.GetDirection(), dtype=np.float32).reshape(3, 3)
    M = direction * spacing[None, :]
    det_sign = 1.0 if float(np.linalg.det(M)) >= 0 else -1.0
    verts_lps = origin + ijk @ M.T

    tris = []
    # 1. X-directed transitions between arr[z, y, x] and arr[z, y, x+1] for z>=1, y>=1
    in_x0 = inside[1:-1, 1:-1, :-1]
    in_x1 = inside[1:-1, 1:-1, 1:]
    fx_pos = in_x0 & ~in_x1  # outward normal +X
    fx_neg = ~in_x0 & in_x1  # outward normal -X
    for mask_f, flip in ((fx_pos, False), (fx_neg, True)):
        fz, fy, fx = np.nonzero(mask_f)
        if len(fz):
            # Surrounding 4 dual cells: (fz, fy, fx), (fz, fy+1, fx), (fz+1, fy+1, fx), (fz+1, fy, fx)
            v00 = vid_grid[fz, fy, fx]
            v01 = vid_grid[fz, fy + 1, fx]
            v11 = vid_grid[fz + 1, fy + 1, fx]
            v10 = vid_grid[fz + 1, fy, fx]
            if flip ^ (det_sign < 0):
                tris.append(np.column_stack([v00, v11, v01]))
                tris.append(np.column_stack([v00, v10, v11]))
            else:
                tris.append(np.column_stack([v00, v01, v11]))
                tris.append(np.column_stack([v00, v11, v10]))

    # 2. Y-directed transitions between arr[z, y, x] and arr[z, y+1, x]
    in_y0 = inside[1:-1, :-1, 1:-1]
    in_y1 = inside[1:-1, 1:, 1:-1]
    fy_pos = in_y0 & ~in_y1  # outward normal +Y
    fy_neg = ~in_y0 & in_y1  # outward normal -Y
    for mask_f, flip in ((fy_pos, False), (fy_neg, True)):
        fz, fy, fx = np.nonzero(mask_f)
        if len(fz):
            v00 = vid_grid[fz, fy, fx]
            v10 = vid_grid[fz + 1, fy, fx]
            v11 = vid_grid[fz + 1, fy, fx + 1]
            v01 = vid_grid[fz, fy, fx + 1]
            if flip ^ (det_sign < 0):
                tris.append(np.column_stack([v00, v11, v10]))
                tris.append(np.column_stack([v00, v01, v11]))
            else:
                tris.append(np.column_stack([v00, v10, v11]))
                tris.append(np.column_stack([v00, v11, v01]))

    # 3. Z-directed transitions between arr[z, y, x] and arr[z+1, y, x]
    in_z0 = inside[:-1, 1:-1, 1:-1]
    in_z1 = inside[1:, 1:-1, 1:-1]
    fz_pos = in_z0 & ~in_z1  # outward normal +Z
    fz_neg = ~in_z0 & in_z1  # outward normal -Z
    for mask_f, flip in ((fz_pos, False), (fz_neg, True)):
        fz, fy, fx = np.nonzero(mask_f)
        if len(fz):
            v00 = vid_grid[fz, fy, fx]
            v01 = vid_grid[fz, fy, fx + 1]
            v11 = vid_grid[fz, fy + 1, fx + 1]
            v10 = vid_grid[fz, fy + 1, fx]
            if flip ^ (det_sign < 0):
                tris.append(np.column_stack([v00, v11, v01]))
                tris.append(np.column_stack([v00, v10, v11]))
            else:
                tris.append(np.column_stack([v00, v01, v11]))
                tris.append(np.column_stack([v00, v11, v10]))

    if not tris:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32)
    faces = np.vstack(tris).astype(np.int32)
    verts_smooth = _taubin_smooth(verts_lps, faces, iterations=smooth_iters)
    return verts_smooth, faces


def build_tube_mesh_lps(points_lps: np.ndarray, radii_mm: np.ndarray | float, sides: int = 16) -> tuple[np.ndarray, np.ndarray]:
    """Generate a smooth closed 3D tubular mesh along centerline LPS coordinates with constant or variable radius_mm."""
    pts = np.asarray(points_lps, dtype=np.float32)
    if len(pts) < 2:
        raise ValueError("at least 2 3D points required for tubular mesh")
    # Catmull-Rom / linear densification to ~2mm step
    dense_pts = [pts[0]]
    dense_r = []
    r_arr = np.full(len(pts), float(radii_mm), dtype=np.float32) if np.ndim(radii_mm) == 0 else np.asarray(radii_mm, dtype=np.float32)
    dense_r.append(float(r_arr[0]))
    for i in range(len(pts) - 1):
        seg = pts[i + 1] - pts[i]
        dist = float(np.linalg.norm(seg))
        n_sub = max(1, int(math.ceil(dist / 2.0)))
        for s in range(1, n_sub + 1):
            t = s / n_sub
            dense_pts.append(pts[i] * (1.0 - t) + pts[i + 1] * t)
            dense_r.append(float(r_arr[i] * (1.0 - t) + r_arr[i + 1] * t))
    P = np.stack(dense_pts, axis=0)
    R = np.array(dense_r, dtype=np.float32)
    n_rings = len(P)

    tangents = np.zeros_like(P)
    tangents[0] = P[1] - P[0]
    tangents[-1] = P[-1] - P[-2]
    if n_rings > 2:
        tangents[1:-1] = P[2:] - P[:-2]
    tangents /= np.maximum(np.linalg.norm(tangents, axis=1, keepdims=True), 1e-6)

    angles = np.linspace(0.0, 2.0 * math.pi, sides, endpoint=False, dtype=np.float32)
    ca, sa = np.cos(angles), np.sin(angles)
    verts = []
    prev_n = None
    for idx in range(n_rings):
        t_v = tangents[idx]
        seed = prev_n if prev_n is not None else (np.array([1.0, 0.0, 0.0], dtype=np.float32) if abs(t_v[0]) < 0.85 else np.array([0.0, 1.0, 0.0], dtype=np.float32))
        n_v = seed - np.dot(seed, t_v) * t_v
        n_norm = float(np.linalg.norm(n_v))
        if n_norm < 1e-5:
            alt = np.array([0.0, 1.0, 0.0], dtype=np.float32) if abs(t_v[1]) < 0.85 else np.array([0.0, 0.0, 1.0], dtype=np.float32)
            n_v = alt - np.dot(alt, t_v) * t_v
            n_norm = float(np.linalg.norm(n_v))
        n_v /= max(n_norm, 1e-6)
        b_v = np.cross(t_v, n_v)
        prev_n = n_v
        ring = P[idx][None, :] + R[idx] * (ca[:, None] * n_v[None, :] + sa[:, None] * b_v[None, :])
        verts.append(ring)

    cap_start_idx = n_rings * sides
    cap_end_idx = cap_start_idx + 1
    all_verts = np.vstack([*verts, P[0:1], P[-1:]]).astype(np.float32)
    faces = []
    for r_i in range(n_rings - 1):
        b0 = r_i * sides
        b1 = (r_i + 1) * sides
        for s in range(sides):
            sn = (s + 1) % sides
            faces.append([b0 + s, b1 + s, b1 + sn])
            faces.append([b0 + s, b1 + sn, b0 + sn])
    for s in range(sides):
        sn = (s + 1) % sides
        faces.append([cap_start_idx, sn, s])
        b_last = (n_rings - 1) * sides
        faces.append([cap_end_idx, b_last + s, b_last + sn])
    return all_verts, np.array(faces, dtype=np.int32)


def export_binary_stl(meshes: list[dict], out_path: Path) -> Path:
    total_tris = sum(int(len(m["faces"])) for m in meshes)
    out = Path(out_path).resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with out.open("wb") as fh:
        hdr = b"MedCare 3D Surgical Planning Mesh (LPS mm, Non-Diagnostic)".ljust(80, b" ")
        fh.write(hdr[:80])
        fh.write(struct.pack("<I", total_tris))
        for m in meshes:
            v = m["verts"]
            f = m["faces"]
            if len(f) == 0:
                continue
            v0, v1, v2 = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
            fn = np.cross(v1 - v0, v2 - v0)
            lens = np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-8)
            fn = (fn / lens).astype("<f4")
            for idx in range(len(f)):
                fh.write(struct.pack("<3f3f3f3fH", *fn[idx], *v0[idx], *v1[idx], *v2[idx], 0))
    os.chmod(out, 0o600)
    return out


def _pack_mesh_for_webgl(name: str, label: str, verts: np.ndarray, faces: np.ndarray, rgb: list[int], opacity: float, volume_ml: float | None, group: str) -> list[dict]:
    """Split into <=65,000-vertex WebGL1 uint16 chunks for 100% universal browser/iPad hardware compatibility."""
    normals = _compute_vertex_normals(verts, faces)
    chunks = []
    step_tris = 21000  # <= 63,000 vertices if unshared, usually far fewer after local re-indexing
    for start in range(0, len(faces), step_tris):
        sub_f = faces[start:start + step_tris]
        uniq_v, inv = np.unique(sub_f.ravel(), return_inverse=True)
        if len(uniq_v) <= 65530:
            sub_verts = verts[uniq_v].astype("<f4")
            sub_norms = normals[uniq_v].astype("<f4")
            sub_idx = inv.reshape(-1, 3).astype("<u2")
            chunks.append(dict(
                v_b64=base64.b64encode(sub_verts.tobytes()).decode("ascii"),
                n_b64=base64.b64encode(sub_norms.tobytes()).decode("ascii"),
                i_b64=base64.b64encode(sub_idx.tobytes()).decode("ascii"),
                tri_count=int(len(sub_idx)),
            ))
        else:
            # Further split in half
            mid = len(sub_f) // 2
            for part in (sub_f[:mid], sub_f[mid:]):
                u2, inv2 = np.unique(part.ravel(), return_inverse=True)
                chunks.append(dict(
                    v_b64=base64.b64encode(verts[u2].astype("<f4").tobytes()).decode("ascii"),
                    n_b64=base64.b64encode(normals[u2].astype("<f4").tobytes()).decode("ascii"),
                    i_b64=base64.b64encode(inv2.reshape(-1, 3).astype("<u2").tobytes()).decode("ascii"),
                    tri_count=int(len(part)),
                ))
    return dict(
        name=name,
        label=label,
        group=group,
        rgb=[int(x) for x in rgb],
        default_opacity=round(float(opacity), 2),
        volume_ml=round(float(volume_ml), 2) if volume_ml is not None else None,
        triangles=int(len(faces)),
        vertices=int(len(verts)),
        chunks=chunks,
    )


def build_interactive_webgl_html(
    meshes: list[dict],
    out_path: Path,
    title: str = "三维可交互肝胆胰外科手术规划辅助视图（离线 WebGL）",
    subtitle: str = "DICOM 物理 LPS 毫米空间 · 零网络依赖自包含渲染 · 非诊断性术前解剖参考",
    clinical_notes: list[str] | None = None,
) -> Path:
    all_v = np.vstack([m["verts"] for m in meshes if len(m["verts"]) > 0])
    vmin = all_v.min(axis=0)
    vmax = all_v.max(axis=0)
    center = ((vmin + vmax) / 2.0).astype(float)
    radius = float(max(np.linalg.norm(vmax - vmin) * 0.55, 40.0))

    # Convert DICOM LPS (X=Left, Y=Posterior, Z=Superior) to intuitive Surgical Viewer camera frame:
    # Viewer X = +LPS_X (patient left is screen right when facing anterior!),
    # Viewer Y = +LPS_Z (Superior is UP!),
    # Viewer Z = -LPS_Y (Anterior is +Z facing the surgeon!).
    packed = []
    for m in meshes:
        if len(m["faces"]) == 0:
            continue
        v_lps = m["verts"] - center[None, :]
        v_cam = np.column_stack([v_lps[:, 0], v_lps[:, 2], -v_lps[:, 1]]).astype(np.float32)
        # Determinant of diag([1, 1, -1]) with column swap (0, 2, 1): swap (1,2) has sign -1, times -1 on col 2 => det = +1!
        # Verify: e1=(1,0,0), e2=(0,0,-1), e3=(0,1,0) -> e1 x e2 = (0, 1, 0) = +e3! Right-handed det = +1, so triangle winding stays unchanged!
        packed.append(_pack_mesh_for_webgl(
            name=m["name"],
            label=m.get("label", m["name"]),
            verts=v_cam,
            faces=m["faces"],
            rgb=m["rgb"],
            opacity=m.get("opacity", 0.85),
            volume_ml=m.get("volume_ml"),
            group=m.get("group", "organ"),
        ))

    scene_json = json.dumps({
        "radius_mm": round(radius, 1),
        "center_lps_mm": [round(float(x), 2) for x in center],
        "structures": packed,
    }, ensure_ascii=False)

    notes_html = "".join(f"<li>{html_lib.escape(n)}</li>" for n in (clinical_notes or []))
    notes_block = f'<ul class="notes">{notes_html}</ul>' if notes_html else ""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html_lib.escape(title)}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", -apple-system, sans-serif;
    background: #070d19;
    color: #e2e8f0;
    overflow: hidden;
    height: 100vh;
    display: flex;
  }}
  #sidebar {{
    width: 340px;
    background: rgba(15, 23, 42, 0.94);
    border-right: 1px solid #1e293b;
    display: flex;
    flex-direction: column;
    z-index: 10;
    padding: 14px;
    overflow-y: auto;
  }}
  h1 {{ font-size: 15px; color: #38bdf8; line-height: 1.35; margin-bottom: 4px; }}
  .sub {{ font-size: 11.5px; color: #94a3b8; margin-bottom: 10px; line-height: 1.4; }}
  .preset-group {{ margin-bottom: 10px; }}
  .preset-title {{ font-size: 11.5px; font-weight: 700; color: #cbd5e1; margin-bottom: 5px; }}
  .btn-row {{ display: flex; flex-wrap: wrap; gap: 5px; }}
  button {{
    background: #1e293b;
    color: #e2e8f0;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 11.5px;
    cursor: pointer;
    transition: 0.15s;
  }}
  button:hover {{ background: #2563eb; border-color: #3b82f6; color: #fff; }}
  .layer-list {{ flex: 1; overflow-y: auto; border-top: 1px solid #1e293b; padding-top: 8px; margin-top: 4px; }}
  .layer-item {{
    display: grid;
    grid-template-columns: 18px 14px 1fr 68px;
    align-items: center;
    gap: 6px;
    padding: 5px 4px;
    border-bottom: 1px solid rgba(51, 65, 85, 0.45);
    font-size: 12px;
  }}
  .swatch {{ width: 12px; height: 12px; border-radius: 3px; border: 1px solid rgba(255,255,255,0.4); }}
  .layer-name {{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .vol-tag {{ font-size: 10.5px; color: #94a3b8; margin-left: 4px; }}
  input[type="range"] {{ width: 66px; accent-color: #38bdf8; cursor: pointer; }}
  .notes {{
    margin-top: 8px;
    padding: 8px 10px 8px 20px;
    background: rgba(30, 41, 59, 0.7);
    border-left: 3px solid #f59e0b;
    border-radius: 4px;
    font-size: 11px;
    color: #cbd5e1;
    line-height: 1.45;
  }}
  .notes li {{ margin-bottom: 3px; }}
  .warn {{
    margin-top: 8px;
    font-size: 10.5px;
    color: #94a3b8;
    line-height: 1.38;
    border-top: 1px solid #1e293b;
    padding-top: 6px;
  }}
  #viewport {{ flex: 1; position: relative; }}
  canvas {{ width: 100%; height: 100%; display: block; cursor: grab; }}
  canvas:active {{ cursor: grabbing; }}
  #hud {{
    position: absolute;
    bottom: 16px;
    right: 20px;
    background: rgba(15, 23, 42, 0.82);
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 8px 12px;
    font-size: 11.5px;
    pointer-events: none;
  }}
  .scale-bar {{
    height: 3px;
    background: #38bdf8;
    margin-top: 4px;
    border-left: 2px solid #fff;
    border-right: 2px solid #fff;
  }}
  #orient-badge {{
    position: absolute;
    top: 14px;
    right: 18px;
    background: rgba(15, 23, 42, 0.82);
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 11.5px;
    color: #93c5fd;
    pointer-events: none;
  }}
</style>
</head>
<body>
<div id="sidebar">
  <h1>{html_lib.escape(title)}</h1>
  <div class="sub">{html_lib.escape(subtitle)}</div>

  <div class="preset-group">
    <div class="preset-title">手术标准视角一键切换（Camera Presets）</div>
    <div class="btn-row">
      <button onclick="setCamera(0, 0, 1.0)">正前观 (Anterior)</button>
      <button onclick="setCamera(Math.PI, 0.05, 1.15)">后腹膜 Kocher 观 (IVC-RRV)</button>
      <button onclick="setCamera(0, -1.35, 1.05)">头侧肝门观 (Hilar)</button>
      <button onclick="setCamera(-1.25, 0.08, 1.1)">右侧观 (Right)</button>
      <button onclick="setCamera(1.25, 0.08, 1.1)">左侧 SMA 观 (Left)</button>
    </div>
  </div>

  <div class="preset-group">
    <div class="preset-title">外科解剖透视模式（Layer Presets）</div>
    <div class="btn-row">
      <button onclick="applyPreset('all')">全解剖结构</button>
      <button onclick="applyPreset('transparent_liver')">肝脏透视看血管/胆管</button>
      <button onclick="applyPreset('vascular_core')">仅看肿瘤+血管+胆胰十二指肠</button>
    </div>
  </div>

  <div class="preset-title">三维结构图层与透明度控制（拖拽画布 360° 旋转，滚轮缩放，右键平移）</div>
  <div class="layer-list" id="layers"></div>
  {notes_block}
  <div class="warn">边界声明：本三维网格由原始 DICOM 物理体素及分割掩膜经表面网络与保体积平滑生成，仅供术前空间方位参考，不替代院内 IQQA 平台、术中超声及冰冻病理终审。</div>
</div>

<div id="viewport">
  <canvas id="glcanvas"></canvas>
  <div id="orient-badge">左键拖拽：360°旋转 ｜ 滚轮/双指：缩放 ｜ 右键/Shift+拖拽：平移</div>
  <div id="hud">
    <div id="scale-label">比例尺：50 mm</div>
    <div class="scale-bar" id="scale-bar" style="width: 80px;"></div>
  </div>
</div>

<script>
const SCENE = {scene_json};

function b64ToFloat32(b64) {{
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Float32Array(bytes.buffer);
}}
function b64ToUint16(b64) {{
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Uint16Array(bytes.buffer);
}}

const canvas = document.getElementById('glcanvas');
const gl = canvas.getContext('webgl', {{ antialias: true, alpha: false, depth: true }});

const VS = `
attribute vec3 aPos;
attribute vec3 aNorm;
uniform mat4 uProj;
uniform mat4 uView;
varying vec3 vNorm;
varying vec3 vViewPos;
void main() {{
  vec4 vp = uView * vec4(aPos, 1.0);
  vViewPos = vp.xyz;
  vNorm = mat3(uView[0].xyz, uView[1].xyz, uView[2].xyz) * aNorm;
  gl_Position = uProj * vp;
}}`;

const FS = `
precision mediump float;
uniform vec3 uColor;
uniform float uAlpha;
varying vec3 vNorm;
varying vec3 vViewPos;
void main() {{
  vec3 N = normalize(vNorm);
  if (!gl_FrontFacing) N = -N;
  vec3 V = normalize(-vViewPos);
  vec3 L1 = normalize(vec3(0.45, 0.65, 0.85));
  vec3 L2 = normalize(vec3(-0.6, -0.3, 0.4));
  float diff1 = max(dot(N, L1), 0.0);
  float diff2 = max(dot(N, L2), 0.0) * 0.32;
  vec3 H = normalize(L1 + V);
  float spec = pow(max(dot(N, H), 0.0), 28.0) * 0.28;
  float rim = pow(1.0 - max(dot(N, V), 0.0), 2.4) * 0.18;
  vec3 col = uColor * (0.24 + 0.68 * diff1 + diff2) + vec3(spec + rim * 0.5);
  gl_FragColor = vec4(clamp(col, 0.0, 1.0), uAlpha);
}}`;

function compile(type, src) {{
  const s = gl.createShader(type);
  gl.shaderSource(s, src);
  gl.compileShader(s);
  return s;
}}
const prog = gl.createProgram();
gl.attachShader(prog, compile(gl.VERTEX_SHADER, VS));
gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, FS));
gl.linkProgram(prog);
gl.useProgram(prog);

const locPos = gl.getAttribLocation(prog, 'aPos');
const locNorm = gl.getAttribLocation(prog, 'aNorm');
const locProj = gl.getUniformLocation(prog, 'uProj');
const locView = gl.getUniformLocation(prog, 'uView');
const locColor = gl.getUniformLocation(prog, 'uColor');
const locAlpha = gl.getUniformLocation(prog, 'uAlpha');

const gpuStructures = SCENE.structures.map((st, idx) => {{
  const chunks = st.chunks.map(ch => {{
    const vArr = b64ToFloat32(ch.v_b64);
    const nArr = b64ToFloat32(ch.n_b64);
    const iArr = b64ToUint16(ch.i_b64);
    const vb = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vb);
    gl.bufferData(gl.ARRAY_BUFFER, vArr, gl.STATIC_DRAW);
    const nb = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, nb);
    gl.bufferData(gl.ARRAY_BUFFER, nArr, gl.STATIC_DRAW);
    const ib = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ib);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, iArr, gl.STATIC_DRAW);
    // Compute chunk centroid for transparent depth sorting
    let cx = 0, cy = 0, cz = 0;
    const nv = vArr.length / 3;
    for (let k = 0; k < vArr.length; k += 3) {{ cx += vArr[k]; cy += vArr[k+1]; cz += vArr[k+2]; }}
    return {{ vb, nb, ib, count: iArr.length, center: [cx / Math.max(nv,1), cy / Math.max(nv,1), cz / Math.max(nv,1)] }};
  }});
  return {{
    ...st,
    visible: true,
    opacity: st.default_opacity,
    colorNorm: st.rgb.map(c => c / 255.0),
    chunks
  }};
}});

const layersDiv = document.getElementById('layers');
gpuStructures.forEach((st, idx) => {{
  const row = document.createElement('div');
  row.className = 'layer-item';
  const volTxt = st.volume_ml !== null ? `<span class="vol-tag">${{st.volume_ml}} mL</span>` : '';
  row.innerHTML = `
    <input type="checkbox" id="chk_${{idx}}" checked>
    <div class="swatch" style="background:rgb(${{st.rgb[0]}},${{st.rgb[1]}},${{st.rgb[2]}})"></div>
    <div class="layer-name" title="${{st.label}}">${{st.label}}${{volTxt}}</div>
    <input type="range" id="rng_${{idx}}" min="0.05" max="1.0" step="0.05" value="${{st.opacity}}">
  `;
  layersDiv.appendChild(row);
  document.getElementById(`chk_${{idx}}`).addEventListener('change', e => {{ st.visible = e.target.checked; requestRender(); }});
  document.getElementById(`rng_${{idx}}`).addEventListener('input', e => {{ st.opacity = parseFloat(e.target.value); requestRender(); }});
}});

let yaw = -0.22, pitch = 0.12, zoom = 1.05;
let panX = 0, panY = 0;

function setCamera(y, p, z) {{
  yaw = y; pitch = p; zoom = z; panX = 0; panY = 0;
  requestRender();
}}

function applyPreset(mode) {{
  gpuStructures.forEach((st, idx) => {{
    const isLiver = st.name.startsWith('liver') && st.name !== 'liver_vessels' && !st.name.includes('tumor');
    if (mode === 'all') {{
      st.visible = true;
      st.opacity = st.default_opacity;
    }} else if (mode === 'transparent_liver') {{
      st.visible = true;
      st.opacity = isLiver ? 0.16 : 0.95;
    }} else if (mode === 'vascular_core') {{
      st.visible = !isLiver;
      st.opacity = isLiver ? 0.15 : (st.name === 'pancreas' || st.name === 'duodenum' ? 0.45 : 0.98);
    }}
    document.getElementById(`chk_${{idx}}`).checked = st.visible;
    document.getElementById(`rng_${{idx}}`).value = st.opacity;
  }});
  requestRender();
}}

let dragging = false, panning = false, lastX = 0, lastY = 0;
canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('mousedown', e => {{
  dragging = true;
  panning = (e.button === 2 || e.shiftKey);
  lastX = e.clientX; lastY = e.clientY;
}});
window.addEventListener('mouseup', () => {{ dragging = false; }});
window.addEventListener('mousemove', e => {{
  if (!dragging) return;
  const dx = e.clientX - lastX, dy = e.clientY - lastY;
  lastX = e.clientX; lastY = e.clientY;
  if (panning) {{
    const scale = (SCENE.radius_mm * 2.0 / zoom) / Math.max(canvas.clientHeight, 200);
    panX += dx * scale;
    panY -= dy * scale;
  }} else {{
    yaw += dx * 0.0085;
    pitch = Math.max(-1.52, Math.min(1.52, pitch + dy * 0.0085));
  }}
  requestRender();
}});
canvas.addEventListener('wheel', e => {{
  e.preventDefault();
  zoom = Math.max(0.3, Math.min(5.0, zoom * (e.deltaY < 0 ? 1.1 : 0.91)));
  requestRender();
}}, {{ passive: false }});

// Touch support for iPad / tablet
let touchDist = 0;
canvas.addEventListener('touchstart', e => {{
  if (e.touches.length === 1) {{
    dragging = true; panning = false;
    lastX = e.touches[0].clientX; lastY = e.touches[0].clientY;
  }} else if (e.touches.length === 2) {{
    dragging = false;
    touchDist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
  }}
}}, {{ passive: true }});
canvas.addEventListener('touchmove', e => {{
  e.preventDefault();
  if (e.touches.length === 1 && dragging) {{
    const dx = e.touches[0].clientX - lastX, dy = e.touches[0].clientY - lastY;
    lastX = e.touches[0].clientX; lastY = e.touches[0].clientY;
    yaw += dx * 0.009;
    pitch = Math.max(-1.52, Math.min(1.52, pitch + dy * 0.009));
    requestRender();
  }} else if (e.touches.length === 2) {{
    const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
    if (touchDist > 5) zoom = Math.max(0.3, Math.min(5.0, zoom * (d / touchDist)));
    touchDist = d;
    requestRender();
  }}
}}, {{ passive: false }});

function orthoMatrix(left, right, bottom, top, near, far) {{
  return new Float32Array([
    2/(right-left), 0, 0, 0,
    0, 2/(top-bottom), 0, 0,
    0, 0, -2/(far-near), 0,
    -(right+left)/(right-left), -(top+bottom)/(top-bottom), -(far+near)/(far-near), 1
  ]);
}}

function viewMatrix() {{
  const cy = Math.cos(yaw), sy = Math.sin(yaw);
  const cp = Math.cos(pitch), sp = Math.sin(pitch);
  const dist = SCENE.radius_mm * 2.4;
  // R = Rx(pitch) * Ry(yaw)
  const r00 = cy,      r01 = 0,   r02 = sy;
  const r10 = sp * sy, r11 = cp,  r12 = -sp * cy;
  const r20 = -cp * sy,r21 = sp,  r22 = cp * cy;
  return new Float32Array([
    r00, r10, r20, 0,
    r01, r11, r21, 0,
    r02, r12, r22, 0,
    panX, panY, -dist, 1
  ]);
}}

function drawChunk(ch, colorNorm, alpha) {{
  gl.uniform3fv(locColor, colorNorm);
  gl.uniform1f(locAlpha, alpha);
  gl.bindBuffer(gl.ARRAY_BUFFER, ch.vb);
  gl.enableVertexAttribArray(locPos);
  gl.vertexAttribPointer(locPos, 3, gl.FLOAT, false, 0, 0);
  gl.bindBuffer(gl.ARRAY_BUFFER, ch.nb);
  gl.enableVertexAttribArray(locNorm);
  gl.vertexAttribPointer(locNorm, 3, gl.FLOAT, false, 0, 0);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ch.ib);
  gl.drawElements(gl.TRIANGLES, ch.count, gl.UNSIGNED_SHORT, 0);
}}

let pending = false;
function requestRender() {{
  if (!pending) {{ pending = true; requestAnimationFrame(render); }}
}}

function render() {{
  pending = false;
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(1, Math.floor(canvas.clientWidth * dpr));
  const h = Math.max(1, Math.floor(canvas.clientHeight * dpr));
  if (canvas.width !== w || canvas.height !== h) {{ canvas.width = w; canvas.height = h; }}
  gl.viewport(0, 0, w, h);
  gl.clearColor(0.035, 0.06, 0.11, 1.0);
  gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

  const aspect = w / h;
  const halfH = SCENE.radius_mm / zoom;
  const halfW = halfH * aspect;
  const proj = orthoMatrix(-halfW, halfW, -halfH, halfH, 1.0, SCENE.radius_mm * 6.0);
  const view = viewMatrix();
  gl.uniformMatrix4fv(locProj, false, proj);
  gl.uniformMatrix4fv(locView, false, view);

  // Update physical mm scale bar in CSS pixels
  const pxPerMm = canvas.clientHeight / (2.0 * halfH);
  const barMm = pxPerMm * 50 > 180 ? 20 : (pxPerMm * 50 < 45 ? 100 : 50);
  document.getElementById('scale-label').textContent = `物理比例尺：${{barMm}} mm`;
  document.getElementById('scale-bar').style.width = `${{Math.round(pxPerMm * barMm)}}px`;

  gl.enable(gl.DEPTH_TEST);
  const opaqueList = [];
  const transList = [];
  gpuStructures.forEach(st => {{
    if (!st.visible) return;
    st.chunks.forEach(ch => {{
      const cz = view[2]*ch.center[0] + view[6]*ch.center[1] + view[10]*ch.center[2] + view[14];
      if (st.opacity >= 0.97) opaqueList.push({{ ch, st, cz }});
      else transList.push({{ ch, st, cz }});
    }});
  }});

  gl.disable(gl.BLEND);
  gl.depthMask(true);
  opaqueList.forEach(it => drawChunk(it.ch, it.st.colorNorm, 1.0));

  if (transList.length > 0) {{
    transList.sort((a, b) => a.cz - b.cz); // back-to-front in camera Z
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    gl.depthMask(false);
    // Two-pass back-then-front culling per transparent mesh for clean glass-like organ rendering
    gl.enable(gl.CULL_FACE);
    transList.forEach(it => {{
      gl.cullFace(gl.FRONT);
      drawChunk(it.ch, it.st.colorNorm, it.st.opacity);
      gl.cullFace(gl.BACK);
      drawChunk(it.ch, it.st.colorNorm, it.st.opacity);
    }});
    gl.disable(gl.CULL_FACE);
    gl.depthMask(true);
    gl.disable(gl.BLEND);
  }}
}}

window.addEventListener('resize', requestRender);
requestRender();
</script>
</body>
</html>
"""
    out = Path(out_path).resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    os.chmod(out, 0o600)
    return out
