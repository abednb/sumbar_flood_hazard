# Siklon Senyar (November 2025) Rainfall Compilation & Preparation Workspace

This workspace compiles, audits, bias-corrects, and formats **NASA GPM IMERG V07** hourly gridded rainfall fused with **BMKG rain-gauge extreme records** for the **Cyclone Senyar (Siklon Senyar, November 2025)** flood event across Provinsi Sumatera Barat, matching the exact input contract of the repository's HydroMT-SFINCS 2D direct rainfall-on-grid pipeline.

---

## Reproducible Pipeline Scripts (Run from Project Root via `.venv`)

```powershell
# Step 1: Parse & audit raw BMKG Excel into clean CSV, GeoPackages, and coverage QC plot
.\.venv\Scripts\python.exe data\rainfall_Senyar\01_prepare_bmkg_gauges.py

# Step 2: Stream 8 UTC days (22–29 Nov 2025) of NASA GPM IMERG V07 hourly grids via GEE
.\.venv\Scripts\python.exe data\rainfall_Senyar\02_fetch_gpm_imerg.py

# Step 3: Empirically verify BMKG UTC/WIB observation window & raw GPM bias audit
.\.venv\Scripts\python.exe data\rainfall_Senyar\03_audit_gpm_vs_bmkg.py

# Step 4: Run log-space Gaussian-decayed gauge–satellite fusion & export SFINCS NetCDF
.\.venv\Scripts\python.exe data\rainfall_Senyar\04_fuse_and_build_sfincs_nc.py
```

---

## Folder Structure & Key Artifacts

```text
data/rainfall_Senyar/
├── README.md
├── 01_prepare_bmkg_gauges.py          # Excel parsing (no openpyxl needed), DAS join, QA audit
├── 02_fetch_gpm_imerg.py              # GEE computePixels streaming (or --from-local-tif fallback)
├── 03_audit_gpm_vs_bmkg.py            # 4-window UTC/WIB alignment test & raw GPM bias audit
├── 04_fuse_and_build_sfincs_nc.py     # Censored-aware gauge–satellite fusion, LOOCV, NetCDF export
├── gee_code_editor_export_gpm.js      # Browser Code Editor fallback if CLI OAuth is blocked
├── gauges/                            # Clean CSVs, EPSG:4326 & EPSG:32747 GeoPackages, bmkg_gauge_audit.json
├── raw_gpm/                           # 8 daily 24-band GeoTIFFs (2025-11-22..2025-11-29 UTC, 0.1 deg)
├── intermediate/                      # Raw Sumatera UTC NetCDF, alignment & LOOCV tables, per-DAS summary
├── output/
│   ├── rainfall_senyar2025_hourly.nc          # PRIMARY: Gauge-adjusted GPM + BMKG (0.05 deg, 168h UTC)
│   └── rainfall_senyar2025_gpm_raw_hourly.nc  # BASELINE: Unadjusted raw GPM IMERG V07 (0.05 deg, 168h UTC)
└── qc_plots/
    ├── 01_bmkg_station_coverage.png           # BMKG station spatial coverage & missing 26 Nov matrix
    ├── 02_gpm_vs_bmkg_audit.png               # UTC/WIB alignment test, scatter, spatial map & hyetograph
    ├── 03_senyar_fusion_validation.png        # Raw vs. fused maps, Peak Day 2 bias field & LOOCV scatter
    └── 04_senyar_vs_rp100_by_das.png          # Per-DAS Cyclone Senyar 7-day & peak-24h vs. RP100 24h
```

---

## Key Scientific Findings & Validation Summary

1. **Empirical UTC/WIB Observation Alignment (`03_audit_gpm_vs_bmkg.py`):**
   - BMKG's `Tanggal = D` in `SenyarSumatera_siklontop5_harian.xlsx` unambiguously matches **Window W1 (`-24h UTC`: `00:00 UTC D-1` to `00:00 UTC D` = `07:00 WIB D-1` to `07:00 WIB D`, date-of-reading convention)**:
     - Sumbar correlation jumps from `r = +0.18` (0h UTC) and `+0.37` (calendar WIB) to **`r = +0.58`** (`RMSE = 81.4 mm`, `G/GPM = 2.19×`).
     - This also explains why zero Sumbar gauges hit Top-10 on `2025-11-26` (it corresponds to the 25 Nov UTC lull day, Sumbar GPM mean = `12.6 mm`), while `2025-11-28` (`Lubuk Basung 218.5 mm`, `Malalo 212.0 mm`) aligns with the massive 27 Nov UTC storm peak.
2. **Why Raw GPM IMERG V07 Needed Gauge Fusion:**
   - GEE `NASA/GPM_L3/IMERG_V07` for Nov 2025 carries `status = "provisional"` (Late Run, unadjusted by GPCC monthly gauges) and systematically underestimates Bukit Barisan orographic cyclone rainfall by **`2.19×`** across Sumbar.
3. **Fusion Method & Leave-One-Out Cross-Validation (`04_fuse_and_build_sfincs_nc.py`):**
   - Log-space Gaussian-decayed multiplicative bias adjustment (`L = 35 km` in `EPSG:32747`, background prior `R_bg = 1.0`, `w_bg = 0.05`, bounds `[0.5, 4.0]`) preserves 100% of NASA GPM's real hourly timing while gracefully relaxing unmonitored regions (Mentawai, southern/eastern Sumbar) and the lull day to pure GPM IMERG V07.
   - **Validation across 32 Sumbar station-days:**
     - **Raw GPM IMERG V07:** `r = +0.579` | `RMSE = 81.4 mm` | `MAE = 73.7 mm` | `G/Pred = 2.19×`
     - **Fused Out-of-Sample (LOOCV):** `r = +0.462` | **`RMSE = 43.4 mm` (-47%)** | **`MAE = 32.7 mm` (-56%)** | **`G/Pred = 1.02×`**
     - **Fused In-Sample:** **`r = +0.674`** | **`RMSE = 32.5 mm`** | **`MAE = 23.8 mm`** | **`G/Pred = 1.03×`**

---

## How to Run Cyclone Senyar in the HydroMT-SFINCS Pipeline

The fused primary NetCDF has been installed at `data/rainfall/rainfall_senyar2025_hourly.nc` and registered as `rainfall_senyar2025` in `data_catalog_sfincs.yml`.

In **either** `notebook/master/01_sfincs_flood_hazard_run.ipynb` (per-DAS 10 m) or `notebook/sumbar2026/02_sfincs_flood_hazard_sumbar_RP100.ipynb` (unified provincial 30 m):
- Simply set:
  ```python
  SELECTED_RPS = ["senyar2025"]
  ```
- `prepare_sfincs_direct_rain_forcing()` automatically detects the real 7-day UTC storm timeline (`tref = tstart = "20251122 000000"`, `storm_hours = 168h` + dynamic recession `24–60h`), applies `CNB` infiltration (defaults to `AMC-III` for wet late-November soils; pass `amc_condition="amc2"` to test normal initial moisture), and writes clean event-named outputs (`DAS101_SENYAR2025_Flood_Depth.tif` / `SUMBAR_ALL_SENYAR2025_Flood_Depth.tif`).
- **Interpretation Guardrail:** A `senyar2025` run is a **historical event inundation reconstruction (*hindcast*)**, not a probabilistic return-period hazard map under Perka BNPB No. 02/2012, though its depth raster uses the same 3-class BNPB depth thresholds (`0.15–0.76 m`, `0.76–1.50 m`, `> 1.50 m`) for direct comparison and field validation.

---

## Verified Scientific References

1. **Huffman, G. J., Stocker, E. F., Bolvin, D. T., Nelkin, E. J., & Tan, J. (2023).** *GPM IMERG Late / Final Precipitation L3 Half Hourly 0.1 degree x 0.1 degree V07* [Data set]. NASA Goddard Earth Sciences Data and Information Services Center (GES DISC). Late Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07](https://doi.org/10.5067/GPM/IMERG/3B-HH-L/07); Final Run: [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07) — *(Half-hourly satellite precipitation background field accessed via Google Earth Engine `NASA/GPM_L3/IMERG_V07`).*
2. **Barnes, S. L. (1964).** *A technique for maximizing details in numerical weather map analysis.* **Journal of Applied Meteorology**, 3(4), 396–409. [https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2](https://doi.org/10.1175/1520-0450(1964)003<0396:ATFMDI>2.0.CO;2) — *(Foundational Gaussian distance-decay objective analysis underlying the `L = 35 km` spatial kernel blending).*
3. **Vila, D. A., de Goncalves, L. G. G., Toll, D. L., & Rozante, J. R. (2009).** *Statistical evaluation of combined daily gauge observations and rainfall satellite estimates over continental South America.* **Journal of Hydrometeorology**, 10(2), 533–543. [https://doi.org/10.1175/2008JHM1048.1](https://doi.org/10.1175/2008JHM1048.1) — *(Multiplicative ratio satellite–gauge bias correction framework).*
4. **Funk, C., Peterson, P., Landsfeld, M., Pedreros, D., Verdin, J., Shukla, S., Husak, G., Rowland, J., Harrison, L., Hoell, A., & Michaelsen, J. (2015).** *The climate hazards infrared precipitation with stations—a new environmental record for monitoring extremes.* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66) — *(Operational distance-decayed multiplicative station-to-background ratio blending for extreme precipitation monitoring).*

### Documented Methodological Limitations
- **Censored BMKG Input (`Top-10` Filter):** Non-extreme station-days are omitted from the raw Excel table (not zero); local ratios near monitored gauges on sparse days (23–24 Nov) may lean conservative.
- **Monitored vs. Unmonitored Basin Asymmetry (`R_bg = 1.0`):** Unmonitored DAS clusters (10/17, including Mentawai, Dharmasraya, and Pesisir Selatan) relax smoothly to unadjusted provisional GPM IMERG V07 Late Run and represent a conservative lower-bound rainfall estimate.
- **Isotropic Distance Decay over Complex Terrain:** A uniform `35 km` Euclidean radius cannot explicitly separate sharp Bukit Barisan windward/leeward rain shadows (e.g., Malalo vs. Ombilin weir); upgrading to Elevation-Aware Kriging with External Drift (KED) is recommended once unfiltered daily BMKG gauges and IMERG V07B Final Run become available.
- **Uniform Daily Scaling Factor Across 24 Hours:** Preserves GPM's hourly storm timing but cannot recover rain during hours where GPM reported strictly `0.0 mm/hr`.
