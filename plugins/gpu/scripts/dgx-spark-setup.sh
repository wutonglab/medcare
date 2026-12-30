#!/usr/bin/env bash
# Provision 1x NVIDIA DGX Spark (GB10 Grace Blackwell aarch64 / x86_64 CUDA) as a Stateless Zero-PHI MedCare GPU Plugin Worker
# Usage on the GPU host:
#   sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_ED25519_PUBKEY_FILE> [--prewarm-weights]
#   bash plugins/gpu/scripts/dgx-spark-setup.sh --user-mode <CALLER_IPV4> <CALLER_ED25519_PUBKEY_FILE> [--prewarm-weights]
set -euo pipefail

usage() {
  echo "Usage:"
  echo "  sudo bash plugins/gpu/scripts/dgx-spark-setup.sh <CALLER_IPV4> <CALLER_PUBKEY_FILE> [--prewarm-weights]"
  echo "  bash plugins/gpu/scripts/dgx-spark-setup.sh --user-mode <CALLER_IPV4> <CALLER_PUBKEY_FILE> [--prewarm-weights]"
  exit 2
}

encode_openssh_worker_cmd() {
  python3 -c '
import shlex, sys

def openssh_opt_dequote(s: str, pos: int = 0):
    if pos >= len(s) or s[pos] != "\"":
        raise ValueError("missing opening quote")
    pos += 1
    out = []
    while pos < len(s) and s[pos] != "\"":
        if s[pos] == "\\" and pos + 1 < len(s) and s[pos + 1] == "\"":
            pos += 1
        out.append(s[pos])
        pos += 1
    if pos >= len(s) or s[pos] != "\"":
        raise ValueError("missing end quote")
    return "".join(out), pos + 1

wp = sys.argv[1]
if not wp or not wp.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in wp) or "\\\"" in wp or wp.endswith("\\"):
    raise ValueError(f"unsupported characters in worker path for OpenSSH ForceCommand: {wp!r}")
cmd = shlex.quote(wp)
if "\\\"" in cmd or cmd.endswith("\\"):
    raise ValueError(f"unrepresentable OpenSSH ForceCommand: {wp!r}")
enc = cmd.replace("\"", "\\\"")
deq, end_i = openssh_opt_dequote("\"" + enc + "\"", 0)
if end_i != len(enc) + 2 or deq != cmd or shlex.split(deq) != [wp]:
    raise ValueError(f"OpenSSH opt_dequote round-trip mismatch for {wp!r}")
sys.stdout.write(enc)
' "$1"
}

resolve_gpu_setup_paths() {
  local user_mode=0
  if [[ "${1:-}" == "--user-mode" ]]; then
    user_mode=1
  fi
  local resolved_lines
  resolved_lines="$(python3 -c '
import os, shlex, sys
from pathlib import Path

def _has_ctrl(s: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in s)

def _clean_path(raw: str, label: str, *, require_abs: bool = False) -> str:
    if not raw or not raw.strip() or _has_ctrl(raw):
        raise ValueError(f"invalid {label}: {raw!r}")
    if require_abs and not raw.startswith("/"):
        raise ValueError(f"{label} must be absolute: {raw!r}")
    if ".." in Path(raw).parts:
        raise ValueError(f"parent traversal forbidden in {label}: {raw!r}")
    exp = raw if require_abs else os.path.expanduser(raw)
    if not exp or not exp.strip() or _has_ctrl(exp) or ".." in Path(exp).parts:
        raise ValueError(f"invalid expanded {label}: {exp!r}")
    norm = os.path.normpath(exp) if require_abs else os.path.abspath(exp)
    if not norm or norm == "/" or not norm.startswith("/") or _has_ctrl(norm):
        raise ValueError(f"invalid normalized {label}: {norm!r}")
    return norm

user_mode = sys.argv[1] == "1"
if user_mode:
    home_norm = _clean_path(os.environ.get("HOME", ""), "HOME", require_abs=True)
    default_dest = os.path.join(home_norm, "medcare-gpu")
else:
    default_dest = "/opt/medcare-gpu"

raw_env_dest = os.environ.get("MEDCARE_GPU_DEST", "")
dest_dir = _clean_path(raw_env_dest if raw_env_dest != "" else default_dest, "MEDCARE_GPU_DEST")
wp = os.path.join(dest_dir, "run-worker")
if _has_ctrl(wp) or "\\\"" in wp or wp.endswith("\\"):
    raise ValueError(f"unsupported worker path for OpenSSH ForceCommand: {wp!r}")
q_wp = shlex.quote(wp)
if "\\\"" in q_wp or q_wp.endswith("\\"):
    raise ValueError(f"unrepresentable OpenSSH ForceCommand: {wp!r}")

raw_env_ts = os.environ.get("TOTALSEG_HOME_DIR", "")
ts_home = _clean_path(raw_env_ts if raw_env_ts != "" else os.path.join(dest_dir, "totalseg-home"), "TOTALSEG_HOME_DIR")
weights_dir = _clean_path(os.path.join(dest_dir, "weights"), "WEIGHTS_DIR")

raw_env_mr = os.environ.get("MEDCARE_MODEL_ROOT", "")
if _has_ctrl(raw_env_mr):
    raise ValueError(f"invalid MEDCARE_MODEL_ROOT: {raw_env_mr!r}")
model_root = _clean_path(raw_env_mr, "MEDCARE_MODEL_ROOT") if raw_env_mr.strip() else ""

for out_line in (dest_dir, ts_home, weights_dir, model_root, "OK"):
    print(out_line)
' "$user_mode")"
  local _ok_tag=""
  {
    IFS= read -r DEST_DIR
    IFS= read -r TOTALSEG_HOME_TARGET
    IFS= read -r WEIGHTS_DIR
    IFS= read -r MODEL_ROOT_TARGET
    IFS= read -r _ok_tag
  } <<< "$resolved_lines"
  [[ "$_ok_tag" == "OK" ]]
  encode_openssh_worker_cmd "$DEST_DIR/run-worker" >/dev/null
  TOTALSEG_WEIGHTS_TARGET="$WEIGHTS_DIR/.totalsegmentator/nnunet/results"
}

run_as_gpu_user() {
  sudo -u medcare-gpu "$@"
}

create_gpu_runtime_dirs() {
  if [[ "${1:-}" == "--user-mode" ]]; then
    install -d -m 0750 "$DEST_DIR" "$DEST_DIR/medcare_gpu_plugin"
    install -d -m 0700 "$WEIGHTS_DIR" "$TOTALSEG_HOME_TARGET"
  else
    install -d -o root -g medcare-gpu -m 0750 "$DEST_DIR" "$DEST_DIR/medcare_gpu_plugin" /var/lib/medcare-gpu-login /var/lib/medcare-gpu-login/.ssh
    install -d -o medcare-gpu -g medcare-gpu -m 0700 "$WEIGHTS_DIR" "$TOTALSEG_HOME_TARGET"
  fi
}

write_pip_constraints() {
  local arch="$1"
  local out_file="$DEST_DIR/pip-constraints.txt"
  if [[ "$arch" == "aarch64" ]]; then
    printf '%s\n' \
      "torch==2.11.0+cu130" \
      "torchvision==0.26.0+cu130" \
      "torchaudio==2.11.0+cu130" > "$out_file"
  else
    "$DEST_DIR/venv/bin/python" -c '
import importlib.metadata as m
for pkg in ("torch", "torchvision", "torchaudio"):
    print(f"{pkg}=={m.version(pkg)}")
' > "$out_file"
  fi
  chmod 0644 "$out_file"
}

install_worker_and_entrypoint() {
  local plugin_root="$1"
  local py_bin="$2"
  local user_mode=0
  if [[ "${3:-}" == "--user-mode" ]]; then
    user_mode=1
  fi
  printf '"""Worker package."""\n' > "$DEST_DIR/medcare_gpu_plugin/__init__.py"
  chmod 0640 "$DEST_DIR/medcare_gpu_plugin/__init__.py"
  if [[ $user_mode == 1 ]]; then
    install -m 0640 "$plugin_root/medcare_gpu_plugin/worker.py" "$DEST_DIR/medcare_gpu_plugin/worker.py"
    env PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import ensure_totalseg_runtime_config
ensure_totalseg_runtime_config(sys.argv[1], sys.argv[2])
' "$TOTALSEG_HOME_TARGET" "$WEIGHTS_DIR"
  else
    chgrp medcare-gpu "$DEST_DIR/medcare_gpu_plugin/__init__.py"
    install -m 0640 -g medcare-gpu "$plugin_root/medcare_gpu_plugin/worker.py" "$DEST_DIR/medcare_gpu_plugin/worker.py"
    run_as_gpu_user env PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import ensure_totalseg_runtime_config
ensure_totalseg_runtime_config(sys.argv[1], sys.argv[2])
' "$TOTALSEG_HOME_TARGET" "$WEIGHTS_DIR"
  fi

  {
    printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' '[ -z "${SSH_ORIGINAL_COMMAND:-}" ] || exit 126' 'umask 077'
    printf 'export PATH=%q\n' "$DEST_DIR/venv/bin:/usr/local/bin:/usr/bin:/bin"
    printf 'export HOME=%q\n' "$WEIGHTS_DIR"
    printf 'export TOTALSEG_HOME_DIR=%q\n' "$TOTALSEG_HOME_TARGET"
    if [[ -n "${MODEL_ROOT_TARGET:-}" ]]; then
      printf 'export MEDCARE_MODEL_ROOT=%q\n' "$MODEL_ROOT_TARGET"
    fi
    printf '%s\n' 'export HF_HUB_OFFLINE=1' 'export TRANSFORMERS_OFFLINE=1'
    printf 'export PYTHONPATH=%q\n' "$DEST_DIR"
    printf 'exec %q -B -s -m medcare_gpu_plugin.worker\n' "$py_bin"
  } > "$DEST_DIR/run-worker"

  if [[ $user_mode == 0 ]]; then
    chown root:medcare-gpu "$DEST_DIR/run-worker"
  fi
  chmod 0750 "$DEST_DIR/run-worker"
}

install_authorized_key() {
  local caller_ip="$1"
  local pubkey_file="$2"
  local user_mode=0
  if [[ "${3:-}" == "--user-mode" ]]; then
    user_mode=1
  fi
  local self_ips
  self_ips="$(hostname -I 2>/dev/null | tr ' ' ',' | sed 's/,$//' || true)"
  local cmd_escaped
  cmd_escaped="$(encode_openssh_worker_cmd "$DEST_DIR/run-worker")"
  if [[ $user_mode == 0 ]]; then
    local pubkey_clean
    pubkey_clean="$(awk '{print $1, $2}' "$pubkey_file")"
    printf 'restrict,from="%s%s",command="%s" %s\n' \
      "$caller_ip" "${self_ips:+,$self_ips}" "$cmd_escaped" "$pubkey_clean" > /var/lib/medcare-gpu-login/.ssh/authorized_keys
    chown root:medcare-gpu /var/lib/medcare-gpu-login/.ssh/authorized_keys
    chmod 0640 /var/lib/medcare-gpu-login/.ssh/authorized_keys
    return 0
  fi

  # .authorized_keys.medcare.lock flock(LOCK_EX) guarantees zero lost updates across concurrent installer runs sharing this lock;
  # concurrent external non-locking editors are best-effort detected via the adjacent pre-replace lstat snapshot check + retry.
  python3 -c '
import errno, fcntl, ipaddress, os, re, shlex, stat, sys

caller_ip, pubkey_file, self_ips, dest_dir, cmd_escaped = sys.argv[1:6]

def openssh_opt_dequote(s: str, pos: int = 0):
    if pos >= len(s) or s[pos] != "\"":
        raise ValueError("missing opening quote")
    pos += 1
    out = []
    while pos < len(s) and s[pos] != "\"":
        if s[pos] == "\\" and pos + 1 < len(s) and s[pos + 1] == "\"":
            pos += 1
        out.append(s[pos])
        pos += 1
    if pos >= len(s) or s[pos] != "\"":
        raise ValueError("missing end quote")
    return "".join(out), pos + 1

worker_path = os.path.join(dest_dir, "run-worker")
expected_cmd = shlex.quote(worker_path)
deq_check, end_idx = openssh_opt_dequote("\"" + cmd_escaped + "\"", 0)
if end_idx != len(cmd_escaped) + 2 or deq_check != expected_cmd or shlex.split(deq_check) != [worker_path]:
    raise ValueError(f"OpenSSH opt_dequote verification failed for {worker_path!r}")

raw_env_home = os.environ.get("HOME", "")
if not raw_env_home or not raw_env_home.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw_env_home):
    raise ValueError("invalid HOME for --user-mode")
home_raw = os.path.normpath(raw_env_home)
if not home_raw or home_raw == "/" or not os.path.isabs(home_raw) or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in home_raw):
    raise ValueError("invalid HOME for --user-mode")
home_st = os.lstat(home_raw)
if stat.S_ISLNK(home_st.st_mode) or not stat.S_ISDIR(home_st.st_mode):
    raise ValueError(f"HOME must be a non-symlink directory: {home_raw}")

from_ips = []
for raw_tok in [x.strip() for x in caller_ip.split(",") if x.strip()]:
    ipaddress.ip_network(raw_tok, strict=False)
    if raw_tok not in from_ips:
        from_ips.append(raw_tok)
if not from_ips:
    raise ValueError("caller IP required")
for raw_tok in [x.strip() for x in self_ips.split(",") if x.strip()] + ["127.0.0.1"]:
    try:
        ipaddress.ip_network(raw_tok, strict=False)
    except ValueError:
        continue
    if raw_tok not in from_ips:
        from_ips.append(raw_tok)

o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)
pfd = os.open(pubkey_file, os.O_RDONLY | o_nofollow)
try:
    pst = os.fstat(pfd)
    if not stat.S_ISREG(pst.st_mode) or pst.st_size <= 0 or pst.st_size > 65536:
        raise ValueError(f"invalid public key file: {pubkey_file}")
    p_chunks = []
    while True:
        pbuf = os.read(pfd, 65536)
        if not pbuf:
            break
        p_chunks.append(pbuf)
    pub_raw = b"".join(p_chunks).decode("utf-8")
finally:
    os.close(pfd)

pub_lines = [ln.strip() for ln in pub_raw.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
if len(pub_lines) != 1:
    raise ValueError("public key file must contain exactly one key line")
pub_parts = pub_lines[0].split()
if len(pub_parts) < 2 or not re.fullmatch(r"(?:ssh|ecdsa|sk-ssh|sk-ecdsa)-[A-Za-z0-9@._-]+", pub_parts[0]) or not re.fullmatch(r"[A-Za-z0-9+/=]+", pub_parts[1]):
    raise ValueError("malformed OpenSSH public key")
key_type, key_b64 = pub_parts[0], pub_parts[1]
entry = f"restrict,from=\"{chr(44).join(from_ips)}\",command=\"{cmd_escaped}\" {key_type} {key_b64} medcare-stateless-worker"

ssh_path = os.path.join(home_raw, ".ssh")
try:
    os.mkdir(ssh_path, 0o700)
except FileExistsError:
    pass
try:
    dir_fd = os.open(ssh_path, os.O_RDONLY | o_dir | o_nofollow)
except OSError as exc:
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        raise ValueError(f"symlink or non-directory forbidden on {ssh_path}") from exc
    raise

def _write_full_fsync(fd: int, data: bytes) -> None:
    mv = memoryview(data)
    off = 0
    while off < len(mv):
        n = os.write(fd, mv[off:])
        if n <= 0:
            raise OSError(errno.EIO, "short write")
        off += n
    os.fsync(fd)

def _is_medcare_worker_entry(stripped_line: str) -> bool:
    if not stripped_line.startswith("restrict,"):
        return False
    c_idx = stripped_line.find("command=\"")
    if c_idx < 0:
        return False
    try:
        raw_cmd, _ = openssh_opt_dequote(stripped_line, c_idx + len("command="))
        argv = shlex.split(raw_cmd)
    except ValueError:
        return False
    return len(argv) == 1 and argv[0].endswith("/run-worker")

try:
    dir_st = os.fstat(dir_fd)
    if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.getuid():
        raise ValueError(f"unsafe ~/.ssh directory ownership: {ssh_path}")
    if dir_st.st_mode & 0o077:
        os.fchmod(dir_fd, 0o700)

    try:
        lock_fd = os.open(".authorized_keys.medcare.lock", os.O_RDWR | os.O_CREAT | o_nofollow, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("symlink forbidden on ~/.ssh/.authorized_keys.medcare.lock") from exc
        raise
    try:
        lock_st = os.fstat(lock_fd)
        if not stat.S_ISREG(lock_st.st_mode) or lock_st.st_uid != os.getuid():
            raise ValueError("unsafe ~/.ssh/.authorized_keys.medcare.lock ownership or file type")
        if lock_st.st_mode & 0o077:
            os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        published = False
        for attempt in range(4):
            existing_bytes = None
            orig_sig = None
            try:
                ak_fd = os.open("authorized_keys", os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
            except FileNotFoundError:
                ak_fd = None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError("symlink forbidden on ~/.ssh/authorized_keys") from exc
                raise

            if ak_fd is not None:
                try:
                    ak_st = os.fstat(ak_fd)
                    if not stat.S_ISREG(ak_st.st_mode) or ak_st.st_uid != os.getuid():
                        raise ValueError("unsafe ~/.ssh/authorized_keys ownership or file type")
                    orig_sig = (ak_st.st_dev, ak_st.st_ino, ak_st.st_size, ak_st.st_mtime_ns)
                    chunks = []
                    while True:
                        buf = os.read(ak_fd, 65536)
                        if not buf:
                            break
                        chunks.append(buf)
                    existing_bytes = b"".join(chunks)
                    ak_st2 = os.fstat(ak_fd)
                    after_sig = (ak_st2.st_dev, ak_st2.st_ino, ak_st2.st_size, ak_st2.st_mtime_ns)
                finally:
                    os.close(ak_fd)
                if after_sig != orig_sig or len(existing_bytes) != ak_st.st_size:
                    if attempt < 3:
                        continue
                    raise RuntimeError("concurrent modification detected while reading ~/.ssh/authorized_keys")

            existing_lines = existing_bytes.decode("utf-8", errors="surrogateescape").splitlines() if existing_bytes is not None else []
            kept_lines = []
            for ln in existing_lines:
                stripped = ln.strip()
                if stripped and not stripped.startswith("#"):
                    toks = stripped.split()
                    if key_b64 in toks:
                        is_worker_tag = any(t == "medcare-stateless-worker" or t.startswith("medcare-stateless-worker@") for t in toks)
                        if _is_medcare_worker_entry(stripped) and is_worker_tag:
                            continue
                        raise ValueError("refusing to reuse or overwrite an existing non-MedCare SSH key in ~/.ssh/authorized_keys")
                kept_lines.append(ln)

            nonce = f"{os.getpid()}.{attempt}.{os.urandom(4).hex()}"
            kept_lines.append(entry)
            new_bytes = ("\n".join(kept_lines) + "\n").encode("utf-8", errors="surrogateescape")
            tmp_name = f".authorized_keys.tmp.{nonce}"
            bak_tmp = f".authorized_keys.bak.tmp.{nonce}"

            def _cleanup_tmps():
                for fn_c in (tmp_name, bak_tmp):
                    try:
                        os.unlink(fn_c, dir_fd=dir_fd)
                    except FileNotFoundError:
                        pass

            try:
                if existing_bytes is not None:
                    bfd = os.open(bak_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=dir_fd)
                    try:
                        _write_full_fsync(bfd, existing_bytes)
                    finally:
                        os.close(bfd)

                tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=dir_fd)
                try:
                    _write_full_fsync(tfd, new_bytes)
                finally:
                    os.close(tfd)

                if orig_sig is None:
                    try:
                        os.link(tmp_name, "authorized_keys", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    except FileExistsError:
                        try:
                            cur_st = os.stat("authorized_keys", dir_fd=dir_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            cur_st = None
                        if cur_st is not None and not stat.S_ISREG(cur_st.st_mode):
                            raise ValueError("symlink forbidden on ~/.ssh/authorized_keys")
                        _cleanup_tmps()
                        if attempt < 3:
                            continue
                        raise RuntimeError("concurrent creation detected on ~/.ssh/authorized_keys; refusing to clobber")
                    _cleanup_tmps()
                    os.fsync(dir_fd)
                    published = True
                    break

                # Publish backup BEFORE the final lstat snapshot check so os.stat(authorized_keys) is immediately adjacent to os.replace!
                try:
                    bak_st = os.stat("authorized_keys.bak", dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISREG(bak_st.st_mode):
                        raise ValueError("symlink or non-regular file forbidden on ~/.ssh/authorized_keys.bak")
                except FileNotFoundError:
                    pass
                try:
                    pre_st = os.stat("authorized_keys", dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    _cleanup_tmps()
                    if attempt < 3:
                        continue
                    raise RuntimeError("concurrent unlink detected on ~/.ssh/authorized_keys; refusing to clobber")
                if not stat.S_ISREG(pre_st.st_mode):
                    raise ValueError("symlink forbidden on ~/.ssh/authorized_keys")
                if (pre_st.st_dev, pre_st.st_ino, pre_st.st_size, pre_st.st_mtime_ns) != orig_sig:
                    _cleanup_tmps()
                    if attempt < 3:
                        continue
                    raise RuntimeError("concurrent modification detected on ~/.ssh/authorized_keys; refusing to clobber")
                os.replace(bak_tmp, "authorized_keys.bak", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

                try:
                    cur_st = os.stat("authorized_keys", dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    _cleanup_tmps()
                    if attempt < 3:
                        continue
                    raise RuntimeError("concurrent unlink detected on ~/.ssh/authorized_keys; refusing to clobber")
                if not stat.S_ISREG(cur_st.st_mode):
                    raise ValueError("symlink forbidden on ~/.ssh/authorized_keys")
                if (cur_st.st_dev, cur_st.st_ino, cur_st.st_size, cur_st.st_mtime_ns) != orig_sig:
                    _cleanup_tmps()
                    if attempt < 3:
                        continue
                    raise RuntimeError("concurrent modification detected on ~/.ssh/authorized_keys; refusing to clobber")
                os.replace(tmp_name, "authorized_keys", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                os.fsync(dir_fd)
                published = True
                break
            except Exception:
                _cleanup_tmps()
                raise
        if not published:
            raise RuntimeError("failed to update ~/.ssh/authorized_keys safely")
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
finally:
    os.close(dir_fd)
' "$caller_ip" "$pubkey_file" "$self_ips" "$DEST_DIR" "$cmd_escaped"
}

run_prewarm_weights() {
  local py_bin="$1"
  local user_mode=0
  if [[ "${2:-}" == "--user-mode" ]]; then
    user_mode=1
  fi
  echo "[5/5] Pre-downloading all open Apache-2.0 TotalSegmentator v2.18.0 task weights (fail-fast) and verifying SHA-256 manifest..."
  PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import verify_existing_models_manifest
verify_existing_models_manifest(sys.argv[1])
' "$WEIGHTS_DIR"
  if [[ $user_mode == 1 ]]; then
    env PYTHONPATH="$DEST_DIR" TOTALSEG_HOME_DIR="$TOTALSEG_HOME_TARGET" TOTALSEG_WEIGHTS_PATH="$TOTALSEG_WEIGHTS_TARGET" "$py_bin" -c '
from totalsegmentator.libs import download_pretrained_weights
from medcare_gpu_plugin.worker import OPEN_PREWARM_TASK_IDS
for tid in OPEN_PREWARM_TASK_IDS:
    download_pretrained_weights(tid)
'
  else
    run_as_gpu_user env PYTHONPATH="$DEST_DIR" TOTALSEG_HOME_DIR="$TOTALSEG_HOME_TARGET" TOTALSEG_WEIGHTS_PATH="$TOTALSEG_WEIGHTS_TARGET" "$py_bin" -c '
from totalsegmentator.libs import download_pretrained_weights
from medcare_gpu_plugin.worker import OPEN_PREWARM_TASK_IDS
for tid in OPEN_PREWARM_TASK_IDS:
    download_pretrained_weights(tid)
'
  fi
  PYTHONPATH="$DEST_DIR" "$py_bin" -c '
import sys
from medcare_gpu_plugin.worker import verify_open_totalseg_prewarm
res = verify_open_totalseg_prewarm(sys.argv[1])
print("Verified open TotalSegmentator tasks (" + str(res["manifest_files"]) + " SHA-256 files):", ", ".join(res["verified_open_tasks"]))
print("NOTE — NOT prewarmed (upstream TotalSegmentator license required):", ", ".join(res["not_prewarmed_licensed_tasks"]))
print("NOTE — NOT prewarmed (provision separately via MEDCARE_MODEL_ROOT + medcare_models_manifest.json): nnunet_panorama, nnunet_panther_mr, monai_pancreas_tumor, merlin_3d, qwen25vl, torchxrayvision")
' "$WEIGHTS_DIR"
  if [[ $user_mode == 1 ]]; then
    chmod 0600 "$WEIGHTS_DIR/medcare_models_manifest.json"
  else
    chown root:medcare-gpu "$WEIGHTS_DIR/medcare_models_manifest.json"
    chmod 0640 "$WEIGHTS_DIR/medcare_models_manifest.json"
  fi
}

main() {
  umask 077
  local user_mode=0
  local prewarm=0
  local pos=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --user-mode)
        user_mode=1
        shift
        ;;
      --prewarm-weights)
        prewarm=1
        shift
        ;;
      -h|--help)
        usage
        ;;
      -*)
        echo "Unknown option: $1" >&2
        usage
        ;;
      *)
        pos+=("$1")
        shift
        ;;
    esac
  done

  [[ ${#pos[@]} -eq 2 ]] || usage
  if [[ $user_mode == 1 ]]; then
    [[ $EUID != 0 ]] || {
      echo "Error: --user-mode is for non-root accounts; omit --user-mode when running under sudo/root." >&2
      exit 2
    }
  else
    [[ $EUID == 0 ]] || usage
  fi

  local caller_ip="${pos[0]}"
  local pubkey_file="${pos[1]}"
  local plugin_root
  plugin_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if [[ $user_mode == 1 ]]; then
    resolve_gpu_setup_paths --user-mode
  else
    resolve_gpu_setup_paths
  fi

  [[ -f "$pubkey_file" ]] || { echo "Public key file not found: $pubkey_file"; exit 2; }
  ssh-keygen -lf "$pubkey_file" >/dev/null

  echo "[1/5] Checking system architecture and NVIDIA Blackwell/CUDA runtime..."
  local arch
  arch="$(uname -m)"
  echo "  Architecture: $arch"
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

  if [[ $user_mode == 1 ]]; then
    echo "[2/5] Preparing isolated user-mode stateless worker directories ($DEST_DIR)..."
    create_gpu_runtime_dirs --user-mode
  else
    echo "[2/5] Creating unprivileged stateless worker account (medcare-gpu)..."
    if ! id medcare-gpu >/dev/null 2>&1; then
      useradd --system --user-group --no-create-home -d /var/lib/medcare-gpu-login -s /bin/sh medcare-gpu
    fi
    create_gpu_runtime_dirs
  fi

  echo "[3/5] Building isolated Python environment with CUDA PyTorch, SimpleITK 2.5.8, TotalSegmentator 2.18.0 & RapidOCR..."
  umask 022
  python3 -m venv "$DEST_DIR/venv"
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir --upgrade pip
  if [[ "$arch" == "aarch64" ]]; then
    "$DEST_DIR/venv/bin/pip" install --no-cache-dir \
      "torch==2.11.0+cu130" "torchvision==0.26.0+cu130" "torchaudio==2.11.0+cu130" \
      --index-url https://download.pytorch.org/whl/cu130
  else
    "$DEST_DIR/venv/bin/pip" install --no-cache-dir torch torchvision torchaudio
  fi
  write_pip_constraints "$arch"
  "$DEST_DIR/venv/bin/pip" install --no-cache-dir -c "$DEST_DIR/pip-constraints.txt" -r "$plugin_root/requirements-gpu-node.txt"
  "$DEST_DIR/venv/bin/python" -c 'import torch, torchvision, torchaudio; assert torch.cuda.is_available(); y = torch.nn.Conv3d(1, 2, 3).cuda()(torch.randn(1, 1, 8, 8, 8, device="cuda")); print("CUDA 3D Conv + torchaudio OK on:", torch.cuda.get_device_name(0), torch.__version__, torchaudio.__version__, tuple(y.shape))'

  echo "[4/5] Installing stateless Zero-PHI worker entrypoint & restricted OpenSSH key..."
  if [[ $user_mode == 1 ]]; then
    install_worker_and_entrypoint "$plugin_root" "$DEST_DIR/venv/bin/python" --user-mode
    install_authorized_key "$caller_ip" "$pubkey_file" --user-mode
  else
    install_worker_and_entrypoint "$plugin_root" "$DEST_DIR/venv/bin/python"
    install_authorized_key "$caller_ip" "$pubkey_file"
  fi

  if [[ $prewarm == 1 ]]; then
    if [[ $user_mode == 1 ]]; then
      run_prewarm_weights "$DEST_DIR/venv/bin/python" --user-mode
    else
      run_prewarm_weights "$DEST_DIR/venv/bin/python"
    fi
  else
    echo "[5/5] Skipping weight prewarm (no weights or medcare_models_manifest.json installed yet; pass --prewarm-weights or mount verified MEDCARE_MODEL_ROOT before offline inference)."
  fi

  local ssh_user="medcare-gpu"
  if [[ $user_mode == 1 ]]; then
    ssh_user="$(id -un)"
  fi
  echo "================================================================="
  echo "MedCare GPU Plugin Worker Ready at $DEST_DIR!"
  echo "Enable on MedCare VM via CLI:"
  echo "  ./bin/medcare plugin enable ~/cases/patient-01 gpu --gpu-ssh ${ssh_user}@<THIS_GPU_IP> --gpu-key ~/.ssh/gpu_id --gpu-known-hosts ~/.ssh/gpu_known_hosts"
  echo "Or in /etc/medcare.json:"
  echo "  \"plugins\": [\"gpu\"], \"plugin_configs\": {\"gpu\": {\"ssh\": \"${ssh_user}@<THIS_GPU_IP>\", \"ssh_key\": \"...\", \"known_hosts\": \"...\"}}"
  echo "================================================================="
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
