"""
tests/test_model_evaluation.py
==============================
Unit and end-to-end synthetic tests for `scripts/model_evaluation.py`.
Verifies Wilson CI math, flood hazard class thresholds, north-up & south-up raster sampling,
QField v2/v3 schema compatibility (including plinth adjustment & flood_frequency),
field-only evaluation without event hindcasts, and full report package export.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import Point, Polygon

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import model_evaluation as me


def test_wilson_ci_bounds_and_edge_cases():
    assert me.wilson_ci(0, 0) == (None, None)
    lo0, hi0 = me.wilson_ci(0, 20)
    assert lo0 == 0.0 and 0.10 < hi0 < 0.25
    lo1, hi1 = me.wilson_ci(20, 20)
    assert 0.75 < lo1 < 0.90 and hi1 == 1.0
    lo, hi = me.wilson_ci(17, 20)
    assert 0.60 < lo < 0.85 < hi < 0.98


def test_bnpb_class_from_depth_thresholds():
    depths = np.array([np.nan, 0.0, 0.149, 0.15, 0.759, 0.76, 1.50, 1.501, 4.0])
    expected = np.array([0, 0, 0, 1, 1, 2, 2, 3, 3])
    np.testing.assert_array_equal(me.bnpb_class_from_depth(depths, hmin=0.15), expected)


def _write_test_tif(path: Path, arr: np.ndarray, origin_x: float, origin_y: float, res: float = 10.0, south_up: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if south_up:
        # Row 0 is southern edge, dy > 0 (like raw SFINCS NetCDF -> GeoTIFF exports)
        transform = rasterio.Affine(res, 0.0, origin_x, 0.0, res, origin_y)
    else:
        transform = from_origin(origin_x, origin_y, res, res)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=arr.shape[0],
        width=arr.shape[1],
        count=1,
        dtype="float32",
        crs="EPSG:32747",
        transform=transform,
        nodata=np.nan,
    ) as dst:
        dst.write(arr.astype("float32"), 1)
        dst.update_tags(mmu_scale="1:50000", mmu_standard="SNI 6502.3:2010 & Peraturan BIG No. 18/2021 (1.00 ha MMU)", unified_engine="v2.2")


def test_field_only_evaluation_and_export_with_v3_fields_and_south_up_raster(tmp_path: Path):
    # Create synthetic Kab/Kota directory with 2 districts:
    #   Kab_Alpha (north-up raster with wet floodplain band)
    #   Kab_Beta  (south-up raster, 0 survey points -> tests Tier C / No Survey Data)
    kab_root = tmp_path / "outputs" / "Kabupaten_Kota"
    das_root = tmp_path / "outputs"

    arr_alpha = np.full((30, 30), np.nan, dtype=np.float32)
    # Rows 10..19, Cols 10..19 flooded to 1.20 m (Sedang); Rows 5..9, Cols 5..9 flooded to 2.00 m (Tinggi)
    arr_alpha[10:20, 10:20] = 1.20
    arr_alpha[5:10, 5:10] = 2.00
    # Origin: x=600000, top y=9900300 -> x in [600000, 600300], y in [9900000, 9900300]
    _write_test_tif(kab_root / "Kab_Alpha" / "rp100" / "Kab_Alpha_RP100_Flood_Depth.tif", arr_alpha, 600000.0, 9900300.0, res=10.0, south_up=False)

    # South-up raster for Kab_Beta east of Kab_Alpha
    arr_beta = np.full((20, 20), np.nan, dtype=np.float32)
    arr_beta[5:15, 5:15] = 0.60
    _write_test_tif(kab_root / "Kab_Beta" / "rp100" / "Kab_Beta_RP100_Flood_Depth.tif", arr_beta, 601000.0, 9900000.0, res=10.0, south_up=True)

    # Write minimal seam_qa.json and DAS qa_report.json
    (kab_root / "Kab_Alpha" / "rp100" / "seam_qa.json").write_text(
        json.dumps(
            {
                "mode": "physics_anchored",
                "source_das_clusters": [{"das_id": "DAS_901", "area_in_kab_ha": 1000.0, "pct_in_kab": 100.0}],
                "hazard_summary": {
                    "kabupaten_area_ha": 1000.0,
                    "total_flooded_ha": 150.0,
                    "flooded_pct_of_kab": 15.0,
                    "rendah_ha": 50.0,
                    "sedang_ha": 60.0,
                    "tinggi_ha": 40.0,
                },
            }
        ),
        encoding="utf-8",
    )
    (das_root / "DAS_901" / "rp100").mkdir(parents=True, exist_ok=True)
    (das_root / "DAS_901" / "rp100" / "qa_report.json").write_text(
        json.dumps(
            {
                "all_passed": True,
                "roughness_qa": {"passed": True, "unique_values_count": 12},
                "boundary_qa": {"passed": True, "active_cells_msk1": 5000, "outflow_cells_msk3": 20, "waterlevel_cells_msk2": 0},
                "peak_timing_qa": {"passed": True, "late_peaking_pct": 0.2},
                "volume_balance_qa": {"storage_method": "subgrid_hypsometric", "estimated_rain_volume_m3": 1e7, "final_storage_volume_m3": 2e6, "storage_fraction_of_rain": 0.2},
            }
        ),
        encoding="utf-8",
    )

    # Boundary polygons
    bnd_gdf = gpd.GeoDataFrame(
        {
            "WADMKK": ["Kab Alpha", "Kab Beta"],
            "geometry": [
                Polygon([(600000, 9900000), (600300, 9900000), (600300, 9900300), (600000, 9900300)]),
                Polygon([(601000, 9900000), (601200, 9900000), (601200, 9900200), (601000, 9900200)]),
            ],
        },
        crs="EPSG:32747",
    )
    bnd_gpkg = tmp_path / "boundary_kabkot.gpkg"
    bnd_gdf.to_file(bnd_gpkg, driver="GPKG")

    # Synthetic QField v3 survey points in EPSG:32747 -> convert to EPSG:4326
    # Pt 1: Exact hit inside 1.20m patch (row 15, col 15 -> x=600155, y=9900145), indoor 60cm + 40cm plinth = 1.00m
    # Pt 2: Near-miss 20m outside 1.20m patch (row 15, col 8 -> x=600085, y=9900145) -> exact 0m miss, 30m hit!
    # Pt 3: Bandang/Galodo miss (far corner row 27, col 27 -> x=600275, y=9900025)
    # Pt 4: Dry control truly dry (row 25, col 25 -> x=600255, y=9900045)
    # Pt 5: Dry control inside 2.00m Tinggi patch (row 7, col 7 -> x=600075, y=9900225) -> anomalous >1.50m
    pts_utm = gpd.GeoDataFrame(
        {
            "point_uid": ["T-01", "T-02", "T-03", "T-04", "T-05"],
            "kab_kota": ["Kab Alpha"] * 5,
            "flood_status": ["Pernah Banjir", "Pernah Banjir", "Pernah Banjir", "Terkonfirmasi Tidak Pernah Banjir", "Terkonfirmasi Tidak Pernah Banjir"],
            "flood_frequency": ["Menengah (3-10 thn)", "Tahunan (1-2 thn)", "Ekstrem (>30 thn)", "Tidak Pernah (>=20 thn)", "Tidak Pernah (>=20 thn)"],
            "flow_source": [
                "Luapan Air Sungai (Fluvial)",
                "Luapan Air Sungai (Fluvial)",
                "Bandang (Flash)",
                None,
                None,
            ],
            "hwm_type": [
                "Bekas sedimen/lumpur pada dinding",
                "Hanya sebatas ingatan Informan",
                "Sebagian besar bangunan hancur",
                None,
                None,
            ],
            "water_depth_cm": [60.0, 50.0, 400.0, 0.0, 0.0],
            "depth_reference": ["Lantai dalam rumah", "Permukaan tanah", "Permukaan tanah", None, None],
            "plinth_cm": [40.0, 0.0, 0.0, 0.0, 0.0],
            "geometry": [
                Point(600155, 9900145),
                Point(600085, 9900145),
                Point(600275, 9900025),
                Point(600255, 9900045),
                Point(600075, 9900225),
            ],
        },
        crs="EPSG:32747",
    ).to_crs("EPSG:4326")
    survey_pq = tmp_path / "survey.parquet"
    pts_utm.to_parquet(survey_pq, index=False)

    res = me.run_full_model_evaluation(
        project_region="Test_Province",
        scenario="rp100",
        eval_scope="kabkot",
        outputs_root=das_root,
        kabkot_root=kab_root,
        survey_path=survey_pq,
        boundary_gpkg=bnd_gpkg,
        event_hindcast_root=None,
    )

    # Check plinth adjustment on T-01: 60 cm + 40 cm = 1.00 m
    agdf = res["audited_gdf"]
    assert pytest.approx(float(agdf.loc[agdf["point_uid"] == "T-01", "obs_depth_m"].iloc[0]), abs=1e-4) == 1.0

    # Check multi-scale POD on in-scope fluvial: 1/2 (50%) at 0m, 2/2 (100%) at 30m!
    in_p1 = res["strata_results"]["in_scope_qc_ok"]["pillar1_extent"]
    assert in_p1["scale_0m"]["hits"] == 1 and in_p1["scale_0m"]["pod_pct"] == 50.0
    assert in_p1["scale_30m"]["hits"] == 2 and in_p1["scale_30m"]["pod_pct"] == 100.0

    # Check Bandang/Galodo completely excluded from accuracy strata (strictly fluvial-only evaluation)
    assert "bandang_galodo_advisory" not in res["strata_results"]
    assert "bandang_galodo_advisory" not in set(res["stratum_df"]["stratum_key"])
    assert res["strata_results"]["fluvial_qc_ok"]["n_wet"] == 2
    assert res["metadata_summary"]["survey_audit"]["non_fluvial_points_excluded"] == 1

    # Check QField v3 flood_frequency proxy parsed automatically
    freq_proxy = res["strata_results"]["in_scope_qc_ok"]["pillar2_hazard_and_depth"]["return_period_frequency_proxy"]
    assert freq_proxy is not None and "Tahunan (1-2 thn)" in freq_proxy

    # Check anomalous dry point (>1.50m) counted
    p3 = res["strata_results"]["in_scope_qc_ok"]["pillar3_dry_control"]
    assert p3["tn_0m"] == 1 and p3["fp_0m"] == 1 and p3["anomalous_dry_depth_gt150cm"] == 1

    # Check Kab_Beta included with 0 points as Tier C
    beta_row = res["unit_df"][res["unit_df"]["unit_id"] == "Kab_Beta"].iloc[0]
    assert beta_row["sample_adequacy"] == "No Survey Data"
    assert "Tier C" in beta_row["confidence_tier"]

    # Export full report package & verify all artifacts exist and parse cleanly
    out_dir = tmp_path / "eval_out"
    artifacts = me.export_evaluation_package(res, out_dir, generate_figures=True)
    for key in [
        "metadata_quality_summary_json",
        "evaluation_report_md",
        "evaluation_by_stratum_csv",
        "evaluation_by_unit_csv",
        "evaluation_points_parquet",
        "evaluation_points_gpkg",
        "fig01_multiscale_pod",
        "fig02_per_unit_forest",
        "fig03_bnpb_depth",
        "fig04_physics_qa",
    ]:
        assert key in artifacts and Path(artifacts[key]).exists(), f"Missing artifact: {key}"

    parsed_json = json.loads(Path(artifacts["metadata_quality_summary_json"]).read_text(encoding="utf-8"))
    assert "data_quality_iso19157" in parsed_json
    assert len(parsed_json["map_quality_card"]["id"]) >= 4
    md_text = Path(artifacts["evaluation_report_md"]).read_text(encoding="utf-8")
    assert "DQ_ThematicClassificationCorrectness" in md_text
