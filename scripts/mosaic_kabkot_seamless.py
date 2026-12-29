"""
mosaic_kabkot_seamless.py
=========================
Scientifically grounded, memory-safe tiled engine for generating seamless
1:50,000 (10 m) Kabupaten/Kota flood hazard maps from separated per-DAS
HydroMT-SFINCS outputs (`outputs/<DAS>/<rp>/`).

Eliminates all four causes of fractured DAS cluster boundaries:
1. Geometric / CRS cracks: Unifies mixed equatorial UTM hemispheres
   (`EPSG:32647` North vs. `EPSG:32747` South) onto one canonical 10 m-snapped
   `EPSG:32747` master grid and closes 1-pixel sub-grid phase seams.
2. Post-processing border notches & MMU sliver loss: Mosaics pre-refinement
   `*_Flood_Depth_raw.tif` surfaces FIRST and runs `flood_core.refine_flood_depth_tile`
   ONCE across the continuous Kabupaten/Kota domain (`1:50,000`, `1.00 ha` MMU).
3. Hydrodynamic seam discontinuities on flat coastal/alluvial plains:
   Solves a strictly diagonally-dominant, topography-gated **Screened Harmonic
   (Poisson/Laplace) PDE** strictly in **Water Surface Elevation (WSE)** space
   (`z_s = z_DEM + h`) inside a narrow corridor (`d_seam <= W`, default 300 m):
     - Enforces Neumann zero-flux walls on steep slopes (`slope >= 5 deg`) and
       elevated dry ground (`z_DEM > z_s_local`) so water NEVER climbs hills.
     - Enforces exact Dirichlet lock (`0.00 m` drift) outside `d_seam > W`.
     - Optional `physics_anchored` mode uses a continuous provincial `SUMBAR_ALL`
       simulation (when available for the target scenario) with local bias
       calibration to distinguish true cross-border spillover from closed-wall
       ponding on flat coastal plains.
     - Automatically skips dry mountain-ridge divides (e.g., Solok's Bukit
       Barisan seams) with 0.00% alteration.
4. Discrete class amplification: Derives 3-tier Flood Hazard Classes and
   continuous Fuzzy Large FHI ONCE from the final seamless physical depth raster,
   writing tiled LZW GeoTIFFs with internal overviews (COG-ready) + QGIS `.qml`
   styles and an automated `seam_qa.json` verification report.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import geopandas as gpd
import numpy as np
import rasterio
import rasterio.features
import rasterio.warp
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window
from scipy import ndimage
from scipy.sparse import coo_matrix, diags
from scipy.sparse.linalg import cg, spsolve
import shapely
import xarray as xr

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env  # noqa: F401
from flood_core import (
    MMU_PROFILES,
    downscale_zsmax_tile,
    fill_coastal_nodata_block,
    refine_flood_depth_tile,
    sanitize_dem_array,
)
from perka_bnpb_classification import (
    PERKA_COLORMAP_RGBA,
    PERKA_COLOR_HEX,
    classify_depth_array,
    write_fhi_continuous_qml,
    write_perka_hazard_qml,
)
from validate_against_survey import validate_flood_map


def _find_elevation_dem_path(explicit_path: Optional[Union[str, Path]] = None) -> Path:
    """Fast local DEM resolver without importing heavy HydroMT modules."""
    if explicit_path:
        p = Path(explicit_path).resolve()
        if p.exists():
            return p
        raise FileNotFoundError(f"Explicitly specified DEM not found at: {p}")
    for cand in [
        Path("data/fabdem_30m.tif"),
        Path("data_raw/fabdem/FABDEM30m_Sumbar.tif"),
        Path("data/fabdem_reprojected.tif"),
        Path("data/dem_reprojected.tif"),
        Path("data/dem.tif"),
    ]:
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError("Elevation DEM raster not found in standard data/ or data_raw/fabdem/ paths.")


def _format_output_rp(rp: str) -> str:
    """Normalizes return period / event tag for output filenames (e.g., rp100 -> RP100)."""
    return str(rp).strip().upper()


# ==============================================================================
# 1. CANONICAL MASTER GRID & NAMING HELPERS
# ==============================================================================

def slugify_kabkot(name: str) -> str:
    """Normalizes a Kabupaten/Kota name into a clean filesystem-safe identifier."""
    s = str(name).strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s-]+", "_", s)
    return s


def snap_bounds_to_grid(
    bounds: Tuple[float, float, float, float],
    res_m: float = 10.0,
    pad_m: float = 500.0,
) -> Tuple[rasterio.Affine, int, int, Tuple[float, float, float, float]]:
    """
    Snaps a bounding box `(minx, miny, maxx, maxy)` padded by `pad_m` onto an
    exact canonical grid aligned to integer multiples of `res_m` (origin 0 mod res_m).
    Guarantees pixel-exact alignment across all Kabupaten/Kota and DAS tiles.
    """
    minx, miny, maxx, maxy = bounds
    r = float(res_m)
    s_minx = math.floor((minx - float(pad_m)) / r) * r
    s_miny = math.floor((miny - float(pad_m)) / r) * r
    s_maxx = math.ceil((maxx + float(pad_m)) / r) * r
    s_maxy = math.ceil((maxy + float(pad_m)) / r) * r
    width = max(1, int(round((s_maxx - s_minx) / r)))
    height = max(1, int(round((s_maxy - s_miny) / r)))
    transform = rasterio.Affine(r, 0.0, s_minx, 0.0, -r, s_maxy)
    return transform, width, height, (s_minx, s_miny, s_maxx, s_maxy)


def load_kabkot_geometry(
    kabkot_name: str,
    kabkot_gpkg: Union[str, Path] = "data/boundary_kabkot.gpkg",
    target_crs: str = "EPSG:32747",
    name_col: str = "WADMKK",
) -> Tuple[str, Any, gpd.GeoDataFrame]:
    """
    Loads and dissolves the target Kabupaten/Kota polygon from `boundary_kabkot.gpkg`,
    automatically excluding unnamed `NaN` border slivers.
    """
    gdf = gpd.read_file(kabkot_gpkg)
    if name_col not in gdf.columns:
        cand = next((c for c in ["WADMKK", "NAMOBJ", "KAB_KOTA", "KABKOT", "NAME_2"] if c in gdf.columns), None)
        if cand is None:
            raise KeyError(f"Could not find Kabupaten/Kota name column in {kabkot_gpkg}: {list(gdf.columns)}")
        name_col = cand

    valid = gdf[gdf[name_col].notna()].copy()
    valid["_norm_name"] = valid[name_col].astype(str).str.strip().str.lower()
    target_norm = str(kabkot_name).strip().lower()

    matched = valid[valid["_norm_name"] == target_norm]
    if matched.empty:
        # Fallback: exact match ignoring 'Kabupaten ' prefix
        stripped = re.sub(r"^(kabupaten|kab\.?)\s+", "", target_norm).strip()
        matched = valid[valid["_norm_name"] == stripped]
    if matched.empty:
        avail = sorted(valid[name_col].astype(str).str.strip().unique().tolist())
        raise ValueError(f"Kabupaten/Kota '{kabkot_name}' not found in {kabkot_gpkg}. Available: {avail}")

    canonical_name = str(matched[name_col].iloc[0]).strip()
    if str(matched.crs) != str(target_crs):
        matched = matched.to_crs(target_crs)
    geom = matched.geometry.union_all() if hasattr(matched.geometry, "union_all") else matched.geometry.unary_union
    geom = geom.buffer(0)
    out_gdf = gpd.GeoDataFrame([{name_col: canonical_name, "geometry": geom}], crs=target_crs)
    return canonical_name, geom, out_gdf


def discover_intersecting_das(
    kab_geom,
    das_clusters_gpkg: Union[str, Path] = "data/das_clusters/sumbar_das_cluster.gpkg",
    outputs_dir: Union[str, Path] = "outputs",
    rp: str = "rp100",
    target_crs: str = "EPSG:32747",
    use_raw_input: bool = True,
    min_overlap_m2: float = 100.0,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str, Any]]]:
    """
    Finds all DAS clusters intersecting `kab_geom` (plus a 500 m context buffer so
    near-border hydraulic continuity is preserved), locates their depth GeoTIFFs,
    and extracts every internal DAS-to-DAS shared boundary line inside the buffered
    Kabupaten/Kota footprint.
    """
    das_gdf = gpd.read_file(das_clusters_gpkg)
    if str(das_gdf.crs) != str(target_crs):
        das_gdf = das_gdf.to_crs(target_crs)

    das_col = next((c for c in ["das_id", "ID_Cluster", "id_cluster", "DAS_ID"] if c in das_gdf.columns), das_gdf.columns[0])
    out_root = Path(outputs_dir)
    kab_context = kab_geom.buffer(600.0)

    clusters: List[Dict[str, Any]] = []
    for _, row in das_gdf.iterrows():
        g = row.geometry
        if g is None or g.is_empty:
            continue
        g_clean = g.buffer(0)
        inter_ctx = g_clean.intersection(kab_context)
        if inter_ctx.is_empty or inter_ctx.area < min_overlap_m2:
            continue
        inter_kab = g_clean.intersection(kab_geom)
        area_in_kab = float(inter_kab.area) if not inter_kab.is_empty else 0.0
        pct_in_kab = (100.0 * area_in_kab / max(float(kab_geom.area), 1.0))

        did = str(row[das_col]).strip()
        if did.endswith(".0"):
            did = did[:-2]
        if not did.upper().startswith("DAS"):
            did = f"DAS_{did}"

        rp_dir = out_root / did / rp
        raw_tif = next(rp_dir.glob("*_Flood_Depth_raw.tif"), None) if rp_dir.exists() else None
        ref_tif = next(rp_dir.glob("*_Flood_Depth.tif"), None) if rp_dir.exists() else None
        src_tif = (raw_tif if (use_raw_input and raw_tif is not None) else ref_tif)
        if src_tif is None:
            raise FileNotFoundError(
                f"Missing flood depth raster for intersecting cluster '{did}' (scenario '{rp}') in {rp_dir}"
            )

        clusters.append(
            {
                "das_id": did,
                "area_in_kab_ha": round(area_in_kab / 1e4, 2),
                "pct_in_kab": round(pct_in_kab, 2),
                "src_tif": src_tif,
                "raw_tif": raw_tif,
                "ref_tif": ref_tif,
                "geometry": g_clean,
            }
        )

    clusters.sort(key=lambda c: -c["area_in_kab_ha"])

    # Extract shared internal DAS-to-DAS boundary lines inside the buffered Kabupaten footprint
    internal_seams: List[Tuple[str, str, Any]] = []
    for i in range(len(clusters)):
        for j in range(i + 1, len(clusters)):
            g1, g2 = clusters[i]["geometry"], clusters[j]["geometry"]
            b1, b2 = g1.bounds, g2.bounds
            if b1[2] + 50 < b2[0] or b2[2] + 50 < b1[0] or b1[3] + 50 < b2[1] or b2[3] + 50 < b1[1]:
                continue
            if g1.distance(g2) > 50.0:
                continue
            shared = g1.boundary.intersection(g2.boundary)
            if shared.is_empty:
                continue
            clipped_seam = shared.intersection(kab_context)
            if clipped_seam.is_empty or clipped_seam.length < 20.0:
                continue
            internal_seams.append((clusters[i]["das_id"], clusters[j]["das_id"], clipped_seam))

    return clusters, internal_seams


def load_provincial_guide_arrays(
    rp: str = "rp100",
    base_model_dir: Union[str, Path] = "models_sfincs_standalone",
    provincial_id: str = "SUMBAR_ALL",
    hmin: float = 0.15,
) -> Optional[Tuple[np.ndarray, np.ndarray, rasterio.Affine, Any]]:
    """
    Fast xarray loader for continuous provincial `SUMBAR_ALL` coarse `zsmax` grids
    (bypasses slow full-model `SfincsModel.read_results()` subgrid parsing).
    Returns `(zs_wet, zs_active, transform, crs)` or None if unavailable.
    """
    model_dir = Path(base_model_dir) / f"{provincial_id}_{rp}"
    map_nc = model_dir / "sfincs_map.nc"
    dep_gis = model_dir / "gis" / "dep.tif"
    if not (map_nc.exists() and dep_gis.exists()):
        return None

    with rasterio.open(dep_gis) as gsrc:
        zs_tr = gsrc.transform
        zs_crs = gsrc.crs

    ds = xr.open_dataset(map_nc)
    try:
        zsmax = (
            ds["zsmax"].max(dim="timemax").values.astype(np.float32)
            if "timemax" in ds["zsmax"].dims
            else ds["zsmax"].values.astype(np.float32)
        )
        zb = sanitize_dem_array(ds["zb"].values.astype(np.float32))
        msk = ds["msk"].values
        y_vals = ds["y"].values
        # Standardize to north-up orientation matching gis/dep.tif (e < 0)
        if y_vals.ndim == 2 and y_vals.shape[0] > 1 and y_vals[1, 0] > y_vals[0, 0]:
            zsmax = np.flipud(zsmax)
            zb = np.flipud(zb)
            msk = np.flipud(msk)
        elif y_vals.ndim == 1 and len(y_vals) > 1 and y_vals[1] > y_vals[0]:
            zsmax = np.flipud(zsmax)
            zb = np.flipud(zb)
            msk = np.flipud(msk)
    finally:
        ds.close()

    active = (msk == 1) & np.isfinite(zsmax)
    wet = active & np.isfinite(zb) & ((zsmax - zb) >= float(hmin))
    zs_wet = np.where(wet, zsmax, np.nan).astype(np.float32)
    zs_active = np.where(active, zsmax, np.nan).astype(np.float32)
    return zs_wet, zs_active, zs_tr, zs_crs


# ==============================================================================
# 2. TOPOGRAPHY-GATED SCREENED HARMONIC WSE SEAM RECONCILIATION (CORE PDE)
# ==============================================================================

def reconcile_seam_wse_tile(
    raw_depth: np.ndarray,
    dem_clean: np.ndarray,
    seam_line_mask: np.ndarray,
    px_w: float = 10.0,
    px_h: float = 10.0,
    hmin: float = 0.15,
    corridor_width_m: float = 300.0,
    diff_scale_m: float = 120.0,
    max_seam_slope_deg: float = 5.0,
    river_corridor_mask: Optional[np.ndarray] = None,
    prov_zs_tile: Optional[np.ndarray] = None,
    max_wse_jump_m: float = 1.0,
) -> Tuple[np.ndarray, Dict[str, int]]:
    """
    Topography-gated Screened Harmonic (Poisson/Laplace) WSE seam reconciliation
    applied strictly inside a corridor `dist_seam_m <= corridor_width_m` around
    internal DAS-to-DAS borders.

    Mathematical guarantee:
      Solves the strictly diagonally-dominant SPD M-matrix system on active
      low-slope floodplain corridor pixels V:
          beta_i * z_i + sum_{j in N4(i) cap V} c_ij * (z_i - z_j) = beta_i * S_prior_i
      where:
        - alpha(d) = 0.5 * (1 + cos(pi * d / W)) for d <= W, else 0 (C^1 smooth)
        - c_ij = lambda_max * ((alpha_i + alpha_j) / 2)^2
        - beta_i = 1.0 - 0.98 * alpha_i^2  (Dirichlet lock at d = W, near-pure harmonic at d = 0)
        - Neumann zero-flux walls (c_ij = 0) against steep hills (slope >= max_seam_slope_deg)
          and dry high ground (z_DEM > z_s_nearest_wet), so water NEVER climbs hills
          and dry mountain ridges are NEVER altered.
        - Optional `prov_zs_tile` (downscaled continuous provincial `SUMBAR_ALL` WSE)
          provides locally bias-calibrated cross-seam water elevation where `SUMBAR_ALL`
          confirms genuine flat-plain spillover across an artificial DAS boundary.

    Returns
    -------
    reconciled_depth : np.ndarray (float32), NaN where dry or < hmin
    stats            : dict with diagnostic pixel counts
    """
    h, w = raw_depth.shape
    stats = {
        "seam_px": int(np.sum(seam_line_mask)),
        "solved_px": 0,
        "cracks_closed_px": 0,
        "prov_guided_px": 0,
    }
    if stats["seam_px"] == 0:
        return raw_depth.astype(np.float32, copy=True), stats

    valid_dem = np.isfinite(dem_clean)
    wet_seed = np.isfinite(raw_depth) & (raw_depth >= float(hmin)) & valid_dem
    if not np.any(wet_seed):
        return raw_depth.astype(np.float32, copy=True), stats

    px_sz = max(float(px_w), float(px_h), 1.0)
    dist_seam_m = ndimage.distance_transform_edt(~seam_line_mask) * px_sz

    # Fast exit if NO wet pixels exist anywhere within the seam corridor (+ small buffer)
    corridor_mask = dist_seam_m <= float(corridor_width_m)
    if not np.any(wet_seed & (dist_seam_m <= float(corridor_width_m) + 50.0)):
        return raw_depth.astype(np.float32, copy=True), stats

    # 1. Close isolated 1-2 px sub-grid geometric cracks right along the seam line
    #    (strictly where opposite neighbors on the 3x3 ring are wet!)
    zs_raw = np.where(wet_seed, dem_clean + raw_depth, np.nan).astype(np.float32)
    near_seam_hairline = (dist_seam_m <= (1.5 * px_sz)) & (~wet_seed) & valid_dem
    if np.any(near_seam_hairline):
        # Count wet 8-neighbors; require >= 3 wet neighbors to treat as a sub-pixel crack
        wet_nb_cnt = ndimage.convolve(
            wet_seed.astype(np.uint8),
            np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.uint8),
            mode="constant",
            cval=0,
        )
        crack_px = near_seam_hairline & (wet_nb_cnt >= 3)
        if np.any(crack_px):
            ind_nn = ndimage.distance_transform_edt(~wet_seed, return_distances=False, return_indices=True)
            zs_fill = zs_raw[tuple(ind_nn)]
            d_fill = zs_fill - dem_clean
            valid_crack = crack_px & np.isfinite(d_fill) & (d_fill >= float(hmin))
            if np.any(valid_crack):
                zs_raw = np.where(valid_crack, zs_fill, zs_raw).astype(np.float32)
                wet_seed = wet_seed | valid_crack
                stats["cracks_closed_px"] = int(np.sum(valid_crack))

    # 2. Terrain slope & flat-floodplain eligibility mask (Van Zuidam < 5 deg, protecting RBI rivers)
    gy, gx = np.gradient(dem_clean, float(px_h), float(px_w))
    slope_deg = np.degrees(np.arctan(np.sqrt(gx**2 + gy**2)))
    flat_mask = valid_dem & (slope_deg < float(max_seam_slope_deg))
    if river_corridor_mask is not None:
        flat_mask = flat_mask | (valid_dem & river_corridor_mask & (slope_deg < 10.0))

    # Pre-seam Van Zuidam cliff/hillslope speckle guard on raw inputs:
    # Unchannelized steep pixels (>= 8 deg narrow ribbons or >= 15 deg cliff-wall pooling)
    # MUST NOT seed the seam PDE (prevents mountain-divide raw speckles from creating fake puddles!).
    riv_shield = river_corridor_mask if river_corridor_mask is not None else np.zeros_like(wet_seed)
    steep_noise = wet_seed & (~riv_shield) & (slope_deg >= 15.0)
    if np.any(wet_seed & (~riv_shield) & (slope_deg >= 8.0)):
        dist_w_in = ndimage.distance_transform_edt(wet_seed) * px_sz
        steep_noise |= wet_seed & (~riv_shield) & (slope_deg >= 8.0) & (dist_w_in <= max(15.0, 1.05 * px_sz))
    # Only flat/floodplain (or RBI river) wet pixels may seed lateral seam diffusion!
    wet_flat = wet_seed & (~steep_noise) & flat_mask

    # Require at least ONE valid flat wet pixel actually touching/bordering the seam (<= 30 m)
    # so completely dry mountain divides (e.g., Solok's Bukit Barisan ridges) are NEVER touched!
    seam_touch_band = dist_seam_m <= max(30.0, 2.5 * px_sz)
    if not np.any(wet_flat & seam_touch_band):
        out_d = np.where(wet_seed, zs_raw - dem_clean, np.nan).astype(np.float32)
        return out_d, stats

    # Nearest FLAT wet WSE, elevation, and depth (strictly seeded from flat_mask, NEVER steep cliffs!)
    dist_wet_px, ind_wet = ndimage.distance_transform_edt(~wet_flat, return_distances=True, return_indices=True)
    dist_wet_m = dist_wet_px * px_sz
    zs_nn_wet = zs_raw[tuple(ind_wet)]
    dem_nn_wet = dem_clean[tuple(ind_wet)]
    d_nn_wet = np.where(wet_flat, zs_raw - dem_clean, np.nan)[tuple(ind_wet)]

    # Hydrostatically eligible dry floodplain pixels inside the seam corridor:
    #   1. Flat (< max_seam_slope_deg) & within corridor_width_m of seam and flat wet seed
    #   2. Lower than adjacent wet WSE (water NEVER climbs uphill!)
    #   3. Continuous terrace relief guard: |dem - dem_nn_wet| <= 2.0 m (prevents a cliff-top
    #      speckle from jumping down into a 6 m lower mountain pocket!)
    dry_eligible = (
        (~wet_seed)
        & flat_mask
        & (dist_seam_m <= float(corridor_width_m) + px_sz)
        & (dist_wet_m <= float(corridor_width_m))
        & np.isfinite(zs_nn_wet)
        & (dem_clean <= (zs_nn_wet - float(hmin)))
        & (np.abs(dem_clean - dem_nn_wet) <= 2.0)
    )

    # Strict 8-connectivity through FLAT pixels ONLY, anchored to wet_flat pixels touching the seam!
    # (Prevents hopping over dry ridges/cliffs AND skips isolated interior ponds far from the seam!)
    cand_flat = wet_flat | dry_eligible
    lbl_c, n_c = ndimage.label(cand_flat, structure=np.ones((3, 3), dtype=bool))
    if n_c > 0:
        active_seam_labels = np.unique(lbl_c[wet_flat & seam_touch_band])
        active_seam_labels = active_seam_labels[active_seam_labels > 0]
        connected_to_seam = np.isin(lbl_c, active_seam_labels)
    else:
        connected_to_seam = np.zeros_like(wet_flat)

    dry_eligible = dry_eligible & connected_to_seam
    wet_active = wet_flat & connected_to_seam

    # Full valid physical domain V for the PDE: seam-connected flat wet + flat dry floodplain
    valid_domain = wet_active | dry_eligible

    # Active interior corridor nodes where we actually solve the PDE (strictly inside corridor & connected to seam)
    solve_mask = corridor_mask & valid_domain
    if not np.any(solve_mask):
        out_d = np.where(wet_seed, zs_raw - dem_clean, np.nan).astype(np.float32)
        return out_d, stats

    # 3. Construct Prior Surface S_prior on valid_domain
    #    - On wet_active: S_prior = zs_raw (exact 40m SFINCS WSE)
    #    - On dry_eligible: default S_prior = dem_clean (0 m depth), OR when provincial
    #      `SUMBAR_ALL` WSE confirms continuous spillover across the seam, use locally
    #      bias-calibrated provincial WSE (capped strictly by local 40m wet WSE envelope!)
    s_prior = np.where(wet_active, zs_raw, np.where(dry_eligible, dem_clean, np.nan)).astype(np.float32)

    if prov_zs_tile is not None:
        prov_valid = np.isfinite(prov_zs_tile) & valid_dem
        # Compute smooth local bias (40m WSE - 240m provincial WSE) at wet anchor ring near corridor
        anchor = wet_seed & prov_valid & (dist_seam_m >= 0.35 * float(corridor_width_m)) & (dist_seam_m <= 1.5 * float(corridor_width_m))
        if not np.any(anchor):
            anchor = wet_seed & prov_valid & (dist_seam_m <= 1.5 * float(corridor_width_m))
        if np.any(anchor):
            bias_raw = np.where(anchor, zs_raw - prov_zs_tile, np.nan).astype(np.float32)
            # Clip extreme bias outliers (e.g., coarse cliff mismatch) to +/- 1.5 m
            bias_raw = np.where(np.isfinite(bias_raw), np.clip(bias_raw, -1.5, 1.5), np.nan)
            valid_b = np.isfinite(bias_raw)
            if np.any(valid_b):
                ind_b = ndimage.distance_transform_edt(~valid_b, return_distances=False, return_indices=True)
                bias_smooth = ndimage.gaussian_filter(bias_raw[tuple(ind_b)], sigma=max(2.0, 60.0 / px_sz))
                prov_cal = prov_zs_tile + bias_smooth
                # Use calibrated provincial WSE ONLY on dry_eligible pixels where SUMBAR_ALL confirms
                # genuine wet depth >= hmin, capped strictly at local wet WSE (never injects water spikes!)
                use_prov = (
                    dry_eligible
                    & prov_valid
                    & np.isfinite(prov_cal)
                    & ((prov_cal - dem_clean) >= float(hmin))
                )
                if np.any(use_prov):
                    # Smoothly decay provincial fill toward dem_clean as dist_seam approaches W
                    # so there is NEVER a step discontinuity at the corridor outer edge d = W!
                    alpha_p = 0.5 * (1.0 + np.cos(np.pi * np.clip(dist_seam_m / float(corridor_width_m), 0.0, 1.0)))
                    prov_capped = np.minimum(prov_cal, zs_nn_wet + 0.0)
                    prov_blended = dem_clean + alpha_p * np.maximum(prov_capped - dem_clean, 0.0)
                    s_prior = np.where(use_prov, prov_blended, s_prior).astype(np.float32)
                    stats["prov_guided_px"] = int(np.sum(use_prov))

    # 4. Solve Screened Harmonic PDE strictly on `solve_mask` pixels using sparse linear algebra
    #    Dirichlet lock on `valid_domain & (~solve_mask)` (d > W); Neumann wall on `~valid_domain`.
    alpha = np.where(
        corridor_mask,
        0.5 * (1.0 + np.cos(np.pi * np.clip(dist_seam_m / max(float(corridor_width_m), 1.0), 0.0, 1.0))),
        0.0,
    ).astype(np.float64)

    lambda_max = float(diff_scale_m / px_sz) ** 2  # e.g., (120m / 10m)^2 = 144.0

    # Assign compact 0..N-1 indices to solve_mask pixels
    node_idx = np.full((h, w), -1, dtype=np.int32)
    solve_coords = np.argwhere(solve_mask)
    n_nodes = len(solve_coords)
    if n_nodes == 0:
        out_d = np.where(wet_seed, zs_raw - dem_clean, np.nan).astype(np.float32)
        return out_d, stats

    node_idx[solve_mask] = np.arange(n_nodes, dtype=np.int32)
    stats["solved_px"] = n_nodes

    rs = solve_coords[:, 0]
    cs = solve_coords[:, 1]
    a_self = alpha[rs, cs]
    s_self = s_prior[rs, cs].astype(np.float64)

    # Data fidelity weight beta: 1.0 at corridor edge (d=W), 0.02 right on the seam (d=0)
    beta = 1.0 - 0.98 * (a_self ** 2)
    diag = beta.copy()
    rhs = beta * s_self

    row_list: List[np.ndarray] = []
    col_list: List[np.ndarray] = []
    val_list: List[np.ndarray] = []

    # 4-connected neighbors: up, down, left, right
    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        nr = rs + dr
        nc = cs + dc
        in_bounds = (nr >= 0) & (nr < h) & (nc >= 0) & (nc < w)
        if not np.any(in_bounds):
            continue
        i_sub = np.nonzero(in_bounds)[0]
        nr_v = nr[in_bounds]
        nc_v = nc[in_bounds]

        # Only connect to neighbors inside valid_domain (else Neumann zero-flux wall!)
        nb_valid = valid_domain[nr_v, nc_v]
        if not np.any(nb_valid):
            continue
        i_sub = i_sub[nb_valid]
        nr_v = nr_v[nb_valid]
        nc_v = nc_v[nb_valid]

        # Cliff guard between neighbors: do not diffuse across sudden elevation/WSE cliffs > max_wse_jump_m
        s_nb = s_prior[nr_v, nc_v].astype(np.float64)
        dem_diff = np.abs(dem_clean[rs[i_sub], cs[i_sub]] - dem_clean[nr_v, nc_v])
        cliff_ok = np.isfinite(s_nb) & (dem_diff <= max(float(max_wse_jump_m) * 2.0, 2.0))
        if not np.any(cliff_ok):
            continue
        i_sub = i_sub[cliff_ok]
        nr_v = nr_v[cliff_ok]
        nc_v = nc_v[cliff_ok]
        s_nb = s_nb[cliff_ok]

        a_nb = alpha[nr_v, nc_v]
        c_edge = lambda_max * (0.5 * (a_self[i_sub] + a_nb)) ** 2
        nz = c_edge > 1e-8
        if not np.any(nz):
            continue
        i_sub = i_sub[nz]
        nr_v = nr_v[nz]
        nc_v = nc_v[nz]
        s_nb = s_nb[nz]
        c_edge = c_edge[nz]

        nb_id = node_idx[nr_v, nc_v]
        is_interior = nb_id >= 0
        is_dirichlet = ~is_interior

        # Always add c_edge to diagonal for every connected neighbor
        np.add.at(diag, i_sub, c_edge)

        # Interior neighbor: off-diagonal entry -c_edge
        if np.any(is_interior):
            row_list.append(i_sub[is_interior])
            col_list.append(nb_id[is_interior])
            val_list.append(-c_edge[is_interior])

        # Dirichlet boundary neighbor (locked outside corridor): add +c_edge * S_nb to RHS
        if np.any(is_dirichlet):
            np.add.at(rhs, i_sub[is_dirichlet], c_edge[is_dirichlet] * s_nb[is_dirichlet])

    # Assemble diagonal + off-diagonals into CSR matrix
    all_rows = np.concatenate([np.arange(n_nodes, dtype=np.int32)] + row_list)
    all_cols = np.concatenate([np.arange(n_nodes, dtype=np.int32)] + col_list)
    all_vals = np.concatenate([diag] + val_list)
    A = coo_matrix((all_vals, (all_rows, all_cols)), shape=(n_nodes, n_nodes)).tocsr()

    # Exact shift-invariant identity: A @ (z - z_ref * 1) = rhs - (A @ 1) * z_ref
    z_ref = float(np.mean(s_self))
    row_sums = np.asarray(A.sum(axis=1)).ravel()
    rhs_shifted = rhs - row_sums * z_ref
    x0_shifted = s_self - z_ref

    if n_nodes <= 3_000:
        z_sol = (spsolve(A, rhs_shifted) + z_ref).astype(np.float32)
    else:
        # Fast Jacobi-preconditioned Conjugate Gradient on strictly SPD M-matrix (O(N) RAM, ~0.2s/tile)
        inv_diag = diags(1.0 / np.maximum(diag, 1e-8))
        sol_shifted, _ = cg(A, rhs_shifted, x0=x0_shifted, M=inv_diag, rtol=1e-4, atol=1e-3, maxiter=1200)
        z_sol = (sol_shifted + z_ref).astype(np.float32)

    # Write solved WSE back ONLY onto solve_mask pixels; outside d > W stays 100% untouched!
    zs_out = zs_raw.copy()
    zs_out[rs, cs] = z_sol

    # Hydrostatic depth extraction: h = z_s - z_DEM (strictly >= hmin, NaN elsewhere)
    depth_out = zs_out - dem_clean
    # Depth-envelope safety cap on newly-wetted dry floodplain pixels: never exceed nearest wet seed depth
    if np.any(dry_eligible):
        depth_out = np.where(
            dry_eligible & np.isfinite(depth_out) & np.isfinite(d_nn_wet),
            np.minimum(depth_out, d_nn_wet),
            depth_out,
        )
    depth_out = np.where(np.isfinite(depth_out) & (depth_out >= float(hmin)), depth_out, np.nan).astype(np.float32)

    # Safety clamp: never allow solved pixels on steep slopes (>= max_seam_slope_deg) that were originally dry
    added_steep = (~wet_seed) & np.isfinite(depth_out) & (~flat_mask)
    if np.any(added_steep):
        depth_out[added_steep] = np.nan

    return depth_out, stats


# ==============================================================================
# 3. AUTOMATED SEAM CONTINUITY QA METRICS (BEFORE vs AFTER VERIFICATION)
# ==============================================================================

def evaluate_seam_continuity_qa(
    kab_name: str,
    kab_geom,
    clusters: List[Dict[str, Any]],
    internal_seams: List[Tuple[str, str, Any]],
    seamless_depth_tif: Union[str, Path],
    dem_path: Union[str, Path],
    target_crs: str = "EPSG:32747",
    hmin: float = 0.15,
    corridor_width_m: float = 300.0,
    sample_step_m: float = 100.0,
    offset_m: float = 15.0,
    max_seam_slope_deg: float = 5.0,
) -> Dict[str, Any]:
    """
    Computes quantitative BEFORE (naive per-DAS refined mosaic) vs. AFTER (seamless
    Kabupaten/Kota mosaic) seam continuity metrics strictly along internal DAS borders
    inside `kab_geom`, plus interior preservation fidelity and steep-slope safety checks.
    """
    seam_reports: List[Dict[str, Any]] = []
    all_before_both_jumps: List[float] = []
    all_after_both_jumps: List[float] = []
    all_before_onesided = 0
    all_after_onesided = 0
    all_pts_total = 0

    # Map das_id -> refined depth tif & geometry
    c_map = {c["das_id"]: c for c in clusters}

    with rasterio.open(seamless_depth_tif) as s_new:
        for id1, id2, seam_geom in internal_seams:
            seam_in_kab = seam_geom.intersection(kab_geom)
            if seam_in_kab.is_empty or seam_in_kab.length < 50.0:
                continue

            g1 = c_map[id1]["geometry"]
            g2 = c_map[id2]["geometry"]
            f1 = c_map[id1]["ref_tif"] or c_map[id1]["src_tif"]
            f2 = c_map[id2]["ref_tif"] or c_map[id2]["src_tif"]

            lines = list(seam_in_kab.geoms) if hasattr(seam_in_kab, "geoms") else [seam_in_kab]
            pts_side1: List[Tuple[float, float]] = []
            pts_side2: List[Tuple[float, float]] = []

            for line in lines:
                if line.length < 40.0:
                    continue
                n_s = max(1, int(line.length // sample_step_m))
                for k in range(n_s):
                    s_pos = (k + 0.5) * line.length / n_s
                    p0 = line.interpolate(s_pos)
                    p_prev = line.interpolate(max(0.0, s_pos - 10.0))
                    p_next = line.interpolate(min(line.length, s_pos + 10.0))
                    tx, ty = p_next.x - p_prev.x, p_next.y - p_prev.y
                    norm = math.hypot(tx, ty)
                    if norm < 1e-6:
                        continue
                    nx, ny = -ty / norm, tx / norm
                    pa = shapely.Point(p0.x + nx * offset_m, p0.y + ny * offset_m)
                    pb = shapely.Point(p0.x - nx * offset_m, p0.y - ny * offset_m)
                    if g1.contains(pa) and g2.contains(pb):
                        pts_side1.append((pa.x, pa.y))
                        pts_side2.append((pb.x, pb.y))
                    elif g2.contains(pa) and g1.contains(pb):
                        pts_side1.append((pb.x, pb.y))
                        pts_side2.append((pa.x, pa.y))

            if not pts_side1:
                continue

            # BEFORE: sample side1 from DAS1 refined tif, side2 from DAS2 refined tif
            with rasterio.open(f1) as r1, WarpedVRT(r1, crs=target_crs, resampling=Resampling.nearest, nodata=np.nan) as v1:
                b1 = np.array([v[0] for v in v1.sample(pts_side1)], dtype=np.float32)
            with rasterio.open(f2) as r2, WarpedVRT(r2, crs=target_crs, resampling=Resampling.nearest, nodata=np.nan) as v2:
                b2 = np.array([v[0] for v in v2.sample(pts_side2)], dtype=np.float32)

            # AFTER: sample side1 and side2 from the single seamless Kabupaten/Kota tif
            a1 = np.array([v[0] for v in s_new.sample(pts_side1)], dtype=np.float32)
            a2 = np.array([v[0] for v in s_new.sample(pts_side2)], dtype=np.float32)

            bw1 = np.isfinite(b1) & (b1 >= hmin)
            bw2 = np.isfinite(b2) & (b2 >= hmin)
            aw1 = np.isfinite(a1) & (a1 >= hmin)
            aw2 = np.isfinite(a2) & (a2 >= hmin)

            # Treat dry side as 0.0 m depth when evaluating abrupt cross-seam depth jump on wet crossings
            b1_z = np.where(bw1, b1, 0.0)
            b2_z = np.where(bw2, b2, 0.0)
            a1_z = np.where(aw1, a1, 0.0)
            a2_z = np.where(aw2, a2, 0.0)

            any_wet_before = bw1 | bw2
            any_wet_after = aw1 | aw2

            jump_before = np.abs(b1_z - b2_z)[any_wet_before]
            jump_after = np.abs(a1_z - a2_z)[any_wet_after]

            # Abrupt one-sided cutoff: one side >= 0.30 m, opposite side dry (< hmin)
            os_before = int(np.sum((bw1 & (~bw2) & (b1 >= 0.30)) | (bw2 & (~bw1) & (b2 >= 0.30))))
            os_after = int(np.sum((aw1 & (~aw2) & (a1 >= 0.30)) | (aw2 & (~aw1) & (a2 >= 0.30))))

            all_before_both_jumps.extend(jump_before.tolist())
            all_after_both_jumps.extend(jump_after.tolist())
            all_before_onesided += os_before
            all_after_onesided += os_after
            all_pts_total += len(pts_side1)

            seam_reports.append(
                {
                    "pair": f"{id1} <-> {id2}",
                    "length_in_kab_km": round(seam_in_kab.length / 1000.0, 2),
                    "transects_evaluated": len(pts_side1),
                    "before_wet_transects": int(np.sum(any_wet_before)),
                    "after_wet_transects": int(np.sum(any_wet_after)),
                    "before_abrupt_cutoffs_ge30cm": os_before,
                    "after_abrupt_cutoffs_ge30cm": os_after,
                    "before_jump_median_m": round(float(np.median(jump_before)), 3) if len(jump_before) else 0.0,
                    "after_jump_median_m": round(float(np.median(jump_after)), 3) if len(jump_after) else 0.0,
                    "before_jump_p95_m": round(float(np.percentile(jump_before, 95)), 3) if len(jump_before) else 0.0,
                    "after_jump_p95_m": round(float(np.percentile(jump_after, 95)), 3) if len(jump_after) else 0.0,
                    "before_jump_max_m": round(float(np.max(jump_before)), 3) if len(jump_before) else 0.0,
                    "after_jump_max_m": round(float(np.max(jump_after)), 3) if len(jump_after) else 0.0,
                }
            )

        # Interior preservation check: sample random interior points strictly > (corridor + 150 m) from all seams
        seam_union = (
            shapely.unary_union([s[2] for s in internal_seams])
            if internal_seams
            else None
        )
        interior_diffs: List[float] = []
        rng = np.random.default_rng(42)
        minx, miny, maxx, maxy = kab_geom.bounds
        cand_x = rng.uniform(minx, maxx, size=1200)
        cand_y = rng.uniform(miny, maxy, size=1200)
        int_pts_by_das: Dict[str, List[Tuple[float, float]]] = {}
        for px, py in zip(cand_x, cand_y):
            pt = shapely.Point(px, py)
            if not kab_geom.contains(pt):
                continue
            if seam_union is not None and pt.distance(seam_union) < (corridor_width_m + 150.0):
                continue
            for c in clusters:
                if c["geometry"].contains(pt):
                    int_pts_by_das.setdefault(c["das_id"], []).append((px, py))
                    break

        for did, pts in int_pts_by_das.items():
            ref_f = c_map[did]["ref_tif"] or c_map[did]["src_tif"]
            with rasterio.open(ref_f) as r_orig, WarpedVRT(r_orig, crs=target_crs, resampling=Resampling.nearest, nodata=np.nan) as v_orig:
                o_vals = np.array([v[0] for v in v_orig.sample(pts)], dtype=np.float32)
            n_vals = np.array([v[0] for v in s_new.sample(pts)], dtype=np.float32)
            both_w = np.isfinite(o_vals) & np.isfinite(n_vals) & (o_vals >= hmin) & (n_vals >= hmin)
            if np.any(both_w):
                interior_diffs.extend(np.abs(o_vals[both_w] - n_vals[both_w]).tolist())

    b_arr = np.array(all_before_both_jumps, dtype=np.float32)
    a_arr = np.array(all_after_both_jumps, dtype=np.float32)
    int_arr = np.array(interior_diffs, dtype=np.float32)

    summary = {
        "kabupaten_kota": kab_name,
        "total_internal_seam_transects": all_pts_total,
        "before_wet_seam_transects": int(len(b_arr)),
        "after_wet_seam_transects": int(len(a_arr)),
        "before_abrupt_cutoffs_ge30cm": all_before_onesided,
        "after_abrupt_cutoffs_ge30cm": all_after_onesided,
        "cutoff_reduction_pct": (
            round(100.0 * (all_before_onesided - all_after_onesided) / all_before_onesided, 1)
            if all_before_onesided > 0
            else 100.0
        ),
        "before_seam_jump_median_m": round(float(np.median(b_arr)), 3) if len(b_arr) else 0.0,
        "after_seam_jump_median_m": round(float(np.median(a_arr)), 3) if len(a_arr) else 0.0,
        "before_seam_jump_p95_m": round(float(np.percentile(b_arr, 95)), 3) if len(b_arr) else 0.0,
        "after_seam_jump_p95_m": round(float(np.percentile(a_arr, 95)), 3) if len(a_arr) else 0.0,
        "before_seam_jump_max_m": round(float(np.max(b_arr)), 3) if len(b_arr) else 0.0,
        "after_seam_jump_max_m": round(float(np.max(a_arr)), 3) if len(a_arr) else 0.0,
        "interior_preservation_samples": int(len(int_arr)),
        "interior_median_abs_diff_m": round(float(np.median(int_arr)), 4) if len(int_arr) else 0.0,
        "interior_p95_abs_diff_m": round(float(np.percentile(int_arr, 95)), 4) if len(int_arr) else 0.0,
        "per_seam_details": seam_reports,
    }
    return summary


# ==============================================================================
# 4. END-TO-END MEMORY-SAFE TILED KABUPATEN/KOTA SEAMLESS MOSAIC ENGINE
# ==============================================================================

def build_seamless_kabkot_hazard_map(
    kabkot_name: str,
    rp: str = "rp100",
    outputs_dir: Union[str, Path] = "outputs",
    out_kabkot_root: Union[str, Path] = "outputs/Kabupaten_Kota",
    kabkot_gpkg: Union[str, Path] = "data/boundary_kabkot.gpkg",
    das_clusters_gpkg: Union[str, Path] = "data/das_clusters/sumbar_das_cluster.gpkg",
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
    rivers_gpkg: Optional[Union[str, Path]] = "data/rivers.gpkg",
    dem_path: Optional[Union[str, Path]] = None,
    target_crs: str = "EPSG:32747",
    res_m: float = 10.0,
    use_raw_input: bool = False,
    seam_mode: str = "physics_anchored",  # "physics_anchored" | "harmonic_wse" | "none"
    base_model_dir: Union[str, Path] = "models_sfincs_standalone",
    corridor_width_m: float = 300.0,
    diff_scale_m: float = 120.0,
    max_seam_slope_deg: float = 5.0,
    hmin: float = 0.15,
    island_mmu_ha: float = 1.00,
    hole_mmu_ha: float = 1.00,
    hillslope_mmu_ha: float = 1.00,
    min_hole_ha: float = 0.09,
    bridge_radius: int = 3,
    smooth_sigma: float = 1.0,
    max_ext_dist_m: Optional[float] = None,
    max_slope_deg: float = 8.0,
    steep_cliff_deg: float = 15.0,
    hillslope_slope_deg: float = 5.0,
    max_wse_jump_m: float = 1.0,
    classification_method: str = "depth",
    low_thresh: float = 0.76,
    high_thresh: float = 1.50,
    tile_size: int = 2048,
    build_overviews: bool = True,
    save_naive_baseline: bool = False,
    preloaded_boundary: Optional[Tuple[str, Any, gpd.GeoDataFrame]] = None,
    explicit_out_dir: Optional[Union[str, Path]] = None,
    overview_factors: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """
    Generates seamless, COG-ready 1:50,000 (10 m) flood hazard rasters for a single
    Kabupaten/Kota (or dissolved Province when `preloaded_boundary` is supplied) by
    compositing all intersecting DAS outputs onto a canonical snapped grid,
    reconciling internal DAS seams strictly in WSE space inside the narrow seam
    corridor (`d_seam <= corridor_width_m`), preserving 100% of authoritative per-DAS
    interior pixels (`0.000 m` interior drift!), deriving Flood Hazard Classes & FHI
    once, and outputting `seam_qa.json` + `survey_validation.json`.
    """
    if preloaded_boundary is not None:
        canonical_name, kab_geom, kab_gdf = preloaded_boundary
    else:
        canonical_name, kab_geom, kab_gdf = load_kabkot_geometry(
            kabkot_name=kabkot_name,
            kabkot_gpkg=kabkot_gpkg,
            target_crs=target_crs,
        )
    slug = slugify_kabkot(canonical_name)
    rp_tag = _format_output_rp(rp)
    prefix = f"{slug}_{rp_tag}"

    out_dir = Path(explicit_out_dir) if explicit_out_dir is not None else (Path(out_kabkot_root) / slug / rp)
    out_dir.mkdir(parents=True, exist_ok=True)

    clusters, internal_seams = discover_intersecting_das(
        kab_geom=kab_geom,
        das_clusters_gpkg=das_clusters_gpkg,
        outputs_dir=outputs_dir,
        rp=rp,
        target_crs=target_crs,
        use_raw_input=use_raw_input,
    )
    resolved_dem = _find_elevation_dem_path(str(dem_path) if dem_path else None)

    # Optional provincial continuous WSE guide for flat coastal seams
    prov_guide = None
    effective_seam_mode = seam_mode
    if seam_mode == "physics_anchored":
        prov_guide = load_provincial_guide_arrays(rp=rp, base_model_dir=base_model_dir, hmin=hmin)
        if prov_guide is None:
            print(f"[{canonical_name}] Note: SUMBAR_ALL_{rp} not found; falling back cleanly to 'harmonic_wse'.")
            effective_seam_mode = "harmonic_wse"

    # Canonical 10 m-snapped grid strictly bounding the Kabupaten/Kota (+ small 50 m margin for clean edge)
    dst_transform, full_w, full_h, dst_bounds = snap_bounds_to_grid(
        kab_geom.bounds, res_m=res_m, pad_m=50.0
    )

    # Load ancillary vectors (lakes & rivers) once, clipped to Kabupaten + context buffer
    ctx_bbox = (dst_bounds[0] - 1000.0, dst_bounds[1] - 1000.0, dst_bounds[2] + 1000.0, dst_bounds[3] + 1000.0)
    lake_gdf = None
    if lake_gpkg and Path(lake_gpkg).exists():
        lg = gpd.read_file(lake_gpkg)
        if not lg.empty:
            if str(lg.crs) != str(target_crs):
                lg = lg.to_crs(target_crs)
            lake_gdf = lg.cx[ctx_bbox[0] : ctx_bbox[2], ctx_bbox[1] : ctx_bbox[3]].copy()

    rivers_gdf = None
    if rivers_gpkg and Path(rivers_gpkg).exists():
        rg = gpd.read_file(rivers_gpkg)
        if not rg.empty:
            if str(rg.crs) != str(target_crs):
                rg = rg.to_crs(target_crs)
            rivers_gdf = rg.cx[ctx_bbox[0] : ctx_bbox[2], ctx_bbox[1] : ctx_bbox[3]].copy()

    # Build seam geometry union (buffered by 0.6 * res_m so rasterization is continuous 1-2 px line)
    seam_shapes = [
        (s_geom.buffer(0.6 * float(res_m)), 1)
        for (_, _, s_geom) in internal_seams
        if s_geom is not None and not s_geom.is_empty
    ]
    kab_shapes = [(kab_geom, 1)]

    # Auto-detect authoritative max_ext_dist_m from source DAS tags when use_raw_input=True
    if max_ext_dist_m is None:
        detected_ext = []
        for c in clusters:
            rf = c.get("ref_tif")
            if rf and Path(rf).exists():
                with rasterio.open(rf) as _rs:
                    tag_v = _rs.tags().get("max_ext_dist_m")
                    if tag_v is not None:
                        try:
                            detected_ext.append(float(tag_v))
                        except ValueError:
                            pass
        max_ext_dist_m = float(np.median(detected_ext)) if detected_ext else 40.0

    # Halo must exceed corridor_width_m + hydrostatic refinement margin so tiles stitch with zero tile seams!
    halo_m = max(float(corridor_width_m) + 240.0, float(max_ext_dist_m) + 150.0)
    halo_px = max(64, min(128, int(math.ceil(halo_m / float(res_m)))))

    depth_tif = out_dir / f"{prefix}_Flood_Depth.tif"
    hazard_tif = out_dir / f"{prefix}_FloodHazard_Classes.tif"
    fhi_tif = out_dir / f"{prefix}_FloodHazard_Index.tif"
    naive_tif = (out_dir / f"{prefix}_Flood_Depth_naive_baseline.tif") if save_naive_baseline else None

    common_profile = {
        "driver": "GTiff",
        "height": full_h,
        "width": full_w,
        "count": 1,
        "crs": target_crs,
        "transform": dst_transform,
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
        "compress": "lzw",
        "BIGTIFF": "IF_SAFER",
    }
    depth_prof = {**common_profile, "dtype": "float32", "nodata": np.nan}
    fhi_prof = {**common_profile, "dtype": "float32", "nodata": np.nan}
    class_prof = {**common_profile, "dtype": "uint8", "nodata": 0}

    px_area_m2 = float(res_m) * float(res_m)
    eff_island_sieve_px = int(round((float(island_mmu_ha) * 10000.0) / px_area_m2)) if island_mmu_ha > 0 else 0
    struct_4 = ndimage.generate_binary_structure(2, 1)

    n_rows = math.ceil(full_h / tile_size)
    n_cols = math.ceil(full_w / tile_size)
    total_tiles = n_rows * n_cols

    das_list_str = ", ".join([f"{c['das_id']}({c['pct_in_kab']:.1f}%)" for c in clusters])
    t_start = time.perf_counter()
    print(
        f"[{canonical_name}][{rp}] Seamless 1:50,000 ({res_m:.0f}m) mosaic | "
        f"{full_w:,} x {full_h:,} px ({total_tiles} tiles, halo={halo_px}px) | "
        f"mode={effective_seam_mode}, W={corridor_width_m:.0f}m | "
        f"{len(clusters)} DAS: {das_list_str} | {len(internal_seams)} internal seam(s)",
        flush=True,
    )

    # Open all source DAS rasters and continuous FABDEM via context managers
    src_handles = []
    ref_handles = []
    total_seam_stats = {"seam_px": 0, "solved_px": 0, "cracks_closed_px": 0, "prov_guided_px": 0}
    class_counts = np.zeros(4, dtype=np.int64)
    depth_sum = 0.0
    depth_max = 0.0
    wet_px_total = 0
    last_meta_px = {"hole_mmu_px": 0, "island_mmu_px": eff_island_sieve_px, "min_hole_px": 0}

    try:
        for c in clusters:
            src_handles.append((c, rasterio.open(c["src_tif"])))
            if save_naive_baseline:
                ref_handles.append((c, rasterio.open(c["ref_tif"] or c["src_tif"])))

        with (
            rasterio.open(resolved_dem) as dem_src,
            rasterio.open(depth_tif, "w", **depth_prof) as dst_depth,
            rasterio.open(hazard_tif, "w", **class_prof) as dst_cls,
            rasterio.open(fhi_tif, "w", **fhi_prof) as dst_fhi,
        ):
            dst_cls.write_colormap(1, PERKA_COLORMAP_RGBA)
            dst_naive = rasterio.open(naive_tif, "w", **depth_prof) if naive_tif is not None else None
            dem_src_nodata = dem_src.nodata

            try:
                tile_counter = 0
                for r_idx in range(n_rows):
                    row0 = r_idx * tile_size
                    row1 = min(full_h, row0 + tile_size)
                    pad_r0 = max(0, row0 - halo_px)
                    pad_r1 = min(full_h, row1 + halo_px)

                    for c_idx in range(n_cols):
                        tile_counter += 1
                        col0 = c_idx * tile_size
                        col1 = min(full_w, col0 + tile_size)
                        pad_c0 = max(0, col0 - halo_px)
                        pad_c1 = min(full_w, col1 + halo_px)

                        out_win = Window(col0, row0, col1 - col0, row1 - row0)
                        pad_win = Window(pad_c0, pad_r0, pad_c1 - pad_c0, pad_r1 - pad_r0)
                        pad_h, pad_w = int(pad_win.height), int(pad_win.width)
                        pad_tr = rasterio.windows.transform(pad_win, dst_transform)

                        sl_r0 = row0 - pad_r0
                        sl_r1 = sl_r0 + (row1 - row0)
                        sl_c0 = col0 - pad_c0
                        sl_c1 = sl_c0 + (col1 - col0)

                        # Tile bounding box in target_crs
                        tx0, ty1 = rasterio.transform.xy(pad_tr, 0, 0, offset="ul")
                        tx1, ty0 = rasterio.transform.xy(pad_tr, pad_h, pad_w, offset="ul")
                        tile_poly = shapely.box(min(tx0, tx1), min(ty0, ty1), max(tx0, tx1), max(ty0, ty1))

                        # Fast skip if tile doesn't intersect Kabupaten/Kota at all
                        if not kab_geom.intersects(tile_poly):
                            empty_f = np.full((row1 - row0, col1 - col0), np.nan, dtype=np.float32)
                            empty_u = np.zeros((row1 - row0, col1 - col0), dtype=np.uint8)
                            dst_depth.write(empty_f, 1, window=out_win)
                            dst_cls.write(empty_u, 1, window=out_win)
                            dst_fhi.write(empty_f, 1, window=out_win)
                            if dst_naive is not None:
                                dst_naive.write(empty_f, 1, window=out_win)
                            continue

                        # 1. Read continuous bare-earth FABDEM onto canonical 10 m padded tile
                        vrt_dem_opts = {
                            "crs": target_crs,
                            "transform": pad_tr,
                            "width": pad_w,
                            "height": pad_h,
                            "resampling": Resampling.bilinear,
                            "nodata": -9999.0,
                        }
                        if dem_src_nodata is not None:
                            vrt_dem_opts["src_nodata"] = dem_src_nodata
                        with WarpedVRT(dem_src, **vrt_dem_opts) as vdem:
                            dem_blk = vdem.read(1).astype(np.float32)
                        dem_blk = fill_coastal_nodata_block(dem_blk, src_nodata=-9999.0)
                        dem_tile = sanitize_dem_array(dem_blk, nodata=-9999.0)

                        # 2. Composite intersecting per-DAS depth rasters onto the snapped grid
                        sum_d = np.zeros((pad_h, pad_w), dtype=np.float32)
                        cnt_d = np.zeros((pad_h, pad_w), dtype=np.uint8)
                        for c_info, s_handle in src_handles:
                            if not c_info["geometry"].intersects(tile_poly):
                                continue
                            with WarpedVRT(
                                s_handle,
                                crs=target_crs,
                                transform=pad_tr,
                                width=pad_w,
                                height=pad_h,
                                resampling=Resampling.nearest,
                                nodata=np.nan,
                            ) as v_das:
                                arr = v_das.read(1).astype(np.float32)
                            valid_w = np.isfinite(arr) & (arr >= float(hmin))
                            if np.any(valid_w):
                                sum_d[valid_w] += arr[valid_w]
                                cnt_d[valid_w] += 1

                        with np.errstate(divide="ignore", invalid="ignore"):
                            raw_mosaic = np.where(cnt_d > 0, sum_d / np.maximum(cnt_d, 1), np.nan).astype(np.float32)

                        # Optional naive baseline mosaic (from finalized per-DAS Depth rasters, clipped to Kab)
                        kab_mask_pad = rasterio.features.rasterize(
                            kab_shapes, out_shape=(pad_h, pad_w), transform=pad_tr, fill=0, dtype="uint8"
                        ).astype(bool)

                        if dst_naive is not None:
                            n_sum = np.zeros((pad_h, pad_w), dtype=np.float32)
                            n_cnt = np.zeros((pad_h, pad_w), dtype=np.uint8)
                            for c_info, r_handle in ref_handles:
                                if not c_info["geometry"].intersects(tile_poly):
                                    continue
                                with WarpedVRT(
                                    r_handle,
                                    crs=target_crs,
                                    transform=pad_tr,
                                    width=pad_w,
                                    height=pad_h,
                                    resampling=Resampling.nearest,
                                    nodata=np.nan,
                                ) as v_ref:
                                    r_arr = v_ref.read(1).astype(np.float32)
                                rv = np.isfinite(r_arr) & (r_arr >= float(hmin))
                                if np.any(rv):
                                    n_sum[rv] += r_arr[rv]
                                    n_cnt[rv] += 1
                            with np.errstate(divide="ignore", invalid="ignore"):
                                naive_pad = np.where((n_cnt > 0) & kab_mask_pad, n_sum / np.maximum(n_cnt, 1), np.nan).astype(np.float32)
                            dst_naive.write(naive_pad[sl_r0:sl_r1, sl_c0:sl_c1], 1, window=out_win)

                        # Permanent lake mask on padded tile (exclude lakes strictly!)
                        lake_mask_pad = None
                        if lake_gdf is not None and not lake_gdf.empty:
                            lk_sub = lake_gdf.cx[min(tx0, tx1) : max(tx0, tx1), min(ty0, ty1) : max(ty0, ty1)]
                            if not lk_sub.empty:
                                lk_shapes = [(g, 1) for g in lk_sub.geometry if g is not None and g.is_valid and not g.is_empty]
                                if lk_shapes:
                                    lake_mask_pad = rasterio.features.rasterize(
                                        lk_shapes, out_shape=(pad_h, pad_w), transform=pad_tr, fill=0, dtype="uint8"
                                    ).astype(bool)
                                    raw_mosaic = np.where(lake_mask_pad, np.nan, raw_mosaic).astype(np.float32)

                        # 3. Screened Harmonic WSE Seam Reconciliation (strictly on tiles with internal seams)
                        seam_corridor_changed = False
                        seam_line_mask = None
                        if effective_seam_mode != "none" and seam_shapes and np.any(np.isfinite(raw_mosaic)):
                            seam_line_mask = rasterio.features.rasterize(
                                seam_shapes, out_shape=(pad_h, pad_w), transform=pad_tr, fill=0, dtype="uint8"
                            ).astype(bool)

                            if np.any(seam_line_mask):
                                # River shield mask for narrow valley seam crossings
                                riv_mask_pad = None
                                if rivers_gdf is not None and not rivers_gdf.empty:
                                    rv_sub = rivers_gdf.cx[min(tx0, tx1) : max(tx0, tx1), min(ty0, ty1) : max(ty0, ty1)]
                                    if not rv_sub.empty:
                                        rv_shapes = [(g.buffer(30.0), 1) for g in rv_sub.geometry if g is not None and not g.is_empty]
                                        if rv_shapes:
                                            riv_mask_pad = rasterio.features.rasterize(
                                                rv_shapes, out_shape=(pad_h, pad_w), transform=pad_tr, fill=0, dtype="uint8"
                                            ).astype(bool)

                                # Optional provincial SUMBAR_ALL downscaled WSE tile
                                prov_zs_tile = None
                                if effective_seam_mode == "physics_anchored" and prov_guide is not None:
                                    zs_pw, zs_pa, zs_ptr, zs_pcrs = prov_guide
                                    prov_d_raw, _ = downscale_zsmax_tile(
                                        zs_wet=zs_pw,
                                        zs_transform=zs_ptr,
                                        zs_crs=zs_pcrs,
                                        dem_tile=dem_tile,
                                        dep_nodata=None,
                                        tile_transform=pad_tr,
                                        tile_crs=target_crs,
                                        hmin=hmin,
                                        reproj_method="bilinear",
                                        max_wse_jump_m=max_wse_jump_m,
                                        zs_active=zs_pa,
                                    )
                                    prov_zs_tile = np.where(
                                        np.isfinite(prov_d_raw) & (prov_d_raw >= float(hmin)),
                                        dem_tile + prov_d_raw,
                                        np.nan,
                                    ).astype(np.float32)

                                raw_mosaic, st = reconcile_seam_wse_tile(
                                    raw_depth=raw_mosaic,
                                    dem_clean=dem_tile,
                                    seam_line_mask=seam_line_mask,
                                    px_w=res_m,
                                    px_h=res_m,
                                    hmin=hmin,
                                    corridor_width_m=corridor_width_m,
                                    diff_scale_m=diff_scale_m,
                                    max_seam_slope_deg=max_seam_slope_deg,
                                    river_corridor_mask=riv_mask_pad,
                                    prov_zs_tile=prov_zs_tile,
                                    max_wse_jump_m=max_wse_jump_m,
                                )
                                for k in total_seam_stats:
                                    total_seam_stats[k] += st.get(k, 0)
                                seam_corridor_changed = (st.get("solved_px", 0) > 0) or (st.get("cracks_closed_px", 0) > 0)

                        # 4. Refinement Stage:
                        #    - Authoritative surgical mode (`use_raw_input=False`, default):
                        #      Input per-DAS `*_Flood_Depth.tif` rasters are ALREADY hydrostatically
                        #      refined on their exact burned `dep_subgrid.tif` (`v2.2`), so we preserve
                        #      100.0% of interior pixels untouched (`0.000 m` drift!) and apply gentle
                        #      normalized anti-aliasing + pinhole cleanup ONLY inside the modified seam
                        #      corridor (`dist_seam_m <= corridor_width_m + 30 m`)!
                        #    - Full raw re-refinement mode (`use_raw_input=True`):
                        #      Runs `refine_flood_depth_tile` globally with exact detected `max_ext_dist_m`.
                        if use_raw_input:
                            if np.any(np.isfinite(raw_mosaic)):
                                refined_pad, last_meta_px = refine_flood_depth_tile(
                                    raw_depth=raw_mosaic,
                                    dem=dem_tile,
                                    px_w=res_m,
                                    px_h=res_m,
                                    transform=pad_tr,
                                    raster_crs=target_crs,
                                    hmin=hmin,
                                    island_mmu_ha=island_mmu_ha,
                                    hole_mmu_ha=hole_mmu_ha,
                                    min_hole_ha=min_hole_ha,
                                    bridge_radius=bridge_radius,
                                    smooth_sigma=smooth_sigma,
                                    h_connect=hmin,
                                    freeboard_m=0.0,
                                    max_ext_dist_m=float(max_ext_dist_m),
                                    max_ext_slope_deg=5.0,
                                    max_slope_deg=max_slope_deg,
                                    steep_cliff_deg=steep_cliff_deg,
                                    hillslope_mmu_ha=hillslope_mmu_ha,
                                    hillslope_slope_deg=hillslope_slope_deg,
                                    rivers_gdf=rivers_gdf,
                                )
                            else:
                                refined_pad = np.full((pad_h, pad_w), np.nan, dtype=np.float32)
                        else:
                            refined_pad = raw_mosaic.copy()
                            if seam_corridor_changed and seam_line_mask is not None and smooth_sigma >= 0.5:
                                # Apply boundary anti-aliasing strictly inside the blended seam corridor
                                # so outer edge contours of newly tapered floodplains are silky smooth
                                # while pixels outside `corridor_width_m + 30 m` remain bit-exact!
                                d_seam_m = ndimage.distance_transform_edt(~seam_line_mask) * float(res_m)
                                edit_zone = d_seam_m <= (float(corridor_width_m) + 30.0)
                                wet_now = np.isfinite(refined_pad) & (refined_pad >= float(hmin))
                                if np.any(wet_now & edit_zone):
                                    # Close tiny sub-DEM pinholes (< 0.09 ha) inside the seam corridor
                                    min_hole_px = max(1, int(round((float(min_hole_ha) * 10000.0) / px_area_m2)))
                                    if min_hole_px > 1:
                                        dry_now = ~wet_now
                                        lbl_d, n_d = ndimage.label(dry_now, structure=struct_4)
                                        if n_d > 0:
                                            b_lbls = (
                                                set(np.unique(lbl_d[0, :]))
                                                | set(np.unique(lbl_d[-1, :]))
                                                | set(np.unique(lbl_d[:, 0]))
                                                | set(np.unique(lbl_d[:, -1]))
                                            )
                                            b_lbls.discard(0)
                                            d_sz = ndimage.sum(dry_now, lbl_d, range(1, n_d + 1))
                                            d_lkp = np.concatenate([[0], d_sz])
                                            pinholes = (
                                                edit_zone
                                                & (d_lkp[lbl_d] < min_hole_px)
                                                & (~np.isin(lbl_d, list(b_lbls)))
                                                & (lbl_d > 0)
                                            )
                                            if np.any(pinholes):
                                                ind_p = ndimage.distance_transform_edt(~wet_now, return_distances=False, return_indices=True)
                                                refined_pad = np.where(pinholes, refined_pad[tuple(ind_p)], refined_pad).astype(np.float32)
                                                wet_now = np.isfinite(refined_pad) & (refined_pad >= float(hmin))
                                    # Normalized Gaussian depth smoothing strictly inside edit_zone
                                    d0 = np.where(wet_now, refined_pad, 0.0).astype(np.float32)
                                    w0 = wet_now.astype(np.float32)
                                    sw = ndimage.gaussian_filter(w0, sigma=float(smooth_sigma))
                                    sd = ndimage.gaussian_filter(d0, sigma=float(smooth_sigma))
                                    with np.errstate(divide="ignore", invalid="ignore"):
                                        sm_d = np.where(wet_now, sd / np.maximum(sw, 1e-5), np.nan).astype(np.float32)
                                    refined_pad = np.where(edit_zone, sm_d, refined_pad).astype(np.float32)
                                    refined_pad = np.where(
                                        np.isfinite(refined_pad) & (refined_pad >= float(hmin)), refined_pad, np.nan
                                    ).astype(np.float32)

                        # Clip strictly to Kabupaten/Kota polygon & exclude permanent lakes
                        refined_pad = np.where(kab_mask_pad, refined_pad, np.nan).astype(np.float32)
                        if lake_mask_pad is not None:
                            refined_pad = np.where(lake_mask_pad, np.nan, refined_pad).astype(np.float32)

                        # Re-sieve clipped edge slivers < 1.00 ha (consistent with flood_core.py L1289-1295)
                        if eff_island_sieve_px > 1 and np.any(np.isfinite(refined_pad)):
                            wet_c = np.isfinite(refined_pad) & (refined_pad >= float(hmin))
                            lbl_c, n_c = ndimage.label(wet_c, structure=struct_4)
                            if n_c > 0:
                                sz_c = ndimage.sum(wet_c, lbl_c, range(1, n_c + 1))
                                lkp_c = np.concatenate([[0], sz_c])
                                refined_pad = np.where(
                                    wet_c & (lkp_c[lbl_c] >= eff_island_sieve_px), refined_pad, np.nan
                                ).astype(np.float32)

                        refined_tile = refined_pad[sl_r0:sl_r1, sl_c0:sl_c1]

                        # 5. Flood Hazard Classification (Kelas Bahaya Banjir) & Continuous FHI (derived ONCE!)
                        cls_tile, fhi_tile = classify_depth_array(
                            depth=refined_tile,
                            hmin=hmin,
                            low_thresh=low_thresh,
                            high_thresh=high_thresh,
                            method=classification_method,
                        )
                        fhi_tile = np.where(
                            np.isfinite(refined_tile) & (refined_tile >= float(hmin)), fhi_tile, np.nan
                        ).astype(np.float32)

                        dst_depth.write(refined_tile, 1, window=out_win)
                        dst_cls.write(cls_tile, 1, window=out_win)
                        dst_fhi.write(fhi_tile, 1, window=out_win)

                        if tile_counter % 4 == 0 or tile_counter == total_tiles:
                            print(
                                f"  [{canonical_name}] tile {tile_counter}/{total_tiles} done "
                                f"({time.perf_counter() - t_start:.1f}s | PDE solved={total_seam_stats['solved_px']:,} px)",
                                flush=True,
                            )

                        # Accumulate summary stats
                        for c_val in (0, 1, 2, 3):
                            class_counts[c_val] += int(np.sum(cls_tile == c_val))
                        w_fin = np.isfinite(refined_tile) & (refined_tile >= float(hmin))
                        if np.any(w_fin):
                            w_vals = refined_tile[w_fin]
                            wet_px_total += int(w_vals.size)
                            depth_sum += float(np.sum(w_vals))
                            depth_max = max(depth_max, float(np.max(w_vals)))

                    gc.collect()

                # Write rich provenance & statutory metadata tags
                scale_meta = MMU_PROFILES["1:50000"]
                dst_depth.set_band_description(
                    1, f"Seamless Physical Flood Depth {res_m:.0f}m ({canonical_name} | 1:50,000)"
                )
                dst_depth.update_tags(
                    kabupaten_kota=canonical_name,
                    scenario=rp_tag,
                    source_das_clusters=das_list_str,
                    seam_mode=effective_seam_mode,
                    seam_corridor_m=str(corridor_width_m),
                    seam_diff_scale_m=str(diff_scale_m),
                    hmin=str(hmin),
                    mmu_scale="1:50000",
                    mmu_standard=scale_meta["standard"],
                    unified_engine="v2.2_seamless_kabkot",
                )
                dst_cls.set_band_description(
                    1, f"Kelas Bahaya Banjir / Flood Hazard Level ({canonical_name} | 1:50,000)"
                )
                dst_cls.update_tags(
                    kabupaten_kota=canonical_name,
                    scenario=rp_tag,
                    standard="Kelas Bahaya Banjir (Rendah/Sedang/Tinggi)",
                    source_das_clusters=das_list_str,
                    seam_mode=effective_seam_mode,
                    hmin=str(hmin),
                    low_thresh=str(low_thresh),
                    high_thresh=str(high_thresh),
                    color_rendah=PERKA_COLOR_HEX["Rendah"],
                    color_sedang=PERKA_COLOR_HEX["Sedang"],
                    color_tinggi=PERKA_COLOR_HEX["Tinggi"],
                )
                dst_fhi.set_band_description(1, f"Fuzzy Large Flood Hazard Index 0.0-1.0 ({canonical_name})")
                dst_fhi.update_tags(
                    kabupaten_kota=canonical_name,
                    scenario=rp_tag,
                    standard="Fuzzy Large Flood Hazard Index (0.0-1.0)",
                    seam_mode=effective_seam_mode,
                    hmin=str(hmin),
                )
            finally:
                if dst_naive is not None:
                    dst_naive.close()
    finally:
        for _, hnd in src_handles:
            hnd.close()
        for _, hnd in ref_handles:
            hnd.close()

    # Build internal COG-style multi-resolution overview pyramids for instant QGIS/cloud rendering
    if build_overviews:
        ov_factors = list(overview_factors) if overview_factors else [2, 4, 8, 16, 32]
        for tif_p, ov_resamp in [
            (depth_tif, Resampling.average),
            (fhi_tif, Resampling.average),
            (hazard_tif, Resampling.nearest),
        ]:
            with rasterio.open(tif_p, "r+") as ov_ds:
                ov_ds.build_overviews(ov_factors, ov_resamp)
                ov_ds.update_tags(ns="rio_overview", resampling=ov_resamp.name)

    # Write companion QGIS .qml styles
    write_perka_hazard_qml(hazard_tif.with_suffix(".qml"), hmin=hmin)
    write_fhi_continuous_qml(fhi_tif.with_suffix(".qml"))

    # Automated Seam Continuity QA (BEFORE vs AFTER)
    seam_qa = evaluate_seam_continuity_qa(
        kab_name=canonical_name,
        kab_geom=kab_geom,
        clusters=clusters,
        internal_seams=internal_seams,
        seamless_depth_tif=depth_tif,
        dem_path=resolved_dem,
        target_crs=target_crs,
        hmin=hmin,
        corridor_width_m=corridor_width_m,
        max_seam_slope_deg=max_seam_slope_deg,
    )

    kab_area_ha = float(kab_geom.area) / 1e4
    rendah_ha = float(class_counts[1]) * px_area_m2 / 1e4
    sedang_ha = float(class_counts[2]) * px_area_m2 / 1e4
    tinggi_ha = float(class_counts[3]) * px_area_m2 / 1e4
    total_flood_ha = rendah_ha + sedang_ha + tinggi_ha

    seam_qa["mode"] = effective_seam_mode
    seam_qa["corridor_width_m"] = corridor_width_m
    seam_qa["diff_scale_m"] = diff_scale_m
    seam_qa["source_das_clusters"] = [
        {"das_id": c["das_id"], "area_in_kab_ha": c["area_in_kab_ha"], "pct_in_kab": c["pct_in_kab"]}
        for c in clusters
    ]
    seam_qa["pde_solver_stats"] = total_seam_stats
    seam_qa["hazard_summary"] = {
        "kabupaten_area_ha": round(kab_area_ha, 2),
        "total_flooded_ha": round(total_flood_ha, 2),
        "flooded_pct_of_kab": round(100.0 * total_flood_ha / max(kab_area_ha, 1.0), 2),
        "rendah_ha": round(rendah_ha, 2),
        "sedang_ha": round(sedang_ha, 2),
        "tinggi_ha": round(tinggi_ha, 2),
        "mean_depth_m": round(depth_sum / max(wet_px_total, 1), 3) if wet_px_total else 0.0,
        "max_depth_m": round(depth_max, 3),
    }

    seam_qa_path = out_dir / "seam_qa.json"
    seam_qa_path.write_text(json.dumps(seam_qa, indent=2), encoding="utf-8")

    # QField ground-truth survey validation clipped to this Kabupaten/Kota
    temp_kab_gpkg = out_dir / f"_{slug}_boundary_tmp.gpkg"
    survey_val_path = out_dir / "survey_validation.json"
    try:
        kab_gdf.to_file(temp_kab_gpkg, driver="GPKG")
        validate_flood_map(
            depth_tif=str(depth_tif),
            das_geom_gpkg=str(temp_kab_gpkg),
            das_id=None,
            hmin=hmin,
            out_json=str(survey_val_path),
        )
    finally:
        if temp_kab_gpkg.exists():
            temp_kab_gpkg.unlink()

    print(
        f"[OK] {canonical_name} ({rp_tag}) complete | Flooded: {total_flood_ha:,.1f} ha "
        f"({seam_qa['hazard_summary']['flooded_pct_of_kab']:.1f}%) | "
        f"Seam cutoffs (>=30cm): {seam_qa['before_abrupt_cutoffs_ge30cm']} -> {seam_qa['after_abrupt_cutoffs_ge30cm']} "
        f"| Seam jump median: {seam_qa['before_seam_jump_median_m']:.2f}m -> {seam_qa['after_seam_jump_median_m']:.2f}m"
    )

    return {
        "kabupaten_kota": canonical_name,
        "depth_tif": str(depth_tif),
        "hazard_tif": str(hazard_tif),
        "fhi_tif": str(fhi_tif),
        "naive_baseline_tif": str(naive_tif) if naive_tif else None,
        "seam_qa_json": str(seam_qa_path),
        "survey_validation_json": str(survey_val_path),
        "seam_qa": seam_qa,
    }


def load_provincial_geometry(
    province_name: str = "Sumatera Barat",
    boundary_gpkg: Union[str, Path] = "data/boundary_kabkot.gpkg",
    target_crs: str = "EPSG:32747",
    filter_col: Optional[str] = "WADMKK",
) -> Tuple[str, Any, gpd.GeoDataFrame]:
    """
    Dissolves all valid administrative polygons in `boundary_gpkg` into a single
    clean provincial polygon in `target_crs` (filtering NaN sliver features automatically).
    Portable across all 38 Indonesian provinces.
    """
    gdf = gpd.read_file(boundary_gpkg)
    if filter_col and filter_col in gdf.columns:
        valid = gdf[gdf[filter_col].notna()].copy()
        if not valid.empty:
            gdf = valid
    if str(gdf.crs) != str(target_crs):
        gdf = gdf.to_crs(target_crs)
    geoms = [g.buffer(0) for g in gdf.geometry if g is not None and not g.is_empty]
    if not geoms:
        raise ValueError(f"No valid geometries found in {boundary_gpkg}")
    prov_geom = shapely.unary_union(geoms).buffer(0)
    prov_gdf = gpd.GeoDataFrame(
        [{"WADMPR": province_name, "geometry": prov_geom}],
        crs=target_crs,
    )
    return province_name, prov_geom, prov_gdf


def build_seamless_provincial_hazard_map(
    province_name: str = "Sumatera Barat",
    rp: str = "rp100",
    outputs_dir: Union[str, Path] = "outputs",
    out_prov_root: Union[str, Path] = "outputs/Provinsi",
    boundary_gpkg: Union[str, Path] = "data/boundary_kabkot.gpkg",
    das_clusters_gpkg: Union[str, Path] = "data/das_clusters/sumbar_das_cluster.gpkg",
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
    rivers_gpkg: Optional[Union[str, Path]] = "data/rivers.gpkg",
    dem_path: Optional[Union[str, Path]] = None,
    target_crs: str = "EPSG:32747",
    res_m: float = 10.0,
    use_raw_input: bool = False,
    seam_mode: str = "physics_anchored",
    base_model_dir: Union[str, Path] = "models_sfincs_standalone",
    corridor_width_m: float = 300.0,
    diff_scale_m: float = 120.0,
    max_seam_slope_deg: float = 5.0,
    hmin: float = 0.15,
    island_mmu_ha: float = 1.00,
    hole_mmu_ha: float = 1.00,
    hillslope_mmu_ha: float = 1.00,
    min_hole_ha: float = 0.09,
    bridge_radius: int = 3,
    smooth_sigma: float = 1.0,
    max_ext_dist_m: Optional[float] = None,
    max_slope_deg: float = 8.0,
    steep_cliff_deg: float = 15.0,
    hillslope_slope_deg: float = 5.0,
    max_wse_jump_m: float = 1.0,
    classification_method: str = "depth",
    low_thresh: float = 0.76,
    high_thresh: float = 1.50,
    tile_size: int = 2048,
    build_overviews: bool = True,
    save_naive_baseline: bool = False,
) -> Dict[str, Any]:
    """
    Generates a unified, memory-safe, COG-ready seamless provincial flood hazard map
    by reconciling ALL intersecting per-DAS cluster outputs across an entire Indonesian
    province onto a single canonical master grid (`outputs/Provinsi/<rp>/`).
    """
    prov_name, prov_geom, prov_gdf = load_provincial_geometry(
        province_name=province_name,
        boundary_gpkg=boundary_gpkg,
        target_crs=target_crs,
    )
    out_dir = Path(out_prov_root) / rp
    ov_factors = [2, 4, 8, 16, 32, 64] if float(res_m) <= 15.0 else [2, 4, 8, 16, 32]
    res = build_seamless_kabkot_hazard_map(
        kabkot_name=prov_name,
        rp=rp,
        outputs_dir=outputs_dir,
        out_kabkot_root=out_prov_root,
        kabkot_gpkg=boundary_gpkg,
        das_clusters_gpkg=das_clusters_gpkg,
        lake_gpkg=lake_gpkg,
        rivers_gpkg=rivers_gpkg,
        dem_path=dem_path,
        target_crs=target_crs,
        res_m=res_m,
        use_raw_input=use_raw_input,
        seam_mode=seam_mode,
        base_model_dir=base_model_dir,
        corridor_width_m=corridor_width_m,
        diff_scale_m=diff_scale_m,
        max_seam_slope_deg=max_seam_slope_deg,
        hmin=hmin,
        island_mmu_ha=island_mmu_ha,
        hole_mmu_ha=hole_mmu_ha,
        hillslope_mmu_ha=hillslope_mmu_ha,
        min_hole_ha=min_hole_ha,
        bridge_radius=bridge_radius,
        smooth_sigma=smooth_sigma,
        max_ext_dist_m=max_ext_dist_m,
        max_slope_deg=max_slope_deg,
        steep_cliff_deg=steep_cliff_deg,
        hillslope_slope_deg=hillslope_slope_deg,
        max_wse_jump_m=max_wse_jump_m,
        classification_method=classification_method,
        low_thresh=low_thresh,
        high_thresh=high_thresh,
        tile_size=tile_size,
        build_overviews=build_overviews,
        save_naive_baseline=save_naive_baseline,
        preloaded_boundary=(prov_name, prov_geom, prov_gdf),
        explicit_out_dir=out_dir,
        overview_factors=ov_factors,
    )
    res["province_name"] = prov_name
    return res


# ==============================================================================
# 5. SEAMLESS KABUPATEN/KOTA FLOOD WAVE PROPAGATION ANIMATION (GIF)
# ==============================================================================

def _open_sfincs_timeseries_handle(
    model_dir: Union[str, Path],
    crop_bounds: Optional[Tuple[float, float, float, float]] = None,
    crop_crs: Optional[Any] = None,
    crop_pad_cells: int = 4,
) -> Dict[str, Any]:
    """
    Opens a completed SFINCS `sfincs_map.nc` safely using `decode_times=False`
    (preventing cftime/pandas OverflowError on NetCDF fill values like 9.97e36 in
    `timemax`, e.g. `DAS_114_rp100`), returning lightweight static metadata and an
    open lazy `xarray.Dataset` handle so only one 2D hourly slice is read at a time.

    When `crop_bounds` & `crop_crs` are supplied, pre-computes the exact sub-window
    intersecting the target Kabupaten/Kota so NetCDF reads and warps skip 90%+ of
    irrelevant pixels on giant clusters (e.g., DAS_107, DAS_113, SUMBAR_ALL).
    """
    m_dir = Path(model_dir)
    map_nc = m_dir / "sfincs_map.nc"
    if not map_nc.exists():
        raise FileNotFoundError(f"SFINCS time-series file not found: {map_nc}")

    ds = xr.open_dataset(map_nc, decode_times=False)
    try:
        y_vals = ds["y"].values
        x_vals = ds["x"].values
        flip_y = bool(
            (y_vals.ndim == 2 and y_vals.shape[0] > 1 and y_vals[1, 0] > y_vals[0, 0])
            or (y_vals.ndim == 1 and len(y_vals) > 1 and y_vals[1] > y_vals[0])
        )

        # Prefer authoritative transform + CRS from gis/dep.tif when available
        dep_gis = m_dir / "gis" / "dep.tif"
        if dep_gis.exists():
            with rasterio.open(dep_gis) as gsrc:
                tr = gsrc.transform
                crs = gsrc.crs
        else:
            # Fallback: infer north-up affine transform from x/y cell centers + crs attr
            dx = abs(float(x_vals[0, 1] - x_vals[0, 0])) if x_vals.ndim == 2 else abs(float(x_vals[1] - x_vals[0]))
            dy = abs(float(y_vals[1, 0] - y_vals[0, 0])) if y_vals.ndim == 2 else abs(float(y_vals[1] - y_vals[0]))
            x_min = float(np.nanmin(x_vals)) - 0.5 * dx
            y_max = float(np.nanmax(y_vals)) + 0.5 * dy
            tr = rasterio.Affine(dx, 0.0, x_min, 0.0, -dy, y_max)
            epsg_code = None
            if "crs" in ds.variables:
                for attr in ("epsg", "epsg_code"):
                    if attr in ds["crs"].attrs:
                        epsg_code = int(ds["crs"].attrs[attr])
                        break
            crs = f"EPSG:{epsg_code or 32747}"

        full_h, full_w = int(ds["zb"].shape[0]), int(ds["zb"].shape[1])
        r0, r1, c0, c1 = 0, full_h, 0, full_w
        if crop_bounds is not None:
            bx0, by0, bx1, by1 = crop_bounds
            if crop_crs is not None and str(crop_crs) != str(crs):
                bx0, by0, bx1, by1 = rasterio.warp.transform_bounds(crop_crs, crs, bx0, by0, bx1, by1)
            inv_tr = ~tr
            col_a, row_a = inv_tr * (bx0, by1)
            col_b, row_b = inv_tr * (bx1, by0)
            c0 = max(0, int(math.floor(min(col_a, col_b))) - int(crop_pad_cells))
            c1 = min(full_w, int(math.ceil(max(col_a, col_b))) + int(crop_pad_cells))
            r0 = max(0, int(math.floor(min(row_a, row_b))) - int(crop_pad_cells))
            r1 = min(full_h, int(math.ceil(max(row_a, row_b))) + int(crop_pad_cells))
            if r1 <= r0 or c1 <= c0:
                r0, r1, c0, c1 = 0, full_h, 0, full_w

        raw_r0, raw_r1 = (full_h - r1, full_h - r0) if flip_y else (r0, r1)
        raw_r_slice = slice(raw_r0, raw_r1)
        raw_c_slice = slice(c0, c1)
        sub_tr = tr * rasterio.Affine.translation(c0, r0)

        t_dim, y_dim, x_dim = ds["zs"].dims[0], ds["zs"].dims[1], ds["zs"].dims[2]
        zb = sanitize_dem_array(ds["zb"].isel({y_dim: raw_r_slice, x_dim: raw_c_slice}).values.astype(np.float32))
        msk = ds["msk"].isel({y_dim: raw_r_slice, x_dim: raw_c_slice}).values.astype(np.uint8)
        if flip_y:
            zb = np.flipud(zb)
            msk = np.flipud(msk)

        time_raw = np.asarray(ds["time"].values, dtype=np.float64)
        # Convert simulation seconds -> elapsed hours from t=0
        time_hours = (time_raw - time_raw[0]) / 3600.0 if len(time_raw) > 0 else np.array([0.0])

        return {
            "ds": ds,
            "zb": zb,
            "msk": msk,
            "transform": sub_tr,
            "crs": crs,
            "flip_y": flip_y,
            "n_t": int(ds["zs"].shape[0]),
            "time_hours": time_hours,
            "t_dim": t_dim,
            "y_dim": y_dim,
            "x_dim": x_dim,
            "raw_r_slice": raw_r_slice,
            "raw_c_slice": raw_c_slice,
        }
    except Exception:
        ds.close()
        raise


def _read_sfincs_frame_depth_and_wse(
    handle: Dict[str, Any],
    t_idx: int,
    hmin: float = 0.15,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Lazily reads a single cropped hourly 2D slice `zs[min(t_idx, n_t-1)]` (applying
    temporal equilibrium hold when a shorter watershed has already finished receding)
    and returns `(depth_2d, zs_wet_2d)` in north-up orientation.
    """
    t_clamped = max(0, min(int(t_idx), handle["n_t"] - 1))
    zs_2d = np.asarray(
        handle["ds"]["zs"].isel(
            {
                handle["t_dim"]: t_clamped,
                handle["y_dim"]: handle["raw_r_slice"],
                handle["x_dim"]: handle["raw_c_slice"],
            }
        ).values,
        dtype=np.float32,
    )
    if handle["flip_y"]:
        zs_2d = np.flipud(zs_2d)

    zb = handle["zb"]
    msk = handle["msk"]
    active = (msk == 1) & np.isfinite(zs_2d) & np.isfinite(zb)
    depth = np.where(active, zs_2d - zb, np.nan).astype(np.float32)
    wet = np.isfinite(depth) & (depth >= float(hmin))
    depth_wet = np.where(wet, depth, np.nan).astype(np.float32)
    zs_wet = np.where(wet, zs_2d, np.nan).astype(np.float32)
    return depth_wet, zs_wet


def create_seamless_kabkot_flood_animation(
    kabkot_name: str,
    rp: str = "rp100",
    base_model_dir: Union[str, Path] = "models_sfincs_standalone",
    out_kabkot_root: Union[str, Path] = "outputs/Kabupaten_Kota",
    kabkot_gpkg: Union[str, Path] = "data/boundary_kabkot.gpkg",
    kecamatan_gpkg: Optional[Union[str, Path]] = "data/boundary_kecamatan.gpkg",
    das_clusters_gpkg: Union[str, Path] = "data/das_clusters/sumbar_das_cluster.gpkg",
    lake_gpkg: Optional[Union[str, Path]] = "data/lake.gpkg",
    rivers_gpkg: Optional[Union[str, Path]] = "data/rivers.gpkg",
    dem_path: Optional[Union[str, Path]] = None,
    target_crs: str = "EPSG:32747",
    source_mode: str = "auto",          # "auto" | "per_das_seamless" | "provincial_clip"
    seam_mode: str = "physics_anchored",  # "physics_anchored" | "harmonic_wse" | "none"
    corridor_width_m: float = 300.0,
    diff_scale_m: float = 120.0,
    max_seam_slope_deg: float = 5.0,
    anim_max_dim: int = 900,
    fps: int = 3,
    frame_step: int = 1,
    max_hours: Optional[int] = None,
    storm_hours: int = 24,
    hmin: float = 0.15,
    vmax: float = 3.0,
    color_mode: str = "depth",          # "depth" | "bnpb"
    show_kecamatan: bool = True,
    show_das_seams: bool = False,
    use_satellite_basemap: bool = True,
    out_gif_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Renders a seamless per-Kabupaten/Kota flood-wave propagation animation (`.gif`)
    combining hourly SFINCS `sfincs_map.nc` time series across all intersecting DAS
    clusters, with:
      - Safe lazy 2D time-slice streaming (`decode_times=False`, `< 500 MB` RAM)
      - Temporal equilibrium hold across mixed recession durations (49h/61h/73h)
      - Per-frame Topography-Gated Screened Harmonic WSE seam reconciliation
        (optionally guided by `SUMBAR_ALL_<rp>` hourly frames on flat coastal seams)
      - Single-fetch cached Esri WorldImagery satellite basemap (hillshade fallback if offline)
      - Persistent `FigureCanvasAgg` offscreen renderer (never alters caller Matplotlib backend!)
      - Permanent lake masking (e.g., Danau Maninjau, Danau Singkarak), Kecamatan outlines,
        live elapsed clock `(+XXh)`, storm/recession phase indicator, and live flooded area (ha).
    """
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import BoundaryNorm, LightSource, ListedColormap, Normalize
    from matplotlib.figure import Figure
    from PIL import Image as PILImage

    t0_wall = time.perf_counter()
    canonical_name, kab_geom, kab_gdf = load_kabkot_geometry(
        kabkot_name=kabkot_name,
        kabkot_gpkg=kabkot_gpkg,
        target_crs=target_crs,
    )
    slug = slugify_kabkot(canonical_name)
    rp_tag = _format_output_rp(rp)
    out_dir = Path(out_kabkot_root) / slug / rp
    out_dir.mkdir(parents=True, exist_ok=True)
    gif_path = out_dir / (out_gif_name or f"{slug}_{rp_tag}_Flood_Animation.gif")

    # 1. Identify intersecting DAS clusters & internal seams inside Kabupaten/Kota
    das_gdf = gpd.read_file(das_clusters_gpkg)
    if str(das_gdf.crs) != str(target_crs):
        das_gdf = das_gdf.to_crs(target_crs)
    das_col = next((c for c in ["das_id", "ID_Cluster", "id_cluster", "DAS_ID"] if c in das_gdf.columns), das_gdf.columns[0])
    kab_ctx = kab_geom.buffer(600.0)

    clusters: List[Dict[str, Any]] = []
    for _, row in das_gdf.iterrows():
        g = row.geometry
        if g is None or g.is_empty:
            continue
        g_clean = g.buffer(0)
        inter_ctx = g_clean.intersection(kab_ctx)
        if inter_ctx.is_empty or inter_ctx.area < 100.0:
            continue
        did = str(row[das_col]).strip()
        if did.endswith(".0"):
            did = did[:-2]
        if not did.upper().startswith("DAS"):
            did = f"DAS_{did}"
        area_in = float(g_clean.intersection(kab_geom).area)
        pct_in = 100.0 * area_in / max(float(kab_geom.area), 1.0)
        m_dir = Path(base_model_dir) / f"{did}_{rp}"
        clusters.append(
            {
                "das_id": did,
                "pct_in_kab": round(pct_in, 2),
                "area_in_kab_ha": round(area_in / 1e4, 2),
                "geometry": g_clean,
                "model_dir": m_dir,
                "has_nc": (m_dir / "sfincs_map.nc").exists(),
            }
        )
    clusters.sort(key=lambda c: -c["area_in_kab_ha"])

    # Resolve source_mode ("per_das_seamless" vs "provincial_clip")
    prov_dir = Path(base_model_dir) / f"SUMBAR_ALL_{rp}"
    has_prov_nc = (prov_dir / "sfincs_map.nc").exists()
    all_das_have_nc = bool(clusters) and all(c["has_nc"] for c in clusters)

    if source_mode == "auto":
        eff_source_mode = "per_das_seamless" if all_das_have_nc else ("provincial_clip" if has_prov_nc else None)
    elif source_mode == "per_das_seamless":
        if not all_das_have_nc:
            missing = [c["das_id"] for c in clusters if not c["has_nc"]]
            raise FileNotFoundError(
                f"Missing sfincs_map.nc for DAS {missing} in {base_model_dir}. "
                f"Use source_mode='provincial_clip' or copy the missing DAS_{rp} folders."
            )
        eff_source_mode = "per_das_seamless"
    elif source_mode == "provincial_clip":
        if not has_prov_nc:
            raise FileNotFoundError(f"Provincial SUMBAR_ALL_{rp}/sfincs_map.nc not found in {base_model_dir}.")
        eff_source_mode = "provincial_clip"
    else:
        raise ValueError(f"Unknown source_mode='{source_mode}'. Choose 'auto', 'per_das_seamless', or 'provincial_clip'.")

    if eff_source_mode is None:
        raise FileNotFoundError(
            f"Neither complete per-DAS sfincs_map.nc nor SUMBAR_ALL_{rp}/sfincs_map.nc found in {base_model_dir}."
        )

    eff_seam_mode = seam_mode if eff_source_mode == "per_das_seamless" else "none"
    if eff_seam_mode == "physics_anchored" and not has_prov_nc:
        eff_seam_mode = "harmonic_wse"

    # Extract internal DAS-to-DAS seam geometries inside Kabupaten
    internal_seams = []
    for i in range(len(clusters)):
        for j in range(i + 1, len(clusters)):
            g1, g2 = clusters[i]["geometry"], clusters[j]["geometry"]
            if g1.distance(g2) <= 50.0:
                sh = g1.boundary.intersection(g2.boundary).intersection(kab_ctx)
                if not sh.is_empty and sh.length >= 20.0:
                    internal_seams.append((clusters[i]["das_id"], clusters[j]["das_id"], sh))

    # 2. Build canonical snapped EPSG:32747 animation grid matched to display resolution (~60-100 m)
    b0, b1, b2, b3 = kab_geom.bounds
    span_m = max(b2 - b0, b3 - b1, 1000.0)
    anim_res_m = max(40.0, float(round((span_m / max(int(anim_max_dim), 200)) / 10.0) * 10.0))
    anim_tr, anim_w, anim_h, anim_bounds = snap_bounds_to_grid(
        kab_geom.bounds, res_m=anim_res_m, pad_m=max(400.0, float(corridor_width_m))
    )
    px_area_ha = (anim_res_m * anim_res_m) / 1e4

    # Read continuous bare-earth FABDEM onto the animation grid once
    resolved_dem = _find_elevation_dem_path(str(dem_path) if dem_path else None)
    with rasterio.open(resolved_dem) as dsrc:
        vrt_opts = {
            "crs": target_crs,
            "transform": anim_tr,
            "width": anim_w,
            "height": anim_h,
            "resampling": Resampling.bilinear,
            "nodata": -9999.0,
        }
        if dsrc.nodata is not None:
            vrt_opts["src_nodata"] = dsrc.nodata
        with WarpedVRT(dsrc, **vrt_opts) as vdem:
            dem_blk = vdem.read(1).astype(np.float32)
    dem_anim = sanitize_dem_array(fill_coastal_nodata_block(dem_blk, src_nodata=-9999.0), nodata=-9999.0)

    # Static masks on animation grid
    kab_mask_anim = rasterio.features.rasterize(
        [(kab_geom, 1)], out_shape=(anim_h, anim_w), transform=anim_tr, fill=0, dtype="uint8"
    ).astype(bool)

    lake_mask_anim = np.zeros((anim_h, anim_w), dtype=bool)
    lakes_clip_gdf = None
    if lake_gpkg and Path(lake_gpkg).exists():
        lg = gpd.read_file(lake_gpkg)
        if not lg.empty:
            if str(lg.crs) != str(target_crs):
                lg = lg.to_crs(target_crs)
            lg_sub = lg[lg.intersects(kab_geom.buffer(500.0))].copy()
            if not lg_sub.empty:
                lakes_clip_gdf = lg_sub
                lk_shapes = [(g, 1) for g in lg_sub.geometry if g is not None and g.is_valid and not g.is_empty]
                if lk_shapes:
                    lake_mask_anim = rasterio.features.rasterize(
                        lk_shapes, out_shape=(anim_h, anim_w), transform=anim_tr, fill=0, dtype="uint8"
                    ).astype(bool)

    riv_mask_anim = None
    if rivers_gpkg and Path(rivers_gpkg).exists():
        rg = gpd.read_file(rivers_gpkg)
        if not rg.empty:
            if str(rg.crs) != str(target_crs):
                rg = rg.to_crs(target_crs)
            rg_sub = rg.cx[anim_bounds[0] : anim_bounds[2], anim_bounds[1] : anim_bounds[3]]
            if not rg_sub.empty:
                rv_shapes = [(g.buffer(max(30.0, 0.75 * anim_res_m)), 1) for g in rg_sub.geometry if g is not None and not g.is_empty]
                if rv_shapes:
                    riv_mask_anim = rasterio.features.rasterize(
                        rv_shapes, out_shape=(anim_h, anim_w), transform=anim_tr, fill=0, dtype="uint8"
                    ).astype(bool)

    seam_line_mask_anim = np.zeros((anim_h, anim_w), dtype=bool)
    if internal_seams:
        s_shapes = [(sg.buffer(0.65 * anim_res_m), 1) for (_, _, sg) in internal_seams]
        seam_line_mask_anim = rasterio.features.rasterize(
            s_shapes, out_shape=(anim_h, anim_w), transform=anim_tr, fill=0, dtype="uint8"
        ).astype(bool)

    # Pre-rasterize each DAS ownership mask on the animation grid (prevents out-of-basin bleed)
    das_anim_masks: Dict[str, np.ndarray] = {}
    for c in clusters:
        das_anim_masks[c["das_id"]] = rasterio.features.rasterize(
            [(c["geometry"], 1)], out_shape=(anim_h, anim_w), transform=anim_tr, fill=0, dtype="uint8"
        ).astype(bool)

    # 3. Compute fixed EPSG:3857 display grid & fetch satellite basemap ONCE!
    dst_3857_tr, w_3857, h_3857 = rasterio.warp.calculate_default_transform(
        target_crs, "EPSG:3857", anim_w, anim_h, *anim_bounds
    )
    ext_3857 = [
        dst_3857_tr.c,
        dst_3857_tr.c + dst_3857_tr.a * w_3857,
        dst_3857_tr.f + dst_3857_tr.e * h_3857,
        dst_3857_tr.f,
    ]
    kab_3857 = kab_gdf.to_crs("EPSG:3857")
    kb_3857 = kab_3857.total_bounds
    pad_x = (kb_3857[2] - kb_3857[0]) * 0.05
    pad_y = (kb_3857[3] - kb_3857[1]) * 0.05
    xlim_3857 = (kb_3857[0] - pad_x, kb_3857[2] + pad_x)
    ylim_3857 = (kb_3857[1] - pad_y, kb_3857[3] + pad_y)

    basemap_img = None
    basemap_ext = None
    if use_satellite_basemap:
        try:
            import contextily as cx
            b_img, b_ext = cx.bounds2img(
                xlim_3857[0], ylim_3857[0], xlim_3857[1], ylim_3857[1],
                ll=False, source=cx.providers.Esri.WorldImagery,
            )
            basemap_img = b_img
            basemap_ext = b_ext
        except Exception as exc:
            print(f"[{canonical_name}] Note: Satellite basemap unavailable ({exc}); using DEM hillshade backdrop.")

    # Optional Kecamatan overlay clipped to Kabupaten/Kota
    kec_3857 = None
    if show_kecamatan and kecamatan_gpkg and Path(kecamatan_gpkg).exists():
        try:
            kg = gpd.read_file(kecamatan_gpkg)
            if str(kg.crs) != str(target_crs):
                kg = kg.to_crs(target_crs)
            if "WADMKK" in kg.columns:
                kg_sub = kg[kg["WADMKK"].astype(str).str.strip().str.lower() == canonical_name.lower()].copy()
            else:
                kg_sub = kg[kg.intersects(kab_geom)].copy()
            if not kg_sub.empty:
                kec_3857 = kg_sub.to_crs("EPSG:3857")
        except Exception:
            kec_3857 = None

    lakes_3857 = lakes_clip_gdf.to_crs("EPSG:3857") if lakes_clip_gdf is not None else None
    seams_3857 = (
        gpd.GeoSeries([sg.intersection(kab_geom) for (_, _, sg) in internal_seams if not sg.intersection(kab_geom).is_empty], crs=target_crs).to_crs("EPSG:3857")
        if (show_das_seams and internal_seams)
        else None
    )

    # 4. Open NetCDF handles lazily (cropped to Kabupaten bbox + streaming 1 frame at a time!)
    crop_pad_m = max(1000.0, float(corridor_width_m) * 2.0)
    nc_crop_bounds = (
        anim_bounds[0] - crop_pad_m,
        anim_bounds[1] - crop_pad_m,
        anim_bounds[2] + crop_pad_m,
        anim_bounds[3] + crop_pad_m,
    )
    das_handles: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    prov_handle: Optional[Dict[str, Any]] = None
    try:
        if eff_source_mode == "per_das_seamless":
            for c in clusters:
                das_handles.append(
                    (c, _open_sfincs_timeseries_handle(c["model_dir"], crop_bounds=nc_crop_bounds, crop_crs=target_crs))
                )
            if eff_seam_mode == "physics_anchored" and has_prov_nc:
                prov_handle = _open_sfincs_timeseries_handle(prov_dir, crop_bounds=nc_crop_bounds, crop_crs=target_crs)
            max_n_t = max(hnd["n_t"] for _, hnd in das_handles)
            ref_hours = max((hnd["time_hours"] for _, hnd in das_handles), key=len)
        else:
            prov_handle = _open_sfincs_timeseries_handle(prov_dir, crop_bounds=nc_crop_bounds, crop_crs=target_crs)
            max_n_t = prov_handle["n_t"]
            ref_hours = prov_handle["time_hours"]

        if max_hours is not None:
            valid_t_indices = [i for i, hr in enumerate(ref_hours) if hr <= float(max_hours) + 1e-6]
            n_total_steps = len(valid_t_indices)
        else:
            n_total_steps = max_n_t

        frame_indices = list(range(0, n_total_steps, max(1, int(frame_step))))
        if (n_total_steps - 1) not in frame_indices:
            frame_indices.append(n_total_steps - 1)

        das_summary = ", ".join([f"{c['das_id']}({c['pct_in_kab']:.0f}%)" for c in clusters if c["pct_in_kab"] >= 0.5])
        print(
            f"[{canonical_name}][{rp}] Rendering {len(frame_indices)}-frame seamless GIF "
            f"(mode={eff_source_mode}/{eff_seam_mode}, grid={anim_w}x{anim_h} @ {anim_res_m:.0f}m, "
            f"T=0..{ref_hours[frame_indices[-1]]:.0f}h, DAS: {das_summary})...",
            flush=True,
        )

        # 5. Build ONE persistent offscreen FigureCanvasAgg (fast & never alters Jupyter's backend!)
        aspect = (ylim_3857[1] - ylim_3857[0]) / max(xlim_3857[1] - xlim_3857[0], 1.0)
        fig_w = 9.6
        fig_h = float(np.clip(fig_w * aspect + 1.15, 6.2, 10.5))
        fig = Figure(figsize=(fig_w, fig_h), dpi=105, facecolor="white")
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_axes([0.03, 0.05, 0.84, 0.84])
        cax = fig.add_axes([0.89, 0.14, 0.025, 0.66])

        ax.set_xlim(*xlim_3857)
        ax.set_ylim(*ylim_3857)
        ax.set_axis_off()

        if basemap_img is not None:
            ax.imshow(basemap_img, extent=basemap_ext, zorder=0)
        else:
            # Crisp DEM hillshade fallback when offline
            dem_3857 = np.full((h_3857, w_3857), np.nan, dtype=np.float32)
            rasterio.warp.reproject(
                source=dem_anim, destination=dem_3857,
                src_transform=anim_tr, src_crs=target_crs,
                dst_transform=dst_3857_tr, dst_crs="EPSG:3857",
                resampling=Resampling.bilinear, src_nodata=np.nan, dst_nodata=np.nan,
            )
            ls = LightSource(azdeg=315, altdeg=45)
            hs = ls.hillshade(np.nan_to_num(dem_3857, nan=0.0), vert_exag=2.0)
            ax.imshow(hs, extent=ext_3857, cmap="gray", alpha=0.85, zorder=0)

        if lakes_3857 is not None and not lakes_3857.empty:
            lakes_3857.plot(ax=ax, facecolor="#1E3A5F", edgecolor="#60A5FA", linewidth=0.7, alpha=0.65, zorder=3)
        if kec_3857 is not None and not kec_3857.empty:
            kec_3857.boundary.plot(ax=ax, color="#FFFFFF", linewidth=0.65, linestyle=":", alpha=0.75, zorder=6)
        kab_3857.boundary.plot(ax=ax, color="#FACC15", linewidth=1.8, alpha=0.95, zorder=7)
        if seams_3857 is not None and not seams_3857.empty:
            seams_3857.plot(ax=ax, color="#EF4444", linestyle="--", linewidth=0.9, alpha=0.65, zorder=8)

        # Placeholder flood raster artist updated in-place each frame
        empty_disp = np.full((h_3857, w_3857), np.nan, dtype=np.float32)
        if color_mode == "bnpb":
            cmap_use = ListedColormap([PERKA_COLOR_HEX["Rendah"], PERKA_COLOR_HEX["Sedang"], PERKA_COLOR_HEX["Tinggi"]])
            cmap_use.set_bad((0, 0, 0, 0))
            norm_use = BoundaryNorm([hmin, 0.76, 1.50, 999.0], cmap_use.N)
            im_flood = ax.imshow(empty_disp, extent=ext_3857, cmap=cmap_use, norm=norm_use, alpha=0.82, origin="upper", zorder=5)
            cbar = fig.colorbar(im_flood, cax=cax, ticks=[0.45, 1.13, 2.25])
            cbar.ax.set_yticklabels([f"Rendah\n({hmin:.2f}-0.76m)", "Sedang\n(0.76-1.50m)", "Tinggi\n(>1.50m)"], fontsize=8.5)
            cbar.set_label("Kelas Bahaya Banjir", fontsize=9, fontweight="bold")
        else:
            from matplotlib import colormaps
            cmap_use = colormaps["YlGnBu"].copy()
            cmap_use.set_bad((0, 0, 0, 0))
            norm_use = Normalize(vmin=hmin, vmax=vmax)
            im_flood = ax.imshow(empty_disp, extent=ext_3857, cmap=cmap_use, norm=norm_use, alpha=0.82, origin="upper", zorder=5)
            cbar = fig.colorbar(im_flood, cax=cax, extend="max")
            cbar.set_label("Kedalaman Banjir (m)", fontsize=9, fontweight="bold")
            cbar.ax.tick_params(labelsize=8.5)

        title_obj = fig.suptitle("", fontsize=12, fontweight="bold", y=0.975, color="#0F172A")
        sub_obj = ax.text(
            0.015, 0.02, "", transform=ax.transAxes,
            fontsize=8.5, fontweight="bold", color="#FFFFFF",
            bbox=dict(boxstyle="round,pad=0.35", facecolor="#0F172A", alpha=0.78, edgecolor="#334155"),
            zorder=10,
        )
        ax.annotate(
            "U\n▲", xy=(0.955, 0.92), xycoords="axes fraction",
            ha="center", va="center", fontsize=10, fontweight="bold", color="#0F172A",
            bbox=dict(boxstyle="square,pad=0.22", facecolor="white", alpha=0.85, edgecolor="#94A3B8"),
            zorder=10,
        )

        # 6. Stream hourly frames, reconcile seams in WSE space, and capture quantized GIF frames
        pil_frames: List[PILImage.Image] = []
        peak_flood_ha = 0.0
        peak_hour = 0.0

        for f_num, t_idx in enumerate(frame_indices, start=1):
            elapsed_h = float(ref_hours[min(t_idx, len(ref_hours) - 1)])
            phase_str = "Fase Hujan" if elapsed_h <= float(storm_hours) else "Fase Resesi"

            if eff_source_mode == "per_das_seamless":
                sum_d = np.zeros((anim_h, anim_w), dtype=np.float32)
                cnt_d = np.zeros((anim_h, anim_w), dtype=np.uint8)
                for c_info, hnd in das_handles:
                    d_src, _ = _read_sfincs_frame_depth_and_wse(hnd, t_idx, hmin=hmin)
                    if not np.any(np.isfinite(d_src)):
                        continue
                    warped_d = np.full((anim_h, anim_w), np.nan, dtype=np.float32)
                    rasterio.warp.reproject(
                        source=d_src,
                        destination=warped_d,
                        src_transform=hnd["transform"],
                        src_crs=hnd["crs"],
                        dst_transform=anim_tr,
                        dst_crs=target_crs,
                        resampling=Resampling.bilinear,
                        src_nodata=np.nan,
                        dst_nodata=np.nan,
                    )
                    valid_w = np.isfinite(warped_d) & (warped_d >= float(hmin)) & das_anim_masks[c_info["das_id"]]
                    if np.any(valid_w):
                        sum_d[valid_w] += warped_d[valid_w]
                        cnt_d[valid_w] += 1

                with np.errstate(divide="ignore", invalid="ignore"):
                    frame_d = np.where(cnt_d > 0, sum_d / np.maximum(cnt_d, 1), np.nan).astype(np.float32)

                frame_d = np.where(lake_mask_anim, np.nan, frame_d).astype(np.float32)

                # Per-frame Topography-Gated Screened Harmonic WSE Seam Reconciliation
                if eff_seam_mode != "none" and np.any(seam_line_mask_anim) and np.any(np.isfinite(frame_d)):
                    prov_zs_anim = None
                    if eff_seam_mode == "physics_anchored" and prov_handle is not None:
                        _, p_zs_wet = _read_sfincs_frame_depth_and_wse(prov_handle, t_idx, hmin=hmin)
                        if np.any(np.isfinite(p_zs_wet)):
                            p_d_raw, _ = downscale_zsmax_tile(
                                zs_wet=p_zs_wet,
                                zs_transform=prov_handle["transform"],
                                zs_crs=prov_handle["crs"],
                                dem_tile=dem_anim,
                                dep_nodata=None,
                                tile_transform=anim_tr,
                                tile_crs=target_crs,
                                hmin=hmin,
                                reproj_method="bilinear",
                                max_wse_jump_m=1.0,
                            )
                            prov_zs_anim = np.where(
                                np.isfinite(p_d_raw) & (p_d_raw >= float(hmin)),
                                dem_anim + p_d_raw,
                                np.nan,
                            ).astype(np.float32)

                    frame_d, _ = reconcile_seam_wse_tile(
                        raw_depth=frame_d,
                        dem_clean=dem_anim,
                        seam_line_mask=seam_line_mask_anim,
                        px_w=anim_res_m,
                        px_h=anim_res_m,
                        hmin=hmin,
                        corridor_width_m=corridor_width_m,
                        diff_scale_m=diff_scale_m,
                        max_seam_slope_deg=max_seam_slope_deg,
                        river_corridor_mask=riv_mask_anim,
                        prov_zs_tile=prov_zs_anim,
                    )
            else:
                # Provincial SUMBAR_ALL clipped mode
                _, p_zs_wet = _read_sfincs_frame_depth_and_wse(prov_handle, t_idx, hmin=hmin)
                frame_d, _ = downscale_zsmax_tile(
                    zs_wet=p_zs_wet,
                    zs_transform=prov_handle["transform"],
                    zs_crs=prov_handle["crs"],
                    dem_tile=dem_anim,
                    dep_nodata=None,
                    tile_transform=anim_tr,
                    tile_crs=target_crs,
                    hmin=hmin,
                    reproj_method="bilinear",
                    max_wse_jump_m=1.0,
                )

            # Strict Kabupaten/Kota + permanent lake masking
            frame_d = np.where(kab_mask_anim & (~lake_mask_anim) & np.isfinite(frame_d) & (frame_d >= float(hmin)), frame_d, np.nan).astype(np.float32)

            wet_ha = float(np.sum(np.isfinite(frame_d))) * px_area_ha
            if wet_ha > peak_flood_ha:
                peak_flood_ha = wet_ha
                peak_hour = elapsed_h

            # Reproject frame onto fixed EPSG:3857 display grid
            disp_3857 = np.full((h_3857, w_3857), np.nan, dtype=np.float32)
            if np.any(np.isfinite(frame_d)):
                rasterio.warp.reproject(
                    source=frame_d,
                    destination=disp_3857,
                    src_transform=anim_tr,
                    src_crs=target_crs,
                    dst_transform=dst_3857_tr,
                    dst_crs="EPSG:3857",
                    resampling=Resampling.bilinear,
                    src_nodata=np.nan,
                    dst_nodata=np.nan,
                )
                disp_3857[disp_3857 < float(hmin)] = np.nan

            im_flood.set_data(disp_3857)
            title_obj.set_text(
                f"Simulasi Propagasi Banjir Seamless — {canonical_name} ({rp_tag}) | Waktu: +{elapsed_h:02.0f} jam ({phase_str})"
            )
            sub_obj.set_text(f"Luas Genangan (>= {hmin:.2f} m): {wet_ha:,.0f} ha  |  Mode: {eff_source_mode}")
            canvas.draw()

            rgba = np.asarray(canvas.buffer_rgba())
            rgb_img = PILImage.fromarray(rgba[:, :, :3], mode="RGB")
            pil_frames.append(rgb_img.quantize(colors=256, method=PILImage.Quantize.MEDIANCUT))

            if f_num % 15 == 0 or f_num == len(frame_indices):
                print(
                    f"  [{canonical_name}] frame {f_num}/{len(frame_indices)} (+{elapsed_h:02.0f}h | {wet_ha:,.0f} ha | {time.perf_counter()-t0_wall:.1f}s)",
                    flush=True,
                )

        # Save optimized looping GIF
        duration_ms = int(round(1000.0 / max(int(fps), 1)))
        pil_frames[0].save(
            str(gif_path),
            save_all=True,
            append_images=pil_frames[1:],
            duration=duration_ms,
            loop=0,
            optimize=True,
        )
        size_mb = gif_path.stat().st_size / 1e6
        print(
            f"[OK] Seamless animation saved: {gif_path} ({len(pil_frames)} frames, {size_mb:.2f} MB, "
            f"peak={peak_flood_ha:,.0f} ha @ +{peak_hour:.0f}h, {time.perf_counter()-t0_wall:.1f}s)",
            flush=True,
        )
        return {
            "kabupaten_kota": canonical_name,
            "gif_path": str(gif_path),
            "n_frames": len(pil_frames),
            "file_size_mb": round(size_mb, 2),
            "source_mode": eff_source_mode,
            "seam_mode": eff_seam_mode,
            "anim_res_m": anim_res_m,
            "peak_flood_ha": round(peak_flood_ha, 1),
            "peak_hour": round(peak_hour, 1),
        }
    finally:
        for _, hnd in das_handles:
            try:
                hnd["ds"].close()
            except Exception:
                pass
        if prov_handle is not None:
            try:
                prov_handle["ds"].close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(
        description="Build seamless 1:50,000 (10 m) Kabupaten/Kota flood hazard maps from separated DAS outputs."
    )
    parser.add_argument("--kabkot", nargs="+", required=True, help="One or more Kabupaten/Kota names (or 'ALL').")
    parser.add_argument("--rp", default="rp100", help="Return period / scenario folder (default: rp100).")
    parser.add_argument(
        "--seam-mode",
        default="physics_anchored",
        choices=["physics_anchored", "harmonic_wse", "none"],
        help="Seam reconciliation mode (default: physics_anchored).",
    )
    parser.add_argument("--corridor-m", type=float, default=300.0, help="Seam corridor half-width in meters.")
    parser.add_argument("--diff-scale-m", type=float, default=120.0, help="Harmonic diffusion length scale in meters.")
    parser.add_argument("--use-raw", action="store_true", help="Mosaic from *_Flood_Depth_raw.tif and re-refine globally.")
    parser.add_argument("--save-naive", action="store_true", help="Also write naive baseline mosaic for comparison.")
    parser.add_argument("--animate", action="store_true", help="Also generate seamless flood-wave propagation GIF.")
    parser.add_argument("--animate-only", action="store_true", help="Skip 10 m raster mosaic and only generate GIF.")
    parser.add_argument("--fps", type=int, default=3, help="Animation FPS (default: 3).")
    parser.add_argument("--frame-step", type=int, default=1, help="Hourly frame stride (default: 1).")
    args = parser.parse_args()

    targets = args.kabkot
    if len(targets) == 1 and targets[0].upper() == "ALL":
        gdf = gpd.read_file("data/boundary_kabkot.gpkg")
        targets = sorted(gdf["WADMKK"].dropna().astype(str).str.strip().unique().tolist())

    for name in targets:
        if not args.animate_only:
            build_seamless_kabkot_hazard_map(
                kabkot_name=name,
                rp=args.rp,
                use_raw_input=args.use_raw,
                seam_mode=args.seam_mode,
                corridor_width_m=args.corridor_m,
                diff_scale_m=args.diff_scale_m,
                save_naive_baseline=args.save_naive,
            )
        if args.animate or args.animate_only:
            create_seamless_kabkot_flood_animation(
                kabkot_name=name,
                rp=args.rp,
                seam_mode=args.seam_mode,
                corridor_width_m=args.corridor_m,
                diff_scale_m=args.diff_scale_m,
                fps=args.fps,
                frame_step=args.frame_step,
            )


if __name__ == "__main__":
    main()
