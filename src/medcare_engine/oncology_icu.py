"""Department-grade Hepatopancreatobiliary Oncology, Molecular Tumor Board (MTB),
Organ-Adjusted Systemic Regimen Dosing, Biliary Antibiogram Stewardship, and Surgical ICU Organ-Support Engine."""
import math, re
from . import clinical


def _parse_optional_float(s: str) -> float | None:
    p = clinical.parse_lab_value(s or "")
    return p["value"]


def _parse_optional_int(s: str) -> int | None:
    v = _parse_optional_float(s)
    return int(round(v)) if v is not None else None


def evaluate_pathology_staging(path_rows: list[dict]) -> list[dict]:
    """Deterministic AJCC 8th Edition pTNM staging & Royal College of Pathologists (<1mm R1) margin evaluation for PDAC & CCA."""
    results = []
    for r in path_rows:
        site_raw = (r.get("tumor_site") or "").strip().lower()
        sz_mm = _parse_optional_float(r.get("tumor_size_mm", ""))
        pt_in = (r.get("pT") or "").strip().upper()
        pos_ln = _parse_optional_int(r.get("positive_ln", ""))
        exam_ln = _parse_optional_int(r.get("examined_ln", ""))
        pm_in = (r.get("pM") or "M0").strip().upper()
        margin_mm = _parse_optional_float(r.get("min_margin_mm", ""))

        is_pdac = any(k in site_raw for k in ("胰", "钩突", "pdac", "pancrea"))
        is_dcca = any(k in site_raw for k in ("胆总管", "远端胆管", "dcca", "distal bile"))

        # Derive pT if size is provided for PDAC
        pt = pt_in.replace("PT", "T") if pt_in else ""
        if not pt and is_pdac and sz_mm is not None:
            pt = "T1" if sz_mm <= 20.0 else ("T2" if sz_mm <= 40.0 else "T3")

        # AJCC 8th pN for PDAC & dCCA: 0 -> N0, 1..3 -> N1, >=4 -> N2
        pn = ""
        lnr = None
        if pos_ln is not None:
            if is_pdac or is_dcca or "胆" in site_raw:
                pn = "N0" if pos_ln == 0 else ("N1" if pos_ln <= 3 else "N2")
            else:
                pn = "N0" if pos_ln == 0 else "N1"
            if exam_ln and exam_ln > 0:
                lnr = round(pos_ln / exam_ln, 3)

        min_req_ln = 15 if is_pdac else 12
        ln_quality = None
        if exam_ln is not None:
            ln_quality = f"adequate (>={min_req_ln} LNs examined)" if exam_ln >= min_req_ln else f"suboptimal (<{min_req_ln} LNs examined; potential N-understaging)"

        # AJCC 8th Stage Group (PDAC / dCCA share identical T1-T4 / N0-N2 stage grouping!)
        stage_group = "undetermined"
        t_num = 4 if "T4" in pt else (3 if "T3" in pt else (2 if "T2" in pt else (1 if "T1" in pt else 0)))
        if "M1" in pm_in:
            stage_group = "Stage IV"
        elif t_num == 4 or pn == "N2":
            stage_group = "Stage III"
        elif pn == "N1" and t_num in (1, 2, 3):
            stage_group = "Stage IIB"
        elif pn == "N0":
            if t_num == 1:
                stage_group = "Stage IA"
            elif t_num == 2:
                stage_group = "Stage IB" if is_pdac else "Stage IIA"
            elif t_num == 3:
                stage_group = "Stage IIA" if is_pdac else "Stage IIB"

        r_status = "undetermined"
        if margin_mm is not None:
            if margin_mm <= 0.0:
                r_status = "R1_direct_involvement (0 mm)"
            elif margin_mm < 1.0:
                r_status = "R1_microscopic (<1.0 mm per RCPath/ISGPS 1mm rule)"
            else:
                r_status = "R0_clear (>=1.0 mm)"

        results.append(dict(
            date=r.get("date", ""),
            tumor_site=r.get("tumor_site", ""),
            histology=r.get("histology", ""),
            pT=f"p{pt}" if pt else "pTX",
            pN=f"p{pn}" if pn else "pNX",
            pM=pm_in,
            ajcc_8th_stage_group=stage_group,
            positive_ln=pos_ln,
            examined_ln=exam_ln,
            lymph_node_ratio=lnr,
            ln_harvest_assessment=ln_quality,
            min_margin_mm=margin_mm,
            resection_margin_status=r_status,
            lvi=r.get("lvi", ""),
            perineural_invasion=r.get("pni_invasion", ""),
            ihc_markers=r.get("ihc_markers", ""),
            record=r.get("record", ""),
        ))
    return results


def evaluate_molecular_and_regimens(
    mol_rows: list[dict],
    calculators: dict,
    all_labs: list[dict],
    ugt1a1_override: str = "",
) -> dict:
    """Actionable HPB Molecular Tumor Board matching & BSA / Renal / Hepatic deterministic chemo dose-adjustment screen."""
    actionable = []
    pharmacogenomic_flags = []
    ugt_status = ugt1a1_override.strip().upper()
    dpyd_deficient = False

    for m in mol_rows:
        gene = (m.get("gene_or_biomarker") or "").strip().upper()
        var = (m.get("variant") or "").strip()
        var_up = var.upper()
        ref = m.get("record", "")

        if gene in ("BRCA1", "BRCA2", "PALB2") and any(k in (m.get("classification", "") + " " + var).lower() for k in ("pathogenic", "致病", "可能致病", "mut", "trunc", "del")):
            actionable.append(dict(
                biomarker=f"{gene} ({var})",
                evidence_tier="Tier I (NCCN/CSCO)",
                clinical_implication="Homologous Recombination Deficiency (HRD): heightened sensitivity to platinum regimens (mFOLFIRINOX / GemCis) and PARP inhibitor maintenance (e.g. Olaparib for germline BRCA1/2 PDAC).",
                record=ref,
            ))
        elif gene == "KRAS":
            if "G12C" in var_up:
                actionable.append(dict(biomarker=f"KRAS {var}", evidence_tier="Tier I/II", clinical_implication="Actionable KRAS G12C (Sotorasib / Adagrasib in refractory PDAC/CCA).", record=ref))
            elif any(w in var_up for w in ("WT", "WILD", "野生")):
                actionable.append(dict(biomarker="KRAS Wild-Type", evidence_tier="Critical Enrichment", clinical_implication="KRAS wild-type PDAC/CCA (~10%): strongly prioritize RNA-seq fusion panel for NRG1, NTRK,FGFR2, ALK, RET, BRAF!", record=ref))
        elif gene == "FGFR2" and any(k in var_up for k in ("FUSION", "融合", "REARRANG")):
            actionable.append(dict(biomarker=f"FGFR2 ({var})", evidence_tier="Tier I (CCA)", clinical_implication="FGFR2 fusion/rearrangement: Pemigatinib / Futibatinib targeted option in cholangiocarcinoma.", record=ref))
        elif gene == "IDH1" and ("R132" in var_up or "MUT" in var_up):
            actionable.append(dict(biomarker=f"IDH1 ({var})", evidence_tier="Tier I (CCA)", clinical_implication="IDH1 mutation: Ivosidenib targeted option in cholangiocarcinoma.", record=ref))
        elif gene in ("ERBB2", "HER2") and any(k in var_up for k in ("AMP", "扩增", "3+", "OVER")):
            actionable.append(dict(biomarker=f"HER2 ({var})", evidence_tier="Tier I/II", clinical_implication="HER2 amplification/3+: Zanidatamab / Trastuzumab+Pertuzumab / T-DXd in biliary/pancreatic tumors.", record=ref))
        elif gene in ("MSI", "MMR", "MSI-H", "DMMR") and any(k in var_up for k in ("MSI-H", "HIGH", "DMMR", "缺失", "不稳定")):
            actionable.append(dict(biomarker=f"{gene} ({var})", evidence_tier="Tier I Pan-Tumor", clinical_implication="MSI-H / dMMR: high responsiveness to PD-1 blockade (Pembrolizumab / Dostarlimab).", record=ref))
        elif gene == "BRAF" and "V600E" in var_up:
            actionable.append(dict(biomarker="BRAF V600E", evidence_tier="Tier I", clinical_implication="BRAF V600E: Dabrafenib + Trametinib targeted combination.", record=ref))
        elif "NTRK" in gene and any(k in var_up for k in ("FUSION", "融合")):
            actionable.append(dict(biomarker=f"{gene} ({var})", evidence_tier="Tier I", clinical_implication="NTRK fusion: Entrectinib / Larotrectinib.", record=ref))
        elif gene == "UGT1A1":
            ugt_status = var_up
            if any(k in var_up for k in ("*28/*28", "*6/*6", "*6/*28", "HOMO", "纯合", "双杂合")):
                pharmacogenomic_flags.append(f"UGT1A1 reduced-activity genotype ({var}): high risk of severe irinotecan neutropenia/diarrhea; reduce starting irinotecan dose by >=25-30%.")
        elif gene == "DPYD" and any(k in var_up for k in ("*2A", "DEFIC", "缺失", "杂合", "纯合")):
            dpyd_deficient = True
            pharmacogenomic_flags.append(f"CRITICAL DPYD deficiency ({var}): severe/fatal fluoropyrimidine (5-FU / Capecitabine / S-1) toxicity risk!")

    anthro = calculators.get("anthropometrics") or {}
    bsa = anthro.get("bsa_mosteller_m2")
    renal = calculators.get("renal_and_dosing") or {}
    eff_gfr = renal.get("cockcroft_gault_crcl_ml_min") or renal.get("ckd_epi_2021_egfr_ml_min_173m2")
    albi = (calculators.get("albi_liver_reserve") or {}).get("latest") or {}
    tbil_u = albi.get("tbil_umol_L")

    blood_plt = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "plt" and r["value"] is not None]
    blood_neut = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "neut" and r["value"] is not None]
    latest_plt = blood_plt[-1]["value"] if blood_plt else None
    latest_neut = blood_neut[-1]["value"] if blood_neut else None

    regimen_screens = []
    # 1. mFOLFIRINOX
    mfolf_notes = []
    if tbil_u is not None and tbil_u > 34.2:
        mfolf_notes.append(f"HOLD / CONTRAINDICATED at current TBIL={tbil_u} umol/L (>2x ULN): complete biliary drainage before Irinotecan.")
    if ugt_status and any(k in ugt_status for k in ("*28/*28", "*6/*6", "*6/*28")):
        mfolf_notes.append("Reduce Irinotecan starting dose due to UGT1A1 genotype.")
    if dpyd_deficient:
        mfolf_notes.append("CONTRAINDICATED: DPYD deficiency prohibits 5-FU.")
    if latest_plt is not None and latest_plt < 100:
        mfolf_notes.append(f"Hematologic hold/reduction check: PLT={latest_plt} (<100 x10^9/L).")
    if latest_neut is not None and latest_neut < 1.5:
        mfolf_notes.append(f"Hematologic hold check: ANC={latest_neut} (<1.5 x10^9/L).")
    regimen_screens.append(dict(
        regimen="mFOLFIRINOX (Adjuvant/Metastatic PDAC & Biliary)",
        bsa_used_m2=bsa,
        standard_calculated_doses=(dict(
            oxaliplatin_85mg_m2=round(85.0 * bsa, 1),
            irinotecan_150mg_m2=round(150.0 * bsa, 1),
            leucovorin_400mg_m2=round(400.0 * bsa, 1),
            fluorouracil_2400mg_m2_46h=round(2400.0 * bsa, 0),
        ) if bsa else "requires height_cm & weight_kg for BSA"),
        organ_safety_flags=mfolf_notes or ["Hepatic/renal/hematologic baseline within screenable bounds (confirm ECOG 0-1)."],
    ))

    # 2. Gemcitabine + Cisplatin + Durvalumab (TOPAZ-1 Biliary Standard)
    gemcis_notes = []
    if eff_gfr is not None and eff_gfr < 45.0:
        gemcis_notes.append(f"Renal alert (CrCl/eGFR={eff_gfr} mL/min <45): Cisplatin nephrotoxic; consider Oxaliplatin/Carboplatin substitution or split-dose protocol.")
    elif eff_gfr is not None and eff_gfr < 60.0:
        gemcis_notes.append(f"Mild-moderate renal impairment ({eff_gfr} mL/min): ensure vigorous hydration or split Cisplatin.")
    if tbil_u is not None and tbil_u > 51.3:
        gemcis_notes.append(f"Elevated TBIL={tbil_u} umol/L (>3x ULN): optimize biliary stent/PTCD drainage; monitor Gemcitabine hepatotoxicity.")
    regimen_screens.append(dict(
        regimen="Gemcitabine + Cisplatin + Durvalumab (TOPAZ-1 First-Line Biliary)",
        bsa_used_m2=bsa,
        standard_calculated_doses=(dict(
            gemcitabine_1000mg_m2_d1_8=round(1000.0 * bsa, 0),
            cisplatin_25mg_m2_d1_8=round(25.0 * bsa, 1),
            durvalumab_flat_mg=1500,
        ) if bsa else "requires height_cm & weight_kg for BSA"),
        organ_safety_flags=gemcis_notes or ["Renal & hepatic parameters acceptable for standard TOPAZ-1 evaluation."],
    ))

    # 3. S-1 (Tegafur/Gimeracil/Oteracil) & Capecitabine (BILCAP / JASPAC-01 Oral Adjuvant)
    oral_notes = []
    if dpyd_deficient:
        oral_notes.append("CONTRAINDICATED: DPYD deficiency.")
    if eff_gfr is not None:
        if eff_gfr < 30.0:
            oral_notes.append(f"CONTRAINDICATED: CrCl/eGFR={eff_gfr} mL/min (<30) causes severe Gimeracil/5-FU accumulation.")
        elif eff_gfr < 50.0:
            oral_notes.append(f"DOSE REDUCTION REQUIRED: CrCl/eGFR={eff_gfr} mL/min (30-50) requires 20-25% dose reduction of S-1 / Capecitabine.")
    s1_flat = None
    if bsa:
        s1_flat = "40 mg bid" if bsa < 1.25 else ("50 mg bid" if bsa < 1.50 else "60 mg bid")
    regimen_screens.append(dict(
        regimen="S-1 (JASPAC-01/ASCOT) / Capecitabine (BILCAP Adjuvant)",
        bsa_used_m2=bsa,
        standard_calculated_doses=(dict(
            s1_base_tier=s1_flat,
            capecitabine_1250mg_m2_bid=round(1250.0 * bsa, 0),
        ) if bsa else "requires height_cm & weight_kg for BSA"),
        organ_safety_flags=oral_notes or ["Renal clearance >=50 mL/min; standard BSA tier applicable pending clinician review."],
    ))

    return dict(
        actionable_alterations_count=len(actionable),
        actionable_alterations=actionable,
        pharmacogenomic_alerts=pharmacogenomic_flags,
        regimen_dosing_and_organ_screens=regimen_screens,
    )


def evaluate_infection_stewardship(micro_rows: list[dict], active_meds: list[dict]) -> dict:
    """Biliary/drain microbiology culture & antibiogram bug-drug mismatch detector."""
    by_isolate: dict[tuple[str, str, str], dict] = {}
    for r in micro_rows:
        key = ((r.get("date") or "").strip(), (r.get("specimen") or "").strip(), (r.get("organism") or "").strip())
        iso = by_isolate.setdefault(key, dict(
            date=key[0], specimen=key[1], organism=key[2],
            colony_count=(r.get("colony_count") or "").strip(),
            susceptible=[], intermediate=[], resistant=[], sources=[],
        ))
        abx = (r.get("antibiotic") or "").strip()
        susc = (r.get("susceptibility") or "").strip().upper()
        mic = (r.get("mic") or "").strip()
        lbl = f"{abx} ({mic})" if mic else abx
        if abx:
            if susc in ("R", "RESISTANT", "耐药"):
                iso["resistant"].append((abx, lbl))
            elif susc in ("I", "INTERMEDIATE", "中介"):
                iso["intermediate"].append((abx, lbl))
            elif susc in ("S", "SUSCEPTIBLE", "敏感"):
                iso["susceptible"].append((abx, lbl))
        if r.get("record"):
            iso["sources"].append(r["record"])

    active_abx_blobs = [
        (m.get("drug_name", ""), f"{m.get('drug_name', '')} {m.get('active_ingredients', '')}".lower(), m.get("record", ""))
        for m in active_meds
    ]

    alerts = []
    isolates_out = []
    for (_dt, _sp, _org), iso in sorted(by_isolate.items()):
        org_low = iso["organism"].lower()
        isolates_out.append(dict(
            date=iso["date"],
            specimen=iso["specimen"],
            organism=iso["organism"],
            colony_count=iso["colony_count"],
            susceptible=[x[1] for x in iso["susceptible"]],
            intermediate=[x[1] for x in iso["intermediate"]],
            resistant=[x[1] for x in iso["resistant"]],
            sources=sorted(set(iso["sources"])),
        ))

        for r_abx, r_lbl in iso["resistant"]:
            r_clean = r_abx.lower()
            for med_name, med_blob, med_ref in active_abx_blobs:
                if r_clean and (r_clean in med_blob or any(tok in med_blob for tok in re.split(r"[/\s()（）-]+", r_clean) if len(tok) >= 2)):
                    alerts.append(dict(
                        rule="CRITICAL_BUG_DRUG_RESISTANCE_MISMATCH",
                        severity="critical",
                        organism=iso["organism"],
                        specimen=iso["specimen"],
                        active_drug=med_name,
                        finding=f"Active antimicrobial '{med_name}' matches documented RESISTANT agent '{r_lbl}' for {iso['organism']} cultured from {iso['specimen']} ({iso['date']}); escalate/switch per antibiogram!",
                        citations=sorted(set(iso["sources"] + ([med_ref] if med_ref else []))),
                    ))

        # Intrinsic biliary/surgical resistance traps (Enterococcus vs cephalosporin/ertapenem; Candida without antifungal)
        if any(k in org_low for k in ("肠球菌", "enterococcus")):
            has_entero_cover = any(any(c in b for c in ("万古霉素", "替考拉宁", "利奈唑胺", "氨苄西林", "哌拉西林", "达托霉素", "vancomycin", "linezolid", "ampicillin", "piperacillin", "teicoplanin")) for _, b, _ in active_abx_blobs)
            on_ceph_only = any(any(c in b for c in ("头孢", "厄他培南", "氨曲南", "cef", "cephalosporin", "ertapenem", "aztreonam")) for _, b, _ in active_abx_blobs) and not has_entero_cover
            if on_ceph_only:
                alerts.append(dict(
                    rule="INTRINSIC_ENTEROCOCCUS_CEPHALOSPORIN_GAP",
                    severity="high",
                    organism=iso["organism"],
                    specimen=iso["specimen"],
                    finding=f"{iso['organism']} isolated from {iso['specimen']}, while active regimen uses cephalosporin/ertapenem (intrinsically inactive against Enterococci) without Enterococcus-active coverage.",
                    citations=sorted(set(iso["sources"])),
                ))
        if any(k in org_low for k in ("念珠菌", "candida", "真菌")):
            has_antifungal = any(any(c in b for c in ("氟康唑", "卡泊芬净", "米卡芬净", "阿尼芬净", "伏立康唑", "两性霉素", "fluconazole", "caspofungin", "micafungin", "voriconazole", "amphotericin")) for _, b, _ in active_abx_blobs)
            if not has_antifungal:
                alerts.append(dict(
                    rule="UNCOVERED_FUNGAL_DRAIN_OR_BLOOD_ISOLATE",
                    severity="high",
                    organism=iso["organism"],
                    specimen=iso["specimen"],
                    finding=f"Fungal isolate ({iso['organism']}) in {iso['specimen']} with no active systemic antifungal in medication list; evaluate invasive candidiasis vs catheter colonization.",
                    citations=sorted(set(iso["sources"])),
                ))

    return dict(
        isolates_count=len(isolates_out),
        isolates=isolates_out,
        stewardship_alerts_count=len(alerts),
        stewardship_alerts=alerts,
    )


def evaluate_icu_organ_scores(all_labs: list[dict], vitals: list[dict], events: list[dict]) -> dict:
    """KDIGO AKI staging, Sequential Organ Failure Assessment (SOFA) sub-scores, ISGPS DGE grading, and Glycemic safety."""
    alerts = []

    # 1. KDIGO Acute Kidney Injury (AKI) Screen (SCr in umol/L)
    cr_rows = []
    for r in all_labs:
        if r["specimen"] == "血液" and r["canonical"] == "cr" and r["value"] is not None and r["status"] in ("exact", "approx"):
            u_val = r["harmonized_value"] if r["harmonized_unit"] == "μmol/L" else (r["value"] if "umol" in r["primary_unit"].lower() or "μmol" in r["primary_unit"].lower() else r["value"] * 88.42)
            cr_rows.append((r["date"], u_val, r["record"], r["result_as_recorded"]))
    kdigo = {"stage": 0, "status": "no_aki"}
    if len(cr_rows) >= 2:
        last_dt, last_cr, last_ref, last_raw = cr_rows[-1]
        recent_7d = [c for c in cr_rows[:-1] if (clinical._days_between(c[0], last_dt) or 999) <= 7.0]
        recent_2d = [c for c in cr_rows[:-1] if (clinical._days_between(c[0], last_dt) or 999) <= 2.0]
        base_cr = min(c[1] for c in (recent_7d or cr_rows[:-1]))
        ratio = round(last_cr / base_cr, 2) if base_cr > 0 else 1.0
        delta_48h = round(last_cr - min(c[1] for c in recent_2d), 1) if recent_2d else None
        st = 0
        if ratio >= 3.0 or (last_cr >= 353.6 and (ratio >= 1.5 or (delta_48h is not None and delta_48h >= 26.5))):
            st = 3
        elif ratio >= 2.0:
            st = 2
        elif ratio >= 1.5 or (delta_48h is not None and delta_48h >= 26.5):
            st = 1
        kdigo = dict(
            latest_date=last_dt,
            latest_scr_umol_L=round(last_cr, 1),
            baseline_scr_umol_L=round(base_cr, 1),
            ratio_to_baseline=ratio,
            delta_48h_umol_L=delta_48h,
            stage=st,
            status=f"KDIGO_AKI_Stage_{st}" if st > 0 else "no_aki",
        )
        if st > 0:
            alerts.append(dict(
                rule=f"KDIGO_AKI_STAGE_{st}",
                severity="critical" if st >= 2 else "high",
                finding=f"KDIGO Stage {st} Acute Kidney Injury detected on {last_dt}: SCr={last_raw} ({round(last_cr,1)} umol/L, {ratio}x baseline, 48h Δ={delta_48h}); review volume status, nephrotoxins (NSAIDs/aminoglycosides/contrast) & ARB hold.",
                citations=[last_ref],
            ))

    # 2. SOFA Sub-Score Matrix (Liver TBIL, Coagulation PLT, Renal Cr, Cardiovascular MAP)
    tbil_rows = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "tbil" and clinical._to_umol_bilirubin(r) is not None]
    plt_rows = [r for r in all_labs if r["specimen"] == "血液" and r["canonical"] == "plt" and r["value"] is not None]

    sofa_sub = {}
    if tbil_rows:
        tb = clinical._to_umol_bilirubin(tbil_rows[-1])
        sofa_sub["liver_bilirubin"] = 0 if tb < 20.0 else (1 if tb < 33.0 else (2 if tb < 102.0 else (3 if tb < 204.0 else 4)))
    if plt_rows:
        pl = plt_rows[-1]["value"]
        sofa_sub["coagulation_platelets"] = 0 if pl >= 150 else (1 if pl >= 100 else (2 if pl >= 50 else (3 if pl >= 20 else 4)))
    if cr_rows:
        cr_u = cr_rows[-1][1]
        sofa_sub["renal_creatinine"] = 0 if cr_u < 110 else (1 if cr_u < 171 else (2 if cr_u < 300 else (3 if cr_u < 440 else 4)))

    latest_map = None
    for v in reversed(vitals):
        itm = (v.get("item") or "").strip()
        if "血压" in itm or itm.upper() == "BP":
            m_bp = re.match(r"^\s*(\d{2,3})\s*[/／]\s*(\d{2,3})", v.get("value_as_recorded") or "")
            if m_bp:
                sbp, dbp = float(m_bp.group(1)), float(m_bp.group(2))
                latest_map = round((sbp + 2.0 * dbp) / 3.0, 1)
                sofa_sub["cardiovascular_map"] = 0 if latest_map >= 70.0 else 1
                if sbp < 90.0 or latest_map < 65.0:
                    alerts.append(dict(
                        rule="HEMODYNAMIC_HYPOTENSION_MAP_LT65",
                        severity="critical",
                        finding=f"Hypotension alert ({v.get('date')} BP={v.get('value_as_recorded')}, MAP={latest_map} mmHg <65); evaluate sepsis, PPH hemorrhage, or epidural/ARB vasoplegia.",
                        citations=[v.get("record", "")],
                    ))
                break

    # 3. ISGPS Delayed Gastric Emptying (DGE) Screen
    resection_dt = ""
    for ev in events:
        if "计划" in (ev.get("event_type", "") + ev.get("time", "")):
            continue
        blob = f"{ev.get('event_type','')} {ev.get('title','')}".lower()
        if any(k in blob for k in ("whipple", "胰十二指肠", "切除", "pancreatectomy")):
            resection_dt = (ev.get("date") or "")[:10]
    dge_grade = None
    if resection_dt:
        ngt_pods = []
        for v in vitals:
            if any(k in f"{v.get('category','')} {v.get('item','')}".lower() for k in ("胃管", "胃肠减压", "ng")):
                d_v = (v.get("date") or "")[:10]
                pod = clinical._days_between(resection_dt, d_v)
                if pod is not None and pod >= 0 and "拔管" not in (v.get("value_as_recorded") or ""):
                    ngt_pods.append(int(round(pod)))
        if ngt_pods:
            max_ngt_pod = max(ngt_pods)
            if max_ngt_pod >= 15:
                dge_grade = "ISGPS_DGE_Grade_C (NGT >14d)"
            elif max_ngt_pod >= 8:
                dge_grade = "ISGPS_DGE_Grade_B (NGT 8-14d)"
            elif max_ngt_pod >= 4:
                dge_grade = "ISGPS_DGE_Grade_A (NGT 4-7d)"
            if dge_grade:
                alerts.append(dict(
                    rule="ISGPS_DELAYED_GASTRIC_EMPTYING_SCREEN",
                    severity="moderate",
                    finding=f"Nasogastric decompression documented up to POD {max_ngt_pod} -> {dge_grade}; rule out secondary intra-abdominal collection/POPF before prokinetic escalation.",
                    citations=[],
                ))

    # 4. Perioperative Glycemic Variability & Hypoglycemia Guard
    glu_vals = []
    for r in all_labs:
        if r["specimen"] == "血液" and r["canonical"] == "glu" and r["value"] is not None:
            g_mmol = r["harmonized_value"] if r["harmonized_unit"] == "mmol/L" else r["value"]
            glu_vals.append((r["dt_key"], g_mmol, r["record"]))
    for v in vitals:
        if "血糖" in (v.get("item") or "") or "glucose" in (v.get("item") or "").lower():
            pv = clinical.parse_lab_value(v.get("value_as_recorded", ""))
            if pv["value"] is not None:
                glu_vals.append((f"{v.get('date','')} {v.get('time','')}".strip(), pv["value"], v.get("record", "")))

    glycemic_summary = None
    if glu_vals:
        nums = [x[1] for x in glu_vals]
        in_range = sum(1 for x in nums if 4.4 <= x <= 10.0)
        glycemic_summary = dict(
            measurements_count=len(nums),
            min_mmol_L=round(min(nums), 2),
            max_mmol_L=round(max(nums), 2),
            time_in_periop_target_4_4_to_10_pct=round(in_range / len(nums) * 100.0, 1),
        )
        lows = [x for x in glu_vals if x[1] < 3.9]
        highs = [x for x in glu_vals if x[1] > 10.0]
        if lows:
            alerts.append(dict(
                rule="CRITICAL_HYPOGLYCEMIA_ALERT",
                severity="critical",
                finding=f"Hypoglycemia (<3.9 mmol/L) documented at {lows[-1][0]}: {lows[-1][1]} mmol/L! Urgent glucose administration & insulin basal/bolus reduction required.",
                citations=[lows[-1][2]],
            ))
        if highs:
            alerts.append(dict(
                rule="PERIOP_HYPERGLYCEMIA_SSI_RISK",
                severity="moderate",
                finding=f"Perioperative hyperglycemia (>10.0 mmol/L) documented at {highs[-1][0]}: {highs[-1][1]} mmol/L (target 6.0-10.0 mmol/L to reduce surgical site infection & anastomotic risk).",
                citations=[highs[-1][2]],
            ))

    return dict(
        kdigo_aki_screen=kdigo,
        sofa_evaluated_subscores=sofa_sub,
        sofa_partial_sum=sum(sofa_sub.values()) if sofa_sub else 0,
        latest_map_mmHg=latest_map,
        isgps_dge_screen=dge_grade,
        glycemic_control=glycemic_summary,
        icu_alerts_count=len(alerts),
        icu_alerts=alerts,
    )


def oncology_icu_overview(
    files: dict,
    commit: str,
    age: float | None = None,
    sex: str = "",
    weight_kg: float | None = None,
    height_cm: float | None = None,
    ugt1a1_status: str = "",
) -> dict:
    """Comprehensive HPB Department Assistant engine: AJCC 8th pTNM pathology, Molecular Tumor Board, BSA/Renal/Hepatic chemo dosing, Biliary Antibiogram, and ICU SOFA/KDIGO/DGE."""
    cov = clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm)
    all_labs = clinical.load_all_labs(files)
    vitals = clinical._read_optional_csv(files, "records/vitals_io.csv")
    events = clinical._read_optional_csv(files, "records/events.csv")
    meds = clinical._read_optional_csv(files, "records/medications.csv")
    active_meds = [m for m in meds if (m.get("status") or "").strip() not in ("已停用", "历史", "stopped", "historical")]

    path_rows = clinical._read_optional_csv(files, "records/pathology.csv")
    mol_rows = clinical._read_optional_csv(files, "records/molecular.csv")
    micro_rows = clinical._read_optional_csv(files, "records/microbiology.csv")

    return dict(
        commit=commit,
        pathology_staging=evaluate_pathology_staging(path_rows),
        molecular_and_systemic_regimens=evaluate_molecular_and_regimens(mol_rows, cov["calculators"], all_labs, ugt1a1_override=ugt1a1_status),
        infection_stewardship=evaluate_infection_stewardship(micro_rows, active_meds),
        icu_organ_and_metabolic_support=evaluate_icu_organ_scores(all_labs, vitals, events),
        warning="Deterministic staging, pharmacogenomic/organ dose screening & ICU rule checks only; all chemotherapy prescriptions, antibiotic switches and staging require attending specialist sign-off.",
    )
