"""
provincial_domain.py
====================
Utilities for running a single unified provincial-scale HydroMT-SFINCS 2D flood hazard model
across the entire Provinsi Sumatera Barat DAS (`sumbar_das_cluster.gpkg`) without splitting
by individual DAS cluster.

Shares the exact same physics, DEM sanitization, river-perimeter outflow detection, major
caldera lake drainage, cliff-guarded bilinear downscaling, hydrostatic refinement, and
Perka BNPB No. 02/2012 classification core (`scripts/flood_core.py`) as the per-DAS /
Kabupaten pipeline (`scripts/sfincs_standalone_pipeline.py`), differing only in target
spatial raster resolution (30 m provincial vs. 10 m per-DAS).

Provides:
1. `prepare_unified_sumbar_domain`: Dissolves all (or mainland) DAS cluster polygons into one
   topologically valid provincial domain GeoPackage and compiles ALL exterior river exits
   (curated cluster outlets + DEM-directed transboundary river crossings into Riau/Jambi/Sumut).
2. `estimate_provincial_resources`: Pre-flight hardware, grid-size, and RAM budget advisor.
3. `postprocess_sfincs_hazard_tiled`: Thin wrapper calling `flood_core.postprocess_sfincs_hazard_unified`
   so provincial (30 m) and per-DAS (10 m) models run the exact same algorithm.
4. `read_decimated_raster`: Low-RAM overview reader for Matplotlib visualization of massive
   provincial GeoTIFFs.
"""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import geopandas as gpd
import numpy as np
import rasterio
from rasterio import Affine
from rasterio.enums import Resampling
from rasterio.errors import ResamplingAlgorithmError
from rasterio.vrt import WarpedVRT
from shapely.geometry import Point
import yaml

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env  # noqa: F401
from flood_core import (
    detect_domain_outflows,
    postprocess_sfincs_hazard_unified,
    refine_flood_depth_tile,
    snap_point_to_outer_boundary,
)


def _snap_point_to_outer_boundary(geom, pt: Point) -> Point:
    """Backwards-compatible alias for `flood_core.snap_point_to_outer_boundary`."""
    return snap_point_to_outer_boundary(geom, pt)


def prepare_unified_sumbar_domain(
    das_clusters_gpkg: Union[str, Path] = "data/das_clusters/sumbar_das_cluster.gpkg",
    domain_id: str = "SUMBAR_ALL",
    output_dir: Union[str, Path] = "data/das_clusters/provincial",
    individual_outlets_dir: Union[str, Path] = "data/das_clusters/individual",
    rivers_gpkg: Optional[Union[str, Path]] = "data/rivers.gpkg",
    dem_path: Optional[Union[str, Path]] = None,
    include_mentawai: bool = True,
    dx_m: float = 240.0,
    dedup_outlet_distance_m: float = 500.0,
) -> Dict[str, Any]:
    """
    Dissolves `sumbar_das_cluster.gpkg` into a single unified provincial watershed polygon
    and compiles a complete multi-outlet outflow boundary GeoPackage strictly snapped to the
    outer provincial perimeter — combining curated cluster `*_outlet.gpkg` exits with ALL
    DEM-directed downhill transboundary river crossings (Batang Hari, Batang Jujuhan,
    Kampar, Kuantan/Indragiri, etc.) so eastern provincial rivers never back up behind a
    closed `msk=0` wall.
    """
    from sfincs_standalone_pipeline import find_elevation_dem_path

    src_path = Path(das_clusters_gpkg)
    if not src_path.exists():
        raise FileNotFoundError(f"DAS cluster GeoPackage not found: {src_path}")

    gdf = gpd.read_file(src_path)
    if gdf.empty:
        raise ValueError(f"Source GeoPackage is empty: {src_path}")

    if not include_mentawai:
        id_series = (
            gdf["das_id"].astype(str)
            if "das_id" in gdf.columns
            else gdf["ID_Cluster"].astype(str)
        )
        gdf = gdf[~id_series.str.contains("108", case=False, na=False)].copy()

    n_clusters = len(gdf)
    crs = gdf.crs

    # Dissolve all cluster polygons cleanly and repair any micro-slivers at internal borders
    union_geom = gdf.geometry.union_all() if hasattr(gdf.geometry, "union_all") else gdf.geometry.unary_union
    unified_geom = union_geom.buffer(0)
    if not unified_geom.is_valid:
        unified_geom = unified_geom.buffer(0.01).buffer(-0.01)

    area_km2 = float(unified_geom.area / 1e6)
    minx, miny, maxx, maxy = unified_geom.bounds
    bbox_w_km = float((maxx - minx) / 1000.0)
    bbox_h_km = float((maxy - miny) / 1000.0)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    unified_gpkg = out_dir / f"{domain_id}.gpkg"

    label_desc = (
        "Seluruh DAS Provinsi Sumatera Barat (17 Klaster Terpadu)"
        if include_mentawai
        else "Seluruh DAS Daratan Provinsi Sumatera Barat (13 Klaster Tanpa Mentawai)"
    )
    unified_gdf = gpd.GeoDataFrame(
        [
            {
                "ID_Cluster": domain_id,
                "das_id": domain_id,
                "KabKot_DAS": label_desc,
                "n_clusters": n_clusters,
                "Luas": round(area_km2, 2),
                "geometry": unified_geom,
            }
        ],
        crs=crs,
    )
    unified_gdf.to_file(unified_gpkg, driver="GPKG")

    # Collect curated per-cluster outlets
    included_ids = set()
    for col in ("das_id", "ID_Cluster"):
        if col in gdf.columns:
            for v in gdf[col].dropna():
                s = str(v).strip()
                if s.endswith(".0"):
                    s = s[:-2]
                included_ids.add(s)
                if not s.upper().startswith("DAS"):
                    included_ids.add(f"DAS_{s}")

    outlets_dir = Path(individual_outlets_dir)
    curated_rows: List[Dict[str, Any]] = []
    if outlets_dir.exists():
        for op in sorted(outlets_dir.glob("*_outlet.gpkg")):
            stem_id = op.stem.replace("_outlet", "")
            if included_ids and stem_id not in included_ids:
                continue
            try:
                og = gpd.read_file(op)
                if og.empty:
                    continue
                if crs is not None and og.crs != crs:
                    og = og.to_crs(crs)
                raw_pt = og.geometry.iloc[0]
                if raw_pt is None or raw_pt.is_empty:
                    continue
                if raw_pt.geom_type != "Point":
                    raw_pt = raw_pt.centroid
                snapped_pt = snap_point_to_outer_boundary(unified_geom, raw_pt)
                orig_dist = float(raw_pt.distance(snapped_pt))
                curated_rows.append(
                    {
                        "source_das": stem_id,
                        "outlet_type": "transboundary_inland" if orig_dist > 5000.0 else "coastal_or_perimeter",
                        "river_name": "",
                        "geometry": snapped_pt,
                    }
                )
            except Exception as exc:
                print(f"[WARNING] Skipping outlet {op.name}: {exc}")

    curated_gdf = gpd.GeoDataFrame(curated_rows, crs=crs) if curated_rows else None

    # Load rivers & DEM to detect ALL downhill transboundary river exits on the outer perimeter
    riv_gdf = None
    if rivers_gpkg and Path(rivers_gpkg).exists():
        try:
            riv_gdf = gpd.read_file(rivers_gpkg)
        except Exception as exc:
            print(f"[WARNING] Could not load rivers for provincial outflow detection: {exc}")

    resolved_dem = None
    if dem_path and Path(dem_path).exists():
        resolved_dem = Path(dem_path)
    else:
        try:
            resolved_dem = find_elevation_dem_path()
        except Exception:
            resolved_dem = None

    outlets_gdf = detect_domain_outflows(
        domain_geom=unified_geom,
        domain_crs=crs,
        rivers_gdf=riv_gdf,
        dem_path=resolved_dem,
        existing_outlets_gdf=curated_gdf,
        dx_m=float(dx_m),
        dedup_m=float(dedup_outlet_distance_m),
    )

    outlet_gpkg: Optional[Path] = None
    if not outlets_gdf.empty:
        outlet_gpkg = out_dir / f"{domain_id}_outlet.gpkg"
        outlets_gdf.to_file(outlet_gpkg, driver="GPKG")

    print(f"[OK] Unified provincial domain written : {unified_gpkg}")
    print(
        f"     Clusters merged : {n_clusters} | Active area: {area_km2:,.1f} km² | "
        f"BBox: {bbox_w_km:.1f} km × {bbox_h_km:.1f} km ({crs})"
    )
    if outlet_gpkg is not None:
        n_trans = int((outlets_gdf["outlet_type"] == "transboundary_inland").sum())
        print(
            f"[OK] Provincial multi-outlet file      : {outlet_gpkg} "
            f"({len(outlets_gdf)} exterior exits, incl. {n_trans} transboundary river exits)"
        )

    return {
        "domain_id": domain_id,
        "unified_gpkg": str(unified_gpkg),
        "outlet_gpkg": str(outlet_gpkg) if outlet_gpkg else None,
        "n_clusters": n_clusters,
        "n_outlets": len(outlets_gdf),
        "area_km2": area_km2,
        "bbox_width_km": bbox_w_km,
        "bbox_height_km": bbox_h_km,
        "crs": str(crs),
    }


def parse_config_resolution(config_fn: Union[str, Path]) -> Tuple[float, float, int]:
    """
    Reads flux grid resolution (dx_m), subgrid resolution (subgrid_res_m), and
    nr_subgrid_pixels from a HydroMT-SFINCS YAML build config.
    """
    cfg_path = Path(config_fn)
    if not cfg_path.exists():
        return 80.0, 10.0, 8
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    dx_m = float((cfg.get("setup_grid_from_region") or {}).get("res", 80.0))
    nr_sub = int((cfg.get("setup_subgrid") or {}).get("nr_subgrid_pixels", 8))
    subgrid_res_m = dx_m / max(nr_sub, 1)
    return dx_m, subgrid_res_m, nr_sub


def estimate_provincial_resources(
    domain_info: Dict[str, Any],
    config_fn: Union[str, Path],
) -> Dict[str, Any]:
    """
    Computes and prints a pre-flight computational and memory resource estimate for
    running the unified provincial SFINCS model on the current machine.
    """
    dx_m, sub_m, nr_sub = parse_config_resolution(config_fn)
    w_m = domain_info["bbox_width_km"] * 1000.0
    h_m = domain_info["bbox_height_km"] * 1000.0
    area_m2 = domain_info["area_km2"] * 1e6

    nx = int(math.ceil(w_m / dx_m))
    ny = int(math.ceil(h_m / dx_m))
    total_flux_cells = nx * ny
    active_flux_cells = int(round(area_m2 / (dx_m * dx_m)))

    sub_nx = int(math.ceil(w_m / sub_m))
    sub_ny = int(math.ceil(h_m / sub_m))
    sub_total_px = sub_nx * sub_ny
    raw_sub_gb = (sub_total_px * 4) / 1e9  # single float32 band

    est_sfincs_ram_gb = max(0.3, (active_flux_cells * 450.0) / 1e9)

    total_ram_gb = None
    avail_ram_gb = None
    cpu_cores = os.cpu_count() or 1
    try:
        import psutil
        vm = psutil.virtual_memory()
        total_ram_gb = vm.total / 1e9
        avail_ram_gb = vm.available / 1e9
    except ImportError:
        pass

    print("==============================================================================")
    print("  PRE-FLIGHT RESOURCE & MEMORY AUDIT (PROVINCIAL UNIFIED SFINCS MODEL)")
    print("==============================================================================")
    print(f"  Config File           : {config_fn}")
    print(f"  Flux Mesh Resolution  : {dx_m:.0f} m (grid {nx:,} × {ny:,} = {total_flux_cells:,} cells)")
    print(f"  Active Watershed Cells: ~{active_flux_cells:,} cells ({domain_info['area_km2']:,.1f} km²)")
    print(f"  Subgrid Resolution    : {sub_m:.0f} m (nr_subgrid_pixels={nr_sub} | {sub_nx:,} × {sub_ny:,} = {sub_total_px:,} px)")
    print(f"  Single 32-bit Raster  : {raw_sub_gb:.2f} GB uncompressed (streamed in tiles to keep RAM < 1.5 GB)")
    print(f"  Est. SFINCS Solver RAM: ~{est_sfincs_ram_gb:.2f} GB")
    if total_ram_gb is not None:
        print(f"  Detected Machine      : {cpu_cores} CPU cores | {total_ram_gb:.1f} GB RAM ({avail_ram_gb:.1f} GB available)")
        if est_sfincs_ram_gb > avail_ram_gb * 0.85:
            print(
                f"  ⚠️  WARNING: Estimated solver RAM (~{est_sfincs_ram_gb:.1f} GB) is close to or exceeds "
                f"available RAM ({avail_ram_gb:.1f} GB)!"
            )
            print(
                "      Close other heavy applications (e.g., QGIS/browser tabs) or choose the "
                "'provincial_240m_30m' preset (or INCLUDE_MENTAWAI = False)."
            )
        else:
            print("  ✅  Hardware pre-flight OK for this resolution preset.")
    print("==============================================================================")

    return {
        "dx_m": dx_m,
        "subgrid_res_m": sub_m,
        "nr_subgrid_pixels": nr_sub,
        "flux_nx": nx,
        "flux_ny": ny,
        "active_flux_cells": active_flux_cells,
        "subgrid_nx": sub_nx,
        "subgrid_ny": sub_ny,
        "raw_subgrid_gb": raw_sub_gb,
        "est_sfincs_ram_gb": est_sfincs_ram_gb,
        "total_ram_gb": total_ram_gb,
        "avail_ram_gb": avail_ram_gb,
        "cpu_cores": cpu_cores,
    }


def _refine_tile_array(
    raw_depth: np.ndarray,
    dem: np.ndarray,
    px_w: float,
    px_h: float,
    transform,
    raster_crs,
    **kwargs,
) -> np.ndarray:
    """Backwards-compatible alias delegating to `flood_core.refine_flood_depth_tile`."""
    refined, _ = refine_flood_depth_tile(
        raw_depth=raw_depth,
        dem=dem,
        px_w=px_w,
        px_h=px_h,
        transform=transform,
        raster_crs=raster_crs,
        **kwargs,
    )
    return refined


def postprocess_sfincs_hazard_tiled(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    output_maps_dir: str = "outputs",
    das_clusters_gpkg: str = "data/das_clusters/provincial/SUMBAR_ALL.gpkg",
    lake_gpkg: str = "data/lake.gpkg",
    hmin: float = 0.15,
    reproj_method: str = "bilinear",
    max_wse_jump_m: float = 1.0,
    island_mmu_ha: float = 1.56,           # 1:250,000 Provinsi digital raster MMU: 0.5mm x 0.5mm = 1.56 ha (SNI 6502.4:2010; Peraturan BIG No. 18/2021; Perka BNPB No. 02/2012)
    hole_mmu_ha: float = 1.56,             # Symmetric 1.56 ha enclosed hydrostatic void limit @ 1:250,000
    min_hole_ha: float = 0.09,             # Native 30m x 30m (0.09 ha = 1 FABDEM pixel) floor
    mmu_scale: str = "1:250000",           # Official Provincial disaster hazard scale (Perka BNPB No. 02/2012)
    bridge_radius: int = 3,
    smooth_sigma: float = 1.0,
    h_connect: float = 0.15,
    freeboard_m: float = 0.0,
    max_ext_dist_m: float = 80.0,
    max_ext_slope_deg: float = 5.0,
    max_slope_deg: Optional[float] = 8.0,
    steep_cliff_deg: Optional[float] = 15.0,
    hillslope_mmu_ha: float = 1.56,        # Aligned with 1:250,000 SNI 6502.4:2010 digital MMU (1.56 ha) on slopes >= 5 deg
    hillslope_slope_deg: float = 5.0,
    classification_method: str = "depth",
    low_thresh: float = 0.76,
    high_thresh: float = 1.50,
    rivers_gpkg: Optional[str] = "data/rivers.gpkg",
    tile_size: int = 2048,
) -> Dict[str, str]:
    """
    Memory-safe tiled provincial post-processing delegating directly to the unified engine
    `flood_core.postprocess_sfincs_hazard_unified` — sharing identical hydrodynamics and
    downscaling with per-DAS `postprocess_sfincs_hazard()`, while applying the official
    Indonesian 1:250,000 Provincial MMU profile (SNI 6502.4:2010 / Perka BNPB No. 02/2012:
    1.56 ha digital raster floor).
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
        classification_method=classification_method,
        low_thresh=low_thresh,
        high_thresh=high_thresh,
        rivers_gpkg=rivers_gpkg,
        tile_size=tile_size,
    )


_WARP_ONLY_RESAMPLING = frozenset(
    getattr(Resampling, name)
    for name in ("max", "min", "med", "q1", "q3", "sum")
    if hasattr(Resampling, name)
)


def read_decimated_raster(
    raster_path: Union[str, Path],
    max_dim: int = 1600,
    resampling: Resampling = Resampling.nearest,
) -> Tuple[np.ndarray, str]:
    """
    Reads a downsampled overview of a large provincial GeoTIFF so Matplotlib visualization
    stays under ~30 MB RAM instead of loading hundreds of millions of pixels.

    Note on GDAL/rasterio resampling:
      Warp-only aggregators such as `Resampling.max`, `min`, `med`, `q1`, `q3`, and `sum`
      raise `ResamplingAlgorithmError` in `DatasetReader.read(out_shape=...)`. When one of
      these aggregators is requested (for example `Resampling.max` to keep narrow river
      floodplains visible in a province-wide overview), this reader streams through a
      `rasterio.vrt.WarpedVRT` at the target overview dimensions so thin flooded channels
      are preserved without loading the full raster into memory.
    """
    with rasterio.open(raster_path) as src:
        scale = min(1.0, float(max_dim) / max(src.height, src.width, 1))
        out_h = max(1, int(round(src.height * scale)))
        out_w = max(1, int(round(src.width * scale)))
        origin_mode = "lower" if src.transform.e > 0 else "upper"

        if out_h == src.height and out_w == src.width:
            arr = src.read(1)
        elif resampling in _WARP_ONLY_RESAMPLING:
            dst_transform = src.transform @ Affine.scale(
                src.width / float(out_w), src.height / float(out_h)
            )
            with WarpedVRT(
                src,
                transform=dst_transform,
                width=out_w,
                height=out_h,
                resampling=resampling,
            ) as vrt:
                arr = vrt.read(1)
        else:
            try:
                arr = src.read(1, out_shape=(out_h, out_w), resampling=resampling)
            except ResamplingAlgorithmError:
                dst_transform = src.transform @ Affine.scale(
                    src.width / float(out_w), src.height / float(out_h)
                )
                with WarpedVRT(
                    src,
                    transform=dst_transform,
                    width=out_w,
                    height=out_h,
                    resampling=resampling,
                ) as vrt:
                    arr = vrt.read(1)
    return arr, origin_mode
