"""Reusable longitudinal laboratory trend chart generator (de-identified PNG outside Git)."""
import os
from pathlib import Path
from . import clinical


def parse_numeric(raw: str, unit: str = ""):
    parsed = clinical.parse_lab_value(raw, unit)
    return parsed["value"], parsed["approx"]


def plot_labs(patient_dir: Path, test_names: list[str], out_path: Path, title: str = "纵向检验指标趋势图（去标识复核）") -> Path:
    from . import profiles as prof_mod, sync
    pdir = sync.patient_root(patient_dir)
    sync.docs_on_disk(pdir)
    raw_out = Path(out_path)
    if raw_out.is_symlink() or raw_out.parent.is_symlink():
        raise ValueError(f"symlink forbidden for plot output: {out_path}")
    files = {}
    for rel in ("records/labs/results.csv", "records/labs/supplement.csv"):
        f = prof_mod.assert_no_symlinks_in_relpath(pdir, rel)
        if f.is_file():
            raw_b = f.read_bytes()
            sync.validate(rel, raw_b)
            files[rel] = raw_b.decode("utf-8")
    all_rows = clinical.load_all_labs(files)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.font_manager as fm

    for fp in [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ]:
        if os.path.exists(fp):
            fm.fontManager.addfont(fp)
    plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "PingFang SC", "Noto Sans CJK JP", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    series_map = {t: [] for t in test_names}
    units = {}
    for row in all_rows:
        if row["value"] is None or row["specimen"] != "血液":
            continue
        for q in test_names:
            if clinical.match_test(row["test"], q):
                series_map[q].append((row["dt_key"], row["value"], row["approx"], row["result_as_recorded"]))
                units.setdefault(q, row["primary_unit"])

    fig, ax = plt.subplots(figsize=(10, 5.5), dpi=200)
    plotted = 0
    for t in test_names:
        pts = sorted(series_map[t], key=lambda x: x[0])
        if not pts:
            continue
        dates = [p[0] for p in pts]
        vals = [p[1] for p in pts]
        lbl = f"{t} ({units.get(t, '')})" if units.get(t) else t
        ax.plot(dates, vals, "o-", lw=2.2, markersize=6.5, label=lbl)
        for d, v, approx, _ in pts:
            ax.annotate(("≈" if approx else "") + f"{v:g}", (d, v), textcoords="offset points", xytext=(0, 7), ha="center", fontsize=8.5)
        plotted += 1
    if not plotted:
        plt.close(fig)
        raise ValueError(f"no numeric lab rows matched: {test_names}")
    ax.set_title(title, fontsize=13, fontweight="bold", pad=10)
    ax.grid(True, linestyle="--", alpha=0.35)
    ax.legend(loc="best", fontsize=9)
    plt.tight_layout()
    raw_out = Path(out_path)
    if raw_out.is_symlink() or raw_out.parent.is_symlink():
        plt.close(fig)
        raise ValueError(f"symlink forbidden for plot output: {out_path}")
    out = raw_out.resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fig.savefig(out, dpi=200)
    plt.close(fig)
    os.chmod(out, 0o600)
    return out
