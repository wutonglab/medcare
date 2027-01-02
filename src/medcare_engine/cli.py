"""Unified CLI for MedCare: initialize a patient workspace, ingest/audit reports & DICOMs, wire up Orca/Devin/Codex/Claude."""
import argparse, asyncio, contextlib, errno, fcntl, json, os, re, secrets, shutil, stat, sys
from pathlib import Path
from . import __version__, clinical, intake_local, packs, plugin_loader, probe, profiles, site_config, sync, viewer
from .viewer import ENGINE_ROOT

AGENT_LOCK_FILENAME = ".medcare_agent.lock"

BUILTIN_SKILLS = (
    "medcare-autopilot",
    "medcare-onboarding",
    "medcare-pack-ops",
    "clinical-review",
    "medical-report-typesetting",
    "hospital-portal-intake",
)
AGENT_SKILL_SUBDIRS = {
    "devin": (".devin/skills",),
    "claude": (".claude/skills",),
    "cursor": (".cursor/skills",),
    "codex": (".codex/skills",),
    "orca": ("skills", ".devin/skills"),
}
_SOUL_PATIENT_RE = re.compile(r"当前患者数据目录\*\*：`([^`\r\n]+)`")


def _assert_owned_dir_stat(st: os.stat_result, label: str | Path) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"non-directory component in path: {label}")
    my_uid = os.geteuid()
    if st.st_uid not in (my_uid, 0):
        raise PermissionError(f"foreign directory ownership forbidden (uid={st.st_uid} != {my_uid}): {label}")
    if st.st_mode & 0o002:
        raise PermissionError(f"world-writable workspace directory forbidden: {label}")


def _open_pinned_dir_nofollow(
    raw_path: str | Path,
    *,
    mode: int = 0o700,
    forbid_inside_engine: bool = False,
) -> tuple[Path, int]:
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        raise ValueError(f"invalid directory path: {raw_path!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_path!r}")
    cand = p.resolve(strict=False)
    if cand == Path("/") or any(cand == Path(sp) or cand.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")):
        raise ValueError(f"unsafe system directory forbidden: {cand}")
    if forbid_inside_engine and cand.is_relative_to(ENGINE_ROOT):
        raise ValueError("create patient workspace outside the medcare program repository")

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(p.anchor, os.O_RDONLY | o_dir)
    cur_path = Path(p.anchor)
    try:
        for idx, part in enumerate(p.parts[1:]):
            next_label = cur_path / part
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc") and next_label.is_symlink():
                resolved_root = next_label.resolve(strict=True)
                next_fd = os.open(str(resolved_root), os.O_RDONLY | o_dir | o_nofollow)
                os.close(cur_fd)
                cur_fd = next_fd
                cur_path = resolved_root
                continue
            try:
                next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError(f"symlink or non-directory forbidden in path: {next_label}") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {next_label}") from exc
                raise
            ist = os.fstat(next_fd)
            if ist.st_uid not in (os.geteuid(), 0):
                os.close(next_fd)
                raise PermissionError(f"foreign ancestor directory ownership forbidden (uid={ist.st_uid}): {next_label}")
            if (ist.st_mode & 0o002) and not (ist.st_mode & stat.S_ISVTX):
                os.close(next_fd)
                raise PermissionError(f"non-sticky world-writable ancestor directory forbidden: {next_label}")
            os.close(cur_fd)
            cur_fd = next_fd
            cur_path = next_label

        st = os.fstat(cur_fd)
        _assert_owned_dir_stat(st, cur_path)
        proc_fd = Path(f"/proc/self/fd/{cur_fd}")
        canon = Path(os.readlink(proc_fd)) if proc_fd.exists() else cur_path.resolve(strict=True)
        if forbid_inside_engine and canon.is_relative_to(ENGINE_ROOT):
            raise ValueError("create patient workspace outside the medcare program repository")
        return canon, cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


@contextlib.contextmanager
def _pinned_dir_nofollow(raw_path: str | Path, *, mode: int = 0o700, forbid_inside_engine: bool = False):
    canon, fd = _open_pinned_dir_nofollow(raw_path, mode=mode, forbid_inside_engine=forbid_inside_engine)
    try:
        yield canon, fd
    finally:
        os.close(fd)


def _verify_pinned_root_identity(expected_path: Path, pinned_fd: int, expected_id: tuple[int, int]) -> None:
    st_fd = os.fstat(pinned_fd)
    if (st_fd.st_dev, st_fd.st_ino) != expected_id:
        raise ValueError(f"pinned workspace descriptor changed unexpectedly: {expected_path}")
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(expected_path.anchor, os.O_RDONLY | o_dir)
    cur_label = Path(expected_path.anchor)
    try:
        for idx, part in enumerate(expected_path.parts[1:]):
            cur_label = cur_label / part
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc") and cur_label.is_symlink():
                res_r = cur_label.resolve(strict=True)
                nfd = os.open(str(res_r), os.O_RDONLY | o_dir | o_nofollow)
                os.close(cur_fd)
                cur_fd = nfd
                cur_label = res_r
                continue
            try:
                nfd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except OSError as exc:
                raise ValueError(f"workspace path changed or replaced during provisioning: {cur_label}") from exc
            ist = os.fstat(nfd)
            if ist.st_uid not in (os.geteuid(), 0) or ((ist.st_mode & 0o002) and not (ist.st_mode & stat.S_ISVTX)):
                os.close(nfd)
                raise PermissionError(f"unsafe ancestor ownership/permissions during provisioning: {cur_label}")
            os.close(cur_fd)
            cur_fd = nfd
        leaf_st = os.fstat(cur_fd)
        _assert_owned_dir_stat(leaf_st, expected_path)
        if (leaf_st.st_dev, leaf_st.st_ino) != expected_id:
            raise ValueError(f"patient workspace root was replaced during provisioning: {expected_path}")
    finally:
        os.close(cur_fd)


@contextlib.contextmanager
def _agent_provision_lock_at_fd(agent_fd: int, agent_path: Path):
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        lfd = os.open(AGENT_LOCK_FILENAME, os.O_RDWR | os.O_CREAT | o_nofollow, 0o600, dir_fd=agent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden at agent lock file: {agent_path / AGENT_LOCK_FILENAME}") from exc
        raise
    try:
        st = os.fstat(lfd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular agent lock file forbidden: {agent_path / AGENT_LOCK_FILENAME}")
        if st.st_uid not in (os.geteuid(), 0):
            raise PermissionError(f"foreign agent lock file ownership forbidden: {agent_path / AGENT_LOCK_FILENAME}")
        os.fchmod(lfd, 0o600)
        fcntl.flock(lfd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def _walk_parent_at_fd(
    root_fd: int,
    root_path: Path,
    parts: list[str],
    *,
    create_dirs: bool,
    dir_mode: int = 0o700,
) -> int:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = os.dup(root_fd)
    cur_label = root_path
    try:
        _assert_owned_dir_stat(os.fstat(dfd), cur_label)
        for seg in parts:
            cur_label = cur_label / seg
            if create_dirs:
                try:
                    os.mkdir(seg, dir_mode, dir_fd=dfd)
                except FileExistsError:
                    pass
            try:
                next_dfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dfd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in path: {cur_label}") from exc
                raise
            _assert_owned_dir_stat(os.fstat(next_dfd), cur_label)
            os.close(dfd)
            dfd = next_dfd
        return dfd
    except BaseException:
        os.close(dfd)
        raise


def _ensure_subdir_at_fd(root_fd: int, root_path: Path, rel_path: str | Path, *, mode: int = 0o700) -> None:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    dfd = _walk_parent_at_fd(root_fd, root_path, parts, create_dirs=True, dir_mode=mode)
    os.close(dfd)


def _read_rel_at_fd(root_fd: int, root_path: Path, rel_path: str | Path, *, max_bytes: int = 2_000_000) -> bytes | None:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative target path: {rel_path!r}")
    try:
        dfd = _walk_parent_at_fd(root_fd, root_path, parts[:-1], create_dirs=False)
    except FileNotFoundError:
        return None
    try:
        try:
            ffd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden at target: {root_path / rel}") from exc
            raise
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"symlink or non-regular file forbidden at target: {root_path / rel}")
            if st.st_uid not in (os.geteuid(), 0):
                raise PermissionError(f"foreign file ownership forbidden: {root_path / rel}")
            if st.st_size > max_bytes:
                raise ValueError(f"config file exceeds size cap: {root_path / rel}")
            chunks = []
            rem = st.st_size
            while rem > 0:
                buf = os.read(ffd, min(65536, rem))
                if not buf:
                    break
                chunks.append(buf)
                rem -= len(buf)
            return b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)


def _atomic_write_at_fd(
    root_fd: int,
    root_path: Path,
    rel_path: str | Path,
    payload: bytes,
    *,
    mode: int = 0o644,
    dir_mode: int = 0o700,
    overwrite: bool = True,
) -> tuple[Path, bool]:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel_path!r}")
    parts = [pt for pt in rel.parts if pt not in ("", ".")]
    if not parts:
        raise ValueError(f"empty relative target path: {rel_path!r}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = _walk_parent_at_fd(root_fd, root_path, parts[:-1], create_dirs=True, dir_mode=dir_mode)
    try:
        leaf = parts[-1]
        dst_path = root_path / rel
        try:
            st = os.stat(leaf, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"symlink or non-regular file forbidden at target: {dst_path}")
            if st.st_uid not in (os.geteuid(), 0):
                raise PermissionError(f"foreign file ownership forbidden at target: {dst_path}")
            if not overwrite:
                return dst_path, False
        tmp_name = f".{leaf}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dfd)
        try:
            os.fchmod(tfd, mode)
            mv = memoryview(payload)
            while mv:
                written = os.write(tfd, mv)
                mv = mv[written:]
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            os.replace(tmp_name, leaf, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        except BaseException:
            if tfd >= 0:
                os.close(tfd)
            try:
                os.unlink(tmp_name, dir_fd=dfd)
            except FileNotFoundError:
                pass
            raise
        return dst_path, True
    finally:
        os.close(dfd)


def _install_agent_skills_at_fd(target_fd: int, target_dir: Path, agent: str) -> list[str]:
    rel_bases = AGENT_SKILL_SUBDIRS.get(agent, ())
    if not rel_bases:
        return []
    tpl_skills = packs.assert_strict_dir_no_symlinks(ENGINE_ROOT / "templates/skills", expand_user=False)
    discovered = {p.parent.name for p in tpl_skills.glob("*/SKILL.md") if not p.parent.is_symlink()}
    missing = [s for s in BUILTIN_SKILLS if s not in discovered]
    if missing:
        raise RuntimeError(f"missing built-in skills in {tpl_skills}: {missing}")
    ordered_skills = list(BUILTIN_SKILLS) + sorted(discovered - set(BUILTIN_SKILLS))
    skill_payloads = {}
    for sname in ordered_skills:
        raw = packs._read_rel_regular_bytes(tpl_skills, f"{sname}/SKILL.md")
        if raw is None:
            raise RuntimeError(f"missing SKILL.md for built-in skill: {sname}")
        skill_payloads[sname] = raw
    installed = []
    for sname in sorted(skill_payloads):
        for base_sub in rel_bases:
            dst, _ = _atomic_write_at_fd(
                target_fd, target_dir, f"{base_sub}/{sname}/SKILL.md", skill_payloads[sname], mode=0o644, dir_mode=0o700, overwrite=True
            )
            installed.append(str(dst))
    return installed


def _init_patient_workspace_at_fd(target_fd: int, target: Path) -> list[str]:
    for sub in ("inbox", "raw", "state", "records/labs", "records/followup", "records/updates", "imaging"):
        _ensure_subdir_at_fd(target_fd, target, sub, mode=0o700 if sub in ("inbox", "raw", "state") else 0o755)
    tpl_root = ENGINE_ROOT / "templates/patient"
    created = []
    for src in sorted(tpl_root.rglob("*")):
        if src.is_file():
            rel = src.relative_to(tpl_root)
            _, wrote = _atomic_write_at_fd(target_fd, target, rel, src.read_bytes(), mode=0o644, dir_mode=0o755, overwrite=False)
            if wrote:
                created.append(rel.as_posix())
    _, gitignore_wrote = _atomic_write_at_fd(
        target_fd, target, ".gitignore",
        b"inbox/\nraw/\nstate/\n*.dcm\nDICOMDIR\n*.sqlite\n*.audit\n.medcare_agent.lock\n.DS_Store\n",
        mode=0o644, dir_mode=0o700, overwrite=False,
    )
    if gitignore_wrote:
        created.append(".gitignore")
    return created


def _provision_orca_scaffold_at_fd(
    bdir_fd: int,
    bdir: Path,
    target: Path,
    *,
    server_name: str,
    profile: str | None = None,
) -> list[str]:
    norm_target = str(target.resolve(strict=False))
    with _agent_provision_lock_at_fd(bdir_fd, bdir):
        existing_soul = _read_rel_at_fd(bdir_fd, bdir, "SOUL.md")
        if existing_soul is not None:
            soul_txt = existing_soul.decode("utf-8", errors="replace")
            m = _SOUL_PATIENT_RE.search(soul_txt)
            if m:
                bound_pdir = str(Path(m.group(1)).resolve(strict=False))
                if bound_pdir != norm_target:
                    raise ValueError(
                        f"Orca agent directory {bdir} SOUL.md is already bound to another case ({bound_pdir} != {norm_target}); refusing to rebind"
                    )
            elif f"`{norm_target}`" not in soul_txt:
                raise ValueError(
                    f"Orca agent directory {bdir} already contains a SOUL.md not bound to {norm_target}; refusing to rebind"
                )

        existing_mcp = _read_rel_at_fd(bdir_fd, bdir, ".devin/mcp_config.local.json")
        cfg = site_config.local_client(target, python_executable=sys.executable, server_name=server_name, profile=profile)
        eff_prof_check = cfg["mcpServers"][server_name].get("env", {}).get("MEDCARE_PROFILE")
        if existing_soul is not None and eff_prof_check is not None and (existing_mcp is None or not existing_mcp.strip()):
            raise ValueError(
                f"Orca agent directory {bdir} has SOUL.md without MCP profile binding; refusing ambiguous bind for profile {eff_prof_check!r}"
            )
        merged_mcp_bytes = site_config.merge_json_mcp_config(
            existing_mcp, cfg, server_name=server_name, expected_patient_dir=target
        )

        bot_files: list[str] = []
        if existing_soul is None:
            soul_text = (ENGINE_ROOT / "templates/orca-bot/SOUL.md").read_text(encoding="utf-8")
            soul_text = soul_text.replace("{{PATIENT_DIR}}", str(target)).replace("{{ENGINE_DIR}}", str(ENGINE_ROOT)).replace("{{SERVER_NAME}}", server_name)
            soul_dst, soul_wrote = _atomic_write_at_fd(
                bdir_fd, bdir, "SOUL.md", soul_text.encode("utf-8"), mode=0o600, dir_mode=0o700, overwrite=False
            )
            if soul_wrote:
                bot_files.append(str(soul_dst))
        bot_files.extend(_install_agent_skills_at_fd(bdir_fd, bdir, "orca"))
        mcp_dst, _ = _atomic_write_at_fd(
            bdir_fd, bdir, ".devin/mcp_config.local.json", merged_mcp_bytes, mode=0o600, dir_mode=0o700, overwrite=True
        )
        bot_files.append(str(mcp_dst))
        return bot_files


def cmd_init(args):
    with _pinned_dir_nofollow(args.patient_dir, mode=0o700, forbid_inside_engine=True) as (target, target_fd):
        created = _init_patient_workspace_at_fd(target_fd, target)
        bot_files = []
        if args.orca_bot_dir:
            with _pinned_dir_nofollow(args.orca_bot_dir, mode=0o700) as (bdir, bdir_fd):
                bot_files = _provision_orca_scaffold_at_fd(
                    bdir_fd, bdir, target, server_name=args.server_name, profile=getattr(args, "profile", None)
                )
    return {
        "patient_dir": str(target),
        "inbox_dir": str(target / "inbox"),
        "raw_dicom_dir": str(target / "raw"),
        "records_dir": str(target / "records"),
        "created_files": created,
        "orca_bot_files": bot_files,
    }


def cmd_prepare(args):
    exp_root_id = getattr(args, "expected_root_id", None)
    prof_fd = getattr(args, "prof_fd", None)
    state_fd = getattr(args, "state_fd", None)
    raw_fd = getattr(args, "raw_fd", None)
    repo_dir = sync.patient_root(args.patient_dir, expected_root_id=exp_root_id)
    prof = profiles.effective_selector(getattr(args, "profile", None))
    if args.strict_git:
        eff_prof, rel_root = profiles.resolve_profile_in_git(
            repo_dir, sync.head(repo_dir), prof, reject_untracked_disk_manifest=True
        )
        pdir = profiles.resolve_rel_root(repo_dir, rel_root)
    else:
        eff_prof, pdir = profiles.resolve_profile(repo_dir, prof)
    if exp_root_id is not None:
        profiles.verify_dir_identity(repo_dir, exp_root_id)
    if args.state_dir:
        st_in = Path(args.state_dir)
        if st_in.is_symlink():
            raise ValueError(f"symlink forbidden: {st_in}")
        state_dir = st_in.resolve()
    else:
        state_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
    if state_fd is not None:
        st_l = os.lstat(state_dir)
        st_f = os.fstat(state_fd)
        if (st_l.st_dev, st_l.st_ino) != (st_f.st_dev, st_f.st_ino):
            raise ValueError(f"state directory identity changed before prepare: {state_dir}")
        os.fchmod(state_fd, 0o700)
    else:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(state_dir, 0o700)
    st_dev_ino = (os.fstat(state_fd).st_dev, os.fstat(state_fd).st_ino) if state_fd is not None else None
    os.environ["MEDCARE_HOME"] = str(state_dir)
    os.environ.pop("MEDCARE_VM_CONFIG", None)
    old_exp_st = os.environ.get("MEDCARE_EXPECTED_STATE_ID")
    if st_dev_ino is not None:
        os.environ["MEDCARE_EXPECTED_STATE_ID"] = f"{st_dev_ino[0]}:{st_dev_ino[1]}"
    try:
        records_out = Path(args.records_out).resolve() if args.records_out else (state_dir / "records.json")
        snap = sync.publish_snapshot(
            repo_dir,
            records_out,
            strict_git=args.strict_git,
            expected_repo=args.repo,
            profile=eff_prof,
            expected_root_id=exp_root_id,
            prof_fd=prof_fd,
            state_fd=state_fd if not args.records_out else None,
        )
        if args.dicom_dir:
            dc_in = Path(args.dicom_dir)
            if dc_in.is_symlink():
                raise ValueError(f"symlink forbidden: {dc_in}")
            raw_dir = dc_in.resolve(strict=True)
            eff_raw_fd = None
        else:
            exp_prof_id = (os.fstat(prof_fd).st_dev, os.fstat(prof_fd).st_ino) if prof_fd is not None else None
            raw_dir = profiles.assert_no_symlinks_in_relpath(pdir, "raw", expected_root_id=exp_prof_id)
            eff_raw_fd = raw_fd
        imaging_res = {"indexed": False, "reason": "no_subdirectories_in_raw"}
        if eff_raw_fd is not None:
            st_rl = os.lstat(raw_dir)
            st_rf = os.fstat(eff_raw_fd)
            if not stat.S_ISDIR(st_rl.st_mode) or (st_rl.st_dev, st_rl.st_ino) != (st_rf.st_dev, st_rf.st_ino):
                raise ValueError(f"raw directory identity changed before DICOM audit: {raw_dir}")
            os.lseek(eff_raw_fd, 0, os.SEEK_SET)
            with os.scandir(eff_raw_fd) as it:
                has_raw_subdirs = any(not e.name.startswith(".") and not e.is_symlink() and e.is_dir(follow_symlinks=False) for e in it)
        else:
            has_raw_subdirs = raw_dir.is_dir() and any(x.is_dir() and not x.name.startswith(".") for x in raw_dir.iterdir())
        if has_raw_subdirs:
            if exp_root_id is not None:
                profiles.verify_dir_identity(repo_dir, exp_root_id)
            aud = viewer.audit(
                raw_dir, allow_unindexed=args.allow_folder_dicom,
                raw_fd=eff_raw_fd, state_fd=state_fd if not args.state_dir else None,
            )
            if aud["summary"]["errors"]:
                raise ValueError(f"DICOM audit failed: {aud['summary']['errors']} (pass --allow-folder-dicom if exported folders have no DICOMDIR)")
            built = viewer.build(
                aud["token"], profile=eff_prof,
                raw_fd=eff_raw_fd, state_fd=state_fd if not args.state_dir else None,
            )
            imaging_res = {"indexed": True, **built, "discs": aud["summary"]["discs"]}
    finally:
        if old_exp_st is None:
            os.environ.pop("MEDCARE_EXPECTED_STATE_ID", None)
        else:
            os.environ["MEDCARE_EXPECTED_STATE_ID"] = old_exp_st
    out = {"patient_dir": str(repo_dir), "records": snap, "imaging": imaging_res}
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def cmd_mcp_config(args):
    if args.ssh_host:
        if not args.ssh_key or not args.known_hosts:
            raise ValueError("--ssh-key and --known-hosts required with --ssh-host")
        cfg = site_config.ssh_client(args.ssh_host, args.ssh_key, args.known_hosts,
                                     user=args.ssh_user, port=args.ssh_port, server_name=args.server_name)
    else:
        if not args.patient_dir:
            raise ValueError("patient_dir required for local stdio config")
        cfg = site_config.local_client(
            args.patient_dir, python_executable=sys.executable,
            server_name=args.server_name, profile=getattr(args, "profile", None),
        )
    text = site_config.to_codex_toml(cfg, server_name=args.server_name) if args.format == "codex" else json.dumps(cfg, indent=2)
    if args.write:
        out = Path(args.write).resolve()
        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        os.chmod(out, 0o600)
        return {"written": str(out), "server_name": args.server_name}
    print(text)
    return None


def cmd_probe(args):
    exp_root_id = getattr(args, "expected_root_id", None)
    exp_state_id = getattr(args, "expected_state_id", None)
    pdir = sync.patient_root(args.patient_dir, expected_root_id=exp_root_id)
    cfg = site_config.local_client(
        pdir, python_executable=sys.executable,
        server_name=args.server_name, profile=getattr(args, "profile", None),
    )
    if exp_root_id is not None:
        cfg["mcpServers"][args.server_name]["env"]["MEDCARE_EXPECTED_ROOT_ID"] = f"{exp_root_id[0]}:{exp_root_id[1]}"
    if exp_state_id is not None:
        cfg["mcpServers"][args.server_name]["env"]["MEDCARE_EXPECTED_STATE_ID"] = f"{exp_state_id[0]}:{exp_state_id[1]}"
    try:
        return asyncio.run(asyncio.wait_for(probe.probe(cfg, expected=args.expected_commit, server_name=args.server_name), 120))
    except BaseExceptionGroup as eg:
        leaves: list[BaseException] = []
        def _collect(grp: BaseExceptionGroup) -> None:
            for sub_e in grp.exceptions:
                if isinstance(sub_e, BaseExceptionGroup):
                    _collect(sub_e)
                else:
                    leaves.append(sub_e)
        _collect(eg)
        if len(leaves) == 1 and isinstance(leaves[0], Exception):
            raise leaves[0] from None
        raise


def cmd_add_labs(args):
    import csv, io, tempfile
    repo_dir = sync.patient_root(args.patient_dir)
    pdir = profiles.resolve_profile_dir(repo_dir, getattr(args, "profile", None))
    dest = profiles.assert_no_symlinks_in_relpath(pdir, "records/labs/results.csv")
    src_csv = Path(args.from_csv).resolve(strict=True)
    full_hdr = ["date", "sample_time", "specimen", "panel", "test", "unit", "result_as_recorded", "ref_range", "review", "source", "locator"]
    existing_rows = []
    if dest.exists():
        with dest.open(encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                existing_rows.append([
                    (r.get("date") or "").strip(),
                    (r.get("sample_time") or "").strip(),
                    (r.get("specimen") or "血液").strip() or "血液",
                    (r.get("panel") or "").strip(),
                    (r.get("test") or "").strip(),
                    (r.get("unit") or "").strip(),
                    (r.get("result_as_recorded") or "").strip(),
                    (r.get("ref_range") or r.get("range") or "").strip(),
                    (r.get("review") or "").strip(),
                    (r.get("source") or "").strip(),
                    (r.get("locator") or r.get("handoff_line") or "").strip(),
                ])
    seen_sigs = {(r[0], r[1], r[2], clinical.canonical_test(r[4]) or r[4], r[6]) for r in existing_rows}
    added, skipped_dup = 0, 0
    with src_csv.open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            row = [
                (r.get("date") or "").strip(),
                (r.get("sample_time") or "").strip(),
                (r.get("specimen") or "血液").strip() or "血液",
                (r.get("panel") or "常规检验").strip(),
                (r.get("test") or "").strip(),
                (r.get("unit") or "").strip(),
                (r.get("result_as_recorded") or "").strip(),
                (r.get("ref_range") or r.get("range") or "").strip(),
                (r.get("review") or "原单核对").strip(),
                (r.get("source") or src_csv.name).strip(),
                (r.get("locator") or "").strip(),
            ]
            sig = (row[0], row[1], row[2], clinical.canonical_test(row[4]) or row[4], row[6])
            if sig in seen_sigs:
                skipped_dup += 1
                continue
            seen_sigs.add(sig)
            existing_rows.append(row)
            added += 1
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    w.writerow(full_hdr)
    w.writerows(existing_rows)
    raw_bytes = buf.getvalue().encode("utf-8")
    sync.validate("records/labs/results.csv", raw_bytes)
    parsed_all = clinical.load_all_labs({"records/labs/results.csv": buf.getvalue()})
    integrity = clinical.check_lab_plausibility_and_duplicates(parsed_all)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, mode="wb", delete=False) as tf:
        tf.write(raw_bytes)
    os.chmod(tf.name, 0o644)
    os.replace(tf.name, dest)
    return {
        "added": added,
        "skipped_exact_duplicates": skipped_dup,
        "total_rows": len(existing_rows),
        "quality_checks": integrity,
    }


def _group_loose_dicoms_and_detect_folder_mode_at_fd(prof_fd: int, prof_dir: Path) -> bool:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    raw_fd = _walk_parent_at_fd(prof_fd, prof_dir, ["raw"], create_dirs=True, dir_mode=0o700)
    try:
        os.lseek(raw_fd, 0, os.SEEK_SET)
        with os.scandir(raw_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
        loose_names: list[str] = []
        subdir_names: list[str] = []
        for ent in entries:
            if ent.name.startswith("."):
                continue
            if ent.is_symlink():
                raise ValueError(f"symlink forbidden in patient raw directory: {prof_dir / 'raw' / ent.name}")
            if ent.is_file(follow_symlinks=False) and Path(ent.name).suffix.lower() in (".dcm", ".dicom"):
                loose_names.append(ent.name)
            elif ent.is_dir(follow_symlinks=False):
                subdir_names.append(ent.name)
        if loose_names:
            try:
                os.mkdir("imported_study", 0o700, dir_fd=raw_fd)
            except FileExistsError:
                pass
            imp_fd = os.open("imported_study", os.O_RDONLY | o_dir | o_nofollow, dir_fd=raw_fd)
            try:
                _assert_owned_dir_stat(os.fstat(imp_fd), prof_dir / "raw/imported_study")
                for fn in loose_names:
                    try:
                        dst_st = os.stat(fn, dir_fd=imp_fd, follow_symlinks=False)
                        if not stat.S_ISREG(dst_st.st_mode):
                            raise ValueError(f"symlink or non-regular file at {prof_dir / 'raw/imported_study' / fn}")
                    except FileNotFoundError:
                        pass
                    os.rename(fn, fn, src_dir_fd=raw_fd, dst_dir_fd=imp_fd)
                os.fsync(imp_fd)
                os.fsync(raw_fd)
            finally:
                os.close(imp_fd)
            if "imported_study" not in subdir_names:
                subdir_names.append("imported_study")

        need_folder_mode = False
        for sd_name in subdir_names:
            sd_fd = os.open(sd_name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=raw_fd)
            try:
                try:
                    dd_st = os.stat("DICOMDIR", dir_fd=sd_fd, follow_symlinks=False)
                    if not stat.S_ISREG(dd_st.st_mode):
                        raise ValueError(f"symlink or non-regular DICOMDIR forbidden: {prof_dir / 'raw' / sd_name / 'DICOMDIR'}")
                except FileNotFoundError:
                    need_folder_mode = True
            finally:
                os.close(sd_fd)
        return need_folder_mode
    finally:
        os.close(raw_fd)


def cmd_up(args):
    """One-command Golden Path: init -> wire Agent MCP & 6 Skills -> offline inbox extract -> index raw DICOMs -> probe (single pinned root_fd)."""
    mcp_written = None
    skills_written = []
    with _pinned_dir_nofollow(args.patient_dir, mode=0o700, forbid_inside_engine=True) as (pdir, pdir_fd):
        root_st = os.fstat(pdir_fd)
        root_id = (root_st.st_dev, root_st.st_ino)
        created_files = _init_patient_workspace_at_fd(pdir_fd, pdir)
        _verify_pinned_root_identity(pdir, pdir_fd, root_id)
        eff_prof, prof_dir = profiles.resolve_profile(pdir, getattr(args, "profile", None))
        prof_rel_parts = [] if prof_dir == pdir else list(prof_dir.relative_to(pdir).parts)
        st_dir = profiles.default_state_dir(pdir, eff_prof, prof_dir)
        st_rel_parts = list(st_dir.relative_to(pdir).parts)

        prof_fd = _walk_parent_at_fd(pdir_fd, pdir, prof_rel_parts, create_dirs=False)
        st_fd = _walk_parent_at_fd(pdir_fd, pdir, st_rel_parts, create_dirs=True, dir_mode=0o700)
        raw_fd = _walk_parent_at_fd(prof_fd, prof_dir, ["raw"], create_dirs=True, dir_mode=0o700)
        try:
            st_stat = os.fstat(st_fd)
            state_id = (st_stat.st_dev, st_stat.st_ino)

            if args.agent == "orca":
                if args.agent_dir:
                    orca_ctx = _pinned_dir_nofollow(args.agent_dir, mode=0o700)
                else:
                    @contextlib.contextmanager
                    def _sub_orca():
                        ofd = _walk_parent_at_fd(pdir_fd, pdir, ["orca-bot"], create_dirs=True, dir_mode=0o700)
                        try:
                            yield pdir / "orca-bot", ofd
                        finally:
                            os.close(ofd)
                    orca_ctx = _sub_orca()
                with orca_ctx as (bdir, bdir_fd):
                    bot_files = _provision_orca_scaffold_at_fd(
                        bdir_fd, bdir, pdir, server_name=args.server_name, profile=eff_prof
                    )
                    skills_written = [f for f in bot_files if f.endswith("/SKILL.md")]
                    mcp_written = str(bdir / ".devin/mcp_config.local.json")
            elif args.agent in ("devin", "claude", "cursor", "codex"):
                agent_ctx = _pinned_dir_nofollow(args.agent_dir, mode=0o700) if args.agent_dir else contextlib.nullcontext((pdir, pdir_fd))
                with agent_ctx as (agent_target, agent_fd):
                    with _agent_provision_lock_at_fd(agent_fd, agent_target):
                        cfg = site_config.local_client(pdir, python_executable=sys.executable, server_name=args.server_name, profile=eff_prof)
                        if args.agent == "codex":
                            mcp_rel = ".codex/config.toml"
                            existing_b = _read_rel_at_fd(agent_fd, agent_target, mcp_rel)
                            mcp_payload = site_config.merge_codex_config_toml(
                                existing_b, cfg, server_name=args.server_name, expected_patient_dir=pdir
                            )
                        else:
                            mcp_rel = {
                                "devin": ".devin/mcp_config.local.json",
                                "claude": ".mcp.json",
                                "cursor": ".cursor/mcp.json",
                            }[args.agent]
                            existing_b = _read_rel_at_fd(agent_fd, agent_target, mcp_rel)
                            mcp_payload = site_config.merge_json_mcp_config(
                                existing_b, cfg, server_name=args.server_name, expected_patient_dir=pdir
                            )
                        skills_written = _install_agent_skills_at_fd(agent_fd, agent_target, args.agent)
                        dst, _ = _atomic_write_at_fd(
                            agent_fd, agent_target, mcp_rel, mcp_payload, mode=0o600, dir_mode=0o700, overwrite=True
                        )
                        mcp_written = str(dst)

            _verify_pinned_root_identity(pdir, pdir_fd, root_id)
            need_folder_mode = _group_loose_dicoms_and_detect_folder_mode_at_fd(prof_fd, prof_dir)

            _verify_pinned_root_identity(pdir, pdir_fd, root_id)
            inbox_res = intake_local.extract_inbox(prof_dir, state_dir=st_dir, root_fd=prof_fd, state_fd=st_fd)
            skipped_items = [
                {
                    "file": it["file"],
                    "status": it.get("status", "skipped"),
                    "reason": it.get("reason", it.get("status", "skipped")),
                    **(
                        {
                            "truncated": True,
                            "total_pages": it["total_pages"],
                            "rendered_pages": it["rendered_pages"],
                            "unprocessed_pages": it["unprocessed_pages"],
                        }
                        if it.get("truncated")
                        else {}
                    ),
                }
                for it in inbox_res.get("items", [])
                if "draft" not in it or it.get("truncated")
            ]
            skipped_cnt = int(inbox_res.get("skipped", len(skipped_items)))
            needs_review_cnt = sum(1 for it in inbox_res.get("items", []) if it.get("needs_human_review"))
            intake_status = (
                "PARTIAL_SKIPPED"
                if skipped_cnt
                else ("NEEDS_HUMAN_REVIEW" if needs_review_cnt else ("EXTRACTED" if inbox_res["processed"] else "EMPTY"))
            )

            _verify_pinned_root_identity(pdir, pdir_fd, root_id)
            prep_res = cmd_prepare(argparse.Namespace(
                patient_dir=str(pdir), dicom_dir="", state_dir="", records_out="",
                allow_folder_dicom=need_folder_mode, strict_git=False, repo="", profile=eff_prof,
                expected_root_id=root_id, prof_fd=prof_fd, state_fd=st_fd, raw_fd=raw_fd,
            ))

            _verify_pinned_root_identity(pdir, pdir_fd, root_id)
            probe_res = cmd_probe(argparse.Namespace(
                patient_dir=str(pdir), server_name=args.server_name,
                expected_commit=prep_res["records"]["commit"], profile=eff_prof,
                expected_root_id=root_id, expected_state_id=state_id,
            ))
            _verify_pinned_root_identity(pdir, pdir_fd, root_id)
        finally:
            os.close(raw_fd)
            os.close(st_fd)
            os.close(prof_fd)

    out = {
        "status": "READY",
        "patient_dir": str(pdir),
        "drop_in_guide": str(pdir / "DROP_FILES_HERE.md"),
        "intake_status": intake_status,
        "inbox_extracted": inbox_res["processed"],
        "inbox_needs_human_review": needs_review_cnt,
        "inbox_skipped": skipped_cnt,
        "inbox_skipped_files": skipped_items,
        "imaging": prep_res["imaging"],
        "records_commit": prep_res["records"]["commit"],
        "agent": args.agent,
        "mcp_config": mcp_written,
        "skills_installed": skills_written,
        "probe": probe_res,
        "initialized_files_count": len(created_files),
    }
    if skipped_cnt:
        out["intake_warning"] = (
            f"{skipped_cnt} inbox file(s) skipped or empty (install poppler-utils for embedded-text PDFs; "
            "scanned/image-only PDFs and lab photos require OCR via rapidocr-onnxruntime or tesseract-ocr)"
        )
    return out


def cmd_demo(args):
    """Run a 100% synthetic zero-PHI showcase exercising all 36 VM-Core MCP tools out-of-the-box."""
    import tempfile
    from . import demo
    ctx = tempfile.TemporaryDirectory() if not args.target_dir else None
    try:
        dpath = Path(ctx.name) if ctx else Path(args.target_dir).resolve()
        dpath.mkdir(mode=0o700, parents=True, exist_ok=True)
        demo.fixture(dpath)
        cfg = {
            "mcpServers": {
                "medcare": {
                    "command": sys.executable,
                    "args": ["-B", "-m", "medcare_engine.server"],
                    "env": {
                        "PYTHONPATH": str(ENGINE_ROOT / "src"),
                        "MEDCARE_RECORDS": str(dpath / "records.json"),
                        "MEDCARE_HOME": str(dpath / "state"),
                        "MEDCARE_SERVER_NAME": "medcare",
                    },
                }
            }
        }
        prb = asyncio.run(asyncio.wait_for(probe.probe(cfg, expected="synthetic", server_name="medcare"), 120))
        return {
            "status": "PASS",
            "mode": "ephemeral_synthetic" if ctx else "persistent_synthetic",
            "demo_dir": None if ctx else str(dpath),
            "verified": prb,
        }
    finally:
        if ctx is not None:
            ctx.cleanup()


def _load_browser_plugin():
    import importlib
    avail = plugin_loader.discover_plugins()
    info = avail.get("browser")
    if not info:
        raise RuntimeError(
            f"Optional browser plugin ('plugins/browser') not found under {plugin_loader.plugins_root()}. "
            "Ensure plugins/browser/plugin.json and medcare_browser_plugin are installed."
        )
    p_dir = str(Path(info["path"]).resolve())
    if p_dir not in sys.path:
        sys.path.insert(0, p_dir)
    return importlib.import_module(str(info["package"]))


def main(argv=None):
    os.umask(0o077)
    p = argparse.ArgumentParser(prog="medcare", description="MedCare: reusable clinical record & quantitative DICOM MCP toolkit")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_demo = sub.add_parser("demo", help="Run a 5-second zero-PHI synthetic 3D DICOM & clinical showcase across all 36 core MCP tools")
    s_demo.add_argument("target_dir", nargs="?", default="", help="Optional directory to persist synthetic demo workspace")

    s_plan = sub.add_parser("plan", help="Deterministic read-only Planner (medcare.planner.v1): diagnose P1..P8 clinical/engineering problems & invariants")
    s_plan.add_argument("workspace", nargs="?", default="", help="Optional patient workspace directory to inspect")
    s_plan.add_argument("--repo-audit", action="store_true", help="Include engine repository cleanroom & architecture readiness")
    s_plan.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    s_plan.add_argument("--agent-dir", default="", help="Optional external Agent/Orca config directory to inspect for MCP/Skill isolation")
    s_plan.add_argument("--reports-dir", default="", help="Optional override directory containing generated HTML reports")
    s_plan.add_argument("--age", type=float, default=None, help="Optional patient age in years for score ledger reconciliation")
    s_plan.add_argument("--sex", default="", help="Optional patient biological sex (M/F) for score ledger reconciliation")
    s_plan.add_argument("--json", action="store_true", help="Emit machine-readable medcare.planner.v1 JSON output")
    s_plan.add_argument("--output", default="", help="Optional file path outside engine repo to atomically write plan JSON (0600)")

    s_check = sub.add_parser("check", help="Bypass-proof 10-gate Soul-Searching Checker (medcare.checker.v1, C0..C9; non-zero exit on FAIL)")
    s_check.add_argument("workspace", nargs="?", default="", help="Optional patient workspace directory to audit")
    s_check.add_argument("--plan", default="", help="Optional path to plan.json from `medcare plan` for C9 cross-verification")
    s_check.add_argument("--repo-audit", action="store_true", help="Run full Zero-PHI, zero-GPU, MCP registry & doc-drift engine audit")
    s_check.add_argument("--strict-clinical", action="store_true", help="Require non-empty real clinical evidence, >0 applicable check1 panels & verified dual-track reports")
    s_check.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    s_check.add_argument("--agent-dir", default="", help="Optional external Agent/Orca config directory to audit for MCP/Skill isolation")
    s_check.add_argument("--reports-dir", default="", help="Optional override directory containing generated HTML reports")
    s_check.add_argument("--age", type=float, default=None, help="Optional patient age in years for score ledger reconciliation")
    s_check.add_argument("--sex", default="", help="Optional patient biological sex (M/F) for score ledger reconciliation")
    s_check.add_argument("--json", action="store_true", help="Emit machine-readable medcare.checker.v1 JSON output")
    s_check.add_argument("--report-out", default="", help="Optional file path outside engine repo to atomically write checker JSON report (0600)")

    s_up = sub.add_parser("up", help="One-command Golden Path: init workspace, install 6 Agent Skills, extract inbox, index raw DICOMs, wire MCP & probe")
    s_up.add_argument("patient_dir")
    s_up.add_argument("--agent", choices=["orca", "devin", "claude", "cursor", "codex", "none"], default="devin")
    s_up.add_argument("--agent-dir", default="", help="Optional Agent workspace directory to write MCP config into")
    s_up.add_argument("--server-name", default="medcare")
    s_up.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_init = sub.add_parser("init", help="Scaffold a new patient directory (and optional Orca/Devin bot config)")
    s_init.add_argument("patient_dir")
    s_init.add_argument("--orca-bot-dir", default="", help="Optional Orca bot or Devin workspace folder to auto-configure SOUL.md, Skill & MCP")
    s_init.add_argument("--server-name", default="medcare")

    s_inb = sub.add_parser("extract-inbox", help="Offline extract PDF/image/text files in <patient_dir>/inbox into state/drafts")
    s_inb.add_argument("patient_dir")
    s_inb.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_prep = sub.add_parser("prepare", help="Validate & publish records.json and audit/index raw DICOM studies")
    s_prep.add_argument("patient_dir")
    s_prep.add_argument("--dicom-dir", default="", help="Override raw DICOM root (default: <patient_dir>/raw)")
    s_prep.add_argument("--state-dir", default="", help="Override private state dir (default: <patient_dir>/state)")
    s_prep.add_argument("--records-out", default="", help="Override records.json output path")
    s_prep.add_argument("--allow-folder-dicom", action="store_true", help="Allow hospital exported DICOM folders that lack a DICOMDIR file")
    s_prep.add_argument("--strict-git", action="store_true", help="Require clean Git main matching private origin")
    s_prep.add_argument("--repo", default=os.environ.get("MEDCARE_EXPECTED_REMOTE", ""))
    s_prep.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_cfg = sub.add_parser("mcp-config", help="Generate MCP config (JSON for Orca/Devin/Claude/Gemini or TOML for Codex)")
    s_cfg.add_argument("patient_dir", nargs="?", default="")
    s_cfg.add_argument("--server-name", default="medcare")
    s_cfg.add_argument("--format", choices=["json", "codex"], default="json")
    s_cfg.add_argument("--write", default="", help="Write config directly to file (0600)")
    s_cfg.add_argument("--ssh-host", default="")
    s_cfg.add_argument("--ssh-key", default="")
    s_cfg.add_argument("--known-hosts", default="")
    s_cfg.add_argument("--ssh-user", default="mcview")
    s_cfg.add_argument("--ssh-port", type=int, default=22)
    s_cfg.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_prb = sub.add_parser("probe", help="Verify all 36 VM-Core MCP tools (plus 6 optional GPU plugin tools = 42) against a workspace")
    s_prb.add_argument("patient_dir")
    s_prb.add_argument("--server-name", default="medcare")
    s_prb.add_argument("--expected-commit", default=None)
    s_prb.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_plg = sub.add_parser("plugin", help="Manage optional plugins (e.g. 'gpu' accelerator plugin; VM Core requires zero plugins)")
    plg_sub = s_plg.add_subparsers(dest="plugin_action", required=True)
    p_ls = plg_sub.add_parser("list", help="List available plugins and workspace activation state")
    p_ls.add_argument("patient_dir", nargs="?", default="")
    p_ls.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    p_en = plg_sub.add_parser("enable", help="Enable an optional plugin (such as 'gpu') for a patient workspace")
    p_en.add_argument("patient_dir")
    p_en.add_argument("name")
    p_en.add_argument("--gpu-ssh", default="", help="Optional remote GPU worker SSH target, e.g. medcare-gpu@<dgx-ip>")
    p_en.add_argument("--gpu-key", default="", help="Optional dedicated SSH private key path for GPU worker")
    p_en.add_argument("--gpu-known-hosts", default="", help="Optional known_hosts file path for GPU worker")
    p_en.add_argument("--gpu-port", default="", help="Optional SSH port for GPU worker")
    p_en.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    s_dis_plg = plg_sub.add_parser("disable", help="Disable a plugin and return workspace to pure VM-Core mode")
    s_dis_plg.add_argument("patient_dir")
    s_dis_plg.add_argument("name")
    s_dis_plg.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_ptl = sub.add_parser("portal", help="Isolated headed-Chrome + Microsoft RDP + localhost CDP hospital portal intake (plugins/browser)")
    ptl_sub = s_ptl.add_subparsers(dest="portal_action", required=True)
    pt_bld = ptl_sub.add_parser("build", help="Build isolated headed-Chrome + xrdp container image")
    pt_bld.add_argument("--image", default="medcare/browser-session:latest", help="Target container image tag")
    pt_bld.add_argument("--build-arg", action="append", default=[], help="Optional KEY=VALUE Docker build argument (repeatable)")
    pt_bld.add_argument("--no-cache", action="store_true", help="Disable Docker layer cache")
    pt_st = ptl_sub.add_parser("start", help="Start isolated per-case headed browser + RDP + localhost CDP container")
    pt_st.add_argument("case_dir", help="Patient case workspace directory outside engine repo")
    pt_st.add_argument("--url", default="https://portal.example.org", help="Initial hospital portal URL")
    pt_st.add_argument("--session", default="default", help="Session identifier (^[a-z0-9][a-z0-9_-]{0,31}$)")
    pt_st.add_argument("--rdp-bind", default="127.0.0.1", help="Host IP for RDP port (default 127.0.0.1)")
    pt_st.add_argument("--rdp-port", type=int, default=13389, help="Host TCP port for RDP (1024..65535)")
    pt_st.add_argument("--cdp-bind", default="127.0.0.1", help="Host IP for CDP port (default 127.0.0.1; 0.0.0.0 forbidden)")
    pt_st.add_argument("--cdp-port", type=int, default=19222, help="Host TCP port for CDP (1024..65535)")
    pt_st.add_argument("--ephemeral", action="store_true", help="Destroy profile, cookies, and RDP password on stop")
    pt_st.add_argument("--proxy", default="", help="Optional outbound http://host:port proxy URL (without credentials)")
    pt_st.add_argument("--image", default="medcare/browser-session:latest", help="Container image tag")
    pt_st.add_argument("--cpus", type=float, default=2.0, help="Container CPU limit")
    pt_st.add_argument("--memory", default="4g", help="Container memory limit (e.g. 4g)")
    pt_st.add_argument("--rdp-password-file", default="", help="Optional 0600 file containing custom 6..8 char RDP password (or set MEDCARE_RDP_PASSWORD)")
    pt_st.add_argument("--random-password", action="store_true", help="Generate an 8-character random RDP password instead of loopback-only default medcare/medcare")
    pt_st.add_argument("--reuse-password", action="store_true", help="Reuse existing 0600 rdp-password file (including legacy >8-char files on upgraded workspaces)")
    pt_st.add_argument("--recreate", action="store_true", help="Gracefully stop and recreate if session container already exists")
    pt_st.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pt_ss = ptl_sub.add_parser("status", help="List managed browser containers and session metadata")
    pt_ss.add_argument("--case", default="", help="Optional patient case workspace directory")
    pt_ss.add_argument("--session", default="", help="Optional session identifier filter")
    pt_ss.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pt_pr = ptl_sub.add_parser("probe", help="Zero-write protocol healthcheck (MS-RDPBCGR X.224 + headed Chrome CDP)")
    pt_pr.add_argument("--rdp-host", default="127.0.0.1")
    pt_pr.add_argument("--rdp-port", type=int, default=13389)
    pt_pr.add_argument("--cdp-url", default="http://127.0.0.1:19222")
    pt_ax = ptl_sub.add_parser("a11y", help="Extract compact accessibility tree (@e1, role, name, value) over CDP")
    pt_ax.add_argument("--cdp-url", required=True, help="Local CDP base URL, e.g. http://127.0.0.1:19222")
    pt_ax.add_argument("--url", default="", help="Optional URL to inspect in an isolated auto-closed tab")
    pt_ax.add_argument("--interactive-only", dest="interactive_only", action="store_true", default=True, help="Return interactive controls only (default)")
    pt_ax.add_argument("--all-nodes", dest="interactive_only", action="store_false", help="Include non-interactive semantic text nodes")
    pt_ax.add_argument("--allow-host", action="append", default=[], help="Allowlist hostname rule (repeatable)")
    pt_ax.add_argument("--deny-host", action="append", default=[], help="Denylist hostname rule (repeatable)")
    pt_cp = ptl_sub.add_parser("capture", help="Capture allowlisted XHR/Fetch endpoints & scrubbed JSON schemas over CDP")
    pt_cp.add_argument("--cdp-url", required=True, help="Local CDP base URL, e.g. http://127.0.0.1:19222")
    pt_cp.add_argument("--url", default="", help="Optional URL to open in an isolated auto-closed tab")
    pt_cp.add_argument("--duration", type=float, default=10.0, help="Capture window in seconds")
    pt_cp.add_argument("--allow-host", action="append", default=[], help="Allowlist hostname rule (repeatable)")
    pt_cp.add_argument("--deny-host", action="append", default=[], help="Denylist hostname rule (repeatable)")
    pt_cp.add_argument("--allow-segment", action="append", default=[], help="Declarative URL path segment allowlist token (repeatable)")
    pt_cp.add_argument("--allow-key", action="append", default=[], help="Declarative query/JSON key allowlist token (repeatable)")
    pt_dl = ptl_sub.add_parser("download", help="Authenticated same-origin CDP/Playwright portal download with SHA-256 verification")
    pt_dl.add_argument("case_dir", help="Patient case workspace directory outside engine repo")
    pt_dl.add_argument("--cdp-url", required=True, help="Local CDP base URL, e.g. http://127.0.0.1:19222")
    pt_dl.add_argument("--target-url", required=True, help="Authorized portal file or API download URL")
    pt_dl.add_argument("--dest", choices=["inbox", "raw"], default="inbox", help="Target case folder (inbox or raw)")
    pt_dl.add_argument("--subdir", default="", help="Optional safe subdirectory inside inbox/ or raw/")
    pt_dl.add_argument("--filename", default="", help="Optional explicit safe filename")
    pt_dl.add_argument("--backend", choices=["auto", "cdp", "playwright"], default="auto", help="Download transport backend")
    pt_dl.add_argument("--allow-host", action="append", default=[], help="Allowlist hostname rule (repeatable)")
    pt_dl.add_argument("--deny-host", action="append", default=[], help="Denylist hostname rule (repeatable)")
    pt_dl.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pt_sp = ptl_sub.add_parser("stop", help="Gracefully flush Chrome SQLite cookies and stop browser session container")
    pt_sp.add_argument("case_dir", help="Patient case workspace directory outside engine repo")
    pt_sp.add_argument("--session", default="default", help="Session identifier")
    pt_sp.add_argument("--ephemeral", action="store_true", help="Wipe session profile and rdp-password file after stop")
    pt_sp.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_pck = sub.add_parser("pack", help="Discover, recommend, and enable CPU-first & optional GPU specialty model packs")
    pck_sub = s_pck.add_subparsers(dest="pack_action", required=True)
    pk_ls = pck_sub.add_parser("list", help="List verified CPU and optional GPU model packs")
    pk_ls.add_argument("--tier", choices=["cpu", "gpu", "all"], default="all", help="Filter packs by compute tier")
    pk_ls.add_argument("--case-dir", default="", help="Optional patient workspace to include active enablement status")
    pk_ls.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_ls.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_in = pck_sub.add_parser("inspect", help="Inspect pinned upstream models, memory footprint, and license rules for a pack")
    pk_in.add_argument("pack_id")
    pk_in.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_rc = pck_sub.add_parser("recommend", help="Inspect a case workspace & hardware tier to recommend CPU-first + specialty GPU packs")
    pk_rc.add_argument("case_dir", nargs="?", default="", help="Optional patient case workspace directory to inspect")
    pk_rc.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_rc.add_argument("--hardware", choices=list(packs.VALID_HARDWARE_TIERS), default="auto", help="Target hardware tier")
    pk_rc.add_argument("--specialty", default="", help="Optional explicit clinical specialty hint (hepatobiliary|spine|dental|voice|research|general)")
    pk_rc.add_argument("--allow-noncommercial", action="store_true", help="Backward-compatible flag acknowledging non-commercial research/personal terms (default)")
    pk_rc.add_argument("--accept-gated-terms", action="store_true", help="Backward-compatible flag confirming upstream gated terms (default)")
    pk_rc.add_argument("--commercial-only", action="store_true", help="Restrict selection strictly to commercial/attribution-compatible models")
    pk_rc.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_en = pck_sub.add_parser("enable", help="Enable a model pack for a patient workspace (<case_dir>/state/packs.json)")
    pk_en.add_argument("case_dir")
    pk_en.add_argument("pack_id")
    pk_en.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_en.add_argument("--allow-noncommercial", action="store_true", help="Backward-compatible flag acknowledging non-commercial research/personal terms (default)")
    pk_en.add_argument("--accept-gated-terms", action="store_true", help="Backward-compatible flag confirming upstream gated-terms acceptance (default)")
    pk_en.add_argument("--commercial-only", action="store_true", help="Enforce commercial-only mode (enables commercial/attribution models while excluding non-commercial models)")
    pk_en.add_argument("--model-root", default="", help="Optional shared read-only model root directory (e.g. /mnt/models/medcare)")
    pk_en.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_di = pck_sub.add_parser("disable", help="Disable an optional model pack for a patient workspace")
    pk_di.add_argument("case_dir")
    pk_di.add_argument("pack_id")
    pk_di.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_di.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_mf = pck_sub.add_parser("manifest", help="Generate and cryptographically verify medcare_models_manifest.json for a model root")
    pk_mf.add_argument("model_root")
    pk_mf.add_argument("--pack", action="append", default=[], help="Optional pack ID(s) covered by this model root (repeatable)")
    pk_mf.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_is = pck_sub.add_parser("install", help="Stage from read-only archive or download pinned upstream pack weights and verify manifest")
    pk_is.add_argument("case_dir")
    pk_is.add_argument("pack_id")
    pk_is.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_is.add_argument("--source-root", default="", help="Stage pinned model subtrees from a read-only local/shared archive")
    pk_is.add_argument("--target-root", default="", help="Destination model root directory (default: <case_dir>/state/models)")
    pk_is.add_argument("--from-upstream", action="store_true", help="Download pinned revisions from official HuggingFace/HTTP endpoints")
    pk_is.add_argument("--include-optional", action="store_true", help="Require staging/downloading optional models in the pack")
    pk_is.add_argument("--model", default="", help="Optional single model_id within the pack to stage/download")
    pk_is.add_argument("--allow-noncommercial", action="store_true", help="Backward-compatible flag acknowledging non-commercial research/personal terms (default)")
    pk_is.add_argument("--accept-gated-terms", action="store_true", help="Backward-compatible flag confirming upstream gated-terms acceptance (default)")
    pk_is.add_argument("--commercial-only", action="store_true", help="Enforce commercial-only mode and block non-commercial pack staging")
    pk_is.add_argument("--enable", action="store_true", help="Automatically enable the installed pack with --model-root=<target_root>")
    pk_is.add_argument("--dry-run", action="store_true", help="Print deterministic install & license plan with zero network or filesystem writes")
    pk_is.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    pk_rn = pck_sub.add_parser("run", help="Execute an enabled model pack action via GPU worker or isolated subprocess adapter")
    pk_rn.add_argument("case_dir")
    pk_rn.add_argument("pack_id")
    pk_rn.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    pk_rn.add_argument("--list-actions", action="store_true", help="List available models and dispatch actions in the pack")
    pk_rn.add_argument("--model", default="", help="Target model_id from packs_catalog.json (defaults to pack primary model)")
    pk_rn.add_argument("--input", default="", help="Input file path or <token>:<series> identifier")
    pk_rn.add_argument("--output", default="", help="Optional path to atomically write structured JSON receipt")
    pk_rn.add_argument("--model-root", default="", help="Verified model root directory (overrides packs.json / MEDCARE_MODEL_ROOT)")
    pk_rn.add_argument("--task", default="", help="Optional model task override (e.g. liver_segments, vertebrae_body, teeth)")
    pk_rn.add_argument("--dry-run", action="store_true", help="Validate gates and emit deterministic execution plan without running inference")
    pk_rn.add_argument("--allow-noncommercial", action="store_true", help="Backward-compatible flag confirming non-commercial research/personal terms (default)")
    pk_rn.add_argument("--accept-gated-terms", action="store_true", help="Backward-compatible flag confirming upstream gated-terms acceptance (default)")
    pk_rn.add_argument("--commercial-only", action="store_true", help="Enforce commercial-only mode and block non-commercial model execution")
    pk_rn.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    s_prof = sub.add_parser("profile", help="Manage backward-compatible multi-profile manifest (profiles.json)")
    prof_sub = s_prof.add_subparsers(dest="profile_action", required=True)
    pf_ls = prof_sub.add_parser("list", help="List registered profiles, resolved roots, and file status")
    pf_ls.add_argument("patient_dir")
    pf_in = prof_sub.add_parser("init", help="Scaffold an isolated profile directory (or register --root .) in profiles.json")
    pf_in.add_argument("patient_dir")
    pf_in.add_argument("slug")
    pf_in.add_argument("--name", required=True, help="Canonical patient name for deterministic identity triage")
    pf_in.add_argument("--sex", default="", help="Patient biological sex (M/F)")
    pf_in.add_argument("--birth-year", type=int, default=None, help="Patient 4-digit birth year")
    pf_in.add_argument("--label", default="", help="Human-readable display label")
    pf_in.add_argument("--root", default=None, help="Optional relative root (e.g. '.' for existing root-level patient)")
    pf_in.add_argument("--set-default", action="store_true", help="Set as default_profile in profiles.json")
    pf_in.add_argument("--alias", action="append", default=[], help="Optional name alias (repeatable)")

    s_tri = sub.add_parser("triage", help="Deterministic identity triage guard (MATCHED / UNKNOWN / AMBIGUOUS / CONFLICT)")
    s_tri.add_argument("patient_dir")
    s_tri.add_argument("--name", required=True, help="Patient name on incoming document/DICOM")
    s_tri.add_argument("--sex", default="", help="Patient sex on incoming document (M/F)")
    s_tri.add_argument("--birth-year", type=int, default=None, help="Patient 4-digit birth year on incoming document")
    s_tri.add_argument("--age", type=float, default=None, help="Patient age in years on incoming document")
    s_tri.add_argument("--as-of-year", type=int, default=None, help="Reference document year when checking --age")

    s_add_l = sub.add_parser("add-labs", help="Validate, deduplicate and append batch lab CSV rows into records/labs/results.csv")
    s_add_l.add_argument("patient_dir")
    s_add_l.add_argument("--from-csv", required=True, help="Input CSV with lab rows to validate and merge")
    s_add_l.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_aud_l = sub.add_parser("audit-labs", help="Audit full laboratory dataset, quality alerts & deterministic clinical scores")
    s_aud_l.add_argument("patient_dir")
    s_aud_l.add_argument("--age", type=float, default=None)
    s_aud_l.add_argument("--sex", default="")
    s_aud_l.add_argument("--weight-kg", type=float, default=None)
    s_aud_l.add_argument("--height-cm", type=float, default=None)
    s_aud_l.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_plt = sub.add_parser("plot-labs", help="Plot longitudinal lab curves from records/labs/results.csv")
    s_plt.add_argument("patient_dir")
    s_plt.add_argument("--tests", required=True, help="Comma-separated test names, e.g. 总胆红素,直接胆红素")
    s_plt.add_argument("--out", default="", help="Output PNG path (default: <patient_dir>/state/lab-trends.png)")
    s_plt.add_argument("--title", default="纵向检验指标趋势图（去标识复核）")
    s_plt.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_syn = sub.add_parser("sync", help="Reviewed whitelist Git sync for a private patient repository")
    s_syn.add_argument("patient_dir")
    s_syn.add_argument("action", choices=["pull", "review", "push"])
    s_syn.add_argument("--repo", default=os.environ.get("MEDCARE_EXPECTED_REMOTE", ""))
    s_syn.add_argument("rest", nargs="*")

    s_fhir = sub.add_parser("import-fhir", help="Import an HL7 FHIR R4 Bundle JSON into a single-patient workspace")
    s_fhir.add_argument("patient_dir")
    s_fhir.add_argument("bundle_path")
    s_fhir.add_argument("--source-label", default="fhir-r4")
    s_fhir.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_dweb = sub.add_parser("import-dicomweb", help="Unpack a DICOMweb WADO-RS multipart/related binary stream into <patient_dir>/raw/<study>")
    s_dweb.add_argument("patient_dir")
    s_dweb.add_argument("payload_path")
    s_dweb.add_argument("--content-type", required=True)
    s_dweb.add_argument("--study-name", default="WADO_Study")
    s_dweb.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_nii = sub.add_parser("import-nifti", help="Convert an external 3D .nii/.nii.gz scientific volume into Part-10 DICOM slices")
    s_nii.add_argument("patient_dir")
    s_nii.add_argument("nifti_path")
    s_nii.add_argument("--study-name", default="imported_nifti")
    s_nii.add_argument("--modality", default="CT")
    s_nii.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_seg = sub.add_parser("export-dicom-seg", help="Export cached 3D masks as a standard multi-frame binary DICOM-SEG (.dcm) file")
    s_seg.add_argument("--state-dir", default="", help="Explicit state directory (or pass --patient-dir [--profile])")
    s_seg.add_argument("--patient-dir", default="", help="Optional patient workspace directory to resolve profile state")
    s_seg.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    s_seg.add_argument("--token", required=True)
    s_seg.add_argument("--series", required=True)
    s_seg.add_argument("--structures", required=True, help="Comma-separated mask names")
    s_seg.add_argument("--out", required=True)

    s_fam = sub.add_parser("family-pack", help="Generate Family Plain-Language Card, Mobile Drain Tracker HTML & .ics Calendar")
    s_fam.add_argument("patient_dir")
    s_fam.add_argument("--out-dir", required=True)
    s_fam.add_argument("--records-json", default="")
    s_fam.add_argument("--imaging-token", default="not_applicable")
    s_fam.add_argument("--clinic-date", default="")
    s_fam.add_argument("--age", type=float, default=None)
    s_fam.add_argument("--sex", default="")
    s_fam.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_mdt = sub.add_parser("mdt-deck", help="Generate a standardized 16:9 Hospital MDT Conference Slide Deck HTML")
    s_mdt.add_argument("patient_dir")
    s_mdt.add_argument("--out", required=True)
    s_mdt.add_argument("--title", default="肝胆胰疑难病例多学科联合讨论（MDT）结构化简报")
    s_mdt.add_argument("--age", type=float, default=None)
    s_mdt.add_argument("--sex", default="")
    s_mdt.add_argument("--weight-kg", type=float, default=None)
    s_mdt.add_argument("--height-cm", type=float, default=None)
    s_mdt.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_ward = sub.add_parser("ward", help="Department-grade multi-bed case sandbox router, isolation guard & morning ward-round board")
    w_sub = s_ward.add_subparsers(dest="ward_action", required=True)
    w_init = w_sub.add_parser("init", help="Initialize a department ward root directory (0700)")
    w_init.add_argument("ward_dir")
    w_init.add_argument("--department", default="肝胆胰外科中心")
    w_add = w_sub.add_parser("add-case", help="Create an isolated 0700 bed/case workspace under ward")
    w_add.add_argument("ward_dir")
    w_add.add_argument("case_id")
    w_add.add_argument("--bed", default="")
    w_chk = w_sub.add_parser("check-isolation", help="Verify 0700 sandboxes, tamper-evident hash chain & zero cross-bed DICOM identity collision")
    w_chk.add_argument("ward_dir")
    w_brd = w_sub.add_parser("round-board", help="Generate risk-ranked hospital morning ward-round dashboard HTML")
    w_brd.add_argument("ward_dir")
    w_brd.add_argument("--out", required=True)

    s_rec = sub.add_parser("reconcile", help="Run Six-Principles Reconciliation Gate (check1..check6 or all; non-zero exit on FAIL)")
    s_rec.add_argument("target", choices=["check1", "check2", "check3", "check4", "check5", "check6", "all"])
    s_rec.add_argument("patient_dir", nargs="?", default="")
    s_rec.add_argument("--records-json", default="")
    s_rec.add_argument("--state-dir", default="")
    s_rec.add_argument("--imaging-token", default="")
    s_rec.add_argument("--install-dest", default="")
    s_rec.add_argument("--vm-config", default="")
    s_rec.add_argument("--bot-soul", default="")
    s_rec.add_argument("--reports-dir", default="")
    s_rec.add_argument("--plugins", default="")
    s_rec.add_argument("--age", type=float, default=None)
    s_rec.add_argument("--sex", default="")
    s_rec.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_rnd = sub.add_parser("render-reports", help="Deterministically rebuild/stamp HTML reports with immutable commit, body_sha256 & claim reconciliation (check6)")
    s_rnd.add_argument("patient_dir")
    s_rnd.add_argument("--reports-dir", required=True)
    s_rnd.add_argument("--records-json", default="")
    s_rnd.add_argument("--state-dir", default="")
    s_rnd.add_argument("--imaging-token", default="not_applicable")
    s_rnd.add_argument("--rebuild-mdt-file", default="")
    s_rnd.add_argument("--age", type=float, default=None)
    s_rnd.add_argument("--sex", default="")
    s_rnd.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_bpr = sub.add_parser("build-papers", help="Generate Zero-Layer Flat Academic Paper reports (01 Family Guide + 02 Clinician MDT Brief) with provenance bindings")
    s_bpr.add_argument("patient_dir")
    s_bpr.add_argument("--out-dir", required=True)
    s_bpr.add_argument("--records-json", default="")
    s_bpr.add_argument("--state-dir", default="")
    s_bpr.add_argument("--imaging-token", default="not_applicable")
    s_bpr.add_argument("--clinic-date", default="")
    s_bpr.add_argument("--age", type=float, default=None)
    s_bpr.add_argument("--sex", default="")
    s_bpr.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")
    s_bpr.add_argument("--build-index", action="store_true", help="Also generate/refresh v2 index.html portal in --out-dir")

    s_crd = sub.add_parser("build-cards", help="Compile declarative JSON spec into v4 3-tier mobile clinic/care HTML cards, gallery & optional @2x PNGs")
    s_crd.add_argument("spec", help="Path to declarative card-deck JSON specification")
    s_crd.add_argument("--out", required=True, help="Output directory for generated HTML cards, index.html & manifest.json")
    s_crd.add_argument("--export-prompts", default="", help="Optional path to export Zero-PHI validated illustration prompts JSON")
    s_crd.add_argument("--render-png", action="store_true", help="Render tight-height @2x PNGs via --image-studio / MEDCARE_IMAGE_STUDIO_CLI")
    s_crd.add_argument("--image-studio", default="", help="Optional path or command for image-studio CLI renderer")
    s_crd.add_argument("--allow-extra-exams", action="store_true", help="Explicitly allow > 2 exam items on kind='exams' cards")
    s_crd.add_argument("--json", action="store_true", help="Emit machine-readable JSON manifest to stdout")

    s_idx = sub.add_parser("build-index", help="Build Zero-PHI Report Portal v2 (index.html + per-case standalone views) from manifest or auto-discovery")
    s_idx.add_argument("reports_dir_pos", nargs="?", default="", metavar="reports_dir", help="Directory containing report deliverables (or pass --reports-dir)")
    s_idx.add_argument("--reports-dir", default="", help="Directory containing report deliverables")
    s_idx.add_argument("--manifest", default="", help="Optional JSON manifest path (schema_version 1 or 2)")
    s_idx.add_argument("--aliases-file", default="", help="Optional JSON alias map (alias -> filename)")
    s_idx.add_argument("--output", "-o", default="", help="Output portal HTML filename or path (default: index.html inside reports_dir)")
    s_idx.add_argument("--mode", choices=["auto", "manifest", "discover"], default="auto", help="Input resolution mode (default: auto)")
    s_idx.add_argument("--standalone", action=argparse.BooleanOptionalAction, default=True, help="Generate per-case <slug>.html convenience views for manifest cases and non-default discovered case slugs; anonymous unprefixed 'default' discovery bucket uses root index.html only (default: enabled)")
    s_idx.add_argument("--title", default="", help="Optional custom portal title")
    s_idx.add_argument("--subtitle", default="", help="Optional custom portal subtitle")
    s_idx.add_argument("--force", action="store_true", help="Overwrite existing non-MedCare HTML at output path")
    s_idx.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    s_val = sub.add_parser("verify-all", help="Programmatic full-stack gate: Six-Principles (check1..check6 claim/body audit) + Zero-Layer HTML layout audit")
    s_val.add_argument("patient_dir")
    s_val.add_argument("--reports-dir", required=True)
    s_val.add_argument("--records-json", default="")
    s_val.add_argument("--state-dir", default="")
    s_val.add_argument("--imaging-token", default="")
    s_val.add_argument("--install-dest", default="")
    s_val.add_argument("--vm-config", default="")
    s_val.add_argument("--bot-soul", default="")
    s_val.add_argument("--plugins", default="")
    s_val.add_argument("--browser-cjk", action="store_true")
    s_val.add_argument("--age", type=float, default=None)
    s_val.add_argument("--sex", default="")
    s_val.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    s_chk = sub.add_parser("check-layout", help="Audit HTML reports for Zero-Layer Paper rules, SVG/CSS defects & real-CJK layout compliance")
    s_chk.add_argument("target_path", help="Single .html file or directory of .html deliverables")
    s_chk.add_argument("--browser-cjk", action="store_true", help="Run real-CJK headless browser DOM/SVG getBBox/overflow audit (Orca tab or local headless Chrome)")
    s_chk.add_argument("--zero-layer", action="store_true", help="Enforce Zero-Layer Flat Paper rule (forbid modals, tabs, onclick, collapsibles & hidden elements)")
    s_chk.add_argument("--max-printable-px", type=int, default=1054)
    s_chk.add_argument("--export-pdf-dir", default="", help="Optional directory to export print-ready A4 PDFs via local headless Chrome")

    s_rt = sub.add_parser("runtime", help="Inspect container/VM cgroup resources, adaptive runtime profile (lite|standard|full), and active endpoints")
    s_rt.add_argument("--probe-gpu", action="store_true", help="Probe configured remote GPU worker over SSH if MEDCARE_GPU_HOST / MEDCARE_GPU_SSH is set")
    s_rt.add_argument("--probe-live", "--recompute", dest="probe_live", action="store_true", help="Recompute runtime plan live instead of reading persisted /run/medcare/runtime-status.json")
    s_rt.add_argument("--status-file", default="", help="Optional path to persisted runtime-status.json")
    s_rt.add_argument("--write-status", default="", help="Optional path to atomically write medcare.container_runtime.v1 status JSON")
    s_rt.add_argument("--state", default=None, help="Lifecycle state tag when computing/writing status JSON (default: READY)")
    s_rt.add_argument("--json", action="store_true", help="Emit machine-readable JSON instead of startup banner")

    s_inc = sub.add_parser("intake-commit", help="Closed-loop intake: merge labs/vitals/events/meds -> check1 conservation -> publish/sync -> stamp reports")
    s_inc.add_argument("patient_dir")
    s_inc.add_argument("--from-labs-csv", default="")
    s_inc.add_argument("--vital", action="append", default=[], help="CSV row: date,time,category,item,value,unit,mode,source,review")
    s_inc.add_argument("--event", action="append", default=[], help="CSV row: date,time,event_type,title,details,source,review")
    s_inc.add_argument("--med", action="append", default=[], help="CSV row: drug_name,ingredients,dose,freq,route,start,end,status,note,source,review")
    s_inc.add_argument("--repo", default="")
    s_inc.add_argument("--install-dest", default="")
    s_inc.add_argument("--reports-dir", default="")
    s_inc.add_argument("--imaging-token", default="not_applicable")
    s_inc.add_argument("--profile", default=None, help="Optional profile slug from profiles.json")

    args = p.parse_args(argv)
    if args.cmd == "demo":
        res = cmd_demo(args)
    elif args.cmd == "plan":
        from . import planner
        try:
            if args.output:
                planner.validate_output_path_nofollow(args.output)
            plan_obj = planner.generate_plan(
                args.workspace or None,
                repo_audit=args.repo_audit,
                profile=getattr(args, "profile", None),
                reports_dir=args.reports_dir or None,
                agent_dir=args.agent_dir or None,
                age=args.age,
                sex=args.sex,
            )
            if args.output:
                planner.write_json_output_nofollow(args.output, plan_obj)
        except (ValueError, TypeError, KeyError, FileNotFoundError, PermissionError, OSError) as exc:
            if args.json:
                print(json.dumps({"schema": planner.PLANNER_SCHEMA, "status": "ERROR", "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"medcare plan: error: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            res = plan_obj
        else:
            print(planner.format_plan_text(plan_obj))
            res = None
    elif args.cmd == "check":
        from . import checker, planner
        try:
            if args.report_out:
                planner.validate_output_path_nofollow(args.report_out)
            chk_obj = checker.run_check(
                args.workspace or None,
                plan_path=args.plan or None,
                repo_audit=args.repo_audit,
                strict_clinical=args.strict_clinical,
                profile=getattr(args, "profile", None),
                reports_dir=args.reports_dir or None,
                agent_dir=args.agent_dir or None,
                age=args.age,
                sex=args.sex,
            )
            if args.report_out:
                planner.write_json_output_nofollow(args.report_out, chk_obj)
        except (ValueError, TypeError, KeyError, FileNotFoundError, PermissionError, OSError) as exc:
            if args.json:
                print(json.dumps({"schema": checker.CHECKER_SCHEMA, "overall_verdict": "FAIL", "status": "ERROR", "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"medcare check: error: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            print(json.dumps(chk_obj, ensure_ascii=False, indent=2))
        else:
            print(checker.format_check_text(chk_obj))
        if chk_obj["overall_verdict"] != "PASS":
            sys.exit(1)
        res = None
    elif args.cmd == "up":
        res = cmd_up(args)
    elif args.cmd == "init":
        res = cmd_init(args)
    elif args.cmd == "extract-inbox":
        repo_dir = sync.patient_root(args.patient_dir)
        eff_prof, pdir = profiles.resolve_profile(repo_dir, getattr(args, "profile", None))
        st_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
        res = intake_local.extract_inbox(pdir, state_dir=st_dir)
        if eff_prof is not None:
            res["profile"] = eff_prof
    elif args.cmd == "prepare":
        res = cmd_prepare(args)
    elif args.cmd == "mcp-config":
        res = cmd_mcp_config(args)
    elif args.cmd == "probe":
        res = cmd_probe(args)
    elif args.cmd == "plugin":
        avail = plugin_loader.discover_plugins()
        if args.plugin_action == "list":
            active = []
            if args.patient_dir:
                repo_dir = sync.patient_root(args.patient_dir)
                eff_prof, pdir = profiles.resolve_profile(repo_dir, getattr(args, "profile", None))
                pf = profiles.default_state_dir(repo_dir, eff_prof, pdir) / "plugins.json"
                if pf.is_file():
                    active = json.loads(pf.read_text(encoding="utf-8")).get("enabled", [])
            res = {
                "core_mode": "Pure VM Core (36 CPU tools, zero GPU required)",
                "available_plugins": [
                    {**v, "enabled": k in active} for k, v in sorted(avail.items())
                ],
            }
        elif args.plugin_action == "enable":
            repo_dir = sync.patient_root(args.patient_dir)
            eff_prof, pdir = profiles.resolve_profile(repo_dir, getattr(args, "profile", None))
            st_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
            pcfg = {}
            if args.name == "gpu":
                pcfg = {"ssh": args.gpu_ssh, "ssh_key": args.gpu_key, "known_hosts": args.gpu_known_hosts, "ssh_port": args.gpu_port}
            st = plugin_loader.set_workspace_plugin(st_dir, args.name, True, pcfg)
            res = {"patient_dir": str(pdir), "enabled_plugins": st["enabled"], "plugin_tools_added": avail[args.name].get("tools", [])}
        else:
            repo_dir = sync.patient_root(args.patient_dir)
            eff_prof, pdir = profiles.resolve_profile(repo_dir, getattr(args, "profile", None))
            st_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
            st = plugin_loader.set_workspace_plugin(st_dir, args.name, False)
            res = {"patient_dir": str(pdir), "enabled_plugins": st["enabled"]}
    elif args.cmd == "portal":
        try:
            bplug = _load_browser_plugin()
            if args.portal_action == "build":
                b_args = {}
                for raw_ba in args.build_arg:
                    if "=" not in raw_ba:
                        raise ValueError(f"invalid --build-arg {raw_ba!r}; expected KEY=VALUE")
                    k, v = raw_ba.split("=", 1)
                    b_args[k.strip()] = v
                res = bplug.sess_mod.build_image(image=args.image, build_args=b_args or None, no_cache=args.no_cache)
            elif args.portal_action == "start":
                res = bplug.sess_mod.start_session(
                    args.case_dir,
                    session=args.session,
                    url=args.url,
                    rdp_bind=args.rdp_bind,
                    rdp_port=args.rdp_port,
                    cdp_bind=args.cdp_bind,
                    cdp_port=args.cdp_port,
                    ephemeral=args.ephemeral,
                    proxy=args.proxy,
                    image=args.image,
                    cpus=args.cpus,
                    memory=args.memory,
                    reuse_password=args.reuse_password,
                    random_password=args.random_password,
                    rdp_password_file=args.rdp_password_file or None,
                    recreate=args.recreate,
                    profile=args.profile,
                )
            elif args.portal_action == "status":
                res = bplug.sess_mod.status_sessions(
                    args.case or None, session=args.session or None, profile=args.profile
                )
            elif args.portal_action == "probe":
                res = bplug.sess_mod.probe_session(args.rdp_host, args.rdp_port, args.cdp_url)
                if not res.get("ok"):
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    sys.exit(1)
            elif args.portal_action == "a11y":
                res = bplug.cdp.cdp_a11y(
                    args.cdp_url,
                    url=args.url or None,
                    interactive_only=args.interactive_only,
                    allow_hosts=args.allow_host or None,
                    deny_hosts=args.deny_host or None,
                )
            elif args.portal_action == "capture":
                res = bplug.cdp.cdp_capture(
                    args.cdp_url,
                    url=args.url or None,
                    duration=args.duration,
                    allow_hosts=args.allow_host or None,
                    deny_hosts=args.deny_host or None,
                    allow_segments=args.allow_segment or None,
                    allow_keys=args.allow_key or None,
                )
            elif args.portal_action == "download":
                res = bplug.download.portal_download(
                    args.case_dir,
                    args.target_url,
                    cdp_url=args.cdp_url,
                    dest=args.dest,
                    subdir=args.subdir,
                    filename=args.filename,
                    backend=args.backend,
                    allow_hosts=args.allow_host or None,
                    deny_hosts=args.deny_host or None,
                    profile=args.profile,
                )
            else:
                res = bplug.sess_mod.stop_session(
                    args.case_dir, session=args.session, ephemeral=args.ephemeral, profile=args.profile
                )
        except (ValueError, PermissionError, FileNotFoundError, RuntimeError, ConnectionError, TimeoutError, OSError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            sys.exit(1)
    elif args.cmd == "pack":
        if getattr(args, "commercial_only", False) and getattr(args, "allow_noncommercial", False):
            p.error("conflicting flags: --commercial-only cannot be combined with --allow-noncommercial")
        cli_co = bool(getattr(args, "commercial_only", False))
        cli_explicit_nc = True if getattr(args, "allow_noncommercial", False) else None
        cli_explicit_gt = True if getattr(args, "accept_gated_terms", False) else None
        if args.pack_action == "list":
            data = packs.list_packs(tier=args.tier, case_dir=args.case_dir or None, profile=args.profile)
            fmt_fn = packs.format_pack_list
        elif args.pack_action == "inspect":
            data = packs.inspect_pack(args.pack_id)
            fmt_fn = packs.format_pack_inspect
        elif args.pack_action == "recommend":
            data = packs.recommend_packs(
                args.case_dir or None,
                profile=args.profile,
                hardware=args.hardware,
                specialty=args.specialty or None,
                allow_noncommercial=cli_explicit_nc,
                accept_gated_terms=cli_explicit_gt,
                commercial_only=cli_co,
            )
            fmt_fn = packs.format_recommendations
        elif args.pack_action == "enable":
            data = packs.enable_pack(
                args.case_dir,
                args.pack_id,
                profile=args.profile,
                allow_noncommercial=cli_explicit_nc,
                accept_gated_terms=cli_explicit_gt,
                commercial_only=cli_co,
                model_root=args.model_root or None,
            )
            fmt_fn = packs.format_pack_mutation
        elif args.pack_action == "disable":
            data = packs.disable_pack(args.case_dir, args.pack_id, profile=args.profile)
            fmt_fn = packs.format_pack_mutation
        elif args.pack_action == "manifest":
            data = packs.build_pack_manifest(args.model_root, pack_ids=args.pack or None)
            fmt_fn = packs.format_pack_manifest
        elif args.pack_action == "install":
            data = packs.install_pack(
                args.case_dir,
                args.pack_id,
                profile=args.profile,
                source_root=args.source_root or None,
                target_root=args.target_root or None,
                from_upstream=args.from_upstream,
                include_optional=args.include_optional,
                model_filter=args.model or None,
                allow_noncommercial=cli_explicit_nc,
                accept_gated_terms=cli_explicit_gt,
                commercial_only=cli_co,
                enable=args.enable,
                dry_run=args.dry_run,
            )
            fmt_fn = packs.format_pack_install
        else:
            data = packs.run_pack(
                args.case_dir,
                args.pack_id,
                profile=args.profile,
                list_actions=args.list_actions,
                model=args.model or None,
                input_path=args.input or None,
                output_path=args.output or None,
                model_root=args.model_root or None,
                task=args.task or None,
                dry_run=args.dry_run,
                allow_noncommercial=cli_explicit_nc,
                accept_gated_terms=cli_explicit_gt,
                commercial_only=cli_co,
            )
            fmt_fn = packs.format_pack_run
        data = packs._sanitize_obj(data)
        exit_rc = int(data.get("exit_code", 0)) if args.pack_action == "run" else 0
        if args.json:
            if exit_rc != 0:
                print(json.dumps(data, ensure_ascii=False, indent=2))
                sys.exit(exit_rc)
            res = data
        else:
            print(fmt_fn(data))
            if exit_rc != 0:
                sys.exit(exit_rc)
            res = None
    elif args.cmd == "profile":
        if args.profile_action == "list":
            res = profiles.list_profiles(args.patient_dir)
        else:
            res = profiles.init_profile(
                args.patient_dir,
                args.slug,
                name=args.name,
                sex=args.sex,
                birth_year=args.birth_year,
                display_label=args.label,
                root=args.root,
                set_default=args.set_default,
                aliases=args.alias or None,
            )
    elif args.cmd == "triage":
        res = profiles.triage_identity(
            args.patient_dir,
            name=args.name,
            sex=args.sex,
            birth_year=args.birth_year,
            age=args.age,
            as_of_year=args.as_of_year,
        )
    elif args.cmd == "add-labs":
        res = cmd_add_labs(args)
    elif args.cmd == "audit-labs":
        repo_dir = sync.patient_root(args.patient_dir)
        pdir = profiles.resolve_profile_dir(repo_dir, args.profile)
        paths = sync.docs_on_disk(pdir)
        files = {p: profiles.assert_no_symlinks_in_relpath(pdir, p).read_text(encoding="utf-8") for p in paths}
        res = clinical.clinical_overview(
            files, "working-tree", age=args.age, sex=args.sex,
            weight_kg=args.weight_kg, height_cm=args.height_cm,
        )
    elif args.cmd == "plot-labs":
        from . import plotter
        repo_dir = sync.patient_root(args.patient_dir)
        eff_prof, pdir = profiles.resolve_profile(repo_dir, args.profile)
        st_d = profiles.default_state_dir(repo_dir, eff_prof, pdir)
        out = Path(args.out) if args.out else (st_d / "lab-trends.png")
        names = [x.strip() for x in args.tests.split(",") if x.strip()]
        saved = plotter.plot_labs(pdir, names, out, title=args.title)
        res = {"saved": str(saved), "tests": names}
    elif args.cmd == "sync":
        if args.action == "pull":
            res = {"commit": sync.pull(args.patient_dir, expected_repo=args.repo)}
        elif args.action == "review":
            res = {"approval": sync.review(args.patient_dir, args.rest, expected_repo=args.repo)}
        else:
            if not args.rest:
                raise ValueError("approval digest required for sync push")
            res = {"commit": sync.push(args.patient_dir, args.rest[0], expected_repo=args.repo)}
    elif args.cmd == "import-fhir":
        from . import interop
        res = interop.import_fhir_bundle(
            args.patient_dir, args.bundle_path,
            source_label=args.source_label, profile=getattr(args, "profile", None),
        )
    elif args.cmd == "import-dicomweb":
        from . import interop
        repo_dir = sync.patient_root(args.patient_dir)
        eff_prof, pdir = profiles.resolve_profile(repo_dir, getattr(args, "profile", None))
        safe_study = interop._safe_study_name(args.study_name)
        study_dest = profiles.assert_no_symlinks_in_relpath(pdir, Path("raw") / safe_study)
        raw_b = Path(args.payload_path).read_bytes()
        res = interop.unpack_dicomweb_multipart(raw_b, args.content_type, study_dest)
        if eff_prof is not None:
            res["profile"] = eff_prof
    elif args.cmd == "import-nifti":
        from . import interop
        res = interop.import_nifti_volume(
            args.patient_dir, args.nifti_path,
            study_name=args.study_name, modality=args.modality,
            profile=getattr(args, "profile", None),
        )
    elif args.cmd == "export-dicom-seg":
        from . import dicom_seg
        eff_prof = profiles.effective_selector(getattr(args, "profile", None))
        if args.patient_dir:
            repo_dir = sync.patient_root(args.patient_dir)
            eff_prof, pdir = profiles.resolve_profile(repo_dir, eff_prof)
            st_target = Path(args.state_dir).resolve() if args.state_dir else profiles.default_state_dir(repo_dir, eff_prof, pdir)
        elif args.state_dir:
            st_target = Path(args.state_dir).resolve()
        else:
            raise ValueError("--state-dir or --patient-dir required for export-dicom-seg")
        old_h = os.environ.get("MEDCARE_HOME")
        old_p = os.environ.get("MEDCARE_PROFILE")
        os.environ["MEDCARE_HOME"] = str(st_target)
        if eff_prof is not None:
            os.environ["MEDCARE_PROFILE"] = eff_prof
        try:
            structs = [x.strip() for x in args.structures.split(",") if x.strip()]
            res = dicom_seg.export_dicom_seg(args.token, args.series, structs, out_dcm_path=args.out)
        finally:
            if old_h is None:
                os.environ.pop("MEDCARE_HOME", None)
            else:
                os.environ["MEDCARE_HOME"] = old_h
            if old_p is None:
                os.environ.pop("MEDCARE_PROFILE", None)
            else:
                os.environ["MEDCARE_PROFILE"] = old_p
    elif args.cmd == "family-pack":
        from . import family, ward
        commit, files, eff_prof, rel_root, ws_id, _ = ward._load_case_context(
            sync.patient_root(args.patient_dir),
            records_json=args.records_json,
            profile=getattr(args, "profile", None),
        )
        res = family.build_family_care_pack(
            files, commit, args.out_dir, age=args.age, sex=args.sex,
            imaging_token=args.imaging_token, clinic_date=args.clinic_date,
            profile=eff_prof, profile_root=rel_root, workspace_id=ws_id,
        )
    elif args.cmd == "mdt-deck":
        from . import ward
        res = ward.build_mdt_deck_html(
            args.patient_dir, args.out, case_title=args.title,
            age=args.age, sex=args.sex, weight_kg=args.weight_kg, height_cm=args.height_cm,
            profile=getattr(args, "profile", None),
        )
    elif args.cmd == "ward":
        from . import ward
        if args.ward_action == "init":
            res = ward.init_ward(args.ward_dir, department_name=args.department)
        elif args.ward_action == "add-case":
            res = ward.add_case(args.ward_dir, args.case_id, bed_label=args.bed)
        elif args.ward_action == "check-isolation":
            res = ward.verify_ward_isolation(args.ward_dir)
        else:
            res = ward.build_ward_round_board_html(args.ward_dir, args.out)
    elif args.cmd == "reconcile":
        from . import reconcile, ward
        prof = profiles.effective_selector(getattr(args, "profile", None))
        commit, files = ("none", {})
        eff_prof, rel_root, ws_id = (prof, None, None)
        if args.patient_dir:
            repo_dir = sync.patient_root(args.patient_dir)
            ws_id = profiles.workspace_id_for(repo_dir)
            if args.records_json or args.target in ("check1", "check5", "check6", "all"):
                commit, files, eff_prof, rel_root, ws_id, pdir = ward._load_case_context(
                    repo_dir, records_json=args.records_json, profile=prof
                )
            else:
                eff_prof, pdir = profiles.resolve_profile(repo_dir, prof)
                rel_root = "." if pdir == repo_dir else pdir.relative_to(repo_dir).as_posix()
            p_st = profiles.default_state_dir(repo_dir, eff_prof, pdir)
            st_dir = args.state_dir or (str(p_st) if p_st.is_dir() else "")
        else:
            st_dir = args.state_dir or ""
            if args.records_json:
                rj = Path(args.records_json)
                if rj.is_symlink():
                    raise ValueError(f"symlink forbidden: {rj}")
                d = json.loads(reconcile._read_bytes_cli(rj).decode("utf-8"))
                profiles.verify_snapshot_profile(d, prof, str(rj))
                commit, files = d["commit"], d["files"]
        en_plugins = [x.strip() for x in args.plugins.split(",") if x.strip()] if args.plugins else None
        if args.target == "check1":
            res = reconcile.check1_conservation(files, state_dir=st_dir or None)
        elif args.target == "check2":
            res = reconcile.check2_architecture()
        elif args.target == "check3":
            res = reconcile.check3_code_coverage(state_dir=st_dir or None, enabled_plugins=en_plugins)
        elif args.target == "check4":
            res = reconcile.check4_deployment_parity(patient_dir=args.patient_dir or None, install_dest=args.install_dest or None, vm_config=args.vm_config or None, bot_soul=args.bot_soul or None, profile=prof)
        elif args.target == "check5":
            res = reconcile.check5_empirical_ground_truth(files, commit, state_dir=st_dir or None, token=args.imaging_token, age=args.age, sex=args.sex)
        elif args.target == "check6":
            res = reconcile.check6_report_manifests(
                args.reports_dir, expected_commit=commit, expected_token=args.imaging_token,
                expected_engine_head=reconcile.engine_git_head(), files=files or None,
                age=args.age, sex=args.sex, state_dir=st_dir or None,
                expected_profile=eff_prof, expected_profile_root=rel_root, expected_workspace_id=ws_id,
            )
        else:
            res = reconcile.run_all_six_checks(
                files, commit, state_dir=st_dir or None, token=args.imaging_token,
                patient_dir=args.patient_dir or None, install_dest=args.install_dest or None,
                vm_config=args.vm_config or None, bot_soul=args.bot_soul or None,
                reports_dir=args.reports_dir or None, enabled_plugins=en_plugins,
                age=args.age, sex=args.sex, profile=prof,
            )
        verdict = res.get("overall_verdict") or res.get("verdict")
        if verdict != "PASS":
            print(json.dumps(res, ensure_ascii=False, indent=2))
            sys.exit(1)
    elif args.cmd == "render-reports":
        from . import reconcile, ward
        repo_dir = sync.patient_root(args.patient_dir)
        prof = profiles.effective_selector(getattr(args, "profile", None))
        commit, files, eff_prof, rel_root, ws_id, pdir = ward._load_case_context(
            repo_dir, records_json=args.records_json, profile=prof
        )
        if not commit or commit == "working-tree":
            raise ValueError("render-reports requires an immutable commit (run prepare or git commit/refresh first)")
        p_st = profiles.default_state_dir(repo_dir, eff_prof, pdir)
        st_dir = args.state_dir or (str(p_st) if p_st.is_dir() else "")
        rdir = Path(args.reports_dir).resolve(strict=True)
        if args.rebuild_mdt_file:
            ward.build_mdt_deck_html(
                repo_dir, rdir / args.rebuild_mdt_file,
                age=args.age, sex=args.sex,
                records_json=args.records_json, imaging_token=args.imaging_token,
                profile=eff_prof,
            )
        from . import portal_index
        portal_excl, portal_errs = portal_index.load_verified_portal_outputs_in_dir(rdir, recursive=False)
        if portal_errs:
            raise RuntimeError(f"invalid portal metadata in {rdir}: {portal_errs}")
        e_head = reconcile.engine_git_head()
        stamped = []
        for hp in sorted(rdir.glob("*.html")):
            if portal_index.is_verified_portal_bytes(hp.name, hp.read_bytes(), portal_excl):
                continue
            mf = reconcile.stamp_html_report_manifest(
                hp, report_id=hp.stem, records_commit=commit,
                imaging_token=args.imaging_token, engine_head=e_head,
                files=files, age=args.age, sex=args.sex, state_dir=st_dir or None,
                profile=eff_prof, profile_root=rel_root, workspace_id=ws_id,
            )
            stamped.append({"file": hp.name, "claims_verified": mf["claims_verified_count"], "manifest_sha256": mf["manifest_sha256"][:16]})
        c6 = reconcile.check6_report_manifests(
            rdir, expected_commit=commit,
            expected_token="" if args.imaging_token == "not_applicable" else args.imaging_token,
            expected_engine_head=e_head, files=files, age=args.age, sex=args.sex, state_dir=st_dir or None,
            expected_profile=eff_prof, expected_profile_root=rel_root, expected_workspace_id=ws_id,
        )
        if c6["verdict"] != "PASS":
            raise RuntimeError(f"check6 verification failed after stamping: {c6['violations']}")
        res = {"records_commit": commit, "engine_head": e_head, "stamped_reports": stamped, "check6_verdict": c6["verdict"]}
    elif args.cmd == "build-papers":
        from . import family, ward
        repo_dir = sync.patient_root(args.patient_dir)
        prof = profiles.effective_selector(getattr(args, "profile", None))
        commit, files, eff_prof, rel_root, ws_id, pdir = ward._load_case_context(
            repo_dir, records_json=args.records_json, profile=prof
        )
        p_st = profiles.default_state_dir(repo_dir, eff_prof, pdir)
        st_dir = args.state_dir or (str(p_st) if p_st.is_dir() else "")
        res = family.build_zero_layer_papers(
            files, commit, args.out_dir, age=args.age, sex=args.sex,
            imaging_token=args.imaging_token, clinic_date=args.clinic_date, state_dir=st_dir or None,
            profile=eff_prof, profile_root=rel_root, workspace_id=ws_id,
        )
        if getattr(args, "build_index", False):
            from . import portal_index
            res["portal_index"] = portal_index.build_portal_index(args.out_dir)
    elif args.cmd == "build-index":
        from . import portal_index
        if args.reports_dir and args.reports_dir_pos and args.reports_dir != args.reports_dir_pos:
            p.error("conflicting positional reports_dir and --reports-dir")
        eff_rdir = args.reports_dir or args.reports_dir_pos
        if not eff_rdir:
            p.error("reports_dir or --reports-dir is required")
        try:
            res = portal_index.build_portal_index(
                eff_rdir,
                manifest_path=args.manifest or None,
                aliases_file=args.aliases_file or None,
                output=args.output or None,
                mode=args.mode,
                standalone=args.standalone,
                force=args.force,
                title=args.title,
                subtitle=args.subtitle,
            )
        except (ValueError, TypeError, KeyError, FileNotFoundError, FileExistsError, PermissionError, RuntimeError, OSError) as exc:
            if args.json:
                print(json.dumps({"schema": portal_index.PORTAL_SCHEMA, "ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"medcare build-index: error: {exc}", file=sys.stderr)
            sys.exit(1)
    elif args.cmd == "build-cards":
        from . import cards
        try:
            card_res = cards.build_cards(
                args.spec,
                args.out,
                export_prompts=args.export_prompts or None,
                render_png=args.render_png,
                image_studio=args.image_studio or None,
                allow_extra_exams=args.allow_extra_exams,
            )
        except (ValueError, TypeError, KeyError, FileNotFoundError, PermissionError, RuntimeError, OSError) as exc:
            if args.json:
                print(json.dumps({"schema": cards.CARDS_SCHEMA, "status": "ERROR", "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"medcare build-cards: error: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            res = card_res
        else:
            print(cards.format_cards_text(card_res))
            res = None
    elif args.cmd == "verify-all":
        from . import reconcile, ward
        repo_dir = sync.patient_root(args.patient_dir)
        prof = profiles.effective_selector(getattr(args, "profile", None))
        commit, files, eff_prof, _, _, pdir = ward._load_case_context(
            repo_dir, records_json=args.records_json, profile=prof
        )
        p_st = profiles.default_state_dir(repo_dir, eff_prof, pdir)
        st_dir = args.state_dir or (str(p_st) if p_st.is_dir() else "")
        en_plugins = [x.strip() for x in args.plugins.split(",") if x.strip()] if args.plugins else None
        rdir = Path(args.reports_dir).resolve(strict=True)
        six = reconcile.run_all_six_checks(
            files, commit, state_dir=st_dir or None, token=args.imaging_token,
            patient_dir=str(repo_dir), install_dest=args.install_dest or None,
            vm_config=args.vm_config or None, bot_soul=args.bot_soul or None,
            reports_dir=str(rdir), enabled_plugins=en_plugins, age=args.age, sex=args.sex,
            profile=eff_prof,
        )
        paper_files = [hp for hp in sorted(rdir.glob("*.html")) if 'class="paper"' in hp.read_text(encoding="utf-8")]
        lay_violations = []
        for pf in paper_files:
            la = reconcile.audit_html_layout(pf, browser_cjk=args.browser_cjk, zero_layer=True)
            lay_violations.extend(la["violations"])
        all_lay = reconcile.audit_html_layout(rdir, browser_cjk=False, zero_layer=False)
        lay_violations.extend(all_lay["violations"])
        ok = (six["overall_verdict"] == "PASS") and (not lay_violations)
        res = {
            "overall_verdict": "PASS" if ok else "FAIL",
            "reconcile_six": six,
            "zero_layer_papers_checked": len(paper_files),
            "layout_violations": lay_violations,
        }
        if not ok:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            sys.exit(1)
    elif args.cmd == "check-layout":
        from . import reconcile
        res = reconcile.audit_html_layout(
            args.target_path,
            browser_cjk=args.browser_cjk,
            max_printable_px=args.max_printable_px,
            zero_layer=args.zero_layer,
            export_pdf_dir=args.export_pdf_dir or None,
        )
        if res["verdict"] != "PASS":
            print(json.dumps(res, ensure_ascii=False, indent=2))
            sys.exit(1)
    elif args.cmd == "runtime":
        from . import container_runtime
        try:
            if args.write_status:
                plan_rt = container_runtime.resolve_runtime_plan(
                    probe_gpu=args.probe_gpu,
                    state=args.state or "READY",
                )
                container_runtime.write_runtime_status(args.write_status, plan_rt)
            else:
                plan_rt = container_runtime.inspect_runtime(
                    status_path=args.status_file or None,
                    probe_gpu=args.probe_gpu,
                    probe_live=args.probe_live,
                    state=args.state,
                )
        except (ValueError, RuntimeError, PermissionError, OSError) as exc:
            if args.json:
                print(json.dumps({"schema": container_runtime.SCHEMA, "ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"medcare runtime: error: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            res = plan_rt
        else:
            print(container_runtime.format_startup_banner(plan_rt))
            res = None
    elif args.cmd == "intake-commit":
        import csv, io, subprocess
        from . import interop, reconcile
        repo_dir = sync.patient_root(args.patient_dir)
        prof = profiles.effective_selector(getattr(args, "profile", None))
        eff_prof, pdir = profiles.resolve_profile(repo_dir, prof)
        rel_root = "." if pdir == repo_dir else pdir.relative_to(repo_dir).as_posix()
        rel_prefix = "" if rel_root == "." else (rel_root + "/")
        ws_id = profiles.workspace_id_for(repo_dir)
        touched = []
        if args.from_labs_csv:
            cmd_add_labs(argparse.Namespace(patient_dir=str(repo_dir), from_csv=args.from_labs_csv, profile=eff_prof))
            touched.append(rel_prefix + "records/labs/results.csv")
        for flag_rows, rel, hdr in [
            (args.vital, "records/vitals_io.csv", sync.VITALS_HEADER),
            (args.event, "records/events.csv", sync.EVENTS_HEADER),
            (args.med, "records/medications.csv", sync.MED_HEADER),
        ]:
            if flag_rows:
                existing = interop._read_or_init_csv(profiles.assert_no_symlinks_in_relpath(pdir, rel), hdr)
                for raw_line in flag_rows:
                    parsed_r = next(csv.reader(io.StringIO(raw_line)))
                    existing.append([x.strip() for x in parsed_r])
                interop._write_validated_csv(pdir, rel, hdr, existing)
                git_rel = rel_prefix + rel
                if git_rel not in touched:
                    touched.append(git_rel)
        paths = sync.docs_on_disk(pdir)
        files = {p: profiles.assert_no_symlinks_in_relpath(pdir, p).read_text(encoding="utf-8") for p in paths}
        c1 = reconcile.check1_conservation(files)
        if c1["verdict"] != "PASS":
            print(json.dumps(c1, ensure_ascii=False, indent=2))
            sys.exit(1)
        if args.repo and touched:
            appr = sync.review(repo_dir, touched, expected_repo=args.repo)
            commit = sync.push(repo_dir, appr, expected_repo=args.repo)
            if args.install_dest:
                env_sub = dict(os.environ, MEDCARE_PATIENT_DIR=str(repo_dir), MEDCARE_EXPECTED_REMOTE=args.repo, MEDCARE_INSTALL_DEST=args.install_dest)
                if eff_prof is not None:
                    env_sub["MEDCARE_PROFILE"] = eff_prof
                else:
                    env_sub.pop("MEDCARE_PROFILE", None)
                subprocess.run(["bash", str(ENGINE_ROOT / "scripts/refresh.sh")], env=env_sub, check=True)
        else:
            snap_dest = profiles.default_state_dir(repo_dir, eff_prof, pdir) / "records.json"
            snap = sync.publish_snapshot(repo_dir, snap_dest, profile=eff_prof)
            commit = snap["commit"]
        if args.reports_dir:
            p_st = profiles.default_state_dir(repo_dir, eff_prof, pdir)
            st_dir = str(p_st) if p_st.is_dir() else None
            rdir = Path(args.reports_dir).resolve(strict=True)
            from . import portal_index
            portal_excl, portal_errs = portal_index.load_verified_portal_outputs_in_dir(rdir, recursive=False)
            if portal_errs:
                raise RuntimeError(f"invalid portal metadata in {rdir}: {portal_errs}")
            e_head = reconcile.engine_git_head()
            for hp in sorted(rdir.glob("*.html")):
                if portal_index.is_verified_portal_bytes(hp.name, hp.read_bytes(), portal_excl):
                    continue
                reconcile.stamp_html_report_manifest(
                    hp, report_id=hp.stem, records_commit=commit,
                    imaging_token=args.imaging_token, engine_head=e_head,
                    files=files, state_dir=st_dir,
                    profile=eff_prof, profile_root=rel_root, workspace_id=ws_id,
                )
        res = {"commit": commit, "touched_files": touched, "check1_verdict": c1["verdict"]}
        if eff_prof is not None:
            res["profile"] = eff_prof
    if res is not None:
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
