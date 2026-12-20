"""
flood_core.py
=============
Single Source of Truth for unified HydroMT-SFINCS 2D flood hazard physics and
post-processing across BOTH:
  - Per-DAS / Kabupaten high-resolution modeling (80 m flux / 10 m subgrid & output)
  - Unified Provincial modeling (240 m or 120 m flux / 30 m subgrid & output)

Guarantees algorithmic parity so provincial (30 m) and per-DAS (10 m) models apply the
exact same DEM sanitization, boundary drainage, terrain-aware downscaling, hydrostatic
refinement, minimum flood hazard depth (0.15 m), and 3-tier flood hazard classification,
differing only in their target spatial raster resolution.

Key scientific safeguards implemented:
1. DEM NoData sanitization (`sanitize_dem_array`, `fill_coastal_nodata_block`):
   Eliminates `-9999.0`, bilinearly smeared negative pits (`<= -500 m`), and FABDEM
   `3.4e38` NoData leakage on steep coastal tiles (e.g., Pesisir Selatan).
2. DEM-directed river perimeter outflows & major caldera lake drainage
   (`detect_domain_outflows`, `extract_major_lake_cores_and_masks`):
   Opens all downhill transboundary river exits (`msk=3`) with scale-aware buffers
   (`>= max(300 m, 1.5 * dx)`), rejects uphill inflows, and provides free-draining
   shoreline outflow rings strictly inside major permanent lakes (`>= 5 km²`, e.g.,
   Danau Maninjau, Danau Singkarak) so closed calderas cannot accumulate artificial towers.
3. Wet-masked, hydraulic-continuity cliff-guarded bilinear downscaling
   (`prepare_wet_zsmax_grid`, `downscale_zsmax_tile`):
   Masks dry/shallow coarse cells (`zsmax - zb < hmin` or `msk != 1`) to NaN before
   reprojection and guards against cross-cliff bilinear averaging (`|zs_bil - zs_nn| > max_wse_jump_m`),
   preserving smooth water surfaces on floodplains while blocking phantom cliff depths.
4. Resolution-consistent hydrostatic refinement & flood hazard classification
   (`refine_flood_depth_tile`, `postprocess_sfincs_hazard_unified`):
   Converts all morphological filters, slope pruning, MMU sieves, and edge recovery to
   consistent physical metric units (meters / hectares) with memory-safe tiled halo
   streaming (< 1.5 GB peak RAM for both 10 m DAS and 30 m provincial domains).
"""

from __future__ import annotations

import gc
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import rasterio.features
import rasterio.warp
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.windows import Window
from scipy import ndimage
import shapely
from shapely.geometry import Point

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env  # noqa: F401
from perka_bnpb_classification import (
    PERKA_COLORMAP_RGBA,
    PERKA_COLOR_HEX,
    classify_depth_array,
    write_fhi_continuous_qml,
    write_perka_hazard_qml,
)
from qa_checks import run_all_qa
from validate_against_survey import validate_flood_map


# ==============================================================================
# OFFICIAL INDONESIAN CARTOGRAPHIC MMU PROFILES
# ==============================================================================
# Grounded in:
#   - Peraturan Kepala BNPB No. 02 Tahun 2012 (Kabupaten/Kota 1:50,000; Provinsi 1:250,000)
#   - SNI 6502.3:2010 (Spesifikasi Penyajian Peta RBI Skala 1:50.000)
#   - SNI 6502.4:2010 (Spesifikasi Penyajian Peta RBI Skala 1:250.000)
#   - Peraturan BIG No. 18 Tahun 2021 (Tata Cara Penyelenggaraan Informasi Geospasial)
#   - Hawker et al. (2022) (native 30 m x 30 m = 0.09 ha FABDEM pixel resolution floor)
MMU_PROFILES: Dict[str, Dict[str, Any]] = {
    "1:50000": {
        "island_mmu_ha": 1.00,      # 2 mm x 2 mm @ 1:50,000 = 100 m x 100 m
        "hole_mmu_ha": 1.00,        # Symmetric 1.00 ha hydrostatic enclosed void limit
        "hillslope_mmu_ha": 1.00,   # Isolated non-river hillslope (>= 5 deg) speckle limit
        "min_hole_ha": 0.09,        # 30 m x 30 m = 1 native FABDEM pixel sub-sensor pinhole floor
        "standard": (
            "Kabupaten/Kota 1:50,000 MMU; "
            "SNI 6502.3:2010 & Peraturan BIG No. 18/2021 (2x2mm = 1.00 ha MMU)"
        ),
    },
    "1:250000": {
        "island_mmu_ha": 1.56,      # 0.5 mm x 0.5 mm @ 1:250,000 = 125 m x 125 m (digital raster fine MMU)
        "hole_mmu_ha": 1.56,        # Symmetric 1.56 ha hydrostatic enclosed void limit
        "hillslope_mmu_ha": 1.56,   # Isolated non-river hillslope (>= 5 deg) speckle limit
        "min_hole_ha": 0.09,        # 30 m x 30 m = 1 native FABDEM pixel floor
        "standard": (
            "Provinsi 1:250,000 MMU; "
            "SNI 6502.4:2010 & Peraturan BIG No. 18/2021 (0.5x0.5mm = 1.56 ha digital raster MMU)"
        ),
    },
}


# ==============================================================================
# 1. DEM NODATA SANITIZATION & LOCAL COASTAL FILL
# ==============================================================================

def sanitize_dem_array(
    dem: np.ndarray,
    nodata: Optional[float] = None,
    min_valid_elev_m: float = -500.0,
    max_valid_elev_m: float = 1.0e6,
) -> np.ndarray:
    """
    Converts all DEM NoData sentinels and physically impossible elevation artifacts
    (e.g., `-9999.0`, bilinearly smeared negative pits `<= -500 m`, FABDEM `3.4e38`,
    or non-finite values) strictly to `np.nan`.
    """
    arr = np.asarray(dem, dtype=np.float32).copy()
    invalid = (~np.isfinite(arr)) | (arr <= float(min_valid_elev_m)) | (arr >= float(max_valid_elev_m))
    if nodata is not None and np.isfinite(nodata):
        # Use relative/absolute tolerance for float32 nodata sentinels like 3.4e38 or -9999.0
        tol = max(1e-3, abs(float(nodata)) * 1e-5)
        invalid |= np.abs(arr - float(nodata)) <= tol
    arr[invalid] = np.nan
    return arr


def fill_coastal_nodata_block(
    blk: np.ndarray,
    src_nodata: Optional[float] = None,
    coastal_elev_thresh_m: float = 5.0,
    nodata_fill: float = -9999.0,
) -> np.ndarray:
    """
    Replaces invalid/NoData pixels in a DEM chip block using LOCAL nearest-valid
    neighbor elevation rather than a crude tile-wide percentile heuristic:
      - If a NoData pixel borders coastal/sea-level terrain (`nearest_valid < 5.0 m`),
        it is filled with `0.0 m` so SFINCS coastal waterlevel cells (`msk=2`) form cleanly.
      - If a NoData pixel sits inside elevated mountain terrain (`nearest_valid >= 5.0 m`),
        it is preserved as `nodata_fill` (`-9999.0`) so inland gaps are never sunk to sea level.
      - If the entire block is NoData (open ocean tile), it is filled with `0.0 m`.
    """
    out = np.asarray(blk, dtype=np.float32).copy()
    inv = (~np.isfinite(out)) | (out >= 1.0e6) | (out <= -500.0)
    if src_nodata is not None and np.isfinite(src_nodata):
        tol = max(1e-3, abs(float(src_nodata)) * 1e-5)
        inv |= np.abs(out - float(src_nodata)) <= tol

    if not np.any(inv):
        return out

    valid = ~inv
    if not np.any(valid):
        # Entire block is open ocean / outside DEM footprint
        out[inv] = 0.0
        return out

    # Look up the nearest valid pixel elevation for each invalid pixel
    ind_nn = ndimage.distance_transform_edt(inv, return_distances=False, return_indices=True)
    nearest_elev = out[tuple(ind_nn)]
    is_coastal_nodata = inv & (nearest_elev < float(coastal_elev_thresh_m))
    is_inland_nodata = inv & (~is_coastal_nodata)
    out[is_coastal_nodata] = 0.0
    out[is_inland_nodata] = float(nodata_fill)
    return out


# ==============================================================================
# 1B. SAFE ZERO-EXTRAPOLATION RIVER BURNING & MONOTONIC GORGE BREACHING
# ==============================================================================

def burn_rivers_safe_into_dem(
    dem_chip_path: Union[str, Path],
    rivers_gdf: Optional[gpd.GeoDataFrame],
    out_burned_dem_path: Union[str, Path],
    out_river_manning_path: Union[str, Path],
    max_gorge_breach_m: float = 0.0,
    min_bed_elev_m: float = -5.0,
    breach_step_m: float = 20.0,
    tile_size: int = 2048,
) -> Dict[str, Any]:
    """
    Safely burns conditioned river bathymetry (`rivwth`, `rivdph`) and channel roughness
    (`manning`) directly onto a projected high-resolution DEM chip (`dem_chip.tif`) using
    memory-safe tiled rasterization (`tile_size x tile_size`), completely eliminating the
    `hydromt_sfincs 1.2.2` `burn_river_rect()` linear-extrapolation chasm bug (`-100 m` pits
    on steep Indonesian slopes).

    When `max_gorge_breach_m > 0.0`, also performs capped monotonic downstream breaching
    along river centerlines to cut through narrow 30 m FABDEM bridge/canyon-wall dams
    without ever carving unrealistic tunnels through topographic ridges:
      - Auto-orients each polyline downhill (`z_upstream >= z_downstream`).
      - Computes running minimum elevation `z_mono[i] = min_{j<=i}(z_raw[j])`.
      - Caps breach strictly: `z_breached = max(z_raw - max_gorge_breach_m, z_mono)`.
      - Strictly enforces physical invariants everywhere:
          1. `z_burned <= dem` (never raises terrain).
          2. `dem - z_burned <= rivdph + max_gorge_breach_m` (zero runaway chasms).
          3. `z_burned >= min_bed_elev_m` on all land pixels (`dem >= 0`).
          4. Outside buffered river corridors, `z_burned == dem` identically.

    Writes:
      - `out_burned_dem_path`: Float32 LZW-compressed GeoTIFF (same grid/CRS/nodata as input).
      - `out_river_manning_path`: Float32 LZW-compressed GeoTIFF (`NaN` outside rivers,
        channel Manning's `n` inside buffered rivers) for `setup_subgrid.datasets_rgh`.
    """
    import shutil

    dem_p = Path(dem_chip_path)
    out_dem_p = Path(out_burned_dem_path)
    out_man_p = Path(out_river_manning_path)
    out_dem_p.parent.mkdir(parents=True, exist_ok=True)
    out_man_p.parent.mkdir(parents=True, exist_ok=True)

    with rasterio.open(dem_p) as src:
        profile = src.profile.copy()
        dem_crs = src.crs
        dem_bounds = src.bounds
        dem_nodata = src.nodata
        height, width = src.height, src.width
        px_w = abs(float(src.transform.a))

        if rivers_gdf is None or rivers_gdf.empty:
            shutil.copy2(dem_p, out_dem_p)
            man_prof = profile.copy()
            man_prof.update(dtype="float32", count=1, nodata=np.nan, compress="lzw", tiled=True, blockxsize=256, blockysize=256)
            with rasterio.open(out_man_p, "w", **man_prof) as dst_m:
                for r0 in range(0, height, tile_size):
                    h_b = min(tile_size, height - r0)
                    for c0 in range(0, width, tile_size):
                        w_b = min(tile_size, width - c0)
                        dst_m.write(np.full((h_b, w_b), np.nan, dtype=np.float32), 1, window=Window(c0, r0, w_b, h_b))
            return {"burned_pixels": 0, "breached_segments": 0, "max_carve_m": 0.0}

        riv = rivers_gdf.copy()
        if dem_crs is not None and riv.crs is not None and str(riv.crs) != str(dem_crs):
            riv = riv.to_crs(dem_crs)

        # Clip to DEM bounds and explode to clean LineStrings
        bbox_poly = shapely.box(*dem_bounds)
        riv = riv[riv.geometry.notna() & (~riv.geometry.is_empty)].copy()
        riv = riv[riv.intersects(bbox_poly)].copy()
        if riv.empty:
            shutil.copy2(dem_p, out_dem_p)
            man_prof = profile.copy()
            man_prof.update(dtype="float32", count=1, nodata=np.nan, compress="lzw", tiled=True, blockxsize=256, blockysize=256)
            with rasterio.open(out_man_p, "w", **man_prof) as dst_m:
                for r0 in range(0, height, tile_size):
                    h_b = min(tile_size, height - r0)
                    for c0 in range(0, width, tile_size):
                        w_b = min(tile_size, width - c0)
                        dst_m.write(np.full((h_b, w_b), np.nan, dtype=np.float32), 1, window=Window(c0, r0, w_b, h_b))
            return {"burned_pixels": 0, "breached_segments": 0, "max_carve_m": 0.0}

        riv = riv.explode(index_parts=False).reset_index(drop=True)
        riv = riv[riv.geometry.geom_type == "LineString"].copy()

        # Ensure required hydraulic attributes exist
        riv_w = pd.to_numeric(riv["rivwth"], errors="coerce").fillna(15.0).values if "rivwth" in riv.columns else np.full(len(riv), 15.0)
        riv_d = pd.to_numeric(riv["rivdph"], errors="coerce").fillna(0.55).values if "rivdph" in riv.columns else np.full(len(riv), 0.55)
        riv_n = pd.to_numeric(riv["manning"], errors="coerce").fillna(0.045).values if "manning" in riv.columns else np.full(len(riv), 0.045)
        riv_w = np.clip(riv_w, px_w, 500.0)
        riv_d = np.clip(riv_d, 0.0, 15.0)
        riv_n = np.clip(riv_n, 0.015, 0.20)

        # Build buffered river polygons sorted ascending by rivdph (deepest trunk wins on overlap)
        order_asc = np.argsort(riv_d)
        riv_polys_d: List[Tuple[Any, float, Tuple[float, float, float, float]]] = []
        riv_polys_n: List[Tuple[Any, float, Tuple[float, float, float, float]]] = []
        for idx in order_asc:
            geom_l = riv.geometry.iloc[idx]
            if geom_l is None or geom_l.is_empty:
                continue
            half_w = max(float(riv_w[idx]) * 0.5, px_w * 0.6)
            poly = geom_l.buffer(half_w, cap_style=2)
            if poly is None or poly.is_empty:
                continue
            bnds = poly.bounds
            riv_polys_d.append((poly, float(riv_d[idx]), bnds))
            riv_polys_n.append((poly, float(riv_n[idx]), bnds))

        # Optional capped monotonic downstream gorge breaching along polylines
        breach_polys: List[Tuple[Any, float, Tuple[float, float, float, float]]] = []
        breach_cap = float(max(0.0, max_gorge_breach_m))
        if breach_cap > 0.0 and len(riv) > 0:
            step = max(float(breach_step_m), px_w)
            sample_xy: List[Tuple[float, float]] = []
            line_slices: List[Tuple[int, int, List[Tuple[float, float]], float, float]] = []
            for idx in range(len(riv)):
                line = riv.geometry.iloc[idx]
                L = float(line.length)
                if L < step * 2.0:
                    continue
                n_pts = max(3, int(math.ceil(L / step)) + 1)
                dists = np.linspace(0.0, L, n_pts)
                pts_coords = [(float(p.x), float(p.y)) for p in (line.interpolate(d) for d in dists)]
                s0 = len(sample_xy)
                sample_xy.extend(pts_coords)
                line_slices.append((s0, len(sample_xy), pts_coords, max(float(riv_w[idx]) * 0.5, px_w * 0.6), float(riv_d[idx])))

            if sample_xy:
                raw_z = np.array([float(v[0]) for v in src.sample(sample_xy)], dtype=np.float32)
                clean_z = sanitize_dem_array(raw_z, nodata=dem_nodata)

                for s0, s1, pts_coords, half_w, d_val in line_slices:
                    zs = clean_z[s0:s1]
                    valid_idx = np.where(np.isfinite(zs))[0]
                    if len(valid_idx) < 3:
                        continue
                    # Fill minor interior NaNs by linear interpolation along the line
                    if len(valid_idx) < len(zs):
                        zs = np.interp(np.arange(len(zs)), valid_idx, zs[valid_idx]).astype(np.float32)
                    # Auto-orient downhill (compare upstream vs downstream end averages)
                    k_end = min(3, max(1, len(zs) // 4))
                    if float(np.mean(zs[-k_end:])) > float(np.mean(zs[:k_end])):
                        zs = zs[::-1]
                        pts_coords = pts_coords[::-1]

                    z_mono = np.minimum.accumulate(zs)
                    z_breached = np.maximum(zs - breach_cap, z_mono)
                    cut = zs - z_breached
                    if float(np.max(cut)) <= 0.05:
                        continue

                    # Emit buffered sub-segments ONLY where breaching actually shaves a DEM bump
                    for i in range(len(zs) - 1):
                        if cut[i] <= 0.05 and cut[i + 1] <= 0.05:
                            continue
                        z_seg_raw = 0.5 * (float(zs[i]) + float(zs[i + 1]))
                        z_seg_target = 0.5 * (float(z_breached[i]) + float(z_breached[i + 1])) - d_val
                        if z_seg_raw >= 0.0:
                            z_seg_target = max(float(min_bed_elev_m), z_seg_target)
                        seg = shapely.LineString([pts_coords[i], pts_coords[i + 1]]).buffer(half_w, cap_style=1)
                        if seg is not None and not seg.is_empty:
                            breach_polys.append((seg, float(z_seg_target), seg.bounds))

                # Sort descending by target bed elevation so lowest valid gorge carve wins
                breach_polys.sort(key=lambda t: t[1], reverse=True)

        # Tiled writing of burned DEM + river Manning raster
        dem_out_prof = profile.copy()
        dem_out_prof.update(dtype="float32", count=1, compress="lzw", tiled=True, blockxsize=256, blockysize=256, BIGTIFF="IF_SAFER")
        man_out_prof = dem_out_prof.copy()
        man_out_prof.update(nodata=np.nan)

        burned_pixels = 0
        max_carve_seen = 0.0

        with rasterio.open(out_dem_p, "w", **dem_out_prof) as dst_d, rasterio.open(out_man_p, "w", **man_out_prof) as dst_m:
            for r0 in range(0, height, tile_size):
                h_b = min(tile_size, height - r0)
                for c0 in range(0, width, tile_size):
                    w_b = min(tile_size, width - c0)
                    win = Window(c0, r0, w_b, h_b)
                    t_tr = src.window_transform(win)
                    t_bnds = rasterio.windows.bounds(win, src.transform)
                    bx0, by0, bx1, by1 = t_bnds

                    raw_blk = src.read(1, window=win).astype(np.float32)
                    clean_blk = sanitize_dem_array(raw_blk, nodata=dem_nodata)
                    valid_mask = np.isfinite(clean_blk)

                    # Filter overlapping river polygons by fast bbox check
                    tile_d_shapes = [
                        (p, d) for p, d, b in riv_polys_d
                        if not (b[2] < bx0 or b[0] > bx1 or b[3] < by0 or b[1] > by1)
                    ]
                    if not tile_d_shapes:
                        dst_d.write(raw_blk, 1, window=win)
                        dst_m.write(np.full((h_b, w_b), np.nan, dtype=np.float32), 1, window=win)
                        continue

                    dph_tile = rasterio.features.rasterize(
                        tile_d_shapes,
                        out_shape=(h_b, w_b),
                        transform=t_tr,
                        fill=0.0,
                        dtype="float32",
                        all_touched=True,
                    )
                    tile_n_shapes = [
                        (p, n) for p, n, b in riv_polys_n
                        if not (b[2] < bx0 or b[0] > bx1 or b[3] < by0 or b[1] > by1)
                    ]
                    man_tile = rasterio.features.rasterize(
                        tile_n_shapes,
                        out_shape=(h_b, w_b),
                        transform=t_tr,
                        fill=np.nan,
                        dtype="float32",
                        all_touched=True,
                    )

                    in_riv = valid_mask & (dph_tile > 0.0)
                    burned_blk = clean_blk.copy()
                    if np.any(in_riv):
                        base_burn = clean_blk - dph_tile
                        # Enforce inland sea-floor safety clamp on land pixels (dem >= 0)
                        base_burn = np.where(clean_blk >= 0.0, np.maximum(float(min_bed_elev_m), base_burn), base_burn)
                        burned_blk = np.where(in_riv, np.minimum(clean_blk, base_burn), burned_blk)

                        # Apply capped monotonic gorge breaching where active
                        if breach_polys:
                            tile_br_shapes = [
                                (p, zt) for p, zt, b in breach_polys
                                if not (b[2] < bx0 or b[0] > bx1 or b[3] < by0 or b[1] > by1)
                            ]
                            if tile_br_shapes:
                                br_z = rasterio.features.rasterize(
                                    tile_br_shapes,
                                    out_shape=(h_b, w_b),
                                    transform=t_tr,
                                    fill=np.nan,
                                    dtype="float32",
                                    all_touched=True,
                                )
                                has_br = in_riv & np.isfinite(br_z)
                                if np.any(has_br):
                                    min_allowed = np.where(
                                        clean_blk >= 0.0,
                                        np.maximum(float(min_bed_elev_m), clean_blk - dph_tile - breach_cap),
                                        clean_blk - dph_tile - breach_cap,
                                    )
                                    clamped_br = np.clip(np.minimum(burned_blk, br_z), min_allowed, clean_blk)
                                    burned_blk = np.where(has_br, clamped_br, burned_blk)

                        carve_diff = np.where(in_riv, clean_blk - burned_blk, 0.0)
                        burned_pixels += int(np.sum(carve_diff > 1e-4))
                        tile_max_carve = float(np.max(carve_diff))
                        if tile_max_carve > max_carve_seen:
                            max_carve_seen = tile_max_carve

                    # Restore exact original NoData sentinel outside valid cells
                    out_blk = np.where(valid_mask, burned_blk, raw_blk).astype(np.float32)
                    man_out = np.where(valid_mask, man_tile, np.nan).astype(np.float32)
                    dst_d.write(out_blk, 1, window=win)
                    dst_m.write(man_out, 1, window=win)

    return {
        "burned_pixels": int(burned_pixels),
        "breached_segments": int(len(breach_polys)),
        "max_carve_m": round(float(max_carve_seen), 3),
        "max_gorge_breach_m": float(breach_cap),
        "min_bed_elev_m": float(min_bed_elev_m),
    }


# ==============================================================================
# 2. DEM-DIRECTED RIVER OUTFLOWS & MAJOR LAKE DRAINAGE
# ==============================================================================

def snap_point_to_outer_boundary(geom, pt: Point) -> Point:
    """
    Snaps a Point onto the nearest exterior ring of a Polygon or MultiPolygon,
    ensuring exterior outlets never fall onto interior seams or inland areas.
    """
    if geom.geom_type == "Polygon":
        ext = geom.exterior
        return ext.interpolate(ext.project(pt))
    if geom.geom_type == "MultiPolygon":
        best_pt = None
        best_dist = float("inf")
        for poly in geom.geoms:
            ext = poly.exterior
            cand = ext.interpolate(ext.project(pt))
            d = pt.distance(cand)
            if d < best_dist:
                best_dist = d
                best_pt = cand
        if best_pt is not None:
            return best_pt
    return geom.boundary.interpolate(geom.boundary.project(pt))


def _chunk_exterior_rings(geom, chunk_vertices: int = 150) -> List[shapely.LineString]:
    """Splits polygon exterior rings into short LineString segments for fast R-tree spatial joins."""
    g = geom.buffer(0)
    polys = list(g.geoms) if g.geom_type == "MultiPolygon" else ([g] if g.geom_type == "Polygon" else [])
    segs: List[shapely.LineString] = []
    for poly in polys:
        coords = list(poly.exterior.coords)
        for i in range(0, max(len(coords) - 1, 0), chunk_vertices):
            seg = coords[i : min(i + chunk_vertices + 1, len(coords))]
            if len(seg) >= 2:
                segs.append(shapely.LineString(seg))
    return segs


def _sample_dem_points(
    dem_path: Union[str, Path],
    pts_xy: List[Tuple[float, float]],
    pts_crs,
) -> List[float]:
    """Samples elevation values at projected (x, y) points, handling CRS differences safely."""
    if not pts_xy or not Path(dem_path).exists():
        return [float("nan")] * len(pts_xy)

    with rasterio.open(dem_path) as src:
        src_nodata = src.nodata
        if src.crs is not None and pts_crs is not None and str(src.crs) != str(pts_crs):
            tr = Transformer.from_crs(pts_crs, src.crs, always_xy=True)
            xs = [p[0] for p in pts_xy]
            ys = [p[1] for p in pts_xy]
            tx, ty = tr.transform(xs, ys)
            query_pts = list(zip(tx, ty))
        else:
            query_pts = pts_xy

        raw_vals = np.array([float(v[0]) for v in src.sample(query_pts)], dtype=np.float32)
        clean_vals = sanitize_dem_array(raw_vals, nodata=src_nodata)
    return [float(v) for v in clean_vals]


def detect_domain_outflows(
    domain_geom,
    domain_crs,
    rivers_gdf: Optional[gpd.GeoDataFrame] = None,
    dem_path: Optional[Union[str, Path]] = None,
    existing_outlets_gdf: Optional[gpd.GeoDataFrame] = None,
    dx_m: float = 80.0,
    dedup_m: Optional[float] = None,
    coastal_z_thresh_m: Optional[float] = None,
    inflow_rise_thresh_m: float = 2.0,
) -> gpd.GeoDataFrame:
    """
    Identifies ALL genuine river outflow exit points along a watershed or provincial outer
    boundary using fast R-tree spatial indexing and DEM flow-direction verification:
      1. Preserves all curated explicit outlet points (`existing_outlets_gdf`), snapped to
         the outer domain boundary.
      2. Intersects `rivers_gdf` with chunked exterior boundary segments (< 0.3 s across Sumbar).
      3. Samples the DEM slightly inside vs. outside the boundary along each crossing river:
         - Optionally skips coastal sea-level mouths (`z_cross <= coastal_z_thresh_m`) if specified;
           default `None` retains steep coastal headland river mouths so `setup_mask_bounds(reset_bounds=False)`
           leaves existing flat `msk=2` cells intact while opening steep coastal-cliff mouths that
           coarse `zb_mean > 0` missed!
         - Rejects clear upstream inflows (`z_outside > z_inside + 2.0 m`).
         - Retains all downhill/flat river exits, prioritizing double-line rivers (`REMARK=='Sungai'`)
           and named rivers (`NAMOBJ`), deduplicated at `dedup_m = max(400 m, 2.0 * dx_m)`.

    Returns a Point GeoDataFrame in `domain_crs` with columns:
    `source`, `outlet_type`, `river_name`, `elev_m`, `geometry`.
    """
    g = domain_geom.buffer(0)
    eff_dedup_m = float(dedup_m) if dedup_m is not None else max(400.0, 2.0 * float(dx_m))
    probe_d = max(150.0, float(dx_m))

    rows: List[Dict[str, Any]] = []
    accepted_pts: List[Point] = []

    # 1. Include all curated explicit outlet points first (highest priority)
    if existing_outlets_gdf is not None and not existing_outlets_gdf.empty:
        og = existing_outlets_gdf
        if domain_crs is not None and og.crs is not None and str(og.crs) != str(domain_crs):
            og = og.to_crs(domain_crs)
        for _, r in og.iterrows():
            geom_o = r.geometry
            if geom_o is None or geom_o.is_empty:
                continue
            pt = geom_o if geom_o.geom_type == "Point" else geom_o.centroid
            snapped = snap_point_to_outer_boundary(g, pt)
            if any(snapped.distance(p) < eff_dedup_m for p in accepted_pts):
                continue
            accepted_pts.append(snapped)
            rows.append(
                {
                    "source": str(r.get("source_das", "curated_outlet")),
                    "outlet_type": str(r.get("outlet_type", "curated_outlet")),
                    "river_name": str(r.get("river_name", "")),
                    "elev_m": float("nan"),
                    "geometry": snapped,
                }
            )

    # 2. Fast R-tree automated river-perimeter exit detection
    if rivers_gdf is not None and not rivers_gdf.empty:
        riv = rivers_gdf
        if domain_crs is not None and riv.crs is not None and str(riv.crs) != str(domain_crs):
            riv = riv.to_crs(domain_crs)

        ext_segs = _chunk_exterior_rings(g, chunk_vertices=150)
        if ext_segs:
            b_gdf = gpd.GeoDataFrame(geometry=ext_segs, crs=domain_crs)
            keep_cols = ["geometry"] + [c for c in ("REMARK", "NAMOBJ") if c in riv.columns]
            joined = gpd.sjoin(riv[keep_cols], b_gdf, how="inner", predicate="intersects")
            if not joined.empty:
                cand_riv = riv.loc[joined.index.unique()]
                b_union = g.boundary

                meta: List[Tuple[Point, Any, Any]] = []
                in_coords: List[Tuple[float, float]] = []
                out_coords: List[Tuple[float, float]] = []
                x_coords: List[Tuple[float, float]] = []

                for _, row in cand_riv.iterrows():
                    line = row.geometry
                    if line is None or line.is_empty:
                        continue
                    try:
                        inter = line.intersection(b_union)
                    except Exception:
                        continue
                    if inter is None or inter.is_empty:
                        continue

                    pts: List[Point] = []
                    if inter.geom_type == "Point":
                        pts = [inter]
                    elif inter.geom_type == "MultiPoint":
                        pts = list(inter.geoms)
                    else:
                        pts = [inter.centroid]

                    for pt in pts:
                        if line.geom_type == "MultiLineString":
                            line_use = min(line.geoms, key=lambda l: l.distance(pt))
                        else:
                            line_use = line
                        s_pos = line_use.project(pt)
                        p_a = line_use.interpolate(max(0.0, s_pos - probe_d))
                        p_b = line_use.interpolate(min(line_use.length, s_pos + probe_d))
                        a_in = g.contains(p_a)
                        b_in = g.contains(p_b)
                        if a_in and not b_in:
                            pin, pout = p_a, p_b
                        elif b_in and not a_in:
                            pin, pout = p_b, p_a
                        else:
                            pin = p_a if a_in else (p_b if b_in else pt)
                            pout = pt
                        meta.append((pt, row.get("REMARK", None), row.get("NAMOBJ", None)))
                        in_coords.append((pin.x, pin.y))
                        out_coords.append((pout.x, pout.y))
                        x_coords.append((pt.x, pt.y))

                if meta:
                    z_in = _sample_dem_points(dem_path, in_coords, domain_crs) if dem_path else [float("nan")] * len(meta)
                    z_out = _sample_dem_points(dem_path, out_coords, domain_crs) if dem_path else [float("nan")] * len(meta)
                    z_x = _sample_dem_points(dem_path, x_coords, domain_crs) if dem_path else [float("nan")] * len(meta)

                    candidates: List[Tuple[int, float, Point, Any, Any]] = []
                    for (pt, rem, nam), zi, zo, zx in zip(meta, z_in, z_out, z_x):
                        # Optionally skip flat sea-level coastal mouths if explicitly requested
                        if coastal_z_thresh_m is not None and np.isfinite(zx) and zx <= float(coastal_z_thresh_m):
                            continue
                        # Reject rivers clearly flowing uphill out of the domain (= upstream inflows)
                        if np.isfinite(zi) and np.isfinite(zo) and (zo > zi + float(inflow_rise_thresh_m)):
                            continue
                        is_dbl = str(rem).strip() == "Sungai"
                        has_nam = nam is not None and str(nam).strip() not in ("", "nan", "None")
                        prio = 0 if is_dbl else (1 if has_nam else 2)
                        z_sort = float(zx) if np.isfinite(zx) else 9999.0
                        candidates.append((prio, z_sort, pt, rem, nam))

                    # Deduplicate prioritizing major double-line & named rivers and lower valley exits
                    candidates.sort(key=lambda t: (t[0], t[1]))
                    for prio, zx, pt, rem, nam in candidates:
                        snapped = snap_point_to_outer_boundary(g, pt)
                        if any(snapped.distance(p) < eff_dedup_m for p in accepted_pts):
                            continue
                        accepted_pts.append(snapped)
                        rname = "" if (nam is None or str(nam).strip() in ("nan", "None")) else str(nam).strip()
                        rows.append(
                            {
                                "source": "river_perimeter",
                                "outlet_type": "transboundary_inland",
                                "river_name": rname,
                                "elev_m": round(float(zx), 1) if np.isfinite(zx) else float("nan"),
                                "geometry": snapped,
                            }
                        )

    if not rows:
        return gpd.GeoDataFrame(
            columns=["source", "outlet_type", "river_name", "elev_m", "geometry"],
            crs=domain_crs,
        )
    return gpd.GeoDataFrame(rows, crs=domain_crs)


def extract_major_lake_cores_and_masks(
    domain_geom,
    domain_crs,
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
    dx_m: float = 80.0,
    min_lake_area_km2: float = 5.0,
) -> Tuple[Optional[Any], Optional[gpd.GeoDataFrame]]:
    """
    Identifies major permanent inland lakes (`area >= min_lake_area_km2`, e.g., Danau Maninjau,
    Danau Singkarak, Danau Diateh, Danau Dibaruh, Danau Kotopanjang) intersecting `domain_geom`.

    Returns
    -------
    lake_cores_union : shapely geometry or None
        Lake polygons eroded inward by `1.0 * dx_m` (only lakes whose eroded core has
        area >= 2 * dx_m^2). Subtracting this strictly-interior lake core from `das_region.gpkg`
        BEFORE `hydromt build` causes HydroMT to mark the deep lake interior as `msk=0` while
        keeping `sfincs.ind` and `sfincs_subgrid.nc` 100% synchronized.
    lake_outflow_gdf : GeoDataFrame or None
        Full polygons of those same major lakes, merged into `outlet_boundary.gpkg` so
        `sf.setup_mask_bounds(btype="outflow", ...)` turns the exact 1-cell shoreline rim
        STRICTLY INSIDE each permanent lake into `msk=3` free outflow. This prevents closed
        volcanic calderas from building artificial 200 m water towers without altering any
        land/village cells outside `lake.gpkg`.
    """
    if not lake_gpkg or not Path(lake_gpkg).exists():
        return None, None

    try:
        lakes = gpd.read_file(lake_gpkg)
    except Exception:
        return None, None

    if lakes.empty:
        return None, None

    if domain_crs is not None and lakes.crs is not None and str(lakes.crs) != str(domain_crs):
        lakes = lakes.to_crs(domain_crs)

    dom_clean = domain_geom.buffer(0)
    lakes = lakes[lakes.intersects(dom_clean)].copy()
    if lakes.empty:
        return None, None

    min_area_m2 = float(min_lake_area_km2) * 1e6
    min_core_m2 = 2.0 * float(dx_m) * float(dx_m)

    core_geoms = []
    outflow_rows = []
    for _, row in lakes.iterrows():
        lg = row.geometry
        if lg is None or lg.is_empty:
            continue
        lg_clean = lg.buffer(0)
        if lg_clean.area < min_area_m2:
            continue
        # Clip to domain and erode inward by 1.0 * dx_m so the inactive core sits strictly inside the lake
        lg_in = lg_clean.intersection(dom_clean)
        if lg_in.is_empty or lg_in.area < min_area_m2 * 0.25:
            continue
        eroded = lg_in.buffer(-float(dx_m))
        if eroded is None or eroded.is_empty or eroded.area < min_core_m2:
            continue
        core_geoms.append(eroded)
        # Buffer slightly outward by 0.25*dx so all_touched cleanly captures the 1-cell interior rim adjacent to msk=0
        outflow_rows.append(
            {
                "geometry": lg_in,
                "btype": "outflow",
                "lake_name": str(row.get("NAMOBJ", "major_lake")),
            }
        )

    if not core_geoms:
        return None, None

    cores_union = shapely.unary_union(core_geoms).buffer(0)
    lake_outflow_gdf = gpd.GeoDataFrame(outflow_rows, crs=domain_crs)
    return cores_union, lake_outflow_gdf


# ==============================================================================
# 3. ONE-SIDED HYDRAULIC-CONTINUITY BILINEAR DOWNSCALING (ZERO SLOPE POLKA DOTS)
# ==============================================================================

def prepare_wet_zsmax_grid(
    sf,
    hmin: float = 0.15,
    return_active: bool = False,
):
    """
    Extracts peak water surface elevation `zsmax` from a completed SFINCS model and
    prepares:
      - `zs_wet`: strictly active, physically wet coarse cells (`msk == 1` & `zsmax - zb >= hmin`),
        setting dry/shallow cells to NaN so dry hilltop cells never flood themselves or bleed
        upward into adjacent valleys.
      - `zs_active` (returned when `return_active=True`): ALL active cells (`msk == 1`), where
        dry cells sit at their natural ground level `zsmax ≈ zb`. Used exclusively as a
        **downhill upper-envelope** (`min(zs_wet_smooth, zs_bil_all)`) so sloping volcanic aprons
        tilt smoothly downhill with terrain without creating 240 m stair-step polka-dot grids!
    """
    zsmax_da = sf.results["zsmax"].max(dim="timemax") if "timemax" in sf.results["zsmax"].dims else sf.results["zsmax"]
    zs_arr = np.asarray(zsmax_da.values, dtype=np.float32)
    zs_transform = zsmax_da.raster.transform
    zs_crs = sf.crs

    active_mask = np.isfinite(zs_arr)
    if "msk" in sf.results:
        msk_arr = np.asarray(sf.results["msk"].values)
        if msk_arr.shape == zs_arr.shape:
            active_mask &= (msk_arr == 1)

    valid_wet = active_mask.copy()
    if "zb" in sf.results:
        zb_arr = sanitize_dem_array(np.asarray(sf.results["zb"].values, dtype=np.float32))
        if zb_arr.shape == zs_arr.shape:
            valid_wet &= np.isfinite(zb_arr) & ((zs_arr - zb_arr) >= float(hmin))

    zs_wet = np.where(valid_wet, zs_arr, np.nan).astype(np.float32)
    zs_active = np.where(active_mask, zs_arr, np.nan).astype(np.float32)

    # Standardize to north-up orientation (e < 0) for consistent rasterio.warp.reproject
    if zs_transform.e > 0:
        zs_wet = np.flipud(zs_wet)
        zs_active = np.flipud(zs_active)
        zs_h = zs_wet.shape[0]
        zs_transform = rasterio.Affine(
            zs_transform.a,
            zs_transform.b,
            zs_transform.c,
            zs_transform.d,
            -zs_transform.e,
            zs_transform.f + zs_h * zs_transform.e,
        )

    if return_active:
        return zs_wet, zs_active, zs_transform, zs_crs
    return zs_wet, zs_transform, zs_crs


def downscale_zsmax_tile(
    zs_wet: np.ndarray,
    zs_transform: rasterio.Affine,
    zs_crs,
    dem_tile: np.ndarray,
    dep_nodata: Optional[float],
    tile_transform: rasterio.Affine,
    tile_crs,
    hmin: float = 0.15,
    reproj_method: str = "bilinear",
    max_wse_jump_m: float = 1.0,
    zs_active: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Downscales coarse SFINCS `zsmax` onto a high-resolution DEM tile (10 m or 30 m) using
    **One-Sided Hydraulic-Continuity Bilinear Interpolation**:
      1. Sanitizes `dem_tile` via `sanitize_dem_array` (kills `-9999.0`, negative pits, `3.4e38`).
      2. Computes `zs_nn` (`Resampling.nearest` on `zs_wet`) so dry coarse cells remain strictly NaN.
      3. When `reproj_method == 'bilinear'`:
         - Computes smooth wet-only `zs_bil_wet` (`Resampling.bilinear` on `zs_wet`), guarded
           **one-sidedly against UPWARD cross-cliff bleed only**:
             `zs_wet_smooth = min(zs_bil_wet, zs_nn + max_wse_jump_m)`
           (Never rejects downhill bilinear interpolation where `zs_bil < zs_nn`!)
         - Computes terrain-following `zs_bil_all` (`Resampling.bilinear` on `zs_active`, or `zs_wet`
           if `zs_active` is omitted) and takes `min(zs_wet_smooth, zs_bil_all)` inside wet cells.
           This allows sloping volcanic aprons (e.g., Mt. Sago, Tandikat) to tilt smoothly downhill
           parallel to the ground — completely eliminating 240 m stair-step polka-dot grids — while
           strictly blocking higher dry hills or steep cliffs from pulling water surfaces upward!

    Returns
    -------
    raw_depth : np.ndarray (float32), NaN where dry or < hmin
    dem_clean : np.ndarray (float32), sanitized DEM tile
    """
    dem_clean = sanitize_dem_array(dem_tile, nodata=dep_nodata)
    pad_h, pad_w = dem_clean.shape

    zs_nn = np.full((pad_h, pad_w), np.nan, dtype=np.float32)
    rasterio.warp.reproject(
        source=zs_wet,
        destination=zs_nn,
        src_transform=zs_transform,
        src_crs=zs_crs,
        dst_transform=tile_transform,
        dst_crs=tile_crs,
        resampling=Resampling.nearest,
        src_nodata=np.nan,
        dst_nodata=np.nan,
    )

    if str(reproj_method).lower() == "bilinear":
        zs_bil_wet = np.full((pad_h, pad_w), np.nan, dtype=np.float32)
        rasterio.warp.reproject(
            source=zs_wet,
            destination=zs_bil_wet,
            src_transform=zs_transform,
            src_crs=zs_crs,
            dst_transform=tile_transform,
            dst_crs=tile_crs,
            resampling=Resampling.bilinear,
            src_nodata=np.nan,
            dst_nodata=np.nan,
        )

        # One-sided upward cliff guard: smoothly follow flat floodplains & downhill slopes
        # (zs_bil_wet <= zs_nn + max_wse_jump_m), and fall back cleanly to zs_nn whenever an
        # uphill cliff jump exceeds max_wse_jump_m (adding zero synthetic depth!).
        if max_wse_jump_m is not None and float(max_wse_jump_m) > 0.0:
            use_bil = (
                np.isfinite(zs_bil_wet)
                & np.isfinite(zs_nn)
                & (zs_bil_wet <= zs_nn + float(max_wse_jump_m))
            )
            zs_wet_smooth = np.where(use_bil, zs_bil_wet, zs_nn)
        else:
            zs_wet_smooth = np.where(np.isfinite(zs_bil_wet) & np.isfinite(zs_nn), zs_bil_wet, zs_nn)

        # Terrain-following downhill envelope using all active cells (eliminates stair-step edge dots on slopes!)
        if zs_active is not None:
            zs_bil_all = np.full((pad_h, pad_w), np.nan, dtype=np.float32)
            rasterio.warp.reproject(
                source=zs_active,
                destination=zs_bil_all,
                src_transform=zs_transform,
                src_crs=zs_crs,
                dst_transform=tile_transform,
                dst_crs=tile_crs,
                resampling=Resampling.bilinear,
                src_nodata=np.nan,
                dst_nodata=np.nan,
            )
            zs_use = np.where(
                np.isfinite(zs_nn),
                np.where(np.isfinite(zs_bil_all), np.minimum(zs_wet_smooth, zs_bil_all), zs_wet_smooth),
                np.nan,
            )
        else:
            zs_use = np.where(np.isfinite(zs_nn), zs_wet_smooth, np.nan)
    else:
        zs_use = zs_nn

    raw_d = zs_use - dem_clean
    raw_d = np.where(np.isfinite(raw_d) & (raw_d >= float(hmin)), raw_d, np.nan).astype(np.float32)
    return raw_d, dem_clean


# ==============================================================================
# 4. UNIFIED HYDROSTATIC REFINEMENT (IDENTICAL ALGORITHM AT 10 m AND 30 m)
# ==============================================================================

def refine_flood_depth_tile(
    raw_depth: np.ndarray,
    dem: np.ndarray,
    px_w: float,
    px_h: float,
    transform,
    raster_crs,
    hmin: float = 0.15,
    island_mmu_px: Optional[int] = None,
    hole_mmu_px: Optional[int] = None,
    island_mmu_ha: float = 1.0,
    hole_mmu_ha: float = 1.0,
    min_hole_ha: float = 0.09,
    bridge_radius: int = 3,
    smooth_sigma: float = 1.0,
    h_connect: float = 0.15,
    freeboard_m: float = 0.0,
    max_ext_dist_m: float = 80.0,
    max_ext_slope_deg: float = 5.0,
    max_slope_deg: Optional[float] = 8.0,
    steep_cliff_deg: Optional[float] = 15.0,
    hillslope_mmu_ha: float = 1.0,
    hillslope_slope_deg: float = 5.0,
    depth_offset: float = 0.0,
    depth_scale: float = 1.0,
    rivers_gdf: Optional[gpd.GeoDataFrame] = None,
) -> Tuple[np.ndarray, Dict[str, int]]:
    """
    Runs the unified v2.1 strictly hydrostatic refinement algorithm on a single 2D array
    (either a full raster or a halo-padded tile). Every geometric filter is evaluated in
    consistent physical units (meters and hectares) so 10 m per-DAS and 30 m provincial
    outputs produce consistent extents, depth distributions, and flood hazard classes.

    Returns
    -------
    final_depth : np.ndarray (float32), NaN where dry or < hmin
    meta_px     : dict with effective pixel counts (hole_mmu_px, island_mmu_px, min_hole_px)
    """
    dem_clean = sanitize_dem_array(dem)
    raw_d = np.asarray(raw_depth, dtype=np.float32)

    px_area_m2 = max(float(px_w) * float(px_h), 1.0)
    eff_hole_mmu_px = (
        int(hole_mmu_px)
        if hole_mmu_px is not None
        else (int(round((float(hole_mmu_ha) * 10000.0) / px_area_m2)) if hole_mmu_ha > 0 else 0)
    )
    eff_island_mmu_px = (
        int(island_mmu_px)
        if island_mmu_px is not None
        else (int(round((float(island_mmu_ha) * 10000.0) / px_area_m2)) if island_mmu_ha > 0 else 0)
    )
    eff_min_hole_px = int(round((float(min_hole_ha) * 10000.0) / px_area_m2)) if min_hole_ha > 0 else 0
    meta_px = {
        "hole_mmu_px": eff_hole_mmu_px,
        "island_mmu_px": eff_island_mmu_px,
        "min_hole_px": eff_min_hole_px,
    }

    valid_mask = np.isfinite(raw_d)
    raw_wet_mask = valid_mask & (raw_d >= float(hmin)) & np.isfinite(dem_clean)
    if not np.any(raw_wet_mask):
        return np.full(raw_d.shape, np.nan, dtype=np.float32), meta_px

    # Scale reference 10 m pixel radii cleanly into physical meters (30 m bridge, 10 m anti-aliasing)
    res_scale = 10.0 / max(float(px_w), 1.0)
    eff_bridge_radius = int(round(float(bridge_radius) * res_scale)) if bridge_radius > 0 else 0
    if smooth_sigma > 0:
        eff_smooth_sigma = max(0.5, float(smooth_sigma) * res_scale) if res_scale < 1.0 else float(smooth_sigma) * res_scale
    else:
        eff_smooth_sigma = 0.0

    # 1. Geomorphic Slope Pruning (Van Zuidam, 1985) — ALWAYS protecting mapped RBI rivers!
    need_slope = (
        (max_slope_deg is not None and max_slope_deg > 0)
        or (steep_cliff_deg is not None and steep_cliff_deg > 0)
        or (hillslope_mmu_ha > 0 and hillslope_slope_deg > 0)
    )
    if need_slope:
        gy, gx = np.gradient(dem_clean, float(px_h), float(px_w))
        slope_deg = np.degrees(np.arctan(np.sqrt(gx**2 + gy**2)))
    else:
        slope_deg = None

    river_corridor_mask = np.zeros_like(raw_wet_mask, dtype=bool)
    if slope_deg is not None:
        if rivers_gdf is not None and not rivers_gdf.empty:
            h_t, w_t = raw_wet_mask.shape
            minx, miny = rasterio.transform.xy(transform, h_t, 0, offset="ul")
            maxx, maxy = rasterio.transform.xy(transform, 0, w_t, offset="ul")
            bx0, bx1 = min(minx, maxx), max(minx, maxx)
            by0, by1 = min(miny, maxy), max(miny, maxy)
            riv_tile = rivers_gdf.cx[bx0:bx1, by0:by1]
            if not riv_tile.empty:
                buf_m = max(30.0, 1.5 * float(px_w))
                riv_bufs = riv_tile.geometry.buffer(buf_m)
                shapes = [(g, 1) for g in riv_bufs if g is not None and not g.is_empty]
                if shapes:
                    river_corridor_mask = rasterio.features.rasterize(
                        shapes,
                        out_shape=raw_wet_mask.shape,
                        transform=transform,
                        fill=0,
                        dtype="uint8",
                    ).astype(bool)

        prune_mask = np.zeros_like(raw_wet_mask, dtype=bool)
        if max_slope_deg is not None and max_slope_deg > 0:
            # Prune narrow unchannelized hillslope sheet-flow ribbons (>= 8 deg) in physical meters
            dist_wet_m = ndimage.distance_transform_edt(raw_wet_mask) * max(float(px_w), float(px_h))
            ribbon_lim_m = max(15.0, 1.05 * max(float(px_w), float(px_h)))
            prune_mask |= raw_wet_mask & (slope_deg >= float(max_slope_deg)) & (dist_wet_m <= ribbon_lim_m) & (~river_corridor_mask)

        if steep_cliff_deg is not None and steep_cliff_deg > 0:
            # Prune unchannelized steep cliff-wall subgrid pooling (>= 15 deg, Van Zuidam 1985) outside RBI rivers
            prune_mask |= raw_wet_mask & (slope_deg >= float(steep_cliff_deg)) & (~river_corridor_mask)

        raw_wet_mask = raw_wet_mask & (~prune_mask)

        # Geomorphic Hillslope Disconnected Micro-Patch Sieve (SNI 6502.3:2010 1:50k 1.0 ha MMU x Van Zuidam 5 deg):
        # Removes isolated sub-hectare square puddles on sloping volcanic aprons (>= 5 deg) that do NOT
        # touch any mapped RBI river corridor, while keeping flat floodplains (< 5 deg) at 0.09 ha floor.
        hill_mmu_px = int(round((float(hillslope_mmu_ha) * 10000.0) / px_area_m2)) if hillslope_mmu_ha > 0 else 0
        if hill_mmu_px > 1 and hillslope_slope_deg > 0 and np.any(raw_wet_mask):
            lbl_h, n_h = ndimage.label(raw_wet_mask, structure=np.ones((3, 3), dtype=bool))
            if n_h > 0:
                idx_h = np.arange(1, n_h + 1)
                h_sizes = ndimage.sum(raw_wet_mask, lbl_h, idx_h)
                h_slopes = ndimage.mean(np.nan_to_num(slope_deg, nan=0.0), lbl_h, idx_h)
                h_on_riv = ndimage.maximum(river_corridor_mask.astype(np.uint8), lbl_h, idx_h)
                drop_h = (h_sizes < hill_mmu_px) & (h_slopes >= float(hillslope_slope_deg)) & (h_on_riv == 0)
                if np.any(drop_h):
                    drop_lkp = np.concatenate([[False], drop_h])
                    raw_wet_mask = raw_wet_mask & (~drop_lkp[lbl_h])

    if not np.any(raw_wet_mask):
        return np.full(raw_d.shape, np.nan, dtype=np.float32), meta_px

    # 2. Hydrostatically Connected Natural Floodplain Margin (strictly Zs - DEM >= hmin when freeboard=0.0)
    struct_8 = np.ones((3, 3), dtype=bool)
    ext_depth_field = None
    core_wet_mask = raw_wet_mask.copy()

    if max_ext_dist_m is not None and float(max_ext_dist_m) > 0.0:
        eff_slope = slope_deg
        if eff_slope is None:
            gy, gx = np.gradient(dem_clean, float(px_h), float(px_w))
            eff_slope = np.degrees(np.arctan(np.sqrt(gx**2 + gy**2)))
        zs_core = np.where(raw_wet_mask & np.isfinite(dem_clean), raw_d + dem_clean, np.nan)
        dist_to_wet_px, ind_ext = ndimage.distance_transform_edt(
            np.isnan(zs_core), return_distances=True, return_indices=True
        )
        # Physical 20 m Gaussian smoothing sigma for WSE extrapolation (2.0 px @ 10m, 0.75 px @ 30m)
        zs_sigma_px = max(0.75, 20.0 / max(float(px_w), 1.0))
        zs_smooth = ndimage.gaussian_filter(zs_core[tuple(ind_ext)], sigma=zs_sigma_px)
        dist_to_wet_m = dist_to_wet_px * max(float(px_w), float(px_h))

        decay = np.clip(1.0 - (dist_to_wet_m / max(float(max_ext_dist_m), 1.0)), 0.0, 1.0)
        eff_freeboard = np.where(eff_slope < float(max_ext_slope_deg), max(float(freeboard_m), 0.0) * decay, 0.0)
        ext_depth_field = (zs_smooth + eff_freeboard) - dem_clean

        slope_strict_lim = float(max_slope_deg) if (max_slope_deg is not None and max_slope_deg > 0) else 8.0
        allow_ext = (
            np.isfinite(dem_clean)
            & (dist_to_wet_m <= float(max_ext_dist_m))
            & (
                (((zs_smooth - dem_clean) >= float(hmin)) & (eff_slope < slope_strict_lim))
                | ((ext_depth_field >= float(hmin)) & (eff_slope < float(max_ext_slope_deg)))
            )
        )
        potential = raw_wet_mask | allow_ext
        lbl_pot, n_pot = ndimage.label(potential, structure=struct_8)
        if n_pot > 0:
            core_labels = np.unique(lbl_pot[raw_wet_mask])
            core_labels = core_labels[core_labels > 0]
            seed_wet_mask = np.isin(lbl_pot, core_labels)
        else:
            seed_wet_mask = raw_wet_mask.copy()
    else:
        seed_wet_mask = raw_wet_mask.copy()

    # 3. Hydraulic Connectivity Filtering & Morphological Closing (30 m road/embankment bridge)
    if eff_bridge_radius > 0:
        if float(h_connect) > float(hmin) and ext_depth_field is None:
            labeled_raw, num_features = ndimage.label(seed_wet_mask, structure=struct_8)
            if num_features > 0:
                max_depth_per_patch = ndimage.maximum(
                    np.nan_to_num(raw_d, nan=0.0), labeled_raw, range(1, num_features + 1)
                )
                lookup_max = np.concatenate([[0.0], max_depth_per_patch])
                bridging_seed_mask = seed_wet_mask & (lookup_max[labeled_raw] >= float(h_connect))
            else:
                bridging_seed_mask = seed_wet_mask.copy()
        else:
            bridging_seed_mask = seed_wet_mask.copy()

        y, x = np.ogrid[-eff_bridge_radius : eff_bridge_radius + 1, -eff_bridge_radius : eff_bridge_radius + 1]
        kernel = (x**2 + y**2) <= eff_bridge_radius**2
        closed_mask = ndimage.binary_closing(bridging_seed_mask, structure=kernel) | seed_wet_mask
    else:
        closed_mask = seed_wet_mask.copy()

    # 4. Size-Limited Enclosed Hole Detection (<= hole_mmu_ha, never touching border)
    if eff_hole_mmu_px > 0:
        dry_mask = ~closed_mask
        labeled_dry, num_features = ndimage.label(dry_mask, structure=struct_8)
        if num_features > 0:
            border_labels = (
                set(np.unique(labeled_dry[0, :]))
                | set(np.unique(labeled_dry[-1, :]))
                | set(np.unique(labeled_dry[:, 0]))
                | set(np.unique(labeled_dry[:, -1]))
            )
            border_labels.discard(0)
            dry_sizes = ndimage.sum(dry_mask, labeled_dry, range(1, num_features + 1))
            dry_lookup = np.concatenate([[0], dry_sizes])
            small_holes = (
                (dry_lookup[labeled_dry] <= eff_hole_mmu_px)
                & (~np.isin(labeled_dry, list(border_labels)))
                & (labeled_dry > 0)
            )
            filled_mask = closed_mask | small_holes
        else:
            filled_mask = closed_mask.copy()
    else:
        filled_mask = closed_mask.copy()

    # 5. Boundary Anti-Aliasing (Euclidean signed distance transform)
    if eff_smooth_sigma >= 0.5:
        dist_in = ndimage.distance_transform_edt(filled_mask)
        dist_out = ndimage.distance_transform_edt(~filled_mask)
        smooth_mask = ndimage.gaussian_filter(dist_in - dist_out, sigma=eff_smooth_sigma) >= 0.0
    else:
        smooth_mask = filled_mask.copy()

    # 6. Foreground MMU Sieve (prune isolated noise patches < island_mmu_ha)
    if eff_island_mmu_px > 1:
        lbl_w, n_w = ndimage.label(smooth_mask, structure=struct_8)
        if n_w > 0:
            w_sz = ndimage.sum(smooth_mask, lbl_w, range(1, n_w + 1))
            w_lkp = np.concatenate([[0], w_sz])
            candidate_mask = smooth_mask & (w_lkp[lbl_w] >= eff_island_mmu_px)
        else:
            candidate_mask = smooth_mask
    else:
        candidate_mask = smooth_mask

    # 7. Strictly Hydrostatic Topographic Depth Reconstruction (Zs - DEM >= hmin)
    if ext_depth_field is not None:
        depth_phys = ext_depth_field
        physically_submerged = np.isfinite(depth_phys) & (depth_phys >= float(hmin))
        final_mask = candidate_mask & np.isfinite(dem_clean) & (core_wet_mask | physically_submerged)
        depth_recon = np.where(
            core_wet_mask & final_mask,
            raw_d,
            np.where(final_mask, depth_phys, np.nan),
        ).astype(np.float32)
    else:
        zs = np.where(raw_wet_mask & np.isfinite(dem_clean), raw_d + dem_clean, np.nan)
        nan_mask = np.isnan(zs)
        if np.any(~nan_mask):
            ind = ndimage.distance_transform_edt(nan_mask, return_distances=False, return_indices=True)
            depth_phys = zs[tuple(ind)] - dem_clean
        else:
            depth_phys = np.full_like(dem_clean, np.nan)
        physically_submerged = np.isfinite(depth_phys) & (depth_phys >= float(hmin))
        final_mask = candidate_mask & np.isfinite(dem_clean) & (raw_wet_mask | physically_submerged)
        depth_recon = np.where(final_mask, depth_phys, np.nan).astype(np.float32)

    if eff_smooth_sigma >= 0.5:
        d0 = np.where(final_mask, depth_recon, 0.0)
        w0 = final_mask.astype(np.float32)
        sw = ndimage.gaussian_filter(w0, sigma=eff_smooth_sigma)
        sd = ndimage.gaussian_filter(d0, sigma=eff_smooth_sigma)
        with np.errstate(divide="ignore", invalid="ignore"):
            norm_depth = np.where(final_mask, sd / np.maximum(sw, 1e-5), np.nan).astype(np.float32)
    else:
        norm_depth = depth_recon

    calibrated = norm_depth * float(depth_scale) + float(depth_offset)
    final_depth = np.where(
        final_mask & np.isfinite(calibrated) & (calibrated >= float(hmin)),
        calibrated,
        np.nan,
    ).astype(np.float32)

    # 8. Post-Hydrostatic 4-Connected Sub-DEM Pinhole & Speckle Cleanup (30 m x 30 m = 0.09 ha floor)
    struct_4 = ndimage.generate_binary_structure(2, 1)
    if eff_min_hole_px > 1:
        wet_now = np.isfinite(final_depth) & (final_depth >= float(hmin))
        dry_now = ~wet_now
        lbl_dry, n_dry = ndimage.label(dry_now, structure=struct_4)
        if n_dry > 0:
            b_lbls = (
                set(np.unique(lbl_dry[0, :]))
                | set(np.unique(lbl_dry[-1, :]))
                | set(np.unique(lbl_dry[:, 0]))
                | set(np.unique(lbl_dry[:, -1]))
            )
            b_lbls.discard(0)
            d_sizes = ndimage.sum(dry_now, lbl_dry, range(1, n_dry + 1))
            d_lkp = np.concatenate([[0], d_sizes])
            pinholes = (
                (d_lkp[lbl_dry] < eff_min_hole_px)
                & (~np.isin(lbl_dry, list(b_lbls)))
                & (lbl_dry > 0)
            )
            if np.any(pinholes) and np.any(wet_now):
                ind_nn = ndimage.distance_transform_edt(~wet_now, return_distances=False, return_indices=True)
                final_depth = np.where(pinholes, final_depth[tuple(ind_nn)], final_depth).astype(np.float32)

    if eff_island_mmu_px > 1:
        wet_now = np.isfinite(final_depth) & (final_depth >= float(hmin))
        lbl_w, n_w = ndimage.label(wet_now, structure=struct_4)
        if n_w > 0:
            w_sz = ndimage.sum(wet_now, lbl_w, range(1, n_w + 1))
            w_lkp = np.concatenate([[0], w_sz])
            final_depth = np.where(wet_now & (w_lkp[lbl_w] >= eff_island_mmu_px), final_depth, np.nan).astype(np.float32)

    # Post-hydrostatic hillslope micro-patch cleanup (catches tiny detached slope specks left after smoothing)
    hill_mmu_px_post = int(round((float(hillslope_mmu_ha) * 10000.0) / px_area_m2)) if hillslope_mmu_ha > 0 else 0
    if slope_deg is not None and hill_mmu_px_post > 1 and hillslope_slope_deg > 0:
        wet_now = np.isfinite(final_depth) & (final_depth >= float(hmin))
        if np.any(wet_now):
            lbl_hp, n_hp = ndimage.label(wet_now, structure=struct_4)
            if n_hp > 0:
                idx_hp = np.arange(1, n_hp + 1)
                hp_sz = ndimage.sum(wet_now, lbl_hp, idx_hp)
                hp_slp = ndimage.mean(np.nan_to_num(slope_deg, nan=0.0), lbl_hp, idx_hp)
                hp_riv = ndimage.maximum(river_corridor_mask.astype(np.uint8), lbl_hp, idx_hp)
                drop_hp = (hp_sz < hill_mmu_px_post) & (hp_slp >= float(hillslope_slope_deg)) & (hp_riv == 0)
                if np.any(drop_hp):
                    drop_hp_lkp = np.concatenate([[False], drop_hp])
                    final_depth = np.where(wet_now & (~drop_hp_lkp[lbl_hp]), final_depth, np.nan).astype(np.float32)

    return final_depth, meta_px


# ==============================================================================
# 5. SINGLE UNIFIED POST-PROCESSING ENGINE (PER-DAS 10 m & PROVINCIAL 30 m)
# ==============================================================================

def postprocess_sfincs_hazard_unified(
    das_id: str,
    rp: str,
    base_model_dir: str = "models_sfincs_standalone",
    output_maps_dir: str = "outputs",
    das_clusters_gpkg: str = "data/das_clusters/sumbar_das_cluster.gpkg",
    lake_gpkg: Optional[str] = "data/lake.gpkg",
    hmin: float = 0.15,
    reproj_method: str = "bilinear",
    max_wse_jump_m: float = 1.0,
    island_mmu_px: Optional[int] = None,
    hole_mmu_px: Optional[int] = None,
    island_mmu_ha: float = 1.0,
    hole_mmu_ha: float = 1.0,
    min_hole_ha: float = 0.09,
    mmu_scale: str = "1:50000",
    bridge_radius: int = 3,
    smooth_sigma: float = 1.0,
    h_connect: float = 0.15,
    freeboard_m: float = 0.0,
    max_ext_dist_m: float = 80.0,
    max_ext_slope_deg: float = 5.0,
    max_slope_deg: Optional[float] = 8.0,
    steep_cliff_deg: Optional[float] = 15.0,
    hillslope_mmu_ha: float = 1.0,
    hillslope_slope_deg: float = 5.0,
    depth_offset: float = 0.0,
    depth_scale: float = 1.0,
    cosmetic: bool = False,
    classification_method: str = "depth",
    low_thresh: float = 0.76,
    high_thresh: float = 1.50,
    rivers_gpkg: Optional[str] = "data/rivers.gpkg",
    tile_size: int = 2048,
    tuning_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """
    Unified, memory-safe windowed/tiled post-processing engine used identically by BOTH:
      - `postprocess_sfincs_hazard()` (per-DAS / Kabupaten 10 m outputs)
      - `postprocess_sfincs_hazard_tiled()` (provincial SUMBAR_ALL 30 m outputs)

    Executes:
      1. Wet-masked `zsmax` extraction (`msk == 1` & `zsmax - zb >= hmin`)
      2. Cliff-guarded bilinear downscaling onto sanitized subgrid DEM (`dep_subgrid.tif`)
      3. Resolution-consistent hydrostatic refinement with seam-free halo overlap
      4. Strict watershed polygon & permanent lake masking + post-clipping MMU re-sieve
      5. Flood Hazard Classification (Kelas Bahaya Banjir) + Continuous Fuzzy Large FHI (+ QGIS `.qml`)
      6. Automated QA checks (`qa_report.json`) & QField ground-truth validation (`survey_validation.json`)
    """
    from hydromt_sfincs import SfincsModel
    from sfincs_standalone_pipeline import (
        find_cluster_geometry,
        find_das_clusters_path,
        find_elevation_dem_path,
        format_output_cluster_id,
        format_output_rp,
    )
    from tqdm.auto import tqdm

    model_dir = Path(base_model_dir) / f"{das_id}_{rp}"
    map_nc = model_dir / "sfincs_map.nc"
    if not map_nc.exists():
        raise FileNotFoundError(f"Results file {map_nc} not found.")

    sf = SfincsModel(str(model_dir), mode="r")
    sf.read_results()
    zs_wet, zs_active, zs_transform, zs_crs = prepare_wet_zsmax_grid(sf, hmin=hmin, return_active=True)

    dep_candidates = [
        model_dir / "subgrid" / "dep_subgrid.tif",
        Path(base_model_dir) / das_id / "subgrid" / "dep_subgrid.tif",
        Path("temp/chips") / das_id / "dem_chip.tif",
    ]
    dep_path = next((cand for cand in dep_candidates if cand and Path(cand).exists()), None)
    if dep_path is None:
        dep_path = find_elevation_dem_path()
    if not dep_path or not Path(dep_path).exists():
        raise FileNotFoundError(f"High-resolution topography not found for {das_id}.")

    # When safe river burning / gorge breaching was used during build, HydroMT copies the burned
    # DEM into `subgrid/dep_subgrid.tif`. Use `dep_subgrid.tif` for exact output grid alignment,
    # but sample ground elevation from the pristine UNBURNED `dem_chip.tif` via WarpedVRT so
    # artificial gorge-breach trenches (up to 8-10 m) never inflate mapped above-ground flood depths!
    unburned_chip_p = Path("temp/chips") / das_id / "dem_chip.tif"
    burned_chip_p = Path("temp/chips") / das_id / "dem_chip_burned.tif"
    use_unburned_vrt = (
        dep_path.name == "dep_subgrid.tif"
        and unburned_chip_p.exists()
        and burned_chip_p.exists()
    )

    if not das_clusters_gpkg or not Path(das_clusters_gpkg).exists():
        try:
            das_clusters_gpkg = str(find_das_clusters_path())
        except FileNotFoundError:
            pass

    das_tag = format_output_cluster_id(das_id)
    rp_tag = format_output_rp(rp)
    prefix = f"{das_tag}_{rp_tag}"
    out_dir = Path(output_maps_dir) / das_id / rp
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_depth_tif = out_dir / f"{prefix}_Flood_Depth_raw.tif"
    depth_tif = out_dir / f"{prefix}_Flood_Depth.tif"
    hazard_tif = out_dir / f"{prefix}_FloodHazard_Classes.tif"
    fhi_tif = out_dir / f"{prefix}_FloodHazard_Index.tif"
    display_tif = out_dir / f"{prefix}_Flood_Depth_display.tif" if cosmetic else None

    with rasterio.open(dep_path) as dep_src:
        full_h, full_w = dep_src.height, dep_src.width
        dep_transform = dep_src.transform
        dep_crs = dep_src.crs
        dep_nodata = dep_src.nodata
        px_w = abs(float(dep_transform.a))
        px_h = abs(float(dep_transform.e))

    # Resolve target domain polygon (supports BOTH multi-cluster sumbar_das_cluster.gpkg & single-row provincial GPKG)
    if not os.path.exists(das_clusters_gpkg):
        cand_gpkg = Path("data/das_clusters/sumbar_das_cluster.gpkg")
        if cand_gpkg.exists():
            das_clusters_gpkg = str(cand_gpkg)

    domain_gdf = None
    if das_clusters_gpkg and Path(das_clusters_gpkg).exists():
        raw_gdf = gpd.read_file(das_clusters_gpkg)
        if len(raw_gdf) > 1:
            domain_gdf, _ = find_cluster_geometry(raw_gdf, das_id)
        else:
            domain_gdf = raw_gdf
        if domain_gdf is not None and not domain_gdf.empty and str(domain_gdf.crs) != str(dep_crs):
            domain_gdf = domain_gdf.to_crs(dep_crs)

    domain_shapes = (
        [(g, 1) for g in domain_gdf.geometry if g is not None and g.is_valid and not g.is_empty]
        if (domain_gdf is not None and not domain_gdf.empty)
        else []
    )

    lake_gdf = gpd.read_file(lake_gpkg) if (lake_gpkg and Path(lake_gpkg).exists()) else None
    if lake_gdf is not None and not lake_gdf.empty and str(lake_gdf.crs) != str(dep_crs):
        lake_gdf = lake_gdf.to_crs(dep_crs)

    rivers_gdf = None
    need_riv = (
        (max_slope_deg is not None and max_slope_deg > 0)
        or (steep_cliff_deg is not None and steep_cliff_deg > 0)
        or (hillslope_mmu_ha > 0 and hillslope_slope_deg > 0)
    )
    if need_riv and rivers_gpkg and Path(rivers_gpkg).exists():
        chip_riv = Path("temp/chips") / das_id / "rivers.gpkg"
        riv_src = chip_riv if chip_riv.exists() else Path(rivers_gpkg)
        try:
            rivers_gdf = gpd.read_file(riv_src)
            if str(rivers_gdf.crs) != str(dep_crs):
                rivers_gdf = rivers_gdf.to_crs(dep_crs)
        except Exception as exc:
            print(f"[WARNING] Could not load rivers for steep-slope protection: {exc}")
            rivers_gdf = None

    eff_ext_dist = 80.0 if max_ext_dist_m is None else float(max_ext_dist_m)
    halo_m = max(eff_ext_dist, 150.0) + 60.0
    halo_px = max(32, min(192, int(math.ceil(halo_m / max(px_w, 1.0)))))

    common_profile = {
        "driver": "GTiff",
        "height": full_h,
        "width": full_w,
        "count": 1,
        "crs": dep_crs,
        "transform": dep_transform,
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
        "compress": "lzw",
        "BIGTIFF": "IF_SAFER",
    }
    raw_prof = {**common_profile, "dtype": "float32", "nodata": np.nan}
    depth_prof = {**common_profile, "dtype": "float32", "nodata": np.nan}
    fhi_prof = {**common_profile, "dtype": "float32", "nodata": np.nan}
    class_prof = {**common_profile, "dtype": "uint8", "nodata": 0}

    n_rows = math.ceil(full_h / tile_size)
    n_cols = math.ceil(full_w / tile_size)
    total_tiles = n_rows * n_cols
    px_area_m2 = max(px_w * px_h, 1.0)
    eff_island_sieve_px = (
        int(island_mmu_px)
        if island_mmu_px is not None
        else (int(round((float(island_mmu_ha) * 10000.0) / px_area_m2)) if island_mmu_ha > 0 else 0)
    )
    struct_4 = ndimage.generate_binary_structure(2, 1)

    dem_label = f"{unburned_chip_p.name} (unburned ground on {dep_path.name} grid)" if use_unburned_vrt else dep_path.name
    print(
        f"[{das_id}][{rp}] Unified hydrostatic post-processing on {dem_label} "
        f"({full_w:,} × {full_h:,} px @ {px_w:.0f}m | {total_tiles} tile(s), halo={halo_px}px | "
        f"reproj={reproj_method}, max_wse_jump={max_wse_jump_m:.1f}m, ext_dist={eff_ext_dist:.0f}m, hmin={hmin:.2f}m)..."
    )

    last_meta_px: Dict[str, int] = {"hole_mmu_px": 0, "island_mmu_px": eff_island_sieve_px, "min_hole_px": 0}

    from contextlib import ExitStack
    from rasterio.vrt import WarpedVRT

    with ExitStack() as stack:
        if use_unburned_vrt:
            raw_chip_src = stack.enter_context(rasterio.open(unburned_chip_p))
            vrt_opts = {
                "crs": dep_crs,
                "transform": dep_transform,
                "width": full_w,
                "height": full_h,
                "resampling": Resampling.bilinear,
                "nodata": -9999.0,
            }
            if raw_chip_src.nodata is not None:
                vrt_opts["src_nodata"] = raw_chip_src.nodata
            dep_src = stack.enter_context(WarpedVRT(raw_chip_src, **vrt_opts))
            dep_nodata = -9999.0
        else:
            dep_src = stack.enter_context(rasterio.open(dep_path))
        dst_raw = stack.enter_context(rasterio.open(raw_depth_tif, "w", **raw_prof))
        dst_depth = stack.enter_context(rasterio.open(depth_tif, "w", **depth_prof))
        dst_cls = stack.enter_context(rasterio.open(hazard_tif, "w", **class_prof))
        dst_fhi = stack.enter_context(rasterio.open(fhi_tif, "w", **fhi_prof))
        dst_cls.write_colormap(1, PERKA_COLORMAP_RGBA)

        pbar = tqdm(total=total_tiles, desc=f"[{das_id}][{rp}] Downscale & Classify", unit="tile")
        for r_idx in range(n_rows):
            row0 = r_idx * tile_size
            row1 = min(full_h, row0 + tile_size)
            pad_r0 = max(0, row0 - halo_px)
            pad_r1 = min(full_h, row1 + halo_px)

            for c_idx in range(n_cols):
                col0 = c_idx * tile_size
                col1 = min(full_w, col0 + tile_size)
                pad_c0 = max(0, col0 - halo_px)
                pad_c1 = min(full_w, col1 + halo_px)

                out_win = Window(col0, row0, col1 - col0, row1 - row0)
                pad_win = Window(pad_c0, pad_r0, pad_c1 - pad_c0, pad_r1 - pad_r0)
                pad_h, pad_w = int(pad_win.height), int(pad_win.width)
                pad_transform = rasterio.windows.transform(pad_win, dep_transform)

                sl_r0 = row0 - pad_r0
                sl_r1 = sl_r0 + (row1 - row0)
                sl_c0 = col0 - pad_c0
                sl_c1 = sl_c0 + (col1 - col0)

                # 1. Read DEM tile & perform one-sided hydraulic-continuity cliff-guarded bilinear downscaling
                dem_raw = dep_src.read(1, window=pad_win).astype(np.float32)
                raw_d, dem_tile = downscale_zsmax_tile(
                    zs_wet=zs_wet,
                    zs_transform=zs_transform,
                    zs_crs=zs_crs,
                    dem_tile=dem_raw,
                    dep_nodata=dep_nodata,
                    tile_transform=pad_transform,
                    tile_crs=dep_crs,
                    hmin=hmin,
                    reproj_method=reproj_method,
                    max_wse_jump_m=max_wse_jump_m,
                    zs_active=zs_active,
                )

                # 2. Mask strictly to watershed/provincial domain & exclude permanent lakes
                if domain_shapes:
                    dom_mask = rasterio.features.rasterize(
                        domain_shapes,
                        out_shape=(pad_h, pad_w),
                        transform=pad_transform,
                        fill=0,
                        dtype="uint8",
                    ).astype(bool)
                    raw_d = np.where(dom_mask, raw_d, np.nan).astype(np.float32)
                else:
                    dom_mask = None

                lake_mask = None
                if lake_gdf is not None and not lake_gdf.empty:
                    bx0, by1 = rasterio.transform.xy(pad_transform, 0, 0, offset="ul")
                    bx1, by0 = rasterio.transform.xy(pad_transform, pad_h, pad_w, offset="ul")
                    lk_sub = lake_gdf.cx[min(bx0, bx1) : max(bx0, bx1), min(by0, by1) : max(by0, by1)]
                    if not lk_sub.empty:
                        lk_shapes = [(g, 1) for g in lk_sub.geometry if g is not None and g.is_valid and not g.is_empty]
                        if lk_shapes:
                            lake_mask = rasterio.features.rasterize(
                                lk_shapes,
                                out_shape=(pad_h, pad_w),
                                transform=pad_transform,
                                fill=0,
                                dtype="uint8",
                            ).astype(bool)
                            raw_d = np.where(lake_mask, np.nan, raw_d).astype(np.float32)

                dst_raw.write(raw_d[sl_r0:sl_r1, sl_c0:sl_c1], 1, window=out_win)

                # 3. Unified hydrostatic refinement on padded tile
                refined_pad, last_meta_px = refine_flood_depth_tile(
                    raw_depth=raw_d,
                    dem=dem_tile,
                    px_w=px_w,
                    px_h=px_h,
                    transform=pad_transform,
                    raster_crs=dep_crs,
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
                    max_ext_dist_m=eff_ext_dist,
                    max_ext_slope_deg=max_ext_slope_deg,
                    max_slope_deg=max_slope_deg,
                    steep_cliff_deg=steep_cliff_deg,
                    hillslope_mmu_ha=hillslope_mmu_ha,
                    hillslope_slope_deg=hillslope_slope_deg,
                    depth_offset=depth_offset,
                    depth_scale=depth_scale,
                    rivers_gdf=rivers_gdf,
                )

                # Re-apply strict domain & lake masks after halo smoothing + re-sieve edge slivers
                if dom_mask is not None:
                    refined_pad = np.where(dom_mask, refined_pad, np.nan).astype(np.float32)
                if lake_mask is not None:
                    refined_pad = np.where(lake_mask, np.nan, refined_pad).astype(np.float32)

                if eff_island_sieve_px > 1 and np.any(np.isfinite(refined_pad)):
                    wet_c = np.isfinite(refined_pad) & (refined_pad >= float(hmin))
                    lbl_c, n_c = ndimage.label(wet_c, structure=struct_4)
                    if n_c > 0:
                        sz_c = ndimage.sum(wet_c, lbl_c, range(1, n_c + 1))
                        lkp_c = np.concatenate([[0], sz_c])
                        refined_pad = np.where(wet_c & (lkp_c[lbl_c] >= eff_island_sieve_px), refined_pad, np.nan).astype(np.float32)

                refined_tile = refined_pad[sl_r0:sl_r1, sl_c0:sl_c1]

                # 4. Flood Hazard Classification (Kelas Bahaya Banjir) & Continuous Fuzzy Large FHI
                cls_tile, fhi_tile = classify_depth_array(
                    depth=refined_tile,
                    hmin=hmin,
                    low_thresh=low_thresh,
                    high_thresh=high_thresh,
                    method=classification_method,
                )
                fhi_tile = np.where(np.isfinite(refined_tile) & (refined_tile >= float(hmin)), fhi_tile, np.nan).astype(np.float32)

                dst_depth.write(refined_tile, 1, window=out_win)
                dst_cls.write(cls_tile, 1, window=out_win)
                dst_fhi.write(fhi_tile, 1, window=out_win)

                pbar.update(1)
            gc.collect()
        pbar.close()

        hole_mmu_ha_eff = round((last_meta_px["hole_mmu_px"] * px_area_m2) / 10000.0, 2)
        island_mmu_ha_eff = round((last_meta_px["island_mmu_px"] * px_area_m2) / 10000.0, 2)
        min_hole_ha_eff = round((last_meta_px["min_hole_px"] * px_area_m2) / 10000.0, 2)
        scale_key = str(mmu_scale).strip()
        scale_meta = MMU_PROFILES.get(scale_key)
        if scale_meta is not None:
            mmu_std_str = (
                f"{scale_meta['standard']} "
                f"[eff: island={island_mmu_ha_eff:.2f} ha, hole={hole_mmu_ha_eff:.2f} ha, sub-DEM={min_hole_ha_eff:.2f} ha]"
            )
        else:
            mmu_std_str = (
                f"{scale_key} cartographic MMU (island={island_mmu_ha_eff:.2f} ha, hole={hole_mmu_ha_eff:.2f} ha) "
                f"& 30m FABDEM floor ({min_hole_ha_eff:.2f} ha); SNI 6502 / Peraturan BIG No. 18/2021"
            )

        dst_depth.set_band_description(1, f"Refined Physical Flood Depth {px_w:.0f}m (Unified Hydrostatic v2.2 | {scale_key})")
        dst_depth.update_tags(
            hmin=str(hmin),
            hole_mmu_px=str(last_meta_px["hole_mmu_px"]),
            island_mmu_px=str(last_meta_px["island_mmu_px"]),
            min_hole_px=str(last_meta_px["min_hole_px"]),
            island_mmu_ha=str(island_mmu_ha),
            hole_mmu_ha=str(hole_mmu_ha),
            hillslope_mmu_ha=str(hillslope_mmu_ha),
            hillslope_slope_deg=str(hillslope_slope_deg),
            mmu_scale=scale_key,
            mmu_standard=mmu_std_str,
            bridge_radius=str(bridge_radius),
            smooth_sigma=str(smooth_sigma),
            h_connect=str(h_connect),
            freeboard_m=str(freeboard_m),
            max_ext_dist_m=str(eff_ext_dist),
            max_ext_slope_deg=str(max_ext_slope_deg),
            max_slope_deg=str(max_slope_deg),
            steep_cliff_deg=str(steep_cliff_deg),
            max_wse_jump_m=str(max_wse_jump_m),
            unified_engine="v2.2",
        )
        dst_cls.set_band_description(1, f"Kelas Bahaya Banjir / Flood Hazard Level (1:Low, 2:Medium, 3:High) [{classification_method}]")
        dst_cls.update_tags(
            standard="Kelas Bahaya Banjir (Rendah/Sedang/Tinggi)",
            method=classification_method,
            hmin=str(hmin),
            low_thresh=str(low_thresh),
            high_thresh=str(high_thresh),
            color_rendah=PERKA_COLOR_HEX["Rendah"],
            color_sedang=PERKA_COLOR_HEX["Sedang"],
            color_tinggi=PERKA_COLOR_HEX["Tinggi"],
        )
        dst_fhi.set_band_description(1, "Fuzzy Large Flood Hazard Index (0.0 to 1.0)")
        dst_fhi.update_tags(
            standard="Fuzzy Large Flood Hazard Index (0.0-1.0)",
            hmin=str(hmin),
        )

    if cosmetic and display_tif is not None and str(display_tif) != str(depth_tif):
        import shutil
        shutil.copy2(depth_tif, display_tif)

    write_perka_hazard_qml(hazard_tif.with_suffix(".qml"), hmin=hmin)
    write_fhi_continuous_qml(fhi_tif.with_suffix(".qml"))

    print(f"[OK] Depth raster written   : {depth_tif}")
    print(f"[OK] Hazard classes written : {hazard_tif} (+ .qml)")
    print(f"[OK] Flood Hazard Index     : {fhi_tif} (+ .qml)")

    qa_report_path = out_dir / "qa_report.json"
    survey_val_path = out_dir / "survey_validation.json"
    print(f"[{das_id}][{rp}] Generating QA Report...")
    run_all_qa(model_dir=model_dir, out_json=qa_report_path)

    if tuning_meta:
        from tuning_config import write_tuning_audit_json
        tuning_audit_path = write_tuning_audit_json(tuning_meta, out_dir / "tuning_parameters.json")
        print(f"[OK] Tuning audit saved     : {tuning_audit_path}")

    das_geom_ind = f"data/das_clusters/individual/{das_id}.gpkg"
    validate_flood_map(
        depth_tif=str(depth_tif),
        das_geom_gpkg=(das_geom_ind if os.path.exists(das_geom_ind) else das_clusters_gpkg),
        das_id=das_id,
        hmin=hmin,
        out_json=str(survey_val_path),
    )

    print(f"[{das_id}][{rp}] Unified hazard mapping and validation completed successfully.")
    return {
        "raw_depth_tif": str(raw_depth_tif),
        "depth_tif": str(depth_tif),
        "hazard_tif": str(hazard_tif),
        "fhi_tif": str(fhi_tif),
        "qa_report": str(qa_report_path),
        "survey_validation": str(survey_val_path),
    }
