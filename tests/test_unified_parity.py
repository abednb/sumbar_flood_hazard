"""
test_unified_parity.py
======================
Unit and integration regression tests verifying:
1. DEM NoData sanitization kills `-9999.0`, smeared negative pits (`-2688 m`), and FABDEM `3.4e38`.
2. Local-neighbor coastal ocean NoData fill handles steep coastal tiles (Pesisir Selatan bug).
3. DEM-directed river outflow detection opens downhill exits and rejects uphill inflows.
4. Major caldera lake core subtraction + interior outflow ring generation works at 80 m and 240 m.
5. Wet-masked, cliff-guarded bilinear downscaling eliminates Bukit Barisan cliff-bleed spikes.
6. Full algorithmic parity between per-DAS (`postprocess_sfincs_hazard` @ 10 m) and
   provincial (`postprocess_sfincs_hazard_tiled` @ 30 m) pipelines.
"""

import inspect
import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds
from shapely.geometry import LineString, Polygon

from scripts.flood_core import (
    detect_domain_outflows,
    downscale_zsmax_tile,
    extract_major_lake_cores_and_masks,
    fill_coastal_nodata_block,
    refine_flood_depth_tile,
    sanitize_dem_array,
)
from scripts.perka_bnpb_classification import classify_depth_array
from scripts.provincial_domain import postprocess_sfincs_hazard_tiled
from scripts.sfincs_standalone_pipeline import postprocess_sfincs_hazard


def test_dem_nodata_sanitization_blocks_extreme_depths():
    """Verify -9999.0, bilinearly smeared negative pits (-2688m), and 3.4e38 become NaN."""
    dem = np.array(
        [
            [10.0, -9999.0, -2688.0],
            [3.39999995e38, 12.5, np.inf],
            [-500.1, 0.0, 25.0],
        ],
        dtype=np.float32,
    )
    clean = sanitize_dem_array(dem, nodata=-9999.0)
    assert np.isfinite(clean[0, 0]) and clean[0, 0] == pytest.approx(10.0)
    assert np.isfinite(clean[1, 1]) and clean[1, 1] == pytest.approx(12.5)
    assert np.isfinite(clean[2, 1]) and clean[2, 1] == pytest.approx(0.0)
    assert np.isfinite(clean[2, 2]) and clean[2, 2] == pytest.approx(25.0)
    # All invalid/sentinel values strictly NaN
    for r, c in [(0, 1), (0, 2), (1, 0), (1, 2), (2, 0)]:
        assert np.isnan(clean[r, c]), f"Invalid DEM cell ({r},{c}) was not sanitized to NaN!"


def test_fill_coastal_nodata_block_preserves_highland_and_fills_coast():
    """
    Reproduces the Pesisir Selatan coastal block bug:
    A tile is 90% highland mountains (z=200 m), 6% narrow coastal beach (z=1 m),
    2% ocean NoData touching the beach, and 2% interior highland radar gap.
    Ocean NoData MUST become 0.0 m (NOT -9999.0!), while highland NoData MUST stay -9999.0.
    """
    blk = np.full((50, 50), 200.0, dtype=np.float32)
    # Narrow western coastal strip (cols 2..4 at 1.0 m)
    blk[:, 2:5] = 1.0
    # Ocean NoData along western edge (cols 0..1)
    blk[:, 0:2] = 3.4e38
    # Interior mountain NoData hole (rows 20..23, cols 35..38)
    blk[20:23, 35:38] = 3.4e38

    filled = fill_coastal_nodata_block(blk, src_nodata=3.4e38)
    assert np.all(filled[:, 0:2] == 0.0), "Coastal ocean NoData bordering beach must be filled to 0.0 m!"
    assert np.all(filled[20:23, 35:38] == -9999.0), "Highland interior NoData must remain -9999.0 (never sunk to 0 m)!"
    assert float(filled[10, 25]) == pytest.approx(200.0)


def test_detect_domain_outflows_opens_downhill_rejects_uphill(tmp_path):
    """Verify DEM-directed outflow detector opens downhill exits, rejects uphill inflows, skips coastal."""
    crs = "EPSG:32747"
    # 10 km x 10 km square basin: x in [1000, 11000], y in [1000, 11000]
    basin = Polygon([(1000, 1000), (11000, 1000), (11000, 11000), (1000, 11000)])

    # DEM sloping smoothly west-to-east: high in west (x=0 -> 200m), mid in center (100m), low in east (x=12000 -> 20m)
    # Plus a coastal corner at south (y < 1500 -> 0.5 m)
    h, w = 120, 120
    xs = np.linspace(0, 12000, w)
    dem = np.tile(np.linspace(200.0, 20.0, w, dtype=np.float32), (h, 1))
    dem[100:, :] = 0.5  # south edge (y < 2000) is sea level

    dem_path = tmp_path / "slope_dem.tif"
    prof = {
        "driver": "GTiff",
        "dtype": "float32",
        "count": 1,
        "height": h,
        "width": w,
        "crs": crs,
        "transform": from_bounds(0, 0, 12000, 12000, w, h),
        "nodata": -9999.0,
    }
    with rasterio.open(dem_path, "w", **prof) as dst:
        dst.write(dem, 1)

    rivers = gpd.GeoDataFrame(
        [
            # 1. Eastbound river EXITING the basin downhill (x: 9000 -> 11800, z drops 50m -> 22m) -> MUST KEEP!
            {"REMARK": "Sungai", "NAMOBJ": "Batang Hari Test", "geometry": LineString([(9000, 6000), (11800, 6000)])},
            # 2. Westbound headwater ENTERING the basin from higher west terrain (x: 200 -> 3000, z_out > z_in) -> MUST REJECT!
            {"REMARK": "Sungai Satu Garis", "NAMOBJ": "Inflow Creek", "geometry": LineString([(200, 6000), (3000, 6000)])},
            # 3. Coastal river exiting at sea level (y: 3000 -> 200, z_cross = 0.5m <= 1.0m) -> MUST SKIP (msk=2)!
            {"REMARK": "Sungai", "NAMOBJ": "Coastal Mouth", "geometry": LineString([(6000, 3000), (6000, 200)])},
        ],
        crs=crs,
    )

    # Default (coastal_z_thresh_m=None): keeps downhill inland + steep coastal mouths, rejects uphill inflow
    outflows_all = detect_domain_outflows(
        domain_geom=basin,
        domain_crs=crs,
        rivers_gdf=rivers,
        dem_path=dem_path,
        dx_m=240.0,
    )
    assert len(outflows_all) == 2, f"Expected 2 downhill exits (inland + coastal), got {len(outflows_all)}: {outflows_all}"
    assert "Inflow Creek" not in set(outflows_all["river_name"])

    # With explicit coastal_z_thresh_m=1.0: skips coastal sea-level mouth, keeps only inland Batang Hari exit
    outflows = detect_domain_outflows(
        domain_geom=basin,
        domain_crs=crs,
        rivers_gdf=rivers,
        dem_path=dem_path,
        dx_m=240.0,
        coastal_z_thresh_m=1.0,
    )
    assert len(outflows) == 1, f"Expected exactly 1 inland downhill outflow, got {len(outflows)}: {outflows}"
    assert outflows["river_name"].iloc[0] == "Batang Hari Test"
    assert outflows.geometry.iloc[0].x == pytest.approx(11000.0, abs=5.0)


def test_major_lake_core_extraction_for_80m_and_240m(tmp_path):
    """Verify major caldera lakes (>= 5 km2) yield strictly interior msk=0 cores & lake outflow masks."""
    crs = "EPSG:32747"
    domain = Polygon([(0, 0), (30000, 0), (30000, 30000), (0, 30000)])
    # 10 km x 10 km caldera lake (100 km2, like Danau Maninjau) + tiny 1 km2 pond (ignored)
    big_lake = Polygon([(10000, 10000), (20000, 10000), (20000, 20000), (10000, 20000)])
    small_pond = Polygon([(2000, 2000), (3000, 2000), (3000, 3000), (2000, 3000)])

    lake_path = tmp_path / "lakes.gpkg"
    gpd.GeoDataFrame(
        [
            {"NAMOBJ": "Danau Maninjau Test", "geometry": big_lake},
            {"NAMOBJ": "Small Pond", "geometry": small_pond},
        ],
        crs=crs,
    ).to_file(lake_path, driver="GPKG")

    for dx_m in (80.0, 240.0):
        cores, masks = extract_major_lake_cores_and_masks(domain, crs, lake_gpkg=lake_path, dx_m=dx_m)
        assert cores is not None and not cores.is_empty
        assert masks is not None and len(masks) == 1
        assert masks["lake_name"].iloc[0] == "Danau Maninjau Test"
        # Core MUST lie strictly inside big_lake (zero land cells removed!)
        assert big_lake.contains(cores), f"Lake core escaped lake boundary at dx={dx_m}m!"
        # Eroded area must be strictly smaller than full lake so interior shoreline ring remains
        assert 0.80 * big_lake.area < cores.area < big_lake.area


def test_cliff_guarded_downscaling_eliminates_bukit_barisan_bleed():
    """
    Simulates a sheer Bukit Barisan cliff on a 240 m coarse grid downscaled to 30 m:
      - Left coarse columns (hilltop): DEM = 1160 m, wet upland stream zs = 1160.5 m (depth 0.5 m)
      - Right coarse columns (valley): DEM = 900 m, floodplain flood zs = 902.0 m (depth 2.0 m)
    Unguarded bilinear interpolation creates ~130 m phantom depths in the valley!
    Cliff-guarded downscaling MUST cap cross-cliff averaging and keep max depth <= 2.5 m!
    """
    crs = "EPSG:32747"
    # Coarse 240 m grid: 4 x 4 cells -> 960 m x 960 m
    zs_coarse = np.full((4, 4), 902.0, dtype=np.float32)
    zs_coarse[:, :2] = 1160.5  # Steep 260 m cliff between col 1 and col 2!
    zs_t = from_bounds(0, 0, 960, 960, 4, 4)

    # Fine 30 m DEM: 32 x 32 pixels matching the cliff
    dem_fine = np.full((32, 32), 900.0, dtype=np.float32)
    dem_fine[:, :16] = 1160.0
    dem_t = from_bounds(0, 0, 960, 960, 32, 32)

    # Also test a -9999 NoData pixel right in the valley to verify sanitization simultaneously
    dem_fine[10, 20] = -9999.0

    # 1. Unguarded bilinear (max_wse_jump_m=0 disables guard) -> reproduces the 130 m cliff-bleed bug!
    d_unguarded, _ = downscale_zsmax_tile(
        zs_wet=zs_coarse,
        zs_transform=zs_t,
        zs_crs=crs,
        dem_tile=dem_fine,
        dep_nodata=-9999.0,
        tile_transform=dem_t,
        tile_crs=crs,
        hmin=0.15,
        reproj_method="bilinear",
        max_wse_jump_m=0.0,
    )
    assert float(np.nanmax(d_unguarded)) > 100.0, "Control check: unguarded bilinear should bleed across the 260 m cliff."

    # 2. Cliff-guarded bilinear (default max_wse_jump_m=1.0) -> completely eliminates phantom cliff depths!
    d_guarded, _ = downscale_zsmax_tile(
        zs_wet=zs_coarse,
        zs_transform=zs_t,
        zs_crs=crs,
        dem_tile=dem_fine,
        dep_nodata=-9999.0,
        tile_transform=dem_t,
        tile_crs=crs,
        hmin=0.15,
        reproj_method="bilinear",
        max_wse_jump_m=1.0,
    )
    assert np.isnan(d_guarded[10, 20]), "DEM -9999.0 pixel must remain NaN!"
    assert float(np.nanmax(d_guarded)) == pytest.approx(2.0, abs=0.15), (
        f"Cliff-guarded downscaling leaked phantom depth: max={np.nanmax(d_guarded):.2f}m"
    )
    assert float(np.nanmin(d_guarded)) >= 0.15


def test_algorithmic_parity_10m_vs_30m_defaults_and_outputs():
    """
    Verifies BOTH:
      1. `postprocess_sfincs_hazard` (per-DAS 10 m) and `postprocess_sfincs_hazard_tiled`
         (provincial 30 m) share IDENTICAL default physical & regulatory parameters.
      2. Applying the unified downscale + refinement + Perka BNPB classification algorithm to
         the EXACT SAME synthetic river floodplain at 10 m vs. 30 m produces closely matching
         flood extent, depth quantiles (p50, p90, max), FHI, and BNPB hazard class shares.
    """
    sig_das = inspect.signature(postprocess_sfincs_hazard)
    sig_prov = inspect.signature(postprocess_sfincs_hazard_tiled)

    # 1. All hydrodynamic, downscaling, slope, and classification parameters MUST remain 100% identical
    shared_params = [
        "hmin",
        "reproj_method",
        "max_wse_jump_m",
        "min_hole_ha",
        "bridge_radius",
        "smooth_sigma",
        "h_connect",
        "freeboard_m",
        "max_ext_dist_m",
        "max_ext_slope_deg",
        "max_slope_deg",
        "steep_cliff_deg",
        "hillslope_slope_deg",
        "classification_method",
        "low_thresh",
        "high_thresh",
    ]
    for p in shared_params:
        assert sig_das.parameters[p].default == sig_prov.parameters[p].default, (
            f"Parameter '{p}' default diverged: DAS={sig_das.parameters[p].default} vs "
            f"Provincial={sig_prov.parameters[p].default}"
        )

    # 2. Scale-specific official Indonesian cartographic MMU profiles (Perka BNPB 02/2012; SNI 6502.3/6502.4; BIG 18/2021)
    assert sig_das.parameters["mmu_scale"].default == "1:50000"
    assert sig_das.parameters["island_mmu_ha"].default == 1.0
    assert sig_das.parameters["hole_mmu_ha"].default == 1.0
    assert sig_das.parameters["hillslope_mmu_ha"].default == 1.0

    assert sig_prov.parameters["mmu_scale"].default == "1:250000"
    assert sig_prov.parameters["island_mmu_ha"].default == 1.56
    assert sig_prov.parameters["hole_mmu_ha"].default == 1.56
    assert sig_prov.parameters["hillslope_mmu_ha"].default == 1.56

    # Synthetic 2400 m x 2400 m valley floodplain (gently sloping trough with Low, Medium, and High hazard zones)
    crs = "EPSG:32747"
    # Coarse 120 m water surface: constant 12.0 m across wet valley (cols 5..14), NaN on dry hills
    zs_c = np.full((20, 20), np.nan, dtype=np.float32)
    zs_c[:, 5:15] = 12.0
    zs_t = from_bounds(0, 0, 2400, 2400, 20, 20)

    def _run_at_res(res_m: float):
        n = int(2400 // res_m)
        t_res = from_bounds(0, 0, 2400, 2400, n, n)
        xs = np.linspace(res_m * 0.5, 2400 - res_m * 0.5, n, dtype=np.float32)
        # Smooth V/U valley centered at x=1200 m: center z=9.8 m (depth 2.2 m = High),
        # mid-banks z=11.0 m (depth 1.0 m = Medium), outer fringe z=11.6 m (depth 0.4 m = Low),
        # hills outside x < 600 or x > 1800 rise to 25 m (dry)
        dist_c = np.abs(xs - 1200.0)
        z_profile = 9.8 + (dist_c / 600.0) ** 2 * 2.5
        dem = np.tile(z_profile, (n, 1)).astype(np.float32)

        raw_d, dem_c = downscale_zsmax_tile(
            zs_wet=zs_c,
            zs_transform=zs_t,
            zs_crs=crs,
            dem_tile=dem,
            dep_nodata=None,
            tile_transform=t_res,
            tile_crs=crs,
            hmin=0.15,
            reproj_method="bilinear",
            max_wse_jump_m=1.0,
        )
        refined, _ = refine_flood_depth_tile(
            raw_depth=raw_d,
            dem=dem_c,
            px_w=res_m,
            px_h=res_m,
            transform=t_res,
            raster_crs=crs,
            hmin=0.15,
            rivers_gdf=None,
        )
        cls, fhi = classify_depth_array(refined, hmin=0.15, method="depth")
        valid = refined[np.isfinite(refined)]
        area_ha = (valid.size * res_m * res_m) / 10000.0
        fhi_valid = fhi[np.isfinite(refined)]
        cls_shares = {c: float(np.sum(cls == c)) / max(valid.size, 1) for c in (1, 2, 3)}
        return {
            "area_ha": area_ha,
            "min": float(valid.min()),
            "p50": float(np.percentile(valid, 50)),
            "p90": float(np.percentile(valid, 90)),
            "max": float(valid.max()),
            "fhi_mean": float(fhi_valid.mean()),
            "cls_shares": cls_shares,
        }

    m10 = _run_at_res(10.0)
    m30 = _run_at_res(30.0)

    # Strictly >= 0.15 m in both
    assert m10["min"] >= 0.15 - 1e-5
    assert m30["min"] >= 0.15 - 1e-5

    # Tight parity across extent, depth distribution, FHI, and Perka BNPB class shares!
    assert abs(m10["area_ha"] - m30["area_ha"]) / m10["area_ha"] < 0.08, f"Extent mismatch: 10m={m10['area_ha']:.1f}ha vs 30m={m30['area_ha']:.1f}ha"
    assert abs(m10["p50"] - m30["p50"]) < 0.10, f"Median depth mismatch: 10m={m10['p50']:.2f} vs 30m={m30['p50']:.2f}"
    assert abs(m10["p90"] - m30["p90"]) < 0.10, f"p90 depth mismatch: 10m={m10['p90']:.2f} vs 30m={m30['p90']:.2f}"
    assert abs(m10["max"] - m30["max"]) < 0.10, f"Max depth mismatch: 10m={m10['max']:.2f} vs 30m={m30['max']:.2f}"
    assert abs(m10["fhi_mean"] - m30["fhi_mean"]) < 0.03, f"FHI mean mismatch: 10m={m10['fhi_mean']:.3f} vs 30m={m30['fhi_mean']:.3f}"
    for c in (1, 2, 3):
        assert abs(m10["cls_shares"][c] - m30["cls_shares"][c]) < 0.05, (
            f"BNPB Class {c} share mismatch: 10m={m10['cls_shares'][c]:.3f} vs 30m={m30['cls_shares'][c]:.3f}"
        )


def test_onesided_downscaling_eliminates_volcanic_slope_polka_dots():
    """
    Reproduces the exact Gunung Sago (Payakumbuh) / Tandikat 4.4 deg volcanic cone artifact
    on a 240 m coarse grid downscaled to 30 m:
      - Sloping volcanic apron (cols 0..7, 4.4 deg grade) has shallow subgrid corner ponding
        inside each 240 m cell (zs = z_zmin + 2.5 m).
      - Flat valley floodplain (cols 8..9, z = 100 m) has a true 2.0 m flood (zs = 102 m).
    One-sided hydraulic-continuity downscaling (`zs_active` downhill envelope + upward cliff cap)
    MUST eliminate interior 240 m stair-step polka dots on the slope while preserving 100% of
    the flat floodplain!
    """
    crs = "EPSG:32747"
    n_c, n_f = 10, 80
    t_c = from_bounds(0, 0, 2400, 2400, n_c, n_c)
    t_f = from_bounds(0, 0, 2400, 2400, n_f, n_f)
    xs_f = np.linspace(15.0, 2385.0, n_f, dtype=np.float32)
    z_prof = np.where(xs_f < 1920.0, 100.0 + (1920.0 - xs_f) * np.tan(np.radians(4.4)), 100.0)
    dem_f = np.tile(z_prof, (n_f, 1)).astype(np.float32)

    zs_c = np.zeros((n_c, n_c), dtype=np.float32)
    for j in range(n_c):
        zb_j = float(dem_f[:, j * 8 : (j + 1) * 8].min())
        zs_c[:, j] = (zb_j + 2.5) if j < 8 else 102.0

    raw_d, _ = downscale_zsmax_tile(
        zs_wet=zs_c,
        zs_transform=t_c,
        zs_crs=crs,
        dem_tile=dem_f,
        dep_nodata=None,
        tile_transform=t_f,
        tile_crs=crs,
        hmin=0.15,
        reproj_method="bilinear",
        max_wse_jump_m=1.0,
        zs_active=zs_c,
    )
    # Zero interior polka dots across the entire volcanic apron (cols 0..60)!
    interior_slope_dots = int(np.sum(np.isfinite(raw_d[:, :60])))
    assert interior_slope_dots == 0, f"Found {interior_slope_dots} stair-step polka-dot pixels on 4.4 deg volcanic slope!"
    # 100% of the flat floodplain (cols 64..79) stays wet at exact ~2.0 m depth!
    plain = raw_d[:, 64:]
    assert np.all(np.isfinite(plain)), "Flat floodplain lost wet pixels!"
    assert float(np.median(plain)) == pytest.approx(2.0, abs=0.1)


def test_hillslope_micro_patch_sieve_protects_flat_plains_and_rivers():
    """
    Verify geomorphic hillslope micro-patch sieve (hillslope_mmu_ha=1.0 ha @ >= 5 deg):
      1. Isolated 0.36 ha (2x2 px @ 30 m) speckle on a 6 deg non-river hillslope IS pruned.
      2. Isolated 0.36 ha pocket on a flat 0 deg alluvial plain REMAINS wet.
      3. Isolated 0.36 ha patch on a 6 deg slope INSIDE a mapped RBI river corridor REMAINS wet.
    """
    crs = "EPSG:32747"
    n = 40  # 1200 m x 1200 m @ 30 m
    t = from_bounds(0, 0, 1200, 1200, n, n)
    xs = np.linspace(15.0, 1185.0, n, dtype=np.float32)

    # Left half (cols 0..19): flat alluvial plain (z = 10.0 m, 0 deg)
    # Right half (cols 20..39): 6 deg sloping hillslope
    z_prof = np.where(xs < 600.0, 10.0, 10.0 + (xs - 600.0) * np.tan(np.radians(6.0)))
    dem = np.tile(z_prof, (n, 1)).astype(np.float32)
    raw = np.full((n, n), np.nan, dtype=np.float32)

    # 1. Flat floodplain pocket (2x2 = 0.36 ha) at rows 15..17, cols 8..10 -> MUST KEEP
    raw[15:17, 8:10] = 1.2
    # 2. Unchannelized hillslope speckle (2x2 = 0.36 ha) at rows 10..12, cols 30..32 -> MUST PRUNE
    raw[10:12, 30:32] = 1.2
    # 3. Steep hillslope river channel (2x2 = 0.36 ha) at rows 28..30, cols 30..32 -> MUST KEEP (protected!)
    raw[28:30, 30:32] = 1.2

    # Mapped RBI river running right through patch #3 (row 29 -> y = 1200 - 29.5*30 = 315)
    riv_gdf = gpd.GeoDataFrame(
        [{"REMARK": "Sungai", "geometry": LineString([(600, 315), (1200, 315)])}],
        crs=crs,
    )

    refined, _ = refine_flood_depth_tile(
        raw_depth=raw,
        dem=dem,
        px_w=30.0,
        px_h=30.0,
        transform=t,
        raster_crs=crs,
        hmin=0.15,
        island_mmu_ha=0.09,
        bridge_radius=0,
        smooth_sigma=0.0,
        max_ext_dist_m=0.0,
        hillslope_mmu_ha=1.0,
        hillslope_slope_deg=5.0,
        rivers_gdf=riv_gdf,
    )
    assert np.all(np.isfinite(refined[15:17, 8:10])), "Flat alluvial pocket (< 5 deg) was erroneously pruned!"
    assert np.all(np.isnan(refined[10:12, 30:32])), "Isolated unchannelized hillslope dot (>= 5 deg, < 1 ha) was NOT pruned!"
    assert np.all(np.isfinite(refined[28:30, 30:32])), "Mapped RBI river channel on 6 deg slope was erroneously pruned!"


def test_read_decimated_raster_supports_warp_only_resampling_max(tmp_path):
    """
    `Resampling.max` is a GDAL warp-only aggregator that raises ResamplingAlgorithmError
    in `src.read(out_shape=...)`. `read_decimated_raster` must seamlessly route warp-only
    resampling through `WarpedVRT` so thin flooded river corridors survive downsampling
    on both float32 (nodata=NaN) and uint8 (nodata=0) provincial GeoTIFFs.
    """
    import rasterio
    from rasterio.enums import Resampling
    from provincial_domain import read_decimated_raster

    crs = "EPSG:32747"
    h, w = 200, 100
    transform = from_bounds(0, 0, 3000, 6000, w, h)

    # 1. Float32 Flood_Depth with nodata=NaN and a thin 1-px flooded channel (2.4 m)
    depth = np.full((h, w), np.nan, dtype=np.float32)
    depth[:, 50] = 2.4
    depth_tif = tmp_path / "depth.tif"
    with rasterio.open(
        depth_tif, "w", driver="GTiff", height=h, width=w, count=1,
        dtype="float32", crs=crs, transform=transform, nodata=np.nan,
    ) as dst:
        dst.write(depth, 1)

    arr_d, origin_d = read_decimated_raster(depth_tif, max_dim=40, resampling=Resampling.max)
    assert arr_d.shape == (40, 20)
    assert origin_d == "upper"
    assert np.nanmax(arr_d) == pytest.approx(2.4, abs=1e-4)
    # Entire channel column must remain visible after 5x decimation
    assert int(np.sum(np.isfinite(arr_d))) >= 40

    # 2. Uint8 FloodHazard_Classes with nodata=0 and a thin Class 3 corridor
    cls = np.zeros((h, w), dtype=np.uint8)
    cls[:, 50] = 3
    cls_tif = tmp_path / "classes.tif"
    with rasterio.open(
        cls_tif, "w", driver="GTiff", height=h, width=w, count=1,
        dtype="uint8", crs=crs, transform=transform, nodata=0,
    ) as dst:
        dst.write(cls, 1)

    arr_c, origin_c = read_decimated_raster(cls_tif, max_dim=40, resampling=Resampling.max)
    assert arr_c.shape == (40, 20)
    assert origin_c == "upper"
    assert int(arr_c.max()) == 3
    assert int(np.sum(arr_c == 3)) >= 40
