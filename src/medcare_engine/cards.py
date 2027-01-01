"""Pure-CPU deterministic mobile visit/care card compiler (`medcare.cards.v1`)."""
from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import hashlib
import html
import io
import json
import math
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Sequence

from . import __version__, checker, planner, reconcile
from .viewer import ENGINE_ROOT

CARDS_SCHEMA = "medcare.cards.v1"
PROMPTS_SCHEMA = "medcare.card_prompts.v1"
CARD_KINDS = ("route", "script", "exams", "notes", "care")
DEFAULT_MAX_ESSENTIAL_EXAMS = 2
REQUIRED_NO_TEXT_SUFFIX = "zero text, no words, no numbers, no watermark"
MANDATORY_CLINICAL_DISCLAIMER = (
    "客观免责边界：本卡仅整理既有客观病历资料与面诊请示问题，不替代接诊医生看片与查体；"
    "外院旧片清晰度或序列是否合格、是否需重拍核磁/CT或加做检查，均须完全由接诊医生当面判断决定。"
)
CLINICAL_HUMILITY_BOUNDARY_NOTE = (
    "Deterministic regex screen only (cannot formally prove arbitrary natural-language semantics); "
    "clinical scope and exam/treatment decisions require human/physician sign-off."
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_WEBP_RIFF = b"RIFF"
_WEBP_TAG = b"WEBP"

SCENE_PRESETS: dict[str, str] = {
    "clinic_reception": (
        "Warm flat editorial medical vector illustration of a calm outpatient clinic reception desk "
        "and clear hallway directional signposts, soft pine green and cream palette, clean minimal shapes"
    ),
    "doctor_consultation": (
        "Warm flat editorial medical vector illustration of a doctor and family member conversing calmly "
        "across a bright wooden consultation desk with a plain notepad, soft cobalt blue and warm white palette"
    ),
    "diagnostic_folder": (
        "Clean minimal flat medical vector illustration of a medical film envelope and organized record folder "
        "beside a calm consultation desk, soft emerald green and ivory background, geometric simplicity"
    ),
    "medical_notepad": (
        "Clean flat editorial vector illustration of a wooden clipboard with neat blank lines, checkmarks, "
        "and a fountain pen on a calm desk, soft indigo and warm cream palette"
    ),
    "home_recovery": (
        "Warm flat editorial vector illustration of a cozy sunlit home table with a warm water mug, "
        "balanced meal bowl, and gentle protective shield icon, soft teal and warm sand palette"
    ),
    "vital_signs_station": (
        "Clean flat editorial medical vector illustration of a quiet nurse triage station with a height scale "
        "and seated armrest chair, soft sage green and warm ivory palette"
    ),
    "medication_organizer": (
        "Clean flat editorial vector illustration of a neat weekly pillbox organizer beside a plain glass of water "
        "on a sunlit wooden table, soft slate blue and cream palette"
    ),
    "calm_waiting_area": (
        "Warm flat editorial vector illustration of a bright sunlit clinic waiting lounge with indoor plants "
        "and wooden seating, soft teal and sand palette"
    ),
}

_KIND_META: dict[str, dict[str, str]] = {
    "route": {
        "zh": "就诊动线",
        "accent": "#0F766E",
        "soft": "#ECFDF5",
        "border": "#99F6E4",
        "canvas_bg": "#F3F8F6",
        "default_preset": "clinic_reception",
    },
    "script": {
        "zh": "诊室问诊",
        "accent": "#1D4ED8",
        "soft": "#EFF6FF",
        "border": "#BFDBFE",
        "canvas_bg": "#F4F7FB",
        "default_preset": "doctor_consultation",
    },
    "exams": {
        "zh": "资料与检查请示",
        "accent": "#047857",
        "soft": "#ECFDF5",
        "border": "#A7F3D0",
        "canvas_bg": "#F3F8F5",
        "default_preset": "diagnostic_folder",
    },
    "notes": {
        "zh": "医嘱记录",
        "accent": "#4338CA",
        "soft": "#EEF2FF",
        "border": "#C7D2FE",
        "canvas_bg": "#F5F6FB",
        "default_preset": "medical_notepad",
    },
    "care": {
        "zh": "居家照护",
        "accent": "#0E7490",
        "soft": "#ECFEFF",
        "border": "#A5F3FC",
        "canvas_bg": "#F3F8FA",
        "default_preset": "home_recovery",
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
    r"\b\d{1,3}\s*(?:yo|y/o|years?\s*old)\b|"
    r"(?:https?|file)://|(?<![A-Za-z0-9])/(?:home|Users|tmp|var|etc|mnt|srv)/|"
    r"\b[A-Za-z]:\\|\.(?:dcm|pdf|csv|nii)\b)",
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
_CJK_TAIL_RE = re.compile(r"([\u4e00-\u9fff]{3,4}(?:&quot;|&#x27;|[。！？!?；;，,、）》”’\"')\]])*)$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_RELEASE_ID_RE = re.compile(r"^rel-[0-9]+-[0-9]+-[0-9a-f]{8}$")
_MAX_RETAINED_RELEASES = 5
_CARDS_LOCK_NAME = ".medcare_cards.lock"
_SHORTCUT_LEDGER_NAME = ".medcare_shortcuts.json"
_SENT_SPLIT_RE = re.compile(r"([。！？!?；;\n]+)")
_SUBCLAUSE_SPLIT_RE = re.compile(
    r"[，,]+"
    r"|(?:\s+[—·]\s+)"
    r"|(?:\s*(?:并且|而且|以及|同时|然后|接着|随后|顺便|另外|此外|外加|以便|为了|因为|由于|既然|毕竟|反正|但|不过|并请|并向|并问|并咨询|并询问|再请|再问|再向|后请|后再)\s*)"
    r"|(?<=[\u4e00-\u9fffA-Za-z0-9])并(?=(?:请问|请教|请|问|询问|咨询|确认|备|带|携|拿|呈|出|递|把|将|先|再|去|来|做|拍|照|扫|查|抽|开|行|安排|预约|补|加))"
    r"|\b(?:and\s+then|and\s+please\s+ask|and\s+ask|then\s+ask|after\s+doing|before\s+asking|while\s+asking|along\s+with|in\s+order\s+to|since\s+we|because\s+we|but)\b",
    re.IGNORECASE,
)

_SPECIFIC_MODALITY_PAT = (
    r"(?:核磁(?:共振)?|磁共振|(?<![A-Za-z])(?:MRI|MR|CT|CTA|MRA|DR|MRCP|PET|ECT|SPECT)(?![A-Za-z])|"
    r"X\s*[光线]|胸片|平片|拍片|摄片|钼靶|彩超|B\s*超|超声|造影|增强(?:扫描)?|"
    r"胃镜|肠镜|胶囊内镜|内镜|镜检|活检|穿刺|骨密度|肌电图|脑电图|肺功能|呼气试验|试验|测定|检测|筛查|显像|"
    r"抽血|采血|验血|血常规|尿常规|便常规|肝肾功(?:能)?|肝功(?:能)?|肾功(?:能)?|"
    r"生化(?:全套)?|凝血|肿瘤标志物|心电图|复扫|重扫|重拍|再拍|加拍|补拍|检查单)"
)

_EXAM_ENTITY_RE = re.compile(
    r"(?:" + _SPECIFIC_MODALITY_PAT + r"|复查(?:项目|影像|片子|核磁|CT|超声|化验|窗口)?|"
    r"开单|加查|加做|加开|检查|化验|旧片|原片|外院片(?:子)?|既往片(?:子)?|胶片|光盘|原单|影像|"
    r"(?<![A-Za-z])(?:mri|mr\s+scan|ct|x-?ray|dr|ultrasound|sonogram|pet(?:-ct)?|mrcp|endoscopy|biopsy|"
    r"blood\s+(?:test|draw|panel|work)|cbc|liver\s+panel|lab\s+(?:test|order|slip)s?|"
    r"scan|scans|imaging|re-?scan(?:ning)?|retake|prior\s+films?|old\s+films?|exams?|tests?)(?![A-Za-z]))",
    re.IGNORECASE,
)

_EXAM_UNCONDITIONAL_DISQUALIFIER_RE = re.compile(
    r"(?:(?:必查|必开|必拍|必检|必选|必做(?![一二三四五六七八九十\d]+件事)|必须做(?![一二三四五六七八九十\d]+件事)|"
    r"(?:必须|务必|一定要|务请|要求(?:接诊|主诊|门诊)?(?:医生|医师|主任)?)\s*(?:先\s*|当面\s*)?"
    r"(?:开单|开具|开这|加开|重拍|拍片|拍核磁|拍CT|拍X\s*[光线]|做核磁|做CT|做检查))|"
    r"(?:(?:只|仅)\s*(?:请|让|找|叫)[A-Za-z0-9\u4e00-\u9fff]{0,8}?(?:先\s*)?(?:开|拍|查|做)|"
    r"(?:请|让|找|叫)[A-Za-z0-9\u4e00-\u9fff]{0,8}?(?:只|仅|就)\s*(?:先\s*)?(?:开|拍|查|做))|"
    r"(?<![A-Za-z])(?:ask\s+(?:the\s+|your\s+)?(?:doctor|physician|clinician)\s+to\s+only\s+order|"
    r"(?:mandatory|must-?order|must-?check|must-?do)\s+(?:exam|test|scan|lab|procedure)s?)(?![A-Za-z]))",
    re.IGNORECASE,
)

_EXAM_POLARITY_DISQUALIFIER_RES = (
    re.compile(
        r"(?:省了|省掉|省去|省下|省略|免了|免掉|免除|免去|免做|免拍|算了|作罢|搁置|敲定|跳过|缓做|暂缓|取消(?:检查|复查|核磁|CT|拍片|了)?|"
        r"放在(?:今天|今日|本次|上午|下午|门诊)|安排在(?:今天|今日|本次|上午|下午|门诊)|"
        r"(?:做完|拍完|查完|抽完|扫完)[A-Za-z0-9\u4e00-\u9fff\s/-]{0,14}?"
        + _SPECIFIC_MODALITY_PAT
        + r"|"
        + _SPECIFIC_MODALITY_PAT
        + r"[^，。！？；\n()\[\]【】]{0,10}?(?:(?:做|拍|照|扫|抽|开)(?:完|好|掉|了)?|查(?!看|阅|体|收|核|对)(?:完|好|了)?|"
        r"放在|安排在|省了|省掉|免了|免掉|算了|取消|不用做|不用拍|不做(?:了)?|不拍(?:了)?|不查(?:了)?))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:不用|不必|无需|无须|不需要|没必要|免于|免得|不考虑|暂不考虑|不打算|不安排|不予|别|不要)\s*"
        r"(?:(?:再|重新|重复)\s*(?:拍|照|扫|查|做|检查|检测|检验|抽血|化验|开单|开具|复查|复扫)|"
        r"(?:复扫|重拍|重查|重扫|重做(?:检查|化验|核磁|CT)?|拍片|做检查|开检查|复查(?:了|片子|影像|核磁|CT)?))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:不用|不必|无需|无须|不需要|没必要|不考虑|暂不考虑|不打算|不安排)\s*"
        r"(?:再\s*|重新\s*|重复\s*)?(?:拍|照|做|查|扫|开(?:具)?|复查|复扫)?|"
        r"(?:别|不要|不)\s*(?:再\s*|重新\s*|重复\s*)?(?:拍|照|做|查|扫|开(?:具)?|复查|复扫))\s*"
        r"[A-Za-z0-9\u4e00-\u9fff（）()\s/-]{0,12}?"
        r"(?:核磁|磁共振|(?<![A-Za-z])(?:MRI|MR|CT|DR|PET)(?![A-Za-z])|X\s*[光线]|平片|胸片|B\s*超|彩超|超声|增强|造影|内镜|胃镜|肠镜|活检|穿刺|片子|影像|复扫)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:旧片|原片|外院(?:旧)?片(?:子)?|既往(?:片子|影像|核磁|CT|光盘)|老家(?:片子|影像|核磁|CT))"
        r"[^，。！？；\n]{0,14}?(?:已经|已|完全|足够|很|挺|都)?(?:够用|够看|足够|达标|合格|清晰可用)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:只(?:需|要|用|管)?|仅(?:需|要)?)\s*(?:先\s*|再\s*)?"
        r"(?:拍|照|扫|查|开(?:具|单)?|加开|复查|做(?!记录|整理|汇总|参考|备忘|客观))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:拍|照|扫|查|开)(?:个|张|项|单)?[A-Za-z0-9\u4e00-\u9fff（）()\s/-]{1,12}?(?:就行|就够了?|即可)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:今天|今日|本次(?:复诊|门诊|就诊)?|上午|下午)?\s*(?:把|将)[A-Za-z0-9\u4e00-\u9fff（）()\s/-]{1,16}?(?:做了?|拍了?|查了?|抽了?|开了?|完成了?|免除了?|安排在|放在)|"
        r"(?:(?<!已)(?<!曾)(?<!未)(?<!尚未)(?:后|再|先|直接|去|来|到|前往|自费|空腹|今天|今日|上午|下午|门诊|本次|即可)?\s*"
        r"(?:做(?!过|的)|拍(?!过|的)|照(?!过|的)|扫(?!过|的)|查(?!过|的|体|阅|看)|抽(?!过|的)|开(?!过|的)|行(?!走|动)|完成|免除|免去|安排|进行|预约|补做|补拍|补查|加做|加拍|加查|加开|开具|开单)|"
        r"(?:请|让|叫)(?:接诊|主诊|门诊)?(?:医生|医师|主任|大夫)(?:先|直接|帮我|帮忙|给)?(?:开具?|加开|安排|拍|查|做))\s*"
        r"[A-Za-z0-9\u4e00-\u9fff（）()、/+\s-]{0,14}?"
        + _SPECIFIC_MODALITY_PAT
        + r")",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z])(?:skip\s+(?:it|this|the\s+(?:mri|ct|scan|x-?ray|exam|test))|save\s+the\s+scan|"
        r"no\s+need\s+to\s+(?:repeat|retake|redo|re-?scan|re-?test|re-?check)|"
        r"already\s+(?:scanned|imaged|tested)[^.?!;]*\bno\s+need|"
        r"(?:prior|old|previous|outside)\s+(?:scan|scans|mri|ct|films?|imaging)\s+(?:is|are)\s+(?:already\s+)?(?:sufficient|enough|adequate)|"
        r"(?:do\s+not|don't|never|skip|not\s+consider(?:ing)?)\s+"
        r"(?:repeat(?:ing)?|retak(?:e|ing)|redo(?:ing)?|re-?scan(?:ning)?)\s*"
        r"(?:the\s+|any\s+|prior\s+|mri|ct|x-?ray|ultrasound|scan|imaging|tests?|exams?)?|"
        r"(?:only|just)\s+(?:order|take|shoot|perform|request|do|need)\s+"
        r"(?:a\s+|an\s+|the\s+|standing\s+|these\s+|one\s+|two\s+|\d+\s+)?"
        r"(?:x-?ray|mri|ct|ultrasound|scan|tests?|exams?|labs?|items?)|"
        r"(?:do|take|get|run|schedule|order|perform)\s+"
        r"(?:a\s+|an\s+|the\s+|standing\s+|abdominal\s+|chest\s+|contrast\s+|pelvic\s+|brain\s+|spine\s+){0,3}"
        r"(?:mri|ct|x-?ray|ultrasound|cbc|liver\s+panel|blood\s+panel))(?![A-Za-z])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:已决定|已经决定|决定了|自行决定|商定先|定下先|已安排|已经安排|自行安排|已约好?|约好了|已预约|已联系好?|已确认好?)"
        r"[^，。！？；\n]{0,18}|"
        r"(?:决定|确定|敲定)\s*(?:先\s*|再\s*|今天\s*|今日\s*|本次\s*)?(?:做|查|拍|照|扫|抽|开|停|改|不做|不拍|不查)|"
        r"(?:不做了|不拍了|不查了|不扫了|作罢|搁置)|"
        r"(?:今天|今日|明天|明日|本次|这次|上午|下午)?\s*先做(?![一二三四五六七八九十\d]+件事)|"
        r"(?:直接|安排|改为|改成|换成)\s*(?:先\s*|去\s*)?(?:做|拍|查|扫|抽|开)(?!记录|整理|汇总|参考|备忘)|"
        r"(?:去|到|前往)\s*(?:做|拍|查|扫|抽)(?!记录|整理|汇总)|"
        r"(?:不用|不必|无需|无须|不需要|没必要)\s*(?:再\s*)?(?:做|拍|查|扫|抽)(?!记录|整理|汇总)|"
        r"(?:本次|这次|今天|今日|明天|上午|下午|门诊|复诊)\s*(?:就\s*|先\s*)?"
        r"(?:不做|不拍|不查|不扫|不检|免做|免除|免掉|省掉|省了|跳过|取消|缓做|暂缓)\s*[\u4e00-\u9fffA-Za-z0-9]{0,14}|"
        r"(?:去|到|前往)(?:放射科|影像科|超声科|检验科|内镜室|功能科|核医学科|B超室|CT室|核磁室|抽血处)[^，。！？；\n]{0,14}|"
        r"(?<![A-Za-z])(?:already\s+decided\s+to|decided\s+to\s+(?:do|get|take|have|undergo|skip|omit|cancel|schedule|not\s+do)|"
        r"(?:already\s+)?(?:arranged|booked)\s+(?:a|an|the|this|today'?s)?\s*[a-z0-9\s-]{2,28}|"
        r"(?:not|aren'?t|isn'?t)\s+doing\s+(?:a|an|the|any|this|today'?s)?\s*[a-z0-9\s-]{2,28}|"
        r"(?:skip|skipping|omit|omitting|cancel|cancelling)\s+(?:a|an|the|any|this|today'?s|repeating)?\s*[a-z0-9\s-]{2,28}|"
        r"(?:will|going\s+to)\s+(?:do|get|take|have|undergo|skip|omit|cancel)\s+(?:a|an|the|this)?\s*[a-z0-9\s-]{2,28})(?![A-Za-z]))",
        re.IGNORECASE,
    ),
)

_PRIOR_MODIFIER_ATOM = (
    r"(?:基层|外院|三甲|当地|老家|本院|院外|医院|门诊|住院|既往|既有|原有|手头|历次|近期|最新|上次|前期|"
    r"原始|纸质|电子|云端|客观|相关|全套|全部|所有|各项|自带|"
    r"(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2}\s*日?)?|"
    r"(?:已做|曾做|已查|曾查|已拍|曾拍|做过|拍过|查过)的?|"
    r"(?:胸部|腹部|上腹部|下腹部|盆腔|头颅|颈椎|腰椎|肝胆|胰腺|增强|平扫|三维|立位)|"
    r"(?:核磁(?:共振)?|磁共振|MRI|MR|CT|DR|PET|MRCP|X\s*[光线]|胸片|平片|彩超|B\s*超|超声|"
    r"胃镜|肠镜|血常规|尿常规|便常规|肝肾功(?:能)?|肝功(?:能)?|肾功(?:能)?|生化|凝血|肿瘤标志物|病理|影像|化验|检查|病历)|\s)"
)
_PRIOR_ARTIFACT_HEAD = (
    r"(?:旧片|原片|胶片|光盘|报告单?|原单|化验单|检查单|出院小结|病历资料|客观资料|影像资料|病历|资料|片子|单据|结果|记录)"
)
_PHYSICIAN_REVIEW_TAIL = (
    r"(?:\s*(?:一并)?(?:交由|交给|带给|递给|出示给|呈交|供|给|请)(?:接诊|主诊|门诊|临床)?(?:医生|医师|主任|大夫)"
    r"(?:亲自|当面)?(?:看片核验|看片评估|看片判断|看片复核|看片|查阅|查看|核验|核对|复核|评估|判断|参考|比对))?"
)

_BRANCH_1A_CARRY_FULLMATCH_RE = re.compile(
    r"^(?:\d+\s*[.、]?\s*)?(?:(?:重点提醒|面诊定位)[：:\s]*)?"
    r"(?:(?:先|同时|一并|提前|就诊时|复诊时|到院前|出门前)?\s*"
    r"(?:带齐|携带|自带|带上|备好|备齐|整理|汇总|呈交|递交|递上|出示|带来|拿上|附上|核对|交上)\s*"
    r"(?:" + _PRIOR_MODIFIER_ATOM + r"{0,8}" + _PRIOR_ARTIFACT_HEAD + r")"
    r"(?:\s*[、和与及或/+]\s*" + _PRIOR_MODIFIER_ATOM + r"{0,8}" + _PRIOR_ARTIFACT_HEAD + r"){0,4}"
    + _PHYSICIAN_REVIEW_TAIL
    + r"|"
    + _PRIOR_MODIFIER_ATOM + r"{0,6}" + _PRIOR_ARTIFACT_HEAD
    + r"\s*(?:一并)?(?:带给|交给|呈交|递给|出示给|供)(?:接诊|主诊|门诊)?(?:医生|医师|主任|大夫)"
    r"(?:亲自|当面)?(?:看片核验|看片|查阅|查看|核验|核对|复核|评估|判断|参考)?)"
    r"[。；;！!]*$",
    re.IGNORECASE,
)

_HISTORY_MODALITY_ITEM = (
    r"(?:(?:胸部|腹部|上腹部|下腹部|全腹|盆腔|头颅|颈椎|腰椎|肝胆|胰腺|增强|平扫|三维|立位|卧位|站立位|普通|全套|基础|常规|\d+(?:\.\d+)?T|\s){0,4}"
    r"(?:核磁(?:共振)?|磁共振|MRI|MR|CT|DR|PET(?:-CT)?|MRCP|X\s*[光线]|胸片|平片|彩超|B\s*超|超声|造影|增强扫描|"
    r"胃镜|肠镜|内镜|活检|穿刺|血常规|尿常规|便常规|肝肾功(?:能)?|肝功(?:能)?|肾功(?:能)?|生化(?:全套)?|"
    r"凝血(?:功能)?|肿瘤标志物|心电图|化验|检查|影像))"
)

_BRANCH_1B_HISTORY_FULLMATCH_RE = re.compile(
    r"^(?:\d+\s*[.、]?\s*)?(?:[\u4e00-\u9fff]{2,6}[：:]\s*)?"
    r"(?:既往|外院|基层(?:医院)?|老家(?:医院)?|当地(?:医院)?|院外|入院前|就诊前|术前|术后|上次|前期|"
    r"(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2}\s*日?)?)"
    r"(?:\s*在?(?:外院|基层(?:医院)?|当地(?:医院)?|老家(?:医院)?|本院|既往))?\s*"
    r"(?:已查|曾查|已做|曾做|已拍|曾拍|已行|曾行|已完善|已复查|查过|做过|拍过|未查|未做|未拍|未行|尚未查|尚未做|尚未拍)\s*"
    + _HISTORY_MODALITY_ITEM
    + r"(?:\s*[、和与及或/+]\s*" + _HISTORY_MODALITY_ITEM + r"){0,3}"
    r"[。；;！!]*$",
    re.IGNORECASE,
)

_QUESTION_FORBIDDEN_ASSERTION_RE = re.compile(
    r"(?:[()（）\[\]［］【】「」『』《》〈〉{}“”‘’\"＂—－:：]|"
    r"已决定|已经决定|决定了|已定|定下|敲定|已约|约好|已安排|已经安排|"
    r"不做了|不拍了|不查了|不扫了|作罢|搁置|必选|省了|省掉|省去|省略|免了|免掉|免除|免做|跳过|算了|取消了|暂缓|推迟|自行|"
    r"\b(?:already\s+decided|decided\s+to|going\s+to|will\s+(?:do|take|skip|omit)|skipping|omitting)\b)",
    re.IGNORECASE,
)

_QUESTION_SUBJECT_PREFIX = (
    r"(?:(?:外院|基层(?:医院)?|既有|原有|既往|老家|目前|本次|今天|今日|检查前|抽血前|拍片前|面诊时)"
    r"(?:带来的|已有的|所做的)?\s*|"
    r"(?:旧片|原片|光盘|影像|序列|清晰度|报告|各项报告|检查前|[和与或及、\s]))*"
)
_ANAT_MOD_PREFIX = r"(?:胸部|腹部|上腹部|下腹部|全腹|盆腔|头颅|颈椎|腰椎|肝胆|胰腺|增强|平扫|三维|立位|站立位|普通|基础|常规|外院|既有|\s){0,3}"
_MODALITY_GROUP_PAT = _ANAT_MOD_PREFIX + _SPECIFIC_MODALITY_PAT + r"(?:\s*[/、和与]\s*" + _ANAT_MOD_PREFIX + _SPECIFIC_MODALITY_PAT + r")?"

_CLOSED_POLARITY_PRED = (
    r"(?<!不)(?:是否|能否|可否|要不要|需不需要|该不该|够不够|可不可以|能不能|行不行)"
    r"\s*(?:"
    r"(?:已经|已|完全|足够)?(?:够用|够看|足够|达标|合格|清晰|清晰可用|需要空腹|空腹|需要憋尿|憋尿|需要完善|完善|需要复查|需要重拍|需要复扫)"
    r"|"
    r"(?:可以|能够|需要|需|要|应该|应当|只需|仅需|还需|还需要)?\s*"
    r"(?:(?:带齐|携带|自带|带上|带来|备好|备齐|出示|呈交|递交|拿上|带)\s*"
    r"(?:" + _PRIOR_MODIFIER_ATOM + r"{0,8}" + _PRIOR_ARTIFACT_HEAD + r")"
    r"(?:\s*[、和与及或]\s*" + _PRIOR_MODIFIER_ATOM + r"{0,8}" + _PRIOR_ARTIFACT_HEAD + r"){0,2}|"
    r"(?:先|再|今天|今日|本次)?\s*(?:把|将)\s*" + _MODALITY_GROUP_PAT + r"\s*(?:安排在|放在)(?:今天|今日|本次|上午|下午)(?:做|拍|查)?|"
    r"(?:不|免|先|再)?(?:拍|做|查|开|扫|抽|重拍|复扫|复查|加做|加拍|加查|补充)\s*"
    r"(?:一|两|1|2|\d+)?\s*(?:项|个|张|次|份)?\s*"
    r"(?:" + _MODALITY_GROUP_PAT + r"|检查|化验|旧片|原片|光盘|报告)"
    r"(?:\s*或\s*(?:重拍|复扫|加做|加查|补充)\s*(?:" + _MODALITY_GROUP_PAT + r"|检查|化验))?)"
    r")"
)
_CLOSED_WH_PRED = (
    r"(?:"
    r"(?:下次|术后|本次|今天|今日|目前|还)?\s*(?:需要|需|要|应该|应当)?\s*"
    r"(?:补充|完善|加做|做|拍|查|开|复查)?\s*(?:哪些|哪几项|什么)\s*"
    r"(?:" + _MODALITY_GROUP_PAT + r"|检查|化验|项目|影像)?(?:项目|方案)?|"
    r"(?:下次|术后|出院后|用药后)?\s*(?:何时|什么时候|多久|隔多久|几号|哪天)\s*"
    r"(?:来|回院|到院|门诊)?\s*(?:复查|复诊|随访|复扫|看结果)"
    r"(?:\s*(?:" + _MODALITY_GROUP_PAT + r"|项目|一次))?|"
    r"(?:面诊后)?需完善的检查项目|"
    r"(?:各项|检查|化验)?(?:报告|结果)?(?:预计)?(?:何时|多久|几点|什么时候)?(?:出具|出结果)(?:时间)?"
    r")"
)

_BRANCH_2A_PHYSICIAN_LED_FULLMATCH_RE = re.compile(
    r"^(?:\d+\s*[.、]?\s*)?(?:第[一二三四五六七八九十\d]+问\s*)?(?:再提\s*\d+(?:[–-]\d+)?\s*个问题\s*)?"
    r"(?:"
    r"(?:并)?(?:(?:请问|请教|咨询|询问)(?:(?:接诊|主诊|门诊|临床)?(?:医生|医师|主任|大夫))?|"
    r"(?:请|向)(?:接诊|主诊|门诊|临床)?(?:医生|医师|主任|大夫))"
    r"(?:(?:看片|当面|亲自|结合查体)?(?:判断|评估|决定|确认|请教|咨询))?\s*"
    + _QUESTION_SUBJECT_PREFIX
    + r"(?:" + _CLOSED_POLARITY_PRED + r"(?:\s*[、或]\s*" + _QUESTION_SUBJECT_PREFIX + _CLOSED_POLARITY_PRED + r")?|"
    + _CLOSED_WH_PRED + r")"
    r"|"
    r"(?:请|待|由|交由|留待|听从|遵|遵照)(?:接诊|主诊|门诊|临床)?(?:医生|医师|主任|大夫)"
    r"(?:结合查体|当面|亲自|看片)?(?:决定|判断|评估|确认|定夺)"
    r"(?:今日需要开具的|今日所需|本次|下次|具体)?(?:检查方案|检查项目|复查窗口|复查时间|复查安排)(?:并记录)?"
    r")[。！？!?；;]*$",
    re.IGNORECASE,
)

_BRANCH_2B_POLARITY_FULLMATCH_RE = re.compile(
    r"^(?:第[一二三四五六七八九十\d]+问\s*)?(?:并确认\s*)?"
    + _QUESTION_SUBJECT_PREFIX
    + _CLOSED_POLARITY_PRED
    + r"(?:\s*[、或]\s*" + _QUESTION_SUBJECT_PREFIX + _CLOSED_POLARITY_PRED + r")?[。！？!?]*$",
    re.IGNORECASE,
)

_BRANCH_2C_META_FULLMATCH_RE = re.compile(
    r"^(?:(?:\d+\s*[.、]?\s*)?(?:既有)?资料(?:核对)?与检查请示|"
    r"(?:客观免责边界[：:]\s*)?本卡仅整理既有客观病历资料与面诊请示问题|"
    r"不替代接诊医生看片与查体|"
    r"非诊断性参考|"
    r"具体检查开单、旧片复核与用药方案请遵接诊医师当面医嘱(?:\s+MedCare\s+v[0-9.]+)?)"
    r"[。；;！!]*$",
    re.IGNORECASE,
)

_BRANCH_EN_FULLMATCH_RE = re.compile(
    r"^(?:"
    r"(?:please\s+)?(?:bring|carry|present|organize|prepare)\s+"
    r"(?:all\s+|any\s+|your\s+|the\s+)?(?:prior|previous|outside|existing|original)\s+"
    r"(?:[a-z0-9\s/-]{0,24}\s+)?(?:films?|scans?|discs?|dicom|reports?|records?|slips?|imaging)"
    r"(?:\s+(?:for|to)\s+(?:the\s+|your\s+)?(?:attending\s+)?(?:doctor|physician|clinician)"
    r"(?:\s+to\s+(?:review|inspect|evaluate|verify))?)?[.!]*"
    r"|"
    r"(?:please\s+)?(?:ask|consult|confirm\s+with|verify\s+with|check\s+with)\s+"
    r"(?:the\s+|your\s+)?(?:attending\s+|clinic\s+)?(?:doctor|physician|clinician)\s+"
    r"(?:"
    r"(?:whether|if)\s+(?:"
    r"(?:we|i|the\s+patient)\s*(?:only\s+|still\s+)?(?:can|could|should|need\s+to|needs\s+to|need|may)?\s*"
    r"(?:skip\s+repeating|repeat|retake|do|order|bring|carry|schedule|have|get)?\s*"
    r"(?:a|an|the|any|one|two|prior|previous|outside|existing|baseline|standing|abdominal|chest|follow-up|mri|ct|x-?ray|ultrasound|lab|blood|\s){0,6}"
    r"(?:mri|ct|x-?ray|ultrasound|scan|scans|imaging|exams?|tests?|films?|discs?|reports?|labs?)"
    r"(?:\s+(?:today|at\s+this\s+visit|first))?"
    r"|"
    r"(?:a|an|the|any|further|repeat|additional|prior|previous|outside|baseline|standing|abdominal|chest|follow-up|mri|ct|x-?ray|ultrasound|lab|blood|\s){0,5}"
    r"(?:mri|ct|x-?ray|ultrasound|scan|scans|imaging|exams?|tests?|films?|discs?|reports?|labs?)\s+"
    r"(?:is|are)\s+(?:still\s+|already\s+)?(?:needed|required|necessary|sufficient|adequate)"
    r"(?:\s+(?:today|at\s+this\s+visit))?"
    r")"
    r"|"
    r"(?:which|what)\s+(?:(?:additional|follow-up|baseline|imaging|lab|blood)\s+){0,2}"
    r"(?:tests?|exams?|scans?|labs?|imaging|films?|records?)\s+"
    r"(?:(?:we|i|the\s+patient)\s+(?:still\s+)?(?:need|needs|should\s+(?:do|get|have|bring)|must\s+bring)|"
    r"(?:are|is)\s+(?:needed|required|necessary))(?:\s+(?:today|next|at\s+this\s+visit))?"
    r"|"
    r"(?:when|how\s+soon|how\s+often)\s+"
    r"(?:to\s+(?:repeat|follow\s+up|recheck|return|schedule)|"
    r"(?:we|i|the\s+patient)\s+should\s+(?:repeat|follow\s+up|recheck|return))"
    r"(?:\s+(?:(?:the|a|an|mri|ct|chest|abdominal|follow-up|prior|blood|lab)\s+){0,3}"
    r"(?:mri|ct|x-?ray|ultrasound|scan|scans|imaging|tests?|exams?|labs?|visit))?"
    r")\?"
    r")$",
    re.IGNORECASE,
)

_ZH_POLARITY_INQUIRY_RE = re.compile(
    r"(?<!不)(?:是否|能否|可否|要不要|需不需要|该不该|够不够|可不可以|能不能|行不行|哪些|哪几项|什么|何时|什么时候|多久)"
)
_ZH_DOCTOR_INQUIRY_CTX_RE = re.compile(
    r"(?:请问|请教|咨询|询问|向[^，。！？\n]{0,12}(?:医生|医师|主任|大夫)|"
    r"请[^，。！？\n]{0,12}(?:医生|医师|主任|大夫)[^，。！？\n]{0,10}(?:判断|评估|决定|确认|核验|看|定夺)|"
    r"由[^，。！？\n]{0,12}(?:医生|医师|主任|大夫)[^，。！？\n]{0,8}(?:判断|评估|决定|确认))"
)
_EN_DOCTOR_INQUIRY_CTX_RE = re.compile(
    r"\b(?:ask|consult|check\s+with|confirm\s+with|verify\s+with|doctor|physician|clinician|attending)\b",
    re.IGNORECASE,
)
_CONSULTATION_FRAMING_RE = re.compile(
    r"(?:[？?]|请问|请教|咨询|询问|请|是否|能否|可否|要不要|需不需要|"
    r"医生|医师|主任|大夫|面诊|看片|评估|判断|决定|确认|核验|核对|医嘱|"
    r"带齐|携带|备好|整理|既往|外院|基层|旧片|原片|胶片|光盘|报告|原单|化验单|病历|出院小结|"
    r"\b(?:ask|consult|confirm|verify|decide|evaluate|doctor|physician|clinician|attending|whether|"
    r"bring|prior|existing|disc|dicom|records?|reports?)\b)",
    re.IGNORECASE,
)


class ZeroPhiPromptError(ValueError):
    """Raised when an illustration prompt leaks patient identity, dates, IDs/phones, or lab values."""


class ChoiceOverloadError(ValueError):
    """Raised when an `exams` card exceeds `max_essential_exams` without `--allow-extra-exams`."""


class ClinicalCardOverreachError(ValueError):
    """Raised when card copy prescribes/vetoes medical exams or overrides physician judgment."""


class IllustrationAssetUnavailableError(RuntimeError):
    """Raised when an optional local illustration file is missing or corrupt (degrades to SVG)."""


class RendererUnavailableError(RuntimeError):
    """Raised when an optional configured renderer CLI is missing or unusable (degrades to HTML/SVG)."""


def _iter_sentences(text: str) -> list[str]:
    parts = _SENT_SPLIT_RE.split(text)
    out: list[str] = []
    cur = ""
    for tok in parts:
        if not tok:
            continue
        if _SENT_SPLIT_RE.fullmatch(tok):
            cur += tok
            if cur.strip():
                out.append(cur.strip())
            cur = ""
        else:
            if cur.strip():
                out.append(cur.strip())
            cur = tok
    if cur.strip():
        out.append(cur.strip())
    return out


_PAIRED_BRACKETS = {
    "(": ")",
    "（": "）",
    "[": "]",
    "［": "］",
    "【": "】",
    "「": "」",
    "『": "』",
    "〈": "〉",
    "《": "》",
    "{": "}",
    "\u201c": "\u201d",
    "\u2018": "\u2019",
}
_SYMMETRIC_QUOTES = {'"', "\uff02"}
_CLOSING_BRACKETS = set(_PAIRED_BRACKETS.values())
_DASH_COLON_ASIDE_SPLIT_RE = re.compile(r"(?:——+|--+|(?<!\s)[—－]+|(?<!\d)[:：](?!\d))")
_BARE_DOCTOR_SALUTATION_RE = re.compile(
    r"^(?:\d+\s*[.、]?\s*)?(?:第[一二三四五六七八九十\d]+问\s*)?"
    r"(?:请问|请教|咨询|请)(?:接诊|主诊|门诊)?(?:医生|医师|主任|大夫)$"
)
_TYPED_ASIDE_ATOM = (
    r"(?:"
    r"(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2}\s*日?)?"
    r"|(?:周[一二三四五六日天]|星期[一二三四五六日天]|今[天日]|明[天日]|上午|下午|早间|晨起)(?:上午|下午|全天|早间)?"
    r"|\d{1,2}:\d{2}(?:\s*[-–~至]\s*\d{1,2}:\d{2})?(?:前|后|左右)?"
    r"|(?:约)?\s*\d+(?:\.\d+)?\s*(?:分钟|小时|h|min|天|周|个月)"
    r"|(?:门诊|急诊|住院部?|医技楼?|[A-Za-z0-9一二三四五六七八九十]+号?楼)?\s*"
    r"(?:[BbFf]?\d{1,2}\s*(?:楼|层)|[Bb]\d|\d{1,4}\s*(?:诊室|室|号窗口|窗口|号台|台))"
    r"|(?:门诊大厅|分诊台|护士站|自助机|挂号处|收费处|取药窗口|采血窗口|外科门诊|内科门诊|专科门诊|特需门诊|放射科入口|超声科入口)"
    r"|(?:共|第|约)?\s*\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?\s*(?:张|份|页|本|盒|片|粒|支|次|项|袋|岁|ml|mL|mg|g|kg|cm|mm|mmHg|℃|°C|%|次/分)"
    r"|#\d{1,3}|@[123]x"
    r"|(?:含胶片|含光盘|含报告|纸质报告|电子胶片|云胶片|外院原片|外院旧片|既往旧片|既往原片|原始报告|"
    r"化验原单|化验单|病历本|门诊病历|出院小结|医保卡|身份证|就诊卡|原装药盒|药盒|饮用水|温水|轮椅|轮椅通道|"
    r"家属陪同|亲属陪同|专人陪护|家属代述)"
    r")"
)
_CLOSED_TYPED_ASIDE_META_FULLMATCH_RE = re.compile(
    r"^\s*" + _TYPED_ASIDE_ATOM + r"(?:\s*[、/·]\s*" + _TYPED_ASIDE_ATOM + r"){0,3}\s*[。.]*$"
)
_NON_MEDICAL_LOGISTICS_CLAUSE_FULLMATCH_RE = re.compile(
    r"^(?:"
    r"(?:已|已经)?(?:安排|约好|联系好?|确认好?|备好|订好|预约好?)\s*"
    r"(?:(?:家属|亲属|子女|家人|护工|陪诊员?|专人)(?:全程|一同|到院)?(?:陪同|陪诊|陪护|同行)(?:就诊|到院|面诊|看诊|出行)?|"
    r"(?:往返|到院)?(?:接送车辆|接送专车|专车接送|车辆接送|接送|专车|车辆|出租车|网约车|轮椅(?:通道)?|平车|停车位?|停车|住宿|出行路线)|"
    r"(?:专家|普通|专科|特需|复诊|门诊)?(?:门诊号|挂号|号源))"
    r"(?:\s*[、和与及]\s*(?:(?:家属|亲属|护工)(?:陪同|陪诊|陪护|同行)|接送车辆|专车|车辆|轮椅|停车位?|门诊号|出行路线))?"
    r"|"
    r"(?:(?:we|i|family|our\s+family)\s+(?:have\s+|had\s+)?)?(?:already\s+)?(?:arranged|booked|confirmed)\s+"
    r"(?:a\s+|an\s+|the\s+|our\s+)?"
    r"(?:family\s+escort|escort|wheelchair(?:\s+transport)?|clinic\s+transport|transport|"
    r"(?:taxi|cab|ride|car|shuttle)(?:\s+to\s+(?:the\s+)?(?:clinic|hospital))?|parking)"
    r"(?:\s+(?:to\s+(?:the\s+)?(?:clinic|hospital)|for\s+(?:the\s+)?visit))?"
    r")[。；;！!.]*$",
    re.IGNORECASE,
)
_ZH_LOCAL_POLARITY_BRIDGE_RE = re.compile(
    r"^(?:\s*(?:可以|能够|需要|需|要|应该|应当|还需|还需要|目前|今天|今日|本次|这次)?\s*"
    r"(?:不|不再|不必|不用|先|再|只|仅|只需|仅需|重|复|加|补)?\s*"
    r"(?:(?:把|将|对)\s*[A-Za-z0-9\u4e00-\u9fff]{0,12})?\s*|"
    r"\s*需?(?:重拍|复扫|复查)[A-Za-z0-9\u4e00-\u9fff/]{1,10}或(?:加|补)?\s*)$"
)
_EN_LOCAL_POLARITY_BRIDGE_RE = re.compile(
    r"^(?:\s*(?:we|i|the\s+patient|he|she|they)?\s*"
    r"(?:can|could|should|need\s+to|needs\s+to|must|have\s+to|only\s+need\s+to|still\s+need\s+to|to)?\s*)$",
    re.IGNORECASE,
)


def _extract_bracket_asides_and_skeleton(text: str) -> tuple[str, list[str]]:
    """Recursively extract all bracketed and quoted spans (including “...”, ‘...’, \"...\") for isolated auditing."""
    asides: list[str] = []
    stack: list[tuple[str, list[str]]] = []
    outer: list[str] = []
    n_len = len(text)
    for idx, ch in enumerate(text):
        if ch in _SYMMETRIC_QUOTES:
            if stack and stack[-1][0] == ch:
                _, inner_chars = stack.pop()
                inner_txt = "".join(inner_chars).strip()
                if inner_txt:
                    asides.append(inner_txt)
            else:
                stack.append((ch, []))
            continue
        if ch == "\u2019" and (not stack or stack[-1][0] != "\u2019"):
            prev_alpha = idx > 0 and text[idx - 1].isascii() and text[idx - 1].isalpha()
            next_alpha = idx + 1 < n_len and text[idx + 1].isascii() and text[idx + 1].isalpha()
            if prev_alpha and next_alpha:
                if stack:
                    stack[-1][1].append(ch)
                else:
                    outer.append(ch)
                continue
        if ch in _PAIRED_BRACKETS:
            stack.append((_PAIRED_BRACKETS[ch], []))
        elif stack and ch == stack[-1][0]:
            _, inner_chars = stack.pop()
            inner_txt = "".join(inner_chars).strip()
            if inner_txt:
                asides.append(inner_txt)
        elif ch in _CLOSING_BRACKETS:
            while stack:
                _, orphan_chars = stack.pop()
                orphan_txt = "".join(orphan_chars).strip()
                if orphan_txt:
                    asides.append(orphan_txt)
            outer.append("。")
        else:
            if stack:
                stack[-1][1].append(ch)
            else:
                outer.append(ch)
    while stack:
        _, unclosed_chars = stack.pop()
        unclosed_txt = "".join(unclosed_chars).strip()
        if unclosed_txt:
            asides.append(unclosed_txt)
    return "".join(outer).strip(), asides


def _split_dash_colon_segments(sent: str) -> list[tuple[str, bool]]:
    """Return list of (segment_text, is_appended_aside)."""
    if _BRANCH_2C_META_FULLMATCH_RE.fullmatch(sent.strip()):
        return [(sent.strip(), False)]
    parts = [p.strip() for p in _DASH_COLON_ASIDE_SPLIT_RE.split(sent) if p and p.strip()]
    if len(parts) <= 1:
        return [(p, False) for p in parts]
    if len(parts) == 2 and _BARE_DOCTOR_SALUTATION_RE.fullmatch(parts[0]):
        return [(f"{parts[0]}，{parts[1]}", False)]
    first_is_question = bool(
        _ZH_DOCTOR_INQUIRY_CTX_RE.search(parts[0])
        or _EN_DOCTOR_INQUIRY_CTX_RE.search(parts[0])
        or _ZH_POLARITY_INQUIRY_RE.search(parts[0])
    )
    return [(parts[0], False), *((p, first_is_question) for p in parts[1:])]


def _is_match_governed_by_inquiry(clause: str, match: re.Match[str], sentence: str) -> bool:
    if _QUESTION_FORBIDDEN_ASSERTION_RE.search(clause):
        return False
    if _ZH_DOCTOR_INQUIRY_CTX_RE.search(sentence):
        pol_matches = list(_ZH_POLARITY_INQUIRY_RE.finditer(clause[: match.end()]))
        for m_pol in reversed(pol_matches):
            if m_pol.end() <= match.start():
                bridge = clause[m_pol.end() : match.start()]
                if _ZH_LOCAL_POLARITY_BRIDGE_RE.fullmatch(bridge):
                    return True
            elif match.start() <= m_pol.start() < match.end():
                tail_pred = clause[m_pol.end() : match.end()].strip()
                if re.fullmatch(r"(?:已经|已|完全|足够)?(?:够用|够看|足够|达标|合格|清晰可用)", tail_pred):
                    return True
    if _EN_DOCTOR_INQUIRY_CTX_RE.search(sentence):
        en_pols = list(re.finditer(r"\b(?:whether|if|which|what)\b", clause[: match.end()], re.IGNORECASE))
        for m_ep in reversed(en_pols):
            if m_ep.end() <= match.start():
                en_bridge = clause[m_ep.end() : match.start()]
                if _EN_LOCAL_POLARITY_BRIDGE_RE.fullmatch(en_bridge):
                    return True
    return False


def _clause_passes_positive_exam_allowlist(clause: str, sentence: str) -> bool:
    """Closed whole-clause re.fullmatch 3-branch positive grammar (zero substring .search() pass-through)."""
    if _BRANCH_1A_CARRY_FULLMATCH_RE.fullmatch(clause):
        return True
    if _BRANCH_1B_HISTORY_FULLMATCH_RE.fullmatch(clause):
        return True
    if _BRANCH_2C_META_FULLMATCH_RE.fullmatch(clause):
        return True
    if _QUESTION_FORBIDDEN_ASSERTION_RE.search(clause):
        return False
    if _BRANCH_2A_PHYSICIAN_LED_FULLMATCH_RE.fullmatch(clause):
        return True
    if _ZH_DOCTOR_INQUIRY_CTX_RE.search(sentence) and _BRANCH_2B_POLARITY_FULLMATCH_RE.fullmatch(clause):
        return True
    if _BRANCH_EN_FULLMATCH_RE.fullmatch(clause):
        return True
    return False


def _aside_clause_passes_strict_allowlist(clause: str, sentence: str) -> bool:
    """Closed aside allowlist: ONLY 3-branch positive grammar OR strongly-typed metadata (zero free prose)."""
    return bool(
        _clause_passes_positive_exam_allowlist(clause, sentence)
        or _CLOSED_TYPED_ASIDE_META_FULLMATCH_RE.fullmatch(clause)
    )


def validate_card_clinical_humility(
    text: str,
    *,
    field_label: str = "card",
    is_aside: bool = False,
) -> None:
    """Enforce Deny-by-Default aside auditing + closed fullmatch grammar on exam/imaging/decision clauses."""
    if not text or not text.strip():
        return
    plain = _INLINE_HL_RE.sub(r"\1", text)
    skeleton_raw, extracted_asides = _extract_bracket_asides_and_skeleton(plain)
    for idx_a, aside in enumerate(extracted_asides, 1):
        validate_card_clinical_humility(aside, field_label=f"{field_label}.aside[{idx_a}]", is_aside=True)

    nfkc = unicodedata.normalize("NFKC", skeleton_raw)
    if not nfkc.strip() or re.fullmatch(r"[。！？!?；;，,、.\s]+", nfkc):
        return

    for raw_sent in _iter_sentences(nfkc):
        for sent, seg_is_aside in _split_dash_colon_segments(raw_sent):
            eff_aside = is_aside or seg_is_aside
            m_uncond = _EXAM_UNCONDITIONAL_DISQUALIFIER_RE.search(sent)
            if m_uncond:
                raise ClinicalCardOverreachError(
                    f"clinical humility violation in {field_label}: prescriptive/skip exam directive "
                    f"{m_uncond.group(0)!r} is forbidden"
                )
            for sub in _SUBCLAUSE_SPLIT_RE.split(sent):
                cl = sub.strip()
                if not cl or re.fullmatch(r"[。！？!?；;，,、.\s]+", cl):
                    continue
                if not _EXAM_ENTITY_RE.search(cl) and _NON_MEDICAL_LOGISTICS_CLAUSE_FULLMATCH_RE.fullmatch(cl):
                    continue
                for rx_pol in _EXAM_POLARITY_DISQUALIFIER_RES:
                    for m_p in rx_pol.finditer(cl):
                        if not _is_match_governed_by_inquiry(cl, m_p, sent):
                            raise ClinicalCardOverreachError(
                                f"clinical humility violation in {field_label}: subjective exam/imaging directive "
                                f"{m_p.group(0)!r} outside a predicate-local physician inquiry is forbidden"
                            )
                if eff_aside:
                    if not _aside_clause_passes_strict_allowlist(cl, sent):
                        raise ClinicalCardOverreachError(
                            f"clinical humility violation in {field_label}: extracted aside {cl!r} fails "
                            "Deny-by-Default aside allowlist"
                        )
                elif _EXAM_ENTITY_RE.search(cl) and not _clause_passes_positive_exam_allowlist(cl, sent):
                    raise ClinicalCardOverreachError(
                        f"clinical humility violation in {field_label}: exam/imaging clause {cl!r} fails positive "
                        "allowlist (must either state objective prior records/bring-films or ask/defer to physician)"
                    )

    overreach = checker.find_clinical_overreach(nfkc, field_label)
    if overreach:
        raise ClinicalCardOverreachError(f"clinical safety violation in {field_label}: {overreach[0]}")


def _validate_consultation_text_structure(kind: str, text: str, label: str) -> None:
    if kind not in ("exams", "script") or not text or not text.strip():
        return
    if not _CONSULTATION_FRAMING_RE.search(text):
        raise ClinicalCardOverreachError(
            f"clinical humility violation in {label}: '{kind}' card text must reference objective prior records "
            "or frame an open-ended question/delegation for the attending physician"
        )


def _validate_consultation_item_structure(kind: str, item: dict[str, Any], label: str) -> None:
    combined = f"{item['action']} {item['body']} {' '.join(item['highlights'])}".strip()
    _validate_consultation_text_structure(kind, combined, label)


def _verify_visible_html_humility(html_str: str, label: str) -> None:
    class _VisibleParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.skip_depth = 0
            self.blocks: list[str] = []
            self.buf: list[str] = []

        def _flush(self) -> None:
            if self.buf:
                txt = re.sub(r"\s+", " ", "".join(self.buf)).strip()
                self.buf = []
                if txt:
                    self.blocks.append(txt)

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in ("style", "script", "svg"):
                self.skip_depth += 1
            elif t in ("title", "div", "p", "h1", "h2", "h3", "header", "footer", "section", "article", "aside", "li", "a", "br"):
                self._flush()

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t in ("style", "script", "svg") and self.skip_depth > 0:
                self.skip_depth -= 1
            elif t in ("title", "div", "p", "h1", "h2", "h3", "header", "footer", "section", "article", "aside", "li", "a"):
                self._flush()

        def handle_data(self, data: str) -> None:
            if self.skip_depth == 0 and data:
                self.buf.append(data)

    vp = _VisibleParser()
    vp.feed(html_str)
    vp._flush()
    full_visible = "\n".join(vp.blocks)
    if MANDATORY_CLINICAL_DISCLAIMER not in full_visible:
        raise ClinicalCardOverreachError(f"{label}: rendered HTML missing mandatory objective clinical disclaimer")
    for idx, blk in enumerate(vp.blocks, 1):
        validate_card_clinical_humility(blk, field_label=f"{label}#block{idx}")


def verify_png_bytes(data: bytes) -> tuple[int, int]:
    """Validate complete RFC-2083 PNG chunk chain, CRCs, positive IHDR dimensions, IDAT inflate, and IEND."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33 or not bytes(data[:8]) == _PNG_MAGIC:
        raise ValueError("invalid or truncated PNG signature/header")
    buf = bytes(data)
    pos = 8
    n = len(buf)
    width = height = bpp_bits = interlace = 0
    saw_ihdr = saw_iend = False
    idat_parts: list[bytes] = []
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    valid_depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}

    while pos < n:
        if saw_iend or pos + 12 > n:
            raise ValueError("truncated PNG chunk header or trailing bytes after IEND")
        length, ctype = struct.unpack(">I4s", buf[pos : pos + 8])
        chunk_end = pos + 8 + length
        if chunk_end + 4 > n:
            raise ValueError(f"truncated PNG chunk {ctype!r}")
        chunk_data = buf[pos + 8 : chunk_end]
        (exp_crc,) = struct.unpack(">I", buf[chunk_end : chunk_end + 4])
        if (zlib.crc32(ctype + chunk_data) & 0xFFFFFFFF) != exp_crc:
            raise ValueError(f"corrupt PNG CRC in chunk {ctype!r}")
        if not saw_ihdr:
            if ctype != b"IHDR" or length != 13:
                raise ValueError("first PNG chunk must be 13-byte IHDR")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunk_data)
            if width <= 0 or height <= 0 or width > 32768 or height > 65536:
                raise ValueError(f"invalid PNG dimensions: {width}x{height}")
            if color_type not in valid_depths or bit_depth not in valid_depths[color_type]:
                raise ValueError("invalid PNG color_type or bit_depth")
            if comp != 0 or filt != 0 or interlace not in (0, 1):
                raise ValueError("invalid PNG compression/filter/interlace")
            bpp_bits = bit_depth * channels[color_type]
            saw_ihdr = True
        elif ctype == b"IHDR":
            raise ValueError("duplicate IHDR chunk in PNG")
        elif ctype == b"IDAT":
            idat_parts.append(chunk_data)
        elif ctype == b"IEND":
            if length != 0:
                raise ValueError("non-empty IEND chunk")
            saw_iend = True
        pos = chunk_end + 4

    if not saw_ihdr or not saw_iend or not idat_parts:
        raise ValueError("incomplete PNG (missing IHDR, IDAT, or IEND)")
    expected_raw = height * (1 + (width * bpp_bits + 7) // 8)
    max_raw = max(4096, expected_raw * 2 + 4096)
    dobj = zlib.decompressobj()
    try:
        inflated = dobj.decompress(b"".join(idat_parts), max_raw + 1)
        inflated += dobj.flush()
    except zlib.error as exc:
        raise ValueError(f"corrupt PNG IDAT deflate stream: {exc}") from exc
    if len(inflated) > max_raw or not dobj.eof or dobj.unused_data:
        raise ValueError("incomplete or trailing data in PNG IDAT stream")
    if interlace == 0 and len(inflated) != expected_raw:
        raise ValueError(f"PNG scanline length mismatch ({len(inflated)} != {expected_raw})")
    return width, height


def decode_and_verify_rendered_png(
    png_bytes: bytes,
    *,
    expected_width: int,
    expected_height: int,
    min_height: int = 640,
) -> tuple[int, int]:
    """Decode full PNG pixel stream via Pillow and verify exact @2x dimensions."""
    verify_png_bytes(png_bytes)
    try:
        from PIL import Image
    except ImportError as exc:
        raise RendererUnavailableError(
            "Pillow (PIL.Image) is required for full rendered PNG pixel verification"
        ) from exc
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            im.load()
            fmt = im.format
            dec_w, dec_h = im.size
    except Exception as exc:
        raise ValueError(f"Pillow full PNG decode failed: {exc}") from exc
    if fmt != "PNG":
        raise ValueError(f"decoded image format {fmt!r} != 'PNG'")
    if dec_w != expected_width:
        raise ValueError(f"rendered PNG width {dec_w}px != expected {expected_width}px")
    if dec_h < min_height:
        raise ValueError(f"rendered PNG height {dec_h}px < minimum {min_height}px")
    if abs(dec_h - expected_height) > 8:
        raise ValueError(f"rendered PNG height {dec_h}px deviates from expected {expected_height}px")
    return dec_w, dec_h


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
    """Enforce heuristic Zero-PHI checks on local scene prompts and append zero-text suffix."""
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
            f"Zero-PHI prompt boundary violation: prompt contains PHI/path identifier {m_lbl.group(0)!r}"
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


def resolve_exportable_scene_preset(
    card_obj: dict[str, Any],
    *,
    kind: str,
    export_prompts_requested: bool,
    patient_display: str = "",
    extra_blocked: Sequence[str] = (),
) -> tuple[str, str, bool]:
    """Return (preset_id, allowlisted_prompt_with_suffix, stripped_custom_prompt)."""
    default_preset = _KIND_META[kind]["default_preset"]
    raw_preset = str(card_obj.get("scene_preset") or "").strip().lower()
    if raw_preset:
        if raw_preset not in SCENE_PRESETS:
            raise ZeroPhiPromptError(
                f"unsupported scene_preset {raw_preset!r}; must be one of {sorted(SCENE_PRESETS)}"
            )
        chosen_preset = raw_preset
    else:
        chosen_preset = default_preset

    stripped_custom = False
    raw_prompt = card_obj.get("illustration_prompt")
    if raw_prompt is not None and str(raw_prompt).strip():
        rp_str = str(raw_prompt).strip()
        if rp_str.lower() in SCENE_PRESETS:
            chosen_preset = rp_str.lower()
        else:
            validate_illustration_prompt(rp_str, patient_display=patient_display, extra_blocked=extra_blocked)
            norm_rp = re.sub(r"\s+", " ", rp_str).strip()
            matched_preset = next(
                (
                    pk
                    for pk, pv in SCENE_PRESETS.items()
                    if norm_rp.lower() in (pv.lower(), f"{pv}, {REQUIRED_NO_TEXT_SUFFIX}".lower())
                ),
                None,
            )
            if matched_preset is not None:
                chosen_preset = matched_preset
            elif export_prompts_requested:
                raise ZeroPhiPromptError(
                    "refusing to export custom free-text 'illustration_prompt' in Zero-PHI prompts JSON; "
                    f"use an allowlisted 'scene_preset' enum ({', '.join(sorted(SCENE_PRESETS))})"
                )
            else:
                stripped_custom = True

    canonical_prompt = f"{SCENE_PRESETS[chosen_preset]}, {REQUIRED_NO_TEXT_SUFFIX}"
    return chosen_preset, canonical_prompt, stripped_custom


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
        raw_item.get("action")
        or raw_item.get("title")
        or raw_item.get("heading")
        or raw_item.get("label")
        or raw_item.get("question")
        or ""
    ).strip()
    body = str(
        raw_item.get("body")
        or raw_item.get("detail")
        or raw_item.get("text")
        or raw_item.get("desc")
        or raw_item.get("answer_hint")
        or ""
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


def _validate_and_encode_image_bytes(raw: bytes, ref_label: str) -> str:
    if raw.startswith(_PNG_MAGIC):
        try:
            verify_png_bytes(raw)
        except ValueError as exc:
            raise IllustrationAssetUnavailableError(f"corrupt/truncated PNG illustration {ref_label!r}: {exc}") from exc
        mime = "image/png"
    elif raw.startswith(_JPEG_MAGIC):
        if len(raw) < 24 or b"\xff\xd9" not in raw[-64:]:
            raise IllustrationAssetUnavailableError(f"truncated JPEG illustration {ref_label!r}")
        mime = "image/jpeg"
    elif len(raw) >= 16 and raw[:4] == _WEBP_RIFF and raw[8:12] == _WEBP_TAG:
        mime = "image/webp"
    elif b"<svg" in raw[:512].lower():
        try:
            svg_txt = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IllustrationAssetUnavailableError(f"invalid UTF-8 SVG illustration {ref_label!r}") from exc
        if re.search(r"<\s*script\b|javascript:|on[a-z]+\s*=", svg_txt, re.IGNORECASE):
            raise ValueError("unsafe script or event handler inside SVG illustration forbidden")
        mime = "image/svg+xml"
    else:
        raise IllustrationAssetUnavailableError(f"unsupported or corrupt illustration format: {ref_label!r}")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _load_illustration_data_uri(ref: str, spec_dir: Path) -> str:
    clean = (ref or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if low.startswith("data:image/"):
        if ";base64," not in clean:
            raise IllustrationAssetUnavailableError("data: illustration URI must be base64-encoded")
        _, b64_part = clean.split(";base64,", 1)
        try:
            decoded = base64.b64decode(b64_part, validate=True)
        except Exception as exc:
            raise IllustrationAssetUnavailableError(f"invalid base64 data URI illustration: {exc}") from exc
        return _validate_and_encode_image_bytes(decoded, "data:image")
    if low.startswith(("http://", "https://", "file://", "//")):
        raise ValueError(f"external illustration URL forbidden (use local file path): {clean!r}")
    p = Path(clean).expanduser()
    if p.is_absolute():
        raw, err = planner.read_abs_file_nofollow(p, max_bytes=12_000_000)
        if err is not None or raw is None:
            if err and ("not found" in err):
                raise IllustrationAssetUnavailableError(err)
            raise ValueError(f"illustration read failed: {err}")
    else:
        if ".." in p.parts:
            raise ValueError(f"unsafe parent traversal in illustration path: {clean!r}")
        try:
            with planner.open_dir_nofollow_ctx(spec_dir) as sfd:
                raw = planner.read_rel_bytes_at_fd(sfd, spec_dir, p, max_bytes=12_000_000)
        except FileNotFoundError as exc:
            raise IllustrationAssetUnavailableError(f"illustration directory missing: {spec_dir}") from exc
        if raw is None:
            raise IllustrationAssetUnavailableError(f"illustration file not found: {spec_dir / p}")
    return _validate_and_encode_image_bytes(raw, clean)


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
    badge_txt = card.get("badge") or meta["zh"]
    eyebrow_parts = [badge_txt, deck_title]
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

    sub_text = card.get("subtitle") or card.get("summary") or deck_subtitle
    sub_html = f'<p class="hero-sub">{_keep_cjk_tail(html.escape(sub_text))}</p>' if sub_text else ""

    callout_raw = card.get("callout") or card.get("tip")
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
    foot_left = card.get("footer") or safety_footer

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
      <span>{html.escape(foot_left)}</span>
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
        badge_txt = entry.get("badge") or meta["zh"]
        title_esc = html.escape(entry["title"])
        sub_txt = entry.get("subtitle") or entry.get("summary") or ""
        sub_p = f'<p class="gc-sub">{html.escape(sub_txt)}</p>' if sub_txt else ""
        html_name = html.escape(entry["html_file"], quote=True)
        html_b64 = base64.b64encode(entry["html_bytes"]).decode("ascii")
        if entry.get("png_bytes") and render_status == "rendered_png":
            png_b64 = base64.b64encode(entry["png_bytes"]).decode("ascii")
            png_name = html.escape(entry["png_file"], quote=True)
            preview = (
                f'<img class="gallery-img" src="data:image/png;base64,{png_b64}" '
                f'alt="{title_esc}" />'
            )
            dl_primary = (
                f'<a class="btn-primary" href="data:image/png;base64,{png_b64}" '
                f'download="{png_name}">保存本张高清长图 (#{idx:02d})</a>'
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
                f'download="{html_name}">下载本张单卡 HTML (#{idx:02d})</a>'
            )
        sections.append(
            f'<section class="gallery-card">'
            f'<div class="gc-head">'
            f'<span class="gc-tag" style="background:{meta["soft"]};color:{meta["accent"]}">'
            f'{idx:02d} · {html.escape(badge_txt)}</span>'
            f'<a class="btn-link" href="{html_name}">打开原卡</a></div>'
            f'<h2>{title_esc}</h2>'
            f"{sub_p}"
            f"{preview}"
            f'<div class="gc-actions">{dl_primary}</div>'
            f"</section>"
        )

    hdr_sub = " · ".join(x for x in (patient_display, deck_subtitle) if x)
    if render_status == "rendered_png":
        mode_lbl = "高清 PNG 已内嵌 (@2x)"
    elif render_status == "fallback_svg_html":
        mode_lbl = "离线矢量 SVG 降级保底模式"
    else:
        mode_lbl = "离线自包含 HTML 模式"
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
    h2 {{ margin: 0 0 8px; font-size: 20px; line-height: 1.35; }}
    .gc-sub {{ margin: 0 0 12px; font-size: 14px; color: #475569; line-height: 1.45; }}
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


def _resolve_image_studio_cmd(cli_arg: str | None) -> tuple[list[str] | None, bool]:
    """Return (cmd_argv_or_none, was_explicitly_configured)."""
    raw = (cli_arg or os.environ.get("MEDCARE_IMAGE_STUDIO_CLI") or "").strip()
    if not raw:
        return None, False
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid control character in --image-studio path")
    cand = Path(raw).expanduser()
    if "/" in raw or cand.exists():
        try:
            resolved = cand.resolve(strict=True)
        except FileNotFoundError as exc:
            raise RendererUnavailableError(f"--image-studio path not found: {cand}") from exc
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            raise RendererUnavailableError(f"--image-studio is not a regular file: {resolved}")
        if st.st_uid not in (os.geteuid(), 0):
            raise PermissionError(f"foreign --image-studio ownership forbidden: {resolved}")
        if st.st_mode & 0o002:
            raise PermissionError(f"world-writable --image-studio executable forbidden: {resolved}")
        if os.access(resolved, os.X_OK):
            return [str(resolved)], True
        if resolved.suffix.lower() == ".py":
            return [sys.executable, str(resolved)], True
        raise RendererUnavailableError(f"--image-studio file is not executable: {resolved}")
    found = shutil.which(raw)
    if not found:
        raise RendererUnavailableError(f"--image-studio executable not found on PATH: {raw!r}")
    return [found], True


@contextlib.contextmanager
def _private_staging_dir():
    raw_dir = tempfile.mkdtemp(prefix="mc-cards-stage-")
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    sfd = os.open(raw_dir, os.O_RDONLY | o_dir | o_nofollow)
    try:
        os.fchmod(sfd, 0o700)
        st = os.fstat(sfd)
        if not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o777) != 0o700:
            raise PermissionError("failed to enforce 0700 mode on private card staging directory")
        yield Path(raw_dir), sfd
    finally:
        os.close(sfd)
        shutil.rmtree(raw_dir, ignore_errors=True)


def _is_bare_filename(name: Any) -> bool:
    return (
        isinstance(name, str)
        and bool(name.strip())
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
    )


@contextlib.contextmanager
def _cards_publish_lock_at_fd(out_fd: int, out_canon: Path):
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        lfd = os.open(_CARDS_LOCK_NAME, os.O_RDWR | os.O_CREAT | o_nofollow, 0o600, dir_fd=out_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden at cards lock file: {out_canon / _CARDS_LOCK_NAME}") from exc
        raise
    try:
        st = os.fstat(lfd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular cards lock file forbidden: {out_canon / _CARDS_LOCK_NAME}")
        if os.geteuid() != 0 and st.st_uid != os.geteuid():
            raise PermissionError(f"foreign ownership on cards lock file: {out_canon / _CARDS_LOCK_NAME}")
        os.fchmod(lfd, 0o600)
        fcntl.flock(lfd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def _load_verified_prior_state_at_fd(
    out_fd: int, out_canon: Path
) -> tuple[list[dict[str, Any]], set[str]]:
    from . import cli as _cli

    prior_history: list[dict[str, Any]] = []
    owned_shortcuts: set[str] = set()

    raw_mf = _cli._read_rel_at_fd(out_fd, out_canon, "manifest.json", max_bytes=4_000_000)
    if raw_mf is not None:
        try:
            doc = json.loads(raw_mf.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"refusing to overwrite non-JSON existing manifest.json in {out_canon}") from exc
        if not isinstance(doc, dict) or doc.get("schema") != CARDS_SCHEMA:
            raise ValueError(f"refusing to overwrite non-MedCare manifest.json in {out_canon}")
        seen_ids: set[str] = set()
        for h_ent in doc.get("release_history") or []:
            if isinstance(h_ent, dict):
                hrid = str(h_ent.get("release_id") or "")
                hfiles = [f for f in (h_ent.get("files") or []) if _is_bare_filename(f)]
                if _RELEASE_ID_RE.match(hrid) and hrid not in seen_ids:
                    seen_ids.add(hrid)
                    prior_history.append({"release_id": hrid, "files": hfiles})
        rid = str(doc.get("release_id") or "")
        if _RELEASE_ID_RE.match(rid) and rid not in seen_ids:
            cur_files = [f for f in (doc.get("managed_shortcuts") or []) if _is_bare_filename(f)]
            prior_history.append({"release_id": rid, "files": cur_files})
        for sc in doc.get("managed_shortcuts") or []:
            if _is_bare_filename(sc) and sc != "manifest.json":
                owned_shortcuts.add(sc)

    raw_sc = _cli._read_rel_at_fd(out_fd, out_canon, _SHORTCUT_LEDGER_NAME, max_bytes=1_000_000)
    if raw_sc is not None:
        with contextlib.suppress(Exception):
            sdoc = json.loads(raw_sc.decode("utf-8"))
            if isinstance(sdoc, dict) and isinstance(sdoc.get("shortcuts"), list):
                for sc in sdoc["shortcuts"]:
                    if _is_bare_filename(sc) and sc != "manifest.json":
                        owned_shortcuts.add(sc)

    return prior_history, owned_shortcuts


def _remove_owned_release_at_fd(releases_fd: int, rel_name: str, owned_files: Sequence[str]) -> None:
    if not _RELEASE_ID_RE.match(rel_name):
        return
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        rfd = os.open(rel_name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=releases_fd)
    except OSError:
        return
    try:
        for fn in owned_files:
            if _is_bare_filename(fn):
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.unlink(fn, dir_fd=rfd)
    finally:
        os.close(rfd)
    with contextlib.suppress(FileNotFoundError, OSError):
        os.rmdir(rel_name, dir_fd=releases_fd)


@contextlib.contextmanager
def _private_out_dir_nofollow(raw_path: str | Path):
    from . import cli as _cli

    canon, fd = _cli._open_pinned_dir_nofollow(raw_path, mode=0o700, forbid_inside_engine=True)
    try:
        if canon in (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"), Path.home()):
            raise PermissionError(f"refusing shared or top-level directory as card output root: {canon}")
        st = os.fstat(fd)
        my_uid = os.geteuid()
        if my_uid != 0 and st.st_uid != my_uid:
            raise PermissionError(f"card output directory must be owned by current UID ({my_uid}): {canon}")
        if st.st_mode & stat.S_ISVTX:
            raise PermissionError(f"sticky shared directory forbidden as card output root: {canon}")
        if (st.st_mode & 0o777) != 0o700:
            os.fchmod(fd, 0o700)
        st_after = os.fstat(fd)
        if (st_after.st_mode & 0o777) != 0o700:
            raise PermissionError(f"unable to enforce 0700 private permissions on card output directory: {canon}")

        with _cards_publish_lock_at_fd(fd, canon):
            scan_fd = os.dup(fd)
            try:
                os.lseek(scan_fd, 0, os.SEEK_SET)
                with os.scandir(scan_fd) as it:
                    for ent in it:
                        if ent.is_symlink():
                            raise ValueError(f"symlink forbidden inside card output directory: {canon / ent.name}")
                        est = ent.stat(follow_symlinks=False)
                        if not (stat.S_ISREG(est.st_mode) or stat.S_ISDIR(est.st_mode)):
                            raise ValueError(
                                f"special non-regular entry forbidden inside card output directory: {canon / ent.name}"
                            )
                        if my_uid != 0 and est.st_uid != my_uid:
                            raise PermissionError(f"foreign ownership forbidden inside card output directory: {canon / ent.name}")
            finally:
                os.close(scan_fd)

            yield canon, fd
    finally:
        os.close(fd)


def _is_positive_lint_pass(lint_payload: Any) -> bool:
    if not isinstance(lint_payload, dict):
        return False
    if lint_payload.get("passed") is not True:
        return False
    err_cnt = lint_payload.get("error_count")
    if not (isinstance(err_cnt, int) and not isinstance(err_cnt, bool) and err_cnt == 0):
        return False
    errs = lint_payload.get("errors")
    if not isinstance(errs, list) or len(errs) != 0:
        return False
    return True


def _render_card_png_in_stage(
    studio_cmd: list[str],
    stage_dir: Path,
    stage_fd: int,
    html_rel: str,
    png_rel: str,
    html_bytes: bytes,
    *,
    width: int = 1080,
    scale: int = 2,
    probe_height: int = 3200,
) -> tuple[int, bytes]:
    from . import cli as _cli

    _cli._atomic_write_at_fd(stage_fd, stage_dir, html_rel, html_bytes, mode=0o600, dir_mode=0o700)
    html_path = stage_dir / html_rel
    png_path = stage_dir / png_rel
    child_env = dict(os.environ)
    if os.environ.get("MEDCARE_ALLOW_REMOTE_RENDERER") != "1":
        child_env["IMAGE_STUDIO_SERVER"] = ""

    lint_proc = subprocess.run(
        [*studio_cmd, "lint", "--html", str(html_path), "--width", str(width), "--height", str(probe_height), "--json"],
        capture_output=True,
        text=True,
        env=child_env,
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
        raise RuntimeError(f"image-studio lint failed for {html_rel}: {detail[:300]}")

    canvas_h = 1432.0
    if isinstance(lint_obj, dict) and isinstance(lint_obj.get("canvas"), dict):
        raw_ch = lint_obj["canvas"].get("h")
        if (
            isinstance(raw_ch, (int, float))
            and not isinstance(raw_ch, bool)
            and math.isfinite(float(raw_ch))
            and 0 < float(raw_ch) <= 32000
        ):
            canvas_h = float(raw_ch)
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
            str(scale),
            "--lint",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=120,
    )
    if ren_proc.returncode != 0:
        detail = (ren_proc.stdout or ren_proc.stderr or f"rc={ren_proc.returncode}").strip()
        raise RuntimeError(f"image-studio render failed for {html_rel}: {detail[:400]}")
    if not ren_proc.stdout.strip():
        raise RuntimeError(f"image-studio returned empty JSON output (missing final DOM lint evidence) for {html_rel}")
    try:
        ren_json = json.loads(ren_proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"image-studio returned malformed JSON output for {html_rel}: {exc}") from exc
    if not isinstance(ren_json, dict) or ren_json.get("ok") is not True:
        raise RuntimeError(f"image-studio did not confirm ok=true for {html_rel}")
    if not _is_positive_lint_pass(ren_json.get("lint")):
        raise RuntimeError(f"image-studio missing positive final DOM lint PASS evidence for {html_rel}")

    png_bytes = _cli._read_rel_at_fd(stage_fd, stage_dir, png_rel, max_bytes=32_000_000)
    if not png_bytes:
        raise RuntimeError(f"image-studio produced no PNG output for {html_rel}")
    decode_and_verify_rendered_png(
        png_bytes,
        expected_width=width * scale,
        expected_height=tight_h * scale,
        min_height=320 * scale,
    )
    return tight_h, png_bytes


def _validate_no_output_overlap(
    spec_path: str | Path,
    out_dir: str | Path,
    export_prompts: str | Path | None,
) -> Path | None:
    if not export_prompts:
        return None
    prompt_dst = planner.validate_output_path_nofollow(export_prompts)
    if prompt_dst.exists() and prompt_dst.is_dir():
        raise ValueError(f"--export-prompts cannot point to a directory: {prompt_dst}")
    spec_p = Path(spec_path).expanduser()
    spec_abs = (Path.cwd() / spec_p if not spec_p.is_absolute() else spec_p).resolve(strict=False)
    out_p = Path(out_dir).expanduser()
    out_abs = (Path.cwd() / out_p if not out_p.is_absolute() else out_p).resolve(strict=False)
    if prompt_dst == spec_abs:
        raise ValueError(f"--export-prompts overlaps input spec file: {prompt_dst}")
    if prompt_dst == out_abs or prompt_dst.is_relative_to(out_abs) or out_abs.is_relative_to(prompt_dst):
        raise ValueError(
            f"--export-prompts ({prompt_dst}) must not overlap card output directory or its files ({out_abs})"
        )
    return prompt_dst


def _atomic_switch_manifest(out_fd: int, tmp_manifest_name: str) -> None:
    os.replace(tmp_manifest_name, "manifest.json", src_dir_fd=out_fd, dst_dir_fd=out_fd)


def _prepare_prior_state_and_check_collisions_locked(
    out_fd: int,
    out_canon: Path,
    bundle_files: dict[str, bytes],
) -> tuple[list[dict[str, Any]], set[str]]:
    prior_history, owned_shortcuts = _load_verified_prior_state_at_fd(out_fd, out_canon)

    scan_fd = os.dup(out_fd)
    try:
        os.lseek(scan_fd, 0, os.SEEK_SET)
        with os.scandir(scan_fd) as it:
            top_entries = {ent.name: ent for ent in it}
    finally:
        os.close(scan_fd)

    if "manifest.json" in top_entries and top_entries["manifest.json"].is_dir(follow_symlinks=False):
        raise ValueError(f"directory collides with manifest.json: {out_canon / 'manifest.json'}")
    if "releases" in top_entries and not top_entries["releases"].is_dir(follow_symlinks=False):
        raise ValueError(f"non-directory entry collides with releases/: {out_canon / 'releases'}")

    for fname in sorted(bundle_files):
        if fname in top_entries:
            if top_entries[fname].is_dir(follow_symlinks=False):
                raise ValueError(f"directory collides with card output filename: {out_canon / fname}")
            if fname not in owned_shortcuts:
                raise ValueError(
                    f"refusing to overwrite unregistered existing file in output directory: {out_canon / fname}"
                )
    return prior_history, owned_shortcuts


def _publish_immutable_release_locked(
    out_fd: int,
    out_canon: Path,
    release_id: str,
    bundle_files: dict[str, bytes],
    manifest_bytes: bytes,
    owned_shortcuts: set[str],
    expired_releases: list[dict[str, Any]],
) -> bool:
    from . import cli as _cli

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    manifest_switched = False
    bundle_names = sorted(bundle_files.keys())

    with contextlib.suppress(FileExistsError):
        os.mkdir("releases", 0o700, dir_fd=out_fd)
    releases_fd = os.open("releases", os.O_RDONLY | o_dir | o_nofollow, dir_fd=out_fd)
    try:
        os.fchmod(releases_fd, 0o700)
        os.mkdir(release_id, 0o700, dir_fd=releases_fd)
        rel_fd = os.open(release_id, os.O_RDONLY | o_dir | o_nofollow, dir_fd=releases_fd)
        written_rel_files: list[str] = []
        try:
            os.fchmod(rel_fd, 0o700)
            rel_label = out_canon / "releases" / release_id
            for fname, payload in sorted(bundle_files.items()):
                _cli._atomic_write_at_fd(rel_fd, rel_label, fname, payload, mode=0o600, dir_mode=0o700)
                written_rel_files.append(fname)
                st_f = os.stat(fname, dir_fd=rel_fd, follow_symlinks=False)
                if not stat.S_ISREG(st_f.st_mode) or (st_f.st_mode & 0o777) != 0o600 or st_f.st_size != len(payload):
                    raise RuntimeError(f"immutable release verification failed for {fname}")
            os.fsync(rel_fd)
        except BaseException:
            os.close(rel_fd)
            rel_fd = -1
            _remove_owned_release_at_fd(releases_fd, release_id, written_rel_files)
            raise
        finally:
            if rel_fd >= 0:
                os.close(rel_fd)
        os.fsync(releases_fd)

        tmp_mf = f".manifest.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        tfd = os.open(tmp_mf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=out_fd)
        try:
            os.fchmod(tfd, 0o600)
            mv = memoryview(manifest_bytes)
            while mv:
                mv = mv[os.write(tfd, mv) :]
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            _atomic_switch_manifest(out_fd, tmp_mf)
            manifest_switched = True
            os.fsync(out_fd)
        except BaseException:
            if tfd >= 0:
                os.close(tfd)
            if not manifest_switched:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_mf, dir_fd=out_fd)
                _remove_owned_release_at_fd(releases_fd, release_id, bundle_names)
            raise

        union_shortcuts = sorted(owned_shortcuts | set(bundle_names))
        _cli._atomic_write_at_fd(
            out_fd,
            out_canon,
            _SHORTCUT_LEDGER_NAME,
            (json.dumps({"shortcuts": union_shortcuts}, ensure_ascii=False) + "\n").encode("utf-8"),
            mode=0o600,
            dir_mode=0o700,
        )

        for fname, payload in sorted(bundle_files.items()):
            _cli._atomic_write_at_fd(out_fd, out_canon, fname, payload, mode=0o600, dir_mode=0o700)
        for stale_sc in sorted(owned_shortcuts - set(bundle_names)):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(stale_sc, dir_fd=out_fd)
        _cli._atomic_write_at_fd(
            out_fd,
            out_canon,
            _SHORTCUT_LEDGER_NAME,
            (json.dumps({"shortcuts": bundle_names}, ensure_ascii=False) + "\n").encode("utf-8"),
            mode=0o600,
            dir_mode=0o700,
        )

        for exp_ent in expired_releases:
            _remove_owned_release_at_fd(releases_fd, exp_ent["release_id"], exp_ent["files"])
        if expired_releases:
            os.fsync(releases_fd)
        os.fsync(out_fd)
        return manifest_switched
    finally:
        os.close(releases_fd)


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
    deck_subtitle = str(spec.get("subtitle") or spec.get("summary") or "").strip()
    patient_display = str(spec.get("patient_display") or "").strip()
    extra_blocked = [str(x) for x in (spec.get("patient_aliases") or []) if str(x).strip()]
    safety_footer = str(
        spec.get("safety_footer")
        or spec.get("footer")
        or "非诊断性参考 · 具体检查开单、旧片复核与用药方案请遵接诊医师当面医嘱"
    ).strip()

    validate_card_clinical_humility(deck_title, field_label="deck_title")
    validate_card_clinical_humility(deck_subtitle, field_label="subtitle")
    validate_card_clinical_humility(patient_display, field_label="patient_display")
    validate_card_clinical_humility(safety_footer, field_label="safety_footer")

    raw_cards = spec.get("cards")
    if not isinstance(raw_cards, list) or not raw_cards:
        raise ValueError("card spec requires a non-empty 'cards' array")

    prompt_dst = _validate_no_output_overlap(spec_path, out_dir, export_prompts)

    spec_p = Path(spec_path).expanduser()
    if not spec_p.is_absolute():
        spec_p = Path.cwd() / spec_p
    spec_parent = spec_p.parent

    compiled_cards: list[dict[str, Any]] = []
    prompt_entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    overload_cards: list[str] = []
    degraded_fallback = False

    for idx, rc in enumerate(raw_cards, 1):
        if not isinstance(rc, dict):
            raise ValueError(f"cards[{idx - 1}] must be a JSON object")
        kind = str(rc.get("kind") or "").strip().lower()
        if kind not in CARD_KINDS:
            raise ValueError(f"cards[{idx - 1}] has unsupported kind {kind!r}; expected one of {CARD_KINDS}")
        title = str(rc.get("title") or "").strip()
        if not title:
            raise ValueError(f"cards[{idx - 1}] requires non-empty 'title'")

        raw_items_list: list[Any] = []
        if isinstance(rc.get("items"), list):
            raw_items_list.extend(rc["items"])
        if isinstance(rc.get("questions"), list):
            raw_items_list.extend(rc["questions"])
        if not raw_items_list:
            raise ValueError(f"cards[{idx - 1}] requires a non-empty 'items' (or 'questions') array")
        items = [_normalize_item(it, j) for j, it in enumerate(raw_items_list, 1)]

        slug = _slugify(str(rc.get("slug") or rc.get("id") or ""), kind)
        card_id = f"card-{idx:02d}-{slug}"
        card_sub = str(rc.get("subtitle") or "").strip()
        card_summary = str(rc.get("summary") or "").strip()
        card_badge = str(rc.get("badge") or "").strip()
        card_footer = str(rc.get("footer") or "").strip()

        validate_card_clinical_humility(title, field_label=f"{card_id}.title")
        validate_card_clinical_humility(card_sub, field_label=f"{card_id}.subtitle")
        validate_card_clinical_humility(card_summary, field_label=f"{card_id}.summary")
        validate_card_clinical_humility(card_badge, field_label=f"{card_id}.badge")
        validate_card_clinical_humility(card_footer, field_label=f"{card_id}.footer")
        _validate_consultation_text_structure(kind, card_sub, f"{card_id}.subtitle")
        _validate_consultation_text_structure(kind, card_summary, f"{card_id}.summary")

        for cname in ("callout", "tip"):
            cv = rc.get(cname)
            if isinstance(cv, dict):
                c_lbl_s = str(cv.get("label") or "")
                c_txt_s = str(cv.get("text") or cv.get("body") or "")
                validate_card_clinical_humility(c_lbl_s, field_label=f"{card_id}.{cname}.label")
                validate_card_clinical_humility(c_txt_s, field_label=f"{card_id}.{cname}.text")
                _validate_consultation_text_structure(kind, c_txt_s, f"{card_id}.{cname}.text")
            elif isinstance(cv, str):
                validate_card_clinical_humility(cv, field_label=f"{card_id}.{cname}")
                _validate_consultation_text_structure(kind, cv, f"{card_id}.{cname}")

        for j, it in enumerate(items, 1):
            validate_card_clinical_humility(it["action"], field_label=f"{card_id}.items[{j}].action")
            validate_card_clinical_humility(it["body"], field_label=f"{card_id}.items[{j}].body")
            for hl in it["highlights"]:
                validate_card_clinical_humility(hl, field_label=f"{card_id}.items[{j}].highlights")
            _validate_consultation_item_structure(kind, it, f"{card_id}.items[{j}]")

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

        preset_id, safe_preset_prompt, stripped_custom = resolve_exportable_scene_preset(
            rc,
            kind=kind,
            export_prompts_requested=bool(export_prompts),
            patient_display=patient_display,
            extra_blocked=extra_blocked,
        )
        if stripped_custom:
            warnings.append({
                "code": "CUSTOM_PROMPT_ISOLATED_LOCAL",
                "card_id": card_id,
                "message": f"{card_id}: custom illustration_prompt kept local-only; mapped external preset to {preset_id!r}",
            })
        prompt_entries.append({
            "slot_id": f"slot_{idx:02d}",
            "kind": kind,
            "scene_preset": preset_id,
            "aspect_ratio": "4:3",
            "prompt": safe_preset_prompt,
        })

        illus_ref = str(rc.get("illustration") or "").strip()
        illus_uri = ""
        if illus_ref:
            try:
                illus_uri = _load_illustration_data_uri(illus_ref, spec_parent)
            except IllustrationAssetUnavailableError as exc:
                degraded_fallback = True
                warnings.append({
                    "code": "ILLUSTRATION_FALLBACK_SVG",
                    "card_id": card_id,
                    "message": f"{card_id}: illustration unavailable ({exc}); degraded to built-in offline SVG icon",
                })

        compiled_cards.append({
            "card_id": card_id,
            "kind": kind,
            "title": title,
            "subtitle": card_sub,
            "summary": card_summary,
            "badge": card_badge,
            "footer": card_footer,
            "callout": rc.get("callout"),
            "tip": rc.get("tip"),
            "items": items,
            "scene_preset": preset_id,
            "illustration_mode": "raster_inline" if illus_uri else "svg_fallback",
            "illustration_data_uri": illus_uri,
            "html_file": f"{card_id}.html",
            "png_file": f"{card_id}.png",
        })

    html_layout_map: dict[str, str] = {}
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
        _verify_visible_html_humility(html_str, c["html_file"])
        html_layout_map[c["html_file"]] = html_str
        html_bytes = html_str.encode("utf-8")
        c["html_bytes"] = html_bytes
        c["html_sha256"] = hashlib.sha256(html_bytes).hexdigest()

    render_status = "fallback_svg_html" if degraded_fallback else "html_only"
    render_note = (
        "degraded cleanly to offline vector SVG + standalone HTML cards"
        if degraded_fallback
        else "generated standalone HTML cards and gallery"
    )
    if render_png:
        studio_cmd: list[str] | None = None
        studio_configured = False
        try:
            studio_cmd, studio_configured = _resolve_image_studio_cmd(image_studio)
        except RendererUnavailableError as exc:
            degraded_fallback = True
            render_status = "fallback_svg_html"
            render_note = f"renderer unavailable ({exc}); degraded cleanly to offline vector SVG + HTML cards"
            warnings.append({
                "code": "RENDERER_UNAVAILABLE_FALLBACK",
                "message": render_note,
            })

        if degraded_fallback:
            render_status = "fallback_svg_html"
            if studio_cmd is not None:
                render_note = (
                    "configured illustration asset missing/degraded; kept consistent fallback_svg_html bundle "
                    "instead of partial PNG rendering"
                )
        elif studio_cmd is None and not studio_configured:
            render_status = "html_only"
            render_note = (
                "no --image-studio CLI or MEDCARE_IMAGE_STUDIO_CLI configured; "
                "generated honest HTML-only deliverables without fake PNGs"
            )
        elif studio_cmd is not None:
            try:
                with _private_staging_dir() as (stage_dir, stage_fd):
                    for c in compiled_cards:
                        tight_h, png_b = _render_card_png_in_stage(
                            studio_cmd,
                            stage_dir,
                            stage_fd,
                            c["html_file"],
                            c["png_file"],
                            c["html_bytes"],
                        )
                        c["tight_height_px"] = tight_h
                        c["png_bytes"] = png_b
                        c["png_sha256"] = hashlib.sha256(png_b).hexdigest()
                render_status = "rendered_png"
                render_note = "rendered verified @2x tight-height PNGs in private 0700 staging with DOM lint gate"
            except (RuntimeError, ValueError, TypeError, KeyError, ArithmeticError, OSError, subprocess.SubprocessError) as exc:
                for c in compiled_cards:
                    c.pop("tight_height_px", None)
                    c.pop("png_bytes", None)
                    c.pop("png_sha256", None)
                degraded_fallback = True
                render_status = "fallback_svg_html"
                render_note = f"PNG rendering degraded to offline vector SVG + HTML ({exc})"
                warnings.append({
                    "code": "RENDER_FAILED_FALLBACK",
                    "message": render_note[:400],
                })

    gallery_html = render_gallery_html(
        deck_title=deck_title,
        deck_subtitle=deck_subtitle,
        patient_display=patient_display,
        safety_footer=safety_footer,
        card_entries=compiled_cards,
        render_status=render_status,
    )
    _verify_visible_html_humility(gallery_html, "index.html")
    html_layout_map["index.html"] = gallery_html
    lay_audit = reconcile.audit_html_layout_map(html_layout_map, zero_layer=True)
    if lay_audit["verdict"] != "PASS":
        raise RuntimeError(f"generated card HTML failed Zero-Layer/SVG layout gate: {lay_audit['violations']}")
    gallery_bytes = gallery_html.encode("utf-8")

    with _private_out_dir_nofollow(out_dir) as (out_canon, out_fd):
        if prompt_dst is not None:
            if prompt_dst == out_canon or prompt_dst.is_relative_to(out_canon) or out_canon.is_relative_to(prompt_dst):
                raise ValueError(
                    f"--export-prompts ({prompt_dst}) must not overlap card output directory ({out_canon})"
                )
        release_id = f"rel-{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(4)}"
        rel_dir_path = out_canon / "releases" / release_id
        rel_prefix = f"releases/{release_id}"
        bundle_files: dict[str, bytes] = {"index.html": gallery_bytes}
        manifest_cards: list[dict[str, Any]] = []
        png_files: list[str] = []

        for c in compiled_cards:
            bundle_files[c["html_file"]] = c["html_bytes"]
            mc: dict[str, Any] = {
                "card_id": c["card_id"],
                "kind": c["kind"],
                "title": c["title"],
                "item_count": len(c["items"]),
                "scene_preset": c["scene_preset"],
                "illustration_mode": c["illustration_mode"],
                "html_file": f"{rel_prefix}/{c['html_file']}",
                "html_sha256": c["html_sha256"],
            }
            if render_status == "rendered_png" and c.get("png_bytes") and c.get("png_sha256"):
                bundle_files[c["png_file"]] = c["png_bytes"]
                mc["png_file"] = f"{rel_prefix}/{c['png_file']}"
                mc["png_sha256"] = c["png_sha256"]
                mc["tight_height_px"] = c["tight_height_px"]
                png_files.append(str(rel_dir_path / c["png_file"]))
            manifest_cards.append(mc)

        spec_canon = spec_p.resolve(strict=False)
        if spec_canon in {out_canon / fn for fn in (*bundle_files, "manifest.json")}:
            raise ValueError(f"input spec file overlaps managed card output artifact: {spec_canon}")

        prior_history, owned_shortcuts = _prepare_prior_state_and_check_collisions_locked(
            out_fd, out_canon, bundle_files
        )
        while (out_canon / "releases" / release_id).exists():
            release_id = f"rel-{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(4)}"
            rel_dir_path = out_canon / "releases" / release_id
            rel_prefix = f"releases/{release_id}"
            png_files = []
            for c, mc in zip(compiled_cards, manifest_cards):
                mc["html_file"] = f"{rel_prefix}/{c['html_file']}"
                if mc.get("png_file"):
                    mc["png_file"] = f"{rel_prefix}/{c['png_file']}"
                    png_files.append(str(rel_dir_path / c["png_file"]))

        full_history = [
            *(h for h in prior_history if h["release_id"] != release_id),
            {"release_id": release_id, "files": sorted(bundle_files.keys())},
        ]
        expired_releases = full_history[:-_MAX_RETAINED_RELEASES] if len(full_history) > _MAX_RETAINED_RELEASES else []
        retained_history = full_history[-_MAX_RETAINED_RELEASES:]

        manifest = {
            "schema": CARDS_SCHEMA,
            "engine_version": __version__,
            "status": "DEGRADED" if degraded_fallback else "OK",
            "degraded": degraded_fallback,
            "release_id": release_id,
            "release_dir": str(rel_dir_path),
            "retention_policy": {
                "mode": "keep_recent_manifest_releases",
                "max_retained_releases": _MAX_RETAINED_RELEASES,
            },
            "retained_releases": [h["release_id"] for h in retained_history],
            "release_history": retained_history,
            "out_dir": str(out_canon),
            "gallery_html": str(rel_dir_path / "index.html"),
            "gallery_rel": f"{rel_prefix}/index.html",
            "gallery_sha256": hashlib.sha256(gallery_bytes).hexdigest(),
            "render_status": render_status,
            "render_note": render_note,
            "cards_count": len(manifest_cards),
            "managed_shortcuts": sorted(bundle_files.keys()),
            "html_files": [str(rel_dir_path / c["html_file"]) for c in compiled_cards],
            "png_files": png_files,
            "prompts_exported": str(prompt_dst) if prompt_dst is not None else None,
            "clinical_humility_heuristic_check": "passed",
            "requires_human_clinical_signoff": True,
            "clinical_humility_boundary_note": CLINICAL_HUMILITY_BOUNDARY_NOTE,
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

        old_prompt_bytes: bytes | None = None
        prompt_existed = False
        if prompt_dst is not None and prompt_dst.exists():
            prompt_existed = True
            old_prompt_bytes, _ = planner.read_abs_file_nofollow(prompt_dst, max_bytes=4_000_000)

        if prompt_dst is not None:
            planner.write_json_output_nofollow(
                prompt_dst,
                {
                    "schema": PROMPTS_SCHEMA,
                    "zero_phi_verified": True,
                    "isolation_policy": "allowlist_scene_presets_only",
                    "prompts": prompt_entries,
                },
            )
        try:
            _publish_immutable_release_locked(
                out_fd,
                out_canon,
                release_id,
                bundle_files,
                manifest_bytes,
                owned_shortcuts,
                expired_releases,
            )
        except BaseException:
            now_mf_raw = _cli._read_rel_at_fd(out_fd, out_canon, "manifest.json", max_bytes=4_000_000)
            switched_on_disk = False
            if now_mf_raw:
                with contextlib.suppress(Exception):
                    switched_on_disk = json.loads(now_mf_raw.decode("utf-8")).get("release_id") == release_id
            if prompt_dst is not None and not switched_on_disk:
                with contextlib.suppress(OSError, ValueError):
                    if prompt_existed and old_prompt_bytes is not None:
                        from . import packs as _packs
                        _packs._atomic_write_file_nofollow(prompt_dst, old_prompt_bytes, mode=0o600)
                    elif not prompt_existed:
                        prompt_dst.unlink(missing_ok=True)
            raise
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
