# Sumatera Barat Flood Hazard Mapping

> **Language / Bahasa:** English | [**Dokumentasi Bahasa Indonesia (`docs/id/`)**](docs/id/README.md)

Regional-scale 2D hydrodynamic flood hazard modeling pipeline for **17 clustered watershed basins** (`DAS_101`–`DAS_114`, with Mentawai disaggregated into `DAS_108_A`–`D`) across Sumatera Barat, generating flood depth, flood extent, Perka BNPB No. 02/2012 hazard classifications, continuous Flood Hazard Index (FHI), automated QA reports, and flood wave propagation animations for 6 return periods (`RP2`, `RP5`, `RP10`, `RP25`, `RP50`, and `RP100`).

---

## Modeling Approach: HydroMT-SFINCS National v2.2 Unified Standard (Deltares)

This repository implements a **National Indonesian *Kabupaten* (1:50,000) & Provincial (1:250,000) Standalone Direct Rainfall-on-Grid 2D Hydrodynamic Pipeline** using **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) via **HydroMT `0.10.1`** and **`hydromt-sfincs 1.2.2`**. Both the per-DAS `10 m` workflow (`01_sfincs_flood_hazard_run.ipynb`) and the unified provincial `30 m` workflow (`02_sfincs_flood_hazard_sumbar_all.ipynb`) execute the exact same physics, boundary drainage, terrain-aware downscaling, and hydrostatic post-processing engine (`scripts/flood_core.py`), differing only in target spatial resolution and statutory scale-specific cartographic MMU:

* **Indonesian Auto-UTM Portability**: Automatic WGS 84 UTM zone detection across all Indonesian zones (`EPSG:32646–32654` North / `EPSG:32746–32754` South via `scripts/geo_utils.py`) and canonical 15-class BIG RBI parameterization (`lookup_tables/national_rbi_lookup.csv`).
* **Strict Active Watershed Masking, DEM Sanitization & Major Caldera Lake Drainage**: Computational cells are strictly masked to the hydrological catchment polygon (`mask: das_region`, `reset_mask: true`) so open ocean and adjacent basins remain inactive (`msk=0`), cutting active cell counts by 40%–70%. Native 30 m FABDEM chips (`v4_vrt_`) undergo strict NoData sanitization (`<= -500 m`, `>= 1e6`) and local coastal ocean fill (`< 5.0 m -> 0.0 m`) to prevent coastal cliff NoData leakage. Major permanent lakes (`>= 5.0 km²`, e.g., Danau Maninjau, Danau Singkarak, Danau Diateh, Danau Dibaruh) have strictly interior cores (`buffer(-dx)`) eroded from the active mask (`msk=0`) with free-draining `msk=3` shoreline outflow rings inside `data/lake.gpkg` so closed volcanic calderas cannot accumulate artificial water towers.
* **Dual-Scale Subgrid Topography & On-the-Fly DEM Chipping**:
  - **Per-DAS / *Kabupaten* (`1:50,000`, `10 m` output)**: Defaults to **80 m flux mesh / 10 m subgrid** (`configs/sfincs_standalone_build_80m_fast.yml`, `nr_subgrid_pixels: 8`, ~13× faster solver), with **40 m flux mesh / 10 m subgrid** (`configs/sfincs_standalone_build.yml`, `nr_subgrid_pixels: 4`) available for high-priority urban basins (Volp et al., 2013; Leijnse et al., 2021; Eilander et al., 2023).
  - **Unified Provincial (`1:250,000`, `30 m` output)**: Simulates the entire Provinsi Sumatera Barat (`~45,216.5 km²`) on one continuous mesh via **240 m flux / 30 m native FABDEM subgrid** (`configs/sfincs_standalone_build_sumbar_provincial.yml`, 8–16 GB RAM) or **120 m flux / 30 m subgrid** (`configs/sfincs_standalone_build_sumbar_120m.yml`, 16–32 GB RAM).
  - Elevation chips are extracted and bilinearly reprojected on-the-fly via GDAL `WarpedVRT` directly from native **30 m bare-earth FABDEM** (`data_raw/fabdem/FABDEM30m_Sumbar.tif`; Hawker et al., 2022).
* **Dynamic-Recession Direct Rainfall Forcing**: 24-hour design storm hyetographs padded with explicit zero-intensity recession hours scaled dynamically by catchment area (`24 h` for `< 500 km²`, `36 h` for `500–1,500 km²`, `48 h` for `1,500–15,000 km²`, and **`60 h` for provincial domains `>= 15,000 km²`** [total `84 h`]), optional WMO/USWB Areal Reduction Factor (`apply_arf=False` when gridded areal rainfall is supplied; set `True` if applying point rain-gauge IDF uniformly to basins `> 100 km²` per **SNI 2415:2016**), automated volume conservation ($\pm 1\%$), and numerical tuning (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
* **Modern USDA-NRCS Curve Number Infiltration (`CNB`)**: Uses SFINCS `v2.4.0+` Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile` in meters) derived from **Kementan Soil HSG × BIG RBI Land Cover** (`scripts/generate_cn_raster.py`, single-counted `AMC-II` for `RP2–RP10` and `AMC-III` via `cn2_to_cn3` for `RP25–RP100` with `initial_sat_frac=0.0`, `seff = S_max`, strictly avoiding AMC double-counting per **USDA-NRCS NEH Part 630**, **SNI 2415:2016**, and Deltares SFINCS) while eliminating the broken legacy `scsfile` binary path in SFINCS `v2.4.0`.
* **Distributed Manning Roughness**: Spatially distributed surface friction derived from 30 m integer-coded BIG RBI Land Cover (`data/landcover_rbi.tif` + `lookup_tables/manning_lookup.csv`) following Chow (1959), Arcement & Schneider (1989), and Triatmodjo (2008).
* **River Channel Burning (Tier 2 Pre-Field Baseline)**: Mapped RBI stream centerlines enhanced with BIG RBI polygon river widths (`data/rivers_ar.gpkg`) burned into subgrid hypsometry (`datasets_riv`) using vegetated/aggraded Indonesian channel roughness (`n = 0.045`, Chow 1959) and pre-field fallback geometry ($w = 8 / 15 / 22\text{ m}$, $d = 0.35 / 0.55 / 0.80\text{ m}$, replaceable with BWS cross-section surveys).
* **Dual Boundary Conditioning, DEM-Directed Outflows & Coastal MHHW**: Coastal waterlevel boundaries (`msk=2`, $z \le 0$) forced with Sumatera Barat **Mean Higher High Water (MHHW `+0.80 m`)** tidal backwater via native `sfincs.bnd`/`sfincs.bzs` (consistent with **Teluk Bayur / Padang** Pushidrosal / BIG SRGI tidal range; adjust to local BIG/Pushidrosal MHHW outside Sumbar), paired with R-tree DEM-directed transboundary river outflows (`msk=3`, `detect_domain_outflows`) that verify downhill drainage, reject uphill inflows, preserve steep coastal headland river mouths, and rasterize with scale-aware buffers (`max(300 m, 1.5 × dx)`, `all_touched=True`).
* **Unified Hydrostatic Post-Processing (15 cm Floor), Cliff-Guarded Downscaling & Official Indonesian MMU Profiles**: Memory-safe tiled engine (`TILE_SIZE = 2048`, `< 1.5 GB` peak RAM) performing **one-sided hydraulic-continuity cliff-guarded bilinear downscaling** (`MAX_WSE_JUMP_M = 1.0 m` upward cliff cap + downhill terrain-following active envelope; Neal et al., 2012; Schumann et al., 2014), strict **`hmin = 0.15 m` (15 cm)** minimum hazard cutoff across Depth, FHI, and Classes (Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021), pure edge-NaN recovery (`freeboard_m = 0.0`, `max_ext_dist_m = 80.0 m`; zero synthetic water inflation), three-tier **Van Zuidam (1985)** geomorphic slope protection (`5°` disconnected hillslope micro-patch sieve, `8°` narrow ribbon pruning, `15°` steep cliff-wall pruning — all protecting mapped BIG RBI river corridors), road/embankment bridging (`bridge_radius = 3` / `30 m`), Euclidean signed-distance anti-aliasing ($\sigma = 1.0\text{ px}$), and **separated official Indonesian MMU profiles**:
  - ***Kabupaten* / Per-DAS (`1:50,000`, `10 m` output)**: **`1.00 ha`** (`2 mm × 2 mm = 100 m × 100 m`; **Perka BNPB No. 02/2012**, **SNI 6502.3:2010**, **Peraturan BIG No. 18/2021**) + `0.09 ha` (`30 m × 30 m`) sub-DEM pinhole floor (**Hawker et al., 2022**).
  - **Provincial (`1:250,000`, `30 m` output)**: **`1.56 ha`** (`0.5 mm × 0.5 mm = 125 m × 125 m` digital raster MMU; **Perka BNPB No. 02/2012**, **SNI 6502.4:2010**, **Peraturan BIG No. 18/2021**; retains `88.4%` [61/69] of provincial QField flood hits vs. `78.3%` at `6.25 ha`) + `0.09 ha` sub-DEM pinhole floor.
  - Official **Perka BNPB No. 02/2012** 3-class depth classification + continuous Fuzzy Large FHI surrogate, **subgrid hypsometric volume QA** (`qa_report.json`), and outlier-screened QField validation (`survey_validation.json`).

> **Upstream Roadmap (v3.0 Quadtree Upgrade):** When upgrading from HydroMT `0.10.1` / `hydromt-sfincs 1.2.2` / SFINCS `v2.4.0` to **HydroMT `v1.4+` / `hydromt-sfincs v2.0+` / SFINCS `v2.5.0 Hautacam`**, replace the regular `40 m` mesh with native **Quadtree adaptive refinement** (`20–40 m` along rivers/floodplains + `80–160 m` on steep mountains) and NetCDF `inffile` (`inftype = cnb`) to retain `40 m` lowland accuracy at `80 m` solver speed across all 514 Indonesian *Kabupaten/Kota*.

---

## Repository Structure

```text
sumbar_flood_hazard/
├── .agents/                                  # Workspace AI skills & environment rules
├── configs/                                  # HydroMT-SFINCS model build configurations
│   ├── sfincs_standalone_build.yml                   # Per-DAS 40 m flux / 10 m subgrid (urban priority)
│   ├── sfincs_standalone_build_80m_fast.yml          # Per-DAS 80 m flux / 10 m subgrid (Kabupaten default)
│   ├── sfincs_standalone_build_sumbar_provincial.yml # Provincial 240 m flux / 30 m subgrid (8–16 GB RAM)
│   └── sfincs_standalone_build_sumbar_120m.yml       # Provincial 120 m flux / 30 m subgrid (16–32 GB RAM)
├── docs/                                     # Technical documentation & guides (English + Bahasa Indonesia)
│   ├── README.md                             # Documentation index (English)
│   ├── WINDOWS_INSTALLATION_GUIDE.md         # Local Windows setup guide (uv sync)
│   ├── PIPELINE.md                           # Hydrodynamic formulation & architecture
│   ├── TUTORIAL.md                           # Step-by-step execution guide
│   ├── BWS_DATA_SPECIFICATIONS.md            # Specifications & requirements for BWS levees/gauges/inflows
│   ├── REMEDIATION_REPORT.md                 # Historical engineering audit log
│   └── id/                                   # Dokumentasi Bahasa Indonesia (Pedoman Teknis)
│       ├── README.md                         # Indeks dokumentasi Bahasa Indonesia
│       ├── PANDUAN_INSTALASI_WINDOWS.md      # Panduan instalasi pada Windows
│       ├── TUTORIAL.md                       # Petunjuk teknis pelaksanaan pemodelan
│       ├── PIPELINE.md                       # Spesifikasi teknis dan formulasi hidrodinamika
│       └── SPESIFIKASI_DATA_BWS.md           # Spesifikasi dan persyaratan data BWS
├── env/                                      # Environment provisioning scripts
│   ├── requirements.txt
│   └── setup_env.ps1
├── lookup_tables/                            # Physical parameter lookup matrices
│   ├── national_rbi_lookup.csv               # Canonical 15-class Indonesian BIG RBI Manning & CN table
│   ├── manning_lookup.csv                    # RBI integer class -> Manning's n
│   └── soil_infiltration_lookup.csv          # Kementan soil x RBI land cover -> qinf (mm/hr)
├── notebook/
│   └── master/                               # Core master workflows
│       ├── 00_data_preparation.ipynb
│       ├── 00_sanyar_rainfall_data_preparation.ipynb       # Cyclone Senyar (Nov 2025) NASA GPM + BMKG rainfall fusion
│       ├── 01_sfincs_flood_hazard_run.ipynb                # Per-DAS / Kabupaten (1:50,000, 10 m output, 1.00 ha MMU)
│       ├── 01_sfincs_flood_hazard_SiklonSenyar.ipynb       # Cyclone Senyar per-DAS hindcast (1:50,000, 10 m, 168 h + recession)
│       ├── 02_sfincs_flood_hazard_sumbar_all.ipynb         # Unified Provincial Sumbar (1:250,000, 30 m output, 1.56 ha MMU)
│       └── 02_sfincs_flood_hazard_sumbar_SiklonSenyar.ipynb # Cyclone Senyar provincial hindcast (SUMBAR_ALL, 1:250,000, 228 h)
├── scripts/                                  # Core Python modeling & QA engine
│   ├── _env.py                               # Centralized PROJ/GDAL/DLL loader
│   ├── flood_core.py                         # Unified v2.2 physics, MMU_PROFILES, downscaling & tiled post-processing core
│   ├── provincial_domain.py                  # Unified provincial domain assembly & 1:250,000 tiled post-processing wrapper
│   ├── geo_utils.py                          # Indonesian Auto-UTM, dynamic recession (24–60 h), WMO ARF & RBI canonicalizer
│   ├── sfincs_standalone_pipeline.py         # End-to-end build, CNB/MHHW force, run & 1:50,000 post-process engine
│   ├── perka_bnpb_classification.py          # Perka BNPB No. 02/2012 classifier & QML generator
│   ├── qa_checks.py                          # Roughness, mask, depth peak-timing & subgrid hypsometric volume QA
│   ├── validate_against_survey.py            # Outlier-screened QField ground-truth validation
│   ├── generate_landcover_raster.py          # BIG RBI vector -> 30 m integer raster + Manning CSV (Auto-UTM)
│   ├── generate_cn_raster.py                 # Kementan HSG x RBI -> 100 m USDA-NRCS CN (AMC-II & AMC-III)
│   ├── generate_soil_infiltration_raster.py  # Kementan x RBI -> 100 m constant-loss fallback raster (Auto-UTM)
│   ├── clean_storage.py                      # Safe workspace & geospatial cache cleaner
│   └── ...
├── tests/                                    # Automated pytest unit test suite (74 tests incl. unified parity & event forcing)
├── tools/                                    # GIS helper notebooks (clustering, hillshade, clipping)
├── data_catalog_sfincs.yml                   # HydroMT 0.10.1 / hydromt_sfincs 1.2.2 data catalog
├── Field Survey.qgz                          # QGIS/QField validation project
├── pyproject.toml                            # Pinned uv project specification
├── uv.lock                                   # Locked reproducible dependency tree
└── README.md
```

---

## Data Storage & Execution

* **Code, Configs, Tests & Master Notebooks**: Version-controlled in Git.
* **Spatial Datasets (Local / Shared Drive)**: Heavy spatial inputs (native 30 m `FABDEM30m_Sumbar.tif`, RBI vectors, Kementan soil polygons, NetCDF rainfall, and SFINCS outputs) are excluded via `.gitignore` and stored locally under `data_raw/`, `data/`, `models_sfincs_standalone/`, and `outputs/`.

---

## Quickstart

### Windows (Local — Recommended)
See the step-by-step setup in [`docs/WINDOWS_INSTALLATION_GUIDE.md`](docs/WINDOWS_INSTALLATION_GUIDE.md).

```powershell
# 1. Provision unified virtual environment (.venv) from pyproject.toml + uv.lock
uv sync --extra dev

# 2. Register Jupyter kernel
.\.venv\Scripts\python.exe -m ipykernel install --user --name hydromt-sfincs --display-name "HydroMT-SFINCS"

# 3. Verify installation & run unit tests
.\.venv\Scripts\python.exe -m pytest
```

### Google Colab (Cloud)
```python
# 1. Install pinned versions compatible with this repository
!pip install -q uv
!uv pip install --system hydromt==0.10.1 hydromt-sfincs==1.2.2 geopandas rasterio rioxarray netcdf4 matplotlib

# 2. Mount Google Drive for spatial data & outputs
from google.colab import drive
drive.mount('/content/drive')
```

---

## Scientifically Grounded Parameter Matrix (Tier 1 & Tier 2)

All model parameters are partitioned into **Tier 1 (Upstream Physics & Hydrodynamic Build)** and **Tier 2 (Downstream Post-Processing & Cartography)**:

| Parameter | Tier | Current Pipeline Value | Units / Scale | Physical / Cartographic Role | Authoritative Scientific Reference & Regulatory Standard |
| :--- | :---: | :--- | :--- | :--- | :--- |
| **Curve Number Infiltration (`CNB`)** | Tier 1 | `smaxfile`/`sefffile`/`ksfile` (`AMC-II` for RP2–10; `AMC-III` via `cn2_to_cn3` for RP25–100; `initial_sat_frac=0.0`, no double-counting) | $\text{meters}$ ($100\text{ m}$ CN grid) | Physically bounded USDA-NRCS Curve Number loss from Kementan Soil HSG × BIG RBI Land Cover (`generate_cn_raster.py`). | **USDA-NRCS NEH Part 630** (2004); **SNI 2415:2016**; **Arsyad (2010)**; **BBSDLP** |
| **Bankfull River Depth (`rivdph`)** | Tier 1 *(Pre-Field)* | `0.55` fallback (Trunk: `0.80`; Secondary: `0.55`; Headwater: `0.35`) | $\text{meters}$ | Uncalibrated pre-field alluvial depth estimate pending BWS cross-section surveys (`pengukuran profil melintang`). | **Leopold & Maddock (1953)**; **Suripin (2004)** *(replace with BWS survey when available)* |
| **Bankfull River Width (`rivwth`)** | Tier 1 | `rivers_ar.gpkg` polygons ($W \approx 2A/P$); fallback `8 / 15 / 22` | $\text{meters}$ | Defines burned subgrid channel cross-sectional width from BIG RBI river polygons + centerlines. | **BIG RBI 1:25,000**; **Leopold & Maddock (1953)** |
| **River Channel Manning ($n$)** | Tier 1 | `0.045` | $\text{s/m}^{1/3}$ | Aggraded/vegetated Indonesian alluvial river channel resistance. | **SNI 2830:2008**; **KP-03 (2013)**; **Chow (1959)**; **Triatmodjo (2008)** |
| **Coastal Tailwater (`coastal_mhhw_m`)** | Tier 1 *(Regional)* | `+0.80` (`sfincs.bnd` / `sfincs.bzs` on coastal `msk=2` cells) | $\text{meters}$ above MSL | Sumatera Barat Mean Higher High Water (MHHW) spring-tide backwater (adjust via local Pushidrosal/BIG table outside Sumbar). | **Pushidrosal / BIG SRGI** (Teluk Bayur, Padang); **Leijnse et al. (2021)** |
| **Floodplain Manning ($n$)** | Tier 1 | Settlement: `0.120`; Shrub: `0.070`; Forest: `0.120`; Paddy: `0.040` | $\text{s/m}^{1/3}$ | Spatially distributed surface friction from BIG RBI Land Cover (`lookup_tables/manning_lookup.csv` & `national_rbi_lookup.csv`). | **Chow (1959)**; **Arcement & Schneider (1989)**; **Kalyanapu et al. (2009)** |
| **Solver Numerics & Recession (`alpha`, `huthresh`, `recession`)** | Tier 1 | `alpha=0.65`, `huthresh=0.02 m`, `viscosity=0`, dynamic recession (`24/36/48 h` per-DAS; **`60 h` provincial `>= 15,000 km²`**) | — | Stabilizes CFL time-stepping, speeds up solver, and guarantees full hydrograph recession across basin and provincial scales. | **Leijnse et al. (2021)** (Deltares SFINCS) |
| **Historical Event Rainfall Fusion (`senyar2025`)** | Tier 1 *(Hindcast)* | NASA GPM IMERG V07 (`0.10°→0.05°`, `168 h` UTC) fused with 18 BMKG Sumbar gauges (W1 `-24h UTC`, log-space Gaussian decay `L=35 km`, `R_bg=1.0`, `w_bg=0.05`, `[0.5, 4.0]`) | $\text{mm/hr}$ | Produces unbiased hourly historical cyclone forcing (`LOOCV RMSE: 81.4→43.4 mm`, `Bias: 2.19→1.02×`) while relaxing unmonitored basins to pure GPM. | **Huffman et al. (2023)**; **Barnes (1964)**; **Vila et al. (2009)**; **Funk et al. (2015)** |
| **DEM Sanitization, Outflows & Lake Drainage** | Tier 1 | DEM NoData strip (`<= -500 m`), local coastal fill (`< 5 m`), DEM-directed `msk=3` river exits, lakes `>= 5 km²` (`msk=0` core + `msk=3` ring) | $\text{m}$, $\text{km}^2$ | Prevents coastal NoData leakage, uphill inflow leaks, and artificial water towers in closed volcanic calderas (e.g., Maninjau, Singkarak). | **Hawker et al. (2022)**; **Leijnse et al. (2021)**; **BIG RBI 1:25,000** |
| **Cliff-Guarded Bilinear Downscaling (`max_wse_jump_m`)** | Tier 2 | `max_wse_jump_m=1.0` (one-sided upward cliff cap + `zs_active` downhill terrain-following envelope) | $\text{meters}$ | Eliminates both steep Bukit Barisan cliff bleed and coarse-grid volcanic-apron checkerboard ("polka-dot") artifacts while keeping floodplains smooth. | **Neal et al. (2012)**; **Schumann et al. (2014)** |
| **Minimum Flood Hazard Cutoff (`MIN_FLOOD_DEPTH_M` / `hmin`)** | Tier 2 | `0.15` | $\text{meters}$ ($15\text{ cm}$) | Strict minimum hazard depth removing `< 15 cm` sheet-flow and DEM pixel noise across Depth, FHI, and Classes rasters. | **Wing et al. (2018)**; **Sampson et al. (2015)**; **Bates et al. (2021)**; **Permen PUPR No. 12/PRT/M/2014** |
| **Pure Bilinear Edge-NaN Recovery (`freeboard_m`, `max_ext_dist_m`)** | Tier 2 | `freeboard_m=0.0`, `max_ext_dist_m=80.0` (consistent metric distance across 10 m & 30 m outputs; `40.0` on 40 m urban mesh) | $\text{m}$, $\text{m}$ | Purely repairs coarse-cell bilinear edge-NaN dropouts strictly where true simulated $z_s - z_{\text{DEM}} \ge 0.15\text{ m}$ (zero synthetic water added). | **Neal et al. (2012)**; **Schumann et al. (2014)** |
| **Three-Tier Geomorphic Slope Protection** | Tier 2 | `hillslope_slope_deg=5.0°` (micro-patch sieve), `max_slope_deg=8.0°` (narrow ribbon prune), `steep_cliff_deg=15.0°` (cliff pooling prune) + **30 m BIG RBI river shield** | $\text{deg}$ | Removes unchannelized hillslope/cliff sheet-flow noise while strictly protecting mapped mountain flash-flood river corridors. | **Van Zuidam (1985)** (geomorphological slope classification) |
| **Separated Official Indonesian MMU (`MMU_PROFILES`)** | Tier 2 | **1:50,000 (*Kabupaten*, 10 m)**: `1.00 ha` (`2 × 2 mm` = `100 × 100 m`)<br>**1:250,000 (Provincial, 30 m)**: `1.56 ha` (`0.5 × 0.5 mm` = `125 × 125 m` digital raster MMU)<br>Sub-DEM pinhole floor (`min_hole_ha`): `0.09 ha` (`30 × 30 m`) | $\text{hectares}$ | Enforces statutory Indonesian scale-appropriate cartographic legibility for islands, hillslope micro-patches, and hydrostatically submerged voids (`hole_mmu_ha`) while dry hills remain dry. | **Perka BNPB No. 02/2012**; **SNI 6502.3:2010** (1:50k); **SNI 6502.4:2010** (1:250k); **Peraturan BIG No. 18/2021**; **Hawker et al. (2022)** |
| **Morphological Closing (`bridge_radius`)** | Tier 2 | `3` (`30 m` physical radius, auto-scaled in pixels across 10 m & 30 m grids) | pixels ($\text{m}$) | Bridges Indonesian road/embankment cuts (`10–30 m` wide) strictly where hydrostatically submerged (`>= 0.15 m`). | **Soille (2003)** (mathematical morphology) |
| **Boundary Anti-Aliasing (`smooth_sigma`)** | Tier 2 | `1.0` (`10 m` physical smoothing radius) | pixels | Eliminates raster staircase artifacts using Euclidean signed distance fields inside tiled halo streaming (`TILE_SIZE=2048`). | **Borgefors (1986)**; **Soille (2003)** |
| **Perka BNPB Depth Classes & Continuous FHI Surrogate** | Tier 2 | Rendah `0.15–0.76 m`, Sedang `0.76–1.50 m`, Tinggi `> 1.50 m`; FHI surrogate ($x_0=1.125, s=1.75$) | $\text{meters}$ | Statutory 3-class hazard tiers + continuous sigmoidal FHI surrogate calibrated to the BNPB thresholds. | **Perka BNPB No. 02/2012** (classes); **Klir & Yuan (1995)** (Fuzzy Large surrogate) |

---

## Bibliography & Regulatory Framework

Every reference below is verified and directly underpins a specific numerical, physical, cartographic, or statutory component implemented in this repository:

### 1. 2D Hydrodynamic Modeling, Subgrid Numerics & Bare-Earth DEM
* **Leijnse, T., van Ormondt, M., Nederhoff, K., & van Dongeren, A. (2021).** *Modeling compound flooding in coastal systems using a computationally efficient reduced-physics solver: Including fluvial, pluvial, tidal, wind- and wave-driven processes.* **Coastal Engineering**, 163, 103796. [https://doi.org/10.1016/j.coastaleng.2020.103796](https://doi.org/10.1016/j.coastaleng.2020.103796) — *(Foundational formulation of Deltares SFINCS governing equations, subgrid tables, and compound flood routing).*
* **Eilander, D., Boisgontier, H., Bouaziz, L. J. E., Buitink, J., Couasnon, A., Dalmijn, B., Hegnauer, M., de Jong, T., Loos, S., Marth, I., & van Verseveld, W. (2023).** *HydroMT: Automated and reproducible model building and analysis.* **Journal of Open Source Software**, 8(83), 4897. [https://doi.org/10.21105/joss.04897](https://doi.org/10.21105/joss.04897) — *(Automated HydroMT model builder and data catalog framework).*
* **Eilander, D., Couasnon, A., Leijnse, T., Ikeuchi, H., Yamazaki, D., Muis, S., Dullaart, J., Haag, A., Winsemius, H. C., & Ward, P. J. (2023).** *A globally applicable framework for compound flood hazard modeling.* **Natural Hazards and Earth System Sciences**, 23(2), 823–846. [https://doi.org/10.5194/nhess-23-823-2023](https://doi.org/10.5194/nhess-23-823-2023) — *(HydroMT-SFINCS automated regional flood hazard workflow).*
* **Sadana, T., Aerts, J. C. J. H., Eilander, D., Merz, B., de Moel, H., Busker, T., Bril, V. C., & de Bruijn, J. (2026).** *Validation of the open-source hydrodynamic model SFINCS on historical river floods at the global scale.* **Hydrology and Earth System Sciences**, 30(17), 5491–5519. [https://doi.org/10.5194/hess-30-5491-2026](https://doi.org/10.5194/hess-30-5491-2026) — *(Global validation of SFINCS on historical fluvial floods).*
* **Volp, N. D., van Prooijen, B. C., & Stelling, G. S. (2013).** *A finite volume approach for shallow water flow accounting for high-resolution bathymetry and roughness data.* **Water Resources Research**, 49(7), 4126–4135. [https://doi.org/10.1002/wrcr.20315](https://doi.org/10.1002/wrcr.20315) — *(Mathematical basis of 2D subgrid elevation-volume and roughness integration).*
* **Hawker, L., Uhe, P., Paulo, L., Sosa, J., Savage, J., Sampson, C., & Neal, J. (2022).** *A 30m global map of elevation with forests and buildings removed.* **Environmental Research Letters**, 17(2), 024016. [https://doi.org/10.1088/1748-9326/ac4d4f](https://doi.org/10.1088/1748-9326/ac4d4f) — *(Bare-earth FABDEM 30 m elevation source dataset used in this pipeline).*
* **Saksena, S., & Merwade, V. (2015).** *Incorporating the effect of DEM resolution and accuracy for improved flood inundation mapping.* **Journal of Hydrology**, 530, 180–194. [https://doi.org/10.1016/j.jhydrol.2015.09.069](https://doi.org/10.1016/j.jhydrol.2015.09.069) — *(Sensitivity of 2D flood inundation mapping to DEM spatial resolution).*

### 2. Fluvial Hydraulics, Channel Geometry & Surface Roughness
* **Leopold, L. B., & Maddock, T. (1953).** *The Hydraulic Geometry of Stream Channels and Some Physiographic Implications.* **U.S. Geological Survey Professional Paper 252**, Washington, D.C. [https://doi.org/10.3133/pp252](https://doi.org/10.3133/pp252) — *(Empirical basis for scaling bankfull width and depth for subgrid river burning).*
* **Chow, V. T. (1959).** *Open-Channel Hydraulics.* McGraw-Hill, New York — *(Reference Manning's roughness $n$ coefficients for channels and floodplains).*
* **Arcement, G. J., & Schneider, V. R. (1989).** *Guide for Selecting Manning's Roughness Coefficients for Natural Channels and Flood Plains.* **U.S. Geological Survey Water-Supply Paper 2339**, Reston, VA. [https://doi.org/10.3133/wsp2339](https://doi.org/10.3133/wsp2339) — *(Composite floodplain and vegetated roughness parameterization).*
* **Kalyanapu, A. J., Burian, S. J., & McPherson, T. N. (2009).** *Effect of land use-based surface roughness on hydrologic model output.* **Journal of Spatial Hydrology**, 9(2), 51–71 — *(Land-cover-based distributed Manning's $n$ roughness parameterization for 2D flood modeling).*
* **Suripin. (2004).** *Sistem Drainase Perkotaan yang Berkelanjutan.* ANDI Offset, Yogyakarta — *(Indonesian urban drainage and channel conveyance reference).*
* **Standar Nasional Indonesia (SNI) 2830:2008.** *Tata cara perhitungan tinggi muka air sungai dengan cara pias berdasarkan rumus Manning.* Badan Standardisasi Nasional (BSN), Jakarta.
* **Direktorat Jenderal Sumber Daya Air. (2013).** *Kriteria Perencanaan Bagian Saluran (KP-03).* Standar Perencanaan Irigasi, Kementerian Pekerjaan Umum dan Perumahan Rakyat, Jakarta.

### 3. Tropical Soil Infiltration & Antecedent Moisture (AMC-III)
* **USDA Natural Resources Conservation Service. (2004).** *National Engineering Handbook (NEH), Part 630: Hydrology, Chapter 10: Estimation of Direct Runoff from Storm Rainfall.* USDA-NRCS, Washington, D.C. — *(Hydrologic Soil Groups A–D and Antecedent Moisture Conditions II–III).*
* **Standar Nasional Indonesia (SNI) 2415:2016.** *Tata cara perhitungan debit banjir rencana.* Badan Standardisasi Nasional (BSN), Jakarta — *(Indonesian statutory design flood hydrology adopting SCS-CN & areal reduction principles).*
* **Arsyad, S. (2010).** *Konservasi Tanah dan Air* (Edisi Kedua). IPB Press, Bogor — *(Indonesian tropical soil infiltration capacity reference).*
* **Triatmodjo, B. (2008).** *Hidrologi Terapan.* Beta Offset, Yogyakarta — *(Indonesian watershed hydrology and rainfall-runoff loss reference).*
* **Balai Besar Penelitian dan Pengembangan Sumberdaya Lahan Pertanian (BBSDLP), Kementerian Pertanian.** *Peta Tekstur Tanah Skala 1:50.000 Provinsi Sumatera Barat.* Kementerian Pertanian Republik Indonesia — *(Authoritative soil texture input layer).*

### 4. Minimum Flood Depth, Post-Processing Morphology, Cartography & Indonesian Statutory Standards
* **Wing, O. E. J., Bates, P. D., Smith, A. M., Sampson, C. C., Johnson, K. A., Fargione, J., & Morefield, P. (2018).** *Estimates of present and future flood risk in the conterminous United States.* **Environmental Research Letters**, 13(3), 034023. [https://doi.org/10.1088/1748-9326/aaac65](https://doi.org/10.1088/1748-9326/aaac65) — *(Standard `0.15 m` [15 cm] minimum significant flood hazard depth cutoff).*
* **Sampson, C. C., Smith, A. M., Bates, P. D., Neal, J. C., Alfieri, L., & Freer, J. E. (2015).** *A high-resolution global flood hazard model.* **Water Resources Research**, 51(9), 7358–7381. [https://doi.org/10.1002/2015WR016954](https://doi.org/10.1002/2015WR016954); and **Bates, P. D., et al. (2021).** *Combined modeling of US fluvial, pluvial, and coastal flood hazard under current and future climates.* **Water Resources Research**, 57(2), e2020WR028673.
* **Neal, J., Schumann, G., & Bates, P. (2012).** *A subgrid channel model for simulating river hydraulics and floodplain inundation over large and data sparse areas.* **Water Resources Research**, 48(11), W11506; and **Schumann, G. J.-P., Andreadis, K. M., & Bates, P. D. (2014).** *Downscaling coarse grid hydrodynamic model simulations over large domains.* **Journal of Hydrology**, 508, 289–298.
* **Van Zuidam, R. A. (1985).** *Aerial Photo-Interpretation in Terrain Analysis and Geomorphologic Mapping.* Smits Publishers, The Hague — *(Geomorphological slope tiers: `>= 5°` sloping hillslope micro-patch sieve, `>= 8°` moderately steep ribbon pruning, and `>= 15°` steep cliff-wall pooling exclusion).*
* **Soille, P. (2003).** *Morphological Image Analysis: Principles and Applications* (2nd ed.). Springer-Verlag, Berlin, Heidelberg. [https://doi.org/10.1007/978-3-662-05088-0](https://doi.org/10.1007/978-3-662-05088-0) — *(Circular morphological closing and connected-component MMU filtering).*
* **Borgefors, G. (1986).** *Distance transformations in digital images.* **Computer Vision, Graphics, and Image Processing**, 34(3), 344–371. [https://doi.org/10.1016/S0734-189X(86)80047-0](https://doi.org/10.1016/S0734-189X(86)80047-0) — *(Euclidean Distance Transform used for signed-distance boundary anti-aliasing).*
* **Klir, G. J., & Yuan, B. (1995).** *Fuzzy Sets and Fuzzy Logic: Theory and Applications.* Prentice Hall, Upper Saddle River, NJ — *(Fuzzy Large membership formulation used as a continuous FHI surrogate calibrated to Perka BNPB depth thresholds).*
* **Peraturan Kepala BNPB No. 02 Tahun 2012.** *Pedoman Umum Pengkajian Risiko Bencana.* Badan Nasional Penanggulangan Bencana (BNPB), Jakarta — *(Statutory 3-tier flood hazard depth classification and mandatory mapping scales: 1:50,000 for Kabupaten/Kota and 1:250,000 for Provincial assessments).*
* **Peraturan Menteri PUPR No. 12/PRT/M/2014.** *Penyelenggaraan Sistem Drainase Perkotaan.* Kementerian PUPR, Jakarta — *(Indonesian urban drainage and inundation assessment regulation).*
* **Pushidrosal TNI AL & Badan Informasi Geospasial (BIG SRGI).** *Daftar Pasang Surut Kepulauan Indonesia (Stasiun Teluk Bayur, Padang).* — *(Regional tidal harmonic reference for Sumatera Barat MHHW `+0.80 m`).*
* **Standar Nasional Indonesia (SNI) 6502.3:2010.** *Spesifikasi penyajian peta rupabumi – Bagian 3: Skala 1:50.000.* Badan Standardisasi Nasional (BSN), Jakarta — *(1:50,000 cartographic presentation standard underlying the `1.00 ha` [`2 × 2 mm`] Kabupaten MMU).*
* **Standar Nasional Indonesia (SNI) 6502.4:2010.** *Spesifikasi penyajian peta rupabumi – Bagian 4: Skala 1:250.000.* Badan Standardisasi Nasional (BSN), Jakarta — *(1:250,000 cartographic presentation standard underlying the `1.56 ha` [`0.5 × 0.5 mm`] Provincial digital raster MMU).*
* **Peraturan Badan Informasi Geospasial (BIG) No. 18 Tahun 2021.** *Tata Cara Penyelenggaraan Informasi Geospasial.* Badan Informasi Geospasial, Cibinong — *(Supersedes Perka BIG No. 1 Tahun 2020; governs geospatial feature generalization and thematic map accuracy).*
* **Undang-Undang Republik Indonesia No. 24 Tahun 2007** *(tentang Penanggulangan Bencana)* & **Undang-Undang Republik Indonesia No. 4 Tahun 2011** *(tentang Informasi Geospasial)*.

### 5. Historical Event Satellite–Gauge Rainfall Fusion (Cyclone Senyar Hindcast)
* **Huffman, G. J., Stocker, E. F., Bolvin, D. T., Nelkin, E. J., & Tan, J. (2023).** *GPM IMERG Late / Final Precipitation L3 Half Hourly 0.1 degree x 0.1 degree V07* [Data set]. NASA Goddard Earth Sciences Data and Information Services Center (GES DISC). Late Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07](https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07); Final Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07) — *(Half-hourly satellite precipitation background field accessed via Google Earth Engine `NASA/GPM_L3/IMERG_V07` for Cyclone Senyar Nov 2025).*
* **Barnes, S. L. (1964).** *A technique for maximizing details in numerical weather map analysis.* **Journal of Applied Meteorology**, 3(4), 396–409. [https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2](https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2) — *(Foundational Gaussian distance-decay objective analysis used to spatially blend gauge-to-satellite ratios with `L = 35 km` decay).*
* **Vila, D. A., de Goncalves, L. G. G., Toll, D. L., & Rozante, J. R. (2009).** *Statistical evaluation of combined daily gauge observations and rainfall satellite estimates over continental South America.* **Journal of Hydrometeorology**, 10(2), 533–543. [https://doi.org/10.1175/2008JHM1048.1](https://doi.org/10.1175/2008JHM1048.1) — *(Multiplicative ratio satellite–gauge bias merging framework).*
* **Funk, C., Peterson, P., Landsfeld, M., Pedreros, D., Verdin, J., Shukla, S., Husak, G., Rowland, J., Harrison, L., Hoell, A., & Michaelsen, J. (2015).** *The climate hazards infrared precipitation with stations—a new environmental record for monitoring extremes.* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66) — *(Operational distance-decayed multiplicative station-to-background ratio blending for extreme precipitation monitoring).*
