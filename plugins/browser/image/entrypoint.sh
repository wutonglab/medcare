#!/usr/bin/env bash
set -euo pipefail
set +x

SCREEN_RES="${SCREEN_RES:-1920x1080}"
CHROME_SCALE_FACTOR="${CHROME_SCALE_FACTOR:-}"
RDP_PASS_FILE="${RDP_PASS_FILE:-/run/medcare-browser/rdp-password}"
INITIAL_URL="${INITIAL_URL:-about:blank}"
XRDP_DYNAMIC_RESIZE="${XRDP_DYNAMIC_RESIZE:-true}"
BROWSER_PROXY="${BROWSER_PROXY:-}"
MEDCARE_CHROME_NO_SANDBOX="${MEDCARE_CHROME_NO_SANDBOX:-0}"
HOST_UID="${HOST_UID:-1000}"
HOST_GID="${HOST_GID:-1000}"

if ! [[ "${SCREEN_RES}" =~ ^[0-9]{3,4}x[0-9]{3,4}$ ]]; then
    echo "medcare-browser: invalid SCREEN_RES=${SCREEN_RES}" >&2
    exit 2
fi

if [[ -n "${CHROME_SCALE_FACTOR}" ]] && ! [[ "${CHROME_SCALE_FACTOR}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "medcare-browser: invalid CHROME_SCALE_FACTOR=${CHROME_SCALE_FACTOR}" >&2
    exit 2
fi

if ! [[ "${HOST_UID}" =~ ^[1-9][0-9]{0,8}$ ]] || ! [[ "${HOST_GID}" =~ ^[1-9][0-9]{0,8}$ ]]; then
    echo "medcare-browser: invalid non-zero HOST_UID/HOST_GID (${HOST_UID}:${HOST_GID})" >&2
    exit 2
fi

if [[ ! -f "${RDP_PASS_FILE}" ]] || [[ -L "${RDP_PASS_FILE}" ]] || [[ ! -s "${RDP_PASS_FILE}" ]]; then
    echo "medcare-browser: missing or invalid mounted RDP_PASS_FILE (${RDP_PASS_FILE})" >&2
    exit 2
fi

if [[ "$(id -g browser)" != "${HOST_GID}" ]]; then
    groupmod -o -g "${HOST_GID}" browser
fi
if [[ "$(id -u browser)" != "${HOST_UID}" ]]; then
    usermod -o -u "${HOST_UID}" -g "${HOST_GID}" browser
fi

XDG_RUNTIME_DIR="/tmp/.medcare-runtime"
rm -rf "${XDG_RUNTIME_DIR}"
install -d -m 0700 -o "${HOST_UID}" -g "${HOST_GID}" \
    "${XDG_RUNTIME_DIR}" \
    /home/browser \
    /home/browser/.config \
    /home/browser/.config/openbox \
    /home/browser/.config/google-chrome \
    "/home/browser/.config/google-chrome/Crash Reports" \
    /home/browser/.cache \
    /home/browser/.local \
    /home/browser/.local/share \
    /home/browser/.pki
chown -hR "${HOST_UID}:${HOST_GID}" /home/browser

umask 077
VNC_PASSWD_RUNTIME="/tmp/.medcare-vncpasswd"
rm -f "${VNC_PASSWD_RUNTIME}"
tr -d '\r\n' < "${RDP_PASS_FILE}" | vncpasswd -f > "${VNC_PASSWD_RUNTIME}"
chown "${HOST_UID}:${HOST_GID}" "${VNC_PASSWD_RUNTIME}"
chmod 0600 "${VNC_PASSWD_RUNTIME}"

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /var/run/xrdp/xrdp.pid /var/run/xrdp/xrdp-chansrv.pid
chmod 0755 /data

# Never chown host bind mounts (/data/profile, /data/inbox, /data/raw)!
# Initialize /data/profile strictly after dropping privileges to HOST_UID:HOST_GID using O_NOFOLLOW.
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --clear-groups -- python3 - <<'PY'
import contextlib, errno, json, os, secrets, stat

my_uid = os.getuid()
o_dir = getattr(os, "O_DIRECTORY", 0)
o_nofollow = getattr(os, "O_NOFOLLOW", 0)

for req_mount in ("/data/profile", "/data/inbox", "/data/raw"):
    mfd = os.open(req_mount, os.O_RDONLY | o_dir | o_nofollow)
    try:
        mst = os.fstat(mfd)
        if not stat.S_ISDIR(mst.st_mode):
            raise SystemExit(f"mount {req_mount} is not a directory")
        if mst.st_uid != my_uid:
            raise SystemExit(f"mount {req_mount} uid={mst.st_uid} != browser uid={my_uid}")
    finally:
        os.close(mfd)

prof_fd = os.open("/data/profile", os.O_RDONLY | o_dir | o_nofollow)
try:
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(lock_name, dir_fd=prof_fd)
    with contextlib.suppress(FileExistsError):
        os.mkdir("Default", 0o700, dir_fd=prof_fd)
    def_fd = os.open("Default", os.O_RDONLY | o_dir | o_nofollow, dir_fd=prof_fd)
    try:
        def_st = os.fstat(def_fd)
        if not stat.S_ISDIR(def_st.st_mode) or def_st.st_uid != my_uid:
            raise SystemExit("unsafe /data/profile/Default directory")
        prefs = {}
        try:
            pfd = os.open("Preferences", os.O_RDONLY | o_nofollow, dir_fd=def_fd)
        except FileNotFoundError:
            pfd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SystemExit("symlink forbidden at /data/profile/Default/Preferences") from exc
            raise
        if pfd >= 0:
            try:
                pst = os.fstat(pfd)
                if not stat.S_ISREG(pst.st_mode):
                    raise SystemExit("non-regular file forbidden at /data/profile/Default/Preferences")
                raw = os.read(pfd, 8 * 1024 * 1024)
                with contextlib.suppress(Exception):
                    loaded = json.loads(raw.decode("utf-8"))
                    if isinstance(loaded, dict):
                        prefs = loaded
            finally:
                os.close(pfd)
        prof_sec = prefs.setdefault("profile", {})
        if isinstance(prof_sec, dict):
            prof_sec["exit_type"] = "Normal"
            prof_sec["exited_cleanly"] = True
        dl_sec = prefs.setdefault("download", {})
        if isinstance(dl_sec, dict):
            dl_sec["default_directory"] = "/data/inbox"
            dl_sec["prompt_for_download"] = False
            dl_sec["directory_upgrade"] = True

        tmp_name = f".Preferences.new.{os.getpid()}.{secrets.token_hex(6)}"
        payload = json.dumps(prefs, ensure_ascii=False).encode("utf-8")
        tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=def_fd)
        try:
            os.fchmod(tfd, 0o600)
            mv = memoryview(payload)
            while mv:
                mv = mv[os.write(tfd, mv):]
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            os.replace(tmp_name, "Preferences", src_dir_fd=def_fd, dst_dir_fd=def_fd)
            os.fsync(def_fd)
        except BaseException:
            if tfd >= 0:
                os.close(tfd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=def_fd)
            raise
    finally:
        os.close(def_fd)
finally:
    os.close(prof_fd)
PY

mkdir -p /var/run/dbus /var/run/xrdp /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix
if [[ ! -e /var/run/dbus/system_bus_socket ]]; then
    dbus-daemon --system --fork
fi

ACCEPT_RESIZE="1"
if [[ "${XRDP_DYNAMIC_RESIZE}" == "false" || "${XRDP_DYNAMIC_RESIZE}" == "0" ]]; then
    ACCEPT_RESIZE="0"
fi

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

    EFF_BROWSER_UID="${HOST_UID}" python3 - <<'PY' || true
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
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline and chrome_pids():
    time.sleep(0.2)
for pid in chrome_pids():
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
PY

    for pid_var in "${PROXY_PID}" "${XRDP_PID}" "${CHANSRV_PID}" "${OPENBOX_PID}" "${XVNC_PID}"; do
        if [[ -n "${pid_var}" ]] && kill -0 "${pid_var}" 2>/dev/null; then
            kill -TERM "${pid_var}" 2>/dev/null || true
        fi
    done
    wait 2>/dev/null || true
    rm -f "${VNC_PASSWD_RUNTIME}"
}

trap 'graceful_shutdown; exit 0' SIGTERM SIGINT

HOME=/home/browser \
XDG_CONFIG_HOME=/home/browser/.config \
XDG_CACHE_HOME=/home/browser/.cache \
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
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
    -nolisten tcp >/var/log/xvnc.log 2>&1 &
XVNC_PID=$!

for _ in $(seq 1 40); do
    if [[ -S /tmp/.X11-unix/X99 ]]; then
        break
    fi
    sleep 0.2
done
if [[ ! -S /tmp/.X11-unix/X99 ]]; then
    echo "medcare-browser: Xvnc :99 failed to create X11 socket" >&2
    graceful_shutdown
    exit 1
fi

DISPLAY=:99 \
HOME=/home/browser \
XDG_CONFIG_HOME=/home/browser/.config \
XDG_CACHE_HOME=/home/browser/.cache \
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    openbox --config-file /home/browser/.config/openbox/rc.xml >/var/log/openbox.log 2>&1 &
OPENBOX_PID=$!

DISPLAY=:99 xrdp-chansrv >/var/log/xrdp-chansrv.log 2>&1 &
CHANSRV_PID=$!

xrdp --nodaemon >/var/log/xrdp-fg.log 2>&1 &
XRDP_PID=$!

CHROME_ARGS=(
    "--user-data-dir=/data/profile"
    "--remote-debugging-address=127.0.0.1"
    "--remote-debugging-port=9222"
    "--lang=zh-CN"
    "--no-first-run"
    "--no-default-browser-check"
    "--disable-background-networking"
    "--disable-sync"
    "--window-position=0,0"
)
if [[ -n "${CHROME_SCALE_FACTOR}" ]]; then
    CHROME_ARGS+=("--force-device-scale-factor=${CHROME_SCALE_FACTOR}")
fi
if [[ -n "${BROWSER_PROXY}" ]]; then
    CHROME_ARGS+=("--proxy-server=${BROWSER_PROXY}")
fi
if [[ "${MEDCARE_CHROME_NO_SANDBOX}" == "1" ]]; then
    CHROME_ARGS+=("--no-sandbox")
fi
CHROME_ARGS+=("${INITIAL_URL}")

DISPLAY=:99 \
HOME=/home/browser \
XDG_CONFIG_HOME=/home/browser/.config \
XDG_CACHE_HOME=/home/browser/.cache \
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    google-chrome-stable "${CHROME_ARGS[@]}" >/var/log/chrome.log 2>&1 &
CHROME_PID=$!

HOME=/home/browser \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    python3 /usr/local/lib/medcare-browser/cdp_proxy.py \
    --listen-host 0.0.0.0 \
    --listen-port 9223 \
    --target-host 127.0.0.1 \
    --target-port 9222 >/var/log/cdp-proxy.log 2>&1 &
PROXY_PID=$!

while true; do
    for critical_pid in "${XVNC_PID}" "${OPENBOX_PID}" "${CHANSRV_PID}" "${XRDP_PID}" "${CHROME_PID}" "${PROXY_PID}"; do
        if ! kill -0 "${critical_pid}" 2>/dev/null; then
            echo "medcare-browser: critical process ${critical_pid} exited unexpectedly" >&2
            graceful_shutdown
            exit 1
        fi
    done
    sleep 1
done
