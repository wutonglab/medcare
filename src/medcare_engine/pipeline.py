"""Local-only DICOM audit and explicit, verified ingestion (supports DICOMDIR discs and raw study folders)."""
import argparse, base64, errno, hashlib, io, json, os, stat, urllib.request
from pathlib import Path
from collections import Counter

URL = "http://127.0.0.1:18042"
LOCAL = Path(os.environ.get("MEDCARE_PACS_PRIVATE", Path.home() / ".local/share/medcare-pacs"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("PACS redirect refused")


def api(path, data=None, accept="*/*"):
    conf = json.loads((LOCAL / "config.json").read_text())
    token = base64.b64encode(("local:" + conf["RegisteredUsers"]["local"]).encode()).decode()
    req = urllib.request.Request(URL + path, data, {
        "Authorization": "Basic " + token, "Accept": accept, **({"Content-Type": "application/dicom"} if data is not None else {})})
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=120) as r:
        return r.read()


def probe():
    from urllib.error import HTTPError
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(URL + "/system", timeout=3)
    except HTTPError as exc:
        if exc.code != 401:
            raise
    else:
        raise RuntimeError("Authentication missing")
    version = json.loads(api("/system"))["Version"]
    if not isinstance(json.loads(api("/dicom-web/studies?limit=1")), list):
        raise RuntimeError("QIDO unavailable")
    if b"<html" not in api("/ohif/").lower():
        raise RuntimeError("OHIF unavailable")
    print("Orthanc", version, "auth/QIDO/OHIF OK")


def _bval(ds):
    el = ds.get((0x0018, 0x9087)) or ds.get((0x0019, 0x100c))
    if el is None or el.value in (None, ""):
        return ""
    v = el.value[0] if isinstance(el.value, (list, tuple)) or type(el.value).__name__ == "MultiValue" else el.value
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else str(f)
    except (TypeError, ValueError):
        return ""


def _parse_dicomdir_in_memory(directory) -> tuple[set[str], dict[str, tuple[str, ...]]]:
    refs: set[str] = set()
    for record in directory.DirectoryRecordSequence:
        if "ReferencedFileID" in record:
            parts = record.ReferencedFileID
            if isinstance(parts, str):
                parts = [parts]
            if not parts or any(v in ("", ".", "..") or "/" in v or "\\" in v for v in parts):
                raise ValueError("unsafe reference")
            name = "/".join(parts)
            if name in refs:
                raise ValueError("duplicate directory entry")
            refs.add(name)
    if not refs:
        raise ValueError("missing or unsafe references")
    by_off = {int(getattr(r, "seq_item_tell", 0)): r for r in directory.DirectoryRecordSequence}
    expected: dict[str, tuple[str, ...]] = {}
    seen_offs: set[int] = set()

    def _walk_rec(off: int, ctx: dict[str, str]) -> None:
        while off:
            if off in seen_offs or off not in by_off:
                raise ValueError("corrupt directory offset")
            seen_offs.add(off)
            rec = by_off[off]
            sub = dict(ctx)
            if "PatientID" in rec:
                sub["pid"] = str(rec.PatientID)
            if "StudyInstanceUID" in rec:
                sub["study"] = str(rec.StudyInstanceUID)
            if "SeriesInstanceUID" in rec:
                sub["series"] = str(rec.SeriesInstanceUID)
            if int(getattr(rec, "RecordInUseFlag", 1)) != 0 and "ReferencedFileID" in rec:
                parts = rec.ReferencedFileID
                rel = "/".join([parts] if isinstance(parts, str) else list(parts))
                expected[rel] = (
                    str(rec.ReferencedSOPInstanceUIDInFile),
                    str(rec.ReferencedSOPClassUIDInFile),
                    str(rec.ReferencedTransferSyntaxUIDInFile),
                    sub.get("study", ""),
                    sub.get("series", ""),
                    sub.get("pid", ""),
                )
            child_off = int(getattr(rec, "OffsetOfReferencedLowerLevelDirectoryEntity", 0) or 0)
            if child_off:
                _walk_rec(child_off, sub)
            off = int(getattr(rec, "OffsetOfTheNextDirectoryRecord", 0) or 0)

    first_off = int(getattr(directory, "OffsetOfTheFirstDirectoryRecordOfTheRootDirectoryEntity", 0) or 0)
    if first_off:
        _walk_rec(first_off, {})
    return refs, expected


def _list_disc_relpaths_at_fd(disc_fd: int) -> tuple[list[str], bool]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    relpaths: list[str] = []
    saw_symlink = False

    def _walk(cur_dfd: int, rel_prefix: str) -> None:
        nonlocal saw_symlink
        os.lseek(cur_dfd, 0, os.SEEK_SET)
        with os.scandir(cur_dfd) as it:
            entries = sorted(it, key=lambda e: e.name)
        for ent in entries:
            if ent.name.startswith("."):
                continue
            rel = f"{rel_prefix}/{ent.name}" if rel_prefix else ent.name
            if ent.is_symlink():
                saw_symlink = True
                continue
            if ent.is_dir(follow_symlinks=False):
                sfd = os.open(ent.name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_dfd)
                try:
                    _walk(sfd, rel)
                finally:
                    os.close(sfd)
            elif ent.is_file(follow_symlinks=False):
                relpaths.append(rel)

    _walk(disc_fd, "")
    return sorted(relpaths), saw_symlink


def _read_rel_bytes_at_fd(base_fd: int, rel_path: str) -> bytes:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative DICOM path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative DICOM path: {rel_path!r}")
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(base_fd)
    try:
        for seg in parts[:-1]:
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory in DICOM path: {rel_path}") from exc
                raise
            os.close(dfd)
            dfd = nfd
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden in DICOM path: {rel_path}") from exc
            raise
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular DICOM file: {rel_path}")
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
    finally:
        os.close(dfd)


def scan(root, allow_unindexed=False, *, raw_fd: int | None = None):
    import numpy as np
    import pydicom
    from pydicom.fileset import FileSet
    from pydicom.pixels import iter_pixels
    if raw_fd is not None:
        st_l = os.lstat(root)
        st_f = os.fstat(raw_fd)
        if not stat.S_ISDIR(st_l.st_mode) or (st_l.st_dev, st_l.st_ino) != (st_f.st_dev, st_f.st_ino):
            raise ValueError(f"raw DICOM directory identity changed during scan: {root}")
    root = Path(root).resolve(strict=True)
    if LOCAL.resolve().is_relative_to(root):
        raise ValueError("Separate the input and output directories")
    rows, issues, seen, people, positions = [], [], {}, set(), {}
    series_owner = {}
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)

    if raw_fd is not None:
        os.lseek(raw_fd, 0, os.SEEK_SET)
        with os.scandir(raw_fd) as it:
            raw_entries = [e for e in sorted(it, key=lambda e: e.name) if not e.name.startswith(".")]
        disc_names = [e.name for e in raw_entries]
    else:
        raw_entries = None
        disc_names = [d.name for d in sorted(root.iterdir()) if not d.name.startswith(".")]

    for idx_d, dname in enumerate(disc_names):
        disc = root / dname
        expected = {}
        refs, found = set(), set()
        files: dict[str, Path] = {}
        saw_symlink = False
        dfd: int | None = None

        if raw_entries is not None:
            ent = raw_entries[idx_d]
            if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
                issues.append("unexpected_root_entry")
                continue
            try:
                dfd = os.open(dname, os.O_RDONLY | o_dir | o_nofollow, dir_fd=raw_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    issues.append("unexpected_root_entry")
                    continue
                raise

        try:
            if dfd is not None:
                all_names, saw_symlink = _list_disc_relpaths_at_fd(dfd)
                names_set = set(all_names)
                if saw_symlink:
                    issues.append("symlink")
                has_dicomdir = "DICOMDIR" in names_set
            else:
                if disc.is_symlink() or not disc.is_dir():
                    issues.append("unexpected_root_entry")
                    continue
                def fail(e):
                    raise e
                for folder, dirs, names in os.walk(disc, onerror=fail):
                    dirs[:] = [dn for dn in dirs if not dn.startswith(".")]
                    for n in sorted(dirs + names):
                        if n.startswith("."):
                            continue
                        p = Path(folder) / n
                        if p.is_symlink():
                            saw_symlink = True
                            issues.append("symlink")
                        elif p.is_file():
                            files[p.relative_to(disc).as_posix()] = p
                all_names = sorted(files.keys())
                names_set = set(all_names)
                has_dicomdir = "DICOMDIR" in names_set

            if has_dicomdir or not allow_unindexed:
                try:
                    if not has_dicomdir:
                        raise ValueError("missing DICOMDIR")
                    if dfd is not None:
                        dd_bytes = _read_rel_bytes_at_fd(dfd, "DICOMDIR")
                        directory = pydicom.dcmread(io.BytesIO(dd_bytes))
                        del dd_bytes
                        refs, expected = _parse_dicomdir_in_memory(directory)
                        if not refs.issubset(names_set) or saw_symlink:
                            raise ValueError("missing or unsafe references")
                    else:
                        directory = pydicom.dcmread(disc / "DICOMDIR")
                        for record in directory.DirectoryRecordSequence:
                            if "ReferencedFileID" in record:
                                parts = record.ReferencedFileID
                                if isinstance(parts, str):
                                    parts = [parts]
                                if not parts or any(v in ("", ".", "..") or "/" in v or "\\" in v for v in parts):
                                    raise ValueError("unsafe reference")
                                name = "/".join(parts)
                                if name in refs:
                                    raise ValueError("duplicate directory entry")
                                refs.add(name)
                        if not refs or not refs.issubset(files) or any(p.is_symlink() for p in disc.rglob("*")):
                            raise ValueError("missing or unsafe references")
                        for entry in FileSet(directory):
                            rel = Path(entry.path).resolve(strict=True).relative_to(disc).as_posix()
                            expected[rel] = (
                                str(entry.SOPInstanceUID), str(entry.SOPClassUID),
                                str(entry.TransferSyntaxUID), str(entry.StudyInstanceUID),
                                str(entry.SeriesInstanceUID), str(entry.PatientID))
                    if set(expected) != refs:
                        raise ValueError("index count")
                except Exception as e:
                    issues.append("directory_" + type(e).__name__)

            for name in all_names:
                raw = _read_rel_bytes_at_fd(dfd, name) if dfd is not None else files[name].read_bytes()
                rel_from_root = f"{dname}/{name}"
                row = dict(path=rel_from_root, size=len(raw), sha256=digest(raw), kind="other")
                rows.append(row)
                if name == "DICOMDIR":
                    row["kind"] = "index"
                    raw = b""
                    continue
                is_candidate = (name in refs or name.upper().startswith("DICOM/") or
                                raw[128:132] == b"DICM" or Path(name).suffix.lower() in (".dcm", ".ima"))
                if not is_candidate:
                    raw = b""
                    continue
                try:
                    ds = pydicom.dcmread(io.BytesIO(raw))
                    raw = b""
                    uid = str(ds.SOPInstanceUID)
                    meta_uid = str(ds.file_meta.get("MediaStorageSOPInstanceUID", uid))
                    meta_cls = str(ds.file_meta.get("MediaStorageSOPClassUID", ds.SOPClassUID))
                    syntax = str(ds.file_meta.get("TransferSyntaxUID", pydicom.uid.ImplicitVRLittleEndian))
                    if not uid or uid != meta_uid or str(ds.SOPClassUID) != meta_cls:
                        raise ValueError("UID mismatch")
                    identity = (uid, str(ds.SOPClassUID), syntax,
                                str(ds.StudyInstanceUID), str(ds.SeriesInstanceUID), str(ds.PatientID))
                    if name in expected and identity != expected[name]:
                        issues.append("index_mismatch")
                        row["index_mismatch"] = True
                    if not all(pydicom.uid.UID(v).is_valid for v in identity[:5]):
                        raise ValueError("invalid UID")
                    if series_owner.setdefault(identity[4], identity[3]) != identity[3]:
                        issues.append("series_multiple_studies")
                    people.add((str(ds.PatientID), str(ds.get("PatientName", "")), str(ds.get("PatientBirthDate", "")), str(ds.get("IssuerOfPatientID", ""))))
                    row.update(uid=uid, study=str(ds.StudyInstanceUID), series=str(ds.SeriesInstanceUID),
                               modality=str(ds.Modality), syntax=syntax,
                               description=str(ds.get("SeriesDescription", "")), frames=0)
                    if not ds.PatientID or not row["study"] or not row["series"]:
                        raise ValueError("missing identity")
                    if any(k in ds for k in ("PixelData", "FloatPixelData", "DoubleFloatPixelData")):
                        row["frames"] = sum(1 for _ in iter_pixels(ds))
                        if row["frames"] != int(ds.get("NumberOfFrames", 1)):
                            raise ValueError("frame count")
                    elif "Image Storage" in ds.SOPClassUID.name or "Rows" in ds or "Columns" in ds:
                        raise ValueError("missing pixel data")
                    if row["frames"] == 1 and "ImagePositionPatient" in ds and "ImageOrientationPatient" in ds:
                        a = np.array(ds.ImageOrientationPatient, float)
                        z = float(np.dot(np.cross(a[:3], a[3:]), ds.ImagePositionPatient))
                        key = (row["series"], tuple(a), str(ds.get("TemporalPositionIdentifier", "")), str(ds.get("EchoNumbers", "")), _bval(ds))
                        positions.setdefault(key, set()).add(round(z, 3))
                    found.add(name)
                    row["kind"] = "instance"
                    if uid in seen:
                        row["kind"] = "duplicate" if seen[uid] == row["sha256"] else "conflict"
                        if row["kind"] == "conflict":
                            issues.append("uid_conflict")
                    seen[uid] = row["sha256"]
                    ds = None
                except Exception as e:
                    raw = b""
                    row.update(kind="failed", error=type(e).__name__)
                    issues.append("read_or_decode")
            if has_dicomdir or not allow_unindexed:
                for key, values in [("missing", refs - found), ("unindexed", found - refs)]:
                    if values:
                        issues.append(key)
                        rows.append(dict(kind=key, disc=dname, paths=sorted(values)))
        finally:
            if dfd is not None:
                os.close(dfd)
    if len(people) != 1 or not seen:
        issues.append("identity_or_empty")
    gaps = []
    for key, zs in positions.items():
        if len(zs) >= 4:
            steps = np.diff(sorted(zs))
            if max(steps) > 1.5 * np.median(steps):
                gaps.append(key[0])
    valid = [r for r in rows if r["kind"] == "instance"]
    summary = dict(discs=len(disc_names), files=sum("size" in r for r in rows),
        bytes=sum(r.get("size", 0) for r in rows), counts=dict(Counter(r["kind"] for r in rows)),
        studies=len({r["study"] for r in valid}), series=len({r["series"] for r in valid}),
        frames=sum(r["frames"] for r in valid), spacing_flags=len(gaps),
        mode="folder" if allow_unindexed else "dicomdir", errors=dict(Counter(issues)))
    inventory = {}
    for r in valid:
        group = inventory.setdefault(r["series"], dict(study=r["study"], modality=r["modality"],
            description=r["description"], instances=0, frames=0, spacing_review=r["series"] in gaps))
        group["instances"] += 1
        group["frames"] += r["frames"]
    per_disc = []
    for dname in disc_names:
        subset = [r for r in rows if r.get("path", "").startswith(dname + "/")]
        per_disc.append(dict(disc=dname, files=len(subset), bytes=sum(r["size"] for r in subset),
                             counts=dict(Counter(r["kind"] for r in subset))))
    summary["per_disc"] = per_disc
    return dict(summary=summary, series_inventory=inventory, rows=rows, spacing_review=gaps, identities=sorted(people))


def ingest(root, report, request=api):
    if report["summary"]["errors"]:
        raise ValueError("audit failed")
    for row in report["rows"]:
        if "sha256" in row:
            src = (root / row["path"]).resolve(strict=True)
            if not src.is_relative_to(root.resolve()) or digest(src.read_bytes()) != row["sha256"]:
                raise ValueError("preflight source mismatch")
    counts = Counter()
    for row in report["rows"]:
        if row["kind"] != "instance":
            continue
        path = (root / row["path"]).resolve(strict=True)
        if not path.is_relative_to(root.resolve()):
            raise ValueError("outside source")
        data = path.read_bytes()
        if digest(data) != row["sha256"]:
            raise ValueError("source changed")
        result = json.loads(request("/instances", data))
        if result["Status"] not in ("Success", "AlreadyStored"):
            raise RuntimeError("store failed")
        if digest(request("/instances/" + result["ID"] + "/file")) != row["sha256"]:
            raise RuntimeError("readback mismatch")
        counts[result["Status"]] += 1
    return dict(counts)


def reconcile(report, request=api):
    if report["summary"]["errors"]:
        raise ValueError("audit failed")
    wanted = {r["uid"]: r["sha256"] for r in report["rows"] if r["kind"] == "instance"}
    verified = set()
    for oid in json.loads(request("/instances")):
        base = "/instances/" + oid
        uid = json.loads(request(base))["MainDicomTags"]["SOPInstanceUID"]
        if uid not in wanted:
            continue
        if uid in verified or digest(request(base + "/file")) != wanted[uid]:
            raise RuntimeError("duplicate UID or byte mismatch")
        verified.add(uid)
    if len(verified) != len(wanted):
        raise RuntimeError("missing instances: " + str(len(wanted) - len(verified)))
    return {"verified": len(verified)}
