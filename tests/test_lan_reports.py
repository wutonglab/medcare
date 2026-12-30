import http.client
import importlib.util
import ipaddress
import json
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
        ext_dir = self.base / "ext_dir"
        ext_dir.mkdir()
        (ext_dir / "leak.html").write_text("<p>leak</p>\n", encoding="utf-8")
        (self.reports_dir / "symdir").symlink_to(ext_dir)

    def _start_server(self, aliases: dict[str, str] | None = None):
        srv = lan_reports.create_server(self.reports_dir, bind="127.0.0.1", port=0, aliases=aliases)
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
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, headers, body
        finally:
            conn.close()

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
        for excluded in (".hidden.html", "escape.html", "intra-link.html", "tool.py", str(self.reports_dir)):
            self.assertNotIn(excluded, idx_txt)
        st_idx_h, _, idx_head = self._request(port, "HEAD", "/")
        self.assertEqual(st_idx_h, 200)
        self.assertEqual(idx_head, b"")

        st_post, hdr_post, _ = self._request(port, "POST", "/01-clinician-summary.html")
        self.assertEqual(st_post, 405)
        self.assertEqual(hdr_post.get("allow"), "GET, HEAD")
        self._assert_sec_headers(hdr_post)

    def test_lan_ip_allowlist_and_non_lan_403(self) -> None:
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
        client_ip[0] = _v4(203, 0, 113, 9)
        for method, path in (("GET", "/01-clinician-summary.html"), ("GET", "/"), ("POST", "/")):
            st, hdr, _ = self._request(srv.server_address[1], method, path)
            self.assertEqual(st, 403)
            self._assert_sec_headers(hdr)

    def test_traversal_symlink_escape_and_disallowed_extension_404(self) -> None:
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
            "/symdir/leak.html",
            "/tool.py",
            "/01-clinician-summary.py",
            "/evil.html",
            "/sym.html",
        ):
            st, hdr, _ = self._request(port, "GET", bad_path)
            self.assertEqual(st, 404, bad_path)
            self._assert_sec_headers(hdr)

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

        for bad_map in (
            {"x.html": "../outside.html"},
            {"../x.html": "01-clinician-summary.html"},
            {"x.html": "escape.html"},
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
        for directive in ("NoNewPrivileges=yes", "PrivateTmp=yes", "ProtectSystem=strict", "ReadOnlyPaths=", "EnvironmentFile=", "--aliases-file"):
            self.assertIn(directive, unit_txt)


if __name__ == "__main__":
    unittest.main()
