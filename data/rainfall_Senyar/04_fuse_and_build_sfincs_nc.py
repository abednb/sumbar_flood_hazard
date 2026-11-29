"""
04_fuse_and_build_sfincs_nc.py
==============================
Step 4 of the Siklon Senyar (November 2025) rainfall preparation workflow.

Fuses hourly NASA GPM IMERG V07 gridded rainfall (`intermediate/gpm_imerg_v07_sumatera_...nc`)
with cleaned BMKG rain-gauge extreme records (`gauges/senyar_bmkg_all_daily.csv`) using the
empirically verified W1 observation window (`00:00 UTC D-1` to `00:00 UTC D` = `07:00 WIB D-1`
to `07:00 WIB D`, date-of-reading convention).

Methodology (Censored-Aware Log-Space Gaussian-Decayed Multiplicative Fusion):
  1. Snaps/resamples raw 0.10 deg GPM IMERG V07 bilinearly onto the exact authoritative
     0.05 deg Sumatera Barat rainfall reference grid (`data/rainfall/rainfall_rp100_hourly.nc`:
     lat -3.35..2.30, lon 98.60..104.50, 114x118, EPSG:4326).
  2. For each of the 7 storm UTC days (2025-11-22 00:00 UTC .. 2025-11-28 23:00 UTC = 168 hours,
     covering BMKG dates 2025-11-23..2025-11-28 + trailing 28 Nov UTC tail):
       - Computes bounded local multiplicative ratios R_i = clip(Gauge_i / max(GPM_i, 5.0), 0.5, 4.0)
         for all active Sumatera Barat gauges on that synoptic day.
       - Blends log(R_i) spatially using a Gaussian correlation kernel (L = 35 km in EPSG:32747)
         anchored to a conservative far-field background prior R_bg = 1.0 (w_bg = 0.05), so:
           * Monitored Sumbar catchments closely match BMKG daily ground truth.
           * Unmonitored DAS clusters (southern/eastern Sumbar, Mentawai) and the lull day
             (BMKG 2025-11-26) smoothly relax to pure GPM IMERG V07 with zero wild extrapolation.
       - Multiplies every hourly GPM intensity frame in UTC day d by F(x, y, d), preserving 100%
         of NASA GPM's real hourly cyclone rainband timing.
  3. Performs Leave-One-Out Cross-Validation (LOOCV) across all 32 Sumbar station-days.
  4. Exports two CF-1.8 NetCDF4 files matching the exact HydroMT-SFINCS pipeline contract:
       - output/rainfall_senyar2025_gpm_raw_hourly.nc  (unadjusted GPM IMERG V07 baseline)
       - output/rainfall_senyar2025_hourly.nc          (gauge-adjusted fused primary product)
     and copies the primary product to `data/rainfall/rainfall_senyar2025_hourly.nc`.

Usage:
    .\\.venv\\Scripts\\python.exe data\\rainfall_Senyar\\04_fuse_and_build_sfincs_nc.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Tuple

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyproj
import rioxarray  # noqa: F401
import xarray as xr
from rasterio.features import rasterize
from rasterio.transform import from_bounds


# Verified W1 alignment: BMKG Tanggal D = [D-1 00:00 UTC .. D 00:00 UTC) = [07:00 WIB D-1 .. 07:00 WIB D)
BMKG_UTC_OFFSET_HOURS = -24

# 7 full UTC days = 168 hourly steps covering BMKG 2025-11-23..2025-11-28 + trailing tail 2025-11-28 UTC
STORM_START_UTC = "2025-11-22 00:00:00"
STORM_END_UTC = "2025-11-28 23:00:00"

# Censored-aware Gaussian kernel fusion parameters (metric UTM EPSG:32747)
CORR_LENGTH_KM = 35.0      # Mesoscale orographic rainband decorrelation length (~3.5 GPM pixels)
BG_PRIOR_WEIGHT = 0.05     # Anchors far-field unmonitored regions to R_bg = 1.0 (pure GPM)
RATIO_MIN = 0.5
RATIO_MAX = 4.0
GPM_FLOOR_MM = 5.0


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


def _gaussian_log_ratio_field(
    grid_x_m: np.ndarray,
    grid_y_m: np.ndarray,
    st_x_m: np.ndarray,
    st_y_m: np.ndarray,
    st_ratios: np.ndarray,
    corr_length_km: float = CORR_LENGTH_KM,
    bg_weight: float = BG_PRIOR_WEIGHT,
) -> np.ndarray:
    """
    Computes smooth spatial multiplicative correction field F(y, x) via log-space
    Gaussian-decayed kernel blending anchored at R_bg = 1.0 (log R_bg = 0.0).
    """
    if len(st_ratios) == 0:
        return np.ones_like(grid_x_m, dtype=np.float64)

    L_m = corr_length_km * 1000.0
    two_L2 = 2.0 * (L_m ** 2)
    log_r = np.log(np.clip(st_ratios, RATIO_MIN, RATIO_MAX))

    num = np.zeros_like(grid_x_m, dtype=np.float64)
    den = np.full_like(grid_x_m, float(bg_weight), dtype=np.float64)

    for sx, sy, lr in zip(st_x_m, st_y_m, log_r):
        dist2 = (grid_x_m - sx) ** 2 + (grid_y_m - sy) ** 2
        w = np.exp(-dist2 / two_L2)
        num += w * lr
        den += w

    return np.exp(num / den)


def _compute_metrics(obs: np.ndarray, pred: np.ndarray) -> Dict[str, float]:
    err = pred - obs
    corr = float(np.corrcoef(obs, pred)[0, 1]) if len(obs) > 2 and np.std(pred) > 0 else float("nan")
    return {
        "n": int(len(obs)),
        "pearson_r": round(corr, 4),
        "rmse_mm": round(float(np.sqrt(np.mean(err ** 2))), 2),
        "mae_mm": round(float(np.mean(np.abs(err))), 2),
        "mean_obs_mm": round(float(obs.mean()), 2),
        "mean_pred_mm": round(float(pred.mean()), 2),
        "bias_ratio_obs_over_pred": round(float(obs.sum() / max(pred.sum(), 1e-6)), 4),
    }


def _export_sfincs_compatible_nc(
    precip_3d_t_lat_lon: np.ndarray,
    times: pd.DatetimeIndex,
    lats: np.ndarray,
    lons: np.ndarray,
    ref_spatial_ref: xr.DataArray,
    out_path: Path,
    long_name: str,
    description: str,
    global_attrs: Dict[str, object],
) -> None:
    """
    Exports NetCDF4 matching the exact schema of `data/rainfall/rainfall_rp100_hourly.nc`:
      - dims: (lat, lon, time) float64 with `spatial_ref` CF grid_mapping
      - units: mm/hr, zero NaNs, ascending lat & lon
    """
    # Transpose (time, lat, lon) -> (lat, lon, time) to mirror existing rainfall_rp*_hourly.nc
    arr_llt = np.transpose(precip_3d_t_lat_lon.astype(np.float64), (1, 2, 0))
    arr_llt = np.clip(np.nan_to_num(arr_llt, nan=0.0), 0.0, None)

    da = xr.DataArray(
        arr_llt,
        dims=("lat", "lon", "time"),
        coords={"lat": lats.astype(np.float64), "lon": lons.astype(np.float64), "time": times},
        name="precip",
        attrs={
            "units": "mm/hr",
            "long_name": long_name,
            "description": description,
            "grid_mapping": "spatial_ref",
        },
    )
    ds_out = xr.Dataset(
        {
            "spatial_ref": ref_spatial_ref.copy(),
            "precip": da,
        },
        attrs=global_attrs,
    )
    ds_out.to_netcdf(out_path)


def run_fusion_pipeline(project_root: Path) -> Dict[str, object]:
    work_dir = project_root / "data" / "rainfall_Senyar"
    inter_dir = work_dir / "intermediate"
    out_dir = work_dir / "output"
    qc_dir = work_dir / "qc_plots"
    out_dir.mkdir(parents=True, exist_ok=True)

    gpm_nc = inter_dir / "gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly.nc"
    gauge_csv = work_dir / "gauges" / "senyar_bmkg_all_daily.csv"
    ref_rp100_nc = project_root / "data" / "rainfall" / "rainfall_rp100_hourly.nc"
    das_gpkg = project_root / "data" / "das_clusters" / "sumbar_das_cluster.gpkg"

    ds_gpm = xr.open_dataset(gpm_nc)
    ds_ref = xr.open_dataset(ref_rp100_nc)
    gauges_all = pd.read_csv(gauge_csv)
    das_gdf = gpd.read_file(das_gpkg).to_crs("EPSG:4326")

    ref_lats = ds_ref["lat"].values.astype(np.float64)
    ref_lons = ds_ref["lon"].values.astype(np.float64)
    ref_spatial_ref = ds_ref["spatial_ref"]
    rp100_24h = ds_ref["precip"].sum(dim="time").values  # (lat, lon)

    # 1. Slice 7-day storm window (168 UTC hours) & resample raw GPM onto authoritative 0.05 deg grid
    da_storm_raw_01 = ds_gpm["precip"].sel(time=slice(STORM_START_UTC, STORM_END_UTC))
    if da_storm_raw_01.sizes["time"] != 168:
        raise ValueError(f"Expected 168 hourly frames for 2025-11-22..2025-11-28 UTC, got {da_storm_raw_01.sizes['time']}")

    da_raw_005 = da_storm_raw_01.interp(lat=ref_lats, lon=ref_lons, method="linear")
    raw_arr = np.clip(np.nan_to_num(da_raw_005.values.astype(np.float64), nan=0.0), 0.0, None)
    times_utc = pd.DatetimeIndex(da_raw_005["time"].values)

    # Project target grid coordinates to UTM 47S (EPSG:32747) for exact metric distance decay
    transformer = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32747", always_xy=True)
    lon2d, lat2d = np.meshgrid(ref_lons, ref_lats)
    grid_x_m, grid_y_m = transformer.transform(lon2d, lat2d)

    # Filter to authoritative Sumatera Barat gauges (18 stations, 32 station-days)
    sb_gauges = gauges_all[gauges_all["in_sumbar_domain"]].copy()
    sx_all, sy_all = transformer.transform(sb_gauges["lon"].values, sb_gauges["lat"].values)
    sb_gauges["x_m"] = sx_all
    sb_gauges["y_m"] = sy_all
    # Map BMKG reading date D -> UTC storm day D-1 (verified W1 window: -24h UTC)
    sb_gauges["utc_storm_day"] = (pd.to_datetime(sb_gauges["date"]) + pd.Timedelta(hours=BMKG_UTC_OFFSET_HOURS)).dt.strftime("%Y-%m-%d")

    # 2. Apply day-by-day multiplicative Gaussian-decayed fusion + Leave-One-Out Cross-Validation
    fused_arr = np.copy(raw_arr)
    utc_days = sorted(pd.Series(times_utc).dt.strftime("%Y-%m-%d").unique().tolist())
    daily_factors: Dict[str, np.ndarray] = {}
    val_records: List[Dict[str, object]] = []

    print("=== STEP 4: DAILY GAUGE-SATELLITE FUSION & LOOCV (VERIFIED W1 WINDOW) ===")
    for d_idx, utc_day in enumerate(utc_days):
        h0 = d_idx * 24
        h1 = h0 + 24
        day_raw_24h = raw_arr[h0:h1].sum(axis=0)  # (lat, lon)
        day_da = xr.DataArray(day_raw_24h, dims=("lat", "lon"), coords={"lat": ref_lats, "lon": ref_lons})

        day_g = sb_gauges[sb_gauges["utc_storm_day"] == utc_day].copy()
        bmkg_label_date = (pd.Timestamp(utc_day) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

        if len(day_g) == 0:
            factor_2d = np.ones_like(grid_x_m, dtype=np.float64)
            daily_factors[utc_day] = factor_2d
            print(f"  UTC {utc_day} (BMKG {bmkg_label_date}):  0 Sumbar gauges -> F = 1.00 (pure GPM IMERG V07)")
            continue

        # Sample raw GPM at each station on the 0.05 deg grid
        gpm_vals = np.array([
            float(day_da.interp(lat=float(r["lat"]), lon=float(r["lon"]), method="linear").values)
            for _, r in day_g.iterrows()
        ])
        obs_vals = day_g["rain_mm_day"].values.astype(np.float64)
        ratios = np.clip(obs_vals / np.maximum(gpm_vals, GPM_FLOOR_MM), RATIO_MIN, RATIO_MAX)

        st_x = day_g["x_m"].values
        st_y = day_g["y_m"].values

        factor_2d = _gaussian_log_ratio_field(grid_x_m, grid_y_m, st_x, st_y, ratios)
        daily_factors[utc_day] = factor_2d
        fused_arr[h0:h1] = raw_arr[h0:h1] * factor_2d[None, :, :]

        # In-sample & Leave-One-Out Cross-Validation (LOOCV) at each station
        fused_day_da = xr.DataArray(fused_arr[h0:h1].sum(axis=0), dims=("lat", "lon"), coords={"lat": ref_lats, "lon": ref_lons})
        for i, (_, r) in enumerate(day_g.iterrows()):
            insample_val = float(fused_day_da.interp(lat=float(r["lat"]), lon=float(r["lon"]), method="linear").values)
            # Leave station i out
            mask_loo = np.ones(len(day_g), dtype=bool)
            mask_loo[i] = False
            f_loo = float(
                _gaussian_log_ratio_field(
                    np.array([st_x[i]]), np.array([st_y[i]]),
                    st_x[mask_loo], st_y[mask_loo], ratios[mask_loo],
                )[0]
            )
            loo_val = gpm_vals[i] * f_loo
            val_records.append(
                {
                    "utc_storm_day": utc_day,
                    "bmkg_date": bmkg_label_date,
                    "station_name": r["station_name"],
                    "das_cluster": r["das_cluster"],
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "gauge_mm": round(float(obs_vals[i]), 2),
                    "gpm_raw_mm": round(float(gpm_vals[i]), 2),
                    "fused_insample_mm": round(insample_val, 2),
                    "fused_loocv_mm": round(loo_val, 2),
                    "applied_ratio": round(float(ratios[i]), 3),
                    "loo_ratio": round(f_loo, 3),
                }
            )

        print(
            f"  UTC {utc_day} (BMKG {bmkg_label_date}): {len(day_g):2d} Sumbar gauges | "
            f"median R={np.median(ratios):.2f}x | field F range=[{factor_2d.min():.2f}, {factor_2d.max():.2f}]"
        )

    val_df = pd.DataFrame(val_records)
    val_csv = inter_dir / "fusion_station_validation.csv"
    val_df.to_csv(val_csv, index=False)

    metrics_raw = _compute_metrics(val_df["gauge_mm"].values, val_df["gpm_raw_mm"].values)
    metrics_insample = _compute_metrics(val_df["gauge_mm"].values, val_df["fused_insample_mm"].values)
    metrics_loocv = _compute_metrics(val_df["gauge_mm"].values, val_df["fused_loocv_mm"].values)

    print("\n=== VALIDATION SUMMARY ACROSS ALL 32 SUMBAR STATION-DAYS ===")
    print(f"  Raw GPM IMERG V07 : r={metrics_raw['pearson_r']:+.3f} | RMSE={metrics_raw['rmse_mm']:5.1f} mm | MAE={metrics_raw['mae_mm']:5.1f} mm | G/Pred={metrics_raw['bias_ratio_obs_over_pred']:.2f}x")
    print(f"  Fused (LOOCV)     : r={metrics_loocv['pearson_r']:+.3f} | RMSE={metrics_loocv['rmse_mm']:5.1f} mm | MAE={metrics_loocv['mae_mm']:5.1f} mm | G/Pred={metrics_loocv['bias_ratio_obs_over_pred']:.2f}x")
    print(f"  Fused (In-Sample) : r={metrics_insample['pearson_r']:+.3f} | RMSE={metrics_insample['rmse_mm']:5.1f} mm | MAE={metrics_insample['mae_mm']:5.1f} mm | G/Pred={metrics_insample['bias_ratio_obs_over_pred']:.2f}x")

    # 3. Export BOTH SFINCS-compatible NetCDFs (raw GPM baseline & gauge-adjusted fused primary)
    raw_out_nc = out_dir / "rainfall_senyar2025_gpm_raw_hourly.nc"
    fused_out_nc = out_dir / "rainfall_senyar2025_hourly.nc"
    pipeline_nc = project_root / "data" / "rainfall" / "rainfall_senyar2025_hourly.nc"

    common_attrs = {
        "event_name": "Cyclone Senyar (Siklon Senyar, November 2025)",
        "time_zone": "UTC (WIB = UTC+7; 2025-11-22 00:00 UTC = 2025-11-22 07:00 WIB)",
        "storm_hours": 168,
        "recommended_sfincs_tref": "20251122 000000",
        "recommended_sfincs_tstart": "20251122 000000",
        "bmkg_alignment_convention": "W1 (-24h UTC): BMKG reading date D = [D-1 00:00 UTC .. D 00:00 UTC)",
        "source_satellite": "Google Earth Engine NASA/GPM_L3/IMERG_V07 (precipitation, provisional Late Run)",
        "source_gauges": "data_raw/rainfall/SenyarSumatera_siklontop5_harian.xlsx (18 Sumbar BMKG gauges, 32 records)",
        "conventions": "CF-1.8",
    }

    _export_sfincs_compatible_nc(
        raw_arr, times_utc, ref_lats, ref_lons, ref_spatial_ref, raw_out_nc,
        long_name="Hourly precipitation rate for Cyclone Senyar (Raw NASA GPM IMERG V07)",
        description="1-hourly NASA GPM IMERG V07 calibrated precipitation resampled onto Sumbar 0.05 deg grid without local BMKG gauge adjustment.",
        global_attrs={**common_attrs, "fusion_method": "none_raw_gpm_imerg_v07"},
    )

    _export_sfincs_compatible_nc(
        fused_arr, times_utc, ref_lats, ref_lons, ref_spatial_ref, fused_out_nc,
        long_name="Hourly precipitation rate for Cyclone Senyar (NASA GPM IMERG V07 + BMKG Gauge Fusion)",
        description=(
            f"1-hourly Cyclone Senyar precipitation fused from NASA GPM IMERG V07 and 18 Sumbar BMKG gauges "
            f"via log-space Gaussian-decayed multiplicative bias adjustment (L={CORR_LENGTH_KM:.0f} km, "
            f"w_bg={BG_PRIOR_WEIGHT}, R_bg=1.0, bounds=[{RATIO_MIN}, {RATIO_MAX}])."
        ),
        global_attrs={
            **common_attrs,
            "fusion_method": "log_space_gaussian_decayed_multiplicative_bias_correction",
            "fusion_corr_length_km": CORR_LENGTH_KM,
            "fusion_bg_prior_weight": BG_PRIOR_WEIGHT,
            "fusion_ratio_bounds": f"[{RATIO_MIN}, {RATIO_MAX}]",
            "loocv_rmse_mm": metrics_loocv["rmse_mm"],
            "loocv_pearson_r": metrics_loocv["pearson_r"],
        },
    )

    # Copy primary product into data/rainfall/ so HydroMT-SFINCS pipeline picks it up seamlessly
    pipeline_nc.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fused_out_nc, pipeline_nc)

    # 4. Per-DAS hydrological comparison: Senyar Peak 24h & 7-Day Total vs RP100 24h
    das_stats = _compute_per_das_summary(das_gdf, ref_lats, ref_lons, raw_arr, fused_arr, rp100_24h)
    das_csv = inter_dir / "senyar_vs_rp100_per_das_summary.csv"
    das_stats.to_csv(das_csv, index=False)

    print("\n=== PER-DAS RAINFALL SUMMARY: CYCLONE SENYAR (FUSED) vs. RP100 (24h) ===")
    print(das_stats[["ID_Cluster", "raw_gpm_7d_mean_mm", "fused_7d_mean_mm", "fused_7d_max_mm", "fused_peak24h_mean_mm", "rp100_24h_mean_mm", "ratio_7d_to_rp100"]].to_string(index=False))

    # Save machine-readable validation JSON
    summary = {
        "storm_window_utc": [STORM_START_UTC, STORM_END_UTC],
        "storm_hours": 168,
        "recommended_sfincs_params": {
            "return_periods": ["senyar2025"],
            "tref": "20251122 000000",
            "tstart": "20251122 000000",
            "storm_hours": 168,
            "recession_hours": None,
        },
        "fusion_parameters": {
            "window_convention": "W1 (-24h UTC = 07:00 WIB D-1 to 07:00 WIB D)",
            "corr_length_km": CORR_LENGTH_KM,
            "bg_prior_weight": BG_PRIOR_WEIGHT,
            "bg_prior_ratio": 1.0,
            "ratio_bounds": [RATIO_MIN, RATIO_MAX],
        },
        "validation_metrics_32_sumbar_station_days": {
            "raw_gpm_v07": metrics_raw,
            "fused_loocv_out_of_sample": metrics_loocv,
            "fused_insample": metrics_insample,
        },
        "outputs": {
            "raw_gpm_nc": str(raw_out_nc.relative_to(project_root)),
            "fused_primary_nc": str(fused_out_nc.relative_to(project_root)),
            "pipeline_ready_nc": str(pipeline_nc.relative_to(project_root)),
            "per_das_summary_csv": str(das_csv.relative_to(project_root)),
        },
    }
    json_path = inter_dir / "fusion_loocv_validation.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # 5. Generate QC validation plots
    _plot_fusion_validation(
        ref_lats, ref_lons, raw_arr, fused_arr, daily_factors["2025-11-27"],
        das_gdf, val_df, metrics_raw, metrics_loocv, metrics_insample,
        qc_dir / "03_senyar_fusion_validation.png",
    )
    _plot_das_comparison(das_stats, qc_dir / "04_senyar_vs_rp100_by_das.png")

    ds_gpm.close()
    ds_ref.close()

    print(f"\n[OK] Raw GPM NetCDF       : {raw_out_nc}")
    print(f"[OK] Fused NetCDF         : {fused_out_nc}")
    print(f"[OK] Pipeline-ready copy  : {pipeline_nc}")
    print(f"[OK] Validation JSON      : {json_path}")
    return summary


def _compute_per_das_summary(
    das_gdf: gpd.GeoDataFrame,
    lats: np.ndarray,
    lons: np.ndarray,
    raw_arr: np.ndarray,
    fused_arr: np.ndarray,
    rp100_24h: np.ndarray,
) -> pd.DataFrame:
    # Build affine transform matching ascending lats (flip to north-up for rasterize)
    dlat = abs(float(lats[1] - lats[0]))
    dlon = abs(float(lons[1] - lons[0]))
    h, w = len(lats), len(lons)
    transform = from_bounds(
        lons.min() - dlon / 2.0, lats.min() - dlat / 2.0,
        lons.max() + dlon / 2.0, lats.max() + dlat / 2.0,
        w, h,
    )

    raw_7d = raw_arr.sum(axis=0)[::-1, :]
    fused_7d = fused_arr.sum(axis=0)[::-1, :]
    rp100_nu = rp100_24h[::-1, :]

    # Rolling 24-hour maximum rainfall at every grid cell across the 168-hour event
    csum = np.concatenate([np.zeros((1, h, w)), np.cumsum(fused_arr, axis=0)], axis=0)
    fused_peak24 = np.max(csum[24:] - csum[:-24], axis=0)[::-1, :]
    fused_max1h = fused_arr.max(axis=0)[::-1, :]

    rows = []
    for _, r in das_gdf.sort_values("ID_Cluster").iterrows():
        mask = rasterize([(r.geometry, 1)], out_shape=(h, w), transform=transform, fill=0, all_touched=True) == 1
        if not np.any(mask):
            continue
        r7 = float(raw_7d[mask].mean())
        f7 = float(fused_7d[mask].mean())
        f7_max = float(fused_7d[mask].max())
        fp24 = float(fused_peak24[mask].mean())
        fp24_max = float(fused_peak24[mask].max())
        f1h_max = float(fused_max1h[mask].max())
        rp = float(rp100_nu[mask].mean())
        rows.append(
            {
                "ID_Cluster": str(r["ID_Cluster"]),
                "raw_gpm_7d_mean_mm": round(r7, 1),
                "fused_7d_mean_mm": round(f7, 1),
                "fused_7d_max_mm": round(f7_max, 1),
                "fused_peak24h_mean_mm": round(fp24, 1),
                "fused_peak24h_max_mm": round(fp24_max, 1),
                "fused_max_1h_mm_hr": round(f1h_max, 1),
                "rp100_24h_mean_mm": round(rp, 1),
                "ratio_7d_to_rp100": round(f7 / max(rp, 1.0), 2),
                "ratio_peak24h_to_rp100": round(fp24 / max(rp, 1.0), 2),
            }
        )
    return pd.DataFrame(rows)


def _plot_fusion_validation(
    lats: np.ndarray,
    lons: np.ndarray,
    raw_arr: np.ndarray,
    fused_arr: np.ndarray,
    factor_peak_day: np.ndarray,
    das_gdf: gpd.GeoDataFrame,
    val_df: pd.DataFrame,
    m_raw: Dict[str, float],
    m_loo: Dict[str, float],
    m_in: Dict[str, float],
    out_path: Path,
) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(15.5, 11.8))

    raw_7d = raw_arr.sum(axis=0)
    fused_7d = fused_arr.sum(axis=0)
    vmax_7d = max(750.0, float(np.percentile(fused_7d, 99.5)))

    # Panel A: Raw GPM 7-day total
    ax = axes[0, 0]
    im1 = ax.pcolormesh(lons, lats, raw_7d, cmap="YlGnBu", shading="auto", vmin=0, vmax=vmax_7d)
    das_gdf.boundary.plot(ax=ax, color="#111827", lw=0.7)
    ax.set_xlim(98.5, 102.1); ax.set_ylim(-3.4, 1.1)
    plt.colorbar(im1, ax=ax, fraction=0.04, pad=0.02, label="7-Day Total (mm)")
    ax.set_title("A. Raw NASA GPM IMERG V07 (7-Day Total)\n22–28 Nov 2025 UTC (Unadjusted Baseline)", fontsize=10.5, fontweight="bold")
    ax.set_xlabel("Longitude (°E)"); ax.set_ylabel("Latitude (°N)")

    # Panel B: Fused GPM + BMKG 7-day total
    ax = axes[0, 1]
    im2 = ax.pcolormesh(lons, lats, fused_7d, cmap="YlGnBu", shading="auto", vmin=0, vmax=vmax_7d)
    das_gdf.boundary.plot(ax=ax, color="#111827", lw=0.7)
    st_sum = val_df.groupby(["station_name", "lat", "lon"], as_index=False)["gauge_mm"].sum()
    ax.scatter(st_sum["lon"], st_sum["lat"], s=36, c="#dc2626", edgecolors="white", lw=0.7, zorder=5, label="BMKG Sumbar gauges (18)")
    ax.set_xlim(98.5, 102.1); ax.set_ylim(-3.4, 1.1)
    plt.colorbar(im2, ax=ax, fraction=0.04, pad=0.02, label="7-Day Total (mm)")
    ax.set_title("B. Fused GPM + BMKG Gauge-Adjusted (7-Day Total)\nMonitored Basins Corrected; Unmonitored Relax to GPM", fontsize=10.5, fontweight="bold")
    ax.legend(loc="lower left", fontsize=8.5)
    ax.set_xlabel("Longitude (°E)"); ax.set_ylabel("Latitude (°N)")

    # Panel C: Spatial bias factor field on Peak Day 2 (UTC 2025-11-27 / BMKG 2025-11-28)
    ax = axes[1, 0]
    im3 = ax.pcolormesh(lons, lats, factor_peak_day, cmap="RdYlBu_r", shading="auto", vmin=1.0, vmax=3.8)
    das_gdf.boundary.plot(ax=ax, color="#111827", lw=0.7)
    d28 = val_df[val_df["bmkg_date"] == "2025-11-28"]
    ax.scatter(d28["lon"], d28["lat"], s=55, c=d28["applied_ratio"], cmap="RdYlBu_r", vmin=1.0, vmax=3.8, edgecolors="black", lw=0.9, zorder=5)
    ax.set_xlim(98.5, 102.1); ax.set_ylim(-3.4, 1.1)
    plt.colorbar(im3, ax=ax, fraction=0.04, pad=0.02, label="Multiplicative Factor F(x,y)")
    ax.set_title("C. Gaussian-Decayed Bias Factor on Peak Day 2 (BMKG 28 Nov)\nSmooth Decay to F=1.0 Beyond L=35 km (No Far-Field Extrapolation)", fontsize=10.5, fontweight="bold")
    ax.set_xlabel("Longitude (°E)"); ax.set_ylabel("Latitude (°N)")

    # Panel D: Before/After + LOOCV Scatter Plot
    ax = axes[1, 1]
    ax.scatter(val_df["gauge_mm"], val_df["gpm_raw_mm"], s=45, color="#9ca3af", alpha=0.8, marker="o",
               label=f"Raw GPM V07 (r={m_raw['pearson_r']:.2f}, RMSE={m_raw['rmse_mm']:.1f} mm)")
    ax.scatter(val_df["gauge_mm"], val_df["fused_loocv_mm"], s=52, color="#2563eb", alpha=0.85, marker="^",
               label=f"Fused Out-of-Sample LOOCV (r={m_loo['pearson_r']:.2f}, RMSE={m_loo['rmse_mm']:.1f} mm)")
    ax.scatter(val_df["gauge_mm"], val_df["fused_insample_mm"], s=42, color="#dc2626", alpha=0.85, marker="s",
               label=f"Fused In-Sample (r={m_in['pearson_r']:.2f}, RMSE={m_in['rmse_mm']:.1f} mm)")
    lim = 245
    ax.plot([0, lim], [0, lim], "k--", lw=1.0, label="1:1 Line")
    ax.set_xlim(0, lim); ax.set_ylim(0, lim)
    ax.set_xlabel("Observed BMKG Gauge Daily Rainfall (mm/day)")
    ax.set_ylabel("Gridded Daily Rainfall Estimate (mm/day)")
    ax.set_title("D. Validation Across All 32 Sumatera Barat Station-Days", fontsize=10.5, fontweight="bold")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, linestyle="--", alpha=0.35)

    plt.suptitle("Step 4 Validation: NASA GPM IMERG V07 + BMKG Siklon Senyar Gauge Fusion", fontsize=13, fontweight="bold")
    plt.tight_layout()
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def _plot_das_comparison(das_stats: pd.DataFrame, out_path: Path) -> None:
    df = das_stats.sort_values("fused_7d_mean_mm", ascending=True)
    y = np.arange(len(df))
    fig, ax = plt.subplots(figsize=(12.5, 7.2))
    h = 0.27
    ax.barh(y + h, df["fused_7d_mean_mm"], height=h, color="#1d4ed8", label="Siklon Senyar Fused 7-Day Mean (mm)")
    ax.barh(y, df["rp100_24h_mean_mm"], height=h, color="#f59e0b", label="Design Storm RP100 24-Hr Mean (mm)")
    ax.barh(y - h, df["fused_peak24h_mean_mm"], height=h, color="#10b981", label="Siklon Senyar Fused Peak 24-Hr Mean (mm)")
    ax.set_yticks(y)
    ax.set_yticklabels(df["ID_Cluster"], fontsize=9)
    ax.set_xlabel("Catchment-Mean Rainfall Depth (mm)")
    ax.set_title("Cyclone Senyar (Nov 2025, Fused GPM+BMKG) vs. Existing RP100 24h Design Storm Across All 17 Sumbar DAS", fontsize=11.5, fontweight="bold")
    ax.legend(loc="lower right", fontsize=9.5)
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    plt.tight_layout()
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    root = _init_project_env()
    run_fusion_pipeline(root)
