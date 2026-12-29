# Indonesia 2D Flood Hazard Mapping Pipeline (HydroMT-SFINCS v2.3)

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/abednb/sumbar_flood_hazard/blob/main/notebook/master/000_colab_sfincs_batch_runner.ipynb)

> **Language / Bahasa:** English | [**Dokumentasi Bahasa Indonesia (`docs/id/`)**](docs/id/README.md)

**National portable 2D hydrodynamic flood hazard modeling pipeline** built on **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) and **HydroMT `0.10.1` / `hydromt-sfincs 1.2.2`**. Originally developed and validated across **17 watershed clusters (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) in Provinsi Sumatera Barat**, this repository is engineered for direct handover to regional teams producing official **per-*Kabupaten/Kota* (`1:25,000`, `10 m` output)** and **Provincial (`1:250,000`, `30 m` output)** flood hazard maps across **all 38 Indonesian provinces** (Aceh `EPSG:32646` to Papua `EPSG:32754`).

---

## Handover Quickstart — Starting a New Province / *Kabupaten/Kota* Project

Colleagues on a new Windows PC do **not** need to edit core Python code to model another Indonesian province:

1. **Install the unified Python 3.12 environment (`.venv`)** *(one-time setup — see [`docs/WINDOWS_INSTALLATION_GUIDE.md`](docs/WINDOWS_INSTALLATION_GUIDE.md))*:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\env\setup_env.ps1
   # Or manually:
   uv sync --extra dev
   .\.venv\Scripts\python.exe -m ipykernel install --user --name hydromt-sfincs --display-name "HydroMT-SFINCS"
   .\.venv\Scripts\python.exe -m pytest -q
   ```
2. **Place raw province inputs in `data_raw/`**:
   - Bare-earth DEM (`data_raw/fabdem/` — native 30 m FABDEM, DEMNAS, or LiDAR; auto-discovered)
   - BIG RBI 1:25,000 vectors (`data_raw/rbi/` — land cover, river centerlines, river polygons, lakes)
   - Kementan 1:50,000 soil polygons (`data_raw/soil/`)
   - Watershed cluster polygons (`data/das_clusters/<province>_das_cluster.gpkg`) & administrative boundaries (`data_raw/admin_boundary/`)
   - Hourly design rainfall NetCDFs (`data/rainfall/rainfall_rp{2,5,10,25,50,100}_hourly.nc`)
3. **Prepare analysis-ready rasters & vectors (run once per province)**:
   - Open [`notebook/master/00_data_preparation.ipynb`](notebook/master/00_data_preparation.ipynb) with kernel **`HydroMT-SFINCS`**.
   - Auto-UTM detects the province's WGS 84 UTM zone (`EPSG:32646`–`32754`) and builds `landcover_rbi.tif`, `cn_amc2_100m.tif`, `cn_amc3_100m.tif`, `soil_infiltration_100m.tif`, `rivers.gpkg`, `rivers_ar.gpkg`, and `lake.gpkg`.
4. **Configure numeric fine-tuning (no `True/False` toggles)** & run per-DAS simulations:
   - Copy [`configs/das_overrides_template.yml`](configs/das_overrides_template.yml) to `configs/das_overrides_<province>.yml`.
   - Open [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](notebook/master/01_sfincs_flood_hazard_run.ipynb), point `DAS_OVERRIDES_YML` to your province YAML, choose a basin archetype (from [`configs/indonesia_basin_archetypes.yml`](configs/indonesia_basin_archetypes.yml)), and run `RP2`–`RP100` (each produces `10 m` Flood Depth, Continuous FHI, Flood Hazard Classes + QGIS `.qml`, `qa_report.json`, and `tuning_parameters.json`).
   - *(Optional field validation)* Clean QField High-Water Mark surveys via [`notebook/master/00b_qfield_survey_qc.ipynb`](notebook/master/00b_qfield_survey_qc.ipynb), then adjust only the numeric parameters below if `qa_report.json` or QField points indicate gorge ponding or tidal bias.
5. **Assemble seamless per-*Kabupaten/Kota* deliverables**:
   - Open [`notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb`](notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb) to stitch adjacent DAS runs seamlessly into final per-*Kabupaten/Kota* `10 m` GeoTIFF hazard maps ready for regional and national disaster risk reporting.

---

## Pure-Numeric Fine-Tuning Controls vs. Locked National Standards

All user-facing calibration levers in [`01_sfincs_flood_hazard_run.ipynb`](notebook/master/01_sfincs_flood_hazard_run.ipynb) and `configs/*.yml` are **direct physical numbers with units** (no cryptic `True/False` toggles):

| Numeric Lever | Units | Indonesia Range | Physical Role & Calibration Guidance |
| :--- | :---: | :---: | :--- |
| **`GRID_RES_M`** | `m` | `80` (fast) or `40` (gorge/urban) | 2D computational flux grid size (subgrid & final output remain `10 m`). |
| **`RIVER_DEPTH_TRUNK_M`** | `m` | `0.80` – `3.00` | Main trunk river bankfull depth (`0.80` silted coast, `2.0–2.2` incised gorge, `3.0` Kalimantan/Papua trunk); tributaries scale automatically. |
| **`RIVER_WIDTH_TRUNK_M`** | `m` | `22.0` – `45.0` | Fallback trunk river width (automatically widened up to `400 m` where `rivers_ar.gpkg` polygons exist). |
| **`RIVER_MANNING_N`** | $\text{s/m}^{1/3}$ | `0.030` – `0.045` | River channel friction (`0.045` vegetated/silted, `0.035` incised trunk, `0.030` concrete urban canal). |
| **`GORGE_BREACH_MAX_M`** | `m` | `0.0` – `10.0` | Maximum vertical cut through artificial 30 m FABDEM canyon-wall/bridge dams (`0.0` off on flat plains; `4.0–10.0` in steep mountain gorges). |
| **`COASTAL_MHHW_M`** | `m MSL` | `0.00` – `2.50` | Local Pushidrosal/BIG high-tide backwater on coastal boundaries (`0.00` pure inland basins; `0.80` Sumbar; `0.60` Pantura; `1.2–2.5` Kalimantan/Papua). |
| **`RAINFALL_ARF`** | multiplier | `0.75` – `1.00` | Areal Rainfall Factor (`1.00` for gridded areal storms; `0.80–0.95` if forcing a `>500 km²` basin with uniform point-station IDF). |
| **`CN_AMC_LEVEL`** | `1.0–3.0` | `None` (auto) or `1.0–3.0` | Soil wetness (`None` = auto `2.0` for `RP2–10` & `3.0` for `RP25–100`; or continuous `2.0` normal, `2.5` wet, `3.0` saturated). |
| **`KS_RECOVERY_MMHR`** | `mm/hr` | `0.0` – `1.5` | CNB infiltration recovery rate (`0.0` for 24 h storms; `0.5–1.5` for karst or multi-day storms). |
| **`MAX_WSE_JUMP_M`** | `m` | `0.50` – `1.00` | Cliff-guard ceiling during 10 m bilinear downscaling (`1.00` standard; `0.50–0.75` steep gorges/urban walls). |

### Locked National Engineering & Statutory Standards *(Do Not Modify Per DAS)*

| Standard Parameter | Locked Value | Purpose & Authority |
| :--- | :--- | :--- |
| **Post-Storm Recession (`RECESSION_HOURS`)** | **`72 hours`** *(total `96 h` for 24 h storm)* | Guarantees full hydrograph drainage (`late_peaking <= 1.0%`) across small coastal and large `>5,000 km²` inland Indonesian basins. |
| **Safe Zero-Extrapolation River Burning** | **Always ON** (`burn_rivers_safe_into_dem`) | Permanently eliminates `hydromt_sfincs 1.2.2` steep-slope extrapolation chasms (`-100 m` pits) while preserving unburned `dem_chip.tif` for true above-ground 10 m depth mapping. |
| **Infiltration Scheme (`CNB`)** | **USDA-NRCS `smax/seff/ks`** (`initial_sat_frac=0.0`) | Single-counted AMC-II (`RP2–10`) / AMC-III (`RP25–100`) from Kementan Soil HSG × BIG RBI Land Cover (**USDA-NRCS NEH Part 630**; **SNI 2415:2016**). |
| **Minimum Flood Hazard Depth (`hmin`)** | **`0.15 m` (`15 cm`)** | Strictly excludes `< 15 cm` sheet-flow noise across Depth, FHI, and Flood Hazard Classes (**Wing et al., 2018**; **Permen PUPR No. 12/PRT/M/2014**). |
| **Pure Hydrostatic Edge Recovery** | **`freeboard_m = 0.0 m`** | Zero synthetic water elevation inflation; recovers bilinear edge-NaNs strictly where simulated $z_s - z_{\text{DEM}} \ge 0.15\text{ m}$. |
| **Geomorphic Slope Guards** | **`5°` / `8°` / `15°`** *(BIG RBI rivers protected)* | Removes unchannelized hillslope/cliff noise while protecting mapped river corridors (**Van Zuidam, 1985**). |
| **Official Mapping Unit (MMU)** | **`1.00 ha`** (*Kabupaten* `1:25k` / `10 m`)<br>**`1.56 ha`** (*Provincial* `1:250k` / `30 m`)<br>`0.09 ha` sub-DEM pinhole floor | Aligns with **SNI 6502.3:2010** (`1:50k` `2×2 mm`), **SNI 6502.4:2010** (`1:250k` `0.5×0.5 mm`), **Peraturan BIG No. 18/2021**, and native 30 m FABDEM resolution (**Hawker et al., 2022**). |
| **Hazard Classes** | **Rendah `0.15–0.76 m`**, **Sedang `0.76–1.50 m`**, **Tinggi `> 1.50 m`** | 3-tier Flood Hazard Classification (*Kelas Bahaya Banjir*) plus continuous Fuzzy Large FHI surrogate (`0–1`) & QGIS `.qml`. |

---

## Clean Repository Structure

```text
sumbar_flood_hazard/
├── bin/                                    # Native Windows 64-bit SFINCS v2.4.0 Galibier solver & DLLs
├── configs/                                # HydroMT-SFINCS build grids & pure-numeric tuning YAMLs
│   ├── indonesia_basin_archetypes.yml      # 5 Indonesian basin archetypes (Aceh to Papua)
│   ├── das_overrides_template.yml          # Copy-and-edit template for colleagues in new provinces
│   ├── das_overrides_sumbar.yml            # Final Sumatera Barat production overrides (incl. fixed P2 DAS)
│   ├── sfincs_standalone_build.yml         # Per-DAS 40 m flux / 10 m subgrid (gorges & urban)
│   ├── sfincs_standalone_build_80m_fast.yml# Per-DAS 80 m flux / 10 m subgrid (fast Kabupaten default)
│   ├── sfincs_standalone_build_sumbar_provincial.yml # Provincial 240 m flux / 30 m subgrid (8-16 GB RAM)
│   └── sfincs_standalone_build_sumbar_120m.yml       # Provincial 120 m flux / 30 m subgrid (16-32 GB RAM)
├── docs/                                   # Technical documentation (English + Bahasa Indonesia)
│   ├── README.md / id/README.md            # Documentation indices
│   ├── WINDOWS_INSTALLATION_GUIDE.md / id/PANDUAN_INSTALASI_WINDOWS.md
│   ├── TUTORIAL.md / id/TUTORIAL.md        # Step-by-step execution & new-province handover tutorial
│   ├── PIPELINE.md / id/PIPELINE.md        # Hydrodynamic equations, physics & post-processing reference
│   └── BWS_DATA_SPECIFICATIONS.md / id/SPESIFIKASI_DATA_BWS.md
├── env/                                    # One-command Windows installer (setup_env.ps1) & requirements.txt
├── lookup_tables/                          # Canonical 15-class Indonesian BIG RBI Manning & CN lookup tables
├── notebook/
│   ├── master/                             # Clean version-controlled master notebooks (all provinces)
│   │   ├── 000_colab_sfincs_batch_runner.ipynb             # Cloud Runner: Google Colab High-RAM CPU batch + auto-resume
│   │   ├── 00_data_preparation.ipynb                       # Stage 0: Auto-UTM DEM, RBI, CNB & soil prep
│   │   ├── 00b_qfield_survey_qc.ipynb                      # Stage 0b: QField field survey QC & cleaning
│   │   ├── 00_senyar_rainfall_data_preparation.ipynb       # Optional: historical GPM IMERG + BMKG fusion
│   │   ├── 01_sfincs_flood_hazard_run.ipynb                # Stage 1: Per-DAS 10 m modeling (1:25,000)
│   │   ├── 01_sfincs_flood_hazard_SiklonSenyar.ipynb       # Optional: Per-DAS historical event hindcast
│   │   ├── 02_sfincs_flood_hazard_sumbar_all.ipynb         # Stage 2: Unified Provincial 30 m (1:250,000)
│   │   ├── 02_sfincs_flood_hazard_sumbar_SiklonSenyar.ipynb# Optional: Provincial historical event hindcast
│   │   ├── 03_KabupatenKota_seamless_flood_hazard.ipynb    # Stage 3: Seamless per-Kabupaten/Kota mosaic
│   │   └── 03_Provinsi_seamless_flood_hazard.ipynb         # Stage 3b: Seamless full-Province mosaic (outputs/Provinsi/)
│   └── sumbar2026/                         # Local Sumbar mass-production notebooks (17 fixed per-DAS all-RP)
├── scripts/                                # Core modular Python engine (16 production modules)
│   ├── _env.py                             # Automatic PROJ/GDAL/DLL environment loader
│   ├── flood_core.py                       # Unified v2.3 physics, safe river burn, unburned-DEM downscaling & MMU
│   ├── tuning_config.py                    # Pure-numeric tuning & YAML override resolver + audit JSON
│   ├── geo_utils.py                        # Indonesian Auto-UTM, 72 h standard recession, ARF, CN & RBI mapper
│   ├── sfincs_standalone_pipeline.py       # End-to-end per-DAS build, CHIRPS gap-fill forcing, solver & postprocess
│   ├── provincial_domain.py                # Unified provincial domain assembly & 1:250,000 post-processing
│   ├── mosaic_kabkot_seamless.py           # Seamless inter-DAS Kabupaten/Kota stitching & seam QA
│   ├── plot_seam_comparison.py             # Visual seam inspection helper for Stage 3
│   ├── perka_bnpb_classification.py        # Flood Hazard Classes classifier, FHI & QGIS .qml writer
│   ├── qa_checks.py                        # Roughness, mask, peak-timing & subgrid hypsometric volume QA
│   ├── validate_against_survey.py          # Outlier-screened QField ground-truth validation
│   ├── clean_qfield_survey.py              # QField High-Water Mark QA/QC cleaning engine
│   ├── generate_landcover_raster.py        # BIG RBI vector -> 30 m integer raster + Manning lookup
│   ├── generate_cn_raster.py               # Kementan HSG x BIG RBI -> 100 m CN (AMC-II & AMC-III)
│   ├── generate_soil_infiltration_raster.py# Kementan x BIG RBI -> 100 m constant-loss fallback raster
│   └── clean_storage.py                    # Safe workspace & geospatial temp cache cleaner
├── tests/                                  # Automated pytest regression & portability suite
├── tools/                                  # Standalone GIS utility notebooks (clustering, hillshade, clip)
├── data_catalog_sfincs.yml                 # Base HydroMT data catalog
└── pyproject.toml & uv.lock                # Locked Python 3.12 dependency specification
```

*Heavy spatial inputs (`data_raw/`, `data/`), built SFINCS meshes (`models_sfincs_standalone/`), regional run notebooks (`notebook/sumbar2026/`), final GeoTIFF deliverables (`outputs/`, `deliverables/`), `webgis/`, `regulation/`, and `templates/` are excluded from Git via `.gitignore` and stored locally / on Google Drive.*

---

## Core Scientific & Regulatory References

Only references directly governing the physical equations, datasets, thresholds, and Indonesian statutory standards implemented in this pipeline are listed:

### 1. 2D Hydrodynamic Solver, Automated Builder & Bare-Earth Subgrid Topography
* **Leijnse, T., van Ormondt, M., Nederhoff, K., & van Dongeren, A. (2021).** *Modeling compound flooding in coastal systems using a computationally efficient reduced-physics solver: Including fluvial, pluvial, tidal, wind- and wave-driven processes.* **Coastal Engineering**, 163, 103796. [https://doi.org/10.1016/j.coastaleng.2020.103796](https://doi.org/10.1016/j.coastaleng.2020.103796) — *(Governing SFINCS 2D shallow-water formulation, subgrid routing, and compound coastal–fluvial–pluvial forcing).*
* **Sadana, T., Aerts, J. C. J. H., Eilander, D., Merz, B., de Moel, H., Busker, T., Bril, V. C., & de Bruijn, J. (2026).** *Validation of the open-source hydrodynamic model SFINCS on historical river floods at the global scale.* **Hydrology and Earth System Sciences**, 30(17), 5491–5519. [https://doi.org/10.5194/hess-30-5491-2026](https://doi.org/10.5194/hess-30-5491-2026) — *(Global validation of SFINCS for fluvial flood hazard modeling).*
* **Eilander, D., Boisgontier, H., Bouaziz, L. J. E., et al. (2023a).** *HydroMT: Automated and reproducible model building and analysis.* **Journal of Open Source Software**, 8(83), 4897. [https://doi.org/10.21105/joss.04897](https://doi.org/10.21105/joss.04897); and **Eilander, D., Couasnon, A., Leijnse, T., et al. (2023b).** *A globally applicable framework for compound flood hazard modeling.* **Natural Hazards and Earth System Sciences**, 23(2), 823–846. [https://doi.org/10.5194/nhess-23-823-2023](https://doi.org/10.5194/nhess-23-823-2023) — *(HydroMT-SFINCS automated regional model construction).*
* **Volp, N. D., van Prooijen, B. C., & Stelling, G. S. (2013).** *A finite volume approach for shallow water flow accounting for high-resolution bathymetry and roughness data.* **Water Resources Research**, 49(7), 4126–4135. [https://doi.org/10.1002/wrcr.20315](https://doi.org/10.1002/wrcr.20315) — *(Mathematical basis of 2D subgrid elevation–volume and roughness tables).*
* **Neal, J., Schumann, G., & Bates, P. (2012).** *A subgrid channel model for simulating river hydraulics and floodplain inundation over large and data sparse areas.* **Water Resources Research**, 48(11), W11506. [https://doi.org/10.1029/2012WR012514](https://doi.org/10.1029/2012WR012514) — *(Subgrid channel conveyance and coarse-to-fine water surface downscaling).*
* **Hawker, L., Uhe, P., Paulo, L., Sosa, J., Savage, J., Sampson, C., & Neal, J. (2022).** *A 30m global map of elevation with forests and buildings removed.* **Environmental Research Letters**, 17(2), 024016. [https://doi.org/10.1088/1748-9326/ac4d4f](https://doi.org/10.1088/1748-9326/ac4d4f) — *(Bare-earth FABDEM 30 m elevation source dataset and `0.09 ha` native sub-DEM pixel floor).*

### 2. Surface Roughness, Soil Infiltration & Post-Processing Thresholds
* **Chow, V. T. (1959).** *Open-Channel Hydraulics.* McGraw-Hill, New York; and **Arcement, G. J., & Schneider, V. R. (1989).** *Guide for Selecting Manning's Roughness Coefficients for Natural Channels and Flood Plains.* **USGS Water-Supply Paper 2339**. [https://doi.org/10.3133/wsp2339](https://doi.org/10.3133/wsp2339) — *(Channel and land-cover Manning's $n$ parameterization).*
* **USDA Natural Resources Conservation Service (2004).** *National Engineering Handbook (NEH), Part 630: Hydrology, Chapter 10: Estimation of Direct Runoff from Storm Rainfall.* USDA-NRCS, Washington, D.C. — *(Curve Number retention $S_{\max}$, Hydrologic Soil Groups A–D, and AMC-I/II/III conversions implemented in SFINCS `CNB`).*
* **Balai Besar Penelitian dan Pengembangan Sumberdaya Lahan Pertanian (BBSDLP), Kementerian Pertanian.** *Peta Tekstur Tanah Skala 1:50.000.* Kementerian Pertanian Republik Indonesia — *(Authoritative Indonesian soil texture layer for HSG mapping).*
* **Wing, O. E. J., Bates, P. D., Smith, A. M., Sampson, C. C., Johnson, K. A., Fargione, J., & Morefield, P. (2018).** *Estimates of present and future flood risk in the conterminous United States.* **Environmental Research Letters**, 13(3), 034023. [https://doi.org/10.1088/1748-9326/aaac65](https://doi.org/10.1088/1748-9326/aaac65) — *(Standard `0.15 m` [15 cm] minimum significant flood hazard depth cutoff).*
* **Van Zuidam, R. A. (1985).** *Aerial Photo-Interpretation in Terrain Analysis and Geomorphologic Mapping.* Smits Publishers, The Hague — *(Geomorphological slope thresholds `5°`, `8°`, and `15°` used to filter non-river hillslope and cliff-wall artifacts).*
* *(Optional Historical Event Forcing)* **Huffman, G. J., et al. (2023).** *GPM IMERG L3 Half-Hourly 0.1° V07.* NASA GES DISC. [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07); and **Funk, C., et al. (2015).** *The climate hazards infrared precipitation with stations (CHIRPS).* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66) — *(Satellite precipitation and multiplicative gauge–satellite ratio blending for historical cyclone hindcasts).*

### 3. Indonesian Statutory & Cartographic Standards
* **Peraturan Kepala BNPB No. 02 Tahun 2012** — *Pedoman Umum Pengkajian Risiko Bencana* (3-tier depth hazard thresholds & mandatory mapping scales: 1:50,000 *Kabupaten/Kota* and 1:250,000 Provincial).
* **SNI 2415:2016** — *Tata Cara Perhitungan Debit Banjir Rencana* (BSN; design flood hydrology, SCS-CN, and areal reduction principles).
* **Permen PUPR No. 12/PRT/M/2014** — *Penyelenggaraan Sistem Drainase Perkotaan* (inundation depth assessment threshold).
* **SNI 6502.3:2010** (`1:50,000` -> `1.00 ha` MMU) & **SNI 6502.4:2010** (`1:250,000` -> `1.56 ha` digital raster MMU) — *Spesifikasi Penyajian Peta Rupabumi* (BSN).
* **Peraturan BIG No. 18 Tahun 2021** — *Tata Cara Penyelenggaraan Informasi Geospasial* (thematic map accuracy & generalization) & **BIG RBI 1:25,000** (rivers, lakes, land cover).
* **Pushidrosal TNI AL & BIG SRGI** — *Daftar Pasang Surut Kepulauan Indonesia* (regional coastal MHHW tailwater reference).
