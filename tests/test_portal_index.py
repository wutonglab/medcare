import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from medcare_engine import cli, planner, portal_index, reconcile


class PortalIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def test_manifest_golden_path_aliases_and_strict_cross_case_isolation(self) -> None:
        rdir = self.base / "reports"
        rdir.mkdir(mode=0o700)
        (rdir / "alpha-t1-family.html").write_text("<title>Alpha 家属照护</title><p>alpha</p>", encoding="utf-8")
        (rdir / "alpha-t1-family.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
        (rdir / "alpha-t2-card.html").write_text("<title>Alpha 门诊卡</title><p>alpha</p>", encoding="utf-8")
        (rdir / "alpha-t3-mdt.html").write_text("<title>Alpha 多学科复核</title><p>alpha</p>", encoding="utf-8")
        (rdir / "alpha-followup.ics").write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n", encoding="utf-8")

        (rdir / "beta-real-family.html").write_text("<title>Beta 家属照护</title><p>beta</p>", encoding="utf-8")
        (rdir / "beta-t2-card.html").write_text("<title>Beta 门诊卡</title><p>beta</p>", encoding="utf-8")
        (rdir / "beta-t3-mdt.html").write_text("<title>Beta 影像评估</title><p>beta</p>", encoding="utf-8")

        aliases_path = self.base / "aliases.json"
        aliases_path.write_text(json.dumps({"beta-alias-family.html": "beta-real-family.html"}), encoding="utf-8")

        manifest = {
            "schema_version": 2,
            "portal_title": "合成测试医疗报告总门户",
            "portal_subtitle": "双病例合成夹具验收",
            "updated_at": "2027-01-02",
            "cases": [
                {
                    "id": "case-alpha",
                    "slug": "case-alpha",
                    "name": "合成病例 Alpha",
                    "badge": "肝胆外科随访",
                    "short_status": "围术期复查",
                    "summary": "合成病例 Alpha 摘要说明。",
                    "latest_date": "2027-01-02",
                    "tiers": [
                        {
                            "tier": 1,
                            "title": "Alpha 家属大字白话指南",
                            "note": "Alpha 居家饮食与引流观察。",
                            "primary_href": "alpha-t1-family.html",
                            "pdf_href": "alpha-t1-family.pdf",
                            "extras": [{"label": "复查日历", "href": "alpha-followup.ics", "kind": "calendar"}],
                        },
                        {"tier": 2, "title": "Alpha 门诊沟通卡", "note": "门诊请示要点。", "primary_href": "alpha-t2-card.html"},
                        {"tier": 3, "title": "Alpha 专家复核长卷", "note": "客观定量参数。", "primary_href": "alpha-t3-mdt.html"},
                    ],
                    "stages": [
                        {
                            "stage_title": "Alpha 当期复查阶段",
                            "period": "2027-01",
                            "default_open": True,
                            "items": [
                                {
                                    "href": "alpha-t1-family.html",
                                    "pdf_href": "alpha-t1-family.pdf",
                                    "title": "Alpha 家属大字白话指南",
                                    "date": "2027-01-02",
                                    "tier_tag": "家属白话",
                                    "desc": "Alpha 家属说明。",
                                    "category": "family",
                                },
                                {
                                    "href": "alpha-t3-mdt.html",
                                    "title": "Alpha 专家复核长卷",
                                    "date": "2027-01-01",
                                    "tier_tag": "专家深读",
                                    "desc": "Alpha 多学科定量。",
                                    "category": "expert",
                                },
                            ],
                        }
                    ],
                },
                {
                    "id": "case-beta",
                    "slug": "case-beta",
                    "name": "合成病例 Beta",
                    "badge": "脊柱门诊评估",
                    "short_status": "门诊首诊",
                    "summary": "合成病例 Beta 专属摘要。",
                    "latest_date": "2027-01-01",
                    "tiers": [
                        {"tier": 1, "title": "Beta 家属沟通指南", "note": "Beta 照护要点。", "primary_href": "beta-alias-family.html"},
                        {"tier": 2, "title": "Beta 门诊五分钟卡", "note": "Beta 问诊提纲。", "primary_href": "beta-t2-card.html"},
                        {"tier": 3, "title": "Beta 核磁序列复核", "note": "Beta 序列核对。", "primary_href": "beta-t3-mdt.html"},
                    ],
                    "stages": [
                        {
                            "stage_title": "Beta 门诊首诊阶段",
                            "period": "2027-01",
                            "default_open": True,
                            "items": [
                                {
                                    "href": "beta-alias-family.html",
                                    "title": "Beta 家属沟通指南",
                                    "date": "2027-01-01",
                                    "tier_tag": "家属白话",
                                    "desc": "Beta 家属阅读。",
                                    "category": "family",
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        mf_path = self.base / "manifest.json"
        mf_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(
                [
                    "build-index",
                    "--reports-dir",
                    str(rdir),
                    "--manifest",
                    str(mf_path),
                    "--aliases-file",
                    str(aliases_path),
                ]
            )
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "manifest")
        self.assertEqual(out["case_count"], 2)

        idx_html = (rdir / "index.html").read_text(encoding="utf-8")
        alpha_html = (rdir / "case-alpha.html").read_text(encoding="utf-8")
        beta_html = (rdir / "case-beta.html").read_text(encoding="utf-8")

        for required in (
            portal_index.PORTAL_GENERATED_MARKER,
            'role="tablist"',
            "medcare-recent-portal",
            "event.isComposing",
            "execCommand('copy')",
            "合成病例 Alpha",
            "合成病例 Beta",
        ):
            self.assertIn(required, idx_html)

        self.assertEqual((rdir / "index.html").stat().st_mode & 0o777, 0o600)

        # Strict cross-case isolation on standalone pages
        self.assertIn("medcare-recent-case-alpha", alpha_html)
        self.assertIn("仅含本病例（隔离视图）", alpha_html)
        for beta_leak in (
            "case-beta",
            "合成病例 Beta",
            "脊柱门诊评估",
            "beta-alias-family.html",
            "beta-real-family.html",
            "beta-t2-card.html",
            "beta-t3-mdt.html",
            "medcare-recent-case-beta",
            "medcare-recent-portal",
            'role="tablist"',
        ):
            self.assertNotIn(beta_leak, alpha_html)

        self.assertIn("medcare-recent-case-beta", beta_html)
        for alpha_leak in (
            "case-alpha",
            "合成病例 Alpha",
            "肝胆外科随访",
            "alpha-t1-family.html",
            "alpha-t2-card.html",
            "alpha-t3-mdt.html",
            "alpha-followup.ics",
            "medcare-recent-case-alpha",
            "medcare-recent-portal",
        ):
            self.assertNotIn(alpha_leak, beta_html)

        # schema_version 1 compatibility
        manifest["schema_version"] = 1
        mf_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        res_v1 = portal_index.build_portal_index(rdir, manifest_path=mf_path, aliases_file=aliases_path)
        self.assertTrue(res_v1["ok"])

    def test_auto_discovery_pairing_honest_fallbacks_and_verify_all_compat(self) -> None:
        empty_dir = self.base / "empty-reports"
        empty_dir.mkdir(mode=0o700)
        res_empty = portal_index.build_portal_index(empty_dir)
        self.assertEqual(res_empty["case_count"], 0)
        self.assertIn("当前报告目录暂无已发布报告", (empty_dir / "index.html").read_text(encoding="utf-8"))

        disc_dir = self.base / "disc-reports"
        (disc_dir / "case-01").mkdir(parents=True)
        (disc_dir / "case-02").mkdir(parents=True)
        (self.base / "outside.html").write_text("<title>Outside Secret</title>", encoding="utf-8")
        (disc_dir / ".hidden.html").write_text("<title>Hidden Secret</title>", encoding="utf-8")
        (disc_dir / "sym-leak.html").symlink_to(self.base / "outside.html")

        (disc_dir / "case-01/01-family-2026-12-20.html").write_text(
            '<meta name="medcare-track" content="family_guide"><title>一号病例家属白话卡</title>',
            encoding="utf-8",
        )
        (disc_dir / "case-01/01-family-2026-12-20.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
        (disc_dir / "case-01/02-mdt-2026-11-10.html").write_text(
            '<meta name="medcare-track" content="clinician_mdt"><title>一号病例多学科复核</title>',
            encoding="utf-8",
        )
        (disc_dir / "case-01/02-mdt-2026-11-10-pdf.html").write_text("<title>Print Companion</title>", encoding="utf-8")
        (disc_dir / "case-02/01-family-2027-01-01.html").write_text("<title>二号病例家属指南</title>", encoding="utf-8")

        res = portal_index.build_portal_index(disc_dir)
        self.assertEqual(res["mode"], "discover")
        self.assertEqual(res["case_count"], 2)
        self.assertEqual(res["report_count"], 3)
        self.assertEqual(len(res["standalone_pages"]), 2)

        idx_txt = (disc_dir / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("Outside Secret", idx_txt)
        self.assertNotIn("Hidden Secret", idx_txt)
        self.assertNotIn("Print Companion", idx_txt)
        self.assertIn("/case-01/01-family-2026-12-20.pdf", idx_txt)
        self.assertIn("/case-01/02-mdt-2026-11-10-pdf.html", idx_txt)
        # Honest fallback note when visit-card tier is absent
        self.assertIn("未检出独立看诊卡", idx_txt)

        # Single-case workspace build-papers --build-index + verify-all compatibility
        ws_dir = self.base / "ws-case"
        ws_rep = self.base / "ws-reports"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["up", str(ws_dir), "--agent", "none"])
            cli.main(["build-papers", str(ws_dir), "--out-dir", str(ws_rep), "--age", "70", "--sex", "F", "--build-index"])
            cli.main(["verify-all", str(ws_dir), "--reports-dir", str(ws_rep), "--age", "70", "--sex", "F"])
        self.assertTrue((ws_rep / "index.html").is_file())

    def test_security_guardrails_symlink_traversal_and_non_clobber(self) -> None:
        rdir = self.base / "sec-reports"
        rdir.mkdir(mode=0o700)
        (rdir / "01-report.html").write_text("<title>Safe Report</title>", encoding="utf-8")
        (self.base / "outside.html").write_text("<title>Outside</title>", encoding="utf-8")
        (rdir / "sym-report.html").symlink_to(self.base / "outside.html")

        # Non-clobber of user-authored non-MedCare index.html unless --force
        custom_idx = rdir / "index.html"
        custom_idx.write_text("<html><body>User Custom Landing</body></html>", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            portal_index.build_portal_index(rdir)
        self.assertEqual(custom_idx.read_text(encoding="utf-8"), "<html><body>User Custom Landing</body></html>")

        portal_index.build_portal_index(rdir, force=True)
        self.assertIn(portal_index.PORTAL_GENERATED_MARKER, custom_idx.read_text(encoding="utf-8"))
        # Subsequent run without --force refreshes cleanly because marker is present
        portal_index.build_portal_index(rdir, force=False)

        # Symlink at output path rejected even with force=True
        custom_idx.unlink()
        custom_idx.symlink_to(self.base / "outside.html")
        with self.assertRaises(ValueError):
            portal_index.build_portal_index(rdir, force=True)
        self.assertEqual((self.base / "outside.html").read_text(encoding="utf-8"), "<title>Outside</title>")
        custom_idx.unlink()

        # Path traversal & symlink rejections in directory, manifest, and target hrefs
        sym_dir = self.base / "sym-dir"
        sym_dir.symlink_to(rdir)
        with self.assertRaises(ValueError):
            portal_index.build_portal_index(sym_dir)
        with self.assertRaises(ValueError):
            portal_index.build_portal_index(str(rdir) + "/../sec-reports")

        for bad_href in ("../outside.html", "sym-report.html", "/etc/passwd", "missing.html"):
            bad_mf = self.base / "bad-mf.json"
            bad_mf.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "cases": [
                            {
                                "slug": "case-sec",
                                "name": "Sec",
                                "tiers": [{"tier": 1, "title": "T1", "primary_href": bad_href}],
                                "stages": [{"stage_title": "S1", "items": [{"href": bad_href, "title": "T1"}]}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises((ValueError, FileNotFoundError)):
                portal_index.build_portal_index(rdir, manifest_path=bad_mf)

        sym_mf = self.base / "sym-mf.json"
        sym_mf.symlink_to(bad_mf)
        with self.assertRaises(ValueError):
            portal_index.build_portal_index(rdir, manifest_path=sym_mf)

    def test_cross_case_manifest_ownership_css_hidden_and_single_case_standalone(self) -> None:
        rdir = self.base / "own-reports"
        rdir.mkdir(mode=0o700)
        (rdir / "alpha-t1.html").write_text("<title>Alpha T1</title>", encoding="utf-8")
        (rdir / "alpha-extra.html").write_text("<title>Alpha Extra</title>", encoding="utf-8")
        (rdir / "beta-t1.html").write_text("<title>Beta T1</title>", encoding="utf-8")
        (rdir / "shared.html").write_text("<title>Shared</title>", encoding="utf-8")

        aliases_p = self.base / "own-aliases.json"
        aliases_p.write_text(json.dumps({"sneaky-link.html": "beta-t1.html"}), encoding="utf-8")

        base_cases = lambda beta_leak_href, alpha_allowed=None, beta_allowed=None: {
            "schema_version": 2,
            "cases": [
                {
                    "slug": "case-alpha",
                    "name": "Alpha",
                    **({"allowed_files": alpha_allowed} if alpha_allowed is not None else {}),
                    "tiers": [{"tier": 1, "title": "A1", "primary_href": "alpha-t1.html", "extras": [{"label": "Ex", "href": beta_leak_href}]}],
                    "stages": [{"stage_title": "S1", "items": [{"href": "alpha-t1.html", "title": "A1"}]}],
                },
                {
                    "slug": "case-beta",
                    "name": "Beta",
                    **({"allowed_files": beta_allowed} if beta_allowed is not None else {}),
                    "tiers": [{"tier": 1, "title": "B1", "primary_href": "beta-t1.html"}],
                    "stages": [{"stage_title": "S1", "items": [{"href": "beta-t1.html", "title": "B1"}]}],
                },
            ],
        }
        mf_p = self.base / "own-mf.json"
        # 1) Direct cross-case href, 2) alias resolving to another case, 3) out-of-allowed_files, 4) overlapping allowed_files across patient cases
        for bad_spec in (
            base_cases("beta-t1.html"),
            base_cases("sneaky-link.html"),
            base_cases("alpha-extra.html", alpha_allowed=["alpha-t1.html"], beta_allowed=["beta-t1.html"]),
            base_cases("alpha-t1.html", alpha_allowed=["alpha-t1.html", "shared.html"], beta_allowed=["beta-t1.html", "shared.html"]),
        ):
            mf_p.write_text(json.dumps(bad_spec), encoding="utf-8")
            with self.assertRaises(ValueError):
                portal_index.build_portal_index(rdir, manifest_path=mf_p, aliases_file=aliases_p)

        # Direct standalone render rejects links outside trusted_files inventory
        with self.assertRaises(ValueError):
            portal_index.render_portal_html(
                title="T",
                subtitle="S",
                updated_at="2027-01-02",
                cases=[{
                    "id": "case-alpha",
                    "slug": "case-alpha",
                    "name": "Alpha",
                    "badge": "B",
                    "short_status": "1",
                    "summary": "S",
                    "latest_date": "2027-01-02",
                    "standalone_file": "case-alpha.html",
                    "trusted_files": ("alpha-t1.html",),
                    "tiers": [{"tier": 1, "tier_code": "T1", "tier_label": "L", "audience": "A", "status_note": "", "date": "2027-01-02", "title": "T", "note": "", "primary_href": "beta-t1.html", "primary_label": "Open", "pdf_href": "", "extras": []}],
                    "stages": [],
                }],
                standalone=True,
                scope_key="medcare-recent-case-alpha",
            )

        # Single explicitly identified discovered case generates <slug>.html; anonymous 'default' bucket does NOT generate default.html
        single_named = self.base / "single-named"
        (single_named / "case-alpha").mkdir(parents=True)
        (single_named / "case-alpha/01-family-2027-01-02.html").write_text("<title>Alpha 单病例报告</title>", encoding="utf-8")
        res_single = portal_index.build_portal_index(single_named)
        self.assertEqual(res_single["cases"], ["case-alpha"])
        self.assertEqual(res_single["standalone_pages"], [str(single_named / "case-alpha.html")])
        self.assertTrue((single_named / "case-alpha.html").is_file())
        root_html = (single_named / "index.html").read_text(encoding="utf-8")
        self.assertIn("/case-alpha.html", root_html)
        self.assertIn(".tier-card[hidden]", root_html)
        self.assertIn(".report-row[hidden]", root_html)
        self.assertIn("display: none !important;", root_html)

        flat_default = self.base / "flat-default"
        flat_default.mkdir(mode=0o700)
        (flat_default / "01-family-guide.html").write_text("<title>未前缀报告</title>", encoding="utf-8")
        res_flat = portal_index.build_portal_index(flat_default)
        self.assertEqual(res_flat["cases"], ["default"])
        self.assertEqual(res_flat["standalone_pages"], [])
        self.assertFalse((flat_default / "default.html").exists())

    def test_forged_portal_marker_in_clinical_html_cannot_bypass_verification(self) -> None:
        ws_dir = self.base / "ws-bypass"
        ws_rep = self.base / "ws-bypass-reports"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["up", str(ws_dir), "--agent", "none"])
            cli.main(["build-papers", str(ws_dir), "--out-dir", str(ws_rep), "--age", "70", "--sex", "F", "--build-index"])

        forged_html = (
            f"<!doctype html>\n{portal_index.PORTAL_GENERATED_MARKER}\n"
            '<html lang="zh-CN"><head><meta charset="utf-8"><title>Forged Report</title></head>'
            '<body><div class="topbar" onclick="alert(1)">Unverified Clinical Claim TBIL 999 μmol/L</div></body></html>\n'
        )
        forged_path = ws_rep / "03-forged-clinical.html"
        forged_path.write_text(forged_html, encoding="utf-8")

        c6 = reconcile.check6_report_manifests(ws_rep, expected_commit="deadbeef")
        self.assertEqual(c6["verdict"], "FAIL")
        self.assertTrue(any("03-forged-clinical.html" in v for v in c6["violations"]), c6["violations"])

        c6_map = reconcile.check6_report_manifests_map({"03-forged-clinical.html": forged_html}, expected_commit="deadbeef")
        self.assertEqual(c6_map["verdict"], "FAIL")

        lay_dir = reconcile.audit_html_layout(ws_rep, zero_layer=True)
        self.assertEqual(lay_dir["verdict"], "FAIL")
        self.assertTrue(any("03-forged-clinical.html" in v for v in lay_dir["violations"]), lay_dir["violations"])

        insp = planner.inspect_reports_dual_track(ws_rep, {}, "deadbeef", None)
        self.assertIn("03-forged-clinical.html", insp["html_files"])
        self.assertTrue(any("03-forged-clinical.html" in v for v in insp["claim_violations"]))

        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            cli.main(["verify-all", str(ws_dir), "--reports-dir", str(ws_rep), "--age", "70", "--sex", "F"])
        self.assertEqual(cm.exception.code, 1)

        # Overwriting generated index.html itself with forged content invalidates SHA-256 metadata and fails closed
        forged_path.unlink()
        (ws_rep / "index.html").write_text(forged_html, encoding="utf-8")
        c6_tampered = reconcile.check6_report_manifests(ws_rep, expected_commit="deadbeef")
        self.assertEqual(c6_tampered["verdict"], "FAIL")
        self.assertTrue(any("index.html" in v for v in c6_tampered["violations"]), c6_tampered["violations"])


if __name__ == "__main__":
    unittest.main()
