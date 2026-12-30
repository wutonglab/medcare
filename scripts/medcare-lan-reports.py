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


def resolve_reports_dir(raw_dir: str | Path) -> Path:
    root = Path(raw_dir).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"reports path is not a directory: {raw_dir}")
    return root


def load_aliases(aliases_file: str | Path | None, reports_dir: Path | None = None) -> dict[str, str]:
    if not aliases_file:
        return {}
    p = Path(aliases_file).expanduser()
    fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"aliases path is not a regular file: {p}")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = json.loads(f.read().decode("utf-8"))
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict):
        raise ValueError("aliases JSON must be an object mapping alias -> filename")
    root = resolve_reports_dir(reports_dir) if reports_dir is not None else None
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
        if root is not None:
            cand = root / target
            if os.path.lexists(cand):
                lst = os.lstat(cand)
                if not stat.S_ISREG(lst.st_mode) or not Path(os.path.realpath(cand)).is_relative_to(root):
                    raise ValueError(f"symlink or non-regular alias target rejected: {target!r}")
        out[alias] = target
    return out


def _open_confined_file(reports_dir: Path, rel_parts: list[str], head_only: bool) -> tuple[bytes, int, str] | None:
    if not rel_parts or not all(_is_safe_segment(s) for s in rel_parts):
        return None
    ctype = ALLOWED_CONTENT_TYPES.get(Path(rel_parts[-1]).suffix.lower())
    if ctype is None:
        return None
    candidate = reports_dir.joinpath(*rel_parts)
    real_cand = Path(os.path.realpath(candidate))
    if not real_cand.is_relative_to(reports_dir) or real_cand == reports_dir:
        return None
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(reports_dir), os.O_RDONLY | o_directory | o_nofollow)
    except OSError:
        return None
    file_fd = -1
    try:
        for seg in rel_parts[:-1]:
            nxt = os.open(seg, os.O_RDONLY | o_directory | o_nofollow, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
        file_fd = os.open(rel_parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(file_fd)
        lst = os.lstat(real_cand)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
            return None
        if head_only:
            return b"", st.st_size, ctype
        with os.fdopen(file_fd, "rb") as f:
            file_fd = -1
            data = f.read()
        return data, len(data), ctype
    except OSError:
        return None
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _render_safe_index(reports_dir: Path) -> bytes:
    items: list[str] = []
    with os.scandir(reports_dir) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        if entry.name.startswith(".") or not _is_safe_segment(entry.name):
            continue
        if Path(entry.name).suffix.lower() not in ALLOWED_CONTENT_TYPES:
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            if not Path(os.path.realpath(entry.path)).is_relative_to(reports_dir):
                continue
        except OSError:
            continue
        href = "/" + urllib.parse.quote(entry.name)
        label = html.escape(entry.name, quote=True)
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


def resolve_response(
    reports_dir: Path,
    req_path: str,
    aliases: Mapping[str, str],
    head_only: bool = False,
) -> tuple[bytes, int, str] | None:
    raw_path = req_path.split("?", 1)[0].split("#", 1)[0]
    unquoted = urllib.parse.unquote(raw_path)
    if not unquoted.startswith("/") or "\x00" in unquoted or "\\" in unquoted:
        return None
    if unquoted == "/":
        body = _render_safe_index(reports_dir)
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
        return _open_confined_file(reports_dir, [target], head_only=head_only)
    if req_ext in ALLOWED_CONTENT_TYPES:
        exact = _open_confined_file(reports_dir, parts, head_only=head_only)
        if exact is not None:
            return exact
    if len(parts) == 1 and len(parts[0]) >= 3 and parts[0][:2].isdigit() and parts[0][2] == "-":
        prefix = parts[0][:3]
        cands: list[str] = []
        with os.scandir(reports_dir) as it:
            for entry in it:
                if entry.name.startswith(".") or not entry.name.startswith(prefix):
                    continue
                ext = Path(entry.name).suffix.lower()
                if ext not in ALLOWED_CONTENT_TYPES or (req_ext and ext != req_ext):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        cands.append(entry.name)
                except OSError:
                    continue
        if len(cands) == 1:
            return _open_confined_file(reports_dir, [cands[0]], head_only=head_only)
    return None


class LANReportsServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], reports_dir: Path, aliases: Mapping[str, str] | None = None):
        self.reports_dir = resolve_reports_dir(reports_dir)
        self.aliases = dict(aliases or {})
        super().__init__(server_address, LANReportsHandler)


class LANReportsHandler(BaseHTTPRequestHandler):
    server_version = "MedCareLAN/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def end_headers(self) -> None:
        if not getattr(self, "_sec_headers_added", False):
            self._sec_headers_added = True
            self.send_header("Cache-Control", "no-store, max-age=0, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def parse_request(self) -> bool:
        self._sec_headers_added = False
        if not super().parse_request():
            return False
        if not is_lan_client(self.client_address[0]):
            self.send_error(403, "LAN access only")
            return False
        if self.command not in ("GET", "HEAD"):
            self.send_response(405, "Method Not Allowed")
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            msg = b"405 Method Not Allowed: read-only server\n"
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return False
        return True

    def _serve(self, head_only: bool) -> None:
        srv: LANReportsServer = self.server  # type: ignore[assignment]
        parts = self.requestline.split()
        req_target = parts[1] if len(parts) >= 2 else self.path
        res = resolve_response(srv.reports_dir, req_target, srv.aliases, head_only=head_only)
        if res is None:
            self.send_error(404, "Report not found")
            return
        body, length, ctype = res
        self.send_response(200)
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
) -> LANReportsServer:
    cls: type[LANReportsServer] = LANReportsServer
    if ":" in bind:
        class _IPv6LANReportsServer(LANReportsServer):
            address_family = socket.AF_INET6
        cls = _IPv6LANReportsServer
    return cls((bind, port), resolve_reports_dir(reports_dir), aliases=aliases)


def parse_config(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> argparse.Namespace:
    environ = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Read-only LAN HTTP server for MedCare reports.")
    parser.add_argument(
        "--reports-dir",
        default=environ.get("MEDCARE_LAN_REPORTS_DIR", "").strip(),
        help="Directory containing report files (or set MEDCARE_LAN_REPORTS_DIR).",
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
    reports_dir = resolve_reports_dir(args.reports_dir)
    aliases = load_aliases(args.aliases_file, reports_dir=reports_dir)
    with create_server(reports_dir, bind=args.bind, port=args.port, aliases=aliases) as srv:
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
