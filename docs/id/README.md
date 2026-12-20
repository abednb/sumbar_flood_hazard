# Indeks Dokumentasi Teknis — Pipeline Pemodelan Bahaya Banjir Indonesia (HydroMT-SFINCS v2.3)

> **Versi Bahasa:** Bahasa Indonesia (Standar Pedoman Teknis Pemerintahan) | [English Documentation](../README.md)

Selamat datang di pusat dokumentasi teknis **Pipeline Pemodelan Bahaya Banjir Hidrodinamika 2D Nasional Portabel** berbasis **Deltares SFINCS** (*Super-Fast INundation of CoastS*, v2.4.0 *Galibier Release*) dan **HydroMT-SFINCS `1.2.2`** pada Python *virtual environment* terpadu (`.venv` berbasis `uv`).

Dikembangkan dan divalidasi pada **17 klaster DAS Provinsi Sumatera Barat** (`DAS_101`–`DAS_114`, termasuk Mentawai `DAS_108_A`–`D`) untuk 6 kala ulang (`RP2`–`RP100`), repositori ini disiapkan agar rekan tim dapat langsung melanjutkannya untuk pemetaan bahaya banjir **per Kabupaten/Kota (`1:25.000`, output `10 m`)** maupun **Provinsi (`1:250.000`, output `30 m`)** di seluruh **38 provinsi Indonesia** (`EPSG:32646`–`32754`).

---

## Daftar Dokumen dan Navigasi

| Dokumen | Sasaran Pengguna | Ruang Lingkup dan Isi |
| :--- | :--- | :--- |
| [**`PANDUAN_INSTALASI_WINDOWS.md`**](PANDUAN_INSTALASI_WINDOWS.md) | Anggota Tim Baru, Analis GIS | **Panduan instalasi 6 langkah pada Windows** untuk memasang `.venv` (`uv sync --extra dev`), mendaftarkan *kernel* `HydroMT-SFINCS`, membuka blokir *binary* Windows 11, dan menjalankan verifikasi `pytest`. |
| [**`TUTORIAL.md`**](TUTORIAL.md) | Geospatial Modeler, Hidrolog | **Petunjuk teknis operasional & serah-terima provinsi baru**: penyiapan data provinsi baru (`00_data_preparation.ipynb`), *fine-tuning* murni numerik (`01_sfincs_flood_hazard_run.ipynb`), penggabungan mulus per Kabupaten/Kota (`03_KabupatenKota_seamless_flood_hazard.ipynb`), pemodelan provinsi (`02_*`), QA/QC, dan pembersihan *cache*. |
| [**`PIPELINE.md`**](PIPELINE.md) | Peneliti, Ahli Hidraulika, Penelaah Teknis | **Referensi formulasi matematis dan arsitektur hidrodinamika (v2.3)**: persamaan air dangkal 2D, *safe zero-extrapolation river burning* & *gorge breaching*, *downscaling* pada elevasi permukaan asli tak terpotong, *recession* standar `72 jam`, infiltrasi `CNB`, profil MMU resmi, klasifikasi Kelas Bahaya Banjir, dan daftar pustaka ilmiah terpilih. |
| [**`SPESIFIKASI_DATA_BWS.md`**](SPESIFIKASI_DATA_BWS.md) | BWS, Kementerian PUPR, Surveyor Lapangan | **Spesifikasi baku data BWS** untuk integrasi tanggul sungai (`tanggul_sungai.gpkg`), pos duga air otomatis AWLR (`pos_awlr.gpkg`), dan hidrograf debit hulu (`debit_inflow.csv`). |

---

## Ringkasan Metodologi: Standar Nasional Terpadu v2.3

* **Portabilitas Auto-UTM & Unified Core (`scripts/flood_core.py`):** Menggunakan *native binary* Windows 64-bit SFINCS v2.4.0 (`bin/sfincs.exe`) dengan deteksi zona UTM otomatis di seluruh Indonesia (`EPSG:32646`–`32754`) dan satu *engine* fisika serta *post-processing* terpadu antara pemodelan per DAS (`10 m`) dan Provinsi (`30 m`).
* **Safe Zero-Extrapolation River Burning & Downscaling Permukaan Asli:** Mengganti *bug* ekstrapolasi parit dalam pada `hydromt_sfincs 1.2.2` dengan *river burning* berbatas aman + *gorge breaching* opsional (`GORGE_BREACH_MAX_M`), sedangkan *downscaling* kedalaman `10 m` tetap mengacu pada elevasi permukaan tanah asli (`dem_chip.tif`) sehingga kedalaman galian alur tidak menambah kedalaman banjir semu.
* **Fine-Tuning 100% Angka Fisik (`scripts/tuning_config.py`):** Tanpa saklar `True/False` yang membingungkan. Rekan tim cukup mengatur angka fisik bersatuan (`GRID_RES_M`, `RIVER_DEPTH_TRUNK_M`, `RIVER_WIDTH_TRUNK_M`, `RIVER_MANNING_N`, `GORGE_BREACH_MAX_M`, `COASTAL_MHHW_M`, `RAINFALL_ARF`, `CN_AMC_LEVEL`, `KS_RECOVERY_MMHR`, `MAX_WSE_JUMP_M`) melalui `configs/indonesia_basin_archetypes.yml` dan `configs/das_overrides_<provinsi>.yml`.
* **Recession Terstandar `72 Jam`, Infiltrasi `CNB`, & Pasang Surut MHHW:** Setiap simulasi hujan rancangan (`24 jam`) maupun kejadian historis (`00_senyar_rainfall_data_preparation.ipynb` → `01_sfincs_flood_hazard_SiklonSenyar.ipynb`) menggunakan durasi surut standar terkunci **`72 jam`** (total `96 jam` untuk hujan 24 jam), perbaikan otomatis tepi pesisir CHIRPS, infiltrasi `CNB` tunggal (`USDA-NRCS NEH Part 630`; `SNI 2415:2016`), dan pasang surut MHHW lokal Pushidrosal.
* **Post-Processing Hidrostatis Ketat & MMU Resmi Indonesia:** *Cliff-guarded bilinear downscaling*, ambang minimum kedalaman banjir `0,15 m` (`15 cm`; `Wing et al., 2018`; `Permen PUPR No. 12/PRT/M/2014`), `freeboard_m = 0,0 m`, filter lereng 3 tingkat (`5°/8°/15°`, `Van Zuidam, 1985`, koridor sungai RBI dilindungi), profil MMU resmi terpisah (`1,00 ha` untuk output Kabupaten `1:25.000` sesuai `SNI 6502.3:2010` vs. `1,56 ha` untuk Provinsi `1:250.000` sesuai `SNI 6502.4:2010`, dengan batas *pinhole* sub-DEM `0,09 ha` per `Hawker et al., 2022` & `Peraturan BIG No. 18/2021`), klasifikasi Kelas Bahaya Banjir, serta *mosaic* mulus per Kabupaten/Kota (`scripts/mosaic_kabkot_seamless.py`).

---

Untuk memulai instalasi pada komputer Windows baru, lanjutkan langsung ke [**`PANDUAN_INSTALASI_WINDOWS.md`**](PANDUAN_INSTALASI_WINDOWS.md).
