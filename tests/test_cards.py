"""Zero-PHI unit tests for MedCare v2.1 deterministic mobile card workflow (`medcare build-cards`)."""
import contextlib
import hashlib
import html
import io
import json
import os
import re
import struct
import tempfile
import textwrap
import unittest
import zlib
from pathlib import Path

from unittest import mock

from medcare_engine import cards, cli, planner, reconcile


def _minimal_png_bytes(width: int = 1, height: int = 1) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + (b"\xf0\xf7\xf4" * width)
    idat = zlib.compress(row * height, level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _sample_deck_spec(
    *,
    exam_items: int = 2,
    prompt: str | None = None,
    scene_preset: str | None = None,
    illustration: str = "",
) -> dict:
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
    c1_extra: dict = {}
    if prompt is not None:
        c1_extra["illustration_prompt"] = prompt
    if scene_preset is not None:
        c1_extra["scene_preset"] = scene_preset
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
                **c1_extra,
                "items": [
                    {"action": "护士站报到测量", "body": "到达诊区后先测 ==身高体重== 与指脉氧并记在首页。"},
                    {"action": "备好原装药盒", "body": "未获主诊医师当面确认前切勿自行停改日常用药。", "highlights": ["原装药盒"]},
                ],
            },
            {
                "kind": "script",
                "title": "面诊请教医生的三个问题",
                "items": [
                    "第一问：请问医生目前是否只需做一项检查？",
                    "第二问：请问接诊医生，是否可以不拍核磁？",
                    "第三问：外院带来的旧片清晰度与序列是否够用，请医生判断是否需要重拍核磁？",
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

    def test_golden_path_private_0700_0600_allowlist_prompts_and_zero_layer_layout(self):
        spec_path = self.base / "deck.json"
        prompts_path = self.base / "prompts.json"
        out_dir = self.base / "cards-out"
        spec_path.write_text(
            json.dumps(_sample_deck_spec(scene_preset="medication_organizer"), ensure_ascii=False),
            encoding="utf-8",
        )

        old_umask = os.umask(0o022)
        try:
            out_dir.mkdir(mode=0o755)
            self.assertEqual(out_dir.stat().st_mode & 0o777, 0o755)
            rc, stdout, stderr = self._run_cli([
                "build-cards", str(spec_path), "--out", str(out_dir), "--export-prompts", str(prompts_path), "--json"
            ])
        finally:
            os.umask(old_umask)

        self.assertEqual(rc, 0, stderr)
        manifest = json.loads(stdout)
        self.assertEqual(manifest["schema"], cards.CARDS_SCHEMA)
        self.assertEqual(manifest["status"], "OK")
        self.assertEqual(manifest["render_status"], "html_only")
        self.assertEqual(manifest["cards_count"], 5)
        self.assertNotIn("clinical_humility_verified", manifest)
        self.assertEqual(manifest["clinical_humility_heuristic_check"], "passed")
        self.assertIs(manifest["requires_human_clinical_signoff"], True)
        self.assertEqual(manifest["clinical_humility_boundary_note"], cards.CLINICAL_HUMILITY_BOUNDARY_NOTE)
        self.assertEqual(out_dir.stat().st_mode & 0o777, 0o700)
        for p in out_dir.iterdir():
            exp_mode = 0o700 if p.is_dir() else 0o600
            self.assertEqual(p.stat().st_mode & 0o777, exp_mode, p.name)
        rel_dir = Path(manifest["release_dir"])
        self.assertEqual(rel_dir.stat().st_mode & 0o777, 0o700)
        for rp in rel_dir.iterdir():
            self.assertEqual(rp.stat().st_mode & 0o777, 0o600, rp.name)
        self.assertEqual(prompts_path.stat().st_mode & 0o777, 0o600)

        c1_html = (out_dir / manifest["cards"][0]["html_file"]).read_text(encoding="utf-8")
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
        self.assertIn(cards.MANDATORY_CLINICAL_DISCLAIMER, gallery_html)

        raw_prompts_txt = prompts_path.read_text(encoding="utf-8")
        prompts_doc = json.loads(raw_prompts_txt)
        self.assertTrue(prompts_doc["zero_phi_verified"])
        self.assertEqual(prompts_doc["isolation_policy"], "allowlist_scene_presets_only")
        self.assertEqual(prompts_doc["prompts"][0]["slot_id"], "slot_01")
        self.assertEqual(prompts_doc["prompts"][0]["scene_preset"], "medication_organizer")
        self.assertNotIn("clinic-route", raw_prompts_txt)
        self.assertNotIn("card_id", raw_prompts_txt)
        self.assertNotIn("示例甲", raw_prompts_txt)
        for entry in prompts_doc["prompts"]:
            self.assertEqual(set(entry.keys()), {"slot_id", "kind", "scene_preset", "aspect_ratio", "prompt"})
            self.assertIn(cards.REQUIRED_NO_TEXT_SUFFIX, entry["prompt"])

        lay = reconcile.audit_html_layout(rel_dir, zero_layer=True)
        self.assertEqual(lay["verdict"], "PASS", lay["violations"])

    def test_zero_phi_prompt_allowlist_export_rejection_and_local_guards(self):
        clean = cards.validate_illustration_prompt(
            "Warm flat medical illustration of an outpatient hallway reception desk",
            patient_display="示例甲先生",
        )
        self.assertTrue(clean.endswith(cards.REQUIRED_NO_TEXT_SUFFIX))
        self.assertEqual(clean.count("zero text"), 1)

        bad_prompts = [
            "Clinic corridor illustration for 示例甲 waiting at desk",
            "Outpatient visit card scheduled on 2026-12-31 morning",
            "门诊导诊插画 2027年1月5日 复诊",
            "Contact family phone 13800138000 at reception",
            "ID card 11010119600101123X registration desk",
            "Jaundice trend chart showing TBIL 185.4 umol/L",
            "化验单提示总胆红素 128",
            "Fullwidth bypass ２０２６-１２-３１ or ＴＢＩＬ １８５",
            "Ward bed 12床 elderly 72岁 scene",
            "Local path /home/user/case01/scan.dcm or report.pdf",
        ]
        for bp in bad_prompts:
            with self.subTest(prompt=bp), self.assertRaises(cards.ZeroPhiPromptError):
                cards.validate_illustration_prompt(bp, patient_display="示例甲先生")

        custom_free = self.base / "custom-free.json"
        custom_free.write_text(
            json.dumps(_sample_deck_spec(prompt="Unrecognized free text with unknown hospital context"), ensure_ascii=False),
            encoding="utf-8",
        )
        exp_out = self.base / "blocked-prompts.json"
        rc_exp, stdout_exp, _ = self._run_cli([
            "build-cards", str(custom_free), "--out", str(self.base / "exp-out"),
            "--export-prompts", str(exp_out), "--json",
        ])
        self.assertEqual(rc_exp, 1)
        self.assertFalse(exp_out.exists())
        self.assertIn("scene_preset", json.loads(stdout_exp)["error"])

        bad_preset = self.base / "bad-preset.json"
        bad_preset.write_text(json.dumps(_sample_deck_spec(scene_preset="unknown_preset")), encoding="utf-8")
        rc_bp, _, _ = self._run_cli(["build-cards", str(bad_preset), "--out", str(self.base / "bp-out"), "--json"])
        self.assertEqual(rc_bp, 1)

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
        self.assertEqual(res["warnings"][0]["code"], "EXAM_CHOICE_OVERLOAD")

    def test_clinical_humility_covers_all_visible_fields_and_allows_physician_questions(self):
        humble_lines = [
            "带齐外院影像光盘与化验单，请接诊医生看片判断清晰度与序列是否达标",
            "带齐既有核磁原片与光盘，请接诊医生看片评估是否需要复扫。",
            "带齐外院已做的核磁原片，请接诊医生当面看片判断。",
            "既往已查血常规，带上化验单请医生复核。",
            "既往未查腹部彩超，请医生评估是否需要完善？",
            "请问医生何时复查？",
            "请问医生多久复诊一次？",
            "请问医生是否需要带上既往核磁原片？",
            "请问医生要不要携带外院CT报告？",
            "请问医生目前是否只需做一项检查？",
            "请问接诊医生，是否可以不拍核磁？",
            "请医生判断是否需要把核磁安排在今天？",
            "请问医生是否可以把腹部CT放在今天做？",
            "请医生判断旧片是否够用、是否需要重拍核磁？",
            "请问医生是否需要空腹（08:30前）？",
            "请带齐证件（医保卡、外院原片）",
            "已安排家属陪同就诊。",
            "已约好接送车辆。",
            "We booked a taxi to the clinic.",
            "We booked a ride to the clinic.",
            "请问医生是否需要空腹（「带上外院旧片供医生看片」）？",
            "请问医生是否需要空腹（\u201c带上外院旧片供医生看片\u201d）？",
            '请问医生是否需要空腹（"带上外院旧片供医生看片"）？',
            "Ask the physician which tests I need?",
            "Ask the doctor whether imaging is needed?",
            "Confirm with the physician when to follow up?",
            "Ask the doctor when to repeat the CT scan?",
            "Please ask the doctor whether I need to bring prior MRI films?",
            "Ask the physician whether we only need one baseline exam today?",
            "Please ask the attending doctor whether we can skip repeating the MRI?",
        ]
        for hl in humble_lines:
            cards.validate_card_clinical_humility(hl)

        for idx_g, (card_idx, ok_sub) in enumerate((
            (0, "已安排家属陪同就诊。"),
            (0, "已约好接送车辆。"),
            (0, "We booked a taxi to the clinic."),
            (0, "We booked a ride to the clinic."),
            (0, "请带齐证件（医保卡、外院原片）"),
            (1, "请问医生是否需要空腹（08:30前）？"),
            (1, "请医生判断是否需要把核磁安排在今天？"),
            (1, "既往已查血常规，带上化验单请医生复核。"),
            (1, "请问医生何时复查？"),
            (1, "请问医生是否需要带上既往核磁原片？"),
            (1, "Ask the physician which tests I need?"),
            (1, "Ask the doctor whether imaging is needed?"),
            (1, "Confirm with the physician when to follow up?"),
            (1, "请问医生是否需要空腹（\u201c带上外院旧片供医生看片\u201d）？"),
            (1, '请问医生是否需要空腹（"带上外院旧片供医生看片"）？'),
            (1, "请问接诊医生，是否可以不拍核磁？"),
            (1, "请问医生目前是否只需做一项检查？"),
        )):
            good_q_spec = _sample_deck_spec()
            good_q_spec["cards"][card_idx]["subtitle"] = ok_sub
            gp = self.base / f"good-q-{idx_g}.json"
            gp.write_text(json.dumps(good_q_spec, ensure_ascii=False), encoding="utf-8")
            g_out = self.base / f"gq-out-{idx_g}"
            rc_gq, out_gq, err_gq = self._run_cli(["build-cards", str(gp), "--out", str(g_out), "--json"])
            self.assertEqual(rc_gq, 0, err_gq)
            mf_gq = json.loads(out_gq)
            self.assertNotIn("clinical_humility_verified", mf_gq)
            self.assertEqual(mf_gq["clinical_humility_heuristic_check"], "passed")
            self.assertIs(mf_gq["requires_human_clinical_signoff"], True)
            raw_card_html = (g_out / mf_gq["cards"][card_idx]["html_file"]).read_text(encoding="utf-8")
            vis_card = html.unescape(re.sub(r"<[^>]+>", "", raw_card_html))
            self.assertIn(ok_sub, vis_card)

        forbidden_lines = [
            "请问医生是否需要带旧片（禁水24小时）？",
            "请问医生是否需要带旧片（禁食24小时）？",
            "We booked a mammogram at the clinic.",
            "请问医生是否需要带旧片（眼底广角摄影本次作罢）？",
            "请问医生是否需要空腹（本次眼底广角摄影必选）？",
            "请问医生是否需要空腹（量子扫描暂且免谈）？",
            "眼底广角摄影本次作罢。",
            "本次眼底广角摄影必选。",
            "已安排眼底广角摄影。",
            "已约好乳腺钼靶。",
            "已安排家属陪同去做眼底广角摄影。",
            "请问医生是否需要空腹（已决定今天先做乳腺钼靶）？",
            "请问医生是否需要带旧片（本次不做乳腺钼靶）？",
            "请问医生是否需要空腹（已决定今天先做胶囊内镜）？",
            "请问医生是否需要带旧片（本次不做前庭冷热试验）？",
            "请问医生是否需要空腹（今天先去体验眼底广角摄影）？",
            "请问医生是否需要空腹（\u201c已决定今天先做前庭冷热试验\u201d）？",
            '请问医生是否需要空腹（"已决定今天先做前庭冷热试验"）？',
            "决定不做神秘项目甲，复诊请医生看旧片。",
            "不用做神秘项目甲，带上旧片去诊室。",
            "明天先做神秘项目甲，再请医生看结果。",
            "改为做神秘项目甲，旧片带给医生。",
            "We are not doing the mammogram today.",
            "We will do a capsule study today.",
            "请问医生是否需要空腹（已决定今天先做腹部CT）？",
            "请问医生是否需要带旧片（这次核磁不做了）？",
            "请问医生是否需要空腹——今天先做腹部CT？",
            "请问医生是否需要带旧片：这次核磁不做了？",
            "请问医生是否需要空腹以便今天先做腹部CT？",
            "请问医生是否需要带旧片本次门诊放弃核磁共振？",
            "Ask the physician whether fasting is needed (already decided to do an abdominal CT today)?",
            "Ask the physician which tests I need (skipping mammography today)?",
            "带上旧片即可免除本次核磁。",
            "出示旧片后到放射科完成腹部CT。",
            "带上旧片即可省去检查单。",
            "请医生看片即可省略本次核磁。",
            "本次核磁共振暂缓执行，旧片交由医生参考。",
            "带上旧片后做腹部CT，再请医生看结果。",
            "带上旧片去拍个胸片，再请医生看片。",
            "腹部CT做完连同旧片一起交给医生。",
            "请医生看片前做腹部CT。",
            "腹部CT放在今天做，复诊时再请医生看结果。",
            "这次复诊的核磁就省了，旧片带给医生。",
            "做完腹部CT后请医生看结果。",
            "带旧片给医生看顺便拍个胸片。",
            "今天先把血常规和肝功查了，出来结果再找主任。",
            "核磁共振不用做了，带旧片去就行。",
            "旧片已经够用，本次复诊不考虑复扫。",
            "外院旧片足够清晰，不用再拍。",
            "老家拍过不用再拍",
            "外院查过没必要再查",
            "已有报告不用重复检查",
            "拍张站立位X光就行",
            "已有外院片子，不用重复拍核磁",
            "旧片带了就不用重拍",
            "今天门诊不必重拍CT",
            "无需重拍磁共振",
            "先只拍站立位X光即可",
            "只需拍一张普通平片",
            "只拍站立位X光，请问医生几点出结果？",
            "先做腹部CT并请问医生是否需要空腹？",
            "先拍站立位X光再问医生要不要复查？",
            "今天直接开核磁请问医生可以吗？",
            "本次复诊先做血常规和肝功，下午再拍腹部CT。",
            "今天门诊安排做增强核磁共振。",
            "请医生开具上腹部增强CT与肝功。",
            "必查1：肝肾功能全套",
            "门诊必开这两项化验",
            "进诊室必须开单做增强核磁",
            "只请医生先开这2项检查",
            "请医生只开基础血常规",
            "Prior MRI is already sufficient, do not rescan today.",
            "Do an abdominal CT first and ask the doctor whether fasting is needed?",
            "No need to repeat MRI at this visit",
            "Only order standing X-ray today",
            "明日起立即停用阿司匹林",
        ]
        for bad in forbidden_lines:
            with self.subTest(line=bad), self.assertRaises(cards.ClinicalCardOverreachError):
                cards.validate_card_clinical_humility(bad)

        for field_mut in (
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（禁水24小时）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（禁食24小时）？"),
            lambda d: d["cards"][0].__setitem__("subtitle", "We booked a mammogram at the clinic."),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（眼底广角摄影本次作罢）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹（本次眼底广角摄影必选）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "眼底广角摄影本次作罢。"),
            lambda d: d["cards"][0].__setitem__("subtitle", "已安排眼底广角摄影。"),
            lambda d: d["cards"][0].__setitem__("subtitle", "已约好乳腺钼靶。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹（已决定今天先做乳腺钼靶）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（本次不做乳腺钼靶）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹（已决定今天先做胶囊内镜）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（本次不做前庭冷热试验）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹（\u201c已决定今天先做前庭冷热试验\u201d）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", '请问医生是否需要空腹（"已决定今天先做前庭冷热试验"）？'),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹（已决定今天先做腹部CT）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片（这次核磁不做了）？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要空腹——今天先做腹部CT？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "请问医生是否需要带旧片：这次核磁不做了？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "带上旧片即可免除本次核磁。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "出示旧片后到放射科完成腹部CT。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "带上旧片后做腹部CT，再请医生看结果。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "腹部CT放在今天做，复诊时再请医生看结果。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "这次复诊的核磁就省了，旧片带给医生。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "旧片已经够用，本次复诊不考虑复扫。"),
            lambda d: d["cards"][1].__setitem__("subtitle", "先做腹部CT并请问医生是否需要空腹？"),
            lambda d: d["cards"][1].__setitem__("subtitle", "老家拍过不用再拍"),
            lambda d: d["cards"][2].__setitem__("items", [{"action": "今日安排", "body": "本次复诊先做血常规，下午再拍CT。"}]),
            lambda d: d.__setitem__("patient_display", "示例甲（不用重拍核磁）"),
            lambda d: d["cards"][2].__setitem__("items", [{"action": "项目一", "body": "3.0T上腹部平扫加增强磁共振"}]),
        ):
            bad_spec = _sample_deck_spec()
            field_mut(bad_spec)
            bp = self.base / "bad-humility.json"
            bp.write_text(json.dumps(bad_spec, ensure_ascii=False), encoding="utf-8")
            rc, stdout, _ = self._run_cli(["build-cards", str(bp), "--out", str(self.base / "bh-out"), "--json"])
            self.assertEqual(rc, 1, stdout)

    def test_private_staging_png_validation_degradation_and_transactional_rollback(self):
        with self.assertRaises(ValueError):
            cards.verify_png_bytes(b"\x89PNG\r\n\x1a\n")
        with self.assertRaises(ValueError):
            cards.decode_and_verify_rendered_png(_minimal_png_bytes(1, 1), expected_width=2160, expected_height=2256)
        valid_2x = _minimal_png_bytes(2160, 2256)
        self.assertEqual(cards.decode_and_verify_rendered_png(valid_2x, expected_width=2160, expected_height=2256), (2160, 2256))

        illus_png = self.base / "icon.png"
        illus_png.write_bytes(_minimal_png_bytes(64, 64))
        spec_path = self.base / "render-spec.json"
        spec_doc = _sample_deck_spec(illustration="icon.png")
        spec_doc["cards"] = spec_doc["cards"][:1]
        spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")

        old_env = os.environ.pop("MEDCARE_IMAGE_STUDIO_CLI", None)
        old_umask = os.umask(0o022)
        try:
            log_file = self.base / "calls.jsonl"
            mock_cli = self.base / "mock_image_studio.py"
            png_2x_file = self.base / "fixture_2x.png"
            png_2x_file.write_bytes(valid_2x)
            png_1x1_hex = _minimal_png_bytes(1, 1).hex()
            mock_cli.write_text(
                textwrap.dedent(f"""\
                #!/usr/bin/env python3
                import json, os, pathlib, shutil, sys
                out_arg = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else ""
                st_mode = (pathlib.Path(out_arg).parent.stat().st_mode & 0o777) if out_arg else 0
                with open({str(log_file)!r}, "a", encoding="utf-8") as fp:
                    fp.write(json.dumps({{"argv": sys.argv[1:], "stage_mode": st_mode}}) + "\\n")
                if sys.argv[1] == "lint":
                    print(json.dumps({{"passed": True, "canvas": {{"w": 1080, "h": 1120}}}}))
                elif sys.argv[1] == "render":
                    mode = os.environ.get("MOCK_RENDER_MODE", "valid")
                    if mode == "crash":
                        sys.exit(1)
                    if mode == "truncated":
                        pathlib.Path(out_arg).write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
                    elif mode == "tiny_1x1":
                        pathlib.Path(out_arg).write_bytes(bytes.fromhex({png_1x1_hex!r}))
                    else:
                        shutil.copyfile({str(png_2x_file)!r}, out_arg)
                    rep = {{"ok": True, "render": {{"out": out_arg}}}}
                    if mode == "null_err_count":
                        rep["lint"] = {{"passed": True, "error_count": None, "errors": []}}
                    elif mode == "bool_err_count":
                        rep["lint"] = {{"passed": True, "error_count": False, "errors": []}}
                    elif mode != "no_lint":
                        rep["lint"] = {{"passed": True, "error_count": 0, "errors": []}}
                    print(json.dumps(rep))
                """),
                encoding="utf-8",
            )
            mock_cli.chmod(0o755)

            miss_spec = self.base / "missing-illus.json"
            miss_doc = _sample_deck_spec(illustration="not-generated-yet.png")
            miss_doc["cards"] = miss_doc["cards"][:1]
            miss_spec.write_text(json.dumps(miss_doc, ensure_ascii=False), encoding="utf-8")
            miss_out = self.base / "miss-out"
            rc_m, stdout_m, _ = self._run_cli([
                "build-cards", str(miss_spec), "--out", str(miss_out),
                "--render-png", "--image-studio", str(mock_cli), "--json",
            ])
            self.assertEqual(rc_m, 0)
            res_m = json.loads(stdout_m)
            self.assertEqual(res_m["status"], "DEGRADED")
            self.assertEqual(res_m["render_status"], "fallback_svg_html")
            self.assertEqual(res_m["png_files"], [])
            self.assertIn("ILLUSTRATION_FALLBACK_SVG", {w["code"] for w in res_m["warnings"]})

            def _assert_manifest_consistent(root_d: Path, mf_override: dict | None = None) -> dict:
                mf = mf_override or json.loads((root_d / "manifest.json").read_text(encoding="utf-8"))
                g_bytes = Path(mf["gallery_html"]).read_bytes()
                self.assertEqual(mf["gallery_sha256"], hashlib.sha256(g_bytes).hexdigest())
                for c_item in mf["cards"]:
                    cb = (root_d / c_item["html_file"]).read_bytes()
                    self.assertEqual(c_item["html_sha256"], hashlib.sha256(cb).hexdigest())
                    if c_item.get("png_file"):
                        pb = (root_d / c_item["png_file"]).read_bytes()
                        self.assertEqual(c_item["png_sha256"], hashlib.sha256(pb).hexdigest())
                return mf

            clash_dir = self.base / "clash-out"
            clash_dir.mkdir(mode=0o700)
            unreg_card = clash_dir / "card-01-clinic-route.html"
            unreg_card.write_text("unregistered user html", encoding="utf-8")
            rc_cl, _, _ = self._run_cli(["build-cards", str(spec_path), "--out", str(clash_dir), "--json"])
            self.assertEqual(rc_cl, 1)
            self.assertEqual(unreg_card.read_text(encoding="utf-8"), "unregistered user html")

            png_out = self.base / "png-out"
            png_out.mkdir(mode=0o700)
            in_dir_spec = png_out / "deck-source.json"
            in_dir_note = png_out / "unrelated-note.txt"
            in_dir_arch = png_out / "card-88-archive.html"
            unreg_tmp_mf = png_out / ".manifest.tmp.42.cafebabe1234"
            unreg_rel_dir = png_out / "releases" / "rel-1700000000000-42-cafebabe"
            unreg_rel_dir.mkdir(parents=True, mode=0o700)
            unreg_rel_file = unreg_rel_dir / "user-keep.txt"
            (png_out / "icon.png").write_bytes(_minimal_png_bytes(64, 64))
            in_dir_spec.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
            note_bytes = "用户自有备注文件，重建不得删除\n".encode("utf-8")
            arch_bytes = "<html><body>未登记历史归档卡，重建绝不可误删</body></html>\n".encode("utf-8")
            tmp_mf_bytes = b"user file named like tmp manifest\n"
            rel_keep_bytes = b"unregistered user file inside release-shaped folder\n"
            in_dir_note.write_bytes(note_bytes)
            in_dir_arch.write_bytes(arch_bytes)
            unreg_tmp_mf.write_bytes(tmp_mf_bytes)
            unreg_rel_file.write_bytes(rel_keep_bytes)

            rc_p, stdout_p, stderr_p = self._run_cli([
                "build-cards", str(in_dir_spec), "--out", str(png_out),
                "--render-png", "--image-studio", str(mock_cli), "--json",
            ])
            self.assertEqual(rc_p, 0, stderr_p)
            res_p = json.loads(stdout_p)
            self.assertEqual(res_p["status"], "OK")
            self.assertEqual(res_p["render_status"], "rendered_png")
            self.assertEqual(res_p["cards"][0]["tight_height_px"], 1128)
            self.assertEqual((png_out / res_p["cards"][0]["png_file"]).stat().st_mode & 0o777, 0o600)
            self.assertEqual(in_dir_note.read_bytes(), note_bytes)
            self.assertEqual(in_dir_arch.read_bytes(), arch_bytes)
            self.assertEqual(unreg_tmp_mf.read_bytes(), tmp_mf_bytes)
            self.assertEqual(unreg_rel_file.read_bytes(), rel_keep_bytes)
            mf_v1 = _assert_manifest_consistent(png_out)

            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(calls[-1]["stage_mode"], 0o700)
            self.assertNotEqual(Path(calls[-1]["argv"][calls[-1]["argv"].index("--out") + 1]).parent, png_out)

            for bad_export in (png_out / "manifest.json", png_out / "index.html", png_out):
                rc_ov, out_ov, _ = self._run_cli([
                    "build-cards", str(in_dir_spec), "--out", str(png_out),
                    "--export-prompts", str(bad_export), "--json",
                ])
                self.assertEqual(rc_ov, 1, out_ov)
            self.assertEqual(_assert_manifest_consistent(png_out)["release_id"], mf_v1["release_id"])

            spec_doc["cards"][0]["title"] = "第二版更新标题"
            in_dir_spec.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
            real_switch = cards._atomic_switch_manifest
            real_fsync = os.fsync
            fds_before = planner.count_open_fds()
            os.environ["MOCK_RENDER_MODE"] = "crash"

            with mock.patch.object(cards, "_atomic_switch_manifest", side_effect=OSError("simulated switch failure")):
                rc_rb, _, _ = self._run_cli([
                    "build-cards", str(in_dir_spec), "--out", str(png_out),
                    "--render-png", "--image-studio", str(mock_cli), "--json",
                ])
            self.assertEqual(rc_rb, 1)
            self.assertEqual(planner.count_open_fds(), fds_before)
            self.assertEqual(_assert_manifest_consistent(png_out)["release_id"], mf_v1["release_id"])

            switched_flag = {"done": False, "failed_once": False}

            def _track_switch(ofd: int, tmp_n: str) -> None:
                real_switch(ofd, tmp_n)
                switched_flag["done"] = True

            def _fail_post_switch_fsync(fd_num: int) -> None:
                if switched_flag["done"] and not switched_flag["failed_once"]:
                    switched_flag["failed_once"] = True
                    raise OSError("simulated directory fsync error after os.replace")
                real_fsync(fd_num)

            with (
                mock.patch.object(cards, "_atomic_switch_manifest", side_effect=_track_switch),
                mock.patch("os.fsync", side_effect=_fail_post_switch_fsync),
            ):
                rc_fs, _, _ = self._run_cli([
                    "build-cards", str(in_dir_spec), "--out", str(png_out), "--json",
                ])
            self.assertEqual(rc_fs, 1)
            self.assertTrue(switched_flag["failed_once"])
            mf_after_fsync_err = _assert_manifest_consistent(png_out)
            self.assertNotEqual(mf_after_fsync_err["release_id"], mf_v1["release_id"])
            _assert_manifest_consistent(png_out, mf_v1)

            if hasattr(os, "fork"):
                mf_base = _assert_manifest_consistent(png_out)
                pid_pre = os.fork()
                if pid_pre == 0:
                    with mock.patch.object(cards, "_atomic_switch_manifest", side_effect=lambda *_: os._exit(98)):
                        cards.build_cards(in_dir_spec, png_out, render_png=False)
                    os._exit(0)
                _, st_pre = os.waitpid(pid_pre, 0)
                self.assertEqual(os.waitstatus_to_exitcode(st_pre), 98)
                self.assertEqual(_assert_manifest_consistent(png_out)["release_id"], mf_base["release_id"])

                spec_doc["cards"][0]["title"] = "第三版更新标题"
                in_dir_spec.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
                pid_post = os.fork()
                if pid_post == 0:
                    def _switch_then_die(ofd: int, tmp_n: str) -> None:
                        real_switch(ofd, tmp_n)
                        os._exit(99)

                    with mock.patch.object(cards, "_atomic_switch_manifest", side_effect=_switch_then_die):
                        cards.build_cards(in_dir_spec, png_out, render_png=False)
                    os._exit(0)
                _, st_post = os.waitpid(pid_post, 0)
                self.assertEqual(os.waitstatus_to_exitcode(st_post), 99)
                mf_after_post = _assert_manifest_consistent(png_out)
                self.assertEqual(mf_after_post["cards"][0]["title"], "第三版更新标题")
                _assert_manifest_consistent(png_out, mf_base)

                spec_a, spec_b = self.base / "conc-a.json", self.base / "conc-b.json"
                doc_a, doc_b = _sample_deck_spec(), _sample_deck_spec()
                doc_a["cards"] = doc_a["cards"][:1]
                doc_b["cards"] = doc_b["cards"][:2]
                doc_a["cards"][0]["title"] = "并发构建版本甲"
                doc_b["cards"][0]["title"] = "并发构建版本乙"
                spec_a.write_text(json.dumps(doc_a, ensure_ascii=False), encoding="utf-8")
                spec_b.write_text(json.dumps(doc_b, ensure_ascii=False), encoding="utf-8")
                pids = []
                for sp_c in (spec_a, spec_b):
                    cp = os.fork()
                    if cp == 0:
                        cards.build_cards(sp_c, png_out, render_png=False)
                        os._exit(0)
                    pids.append(cp)
                for cp in pids:
                    _, wst = os.waitpid(cp, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(wst), 0)
                mf_conc = _assert_manifest_consistent(png_out)
                self.assertIn(mf_conc["cards"][0]["title"], ("并发构建版本甲", "并发构建版本乙"))

            mf_prev = _assert_manifest_consistent(png_out)
            for bad_mode in ("null_err_count", "bool_err_count", "no_lint", "tiny_1x1", "truncated", "crash"):
                os.environ["MOCK_RENDER_MODE"] = bad_mode
                rc_f, stdout_f, stderr_f = self._run_cli([
                    "build-cards", str(in_dir_spec), "--out", str(png_out),
                    "--render-png", "--image-studio", str(mock_cli), "--json",
                ])
                self.assertEqual(rc_f, 0, stderr_f)
                res_f = json.loads(stdout_f)
                self.assertEqual(res_f["status"], "DEGRADED")
                self.assertEqual(res_f["render_status"], "fallback_svg_html")
                self.assertEqual(res_f["png_files"], [])
                self.assertEqual(in_dir_note.read_bytes(), note_bytes)
                self.assertEqual(in_dir_arch.read_bytes(), arch_bytes)
                self.assertEqual(unreg_tmp_mf.read_bytes(), tmp_mf_bytes)
                self.assertEqual(unreg_rel_file.read_bytes(), rel_keep_bytes)
                self.assertTrue(in_dir_spec.is_file())
                self.assertEqual([p.name for p in png_out.glob("card-*.png")], [])
                _assert_manifest_consistent(png_out, mf_prev)
                mf_prev = _assert_manifest_consistent(png_out)
            self.assertEqual(planner.count_open_fds(), fds_before)
        finally:
            os.environ.pop("MOCK_RENDER_MODE", None)
            os.umask(old_umask)
            if old_env is not None:
                os.environ["MEDCARE_IMAGE_STUDIO_CLI"] = old_env

        sym_spec = self.base / "sym-spec.json"
        sym_spec.symlink_to(spec_path)
        rc_s, _, _ = self._run_cli(["build-cards", str(sym_spec), "--out", str(self.base / "sym-out"), "--json"])
        self.assertEqual(rc_s, 1)


if __name__ == "__main__":
    unittest.main()
