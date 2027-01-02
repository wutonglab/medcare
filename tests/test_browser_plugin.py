import asyncio, base64, concurrent.futures, contextlib, hashlib, http.server, importlib.util, io, json, os, socket, socketserver, struct, subprocess, sys, tempfile, threading, time, traceback, types, unittest
from pathlib import Path
from unittest.mock import patch

from medcare_engine import cli, plugin_loader, reconcile, server
from medcare_engine.viewer import ENGINE_ROOT

BROWSER_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/browser").resolve())
if BROWSER_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, BROWSER_PLUGIN_DIR)


def _load_cdp_proxy_module():
    mod = types.ModuleType("cdp_proxy")
    src = (ENGINE_ROOT / "plugins/browser/image/cdp_proxy.py").read_text(encoding="utf-8")
    exec(compile(src, "cdp_proxy.py", "exec"), mod.__dict__)
    return mod


cdp_proxy = _load_cdp_proxy_module()
import medcare_browser_plugin as browser_plugin
from medcare_browser_plugin import cdp, download, session

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PUBLIC_TEST_IP = "93.184.216.34"


class _MockRdpServer:
    """Ephemeral localhost TCP server speaking MS-RDPBCGR X.224 Connection Confirm."""

    def __init__(self, *, cc_code: int = 0xD0):
        self.cc_code = cc_code
        self.received_payloads: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                req = conn.recv(64)
                self.received_payloads.append(req)
                resp = bytes([
                    0x03, 0x00, 0x00, 0x13,
                    0x0E, self.cc_code, 0x00, 0x01, 0x12, 0x34, 0x00,
                    0x02, 0x00, 0x08, 0x00, 0x01, 0x00, 0x00, 0x00,
                ])
                conn.sendall(resp)

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _MockCdpServer:
    """Ephemeral localhost HTTP + RFC 6455 WebSocket mock CDP server (zero external deps)."""

    def __init__(
        self,
        *,
        browser_ua: str = "Chrome/131.0.6778.204",
        file_payload: bytes = b"DICM-SYNTHETIC-PAYLOAD",
        redirect_version_to: str = "",
        override_ws_port: int = 0,
        manual_redirect_map: dict[str, str] | None = None,
        slow_fragment_delay_sec: float = 0.0,
        xhr_method: str = "POST",
        nav_error_text: str = "",
    ):
        self.browser_ua = browser_ua
        self.file_payload = file_payload
        self.redirect_version_to = redirect_version_to
        self.override_ws_port = override_ws_port
        self.manual_redirect_map = dict(manual_redirect_map or {})
        self.slow_fragment_delay_sec = slow_fragment_delay_sec
        self.xhr_method = xhr_method
        self.nav_error_text = nav_error_text
        self.fetch_enabled_tabs: set[str] = set()
        self.bypass_sw_tabs: set[str] = set()
        self.fetched_urls: list[str] = []
        self.continue_headers_seen: list[list[dict]] = []
        self.tabs: dict[str, dict] = {
            "tab-main": {
                "id": "tab-main",
                "type": "page",
                "url": "https://portal.example.org/studies?rawToken=DO_NOT_LEAK_PAGE_QUERY#fragSecret",
            }
        }
        self._tab_seq = 0
        self._lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _ws_url(self, tab_id: str) -> str:
                eff_p = parent.override_ws_port or parent.port
                return f"ws://127.0.0.1:{eff_p}/devtools/page/{tab_id}"

            def _send_json(self, obj, status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    self._handle_ws()
                    return
                if self.path == "/json/version":
                    if parent.redirect_version_to:
                        self.send_response(302)
                        self.send_header("Location", parent.redirect_version_to)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    eff_p = parent.override_ws_port or parent.port
                    self._send_json({
                        "Browser": parent.browser_ua,
                        "Protocol-Version": "1.3",
                        "User-Agent": f"Mozilla/5.0 {parent.browser_ua}",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{eff_p}/devtools/browser/mock",
                    })
                elif self.path == "/json/list":
                    with parent._lock:
                        out = [dict(v, webSocketDebuggerUrl=self._ws_url(k)) for k, v in parent.tabs.items()]
                    self._send_json(out)
                elif self.path.startswith("/json/close/"):
                    tid = self.path.rsplit("/", 1)[-1]
                    with parent._lock:
                        parent.tabs.pop(tid, None)
                    self._send_json({"closed": tid})
                elif self.path.startswith("/json/new"):
                    self.do_PUT()
                else:
                    self._send_json({"error": "not_found"}, status=404)

            def do_PUT(self) -> None:
                if self.path.startswith("/json/new"):
                    with parent._lock:
                        parent._tab_seq += 1
                        tid = f"tab-iso-{parent._tab_seq}"
                        rec = {"id": tid, "type": "page", "url": "about:blank"}
                        parent.tabs[tid] = rec
                    self._send_json(dict(rec, webSocketDebuggerUrl=self._ws_url(tid)))
                else:
                    self._send_json({"error": "method_not_allowed"}, status=405)

            def _ws_send_text(self, obj: dict, *, slow_split: bool = False) -> None:
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                if slow_split and len(payload) > 10:
                    mid = len(payload) // 2
                    part1, part2 = payload[:mid], payload[mid:]
                    self.wfile.write(bytes([0x01]))
                    self.wfile.flush()
                    time.sleep(parent.slow_fragment_delay_sec / 2.0)
                    hdr1 = bytearray()
                    if len(part1) < 126:
                        hdr1.append(len(part1))
                    else:
                        hdr1.append(126)
                        hdr1.extend(struct.pack("!H", len(part1)))
                    self.wfile.write(hdr1 + part1)
                    self.wfile.flush()
                    time.sleep(parent.slow_fragment_delay_sec / 2.0)
                    hdr2 = bytearray([0x80])
                    if len(part2) < 126:
                        hdr2.append(len(part2))
                    else:
                        hdr2.append(126)
                        hdr2.extend(struct.pack("!H", len(part2)))
                    self.wfile.write(hdr2 + part2)
                    self.wfile.flush()
                    return

                plen = len(payload)
                hdr = bytearray([0x81])
                if plen < 126:
                    hdr.append(plen)
                elif plen < 65536:
                    hdr.append(126)
                    hdr.extend(struct.pack("!H", plen))
                else:
                    hdr.append(127)
                    hdr.extend(struct.pack("!Q", plen))
                self.wfile.write(hdr + payload)
                self.wfile.flush()

            def _ws_recv_exact(self, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    chunk = self.rfile.read(n - len(buf))
                    if not chunk:
                        raise EOFError
                    buf.extend(chunk)
                return bytes(buf)

            def _ws_recv_msg(self) -> dict | None:
                b0, b1 = self._ws_recv_exact(2)
                opcode = b0 & 0x0F
                if opcode == 0x8:
                    return None
                masked = bool(b1 & 0x80)
                plen = b1 & 0x7F
                if plen == 126:
                    plen = struct.unpack("!H", self._ws_recv_exact(2))[0]
                elif plen == 127:
                    plen = struct.unpack("!Q", self._ws_recv_exact(8))[0]
                mkey = self._ws_recv_exact(4) if masked else b""
                data = bytearray(self._ws_recv_exact(plen))
                if masked:
                    for i in range(plen):
                        data[i] ^= mkey[i & 3]
                return json.loads(data.decode("utf-8"))

            def _handle_ws(self) -> None:
                ws_key = self.headers.get("Sec-WebSocket-Key", "")
                accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                self.wfile.flush()

                tab_id = self.path.rsplit("/", 1)[-1]
                cur_url = parent.tabs.get(tab_id, {}).get("url", "about:blank")
                fetch_enabled = False
                net_enabled = False
                slot_store: dict[str, bytes] = {}

                while True:
                    try:
                        msg = self._ws_recv_msg()
                    except (EOFError, ConnectionError, OSError):
                        break
                    if msg is None:
                        break
                    req_id = msg.get("id")
                    method = msg.get("method")
                    params = msg.get("params") or {}

                    if method == "Fetch.enable":
                        fetch_enabled = True
                        parent.fetch_enabled_tabs.add(tab_id)
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Fetch.disable":
                        fetch_enabled = False
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Fetch.continueRequest":
                        if "headers" in params:
                            parent.continue_headers_seen.append(params["headers"])
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Network.setBypassServiceWorker":
                        if params.get("bypass"):
                            parent.bypass_sw_tabs.add(tab_id)
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Network.enable":
                        net_enabled = True
                        self._ws_send_text({"id": req_id, "result": {}})
                        if cur_url.startswith("https://portal.example.org"):
                            self._emit_sample_xhr()
                    elif method in ("Network.setBlockedURLs", "Page.enable", "Target.setAutoAttach", "Fetch.failRequest"):
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Page.navigate":
                        nav_url = str(params.get("url") or "")
                        if parent.nav_error_text:
                            self._ws_send_text({"id": req_id, "result": {"frameId": "f1", "errorText": parent.nav_error_text}})
                            continue
                        if fetch_enabled:
                            self._ws_send_text({
                                "method": "Fetch.requestPaused",
                                "params": {"requestId": "pause-nav", "request": {"url": nav_url}},
                            })
                        cur_url = nav_url
                        with parent._lock:
                            if tab_id in parent.tabs:
                                parent.tabs[tab_id]["url"] = cur_url
                        self._ws_send_text({"id": req_id, "result": {"frameId": "f1"}})
                        self._ws_send_text({"method": "Page.loadEventFired", "params": {"timestamp": 1.0}})
                        if net_enabled:
                            self._emit_sample_xhr()
                    elif method == "Accessibility.getFullAXTree":
                        self._ws_send_text({
                            "id": req_id,
                            "result": {
                                "nodes": [
                                    {"ignored": False, "role": {"value": "RootWebArea"}, "name": {"value": "Portal"}},
                                    {"ignored": False, "role": {"value": "textbox"}, "name": {"value": "Phone"}, "value": {"value": "demo"}},
                                    {
                                        "ignored": False,
                                        "role": {"value": "textbox"},
                                        "name": {"value": "SMS OTP 验证码"},
                                        "value": {"value": "918273"},
                                        "properties": [{"name": "type", "value": {"value": "password"}}],
                                    },
                                    {"ignored": False, "role": {"value": "button"}, "name": {"value": "Download Study"}, "value": {"value": ""}},
                                ]
                            },
                        })
                    elif method == "Network.getResponseBody":
                        body_json = json.dumps({
                            "patient_secret_name": "SENSITIVE_RAW_VALUE_DO_NOT_LEAK",
                            "token": "SECRET_SESSION_JWT_999",
                            "items": [{"count": 4, "modality": "CT"}],
                        })
                        self._ws_send_text({"id": req_id, "result": {"body": body_json, "base64Encoded": False}})
                    elif method == "Runtime.evaluate":
                        expr = str(params.get("expression") or "")
                        if "window.location" in expr:
                            self._ws_send_text({"id": req_id, "result": {"result": {"type": "string", "value": cur_url}}})
                        elif "fetch(" in expr:
                            hop_u = expr.split("fetch(", 1)[1].split(",", 1)[0].strip()
                            hop_url = json.loads(hop_u)
                            parent.fetched_urls.append(hop_url)
                            hop_nonce = ""
                            if '"X-MedCare-Hop":' in expr:
                                hop_nonce = json.loads(expr.split('"X-MedCare-Hop":', 1)[1].split("}", 1)[0].strip())
                            dl_net_id = f"net-dl-{len(parent.fetched_urls)}"
                            if fetch_enabled:
                                self._ws_send_text({
                                    "method": "Fetch.requestPaused",
                                    "params": {
                                        "requestId": f"pause-{len(parent.fetched_urls)}",
                                        "networkId": dl_net_id,
                                        "request": {
                                            "url": hop_url,
                                            "headers": {"Accept": "*/*", "X-MedCare-Hop": hop_nonce},
                                        },
                                    },
                                })
                            if hop_url in parent.manual_redirect_map:
                                loc_target = parent.manual_redirect_map[hop_url]
                                # Emit correlated redirect + a subsequent concurrent UNRELATED background 302 trying to overwrite Location!
                                self._ws_send_text({
                                    "method": "Network.responseReceivedExtraInfo",
                                    "params": {"requestId": dl_net_id, "statusCode": 302, "headers": {"Location": loc_target}},
                                })
                                self._ws_send_text({
                                    "method": "Network.responseReceivedExtraInfo",
                                    "params": {
                                        "requestId": "unrelated-bg-req-999",
                                        "statusCode": 302,
                                        "headers": {"Location": "/hijacked_wrong_patient.dcm"},
                                    },
                                })
                                self._ws_send_text({
                                    "id": req_id,
                                    "result": {
                                        "result": {
                                            "type": "object",
                                            "value": {"ok": False, "isRedirect": True, "status": 0, "redirectLocation": ""},
                                        }
                                    },
                                })
                                continue

                            m_slot = next((p for p in expr.split('"') if p.startswith("__mc_dl_")), "")
                            b64 = base64.b64encode(parent.file_payload).decode("ascii")
                            cap_val = 3 * 1024 * 1024
                            if "const inlineCap =" in expr:
                                cap_line = [ln for ln in expr.splitlines() if "const inlineCap =" in ln][0]
                                cap_val = int(cap_line.split("=")[1].strip().rstrip(";"))
                            if len(parent.file_payload) <= cap_val:
                                val = {
                                    "ok": True,
                                    "total": len(parent.file_payload),
                                    "ctype": "application/dicom",
                                    "cdisp": 'attachment; filename="slice_01.dcm"',
                                    "finalUrl": hop_url,
                                    "inlineB64": b64,
                                }
                            else:
                                slot_store[m_slot] = parent.file_payload
                                val = {
                                    "ok": True,
                                    "total": len(parent.file_payload),
                                    "ctype": "application/dicom",
                                    "cdisp": 'attachment; filename="slice_01.dcm"',
                                    "finalUrl": hop_url,
                                    "inlineB64": None,
                                }
                            self._ws_send_text(
                                {"id": req_id, "result": {"result": {"type": "object", "value": val}}},
                                slow_split=(parent.slow_fragment_delay_sec > 0),
                            )
                        elif "subarray(" in expr:
                            m_slot = next((p for p in expr.split('"') if p.startswith("__mc_dl_")), "")
                            sub_part = expr.split("subarray(", 1)[1].split(")", 1)[0]
                            s_idx, e_idx = [int(x.strip()) for x in sub_part.split(",")]
                            chunk = slot_store[m_slot][s_idx:e_idx]
                            self._ws_send_text({
                                "id": req_id,
                                "result": {"result": {"type": "string", "value": base64.b64encode(chunk).decode("ascii")}},
                            })
                        elif "delete window[" in expr:
                            slot_store.clear()
                            self._ws_send_text({"id": req_id, "result": {"result": {"type": "boolean", "value": True}}})
                        else:
                            self._ws_send_text({"id": req_id, "result": {"result": {"type": "undefined"}}})

            def _emit_sample_xhr(self) -> None:
                self._ws_send_text({
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": "xhr-1",
                        "type": "XHR",
                        "request": {
                            "url": "https://portal.example.org/api/v1/custom_Identifier/99887766/studies?page=1&authSig=RAW_SECRET_SIG",
                            "method": parent.xhr_method,
                            "headers": {"Content-Type": "application/json; charset=utf-8", "Cookie": "SID=NEVER_LOG"},
                            "postData": json.dumps({"modality": "CT", "rawOtp": "654321"}),
                        },
                    },
                })
                self._ws_send_text({
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "xhr-1",
                        "type": "XHR",
                        "response": {"status": 200, "mimeType": "application/json"},
                    },
                })
                self._ws_send_text({"method": "Network.loadingFinished", "params": {"requestId": "xhr-1"}})

        self._httpd = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class BrowserPluginTests(unittest.TestCase):
    def test_plugin_discovery_mcp_binding_and_check3_parity(self):
        avail = plugin_loader.discover_plugins()
        self.assertIn("browser", avail)
        info = avail["browser"]
        self.assertFalse(info["requires_gpu"])
        self.assertEqual(set(info["tools"]), set(browser_plugin.PLUGIN_TOOLS))
        self.assertEqual(len(info["tools"]), 5)

        c3_browser = reconcile.check3_code_coverage(enabled_plugins=["browser"])
        self.assertEqual(c3_browser["verdict"], "PASS", c3_browser["violations"])
        self.assertEqual(c3_browser["registered_tools_count"], 41)

        c3_both = reconcile.check3_code_coverage(enabled_plugins=["gpu", "browser"])
        self.assertEqual(c3_both["verdict"], "PASS", c3_both["violations"])
        self.assertEqual(c3_both["registered_tools_count"], 47)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "case-mcp-browser"
            up_res = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(ws), agent="none", agent_dir="", server_name="medcare"))
            plugin_loader.set_workspace_plugin(ws / "state", "browser", True)
            prb = cli.cmd_probe(cli.argparse.Namespace(
                patient_dir=str(ws), server_name="medcare", expected_commit=up_res["records_commit"]
            ))
            self.assertEqual(prb["tools"], 41)

            with patch.dict(os.environ, {"MEDCARE_PATIENT_DIR": str(ws), "MEDCARE_HOME": str(ws / "state"), "MEDCARE_PLUGINS": "browser"}):
                srv = server.build_mcp_server()
                probe_fn = srv._tool_manager._tools["browser_session_probe"].fn
                cap_fn = srv._tool_manager._tools["browser_cdp_capture"].fn
                dl_fn = srv._tool_manager._tools["browser_portal_download"].fn
                with self.assertRaises(PermissionError):
                    probe_fn()
                with self.assertRaises(PermissionError) as cm_cap:
                    cap_fn(cdp_url="http://intranet:19441")
                self.assertIn("capture_binding_refused", str(cm_cap.exception))
                self.assertIsNone(cm_cap.exception.__cause__)
                self.assertIsNone(cm_cap.exception.__context__)
                self.assertNotIn("intranet", str(cm_cap.exception))
                self.assertNotIn(str(ws), str(cm_cap.exception))
                with self.assertRaises(PermissionError):
                    dl_fn(target_url="https://portal.example.org/f.dcm")

    def test_origin_serialization_egress_upstream_ip_ipv6_probe_and_reconciliation(self):
        # Fix #2: Shared address-family-preserving probe host derivation
        self.assertEqual(session._derive_probe_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(session._derive_probe_host("::"), "::1")
        self.assertEqual(session._derive_probe_host("[::]"), "::1")
        self.assertEqual(session._derive_probe_host("[::1]"), "::1")

        # Fix #4a: Reject non-HTTP proxy schemes (socks5, https, pac, multi-proxy)
        self.assertEqual(session.validate_proxy_url("http://proxy.example.org:8080"), "http://proxy.example.org:8080")
        for bad_proxy in (
            "socks5://127.0.0.1:1080",
            "socks5h://127.0.0.1:1080",
            "https://proxy.example.org:8443",
            "http://proxy1.example.org:8080,http://proxy2.example.org:8080",
            "http://127.0.0.1:9224",
            "http://user:secret@proxy.example.org:8080",
        ):
            with self.assertRaises((ValueError, PermissionError)):
                session.validate_proxy_url(bad_proxy)

        # Fix #3: Exact case-sensitive RFC 6454 §6.2 single-Origin serialization check
        self.assertTrue(cdp_proxy.validate_incoming_origin_headers([], expected_scheme="http", expected_host="127.0.0.1", expected_port=19222))
        self.assertTrue(cdp_proxy.validate_incoming_origin_headers(["http://127.0.0.1:19222"], expected_scheme="http", expected_host="127.0.0.1", expected_port=19222))
        self.assertTrue(cdp_proxy.validate_incoming_origin_headers(["http://localhost:19222"], expected_scheme="http", expected_host="localhost", expected_port=19222))
        self.assertTrue(cdp_proxy.validate_incoming_origin_headers(["http://[::1]:19222"], expected_scheme="http", expected_host="::1", expected_port=19222))
        self.assertFalse(
            cdp_proxy.validate_incoming_origin_header(
                "http://LOCALHOST:19222", expected_scheme="http", expected_host="localhost", expected_port=19222
            )
        )
        self.assertFalse(
            cdp_proxy.validate_incoming_origin_header(
                "HTTP://[::1]:19222", expected_scheme="http", expected_host="::1", expected_port=19222
            )
        )
        self.assertFalse(
            cdp_proxy.validate_incoming_origin_headers(
                ["http://127.0.0.1:19222", "http://127.0.0.1:19222"],
                expected_scheme="http", expected_host="127.0.0.1", expected_port=19222,
            )
        )
        for bad_origin in (
            "",                                 # explicitly present empty Origin MUST be rejected!
            " ",
            "HTTP://127.0.0.1:19222",           # non-canonical uppercase scheme MUST return 403!
            "http://127.0.0.1:19222/",          # trailing slash forbidden
            "http://127.0.0.1:19222?",          # empty query delimiter forbidden
            "http://127.0.0.1:19222#",          # empty fragment delimiter forbidden
            "http://127.0.0.1:019222",          # non-canonical leading zero port
            "https://127.0.0.1:19222",
            "http://localhost:19222",
            "http://[::1]:19222",
            "http://127.0.0.1:19223",
            "http://127.0.0.1",
            "null",
            "http://[::bad-ipv6",
        ):
            self.assertFalse(
                cdp_proxy.validate_incoming_origin_header(
                    bad_origin, expected_scheme="http", expected_host="127.0.0.1", expected_port=19222
                ),
                f"expected False for Origin={bad_origin!r}",
            )

        # Fix #4a: Egress guard blocks SSRF AND forwards VALIDATED IP LITERAL (never hostname!) to upstream HTTP proxy
        async def _exercise_egress_and_upstream():
            upstream_seen: list[tuple[str, str]] = []

            async def _fake_upstream(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                raw = await r.readuntil(b"\r\n\r\n")
                lines = raw.decode("latin1").split("\r\n")
                req_line = lines[0]
                host_hdr = next((ln.split(":", 1)[1].strip() for ln in lines[1:] if ln.lower().startswith("host:")), "")
                upstream_seen.append((req_line, host_hdr))
                if req_line.startswith("CONNECT "):
                    w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
                await w.drain()
                w.close()

            up_srv = await asyncio.start_server(_fake_upstream, "127.0.0.1", 0)
            up_port = up_srv.sockets[0].getsockname()[1]

            def _resolver(host: str, port: int) -> list[str]:
                if host == "rebind.example.org":
                    return ["127.0.0.1"]
                return [PUBLIC_TEST_IP]

            srv = await cdp_proxy.start_egress_guard_server(
                "127.0.0.1", 0, allow_private_net=False, upstream_proxy=f"http://127.0.0.1:{up_port}", resolver=_resolver
            )
            eport = srv.sockets[0].getsockname()[1]
            try:
                for raw_req in (
                    b"CONNECT 127.0.0.1:9222 HTTP/1.1\r\nHost: 127.0.0.1:9222\r\n\r\n",
                    b"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\r\nHost: 169.254.169.254\r\n\r\n",
                    b"CONNECT rebind.example.org:443 HTTP/1.1\r\nHost: rebind.example.org:443\r\n\r\n",
                ):
                    r, w = await asyncio.open_connection("127.0.0.1", eport)
                    w.write(raw_req)
                    await w.drain()
                    resp_line = await asyncio.wait_for(r.readline(), timeout=3.0)
                    w.close()
                    self.assertIn(b" 403 ", resp_line)

                # Validated CONNECT via upstream proxy MUST dial PUBLIC_TEST_IP literal, NOT hostname!
                r_c, w_c = await asyncio.open_connection("127.0.0.1", eport)
                w_c.write(b"CONNECT portal.example.org:443 HTTP/1.1\r\nHost: portal.example.org:443\r\n\r\n")
                await w_c.drain()
                c_line = await asyncio.wait_for(r_c.readline(), timeout=3.0)
                w_c.close()
                self.assertIn(b" 200 ", c_line)

                # Validated HTTP GET via upstream proxy MUST rewrite URI authority to PUBLIC_TEST_IP while keeping Host!
                r_g, w_g = await asyncio.open_connection("127.0.0.1", eport)
                w_g.write(b"GET http://portal.example.org:8080/api/v1/studies HTTP/1.1\r\nHost: portal.example.org:8080\r\n\r\n")
                await w_g.drain()
                g_line = await asyncio.wait_for(r_g.readline(), timeout=3.0)
                w_g.close()
                self.assertIn(b" 200 ", g_line)

                self.assertEqual(upstream_seen[0], (f"CONNECT {PUBLIC_TEST_IP}:443 HTTP/1.1", f"{PUBLIC_TEST_IP}:443"))
                self.assertEqual(upstream_seen[1], (f"GET http://{PUBLIC_TEST_IP}:8080/api/v1/studies HTTP/1.1", "portal.example.org:8080"))
            finally:
                srv.close()
                up_srv.close()
                await srv.wait_closed()
                await up_srv.wait_closed()

        asyncio.run(_exercise_egress_and_upstream())

        # Fix #2: Verify IPv6 wildcard `::` publication reconciles strictly to `::1` (never `127.0.0.1`)!
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp) / "case-v6"
            running_state = {"up": False}

            def _fake_v6_run(cmd, *args, **kwargs):
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "network" and len(cmd) > 2 and cmd[2] == "inspect":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{"Options": {"com.docker.network.bridge.enable_icc": "false"}}]), ""
                    )
                if subcmd == "inspect":
                    if not running_state["up"]:
                        return subprocess.CompletedProcess(cmd, 1, "", f"error: no such object: {cmd[-1]}")
                    lay = session.resolve_case_layout(case_dir, create=False)
                    bprof = lay["state_dir"] / "browser-profile/default"
                    pw_f = lay["state_dir"] / "browser-sessions/default/rdp-password"
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        json.dumps([{
                            "State": {"Running": True},
                            "Config": {
                                "Labels": {
                                    "medcare.plugin": "browser",
                                    "medcare.case_id": lay["case_id"],
                                    "medcare.case_sha256": lay["case_sha256"],
                                    "medcare.profile_sha256": hashlib.sha256(str(bprof).encode()).hexdigest(),
                                    "medcare.session": "default",
                                    "medcare.cdp_port": "19222",
                                    "medcare.rdp_port": "13389",
                                }
                            },
                            "Mounts": [
                                {"Destination": "/data/profile", "Source": str(bprof)},
                                {"Destination": "/data/inbox", "Source": str(lay["inbox_dir"])},
                                {"Destination": "/data/raw", "Source": str(lay["raw_dir"])},
                                {"Destination": "/run/medcare-browser/rdp-password", "Source": str(pw_f)},
                            ],
                            "NetworkSettings": {
                                "Ports": {
                                    "9223/tcp": [{"HostIp": "::1", "HostPort": "19222"}],
                                    "3389/tcp": [{"HostIp": "::", "HostPort": "13389"}],
                                }
                            },
                        }]),
                        "",
                    )
                if subcmd == "run":
                    running_state["up"] = True
                    return subprocess.CompletedProcess(cmd, 0, "containerv6\n", "")
                if subcmd in ("stop", "rm", "kill", "exec"):
                    if subcmd == "rm":
                        running_state["up"] = False
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            probed_targets: list[tuple[str, int, str]] = []

            def _spy_probe(rh, rp, cu, **kw):
                probed_targets.append((rh, rp, cu))
                return {"ok": True, "rdp": {"ok": True}, "cdp": {"ok": True}}

            with (
                patch("medcare_browser_plugin.session._require_docker_binary", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.shutil.which", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.subprocess.run", side_effect=_fake_v6_run),
                patch("medcare_browser_plugin.session.probe_session", side_effect=_spy_probe),
            ):
                with self.assertRaises(PermissionError):
                    session.start_session(case_dir, session="default", rdp_bind="::", cdp_bind="::1", url="about:blank", ephemeral=True)
                session.start_session(
                    case_dir, session="default", rdp_bind="::", cdp_bind="::1", url="about:blank", random_password=True, ephemeral=True
                )
                self.assertEqual(probed_targets[0], ("::1", 13389, "http://[::1]:19222"))
                bound_v6 = session.verify_bound_case_session(case_dir, session="default")
                self.assertEqual(bound_v6["rdp_host"], "::1")
                self.assertEqual(bound_v6["cdp_url"], "http://[::1]:19222")
                session.stop_session(case_dir, session="default")

    def test_correlated_redirect_sanitized_capture_errors_and_downloads(self):
        rdp_srv = _MockRdpServer(cc_code=0xD0)
        raw_dcm_a = b"\x00" * 128 + b"DICM" + b"SERIES_A_" + os.urandom(96)
        raw_dcm_b = b"\x00" * 128 + b"DICM" + b"SERIES_B_" + os.urandom(96)
        cdp_srv = _MockCdpServer(
            browser_ua="Chrome/131.0.6778.204",
            file_payload=raw_dcm_a,
            xhr_method="X-PROPRIETARY-VERB",
            manual_redirect_map={
                "https://portal.example.org/api/v1/studies/hop1": "/api/v1/studies/export.dcm",
                "https://portal.example.org/api/v1/studies/badhop": "https://evil.example.net/steal.dcm",
            },
        )
        nav_err_srv = _MockCdpServer(nav_error_text="net::ERR_NAME_NOT_RESOLVED")
        slow_ws_srv = _MockCdpServer(file_payload=raw_dcm_a, slow_fragment_delay_sec=2.3)

        def _fake_dns(host: str, port: int) -> list[str]:
            if host == "undeclared.invalid":
                raise socket.gaierror(-2, "Name or service not known")
            return [PUBLIC_TEST_IP]

        try:
            with patch.object(cdp, "_resolve_host_ips", side_effect=_fake_dns):
                # Fix #5: Closed-set fixed capture errors + `from None` across single-label, IPv4, IPv6, and domain samples!
                capture_fail_samples = (
                    ("http://intranet/x?secret_token=xyz999#fragVal", ("intranet", "secret_token", "xyz999", "fragVal")),
                    ("http://198.51.100.77:8443/p?secret_token=xyz999#fragVal", ("198.51.100.77", "8443", "secret_token", "xyz999", "fragVal")),
                    ("http://[::1]:1/path?secret_token=xyz999#fragVal", ("[::1]", "::1", "secret_token", "xyz999", "fragVal")),
                    ("https://undeclared.invalid/path?secret_token=xyz999#fragVal", ("undeclared.invalid", "secret_token", "xyz999", "fragVal")),
                )
                for sample_url, forbidden_toks in capture_fail_samples:
                    # 1) Policy denial path: check str(exc), traceback.format_exc(), and CLI JSON
                    try:
                        cdp.cdp_capture(cdp_srv.base_url, url=sample_url, allow_hosts=["portal.example.org"], duration=0.1)
                        self.fail(f"expected PermissionError for {sample_url}")
                    except PermissionError as exc_pol:
                        tb_pol = traceback.format_exc()
                        self.assertIn("capture_policy_denied", str(exc_pol))
                        for tok in forbidden_toks:
                            self.assertNotIn(tok, str(exc_pol))
                            self.assertNotIn(tok, tb_pol)

                    # 2) Chrome Page.navigate errorText path (including IPv6 brackets!): check str(exc), traceback, and CLI JSON
                    try:
                        cdp.cdp_capture(nav_err_srv.base_url, url=sample_url, allow_private_network=True, duration=0.1)
                        self.fail(f"expected failure for {sample_url}")
                    except (PermissionError, RuntimeError) as exc_nav:
                        tb_nav = traceback.format_exc()
                        for tok in forbidden_toks:
                            self.assertNotIn(tok, str(exc_nav))
                            self.assertNotIn(tok, tb_nav)

                    out_cli = io.StringIO()
                    with contextlib.redirect_stdout(out_cli), self.assertRaises(SystemExit) as cm_cli:
                        cli.main(["portal", "capture", "--cdp-url", nav_err_srv.base_url, "--url", sample_url, "--duration", "0.1"])
                    self.assertEqual(cm_cli.exception.code, 1)
                    cli_err_json = out_cli.getvalue()
                    for tok in forbidden_toks:
                        self.assertNotIn(tok, cli_err_json)

                cap_unmasked = cdp.cdp_capture(cdp_srv.base_url, duration=0.1)
                self.assertEqual(cap_unmasked["page_origin"], "<origin>")
                self.assertEqual(cap_unmasked["endpoints"][0]["method"], "OTHER")

                with tempfile.TemporaryDirectory() as tmp_mcp, tempfile.TemporaryFile(mode="w+", encoding="utf-8") as mcp_err:
                    case_mcp = Path(tmp_mcp) / "case-mcp-cap"
                    cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_mcp), agent="none", agent_dir="", server_name="medcare"))
                    plugin_loader.set_workspace_plugin(case_mcp / "state", "browser", True)
                    lay_m = session.resolve_case_layout(case_mcp, create=True)
                    bprof_m = lay_m["state_dir"] / "browser-profile/default"
                    bsess_m = lay_m["state_dir"] / "browser-sessions/default"
                    bprof_m.mkdir(mode=0o700, parents=True, exist_ok=True)
                    bsess_m.mkdir(mode=0o700, parents=True, exist_ok=True)
                    cname_m = session.container_name_for(lay_m["case_id"], "default")
                    bound_port_s = str(cdp_srv.port)
                    (bsess_m / "session.json").write_text(json.dumps({
                        "session": "default", "container_name": cname_m, "case_sha256": lay_m["case_sha256"],
                        "case_dir": str(lay_m["profile_dir"]), "profile": lay_m["profile"], "profile_dir": str(bprof_m),
                        "cdp_bind": "127.0.0.1", "cdp_port": cdp_srv.port, "cdp_url": cdp_srv.base_url,
                        "rdp_bind": "127.0.0.1", "rdp_port": rdp_srv.port, "rdp_endpoint": f"127.0.0.1:{rdp_srv.port}",
                    }), encoding="utf-8")
                    os.chmod(bsess_m / "session.json", 0o600)
                    inspect_json = json.dumps([{
                        "State": {"Running": True},
                        "Config": {"Labels": {
                            "medcare.plugin": "browser", "medcare.case_id": lay_m["case_id"],
                            "medcare.case_sha256": lay_m["case_sha256"],
                            "medcare.profile_sha256": hashlib.sha256(str(bprof_m).encode()).hexdigest(),
                            "medcare.session": "default", "medcare.cdp_port": bound_port_s, "medcare.rdp_port": str(rdp_srv.port),
                        }},
                        "Mounts": [
                            {"Destination": "/data/profile", "Source": str(bprof_m)},
                            {"Destination": "/data/inbox", "Source": str(lay_m["inbox_dir"])},
                            {"Destination": "/data/raw", "Source": str(lay_m["raw_dir"])},
                        ],
                        "NetworkSettings": {"Ports": {
                            "9223/tcp": [{"HostIp": "127.0.0.1", "HostPort": bound_port_s}],
                            "3389/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(rdp_srv.port)}],
                        }},
                    }])
                    fake_bin = Path(tmp_mcp) / "bin"
                    fake_bin.mkdir(mode=0o700)
                    (fake_bin / "docker").write_text(
                        f"#!/bin/sh\nif [ \"$1\" = \"inspect\" ] && [ \"$2\" = \"{cname_m}\" ]; then printf '%s\\n' '{inspect_json}'; exit 0; fi\nexit 1\n",
                        encoding="utf-8",
                    )
                    os.chmod(fake_bin / "docker", 0o700)
                    cdp_srv.tabs["tab-main"]["url"] = "about:blank"
                    try:
                        from mcp import ClientSession, StdioServerParameters
                        from mcp.client.stdio import stdio_client

                        async def _run_stdio_capture_checks() -> None:
                            params = StdioServerParameters(
                                command=sys.executable,
                                args=["-m", "medcare_engine.server"],
                                env={
                                    "PYTHONPATH": str((ENGINE_ROOT / "src").resolve()),
                                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                                    "MEDCARE_PATIENT_DIR": str(case_mcp),
                                    "MEDCARE_HOME": str(case_mcp / "state"),
                                    "MEDCARE_PLUGINS": "browser",
                                },
                            )
                            mismatched_cdp_samples = (
                                ("http://intranet:19441", "capture_binding_refused", ("intranet", "19441", "127.0.0.1", bound_port_s, cname_m)),
                                ("http://198.51.100.77:8443", "capture_binding_refused", ("198.51.100.77", "8443", "127.0.0.1", bound_port_s, cname_m)),
                                ("http://[::1]:19443", "capture_binding_refused", ("[::1]", "::1", "19443", "127.0.0.1", bound_port_s, cname_m)),
                                ("http://undeclared.invalid:19444", "capture_binding_refused", ("undeclared.invalid", "19444", "127.0.0.1", bound_port_s, cname_m)),
                                ("http://intranet:19441/x?secret_token=xyz999#fragVal", "capture_invalid_endpoint", ("intranet", "19441", "secret_token", "xyz999", "fragVal", "127.0.0.1", bound_port_s)),
                                ("http://198.51.100.77:8443/p?secret_token=xyz999#fragVal", "capture_invalid_endpoint", ("198.51.100.77", "8443", "secret_token", "xyz999", "fragVal", "127.0.0.1", bound_port_s)),
                                ("http://[::1]:19443/p?secret_token=xyz999#fragVal", "capture_invalid_endpoint", ("[::1]", "::1", "19443", "secret_token", "xyz999", "fragVal", "127.0.0.1", bound_port_s)),
                                ("https://undeclared.invalid/p?secret_token=xyz999#fragVal", "capture_invalid_endpoint", ("undeclared.invalid", "secret_token", "xyz999", "fragVal", "127.0.0.1", bound_port_s)),
                            )
                            async with stdio_client(params, errlog=mcp_err) as streams, ClientSession(*streams) as mcp_sess:
                                await mcp_sess.initialize()
                                for bad_cdp, exp_code, forbidden in mismatched_cdp_samples:
                                    out = await mcp_sess.call_tool("browser_cdp_capture", {"cdp_url": bad_cdp, "duration": 0.05})
                                    self.assertTrue(out.isError, f"expected MCP refusal for {bad_cdp}")
                                    wire_json = out.model_dump_json()
                                    self.assertIn(exp_code, wire_json)
                                    for tok in forbidden:
                                        self.assertNotIn(tok, wire_json)
                                ok_out = await mcp_sess.call_tool("browser_cdp_capture", {"cdp_url": cdp_srv.base_url, "duration": 0.05})
                                self.assertFalse(ok_out.isError, ok_out.model_dump_json())

                        asyncio.run(_run_stdio_capture_checks())
                        mcp_err.seek(0)
                        stderr_txt = mcp_err.read()
                        for tok in ("intranet", "198.51.100.77", "[::1]", "undeclared.invalid", "secret_token", "xyz999", "fragVal", bound_port_s, cname_m):
                            self.assertNotIn(tok, stderr_txt)
                    finally:
                        cdp_srv.tabs["tab-main"]["url"] = "https://portal.example.org/studies?rawToken=DO_NOT_LEAK_PAGE_QUERY#fragSecret"

                with tempfile.TemporaryDirectory() as tmp:
                    case_dir = Path(tmp) / "case-dl"

                    # Fix #4b: Correlated redirect ignores concurrent unrelated background 302 & strips X-MedCare-Hop!
                    cdp_srv.fetched_urls.clear()
                    cdp_srv.continue_headers_seen.clear()
                    hop_ok = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/hop1",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="HopOK",
                    )
                    self.assertTrue(hop_ok["ok"])
                    self.assertEqual(
                        cdp_srv.fetched_urls,
                        ["https://portal.example.org/api/v1/studies/hop1", "https://portal.example.org/api/v1/studies/export.dcm"],
                    )
                    self.assertTrue(cdp_srv.continue_headers_seen)
                    for hdr_list in cdp_srv.continue_headers_seen:
                        self.assertFalse(any(h.get("name", "").lower() == "x-medcare-hop" for h in hdr_list))

                    cdp_srv.fetched_urls.clear()
                    with self.assertRaises(PermissionError):
                        download.portal_download(
                            case_dir,
                            "https://portal.example.org/api/v1/studies/badhop",
                            cdp_url=cdp_srv.base_url,
                            dest="raw",
                        )
                    self.assertEqual(cdp_srv.fetched_urls, ["https://portal.example.org/api/v1/studies/badhop"])

                    # Playwright verified `ws_url` + correlated requestId redirect guard
                    pw_connect_urls: list[str] = []

                    class _FakeCdpSession:
                        def __init__(self):
                            self.handlers = {}

                        def send(self, method: str, params: dict | None = None):
                            return {}

                        def on(self, event: str, fn):
                            self.handlers[event] = fn

                        def detach(self):
                            return None

                    fake_cdp_sess = _FakeCdpSession()

                    class _FakePage:
                        def goto(self, url: str, **kwargs):
                            return None

                        def evaluate(self, script: str):
                            nonce = json.loads(script.split('"X-MedCare-Hop":', 1)[1].split("}", 1)[0].strip())
                            fake_cdp_sess.handlers["Fetch.requestPaused"]({
                                "requestId": "pw-pause-1",
                                "networkId": "pw-net-1",
                                "request": {"url": "https://portal.example.org/api/v1/studies/export.dcm", "headers": {"X-MedCare-Hop": nonce}},
                            })
                            fake_cdp_sess.handlers["Network.responseReceivedExtraInfo"]({
                                "requestId": "pw-net-1",
                                "statusCode": 302,
                                "headers": {"Location": "https://attacker.example.net/leak"},
                            })
                            fake_cdp_sess.handlers["Network.responseReceivedExtraInfo"]({
                                "requestId": "pw-unrelated-bg",
                                "statusCode": 302,
                                "headers": {"Location": "/api/v1/studies/safe.dcm"},
                            })
                            return {"ok": False, "isRedirect": True, "status": 0, "redirectLocation": ""}

                        def close(self):
                            return None

                    fake_ctx = types.SimpleNamespace(new_page=lambda: _FakePage(), new_cdp_session=lambda p: fake_cdp_sess)
                    fake_browser = types.SimpleNamespace(contexts=[fake_ctx])
                    fake_pw_cm = contextlib.nullcontext(
                        types.SimpleNamespace(
                            chromium=types.SimpleNamespace(connect_over_cdp=lambda u, **k: (pw_connect_urls.append(u), fake_browser)[1])
                        )
                    )
                    fake_pw_sync = types.ModuleType("playwright.sync_api")
                    fake_pw_sync.sync_playwright = lambda: fake_pw_cm
                    with (
                        patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"), "playwright.sync_api": fake_pw_sync}),
                        patch.object(importlib.util, "find_spec", return_value=object()),
                    ):
                        with self.assertRaises(PermissionError):
                            download.portal_download(
                                case_dir,
                                "https://portal.example.org/api/v1/studies/export.dcm",
                                cdp_url=cdp_srv.base_url,
                                backend="playwright",
                            )
                    self.assertEqual(pw_connect_urls, [f"ws://127.0.0.1:{cdp_srv.port}/devtools/browser/mock"])

                    # Slow fragmented WS + dedup + zero-overwrite + concurrent flock
                    slow_res = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/export.dcm",
                        cdp_url=slow_ws_srv.base_url,
                        dest="raw",
                        subdir="CT_2026",
                        filename="slice_01.dcm",
                        timeout=8.0,
                    )
                    self.assertTrue(slow_res["ok"])
                    self.assertTrue(
                        download.portal_download(
                            case_dir,
                            "https://portal.example.org/api/v1/studies/export.dcm",
                            cdp_url=cdp_srv.base_url,
                            dest="raw",
                            subdir="CT_2026",
                            filename="slice_01.dcm",
                        )["deduplicated"]
                    )
                    cdp_srv.file_payload = raw_dcm_b
                    coll_res = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/export.dcm",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="CT_2026",
                        filename="slice_01.dcm",
                    )
                    self.assertEqual(coll_res["filename"], "slice_01_1.dcm")
        finally:
            rdp_srv.close()
            cdp_srv.close()
            nav_err_srv.close()
            slow_ws_srv.close()


if __name__ == "__main__":
    unittest.main()
