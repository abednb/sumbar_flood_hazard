---
name: hydromt-sfincs
description: Official HydroMT 0.10.1 and SFINCS 2.4.0 standalone direct rainfall-on-grid 2D flood hazard modeling workflow skill with subgrid hypsometry, Kementan soil infiltration, river burning, and flood hazard classification.
---

# HydroMT-SFINCS Standalone 2D Flood Hazard Modeling Skill

This skill provides reproducible, high-performance workflows for configuring, building, executing, and post-processing **Deltares SFINCS** (Super-Fast INundation of CoastS and riverS, v2.4.0 Galibier Release) standalone direct rainfall-on-grid models using **HydroMT 0.10.1** and **hydromt-sfincs 1.2.2** under Windows PowerShell and `uv`.

---

## 1. Environment & Python Execution

Always execute scripts and notebooks inside the pinned workspace environment using `.\.venv\Scripts\python.exe` or `uv run`:

```powershell
# Verify HydroMT and SFINCS plugin
.\.venv\Scripts\python.exe -c "import hydromt, hydromt_sfincs; print(f'HydroMT: {hydromt.__version__}, SFINCS: {hydromt_sfincs.__version__}')"
```

Environment variables for GDAL/PROJ and the native SFINCS solver are managed centrally by `scripts/_env.py`:
- `PROJ_DATA`: `.\.venv\Lib\site-packages\rasterio\proj_data`
- `GDAL_DATA`: `.\.venv\Lib\site-packages\rasterio\gdal_data`
- `SFINCS_PATH`: `bin/sfincs.exe` (OpenMP 64-bit solver)

---

## 2. End-to-End Pipeline Workflow

### Step 1: Spatial Data Preparation & Chipping
Extract the watershed boundary, DEM window chip, conditioned river centerlines with hydraulic geometry, and the local data catalog:

```python
from scripts.sfincs_standalone_pipeline import build_sfincs_standalone

# Builds the base SFINCS model domain for a cluster (e.g. DAS_101)
model_root = build_sfincs_standalone(
    das_id="DAS_101",
    output_dir="models_sfincs_standalone",
    config_fn="configs/sfincs_standalone_build_80m_fast.yml",
    data_catalog_fn="data_catalog_sfincs.yml",
    das_clusters_gpkg="data/das_clusters/sumbar_das_cluster.gpkg",
    force_overwrite=True,
)
```

**Underlying Physics & QA Gates (National v2.3 Portable Standard — `scripts/flood_core.py`)**:
- **Indonesian Auto-UTM**: Automatic UTM zone detection (`EPSG:32646–32754` via `scripts/geo_utils.py`).
- **Active Watershed Mask & DEM Sanitization**: Strictly bounded to `das_region` (`setup_mask_active: mask: das_region, reset_mask: true`) so outside-basin and ocean cells remain inactive (`msk=0`). Native 30 m FABDEM chips (`v4_vrt_`) undergo strict NoData sanitization (`sanitize_dem_array`: strips `<= -500 m`, `>= 1e6`) and local coastal ocean fill (`fill_coastal_nodata_block`: `< 5.0 m -> 0.0 m`).
- **Major Caldera Lake Drainage & DEM-Directed Outflows**: Major permanent lakes (`>= 5.0 km²`, e.g., Danau Maninjau, Danau Singkarak) have strictly interior cores (`buffer(-dx)`) eroded to `msk=0` with free-draining `msk=3` shoreline rings inside `data/lake.gpkg` (`extract_major_lake_cores_and_masks`). Perimeter transboundary river crossings (`detect_domain_outflows`) are verified downhill against the DEM (`inflow_rise_thresh_m=2.0 m`), preserve steep coastal headland mouths, and stamp `msk=3` with scale-aware buffers (`max(300 m, 1.5 * dx)`, `all_touched=True`).
- **Dual-Scale Subgrid Hypsometry**:
  - **Per-DAS / *Kabupaten* (`1:25,000`, `10 m` output)**: 80 m default (`configs/sfincs_standalone_build_80m_fast.yml`) or 40 m urban (`configs/sfincs_standalone_build.yml`) flux mesh with 10 m subgrid tables.
  - **Unified Provincial (`1:250,000`, `30 m` output)**: 240 m (`configs/sfincs_standalone_build_sumbar_provincial.yml`) or 120 m (`configs/sfincs_standalone_build_sumbar_120m.yml`) flux mesh with 30 m native FABDEM subgrid tables via `scripts/provincial_domain.py`.
- **Manning Roughness**: Integer-coded BIG RBI land cover (`data/landcover_rbi.tif`) with `lookup_tables/manning_lookup.csv` & canonical 15-class `lookup_tables/national_rbi_lookup.csv`.
- **Safe Zero-Extrapolation River Burning & Gorge Breaching (`burn_rivers_safe_into_dem` in `scripts/flood_core.py`)**: Replaces `hydromt_sfincs 1.2.2`'s steep-slope `interp1d(..., fill_value="extrapolate")` chasm bug with tiled, bounded channel burning (`dem_chip_burned.tif` + `river_manning_chip.tif`) and optional capped monotonic downstream gorge breaching (`gorge_breach_max_m`) with direct numeric channel geometry (`river_depth_trunk_m`, `river_width_trunk_m`, `river_manning_n`), enhanced with BIG RBI polygon widths (`data/rivers_ar.gpkg`). Post-processing strictly downscales `zsmax` onto pristine unburned `dem_chip.tif` via `WarpedVRT`.
- **100% Pure-Numeric National Fine-Tuning (`scripts/tuning_config.py`, `configs/indonesia_basin_archetypes.yml`, `configs/das_overrides_*.yml`)**: Portable across all 38 Indonesian provinces with zero `True/False` toggles, standardized locked `72 h` recession, and auditable `outputs/<DAS>/<rp>/tuning_parameters.json`.
- **CNB Infiltration**: SFINCS `v2.4.0+` Curve Number with Recovery (`smaxfile`/`sefffile`/`ksfile` in meters from `data/cn_amc2_100m.tif` & `data/cn_amc3_100m.tif`; NEVER use legacy `scsfile` in `v2.4.0`!).
- **Boundary Conditioning**: Coastal waterlevel boundaries (`msk=2`) forced with MHHW (`+0.80 m`) via native `sfincs.bnd`/`sfincs.bzs`, paired with DEM-directed `msk=3` outflows.
- **Build-Time & Subgrid QA**: Verifies non-uniform roughness, masked domain, boundary presence, depth peak timing, and exact subgrid hypsometric storage volume (`sfincs_subgrid.nc`).

---

### Step 2: Standardized 72-Hour Recession Direct Rainfall Forcing (Design Storms & Historical Events)
Apply 24-hour design storm hyetographs (`rp2`–`rp100`) or multi-day historical event reconstructions (e.g., `senyar2025` prepared via `notebook/master/00_senyar_rainfall_data_preparation.ipynb`; Huffman et al., 2023; Funk et al., 2015) padded with a **standardized locked `72-hour` zero-intensity recession** (`96 h` total for 24 h storms; `240 h` for 168 h events). Coastal land-mask NaNs in coarse `0.05°` CHIRPS grids (`<= 25%` of active domain) are repaired automatically from nearest land pixels.

```python
from scripts.sfincs_standalone_pipeline import prepare_sfincs_direct_rain_forcing

prepare_sfincs_direct_rain_forcing(
    das_id="DAS_101",
    return_periods=["rp100"],
    base_model_dir="models_sfincs_standalone",
    rainfall_dir="data/rainfall",
    storm_hours=24,
    recession_hours=72,         # Standardized locked 72-hour national recession
    infiltration_mode="cnb",    # USDA-NRCS smax/seff/ks (never legacy scsfile in v2.4.0)
    coastal_mhhw_m=0.80,        # Coastal MHHW tidal backwater on msk=2 cells (0.0 for inland)
    rainfall_arf=1.00,          # Direct numeric areal rainfall multiplier
    alpha=0.65,
    huthresh=0.02,
    viscosity=0,
    tref="20240101 000000",
    tstart="20240101 000000",
)
```

**Quality Controls**:
- Rainfall CRS detected from NetCDF coordinates (EPSG:4326).
- Bounding box checked to cover the active model domain.
- Active cells checked for NaN (raises error if missing) and zero total.
- Explicit zeros padded up to `tstop` to prevent constant-tail rain holding.
- Forcing volume conservation check: domain-mean padded rainfall matches design depth within $\pm 1\%$.
- `dtmaxout` configured to full simulation length so peak water levels (`zsmax`) encompass both storm peak and downstream floodplain recession.

---

### Step 3: Hydrodynamic Simulation Solver
Execute the native Windows 64-bit SFINCS executable with live progress tracking:

```python
from scripts.sfincs_standalone_pipeline import run_sfincs_model

run_sfincs_model(
    das_id="DAS_101",
    rp="rp100",
    base_model_dir="models_sfincs_standalone",
    sfincs_exe="bin/sfincs.exe",
)
```

---

### Step 4: Unified Hydrostatic Downscaling on Unburned Ground (15 cm Floor), Separated Official MMU Profiles & Flood Hazard Classification
Both per-DAS (`10 m`, `1:25,000`) and unified provincial (`30 m`, `1:250,000`) workflows invoke the same memory-safe tiled core (`postprocess_sfincs_hazard_unified` in `scripts/flood_core.py`, `TILE_SIZE = 2048`, `< 1.5 GB` RAM) with **one-sided cliff-guarded bilinear downscaling onto pristine unburned `dem_chip.tif`**, strict **`hmin = 0.15 m` (15 cm)** floor across Depth/FHI/Classes (Wing et al., 2018), pure edge-NaN recovery (`freeboard_m = 0.0`), three-tier **Van Zuidam (1985)** slope protection (`5°/8°/15°` protecting BIG RBI rivers), and separated statutory Indonesian MMU profiles (`MMU_PROFILES`):

```python
# Option A: Per-DAS / Kabupaten (1:25,000, 10 m output; 1:50,000 MMU standard — SNI 6502.3:2010, BIG 18/2021)
from scripts.sfincs_standalone_pipeline import postprocess_sfincs_hazard

postprocess_sfincs_hazard(
    das_id="DAS_101",
    rp="rp100",
    base_model_dir="models_sfincs_standalone",
    output_maps_dir="outputs",
    hmin=0.15,
    freeboard_m=0.0,
    max_ext_dist_m=80.0,
    mmu_scale="1:50000",
    hole_mmu_ha=1.00,
    island_mmu_ha=1.00,
    hillslope_mmu_ha=1.00,
    min_hole_ha=0.09,
    max_wse_jump_m=1.0,
    hillslope_slope_deg=5.0,
    max_slope_deg=8.0,
    steep_cliff_deg=15.0,
    bridge_radius=3,
    smooth_sigma=1.0,
    tile_size=2048,
    cosmetic=False,
    classification_method="depth",
)

# Option B: Unified Provincial Sumbar (1:250,000, 30 m output — SNI 6502.4:2010, BIG 18/2021)
from scripts.provincial_domain import postprocess_sfincs_hazard_tiled

postprocess_sfincs_hazard_tiled(
    das_id="SUMBAR_ALL",
    rp="rp100",
    base_model_dir="models_sfincs_standalone",
    output_maps_dir="outputs/Sumbar_All",
    hmin=0.15,
    freeboard_m=0.0,
    max_ext_dist_m=80.0,
    mmu_scale="1:250000",
    hole_mmu_ha=1.56,
    island_mmu_ha=1.56,
    hillslope_mmu_ha=1.56,
    min_hole_ha=0.09,
    max_wse_jump_m=1.0,
    hillslope_slope_deg=5.0,
    max_slope_deg=8.0,
    steep_cliff_deg=15.0,
    bridge_radius=3,
    smooth_sigma=1.0,
    tile_size=2048,
    classification_method="depth",
)
```

**Official Indonesian MMU Profiles (`flood_core.MMU_PROFILES`)**:
- **`1:25,000` (*Kabupaten/Kota*, `10 m` output)**: `1.00 ha` (`1:50,000` MMU standard: `2 mm × 2 mm = 100 m × 100 m`; **SNI 6502.3:2010**, **Peraturan BIG No. 18/2021**) + `0.09 ha` (`30 m × 30 m`) sub-DEM pinhole floor (**Hawker et al., 2022**).
- **`1:250,000` (Provincial, `30 m`)**: `1.56 ha` (`0.5 mm × 0.5 mm = 125 m × 125 m` digital raster MMU; **SNI 6502.4:2010**, **Peraturan BIG No. 18/2021**; retains `88.4%` of QField hits vs. `78.3%` at `6.25 ha`) + `0.09 ha` sub-DEM pinhole floor.

**Flood Hazard Classes (Kelas Bahaya Banjir + 15 cm Minimum Flood Depth Cutoff)**:
- **Class 0 (Dry / Below 15 cm Hazard Cutoff)**: $h < 0.15\text{ m}$
- **Class 1 (Rendah / Low Hazard)**: $0.15\text{ m} \le h < 0.76\text{ m}$
- **Class 2 (Sedang / Medium Hazard)**: $0.76\text{ m} \le h \le 1.50\text{ m}$
- **Class 3 (Tinggi / High Hazard)**: $h > 1.50\text{ m}$

**Artifact Outputs**:
- `outputs/<DAS>/<rp>/<DAS_TAG>_<RP_TAG>_Flood_Depth_raw.tif`: Direct downscaled depth before filtering.
- `outputs/<DAS>/<rp>/<DAS_TAG>_<RP_TAG>_Flood_Depth.tif`: Hydrostatically reconstructed flood depth (wet only where $z_s > z_{\text{DEM}}$, embedded with `mmu_scale`, `mmu_standard`, `unified_engine="v2.2"` GeoTIFF tags).
- `outputs/<DAS>/<rp>/<DAS_TAG>_<RP_TAG>_FloodHazard_Classes.tif`: 3-class Flood Hazard Classification (with companion `.qml`).
- `outputs/<DAS>/<rp>/<DAS_TAG>_<RP_TAG>_FloodHazard_Index.tif`: Continuous Fuzzy Large Flood Hazard Index ($0.0 - 1.0$, with companion `.qml`).
- `outputs/<DAS>/<rp>/qa_report.json`: QA check outputs (roughness, active mask & boundaries, depth-based peak timing, storage volume balance).
- `outputs/<DAS>/<rp>/survey_validation.json`: QField ground truth contingency and outlier-filtered RMSE metrics.

---

### Step 5: Flood Wave Propagation Animation
Render a dynamic multi-layer satellite GIF showing flood wave propagation (`hmin=0.15` aligned with hazard cutoff):

```python
from scripts.sfincs_standalone_pipeline import create_sfincs_flood_animation

create_sfincs_flood_animation(
    das_id="DAS_101",
    rp="rp100",
    base_model_dir="models_sfincs_standalone",
    output_maps_dir="outputs",
    fps=2,
    hmin=0.15,
    vmax=3.0,
)
```

---

## 3. Future Work / Hydro-Meteorological Coupling
Coupling 1D distributed hydrological rainfall-runoff models (e.g. Deltares Wflow.jl) to provide boundary hydrographs for major transboundary river inflows into SFINCS can be configured via `setup_river_inflow` and `bws_inflow_hydrographs` when streamflow records become available.

---

## 4. References
- **Peraturan Kepala BNPB No. 02 Tahun 2012** (*Pedoman Umum Pengkajian Risiko Bencana*); **SNI 6502.3:2010**; **SNI 6502.4:2010**; **Peraturan BIG No. 18 Tahun 2021**; see `docs/PIPELINE.md` for full scientific bibliography.
