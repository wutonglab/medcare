"""Full-volume longitudinal laboratory matrix, unit harmonization, drug-lab safety rules, event-anchored dynamics, and deterministic clinical calculators."""
import csv, datetime, io, math, re

ALIASES = {
    "tbil": ("总胆红素", "TBIL", "T-BIL", "Total Bilirubin"),
    "dbil": ("直接胆红素", "结合胆红素", "DBIL", "D-BIL", "Direct Bilirubin"),
    "ibil": ("间接胆红素", "非结合胆红素", "IBIL", "I-BIL"),
    "alt": ("ALT", "谷丙转氨酶", "丙氨酸氨基转移酶", "GPT"),
    "ast": ("AST", "谷草转氨酶", "天门冬氨酸氨基转移酶", "GOT"),
    "ast_alt": ("AST/ALT", "谷草/谷丙"),
    "alp": ("ALP", "AKP", "碱性磷酸酶"),
    "ggt": ("GGT", "γ-GT", "γ-谷氨酰转移酶", "谷氨酰转肽酶"),
    "che": ("胆碱酯酶", "CHE", "ChE"),
    "tba": ("总胆汁酸", "TBA"),
    "cg": ("甘胆酸", "CG"),
    "tp": ("总蛋白", "TP"),
    "alb": ("白蛋白", "血清白蛋白", "ALB", "Albumin"),
    "glb": ("球蛋白", "GLB", "GLOB"),
    "ag_ratio": ("白球比", "白蛋白/球蛋白", "A/G"),
    "pa": ("前白蛋白", "PA", "PAB", "Prealbumin"),
    "glu": ("葡萄糖", "血糖", "空腹血糖", "随机血糖", "GLU", "FBG"),
    "hba1c": ("HbA1c", "糖化血红蛋白", "GHb"),
    "ga": ("糖化白蛋白", "GA"),
    "ins": ("空腹胰岛素", "胰岛素", "INS", "FINS"),
    "c_pep": ("空腹 C 肽", "空腹C肽", "C肽", "C-肽", "C-Peptide"),
    "ket": ("血酮", "β-羟丁酸", "尿酮体", "酮体", "KET"),
    "bun": ("尿素", "尿素氮", "血尿素氮", "UREA", "BUN"),
    "cr": ("肌酐", "血肌酐", "血清肌酐", "Cr", "CREA", "SCr"),
    "egfr": ("估算肾小球滤过率", "eGFR", "GFR"),
    "cysc": ("血清胱抑素 C", "血清胱抑素C", "胱抑素C", "CysC"),
    "ua": ("尿酸", "血尿酸", "UA"),
    "co2": ("二氧化碳", "二氧化碳结合力", "碳酸氢根", "CO2", "TCO2", "HCO3", "HCO3-"),
    "k": ("钾", "血钾", "血清钾", "K", "K+"),
    "na": ("钠", "血钠", "血清钠", "Na", "Na+"),
    "cl": ("氯", "血氯", "血清氯", "Cl", "Cl-"),
    "ca": ("钙", "血钙", "总钙", "血清钙", "Ca", "Ca2+"),
    "ica": ("游离钙", "离子钙", "iCa"),
    "mg": ("镁", "血镁", "血清镁", "Mg", "Mg2+"),
    "phos": ("无机磷", "血磷", "磷", "P", "PHOS", "IP"),
    "lac": ("乳酸", "血乳酸", "LAC", "Lactate"),
    "ldh": ("乳酸脱氢酶", "LDH"),
    "ck": ("肌酸激酶", "CK", "CPK"),
    "ckmb": ("肌酸激酶同工酶", "CK-MB", "CKMB"),
    "amy": ("血淀粉酶", "血清淀粉酶", "淀粉酶", "α-淀粉酶", "AMY"),
    "drain_amy": ("引流液淀粉酶", "腹腔引流液淀粉酶", "胰周引流液淀粉酶", "左腹腔引流液淀粉酶", "右腹腔引流液淀粉酶", "文氏孔引流液淀粉酶"),
    "drain_tbil": ("引流液总胆红素", "引流液胆红素", "腹腔引流液总胆红素", "腹腔引流液胆红素"),
    "drain_tg": ("引流液甘油三酯", "腹腔引流液甘油三酯"),
    "lip": ("脂肪酶", "血清脂肪酶", "LIP", "LPS"),
    "tc": ("总胆固醇", "TC", "CHOL"),
    "tg": ("甘油三酯", "TG"),
    "hdl": ("HDL-C", "高密度脂蛋白胆固醇", "HDL"),
    "ldl": ("LDL-C", "低密度脂蛋白胆固醇", "LDL"),
    "hcy": ("同型半胱氨酸", "HCY", "Hcy"),
    "wbc": ("白细胞", "白细胞计数", "WBC"),
    "rbc": ("红细胞", "红细胞计数", "RBC"),
    "hb": ("血红蛋白", "HGB", "Hb"),
    "hct": ("红细胞比积", "红细胞压积", "HCT"),
    "plt": ("血小板", "血小板计数", "PLT"),
    "neut": ("中性粒细胞", "中性粒细胞绝对值", "中性粒细胞计数", "NEUT#", "ANC"),
    "lymph": ("淋巴细胞", "淋巴细胞绝对值", "淋巴细胞计数", "LYMPH#", "LYM#"),
    "mono": ("单核细胞", "单核细胞绝对值", "MONO#"),
    "eos": ("嗜酸性粒细胞", "EOS#"),
    "baso": ("嗜碱性粒细胞", "BASO#"),
    "crp": ("C 反应蛋白", "C反应蛋白", "超敏C反应蛋白", "CRP", "hs-CRP"),
    "pct": ("降钙素原", "PCT"),
    "il6": ("白细胞介素 6", "白细胞介素-6", "白介素6", "白介素-6", "IL-6", "IL6"),
    "tt": ("凝血酶时间 TT", "凝血酶时间", "TT"),
    "pt": ("凝血酶原时间 PT", "凝血酶原时间", "PT"),
    "pta": ("凝血酶原时间活动度", "凝血酶原活动度", "PTA"),
    "inr": ("国际标准化比值 INR", "国际标准化比值", "INR"),
    "aptt": ("活化部分凝血活酶时间 APTT", "活化部分凝血活酶时间", "APTT"),
    "fib": ("纤维蛋白原", "FIB", "Fbg"),
    "ddimer": ("D-二聚体", "D-Dimer", "D-dimer", "DD"),
    "fdp": ("纤维蛋白（原）降解产物 FDP", "纤维蛋白降解产物", "FDP"),
    "ca199": ("CA19-9", "CA199", "糖类抗原19-9", "糖类抗原 19-9"),
    "cea": ("CEA", "癌胚抗原"),
    "afp": ("AFP", "甲胎蛋白"),
    "ca125": ("CA125", "CA-125", "糖类抗原125"),
    "pivka": ("PIVKA-II", "异常凝血酶原", "DCP"),
    "igg4": ("IgG4", "免疫球蛋白G4"),
    "bnp": ("NT-proBNP", "BNP", "氨基末端脑钠肽前体", "B型利钠肽"),
    "tni": ("高敏肌钙蛋白T", "高敏肌钙蛋白I", "肌钙蛋白I", "肌钙蛋白T", "hs-cTnT", "hs-cTnI", "cTnI", "cTnT"),
}


def _norm_key(s: str) -> str:
    return re.sub(r"[\s_\-()（）·]+", "", s or "").lower()


ALIAS_LOOKUP = {}
for _canon, _names in ALIASES.items():
    ALIAS_LOOKUP[_norm_key(_canon)] = _canon
    for _n in _names:
        ALIAS_LOOKUP[_norm_key(_n)] = _canon

_LEADING_NUM_RE = re.compile(
    r"^\s*(?P<cmp>≈|~|>=|<=|≥|≤|>|＞|<|＜)?\s*(?P<num>[-+]?\d+(?:\.\d+)?)\s*"
    r"(?P<arrow>[↑↓]+|\b[HL]\b)?\s*(?:[¹²³⁴⁵⁶⁷⁸⁹⁰]+)?\s*(?:[（(][^）)]*[）)])?\s*$"
)
_RANGE_INTERVAL_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*(?:–|—|-|~|～|至)\s*([-+]?\d+(?:\.\d+)?)\s*$")
_RANGE_BOUND_RE = re.compile(r"^\s*(<=|≤|<|＜|>=|≥|>|＞)\s*([-+]?\d+(?:\.\d+)?)\s*$")

_SUPERSCRIPT_DIGIT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_FULLWIDTH_UNIT_MAP = str.maketrans(
    "／×✕✖⋅·＊＋－０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "/xxxxxx+-0123456789abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz",
)


def normalize_unit_token(unit: str) -> str:
    s = re.sub(r"\s+", "", (unit or "").strip()).translate(_FULLWIDTH_UNIT_MAP).lower()
    s = s.replace("µ", "u").replace("μ", "u")
    s = re.sub(r"10([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)", lambda m: "10^" + m.group(1).translate(_SUPERSCRIPT_DIGIT_MAP), s)
    s = s.translate(_SUPERSCRIPT_DIGIT_MAP)
    s = re.sub(r"(mm|cm)\^3\b", r"\g<1>3", s)
    s = re.sub(r"m\^2\b", "m2", s)
    s = re.sub(r"^(?:1)?x(?=10\^)", "", s)
    return s


_RAW_UNIT_CONVERSIONS = {
    "tbil": ("μmol/L", {"umol/l": 1.0, "mg/dl": 17.104}),
    "dbil": ("μmol/L", {"umol/l": 1.0, "mg/dl": 17.104}),
    "ibil": ("μmol/L", {"umol/l": 1.0, "mg/dl": 17.104}),
    "cr": ("μmol/L", {"umol/l": 1.0, "mg/dl": 88.42}),
    "ua": ("μmol/L", {"umol/l": 1.0, "mg/dl": 59.48}),
    "glu": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 18.016}),
    "bun": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 2.801}),
    "lac": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 9.008}),
    "ca": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 4.008, "meq/l": 0.5}),
    "ica": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 4.008, "meq/l": 0.5}),
    "mg": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 2.4305, "meq/l": 0.5}),
    "phos": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 3.097}),
    "k": ("mmol/L", {"mmol/l": 1.0, "meq/l": 1.0, "mg/dl": 1.0 / 3.910}),
    "na": ("mmol/L", {"mmol/l": 1.0, "meq/l": 1.0, "mg/dl": 1.0 / 22.99}),
    "cl": ("mmol/L", {"mmol/l": 1.0, "meq/l": 1.0, "mg/dl": 1.0 / 35.45}),
    "tc": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 38.67}),
    "hdl": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 38.67}),
    "ldl": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 38.67}),
    "tg": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 88.57}),
    "drain_tg": ("mmol/L", {"mmol/l": 1.0, "mg/dl": 1.0 / 88.57}),
    "hb": ("g/L", {"g/l": 1.0, "g/dl": 10.0, "mg/dl": 0.01, "mmol/l": 16.114}),
    "alb": ("g/L", {"g/l": 1.0, "g/dl": 10.0, "mg/l": 0.001, "mg/dl": 0.01}),
    "tp": ("g/L", {"g/l": 1.0, "g/dl": 10.0}),
    "glb": ("g/L", {"g/l": 1.0, "g/dl": 10.0}),
    "pa": ("g/L", {"g/l": 1.0, "mg/l": 0.001, "mg/dl": 0.01}),
    "fib": ("g/L", {"g/l": 1.0, "mg/dl": 0.01}),
    "ddimer": ("mg/L", {"mg/l": 1.0, "mg/lfeu": 1.0, "ug/ml": 1.0, "ug/l": 0.001, "ng/ml": 0.001, "ng/mlfeu": 0.001}),
    "alt": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "ast": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "alp": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "ggt": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "ldh": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "ck": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "ckmb": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "amy": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "drain_amy": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "lip": ("U/L", {"u/l": 1.0, "iu/l": 1.0, "ku/l": 1000.0, "u/ml": 1000.0}),
    "rbc": ("10^12/L", {"10^12/l": 1.0, "10^6/ul": 1.0, "10^6/mm3": 1.0, "/ul": 1e-6, "/mm3": 1e-6}),
    "wbc": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "plt": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "neut": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "lymph": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "mono": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "eos": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
    "baso": ("10^9/L", {"10^9/l": 1.0, "10^3/ul": 1.0, "10^3/mm3": 1.0, "10^6/l": 0.001, "/ul": 0.001, "/mm3": 0.001}),
}
_UNIT_CONVERSIONS = {
    _c: (_bu, {normalize_unit_token(_uk): _uv for _uk, _uv in _utbl.items()})
    for _c, (_bu, _utbl) in _RAW_UNIT_CONVERSIONS.items()
}

_PLAUSIBLE_BOUNDS = {
    ("k", "mmol/l"): (1.2, 10.0),
    ("na", "mmol/l"): (100.0, 190.0),
    ("cl", "mmol/l"): (60.0, 150.0),
    ("co2", "mmol/l"): (3.0, 55.0),
    ("ca", "mmol/l"): (0.4, 5.0),
    ("alb", "g/l"): (8.0, 65.0),
    ("hb", "g/l"): (20.0, 240.0),
    ("inr", "比值"): (0.4, 15.0),
}


def canonical_test(name: str) -> str:
    return ALIAS_LOOKUP.get(_norm_key(name), "")


def unit_conversion_factor(canonical: str, unit: str) -> float | None:
    if canonical not in _UNIT_CONVERSIONS:
        return None
    _, table = _UNIT_CONVERSIONS[canonical]
    return table.get(normalize_unit_token(unit))


def harmonize_unit_value(canonical: str, val: float | None, unit: str) -> tuple[float | None, str]:
    if val is None or canonical not in _UNIT_CONVERSIONS:
        return None, ""
    base_u, _ = _UNIT_CONVERSIONS[canonical]
    factor = unit_conversion_factor(canonical, unit)
    return (val * factor, base_u) if factor is not None else (None, "")


def match_test(test_name: str, query: str) -> bool:
    if not query.strip():
        return True
    t_raw = test_name.strip()
    t_norm = _norm_key(t_raw)
    t_canon = canonical_test(t_raw)
    for token in [x.strip() for x in re.split(r"[,，;；|]+", query) if x.strip()]:
        q_norm = _norm_key(token)
        q_canon = canonical_test(token)
        if t_raw == token or t_norm == q_norm:
            return True
        if q_canon and t_canon == q_canon:
            return True
        if q_norm and q_norm in t_norm:
            return True
    return False


def _extract_flag(raw: str) -> str:
    if "↑" in raw:
        return "↑"
    if "↓" in raw:
        return "↓"
    if re.search(r"(?<![A-Za-z])H(?![A-Za-z])", raw):
        return "↑"
    if re.search(r"(?<![A-Za-z])L(?![A-Za-z])", raw):
        return "↓"
    if any(k in raw for k in ("阳性", "弱阳性")) and "阴性" not in raw:
        return "pos"
    if re.match(r"^\s*\+\d", raw):
        return "↑"
    return ""


def _parse_single_token(raw: str) -> dict:
    s = (raw or "").strip()
    flag = _extract_flag(s)
    if not s or s in ("—", "-", "N/A", "NA"):
        return dict(value=None, status="empty", approx=False, comparator="", flag="")
    if ":" in s and re.search(r"\d+\s*:\s*\d+", s):
        return dict(value=None, status="titer_or_qualitative", approx=False, comparator="", flag=flag)
    m = _LEADING_NUM_RE.match(s)
    if not m:
        return dict(value=None, status="non_numeric", approx=("≈" in s or "~" in s), comparator="", flag=flag)
    val = float(m.group("num"))
    cmp_raw = m.group("cmp") or ""
    arrow = m.group("arrow") or ""
    if "↑" in arrow or arrow == "H":
        flag = flag or "↑"
    elif "↓" in arrow or arrow == "L":
        flag = flag or "↓"
    cmp_norm = {"＞": ">", "＜": "<", "≥": ">=", "≤": "<=", "~": "≈"}.get(cmp_raw, cmp_raw)
    if cmp_norm in (">", ">="):
        status, approx = "censored_high", True
    elif cmp_norm in ("<", "<="):
        status, approx = "censored_low", True
    elif cmp_norm == "≈":
        status, approx = "approx", True
    else:
        status, approx = "exact", False
    return dict(value=val, status=status, approx=approx, comparator=cmp_norm, flag=flag)


def parse_lab_value(raw: str, unit: str = "") -> dict:
    s = (raw or "").strip()
    u = (unit or "").strip()
    if ("／" in s or re.search(r"\s+/\s+", s)) and ("／" in u or re.search(r"\s+/\s+", u)):
        v_parts = [p.strip() for p in re.split(r"／|\s+/\s+", s, maxsplit=1)]
        u_parts = [p.strip() for p in re.split(r"／|\s+/\s+", u, maxsplit=1)]
        if len(v_parts) == 2 and len(u_parts) == 2:
            p1 = _parse_single_token(v_parts[0])
            p2 = _parse_single_token(v_parts[1])
            combined_flag = p1["flag"] or p2["flag"]
            return dict(
                p1,
                flag=combined_flag,
                primary_unit=u_parts[0],
                secondary=dict(p2, unit=u_parts[1]),
            )
    res = _parse_single_token(s)
    res["primary_unit"] = u
    res["secondary"] = None
    return res


def parse_ref_range(raw: str) -> dict:
    s = (raw or "").strip()
    if not s:
        return {"low": None, "high": None}
    m = _RANGE_INTERVAL_RE.match(s)
    if m:
        lo, hi = float(m.group(1)), float(m.group(2))
        if lo <= hi:
            return {"low": lo, "high": hi}
    m2 = _RANGE_BOUND_RE.match(s)
    if m2:
        op, bound = m2.group(1), float(m2.group(2))
        if op in ("<", "＜", "<=", "≤"):
            return {"low": None, "high": bound}
        return {"low": bound, "high": None}
    return {"low": None, "high": None}


def eval_against_range(val: float | None, ref: dict) -> dict:
    if val is None:
        return {"out_of_range": None, "x_uln": None, "x_lln": None}
    lo, hi = ref.get("low"), ref.get("high")
    out, x_uln, x_lln = None, None, None
    if hi is not None and hi > 0:
        x_uln = round(val / hi, 2)
        if val > hi:
            out = "high"
    if lo is not None and lo > 0:
        x_lln = round(val / lo, 2)
        if val < lo:
            out = "low"
    elif lo is not None and val < lo:
        out = "low"
    return {"out_of_range": out, "x_uln": x_uln, "x_lln": x_lln}


_NON_BLOOD_FLUID_TOKENS = (
    "引流", "腹水", "胸水", "积液", "尿", "脑脊液", "胆汁", "胰液", "胃液", "肠液",
    "关节", "滑液", "囊液", "脓", "痰", "粪", "便", "分泌物", "拭子", "穿刺", "灌洗",
    "透析", "羊水", "唾液", "汗", "组织", "活检",
    "drain", "ascit", "pleural", "periton", "pericard", "urin", "csf", "cerebrospinal",
    "bile", "biliary", "pancreatic", "gastric", "stool", "feces", "fecal", "sputum",
    "pus", "abscess", "cyst", "effusion", "fluid", "lavage", "dialys", "synovial", "swab", "biopsy", "tissue",
)
_SYSTEMIC_BLOOD_EXACT = frozenset({
    "血", "血液", "全血", "静脉血", "动脉血", "血清", "血浆", "外周血", "末梢血", "毛细血管血", "指尖血",
    "抗凝血", "抗凝全血", "静脉全血", "动脉全血", "静脉血清", "静脉血浆", "动脉血浆", "空腹血", "随机血",
    "blood", "whole blood", "venous blood", "arterial blood", "serum", "plasma",
    "blood serum", "blood plasma", "venous serum", "venous plasma", "arterial plasma",
    "peripheral blood", "capillary blood", "fasting blood", "wb",
})
_SYSTEMIC_BLOOD_RE = re.compile(
    r"^(?:(?:edta(?:[- ]?k[23])?|肝素(?:钠|锂)?|枸橼酸(?:钠)?|柠檬酸钠|草酸钾|氟化钠)\s*)?"
    r"(?:抗凝\s*)?(?:全血|静脉血|动脉血|外周血|末梢血|血液|血清|血浆|"
    r"(?:edta|heparin(?:ized)?|citrate(?:d)?|sodium\s+citrate|lithium\s+heparin)\s+(?:whole\s+)?(?:blood|plasma|serum))$",
    re.IGNORECASE,
)


def specimen_comparable_group(specimen: str) -> str:
    raw = (specimen or "").strip()
    if not raw:
        return "other:empty"
    low = re.sub(r"\s+", " ", raw.lower())
    compact = re.sub(r"[\s_\-()（）\[\]【】·/]+", "", low)
    if any(tok in compact for tok in _NON_BLOOD_FLUID_TOKENS):
        return f"non_blood:{compact}"
    stripped = re.sub(r"[（(\[][^）)\]]*[）)\]]", "", low)
    stripped = re.sub(r"[\s_\-·/]+", " ", stripped).strip()
    stripped_zh = stripped.replace(" ", "")
    if (
        low in _SYSTEMIC_BLOOD_EXACT
        or stripped in _SYSTEMIC_BLOOD_EXACT
        or stripped_zh in _SYSTEMIC_BLOOD_EXACT
        or bool(_SYSTEMIC_BLOOD_RE.match(stripped))
        or bool(_SYSTEMIC_BLOOD_RE.match(stripped_zh))
    ):
        return "systemic_blood"
    return f"other:{compact}"


def is_systemic_blood_specimen(specimen: str) -> bool:
    return specimen_comparable_group(specimen) == "systemic_blood"


def _parse_date_flexible(date_s: str) -> datetime.date | None:
    s = (date_s or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:\D|$)", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


_CLOCK_PLACEHOLDERS = frozenset({"待定", "拟定", "待排期", "tbd", "pending", "planned", "scheduled"})
_CLOCK_SINGLE_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(am|pm))?$", re.IGNORECASE)


def _parse_single_clock_token(tok: str) -> tuple[int | None, bool]:
    m = _CLOCK_SINGLE_RE.fullmatch(tok.strip())
    if not m:
        return (None, True) if re.search(r"\d+\s*:\s*\d+", tok) else (None, False)
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or "0")
    ampm = (m.group(4) or "").lower()
    if ampm:
        if not (1 <= hh <= 12):
            return None, True
        hh = (0 if hh == 12 else hh) + (12 if ampm == "pm" else 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None, True
    return hh * 3600 + mm * 60 + ss, False


def parse_clock_seconds(tm_raw: str) -> tuple[int | None, bool]:
    s = (tm_raw or "").strip().replace("：", ":")
    if not s or s.lower() in _CLOCK_PLACEHOLDERS:
        return None, False
    parts = re.split(r"[-–—−~～至]", s, maxsplit=1)
    sec0, bad0 = _parse_single_clock_token(parts[0])
    if sec0 is None:
        return None, bad0
    if len(parts) == 2:
        sec1, _ = _parse_single_clock_token(parts[1])
        if sec1 is None:
            return None, True
    return sec0, False


def _parse_row_datetime(date_s: str, time_s: str) -> tuple[datetime.datetime | None, bool]:
    d_obj = _parse_date_flexible(date_s)
    t_clean = (time_s or "").strip().replace("：", ":")
    if t_clean:
        m_dt = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})[\sT]+(.*)$", t_clean)
        if m_dt:
            try:
                t_date = datetime.date(int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3)))
            except ValueError:
                return None, False
            if d_obj is not None and t_date != d_obj:
                return None, False
            d_obj = t_date
            t_clean = m_dt.group(4).strip()
    if t_clean:
        sec, bad = parse_clock_seconds(t_clean)
        if sec is None or bad or d_obj is None:
            return None, False
        return datetime.datetime(d_obj.year, d_obj.month, d_obj.day) + datetime.timedelta(seconds=sec), True
    if d_obj is None:
        return None, False
    return datetime.datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, 0), False


def _row_chronology_key(row: dict) -> tuple:
    dt_obj, has_tm = _parse_row_datetime(row.get("date", ""), row.get("sample_time", ""))
    if dt_obj is not None:
        return (0, dt_obj, 1 if has_tm else 0, row.get("dt_key", ""), row.get("record", ""))
    return (1, datetime.datetime.max, 0, row.get("dt_key", ""), row.get("record", ""))


def _dt_str_sort_key(dt_str: str) -> tuple:
    parts = (dt_str or "").strip().split(None, 1)
    d_p = parts[0] if parts else ""
    t_p = parts[1] if len(parts) > 1 else ""
    dt_obj, has_tm = _parse_row_datetime(d_p, t_p)
    if dt_obj is not None:
        return (0, dt_obj, 1 if has_tm else 0, dt_str)
    return (1, datetime.datetime.max, 0, dt_str)


def _infer_specimen(row: dict) -> str:
    sp = (row.get("specimen") or "").strip()
    if sp:
        return sp
    t = (row.get("test") or "").strip()
    p = (row.get("panel") or "").strip()
    if "引流" in t or "引流" in p:
        return "引流液"
    if t.startswith("尿") and t not in ("尿素", "尿素氮", "尿酸", "尿素/肌酐"):
        return "尿液"
    return "血液"


def load_all_labs(files: dict) -> list[dict]:
    lab_paths = ["records/labs/results.csv", "records/labs/supplement.csv"]
    for p in sorted(files):
        if p.startswith("records/updates/") and p.endswith(".csv") and "lab" in p and p not in lab_paths:
            lab_paths.append(p)
    rows = []
    for path in lab_paths:
        if path not in files:
            continue
        for i, r in enumerate(csv.DictReader(io.StringIO(files[path])), 2):
            date = (r.get("date") or "").strip()
            sample_time = (r.get("sample_time") or "").strip()
            test = (r.get("test") or "").strip()
            unit = (r.get("unit") or "").strip()
            raw_val = (r.get("result_as_recorded") or "").strip()
            ref_str = (r.get("ref_range") or r.get("range") or "").strip()
            panel = (r.get("panel") or "补充检验").strip()
            specimen = _infer_specimen(r)
            review = (r.get("review") or "").strip()
            source = (r.get("source") or "").strip()
            locator = (r.get("locator") or r.get("handoff_line") or "").strip()
            report_date = (r.get("report_date") or r.get("issue_date") or "").strip()
            report_time = (r.get("report_time") or r.get("issue_time") or r.get("verify_time") or "").strip()
            issued_at = (r.get("issued_at") or r.get("report_datetime") or "").strip()
            unit_aligned = (r.get("unit_aligned") or "").strip()
            parsed = parse_lab_value(raw_val, unit)
            ref = parse_ref_range(ref_str)
            ev = eval_against_range(parsed["value"], ref) if parsed["status"] in ("exact", "approx", "censored_high") else {"out_of_range": None, "x_uln": None, "x_lln": None}
            if parsed["status"] == "censored_low":
                ev = {"out_of_range": "low" if (ref.get("low") and parsed["value"] <= ref["low"]) else None, "x_uln": None, "x_lln": None}
            dt_key = f"{date} {sample_time}".strip()
            is_abn = bool(parsed["flag"] or ev["out_of_range"])
            canon = canonical_test(test)
            u_factor = unit_conversion_factor(canon, parsed["primary_unit"])
            h_val, h_unit = harmonize_unit_value(canon, parsed["value"], parsed["primary_unit"])
            rows.append(dict(
                date=date,
                sample_time=sample_time,
                report_date=report_date,
                report_time=report_time,
                issued_at=issued_at,
                unit_aligned=unit_aligned,
                dt_key=dt_key,
                specimen=specimen,
                panel=panel,
                test=test,
                canonical=canon,
                unit=unit,
                primary_unit=parsed["primary_unit"],
                unit_factor=u_factor,
                harmonized_value=h_val,
                harmonized_unit=h_unit,
                result_as_recorded=raw_val,
                value=parsed["value"],
                status=parsed["status"],
                approx=parsed["approx"],
                comparator=parsed["comparator"],
                flag=parsed["flag"],
                secondary=parsed["secondary"],
                ref_range=ref_str,
                ref_bounds=ref,
                out_of_range=ev["out_of_range"],
                x_uln=ev["x_uln"],
                is_abnormal=is_abn,
                review=review,
                source=source,
                locator=locator,
                record=f"{path}#row{i}",
            ))
    rows.sort(key=_row_chronology_key)
    return rows


def check_lab_plausibility_and_duplicates(rows: list[dict]) -> dict:
    seen = {}
    duplicates = []
    outliers = []
    for r in rows:
        dt_obj, has_tm = _parse_row_datetime(r["date"], r["sample_time"])
        tm_sig = dt_obj.strftime("%H:%M:%S") if (dt_obj is not None and has_tm) else r["sample_time"]
        sig = (r["date"], tm_sig, r["specimen"], r["canonical"] or r["test"])
        if sig in seen:
            prev = seen[sig]
            duplicates.append(dict(
                dt=r["dt_key"], test=r["test"], specimen=r["specimen"],
                first=f"{prev['result_as_recorded']} ({prev['record']})",
                second=f"{r['result_as_recorded']} ({r['record']})",
            ))
        else:
            seen[sig] = r
        if is_systemic_blood_specimen(r["specimen"]) and r["value"] is not None and r["canonical"]:
            u_low = normalize_unit_token(r["primary_unit"])
            bounds = _PLAUSIBLE_BOUNDS.get((r["canonical"], u_low)) or _PLAUSIBLE_BOUNDS.get((r["canonical"], r["primary_unit"].lower()))
            if bounds and not (bounds[0] <= r["value"] <= bounds[1]):
                outliers.append(dict(
                    dt=r["dt_key"], test=r["test"], raw=r["result_as_recorded"],
                    unit=r["unit"], expected_plausible_domain=list(bounds),
                    warning="extreme_value_check_decimal_or_unit_typo", record=r["record"],
                ))
    return dict(duplicate_timepoint_entries=duplicates, plausibility_outliers=outliers)


def _days_between(d1: str, d2: str) -> float | None:
    t1 = _parse_date_flexible(d1)
    t2 = _parse_date_flexible(d2)
    return float((t2 - t1).days) if (t1 is not None and t2 is not None) else None


def _parse_row_dt_hours(date_s: str, time_s: str) -> float | None:
    dt_obj, _ = _parse_row_datetime(date_s, time_s)
    if dt_obj is None:
        return None
    return (dt_obj - datetime.datetime(1970, 1, 1)).total_seconds() / 3600.0


_DELTA_ACK_TOKENS = ("跳变已核", "急变已核", "复测已核", "复测确认", "delta_verified", "delta_checked")


def evaluate_clinical_delta_checks(rows: list[dict], *, max_hours: float = 72.0) -> list[dict]:
    """Deterministic short-interval critical delta-check annotator for transcription-error vs acute-shift review (non-diagnostic)."""
    by_track: dict[tuple[str, str], list[tuple[int, dict]]] = {}
    for idx_r, r in enumerate(rows):
        spec_grp = specimen_comparable_group(r.get("specimen", ""))
        if spec_grp == "systemic_blood" and r.get("canonical") and r.get("value") is not None and r.get("status") in ("exact", "approx"):
            by_track.setdefault((spec_grp, r["canonical"]), []).append((idx_r, r))

    alerts: list[dict] = []
    for (spec_grp, canon), indexed_pts in sorted(by_track.items()):
        if canon not in ("hb", "k", "cr", "tbil", "plt", "inr", "na") or len(indexed_pts) < 2:
            continue
        timed_pts: list[tuple[float, int, str, dict]] = []
        for idx_r, r in indexed_pts:
            h_val = _parse_row_dt_hours(r.get("date", ""), r.get("sample_time", ""))
            if h_val is not None:
                timed_pts.append((h_val, idx_r, r.get("record", ""), r))
        timed_pts.sort(key=lambda t: (t[0], t[1], t[2]))
        for (h1, _, _, prev), (h2, _, _, curr) in zip(timed_pts, timed_pts[1:]):
            dt_hours = h2 - h1
            if dt_hours < 0.0 or dt_hours > max_hours:
                continue
            if prev.get("harmonized_value") is not None and curr.get("harmonized_value") is not None and prev.get("harmonized_unit") == curr.get("harmonized_unit"):
                v1, v2, eff_u = float(prev["harmonized_value"]), float(curr["harmonized_value"]), curr["harmonized_unit"]
            elif normalize_unit_token(prev.get("primary_unit") or "") == normalize_unit_token(curr.get("primary_unit") or ""):
                v1, v2, eff_u = float(prev["value"]), float(curr["value"]), curr["primary_unit"] or curr["unit"]
            else:
                continue
            abs_d = abs(v2 - v1)
            lo_v, hi_v = min(abs(v1), abs(v2)), max(abs(v1), abs(v2))
            ratio = (hi_v / lo_v) if lo_v > 0 else float("inf")
            rule = ""
            if canon == "hb" and (abs_d >= 25.0 or (v1 > 0 and abs_d / v1 >= 0.25)):
                rule = "DELTA_HB_SHORT_INTERVAL"
            elif canon == "k" and abs_d >= 1.0:
                rule = "DELTA_POTASSIUM_SHORT_INTERVAL"
            elif canon == "cr" and (abs_d >= 53.0 or (ratio >= 1.5 and abs_d >= 26.5)):
                rule = "DELTA_CREATININE_SHORT_INTERVAL"
            elif canon == "tbil" and (abs_d >= 50.0 or (hi_v >= 40.0 and ratio >= 2.0)):
                rule = "DELTA_TBIL_SHORT_INTERVAL"
            elif canon == "plt" and (abs_d >= 80.0 or (v1 > 0 and abs_d / v1 >= 0.50)):
                rule = "DELTA_PLATELET_SHORT_INTERVAL"
            elif canon == "inr" and abs_d >= 0.6:
                rule = "DELTA_INR_SHORT_INTERVAL"
            elif canon == "na" and abs_d >= 10.0:
                rule = "DELTA_SODIUM_SHORT_INTERVAL"
            if not rule:
                continue
            rev_low = (curr.get("review") or "").lower()
            ack = any(tok in rev_low for tok in _DELTA_ACK_TOKENS)
            pct = round((v2 - v1) / v1 * 100.0, 1) if v1 != 0 else None
            p_sp, c_sp = prev.get("specimen") or "血液", curr.get("specimen") or "血液"
            disp_spec = c_sp if p_sp == c_sp else f"{p_sp}->{c_sp}"
            alerts.append({
                "rule": rule,
                "canonical": canon,
                "test": curr["test"],
                "specimen": disp_spec,
                "specimen_group": spec_grp,
                "from_dt": prev["dt_key"],
                "to_dt": curr["dt_key"],
                "interval_hours": round(dt_hours, 2),
                "from_value": round(v1, 4),
                "to_value": round(v2, 4),
                "unit": eff_u,
                "abs_delta": round(abs_d, 4),
                "pct_change": pct,
                "from_record": prev["record"],
                "to_record": curr["record"],
                "acknowledged_in_review": ack,
                "non_diagnostic_notice": "供人工核对原始单据排除录错/标本稀释，或提示主诊医师当面复核临床急变，不代替医疗诊断。",
            })
    return alerts


def _detect_assay_shift(pts: list[dict]) -> tuple[str, bool]:
    highs = [p["ref_bounds"]["high"] for p in pts if p["ref_bounds"]["high"] is not None and p["ref_bounds"]["high"] > 0]
    lows = [p["ref_bounds"]["low"] for p in pts if p["ref_bounds"]["low"] is not None and p["ref_bounds"]["low"] > 0]
    units = {p["unit"] for p in pts if p["unit"] and p["unit"] != "截图单位不清"}
    if len(units) > 1:
        can_harmonize = all(p["harmonized_value"] is not None for p in pts if p["value"] is not None)
        return (f"unit changed across dates: {sorted(units)}" + (" (auto-harmonizable)" if can_harmonize else ""), can_harmonize)
    if len(highs) >= 2 and max(highs) / min(highs) > 1.25:
        return (f"reference upper bound shifted ({min(highs)} vs {max(highs)}); check total vs ionized/method difference", False)
    if len(lows) >= 2 and max(lows) / min(lows) > 1.25:
        return (f"reference lower bound shifted ({min(lows)} vs {max(lows)}); check assay difference", False)
    return ("", True)


def labs_overview(files: dict, commit: str, panel: str = "", query: str = "", date_from: str = "", date_to: str = "", specimen: str = "", abnormal_only: bool = False) -> dict:
    all_rows = load_all_labs(files)
    integrity = check_lab_plausibility_and_duplicates(all_rows)
    filtered = []
    for r in all_rows:
        if panel and r["panel"] != panel:
            continue
        if specimen and r["specimen"] != specimen:
            continue
        if date_from and r["date"] < date_from:
            continue
        if date_to and r["date"] > date_to:
            continue
        if query and not match_test(r["test"], query):
            continue
        filtered.append(r)

    tracks = {}
    order = []
    for r in filtered:
        key = (r["specimen"], r["canonical"] or r["test"])
        if key not in tracks:
            tracks[key] = []
            order.append(key)
        tracks[key].append(r)

    timepoints = sorted({r["dt_key"] for r in filtered}, key=_dt_str_sort_key)
    series_out = []
    latest_abnormals = []
    unverified = []
    assay_shifts = []

    for r in filtered:
        needs_check = ("需核" in r["review"] or "待核" in r["review"] or "不清" in r["unit"] or
                       r["approx"] or (r["flag"] and r["status"] == "non_numeric" and "+" not in r["result_as_recorded"]))
        if needs_check:
            unverified.append(dict(dt=r["dt_key"], test=r["test"], raw=r["result_as_recorded"],
                                   unit=r["unit"], review=r["review"], record=r["record"]))

    for key in order:
        pts = tracks[key]
        ever_abn = any(p["is_abnormal"] for p in pts)
        last = pts[-1]
        if abnormal_only and not ever_abn:
            continue
        shift_msg, allow_harmonized_delta = _detect_assay_shift(pts)
        if shift_msg:
            assay_shifts.append(dict(test=last["test"], specimen=last["specimen"], warning=shift_msg))

        timeline = []
        for p in pts:
            u_tag = f" {p['unit']}" if shift_msg and "unit changed" in shift_msg else ""
            ref_tag = f" [ref {p['ref_range']}]" if p["ref_range"] and shift_msg else ""
            timeline.append(f"{p['dt_key']}: {p['result_as_recorded']}{u_tag}{ref_tag} ({p['record'].split('/')[-1]})")

        num_pts = [p for p in pts if p["value"] is not None and p["status"] in ("exact", "approx")]
        delta_prev = None
        if len(pts) >= 2:
            prev = pts[-2]
            if not shift_msg and last["value"] is not None and prev["value"] is not None and last["status"] in ("exact", "approx") and prev["status"] in ("exact", "approx"):
                diff = round(last["value"] - prev["value"], 3)
                pct = round(diff / prev["value"] * 100.0, 1) if prev["value"] != 0 else None
                days = _days_between(prev["date"], last["date"])
                rate = round(diff / days, 3) if days and days > 0 else None
                delta_prev = dict(from_dt=prev["dt_key"], delta=diff, unit=last["primary_unit"], pct_change=pct, days=days, rate_per_day=rate)
            elif allow_harmonized_delta and last["harmonized_value"] is not None and prev["harmonized_value"] is not None and last["status"] in ("exact", "approx") and prev["status"] in ("exact", "approx"):
                diff = round(last["harmonized_value"] - prev["harmonized_value"], 4)
                pct = round(diff / prev["harmonized_value"] * 100.0, 1) if prev["harmonized_value"] != 0 else None
                days = _days_between(prev["date"], last["date"])
                rate = round(diff / days, 4) if days and days > 0 else None
                delta_prev = dict(from_dt=prev["dt_key"], delta=diff, unit=last["harmonized_unit"], harmonized=True, pct_change=pct, days=days, rate_per_day=rate)

        peak = max(num_pts, key=lambda x: x["harmonized_value"] if x["harmonized_value"] is not None else x["value"]) if len(num_pts) >= 2 and allow_harmonized_delta else None
        nadir = min(num_pts, key=lambda x: x["harmonized_value"] if x["harmonized_value"] is not None else x["value"]) if len(num_pts) >= 2 and allow_harmonized_delta else None
        ref_latest = next((p["ref_range"] for p in reversed(pts) if p["ref_range"]), "")

        item_summary = dict(
            panel=last["panel"],
            specimen=last["specimen"],
            test=last["test"],
            canonical=last["canonical"],
            unit=last["unit"],
            ref_range=ref_latest,
            count=len(pts),
            timeline=timeline,
            latest=dict(
                dt=last["dt_key"],
                raw=last["result_as_recorded"],
                value=last["value"],
                flag=last["flag"] or (last["out_of_range"] or ""),
                x_uln=last["x_uln"] if last["out_of_range"] == "high" else None,
                review=last["review"],
                record=last["record"],
            ),
            delta_prev=delta_prev,
            peak=dict(dt=peak["dt_key"], value=peak["value"], raw=peak["result_as_recorded"]) if peak else None,
            nadir=dict(dt=nadir["dt_key"], value=nadir["value"], raw=nadir["result_as_recorded"]) if nadir else None,
            is_abnormal_latest=last["is_abnormal"],
            ever_abnormal=ever_abn,
            assay_warning=shift_msg or None,
        )
        series_out.append(item_summary)
        if last["is_abnormal"]:
            latest_abnormals.append(dict(
                dt=last["dt_key"],
                specimen=last["specimen"],
                panel=last["panel"],
                test=last["test"],
                raw=last["result_as_recorded"],
                unit=last["unit"],
                ref_range=ref_latest,
                x_uln=last["x_uln"] if last["out_of_range"] == "high" else None,
                delta_prev=delta_prev,
                review=last["review"],
                record=last["record"],
            ))

    return dict(
        commit=commit,
        total_rows=len(filtered),
        total_tracks=len(series_out),
        timepoints=timepoints,
        latest_abnormals=latest_abnormals,
        quality_alerts=dict(
            assay_or_range_shifts=assay_shifts,
            unverified_or_ambiguous=unverified,
            duplicate_timepoint_entries=integrity["duplicate_timepoint_entries"],
            plausibility_outliers=integrity["plausibility_outliers"],
            critical_delta_checks=evaluate_clinical_delta_checks(filtered),
        ),
        series=series_out,
        note="Full-dataset longitudinal flowsheet with cross-unit harmonization. Preserve original units, approx markers and pending-verification flags.",
    )


def _to_umol_bilirubin(r: dict) -> float | None:
    if r["value"] is None or r["status"] not in ("exact", "approx"):
        return None
    return r["harmonized_value"] if r["harmonized_unit"] == "μmol/L" else (r["value"] if "mol" in r["primary_unit"].lower() else None)


def _to_gl_albumin(r: dict) -> float | None:
    if r["value"] is None or r["status"] not in ("exact", "approx"):
        return None
    return r["harmonized_value"] if r["harmonized_unit"] == "g/L" else (r["value"] if r["primary_unit"].lower() in ("g/l", "g／l") else None)


def _to_mgdl_cr(r: dict) -> float | None:
    if r["value"] is None or r["status"] not in ("exact", "approx"):
        return None
    if r["harmonized_unit"] == "μmol/L" and r["harmonized_value"] is not None:
        return r["harmonized_value"] / 88.42
    return r["value"] if "mg/dl" in r["primary_unit"].lower() else None


def _read_optional_csv(files: dict, path: str) -> list[dict]:
    if path not in files:
        return []
    out = []
    for i, r in enumerate(csv.DictReader(io.StringIO(files[path])), 2):
        out.append(dict(r, record=f"{path}#row{i}"))
    return out


def evaluate_drug_lab_safety(meds: list[dict], all_rows: list[dict], calculators: dict) -> list[dict]:
    alerts = []
    latest_lab_date = max((r["date"] for r in all_rows if r["date"]), default="")
    k_rows = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] == "k"]
    co2_rows = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] == "co2" and r["value"] is not None]
    ket_rows = [r for r in all_rows if r["canonical"] == "ket"]
    pivka_rows = [r for r in all_rows if r["canonical"] == "pivka"]
    inr_rows = [r for r in all_rows if r["canonical"] == "inr" and r["value"] is not None]
    plt_rows = [r for r in all_rows if r["canonical"] == "plt" and r["value"] is not None]
    hb_rows = [r for r in all_rows if r["canonical"] == "hb" and r["value"] is not None]
    renal = calculators.get("renal_and_dosing", {})
    egfr = renal.get("ckd_epi_2021_egfr_ml_min_173m2")
    crcl = renal.get("cockcroft_gault_crcl_ml_min")

    for m in meds:
        blob = f"{m.get('drug_name', '')} {m.get('active_ingredients', '')}".lower()
        status = (m.get("status") or "").strip()
        is_active = status not in ("已停用", "历史", "stopped", "historical")
        m_ref = m.get("record", "")

        if is_active and any(k in blob for k in ("达格列净", "恩格列净", "卡格列净", "艾托格列净", "恒格列净", "dapagliflozin", "empagliflozin", "canagliflozin", "sglt2")):
            low_co2 = [r for r in co2_rows if r["value"] < 22.0]
            recent_ket = [r for r in ket_rows if latest_lab_date and (_days_between(r["date"], latest_lab_date) or 999) <= 7]
            ev_refs = [m_ref] + [r["record"] for r in low_co2[-2:]]
            findings = ["Active SGLT2i: major surgery / prolonged fasting / biliary external drainage carries high euglycemic DKA (eDKA) risk; guidelines typically hold 3-4 days pre-op with physician-prescribed insulin transition."]
            if low_co2:
                findings.append(f"Coupled bicarbonate drop detected: {low_co2[-1]['dt_key']} CO2={low_co2[-1]['result_as_recorded']} mmol/L.")
            if not recent_ket:
                findings.append("No blood beta-hydroxybutyrate or urine ketone result within 7 days of latest labs; recommend adding ketone check.")
            alerts.append(dict(rule="SGLT2I_PERIOP_EDKA_SCREEN", severity="high", drug=m.get("drug_name"), status=status, findings=findings, citations=ev_refs))

        if is_active and any(k in blob for k in ("二甲双胍", "metformin")):
            ev_refs = [m_ref] + list(renal.get("sources", []))
            findings = ["Active biguanide (metformin): evaluate hold 48h around iodinated contrast (CTA/cholangiography) and prior to major surgery NPO window."]
            eff_gfr = crcl if crcl is not None else egfr
            if eff_gfr is not None and eff_gfr < 45:
                findings.append(f"Reduced renal clearance ({eff_gfr} mL/min): heightened lactic acidosis risk.")
            elif eff_gfr is not None:
                findings.append(f"Current estimated renal function ({eff_gfr} mL/min) >=45, but acute perioperative hemodynamic/contrast shifts still require hold protocol.")
            alerts.append(dict(rule="BIGUANIDE_CONTRAST_SURGERY_HOLD", severity="high", drug=m.get("drug_name"), status=status, findings=findings, citations=ev_refs))

        if is_active and any(k in blob for k in ("沙坦", "普利", "telmisartan", "valsartan", "losartan", "irbesartan", "olmesartan", "candesartan", "ramipril", "enalapril", "perindopril")):
            ev_refs = [m_ref]
            findings = ["Active long-acting RAAS blocker (ARB/ACEI): continue at home unless instructed, but confirm 24h pre-anesthesia hold/bridge with anesthesiologist to prevent refractory intraoperative hypotension."]
            if k_rows:
                lk = k_rows[-1]
                ev_refs.append(lk["record"])
                if lk["value"] is not None and lk["value"] > 5.0:
                    findings.append(f"Hyperkalemia coupling alert: latest K+ = {lk['result_as_recorded']}.")
                elif lk["flag"] == "↓" or (lk["value"] is not None and lk["value"] < 3.5):
                    findings.append(f"Latest K+ is low ({lk['result_as_recorded']}) despite mild K-sparing ARB; verify biliary/GI loss and original lab slip.")
            alerts.append(dict(rule="RAAS_BLOCKER_ANESTHESIA_ELECTROLYTE", severity="moderate", drug=m.get("drug_name"), status=status, findings=findings, citations=ev_refs))

        if is_active and any(k in blob for k in ("阿司匹林", "氯吡格雷", "波立维", "替格瑞洛", "西洛他唑", "华法林", "利伐沙班", "阿哌沙班", "艾多沙班", "达比加群", "肝素", "依诺肝素", "aspirin", "clopidogrel", "ticagrelor", "warfarin", "rivaroxaban", "apixaban")):
            ev_refs = [m_ref] + ([plt_rows[-1]["record"]] if plt_rows else []) + ([inr_rows[-1]["record"]] if inr_rows else []) + ([hb_rows[-1]["record"]] if hb_rows else [])
            findings = ["Active antithrombotic/anticoagulant: confirm pre-procedure/pre-pancreatectomy washout and bridging timeline with surgeon."]
            alerts.append(dict(rule="ANTITHROMBOTIC_BLEEDING_WASHOUT", severity="high", drug=m.get("drug_name"), status=status, findings=findings, citations=ev_refs))

        if any(k in blob for k in ("甘草酸", "呋塞米", "速尿", "托拉塞米", "氢氯噻嗪", "吲达帕胺", "glycyrrhizin", "furosemide", "torasemide", "hydrochlorothiazide")):
            low_k = [r for r in k_rows if r["flag"] == "↓" or (r["value"] is not None and r["value"] < 3.5)]
            if low_k:
                alerts.append(dict(
                    rule="POTASSIUM_DEPLETING_DRUG_COUPLING",
                    severity="moderate" if is_active else "info",
                    drug=m.get("drug_name"),
                    status=status,
                    findings=[f"K+-depleting / mineralocorticoid-like agent ({status}) with documented hypokalemia ({low_k[-1]['dt_key']}: {low_k[-1]['result_as_recorded']})."],
                    citations=[m_ref, low_k[-1]["record"]],
                ))

        if any(k in blob for k in ("维生素 k", "维生素k", "vitamin k", "phytonadione")) and (pivka_rows or inr_rows):
            ev_refs = [m_ref] + ([pivka_rows[-1]["record"]] if pivka_rows else []) + ([inr_rows[-1]["record"]] if inr_rows else [])
            alerts.append(dict(
                rule="EXOGENOUS_VITAMIN_K_CONFOUNDER",
                severity="info",
                drug=m.get("drug_name"),
                status=status,
                findings=["Documented exogenous Vitamin K exposure can suppress PIVKA-II (DCP) and normalize PT/INR independent of tumor biology."],
                citations=ev_refs,
            ))

    return alerts


def compute_event_anchored_dynamics(all_rows: list[dict], events: list[dict], intervention_date: str = "") -> dict | None:
    anchor_date = intervention_date.strip()
    anchor_title = "Specified milestone"
    anchor_ref = None
    blood = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] and r["value"] is not None and r["status"] in ("exact", "approx")]
    lab_dates = sorted({r["date"] for r in blood if r["date"]})
    if not anchor_date and events and len(lab_dates) >= 2:
        min_d, max_d = lab_dates[0], lab_dates[-1]
        valid_evs = [e for e in events if "计划" not in (e.get("event_type", "") + e.get("time", "")) and min_d <= (e.get("date") or "").strip() < max_d]
        proc_evs = [e for e in valid_evs if any(k in (e.get("event_type") or "").lower() for k in ("手术", "介入", "引流", "化疗", "放疗", "治疗", "procedure", "surgery", "intervention", "therapy"))]
        chosen = proc_evs[-1] if proc_evs else (valid_evs[-1] if valid_evs else None)
        if chosen:
            anchor_date = (chosen.get("date") or "").strip()
            anchor_title = (chosen.get("title") or chosen.get("event_type") or "Clinical milestone").strip()
            anchor_ref = chosen.get("record")
    if not anchor_date:
        return None

    lower_is_better = {"tbil", "dbil", "ibil", "alt", "ast", "alp", "ggt", "tba", "cg", "cr", "bun", "glu", "wbc", "neut", "crp", "pct", "il6", "ddimer", "fdp", "ca199", "cea", "afp", "pivka", "lac"}
    higher_is_reserve = {"alb", "tp", "pa", "hb", "rbc", "hct", "lymph"}

    by_canon: dict[str, list[dict]] = {}
    for r in blood:
        by_canon.setdefault(r["canonical"], []).append(r)

    improving = []
    diverging_or_watch = []
    neutral = []

    for canon, pts in by_canon.items():
        shift_msg, allow_h = _detect_assay_shift(pts)
        if shift_msg and not allow_h:
            continue
        pre_pts = [p for p in pts if p["date"] <= anchor_date]
        post_pts = [p for p in pts if p["date"] > anchor_date]
        if not pre_pts or not post_pts:
            continue
        pre, post = pre_pts[-1], post_pts[-1]
        use_h = bool(shift_msg and allow_h and pre["harmonized_value"] is not None and post["harmonized_value"] is not None)
        v_pre = pre["harmonized_value"] if use_h else pre["value"]
        v_post = post["harmonized_value"] if use_h else post["value"]
        u_used = pre["harmonized_unit"] if use_h else pre["primary_unit"]
        diff = round(v_post - v_pre, 3)
        pct = round(diff / v_pre * 100.0, 1) if v_pre != 0 else None
        days = _days_between(pre["date"], post["date"])
        rate = round(diff / days, 3) if days and days > 0 else None
        entry = dict(
            test=post["test"],
            canonical=canon,
            unit=u_used,
            pre=dict(dt=pre["dt_key"], raw=pre["result_as_recorded"], value=round(v_pre, 3), record=pre["record"]),
            post=dict(dt=post["dt_key"], raw=post["result_as_recorded"], value=round(v_post, 3), is_abnormal=post["is_abnormal"], record=post["record"]),
            delta=diff,
            pct_change=pct,
            rate_per_day=rate,
        )
        if canon in lower_is_better:
            if diff < 0 and (pre["is_abnormal"] or post["is_abnormal"]):
                improving.append(entry)
            elif diff > 0 and post["is_abnormal"]:
                diverging_or_watch.append(entry)
            else:
                neutral.append(entry)
        elif canon in higher_is_reserve:
            if diff < 0 and (post["is_abnormal"] or (pct is not None and pct <= -10.0)):
                diverging_or_watch.append(entry)
            elif diff > 0 and pre["is_abnormal"]:
                improving.append(entry)
            else:
                neutral.append(entry)
        else:
            if post["is_abnormal"] and not pre["is_abnormal"]:
                diverging_or_watch.append(entry)
            else:
                neutral.append(entry)

    return dict(
        anchor_date=anchor_date,
        anchor_title=anchor_title,
        anchor_record=anchor_ref,
        improving_count=len(improving),
        diverging_or_watch_count=len(diverging_or_watch),
        improving_metrics=improving,
        diverging_or_watch_metrics=diverging_or_watch,
        other_shifted_metrics=neutral,
    )


_DRAIN_KEYWORDS = ("引流", "ptcd", "enbd", "文氏孔", "winslow", "胰周", "胰肠", "胆肠", "腹腔管", "盆腔管", "胃管", "胃肠减压", "t管", "鼻胆管", "空肠造瘘", "drain", "ng tube")
_DRAIN_SEGMENT_SUFFIX_RE = re.compile(r"(?:\s*[-·]?\s*(?:早段|中段|晚段|夜班|白班|首日累计|当日累计|24h累计|24h总量|日总量|记录\d*|分段\d*))+$")
_DRAIN_VOL_RE = re.compile(r"^\s*(?:≈|~)?\s*(\d+(?:\.\d+)?)")
_HEMORRHAGIC_POS_RE = re.compile(r"(鲜血|暗红|血性|血凝块|洗肉水|咖啡样|呕血|黑便|柏油|bright\s*red|bloody|clot|sentinel|melena|hematemesis)", re.IGNORECASE)
_HEMORRHAGIC_NEG_RE = re.compile(r"(无(?:明显)?(?:鲜血|暗红|血性|血凝块|呕血|黑便)|未见(?:明显)?(?:血性|鲜血|黑便)|出血(?:量)?\s*0(?:\.0+)?\s*m?l)", re.IGNORECASE)


def _canonical_tube_name(category: str, item: str) -> str:
    raw = (item or category or "未命名引流管").strip()
    cleaned = _DRAIN_SEGMENT_SUFFIX_RE.sub("", raw).strip()
    return cleaned or raw


def _classify_tube_role(name: str, category: str) -> str:
    blob = f"{category} {name}".lower()
    if any(k in blob for k in ("ptcd", "enbd", "鼻胆", "t管", "胆道外引流", "经皮肝穿刺胆管")):
        return "intraluminal_biliary"
    if any(k in blob for k in ("胃管", "胃肠减压", "ng")):
        return "gastric_decompression"
    return "peritoneal_anastomotic"


def _parse_drain_entry(raw: str, unit: str) -> tuple[float | None, str]:
    s = (raw or "").strip()
    vol = None
    u_low = (unit or "").strip().lower()
    m = _DRAIN_VOL_RE.match(s)
    if m and (u_low in ("ml", "毫升", "") or "ml" in s.lower()):
        vol = float(m.group(1))
    char_notes = re.sub(r"^\s*(?:≈|~)?\s*\d+(?:\.\d+)?\s*(?:ml|mL|毫升)?\s*", "", s).strip(" ()（）,;，；")
    return vol, char_notes


def evaluate_postop_drain_surveillance(
    vitals: list[dict],
    all_rows: list[dict],
    events: list[dict],
    intervention_date: str = "",
) -> dict:
    resection_ev = None
    drainage_ev = None
    for ev in events:
        dt = (ev.get("date") or "").strip()
        tm = (ev.get("time") or "").strip()
        ev_type = (ev.get("event_type") or "").strip()
        rev = (ev.get("review") or "").strip()
        if (not dt or "计划" in tm or "计划" in ev_type or "计划" in (ev.get("title") or "")
                or "待入院" in rev or any(k in ev_type for k in ("出院", "门诊", "随诊", "复诊"))):
            continue
        blob = f"{ev.get('event_type', '')} {ev.get('title', '')} {ev.get('details', '')}".lower()
        if any(k in blob for k in ("whipple", "胰十二指肠", "切除", "根治术", "胰肠吻合", "胆肠吻合", "pancreatectomy", "hepatectomy")):
            resection_ev = ev
        elif any(k in blob for k in ("ptcd", "ercp", "enbd", "引流", "置管")):
            drainage_ev = ev

    if intervention_date:
        anchor_date, anchor_type, anchor_title = intervention_date[:10], "explicit_date", "Explicit intervention_date"
    elif resection_ev:
        anchor_date, anchor_type, anchor_title = resection_ev["date"][:10], "surgical_resection", resection_ev.get("title", "")
    elif drainage_ev:
        anchor_date, anchor_type, anchor_title = drainage_ev["date"][:10], "biliary_drainage", drainage_ev.get("title", "")
    else:
        anchor_date, anchor_type, anchor_title = "", "none", ""

    def pod_for(d_str: str) -> int | None:
        if not anchor_date or not d_str:
            return None
        diff = _days_between(anchor_date, d_str[:10])
        return int(round(diff)) if diff is not None else None

    channels: dict[str, dict] = {}
    alerts: list[dict] = []

    for v in vitals:
        cat = (v.get("category") or "").strip()
        itm = (v.get("item") or "").strip()
        raw_v = (v.get("value_as_recorded") or "").strip()
        mode = (v.get("recording_mode") or "").strip()
        rev = (v.get("review") or "").strip()
        blob = f"{cat} {itm}".lower()
        if not any(k in blob for k in _DRAIN_KEYWORDS):
            continue
        ch_name = _canonical_tube_name(cat, itm)
        role = _classify_tube_role(ch_name, cat)
        ch = channels.setdefault(ch_name, dict(tube=ch_name, role=role, by_date={}, entries=[]))
        vol_ml, char_note = _parse_drain_entry(raw_v, v.get("unit", ""))
        is_cum = ("累计" in mode or "cum" in mode.lower())
        d_key = (v.get("date") or "").strip()
        pod = pod_for(d_key)
        entry = dict(
            date=d_key,
            time=(v.get("time") or "").strip(),
            pod=pod,
            item=itm,
            value_as_recorded=raw_v,
            volume_ml=vol_ml,
            character=char_note,
            recording_mode=mode,
            is_cumulative=is_cum,
            record=v.get("record", ""),
        )
        ch["entries"].append(entry)
        if d_key:
            day_bucket = ch["by_date"].setdefault(d_key, {"cum": [], "inc": [], "chars": [], "refs": []})
            if vol_ml is not None:
                (day_bucket["cum"] if is_cum else day_bucket["inc"]).append(vol_ml)
            if char_note:
                day_bucket["chars"].append(char_note)
            if v.get("record"):
                day_bucket["refs"].append(v["record"])

        text_check = f"{itm} {raw_v} {char_note} {rev}"
        if _HEMORRHAGIC_POS_RE.search(text_check) and not _HEMORRHAGIC_NEG_RE.search(text_check):
            is_late = (pod is None or pod >= 2)
            alerts.append(dict(
                rule="ISGPS_LATE_PPH_SENTINEL_BLEED_ALERT" if is_late else "ISGPS_EARLY_PPH_HEMOSTASIS_CHECK",
                severity="critical" if is_late else "high",
                tube=ch_name,
                date=d_key,
                pod=pod,
                finding=(
                    f"Hemorrhagic output noted in {ch_name} ({raw_v}). On POD >=2 after pancreatectomy/biliary surgery, even transient blood ('sentinel bleed') may herald GDA/hepatic/SMA pseudoaneurysm rupture; notify surgical team urgently and evaluate multiphasic CTA / angiography readiness."
                    if is_late else
                    f"Early hemorrhagic output noted in {ch_name} ({raw_v}, POD {pod}); verify anastomotic/surgical bed hemostasis, Hb trend and coagulation."
                ),
                citations=[v.get("record", "")],
            ))
        if role == "peritoneal_anastomotic" and re.search(r"(胆汁样|墨绿|深黄绿|金黄胆汁)", text_check):
            alerts.append(dict(
                rule="ISGLS_BILE_LEAK_CHARACTER_ALERT",
                severity="high",
                tube=ch_name,
                date=d_key,
                pod=pod,
                finding=f"Bile-stained character reported in peritoneal surgical drain {ch_name} ({raw_v}); check drain-to-serum bilirubin ratio (>3x confirms ISGLS bile leak).",
                citations=[v.get("record", "")],
            ))
        if re.search(r"(乳白|乳糜|牛奶样|chylous|milky)", text_check, re.IGNORECASE):
            alerts.append(dict(
                rule="ISGPS_CHYLE_LEAK_CHARACTER_ALERT",
                severity="moderate",
                tube=ch_name,
                date=d_key,
                pod=pod,
                finding=f"Milky/chylous appearance in {ch_name} ({raw_v}); check drain triglycerides (>=1.2 mmol/L / 110 mg/dL confirms ISGPS chyle leak) and dietary MCT adjustment.",
                citations=[v.get("record", "")],
            ))

    channel_summaries = []
    for ch_name, ch in sorted(channels.items()):
        daily_traj = []
        prev_ml = None
        prev_dt = ""
        for dt in sorted(ch["by_date"]):
            b = ch["by_date"][dt]
            if b["inc"]:
                eff_ml = round(sum(b["inc"]), 1)
                agg = "sum_incremental"
            elif b["cum"]:
                eff_ml = round(max(b["cum"]), 1)
                agg = "max_cumulative_no_sum"
            else:
                eff_ml = None
                agg = "qualitative_only"
            pod = pod_for(dt)
            delta_ml = round(eff_ml - prev_ml, 1) if (eff_ml is not None and prev_ml is not None) else None
            daily_traj.append(dict(
                date=dt,
                pod=pod,
                effective_24h_or_peak_cum_ml=eff_ml,
                aggregation=agg,
                characters=b["chars"],
                delta_vs_prev_day_ml=delta_ml,
                sources=b["refs"],
            ))
            if eff_ml is not None:
                if prev_ml is not None and prev_ml >= 150.0 and eff_ml < 40.0 and (_days_between(prev_dt, dt) or 99) <= 2:
                    joined_chars = " ".join(b["chars"])
                    if not any(k in joined_chars for k in ("夹管", "拔管", "关闭")):
                        alerts.append(dict(
                            rule="DRAIN_ABRUPT_DROP_OCCLUSION_CHECK",
                            severity="moderate",
                            tube=ch_name,
                            date=dt,
                            pod=pod,
                            finding=f"Abrupt >=70% output drop in {ch_name} ({prev_ml} mL on {prev_dt} -> {eff_ml} mL on {dt}) without documented clamping; rule out catheter kinking/fibrin plug vs undrained perianastomotic collection.",
                            citations=b["refs"],
                        ))
                if eff_ml >= 1000.0:
                    alerts.append(dict(
                        rule="HIGH_OUTPUT_DRAIN_ELECTROLYTE_LOSS",
                        severity="moderate",
                        tube=ch_name,
                        date=dt,
                        pod=pod,
                        finding=f"High-volume external drainage in {ch_name} ({eff_ml} mL on {dt}); monitor K+, Na+, HCO3-/CO2 depletion, hydration, and evaluate filtered bile refeeding if biliary.",
                        citations=b["refs"],
                    ))
                prev_ml = eff_ml
                prev_dt = dt
        channel_summaries.append(dict(
            tube=ch_name,
            role=ch["role"],
            days_recorded=len(daily_traj),
            daily_trajectory=daily_traj,
            latest=daily_traj[-1] if daily_traj else None,
        ))

    blood_amy = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] == "amy" and r["value"] is not None]
    serum_amy_uln = next((r["ref_bounds"]["high"] for r in reversed(blood_amy) if r["ref_bounds"].get("high")), None)
    latest_serum_amy = blood_amy[-1] if blood_amy else None

    drain_amy_rows = [r for r in all_rows if ("引流" in r["specimen"] or r["canonical"] == "drain_amy") and ("淀粉酶" in r["test"] or r["canonical"] in ("amy", "drain_amy")) and r["value"] is not None]
    popf_evals = []
    for da in drain_amy_rows:
        pod = pod_for(da["date"])
        ratio_serum = round(da["value"] / latest_serum_amy["value"], 2) if latest_serum_amy and latest_serum_amy["value"] else None
        uln_basis = serum_amy_uln or (latest_serum_amy["value"] if latest_serum_amy else None)
        ratio_uln = round(da["value"] / uln_basis, 2) if uln_basis else None
        exceeds = bool(ratio_uln is not None and ratio_uln > 3.0) or bool(ratio_serum is not None and ratio_serum > 3.0)
        ev_item = dict(
            date=da["dt_key"],
            pod=pod,
            specimen=da["specimen"],
            test=da["test"],
            drain_amylase_U_L=da["value"],
            serum_uln_U_L=serum_amy_uln,
            ratio_to_serum_uln=ratio_uln,
            ratio_to_latest_serum=ratio_serum,
            exceeds_isgps_3x=exceeds,
            record=da["record"],
        )
        popf_evals.append(ev_item)
        if exceeds and (pod is None or pod >= 3 or anchor_type != "surgical_resection"):
            alerts.append(dict(
                rule="ISGPS_POPF_SCREEN",
                severity="high" if (pod is None or pod >= 3) else "moderate",
                tube=da["specimen"],
                date=da["date"],
                pod=pod,
                finding=f"Drain amylase {da['result_as_recorded']} {da['unit']} in {da['specimen']} exceeds 3x serum reference ({ratio_uln or ratio_serum}x). Per ISGPS 2016 (POD >=3), classify Biochemical Leak vs Clinically Relevant POPF (Grade B/C if drain >21d, infection/antibiotics, percutaneous/angiographic intervention, or organ failure).",
                citations=[da["record"]] + ([latest_serum_amy["record"]] if latest_serum_amy else []),
            ))

    blood_tbil = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] == "tbil" and _to_umol_bilirubin(r) is not None]
    drain_bil_rows = [r for r in all_rows if ("引流" in r["specimen"] or r["canonical"] == "drain_tbil") and r["canonical"] in ("tbil", "dbil", "drain_tbil") and r["value"] is not None]
    for db_r in drain_bil_rows:
        if any(k in db_r["specimen"].lower() for k in ("ptcd", "t管", "鼻胆", "enbd")):
            continue
        pod = pod_for(db_r["date"])
        sb = blood_tbil[-1] if blood_tbil else None
        sb_val = _to_umol_bilirubin(sb) if sb else None
        db_val = _to_umol_bilirubin(db_r) or db_r["value"]
        if sb_val and sb_val > 0 and db_val / sb_val > 3.0:
            alerts.append(dict(
                rule="ISGLS_BILE_LEAK_SCREEN",
                severity="high",
                tube=db_r["specimen"],
                date=db_r["date"],
                pod=pod,
                finding=f"Drain bilirubin ({db_r['result_as_recorded']} {db_r['unit']}) is {round(db_val / sb_val, 2)}x serum bilirubin ({sb['result_as_recorded']}), meeting ISGLS >3x bile leak biochemical criterion.",
                citations=[db_r["record"], sb["record"]],
            ))

    drain_tg_rows = [r for r in all_rows if ("引流" in r["specimen"] or r["canonical"] == "drain_tg") and r["canonical"] in ("tg", "drain_tg") and r["value"] is not None]
    for dtg in drain_tg_rows:
        u_low = dtg["primary_unit"].lower()
        tg_mmol = dtg["value"] / 88.57 if "mg/dl" in u_low else dtg["value"]
        if tg_mmol >= 1.2:
            alerts.append(dict(
                rule="ISGPS_CHYLE_LEAK_SCREEN",
                severity="moderate",
                tube=dtg["specimen"],
                date=dtg["date"],
                pod=pod_for(dtg["date"]),
                finding=f"Drain triglycerides {dtg['result_as_recorded']} {dtg['unit']} (>=1.2 mmol/L / 110 mg/dL) meets ISGPS 2017 chyle leak criterion.",
                citations=[dtg["record"]],
            ))

    hb_rows = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"]) and r["canonical"] == "hb" and r["value"] is not None and r["status"] in ("exact", "approx")]
    if len(hb_rows) >= 2:
        prev_hb, last_hb = hb_rows[-2], hb_rows[-1]
        d_hb = round(last_hb["value"] - prev_hb["value"], 1)
        span_d = _days_between(prev_hb["date"], last_hb["date"])
        if (d_hb <= -20.0 and (span_d is None or span_d <= 7.0)) or last_hb["value"] < 80.0:
            alerts.append(dict(
                rule="ACUTE_HEMOGLOBIN_DROP_PPH_SCREEN",
                severity="high",
                tube="systemic_blood",
                date=last_hb["date"],
                pod=pod_for(last_hb["date"]),
                finding=f"Significant hemoglobin drop or severe anemia ({prev_hb['dt_key']} {prev_hb['result_as_recorded']} -> {last_hb['dt_key']} {last_hb['result_as_recorded']} g/L, Δ={d_hb} g/L); correlate immediately with abdominal/NG drains, stool occult blood and hemodynamics.",
                citations=[prev_hb["record"], last_hb["record"]],
            ))

    return dict(
        anchor_date=anchor_date or None,
        anchor_type=anchor_type,
        anchor_title=anchor_title or None,
        drain_channels_count=len(channel_summaries),
        drain_channels=channel_summaries,
        drain_amylase_evaluations=popf_evals,
        surveillance_alerts_count=len(alerts),
        surveillance_alerts=alerts,
    )


def clinical_overview(files: dict, commit: str, age: float | None = None, sex: str = "", weight_kg: float | None = None, height_cm: float | None = None, as_of: str = "", intervention_date: str = "") -> dict:
    ov = labs_overview(files, commit, date_to=as_of)
    all_rows = [r for r in load_all_labs(files) if not as_of or r["date"] <= as_of]
    blood_rows = [r for r in all_rows if is_systemic_blood_specimen(r["specimen"])]

    by_date_canon: dict[str, dict[str, dict]] = {}
    latest_by_canon: dict[str, dict] = {}
    for r in blood_rows:
        if r["canonical"] and r["value"] is not None and r["status"] in ("exact", "approx"):
            by_date_canon.setdefault(r["date"], {})[r["canonical"]] = r
            latest_by_canon[r["canonical"]] = r

    vitals = _read_optional_csv(files, "records/vitals_io.csv")
    events = _read_optional_csv(files, "records/events.csv")
    if as_of:
        vitals = [v for v in vitals if (v.get("date") or "") <= as_of]
        events = [e for e in events if (e.get("date") or "") <= as_of]
    if weight_kg is None:
        for v in reversed(vitals):
            if (v.get("item") or "").strip() in ("体重", "Weight") and (v.get("unit") or "").lower() == "kg":
                pv = parse_lab_value(v.get("value_as_recorded", ""))
                if pv["value"]:
                    weight_kg = pv["value"]
                    break
    if height_cm is None:
        for v in reversed(vitals):
            if (v.get("item") or "").strip() in ("身高", "Height") and (v.get("unit") or "").lower() == "cm":
                pv = parse_lab_value(v.get("value_as_recorded", ""))
                if pv["value"]:
                    height_cm = pv["value"]
                    break
    if age is None:
        for v in reversed(vitals):
            if (v.get("item") or "").strip() in ("年龄", "Age"):
                pv = parse_lab_value(v.get("value_as_recorded", ""))
                if pv["value"] and pv["value"] > 0:
                    age = pv["value"]
                    break
    if not sex.strip():
        for v in reversed(vitals):
            if (v.get("item") or "").strip() in ("性别", "Sex", "Gender"):
                sv = (v.get("value_as_recorded") or "").strip().upper()
                if sv in ("女", "F", "FEMALE"):
                    sex = "F"
                    break
                if sv in ("男", "M", "MALE"):
                    sex = "M"
                    break

    calculators = {}
    missing_inputs = []

    albi_list = []
    for dt in sorted(by_date_canon):
        day = by_date_canon[dt]
        if "tbil" in day and "alb" in day:
            tbil_u = _to_umol_bilirubin(day["tbil"])
            alb_g = _to_gl_albumin(day["alb"])
            if tbil_u and tbil_u > 0 and alb_g:
                score = round(math.log10(tbil_u) * 0.66 + alb_g * (-0.085), 3)
                grade = "Grade 1" if score <= -2.60 else ("Grade 2" if score <= -1.39 else "Grade 3")
                db_ratio = None
                if "dbil" in day and _to_umol_bilirubin(day["dbil"]) is not None:
                    db_ratio = round(_to_umol_bilirubin(day["dbil"]) / tbil_u, 3)
                albi_list.append(dict(
                    date=dt,
                    albi_score=score,
                    albi_grade=grade,
                    tbil_umol_L=round(tbil_u, 2),
                    alb_g_L=round(alb_g, 2),
                    dbil_to_tbil_ratio=db_ratio,
                    approx=(day["tbil"]["approx"] or day["alb"]["approx"]),
                    sources=[day["tbil"]["record"], day["alb"]["record"]],
                ))
    if albi_list:
        calculators["albi_liver_reserve"] = dict(
            formula="0.66 * log10(TBIL_umol/L) - 0.085 * Alb_g/L (<= -2.60 G1, <= -1.39 G2, > -1.39 G3)",
            trajectory=albi_list,
            latest=albi_list[-1],
        )

    meld_list = []
    for dt in sorted(by_date_canon):
        day = by_date_canon[dt]
        if all(k in day for k in ("tbil", "cr", "inr")):
            tb_mg = (_to_umol_bilirubin(day["tbil"]) or 0) / 17.104
            cr_mg = _to_mgdl_cr(day["cr"])
            inr_v = day["inr"]["value"]
            if tb_mg > 0 and cr_mg and inr_v and inr_v > 0:
                b_clamp = max(tb_mg, 1.0)
                c_clamp = min(max(cr_mg, 1.0), 4.0)
                i_clamp = max(inr_v, 1.0)
                meld = 3.78 * math.log(b_clamp) + 11.2 * math.log(i_clamp) + 9.57 * math.log(c_clamp) + 6.43
                meld_na = None
                srcs = [day["tbil"]["record"], day["cr"]["record"], day["inr"]["record"]]
                if "na" in day and "mol" in day["na"]["primary_unit"].lower():
                    na_clamp = min(max(day["na"]["value"], 125.0), 137.0)
                    if meld > 11:
                        meld_na = round(meld + 1.32 * (137.0 - na_clamp) - 0.033 * meld * (137.0 - na_clamp), 1)
                    else:
                        meld_na = round(meld, 1)
                    srcs.append(day["na"]["record"])
                meld_list.append(dict(date=dt, meld=round(meld, 1), meld_na=meld_na,
                                      approx=any(day[k]["approx"] for k in ("tbil", "cr", "inr")), sources=srcs))
    if meld_list:
        calculators["meld_liver_severity"] = dict(formula="UNOS MELD / MELD-Na", trajectory=meld_list, latest=meld_list[-1])

    sex_norm = sex.strip().upper()[:1]
    if "cr" in latest_by_canon:
        cr_row = latest_by_canon["cr"]
        cr_mg = _to_mgdl_cr(cr_row)
        renal = {"cr_date": cr_row["date"], "cr_raw": cr_row["result_as_recorded"], "cr_mg_dL": round(cr_mg, 3) if cr_mg else None, "sources": [cr_row["record"]]}
        if cr_mg and age is not None and age > 0 and sex_norm in ("F", "M"):
            kappa = 0.7 if sex_norm == "F" else 0.9
            alpha = -0.241 if sex_norm == "F" else -0.302
            fem_mult = 1.012 if sex_norm == "F" else 1.0
            ratio = cr_mg / kappa
            egfr_2021 = 142.0 * (min(ratio, 1.0) ** alpha) * (max(ratio, 1.0) ** -1.200) * (0.9938 ** age) * fem_mult
            renal["ckd_epi_2021_egfr_ml_min_173m2"] = round(egfr_2021, 1)
            if weight_kg and weight_kg > 0:
                cg = ((140.0 - age) * weight_kg) / (72.0 * cr_mg) * (0.85 if sex_norm == "F" else 1.0)
                renal["cockcroft_gault_crcl_ml_min"] = round(cg, 1)
            else:
                missing_inputs.append("weight_kg (needed for Cockcroft-Gault drug-dosing CrCl)")
        else:
            missing_inputs.append("age and sex='F'|'M' (needed for CKD-EPI 2021 eGFR and Cockcroft-Gault CrCl)")
        if "bun" in by_date_canon.get(cr_row["date"], {}):
            bun_r = by_date_canon[cr_row["date"]]["bun"]
            if "mol" in bun_r["primary_unit"].lower() and cr_mg and cr_mg > 0:
                cr_umol = cr_mg * 88.42
                renal["urea_to_cr_umol_ratio"] = round(bun_r["value"] * 1000.0 / cr_umol, 1)
                renal["bun_to_cr_mg_dl_equiv_ratio"] = round((bun_r["value"] * 2.801) / cr_mg, 1)
                renal["sources"].append(bun_r["record"])
        calculators["renal_and_dosing"] = renal

    if age is not None and age > 0:
        for dt in reversed(sorted(by_date_canon)):
            day = by_date_canon[dt]
            if all(k in day for k in ("ast", "alt", "plt")) and day["alt"]["value"] > 0 and day["plt"]["value"] > 0:
                fib4 = (age * day["ast"]["value"]) / (day["plt"]["value"] * math.sqrt(day["alt"]["value"]))
                calculators["fib4_index"] = dict(
                    date=dt, fib4=round(fib4, 2),
                    formula="Age * AST / (PLT_10^9/L * sqrt(ALT))",
                    sources=[day["ast"]["record"], day["alt"]["record"], day["plt"]["record"]],
                )
                break
    else:
        missing_inputs.append("age (needed for FIB-4 liver fibrosis index)")

    ag_list = []
    for dt in sorted(by_date_canon):
        day = by_date_canon[dt]
        if all(k in day for k in ("na", "cl", "co2")):
            ag = round(day["na"]["value"] - (day["cl"]["value"] + day["co2"]["value"]), 2)
            ag_corr = None
            srcs = [day["na"]["record"], day["cl"]["record"], day["co2"]["record"]]
            if "alb" in day and _to_gl_albumin(day["alb"]):
                ag_corr = round(ag + 0.25 * (40.0 - _to_gl_albumin(day["alb"])), 2)
                srcs.append(day["alb"]["record"])
            alert = "low_bicarbonate_or_elevated_ag_check_ketoacidosis_or_biliary_alkali_loss" if (day["co2"]["value"] < 22.0 or (ag_corr or ag) > 16.0) else None
            ag_list.append(dict(date=dt, anion_gap_mmol_L=ag, albumin_corrected_ag_mmol_L=ag_corr,
                                co2_mmol_L=day["co2"]["value"], alert=alert, sources=srcs))
    if ag_list:
        calculators["acid_base_anion_gap"] = dict(
            formula="AG = Na - (Cl + CO2); Corrected AG = AG + 0.25*(40 - Alb_g/L)",
            trajectory=ag_list, latest=ag_list[-1],
        )

    electrolyte_corr = {}
    for dt in reversed(sorted(by_date_canon)):
        day = by_date_canon[dt]
        if "ca" in day and "alb" in day and "mol" in day["ca"]["primary_unit"].lower():
            ca_r = day["ca"]
            hi_ref = ca_r["ref_bounds"].get("high")
            is_ionized = (hi_ref is not None and hi_ref < 1.6) or (hi_ref is None and ca_r["value"] < 1.65)
            if is_ionized:
                electrolyte_corr["calcium_note"] = f"{dt} Ca={ca_r['result_as_recorded']} appears to be ionized calcium (ref {ca_r['ref_range'] or '<1.6'}); Payne albumin correction skipped."
            else:
                alb_g = _to_gl_albumin(day["alb"])
                if alb_g:
                    electrolyte_corr["albumin_corrected_total_ca_mmol_L"] = dict(
                        date=dt, raw_ca=ca_r["value"], alb_g_L=alb_g,
                        corrected_ca=round(ca_r["value"] + 0.02 * (40.0 - alb_g), 2),
                        formula="Ca_mmol/L + 0.02 * (40 - Alb_g/L)",
                        sources=[ca_r["record"], day["alb"]["record"]],
                    )
                    break
    for dt in reversed(sorted(by_date_canon)):
        day = by_date_canon[dt]
        if "na" in day and "glu" in day and "mol" in day["glu"]["primary_unit"].lower():
            glu_mg = day["glu"]["value"] * 18.016
            corr_na = round(day["na"]["value"] + 1.6 * ((glu_mg - 100.0) / 100.0), 1) if glu_mg > 100.0 else day["na"]["value"]
            electrolyte_corr["glucose_corrected_na_mmol_L"] = dict(
                date=dt, raw_na=day["na"]["value"], glu_mmol_L=day["glu"]["value"],
                corrected_na=corr_na, sources=[day["na"]["record"], day["glu"]["record"]],
            )
            break
    if electrolyte_corr:
        calculators["electrolyte_corrections"] = electrolyte_corr

    nutr_list = []
    for dt in sorted(by_date_canon):
        day = by_date_canon[dt]
        entry = {"date": dt, "sources": []}
        if "alb" in day and "lymph" in day and "10" in day["lymph"]["primary_unit"]:
            alb_g = _to_gl_albumin(day["alb"])
            if alb_g:
                pni = round(alb_g + 5.0 * day["lymph"]["value"], 2)
                entry["pni_onodera"] = pni
                entry["pni_risk"] = "severe (<40)" if pni < 40 else ("moderate (40-45)" if pni < 45 else "adequate (>=45)")
                entry["sources"].extend([day["alb"]["record"], day["lymph"]["record"]])
        if "neut" in day and "lymph" in day and day["lymph"]["value"] > 0 and "10" in day["neut"]["primary_unit"]:
            entry["nlr"] = round(day["neut"]["value"] / day["lymph"]["value"], 2)
            entry["sources"].append(day["neut"]["record"])
        if "plt" in day and "lymph" in day and day["lymph"]["value"] > 0:
            entry["plr"] = round(day["plt"]["value"] / day["lymph"]["value"], 1)
            entry["sources"].append(day["plt"]["record"])
        if len(entry) > 2:
            entry["sources"] = sorted(set(entry["sources"]))
            nutr_list.append(entry)
    if nutr_list:
        calculators["nutrition_and_inflammation"] = dict(
            formula="PNI = Alb_g/L + 5 * Lymph_10^9/L; NLR = Neut/Lymph; PLR = PLT/Lymph",
            trajectory=nutr_list, latest=nutr_list[-1],
        )

    if weight_kg and height_cm and weight_kg > 0 and height_cm > 0:
        h_m = height_cm / 100.0
        calculators["anthropometrics"] = dict(
            weight_kg=weight_kg,
            height_cm=height_cm,
            bmi_kg_m2=round(weight_kg / (h_m * h_m), 2),
            bsa_mosteller_m2=round(math.sqrt(height_cm * weight_kg / 3600.0), 3),
        )
    else:
        missing_anthro = []
        if not height_cm:
            missing_anthro.append("height_cm")
        if not weight_kg:
            missing_anthro.append("weight_kg")
        if missing_anthro:
            missing_inputs.append(f"{' and '.join(missing_anthro)} (can be recorded in records/vitals_io.csv for BMI, BSA & L3 SMI)")

    drain_amy_rows = [r for r in all_rows if ("引流" in r["specimen"] or r["canonical"] == "drain_amy") and ("淀粉酶" in r["test"] or r["canonical"] in ("amy", "drain_amy")) and r["value"] is not None]
    if drain_amy_rows and "amy" in latest_by_canon and latest_by_canon["amy"]["value"]:
        da = drain_amy_rows[-1]
        sa = latest_by_canon["amy"]
        ratio = round(da["value"] / sa["value"], 2)
        uln = sa["ref_bounds"].get("high")
        ratio_uln = round(da["value"] / uln, 2) if uln and uln > 0 else None
        calculators["isgps_pancreatic_fistula_screen"] = dict(
            drain_dt=da["dt_key"], drain_specimen=da["specimen"], drain_amylase=da["value"],
            serum_dt=sa["dt_key"], serum_amylase=sa["value"], serum_uln=uln,
            drain_to_serum_ratio=ratio,
            drain_to_serum_uln_ratio=ratio_uln,
            exceeds_3x_threshold=(ratio > 3.0 or bool(ratio_uln and ratio_uln > 3.0)),
            sources=[da["record"], sa["record"]],
        )

    meds = _read_optional_csv(files, "records/medications.csv")
    active_meds = [m for m in meds if (m.get("status") or "").strip() not in ("已停用", "历史", "stopped", "historical")]
    periop_alerts = [m for m in active_meds if (m.get("perioperative_note") or "").strip()]
    drug_lab_alerts = evaluate_drug_lab_safety(meds, all_rows, calculators)
    event_dynamics = compute_event_anchored_dynamics(all_rows, events, intervention_date=intervention_date)
    postop_surveillance = evaluate_postop_drain_surveillance(vitals, all_rows, events, intervention_date=intervention_date)
    exams = _read_optional_csv(files, "records/exams.csv")
    img_index = _read_optional_csv(files, "imaging/index.csv")

    return dict(
        commit=commit,
        as_of=as_of or "latest",
        lab_summary=dict(
            total_rows=ov["total_rows"],
            total_tracks=ov["total_tracks"],
            timepoints=ov["timepoints"],
            latest_abnormals_count=len(ov["latest_abnormals"]),
            latest_abnormals=ov["latest_abnormals"],
            quality_alerts=ov["quality_alerts"],
        ),
        calculators=calculators,
        drug_lab_safety_alerts=drug_lab_alerts,
        postop_drain_surveillance=postop_surveillance,
        event_anchored_dynamics=event_dynamics,
        missing_calculator_inputs=missing_inputs,
        medications=dict(
            total=len(meds),
            active_count=len(active_meds),
            active=active_meds,
            perioperative_alerts=periop_alerts,
            all_records=meds,
        ),
        events=events,
        vitals_and_io=vitals,
        specialist_exams=exams,
        imaging_index=img_index,
        warning="Deterministic arithmetic, drug-lab & post-op drain rule screening only. Clinical staging, medication changes and surgical decisions require attending physician confirmation.",
    )
