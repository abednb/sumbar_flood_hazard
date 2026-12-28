"""
test_national_tuning_and_river_burn.py
======================================
Regression and portability tests for National Indonesia v2.3 upgrades:
  1. Safe zero-extrapolation river burning & capped monotonic gorge breaching
     (`flood_core.burn_rivers_safe_into_dem`) — prevents hydromt_sfincs 1.2.2 -100m chasms.
  2. Indonesian Basin Archetypes & Per-DAS YAML Fine-Tuning Overrides (`scripts/tuning_config.py`).
  3. Province-agnostic auto-discovery (`find_elevation_dem_path`, `find_das_clusters_path`)
     simulating a colleague running a non-Sumbar province (e.g., Kalimantan Tengah) on another PC.
  4. Multi-profile river hydraulic geometry (`compute_river_hydraulic_geometry`).
  5. Master notebooks (`00_data_preparation.ipynb`, `01_sfincs_flood_hazard_run.ipynb`) JSON
     validity and Python AST syntax compilation.
"""

import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds
from shapely.geometry import LineString, Polygon

from scripts.flood_core import burn_rivers_safe_into_dem
from scripts.sfincs_standalone_pipeline import (
    DEFAULT_SFINCS_DOCKER_IMAGE,
    _apply_cnb_infiltration_to_case,
    compute_river_hydraulic_geometry,
    filter_pending_rps,
    find_das_clusters_path,
    find_elevation_dem_path,
    is_rp_output_complete,
    resolve_sfincs_command,
)
from scripts.tuning_config import (
    format_tuning_summary,
    get_river_profile_spec,
    load_archetypes_file,
    load_das_overrides,
    resolve_das_tuning,
    write_tuning_audit_json,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_safe_river_burn_breaches_gorge_dam_without_extrapolation_chasm(tmp_path):
    """
    Synthetic 10 m DEM of a steep river valley dropping from 80 m -> 40 m with:
      - an artificial +6 m FABDEM canyon-wall dam across the channel (col 25..28)
      - a huge +40 m ridge error along a secondary segment (testing breach cap)
    Verifies:
      1. The 6 m canyon-wall dam is cleanly breached downward.
      2. Carving NEVER exceeds (rivdph + max_gorge_breach_m) and NEVER creates negative pits.
      3. Non-river floodplain pixels remain bit-for-bit identical to the input DEM.
      4. `river_manning_chip.tif` stamps exact channel Manning's n inside rivers and NaN outside.
    """
    h, w = 60, 60  # 600 m x 600 m @ 10 m
    dem = np.zeros((h, w), dtype=np.float32)
    # Valley slopes smoothly eastward from 80 m (col 0) down to 21 m (col 59)
    for c in range(w):
        dem[:, c] = 80.0 - 1.0 * c

    # Add an artificial +6 m FABDEM canyon-wall dam blocking the river at cols 25..28
    # (natural floor at col 26 is 54 m -> raised to 60 m, blocking upstream 55 m flow!)
    dem[26:34, 25:29] += 6.0

    # Add an extreme +40 m ridge wall across a second river at row 48, cols 30..33
    dem[46:51, 30:34] += 40.0

    tr = from_bounds(0.0, 0.0, 600.0, 600.0, w, h)
    dem_in = tmp_path / "dem_chip.tif"
    dem_out = tmp_path / "dem_chip_burned.tif"
    man_out = tmp_path / "river_manning_chip.tif"

    prof = {
        "driver": "GTiff",
        "dtype": "float32",
        "nodata": -9999.0,
        "width": w,
        "height": h,
        "count": 1,
        "crs": "EPSG:32747",
        "transform": tr,
    }
    with rasterio.open(dem_in, "w", **prof) as dst:
        dst.write(dem, 1)

    # River 1 runs West->East along row 30 (y = 300 m) across the +6 m canyon dam
    # River 2 runs East->West (deliberately reversed!) along row 48 (y = 120 m) across the +40 m ridge
    rivers = gpd.GeoDataFrame(
        [
            {"NAMOBJ": "Batang Gorge", "REMARK": "Sungai", "rivwth": 20.0, "rivdph": 2.0, "manning": 0.035, "geometry": LineString([(20, 300), (580, 300)])},
            {"NAMOBJ": "Batang Ridge", "REMARK": "Sungai", "rivwth": 20.0, "rivdph": 2.0, "manning": 0.035, "geometry": LineString([(580, 120), (20, 120)])},
        ],
        crs="EPSG:32747",
    )

    stats = burn_rivers_safe_into_dem(
        dem_chip_path=dem_in,
        rivers_gdf=rivers,
        out_burned_dem_path=dem_out,
        out_river_manning_path=man_out,
        max_gorge_breach_m=8.0,
        min_bed_elev_m=-5.0,
    )
    assert stats["burned_pixels"] > 0
    assert stats["breached_segments"] > 0
    assert stats["max_carve_m"] <= 2.0 + 8.0 + 1e-3

    with rasterio.open(dem_out) as sd, rasterio.open(man_out) as sm:
        burned = sd.read(1)
        man = sm.read(1)

    # Invariant 1: Never raises terrain
    assert np.all(burned <= dem + 1e-5)
    # Invariant 2: Strictly bounded carve (zero runaway chasms!)
    carve = dem - burned
    assert float(np.max(carve)) <= 10.001, f"Carve exceeded rivdph + max_gorge_breach_m: {np.max(carve)}"
    assert float(np.min(burned)) >= -5.0, f"Unexpected negative chasm: {np.min(burned)}"
    # Invariant 3: The +6 m canyon dam (cols 25..28, raw 60 m at col 26) is breached down to
    # <= upstream river bed (col 24 = 56 m - 2 m = 54 m), completely removing the hydraulic dam!
    assert burned[30, 26] <= burned[30, 24] + 1e-4, f"6 m canyon dam still blocks upstream bed: dam={burned[30, 26]} vs up={burned[30, 24]}"
    assert float(dem[30, 26] - burned[30, 26]) >= 5.9, f"Expected >=6 m carve through dam, got {dem[30, 26] - burned[30, 26]}"
    # Invariant 4: The +40 m ridge at row 48, col 31 was capped strictly to <= 10 m carve (not tunneled 40 m!)
    assert carve[48, 31] <= 10.001
    # Invariant 5: Far-from-river floodplain (row 5, col 10) untouched bit-for-bit & manning is NaN
    assert burned[5, 10] == pytest.approx(dem[5, 10])
    assert np.isnan(man[5, 10])
    # Invariant 6: Inside river corridor, exact Manning's n = 0.035 stamped
    assert man[30, 20] == pytest.approx(0.035)


def test_indonesia_archetypes_and_override_precedence(tmp_path):
    archetypes, rprofs = load_archetypes_file()
    for req_arch in [
        "steep_coastal_volcanic",
        "large_intermontane_gorge",
        "flat_alluvial_peat_delta",
        "dense_urban_coastal_polder",
        "small_island_or_semi_arid",
    ]:
        assert req_arch in archetypes, f"Missing national archetype: {req_arch}"

    for req_rp in ["silted_alluvial", "incised_trunk", "mega_alluvial", "urban_channelized"]:
        spec = get_river_profile_spec(req_rp)
        assert spec["rivdph_trunk_m"] >= spec["rivdph_named_m"] >= spec["rivdph_small_m"] > 0

    # Verify template YAML parses cleanly
    tpl = load_das_overrides(PROJECT_ROOT / "configs" / "das_overrides_template.yml")
    assert tpl["das_overrides"] == {}

    # Verify Sumbar P2 overrides resolve identically across alias formats ('DAS_107' == '107' == 'DAS107')
    sumbar_yml = PROJECT_ROOT / "configs" / "das_overrides_sumbar.yml"
    c1 = resolve_das_tuning("DAS_107", overrides_yml=sumbar_yml)
    c2 = resolve_das_tuning("107", overrides_yml=sumbar_yml)
    c3 = resolve_das_tuning("DAS107", overrides_yml=sumbar_yml)
    assert c1["grid_res_m"] == c2["grid_res_m"] == c3["grid_res_m"] == 40
    assert c1["river_depth_trunk_m"] == c2["river_depth_trunk_m"] == c3["river_depth_trunk_m"] == pytest.approx(2.20)
    assert c1["river_width_trunk_m"] == pytest.approx(35.0)
    assert c1["river_manning_n"] == pytest.approx(0.035)
    assert c1["gorge_breach_max_m"] == c1["max_gorge_breach_m"] == pytest.approx(10.0)
    assert c1["recession_hours"] == 72
    assert c1["coastal_mhhw_m"] == pytest.approx(0.0)
    assert c1["rainfall_arf"] == pytest.approx(1.0)
    assert c1["max_wse_jump_m"] == pytest.approx(0.75)
    assert c1["resolution_preset"] == "highres_40m_10m"
    assert c1["safe_river_burn"] is True
    assert "DAS_107" in format_tuning_summary(c1)

    # Verify conservative DAS_104 Step-B pilot keeps coastal river depth/roughness while breaching 8m gorges
    # and enforces standardized 72h recession nationally!
    c104 = resolve_das_tuning("DAS_104", overrides_yml=sumbar_yml)
    assert c104["grid_res_m"] == 40
    assert c104["river_depth_trunk_m"] == pytest.approx(0.80)
    assert c104["river_width_trunk_m"] == pytest.approx(22.0)
    assert c104["river_manning_n"] == pytest.approx(0.045)
    assert c104["gorge_breach_max_m"] == pytest.approx(8.0)
    assert c104["recession_hours"] == 72
    assert c104["coastal_mhhw_m"] == pytest.approx(0.80)
    assert c104["max_wse_jump_m"] == pytest.approx(1.00)

    # Verify harmonized DAS_101 resolves to 40 m (matching all 17 Sumbar clusters)
    c101 = resolve_das_tuning("DAS_101", overrides_yml=sumbar_yml)
    assert c101["archetype"] == "steep_coastal_volcanic"
    assert c101["grid_res_m"] == 40
    assert c101["river_depth_trunk_m"] == pytest.approx(0.80)
    assert c101["gorge_breach_max_m"] == pytest.approx(0.0)
    assert c101["recession_hours"] == 72

    # Verify unlisted cluster still inherits default_archetype ('steep_coastal_volcanic', 80 m)
    c_healthy = resolve_das_tuning("DAS_999_UNLISTED", overrides_yml=sumbar_yml)
    assert c_healthy["archetype"] == "steep_coastal_volcanic"
    assert c_healthy["grid_res_m"] == 80
    assert c_healthy["river_depth_trunk_m"] == pytest.approx(0.80)
    assert c_healthy["river_manning_n"] == pytest.approx(0.045)
    assert c_healthy["gorge_breach_max_m"] == pytest.approx(0.0)
    assert c_healthy["recession_hours"] == 72

    # Verify explicit numeric kwargs beat YAML override (while recession_hours stays locked at 72h!)
    c_exp = resolve_das_tuning(
        "DAS_107",
        overrides_yml=sumbar_yml,
        explicit_overrides={"recession_hours": 96, "cn_amc_level": 2.5, "rainfall_arf": 0.90},
    )
    assert c_exp["recession_hours"] == 72
    assert c_exp["cn_amc_level"] == pytest.approx(2.5)
    assert c_exp["rainfall_arf"] == pytest.approx(0.90)

    # Verify legacy alias backward compatibility (`river_profile`, `resolution_preset`, `amc_condition`, `apply_arf`)
    c_legacy = resolve_das_tuning(
        "LEGACY_TEST",
        explicit_overrides={
            "resolution_preset": "highres_40m_10m",
            "river_profile": "incised_trunk",
            "amc_condition": "amc2",
            "apply_arf": True,
        },
    )
    assert c_legacy["grid_res_m"] == 40
    assert c_legacy["river_depth_trunk_m"] == pytest.approx(2.20)
    assert c_legacy["river_manning_n"] == pytest.approx(0.035)
    assert c_legacy["cn_amc_level"] == pytest.approx(2.0)
    assert c_legacy["apply_arf"] is True
    assert c_legacy["rainfall_arf"] is None

    # Verify audit JSON persistence
    audit_p = write_tuning_audit_json(c1, tmp_path / "tuning_parameters.json")
    loaded = json.loads(audit_p.read_text(encoding="utf-8"))
    assert loaded["das_id"] == "DAS_107"
    assert loaded["river_depth_trunk_m"] == pytest.approx(2.20)
    assert loaded["gorge_breach_max_m"] == pytest.approx(10.0)


def test_portable_province_auto_discovery_on_other_pc(tmp_path, monkeypatch):
    """
    Simulates a colleague cloning the repo on another PC for Central Kalimantan
    (ZERO Sumbar files present): verifies auto-discovery finds single DEM & DAS GPKG cleanly
    and raises ValueError if ambiguous multiple files exist.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data_raw" / "fabdem").mkdir(parents=True)
    (tmp_path / "data" / "das_clusters").mkdir(parents=True)

    kalteng_dem = tmp_path / "data_raw" / "fabdem" / "FABDEM30m_Kalteng.tif"
    kalteng_dem.write_bytes(b"placeholder")
    # Visualization derivatives (e.g. hillshade) must be ignored during auto-discovery
    (tmp_path / "data_raw" / "fabdem" / "fabdem30_hillshade.tif").write_bytes(b"placeholder")
    kalteng_das = tmp_path / "data" / "das_clusters" / "kalteng_das_cluster.gpkg"
    gpd.GeoDataFrame(
        [{"ID_Cluster": "Kapuas_01", "geometry": Polygon([(0, 0), (1000, 0), (1000, 1000), (0, 1000)])}],
        crs="EPSG:32749",
    ).to_file(kalteng_das, driver="GPKG")

    assert find_elevation_dem_path("auto") == kalteng_dem.resolve()
    assert find_das_clusters_path("auto") == kalteng_das.resolve()

    # Adding a second ambiguous DEM must raise ValueError rather than silently guessing
    (tmp_path / "data_raw" / "fabdem" / "DEMNAS_Kalteng.tif").write_bytes(b"placeholder")
    with pytest.raises(ValueError, match="Multiple DEM rasters"):
        find_elevation_dem_path("auto")


def test_river_hydraulic_geometry_profiles():
    gdf = gpd.GeoDataFrame(
        [
            {"NAMOBJ": "Sungai Kapuas", "REMARK": "Sungai", "SHAPE_Leng": 5000.0, "geometry": LineString([(0, 0), (5000, 0)])},
            {"NAMOBJ": "Anak Sungai", "REMARK": "Alur Sungai", "SHAPE_Leng": 800.0, "geometry": LineString([(0, 100), (800, 100)])},
            {"NAMOBJ": None, "REMARK": "Alur Sungai", "SHAPE_Leng": 300.0, "geometry": LineString([(0, 200), (300, 200)])},
        ],
        crs="EPSG:32749",
    )

    silted = compute_river_hydraulic_geometry(gdf, river_polygons_gpkg=None, river_profile="silted_alluvial")
    incised = compute_river_hydraulic_geometry(gdf, river_polygons_gpkg=None, river_profile="incised_trunk")
    mega = compute_river_hydraulic_geometry(gdf, river_polygons_gpkg=None, river_profile="mega_alluvial")

    assert silted["rivdph"].tolist() == [0.80, 0.55, 0.35]
    assert incised["rivdph"].tolist() == [2.20, 1.20, 0.50]
    assert mega["rivdph"].tolist() == [3.00, 1.50, 0.60]
    assert silted["manning"].iloc[0] == pytest.approx(0.045)
    assert incised["manning"].iloc[0] == pytest.approx(0.035)
    assert mega["manning"].iloc[0] == pytest.approx(0.032)

    # Direct numeric overrides preserve exact coastal baseline when equal to 0.80/22.0/0.045
    coastal_num = compute_river_hydraulic_geometry(
        gdf,
        river_polygons_gpkg=None,
        river_depth_trunk_m=0.80,
        river_width_trunk_m=22.0,
        river_manning_n=0.045,
    )
    assert coastal_num["rivdph"].tolist() == [0.80, 0.55, 0.35]
    assert coastal_num["rivwth"].tolist() == [22.0, 15.0, 8.0]
    assert coastal_num["manning"].iloc[0] == pytest.approx(0.045)

    # Custom direct numeric overrides scale tributaries smoothly
    custom_num = compute_river_hydraulic_geometry(
        gdf,
        river_polygons_gpkg=None,
        river_depth_trunk_m=2.00,
        river_width_trunk_m=30.0,
        river_manning_n=0.032,
    )
    assert custom_num["rivdph"].iloc[0] == pytest.approx(2.00)
    assert custom_num["rivdph"].iloc[0] > custom_num["rivdph"].iloc[1] > custom_num["rivdph"].iloc[2] >= 0.30
    assert custom_num["rivwth"].iloc[0] == pytest.approx(30.0)
    assert custom_num["rivwth"].iloc[0] > custom_num["rivwth"].iloc[1] > custom_num["rivwth"].iloc[2] >= 8.0
    assert custom_num["manning"].iloc[0] == pytest.approx(0.032)


def test_continuous_cn_amc_level_monotonic_retention(tmp_path):
    """
    Verifies continuous numeric `cn_amc_level` (1.0=dry .. 2.0=normal .. 2.5=wet .. 3.0=saturated)
    produces strictly decreasing soil retention S_max as soil wetness increases.
    """
    import xarray as xr
    import rioxarray  # noqa: F401
    import hydromt  # noqa: F401

    ny, nx = 8, 8
    xs = np.arange(0, nx * 100, 100, dtype=np.float64) + 50.0
    ys = np.arange(0, ny * 100, 100, dtype=np.float64) + 50.0
    tr = from_bounds(0.0, 0.0, nx * 100.0, ny * 100.0, nx, ny)

    cn2_arr = np.full((ny, nx), 75.0, dtype=np.float32)
    cn3_arr = np.clip((23.0 * cn2_arr) / (10.0 + 0.13 * cn2_arr), 1.0, 100.0).astype(np.float32)
    prof = {
        "driver": "GTiff",
        "dtype": "float32",
        "nodata": -9999.0,
        "width": nx,
        "height": ny,
        "count": 1,
        "crs": "EPSG:32747",
        "transform": tr,
    }
    cn2_p = tmp_path / "cn_amc2_100m.tif"
    cn3_p = tmp_path / "cn_amc3_100m.tif"
    with rasterio.open(cn2_p, "w", **prof) as dst:
        dst.write(cn2_arr, 1)
    with rasterio.open(cn3_p, "w", **prof) as dst:
        dst.write(cn3_arr, 1)

    msk_da = xr.DataArray(
        np.ones((ny, nx), dtype=np.uint8),
        coords={"y": ys[::-1], "x": xs},
        dims=("y", "x"),
    )
    msk_da.raster.set_crs("EPSG:32747")
    grid_ds = xr.Dataset({"msk": msk_da})
    grid_ds.raster.set_crs("EPSG:32747")

    written = {}

    class _DummyRegGrid:
        def write_map(self, fn, data, mask, dtype="f4"):
            written[Path(fn).name] = np.array(data, dtype=np.float32)

    class _DummySf:
        grid = grid_ds
        mask = msk_da
        reggrid = _DummyRegGrid()

    smax_means = {}
    for lvl in (1.0, 2.0, 2.5, 3.0):
        case_dir = tmp_path / f"case_{lvl}"
        case_dir.mkdir()
        (case_dir / "sfincs.inp").write_text("mmax = 8\nnmax = 8\n", encoding="utf-8")
        written.clear()
        _apply_cnb_infiltration_to_case(
            case_dir=case_dir,
            sf=_DummySf(),
            cn_tif=cn3_p if lvl >= 3.0 else cn2_p,
            ks_recovery_mmhr=0.5,
            cn_amc_level=lvl,
            cn_amc2_tif=cn2_p,
            cn_amc3_tif=cn3_p,
        )
        smax_means[lvl] = float(written["sfincs.smax"].mean())
        assert float(written["sfincs.ks"].mean()) == pytest.approx(0.5)

    assert smax_means[1.0] > smax_means[2.0] > smax_means[2.5] > smax_means[3.0] > 0.0


@pytest.mark.parametrize("nb_name", ["00_data_preparation.ipynb", "01_sfincs_flood_hazard_run.ipynb"])
def test_master_notebooks_valid_json_and_python_syntax(nb_name):
    nb_path = PROJECT_ROOT / "notebook" / "master" / nb_name
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert "cells" in nb and len(nb["cells"]) >= 10
    all_code = []
    for idx, cell in enumerate(nb["cells"]):
        if cell.get("cell_type") == "code":
            src = "".join(cell.get("source", []))
            compile(src, f"{nb_name}:cell_{idx}", "exec")
            all_code.append(src)
    joined = "\n".join(all_code)
    assert "FINE-TUNING LEVER" in joined
    if nb_name == "01_sfincs_flood_hazard_run.ipynb":
        assert "resolve_das_tuning" in joined
        assert "DAS_OVERRIDES_YML" in joined
        # Verify 100% numeric user-facing tuning controls (zero True/False switches in Cell 02)
        for key in (
            "GRID_RES_M",
            "RIVER_DEPTH_TRUNK_M",
            "RIVER_WIDTH_TRUNK_M",
            "RIVER_MANNING_N",
            "GORGE_BREACH_MAX_M",
            "RAINFALL_ARF",
            "CN_AMC_LEVEL",
            "COASTAL_MHHW_M",
            "MAX_WSE_JUMP_M",
        ):
            assert key in joined, f"Missing numeric lever {key} in 01_sfincs_flood_hazard_run.ipynb"
        cell02_src = "".join(nb["cells"][2].get("source", []))
        assert "SAFE_RIVER_BURN" not in cell02_src
        assert "APPLY_ARF" not in cell02_src
        assert "RECESSION_HOURS = 72" in cell02_src
        assert '"recession_hours":' not in cell02_src


def test_colab_batch_runner_notebook_valid_json_and_python_syntax():
    """
    Verifies `notebook/master/000_colab_sfincs_batch_runner.ipynb` parses as valid nbformat JSON,
    compiles cleanly as Python AST, enforces standardized 72h recession, and uses Linux/Colab
    solver resolution + Drive auto-resume checkpointing.
    """
    nb_path = PROJECT_ROOT / "notebook" / "master" / "000_colab_sfincs_batch_runner.ipynb"
    assert nb_path.is_file(), "Missing 000_colab_sfincs_batch_runner.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert "cells" in nb and len(nb["cells"]) >= 12
    all_code = []
    for idx, cell in enumerate(nb["cells"]):
        if cell.get("cell_type") == "code":
            src = "".join(cell.get("source", []))
            compile(src, f"000_colab_sfincs_batch_runner.ipynb:cell_{idx}", "exec")
            all_code.append(src)
    joined = "\n".join(all_code)
    for token in (
        "GITHUB_REPO_URL",
        "USE_GITHUB_CODE",
        "abednb/sumbar_flood_hazard",
        "RECESSION_HOURS = 72",
        "filter_pending_rps",
        "is_rp_output_complete",
        "resolve_sfincs_command",
        "SKIP_COMPLETED_ON_DRIVE",
        "deltares/sfincs-cpu:sfincs-v2.4.0-Galibier-Release",
    ):
        assert token in joined, f"Expected token '{token}' in 000_colab_sfincs_batch_runner.ipynb"


def test_resolve_sfincs_command_linux_skips_exe_and_uses_udocker(tmp_path, monkeypatch):
    """
    Verifies OS-aware solver detection across Linux/Colab and Windows:
      - On Linux/Colab, Windows `bin/sfincs.exe` and `SFINCS_PATH=...sfincs.exe` are NEVER chosen.
      - When `udocker` is installed on Linux/Colab, resolves `--workdir=/data` with OMP threads
        and either the default v2.4.0 Galibier image or a pre-created `SFINCS_UDOCKER_CONTAINER`.
      - When a native Linux `bin/sfincs` exists, Linux prefers it (`backend='native'`).
      - On Windows (`platform='win32'`), `bin/sfincs.exe` is selected (`backend='native'`).
    """
    import shutil

    monkeypatch.chdir(tmp_path)
    (tmp_path / "bin").mkdir()
    win_exe = tmp_path / "bin" / "sfincs.exe"
    win_exe.write_bytes(b"MZ_dummy_windows_pe")
    model_dir = tmp_path / "models" / "DAS_104_rp100"
    model_dir.mkdir(parents=True)

    # Simulate Linux/Colab environment with a leftover Windows SFINCS_PATH in .env
    monkeypatch.setenv("SFINCS_PATH", str(win_exe))
    monkeypatch.setenv("OMP_NUM_THREADS", "8")
    monkeypatch.delenv("SFINCS_UDOCKER_CONTAINER", raising=False)
    monkeypatch.delenv("SFINCS_DOCKER_IMAGE", raising=False)

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/udocker" if name == "udocker" else None)

    cmd, backend = resolve_sfincs_command(model_dir, platform="linux")
    assert backend == "udocker"
    assert not any(arg.lower().endswith(".exe") for arg in cmd)
    assert "--workdir=/data" in cmd
    assert "OMP_NUM_THREADS=8" in cmd
    assert "OMP_WAIT_POLICY=PASSIVE" in cmd
    assert "--rm" in cmd
    assert DEFAULT_SFINCS_DOCKER_IMAGE in cmd

    # Reusable pre-created udocker container skips `--rm` and targets container name directly
    monkeypatch.setenv("SFINCS_UDOCKER_CONTAINER", "sfincs_v240")
    cmd_c, backend_c = resolve_sfincs_command(model_dir, platform="linux")
    assert backend_c == "udocker"
    assert "--rm" not in cmd_c
    assert cmd_c[-1] == "sfincs_v240"

    # Native Linux binary in bin/sfincs takes priority over udocker
    linux_bin = tmp_path / "bin" / "sfincs"
    linux_bin.write_bytes(b"\x7fELF_dummy_linux_bin")
    cmd_nat, backend_nat = resolve_sfincs_command(model_dir, platform="linux")
    assert backend_nat == "native"
    assert Path(cmd_nat[0]).resolve() == linux_bin.resolve()

    # Windows selects bin/sfincs.exe cleanly
    cmd_win, backend_win = resolve_sfincs_command(model_dir, platform="win32")
    assert backend_win == "native"
    assert Path(cmd_win[0]).resolve() == win_exe.resolve()


def test_rp_auto_resume_completeness_checks(tmp_path):
    """
    Verifies crash/timeout-safe auto-resume checkpointing:
    an RP is only treated as complete when all 4 core files exist and are non-empty.
    """
    assert not is_rp_output_complete("DAS_104", "rp100", output_maps_dir=tmp_path)

    rp100_dir = tmp_path / "DAS_104" / "rp100"
    rp100_dir.mkdir(parents=True)
    req_files = [
        "DAS104_RP100_Flood_Depth.tif",
        "DAS104_RP100_FloodHazard_Classes.tif",
        "DAS104_RP100_FloodHazard_Index.tif",
        "qa_report.json",
    ]
    # Write 3 of 4 -> still incomplete
    for fn in req_files[:3]:
        (rp100_dir / fn).write_bytes(b"nonempty")
    assert not is_rp_output_complete("DAS_104", "rp100", output_maps_dir=tmp_path)

    # 4th file exists but is 0 bytes (corrupted/interrupted write) -> still incomplete
    (rp100_dir / req_files[3]).write_bytes(b"")
    assert not is_rp_output_complete("DAS_104", "rp100", output_maps_dir=tmp_path)

    # All 4 files non-empty -> complete!
    (rp100_dir / req_files[3]).write_text('{"all_passed": true}', encoding="utf-8")
    assert is_rp_output_complete("DAS_104", "rp100", output_maps_dir=tmp_path)

    pending, completed = filter_pending_rps(
        "DAS_104",
        ["rp2", "rp50", "rp100"],
        output_maps_dir=tmp_path,
        skip_completed=True,
    )
    assert pending == ["rp2", "rp50"]
    assert completed == ["rp100"]

    pending_all, completed_none = filter_pending_rps(
        "DAS_104",
        ["rp2", "rp50", "rp100"],
        output_maps_dir=tmp_path,
        skip_completed=False,
    )
    assert pending_all == ["rp2", "rp50", "rp100"]
    assert completed_none == []
