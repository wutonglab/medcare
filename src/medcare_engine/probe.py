"""MCP transport verification probe (validates 36 VM-Core tools by default, plus any enabled plugin tools)."""
import asyncio, base64, io, json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image
from . import plugin_loader

CORE_TOOLS = set(
    "patient_files patient_text labs labs_overview clinical_overview oncology_icu_overview "
    "perioperative_risk_card reconcile_audit family_care_pack "
    "studies sheet frame coverage review_page review_status "
    "locate roi spatial mpr cpr mip_3d xray_chest_abdomen "
    "quant quant_3d align register_3d segment_3d longitudinal_recist_3d "
    "enhancement_and_radiomics_3d ensemble_uncertainty_3d export_dicom_seg body_composition "
    "vessel_invasion_3d liver_territory_3d export_3d_scene sr_summary".split()
)
TOOLS = CORE_TOOLS


async def probe(config, expected=None, server_name=None, expected_plugins=None):
    servers = config["mcpServers"]
    name = server_name or next(iter(servers))
    spec = servers[name]
    params = StdioServerParameters(**spec)

    if expected_plugins is None:
        env_p = (spec.get("env") or {}).get("MEDCARE_PLUGINS", "").strip()
        if env_p and env_p.lower() not in ("none", "off", "0"):
            expected_plugins = [x.strip() for x in env_p.split(",") if x.strip()]
        else:
            home_dir = (spec.get("env") or {}).get("MEDCARE_HOME", "").strip()
            if home_dir:
                from pathlib import Path
                pf = Path(home_dir) / "plugins.json"
                if pf.is_file():
                    expected_plugins = json.loads(pf.read_text(encoding="utf-8")).get("enabled", [])
            if expected_plugins is None:
                expected_plugins = []

    avail_plugins = plugin_loader.discover_plugins()
    want_tools = set(CORE_TOOLS)
    for pname in expected_plugins:
        if pname in avail_plugins:
            want_tools.update(avail_plugins[pname].get("tools", []))

    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        found = {t.name for t in (await session.list_tools()).tools}
        if expected_plugins:
            if found != want_tools:
                raise RuntimeError(f"tool list mismatch: missing={want_tools - found} extra={found - want_tools}")
        else:
            if not CORE_TOOLS.issubset(found):
                raise RuntimeError(f"missing core VM tools: {CORE_TOOLS - found}")
            extra = found - CORE_TOOLS
            known_plugin_tools = {t for p in avail_plugins.values() for t in p.get("tools", [])}
            if extra and not extra.issubset(known_plugin_tools):
                raise RuntimeError(f"unexpected tools exposed: {extra - known_plugin_tools}")

        async def read(tool_name, **args):
            out = await session.call_tool(tool_name, args)
            if out.isError:
                raise RuntimeError(tool_name + " failed: " + str(out.content)[:200])
            return json.loads(out.content[0].text)

        files = await read("patient_files")
        commit = files["commit"]
        if expected and commit != expected:
            raise RuntimeError(f"version mismatch: expected {expected}, got {commit}")
        await read("patient_text", commit=commit, path="records/timeline.md")
        labs = await read("labs", commit=commit)
        lov = await read("labs_overview", commit=commit)
        cov = await read("clinical_overview", commit=commit)
        onc = await read("oncology_icu_overview", commit=commit)
        prc = await read("perioperative_risk_card", commit=commit)
        rec = await read("reconcile_audit", commit=commit)
        if (lov["total_rows"] != labs["total"] or cov["lab_summary"]["total_rows"] != labs["total"]
                or onc["commit"] != commit or prc["commit"] != commit or rec["records_commit"] != commit):
            raise RuntimeError("overview / risk_card / reconcile_audit mismatch")
        studies = await read("studies")
        png_ok = False
        if studies["total"] > 0:
            first = studies["series"][0]
            out = await session.call_tool("frame", {"token": studies["token"], "series": first["series"], "number": 1})
            if out.isError or len(out.content) != 2 or out.content[1].type != "image":
                raise RuntimeError("first frame unavailable")
            with Image.open(io.BytesIO(base64.b64decode(out.content[1].data))) as im:
                if im.format != "PNG":
                    raise RuntimeError("PNG required")
                im.verify()
            png_ok = True
            if commit == "synthetic":
                args = dict(token=studies["token"], series=first["series"])
                candidates = await read("locate", token=studies["token"], series_number=1, image_number=2)
                coords = await read("spatial", **args, number=2, x=6, y=4)
                coords_3d = await read("spatial", **args, number=1, x=6, y=4, x2=6, y2=4, number2=4)
                if candidates["total"] != 1 or coords["patient_mm"] != [3, 4, 1] or coords_3d["distance_mm"] != 3.0:
                    raise RuntimeError("unexpected synthetic geometry")
                for tool, opts in [("roi", dict(number=2, x=0, y=0, w=16, h=16)),
                                   ("mpr", dict(plane="coronal", line=3, center=120, width=200)),
                                   ("mpr", dict(plane="axial", line=1, center=120, width=200)),
                                   ("mpr", dict(plane="stack", line=1, center=120, width=200, slab=3, mode="mip")),
                                   ("cpr", dict(points=[[1, 10, 10], [4, 20, 20]], center=120, width=200, fov_mm=20.0, step_mm=1.0))]:
                    out = await session.call_tool(tool, dict(args, **opts))
                    if out.isError or out.content[1].type != "image":
                        raise RuntimeError(tool + " failed")
                    Image.open(io.BytesIO(base64.b64decode(out.content[1].data))).verify()
                q = await read("quant", **args, number=2, x=0, y=0, w=4, h=4, shape="rect")
                q3 = await read("quant_3d", **args, number=2, x=0, y=0, w=4, h=4, z_span=3, shape="box")
                al = await read("align", **args, number=2, x=6, y=4, target_series=first["series"])
                reg = await read("register_3d", token=studies["token"], fixed_series=first["series"], moving_series=first["series"], number=2, x=12, y=12, roi_mm=60.0)
                seg = await read("segment_3d", **args, seeds=[[2, 12, 12]], lower=0.0, upper=10000.0, roi_mm=40.0, save_as="liver")
                vinv = await read("vessel_invasion_3d", **args, tumor_mask="liver", vessel_seeds=[[2, 12, 12]], vessel_lower=0.0, vessel_upper=10000.0, roi_mm=40.0)
                lter = await read("liver_territory_3d", **args, territory_seeds=[{"name": "t1", "point": [2, 10, 10]}, {"name": "t2", "point": [2, 20, 20]}])
                sc3d = await read("export_3d_scene", **args, scene_name="probe_synth", structures=["liver"], target_pitch_mm=3.0)
                bc = await read("body_composition", **args, number=2, height_cm=165.0)
                sr = await read("sr_summary", token=studies["token"])
                sh_out = await session.call_tool("sheet", dict(args, start=1, count=2))
                cov_img = await read("coverage", **args)
                rp_out = await session.call_tool("review_page", {"run": "probe-run", "pause": True})
                rs = await read("review_status", run="probe-run")
                fcp = await read("family_care_pack", commit=commit)
                mip_out = await session.call_tool("mip_3d", dict(args, mode="mip", angle_deg=15.0))
                xr = await read("xray_chest_abdomen", **args, number=2)
                lrec = await read("longitudinal_recist_3d", token_t0=studies["token"], series_t0=first["series"], seed_t0=[2, 12, 12], lower=0.0, upper=10000.0, series_t1=first["series"], days_elapsed=30.0)
                await read("segment_3d", **args, seeds=[[2, 12, 12]], lower=0.0, upper=10000.0, roi_mm=40.0, save_as="liver_m2")
                erad = await read("enhancement_and_radiomics_3d", token=studies["token"], reference_series=first["series"], target_point=[2, 12, 12], lesion_mask="liver", phases=[{"name": "p1", "series": first["series"]}])
                eunc = await read("ensemble_uncertainty_3d", **args, mask_names=["liver", "liver_m2"])
                dseg = await read("export_dicom_seg", **args, structures=["liver"])
                if (q["pixels"] != 16 or q3["voxels"] != 48 or al["match"]["number"] != 2
                        or not reg["moving_registered"]["in_bounds"] or seg["primary_structure"]["voxels"] < 1
                        or vinv["profiled_slices_count"] < 1 or len(lter["voronoi_vascular_territories"]) != 2
                        or sc3d["total_triangles"] < 4 or sh_out.isError or cov_img["total"] < 1
                        or rp_out.isError or rs["total"] < 1 or fcp["commit"] != commit
                        or mip_out.isError or xr["matrix"][0] < 1 or lrec["baseline"]["volume_ml"] <= 0
                        or erad["radiomics_3d"]["shape_3d"]["voxels"] < 1 or eunc["models_count"] != 2
                        or dseg["segments_count"] < 1
                        or bc["torso_cross_section_cm2"] <= 0 or sr["total"] < 0):
                    raise RuntimeError("unexpected synthetic full-36-tool probe output")
        gpu_probe = None
        if "gpu_status" in found:
            gpu_probe = await read("gpu_status")
        return dict(
            commit=commit,
            core_tools=len(CORE_TOOLS),
            tools=len(found),
            plugins_active=sorted(found - CORE_TOOLS),
            gpu_plugin=gpu_probe,
            files=len(files["files"]),
            labs=labs["total"],
            tracks=lov["total_tracks"],
            series=studies["total"],
            sr=studies.get("sr_count", 0),
            png=png_ok,
        )
