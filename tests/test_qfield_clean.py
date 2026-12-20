"""
Unit and data-integrity tests for scripts/clean_qfield_survey.py and the
QC-passed QField flood ground-truth outputs (`data/qfield_survey_qcpassed/`).
"""

import sqlite3
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from PIL import Image

from scripts.clean_qfield_survey import (
    ENRICHED_COLS,
    V2_CORE_COLS,
    copy_and_fix_photo_orientation,
    is_confirmed_dry,
    kab_slug,
    parse_duration_hours,
    read_photo_exif,
    standardize_interviewee,
    standardize_surveyor,
)

ROOT = Path(__file__).resolve().parent.parent
QCPASSED_DIR = ROOT / "data" / "qfield_survey_qcpassed"
MASTER_GPKG = ROOT / "data" / "survey_flood_ground_truth.gpkg"
MASTER_PARQUET = ROOT / "data" / "survey_flood_ground_truth.parquet"


def test_standardize_surveyor_cases_and_typos():
    flags = []
    assert standardize_surveyor("abed", None, flags) == "Abed"
    assert standardize_surveyor("abes", None, flags) == "Abed"
    assert standardize_surveyor(" Yusuf", None, flags) == "Yusuf"
    assert standardize_surveyor("Tanah datat", None, flags) == "Tim Tanah Datar"
    assert standardize_surveyor("Tqnah datar", None, flags) == "Tim Tanah Datar"
    assert standardize_surveyor("Tanah datar8", None, flags) == "Tim Tanah Datar"
    assert standardize_surveyor("Riza/payakumbu", None, flags) == "Riza / Payakumbuh"
    assert standardize_surveyor("Pasbar", None, flags) == "Tim Pasaman Barat"
    assert standardize_surveyor("Pas ar", None, flags) == "Tim Pasaman Barat"
    assert standardize_surveyor(None, "data — a3aba209d008", flags) == "Tim Padang Pariaman"


def test_parse_duration_hours_text_and_notes():
    flags = []
    assert parse_duration_hours("4 jam", None, flags)[0] == 4.0
    assert parse_duration_hours("2 hari", None, flags)[0] == 48.0
    assert parse_duration_hours("2-3hari", None, flags)[0] == 60.0
    assert parse_duration_hours("24 x 7", None, flags)[0] == 168.0
    assert parse_duration_hours("1-2minggu", None, flags)[0] == 252.0
    assert parse_duration_hours(None, "tergenang selama 2 hari saat senyar", flags)[0] == 48.0


def test_is_confirmed_dry_prevents_false_positives():
    assert is_confirmed_dry(0.0, None, "Tidak banjir") is True
    assert is_confirmed_dry(None, None, "belum pernah terjadi banjir di titik ini") is True
    assert is_confirmed_dry(None, None, "belum pernah terdampak banjir di titik ini") is True
    assert is_confirmed_dry(None, None, "Hanya debit air naik, tidak sampai meluap keluar dari sungai") is True
    assert (
        is_confirmed_dry(
            None,
            "Sebagian besar bangunan hancur",
            "Di titik ini belum pernah terjadi banjir sebelumnya. Tetapi ketika kejadian siklon senyar tergenang 2 hari",
        )
        is False
    )
    assert is_confirmed_dry(120.0, "Hanya sebatas ingatan Informan", "tidak membahayakan") is False


def test_standardize_interviewee_v1_and_v2():
    flags = []
    role, name, _ = standardize_interviewee(None, None, "Reinaldi / BPBD Lima Puluh Kota", flags)
    assert role == "Petugas Lapangan dari Instansi terkait"
    assert name == "Reinaldi (BPBD)"

    role2, name2, _ = standardize_interviewee(None, "-", None, flags)
    assert role2 is None and name2 is None

    role3, name3, _ = standardize_interviewee(None, "Kepala desa", None, flags)
    assert role3 == "Kepala Desa / Lurah" and name3 is None

    role4, name4, _ = standardize_interviewee(None, None, "Petugas BPBD", flags)
    assert role4 == "Petugas Lapangan dari Instansi terkait" and name4 == "BPBD"

    role5, name5, note5 = standardize_interviewee(None, None, "Petugas Desa", flags)
    assert role5 == "Petugas Lapangan dari Instansi terkait" and name5 is None and "Petugas Desa" in (note5 or "")

    role6, name6, _ = standardize_interviewee(None, None, "Warga", flags)
    assert role6 == "Penghuni atau Pemilik Bangunan" and name6 is None


def test_copy_and_fix_photo_orientation_transposes_and_resets_tag(tmp_path: Path):
    src = tmp_path / "rotated.jpg"
    dst = tmp_path / "fixed.jpg"
    im = Image.new("RGB", (400, 200), color=(20, 100, 200))
    exif = im.getexif()
    exif[274] = 6  # Rotate 90 CW -> should become 200x400 with orientation=1
    im.save(src, format="JPEG", exif=exif.tobytes())

    was_rot, orig_ori = copy_and_fix_photo_orientation(src, dst, fix_exif_orientation=True)
    assert was_rot is True
    assert orig_ori == 6
    out_info = read_photo_exif(dst)
    assert (out_info["width"], out_info["height"]) == (200, 400)
    assert out_info["orientation"] == 1


@pytest.mark.skipif(not QCPASSED_DIR.exists(), reason="QC-passed QField outputs not generated")
def test_qcpassed_outputs_schema_naming_photos_and_orientation():
    conn = sqlite3.connect(str(MASTER_GPKG))
    layers = [r[0] for r in conn.execute("SELECT table_name FROM gpkg_contents").fetchall()]
    conn.close()
    assert layers == ["flood_hwm_survey"]

    mg = gpd.read_file(MASTER_GPKG)
    assert list(mg.columns) == V2_CORE_COLS + ENRICHED_COLS + ["geometry"]
    assert mg.crs.to_epsg() == 4326
    assert mg["surveyor_id"].isna().sum() == 0
    assert "Perkebunan / Kabun Campuran" not in mg["land_cover_ground"].dropna().values
    assert "Eye-witness memory only" not in mg["hwm_type"].dropna().values
    assert "River Bank Overtopping (Fluvial)" not in mg["flow_source"].dropna().values
    assert "Dense Settlement / Paved Concrete" not in mg["land_cover_ground"].dropna().values

    if MASTER_PARQUET.exists():
        mp = gpd.read_parquet(MASTER_PARQUET)
        assert len(mp) == len(mg)
        assert list(mp.columns) == list(mg.columns)
        assert mp.crs.to_epsg() == 4326

    kab_dirs = sorted([d for d in QCPASSED_DIR.iterdir() if d.is_dir()])
    assert len(kab_dirs) >= 16
    sum_rows = 0
    for kdir in kab_dirs:
        slug = kdir.name
        gpkg = kdir / f"{slug}_Data.gpkg"
        photos_dir = kdir / f"{slug}_photos"
        assert gpkg.exists(), f"Missing {gpkg}"
        assert photos_dir.exists(), f"Missing {photos_dir}"

        kg = gpd.read_file(gpkg)
        sum_rows += len(kg)
        assert (kg["kab_kota"].map(kab_slug) == slug).all()
        for _, r in kg[kg["photo_status"] == "linked"].iterrows():
            p = kdir / str(r["photo_hwm"])
            assert p.exists(), f"Missing photo {p}"
            assert read_photo_exif(p)["orientation"] not in {2, 3, 4, 5, 6, 7, 8}

    assert sum_rows == len(mg)
