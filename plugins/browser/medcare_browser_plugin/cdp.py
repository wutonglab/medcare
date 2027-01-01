"""Pure Python 3.11+ stdlib Chrome DevTools Protocol (CDP) client with strict SSRF & Zero-PHI guards.

Security invariants:
  - Control-plane HTTP (`http.client`) NEVER follows 3xx redirects and pins `webSocketDebuggerUrl`
    strictly to the original control-plane `(scheme, host, port)`
  - Pre-request & pre-redirect DNS/IP SSRF enforcement + `Network.setBypassServiceWorker(bypass=True)`
    blocks non-global (loopback, RFC1918, CGNAT, link-local, cloud metadata) and CDP control ports
  - Non-destructive WebSocket frame parser honors full caller deadlines across `socket.timeout` slices
  - `cdp_capture` omits raw `page_url`, restricts HTTP methods to a fixed vocabulary, masks undeclared
    `origin` / `page_origin` as `"<origin>"` unless explicitly declared in `allow_hosts`, and enforces
    a strict declarative segment/key allowlist (undeclared segments -> `{param}`, keys -> `<field>`)
"""
from __future__ import annotations

import base64, collections, contextlib, hashlib, http.client, ipaddress, json, os, re, secrets, socket, ssl, struct, time, urllib.parse
from typing import Any, Callable, Sequence

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME_BYTES = 32 * 1024 * 1024
MAX_CDP_HTTP_BYTES = 4 * 1024 * 1024

ALLOWED_HTTP_METHODS = frozenset({
    "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS",
})

INTERACTIVE_AX_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "switch", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "option",
    "slider", "spinbutton", "treeitem",
})
SENSITIVE_NAME_RE = re.compile(
    r"(?:pass(?:word|wd|code)?|pwd|secret|token|otp|sms|auth|cookie|jwt|验证码|密码|口令|动态码)",
    re.IGNORECASE,
)

SAFE_CONTENT_TYPES = frozenset({
    "application/json",
    "application/problem+json",
    "application/dicom",
    "application/dicom+json",
    "application/fhir+json",
    "application/pdf",
    "application/zip",
    "application/octet-stream",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "multipart/related",
    "text/plain",
    "text/html",
    "application/xml",
    "text/xml",
    "image/png",
    "image/jpeg",
})

BUILTIN_STATIC_PATH_SEGMENTS = frozenset({
    "api", "v1", "v2", "v3", "v4", "graphql", "rest", "rpc", "ajax", "gateway",
    "web", "open", "portal", "studies", "study", "series", "instances", "dicom",
    "wado", "qido", "fhir", "reports", "report", "labs", "exams", "list",
    "detail", "search", "status", "config", "health", "index", "auth", "login",
    "query", "fetch", "get", "export", "download", "summary", "metadata",
})

BUILTIN_STATIC_KEYS = frozenset({
    "code", "msg", "message", "status", "ok", "success", "data", "result",
    "items", "list", "records", "rows", "total", "count", "page",
    "page_size", "pageSize", "limit", "offset", "cursor", "has_more",
    "hasMore", "next", "type", "state", "created_at", "updated_at",
    "error", "errors", "meta", "pagination", "modality",
})

DECLARED_SEGMENT_RE = re.compile(r"^(?:v[0-9]{1,2}|[a-z][a-z_-]{0,31})$")
DECLARED_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,47}$")
DIGITS_ONLY_RE = re.compile(r"^[0-9]+$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{8,}$")
LONG_DIGIT_RUN_RE = re.compile(r"[0-9]{4,}")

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
CDP_INTERNAL_PORTS = frozenset({9222, 9223, 9224})


def _unwrap_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    ip = _parse_ip_any_form(h)
    return bool(ip is not None and _unwrap_ip(ip).is_loopback)


def _parse_ip_any_form(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    clean = (host or "").strip().strip("[]")
    if not clean:
        return None
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        pass
    if re.fullmatch(r"(?:0x[0-9a-fA-F]+|[0-9]+(?:\.[0-9]+){0,3})", clean):
        try:
            packed = socket.inet_aton(clean)
            return ipaddress.IPv4Address(packed)
        except OSError:
            return None
    return None


def _is_unconditionally_forbidden_ip(ip_in: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_in)
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in ipaddress.ip_network("0.0.0.0/8") or any(ip in net for net in METADATA_IPV4_NETS):
            return True
        return False
    return any(ip in net for net in METADATA_IPV6_NETS)


def _is_non_public_ip(ip_in: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_in)
    if _is_unconditionally_forbidden_ip(ip):
        return True
    return not ip.is_global


def _resolve_host_ips(host: str, port: int) -> list[str]:
    """Resolve hostname via OS resolver; raise OSError/gaierror on failure."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addrs: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr not in addrs:
            addrs.append(addr)
    return addrs


def _normalize_host_list(hosts: Sequence[str] | None) -> list[str]:
    if not hosts:
        return []
    out: list[str] = []
    for raw in hosts:
        for item in str(raw).split(","):
            h = item.strip().lower().strip(".")
            if not h:
                continue
            if "://" in h or "/" in h or "@" in h or " " in h:
                raise ValueError(f"invalid host pattern: {item!r}")
            if h not in out:
                out.append(h)
    return out


def _host_matches_rule(host: str, pattern: str) -> bool:
    h = host.lower().strip(".")
    p = pattern.lower().strip(".")
    if p.startswith("*."):
        base = p[2:]
        return h == base or h.endswith("." + base)
    return h == p or h.endswith("." + p)


def validate_cdp_endpoint(cdp_url: str, *, allow_nonloopback_cdp: bool = False) -> tuple[str, str, int]:
    raw = (cdp_url or "").strip()
    if not raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid empty or control-character cdp_url")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"cdp_url must use http:// or https:// (got {parsed.scheme!r})")
    if parsed.username or parsed.password:
        raise ValueError("cdp_url must not contain embedded credentials")
    if parsed.query or parsed.fragment or (parsed.path and parsed.path != "/"):
        raise ValueError("cdp_url must not contain path, query parameters, or fragments")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("cdp_url missing hostname")
    if host in METADATA_HOSTNAMES:
        raise PermissionError(f"SSRF guard blocked metadata host in cdp_url: {host}")
    ip = _parse_ip_any_form(host)
    if ip is not None:
        if _is_unconditionally_forbidden_ip(ip):
            raise PermissionError(f"SSRF guard blocked forbidden IP in cdp_url: {host}")
        if not allow_nonloopback_cdp and not _unwrap_ip(ip).is_loopback:
            raise PermissionError(f"non-loopback cdp_url host {host!r} refused by default")
    elif not allow_nonloopback_cdp and host != "localhost":
        raise PermissionError(f"non-loopback cdp_url host {host!r} refused by default")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid CDP port: {port}")
    fmt_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    base = f"{parsed.scheme}://{fmt_host}:{port}"
    return base, host, port


def verify_ws_bound_to_cdp(ws_url: str, *, cdp_scheme: str, cdp_host: str, cdp_port: int) -> str:
    raw = (ws_url or "").strip()
    sp = urllib.parse.urlsplit(raw)
    expected_ws_scheme = "wss" if cdp_scheme == "https" else "ws"
    if sp.scheme != expected_ws_scheme:
        raise PermissionError(
            f"CDP webSocketDebuggerUrl scheme mismatch: got {sp.scheme!r}, expected {expected_ws_scheme!r}"
        )
    if sp.username or sp.password:
        raise PermissionError("CDP webSocketDebuggerUrl must not embed credentials")
    ws_host = (sp.hostname or "").strip().lower().rstrip(".")
    ws_port = sp.port or (443 if sp.scheme == "wss" else 80)
    if ws_host != cdp_host.lower().rstrip(".") or ws_port != cdp_port:
        raise PermissionError(
            f"CDP webSocketDebuggerUrl endpoint ({ws_host}:{ws_port}) does not match control plane ({cdp_host}:{cdp_port})"
        )
    if not sp.path or not sp.path.startswith("/devtools/"):
        raise PermissionError(f"CDP webSocketDebuggerUrl path rejected: {sp.path!r}")
    fmt_host = f"[{cdp_host}]" if ":" in cdp_host and not cdp_host.startswith("[") else cdp_host
    path_qs = sp.path + (f"?{sp.query}" if sp.query else "")
    return f"{expected_ws_scheme}://{fmt_host}:{cdp_port}{path_qs}"


def canonical_origin(url_or_split: str | urllib.parse.SplitResult) -> str:
    sp = urllib.parse.urlsplit(url_or_split) if isinstance(url_or_split, str) else url_or_split
    scheme = sp.scheme.lower()
    host = (sp.hostname or "").strip().lower().rstrip(".")
    default_port = 443 if scheme == "https" else 80
    port = sp.port or default_port
    fmt_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{scheme}://{fmt_host}" if port == default_port else f"{scheme}://{fmt_host}:{port}"


def _mask_origin_unless_declared(raw_url_or_origin: str, allow_hosts: Sequence[str] | None) -> str:
    """Emit canonical origin ONLY when its exact hostname is explicitly declared in `allow_hosts`; else `<origin>`."""
    if not raw_url_or_origin or not raw_url_or_origin.startswith(("http://", "https://")):
        return ""
    sp = urllib.parse.urlsplit(raw_url_or_origin)
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    exact_declared = {h for h in _normalize_host_list(allow_hosts) if not h.startswith("*.")}
    if host in exact_declared:
        return canonical_origin(sp)
    return "<origin>"


def _normalize_safe_method(raw_method: Any) -> str:
    m = str(raw_method or "").strip().upper()
    return m if m in ALLOWED_HTTP_METHODS else "OTHER"


def validate_navigation_url(
    url: str,
    *,
    cdp_url: str | None = None,
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    same_origin: str | None = None,
    resolve_dns: bool = True,
    allow_private_network: bool = False,
) -> urllib.parse.SplitResult:
    raw = (url or "").strip()
    if not raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("URL must be a non-empty printable string")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise PermissionError(f"SSRF guard blocked non-HTTP(S) URL scheme: {scheme or '<empty>'}")
    if parsed.username or parsed.password:
        raise ValueError("URL must not embed credentials")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL missing hostname")
    if host in METADATA_HOSTNAMES or host.endswith(".internal"):
        raise PermissionError(f"SSRF guard blocked cloud metadata / internal hostname: {host}")

    eff_port = parsed.port or (443 if scheme == "https" else 80)
    if same_origin:
        if canonical_origin(parsed) != canonical_origin(same_origin):
            raise PermissionError(
                f"cross-origin navigation/redirect blocked: {canonical_origin(parsed)} != {canonical_origin(same_origin)}"
            )

    forbidden_loopback_ports = set(CDP_INTERNAL_PORTS)
    cdp_host = None
    cdp_port = None
    if cdp_url:
        _, cdp_host, cdp_port = validate_cdp_endpoint(cdp_url, allow_nonloopback_cdp=True)
        forbidden_loopback_ports.add(cdp_port)

    if _is_loopback_host(host) and eff_port in forbidden_loopback_ports:
        raise PermissionError(f"SSRF guard blocked navigation to CDP control port {host}:{eff_port}")
    if cdp_host and cdp_port and host == cdp_host.lower() and eff_port == cdp_port:
        raise PermissionError(f"SSRF guard blocked navigation to active CDP endpoint {host}:{eff_port}")

    denies = _normalize_host_list(deny_hosts)
    for d_pat in denies:
        if _host_matches_rule(host, d_pat):
            raise PermissionError(f"navigation host {host!r} blocked by deny_hosts rule {d_pat!r}")

    allows = _normalize_host_list(allow_hosts)
    if allows and not any(_host_matches_rule(host, a_pat) for a_pat in allows):
        raise PermissionError(f"navigation host {host!r} not in allow_hosts {allows}")

    ip = _parse_ip_any_form(host)
    if ip is not None:
        if _is_unconditionally_forbidden_ip(ip):
            raise PermissionError(f"SSRF guard blocked metadata / link-local IP: {host}")
        if not allow_private_network and _is_non_public_ip(ip):
            raise PermissionError(f"SSRF guard blocked loopback / private IP target: {host}")
    elif resolve_dns:
        try:
            resolved_addrs = _resolve_host_ips(host, eff_port)
        except OSError as exc:
            raise PermissionError(f"SSRF guard could not resolve target host {host!r}: {exc}") from exc
        if not resolved_addrs:
            raise PermissionError(f"SSRF guard received empty DNS answer for {host!r}")
        for addr_s in resolved_addrs:
            res_ip = _parse_ip_any_form(addr_s)
            if res_ip is None:
                raise PermissionError(f"SSRF guard rejected unparseable resolved IP for {host!r}")
            if _is_unconditionally_forbidden_ip(res_ip):
                raise PermissionError(f"SSRF guard blocked DNS resolution to metadata / link-local IP for {host!r}")
            if _unwrap_ip(res_ip).is_loopback and eff_port in forbidden_loopback_ports:
                raise PermissionError(f"SSRF guard blocked DNS rebinding to CDP control port {eff_port} for {host!r}")
            if not allow_private_network and _is_non_public_ip(res_ip):
                raise PermissionError(f"SSRF guard blocked DNS resolution to non-public IP for {host!r}")

    return parsed


def cdp_http_json(
    cdp_url: str,
    path: str,
    *,
    method: str = "GET",
    timeout: float = 5.0,
    allow_nonloopback_cdp: bool = False,
) -> dict | list | str:
    """Perform a zero-redirect HTTP request directly against the validated CDP control plane."""
    base, host, port = validate_cdp_endpoint(cdp_url, allow_nonloopback_cdp=allow_nonloopback_cdp)
    scheme = "https" if base.startswith("https://") else "http"
    req_path = path if path.startswith("/") else "/" + path
    fmt_host = f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"

    if scheme == "https":
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

    try:
        conn.request(method, req_path, headers={"Host": fmt_host, "Connection": "close"})
        resp = conn.getresponse()
        status = int(resp.status)
        body = resp.read(MAX_CDP_HTTP_BYTES + 1)
        if len(body) > MAX_CDP_HTTP_BYTES:
            raise ValueError("CDP control-plane HTTP response exceeded size cap")
    finally:
        conn.close()

    if 300 <= status < 400:
        raise PermissionError(f"CDP control-plane HTTP redirect forbidden ({method} {req_path} -> HTTP {status})")
    if status != 200:
        raise RuntimeError(f"CDP control-plane HTTP {method} {req_path} failed with HTTP {status}")

    raw_txt = body.decode("utf-8", errors="replace").strip()
    if raw_txt.startswith(("{", "[")):
        return json.loads(raw_txt)
    return raw_txt


_RECV_TIMEOUT_SENTINEL = object()


class CdpWebSocket:
    """Minimal RFC 6455 client preserving partial frame state across socket timeout slices."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0):
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"unsupported WebSocket scheme: {parsed.scheme!r}")
        host = (parsed.hostname or "").strip()
        if not host:
            raise ValueError("WebSocket URL missing host")
        if host.lower() in METADATA_HOSTNAMES:
            raise PermissionError(f"SSRF guard blocked WebSocket metadata host: {host}")
        ip = _parse_ip_any_form(host)
        if ip is not None and _is_unconditionally_forbidden_ip(ip):
            raise PermissionError(f"SSRF guard blocked WebSocket forbidden IP: {host}")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path_qs = parsed.path or "/"
        if parsed.query:
            path_qs = f"{path_qs}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        try:
            if parsed.scheme == "wss":
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
            else:
                sock = raw_sock
            self._sock = sock
            self._timeout = timeout
            self._next_id = 1
            self._ignored_ids: set[int] = set()
            self._events: collections.deque[dict] = collections.deque(maxlen=4096)
            self._event_hooks: list[Callable[[dict], None]] = []
            self._rx_buf = bytearray()
            self._frag_opcode: int | None = None
            self._frag_chunks: list[bytes] = []
            self._frag_len = 0
            self._closed = False
            self._handshake(host, port, path_qs)
        except BaseException:
            raw_sock.close()
            raise

    def _handshake(self, host: str, port: int, path_qs: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        fmt_host = f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"
        req = (
            f"GET {path_qs} HTTP/1.1\r\n"
            f"Host: {fmt_host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during CDP WebSocket handshake")
            buf.extend(chunk)
            if len(buf) > 65536:
                raise ValueError("oversized CDP WebSocket handshake header")
        hdr_bytes, rest = bytes(buf).split(b"\r\n\r\n", 1)
        self._rx_buf.extend(rest)
        lines = hdr_bytes.decode("latin1").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"CDP WebSocket upgrade rejected: {lines[0] if lines else '<empty>'}")
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if hdrs.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch")

    def add_event_hook(self, fn: Callable[[dict], None]) -> None:
        self._event_hooks.append(fn)

    def remove_event_hook(self, fn: Callable[[dict], None]) -> None:
        with contextlib.suppress(ValueError):
            self._event_hooks.remove(fn)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise ConnectionError("CDP WebSocket already closed")
        mask_key = os.urandom(4)
        plen = len(payload)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if plen < 126:
            hdr.append(0x80 | plen)
        elif plen < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", plen))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", plen))
        hdr.extend(mask_key)
        masked = bytearray(payload)
        for i in range(plen):
            masked[i] ^= mask_key[i & 3]
        self._sock.sendall(hdr + masked)

    def _try_pop_frame_from_buf(self) -> tuple[bool, int, bytes] | None:
        """Non-destructively parse one complete RFC 6455 frame from `self._rx_buf`."""
        blen = len(self._rx_buf)
        if blen < 2:
            return None
        b0 = self._rx_buf[0]
        b1 = self._rx_buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        plen7 = b1 & 0x7F
        pos = 2
        if plen7 == 126:
            if blen < 4:
                return None
            plen = struct.unpack_from("!H", self._rx_buf, 2)[0]
            pos = 4
        elif plen7 == 127:
            if blen < 10:
                return None
            plen = struct.unpack_from("!Q", self._rx_buf, 2)[0]
            pos = 10
        else:
            plen = plen7

        if plen > MAX_WS_FRAME_BYTES or (self._frag_len + plen) > MAX_WS_FRAME_BYTES:
            raise ValueError("CDP WebSocket message exceeded size limit")

        mask_len = 4 if masked else 0
        total_frame_bytes = pos + mask_len + plen
        if blen < total_frame_bytes:
            return None

        mask_key = bytes(self._rx_buf[pos:pos + 4]) if masked else b""
        payload_start = pos + mask_len
        data = bytearray(self._rx_buf[payload_start:total_frame_bytes])
        del self._rx_buf[:total_frame_bytes]
        if masked:
            for i in range(plen):
                data[i] ^= mask_key[i & 3]
        return fin, opcode, bytes(data)

    def _recv_message_until(self, deadline: float, *, raise_on_timeout: bool) -> str | None | object:
        while True:
            frame = self._try_pop_frame_from_buf()
            if frame is not None:
                fin, opcode, data = frame
                if opcode == 0x8:
                    self._closed = True
                    return None
                if opcode == 0x9:
                    self._send_frame(0xA, data)
                    continue
                if opcode == 0xA:
                    continue
                if opcode in (0x1, 0x2):
                    self._frag_opcode = opcode
                    self._frag_chunks = [data]
                    self._frag_len = len(data)
                elif opcode == 0x0 and self._frag_opcode is not None:
                    self._frag_chunks.append(data)
                    self._frag_len += len(data)
                else:
                    continue
                if fin:
                    joined = b"".join(self._frag_chunks)
                    self._frag_opcode = None
                    self._frag_chunks = []
                    self._frag_len = 0
                    return joined.decode("utf-8", errors="replace")
                continue

            rem = deadline - time.monotonic()
            if rem <= 0:
                if raise_on_timeout:
                    raise TimeoutError("CDP WebSocket receive timed out")
                return _RECV_TIMEOUT_SENTINEL

            self._sock.settimeout(max(0.02, min(rem, 1.0)))
            try:
                chunk = self._sock.recv(65536)
            except (TimeoutError, socket.timeout):
                continue
            if not chunk:
                raise ConnectionError("unexpected EOF on CDP WebSocket")
            self._rx_buf.extend(chunk)

    def send_nowait(self, method: str, params: dict | None = None, *, session_id: str | None = None) -> int:
        req_id = self._next_id
        self._next_id += 1
        self._ignored_ids.add(req_id)
        msg: dict = {"id": req_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send_frame(0x1, json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        return req_id

    def call(
        self,
        method: str,
        params: dict | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict:
        req_id = self._next_id
        self._next_id += 1
        msg: dict = {"id": req_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send_frame(0x1, json.dumps(msg, ensure_ascii=False).encode("utf-8"))

        eff_timeout = float(timeout if timeout is not None else self._timeout)
        deadline = time.monotonic() + max(0.05, eff_timeout)
        prev_timeout = self._sock.gettimeout()
        try:
            while True:
                try:
                    raw = self._recv_message_until(deadline, raise_on_timeout=True)
                except TimeoutError as exc:
                    raise TimeoutError(f"CDP call {method} timed out after {eff_timeout:.1f}s") from exc
                if raw is None:
                    raise ConnectionError(f"CDP WebSocket closed while awaiting {method}")
                obj = json.loads(str(raw))
                if not isinstance(obj, dict):
                    continue
                if "id" in obj:
                    cid = obj["id"]
                    if cid in self._ignored_ids:
                        self._ignored_ids.discard(cid)
                        continue
                    if cid == req_id:
                        if "error" in obj:
                            err = obj["error"]
                            raise RuntimeError(f"CDP {method} error: {err.get('message', err) if isinstance(err, dict) else err}")
                        res = obj.get("result")
                        return res if isinstance(res, dict) else {}
                elif "method" in obj:
                    self._events.append(obj)
                    for hook in list(self._event_hooks):
                        hook(obj)
        finally:
            self._sock.settimeout(prev_timeout)

    def pump_events(self, duration: float) -> list[dict]:
        collected: list[dict] = []
        while self._events:
            collected.append(self._events.popleft())
        deadline = time.monotonic() + max(0.0, duration)
        prev_timeout = self._sock.gettimeout()
        try:
            while True:
                raw = self._recv_message_until(deadline, raise_on_timeout=False)
                if raw is _RECV_TIMEOUT_SENTINEL or raw is None:
                    break
                obj = json.loads(str(raw))
                if not isinstance(obj, dict):
                    continue
                if "id" in obj and obj["id"] in self._ignored_ids:
                    self._ignored_ids.discard(obj["id"])
                    continue
                if "method" in obj:
                    collected.append(obj)
                    for hook in list(self._event_hooks):
                        hook(obj)
        finally:
            self._sock.settimeout(prev_timeout)
        return collected

    def close(self) -> None:
        if not self._closed:
            try:
                self._send_frame(0x8, b"")
            except OSError:
                pass
            self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> CdpWebSocket:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _open_new_blank_tab(cdp_url: str, *, timeout: float = 5.0) -> dict:
    base, cdp_host, cdp_port = validate_cdp_endpoint(cdp_url)
    cdp_scheme = "https" if base.startswith("https://") else "http"
    marker = f"about:blank?medcare_iso={secrets.token_hex(6)}"
    path = f"/json/new?{urllib.parse.quote(marker, safe=':/?=')}"
    try:
        res = cdp_http_json(base, path, method="PUT", timeout=timeout)
    except RuntimeError as exc:
        if "HTTP 405" in str(exc) or "HTTP 400" in str(exc):
            res = cdp_http_json(base, path, method="GET", timeout=timeout)
        else:
            raise
    if not isinstance(res, dict) or not res.get("id") or not res.get("webSocketDebuggerUrl"):
        raise RuntimeError("CDP /json/new did not return a valid page target with webSocketDebuggerUrl")
    pinned_ws = verify_ws_bound_to_cdp(
        str(res["webSocketDebuggerUrl"]), cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port
    )
    return dict(res, webSocketDebuggerUrl=pinned_ws)


def _close_tab_confirmed(cdp_url: str, target_id: str, *, ws: CdpWebSocket | None = None, timeout: float = 5.0) -> bool:
    for attempt in range(3):
        try:
            cdp_http_json(cdp_url, f"/json/close/{urllib.parse.quote(target_id, safe='')}", method="GET", timeout=timeout)
        except Exception:
            if ws is not None and attempt == 0:
                with contextlib.suppress(Exception):
                    ws.call("Target.closeTarget", {"targetId": target_id}, timeout=2.0)
        try:
            tabs = cdp_http_json(cdp_url, "/json/list", method="GET", timeout=timeout)
            if isinstance(tabs, list) and not any(isinstance(t, dict) and t.get("id") == target_id for t in tabs):
                return True
        except Exception:
            pass
        time.sleep(0.05)
    return False


def _install_request_guard(
    ws: CdpWebSocket,
    *,
    cdp_url: str,
    allow_hosts: Sequence[str] | None,
    deny_hosts: Sequence[str] | None,
    blocked_urls_out: list[str],
    same_origin: str | None = None,
    allow_private_network: bool = False,
    on_paused_allowed: Callable[[dict], list[dict[str, str]] | None] | None = None,
) -> Callable[[dict], None]:
    ws.call("Network.enable")
    ws.call("Network.setBypassServiceWorker", {"bypass": True})
    ws.call(
        "Network.setBlockedURLs",
        {
            "urls": [
                "http://169.254.169.254/*",
                "https://169.254.169.254/*",
                "http://metadata.google.internal/*",
                "https://metadata.google.internal/*",
                "file://*",
            ]
        },
    )
    ws.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
    with contextlib.suppress(Exception):
        ws.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True})

    def _on_guard_evt(evt: dict) -> None:
        m = evt.get("method")
        params = evt.get("params") or {}
        evt_sid = evt.get("sessionId")

        if m == "Target.attachedToTarget":
            child_sid = str(params.get("sessionId") or "")
            if child_sid:
                ws.send_nowait("Network.enable", {}, session_id=child_sid)
                ws.send_nowait("Network.setBypassServiceWorker", {"bypass": True}, session_id=child_sid)
                ws.send_nowait("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}, session_id=child_sid)
                if params.get("waitingForDebugger"):
                    ws.send_nowait("Runtime.runIfWaitingForDebugger", {}, session_id=child_sid)
            return

        if m != "Fetch.requestPaused":
            return
        req_id = params.get("requestId")
        req_url = str((params.get("request") or {}).get("url") or "")
        if not req_id:
            return
        if req_url == "" or req_url.startswith("about:blank"):
            ws.send_nowait("Fetch.continueRequest", {"requestId": req_id}, session_id=evt_sid)
            return
        try:
            validate_navigation_url(
                req_url,
                cdp_url=cdp_url,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                same_origin=same_origin,
                resolve_dns=True,
                allow_private_network=allow_private_network,
            )
        except (PermissionError, ValueError):
            blocked_urls_out.append(req_url)
            ws.send_nowait("Fetch.failRequest", {"requestId": req_id, "errorReason": "BlockedByClient"}, session_id=evt_sid)
        else:
            cont_params: dict[str, Any] = {"requestId": req_id}
            if on_paused_allowed is not None:
                override_hdrs = on_paused_allowed(params)
                if override_hdrs is not None:
                    cont_params["headers"] = override_hdrs
            ws.send_nowait("Fetch.continueRequest", cont_params, session_id=evt_sid)

    ws.add_event_hook(_on_guard_evt)
    return _on_guard_evt


def _navigate_and_verify_final_url(
    ws: CdpWebSocket,
    url: str,
    *,
    cdp_url: str,
    allow_hosts: Sequence[str] | None,
    deny_hosts: Sequence[str] | None,
    same_origin: str | None = None,
    allow_private_network: bool = False,
    timeout: float,
) -> str:
    ws.call("Page.enable")
    nav_res = ws.call("Page.navigate", {"url": url}, timeout=timeout)
    if nav_res.get("errorText"):
        if str(nav_res["errorText"]) == "net::ERR_BLOCKED_BY_CLIENT":
            raise PermissionError(f"SSRF / host policy blocked navigation or redirect for {url}")
        raise RuntimeError(f"CDP navigation failed ({url}): {nav_res['errorText']}")
    deadline = time.monotonic() + min(timeout, 10.0)
    while time.monotonic() < deadline:
        evts = ws.pump_events(0.25)
        if any(e.get("method") in ("Page.loadEventFired", "Page.domContentEventFired") for e in evts):
            break
    eval_res = ws.call(
        "Runtime.evaluate",
        {"expression": "String(window.location && window.location.href || '')", "returnByValue": True},
        timeout=5.0,
    )
    final_url = str(((eval_res.get("result") or {}).get("value")) or "").strip()
    if not final_url or final_url.startswith("about:blank") or final_url.startswith("chrome-error://"):
        raise PermissionError("navigation blocked or did not reach a valid HTTP(S) document URL (fail-closed)")
    validate_navigation_url(
        final_url,
        cdp_url=cdp_url,
        allow_hosts=allow_hosts,
        deny_hosts=deny_hosts,
        same_origin=same_origin,
        resolve_dns=True,
        allow_private_network=allow_private_network,
    )
    return final_url


def _select_existing_page_target(
    cdp_url: str,
    *,
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    allow_private_network: bool = False,
    timeout: float = 5.0,
) -> dict:
    base, cdp_host, cdp_port = validate_cdp_endpoint(cdp_url)
    cdp_scheme = "https" if base.startswith("https://") else "http"
    tabs = cdp_http_json(base, "/json/list", method="GET", timeout=timeout)
    if not isinstance(tabs, list):
        raise RuntimeError("CDP /json/list returned unexpected payload")
    pages = [
        t for t in tabs
        if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
    ]
    if not pages:
        raise RuntimeError("no active page target found in Chrome session")
    for p in pages:
        pinned_ws = verify_ws_bound_to_cdp(
            str(p["webSocketDebuggerUrl"]), cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port
        )
        u = str(p.get("url") or "")
        if u.startswith(("http://", "https://")):
            validate_navigation_url(
                u,
                cdp_url=base,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                resolve_dns=True,
                allow_private_network=allow_private_network,
            )
            return dict(p, webSocketDebuggerUrl=pinned_ws)
    if allow_hosts:
        raise PermissionError(f"no existing HTTP(S) tab matches allow_hosts {list(allow_hosts)}")
    p0 = pages[0]
    pinned_ws0 = verify_ws_bound_to_cdp(
        str(p0["webSocketDebuggerUrl"]), cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port
    )
    return dict(p0, webSocketDebuggerUrl=pinned_ws0)


def _extract_ax_str(field: object) -> str:
    if isinstance(field, dict):
        v = field.get("value")
        return "" if v is None else str(v)
    return "" if field is None else str(field)


def _is_sensitive_ax_node(role: str, name: str, raw_node: dict) -> bool:
    if SENSITIVE_NAME_RE.search(name) or SENSITIVE_NAME_RE.search(role):
        return True
    for prop in raw_node.get("properties") or []:
        if isinstance(prop, dict):
            pname = str(prop.get("name") or "").lower()
            pval = _extract_ax_str(prop.get("value")).lower()
            if pname in ("type", "inputtype") and pval == "password":
                return True
    return False


def cdp_a11y(
    cdp_url: str,
    url: str | None = None,
    interactive_only: bool = True,
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    *,
    allow_private_network: bool = False,
    timeout: float = 15.0,
    max_nodes: int = 250,
) -> dict:
    base_cdp, _, _ = validate_cdp_endpoint(cdp_url)
    if url:
        validate_navigation_url(
            url,
            cdp_url=base_cdp,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            resolve_dns=True,
            allow_private_network=allow_private_network,
        )

    created_tab_id: str | None = None
    blocked_urls: list[str] = []
    ws_ref: CdpWebSocket | None = None
    try:
        if url:
            target = _open_new_blank_tab(base_cdp, timeout=timeout)
            created_tab_id = str(target["id"])
        else:
            target = _select_existing_page_target(
                base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                allow_private_network=allow_private_network,
                timeout=timeout,
            )

        ws_ref = CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=timeout)
        if url:
            _install_request_guard(
                ws_ref,
                cdp_url=base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                blocked_urls_out=blocked_urls,
                allow_private_network=allow_private_network,
            )
            final_url = _navigate_and_verify_final_url(
                ws_ref,
                url,
                cdp_url=base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                allow_private_network=allow_private_network,
                timeout=timeout,
            )
        else:
            final_url = str(target.get("url") or "")
            if final_url.startswith(("http://", "https://")):
                validate_navigation_url(
                    final_url,
                    cdp_url=base_cdp,
                    allow_hosts=allow_hosts,
                    deny_hosts=deny_hosts,
                    resolve_dns=True,
                    allow_private_network=allow_private_network,
                )

        ax_res = ws_ref.call("Accessibility.getFullAXTree", timeout=timeout)
        raw_nodes = ax_res.get("nodes") if isinstance(ax_res.get("nodes"), list) else []

        items: list[dict] = []
        idx = 0
        for node in raw_nodes:
            if not isinstance(node, dict) or node.get("ignored") is True:
                continue
            role = _extract_ax_str(node.get("role")).strip()
            if not role or role in ("none", "generic", "InlineTextBox", "RootWebArea"):
                continue
            name = _extract_ax_str(node.get("name")).strip()
            val = _extract_ax_str(node.get("value")).strip()
            props = node.get("properties") if isinstance(node.get("properties"), list) else []
            focusable = any(
                isinstance(pr, dict) and pr.get("name") == "focusable" and (pr.get("value") or {}).get("value") is True
                for pr in props
            )
            is_interactive = role in INTERACTIVE_AX_ROLES or (focusable and bool(name))
            if interactive_only and not is_interactive:
                continue
            if not interactive_only and not name and not val and not is_interactive:
                continue
            if val and _is_sensitive_ax_node(role, name, node):
                val = "[REDACTED]"
            elif len(val) > 120:
                val = val[:117] + "..."
            idx += 1
            items.append({
                "ref": f"@e{idx}",
                "role": role,
                "name": name[:160],
                "value": val,
            })
            if len(items) >= max_nodes:
                break
    finally:
        try:
            if created_tab_id is not None:
                if not _close_tab_confirmed(base_cdp, created_tab_id, ws=ws_ref, timeout=5.0):
                    raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of isolated tab {created_tab_id}")
        finally:
            if ws_ref is not None:
                ws_ref.close()

    has_http_page = final_url.startswith(("http://", "https://"))
    return {
        "ok": True,
        "cdp_url": base_cdp,
        "page_origin": canonical_origin(final_url) if has_http_page else "",
        "page_path_template": normalize_path_template(urllib.parse.urlsplit(final_url).path) if has_http_page else "",
        "isolated_tab": bool(url),
        "interactive_only": bool(interactive_only),
        "node_count": len(items),
        "nodes": items,
        "blocked_subrequests": len(blocked_urls),
    }


def _parse_declared_segments(raw_values: Sequence[str] | None) -> set[str]:
    out: set[str] = set()
    for item in raw_values or []:
        for tok in str(item).split(","):
            t = tok.strip()
            if not t:
                continue
            if not DECLARED_SEGMENT_RE.fullmatch(t):
                raise ValueError(f"invalid --allow-segment token {t!r}; must match {DECLARED_SEGMENT_RE.pattern}")
            out.add(t)
    return out


def _sanitize_declared_key_candidate(raw_key: Any) -> str | None:
    if not isinstance(raw_key, str):
        return None
    k = raw_key.strip()
    if not k or len(k) > 48:
        return None
    if UUID_RE.fullmatch(k) or DIGITS_ONLY_RE.fullmatch(k) or HEX_ID_RE.fullmatch(k):
        return None
    if not DECLARED_KEY_RE.fullmatch(k) or LONG_DIGIT_RUN_RE.search(k):
        return None
    return k


def _parse_declared_keys(raw_values: Sequence[str] | None) -> set[str]:
    out: set[str] = set()
    for item in raw_values or []:
        for tok in str(item).split(","):
            t = tok.strip()
            if not t:
                continue
            clean = _sanitize_declared_key_candidate(t)
            if clean is None:
                raise ValueError(f"invalid --allow-key token {t!r}")
            out.add(clean)
    return out


def normalize_path_template(raw_path: str, *, allow_segments: set[str] | None = None) -> str:
    """Declarative allowlist path template: ONLY `BUILTIN_STATIC_PATH_SEGMENTS | allow_segments` are preserved."""
    decoded = urllib.parse.unquote(raw_path or "/")
    segs = [s for s in decoded.split("/") if s]
    if not segs:
        return "/"
    allowed = BUILTIN_STATIC_PATH_SEGMENTS | (allow_segments or set())
    out: list[str] = []
    for seg in segs[:24]:
        if DIGITS_ONLY_RE.fullmatch(seg):
            out.append("{id}")
        elif UUID_RE.fullmatch(seg):
            out.append("{uuid}")
        elif seg in allowed:
            out.append(seg)
        else:
            out.append("{param}")
    return "/" + "/".join(out)


def _normalize_safe_mime(raw_ctype: str) -> str:
    base = (raw_ctype or "").split(";", 1)[0].strip().lower()
    return base if base in SAFE_CONTENT_TYPES else ""


def _count_json_keys(obj: Any, *, _depth: int = 0, max_depth: int = 5) -> int:
    if _depth > max_depth:
        return 0
    if isinstance(obj, dict):
        return len(obj) + sum(_count_json_keys(v, _depth=_depth + 1, max_depth=max_depth) for v in obj.values())
    if isinstance(obj, list) and obj:
        return _count_json_keys(obj[0], _depth=_depth + 1, max_depth=max_depth)
    return 0


def infer_json_schema(
    value: object,
    *,
    allow_keys: set[str] | None = None,
    max_depth: int = 5,
    _depth: int = 0,
) -> dict:
    """Infer a pure structural JSON Schema using ONLY `BUILTIN_STATIC_KEYS | allow_keys` (undeclared -> `<field>`)."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if _depth >= max_depth:
        if isinstance(value, list):
            return {"type": "array"}
        if isinstance(value, dict):
            return {"type": "object"}
        return {"type": "unknown"}
    if isinstance(value, list):
        item_schema = infer_json_schema(value[0], allow_keys=allow_keys, max_depth=max_depth, _depth=_depth + 1) if value else {}
        return {"type": "array", "items": item_schema}
    if isinstance(value, dict):
        allowed = BUILTIN_STATIC_KEYS | (allow_keys or set())
        props: dict[str, dict] = {}
        undeclared_types: set[str] = set()
        for k in sorted(value.keys(), key=lambda x: str(x))[:64]:
            ks = str(k)
            clean_k = _sanitize_declared_key_candidate(ks)
            sub_schema = infer_json_schema(value[k], allow_keys=allow_keys, max_depth=max_depth, _depth=_depth + 1)
            if clean_k is not None and clean_k in allowed:
                if clean_k not in BUILTIN_STATIC_KEYS and SENSITIVE_NAME_RE.search(clean_k):
                    props[clean_k] = {"type": "redacted"}
                else:
                    props[clean_k] = sub_schema
            else:
                undeclared_types.add(str(sub_schema.get("type") or "unknown"))
        if undeclared_types:
            merged_t = next(iter(undeclared_types)) if len(undeclared_types) == 1 else "mixed"
            props["<field>"] = {"type": merged_t}
        return {"type": "object", "properties": props}
    return {"type": "string"}


CAPTURE_CLOSED_ERROR_MESSAGES = {
    "capture_binding_refused": "cdp_capture failed [capture_binding_refused]: session or CDP endpoint binding refused",
    "capture_invalid_endpoint": "cdp_capture failed [capture_invalid_endpoint]: invalid session identifier or CDP endpoint URL",
    "capture_policy_denied": "cdp_capture failed [capture_policy_denied]: target blocked by URL, host, or SSRF policy",
    "capture_invalid_argument": "cdp_capture failed [capture_invalid_argument]: invalid capture parameter or malformed URL",
    "capture_timeout": "cdp_capture failed [capture_timeout]: capture or navigation timed out",
    "capture_transport_error": "cdp_capture failed [capture_transport_error]: CDP control-plane connection failed",
    "capture_navigation_failed": "cdp_capture failed [capture_navigation_failed]: page navigation or capture execution failed",
}


def cdp_capture(
    cdp_url: str,
    url: str | None = None,
    duration: float = 10.0,
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    *,
    allow_segments: Sequence[str] | None = None,
    allow_keys: Sequence[str] | None = None,
    allow_private_network: bool = False,
    timeout: float = 15.0,
) -> dict:
    mapped_exc: Exception | None = None
    try:
        base_cdp, _, _ = validate_cdp_endpoint(cdp_url)
        eff_duration = max(0.05, min(float(duration), 120.0))
        declared_segs = _parse_declared_segments(allow_segments)
        declared_keys = _parse_declared_keys(allow_keys)
        allowed_key_vocab = BUILTIN_STATIC_KEYS | declared_keys
        return _cdp_capture_inner(
            base_cdp,
            url=url,
            eff_duration=eff_duration,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            declared_segs=declared_segs,
            declared_keys=declared_keys,
            allowed_key_vocab=allowed_key_vocab,
            allow_private_network=allow_private_network,
            timeout=timeout,
        )
    except PermissionError:
        mapped_exc = PermissionError(CAPTURE_CLOSED_ERROR_MESSAGES["capture_policy_denied"])
    except ValueError:
        mapped_exc = ValueError(CAPTURE_CLOSED_ERROR_MESSAGES["capture_invalid_argument"])
    except TimeoutError:
        mapped_exc = TimeoutError(CAPTURE_CLOSED_ERROR_MESSAGES["capture_timeout"])
    except (ConnectionError, OSError):
        mapped_exc = ConnectionError(CAPTURE_CLOSED_ERROR_MESSAGES["capture_transport_error"])
    except Exception:
        mapped_exc = RuntimeError(CAPTURE_CLOSED_ERROR_MESSAGES["capture_navigation_failed"])
    raise mapped_exc from None


def _cdp_capture_inner(
    base_cdp: str,
    *,
    url: str | None,
    eff_duration: float,
    allow_hosts: Sequence[str] | None,
    deny_hosts: Sequence[str] | None,
    declared_segs: set[str],
    declared_keys: set[str],
    allowed_key_vocab: set[str],
    allow_private_network: bool,
    timeout: float,
) -> dict:
    if url:
        validate_navigation_url(
            url,
            cdp_url=base_cdp,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            resolve_dns=True,
            allow_private_network=allow_private_network,
        )

    created_tab_id: str | None = None
    blocked_urls: list[str] = []
    req_records: dict[str, dict] = {}
    finished_ids: list[str] = []
    ws_ref: CdpWebSocket | None = None

    def _mask_key_list(raw_keys: Sequence[str]) -> list[str]:
        mapped: set[str] = set()
        for rk in raw_keys:
            ck = _sanitize_declared_key_candidate(str(rk))
            if ck is not None and ck in allowed_key_vocab:
                if ck not in BUILTIN_STATIC_KEYS and SENSITIVE_NAME_RE.search(ck):
                    mapped.add(f"{ck}[redacted]")
                else:
                    mapped.add(ck)
            else:
                mapped.add("<field>")
        return sorted(mapped)

    def _on_net(evt: dict) -> None:
        m = evt.get("method")
        params = evt.get("params") or {}
        if m == "Network.requestWillBeSent":
            rtype = str(params.get("type") or "")
            if rtype and rtype not in ("XHR", "Fetch"):
                return
            req_id = str(params.get("requestId") or "")
            req = params.get("request") or {}
            r_url = str(req.get("url") or "")
            if not req_id or not r_url.startswith(("http://", "https://")):
                return
            try:
                sp = validate_navigation_url(
                    r_url,
                    cdp_url=base_cdp,
                    allow_hosts=allow_hosts,
                    deny_hosts=deny_hosts,
                    resolve_dns=True,
                    allow_private_network=allow_private_network,
                )
            except (PermissionError, ValueError):
                return
            q_pairs = urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
            raw_q_keys = [k for k, _ in q_pairs if k]
            q_keys = _mask_key_list(raw_q_keys)
            hdrs = req.get("headers") if isinstance(req.get("headers"), dict) else {}
            req_ct = ""
            for hk, hv in hdrs.items():
                if str(hk).lower() == "content-type":
                    req_ct = _normalize_safe_mime(str(hv))
                    break
            req_json_keys: list[str] = []
            req_json_key_count = 0
            post_data = req.get("postData")
            if isinstance(post_data, str) and post_data.strip().startswith("{"):
                try:
                    parsed_post = json.loads(post_data)
                    if isinstance(parsed_post, dict):
                        req_json_key_count = len(parsed_post)
                        req_json_keys = _mask_key_list(list(parsed_post.keys())[:64])
                except Exception:
                    req_json_keys = []
            req_records[req_id] = {
                "_raw_origin": canonical_origin(sp),
                "method": _normalize_safe_method(req.get("method")),
                "origin": _mask_origin_unless_declared(r_url, allow_hosts),
                "path_template": normalize_path_template(sp.path, allow_segments=declared_segs),
                "query_keys": q_keys,
                "query_key_count": len(set(raw_q_keys)),
                "request_content_type": req_ct,
                "request_json_keys": req_json_keys,
                "request_json_key_count": req_json_key_count,
                "status": None,
                "response_content_type": "",
                "response_json_key_count": 0,
                "response_json_schema": None,
            }
        elif m == "Network.responseReceived":
            req_id = str(params.get("requestId") or "")
            rec = req_records.get(req_id)
            if rec is None:
                return
            resp = params.get("response") or {}
            rec["status"] = int(resp["status"]) if isinstance(resp.get("status"), (int, float)) else None
            rec["response_content_type"] = _normalize_safe_mime(str(resp.get("mimeType") or ""))
        elif m == "Network.loadingFinished":
            req_id = str(params.get("requestId") or "")
            if req_id in req_records:
                finished_ids.append(req_id)

    try:
        if url:
            target = _open_new_blank_tab(base_cdp, timeout=timeout)
            created_tab_id = str(target["id"])
        else:
            target = _select_existing_page_target(
                base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                allow_private_network=allow_private_network,
                timeout=timeout,
            )

        ws_ref = CdpWebSocket(str(target["webSocketDebuggerUrl"]), timeout=timeout)
        ws_ref.add_event_hook(_on_net)
        _install_request_guard(
            ws_ref,
            cdp_url=base_cdp,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            blocked_urls_out=blocked_urls,
            allow_private_network=allow_private_network,
        )

        if url:
            final_page_url = _navigate_and_verify_final_url(
                ws_ref,
                url,
                cdp_url=base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                allow_private_network=allow_private_network,
                timeout=timeout,
            )
        else:
            final_page_url = str(target.get("url") or "")

        ws_ref.pump_events(eff_duration)

        seen_body_ids: set[str] = set()
        for req_id in finished_ids[:128]:
            if req_id in seen_body_ids:
                continue
            seen_body_ids.add(req_id)
            rec = req_records.get(req_id)
            if not rec:
                continue
            resp_ct = rec.get("response_content_type") or ""
            if "json" not in resp_ct and resp_ct != "":
                continue
            try:
                b_res = ws_ref.call("Network.getResponseBody", {"requestId": req_id}, timeout=3.0)
            except Exception:
                continue
            raw_body = str(b_res.get("body") or "")
            if b_res.get("base64Encoded"):
                try:
                    raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
                except Exception:
                    raw_body = ""
            if len(raw_body) > 512 * 1024:
                continue
            stripped = raw_body.strip()
            if stripped.startswith(("{", "[")):
                try:
                    parsed_json = json.loads(stripped)
                    rec["response_json_key_count"] = _count_json_keys(parsed_json)
                    rec["response_json_schema"] = infer_json_schema(parsed_json, allow_keys=declared_keys)
                    if not rec["response_content_type"]:
                        rec["response_content_type"] = "application/json"
                except Exception:
                    pass
    finally:
        try:
            if created_tab_id is not None:
                if not _close_tab_confirmed(base_cdp, created_tab_id, ws=ws_ref, timeout=5.0):
                    raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of isolated tab {created_tab_id}")
        finally:
            if ws_ref is not None:
                ws_ref.close()

    dedup: dict[tuple[str, str, str], dict] = {}
    for rec in req_records.values():
        raw_orig = str(rec.pop("_raw_origin", rec["origin"]))
        key = (rec["method"], raw_orig, rec["path_template"])
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = rec
        else:
            existing["query_keys"] = sorted(set(existing["query_keys"]) | set(rec["query_keys"]))
            existing["query_key_count"] = max(existing["query_key_count"], rec["query_key_count"])
            existing["request_json_keys"] = sorted(set(existing["request_json_keys"]) | set(rec["request_json_keys"]))
            existing["request_json_key_count"] = max(existing["request_json_key_count"], rec["request_json_key_count"])
            if existing["response_json_schema"] is None and rec["response_json_schema"] is not None:
                existing["response_json_schema"] = rec["response_json_schema"]
                existing["response_json_key_count"] = rec["response_json_key_count"]
            if not existing["response_content_type"] and rec["response_content_type"]:
                existing["response_content_type"] = rec["response_content_type"]
            if existing["status"] is None and rec["status"] is not None:
                existing["status"] = rec["status"]

    has_http_page = final_page_url.startswith(("http://", "https://"))
    page_origin = _mask_origin_unless_declared(final_page_url, allow_hosts)
    page_path_tmpl = (
        normalize_path_template(urllib.parse.urlsplit(final_page_url).path, allow_segments=declared_segs)
        if has_http_page
        else ""
    )
    endpoints = sorted(dedup.values(), key=lambda r: (r["origin"], r["path_template"], r["method"]))
    return {
        "ok": True,
        "cdp_url": base_cdp,
        "page_origin": page_origin,
        "page_path_template": page_path_tmpl,
        "duration_sec": eff_duration,
        "allowlist_mode": "declarative_strict",
        "raw_values_scrubbed": True,
        "endpoints_count": len(endpoints),
        "endpoints": endpoints,
        "blocked_subrequests": len(blocked_urls),
    }
