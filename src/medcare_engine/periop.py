"""Deterministic Preoperative Anesthesia, Cardiopulmonary, VTE & ESPEN Metabolic Risk Card
(ARISCAT PPC score, Lee RCRI MACE index, Caprini VTE itemized score, and NRS-2002 / ESPEN nutrition targets)."""
from . import clinical


def perioperative_risk_card(
    files: dict,
    commit: str,
    age: float | None = None,
    sex: str = "",
    weight_kg: float | None = None,
    height_cm: float | None = None,
    incision_site: str = "upper_abdominal",
    planned_duration_hours: float = 6.0,
    is_emergency: bool = False,
    preop_spo2_pct: float = 97.0,
    recent_resp_infection: bool = False,
    active_malignancy: bool = True,
) -> dict:
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    all_labs = clinical.load_all_labs(files)
    vitals = clinical._read_optional_csv(files, "records/vitals_io.csv")
    exams = clinical._read_optional_csv(files, "records/exams.csv")
    meds = clinical._read_optional_csv(files, "records/medications.csv")

    # Resolve auto-discovered anthropometrics & age
    anthro = cov["calculators"].get("anthropometrics") or {}
    eff_wt = weight_kg or anthro.get("weight_kg")
    eff_ht = height_cm or anthro.get("height_cm")
    eff_age = age
    if eff_age is None:
        for v in reversed(vitals):
            if (v.get("item") or "").strip() in ("年龄", "Age"):
                pv = clinical.parse_lab_value(v.get("value_as_recorded", ""))
                if pv["value"]:
                    eff_age = pv["value"]
                    break

    # Check SpO2 in vitals if recorded
    for v in reversed(vitals):
        if any(k in (v.get("item") or "").lower() for k in ("spo2", "血氧")):
            pv = clinical.parse_lab_value(v.get("value_as_recorded", ""))
            if pv["value"] is not None:
                preop_spo2_pct = pv["value"]
                break

    hb_rows = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "hb" and r["value"] is not None]
    latest_hb = hb_rows[-1]["value"] if hb_rows else None
    dd_rows = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "ddimer" and r["value"] is not None]
    latest_dd = (dd_rows[-1]["harmonized_value"] or dd_rows[-1]["value"]) if dd_rows else None

    # 1. ARISCAT Postoperative Pulmonary Complication (PPC) Score (Canet et al., Anesthesiology 2010)
    ariscat_items = []
    if eff_age is not None:
        pts_age = 16 if eff_age > 80 else (3 if eff_age >= 51 else 0)
        ariscat_items.append({"factor": f"age ({eff_age:g} yr)", "points": pts_age})
    pts_spo2 = 24 if preop_spo2_pct <= 90 else (8 if preop_spo2_pct <= 95 else 0)
    ariscat_items.append({"factor": f"preop_spo2 ({preop_spo2_pct:g}%)", "points": pts_spo2})
    if recent_resp_infection:
        ariscat_items.append({"factor": "respiratory_infection_within_1mo", "points": 17})
    if latest_hb is not None and latest_hb < 100.0:
        ariscat_items.append({"factor": f"preop_anemia_hb_lt_100 ({latest_hb:g} g/L)", "points": 11})
    inc_low = incision_site.lower()
    pts_inc = 24 if "thorac" in inc_low else (15 if "upper" in inc_low or "上腹" in inc_low else 0)
    ariscat_items.append({"factor": f"incision ({incision_site})", "points": pts_inc})
    pts_dur = 23 if planned_duration_hours > 3.0 else (16 if planned_duration_hours >= 2.0 else 0)
    ariscat_items.append({"factor": f"duration ({planned_duration_hours:g} h)", "points": pts_dur})
    if is_emergency:
        ariscat_items.append({"factor": "emergency_procedure", "points": 8})

    ariscat_total = sum(x["points"] for x in ariscat_items)
    ariscat_tier = "High (>=45 pts, ~42.1% PPC risk)" if ariscat_total >= 45 else ("Intermediate (26-44 pts, ~13.3% PPC risk)" if ariscat_total >= 26 else "Low (<26 pts, ~1.6% PPC risk)")

    # Extract spirometry metrics from specialist_exams if present
    pft_note = None
    for ex in exams:
        if "肺功能" in (ex.get("exam_type") or ""):
            pft_note = ex.get("key_metrics") or ex.get("conclusion_verbatim")

    # 2. Revised Cardiac Risk Index (Lee RCRI)
    rcri_items = []
    if pts_inc > 0:
        rcri_items.append("intraperitoneal_or_intrathoracic_high_risk_surgery (+1)")
    has_dm = any(any(k in f"{m.get('drug_name','')} {m.get('active_ingredients','')}".lower() for k in ("达格列净", "二甲双胍", "胰岛素", "格列", "阿卡波糖", "insulin", "metformin")) for m in meds)
    if has_dm:
        rcri_items.append("diabetes_mellitus_requiring_perioperative_insulin_transition (+1)")
    renal = cov["calculators"].get("renal_and_dosing") or {}
    if renal.get("cr_mg_dL") and renal["cr_mg_dL"] > 2.0:
        rcri_items.append(f"preop_creatinine_gt_2mg_dL ({renal['cr_mg_dL']} mg/dL, +1)")
    rcri_score = len(rcri_items)
    rcri_mace = {0: "0.4% (Class I)", 1: "0.9% (Class II)", 2: "6.6% (Class III)", 3: ">=11.0% (Class IV)"}.get(min(rcri_score, 3))

    # 3. Caprini Venous Thromboembolism (VTE) Risk Breakdown
    caprini_items = []
    if eff_age is not None:
        c_age = 3 if eff_age >= 75 else (2 if eff_age >= 61 else (1 if eff_age >= 41 else 0))
        if c_age:
            caprini_items.append({"factor": f"age ({eff_age:g} yr)", "points": c_age})
    if planned_duration_hours >= 0.75:
        caprini_items.append({"factor": "major_surgery_gt_45min", "points": 2})
    if active_malignancy:
        caprini_items.append({"factor": "active_or_suspected_malignancy", "points": 2})
    if anthro.get("bmi_kg_m2") and anthro["bmi_kg_m2"] > 25.0:
        caprini_items.append({"factor": f"bmi_gt_25 ({anthro['bmi_kg_m2']})", "points": 1})
    # Check indwelling catheter / central access / PTCD immobilizing factor
    caprini_total = sum(x["points"] for x in caprini_items)
    caprini_tier = "Highest VTE Risk (>=5 pts: IPC + pharmacological LMWH prophylaxis once surgical hemostasis secured)" if caprini_total >= 5 else ("High Risk (3-4 pts)" if caprini_total >= 3 else "Low-Moderate (<3 pts)")

    # 4. NRS-2002 Nutritional Risk Screen & ESPEN Metabolic Target
    nrs_nutrition_pts = 0
    nutr_reasons = []
    pni_traj = (cov["calculators"].get("nutrition_and_inflammation") or {}).get("trajectory") or []
    albi_lat = (cov["calculators"].get("albi_liver_reserve") or {}).get("latest") or {}
    if anthro.get("bmi_kg_m2") and anthro["bmi_kg_m2"] < 18.5:
        nrs_nutrition_pts = max(nrs_nutrition_pts, 3)
        nutr_reasons.append(f"BMI {anthro['bmi_kg_m2']} < 18.5 (+3)")
    elif anthro.get("bmi_kg_m2") and anthro["bmi_kg_m2"] < 20.5:
        nrs_nutrition_pts = max(nrs_nutrition_pts, 2)
        nutr_reasons.append(f"BMI {anthro['bmi_kg_m2']} < 20.5 (+2)")
    if len(pni_traj) >= 2 and (pni_traj[-1].get("pni_onodera", 99) < 45.5 or (pni_traj[-1].get("pni_onodera", 99) - pni_traj[-2].get("pni_onodera", 99)) <= -4.0):
        nrs_nutrition_pts = max(nrs_nutrition_pts, 1)
        nutr_reasons.append(f"acute_post_drainage_protein_lymphocyte_drop (PNI {pni_traj[-2].get('pni_onodera')} -> {pni_traj[-1].get('pni_onodera')}, +1)")
    if albi_lat.get("alb_g_L") and albi_lat["alb_g_L"] < 35.0:
        nrs_nutrition_pts = max(nrs_nutrition_pts, 2)
        nutr_reasons.append(f"hypoalbuminemia ({albi_lat['alb_g_L']} g/L < 35, +2)")

    nrs_disease_pts = 2 if pts_inc >= 15 else 1  # Major abdominal surgery = +2 in NRS-2002
    nrs_age_pts = 1 if (eff_age is not None and eff_age >= 70) else 0
    nrs_total = nrs_nutrition_pts + nrs_disease_pts + nrs_age_pts

    eff_gfr = renal.get("cockcroft_gault_crcl_ml_min") or renal.get("ckd_epi_2021_egfr_ml_min_173m2")
    prot_g_per_kg = (0.8, 1.0) if (eff_gfr is not None and eff_gfr < 30.0) else (1.2, 1.5)
    espen_targets = dict(
        energy_rule="25-30 kcal/kg/day (ESPEN surgical oncology guideline)",
        protein_rule=f"{prot_g_per_kg[0]}-{prot_g_per_kg[1]} g/kg/day",
        diabetic_formula_preference=has_dm,
        calculated_for_weight_kg=eff_wt,
        daily_kcal_range=([round(25.0 * eff_wt), round(30.0 * eff_wt)] if eff_wt else "pending weight_kg (e.g. 55kg -> 1375-1650 kcal/d)"),
        daily_protein_g_range=([round(prot_g_per_kg[0] * eff_wt, 1), round(prot_g_per_kg[1] * eff_wt, 1)] if eff_wt else f"pending weight_kg (e.g. 55kg -> {round(prot_g_per_kg[0]*55,1)}-{round(prot_g_per_kg[1]*55,1)} g/d)"),
    )

    return dict(
        commit=commit,
        ariscat_pulmonary_risk=dict(
            score=ariscat_total,
            risk_tier=ariscat_tier,
            components=ariscat_items,
            spirometry_context=pft_note,
        ),
        rcri_cardiac_risk=dict(
            score=rcri_score,
            estimated_30d_mace_risk=rcri_mace,
            predictors_present=rcri_items,
        ),
        caprini_vte_risk=dict(
            score=caprini_total,
            risk_tier=caprini_tier,
            components=caprini_items,
            latest_ddimer_mg_L=latest_dd,
            preop_duplex_ultrasound_recommended=bool(latest_dd is not None and latest_dd >= 1.5),
        ),
        nrs2002_and_espen_nutrition=dict(
            nrs2002_score=nrs_total,
            nutritional_risk_positive=(nrs_total >= 3),
            breakdown=dict(nutritional_status_pts=nrs_nutrition_pts, disease_severity_pts=nrs_disease_pts, age_ge_70_pts=nrs_age_pts, notes=nutr_reasons),
            espen_daily_targets=espen_targets,
        ),
        warning="Standardized perioperative risk & metabolic calculators (ARISCAT, RCRI, Caprini, NRS-2002/ESPEN); final anesthesia ASA grading, VTE anticoagulation timing and nutrition orders require attending team confirmation.",
    )
