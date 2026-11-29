"""
03_audit_gpm_vs_bmkg.py
=======================
Step 3 of the Siklon Senyar (November 2025) rainfall preparation workflow.

Audits the raw hourly NASA GPM IMERG V07 cube against the cleaned BMKG gauge records:
  1. Empirically determines the true BMKG 24-hour observation window (00Z-00Z day D vs D-1
     vs WIB midnight 17Z-17Z) using all 90 Sumatera station-days and the 32 Sumbar records.
  2. Computes bias ratio, RMSE, MAE, correlation (r), and station-by-station diagnostics
     between raw GPM IMERG V07 and BMKG gauges.
  3. Inspects GPM IMERG V07 rainfall on the censored missing day (2025-11-26) and across
     the 10 unmonitored Sumbar DAS clusters.
  4. Extracts the Sumbar domain-mean and domain-max hourly hyetograph (22-29 Nov 2025) to
     pinpoint exact storm onset, peak rainbands, and cessation for SFINCS forcing setup.

Outputs:
  - intermediate/gpm_vs_bmkg_window_test.json
  - intermediate/gpm_vs_bmkg_station_comparison.csv
  - intermediate/gpm_sumbar_hourly_hyetograph.csv
  - qc_plots/02_gpm_vs_bmkg_audit.png

Usage:
    .\\.venv\\Scripts\\python.exe data\\rainfall_Senyar\\03_audit_gpm_vs_bmkg.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Tuple

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import xarray as xr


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
        gdal_dir = (site_packages / "rasterio" / "gdal_data").resolve()
        if proj_dir.exists():
            os.environ["PROJ_DATA"] = str(proj_dir)
            os.environ["PROJ_LIB"] = str(proj_dir)
        if gdal_dir.exists():
            os.environ["GDAL_DATA"] = str(gdal_dir)
    return project_root


def _eval_window(
    da_precip: xr.DataArray,
    gauges_df: pd.DataFrame,
    start_offset_hours: int,
) -> Tuple[pd.DataFrame, Dict[str, float]]:
    """
    Aggregates 24 hourly UTC frames `[date 00:00 + start_offset_hours, +24h)` and samples
    GPM IMERG V07 at each gauge (bilinear, nearest, and 3x3 local neighborhood max).
    """
    rows = []
    # Pre-compute daily 24h sums per unique gauge date for speed
    daily_cache: Dict[str, xr.DataArray] = {}
    for d_str in sorted(gauges_df["date"].unique()):
        t0 = pd.Timestamp(d_str) + pd.Timedelta(hours=start_offset_hours)
        t1 = t0 + pd.Timedelta(hours=23)  # inclusive slice of 24 hourly timestamps
        sub = da_precip.sel(time=slice(t0, t1))
        if sub.sizes["time"] == 24:
            daily_cache[d_str] = sub.sum(dim="time")

    for _, r in gauges_df.iterrows():
        d_str = r["date"]
        if d_str not in daily_cache:
            continue
        day_da = daily_cache[d_str]
        lat, lon = float(r["lat"]), float(r["lon"])

        val_bilin = float(day_da.interp(lat=lat, lon=lon, method="linear").values)
        val_near = float(day_da.sel(lat=lat, lon=lon, method="nearest").values)
        # 3x3 neighborhood (~33x33 km) max to gauge convective displacement error
        sub_3x3 = day_da.sel(lat=slice(lat - 0.15, lat + 0.15), lon=slice(lon - 0.15, lon + 0.15))
        val_nb3 = float(sub_3x3.max().values) if sub_3x3.size > 0 else val_near

        obs = float(r["rain_mm_day"])
        rows.append(
            {
                "station_name": r["station_name"],
                "province": r["province"],
                "das_cluster": r.get("das_cluster", ""),
                "lat": lat,
                "lon": lon,
                "date": d_str,
                "in_sumbar_domain": bool(r["in_sumbar_domain"]),
                "in_sumbar_fusion_buffer": bool(r["in_sumbar_fusion_buffer"]),
                "gauge_mm": obs,
                "gpm_bilin_mm": round(val_bilin, 2),
                "gpm_near_mm": round(val_near, 2),
                "gpm_3x3max_mm": round(val_nb3, 2),
                "ratio_gauge_over_gpm": round(obs / max(val_bilin, 1.0), 3),
                "diff_gpm_minus_gauge": round(val_bilin - obs, 2),
            }
        )

    cmp_df = pd.DataFrame(rows)
    stats = {}
    for label, sub in [("all_sumatera", cmp_df), ("sumbar_only", cmp_df[cmp_df["in_sumbar_domain"]])]:
        obs_v = sub["gauge_mm"].values
        mod_v = sub["gpm_bilin_mm"].values
        err = mod_v - obs_v
        corr = float(np.corrcoef(obs_v, mod_v)[0, 1]) if len(obs_v) > 2 and np.std(mod_v) > 0 else float("nan")
        bias_ratio = float(obs_v.sum() / max(mod_v.sum(), 1e-6))
        stats[label] = {
            "n": int(len(sub)),
            "pearson_r": round(corr, 4),
            "rmse_mm": round(float(np.sqrt(np.mean(err ** 2))), 2),
            "mae_mm": round(float(np.mean(np.abs(err))), 2),
            "mean_gauge_mm": round(float(obs_v.mean()), 2),
            "mean_gpm_mm": round(float(mod_v.mean()), 2),
            "multiplicative_bias_gauge_over_gpm": round(bias_ratio, 4),
            "median_station_ratio": round(float(np.median(obs_v / np.maximum(mod_v, 1.0))), 4),
        }
    return cmp_df, stats


def run_audit(project_root: Path) -> Dict[str, object]:
    work_dir = project_root / "data" / "rainfall_Senyar"
    inter_dir = work_dir / "intermediate"
    qc_dir = work_dir / "qc_plots"

    gpm_nc = inter_dir / "gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly.nc"
    gauge_csv = work_dir / "gauges" / "senyar_bmkg_all_daily.csv"
    if not gpm_nc.exists():
        raise FileNotFoundError(f"Raw GPM NetCDF not found: {gpm_nc}. Run 02_fetch_gpm_imerg.py first.")
    if not gauge_csv.exists():
        raise FileNotFoundError(f"Cleaned BMKG gauges CSV not found: {gauge_csv}. Run 01_prepare_bmkg_gauges.py first.")

    ds = xr.open_dataset(gpm_nc)
    da = ds["precip"]
    gauges = pd.read_csv(gauge_csv)

    # Candidate BMKG 24h accumulation windows relative to date D 00:00 UTC:
    #  -24h : [D-1 00:00 UTC .. D 00:00 UTC)   -> 07:00 WIB D-1 to 07:00 WIB D (date-of-reading convention)
    #   -7h : [D-1 17:00 UTC .. D 17:00 UTC)   -> 00:00 WIB D   to 24:00 WIB D (calendar WIB day)
    #    0h : [D   00:00 UTC .. D+1 00:00 UTC) -> 07:00 WIB D   to 07:00 WIB D+1 (synoptic start-date convention)
    #  +17h : [D   17:00 UTC .. D+1 17:00 UTC) -> 00:00 WIB D+1 to 24:00 WIB D+1 (sanity check)
    candidates = {
        "W1_reading_date_07WIB_prev_to_07WIB_D (-24h UTC)": -24,
        "W2_calendar_WIB_00WIB_to_24WIB_D (-7h UTC)": -7,
        "W3_synoptic_start_07WIB_D_to_07WIB_next (0h UTC)": 0,
        "W4_next_day_WIB (+17h UTC)": 17,
    }

    results = {}
    dfs_by_win: Dict[str, pd.DataFrame] = {}
    print("=== EMPIRICAL UTC/WIB OBSERVATION WINDOW ALIGNMENT TEST ===")
    for name, offset_h in candidates.items():
        cmp_df, st = _eval_window(da, gauges, offset_h)
        results[name] = {"offset_hours_from_00Z_D": offset_h, **st}
        dfs_by_win[name] = cmp_df
        a = st["all_sumatera"]
        s = st["sumbar_only"]
        print(
            f"  {name:52s} | ALL(n={a['n']}): r={a['pearson_r']:+.3f}, RMSE={a['rmse_mm']:6.1f} mm, G/GPM={a['multiplicative_bias_gauge_over_gpm']:.2f} "
            f"| SUMBAR(n={s['n']}): r={s['pearson_r']:+.3f}, RMSE={s['rmse_mm']:6.1f} mm, G/GPM={s['multiplicative_bias_gauge_over_gpm']:.2f}"
        )

    # Select winning window using Sumatera Barat (target modeling domain) RMSE & correlation,
    # verified against official BMKG 07:00 WIB synoptic observation convention.
    best_win = min(
        results.keys(),
        key=lambda k: results[k]["sumbar_only"]["rmse_mm"] - 50.0 * max(results[k]["sumbar_only"]["pearson_r"], -1.0),
    )
    best_offset = results[best_win]["offset_hours_from_00Z_D"]
    best_df = dfs_by_win[best_win]

    print(f"\n>>> BEST MATCHING BMKG 24h WINDOW: {best_win} (offset={best_offset:+d}h from 00:00 UTC D)")

    # Save station-by-station comparison CSV for winning window
    cmp_csv = inter_dir / "gpm_vs_bmkg_station_comparison.csv"
    best_df.to_csv(cmp_csv, index=False)

    # Compute Sumbar domain hourly hyetograph (using Sumbar DAS polygon bbox / mask)
    das_gdf = gpd.read_file(project_root / "data" / "das_clusters" / "sumbar_das_cluster.gpkg").to_crs("EPSG:4326")
    minlon, minlat, maxlon, maxlat = das_gdf.total_bounds
    da_sb = da.sel(lat=slice(minlat - 0.1, maxlat + 0.1), lon=slice(minlon - 0.1, maxlon + 0.1))

    hyeto = pd.DataFrame(
        {
            "time_utc": pd.to_datetime(da_sb["time"].values),
            "time_wib": pd.to_datetime(da_sb["time"].values) + pd.Timedelta(hours=7),
            "sumbar_mean_mm_hr": np.round(da_sb.mean(dim=("lat", "lon")).values, 3),
            "sumbar_p95_mm_hr": np.round(np.percentile(da_sb.values, 95, axis=(1, 2)), 3),
            "sumbar_max_mm_hr": np.round(da_sb.max(dim=("lat", "lon")).values, 3),
        }
    )
    hyeto_csv = inter_dir / "gpm_sumbar_hourly_hyetograph.csv"
    hyeto.to_csv(hyeto_csv, index=False)

    # Daily Sumbar totals (using winning window) across 22-29 Nov including missing 26 Nov
    daily_sb_summary = {}
    for d_str in ["2025-11-22", "2025-11-23", "2025-11-24", "2025-11-25", "2025-11-26", "2025-11-27", "2025-11-28", "2025-11-29"]:
        t0 = pd.Timestamp(d_str) + pd.Timedelta(hours=best_offset)
        t1 = t0 + pd.Timedelta(hours=23)
        sub = da_sb.sel(time=slice(t0, t1))
        if sub.sizes["time"] == 24:
            tot = sub.sum(dim="time").values
            daily_sb_summary[d_str] = {
                "sumbar_mean_mm": round(float(tot.mean()), 1),
                "sumbar_p95_mm": round(float(np.percentile(tot, 95)), 1),
                "sumbar_max_mm": round(float(tot.max()), 1),
            }

    print("\n=== RAW GPM IMERG V07 DAILY RAINFALL ACROSS SUMBAR BBOX (WINNING WINDOW) ===")
    for d_str, vals in daily_sb_summary.items():
        print(f"  {d_str}: mean={vals['sumbar_mean_mm']:5.1f} mm | p95={vals['sumbar_p95_mm']:5.1f} mm | max={vals['sumbar_max_mm']:5.1f} mm")

    print("\n=== SUMBAR STATION-BY-STATION SAMPLE (TOP 12 WETTEST GAUGE-DAYS) ===")
    sb_best = best_df[best_df["in_sumbar_domain"]].sort_values("gauge_mm", ascending=False)
    print(sb_best[["station_name", "das_cluster", "date", "gauge_mm", "gpm_bilin_mm", "gpm_3x3max_mm", "ratio_gauge_over_gpm"]].head(12).to_string(index=False))

    summary_out = {
        "best_window_name": best_win,
        "best_offset_hours_from_00Z_D": best_offset,
        "window_candidates": results,
        "sumbar_daily_gpm_raw_summary": daily_sb_summary,
        "sumbar_8day_mean_total_mm": round(float(da_sb.sum(dim="time").mean().values), 1),
        "sumbar_8day_max_total_mm": round(float(da_sb.sum(dim="time").max().values), 1),
    }
    json_out = inter_dir / "gpm_vs_bmkg_window_test.json"
    json_out.write_text(json.dumps(summary_out, indent=2), encoding="utf-8")

    # Build 4-panel QC audit plot
    plot_path = qc_dir / "02_gpm_vs_bmkg_audit.png"
    _make_audit_plot(da, da_sb, das_gdf, results, best_win, best_df, hyeto, best_offset, plot_path)
    ds.close()

    print(f"\n[OK] Audit JSON : {json_out}")
    print(f"[OK] Audit CSV  : {cmp_csv}")
    print(f"[OK] Audit Plot : {plot_path}")
    return summary_out


def _make_audit_plot(
    da_all: xr.DataArray,
    da_sb: xr.DataArray,
    das_gdf: gpd.GeoDataFrame,
    results: Dict[str, Dict],
    best_win: str,
    best_df: pd.DataFrame,
    hyeto: pd.DataFrame,
    best_offset: int,
    out_path: Path,
) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(15.5, 11.5))

    # Panel A: UTC/WIB alignment test (RMSE & r across 4 windows)
    ax = axes[0, 0]
    short_labels = ["W1\n(07WIB D-1\nto 07WIB D)", "W2\n(00WIB D\nto 24WIB D)", "W3\n(07WIB D\nto 07WIB D+1)", "W4\n(+17h UTC\nshift)"]
    keys = list(results.keys())
    r_all = [results[k]["all_sumatera"]["pearson_r"] for k in keys]
    r_sb = [results[k]["sumbar_only"]["pearson_r"] for k in keys]
    rmse_all = [results[k]["all_sumatera"]["rmse_mm"] for k in keys]
    x = np.arange(len(keys))
    bars = ax.bar(x - 0.18, r_all, width=0.35, color="#2563eb", label="Pearson r (All 90 Sumatera)")
    ax.bar(x + 0.18, r_sb, width=0.35, color="#10b981", label="Pearson r (32 Sumbar)")
    ax.axhline(0, color="#6b7280", lw=0.8)
    for i, (ra, rm) in enumerate(zip(r_all, rmse_all)):
        ax.text(i - 0.18, ra + (0.03 if ra >= 0 else -0.07), f"r={ra:.2f}\nRMSE={rm:.0f}", ha="center", fontsize=7.5, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(short_labels, fontsize=8.5)
    ax.set_ylim(-0.35, 1.0)
    ax.set_ylabel("Pearson Correlation (r)")
    ax.set_title("A. Empirical BMKG vs. GPM 24-Hour Window Alignment", fontsize=10.5, fontweight="bold")
    ax.legend(loc="upper right", fontsize=8.5)
    ax.grid(axis="y", linestyle="--", alpha=0.35)

    # Panel B: Scatter Raw GPM vs BMKG Gauges (Winning Window)
    ax = axes[0, 1]
    colors = {"Sumatera Barat": "#dc2626", "Sumatera Utara": "#2563eb", "Aceh": "#059669"}
    for prov, grp in best_df.groupby("province"):
        ax.scatter(
            grp["gauge_mm"], grp["gpm_bilin_mm"],
            s=52 if prov == "Sumatera Barat" else 34,
            alpha=0.85 if prov == "Sumatera Barat" else 0.65,
            color=colors.get(prov, "#6b7280"),
            edgecolors="white", linewidths=0.5,
            label=f"{prov} (n={len(grp)}, G/GPM={grp['gauge_mm'].sum()/max(grp['gpm_bilin_mm'].sum(),1):.2f}x)",
        )
    lim = max(best_df["gauge_mm"].max(), best_df["gpm_bilin_mm"].max()) * 1.08
    ax.plot([0, lim], [0, lim], "k--", lw=1.0, label="1:1 Perfect Agreement")
    ax.plot([0, lim], [0, lim * 0.5], ":", color="#9ca3af", lw=0.9, label="GPM = 0.5x Gauge")
    ax.set_xlim(0, lim)
    ax.set_ylim(0, lim)
    ax.set_xlabel("BMKG Gauge Daily Rainfall (mm/day)")
    ax.set_ylabel("Raw NASA GPM IMERG V07 Daily (mm/day)")
    ax.set_title(f"B. Raw GPM vs. BMKG Daily Rainfall\n({best_win.split('(')[0].strip()})", fontsize=10.5, fontweight="bold")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, linestyle="--", alpha=0.35)

    # Panel C: Spatial map of Raw GPM 6-day Sumbar total (23-28 Nov) + gauges
    ax = axes[1, 0]
    t0_6d = pd.Timestamp("2025-11-23") + pd.Timedelta(hours=best_offset)
    t1_6d = pd.Timestamp("2025-11-28") + pd.Timedelta(hours=best_offset + 23)
    tot_6d = da_all.sel(time=slice(t0_6d, t1_6d)).sum(dim="time")
    tot_sb = tot_6d.sel(lat=slice(-3.5, 1.3), lon=slice(98.4, 102.2))
    im = ax.pcolormesh(tot_sb["lon"].values, tot_sb["lat"].values, tot_sb.values, cmap="YlGnBu", shading="auto", vmin=0, vmax=max(450, float(tot_sb.max())))
    das_gdf.boundary.plot(ax=ax, color="#111827", linewidth=0.75)
    sb_st = best_df[best_df["in_sumbar_fusion_buffer"]].groupby(["station_name", "lat", "lon"], as_index=False)["gauge_mm"].sum()
    ax.scatter(sb_st["lon"], sb_st["lat"], s=45, c="#dc2626", edgecolors="white", linewidths=0.8, zorder=5, label="BMKG stations (Sumbar + border)")
    cb = plt.colorbar(im, ax=ax, fraction=0.04, pad=0.02)
    cb.set_label("Raw GPM IMERG V07 6-Day Total (mm)")
    ax.set_xlim(98.4, 102.1)
    ax.set_ylim(-3.5, 1.2)
    ax.set_xlabel("Longitude (°E)")
    ax.set_ylabel("Latitude (°N)")
    ax.set_title("C. Raw GPM IMERG V07 Spatial Rainfall (23–28 Nov 2025)\nCovers all 17 Sumbar DAS clusters + Mentawai", fontsize=10.5, fontweight="bold")
    ax.legend(loc="lower left", fontsize=8)

    # Panel D: Hourly hyetograph over Sumbar (22-29 Nov 2025 WIB)
    ax = axes[1, 1]
    t_wib = hyeto["time_wib"]
    ax.fill_between(t_wib, 0, hyeto["sumbar_mean_mm_hr"], color="#2563eb", alpha=0.45, label="Sumbar Domain Mean (mm/hr)")
    ax.plot(t_wib, hyeto["sumbar_mean_mm_hr"], color="#1d4ed8", lw=1.2)
    ax.plot(t_wib, hyeto["sumbar_p95_mm_hr"], color="#f59e0b", lw=1.2, linestyle="--", label="Sumbar 95th Percentile (mm/hr)")
    ax.plot(t_wib, hyeto["sumbar_max_mm_hr"], color="#dc2626", lw=0.9, alpha=0.8, label="Sumbar Grid Max (mm/hr)")
    ax.set_ylabel("Hourly Rainfall Intensity (mm/hr)")
    ax.set_xlabel("Time (WIB = UTC+7, Nov 2025)")
    ax.set_title("D. Raw GPM IMERG V07 Hourly Storm Evolution over Sumbar\n(22–29 Nov 2025, WIB)", fontsize=10.5, fontweight="bold")
    ax.tick_params(axis="x", rotation=30, labelsize=8)
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, linestyle="--", alpha=0.35)

    plt.suptitle("Step 3 Audit: Raw NASA GPM IMERG V07 vs. BMKG Siklon Senyar Gauges", fontsize=13, fontweight="bold")
    plt.tight_layout()
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    root = _init_project_env()
    run_audit(root)
