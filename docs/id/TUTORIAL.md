# Petunjuk Teknis Pelaksanaan Pemodelan Bahaya Banjir HydroMT-SFINCS Standalone

> **Versi Bahasa:** Bahasa Indonesia | [English Version](../TUTORIAL.md)

Petunjuk teknis ini memandu pengguna secara bertahap dalam menjalankan seluruh rangkaian **Pipeline Pemodelan Bahaya Banjir Hidrodinamika 2D Standalone Terpadu (v2.2)** untuk dua skala peta resmi:
* **Pemodelan Per DAS / Kabupaten/Kota (`1:50.000`, output `10 m`, MMU `1,00 ha`):** pada seluruh **17 klaster Daerah Aliran Sungai (DAS)** (`DAS_101` sampai dengan `DAS_114`, termasuk Kepulauan Mentawai `DAS_108_A` hingga `DAS_108_D`) melalui [`01_sfincs_flood_hazard_run.ipynb`](../../notebook/master/01_sfincs_flood_hazard_run.ipynb).
* **Pemodelan Provinsi Terpadu (`1:250.000`, output `30 m`, MMU `1,56 ha`):** mencakup seluruh wilayah **Provinsi Sumatera Barat** (`SUMBAR_ALL`, luas `45.216,5 km²`) dalam satu *mesh* kontinu melalui [`02_sfincs_flood_hazard_sumbar_all.ipynb`](../../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).

---

## Ringkasan Workflow

```mermaid
graph TD
    A["notebook/master/00_data_preparation.ipynb"] -->|"Sintesis Infiltrasi dan Roughness"| B["data/ dan data_catalog_sfincs.yml"]
    B --> C1["01_sfincs_flood_hazard_run.ipynb (1:50.000, 10 m)"]
    B --> C2["02_sfincs_flood_hazard_sumbar_all.ipynb (1:250.000, 30 m)"]
    C1 & C2 -->|"Tahap 1: Sanitasi DEM + Base Model + Danau Kaldera + Outflow"| D["models_sfincs_standalone/{DAS_XXX|SUMBAR_ALL}"]
    D -->|"Tahap 2: Direct Rain, Recession (24 hingga 60 jam), CNB, MHHW"| E["models_sfincs_standalone/{DAS_XXX|SUMBAR_ALL}_rpYY"]
    E -->|"Tahap 3: SFINCS Hydrodynamic Engine"| F["Output sfincs_map.nc"]
    F -->|"Tahap 4: Tiled flood_core.py, Ambang 15 cm, MMU Skala, BNPB"| G["outputs/{DAS_XXX|Sumbar_All}/rpYY/"]
    G -->|"QA/QC Otomatis dan Validasi Survei"| H["qa_report.json dan survey_validation.json"]
    G -->|"Tahap 5: Peta Verifikasi Visual"| I["Flood Depth, FHI Kontinu, dan Kelas BNPB"]
```

---

## Tahap 1: Pemeriksaan Ketersediaan Input Dataset

Pastikan seluruh file *input* utama berikut telah tersedia di dalam direktori `data_raw/` dan `data/`:

| Path File | Jenis Data | Keterangan |
| :--- | :--- | :--- |
| `data_raw/fabdem/FABDEM30m_Sumbar.tif` | Raster (30 m, WGS 84) | *Bare-earth* FABDEM asli (di-*chip* dan di-*reproject* secara *on-the-fly* per DAS melalui `WarpedVRT`) |
| `data/cn_amc2_100m.tif` dan `data/cn_amc3_100m.tif` | Raster (100 m) | *USDA-NRCS Curve Number* kondisi AMC-II dan AMC-III untuk infiltrasi `CNB` SFINCS (`generate_cn_raster.py`) |
| `data/soil_infiltration_100m.tif` | Raster (100 m) | *Fallback* laju infiltrasi konstan kondisi jenuh AMC-III ($q_{\text{inf}} \in [0,00; 1,30]\text{ mm/jam}$) |
| `data/landcover_rbi.tif` | Raster (30 m) | Penutup Lahan RBI BIG *integer-coded* untuk pemetaan koefisien *Manning roughness* ($n$) |
| `data/rivers.gpkg` dan `data/rivers_ar.gpkg` | Vector (Line dan Polygon) | Jaringan *centerline* sungai dan poligon lebar tubuh sungai RBI BIG untuk *river burning* |
| `data/lake.gpkg` | Vector (Polygon) | *Mask* badan air permanen (dikeluarkan dari kawasan bahaya banjir daratan) |
| `data/das_clusters/sumbar_das_cluster.gpkg` | Vector (Polygon) | Batas 17 klaster DAS (`DAS_101` sampai dengan `DAS_114`, serta Mentawai `DAS_108_A` hingga `DAS_108_D`) |
| `data/boundary_kabkot.gpkg` | Vector (Polygon) | Batas wilayah administrasi kabupaten/kota untuk *overlay* peta dan pelaporan |
| `data/rainfall/` | NetCDF (`.nc`) | *Design storm hyetograph* 24 jam (`RP2`–`RP100`) serta NetCDF kejadian historis opsional (misalnya Siklon Senyar `rainfall_senyar2025_hourly.nc` melalui [`00_sanyar_rainfall_data_preparation.ipynb`](../../notebook/master/00_sanyar_rainfall_data_preparation.ipynb)) |

> [!NOTE]
> **Kapan perlu menjalankan `00_data_preparation.ipynb`:** Untuk wilayah Provinsi Sumatera Barat, seluruh *dataset* siap pakai di atas telah tersedia sehingga pengguna dapat langsung menjalankan `01_sfincs_flood_hazard_run.ipynb`. Apabila menerapkan *pipeline* ini pada **wilayah kabupaten/kota lain di Indonesia**, jalankan [`notebook/master/00_data_preparation.ipynb`](../../notebook/master/00_data_preparation.ipynb) **satu kali** di awal (fitur Auto-UTM akan mendeteksi zona UTM secara otomatis pada rentang `EPSG:32646` hingga `EPSG:32754` dan membangkitkan seluruh raster *input* serta raster CN).

---

## Tahap 2: Aktivasi Python Environment

Buka PowerShell pada direktori utama repositori dan aktifkan *virtual environment* terpadu `.venv`:

```powershell
.\.venv\Scripts\activate
```

*(Apabila environment belum terpasang, jalankan `powershell -ExecutionPolicy Bypass -File .\env\setup_env.ps1` atau `uv sync --extra dev` sesuai [Panduan Instalasi Windows](PANDUAN_INSTALASI_WINDOWS.md)).*

Pastikan *library* `hydromt_sfincs`, `rioxarray`, dan `geopandas` telah terpasang dengan baik:

```powershell
.\.venv\Scripts\python.exe -c "import hydromt, hydromt_sfincs, geopandas, rioxarray; print(f'Siap: hydromt={hydromt.__version__}, sfincs={hydromt_sfincs.__version__}')"
```

---

## Tahap 3: Pelaksanaan Prototype Satu Klaster DAS

Untuk menjalankan dan memeriksa hasil pemodelan pada satu klaster DAS (misalnya `DAS_106` atau `DAS_101` pada kala ulang `rp100`):

1. Buka file [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../../notebook/master/01_sfincs_flood_hazard_run.ipynb).
2. Pilih *kernel* Python **`.venv`** (atau **`HydroMT-SFINCS`**) pada sudut kanan atas VS Code.
3. Pilih *preset* resolusi (`RESOLUTION_PRESET`) pada **Cell 1 (Control Panel Konfigurasi Pengguna)**, sehingga `CONFIG_FILE` dan `MAX_EXT_DIST_M` (`1,0 x dx`) akan menyesuaikan secara otomatis:
   * **Konfigurasi Default yang Disarankan (Flux Grid 80 m / Subgrid 10 m, sekitar 13 kali lebih cepat):** `RESOLUTION_PRESET = "fast_80m_10m"` (`configs/sfincs_standalone_build_80m_fast.yml`, `MAX_EXT_DIST_M = 80.0`)
   * **Opsi Resolusi Tinggi Perkotaan (Flux Grid 40 m / Subgrid 10 m):** `RESOLUTION_PRESET = "highres_40m_10m"` (`configs/sfincs_standalone_build.yml`, `MAX_EXT_DIST_M = 40.0`)
4. Jalankan *cell* berikut secara berurutan:
   * **Cell 1 (Control Panel Konfigurasi Pengguna):** Tetapkan klaster DAS dan kala ulang sasaran. Parameter *default* Standar Ilmiah dan Regulasi **v2.2 (Kabupaten/Kota 1:50.000)** telah diatur sebelumnya: `MMU_SCALE = "1:50000"`, `STORM_HOURS = 24`, `RECESSION_HOURS = None` (otomatis `24`, `36`, atau `48` jam sesuai luas DAS), `INFILTRATION_MODE = 'cnb'` (AMC-II/AMC-III tanpa *double-counting*), `COASTAL_MHHW_M = 0.80` (*default* Sumatera Barat), `MIN_FLOOD_DEPTH_M = 0.15` (ambang minimum bahaya banjir 15 cm), *cliff-guarded downscaling* (`MAX_WSE_JUMP_M = 1.0`), perlindungan lereng 3 tingkat Van Zuidam (`HILLSLOPE_SLOPE_DEG = 5.0`, `MAX_SLOPE_DEG = 8.0`, `STEEP_CLIFF_DEG = 15.0`), serta profil **MMU resmi 1:50.000** (`ISLAND_MMU_HA = 1.00`, `HOLE_MMU_HA = 1.00`, `HILLSLOPE_MMU_HA = 1.00`, `MIN_HOLE_HA = 0.09`, `FREEBOARD_M = 0.0`, `MAX_EXT_DIST_M = 80.0`, `BRIDGE_RADIUS = 3`, `SMOOTH_SIGMA = 1.0`, `TILE_SIZE = 2048`).
   * **Cell 2 (Verifikasi Environment dan Data):** Memuat konfigurasi *path* PROJ/GDAL dari `_env.py` dan modul `sfincs_standalone_pipeline` / `flood_core`.
   * **Cell 3 (Tahap 1: Build Base Grid SFINCS):** Mengekstraksi *DEM chip* 10 m tersanitasi (`v4_vrt_`) secara *on-the-fly* dari FABDEM 30 m, membatasi *active cell* secara ketat pada `das_region` (`msk=0` di luar DAS), memotong inti danau kaldera besar (`>= 5 km²`) beserta cincin *outflow* tepi `msk=3`, melakukan *river burning* dengan dukungan poligon lebar `rivers_ar.gpkg` (`n = 0,045`), menerapkan *Manning roughness* RBI, menambahkan *outflow boundary* daratan berarah DEM (`msk=3`), serta menjalankan gerbang QA pembangunan model.
   * **Cell 4 (Tahap 2: Direct Rainfall Forcing, Infiltrasi CNB, dan MHHW Pesisir):** Menerapkan *design storm hyetograph* 24 jam beserta periode *recession* nol hujan dinamis, menyuntikkan peta `CNB` tunggal (`smaxfile`, `sefffile`, `ksfile` dengan `initial_sat_frac=0.0`), serta menerapkan tinggi muka air pasang surut MHHW Sumatera Barat `+0,80 m` (`sfincs.bnd`, `sfincs.bzs`) pada DAS pesisir (`alpha=0.65`, `huthresh=0.02`, `viscosity=0`).
   * **Cell 5 (Tahap 3: Eksekusi SFINCS Simulation Engine):** Menjalankan *native binary* `bin/sfincs.exe` secara lokal dengan pemantauan *progress bar* langsung.
   * **Cell 6 (Tahap 4: Unified Hydrostatic Post-Processing [Ambang 15 cm, MMU 1:50.000], Subgrid QA, dan Validasi):**
     - Menjalankan *tiled engine* hemat memori (`flood_core.py`, `< 1,5 GB` RAM) dengan ***one-sided cliff-guarded bilinear downscaling* (`MAX_WSE_JUMP_M = 1,0 m`)** ke topografi *subgrid* 10 m serta menghapus seluruh *pixel* dengan kedalaman di bawah **`MIN_FLOOD_DEPTH_M = 0,15 m` (`15 cm`)** pada raster *Depth*, *Flood Hazard Index*, dan *Classes* (Wing et al., 2018; Sampson et al., 2015; Bates et al., 2021).
     - Menerapkan **pemulihan tepi `bilinear edge-NaN` murni tanpa penambahan *freeboard* sintetis (`freeboard_m = 0,0 m`, `max_ext_dist_m = 80,0 m`)**, *morphological bridging* jalan/tanggul (`bridge_radius = 3` / `30 m`), serta perlindungan lereng 3 tingkat **Van Zuidam (1985)** (`5 derajat`, `8 derajat`, `15 derajat` dengan proteksi koridor sungai RBI BIG).
     - Menerapkan **MMU resmi skala 1:50.000 sebesar `1,00 ha` (`2 mm x 2 mm` pada skala 1:50.000)** untuk pulau genangan terisolasi, *micro-patch* lereng miring, dan rongga tertutup yang tergenang secara hidrostatis (**Perka BNPB No. 02/2012**, **SNI 6502.3:2010**, **Peraturan BIG Nomor 18 Tahun 2021**), disertai batas *pinhole* sub-DEM `0,09 ha` (`30 m x 30 m`, setara 1 *pixel* asli FABDEM; **Hawker et al., 2022**).
     - Mengklasifikasikan tingkat bahaya banjir (*Rendah* `0,15 hingga 0,76 m`, *Sedang* `0,76 hingga 1,50 m`, *Tinggi* `> 1,50 m`) sesuai **Peraturan Kepala BNPB Nomor 02 Tahun 2012** beserta *continuous FHI surrogate* (*Fuzzy Large*) dan file *style* QGIS `.qml`.
     - Menjalankan secara otomatis pemeriksaan QA/QC dengan ***volume balance* berbasis hipsometri *subgrid*** (`qa_report.json`) serta validasi data survei lapangan QField (`survey_validation.json`).
   * **Cell 7 (Tahap 5: Visualisasi Peta Verifikasi):** Menampilkan peta *Flood Depth*, *Flood Hazard Index* (*Fuzzy Large*), dan peta 3 kelas bahaya BNPB.

---

## Tahap 4: Batch Processing Per DAS (1:50.000) dan Pemodelan Provinsi Terpadu (`SUMBAR_ALL`, 1:250.000)

### Opsi A: Batch Processing Per DAS / Kabupaten (17 Klaster DAS x 6 Kala Ulang, Skala 1:50.000, 10 m)
1. Buka file [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../../notebook/master/01_sfincs_flood_hazard_run.ipynb).
2. Atur daftar klaster DAS dan kala ulang pada **Cell 1**:
   ```python
   SELECTED_CLUSTERS = ["DAS_101", "DAS_102", "DAS_106"]  # Atau seluruh 17 klaster (DAS_101 hingga DAS_114, DAS_108_A hingga D)
   SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]
   ```
3. Jalankan notebook secara berurutan atau klik **Run All**.

### Opsi B: Pemodelan Provinsi Sumatera Barat Terpadu (`SUMBAR_ALL`, Skala 1:250.000, 30 m)
1. Buka file [`notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb`](../../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).
2. Pilih profil perangkat keras pada **Cell 1**:
   * **Laptop / Workstation Standar (RAM 8 hingga 16 GB):** `CONFIG_FILE = "configs/sfincs_standalone_build_sumbar_provincial.yml"` (*flux grid* `240 m` / *subgrid* `30 m`)
   * **Workstation RAM Besar / Cloud VM (RAM 16 hingga 32 GB):** `CONFIG_FILE = "configs/sfincs_standalone_build_sumbar_120m.yml"` (*flux grid* `120 m` / *subgrid* `30 m`)
3. Parameter baku **MMU Provinsi Skala 1:250.000** telah dikonfigurasi otomatis: `MMU_SCALE = "1:250000"`, `ISLAND_MMU_HA = 1.56`, `HOLE_MMU_HA = 1.56`, `HILLSLOPE_MMU_HA = 1.56`, `MIN_HOLE_HA = 0.09`, `RECESSION_HOURS = None` (otomatis `60 jam` sehingga total durasi `84 jam` untuk luas `>= 15.000 km²`), `MAX_WSE_JUMP_M = 1.0`, dan `TILE_SIZE = 2048` (**Perka BNPB No. 02/2012**, **SNI 6502.4:2010**, **Peraturan BIG Nomor 18 Tahun 2021**).
4. **Tip Pengujian Canary Cepat:** Sebelum menjalankan simulasi penuh satu provinsi yang memakan waktu berjam-jam, ujilah setiap perubahan parameter pada satu klaster DAS berlereng gunung api (misalnya `DAS_111` pada konfigurasi `240 m / 30 m`) dalam waktu kurang dari 2 menit guna memverifikasi tidak adanya *cliff bleed* maupun *polka-dot noise* serta lulusnya seluruh gerbang QA.
5. Setelah *batch processing* atau simulasi provinsi selesai, ruang penyimpanan *cache* dan file sementara dapat dibersihkan kapan saja menggunakan perintah berikut:
   ```powershell
   .\.venv\Scripts\python.exe scripts/clean_storage.py --include-temp-chips --include-user-temp
   ```

### Opsi C: Rekonstruksi Kejadian Historis Siklon Senyar (`senyar2025` Hindcast)
1. Untuk menyiapkan atau memperbarui *grid* hujan per jam Siklon Senyar November 2025 (`data/rainfall/rainfall_senyar2025_hourly.nc`), jalankan [`notebook/master/00_sanyar_rainfall_data_preparation.ipynb`](../../notebook/master/00_sanyar_rainfall_data_preparation.ipynb) (fusi NASA GPM IMERG V07 dan 18 stasiun BMKG Sumbar menggunakan koreksi bias multiplikatif *log-space Gaussian decay*; **Huffman et al., 2023; Barnes, 1964; Vila et al., 2009; Funk et al., 2015**).
2. Pada `01_sfincs_flood_hazard_run.ipynb` maupun `02_sfincs_flood_hazard_sumbar_all.ipynb`, cukup ubah `SELECTED_RPS = ["senyar2025"]`. *Forcing engine* akan otomatis mendeteksi *timeline* nyata 168 jam UTC (`2025-11-22..2025-11-28`) dan menyimpan berkas rapi `*_SENYAR2025_*.tif` (catatan: hasil merupakan rekonstruksi kejadian historis/*hindcast*, bukan peta bahaya probabilistik kala ulang Perka BNPB No. 02/2012).

---

## Tahap 5: Pemeriksaan File Output

Seluruh file *output* model disusun secara sistematis di dalam folder `outputs/{das_id}/{rp}/` (atau `outputs/Sumbar_All/{rp}/` untuk pemodelan provinsi terpadu skala 1:250.000):

```text
outputs/DAS_101/rp100/
├── DAS101_RP100_Flood_Depth.tif            # Kedalaman genangan maksimum hasil hydrostatic refinement (m)
├── DAS101_RP100_Flood_Depth_raw.tif        # Kedalaman hasil downscaling mentah (m)
├── DAS101_RP100_FloodHazard_Index.tif      # Indeks Bahaya Banjir kontinu Fuzzy Large (0,0 hingga 1,0)
├── DAS101_RP100_FloodHazard_Index.qml      # Style color ramp kontinu untuk QGIS
├── DAS101_RP100_FloodHazard_Classes.tif    # Kelas Bahaya Perka BNPB No. 02/2012 (1: Rendah, 2: Sedang, 3: Tinggi)
├── DAS101_RP100_FloodHazard_Classes.qml    # Style palet warna diskrit resmi BNPB untuk QGIS
├── DAS101_RP100_Flood_Animation.gif        # Animasi perambatan gelombang banjir per jam (Tahap 6)
├── qa_report.json                          # Laporan audit QA otomatis (roughness, boundary, peak timing, volume)
└── survey_validation.json                  # Laporan validasi lapangan QField dengan penyaringan outlier
```

Buka file GeoTIFF tersebut pada aplikasi **QGIS**. File `.qml` pendamping akan otomatis menerapkan palet warna resmi Peraturan Kepala BNPB Nomor 02 Tahun 2012 (**Hijau `#34A853`**: Rendah `0,15 hingga 0,76 m`, **Kuning `#FBBC05`**: Sedang `0,76 hingga 1,50 m`, **Merah `#EA4335`**: Tinggi `> 1,50 m`; *pixel* `< 0,15 m` transparan/dihapus).
