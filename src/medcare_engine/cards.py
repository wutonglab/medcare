"""Pure-CPU deterministic mobile visit/care card compiler (`medcare.cards.v1`)."""
from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Sequence

from . import __version__, checker, planner

CARDS_SCHEMA = "medcare.cards.v1"
PROMPTS_SCHEMA = "medcare.card_prompts.v1"
CARD_KINDS = ("route", "script", "exams", "notes", "care")
DEFAULT_MAX_ESSENTIAL_EXAMS = 2
REQUIRED_NO_TEXT_SUFFIX = "zero text, no words, no numbers, no watermark"
MANDATORY_CLINICAL_DISCLAIMER = (
    "客观免责边界：本卡仅整理既有客观病历资料与面诊请示问题，不替代接诊医生看片与查体；"
    "外院旧片清晰度或序列是否合格、是否需重拍核磁/CT或加做检查，均须完全由接诊医生当面判断决定。"
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_WEBP_RIFF = b"RIFF"
_WEBP_TAG = b"WEBP"

_KIND_META: dict[str, dict[str, str]] = {
    "route": {
        "zh": "就诊动线",
        "accent": "#0F766E",
        "soft": "#ECFDF5",
        "border": "#99F6E4",
        "canvas_bg": "#F3F8F6",
        "default_prompt": (
            "Warm flat editorial medical vector illustration of a calm outpatient clinic reception desk "
            "and clear hallway directional signposts, soft pine green and cream palette, clean minimal shapes"
        ),
    },
    "script": {
        "zh": "诊室问诊",
        "accent": "#1D4ED8",
        "soft": "#EFF6FF",
        "border": "#BFDBFE",
        "canvas_bg": "#F4F7FB",
        "default_prompt": (
            "Warm flat editorial medical vector illustration of a doctor and family member conversing calmly "
            "across a bright wooden consultation desk with a plain notepad, soft cobalt blue and warm white palette"
        ),
    },
    "exams": {
        "zh": "资料与检查请示",
        "accent": "#047857",
        "soft": "#ECFDF5",
        "border": "#A7F3D0",
        "canvas_bg": "#F3F8F5",
        "default_prompt": (
            "Clean minimal flat medical vector illustration of a medical film envelope and organized record folder "
            "beside a calm consultation desk, soft emerald green and ivory background, geometric simplicity"
        ),
    },
    "notes": {
        "zh": "医嘱记录",
        "accent": "#4338CA",
        "soft": "#EEF2FF",
        "border": "#C7D2FE",
        "canvas_bg": "#F5F6FB",
        "default_prompt": (
            "Clean flat editorial vector illustration of a wooden clipboard with neat blank lines, checkmarks, "
            "and a fountain pen on a calm desk, soft indigo and warm cream palette"
        ),
    },
    "care": {
        "zh": "居家照护",
        "accent": "#0E7490",
        "soft": "#ECFEFF",
        "border": "#A5F3FC",
        "canvas_bg": "#F3F8FA",
        "default_prompt": (
            "Warm flat editorial vector illustration of a cozy sunlit home table with a warm water mug, "
            "balanced meal bowl, and gentle protective shield icon, soft teal and warm sand palette"
        ),
    },
}

_FALLBACK_SVGS: dict[str, str] = {
    "route": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 220" role="img" aria-label="route-icon" '
        'style="width:100%;height:auto;display:block;">'
        '<rect x="18" y="16" width="264" height="188" rx="22" fill="#FFFFFF" stroke="#99F6E4" stroke-width="3"/>'
        '<path d="M62 162 C98 162, 108 78, 154 78 C196 78, 204 134, 240 134" fill="none" stroke="#0F766E" '
        'stroke-width="7" stroke-linecap="round" stroke-dasharray="10 10"/>'
        '<circle cx="62" cy="162" r="16" fill="#0F766E"/><circle cx="62" cy="162" r="6" fill="#FFFFFF"/>'
        '<circle cx="154" cy="78" r="16" fill="#14B8A6"/><circle cx="154" cy="78" r="6" fill="#FFFFFF"/>'
        '<rect x="218" y="108" width="44" height="44" rx="12" fill="#0F766E"/>'
        '<path d="M240 119 V141 M229 130 H251" stroke="#FFFFFF" stroke-width="5" stroke-linecap="round"/>'
        "</svg>"
    ),
    "script": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 220" role="img" aria-label="script-icon" '
        'style="width:100%;height:auto;display:block;">'
        '<rect x="18" y="16" width="264" height="188" rx="22" fill="#FFFFFF" stroke="#BFDBFE" stroke-width="3"/>'
        '<rect x="44" y="42" width="146" height="86" rx="18" fill="#1D4ED8"/>'
        '<path d="M74 128 L62 150 L96 128 Z" fill="#1D4ED8"/>'
        '<line x1="68" y1="72" x2="164" y2="72" stroke="#FFFFFF" stroke-width="6" stroke-linecap="round"/>'
        '<line x1="68" y1="98" x2="138" y2="98" stroke="#BFDBFE" stroke-width="6" stroke-linecap="round"/>'
        '<rect x="148" y="106" width="108" height="70" rx="16" fill="#DBEAFE" stroke="#3B82F6" stroke-width="3"/>'
        '<path d="M226 176 L238 192 L210 176 Z" fill="#DBEAFE"/>'
        '<circle cx="178" cy="141" r="6" fill="#1D4ED8"/><circle cx="202" cy="141" r="6" fill="#1D4ED8"/>'
        '<circle cx="226" cy="141" r="6" fill="#1D4ED8"/>'
        "</svg>"
    ),
    "exams": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 220" role="img" aria-label="exams-icon" '
        'style="width:100%;height:auto;display:block;">'
        '<rect x="18" y="16" width="264" height="188" rx="22" fill="#FFFFFF" stroke="#A7F3D0" stroke-width="3"/>'
        '<rect x="64" y="48" width="38" height="118" rx="19" fill="#ECFDF5" stroke="#047857" stroke-width="4"/>'
        '<rect x="68" y="106" width="30" height="56" rx="14" fill="#10B981"/>'
        '<rect x="58" y="42" width="50" height="12" rx="6" fill="#047857"/>'
        '<circle cx="192" cy="110" r="52" fill="#ECFDF5" stroke="#047857" stroke-width="5"/>'
        '<circle cx="192" cy="110" r="28" fill="#FFFFFF" stroke="#10B981" stroke-width="4"/>'
        '<path d="M180 110 L189 119 L206 101" fill="none" stroke="#047857" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
    "notes": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 220" role="img" aria-label="notes-icon" '
        'style="width:100%;height:auto;display:block;">'
        '<rect x="18" y="16" width="264" height="188" rx="22" fill="#FFFFFF" stroke="#C7D2FE" stroke-width="3"/>'
        '<rect x="74" y="38" width="132" height="148" rx="16" fill="#EEF2FF" stroke="#4338CA" stroke-width="4"/>'
        '<rect x="112" y="28" width="56" height="20" rx="8" fill="#4338CA"/>'
        '<line x1="98" y1="82" x2="180" y2="82" stroke="#4338CA" stroke-width="5" stroke-linecap="round"/>'
        '<line x1="98" y1="114" x2="180" y2="114" stroke="#6366F1" stroke-width="5" stroke-linecap="round"/>'
        '<line x1="98" y1="146" x2="152" y2="146" stroke="#818CF8" stroke-width="5" stroke-linecap="round"/>'
        '<path d="M196 154 L234 92 L248 102 L210 164 L192 170 Z" fill="#4338CA"/>'
        "</svg>"
    ),
    "care": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 220" role="img" aria-label="care-icon" '
        'style="width:100%;height:auto;display:block;">'
        '<rect x="18" y="16" width="264" height="188" rx="22" fill="#FFFFFF" stroke="#A5F3FC" stroke-width="3"/>'
        '<path d="M150 40 L218 66 V114 C218 152, 188 178, 150 190 C112 178, 82 152, 82 114 V66 Z" '
        'fill="#ECFEFF" stroke="#0E7490" stroke-width="5" stroke-linejoin="round"/>'
        '<path d="M150 88 C142 76, 122 78, 122 95 C122 114, 150 132, 150 132 C150 132, 178 114, 178 95 '
        'C178 78, 158 76, 150 88 Z" fill="#06B6D4"/>'
        "</svg>"
    ),
}

_HONORIFIC_SUFFIX_RE = re.compile(r"(?:先生|女士|同志|老师|大爷|阿姨|叔叔|奶奶|爷爷|婆婆|伯伯|家属|患者|本人)$")
_GENERIC_DISPLAY_TOKENS = frozenset({
    "患者", "家属", "本人", "先生", "女士", "门诊", "复诊", "住院", "测试",
    "patient", "family", "member", "clinic", "visit", "case", "demo", "user",
})
_PHI_LABEL_RE = re.compile(
    r"(?:(?:患者|病人|姓名|病历号|住院号|门诊号|身份证(?:号)?|医保号|手机号|电话)\s*[:：]|"
    r"\b(?:patient\s*name|mrn|dob|ssn|id\s*number|phone)\s*[:=]|"
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|"
    r"(?<!\d)\d{1,3}\s*岁|(?<!\d)\d{1,4}\s*床\b|"
    r"\b\d{1,3}\s*(?:yo|y/o|years?\s*old)\b)",
    re.IGNORECASE,
)
_DATE_RES = (
    re.compile(r"(?<!\d)(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])(?:[-/.](?:0?[1-9]|[12]\d|3[01]))?(?!\d)"),
    re.compile(
        r"(?:(?:19|20)?\d{2}\s*年\s*(?:0?[1-9]|1[0-2])\s*月(?:\s*(?:0?[1-9]|[12]\d|3[01])\s*[日号])?|"
        r"(?:0?[1-9]|1[0-2])\s*月\s*(?:0?[1-9]|[12]\d|3[01])\s*[日号])"
    ),
    re.compile(
        r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
        r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2}(?:,\s*\d{4})?\b",
        re.IGNORECASE,
    ),
)
_PHONE_OR_ID_RES = (
    re.compile(r"(?<![0-9A-Za-z])\d{17}[\dxX](?![0-9A-Za-z])"),
    re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)"),
    re.compile(r"(?<!\d)(?:0\d{2,3}-\d{7,8}|\d{3}[-.\s]\d{3,4}[-.\s]\d{4})(?!\d)"),
    re.compile(r"(?<!\d)\d{8,}(?!\d)"),
)
_LAB_OR_UNIT_RES = (
    re.compile(
        r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?\s*(?:μmol/L|umol/L|mmol/L|mg/dL|g/dL|g/L|mg/L|ng/mL|pg/mL|"
        r"mIU/L|IU/mL|U/mL|U/L|10\^9/L|10⁹/L|10\^12/L|mL/min(?:/1\.73m[²2])?|mmHg|cmH2O|kPa|"
        r"mg|mcg|μg|ug|mL|ml|IU|HU|mm|cm|kg|bpm|℃|°C|%|微摩尔|毫摩尔|毫克|毫升)(?![A-Za-z])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:\b(?:TBIL|DBIL|IBIL|ALB|ALT|AST|GGT|ALP|WBC|HGB|Hb|PLT|CRP|PCT|INR|PT|APTT|"
        r"CEA|CA19-?9|CA125|AFP|PSA|eGFR|Scr|BUN|HbA1c|MELD(?:-Na)?|ALBI|SpO2)\b)|"
        r"(?:总胆红素|直接胆红素|间接胆红素|白蛋白|转氨酶|血红蛋白|白细胞|血小板|肌酐|血糖|血压|心率|体温|血氧))"
        r"\s*(?:[:=<>≤≥]|is|为|达)?\s*[-+]?\d+(?:\.\d+)?",
        re.IGNORECASE,
    ),
    re.compile(r"(?<!\d)\d{2,3}/\d{2,3}(?!\d)"),
)
_INLINE_HL_RE = re.compile(r"==([^=\r\n]{1,48})==")
_CJK_TAIL_RE = re.compile(r"([\u4e00-\u9fffA-Za-z0-9]{3,4}[。！？!?；;，,、）》”’)\]]*)$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_CARD_EXAM_OVERREACH_RES = (
    re.compile(
        r"(?:不用|不必|无需|无须|不需要|没必要|免于|免得|无需再|不用再|不必再|别再|不要再)\s*"
        r"(?:再\s*|重新\s*|重复\s*)?"
        r"(?:重拍|重复拍(?:片|摄)?|重复检查|重复做|重复查|重复扫(?:描)?|重复化验|重做检查|重查|"
        r"(?:拍|照|做|查|扫|开(?:具|单)?)\s*[A-Za-z0-9\u4e00-\u9fff（）()\s/-]{0,12}?"
        r"(?:核磁|磁共振|MRI|MR\b|CT\b|X\s*[光线]|DR\b|平片|胸片|B\s*超|彩超|超声|增强|造影|内镜|胃镜|肠镜|PET|活检|穿刺|片子|影像|检查))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:只(?:需|要|用|管)?|仅(?:需|要)?)\s*"
        r"(?:请[A-Za-z0-9\u4e00-\u9fff]{0,8}?)?\s*(?:先\s*|再\s*)?"
        r"(?:拍|照|扫|查|开(?:具|单)?|加开|复查|做(?!记录|整理|汇总|参考|备忘|客观))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:请|让|找|叫)[A-Za-z0-9\u4e00-\u9fff]{0,8}?(?:只|仅|就)\s*(?:先\s*)?(?:开|拍|查|做)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:必查|必开|必拍|必检|"
        r"(?:必须|务必|一定要|务请|要求(?:接诊|主诊|门诊)?(?:医生|医师|主任)?)\s*(?:先\s*|当面\s*)?"
        r"(?:开单|开具|开这|加开|重拍|拍片|拍核磁|拍CT|拍X\s*[光线]|做核磁|做CT|做检查))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:no\s+need\s+to\s+(?:repeat|retake|redo|re-?scan)|"
        r"(?:do\s+not|don't|never)\s+(?:repeat|retake|redo)\s+(?:the\s+|any\s+|prior\s+)?(?:mri|ct|x-?ray|ultrasound|scan|imaging|tests?|exams?)|"
        r"only\s+(?:order|take|shoot|perform|request)\s+(?:a\s+|an\s+|the\s+|standing\s+|these\s+|two\s+|\d+\s+)?(?:x-?ray|mri|ct|ultrasound|scan|tests?|exams?|labs?|items?)|"
        r"ask\s+(?:the\s+|your\s+)?(?:doctor|physician|clinician)\s+to\s+only\s+order|"
        r"(?:mandatory|must-?order|must-?check)\s+(?:exam|test|scan|lab)s?\b)",
        re.IGNORECASE,
    ),
)


class ZeroPhiPromptError(ValueError):
    """Raised when an illustration prompt leaks patient identity, dates, IDs/phones, or lab values."""


class ChoiceOverloadError(ValueError):
    """Raised when an `exams` card exceeds `max_essential_exams` without `--allow-extra-exams`."""


class ClinicalCardOverreachError(ValueError):
    """Raised when card copy prescribes/vetoes medical exams or overrides physician judgment."""


def validate_card_clinical_humility(text: str, *, field_label: str = "card") -> None:
    """Reject subjective exam-ordering or repeat-scan-veto directives that usurp physician judgment."""
    if not text or not text.strip():
        return
    plain = _INLINE_HL_RE.sub(r"\1", text)
    nfkc = unicodedata.normalize("NFKC", plain)
    for rx in _CARD_EXAM_OVERREACH_RES:
        m = rx.search(nfkc)
        if m:
            raise ClinicalCardOverreachError(
                f"clinical humility violation in {field_label}: subjective exam/imaging directive {m.group(0)!r} "
                "is forbidden (bring objective prior records and let the attending physician decide whether to repeat or order exams)"
            )
    overreach = checker.find_clinical_overreach(nfkc, field_label)
    if overreach:
        raise ClinicalCardOverreachError(f"clinical safety violation in {field_label}: {overreach[0]}")


def _candidate_name_tokens(patient_display: str, extra_blocked: Sequence[str] = ()) -> list[str]:
    tokens: list[str] = []
    for raw in [patient_display, *extra_blocked]:
        s = re.sub(r"\s+", " ", (raw or "").strip())
        if len(s) >= 2 and s.lower() not in _GENERIC_DISPLAY_TOKENS:
            tokens.append(s)
        for chunk in re.split(r"[\s()（）【】\[\]·,，/|:：-]+", s):
            c = chunk.strip()
            if len(c) >= 2 and c.lower() not in _GENERIC_DISPLAY_TOKENS and not c.isdigit():
                tokens.append(c)
            stripped = _HONORIFIC_SUFFIX_RE.sub("", c).strip()
            if len(stripped) >= 2 and stripped.lower() not in _GENERIC_DISPLAY_TOKENS and not stripped.isdigit():
                tokens.append(stripped)
    return list(dict.fromkeys(tokens))


def validate_illustration_prompt(
    prompt: str,
    *,
    patient_display: str = "",
    extra_blocked: Sequence[str] = (),
) -> str:
    """Enforce Zero-PHI boundary on external image prompts and append zero-text suffix."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ZeroPhiPromptError("illustration_prompt must be a non-empty string")
    cleaned = re.sub(r"\s+", " ", prompt).strip()
    nfkc = unicodedata.normalize("NFKC", cleaned)
    low = nfkc.lower()

    for tok in _candidate_name_tokens(patient_display, extra_blocked):
        tok_norm = unicodedata.normalize("NFKC", tok).lower()
        if tok_norm and tok_norm in low:
            raise ZeroPhiPromptError(
                f"Zero-PHI prompt boundary violation: prompt contains patient identifier {tok!r}"
            )
    m_lbl = _PHI_LABEL_RE.search(nfkc)
    if m_lbl:
        raise ZeroPhiPromptError(
            f"Zero-PHI prompt boundary violation: prompt contains PHI identifier {m_lbl.group(0)!r}"
        )
    for rx_d in _DATE_RES:
        m_d = rx_d.search(nfkc)
        if m_d:
            raise ZeroPhiPromptError(
                f"Zero-PHI prompt boundary violation: prompt contains date {m_d.group(0)!r}"
            )
    for rx_p in _PHONE_OR_ID_RES:
        m_p = rx_p.search(nfkc)
        if m_p:
            raise ZeroPhiPromptError(
                f"Zero-PHI prompt boundary violation: prompt contains phone/ID number {m_p.group(0)!r}"
            )
    for rx_l in _LAB_OR_UNIT_RES:
        m_l = rx_l.search(nfkc)
        if m_l:
            raise ZeroPhiPromptError(
                f"Zero-PHI prompt boundary violation: prompt contains clinical/lab value {m_l.group(0)!r}"
            )

    if REQUIRED_NO_TEXT_SUFFIX.lower() not in low:
        base = cleaned.rstrip(" ,;，；.。")
        cleaned = f"{base}, {REQUIRED_NO_TEXT_SUFFIX}"
    return cleaned


def _slugify(raw: str, fallback: str) -> str:
    s = _SLUG_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return s[:32].rstrip("-") if s else fallback


def _keep_cjk_tail(escaped_html: str) -> str:
    plain_len = len(re.sub(r"<[^>]+>", "", escaped_html).strip())
    if plain_len < 8 or escaped_html.endswith("</mark>"):
        return escaped_html
    return _CJK_TAIL_RE.sub(r'<span class="tail-keep">\1</span>', escaped_html, count=1)


def _render_body_with_highlights(body: str, highlights: Sequence[str]) -> str:
    escaped = _INLINE_HL_RE.sub(lambda m: f"\x00HL_START\x00{m.group(1)}\x00HL_END\x00", html.escape(body))
    extra_chips: list[str] = []
    for hl in highlights:
        h_clean = (hl or "").strip()
        if not h_clean:
            continue
        h_esc = html.escape(h_clean)
        if f"\x00HL_START\x00{h_esc}\x00HL_END\x00" in escaped:
            continue
        if h_esc in escaped:
            escaped = escaped.replace(h_esc, f"\x00HL_START\x00{h_esc}\x00HL_END\x00", 1)
        else:
            extra_chips.append(f"\x00HL_START\x00{h_esc}\x00HL_END\x00")
    if extra_chips:
        escaped = f"{escaped} {' '.join(extra_chips)}".strip()
    rendered = escaped.replace("\x00HL_START\x00", '<mark class="l3-hl">').replace("\x00HL_END\x00", "</mark>")
    return _keep_cjk_tail(rendered)


def _normalize_item(raw_item: Any, idx: int) -> dict[str, Any]:
    if isinstance(raw_item, str):
        txt = raw_item.strip()
        if not txt:
            raise ValueError(f"empty card item at index {idx}")
        for sep in ("：", ": "):
            if sep in txt:
                head, rest = txt.split(sep, 1)
                if head.strip() and rest.strip():
                    return {"action": head.strip(), "body": rest.strip(), "highlights": []}
        return {"action": f"要点 {idx}", "body": txt, "highlights": []}
    if not isinstance(raw_item, dict):
        raise ValueError(f"card item at index {idx} must be an object or string")
    action = str(
        raw_item.get("action") or raw_item.get("title") or raw_item.get("heading") or raw_item.get("label") or ""
    ).strip()
    body = str(
        raw_item.get("body") or raw_item.get("detail") or raw_item.get("text") or raw_item.get("desc") or ""
    ).strip()
    if not action and not body:
        raise ValueError(f"card item at index {idx} requires action/title and body/text")
    if not action:
        action = f"要点 {idx}"
    raw_hls = raw_item.get("highlights")
    hls: list[str] = []
    if isinstance(raw_hls, list):
        hls.extend(str(x).strip() for x in raw_hls if str(x).strip())
    for single_k in ("highlight", "key_point"):
        if raw_item.get(single_k):
            hls.append(str(raw_item[single_k]).strip())
    return {"action": action, "body": body, "highlights": hls}


def _load_illustration_data_uri(ref: str, spec_dir: Path) -> str:
    clean = (ref or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if low.startswith("data:image/"):
        return clean
    if low.startswith(("http://", "https://", "file://", "//")):
        raise ValueError(f"external illustration URL forbidden (use local file path): {clean!r}")
    p = Path(clean).expanduser()
    if p.is_absolute():
        raw, err = planner.read_abs_file_nofollow(p, max_bytes=12_000_000)
        if err is not None or raw is None:
            raise ValueError(f"illustration read failed: {err}")
    else:
        if ".." in p.parts:
            raise ValueError(f"unsafe parent traversal in illustration path: {clean!r}")
        with planner.open_dir_nofollow_ctx(spec_dir) as sfd:
            raw = planner.read_rel_bytes_at_fd(sfd, spec_dir, p, max_bytes=12_000_000)
        if raw is None:
            raise FileNotFoundError(f"illustration file not found: {spec_dir / p}")

    if raw.startswith(_PNG_MAGIC):
        mime = "image/png"
    elif raw.startswith(_JPEG_MAGIC):
        mime = "image/jpeg"
    elif len(raw) >= 12 and raw[:4] == _WEBP_RIFF and raw[8:12] == _WEBP_TAG:
        mime = "image/webp"
    elif b"<svg" in raw[:512].lower():
        svg_txt = raw.decode("utf-8")
        if re.search(r"<\s*script\b|javascript:", svg_txt, re.IGNORECASE):
            raise ValueError("unsafe script inside SVG illustration forbidden")
        mime = "image/svg+xml"
    else:
        raise ValueError(f"unsupported illustration image format: {clean!r}")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def render_card_html(
    card: dict[str, Any],
    *,
    deck_title: str,
    deck_subtitle: str,
    patient_display: str,
    safety_footer: str,
    card_index: int,
    total_cards: int,
) -> str:
    kind = card["kind"]
    meta = _KIND_META[kind]
    eyebrow_parts = [meta["zh"], deck_title]
    if patient_display:
        eyebrow_parts.append(patient_display)
    eyebrow_left = " · ".join(html.escape(x) for x in eyebrow_parts if x)
    idx_badge = f"{card_index:02d} / {total_cards:02d}"

    if card.get("illustration_data_uri"):
        illus_html = (
            f'<img class="illus-img" src="{html.escape(card["illustration_data_uri"], quote=True)}" '
            f'alt="{html.escape(meta["zh"], quote=True)}" />'
        )
    else:
        illus_html = _FALLBACK_SVGS[kind]

    sub_text = card.get("subtitle") or deck_subtitle
    sub_html = f'<p class="hero-sub">{_keep_cjk_tail(html.escape(sub_text))}</p>' if sub_text else ""

    callout_raw = card.get("callout")
    if not callout_raw and kind == "exams":
        callout_raw = {
            "label": "面诊定位",
            "text": "先呈交既有客观资料供医生看片核验，再提 2–3 个问题请接诊医生当面决定检查方案。",
        }
    callout_html = ""
    if isinstance(callout_raw, dict):
        c_lbl = str(callout_raw.get("label") or "重点提醒").strip()
        c_txt = str(callout_raw.get("text") or callout_raw.get("body") or "").strip()
        if c_txt:
            callout_html = (
                f'<section class="callout-bar"><span class="callout-tag">{html.escape(c_lbl)}</span>'
                f'<span class="callout-text">{_render_body_with_highlights(c_txt, ())}</span></section>'
            )
    elif isinstance(callout_raw, str) and callout_raw.strip():
        callout_html = (
            '<section class="callout-bar"><span class="callout-tag">重点提醒</span>'
            f'<span class="callout-text">{_render_body_with_highlights(callout_raw.strip(), ())}</span></section>'
        )

    item_blocks: list[str] = []
    for i, it in enumerate(card["items"], 1):
        act_esc = _keep_cjk_tail(html.escape(it["action"]))
        body_html = (
            f'<p class="l2-body">{_render_body_with_highlights(it["body"], it["highlights"])}</p>'
            if it["body"]
            else ""
        )
        item_blocks.append(
            f'<article class="item-block">'
            f'<div class="l1-title"><span class="step-num">{i}</span><span>{act_esc}</span></div>'
            f"{body_html}</article>"
        )
    items_joined = "\n      ".join(item_blocks)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=1080, initial-scale=1" />
  <title>{html.escape(card["title"])} — {html.escape(deck_title)}</title>
  <style>
    :root {{
      --accent: {meta["accent"]};
      --accent-soft: {meta["soft"]};
      --accent-border: {meta["border"]};
      --canvas-bg: {meta["canvas_bg"]};
    }}
    * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: 1080px;
      background: var(--canvas-bg);
      color: #0F172A;
      font-family: "Noto Sans CJK SC", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    }}
    .canvas {{
      width: 1080px;
      padding: 44px 52px 44px;
      background: var(--canvas-bg);
    }}
    .eyebrow {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 20px;
      font-size: 28px;
      font-weight: 600;
      color: var(--accent);
      margin-bottom: 14px;
    }}
    .eyebrow-pill {{
      display: inline-block;
      padding: 6px 18px;
      border-radius: 999px;
      background: var(--accent-soft);
      border: 1.5px solid var(--accent-border);
      white-space: nowrap;
    }}
    .eyebrow-idx {{
      color: #64748B;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .hero-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 28px;
    }}
    .hero-copy {{
      flex: 1 1 auto;
      min-width: 0;
    }}
    h1 {{
      margin: 0;
      font-size: 62px;
      font-weight: 800;
      line-height: 1.2;
      letter-spacing: -0.01em;
      color: #0F172A;
      text-wrap: pretty;
    }}
    .hero-sub {{
      margin: 14px 0 0;
      font-size: 34px;
      font-weight: 400;
      line-height: 1.46;
      color: #475569;
      text-wrap: pretty;
    }}
    .illus-slot {{
      width: 300px;
      height: 220px;
      flex: 0 0 300px;
      border-radius: 24px;
      background: var(--accent-soft);
      border: 1.5px solid var(--accent-border);
      padding: 12px;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    .illus-img {{
      width: 100%;
      height: 100%;
      object-fit: contain;
      display: block;
    }}
    .callout-bar {{
      margin-top: 24px;
      padding: 20px 26px;
      border-radius: 18px;
      background: #FFFBEB;
      border: 1.5px solid #FDE68A;
      border-left: 8px solid #D97706;
      font-size: 34px;
      font-weight: 400;
      line-height: 1.52;
      color: #1E293B;
      text-wrap: pretty;
    }}
    .callout-tag {{
      display: inline-block;
      margin-right: 12px;
      padding: 2px 12px;
      border-radius: 8px;
      background: #FEF3C7;
      color: #92400E;
      font-weight: 700;
      white-space: nowrap;
    }}
    .items-stack {{
      margin-top: 26px;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }}
    .item-block {{
      background: #FFFFFF;
      border: 1.5px solid #E2E8F0;
      border-radius: 22px;
      padding: 24px 28px;
    }}
    .l1-title {{
      display: flex;
      align-items: baseline;
      gap: 14px;
      margin: 0 0 10px;
      font-size: 42px;
      font-weight: 700;
      line-height: 1.32;
      color: var(--accent);
      text-wrap: pretty;
    }}
    .step-num {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 44px;
      height: 44px;
      padding: 0 10px;
      border-radius: 12px;
      background: var(--accent-soft);
      color: var(--accent);
      font-size: 30px;
      font-weight: 800;
      flex-shrink: 0;
    }}
    .l2-body {{
      margin: 0;
      font-size: 35px;
      font-weight: 400;
      line-height: 1.56;
      color: #334155;
      text-wrap: pretty;
    }}
    mark.l3-hl {{
      background: #FEF3C7;
      color: #92400E;
      font-weight: 600;
      padding: 2px 10px;
      border-radius: 8px;
      white-space: nowrap;
    }}
    .tail-keep {{ white-space: nowrap; }}
    .disclaimer-box {{
      margin-top: 22px;
      padding: 16px 22px;
      border-radius: 16px;
      background: #F8FAFC;
      border: 1.5px solid #CBD5E1;
      font-size: 26px;
      line-height: 1.48;
      color: #475569;
    }}
    .card-foot {{
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1.5px solid #CBD5E1;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 20px;
      font-size: 25px;
      color: #64748B;
    }}
    .foot-brand {{
      white-space: nowrap;
      flex-shrink: 0;
      font-variant-numeric: tabular-nums;
    }}
  </style>
</head>
<body>
  <main class="canvas" data-canvas="true" data-card-kind="{html.escape(kind, quote=True)}">
    <div class="eyebrow caption" data-role="caption" data-lint-ignore="orphan-line">
      <span class="eyebrow-pill">{eyebrow_left}</span>
      <span class="eyebrow-idx">{idx_badge}</span>
    </div>
    <header class="hero-row">
      <div class="hero-copy">
        <h1>{_keep_cjk_tail(html.escape(card["title"]))}</h1>
        {sub_html}
      </div>
      <div class="illus-slot">
        {illus_html}
      </div>
    </header>
    {callout_html}
    <section class="items-stack">
      {items_joined}
    </section>
    <aside class="disclaimer-box caption" data-role="caption" data-lint-ignore="orphan-line,sparse-container">
      {html.escape(MANDATORY_CLINICAL_DISCLAIMER)}
    </aside>
    <footer class="card-foot caption" data-role="caption" data-lint-ignore="orphan-line">
      <span>{html.escape(safety_footer)}</span>
      <span class="foot-brand">MedCare v{html.escape(__version__)} · {idx_badge}</span>
    </footer>
  </main>
</body>
</html>
"""


def render_gallery_html(
    *,
    deck_title: str,
    deck_subtitle: str,
    patient_display: str,
    safety_footer: str,
    card_entries: list[dict[str, Any]],
    render_status: str,
) -> str:
    sections: list[str] = []
    for idx, entry in enumerate(card_entries, 1):
        meta = _KIND_META[entry["kind"]]
        title_esc = html.escape(entry["title"])
        html_name = html.escape(entry["html_file"], quote=True)
        html_b64 = base64.b64encode(entry["html_bytes"]).decode("ascii")
        if entry.get("png_bytes"):
            png_b64 = base64.b64encode(entry["png_bytes"]).decode("ascii")
            png_name = html.escape(entry["png_file"], quote=True)
            preview = (
                f'<img class="gallery-img" src="data:image/png;base64,{png_b64}" '
                f'alt="{title_esc}" />'
            )
            dl_primary = (
                f'<a class="btn-primary" href="data:image/png;base64,{png_b64}" '
                f'download="{png_name}">保存高清长图 ({png_name})</a>'
            )
        else:
            li_html = "".join(
                f'<li><strong style="color:{meta["accent"]}">{html.escape(it["action"])}</strong>'
                f'{" — " + _render_body_with_highlights(it["body"], it["highlights"]) if it["body"] else ""}</li>'
                for it in entry["items"]
            )
            preview = f'<div class="html-preview"><ul class="preview-list">{li_html}</ul></div>'
            dl_primary = (
                f'<a class="btn-primary" href="data:text/html;base64,{html_b64}" '
                f'download="{html_name}">下载单卡 HTML ({html_name})</a>'
            )
        sections.append(
            f'<section class="gallery-card">'
            f'<div class="gc-head">'
            f'<span class="gc-tag" style="background:{meta["soft"]};color:{meta["accent"]}">'
            f'{idx:02d} · {html.escape(meta["zh"])}</span>'
            f'<a class="btn-link" href="{html_name}">打开原卡</a></div>'
            f'<h2>{title_esc}</h2>'
            f"{preview}"
            f'<div class="gc-actions">{dl_primary}</div>'
            f"</section>"
        )

    hdr_sub = " · ".join(x for x in (patient_display, deck_subtitle) if x)
    mode_lbl = "高清 PNG 已内嵌 (@2x)" if render_status == "rendered_png" else "离线自包含 HTML 模式"
    cards_joined = "\n    ".join(sections)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(deck_title)} — 手机看诊卡包</title>
  <style>
    * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    body {{
      margin: 0;
      padding: 20px 14px 40px;
      background: #F1F5F9;
      color: #0F172A;
      font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    }}
    .wrap {{ max-width: 680px; margin: 0 auto; }}
    .deck-head {{
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 20px;
      padding: 22px 22px 18px;
      margin-bottom: 18px;
    }}
    .deck-meta {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      font-size: 13px;
      color: #475569;
      margin-bottom: 8px;
    }}
    .mode-pill {{
      padding: 3px 10px;
      border-radius: 999px;
      background: #ECFDF5;
      color: #0F766E;
      font-weight: 600;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    h1 {{ margin: 0; font-size: 24px; line-height: 1.3; }}
    .deck-sub {{ margin: 8px 0 0; font-size: 15px; color: #475569; line-height: 1.5; }}
    .gallery-card {{
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 20px;
      padding: 18px;
      margin-bottom: 16px;
    }}
    .gc-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      margin-bottom: 10px;
    }}
    .gc-tag {{
      padding: 4px 12px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 700;
      white-space: nowrap;
    }}
    h2 {{ margin: 0 0 12px; font-size: 20px; line-height: 1.35; }}
    .gallery-img {{
      width: 100%;
      height: auto;
      display: block;
      border-radius: 14px;
      border: 1px solid #E2E8F0;
    }}
    .html-preview {{
      background: #F8FAFC;
      border: 1px solid #E2E8F0;
      border-radius: 14px;
      padding: 14px 16px;
    }}
    .preview-list {{
      margin: 0;
      padding-left: 20px;
      font-size: 16px;
      line-height: 1.65;
      color: #334155;
    }}
    .preview-list li + li {{ margin-top: 8px; }}
    mark.l3-hl {{
      background: #FEF3C7;
      color: #92400E;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 6px;
    }}
    .gc-actions {{ margin-top: 14px; }}
    .btn-primary {{
      display: block;
      text-align: center;
      text-decoration: none;
      background: #0F766E;
      color: #FFFFFF;
      font-size: 15px;
      font-weight: 600;
      padding: 11px 16px;
      border-radius: 12px;
    }}
    .btn-link {{
      font-size: 14px;
      color: #0F766E;
      text-decoration: none;
      font-weight: 600;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .safety-note {{
      margin-top: 18px;
      font-size: 13px;
      line-height: 1.6;
      color: #64748B;
      text-align: center;
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <header class="deck-head">
      <div class="deck-meta">
        <span>共 {len(card_entries)} 张手机卡片 · MedCare v{html.escape(__version__)}</span>
        <span class="mode-pill">{html.escape(mode_lbl)}</span>
      </div>
      <h1>{html.escape(deck_title)}</h1>
      {f'<p class="deck-sub">{html.escape(hdr_sub)}</p>' if hdr_sub else ""}
    </header>
    {cards_joined}
    <footer class="safety-note">{html.escape(MANDATORY_CLINICAL_DISCLAIMER)}<br />{html.escape(safety_footer)}</footer>
  </main>
</body>
</html>
"""


def _resolve_image_studio_cmd(cli_arg: str | None) -> list[str] | None:
    raw = (cli_arg or os.environ.get("MEDCARE_IMAGE_STUDIO_CLI") or "").strip()
    if not raw:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid control character in --image-studio path")
    cand = Path(raw).expanduser()
    if "/" in raw or cand.exists():
        resolved = cand.resolve(strict=True)
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"--image-studio must point to a regular file: {resolved}")
        if st.st_uid not in (os.geteuid(), 0):
            raise PermissionError(f"foreign --image-studio ownership forbidden: {resolved}")
        if st.st_mode & 0o002:
            raise PermissionError(f"world-writable --image-studio executable forbidden: {resolved}")
        if os.access(resolved, os.X_OK):
            return [str(resolved)]
        if resolved.suffix.lower() == ".py":
            return [sys.executable, str(resolved)]
        raise PermissionError(f"--image-studio file is not executable: {resolved}")
    found = shutil.which(raw)
    if not found:
        raise FileNotFoundError(f"--image-studio executable not found on PATH: {raw!r}")
    return [found]


def _render_card_png_two_pass(
    studio_cmd: list[str],
    html_path: Path,
    png_path: Path,
    *,
    out_fd: int,
    out_canon: Path,
    png_rel: str,
    width: int = 1080,
    probe_height: int = 3200,
) -> tuple[int, bytes]:
    from . import cli as _cli

    try:
        st_old = os.stat(png_rel, dir_fd=out_fd, follow_symlinks=False)
        if not stat.S_ISREG(st_old.st_mode):
            raise ValueError(f"symlink or non-regular file forbidden at output PNG target: {png_path}")
        os.unlink(png_rel, dir_fd=out_fd)
    except FileNotFoundError:
        pass

    lint_proc = subprocess.run(
        [*studio_cmd, "lint", "--html", str(html_path), "--width", str(width), "--height", str(probe_height), "--json"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    lint_obj: dict[str, Any] | None = None
    if lint_proc.stdout.strip():
        try:
            parsed = json.loads(lint_proc.stdout)
            if isinstance(parsed, dict):
                lint_obj = parsed
        except json.JSONDecodeError:
            lint_obj = None
    if lint_obj is None and lint_proc.returncode != 0:
        detail = (lint_proc.stderr or lint_proc.stdout or f"rc={lint_proc.returncode}").strip()
        raise RuntimeError(f"image-studio lint failed for {html_path.name}: {detail[:300]}")

    canvas_h = 1432.0
    if lint_obj and isinstance(lint_obj.get("canvas"), dict) and lint_obj["canvas"].get("h"):
        canvas_h = float(lint_obj["canvas"]["h"])
    tight_h = max(320, int(math.ceil(canvas_h)) + 8)

    ren_proc = subprocess.run(
        [
            *studio_cmd,
            "render",
            "--html",
            str(html_path),
            "--out",
            str(png_path),
            "--width",
            str(width),
            "--height",
            str(tight_h),
            "--scale",
            "2",
            "--lint",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if ren_proc.returncode != 0:
        detail = (ren_proc.stdout or ren_proc.stderr or f"rc={ren_proc.returncode}").strip()
        raise RuntimeError(f"image-studio render failed for {html_path.name}: {detail[:400]}")

    png_bytes = _cli._read_rel_at_fd(out_fd, out_canon, png_rel, max_bytes=32_000_000)
    if not png_bytes or not png_bytes.startswith(_PNG_MAGIC):
        raise RuntimeError(f"image-studio did not produce a valid PNG at {png_path}")
    return tight_h, png_bytes


def build_cards(
    spec_path: str | Path,
    out_dir: str | Path,
    *,
    export_prompts: str | Path | None = None,
    render_png: bool = False,
    image_studio: str | None = None,
    allow_extra_exams: bool = False,
    max_essential_exams: int = DEFAULT_MAX_ESSENTIAL_EXAMS,
) -> dict[str, Any]:
    from . import cli as _cli

    raw_spec, spec_err = planner.read_abs_file_nofollow(spec_path, max_bytes=4_000_000)
    if spec_err is not None or raw_spec is None:
        raise ValueError(f"cannot read card spec {spec_path}: {spec_err}")
    try:
        spec = json.loads(raw_spec.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"malformed JSON in card spec {spec_path}: {exc}") from exc
    if not isinstance(spec, dict):
        raise ValueError("card spec root must be a JSON object")

    deck_title = str(spec.get("deck_title") or "").strip()
    if not deck_title:
        raise ValueError("card spec requires non-empty 'deck_title'")
    deck_subtitle = str(spec.get("subtitle") or "").strip()
    patient_display = str(spec.get("patient_display") or "").strip()
    extra_blocked = [str(x) for x in (spec.get("patient_aliases") or []) if str(x).strip()]
    safety_footer = str(
        spec.get("safety_footer")
        or "非诊断性参考 · 具体检查开单、旧片复核与用药方案请遵接诊医师当面医嘱"
    ).strip()
    validate_card_clinical_humility(deck_title, field_label="deck_title")
    validate_card_clinical_humility(deck_subtitle, field_label="subtitle")
    validate_card_clinical_humility(safety_footer, field_label="safety_footer")

    raw_cards = spec.get("cards")
    if not isinstance(raw_cards, list) or not raw_cards:
        raise ValueError("card spec requires a non-empty 'cards' array")

    if export_prompts:
        planner.validate_output_path_nofollow(export_prompts)
    studio_cmd = _resolve_image_studio_cmd(image_studio) if render_png else None

    spec_p = Path(spec_path).expanduser()
    if not spec_p.is_absolute():
        spec_p = Path.cwd() / spec_p
    spec_parent = spec_p.parent
    compiled_cards: list[dict[str, Any]] = []
    prompt_entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    overload_cards: list[str] = []

    for idx, rc in enumerate(raw_cards, 1):
        if not isinstance(rc, dict):
            raise ValueError(f"cards[{idx - 1}] must be a JSON object")
        kind = str(rc.get("kind") or "").strip().lower()
        if kind not in CARD_KINDS:
            raise ValueError(f"cards[{idx - 1}] has unsupported kind {kind!r}; expected one of {CARD_KINDS}")
        title = str(rc.get("title") or "").strip()
        if not title:
            raise ValueError(f"cards[{idx - 1}] requires non-empty 'title'")
        raw_items = rc.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError(f"cards[{idx - 1}] requires a non-empty 'items' array")
        items = [_normalize_item(it, j) for j, it in enumerate(raw_items, 1)]

        slug = _slugify(str(rc.get("slug") or rc.get("id") or ""), kind)
        card_id = f"card-{idx:02d}-{slug}"
        card_sub = str(rc.get("subtitle") or "").strip()
        validate_card_clinical_humility(title, field_label=f"{card_id}.title")
        validate_card_clinical_humility(card_sub, field_label=f"{card_id}.subtitle")
        callout_v = rc.get("callout")
        if isinstance(callout_v, dict):
            validate_card_clinical_humility(str(callout_v.get("label") or ""), field_label=f"{card_id}.callout.label")
            validate_card_clinical_humility(
                str(callout_v.get("text") or callout_v.get("body") or ""), field_label=f"{card_id}.callout.text"
            )
        elif isinstance(callout_v, str):
            validate_card_clinical_humility(callout_v, field_label=f"{card_id}.callout")
        for j, it in enumerate(items, 1):
            validate_card_clinical_humility(it["action"], field_label=f"{card_id}.items[{j}].action")
            validate_card_clinical_humility(it["body"], field_label=f"{card_id}.items[{j}].body")
            for hl in it["highlights"]:
                validate_card_clinical_humility(hl, field_label=f"{card_id}.items[{j}].highlights")

        if kind == "exams" and len(items) > max_essential_exams:
            overload_cards.append(card_id)
            msg = (
                f"{card_id} contains {len(items)} items (> max_essential_exams={max_essential_exams}); "
                "keep clinic exam-consultation cards concise (bring objective prior records + ask the physician to decide)"
            )
            if not allow_extra_exams:
                raise ChoiceOverloadError(f"{msg} (pass --allow-extra-exams to override)")
            warnings.append({
                "code": "EXAM_CHOICE_OVERLOAD",
                "card_id": card_id,
                "exam_count": len(items),
                "max_essential_exams": max_essential_exams,
                "message": msg,
            })

        raw_prompt = rc.get("illustration_prompt")
        if raw_prompt is not None and str(raw_prompt).strip():
            safe_prompt = validate_illustration_prompt(
                str(raw_prompt), patient_display=patient_display, extra_blocked=extra_blocked
            )
        else:
            safe_prompt = validate_illustration_prompt(
                _KIND_META[kind]["default_prompt"], patient_display=patient_display, extra_blocked=extra_blocked
            )
        prompt_entries.append({
            "card_index": idx,
            "card_id": card_id,
            "kind": kind,
            "aspect_ratio": "4:3",
            "prompt": safe_prompt,
        })

        illus_ref = str(rc.get("illustration") or "").strip()
        illus_uri = _load_illustration_data_uri(illus_ref, spec_parent) if illus_ref else ""

        compiled_cards.append({
            "card_id": card_id,
            "kind": kind,
            "title": title,
            "subtitle": str(rc.get("subtitle") or "").strip(),
            "callout": rc.get("callout"),
            "items": items,
            "illustration_mode": "raster_inline" if illus_uri else "svg_fallback",
            "illustration_data_uri": illus_uri,
            "html_file": f"{card_id}.html",
            "png_file": f"{card_id}.png",
        })

    if export_prompts:
        planner.write_json_output_nofollow(
            export_prompts,
            {
                "schema": PROMPTS_SCHEMA,
                "engine_version": __version__,
                "zero_phi_verified": True,
                "prompts": prompt_entries,
            },
        )

    with _cli._pinned_dir_nofollow(out_dir, mode=0o755, forbid_inside_engine=True) as (out_canon, out_fd):
        for idx, c in enumerate(compiled_cards, 1):
            html_str = render_card_html(
                c,
                deck_title=deck_title,
                deck_subtitle=deck_subtitle,
                patient_display=patient_display,
                safety_footer=safety_footer,
                card_index=idx,
                total_cards=len(compiled_cards),
            )
            html_bytes = html_str.encode("utf-8")
            _cli._atomic_write_at_fd(out_fd, out_canon, c["html_file"], html_bytes, mode=0o644)
            c["html_bytes"] = html_bytes
            c["html_sha256"] = hashlib.sha256(html_bytes).hexdigest()

        render_status = "html_only"
        render_note = "generated standalone HTML cards and gallery"
        if render_png:
            if studio_cmd is None:
                render_status = "html_only"
                render_note = (
                    "no --image-studio CLI or MEDCARE_IMAGE_STUDIO_CLI configured; "
                    "generated honest HTML-only deliverables without fake PNGs"
                )
            else:
                for c in compiled_cards:
                    tight_h, png_b = _render_card_png_two_pass(
                        studio_cmd,
                        out_canon / c["html_file"],
                        out_canon / c["png_file"],
                        out_fd=out_fd,
                        out_canon=out_canon,
                        png_rel=c["png_file"],
                    )
                    c["tight_height_px"] = tight_h
                    c["png_bytes"] = png_b
                    c["png_sha256"] = hashlib.sha256(png_b).hexdigest()
                render_status = "rendered_png"
                render_note = "rendered @2x tight-height PNGs with DOM lint gate"

        gallery_html = render_gallery_html(
            deck_title=deck_title,
            deck_subtitle=deck_subtitle,
            patient_display=patient_display,
            safety_footer=safety_footer,
            card_entries=compiled_cards,
            render_status=render_status,
        )
        gallery_bytes = gallery_html.encode("utf-8")
        _cli._atomic_write_at_fd(out_fd, out_canon, "index.html", gallery_bytes, mode=0o644)

        manifest_cards = []
        png_files: list[str] = []
        for c in compiled_cards:
            mc: dict[str, Any] = {
                "card_id": c["card_id"],
                "kind": c["kind"],
                "title": c["title"],
                "item_count": len(c["items"]),
                "illustration_mode": c["illustration_mode"],
                "html_file": c["html_file"],
                "html_sha256": c["html_sha256"],
            }
            if c.get("png_sha256"):
                mc["png_file"] = c["png_file"]
                mc["png_sha256"] = c["png_sha256"]
                mc["tight_height_px"] = c["tight_height_px"]
                png_files.append(str(out_canon / c["png_file"]))
            manifest_cards.append(mc)

        manifest = {
            "schema": CARDS_SCHEMA,
            "engine_version": __version__,
            "status": "OK",
            "out_dir": str(out_canon),
            "gallery_html": str(out_canon / "index.html"),
            "gallery_sha256": hashlib.sha256(gallery_bytes).hexdigest(),
            "render_status": render_status,
            "render_note": render_note,
            "cards_count": len(manifest_cards),
            "html_files": [str(out_canon / c["html_file"]) for c in compiled_cards],
            "png_files": png_files,
            "prompts_exported": str(Path(export_prompts).expanduser().resolve(strict=False)) if export_prompts else None,
            "clinical_humility_verified": True,
            "mandatory_disclaimer": MANDATORY_CLINICAL_DISCLAIMER,
            "exam_choice_guard": {
                "max_essential_exams": max_essential_exams,
                "allow_extra_exams": bool(allow_extra_exams),
                "overload_cards": overload_cards,
            },
            "warnings": warnings,
            "cards": manifest_cards,
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _cli._atomic_write_at_fd(out_fd, out_canon, "manifest.json", manifest_bytes, mode=0o644)
        manifest["manifest_path"] = str(out_canon / "manifest.json")
        return manifest


def format_cards_text(res: dict[str, Any]) -> str:
    lines = [
        f"MedCare Cards ({res['schema']}) -> {res['status']} · render_status={res['render_status']}",
        f"Output directory: {res['out_dir']} · cards={res['cards_count']} · gallery={res['gallery_html']}",
    ]
    for w in res.get("warnings") or []:
        lines.append(f"  [WARN] {w['code']}: {w['message']}")
    for c in res.get("cards") or []:
        png_tag = f", png={c['png_file']} (h={c['tight_height_px']}px @2x)" if c.get("png_file") else ""
        lines.append(f"  - {c['card_id']} [{c['kind']}] ({c['illustration_mode']}, items={c['item_count']}{png_tag})")
    return "\n".join(lines)
