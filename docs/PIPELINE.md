# HydroMT-SFINCS Standalone 2D Flood Hazard Pipeline (v2.3)
### Indonesia Portable Direct Rainfall-on-Grid 2D Hydrodynamic Modeling Standard

Referenced against official Deltares documentation and core peer-reviewed literature:
- HydroMT-SFINCS Plugin: https://deltares.github.io/hydromt_sfincs/latest/
- SFINCS Model Documentation: https://sfincs.readthedocs.io/en/latest/
- HydroMT Core: https://deltares.github.io/hydromt/latest/
- SFINCS Formulation & Global Validation: Leijnse et al. (2021); Eilander et al. (2023a, 2023b); Sadana et al. (2026)

---

## 1. Executive Summary & Modeling Strategy

This repository implements a **National Portable Standalone 2D Hydrodynamic Flood Hazard Modeling Pipeline (v2.3)** using **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) via **HydroMT `0.10.1`** and **`hydromt-sfincs 1.2.2`**. Validated across **17 clustered watershed basins** (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) and a unified provincial domain (`SUMBAR_ALL`, `~45,216.5 km²`) in Sumatera Barat, it is portable to any Indonesian province via Auto-UTM (`EPSG:32646`–`32754`), pure-numeric YAML calibration (`scripts/tuning_config.py`), and one unified physics/post-processing engine (`scripts/flood_core.py`).

### Core Modeling Principles (National Indonesian *Kabupaten* & Provincial v2.3 Standard):
1. **Indonesian Auto-UTM & National Portability**:
   Automatically detects the WGS 84 UTM zone across Indonesia (`EPSG:32646`–`32654` North / `EPSG:32746`–`32754` South via `scripts/geo_utils.py`), auto-discovers province DEM/DAS files, and standardizes BIG RBI land-cover parameterization via the canonical 15-class national table (`lookup_tables/national_rbi_lookup.csv`).
2. **Standardized 72-Hour Recession Direct Rainfall-on-Grid & Coastal CHIRPS Repair**:
   SFINCS applies 24-hour design storm hyetographs (`RP2–RP100`) or optional multi-day historical event rainfall cubes (e.g., Cyclone Senyar Nov 2025 `senyar2025`, fused from NASA GPM IMERG V07 and BMKG gauges; Huffman et al., 2023; Funk et al., 2015) directly onto active computational cells, padded with a **standardized locked `72-hour` zero-intensity recession** (`96 h` total for 24 h storms) so small coastal and large `>5,000 km²` inland basins alike drain completely (`late_peaking <= 1.0%`). Coastal land-mask NaNs in coarse `0.05°` CHIRPS grids are automatically repaired from nearest land pixels (`<= 25%` threshold), with direct numeric `rainfall_arf` (`1.00` default) and stable numerical settings (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
3. **Strict Active Watershed Masking, DEM Sanitization, Caldera Lake Drainage & DEM-Directed Outflows**:
   Active cells are strictly masked to the hydrological catchment polygon (`mask: das_region`, `reset_mask: true`, `msk=0` outside basin). Native FABDEM chips (`v4_vrt_`) undergo NoData sanitization (`<= -500 m`, `>= 1e6`) and local coastal ocean fill (`< 5.0 m -> 0.0 m`). Major permanent lakes (`>= 5.0 km²`) have eroded interior cores (`msk=0`) ringed with free-draining shoreline outflows (`msk=3`) inside `data/lake.gpkg`. Coastal waterlevel cells (`msk=2`, $z \le 0$) receive local Pushidrosal **Mean Higher High Water (`coastal_mhhw_m`, `+0.80 m` in Sumbar; `0.00 m` for inland basins)** via `sfincs.bnd`/`sfincs.bzs`, paired with R-tree **DEM-directed transboundary river outflows (`msk=3`)**.
4. **Dual-Scale Subgrid Topography, Safe Zero-Extrapolation River Burning & Gorge Breaching**:
   - **Per-DAS / *Kabupaten* (`1:25,000`, `10 m` output)**: Supports **80 m flux / 10 m subgrid** (`grid_res_m: 80`, fast default) or **40 m flux / 10 m subgrid** (`grid_res_m: 40`, narrow gorges & urban corridors; Volp et al., 2013).
   - **Unified Provincial (`1:250,000`, `30 m` output)**: Uses **240 m flux / 30 m subgrid** (8–16 GB RAM) or **120 m flux / 30 m subgrid** (16–32 GB RAM).
   - Elevation chips are bilinearly resampled on-the-fly via GDAL `WarpedVRT` from native **30 m bare-earth FABDEM** (Hawker et al., 2022). River centerlines enhanced with BIG RBI polygon widths (`data/rivers_ar.gpkg`) are burned via `burn_rivers_safe_into_dem()` — permanently eliminating `hydromt_sfincs 1.2.2`'s steep-slope extrapolation chasms (`-100 m` pits) while supporting bounded monotonic canyon-dam breaching (`gorge_breach_max_m`) and direct numeric channel geometry (`river_depth_trunk_m`, `river_width_trunk_m`, `river_manning_n`; Chow, 1959; Arcement & Schneider, 1989).
5. **Modern USDA-NRCS Curve Number Infiltration (`CNB`, Single-Counted AMC)**:
   Uses SFINCS `v2.4.0+` Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile` in meters) derived from **Kementan Soil HSG × BIG RBI Land Cover** (`scripts/generate_cn_raster.py`, single-counted `AMC-II` for `RP2–RP10` and `AMC-III` for `RP25–RP100`, or continuous numeric `cn_amc_level` in `[1.0, 3.0]` with `initial_sat_frac=0.0`; **USDA-NRCS NEH Part 630**; **SNI 2415:2016**), replacing the defective legacy `scsfile` path in SFINCS `v2.4.0`.
6. **Unburned-Ground Downscaling, Strict 15 cm Cutoff & Official Indonesian MMU Profiles**:
   Runs identically across `10 m` and `30 m` products via tiled halo streaming (`TILE_SIZE = 2048`, `< 1.5 GB` RAM in `scripts/flood_core.py`): downscales `zsmax` onto pristine **unburned** ground elevations (`dem_chip.tif` via `WarpedVRT`) so carved hydraulic channels never inflate mapped flood depths, applies one-sided cliff-guarded bilinear interpolation (`max_wse_jump_m`; Neal et al., 2012), strictly removes pixels `< 0.15 m` (`15 cm`; Wing et al., 2018; Permen PUPR No. 12/PRT/M/2014), keeps `freeboard_m = 0.0 m`, enforces three-tier **Van Zuidam (1985)** slope protection (`5°/8°/15°` protecting BIG RBI rivers), applies official scale-specific MMU profiles (`1.00 ha` for `1:25,000` *Kabupaten* output per **SNI 6502.3:2010** vs. `1.56 ha` @ `1:250,000` per **SNI 6502.4:2010**, both with `0.09 ha` sub-DEM floor per **Hawker et al., 2022** and **Peraturan BIG No. 18/2021**), verifies subgrid hypsometric volume balance (`qa_report.json`), logs `tuning_parameters.json`, and stitches seamless *Kabupaten/Kota* maps (`scripts/mosaic_kabkot_seamless.py`).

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

### 3.1 Primary v2.3 Standard: USDA-NRCS Curve Number with Recovery (`CNB`)
By default (`infiltration_mode="cnb"`), the pipeline uses SFINCS `v2.4.0+` **Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile`)** in meters derived by `scripts/generate_cn_raster.py` from **Kementan Soil Texture (HSG A–D) × Canonical BIG RBI Land Cover (`lookup_tables/national_rbi_lookup.csv`)**:
* **Maximum Soil Moisture Retention**: $S_{\max} = \left(\frac{1000}{\text{CN}} - 10\right) \times 0.0254\text{ m}$
* **Antecedent Moisture (Single-Counted per USDA-NRCS NEH Part 630 & SNI 2415:2016)**:
  - Default auto-selection (`cn_amc_level = None`): `AMC-II` (`2.0`) for `RP2`–`RP10` and `AMC-III` (`3.0`) for `RP25`–`RP100`, with `initial_sat_frac = 0.0` (`seff = S_max(AMC)`).
  - Continuous numeric calibration: any `cn_amc_level` in `[1.0, 3.0]` smoothly blends `AMC-I / II / III` CN surfaces.
* **Critical Solver Guard**: Legacy `scsfile` (`cna`) is explicitly prohibited and stripped from `sfincs.inp` because `SFINCS v2.4.0 Galibier` exhibits a zero-runoff solver defect under legacy binary `scsfile` + `netamprfile`.

### 3.2 Fallback Option: Pre-Saturated AMC-III Constant-Loss Matrix (`qinf`)
When `infiltration_mode="qinf"` (or if CN rasters are absent), the pipeline falls back to the pre-calibrated AMC-III constant-loss matrix (`lookup_tables/soil_infiltration_lookup.csv`, `amc_scale=1.0`; USDA-NRCS, 2004):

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

    subgraph Stage1to5["Stages 1-5: Unified SFINCS Execution (National v2.3 — flood_core.py)"]
        C1 & C2 & C3 --> S1["Step 1: WarpedVRT Chip + Safe River Burn/Breach + Lake Cores + DEM Outflows"]
        S1 --> M1["models_sfincs_standalone/DAS_XXX (or SUMBAR_ALL)"]
        M1 --> S2["Step 2: 24h Rain + Standardized 72h Recession + CNB + Local MHHW"]
        S2 --> M2["models_sfincs_standalone/DAS_XXX_rpYY (or SUMBAR_ALL_rpYY)"]
        M2 --> S3["Step 3: Native SFINCS Solver (bin/sfincs.exe)"]
        S3 --> O1["sfincs_map.nc"]
        O1 --> S4["Step 4: Unburned-Ground Downscale, 15cm Floor, 5/8/15 deg Slopes, Scale MMU & Hazard Classes"]
        S4 --> R1["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._Flood_Depth.tif"]
        S4 --> R2["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Classes.tif"]
        S4 --> R3["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Index.tif"]
        S4 --> QA1["outputs/{DAS_XXX|Sumbar_All}/rpYY/qa_report.json & tuning_parameters.json"]
        S4 --> QA2["outputs/{DAS_XXX|Sumbar_All}/rpYY/survey_validation.json"]
    end
```

---

## 5. Flood Hazard Classification & Post-Processing Standard

Maximum inundation depth is partitioned into three discrete **Flood Hazard Classes** (*Kelas Bahaya Banjir*; see Section 8 for regulatory references):

### 5.1 Depth Threshold Matrix
* **Minimum Hazard Cutoff (`MIN_FLOOD_DEPTH_M` / `hmin`)**: $0.15\text{ m}$ (`15 cm`; pixels `< 0.15 m` are strictly excluded as `NaN` / Class `0` across Depth, FHI, and Classes rasters; Wing et al., 2018; Permen PUPR No. 12/PRT/M/2014)
* **Rendah (Low Hazard / Class 1)**: $0.15\text{ m} \le h < 0.76\text{ m}$ (Green `#34A853`)
* **Sedang (Medium Hazard / Class 2)**: $0.76\text{ m} \le h \le 1.50\text{ m}$ (Amber `#FBBC05`)
* **Tinggi (High Hazard / Class 3)**: $h > 1.50\text{ m}$ (Red `#EA4335`)

### 5.2 Continuous Flood Hazard Index Surrogate (Fuzzy Large Membership)
To complement the discrete Flood Hazard Classes (`0.333`, `0.667`, `1.000`), a continuous sigmoidal surrogate calibrated to the `0.76 m` and `1.50 m` depth class thresholds is generated (`NaN` for $h < 0.15\text{ m}$):
$$\text{FHI}(h) = \frac{1}{1 + \left(\frac{h}{x_0}\right)^{-s}}, \quad x_0 = 1.125\text{ m},\; s = 1.75$$

### 5.3 Unified Hydrostatic Post-Processing (v2.3), Unburned-Ground Downscaling & Official Indonesian MMU Profiles
To eliminate coarse-grid discretization artifacts, mountain cliff bleed, and bilinear edge-NaN dropouts **without inventing synthetic water volume**, both per-DAS (`10 m`) and provincial (`30 m`) workflows execute the same 7-stage strictly hydrostatic tiled filter (`postprocess_sfincs_hazard_unified` in `scripts/flood_core.py`, `TILE_SIZE = 2048`, `< 1.5 GB` peak RAM):

1. **One-Sided Cliff-Guarded Bilinear Downscaling on Unburned Ground (`max_wse_jump_m`)**:
   Dry and sub-cutoff coarse cells (`zsmax - zb < hmin` or `msk != 1`) are masked before bilinear reprojection. Upward cross-cliff jumps (`zs_bil_wet > zs_nn + max_wse_jump_m`) snap back to `zs_nn`, while downhill surfaces follow `min(zs_wet_smooth, zs_bil_all)` (Neal et al., 2012). Crucially, ground elevation is sampled from pristine unburned `dem_chip.tif` via `WarpedVRT` so hydraulic river-burning/gorge-breaching trenches never inflate mapped above-ground depths.
2. **15 cm Hazard Cutoff & Three-Tier Geomorphic Slope Protection with RBI River Shield**:
   Strictly removes all pixels `< 0.15 m` (Wing et al., 2018) and applies three **Van Zuidam (1985)** slope guards while protecting mapped BIG RBI river corridors (`30 m` buffer): `hillslope_slope_deg = 5.0°` (disconnected micro-patch sieve), `max_slope_deg = 8.0°` (narrow sheet-flow ribbon prune), and `steep_cliff_deg = 15.0°` (steep cliff-wall pooling prune).
3. **Pure Bilinear Edge-NaN Recovery (`freeboard_m = 0.0`)**:
   Repairs bilinear edge-NaN dropouts outward up to `1.0 × dx` strictly where simulated $z_s - z_{\text{DEM}} \ge 0.15\text{ m}$ (Neal et al., 2012). Deterministic `freeboard_m` is strictly `0.0 m`.
4. **Hydro-morphological Bridging & Enclosed Hole-Filling**:
   Circular disk closing (`bridge_radius = 3`, `30 m` physical radius matching arterial road/embankment cuts) bridges culverts and fills enclosed voids up to `hole_mmu_ha` strictly where hydrostatically submerged ($z_s - z_{\text{DEM}} \ge 0.15\text{ m}$).
5. **Boundary Anti-Aliasing**:
   Signed-distance smoothing ($\sigma = 1.0\text{ px}$ physical equivalent) removes pixel staircases; any pixel falling `< 0.15 m` is strictly reset to `NaN`.
6. **Separated Official Indonesian Scale-Specific MMU Profiles (`MMU_PROFILES`)**:
   Both workflows enforce 4-connected cleanup and write the governing statutory standard directly into GeoTIFF metadata tags (`mmu_scale`, `mmu_standard`, `unified_engine="v2.2"`):

   | Workflow & Master Notebook | Output Map Scale | Output Pixel | `island_mmu_ha` / `hole_mmu_ha` / `hillslope_mmu_ha` | Sub-DEM Floor (`min_hole_ha`) | Regulatory & Scientific Justification |
   | :--- | :---: | :---: | :---: | :---: | :--- |
   | **Per-DAS / *Kabupaten*** (`01_sfincs_flood_hazard_run.ipynb`) | **1:25,000** | `10 m` | **`1.00 ha`** (`1:50,000` MMU standard: `100 m × 100 m` = `2 mm × 2 mm`) | `0.09 ha` (`30 m × 30 m`) | `10 m` output resolution supports `1:25,000` map scale while enforcing the `1.00 ha` (`1:50,000` standard) MMU per **SNI 6502.3:2010** and **Peraturan BIG No. 18/2021**; sub-DEM pinhole floor = 1 native FABDEM pixel (**Hawker et al., 2022**). |
   | **Unified Provincial** (`02_sfincs_flood_hazard_sumbar_all.ipynb`) | **1:250,000** | `30 m` | **`1.56 ha`** (`125 m × 125 m` = `0.5 mm × 0.5 mm`) | `0.09 ha` (`30 m × 30 m`) | **SNI 6502.4:2010** and **Peraturan BIG No. 18/2021** (`0.5 mm` digital raster legibility at `1:250,000`; empirically retains `88.4%` [61/69] of provincial QField hits vs. `78.3%` under a coarser `6.25 ha` print-minimum sieve). |

7. **Subgrid Hypsometric QA & Survey Validation**:
   Verifies mass balance directly from `sfincs_subgrid.nc` (`z_level`, `z_volmax`) in `scripts/qa_checks.py` and validates against outlier-screened QField observations (`hmin=0.15`, `max_valid_depth_m=8.0` in `scripts/validate_against_survey.py`).

---

## 6. Directory Layout & Data Artifacts

```text
sumbar_flood_hazard/
├── bin/                                      # Native Windows 64-bit SFINCS v2.4.0 Galibier & DLLs
├── configs/
│   ├── indonesia_basin_archetypes.yml                # 5 Indonesian basin archetypes (pure numeric)
│   ├── das_overrides_template.yml                    # Copy-and-edit template for new provinces
│   ├── das_overrides_sumbar.yml                      # Final Sumatera Barat production overrides
│   ├── sfincs_standalone_build.yml                   # Per-DAS 40 m flux / 10 m subgrid (gorges & urban)
│   ├── sfincs_standalone_build_80m_fast.yml          # Per-DAS 80 m flux / 10 m subgrid (fast default)
│   ├── sfincs_standalone_build_sumbar_provincial.yml # Provincial 240 m flux / 30 m subgrid (8–16 GB RAM)
│   └── sfincs_standalone_build_sumbar_120m.yml       # Provincial 120 m flux / 30 m subgrid (16–32 GB RAM)
├── data_raw/                                 # Native source datasets (FABDEM, RBI, Kementan)
├── data/                                     # Analysis-ready rasters & vectors (Auto-UTM)
│   ├── cn_amc2_100m.tif & cn_amc3_100m.tif   # USDA-NRCS Curve Number rasters (AMC-II & AMC-III)
│   ├── soil_infiltration_100m.tif            # Kementan x RBI constant-loss fallback (mm/hr)
│   ├── landcover_rbi.tif                     # BIG RBI integer land cover raster (30 m)
│   ├── rivers.gpkg & rivers_ar.gpkg          # BIG RBI river centerlines & river width polygons
│   ├── lake.gpkg                             # Permanent waterbody masks
│   ├── das_clusters/                         # Watershed cluster boundaries
│   └── rainfall/                             # Hourly design storms (RP2–RP100) & event NetCDFs
├── lookup_tables/                            # Canonical 15-class BIG RBI Manning & CN tables
├── models_sfincs_standalone/                 # SFINCS base models & RP/event simulation runs
├── outputs/                                  # Final GeoTIFFs, QMLs, QA & tuning audit JSONs
├── scripts/                                  # 16 core Python modules (flood_core, tuning_config, pipeline, mosaic, QA)
├── tests/                                    # Automated pytest unit test suite
├── notebook/master/                          # 00_data_preparation, 00b_qfield, 01 (1:25k), 02 (1:250k), 03 (KabKot mosaic)
├── data_catalog_sfincs.yml                   # HydroMT 0.10.1 / hydromt_sfincs 1.2.2 data catalog
├── pyproject.toml & uv.lock                  # Reproducible Python 3.12 dependency specification
└── docs/                                     # Technical documentation (EN + ID)
```

---

## 7. Python Execution Environment (`.venv` via `uv`)

The pipeline operates in a single reproducible Python 3.12 virtual environment managed by **`uv`**:

```powershell
uv sync --extra dev
.\.venv\Scripts\python.exe -m ipykernel install --user --name hydromt-sfincs --display-name "HydroMT-SFINCS"
.\.venv\Scripts\python.exe -m pytest -q
```

All C-libraries (`gdal`, `geos`, `proj`, `netcdf4`, `openmp`) are bundled natively without requiring Docker on Windows.

---

## 8. Core Scientific & Regulatory References

1. **Leijnse, T., van Ormondt, M., Nederhoff, K., & van Dongeren, A. (2021).** *Modeling compound flooding in coastal systems using a computationally efficient reduced-physics solver: Including fluvial, pluvial, tidal, wind- and wave-driven processes.* **Coastal Engineering**, 163, 103796. [https://doi.org/10.1016/j.coastaleng.2020.103796](https://doi.org/10.1016/j.coastaleng.2020.103796)
2. **Sadana, T., Aerts, J. C. J. H., Eilander, D., Merz, B., de Moel, H., Busker, T., Bril, V. C., & de Bruijn, J. (2026).** *Validation of the open-source hydrodynamic model SFINCS on historical river floods at the global scale.* **Hydrology and Earth System Sciences**, 30(17), 5491–5519. [https://doi.org/10.5194/hess-30-5491-2026](https://doi.org/10.5194/hess-30-5491-2026)
3. **Eilander, D., Boisgontier, H., Bouaziz, L. J. E., et al. (2023a).** *HydroMT: Automated and reproducible model building and analysis.* **Journal of Open Source Software**, 8(83), 4897. [https://doi.org/10.21105/joss.04897](https://doi.org/10.21105/joss.04897); and **Eilander, D., Couasnon, A., Leijnse, T., et al. (2023b).** *A globally applicable framework for compound flood hazard modeling.* **Natural Hazards and Earth System Sciences**, 23(2), 823–846. [https://doi.org/10.5194/nhess-23-823-2023](https://doi.org/10.5194/nhess-23-823-2023)
4. **Volp, N. D., van Prooijen, B. C., & Stelling, G. S. (2013).** *A finite volume approach for shallow water flow accounting for high-resolution bathymetry and roughness data.* **Water Resources Research**, 49(7), 4126–4135. [https://doi.org/10.1002/wrcr.20315](https://doi.org/10.1002/wrcr.20315)
5. **Neal, J., Schumann, G., & Bates, P. (2012).** *A subgrid channel model for simulating river hydraulics and floodplain inundation over large and data sparse areas.* **Water Resources Research**, 48(11), W11506. [https://doi.org/10.1029/2012WR012514](https://doi.org/10.1029/2012WR012514)
6. **Hawker, L., Uhe, P., Paulo, L., Sosa, J., Savage, J., Sampson, C., & Neal, J. (2022).** *A 30m global map of elevation with forests and buildings removed.* **Environmental Research Letters**, 17(2), 024016. [https://doi.org/10.1088/1748-9326/ac4d4f](https://doi.org/10.1088/1748-9326/ac4d4f)
7. **Chow, V. T. (1959).** *Open-Channel Hydraulics.* McGraw-Hill, New York; and **Arcement, G. J., & Schneider, V. R. (1989).** *Guide for Selecting Manning's Roughness Coefficients for Natural Channels and Flood Plains.* **USGS Water-Supply Paper 2339**. [https://doi.org/10.3133/wsp2339](https://doi.org/10.3133/wsp2339)
8. **USDA Natural Resources Conservation Service (2004).** *National Engineering Handbook (NEH), Part 630: Hydrology, Chapter 10.* USDA-NRCS, Washington, D.C.; and **BBSDLP Kementerian Pertanian** (*Peta Tekstur Tanah Skala 1:50.000*).
9. **Wing, O. E. J., Bates, P. D., Smith, A. M., Sampson, C. C., Johnson, K. A., Fargione, J., & Morefield, P. (2018).** *Estimates of present and future flood risk in the conterminous United States.* **Environmental Research Letters**, 13(3), 034023. [https://doi.org/10.1088/1748-9326/aaac65](https://doi.org/10.1088/1748-9326/aaac65) — *(Standard `0.15 m` [15 cm] minimum significant flood hazard cutoff).*
10. **Van Zuidam, R. A. (1985).** *Aerial Photo-Interpretation in Terrain Analysis and Geomorphologic Mapping.* Smits Publishers, The Hague — *(Geomorphic slope thresholds `5° / 8° / 15°`).*
11. *(Optional Historical Event Forcing)* **Huffman, G. J., et al. (2023).** *GPM IMERG L3 Half-Hourly 0.1° V07.* NASA GES DISC. [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07); and **Funk, C., et al. (2015).** *The climate hazards infrared precipitation with stations (CHIRPS).* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66)
12. **Indonesian Statutory & Cartographic Standards:** **Peraturan Kepala BNPB No. 02 Tahun 2012** (*Pedoman Umum Pengkajian Risiko Bencana*), **SNI 2415:2016** (*Tata Cara Perhitungan Debit Banjir Rencana*), **Permen PUPR No. 12/PRT/M/2014** (*Sistem Drainase Perkotaan*), **SNI 6502.3:2010** (`1:50,000` MMU `1.00 ha`), **SNI 6502.4:2010** (`1:250,000` MMU `1.56 ha`), **Peraturan BIG No. 18 Tahun 2021**, **BIG RBI 1:25,000**, and **Pushidrosal TNI AL / BIG SRGI** (*Daftar Pasang Surut Kepulauan Indonesia*).
