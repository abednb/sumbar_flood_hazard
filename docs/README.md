# Sumatera Barat Flood Hazard Pipeline — Documentation Index

> **Language / Bahasa:** English | [**Baca Dokumentasi dalam Bahasa Indonesia (`docs/id/`)**](id/README.md)

Welcome to the technical documentation hub for the **Sumatera Barat 2D Hydrodynamic Flood Hazard Modeling Pipeline** powered by **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 Galibier Release) and **HydroMT-SFINCS `1.2.2`** (`.venv` via `uv`).

This directory contains technical guides, data specifications, and engineering references for **17 clustered watershed basins** (`DAS_101` to `DAS_114`, with Mentawai disaggregated into `DAS_108_A`–`D`) across Sumatera Barat for 6 return periods (`RP2`, `RP5`, `RP10`, `RP25`, `RP50`, and `RP100`).

---

## 📚 Document Index & Navigation

| Document | Primary Audience | Purpose & Contents |
| :--- | :--- | :--- |
| [**`WINDOWS_INSTALLATION_GUIDE.md`**](WINDOWS_INSTALLATION_GUIDE.md) | Beginners, Local Team Members, GIS Analysts | **6-step setup guide** to provision the unified `.venv` (`uv sync --extra dev`), register the `HydroMT-SFINCS` Jupyter kernel, unblock Windows 11 binaries, and run simulations without Conda. |
| [**`TUTORIAL.md`**](TUTORIAL.md) | Geospatial Modelers, Hydrologists | **Step-by-step modeling tutorial** covering prepared datasets, per-DAS *Kabupaten* (`1:50,000`, `10 m`) prototyping and batch execution, unified provincial (`1:250,000`, `30 m`) modeling, fast canary checks, QA gates, and storage cleanup. |
| [**`PIPELINE.md`**](PIPELINE.md) | Scientists, Hydraulic Engineers, Reviewers | **Mathematical formulation and hydrodynamic reference**: Shallow water equations, active masking, DEM sanitization & caldera lake drainage, subgrid hypsometry, `CNB` soil infiltration, cliff-guarded downscaling, separated `1:50,000` / `1:250,000` MMU profiles, and Perka BNPB No. 02/2012 classification. |
| [**`BWS_DATA_SPECIFICATIONS.md`**](BWS_DATA_SPECIFICATIONS.md) | BWS Sumatera V, PUPR, Field Surveyors | **Standardized BWS data specifications & requirements** defining geometry and attribute schemas for integrating flood levees (`tanggul_sungai.gpkg`), AWLR gauges (`pos_awlr.gpkg`), and inflow hydrographs. |
| [**`REMEDIATION_REPORT.md`**](REMEDIATION_REPORT.md) | Technical Auditors, Senior Modelers | **Archival Engineering Audit Log** documenting historical physics, numerical, and geospatial fixes with unit test evidence. |

---

## 🎯 Modeling Summary: National Indonesian v2.2 Unified Standard

* **Hydrodynamic Solver & Unified Engine (`scripts/flood_core.py`)**: Native Windows 64-bit SFINCS v2.4.0 Galibier Release (`bin/sfincs.exe`) with safe numerical tuning (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`), **Auto-UTM** support across all Indonesian zones (`EPSG:32646–32754`), and a single shared physics/post-processing core guaranteeing algorithmic parity between per-DAS (`10 m`) and unified provincial (`30 m`) runs.
* **Dual-Scale Spatial Discretization & Drainage Safeguards**: Strictly masked active watershed domain (`mask: das_region`, `msk=0` outside DAS) supporting **Kabupaten / Per-DAS (`1:50,000`)** at **80 m / 10 m** (`configs/sfincs_standalone_build_80m_fast.yml`) or **40 m / 10 m** (`configs/sfincs_standalone_build.yml`), and **Unified Provincial (`1:250,000`, `45,216.5 km²`)** at **240 m / 30 m** (`configs/sfincs_standalone_build_sumbar_provincial.yml`) or **120 m / 30 m** (`configs/sfincs_standalone_build_sumbar_120m.yml`), chipped on-the-fly via `WarpedVRT` from sanitized 30 m FABDEM with DEM-directed transboundary river outflows (`msk=3`) and caldera lake drainage (`>= 5 km²` lakes: eroded `msk=0` core + `msk=3` shoreline ring).
* **Rainfall & Coastal Forcing**: 24-hour design storms (`RP2–RP100`) and multi-day historical event reconstructions (e.g., Cyclone Senyar Nov 2025 `senyar2025`, fused from NASA GPM IMERG V07 + BMKG gauges via `notebook/master/00_sanyar_rainfall_data_preparation.ipynb`, exercised per-DAS in `01_sfincs_flood_hazard_SiklonSenyar.ipynb` or province-wide in `02_sfincs_flood_hazard_sumbar_SiklonSenyar.ipynb`; **Huffman et al., 2023; Barnes, 1964; Vila et al., 2009; Funk et al., 2015**) padded with dynamic zero-intensity recession hours (`24/36/48 h` per-DAS; **`60 h` for provincial domains `>= 15,000 km²`**) plus **Coastal MHHW (`+0.80 m`)** tidal backwater via native `sfincs.bnd`/`sfincs.bzs`.
* **Infiltration (`CNB`)**: Modern USDA-NRCS Curve Number with Recovery (`smaxfile`/`sefffile`/`ksfile` in meters) from **Kementan Soil HSG × Canonical BIG RBI Land Cover** (single-counted `AMC-II` for `RP2–RP10` and `AMC-III` via `cn2_to_cn3` for `RP25–RP100` with `initial_sat_frac=0.0`; **USDA-NRCS NEH Part 630** & **SNI 2415:2016**), with pre-calibrated constant `qinf` retained as fallback.
* **Channel Conveyance (Pre-Field Baseline)**: River centerlines enhanced with BIG RBI river polygons (`data/rivers_ar.gpkg`; fallback $w = 8/15/22\text{ m}, d = 0.35/0.55/0.80\text{ m}$ pending BWS cross-section surveys, Manning $n = 0.045$).
* **Unified Hydrostatic Post-Processing (15 cm Floor), Cliff-Guarded Downscaling & Separated Official MMUs**: Memory-safe tiled engine (`TILE_SIZE=2048`, `< 1.5 GB` RAM) applying **one-sided cliff-guarded bilinear downscaling** (`max_wse_jump_m=1.0 m` + downhill active envelope), strict **`hmin = 0.15 m` (15 cm)** hazard cutoff (Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021), pure edge-NaN recovery (`freeboard_m=0.0`, `max_ext_dist_m=80.0 m`), three-tier **Van Zuidam (1985)** slope protection (`5°/8°/15°` with BIG RBI river shield), road/bund bridging (`bridge_radius=3` / `30 m`), and official scale-specific MMUs (**`1.00 ha`** at **1:50,000** per **SNI 6502.3:2010** vs. **`1.56 ha`** digital raster MMU at **1:250,000** per **SNI 6502.4:2010**, both with `0.09 ha` sub-DEM pinhole floor per **Hawker et al., 2022**, **Peraturan BIG No. 18/2021**, and **Perka BNPB No. 02/2012**), plus exact **subgrid hypsometric volume QA** and continuous Fuzzy Large FHI surrogate.

---

For quick setup instructions, proceed directly to [**`WINDOWS_INSTALLATION_GUIDE.md`**](WINDOWS_INSTALLATION_GUIDE.md).
