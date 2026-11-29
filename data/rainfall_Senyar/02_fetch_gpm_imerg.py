"""
02_fetch_gpm_imerg.py
=====================
Step 2 of the Siklon Senyar (November 2025) rainfall preparation workflow.

Downloads NASA GPM IMERG V07 (`NASA/GPM_L3/IMERG_V07`, calibrated `precipitation` band in mm/hr)
via Google Earth Engine's `ee.data.computePixels` REST streaming endpoint for the Cyclone Senyar
window + 1-day buffers (`2025-11-22 00:00 UTC` through `2025-11-29 23:30 UTC`, 8 full days = 192
hourly intervals = 384 half-hourly frames).

Why wider Sumatera extent (`95.0E–104.6E`, `-3.5S–5.8N`, native `0.1°` GPM pixel centers):
  1. Native pixel centers (`x.05`, `y.05`) match NASA GPM IMERG V07B without regridding distortion.
  2. Covers ALL 62 BMKG stations across Sumatera Barat, Sumatera Utara, and Aceh so Step 3 can
     empirically verify the exact UTC/WIB 24-hour observation window against 90 station-day records.
  3. Only 96 x 93 pixels per hour (~7 MB total for all 192 hours), streaming directly in ~20-40s
     without waiting for Google Drive exports.

Outputs:
  - raw_gpm/gpm_imerg_v07_YYYYMMDD_utc_hourly.tif                 (8 daily 24-band GeoTIFFs, mm/hr)
  - intermediate/gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly.nc  (compiled CF NetCDF)
  - intermediate/gpm_fetch_metadata.json                          (provenance & image-count QA)

Usage (from project root, using workspace .venv):
    .\\.venv\\Scripts\\python.exe data\\rainfall_Senyar\\02_fetch_gpm_imerg.py --project YOUR_GEE_PROJECT_ID
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import rasterio
import rioxarray  # noqa: F401
import xarray as xr
from tqdm import tqdm


def _import_ee():
    """Lazy-imports Google Earth Engine API only when GEE streaming is requested."""
    try:
        import ee
        return ee
    except ImportError as exc:
        raise ImportError(
            "Package 'earthengine-api' is not installed in the active Python environment. "
            "Install it with `uv pip install --python .\\.venv\\Scripts\\python.exe --no-upgrade earthengine-api`, "
            "or use `--from-local-tif` / `LOCAL_GEE_TIF` with a GeoTIFF exported from GEE Code Editor."
        ) from exc


COLLECTION_ID = "NASA/GPM_L3/IMERG_V07"
BAND_NAME = "precipitation"  # Calibrated multi-satellite + gauge rate [mm/hr]

# Native 0.1 deg GPM IMERG pixel grid covering Aceh, Sumut, Sumbar, Mentawai, Riau/Jambi borders
# Pixel centers: lon 95.05..104.55 (96 cols), lat 5.75..-3.45 (93 rows)
LON_MIN = 95.0
LAT_MAX = 5.8
RES_DEG = 0.1
GRID_WIDTH = 96   # 95.0 -> 104.6 E
GRID_HEIGHT = 93  # 5.8 -> -3.5 N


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


def init_gee(project_id: Optional[str] = None) -> str:
    """Initialize Google Earth Engine using explicit project, env var, or default GEE config."""
    ee = _import_ee()
    resolved = project_id or os.environ.get("GEE_PROJECT") or os.environ.get("EE_PROJECT")
    if resolved:
        ee.Initialize(project=resolved)
        return resolved
    ee.Initialize()
    return "(default GEE config)"


def build_daily_hourly_image(day_utc: datetime):
    """
    Aggregates 48 half-hourly IMERG frames (`mm/hr`) for one UTC day into a 24-band hourly
    `ee.Image` (`h00`..`h23`, units `mm/hr`).
    Because each 30-min rate r_1, r_2 [mm/hr] spans 0.5 hr, total 1-hr depth is 0.5*r_1 + 0.5*r_2,
    so the exact hourly intensity [mm/hr] is the arithmetic mean of the two half-hourly frames.
    """
    ee = _import_ee()
    col = ee.ImageCollection(COLLECTION_ID).select(BAND_NAME)
    hourly_imgs = []
    for hr in range(24):
        t0 = day_utc + timedelta(hours=hr)
        t1 = t0 + timedelta(hours=1)
        sub = col.filterDate(t0.strftime("%Y-%m-%dT%H:%M:%SZ"), t1.strftime("%Y-%m-%dT%H:%M:%SZ"))
        # Mean of two 30-min rates [mm/hr]; unmask(0) ensures clean numeric grid if a frame is masked
        hr_img = sub.mean().unmask(0.0).toFloat().rename(f"h{hr:02d}")
        hourly_imgs.append(hr_img)
    return ee.Image.cat(hourly_imgs)


def fetch_gpm_imerg(
    project_root: Path,
    start_date: str = "2025-11-22",
    end_date: str = "2025-11-29",
    project_id: Optional[str] = None,
    overwrite: bool = False,
) -> Path:
    ee = _import_ee()
    work_dir = project_root / "data" / "rainfall_Senyar"
    raw_dir = work_dir / "raw_gpm"
    inter_dir = work_dir / "intermediate"
    raw_dir.mkdir(parents=True, exist_ok=True)
    inter_dir.mkdir(parents=True, exist_ok=True)

    active_proj = init_gee(project_id)
    print(f"[GEE] Initialized successfully (project={active_proj})")

    d0 = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1 = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    n_days = (d1 - d0).days + 1
    days = [d0 + timedelta(days=i) for i in range(n_days)]

    # Verify total half-hourly frame availability in GEE
    end_excl = (d1 + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    full_col = ee.ImageCollection(COLLECTION_ID).filterDate(f"{start_date}T00:00:00Z", end_excl)
    total_frames = int(full_col.size().getInfo())
    expected_frames = n_days * 48
    print(f"[GEE] {COLLECTION_ID} frames found ({start_date}..{end_date} UTC): {total_frames}/{expected_frames}")
    if total_frames == 0:
        raise RuntimeError(f"No images found in {COLLECTION_ID} for {start_date}..{end_date} UTC!")

    # Sample first & last image metadata for provenance
    first_img = ee.Image(full_col.first())
    first_idx = str(first_img.get("system:index").getInfo())
    status_val = first_img.get("status").getInfo() if "status" in first_img.propertyNames().getInfo() else "unknown"

    grid_spec = {
        "dimensions": {"width": GRID_WIDTH, "height": GRID_HEIGHT},
        "affineTransform": {
            "scaleX": RES_DEG,
            "shearX": 0.0,
            "translateX": LON_MIN,
            "shearY": 0.0,
            "scaleY": -RES_DEG,
            "translateY": LAT_MAX,
        },
        "crsCode": "EPSG:4326",
    }

    daily_tifs: List[Path] = []
    day_frame_counts: Dict[str, int] = {}

    for day_dt in tqdm(days, desc="Downloading GPM IMERG V07 UTC days"):
        ymd = day_dt.strftime("%Y%m%d")
        ymd_iso = day_dt.strftime("%Y-%m-%d")
        tif_path = raw_dir / f"gpm_imerg_v07_{ymd}_utc_hourly.tif"

        t0_str = day_dt.strftime("%Y-%m-%dT00:00:00Z")
        t1_str = (day_dt + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
        day_cnt = int(ee.ImageCollection(COLLECTION_ID).filterDate(t0_str, t1_str).size().getInfo())
        day_frame_counts[ymd_iso] = day_cnt
        if day_cnt < 48:
            print(f"  [WARNING] {ymd_iso} UTC has only {day_cnt}/48 half-hourly frames!")

        if tif_path.exists() and not overwrite:
            daily_tifs.append(tif_path)
            continue

        img_24h = build_daily_hourly_image(day_dt)
        raw_bytes = ee.data.computePixels(
            {
                "expression": img_24h,
                "fileFormat": "GEO_TIFF",
                "grid": grid_spec,
            }
        )
        tif_path.write_bytes(raw_bytes)
        daily_tifs.append(tif_path)

    # Compile all daily GeoTIFFs into one CF-compliant UTC hourly NetCDF
    arrays: List[np.ndarray] = []
    timestamps: List[pd.Timestamp] = []
    lats: Optional[np.ndarray] = None
    lons: Optional[np.ndarray] = None

    for day_dt, tif_path in zip(days, daily_tifs):
        with rasterio.open(tif_path) as src:
            arr = src.read().astype(np.float32)  # (24, H, W)
            if lats is None:
                # Pixel centers; flip so lat is strictly ascending (-3.45 .. +5.75) matching repo convention
                rows = np.arange(src.height)
                cols = np.arange(src.width)
                xs, _ = rasterio.transform.xy(src.transform, np.zeros_like(cols), cols, offset="center")
                _, ys = rasterio.transform.xy(src.transform, rows, np.zeros_like(rows), offset="center")
                lons = np.round(np.array(xs, dtype=np.float64), 4)
                lats_raw = np.round(np.array(ys, dtype=np.float64), 4)
                flip_lat = lats_raw[0] > lats_raw[-1]
                lats = lats_raw[::-1] if flip_lat else lats_raw
            else:
                flip_lat = True  # scaleY is negative

            if flip_lat:
                arr = arr[:, ::-1, :]
            arrays.append(arr)
            for hr in range(24):
                timestamps.append(pd.Timestamp(day_dt.replace(tzinfo=None) + timedelta(hours=hr)))

    full_cube = np.concatenate(arrays, axis=0)  # (time, lat, lon)
    full_cube = np.clip(np.nan_to_num(full_cube, nan=0.0), 0.0, None)

    da = xr.DataArray(
        full_cube,
        dims=("time", "lat", "lon"),
        coords={
            "time": pd.DatetimeIndex(timestamps),
            "lat": lats,
            "lon": lons,
        },
        name="precip",
        attrs={
            "units": "mm/hr",
            "long_name": "NASA GPM IMERG V07 calibrated hourly precipitation rate (UTC)",
            "source_collection": COLLECTION_ID,
            "source_band": BAND_NAME,
            "time_zone": "UTC",
        },
    )
    da = da.rio.set_spatial_dims(x_dim="lon", y_dim="lat").rio.write_crs("EPSG:4326")

    ds_out = da.to_dataset(name="precip")
    ds_out.attrs = {
        "title": "NASA GPM IMERG V07 Hourly Precipitation for Cyclone Senyar (Sumatera)",
        "source": f"Google Earth Engine {COLLECTION_ID} ({BAND_NAME})",
        "first_granule_index": first_idx,
        "granule_status": str(status_val),
        "time_range_utc": f"{start_date}T00:00:00Z to {end_date}T23:00:00Z",
        "native_resolution_deg": RES_DEG,
        "conventions": "CF-1.8",
    }

    nc_out = inter_dir / f"gpm_imerg_v07_sumatera_{start_date.replace('-', '')}_{end_date.replace('-', '')}_utc_hourly.nc"
    ds_out.to_netcdf(nc_out)

    meta = {
        "collection": COLLECTION_ID,
        "band": BAND_NAME,
        "first_granule_index": first_idx,
        "granule_status": str(status_val),
        "start_date_utc": start_date,
        "end_date_utc": end_date,
        "total_half_hourly_frames": total_frames,
        "expected_half_hourly_frames": expected_frames,
        "daily_frame_counts": day_frame_counts,
        "grid_shape_time_lat_lon": list(full_cube.shape),
        "lat_bounds": [float(lats.min()), float(lats.max())],
        "lon_bounds": [float(lons.min()), float(lons.max())],
        "max_hourly_mm_hr": float(full_cube.max()),
        "max_event_total_mm": float(full_cube.sum(axis=0).max()),
        "output_nc": str(nc_out.relative_to(project_root)),
    }
    meta_path = inter_dir / "gpm_fetch_metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print("\n=== STEP 2 COMPLETE: NASA GPM IMERG V07 DOWNLOADED & COMPILED ===")
    print(f"Compiled NetCDF    : {nc_out}")
    print(f"Grid (T, Lat, Lon) : {full_cube.shape}")
    print(f"Max hourly rate    : {meta['max_hourly_mm_hr']:.2f} mm/hr")
    print(f"Max 8-day total    : {meta['max_event_total_mm']:.1f} mm")
    print(f"Metadata JSON      : {meta_path}")
    return nc_out


def compile_from_local_tif(
    project_root: Path,
    local_tif: Path,
    start_date: str = "2025-11-22",
    end_date: str = "2025-11-29",
) -> Path:
    """
    Compiles a 192-band hourly GeoTIFF exported from Google Earth Engine Code Editor
    (`gee_code_editor_export_gpm.js`) into the exact same CF-compliant UTC hourly NetCDF.
    """
    work_dir = project_root / "data" / "rainfall_Senyar"
    inter_dir = work_dir / "intermediate"
    inter_dir.mkdir(parents=True, exist_ok=True)

    if not local_tif.exists():
        raise FileNotFoundError(f"Local GPM GeoTIFF not found: {local_tif}")

    d0 = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1 = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    n_days = (d1 - d0).days + 1
    expected_hours = n_days * 24

    with rasterio.open(local_tif) as src:
        arr = src.read().astype(np.float32)  # (T, H, W)
        band_desc = list(src.descriptions or [])
        rows = np.arange(src.height)
        cols = np.arange(src.width)
        xs, _ = rasterio.transform.xy(src.transform, np.zeros_like(cols), cols, offset="center")
        _, ys = rasterio.transform.xy(src.transform, rows, np.zeros_like(rows), offset="center")
        lons = np.round(np.array(xs, dtype=np.float64), 4)
        lats_raw = np.round(np.array(ys, dtype=np.float64), 4)
        if lats_raw[0] > lats_raw[-1]:
            lats = lats_raw[::-1]
            arr = arr[:, ::-1, :]
        else:
            lats = lats_raw

    if arr.shape[0] != expected_hours:
        raise ValueError(f"Expected {expected_hours} hourly bands ({start_date}..{end_date}), got {arr.shape[0]} in {local_tif.name}")

    timestamps = [pd.Timestamp(d0.replace(tzinfo=None) + timedelta(hours=hr)) for hr in range(expected_hours)]
    full_cube = np.clip(np.nan_to_num(arr, nan=0.0), 0.0, None)

    da = xr.DataArray(
        full_cube,
        dims=("time", "lat", "lon"),
        coords={"time": pd.DatetimeIndex(timestamps), "lat": lats, "lon": lons},
        name="precip",
        attrs={
            "units": "mm/hr",
            "long_name": "NASA GPM IMERG V07 calibrated hourly precipitation rate (UTC)",
            "source_collection": COLLECTION_ID,
            "source_band": BAND_NAME,
            "time_zone": "UTC",
        },
    )
    da = da.rio.set_spatial_dims(x_dim="lon", y_dim="lat").rio.write_crs("EPSG:4326")
    ds_out = da.to_dataset(name="precip")
    ds_out.attrs = {
        "title": "NASA GPM IMERG V07 Hourly Precipitation for Cyclone Senyar (Sumatera)",
        "source": f"Google Earth Engine Code Editor export ({COLLECTION_ID} / {BAND_NAME})",
        "source_local_file": str(local_tif.name),
        "time_range_utc": f"{start_date}T00:00:00Z to {end_date}T23:00:00Z",
        "native_resolution_deg": RES_DEG,
        "conventions": "CF-1.8",
    }

    nc_out = inter_dir / f"gpm_imerg_v07_sumatera_{start_date.replace('-', '')}_{end_date.replace('-', '')}_utc_hourly.nc"
    ds_out.to_netcdf(nc_out)

    meta = {
        "collection": COLLECTION_ID,
        "band": BAND_NAME,
        "ingestion_mode": "local_gee_code_editor_geotiff",
        "source_local_tif": str(local_tif.relative_to(project_root)),
        "first_band_desc": band_desc[0] if band_desc else None,
        "last_band_desc": band_desc[-1] if band_desc else None,
        "start_date_utc": start_date,
        "end_date_utc": end_date,
        "grid_shape_time_lat_lon": list(full_cube.shape),
        "lat_bounds": [float(lats.min()), float(lats.max())],
        "lon_bounds": [float(lons.min()), float(lons.max())],
        "max_hourly_mm_hr": float(full_cube.max()),
        "max_event_total_mm": float(full_cube.sum(axis=0).max()),
        "output_nc": str(nc_out.relative_to(project_root)),
    }
    meta_path = inter_dir / "gpm_fetch_metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print("\n=== STEP 2 COMPLETE (FROM LOCAL GEE GEOTIFF) ===")
    print(f"Compiled NetCDF    : {nc_out}")
    print(f"Grid (T, Lat, Lon) : {full_cube.shape}")
    print(f"Max hourly rate    : {meta['max_hourly_mm_hr']:.2f} mm/hr")
    print(f"Max 8-day total    : {meta['max_event_total_mm']:.1f} mm")
    print(f"Metadata JSON      : {meta_path}")
    return nc_out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch NASA GPM IMERG V07 hourly rainfall from Google Earth Engine.")
    parser.add_argument("--project", type=str, default=None, help="Google Cloud / Earth Engine Project ID")
    parser.add_argument("--start", type=str, default="2025-11-22", help="Start UTC date (YYYY-MM-DD)")
    parser.add_argument("--end", type=str, default="2025-11-29", help="End UTC date (YYYY-MM-DD, inclusive)")
    parser.add_argument("--overwrite", action="store_true", help="Re-download existing daily GeoTIFFs")
    parser.add_argument(
        "--from-local-tif",
        type=str,
        default=None,
        help="Compile a local 192-band GeoTIFF exported from GEE Code Editor instead of calling GEE API",
    )
    args = parser.parse_args()

    root = _init_project_env()
    if args.from_local_tif:
        compile_from_local_tif(
            project_root=root,
            local_tif=Path(args.from_local_tif),
            start_date=args.start,
            end_date=args.end,
        )
    else:
        fetch_gpm_imerg(
            project_root=root,
            start_date=args.start,
            end_date=args.end,
            project_id=args.project,
            overwrite=args.overwrite,
        )
