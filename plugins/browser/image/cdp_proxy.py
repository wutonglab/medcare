#!/usr/bin/env python3
"""Isolated loopback-guarded CDP reverse proxy (:9223 -> 127.0.0.1:9222)
and connection-time SSRF egress guard proxy (127.0.0.1:9224).

Security boundaries:
  1. CDP Reverse Proxy (0.0.0.0:9223 -> 127.0.0.1:9222):
     - Strict `try/except` parsing on `Host` and `Origin` (malformed headers ALWAYS return HTTP 403)
     - Allows ONLY loopback `Host` (`127.0.0.1`, `localhost`, `[::1]`)
     - Inspects `getall("Origin", [])`: allows absent `Origin` (`len == 0`), rejects multiple `Origin`
       headers (`len > 1`), rejects empty `Origin: ""`, and requires exact canonical RFC 6454 serialization
       `http://<host>:<port>` matching the validated `Host`
     - Restricts routes to `/json` and `/devtools` (`GET` / `PUT` only)
  2. Connection-Time Egress Guard Proxy (127.0.0.1:9224):
     - Chrome ALWAYS launches with `--proxy-server=http://127.0.0.1:9224 --proxy-bypass-list=<-loopback>`
     - Resolves target DNS ONCE per outbound connection, validates EVERY resolved IP against SSRF policy,
       and dials (or upstream-HTTP-proxies to) the VALIDATED IP LITERAL directly—eliminating DNS rebinding
       across both direct and upstream `http://` proxy modes.
"""
from __future__ import annotations

import argparse, asyncio, contextlib, ipaddress, os, re, signal, socket, urllib.parse
from typing import Callable, Sequence

MAX_WS_MSG_BYTES = 64 * 1024 * 1024
MAX_PROXY_HDR_BYTES = 65536

LOOPBACK_HOST_HDR_RE = re.compile(
    r"^(127\.0\.0\.1|localhost|\[::1\])(?::([1-9][0-9]{0,4}))?$",
    re.IGNORECASE,
)

METADATA_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "169.254.169.254",
    "169.254.170.2",
    "100.100.100.200",
    "fd00:ec2::254",
})
METADATA_IPV4_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
)
METADATA_IPV6_NETS = (
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
FORBIDDEN_LOCAL_PORTS = frozenset({3389, 5900, 9222, 9223, 9224})


def parse_loopback_host_header(raw_host: str | None, *, default_port: int = 9223) -> tuple[str, str, int] | None:
    """Return `(public_netloc, canonical_host, port)` or `None` on any invalid/non-loopback header."""
    try:
        if raw_host is None:
            return None
        if any(ord(c) <= 32 or ord(c) == 127 for c in raw_host):
            return None
        h = raw_host.strip()
        m = LOOPBACK_HOST_HDR_RE.fullmatch(h)
        if not m:
            return None
        host_tok = m.group(1).lower()
        canon_host = "::1" if host_tok == "[::1]" else host_tok
        port = int(m.group(2)) if m.group(2) is not None else int(default_port)
        if not (1 <= port <= 65535):
            return None
        fmt_host = f"[{canon_host}]" if canon_host == "::1" else canon_host
        public_netloc = f"{fmt_host}:{port}" if m.group(2) is not None else fmt_host
        return public_netloc, canon_host, port
    except Exception:
        return None


def validate_incoming_host_header(raw_host: str | None, *, default_port: int = 9223) -> str | None:
    parsed = parse_loopback_host_header(raw_host, default_port=default_port)
    return parsed[0] if parsed is not None else None


def validate_incoming_origin_headers(
    origin_headers: Sequence[str] | None,
    *,
    expected_scheme: str = "http",
    expected_host: str = "127.0.0.1",
    expected_port: int = 9223,
) -> bool:
    """Allow absent Origin (`len == 0`); otherwise require a SINGLE header matching exact RFC 6454 serialization."""
    try:
        if origin_headers is None or len(origin_headers) == 0:
            return True
        if len(origin_headers) != 1:
            return False
        raw = origin_headers[0]
        if not isinstance(raw, str) or not raw:
            return False
        if raw != raw.strip() or any(ord(c) <= 32 or ord(c) == 127 for c in raw):
            return False
        if raw.lower() == "null":
            return False

        scheme_low = expected_scheme.strip().lower()
        default_scheme_port = 443 if scheme_low == "https" else 80
        clean_host = expected_host.strip().strip("[]").lower()
        fmt_host = f"[{clean_host}]" if ":" in clean_host else clean_host
        exp_port = int(expected_port)
        if not (1 <= exp_port <= 65535):
            return False
        expected_serialized = (
            f"{scheme_low}://{fmt_host}"
            if exp_port == default_scheme_port
            else f"{scheme_low}://{fmt_host}:{exp_port}"
        )

        sp = urllib.parse.urlsplit(raw)
        if sp.username is not None or sp.password is not None:
            return False
        if sp.path != "" or sp.query != "" or sp.fragment != "":
            return False
        if sp.scheme.lower() != scheme_low or (sp.hostname or "").lower() != clean_host:
            return False
        parsed_port = sp.port if sp.port is not None else default_scheme_port
        if int(parsed_port) != exp_port:
            return False
        return raw.lower() == expected_serialized
    except Exception:
        return False


def validate_incoming_origin_header(
    raw_origin: str | None,
    *,
    expected_scheme: str = "http",
    expected_host: str = "127.0.0.1",
    expected_port: int = 9223,
) -> bool:
    headers = [] if raw_origin is None else [raw_origin]
    return validate_incoming_origin_headers(
        headers,
        expected_scheme=expected_scheme,
        expected_host=expected_host,
        expected_port=expected_port,
    )


def _unwrap_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _parse_ip_any(raw_host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    clean = (raw_host or "").strip().strip("[]")
    if not clean:
        return None
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        pass
    if re.fullmatch(r"(?:0x[0-9a-fA-F]+|[0-9]+(?:\.[0-9]+){0,3})", clean):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(clean))
        except OSError:
            return None
    return None


def _is_unconditionally_forbidden_ip(ip_in: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_in)
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in ipaddress.ip_network("0.0.0.0/8") or any(ip in net for net in METADATA_IPV4_NETS)
    return any(ip in net for net in METADATA_IPV6_NETS)


def _is_forbidden_egress_ip(
    ip_in: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    port: int,
    allow_private_net: bool,
) -> bool:
    ip = _unwrap_ip(ip_in)
    if _is_unconditionally_forbidden_ip(ip):
        return True
    if ip.is_loopback and port in FORBIDDEN_LOCAL_PORTS:
        return True
    if not allow_private_net and not ip.is_global:
        return True
    return False


async def resolve_and_validate_egress_target(
    host: str,
    port: int,
    *,
    allow_private_net: bool = False,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> tuple[str, int]:
    """Resolve `host` ONCE, validate ALL candidate IPs, and return `(validated_ip, port)` to dial directly."""
    clean_host = (host or "").strip().strip("[]").lower().rstrip(".")
    if not clean_host or any(ord(c) <= 32 or ord(c) == 127 for c in clean_host):
        raise PermissionError("invalid empty or control-character target host")
    if not (1 <= int(port) <= 65535):
        raise PermissionError(f"invalid target port: {port}")
    if clean_host in METADATA_HOSTNAMES or clean_host.endswith(".internal"):
        raise PermissionError(f"egress guard blocked metadata/internal host: {clean_host}")
    if clean_host == "localhost" and (not allow_private_net or int(port) in FORBIDDEN_LOCAL_PORTS):
        raise PermissionError(f"egress guard blocked localhost:{port}")

    lit_ip = _parse_ip_any(clean_host)
    if lit_ip is not None:
        if _is_forbidden_egress_ip(lit_ip, port=int(port), allow_private_net=allow_private_net):
            raise PermissionError(f"egress guard blocked literal IP {clean_host}:{port}")
        return str(_unwrap_ip(lit_ip)), int(port)

    if resolver is not None:
        addrs = resolver(clean_host, int(port))
    else:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
        addrs = []
        for info in infos:
            addr = str(info[4][0])
            if addr not in addrs:
                addrs.append(addr)

    if not addrs:
        raise PermissionError(f"egress guard received empty DNS result for {clean_host}")

    validated: list[str] = []
    for addr_s in addrs:
        cand_ip = _parse_ip_any(addr_s)
        if cand_ip is None:
            raise PermissionError(f"egress guard rejected unparseable DNS IP for {clean_host}")
        if _is_forbidden_egress_ip(cand_ip, port=int(port), allow_private_net=allow_private_net):
            raise PermissionError(f"egress guard blocked resolved IP {addr_s} for {clean_host}:{port}")
        validated.append(str(_unwrap_ip(cand_ip)))

    return validated[0], int(port)


async def _resolve_validated_upstream_proxy(
    upstream_proxy: str,
    *,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> tuple[str, int]:
    sp = urllib.parse.urlsplit(upstream_proxy.strip())
    if sp.scheme != "http" or not sp.hostname or not sp.port or sp.username or sp.password:
        raise PermissionError("unsupported upstream proxy URL; only http://host:port without credentials is allowed")
    if (sp.path and sp.path != "/") or sp.query or sp.fragment:
        raise PermissionError("upstream proxy URL must not contain path, query, or fragment")
    u_host = sp.hostname.strip().strip("[]").lower().rstrip(".")
    u_port = int(sp.port)
    if not (1 <= u_port <= 65535):
        raise PermissionError("invalid upstream proxy port")
    if u_host in METADATA_HOSTNAMES or u_host.endswith(".internal"):
        raise PermissionError("upstream proxy metadata host forbidden")

    lit = _parse_ip_any(u_host)
    if lit is not None:
        u_ip = _unwrap_ip(lit)
        if _is_unconditionally_forbidden_ip(u_ip) or (u_ip.is_loopback and u_port in FORBIDDEN_LOCAL_PORTS):
            raise PermissionError("upstream proxy IP/port forbidden")
        return str(u_ip), u_port

    if resolver is not None:
        addrs = resolver(u_host, u_port)
    else:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(u_host, u_port, type=socket.SOCK_STREAM)
        addrs = [str(info[4][0]) for info in infos]
    if not addrs:
        raise PermissionError("upstream proxy hostname did not resolve")
    for addr_s in addrs:
        cand = _parse_ip_any(addr_s)
        if cand is None or _is_unconditionally_forbidden_ip(cand) or (_unwrap_ip(cand).is_loopback and u_port in FORBIDDEN_LOCAL_PORTS):
            raise PermissionError("upstream proxy resolved to forbidden IP/port")
    return str(_unwrap_ip(_parse_ip_any(addrs[0]))), u_port  # type: ignore[arg-type]


async def _pipe_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle_egress_client(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    *,
    allow_private_net: bool = False,
    upstream_proxy: str = "",
    resolver: Callable[[str, int], list[str]] | None = None,
) -> None:
    up_w: asyncio.StreamWriter | None = None
    try:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = await asyncio.wait_for(client_r.read(8192), timeout=15.0)
            if not chunk:
                return
            buf.extend(chunk)
            if len(buf) > MAX_PROXY_HDR_BYTES:
                client_w.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
                await client_w.drain()
                return

        hdr_raw, leftover = bytes(buf).split(b"\r\n\r\n", 1)
        lines = hdr_raw.decode("latin1").split("\r\n")
        if not lines:
            return
        parts = lines[0].split(" ")
        if len(parts) != 3:
            client_w.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            await client_w.drain()
            return
        method, target_uri, http_ver = parts[0].upper(), parts[1], parts[2]
        if not http_ver.startswith("HTTP/1."):
            client_w.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            await client_w.drain()
            return

        if method == "CONNECT":
            if ":" not in target_uri:
                client_w.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                await client_w.drain()
                return
            if target_uri.startswith("["):
                rb = target_uri.find("]")
                if rb < 0 or target_uri[rb + 1:rb + 2] != ":":
                    client_w.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    await client_w.drain()
                    return
                t_host, t_port_s = target_uri[1:rb], target_uri[rb + 2:]
            else:
                t_host, t_port_s = target_uri.rsplit(":", 1)
            try:
                t_port = int(t_port_s)
                dial_ip, dial_port = await resolve_and_validate_egress_target(
                    t_host, t_port, allow_private_net=allow_private_net, resolver=resolver
                )
            except (PermissionError, ValueError, OSError):
                client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await client_w.drain()
                return

            fmt_dial_authority = f"[{dial_ip}]:{dial_port}" if ":" in dial_ip else f"{dial_ip}:{dial_port}"
            if upstream_proxy:
                try:
                    up_ip, up_port = await _resolve_validated_upstream_proxy(upstream_proxy, resolver=resolver)
                except (PermissionError, ValueError, OSError):
                    client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await client_w.drain()
                    return
                up_r, up_w = await asyncio.wait_for(asyncio.open_connection(up_ip, up_port), timeout=15.0)
                # Forward ONLY the validated numeric IP literal so upstream proxy CANNOT re-resolve DNS!
                up_w.write(f"CONNECT {fmt_dial_authority} HTTP/1.1\r\nHost: {fmt_dial_authority}\r\n\r\n".encode("latin1"))
                await up_w.drain()
                up_resp = bytearray()
                while b"\r\n\r\n" not in up_resp:
                    c = await asyncio.wait_for(up_r.read(4096), timeout=15.0)
                    if not c:
                        raise ConnectionError("EOF from upstream proxy")
                    up_resp.extend(c)
                status_line = bytes(up_resp).split(b"\r\n", 1)[0]
                if b" 200 " not in status_line:
                    client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await client_w.drain()
                    return
            else:
                up_r, up_w = await asyncio.wait_for(asyncio.open_connection(dial_ip, dial_port), timeout=15.0)

            client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_w.drain()
            if leftover:
                up_w.write(leftover)
                await up_w.drain()
            await asyncio.gather(_pipe_stream(client_r, up_w), _pipe_stream(up_r, client_w))
            return

        sp = urllib.parse.urlsplit(target_uri)
        if sp.scheme.lower() != "http" or not sp.hostname or sp.username or sp.password:
            client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await client_w.drain()
            return
        t_host = sp.hostname
        t_port = sp.port or 80
        try:
            dial_ip, dial_port = await resolve_and_validate_egress_target(
                t_host, t_port, allow_private_net=allow_private_net, resolver=resolver
            )
        except (PermissionError, ValueError, OSError):
            client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await client_w.drain()
            return

        filtered_hdrs: list[str] = []
        has_host = False
        for ln in lines[1:]:
            low = ln.lower()
            if low.startswith(("proxy-connection:", "proxy-authorization:", "connection:")):
                continue
            if low.startswith("host:"):
                has_host = True
            filtered_hdrs.append(ln)
        if not has_host:
            fmt_h = f"[{t_host}]" if ":" in t_host else t_host
            filtered_hdrs.insert(0, f"Host: {fmt_h}:{t_port}" if t_port != 80 else f"Host: {fmt_h}")
        filtered_hdrs.append("Connection: close")

        rel_path = sp.path or "/"
        if sp.query:
            rel_path = f"{rel_path}?{sp.query}"

        if upstream_proxy:
            try:
                up_ip, up_port = await _resolve_validated_upstream_proxy(upstream_proxy, resolver=resolver)
            except (PermissionError, ValueError, OSError):
                client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await client_w.drain()
                return
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(up_ip, up_port), timeout=15.0)
            fmt_dial_h = f"[{dial_ip}]" if ":" in dial_ip else dial_ip
            # Rewrite absolute request-URI authority to the validated IP literal while preserving original Host header!
            out_req_line = f"{method} http://{fmt_dial_h}:{dial_port}{rel_path} HTTP/1.1"
        else:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(dial_ip, dial_port), timeout=15.0)
            out_req_line = f"{method} {rel_path} HTTP/1.1"

        wire_hdr = (out_req_line + "\r\n" + "\r\n".join(filtered_hdrs) + "\r\n\r\n").encode("latin1")
        up_w.write(wire_hdr + leftover)
        await up_w.drain()
        await asyncio.gather(_pipe_stream(client_r, up_w), _pipe_stream(up_r, client_w))
    except (asyncio.TimeoutError, OSError):
        with contextlib.suppress(Exception):
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await client_w.drain()
    finally:
        if up_w is not None:
            with contextlib.suppress(Exception):
                up_w.close()
        with contextlib.suppress(Exception):
            client_w.close()


async def start_egress_guard_server(
    listen_host: str = "127.0.0.1",
    listen_port: int = 9224,
    *,
    allow_private_net: bool = False,
    upstream_proxy: str = "",
    resolver: Callable[[str, int], list[str]] | None = None,
) -> asyncio.AbstractServer:
    return await asyncio.start_server(
        lambda r, w: _handle_egress_client(
            r, w, allow_private_net=allow_private_net, upstream_proxy=upstream_proxy, resolver=resolver
        ),
        host=listen_host,
        port=listen_port,
    )


def _rewrite_json_text(body: str, target_netloc: str, public_host: str) -> str:
    return (
        body.replace(f"ws://{target_netloc}", f"ws://{public_host}")
        .replace(f"http://{target_netloc}", f"http://{public_host}")
        .replace(f"ws={target_netloc}", f"ws={public_host}")
    )


def create_app(target_host: str, target_port: int, listen_port: int):
    from aiohttp import ClientSession, WSMsgType, web

    target_netloc = f"{target_host}:{target_port}"
    app = web.Application()

    async def _on_startup(a: web.Application) -> None:
        a["client"] = ClientSession()

    async def _on_cleanup(a: web.Application) -> None:
        await a["client"].close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    async def _proxy_ws(req: web.Request, session: ClientSession) -> web.WebSocketResponse:
        ws_server = web.WebSocketResponse(max_msg_size=MAX_WS_MSG_BYTES, autoping=True)
        await ws_server.prepare(req)
        upstream_url = f"http://{target_netloc}{req.rel_url}"
        async with session.ws_connect(
            upstream_url,
            headers={"Host": target_netloc},
            max_msg_size=MAX_WS_MSG_BYTES,
            autoping=True,
        ) as ws_client:
            async def _c2s() -> None:
                async for msg in ws_server:
                    if msg.type == WSMsgType.TEXT:
                        await ws_client.send_str(msg.data)
                    elif msg.type == WSMsgType.BINARY:
                        await ws_client.send_bytes(msg.data)
                    elif msg.type == WSMsgType.CLOSE:
                        await ws_client.close()
                        break

            async def _s2c() -> None:
                async for msg in ws_client:
                    if msg.type == WSMsgType.TEXT:
                        await ws_server.send_str(msg.data)
                    elif msg.type == WSMsgType.BINARY:
                        await ws_server.send_bytes(msg.data)
                    elif msg.type == WSMsgType.CLOSE:
                        await ws_server.close()
                        break

            tasks = [asyncio.create_task(_c2s()), asyncio.create_task(_s2c())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if not ws_server.closed:
                    await ws_server.close()
        return ws_server

    async def _handle(req: web.Request) -> web.StreamResponse:
        host_vals = req.headers.getall("Host", [])
        if len(host_vals) != 1:
            return web.Response(status=403, text="Forbidden: missing or duplicate Host header\n")
        parsed_host = parse_loopback_host_header(host_vals[0], default_port=listen_port)
        if parsed_host is None:
            return web.Response(status=403, text="Forbidden: invalid or non-loopback Host header\n")
        public_host, canon_host, eff_port = parsed_host

        if not validate_incoming_origin_headers(
            req.headers.getall("Origin", []),
            expected_scheme="http",
            expected_host=canon_host,
            expected_port=eff_port,
        ):
            return web.Response(status=403, text="Forbidden: mismatched or malformed Origin header\n")

        path = req.path or "/"
        is_ws = req.headers.get("Upgrade", "").lower() == "websocket"
        if is_ws:
            if not path.startswith("/devtools/"):
                return web.Response(status=403, text="Forbidden WebSocket path\n")
            session: ClientSession = req.app["client"]
            return await _proxy_ws(req, session)

        if req.method not in ("GET", "PUT"):
            return web.Response(status=405, text="Method Not Allowed\n")
        if not (path == "/json" or path.startswith("/json/") or path.startswith("/devtools/")):
            return web.Response(status=403, text="Forbidden CDP HTTP path\n")

        session = req.app["client"]
        upstream_url = f"http://{target_netloc}{req.rel_url}"
        async with session.request(
            req.method,
            upstream_url,
            headers={"Host": target_netloc},
            allow_redirects=False,
        ) as resp:
            raw = await resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if path == "/json" or path.startswith("/json/") or "json" in ctype.lower():
                txt = _rewrite_json_text(raw.decode("utf-8", errors="replace"), target_netloc, public_host)
                return web.Response(status=resp.status, text=txt, content_type="application/json")
            return web.Response(status=resp.status, body=raw, headers={"Content-Type": ctype} if ctype else None)

    app.router.add_route("*", "/{tail:.*}", _handle)
    return app


def main() -> None:
    from aiohttp import web

    ap = argparse.ArgumentParser(description="MedCare loopback CDP proxy & SSRF egress guard")
    ap.add_argument("--listen-host", default="0.0.0.0")
    ap.add_argument("--listen-port", type=int, default=9223)
    ap.add_argument("--target-host", default="127.0.0.1")
    ap.add_argument("--target-port", type=int, default=9222)
    ap.add_argument("--egress-host", default="127.0.0.1")
    ap.add_argument("--egress-port", type=int, default=9224)
    ap.add_argument("--upstream-proxy", default="")
    ap.add_argument(
        "--allow-private-net",
        action="store_true",
        default=os.environ.get("MEDCARE_ALLOW_PRIVATE_NET", "0") == "1",
    )
    args = ap.parse_args()

    app = create_app(args.target_host, args.target_port, args.listen_port)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    runner = web.AppRunner(app, access_log=None)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, args.listen_host, args.listen_port)
    loop.run_until_complete(site.start())
    egress_srv = loop.run_until_complete(
        start_egress_guard_server(
            args.egress_host,
            args.egress_port,
            allow_private_net=args.allow_private_net,
            upstream_proxy=args.upstream_proxy,
        )
    )

    stop_ev = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_ev.set)
    try:
        loop.run_until_complete(stop_ev.wait())
    finally:
        egress_srv.close()
        loop.run_until_complete(egress_srv.wait_closed())
        loop.run_until_complete(runner.cleanup())
        loop.close()


if __name__ == "__main__":
    main()
