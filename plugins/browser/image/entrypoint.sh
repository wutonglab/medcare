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
MEDCARE_ALLOW_PRIVATE_NET="${MEDCARE_ALLOW_PRIVATE_NET:-0}"
MEDCARE_EXPECTED_MOUNTS="${MEDCARE_EXPECTED_MOUNTS:-}"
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

if [[ -n "${BROWSER_PROXY}" ]] && ! [[ "${BROWSER_PROXY}" =~ ^http://(\[[0-9a-fA-F:]+\]|[A-Za-z0-9._-]+):[1-9][0-9]{0,4}/?$ ]]; then
    echo "medcare-browser: unsupported BROWSER_PROXY (only http://host:port without credentials is allowed)" >&2
    exit 2
fi

if [[ -n "${MEDCARE_EXPECTED_MOUNTS}" ]]; then
    if [[ ! -f "${RDP_PASS_FILE}" ]] || [[ -L "${RDP_PASS_FILE}" ]] || [[ ! -s "${RDP_PASS_FILE}" ]]; then
        echo "medcare-browser: missing or invalid mounted RDP_PASS_FILE (${RDP_PASS_FILE})" >&2
        exit 2
    fi
fi

# Verify exact mounted (st_dev, st_ino) identity BEFORE reading RDP_PASS_FILE or launching Xvnc/xrdp/Chrome!
if [[ -n "${MEDCARE_EXPECTED_MOUNTS}" ]]; then
    MEDCARE_EXPECTED_MOUNTS="${MEDCARE_EXPECTED_MOUNTS}" RDP_PASS_FILE="${RDP_PASS_FILE}" python3 - <<'PY'
import os, stat, sys

spec = os.environ["MEDCARE_EXPECTED_MOUNTS"].strip()
pass_file = os.environ["RDP_PASS_FILE"]
mount_targets = {
    "profile": ("/data/profile", True),
    "inbox": ("/data/inbox", True),
    "raw": ("/data/raw", True),
    "rdp_pass": (pass_file, False),
}

parsed: dict[str, tuple[int, int]] = {}
for item in spec.split(","):
    parts = item.strip().split(":")
    if len(parts) != 3 or parts[0] not in mount_targets:
        print(f"medcare-browser: malformed MEDCARE_EXPECTED_MOUNTS entry: {item!r}", file=sys.stderr)
        sys.exit(2)
    try:
        parsed[parts[0]] = (int(parts[1]), int(parts[2]))
    except ValueError:
        print(f"medcare-browser: non-integer dev/ino in MEDCARE_EXPECTED_MOUNTS: {item!r}", file=sys.stderr)
        sys.exit(2)

if set(parsed.keys()) != set(mount_targets.keys()):
    print(f"medcare-browser: incomplete MEDCARE_EXPECTED_MOUNTS keys: {sorted(parsed.keys())}", file=sys.stderr)
    sys.exit(2)

o_dir = getattr(os, "O_DIRECTORY", 0)
o_nofollow = getattr(os, "O_NOFOLLOW", 0)

for key, (path, is_dir) in mount_targets.items():
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        print(f"medcare-browser: symlink forbidden on mount {key} ({path})", file=sys.stderr)
        sys.exit(2)
    flags = os.O_RDONLY | o_nofollow | (o_dir if is_dir else 0)
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if is_dir and not stat.S_ISDIR(fst.st_mode):
            print(f"medcare-browser: mount {key} ({path}) is not a directory", file=sys.stderr)
            sys.exit(2)
        if not is_dir and not stat.S_ISREG(fst.st_mode):
            print(f"medcare-browser: mount {key} ({path}) is not a regular file", file=sys.stderr)
            sys.exit(2)
        got = (fst.st_dev, fst.st_ino)
        exp = parsed[key]
        if got != exp:
            print(
                f"medcare-browser: mount {key} ({path}) identity mismatch: got dev:ino={got[0]}:{got[1]}, expected {exp[0]}:{exp[1]}",
                file=sys.stderr,
            )
            sys.exit(2)
    finally:
        os.close(fd)
PY
fi

PRIMARY_USER="medcare"
if ! id -u "${PRIMARY_USER}" >/dev/null 2>&1; then
    PRIMARY_USER="browser"
fi
if [[ "$(id -g "${PRIMARY_USER}")" != "${HOST_GID}" ]]; then
    groupmod -o -g "${HOST_GID}" "${PRIMARY_USER}"
fi
if [[ "$(id -u "${PRIMARY_USER}")" != "${HOST_UID}" ]]; then
    usermod -o -u "${HOST_UID}" -g "${HOST_GID}" "${PRIMARY_USER}"
fi
if id -u browser >/dev/null 2>&1 && [[ "${PRIMARY_USER}" != "browser" ]]; then
    usermod -o -u "${HOST_UID}" -g "${HOST_GID}" browser >/dev/null 2>&1 || true
fi

USER_HOME="/home/medcare"
if [[ ! -d "${USER_HOME}" && -d "/home/browser" && ! -L "/home/browser" ]]; then
    USER_HOME="/home/browser"
fi

XDG_RUNTIME_DIR="/tmp/.medcare-runtime"
rm -rf "${XDG_RUNTIME_DIR}"
install -d -m 0700 -o "${HOST_UID}" -g "${HOST_GID}" \
    "${XDG_RUNTIME_DIR}" \
    "${USER_HOME}" \
    "${USER_HOME}/.config" \
    "${USER_HOME}/.config/openbox" \
    "${USER_HOME}/.config/google-chrome" \
    "${USER_HOME}/.config/google-chrome/Crash Reports" \
    "${USER_HOME}/.cache" \
    "${USER_HOME}/.local" \
    "${USER_HOME}/.local/share" \
    "${USER_HOME}/.pki"
if [[ ! -f "${USER_HOME}/.config/openbox/rc.xml" && -f /etc/xdg/openbox/rc.xml ]]; then
    cp /etc/xdg/openbox/rc.xml "${USER_HOME}/.config/openbox/rc.xml"
fi
chown -hR "${HOST_UID}:${HOST_GID}" "${USER_HOME}"

umask 077
VNC_PASSWD_RUNTIME="${XDG_RUNTIME_DIR}/.medcare-vncpasswd"
RUNTIME_PLAIN_PASS="${XDG_RUNTIME_DIR}/.medcare-rdp-pass"
rm -f "${VNC_PASSWD_RUNTIME}" "${RUNTIME_PLAIN_PASS}"

RDP_PASSWORD_SOURCE="$(RDP_PASS_FILE="${RDP_PASS_FILE}" RUNTIME_PLAIN_PASS="${RUNTIME_PLAIN_PASS}" python3 - <<'PY'
import errno, ipaddress, os, re, stat, sys

DEFAULT_PASS_PATH = "/run/medcare-browser/rdp-password"
ALLOWED_SOURCES = frozenset({"default", "env:MEDCARE_RDP_PASSWORD", "password_file", "existing_password_file", "random_generated"})

raw_pf = os.environ.get("RDP_PASS_FILE", "")
raw_pf_alt = os.environ.get("MEDCARE_RDP_PASSWORD_FILE", "")
if (raw_pf and not raw_pf.strip()) or (raw_pf_alt and not raw_pf_alt.strip()):
    print("medcare-browser: whitespace-only RDP_PASS_FILE / MEDCARE_RDP_PASSWORD_FILE is invalid", file=sys.stderr)
    sys.exit(2)

eff_pf = raw_pf_alt.strip() or raw_pf.strip()
has_expected_mounts = bool(os.environ.get("MEDCARE_EXPECTED_MOUNTS", "").strip())
file_required = bool(
    has_expected_mounts
    or raw_pf_alt.strip()
    or (eff_pf and eff_pf != DEFAULT_PASS_PATH)
    or (eff_pf and os.path.lexists(eff_pf))
)

src_hint = os.environ.get("MEDCARE_RDP_PASSWORD_SOURCE", "").strip()
o_nofollow = getattr(os, "O_NOFOLLOW", 0)

if file_required:
    try:
        lst = os.lstat(eff_pf)
    except OSError as exc:
        print(f"medcare-browser: configured RDP password file missing or inaccessible ({eff_pf}): {exc}", file=sys.stderr)
        sys.exit(2)
    if stat.S_ISLNK(lst.st_mode):
        print(f"medcare-browser: symlink forbidden for RDP password file ({eff_pf})", file=sys.stderr)
        sys.exit(2)
    try:
        fd = os.open(eff_pf, os.O_RDONLY | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            print(f"medcare-browser: symlink forbidden for RDP password file ({eff_pf})", file=sys.stderr)
        else:
            print(f"medcare-browser: cannot open RDP password file ({eff_pf}): {exc}", file=sys.stderr)
        sys.exit(2)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            print(f"medcare-browser: RDP password file must be a regular file ({eff_pf})", file=sys.stderr)
            sys.exit(2)
        if (fst.st_mode & 0o077) != 0:
            print(f"medcare-browser: RDP password file has insecure permissions; expected 0600 or 0400 ({eff_pf})", file=sys.stderr)
            sys.exit(2)
        if fst.st_size == 0 or fst.st_size > 512:
            print(f"medcare-browser: RDP password file is empty or exceeds 512 bytes ({eff_pf})", file=sys.stderr)
            sys.exit(2)
        raw_bytes = os.read(fd, 513)
    finally:
        os.close(fd)
    try:
        pw = raw_bytes.decode("ascii").strip("\r\n")
    except UnicodeDecodeError:
        print(f"medcare-browser: RDP password file must contain printable ASCII characters ({eff_pf})", file=sys.stderr)
        sys.exit(2)
    pat = r"[!-~]{6,128}" if src_hint == "existing_password_file" else r"[!-~]{6,8}"
    if not re.fullmatch(pat, pw):
        print(
            "medcare-browser: invalid password in RDP password file "
            "(must be 6..8 printable ASCII non-whitespace characters; TigerVNC VncAuth honors at most 8 characters)",
            file=sys.stderr,
        )
        sys.exit(2)
    if pw == "medcare" and src_hint == "default":
        src = "default"
    elif src_hint in ALLOWED_SOURCES and src_hint != "default":
        src = src_hint
    else:
        src = "password_file"
elif os.environ.get("MEDCARE_RDP_PASSWORD", "") != "":
    pw = os.environ["MEDCARE_RDP_PASSWORD"].strip("\r\n")
    if not re.fullmatch(r"[!-~]{6,8}", pw):
        print(
            "medcare-browser: invalid MEDCARE_RDP_PASSWORD "
            "(must be 6..8 printable ASCII non-whitespace characters; TigerVNC VncAuth honors at most 8 characters)",
            file=sys.stderr,
        )
        sys.exit(2)
    src = "env:MEDCARE_RDP_PASSWORD"
else:
    pw = "medcare"
    src = "default"

raw_bind = (
    os.environ.get("MEDCARE_RDP_BIND", "").strip()
    or os.environ.get("RDP_BIND", "").strip()
    or os.environ.get("MEDCARE_RDP_HOST_BIND", "").strip()
)
if raw_bind:
    clean_bind = raw_bind.strip("[]")
    try:
        bind_ip = ipaddress.ip_address(clean_bind)
    except ValueError:
        print(f"medcare-browser: invalid MEDCARE_RDP_BIND/RDP_BIND address: {raw_bind!r}", file=sys.stderr)
        sys.exit(2)
    if bind_ip.is_multicast:
        print(f"medcare-browser: multicast MEDCARE_RDP_BIND/RDP_BIND forbidden: {clean_bind!r}", file=sys.stderr)
        sys.exit(2)
    if not bind_ip.is_loopback and pw == "medcare":
        print(
            f"medcare-browser: public default RDP preset 'medcare' is forbidden on non-loopback RDP bind ({bind_ip}); "
            "supply a non-default 6..8 character credential",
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
unset MEDCARE_RDP_PASSWORD

if command -v chpasswd >/dev/null 2>&1; then
    { printf '%s:' "${PRIMARY_USER}"; tr -d '\r\n' < "${RUNTIME_PLAIN_PASS}"; printf '\n'; } | chpasswd 2>/dev/null || true
fi
tr -d '\r\n' < "${RUNTIME_PLAIN_PASS}" | vncpasswd -f > "${VNC_PASSWD_RUNTIME}"
rm -f "${RUNTIME_PLAIN_PASS}"
chown "${HOST_UID}:${HOST_GID}" "${VNC_PASSWD_RUNTIME}"
chmod 0600 "${VNC_PASSWD_RUNTIME}"

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /var/run/xrdp/xrdp.pid /var/run/xrdp/xrdp-chansrv.pid
chmod 0755 /data

# Never chown host bind mounts (/data/profile, /data/inbox, /data/raw)!
# Initialize /data/profile strictly after dropping privileges to HOST_UID:HOST_GID using O_NOFOLLOW.
MEDCARE_EXPECTED_MOUNTS="${MEDCARE_EXPECTED_MOUNTS}" setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --clear-groups -- python3 - <<'PY'
import contextlib, errno, json, os, secrets, stat

my_uid = os.getuid()
o_dir = getattr(os, "O_DIRECTORY", 0)
o_nofollow = getattr(os, "O_NOFOLLOW", 0)

exp_map: dict[str, tuple[int, int]] = {}
raw_spec = os.environ.get("MEDCARE_EXPECTED_MOUNTS", "").strip()
if raw_spec:
    for item in raw_spec.split(","):
        k, d_s, i_s = item.strip().split(":")
        exp_map[k] = (int(d_s), int(i_s))

for key, req_mount in (("profile", "/data/profile"), ("inbox", "/data/inbox"), ("raw", "/data/raw")):
    mfd = os.open(req_mount, os.O_RDONLY | o_dir | o_nofollow)
    try:
        mst = os.fstat(mfd)
        if not stat.S_ISDIR(mst.st_mode):
            raise SystemExit(f"mount {req_mount} is not a directory")
        if mst.st_uid != my_uid:
            raise SystemExit(f"mount {req_mount} uid={mst.st_uid} != browser uid={my_uid}")
        if key in exp_map and (mst.st_dev, mst.st_ino) != exp_map[key]:
            raise SystemExit(f"mount {req_mount} inode changed before profile init")
    finally:
        os.close(mfd)

prof_fd = os.open("/data/profile", os.O_RDONLY | o_dir | o_nofollow)
try:
    if "profile" in exp_map:
        pst0 = os.fstat(prof_fd)
        if (pst0.st_dev, pst0.st_ino) != exp_map["profile"]:
            raise SystemExit("profile mount identity changed before Preferences init")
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

# Start CDP proxy + connection-time egress guard (127.0.0.1:9224) BEFORE Chrome launches!
PROXY_ARGS=(
    "--listen-host" "0.0.0.0"
    "--listen-port" "9223"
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

HOME="${USER_HOME}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    python3 /usr/local/lib/medcare-browser/cdp_proxy.py "${PROXY_ARGS[@]}" >/var/log/cdp-proxy.log 2>&1 &
PROXY_PID=$!

python3 - <<'PY'
import socket, sys, time
deadline = time.monotonic() + 8.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", 9224), timeout=0.5):
            sys.exit(0)
    except OSError:
        time.sleep(0.1)
print("medcare-browser: egress guard 127.0.0.1:9224 failed to start", file=sys.stderr)
sys.exit(1)
PY

HOME="${USER_HOME}" \
XDG_CONFIG_HOME="${USER_HOME}/.config" \
XDG_CACHE_HOME="${USER_HOME}/.cache" \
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
HOME="${USER_HOME}" \
XDG_CONFIG_HOME="${USER_HOME}/.config" \
XDG_CACHE_HOME="${USER_HOME}/.cache" \
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    openbox --config-file "${USER_HOME}/.config/openbox/rc.xml" >/var/log/openbox.log 2>&1 &
OPENBOX_PID=$!

DISPLAY=:99 xrdp-chansrv >/var/log/xrdp-chansrv.log 2>&1 &
CHANSRV_PID=$!

XRDP_RUNTIME_DIR="/run/medcare/xrdp"
if [[ -L "${XRDP_RUNTIME_DIR}" ]]; then
    echo "medcare-browser: symlink forbidden at ${XRDP_RUNTIME_DIR}" >&2
    graceful_shutdown
    exit 2
fi
install -d -m 0700 -o 0 -g 0 "${XRDP_RUNTIME_DIR}"
if ! XRDP_RUNTIME_DIR="${XRDP_RUNTIME_DIR}" python3 - <<'PY'
import os, stat, subprocess

rt_dir = os.environ["XRDP_RUNTIME_DIR"]
o_nofollow = getattr(os, "O_NOFOLLOW", 0)
o_dir = getattr(os, "O_DIRECTORY", 0)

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
    if not (valid_existing(rt_fd, "key.pem", require_private=True) and valid_existing(rt_fd, "cert.pem", require_private=False)):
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
    if not valid_existing(rt_fd, "rsakeys.ini", require_private=True):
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
finally:
    os.close(rt_fd)

etc_rsa = "/etc/xrdp/rsakeys.ini"
if os.path.lexists(etc_rsa):
    os.unlink(etc_rsa)
os.symlink(f"{rt_dir}/rsakeys.ini", etc_rsa)
PY
then
    echo "medcare-browser: failed to initialize runtime xrdp key material" >&2
    graceful_shutdown
    exit 2
fi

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
    "--proxy-bypass-list=<-loopback>"
    "--proxy-server=http://127.0.0.1:9224"
)
if [[ -n "${CHROME_SCALE_FACTOR}" ]]; then
    CHROME_ARGS+=("--force-device-scale-factor=${CHROME_SCALE_FACTOR}")
fi
if [[ "${MEDCARE_CHROME_NO_SANDBOX}" == "1" ]] || ! setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- unshare -Urn true >/dev/null 2>&1; then
    CHROME_ARGS+=("--no-sandbox" "--test-type")
fi
CHROME_ARGS+=("${INITIAL_URL}")

DISPLAY=:99 \
HOME="${USER_HOME}" \
XDG_CONFIG_HOME="${USER_HOME}/.config" \
XDG_CACHE_HOME="${USER_HOME}/.cache" \
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
setpriv --reuid="${HOST_UID}" --regid="${HOST_GID}" --init-groups -- \
    google-chrome-stable "${CHROME_ARGS[@]}" >/var/log/chrome.log 2>&1 &
CHROME_PID=$!

if [[ "${RDP_PASSWORD_SOURCE}" == "default" ]]; then
    echo "medcare-browser: READY | rdp=:3389 (default login: medcare / medcare) | cdp=:9223 (loopback-only)"
else
    echo "medcare-browser: READY | rdp=:3389 (username: medcare, password_source: ${RDP_PASSWORD_SOURCE}) | cdp=:9223 (loopback-only)"
fi

while true; do
    for critical_pid in "${XVNC_PID}" "${OPENBOX_PID}" "${CHANSRV_PID}" "${XRDP_PID}" "${CHROME_PID}" "${PROXY_PID}"; do
        if ! kill -0 "${critical_pid}" 2>/dev/null; then
            echo "medcare-browser: critical process ${critical_pid} exited unexpectedly" >&2
            graceful_shutdown
            exit 1
        fi
    done
    sleep 1 &
    SLEEP_PID=$!
    wait "${SLEEP_PID}" 2>/dev/null || true
done
