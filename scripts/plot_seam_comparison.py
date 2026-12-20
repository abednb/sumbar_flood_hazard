"""
plot_seam_comparison.py
=======================
Generates high-resolution side-by-side BEFORE (naive per-DAS mosaic) vs. AFTER
(seamless WSE harmonic mosaic) visual comparison figures with:
  - Panel 1: Naive Per-DAS Mosaic (showing fractured DAS cluster seam)
  - Panel 2: Seamless WSE Harmonic Mosaic (with smooth continuous transition)
  - Panel 3: Final Seamless Flood Hazard Classes (Kelas Bahaya Banjir)
  - Panel 4: Cross-seam 1D depth transect profile (Naive vs Seamless + terrain relief)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional, Tuple

import geopandas as gpd
import matplotlib
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap, BoundaryNorm
import numpy as np
import rasterio
from rasterio.windows import from_bounds
import shapely

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env  # noqa: F401
from mosaic_kabkot_seamless import (
    discover_intersecting_das,
    load_kabkot_geometry,
    slugify_kabkot,
)
from perka_bnpb_classification import PERKA_COLOR_HEX


def find_hottest_seam_window(
    naive_tif: Path,
    seamless_tif: Path,
    kab_geom,
    internal_seams,
    window_half_m: float = 1800.0,
) -> Tuple[Tuple[float, float, float, float], str, Tuple[float, float]]:
    """
    Scans internal DAS seams inside `kab_geom` to locate the coordinate with the
    largest BEFORE-vs-AFTER seam repair signal (or highest wet activity along seam)
    so the zoom panel focuses on the most informative boundary crossing.
    """
    best_score = -1.0
    best_center = None
    best_label = "Internal DAS Seam"

    with rasterio.open(naive_tif) as s_nv, rasterio.open(seamless_tif) as s_sm:
        for id1, id2, s_geom in internal_seams:
            s_in = s_geom.intersection(kab_geom)
            if s_in.is_empty or s_in.length < 100.0:
                continue
            lines = list(s_in.geoms) if hasattr(s_in, "geoms") else [s_in]
            pts = []
            for ln in lines:
                if ln.length < 100.0:
                    continue
                n_s = max(1, int(ln.length // 300.0))
                for k in range(n_s):
                    p = ln.interpolate((k + 0.5) * ln.length / n_s)
                    pts.append((p.x, p.y))
            if not pts:
                continue
            # Sample 30 m perpendicular offsets
            offs = [(0, 0), (25, 0), (-25, 0), (0, 25), (0, -25)]
            qpts = [(x + dx, y + dy) for (x, y) in pts for (dx, dy) in offs]
            nv = np.array([v[0] for v in s_nv.sample(qpts)], dtype=np.float32).reshape(len(pts), len(offs))
            sm = np.array([v[0] for v in s_sm.sample(qpts)], dtype=np.float32).reshape(len(pts), len(offs))
            nv_z = np.nan_to_num(nv, nan=0.0)
            sm_z = np.nan_to_num(sm, nan=0.0)
            # Score: high contrast in naive (max - min across seam) + high wet presence
            contrast_nv = np.max(nv_z, axis=1) - np.min(nv_z, axis=1)
            diff_fix = np.mean(np.abs(sm_z - nv_z), axis=1)
            scores = contrast_nv + 1.5 * diff_fix
            idx_max = int(np.argmax(scores))
            if float(scores[idx_max]) > best_score:
                best_score = float(scores[idx_max])
                best_center = pts[idx_max]
                best_label = f"{id1} <-> {id2}"

    if best_center is None:
        # Fallback: centroid of longest seam inside Kabupaten (e.g., dry mountain divide in Solok)
        if internal_seams:
            longest = max(internal_seams, key=lambda x: x[2].intersection(kab_geom).length)
            c_pt = longest[2].intersection(kab_geom).centroid
            best_center = (c_pt.x, c_pt.y)
            best_label = f"{longest[0]} <-> {longest[1]}"
        else:
            c_pt = kab_geom.centroid
            best_center = (c_pt.x, c_pt.y)

    cx, cy = best_center
    bbox = (cx - window_half_m, cy - window_half_m, cx + window_half_m, cy + window_half_m)
    return bbox, best_label, best_center


def plot_kabkot_seam_diagnostic(
    kabkot_name: str,
    rp: str = "rp100",
    out_kabkot_root: str = "outputs/Kabupaten_Kota",
    window_half_m: float = 1800.0,
    specific_pair: Optional[Tuple[str, str]] = None,
    out_png_name: str = "seam_comparison.png",
) -> Path:
    canonical_name, kab_geom, _ = load_kabkot_geometry(kabkot_name)
    slug = slugify_kabkot(canonical_name)
    rp_dir = Path(out_kabkot_root) / slug / rp
    rp_tag = rp.upper()
    prefix = f"{slug}_{rp_tag}"

    naive_tif = rp_dir / f"{prefix}_Flood_Depth_naive_baseline.tif"
    seamless_tif = rp_dir / f"{prefix}_Flood_Depth.tif"
    cls_tif = rp_dir / f"{prefix}_FloodHazard_Classes.tif"
    qa_json = rp_dir / "seam_qa.json"
    qa_data = json.loads(qa_json.read_text(encoding="utf-8")) if qa_json.exists() else {}

    clusters, internal_seams = discover_intersecting_das(kab_geom=kab_geom, rp=rp)
    if specific_pair is not None:
        pair_set = set(specific_pair)
        filtered = [s for s in internal_seams if {s[0], s[1]} == pair_set]
        if filtered:
            internal_seams = filtered

    bbox, seam_label, center = find_hottest_seam_window(
        naive_tif=naive_tif,
        seamless_tif=seamless_tif,
        kab_geom=kab_geom,
        internal_seams=internal_seams,
        window_half_m=window_half_m,
    )
    minx, miny, maxx, maxy = bbox

    with rasterio.open(naive_tif) as s_nv, rasterio.open(seamless_tif) as s_sm, rasterio.open(cls_tif) as s_cl:
        win = from_bounds(minx, miny, maxx, maxy, transform=s_sm.transform)
        nv_arr = s_nv.read(1, window=win, boundless=True, fill_value=np.nan).astype(np.float32)
        sm_arr = s_sm.read(1, window=win, boundless=True, fill_value=np.nan).astype(np.float32)
        cl_arr = s_cl.read(1, window=win, boundless=True, fill_value=0).astype(np.uint8)
        w_tr = s_sm.window_transform(win)
        h_w, w_w = sm_arr.shape
        ext = [
            w_tr.c,
            w_tr.c + w_w * w_tr.a,
            w_tr.f + h_w * w_tr.e,
            w_tr.f,
        ]

    # Plot 3-panel zoom comparison + 1D center transect
    fig, axes = plt.subplots(1, 3, figsize=(16.5, 5.4), dpi=180)
    fig.patch.set_facecolor("white")

    vmax = max(2.0, float(np.nanpercentile(np.concatenate([nv_arr[np.isfinite(nv_arr)], sm_arr[np.isfinite(sm_arr)]]), 98)) if (np.any(np.isfinite(nv_arr)) or np.any(np.isfinite(sm_arr))) else 2.0)
    cmap_d = plt.get_cmap("YlGnBu").copy()
    cmap_d.set_bad(color="#F1F5F9")

    bnpb_cmap = ListedColormap(["#F1F5F9", PERKA_COLOR_HEX["Rendah"], PERKA_COLOR_HEX["Sedang"], PERKA_COLOR_HEX["Tinggi"]])
    bnpb_norm = BoundaryNorm([-0.5, 0.5, 1.5, 2.5, 3.5], bnpb_cmap.N)

    # Overlay seam geometries clipped to zoom box
    zoom_box = shapely.box(minx, miny, maxx, maxy)
    seam_lines = []
    for _, _, sg in internal_seams:
        cg = sg.intersection(zoom_box)
        if not cg.is_empty:
            if hasattr(cg, "geoms"):
                seam_lines.extend([g for g in cg.geoms if g.geom_type == "LineString"])
            elif cg.geom_type == "LineString":
                seam_lines.append(cg)

    panels = [
        (axes[0], nv_arr, cmap_d, 0.15, vmax, f"BEFORE: Naive Per-DAS Mosaic\n({seam_label})"),
        (axes[1], sm_arr, cmap_d, 0.15, vmax, f"AFTER: Seamless WSE Harmonic\n({seam_label})"),
        (axes[2], cl_arr, bnpb_cmap, None, None, f"FINAL: Kelas Bahaya Banjir\n(1:50,000 | 10 m | 1.00 ha MMU)"),
    ]

    for idx_p, (ax, arr, cm, v0, v1, title) in enumerate(panels):
        if idx_p < 2:
            im = ax.imshow(arr, extent=ext, cmap=cm, vmin=v0, vmax=v1, interpolation="nearest")
            cbar = plt.colorbar(im, ax=ax, fraction=0.046, pad=0.03)
            cbar.set_label("Flood Depth (m)", fontsize=8.5)
        else:
            im = ax.imshow(arr, extent=ext, cmap=cm, norm=bnpb_norm, interpolation="nearest")
            cbar = plt.colorbar(im, ax=ax, fraction=0.046, pad=0.03, ticks=[0, 1, 2, 3])
            cbar.ax.set_yticklabels(["Dry", "Rendah", "Sedang", "Tinggi"], fontsize=8)

        for ln in seam_lines:
            xs, ys = ln.xy
            ax.plot(xs, ys, color="#DC2626", linestyle="--", linewidth=1.35, alpha=0.85, label="DAS Cluster Seam")

        ax.set_title(title, fontsize=10, fontweight="bold", pad=8)
        ax.set_xlim(minx, maxx)
        ax.set_ylim(miny, maxy)
        ax.tick_params(labelsize=7.5)
        ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x/1000:.1f}k"))
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda y, _: f"{y/1000:.1f}k"))
        ax.set_xlabel("UTM 47S Easting (m)", fontsize=8)
        if idx_p == 0:
            ax.set_ylabel("UTM 47S Northing (m)", fontsize=8)
        if seam_lines:
            handles, labels = ax.get_legend_handles_labels()
            if handles:
                ax.legend([handles[0]], [labels[0]], loc="lower right", fontsize=7.5, framealpha=0.9)

    qa_subtitle = (
        f"Kabupaten {canonical_name} ({rp_tag}) | Cutoffs >=30cm: "
        f"{qa_data.get('before_abrupt_cutoffs_ge30cm', '?')} -> {qa_data.get('after_abrupt_cutoffs_ge30cm', '?')} "
        f"| Median Seam Jump: {qa_data.get('before_seam_jump_median_m', 0):.2f}m -> {qa_data.get('after_seam_jump_median_m', 0):.2f}m "
        f"| Interior Diff: {qa_data.get('interior_median_abs_diff_m', 0):.3f}m"
    )
    fig.suptitle(qa_subtitle, fontsize=11, fontweight="bold", y=0.99)
    plt.tight_layout(rect=[0, 0, 1, 0.94])

    out_png = rp_dir / out_png_name
    fig.savefig(out_png, dpi=180)
    plt.close(fig)
    print(f"[OK] Seam comparison figure written: {out_png}")
    return out_png


if __name__ == "__main__":
    matplotlib.use("Agg")
    plot_kabkot_seam_diagnostic("Pasaman Barat", rp="rp100", specific_pair=("DAS_112", "DAS_110"), out_png_name="seam_comparison_DAS112_DAS110.png")
    plot_kabkot_seam_diagnostic("Pasaman Barat", rp="rp100", specific_pair=("DAS_110", "DAS_104"), out_png_name="seam_comparison_DAS110_DAS104.png")
    plot_kabkot_seam_diagnostic("Solok", rp="rp100", out_png_name="seam_comparison_Solok.png")
