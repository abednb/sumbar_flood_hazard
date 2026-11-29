# HydroMT-SFINCS Standalone 2D Flood Hazard Pipeline
### 17 Clustered DAS, Sumatera Barat — Direct Rainfall-on-Grid 2D Hydrodynamic Modeling

Referenced against official Deltares documentation and verified peer-reviewed literature:
- HydroMT-SFINCS Plugin: https://deltares.github.io/hydromt_sfincs/latest/
- SFINCS Model Documentation: https://sfincs.readthedocs.io/en/latest/
- HydroMT Core: https://deltares.github.io/hydromt/latest/
- SFINCS Formulation & Global Validation: Leijnse et al. (2021); Eilander et al. (2023); Sadana et al. (2026)

---

## 1. Executive Summary & Modeling Strategy

This repository implements a **Unified Standalone 2D Hydrodynamic Flood Hazard Modeling Pipeline (v2.2)** using **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) via **HydroMT `0.10.1`** and **`hydromt-sfincs 1.2.2`** across all **17 clustered watershed basins** (`DAS_101` to `DAS_114`, with Mentawai disaggregated into `DAS_108_A`–`D`) as well as a **Unified Whole-Province Sumatera Barat Domain** (`SUMBAR_ALL`, `~45,216.5 km²`). Both workflows execute the exact same Single Source of Truth physics and post-processing core (`scripts/flood_core.py`).

### Core Modeling Principles (National Indonesian *Kabupaten* & Provincial v2.2 Standard):
1. **Indonesian Auto-UTM & National Portability**:
   Automatically detects the appropriate WGS 84 UTM zone across all of Indonesia (`EPSG:32646–32654` North / `EPSG:32746–32754` South via `scripts/geo_utils.py`) and standardizes BIG RBI land-cover parameterization via the canonical 15-class national table (`lookup_tables/national_rbi_lookup.csv`).
2. **Dynamic-Recession Direct Rainfall-on-Grid (Design Storms & Historical Event Hindcasts)**:
   SFINCS applies 24-hour design storm hyetographs (`RP2–RP100`) or multi-day historical event rainfall cubes (e.g., Cyclone Senyar Nov 2025 `senyar2025`, 168 h UTC fused from NASA GPM IMERG V07 and 18 BMKG Sumbar gauges via log-space Gaussian-decayed multiplicative bias correction; Huffman et al., 2023; Barnes, 1964; Vila et al., 2009; Funk et al., 2015) directly onto active computational cells, padded with explicit zero-intensity recession hours scaled dynamically by catchment area (`24 h` for `< 500 km²`, `36 h` for `500–1,500 km²`, `48 h` for `1,500–15,000 km²`, and **`60 h` for provincial domains `>= 15,000 km²`**), with auto-event timeline detection, optional USWB/WMO Areal Reduction Factor (`apply_arf=False` by default), and safe numerical tuning (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
3. **Strict Active Watershed Masking, DEM Sanitization, Caldera Lake Drainage & DEM-Directed Outflows**:
   Active cells are strictly masked to the hydrological catchment polygon (`mask: das_region`, `reset_mask: true`) so open ocean and neighboring catchments remain inactive (`msk=0`), cutting active cell counts by 40%–70%. Native FABDEM chips (`v4_vrt_`) undergo NoData sanitization (`<= -500 m`, `>= 1e6`) and local coastal ocean fill (`< 5.0 m -> 0.0 m`) to prevent steep coastal cliff NoData spikes. Major permanent lakes (`>= 5.0 km²`, e.g., Danau Maninjau, Danau Singkarak, Danau Diateh, Danau Dibaruh) have eroded interior cores (`buffer(-dx)`) removed from the active domain (`msk=0`) and ringed with free-draining shoreline outflows (`msk=3`) inside `data/lake.gpkg` (`extract_major_lake_cores_and_masks`) to prevent caldera water towers. Coastal waterlevel cells (`msk=2`, $z \le 0$) receive **Mean Higher High Water (MHHW `+0.80 m`)** tidal backwater via native `sfincs.bnd`/`sfincs.bzs`, paired with R-tree **DEM-directed transboundary river outflows (`msk=3`, `detect_domain_outflows`)** that verify downhill drainage (`inflow_rise_thresh_m=2.0 m`), retain steep coastal headland river mouths, and rasterize with scale-aware buffers (`max(300 m, 1.5 × dx)`, `all_touched=True`).
4. **Dual-Scale Subgrid Topography, On-the-Fly DEM Chipping & Pre-Field River Burning**:
   - **Per-DAS / *Kabupaten* (`1:50,000`, `10 m` output)**: Defaults to **80 m flux mesh / 10 m subgrid** (`configs/sfincs_standalone_build_80m_fast.yml`, `nr_subgrid_pixels: 8`, ~13× faster solver), with optional **40 m flux mesh / 10 m subgrid** (`configs/sfincs_standalone_build.yml`, `nr_subgrid_pixels: 4`).
   - **Unified Provincial (`1:250,000`, `30 m` output)**: Uses **240 m flux / 30 m native FABDEM subgrid** (`configs/sfincs_standalone_build_sumbar_provincial.yml`, 8–16 GB RAM) or **120 m flux / 30 m subgrid** (`configs/sfincs_standalone_build_sumbar_120m.yml`, 16–32 GB RAM).
   - Elevation chips are extracted and bilinearly reprojected on-the-fly via GDAL `WarpedVRT` directly from native **30 m bare-earth FABDEM** (`data_raw/fabdem/FABDEM30m_Sumbar.tif`). River centerlines enhanced with BIG RBI polygon widths (`data/rivers_ar.gpkg`) are burned using vegetated/aggraded Indonesian channel roughness ($n = 0.045$, Chow 1959 / Triatmodjo 2008) and pre-field fallback geometry ($w = 8/15/22\text{ m}$, $d = 0.35/0.55/0.80\text{ m}$, replaceable with BWS cross-section surveys).
5. **Modern USDA-NRCS Curve Number Infiltration (`CNB`, Single-Counted AMC)**:
   Uses SFINCS `v2.4.0+` Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile` in meters) derived from **Kementan Soil HSG × BIG RBI Land Cover** (`scripts/generate_cn_raster.py`, single-counted `AMC-II` for `RP2–RP10` and `AMC-III` via `cn2_to_cn3` for `RP25–RP100` with `initial_sat_frac=0.0`, `seff = S_max`, strictly avoiding AMC double-counting per **USDA-NRCS NEH Part 630**, **SNI 2415:2016**, and Deltares SFINCS), avoiding the broken legacy `scsfile` binary path in SFINCS `v2.4.0` (with constant-loss `data/soil_infiltration_100m.tif` retained as an explicit fallback).
6. **Unified Hydrostatic Post-Processing (15 cm Floor), Cliff-Guarded Downscaling & Separated Official MMU Profiles**:
   Runs identically across both 10 m (`1:50,000`) and 30 m (`1:250,000`) workflows via tiled halo streaming (`TILE_SIZE = 2048`, `< 1.5 GB` peak RAM in `scripts/flood_core.py`): applies **one-sided hydraulic-continuity cliff-guarded bilinear downscaling** (`max_wse_jump_m = 1.0 m` + `zs_active` downhill envelope), removes all pixels `< 0.15 m` (15 cm; Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021), repairs edge-NaN dropouts purely (`freeboard_m = 0.0`, `max_ext_dist_m = 80.0 m`; Neal et al., 2012; Schumann et al., 2014), enforces three-tier **Van Zuidam (1985)** slope protection (`5°/8°/15°` with mapped BIG RBI river protection), bridges roads/embankments (`bridge_radius = 3` / `30 m`), applies official scale-specific Indonesian MMU profiles (**`1.00 ha`** @ `1:50,000` per **SNI 6502.3:2010** vs. **`1.56 ha`** @ `1:250,000` per **SNI 6502.4:2010**, both with `0.09 ha` sub-DEM pinhole floor per **Hawker et al., 2022**, **Peraturan BIG No. 18/2021**, and **Perka BNPB No. 02/2012**), verifies mass balance via **exact subgrid hypsometric storage curves** (`sfincs_subgrid.nc`), and classifies hazard tiers per **Perka BNPB No. 02/2012** alongside a continuous Fuzzy Large FHI surrogate and outlier-screened QField validation.

---

## 2. Theoretical Formulation & Governing Equations

SFINCS solves the 2D depth-averaged simplified shallow water equations (local inertial / diffusive wave approximation) coupled with subgrid elevation-volume and roughness integration (Leijnse et al., 2021; Volp et al., 2013).

### 2.1 Continuity Equation (Conservation of Mass)
$$\frac{\partial \eta}{\partial t} + \frac{\partial (h u)}{\partial x} + \frac{\partial (h v)}{\partial y} = P - q_{\text{inf}}$$

Where:
* $\eta(x, y, t)$: Water surface elevation above datum (m).
* $h(x, y, t) = \eta - z_b$: Local water depth (m), where $z_b$ is bed elevation.
* $u, v$: Depth-averaged flow velocities in $x$ and $y$ directions (m/s).
* $P(x, y, t)$: Direct precipitation rate from the 24-hour design hyetograph (m/s).
* $q_{\text{inf}}(x, y)$: Spatially distributed soil infiltration rate (m/s).

### 2.2 Momentum Balance (Surface Friction & Gravity)
Under the simplified subgrid shallow-water formulation (with local inertia controlled by `alpha` and bed friction governed by distributed Manning's $n$):
$$u = \frac{R^{2/3}}{n \sqrt{|\nabla \eta|}} \left(-\frac{\partial \eta}{\partial x}\right), \qquad v = \frac{R^{2/3}}{n \sqrt{|\nabla \eta|}} \left(-\frac{\partial \eta}{\partial y}\right)$$

Where $R$ is the subgrid hydraulic radius and $n$ is the distributed Manning roughness coefficient mapped from BIG RBI Land Cover (`lookup_tables/manning_lookup.csv`).

---

## 3. Physical Soil Infiltration Parameterization

### 3.1 Primary v2.2 Standard: USDA-NRCS Curve Number with Recovery (`CNB`)
By default (`infiltration_mode="cnb"`), the v2.2 pipeline uses SFINCS `v2.4.0+` **Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile`)** in meters derived by `scripts/generate_cn_raster.py` from **Kementan Soil Texture (HSG A–D) × Canonical BIG RBI Land Cover (`lookup_tables/national_rbi_lookup.csv`)**:
* **Maximum Soil Moisture Retention**: $S_{\max} = \left(\frac{1000}{\text{CN}} - 10\right) \times 0.0254\text{ m}$
* **Return-Period Antecedent Moisture (Single-Counted per USDA-NRCS NEH Part 630 & SNI 2415:2016)**:
  - Frequent storms (`RP2`–`RP10`): `data/cn_amc2_100m.tif` (`AMC-II` average condition, `initial_sat_frac = 0.0` → `seff = S_max(AMC-II)`)
  - Extreme monsoon storms (`RP25`–`RP100`): `data/cn_amc3_100m.tif` (`AMC-III` wet condition via `cn2_to_cn3`, `initial_sat_frac = 0.0` → `seff = S_max(AMC-III)`, avoiding AMC double-counting!)
* **Critical Solver Guard**: Legacy `scsfile` (`cna`) is explicitly prohibited and stripped from `sfincs.inp` because `SFINCS v2.4.0 Galibier` exhibits a zero-runoff solver defect under legacy binary `scsfile` + `netamprfile`.

### 3.2 Fallback Option: Pre-Saturated AMC-III Constant-Loss Matrix (`qinf`)
When `infiltration_mode="qinf"` (or if CN rasters are absent), the pipeline falls back to the pre-calibrated AMC-III constant-loss matrix (`lookup_tables/soil_infiltration_lookup.csv`, `amc_scale=1.0` — no double scaling) reflecting saturated wet-monsoon soils (USDA-NRCS, 2004; Arsyad, 2010; Triatmodjo, 2008):

| Kementan Soil Texture | Paddy (Sawah) | Urban (Permukiman) | Dryland Farm (Tegalan) | Plantation (Perkebunan) | Forest (Hutan) | Shrub (Semak Belukar) | Default |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Halus (Clay)** | `0.025` | `0.005` | `0.090` | `0.110` | `0.225` | `0.130` | `0.090` |
| **Agak Halus (Clay Loam)** | `0.025` | `0.005` | `0.170` | `0.150` | `0.340` | `0.190` | `0.150` |
| **Sedang (Loam)** | `0.025` | `0.005` | `0.280` | `0.225` | `0.550` | `0.300` | `0.260` |
| **Agak Kasar (Sandy Loam)** | `0.025` | `0.005` | `0.450` | `0.375` | `0.825` | `0.525` | `0.450` |
| **Kasar (Sand)** | `0.025` | `0.005` | `0.750` | `0.550` | `1.300` | `0.825` | `0.750` |
| **Gambut (Peat)** | `0.025` | `0.005` | `0.075` | `0.090` | `0.110` | `0.090` | `0.075–0.110` |
| **Badan Air (Water)** | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` |

*(Units: $\text{mm/hr}$. Note: For future v3.0 migration to **HydroMT-SFINCS v2.0+ / SFINCS v2.5.0 Hautacam**, these binary `CNB` maps migrate cleanly to NetCDF `inffile` with `inftype = cnb` alongside native Quadtree adaptive refinement.)*

---

## 4. End-to-End Pipeline Architecture

```mermaid
graph TD
    subgraph Stage0["Stage 0: Spatial Data Preparation (Auto-UTM)"]
        D1["Native FABDEM 30m (WGS84)"] --> P0["notebook/master/00_data_preparation.ipynb"]
        D2["Kementan Soil GPKG"] --> P0
        D3["BIG RBI Land Cover & Rivers"] --> P0
        D4["Rainfall NetCDFs (RP2-RP100)"] --> P0
        P0 --> C1["data/cn_amc2_100m.tif & cn_amc3_100m.tif"]
        P0 --> C2["data/landcover_rbi.tif (30m)"]
        P0 --> C3["data/rivers.gpkg & rivers_ar.gpkg"]
    end

    subgraph Stage1to5["Stages 1-5: Unified SFINCS Execution (National v2.2 — flood_core.py)"]
        C1 & C2 & C3 --> S1["Step 1: Sanitized WarpedVRT Chip + Masked Base Model + Lake Cores + DEM Outflows"]
        S1 --> M1["models_sfincs_standalone/DAS_XXX (or SUMBAR_ALL)"]
        M1 --> S2["Step 2: 24h Rain + Auto-Recession (24-60h) + CNB + MHHW (+0.80m)"]
        S2 --> M2["models_sfincs_standalone/DAS_XXX_rpYY (or SUMBAR_ALL_rpYY)"]
        M2 --> S3["Step 3: Native SFINCS Solver (bin/sfincs.exe)"]
        S3 --> O1["sfincs_map.nc"]
        O1 --> S4["Step 4: Tiled Cliff-Guarded Downscale, 15cm Floor, 5°/8°/15° Slopes, Scale MMU & BNPB"]
        S4 --> R1["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._Flood_Depth.tif"]
        S4 --> R2["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Classes.tif"]
        S4 --> R3["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Index.tif"]
        S4 --> QA1["outputs/{DAS_XXX|Sumbar_All}/rpYY/qa_report.json (Subgrid Hypsometry)"]
        S4 --> QA2["outputs/{DAS_XXX|Sumbar_All}/rpYY/survey_validation.json"]
    end
```

---

## 5. BNPB Disaster Hazard Classification & Post-Processing Standard

Flood hazard classification follows **Peraturan Kepala BNPB No. 02 Tahun 2012 (Pedoman Umum Pengkajian Risiko Bencana)**:

### 5.1 Depth Threshold Matrix
* **Minimum Hazard Cutoff (`MIN_FLOOD_DEPTH_M` / `hmin`)**: $0.15\text{ m}$ (`15 cm`; pixels `< 0.15 m` are strictly excluded as `NaN` / Class `0` across Depth, FHI, and Classes rasters to filter shallow overland sheet-flow and DEM noise; Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021)
* **Rendah (Low Hazard / Class 1)**: $0.15\text{ m} \le h < 0.76\text{ m}$ (Green `#34A853`)
* **Sedang (Medium Hazard / Class 2)**: $0.76\text{ m} \le h \le 1.50\text{ m}$ (Amber `#FBBC05`)
* **Tinggi (High Hazard / Class 3)**: $h > 1.50\text{ m}$ (Red `#EA4335`)

### 5.2 Continuous Flood Hazard Index Surrogate (Fuzzy Large Membership)
To complement the statutory discrete Perka BNPB No. 02/2012 tiers (`0.333`, `0.667`, `1.000`), a continuous sigmoidal surrogate (Klir & Yuan, 1995) calibrated to the `0.76 m` and `1.50 m` BNPB depth thresholds is also generated (`NaN` for $h < 0.15\text{ m}$):
$$\text{FHI}(h) = \frac{1}{1 + \left(\frac{h}{x_0}\right)^{-s}}, \quad x_0 = 1.125\text{ m},\; s = 1.75$$

### 5.3 Unified Hydrostatic Post-Processing (v2.2), Cliff-Guarded Downscaling & Official Indonesian Scale-Specific MMU Profiles
To eliminate coarse-grid discretization artifacts, mountain cliff bleed, volcanic-apron checkerboard ("polka-dot") specks, and bilinear edge-NaN dropouts **without inventing synthetic water volume**, both per-DAS (`10 m`) and provincial (`30 m`) workflows execute the exact same 7-stage strictly hydrostatic tiled filter (`postprocess_sfincs_hazard_unified` in `scripts/flood_core.py`, `TILE_SIZE = 2048`, `< 1.5 GB` peak RAM):

1. **One-Sided Hydraulic-Continuity Cliff-Guarded Bilinear Downscaling (`max_wse_jump_m = 1.0 m`)**:
   Dry and sub-cutoff coarse cells (`zsmax - zb < hmin` or `msk != 1`) are masked before bilinear reprojection (`prepare_wet_zsmax_grid(return_active=True)`). Upward cross-cliff jumps (`zs_bil_wet > zs_nn + 1.0 m`) snap back to the exact nearest wet cell `zs_nn`, while downhill surfaces follow the terrain-following active envelope `min(zs_wet_smooth, zs_bil_all)` (Neal et al., 2012; Schumann et al., 2014). This eliminates both 200+ m Bukit Barisan cliff bleed and coarse-grid (`240 m`) volcanic-apron polka-dot bands while keeping lowland floodplains smoothly interpolated.
2. **15 cm Hazard Cutoff & Three-Tier Geomorphic Slope Protection with RBI River Shield**:
   Strictly removes all pixels below `hmin = 0.15 m` (15 cm; Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021) and applies three **Van Zuidam (1985)** geomorphological slope guards while **always protecting mapped BIG RBI river corridors** (`30 m` buffer) so mountain flash-flood (*banjir bandang*) channels remain intact:
   - **`hillslope_slope_deg = 5.0°`**: sieves disconnected non-river hillslope micro-patches smaller than `hillslope_mmu_ha` (`1.00 ha` @ 1:50,000; `1.56 ha` @ 1:250,000).
   - **`max_slope_deg = 8.0°`**: prunes narrow unchannelized steep hillslope sheet-flow ribbons.
   - **`steep_cliff_deg = 15.0°`**: prunes unchannelized steep cliff-wall subgrid pooling artifacts.
3. **Pure Bilinear Edge-NaN Recovery (`freeboard_m = 0.0`, `max_ext_dist_m = 80.0 m`)**:
   Extrapolates the smoothed simulated water surface ($z_s$) outward up to `max_ext_dist_m` (`80 m` standard across 10 m and 30 m unified outputs; `40 m` on 40 m urban mesh) strictly to repair bilinear edge-NaN dropouts where true simulated $z_s - z_{\text{DEM}} \ge 0.15\text{ m}$ (Neal et al., 2012; Schumann et al., 2014). Deterministic `freeboard_m` is strictly **`0.0 m`** (zero invented water).
4. **Hydro-morphological Bridging & Enclosed Hole-Filling**:
   Disk kernel (`bridge_radius=3`, `30 m` physical radius matching Indonesian arterial roads/embankments `10–30 m` wide, automatically converted to pixels on 10 m vs. 30 m grids; Soille, 2003) bridges narrow road cuts/culverts and fills enclosed flat voids up to `hole_mmu_ha` **strictly where hydrostatically submerged** ($z_s - z_{\text{DEM}} \ge 0.15\text{ m}$; dry hills remain dry).
5. **Boundary Anti-Aliasing**:
   Euclidean signed-distance transform smoothing ($\sigma = 1.0\text{ px}$ physical equivalent; Borgefors, 1986) removes jagged pixel staircases; any post-smoothed pixel falling `< 0.15 m` is strictly set to `NaN`.
6. **Separated Official Indonesian Scale-Specific MMU Profiles (`MMU_PROFILES`)**:
   Both workflows enforce 4-connected cleanup and write the governing statutory standard directly into GeoTIFF metadata tags (`mmu_scale`, `mmu_standard`, `unified_engine="v2.2"`):

   | Workflow & Master Notebook | Statutory Scale | Output Pixel | `island_mmu_ha` / `hole_mmu_ha` / `hillslope_mmu_ha` | Sub-DEM Floor (`min_hole_ha`) | Regulatory & Scientific Justification |
   | :--- | :---: | :---: | :---: | :---: | :--- |
   | **Per-DAS / *Kabupaten*** (`01_sfincs_flood_hazard_run.ipynb`) | **1:50,000** | `10 m` | **`1.00 ha`** (`100 m × 100 m` = `2 mm × 2 mm`) | `0.09 ha` (`30 m × 30 m`) | **Perka BNPB No. 02/2012** (*Kabupaten/Kota* 1:50,000), **SNI 6502.3:2010**, **Peraturan BIG No. 18/2021**; sub-DEM pinhole floor = 1 native FABDEM pixel (**Hawker et al., 2022**). |
   | **Unified Provincial** (`02_sfincs_flood_hazard_sumbar_all.ipynb`) | **1:250,000** | `30 m` | **`1.56 ha`** (`125 m × 125 m` = `0.5 mm × 0.5 mm`) | `0.09 ha` (`30 m × 30 m`) | **Perka BNPB No. 02/2012** (Provinsi 1:250,000), **SNI 6502.4:2010**, **Peraturan BIG No. 18/2021** (`0.5 mm` digital raster legibility; empirically retains `88.4%` [61/69] of provincial QField hits vs. `78.3%` under a coarser `6.25 ha` print-minimum sieve). |

7. **Subgrid Hypsometric QA & Survey Validation**:
   Verifies mass balance directly from `sfincs_subgrid.nc` (`z_level`, `z_volmax`) in `scripts/qa_checks.py` and validates against outlier-screened QField observations (`hmin=0.15`, `max_valid_depth_m=8.0` in `scripts/validate_against_survey.py`).

---

## 6. Directory Layout & Data Artifacts

```text
sumbar_flood_hazard/
├── bin/                                      # Native Windows 64-bit SFINCS v2.4.0 Galibier & DLLs
├── configs/
│   ├── sfincs_standalone_build.yml                   # Per-DAS 40 m flux / 10 m subgrid (urban priority)
│   ├── sfincs_standalone_build_80m_fast.yml          # Per-DAS 80 m flux / 10 m subgrid (Kabupaten default)
│   ├── sfincs_standalone_build_sumbar_provincial.yml # Provincial 240 m flux / 30 m subgrid (8–16 GB RAM)
│   └── sfincs_standalone_build_sumbar_120m.yml       # Provincial 120 m flux / 30 m subgrid (16–32 GB RAM)
├── data_raw/                                 # Native source datasets (FABDEM30m_Sumbar.tif, RBI, Kementan)
├── data/                                     # Analysis-ready rasters & vectors (Auto-UTM; EPSG:32747 in Sumbar)
│   ├── cn_amc2_100m.tif & cn_amc3_100m.tif   # USDA-NRCS Curve Number rasters (AMC-II & AMC-III for CNB)
│   ├── soil_infiltration_100m.tif            # Kementan x RBI AMC-III constant-loss fallback (mm/hr)
│   ├── landcover_rbi.tif                     # BIG RBI integer land cover raster (30 m)
│   ├── rivers.gpkg & rivers_ar.gpkg          # BIG RBI river centerlines & river width polygons
│   ├── lake.gpkg                             # Permanent waterbody masks (excluded from flood hazard)
│   ├── das_clusters/sumbar_das_cluster.gpkg  # 17 watershed cluster boundaries
│   ├── rainfall/                             # Hourly design storms (RP2–RP100) & event NetCDFs (senyar2025)
│   └── rainfall_Senyar/                      # Cyclone Senyar (Nov 2025) GPM IMERG V07 + BMKG fusion workspace
├── lookup_tables/
│   ├── national_rbi_lookup.csv               # Canonical 15-class Indonesian BIG RBI Manning & CN table
│   ├── manning_lookup.csv                    # RBI integer class -> Manning's n
│   └── soil_infiltration_lookup.csv          # Soil texture x Land cover -> AMC-III qinf fallback
├── models_sfincs_standalone/                 # SFINCS base models & RP/event simulation runs
├── outputs/                                  # Final hazard deliverables (GeoTIFFs, QMLs & QA JSONs)
│   └── DAS_106/rp100/
│       ├── DAS106_RP100_Flood_Depth.tif
│       ├── DAS106_RP100_Flood_Depth_raw.tif
│       ├── DAS106_RP100_FloodHazard_Index.tif (+ .qml)
│       ├── DAS106_RP100_FloodHazard_Classes.tif (+ .qml)
│       ├── qa_report.json
│       └── survey_validation.json
├── scripts/                                  # Unified flood_core.py, provincial_domain.py, pipeline, geo_utils, CN & QA
├── tests/                                    # Automated pytest unit test suite (74 tests incl. unified parity & event forcing)
├── notebook/master/                          # 00_data_preparation, 00_sanyar_rainfall_data_preparation, 01 (1:50k) & 02 (1:250k)
├── data_catalog_sfincs.yml                   # HydroMT 0.10.1 / hydromt_sfincs 1.2.2 data catalog
├── pyproject.toml & uv.lock                  # Reproducible Python 3.12 dependency specification
└── docs/                                     # Engineering documentation
```

---

## 7. Python Execution Environment (`.venv` via `uv`)

The pipeline operates in a single reproducible Python 3.12 virtual environment managed by **`uv`**:

```powershell
uv sync --extra dev
.\.venv\Scripts\python.exe -m ipykernel install --user --name hydromt-sfincs --display-name "HydroMT-SFINCS"
.\.venv\Scripts\python.exe -m pytest
```

All C-libraries (`gdal`, `geos`, `proj`, `netcdf4`, `openmp`) are bundled natively without requiring Docker on Windows.

---

## 8. Verified Scientific & Regulatory References

1. **Leijnse, T., van Ormondt, M., Nederhoff, K., & van Dongeren, A. (2021).** *Modeling compound flooding in coastal systems using a computationally efficient reduced-physics solver: Including fluvial, pluvial, tidal, wind- and wave-driven processes.* **Coastal Engineering**, 163, 103796. [https://doi.org/10.1016/j.coastaleng.2020.103796](https://doi.org/10.1016/j.coastaleng.2020.103796)
2. **Eilander, D., Boisgontier, H., Bouaziz, L. J. E., Buitink, J., Couasnon, A., Dalmijn, B., Hegnauer, M., de Jong, T., Loos, S., Marth, I., & van Verseveld, W. (2023).** *HydroMT: Automated and reproducible model building and analysis.* **Journal of Open Source Software**, 8(83), 4897. [https://doi.org/10.21105/joss.04897](https://doi.org/10.21105/joss.04897)
3. **Eilander, D., Couasnon, A., Leijnse, T., Ikeuchi, H., Yamazaki, D., Muis, S., Dullaart, J., Haag, A., Winsemius, H. C., & Ward, P. J. (2023).** *A globally applicable framework for compound flood hazard modeling.* **Natural Hazards and Earth System Sciences**, 23(2), 823–846. [https://doi.org/10.5194/nhess-23-823-2023](https://doi.org/10.5194/nhess-23-823-2023)
4. **Sadana, T., Aerts, J. C. J. H., Eilander, D., Merz, B., de Moel, H., Busker, T., Bril, V. C., & de Bruijn, J. (2026).** *Validation of the open-source hydrodynamic model SFINCS on historical river floods at the global scale.* **Hydrology and Earth System Sciences**, 30(17), 5491–5519. [https://doi.org/10.5194/hess-30-5491-2026](https://doi.org/10.5194/hess-30-5491-2026)
5. **Volp, N. D., van Prooijen, B. C., & Stelling, G. S. (2013).** *A finite volume approach for shallow water flow accounting for high-resolution bathymetry and roughness data.* **Water Resources Research**, 49(7), 4126–4135. [https://doi.org/10.1002/wrcr.20315](https://doi.org/10.1002/wrcr.20315)
6. **Hawker, L., Uhe, P., Paulo, L., Sosa, J., Savage, J., Sampson, C., & Neal, J. (2022).** *A 30m global map of elevation with forests and buildings removed.* **Environmental Research Letters**, 17(2), 024016. [https://doi.org/10.1088/1748-9326/ac4d4f](https://doi.org/10.1088/1748-9326/ac4d4f)
7. **USDA Natural Resources Conservation Service (2004).** *National Engineering Handbook (NEH), Part 630: Hydrology, Chapter 10.* USDA-NRCS, Washington, D.C.
8. **Arsyad, S. (2010).** *Konservasi Tanah dan Air* (Edisi Kedua). IPB Press, Bogor; and **Triatmodjo, B. (2008).** *Hidrologi Terapan.* Beta Offset, Yogyakarta.
9. **Chow, V. T. (1959).** *Open-Channel Hydraulics.* McGraw-Hill, New York; **Arcement, G. J., & Schneider, V. R. (1989).** *Guide for Selecting Manning's Roughness Coefficients for Natural Channels and Flood Plains.* USGS Water-Supply Paper 2339. [https://doi.org/10.3133/wsp2339](https://doi.org/10.3133/wsp2339); and **Kalyanapu, A. J., Burian, S. J., & McPherson, T. N. (2009).** *Effect of land use-based surface roughness on hydrologic model output.* **Journal of Spatial Hydrology**, 9(2), 51–71.
10. **Soille, P. (2003).** *Morphological Image Analysis: Principles and Applications* (2nd ed.). Springer. [https://doi.org/10.1007/978-3-662-05088-0](https://doi.org/10.1007/978-3-662-05088-0); and **Borgefors, G. (1986).** *Distance transformations in digital images.* CVGIP, 34(3), 344–371. [https://doi.org/10.1016/S0734-189X(86)80047-0](https://doi.org/10.1016/S0734-189X(86)80047-0)
11. **Klir, G. J., & Yuan, B. (1995).** *Fuzzy Sets and Fuzzy Logic: Theory and Applications.* Prentice Hall, Upper Saddle River, NJ — *(Fuzzy Large continuous FHI surrogate calibrated to Perka BNPB thresholds)*.
12. **Wing, O. E. J., et al. (2018).** *Estimates of present and future flood risk in the conterminous United States.* **Environmental Research Letters**, 13(3), 034023; **Sampson, C. C., et al. (2015).** **Water Resources Research**, 51(9), 7358–7381; **Bates, P. D., et al. (2021).** **Water Resources Research**, 57(2), e2020WR028673 — *(Standard `0.15 m` [15 cm] minimum significant flood hazard cutoff)*.
13. **Neal, J., Schumann, G., & Bates, P. (2012).** **Water Resources Research**, 48(11), W11506; **Schumann, G. J.-P., et al. (2014).** **Journal of Hydrology**, 508, 289–298; **Van Zuidam, R. A. (1985).** *Aerial Photo-Interpretation in Terrain Analysis and Geomorphologic Mapping* (`5°/8°/15°` geomorphological slope tiers).
14. **Peraturan Kepala BNPB No. 02 Tahun 2012** (*Pedoman Umum Pengkajian Risiko Bencana*, 1:50,000 *Kabupaten/Kota* & 1:250,000 Provincial scales), **Permen PUPR No. 12/PRT/M/2014** (*Sistem Drainase Perkotaan*), **SNI 2415:2016** (*Tata Cara Perhitungan Debit Banjir Rencana*), **SNI 2830:2008**, **SNI 6502.3:2010** (*Peta Rupabumi Skala 1:50.000*), **SNI 6502.4:2010** (*Peta Rupabumi Skala 1:250.000*), **Peraturan BIG No. 18 Tahun 2021**, and **Pushidrosal TNI AL / BIG SRGI** (*Daftar Pasang Surut Teluk Bayur, Padang*).
15. **Huffman, G. J., Stocker, E. F., Bolvin, D. T., Nelkin, E. J., & Tan, J. (2023).** *GPM IMERG Late / Final Precipitation L3 Half Hourly 0.1 degree x 0.1 degree V07* [Data set]. NASA GES DISC. Late Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07](https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07); Final Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07) — *(Hourly satellite forcing for Cyclone Senyar Nov 2025 event hindcast).*
16. **Barnes, S. L. (1964).** *A technique for maximizing details in numerical weather map analysis.* **Journal of Applied Meteorology**, 3(4), 396–409. [https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2](https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2) — *(Gaussian distance-decay objective analysis for gauge–satellite ratio blending).*
17. **Vila, D. A., de Goncalves, L. G. G., Toll, D. L., & Rozante, J. R. (2009).** *Statistical evaluation of combined daily gauge observations and rainfall satellite estimates over continental South America.* **Journal of Hydrometeorology**, 10(2), 533–543. [https://doi.org/10.1175/2008JHM1048.1](https://doi.org/10.1175/2008JHM1048.1) — *(Multiplicative ratio satellite–gauge bias merging framework).*
18. **Funk, C., Peterson, P., Landsfeld, M., Pedreros, D., Verdin, J., Shukla, S., Husak, G., Rowland, J., Harrison, L., Hoell, A., & Michaelsen, J. (2015).** *The climate hazards infrared precipitation with stations—a new environmental record for monitoring extremes.* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66) — *(Operational distance-decayed multiplicative ratio blending for extreme precipitation monitoring).*
