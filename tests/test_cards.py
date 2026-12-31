"""Zero-PHI unit tests for MedCare v2.1 deterministic mobile card workflow (`medcare build-cards`)."""
import contextlib
import io
import json
import os
import struct
import tempfile
import textwrap
import unittest
import zlib
from pathlib import Path

from medcare_engine import cards, cli, reconcile


def _minimal_png_bytes() -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xf0\xf7\xf4")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _sample_deck_spec(*, exam_items: int = 2, prompt: str | None = None, illustration: str = "") -> dict:
    base_exams = [
        {
            "action": "呈交外院旧片与原始报告供医生核验",
            "body": "带齐基层医院既往光盘与化验原单，请接诊医生看片判断清晰度与序列是否达标、==是否需要重拍==。",
        },
        {
            "action": "请教面诊后需完善的检查项目",
            "body": "请接诊医生结合查体决定今日需要开具的检查方案，并确认检查前 ==是否需要空腹==。",
        },
        {
            "action": "请教复诊看结果的时间安排",
            "body": "询问各项报告预计出具时间以及下次当面复诊评估的挂号窗口。",
        },
    ]
    exams = [base_exams[(i - 1) % len(base_exams)] for i in range(1, exam_items + 1)]
    return {
        "deck_title": "合成门诊看诊与照护卡组",
        "subtitle": "零隐私合成演示数据",
        "patient_display": "示例甲先生",
        "cards": [
            {
                "kind": "route",
                "slug": "clinic-route",
                "title": "到院先做三件事",
                "subtitle": "带齐既有客观资料",
                "callout": "先测基础生命体征并备好既往光盘与原单，再进诊室请医生看片判断。",
                "illustration": illustration,
                **({"illustration_prompt": prompt} if prompt is not None else {}),
                "items": [
                    {"action": "护士站报到测量", "body": "到达诊区后先测 ==身高体重== 与指脉氧并记在首页。"},
                    {"action": "备好原装药盒", "body": "未获主诊医师当面确认前切勿自行停改日常用药。", "highlights": ["原装药盒"]},
                ],
            },
            {
                "kind": "script",
                "title": "面诊请教医生的三个问题",
                "items": [
                    "第一问：外院带来的旧片清晰度与序列是否够用，是否需要在本院重拍核磁或加做检查？",
                    "第二问：结合今日查体与既往化验，目前还需要补充哪几项检查来明确评估？",
                ],
            },
            {"kind": "exams", "title": "既有资料核对与检查请示", "items": exams},
            {"kind": "notes", "title": "当面医嘱手写确认", "items": ["复诊时间：请医生确认下次复查窗口并记录。"]},
            {"kind": "care", "title": "回家日常观察要点", "items": ["每日记录：早晚固定时间记录体温与饮水进食情况。"]},
        ],
    }


class TestMobileCardsWorkflow(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        rc = 0
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                cli.main(argv)
            except SystemExit as exc:
                rc = int(exc.code or 0)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_golden_path_html_gallery_svg_fallback_and_zero_layer_layout(self):
        spec_path = self.base / "deck.json"
        prompts_path = self.base / "prompts.json"
        out_dir = self.base / "cards-out"
        spec_path.write_text(json.dumps(_sample_deck_spec(), ensure_ascii=False), encoding="utf-8")

        rc, stdout, stderr = self._run_cli([
            "build-cards", str(spec_path), "--out", str(out_dir), "--export-prompts", str(prompts_path), "--json"
        ])
        self.assertEqual(rc, 0, stderr)
        manifest = json.loads(stdout)
        self.assertEqual(manifest["schema"], cards.CARDS_SCHEMA)
        self.assertEqual(manifest["render_status"], "html_only")
        self.assertEqual(manifest["cards_count"], 5)
        self.assertEqual(manifest["png_files"], [])
        self.assertEqual(manifest["warnings"], [])
        self.assertTrue(manifest["clinical_humility_verified"])
        self.assertEqual(manifest["mandatory_disclaimer"], cards.MANDATORY_CLINICAL_DISCLAIMER)
        self.assertTrue((out_dir / "manifest.json").is_file())

        c1_html = (out_dir / "card-01-clinic-route.html").read_text(encoding="utf-8")
        self.assertIn("width: 1080px;", c1_html)
        self.assertIn("font-size: 62px;", c1_html)
        self.assertIn("font-size: 42px;", c1_html)
        self.assertIn("font-weight: 400;", c1_html)
        self.assertIn("object-fit: contain;", c1_html)
        self.assertIn('<mark class="l3-hl">身高体重</mark>', c1_html)
        self.assertIn('<mark class="l3-hl">原装药盒</mark>', c1_html)
        self.assertIn("<svg ", c1_html)
        self.assertIn(cards.MANDATORY_CLINICAL_DISCLAIMER, c1_html)

        gallery_html = (out_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('download="card-01-clinic-route.html"', gallery_html)
        self.assertIn("data:text/html;base64,", gallery_html)
        self.assertIn(cards.MANDATORY_CLINICAL_DISCLAIMER, gallery_html)

        prompts_doc = json.loads(prompts_path.read_text(encoding="utf-8"))
        self.assertTrue(prompts_doc["zero_phi_verified"])
        self.assertEqual(len(prompts_doc["prompts"]), 5)
        for entry in prompts_doc["prompts"]:
            self.assertIn(cards.REQUIRED_NO_TEXT_SUFFIX, entry["prompt"])
            self.assertNotIn("示例甲", entry["prompt"])

        lay = reconcile.audit_html_layout(out_dir, zero_layer=True)
        self.assertEqual(lay["verdict"], "PASS", lay["violations"])

    def test_zero_phi_prompt_guardrail_blocks_phi_and_passes_generic_scene(self):
        clean = cards.validate_illustration_prompt(
            "Warm flat medical illustration of an outpatient hallway reception desk",
            patient_display="示例甲先生",
        )
        self.assertTrue(clean.endswith(cards.REQUIRED_NO_TEXT_SUFFIX))
        self.assertEqual(clean.count("zero text"), 1)
        self.assertEqual(cards.validate_illustration_prompt(clean, patient_display="示例甲先生").count("zero text"), 1)

        bad_prompts = [
            "Clinic corridor illustration for 示例甲 waiting at desk",
            "Outpatient visit card scheduled on 2026-12-31 morning",
            "门诊导诊插画 2027年1月5日 复诊",
            "Contact family phone 13800138000 at reception",
            "ID card 11010119600101123X registration desk",
            "Jaundice trend chart showing TBIL 185.4 umol/L",
            "Lab tube with albumin 31 g/L label",
            "化验单提示总胆红素 128",
            "Blood pressure monitor showing 148/92",
            "Fullwidth bypass ２０２６-１２-３１ or ＴＢＩＬ １８５",
            "Ward bed 12床 elderly 72岁 scene",
        ]
        for bp in bad_prompts:
            with self.subTest(prompt=bp), self.assertRaises(cards.ZeroPhiPromptError):
                cards.validate_illustration_prompt(bp, patient_display="示例甲先生")

        leaky_spec = self.base / "leaky.json"
        leaky_spec.write_text(json.dumps(_sample_deck_spec(prompt="TBIL 120 umol/L scene")), encoding="utf-8")
        rc, stdout, _ = self._run_cli(["build-cards", str(leaky_spec), "--out", str(self.base / "leaky-out"), "--json"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(stdout)["status"], "ERROR")

    def test_choice_overload_guardrail_blocks_above_two_exams_by_default(self):
        spec_3 = self.base / "three-exams.json"
        spec_3.write_text(json.dumps(_sample_deck_spec(exam_items=3), ensure_ascii=False), encoding="utf-8")

        rc_block, stdout_b, _ = self._run_cli(["build-cards", str(spec_3), "--out", str(self.base / "blocked"), "--json"])
        self.assertEqual(rc_block, 1)
        self.assertIn("max_essential_exams=2", json.loads(stdout_b)["error"])

        out_allow = self.base / "allowed"
        rc_ok, stdout_ok, stderr_ok = self._run_cli([
            "build-cards", str(spec_3), "--out", str(out_allow), "--allow-extra-exams", "--json"
        ])
        self.assertEqual(rc_ok, 0, stderr_ok)
        res = json.loads(stdout_ok)
        self.assertEqual(len(res["warnings"]), 1)
        self.assertEqual(res["warnings"][0]["code"], "EXAM_CHOICE_OVERLOAD")
        self.assertEqual(res["warnings"][0]["exam_count"], 3)

    def test_clinical_humility_guardrail_blocks_exam_prescribing_and_repeat_scan_veto(self):
        humble_lines = [
            "带齐外院影像光盘与化验单，请接诊医生看片判断清晰度与序列是否达标",
            "请教医生：基层医院旧片是否够用，是否需要在本院重拍核磁或补做增强CT？",
            "本卡仅做客观病历整理与面诊提问参考",
        ]
        for hl in humble_lines:
            cards.validate_card_clinical_humility(hl)

        forbidden_lines = [
            "已有外院片子，不用重复拍核磁",
            "旧片带了就不用重拍",
            "今天门诊不必重拍CT",
            "无需重拍磁共振",
            "先只拍站立位X光即可",
            "只需拍一张普通平片",
            "必查1：肝肾功能全套",
            "必查2：上腹部彩超",
            "门诊必开这两项化验",
            "进诊室必须开单做增强核磁",
            "只请医生先开这2项检查",
            "请医生只开基础血常规",
            "No need to repeat MRI at this visit",
            "Only order standing X-ray today",
            "明日起立即停用阿司匹林",
        ]
        for bad in forbidden_lines:
            with self.subTest(line=bad), self.assertRaises(cards.ClinicalCardOverreachError):
                cards.validate_card_clinical_humility(bad)

        bad_spec = _sample_deck_spec()
        bad_spec["cards"][2]["items"][0]["body"] = "已有基层医院旧片，不用重复拍核磁，只拍站立位X光。"
        bad_path = self.base / "overreach.json"
        bad_path.write_text(json.dumps(bad_spec, ensure_ascii=False), encoding="utf-8")
        rc, stdout, _ = self._run_cli(["build-cards", str(bad_path), "--out", str(self.base / "overreach-out"), "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("clinical humility violation", json.loads(stdout)["error"])

    def test_pluggable_image_studio_renderer_and_honest_html_only_fallback(self):
        illus_png = self.base / "icon.png"
        illus_png.write_bytes(_minimal_png_bytes())
        spec_path = self.base / "render-spec.json"
        spec_doc = _sample_deck_spec(illustration="icon.png")
        spec_doc["cards"] = spec_doc["cards"][:1]
        spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")

        old_env = os.environ.pop("MEDCARE_IMAGE_STUDIO_CLI", None)
        try:
            no_cli_out = self.base / "no-cli-out"
            rc_h, stdout_h, _ = self._run_cli(["build-cards", str(spec_path), "--out", str(no_cli_out), "--render-png", "--json"])
            self.assertEqual(rc_h, 0)
            res_h = json.loads(stdout_h)
            self.assertEqual(res_h["render_status"], "html_only")
            self.assertEqual(list(no_cli_out.glob("*.png")), [])

            log_file = self.base / "calls.jsonl"
            mock_cli = self.base / "mock_image_studio.py"
            png_hex = _minimal_png_bytes().hex()
            mock_cli.write_text(
                textwrap.dedent(f"""\
                #!/usr/bin/env python3
                import json, pathlib, sys
                with open({str(log_file)!r}, "a", encoding="utf-8") as fp:
                    fp.write(json.dumps(sys.argv[1:]) + "\\n")
                cmd = sys.argv[1]
                if cmd == "lint":
                    print(json.dumps({{"passed": True, "canvas": {{"w": 1080, "h": 1120}}}}))
                elif cmd == "render":
                    out_idx = sys.argv.index("--out") + 1
                    pathlib.Path(sys.argv[out_idx]).write_bytes(bytes.fromhex({png_hex!r}))
                    print(json.dumps({{"ok": True, "render": {{"out": sys.argv[out_idx]}}}}))
                """),
                encoding="utf-8",
            )
            mock_cli.chmod(0o755)

            png_out = self.base / "png-out"
            rc_p, stdout_p, stderr_p = self._run_cli([
                "build-cards", str(spec_path), "--out", str(png_out),
                "--render-png", "--image-studio", str(mock_cli), "--json",
            ])
            self.assertEqual(rc_p, 0, stderr_p)
            res_p = json.loads(stdout_p)
            self.assertEqual(res_p["render_status"], "rendered_png")
            self.assertEqual(len(res_p["png_files"]), 1)
            self.assertEqual(res_p["cards"][0]["tight_height_px"], 1128)

            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(calls[0][0], "lint")
            self.assertEqual(calls[1][:2], ["render", "--html"])
            self.assertIn("1128", calls[1])
            self.assertIn("--lint", calls[1])
            gallery_p = (png_out / "index.html").read_text(encoding="utf-8")
            self.assertIn("data:image/png;base64,", gallery_p)
            self.assertIn('download="card-01-clinic-route.png"', gallery_p)

            sym_spec = self.base / "sym-spec.json"
            sym_spec.symlink_to(spec_path)
            rc_s, _, _ = self._run_cli(["build-cards", str(sym_spec), "--out", str(self.base / "sym-out"), "--json"])
            self.assertEqual(rc_s, 1)
        finally:
            if old_env is not None:
                os.environ["MEDCARE_IMAGE_STUDIO_CLI"] = old_env


if __name__ == "__main__":
    unittest.main()
