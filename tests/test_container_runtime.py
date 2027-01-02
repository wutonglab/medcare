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
            captured_envs: list[dict[str, str] | None] = []
            active_rdp_bind = {"ip": "127.0.0.1"}
            running = {"up": False}

            def _fake_docker(cmd, *a, **kw):
                captured_envs.append(kw.get("env"))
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
                                "3389/tcp": [{"HostIp": active_rdp_bind["ip"], "HostPort": "13389"}],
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
                # 1) Default medcare/medcare allowed on loopback ONLY; refused on non-loopback
                for non_lb in ("0.0.0.0", "::", "198.51.100.25"):
                    with self.assertRaises(PermissionError):
                        session.start_session(case_dir, url="about:blank", rdp_bind=non_lb)
                res_def = session.start_session(case_dir, url="about:blank")
                self.assertEqual(res_def["rdp_username"], "medcare")
                self.assertTrue(res_def["rdp_default_credentials"])
                self.assertEqual(res_def["rdp_password_source"], "default")
                self.assertIn("medcare / medcare", res_def["rdp_login_hint"])
                pw_path = Path(res_def["rdp_password_file"])
                self.assertEqual(pw_path.read_text(encoding="ascii"), "medcare\n")
                self.assertIn("MEDCARE_RDP_PASSWORD_SOURCE=default", " ".join(captured_argvs[-1]))
                # Existing 'medcare' preset file or explicit 'medcare' env also refused on non-loopback
                with self.assertRaises(PermissionError):
                    session.start_session(case_dir, url="about:blank", rdp_bind="0.0.0.0", recreate=True)
                with patch.dict(os.environ, {"MEDCARE_RDP_PASSWORD": "medcare"}):
                    with self.assertRaises(PermissionError):
                        session.start_session(case_dir, url="about:blank", rdp_bind="198.51.100.25", recreate=True)

                # 2) 6-8 char VncAuth validation (reject <6, >8, whitespace)
                for bad_pw in ("Abc!2", "TooLong99", "MyOverride#2027", "Abc 123"):
                    with self.assertRaises(ValueError) as cm_pw:
                        session.validate_rdp_password(bad_pw)
                    self.assertIn("VncAuth", str(cm_pw.exception))

                # 3) Override via MEDCARE_RDP_PASSWORD (6-8 chars; stripped from ALL child Docker CLI envs!)
                custom_env_pw = "Sec#2027"
                captured_envs.clear()
                with patch.dict(os.environ, {"MEDCARE_RDP_PASSWORD": custom_env_pw}):
                    res_env = session.start_session(case_dir, url="about:blank", recreate=True)
                    session.status_sessions(case_dir)
                self.assertFalse(res_env["rdp_default_credentials"])
                self.assertEqual(res_env["rdp_password_source"], "env:MEDCARE_RDP_PASSWORD")
                self.assertEqual(pw_path.read_text(encoding="ascii"), f"{custom_env_pw}\n")
                self.assertNotIn(custom_env_pw, " ".join(captured_argvs[-1]))
                self.assertNotIn(custom_env_pw, json.dumps(res_env))
                self.assertTrue(captured_envs)
                for child_env in captured_envs:
                    self.assertIsNotNone(child_env)
                    self.assertNotIn("MEDCARE_RDP_PASSWORD", child_env)

                # 4) Existing 0600 6-8 char rdp-password preserved & allowed on non-loopback
                active_rdp_bind["ip"] = "198.51.100.25"
                res_exist = session.start_session(case_dir, url="about:blank", rdp_bind="198.51.100.25", recreate=True)
                self.assertEqual(res_exist["rdp_password_source"], "existing_password_file")
                self.assertEqual(pw_path.read_text(encoding="ascii"), f"{custom_env_pw}\n")
                active_rdp_bind["ip"] = "127.0.0.1"

                # 5) --rdp-password-file override (6-8 chars, 0600) + symlink/mode rejection
                ext_pw_file = Path(tmp) / "custom-pass.txt"
                ext_pw_file.write_text("File!88\n", encoding="ascii")
                os.chmod(ext_pw_file, 0o644)
                with self.assertRaises(PermissionError):
                    session.read_password_file_nofollow(ext_pw_file)
                os.chmod(ext_pw_file, 0o600)
                res_file = session.start_session(case_dir, url="about:blank", rdp_password_file=ext_pw_file, recreate=True)
                self.assertEqual(res_file["rdp_password_source"], "password_file")
                self.assertEqual(pw_path.read_text(encoding="ascii"), "File!88\n")
                self.assertNotIn("File!88", " ".join(captured_argvs[-1]))
                self.assertNotIn("File!88", json.dumps(res_file))

                sym_pw = Path(tmp) / "sym-pass.txt"
                sym_pw.symlink_to(ext_pw_file)
                with self.assertRaises(ValueError):
                    session.read_password_file_nofollow(sym_pw)

                # 6) --random-password generates exact 8-char VncAuth-compatible secret
                res_rand = session.start_session(case_dir, url="about:blank", random_password=True, recreate=True)
                self.assertEqual(res_rand["rdp_password_source"], "random_generated")
                self.assertFalse(res_rand["rdp_default_credentials"])
                gen_pw = pw_path.read_text(encoding="ascii").strip()
                self.assertEqual(len(gen_pw), 8)
                self.assertRegex(gen_pw, session.RDP_PASSWORD_RE)

                # 7) Legacy >8-char 0600 rdp-password on disk requires --reuse-password (backward-compat preserved)
                legacy_pw = "Legacy24CharSecret_AbCdEf"
                pw_path.write_text(f"{legacy_pw}\n", encoding="ascii")
                os.chmod(pw_path, 0o600)
                with self.assertRaises(ValueError):
                    session.start_session(case_dir, url="about:blank", recreate=True)
                res_legacy = session.start_session(case_dir, url="about:blank", reuse_password=True, recreate=True)
                self.assertEqual(res_legacy["rdp_password_source"], "existing_password_file")
                self.assertEqual(pw_path.read_text(encoding="ascii"), f"{legacy_pw}\n")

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

            # Low RAM/shm -> lite (reports ON, browser OFF) even with retained non-loopback MEDCARE_RDP_BIND & no password
            plan_lite = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto", "MEDCARE_RDP_BIND": "192.0.2.10"},
                cpu_info=cpu, mem_info=mem_low, shm_info=shm_low, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_lite["selected_profile"], "lite")
            self.assertTrue(plan_lite["services"]["lan_reports"]["enabled"])
            self.assertFalse(plan_lite["services"]["rdp_browser"]["enabled"])
            self.assertIsNone(plan_lite["services"]["rdp_browser"]["rdp_password_source"])
            self.assertIn("< 4.00 GiB", plan_lite["services"]["rdp_browser"]["disabled_reason"])

            # Core image target -> lite even with 6 GiB RAM & non-loopback RDP bind; forcing MEDCARE_ENABLE_BROWSER=1 fails closed
            plan_core = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "auto", "MEDCARE_RDP_BIND": "0.0.0.0"},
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
                env={"MEDCARE_PROFILE": "auto", "MEDCARE_RDP_PASSWORD": "Hide#99"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_std["selected_profile"], "standard")
            self.assertTrue(plan_std["services"]["rdp_browser"]["enabled"])
            self.assertEqual(plan_std["services"]["rdp_browser"]["cdp_bind"], "127.0.0.1")
            self.assertEqual(plan_std["services"]["rdp_browser"]["cdp_url"], "http://127.0.0.1:9223")
            banner_std = container_runtime.format_startup_banner(plan_std)
            self.assertNotIn("Hide#99", banner_std)
            self.assertNotIn("Hide#99", json.dumps(plan_std))

            # Unmanaged default 'medcare' preset refused without BOTH loopback MEDCARE_RDP_BIND AND MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD=1
            for bad_default_env in (
                {"MEDCARE_PROFILE": "standard"},
                {"MEDCARE_PROFILE": "standard", "MEDCARE_RDP_BIND": "127.0.0.1"},
                {"MEDCARE_PROFILE": "standard", "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
                {"MEDCARE_PROFILE": "standard", "MEDCARE_RDP_BIND": "0.0.0.0", "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
                {"MEDCARE_PROFILE": "standard", "MEDCARE_RDP_BIND": "192.0.2.10", "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
            ):
                with self.assertRaises(PermissionError):
                    container_runtime.resolve_runtime_plan(
                        env=bad_default_env,
                        cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
                    )
            plan_compose = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "standard", "MEDCARE_RDP_BIND": "127.0.0.1", "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
            )
            self.assertTrue(plan_compose["services"]["rdp_browser"]["rdp_default_credentials"])

            # Canonical /run/medcare-browser/rdp-password mount detected cleanly even on non-loopback bind
            mount_pw = t / "mounted-rdp-pass"
            mount_pw.write_text("Cust#88\n", encoding="ascii")
            os.chmod(mount_pw, 0o600)
            plan_mounted = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "standard", "MEDCARE_RDP_BIND": "192.0.2.10"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
                default_mount_pass_file=mount_pw,
            )
            self.assertEqual(plan_mounted["services"]["rdp_browser"]["rdp_password_source"], "password_file")
            self.assertFalse(plan_mounted["services"]["rdp_browser"]["rdp_default_credentials"])

            # Entrypoint fail-closed validation, sentinel MEDCARE_XDG_RUNTIME_DIR protection, and lite startup
            ep_script = str((ENGINE_ROOT / "scripts/container-entrypoint.sh").resolve())
            mock_bin = t / "mock-bin"
            mock_bin.mkdir(mode=0o700)
            for bname in ("Xvnc", "xrdp", "openbox", "google-chrome-stable"):
                bp = mock_bin / bname
                bp.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                os.chmod(bp, 0o700)
            sentinel_xdg = t / "sentinel-xdg"
            sentinel_xdg.mkdir(mode=0o700)
            sentinel_file = sentinel_xdg / "keep-case-data.txt"
            sentinel_file.write_text("must-survive\n", encoding="utf-8")
            empty_pw = t / "empty-pw"
            empty_pw.write_text("", encoding="ascii")
            os.chmod(empty_pw, 0o600)
            perm_pw = t / "perm-pw"
            perm_pw.write_text("Sec#2027\n", encoding="ascii")
            os.chmod(perm_pw, 0o644)
            long_pw = t / "long-pw"
            long_pw.write_text("TooLongPass99\n", encoding="ascii")
            os.chmod(long_pw, 0o600)
            valid_pw = t / "valid-pw"
            valid_pw.write_text("Sec#2027\n", encoding="ascii")
            os.chmod(valid_pw, 0o600)
            sym_ep = t / "sym-pw"
            sym_ep.symlink_to(valid_pw)
            ep_status_file = t / "ep-run/runtime-status.json"
            base_ep_env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(t / "ep-home"),
                "MEDCARE_PYTHON": sys.executable,
                "PYTHONPATH": str((ENGINE_ROOT / "src").resolve()),
                "MEDCARE_IMAGE_TARGET": "all-in-one",
                "MEDCARE_PROFILE": "standard",
                "MEDCARE_CASES_DIR": str(t / "ep-cases"),
                "MEDCARE_REPORTS_DIR": str(t / "ep-reports"),
                "MEDCARE_RUN_DIR": str(t / "ep-run"),
                "MEDCARE_LOG_DIR": str(t / "ep-logs"),
                "MEDCARE_RUNTIME_STATUS": str(ep_status_file),
                "MEDCARE_XDG_RUNTIME_DIR": str(sentinel_xdg),
                "MEDCARE_GPU_PROBE": "0",
            }
            for bad_ep_overrides in (
                {},
                {"MEDCARE_RDP_BIND": "127.0.0.1"},
                {"MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
                {"MEDCARE_RDP_BIND": "192.0.2.10", "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1"},
                {"RDP_PASS_FILE": str(t / "does-not-exist")},
                {"RDP_PASS_FILE": str(empty_pw)},
                {"RDP_PASS_FILE": str(perm_pw)},
                {"RDP_PASS_FILE": str(long_pw)},
                {"RDP_PASS_FILE": str(sym_ep)},
                {"RDP_PASS_FILE": str(t)},
                {"MEDCARE_RDP_PASSWORD": "TooLongPassword99"},
                {"MEDCARE_RDP_BIND": "0.0.0.0"},
            ):
                ep_res = subprocess.run(
                    ["bash", ep_script, "serve-container"],
                    env={**base_ep_env, **bad_ep_overrides},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(ep_res.returncode, 2, f"expected exit 2 for {bad_ep_overrides}: {ep_res.stderr}")
                self.assertFalse(ep_status_file.exists())
                self.assertEqual(sentinel_file.read_text(encoding="utf-8"), "must-survive\n")

            # Browser-disabled / lite startup with retained non-loopback MEDCARE_RDP_BIND & no password starts cleanly & preserves sentinel dir
            import signal, socket, time, urllib.request
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ep:
                s_ep.bind(("127.0.0.1", 0))
                rep_port = s_ep.getsockname()[1]
            lite_proc = subprocess.Popen(
                ["bash", ep_script, "serve-container"],
                env={
                    **base_ep_env,
                    "MEDCARE_PROFILE": "auto",
                    "MEDCARE_ENABLE_BROWSER": "0",
                    "MEDCARE_RDP_BIND": "192.0.2.10",
                    "MEDCARE_LAN_REPORTS_BIND": "127.0.0.1",
                    "MEDCARE_LAN_REPORTS_PORT": str(rep_port),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8.0
                ready_ok = False
                while time.monotonic() < deadline:
                    if ep_status_file.is_file():
                        st_lite = json.loads(ep_status_file.read_text(encoding="utf-8"))
                        if st_lite.get("state") == "READY":
                            ready_ok = True
                            break
                    time.sleep(0.1)
                self.assertTrue(ready_ok, "lite container entrypoint did not reach READY")
                with urllib.request.urlopen(f"http://127.0.0.1:{rep_port}/", timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
                    root_portal = resp.read().decode("utf-8")
                self.assertIn("<!-- medcare-portal-index:generated -->", root_portal)
                self.assertFalse((t / "ep-reports/index.html").exists())
                self.assertEqual((t / "ep-run/portal/index.html").stat().st_uid, os.geteuid())
                lite_proc.send_signal(signal.SIGTERM)
                rc_lite = lite_proc.wait(timeout=8.0)
                self.assertEqual(rc_lite, 0)
            finally:
                if lite_proc.poll() is None:
                    lite_proc.kill()
                    lite_proc.wait(timeout=3.0)
                if lite_proc.stdout:
                    lite_proc.stdout.close()
                if lite_proc.stderr:
                    lite_proc.stderr.close()
            self.assertEqual(json.loads(ep_status_file.read_text(encoding="utf-8"))["state"], "STOPPED")
            self.assertEqual(sentinel_file.read_text(encoding="utf-8"), "must-survive\n")

            # Non-MedCare custom index.html is preserved (non-fatal auto-index skip) and served on '/'
            custom_landing = "<!doctype html><html><body>Custom Operator Landing</body></html>\n"
            (t / "ep-reports/index.html").write_text(custom_landing, encoding="utf-8")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ep2:
                s_ep2.bind(("127.0.0.1", 0))
                rep_port2 = s_ep2.getsockname()[1]
            custom_proc = subprocess.Popen(
                ["bash", ep_script, "serve-container"],
                env={
                    **base_ep_env,
                    "MEDCARE_PROFILE": "lite",
                    "MEDCARE_ENABLE_BROWSER": "0",
                    "MEDCARE_LAN_REPORTS_BIND": "127.0.0.1",
                    "MEDCARE_LAN_REPORTS_PORT": str(rep_port2),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline2 = time.monotonic() + 8.0
                while time.monotonic() < deadline2:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{rep_port2}/", timeout=1.0) as resp2:
                            if resp2.status == 200:
                                self.assertEqual(resp2.read().decode("utf-8"), custom_landing)
                                break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("custom index.html container entrypoint did not serve /")
                custom_proc.send_signal(signal.SIGTERM)
                self.assertEqual(custom_proc.wait(timeout=8.0), 0)
            finally:
                if custom_proc.poll() is None:
                    custom_proc.kill()
                    custom_proc.wait(timeout=3.0)
                if custom_proc.stdout:
                    custom_proc.stdout.close()
                if custom_proc.stderr:
                    custom_proc.stderr.close()
            self.assertEqual((t / "ep-reports/index.html").read_text(encoding="utf-8"), custom_landing)

            # Explicit missing MEDCARE_REPORTS_MANIFEST logs configuration warning and does NOT silently generate discovery index.html
            miss_rep_dir = t / "ep-missing-mf-reports"
            miss_rep_dir.mkdir(mode=0o700)
            (miss_rep_dir / "01-discoverable.html").write_text("<title>Should Not Auto-Discover</title>", encoding="utf-8")
            missing_mf_path = str(miss_rep_dir / "missing-manifest.json")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ep3:
                s_ep3.bind(("127.0.0.1", 0))
                rep_port3 = s_ep3.getsockname()[1]
            miss_proc = subprocess.Popen(
                ["bash", ep_script, "serve-container"],
                env={
                    **base_ep_env,
                    "MEDCARE_REPORTS_DIR": str(miss_rep_dir),
                    "MEDCARE_REPORTS_MANIFEST": missing_mf_path,
                    "MEDCARE_PROFILE": "lite",
                    "MEDCARE_ENABLE_BROWSER": "0",
                    "MEDCARE_LAN_REPORTS_BIND": "127.0.0.1",
                    "MEDCARE_LAN_REPORTS_PORT": str(rep_port3),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline3 = time.monotonic() + 8.0
                while time.monotonic() < deadline3:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{rep_port3}/", timeout=1.0) as resp3:
                            if resp3.status == 200:
                                fallback_body = resp3.read().decode("utf-8")
                                self.assertIn("MedCare LAN Reports", fallback_body)
                                break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("missing-manifest container entrypoint did not serve fallback /")
                self.assertFalse((miss_rep_dir / "index.html").exists())
                miss_proc.send_signal(signal.SIGTERM)
                _, miss_err = miss_proc.communicate(timeout=8.0)
                self.assertEqual(miss_proc.returncode, 0)
                self.assertIn("MEDCARE_REPORTS_MANIFEST=", miss_err)
                self.assertIn("missing-manifest.json", miss_err)
            finally:
                if miss_proc.poll() is None:
                    miss_proc.kill()
                    miss_proc.wait(timeout=3.0)
                if miss_proc.stdout:
                    miss_proc.stdout.close()
                if miss_proc.stderr:
                    miss_proc.stderr.close()

            # Read-only / non-writable reports mounts (both empty and populated) start cleanly and serve v2 portal from runtime portal_dir without touching ro_rep_dir
            ro_rep_dir = t / "ep-ro-reports"
            ro_rep_dir.mkdir(mode=0o555)
            os.chmod(ro_rep_dir, 0o555)
            self.addCleanup(lambda: os.chmod(ro_rep_dir, 0o700) if ro_rep_dir.exists() else None)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ep4:
                s_ep4.bind(("127.0.0.1", 0))
                rep_port4 = s_ep4.getsockname()[1]
            ro_proc = subprocess.Popen(
                ["bash", ep_script, "serve-container"],
                env={
                    **base_ep_env,
                    "MEDCARE_REPORTS_DIR": str(ro_rep_dir),
                    "MEDCARE_PROFILE": "lite",
                    "MEDCARE_ENABLE_BROWSER": "0",
                    "MEDCARE_LAN_REPORTS_BIND": "127.0.0.1",
                    "MEDCARE_LAN_REPORTS_PORT": str(rep_port4),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline4 = time.monotonic() + 8.0
                while time.monotonic() < deadline4:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{rep_port4}/", timeout=1.0) as resp4:
                            if resp4.status == 200:
                                self.assertIn("<!-- medcare-portal-index:generated -->", resp4.read().decode("utf-8"))
                                break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("read-only empty reports dir container entrypoint did not serve /")
                self.assertEqual(list(ro_rep_dir.iterdir()), [])
                ro_proc.send_signal(signal.SIGTERM)
                self.assertEqual(ro_proc.wait(timeout=8.0), 0)
            finally:
                if ro_proc.poll() is None:
                    ro_proc.kill()
                    ro_proc.wait(timeout=3.0)
                if ro_proc.stdout:
                    ro_proc.stdout.close()
                if ro_proc.stderr:
                    ro_proc.stderr.close()

            # Remote GPU configured -> full
            plan_full = container_runtime.resolve_runtime_plan(
                env={
                    "MEDCARE_PROFILE": "auto",
                    "MEDCARE_GPU_HOST": "dgx-spark.example.org",
                    "MEDCARE_RDP_BIND": "127.0.0.1",
                    "MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD": "1",
                },
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
            )
            self.assertEqual(plan_full["selected_profile"], "full")
            self.assertEqual(plan_full["services"]["remote_gpu"]["ssh_target"], "medcare-gpu@dgx-spark.example.org")

            # Container MEDCARE_PROFILE=standard must not collide with profiles.effective_selector()
            with patch.dict(os.environ, {"MEDCARE_CONTAINER": "1", "MEDCARE_PROFILE": "standard"}):
                self.assertIsNone(profiles.effective_selector())
            with patch.dict(os.environ, {"MEDCARE_CONTAINER": "1", "MEDCARE_PROFILE": "standard", "MEDCARE_PATIENT_PROFILE": "case-beta"}):
                self.assertEqual(profiles.effective_selector(), "case-beta")

            # In-container bound case verification without docker.sock & persisted runtime-status.json read via `medcare runtime`
            case_a = t / "case-a"
            case_b = t / "case-b"
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_a), agent="none", agent_dir="", server_name="medcare"))
            cli.cmd_up(cli.argparse.Namespace(patient_dir=str(case_b), agent="none", agent_dir="", server_name="medcare"))
            status_f = t / "runtime-status.json"
            plan_bound = container_runtime.resolve_runtime_plan(
                env={"MEDCARE_PROFILE": "standard", "MEDCARE_CASE_DIR": str(case_a), "MEDCARE_RDP_BIND": "192.0.2.10"},
                cpu_info=cpu, mem_info=mem_std, shm_info=shm_std, container_info=cm, browser_info=brw_aio,
                state="READY", default_mount_pass_file=mount_pw,
            )
            container_runtime.write_runtime_status(status_f, plan_bound)
            with patch.dict(
                os.environ,
                {"MEDCARE_CONTAINER": "1", "MEDCARE_RDP_BIND": "192.0.2.10", "MEDCARE_RUNTIME_STATUS": str(status_f)},
                clear=False,
            ):
                os.environ.pop("MEDCARE_RDP_PASSWORD_SOURCE", None)
                os.environ.pop("MEDCARE_RDP_PASSWORD", None)
                buf_rt = io.StringIO()
                with contextlib.redirect_stdout(buf_rt):
                    cli.main(["runtime", "--json"])
                loaded_rt = json.loads(buf_rt.getvalue())
                self.assertEqual(loaded_rt["state"], "READY")
                self.assertEqual(loaded_rt["services"]["rdp_browser"]["rdp_password_source"], "password_file")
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
            # and writes a scratch marker into its TMPDIR to verify TemporaryDirectory scoping.
            caller_tmp = t / "caller-tmp"
            caller_tmp.mkdir(mode=0o700)
            mock_chrome = t / "mock-chrome"
            mock_chrome.write_text(
                "#!/usr/bin/env python3\n"
                "import base64, hashlib, http.server, json, os, pathlib, socketserver, struct, sys\n"
                "pathlib.Path(os.environ['TMPDIR'], '.org.chromium.Chromium.scratch').mkdir(exist_ok=True)\n"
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
                "TMPDIR": str(caller_tmp),
            }):
                out = reconcile.audit_html_layout(html_file, browser_cjk=True, zero_layer=True, export_pdf_dir=pdf_dir)
            self.assertEqual(out["verdict"], "PASS", out["violations"])
            self.assertEqual(out["browser_cjk_backend"], "headless_chrome")
            self.assertTrue((pdf_dir / "sample-paper.pdf").read_bytes().startswith(b"%PDF-1.4"))
            self.assertEqual(list(caller_tmp.iterdir()), [])

    def test_container_key_hygiene_skill_mirror_and_release_workflow_invariants(self):
        import configparser, textwrap

        df_txt = (ENGINE_ROOT / "Dockerfile").read_text(encoding="utf-8")
        core_stage, aio_stage = df_txt.split("FROM core AS all-in-one", 1)
        self.assertIn("COPY .devin/skills /opt/medcare/.devin/skills", core_stage)
        self.assertIn("/opt/medcare/.devin", core_stage)
        self.assertNotIn("xrdp-keygen", df_txt)
        self.assertNotIn("xrdp-keygen", (ENGINE_ROOT / "plugins/browser/image/Dockerfile").read_text(encoding="utf-8"))
        for scrubbed in (
            "/etc/xrdp/rsakeys.ini",
            "/etc/xrdp/key.pem",
            "/etc/xrdp/cert.pem",
            "/etc/ssl/private/ssl-cert-snakeoil.key",
            "/etc/ssl/certs/ssl-cert-snakeoil.pem",
        ):
            self.assertIn(scrubbed, aio_stage)

        xrdp_cfg = configparser.ConfigParser()
        xrdp_cfg.read_string((ENGINE_ROOT / "plugins/browser/image/xrdp.ini").read_text(encoding="utf-8"))
        self.assertEqual(xrdp_cfg.get("Globals", "certificate"), "/run/medcare/xrdp/cert.pem")
        self.assertEqual(xrdp_cfg.get("Globals", "key_file"), "/run/medcare/xrdp/key.pem")

        for rel_ep in ("scripts/container-entrypoint.sh", "plugins/browser/image/entrypoint.sh"):
            ep_p = ENGINE_ROOT / rel_ep
            ep_txt = ep_p.read_text(encoding="utf-8")
            self.assertEqual(subprocess.run(["bash", "-n", str(ep_p)], capture_output=True).returncode, 0)
            self.assertIn('XRDP_RUNTIME_DIR="/run/medcare/xrdp"', ep_txt)
            self.assertIn("xrdp-keygen", ep_txt)
            self.assertIn('"key.pem", 0o600', ep_txt)
            self.assertIn('"rsakeys.ini", 0o600', ep_txt)
            self.assertNotIn("snakeoil", ep_txt)

        wf_txt = (ENGINE_ROOT / ".github/workflows/release-container.yml").read_text(encoding="utf-8")
        for req_line in (
            "group: release-container",
            "cancel-in-progress: false",
            "required: true",
            "ref: ${{ github.sha }}",
            "ref: refs/tags/${{ steps.preflight.outputs.tag }}",
            "id: promote-latest",
            "if: github.event_name == 'push' && steps.meta.outputs.is_stable == 'true'",
            "BUILT_SHA: ${{ github.sha }}",
            'docker buildx imagetools create -t "${GHCR_REPO}:core" "${GHCR_REPO}@${CORE_DIGEST}"',
            'docker buildx imagetools create -t "${GHCR_REPO}:latest" "${GHCR_REPO}@${AIO_DIGEST}"',
        ):
            self.assertIn(req_line, wf_txt)
        self.assertNotIn('default: "main"', wf_txt)

        run_blocks: list[str] = []
        lines = wf_txt.splitlines()
        idx = 0
        while idx < len(lines):
            stripped = lines[idx].lstrip(" ")
            indent = len(lines[idx]) - len(stripped)
            if stripped == "run: |":
                body: list[str] = []
                idx += 1
                while idx < len(lines):
                    cur = lines[idx]
                    if cur.strip() and (len(cur) - len(cur.lstrip(" "))) <= indent:
                        break
                    body.append(cur)
                    idx += 1
                run_blocks.append(textwrap.dedent("\n".join(body)))
                continue
            idx += 1
        self.assertEqual(len(run_blocks), 3)
        preflight_sh, meta_sh, promote_sh = run_blocks
        strict_stable_re = r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
        strict_full_re = (
            r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
            r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
            r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
        )
        for blk in run_blocks:
            self.assertIn(strict_stable_re, blk)
            self.assertIn(strict_full_re, blk)
            self.assertNotIn("${{", blk)

        with tempfile.TemporaryDirectory() as tmp:
            import shutil

            t = Path(tmp)
            real_git = shutil.which("git")
            self.assertIsNotNone(real_git)
            bin_d = t / "bin"
            bin_d.mkdir(mode=0o700)
            (bin_d / "gh").write_text('#!/usr/bin/env bash\n[[ "$*" != *"tags/v9.9.9" ]] && exit 0 || exit 1\n', encoding="utf-8")
            docker_log = t / "imagetools.log"
            (bin_d / "docker").write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{docker_log}"\n', encoding="utf-8")
            os.chmod(bin_d / "gh", 0o700)
            os.chmod(bin_d / "docker", 0o700)

            repo = t / "repo"
            origin = t / "origin.git"
            subprocess.run([real_git, "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run([real_git, "init", str(repo)], check=True, capture_output=True)
            (repo / "pyproject.toml").write_text('[project]\nname = "medcare"\nversion = "2.2.0"\n', encoding="utf-8")
            subprocess.run([real_git, "-C", str(repo), "add", "pyproject.toml"], check=True, capture_output=True)
            subprocess.run(
                [real_git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-m", "init"],
                check=True, capture_output=True,
            )
            head_sha = subprocess.check_output([real_git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            max_rc_tag = "v2.2.0-" + ("r" * 113)
            self.assertEqual(len(max_rc_tag), 120)
            subprocess.run(
                [real_git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org", "tag", "-a", "v2.2.0", "-m", "v2.2.0"],
                check=True, capture_output=True,
            )
            for tg in ("v2.2.0-rc.1", "v2.2.0-alpha.0", "v2.2.0-0a", max_rc_tag, "v2.3.0-rc.1"):
                subprocess.run([real_git, "-C", str(repo), "tag", tg], check=True, capture_output=True)
            subprocess.run([real_git, "-C", str(repo), "remote", "add", "origin", str(origin)], check=True, capture_output=True)
            subprocess.run([real_git, "-C", str(repo), "push", "--tags", "origin", "HEAD:main"], check=True, capture_output=True)

            base_env = {"PATH": f"{bin_d}:{os.environ.get('PATH', '/usr/bin:/bin')}", "REPO_SLUG": "wutonglab/medcare", "GH_TOKEN": "tok", "DH_USERNAME": "", "DH_TOKEN": ""}
            rejected_tags = (
                "main",
                "refs/heads/main",
                "2.2.0",
                "v2.2",
                "v02.2.0",
                "v2.02.0",
                "v2.2.00",
                "v2.2.0-rc_1",
                "v2.2.0-rc.01",
                "v2.2.0-",
                "v2.2.0-rc.",
                "v2.2.0..1",
                "v2.2.0-rc..1",
                "v2.2.0.",
                "v2.2.0+meta",
                "v2.2.0-rc.1+meta",
                "v2.2.0-" + ("x" * 114),
            )
            for bad_tag in rejected_tags:
                out_f = t / "bad.out"
                r_pf_disp = subprocess.run(
                    ["bash", "-c", preflight_sh], cwd=repo,
                    env={**base_env, "EVENT_NAME": "workflow_dispatch", "INPUT_TAG": bad_tag, "REF_NAME": "", "FULL_REF": "", "GITHUB_OUTPUT": str(out_f)},
                    capture_output=True, text=True,
                )
                self.assertNotEqual(r_pf_disp.returncode, 0, f"expected preflight dispatch rejection for {bad_tag}")
                r_pf_push = subprocess.run(
                    ["bash", "-c", preflight_sh], cwd=repo,
                    env={**base_env, "EVENT_NAME": "push", "INPUT_TAG": "", "REF_NAME": bad_tag, "FULL_REF": f"refs/tags/{bad_tag}", "GITHUB_OUTPUT": str(out_f)},
                    capture_output=True, text=True,
                )
                self.assertNotEqual(r_pf_push.returncode, 0, f"expected preflight push rejection for {bad_tag}")
                r_meta = subprocess.run(
                    ["bash", "-c", meta_sh], cwd=repo,
                    env={**base_env, "EVENT_NAME": "push", "EXPECTED_SHA": head_sha, "TAG": bad_tag, "GHCR_REPO": "ghcr.io/wutonglab/medcare", "DOCKERHUB_ENABLED": "false", "DH_IMAGE_REPO": "", "GITHUB_OUTPUT": str(out_f)},
                    capture_output=True, text=True,
                )
                self.assertNotEqual(r_meta.returncode, 0, f"expected meta rejection for {bad_tag}")

            r_missing_disp = subprocess.run(
                ["bash", "-c", preflight_sh], cwd=repo,
                env={**base_env, "EVENT_NAME": "workflow_dispatch", "INPUT_TAG": "v9.9.9", "REF_NAME": "", "FULL_REF": "", "GITHUB_OUTPUT": str(t / "miss.out")},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r_missing_disp.returncode, 0)

            accepted_tags = (
                ("v2.2.0", "true"),
                ("v2.2.0-rc.1", "false"),
                ("v2.2.0-alpha.0", "false"),
                ("v2.2.0-0a", "false"),
                (max_rc_tag, "false"),
            )
            for idx_acc, (tg, exp_stable) in enumerate(accepted_tags):
                pf_out, mt_out = t / f"pf-{idx_acc}.out", t / f"mt-{idx_acc}.out"
                subprocess.run(
                    ["bash", "-c", preflight_sh], cwd=repo, check=True,
                    env={**base_env, "EVENT_NAME": "push", "REF_NAME": tg, "FULL_REF": f"refs/tags/{tg}", "INPUT_TAG": "", "GITHUB_OUTPUT": str(pf_out)},
                    capture_output=True, text=True,
                )
                subprocess.run(
                    ["bash", "-c", meta_sh], cwd=repo, check=True,
                    env={**base_env, "EVENT_NAME": "push", "EXPECTED_SHA": head_sha, "TAG": tg, "GHCR_REPO": "ghcr.io/wutonglab/medcare", "DOCKERHUB_ENABLED": "false", "DH_IMAGE_REPO": "", "GITHUB_OUTPUT": str(mt_out)},
                    capture_output=True, text=True,
                )
                mt_txt = mt_out.read_text(encoding="utf-8")
                self.assertIn(f"is_stable={exp_stable}\n", mt_txt)
                self.assertNotIn(":latest\n", mt_txt)
                self.assertNotIn(":core\n", mt_txt)

            d_core = "sha256:" + ("a" * 64)
            d_aio = "sha256:" + ("b" * 64)
            prom_env = {
                **base_env,
                "TAG": "v2.2.0",
                "BUILT_SHA": head_sha,
                "GHCR_REPO": "ghcr.io/wutonglab/medcare",
                "DOCKERHUB_ENABLED": "true",
                "DH_IMAGE_REPO": "docker.io/wutonglab/medcare",
                "CORE_DIGEST": d_core,
                "AIO_DIGEST": d_aio,
            }
            # Real origin.git annotated tag v2.2.0 (tag SHA != head_sha, peeled v2.2.0^{} == head_sha) promotes cleanly
            real_ls = subprocess.check_output([real_git, "-C", str(repo), "ls-remote", "--tags", "origin"], text=True)
            self.assertIn("refs/tags/v2.2.0^{}", real_ls)
            subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
            self.assertEqual(len(docker_log.read_text(encoding="utf-8").splitlines()), 4)

            # Controlled git ls-remote --tags origin scenarios via wrapper delegating rev-parse to real git
            ls_mock_file = t / "ls-remote.txt"
            (bin_d / "git").write_text(
                f'#!/usr/bin/env bash\n'
                f'if [[ "${{1:-}}" == "ls-remote" && "${{2:-}}" == "--tags" ]]; then\n'
                f'  cat "{ls_mock_file}"\n'
                f'  exit 0\n'
                f'fi\n'
                f'exec "{real_git}" "$@"\n',
                encoding="utf-8",
            )
            os.chmod(bin_d / "git", 0o700)
            sha_aaa = "a" * 40
            sha_bbb = "b" * 40
            sha_ccc = "c" * 40
            sha_ddd = "d" * 40
            tag_obj_sha = "1" * 40

            # 1) Non-SemVer v02.999.0 ignored -> v2.2.0 promoted
            docker_log.write_text("", encoding="utf-8")
            ls_mock_file.write_text(
                f"{sha_aaa}\trefs/tags/v02.999.0\n"
                f"{sha_bbb}\trefs/tags/v2.1.0\n"
                f"{head_sha}\trefs/tags/v2.2.0\n",
                encoding="utf-8",
            )
            subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
            self.assertEqual(len(docker_log.read_text(encoding="utf-8").splitlines()), 4)

            # 2) Annotated tag refs/tags/v2.2.0 + refs/tags/v2.2.0^{} resolving to built_sha -> promoted
            docker_log.write_text("", encoding="utf-8")
            ls_mock_file.write_text(
                f"{sha_bbb}\trefs/tags/v2.1.0\n"
                f"{tag_obj_sha}\trefs/tags/v2.2.0\n"
                f"{head_sha}\trefs/tags/v2.2.0^{{}}\n",
                encoding="utf-8",
            )
            subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
            self.assertEqual(len(docker_log.read_text(encoding="utf-8").splitlines()), 4)

            # 3) Missing candidate tag (v2.2.0 absent from remote, NOT seeded) -> does NOT promote
            for absent_payload in (f"{sha_bbb}\trefs/tags/v2.1.0\n", ""):
                docker_log.write_text("", encoding="utf-8")
                ls_mock_file.write_text(absent_payload, encoding="utf-8")
                r_abs = subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
                self.assertIn("absent from live remote stable tags", r_abs.stdout)
                self.assertEqual(docker_log.read_text(encoding="utf-8"), "")

            # 4) Retargeted candidate tag (v2.2.0 pointing to different commit SHA than built_sha) -> does NOT promote
            docker_log.write_text("", encoding="utf-8")
            ls_mock_file.write_text(f"{sha_ccc}\trefs/tags/v2.2.0\n", encoding="utf-8")
            r_retarget = subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
            self.assertIn(f"resolves to {sha_ccc}, expected built commit {head_sha}", r_retarget.stdout)
            self.assertEqual(docker_log.read_text(encoding="utf-8"), "")

            # 5) Newer remote stable tag (v2.3.0 / v2.10.0 present) -> does NOT promote v2.2.0
            for newer_tag in ("v2.3.0", "v2.10.0"):
                docker_log.write_text("", encoding="utf-8")
                ls_mock_file.write_text(
                    f"{head_sha}\trefs/tags/v2.2.0\n"
                    f"{sha_ddd}\trefs/tags/{newer_tag}\n",
                    encoding="utf-8",
                )
                r_newer = subprocess.run(["bash", "-c", promote_sh], cwd=repo, check=True, env=prom_env, capture_output=True, text=True)
                self.assertIn(f"higher stable tag {newer_tag} exists", r_newer.stdout)
                self.assertEqual(docker_log.read_text(encoding="utf-8"), "")

            # 6) Mismatched BUILT_SHA vs checked-out HEAD fails closed without writing aliases
            ls_mock_file.write_text(f"{head_sha}\trefs/tags/v2.2.0\n", encoding="utf-8")
            r_bad_sha = subprocess.run(
                ["bash", "-c", promote_sh], cwd=repo,
                env={**prom_env, "BUILT_SHA": sha_ddd},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r_bad_sha.returncode, 0)
            self.assertEqual(docker_log.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
