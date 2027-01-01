"""Pure Python 3.11+ stdlib Chrome DevTools Protocol (CDP) client with SSRF & Zero-PHI guards.

Provides:
  - Minimal RFC 6455 WebSocket client over `socket`/`ssl` (zero third-party dependencies)
  - Built-in SSRF / cloud-metadata / control-port blocking before and after navigation
  - `cdp_a11y`: compact interactive accessibility snapshot (`@e1`, role, name, value)
  - `cdp_capture`: zero-value XHR/Fetch endpoint & JSON Schema discovery (all raw values scrubbed)
"""
from __future__ import annotations

import base64, collections, hashlib, ipaddress, json, os, re, socket, ssl, struct, time, urllib.error, urllib.parse, urllib.request
from typing import Callable

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME_BYTES = 32 * 1024 * 1024

INTERACTIVE_AX_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "switch", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "option",
    "slider", "spinbutton", "treeitem",
})
SENSITIVE_NAME_RE = re.compile(
    r"(?:pass(?:word|wd|code)?|pwd|secret|token|otp|sms|验证码|密码|口令|动态码)",
    re.IGNORECASE,
)
SAFE_PATH_SEGMENT_RE = re.compile(r"^(?:v[0-9]{1,2}|[A-Za-z][A-Za-z_-]{0,31})$")
SAFE_JSON_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
SAFE_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")

METADATA_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "169.254.169.254",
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
CDP_INTERNAL_PORTS = frozenset({9222, 9223})


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback
        return ip.is_loopback
    except ValueError:
        return False


def build_http_opener(url: str) -> urllib.request.OpenerDirector:
    parsed = urllib.parse.urlsplit(url)
    if _is_loopback_host(parsed.hostname or ""):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _parse_ip_any_form(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    clean = host.strip().strip("[]")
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


def _is_metadata_or_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in METADATA_IPV4_NETS)
    return any(ip in net for net in METADATA_IPV6_NETS)


def _normalize_host_list(hosts: list[str] | tuple[str, ...] | None) -> list[str]:
    if not hosts:
        return []
    out: list[str] = []
    for raw in hosts:
        for item in str(raw).split(","):
            h = item.strip().lower().strip(".")
            if h and h not in out:
                out.append(h)
    return out


def _host_matches_rule(host: str, pattern: str) -> bool:
    h = host.lower().strip(".")
    p = pattern.lower().strip(".")
    if p.startswith("*."):
        base = p[2:]
        return h == base or h.endswith("." + base)
    return h == p or h.endswith("." + p)


def validate_cdp_endpoint(cdp_url: str) -> tuple[str, str, int]:
    raw = (cdp_url or "").strip()
    if not raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid empty or control-character cdp_url")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"cdp_url must use http:// or https:// (got {parsed.scheme!r})")
    if parsed.username or parsed.password:
        raise ValueError("cdp_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("cdp_url must not contain query parameters or fragments")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("cdp_url missing hostname")
    if host.lower() in METADATA_HOSTNAMES:
        raise PermissionError(f"SSRF guard blocked metadata host in cdp_url: {host}")
    ip = _parse_ip_any_form(host)
    if ip is not None and _is_metadata_or_forbidden_ip(ip):
        raise PermissionError(f"SSRF guard blocked forbidden IP in cdp_url: {host}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid CDP port: {port}")
    fmt_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    base = f"{parsed.scheme}://{fmt_host}:{port}"
    return base, host, port


def validate_navigation_url(
    url: str,
    *,
    cdp_url: str | None = None,
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    resolve_dns: bool = False,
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

    ip = _parse_ip_any_form(host)
    if ip is not None and _is_metadata_or_forbidden_ip(ip):
        raise PermissionError(f"SSRF guard blocked metadata / link-local IP: {host}")

    eff_port = parsed.port or (443 if scheme == "https" else 80)
    forbidden_loopback_ports = set(CDP_INTERNAL_PORTS)
    cdp_host = None
    cdp_port = None
    if cdp_url:
        _, cdp_host, cdp_port = validate_cdp_endpoint(cdp_url)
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

    if resolve_dns and ip is None and not _is_loopback_host(host):
        try:
            infos = socket.getaddrinfo(host, eff_port, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            infos = []
        for info in infos:
            addr_s = info[4][0]
            res_ip = _parse_ip_any_form(addr_s)
            if res_ip is not None and _is_metadata_or_forbidden_ip(res_ip):
                raise PermissionError(f"SSRF guard blocked DNS resolution to forbidden IP for {host}")

    return parsed


def cdp_http_json(
    cdp_url: str,
    path: str,
    *,
    method: str = "GET",
    timeout: float = 5.0,
) -> dict | list | str:
    base, _, _ = validate_cdp_endpoint(cdp_url)
    full_url = f"{base}{path if path.startswith('/') else '/' + path}"
    opener = build_http_opener(full_url)
    req = urllib.request.Request(full_url, method=method)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
    stripped = raw.strip()
    if stripped.startswith(("{", "[")):
        return json.loads(stripped)
    return stripped


class CdpWebSocket:
    """Minimal RFC 6455 client for local Chrome DevTools Protocol sessions."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0):
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"unsupported WebSocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or ""
        if not host:
            raise ValueError("WebSocket URL missing host")
        if host.lower() in METADATA_HOSTNAMES:
            raise PermissionError(f"SSRF guard blocked WebSocket metadata host: {host}")
        ip = _parse_ip_any_form(host)
        if ip is not None and _is_metadata_or_forbidden_ip(ip):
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
        self._rx_buf = bytearray(rest)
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

    def _read_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(4096, min(65536, n - len(self._rx_buf))))
            if not chunk:
                raise ConnectionError("unexpected EOF on CDP WebSocket")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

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

    def _recv_message(self) -> str | None:
        fragments: list[bytes] = []
        total_len = 0
        msg_opcode: int | None = None
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            plen = b1 & 0x7F
            if plen == 126:
                plen = struct.unpack("!H", self._read_exact(2))[0]
            elif plen == 127:
                plen = struct.unpack("!Q", self._read_exact(8))[0]
            if plen > MAX_WS_FRAME_BYTES or (total_len + plen) > MAX_WS_FRAME_BYTES:
                raise ValueError("CDP WebSocket message exceeded size limit")
            mask_key = self._read_exact(4) if masked else b""
            data = bytearray(self._read_exact(plen)) if plen else bytearray()
            if masked:
                for i in range(plen):
                    data[i] ^= mask_key[i & 3]
            if opcode == 0x8:
                self._closed = True
                return None
            if opcode == 0x9:
                self._send_frame(0xA, bytes(data))
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                fragments = [bytes(data)]
                total_len = plen
            elif opcode == 0x0 and msg_opcode is not None:
                fragments.append(bytes(data))
                total_len += plen
            else:
                continue
            if fin:
                joined = b"".join(fragments)
                return joined.decode("utf-8", errors="replace")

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

        eff_timeout = timeout if timeout is not None else self._timeout
        deadline = time.monotonic() + eff_timeout
        prev_timeout = self._sock.gettimeout()
        try:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP call {method} timed out after {eff_timeout:.1f}s")
                self._sock.settimeout(min(rem, 2.0))
                raw = self._recv_message()
                if raw is None:
                    raise ConnectionError(f"CDP WebSocket closed while awaiting {method}")
                obj = json.loads(raw)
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
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._sock.settimeout(min(rem, 0.25))
                try:
                    raw = self._recv_message()
                except (TimeoutError, socket.timeout):
                    continue
                if raw is None:
                    break
                obj = json.loads(raw)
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
    path = "/json/new?about:blank"
    try:
        res = cdp_http_json(cdp_url, path, method="PUT", timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404, 405):
            res = cdp_http_json(cdp_url, path, method="GET", timeout=timeout)
        else:
            raise
    if not isinstance(res, dict) or not res.get("id") or not res.get("webSocketDebuggerUrl"):
        raise RuntimeError("CDP /json/new did not return a valid page target with webSocketDebuggerUrl")
    return res


def _close_tab_confirmed(cdp_url: str, target_id: str, *, timeout: float = 5.0) -> bool:
    for _ in range(3):
        try:
            cdp_http_json(cdp_url, f"/json/close/{urllib.parse.quote(target_id, safe='')}", method="GET", timeout=timeout)
        except Exception:
            pass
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
    allow_hosts: list[str] | tuple[str, ...] | None,
    deny_hosts: list[str] | tuple[str, ...] | None,
    blocked_urls_out: list[str],
) -> None:
    ws.call("Network.enable")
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
    ws.call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})

    def _on_fetch(evt: dict) -> None:
        if evt.get("method") != "Fetch.requestPaused":
            return
        params = evt.get("params") or {}
        req_id = params.get("requestId")
        req_url = str((params.get("request") or {}).get("url") or "")
        if not req_id:
            return
        if req_url in ("about:blank", ""):
            ws.send_nowait("Fetch.continueRequest", {"requestId": req_id})
            return
        try:
            validate_navigation_url(
                req_url,
                cdp_url=cdp_url,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
            )
        except (PermissionError, ValueError):
            blocked_urls_out.append(req_url)
            ws.send_nowait("Fetch.failRequest", {"requestId": req_id, "errorReason": "BlockedByClient"})
        else:
            ws.send_nowait("Fetch.continueRequest", {"requestId": req_id})

    ws.add_event_hook(_on_fetch)


def _navigate_and_verify_final_url(
    ws: CdpWebSocket,
    url: str,
    *,
    cdp_url: str,
    allow_hosts: list[str] | tuple[str, ...] | None,
    deny_hosts: list[str] | tuple[str, ...] | None,
    timeout: float,
) -> str:
    ws.call("Page.enable")
    nav_res = ws.call("Page.navigate", {"url": url}, timeout=timeout)
    if nav_res.get("errorText"):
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
    if not final_url or final_url == "about:blank":
        raise RuntimeError("navigation did not reach a valid HTTP(S) document URL (fail-closed)")
    validate_navigation_url(final_url, cdp_url=cdp_url, allow_hosts=allow_hosts, deny_hosts=deny_hosts)
    return final_url


def _select_existing_page_target(
    cdp_url: str,
    *,
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    timeout: float = 5.0,
) -> dict:
    tabs = cdp_http_json(cdp_url, "/json/list", method="GET", timeout=timeout)
    if not isinstance(tabs, list):
        raise RuntimeError("CDP /json/list returned unexpected payload")
    pages = [
        t for t in tabs
        if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
    ]
    if not pages:
        raise RuntimeError("no active page target found in Chrome session")
    for p in pages:
        u = str(p.get("url") or "")
        if u.startswith(("http://", "https://")):
            validate_navigation_url(u, cdp_url=cdp_url, allow_hosts=allow_hosts, deny_hosts=deny_hosts)
            return p
    if allow_hosts:
        raise PermissionError(f"no existing HTTP(S) tab matches allow_hosts {list(allow_hosts)}")
    return pages[0]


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
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    *,
    timeout: float = 15.0,
    max_nodes: int = 250,
) -> dict:
    base_cdp, _, _ = validate_cdp_endpoint(cdp_url)
    if url:
        validate_navigation_url(url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, resolve_dns=True)

    created_tab_id: str | None = None
    blocked_urls: list[str] = []
    try:
        if url:
            target = _open_new_blank_tab(base_cdp, timeout=timeout)
            created_tab_id = str(target["id"])
        else:
            target = _select_existing_page_target(base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout)

        ws_url = str(target["webSocketDebuggerUrl"])
        with CdpWebSocket(ws_url, timeout=timeout) as ws:
            if url:
                _install_request_guard(
                    ws, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, blocked_urls_out=blocked_urls
                )
                final_url = _navigate_and_verify_final_url(
                    ws, url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout
                )
            else:
                final_url = str(target.get("url") or "")
                if final_url.startswith(("http://", "https://")):
                    validate_navigation_url(final_url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts)

            ax_res = ws.call("Accessibility.getFullAXTree", timeout=timeout)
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
        tab_closed = True
        if created_tab_id is not None:
            tab_closed = _close_tab_confirmed(base_cdp, created_tab_id, timeout=5.0)
            if not tab_closed:
                raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of isolated tab {created_tab_id}")

    return {
        "ok": True,
        "cdp_url": base_cdp,
        "page_url": final_url,
        "isolated_tab": bool(url),
        "interactive_only": bool(interactive_only),
        "node_count": len(items),
        "nodes": items,
        "blocked_subrequests": len(blocked_urls),
    }


def normalize_path_template(raw_path: str) -> str:
    if not raw_path or raw_path == "/":
        return "/"
    segs = [s for s in raw_path.split("/") if s]
    out = []
    for seg in segs[:24]:
        if SAFE_PATH_SEGMENT_RE.fullmatch(seg):
            out.append(seg)
        else:
            out.append("{param}")
    return "/" + "/".join(out)


def _sanitize_key_name(key: str) -> str:
    k = str(key).strip()
    return k if SAFE_JSON_KEY_RE.fullmatch(k) else "<dynamic_key>"


def _normalize_safe_mime(raw_ctype: str) -> str:
    base = (raw_ctype or "").split(";", 1)[0].strip().lower()
    return base if SAFE_MIME_RE.fullmatch(base) else ""


def infer_json_schema(value: object, *, max_depth: int = 5, _depth: int = 0) -> dict:
    """Infer a pure structural JSON Schema with ALL raw values scrubbed (zero PHI/token leakage)."""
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
        item_schema = infer_json_schema(value[0], max_depth=max_depth, _depth=_depth + 1) if value else {}
        return {"type": "array", "items": item_schema}
    if isinstance(value, dict):
        props: dict[str, dict] = {}
        for k in sorted(value.keys(), key=lambda x: str(x))[:64]:
            safe_k = _sanitize_key_name(str(k))
            props[safe_k] = infer_json_schema(value[k], max_depth=max_depth, _depth=_depth + 1)
        return {"type": "object", "properties": props}
    return {"type": "string"}


def cdp_capture(
    cdp_url: str,
    url: str | None = None,
    duration: float = 10.0,
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    *,
    timeout: float = 15.0,
) -> dict:
    base_cdp, _, _ = validate_cdp_endpoint(cdp_url)
    eff_duration = max(0.05, min(float(duration), 120.0))
    if url:
        validate_navigation_url(url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, resolve_dns=True)

    created_tab_id: str | None = None
    blocked_urls: list[str] = []
    req_records: dict[str, dict] = {}
    finished_ids: list[str] = []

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
                sp = validate_navigation_url(r_url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts)
            except (PermissionError, ValueError):
                return
            q_pairs = urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
            q_keys = sorted({_sanitize_key_name(k) for k, _ in q_pairs})
            hdrs = req.get("headers") if isinstance(req.get("headers"), dict) else {}
            req_ct = ""
            for hk, hv in hdrs.items():
                if str(hk).lower() == "content-type":
                    req_ct = _normalize_safe_mime(str(hv))
                    break
            req_json_keys: list[str] = []
            post_data = req.get("postData")
            if isinstance(post_data, str) and post_data.strip().startswith("{"):
                try:
                    parsed_post = json.loads(post_data)
                    if isinstance(parsed_post, dict):
                        req_json_keys = sorted({_sanitize_key_name(str(k)) for k in parsed_post.keys()})[:64]
                except Exception:
                    req_json_keys = []
            req_records[req_id] = {
                "method": str(req.get("method") or "GET").upper(),
                "origin": f"{sp.scheme}://{sp.netloc}",
                "path_template": normalize_path_template(sp.path),
                "query_keys": q_keys,
                "request_content_type": req_ct,
                "request_json_keys": req_json_keys,
                "status": None,
                "response_content_type": "",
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
            target = _select_existing_page_target(base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout)

        ws_url = str(target["webSocketDebuggerUrl"])
        with CdpWebSocket(ws_url, timeout=timeout) as ws:
            ws.add_event_hook(_on_net)
            if url or allow_hosts or deny_hosts:
                _install_request_guard(
                    ws, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, blocked_urls_out=blocked_urls
                )
            else:
                ws.call("Network.enable")

            if url:
                page_url = _navigate_and_verify_final_url(
                    ws, url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout
                )
            else:
                page_url = str(target.get("url") or "")

            ws.pump_events(eff_duration)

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
                    b_res = ws.call("Network.getResponseBody", {"requestId": req_id}, timeout=3.0)
                except Exception:
                    continue
                raw_body = str(b_res.get("body") or "")
                if b_res.get("base64Encoded"):
                    try:
                        raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
                    except Exception:
                        raw_body = ""
                if len(raw_body) > 2 * 1024 * 1024:
                    continue
                stripped = raw_body.strip()
                if stripped.startswith(("{", "[")):
                    try:
                        parsed_json = json.loads(stripped)
                        rec["response_json_schema"] = infer_json_schema(parsed_json)
                        if not rec["response_content_type"]:
                            rec["response_content_type"] = "application/json"
                    except Exception:
                        pass
    finally:
        if created_tab_id is not None:
            if not _close_tab_confirmed(base_cdp, created_tab_id, timeout=5.0):
                raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of isolated tab {created_tab_id}")

    dedup: dict[tuple[str, str, str], dict] = {}
    for rec in req_records.values():
        key = (rec["method"], rec["origin"], rec["path_template"])
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = rec
        else:
            existing["query_keys"] = sorted(set(existing["query_keys"]) | set(rec["query_keys"]))
            existing["request_json_keys"] = sorted(set(existing["request_json_keys"]) | set(rec["request_json_keys"]))
            if existing["response_json_schema"] is None and rec["response_json_schema"] is not None:
                existing["response_json_schema"] = rec["response_json_schema"]
            if not existing["response_content_type"] and rec["response_content_type"]:
                existing["response_content_type"] = rec["response_content_type"]
            if existing["status"] is None and rec["status"] is not None:
                existing["status"] = rec["status"]

    endpoints = sorted(dedup.values(), key=lambda r: (r["origin"], r["path_template"], r["method"]))
    return {
        "ok": True,
        "cdp_url": base_cdp,
        "page_url": page_url,
        "duration_sec": eff_duration,
        "raw_values_scrubbed": True,
        "endpoints_count": len(endpoints),
        "endpoints": endpoints,
        "blocked_subrequests": len(blocked_urls),
    }
