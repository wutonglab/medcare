import errno
import http.client
import importlib.util
import ipaddress
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from medcare_engine.viewer import ENGINE_ROOT

_SCRIPT_PATH = ENGINE_ROOT / "scripts/medcare-lan-reports.py"
_SPEC = importlib.util.spec_from_file_location("medcare_lan_reports", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
lan_reports = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lan_reports)


def _v4(a: int, b: int, c: int, d: int) -> str:
    return str(ipaddress.IPv4Address(bytes([a, b, c, d])))


class LANReportsServerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.reports_dir = self.base / "reports"
        self.reports_dir.mkdir()
        (self.base / "outside.html").write_text("<p>outside</p>\n", encoding="utf-8")
        (self.reports_dir / "01-clinician-summary.html").write_text("<h1>Synthetic Report</h1>\n", encoding="utf-8")
        (self.reports_dir / "02-figure.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>\n", encoding="utf-8")
        (self.reports_dir / "assets").mkdir()
        (self.reports_dir / "assets/theme.css").write_text("body { margin: 0; }\n", encoding="utf-8")
        (self.reports_dir / ".hidden.html").write_text("<p>hidden</p>\n", encoding="utf-8")
        (self.reports_dir / "tool.py").write_text("print(1)\n", encoding="utf-8")
        (self.reports_dir / "escape.html").symlink_to(self.base / "outside.html")
        (self.reports_dir / "intra-link.html").symlink_to(self.reports_dir / "01-clinician-summary.html")
        (self.reports_dir / "01-denied-link.html").symlink_to(self.base / "outside.html")
        (self.reports_dir / "01-extless-link").symlink_to(self.base / "outside.html")
        os.mkfifo(self.reports_dir / "01-fifo.html")
        ext_dir = self.base / "ext_dir"
        ext_dir.mkdir()
        (ext_dir / "leak.html").write_text("<p>leak</p>\n", encoding="utf-8")
        (self.reports_dir / "symdir").symlink_to(ext_dir)

    def _start_server(
        self,
        aliases: dict[str, str] | None = None,
        reports_dir: Path | None = None,
        portal_dir: Path | None = None,
    ):
        srv = lan_reports.create_server(
            reports_dir or self.reports_dir,
            bind="127.0.0.1",
            port=0,
            aliases=aliases,
            portal_dir=portal_dir,
        )
        client_ip = ["127.0.0.1"]
        orig_finish = srv.finish_request
        srv.finish_request = lambda req, addr: orig_finish(req, (client_ip[0], addr[1]))  # type: ignore[method-assign]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.addCleanup(t.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, client_ip

    def _request(self, port: int, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, headers, body
        finally:
            conn.close()

    def _raw_exchange(self, port: int, wire_req: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.sendall(wire_req)
            chunks: list[bytes] = []
            while True:
                buf = sock.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
            return b"".join(chunks)

    def _assert_sec_headers(self, headers: dict[str, str]) -> None:
        self.assertIn("no-store", headers.get("cache-control", ""))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")

    def test_golden_path_get_head_index_and_readonly_methods(self) -> None:
        srv, _ = self._start_server()
        port = srv.server_address[1]

        st, hdr, body = self._request(port, "GET", "/01-clinician-summary.html")
        self.assertEqual(st, 200)
        self.assertEqual(body, b"<h1>Synthetic Report</h1>\n")
        self.assertEqual(hdr["content-type"], "text/html; charset=utf-8")
        self.assertEqual(int(hdr["content-length"]), len(body))
        self._assert_sec_headers(hdr)

        st_h, hdr_h, body_h = self._request(port, "HEAD", "/01-clinician-summary.html")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")
        self.assertEqual(hdr_h["content-length"], hdr["content-length"])
        self._assert_sec_headers(hdr_h)

        st_css, hdr_css, _ = self._request(port, "GET", "/assets/theme.css")
        self.assertEqual(st_css, 200)
        self.assertEqual(hdr_css["content-type"], "text/css; charset=utf-8")

        st_idx, hdr_idx, idx_body = self._request(port, "GET", "/")
        self.assertEqual(st_idx, 200)
        self._assert_sec_headers(hdr_idx)
        idx_txt = idx_body.decode("utf-8")
        self.assertIn("01-clinician-summary.html", idx_txt)
        self.assertIn("02-figure.svg", idx_txt)
        for excluded in (
            ".hidden.html",
            "escape.html",
            "intra-link.html",
            "01-denied-link.html",
            "01-fifo.html",
            "tool.py",
            str(self.reports_dir),
        ):
            self.assertNotIn(excluded, idx_txt)
        st_idx_h, _, idx_head = self._request(port, "HEAD", "/")
        self.assertEqual(st_idx_h, 200)
        self.assertEqual(idx_head, b"")

        st_post, hdr_post, _ = self._request(port, "POST", "/01-clinician-summary.html")
        self.assertEqual(st_post, 405)
        self.assertEqual(hdr_post.get("allow"), "GET, HEAD")
        self._assert_sec_headers(hdr_post)

        raw_get_100 = self._raw_exchange(
            port,
            b"GET /01-clinician-summary.html HTTP/1.1\r\nHost: 127.0.0.1\r\nExpect: 100-continue\r\n\r\n",
        )
        self.assertTrue(raw_get_100.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"), raw_get_100[:40])
        _, final_get = raw_get_100.split(b"\r\n\r\n", 1)
        self.assertTrue(final_get.startswith(b"HTTP/1.1 200 OK\r\n"), final_get[:40])
        self.assertIn(b"cache-control: no-store, max-age=0, must-revalidate\r\n", final_get.lower())
        self.assertIn(b"x-content-type-options: nosniff\r\n", final_get.lower())
        self.assertTrue(final_get.endswith(b"<h1>Synthetic Report</h1>\n"))

        raw_post_100 = self._raw_exchange(
            port,
            b"POST /01-clinician-summary.html HTTP/1.1\r\nHost: 127.0.0.1\r\nExpect: 100-continue\r\nContent-Length: 4\r\n\r\n",
        )
        self.assertNotIn(b"100 Continue", raw_post_100)
        self.assertTrue(raw_post_100.startswith(b"HTTP/1.1 405 "), raw_post_100[:40])
        self.assertIn(b"no-store", raw_post_100.lower())
        self.assertIn(b"nosniff", raw_post_100.lower())

    def test_lan_ip_allowlist_non_lan_403_and_http09_rejection(self) -> None:
        for allowed in (
            "127.0.0.1",
            "::1",
            _v4(10, 1, 2, 3),
            _v4(172, 16, 0, 1),
            _v4(172, 31, 255, 254),
            _v4(192, 168, 10, 20),
            _v4(169, 254, 8, 9),
            _v4(100, 64, 0, 1),
            _v4(100, 127, 255, 254),
            "fe80::1%eth0",
            "fd12:3456::1",
            "::ffff:" + _v4(10, 9, 8, 7),
        ):
            self.assertTrue(lan_reports.is_lan_client(allowed), allowed)

        for denied in (
            "8.8.8.8",
            "1.1.1.1",
            _v4(172, 15, 255, 255),
            _v4(172, 32, 0, 1),
            _v4(100, 63, 255, 255),
            _v4(100, 128, 0, 1),
            _v4(203, 0, 113, 9),
            "0.0.0.0",
            "::",
            "::ffff:8.8.8.8",
            "2001:db8::1",
            "not-an-ip",
        ):
            self.assertFalse(lan_reports.is_lan_client(denied), denied)

        srv, client_ip = self._start_server()
        port = srv.server_address[1]

        raw_09 = self._raw_exchange(port, b"GET /01-clinician-summary.html\r\n")
        self.assertTrue(raw_09.startswith(b"HTTP/1.1 400 "), raw_09[:40])
        self.assertIn(b"no-store", raw_09.lower())
        self.assertIn(b"nosniff", raw_09.lower())
        self.assertNotIn(b"Synthetic Report", raw_09)

        raw_09_explicit = self._raw_exchange(port, b"GET /01-clinician-summary.html HTTP/0.9\r\n\r\n")
        self.assertTrue(raw_09_explicit.startswith(b"HTTP/1.1 505 "), raw_09_explicit[:40])
        self.assertNotIn(b"Synthetic Report", raw_09_explicit)

        client_ip[0] = _v4(203, 0, 113, 9)
        for method, path in (("GET", "/01-clinician-summary.html"), ("GET", "/"), ("POST", "/")):
            st, hdr, _ = self._request(port, method, path)
            self.assertEqual(st, 403)
            self._assert_sec_headers(hdr)
        raw_non_lan_09 = self._raw_exchange(port, b"GET /01-clinician-summary.html\r\n")
        self.assertTrue(raw_non_lan_09.startswith(b"HTTP/1.1 403 "), raw_non_lan_09[:40])
        self.assertNotIn(b"Synthetic Report", raw_non_lan_09)

    def test_traversal_symlink_fifo_denied_prefix_and_retained_root_fd(self) -> None:
        srv, _ = self._start_server(aliases={"evil.html": "../outside.html", "sym.html": "escape.html"})
        port = srv.server_address[1]
        for bad_path in (
            "/../outside.html",
            "/%2e%2e%2foutside.html",
            "/assets/../../outside.html",
            "/%5c..%5coutside.html",
            "/.hidden.html",
            "//01-clinician-summary.html",
            "/escape.html",
            "/intra-link.html",
            "/01-denied-link.html",
            "/01-extless-link",
            "/01-fifo.html",
            "/symdir/leak.html",
            "/tool.py",
            "/01-clinician-summary.py",
            "/evil.html",
            "/sym.html",
        ):
            st, hdr, body = self._request(port, "GET", bad_path)
            self.assertEqual(st, 404, bad_path)
            self.assertNotIn(b"Synthetic Report", body)
            self._assert_sec_headers(hdr)

        st_fifo_h, _, _ = self._request(port, "HEAD", "/01-fifo.html")
        self.assertEqual(st_fifo_h, 404)

        mut_parent = self.base / "mutable"
        mut_reports = mut_parent / "reports"
        mut_reports.mkdir(parents=True)
        (mut_reports / "01-pinned.html").write_text("<p>pinned</p>\n", encoding="utf-8")
        srv_pin, _ = self._start_server(reports_dir=mut_reports)
        self.assertGreaterEqual(srv_pin.root_fd, 0)
        mut_reports.rename(mut_parent / "reports_moved")
        mut_reports.symlink_to(self.base)
        st_out, _, _ = self._request(srv_pin.server_address[1], "GET", "/outside.html")
        self.assertEqual(st_out, 404)
        st_pin, _, body_pin = self._request(srv_pin.server_address[1], "GET", "/01-pinned.html")
        self.assertEqual(st_pin, 200)
        self.assertEqual(body_pin, b"<p>pinned</p>\n")
        srv_pin.shutdown()
        srv_pin.server_close()
        self.assertEqual(srv_pin.root_fd, -1)

    def test_aliases_file_prefix_fallback_cli_env_and_unit_template(self) -> None:
        (self.reports_dir / "04-first.html").write_text("<p>a</p>\n", encoding="utf-8")
        (self.reports_dir / "04-second.html").write_text("<p>b</p>\n", encoding="utf-8")
        aliases_path = self.base / "aliases.json"
        aliases_path.write_text(json.dumps({"summary.html": "01-clinician-summary.html"}), encoding="utf-8")
        aliases = lan_reports.load_aliases(aliases_path, reports_dir=self.reports_dir)

        srv, _ = self._start_server(aliases=aliases)
        port = srv.server_address[1]
        st_alias, _, body_alias = self._request(port, "GET", "/summary.html")
        self.assertEqual(st_alias, 200)
        self.assertEqual(body_alias, b"<h1>Synthetic Report</h1>\n")

        st_pfx, _, body_pfx = self._request(port, "GET", "/01-any-slug.html")
        self.assertEqual(st_pfx, 200)
        self.assertEqual(body_pfx, b"<h1>Synthetic Report</h1>\n")

        st_ambig, _, _ = self._request(port, "GET", "/04-ambiguous.html")
        self.assertEqual(st_ambig, 404)

        with self.assertRaises(OSError) as cm:
            lan_reports.main(
                [
                    "--reports-dir",
                    str(self.reports_dir),
                    "--bind",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--aliases-file",
                    str(aliases_path),
                ]
            )
        self.assertEqual(cm.exception.errno, errno.EADDRINUSE)

        for bad_map in (
            {"x.html": "../outside.html"},
            {"../x.html": "01-clinician-summary.html"},
            {"x.html": "escape.html"},
            {"x.html": "01-fifo.html"},
            {"x.html": "tool.py"},
        ):
            bad_f = self.base / "bad_aliases.json"
            bad_f.write_text(json.dumps(bad_map), encoding="utf-8")
            with self.assertRaises(ValueError):
                lan_reports.load_aliases(bad_f, reports_dir=self.reports_dir)

        sym_aliases = self.base / "sym_aliases.json"
        sym_aliases.symlink_to(aliases_path)
        with self.assertRaises(OSError):
            lan_reports.load_aliases(sym_aliases, reports_dir=self.reports_dir)

        fifo_aliases = self.base / "fifo_aliases.json"
        os.mkfifo(fifo_aliases)
        with self.assertRaises(ValueError):
            lan_reports.load_aliases(fifo_aliases, reports_dir=self.reports_dir)

        cfg = lan_reports.parse_config(
            [],
            env={
                "MEDCARE_LAN_REPORTS_DIR": str(self.reports_dir),
                "MEDCARE_LAN_REPORTS_PORT": "9099",
                "MEDCARE_LAN_REPORTS_BIND": "127.0.0.1",
                "MEDCARE_LAN_REPORTS_ALIASES": str(aliases_path),
            },
        )
        self.assertEqual((cfg.reports_dir, cfg.port, cfg.bind, cfg.aliases_file), (str(self.reports_dir), 9099, "127.0.0.1", str(aliases_path)))
        cfg_cli = lan_reports.parse_config(
            ["--reports-dir", str(self.reports_dir), "--port", "8090", "--bind", "0.0.0.0", "--aliases-file", str(aliases_path)],
            env={"MEDCARE_LAN_REPORTS_PORT": "9099"},
        )
        self.assertEqual((cfg_cli.port, cfg_cli.bind), (8090, "0.0.0.0"))

        unit_txt = (ENGINE_ROOT / "scripts/medcare-lan-reports.service.example").read_text(encoding="utf-8")
        for directive in (
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectSystem=strict",
            "ReadOnlyPaths=-/var/lib/medcare/reports",
            "EnvironmentFile=",
            "--aliases-file",
        ):
            self.assertIn(directive, unit_txt)

    def test_root_serves_regular_index_html_and_rejects_symlink_index(self) -> None:
        portal_bytes = b"<!doctype html>\n<!-- medcare-portal-index:generated -->\n<h1>Portal v2</h1>\n"
        idx_file = self.reports_dir / "index.html"
        idx_file.write_bytes(portal_bytes)

        srv, _ = self._start_server()
        port = srv.server_address[1]

        st_get, hdr_get, body_get = self._request(port, "GET", "/")
        self.assertEqual(st_get, 200)
        self.assertEqual(body_get, portal_bytes)
        self.assertEqual(hdr_get["content-type"], "text/html; charset=utf-8")
        self.assertEqual(int(hdr_get["content-length"]), len(portal_bytes))
        self._assert_sec_headers(hdr_get)

        st_head, hdr_head, body_head = self._request(port, "HEAD", "/")
        self.assertEqual(st_head, 200)
        self.assertEqual(body_head, b"")
        self.assertEqual(int(hdr_head["content-length"]), len(portal_bytes))
        self._assert_sec_headers(hdr_head)

        # Symlink index.html must never be followed; '/' falls back to safe listing and '/index.html' returns 404
        idx_file.unlink()
        idx_file.symlink_to(self.base / "outside.html")
        st_fb, hdr_fb, body_fb = self._request(port, "GET", "/")
        self.assertEqual(st_fb, 200)
        self._assert_sec_headers(hdr_fb)
        self.assertNotIn(b"outside", body_fb)
        self.assertIn(b"01-clinician-summary.html", body_fb)
        st_direct, _, _ = self._request(port, "GET", "/index.html")
        self.assertEqual(st_direct, 404)

    def test_portal_dir_precedence_non_shadowing_and_pinned_fd(self) -> None:
        pdir = self.base / "portal-out"
        pdir.mkdir(mode=0o700)
        portal_root = b"<!doctype html>\n<!-- medcare-portal-index:generated -->\n<h1>Portal Root</h1>\n"
        portal_alpha = b"<!doctype html>\n<!-- medcare-portal-index:generated -->\n<h1>Case Alpha</h1>\n"
        (pdir / "index.html").write_bytes(portal_root)
        (pdir / "case-alpha.html").write_bytes(portal_alpha)
        (pdir / "01-clinician-summary.html").write_bytes(b"<h1>Shadow Attempt</h1>\n")
        (pdir / "alias-win.html").write_bytes(b"<h1>Alias Shadow Attempt</h1>\n")
        (pdir / "not-html.json").write_text('{"secret": 1}\n', encoding="utf-8")
        (pdir / "sym-portal.html").symlink_to(self.base / "outside.html")
        (pdir / "sub").mkdir()
        (pdir / "sub/nested.html").write_bytes(b"<h1>Nested</h1>\n")

        cfg = lan_reports.parse_config(
            [],
            env={"MEDCARE_LAN_REPORTS_DIR": str(self.reports_dir), "MEDCARE_LAN_PORTAL_DIR": str(pdir)},
        )
        self.assertEqual(cfg.portal_dir, str(pdir))

        srv, _ = self._start_server(aliases={"alias-win.html": "01-clinician-summary.html"}, portal_dir=pdir)
        self.assertGreaterEqual(srv.portal_fd, 0)
        port = srv.server_address[1]

        # 1) '/' serves portal_dir/index.html when reports_dir/index.html is absent; '/case-alpha.html' served from portal_dir
        st_root, _, b_root = self._request(port, "GET", "/")
        self.assertEqual((st_root, b_root), (200, portal_root))
        st_alpha, _, b_alpha = self._request(port, "GET", "/case-alpha.html")
        self.assertEqual((st_alpha, b_alpha), (200, portal_alpha))
        st_alpha_h, h_alpha, b_alpha_h = self._request(port, "HEAD", "/case-alpha.html")
        self.assertEqual((st_alpha_h, int(h_alpha["content-length"]), b_alpha_h), (200, len(portal_alpha), b""))

        # 2) Real reports and aliases in reports_dir ALWAYS win and cannot be shadowed by portal_dir
        for real_req in ("/01-clinician-summary.html", "/alias-win.html"):
            st_real, _, b_real = self._request(port, "GET", real_req)
            self.assertEqual((st_real, b_real), (200, b"<h1>Synthetic Report</h1>\n"))

        # 3) Custom reports_dir/index.html wins over portal_dir/index.html
        custom_bytes = b"<!doctype html><h1>Custom Reports Landing</h1>\n"
        (self.reports_dir / "index.html").write_bytes(custom_bytes)
        st_cust, _, b_cust = self._request(port, "GET", "/")
        self.assertEqual((st_cust, b_cust), (200, custom_bytes))

        # 4) Non-.html, nested paths, and symlinks in portal_dir return 404
        for denied_portal in ("/not-html.json", "/sym-portal.html", "/sub/nested.html"):
            st_den, _, _ = self._request(port, "GET", denied_portal)
            self.assertEqual(st_den, 404, denied_portal)

        # 5) Exact portal_dir .html wins over fuzzy NN- prefix fallback while preserving unique NN- fallback for absent pages
        portal_01_alpha = b"<!doctype html>\n<!-- medcare-portal-index:generated -->\n<h1>Case 01-Alpha</h1>\n"
        portal_case_01_alpha = b"<!doctype html>\n<!-- medcare-portal-index:generated -->\n<h1>Safe Case 01-Alpha</h1>\n"
        (pdir / "01-alpha.html").write_bytes(portal_01_alpha)
        (pdir / "case-01-alpha.html").write_bytes(portal_case_01_alpha)
        (pdir / "01-sym-portal.html").symlink_to(self.base / "outside.html")

        for p_path, expected_bytes in (("/01-alpha.html", portal_01_alpha), ("/case-01-alpha.html", portal_case_01_alpha)):
            st_num_p, _, b_num_p = self._request(port, "GET", p_path)
            self.assertEqual((st_num_p, b_num_p), (200, expected_bytes), p_path)
            st_num_h, h_num_h, b_num_h = self._request(port, "HEAD", p_path)
            self.assertEqual((st_num_h, int(h_num_h["content-length"]), b_num_h), (200, len(expected_bytes), b""))

        st_sym_01, _, _ = self._request(port, "GET", "/01-sym-portal.html")
        self.assertEqual(st_sym_01, 404)

        st_other_01, _, b_other_01 = self._request(port, "GET", "/01-other.html")
        self.assertEqual((st_other_01, b_other_01), (200, b"<h1>Synthetic Report</h1>\n"))

        srv.shutdown()
        srv.server_close()
        self.assertEqual(srv.portal_fd, -1)


if __name__ == "__main__":
    unittest.main()
