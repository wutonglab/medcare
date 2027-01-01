import base64, concurrent.futures, contextlib, hashlib, http.server, importlib.util, io, json, os, socket, socketserver, struct, subprocess, sys, tempfile, threading, time, types, unittest
from pathlib import Path
from unittest.mock import patch

from medcare_engine import cli, plugin_loader, reconcile, server
from medcare_engine.viewer import ENGINE_ROOT

BROWSER_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/browser").resolve())
if BROWSER_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, BROWSER_PLUGIN_DIR)

import medcare_browser_plugin as browser_plugin
from medcare_browser_plugin import cdp, download, session

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PUBLIC_TEST_IP = "93.184.216.34"


def _load_cdp_proxy_validators():
    proxy_src = (ENGINE_ROOT / "plugins/browser/image/cdp_proxy.py").read_text(encoding="utf-8")
    ns: dict = {}
    # Compile only pure-stdlib header validators before aiohttp import by substituting stub aiohttp
    fake_aio = types.ModuleType("aiohttp")
    fake_aio.ClientSession = object
    fake_aio.WSMsgType = object
    fake_aio.web = types.SimpleNamespace(Application=object, Request=object, Response=object, StreamResponse=object, WebSocketResponse=object)
    with patch.dict(sys.modules, {"aiohttp": fake_aio}):
        exec(compile(proxy_src, "cdp_proxy.py", "exec"), ns)
    return ns["validate_incoming_host_header"], ns["validate_incoming_origin_header"]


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
        simulate_cross_origin_hop: str = "",
        slow_fragment_delay_sec: float = 0.0,
    ):
        self.browser_ua = browser_ua
        self.file_payload = file_payload
        self.redirect_version_to = redirect_version_to
        self.override_ws_port = override_ws_port
        self.simulate_cross_origin_hop = simulate_cross_origin_hop
        self.slow_fragment_delay_sec = slow_fragment_delay_sec
        self.fetch_enabled_tabs: set[str] = set()
        self.fail_requests_received: list[str] = []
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
                    # Frame 1: FIN=0, opcode=0x1 (split header + body across slow sleeps > 1.0s socket slice!)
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
                    # Frame 2: FIN=1, opcode=0x0 (continuation)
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
                    elif method == "Fetch.failRequest":
                        parent.fail_requests_received.append(str(params.get("requestId") or ""))
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Network.enable":
                        net_enabled = True
                        self._ws_send_text({"id": req_id, "result": {}})
                        if cur_url.startswith("https://portal.example.org"):
                            self._emit_sample_xhr()
                    elif method in ("Network.setBlockedURLs", "Page.enable", "Target.setAutoAttach", "Fetch.continueRequest"):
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
                                    {"ignored": False, "role": {"value": "paragraph"}, "name": {"value": "Static notice"}, "value": {"value": ""}},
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
                            if fetch_enabled and parent.simulate_cross_origin_hop:
                                self._ws_send_text({
                                    "method": "Fetch.requestPaused",
                                    "params": {"requestId": "pause-redir", "request": {"url": parent.simulate_cross_origin_hop}},
                                })
                                # Drain client's Fetch.failRequest before returning evaluate error
                                followup = self._ws_recv_msg()
                                if followup and followup.get("method") == "Fetch.failRequest":
                                    parent.fail_requests_received.append(str((followup.get("params") or {}).get("requestId") or ""))
                                    self._ws_send_text({"id": followup.get("id"), "result": {}})
                                self._ws_send_text({
                                    "id": req_id,
                                    "result": {"exceptionDetails": {"text": "TypeError: Failed to fetch"}},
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
                                    "finalUrl": "https://portal.example.org/api/v1/studies/export.dcm",
                                    "inlineB64": b64,
                                }
                            else:
                                slot_store[m_slot] = parent.file_payload
                                val = {
                                    "ok": True,
                                    "total": len(parent.file_payload),
                                    "ctype": "application/dicom",
                                    "cdisp": 'attachment; filename="slice_01.dcm"',
                                    "finalUrl": "https://portal.example.org/api/v1/studies/export.dcm",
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
                            "method": "POST",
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

        # BLOCKER #2: MCP tools MUST refuse when session.json/container binding is missing or mismatched (zero fallback to default port!)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "case-mcp-browser"
            other_ws = Path(tmp) / "case-other"
            up_res = cli.cmd_up(cli.argparse.Namespace(patient_dir=str(ws), agent="none", agent_dir="", server_name="medcare"))
            cli.cmd_init(cli.argparse.Namespace(patient_dir=str(other_ws), orca_bot_dir="", server_name="medcare"))
            plugin_loader.set_workspace_plugin(ws / "state", "browser", True)
            prb = cli.cmd_probe(cli.argparse.Namespace(
                patient_dir=str(ws), server_name="medcare", expected_commit=up_res["records_commit"]
            ))
            self.assertEqual(prb["tools"], 41)

            with patch.dict(os.environ, {"MEDCARE_PATIENT_DIR": str(ws), "MEDCARE_HOME": str(ws / "state"), "MEDCARE_PLUGINS": "browser"}):
                srv = server.build_mcp_server()
                probe_fn = srv._tool_manager._tools["browser_session_probe"].fn
                dl_fn = srv._tool_manager._tools["browser_portal_download"].fn
                # Missing session.json -> fail closed!
                with self.assertRaises(PermissionError):
                    probe_fn()
                with self.assertRaises(PermissionError):
                    dl_fn(target_url="https://portal.example.org/f.dcm")

                # Forged session.json pointing to other_ws -> fail closed!
                layout_ws = session.resolve_case_layout(ws, create=True)
                sess_dir = layout_ws["state_dir"] / "browser-sessions/default"
                sess_dir.mkdir(parents=True, mode=0o700)
                (sess_dir / "session.json").write_text(
                    json.dumps({
                        "session": "default",
                        "container_name": session.container_name_for(layout_ws["case_id"], "default"),
                        "case_sha256": "deadbeef",
                        "case_dir": str(other_ws),
                        "profile": None,
                        "profile_dir": str(layout_ws["state_dir"] / "browser-profile/default"),
                        "cdp_bind": "127.0.0.1",
                        "cdp_port": 19222,
                        "cdp_url": "http://127.0.0.1:19222",
                        "rdp_bind": "127.0.0.1",
                        "rdp_port": 13389,
                    }),
                    encoding="utf-8",
                )
                os.chmod(sess_dir / "session.json", 0o600)
                with self.assertRaises(PermissionError):
                    probe_fn()

    def test_session_security_host_uid_pinned_mounts_proxy_isolation_and_ephemeral(self):
        # BLOCKER #3: Host & Origin validation in cdp_proxy.py
        val_host, val_origin = _load_cdp_proxy_validators()
        self.assertEqual(val_host("127.0.0.1:19222"), "127.0.0.1:19222")
        self.assertEqual(val_host("localhost:19222"), "localhost:19222")
        self.assertEqual(val_host("[::1]:19222"), "[::1]:19222")
        for bad_h in ("", "example.org:9223", "198.51.100.10:9223", "0.0.0.0:9223", "127.0.0.1:99999"):
            self.assertIsNone(val_host(bad_h))
        self.assertTrue(val_origin(None))
        self.assertTrue(val_origin(""))
        self.assertTrue(val_origin("http://127.0.0.1:19222"))
        self.assertTrue(val_origin("devtools://devtools"))
        for bad_o in ("null", "https://evil.example", "http://portal.example.org"):
            self.assertFalse(val_origin(bad_o))

        # BLOCKER #1 & #7 static checks on entrypoint.sh (no chown on /data/*, Crash Reports dir & setpriv init)
        ep_txt = (ENGINE_ROOT / "plugins/browser/image/entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotIn("chown 1000:1000 /data", ep_txt)
        self.assertIn("Crash Reports", ep_txt)
        self.assertIn("setpriv --reuid=", ep_txt)

        for bad_sess in ("", "../evil", "UpperCase", "-dash", "a" * 33):
            with self.assertRaises(ValueError):
                session.validate_session_id(bad_sess)
        for bad_bind in ("0.0.0.0", "::", "198.51.100.10"):
            with self.assertRaises(PermissionError):
                session.validate_cdp_bind(bad_bind)
        with self.assertRaises(PermissionError):
            session.validate_proxy_url("http://operator:secret@proxy.example.org:8080")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(ValueError):
                session.resolve_case_layout(ENGINE_ROOT / "inside-engine", create=True)
            sym_case = base / "sym-case"
            outside = base / "outside"
            outside.mkdir(mode=0o700)
            sym_case.mkdir(mode=0o700)
            (sym_case / "inbox").symlink_to(outside)
            with self.assertRaises(ValueError):
                session.resolve_case_layout(sym_case, create=False)

            case_dir = base / "case-portal"
            crashed_pref = case_dir / "state/browser-profile/default/Default"
            crashed_pref.mkdir(parents=True, mode=0o700)
            (crashed_pref / "Preferences").write_text('{"profile":{"exit_type":"Crashed"}}', encoding="utf-8")

            recorded_cmds: list[list[str]] = []
            running_state = {"up": False, "tamper_mount": False, "icc_mode": "false"}

            def _fake_run(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "network" and len(cmd) > 2 and cmd[2] == "inspect":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{"Options": {"com.docker.network.bridge.enable_icc": running_state["icc_mode"]}}]), ""
                    )
                if subcmd == "inspect":
                    if not running_state["up"]:
                        return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such container: {cmd[-1]}")
                    lay = session.resolve_case_layout(case_dir, create=False)
                    bprof = lay["state_dir"] / "browser-profile/default"
                    pw_f = lay["state_dir"] / "browser-sessions/default/rdp-password"
                    inbox_src = str(outside) if running_state["tamper_mount"] else str(lay["inbox_dir"])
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
                                }
                            },
                            "Mounts": [
                                {"Destination": "/data/profile", "Source": str(bprof)},
                                {"Destination": "/data/inbox", "Source": inbox_src},
                                {"Destination": "/data/raw", "Source": str(lay["raw_dir"])},
                                {"Destination": "/run/medcare-browser/rdp-password", "Source": str(pw_f)},
                            ],
                            "NetworkSettings": {"Ports": {"9223/tcp": [{"HostIp": "127.0.0.1", "HostPort": "19222"}]}},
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
                # Reject bridge network if enable_icc != "false"
                running_state["icc_mode"] = "true"
                with self.assertRaises(PermissionError):
                    session.start_session(case_dir, session="default", url="https://portal.example.org/login")
                running_state["icc_mode"] = "false"

                # BLOCKER #6: TOCTOU mount mismatch after `docker run` MUST kill/rm container and fail closed!
                running_state["tamper_mount"] = True
                with self.assertRaises(RuntimeError):
                    session.start_session(case_dir, session="default", url="https://portal.example.org/login")
                self.assertFalse(running_state["up"])
                running_state["tamper_mount"] = False

                recorded_cmds.clear()
                started = session.start_session(
                    case_dir,
                    session="default",
                    url="https://portal.example.org/login",
                    ephemeral=True,
                )
                self.assertTrue(started["ok"])
                pw_path = Path(started["rdp_password_file"])
                secret_val = pw_path.read_text(encoding="ascii").strip()
                run_argv = next(c for c in recorded_cmds if len(c) > 1 and c[1] == "run")
                self.assertNotIn(secret_val, " ".join(run_argv))
                self.assertIn(session.ISOLATED_NETWORK_NAME, run_argv)
                exp_uid, exp_gid = session._effective_browser_ugid()
                self.assertIn(f"HOST_UID={exp_uid}", run_argv)
                self.assertIn(f"HOST_GID={exp_gid}", run_argv)

                # Verify bound session passes strict verification, while cross-port override fails closed!
                bound = session.verify_bound_case_session(case_dir, session="default")
                self.assertEqual(bound["cdp_url"], "http://127.0.0.1:19222")
                with self.assertRaises(PermissionError):
                    session.verify_bound_case_session(case_dir, session="default", expected_cdp_url="http://127.0.0.1:19999")

                stopped = session.stop_session(case_dir, session="default")
                self.assertTrue(stopped["ephemeral_wiped"])
                self.assertFalse(pw_path.exists())
                self.assertEqual((case_dir / "inbox").stat().st_uid, os.getuid())

    def test_ssrf_redirects_declarative_capture_slow_ws_and_zero_overwrite_downloads(self):
        rdp_srv = _MockRdpServer(cc_code=0xD0)
        raw_dcm_a = b"\x00" * 128 + b"DICM" + b"SERIES_A_" + os.urandom(96)
        raw_dcm_b = b"\x00" * 128 + b"DICM" + b"SERIES_B_" + os.urandom(96)
        cdp_srv = _MockCdpServer(browser_ua="Chrome/131.0.6778.204", file_payload=raw_dcm_a)
        redir_cdp_srv = _MockCdpServer(redirect_version_to="http://169.254.169.254/latest/meta-data/")
        spoof_ws_srv = _MockCdpServer(override_ws_port=29999)
        cross_hop_srv = _MockCdpServer(simulate_cross_origin_hop="https://evil.example.net/steal.dcm")
        slow_ws_srv = _MockCdpServer(file_payload=raw_dcm_a, slow_fragment_delay_sec=2.3)

        def _fake_dns(host: str, port: int) -> list[str]:
            if host == "rebind-loopback.example.org":
                return ["127.0.0.1"]
            if host == "rebind-meta.example.org":
                return ["169.254.169.254"]
            return [PUBLIC_TEST_IP]

        try:
            # BLOCKER #4a: Control-plane 3xx redirect & spoofed webSocketDebuggerUrl MUST fail closed!
            self.assertFalse(session.probe_session("127.0.0.1", rdp_srv.port, redir_cdp_srv.base_url)["ok"])
            with self.assertRaises(PermissionError):
                cdp.cdp_http_json(redir_cdp_srv.base_url, "/json/version")
            self.assertFalse(session.probe_session("127.0.0.1", rdp_srv.port, spoof_ws_srv.base_url)["ok"])
            with self.assertRaises(PermissionError):
                cdp.cdp_a11y(spoof_ws_srv.base_url)

            with patch.object(cdp, "_resolve_host_ips", side_effect=_fake_dns):
                prb_ok = session.probe_session("127.0.0.1", rdp_srv.port, cdp_srv.base_url)
                self.assertTrue(prb_ok["ok"])

                # BLOCKER #4b: Pre-request DNS/IP SSRF blocking (loopback, DNS rebind, metadata, file://, control port)
                for forbidden_url in (
                    "http://127.0.0.1:8080/internal",
                    "http://rebind-loopback.example.org/portal",
                    "http://rebind-meta.example.org/portal",
                    "http://169.254.169.254/latest/meta-data/",
                    "http://[::ffff:169.254.169.254]/",
                    "file:///etc/passwd",
                    f"http://127.0.0.1:{cdp_srv.port}/json/version",
                ):
                    with self.assertRaises(PermissionError):
                        cdp.cdp_a11y(cdp_srv.base_url, url=forbidden_url)

                # Isolated tab a11y + password redaction + zero leaked tabs + no raw query in page_origin
                a11y_res = cdp.cdp_a11y(cdp_srv.base_url, url="https://portal.example.org/auth?secret=1", interactive_only=True)
                self.assertNotIn("page_url", a11y_res)
                self.assertEqual(a11y_res["page_origin"], "https://portal.example.org")
                otp_node = next(n for n in a11y_res["nodes"] if "OTP" in n["name"])
                self.assertEqual(otp_node["value"], "[REDACTED]")
                self.assertEqual(list(cdp_srv.tabs.keys()), ["tab-main"])

                # BLOCKER #5: Declarative capture allowlist & zero raw URL/query/value leakage
                cap_res = cdp.cdp_capture(cdp_srv.base_url, duration=0.1, allow_hosts=["portal.example.org"])
                self.assertNotIn("page_url", cap_res)
                cap_txt = json.dumps(cap_res)
                for secret_marker in (
                    "DO_NOT_LEAK_PAGE_QUERY",
                    "fragSecret",
                    "SENSITIVE_RAW_VALUE_DO_NOT_LEAK",
                    "SECRET_SESSION_JWT_999",
                    "custom_Identifier",
                    "99887766",
                    "authSig",
                    "RAW_SECRET_SIG",
                    "rawOtp",
                    "654321",
                    "patient_secret_name",
                    "NEVER_LOG",
                ):
                    self.assertNotIn(secret_marker, cap_txt)
                ep = cap_res["endpoints"][0]
                self.assertEqual(ep["path_template"], "/api/v1/{param}/{id}/studies")
                self.assertEqual(ep["query_keys"], ["<field>", "page"])
                self.assertEqual(ep["query_key_count"], 2)
                self.assertEqual(ep["request_json_keys"], ["<field>", "modality"])
                self.assertIn("<field>", ep["response_json_schema"]["properties"])
                self.assertIn("items", ep["response_json_schema"]["properties"])

                # Explicit --allow-segment & --allow-key preserves declared structural names (still redacting sensitive keys)
                cap_decl = cdp.cdp_capture(
                    cdp_srv.base_url,
                    duration=0.1,
                    allow_segments=["patients"],
                    allow_keys=["study_uid", "authSig"],
                )
                ep_decl = cap_decl["endpoints"][0]
                self.assertIn("authSig[redacted]", ep_decl["query_keys"])

                with tempfile.TemporaryDirectory() as tmp:
                    case_dir = Path(tmp) / "case-dl"

                    # BLOCKER #4c: Existing-tab CDP download installs Fetch.enable & aborts cross-origin redirect hop!
                    with self.assertRaises(PermissionError):
                        download.portal_download(
                            case_dir,
                            "https://portal.example.org/api/v1/studies/export.dcm",
                            cdp_url=cross_hop_srv.base_url,
                            dest="raw",
                        )
                    self.assertIn("tab-main", cross_hop_srv.fetch_enabled_tabs)
                    self.assertIn("pause-redir", cross_hop_srv.fail_requests_received)

                    # BLOCKER #4d: Playwright backend installs `page.route` pre-request same-origin guard!
                    pw_aborted: list[str] = []

                    class _FakeRoute:
                        def __init__(self, url: str):
                            self.request = types.SimpleNamespace(url=url)

                        def continue_(self):
                            return None

                        def abort(self, reason: str):
                            pw_aborted.append(f"{self.request.url}:{reason}")

                    class _FakePage:
                        def __init__(self):
                            self._handler = None

                        def route(self, pattern: str, handler):
                            self._handler = handler

                        def goto(self, url: str, **kwargs):
                            self._handler(_FakeRoute(url))

                        def evaluate(self, script: str, arg: dict):
                            self._handler(_FakeRoute("https://attacker.example.net/leak"))
                            return {"ok": False, "status": 0}

                        def close(self):
                            return None

                    fake_ctx = types.SimpleNamespace(new_page=lambda: _FakePage())
                    fake_browser = types.SimpleNamespace(contexts=[fake_ctx])
                    fake_pw_cm = contextlib.nullcontext(
                        types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=lambda *a, **k: fake_browser))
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
                    self.assertTrue(pw_aborted and "blockedbyclient" in pw_aborted[0])

                    # BLOCKER #8: Slow (>2.0s) fragmented WebSocket download honors full caller timeout!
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
                    self.assertFalse(slow_res["deduplicated"])
                    self.assertEqual(Path(slow_res["saved_path"]).read_bytes(), raw_dcm_a)

                    # BLOCKER #9a: Identical content deduplicates without duplicating file or corrupting manifest
                    dedup_res = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/export.dcm",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="CT_2026",
                        filename="slice_01.dcm",
                    )
                    self.assertTrue(dedup_res["deduplicated"])
                    self.assertEqual(dedup_res["filename"], "slice_01.dcm")

                    # BLOCKER #9b: Different content with colliding filename NEVER overwrites existing slice_01.dcm!
                    cdp_srv.file_payload = raw_dcm_b
                    coll_res = download.portal_download(
                        case_dir,
                        "https://portal.example.org/api/v1/studies/export.dcm",
                        cdp_url=cdp_srv.base_url,
                        dest="raw",
                        subdir="CT_2026",
                        filename="slice_01.dcm",
                    )
                    self.assertFalse(coll_res["deduplicated"])
                    self.assertEqual(coll_res["filename"], "slice_01_1.dcm")
                    self.assertEqual((case_dir / "raw/CT_2026/slice_01.dcm").read_bytes(), raw_dcm_a)
                    self.assertEqual((case_dir / "raw/CT_2026/slice_01_1.dcm").read_bytes(), raw_dcm_b)

                    # BLOCKER #9c: Concurrent downloads serialize cleanly under .manifest.lock without lost entries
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
                    manifest = json.loads(Path(coll_res["manifest_path"]).read_text(encoding="utf-8"))
                    self.assertEqual(len(manifest["items"]), 6)
                    for item in manifest["items"]:
                        on_disk = case_dir / item["rel_path"]
                        self.assertEqual(hashlib.sha256(on_disk.read_bytes()).hexdigest(), item["sha256"])
        finally:
            rdp_srv.close()
            cdp_srv.close()
            redir_cdp_srv.close()
            spoof_ws_srv.close()
            cross_hop_srv.close()
            slow_ws_srv.close()


if __name__ == "__main__":
    unittest.main()
