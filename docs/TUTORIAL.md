# TUTORIAL — Running Portable HydroMT-SFINCS Flood Hazard Modeling (v2.3)

This tutorial guides team members step-by-step through executing the **National Portable HydroMT-SFINCS 2D Flood Hazard Modeling Pipeline (v2.3)** — both for **Sumatera Barat** and when **starting a new Indonesian province / *Kabupaten/Kota* project** on another PC:

* **Per-DAS / *Kabupaten/Kota* Mapping (`1:25,000`, `10 m` output, `1.00 ha` MMU):** [`01_sfincs_flood_hazard_run.ipynb`](../notebook/master/01_sfincs_flood_hazard_run.ipynb) → stitched seamlessly per *Kabupaten/Kota* via [`03_KabupatenKota_seamless_flood_hazard.ipynb`](../notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb).
* **Unified Provincial Mapping (`1:250,000`, `30 m` output, `1.56 ha` MMU):** [`02_sfincs_flood_hazard_sumbar_all.ipynb`](../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).

---

## Workflow Overview

```mermaid
graph TD
    A["00_data_preparation.ipynb<br/>(Once per province; Auto-UTM)"] -->|"DEM, RBI, CNB & Soil"| B["data/ & data_catalog_sfincs.yml"]
    B --> C1["01_sfincs_flood_hazard_run.ipynb<br/>(Per-DAS 1:25k, 10 m)"]
    B --> C2["02_sfincs_flood_hazard_sumbar_all.ipynb<br/>(Provincial 1:250k, 30 m)"]
    C1 & C2 -->|"Step 1: Masked Mesh + Safe Burn + Lake Cores + Outflows"| D["models_sfincs_standalone/{DAS}"]
    D -->|"Step 2: 24h Rain + 72h Std Recession + CNB + MHHW"| E["models_sfincs_standalone/{DAS}_rpYY"]
    E -->|"Step 3: Native SFINCS v2.4.0 Solver"| F["sfincs_map.nc"]
    F -->|"Step 4: Unburned-Ground Downscaling + 15cm Floor + MMU + Hazard Classes"| G["outputs/{DAS}/rpYY/"]
    G -->|"Automated QA + Tuning Audit + QField"| H["qa_report.json & tuning_parameters.json"]
    G -->|"Stage 3: Seamless Kabupaten Mosaic"| I["03_KabupatenKota_seamless_flood_hazard.ipynb<br/>→ outputs/Kabupaten_Kota/"]
```

---

## Step 1 — Prepare Province Datasets (New Province vs. Sumatera Barat)

Place raw inputs for your province inside `data_raw/` and watershed cluster polygons in `data/das_clusters/`:

| Path | Format | Description |
| :--- | :--- | :--- |
| `data_raw/fabdem/*.tif` | Raster (30 m, WGS 84 or UTM) | Bare-earth FABDEM, DEMNAS, or LiDAR (auto-discovered; hillshades ignored; chipped & resampled to `10 m` on-the-fly via `WarpedVRT`) |
| `data/das_clusters/*_das_cluster.gpkg` | Vector (Polygon) | Watershed cluster boundaries with an ID column (`ID_Cluster` / `das_id`); auto-discovered when a single `.gpkg` is present |
| `data_raw/rbi/` | Vector (Shapefile / GPKG) | BIG RBI 1:25,000 land cover, river centerlines, river width polygons, and permanent lakes |
| `data_raw/soil/` | Vector (Shapefile / GPKG) | Kementan 1:50,000 soil texture polygons (mapped to USDA-NRCS HSG A–D) |
| `data_raw/admin_boundary/` | Vector (Shapefile / GPKG) | Official *Kabupaten/Kota*, *Kecamatan*, and *Desa* boundaries for mosaicking and overlays |
| `data/rainfall/rainfall_rp*_hourly.nc` | NetCDF (`.nc`) | Hourly design storm grids (`rp2`, `rp5`, `rp10`, `rp25`, `rp50`, `rp100`); coastal CHIRPS border NaNs are repaired automatically |

> **Starting a new province?** Run [`notebook/master/00_data_preparation.ipynb`](../notebook/master/00_data_preparation.ipynb) **once** first. Auto-UTM detects the province's UTM zone (`EPSG:32646`–`32754`) and builds `landcover_rbi.tif`, `cn_amc2_100m.tif`, `cn_amc3_100m.tif`, `soil_infiltration_100m.tif`, `rivers.gpkg`, `rivers_ar.gpkg`, and `lake.gpkg` inside `data/`. *(For Sumatera Barat, these files are already built.)*

---

## Step 2 — Activate the Unified Python Environment (`.venv`)

If not yet installed, run the one-command Windows installer (see [`WINDOWS_INSTALLATION_GUIDE.md`](WINDOWS_INSTALLATION_GUIDE.md)):

```powershell
powershell -ExecutionPolicy Bypass -File .\env\setup_env.ps1
```

Verify the `.venv` environment and run the automated test suite:

```powershell
.\.venv\Scripts\python.exe -c "import hydromt, hydromt_sfincs, geopandas, rioxarray; print(f'Ready: hydromt={hydromt.__version__}, sfincs={hydromt_sfincs.__version__}')"
.\.venv\Scripts\python.exe -m pytest -q
```

---

## Step 3 — Configure Pure-Numeric Fine-Tuning & Run a Prototype DAS

1. **Copy the override template for your province:**
   Copy [`configs/das_overrides_template.yml`](../configs/das_overrides_template.yml) to `configs/das_overrides_<province>.yml` *(for Sumatera Barat, use the finalized [`configs/das_overrides_sumbar.yml`](../configs/das_overrides_sumbar.yml))*.
2. **Open [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../notebook/master/01_sfincs_flood_hazard_run.ipynb)** in VS Code and select the **`HydroMT-SFINCS`** (`.venv`) kernel.
3. **Edit ONLY Cell 02 (Control Panel)** — every calibration knob is a direct physical number with units (zero `True/False` switches):
   * `SELECTED_CLUSTERS = ["DAS_101"]` and `SELECTED_RPS = ["rp100"]` (start with `rp100` to validate before running all 6 return periods).
   * `DAS_CLUSTERS_GPKG = "auto"` and `SOURCE_DEM = None` (auto-discovers your province files).
   * `BASIN_ARCHETYPE` (optional starting preset from [`configs/indonesia_basin_archetypes.yml`](../configs/indonesia_basin_archetypes.yml): `steep_coastal_volcanic`, `large_intermontane_gorge`, `flat_alluvial_peat_delta`, `dense_urban_coastal_polder`, `small_island_or_semi_arid`).
   * `DAS_OVERRIDES_YML = "configs/das_overrides_<province>.yml"` (per-DAS overrides tracked cleanly in YAML).
   * **Direct numeric knobs:** `GRID_RES_M` (`80` fast default or `40` gorges/cities), `RIVER_DEPTH_TRUNK_M` (`0.80–3.00 m`), `RIVER_WIDTH_TRUNK_M` (`22.0–45.0 m`), `RIVER_MANNING_N` (`0.030–0.045`), `GORGE_BREACH_MAX_M` (`0.0–10.0 m`), `COASTAL_MHHW_M` (`0.00–2.50 m`), `RAINFALL_ARF` (`0.75–1.00`), `CN_AMC_LEVEL` (`None` auto or `1.0–3.0`), `KS_RECOVERY_MMHR` (`0.0–1.5 mm/hr`), `MAX_WSE_JUMP_M` (`0.50–1.00 m`).
   * **Locked national standards (do not modify):** `RECESSION_HOURS = 72` (`24 h` storm + `72 h` drainage = `96 h` total), `INFILTRATION_MODE = 'cnb'`, `MIN_FLOOD_DEPTH_M = 0.15`, `FREEBOARD_M = 0.0`, `ISLAND_MMU_HA = 1.00`, `HOLE_MMU_HA = 1.00`, `MIN_HOLE_HA = 0.09`, safe zero-extrapolation river burning (always ON), and unburned-ground `10 m` downscaling (always ON).
4. **Run all cells sequentially:**
   * **Cell 04:** Resolves and prints the exact numeric tuning summary for each DAS.
   * **Cell 06 (Build):** Extracts `10 m` DEM chip via `WarpedVRT`, applies safe zero-extrapolation river burning + gorge breaching, masks active watershed & caldera lake cores (`>= 5 km²`), sets DEM-directed `msk=3` outflows, and runs roughness/boundary QA.
   * **Cell 08 (Forcing):** Writes streamed `precip_2d.nc` (`24 h` rain + **`72 h` standardized recession** + automatic coastal CHIRPS gap fill), applies single-counted USDA-NRCS `CNB` (`smax/seff/ks`), and sets local Pushidrosal MHHW tailwater.
   * **Cell 10 (Solve):** Runs native `bin/sfincs.exe`.
   * **Cell 12 (Post-Process & QA):** Downscales `zsmax` onto pristine **unburned** `10 m` ground elevations (`dem_chip.tif`), enforces `hmin = 0.15 m`, slope protection (`5°/8°/15°`), `1.00 ha` MMU, classifies **Flood Hazard Classes** + continuous FHI + QGIS `.qml`, and writes `qa_report.json`, `tuning_parameters.json`, and `survey_validation.json`.

### Post-Validation Fine-Tuning Quick Reference

| Observation in `qa_report.json` / QField Survey | Numeric Lever to Adjust in `das_overrides_<province>.yml` |
| :--- | :--- |
| Trapped `>5–15 m` water inside steep mountain canyons | Increase **`gorge_breach_max_m`** (`4.0–10.0 m`), **`river_depth_trunk_m`** (`1.50–2.20 m`), lower **`river_manning_n`** (`0.035`), use **`grid_res_m: 40`** |
| Narrow urban canal / gorge constriction at `80 m` | Set **`grid_res_m: 40`** and **`max_wse_jump_m: 0.50–0.75`** |
| Coastal plain under-predicted during spring high tide | Raise **`coastal_mhhw_m`** to local Pushidrosal MHHW (`0.60–2.50 m`; use `0.00` for pure inland basins) |
| Broad volume over-prediction on `>500 km²` basin (point IDF) | Lower **`rainfall_arf`** (`0.85–0.92`) or lower **`cn_amc_level`** (`2.5` or `2.0`) |
| Over-prediction on karst islands or multi-day storms | Lower **`cn_amc_level: 2.0`** and set **`ks_recovery_mmhr: 0.5–1.5`** |

---

## Step 4 — Mass Production & Seamless *Kabupaten/Kota* Assembly

### A. Per-DAS Mass Production (All 6 Return Periods)
* **For Sumatera Barat:** Open the pre-configured per-DAS notebooks in `notebook/sumbar2026/` (`01_DAS_101_Agam.ipynb` through `01_DAS_114_Pesisir_Selatan.ipynb`). Each already locks the final validated numeric parameters, `RECESSION_HOURS = 72`, and `SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]`.
* **For a new province:** Clone `notebook/master/01_sfincs_flood_hazard_run.ipynb` per DAS cluster (or batch `SELECTED_CLUSTERS`), set `SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]`, and click **Run All**.

### B. Stage 3 — Seamless Per-*Kabupaten/Kota* Deliverables (`1:25,000`, `10 m`)
1. Open [`notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb`](../notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb).
2. Select `RUN_MODE` (`"single"`, `"batch"`, or `"all"`) and target return periods.
3. The script (`scripts/mosaic_kabkot_seamless.py`) smoothly reconciles inter-DAS seams, clips cleanly to each *Kabupaten/Kota* administrative boundary, and writes final deliverables to `outputs/Kabupaten_Kota/<KabKot>/<rp>/`.

### C. Optional — Unified Provincial Run (`1:250,000`, `30 m`) & Historical Event Hindcast
* **Provincial (`1:250,000`, `30 m`, `1.56 ha` MMU):** Run [`notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb`](../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb) (`240 m` flux for 8–16 GB RAM, or `120 m` for 16–32 GB RAM, standardized `72 h` recession).
* **Historical Event Hindcast (e.g., Cyclone Senyar):** Prepare hourly fused rainfall via [`00_senyar_rainfall_data_preparation.ipynb`](../notebook/master/00_senyar_rainfall_data_preparation.ipynb), then run [`01_sfincs_flood_hazard_SiklonSenyar.ipynb`](../notebook/master/01_sfincs_flood_hazard_SiklonSenyar.ipynb).
* **Field Survey QC:** Clean raw QField High-Water Mark exports via [`00b_qfield_survey_qc.ipynb`](../notebook/master/00b_qfield_survey_qc.ipynb).

---

## Step 5 — Output Inspection & Disk Cleanup

Each DAS run outputs a self-contained, audit-ready folder under `outputs/{das_id}/{rp}/`:

```text
outputs/DAS_104/rp100/
├── DAS104_RP100_Flood_Depth.tif            # Refined 10 m physical flood depth (m, unburned ground)
├── DAS104_RP100_Flood_Depth_raw.tif        # Raw downscaled depth before MMU/slope filtering
├── DAS104_RP100_FloodHazard_Index.tif      # Continuous Flood Hazard Index (0.0 to 1.0) + .qml
├── DAS104_RP100_FloodHazard_Classes.tif    # Flood Hazard Classes (1: Rendah, 2: Sedang, 3: Tinggi) + .qml
├── qa_report.json                          # Automated roughness, mask, peak-timing & subgrid volume QA
├── tuning_parameters.json                  # Exact numeric parameters used for reproducibility
└── survey_validation.json                  # QField validation metrics (when survey layer is present)
```

Open any GeoTIFF in **QGIS** — companion `.qml` files automatically style **Rendah** (`#34A853`, `0.15–0.76 m`), **Sedang** (`#FBBC05`, `0.76–1.50 m`), and **Tinggi** (`#EA4335`, `> 1.50 m`). After mass production, reclaim temporary chip/cache disk space safely with:

```powershell
.\.venv\Scripts\python.exe scripts/clean_storage.py --include-temp-chips --include-user-temp
```
