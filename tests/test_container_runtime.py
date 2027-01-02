import base64, contextlib, hashlib, http.server, io, json, os, socketserver, struct, subprocess, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch

from medcare_engine import cli, container_runtime, plugin_loader, profiles, reconcile
from medcare_engine.viewer import ENGINE_ROOT
import sys

BROWSER_PLUGIN_DIR = str((ENGINE_ROOT / "plugins/browser").resolve())
if BROWSER_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, BROWSER_PLUGIN_DIR)

from medcare_browser_plugin import session

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ContainerRuntimeAndBrowserAuthTests(unittest.TestCase):
    def test_default_medcare_credentials_and_zero_argv_secret_overrides(self):
        xrdp_txt = (ENGINE_ROOT / "plugins/browser/image/xrdp.ini").read_text(encoding="utf-8")
        self.assertIn("username=askmedcare", xrdp_txt)
        df_txt = (ENGINE_ROOT / "plugins/browser/image/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("/home/medcare", df_txt)

        with tempfile.TemporaryDirectory() as tmp:
            case_dir = Path(tmp) / "case-creds"
            captured_argvs: list[list[str]] = []
            running = {"up": False}

            def _fake_docker(cmd, *a, **kw):
                sub = cmd[1] if len(cmd) > 1 else ""
                if sub == "network":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{"Options": {"com.docker.network.bridge.enable_icc": "false"}}]), ""
                    )
                if sub == "run":
                    captured_argvs.append(list(cmd))
                    running["up"] = True
                    return subprocess.CompletedProcess(cmd, 0, "cid123456\n", "")
                if sub == "inspect":
                    if not running["up"]:
                        return subprocess.CompletedProcess(cmd, 1, "", f"no such container: {cmd[-1]}")
                    lay = session.resolve_case_layout(case_dir, create=False)
                    bprof = lay["state_dir"] / "browser-profile/default"
                    pw_f = lay["state_dir"] / "browser-sessions/default/rdp-password"
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        json.dumps([{
                            "State": {"Running": True},
                            "Config": {"Labels": {
                                "medcare.plugin": "browser",
                                "medcare.case_id": lay["case_id"],
                                "medcare.case_sha256": lay["case_sha256"],
                                "medcare.profile_sha256": hashlib.sha256(str(bprof).encode()).hexdigest(),
                                "medcare.session": "default",
                                "medcare.cdp_port": "19222",
                                "medcare.rdp_port": "13389",
                            }},
                            "Mounts": [
                                {"Destination": "/data/profile", "Source": str(bprof)},
                                {"Destination": "/data/inbox", "Source": str(lay["inbox_dir"])},
                                {"Destination": "/data/raw", "Source": str(lay["raw_dir"])},
                                {"Destination": "/run/medcare-browser/rdp-password", "Source": str(pw_f)},
                            ],
                            "NetworkSettings": {"Ports": {
                                "9223/tcp": [{"HostIp": "127.0.0.1", "HostPort": "19222"}],
                                "3389/tcp": [{"HostIp": "127.0.0.1", "HostPort": "13389"}],
                            }},
                        }]),
                        "",
                    )
                if sub == "rm":
                    running["up"] = False
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch("medcare_browser_plugin.session._require_docker_binary", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.shutil.which", return_value="/usr/bin/docker"),
                patch("medcare_browser_plugin.session.subprocess.run", side_effect=_fake_docker),
                patch("medcare_browser_plugin.session.probe_session", return_value={"ok": True, "rdp": {"ok": True}, "cdp": {"ok": True}}),
                patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("MEDCARE_RDP_PASSWORD", None)
                # 1) Default predictable medcare / medcare login
                res_def = session.start_session(case_dir, url="about:blank")
                self.assertEqual(res_def["rdp_username"], "medcare")
                self.assertTrue(res_def["rdp_default_credentials"])
                self.assertEqual(res_def["rdp_password_source"], "default")
                self.assertIn("medcare / medcare", res_def["rdp_login_hint"])
                pw_path = Path(res_def["rdp_password_file"])
                self.assertEqual(pw_path.read_text(encoding="ascii"), "medcare\n")
                self.assertIn("MEDCARE_RDP_PASSWORD_SOURCE=default", " ".join(captured_argvs[-1]))

                # 2) Override via MEDCARE_RDP_PASSWORD (never echoed in argv, session.json, or hint)
                custom_env_pw = "MyOverride#2027"
                with patch.dict(os.environ, {"MEDCARE_RDP_PASSWORD": custom_env_pw}):
                    res_env = session.start_session(case_dir, url="about:blank", recreate=True)
                self.assertFalse(res_env["rdp_default_credentials"])
                self.assertEqual(res_env["rdp_password_source"], "env:MEDCARE_RDP_PASSWORD")
                self.assertEqual(pw_path.read_text(encoding="ascii"), f"{custom_env_pw}\n")
                self.assertNotIn(custom_env_pw, " ".join(captured_argvs[-1]))
                self.assertNotIn(custom_env_pw, json.dumps(res_env))

                # 3) Existing 0600 rdp-password preserved when env var unset
                res_exist = session.start_session(case_dir, url="about:blank", recreate=True)
                self.assertEqual(res_exist["rdp_password_source"], "existing_password_file")
                self.assertEqual(pw_path.read_text(encoding="ascii"), f"{custom_env_pw}\n")

                # 4) --rdp-password-file override + symlink rejection
                ext_pw_file = Path(tmp) / "custom-pass.txt"
                ext_pw_file.write_text("FilePass!88\n", encoding="ascii")
                os.chmod(ext_pw_file, 0o600)
                res_file = session.start_session(case_dir, url="about:blank", rdp_password_file=ext_pw_file, recreate=True)
                self.assertEqual(res_file["rdp_password_source"], "password_file")
                self.assertEqual(pw_path.read_text(encoding="ascii"), "FilePass!88\n")
                self.assertNotIn("FilePass!88", " ".join(captured_argvs[-1]))
                self.assertNotIn("FilePass!88", json.dumps(res_file))

                sym_pw = Path(tmp) / "sym-pass.txt"
                sym_pw.symlink_to(ext_pw_file)
                with self.assertRaises(ValueError):
                    session.read_password_file_nofollow(sym_pw)

                # 5) --random-password opt-in
                res_rand = session.start_session(case_dir, url="about:blank", random_password=True, recreate=True)
                self.assertEqual(res_rand["rdp_password_source"], "random_generated")
                self.assertFalse(res_rand["rdp_default_credentials"])
                self.assertGreaterEqual(len(pw_path.read_text(encoding="ascii").strip()), 16)

    def test_resource_adaptive_profiles_cgroup_parsing_and_in_container_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "dockerenv").write_text("", encoding="utf-8")
            (t / "cpu.max").write_text("400000 100000\n", encoding="utf-8")
            (t / "mem_2g").write_text(str(2 * 1024 ** 3) + "\n", encoding="utf-8")
            (t / "mem_6g").write_text(str(6 * 1024 ** 3) + "\n", encoding="utf-8")
            (t / "meminfo").write_text("MemTotal:       16777216 kB\n", encoding="utf-8")
            (t / "target_core").write_text("core\n", encoding="utf-8")
            (t / "target_aio").write_text("all-in-one\n", encoding="utf-8")

            cm = container_runtime.detect_container_mode(env={}, dockerenv_path=t / "dockerenv", cgroup_path=t / "missing")
            self.assertTrue(cm["in_container"])
            cpu = container_runtime.detect_cpu_limit(host_cpus=16, cgroup_v2_cpu_max=t / "cpu.max")
            self.assertEqual(cpu["effective_cpus"], 4.0)
            self.assertEqual(cpu["source"], "cgroup_v2")

            mem_low = container_runtime.detect_memory_limit(meminfo_path=t / "meminfo", cgroup_v2_mem_max=t / "mem_2g")
            mem_std = container_runtime.detect_memory_limit(meminfo_path=t / "meminfo", cgroup_v2_mem_max=t / "mem_6g")
            shm_low = {"present": True, "path": "/dev/shm", "total_bytes": 256 * 1024 * 1024, "total_mib": 256.0, "avail_mib": 256.0}
            shm_std = {"present": True, "path": "/dev/shm", "total_bytes": 2048 * 1024 * 1024, "total_mib": 2048.0, "avail_mib": 2048.0}
            brw_aio = container_runtime.detect_browser_stack(image_target_path=t / "target_aio", env={}, which_fn=lambda _: "/usr/bin/mock")
            brw_core = container_runtime.detect_browser_stack(image_target_path=t / "target_core", env={}, which_fn=lambda _: "/usr/bin/mock")

            # Low RAM/shm -> lite (reports ON, browser OFF)
            plan_lite = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto"},
                cpu_info=cpu, mem_info=mem_low, shm_info=shm_low, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_lite["selected_profile"], "lite")
            self.assertTrue(plan_lite["services"]["lan_reports"]["enabled"])
            self.assertFalse(plan_lite["services"]["rdp_browser"]["enabled"])
            self.assertIn("< 4.00 GiB", plan_lite["services"]["rdp_browser"]["disabled_reason"])

            # Core image target -> lite even with 6 GiB RAM; forcing MEDCARE_ENABLE_BROWSER=1 fails closed
            plan_core = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_core,
            )
            self.assertEqual(plan_core["selected_profile"], "lite")
            with self.assertRaises(RuntimeError):
                container_runtime.resolve_runtime_plan(
                    env={"MEDCARE_ENABLE_BROWSER": "1"},
                    cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_core,
                )

            # >= 4 GiB RAM & >= 512 MiB /dev/shm on all-in-one -> standard (CDP strictly 127.0.0.1:9223, secret never leaked)
            plan_std = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto", "MEDCARE_RDP_PASSWORD": "HiddenCustomPassword99"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_std["selected_profile"], "standard")
            self.assertTrue(plan_std["services"]["rdp_browser"]["enabled"])
            self.assertEqual(plan_std["services"]["rdp_browser"]["cdp_bind"], "127.0.0.1")
            self.assertEqual(plan_std["services"]["rdp_browser"]["cdp_url"], "http://127.0.0.1:9223")
            banner_std = container_runtime.format_startup_banner(plan_std)
            self.assertNotIn("HiddenCustomPassword99", banner_std)
            self.assertNotIn("HiddenCustomPassword99", json.dumps(plan_std))

            # Remote GPU configured -> full
            plan_full = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto", "MEDCARE_GPU_HOST": "dgx-spark.example.org"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_full["selected_profile"], "full")
            self.assertEqual(plan_full["services"]["remote_gpu"]["ssh_target"], "medcare-gpu@dgx-spark.example.org")

            # Container MEDCARE_PROFILE=standard must not collide with profiles.effective_selector()
            with patch.dict(os.environ, {"MEDCARE_CONTAINER": "1", "MEDCARE_PROFILE": "standard"}):
                self.assertIsNone(profiles.effective_selector())
            with patch.dict(os.environ, {"MEDCARE_CONTAINER": "1", "MEDCARE_PROFILE": "standard", "MEDCARE_PATIENT_PROFILE": "case-beta"}):
                self.assertEqual(profiles.effective_selector(), "case-beta")

            # In-container bound case verification without docker.sock
            case_a = t / "case-a"
            case_b = t / "case-b"
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_a), agent="none", agent_dir="", server_name="medcare"))
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_b), agent="none", agent_dir="", server_name="medcare"))
            status_f = t / "runtime-status.json"
            plan_bound = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "standard", "MEDCARE_CASE_DIR": str(case_a)},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio, state="READY",
            )
            container_runtime.write_runtime_status(status_f, plan_bound)
            orig_read = session._read_in_container_browser_status
            with patch("medcare_browser_plugin.session._read_in_container_browser_status", side_effect=lambda: orig_read(status_f)):
                bound_ok = session.verify_bound_case_session(case_a)
                self.assertEqual(bound_ok["container_name"], "in-container")
                self.assertEqual(bound_ok["cdp_url"], "http://127.0.0.1:9223")
                with self.assertRaises(Exception):
                    session.verify_bound_case_session(case_b, docker_bin="/nonexistent/docker")

    def test_headless_chrome_cjk_layout_and_pdf_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            html_file = t / "sample-paper.html"
            html_file.write_text(
                '<!doctype html><html><head><meta charset="utf-8">'
                '<style>body{-webkit-print-color-adjust:exact;print-color-adjust:exact;}</style></head>'
                '<body><article class="paper"><h1>临床复核简报</h1></article></body></html>',
                encoding="utf-8",
            )

            # Build a pure-stdlib mock headless Chrome script that serves /json/list + CDP WS on --remote-debugging-port
            mock_chrome = t / "mock-chrome"
            mock_chrome.write_text(
                "#!/usr/bin/env python3\n"
                "import base64, hashlib, http.server, json, socketserver, struct, sys, time\n"
                f"WS_GUID = {WS_GUID!r}\n"
                "port = int([a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--remote-debugging-port=')][0])\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    protocol_version = 'HTTP/1.1'\n"
                "    def log_message(self, *a): pass\n"
                "    def do_GET(self):\n"
                "        if self.headers.get('Upgrade', '').lower() == 'websocket':\n"
                "            k = self.headers.get('Sec-WebSocket-Key', '')\n"
                "            acc = base64.b64encode(hashlib.sha1((k + WS_GUID).encode()).digest()).decode()\n"
                "            self.send_response(101); self.send_header('Upgrade', 'websocket'); self.send_header('Connection', 'Upgrade'); self.send_header('Sec-WebSocket-Accept', acc); self.end_headers(); self.wfile.flush()\n"
                "            while True:\n"
                "                hdr = self.rfile.read(2)\n"
                "                if len(hdr) < 2: break\n"
                "                plen = hdr[1] & 0x7f\n"
                "                if plen == 126: plen = struct.unpack('!H', self.rfile.read(2))[0]\n"
                "                elif plen == 127: plen = struct.unpack('!Q', self.rfile.read(8))[0]\n"
                "                mk = self.rfile.read(4); raw = bytearray(self.rfile.read(plen))\n"
                "                for i in range(plen): raw[i] ^= mk[i & 3]\n"
                "                msg = json.loads(raw.decode())\n"
                "                rid, m = msg.get('id'), msg.get('method')\n"
                "                def send(obj):\n"
                "                    b = json.dumps(obj).encode()\n"
                "                    h = bytearray([0x81])\n"
                "                    if len(b) < 126: h.append(len(b))\n"
                "                    else: h.append(126); h.extend(struct.pack('!H', len(b)))\n"
                "                    self.wfile.write(h + b); self.wfile.flush()\n"
                "                if m == 'Page.navigate':\n"
                "                    send({'id': rid, 'result': {'frameId': 'f1'}})\n"
                "                    send({'method': 'Page.loadEventFired', 'params': {'timestamp': 1.0}})\n"
                "                elif m == 'Runtime.evaluate':\n"
                "                    send({'id': rid, 'result': {'result': {'type': 'object', 'value': {'sheets': [], 'iss': []}}}})\n"
                "                elif m == 'Page.printToPDF':\n"
                "                    send({'id': rid, 'result': {'data': base64.b64encode(b'%PDF-1.4\\n%%EOF\\n').decode()}})\n"
                "                else:\n"
                "                    send({'id': rid, 'result': {}})\n"
                "            return\n"
                "        body = json.dumps([{'id': 'p1', 'type': 'page', 'webSocketDebuggerUrl': f'ws://127.0.0.1:{port}/devtools/page/p1'}]).encode()\n"
                "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)\n"
                "class S(socketserver.ThreadingMixIn, http.server.HTTPServer):\n"
                "    daemon_threads = True; allow_reuse_address = True\n"
                "S(('127.0.0.1', port), H).serve_forever()\n",
                encoding="utf-8",
            )
            os.chmod(mock_chrome, 0o700)

            pdf_dir = t / "pdfs"
            with patch.dict(os.environ, {
                "ORCA_CLI_COMMAND": "/nonexistent/orca",
                "MEDCARE_CHROME_BIN": str(mock_chrome),
                "MEDCARE_BROWSER_CJK_BACKEND": "auto",
            }):
                out = reconcile.audit_html_layout(html_file, browser_cjk=True, zero_layer=True, export_pdf_dir=pdf_dir)
            self.assertEqual(out["verdict"], "PASS", out["violations"])
            self.assertEqual(out["browser_cjk_backend"], "headless_chrome")
            self.assertTrue((pdf_dir / "sample-paper.pdf").read_bytes().startswith(b"%PDF-1.4"))


if __name__ == "__main__":
    unittest.main()
