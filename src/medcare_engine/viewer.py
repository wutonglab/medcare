"""Local DICOM indexing, page previews and source-linked full matrix display."""
import errno, hashlib, io, json, os, re, secrets, sqlite3, stat, tempfile
from functools import lru_cache
from pathlib import Path
import numpy as np
import pydicom
from pydicom.pixels import apply_color_lut, apply_modality_lut, convert_color_space, pixel_array
from PIL import Image, ImageDraw
from . import pipeline

ENGINE_ROOT = Path(__file__).resolve().parents[2]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def home():
    raw_h = Path(os.environ.get("MEDCARE_HOME", Path.home() / ".local/share/medcare"))
    exp_st = os.environ.get("MEDCARE_EXPECTED_STATE_ID", "").strip()
    if exp_st:
        d_s, sep, i_s = exp_st.partition(":")
        if not sep:
            raise ValueError("malformed MEDCARE_EXPECTED_STATE_ID")
        st0 = os.lstat(raw_h)
        if os.path.islink(raw_h) or not os.path.isdir(raw_h) or (st0.st_dev, st0.st_ino) != (int(d_s), int(i_s)):
            raise ValueError(f"state directory identity changed during operation: {raw_h}")
    if raw_h.is_symlink():
        raise ValueError(f"symlink forbidden for MEDCARE_HOME: {raw_h}")
    h = raw_h.resolve()
    if h.is_relative_to(ENGINE_ROOT):
        raise ValueError("store patient state outside engine repository")
    h.mkdir(mode=0o700, parents=True, exist_ok=True)
    if h.stat().st_uid != os.getuid() or h.stat().st_mode & 0o077:
        raise PermissionError("private directory (0700) required")
    if exp_st:
        st1 = os.lstat(h)
        if (st1.st_dev, st1.st_ino) != (int(d_s), int(i_s)):
            raise ValueError(f"state directory identity changed after resolve: {h}")
    return h


def _write_state_file_at_fd(state_fd: int, name: str, data: bytes, *, mode: int = 0o600) -> None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        est = os.stat(name, dir_fd=state_fd, follow_symlinks=False)
        if not stat.S_ISREG(est.st_mode):
            raise ValueError(f"symlink or non-regular state target forbidden: {name}")
    except FileNotFoundError:
        pass
    tmp_name = f".{name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=state_fd)
    try:
        os.fchmod(tfd, mode)
        mv = memoryview(data)
        while mv:
            mv = mv[os.write(tfd, mv):]
        os.fsync(tfd)
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
        os.fsync(state_fd)
    except BaseException:
        if tfd >= 0:
            os.close(tfd)
        try:
            os.unlink(tmp_name, dir_fd=state_fd)
        except FileNotFoundError:
            pass
        raise


def _read_state_file_at_fd(state_fd: int, name: str) -> bytes:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    ffd = os.open(name, os.O_RDONLY | o_nofollow, dir_fd=state_fd)
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular state file forbidden: {name}")
        chunks, rem = [], st.st_size
        while rem > 0:
            b = os.read(ffd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        return b"".join(chunks)
    finally:
        os.close(ffd)


def _checked_at_raw_fd(raw_fd: int, row: dict) -> bytes:
    rel = Path(row["path"])
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("invalid path")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError("invalid path")
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(raw_fd)
    try:
        for seg in parts[:-1]:
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory in DICOM path: {row['path']}") from exc
                raise
            os.close(dfd)
            dfd = nfd
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden in DICOM path: {row['path']}") from exc
            raise
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular DICOM file: {row['path']}")
            chunks, rem = [], st.st_size
            while rem > 0:
                b = os.read(ffd, min(65536, rem))
                if not b:
                    break
                chunks.append(b)
                rem -= len(b)
            data = b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)
    if digest(data) != row["sha256"]:
        raise ValueError("source changed, re-audit")
    return data


def checked(root, row):
    src = (root / row["path"]).resolve(strict=True)
    if not src.is_relative_to(root):
        raise ValueError("invalid path")
    data = src.read_bytes()
    if digest(data) != row["sha256"]:
        raise ValueError("source changed, re-audit")
    return data


def audit(root, allow_unindexed=False, *, raw_fd: int | None = None, state_fd: int | None = None):
    if raw_fd is not None:
        st_l = os.lstat(root)
        st_f = os.fstat(raw_fd)
        if not stat.S_ISDIR(st_l.st_mode) or (st_l.st_dev, st_l.st_ino) != (st_f.st_dev, st_f.st_ino):
            raise ValueError(f"raw DICOM directory identity changed before audit: {root}")
    root = Path(root).resolve(strict=True)
    h_dir = home()
    if state_fd is not None:
        st_hl = os.lstat(h_dir)
        st_hf = os.fstat(state_fd)
        if not stat.S_ISDIR(st_hl.st_mode) or (st_hl.st_dev, st_hl.st_ino) != (st_hf.st_dev, st_hf.st_ino):
            raise ValueError(f"state directory identity changed before audit: {h_dir}")
    if root.is_relative_to(ENGINE_ROOT) or h_dir.is_relative_to(root):
        raise ValueError("separate read-only source outside engine checkout and state dir")
    report = pipeline.scan(root, allow_unindexed=allow_unindexed, raw_fd=raw_fd)
    data = json.dumps(dict(root=str(root), report=report), sort_keys=True).encode()
    token = digest(data)
    if state_fd is not None:
        st_hl2 = os.lstat(h_dir)
        if (st_hl2.st_dev, st_hl2.st_ino) != (os.fstat(state_fd).st_dev, os.fstat(state_fd).st_ino):
            raise ValueError(f"state directory identity changed before writing audit: {h_dir}")
        _write_state_file_at_fd(state_fd, token + ".audit", data, mode=0o600)
    else:
        (h_dir / (token + ".audit")).write_bytes(data)
    return dict(summary=report["summary"], token=token)


def first(value):
    if value is None:
        return None
    return float(value[0] if isinstance(value, pydicom.multival.MultiValue) else value)


def vec(d, key):
    value = d.get(key)
    return list(map(float, value)) if value is not None else []


def bval(d):
    el = d.get((0x0018, 0x9087)) or d.get((0x0019, 0x100c))
    if el is None or el.value in (None, ""):
        return ""
    v = el.value[0] if isinstance(el.value, (list, tuple, pydicom.multival.MultiValue)) else el.value
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else str(f)
    except (TypeError, ValueError):
        return ""


def safe_imagetype(d):
    return [s for s in map(str, d.get("ImageType", [])) if re.fullmatch(r"[A-Z0-9_-]{1,32}", s)]


def safe_scale(d):
    parts = []
    for key in ("RescaleType", "Units"):
        val = str(d.get(key) or "").strip()
        if val and re.fullmatch(r"[A-Za-z0-9%/^.*_-]{1,24}", val) and val not in parts:
            parts.append(val)
    comment = str(d.get("ImageComments") or "").strip()
    if re.fullmatch(r"Gray value \d+(?:\.\d+)? equals [0-9.a-zA-Z%/^*() -]{1,32}", comment):
        parts.append(comment)
    return "; ".join(parts)


def classify_audit_row_for_catalog(row: dict) -> str:
    kind = row.get("kind")
    if kind == "instance":
        if row.get("modality") == "SR":
            return "sr"
        if row.get("frames"):
            return "volume"
        return "skip_zero_frame_instance"
    if kind == "duplicate":
        return "skip_duplicate"
    return "skip_non_instance"


def classify_unindexed_raw_dicom_header(
    hdr: dict,
    file_sha256: str,
    *,
    indexed_uid_to_sha: dict[str, str],
    indexed_identities: set[tuple[str, str, str, str]],
) -> str:
    uid = str(hdr.get("uid") or "")
    sop_cls = str(hdr.get("sop_class_uid") or "")
    meta_uid = str(hdr.get("meta_uid") or uid)
    meta_cls = str(hdr.get("meta_class_uid") or sop_cls)
    syntax = str(hdr.get("transfer_syntax_uid") or pydicom.uid.ImplicitVRLittleEndian)
    study_uid = str(hdr.get("study_uid") or "")
    series_uid = str(hdr.get("series_uid") or "")
    ident = hdr.get("patient_identity")
    if (
        not uid
        or uid != meta_uid
        or not sop_cls
        or sop_cls != meta_cls
        or not study_uid
        or not series_uid
        or not ident
        or not ident[0]
    ):
        return "invalid_dicom"
    if not all(pydicom.uid.UID(v).is_valid for v in (uid, sop_cls, syntax, study_uid, series_uid)):
        return "invalid_uid"
    if indexed_identities and ident not in indexed_identities:
        return "foreign_identity"
    if uid in indexed_uid_to_sha:
        return "duplicate" if indexed_uid_to_sha[uid] == file_sha256 else "uid_conflict"
    return "unindexed_instance"


def build(token, profile: str | None = None, *, raw_fd: int | None = None, state_fd: int | None = None):
    if len(token) != 64 or not all(c in "0123456789abcdef" for c in token):
        raise ValueError("invalid approval")
    h_dir = home()
    if state_fd is not None:
        st_hl = os.lstat(h_dir)
        st_hf = os.fstat(state_fd)
        if not stat.S_ISDIR(st_hl.st_mode) or (st_hl.st_dev, st_hl.st_ino) != (st_hf.st_dev, st_hf.st_ino):
            raise ValueError(f"state directory identity changed before build: {h_dir}")
        data = _read_state_file_at_fd(state_fd, token + ".audit")
    else:
        data = (h_dir / (token + ".audit")).read_bytes()
    if digest(data) != token:
        raise ValueError("audit changed")
    batch = json.loads(data)
    root = Path(batch["root"])
    if raw_fd is not None:
        st_rl = os.lstat(root)
        st_rf = os.fstat(raw_fd)
        if not stat.S_ISDIR(st_rl.st_mode) or (st_rl.st_dev, st_rl.st_ino) != (st_rf.st_dev, st_rf.st_ino):
            raise ValueError(f"raw DICOM directory identity changed before catalog build: {root}")
    r = batch["report"]
    if r["summary"]["errors"] or len(r["identities"]) != 1:
        raise ValueError("unresolved audit")
    catalog = {}
    sr_docs = []
    for row in r["rows"]:
        role_cls = classify_audit_row_for_catalog(row)
        if role_cls == "sr":
            raw_dcm = _checked_at_raw_fd(raw_fd, row) if raw_fd is not None else checked(root, row)
            d = pydicom.dcmread(io.BytesIO(raw_dcm), stop_before_pixels=True)
            sr_docs.append(dict(study=digest(row["study"].encode())[:24],
                study_date=str(d.get("StudyDate", "")), series_number=str(d.get("SeriesNumber", "")),
                description=row["description"], sop_name=d.SOPClassUID.name,
                path=row["path"], sha256=row["sha256"]))
            continue
        if role_cls != "volume":
            continue
        raw_dcm = _checked_at_raw_fd(raw_fd, row) if raw_fd is not None else checked(root, row)
        d = pydicom.dcmread(io.BytesIO(raw_dcm), stop_before_pixels=True)
        orient = vec(d, "ImageOrientationPatient")
        pos = vec(d, "ImagePositionPatient")
        b_str = bval(d)
        split = [row["series"], orient, str(d.get("TemporalPositionIdentifier", "")),
                 str(d.get("EchoNumbers", "")), str(d.get("AcquisitionNumber", "")) if row["modality"] == "MR" else "", b_str]
        sid = digest(json.dumps(split).encode())[:24]
        group = catalog.setdefault(sid, dict(study=digest(row["study"].encode())[:24],
              series=sid, modality=row["modality"], study_date=str(d.get("StudyDate", "")),
              series_number=str(d.get("SeriesNumber", "")), description=row["description"],
              spacing_review=row["series"] in r["spacing_review"], orientation=orient,
              b_value=float(b_str) if b_str else None, slice_thickness_mm=first(d.get("SliceThickness")),
              photometric=str(d.get("PhotometricInterpretation", "")),
              image_type=safe_imagetype(d), scale_note=safe_scale(d), rows=[]))
        ref = str(d.get("FrameOfReferenceUID", ""))
        rowref = digest(ref.encode()) if ref else ""
        position = None
        if len(orient) == 6 and len(pos) == 3 and row["frames"] == 1:
            normal = np.cross(orient[:3], orient[3:])
            if np.isclose(np.linalg.norm(normal), 1, atol=1e-3):
                position = float(np.dot(normal, pos))
        group["rows"].append(dict(path=row["path"], sha256=row["sha256"], count=row["frames"],
            instance=int(d.get("InstanceNumber") or 0), has_instance=bool(str(d.get("InstanceNumber") or "")),
            origin=pos, reference=rowref, position=position, spacing=vec(d, "PixelSpacing"),
            size=[int(d.Rows), int(d.Columns)]))
    if not catalog:
        raise ValueError("empty image set")
    for group in catalog.values():
        rows = group["rows"]
        zs = [r["position"] for r in rows]
        spatial = None not in zs and len(set(zs)) == len(zs)
        group["order"] = "spatial" if spatial else "instance/frame only; physical correspondence unverified"
        rows.sort(key=lambda x: (x["position"] if spatial else x["instance"], x["sha256"]))
        group["frames"] = sum(x["count"] for x in rows)
        group["dz_mm"] = round(abs((rows[-1]["position"] - rows[0]["position"]) / (len(rows) - 1)), 4) if spatial and len(rows) > 1 else None
        group["pixel_spacing_mm"] = rows[0]["spacing"] if rows and all(x["spacing"] == rows[0]["spacing"] for x in rows) else []
        group["matrix"] = rows[0]["size"] if rows and all(x["size"] == rows[0]["size"] for x in rows) else []
    sr_docs.sort(key=lambda x: (x["study_date"], x["study"], x["series_number"], x["sha256"]))
    cat_payload = dict(root=str(root), token=token, catalog=catalog, sr=sr_docs)
    if profile is not None:
        from . import profiles as prof_mod
        cat_payload["profile"] = prof_mod.validate_slug(profile)
    if state_fd is not None:
        st_hl2 = os.lstat(h_dir)
        if (st_hl2.st_dev, st_hl2.st_ino) != (os.fstat(state_fd).st_dev, os.fstat(state_fd).st_ino):
            raise ValueError(f"state directory identity changed before writing catalog: {h_dir}")
        _write_state_file_at_fd(state_fd, "catalog.json", json.dumps(cat_payload, allow_nan=False).encode("utf-8"), mode=0o600)
    else:
        target = h_dir / "catalog.json"
        with tempfile.NamedTemporaryFile(dir=h_dir, mode="w", delete=False) as f:
            json.dump(cat_payload, f, allow_nan=False)
        os.replace(f.name, target)
    return dict(series=len(catalog), frames=sum(g["frames"] for g in catalog.values()), sr=len(sr_docs), token=token)


@lru_cache(maxsize=2)
def _index(path, identity):
    return json.loads(path.read_bytes())


def load():
    path = home() / "catalog.json"
    if not path.exists():
        return {"root": "", "token": "no-images-indexed", "catalog": {}, "sr": []}
    if os.getenv("MEDCARE_VM_CONFIG"):
        from .gateway import verify
        verify(path)
    st = path.stat()
    db = _index(path, (st.st_ino, st.st_mtime_ns, st.st_size))
    env_prof = os.getenv("MEDCARE_PROFILE")
    if env_prof is not None and env_prof != "":
        from . import profiles as prof_mod
        want = prof_mod.validate_slug(env_prof)
        if db.get("profile") != want:
            raise ValueError(f"imaging catalog profile mismatch: expected {want!r}, got {db.get('profile')!r}")
    elif os.getenv("MEDCARE_PATIENT_DIR") and db.get("profile") is not None:
        from . import profiles as prof_mod, sync
        eff_p, _ = prof_mod.resolve_profile(sync.patient_root(os.getenv("MEDCARE_PATIENT_DIR")), None)
        if db.get("profile") != eff_p:
            raise ValueError(f"imaging catalog profile mismatch: expected {eff_p!r}, got {db.get('profile')!r}")
    return db


def catalog(offset=0):
    db = load()
    groups = [{k: v for k, v in g.items() if k != "rows"} for g in db["catalog"].values()]
    groups.sort(key=lambda x: (x["study_date"], x["study"], x["series_number"], x["series"]))
    if offset < 0:
        raise ValueError("invalid offset")
    return dict(token=db["token"], total=len(groups), sr_count=len(db.get("sr", [])), series=groups[offset:offset + 25])


def _fg_item(d, seq_name: str, frame_idx: int = 0):
    pfg = d.get("PerFrameFunctionalGroupsSequence")
    if pfg and 0 <= frame_idx < len(pfg) and seq_name in pfg[frame_idx]:
        seq = pfg[frame_idx][seq_name]
        if len(seq):
            return seq[0]
    sfg = d.get("SharedFunctionalGroupsSequence")
    if sfg and len(sfg) and seq_name in sfg[0]:
        seq = sfg[0][seq_name]
        if len(seq):
            return seq[0]
    return None


def modality_values(data, index=0, allow_burned_in=False):
    d = pydicom.dcmread(io.BytesIO(data))
    image = pixel_array(d, index=index)
    if d.PhotometricInterpretation not in ("MONOCHROME1", "MONOCHROME2") or image.ndim != 2:
        raise ValueError("only grayscale supported for physical LUT quantification; use frame/roi for RGB/Ultrasound/VR")
    if d.get("BurnedInAnnotation") == "YES" and not allow_burned_in:
        raise ValueError("embedded annotations present; quantitative LUT disabled on burned-in captures")
    if d.get("PerFrameFunctionalGroupsSequence") or d.get("SharedFunctionalGroupsSequence"):
        pvt = _fg_item(d, "PixelValueTransformationSequence", index)
        slope = float(pvt.get("RescaleSlope", 1.0)) if pvt is not None else float(d.get("RescaleSlope", 1.0))
        inter = float(pvt.get("RescaleIntercept", 0.0)) if pvt is not None else float(d.get("RescaleIntercept", 0.0))
        a = image.astype(float) * slope + inter
    else:
        a = apply_modality_lut(image, d).astype(float)
    if not np.isfinite(a).all():
        raise ValueError("invalid pixels")
    return d, a


def window_uint8(a, center, width, invert=False):
    if not np.isfinite([width, center]).all() or width < 1:
        raise ValueError("bad window")
    y = (a > center - 0.5).astype(float) if width == 1 else np.clip((a - (center - 0.5)) / (width - 1) + 0.5, 0, 1)
    if invert:
        y = 1 - y
    return np.rint(y * 255).astype("uint8")


def render(data, index, center=None, width=None, redact_banner_pct=None):
    d = pydicom.dcmread(io.BytesIO(data))
    photo = str(d.get("PhotometricInterpretation", "MONOCHROME2")).strip().upper()
    burned = str(d.get("BurnedInAnnotation", "")).strip().upper() == "YES"
    eff_redact = float(redact_banner_pct) if redact_banner_pct is not None else (0.10 if burned else 0.0)
    eff_redact = max(0.0, min(eff_redact, 0.35))

    # Color modalities: Color Doppler Ultrasound (US), Echocardiography, EUS, Endoscopy, PET fusion, 3D VR captures
    if photo in ("RGB", "YBR_FULL", "YBR_FULL_422", "YBR_PARTIAL_420", "YBR_ICT", "YBR_RCT", "PALETTE COLOR"):
        arr = pixel_array(d, index=index)
        if photo == "PALETTE COLOR":
            arr = apply_color_lut(arr, d)
        elif photo.startswith("YBR"):
            arr = convert_color_space(arr, photo, "RGB")
        if arr.dtype != np.uint8:
            hi = float(arr.max()) if arr.size else 1.0
            arr = np.clip(arr.astype(float) / max(hi, 1.0) * 255.0, 0, 255).astype(np.uint8)
        arr = arr.copy()
        if eff_redact > 0 and arr.shape[0] > 16:
            arr[:int(round(arr.shape[0] * eff_redact)), ...] = 0
        meta = dict(mode=f"native_color ({photo})", center=None, width=None)
        if eff_redact > 0:
            meta["burned_in_redacted_top_pct"] = round(eff_redact * 100.0, 1)
        return Image.fromarray(arr, mode="RGB"), meta

    # 2D Grayscale modalities (CT, MR, DX, CR, XA, RF, Monochrome US)
    _, a = modality_values(data, index, allow_burned_in=True)
    if (center is None) != (width is None):
        raise ValueError("window requires center and width")
    if eff_redact > 0 and a.shape[0] > 16:
        cut_r = int(round(a.shape[0] * eff_redact))
    else:
        cut_r = 0
    mode = "manual"
    if width is None:
        center, width = first(d.get("WindowCenter")), first(d.get("WindowWidth"))
        if center is None or width is None:
            voi = _fg_item(d, "FrameVOILUTSequence", index)
            if voi is not None:
                center, width = first(voi.get("WindowCenter")), first(voi.get("WindowWidth"))
        mode = "DICOM LINEAR"
        if center is None or width is None or d.get("VOILUTFunction", "LINEAR") != "LINEAR":
            roi_a = a[cut_r:, :] if cut_r > 0 else a
            low, high = np.percentile(roi_a, [0.5, 99.5])
            center, width = (low + high + 1) / 2, max(high - low + 1, 2)
            mode = "auto per-frame percentile"
    out = window_uint8(a, center, width, photo == "MONOCHROME1")
    if cut_r > 0:
        out[:cut_r, :] = 0
    meta = dict(mode=mode, center=float(center), width=float(width))
    if cut_r > 0:
        meta["burned_in_redacted_top_pct"] = round(eff_redact * 100.0, 1)
    return Image.fromarray(out), meta


def logdb():
    return sqlite3.connect(home() / "display.sqlite", timeout=20)


def log(token, series, mode, frames):
    with logdb() as c:
        c.execute("CREATE TABLE IF NOT EXISTS views(token,series,mode,frame,PRIMARY KEY(token,series,mode,frame))")
        c.executemany("INSERT OR IGNORE INTO views VALUES (?,?,?,?)",
                      [(token, series, mode, i) for i in frames])


def coverage(token, series):
    db = load()
    if token != db["token"]:
        raise ValueError("catalog changed")
    n = db["catalog"][series]["frames"]
    log(token, series, "preview", [])
    with logdb() as c:
        rows = c.execute("SELECT mode,frame FROM views WHERE token=? AND series=?", (token, series)).fetchall()
    seen = {f for _, f in rows}
    return dict(total=n, preview=sum(m == "preview" for m, _ in rows),
                full=sum(m == "full" for m, _ in rows), unrendered=n - len(seen),
                first_unrendered=next((i for i in range(1, n + 1) if i not in seen), None),
                meaning="rendered locally, not proof of review or diagnosis")


def view(token, series, start, count=1, center=None, width=None, preview=False,
         overlay_masks=None, overlay_task="auto", overlay_alpha=0.22, overlay_series=""):
    db = load()
    if token != db["token"]:
        raise ValueError("stale index")
    group = db["catalog"][series]
    if not 1 <= count <= (16 if preview else 1) or start < 1 or start + count - 1 > group["frames"]:
        raise ValueError("invalid frame range")
    frames = []
    mode = "preview" if preview else "full"
    if preview:
        canvas = Image.new("L", (min(count, 4) * 320, ((count + 3) // 4) * 344))
        draw = ImageDraw.Draw(canvas)
    base = 1
    for row in group["rows"]:
        end = base + row["count"]
        if end > start and base < start + count:
            data = checked(Path(db["root"]), row)
            for i in range(max(base, start), min(end, start + count)):
                pic, window = render(data, i - base, center, width)
                fmeta = dict(number=i, source=row["sha256"], frame_in_file=i - base + 1,
                    instance=row["instance"], position_mm=row["position"], spacing_mm=row["spacing"],
                    matrix=row["size"], window=window)
                if preview:
                    if pic.mode == "RGB" and canvas.mode != "RGB":
                        canvas = canvas.convert("RGB")
                        draw = ImageDraw.Draw(canvas)
                    pic.thumbnail((320, 320))
                    x, y = (i - start) % 4 * 320, (i - start) // 4 * 344
                    canvas.paste(pic.convert(canvas.mode), (x, y))
                    lbl_fill = (255, 255, 255) if canvas.mode == "RGB" else 255
                    draw.text((x + 4, y + 321), str(i), fill=lbl_fill, font_size=18)
                else:
                    if overlay_masks:
                        from . import compute3d
                        p_grid = compute3d.slice_lps_grid(group, row)
                        pic, ovs = compute3d.render_mask_overlays(
                            pic, p_grid, token, series, overlay_masks,
                            overlay_task=overlay_task, overlay_alpha=overlay_alpha, overlay_series=overlay_series,
                        )
                        fmeta["overlays"] = ovs
                        fmeta["overlay_warning"] = "Algorithmic 3D mask contour/fill overlay for anatomical orientation only; verify surgical planes on native unmasked slices."
                    canvas = pic
                frames.append(fmeta)
        base = end
        if base >= start + count:
            break
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    log(token, series, mode, [x["number"] for x in frames])
    if len(frames) != count:
        raise ValueError("incomplete range")
    return dict(token=token, series=series, mode=mode, order=group["order"], frames=frames), buf.getvalue()
