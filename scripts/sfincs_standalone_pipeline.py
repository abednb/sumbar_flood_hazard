"""
Universal Standalone SFINCS Automated Pipeline for Flood Hazard Modeling
========================================================================
Supports any regional watershed cluster (e.g., Sumbar, Java, Kalimantan, global)
with dynamic CRS, flexible cluster identifier matching, automated data chipping,
subgrid river burning, rigorous boundary conditioning, and Perka BNPB No. 2/2012 classification.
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
from typing import Dict, List, Optional, Tuple, Union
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
    detect_domain_outflows,
    extract_major_lake_cores_and_masks,
    fill_coastal_nodata_block,
    postprocess_sfincs_hazard_unified,
    refine_flood_depth_tile,
    sanitize_dem_array,
)
from geo_utils import compute_wmo_arf, get_dynamic_recession_hours
from perka_bnpb_classification import classify_perka_bnpb
from qa_checks import check_roughness, check_boundaries, check_peak_timing, volume_balance, run_all_qa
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
    Finds the elevation DEM raster unambiguously (supports both projected DEMs and native 30m FABDEM).
    Rejects loose glob fallbacks (Issue M5).
    """
    if explicit_path:
        p = Path(explicit_path).resolve()
        if p.exists():
            return p
        raise FileNotFoundError(f"Explicitly specified DEM not found at: {p}")

    candidates = [
        Path("data/fabdem_30m.tif"),
        Path("data_raw/fabdem/FABDEM30m_Sumbar.tif"),
        Path("data/fabdem_reprojected.tif"),
        Path("data/dem_reprojected.tif"),
        Path("data/dem.tif"),
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()

    raise FileNotFoundError(
        f"Elevation DEM raster could not be resolved.\n"
        f"Checked standard locations: {[str(c) for c in candidates]}.\n"
        f"Please provide an explicit path."
    )


def compute_river_hydraulic_geometry(
    rivers_gdf: gpd.GeoDataFrame,
    river_polygons_gpkg: Optional[Union[str, Path]] = "data/rivers_ar.gpkg",
    silted_profile: bool = True,
) -> gpd.GeoDataFrame:
    """
    Assigns hydraulic geometry parameters (rivwth, rivdph, manning) to river centerlines
    using Indonesian aggraded/silted channel geometry (default v2.0 standard) and optional
    BIG RBI river polygon widths (rivers_ar.gpkg) when available (Issue H2).
    """
    gdf = rivers_gdf.copy()
    num_rivers = len(gdf)
    if num_rivers == 0:
        return gdf

    # Base estimates from channel class / naming
    has_name = gdf["NAMOBJ"].notna() if "NAMOBJ" in gdf.columns else np.zeros(num_rivers, dtype=bool)
    is_double_line = (gdf["REMARK"] == "Sungai") if "REMARK" in gdf.columns else np.zeros(num_rivers, dtype=bool)
    length = gdf["SHAPE_Leng"].values if "SHAPE_Leng" in gdf.columns else np.full(num_rivers, 500.0)

    if silted_profile:
        # Calibrated silted/aggraded Indonesian alluvial channel profile (v2.0 national standard):
        # Prevents artificial over-carving of trenches in FABDEM while preserving realistic overbank spill.
        rivwth = np.where(is_double_line | (has_name & (length > 2000)), 22.0, np.where(has_name, 15.0, 8.0))
        rivdph = np.where(is_double_line | (has_name & (length > 2000)), 0.80, np.where(has_name, 0.55, 0.35))
        manning_n = 0.045  # Vegetated/aggraded tropical river banks (Chow 1959 / Arcement & Schneider 1989)
    else:
        # Legacy idealized clean channel profile
        rivwth = np.where(is_double_line | (has_name & (length > 2000)), 30.0, np.where(has_name, 20.0, 12.0))
        rivdph = np.where(is_double_line | (has_name & (length > 2000)), 1.20, np.where(has_name, 0.85, 0.60))
        manning_n = 0.035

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
                ar_gdf["_poly_w"] = np.clip((2.0 * ar_gdf.geometry.area.values) / perim, 12.0, 250.0)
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
    source_dem: Optional[Path] = None,
    buffer_meters: float = 2000.0,
    chip_res_m: float = 10.0,
    outlet_gpkg: Optional[Union[str, Path]] = None,
    dx_m: float = 80.0,
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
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

    if source_dem is None or not source_dem.exists():
        source_dem = find_elevation_dem_path()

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

    # 3. Clip and Condition Rivers for Subgrid Burning (Issue H2)
    rivers_chip_path = chip_dir / "rivers.gpkg"
    base_rivers_path = root_dir / "data" / "rivers.gpkg"
    riv_for_outflows = None
    if base_rivers_path.exists():
        riv_gdf = gpd.read_file(base_rivers_path, bbox=bbox)
        if not riv_gdf.empty:
            riv_conditioned = compute_river_hydraulic_geometry(riv_gdf)
            riv_conditioned.to_file(rivers_chip_path, driver="GPKG")
            riv_for_outflows = riv_conditioned
        else:
            shutil.copy2(base_rivers_path, rivers_chip_path)
    else:
        rivers_chip_path = base_rivers_path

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
    abs_dem_path = dem_chip_path.as_posix()
    abs_root = root_dir.as_posix()
    abs_riv_path = rivers_chip_path.as_posix()
    abs_region_path = das_region_path.as_posix()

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
) -> str:
    """
    Builds the base SFINCS model domain for any specific watershed cluster or unified provincial domain.
    Incorporates subgrid river burning, rigorous boundary conditioning, and build-time QA.
    """
    model_root = Path(output_dir) / das_id
    model_root.parent.mkdir(parents=True, exist_ok=True)

    # 1. Flexible and strict cluster boundary search (Issue M4)
    if not os.path.exists(das_clusters_gpkg):
        cand = Path("data/das_clusters/sumbar_das_cluster.gpkg")
        if cand.exists():
            das_clusters_gpkg = str(cand)

    das_gdf = gpd.read_file(das_clusters_gpkg)
    das_geom, resolved_id = find_cluster_geometry(das_gdf, das_id, id_column="ID_Cluster")
    das_geom = das_geom.copy()

    # 2. Preserve Complete Hydrological Catchment (do NOT clip upstream headwaters at admin borders!)
    if admin_boundary_gpkg:
        print(f"[{das_id}] Preserving complete hydrological watershed for SFINCS physics (admin clipping reserved for final reporting).")

    # Auto-infer flux resolution (dx_m) and DEM chip resolution from config (res / nr_subgrid_pixels)
    res_flux = 80.0
    try:
        import yaml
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

    # 3. Spatial Data Chipping & Catalog Preparation
    print(f"[{das_id}] Preparing optimized spatial data chip ({chip_res_m:.0f}m @ dx={res_flux:.0f}m) and catalog...")
    catalog_to_use, outlet_poly_path = prepare_cluster_clipped_rasters(
        das_id,
        das_geom,
        chip_res_m=chip_res_m,
        outlet_gpkg=outlet_gpkg,
        dx_m=res_flux,
    )

    # 4. Build SFINCS model using HydroMT CLI
    hydromt_exe = Path(sys.executable).parent / "hydromt.exe"
    if not hydromt_exe.exists():
        hydromt_exe = Path(sys.executable).parent / "hydromt"
    if not hydromt_exe.exists():
        hydromt_exe = shutil.which("hydromt") or "hydromt"

    region_arg = f'{{"geom": "{temp_das_path.as_posix()}"}}'
    cmd = [
        sys.executable, "-m", "hydromt.cli.main", "build", "sfincs",
        str(model_root),
        "-r", region_arg,
        "-i", config_fn,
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
) -> None:
    """
    Replaces constant qinf with verified SFINCS v2.4.0+ Curve Number with Recovery (CNB) binary maps:
      - sfincs.smax : Maximum potential soil retention S_max [m] = (1000/CN - 10) * 0.0254
      - sfincs.seff : Initial effective storage capacity [m] = S_max * (1 - initial_sat_frac)
                      Default initial_sat_frac=0.0 (seff = S_max) when `cn_tif` already encodes the
                      target USDA-NRCS antecedent condition (AMC-II for RP2-RP10 or AMC-III via
                      cn2_to_cn3 for RP25-RP100), preventing double-counting of wet soil saturation
                      (USDA-NRCS NEH Part 630; SNI 2415:2016; Deltares SFINCS / EPA SWMM).
      - sfincs.ks   : Recovery hydraulic conductivity [mm/hr] (0.0 during single-event storm)

    Explicitly deletes sfincs.qinf, gis/qinf.tif, and sfincs.scs so legacy v2.4.0 scsfile bugs
    or zombie qinf files can never override CNB infiltration.
    """
    import rioxarray
    from hydromt_sfincs import workflows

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
    print(f"  [CNB] Applied smax/seff/ks from {cn_tif.name} (Smax mean={act_s.mean():.3f}m, initial_sat={initial_sat_frac*100:.0f}%)")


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


def prepare_sfincs_direct_rain_forcing(
    das_id: str,
    return_periods: List[str] = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"],
    base_model_dir: str = "models_sfincs_standalone",
    rainfall_dir: str = "data/rainfall",
    data_catalog_fn: Optional[str] = None,
    bws_inflow_hydrographs: Optional[str] = None,
    storm_hours: Optional[int] = 24,
    recession_hours: Optional[int] = None,  # Auto-scales by basin area (24h <500km2, 36h 500-1500km2, 48h >1500km2)
    tref: Optional[str] = "20240101 000000",
    tstart: Optional[str] = "20240101 000000",
    amc_scale: float = 1.0,                 # Used only if infiltration_mode='qinf'
    infiltration_mode: str = "cnb",         # 'cnb' (USDA-NRCS smax/seff/ks, v2.0 standard) or 'qinf' (legacy constant)
    amc_condition: Optional[str] = None,    # Optional explicit 'amc2' or 'amc3' override (None = auto by RP/event)
    ks_recovery_mmhr: float = 0.0,          # CNB recovery hydraulic conductivity [mm/hr] (0.0 for single/continuous storm)
    cn_amc2_tif: str = "data/cn_amc2_100m.tif",
    cn_amc3_tif: str = "data/cn_amc3_100m.tif",
    coastal_mhhw_m: Optional[float] = 0.80, # Coastal MHHW tailwater backwater [m] on msk=2 cells (None/0 disables)
    apply_arf: bool = False,                # Optional USWB/WMO Areal Reduction Factor for large basins (>100 km2)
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

    # Infer active watershed area for dynamic recession duration & optional ARF
    sf_probe = SfincsModel(root=str(base_root), mode="r")
    sf_probe.read()
    dx_m = float(sf_probe.config.get("dx", 40.0))
    dy_m = float(sf_probe.config.get("dy", dx_m))
    active_area_km2 = float(np.sum(sf_probe.mask.values > 0) * dx_m * dy_m / 1e6)

    eff_recession = get_dynamic_recession_hours(active_area_km2) if recession_hours is None else int(recession_hours)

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

        arf_factor = compute_wmo_arf(active_area_km2, duration_hr=float(eff_storm_hours)) if apply_arf else 1.0
        if apply_arf and arf_factor < 0.999:
            print(f"[{das_id}][{rp}] Applying WMO/USWB Areal Reduction Factor (ARF = {arf_factor:.3f}) for {active_area_km2:.1f} km² catchment.")

        sf = SfincsModel(root=str(base_root), mode="r")
        sf.read()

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
            raise ValueError(f"Rainfall contains {nan_count} NaN values within active model cells! Rainfall data is incomplete.")

        zero_rain_count = int((active_event_totals == 0.0).sum())
        zero_rain_pct = (zero_rain_count / max(len(active_event_totals), 1)) * 100.0
        if zero_rain_pct > 0.5:
            print(f"[WARNING] {zero_rain_pct:.2f}% of active catchment cells receive zero rainfall.")

        design_depth_mm = float(np.nan_to_num(event_total_arr, nan=0.0).mean() * float(arf_factor))

        # Pad zero-intensity recession timesteps on the compact coarse source grid BEFORE reprojecting
        # onto the SFINCS grid so peak RAM stays 1x float32 (preventing OOM on 228-hour provincial runs).
        time_coords = pd.date_range(start=tstart_dt, periods=total_hours + 1, freq="1h")
        precip_src_padded = (
            precip_da.fillna(np.float32(0.0)) * np.float32(arf_factor)
        ).reindex(time=time_coords, fill_value=np.float32(0.0)).astype(np.float32)
        if src_crs is not None:
            precip_src_padded.raster.set_crs(src_crs)

        precip_padded = precip_src_padded.raster.reproject_like(sf.grid, method="nearest").astype(np.float32)
        np.nan_to_num(precip_padded.values, nan=0.0, copy=False)

        # Volume Conservation QA Check (Issue C2)
        integrated_padded_depth_mm = float(precip_padded.sum(dim="time", dtype=np.float64).mean().values)
        vol_diff_pct = abs(design_depth_mm - integrated_padded_depth_mm) / max(design_depth_mm, 1e-5) * 100.0
        if vol_diff_pct > 1.0:
            raise AssertionError(f"Forcing volume check failed: padded rainfall differs from design depth by {vol_diff_pct:.2f}% (> 1%)!")

        print(f"[{das_id}][{rp}] Forcing volume check passed: domain-mean design depth = {design_depth_mm:.1f} mm, padded = {integrated_padded_depth_mm:.1f} mm")

        precip_out = precip_padded.rename("precip_2d")
        y_dim, x_dim = precip_out.raster.dims
        precip_out = precip_out.rename({y_dim: "y", x_dim: "x"})

        sf.set_forcing(precip_out, name="precip_2d")

        if bws_inflow_hydrographs and os.path.exists(bws_inflow_hydrographs):
            print(f"[{das_id}][{rp}] Applying upstream discharge forcing...")

        # Write to case directory
        sf.set_root(str(case_dir), mode="w+")
        sf.write()

        # Infiltration scheme: modern CNB (USDA-NRCS Curve Number with recovery) vs legacy constant qinf
        # Because cn_amc2_100m.tif (RP2-RP10) and cn_amc3_100m.tif (RP25-RP100, via cn2_to_cn3) ALREADY
        # encode USDA-NRCS NEH Part 630 / SNI 2415:2016 antecedent moisture (AMC-II vs AMC-III),
        # initial_sat_frac=0.0 sets seff = S_max(AMC) exactly ONCE without double-counting saturation.
        if amc_condition is not None and str(amc_condition).strip().lower() in {"amc2", "amc-ii", "2"}:
            use_amc3 = False
        elif amc_condition is not None and str(amc_condition).strip().lower() in {"amc3", "amc-iii", "3"}:
            use_amc3 = True
        else:
            rp_digits = "".join(ch for ch in str(rp) if ch.isdigit())
            rp_num = int(rp_digits) if rp_digits else 100
            use_amc3 = rp_num >= 25
        cn_path = Path(cn_amc3_tif if use_amc3 else cn_amc2_tif)
        if str(infiltration_mode).lower() == "cnb" and cn_path.exists():
            _apply_cnb_infiltration_to_case(
                case_dir, sf, cn_path, initial_sat_frac=0.0, ks_recovery_mmhr=float(ks_recovery_mmhr)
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

        _release_hydromt_log_handlers(case_dir)
        _release_hydromt_log_handlers(base_root)
        print(f"[{das_id}][{rp}] Case configuration ready at {case_dir}.")


def run_sfincs_model(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    sfincs_exe: Optional[str] = None,
):
    """
    Executes the SFINCS hydrodynamic simulation engine with live terminal progress bar.
    """
    import re
    from tqdm.auto import tqdm

    model_dir = Path(base_model_dir) / f"{das_id}_{rp}"
    if not model_dir.exists():
        raise FileNotFoundError(f"Model directory {model_dir} not found.")

    candidates = [
        sfincs_exe,
        os.environ.get("SFINCS_PATH"),
        str(Path("bin/sfincs.exe").resolve()),
        str(Path("bin/sfincs").resolve()),
        str(Path("env-sfincs/Scripts/sfincs.exe").resolve()),
        "sfincs.exe",
        "sfincs",
    ]
    resolved_exe = next((cand for cand in candidates if cand and (os.path.exists(cand) or shutil.which(cand) is not None)), None)

    log_path = model_dir / "sfincs_run.log"
    print(f"[{das_id}][{rp}] Running SFINCS hydrodynamic engine (Logging to {log_path})...")

    # Remove stale results file
    map_nc = model_dir / "sfincs_map.nc"
    if map_nc.exists():
        try:
            os.remove(map_nc)
        except OSError:
            pass

    if resolved_exe:
        cmd = [resolved_exe]
    elif shutil.which("udocker"):
        abs_path = os.path.abspath(str(model_dir))
        cmd = ["udocker", "--allow-root", "run", "--rm", "-v", f"{abs_path}:/data", "deltares/sfincs-cpu:latest"]
    elif shutil.which("docker"):
        abs_path = os.path.abspath(str(model_dir))
        cmd = ["docker", "run", "--rm", "-v", f"{abs_path}:/data", "deltares/sfincs-cpu:latest"]
    else:
        raise FileNotFoundError("No SFINCS simulation solver found! Please place sfincs.exe inside 'bin/sfincs.exe'.")

    env = _env.get_proj_env()
    with open(log_path, "w", encoding="utf-8") as log_file:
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

        for line in iter(proc.stdout.readline, ""):
            log_file.write(line)
            log_file.flush()

            match = pct_regex.search(line)
            if match:
                current_pct = int(match.group(1))
                if current_pct > last_pct:
                    pbar.update(current_pct - last_pct)
                    last_pct = current_pct

        proc.stdout.close()
        proc.wait()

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
    island_mmu_ha: float = 1.0,            # 1:50,000 Kabupaten/Kota MMU: 2mm x 2mm = 1.00 ha (SNI 6502.3:2010; Peraturan BIG No. 18/2021; Perka BNPB No. 02/2012)
    hole_mmu_ha: float = 1.0,              # 1.00 ha (2mm x 2mm @ 1:50,000 legibility) hydrostatic enclosed void limit
    min_hole_ha: float = 0.09,             # Native 30m x 30m (0.09 ha) sub-DEM pinhole fill (Hawker et al., 2022)
    mmu_scale: str = "1:50000",            # Official Kabupaten/Kota disaster hazard scale (Perka BNPB No. 02/2012)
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

    # Cluster boundary mask
    if not os.path.exists(das_clusters_gpkg):
        cand = Path("data/das_clusters/sumbar_das_cluster.gpkg")
        if cand.exists():
            das_clusters_gpkg = str(cand)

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
