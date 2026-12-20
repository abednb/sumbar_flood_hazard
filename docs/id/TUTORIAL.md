# Petunjuk Teknis Pelaksanaan Pemodelan Bahaya Banjir HydroMT-SFINCS (v2.3)

> **Versi Bahasa:** Bahasa Indonesia | [English Version](../TUTORIAL.md)

Petunjuk teknis ini memandu rekan tim langkah demi langkah dalam menjalankan **Pipeline Pemodelan Bahaya Banjir Hidrodinamika 2D Nasional Portabel (v2.3)** — baik untuk produksi final **Provinsi Sumatera Barat** maupun saat **memulai proyek pemetaan Kabupaten/Kota di provinsi lain di Indonesia** pada komputer baru:

* **Pemetaan Per DAS / Kabupaten/Kota (`1:25.000`, output `10 m`, MMU `1,00 ha`):** [`01_sfincs_flood_hazard_run.ipynb`](../../notebook/master/01_sfincs_flood_hazard_run.ipynb) → digabung mulus per Kabupaten/Kota melalui [`03_KabupatenKota_seamless_flood_hazard.ipynb`](../../notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb).
* **Pemetaan Provinsi Terpadu (`1:250.000`, output `30 m`, MMU `1,56 ha`):** [`02_sfincs_flood_hazard_sumbar_all.ipynb`](../../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb).

---

## Ringkasan Alur Kerja (Workflow)

```mermaid
graph TD
    A["00_data_preparation.ipynb<br/>(Sekali per provinsi; Auto-UTM)"] -->|"DEM, RBI, CNB & Tanah"| B["data/ & data_catalog_sfincs.yml"]
    B --> C1["01_sfincs_flood_hazard_run.ipynb<br/>(Per DAS 1:25.000, 10 m)"]
    B --> C2["02_sfincs_flood_hazard_sumbar_all.ipynb<br/>(Provinsi 1:250.000, 30 m)"]
    C1 & C2 -->|"Tahap 1: Masked Mesh + Safe Burn + Danau Kaldera + Outflow"| D["models_sfincs_standalone/{DAS}"]
    D -->|"Tahap 2: Hujan 24 jam + Recession Standar 72 jam + CNB + MHHW"| E["models_sfincs_standalone/{DAS}_rpYY"]
    E -->|"Tahap 3: Native SFINCS v2.4.0 Solver"| F["sfincs_map.nc"]
    F -->|"Tahap 4: Downscaling Permukaan Asli + Ambang 15 cm + MMU + Kelas Bahaya Banjir"| G["outputs/{DAS}/rpYY/"]
    G -->|"QA Otomatis + Jejak Parameter + QField"| H["qa_report.json & tuning_parameters.json"]
    G -->|"Tahap 3 Akhir: Mosaic Mulus Kabupaten/Kota"| I["03_KabupatenKota_seamless_flood_hazard.ipynb<br/>→ outputs/Kabupaten_Kota/"]
```

---

## Tahap 1: Penyiapan Data Provinsi (Provinsi Baru vs. Sumatera Barat)

Tempatkan data mentah provinsi Anda di dalam `data_raw/` dan poligon klaster DAS di `data/das_clusters/`:

| Path File | Format | Keterangan |
| :--- | :--- | :--- |
| `data_raw/fabdem/*.tif` | Raster (30 m, WGS 84 / UTM) | *Bare-earth* FABDEM, DEMNAS, atau LiDAR (terdeteksi otomatis; *hillshade* diabaikan; di-*resample* ke `10 m` secara *on-the-fly* melalui `WarpedVRT`) |
| `data/das_clusters/*_das_cluster.gpkg` | Vector (Polygon) | Batas klaster DAS dengan kolom ID (`ID_Cluster` / `das_id`); terdeteksi otomatis jika hanya ada satu file `.gpkg` |
| `data_raw/rbi/` | Vector (Shapefile / GPKG) | RBI BIG 1:25.000: penutup lahan, garis sungai, poligon tubuh sungai, dan danau permanen |
| `data_raw/soil/` | Vector (Shapefile / GPKG) | Poligon tekstur tanah Kementan 1:50.000 (dipetakan ke USDA-NRCS HSG A–D) |
| `data_raw/admin_boundary/` | Vector (Shapefile / GPKG) | Batas administrasi resmi Kabupaten/Kota, Kecamatan, dan Desa untuk *mosaic* dan *overlay* |
| `data/rainfall/rainfall_rp*_hourly.nc` | NetCDF (`.nc`) | Grid hujan rancangan per jam (`rp2`, `rp5`, `rp10`, `rp25`, `rp50`, `rp100`); tepi pesisir CHIRPS yang `NaN` diperbaiki otomatis |

> [!NOTE]
> **Memulai proyek di provinsi baru?** Jalankan [`notebook/master/00_data_preparation.ipynb`](../../notebook/master/00_data_preparation.ipynb) **satu kali** terlebih dahulu. Fitur **Auto-UTM** akan mendeteksi zona UTM provinsi Anda (`EPSG:32646`–`32754`) dan membangkitkan `landcover_rbi.tif`, `cn_amc2_100m.tif`, `cn_amc3_100m.tif`, `soil_infiltration_100m.tif`, `rivers.gpkg`, `rivers_ar.gpkg`, serta `lake.gpkg` di folder `data/`. *(Untuk Sumatera Barat, file ini sudah tersedia.)*

---

## Tahap 2: Instalasi & Aktivasi Environment Terpadu (`.venv`)

Jika belum terpasang pada komputer baru, jalankan skrip instalasi otomatis (lihat [`PANDUAN_INSTALASI_WINDOWS.md`](PANDUAN_INSTALASI_WINDOWS.md)):

```powershell
powershell -ExecutionPolicy Bypass -File .\env\setup_env.ps1
```

Verifikasi *environment* `.venv` dan jalankan pengujian otomatis:

```powershell
.\.venv\Scripts\python.exe -c "import hydromt, hydromt_sfincs, geopandas, rioxarray; print(f'Siap: hydromt={hydromt.__version__}, sfincs={hydromt_sfincs.__version__}')"
.\.venv\Scripts\python.exe -m pytest -q
```

---

## Tahap 3: Pengaturan Fine-Tuning Numerik & Uji Prototype Satu DAS

1. **Salin template override untuk provinsi Anda:**
   Salin [`configs/das_overrides_template.yml`](../../configs/das_overrides_template.yml) menjadi `configs/das_overrides_<provinsi>.yml` *(untuk Sumatera Barat, gunakan [`configs/das_overrides_sumbar.yml`](../../configs/das_overrides_sumbar.yml) yang sudah final)*.
2. **Buka [`notebook/master/01_sfincs_flood_hazard_run.ipynb`](../../notebook/master/01_sfincs_flood_hazard_run.ipynb)** di VS Code dan pilih *kernel* **`HydroMT-SFINCS`** (`.venv`).
3. **Ubah HANYA di Cell 02 (Control Panel)** — seluruh parameter kalibrasi berupa **angka fisik bersatuan** (tanpa saklar `True/False`):
   * `SELECTED_CLUSTERS = ["DAS_101"]` dan `SELECTED_RPS = ["rp100"]` (mulai dari `rp100` untuk validasi sebelum produksi 6 kala ulang).
   * `DAS_CLUSTERS_GPKG = "auto"` dan `SOURCE_DEM = None` (otomatis mendeteksi berkas provinsi Anda).
   * `BASIN_ARCHETYPE` (pilihan awal opsional dari [`configs/indonesia_basin_archetypes.yml`](../../configs/indonesia_basin_archetypes.yml): `steep_coastal_volcanic`, `large_intermontane_gorge`, `flat_alluvial_peat_delta`, `dense_urban_coastal_polder`, `small_island_or_semi_arid`).
   * `DAS_OVERRIDES_YML = "configs/das_overrides_<provinsi>.yml"`.
   * **Parameter numerik yang dapat di-*fine-tune*:** `GRID_RES_M` (`80` cepat atau `40` ngarai/kota), `RIVER_DEPTH_TRUNK_M` (`0,80–3,00 m`), `RIVER_WIDTH_TRUNK_M` (`22,0–45,0 m`), `RIVER_MANNING_N` (`0,030–0,045`), `GORGE_BREACH_MAX_M` (`0,0–10,0 m`), `COASTAL_MHHW_M` (`0,00–2,50 m`), `RAINFALL_ARF` (`0,75–1,00`), `CN_AMC_LEVEL` (`None` otomatis atau `1,0–3,0`), `KS_RECOVERY_MMHR` (`0,0–1,5 mm/jam`), `MAX_WSE_JUMP_M` (`0,50–1,00 m`).
   * **Parameter standar nasional terkunci (jangan diubah):** `RECESSION_HOURS = 72` (hujan `24 jam` + surut **`72 jam`** = total `96 jam`), `INFILTRATION_MODE = 'cnb'`, `MIN_FLOOD_DEPTH_M = 0.15`, `FREEBOARD_M = 0.0`, `ISLAND_MMU_HA = 1.00`, `HOLE_MMU_HA = 1.00`, `MIN_HOLE_HA = 0.09`, *safe zero-extrapolation river burning* (selalu aktif), dan *downscaling* permukaan tanah asli (selalu aktif).
4. **Jalankan seluruh cell berurutan:**
   * **Cell 04:** Menampilkan ringkasan parameter numerik final untuk tiap DAS.
   * **Cell 06 (Build):** Mengekstraksi DEM `10 m` via `WarpedVRT`, menerapkan *safe river burning* + *gorge breaching*, memotong inti danau kaldera (`>= 5 km²`), memasang *outflow* berarah DEM (`msk=3`), serta QA kekasaran dan batas domain.
   * **Cell 08 (Forcing):** Menulis `precip_2d.nc` (`24 jam` hujan + **`72 jam` surut standar** + perbaikan otomatis tepi pesisir CHIRPS), menerapkan infiltrasi `CNB` (`smax/seff/ks`), dan pasang surut MHHW lokal.
   * **Cell 10 (Solve):** Menjalankan `bin/sfincs.exe`.
   * **Cell 12 (Post-Process & QA):** Melakukan *downscaling* `zsmax` ke elevasi tanah **asli tak terpotong** (`dem_chip.tif`), menyaring kedalaman `< 0,15 m`, filter lereng (`5°/8°/15°`), MMU `1,00 ha`, klasifikasi **Kelas Bahaya Banjir** + FHI kontinu + `.qml`, serta menulis `qa_report.json`, `tuning_parameters.json`, dan `survey_validation.json`.

### Panduan Cepat Fine-Tuning Pasca-Validasi

| Gejala pada `qa_report.json` / Survei QField | Parameter Angka yang Disesuaikan di `das_overrides_<provinsi>.yml` |
| :--- | :--- |
| Genangan ekstrem `>5–15 m` terjebak di lembah/ngarai curam | Naikkan **`gorge_breach_max_m`** (`4.0–10.0 m`), **`river_depth_trunk_m`** (`1.50–2.20 m`), turunkan **`river_manning_n`** (`0.035`), pakai **`grid_res_m: 40`** |
| Penyempitan ngarai/kanal perkotaan di grid `80 m` | Gunakan **`grid_res_m: 40`** dan **`max_wse_jump_m: 0.50–0.75`** |
| Dataran pesisir kurang tergenang saat pasang | Sesuaikan **`coastal_mhhw_m`** dengan data pasut Pushidrosal lokal (`0.60–2.50 m`; isi `0.00` untuk DAS pedalaman) |
| Over-prediksi volume pada DAS `>500 km²` (hujan IDF titik) | Turunkan **`rainfall_arf`** (`0.85–0.92`) atau turunkan **`cn_amc_level`** (`2.5` / `2.0`) |
| Over-prediksi pada pulau karst atau badai multi-hari | Set **`cn_amc_level: 2.0`** dan **`ks_recovery_mmhr: 0.5–1.5`** |

---

## Tahap 4: Produksi Massal & Penggabungan Mulus Per Kabupaten/Kota

### A. Produksi Massal Per DAS (Seluruh 6 Kala Ulang)
* **Untuk Sumatera Barat:** Buka 17 notebook siap pakai di `notebook/sumbar2026/` (`01_DAS_101_Agam.ipynb` hingga `01_DAS_114_Pesisir_Selatan.ipynb`). Seluruhnya sudah memuat parameter numerik final (termasuk 5 klaster P2 yang diperbaiki: `DAS_103`, `104`, `107`, `110`, `112`), `RECESSION_HOURS = 72`, dan `SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]`.
* **Untuk provinsi baru:** Gandakan `notebook/master/01_sfincs_flood_hazard_run.ipynb` per klaster DAS (atau isi daftar `SELECTED_CLUSTERS`), atur `SELECTED_RPS = ["rp2", "rp5", "rp10", "rp25", "rp50", "rp100"]`, lalu klik **Run All**.

### B. Tahap Akhir — Penggabungan Mulus Per Kabupaten/Kota (`1:25.000`, `10 m`)
1. Buka [`notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb`](../../notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb).
2. Pilih `RUN_MODE` (`"single"`, `"batch"`, atau `"all"`) dan kala ulang sasaran.
3. Modul `scripts/mosaic_kabkot_seamless.py` menyatukan batas antar-DAS secara mulus, memotong rapi sesuai batas administrasi Kabupaten/Kota, dan menyimpan produk akhir di `outputs/Kabupaten_Kota/<KabKot>/<rp>/`.

### C. Opsional — Provinsi Terpadu (`1:250.000`, `30 m`) & Hindcast Kejadian Historis
* **Provinsi (`1:250.000`, `30 m`, MMU `1,56 ha`):** Jalankan [`notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb`](../../notebook/master/02_sfincs_flood_hazard_sumbar_all.ipynb) (`240 m` untuk RAM 8–16 GB, atau `120 m` untuk RAM 16–32 GB, *recession* standar `72 jam`).
* **Rekonstruksi Kejadian Historis (mis. Siklon Senyar):** Siapkan hujan per jam di [`00_senyar_rainfall_data_preparation.ipynb`](../../notebook/master/00_senyar_rainfall_data_preparation.ipynb), lalu jalankan [`01_sfincs_flood_hazard_SiklonSenyar.ipynb`](../../notebook/master/01_sfincs_flood_hazard_SiklonSenyar.ipynb).
* **QC Survei Lapangan QField:** Bersihkan data *High-Water Mark* QField melalui [`00b_qfield_survey_qc.ipynb`](../../notebook/master/00b_qfield_survey_qc.ipynb).

---

## Tahap 5: Pemeriksaan Output & Pembersihan Penyimpanan

Setiap klaster menghasilkan folder audit lengkap di `outputs/{das_id}/{rp}/`:

```text
outputs/DAS_104/rp100/
├── DAS104_RP100_Flood_Depth.tif            # Kedalaman banjir 10 m fisik (elevasi tanah asli)
├── DAS104_RP100_Flood_Depth_raw.tif        # Kedalaman mentah sebelum filter MMU/lereng
├── DAS104_RP100_FloodHazard_Index.tif      # Indeks Bahaya Banjir kontinu (0,0–1,0) + .qml
├── DAS104_RP100_FloodHazard_Classes.tif    # Kelas Bahaya Banjir (1: Rendah, 2: Sedang, 3: Tinggi) + .qml
├── qa_report.json                          # Audit QA otomatis (kekasaran, batas, waktu puncak, volume)
├── tuning_parameters.json                  # Rekam jejak parameter numerik yang dipakai
└── survey_validation.json                  # Validasi lapangan QField (jika tersedia)
```

Buka GeoTIFF di **QGIS** — file `.qml` otomatis menampilkan warna standar Kelas Bahaya Banjir (**Hijau `#34A853`** Rendah `0,15–0,76 m`, **Kuning `#FBBC05`** Sedang `0,76–1,50 m`, **Merah `#EA4335`** Tinggi `> 1,50 m`). Untuk membersihkan *cache* sementara pasca-produksi:

```powershell
.\.venv\Scripts\python.exe scripts/clean_storage.py --include-temp-chips --include-user-temp
```
