"""
05_plot_rainfall_map_preview.py
===============================
Generates a clean, publication-grade cartographic map preview of the final SFINCS-ready
Siklon Senyar rainfall NetCDF (`data/rainfall/rainfall_senyar2025_hourly.nc`):
  - Left (main map): 7-Day Cumulative Rainfall (22–28 Nov 2025 UTC) with Sumbar 17 DAS
    clusters, Kab/Kota context, 18 BMKG gauges, North arrow, and scale bar.
  - Top-right: Rolling Peak 24-Hour Rainfall (mm/24h) spatial footprint.
  - Bottom-right: 168-Hour Temporal Storm Profile (WIB) showing Wave 1, 26 Nov lull,
    and 27–28 Nov Cyclone Senyar peak.

Output:
  - data/rainfall_Senyar/qc_plots/05_senyar_rainfall_map_preview.png
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import geopandas as gpd
import matplotlib.gridspec as gridspec
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import xarray as xr
from matplotlib.colors import LinearSegmentedColormap


def _init_project_env() -> Path:
    here = Path(__file__).resolve()
    project_root = here.parents[2]
    if str(project_root / "scripts") not in sys.path:
        sys.path.insert(0, str(project_root / "scripts"))
    try:
        import _env  # noqa: F401
    except Exception:
        site_packages = Path(sys.prefix) / "Lib" / "site-packages"
        proj_dir = (site_packages / "rasterio" / "proj_data").resolve()
        if proj_dir.exists():
            os.environ["PROJ_DATA"] = str(proj_dir)
            os.environ["PROJ_LIB"] = str(proj_dir)
    return project_root


def make_preview_map(project_root: Path) -> Path:
    nc_path = project_root / "data" / "rainfall" / "rainfall_senyar2025_hourly.nc"
    das_path = project_root / "data" / "das_clusters" / "sumbar_das_cluster.gpkg"
    kab_path = project_root / "data" / "boundary_kabkot.gpkg"
    gauge_gpkg = project_root / "data" / "rainfall_Senyar" / "gauges" / "senyar_bmkg_stations_sumbar_32747.gpkg"
    out_png = project_root / "data" / "rainfall_Senyar" / "qc_plots" / "05_senyar_rainfall_map_preview.png"

    ds = xr.open_dataset(nc_path)
    p = ds["precip"]  # (lat, lon, time) mm/hr
    lats = ds["lat"].values
    lons = ds["lon"].values
    times_utc = pd.to_datetime(ds["time"].values)
    times_wib = times_utc + pd.Timedelta(hours=7)

    arr_tll = np.transpose(p.values, (2, 0, 1))  # (168, lat, lon)
    tot_7d = arr_tll.sum(axis=0)  # (lat, lon)

    # Rolling 24-hour maximum rainfall across the 168-hour event
    csum = np.concatenate([np.zeros((1, len(lats), len(lons))), np.cumsum(arr_tll, axis=0)], axis=0)
    peak_24h = np.max(csum[24:] - csum[:-24], axis=0)

    das_gdf = gpd.read_file(das_path).to_crs("EPSG:4326")
    kab_gdf = gpd.read_file(kab_path).to_crs("EPSG:4326") if kab_path.exists() else None
    st_gdf = gpd.read_file(gauge_gpkg).to_crs("EPSG:4326")
    sb_st = st_gdf[st_gdf["in_sumbar_domain"]].copy()

    # Custom meteorological precipitation palette (light cream -> cyan -> royal blue -> deep indigo -> magenta)
    rain_cmap = LinearSegmentedColormap.from_list(
        "meteo_rain",
        ["#f7fbff", "#deebf7", "#9ecae1", "#4292c6", "#2171b5", "#084594", "#3f007d", "#7a0177"],
    )

    fig = plt.figure(figsize=(16.5, 9.6), facecolor="white")
    gs = gridspec.GridSpec(2, 2, width_ratios=[1.28, 1.0], height_ratios=[1.15, 0.85], wspace=0.18, hspace=0.28)

    # ==========================================================================
    # MAIN LEFT PANEL: 7-Day Cumulative Rainfall Map (22-28 Nov 2025 UTC)
    # ==========================================================================
    ax_main = fig.add_subplot(gs[:, 0])
    im_main = ax_main.pcolormesh(
        lons, lats, tot_7d, cmap=rain_cmap, shading="auto", vmin=50, vmax=900, zorder=1
    )

    # Subtle Kab/Kota dashed borders + crisp Sumbar DAS cluster boundaries
    if kab_gdf is not None and not kab_gdf.empty:
        kab_gdf.boundary.plot(ax=ax_main, color="#4b5563", linewidth=0.45, linestyle=":", alpha=0.65, zorder=2)
    das_gdf.boundary.plot(ax=ax_main, color="#111827", linewidth=0.9, zorder=3)

    # Plot BMKG Sumbar gauges
    ax_main.scatter(
        sb_st["lon"], sb_st["lat"],
        s=55, c="#ef4444", edgecolors="white", linewidths=1.1, zorder=5,
        label="BMKG Sumbar Gauges Used in Fusion (n = 18)",
    )

    # Clean non-overlapping callouts for key cities / extreme gauges
    callouts = [
        ("Lubuk Basung", -100, 14, "Lubuk Basung\n(Max 218.5 mm/d)"),
        ("Malalo", 34, 16, "Malalo / Singkarak\n(610 mm rec. / 4d)"),
        ("Pariaman", -96, -18, "Pariaman\n(515 mm rec. / 3d)"),
        ("Water Plan Semen Padang", -102, -32, "Kota Padang\n(DAS 102)"),
        ("Sasak", -88, 22, "Pasaman Barat\n(Sasak 183 mm/d)"),
    ]
    for st_name, dx, dy, label_txt in callouts:
        row = sb_st[sb_st["station_name"] == st_name]
        if not row.empty:
            rx, ry = float(row["lon"].iloc[0]), float(row["lat"].iloc[0])
            ax_main.annotate(
                label_txt,
                (rx, ry),
                xytext=(dx, dy),
                textcoords="offset points",
                fontsize=7.8,
                fontweight="bold",
                color="#111827",
                arrowprops=dict(arrowstyle="-", color="#1f2937", lw=0.8),
                bbox=dict(boxstyle="round,pad=0.22", facecolor="white", alpha=0.90, edgecolor="#9ca3af", lw=0.7),
                zorder=8,
            )

    # Regional geographic annotations for unmonitored areas (Mentawai, Southern & Eastern Sumbar)
    ax_main.text(98.95, -1.65, "Kep. Mentawai\n(Siberut: ~358–502 mm\nRaw GPM)", fontsize=7.6, color="#1e3a8a", fontweight="bold", ha="center",
                 bbox=dict(boxstyle="round,pad=0.2", facecolor="white", alpha=0.78, edgecolor="none"), zorder=7)
    ax_main.text(101.52, -1.10, "Dharmasraya /\nSijunjung\n(DAS 113: ~152 mm)", fontsize=7.4, color="#374151", ha="center",
                 bbox=dict(boxstyle="round,pad=0.18", facecolor="white", alpha=0.75, edgecolor="none"), zorder=7)
    ax_main.text(101.28, -2.28, "Pesisir Selatan /\nSolok Selatan\n(DAS 114: ~201 mm)", fontsize=7.4, color="#374151", ha="center",
                 bbox=dict(boxstyle="round,pad=0.18", facecolor="white", alpha=0.75, edgecolor="none"), zorder=7)

    # North arrow & 100 km scale bar (~0.90 deg at equator)
    ax_main.annotate(
        "N\n▲", xy=(0.94, 0.94), xycoords="axes fraction",
        ha="center", va="center", fontsize=11, fontweight="bold", color="#111827",
        bbox=dict(boxstyle="round,pad=0.22", facecolor="white", alpha=0.88, edgecolor="#9ca3af", lw=0.8),
        zorder=9,
    )
    sb_x0, sb_y0 = 98.70, -3.18
    ax_main.plot([sb_x0, sb_x0 + 0.90], [sb_y0, sb_y0], color="#111827", lw=3.0, zorder=9)
    ax_main.plot([sb_x0, sb_x0], [sb_y0 - 0.04, sb_y0 + 0.04], color="#111827", lw=1.5, zorder=9)
    ax_main.plot([sb_x0 + 0.90, sb_x0 + 0.90], [sb_y0 - 0.04, sb_y0 + 0.04], color="#111827", lw=1.5, zorder=9)
    ax_main.text(sb_x0 + 0.45, sb_y0 + 0.07, "100 km", ha="center", va="bottom", fontsize=8.2, fontweight="bold", color="#111827", zorder=9)

    ax_main.set_xlim(98.50, 102.05)
    ax_main.set_ylim(-3.40, 1.05)
    ax_main.set_xlabel("Longitude (°E)", fontsize=9.5)
    ax_main.set_ylabel("Latitude (°N)", fontsize=9.5)
    ax_main.set_title(
        "A. 7-Day Cumulative Rainfall — Cyclone Senyar (Fused GPM + BMKG)\n"
        "22 Nov 00:00 UTC – 28 Nov 23:00 UTC (0.05° Grid | 168 Hourly Steps)",
        fontsize=11, fontweight="bold", pad=8,
    )
    ax_main.legend(loc="lower right", fontsize=8.2, framealpha=0.92)
    ax_main.grid(True, linestyle="--", alpha=0.30, color="#6b7280")

    cb1 = plt.colorbar(im_main, ax=ax_main, fraction=0.042, pad=0.025)
    cb1.set_label("7-Day Cumulative Rainfall (mm)", fontsize=9.5, fontweight="bold")

    # ==========================================================================
    # TOP-RIGHT PANEL: Peak Rolling 24-Hour Rainfall Footprint
    # ==========================================================================
    ax_p24 = fig.add_subplot(gs[0, 1])
    im_p24 = ax_p24.pcolormesh(
        lons, lats, peak_24h, cmap="YlOrRd", shading="auto", vmin=25, vmax=300, zorder=1
    )
    das_gdf.boundary.plot(ax=ax_p24, color="#111827", linewidth=0.7, zorder=3)
    ax_p24.scatter(sb_st["lon"], sb_st["lat"], s=22, c="#111827", edgecolors="white", linewidths=0.5, zorder=5)
    ax_p24.set_xlim(98.50, 102.05)
    ax_p24.set_ylim(-3.40, 1.05)
    ax_p24.set_xlabel("Longitude (°E)", fontsize=8.8)
    ax_p24.set_ylabel("Latitude (°N)", fontsize=8.8)
    ax_p24.set_title(
        "B. Peak Rolling 24-Hour Rainfall Intensity (mm/24h)\n"
        "Hotspot: Padang Pariaman–Agam–Padang–Siberut (>180–280 mm/24h)",
        fontsize=10.2, fontweight="bold", pad=6,
    )
    ax_p24.grid(True, linestyle="--", alpha=0.30)
    cb2 = plt.colorbar(im_p24, ax=ax_p24, fraction=0.045, pad=0.025)
    cb2.set_label("Peak 24-Hr Depth (mm)", fontsize=9)

    # ==========================================================================
    # BOTTOM-RIGHT PANEL: 168-Hour Storm Hyetograph over Sumbar (WIB)
    # ==========================================================================
    ax_ts = fig.add_subplot(gs[1, 1])
    # Subset to Sumbar DAS bounding box for representative hyetograph
    minlon, minlat, maxlon, maxlat = das_gdf.total_bounds
    p_sb = p.sel(lat=slice(minlat, maxlat), lon=slice(minlon, maxlon))
    arr_sb = np.transpose(p_sb.values, (2, 0, 1))
    sb_mean = arr_sb.mean(axis=(1, 2))
    sb_p95 = np.percentile(arr_sb, 95, axis=(1, 2))
    sb_max = arr_sb.max(axis=(1, 2))

    # Shade key synoptic phases (WIB)
    ax_ts.axvspan(pd.Timestamp("2025-11-25 07:00"), pd.Timestamp("2025-11-26 07:00"), color="#fef3c7", alpha=0.55, label="26 Nov BMKG Lull")
    ax_ts.axvspan(pd.Timestamp("2025-11-26 07:00"), pd.Timestamp("2025-11-28 07:00"), color="#fee2e2", alpha=0.50, label="27–28 Nov Peak Core")

    ax_ts.fill_between(times_wib, 0, sb_mean, color="#2563eb", alpha=0.45, label="Sumbar Domain Mean (mm/hr)")
    ax_ts.plot(times_wib, sb_mean, color="#1d4ed8", lw=1.3)
    ax_ts.plot(times_wib, sb_p95, color="#d97706", lw=1.2, linestyle="--", label="Sumbar 95th Percentile (mm/hr)")
    ax_ts.plot(times_wib, sb_max, color="#dc2626", lw=0.9, alpha=0.85, label=f"Sumbar Grid Max (Peak {sb_max.max():.1f} mm/hr)")

    ax_ts.set_ylabel("Hourly Rate (mm/hr)", fontsize=9)
    ax_ts.set_xlabel("Date / Time in WIB (UTC+7, November 2025)", fontsize=9)
    ax_ts.set_title("C. 168-Hour Storm Hyetograph Ready for SFINCS Direct Rainfall Forcing", fontsize=10.2, fontweight="bold", pad=6)
    ax_ts.tick_params(axis="x", rotation=25, labelsize=8)
    ax_ts.legend(loc="upper left", fontsize=7.5, ncol=2, framealpha=0.9)
    ax_ts.grid(True, linestyle="--", alpha=0.35)

    fig.suptitle(
        "Data Preview: Siklon Senyar (Nov 2025) SFINCS-Ready Rainfall Dataset (rainfall_senyar2025_hourly.nc)",
        fontsize=13.5, fontweight="bold", y=0.98,
    )
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)
    ds.close()
    print(f"[OK] Preview map saved: {out_png}")
    return out_png


if __name__ == "__main__":
    root = _init_project_env()
    make_preview_map(root)
