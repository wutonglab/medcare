#!/usr/bin/env bash
# Resource-adaptive entrypoint for unified MedCare CPU containers (`core` & `all-in-one`).
set -euo pipefail
set +x

ROOT="/opt/medcare"
if [[ ! -d "${ROOT}/src/medcare_engine" ]]; then
    ROOT="$(cd "$(dirname "$0")/.." && pwd)"
fi
PY="${MEDCARE_PYTHON:-${ROOT}/.venv/bin/python}"
[[ -x "${PY}" ]] || PY="python3"
MEDCARE_BIN="${ROOT}/bin/medcare"

# Preserve MEDCARE_PROFILE=auto|lite|standard|full for container runtime selection
# without colliding with multi-profile patient `profiles.json` slugs in subcommands.
if [[ -z "${MEDCARE_RUNTIME_PROFILE:-}" && -n "${MEDCARE_PROFILE:-}" ]]; then
    case "${MEDCARE_PROFILE,,}" in
        auto|lite|standard|full)
            export MEDCARE_RUNTIME_PROFILE="${MEDCARE_PROFILE,,}"
            unset MEDCARE_PROFILE
            ;;
    esac
fi

if [[ $# -gt 0 && "${1}" != "serve-container" ]]; then
    exec "$@"
fi

SCREEN_RES="${SCREEN_RES:-1920x1080}"
CHROME_SCALE_FACTOR="${CHROME_SCALE_FACTOR:-}"
INITIAL_URL="${INITIAL_URL:-about:blank}"
XRDP_DYNAMIC_RESIZE="${XRDP_DYNAMIC_RESIZE:-true}"
BROWSER_PROXY="${BROWSER_PROXY:-}"
MEDCARE_CHROME_NO_SANDBOX="${MEDCARE_CHROME_NO_SANDBOX:-0}"
MEDCARE_ALLOW_PRIVATE_NET="${MEDCARE_ALLOW_PRIVATE_NET:-0}"
MEDCARE_CASES_DIR="${MEDCARE_CASES_DIR:-/data/cases}"
MEDCARE_REPORTS_DIR="${MEDCARE_REPORTS_DIR:-/data/reports}"
MEDCARE_AUTO_INDEX="${MEDCARE_AUTO_INDEX:-1}"
MEDCARE_REPORTS_MANIFEST="${MEDCARE_REPORTS_MANIFEST:-}"
MEDCARE_LAN_REPORTS_BIND="${MEDCARE_LAN_REPORTS_BIND:-0.0.0.0}"
MEDCARE_LAN_REPORTS_PORT="${MEDCARE_LAN_REPORTS_PORT:-8088}"
MEDCARE_CONTAINER_RDP_PORT="${MEDCARE_CONTAINER_RDP_PORT:-3389}"
MEDCARE_CONTAINER_CDP_PORT="${MEDCARE_CONTAINER_CDP_PORT:-9223}"
HOST_UID="${HOST_UID:-1000}"
HOST_GID="${HOST_GID:-1000}"
RAW_MEDCARE_RDP_PASSWORD="${MEDCARE_RDP_PASSWORD-}"
unset MEDCARE_RDP_PASSWORD

if ! [[ "${SCREEN_RES}" =~ ^[0-9]{3,4}x[0-9]{3,4}$ ]]; then
    echo "medcare-container: invalid SCREEN_RES=${SCREEN_RES}" >&2
    exit 2
fi
if [[ -n "${CHROME_SCALE_FACTOR}" ]] && ! [[ "${CHROME_SCALE_FACTOR}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "medcare-container: invalid CHROME_SCALE_FACTOR=${CHROME_SCALE_FACTOR}" >&2
    exit 2
fi
if ! [[ "${HOST_UID}" =~ ^[1-9][0-9]{0,8}$ ]] || ! [[ "${HOST_GID}" =~ ^[1-9][0-9]{0,8}$ ]]; then
    echo "medcare-container: invalid non-zero HOST_UID/HOST_GID (${HOST_UID}:${HOST_GID})" >&2
    exit 2
fi
if [[ -n "${BROWSER_PROXY}" ]] && ! [[ "${BROWSER_PROXY}" =~ ^http://(\[[0-9a-fA-F:]+\]|[A-Za-z0-9._-]+):[1-9][0-9]{0,4}/?$ ]]; then
    echo "medcare-container: unsupported BROWSER_PROXY (only http://host:port without credentials is allowed)" >&2
    exit 2
fi

IS_ROOT=0
if [[ "${EUID}" -eq 0 ]]; then
    IS_ROOT=1
fi

run_as_medcare() {
    if [[ "${IS_ROOT}" -eq 1 ]]; then
        setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- "$@"
    else
        "$@"
    fi
}

USER_HOME="/home/medcare"
if [[ "${IS_ROOT}" -eq 1 ]]; then
    if [[ "$(id -g medcare)" != "${HOST_GID}" ]]; then
        groupmod -o -g "${HOST_GID}" medcare
    fi
    if [[ "$(id -u medcare)" != "${HOST_UID}" ]]; then
        usermod -o -u "${HOST_UID}" -g "${HOST_GID}" medcare
    fi
    if id -u browser >/dev/null 2>&1; then
        usermod -o -u "${HOST_UID}" -g "${HOST_GID}" browser >/dev/null 2>&1 || true
    fi
    install -d -m 0755 -o 0 -g 0 /run/medcare /var/log/medcare
    PORTAL_RUNTIME_DIR="/run/medcare/portal"
    if [[ -L "${PORTAL_RUNTIME_DIR}" ]]; then
        echo "medcare-container: symlink forbidden at ${PORTAL_RUNTIME_DIR}" >&2
        exit 2
    fi
    install -d -m 0700 -o "${HOST_UID}" -g "${HOST_GID}" "${PORTAL_RUNTIME_DIR}"
    STATUS_FILE="${MEDCARE_RUNTIME_STATUS:-/run/medcare/runtime-status.json}"
    LOG_DIR="/var/log/medcare"
else
    HOST_UID="$(id -u)"
    HOST_GID="$(id -g)"
    USER_HOME="${HOME:-/tmp}"
    RUN_STATE_DIR="${MEDCARE_RUN_DIR:-/tmp/.medcare-run}"
    LOG_DIR="${MEDCARE_LOG_DIR:-/tmp/.medcare-logs}"
    mkdir -p "${RUN_STATE_DIR}" "${LOG_DIR}"
    chmod 0700 "${RUN_STATE_DIR}" "${LOG_DIR}"
    PORTAL_RUNTIME_DIR="${RUN_STATE_DIR}/portal"
    if [[ -L "${PORTAL_RUNTIME_DIR}" ]]; then
        echo "medcare-container: symlink forbidden at ${PORTAL_RUNTIME_DIR}" >&2
        exit 2
    fi
    mkdir -p "${PORTAL_RUNTIME_DIR}"
    chmod 0700 "${PORTAL_RUNTIME_DIR}"
    STATUS_FILE="${MEDCARE_RUNTIME_STATUS:-${RUN_STATE_DIR}/runtime-status.json}"
fi

# Create a fresh owned runtime scratch directory; never delete caller-supplied env paths.
unset MEDCARE_XDG_RUNTIME_DIR
umask 077
OWNED_XDG_RUNTIME_DIR="$(mktemp -d /tmp/medcare-xdg.XXXXXX)"
chmod 0700 "${OWNED_XDG_RUNTIME_DIR}"
XDG_RUNTIME_DIR="${OWNED_XDG_RUNTIME_DIR}"

cleanup_owned_xdg() {
    if [[ -n "${OWNED_XDG_RUNTIME_DIR:-}" && "${OWNED_XDG_RUNTIME_DIR}" == /tmp/medcare-xdg.* && ! -L "${OWNED_XDG_RUNTIME_DIR}" && -d "${OWNED_XDG_RUNTIME_DIR}" ]]; then
        rm -f "${OWNED_XDG_RUNTIME_DIR}/.medcare-vncpasswd" "${OWNED_XDG_RUNTIME_DIR}/.medcare-rdp-pass" 2>/dev/null || true
        rm -rf -- "${OWNED_XDG_RUNTIME_DIR}" 2>/dev/null || true
    fi
}
trap 'cleanup_owned_xdg' EXIT

if [[ "${IS_ROOT}" -eq 1 ]]; then
    chown -h "${HOST_UID}:${HOST_GID}" "${OWNED_XDG_RUNTIME_DIR}"
    install -d -m 0700 -o "${HOST_UID}" -g "${HOST_GID}" \
        "${USER_HOME}" \
        "${USER_HOME}/.config" \
        "${USER_HOME}/.config/openbox" \
        "${USER_HOME}/.config/google-chrome" \
        "${USER_HOME}/.config/google-chrome/Crash Reports" \
        "${USER_HOME}/.cache" \
        "${USER_HOME}/.local/share" \
        "${USER_HOME}/.pki"
    if [[ ! -f "${USER_HOME}/.config/openbox/rc.xml" && -f /etc/xdg/openbox/rc.xml ]]; then
        cp /etc/xdg/openbox/rc.xml "${USER_HOME}/.config/openbox/rc.xml"
    fi
    chown -hR "${HOST_UID}:${HOST_GID}" "${USER_HOME}"
fi

# Ensure external volume mount directories exist without recursive chown on patient trees,
# leaving externally supplied read-only / non-writable mounts untouched.
for vol_dir in "${MEDCARE_CASES_DIR}" "${MEDCARE_REPORTS_DIR}"; do
    if [[ ! -d "${vol_dir}" ]]; then
        mkdir -p "${vol_dir}"
    fi
    if [[ "${IS_ROOT}" -eq 1 && -w "${vol_dir}" ]]; then
        vol_uid="$(stat -c '%u' "${vol_dir}")"
        if [[ "${vol_uid}" == "0" ]] && [[ -z "$(ls -A "${vol_dir}" 2>/dev/null)" ]]; then
            chown "${HOST_UID}:${HOST_GID}" "${vol_dir}" 2>/dev/null || true
            chmod 0700 "${vol_dir}" 2>/dev/null || true
        fi
    fi
done

# Compute resource-adaptive profile and effective browser_enabled flag FIRST
# so lite / browser-disabled startup never trips on RDP bind or credential guards.
PREPLAN_META="$(PYTHONPATH="${ROOT}/src" "${PY}" - <<'PY'
import sys
from medcare_engine import container_runtime

try:
    plan = container_runtime.resolve_runtime_plan(probe_gpu=False, state="PLANNED", validate_rdp=False)
except (ValueError, RuntimeError, PermissionError, OSError) as exc:
    print(f"medcare-container: {exc}", file=sys.stderr)
    sys.exit(2)

svcs = plan["services"]
rep = "1" if svcs["lan_reports"]["enabled"] else "0"
brw = "1" if svcs["rdp_browser"]["enabled"] else "0"
pdir = svcs["rdp_browser"].get("profile_dir") or ""
print(f"{rep}\t{brw}\t{pdir}")
PY
)"
IFS=$'\t' read -r ENABLE_REPORTS ENABLE_BROWSER BROWSER_PROFILE_DIR <<< "${PREPLAN_META}"

VNC_PASSWD_RUNTIME="${XDG_RUNTIME_DIR}/.medcare-vncpasswd"
RUNTIME_PLAIN_PASS="${XDG_RUNTIME_DIR}/.medcare-rdp-pass"
rm -f "${VNC_PASSWD_RUNTIME}" "${RUNTIME_PLAIN_PASS}"

if [[ "${ENABLE_BROWSER}" == "1" ]]; then
    RESOLVED_CRED_META="$(
        RUNTIME_PLAIN_PASS="${RUNTIME_PLAIN_PASS}" \
        RAW_MEDCARE_RDP_PASSWORD="${RAW_MEDCARE_RDP_PASSWORD}" \
        "${PY}" - <<'PY'
import errno, ipaddress, os, re, stat, sys

DEFAULT_MOUNT_PASS_FILE = "/run/medcare-browser/rdp-password"
ALLOWED_SOURCES = frozenset({"default", "env:MEDCARE_RDP_PASSWORD", "password_file", "existing_password_file", "random_generated"})

raw_pf1 = os.environ.get("RDP_PASS_FILE", "")
raw_pf2 = os.environ.get("MEDCARE_RDP_PASSWORD_FILE", "")
if (raw_pf1 and not raw_pf1.strip()) or (raw_pf2 and not raw_pf2.strip()):
    print("medcare-container: whitespace-only RDP_PASS_FILE / MEDCARE_RDP_PASSWORD_FILE is invalid", file=sys.stderr)
    sys.exit(2)

pass_file = raw_pf1.strip() or raw_pf2.strip()
if not pass_file and os.path.lexists(DEFAULT_MOUNT_PASS_FILE):
    pass_file = DEFAULT_MOUNT_PASS_FILE

src_hint = os.environ.get("MEDCARE_RDP_PASSWORD_SOURCE", "").strip()
o_nofollow = getattr(os, "O_NOFOLLOW", 0)

if pass_file:
    try:
        lst = os.lstat(pass_file)
    except OSError as exc:
        print(f"medcare-container: configured RDP password file missing or inaccessible ({pass_file}): {exc}", file=sys.stderr)
        sys.exit(2)
    if stat.S_ISLNK(lst.st_mode):
        print(f"medcare-container: symlink forbidden for RDP password file ({pass_file})", file=sys.stderr)
        sys.exit(2)
    try:
        fd = os.open(pass_file, os.O_RDONLY | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            print(f"medcare-container: symlink forbidden for RDP password file ({pass_file})", file=sys.stderr)
        else:
            print(f"medcare-container: cannot open RDP password file ({pass_file}): {exc}", file=sys.stderr)
        sys.exit(2)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            print(f"medcare-container: RDP password file must be a regular file ({pass_file})", file=sys.stderr)
            sys.exit(2)
        if (fst.st_mode & 0o077) != 0:
            print(f"medcare-container: RDP password file has insecure permissions; expected 0600 or 0400 ({pass_file})", file=sys.stderr)
            sys.exit(2)
        if fst.st_size == 0 or fst.st_size > 512:
            print(f"medcare-container: RDP password file is empty or exceeds 512 bytes ({pass_file})", file=sys.stderr)
            sys.exit(2)
        raw_bytes = os.read(fd, 513)
    finally:
        os.close(fd)
    try:
        pw = raw_bytes.decode("ascii").strip("\r\n")
    except UnicodeDecodeError:
        print(f"medcare-container: RDP password file must contain printable ASCII characters ({pass_file})", file=sys.stderr)
        sys.exit(2)
    pat = r"[!-~]{6,128}" if src_hint == "existing_password_file" else r"[!-~]{6,8}"
    if not re.fullmatch(pat, pw):
        print(
            "medcare-container: invalid password in RDP password file "
            "(must be 6..8 printable ASCII non-whitespace characters; TigerVNC VncAuth honors at most 8 characters)",
            file=sys.stderr,
        )
        sys.exit(2)
    if pw == "medcare":
        src = "default"
    elif src_hint in ALLOWED_SOURCES and src_hint != "default":
        src = src_hint
    else:
        src = "password_file"
elif os.environ.get("RAW_MEDCARE_RDP_PASSWORD", "") != "":
    pw = os.environ["RAW_MEDCARE_RDP_PASSWORD"].strip("\r\n")
    if not re.fullmatch(r"[!-~]{6,8}", pw):
        print(
            "medcare-container: invalid MEDCARE_RDP_PASSWORD "
            "(must be 6..8 printable ASCII non-whitespace characters; TigerVNC VncAuth honors at most 8 characters)",
            file=sys.stderr,
        )
        sys.exit(2)
    src = "default" if pw == "medcare" else "env:MEDCARE_RDP_PASSWORD"
else:
    pw = "medcare"
    src = "default"

raw_bind = (
    os.environ.get("MEDCARE_RDP_BIND", "").strip()
    or os.environ.get("RDP_BIND", "").strip()
    or os.environ.get("MEDCARE_RDP_HOST_BIND", "").strip()
)
bind_ip = None
if raw_bind:
    clean_bind = raw_bind.strip("[]")
    try:
        bind_ip = ipaddress.ip_address(clean_bind)
    except ValueError:
        print(f"medcare-container: invalid MEDCARE_RDP_BIND/RDP_BIND address: {raw_bind!r}", file=sys.stderr)
        sys.exit(2)
    if bind_ip.is_multicast:
        print(f"medcare-container: multicast MEDCARE_RDP_BIND/RDP_BIND forbidden: {clean_bind!r}", file=sys.stderr)
        sys.exit(2)

allow_default = os.environ.get("MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD", "").strip() == "1"
if pw == "medcare":
    if bind_ip is not None and str(bind_ip) not in ("127.0.0.1", "::1"):
        print(
            f"medcare-container: public default RDP preset 'medcare' is forbidden on non-loopback RDP bind ({bind_ip}); "
            "mount a 0600 password file with a non-default 6..8 character credential at /run/medcare-browser/rdp-password:ro",
            file=sys.stderr,
        )
        sys.exit(2)
    if bind_ip is None or not allow_default:
        print(
            "medcare-container: unmanaged direct Docker startup refuses the public default 'medcare' RDP preset "
            "(requires both loopback MEDCARE_RDP_BIND=127.0.0.1|::1 and MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD=1); "
            "mount a 0600 custom 6..8 character password file at /run/medcare-browser/rdp-password:ro "
            "or use stock docker-compose.yml (loopback-bound)",
            file=sys.stderr,
        )
        sys.exit(2)

out_fd = os.open(os.environ["RUNTIME_PLAIN_PASS"], os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600)
try:
    os.fchmod(out_fd, 0o600)
    os.write(out_fd, (pw + "\n").encode("ascii"))
finally:
    os.close(out_fd)

print(src)
PY
    )"
    export MEDCARE_RDP_PASSWORD_SOURCE="${RESOLVED_CRED_META}"
    RAW_MEDCARE_RDP_PASSWORD=""
    if [[ "${IS_ROOT}" -ne 1 ]]; then
        echo "medcare-container: standard/full in-container xrdp requires container root startup (drops privileges to HOST_UID=${HOST_UID} for Chrome/Xvnc)" >&2
        exit 2
    fi
else
    RAW_MEDCARE_RDP_PASSWORD=""
    unset MEDCARE_RDP_PASSWORD_SOURCE
fi

PROBE_GPU_FLAG=()
if [[ "${MEDCARE_GPU_PROBE:-1}" != "0" ]]; then
    PROBE_GPU_FLAG+=("--probe-gpu")
fi

"${MEDCARE_BIN}" runtime --json --probe-live --state STARTING --write-status "${STATUS_FILE}" ${PROBE_GPU_FLAG[@]+"${PROBE_GPU_FLAG[@]}"} >/dev/null

REPORTS_PID=""
XVNC_PID=""
OPENBOX_PID=""
CHANSRV_PID=""
XRDP_PID=""
CHROME_PID=""
PROXY_PID=""
SHUTTING_DOWN=0

graceful_shutdown() {
    if [[ "${SHUTTING_DOWN}" -eq 1 ]]; then
        return
    fi
    SHUTTING_DOWN=1

    if [[ -n "${CHROME_PID}" ]] && kill -0 "${CHROME_PID}" 2>/dev/null; then
        kill -TERM "${CHROME_PID}" 2>/dev/null || true
        for _ in $(seq 1 40); do
            if ! kill -0 "${CHROME_PID}" 2>/dev/null; then
                break
            fi
            sleep 0.25
        done
    fi

    if [[ "${ENABLE_BROWSER}" == "1" ]]; then
        EFF_BROWSER_UID="${HOST_UID}" "${PY}" - <<'PY' || true
import os, signal, time
from pathlib import Path

target_uid = int(os.environ["EFF_BROWSER_UID"])

def chrome_pids():
    found = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            st = p.stat()
            if st.st_uid != target_uid:
                continue
            raw = (p / "cmdline").read_bytes()
        except OSError:
            continue
        if b"chrome" in raw and b"cdp_proxy" not in raw:
            found.append(int(p.name))
    return found

for pid in chrome_pids():
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
deadline = time.monotonic() + 2.5
while time.monotonic() < deadline and chrome_pids():
    time.sleep(0.2)
for pid in chrome_pids():
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
PY
    fi

    for pid_var in "${PROXY_PID}" "${XRDP_PID}" "${CHANSRV_PID}" "${OPENBOX_PID}" "${XVNC_PID}" "${REPORTS_PID}"; do
        if [[ -n "${pid_var}" ]] && kill -0 "${pid_var}" 2>/dev/null; then
            kill -TERM "${pid_var}" 2>/dev/null || true
        fi
    done
    wait 2>/dev/null || true
    rm -f "${VNC_PASSWD_RUNTIME}" "${RUNTIME_PLAIN_PASS}"
    "${MEDCARE_BIN}" runtime --json --probe-live --state STOPPED --write-status "${STATUS_FILE}" >/dev/null 2>&1 || true
    cleanup_owned_xdg
}

trap 'graceful_shutdown; exit 0' SIGTERM SIGINT

if [[ "${ENABLE_REPORTS}" == "1" ]]; then
    PORTAL_CLEAN_DIR="${PORTAL_RUNTIME_DIR}" run_as_medcare "${PY}" - <<'PY'
import errno, os, stat
p = os.environ["PORTAL_CLEAN_DIR"]
o_dir = getattr(os, "O_DIRECTORY", 0)
o_nofollow = getattr(os, "O_NOFOLLOW", 0)
fd = os.open(p, os.O_RDONLY | o_dir | o_nofollow)
try:
    with os.scandir(fd) as it:
        names = [e.name for e in it if not e.is_symlink() and e.is_file(follow_symlinks=False)]
    for name in names:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
finally:
    os.close(fd)
PY
    if [[ "${MEDCARE_AUTO_INDEX}" != "0" ]]; then
        INDEX_ARGS=("build-index" "--reports-dir" "${MEDCARE_REPORTS_DIR}" "--out-dir" "${PORTAL_RUNTIME_DIR}")
        if [[ -n "${MEDCARE_REPORTS_MANIFEST}" ]]; then
            INDEX_ARGS+=("--manifest" "${MEDCARE_REPORTS_MANIFEST}")
        fi
        if [[ -n "${MEDCARE_LAN_REPORTS_ALIASES:-}" ]]; then
            INDEX_ARGS+=("--aliases-file" "${MEDCARE_LAN_REPORTS_ALIASES}")
        fi
        if ! HOME="${USER_HOME}" MEDCARE_PYTHON="${PY}" run_as_medcare "${MEDCARE_BIN}" "${INDEX_ARGS[@]}" >"${LOG_DIR}/portal-index.log" 2>&1; then
            PORTAL_CLEAN_DIR="${PORTAL_RUNTIME_DIR}" run_as_medcare "${PY}" - <<'PY' || true
import os
p = os.environ["PORTAL_CLEAN_DIR"]
fd = os.open(p, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
try:
    with os.scandir(fd) as it:
        names = [e.name for e in it if not e.is_symlink() and e.is_file(follow_symlinks=False)]
    for name in names:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
finally:
    os.close(fd)
PY
            idx_err="$(head -n 1 "${LOG_DIR}/portal-index.log" 2>/dev/null || true)"
            if [[ -n "${MEDCARE_REPORTS_MANIFEST}" ]]; then
                echo "medcare-container: warning: portal auto-index failed for MEDCARE_REPORTS_MANIFEST=${MEDCARE_REPORTS_MANIFEST}${idx_err:+ (${idx_err})}; skipping discovery fallback (see ${LOG_DIR}/portal-index.log)" >&2
            else
                echo "medcare-container: non-fatal portal auto-index skipped${idx_err:+ (${idx_err})} (see ${LOG_DIR}/portal-index.log)" >&2
            fi
        fi
    fi

    HOME="${USER_HOME}" run_as_medcare \
        "${PY}" "${ROOT}/scripts/medcare-lan-reports.py" \
        --reports-dir "${MEDCARE_REPORTS_DIR}" \
        --portal-dir "${PORTAL_RUNTIME_DIR}" \
        --bind "${MEDCARE_LAN_REPORTS_BIND}" \
        --port "${MEDCARE_LAN_REPORTS_PORT}" \
        >"${LOG_DIR}/lan-reports.log" 2>&1 &
    REPORTS_PID=$!

    REPORTS_PORT="${MEDCARE_LAN_REPORTS_PORT}" "${PY}" - <<'PY'
import os, socket, sys, time
port = int(os.environ["REPORTS_PORT"])
deadline = time.monotonic() + 6.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            sys.exit(0)
    except OSError:
        time.sleep(0.1)
print(f"medcare-container: LAN reports server failed to listen on port {port}", file=sys.stderr)
sys.exit(1)
PY
fi

if [[ "${ENABLE_BROWSER}" == "1" ]]; then
    if [[ ! -f "${RUNTIME_PLAIN_PASS}" || -L "${RUNTIME_PLAIN_PASS}" || ! -s "${RUNTIME_PLAIN_PASS}" ]]; then
        echo "medcare-container: missing validated runtime RDP credential file" >&2
        graceful_shutdown
        exit 2
    fi
    if command -v chpasswd >/dev/null 2>&1; then
        { printf 'medcare:'; tr -d '\r\n' < "${RUNTIME_PLAIN_PASS}"; printf '\n'; } | chpasswd 2>/dev/null || true
    fi
    tr -d '\r\n' < "${RUNTIME_PLAIN_PASS}" | vncpasswd -f > "${VNC_PASSWD_RUNTIME}"
    rm -f "${RUNTIME_PLAIN_PASS}"
    chown "${HOST_UID}:${HOST_GID}" "${VNC_PASSWD_RUNTIME}"
    chmod 0600 "${VNC_PASSWD_RUNTIME}"

    BROWSER_DOWNLOAD_DIR="${MEDCARE_CASES_DIR%/}/.browser-downloads"
    if [[ -n "${MEDCARE_CASE_DIR:-}" ]]; then
        BROWSER_DOWNLOAD_DIR="${MEDCARE_CASE_DIR%/}/inbox"
    fi

    BROWSER_PROFILE_DIR="${BROWSER_PROFILE_DIR}" BROWSER_DOWNLOAD_DIR="${BROWSER_DOWNLOAD_DIR}" \
    run_as_medcare "${PY}" - <<'PY'
import contextlib, json, os, pathlib, secrets

prof_p = pathlib.Path(os.environ["BROWSER_PROFILE_DIR"])
dl_p = pathlib.Path(os.environ["BROWSER_DOWNLOAD_DIR"])
prof_p.mkdir(mode=0o700, parents=True, exist_ok=True)
dl_p.mkdir(mode=0o700, parents=True, exist_ok=True)
for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
    with contextlib.suppress(FileNotFoundError):
        (prof_p / lock_name).unlink()
def_dir = prof_p / "Default"
def_dir.mkdir(mode=0o700, exist_ok=True)
prefs_file = def_dir / "Preferences"
prefs = {}
if prefs_file.is_file() and not prefs_file.is_symlink():
    with contextlib.suppress(Exception):
        loaded = json.loads(prefs_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            prefs = loaded
p_sec = prefs.setdefault("profile", {})
if isinstance(p_sec, dict):
    p_sec["exit_type"] = "Normal"
    p_sec["exited_cleanly"] = True
d_sec = prefs.setdefault("download", {})
if isinstance(d_sec, dict):
    d_sec["default_directory"] = str(dl_p)
    d_sec["prompt_for_download"] = False
    d_sec["directory_upgrade"] = True
next_f = def_dir / f".Preferences.next.{os.getpid()}.{secrets.token_hex(6)}"
next_f.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
os.chmod(next_f, 0o600)
os.replace(next_f, prefs_file)
PY

    rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /var/run/xrdp/xrdp.pid /var/run/xrdp/xrdp-chansrv.pid
    mkdir -p /var/run/dbus /var/run/xrdp /tmp/.X11-unix
    chmod 1777 /tmp/.X11-unix
    if [[ ! -e /var/run/dbus/system_bus_socket ]]; then
        dbus-daemon --system --fork
    fi

    PROXY_ARGS=(
        "--listen-host" "127.0.0.1"
        "--listen-port" "${MEDCARE_CONTAINER_CDP_PORT}"
        "--target-host" "127.0.0.1"
        "--target-port" "9222"
        "--egress-host" "127.0.0.1"
        "--egress-port" "9224"
    )
    if [[ -n "${BROWSER_PROXY}" ]]; then
        PROXY_ARGS+=("--upstream-proxy" "${BROWSER_PROXY%/}")
    fi
    if [[ "${MEDCARE_ALLOW_PRIVATE_NET}" == "1" ]]; then
        PROXY_ARGS+=("--allow-private-net")
    fi

    HOME="${USER_HOME}" run_as_medcare \
        /usr/bin/python3 /usr/local/lib/medcare-browser/cdp_proxy.py "${PROXY_ARGS[@]}" \
        >"${LOG_DIR}/cdp-proxy.log" 2>&1 &
    PROXY_PID=$!

    CDP_PORT="${MEDCARE_CONTAINER_CDP_PORT}" "${PY}" - <<'PY'
import os, socket, sys, time
cdp_port = int(os.environ["CDP_PORT"])
deadline = time.monotonic() + 8.0
while time.monotonic() < deadline:
    ok_egress = False
    ok_cdp = False
    with socket.socket() as s1:
        s1.settimeout(0.5)
        ok_egress = (s1.connect_ex(("127.0.0.1", 9224)) == 0)
    with socket.socket() as s2:
        s2.settimeout(0.5)
        ok_cdp = (s2.connect_ex(("127.0.0.1", cdp_port)) == 0)
    if ok_egress and ok_cdp:
        sys.exit(0)
    time.sleep(0.1)
print("medcare-container: cdp_proxy / egress guard failed to start on 127.0.0.1", file=sys.stderr)
sys.exit(1)
PY

    ACCEPT_RESIZE="1"
    if [[ "${XRDP_DYNAMIC_RESIZE}" == "false" || "${XRDP_DYNAMIC_RESIZE}" == "0" ]]; then
        ACCEPT_RESIZE="0"
    fi

    HOME="${USER_HOME}" \
    XDG_CONFIG_HOME="${USER_HOME}/.config" \
    XDG_CACHE_HOME="${USER_HOME}/.cache" \
    XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
    run_as_medcare \
        Xvnc :99 \
        -localhost \
        -rfbport 5900 \
        -geometry "${SCREEN_RES}" \
        -depth 24 \
        -dpi 96 \
        -PasswordFile "${VNC_PASSWD_RUNTIME}" \
        -SecurityTypes VncAuth \
        -AcceptSetDesktopSize="${ACCEPT_RESIZE}" \
        -AlwaysShared \
        -nolisten tcp >"${LOG_DIR}/xvnc.log" 2>&1 &
    XVNC_PID=$!

    for _ in $(seq 1 40); do
        if [[ -S /tmp/.X11-unix/X99 ]]; then
            break
        fi
        sleep 0.2
    done
    if [[ ! -S /tmp/.X11-unix/X99 ]]; then
        echo "medcare-container: Xvnc :99 failed to create X11 socket" >&2
        graceful_shutdown
        exit 1
    fi

    DISPLAY=:99 \
    HOME="${USER_HOME}" \
    XDG_CONFIG_HOME="${USER_HOME}/.config" \
    XDG_CACHE_HOME="${USER_HOME}/.cache" \
    XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
    run_as_medcare \
        openbox --config-file "${USER_HOME}/.config/openbox/rc.xml" >"${LOG_DIR}/openbox.log" 2>&1 &
    OPENBOX_PID=$!

    DISPLAY=:99 xrdp-chansrv >"${LOG_DIR}/xrdp-chansrv.log" 2>&1 &
    CHANSRV_PID=$!

    XRDP_RUNTIME_DIR="/run/medcare/xrdp"
    if [[ -L "${XRDP_RUNTIME_DIR}" ]]; then
        echo "medcare-container: symlink forbidden at ${XRDP_RUNTIME_DIR}" >&2
        graceful_shutdown
        exit 2
    fi
    install -d -m 0700 -o 0 -g 0 "${XRDP_RUNTIME_DIR}"

    if ! XRDP_RUNTIME_DIR="${XRDP_RUNTIME_DIR}" "${PY}" - <<'PY'
import os, stat, subprocess, sys

rt_dir = os.environ["XRDP_RUNTIME_DIR"]
custom_dir = "/etc/xrdp/custom"
o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)


def read_regular_nofollow(path: str, *, require_private: bool) -> bytes:
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        raise ValueError(f"symlink forbidden at {path}")
    fd = os.open(path, os.O_RDONLY | o_nofollow)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_size > 65536:
            raise ValueError(f"invalid regular file at {path}")
        if require_private and (st.st_mode & 0o077) != 0:
            raise PermissionError(f"private key {path} must have 0600 or 0400 permissions")
        return os.read(fd, 65537)
    finally:
        os.close(fd)


def write_runtime_file(dir_fd: int, name: str, data: bytes, mode: int) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, mode, dir_fd=dir_fd)
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, 0, 0)
        mv = memoryview(data)
        while mv:
            mv = mv[os.write(fd, mv):]
    finally:
        os.close(fd)


def enforce_mode_nofollow(dir_fd: int, name: str, mode: int) -> None:
    fd = os.open(name, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
            raise RuntimeError(f"generated xrdp runtime file {name} is empty or non-regular")
        os.fchmod(fd, mode)
        os.fchown(fd, 0, 0)
    finally:
        os.close(fd)


def valid_existing(dir_fd: int, name: str, *, require_private: bool) -> bool:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return False
    if require_private and (st.st_mode & 0o077) != 0:
        return False
    return True


rt_fd = os.open(rt_dir, os.O_RDONLY | o_dir | o_nofollow)
try:
    os.umask(0o077)
    custom_cert = f"{custom_dir}/cert.pem"
    custom_key = f"{custom_dir}/key.pem"
    has_cert = os.path.lexists(custom_cert)
    has_key = os.path.lexists(custom_key)
    if has_cert != has_key:
        raise ValueError("both /etc/xrdp/custom/cert.pem and /etc/xrdp/custom/key.pem must be mounted together")
    if has_cert and has_key:
        cert_b = read_regular_nofollow(custom_cert, require_private=False)
        key_b = read_regular_nofollow(custom_key, require_private=True)
        write_runtime_file(rt_fd, "key.pem", key_b, 0o600)
        write_runtime_file(rt_fd, "cert.pem", cert_b, 0o644)
    elif not (valid_existing(rt_fd, "key.pem", require_private=True) and valid_existing(rt_fd, "cert.pem", require_private=False)):
        for fn in ("key.pem", "cert.pem"):
            try:
                os.unlink(fn, dir_fd=rt_fd)
            except FileNotFoundError:
                pass
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
                "-days", "365", "-nodes", "-subj", "/CN=medcare-rdp",
                "-keyout", f"{rt_dir}/key.pem", "-out", f"{rt_dir}/cert.pem",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        enforce_mode_nofollow(rt_fd, "key.pem", 0o600)
        enforce_mode_nofollow(rt_fd, "cert.pem", 0o644)

    custom_rsa = f"{custom_dir}/rsakeys.ini"
    if os.path.lexists(custom_rsa):
        rsa_b = read_regular_nofollow(custom_rsa, require_private=True)
        write_runtime_file(rt_fd, "rsakeys.ini", rsa_b, 0o600)
    elif not valid_existing(rt_fd, "rsakeys.ini", require_private=True):
        try:
            os.unlink("rsakeys.ini", dir_fd=rt_fd)
        except FileNotFoundError:
            pass
        subprocess.run(
            ["xrdp-keygen", "xrdp", f"{rt_dir}/rsakeys.ini", "2048"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        enforce_mode_nofollow(rt_fd, "rsakeys.ini", 0o600)

    for req_fn, req_priv in (("rsakeys.ini", True), ("key.pem", True), ("cert.pem", False)):
        if not valid_existing(rt_fd, req_fn, require_private=req_priv):
            raise RuntimeError(f"runtime xrdp key verification failed for {rt_dir}/{req_fn}")
finally:
    os.close(rt_fd)

etc_rsa = "/etc/xrdp/rsakeys.ini"
target_rsa = f"{rt_dir}/rsakeys.ini"
if os.path.lexists(etc_rsa):
    os.unlink(etc_rsa)
os.symlink(target_rsa, etc_rsa)
PY
    then
        echo "medcare-container: failed to initialize runtime xrdp key material" >&2
        graceful_shutdown
        exit 2
    fi

    xrdp --nodaemon >"${LOG_DIR}/xrdp.log" 2>&1 &
    XRDP_PID=$!

    CHROME_ARGS=(
        "--user-data-dir=${BROWSER_PROFILE_DIR}"
        "--remote-debugging-address=127.0.0.1"
        "--remote-debugging-port=9222"
        "--lang=zh-CN"
        "--no-first-run"
        "--no-default-browser-check"
        "--disable-background-networking"
        "--disable-sync"
        "--window-position=0,0"
        "--proxy-bypass-list=<-loopback>"
        "--proxy-server=http://127.0.0.1:9224"
    )
    if [[ -n "${CHROME_SCALE_FACTOR}" ]]; then
        CHROME_ARGS+=("--force-device-scale-factor=${CHROME_SCALE_FACTOR}")
    fi
    if [[ "${MEDCARE_CHROME_NO_SANDBOX}" == "1" ]] || ! run_as_medcare unshare -Urn true >/dev/null 2>&1; then
        CHROME_ARGS+=("--no-sandbox" "--test-type")
    fi
    CHROME_ARGS+=("${INITIAL_URL}")

    DISPLAY=:99 \
    HOME="${USER_HOME}" \
    XDG_CONFIG_HOME="${USER_HOME}/.config" \
    XDG_CACHE_HOME="${USER_HOME}/.cache" \
    XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
    run_as_medcare \
        google-chrome-stable "${CHROME_ARGS[@]}" >"${LOG_DIR}/chrome.log" 2>&1 &
    CHROME_PID=$!

    RDP_P="${MEDCARE_CONTAINER_RDP_PORT}" CDP_P="${MEDCARE_CONTAINER_CDP_PORT}" "${PY}" - <<'PY'
import os, sys, time
sys.path.insert(0, "/opt/medcare/plugins/browser")
from medcare_browser_plugin import session as sess_mod

rdp_port = int(os.environ["RDP_P"])
cdp_url = f"http://127.0.0.1:{int(os.environ['CDP_P'])}"
deadline = time.monotonic() + 15.0
last = {}
while time.monotonic() < deadline:
    last = sess_mod.probe_session("127.0.0.1", rdp_port, cdp_url, timeout=1.5)
    if last.get("ok"):
        sys.exit(0)
    time.sleep(0.3)
print(f"medcare-container: browser/RDP readiness probe failed: {last}", file=sys.stderr)
sys.exit(1)
PY
fi

"${MEDCARE_BIN}" runtime --probe-live --state READY --write-status "${STATUS_FILE}"

ACTIVE_PIDS=()
[[ -n "${REPORTS_PID}" ]] && ACTIVE_PIDS+=("${REPORTS_PID}")
if [[ "${ENABLE_BROWSER}" == "1" ]]; then
    ACTIVE_PIDS+=("${XVNC_PID}" "${OPENBOX_PID}" "${CHANSRV_PID}" "${XRDP_PID}" "${CHROME_PID}" "${PROXY_PID}")
fi

while true; do
    if [[ ${#ACTIVE_PIDS[@]} -gt 0 ]]; then
        for critical_pid in "${ACTIVE_PIDS[@]}"; do
            if ! kill -0 "${critical_pid}" 2>/dev/null; then
                echo "medcare-container: critical process ${critical_pid} exited unexpectedly" >&2
                graceful_shutdown
                exit 1
            fi
        done
    fi
    sleep 1 &
    SLEEP_PID=$!
    wait "${SLEEP_PID}" 2>/dev/null || true
done
