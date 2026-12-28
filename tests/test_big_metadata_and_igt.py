"""
test_big_metadata_and_igt.py
============================
Automated verification suite for:
  - configs/metadata_big_walidata.yml (SSOT config & 1:25,000 official scale)
  - scripts/big_metadata_generator.py (1 XML per Kab/Kot covering all 3 layers,
    SNI 8843-1:2019 / ISO 19115-2 / ISO 19115-3 / ISO 19157-2 + STAC Item)
  - scripts/generate_sdg_docx.py (Kepdeputi IIG BIG No. 4/2025 12-chapter .docx)
  - scripts/igt_governance.py (IGT final product folder governance + placeholders)
"""

from __future__ import annotations

import json
from pathlib import Path
from xml.etree import ElementTree as ET

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from docx import Document
from rasterio.transform import from_origin
from shapely.geometry import box

from scripts.big_metadata_generator import (
    NS,
    build_iso19115_3_xml,
    load_metadata_config,
    validate_iso19115_3_xml,
)
from scripts.generate_sdg_docx import generate_sdg_docx
from scripts.igt_governance import run_igt_governance_pipeline


def _make_dummy_cog(path: Path, dtype: str, values: np.ndarray, nodata: float | int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    transform = from_origin(600000.0, 9980000.0, 10.0, 10.0)
    profile = {
        "driver": "GTiff",
        "height": values.shape[0],
        "width": values.shape[1],
        "count": 1,
        "dtype": dtype,
        "crs": "EPSG:32747",
        "transform": transform,
        "nodata": nodata,
        "compress": "lzw",
        "tiled": True,
        "blockxsize": 16,
        "blockysize": 16,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)
        dst.build_overviews([2], rasterio.enums.Resampling.nearest)
        dst.update_tags(
            kabupaten_kota="Agam",
            scenario="RP100",
            mmu_scale="1:50000",
            source_das_clusters="DAS_101(60.0%), DAS_104(40.0%)",
        )


def test_config_official_scale_is_25000():
    cfg = load_metadata_config("configs/metadata_big_walidata.yml")
    assert cfg["product"]["official_scale_denominator"] == 25000
    assert cfg["product"]["official_scale_label"] == "1:25.000"
    assert len(cfg["package_layers"]) == 3
    assert "[ISI MANUAL:" in cfg["parties"]["walidata_custodian"]["unit_kerja"]
    assert "[ISI MANUAL:" in cfg["parties"]["produsen_originator"]["unit_kerja"]
    # Verify formal Top-2 V&V ISO 19157 evaluation standard exists in SSOT YAML
    vv = cfg["evaluation_standard_vv"]
    assert vv["method_1_external_validation"]["thresholds"]["pod_30m_tier_a_pct"] == 70.0
    assert vv["method_1_external_validation"]["thresholds"]["bnpb_envelope_pass_pct"] == 80.0
    assert vv["method_2_internal_verification"]["thresholds"]["max_late_peaking_pct"] == 1.0
    assert vv["method_2_internal_verification"]["thresholds"]["target_storage_fraction_pct"] == 40.0
    assert "Depth RMSE" in vv["excluded_metrics_rationale_id"]


def test_end_to_end_igt_governance_xml_stac_and_docx(tmp_path: Path):
    # 1. Create miniature boundary_kabkot.gpkg with 1 ready Kab/Kot + 1 pending placeholder Kab/Kot
    bnd_path = tmp_path / "boundary_kabkot.gpkg"
    gdf = gpd.GeoDataFrame(
        [
            {
                "WADMKK": "Agam",
                "WADMPR": "Sumatera Barat",
                "KDPKAB": "13.06",
                "KDPPUM": "13",
                "FCODE": "BA03050040",
                "METADATA": "TASWIL5000020230907KABKOTA",
                "LUASWH": 2226.27,
                "TIPADM": 4,
                "geometry": box(600000, 9979680, 600320, 9980000),
            },
            {
                "WADMKK": "Dharmasraya",
                "WADMPR": "Sumatera Barat",
                "KDPKAB": "13.10",
                "KDPPUM": "13",
                "FCODE": "BA03050040",
                "METADATA": "TASWIL5000020230907KABKOTA",
                "LUASWH": 2920.92,
                "TIPADM": 4,
                "geometry": box(650000, 9879680, 650320, 9880000),
            },
        ],
        crs="EPSG:32747",
    )
    gdf.to_file(bnd_path, driver="GPKG")

    # 2. Populate all 3 raster layers + QML + seam_qa + naive_baseline (to ensure naive is NOT copied)
    kab_root = tmp_path / "outputs" / "Kabupaten_Kota"
    agam_dir = kab_root / "Agam" / "rp100"
    depth_arr = np.full((32, 32), np.nan, dtype=np.float32)
    depth_arr[4:16, 4:16] = 1.25
    cls_arr = np.zeros((32, 32), dtype=np.uint8)
    cls_arr[4:16, 4:16] = 2
    idx_arr = np.full((32, 32), np.nan, dtype=np.float32)
    idx_arr[4:16, 4:16] = 0.55

    _make_dummy_cog(agam_dir / "Agam_RP100_Flood_Depth.tif", "float32", depth_arr, np.nan)
    _make_dummy_cog(agam_dir / "Agam_RP100_FloodHazard_Classes.tif", "uint8", cls_arr, 0)
    _make_dummy_cog(agam_dir / "Agam_RP100_FloodHazard_Index.tif", "float32", idx_arr, np.nan)
    (agam_dir / "Agam_RP100_Flood_Depth_naive_baseline.tif").write_text("engineering artifact")
    (agam_dir / "Agam_RP100_FloodHazard_Classes.qml").write_text("<qgis/>", encoding="utf-8")
    (agam_dir / "Agam_RP100_FloodHazard_Index.qml").write_text("<qgis/>", encoding="utf-8")
    (agam_dir / "seam_qa.json").write_text(
        json.dumps({
            "kabupaten_kota": "Agam",
            "mode": "physics_anchored",
            "cutoff_reduction_pct": 92.5,
            "before_seam_jump_median_m": 0.40,
            "after_seam_jump_median_m": 0.04,
            "interior_median_abs_diff_m": 0.0,
            "source_das_clusters": [
                {"das_id": "DAS_101", "area_in_kab_ha": 60000.0, "pct_in_kab": 60.0},
            ],
            "hazard_summary": {
                "total_flooded_ha": 1000.0,
                "flooded_pct_of_kab": 10.0,
                "rendah_ha": 400.0,
                "sedang_ha": 350.0,
                "tinggi_ha": 250.0,
            },
        }),
        encoding="utf-8",
    )

    # Per-DAS QA report
    das_qa_dir = tmp_path / "outputs" / "DAS_101" / "rp100"
    das_qa_dir.mkdir(parents=True)
    (das_qa_dir / "qa_report.json").write_text(
        json.dumps({
            "all_passed": True,
            "roughness_qa": {"passed": True},
            "boundary_qa": {"passed": True},
            "peak_timing_qa": {"passed": True, "late_peaking_pct": 0.12},
            "volume_balance_qa": {"storage_fraction_of_rain": 0.28},
        }),
        encoding="utf-8",
    )

    # 3. Run full governance pipeline
    deliv_root = tmp_path / "deliverables" / "IGT_Test_25K"
    res = run_igt_governance_pipeline(
        config_path="configs/metadata_big_walidata.yml",
        boundary_gpkg=bnd_path,
        kabkot_outputs_root=kab_root,
        das_outputs_root=tmp_path / "outputs",
        deliverables_root=deliv_root,
        scenario="rp100",
        eval_report_dir=None,
        stage_mode="copy",
        mirror_xml_to_outputs=True,
        generate_stac=True,
        generate_sdg_word=True,
        create_zip_bundles=False,
    )

    # Verify summary counts (1 ready + 1 pending placeholder)
    assert res["summary_counts"]["total_kabkot"] == 2
    assert res["summary_counts"]["ready_for_publish"] == 1
    assert res["summary_counts"]["pending_mosaic_placeholder"] == 1
    assert res["summary_counts"]["xml_valid_count"] == 1

    # Verify clean separation: naive_baseline MUST NOT be inside governed data/
    staged_data_dir = deliv_root / "03_Data_Raster_Kabupaten_Kota" / "1306_Agam" / "RP100" / "data"
    staged_names = sorted(p.name for p in staged_data_dir.iterdir())
    assert staged_names == [
        "Agam_RP100_FloodHazard_Classes.tif",
        "Agam_RP100_FloodHazard_Index.tif",
        "Agam_RP100_Flood_Depth.tif",
    ]

    # Verify ONE XML per package covers all 3 layers & passes SNI 8843-1:2019 checks
    xml_path = deliv_root / "03_Data_Raster_Kabupaten_Kota" / "1306_Agam" / "RP100" / "metadata" / "1306_Agam_RP100_Peta_Bahaya_Banjir_25K_Metadata.xml"
    assert xml_path.exists()
    assert (agam_dir / xml_path.name).exists()  # mirrored next to source outputs
    vrep = validate_iso19115_3_xml(xml_path)
    assert vrep["valid"] is True
    assert vrep["scale_denominator"] == 25000
    assert vrep["coverage_layers_documented"] == 3
    assert vrep["dq_reports_count"] == 7
    assert vrep["manual_placeholders_count"] > 0

    # Verify pending placeholder created cleanly for Dharmasraya
    pending_notice = deliv_root / "03_Data_Raster_Kabupaten_Kota" / "1310_Dharmasraya" / "RP100" / "data" / "README_PENDING_MOSAIC.txt"
    assert pending_notice.exists()

    # Verify STAC Catalog & Item exist
    assert Path(res["stac_catalog_path"]).exists()
    stac_item = deliv_root / "03_Data_Raster_Kabupaten_Kota" / "1306_Agam" / "RP100" / "metadata" / "1306_Agam_RP100_stac_item.json"
    assert stac_item.exists()

    # Verify SDG / SPD Word (.docx) follows Kepdeputi IIG BIG No. 4/2025 structure
    docx_path = Path(res["sdg_docx_path"])
    assert docx_path.exists()
    doc = Document(str(docx_path))
    full_text = "\n".join(p.text for p in doc.paragraphs)
    table_text = "\n".join(cell.text for tbl in doc.tables for row in tbl.rows for cell in row.cells)
    assert "BAB I. PENDAHULUAN" in full_text
    assert "BAB II. STANDAR DATA GEOSPASIAL" in full_text
    assert "1:25.000" in full_text
    assert "Tabel 1 – GAMBARAN UMUM" in full_text
    assert "Tabel 9a – DUA METODE EVALUASI MODEL BAKU" in full_text
    assert "Ketentuan Normatif Pengecualian Metrik" in table_text
    assert "Depth RMSE" in table_text
    assert "Tabel 12 – PENGIRIMAN DATA GEOSPASIAL" in full_text
    assert len(doc.tables) >= 15
