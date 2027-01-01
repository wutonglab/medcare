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

if ! [[ "${SCREEN_RES}" =~ ^[0-9]{3,4}x[0-9]{3,4}$ ]]; then
    echo "medcare-browser: invalid SCREEN_RES=${SCREEN_RES}" >&2
    exit 2
fi

if [[ -n "${CHROME_SCALE_FACTOR}" ]] && ! [[ "${CHROME_SCALE_FACTOR}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "medcare-browser: invalid CHROME_SCALE_FACTOR=${CHROME_SCALE_FACTOR}" >&2
    exit 2
fi

if [[ ! -f "${RDP_PASS_FILE}" ]] || [[ -L "${RDP_PASS_FILE}" ]] || [[ ! -s "${RDP_PASS_FILE}" ]]; then
    echo "medcare-browser: missing or invalid mounted RDP_PASS_FILE (${RDP_PASS_FILE})" >&2
    exit 2
fi

umask 077
VNC_PASSWD_RUNTIME="/tmp/.medcare-vncpasswd"
rm -f "${VNC_PASSWD_RUNTIME}"
tr -d '\r\n' < "${RDP_PASS_FILE}" | vncpasswd -f > "${VNC_PASSWD_RUNTIME}"
chown 1000:1000 "${VNC_PASSWD_RUNTIME}"
chmod 0600 "${VNC_PASSWD_RUNTIME}"

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /var/run/xrdp/xrdp.pid /var/run/xrdp/xrdp-chansrv.pid
rm -f /data/profile/SingletonLock /data/profile/SingletonCookie /data/profile/SingletonSocket
chown 1000:1000 /data/profile /data/inbox /data/raw

python3 - <<'PY'
import json, os
from pathlib import Path

pref_dir = Path("/data/profile/Default")
pref_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chown(pref_dir, 1000, 1000)
pref_file = pref_dir / "Preferences"
prefs = {}
if pref_file.is_file() and not pref_file.is_symlink():
    try:
        prefs = json.loads(pref_file.read_text(encoding="utf-8"))
    except Exception:
        prefs = {}
if not isinstance(prefs, dict):
    prefs = {}
prof = prefs.setdefault("profile", {})
if isinstance(prof, dict):
    prof["exit_type"] = "Normal"
    prof["exited_cleanly"] = True
dl = prefs.setdefault("download", {})
if isinstance(dl, dict):
    dl["default_directory"] = "/data/inbox"
    dl["prompt_for_download"] = False
    dl["directory_upgrade"] = True
tmp = pref_dir / ".Preferences.medcare"
tmp.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
os.chown(tmp, 1000, 1000)
os.chmod(tmp, 0o600)
os.replace(tmp, pref_file)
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

    python3 - <<'PY' || true
import os, signal, time
from pathlib import Path

def chrome_pids():
    found = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            st = p.stat()
            if st.st_uid != 1000:
                continue
            raw = (p / "cmdline").read_bytes()
        except OSError:
            continue
        if b"chrome" in raw:
            found.append(int(p.name))
    return found

rem = chrome_pids()
for pid in rem:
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

runuser -u browser -- Xvnc :99 \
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

DISPLAY=:99 runuser -u browser -- openbox --config-file /home/browser/.config/openbox/rc.xml >/var/log/openbox.log 2>&1 &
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

DISPLAY=:99 HOME=/home/browser runuser -u browser -- google-chrome-stable "${CHROME_ARGS[@]}" >/var/log/chrome.log 2>&1 &
CHROME_PID=$!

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
