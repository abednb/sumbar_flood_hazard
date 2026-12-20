# Flood Hazard Mapping Pipeline (HydroMT-SFINCS v2.3) — Documentation Index

> **Language / Bahasa:** English | [**Baca Dokumentasi dalam Bahasa Indonesia (`docs/id/`)**](id/README.md)

Welcome to the technical documentation hub for the **Indonesia Portable 2D Hydrodynamic Flood Hazard Modeling Pipeline** powered by **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) and **HydroMT-SFINCS `1.2.2`** (`.venv` via `uv`).

Developed and validated on **17 watershed clusters in Sumatera Barat** (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) across 6 return periods (`RP2`–`RP100`), this pipeline is designed for seamless handover to regional teams producing **per-*Kabupaten/Kota* (`1:25,000`, `10 m`)** and **Provincial (`1:250,000`, `30 m`)** flood hazard maps anywhere in Indonesia (`EPSG:32646`–`32754`).

---

## Document Index & Navigation

| Document | Primary Audience | Purpose & Contents |
| :--- | :--- | :--- |
| [**`WINDOWS_INSTALLATION_GUIDE.md`**](WINDOWS_INSTALLATION_GUIDE.md) | New Team Members, GIS Analysts | **6-step Windows setup guide** to install `.venv` (`uv sync --extra dev`), register the `HydroMT-SFINCS` kernel, unblock Windows 11 solver binaries, and verify `pytest`. |
| [**`TUTORIAL.md`**](TUTORIAL.md) | Geospatial Modelers, Hydrologists | **Step-by-step operational & new-province handover tutorial**: preparing new province data (`00_data_preparation.ipynb`), numeric fine-tuning (`01_sfincs_flood_hazard_run.ipynb`), seamless *Kabupaten/Kota* mosaicking (`03_KabupatenKota_seamless_flood_hazard.ipynb`), provincial runs (`02_*`), QA gates, and storage cleanup. |
| [**`PIPELINE.md`**](PIPELINE.md) | Scientists, Hydraulic Engineers, Reviewers | **Technical & mathematical reference (v2.3)**: 2D shallow-water equations, safe zero-extrapolation river burning & gorge breaching, unburned-ground 10 m downscaling, standardized `72 h` recession, `CNB` soil infiltration, official MMU profiles, Flood Hazard Classification, and curated scientific bibliography. |
| [**`BWS_DATA_SPECIFICATIONS.md`**](BWS_DATA_SPECIFICATIONS.md) | BWS, PUPR, Field Surveyors | **Standardized BWS data schemas** for integrating flood levees (`tanggul_sungai.gpkg`), AWLR gauges (`pos_awlr.gpkg`), and upstream inflow hydrographs (`debit_inflow.csv`). |

---

## Modeling Summary: National Indonesian v2.3 Standard

* **Portable Auto-UTM & Unified Engine (`scripts/flood_core.py`)**: Native Windows 64-bit SFINCS v2.4.0 (`bin/sfincs.exe`) with automatic WGS 84 UTM zone detection across Indonesia (`EPSG:32646`–`32754`) and one shared physics/post-processing core across per-DAS (`10 m`) and provincial (`30 m`) products.
* **Safe Zero-Extrapolation River Burning & Unburned-Ground Downscaling**: Replaces `hydromt_sfincs 1.2.2`'s steep-slope extrapolation bug with tiled, bounded channel burning + optional monotonic gorge breaching (`GORGE_BREACH_MAX_M`), while strictly subtracting pristine unburned ground elevations (`dem_chip.tif`) during `10 m` depth mapping.
* **100% Pure-Numeric Fine-Tuning (`scripts/tuning_config.py`)**: Zero `True/False` user toggles. Colleagues tune only direct physical numbers with units (`GRID_RES_M`, `RIVER_DEPTH_TRUNK_M`, `RIVER_WIDTH_TRUNK_M`, `RIVER_MANNING_N`, `GORGE_BREACH_MAX_M`, `COASTAL_MHHW_M`, `RAINFALL_ARF`, `CN_AMC_LEVEL`, `KS_RECOVERY_MMHR`, `MAX_WSE_JUMP_M`) via `configs/indonesia_basin_archetypes.yml` and `configs/das_overrides_<province>.yml`.
* **Standardized `72 h` Recession, `CNB` Infiltration & Coastal MHHW**: Every design storm (`24 h`) or historical event (`00_senyar_rainfall_data_preparation.ipynb` → `01_sfincs_flood_hazard_SiklonSenyar.ipynb`) uses a locked **`72-hour` post-storm recession** (`96 h` total for 24 h storms), automatic coastal CHIRPS land-mask repair, single-counted USDA-NRCS `CNB` infiltration (`USDA-NRCS NEH Part 630`; `SNI 2415:2016`), and local Pushidrosal MHHW coastal backwater.
* **Strict Hydrostatic Post-Processing & Official Indonesian MMU**: One-sided cliff-guarded bilinear downscaling, strict `0.15 m` (`15 cm`) minimum hazard depth (`Wing et al., 2018`; `Permen PUPR No. 12/PRT/M/2014`), `freeboard_m = 0.0 m`, three-tier slope protection (`5°/8°/15°`, `Van Zuidam, 1985`, protecting BIG RBI rivers), official scale-specific MMUs (`1.00 ha` for `1:25,000` *Kabupaten* output under `SNI 6502.3:2010` vs. `1.56 ha` for `1:250,000` Provincial output under `SNI 6502.4:2010`, both with `0.09 ha` native FABDEM pinhole floor per `Hawker et al., 2022` & `Peraturan BIG No. 18/2021`), Flood Hazard Classification, and seamless per-*Kabupaten/Kota* mosaicking (`scripts/mosaic_kabkot_seamless.py`).

---

For new PC setup, proceed directly to [**`WINDOWS_INSTALLATION_GUIDE.md`**](WINDOWS_INSTALLATION_GUIDE.md).
