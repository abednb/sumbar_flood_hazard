# Spesifikasi Teknis Pipeline Pemodelan Bahaya Banjir 2D HydroMT-SFINCS (v2.3)

## Standar Nasional Portabel Pemodelan Hidrodinamika 2D Direct Rainfall-on-Grid

> **Versi Bahasa:** Bahasa Indonesia | [English Version](../PIPELINE.md)

Dokumen ini disusun mengacu pada dokumentasi resmi Deltares serta literatur ilmiah inti yang telah melalui penelaahan sejawat (*peer-reviewed*):
- Plugin HydroMT-SFINCS: https://deltares.github.io/hydromt_sfincs/latest/
- Dokumentasi Model SFINCS: https://sfincs.readthedocs.io/en/latest/
- HydroMT Core: https://deltares.github.io/hydromt/latest/
- Formulasi dan Validasi Global SFINCS: Leijnse et al. (2021); Eilander et al. (2023a, 2023b); Sadana et al. (2026)

---

## 1. Ringkasan Eksekutif dan Strategi Pemodelan

Repositori ini mengimplementasikan **Pipeline Pemodelan Bahaya Banjir Hidrodinamika 2D Nasional Portabel (v2.3)** berbasis **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 *Galibier Release*) melalui **HydroMT `0.10.1`** dan **`hydromt-sfincs 1.2.2`**. Divalidasi pada **17 klaster DAS** (`DAS_101`–`DAS_114`, Mentawai `DAS_108_A`–`D`) serta domain provinsi terpadu (`SUMBAR_ALL`) di Sumatera Barat, *pipeline* ini siap dipakai ulang di seluruh 38 provinsi Indonesia melalui Auto-UTM (`EPSG:32646`–`32754`), kalibrasi YAML murni numerik (`scripts/tuning_config.py`), dan satu *engine* inti terpadu (`scripts/flood_core.py`).

### Prinsip Inti Pemodelan (Standar Nasional Terpadu v2.3: Kabupaten 1:25.000 dan Provinsi 1:250.000)

1. **Deteksi Zona UTM Otomatis dan Portabilitas Nasional:**
   Sistem mendeteksi zona proyeksi WGS 84 UTM secara otomatis di seluruh Indonesia (`EPSG:32646`–`32654` Utara / `EPSG:32746`–`32754` Selatan melalui `scripts/geo_utils.py`), menemukan DEM dan poligon DAS secara otomatis, serta menstandardisasi penutup lahan RBI BIG menggunakan tabel kanonik 15 kelas (`lookup_tables/national_rbi_lookup.csv`).
2. **Direct Rainfall-on-Grid dengan Recession Terstandar 72 Jam & Perbaikan Tepi Pesisir CHIRPS:**
   SFINCS menerapkan *design storm hyetograph* 24 jam (`RP2`–`RP100`) maupun seri waktu hujan kejadian historis (mis. Siklon Senyar November 2025 `senyar2025` hasil fusi NASA GPM IMERG V07 dan BMKG; Huffman et al., 2023; Funk et al., 2015) secara langsung pada seluruh sel aktif, disertai **durasi *recession* nol hujan terstandar nasional `72 jam`** (total `96 jam` untuk hujan 24 jam) agar DAS kecil maupun DAS besar `>5.000 km²` surut tuntas (`late_peaking <= 1,0%`). Sel pesisir `NaN` pada produk satelit `0,05°` (CHIRPS) diperbaiki otomatis dari piksel darat terdekat (`<= 25%`), dilengkapi pengali hujan numerik `rainfall_arf` (`1.00` standar) dan penyetelan numerik stabil (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
3. **Active Watershed Masking, Sanitasi DEM, Drainase Danau Kaldera, dan Outflow Berarah DEM:**
   Sel aktif dibatasi ketat pada poligon DAS (`mask: das_region`, `msk=0` di luar DAS). *DEM chip* FABDEM (`v4_vrt_`) disanitasi terhadap *NoData* ekstrem (`<= -500 m`, `>= 1e6`) dengan pengisian lokal laut pesisir (`< 5,0 m -> 0,0 m`). Danau permanen besar (`>= 5,0 km²`) dipotong inti dalamnya (`msk=0`) dan diberi cincin *outflow* tepi (`msk=3`) di `data/lake.gpkg`. Batas laut (`msk=2`) menggunakan **MHHW lokal Pushidrosal (`coastal_mhhw_m`, `+0,80 m` di Sumbar; `0,00 m` untuk DAS pedalaman)**, dipadukan *outflow* sungai lintas batas berarah DEM (`msk=3`).
4. **Topografi Subgrid Dua Skala, Safe Zero-Extrapolation River Burning, dan Gorge Breaching:**
   - **Per DAS / Kabupaten (`1:25.000`, output `10 m`):** Mendukung **flux grid 80 m / subgrid 10 m** (`grid_res_m: 80`, *default* cepat) atau **40 m / 10 m** (`grid_res_m: 40`, ngarai curam dan perkotaan; Volp et al., 2013).
   - **Provinsi Terpadu (`1:250.000`, output `30 m`):** Menggunakan **240 m / 30 m** (RAM 8–16 GB) atau **120 m / 30 m** (RAM 16–32 GB).
   - *DEM chip* di-*resample* bilinear *on-the-fly* melalui GDAL `WarpedVRT` dari **FABDEM 30 m asli** (Hawker et al., 2022). Garis sungai RBI BIG yang diperkaya poligon lebar (`data/rivers_ar.gpkg`) dibakar menggunakan `burn_rivers_safe_into_dem()` — menghilangkan *bug* parit ekstrapolasi `-100 m` pada `hydromt_sfincs 1.2.2`, mendukung pemotongan bendungan semu ngarai terbatas (`gorge_breach_max_m`), serta geometri numerik langsung (`river_depth_trunk_m`, `river_width_trunk_m`, `river_manning_n`; Chow, 1959; Arcement & Schneider, 1989).
5. **Infiltrasi USDA-NRCS Curve Number Modern (`CNB`, Tanpa Double-Counting AMC):**
   Menggunakan skema *Curve Number with Recovery* SFINCS `v2.4.0+` (`smaxfile`, `sefffile`, `ksfile` dalam meter) dari **Tekstur Tanah Kementan (HSG A–D) × Penutup Lahan RBI BIG** (`scripts/generate_cn_raster.py`, kondisi tunggal `AMC-II` untuk `RP2–RP10` dan `AMC-III` untuk `RP25–RP100`, atau nilai numerik kontinu `cn_amc_level` pada rentang `[1.0, 3.0]` dengan `initial_sat_frac=0.0`; **USDA-NRCS NEH Part 630**; **SNI 2415:2016**).
6. **Downscaling Permukaan Asli, Ambang Minimum 15 cm, dan Profil MMU Resmi Indonesia:**
   Dijalankan identik pada `10 m` maupun `30 m` melalui mesin *tiled* hemat memori (`TILE_SIZE = 2048`, `< 1,5 GB` RAM di `scripts/flood_core.py`): melakukan *downscaling* `zsmax` pada elevasi tanah **asli tak terpotong** (`dem_chip.tif` via `WarpedVRT`) agar galian hidraulis tidak menambah kedalaman banjir semu, menerapkan *one-sided cliff-guarded bilinear interpolation* (`max_wse_jump_m`; Neal et al., 2012), menghapus piksel `< 0,15 m` (`15 cm`; Wing et al., 2018; Permen PUPR No. 12/PRT/M/2014), mempertahankan `freeboard_m = 0,0 m`, filter lereng **Van Zuidam (1985)** (`5°/8°/15°` dengan proteksi sungai RBI), profil MMU resmi Indonesia (`1,00 ha` untuk output Kabupaten `1:25.000` sesuai **SNI 6502.3:2010** vs. `1,56 ha` skala `1:250.000` sesuai **SNI 6502.4:2010**, batas *pinhole* sub-DEM `0,09 ha` sesuai **Hawker et al., 2022** dan **Peraturan BIG No. 18/2021**), QA volume *subgrid* (`qa_report.json`), rekam jejak parameter (`tuning_parameters.json`), serta penggabungan mulus per Kabupaten/Kota (`scripts/mosaic_kabkot_seamless.py`).

---

## 2. Formulasi Teoretis dan Persamaan Pengatur

SFINCS menyelesaikan persamaan air dangkal dua dimensi terintegrasi kedalaman yang disederhanakan (pendekatan inersia lokal dan gelombang difusif) yang dipadukan dengan integrasi elevasi-volume serta kekasaran *subgrid* (Leijnse et al., 2021; Volp et al., 2013).

### 2.1 Persamaan Kontinuitas (Kekekalan Massa)
$$\frac{\partial \eta}{\partial t} + \frac{\partial (h u)}{\partial x} + \frac{\partial (h v)}{\partial y} = P - q_{\text{inf}}$$

Keterangan:
* $\eta(x, y, t)$: Elevasi muka air di atas datum (m).
* $h(x, y, t) = \eta - z_b$: Kedalaman air lokal (m), dengan $z_b$ adalah elevasi dasar tanah.
* $u, v$: Kecepatan aliran rata-rata kedalaman pada arah $x$ dan $y$ (m/detik).
* $P(x, y, t)$: Intensitas hujan langsung dari *design storm hyetograph* 24 jam (m/detik).
* $q_{\text{inf}}(x, y)$: Laju infiltrasi tanah terdistribusi secara spasial (m/detik).

### 2.2 Keseimbangan Momentum (Gesekan Permukaan dan Gravitasi)
Pada formulasi air dangkal *subgrid* yang disederhanakan (dengan inersia lokal dikendalikan oleh parameter `alpha` dan gesekan dasar diatur oleh koefisien *Manning roughness* $n$ terdistribusi):
$$u = \frac{R^{2/3}}{n \sqrt{|\nabla \eta|}} \left(-\frac{\partial \eta}{\partial x}\right), \qquad v = \frac{R^{2/3}}{n \sqrt{|\nabla \eta|}} \left(-\frac{\partial \eta}{\partial y}\right)$$

Keterangan: $R$ adalah jari-jari hidraulis *subgrid* dan $n$ adalah koefisien kekasaran permukaan Manning yang dipetakan dari Penutup Lahan RBI BIG (`lookup_tables/manning_lookup.csv`).

---

## 3. Parameterisasi Fisik Infiltrasi Tanah

### 3.1 Standar Utama v2.3: USDA-NRCS Curve Number with Recovery (`CNB`)
Secara *default* (`infiltration_mode="cnb"`), *pipeline* menggunakan skema SFINCS `v2.4.0+` **Curve Number with Recovery (`smaxfile`, `sefffile`, `ksfile`)** dalam meter yang dibangkitkan oleh `scripts/generate_cn_raster.py` dari persilangan **Tekstur Tanah Kementerian Pertanian (HSG A–D) × Penutup Lahan RBI BIG Kanonik (`lookup_tables/national_rbi_lookup.csv`)**:
* **Retensi Kelembapan Tanah Maksimum:** $S_{\max} = \left(\frac{1000}{\text{CN}} - 10\right) \times 0,0254\text{ m}$
* **Kondisi Kelembapan Awal (Tunggal Tanpa Double-Counting sesuai USDA-NRCS NEH Part 630 dan SNI 2415:2016):**
  - Mode otomatis (`cn_amc_level = None`): `AMC-II` (`2.0`) untuk `RP2`–`RP10` dan `AMC-III` (`3.0`) untuk `RP25`–`RP100`, dengan `initial_sat_frac = 0.0` (`seff = S_max(AMC)`).
  - Kalibrasi numerik kontinu: setiap nilai `cn_amc_level` pada `[1.0, 3.0]` mencampur raster `AMC-I / II / III` secara halus.
* **Pengaman Kritis Solver:** File lama `scsfile` (`cna`) secara tegas dilarang dan dihapus dari `sfincs.inp` karena `SFINCS v2.4.0 Galibier` memiliki cacat *zero-runoff* saat memadukan `scsfile` dengan `netamprfile`.

### 3.2 Opsi Fallback: Matriks Constant-Loss Pra-Jenuh AMC-III (`qinf`)
Apabila `infiltration_mode="qinf"` dipilih (atau raster CN belum tersedia), sistem beralih ke matriks infiltrasi konstan AMC-III terkalibrasi (`lookup_tables/soil_infiltration_lookup.csv`, `amc_scale=1.0`; USDA-NRCS, 2004):

| Tekstur Tanah Kementan | Sawah | Permukiman | Tegalan / Ladang | Perkebunan | Hutan | Semak Belukar | Default |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Halus (Liat)** | `0.025` | `0.005` | `0.090` | `0.110` | `0.225` | `0.130` | `0.090` |
| **Agak Halus (Lempung Berliat)** | `0.025` | `0.005` | `0.170` | `0.150` | `0.340` | `0.190` | `0.150` |
| **Sedang (Lempung)** | `0.025` | `0.005` | `0.280` | `0.225` | `0.550` | `0.300` | `0.260` |
| **Agak Kasar (Lempung Berpasir)** | `0.025` | `0.005` | `0.450` | `0.375` | `0.825` | `0.525` | `0.450` |
| **Kasar (Pasir)** | `0.025` | `0.005` | `0.750` | `0.550` | `1.300` | `0.825` | `0.750` |
| **Gambut** | `0.025` | `0.005` | `0.075` | `0.090` | `0.110` | `0.090` | `0.075 hingga 0.110` |
| **Badan Air** | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` | `0.000` |

*(Satuan: $\text{mm/jam}$. Catatan: Untuk pengembangan masa depan v3.0 menuju **HydroMT-SFINCS v2.0+ / SFINCS v2.5.0 Hautacam**, peta `CNB` ini dapat dimigrasikan secara langsung ke format NetCDF `inffile` dengan `inftype = cnb` beserta Quadtree adaptive refinement).*

---

## 4. Arsitektur Pipeline Menyeluruh

```mermaid
graph TD
    subgraph Tahap0["Tahap 0: Data Preparation (Auto-UTM)"]
        D1["FABDEM 30 m Asli (WGS 84)"] --> P0["notebook/master/00_data_preparation.ipynb"]
        D2["Tekstur Tanah Kementan GPKG"] --> P0
        D3["Penutup Lahan dan Sungai RBI BIG"] --> P0
        D4["NetCDF Hujan Rancangan (RP2 hingga RP100)"] --> P0
        P0 --> C1["data/cn_amc2_100m.tif dan cn_amc3_100m.tif"]
        P0 --> C2["data/landcover_rbi.tif (30 m)"]
        P0 --> C3["data/rivers.gpkg dan rivers_ar.gpkg"]
    end

    subgraph Tahap1to5["Tahap 1 hingga 5: Eksekusi SFINCS Terpadu (Standar Nasional v2.3: flood_core.py)"]
        C1 & C2 & C3 --> S1["Tahap 1: WarpedVRT + Safe River Burn/Breach + Danau Kaldera + Outflow DEM"]
        S1 --> M1["models_sfincs_standalone/DAS_XXX (atau SUMBAR_ALL)"]
        M1 --> S2["Tahap 2: Hujan 24 Jam + Recession Standar 72 Jam + CNB + MHHW Lokal"]
        S2 --> M2["models_sfincs_standalone/DAS_XXX_rpYY (atau SUMBAR_ALL_rpYY)"]
        M2 --> S3["Tahap 3: Native SFINCS Engine (bin/sfincs.exe)"]
        S3 --> O1["sfincs_map.nc"]
        O1 --> S4["Tahap 4: Downscaling Permukaan Asli, Ambang 15 cm, Lereng 5/8/15 deg, MMU & Kelas Bahaya Banjir"]
        S4 --> R1["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._Flood_Depth.tif"]
        S4 --> R2["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Classes.tif"]
        S4 --> R3["outputs/{DAS_XXX|Sumbar_All}/rpYY/..._FloodHazard_Index.tif"]
        S4 --> QA1["outputs/{DAS_XXX|Sumbar_All}/rpYY/qa_report.json & tuning_parameters.json"]
        S4 --> QA2["outputs/{DAS_XXX|Sumbar_All}/rpYY/survey_validation.json"]
    end
```

---

## 5. Standar Kelas Bahaya Banjir dan Post-Processing

Klasifikasi kedalaman genangan maksimum dibagi ke dalam tiga **Kelas Bahaya Banjir** (lihat Bagian 7 untuk daftar pustaka dan regulasi acuan):

### 5.1 Matriks Ambang Kedalaman Genangan
* **Minimum Flood Hazard Depth (`MIN_FLOOD_DEPTH_M` / `hmin`):** $0,15\text{ m}$ (`15 cm`; *pixel* `< 0,15 m` dihapus menjadi `NaN` / Kelas `0` pada raster *Depth*, FHI, dan *Classes*; Wing et al., 2018; Permen PUPR No. 12/PRT/M/2014)
* **Rendah (Kelas 1):** $0,15\text{ m} \le h < 0,76\text{ m}$ (Hijau `#34A853`)
* **Sedang (Kelas 2):** $0,76\text{ m} \le h \le 1,50\text{ m}$ (Kuning `#FBBC05`)
* **Tinggi (Kelas 3):** $h > 1,50\text{ m}$ (Merah `#EA4335`)

### 5.2 Continuous Flood Hazard Index Surrogate (*Fuzzy Large Membership*)
Sebagai pelengkap kelas diskrit **Kelas Bahaya Banjir** (`0,333`, `0,667`, dan `1,000`), sistem menghasilkan *continuous surrogate* terkalibrasi terhadap ambang kedalaman 0,76 m dan 1,50 m (`NaN` untuk $h < 0,15\text{ m}$):
$$\text{FHI}(h) = \frac{1}{1 + \left(\frac{h}{x_0}\right)^{-s}}, \quad x_0 = 1,125\text{ m},\; s = 1,75$$

### 5.3 Unified Hydrostatic Post-Processing (v2.3), Downscaling Permukaan Asli, dan Profil MMU Resmi Terpisah
Baik alur per DAS (`10 m`) maupun provinsi (`30 m`) menjalankan 7 tahapan penyaringan hidrostatis *tiled* yang sama persis (`postprocess_sfincs_hazard_unified` pada `scripts/flood_core.py`, `TILE_SIZE = 2048`, RAM puncak `< 1,5 GB`):

1. **One-Sided Cliff-Guarded Bilinear Downscaling pada Permukaan Asli (`max_wse_jump_m`):**
   Sel kering atau dangkal (`zsmax - zb < hmin` atau `msk != 1`) di-*mask* sebelum proyeksi bilinear. Lonjakan elevasi muka air ke atas melintasi tebing (`zs_bil_wet > zs_nn + max_wse_jump_m`) dikembalikan ke `zs_nn`, sedangkan permukaan ke hilir mengikuti `min(zs_wet_smooth, zs_bil_all)` (Neal et al., 2012). Elevasi permukaan diambil dari `dem_chip.tif` asli tak terpotong melalui `WarpedVRT` agar galian sungai/ngarai tidak menambah kedalaman banjir semu.
2. **Ambang Kedalaman Minimum 15 cm dan Perlindungan Lereng Geomorfologi 3 Tingkat:**
   Menghapus seluruh piksel `< 0,15 m` (Wing et al., 2018) serta menerapkan tiga batas lereng **Van Zuidam (1985)** sambil melindungi koridor sungai RBI BIG (*buffer* 30 m): `hillslope_slope_deg = 5,0°`, `max_slope_deg = 8,0°`, dan `steep_cliff_deg = 15,0°`.
3. **Pemulihan Tepi `Bilinear Edge-NaN` Murni (`freeboard_m = 0,0 m`):**
   Memulihkan piksel `edge-NaN` maksimal sejauh `1,0 × dx` semata-mata apabila $z_s - z_{\text{DEM}} \ge 0,15\text{ m}$ (Neal et al., 2012), tanpa *freeboard* sintetis (`freeboard_m = 0,0 m`).
4. **Morphological Bridging dan Enclosed Hole-Filling:**
   *Disk kernel* (`bridge_radius = 3`, radius 30 m) menjembatani potongan jalan/tanggul dan mengisi rongga tertutup hingga `hole_mmu_ha` hanya jika tergenang secara hidrostatis ($z_s - z_{\text{DEM}} \ge 0,15\text{ m}$).
5. **Boundary Anti-Aliasing:**
   Penghalusan jarak Euclidean ($\sigma = 1,0\text{ px}$ ekuivalen fisik) menghilangkan tepian bergerigi; piksel yang turun `< 0,15 m` dihapus menjadi `NaN`.
6. **Profil Minimum Mapping Unit (MMU) Resmi Indonesia Terpisah Berdasarkan Skala (`MMU_PROFILES`):**
   Kedua alur menerapkan pembersihan 4-connectivity (*rook*) dan menanamkan informasi standar kartografi langsung pada metadata GeoTIFF (`mmu_scale`, `mmu_standard`, `unified_engine="v2.2"`):

   | Alur Kerja dan Master Notebook | Skala Peta Output | Ukuran Pixel Output | `island_mmu_ha` / `hole_mmu_ha` / `hillslope_mmu_ha` | Batas Pinhole Sub-DEM (`min_hole_ha`) | Dasar Regulasi dan Justifikasi Ilmiah |
   | :--- | :---: | :---: | :---: | :---: | :--- |
   | **Per DAS / Kabupaten/Kota** (`01_sfincs_flood_hazard_run.ipynb`) | **1:25.000** | `10 m` | **`1,00 ha`** (standar MMU `1:50.000`: `100 m x 100 m` = `2 mm x 2 mm`) | `0,09 ha` (`30 m x 30 m`) | Resolusi *output* `10 m` layak disajikan pada skala **`1:25.000`**, dengan ambang MMU **`1,00 ha`** mengacu standar `1:50.000` (**SNI 6502.3:2010**, **Peraturan BIG No. 18/2021**); batas *pinhole* sub-DEM = 1 *pixel* asli FABDEM (**Hawker et al., 2022**). |
   | **Provinsi Terpadu** (`02_sfincs_flood_hazard_sumbar_all.ipynb`) | **1:250.000** | `30 m` | **`1,56 ha`** (`125 m x 125 m` = `0,5 mm x 0,5 mm`) | `0,09 ha` (`30 m x 30 m`) | **SNI 6502.4:2010** dan **Peraturan BIG No. 18/2021** (MMU raster digital `0,5 mm` pada skala Provinsi `1:250.000`; secara empiris mempertahankan `88,4%` [61/69] titik validasi QField provinsi dibandingkan `78,3%` pada batas cetak kasar `6,25 ha`). |

7. **Subgrid Hypsometric QA dan Validasi Survei:**
   Memverifikasi *volume balance* langsung dari `sfincs_subgrid.nc` (`z_level`, `z_volmax`) melalui `scripts/qa_checks.py` dan melakukan validasi terhadap titik observasi lapangan QField tersaring *outlier* (`hmin=0.15`, `max_valid_depth_m=8.0` pada `scripts/validate_against_survey.py`).

---

## 6. Python Execution Environment (`.venv` berbasis `uv`)

*Pipeline* berjalan pada satu Python 3.12 *virtual environment* terpadu yang dikelola oleh **`uv`**:

```powershell
uv sync --extra dev
.\.venv\Scripts\python.exe -m ipykernel install --user --name hydromt-sfincs --display-name "HydroMT-SFINCS"
.\.venv\Scripts\python.exe -m pytest
```

Seluruh *C-library* (`gdal`, `geos`, `proj`, `netcdf4`, `openmp`) telah dibundel secara lokal tanpa memerlukan Docker pada Windows.

---

## 7. Daftar Pustaka Ilmiah Inti dan Peraturan Perundang-undangan

1. **Leijnse, T., van Ormondt, M., Nederhoff, K., & van Dongeren, A. (2021).** *Modeling compound flooding in coastal systems using a computationally efficient reduced-physics solver: Including fluvial, pluvial, tidal, wind- and wave-driven processes.* **Coastal Engineering**, 163, 103796. [https://doi.org/10.1016/j.coastaleng.2020.103796](https://doi.org/10.1016/j.coastaleng.2020.103796)
2. **Sadana, T., Aerts, J. C. J. H., Eilander, D., Merz, B., de Moel, H., Busker, T., Bril, V. C., & de Bruijn, J. (2026).** *Validation of the open-source hydrodynamic model SFINCS on historical river floods at the global scale.* **Hydrology and Earth System Sciences**, 30(17), 5491–5519. [https://doi.org/10.5194/hess-30-5491-2026](https://doi.org/10.5194/hess-30-5491-2026)
3. **Eilander, D., Boisgontier, H., Bouaziz, L. J. E., et al. (2023a).** *HydroMT: Automated and reproducible model building and analysis.* **Journal of Open Source Software**, 8(83), 4897. [https://doi.org/10.21105/joss.04897](https://doi.org/10.21105/joss.04897); dan **Eilander, D., Couasnon, A., Leijnse, T., et al. (2023b).** *A globally applicable framework for compound flood hazard modeling.* **Natural Hazards and Earth System Sciences**, 23(2), 823–846. [https://doi.org/10.5194/nhess-23-823-2023](https://doi.org/10.5194/nhess-23-823-2023)
4. **Volp, N. D., van Prooijen, B. C., & Stelling, G. S. (2013).** *A finite volume approach for shallow water flow accounting for high-resolution bathymetry and roughness data.* **Water Resources Research**, 49(7), 4126–4135. [https://doi.org/10.1002/wrcr.20315](https://doi.org/10.1002/wrcr.20315)
5. **Neal, J., Schumann, G., & Bates, P. (2012).** *A subgrid channel model for simulating river hydraulics and floodplain inundation over large and data sparse areas.* **Water Resources Research**, 48(11), W11506. [https://doi.org/10.1029/2012WR012514](https://doi.org/10.1029/2012WR012514)
6. **Hawker, L., Uhe, P., Paulo, L., Sosa, J., Savage, J., Sampson, C., & Neal, J. (2022).** *A 30m global map of elevation with forests and buildings removed.* **Environmental Research Letters**, 17(2), 024016. [https://doi.org/10.1088/1748-9326/ac4d4f](https://doi.org/10.1088/1748-9326/ac4d4f)
7. **Chow, V. T. (1959).** *Open-Channel Hydraulics.* McGraw-Hill, New York; dan **Arcement, G. J., & Schneider, V. R. (1989).** *Guide for Selecting Manning's Roughness Coefficients for Natural Channels and Flood Plains.* **USGS Water-Supply Paper 2339**. [https://doi.org/10.3133/wsp2339](https://doi.org/10.3133/wsp2339)
8. **USDA Natural Resources Conservation Service (2004).** *National Engineering Handbook (NEH), Part 630: Hydrology, Chapter 10.* USDA-NRCS, Washington, D.C.; serta **BBSDLP Kementerian Pertanian** (*Peta Tekstur Tanah Skala 1:50.000*).
9. **Wing, O. E. J., Bates, P. D., Smith, A. M., Sampson, C. C., Johnson, K. A., Fargione, J., & Morefield, P. (2018).** *Estimates of present and future flood risk in the conterminous United States.* **Environmental Research Letters**, 13(3), 034023. [https://doi.org/10.1088/1748-9326/aaac65](https://doi.org/10.1088/1748-9326/aaac65) (ambang minimum bahaya banjir `0,15 m` / `15 cm`).
10. **Van Zuidam, R. A. (1985).** *Aerial Photo-Interpretation in Terrain Analysis and Geomorphologic Mapping.* Smits Publishers, The Hague (ambang lereng geomorfologi `5°`, `8°`, dan `15°`).
11. *(Opsional Rekonstruksi Kejadian Historis)* **Huffman, G. J., et al. (2023).** *GPM IMERG L3 Half-Hourly 0.1° V07.* NASA GES DISC. [https://doi.org/10.5067/GPM/IMERG/3B-HH/07](https://doi.org/10.5067/GPM/IMERG/3B-HH/07); dan **Funk, C., et al. (2015).** *The climate hazards infrared precipitation with stations (CHIRPS).* **Scientific Data**, 2, 150066. [https://doi.org/10.1038/sdata.2015.66](https://doi.org/10.1038/sdata.2015.66)
12. **Regulasi dan Standar Kartografi Indonesia:** **Peraturan Kepala BNPB Nomor 02 Tahun 2012** (*Pedoman Umum Pengkajian Risiko Bencana*), **SNI 2415:2016** (*Tata Cara Perhitungan Debit Banjir Rencana*), **Permen PUPR Nomor 12/PRT/M/2014** (*Penyelenggaraan Sistem Drainase Perkotaan*), **SNI 6502.3:2010** (`1:50.000` MMU `1,00 ha`), **SNI 6502.4:2010** (`1:250.000` MMU `1,56 ha`), **Peraturan BIG Nomor 18 Tahun 2021**, **RBI BIG 1:25.000**, serta **Pushidrosal TNI AL / BIG SRGI** (*Daftar Pasang Surut Kepulauan Indonesia*).
