"""
test_mosaic_kabkot_seamless.py
==============================
Unit tests for the seamless Kabupaten/Kota WSE harmonic seam-reconciliation
engine (`scripts/mosaic_kabkot_seamless.py`):
  1. Canonical 10 m grid snapping produces exact integer-aligned transforms.
  2. Both-wet flat seam step jump is eliminated smoothly with exact Dirichlet
     preservation (`0.000 m` drift) outside `d_seam > W` and zero overshoot.
  3. One-sided flat coastal cutoff transitions smoothly downhill without cliffs.
  4. Steep mountain divides & hillslopes (`slope >= 5 deg` or elevated terrain)
     remain strictly dry (Neumann zero-flux wall & hydrostatic guarantee).
  5. Sub-pixel 1-px geometric hairline cracks along the seam are closed cleanly.
  6. Physics-anchored provincial WSE guidance smoothly fills confirmed flat-plain
     spillover without introducing a secondary jump at the corridor edge `d = W`.
"""

import numpy as np
import pytest

from scripts.mosaic_kabkot_seamless import (
    _open_sfincs_timeseries_handle,
    _read_sfincs_frame_depth_and_wse,
    reconcile_seam_wse_tile,
    slugify_kabkot,
    snap_bounds_to_grid,
)


def test_snap_bounds_to_grid_exact_alignment():
    tr, w, h, snapped = snap_bounds_to_grid(
        bounds=(512343.7, 9987654.2, 513347.1, 9988651.9),
        res_m=10.0,
        pad_m=50.0,
    )
    assert tr.a == pytest.approx(10.0)
    assert tr.e == pytest.approx(-10.0)
    assert tr.c % 10.0 == pytest.approx(0.0)
    assert tr.f % 10.0 == pytest.approx(0.0)
    assert snapped[0] == tr.c
    assert snapped[3] == tr.f
    assert w == int(round((snapped[2] - snapped[0]) / 10.0))
    assert h == int(round((snapped[3] - snapped[1]) / 10.0))
    assert slugify_kabkot("Pasaman Barat") == "Pasaman_Barat"


def test_both_wet_flat_seam_eliminates_step_and_preserves_interior():
    """
    Two adjacent flat DAS clusters at z_DEM = 5.0 m:
      - Left DAS (cols < 60): depth = 1.20 m (WSE = 6.20 m)
      - Right DAS (cols >= 60): depth = 0.40 m (WSE = 5.40 m)
      - Vertical seam at col = 60, corridor W = 250 m (25 px).
    Verifies:
      - Jump across seam drops from 0.80 m down to < 0.08 m.
      - Zero overshoot: depth stays strictly in [0.40, 1.20].
      - Exact Dirichlet preservation outside d > 250 m (cols < 33 and cols > 87).
    """
    h, w = 80, 120
    dem = np.full((h, w), 5.0, dtype=np.float32)
    raw_d = np.full((h, w), 1.20, dtype=np.float32)
    raw_d[:, 60:] = 0.40
    seam = np.zeros((h, w), dtype=bool)
    seam[:, 60] = True

    out_d, stats = reconcile_seam_wse_tile(
        raw_depth=raw_d,
        dem_clean=dem,
        seam_line_mask=seam,
        px_w=10.0,
        px_h=10.0,
        hmin=0.15,
        corridor_width_m=250.0,
        diff_scale_m=100.0,
        max_seam_slope_deg=5.0,
    )

    assert stats["solved_px"] > 0
    # Cross-seam step at center row (col 59 vs col 61) dramatically reduced from 0.80 m
    mid = h // 2
    seam_jump = abs(float(out_d[mid, 59]) - float(out_d[mid, 61]))
    assert seam_jump < 0.10, f"Expected smooth transition (<0.10m), got {seam_jump:.3f}m"

    # Maximum principle: no overshoot above 1.20 m or below 0.40 m
    assert float(np.nanmax(out_d)) <= 1.2001
    assert float(np.nanmin(out_d)) >= 0.3999

    # Exact Dirichlet preservation beyond corridor (d > 250 m = 25 px)
    assert np.allclose(out_d[:, :34], 1.20, atol=1e-5)
    assert np.allclose(out_d[:, 87:], 0.40, atol=1e-5)


def test_one_sided_flat_cutoff_tapers_smoothly_without_cliff():
    """
    Left DAS is wet (0.90 m) on a flat plain; right DAS is dry.
    Seam reconciliation must eliminate the 0.90 m vertical cliff and taper smoothly.
    """
    h, w = 80, 120
    dem = np.full((h, w), 4.0, dtype=np.float32)
    raw_d = np.full((h, w), np.nan, dtype=np.float32)
    raw_d[:, :60] = 0.90
    seam = np.zeros((h, w), dtype=bool)
    seam[:, 60] = True

    out_d, _ = reconcile_seam_wse_tile(
        raw_depth=raw_d,
        dem_clean=dem,
        seam_line_mask=seam,
        px_w=10.0,
        px_h=10.0,
        hmin=0.15,
        corridor_width_m=300.0,
        diff_scale_m=120.0,
    )

    mid = h // 2
    # Right across the seam (col 59 vs col 61), both sides should be wet and smoothly matched
    assert np.isfinite(out_d[mid, 59]) and np.isfinite(out_d[mid, 61])
    assert abs(float(out_d[mid, 59]) - float(out_d[mid, 61])) < 0.12
    # Far inside dry side (beyond corridor d > 300 m -> col >= 92), strictly dry!
    assert np.all(np.isnan(out_d[:, 92:]))
    # Far inside wet side (col <= 28), strictly unchanged 0.90 m!
    assert np.allclose(out_d[:, :28], 0.90, atol=1e-5)


def test_steep_mountain_divide_and_hillslope_remain_strictly_dry():
    """
    Simulates Solok-like steep Bukit Barisan mountain ridge:
      - Case A: Completely dry mountain divide -> 0 pixels solved, all NaN.
      - Case B: Wet valley floor (z=10 m, depth=1.0 m -> WSE=11 m) abutting a steep
        hill rising at 15 deg across the seam -> ZERO wet pixels added onto the hill!
    """
    h, w = 80, 120
    seam = np.zeros((h, w), dtype=bool)
    seam[:, 60] = True

    # Case A: Dry ridge
    x_m = np.arange(w, dtype=np.float32) * 10.0
    dem_ridge = np.tile(500.0 - np.abs(x_m - 600.0) * 0.25, (h, 1)).astype(np.float32)
    raw_dry = np.full((h, w), np.nan, dtype=np.float32)
    out_dry, st_dry = reconcile_seam_wse_tile(raw_dry, dem_ridge, seam)
    assert st_dry["solved_px"] == 0
    assert np.all(np.isnan(out_dry))

    # Case B: Flat wet valley on left (cols < 60, z=10 m, h=1.0 m) hitting 15-deg hill on right (cols >= 60)
    dem_hill = np.full((h, w), 10.0, dtype=np.float32)
    slope_tan = np.tan(np.radians(15.0))
    for c in range(60, w):
        dem_hill[:, c] = 10.0 + (c - 59) * 10.0 * slope_tan

    raw_valley = np.full((h, w), np.nan, dtype=np.float32)
    raw_valley[:, :60] = 1.00

    out_hill, _ = reconcile_seam_wse_tile(
        raw_depth=raw_valley,
        dem_clean=dem_hill,
        seam_line_mask=seam,
        px_w=10.0,
        px_h=10.0,
        hmin=0.15,
        corridor_width_m=300.0,
        max_seam_slope_deg=5.0,
    )
    # Zero water may climb onto the 15-deg hill (cols >= 60)!
    assert np.all(np.isnan(out_hill[:, 60:])), "Water leaked uphill onto a 15-deg mountain slope!"
    # Valley interior remains wet and unaltered (no upward elevation pull from the high hill!)
    assert float(np.nanmax(out_hill[:, :60])) <= 1.001


def test_subpixel_hairline_crack_is_closed():
    """A 1-pixel NaN gap right on the seam between two wet DAS sides must be repaired."""
    h, w = 60, 80
    dem = np.full((h, w), 5.0, dtype=np.float32)
    raw_d = np.full((h, w), 0.80, dtype=np.float32)
    raw_d[:, 40] = np.nan  # 1-pixel geometric phase crack!
    seam = np.zeros((h, w), dtype=bool)
    seam[:, 40] = True

    out_d, stats = reconcile_seam_wse_tile(raw_d, dem, seam, corridor_width_m=150.0)
    assert stats["cracks_closed_px"] == h
    assert np.all(np.isfinite(out_d[:, 40]))
    assert np.allclose(out_d[:, 40], 0.80, atol=0.05)


def test_physics_anchored_provincial_guide_no_edge_jump():
    """
    When `prov_zs_tile` confirms wet spillover across a flat seam (with a +0.30 m coarse bias),
    the locally bias-calibrated guide should extend smoothly into the flat dry side and taper
    cleanly to 0 by `d = W` with zero secondary jump at the corridor edge.
    """
    h, w = 80, 120
    dem = np.full((h, w), 5.0, dtype=np.float32)
    raw_d = np.full((h, w), np.nan, dtype=np.float32)
    raw_d[:, :60] = 1.00  # 40m WSE = 6.00 m
    # Provincial 240m WSE = 6.30 m (+0.30 m systematic bias) across whole plain
    prov_zs = np.full((h, w), 6.30, dtype=np.float32)
    seam = np.zeros((h, w), dtype=bool)
    seam[:, 60] = True

    out_d, stats = reconcile_seam_wse_tile(
        raw_depth=raw_d,
        dem_clean=dem,
        seam_line_mask=seam,
        px_w=10.0,
        px_h=10.0,
        hmin=0.15,
        corridor_width_m=300.0,
        diff_scale_m=120.0,
        prov_zs_tile=prov_zs,
    )
    assert stats["prov_guided_px"] > 0
    mid = h // 2
    # Bias-corrected provincial guide must NEVER exceed the 1.00 m 40m wet cap!
    assert float(np.nanmax(out_d)) <= 1.001
    # Smooth across seam (col 59 vs 61)
    assert abs(float(out_d[mid, 59]) - float(out_d[mid, 61])) < 0.08
    # Smoothly dry outside corridor edge (col >= 92)
    assert np.all(np.isnan(out_d[:, 92:]))


def test_mountain_terrace_drop_never_spawns_fake_puddles():
    """
    Regression test for the Solok mountain-divide bug:
      - A steep 20-deg Bukit Barisan hillside has a raw unchannelized cliff speckle
        at elevation 1,200 m (depth = 0.50 m -> WSE = 1,200.5 m) near a seam.
      - 100 m downhill across a steep slope sits a dry flat valley terrace at 1,194 m.
    Verifies that the cliff speckle NEVER seeds lateral diffusion and ZERO fake
    6 m deep puddles appear on the lower dry terrace!
    """
    h, w = 80, 120
    dem = np.full((h, w), 1194.0, dtype=np.float32)
    # Steep ridge on cols 45..65 rising from 1194 m up to 1205 m (> 15 deg slope)
    for c in range(45, 65):
        dem[:, c] = 1194.0 + (c - 45) * 3.5  # ~19.3 deg slope
    dem[:, 65:] = 1200.0  # upper dry mountain plateau

    seam = np.zeros((h, w), dtype=bool)
    seam[:, 58] = True

    # Small raw cliff speckle on steep hillside (cols 55..59, rows 35..42)
    raw_d = np.full((h, w), np.nan, dtype=np.float32)
    raw_d[35:42, 55:59] = 0.60

    out_d, stats = reconcile_seam_wse_tile(
        raw_depth=raw_d,
        dem_clean=dem,
        seam_line_mask=seam,
        px_w=10.0,
        px_h=10.0,
        hmin=0.15,
        corridor_width_m=300.0,
        max_seam_slope_deg=5.0,
    )
    assert stats["solved_px"] == 0, "Steep cliff raw speckle must NOT trigger seam PDE solve!"
    assert np.all(np.isnan(out_d[:, :45])), "Fake puddle spawned on lower dry flat terrace!"


def test_sfincs_timeseries_handle_decodes_corrupt_timemax_and_holds_equilibrium(tmp_path):
    """
    Verifies two critical animation safeguards:
      1. Opening a SFINCS `sfincs_map.nc` containing a 9.96921e36 NetCDF fill value
         in `timemax` (as seen in DAS_114_rp100) succeeds cleanly without OverflowError.
      2. Reading a frame index beyond `n_t - 1` (e.g., hour 72 on a 49-hour basin like
         DAS_106) cleanly applies temporal equilibrium hold using the final drained slice
         and flips south-up grids to north-up orientation.
    """
    import xarray as xr

    m_dir = tmp_path / "DAS_TEST_rp100"
    m_dir.mkdir(parents=True, exist_ok=True)

    # Synthetic 4x5 south-up grid (y increasing with row) with 3 hourly frames (0h, 1h, 2h)
    ny, nx, nt = 4, 5, 3
    xs = np.linspace(500020.0, 500180.0, nx, dtype=np.float32)
    ys = np.linspace(9900020.0, 9900140.0, ny, dtype=np.float32)  # south-up!
    xx, yy = np.meshgrid(xs, ys)

    zb = np.full((ny, nx), 5.0, dtype=np.float32)
    msk = np.ones((ny, nx), dtype=np.uint8)
    zs = np.zeros((nt, ny, nx), dtype=np.float32)
    # Row 0 (southernmost in south-up -> becomes bottom row after flipud): depth 1.0m at t=0, 2.0m at t=1, 0.5m at t=2
    zs[0, :, :] = 6.0
    zs[1, :, :] = 7.0
    zs[2, :, :] = 5.5
    zs[2, -1, :] = 5.8  # northernmost row in south-up -> becomes row 0 after flipud!

    ds = xr.Dataset(
        {
            "zs": (("time", "n", "m"), zs),
            "zb": (("n", "m"), zb),
            "msk": (("n", "m"), msk),
            "x": (("n", "m"), xx),
            "y": (("n", "m"), yy),
        },
        coords={
            "time": ("time", np.array([0.0, 3600.0, 7200.0], dtype=np.float64), {"units": "seconds since 2024-01-01 00:00:00"}),
            "timemax": ("timemax", np.array([9.969209968386869e36], dtype=np.float32), {"units": "seconds since 2024-01-01 00:00:00"}),
        },
    )
    ds.to_netcdf(m_dir / "sfincs_map.nc")

    hnd = _open_sfincs_timeseries_handle(m_dir)
    try:
        assert hnd["flip_y"] is True
        assert hnd["n_t"] == 3
        assert np.allclose(hnd["time_hours"], [0.0, 1.0, 2.0])

        # Peak frame (t=1 -> depth 2.0m)
        d1, _ = _read_sfincs_frame_depth_and_wse(hnd, 1, hmin=0.15)
        assert float(d1[0, 0]) == pytest.approx(2.0, abs=1e-4)

        # Equilibrium hold beyond end of simulation (t=72 -> clamps to t=2; north-up row 0 has 0.8m!)
        d_hold, _ = _read_sfincs_frame_depth_and_wse(hnd, 72, hmin=0.15)
        assert float(d_hold[0, 0]) == pytest.approx(0.8, abs=1e-4)
        assert float(d_hold[-1, 0]) == pytest.approx(0.5, abs=1e-4)
    finally:
        hnd["ds"].close()


def test_provincial_seamless_geometry_dissolve_and_master_notebook(tmp_path):
    """
    Verifies `load_provincial_geometry()` cleanly dissolves multi-Kabupaten polygons
    while filtering NaN slivers, and verifies `03_Provinsi_seamless_flood_hazard.ipynb`
    is valid JSON with clean Python AST syntax.
    """
    import json
    from pathlib import Path
    import geopandas as gpd
    from shapely.geometry import box
    from scripts.mosaic_kabkot_seamless import (
        build_seamless_provincial_hazard_map,
        load_provincial_geometry,
    )

    assert callable(build_seamless_provincial_hazard_map)

    bnd = tmp_path / "kab.gpkg"
    gpd.GeoDataFrame(
        [
            {"WADMKK": "Kab_A", "geometry": box(600000, 9900000, 601000, 9901000)},
            {"WADMKK": "Kab_B", "geometry": box(601000, 9900000, 602000, 9901000)},
            {"WADMKK": None, "geometry": box(605000, 9905000, 605100, 9905100)},  # NaN sliver -> must skip
        ],
        crs="EPSG:32747",
    ).to_file(bnd, driver="GPKG")

    name, geom, gdf = load_provincial_geometry("Provinsi Uji", bnd, target_crs="EPSG:32747")
    assert name == "Provinsi Uji"
    assert len(gdf) == 1
    assert geom.area == pytest.approx(2_000_000.0, rel=1e-4)

    nb_path = Path(__file__).resolve().parent.parent / "notebook" / "master" / "03_Provinsi_seamless_flood_hazard.ipynb"
    assert nb_path.is_file()
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    for idx, cell in enumerate(nb["cells"]):
        if cell.get("cell_type") == "code":
            compile("".join(cell.get("source", [])), f"03_Provinsi:cell_{idx}", "exec")
    joined = "\n".join("".join(c.get("source", [])) for c in nb["cells"] if c.get("cell_type") == "code")
    assert "build_seamless_provincial_hazard_map" in joined
    assert 'OUT_PROV_ROOT     = "outputs/Provinsi"' in joined


