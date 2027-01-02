import contextlib
import io
import json
import os
import re
import shutil
import subprocess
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

        # Single-case workspace build-papers --portal-dir + verify-all compatibility (reports_dir stays 100% pure)
        ws_dir = self.base / "ws-case"
        ws_rep = self.base / "ws-reports"
        ws_portal = self.base / "ws-portal"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["up", str(ws_dir), "--agent", "none"])
            cli.main(
                [
                    "build-papers",
                    str(ws_dir),
                    "--out-dir",
                    str(ws_rep),
                    "--portal-dir",
                    str(ws_portal),
                    "--age",
                    "70",
                    "--sex",
                    "F",
                ]
            )
            cli.main(["verify-all", str(ws_dir), "--reports-dir", str(ws_rep), "--age", "70", "--sex", "F"])
        self.assertTrue((ws_portal / "index.html").is_file())
        self.assertFalse((ws_rep / "index.html").exists())
        self.assertFalse((ws_rep / ".medcare-portal-outputs.json").exists())
        self.assertFalse((ws_portal / ".medcare-portal-outputs.json").exists())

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

    def test_auto_discovery_rejects_hardlinked_cross_case_inode_collision(self) -> None:
        hl_dir = self.base / "hardlink-reports"
        (hl_dir / "case-a").mkdir(parents=True)
        (hl_dir / "case-b").mkdir(parents=True)
        src_html = hl_dir / "case-a/r.html"
        src_html.write_text("<title>Shared Hardlinked Report</title><p>synthetic</p>", encoding="utf-8")
        os.link(src_html, hl_dir / "case-b/r.html")

        with self.assertRaises(ValueError) as cm:
            portal_index.build_portal_index(hl_dir)
        self.assertIn("inode", str(cm.exception).lower())

        # Companion PDF hardlinked across cases is also rejected in auto-discovery
        (hl_dir / "case-b/r.html").unlink()
        (hl_dir / "case-b/own.html").write_text("<title>Case B Own</title>", encoding="utf-8")
        src_pdf = hl_dir / "case-a/r.pdf"
        src_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
        os.link(src_pdf, hl_dir / "case-b/own.pdf")
        with self.assertRaises(ValueError) as cm_pdf:
            portal_index.build_portal_index(hl_dir)
        self.assertIn("inode", str(cm_pdf.exception).lower())

    def test_out_dir_namespace_separation_readonly_reports_and_clinical_fail_closed(self) -> None:
        ro_src = self.base / "ro-multi-reports"
        (ro_src / "case-alpha").mkdir(parents=True)
        (ro_src / "case-beta").mkdir(parents=True)
        (ro_src / "case-alpha/01-family-2027-01-02.html").write_text("<title>Alpha Family</title>", encoding="utf-8")
        (ro_src / "case-beta/01-mdt-2027-01-01.html").write_text("<title>Beta MDT</title>", encoding="utf-8")
        os.chmod(ro_src / "case-alpha", 0o555)
        os.chmod(ro_src / "case-beta", 0o555)
        os.chmod(ro_src, 0o555)
        def _restore_ro() -> None:
            for p in (ro_src, ro_src / "case-alpha", ro_src / "case-beta"):
                if p.exists():
                    os.chmod(p, 0o700)

        self.addCleanup(_restore_ro)

        portal_out = self.base / "portal-runtime-out"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["build-index", "--reports-dir", str(ro_src), "--out-dir", str(portal_out)])
        res = json.loads(buf.getvalue())
        self.assertTrue(res["ok"])
        self.assertEqual(res["out_dir"], str(portal_out))
        self.assertEqual(sorted(p.name for p in ro_src.iterdir()), ["case-alpha", "case-beta"])
        self.assertTrue((portal_out / "index.html").is_file())
        self.assertTrue((portal_out / "case-alpha.html").is_file())
        self.assertTrue((portal_out / "case-beta.html").is_file())

        # Re-indexing after removing case-beta prunes stale case-beta.html from dedicated --out-dir
        os.chmod(ro_src, 0o700)
        os.chmod(ro_src / "case-beta", 0o700)
        (ro_src / "case-beta/01-mdt-2027-01-01.html").unlink()
        (ro_src / "case-beta").rmdir()
        portal_index.build_portal_index(ro_src, out_dir=portal_out)
        self.assertTrue((portal_out / "case-alpha.html").is_file())
        self.assertFalse((portal_out / "case-beta.html").exists())

        # Clinical verification is 100% fail-closed: ANY non-clinical/forged/portal HTML inside reports_dir fails
        ws_dir = self.base / "ws-bypass"
        ws_rep = self.base / "ws-bypass-reports"
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["up", str(ws_dir), "--agent", "none"])
            cli.main(["build-papers", str(ws_dir), "--out-dir", str(ws_rep), "--age", "70", "--sex", "F"])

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

        lay_dir = reconcile.audit_html_layout(ws_rep, zero_layer=True)
        self.assertEqual(lay_dir["verdict"], "FAIL")
        self.assertTrue(any("03-forged-clinical.html" in v for v in lay_dir["violations"]), lay_dir["violations"])

        insp = planner.inspect_reports_dual_track(ws_rep, {}, "deadbeef", None)
        self.assertIn("03-forged-clinical.html", insp["html_files"])
        self.assertTrue(any("03-forged-clinical.html" in v for v in insp["claim_violations"]))

        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm_val:
            cli.main(["verify-all", str(ws_dir), "--reports-dir", str(ws_rep), "--age", "70", "--sex", "F"])
        self.assertEqual(cm_val.exception.code, 1)

        # Even genuine portal index.html placed directly inside clinical reports_dir fails check6 & verify-all
        forged_path.unlink()
        portal_index.build_portal_index(ws_rep)
        self.assertTrue((ws_rep / "index.html").is_file())
        c6_portal_in_clinical = reconcile.check6_report_manifests(ws_rep, expected_commit="deadbeef")
        self.assertEqual(c6_portal_in_clinical["verdict"], "FAIL")
        self.assertTrue(any("index.html" in v for v in c6_portal_in_clinical["violations"]))

    def test_recent_history_filtering_and_non_colliding_standalone_allocation(self) -> None:
        # 1) Stale Recently Viewed hrefs from a reassigned/removed report are dropped and pruned on reload
        rdir = self.base / "repub-reports"
        rdir.mkdir(mode=0o700)
        (rdir / "alpha-own.html").write_text("<title>Alpha Own</title>", encoding="utf-8")
        (rdir / "reassigned.html").write_text("<title>Reassigned Report</title>", encoding="utf-8")
        (rdir / "beta-own.html").write_text("<title>Beta Own</title>", encoding="utf-8")

        mf_p = self.base / "repub-manifest.json"
        mf_v2 = {
            "schema_version": 2,
            "cases": [
                {
                    "slug": "case-alpha",
                    "name": "合成病例 Alpha",
                    "allowed_files": ["alpha-own.html"],
                    "tiers": [{"tier": 1, "title": "Alpha 当前指南", "primary_href": "alpha-own.html"}],
                    "stages": [{"stage_title": "S1", "items": [{"href": "alpha-own.html", "title": "Alpha 当前指南"}]}],
                },
                {
                    "slug": "case-beta",
                    "name": "合成病例 Beta",
                    "allowed_files": ["beta-own.html", "reassigned.html"],
                    "tiers": [{"tier": 1, "title": "Beta 当前指南", "primary_href": "reassigned.html"}],
                    "stages": [
                        {
                            "stage_title": "S1",
                            "items": [
                                {"href": "reassigned.html", "title": "Reassigned Report"},
                                {"href": "beta-own.html", "title": "Beta Own"},
                            ],
                        }
                    ],
                },
            ],
        }
        mf_p.write_text(json.dumps(mf_v2, ensure_ascii=False), encoding="utf-8")
        portal_index.build_portal_index(rdir, manifest_path=mf_p)
        alpha_html = (rdir / "case-alpha.html").read_text(encoding="utf-8")
        self.assertIn("VALID_TRACKED_HREFS", alpha_html)
        self.assertNotIn("reassigned.html", alpha_html)

        node_bin = shutil.which("node")
        if node_bin:
            m_script = re.search(r"<script>(.*)</script>", alpha_html, re.DOTALL)
            self.assertIsNotNone(m_script)
            tracked_hrefs = re.findall(r'<a\b[^>]*\bhref="([^"]+)"[^>]*\bdata-track-title="([^"]+)"', alpha_html)
            self.assertTrue(tracked_hrefs)
            harness = r"""
const fs = require('fs');
const vm = require('vm');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
function runScenario(initialStore, clickFakeHref) {
  const store = Object.assign({}, initialStore);
  const anchors = payload.anchors.map(([href, title]) => ({
    getAttribute: (k) => (k === 'href' ? href : (k === 'data-track-title' ? title : null)),
  }));
  const recentBar = { hidden: false };
  const rendered = [];
  const recentLinks = {
    replaceChildren() { rendered.length = 0; },
    appendChild(el) { rendered.push({ href: el.href, text: el.textContent }); },
  };
  let clickHandler = null;
  const ctx = {
    window: { location: { hash: '', origin: 'http://127.0.0.1:8088', href: 'http://127.0.0.1:8088/case-alpha.html' }, addEventListener() {}, matchMedia: () => ({ matches: false }) },
    history: { replaceState() {} },
    navigator: {},
    localStorage: {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    },
    document: {
      documentElement: { getAttribute: () => null, setAttribute() {} },
      getElementById: (id) => (id === 'recent-bar' ? recentBar : (id === 'recent-links' ? recentLinks : null)),
      querySelectorAll: (sel) => (sel === 'a[data-track-title]' ? anchors : []),
      createElement: () => ({ style: {}, setAttribute() {}, focus() {}, select() {} }),
      addEventListener: (ev, fn) => { if (ev === 'click') clickHandler = fn; },
      body: { appendChild() {}, removeChild() {} },
    },
    URL,
    setTimeout: () => 1,
    clearTimeout() {},
  };
  vm.runInNewContext(payload.script, ctx);
  if (clickFakeHref && clickHandler) {
    clickHandler({
      target: {
        closest: (sel) => sel === 'a[data-track-title]' ? {
          getAttribute: (k) => (k === 'data-track-title' ? 'Injected Stale' : clickFakeHref),
        } : null,
      },
    });
  }
  return { hidden: recentBar.hidden, rendered, stored: store['medcare-recent-case-alpha'] ?? null };
}
const staleOnly = runScenario({
  'medcare-recent-case-alpha': JSON.stringify([{ title: 'Reassigned Report', href: '/reassigned.html' }]),
}, '/reassigned.html');
const mixed = runScenario({
  'medcare-recent-case-alpha': JSON.stringify([
    { title: 'Reassigned Report', href: '/reassigned.html' },
    { title: 'Alpha 当前指南', href: '/alpha-own.html' },
  ]),
}, null);
console.log(JSON.stringify({ staleOnly, mixed }));
"""
            js_in = self.base / "portal-js-payload.json"
            js_runner = self.base / "portal-js-runner.js"
            js_in.write_text(json.dumps({"script": m_script.group(1), "anchors": tracked_hrefs}), encoding="utf-8")
            js_runner.write_text(harness, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(js_in)], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            js_res = json.loads(proc.stdout)
            self.assertTrue(js_res["staleOnly"]["hidden"])
            self.assertEqual(js_res["staleOnly"]["rendered"], [])
            self.assertIsNone(js_res["staleOnly"]["stored"])
            self.assertFalse(js_res["mixed"]["hidden"])
            self.assertEqual([x["href"] for x in js_res["mixed"]["rendered"]], ["/alpha-own.html"])
            self.assertEqual(json.loads(js_res["mixed"]["stored"]), [{"title": "Alpha 当前指南", "href": "/alpha-own.html"}])

        # 2) Numbered discovery slug (01-alpha) & report/alias collisions allocate safe standalone filenames
        ndir = self.base / "numbered-disc"
        pout = self.base / "numbered-portal-out"
        (ndir / "01-alpha").mkdir(parents=True)
        (ndir / "case-alpha").mkdir(parents=True)
        (ndir / "case-beta").mkdir(parents=True)
        (ndir / "case-gamma").mkdir(parents=True)
        (ndir / "01-summary.html").write_text("<title>Flat Summary</title>", encoding="utf-8")
        (ndir / "case-beta.html").write_text("<title>Flat Beta Collision</title>", encoding="utf-8")
        (ndir / "01-alpha/01-family-2027-01-02.html").write_text("<title>01 Alpha Family</title>", encoding="utf-8")
        (ndir / "case-alpha/01-mdt-2027-01-02.html").write_text("<title>Case Alpha MDT</title>", encoding="utf-8")
        (ndir / "case-beta/01-family-2027-01-02.html").write_text("<title>Case Beta Family</title>", encoding="utf-8")
        (ndir / "case-gamma/01-family-2027-01-02.html").write_text("<title>Case Gamma Family</title>", encoding="utf-8")
        aliases_f = self.base / "num-aliases.json"
        aliases_f.write_text(json.dumps({"case-gamma.html": "01-summary.html"}), encoding="utf-8")

        res_num = portal_index.build_portal_index(ndir, out_dir=pout, aliases_file=aliases_f)
        sp_names = {Path(p).name for p in res_num["standalone_pages"]}
        self.assertEqual(
            sp_names,
            {"case-01-alpha.html", "case-alpha.html", "case-beta-portal.html", "case-gamma-portal.html"},
        )
        self.assertFalse((pout / "01-alpha.html").exists())
        root_idx = (pout / "index.html").read_text(encoding="utf-8")
        self.assertIn("/case-01-alpha.html", root_idx)
        self.assertNotIn('href="/01-alpha.html"', root_idx)

        # Manifest validation rejects explicit standalone_file colliding with report, alias, index.html, or NN- prefix
        for bad_sf in ("01-summary.html", "case-gamma.html", "index.html", "01-custom.html"):
            bad_mf = self.base / "bad-sf-mf.json"
            bad_mf.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "cases": [
                            {
                                "slug": "case-alpha",
                                "name": "Alpha",
                                "case_dir": "case-alpha",
                                "standalone_file": bad_sf,
                                "tiers": [{"tier": 1, "title": "T1", "primary_href": "case-alpha/01-mdt-2027-01-02.html"}],
                                "stages": [{"stage_title": "S1", "items": [{"href": "case-alpha/01-mdt-2027-01-02.html", "title": "T1"}]}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError, msg=bad_sf):
                portal_index.build_portal_index(ndir, out_dir=pout, manifest_path=bad_mf, aliases_file=aliases_f)


if __name__ == "__main__":
    unittest.main()
