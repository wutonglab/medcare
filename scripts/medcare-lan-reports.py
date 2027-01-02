#!/usr/bin/env python3
"""Generic read-only LAN HTTP server for de-identified MedCare report deliverables."""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import socket
import stat
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_BIND = "0.0.0.0"
DEFAULT_PORT = 8088

ALLOWED_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".ics": "text/calendar; charset=utf-8",
}

_IPV4_LAN_NETS = (
    ipaddress.IPv4Network((0x7F000000, 8)),   # RFC 1122 loopback
    ipaddress.IPv4Network((0x0A000000, 8)),   # RFC 1918 private Class A
    ipaddress.IPv4Network((0xAC100000, 12)),  # RFC 1918 private Class B
    ipaddress.IPv4Network((0xC0A80000, 16)),  # RFC 1918 private Class C
    ipaddress.IPv4Network((0xA9FE0000, 16)),  # RFC 3927 link-local
    ipaddress.IPv4Network((0x64400000, 10)),  # RFC 6598 CGNAT / shared
)
_IPV6_LAN_NETS = (
    ipaddress.IPv6Network((1, 128)),            # RFC 4291 loopback (::1/128)
    ipaddress.IPv6Network((0xFC00 << 112, 7)),  # RFC 4193 unique local (fc00::/7)
    ipaddress.IPv6Network((0xFE80 << 112, 10)), # RFC 4291 link-local (fe80::/10)
)


def is_lan_client(host: str) -> bool:
    raw = host.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in _IPV4_LAN_NETS)
    return any(addr in net for net in _IPV6_LAN_NETS)


def _is_safe_segment(seg: str) -> bool:
    return bool(seg) and "/" not in seg and "\\" not in seg and "\x00" not in seg and not seg.startswith(".")


def open_reports_root(raw_dir: str | Path) -> tuple[Path, int]:
    raw_p = Path(raw_dir).expanduser()
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(raw_p), os.O_RDONLY | o_dir | o_nofollow | o_nonblock)
    try:
        st = os.fstat(fd)
        root = Path(os.path.realpath(raw_p))
        lst = os.lstat(root)
        if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
            raise ValueError(f"reports path is not a directory: {raw_dir}")
        return root, fd
    except Exception:
        os.close(fd)
        raise


def resolve_reports_dir(raw_dir: str | Path) -> Path:
    root, fd = open_reports_root(raw_dir)
    os.close(fd)
    return root


def load_aliases(
    aliases_file: str | Path | None,
    reports_dir: str | Path | None = None,
    *,
    root_fd: int | None = None,
) -> dict[str, str]:
    if not aliases_file:
        return {}
    p = Path(aliases_file).expanduser()
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(p), os.O_RDONLY | o_nofollow | o_nonblock)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"aliases path is not a regular file: {p}")
        os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = json.loads(f.read().decode("utf-8"))
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict):
        raise ValueError("aliases JSON must be an object mapping alias -> filename")
    owns_rfd = False
    rfd = root_fd
    if rfd is None and reports_dir is not None:
        _, rfd = open_reports_root(reports_dir)
        owns_rfd = True
    try:
        out: dict[str, str] = {}
        for alias, target in raw.items():
            if not isinstance(alias, str) or not isinstance(target, str):
                raise ValueError("aliases JSON keys and values must be strings")
            if not _is_safe_segment(alias) or not _is_safe_segment(target):
                raise ValueError(f"unsafe alias mapping rejected: {alias!r} -> {target!r}")
            a_ext = Path(alias).suffix.lower()
            t_ext = Path(target).suffix.lower()
            if (a_ext and a_ext not in ALLOWED_CONTENT_TYPES) or t_ext not in ALLOWED_CONTENT_TYPES:
                raise ValueError(f"disallowed extension in alias mapping: {alias!r} -> {target!r}")
            if rfd is not None:
                try:
                    lst = os.lstat(target, dir_fd=rfd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise ValueError(f"inaccessible alias target rejected: {target!r}") from exc
                else:
                    if not stat.S_ISREG(lst.st_mode):
                        raise ValueError(f"symlink or non-regular alias target rejected: {target!r}")
            out[alias] = target
        return out
    finally:
        if owns_rfd and rfd is not None:
            os.close(rfd)


def _open_from_root_fd(
    root_fd: int,
    rel_parts: list[str],
    head_only: bool,
) -> tuple[str, tuple[bytes, int, str] | None]:
    if not rel_parts or not all(_is_safe_segment(s) for s in rel_parts):
        return "rejected", None
    ctype = ALLOWED_CONTENT_TYPES.get(Path(rel_parts[-1]).suffix.lower())
    if ctype is None:
        return "rejected", None
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    cur_fd = root_fd
    owns_cur = False
    file_fd = -1
    try:
        for seg in rel_parts[:-1]:
            nxt = os.open(seg, os.O_RDONLY | o_directory | o_nofollow | o_nonblock, dir_fd=cur_fd)
            if owns_cur:
                os.close(cur_fd)
            cur_fd = nxt
            owns_cur = True
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                return "rejected", None
        file_fd = os.open(rel_parts[-1], os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=cur_fd)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "rejected", None
    finally:
        if owns_cur:
            os.close(cur_fd)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return "rejected", None
        if head_only:
            return "ok", (b"", st.st_size, ctype)
        os.set_blocking(file_fd, True)
        with os.fdopen(file_fd, "rb") as f:
            file_fd = -1
            data = f.read()
        return "ok", (data, len(data), ctype)
    except OSError:
        return "rejected", None
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _list_root_entries(root_fd: int) -> list[tuple[str, bool]]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    scan_fd = os.open(".", os.O_RDONLY | o_dir | o_nofollow, dir_fd=root_fd)
    try:
        rows: list[tuple[str, bool]] = []
        with os.scandir(scan_fd) as it:
            for entry in it:
                try:
                    is_reg = entry.is_file(follow_symlinks=False)
                except OSError:
                    is_reg = False
                rows.append((entry.name, is_reg))
        rows.sort(key=lambda r: r[0])
        return rows
    finally:
        os.close(scan_fd)


def _render_safe_index(root_fd: int) -> bytes:
    items: list[str] = []
    for name, is_reg in _list_root_entries(root_fd):
        if not is_reg or name.startswith(".") or not _is_safe_segment(name):
            continue
        if Path(name).suffix.lower() not in ALLOWED_CONTENT_TYPES:
            continue
        href = "/" + urllib.parse.quote(name)
        label = html.escape(name, quote=True)
        items.append(f'<li><a href="{href}">{label}</a></li>')
    listing = "\n".join(items) if items else "<li>No reports available.</li>"
    doc = (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "<meta charset=\"utf-8\">\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<title>MedCare LAN Reports</title>\n</head>\n<body>\n"
        "<h1>MedCare LAN Reports</h1>\n<ul>\n"
        f"{listing}\n</ul>\n</body>\n</html>\n"
    )
    return doc.encode("utf-8")


def _resolve_from_fd(
    root_fd: int,
    req_path: str,
    aliases: Mapping[str, str],
    head_only: bool,
    *,
    portal_fd: int | None = None,
) -> tuple[bytes, int, str] | None:
    raw_path = req_path.split("?", 1)[0].split("#", 1)[0]
    unquoted = urllib.parse.unquote(raw_path)
    if not unquoted.startswith("/") or "\x00" in unquoted or "\\" in unquoted:
        return None
    if unquoted == "/":
        st_idx, res_idx = _open_from_root_fd(root_fd, ["index.html"], head_only=head_only)
        if st_idx == "ok" and res_idx is not None:
            return res_idx
        if st_idx == "absent" and portal_fd is not None and portal_fd >= 0:
            st_pidx, res_pidx = _open_from_root_fd(portal_fd, ["index.html"], head_only=head_only)
            if st_pidx == "ok" and res_pidx is not None:
                return res_pidx
        body = _render_safe_index(root_fd)
        return (b"" if head_only else body), len(body), "text/html; charset=utf-8"
    parts = unquoted[1:].split("/")
    if not parts or not all(_is_safe_segment(p) for p in parts):
        return None
    req_ext = Path(parts[-1]).suffix.lower()
    if req_ext and req_ext not in ALLOWED_CONTENT_TYPES:
        return None
    if len(parts) == 1 and parts[0] in aliases:
        target = aliases[parts[0]]
        if not _is_safe_segment(target):
            return None
        st_alias, res_alias = _open_from_root_fd(root_fd, [target], head_only=head_only)
        return res_alias if st_alias == "ok" else None
    if req_ext in ALLOWED_CONTENT_TYPES:
        st_exact, res_exact = _open_from_root_fd(root_fd, parts, head_only=head_only)
        if st_exact == "ok":
            return res_exact
        if st_exact != "absent":
            return None
    else:
        try:
            os.lstat(parts[0], dir_fd=root_fd)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None
    if (
        portal_fd is not None
        and portal_fd >= 0
        and len(parts) == 1
        and req_ext == ".html"
    ):
        st_portal, res_portal = _open_from_root_fd(portal_fd, [parts[0]], head_only=head_only)
        if st_portal == "ok":
            return res_portal
        if st_portal != "absent":
            return None
    if len(parts) == 1 and len(parts[0]) >= 3 and parts[0][:2].isdigit() and parts[0][2] == "-":
        prefix = parts[0][:3]
        cands = [
            name
            for name, is_reg in _list_root_entries(root_fd)
            if is_reg
            and not name.startswith(".")
            and name.startswith(prefix)
            and Path(name).suffix.lower() in ALLOWED_CONTENT_TYPES
            and (not req_ext or Path(name).suffix.lower() == req_ext)
        ]
        if len(cands) == 1:
            st_fb, res_fb = _open_from_root_fd(root_fd, [cands[0]], head_only=head_only)
            return res_fb if st_fb == "ok" else None
    return None


def resolve_response(
    reports_root: int | str | Path,
    req_path: str,
    aliases: Mapping[str, str],
    head_only: bool = False,
    *,
    portal_root: int | str | Path | None = None,
) -> tuple[bytes, int, str] | None:
    owns_rfd = not isinstance(reports_root, int)
    rfd = reports_root if isinstance(reports_root, int) else open_reports_root(reports_root)[1]
    owns_pfd = False
    pfd: int | None = None
    try:
        if portal_root is not None:
            if isinstance(portal_root, int):
                pfd = portal_root
            else:
                _, pfd = open_reports_root(portal_root)
                owns_pfd = True
        return _resolve_from_fd(rfd, req_path, aliases, head_only=head_only, portal_fd=pfd)
    finally:
        if owns_pfd and pfd is not None:
            os.close(pfd)
        if owns_rfd:
            os.close(rfd)


class LANReportsServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        reports_dir: str | Path,
        aliases: Mapping[str, str] | None = None,
        *,
        aliases_file: str | Path | None = None,
        portal_dir: str | Path | None = None,
    ):
        self.portal_dir: Path | None = None
        self.portal_fd = -1
        self.reports_dir, self.root_fd = open_reports_root(reports_dir)
        try:
            if portal_dir:
                self.portal_dir, self.portal_fd = open_reports_root(portal_dir)
            loaded = load_aliases(aliases_file, root_fd=self.root_fd) if aliases_file else {}
            if aliases:
                loaded.update(aliases)
            self.aliases = loaded
            super().__init__(server_address, LANReportsHandler)
        except Exception:
            self._close_root_fd()
            raise

    def _close_root_fd(self) -> None:
        pfd = getattr(self, "portal_fd", -1)
        if pfd >= 0:
            self.portal_fd = -1
            os.close(pfd)
        fd = getattr(self, "root_fd", -1)
        if fd >= 0:
            self.root_fd = -1
            os.close(fd)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self._close_root_fd()


class LANReportsHandler(BaseHTTPRequestHandler):
    server_version = "MedCareLAN/1.0"
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def send_response(self, code: int, message: str | None = None) -> None:
        super().send_response(code, message)
        if code >= 200:
            self.send_header("Cache-Control", "no-store, max-age=0, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")

    def _send_method_not_allowed(self) -> None:
        self.close_connection = True
        self.send_response(405, "Method Not Allowed")
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        msg = b"405 Method Not Allowed: read-only server\n"
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)

    def handle_expect_100(self) -> bool:
        if not is_lan_client(self.client_address[0]):
            self.send_error(403, "LAN access only")
            return False
        if self.command not in ("GET", "HEAD"):
            self._send_method_not_allowed()
            return False
        return super().handle_expect_100()

    def parse_request(self) -> bool:
        line = str(self.raw_requestline, "iso-8859-1").rstrip("\r\n")
        words = line.split()
        if not words:
            return False
        self.requestline = line
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        self.command = words[0]
        if not is_lan_client(self.client_address[0]):
            self.send_error(403, "LAN access only")
            return False
        if len(words) != 3 or words[2] not in ("HTTP/1.0", "HTTP/1.1"):
            code = 505 if (len(words) == 3 and words[2].startswith("HTTP/")) else 400
            self.send_error(code, "HTTP/1.0 or HTTP/1.1 required")
            return False
        if not super().parse_request():
            return False
        if self.request_version not in ("HTTP/1.0", "HTTP/1.1"):
            self.request_version = "HTTP/1.1"
            self.close_connection = True
            self.send_error(505, "HTTP/1.0 or HTTP/1.1 required")
            return False
        if self.command not in ("GET", "HEAD"):
            self._send_method_not_allowed()
            return False
        return True

    def _serve(self, head_only: bool) -> None:
        srv: LANReportsServer = self.server  # type: ignore[assignment]
        parts = self.requestline.split()
        req_target = parts[1] if len(parts) >= 2 else self.path
        res = _resolve_from_fd(
            srv.root_fd,
            req_target,
            srv.aliases,
            head_only=head_only,
            portal_fd=srv.portal_fd if srv.portal_fd >= 0 else None,
        )
        if res is None:
            self.send_error(404, "Report not found")
            return
        body, length, ctype = res
        self.close_connection = True
        self.send_response(200)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

    def do_HEAD(self) -> None:
        self._serve(head_only=True)

    def do_GET(self) -> None:
        self._serve(head_only=False)


def create_server(
    reports_dir: str | Path,
    bind: str = DEFAULT_BIND,
    port: int = DEFAULT_PORT,
    aliases: Mapping[str, str] | None = None,
    *,
    aliases_file: str | Path | None = None,
    portal_dir: str | Path | None = None,
) -> LANReportsServer:
    cls: type[LANReportsServer] = LANReportsServer
    if ":" in bind:
        class _IPv6LANReportsServer(LANReportsServer):
            address_family = socket.AF_INET6
        cls = _IPv6LANReportsServer
    return cls(
        (bind, port),
        reports_dir,
        aliases=aliases,
        aliases_file=aliases_file,
        portal_dir=portal_dir,
    )


def parse_config(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> argparse.Namespace:
    environ = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Read-only LAN HTTP server for MedCare reports.")
    parser.add_argument(
        "--reports-dir",
        default=environ.get("MEDCARE_LAN_REPORTS_DIR", "").strip(),
        help="Directory containing report files (or set MEDCARE_LAN_REPORTS_DIR).",
    )
    parser.add_argument(
        "--portal-dir",
        default=environ.get("MEDCARE_LAN_PORTAL_DIR", "").strip() or None,
        help="Optional directory containing generated portal HTML files (or set MEDCARE_LAN_PORTAL_DIR).",
    )
    parser.add_argument(
        "--bind",
        default=environ.get("MEDCARE_LAN_REPORTS_BIND", "").strip() or DEFAULT_BIND,
        help=f"Bind address (or MEDCARE_LAN_REPORTS_BIND, default {DEFAULT_BIND}).",
    )
    raw_port = environ.get("MEDCARE_LAN_REPORTS_PORT", "").strip()
    try:
        default_port = int(raw_port) if raw_port else DEFAULT_PORT
    except ValueError:
        parser.error(f"invalid MEDCARE_LAN_REPORTS_PORT: {raw_port!r}")
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"TCP listen port (or MEDCARE_LAN_REPORTS_PORT, default {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--aliases-file",
        default=environ.get("MEDCARE_LAN_REPORTS_ALIASES", "").strip() or None,
        help="Optional JSON file mapping alias -> filename (or MEDCARE_LAN_REPORTS_ALIASES).",
    )
    args = parser.parse_args(argv)
    if not args.reports_dir:
        parser.error("--reports-dir or MEDCARE_LAN_REPORTS_DIR is required")
    if not (0 <= args.port <= 65535):
        parser.error("--port must be between 0 and 65535")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_config(argv)
    with create_server(
        args.reports_dir,
        bind=args.bind,
        port=args.port,
        aliases_file=args.aliases_file,
        portal_dir=args.portal_dir,
    ) as srv:
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
