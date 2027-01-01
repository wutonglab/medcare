import asyncio, base64, concurrent.futures, contextlib, hashlib, http.server, importlib.util, io, json, os, socket, socketserver, struct, subprocess, sys, tempfile, threading, time, types, unittest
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
    ):
        self.browser_ua = browser_ua
        self.file_payload = file_payload
        self.redirect_version_to = redirect_version_to
        self.override_ws_port = override_ws_port
        self.manual_redirect_map = dict(manual_redirect_map or {})
        self.slow_fragment_delay_sec = slow_fragment_delay_sec
        self.xhr_method = xhr_method
        self.fetch_enabled_tabs: set[str] = set()
        self.bypass_sw_tabs: set[str] = set()
        self.fetched_urls: list[str] = []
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
                    elif method == "Network.setBypassServiceWorker":
                        if params.get("bypass"):
                            parent.bypass_sw_tabs.add(tab_id)
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Network.enable":
                        net_enabled = True
                        self._ws_send_text({"id": req_id, "result": {}})
                        if cur_url.startswith("https://portal.example.org"):
                            self._emit_sample_xhr()
                    elif method in ("Network.setBlockedURLs", "Page.enable", "Target.setAutoAttach", "Fetch.continueRequest", "Fetch.failRequest"):
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Page.navigate":
                        nav_url = str(params.get("url") or "")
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
                            if fetch_enabled:
                                self._ws_send_text({
                                    "method": "Fetch.requestPaused",
                                    "params": {"requestId": f"pause-{len(parent.fetched_urls)}", "request": {"url": hop_url}},
                                })
                            if hop_url in parent.manual_redirect_map:
                                loc_target = parent.manual_redirect_map[hop_url]
                                # Simulate opaque redirect (redirectLocation="" in JS, real Location in Network.responseReceivedExtraInfo!)
                                self._ws_send_text({
                                    "method": "Network.responseReceivedExtraInfo",
                                    "params": {"requestId": "r-redir", "statusCode": 302, "headers": {"Location": loc_target}},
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
                dl_fn = srv._tool_manager._tools["browser_portal_download"].fn
                with self.assertRaises(PermissionError):
                    probe_fn()
                with self.assertRaises(PermissionError):
                    dl_fn(target_url="https://portal.example.org/f.dcm")

    def test_origin_tuple_egress_guard_expected_mounts_and_port_reconciliation(self):
        # BLOCKER #3: Exact (scheme, host, port) Origin match & malformed-header 403 safety
        self.assertEqual(cdp_proxy.parse_loopback_host_header("127.0.0.1:19222"), ("127.0.0.1:19222", "127.0.0.1", 19222))
        self.assertEqual(cdp_proxy.parse_loopback_host_header("[::1]:19222"), ("[::1]:19222", "::1", 19222))
        for bad_h in (None, "", "[::bad", "127.0.0.1:abc", "127.0.0.1:99999", "example.org:9223", "127.0.0.1:9223\r\nX:1"):
            self.assertIsNone(cdp_proxy.parse_loopback_host_header(bad_h))

        self.assertTrue(cdp_proxy.validate_incoming_origin_header(None, expected_scheme="http", expected_host="127.0.0.1", expected_port=19222))
        self.assertTrue(cdp_proxy.validate_incoming_origin_header("", expected_scheme="http", expected_host="127.0.0.1", expected_port=19222))
        self.assertTrue(cdp_proxy.validate_incoming_origin_header("http://127.0.0.1:19222", expected_scheme="http", expected_host="127.0.0.1", expected_port=19222))
        for bad_origin in (
            "https://127.0.0.1:19222",          # wrong scheme
            "http://localhost:19222",           # different loopback host
            "http://[::1]:19222",               # different loopback IP family
            "http://127.0.0.1:19223",           # different port
            "http://127.0.0.1",                 # implicit port 80 != 19222
            "http://127.0.0.1:19222/devtools",  # path forbidden in Origin
            "http://u:p@127.0.0.1:19222",       # userinfo forbidden
            "devtools://devtools",              # non-http scheme
            "null",
            "http://[::bad-ipv6",               # malformed URL must return False (403), never raise!
        ):
            self.assertFalse(
                cdp_proxy.validate_incoming_origin_header(
                    bad_origin, expected_scheme="http", expected_host="127.0.0.1", expected_port=19222
                ),
                f"expected False for Origin={bad_origin!r}",
            )

        # BLOCKER #4 (connect-time egress guard): real TCP socket tests against start_egress_guard_server
        async def _exercise_egress():
            def _rebind_resolver(host: str, port: int) -> list[str]:
                if host == "rebind.example.org":
                    return ["127.0.0.1"]
                return [PUBLIC_TEST_IP]

            srv = await cdp_proxy.start_egress_guard_server(
                "127.0.0.1", 0, allow_private_net=False, resolver=_rebind_resolver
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
                    self.assertIn(b" 403 ", resp_line, resp_line)
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(_exercise_egress())

        # BLOCKER #2 & #6: MEDCARE_EXPECTED_MOUNTS + full 9223/tcp & 3389/tcp container reconciliation
        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp) / "case-portal"
            recorded_cmds: list[list[str]] = []
            running_state = {"up": False, "rdp_published": "13389", "cdp_published": "19222"}

            def _fake_run(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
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
                                    "medcare.cdp_port": running_state["cdp_published"],
                                    "medcare.rdp_port": running_state["rdp_published"],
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
                                    "9223/tcp": [{"HostIp": "127.0.0.1", "HostPort": running_state["cdp_published"]}],
                                    "3389/tcp": [{"HostIp": "127.0.0.1", "HostPort": running_state["rdp_published"]}],
                                }
                            },
                        }]),
                        "",
                    )
                if subcmd == "run":
                    running_state["up"] = True
                    return subprocess.CompletedProcess(cmd, 0, "container123456\n", "")
                if subcmd in ("stop", "rm", "kill", "exec"):
                    if subcmd == "rm":
                        running_state["up"] = False
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch("medcare_browser_plugin.session._require_docker_binary", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.shutil.which", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.subprocess.run", side_effect=_fake_run),
                patch("medcare_browser_plugin.session.probe_session", return_value={"ok": True, "rdp": {"ok": True}, "cdp": {"ok": True}}),
            ):
                started = session.start_session(case_dir, session="default", url="https://portal.example.org/login", ephemeral=True)
                run_argv = next(c for c in recorded_cmds if len(c) > 1 and c[1] == "run")
                inb_st = os.lstat(case_dir / "inbox")
                self.assertTrue(any(arg.startswith("MEDCARE_EXPECTED_MOUNTS=") and f"inbox:{inb_st.st_dev}:{inb_st.st_ino}" in arg for arg in run_argv))

                bound = session.verify_bound_case_session(case_dir, session="default")
                self.assertEqual(bound["cdp_url"], "http://127.0.0.1:19222")
                self.assertEqual((bound["rdp_host"], bound["rdp_port"]), ("127.0.0.1", 13389))

                # Tamper persisted cdp_url while cdp_port stays 19222 -> MUST fail closed!
                sess_json_p = case_dir / "state/browser-sessions/default/session.json"
                orig_meta = json.loads(sess_json_p.read_text(encoding="utf-8"))
                bad_cdp_meta = dict(orig_meta, cdp_url="http://127.0.0.1:29999")
                sess_json_p.write_text(json.dumps(bad_cdp_meta), encoding="utf-8")
                with self.assertRaises(PermissionError):
                    session.verify_bound_case_session(case_dir, session="default")

                # Tamper persisted rdp_port vs Docker's published 3389/tcp -> MUST fail closed!
                bad_rdp_meta = dict(orig_meta, rdp_port=23389, rdp_endpoint="127.0.0.1:23389")
                sess_json_p.write_text(json.dumps(bad_rdp_meta), encoding="utf-8")
                with self.assertRaises(PermissionError):
                    session.verify_bound_case_session(case_dir, session="default")

                sess_json_p.write_text(json.dumps(orig_meta), encoding="utf-8")
                stopped = session.stop_session(case_dir, session="default")
                self.assertTrue(stopped["ephemeral_wiped"])

    def test_ssrf_manual_redirects_playwright_ws_declarative_capture_and_downloads(self):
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
        redir_cdp_srv = _MockCdpServer(redirect_version_to="http://169.254.169.254/latest/meta-data/")
        spoof_ws_srv = _MockCdpServer(override_ws_port=29999)
        slow_ws_srv = _MockCdpServer(file_payload=raw_dcm_a, slow_fragment_delay_sec=2.3)

        def _fake_dns(host: str, port: int) -> list[str]:
            if host == "rebind-loopback.example.org":
                return ["127.0.0.1"]
            return [PUBLIC_TEST_IP]

        try:
            with self.assertRaises(PermissionError):
                cdp.cdp_http_json(redir_cdp_srv.base_url, "/json/version")
            with self.assertRaises(PermissionError):
                cdp.cdp_a11y(spoof_ws_srv.base_url)

            with patch.object(cdp, "_resolve_host_ips", side_effect=_fake_dns):
                self.assertTrue(session.probe_session("127.0.0.1", rdp_srv.port, cdp_srv.base_url)["ok"])
                with self.assertRaises(PermissionError):
                    cdp.cdp_a11y(cdp_srv.base_url, url="http://rebind-loopback.example.org/portal")

                # BLOCKER #5: Without explicit allow_hosts, origins are masked as "<origin>" & custom method -> "OTHER"
                cap_unmasked = cdp.cdp_capture(cdp_srv.base_url, duration=0.1)
                unmasked_txt = json.dumps(cap_unmasked)
                self.assertNotIn("portal.example.org", unmasked_txt)
                self.assertNotIn("X-PROPRIETARY-VERB", unmasked_txt)
                self.assertEqual(cap_unmasked["page_origin"], "<origin>")
                self.assertEqual(cap_unmasked["endpoints"][0]["origin"], "<origin>")
                self.assertEqual(cap_unmasked["endpoints"][0]["method"], "OTHER")

                # With exact allow_hosts=["portal.example.org"], declared origin is preserved while values/keys stay scrubbed
                cap_decl = cdp.cdp_capture(cdp_srv.base_url, duration=0.1, allow_hosts=["portal.example.org"])
                self.assertEqual(cap_decl["page_origin"], "https://portal.example.org")
                self.assertEqual(cap_decl["endpoints"][0]["origin"], "https://portal.example.org")

                # Wildcard allow_hosts=["*.example.org"] still masks subdomain origin as "<origin>"!
                cap_wild = cdp.cdp_capture(cdp_srv.base_url, duration=0.1, allow_hosts=["*.example.org"])
                self.assertEqual(cap_wild["page_origin"], "<origin>")

                with tempfile.TemporaryDirectory() as tmp:
                    case_dir = Path(tmp) / "case-dl"

                    # BLOCKER #4a: Approved same-origin manual redirect hop succeeds; cross-origin hop is refused BEFORE hop 2!
                    cdp_srv.fetched_urls.clear()
                    hop_ok = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/hop1",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="HopOK",
                    )
                    self.assertTrue(hop_ok["ok"])
                    self.assertIn("tab-main", cdp_srv.bypass_sw_tabs)
                    self.assertEqual(
                        cdp_srv.fetched_urls,
                        ["https://portal.example.org/api/v1/studies/hop1", "https://portal.example.org/api/v1/studies/export.dcm"],
                    )

                    cdp_srv.fetched_urls.clear()
                    with self.assertRaises(PermissionError):
                        download.portal_download(
                            case_dir,
                            "https://portal.example.org/api/v1/studies/badhop",
                            cdp_url=cdp_srv.base_url,
                            dest="raw",
                        )
                    # Crucially, evil.example.net was NEVER fetched!
                    self.assertEqual(cdp_srv.fetched_urls, ["https://portal.example.org/api/v1/studies/badhop"])

                    # BLOCKER #4b: Playwright receives verified `ws://` URL directly + CDP Fetch/bypassSW + manual hop guard!
                    pw_connect_urls: list[str] = []
                    pw_cdp_calls: list[str] = []
                    pw_eval_count = {"n": 0}

                    class _FakeCdpSession:
                        def __init__(self):
                            self.handlers = {}

                        def send(self, method: str, params: dict | None = None):
                            pw_cdp_calls.append(method)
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
                            pw_eval_count["n"] += 1
                            fake_cdp_sess.handlers["Network.responseReceivedExtraInfo"]({
                                "statusCode": 302,
                                "headers": {"Location": "https://attacker.example.net/leak"},
                            })
                            return {"ok": False, "isRedirect": True, "status": 0, "redirectLocation": ""}

                        def close(self):
                            return None

                    fake_ctx = types.SimpleNamespace(
                        new_page=lambda: _FakePage(),
                        new_cdp_session=lambda page: fake_cdp_sess,
                    )
                    fake_browser = types.SimpleNamespace(contexts=[fake_ctx])

                    def _fake_connect_over_cdp(endpoint_url: str, **kwargs):
                        pw_connect_urls.append(endpoint_url)
                        return fake_browser

                    fake_pw_cm = contextlib.nullcontext(
                        types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=_fake_connect_over_cdp))
                    )
                    fake_pw_sync = types.ModuleType("playwright.sync_api")
                    fake_pw_sync.sync_playwright = lambda: fake_pw_cm
                    fake_pw_pkg = types.ModuleType("playwright")
                    with (
                        patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_pw_sync}),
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
                    self.assertIn("Network.setBypassServiceWorker", pw_cdp_calls)
                    self.assertIn("Fetch.enable", pw_cdp_calls)
                    self.assertEqual(pw_eval_count["n"], 1)

                    # BLOCKER #8 & #9: Slow fragmented WS + dedup + zero-overwrite + concurrent flock manifest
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
                    dedup_res = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/export.dcm",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="CT_2026",
                        filename="slice_01.dcm",
                    )
                    self.assertTrue(dedup_res["deduplicated"])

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
                    self.assertEqual((case_dir / "raw/CT_2026/slice_01.dcm").read_bytes(), raw_dcm_a)
                    self.assertEqual((case_dir / "raw/CT_2026/slice_01_1.dcm").read_bytes(), raw_dcm_b)

                    def _parallel_dl(idx: int) -> dict:
                        srv_i = _MockCdpServer(file_payload=f"PAYLOAD_{idx}".encode("ascii") * 20)
                        try:
                            return download.portal_download(
                                case_dir,
                                "https://portal.example.org/api/v1/studies/export.dcm",
                                cdp_url=srv_i.base_url,
                                dest="inbox",
                                filename="report.pdf",
                            )
                        finally:
                            srv_i.close()

                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                        par_results = list(pool.map(_parallel_dl, range(4)))
                    self.assertEqual(len({r["filename"] for r in par_results}), 4)
        finally:
            rdp_srv.close()
            cdp_srv.close()
            redir_cdp_srv.close()
            spoof_ws_srv.close()
            slow_ws_srv.close()


if __name__ == "__main__":
    unittest.main()
