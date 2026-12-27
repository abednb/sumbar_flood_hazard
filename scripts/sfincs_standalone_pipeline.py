"""
Universal Standalone SFINCS Automated Pipeline for Flood Hazard Modeling
========================================================================
Supports any regional watershed cluster (e.g., Sumbar, Java, Kalimantan, global)
with dynamic CRS, flexible cluster identifier matching, automated data chipping,
subgrid river burning, rigorous boundary conditioning, and 3-tier flood hazard classification.
"""

import gc
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import geopandas as gpd
import numpy as np
import pandas as pd
import pyproj
import rasterio
import rasterio.mask
import rasterio.warp
import rasterio.windows
import xarray as xr
from scipy import ndimage
import hydromt
from hydromt_sfincs import SfincsModel, utils

# Ensure script directory and environment helper are loaded
script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env
from flood_core import (
    burn_rivers_safe_into_dem,
    detect_domain_outflows,
    extract_major_lake_cores_and_masks,
    fill_coastal_nodata_block,
    postprocess_sfincs_hazard_unified,
    refine_flood_depth_tile,
    sanitize_dem_array,
)
from geo_utils import (
    STANDARD_RECESSION_HOURS,
    cn2_to_cn1,
    cn2_to_cn3,
    compute_wmo_arf,
    get_dynamic_recession_hours,
)
from perka_bnpb_classification import classify_perka_bnpb
from qa_checks import check_roughness, check_boundaries, check_peak_timing, volume_balance, run_all_qa
from tuning_config import (
    format_tuning_summary,
    get_river_profile_spec,
    resolve_das_tuning,
)
from validate_against_survey import validate_flood_map


def _release_hydromt_log_handlers(target_dir: Optional[Union[str, Path]] = None) -> int:
    """
    Closes and removes leaked HydroMT logging.FileHandler instances (especially on Windows).
    HydroMT's Model.set_root() attaches a FileHandler to hydromt.log on a module-level logger
    and never closes it automatically; in long-lived Jupyter kernels this triggers
    WinError 32 when a subsequent `hydromt build --fo` subprocess tries to unlink hydromt.log.
    """
    target_resolved = Path(target_dir).resolve() if target_dir is not None else None
    closed = 0
    loggers = [logging.getLogger()]
    for lg in list(logging.root.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger):
            loggers.append(lg)

    for lg in loggers:
        for handler in list(lg.handlers):
            if not isinstance(handler, logging.FileHandler):
                continue
            fname = getattr(handler, "baseFilename", "")
            if not fname:
                continue
            fpath = Path(fname)
            should_close = fpath.name.lower() == "hydromt.log"
            if should_close and target_resolved is not None:
                try:
                    fpath.resolve().relative_to(target_resolved)
                except ValueError:
                    should_close = False
            if should_close:
                try:
                    handler.flush()
                except Exception:
                    pass
                try:
                    handler.close()
                except Exception:
                    pass
                lg.removeHandler(handler)
                closed += 1
    if closed:
        gc.collect()
    return closed


def normalize_cluster_id(raw_val) -> str:
    """Universal normalizer for cluster identifiers across any project or region."""
    if raw_val is None:
        return ""
    val_str = str(raw_val).strip()
    if val_str.endswith(".0"):
        val_str = val_str[:-2]
    return val_str


def find_cluster_geometry(
    das_gdf: gpd.GeoDataFrame,
    target_id: str,
    id_column: str = "ID_Cluster",
) -> Tuple[gpd.GeoDataFrame, str]:
    """
    Finds the cluster row matching target_id with strict unambiguous validation.
    Normalizes 'DAS_101' ≡ '101' ≡ 'DAS101'.
    Raises ValueError if more than one row matches, or if no match is found.
    """
    if das_gdf.empty:
        raise ValueError("The provided cluster GeoDataFrame is empty.")

    target_str = str(target_id).strip()

    def strip_das_prefix(s) -> str:
        t = str(s).strip()
        for prefix in ["DAS_", "DAS", "das_", "das", "Das_", "Das"]:
            if t.startswith(prefix):
                return t[len(prefix):].strip()
        return t

    target_core = strip_das_prefix(target_str)
    target_alphanum = "".join(filter(str.isalnum, target_str)).lower()
    target_core_alphanum = "".join(filter(str.isalnum, target_core)).lower()

    # Prioritize user-specified id_column, followed by known candidate columns
    priority_cols = [id_column, "ID_Cluster", "id_cluster", "das_id", "DAS_ID", "Cluster_ID", "cluster_id", "KODE_DAS"]
    cand_cols = []
    for c in priority_cols:
        if c in das_gdf.columns and c not in cand_cols:
            cand_cols.append(c)

    if not cand_cols:
        raise KeyError(f"Identifier column '{id_column}' not found in GeoDataFrame. Available columns: {list(das_gdf.columns)}")

    for col in cand_cols:
        col_series = das_gdf[col].apply(normalize_cluster_id)

        # Match criteria in order of specificity
        # 1. Exact string match
        mask = col_series == target_str
        # 2. Match with 'DAS_' prefix variations
        if not mask.any():
            mask = col_series.apply(lambda x: f"DAS_{x}") == target_str
        if not mask.any():
            mask = col_series == f"DAS_{target_str}"
        # 3. Match stripped core values
        if not mask.any():
            mask = col_series.apply(strip_das_prefix) == target_core
        # 4. Alphanumeric match
        if not mask.any():
            col_core_alphanum = col_series.apply(lambda x: "".join(filter(str.isalnum, strip_das_prefix(x))).lower())
            mask = col_core_alphanum == target_core_alphanum

        match_count = int(mask.sum())
        if match_count == 1:
            matched_val = col_series[mask].iloc[0]
            print(f"[OK] Unambiguously matched cluster '{target_id}' in column '{col}' -> '{matched_val}'")
            return das_gdf[mask].copy(), target_str
        elif match_count > 1:
            matched_vals = col_series[mask].tolist()
            raise ValueError(
                f"Ambiguous match: Found {match_count} rows matching '{target_id}' in column '{col}': {matched_vals}. "
                f"Please specify an exact unique identifier."
            )

    sample_ids = [normalize_cluster_id(x) for x in das_gdf[cand_cols[0]].head(10)]
    raise ValueError(
        f"Cluster '{target_id}' was not found in dataset.\n"
        f"Searched candidate columns {cand_cols}.\n"
        f"Available sample IDs in column '{cand_cols[0]}': {sample_ids}..."
    )


def find_elevation_dem_path(explicit_path: Optional[Union[str, Path]] = None) -> Path:
    """
    Finds the regional elevation DEM raster unambiguously across ANY Indonesian province
    (supports both native 30 m FABDEM, DEMNAS 8.3 m, LiDAR DTMs, and projected DEMs).
    Rejects ambiguous multi-file folders so the wrong DEM is never silently picked.
    """
    if explicit_path and str(explicit_path).strip().lower() not in {"", "auto", "none"}:
        p = Path(explicit_path).resolve()
        if p.exists():
            return p
        raise FileNotFoundError(f"Explicitly specified DEM not found at: {p}")

    # 1. Standard province-agnostic filenames + Sumbar backward-compatible default
    candidates = [
        Path("data/dem_source.tif"),
        Path("data/fabdem_30m.tif"),
        Path("data_raw/fabdem/FABDEM30m_Sumbar.tif"),
        Path("data/fabdem_reprojected.tif"),
        Path("data/dem_reprojected.tif"),
        Path("data/dem.tif"),
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()

    # 2. Portable auto-discovery for colleagues running another province:
    #    accept ONLY if there is unambiguously ONE elevation GeoTIFF inside data_raw/fabdem or data_raw/dem
    #    (automatically ignores visualization derivatives like *_hillshade.tif, *_slope.tif, *_aspect.tif)
    _ignore_tokens = ("hillshade", "slope", "aspect")
    for search_dir in (Path("data_raw/fabdem"), Path("data_raw/dem")):
        if search_dir.is_dir():
            tifs = sorted(
                p for p in (list(search_dir.glob("*.tif")) + list(search_dir.glob("*.tiff")))
                if p.is_file() and not any(tok in p.name.lower() for tok in _ignore_tokens)
            )
            if len(tifs) == 1:
                return tifs[0].resolve()
            if len(tifs) > 1:
                raise ValueError(
                    f"Multiple DEM rasters found in '{search_dir}': {[t.name for t in tifs]}. "
                    f"Please set SOURCE_DEM explicitly in your notebook Control Panel."
                )

    raise FileNotFoundError(
        f"Elevation DEM raster could not be resolved.\n"
        f"Checked standard locations: {[str(c) for c in candidates]} and single-file auto-discovery in data_raw/fabdem/ & data_raw/dem/.\n"
        f"Please provide SOURCE_DEM explicitly."
    )


def find_das_clusters_path(explicit_path: Optional[Union[str, Path]] = None) -> Path:
    """
    Finds the watershed cluster boundary GeoPackage unambiguously across ANY Indonesian province.
    """
    if explicit_path and str(explicit_path).strip().lower() not in {"", "auto", "none"}:
        p = Path(explicit_path).resolve()
        if p.exists():
            return p

    candidates = [
        Path("data/das_clusters/das_clusters.gpkg"),
        Path("data/das_clusters/sumbar_das_cluster.gpkg"),
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()

    das_dir = Path("data/das_clusters")
    if das_dir.is_dir():
        gpkgs = sorted(p for p in das_dir.glob("*.gpkg") if p.is_file())
        if len(gpkgs) == 1:
            return gpkgs[0].resolve()
        if len(gpkgs) > 1:
            raise ValueError(
                f"Multiple cluster GeoPackages found in '{das_dir}': {[g.name for g in gpkgs]}. "
                f"Please set DAS_CLUSTERS_GPKG explicitly in your notebook Control Panel."
            )

    raise FileNotFoundError(
        f"Watershed cluster GeoPackage not found. Place a single *.gpkg in 'data/das_clusters/' "
        f"or specify DAS_CLUSTERS_GPKG explicitly."
    )


def compute_river_hydraulic_geometry(
    rivers_gdf: gpd.GeoDataFrame,
    river_polygons_gpkg: Optional[Union[str, Path]] = "data/rivers_ar.gpkg",
    silted_profile: Optional[bool] = None,
    river_profile: str = "silted_alluvial",
    river_depth_trunk_m: Optional[float] = None,
    river_width_trunk_m: Optional[float] = None,
    river_manning_n: Optional[float] = None,
) -> gpd.GeoDataFrame:
    """
    Assigns hydraulic geometry parameters (`rivwth`, `rivdph`, `manning`) to river centerlines
    using direct numeric physical parameters (`river_depth_trunk_m`, `river_width_trunk_m`,
    `river_manning_n`), national Indonesian geomorphic channel profiles
    (`configs/indonesia_basin_archetypes.yml`), and optional BIG RBI river polygon widths
    (`data/rivers_ar.gpkg`) when available.

    Direct numeric overrides (recommended for team fine-tuning):
      - `river_depth_trunk_m` : Trunk depth [m]; named tributaries scale smoothly to ~0.65x
                                and small headwaters to ~0.40x (clipped [0.30, 0.70] m).
      - `river_width_trunk_m` : Fallback trunk width [m]; tributaries scale to ~0.68x / ~0.36x
                                (automatically expanded where mapped in `rivers_ar.gpkg`).
      - `river_manning_n`     : Channel Manning's roughness coefficient [s/m^(1/3)].

    Backward-compatible named `river_profile` values:
      - `"silted_alluvial"`   : Aggraded/silted coastal & foothill rivers (8/15/22 m, 0.35/0.55/0.80 m, n=0.045)
      - `"incised_trunk"`     : Large intermontane & gorge basins >1,500 km2 (10/20/35 m, 0.50/1.20/2.20 m, n=0.035)
      - `"mega_alluvial"`     : Wide Kalimantan/Sumatra/Papua trunk rivers (12/25/45 m, 0.60/1.50/3.00 m, n=0.032)
      - `"urban_channelized"` : Engineered/dredged urban channels (8/15/25 m, 0.60/1.20/2.00 m, n=0.030)
    """
    gdf = rivers_gdf.copy()
    num_rivers = len(gdf)
    if num_rivers == 0:
        return gdf

    # Base estimates from channel class / naming
    has_name = gdf["NAMOBJ"].notna() if "NAMOBJ" in gdf.columns else np.zeros(num_rivers, dtype=bool)
    is_double_line = (gdf["REMARK"] == "Sungai") if "REMARK" in gdf.columns else np.zeros(num_rivers, dtype=bool)
    length = gdf["SHAPE_Leng"].values if "SHAPE_Leng" in gdf.columns else gdf.geometry.length.values

    if silted_profile is False and river_profile == "silted_alluvial":
        # Legacy idealized clean channel profile
        w_tr, w_nm, w_sm, w_poly_max = 30.0, 20.0, 12.0, 250.0
        d_tr, d_nm, d_sm = 1.20, 0.85, 0.60
        manning_n = 0.035
    else:
        spec = get_river_profile_spec(river_profile)
        w_tr = float(spec["rivwth_trunk_m"])
        w_nm = float(spec["rivwth_named_m"])
        w_sm = float(spec["rivwth_small_m"])
        w_poly_max = float(spec.get("rivwth_poly_max_m", 250.0))
        d_tr = float(spec["rivdph_trunk_m"])
        d_nm = float(spec["rivdph_named_m"])
        d_sm = float(spec["rivdph_small_m"])
        manning_n = float(spec["manning_n"])

    # Direct numeric physical overrides (preserving exact profile numbers if trunk value matches!)
    if river_depth_trunk_m is not None:
        req_d = float(np.clip(float(river_depth_trunk_m), 0.20, 10.0))
        if abs(req_d - d_tr) > 1e-4:
            d_tr = req_d
            d_nm = round(min(d_tr, max(0.35, 0.65 * d_tr)), 2)
            d_sm = round(min(d_nm, float(np.clip(0.40 * d_tr, 0.30, 0.70))), 2)

    if river_width_trunk_m is not None:
        req_w = float(np.clip(float(river_width_trunk_m), 8.0, 250.0))
        if abs(req_w - w_tr) > 1e-4:
            w_tr = req_w
            w_nm = round(min(w_tr, max(10.0, 0.68 * w_tr)), 1)
            w_sm = round(min(w_nm, max(8.0, 0.36 * w_tr)), 1)
            w_poly_max = float(np.clip(w_tr * 10.0, 250.0, 400.0))

    if river_manning_n is not None:
        manning_n = float(np.clip(float(river_manning_n), 0.015, 0.15))

    is_trunk = is_double_line | (has_name & (length > 2000))
    rivwth = np.where(is_trunk, w_tr, np.where(has_name, w_nm, w_sm))
    rivdph = np.where(is_trunk, d_tr, np.where(has_name, d_nm, d_sm))

    # Enhance trunk widths using mapped BIG RBI river polygons (rivers_ar.gpkg) when available
    if river_polygons_gpkg and Path(river_polygons_gpkg).exists():
        try:
            poly_bbox = tuple(gdf.total_bounds)
            ar_gdf = gpd.read_file(river_polygons_gpkg, bbox=poly_bbox)
            if not ar_gdf.empty:
                if gdf.crs is not None and ar_gdf.crs != gdf.crs:
                    ar_gdf = ar_gdf.to_crs(gdf.crs)
                # Effective hydraulic width proxy for elongated river polygons: W ~ 2 * Area / Perimeter
                perim = np.maximum(ar_gdf.geometry.length.values, 1.0)
                ar_gdf = ar_gdf.copy()
                ar_gdf["_poly_w"] = np.clip((2.0 * ar_gdf.geometry.area.values) / perim, 12.0, w_poly_max)
                joined = gpd.sjoin(gdf[["geometry"]], ar_gdf[["geometry", "_poly_w"]], how="left", predicate="intersects")
                max_poly_w = joined.groupby(joined.index)["_poly_w"].max()
                mapped_w = np.array([float(max_poly_w.get(idx, np.nan)) for idx in gdf.index], dtype=float)
                rivwth = np.where(np.isfinite(mapped_w), np.maximum(rivwth, mapped_w), rivwth)
        except Exception:
            pass

    gdf["rivwth"] = np.round(rivwth, 1)
    gdf["rivdph"] = np.round(rivdph, 2)
    gdf["manning"] = manning_n
    return gdf


def _detect_epsg(path: Path, fallback_epsg: int) -> int:
    """Reads the native EPSG code from a raster or vector file header, falling back safely."""
    try:
        if path.suffix.lower() in {".tif", ".tiff", ".vrt"}:
            with rasterio.open(path) as src:
                if src.crs and src.crs.to_epsg():
                    return int(src.crs.to_epsg())
        elif path.suffix.lower() in {".gpkg", ".shp", ".geojson", ".parquet"}:
            gdf_hdr = gpd.read_file(path, rows=1)
            if gdf_hdr.crs and gdf_hdr.crs.to_epsg():
                return int(gdf_hdr.crs.to_epsg())
    except Exception:
        pass
    return int(fallback_epsg)


def prepare_cluster_clipped_rasters(
    das_id: str,
    das_geom: gpd.GeoDataFrame,
    source_dem: Optional[Union[str, Path]] = None,
    buffer_meters: float = 2000.0,
    chip_res_m: float = 10.0,
    outlet_gpkg: Optional[Union[str, Path]] = None,
    dx_m: float = 80.0,
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
    river_profile: str = "silted_alluvial",
    safe_river_burn: bool = True,
    max_gorge_breach_m: Optional[float] = None,
    gorge_breach_max_m: Optional[float] = None,
    river_depth_trunk_m: Optional[float] = None,
    river_width_trunk_m: Optional[float] = None,
    river_manning_n: Optional[float] = None,
) -> Tuple[str, Optional[Path]]:
    """
    Extracts a local windowed chip of the DEM for the specific cluster with metadata caching (Issue M6).
    Supports BOTH pre-projected DEMs AND native 30m geographic (EPSG:4326) FABDEM via on-the-fly
    WarpedVRT windowed reprojection & bilinear resampling to `chip_res_m` in the DAS projected CRS
    (eliminating multi-gigabyte pre-upsampled provincial rasters).
    Exports the active watershed polygon mask ('das_region.gpkg') for setup_mask_active (msk=0 outside
    domain and strictly inside eroded cores of major lakes >= 5 km² so caldera lakes drain freely).
    Clips and conditions river hydrography with hydraulic geometry (Issue H2).
    Generates complete DEM-directed river outflow + lake shoreline boundary polygons (Issue H3)
    with scale-aware buffers (`>= max(300 m, 1.5 * dx_m)`), identical for per-DAS and provincial domains.
    Builds the per-DAS catalog with native dataset CRSs (portable across all Indonesian UTM zones).

    Returns: (catalog_path, outlet_boundary_path)
    """
    from rasterio.vrt import WarpedVRT
    from rasterio.enums import Resampling

    root_dir = Path(".").resolve()
    chip_dir = (root_dir / "temp" / "chips" / das_id).resolve()
    chip_dir.mkdir(parents=True, exist_ok=True)

    source_dem_p = Path(source_dem) if source_dem is not None else None
    if source_dem_p is None or not source_dem_p.exists():
        source_dem = find_elevation_dem_path(source_dem_p)
    else:
        source_dem = source_dem_p.resolve()

    active_crs = das_geom.crs
    das_poly_geom = das_geom.geometry.iloc[0]

    # Identify major interior permanent lakes (>= 5 km², e.g., Danau Maninjau, Danau Singkarak).
    # Subtracting strictly-interior eroded lake cores from das_region.gpkg BEFORE `hydromt build`
    # creates native msk=0 lake cores with 100% synchronized sfincs.ind & sfincs_subgrid.nc,
    # allowing setup_mask_bounds(btype="outflow") to stamp msk=3 strictly along the interior
    # shoreline rim inside each permanent lake so caldera basins cannot trap 200 m water towers.
    resolved_lake_gpkg = (root_dir / lake_gpkg) if (lake_gpkg and not Path(lake_gpkg).is_absolute()) else (Path(lake_gpkg) if lake_gpkg else None)
    lake_cores_union, lake_outflow_gdf = extract_major_lake_cores_and_masks(
        domain_geom=das_poly_geom,
        domain_crs=active_crs,
        lake_gpkg=resolved_lake_gpkg,
        dx_m=float(dx_m),
        min_lake_area_km2=5.0,
    )

    das_region_gdf = das_geom.copy()
    if lake_cores_union is not None and not lake_cores_union.is_empty:
        das_region_gdf["geometry"] = das_region_gdf.geometry.apply(
            lambda g: g.buffer(0).difference(lake_cores_union).buffer(0)
        )
        lake_names = (
            sorted(set(lake_outflow_gdf["lake_name"].astype(str)))
            if lake_outflow_gdf is not None and "lake_name" in lake_outflow_gdf.columns
            else []
        )
        print(
            f"[{das_id}] Carved interior drainage cores (msk=0 core + msk=3 rim) inside "
            f"{len(lake_outflow_gdf)} major lake(s) >= 5 km²: {lake_names}"
        )

    # Save active domain polygon for setup_mask_active (mask: das_region)
    das_region_path = chip_dir / "das_region.gpkg"
    das_region_gdf.to_file(das_region_path, driver="GPKG")

    minx, miny, maxx, maxy = das_geom.total_bounds
    # Snap bbox to chip_res_m grid for clean alignment
    snap_minx = float(np.floor((minx - buffer_meters) / chip_res_m) * chip_res_m)
    snap_miny = float(np.floor((miny - buffer_meters) / chip_res_m) * chip_res_m)
    snap_maxx = float(np.ceil((maxx + buffer_meters) / chip_res_m) * chip_res_m)
    snap_maxy = float(np.ceil((maxy + buffer_meters) / chip_res_m) * chip_res_m)
    bbox = (snap_minx, snap_miny, snap_maxx, snap_maxy)

    # 1. DEM Chip Caching (Issue M6; v4 uses local-neighbor coastal ocean fill to eliminate coastal -9999 leaks)
    dem_chip_path = chip_dir / "dem_chip.tif"
    meta_json_path = chip_dir / "chip_meta.json"
    source_mtime = os.path.getmtime(source_dem)
    cache_key = f"v4_vrt_{source_dem.resolve()}_{source_mtime}_{bbox}_{chip_res_m}_{active_crs.to_epsg()}"
    cache_hash = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()

    rebuild_chip = True
    if dem_chip_path.exists() and meta_json_path.exists():
        try:
            with open(meta_json_path, "r") as mf:
                meta = json.load(mf)
                if meta.get("hash") == cache_hash:
                    with rasterio.open(dem_chip_path) as chk:
                        if chk.nodata is not None and chk.nodata > 1e10:
                            rebuild_chip = True
                        else:
                            rebuild_chip = False
        except Exception:
            rebuild_chip = True

    if rebuild_chip:
        print(f"[{das_id}] Extracting {chip_res_m:.0f}m DEM chip from {source_dem.name} (CRS={active_crs.to_epsg()})...")
        with rasterio.open(source_dem) as src:
            same_crs = (src.crs == active_crs)
            same_res = same_crs and (abs(abs(src.res[0]) - chip_res_m) <= 0.5) and (abs(abs(src.res[1]) - chip_res_m) <= 0.5)

            dst_width = int(round((snap_maxx - snap_minx) / chip_res_m))
            dst_height = int(round((snap_maxy - snap_miny) / chip_res_m))
            use_windowed_chip = (not same_res) and (dst_width * dst_height > 25_000_000)
            src_nodata = src.nodata

            if use_windowed_chip:
                # Memory-safe tiled WarpedVRT streaming for large domains (>25M pixels)
                win_transform = rasterio.transform.from_bounds(
                    snap_minx, snap_miny, snap_maxx, snap_maxy, dst_width, dst_height
                )
                dst_crs = active_crs
                vrt_opts = {
                    "crs": dst_crs,
                    "transform": win_transform,
                    "width": dst_width,
                    "height": dst_height,
                    "resampling": Resampling.bilinear,
                    "nodata": -9999.0,
                }
                if src_nodata is not None:
                    vrt_opts["src_nodata"] = src_nodata
                profile = {
                    "driver": "GTiff",
                    "dtype": "float32",
                    "count": 1,
                    "height": dst_height,
                    "width": dst_width,
                    "crs": dst_crs,
                    "transform": win_transform,
                    "compress": "lzw",
                    "tiled": True,
                    "blockxsize": 256,
                    "blockysize": 256,
                    "nodata": -9999.0,
                    "BIGTIFF": "IF_SAFER",
                }
                block_sz = 2048
                with WarpedVRT(src, **vrt_opts) as vrt, rasterio.open(dem_chip_path, "w", **profile) as dst:
                    for r0 in range(0, dst_height, block_sz):
                        h_blk = min(block_sz, dst_height - r0)
                        for c0 in range(0, dst_width, block_sz):
                            w_blk = min(block_sz, dst_width - c0)
                            w_win = rasterio.windows.Window(c0, r0, w_blk, h_blk)
                            blk = vrt.read(1, window=w_win).astype(np.float32)
                            blk = fill_coastal_nodata_block(blk, src_nodata=src_nodata)
                            dst.write(blk, 1, window=w_win)
            else:
                if same_res:
                    win = rasterio.windows.from_bounds(*bbox, transform=src.transform)
                    data = src.read(window=win, boundless=True, fill_value=np.nan).astype(np.float32)
                    win_transform = src.window_transform(win)
                    dst_crs = src.crs
                else:
                    # On-the-fly windowed reprojection + bilinear resampling via GDAL WarpedVRT
                    win_transform = rasterio.transform.from_bounds(
                        snap_minx, snap_miny, snap_maxx, snap_maxy, dst_width, dst_height
                    )
                    dst_crs = active_crs
                    vrt_opts = {
                        "crs": dst_crs,
                        "transform": win_transform,
                        "width": dst_width,
                        "height": dst_height,
                        "resampling": Resampling.bilinear,
                        "nodata": -9999.0,
                    }
                    if src_nodata is not None:
                        vrt_opts["src_nodata"] = src_nodata
                    with WarpedVRT(src, **vrt_opts) as vrt:
                        data = vrt.read().astype(np.float32)

                # Local-neighbor coastal ocean fill (identical algorithm to windowed provincial path!)
                data[0] = fill_coastal_nodata_block(data[0], src_nodata=src_nodata)

                profile = {
                    "driver": "GTiff",
                    "dtype": "float32",
                    "count": data.shape[0],
                    "height": data.shape[1],
                    "width": data.shape[2],
                    "crs": dst_crs,
                    "transform": win_transform,
                    "compress": "lzw",
                    "tiled": True,
                    "blockxsize": 256,
                    "blockysize": 256,
                    "nodata": -9999.0,
                }
                with rasterio.open(dem_chip_path, "w", **profile) as dst:
                    dst.write(data)

        with open(meta_json_path, "w") as mf:
            json.dump({"hash": cache_hash, "source_dem": str(source_dem), "mtime": source_mtime, "bbox": bbox, "chip_res_m": chip_res_m}, mf, indent=2)
    else:
        print(f"[{das_id}] Reusing cached DEM chip: {dem_chip_path.name}")

    # 2. Extract and Verify Native CRSs for Datasets (Dynamic across all Indonesian UTM zones)
    dem_crs_val = _detect_epsg(dem_chip_path, fallback_epsg=(active_crs.to_epsg() or 32747))
    region_crs_val = active_crs.to_epsg() or dem_crs_val

    # 3. Clip and Condition Rivers for Subgrid Burning (Direct Numeric or Archetype Profile)
    rivers_chip_path = chip_dir / "rivers.gpkg"
    base_rivers_path = root_dir / "data" / "rivers.gpkg"
    riv_for_outflows = None
    if base_rivers_path.exists():
        riv_gdf = gpd.read_file(base_rivers_path, bbox=bbox)
        if not riv_gdf.empty:
            riv_conditioned = compute_river_hydraulic_geometry(
                riv_gdf,
                river_profile=river_profile,
                river_depth_trunk_m=river_depth_trunk_m,
                river_width_trunk_m=river_width_trunk_m,
                river_manning_n=river_manning_n,
            )
            riv_conditioned.to_file(rivers_chip_path, driver="GPKG")
            riv_for_outflows = riv_conditioned
        else:
            shutil.copy2(base_rivers_path, rivers_chip_path)
    else:
        rivers_chip_path = base_rivers_path

    # 3B. Safe Zero-Extrapolation River Burning & Optional Monotonic Gorge Breaching
    #     Eliminates hydromt_sfincs 1.2.2 burn_river_rect() steep-slope extrapolation chasms
    #     (-100 m inland pits) while preserving pristine raw `dem_chip.tif` for outflow checks.
    dem_for_model = dem_chip_path
    river_manning_chip_path = chip_dir / "river_manning_chip.tif"
    if safe_river_burn:
        rprof_spec = get_river_profile_spec(river_profile)
        breach_arg = gorge_breach_max_m if gorge_breach_max_m is not None else max_gorge_breach_m
        eff_breach_m = float(rprof_spec.get("max_gorge_breach_m", 0.0)) if breach_arg is None else float(breach_arg)
        eff_d = float(rprof_spec["rivdph_trunk_m"]) if river_depth_trunk_m is None else float(river_depth_trunk_m)
        eff_w = float(rprof_spec["rivwth_trunk_m"]) if river_width_trunk_m is None else float(river_width_trunk_m)
        eff_n = float(rprof_spec["manning_n"]) if river_manning_n is None else float(river_manning_n)
        burned_dem_path = chip_dir / "dem_chip_burned.tif"
        burn_meta_path = chip_dir / "burn_meta.json"
        riv_mtime = os.path.getmtime(base_rivers_path) if base_rivers_path.exists() else 0.0
        burn_key = (
            f"v2_safeburn_{cache_hash}_{riv_mtime}_{river_profile}_"
            f"d{eff_d:.3f}_w{eff_w:.2f}_n{eff_n:.4f}_b{eff_breach_m:.2f}"
        )
        burn_hash = hashlib.sha256(burn_key.encode("utf-8")).hexdigest()

        need_burn = True
        if burned_dem_path.exists() and river_manning_chip_path.exists() and burn_meta_path.exists():
            try:
                if json.loads(burn_meta_path.read_text(encoding="utf-8")).get("hash") == burn_hash:
                    need_burn = False
            except Exception:
                need_burn = True

        if need_burn:
            print(
                f"[{das_id}] Applying safe zero-extrapolation river burning "
                f"(riv_dph={eff_d:.2f}m, riv_w={eff_w:.0f}m, n={eff_n:.3f}, breach<={eff_breach_m:.1f}m)..."
            )
            burn_stats = burn_rivers_safe_into_dem(
                dem_chip_path=dem_chip_path,
                rivers_gdf=riv_for_outflows,
                out_burned_dem_path=burned_dem_path,
                out_river_manning_path=river_manning_chip_path,
                max_gorge_breach_m=eff_breach_m,
            )
            burn_meta_path.write_text(
                json.dumps(
                    {
                        "hash": burn_hash,
                        "river_depth_trunk_m": eff_d,
                        "river_width_trunk_m": eff_w,
                        "river_manning_n": eff_n,
                        "gorge_breach_max_m": eff_breach_m,
                        **burn_stats,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(
                f"[{das_id}] Safe river burn complete: burned_px={burn_stats['burned_pixels']:,}, "
                f"breached_segs={burn_stats['breached_segments']:,}, max_carve={burn_stats['max_carve_m']:.2f}m"
            )
        else:
            print(
                f"[{das_id}] Reusing cached safe-burned DEM chip "
                f"(riv_dph={eff_d:.2f}m, riv_w={eff_w:.0f}m, n={eff_n:.3f}, breach<={eff_breach_m:.1f}m)."
            )
        dem_for_model = burned_dem_path

    # 4. Unified Outflow Boundary Polygon (Issue H3 — IDENTICAL for per-DAS & provincial!)
    # Combines: (a) curated *_outlet.gpkg points, (b) ALL DEM-directed downhill river-perimeter exits,
    # and (c) major caldera lake interior shoreline rings (>= 5 km²), with scale-aware buffers >= 1.5*dx.
    outlet_poly_path = chip_dir / "outlet_boundary.gpkg"
    if outlet_gpkg is not None and Path(outlet_gpkg).exists():
        outlet_src_path = Path(outlet_gpkg)
    else:
        outlet_src_path = root_dir / "data" / "das_clusters" / "individual" / f"{das_id}_outlet.gpkg"

    curated_outlets_gdf = None
    if outlet_src_path.exists():
        try:
            curated_outlets_gdf = gpd.read_file(outlet_src_path)
        except Exception as e:
            print(f"[{das_id}] Note: Could not read curated outlet file {outlet_src_path.name}: {e}")

    detected_outflows = detect_domain_outflows(
        domain_geom=das_poly_geom,
        domain_crs=active_crs,
        rivers_gdf=riv_for_outflows,
        dem_path=dem_chip_path,
        existing_outlets_gdf=curated_outlets_gdf,
        dx_m=float(dx_m),
    )

    outflow_buf_r = max(300.0, 1.5 * float(dx_m))
    buf_rows = []
    if not detected_outflows.empty:
        for _, r_out in detected_outflows.iterrows():
            pt = r_out.geometry
            if pt is None or pt.is_empty:
                continue
            buf_rows.append(
                {
                    "geometry": pt.buffer(outflow_buf_r),
                    "btype": "outflow",
                    "source": str(r_out.get("source", "river_perimeter")),
                }
            )

    n_river_exits = len(buf_rows)
    n_lake_exits = 0
    if lake_outflow_gdf is not None and not lake_outflow_gdf.empty:
        for _, r_lk in lake_outflow_gdf.iterrows():
            buf_rows.append(
                {
                    "geometry": r_lk.geometry,
                    "btype": "outflow",
                    "source": f"lake_sink:{r_lk.get('lake_name', 'major_lake')}",
                }
            )
            n_lake_exits += 1

    has_outlet = False
    if buf_rows:
        outlet_gdf = gpd.GeoDataFrame(buf_rows, crs=active_crs)
        outlet_gdf.to_file(outlet_poly_path, driver="GPKG")
        has_outlet = True
        print(
            f"[{das_id}] Outflow boundary generated: {n_river_exits} exterior river/curated exit(s) "
            f"(buf={outflow_buf_r:.0f}m @ dx={dx_m:.0f}m) + {n_lake_exits} major lake drainage ring(s)"
        )

    # Fallback: pick LOWEST-ELEVATION river-boundary intersection if zero exits were detected
    if not has_outlet and rivers_chip_path.exists():
        try:
            riv_sub = gpd.read_file(rivers_chip_path).to_crs(active_crs)
            inter = riv_sub.intersection(das_poly_geom.boundary)
            cand_pts = []
            for g in inter:
                if g is None or g.is_empty:
                    continue
                if g.geom_type == "Point":
                    cand_pts.append(g)
                elif g.geom_type == "MultiPoint":
                    cand_pts.extend(list(g.geoms))
                else:
                    cand_pts.append(g.centroid)
            if cand_pts:
                best_pt = cand_pts[0]
                best_elev = float("inf")
                with rasterio.open(dem_chip_path) as dsrc:
                    for pt_c, val in zip(cand_pts, dsrc.sample([(p.x, p.y) for p in cand_pts])):
                        z = float(val[0])
                        if np.isfinite(z) and -500.0 < z < 1e6 and z < best_elev:
                            best_elev = z
                            best_pt = pt_c
                outlet_buf = best_pt.buffer(outflow_buf_r)
                outlet_gdf = gpd.GeoDataFrame([{"geometry": outlet_buf, "btype": "outflow"}], crs=active_crs)
                outlet_gdf.to_file(outlet_poly_path, driver="GPKG")
                has_outlet = True
                print(f"[{das_id}] Outflow boundary polygon created at lowest river outlet (z={best_elev:.1f}m)")
        except Exception as e:
            print(f"[{das_id}] Note: River boundary outlet fallback failed: {e}")

    # 5. Write Universal Per-DAS Data Catalog with Native CRSs
    das_catalog_path = chip_dir / "catalog.yml"
    abs_dem_path = dem_for_model.as_posix()
    abs_root = root_dir.as_posix()
    abs_riv_path = rivers_chip_path.as_posix()
    abs_region_path = das_region_path.as_posix()
    abs_riv_man_path = river_manning_chip_path.as_posix()

    lc_file = (root_dir / "data" / "landcover_rbi.tif") if (root_dir / "data" / "landcover_rbi.tif").exists() else (root_dir / "data" / "landcover_100m.tif")
    soil_file = root_dir / "data" / "soil_infiltration_100m.tif"

    riv_crs_val = _detect_epsg(rivers_chip_path, fallback_epsg=region_crs_val)
    lc_crs_val = _detect_epsg(lc_file, fallback_epsg=dem_crs_val)
    soil_crs_val = _detect_epsg(soil_file, fallback_epsg=dem_crs_val)

    catalog_content = f"""# Universal HydroMT-SFINCS Data Catalog for {das_id}
# Compatible with HydroMT 0.10.1 / hydromt_sfincs 1.2.2

# --- Active Watershed Domain Polygon (for setup_mask_active) ---
das_region:
  path: "{abs_region_path}"
  data_type: GeoDataFrame
  driver: vector
  crs: {region_crs_val}

# --- Elevation DEM ---
fabdem_sumbar:
  path: "{abs_dem_path}"
  data_type: RasterDataset
  driver: raster
  crs: {dem_crs_val}

elevation_dem:
  path: "{abs_dem_path}"
  data_type: RasterDataset
  driver: raster
  crs: {dem_crs_val}

# --- Hydrography / River Network ---
rbi_river_sumbar:
  path: "{abs_riv_path}"
  data_type: GeoDataFrame
  driver: vector
  crs: {riv_crs_val}

rivers:
  path: "{abs_riv_path}"
  data_type: GeoDataFrame
  driver: vector
  crs: {riv_crs_val}

# --- Land Cover & Roughness ---
rbi_landcover_sumbar:
  path: "{lc_file.as_posix()}"
  data_type: RasterDataset
  driver: raster
  crs: {lc_crs_val}
  nodata: 0

landcover:
  path: "{lc_file.as_posix()}"
  data_type: RasterDataset
  driver: raster
  crs: {lc_crs_val}
  nodata: 0

river_manning_chip:
  path: "{abs_riv_man_path}"
  data_type: RasterDataset
  driver: raster
  crs: {dem_crs_val}

# --- Soil Infiltration Capacity (AMC-III qinf) ---
soil_infiltration_sumbar:
  path: "{soil_file.as_posix()}"
  data_type: RasterDataset
  driver: raster
  crs: {soil_crs_val}

soil_infiltration:
  path: "{soil_file.as_posix()}"
  data_type: RasterDataset
  driver: raster
  crs: {soil_crs_val}

# --- Gridded Design Rainfall Events (Native netCDF coordinates, no forced CRS) ---
rainfall_rp2:
  path: "{abs_root}/data/rainfall/rainfall_rp2_hourly.nc"
  data_type: RasterDataset
  driver: netcdf

rainfall_rp5:
  path: "{abs_root}/data/rainfall/rainfall_rp5_hourly.nc"
  data_type: RasterDataset
  driver: netcdf

rainfall_rp10:
  path: "{abs_root}/data/rainfall/rainfall_rp10_hourly.nc"
  data_type: RasterDataset
  driver: netcdf

rainfall_rp25:
  path: "{abs_root}/data/rainfall/rainfall_rp25_hourly.nc"
  data_type: RasterDataset
  driver: netcdf

rainfall_rp50:
  path: "{abs_root}/data/rainfall/rainfall_rp50_hourly.nc"
  data_type: RasterDataset
  driver: netcdf

rainfall_rp100:
  path: "{abs_root}/data/rainfall/rainfall_rp100_hourly.nc"
  data_type: RasterDataset
  driver: netcdf
"""
    senyar_nc = root_dir / "data" / "rainfall" / "rainfall_senyar2025_hourly.nc"
    if senyar_nc.exists():
        catalog_content += f"""
rainfall_senyar2025:
  path: "{abs_root}/data/rainfall/rainfall_senyar2025_hourly.nc"
  data_type: RasterDataset
  driver: netcdf
"""
    with open(das_catalog_path, "w", encoding="utf-8") as f:
        f.write(catalog_content)

    return str(das_catalog_path), (outlet_poly_path if has_outlet else None)


def build_sfincs_standalone(
    das_id: str,
    output_dir: str = "models_sfincs_standalone",
    config_fn: str = "configs/sfincs_standalone_build_80m_fast.yml",
    data_catalog_fn: str = "data_catalog_sfincs.yml",
    das_clusters_gpkg: str = "data/das_clusters/sumbar_das_cluster.gpkg",
    admin_boundary_gpkg: Optional[str] = None,
    force_overwrite: bool = True,
    bws_structures_gpkg: Optional[str] = None,
    bws_gauges_gpkg: Optional[str] = None,
    outlet_gpkg: Optional[str] = None,
    chip_res_m: Optional[float] = None,
    source_dem: Optional[Union[str, Path]] = None,
    river_profile: str = "silted_alluvial",
    safe_river_burn: bool = True,
    max_gorge_breach_m: Optional[float] = None,
    gorge_breach_max_m: Optional[float] = None,
    river_depth_trunk_m: Optional[float] = None,
    river_width_trunk_m: Optional[float] = None,
    river_manning_n: Optional[float] = None,
) -> str:
    """
    Builds the base SFINCS model domain for any specific watershed cluster or unified provincial domain.
    Incorporates safe zero-extrapolation subgrid river burning, optional monotonic gorge breaching,
    rigorous boundary conditioning, and build-time QA across any Indonesian province.
    """
    import yaml

    model_root = Path(output_dir) / das_id
    model_root.parent.mkdir(parents=True, exist_ok=True)

    # 1. Portable cluster boundary resolution (works for Sumbar or any Indonesian province)
    if not das_clusters_gpkg or str(das_clusters_gpkg).strip().lower() == "auto" or not os.path.exists(das_clusters_gpkg):
        das_clusters_gpkg = str(find_das_clusters_path(das_clusters_gpkg))

    das_gdf = gpd.read_file(das_clusters_gpkg)
    das_geom, resolved_id = find_cluster_geometry(das_gdf, das_id, id_column="ID_Cluster")
    das_geom = das_geom.copy()

    # 2. Preserve Complete Hydrological Catchment (do NOT clip upstream headwaters at admin borders!)
    if admin_boundary_gpkg:
        print(f"[{das_id}] Preserving complete hydrological watershed for SFINCS physics (admin clipping reserved for final reporting).")

    # Auto-infer flux resolution (dx_m) and DEM chip resolution from config (res / nr_subgrid_pixels)
    res_flux = 80.0
    cfg_data: Dict[str, Any] = {}
    try:
        if os.path.exists(config_fn):
            with open(config_fn, "r", encoding="utf-8") as cf:
                cfg_data = yaml.safe_load(cf) or {}
            res_flux = float((cfg_data.get("setup_grid_from_region") or {}).get("res", 80.0))
            nr_sub = int((cfg_data.get("setup_subgrid") or {}).get("nr_subgrid_pixels", 8))
            if chip_res_m is None and nr_sub > 0:
                chip_res_m = max(10.0, res_flux / nr_sub)
    except Exception:
        pass
    if chip_res_m is None:
        chip_res_m = 10.0

    # Keep data/das_clusters/individual clean when input is already a single-domain provincial GPKG
    if len(das_gdf) == 1 and Path(das_clusters_gpkg).parent.name == "provincial":
        temp_das_path = Path(das_clusters_gpkg)
    else:
        temp_das_dir = Path("data/das_clusters/individual")
        temp_das_dir.mkdir(parents=True, exist_ok=True)
        temp_das_path = temp_das_dir / f"{das_id}.gpkg"
        das_geom.to_file(temp_das_path, driver="GPKG")

    # 3. Spatial Data Chipping, Safe River Burning & Catalog Preparation
    breach_val = gorge_breach_max_m if gorge_breach_max_m is not None else max_gorge_breach_m
    print(
        f"[{das_id}] Preparing optimized spatial data chip ({chip_res_m:.0f}m @ dx={res_flux:.0f}m, "
        f"riv_dph={river_depth_trunk_m if river_depth_trunk_m is not None else river_profile}, "
        f"breach={breach_val if breach_val is not None else 'auto'}) and catalog..."
    )
    catalog_to_use, outlet_poly_path = prepare_cluster_clipped_rasters(
        das_id,
        das_geom,
        source_dem=source_dem,
        chip_res_m=chip_res_m,
        outlet_gpkg=outlet_gpkg,
        dx_m=res_flux,
        river_profile=river_profile,
        safe_river_burn=safe_river_burn,
        max_gorge_breach_m=max_gorge_breach_m,
        gorge_breach_max_m=gorge_breach_max_m,
        river_depth_trunk_m=river_depth_trunk_m,
        river_width_trunk_m=river_width_trunk_m,
        river_manning_n=river_manning_n,
    )

    # 3B. Generate runtime HydroMT config when safe_river_burn=True:
    #     Removes `datasets_riv` (bypassing hydromt_sfincs 1.2.2's broken interp1d extrapolation)
    #     and prepends `river_manning_chip` to `datasets_rgh` so exact channel Manning's n is applied.
    effective_config_fn = config_fn
    chip_dir = Path(catalog_to_use).parent
    riv_man_tif = chip_dir / "river_manning_chip.tif"
    if safe_river_burn and cfg_data and riv_man_tif.exists():
        import copy
        runtime_cfg = copy.deepcopy(cfg_data)
        sbg_cfg = runtime_cfg.get("setup_subgrid")
        if isinstance(sbg_cfg, dict):
            sbg_cfg.pop("datasets_riv", None)
            rgh_list = list(sbg_cfg.get("datasets_rgh") or [])
            has_riv_man = any(isinstance(d, dict) and d.get("manning") == "river_manning_chip" for d in rgh_list)
            if not has_riv_man:
                rgh_list.insert(0, {"manning": "river_manning_chip"})
            sbg_cfg["datasets_rgh"] = rgh_list
        runtime_cfg_path = chip_dir / "build_config.yml"
        runtime_cfg_path.write_text(yaml.safe_dump(runtime_cfg, sort_keys=False), encoding="utf-8")
        effective_config_fn = str(runtime_cfg_path)

    # 4. Build SFINCS model using HydroMT CLI (cross-platform Windows & Linux/Colab)
    region_arg = f'{{"geom": "{temp_das_path.as_posix()}"}}'
    cmd = [
        sys.executable, "-m", "hydromt.cli.main", "build", "sfincs",
        str(model_root),
        "-r", region_arg,
        "-i", effective_config_fn,
        "-d", catalog_to_use,
        "-vv"
    ]
    if force_overwrite:
        cmd.append("--fo")

    # Release any leaked HydroMT FileHandlers from earlier runs in this Python/Jupyter kernel
    # so Windows does not raise WinError 32 when `hydromt build --fo` unlinks hydromt.log.
    _release_hydromt_log_handlers(model_root)
    stale_log = model_root / "hydromt.log"
    if force_overwrite and stale_log.exists():
        try:
            stale_log.unlink()
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot overwrite '{stale_log}' because another process holds a file lock on it "
                f"(common on Windows when another Jupyter kernel or editor has the model folder open). "
                f"Restart your Jupyter kernel (or close other open notebooks/QGIS layers using {model_root}) and re-run."
            ) from exc

    print(f"[{das_id}] Building standalone SFINCS base model at {model_root}...")
    env = _env.get_proj_env()

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    for line in iter(proc.stdout.readline, ""):
        print(line, end="", flush=True)
    proc.stdout.close()
    retcode = proc.wait()
    if retcode != 0:
        raise subprocess.CalledProcessError(retcode, cmd)

    # 5. Outflow Boundary Conditioning (Issue H3)
    try:
        if outlet_poly_path and outlet_poly_path.exists():
            print(f"[{das_id}] Injecting outflow boundary cells (msk=3) at outlet...")
            sf = SfincsModel(root=str(model_root), mode="r+", data_libs=[catalog_to_use])
            sf.read()
            try:
                sf.setup_mask_bounds(
                    btype="outflow",
                    include_mask=str(outlet_poly_path),
                    all_touched=True,
                    reset_bounds=False,
                )
                sf.write_grid()
            except Exception as e:
                print(f"[{das_id}] Warning setting outflow boundary: {e}")

        # 6. Optional Hydraulic Structures / Gauges
        if bws_structures_gpkg and os.path.exists(bws_structures_gpkg):
            print(f"[{das_id}] Injecting hydraulic structures from {bws_structures_gpkg}...")
            sf = SfincsModel(root=str(model_root), mode="r+", data_libs=[catalog_to_use])
            sf.setup_structures(structures=bws_structures_gpkg, stype="weir", par1=0.6)
            sf.write_structures()

        if bws_gauges_gpkg and os.path.exists(bws_gauges_gpkg):
            print(f"[{das_id}] Injecting observation gauges from {bws_gauges_gpkg}...")
            sf = SfincsModel(root=str(model_root), mode="r+", data_libs=[catalog_to_use])
            sf.setup_observation_points(locations=bws_gauges_gpkg)
            sf.write_observation_points()
    finally:
        _release_hydromt_log_handlers(model_root)

    # 7. Build-Time QA Gates (Issues C1, H3)
    print(f"[{das_id}] Running build-time Quality Assurance gates...")
    check_roughness(model_root)
    check_boundaries(model_root)

    print(f"[{das_id}] Base model build completed and verified successfully.")
    return str(model_root)


def _apply_cnb_infiltration_to_case(
    case_dir: Path,
    sf: SfincsModel,
    cn_tif: Path,
    initial_sat_frac: float = 0.0,
    ks_recovery_mmhr: float = 0.0,
    cn_amc_level: Optional[float] = None,
    cn_amc2_tif: Optional[Path] = None,
    cn_amc3_tif: Optional[Path] = None,
) -> None:
    """
    Replaces constant qinf with verified SFINCS v2.4.0+ Curve Number with Recovery (CNB) binary maps:
      - sfincs.smax : Maximum potential soil retention S_max [m] = (1000/CN - 10) * 0.0254
      - sfincs.seff : Initial effective storage capacity [m] = S_max * (1 - initial_sat_frac)
                      Default initial_sat_frac=0.0 (seff = S_max) when `cn_tif` or `cn_amc_level`
                      already encodes the target USDA-NRCS antecedent condition (AMC-I = 1.0,
                      AMC-II = 2.0, AMC-III = 3.0, or any smooth value in [1.0, 3.0]), preventing
                      double-counting of wet soil saturation (USDA-NRCS NEH Part 630; SNI 2415:2016).
      - sfincs.ks   : Recovery hydraulic conductivity [mm/hr] (0.0 during single-event storm)

    Explicitly deletes sfincs.qinf, gis/qinf.tif, and sfincs.scs so legacy v2.4.0 scsfile bugs
    or zombie qinf files can never override CNB infiltration.
    """
    import rioxarray
    from hydromt_sfincs import workflows

    lvl = float(np.clip(float(cn_amc_level), 1.0, 3.0)) if cn_amc_level is not None else None
    src_desc = cn_tif.name

    if lvl is not None and abs(lvl - 2.0) < 1e-4 and cn_amc2_tif is not None and cn_amc2_tif.exists():
        da_cn = rioxarray.open_rasterio(cn_amc2_tif, masked=True).squeeze("band", drop=True)
        da_cn = da_cn.raster.reproject_like(sf.grid, method="med")
        src_desc = f"{cn_amc2_tif.name} (AMC=2.0)"
    elif lvl is not None and abs(lvl - 3.0) < 1e-4 and cn_amc3_tif is not None and cn_amc3_tif.exists():
        da_cn = rioxarray.open_rasterio(cn_amc3_tif, masked=True).squeeze("band", drop=True)
        da_cn = da_cn.raster.reproject_like(sf.grid, method="med")
        src_desc = f"{cn_amc3_tif.name} (AMC=3.0)"
    elif lvl is not None and cn_amc2_tif is not None and cn_amc2_tif.exists():
        da_cn2 = rioxarray.open_rasterio(cn_amc2_tif, masked=True).squeeze("band", drop=True)
        da_cn2 = da_cn2.raster.reproject_like(sf.grid, method="med")
        cn2_vals = da_cn2.values.astype(np.float32)
        valid = np.isfinite(cn2_vals)
        if lvl > 2.0:
            if cn_amc3_tif is not None and cn_amc3_tif.exists():
                da_cn3 = rioxarray.open_rasterio(cn_amc3_tif, masked=True).squeeze("band", drop=True)
                da_cn3 = da_cn3.raster.reproject_like(sf.grid, method="med")
                cn3_vals = da_cn3.values.astype(np.float32)
            else:
                cn3_vals = np.where(valid, cn2_to_cn3(np.where(valid, cn2_vals, 50.0)), np.nan).astype(np.float32)
            frac = float(lvl - 2.0)
            blended = np.where(valid, np.clip(cn2_vals + frac * (cn3_vals - cn2_vals), 1.0, 100.0), np.nan)
        else:
            cn1_vals = np.where(valid, cn2_to_cn1(np.where(valid, cn2_vals, 50.0)), np.nan).astype(np.float32)
            frac = float(lvl - 1.0)
            blended = np.where(valid, np.clip(cn1_vals + frac * (cn2_vals - cn1_vals), 1.0, 100.0), np.nan)
        da_cn = da_cn2.copy(data=blended.astype(np.float32))
        src_desc = f"blended CN (AMC={lvl:.2f})"
    else:
        da_cn = rioxarray.open_rasterio(cn_tif, masked=True).squeeze("band", drop=True)
        da_cn = da_cn.raster.reproject_like(sf.grid, method="med")

    da_s_m = (workflows.cn_to_s(da_cn, sf.mask > 0) * 0.0254).astype(np.float32)

    if da_s_m.raster.res[1] < 0:
        da_s_m = da_s_m.raster.flipud()
    msk_da = sf.grid["msk"]
    if msk_da.raster.res[1] < 0:
        msk_da = msk_da.raster.flipud()
    mask_arr = msk_da.values

    smax_arr = np.nan_to_num(da_s_m.values, nan=0.0).astype(np.float32)
    avail_frac = float(np.clip(1.0 - initial_sat_frac, 0.0, 1.0))
    seff_arr = (smax_arr * avail_frac).astype(np.float32)
    ks_arr = np.full_like(smax_arr, float(ks_recovery_mmhr), dtype=np.float32)

    sf.reggrid.write_map(str(case_dir / "sfincs.smax"), data=smax_arr, mask=mask_arr, dtype="f4")
    sf.reggrid.write_map(str(case_dir / "sfincs.seff"), data=seff_arr, mask=mask_arr, dtype="f4")
    sf.reggrid.write_map(str(case_dir / "sfincs.ks"), data=ks_arr, mask=mask_arr, dtype="f4")

    for stale in [case_dir / "sfincs.qinf", case_dir / "gis" / "qinf.tif", case_dir / "sfincs.scs"]:
        if stale.exists():
            stale.unlink()

    drop_prefixes = ("qinffile", "qinf ", "qinf=", "scsfile", "smaxfile", "sefffile", "ksfile")
    inp_path = case_dir / "sfincs.inp"
    lines = [
        ln for ln in inp_path.read_text(encoding="utf-8").splitlines()
        if not ln.strip().lower().startswith(drop_prefixes)
    ]
    lines += [
        "smaxfile             = sfincs.smax",
        "sefffile             = sfincs.seff",
        "ksfile               = sfincs.ks",
    ]
    inp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    act_s = smax_arr[mask_arr > 0]
    print(f"  [CNB] Applied smax/seff/ks from {src_desc} (Smax mean={act_s.mean():.3f}m, ks={ks_recovery_mmhr:.2f}mm/hr)")


def _apply_coastal_mhhw_to_case(case_dir: Path, sf: SfincsModel, mhhw_m: float = 0.80) -> int:
    """
    Writes native SFINCS sfincs.bnd and sfincs.bzs files applying a constant Mean Higher High Water
    (MHHW) coastal tailwater elevation (+mhhw_m) across all coastal waterlevel cells (msk == 2).
    Bypasses hydromt_sfincs 1.2.2 pandas-3 Index.is_integer incompatibility.
    """
    msk = sf.mask.values
    ys, xs = np.where(msk == 2)
    if len(xs) == 0:
        return 0

    step = max(1, len(xs) // 25)
    sel_y = sf.grid["y"].values[ys[::step]]
    sel_x = sf.grid["x"].values[xs[::step]]
    n_pts = len(sel_x)

    (case_dir / "sfincs.bnd").write_text(
        "\n".join(f"{float(x):.2f} {float(y):.2f}" for x, y in zip(sel_x, sel_y)) + "\n",
        encoding="utf-8",
    )
    tref = pd.to_datetime(sf.config["tref"], format="%Y%m%d %H%M%S")
    tstart = pd.to_datetime(sf.config["tstart"], format="%Y%m%d %H%M%S")
    tstop = pd.to_datetime(sf.config["tstop"], format="%Y%m%d %H%M%S")
    t0_s = float((tstart - tref).total_seconds())
    t1_s = float((tstop - tref).total_seconds())
    vals_str = " ".join([f"{float(mhhw_m):.3f}"] * n_pts)
    (case_dir / "sfincs.bzs").write_text(f"{t0_s:.1f} {vals_str}\n{t1_s:.1f} {vals_str}\n", encoding="utf-8")

    inp_path = case_dir / "sfincs.inp"
    lines = [
        ln for ln in inp_path.read_text(encoding="utf-8").splitlines()
        if not ln.strip().lower().startswith(("bndfile", "bzsfile"))
    ]
    lines += [
        "bndfile              = sfincs.bnd",
        "bzsfile              = sfincs.bzs",
    ]
    inp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  [MHHW] Applied coastal tidal backwater +{mhhw_m:.2f}m at {n_pts} boundary points (sfincs.bnd/sfincs.bzs)")
    return n_pts


def _write_streamed_precip_2d_nc(
    precip_nc_path: Path,
    precip_da: xr.DataArray,
    sf_grid: xr.Dataset,
    time_coords: pd.DatetimeIndex,
    tref_dt: pd.Timestamp,
    arf_factor: float = 1.0,
    target_chunk_mb: float = 96.0,
) -> float:
    """
    Streams reprojected float32 rainfall forcing into `precip_2d.nc` in small time chunks,
    keeping peak RAM under ~130 MB even on large watersheds with multi-day storms (e.g., 217 x 1552 x 2055)
    where loading the full 3D float32/float64 stack exceeds 2.5-7.8 GiB.

    Returns the domain-mean integrated rainfall depth [mm] computed from exact float64 sums
    accumulated on the target grid during streaming.
    """
    import netCDF4

    src_crs = precip_da.raster.crs
    sample_src = precip_da.isel(time=slice(0, 1)).fillna(np.float32(0.0)).astype(np.float32)
    if src_crs is not None:
        sample_src.raster.set_crs(src_crs)
    sample_out = sample_src.raster.reproject_like(sf_grid, method="nearest")

    y_dim, x_dim = sample_out.raster.dims
    y_vals = np.asarray(sample_out[y_dim].values, dtype=np.float64)
    x_vals = np.asarray(sample_out[x_dim].values, dtype=np.float64)
    ny, nx = len(y_vals), len(x_vals)

    sref_da = sample_out.coords.get("spatial_ref", sf_grid.coords.get("spatial_ref"))
    sref_val = int(np.asarray(sref_da.values).item()) if sref_da is not None else 0
    sref_attrs = {
        k: (v.item() if hasattr(v, "item") else v)
        for k, v in (sref_da.attrs.items() if sref_da is not None else [])
    }

    del sample_src, sample_out

    bytes_per_step = max(ny * nx * 4, 1)
    chunk_steps = max(1, min(32, int((float(target_chunk_mb) * 1024.0 * 1024.0) // bytes_per_step)))

    src_times = pd.to_datetime(precip_da["time"].values) if "time" in precip_da.coords else pd.DatetimeIndex([])
    src_time_map = {ts: idx for idx, ts in enumerate(src_times)}

    if precip_nc_path.exists():
        precip_nc_path.unlink()

    tref_str = tref_dt.strftime("%Y-%m-%d %H:%M:%S")
    time_mins = np.asarray((time_coords - tref_dt).total_seconds() / 60.0, dtype=np.float64)
    running_sum_2d = np.zeros((ny, nx), dtype=np.float64)
    zero_2d = np.zeros((ny, nx), dtype=np.float32)
    arf_f32 = np.float32(arf_factor)

    with netCDF4.Dataset(str(precip_nc_path), "w") as nc:
        nc.set_fill_off()
        nc.createDimension("time", len(time_coords))
        nc.createDimension("y", ny)
        nc.createDimension("x", nx)

        v_time = nc.createVariable("time", "f8", ("time",), fill_value=np.float64(np.nan))
        v_time.units = f"minutes since {tref_str}"
        v_time.calendar = "proleptic_gregorian"
        v_time[:] = time_mins

        v_y = nc.createVariable("y", "f8", ("y",), fill_value=np.float64(np.nan))
        v_y[:] = y_vals

        v_x = nc.createVariable("x", "f8", ("x",), fill_value=np.float64(np.nan))
        v_x[:] = x_vals

        v_sref = nc.createVariable("spatial_ref", "i8", ())
        v_sref[()] = sref_val
        for ak, av in sref_attrs.items():
            v_sref.setncattr(ak, av)

        v_p = nc.createVariable("Precipitation", "f4", ("time", "y", "x"), fill_value=np.float32(np.nan))
        v_p.units = str(precip_da.attrs.get("units", "mm/hr"))
        if "long_name" in precip_da.attrs:
            v_p.long_name = str(precip_da.attrs["long_name"])
        if "description" in precip_da.attrs:
            v_p.description = str(precip_da.attrs["description"])
        v_p.grid_mapping = "spatial_ref"
        v_p.coordinates = "spatial_ref"

        for t0 in range(0, len(time_coords), chunk_steps):
            t1 = min(t0 + chunk_steps, len(time_coords))
            active_out_idx = []
            active_src_idx = []
            zero_out_idx = []

            for pos in range(t0, t1):
                s_idx = src_time_map.get(time_coords[pos])
                if s_idx is not None:
                    active_out_idx.append(pos)
                    active_src_idx.append(s_idx)
                else:
                    zero_out_idx.append(pos)

            if active_src_idx:
                src_chunk = precip_da.isel(time=active_src_idx).fillna(np.float32(0.0)).astype(np.float32)
                if src_crs is not None:
                    src_chunk.raster.set_crs(src_crs)
                reproj_chunk = src_chunk.raster.reproject_like(sf_grid, method="nearest")
                arr_chunk = np.asarray(reproj_chunk.values, dtype=np.float32)
                if not arr_chunk.flags.writeable:
                    arr_chunk = arr_chunk.copy()
                np.nan_to_num(arr_chunk, nan=0.0, copy=False)
                if abs(float(arf_factor) - 1.0) > 1e-6:
                    arr_chunk *= arf_f32

                # Write contiguous slice directly if all steps in chunk are active; else assign per step
                if len(active_out_idx) == (t1 - t0):
                    v_p[t0:t1, :, :] = arr_chunk
                else:
                    for k, out_i in enumerate(active_out_idx):
                        v_p[out_i : out_i + 1, :, :] = arr_chunk[k : k + 1]

                running_sum_2d += arr_chunk.sum(axis=0, dtype=np.float64)
                del src_chunk, reproj_chunk, arr_chunk

            if zero_out_idx:
                if len(zero_out_idx) == (t1 - t0):
                    zero_view = np.broadcast_to(zero_2d[None, :, :], (t1 - t0, ny, nx))
                    v_p[t0:t1, :, :] = zero_view
                else:
                    zero_1 = zero_2d[None, :, :]
                    for out_i in zero_out_idx:
                        v_p[out_i : out_i + 1, :, :] = zero_1

    return float(running_sum_2d.mean())


def prepare_sfincs_direct_rain_forcing(
    das_id: str,
    return_periods: List[str] = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"],
    base_model_dir: str = "models_sfincs_standalone",
    rainfall_dir: str = "data/rainfall",
    data_catalog_fn: Optional[str] = None,
    bws_inflow_hydrographs: Optional[str] = None,
    storm_hours: Optional[int] = 24,
    recession_hours: Optional[int] = STANDARD_RECESSION_HOURS,  # Standardized 72 h post-storm drainage (defensible across all Indonesian basins)
    tref: Optional[str] = "20240101 000000",
    tstart: Optional[str] = "20240101 000000",
    amc_scale: float = 1.0,                 # Used only if infiltration_mode='qinf'
    infiltration_mode: str = "cnb",         # 'cnb' (USDA-NRCS smax/seff/ks, v2.0 standard) or 'qinf' (legacy constant)
    amc_condition: Optional[str] = None,    # Legacy string alias ('amc2'/'amc3'); prefer numeric `cn_amc_level`
    cn_amc_level: Optional[float] = None,   # Direct numeric soil wetness (1.0=dry, 2.0=normal, 2.5=wet, 3.0=saturated; None=auto)
    ks_recovery_mmhr: float = 0.0,          # CNB recovery hydraulic conductivity [mm/hr] (0.0 for single/continuous storm)
    cn_amc2_tif: str = "data/cn_amc2_100m.tif",
    cn_amc3_tif: str = "data/cn_amc3_100m.tif",
    coastal_mhhw_m: Optional[float] = 0.80, # Coastal MHHW tailwater backwater [m] on msk=2 cells (None/0 disables)
    rainfall_arf: Optional[float] = None,   # Direct numeric areal rainfall multiplier (1.00 = no reduction; 0.75-0.95 = reduced)
    apply_arf: bool = False,                # Legacy alias: triggers WMO/USWB ARF when rainfall_arf is None
    alpha: float = 0.65,                    # CFL factor (0.65 safe for pluvial-fluvial floods; ~30% faster than 0.50)
    huthresh: float = 0.02,                 # Minimum wet flow depth (m); avoids 1cm hillslope sheet-flow choking CFL dt
    viscosity: int = 0,                     # Disable horizontal eddy viscosity at 40-80m floodplain scale (~10-15% speedup)
    dtout: float = 3600.0,                  # Map output interval in seconds (zsmax unaffected)
):
    """
    Applies direct rainfall NetCDF forcing for each return period design storm or named historical
    event scenario (e.g., 'senyar2025') under the v2.2 National Standard.
    Features:
      - Automatic event timeline detection when a named event NetCDF carries real timestamps
        (e.g., 168-hour Cyclone Senyar 2025-11-22..2025-11-28 UTC) different from default 2024-01-01.
      - Dynamic recession duration scaled to active catchment area (24h / 36h / 48h / 60h) so large basins drain fully.
      - Explicit zero-rainfall padding up to tstop + volume conservation verification (Issue C2).
      - Native SFINCS v2.4.0+ CNB infiltration (smax/seff/ks) with return-period-aware or explicit antecedent moisture.
      - Coastal MHHW (+0.80m) tailwater forcing via native sfincs.bnd/sfincs.bzs on coastal domains.
      - Optional USWB/WMO Areal Reduction Factor (ARF) for large watersheds (>100 km²).
    """
    base_root = Path(base_model_dir) / das_id
    if not base_root.exists():
        raise FileNotFoundError(f"Base model {base_root} not found. Run build_sfincs_standalone first.")

    # Infer active watershed area for dynamic recession duration & optional ARF (grid-only, skip slow subgrid read)
    sf_probe = SfincsModel(root=str(base_root), mode="r")
    sf_probe.read_config()
    sf_probe.read_grid()
    dx_m = float(sf_probe.config.get("dx", 40.0))
    dy_m = float(sf_probe.config.get("dy", dx_m))
    active_area_km2 = float(np.sum(sf_probe.mask.values > 0) * dx_m * dy_m / 1e6)
    _release_hydromt_log_handlers(base_root)
    del sf_probe

    eff_recession = STANDARD_RECESSION_HOURS if recession_hours is None else int(recession_hours)

    for rp in return_periods:
        case_dir = Path(base_model_dir) / f"{das_id}_{rp}"
        print(f"[{das_id}][{rp}] Generating direct rainfall model configuration at {case_dir}...")

        # Find rainfall dataset first so real multi-day historical events auto-configure their timeline
        nc_candidates = [
            Path(rainfall_dir) / f"rainfall_{rp}_hourly.nc",
            Path(rainfall_dir) / f"rainfall_{rp}.nc",
            Path(rainfall_dir) / f"{rp}.nc",
        ]
        nc_path = next((cand for cand in nc_candidates if cand.exists()), None)
        if not nc_path:
            raise FileNotFoundError(f"Rainfall NetCDF for {rp} not found in {rainfall_dir}. Checked: {[str(c) for c in nc_candidates]}")

        ds = xr.open_dataset(nc_path)
        var_name = "precip" if "precip" in ds.data_vars else next(
            (v for v in ds.data_vars if "time" in ds[v].dims), list(ds.data_vars.keys())[0]
        )
        precip_da = ds[var_name]

        # Resolve simulation timeline: use NetCDF event timestamps automatically if caller kept
        # synthetic design-storm defaults or passed None, while preserving exact design-storm behavior.
        nc_times = pd.to_datetime(precip_da["time"].values) if "time" in precip_da.coords else pd.DatetimeIndex([])
        eff_tstart_str = tstart
        eff_tref_str = tref
        eff_storm_hours = storm_hours
        if len(nc_times) > 0:
            nc_t0 = nc_times[0]
            nc_n_hours = int(len(nc_times))
            if eff_tstart_str is None or eff_tref_str is None or eff_storm_hours is None:
                eff_tstart_str = nc_t0.strftime("%Y%m%d %H%M%S")
                eff_tref_str = eff_tstart_str
                eff_storm_hours = nc_n_hours
            else:
                req_t0 = pd.to_datetime(eff_tstart_str, format="%Y%m%d %H%M%S")
                req_t1 = req_t0 + pd.Timedelta(hours=int(eff_storm_hours))
                overlap = int(((nc_times >= req_t0) & (nc_times < req_t1)).sum())
                if overlap == 0 or (nc_n_hours != int(eff_storm_hours) and not str(rp).lower().startswith("rp")):
                    eff_tstart_str = nc_t0.strftime("%Y%m%d %H%M%S")
                    eff_tref_str = eff_tstart_str
                    eff_storm_hours = nc_n_hours
                    print(
                        f"  [AUTO-EVENT] Adopted timeline from {nc_path.name}: "
                        f"tstart={eff_tstart_str}, storm_hours={eff_storm_hours}h"
                    )
        else:
            eff_tstart_str = eff_tstart_str or "20240101 000000"
            eff_tref_str = eff_tref_str or eff_tstart_str
            eff_storm_hours = int(eff_storm_hours or 24)

        total_hours = int(eff_storm_hours) + eff_recession
        tstart_dt = pd.to_datetime(eff_tstart_str, format="%Y%m%d %H%M%S")
        tstop_dt = tstart_dt + pd.Timedelta(hours=total_hours)
        tstop_str = tstop_dt.strftime("%Y%m%d %H%M%S")

        print(
            f"[{das_id}][{rp}] Active area={active_area_km2:.1f} km² | Timeline: tstart={eff_tstart_str}, tstop={tstop_str} "
            f"(Duration: {total_hours}h = {eff_storm_hours}h storm + {eff_recession}h recession)"
        )

        if rainfall_arf is not None:
            arf_factor = float(np.clip(float(rainfall_arf), 0.50, 1.50))
            if abs(arf_factor - 1.0) > 1e-4:
                print(f"[{das_id}][{rp}] Applying numeric Areal Rainfall Factor (rainfall_arf = {arf_factor:.3f}).")
        elif apply_arf:
            arf_factor = compute_wmo_arf(active_area_km2, duration_hr=float(eff_storm_hours))
            if arf_factor < 0.999:
                print(f"[{das_id}][{rp}] Applying WMO/USWB Areal Reduction Factor (ARF = {arf_factor:.3f}) for {active_area_km2:.1f} km² catchment.")
        else:
            arf_factor = 1.0

        sf = SfincsModel(root=str(base_root), mode="r")
        sf.read_config()
        sf.read_grid()
        sf.read_geoms()
        sf.read_forcing()

        # Simulation time configuration
        sf.set_config("tref", eff_tref_str)
        sf.set_config("tstart", eff_tstart_str)
        sf.set_config("tstop", tstop_str)

        # Output intervals & safe numerical speed tuning
        sf.set_config("dtout", float(dtout))
        sf.set_config("dtmaxout", float(total_hours * 3600))  # Ensure zsmax covers full run
        sf.set_config("dtwnd", min(float(sf.config.get("dtwnd", 1800)), 3600.0))
        sf.set_config("alpha", float(alpha))
        sf.set_config("huthresh", float(huthresh))
        sf.set_config("viscosity", int(viscosity))

        # Standardize coordinates & Detect CRS (Issue H4)
        dims = list(precip_da.dims)
        is_geographic = False
        if "lat" in dims and "lon" in dims:
            is_geographic = True
            precip_da = precip_da.transpose("time", "lat", "lon")
            precip_da.raster.set_crs(4326)
        elif "y" in dims and "x" in dims:
            precip_da = precip_da.transpose("time", "y", "x")
            if precip_da.raster.crs is None:
                precip_da.raster.set_crs(sf.crs)

        # Check Bounding Box Coverage (Issue H4)
        # Note: HydroMT SfincsModel.bbox is already in EPSG:4326 (lon/lat); use sf.grid.raster.bounds for projected CRS.
        if is_geographic:
            m_minlon, m_minlat, m_maxlon, m_maxlat = sf.bbox
            rain_minlon, rain_minlat, rain_maxlon, rain_maxlat = precip_da.raster.bounds
            if not (rain_minlon <= m_minlon and rain_maxlon >= m_maxlon and rain_minlat <= m_minlat and rain_maxlat >= m_maxlat):
                print(f"[WARNING] Rainfall bounding box [{rain_minlon:.2f}, {rain_minlat:.2f}, {rain_maxlon:.2f}, {rain_maxlat:.2f}] does not fully contain model domain [{m_minlon:.2f}, {m_minlat:.2f}, {m_maxlon:.2f}, {m_maxlat:.2f}]!")

        # Cast to float32 before reprojection to halve disk & RAM footprint (SFINCS reads float32 internally)
        src_crs = precip_da.raster.crs
        precip_da = precip_da.astype(np.float32)

        # QA Check on active cells using 2D storm-total reprojection (~12 MB instead of multi-GB 3D stack)
        active_mask = (sf.mask.values > 0)
        storm_sum_src = precip_da.sum(dim="time", skipna=False).astype(np.float32)
        if src_crs is not None:
            storm_sum_src.raster.set_crs(src_crs)
        event_total_arr = storm_sum_src.raster.reproject_like(sf.grid, method="nearest").values
        active_event_totals = event_total_arr[active_mask]
        nan_count = int(np.isnan(active_event_totals).sum())
        if nan_count > 0:
            nan_pct = (nan_count / max(len(active_event_totals), 1)) * 100.0
            src_valid_2d = np.isfinite(storm_sum_src.values)
            if nan_pct <= 25.0 and src_valid_2d.any():
                # Coarse land-masked satellite products (e.g., 0.05 deg CHIRPS) often mask coastal capes/islands
                # as ocean NaN. Fill coastal border NaNs from the nearest valid land pixel on the coarse source grid
                # (restoring exact HydroMT interpolate_na behavior without loading multi-GB 3D fine stacks).
                prev_nan_count = nan_count
                ny_idx, nx_idx = ndimage.distance_transform_edt(
                    ~src_valid_2d, return_distances=False, return_indices=True
                )
                src_vals = np.asarray(precip_da.values, dtype=np.float32)
                # Vectorized nearest-land fill across all timesteps (time, y, x)
                filled_vals = np.where(
                    np.isfinite(src_vals),
                    src_vals,
                    src_vals[:, ny_idx, nx_idx],
                ).astype(np.float32)
                precip_da = precip_da.copy(data=filled_vals)
                if src_crs is not None:
                    precip_da.raster.set_crs(src_crs)
                storm_sum_src = precip_da.sum(dim="time", skipna=False).astype(np.float32)
                if src_crs is not None:
                    storm_sum_src.raster.set_crs(src_crs)
                event_total_arr = storm_sum_src.raster.reproject_like(sf.grid, method="nearest").values
                active_event_totals = event_total_arr[active_mask]
                nan_count = int(np.isnan(active_event_totals).sum())
                if nan_count == 0:
                    print(
                        f"[{das_id}][{rp}] Repaired {prev_nan_count:,} coastal edge NaN cell(s) "
                        f"({nan_pct:.2f}% of active domain) from nearest land rainfall pixel (CHIRPS coastal mask fill)."
                    )
        if nan_count > 0:
            raise ValueError(f"Rainfall contains {nan_count} NaN values within active model cells! Rainfall data is incomplete.")

        zero_rain_count = int((active_event_totals == 0.0).sum())
        zero_rain_pct = (zero_rain_count / max(len(active_event_totals), 1)) * 100.0
        if zero_rain_pct > 0.5:
            print(f"[WARNING] {zero_rain_pct:.2f}% of active catchment cells receive zero rainfall.")

        design_depth_mm = float(np.nan_to_num(event_total_arr, nan=0.0).mean() * float(arf_factor))
        del storm_sum_src, event_total_arr, active_event_totals, active_mask

        if bws_inflow_hydrographs and os.path.exists(bws_inflow_hydrographs):
            print(f"[{das_id}][{rp}] Applying upstream discharge forcing...")

        # Write base case files & config first (skipping slow subgrid re-encoding via fast OS copy)
        sf.set_config("netamprfile", "precip_2d.nc")
        sf.set_root(str(case_dir), mode="w+")
        sf.write_grid()
        sf.write_geoms()
        sf.write_forcing()
        sf.write_states()
        sf.write_config()
        sbg_name = sf.config.get("sbgfile", "sfincs_subgrid.nc")
        src_sbg = base_root / sbg_name
        if src_sbg.exists():
            shutil.copy2(src_sbg, case_dir / sbg_name)

        # Stream reprojected float32 rainfall forcing + recession padding directly to precip_2d.nc
        time_coords = pd.date_range(start=tstart_dt, periods=total_hours + 1, freq="1h")
        tref_dt = pd.to_datetime(eff_tref_str, format="%Y%m%d %H%M%S")
        integrated_padded_depth_mm = _write_streamed_precip_2d_nc(
            precip_nc_path=case_dir / "precip_2d.nc",
            precip_da=precip_da,
            sf_grid=sf.grid,
            time_coords=time_coords,
            tref_dt=tref_dt,
            arf_factor=arf_factor,
        )

        # Volume Conservation QA Check (Issue C2)
        vol_diff_pct = abs(design_depth_mm - integrated_padded_depth_mm) / max(design_depth_mm, 1e-5) * 100.0
        if vol_diff_pct > 1.0:
            raise AssertionError(f"Forcing volume check failed: padded rainfall differs from design depth by {vol_diff_pct:.2f}% (> 1%)!")

        print(f"[{das_id}][{rp}] Forcing volume check passed: domain-mean design depth = {design_depth_mm:.1f} mm, padded = {integrated_padded_depth_mm:.1f} mm")

        # Infiltration scheme: modern CNB (USDA-NRCS Curve Number with recovery) vs legacy constant qinf
        # Supports continuous numeric `cn_amc_level` (1.0=dry, 2.0=normal, 2.5=wet, 3.0=saturated)
        # or auto selection (2.0 for RP2-RP10, 3.0 for RP25-RP100) without double-counting saturation.
        eff_amc_level: Optional[float] = None
        if cn_amc_level is not None:
            eff_amc_level = float(np.clip(float(cn_amc_level), 1.0, 3.0))
        elif amc_condition is not None:
            ac = str(amc_condition).strip().lower()
            if ac in {"amc1", "amc-i", "1"}:
                eff_amc_level = 1.0
            elif ac in {"amc2", "amc-ii", "2"}:
                eff_amc_level = 2.0
            elif ac in {"amc3", "amc-iii", "3"}:
                eff_amc_level = 3.0
        if eff_amc_level is None:
            rp_digits = "".join(ch for ch in str(rp) if ch.isdigit())
            rp_num = int(rp_digits) if rp_digits else 100
            eff_amc_level = 3.0 if rp_num >= 25 else 2.0

        cn2_p = Path(cn_amc2_tif)
        cn3_p = Path(cn_amc3_tif)
        cn_path = cn3_p if eff_amc_level >= 2.999 else cn2_p
        if str(infiltration_mode).lower() == "cnb" and (cn_path.exists() or cn2_p.exists()):
            _apply_cnb_infiltration_to_case(
                case_dir,
                sf,
                cn_path if cn_path.exists() else cn2_p,
                initial_sat_frac=0.0,
                ks_recovery_mmhr=float(ks_recovery_mmhr),
                cn_amc_level=eff_amc_level,
                cn_amc2_tif=cn2_p if cn2_p.exists() else None,
                cn_amc3_tif=cn3_p if cn3_p.exists() else None,
            )
        else:
            if str(infiltration_mode).lower() == "cnb":
                print(f"  [NOTE] CN raster {cn_path} not found; retaining constant qinf from base model.")
            qinf_path = case_dir / "sfincs.qinf"
            if qinf_path.exists() and amc_scale is not None and amc_scale < 1.0:
                qinf_arr = np.fromfile(qinf_path, dtype=np.float32)
                qinf_amc = (qinf_arr * amc_scale).astype(np.float32)
                qinf_amc.tofile(qinf_path)
                print(f"[{das_id}][{rp}] Scaled soil infiltration to AMC-III (factor: {amc_scale:.2f}x; mean qinf: {np.mean(qinf_arr):.3f} -> {np.mean(qinf_amc):.3f} mm/hr)")

        # Coastal MHHW tailwater forcing (+0.80m default on coastal msk=2 cells)
        if coastal_mhhw_m is not None and float(coastal_mhhw_m) > 0.0:
            _apply_coastal_mhhw_to_case(case_dir, sf, mhhw_m=float(coastal_mhhw_m))

        ds.close()
        _release_hydromt_log_handlers(case_dir)
        _release_hydromt_log_handlers(base_root)
        del ds, precip_da, sf
        gc.collect()
        print(f"[{das_id}][{rp}] Case configuration ready at {case_dir}.")


DEFAULT_SFINCS_DOCKER_IMAGE = "deltares/sfincs-cpu:sfincs-v2.4.0-Galibier-Release"


def is_rp_output_complete(
    das_id: str,
    rp: str,
    output_maps_dir: Union[str, Path] = "outputs",
) -> bool:
    """
    Returns True only when all core final hazard deliverables for `(das_id, rp)` exist
    and are non-empty (`Flood_Depth.tif`, `FloodHazard_Classes.tif`, `FloodHazard_Index.tif`,
    and `qa_report.json`), preventing half-written interrupted runs from being falsely skipped.
    """
    das_tag = format_output_cluster_id(das_id)
    rp_tag = format_output_rp(rp)
    prefix = f"{das_tag}_{rp_tag}"
    out_dir = Path(output_maps_dir) / das_id / rp
    if not out_dir.is_dir():
        return False
    required_files = [
        out_dir / f"{prefix}_Flood_Depth.tif",
        out_dir / f"{prefix}_FloodHazard_Classes.tif",
        out_dir / f"{prefix}_FloodHazard_Index.tif",
        out_dir / "qa_report.json",
    ]
    return all(p.is_file() and p.stat().st_size > 0 for p in required_files)


def filter_pending_rps(
    das_id: str,
    return_periods: List[str],
    output_maps_dir: Union[str, Path] = "outputs",
    skip_completed: bool = True,
) -> Tuple[List[str], List[str]]:
    """
    Splits `return_periods` into `(pending_rps, completed_rps)` for crash/timeout-safe
    auto-resume across Google Colab sessions or long local batch runs.
    """
    if not skip_completed:
        return list(return_periods), []
    pending: List[str] = []
    completed: List[str] = []
    for rp in return_periods:
        if is_rp_output_complete(das_id, rp, output_maps_dir=output_maps_dir):
            completed.append(rp)
        else:
            pending.append(rp)
    return pending, completed


def resolve_sfincs_command(
    model_dir: Union[str, Path],
    sfincs_exe: Optional[str] = None,
    platform: Optional[str] = None,
    docker_image: Optional[str] = None,
    udocker_container: Optional[str] = None,
) -> Tuple[List[str], str]:
    """
    Resolves the OS-appropriate SFINCS v2.4.0 solver command across Windows, Linux, and Google Colab:
      - Windows: prefers native `bin/sfincs.exe` (or `SFINCS_PATH` / `sfincs.exe` on PATH), then Docker.
      - Linux / Google Colab: NEVER executes `.exe` Windows binaries (preventing `Exec format error`);
        prefers native Linux `bin/sfincs` / `/usr/local/bin/sfincs` / `sfincs` on PATH, then `udocker`
        (reusing pre-created container `SFINCS_UDOCKER_CONTAINER` if set, else running
        `deltares/sfincs-cpu:sfincs-v2.4.0-Galibier-Release`), then `docker`.

    Returns: `(cmd_list, backend_label)` where `backend_label` is `'native'`, `'udocker'`, or `'docker'`.
    """
    plat = (platform or sys.platform).lower()
    is_win = plat.startswith("win")
    abs_model_dir = os.path.abspath(str(model_dir))

    env_path = os.environ.get("SFINCS_PATH")
    if is_win:
        raw_candidates = [
            sfincs_exe,
            env_path,
            str(Path("bin/sfincs.exe").resolve()),
            str(Path("env-sfincs/Scripts/sfincs.exe").resolve()),
            "sfincs.exe",
        ]
    else:
        raw_candidates = [
            sfincs_exe,
            env_path,
            str(Path("bin/sfincs").resolve()),
            "/usr/local/bin/sfincs",
            "sfincs",
        ]

    resolved_exe = None
    for cand in raw_candidates:
        if not cand:
            continue
        cand_str = str(cand).strip()
        if not cand_str:
            continue
        # Guard: never select a Windows PE `.exe` binary on Linux/macOS/Colab!
        if not is_win and cand_str.lower().endswith(".exe"):
            continue
        if os.path.isfile(cand_str):
            if not is_win and not os.access(cand_str, os.X_OK):
                try:
                    os.chmod(cand_str, os.stat(cand_str).st_mode | 0o111)
                except OSError:
                    pass
            resolved_exe = cand_str
            break
        which_hit = shutil.which(cand_str)
        if which_hit and (is_win or not which_hit.lower().endswith(".exe")):
            resolved_exe = which_hit
            break

    if resolved_exe:
        return [resolved_exe], "native"

    eff_image = (
        docker_image
        or os.environ.get("SFINCS_DOCKER_IMAGE")
        or DEFAULT_SFINCS_DOCKER_IMAGE
    )
    eff_container = udocker_container or os.environ.get("SFINCS_UDOCKER_CONTAINER")
    omp_threads = os.environ.get("OMP_NUM_THREADS")
    omp_wait = os.environ.get("OMP_WAIT_POLICY") or ("PASSIVE" if not is_win else None)
    omp_flags: List[str] = []
    if omp_threads:
        omp_flags.extend(["-e", f"OMP_NUM_THREADS={omp_threads}"])
    if omp_wait:
        omp_flags.extend(["-e", f"OMP_WAIT_POLICY={omp_wait}"])

    if shutil.which("udocker"):
        if eff_container:
            cmd = [
                "udocker",
                "--allow-root",
                "run",
                "--workdir=/data",
                *omp_flags,
                "-v",
                f"{abs_model_dir}:/data",
                str(eff_container),
            ]
        else:
            cmd = [
                "udocker",
                "--allow-root",
                "run",
                "--rm",
                "--workdir=/data",
                *omp_flags,
                "-v",
                f"{abs_model_dir}:/data",
                str(eff_image),
            ]
        return cmd, "udocker"

    if shutil.which("docker"):
        cmd = [
            "docker",
            "run",
            "--rm",
            *omp_flags,
            "-v",
            f"{abs_model_dir}:/data",
            str(eff_image),
        ]
        return cmd, "docker"

    if is_win:
        raise FileNotFoundError(
            "No SFINCS simulation solver found! Place native Windows sfincs.exe inside 'bin/sfincs.exe' "
            "or install Docker."
        )
    raise FileNotFoundError(
        "No Linux/Colab SFINCS solver found! On Google Colab, install udocker and pull "
        f"'{DEFAULT_SFINCS_DOCKER_IMAGE}' (see notebook/master/000_colab_sfincs_batch_runner.ipynb), "
        "or place a native Linux executable at 'bin/sfincs'."
    )


def run_sfincs_model(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    sfincs_exe: Optional[str] = None,
    docker_image: Optional[str] = None,
    udocker_container: Optional[str] = None,
    skip_if_complete: bool = False,
    output_maps_dir: Union[str, Path] = "outputs",
):
    """
    Executes the SFINCS hydrodynamic simulation engine with live terminal progress bar.
    Automatically adapts across Windows (`bin/sfincs.exe`), native Linux (`bin/sfincs`),
    Google Colab (`udocker`), and Docker, and supports optional auto-resume via `skip_if_complete=True`.
    """
    import re
    from tqdm.auto import tqdm

    if skip_if_complete and is_rp_output_complete(das_id, rp, output_maps_dir=output_maps_dir):
        print(f"[{das_id}][{rp}] [AUTO-RESUME] Final outputs already complete in {Path(output_maps_dir) / das_id / rp}; skipping simulation.")
        return

    model_dir = Path(base_model_dir) / f"{das_id}_{rp}"
    if not model_dir.exists():
        raise FileNotFoundError(f"Model directory {model_dir} not found.")

    cmd, backend = resolve_sfincs_command(
        model_dir=model_dir,
        sfincs_exe=sfincs_exe,
        docker_image=docker_image,
        udocker_container=udocker_container,
    )

    log_path = model_dir / "sfincs_run.log"
    print(f"[{das_id}][{rp}] Running SFINCS hydrodynamic engine via '{backend}' (Logging to {log_path})...")

    # Remove stale results file
    map_nc = model_dir / "sfincs_map.nc"
    if map_nc.exists():
        try:
            os.remove(map_nc)
        except OSError:
            pass

    env = _env.get_proj_env()
    use_pty = False
    if not sys.platform.startswith("win"):
        env.setdefault("OMP_WAIT_POLICY", "PASSIVE")
        try:
            import errno as _errno
            import pty as _pty
            use_pty = True
        except ImportError:
            use_pty = False

    with open(log_path, "w", encoding="utf-8") as log_file:
        master_fd = None
        slave_fd = None
        if use_pty:
            try:
                master_fd, slave_fd = _pty.openpty()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(model_dir),
                    stdout=slave_fd,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    env=env,
                )
                os.close(slave_fd)
                slave_fd = None
            except OSError:
                if slave_fd is not None:
                    os.close(slave_fd)
                if master_fd is not None:
                    os.close(master_fd)
                master_fd = None
                use_pty = False

        if not use_pty:
            proc = subprocess.Popen(
                cmd,
                cwd=str(model_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
                env=env,
            )

        pbar = tqdm(
            total=100,
            desc=f"[{das_id}][{rp}] SFINCS Simulation",
            unit="%",
            bar_format="{l_bar}{bar}| {n:.0f}% [{elapsed}<{remaining}, {rate_fmt}]"
        )

        last_pct = 0
        pct_regex = re.compile(r"(\d+)\s*%\s*complete")

        def _handle_line(raw_line: str) -> None:
            nonlocal last_pct
            clean_line = raw_line.replace("\r", "")
            log_file.write(clean_line)
            log_file.flush()

            low = clean_line.lower()
            if "openmp" in low or "threads" in low:
                tqdm.write(f"  [SFINCS] {clean_line.strip()}")

            match = pct_regex.search(clean_line)
            if match:
                current_pct = int(match.group(1))
                if current_pct > last_pct:
                    pbar.update(current_pct - last_pct)
                    last_pct = current_pct

        try:
            if use_pty and master_fd is not None:
                buf = ""
                while True:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError as exc:
                        if exc.errno == _errno.EIO:
                            break  # Normal Linux PTY EOF when child process exits
                        raise
                    if not chunk:
                        break
                    buf += chunk.decode("utf-8", errors="replace")
                    while "\n" in buf:
                        line_part, buf = buf.split("\n", 1)
                        _handle_line(line_part + "\n")
                if buf:
                    _handle_line(buf)
                proc.wait()
            else:
                for line in iter(proc.stdout.readline, ""):
                    _handle_line(line)
                proc.stdout.close()
                proc.wait()
        except KeyboardInterrupt:
            pbar.close()
            print(f"\n[INTERRUPTED] Stopping SFINCS subprocess cleanly for [{das_id}][{rp}]...")
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise
        finally:
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass

        if last_pct < 100 and proc.returncode == 0:
            pbar.update(100 - last_pct)
        pbar.close()

        if proc.returncode != 0:
            err_snippet = ""
            if log_path.exists():
                try:
                    with open(log_path, "r", encoding="utf-8", errors="ignore") as lf:
                        lines = lf.readlines()
                        err_snippet = "".join(lines[-35:])
                except Exception:
                    pass
            print(f"\n❌ SFINCS Simulation Failed for [{das_id}][{rp}] (Exit Code {proc.returncode})!\n"
                  f"--- Tail of sfincs_run.log ---\n{err_snippet}\n"
                  f"--------------------------------", file=sys.stderr)
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=err_snippet)

    print(f"[{das_id}][{rp}] Simulation finished successfully.")


def _clip_and_mask_raster(
    raster_path: str,
    geom_mask: gpd.GeoDataFrame,
    lake_gpkg: Optional[str] = "data/lake.gpkg",
):
    """
    Clips a raster precisely to the cluster polygon boundary and masks out permanent lake water bodies.
    """
    with rasterio.open(raster_path) as src:
        if geom_mask.crs != src.crs:
            geom_mask = geom_mask.to_crs(src.crs)
        shapes = [geom for geom in geom_mask.geometry if geom.is_valid]

        existing_tags = src.tags()
        out_image, out_transform = rasterio.mask.mask(src, shapes, crop=False)
        out_meta = src.meta.copy()

        if lake_gpkg and os.path.exists(lake_gpkg):
            try:
                lake_gdf = gpd.read_file(lake_gpkg)
                if not lake_gdf.empty:
                    if lake_gdf.crs != src.crs:
                        lake_gdf = lake_gdf.to_crs(src.crs)

                    union_das = geom_mask.geometry.union_all() if hasattr(geom_mask.geometry, "union_all") else geom_mask.geometry.unary_union
                    lake_sub = lake_gdf[lake_gdf.intersects(union_das)]

                    if not lake_sub.empty:
                        lake_shapes = [geom for geom in lake_sub.geometry if geom.is_valid]
                        from rasterio.io import MemoryFile
                        mem_meta = out_meta.copy()
                        mem_meta.update({"height": out_image.shape[1], "width": out_image.shape[2], "transform": out_transform})
                        with MemoryFile() as memfile:
                            with memfile.open(**mem_meta) as mem_dst:
                                mem_dst.write(out_image)
                            with memfile.open() as mem_src:
                                out_image, out_transform = rasterio.mask.mask(mem_src, lake_shapes, invert=True, crop=False)
            except Exception as e:
                print(f"Note: Lake masking skipped: {e}")

        out_meta.pop("blockxsize", None)
        out_meta.pop("blockysize", None)
        out_meta.pop("tiled", None)
        out_meta.update({
            "height": out_image.shape[1],
            "width": out_image.shape[2],
            "transform": out_transform,
            "compress": "lzw"
        })

    with rasterio.open(raster_path, "w", **out_meta) as dst:
        dst.write(out_image)
        if existing_tags:
            dst.update_tags(**existing_tags)



def refine_flood_hazard_raster(
    depth_tif: str,
    dep_path: Union[str, Path],
    hmin: float = 0.15,
    island_mmu_px: Optional[int] = None,   # Optional pixel override; defaults to island_mmu_ha (1.00 ha @ 1:50,000)
    hole_mmu_px: Optional[int] = None,     # Optional pixel override; defaults to hole_mmu_ha (1.00 ha @ 1:50,000)
    island_mmu_ha: float = 1.0,            # Official 1:50,000 MMU (2x2mm = 1.00 ha; SNI 6502.3:2010 / Peraturan BIG No. 18/2021)
    hole_mmu_ha: float = 1.0,              # Resolution-independent 1.00 ha hydrostatic enclosed void limit
    min_hole_ha: float = 0.09,             # Resolution-independent 30m x 30m (0.09 ha = 1 FABDEM pixel) sub-DEM pinhole fill
    bridge_radius: int = 3,    # Circular morphological closing radius (px @ 10m; auto-scaled to physical 30m)
    smooth_sigma: float = 1.0, # Boundary anti-aliasing sigma (px @ 10m; auto-scaled to physical 10m)
    h_connect: float = 0.15,   # 0.15m core depth threshold for hydraulic connectivity bridging (aligned with hmin)
    freeboard_m: float = 0.0,  # Strict deterministic default = 0.0m (no invented water; use only for explicit DEM uncertainty sensitivity envelopes)
    max_ext_dist_m: float = 0.0,      # Max outward WSE bilinear edge-NaN recovery distance [m] (default 80.0m in postprocess)
    max_ext_slope_deg: float = 5.0,   # Slope ceiling [deg] if optional uncertainty freeboard sensitivity is enabled
    depth_offset: float = 0.0,
    depth_scale: float = 1.0,
    cosmetic: bool = False,
    out_display_tif: Optional[str] = None,
    max_slope_deg: Optional[float] = 8.0,  # Prunes narrow hillslope sheet noise (>= 8 deg, Van Zuidam 1985) outside RBI rivers
    steep_cliff_deg: Optional[float] = 15.0, # Prunes unchannelized steep cliff pooling (>= 15 deg, Van Zuidam 1985) outside RBI rivers
    hillslope_mmu_ha: float = 1.0,         # Removes disconnected < 1.0 ha (1:50k MMU) non-river specks on slopes >= 5 deg
    hillslope_slope_deg: float = 5.0,      # Slope threshold (deg, Van Zuidam 1985) for disconnected hillslope speckle sieve
    rivers_gpkg: Optional[str] = "data/rivers.gpkg",
) -> None:
    """
    Refines raw downscaled flood depth rasters using the unified `flood_core.refine_flood_depth_tile`
    algorithm (strictly respecting hydrostatics Zs - DEM >= hmin and enforcing the 4-connected
    30m x 30m = 0.09 ha native FABDEM minimum feature floor).
    """
    depth_p = Path(depth_tif)
    # 1. Preserve raw depth raster (Issue M7)
    raw_depth_path = depth_p.parent / f"{depth_p.stem}_raw{depth_p.suffix}"
    if not raw_depth_path.exists():
        shutil.copy2(depth_p, raw_depth_path)
    if depth_p.name == "flood_depth_10m.tif":
        legacy_raw = depth_p.parent / "flood_depth_10m_raw.tif"
        if not legacy_raw.exists():
            shutil.copy2(depth_p, legacy_raw)

    with rasterio.open(depth_tif) as src_d:
        raw_depth = src_d.read(1).astype(np.float32)
        profile = src_d.profile.copy()
        nodata_d = src_d.nodata
        raster_bounds = src_d.bounds
        raster_crs = src_d.crs

    if nodata_d is not None and np.isfinite(nodata_d):
        raw_depth = np.where(raw_depth == nodata_d, np.nan, raw_depth)

    px_w = abs(float(profile["transform"][0]))
    px_h = abs(float(profile["transform"][4]))

    with rasterio.open(str(dep_path)) as src_dem:
        dem_nodata = src_dem.nodata
        if src_dem.shape == raw_depth.shape:
            dem = src_dem.read(1).astype(np.float32)
        else:
            dem = np.full_like(raw_depth, np.nan, dtype=np.float32)
            rasterio.warp.reproject(
                source=rasterio.band(src_dem, 1),
                destination=dem,
                src_transform=src_dem.transform,
                src_crs=src_dem.crs,
                dst_transform=profile["transform"],
                dst_crs=profile["crs"],
                resampling=rasterio.warp.Resampling.bilinear,
                src_nodata=dem_nodata,
                dst_nodata=np.nan,
            )

    dem = sanitize_dem_array(dem, nodata=dem_nodata)

    rivers_gdf = None
    need_riv = (max_slope_deg is not None and max_slope_deg > 0) or (steep_cliff_deg is not None and steep_cliff_deg > 0)
    if need_riv and rivers_gpkg and os.path.exists(rivers_gpkg):
        try:
            rivers_gdf = gpd.read_file(rivers_gpkg, bbox=tuple(raster_bounds))
            if not rivers_gdf.empty and str(rivers_gdf.crs) != str(raster_crs):
                rivers_gdf = rivers_gdf.to_crs(raster_crs)
        except Exception:
            rivers_gdf = None

    final_depth, meta_px = refine_flood_depth_tile(
        raw_depth=raw_depth,
        dem=dem,
        px_w=px_w,
        px_h=px_h,
        transform=profile["transform"],
        raster_crs=raster_crs,
        hmin=hmin,
        island_mmu_px=island_mmu_px,
        hole_mmu_px=hole_mmu_px,
        island_mmu_ha=island_mmu_ha,
        hole_mmu_ha=hole_mmu_ha,
        min_hole_ha=min_hole_ha,
        bridge_radius=bridge_radius,
        smooth_sigma=smooth_sigma,
        h_connect=h_connect,
        freeboard_m=freeboard_m,
        max_ext_dist_m=max_ext_dist_m,
        max_ext_slope_deg=max_ext_slope_deg,
        max_slope_deg=max_slope_deg,
        steep_cliff_deg=steep_cliff_deg,
        hillslope_mmu_ha=hillslope_mmu_ha,
        hillslope_slope_deg=hillslope_slope_deg,
        depth_offset=depth_offset,
        depth_scale=depth_scale,
        rivers_gdf=rivers_gdf,
    )

    eff_hole_mmu_px = meta_px["hole_mmu_px"]
    eff_island_mmu_px = meta_px["island_mmu_px"]
    eff_min_hole_px = meta_px["min_hole_px"]

    profile.update(dtype=rasterio.float32, count=1, nodata=np.nan, compress="lzw")
    res_m = abs(profile["transform"][0])
    hole_mmu_ha_eff = round((eff_hole_mmu_px * (res_m ** 2)) / 10000.0, 2)
    min_hole_ha_eff = round((eff_min_hole_px * (res_m ** 2)) / 10000.0, 2)

    target_write_path = depth_tif
    with rasterio.open(target_write_path, "w", **profile) as dst:
        dst.write(final_depth, 1)
        desc = f"Refined Physical Flood Depth {res_m:.0f}m (Unified Hydrostatic v2.1 & 30x30m MMU Filtered)"
        dst.set_band_description(1, desc)
        dst.update_tags(
            hmin=str(hmin),
            hole_mmu_px=str(eff_hole_mmu_px),
            island_mmu_px=str(eff_island_mmu_px),
            min_hole_px=str(eff_min_hole_px),
            mmu_scale="1:50000",
            mmu_standard=f"1:50,000 cartographic legibility 2x2mm ({hole_mmu_ha_eff:.2f} ha) & 30m FABDEM floor ({min_hole_ha_eff:.2f} ha); SNI 6502.3:2010 / Peraturan BIG No. 18/2021 sliver cleanup",
            bridge_radius=str(bridge_radius),
            smooth_sigma=str(smooth_sigma),
            h_connect=str(h_connect),
            freeboard_m=str(freeboard_m),
            max_ext_dist_m=str(max_ext_dist_m),
            max_ext_slope_deg=str(max_ext_slope_deg),
            max_slope_deg=str(max_slope_deg),
            steep_cliff_deg=str(steep_cliff_deg),
            cosmetic=str(cosmetic),
            depth_scale=str(depth_scale),
            depth_offset=str(depth_offset),
        )

    if cosmetic and out_display_tif and str(out_display_tif) != str(depth_tif):
        shutil.copy2(depth_tif, out_display_tif)

    print(f"[OK] Refined physical depth written to: {target_write_path} (bridge_radius={bridge_radius}, smooth_sigma={smooth_sigma}, min_feature_px={eff_min_hole_px}/{eff_island_mmu_px}, hole_mmu_px={eff_hole_mmu_px} [{hole_mmu_ha_eff:.2f} ha])")


def format_output_cluster_id(das_id: str) -> str:
    """Format cluster/domain ID for file naming: 'DAS_101' -> 'DAS101', 'DAS_108_A' -> 'DAS108_A', 'SUMBAR_ALL' -> 'SUMBAR_ALL'."""
    clean = str(das_id).strip()
    if clean.upper().startswith("DAS_"):
        return "DAS" + clean[4:]
    elif clean.upper().startswith("DAS"):
        return clean.upper()
    elif clean and clean[0].isalpha():
        return clean.upper()
    return f"DAS{clean}"


def format_output_rp(rp: str) -> str:
    """
    Format return period or named historical event scenario for file naming:
      - Return periods: 'rp100' -> 'RP100', '100' -> 'RP100'
      - Historical event scenarios: 'senyar2025' -> 'SENYAR2025'
    """
    clean = str(rp).strip()
    if clean.lower().startswith("rp"):
        return f"RP{clean[2:]}"
    if clean.isdigit():
        return f"RP{clean}"
    return clean.upper()


def postprocess_sfincs_hazard(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    output_maps_dir: str = "outputs",
    das_clusters_gpkg: str = "data/das_clusters/sumbar_das_cluster.gpkg",
    lake_gpkg: str = "data/lake.gpkg",
    hmin: float = 0.15,                    # 15 cm minimum flood hazard depth (Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021)
    reproj_method: str = "bilinear",       # Wet-masked, cliff-guarded bilinear water level interpolation
    max_wse_jump_m: float = 1.0,           # Hydraulic-continuity cliff guard: prevents cross-cliff bilinear averaging
    island_mmu_px: Optional[int] = None,   # Optional pixel override; defaults to island_mmu_ha (1.00 ha @ 1:50,000)
    hole_mmu_px: Optional[int] = None,     # Optional pixel override; defaults to hole_mmu_ha (1.00 ha @ 1:50,000)
    island_mmu_ha: float = 1.0,            # 1:50,000 Kabupaten/Kota MMU: 2mm x 2mm = 1.00 ha (SNI 6502.3:2010; Peraturan BIG No. 18/2021)
    hole_mmu_ha: float = 1.0,              # 1.00 ha (2mm x 2mm @ 1:50,000 legibility) hydrostatic enclosed void limit
    min_hole_ha: float = 0.09,             # Native 30m x 30m (0.09 ha) sub-DEM pinhole fill (Hawker et al., 2022)
    mmu_scale: str = "1:50000",            # Official Kabupaten/Kota flood hazard scale
    bridge_radius: int = 3,                # 3 px (30m) circular morphological closing matching Indonesian road/embankment widths (10-30m)
    smooth_sigma: float = 1.0,             # 1.0 px (10m) Euclidean signed-distance boundary anti-aliasing (Borgefors, 1986)
    h_connect: float = 0.15,               # 0.15m core depth threshold for hydraulic connectivity bridging (aligned with hmin)
    freeboard_m: float = 0.0,              # Strict deterministic default = 0.0m (no synthetic water elevation added!)
    max_ext_dist_m: float = 80.0,          # 80m pure hydrostatic edge recovery strictly where Zs - DEM >= hmin
    max_ext_slope_deg: float = 5.0,        # Slope ceiling [deg] if optional DEM uncertainty freeboard sensitivity is enabled
    max_slope_deg: Optional[float] = 8.0,  # Prunes narrow hillslope sheet noise (>= 8 deg, Van Zuidam 1985; RBI rivers always protected)
    steep_cliff_deg: Optional[float] = 15.0, # Prunes unchannelized steep cliff pooling (>= 15 deg, Van Zuidam 1985; RBI rivers protected)
    hillslope_mmu_ha: float = 1.0,         # Removes disconnected < 1.0 ha (1:50k MMU) non-river specks on slopes >= 5 deg
    hillslope_slope_deg: float = 5.0,      # Slope threshold (deg, Van Zuidam 1985) for disconnected hillslope speckle sieve
    depth_offset: float = 0.0,
    depth_scale: float = 1.0,
    cosmetic: bool = False,
    classification_method: str = "depth",
    low_thresh: float = 0.76,
    high_thresh: float = 1.50,
    rivers_gpkg: Optional[str] = "data/rivers.gpkg",
    tile_size: int = 2048,
    tuning_meta: Optional[Dict[str, Any]] = None,
):
    """
    Downscales SFINCS water levels to high-resolution topography using the EXACT SAME unified
    engine (`flood_core.postprocess_sfincs_hazard_unified`) shared with the provincial SUMBAR_ALL
    pipeline. Guarantees algorithmic parity across per-DAS (10 m) and provincial (30 m) products.
    """
    return postprocess_sfincs_hazard_unified(
        das_id=das_id,
        rp=rp,
        base_model_dir=base_model_dir,
        output_maps_dir=output_maps_dir,
        das_clusters_gpkg=das_clusters_gpkg,
        lake_gpkg=lake_gpkg,
        hmin=hmin,
        reproj_method=reproj_method,
        max_wse_jump_m=max_wse_jump_m,
        island_mmu_px=island_mmu_px,
        hole_mmu_px=hole_mmu_px,
        island_mmu_ha=island_mmu_ha,
        hole_mmu_ha=hole_mmu_ha,
        min_hole_ha=min_hole_ha,
        mmu_scale=mmu_scale,
        bridge_radius=bridge_radius,
        smooth_sigma=smooth_sigma,
        h_connect=h_connect,
        freeboard_m=freeboard_m,
        max_ext_dist_m=max_ext_dist_m,
        max_ext_slope_deg=max_ext_slope_deg,
        max_slope_deg=max_slope_deg,
        steep_cliff_deg=steep_cliff_deg,
        hillslope_mmu_ha=hillslope_mmu_ha,
        hillslope_slope_deg=hillslope_slope_deg,
        depth_offset=depth_offset,
        depth_scale=depth_scale,
        cosmetic=cosmetic,
        classification_method=classification_method,
        low_thresh=low_thresh,
        high_thresh=high_thresh,
        rivers_gpkg=rivers_gpkg,
        tile_size=tile_size,
        tuning_meta=tuning_meta,
    )


def create_sfincs_flood_animation(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    output_maps_dir: str = "outputs",
    das_clusters_gpkg: str = "data/das_clusters/sumbar_das_cluster.gpkg",
    kecamatan_gpkg: str = "data/boundary_kecamatan.gpkg",
    kabkot_gpkg: str = "data/boundary_kabkot.gpkg",
    lake_gpkg: str = "data/lake.gpkg",
    fps: int = 2,
    hmin: float = 0.15,
    vmax: float = 3.0,
):
    """
    Renders an animated dynamic GIF showing flood wave propagation over the simulation duration.
    """
    import io
    try:
        import imageio.v2 as imageio
        use_imageio = True
    except ImportError:
        try:
            import imageio
            use_imageio = True
        except ImportError:
            use_imageio = False
            from PIL import Image as PILImage

    import matplotlib.pyplot as plt
    from matplotlib.colors import Normalize
    from rasterio.features import rasterize
    import contextily as cx

    model_dir = Path(base_model_dir) / f"{das_id}_{rp}"
    map_nc = model_dir / "sfincs_map.nc"
    if not map_nc.exists():
        raise FileNotFoundError(f"Results file {map_nc} not found at {map_nc}")

    sf = SfincsModel(str(model_dir), mode="r")
    sf.read_results()
    da_zs = sf.results["zs"]
    da_zb = sf.results.get("zb", None)

    time_steps = da_zs.sizes["time"]
    time_vals = [pd.to_datetime(t).strftime("%Y-%m-%d %H:%M") for t in da_zs["time"].values]

    das_tag = format_output_cluster_id(das_id)
    rp_tag = format_output_rp(rp)
    prefix = f"{das_tag}_{rp_tag}"

    out_dir = Path(output_maps_dir) / das_id / rp
    out_dir.mkdir(parents=True, exist_ok=True)
    anim_gif_path = out_dir / f"{prefix}_Flood_Animation.gif"

    print(f"[{das_id}][{rp}] Rendering {time_steps}-frame animation to {anim_gif_path}...")

    ny, nx = da_zs.shape[-2], da_zs.shape[-1]
    grid_shape = (ny, nx)
    transform = da_zs.raster.transform
    x_min, y_min, x_max, y_max = da_zs.raster.bounds

    zs_values = da_zs.values
    zb = sanitize_dem_array(da_zb.values) if (da_zb is not None and hasattr(da_zb, "values")) else np.zeros_like(zs_values[0])

    # Cluster boundary mask (portable across all Indonesian provinces)
    if not das_clusters_gpkg or str(das_clusters_gpkg).strip().lower() == "auto" or not os.path.exists(das_clusters_gpkg):
        das_clusters_gpkg = str(find_das_clusters_path(das_clusters_gpkg))

    das_gdf = gpd.read_file(das_clusters_gpkg)
    das_poly_native, _ = find_cluster_geometry(das_gdf, das_id)

    shapes_das = [geom for geom in das_poly_native.geometry if geom.is_valid]
    das_mask = rasterize(shapes_das, out_shape=grid_shape, transform=transform, fill=0, default_value=1)

    das_poly_3857 = das_poly_native.to_crs("EPSG:3857")
    bounds_3857 = das_poly_3857.total_bounds
    pad_x = (bounds_3857[2] - bounds_3857[0]) * 0.04
    pad_y = (bounds_3857[3] - bounds_3857[1]) * 0.04
    xlim_view = [bounds_3857[0] - pad_x, bounds_3857[2] + pad_x]
    ylim_view = [bounds_3857[1] - pad_y, bounds_3857[3] + pad_y]

    frames = []
    norm = Normalize(vmin=hmin, vmax=vmax)
    cmap = plt.get_cmap("Blues")

    for t_idx in range(time_steps):
        h_2d = np.maximum(zs_values[t_idx, :, :] - zb, 0.0)
        h_2d_masked = np.where(das_mask == 1, h_2d, np.nan)
        h_2d_masked[h_2d_masked < hmin] = np.nan

        transform_3857, width_3857, height_3857 = rasterio.warp.calculate_default_transform(
            das_poly_native.crs, "EPSG:3857", grid_shape[1], grid_shape[0], x_min, y_min, x_max, y_max
        )
        dest_h = np.full((height_3857, width_3857), np.nan, dtype=np.float32)

        rasterio.warp.reproject(
            source=h_2d_masked,
            destination=dest_h,
            src_transform=transform,
            src_crs=das_poly_native.crs,
            dst_transform=transform_3857,
            dst_crs="EPSG:3857",
            resampling=rasterio.warp.Resampling.bilinear,
            src_nodata=np.nan,
            dst_nodata=np.nan
        )

        bounds_extent_3857 = [
            transform_3857[2],
            transform_3857[2] + transform_3857[0] * width_3857,
            transform_3857[5] + transform_3857[4] * height_3857,
            transform_3857[5]
        ]

        fig, ax = plt.subplots(figsize=(10, 10), dpi=100)
        ax.set_xlim(xlim_view)
        ax.set_ylim(ylim_view)

        try:
            cx.add_basemap(ax, crs="EPSG:3857", source=cx.providers.Esri.WorldImagery, alpha=0.9, attribution=False)
        except Exception:
            pass

        das_poly_3857.plot(ax=ax, facecolor="none", edgecolor="#00FF00", linestyle="--", linewidth=1.4, alpha=0.9)

        if not np.all(np.isnan(dest_h)):
            ax.imshow(
                dest_h,
                extent=bounds_extent_3857,
                cmap=cmap,
                norm=norm,
                alpha=0.8,
                origin="upper",
                zorder=5
            )

        ax.set_title(f"Simulasi Propagasi Banjir: {das_id} ({rp.upper()})\nWaktu: (+{t_idx:02d}h)",
                     fontsize=11, fontweight="bold", pad=8)
        ax.set_axis_off()
        plt.tight_layout()

        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=100, bbox_inches="tight")
        buf.seek(0)
        if use_imageio:
            frames.append(imageio.imread(buf))
        else:
            frames.append(PILImage.open(buf).copy())
        plt.close(fig)

    if use_imageio:
        imageio.mimsave(str(anim_gif_path), frames, fps=fps, loop=0)
    else:
        duration_ms = int(1000 / max(fps, 1))
        frames[0].save(
            str(anim_gif_path),
            save_all=True,
            append_images=frames[1:],
            duration=duration_ms,
            loop=0,
            optimize=True,
        )
    print(f"[{das_id}][{rp}] Animation compiled: {anim_gif_path}")
    return str(anim_gif_path)
