# TUTORIAL — Running Standalone HydroMT-SFINCS Flood Modeling

This tutorial guides you step-by-step through executing the complete **Unified Standalone HydroMT-SFINCS 2D Flood Hazard Modeling Pipeline (v2.2)** for both:
* **Per-DAS / *Kabupaten* Mapping (`1:50,000`, `10 m` output, `1.00 ha` MMU)**: across all **17 watershed clusters** (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) via [`01_sfincs_flood_hazard_run.ipynb`](../notebook/master/01_sfincs_flood_hazard_run.ipynb).
* **Unified Provincial Mapping (`1:250,000`, `30 m` output, `1.56 ha` MMU)**: across the entire **Provinsi Sumatera Barat** (`SUMBAR_ALL`, `~45,216.5 km²`) on one continuous mesh via [`02_sfincs_flood_hazard_sumbar_all.ipynb`](../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).

---

## 🗺️ Workflow Overview

```mermaid
graph TD
    A["notebook/master/00_data_preparation.ipynb"] -->|"Synthesize Infiltration & Roughness"| B["data/ & data_catalog_sfincs.yml"]
    B --> C1["01_sfincs_flood_hazard_run.ipynb (1:50k, 10 m)"]
    B --> C2["02_sfincs_flood_hazard_sumbar_all.ipynb (1:250k, 30 m)"]
    C1 & C2 -->|"Step 1: Sanitized DEM + Masked Base + Lake Cores + Outflows"| D["models_sfincs_standalone/{DAS_XXX|SUMBAR_ALL}"]
    D -->|"Step 2: Direct Rain + Auto-Recession (24-60h) + CNB + MHHW"| E["models_sfincs_standalone/{DAS_XXX|SUMBAR_ALL}_rpYY"]
    E -->|"Step 3: Native SFINCS Solver"| F["sfincs_map.nc Output"]
    F -->|"Step 4: Unified flood_core.py Tiled Post-Process & Scale MMU"| G["outputs/{DAS_XXX|Sumbar_All}/rpYY/"]
    G -->|"Automated QA & Survey Validation"| H["qa_report.json & survey_validation.json"]
    G -->|"Step 5: Visual Verification Maps"| I["Flood Depth, Continuous FHI & BNPB Map"]
```

---

## Step 1 — Verify Prepared Datasets

Ensure the following core datasets are available under `data_raw/` and `data/`:

| Path | Data Type | Description |
| :--- | :--- | :--- |
| `data_raw/fabdem/FABDEM30m_Sumbar.tif` | Raster (30 m, WGS84) | Native bare-earth FABDEM (chipped & reprojected on-the-fly per DAS via `WarpedVRT`) |
| `data/cn_amc2_100m.tif` & `data/cn_amc3_100m.tif` | Raster (100 m) | USDA-NRCS SCS Curve Numbers (AMC-II & AMC-III) for SFINCS `CNB` infiltration (`generate_cn_raster.py`) |
| `data/soil_infiltration_100m.tif` | Raster (100 m) | Pre-calibrated AMC-III constant-loss fallback ($q_{\text{inf}} \in [0.00, 1.30]\text{ mm/hr}$) |
| `data/landcover_rbi.tif` | Raster (30 m) | BIG RBI integer land cover used for distributed Manning's $n$ mapping |
| `data/rivers.gpkg` & `data/rivers_ar.gpkg` | Vector (Line + Polygon) | BIG RBI river network & river-width polygons conditioned for silted channel burning |
| `data/lake.gpkg` | Vector (Polygon) | Permanent waterbody mask (excluded from land flood hazard) |
| `data/das_clusters/sumbar_das_cluster.gpkg` | Vector (Polygon) | 17 clustered watershed boundaries (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) |
| `data/boundary_kabkot.gpkg` | Vector (Polygon) | Administrative boundaries for map overlays and reporting |
| `data/rainfall/` | NetCDF (`.nc`) | 24-hour design storm hyetographs (`RP2`–`RP100`) & optional historical event cubes (e.g., Cyclone Senyar `rainfall_senyar2025_hourly.nc` prepared via [`00_sanyar_rainfall_data_preparation.ipynb`](../notebook/master/00_sanyar_rainfall_data_preparation.ipynb)) |

> **When to run `00_data_preparation.ipynb`:** For Sumatera Barat, all files above are already prepared—you can jump directly to `01_sfincs_flood_hazard_run.ipynb`. When starting a **new Indonesian *Kabupaten***, run [`notebook/master/00_data_preparation.ipynb`](../notebook/master/00_data_preparation.ipynb) **once** first (Auto-UTM will automatically detect the *Kabupaten*'s UTM zone across `EPSG:32646–32754` and generate all rasters + CN grids).

---

## Step 2 — Activate the Python Environment

Open PowerShell in the repository root and activate the unified `.venv` virtual environment:

```powershell
.\.venv\Scripts\activate
```

*(If you have not set up the environment yet, run `powershell -ExecutionPolicy Bypass -File .\env\setup_env.ps1` or `uv sync --extra dev` as detailed in the [Windows Installation Guide](WINDOWS_INSTALLATION_GUIDE.md)).*

Verify that the environment has `hydromt_sfincs`, `rioxarray`, and `geopandas` installed:

```powershell
.\.venv\Scripts\python.exe -c "import hydromt, hydromt_sfincs, geopandas, rioxarray; print(f'Ready: hydromt={hydromt.__version__}, sfincs={hydromt_sfincs.__version__}')"
```

---

## Step 3 — Run a Single-DAS Prototype

To run and inspect a single basin cluster (e.g., `DAS_106` or `DAS_101` for `rp100`):

1. Open [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../notebook/master/01_sfincs_flood_hazard_run.ipynb).
2. Select the **`.venv`** (or **`HydroMT-SFINCS`**) Python kernel in the top-right corner of VS Code.
3. Choose your resolution preset (`RESOLUTION_PRESET`) in **Cell 1 (User Configuration Control Panel)** — both `CONFIG_FILE` and `MAX_EXT_DIST_M` (`1.0 × dx`) adjust automatically:
   * **Recommended Default — 80 m flux mesh / 10 m subgrid (~13× faster solver)**: `RESOLUTION_PRESET = "fast_80m_10m"` (`configs/sfincs_standalone_build_80m_fast.yml`, `MAX_EXT_DIST_M = 80.0`)
   * **High-Resolution Urban Option — 40 m flux mesh / 10 m subgrid**: `RESOLUTION_PRESET = "highres_40m_10m"` (`configs/sfincs_standalone_build.yml`, `MAX_EXT_DIST_M = 40.0`)
4. Run the cells in sequence:
   * **Cell 1 (User Configuration Control Panel)**: Set target cluster(s) and return period(s). Strict Scientific & Regulatory **v2.2 (`1:50,000` *Kabupaten*)** defaults are pre-configured: `MMU_SCALE = "1:50000"`, `STORM_HOURS = 24`, `RECESSION_HOURS = None` (auto-scales `24/36/48 h` by catchment area), `INFILTRATION_MODE = 'cnb'` (single-counted AMC-II/AMC-III), `COASTAL_MHHW_M = 0.80` (Sumatera Barat default), `MIN_FLOOD_DEPTH_M = 0.15` (15 cm minimum flood hazard cutoff), cliff-guarded downscaling (`MAX_WSE_JUMP_M = 1.0`), three-tier Van Zuidam slope protection (`HILLSLOPE_SLOPE_DEG = 5.0`, `MAX_SLOPE_DEG = 8.0`, `STEEP_CLIFF_DEG = 15.0`), and official **1:50,000 MMU** (`ISLAND_MMU_HA = 1.00`, `HOLE_MMU_HA = 1.00`, `HILLSLOPE_MMU_HA = 1.00`, `MIN_HOLE_HA = 0.09`, `FREEBOARD_M = 0.0`, `MAX_EXT_DIST_M = 80.0`, `BRIDGE_RADIUS = 3`, `SMOOTH_SIGMA = 1.0`, `TILE_SIZE = 2048`).
   * **Cell 2 (Environment & Data Verification)**: Loads `_env.py` PROJ/GDAL bindings and `sfincs_standalone_pipeline` / `flood_core`.
   * **Cell 3 (Step 1: Base SFINCS Mesh)**: Extracts a sanitized on-the-fly 10 m DEM chip (`v4_vrt_`) from native 30 m FABDEM, strictly masks active cells to `das_region` (`msk=0` outside basin), erodes major caldera lake cores (`>= 5 km²`) with `msk=3` shoreline rings, burns river channels enhanced with `rivers_ar.gpkg` (`n = 0.045`), applies RBI Manning roughness, injects DEM-directed `msk=3` outlets, and runs build-time QA.
   * **Cell 4 (Step 2: Direct Rainfall, CNB & Coastal MHHW Forcing)**: Applies the 24 h design hyetograph padded with dynamic zero-intensity recession hours, injects single-counted `CNB` Curve Number maps (`smaxfile`/`sefffile`/`ksfile`, `initial_sat_frac=0.0`), and applies `+0.80 m` Sumatera Barat coastal MHHW tidal backwater (`sfincs.bnd`/`sfincs.bzs`) on coastal domains (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
   * **Cell 5 (Step 3: Run SFINCS Solver)**: Launches native `bin/sfincs.exe` with live progress tracking.
   * **Cell 6 (Step 4: Unified Hydrostatic Post-Processing [15 cm Floor, 1:50,000 MMU], Subgrid QA & Validation)**:
     - Runs the memory-safe tiled engine (`flood_core.py`, `< 1.5 GB` RAM) with **one-sided cliff-guarded bilinear downscaling (`MAX_WSE_JUMP_M = 1.0 m`)** onto 10 m subgrid topography and strictly removes all pixels below **`MIN_FLOOD_DEPTH_M = 0.15 m` (15 cm)** across Depth, FHI, and Classes rasters (Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021).
     - Applies **pure bilinear edge-NaN recovery (`freeboard_m = 0.0`, `max_ext_dist_m = 80.0 m`; zero synthetic water inflation)**, road/embankment bridging (`bridge_radius = 3` / `30 m`), and three-tier **Van Zuidam (1985)** slope protection (`5°/8°/15°` protecting mapped BIG RBI river corridors).
     - Enforces the official **1:50,000 *Kabupaten* MMU (`1.00 ha` = `2 mm × 2 mm` @ 1:50,000)** across islands, disconnected hillslope micro-patches, and hydrostatically submerged enclosed voids (**Perka BNPB No. 02/2012**, **SNI 6502.3:2010**, **Peraturan BIG No. 18/2021**) plus the `0.09 ha` (`30 m × 30 m`) native FABDEM sub-DEM pinhole floor (**Hawker et al., 2022**).
     - Classifies hazard levels (*Rendah* `0.15–0.76 m`, *Sedang* `0.76–1.50 m`, *Tinggi* `> 1.50 m`) per **Perka BNPB No. 02/2012** alongside a continuous Fuzzy Large FHI surrogate and companion QGIS `.qml` styles.
     - Automatically runs QA gates with **exact subgrid hypsometric volume balance** (`qa_report.json`) and outlier-screened QField validation (`survey_validation.json`).
   * **Cell 7 (Step 5: Visual Verification Maps)**: Renders the Flood Depth, continuous Fuzzy Large FHI, and BNPB 3-class maps.

---

## Step 4 — Batch Production (17 DAS @ 1:50,000) & Unified Provincial Run (`SUMBAR_ALL` @ 1:250,000)

### Option A — Per-DAS / *Kabupaten* Batch Production (17 DAS $\times$ 6 Return Periods, `1:50,000`, `10 m`)
1. Open [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../notebook/master/01_sfincs_flood_hazard_run.ipynb).
2. Configure your target clusters and return periods in **Cell 1**:
   ```python
   SELECTED_CLUSTERS = ["DAS_101", "DAS_102", "DAS_106"]  # Or all 17 clusters (DAS_101..DAS_114, DAS_108_A..D)
   SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]
   ```
3. Run the notebook sequentially or click **Run All**.

### Option B — Unified Whole-Province Sumatera Barat (`SUMBAR_ALL`, `1:250,000`, `30 m`)
1. Open [`notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb`](../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).
2. Choose your hardware preset in **Cell 1**:
   * **Standard Laptop / Workstation (8–16 GB RAM)**: `CONFIG_FILE = "configs/sfincs_standalone_build_sumbar_provincial.yml"` (`240 m` flux / `30 m` subgrid)
   * **High-RAM Workstation / Cloud VM (16–32 GB RAM)**: `CONFIG_FILE = "configs/sfincs_standalone_build_sumbar_120m.yml"` (`120 m` flux / `30 m` subgrid)
3. Official **1:250,000 Provincial MMU** defaults are pre-configured: `MMU_SCALE = "1:250000"`, `ISLAND_MMU_HA = 1.56`, `HOLE_MMU_HA = 1.56`, `HILLSLOPE_MMU_HA = 1.56`, `MIN_HOLE_HA = 0.09`, `RECESSION_HOURS = None` (auto-scales to `60 h` -> `84 h` total for `>= 15,000 km²`), `MAX_WSE_JUMP_M = 1.0`, `TILE_SIZE = 2048` (**Perka BNPB No. 02/2012**, **SNI 6502.4:2010**, **Peraturan BIG No. 18/2021**).
4. **Fast Canary QA Tip**: Before launching a multi-hour whole-province run, test any parameter or config change on a single mountainous/volcanic-apron cluster (e.g., `DAS_111` at `240 m / 30 m`) in under 2 minutes to verify that cliff bleed, polka-dot noise, and QA metrics pass cleanly.
5. After batch or provincial runs complete, reclaim temporary chip and cache storage anytime via:
   ```powershell
   .\.venv\Scripts\python.exe scripts/clean_storage.py --include-temp-chips --include-user-temp
   ```

### Option C — Historical Cyclone Event Reconstruction (`senyar2025` Hindcast)
1. To prepare or update the November 2025 Cyclone Senyar hourly rainfall grid (`data/rainfall/rainfall_senyar2025_hourly.nc`), run [`notebook/master/00_sanyar_rainfall_data_preparation.ipynb`](../notebook/master/00_sanyar_rainfall_data_preparation.ipynb) (fuses NASA GPM IMERG V07 with 18 BMKG Sumbar gauges via log-space Gaussian-decayed multiplicative bias correction; **Huffman et al., 2023; Barnes, 1964; Vila et al., 2009; Funk et al., 2015**).
2. In either `01_sfincs_flood_hazard_run.ipynb` or `02_sfincs_flood_hazard_sumbar_all.ipynb`, set `SELECTED_RPS = ["senyar2025"]`. The forcing engine auto-detects the 168-hour UTC storm timeline (`2025-11-22..2025-11-28`) and saves clean `*_SENYAR2025_*.tif` hindcast outputs (note: interpret as a historical event reconstruction rather than a probabilistic Perka BNPB return-period hazard map).

---

## Step 5 — Output Artifacts Inspection

All model outputs are systematically structured in `outputs/{das_id}/{rp}/` (or `outputs/Sumbar_All/{rp}/` for the unified provincial `1:250,000` workflow):

```text
outputs/DAS_101/rp100/
├── DAS101_RP100_Flood_Depth.tif            # Hydrostatically refined maximum flood depth (m)
├── DAS101_RP100_Flood_Depth_raw.tif        # Raw unrefined downscaled simulation depth (m)
├── DAS101_RP100_FloodHazard_Index.tif      # Continuous Fuzzy Large Flood Hazard Index (0.0 to 1.0)
├── DAS101_RP100_FloodHazard_Index.qml      # QGIS continuous style ramp
├── DAS101_RP100_FloodHazard_Classes.tif    # Perka BNPB No. 02/2012 Classes (1: Rendah, 2: Sedang, 3: Tinggi)
├── DAS101_RP100_FloodHazard_Classes.qml    # QGIS discrete palette style
├── DAS101_RP100_Flood_Animation.gif        # Hourly flood wave propagation animation (Step 6)
├── qa_report.json                          # Automated QA audit (roughness, mask/boundaries, depth peaks, volume)
└── survey_validation.json                  # Outlier-screened validation against QField observations
```

Open these GeoTIFFs in **QGIS** — the companion `.qml` files automatically apply the official discrete Perka BNPB color palette (**Green `#34A853`**: Rendah `0.15–0.76 m`, **Amber `#FBBC05`**: Sedang `0.76–1.50 m`, **Red `#EA4335`**: Tinggi `> 1.50 m`; depths `< 0.15 m` are strictly excluded).
