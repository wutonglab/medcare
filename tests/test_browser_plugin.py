import base64, contextlib, hashlib, http.server, io, json, os, socket, socketserver, struct, subprocess, sys, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch

from medcare_engine import cli, plugin_loader, reconcile
from medcare_engine.viewer import ENGINE_ROOT

BROWSER_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/browser").resolve())
if BROWSER_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, BROWSER_PLUGIN_DIR)

import medcare_browser_plugin as browser_plugin
from medcare_browser_plugin import cdp, download, session

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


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
                # TPKT (4B, len=19) + X.224 CC (7B) + RDP_NEG_RSP (8B, SSL=0x01)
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

    def __init__(self, *, browser_ua: str = "Chrome/131.0.6778.204", file_payload: bytes = b"DICM-SYNTHETIC-PAYLOAD"):
        self.browser_ua = browser_ua
        self.file_payload = file_payload
        self.tabs: dict[str, dict] = {
            "tab-main": {
                "id": "tab-main",
                "type": "page",
                "url": "https://portal.example.org/studies",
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
                return f"ws://127.0.0.1:{parent.port}/devtools/page/{tab_id}"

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
                    self._send_json({
                        "Browser": parent.browser_ua,
                        "Protocol-Version": "1.3",
                        "User-Agent": f"Mozilla/5.0 {parent.browser_ua}",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{parent.port}/devtools/browser/mock",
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

            def _ws_send_text(self, obj: dict) -> None:
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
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
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Network.enable":
                        net_enabled = True
                        self._ws_send_text({"id": req_id, "result": {}})
                        if cur_url.startswith("https://portal.example.org"):
                            self._emit_sample_xhr()
                    elif method in ("Network.setBlockedURLs", "Page.enable", "Fetch.continueRequest", "Fetch.failRequest"):
                        self._ws_send_text({"id": req_id, "result": {}})
                    elif method == "Page.navigate":
                        nav_url = str(params.get("url") or "")
                        if fetch_enabled:
                            self._ws_send_text({
                                "method": "Fetch.requestPaused",
                                "params": {"requestId": "pause-1", "request": {"url": nav_url}},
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
                            "studies": [{"count": 4, "ready": True}],
                        })
                        self._ws_send_text({"id": req_id, "result": {"body": body_json, "base64Encoded": False}})
                    elif method == "Runtime.evaluate":
                        expr = str(params.get("expression") or "")
                        if "window.location" in expr:
                            self._ws_send_text({"id": req_id, "result": {"result": {"type": "string", "value": cur_url}}})
                        elif "fetch(" in expr:
                            m_slot = next((p for p in expr.split('"') if p.startswith("__mc_dl_")), "")
                            b64 = base64.b64encode(parent.file_payload).decode("ascii")
                            if "const inlineCap =" in expr:
                                cap_line = [ln for ln in expr.splitlines() if "const inlineCap =" in ln][0]
                                cap_val = int(cap_line.split("=")[1].strip().rstrip(";"))
                            else:
                                cap_val = 3 * 1024 * 1024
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
                            self._ws_send_text({"id": req_id, "result": {"result": {"type": "object", "value": val}}})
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
                            "url": "https://portal.example.org/api/v1/patients/99887766/studies?studyDate=20260501&authSig=RAW_SECRET_SIG",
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
    def test_plugin_discovery_mcp_registration_and_check3_parity(self):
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
            self.assertEqual(set(prb["plugins_active"]), set(browser_plugin.PLUGIN_TOOLS))

    def test_session_security_boundaries_and_ephemeral_lifecycle(self):
        for bad_sess in ("", "../evil", "UpperCase", "-dash", "a" * 33):
            with self.assertRaises(ValueError):
                session.validate_session_id(bad_sess)
        for bad_port in (80, 1023, 65536, True):
            with self.assertRaises(ValueError):
                session.validate_port(bad_port)
        self.assertEqual(session.validate_cdp_bind("127.0.0.1"), "127.0.0.1")
        for bad_bind in ("0.0.0.0", "::", "198.51.100.10"):
            with self.assertRaises(PermissionError):
                session.validate_cdp_bind(bad_bind)
        with self.assertRaises(PermissionError):
            session.validate_proxy_url("http://operator:secret@proxy.example.org:8080")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(ValueError):
                session.resolve_case_layout(ENGINE_ROOT / "inside-engine", create=True)
            with self.assertRaises(ValueError):
                session.resolve_case_layout(f"{tmp}/../escape", create=True)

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
            running_flag = {"up": False}

            def _fake_run(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "inspect":
                    if not running_flag["up"]:
                        return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such container: {cmd[-1]}")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([{"State": {"Running": True}}]), "")
                if subcmd == "run":
                    running_flag["up"] = True
                    return subprocess.CompletedProcess(cmd, 0, "container123456\n", "")
                if subcmd in ("stop", "rm", "exec"):
                    if subcmd == "rm":
                        running_flag["up"] = False
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch("medcare_browser_plugin.session._require_docker_binary", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.shutil.which", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.subprocess.run", side_effect=_fake_run),
                patch("medcare_browser_plugin.session.probe_session", return_value={"ok": True, "rdp": {"ok": True}, "cdp": {"ok": True}}),
            ):
                started = session.start_session(
                    case_dir,
                    session="default",
                    url="https://portal.example.org/login",
                    ephemeral=True,
                )
                self.assertTrue(started["ok"])
                pw_path = Path(started["rdp_password_file"])
                self.assertEqual(pw_path.stat().st_mode & 0o777, 0o600)
                secret_val = pw_path.read_text(encoding="ascii").strip()
                self.assertGreaterEqual(len(secret_val), 16)

                run_argv = next(c for c in recorded_cmds if len(c) > 1 and c[1] == "run")
                joined_argv = " ".join(run_argv)
                self.assertNotIn(secret_val, joined_argv)
                self.assertNotIn(secret_val, json.dumps(started))
                self.assertIn("127.0.0.1:19222:9223", run_argv)
                self.assertIn(f"{pw_path}:/run/medcare-browser/rdp-password:ro", run_argv)

                rewritten_prefs = json.loads((crashed_pref / "Preferences").read_text(encoding="utf-8"))
                self.assertEqual(rewritten_prefs["profile"]["exit_type"], "Normal")

                stopped = session.stop_session(case_dir, session="default")
                self.assertTrue(stopped["ephemeral_wiped"])
                self.assertFalse(pw_path.exists())
                self.assertFalse((case_dir / "state/browser-profile/default").exists())

    def test_rdp_x224_cdp_a11y_capture_scrubbing_ssrf_and_download_cli(self):
        rdp_srv = _MockRdpServer(cc_code=0xD0)
        raw_dcm = b"\x00" * 128 + b"DICM" + os.urandom(180)
        cdp_srv = _MockCdpServer(browser_ua="Chrome/131.0.6778.204", file_payload=raw_dcm)
        headless_srv = _MockCdpServer(browser_ua="HeadlessChrome/131.0.6778.204")
        try:
            prb_ok = session.probe_session("127.0.0.1", rdp_srv.port, cdp_srv.base_url)
            self.assertTrue(prb_ok["ok"])
            self.assertEqual(rdp_srv.received_payloads[0], session.X224_CONNECTION_REQUEST)

            prb_headless = session.probe_session("127.0.0.1", rdp_srv.port, headless_srv.base_url)
            self.assertFalse(prb_headless["ok"])
            self.assertFalse(prb_headless["cdp"]["headed"])

            # SSRF / Metadata / Control-Port / Allowlist blocking
            for forbidden_url in (
                "http://169.254.169.254/latest/meta-data/",
                "http://[::ffff:169.254.169.254]/",
                "http://metadata.google.internal/computeMetadata/v1/",
                "file:///etc/passwd",
                f"http://127.0.0.1:{cdp_srv.port}/json/version",
            ):
                with self.assertRaises(PermissionError):
                    cdp.cdp_a11y(cdp_srv.base_url, url=forbidden_url)
            with self.assertRaises(PermissionError):
                cdp.cdp_a11y(cdp_srv.base_url, url="https://other.example.net", allow_hosts=["portal.example.org"])
            with self.assertRaises(PermissionError):
                cdp.cdp_a11y(cdp_srv.base_url, url="https://blocked.portal.example.org", deny_hosts=["blocked.portal.example.org"])

            # Isolated tab a11y + password redaction + zero leaked tabs
            a11y_res = cdp.cdp_a11y(cdp_srv.base_url, url="https://portal.example.org/auth", interactive_only=True)
            self.assertTrue(a11y_res["ok"])
            self.assertEqual([n["ref"] for n in a11y_res["nodes"]], ["@e1", "@e2", "@e3"])
            otp_node = next(n for n in a11y_res["nodes"] if "OTP" in n["name"])
            self.assertEqual(otp_node["value"], "[REDACTED]")
            self.assertEqual(list(cdp_srv.tabs.keys()), ["tab-main"])

            # Capture endpoint normalization + 100% raw value scrubbing
            cap_res = cdp.cdp_capture(cdp_srv.base_url, duration=0.1, allow_hosts=["portal.example.org"])
            cap_txt = json.dumps(cap_res)
            for secret_marker in ("SENSITIVE_RAW_VALUE_DO_NOT_LEAK", "SECRET_SESSION_JWT_999", "99887766", "RAW_SECRET_SIG", "654321", "NEVER_LOG"):
                self.assertNotIn(secret_marker, cap_txt)
            self.assertEqual(cap_res["endpoints_count"], 1)
            ep = cap_res["endpoints"][0]
            self.assertEqual(ep["path_template"], "/api/v1/patients/{param}/studies")
            self.assertEqual(ep["query_keys"], ["authSig", "studyDate"])
            self.assertEqual(ep["request_json_keys"], ["modality", "rawOtp"])
            self.assertEqual(ep["response_json_schema"]["properties"]["token"], {"type": "string"})

            # Same-origin segmented CDP download + path traversal blocking + CLI wiring
            with tempfile.TemporaryDirectory() as tmp:
                case_dir = Path(tmp) / "case-dl"
                for bad_fn in ("../escape.dcm", "../../etc/passwd", "/abs.dcm", ".hidden"):
                    with self.assertRaises(ValueError):
                        download.portal_download(case_dir, "https://portal.example.org/f.dcm", cdp_url=cdp_srv.base_url, filename=bad_fn)
                with self.assertRaises(ValueError):
                    download.portal_download(case_dir, "https://portal.example.org/f.dcm", cdp_url=cdp_srv.base_url, dest="raw", subdir="../bad")

                with patch.object(download, "CHUNK_RAW_BYTES", 64):
                    out_buf = io.StringIO()
                    with contextlib.redirect_stdout(out_buf):
                        cli.main([
                            "portal", "download", str(case_dir),
                            "--cdp-url", cdp_srv.base_url,
                            "--target-url", "https://portal.example.org/api/v1/studies/export.dcm",
                            "--dest", "raw",
                            "--subdir", "CT_2026",
                            "--filename", "slice_01.dcm",
                        ])
                dl_res = json.loads(out_buf.getvalue())
                self.assertTrue(dl_res["ok"])
                exp_sha = hashlib.sha256(raw_dcm).hexdigest()
                self.assertEqual(dl_res["sha256"], exp_sha)
                saved_f = Path(dl_res["saved_path"])
                self.assertEqual(saved_f.read_bytes(), raw_dcm)
                manifest = json.loads(Path(dl_res["manifest_path"]).read_text(encoding="utf-8"))
                self.assertEqual(manifest["items"][0]["sha256"], exp_sha)

                prb_buf = io.StringIO()
                with contextlib.redirect_stdout(prb_buf):
                    cli.main(["portal", "probe", "--rdp-host", "127.0.0.1", "--rdp-port", str(rdp_srv.port), "--cdp-url", cdp_srv.base_url])
                self.assertTrue(json.loads(prb_buf.getvalue())["ok"])

                hints = download.agent_browser_hints(cdp_srv.base_url, session_name="recon_01", target_url="https://portal.example.org")
                self.assertEqual(hints["pinned_version"], "v0.45.1")
                self.assertIn("--pin-tab tab new", hints["open_isolated_pinned_tab"])
                self.assertEqual(len(hints["two_step_close"]), 2)
        finally:
            rdp_srv.close()
            cdp_srv.close()
            headless_srv.close()


if __name__ == "__main__":
    unittest.main()
