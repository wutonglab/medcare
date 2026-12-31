"""Reviewed text-only patient record validation, local folder snapshot & optional private Git sync."""
import csv, datetime, hashlib, io, json, os, re, subprocess, tempfile
from pathlib import Path

TRACKED = {
    "records/labs/results.csv",
    "records/timeline.md",
    "records/followup/README.md",
    "imaging/index.csv",
    "imaging/reports.md",
}
OPTIONAL_STRUCTURED = {
    "records/labs/supplement.csv",
    "records/medications.csv",
    "records/vitals_io.csv",
    "records/exams.csv",
    "records/events.csv",
    "records/pathology.csv",
    "records/molecular.csv",
    "records/microbiology.csv",
}
LAB_HEADERS = (
    ["date", "panel", "test", "unit", "result_as_recorded", "review", "source", "locator"],
    ["date", "panel", "test", "unit", "result_as_recorded", "review", "source", "handoff_line"],
    ["date", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"],
    ["date", "sample_time", "specimen", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"],
    ["date", "sample_time", "report_time", "specimen", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"],
    ["date", "sample_time", "issued_at", "specimen", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"],
)
MED_HEADER = ["drug_name", "active_ingredients", "dose", "frequency", "route", "start_date", "end_date", "status", "perioperative_note", "source", "review"]
VITALS_HEADER = ["date", "time", "category", "item", "value_as_recorded", "unit", "recording_mode", "source", "review"]
EXAMS_HEADER = ["date", "exam_type", "key_metrics", "conclusion_verbatim", "report_id", "review"]
EVENTS_HEADER = ["date", "time", "event_type", "title", "details", "source", "review"]
PATHOLOGY_HEADER = ["date", "specimen_type", "tumor_site", "histology", "tumor_size_mm", "pT", "positive_ln", "examined_ln", "pM", "min_margin_mm", "margin_detail", "lvi", "pni_invasion", "ihc_markers", "source", "review"]
MOLECULAR_HEADER = ["date", "assay", "gene_or_biomarker", "variant", "classification", "vaf_or_tmb", "source", "review"]
MICRO_HEADER = ["date", "specimen", "organism", "colony_count", "antibiotic", "susceptibility", "mic", "source", "review"]
SECRET_RE = re.compile(
    r"(?i)(BEGIN .*PRIVATE KEY|gh[pousr]_\w{20}|github_pat_|sk-[a-zA-Z0-9_-]{20}|(?<!\d)\d{17}[\dx](?!\d)|(?<!\d)1[3-9]\d{9}(?!\d))"
)


def patient_root(path=None, *, expected_root_id: tuple[int, int] | None = None):
    env_pdir = os.environ.get("MEDCARE_PATIENT_DIR")
    target = path or env_pdir
    if not target:
        raise ValueError("patient directory required (pass path or set MEDCARE_PATIENT_DIR)")
    p = Path(target)
    if p.is_symlink():
        raise ValueError(f"symlink forbidden in patient records: {p}")
    eff_exp_id = expected_root_id
    if eff_exp_id is None:
        exp_env = os.environ.get("MEDCARE_EXPECTED_ROOT_ID", "").strip()
        if exp_env and (path is None or (env_pdir and str(p.resolve(strict=False)) == str(Path(env_pdir).resolve(strict=False)))):
            d_s, sep, i_s = exp_env.partition(":")
            if not sep:
                raise ValueError("malformed MEDCARE_EXPECTED_ROOT_ID")
            eff_exp_id = (int(d_s), int(i_s))
    st0 = os.lstat(p)
    if not os.path.isdir(p) or os.path.islink(p):
        raise ValueError(f"patient directory missing or symlink: {p}")
    if eff_exp_id is not None and (st0.st_dev, st0.st_ino) != eff_exp_id:
        raise ValueError(f"patient workspace root identity changed during operation: {p}")
    resolved = p.resolve(strict=True)
    if eff_exp_id is not None:
        st1 = os.lstat(resolved)
        if (st1.st_dev, st1.st_ino) != eff_exp_id:
            raise ValueError(f"patient workspace root identity changed after resolve: {resolved}")
    return resolved


def allowed(path):
    return (path in TRACKED or path in OPTIONAL_STRUCTURED or
            bool(re.fullmatch(r"records/updates/\d{4}-\d\d-\d\d-[a-z0-9_-]{1,64}\.(md|csv)", path)))


def snapshot_eligible(path):
    return (allowed(path) or
            bool(re.fullmatch(r"records/source/[a-zA-Z0-9_-]{1,64}\.(md|csv)", path)))


def git(root, *args):
    return subprocess.check_output(["git", "-c", "core.quotepath=false", *args], cwd=root)


def head(root):
    return git(root, "rev-parse", "HEAD").decode().strip()


def docs_in_git(root, commit, prefix=""):
    out = []
    for p in git(root, "ls-tree", "-r", "-z", "--name-only", commit).decode("utf-8").split("\0"):
        if not p:
            continue
        if prefix:
            if not p.startswith(prefix):
                continue
            rel = p[len(prefix):]
        else:
            rel = p
        if snapshot_eligible(rel):
            out.append(rel)
    return out


def docs_on_disk(root):
    p_root = Path(root)
    if p_root.is_symlink():
        raise ValueError(f"symlink forbidden in patient records: {p_root}")
    root = p_root.resolve(strict=True)
    found = []
    for base in ("records", "imaging"):
        sub = root / base
        if sub.is_symlink():
            raise ValueError(f"symlink forbidden in patient records: {sub}")
        if not sub.is_dir():
            continue
        for p in sorted(sub.rglob("*")):
            if p.is_symlink():
                raise ValueError(f"symlink forbidden in patient records: {p}")
            if p.is_file():
                if not p.resolve(strict=True).is_relative_to(root):
                    raise ValueError(f"record path escapes root: {p}")
                rel = p.relative_to(root).as_posix()
                if snapshot_eligible(rel):
                    found.append(rel)
    return sorted(found)


def validate(path, data):
    if not allowed(path) or not data or len(data) > 4_000_000 or b"\0" in data or data[128:132] == b"DICM":
        raise ValueError(f"only approved text paths allowed: {path}")
    s = data.decode("utf-8")
    if SECRET_RE.search(s):
        raise ValueError(f"possible credential, phone or identity number in {path}")
    if path.endswith(".csv"):
        lines = list(csv.reader(io.StringIO(s), strict=True))
        if not lines or not lines[0] or any(len(x) != len(lines[0]) for x in lines):
            raise ValueError(f"malformed CSV: {path}")
        if path == "records/labs/results.csv":
            if lines[0] not in LAB_HEADERS:
                raise ValueError("preserve approved 8-, 9-, or 11-column lab header")
            hdr = lines[0]
            req_cols = [hdr.index(k) for k in ("test", "unit", "result_as_recorded", "review", "source")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete lab evidence (test, unit, result, review, source required)")
        elif path == "records/labs/supplement.csv":
            req = {"date", "test", "unit", "result_as_recorded", "review", "source"}
            if not req.issubset(set(lines[0])):
                raise ValueError("supplement.csv missing required lab columns")
            d_idx = lines[0].index("date")
            req_cols = [lines[0].index(k) for k in ("test", "unit", "result_as_recorded", "review", "source")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[d_idx])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete supplement lab row")
        elif path == "records/medications.csv":
            if lines[0] != MED_HEADER:
                raise ValueError(f"preserve medications.csv header: {','.join(MED_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("drug_name", "status", "source", "review")]
            for record in lines[1:]:
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete medication row")
        elif path == "records/vitals_io.csv":
            if lines[0] != VITALS_HEADER:
                raise ValueError(f"preserve vitals_io.csv header: {','.join(VITALS_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "item", "value_as_recorded", "recording_mode", "source", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete vitals/IO row")
        elif path == "records/exams.csv":
            if lines[0] != EXAMS_HEADER:
                raise ValueError(f"preserve exams.csv header: {','.join(EXAMS_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "exam_type", "conclusion_verbatim", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete specialist exam row")
        elif path == "records/events.csv":
            if lines[0] != EVENTS_HEADER:
                raise ValueError(f"preserve events.csv header: {','.join(EVENTS_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "event_type", "title", "source", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete clinical event row")
        elif path == "records/pathology.csv":
            if lines[0] != PATHOLOGY_HEADER:
                raise ValueError(f"preserve pathology.csv header: {','.join(PATHOLOGY_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "specimen_type", "tumor_site", "histology", "source", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete pathology row")
        elif path == "records/molecular.csv":
            if lines[0] != MOLECULAR_HEADER:
                raise ValueError(f"preserve molecular.csv header: {','.join(MOLECULAR_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "gene_or_biomarker", "variant", "source", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete molecular row")
        elif path == "records/microbiology.csv":
            if lines[0] != MICRO_HEADER:
                raise ValueError(f"preserve microbiology.csv header: {','.join(MICRO_HEADER)}")
            req_cols = [lines[0].index(k) for k in ("date", "specimen", "organism", "source", "review")]
            for record in lines[1:]:
                datetime.date.fromisoformat(record[0])
                if any(not record[i].strip() for i in req_cols):
                    raise ValueError("incomplete microbiology row")


def check_remote(root, expected_repo=None):
    repo = expected_repo or os.environ.get("MEDCARE_EXPECTED_REMOTE", "").strip()
    if not repo:
        raise ValueError("MEDCARE_EXPECTED_REMOTE (<owner>/<repo>) required for remote Git sync")
    urls = [git(root, "remote", "get-url", *option, "--all", "origin").decode().strip()
            for option in ([], ["--push"])]
    if any(url not in {f"git@github.com:{repo}.git", f"https://github.com/{repo}.git",
                       f"https://github.com/{repo}"} for url in urls):
        raise ValueError("unexpected remote")
    if subprocess.check_output(["gh", "api", "--hostname", "github.com", "repos/" + repo,
       "--jq", '.full_name + " " + (.private|tostring)']).decode().strip() != repo + " true":
        raise ValueError("private GitHub repository required for patient records")


def fetch(root, expected_repo=None):
    check_remote(root, expected_repo)
    if git(root, "branch", "--show-current").strip() != b"main":
        raise ValueError("main branch required")
    git(root, "fetch", "--no-tags", "origin", "refs/heads/main")
    return git(root, "rev-parse", "FETCH_HEAD").decode().strip()


def pull(root, expected_repo=None):
    root = patient_root(root)
    if git(root, "status", "--porcelain", "-z"):
        raise ValueError("dirty checkout: review or preserve edits first")
    remote = fetch(root, expected_repo)
    git(root, "merge", "--ff-only", remote)
    if head(root) != remote:
        raise ValueError("local commits not published")
    return head(root)


def _canonical_repo_subpath(path: str, registered_roots: set[str]) -> tuple[str | None, str | None]:
    if path == "profiles.json":
        return "manifest", "profiles.json"
    if allowed(path) or (path == "records/updates/.gitkeep" and "." in registered_roots):
        return "record", path
    for r in sorted(x for x in registered_roots if x != "."):
        if path.startswith(r + "/"):
            sub = path[len(r) + 1:]
            if allowed(sub) or sub == "records/updates/.gitkeep":
                return "record", sub
    return None, None


def inspect(root, base, tree, show=False):
    from . import profiles as prof_mod
    changes = git(root, "diff", "--no-renames", "--name-status", "-z", base, tree).decode().split("\0")[:-1]
    if not changes:
        raise ValueError("no changes")
    manifest = prof_mod.load_manifest_from_git_tree(root, tree, reject_untracked_disk_manifest=False)
    registered_roots = {e["root"] for e in manifest["profiles"].values()}
    for status, path in zip(changes[::2], changes[1::2], strict=True):
        kind, sub = _canonical_repo_subpath(path, registered_roots)
        if status not in ("A", "M") or kind is None:
            raise ValueError(f"unexpected path, deletion or rename: {path}")
        if not git(root, "ls-tree", "-z", tree, "--", path).startswith(b"100644 blob "):
            raise ValueError("regular non-executable text only")
        blob = git(root, "show", tree + ":" + path)
        if kind == "manifest":
            continue
        if sub == "records/updates/.gitkeep":
            if blob:
                raise ValueError("non-empty .gitkeep forbidden")
        else:
            validate(sub, blob)
    if show:
        print(git(root, "diff", "--no-ext-diff", "--no-textconv", base, tree).decode())
    return hashlib.sha256((base + ":" + tree).encode()).hexdigest()


def review(root, paths, expected_repo=None):
    from . import profiles as prof_mod
    root = patient_root(root)
    remote = fetch(root, expected_repo)
    if remote != head(root):
        if git(root, "status", "--porcelain", "-z") or git(root, "rev-list", "--parents", "-1", "HEAD").decode().split()[1:] != [remote]:
            raise ValueError("diverged or edited: preserve and reconcile locally, never force")
        return inspect(root, remote, git(root, "rev-parse", "HEAD^{tree}").decode().strip(), True)
    if not paths:
        raise ValueError("explicit approved record paths required")
    for p in paths:
        prof_mod.assert_no_symlinks_in_relpath(root, p)
    if "profiles.json" in paths or (root / "profiles.json").exists() or (root / "profiles.json").is_symlink():
        manifest = prof_mod.load_manifest(root)
    else:
        manifest = prof_mod.load_manifest_from_git_tree(root, head(root))
    registered_roots = {e["root"] for e in manifest["profiles"].values()}
    if not all(_canonical_repo_subpath(p, registered_roots)[0] is not None for p in paths):
        raise ValueError("explicit approved record paths required")
    git(root, "add", "--", *paths)
    return inspect(root, remote, git(root, "write-tree").decode().strip(), True)


def push(root, approval, expected_repo=None, message="Update reviewed patient records"):
    root = patient_root(root)
    remote = fetch(root, expected_repo)
    if head(root) == remote:
        tree = git(root, "write-tree").decode().strip()
        if approval != inspect(root, remote, tree):
            raise ValueError("content changed after review")
        git(root, "commit", "-m", message)
    if git(root, "rev-list", "--parents", "-1", "HEAD").decode().split()[1:] != [remote]:
        raise ValueError("diverged; no push")
    commit = head(root)
    if approval != inspect(root, remote, git(root, "rev-parse", commit + "^{tree}").decode().strip()):
        raise ValueError("unreviewed commit")
    check_remote(root, expected_repo)
    git(root, "push", "--no-follow-tags", "origin", commit + ":refs/heads/main")
    if fetch(root, expected_repo) != commit:
        raise RuntimeError("remote advanced, verify manually")
    return commit


def _docs_from_dir_fd(prof_fd: int) -> dict[str, bytes]:
    import errno, stat
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    blobs: dict[str, bytes] = {}

    def _walk_sub(cur_dfd: int, rel_prefix: str) -> None:
        os.lseek(cur_dfd, 0, os.SEEK_SET)
        with os.scandir(cur_dfd) as it:
            entries = sorted(it, key=lambda e: e.name)
        for ent in entries:
            rel = f"{rel_prefix}/{ent.name}"
            if ent.is_symlink():
                raise ValueError(f"symlink forbidden in patient records: {rel}")
            if ent.is_dir(follow_symlinks=False):
                sfd = os.open(ent.name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_dfd)
                try:
                    _walk_sub(sfd, rel)
                finally:
                    os.close(sfd)
            elif ent.is_file(follow_symlinks=False) and snapshot_eligible(rel):
                ffd = os.open(ent.name, os.O_RDONLY | o_nofollow, dir_fd=cur_dfd)
                try:
                    st = os.fstat(ffd)
                    if not stat.S_ISREG(st.st_mode):
                        raise ValueError(f"non-regular file forbidden in patient records: {rel}")
                    chunks, rem = [], st.st_size
                    while rem > 0:
                        b = os.read(ffd, min(65536, rem))
                        if not b:
                            break
                        chunks.append(b)
                        rem -= len(b)
                    blobs[rel] = b"".join(chunks)
                finally:
                    os.close(ffd)

    for base in ("records", "imaging"):
        try:
            bfd = os.open(base, os.O_RDONLY | o_dir | o_nofollow, dir_fd=prof_fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f"symlink or non-directory forbidden in patient records: {base}") from exc
            raise
        try:
            _walk_sub(bfd, base)
        finally:
            os.close(bfd)
    return dict(sorted(blobs.items()))


def publish_snapshot(
    root,
    dest,
    strict_git=False,
    expected_repo=None,
    profile: str | None = None,
    *,
    expected_root_id: tuple[int, int] | None = None,
    prof_fd: int | None = None,
    state_fd: int | None = None,
):
    from . import profiles as prof_mod
    repo_root = patient_root(root, expected_root_id=expected_root_id)
    raw_dest = Path(dest)
    if raw_dest.is_symlink() or raw_dest.parent.is_symlink():
        raise ValueError(f"symlink forbidden for snapshot destination: {dest}")
    dest = raw_dest.resolve()
    if state_fd is None:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if strict_git:
        commit = head(repo_root)
        if fetch(repo_root, expected_repo) != commit or git(repo_root, "status", "--porcelain", "-z"):
            raise ValueError("require clean main equal to private origin")
        eff_profile, rel_root = prof_mod.resolve_profile_in_git(
            repo_root, commit, profile, reject_untracked_disk_manifest=True
        )
        rel_prefix = "" if rel_root == "." else (rel_root + "/")
        paths = docs_in_git(repo_root, commit, prefix=rel_prefix)
        if not TRACKED.issubset(paths):
            raise ValueError("incomplete core record set")
        records = {}
        for p in paths:
            git_p = rel_prefix + p
            if not git(repo_root, "ls-tree", "-z", commit, "--", git_p).startswith(b"100644 blob "):
                raise ValueError("not regular Git object")
            blob = git(repo_root, "show", commit + ":" + git_p)
            if allowed(p):
                validate(p, blob)
            else:
                s = blob.decode("utf-8")
                if b"\0" in blob or SECRET_RE.search(s):
                    raise ValueError(f"unsafe snapshot file: {p}")
            records[p] = blob.decode("utf-8")
    else:
        eff_profile, pdir = prof_mod.resolve_profile(repo_root, profile)
        rel_root = "." if pdir == repo_root else pdir.relative_to(repo_root).as_posix()
        if prof_fd is not None:
            st_p = os.lstat(pdir)
            st_fd = os.fstat(prof_fd)
            if (st_p.st_dev, st_p.st_ino) != (st_fd.st_dev, st_fd.st_ino):
                raise ValueError(f"profile directory identity changed during snapshot: {pdir}")
            raw_blobs = _docs_from_dir_fd(prof_fd)
            paths = list(raw_blobs.keys())
        else:
            paths = docs_on_disk(pdir)
            raw_blobs = None
        if not TRACKED.issubset(paths):
            missing = sorted(TRACKED - set(paths))
            raise ValueError(f"missing required patient record files: {missing}")
        records = {}
        h = hashlib.sha256()
        for p in paths:
            blob = raw_blobs[p] if raw_blobs is not None else prof_mod.assert_no_symlinks_in_relpath(pdir, p).read_bytes()
            if allowed(p):
                validate(p, blob)
            else:
                s = blob.decode("utf-8")
                if b"\0" in blob or SECRET_RE.search(s):
                    raise ValueError(f"unsafe snapshot file: {p}")
            records[p] = blob.decode("utf-8")
            h.update(p.encode() + b"\0" + blob + b"\0")
        commit = "local-" + h.hexdigest()[:34]
        if (repo_root / ".git").exists() and not (repo_root / ".git").is_symlink():
            try:
                if expected_root_id is not None:
                    prof_mod.verify_dir_identity(repo_root, expected_root_id)
                if not git(repo_root, "status", "--porcelain", "-z"):
                    git_commit = head(repo_root)
                    g_prof, g_rel_root = prof_mod.resolve_profile_in_git(
                        repo_root, git_commit, profile, reject_untracked_disk_manifest=True
                    )
                    g_prefix = "" if g_rel_root == "." else (g_rel_root + "/")
                    g_paths = docs_in_git(repo_root, git_commit, prefix=g_prefix)
                    if g_prof == eff_profile and g_rel_root == rel_root and g_paths == paths:
                        g_recs = {
                            p: git(repo_root, "show", git_commit + ":" + g_prefix + p).decode("utf-8")
                            for p in g_paths
                        }
                        if g_recs == records:
                            commit = git_commit
            except Exception:
                pass
    payload = {"commit": commit, "files": records}
    if eff_profile is not None:
        payload["profile"] = eff_profile
        payload["profile_root"] = rel_root
        payload["workspace_id"] = prof_mod.workspace_id_for(repo_root)
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if state_fd is not None:
        import secrets, stat
        try:
            st_parent = os.lstat(dest.parent)
        except OSError as exc:
            raise ValueError(f"state directory unavailable before writing snapshot: {dest.parent}") from exc
        if not stat.S_ISDIR(st_parent.st_mode):
            raise ValueError(f"symlink or non-directory state parent forbidden: {dest.parent}")
        st_sfd = os.fstat(state_fd)
        if (st_parent.st_dev, st_parent.st_ino) != (st_sfd.st_dev, st_sfd.st_ino):
            raise ValueError(f"state directory identity changed before writing snapshot: {dest.parent}")
        try:
            est = os.stat(dest.name, dir_fd=state_fd, follow_symlinks=False)
            if not stat.S_ISREG(est.st_mode):
                raise ValueError(f"symlink or non-regular snapshot target forbidden: {dest}")
        except FileNotFoundError:
            pass
        tmp_n = f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        tfd = os.open(tmp_n, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=state_fd)
        try:
            os.fchmod(tfd, 0o600)
            mv = memoryview(payload_bytes)
            while mv:
                mv = mv[os.write(tfd, mv):]
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            os.replace(tmp_n, dest.name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
            os.fsync(state_fd)
        except BaseException:
            if tfd >= 0:
                os.close(tfd)
            try:
                os.unlink(tmp_n, dir_fd=state_fd)
            except FileNotFoundError:
                pass
            raise
    else:
        with tempfile.NamedTemporaryFile(dir=dest.parent, mode="wb", delete=False) as f:
            f.write(payload_bytes)
        os.chmod(f.name, 0o600)
        os.replace(f.name, dest)
    out = dict(commit=commit, files=len(paths), snapshot=str(dest))
    if eff_profile is not None:
        out["profile"] = eff_profile
    return out
