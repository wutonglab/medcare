"""Declarative CPU-first & optional GPU specialty model pack registry, case inspector, and hardware-fit recommender."""
import csv, datetime, io, json, os, platform, re, shutil, subprocess, tempfile
from pathlib import Path
import pydicom
from . import profiles, sync
from .viewer import ENGINE_ROOT

CATALOG_SCHEMA = "medcare-packs-catalog.v1"
STATE_SCHEMA = "medcare-packs-state.v1"
PACKS_STATE_FILENAME = "packs.json"
REQUIRED_PACK_IDS = (
    "core-cpu",
    "voice-clinic-cpu",
    "research-rag-cpu",
    "hepatobiliary-gpu",
    "spine-mri-gpu",
    "dental-cbct-gpu",
    "general-multimodal-gpu",
)
PACK_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,47}\Z")
VALID_TIERS = ("cpu", "gpu")
VALID_HARDWARE_TIERS = ("auto", "cpu", "gpu-16g", "gpu-24g", "uma-128g")
HARDWARE_RANK = {"cpu": 0, "gpu-16g": 1, "gpu-24g": 2, "uma-128g": 3}
VALID_LICENSE_CLASSES = (
    "commercial_ok",
    "attribution_required",
    "lgpl_subprocess",
    "non_commercial_research_only",
    "gated_terms_required",
)
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
RESEARCH_EXTS = {".bib", ".ris", ".nbib"}
SHARED_MODEL_ROOT_EXAMPLE = "/mnt/models/medcare"

_TEMPLATE_MARKERS = ("example-slip-01", "example-note", "示例部位", "待匹配光盘或只读到报告")
_SPECIALTY_ALIASES = {
    "hepatobiliary": "hepatobiliary", "hpb": "hepatobiliary", "liver": "hepatobiliary",
    "pancreas": "hepatobiliary", "biliary": "hepatobiliary", "abdomen": "hepatobiliary", "abdominal": "hepatobiliary",
    "spine": "spine", "spinal": "spine", "orthopedics": "spine", "neurosurgery": "spine",
    "dental": "dental", "stomatology": "dental", "cbct": "dental", "opg": "dental",
    "oral": "dental", "maxillofacial": "dental", "craniofacial": "dental",
    "voice": "voice", "audio": "voice", "asr": "voice", "outpatient": "voice", "consultation-asr": "voice",
    "research": "research", "rag": "research", "literature": "research", "biostatistics": "research", "radiomics": "research",
    "general": "general", "multimodal": "general",
}
_SPECIALTY_KEYWORDS = {
    "hepatobiliary": (
        "hepat", "liver", "biliary", "bile", "cholang", "gallbladder", "pancrea", "pdac", "ipmn",
        "mrcp", "portal vein", "couinaud", "abdomen", "abdominal", "whipple", "pivka", "ca19-9",
        "肝", "胆", "胰", "门静脉", "胆管", "胆囊", "壶腹", "黄疸", "上腹", "全腹", "腹部",
    ),
    "spine": (
        "spine", "spinal", "cervical", "thoracic", "lumbar", "sacral", "vertebr", "intervertebral",
        "disc", "pfirrmann", "modic", "stenosis", "listhesis", "spondyl", "c-spine", "t-spine", "l-spine",
        "l4-l5", "l5-s1", "脊柱", "颈椎", "胸椎", "腰椎", "骶椎", "椎间盘", "椎体", "椎管", "髓核", "脊髓", "滑脱",
    ),
    "dental": (
        "cbct", "dental", "tooth", "teeth", "mandib", "maxill", "orthopantomogram", "panoramic", "opg",
        "periapical", "periodont", "implant", "alveolar", "craniofacial", "toothfairy",
        "口腔", "牙", "颌", "下颌", "上颌", "全景", "曲面断层", "根尖", "种植", "智齿", "阻生",
    ),
    "research": (
        "pubmed", "pmid", "medcpt", "clinicaltrials", "nct0", "kaplan-meier", "lifelines",
        "tableone", "pyradiomics", "cohort", "meta-analysis", "systematic review",
        "文献", "队列", "生存分析", "临床研究",
    ),
}


def _catalog_path() -> Path:
    local = Path(__file__).resolve().parent / "packs_catalog.json"
    if local.is_file():
        return local
    return ENGINE_ROOT / "src/medcare_engine/packs_catalog.json"


def _pack_noncommercial_models(pack: dict) -> list[dict]:
    return [m for m in pack.get("models", []) if m.get("license_classification") == "non_commercial_research_only"]


def validate_catalog_data(data: dict) -> dict:
    if not isinstance(data, dict) or data.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"invalid packs catalog schema (expected {CATALOG_SCHEMA!r})")
    raw_packs = data.get("packs")
    if not isinstance(raw_packs, list) or not raw_packs:
        raise ValueError("packs catalog 'packs' must be a non-empty list")
    seen: set[str] = set()
    validated: list[dict] = []
    for item in raw_packs:
        if not isinstance(item, dict):
            raise ValueError("pack entry must be an object")
        pid = str(item.get("id") or "").strip()
        if not PACK_ID_RE.fullmatch(pid):
            raise ValueError(f"invalid pack id: {pid!r}")
        if pid in seen:
            raise ValueError(f"duplicate pack id: {pid!r}")
        seen.add(pid)
        tier = item.get("tier")
        if tier not in VALID_TIERS:
            raise ValueError(f"pack {pid!r} invalid tier {tier!r}")
        min_hw = item.get("min_hardware_tier")
        if min_hw not in HARDWARE_RANK:
            raise ValueError(f"pack {pid!r} invalid min_hardware_tier {min_hw!r}")
        lic = item.get("license_classification")
        if lic not in VALID_LICENSE_CLASSES:
            raise ValueError(f"pack {pid!r} invalid license_classification {lic!r}")
        for num_key in ("disk_gb", "ram_peak_gib", "vram_peak_gib", "uma_peak_gib"):
            val = item.get(num_key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                raise ValueError(f"pack {pid!r} invalid {num_key}: {val!r}")
        if tier == "cpu" and (float(item["vram_peak_gib"]) != 0.0 or min_hw != "cpu"):
            raise ValueError(f"cpu pack {pid!r} must have 0 VRAM and min_hardware_tier='cpu'")
        specs = item.get("specialties")
        mods = item.get("modalities")
        models = item.get("models")
        if not isinstance(specs, list) or not specs or any(not isinstance(s, str) or not s.strip() for s in specs):
            raise ValueError(f"pack {pid!r} must declare non-empty specialties")
        if not isinstance(mods, list) or not mods or any(not isinstance(m, str) or not m.strip() for m in mods):
            raise ValueError(f"pack {pid!r} must declare non-empty modalities")
        if not isinstance(models, list) or not models:
            raise ValueError(f"pack {pid!r} must declare non-empty models")
        for m in models:
            if not isinstance(m, dict) or not m.get("model_id") or not m.get("pinned_revision") or not m.get("spdx_license"):
                raise ValueError(f"pack {pid!r} contains incomplete model entry: {m!r}")
            if m.get("license_classification") not in VALID_LICENSE_CLASSES:
                raise ValueError(f"model {m.get('model_id')!r} has invalid license_classification")
            if m.get("min_hardware_tier", min_hw) not in HARDWARE_RANK:
                raise ValueError(f"model {m.get('model_id')!r} has invalid min_hardware_tier")
        nc_models = _pack_noncommercial_models(item)
        has_nc = (lic == "non_commercial_research_only") or bool(nc_models)
        enriched = dict(
            item,
            contains_noncommercial=has_nc,
            noncommercial_models=[m["model_id"] for m in nc_models],
        )
        validated.append(enriched)
    missing = [req for req in REQUIRED_PACK_IDS if req not in seen]
    if missing:
        raise ValueError(f"packs catalog missing required verified packs: {missing}")
    return {
        "schema": CATALOG_SCHEMA,
        "shared_model_root_example": str(data.get("shared_model_root_example") or SHARED_MODEL_ROOT_EXAMPLE),
        "packs": validated,
    }


def load_catalog() -> dict:
    raw = json.loads(_catalog_path().read_text(encoding="utf-8"))
    return validate_catalog_data(raw)


def normalize_specialty(specialty: str | None) -> str | None:
    if specialty is None or str(specialty).strip() == "":
        return None
    key = str(specialty).strip().lower().replace("_", "-")
    if key not in _SPECIALTY_ALIASES:
        raise ValueError(f"unsupported specialty {specialty!r}; choose from {sorted(set(_SPECIALTY_ALIASES.values()))}")
    return _SPECIALTY_ALIASES[key]


def validate_model_root(model_root: str | Path | None) -> str | None:
    if model_root is None or model_root == "":
        return None
    raw_s = str(model_root)
    if not raw_s.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_s) or "\\" in raw_s:
        raise ValueError(f"invalid --model-root path: {model_root!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden in --model-root: {model_root!r}")
    if p.is_symlink():
        raise ValueError(f"symlink forbidden for --model-root: {model_root!r}")
    for anc in list(p.parents)[:-2]:
        if anc.is_symlink():
            raise ValueError(f"symlink component forbidden in --model-root: {anc}")
    resolved = p.resolve(strict=False)
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"--model-root directory does not exist: {model_root!r}")
    if resolved == Path("/") or any(resolved == Path(sys_p) or resolved.is_relative_to(Path(sys_p)) for sys_p in ("/proc", "/sys", "/dev")):
        raise ValueError(f"unsafe system directory for --model-root: {resolved}")
    if resolved == ENGINE_ROOT or resolved.is_relative_to(ENGINE_ROOT):
        raise ValueError("--model-root must reside outside the medcare engine repository")
    if not os.access(resolved, os.R_OK | os.X_OK):
        raise ValueError(f"--model-root directory is not readable: {resolved}")
    return str(resolved)


def _resolve_case_state_dir(case_dir: str | Path, profile: str | None = None) -> tuple[Path, str | None, Path, Path]:
    repo_dir = sync.patient_root(case_dir)
    if repo_dir == ENGINE_ROOT or repo_dir.is_relative_to(ENGINE_ROOT):
        raise ValueError("patient workspace must reside outside the medcare program repository")
    eff_prof, pdir = profiles.resolve_profile(repo_dir, profile)
    state_dir = profiles.default_state_dir(repo_dir, eff_prof, pdir)
    return repo_dir, eff_prof, pdir, state_dir


def read_packs_state(case_dir: str | Path, profile: str | None = None) -> dict:
    _, eff_prof, _, state_dir = _resolve_case_state_dir(case_dir, profile)
    sf = state_dir / PACKS_STATE_FILENAME
    if sf.is_symlink():
        raise ValueError(f"symlink forbidden: {sf}")
    enabled = ["core-cpu"]
    configs: dict[str, dict] = {}
    if sf.is_file():
        st = json.loads(sf.read_text(encoding="utf-8"))
        for pid in st.get("enabled_packs", []):
            if isinstance(pid, str) and PACK_ID_RE.fullmatch(pid) and pid not in enabled:
                enabled.append(pid)
        for k, v in (st.get("pack_configs") or {}).items():
            if isinstance(v, dict):
                configs[str(k)] = dict(v)
    return {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "state_file": str(sf),
        "enabled_packs": enabled,
        "pack_configs": configs,
    }


def list_packs(tier: str = "all", case_dir: str | Path | None = None, profile: str | None = None) -> dict:
    if tier not in ("cpu", "gpu", "all"):
        raise ValueError(f"unsupported tier {tier!r}; expected cpu|gpu|all")
    cat = load_catalog()
    enabled_set = {"core-cpu"}
    eff_prof = None
    if case_dir:
        st = read_packs_state(case_dir, profile=profile)
        enabled_set = set(st["enabled_packs"])
        eff_prof = st["profile"]
    items = [
        dict(pk, enabled=(pk["id"] in enabled_set))
        for pk in cat["packs"]
        if tier == "all" or pk["tier"] == tier
    ]
    out = {
        "schema": cat["schema"],
        "tier_filter": tier,
        "count": len(items),
        "shared_model_root_example": cat["shared_model_root_example"],
        "packs": items,
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def inspect_pack(pack_id: str) -> dict:
    pid = str(pack_id or "").strip()
    cat = load_catalog()
    for pk in cat["packs"]:
        if pk["id"] == pid:
            return dict(pk, shared_model_root_example=cat["shared_model_root_example"])
    valid = [p["id"] for p in cat["packs"]]
    raise ValueError(f"unknown pack {pack_id!r}; available packs: {valid}")


def detect_hardware_tier() -> dict:
    env_hw = os.environ.get("MEDCARE_HARDWARE_TIER", "").strip().lower()
    if env_hw and env_hw in HARDWARE_RANK:
        return {"detected_tier": env_hw, "source": "MEDCARE_HARDWARE_TIER"}
    ram_gib = None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    ram_gib = round(int(parts[1]) / (1024 * 1024), 2)
                break
    has_nv = Path("/dev/nvidiactl").exists() or Path("/proc/driver/nvidia/gpus").is_dir()
    if has_nv:
        if platform.machine() == "aarch64" and (ram_gib or 0.0) >= 96.0:
            return {"detected_tier": "uma-128g", "source": "aarch64_unified_memory", "host_ram_gib": ram_gib}
        nv_smi = shutil.which("nvidia-smi")
        if nv_smi:
            try:
                out = subprocess.check_output(
                    [nv_smi, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                    timeout=3, stderr=subprocess.DEVNULL,
                ).decode("utf-8", errors="ignore").strip()
                vals = [float(x.strip()) for x in out.splitlines() if x.strip().replace(".", "", 1).isdigit()]
                if vals:
                    max_gib = max(vals) / 1024.0
                    if max_gib >= 90.0:
                        return {"detected_tier": "uma-128g", "source": "nvidia-smi", "gpu_mem_gib": round(max_gib, 2)}
                    if max_gib >= 21.0:
                        return {"detected_tier": "gpu-24g", "source": "nvidia-smi", "gpu_mem_gib": round(max_gib, 2)}
                    if max_gib >= 14.0:
                        return {"detected_tier": "gpu-16g", "source": "nvidia-smi", "gpu_mem_gib": round(max_gib, 2)}
            except Exception:
                pass
    return {"detected_tier": "cpu", "source": "cpu_default", "host_ram_gib": ram_gib}


def _collect_index_signals(idx_data, modalities: set[str], text_blobs: list[str]) -> None:
    if isinstance(idx_data, dict):
        for m in idx_data.get("modalities") or []:
            if isinstance(m, str) and m.strip():
                modalities.add(m.strip().upper())
        for key in ("catalog", "series", "studies", "items"):
            sub = idx_data.get(key)
            if isinstance(sub, dict):
                for v in sub.values():
                    _collect_index_signals(v, modalities, text_blobs)
            elif isinstance(sub, list):
                for v in sub:
                    _collect_index_signals(v, modalities, text_blobs)
        for mod_k in ("modality", "Modality"):
            mv = idx_data.get(mod_k)
            if isinstance(mv, str) and mv.strip():
                modalities.add(mv.strip().upper())
        for txt_k in ("description", "SeriesDescription", "StudyDescription", "body_part", "BodyPartExamined", "region", "protocol", "specialty"):
            tv = idx_data.get(txt_k)
            if isinstance(tv, str) and tv.strip():
                text_blobs.append(tv.strip())
    elif isinstance(idx_data, list):
        for item in idx_data:
            _collect_index_signals(item, modalities, text_blobs)


def inspect_case(case_dir: str | Path, profile: str | None = None) -> dict:
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    for sub in ("records", "imaging", "inbox", "raw"):
        profiles.assert_no_symlinks_in_relpath(pdir, sub)

    modalities: set[str] = set()
    specialties: set[str] = set()
    text_blobs: list[str] = []
    audio_files = 0
    research_files = 0
    dicom_files = 0

    # 1. Inspect state/imaging_index.json and state/catalog.json
    for idx_name in ("imaging_index.json", "catalog.json"):
        idx_p = state_dir / idx_name
        if idx_p.is_symlink():
            raise ValueError(f"symlink forbidden: {idx_p}")
        if idx_p.is_file():
            try:
                _collect_index_signals(json.loads(idx_p.read_text(encoding="utf-8")), modalities, text_blobs)
            except Exception:
                pass

    # 2. Inspect raw/ studies, folder names, audio files, and sample DICOM headers
    raw_dir = pdir / "raw"
    sampled_dcm = 0
    if raw_dir.is_dir():
        for entry in sorted(raw_dir.rglob("*")):
            if entry.is_symlink():
                raise ValueError(f"symlink forbidden in patient raw path: {entry}")
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                text_blobs.append(entry.name)
                continue
            ext = entry.suffix.lower()
            text_blobs.append(entry.stem)
            if ext in AUDIO_EXTS:
                audio_files += 1
            elif ext in (".dcm", ".dicom") or entry.name == "DICOMDIR":
                dicom_files += 1
                if ext in (".dcm", ".dicom") and sampled_dcm < 8:
                    sampled_dcm += 1
                    try:
                        ds = pydicom.dcmread(str(entry), stop_before_pixels=True, force=False)
                        mod = str(ds.get("Modality") or "").strip().upper()
                        if mod:
                            modalities.add(mod)
                        for tag in ("BodyPartExamined", "StudyDescription", "SeriesDescription", "ProtocolName"):
                            val = str(ds.get(tag) or "").strip()
                            if val:
                                text_blobs.append(val)
                    except Exception:
                        pass

    # 3. Inspect inbox/ and state/drafts/ for clinic audio, research bibs, and note text
    for scan_sub in (pdir / "inbox", state_dir / "drafts"):
        if scan_sub.is_dir() and not scan_sub.is_symlink():
            for f in sorted(scan_sub.rglob("*")):
                if f.is_symlink():
                    raise ValueError(f"symlink forbidden in patient workspace: {f}")
                if not f.is_file() or f.name.startswith("."):
                    continue
                ext = f.suffix.lower()
                text_blobs.append(f.stem)
                if ext in AUDIO_EXTS:
                    audio_files += 1
                elif ext in RESEARCH_EXTS:
                    research_files += 1
                elif ext in (".txt", ".md", ".csv") and f.stat().st_size <= 256_000:
                    text_blobs.append(f.read_text(encoding="utf-8", errors="ignore"))

    # 4. Inspect records/ and imaging/ structured files (ignoring scaffold placeholders)
    idx_csv = pdir / "imaging/index.csv"
    if idx_csv.is_file():
        raw_csv = idx_csv.read_text(encoding="utf-8", errors="ignore")
        for row in csv.DictReader(io.StringIO(raw_csv)):
            line_join = " ".join(str(v or "") for v in row.values())
            if any(m in line_join for m in _TEMPLATE_MARKERS):
                continue
            mod = str(row.get("modality") or "").strip().upper()
            if mod:
                modalities.add(mod)
            text_blobs.append(line_join)

    for rel_doc in ("records/timeline.md", "imaging/reports.md", "records/events.csv", "records/exams.csv", "records/labs/results.csv", "records/pathology.csv"):
        doc_p = pdir / rel_doc
        if doc_p.is_file() and doc_p.stat().st_size <= 512_000:
            for ln in doc_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if any(m in ln for m in _TEMPLATE_MARKERS) or "待录入" in ln:
                    continue
                if rel_doc.endswith(".csv") and ln.startswith(("date,", "drug_name,", "report_id,")):
                    continue
                text_blobs.append(ln)

    corpus = "\n".join(text_blobs).lower()
    if audio_files > 0:
        modalities.add("AUDIO")
        specialties.add("voice")
    if research_files > 0:
        specialties.add("research")
    if "cbct" in corpus:
        modalities.add("CBCT")
    if "opg" in corpus or "orthopantomogram" in corpus or "曲面断层" in corpus or "全景片" in corpus:
        modalities.add("OPG")
    if modalities & {"PX", "IO", "CBCT", "OPG"}:
        specialties.add("dental")

    for spec_name, kw_list in _SPECIALTY_KEYWORDS.items():
        if any(kw in corpus for kw in kw_list):
            specialties.add(spec_name)

    return {
        "case_dir": str(repo_dir),
        "profile": eff_prof,
        "resolved_profile_dir": str(pdir),
        "state_dir": str(state_dir),
        "detected_modalities": sorted(modalities),
        "detected_specialties": sorted(specialties),
        "audio_files_count": audio_files,
        "research_files_count": research_files,
        "dicom_files_sampled": dicom_files,
    }


def _scaled_models_for_hardware(pack: dict, eff_hw: str) -> list[dict]:
    hw_r = HARDWARE_RANK[eff_hw]
    out = []
    for m in pack["models"]:
        m_hw = m.get("min_hardware_tier", pack["min_hardware_tier"])
        fits = hw_r >= HARDWARE_RANK[m_hw]
        out.append({
            "model_id": m["model_id"],
            "pinned_revision": m["pinned_revision"],
            "spdx_license": m["spdx_license"],
            "license_classification": m["license_classification"],
            "peak_mem_gib": m["peak_mem_gib"],
            "min_hardware_tier": m_hw,
            "optional": bool(m.get("optional", False)),
            "hardware_fit": fits,
        })
    return out


def _build_enable_cmd(case_placeholder: str, pack_id: str, profile: str | None, needs_nc: bool) -> str:
    parts = ["./bin/medcare", "pack", "enable", case_placeholder, pack_id]
    if profile:
        parts.extend(["--profile", profile])
    if needs_nc:
        parts.append("--allow-noncommercial")
    return " ".join(parts)


def recommend_packs(
    case_dir: str | Path | None = None,
    *,
    profile: str | None = None,
    hardware: str = "auto",
    specialty: str | None = None,
    allow_noncommercial: bool = False,
) -> dict:
    if hardware not in VALID_HARDWARE_TIERS:
        raise ValueError(f"unsupported --hardware {hardware!r}; expected one of {VALID_HARDWARE_TIERS}")
    norm_spec = normalize_specialty(specialty)
    hw_probe = detect_hardware_tier() if hardware == "auto" else {"detected_tier": hardware, "source": "explicit"}
    eff_hw = hw_probe["detected_tier"]
    hw_rank = HARDWARE_RANK[eff_hw]

    inspection = inspect_case(case_dir, profile=profile) if case_dir else None
    eff_prof = inspection["profile"] if inspection else (profiles.effective_selector(profile))
    enabled_now = set(read_packs_state(case_dir, profile=profile)["enabled_packs"]) if case_dir else {"core-cpu"}
    case_arg = inspection["case_dir"] if inspection else "<case_dir>"

    active_specs = set(inspection["detected_specialties"]) if inspection else set()
    active_mods = set(inspection["detected_modalities"]) if inspection else set()
    if norm_spec:
        active_specs.add(norm_spec)

    cat = load_catalog()
    by_id = {p["id"]: p for p in cat["packs"]}
    matched: list[tuple[str, list[str]]] = [
        ("core-cpu", ["Built-in pure-CPU deterministic clinical, 16-bit DICOM & check1..check6 foundation (0 GPU)"]),
    ]
    if "voice" in active_specs or "AUDIO" in active_mods:
        matched.append(("voice-clinic-cpu", ["Clinic consultation audio (.mp3/.wav/.m4a/.flac/.ogg) or voice specialty detected"]))
    if "research" in active_specs:
        matched.append(("research-rag-cpu", ["Clinical literature RAG, PubMed/MedCPT, or cohort biostatistics workflow detected"]))
    if "hepatobiliary" in active_specs:
        matched.append(("hepatobiliary-gpu", ["Hepatobiliary/pancreatic/abdominal CT/MR surgical & Couinaud FLR% workflow matched"]))
    if "spine" in active_specs:
        matched.append(("spine-mri-gpu", ["Spine MRI/CT multi-structure segmentation & degenerative grading workflow matched"]))
    if "dental" in active_specs or (active_mods & {"CBCT", "OPG", "PX", "IO"}):
        matched.append(("dental-cbct-gpu", ["Dental/craniofacial 3D CBCT or OPG dentition & mandibular canal (IAN) workflow matched"]))

    has_imaging = bool(active_mods & {"CT", "MR", "US", "DX", "CR", "CBCT", "OPG", "PX", "IO"})
    if "general" in active_specs or has_imaging or (not active_specs and hw_rank >= 1):
        matched.append((
            "general-multimodal-gpu",
            [f"Universal promptable segmentation & multimodal triage scaled to {eff_hw}"],
        ))

    recommended: list[dict] = []
    optional_gpu_upgrades: list[dict] = []
    for pid, reasons in matched:
        pk = by_id[pid]
        fits_hw = hw_rank >= HARDWARE_RANK[pk["min_hardware_tier"]]
        has_nc = pk["contains_noncommercial"]
        lic_warn = None
        if has_nc:
            lic_warn = (
                f"Contains non-commercial research weights ({', '.join(pk['noncommercial_models'])}); "
                "pass --allow-noncommercial for research use or omit non-commercial weights in commercial deployments."
            )
        elif pk["license_classification"] == "gated_terms_required":
            lic_warn = "Optional Google MedGemma / MedSigLIP models require accepting HAI-DEF terms on Hugging Face."
        elif pk["license_classification"] == "lgpl_subprocess":
            lic_warn = "LGPL-3.0 component runs via isolated CLI subprocess boundary."

        entry = {
            "id": pid,
            "title": pk["title"],
            "tier": pk["tier"],
            "built_in": pk["built_in"],
            "already_enabled": pid in enabled_now,
            "hardware_fit": fits_hw,
            "min_hardware_tier": pk["min_hardware_tier"],
            "disk_gb": pk["disk_gb"],
            "ram_peak_gib": pk["ram_peak_gib"],
            "vram_peak_gib": pk["vram_peak_gib"],
            "uma_peak_gib": pk["uma_peak_gib"],
            "license_classification": pk["license_classification"],
            "contains_noncommercial": has_nc,
            "requires_allow_noncommercial": has_nc,
            "activation_ready": fits_hw and (not has_nc or allow_noncommercial),
            "license_warning": lic_warn,
            "matched_reasons": reasons,
            "scaled_models": _scaled_models_for_hardware(pk, eff_hw),
            "enable_command": _build_enable_cmd(case_arg, pid, eff_prof, has_nc),
            "shared_model_root_command": f"{_build_enable_cmd(case_arg, pid, eff_prof, has_nc)} --model-root {SHARED_MODEL_ROOT_EXAMPLE}",
        }
        if fits_hw:
            recommended.append(entry)
        else:
            optional_gpu_upgrades.append(entry)

    # Guarantee CPU-first ordering: all tier=="cpu" before tier=="gpu"
    recommended.sort(key=lambda x: (0 if x["tier"] == "cpu" else 1, 0 if x["built_in"] else 1))
    for idx, item in enumerate(recommended, start=1):
        item["priority"] = idx

    out = {
        "schema": "medcare-pack-recommendation.v1",
        "hardware_requested": hardware,
        "effective_hardware_tier": eff_hw,
        "hardware_probe": hw_probe,
        "specialty_requested": norm_spec,
        "allow_noncommercial": allow_noncommercial,
        "case_inspection": inspection,
        "recommended_packs": recommended,
        "optional_gpu_upgrades": optional_gpu_upgrades,
        "shared_model_root_instructions": (
            f"Mount a shared read-only model directory (e.g. {SHARED_MODEL_ROOT_EXAMPLE}) and pass "
            f"--model-root {SHARED_MODEL_ROOT_EXAMPLE} on `medcare pack enable` (and set "
            f"MEDCARE_MODEL_ROOT={SHARED_MODEL_ROOT_EXAMPLE} on GPU workers) to avoid duplicating weights across cases."
        ),
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def enable_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
    allow_noncommercial: bool = False,
    model_root: str | Path | None = None,
) -> dict:
    pk = inspect_pack(pack_id)
    if pk["contains_noncommercial"] and not allow_noncommercial:
        nc_str = ", ".join(pk["noncommercial_models"]) or pk["id"]
        raise ValueError(
            f"pack {pk['id']!r} includes non-commercial research models ({nc_str}); "
            "re-run with --allow-noncommercial to acknowledge non-commercial terms"
        )
    valid_mroot = validate_model_root(model_root)
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    cur = read_packs_state(repo_dir, profile=eff_prof)

    enabled = list(cur["enabled_packs"])
    if pk["id"] not in enabled:
        enabled.append(pk["id"])
    cfgs = dict(cur["pack_configs"])
    entry_cfg = {
        "enabled_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tier": pk["tier"],
        "license_classification": pk["license_classification"],
        "allow_noncommercial": bool(allow_noncommercial),
    }
    if valid_mroot is not None:
        entry_cfg["model_root"] = valid_mroot
    elif pk["id"] in cfgs and "model_root" in cfgs[pk["id"]]:
        entry_cfg["model_root"] = cfgs[pk["id"]]["model_root"]
    cfgs[pk["id"]] = entry_cfg

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    sf = state_dir / PACKS_STATE_FILENAME
    if sf.is_symlink():
        raise ValueError(f"symlink forbidden: {sf}")
    payload = {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "enabled_packs": enabled,
        "pack_configs": cfgs,
    }
    with tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(payload, tf, ensure_ascii=False, indent=2)
        tf.write("\n")
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, sf)

    out = {
        "action": "enabled",
        "pack_id": pk["id"],
        "tier": pk["tier"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "state_file": str(sf),
        "enabled_packs": enabled,
        "pack_config": entry_cfg,
        "requires_plugin": pk.get("requires_plugin"),
        "license_classification": pk["license_classification"],
        "license_note": pk["license_note"],
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def disable_pack(
    case_dir: str | Path,
    pack_id: str,
    *,
    profile: str | None = None,
) -> dict:
    pk = inspect_pack(pack_id)
    if pk["built_in"]:
        raise ValueError(f"cannot disable built-in base pack {pk['id']!r}")
    repo_dir, eff_prof, pdir, state_dir = _resolve_case_state_dir(case_dir, profile)
    cur = read_packs_state(repo_dir, profile=eff_prof)
    enabled = [x for x in cur["enabled_packs"] if x != pk["id"]]
    cfgs = {k: v for k, v in cur["pack_configs"].items() if k != pk["id"]}

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    sf = state_dir / PACKS_STATE_FILENAME
    if sf.is_symlink():
        raise ValueError(f"symlink forbidden: {sf}")
    payload = {
        "schema": STATE_SCHEMA,
        "profile": eff_prof,
        "enabled_packs": enabled,
        "pack_configs": cfgs,
    }
    with tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False) as tf:
        json.dump(payload, tf, ensure_ascii=False, indent=2)
        tf.write("\n")
    os.chmod(tf.name, 0o600)
    os.replace(tf.name, sf)

    out = {
        "action": "disabled",
        "pack_id": pk["id"],
        "case_dir": str(repo_dir),
        "resolved_profile_dir": str(pdir),
        "state_file": str(sf),
        "enabled_packs": enabled,
    }
    if eff_prof is not None:
        out["profile"] = eff_prof
    return out


def format_pack_list(res: dict) -> str:
    lines = [f"MedCare Model Packs (tier={res['tier_filter']}, count={res['count']}):"]
    for pk in res["packs"]:
        mem = (
            f"RAM ~{pk['ram_peak_gib']} GiB, 0 GPU"
            if pk["tier"] == "cpu"
            else f"VRAM ~{pk['vram_peak_gib']} GiB / UMA ~{pk['uma_peak_gib']} GiB"
        )
        st = "BUILT-IN" if pk["built_in"] else ("ENABLED" if pk.get("enabled") else "OPTIONAL")
        lines.append(
            f"  - {pk['id']} [{pk['tier'].upper()} | {st}] ({pk['disk_gb']} GB disk, {mem}, license={pk['license_classification']})"
        )
        lines.append(f"    Specialties: {', '.join(pk['specialties'])} | Modalities: {', '.join(pk['modalities'])}")
    lines.append(f"Shared read-only model root example: --model-root {res['shared_model_root_example']}")
    return "\n".join(lines)


def format_pack_inspect(pk: dict) -> str:
    lines = [
        f"Pack: {pk['id']} — {pk['title']}",
        f"Tier: {pk['tier']} (min_hardware={pk['min_hardware_tier']}, built_in={pk['built_in']})",
        f"Footprint: {pk['disk_gb']} GB disk | RAM {pk['ram_peak_gib']} GiB | VRAM {pk['vram_peak_gib']} GiB | UMA {pk['uma_peak_gib']} GiB",
        f"License: {pk['license_classification']} (contains_noncommercial={pk['contains_noncommercial']})",
        f"Note: {pk['license_note']}",
        f"Specialties: {', '.join(pk['specialties'])}",
        f"Modalities: {', '.join(pk['modalities'])}",
        "Verified Models:",
    ]
    for m in pk["models"]:
        opt = " [optional]" if m.get("optional") else ""
        lines.append(
            f"  * {m['model_id']}{opt} @ {m['pinned_revision']} ({m['spdx_license']}, {m['license_classification']}, {m['disk_gb']} GB, peak {m['peak_mem_gib']} GiB)"
        )
    return "\n".join(lines)


def format_recommendations(res: dict) -> str:
    lines = [f"MedCare Pack Recommendations (hardware={res['effective_hardware_tier']}):"]
    insp = res.get("case_inspection")
    if insp:
        prof_s = f" [profile={insp['profile']}]" if insp.get("profile") else ""
        lines.append(
            f"Case: {insp['case_dir']}{prof_s} | Modalities={insp['detected_modalities'] or ['none']} | Specialties={insp['detected_specialties'] or ['general']}"
        )
    for item in res["recommended_packs"]:
        lines.append(
            f"  {item['priority']}. {item['id']} [{item['tier'].upper()}] — {item['title']} (license={item['license_classification']})"
        )
        lines.append(f"     Enable: {item['enable_command']}")
        if item.get("license_warning"):
            lines.append(f"     License warning: {item['license_warning']}")
    if res["optional_gpu_upgrades"]:
        lines.append("Optional GPU Pack Upgrades (when CUDA GPU >=16G or DGX Spark UMA is attached):")
        for item in res["optional_gpu_upgrades"]:
            lines.append(f"  - {item['id']} (min_hardware={item['min_hardware_tier']}): {item['enable_command']}")
            if item.get("license_warning"):
                lines.append(f"    License warning: {item['license_warning']}")
    lines.append(f"Shared Model Library: {res['shared_model_root_instructions']}")
    return "\n".join(lines)


def format_pack_mutation(res: dict) -> str:
    prof_s = f" (profile={res['profile']})" if res.get("profile") else ""
    lines = [
        f"Pack {res['pack_id']} {res['action']} for {res['case_dir']}{prof_s}",
        f"State file: {res['state_file']}",
        f"Enabled packs: {', '.join(res['enabled_packs'])}",
    ]
    cfg = res.get("pack_config") or {}
    if cfg.get("model_root"):
        lines.append(f"Model root: {cfg['model_root']}")
    if res.get("requires_plugin"):
        lines.append(f"Note: requires plugin '{res['requires_plugin']}' (`./bin/medcare plugin enable {res['case_dir']} {res['requires_plugin']} ...`).")
    return "\n".join(lines)
