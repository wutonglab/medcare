"""Only the explicitly started local MCP process exposes records and rendered images.

Default runtime is 100% VM/CPU self-contained (36 core tools).
Optional plugins (e.g. `plugins/gpu`) are dynamically registered ONLY when enabled.
"""
import json, os, re, sys
from pathlib import Path


def _emit_config_probe() -> None:
    print(json.dumps({"sys_path": list(sys.path), "origin": __file__, "argv": list(sys.argv)}))


if __name__ == "__main__" and os.environ.get("_MEDCARE_MCP_CONFIG_PROBE") == "1":
    _emit_config_probe()
    raise SystemExit(0)

from mcp.server.fastmcp import FastMCP, Image
from . import clinical, compute3d, dicom_seg, evidence, family, multimodal, oncology_icu, periop, plugin_loader, radiomics, reconcile, rounds, sync, viewer


def _configured_server_profile() -> str | None:
    from . import profiles as prof_mod
    inst_dest = os.getenv("MEDCARE_INSTALL_DEST", "").strip() or None
    vm_cfg = os.getenv("MEDCARE_VM_CONFIG", "").strip() or None
    if inst_dest or vm_cfg:
        prof, _, _ = prof_mod.resolve_vm_runtime(inst_dest, vm_config=vm_cfg)
        return prof
    raw_env = prof_mod.effective_selector(None, use_env=True)
    if raw_env is not None:
        return raw_env
    pdir_env = os.getenv("MEDCARE_PATIENT_DIR", "").strip()
    if pdir_env:
        repo_root = sync.patient_root(pdir_env)
        if (repo_root / ".git").exists():
            try:
                if not sync.git(repo_root, "status", "--porcelain", "-z"):
                    eff_prof, _ = prof_mod.resolve_profile_in_git(
                        repo_root, sync.head(repo_root), None, reject_untracked_disk_manifest=True
                    )
                    return eff_prof
            except ValueError:
                raise
            except Exception:
                pass
        eff_prof, _ = prof_mod.resolve_profile(repo_root, None)
        return eff_prof
    return None


def build_mcp_server() -> FastMCP:
    server_name = os.environ.get("MEDCARE_SERVER_NAME", "medcare")
    srv = FastMCP(server_name)

    def display(pair):
        info, data = pair
        return [json.dumps(info), Image(data=data, format="png")]

    def snapshot():
        from . import profiles as prof_mod, ward
        expected_prof = _configured_server_profile()
        source = os.getenv("MEDCARE_RECORDS")
        pdir_env = os.getenv("MEDCARE_PATIENT_DIR", "").strip()
        if source:
            src_p = Path(source)
            if src_p.is_symlink():
                raise ValueError(f"symlink forbidden for MEDCARE_RECORDS: {source}")
            if pdir_env:
                repo_root = sync.patient_root(pdir_env)
                commit, files, eff_prof, _, _, _ = ward._load_case_context(
                    repo_root, records_json=str(src_p), profile=expected_prof
                )
                if eff_prof != expected_prof:
                    raise ValueError(f"snapshot profile {eff_prof!r} != configured server profile {expected_prof!r}")
                return commit, files
            with open(src_p, encoding="utf8") as f:
                data = json.load(f)
            inst_dest = os.getenv("MEDCARE_INSTALL_DEST", "").strip() or None
            prof_mod.verify_vm_snapshot_provenance(data, inst_dest, expected_prof, str(src_p))
            return data["commit"], data["files"]
        repo_root = sync.patient_root()
        raw_env = os.getenv("MEDCARE_PROFILE") or None
        if (repo_root / ".git").exists():
            commit = sync.head(repo_root)
            _, rel_root = prof_mod.resolve_profile_in_git(
                repo_root, commit, raw_env, reject_untracked_disk_manifest=True
            )
            rel_prefix = "" if rel_root == "." else (rel_root + "/")
            return commit, {
                p: sync.git(repo_root, "show", commit + ":" + rel_prefix + p).decode()
                for p in sync.docs_in_git(repo_root, commit, prefix=rel_prefix)
            }
        _, pdir = prof_mod.resolve_profile(repo_root, raw_env)
        paths = sync.docs_on_disk(pdir)
        files = {p: prof_mod.assert_no_symlinks_in_relpath(pdir, p).read_text(encoding="utf-8") for p in paths}
        return "working-tree", files

    @srv.tool(structured_output=False)
    def locate(token: str, series_number: int, image_number: int, study: str = "", offset: int = 0) -> dict:
        """Candidate report SeriesNumber/InstanceNumber matches, 25/page. Verify manually."""
        return evidence.locate(token, series_number, image_number, study, offset)

    @srv.tool(structured_output=False)
    def roi(token: str, series: str, number: int, x: int, y: int, w: int, h: int, center: float | None = None, width: float | None = None) -> list:
        """Native crop. Zero-based column x and row y in full frame, w/h in pixels."""
        return display(evidence.roi(token, series, number, x, y, w, h, center, width))

    @srv.tool(structured_output=False)
    def spatial(token: str, series: str, number: int, x: int, y: int, x2: int | None = None, y2: int | None = None, number2: int | None = None) -> dict:
        """CT/MR 3D LPS patient coordinates and same-slice or cross-slice (number2) 3D Euclidean distance in mm. Zero-based pixels."""
        return evidence.spatial(token, series, number, x, y, x2, y2, number2)

    @srv.tool(structured_output=False)
    def mpr(
        token: str,
        series: str,
        plane: str,
        line: int,
        center: float,
        width: float,
        slab: int = 1,
        mode: str = "slice",
        overlay_masks: list[str] | None = None,
        overlay_task: str = "auto",
        overlay_alpha: float = 0.22,
        overlay_series: str = "",
    ) -> list:
        """3D LPS reslice/slab (plane: axial/coronal/sagittal/stack; mode: slice/mean/mip/minip, slab 1-64) with optional 3D mask contour/fill overlays."""
        return display(evidence.mpr(token, series, plane, line, center, width, slab, mode,
                                    overlay_masks=overlay_masks, overlay_task=overlay_task,
                                    overlay_alpha=overlay_alpha, overlay_series=overlay_series))

    @srv.tool(structured_output=False)
    def cpr(
        token: str,
        series: str,
        points: list[list[float]],
        center: float,
        width: float,
        fov_mm: float = 80.0,
        step_mm: float = 0.8,
        slab: int = 1,
        mode: str = "slice",
        overlay_masks: list[str] | None = None,
        overlay_task: str = "auto",
        overlay_alpha: float = 0.22,
        overlay_series: str = "",
    ) -> list:
        """3D Curved / Oblique Planar Reformation straightening a duct or vessel along 2-16 [slice_number, x, y] control points with optional 3D mask overlays."""
        return display(evidence.cpr(token, series, points, center, width, fov_mm, step_mm, slab, mode,
                                    overlay_masks=overlay_masks, overlay_task=overlay_task,
                                    overlay_alpha=overlay_alpha, overlay_series=overlay_series))

    @srv.tool(structured_output=False)
    def quant(token: str, series: str, number: int, x: int, y: int, w: int, h: int, shape: str = "ellipse") -> dict:
        """Native Modality-LUT ROI statistics (HU/ADC/PDFF/R2*) with IQR/CV homogeneity check before 8-bit windowing."""
        return evidence.quant(token, series, number, x, y, w, h, shape)

    @srv.tool(structured_output=False)
    def quant_3d(token: str, series: str, number: int, x: int, y: int, w: int, h: int, z_span: int = 5, shape: str = "ellipsoid", min_val: float | None = None, max_val: float | None = None) -> dict:
        """3D volumetric ROI (volume_ml/mm3, 3D HU/ADC percentiles & skewness, CT 4-zone necrosis/solid/enhancing sub-compartments)."""
        return evidence.quant_3d(token, series, number, x, y, w, h, z_span, shape, min_val, max_val)

    @srv.tool(structured_output=False)
    def align(token: str, series: str, number: int, x: int, y: int, target_series: str = "") -> dict:
        """3D patient-coordinate crosshair projection to target_series (or all co-registered stacks in same FrameOfReferenceUID)."""
        return evidence.align(token, series, number, x, y, target_series)

    @srv.tool(structured_output=False)
    def register_3d(token: str, fixed_series: str, moving_series: str, number: int, x: int, y: int, mode: str = "rigid", roi_mm: float = 70.0) -> dict:
        """SimpleITK CPU 3D Mattes-MI local breath-hold/motion registration (mode: 'rigid' or deformable 'bspline') across CT/MR phases."""
        return compute3d.register_3d(token, fixed_series, moving_series, number, x, y, mode=mode, roi_mm=roi_mm)

    @srv.tool(structured_output=False)
    def segment_3d(
        token: str,
        series: str,
        seeds: list[list[float]],
        lower: float | None = None,
        upper: float | None = None,
        confidence_multiplier: float = 2.2,
        roi_mm: float = 100.0,
        target_seeds: list[list[float]] | None = None,
        target_lower: float | None = None,
        target_upper: float | None = None,
        save_as: str = "",
        target_save_as: str = "",
        max_radius_mm: list[float] | None = None,
    ) -> dict:
        """SimpleITK CPU 3D connected-seed segmentation, volume_ml, Feret diameter, Maurer 3D surface clearance (mm) & optional mask save_as for frame/mpr overlays."""
        return compute3d.segment_3d(
            token, series, seeds=seeds, lower=lower, upper=upper,
            confidence_multiplier=confidence_multiplier, roi_mm=roi_mm,
            target_seeds=target_seeds, target_lower=target_lower, target_upper=target_upper,
            save_as=save_as, target_save_as=target_save_as, max_radius_mm=max_radius_mm,
        )

    @srv.tool(structured_output=False)
    def body_composition(token: str, series: str, number: int, height_cm: float | None = None) -> dict:
        """CT L3 body composition & sarcopenia/myosteatosis surgical risk screen: torso isolation, visceral/subcutaneous fat (cm2), and paraspinal/psoas muscle attenuation (SMD HU) & index."""
        return compute3d.body_composition(token, series, number, height_cm=height_cm)

    @srv.tool(structured_output=False)
    def vessel_invasion_3d(
        token: str,
        series: str,
        tumor_mask: str = "",
        tumor_seeds: list[list[float]] | None = None,
        tumor_lower: float | None = None,
        tumor_upper: float | None = None,
        vessel_mask: str = "",
        vessel_seeds: list[list[float]] | None = None,
        vessel_lower: float = 115.0,
        vessel_upper: float = 650.0,
        vessel_max_radius_mm: list[float] | None = None,
        tumor_max_radius_mm: list[float] | None = None,
        vessel_type: str = "auto",
        contact_gap_mm: float = 1.5,
        roi_mm: float = 90.0,
    ) -> dict:
        """NCCN 360-degree vascular circumferential contact-angle (0-360 deg), abutment length (mm) & luminal narrowing (%) profiler across CT/MR stacks."""
        return compute3d.vessel_invasion_3d(
            token, series,
            tumor_mask=tumor_mask, tumor_seeds=tumor_seeds, tumor_lower=tumor_lower, tumor_upper=tumor_upper,
            vessel_mask=vessel_mask, vessel_seeds=vessel_seeds, vessel_lower=vessel_lower, vessel_upper=vessel_upper,
            vessel_max_radius_mm=vessel_max_radius_mm, tumor_max_radius_mm=tumor_max_radius_mm,
            vessel_type=vessel_type, contact_gap_mm=contact_gap_mm, roi_mm=roi_mm,
        )

    @srv.tool(structured_output=False)
    def liver_territory_3d(
        token: str,
        series: str,
        plane_points: list[list[float]] | None = None,
        keep_side: str = "left",
        territory_seeds: list[dict] | None = None,
        weight_kg: float | None = None,
        height_cm: float | None = None,
    ) -> dict:
        """3D virtual hepatectomy transection plane FLR% / sFLR% / FLR:BW% calculator & 3D Voronoi vascular perfusion territory volumetry."""
        return compute3d.liver_territory_3d(
            token, series, plane_points=plane_points, keep_side=keep_side,
            territory_seeds=territory_seeds, weight_kg=weight_kg, height_cm=height_cm,
        )

    @srv.tool(structured_output=False)
    def export_3d_scene(
        token: str,
        series: str,
        scene_name: str = "surgical_scene",
        structures: list[str] | None = None,
        tubular_paths: list[dict] | None = None,
        target_pitch_mm: float = 2.2,
        export_stl: bool = False,
        title: str = "三维可交互肝胆胰外科手术规划辅助视图（离线 WebGL）",
        clinical_notes: list[str] | None = None,
    ) -> dict:
        """Export cached 3D organ/vessel/tumor masks & tubular paths into a zero-dependency 360-degree rotatable offline WebGL HTML viewer inside state/scenes/."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", scene_name):
            raise ValueError("scene_name must match [A-Za-z0-9_-]{1,48}")
        scenes_dir = viewer.home() / "scenes"
        scenes_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        out_html = str(scenes_dir / f"{scene_name}.html")
        out_stl = str(scenes_dir / f"{scene_name}.stl") if export_stl else ""
        return compute3d.export_3d_scene(
            token, series, out_html=out_html, structures=structures,
            tubular_paths=tubular_paths, target_pitch_mm=target_pitch_mm,
            out_stl=out_stl, title=title, clinical_notes=clinical_notes,
        )

    @srv.tool(structured_output=False)
    def sr_summary(token: str, study: str = "", offset: int = 0) -> dict:
        """Read-only de-identified DICOM Structured Report (SR) measurements and dose/protocol summary, 10/page."""
        return evidence.sr_summary(token, study, offset)

    @srv.tool(structured_output=False)
    def patient_files() -> dict:
        """List curated files and immutable commit. Never reads uncommitted edits when snapshot is configured."""
        commit, files = snapshot()
        return {"commit": commit, "files": sorted(files)}

    @srv.tool(structured_output=False)
    def patient_text(commit: str, path: str, start: int = 1) -> dict:
        """Read up to 100 numbered lines, one-based. Follow next_line until null."""
        current, files = snapshot()
        if commit != current or path not in files or start < 1:
            raise ValueError("stale version or forbidden file")
        lines = files[path].splitlines()
        chunk = lines[start - 1:start + 99]
        return dict(commit=commit, path=path, start=start, lines=chunk, total=len(lines),
                    next_line=start + len(chunk) if start + len(chunk) <= len(lines) else None)

    @srv.tool(structured_output=False)
    def labs(commit: str, name: str = "", offset: int = 0, panel: str = "", date: str = "", specimen: str = "") -> dict:
        """Read raw lab rows (50/page) with bilingual synonym/comma matching (e.g. 'TBIL,ALB'), optional panel, date prefix, or specimen."""
        current, files = snapshot()
        if commit != current or offset < 0:
            raise ValueError("stale version or invalid offset")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        all_rows = clinical.load_all_labs(files)
        matched = []
        for r in all_rows:
            if name and not clinical.match_test(r["test"], name):
                continue
            if panel and r["panel"] != panel:
                continue
            if date and not r["date"].startswith(date):
                continue
            if specimen and r["specimen"] != specimen:
                continue
            matched.append(dict(
                date=r["date"], sample_time=r["sample_time"], specimen=r["specimen"],
                panel=r["panel"], test=r["test"], unit=r["unit"],
                result_as_recorded=r["result_as_recorded"], ref_range=r["ref_range"],
                flag=r["flag"], x_uln=r["x_uln"], review=r["review"],
                source=r["source"], locator=r["locator"], record=r["record"],
            ))
        return dict(commit=commit, total=len(matched), rows=matched[offset:offset + 50])

    @srv.tool(structured_output=False)
    def labs_overview(commit: str, panel: str = "", query: str = "", date_from: str = "", date_to: str = "", specimen: str = "", abnormal_only: bool = False) -> dict:
        """Full-dataset longitudinal lab flowsheet matrix without 50-row truncation: all timepoints, xULN, deltas/daily slopes, and assay-shift/quality alerts."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        return clinical.labs_overview(files, commit, panel=panel, query=query, date_from=date_from,
                                      date_to=date_to, specimen=specimen, abnormal_only=abnormal_only)

    @srv.tool(structured_output=False)
    def clinical_overview(commit: str, age: float | None = None, sex: str = "", weight_kg: float | None = None, height_cm: float | None = None, as_of: str = "", intervention_date: str = "") -> dict:
        """One-shot deterministic clinical calculator, drug-lab safety rules, post-op multi-drain surveillance & milestone pre/post divergence snapshot."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        return clinical.clinical_overview(files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm, as_of=as_of, intervention_date=intervention_date)

    @srv.tool(structured_output=False)
    def oncology_icu_overview(
        commit: str,
        age: float | None = None,
        sex: str = "",
        weight_kg: float | None = None,
        height_cm: float | None = None,
        ugt1a1_status: str = "",
    ) -> dict:
        """Department-grade HPB Oncology & Surgical ICU engine: AJCC 8th pTNM & RCPath <1mm margin staging, Molecular Tumor Board, BSA/Renal/Hepatic chemo dosing, Biliary Antibiogram bug-drug guard, and KDIGO AKI / SOFA / ISGPS DGE / Glycemic scores."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        return oncology_icu.oncology_icu_overview(
            files, commit, age=age, sex=sex, weight_kg=weight_kg,
            height_cm=height_cm, ugt1a1_status=ugt1a1_status,
        )

    @srv.tool(structured_output=False)
    def perioperative_risk_card(
        commit: str,
        age: float | None = None,
        sex: str = "",
        weight_kg: float | None = None,
        height_cm: float | None = None,
        incision_site: str = "upper_abdominal",
        planned_duration_hours: float = 6.0,
        is_emergency: bool = False,
        preop_spo2_pct: float = 97.0,
    ) -> dict:
        """Standardized Pre-Op Anesthesia, Pulmonary, Cardiac, VTE & ESPEN Nutrition Calculator (ARISCAT PPC, Lee RCRI, Caprini VTE, NRS-2002 & daily kcal/protein targets)."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        return periop.perioperative_risk_card(
            files, commit, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm,
            incision_site=incision_site, planned_duration_hours=planned_duration_hours,
            is_emergency=is_emergency, preop_spo2_pct=preop_spo2_pct,
        )

    @srv.tool(structured_output=False)
    def reconcile_audit(
        commit: str,
        token: str = "",
        age: float | None = None,
        sex: str = "",
    ) -> dict:
        """Executable Six-Principles Reconciliation Audit (check1 conservation, check2 architecture/zero-fallback, check3 tool coverage, check4 deployment parity, check5 empirical ground-truth)."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        enabled_p = plugin_loader.read_plugin_config()["enabled"]
        vm_cfg = os.environ.get("MEDCARE_VM_CONFIG", "")
        return reconcile.run_all_six_checks(
            files, commit, state_dir=viewer.home(), token=token,
            vm_config=vm_cfg if vm_cfg and os.path.isfile(vm_cfg) else None,
            enabled_plugins=enabled_p, age=age, sex=sex,
        )

    @srv.tool(structured_output=False)
    def family_care_pack(
        commit: str,
        age: float | None = None,
        sex: str = "",
        weight_kg: float | None = None,
        height_cm: float | None = None,
        clinic_date: str = "",
    ) -> dict:
        """Generate Family Plain-Language Care Card (16pt HTML), Mobile Tap-to-Log Drain/Vitals Tracker HTML, and RFC 5545 .ics Follow-Up Calendar."""
        current, files = snapshot()
        if commit != current:
            raise ValueError("stale version")
        if "records/labs/results.csv" not in files:
            raise ValueError("missing records/labs/results.csv")
        out_dir = viewer.home() / "family_pack"
        return family.build_family_care_pack(
            files, commit, out_dir, age=age, sex=sex, weight_kg=weight_kg, height_cm=height_cm, clinic_date=clinic_date,
        )

    @srv.tool(structured_output=False)
    def studies(offset: int = 0) -> dict:
        """Local image stacks, 25/page. Copy token and series; dates and labels need verification."""
        return viewer.catalog(offset)

    @srv.tool(structured_output=False)
    def sheet(token: str, series: str, start: int, count: int, center: float | None = None, width: float | None = None) -> list:
        """Render 1-16 consecutive grayscale frames as a labeled grid. Frame numbers are one-based."""
        info, data = viewer.view(token, series, start, count, center, width, True)
        return [rounds.compact(info), Image(data=data, format="png")]

    @srv.tool(structured_output=False)
    def frame(
        token: str,
        series: str,
        number: int,
        center: float | None = None,
        width: float | None = None,
        overlay_masks: list[str] | None = None,
        overlay_task: str = "auto",
        overlay_alpha: float = 0.22,
        overlay_series: str = "",
    ) -> list:
        """Full matrix, 8-bit display (or RGB with optional 3D segmentation mask contour/fill overlays). Cite hash and source frame; not diagnostic pixels."""
        info, data = viewer.view(
            token, series, number, 1, center, width,
            overlay_masks=overlay_masks, overlay_task=overlay_task,
            overlay_alpha=overlay_alpha, overlay_series=overlay_series,
        )
        return [json.dumps(info), Image(data=data, format="png")]

    @srv.tool(structured_output=False)
    def coverage(token: str, series: str) -> dict:
        """Cumulative rendered counts for this index, not model attention or clinical review."""
        return viewer.coverage(token, series)

    @srv.tool(structured_output=False)
    def review_page(run: str, reply: str = "", note: str = "", pause: bool = False) -> list:
        """One reader per run. Empty reply resumes pending page. Read #digit in EACH tile row-major.
        Reply ticket: concatenated digit+decision pairs (no spaces). 0=screened only, 1=focus,
        2=uncertain. Both 1/2 queue full frames. Detail 1/2 requires note. If codes unreadable use ticket:split, never guess.
        Pass pause=true to commit without returning a new image. On split/blocked resume empty. Final JSON counts receipts only."""
        text, data = rounds.step(run, reply, note, pause)
        return [text, Image(data=data, format="png")] if data else [text]

    @srv.tool(structured_output=False)
    def review_status(run: str, offset: int = 0) -> dict:
        """Counts and 25 blocked or unresolved items per page. Not clinical clearance."""
        return rounds.status(run, offset)

    @srv.tool(structured_output=False)
    def mip_3d(
        token: str,
        series: str,
        mode: str = "mip",
        angle_deg: float = 0.0,
        slab_mm: float = 0.0,
        pitch_mm: float = 1.0,
        center: float | None = None,
        width: float | None = None,
    ) -> list:
        """3D Rotational Maximum/Minimum Intensity Projection (3D MRCP cholangiopancreatography, CTA vascular tree, or MinIP intrahepatic bile ducts/airways)."""
        meta, png = compute3d.mip_3d(
            token, series, mode=mode, angle_deg=angle_deg, slab_mm=slab_mm, pitch_mm=pitch_mm, center=center, width=width,
        )
        return [json.dumps(meta, ensure_ascii=False), Image(data=png, format="png")]

    @srv.tool(structured_output=False)
    def xray_chest_abdomen(
        token: str,
        series: str,
        number: int = 1,
        projection: str = "PA",
    ) -> dict:
        """Deterministic 2D Radiograph (DX/CR/XA/Scout) Cardiothoracic Ratio (CTR), Hemithorax Symmetry & Radiopaque Catheter Analyzer."""
        return multimodal.xray_chest_abdomen(token, series, number=number, projection=projection)

    @srv.tool(structured_output=False)
    def longitudinal_recist_3d(
        token_t0: str,
        series_t0: str,
        seed_t0: list[float],
        lower: float,
        upper: float,
        token_t1: str = "",
        series_t1: str = "",
        seed_t1: list[float] | None = None,
        days_elapsed: float = 0.0,
        max_radius_mm: float = 30.0,
        roi_mm: float = 80.0,
    ) -> dict:
        """Automated baseline vs follow-up 3D registration-linked target lesion tracking (RECIST 1.1 diameter % change, 3D volume % change, & Schwartz TVDT)."""
        return compute3d.longitudinal_recist_3d(
            token_t0, series_t0, seed_t0, lower, upper,
            token_t1=token_t1, series_t1=series_t1, seed_t1=seed_t1,
            days_elapsed=days_elapsed, max_radius_mm=max_radius_mm, roi_mm=roi_mm,
        )

    @srv.tool(structured_output=False)
    def enhancement_and_radiomics_3d(
        token: str,
        reference_series: str,
        target_point: list[float],
        lesion_mask: str = "",
        sphere_radius_mm: float = 6.0,
        parenchyma_point: list[float] | None = None,
        phases: list[dict] | None = None,
        registration_mode: str = "rigid",
    ) -> dict:
        """Compute IBSI-aligned 3D morphological/first-order/GLCM radiomics AND 3D registration-linked Multi-Phase Time-Intensity Curve (TIC)."""
        return radiomics.enhancement_and_radiomics_3d(
            token, reference_series, target_point, lesion_mask=lesion_mask,
            sphere_radius_mm=sphere_radius_mm, parenchyma_point=parenchyma_point,
            phases=phases, registration_mode=registration_mode,
        )

    @srv.tool(structured_output=False)
    def ensemble_uncertainty_3d(
        token: str,
        series: str,
        mask_names: list[str],
        cross_series_masks: list[dict] | None = None,
        save_prefix: str = "ensemble",
    ) -> dict:
        """Compute multi-model & cross-modality (CT+MR) voxel-wise consensus core, uncertain surgical margin halo, pairwise Dice & HD95 (mm)."""
        return compute3d.ensemble_uncertainty_3d(
            token, series, mask_names=mask_names, cross_series_masks=cross_series_masks, save_prefix=save_prefix,
        )

    @srv.tool(structured_output=False)
    def export_dicom_seg(
        token: str,
        series: str,
        structures: list[str],
        overlay_task: str = "auto",
        series_description: str = "MedCare 3D Segmentation",
    ) -> dict:
        """Export one or more 3D masks aligned to `series` as a standard multi-frame binary DICOM-SEG (.dcm) file for PACS / OHIF / 3D Slicer."""
        return dicom_seg.export_dicom_seg(
            token, series, structures=structures, overlay_task=overlay_task, series_description=series_description,
        )

    plugin_loader.load_enabled_plugins(srv)
    return srv


def __getattr__(name: str):
    if name == "mcp":
        return build_mcp_server()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main():
    if os.environ.get("_MEDCARE_MCP_CONFIG_PROBE") == "1":
        _emit_config_probe()
        return
    os.umask(0o077)
    build_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
