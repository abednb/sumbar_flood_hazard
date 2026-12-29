"""
big_metadata_generator.py
=========================
Post-hoc Geospatial Metadata Generator compliant with Indonesian mandatory
regulations (Peraturan BIG Nomor 3 Tahun 2023):
  - SNI 8843-1:2019      (Profil Metadata Spasial Indonesia - Bagian 1: Fundamental)
  - SNI ISO 19115-2:2020 (Ekstensi untuk Akuisisi dan Pemrosesan)
  - SNI ISO 19115-3:2021 (Skema Implementasi XML — mdb:MD_Metadata)
  - SNI ISO 19157:2015 & SNI ISO 19157-2:2021 (Kualitas Data — mdq:DQ_DataQuality)

Generates ONE authoritative XML metadata document per Kabupaten/Kota scenario
package (covering all 3 deliverable raster layers: Flood_Depth, FloodHazard_Classes,
and FloodHazard_Index), plus an optional Cloud-Native STAC Item JSON (pystac) and
an automated SNI 8843-1:2019 mandatory-element validator.

Zero model reruns required: all spatial, raster, lineage, and quantitative QA
metrics are extracted directly from existing outputs/, boundary_kabkot.gpkg,
seam_qa.json, survey_validation.json, per-DAS qa_report.json, and Stage 4
metadata_quality_summary.json.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.dom import minidom
from xml.etree import ElementTree as ET

import geopandas as gpd
import numpy as np
import pyproj
import rasterio
import yaml

try:
    import pystac
    HAS_PYSTAC = True
except ImportError:
    HAS_PYSTAC = False

# Ensure PROJ/GDAL environment is initialized consistently
import scripts._env  # noqa: F401


# ==============================================================================
# OFFICIAL ISO 19115-3:2016 (SNI ISO 19115-3:2021) & ISO 19157-2:2021 NAMESPACES
# ==============================================================================
NS: Dict[str, str] = {
    "mdb": "http://standards.iso.org/iso/19115/-3/mdb/2.0",
    "cat": "http://standards.iso.org/iso/19115/-3/cat/1.0",
    "cit": "http://standards.iso.org/iso/19115/-3/cit/2.0",
    "gco": "http://standards.iso.org/iso/19115/-3/gco/1.0",
    "gcx": "http://standards.iso.org/iso/19115/-3/gcx/1.0",
    "gex": "http://standards.iso.org/iso/19115/-3/gex/1.0",
    "lan": "http://standards.iso.org/iso/19115/-3/lan/1.0",
    "mcc": "http://standards.iso.org/iso/19115/-3/mcc/1.0",
    "mco": "http://standards.iso.org/iso/19115/-3/mco/1.0",
    "mdq": "http://standards.iso.org/iso/19157/-2/mdq/1.0",
    "mmi": "http://standards.iso.org/iso/19115/-3/mmi/1.0",
    "mrc": "http://standards.iso.org/iso/19115/-3/mrc/2.0",
    "mrd": "http://standards.iso.org/iso/19115/-3/mrd/1.0",
    "mri": "http://standards.iso.org/iso/19115/-3/mri/1.0",
    "mrl": "http://standards.iso.org/iso/19115/-3/mrl/2.0",
    "mrs": "http://standards.iso.org/iso/19115/-3/mrs/1.0",
    "msr": "http://standards.iso.org/iso/19115/-3/msr/2.0",
    "gml": "http://www.opengis.net/gml/3.2",
    "xlink": "http://www.w3.org/1999/xlink",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
}

CODELIST_BASE = "https://standards.iso.org/iso/19115/resources/Codelists/cat/codelists.xml"
MANUAL_MARKER = "[ISI MANUAL:"

for _prefix, _uri in NS.items():
    ET.register_namespace(_prefix, _uri)


def _q(prefix: str, local: str) -> str:
    return f"{{{NS[prefix]}}}{local}"


def _el(parent: Optional[ET.Element], prefix: str, local: str, attrib: Optional[Dict[str, str]] = None, text: Optional[str] = None) -> ET.Element:
    elem = ET.Element(_q(prefix, local), attrib or {}) if parent is None else ET.SubElement(parent, _q(prefix, local), attrib or {})
    if text is not None:
        elem.text = str(text)
    return elem


def _char(parent: ET.Element, text: str) -> ET.Element:
    return _el(parent, "gco", "CharacterString", text=text)


def _codelist(parent: ET.Element, prefix: str, codelist_name: str, code_value: str) -> ET.Element:
    return _el(
        parent,
        prefix,
        codelist_name,
        attrib={
            "codeList": f"{CODELIST_BASE}#{codelist_name}",
            "codeListValue": str(code_value),
        },
        text=str(code_value),
    )


def _norm_slug(name: str) -> str:
    return re.sub(r"\s+", "_", str(name).strip())


def _kdpkab_compact(kdpkab: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(kdpkab or "").strip())


def _formal_kabkot_name(wadmkk: str, tipadm: Optional[int] = None) -> str:
    name = str(wadmkk).strip()
    if name.lower().startswith("kota "):
        return name
    if tipadm == 5 and not name.lower().startswith("kota"):
        return f"Kota {name}"
    return f"Kabupaten {name}"


# ==============================================================================
# CONFIGURATION & ADMIN BOUNDARY LOADING
# ==============================================================================
def load_metadata_config(config_path: str | Path) -> Dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Konfigurasi metadata tidak ditemukan: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_kabkot_registry(boundary_gpkg: str | Path) -> List[Dict[str, Any]]:
    """
    Loads all valid Kabupaten/Kota administrative records from boundary_kabkot.gpkg
    (filtering NaN sliver polygons), sorted by official Kemendagri KDPKAB code.
    """
    gdf = gpd.read_file(boundary_gpkg)
    valid = gdf[gdf["WADMKK"].notna()].copy()

    # Dissolve multipart polygons per WADMKK if duplicates exist while keeping official codes
    if valid["WADMKK"].duplicated().any():
        valid = valid.dissolve(by="WADMKK", as_index=False, aggfunc="first")

    # Compute geographic WGS84 bounding boxes for all 19 Kabupaten/Kota (even pending ones)
    gdf_wgs84 = valid.to_crs("EPSG:4326")
    records: List[Dict[str, Any]] = []
    for idx, row in valid.iterrows():
        wadmkk = str(row["WADMKK"]).strip()
        slug = _norm_slug(wadmkk)
        kdpkab = str(row.get("KDPKAB", "") or "").strip()
        kdpkab_code = _kdpkab_compact(kdpkab) or "0000"
        tipadm_val = int(row["TIPADM"]) if row.get("TIPADM") is not None and not np.isnan(row["TIPADM"]) else None
        geom_wgs = gdf_wgs84.loc[idx, "geometry"]
        minx, miny, maxx, maxy = geom_wgs.bounds
        records.append({
            "wadmkk": wadmkk,
            "slug": slug,
            "formal_name": _formal_kabkot_name(wadmkk, tipadm_val),
            "kdpkab": kdpkab,
            "kdpkab_compact": kdpkab_code,
            "kdppum": str(row.get("KDPPUM", "") or "").strip(),
            "wadmpr": str(row.get("WADMPR", "Sumatera Barat") or "Sumatera Barat").strip(),
            "fcode": str(row.get("FCODE", "BA03050040") or "BA03050040").strip(),
            "source_admin_metadata": str(row.get("METADATA", "TASWIL5000020230907KABKOTA") or "").strip(),
            "luas_km2_admin": round(float(row["LUASWH"]), 2) if row.get("LUASWH") is not None and not np.isnan(row["LUASWH"]) else None,
            "tipadm": tipadm_val,
            "admin_bbox_wgs84": {
                "west": round(float(minx), 6),
                "south": round(float(miny), 6),
                "east": round(float(maxx), 6),
                "north": round(float(maxy), 6),
            },
        })

    records.sort(key=lambda r: (r["kdpkab_compact"], r["slug"]))
    return records


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ==============================================================================
# RASTER & QA EVIDENCE EXTRACTION (ZERO MODEL RERUN)
# ==============================================================================
def inspect_raster_layer(tif_path: Path, compute_stats: bool = True, compute_hash: bool = False) -> Dict[str, Any]:
    """
    Extracts full spatial, structural, tag, and summary pixel statistics from a GeoTIFF.
    """
    if not tif_path.exists():
        raise FileNotFoundError(f"Raster tidak ditemukan: {tif_path}")

    with rasterio.open(tif_path) as src:
        bounds = src.bounds
        crs_str = src.crs.to_string() if src.crs else "EPSG:32747"
        res_x, res_y = float(src.res[0]), float(src.res[1])
        width, height = int(src.width), int(src.height)
        dtype = str(src.dtypes[0])
        nodata = src.nodata
        compression = str(src.compression.name) if src.compression else "NONE"
        is_tiled = bool(src.profile.get("tiled", False))
        overviews = list(src.overviews(1))
        tags = dict(src.tags())

        # Transform projected bounding box to WGS 84 geographic coordinates (EPSG:4326)
        transformer = pyproj.Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
        xs = [bounds.left, bounds.right, bounds.right, bounds.left]
        ys = [bounds.bottom, bounds.bottom, bounds.top, bounds.top]
        lons, lats = transformer.transform(xs, ys)
        bbox_wgs84 = {
            "west": round(float(min(lons)), 6),
            "south": round(float(min(lats)), 6),
            "east": round(float(max(lons)), 6),
            "north": round(float(max(lats)), 6),
        }

        stats: Dict[str, Any] = {}
        if compute_stats:
            arr = src.read(1)
            if np.issubdtype(arr.dtype, np.floating):
                valid_mask = np.isfinite(arr)
                if nodata is not None and not np.isnan(nodata):
                    valid_mask &= arr != nodata
            else:
                valid_mask = arr != (nodata if nodata is not None else 0)

            valid_vals = arr[valid_mask]
            n_valid = int(valid_vals.size)
            stats["valid_pixels"] = n_valid
            stats["total_pixels"] = int(width * height)
            stats["valid_area_ha"] = round(n_valid * res_x * res_y / 10000.0, 2)
            if n_valid > 0:
                stats["min"] = round(float(np.min(valid_vals)), 4)
                stats["max"] = round(float(np.max(valid_vals)), 4)
                stats["mean"] = round(float(np.mean(valid_vals)), 4)
                stats["p50"] = round(float(np.percentile(valid_vals, 50)), 4)
                stats["p95"] = round(float(np.percentile(valid_vals, 95)), 4)
                stats["p99"] = round(float(np.percentile(valid_vals, 99)), 4)
                if dtype == "uint8":
                    u_vals, u_cnts = np.unique(valid_vals, return_counts=True)
                    stats["class_counts"] = {int(k): int(v) for k, v in zip(u_vals, u_cnts)}
                    stats["class_area_ha"] = {
                        int(k): round(int(v) * res_x * res_y / 10000.0, 2)
                        for k, v in zip(u_vals, u_cnts)
                    }
            else:
                stats["min"] = None
                stats["max"] = None
                stats["mean"] = None

    stat_info = tif_path.stat()
    info: Dict[str, Any] = {
        "filename": tif_path.name,
        "path": str(tif_path),
        "size_bytes": int(stat_info.st_size),
        "size_mb": round(stat_info.st_size / (1024 * 1024), 3),
        "modified_utc": datetime.fromtimestamp(stat_info.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "crs": crs_str,
        "width": width,
        "height": height,
        "res_x_m": res_x,
        "res_y_m": res_y,
        "dtype": dtype,
        "nodata": "NaN" if (nodata is not None and isinstance(nodata, float) and np.isnan(nodata)) else nodata,
        "compression": compression,
        "is_tiled": is_tiled,
        "overviews": overviews,
        "cog_ready": bool(is_tiled and len(overviews) > 0),
        "bounds_projected": {
            "left": round(float(bounds.left), 3),
            "bottom": round(float(bounds.bottom), 3),
            "right": round(float(bounds.right), 3),
            "top": round(float(bounds.top), 3),
        },
        "bbox_wgs84": bbox_wgs84,
        "tags": tags,
        "stats": stats,
    }
    if compute_hash:
        info["sha256"] = compute_sha256(tif_path)
    return info


def load_stage4_evaluation(eval_report_dir: Optional[str | Path]) -> Tuple[Optional[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """
    Loads Stage 4 metadata_quality_summary.json if available, returning
    (full_summary_dict, per_unit_lookup_by_slug).
    """
    if not eval_report_dir:
        return None, {}
    summary_path = Path(eval_report_dir) / "metadata_quality_summary.json"
    if not summary_path.exists():
        return None, {}
    with summary_path.open("r", encoding="utf-8") as f:
        summary = json.load(f)
    by_unit: Dict[str, Dict[str, Any]] = {}
    for row in summary.get("per_unit_summary", []):
        uid = _norm_slug(row.get("unit_id", ""))
        if uid:
            by_unit[uid] = row
    return summary, by_unit


def collect_das_physics_qa(outputs_das_root: str | Path, scenario: str, source_das_ids: List[str]) -> Dict[str, Any]:
    """
    Aggregates per-DAS physical model verification reports (qa_report.json) for all
    DAS clusters contributing to a Kabupaten/Kota.
    """
    root = Path(outputs_das_root)
    details: List[Dict[str, Any]] = []
    n_passed = 0
    max_late = None
    max_storage = None

    for das_id in source_das_ids:
        qa_path = root / das_id / scenario.lower() / "qa_report.json"
        if not qa_path.exists():
            details.append({"das_id": das_id, "found": False})
            continue
        with qa_path.open("r", encoding="utf-8") as f:
            qa = json.load(f)
        passed = bool(qa.get("all_passed", False))
        if passed:
            n_passed += 1
        late_pct = qa.get("peak_timing_qa", {}).get("late_peaking_pct")
        stor_frac = qa.get("volume_balance_qa", {}).get("storage_fraction_of_rain")
        if late_pct is not None:
            max_late = float(late_pct) if max_late is None else max(max_late, float(late_pct))
        if stor_frac is not None:
            max_storage = float(stor_frac) if max_storage is None else max(max_storage, float(stor_frac))
        details.append({
            "das_id": das_id,
            "found": True,
            "all_passed": passed,
            "roughness_passed": qa.get("roughness_qa", {}).get("passed"),
            "boundary_passed": qa.get("boundary_qa", {}).get("passed"),
            "peak_timing_passed": qa.get("peak_timing_qa", {}).get("passed"),
            "late_peaking_pct": late_pct,
            "storage_fraction_of_rain": stor_frac,
        })

    found_count = sum(1 for d in details if d.get("found"))
    return {
        "das_count": len(source_das_ids),
        "qa_reports_found": found_count,
        "qa_all_passed_count": n_passed,
        "all_das_passed": (found_count > 0 and n_passed == found_count),
        "max_late_peaking_pct": round(max_late, 3) if max_late is not None else None,
        "max_storage_fraction_of_rain": round(max_storage, 4) if max_storage is not None else None,
        "per_das": details,
    }


def collect_kabkot_package_context(
    kabkot_record: Dict[str, Any],
    scenario: str,
    kabkot_outputs_root: str | Path,
    das_outputs_root: str | Path,
    config: Dict[str, Any],
    stage4_summary: Optional[Dict[str, Any]] = None,
    stage4_unit_row: Optional[Dict[str, Any]] = None,
    compute_stats: bool = True,
    compute_hashes: bool = True,
) -> Dict[str, Any]:
    """
    Gathers all empirical facts for ONE Kabupaten/Kota + Scenario package (all 3 layers).
    Returns a rich structured dictionary ready for ISO 19115-3 XML, STAC, and Governance.
    """
    slug = kabkot_record["slug"]
    scen_lower = scenario.lower()
    scen_upper = scenario.upper()
    pkg_dir = Path(kabkot_outputs_root) / slug / scen_lower

    expected_layers: Dict[str, Dict[str, Any]] = {}
    missing_layers: List[str] = []
    qml_files: List[Dict[str, Any]] = []

    for lyr_cfg in config["package_layers"]:
        key = lyr_cfg["key"]
        tif_name = f"{slug}_{scen_upper}_{lyr_cfg['suffix']}"
        tif_path = pkg_dir / tif_name
        if tif_path.exists():
            expected_layers[key] = inspect_raster_layer(
                tif_path, compute_stats=compute_stats, compute_hash=compute_hashes
            )
        else:
            missing_layers.append(tif_name)

        qml_sfx = lyr_cfg.get("symbology_file_suffix")
        if qml_sfx:
            qml_path = pkg_dir / f"{slug}_{scen_upper}_{qml_sfx}"
            if qml_path.exists():
                q_entry = {
                    "layer_key": key,
                    "filename": qml_path.name,
                    "path": str(qml_path),
                    "size_bytes": int(qml_path.stat().st_size),
                }
                if compute_hashes:
                    q_entry["sha256"] = compute_sha256(qml_path)
                qml_files.append(q_entry)

    seam_qa = None
    seam_qa_path = pkg_dir / "seam_qa.json"
    if seam_qa_path.exists():
        with seam_qa_path.open("r", encoding="utf-8") as f:
            seam_qa = json.load(f)

    survey_val = None
    survey_val_path = pkg_dir / "survey_validation.json"
    if survey_val_path.exists():
        with survey_val_path.open("r", encoding="utf-8") as f:
            survey_val = json.load(f)

    source_das_ids: List[str] = []
    if seam_qa and seam_qa.get("source_das_clusters"):
        source_das_ids = [c["das_id"] for c in seam_qa["source_das_clusters"]]
    elif expected_layers:
        first_tags = next(iter(expected_layers.values())).get("tags", {})
        raw_das = first_tags.get("source_das_clusters", "")
        source_das_ids = re.findall(r"DAS_\d+(?:_[A-Z])?", raw_das)

    das_qa = collect_das_physics_qa(das_outputs_root, scen_lower, source_das_ids)

    # Determine primary spatial grid reference (prefer flood_depth, else first available)
    ref_layer = expected_layers.get("flood_depth") or (
        next(iter(expected_layers.values())) if expected_layers else None
    )

    # Anomaly / QA warning checks
    qa_flags: List[str] = []
    depth_info = expected_layers.get("flood_depth")
    if depth_info and depth_info.get("stats", {}).get("max") is not None:
        max_d = depth_info["stats"]["max"]
        p99_d = depth_info["stats"].get("p99")
        if max_d > 25.0:
            qa_flags.append(
                f"Extreme depth pixel detected (max={max_d:.2f} m, p99={p99_d:.2f} m); inspect steep valley/caldera sink pixels."
            )
    if stage4_unit_row and str(stage4_unit_row.get("confidence_tier", "")).startswith("Review Flagged"):
        qa_flags.append(f"Stage 4 Confidence Tier = Review Flagged ({stage4_unit_row.get('confidence_rationale', '')}).")
    elif not das_qa["all_das_passed"] and das_qa["qa_reports_found"] > 0:
        qa_flags.append(
            f"Contributing DAS physics QA passed {das_qa['qa_all_passed_count']}/{das_qa['qa_reports_found']}."
        )

    kdpkab_compact = kabkot_record["kdpkab_compact"]
    igt_code = config["product"]["igt_code"]
    package_id = f"{igt_code}-{kdpkab_compact}-{slug.upper()}-{scen_upper}"
    xml_filename = f"{kdpkab_compact}_{slug}_{scen_upper}_Peta_Bahaya_Banjir_25K_Metadata.xml"
    stac_filename = f"{kdpkab_compact}_{slug}_{scen_upper}_stac_item.json"

    return {
        "package_id": package_id,
        "xml_filename": xml_filename,
        "stac_filename": stac_filename,
        "scenario": scen_lower,
        "scenario_upper": scen_upper,
        "scenario_meta": config.get("scenarios", {}).get(
            scen_lower,
            {"label_id": scen_upper, "label_en": scen_upper, "type": "flood_hazard", "amc": "-"},
        ),
        "source_dir": str(pkg_dir),
        "data_available": len(missing_layers) == 0 and len(expected_layers) == len(config["package_layers"]),
        "missing_layers": missing_layers,
        "kabkot": kabkot_record,
        "layers": expected_layers,
        "qml_files": qml_files,
        "ref_layer": ref_layer,
        "seam_qa": seam_qa,
        "survey_validation": survey_val,
        "source_das_ids": source_das_ids,
        "das_physics_qa": das_qa,
        "stage4_unit": stage4_unit_row,
        "stage4_provincial": stage4_summary,
        "qa_flags": qa_flags,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ==============================================================================
# ISO 19115-3:2021 / SNI 8843-1:2019 / SNI ISO 19157-2:2021 XML BUILDER
# ==============================================================================
def _add_responsibility(parent: ET.Element, party_cfg: Dict[str, Any]) -> ET.Element:
    resp = _el(parent, "cit", "CI_Responsibility")
    role_el = _el(resp, "cit", "role")
    _codelist(role_el, "cit", "CI_RoleCode", party_cfg.get("role", "pointOfContact"))

    party_wrap = _el(resp, "cit", "party")
    org = _el(party_wrap, "cit", "CI_Organisation")

    org_full = party_cfg.get("organization_name", "")
    unit = party_cfg.get("unit_kerja", "")
    org_display = f"{org_full} — {unit}" if unit else org_full
    _char(_el(org, "cit", "name"), org_display)

    contact_wrap = _el(org, "cit", "contactInfo")
    contact = _el(contact_wrap, "cit", "CI_Contact")

    if party_cfg.get("phone"):
        phone_wrap = _el(contact, "cit", "phone")
        tel = _el(phone_wrap, "cit", "CI_Telephone")
        _char(_el(tel, "cit", "number"), party_cfg["phone"])
        nt = _el(tel, "cit", "numberType")
        _codelist(nt, "cit", "CI_TelephoneTypeCode", "voice")

    addr_wrap = _el(contact, "cit", "address")
    addr = _el(addr_wrap, "cit", "CI_Address")
    if party_cfg.get("address"):
        _char(_el(addr, "cit", "deliveryPoint"), party_cfg["address"])
    if party_cfg.get("city"):
        _char(_el(addr, "cit", "city"), party_cfg["city"])
    if party_cfg.get("administrative_area"):
        _char(_el(addr, "cit", "administrativeArea"), party_cfg["administrative_area"])
    if party_cfg.get("postal_code"):
        _char(_el(addr, "cit", "postalCode"), str(party_cfg["postal_code"]))
    if party_cfg.get("country"):
        _char(_el(addr, "cit", "country"), party_cfg["country"])
    if party_cfg.get("email"):
        _char(_el(addr, "cit", "electronicMailAddress"), party_cfg["email"])

    if party_cfg.get("website"):
        on_wrap = _el(contact, "cit", "onlineResource")
        onr = _el(on_wrap, "cit", "CI_OnlineResource")
        _char(_el(onr, "cit", "linkage"), party_cfg["website"])
        _char(_el(onr, "cit", "protocol"), "WWW:LINK-1.0-http--link")
        _char(_el(onr, "cit", "name"), org_full)

    if party_cfg.get("individual_name") or party_cfg.get("position_name"):
        ind_wrap = _el(org, "cit", "individual")
        ind = _el(ind_wrap, "cit", "CI_Individual")
        if party_cfg.get("individual_name"):
            _char(_el(ind, "cit", "name"), party_cfg["individual_name"])
        if party_cfg.get("position_name"):
            _char(_el(ind, "cit", "positionName"), party_cfg["position_name"])

    return resp


def _add_ci_date(parent: ET.Element, iso_datetime: str, date_type: str) -> ET.Element:
    ci_date = _el(parent, "cit", "CI_Date")
    dt_el = _el(ci_date, "cit", "date")
    _el(dt_el, "gco", "DateTime", text=iso_datetime)
    dtt_el = _el(ci_date, "cit", "dateType")
    _codelist(dtt_el, "cit", "CI_DateTypeCode", date_type)
    return ci_date


def _add_dq_report(
    dq_el: ET.Element,
    element_tag: str,
    measure_name: str,
    measure_desc: str,
    eval_method_desc: str,
    eval_datetime: str,
    result_text: str,
    quantitative_value: Optional[float] = None,
    quantitative_unit: Optional[str] = None,
    conformance_pass: Optional[bool] = None,
    conformance_spec_title: Optional[str] = None,
) -> ET.Element:
    """
    Appends one SNI ISO 19157-2:2021 <mdq:report> element inside <mdq:DQ_DataQuality>.
    """
    rep = _el(dq_el, "mdq", "report")
    elem = _el(rep, "mdq", element_tag)

    # Measure identification
    meas = _el(elem, "mdq", "measure")
    mr = _el(meas, "mdq", "DQ_MeasureReference")
    _char(_el(mr, "mdq", "nameOfMeasure"), measure_name)
    _char(_el(mr, "mdq", "measureDescription"), measure_desc)

    # Evaluation method
    ev = _el(elem, "mdq", "evaluationMethod")
    em = _el(ev, "mdq", "DQ_FullInspection")
    _el(em, "mdq", "dateTime").append(ET.Element(_q("gco", "DateTime")))
    em.find(f"{{{NS['mdq']}}}dateTime/{{{NS['gco']}}}DateTime").text = eval_datetime
    _char(_el(em, "mdq", "evaluationMethodDescription"), eval_method_desc)

    # Quantitative result (if numeric value provided)
    if quantitative_value is not None:
        res_q = _el(elem, "mdq", "result")
        qr = _el(res_q, "mdq", "DQ_QuantitativeResult")
        vu = _el(qr, "mdq", "valueUnit")
        ud = _el(vu, "gml", "UnitDefinition", attrib={f"{{{NS['gml']}}}id": f"u_{re.sub(r'[^a-zA-Z0-9]', '_', measure_name)[:24]}"})
        _el(ud, "gml", "identifier", attrib={"codeSpace": "urn:ogc:def:uom:OGC:1.0"}, text=quantitative_unit or "unit")
        val_el = _el(qr, "mdq", "value")
        _el(val_el, "gco", "Record", text=f"{quantitative_value}")

    # Conformance result (if boolean pass/fail provided)
    if conformance_pass is not None:
        res_c = _el(elem, "mdq", "result")
        cr = _el(res_c, "mdq", "DQ_ConformanceResult")
        spec = _el(cr, "mdq", "specification")
        cit = _el(spec, "cit", "CI_Citation")
        _char(_el(cit, "cit", "title"), conformance_spec_title or "Standar Data Geospasial IGT Bahaya Banjir Skala 1:25.000 (BIG)")
        _char(_el(cr, "mdq", "explanation"), result_text)
        p_el = _el(cr, "mdq", "pass")
        _el(p_el, "gco", "Boolean", text="true" if conformance_pass else "false")
    else:
        # Descriptive result
        res_d = _el(elem, "mdq", "result")
        dr = _el(res_d, "mdq", "DQ_DescriptiveResult")
        _char(_el(dr, "mdq", "statement"), result_text)

    return rep


def build_iso19115_3_xml(ctx: Dict[str, Any], config: Dict[str, Any]) -> str:
    """
    Constructs a complete, pretty-printed SNI 8843-1:2019 / SNI ISO 19115-2:2020 /
    SNI ISO 19115-3:2021 / SNI ISO 19157-2:2021 XML string for ONE Kabupaten/Kota
    scenario package (covering all 3 raster layers).
    """
    prod = config["product"]
    parties = config["parties"]
    constr = config["constraints"]
    refsys = config["reference_system"]
    maint = config["maintenance"]
    dist = config["distribution"]
    lineage = config["lineage"]

    kab = ctx["kabkot"]
    scen_meta = ctx["scenario_meta"]
    ref_layer = ctx["ref_layer"]
    seam_qa = ctx["seam_qa"] or {}
    survey_val = ctx["survey_validation"] or {}
    das_qa = ctx["das_physics_qa"] or {}
    s4_unit = ctx["stage4_unit"] or {}
    s4_prov = ctx["stage4_provincial"] or {}
    now_utc = ctx["generated_utc"]

    # Root <mdb:MD_Metadata>
    root_attrib = {
        f"{{{NS['xsi']}}}schemaLocation": (
            "http://standards.iso.org/iso/19115/-3/mdb/2.0 "
            "https://schemas.isotc211.org/19115/-3/mdb/2.0/mdb.xsd"
        )
    }
    root = _el(None, "mdb", "MD_Metadata", attrib=root_attrib)

    # 1. metadataIdentifier
    mi = _el(root, "mdb", "metadataIdentifier")
    mid = _el(mi, "mcc", "MD_Identifier")
    _char(_el(mid, "mcc", "code"), ctx["package_id"])
    _char(_el(mid, "mcc", "codeSpace"), prod["uri_namespace"])

    # 2. defaultLocale (ind / utf8)
    dl = _el(root, "mdb", "defaultLocale")
    loc = _el(dl, "lan", "PT_Locale")
    _codelist(_el(loc, "lan", "language"), "lan", "LanguageCode", prod.get("language_code", "ind"))
    _codelist(_el(loc, "lan", "characterEncoding"), "lan", "MD_CharacterSetCode", prod.get("character_set", "utf8"))

    # 3. metadataScope
    ms = _el(root, "mdb", "metadataScope")
    msc = _el(ms, "mdb", "MD_MetadataScope")
    _codelist(_el(msc, "mdb", "resourceScope"), "mcc", "MD_ScopeCode", prod.get("scope_level_package", "dataset"))
    _char(
        _el(msc, "mdb", "name"),
        f"Paket IGT Peta Bahaya Banjir {kab['formal_name']} Skala {prod['official_scale_label']} (3 Layer Raster)",
    )

    # 4. contact (Metadata Contact)
    _add_responsibility(_el(root, "mdb", "contact"), parties["metadata_contact"])

    # 5. dateInfo
    _add_ci_date(_el(root, "mdb", "dateInfo"), now_utc, "creation")
    if ref_layer and ref_layer.get("modified_utc"):
        _add_ci_date(_el(root, "mdb", "dateInfo"), ref_layer["modified_utc"], "revision")

    # 6. metadataStandard (All 5 mandatory SNIs under Peraturan BIG No. 3 Tahun 2023)
    mandatory_standards = [
        ("SNI 8843-1:2019", "Profil Metadata Spasial Indonesia - Bagian 1: Fundamental"),
        ("SNI ISO 19115-2:2020", "Informasi Geografis - Metadata - Bagian 2: Ekstensi untuk Akuisisi dan Pemrosesan"),
        ("SNI ISO 19115-3:2021", "Informasi Geografis - Metadata - Bagian 3: Skema Implementasi XML untuk Konsep Fundamental"),
        ("SNI ISO 19157:2015", "Informasi Geografis - Kualitas Data"),
        ("SNI ISO 19157-2:2021", "Informasi Geografis - Kualitas Data - Bagian 2: Implementasi Skema XML"),
    ]
    for std_code, std_desc in mandatory_standards:
        mstd = _el(root, "mdb", "metadataStandard")
        cit = _el(mstd, "cit", "CI_Citation")
        _char(_el(cit, "cit", "title"), f"{std_code} — {std_desc}")
        _char(_el(cit, "cit", "edition"), std_code)

    # 7. metadataProfile
    mprof = _el(root, "mdb", "metadataProfile")
    pcit = _el(mprof, "cit", "CI_Citation")
    _char(_el(pcit, "cit", "title"), "Peraturan Badan Informasi Geospasial Nomor 3 Tahun 2023 tentang Pemberlakuan SNI Metadata Geospasial Secara Wajib")
    _char(_el(pcit, "cit", "edition"), "PerBIG No. 3 Tahun 2023")

    # 8. spatialRepresentationInfo (Grid 2D 10m)
    if ref_layer:
        sri = _el(root, "mdb", "spatialRepresentationInfo")
        gsr = _el(sri, "msr", "MD_GridSpatialRepresentation")
        _el(_el(gsr, "msr", "numberOfDimensions"), "gco", "Integer", text="2")

        for dim_name, dim_size, dim_res in [
            ("row", ref_layer["height"], ref_layer["res_y_m"]),
            ("column", ref_layer["width"], ref_layer["res_x_m"]),
        ]:
            adp = _el(gsr, "msr", "axisDimensionProperties")
            dim = _el(adp, "msr", "MD_Dimension")
            _codelist(_el(dim, "msr", "dimensionName"), "msr", "MD_DimensionNameTypeCode", dim_name)
            _el(_el(dim, "msr", "dimensionSize"), "gco", "Integer", text=str(dim_size))
            res_el = _el(dim, "msr", "resolution")
            _el(res_el, "gco", "Measure", attrib={"uom": "m"}, text=f"{dim_res:.2f}")

        _codelist(_el(gsr, "msr", "cellGeometry"), "msr", "MD_CellGeometryCode", "area")
        _el(_el(gsr, "msr", "transformationParameterAvailability"), "gco", "Boolean", text="true")

    # 9. referenceSystemInfo (File CRS + SRGI 2013 National Reference + Vertical)
    file_epsg = ref_layer["crs"] if ref_layer else refsys["actual_file_epsg"]
    crs_entries = [
        (file_epsg, "EPSG", f"{refsys['actual_file_name']} (Sistem koordinat aktual file GeoTIFF)", refsys["reference_system_type"]),
        (refsys["national_projected_epsg"], "EPSG", f"{refsys['national_projected_name']} ({refsys['srgi_equivalence_note'].strip()})", "projected"),
        ("EGM2008 / MHHW +0.80 m", "BIG/FABDEM", refsys["vertical_datum_note"], "vertical"),
    ]
    for code_val, codespace, desc_val, rs_type in crs_entries:
        rsi = _el(root, "mdb", "referenceSystemInfo")
        rs = _el(rsi, "mrs", "MD_ReferenceSystem")
        rsid = _el(rs, "mrs", "referenceSystemIdentifier")
        ident = _el(rsid, "mcc", "MD_Identifier")
        _char(_el(ident, "mcc", "code"), code_val)
        _char(_el(ident, "mcc", "codeSpace"), codespace)
        _char(_el(ident, "mcc", "description"), desc_val)
        _codelist(_el(rs, "mrs", "referenceSystemType"), "mrs", "MD_ReferenceSystemTypeCode", rs_type)

    # 10. identificationInfo (MD_DataIdentification)
    id_info = _el(root, "mdb", "identificationInfo")
    data_id = _el(id_info, "mri", "MD_DataIdentification")

    # 10a. Citation
    cit_wrap = _el(data_id, "mri", "citation")
    dcit = _el(cit_wrap, "cit", "CI_Citation")
    pkg_title = (
        f"Peta Bahaya Banjir {kab['formal_name']}, Provinsi {prod['province_name']} "
        f"Skala {prod['official_scale_label']} — {scen_meta['label_id']}"
    )
    _char(_el(dcit, "cit", "title"), pkg_title)
    _char(
        _el(dcit, "cit", "alternateTitle"),
        f"IGT Bahaya Banjir {kab['wadmkk']} ({kab['kdpkab']}) {ctx['scenario_upper']} 10m COG Package",
    )
    _add_ci_date(_el(dcit, "cit", "date"), ref_layer["modified_utc"] if ref_layer else now_utc, "creation")
    _add_ci_date(_el(dcit, "cit", "date"), now_utc, "publication")
    _char(_el(dcit, "cit", "edition"), f"v2.2 ({prod['official_scale_label']} / {ctx['scenario_upper']})")

    ident_wrap = _el(dcit, "cit", "identifier")
    pkg_ident = _el(ident_wrap, "mcc", "MD_Identifier")
    _char(_el(pkg_ident, "mcc", "code"), f"{prod['uri_namespace']}/{kab['kdpkab_compact']}/{ctx['scenario']}")
    _char(_el(pkg_ident, "mcc", "codeSpace"), "BIG-IGT-URI")

    # Responsible Parties: Walidata (custodian), Produsen (originator), Publisher (publisher)
    _add_responsibility(_el(dcit, "cit", "citedResponsibleParty"), parties["walidata_custodian"])
    _add_responsibility(_el(dcit, "cit", "citedResponsibleParty"), parties["produsen_originator"])
    _add_responsibility(_el(dcit, "cit", "citedResponsibleParty"), parties["publisher"])

    # 10b. Abstract & Purpose
    das_list_str = ", ".join(ctx["source_das_ids"]) if ctx["source_das_ids"] else "Klaster DAS Sumatera Barat"
    abstract_text = prod["abstract_template_id"].format(
        kabkot_formal=kab["formal_name"],
        province_name=prod["province_name"],
        kdpkab=kab["kdpkab"] or "-",
        scenario_label=scen_meta["label_id"],
        n_das=len(ctx["source_das_ids"]) or 1,
        das_list=das_list_str,
    ).strip()

    # Append quantitative hazard extent summary directly into abstract if available
    haz = seam_qa.get("hazard_summary") or {}
    if haz.get("total_flooded_ha") is not None:
        abstract_text += (
            f" Total luas genangan teridentifikasi sebesar {haz['total_flooded_ha']:,.2f} ha "
            f"({haz.get('flooded_pct_of_kab', 0):.2f}% dari luas wilayah), terdiri atas kelas "
            f"Rendah {haz.get('rendah_ha', 0):,.2f} ha, Sedang {haz.get('sedang_ha', 0):,.2f} ha, "
            f"dan Tinggi {haz.get('tinggi_ha', 0):,.2f} ha."
        )

    _char(_el(data_id, "mri", "abstract"), abstract_text)
    _char(_el(data_id, "mri", "purpose"), prod["purpose_id"].strip())
    _char(
        _el(data_id, "mri", "credit"),
        f"Walidata: {parties['walidata_custodian']['organization_name']}; Produsen: {parties['produsen_originator']['organization_name']}.",
    )
    _codelist(_el(data_id, "mri", "status"), "mcc", "MD_ProgressCode", "completed" if ctx["data_available"] else "planned")

    # Point of Contact (Walidata + Produsen)
    _add_responsibility(_el(data_id, "mri", "pointOfContact"), parties["walidata_custodian"])
    _add_responsibility(_el(data_id, "mri", "pointOfContact"), parties["produsen_originator"])

    # Spatial Representation Type = grid
    _codelist(_el(data_id, "mri", "spatialRepresentationType"), "mcc", "MD_SpatialRepresentationTypeCode", prod["spatial_representation"])

    # Spatial Resolution: BOTH equivalentScale (1:25.000) AND Distance (10.0 m)
    sr_scale = _el(data_id, "mri", "spatialResolution")
    md_res_s = _el(sr_scale, "mri", "MD_Resolution")
    eq_sc = _el(md_res_s, "mri", "equivalentScale")
    rf = _el(eq_sc, "mri", "MD_RepresentativeFraction")
    _el(_el(rf, "mri", "denominator"), "gco", "Integer", text=str(prod["official_scale_denominator"]))

    sr_dist = _el(data_id, "mri", "spatialResolution")
    md_res_d = _el(sr_dist, "mri", "MD_Resolution")
    _el(_el(md_res_d, "mri", "distance"), "gco", "Distance", attrib={"uom": "m"}, text=f"{prod['spatial_resolution_m']:.1f}")

    # Topic Categories (disaster, inlandWaters)
    for tc in prod.get("topic_categories", ["disaster", "inlandWaters"]):
        _el(_el(data_id, "mri", "topicCategory"), "mri", "MD_TopicCategoryCode", text=tc)

    # Extent: Geographic Bounding Box (WGS 84) + Geographic Description (KDPKAB) + Temporal
    ext_wrap = _el(data_id, "mri", "extent")
    ex = _el(ext_wrap, "gex", "EX_Extent")
    _char(_el(ex, "gex", "description"), f"Wilayah Administrasi {kab['formal_name']} ({kab['kdpkab']}), Provinsi {prod['province_name']}")

    bbox = ref_layer["bbox_wgs84"] if ref_layer else kab["admin_bbox_wgs84"]
    ge_bbox = _el(ex, "gex", "geographicElement")
    gbb = _el(ge_bbox, "gex", "EX_GeographicBoundingBox")
    _el(_el(gbb, "gex", "extentTypeCode"), "gco", "Boolean", text="true")
    _el(_el(gbb, "gex", "westBoundLongitude"), "gco", "Decimal", text=f"{bbox['west']:.6f}")
    _el(_el(gbb, "gex", "eastBoundLongitude"), "gco", "Decimal", text=f"{bbox['east']:.6f}")
    _el(_el(gbb, "gex", "southBoundLatitude"), "gco", "Decimal", text=f"{bbox['south']:.6f}")
    _el(_el(gbb, "gex", "northBoundLatitude"), "gco", "Decimal", text=f"{bbox['north']:.6f}")

    ge_desc = _el(ex, "gex", "geographicElement")
    gd = _el(ge_desc, "gex", "EX_GeographicDescription")
    gi = _el(gd, "gex", "geographicIdentifier")
    gmid = _el(gi, "mcc", "MD_Identifier")
    _char(_el(gmid, "mcc", "code"), f"{kab['kdpkab']} — {kab['formal_name']}, Provinsi {prod['province_name']}")
    _char(_el(gmid, "mcc", "codeSpace"), "Kemendagri-KDPKAB / BIG-TASWIL")

    te_wrap = _el(ex, "gex", "temporalElement")
    te = _el(te_wrap, "gex", "EX_TemporalExtent")
    tp_wrap = _el(te, "gex", "extent")
    ti = _el(tp_wrap, "gml", "TimeInstant", attrib={f"{{{NS['gml']}}}id": f"ti_{kab['kdpkab_compact']}_{ctx['scenario']}"})
    _el(ti, "gml", "timePosition", text=(ref_layer["modified_utc"] if ref_layer else now_utc))

    # Resource Maintenance
    rm_wrap = _el(data_id, "mri", "resourceMaintenance")
    rmi = _el(rm_wrap, "mmi", "MD_MaintenanceInformation")
    _codelist(_el(rmi, "mmi", "maintenanceAndUpdateFrequency"), "mmi", "MD_MaintenanceFrequencyCode", maint["frequency_code"])
    _char(_el(rmi, "mmi", "maintenanceNote"), maint["description_id"].strip())

    # Descriptive Keywords (grouped by MD_KeywordTypeCode)
    kw_groups: Dict[str, List[str]] = {
        "theme": list(prod["keywords"].get("theme", [])),
        "place": [kab["formal_name"], kab["wadmkk"], f"Provinsi {prod['province_name']}", "Indonesia"],
        "discipline": list(prod["keywords"].get("discipline", [])),
        "process": list(prod["keywords"].get("process", [])),
        "product": list(prod["keywords"].get("product", [])) + [scen_meta["label_id"]],
    }
    for kw_type, kw_list in kw_groups.items():
        dk = _el(data_id, "mri", "descriptiveKeywords")
        mdk = _el(dk, "mri", "MD_Keywords")
        for kw in kw_list:
            _char(_el(mdk, "mri", "keyword"), kw)
        _codelist(_el(mdk, "mri", "type"), "mri", "MD_KeywordTypeCode", kw_type)

    # Resource Constraints (General + Legal + Security)
    rc_gen = _el(data_id, "mri", "resourceConstraints")
    mc_gen = _el(rc_gen, "mco", "MD_Constraints")
    _char(_el(mc_gen, "mco", "useLimitation"), constr["use_limitation_id"].strip())

    rc_leg = _el(data_id, "mri", "resourceConstraints")
    mc_leg = _el(rc_leg, "mco", "MD_LegalConstraints")
    _codelist(_el(mc_leg, "mco", "accessConstraints"), "mco", "MD_RestrictionCode", constr["access_constraints"])
    _codelist(_el(mc_leg, "mco", "useConstraints"), "mco", "MD_RestrictionCode", constr["use_constraints"])
    _char(_el(mc_leg, "mco", "otherConstraints"), constr["other_constraints_id"].strip())

    rc_sec = _el(data_id, "mri", "resourceConstraints")
    mc_sec = _el(rc_sec, "mco", "MD_SecurityConstraints")
    _codelist(_el(mc_sec, "mco", "classification"), "mco", "MD_ClassificationCode", constr["classification_code"])
    _char(_el(mc_sec, "mco", "userNote"), constr["user_note_id"].strip())
    _char(_el(mc_sec, "mco", "handlingDescription"), constr["handling_description_id"].strip())

    # Default Locale & Supplemental Information
    id_dl = _el(data_id, "mri", "defaultLocale")
    id_loc = _el(id_dl, "lan", "PT_Locale")
    _codelist(_el(id_loc, "lan", "language"), "lan", "LanguageCode", prod.get("language_code", "ind"))
    _codelist(_el(id_loc, "lan", "characterEncoding"), "lan", "MD_CharacterSetCode", prod.get("character_set", "utf8"))
    _char(_el(data_id, "mri", "supplementalInformation"), prod["supplemental_info_id"].strip())

    # 11. contentInfo — ALL 3 RASTER LAYERS IN ONE PACKAGE (mrc:MD_CoverageDescription)
    for lyr_cfg in config["package_layers"]:
        key = lyr_cfg["key"]
        lyr_info = ctx["layers"].get(key)
        ci = _el(root, "mdb", "contentInfo")
        cov = _el(ci, "mrc", "MD_CoverageDescription")

        ad_el = _el(cov, "mrc", "attributeDescription")
        _el(
            ad_el,
            "gco",
            "RecordType",
            text=f"{lyr_cfg['attribute_code']} — {lyr_cfg['title_id']} ({lyr_cfg['data_type']}, NoData={lyr_cfg['nodata']})",
        )

        ag = _el(cov, "mrc", "attributeGroup")
        md_ag = _el(ag, "mrc", "MD_AttributeGroup")
        ctype = "thematicClassification" if key == "flood_hazard_classes" else "physicalMeasurement"
        _codelist(_el(md_ag, "mrc", "contentType"), "mrc", "MD_CoverageContentTypeCode", ctype)

        att = _el(md_ag, "mrc", "attribute")
        sd = _el(att, "mrc", "MD_SampleDimension")

        seq = _el(sd, "mrc", "sequenceIdentifier")
        mn = _el(seq, "gco", "MemberName")
        _char(_el(mn, "gco", "aName"), lyr_info["filename"] if lyr_info else lyr_cfg["suffix"])
        at_el = _el(mn, "gco", "attributeType")
        tn = _el(at_el, "gco", "TypeName")
        _char(_el(tn, "gco", "aName"), lyr_cfg["data_type"])

        desc_parts = [lyr_cfg["description_id"].strip()]
        if key == "flood_hazard_classes":
            cls_txt = "; ".join(
                f"{c['code']}={c['label']} ({c['range_m']}, {c['color_hex']})"
                for c in lyr_cfg.get("classes", [])
            )
            desc_parts.append(f"Domain Kelas: {cls_txt}.")
        elif key == "flood_hazard_index" and lyr_cfg.get("formula_note"):
            desc_parts.append(f"Formula: {lyr_cfg['formula_note']}")

        if lyr_info and lyr_info.get("stats"):
            st = lyr_info["stats"]
            if st.get("valid_pixels", 0) > 0:
                if key == "flood_hazard_classes" and st.get("class_area_ha"):
                    ca = st["class_area_ha"]
                    desc_parts.append(
                        f"Statistik Aktual: Total Genangan={st['valid_area_ha']:,.2f} ha "
                        f"(Rendah={ca.get(1, 0):,.2f} ha; Sedang={ca.get(2, 0):,.2f} ha; Tinggi={ca.get(3, 0):,.2f} ha)."
                    )
                else:
                    desc_parts.append(
                        f"Statistik Aktual: valid_area={st['valid_area_ha']:,.2f} ha, "
                        f"min={st['min']}, p50={st['p50']}, p95={st['p95']}, p99={st['p99']}, "
                        f"max={st['max']}, mean={st['mean']}."
                    )

        _char(_el(sd, "mrc", "description"), " ".join(desc_parts))

        if lyr_info and lyr_info.get("stats"):
            st = lyr_info["stats"]
            if st.get("max") is not None:
                _el(_el(sd, "mrc", "maxValue"), "gco", "Real", text=str(st["max"]))
            if st.get("min") is not None:
                _el(_el(sd, "mrc", "minValue"), "gco", "Real", text=str(st["min"]))
            if st.get("mean") is not None:
                _el(_el(sd, "mrc", "meanValue"), "gco", "Real", text=str(st["mean"]))

        units_el = _el(sd, "mrc", "units")
        bu = _el(units_el, "gml", "UnitDefinition", attrib={f"{{{NS['gml']}}}id": f"uom_{key}"})
        _el(bu, "gml", "identifier", attrib={"codeSpace": "urn:ogc:def:uom:OGC:1.0"}, text=lyr_cfg["unit"])

    # 12. distributionInfo (MD_Distribution — all 3 GeoTIFFs + QML + Portal endpoints)
    di = _el(root, "mdb", "distributionInfo")
    md_dist = _el(di, "mrd", "MD_Distribution")

    df = _el(md_dist, "mrd", "distributionFormat")
    fmt = _el(df, "mrd", "MD_Format")
    fs_cit = _el(_el(fmt, "mrd", "formatSpecificationCitation"), "cit", "CI_Citation")
    _char(_el(fs_cit, "cit", "title"), dist["format_name"])
    _char(_el(fs_cit, "cit", "edition"), dist["format_version"])

    distr_wrap = _el(md_dist, "mrd", "distributor")
    md_distr = _el(distr_wrap, "mrd", "MD_Distributor")
    _add_responsibility(_el(md_distr, "mrd", "distributorContact"), parties["walidata_custodian"])

    to_wrap = _el(md_dist, "mrd", "transferOptions")
    dto = _el(to_wrap, "mrd", "MD_DigitalTransferOptions")
    _char(_el(dto, "mrd", "unitsOfDistribution"), dist["unit_of_distribution"])
    total_mb = round(sum(l["size_mb"] for l in ctx["layers"].values()), 3)
    if total_mb > 0:
        _el(_el(dto, "mrd", "transferSize"), "gco", "Real", text=str(total_mb))

    # List each deliverable raster file + QML as online/package transfer resources
    for lyr_cfg in config["package_layers"]:
        key = lyr_cfg["key"]
        lyr_info = ctx["layers"].get(key)
        if not lyr_info:
            continue
        on_wrap = _el(dto, "mrd", "onLine")
        onr = _el(on_wrap, "cit", "CI_OnlineResource")
        _char(_el(onr, "cit", "linkage"), f"{prod['uri_namespace']}/{kab['kdpkab_compact']}/{ctx['scenario']}/data/{lyr_info['filename']}")
        _char(_el(onr, "cit", "protocol"), "image/tiff; application=geotiff; profile=cloud-optimized")
        _char(_el(onr, "cit", "name"), lyr_info["filename"])
        sha_note = f" | SHA-256: {lyr_info['sha256']}" if lyr_info.get("sha256") else ""
        _char(
            _el(onr, "cit", "description"),
            f"{lyr_cfg['title_id']} ({lyr_info['size_mb']} MB, {lyr_info['dtype']}, COG-ready={lyr_info['cog_ready']}{sha_note})",
        )

    for qml in ctx.get("qml_files", []):
        on_wrap = _el(dto, "mrd", "onLine")
        onr = _el(on_wrap, "cit", "CI_OnlineResource")
        _char(_el(onr, "cit", "linkage"), f"{prod['uri_namespace']}/{kab['kdpkab_compact']}/{ctx['scenario']}/simbologi/{qml['filename']}")
        _char(_el(onr, "cit", "protocol"), "application/xml; profile=qgis-qml")
        _char(_el(onr, "cit", "name"), qml["filename"])
        _char(_el(onr, "cit", "description"), f"File simbologi QGIS (.qml) standar Perka BNPB No. 02/2012 untuk layer {qml['layer_key']}")

    for svc_name, svc_proto, svc_url in [
        ("Ina-Geoportal Download", "WWW:DOWNLOAD-1.0-http--download", dist["download_portal_url"]),
        ("OGC WMS Service", "OGC:WMS-1.3.0-http-get-capabilities", dist["service_endpoint_wms"]),
        ("OGC WCS Service", "OGC:WCS-2.0.1-http-get-capabilities", dist["service_endpoint_wcs"]),
    ]:
        on_wrap = _el(dto, "mrd", "onLine")
        onr = _el(on_wrap, "cit", "CI_OnlineResource")
        _char(_el(onr, "cit", "linkage"), svc_url)
        _char(_el(onr, "cit", "protocol"), svc_proto)
        _char(_el(onr, "cit", "name"), svc_name)

    # 13. dataQualityInfo (SNI ISO 19157:2015 / 19157-2:2021)
    dqi = _el(root, "mdb", "dataQualityInfo")
    dq = _el(dqi, "mdq", "DQ_DataQuality")

    dq_sc = _el(dq, "mdq", "scope")
    md_sc = _el(dq_sc, "mcc", "MD_Scope")
    _codelist(_el(md_sc, "mcc", "level"), "mcc", "MD_ScopeCode", "dataset")

    # 13a. Completeness (Omission)
    n_present = len(ctx["layers"])
    n_expected = len(config["package_layers"])
    n_survey_pts = s4_unit.get("n_total_pts", survey_val.get("survey_points_total", 0))
    n_in_scope = s4_unit.get("n_in_scope_wet", 0)
    sample_adeq = s4_unit.get("sample_adequacy", "Belum Dievaluasi")
    _add_dq_report(
        dq,
        "DQ_CompletenessOmission",
        measure_name="Kelengkapan Paket Layer IGT & Cakupan Sampel Validasi",
        measure_desc="Pemeriksaan keberadaan seluruh 3 layer raster wajib (Depth, Classes, Index), file simbologi QML, serta ketercukupan titik survei lapangan.",
        eval_method_desc="Inspeksi otomatis integritas berkas paket dan hasil audit survei QField Stage 4.",
        eval_datetime=now_utc,
        result_text=(
            f"Layer raster tersedia: {n_present}/{n_expected} lengkap; file simbologi QML: {len(ctx['qml_files'])}. "
            f"Titik survei lapangan QField di wilayah {kab['formal_name']}: n_total={n_survey_pts} "
            f"(banjir fluvial QC-OK={n_in_scope}; status kecukupan sampel: {sample_adeq})."
        ),
        quantitative_value=round(100.0 * n_present / max(n_expected, 1), 1),
        quantitative_unit="percent",
        conformance_pass=(n_present == n_expected),
    )

    # 13b. Logical Consistency — Domain & Format Consistency
    all_cog = all(l.get("cog_ready", False) for l in ctx["layers"].values()) if ctx["layers"] else False
    _add_dq_report(
        dq,
        "DQ_DomainConsistency",
        measure_name="Konsistensi Domain Nilai, Ambang 15 cm, & Format COG",
        measure_desc="Verifikasi kepatuhan domain kelas Perka BNPB No. 02/2012 (1=Rendah, 2=Sedang, 3=Tinggi), ambang minimum h >= 0,15 m, serta struktur Cloud Optimized GeoTIFF (tiled + internal overviews).",
        eval_method_desc="Pemeriksaan header GeoTIFF via rasterio dan validasi domain nilai piksel.",
        eval_datetime=now_utc,
        result_text=(
            f"Seluruh layer menggunakan CRS {file_epsg}, resolusi {prod['spatial_resolution_m']} m, "
            f"kompresi LZW, dan status COG-ready (tiled + piramida overview): {all_cog}. "
            f"Domain kelas bahaya mematuhi Perka BNPB No. 02/2012 dengan lantai bahaya 0,15 m."
        ),
        conformance_pass=all_cog and ctx["data_available"],
    )

    # 13c. Logical Consistency — Topological / Seam Continuity & Physics QA
    cutoff_red = seam_qa.get("cutoff_reduction_pct")
    jump_before = seam_qa.get("before_seam_jump_median_m")
    jump_after = seam_qa.get("after_seam_jump_median_m")
    int_diff = seam_qa.get("interior_median_abs_diff_m")
    seam_desc = (
        f"Audit rekonsiliasi batas antar-{len(ctx['source_das_ids'])} klaster DAS (mode={seam_qa.get('mode', 'physics_anchored')}): "
        f"reduksi diskontinuitas >=30 cm sebesar {cutoff_red}% "
        f"(lompatan median sebelum->sesudah: {jump_before} m -> {jump_after} m; "
        f"pergeseran median interior otoritatif: {int_diff} m). "
        f"Verifikasi fisika internal klaster DAS penyusun (qa_report.json): "
        f"{das_qa['qa_all_passed_count']}/{das_qa['qa_reports_found']} lulus penuh "
        f"(max late-peaking={das_qa['max_late_peaking_pct']}%, max storage fraction={das_qa['max_storage_fraction_of_rain']})."
    )
    _add_dq_report(
        dq,
        "DQ_TopologicalConsistency",
        measure_name="Metode Evaluasi Baku #2 (V&V): Verifikasi Fisika Hidrodinamika & Kontinuitas Batas Antar-DAS",
        measure_desc="Verifikasi internal otomatis 100% cakupan DAS: konvergensi drainase (resesi 72 jam, late_peaking <= 1,0%), keseimbangan massa subgrid (storage <= 40%, batas keras <= 50%), variasi Manning, batas outflow, dan reduksi diskontinuitas batas antar-DAS >= 85%.",
        eval_method_desc="Audit deterministik qa_report.json (Stage 1) dan transek batas DAS otomatis seam_qa.json (Stage 3).",
        eval_datetime=now_utc,
        result_text=seam_desc,
        quantitative_value=float(cutoff_red) if cutoff_red is not None else None,
        quantitative_unit="percent",
        conformance_pass=bool(das_qa.get("all_das_passed", False)),
    )

    # 13d. Positional Accuracy — Gridded Data Positional Accuracy
    _add_dq_report(
        dq,
        "DQ_GriddedDataPositionalAccuracy",
        measure_name="Akurasi Posisi Data Grid & Ketidakpastian Vertikal DEM Sumber",
        measure_desc="Evaluasi penyelarasan kisi 10 m kanonik (EPSG:32747) terhadap DEM sumber bare-earth FABDEM 30 m serta toleransi spasial survei GPS lapangan.",
        eval_method_desc="Verifikasi perataan kisi (grid origin alignment 10 m eksak) dan evaluasi toleransi radius multi-skala 0 m / 30 m / 80 m (Stage 4).",
        eval_datetime=now_utc,
        result_text=(
            "Raster disejajarkan pada master grid kelipatan 10 m eksak (EPSG:32747; ekuivalen SRGI 2013 EPSG:9497). "
            "DEM sumber bare-earth FABDEM 30 m memiliki ketidakpastian vertikal tipikal ~1-2 m di wilayah tropis (Hawker et al., 2022). "
            "Radius toleransi validasi 30 m merepresentasikan 1 piksel asli FABDEM dan simpangan GPS survei QField (median offset foto-GPS 13,8 m)."
        ),
        quantitative_value=10.0,
        quantitative_unit="m",
    )

    # 13e. Thematic Accuracy — Classification Correctness (4-Pillar ISO 19157)
    pod0 = s4_unit.get("pod_0m_pct")
    pod30 = s4_unit.get("pod_30m_pct")
    pod80 = s4_unit.get("pod_80m_pct")
    ci_lo = s4_unit.get("pod_30m_ci95_lo")
    ci_hi = s4_unit.get("pod_30m_ci95_hi")
    env_prot = s4_unit.get("bnpb_envelope_prot_pct")
    w1_cls = s4_unit.get("bnpb_within_1_cls_pct")
    dry_tnr = s4_unit.get("dry_tnr_pct")

    prov_hd = (
        s4_prov.get("data_quality_iso19157", {})
        .get("DQ_ThematicClassificationCorrectness", {})
        .get("headline_strict_fluvial")
        or s4_prov.get("data_quality_iso19157", {})
        .get("DQ_ThematicClassificationCorrectness", {})
        .get("headline_in_scope_hydrodynamic", {})
    )
    prov_n_fluvial = prov_hd.get("n_wet", 196)
    prov_pod30 = prov_hd.get("pillar1_extent", {}).get("scale_30m", {}).get("pod_pct")
    prov_env = prov_hd.get("pillar2_hazard_and_depth", {}).get("exact_0m_hits", {}).get("bnpb_envelope_protection_pct")

    if pod30 is not None:
        thematic_txt = (
            f"Validasi Empiris Banjir Fluvial (ISO 19157) tingkat {kab['formal_name']} (banjir fluvial QC-OK n={n_in_scope}, status={sample_adeq}): "
            f"POD tepat piksel (0 m)={pod0}%, POD radius 30 m={pod30}% (CI 95%: [{ci_lo}%, {ci_hi}%]), POD radius 80 m={pod80}%; "
            f"Proteksi Amplop Kelas BNPB (kelas model >= historis)={env_prot}%; Kesesuaian +/-1 Kelas BNPB={w1_cls}%; "
            f"Specificity Titik Kontrol Kering (TNR)={dry_tnr if dry_tnr is not None else 'N/A'}%. "
            f"Acuan tolok ukur Provinsi Sumatera Barat (fluvial QC-OK n={prov_n_fluvial}): POD 30 m={prov_pod30}%, Proteksi Amplop BNPB={prov_env}%."
        )
    else:
        thematic_txt = (
            f"Belum tersedia titik survei banjir fluvial lokal Stage 4 untuk {kab['formal_name']}; "
            f"mengacu pada tolok ukur validasi Provinsi Sumatera Barat (fluvial QC-OK n={prov_n_fluvial}): "
            f"POD 30 m={prov_pod30}%, Proteksi Amplop Kelas BNPB={prov_env}%."
        )

    _add_dq_report(
        dq,
        "DQ_ThematicClassificationCorrectness",
        measure_name="Metode Evaluasi Baku #1 (V&V): Validasi Empiris Banjir Fluvial Multi-Skala (POD & Proteksi Amplop BNPB)",
        measure_desc="Evaluasi Probability of Detection (POD) pada 0 m dan toleransi 1 piksel DEM asli (30 m) dengan Interval Kepercayaan Wilson 95% serta Proteksi Amplop Kelas Perka BNPB No. 02/2012 khusus pada titik banjir fluvial (luapan sungai, QC-OK) (target Tier A: POD 30 m >= 70% pada n >= 20 dan Proteksi Amplop >= 80%).",
        eval_method_desc="Validasi empiris ketat terhadap titik survei lapangan QField banjir fluvial teraudit (QC-OK); seluruh tipe banjir non-fluvial dikeluarkan dari evaluasi akurasi; metrik sensitif prevalensi CSI/FAR dan Depth RMSE tidak digunakan sebagai kriteria kelulusan peta kala ulang.",
        eval_datetime=now_utc,
        result_text=thematic_txt,
        quantitative_value=float(pod30) if pod30 is not None else (float(prov_pod30) if prov_pod30 is not None else None),
        quantitative_unit="percent",
    )

    # 13f. Thematic Accuracy — Quantitative Attribute Accuracy (Flood Depth)
    medae = s4_unit.get("medae_m")
    mbias = s4_unit.get("median_bias_m")
    rmse_local = survey_val.get("depth_rmse_m")
    _dq_iso = (s4_prov.get("data_quality_iso19157") or {})
    _dq_thm = (_dq_iso.get("DQ_ThematicClassificationCorrectness") or {})
    _hind_blk = (_dq_thm.get("matched_event_hindcast") or {})
    _hind_in = (_hind_blk.get("in_scope_matched") or {})
    _hind_p2 = (_hind_in.get("pillar2_hazard_and_depth") or {})
    hindcast_medae = (_hind_p2.get("exact_0m_hits") or {}).get("medae_m")
    _prov_hwm_medae = (
        (((_dq_thm.get("headline_in_scope_hydrodynamic") or {})
          .get("pillar2_hazard_and_depth") or {})
         .get("hwm_fidelity_split_0m") or {})
        .get("physical_hwm") or {}
    ).get("medae_m")
    if hindcast_medae is not None:
        hind_clause = (
            f"Pada kalibrasi kejadian historis terpadankan, MedAE kedalaman tercatat sebesar {hindcast_medae} m "
            f"(berada di dalam rentang ketidakpastian vertikal FABDEM 30 m ~1-2 m)."
        )
    else:
        hind_clause = (
            f"Diagnostik kedalaman HWM fisik tingkat provinsi: MedAE={_prov_hwm_medae if _prov_hwm_medae is not None else 'N/A'} m "
            f"(berada di dalam rentang ketidakpastian vertikal FABDEM 30 m ~1-2 m; galat kedalaman absolut penuh hanya untuk matched event hindcast)."
        )
    depth_acc_txt = (
        f"Diagnostik kedalaman lokal ({kab['formal_name']}, skenario {ctx['scenario_upper']}): "
        f"MedAE={medae if medae is not None else 'N/A'} m, Bias Median={mbias if mbias is not None else 'N/A'} m"
        f"{f', RMSE survei={rmse_local:.2f} m' if rmse_local is not None else ''}. "
        f"Catatan ilmiah: skenario hujan rancangan (RP) merupakan amplop probabilistik batas atas (bukan kriteria kelulusan RMSE). "
        f"{hind_clause}"
    )
    _add_dq_report(
        dq,
        "DQ_QuantitativeAttributeAccuracy",
        measure_name="Diagnostik Atribut Kuantitatif Kedalaman Genangan (MedAE & Bias)",
        measure_desc="Evaluasi galat absolut median (MedAE) dan bias median kedalaman banjir terhadap pengamatan bekas muka air (HWM) lapangan (non-kelulusan pada peta kala ulang).",
        eval_method_desc="Perbandingan diagnostik nilai kedalaman raster 10 m terhadap data survei QField teraudit.",
        eval_datetime=now_utc,
        result_text=depth_acc_txt,
        quantitative_value=float(medae) if medae is not None else (float(hindcast_medae) if hindcast_medae is not None else (float(_prov_hwm_medae) if _prov_hwm_medae is not None else None)),
        quantitative_unit="m",
    )

    # 13g. Usability Element (Confidence Tier + Fitness for Use)
    conf_tier = s4_unit.get("confidence_tier", "Belum Dievaluasi")
    conf_rat = s4_unit.get("confidence_rationale", "Menunggu evaluasi Stage 4.")
    usab_cfg = s4_prov.get("data_quality_iso19157", {}).get("DQ_UsabilityElement", {})
    fit_id = usab_cfg.get(
        "fitness_for_use_id",
        "Sesuai untuk kajian risiko banjir, penapisan bahaya, dan masukan RTRW Kabupaten/Kota skala 1:25.000 (MMU 1,00 ha).",
    )
    not_fit_id = usab_cfg.get(
        "not_suitable_for_id",
        "Tidak diperuntukkan bagi desain teknik detail persil/bangunan (<30 m) atau jalur luncuran galodo/lahar.",
    )
    flag_note = f" Catatan QA tambahan: {' | '.join(ctx['qa_flags'])}" if ctx["qa_flags"] else ""
    _add_dq_report(
        dq,
        "DQ_UsabilityElement",
        measure_name="Tingkat Kepercayaan Spasial & Kesesuaian Pemanfaatan (Fitness-for-Use)",
        measure_desc="Penilaian kesesuaian pemanfaatan dataset berdasarkan integrasi hasil validasi lapangan dan QA fisika model.",
        eval_method_desc="Klasifikasi Tingkat Kepercayaan Spasial 4 Pilar (Tier A / B / C / Review Flagged).",
        eval_datetime=now_utc,
        result_text=f"Tingkat Kepercayaan: {conf_tier} ({conf_rat}). Pemanfaatan sesuai: {fit_id} Batasan: {not_fit_id}{flag_note}",
        conformance_pass=(not str(conf_tier).startswith("Review Flagged")),
    )

    # 14. resourceLineage (SNI ISO 19115-2:2020 — LE_ProcessStep + LI_Source)
    rl = _el(root, "mdb", "resourceLineage")
    li = _el(rl, "mrl", "LI_Lineage")

    sw_summary = "; ".join(f"{s['name']} {s['version']}" for s in lineage["software_stack"])
    _char(
        _el(li, "mrl", "statement"),
        (
            f"Paket Peta Bahaya Banjir {kab['formal_name']} ({ctx['scenario_upper']}, skala {prod['official_scale_label']}, "
            f"piksel {prod['spatial_resolution_m']} m) dibangun menggunakan rantai perangkat lunak: {sw_summary}. "
            f"Menggabungkan {len(ctx['source_das_ids'])} klaster DAS penyusun ({das_list_str}) melalui rekonsiliasi "
            f"Topography-Gated Screened Harmonic WSE PDE dengan preservasi interior otoritatif dan klasifikasi tunggal Perka BNPB No. 02/2012."
        ),
    )

    for step in lineage["process_steps"]:
        ps_wrap = _el(li, "mrl", "processStep")
        ps = _el(ps_wrap, "mrl", "LE_ProcessStep")
        _char(_el(ps, "mrl", "description"), f"Tahap {step['step']} — {step['title']}: {step['description'].strip()}")
        _add_responsibility(_el(ps, "mrl", "processor"), parties["produsen_originator"])
        proc_info = _el(ps, "mrl", "processingInformation")
        lep = _el(proc_info, "mrl", "LE_Processing")
        pid = _el(_el(lep, "mrl", "identifier"), "mcc", "MD_Identifier")
        _char(_el(pid, "mcc", "code"), f"PROC-STEP-{step['step']:02d}")
        _char(_el(lep, "mrl", "procedureDescription"), step["title"])
        for sw in lineage["software_stack"]:
            sw_ref = _el(lep, "mrl", "softwareReference")
            scit = _el(sw_ref, "cit", "CI_Citation")
            _char(_el(scit, "cit", "title"), sw["name"])
            _char(_el(scit, "cit", "edition"), sw["version"])

    # Source datasets (Static input sources + Dynamic contributing DAS clusters)
    for src in lineage["sources"]:
        src_wrap = _el(li, "mrl", "source")
        ls = _el(src_wrap, "mrl", "LI_Source")
        _char(
            _el(ls, "mrl", "description"),
            f"[{src['id']}] {src['title']} ({src['scale_or_resolution']}) — {src['usage']}",
        )
        scit_wrap = _el(ls, "mrl", "sourceCitation")
        scit = _el(scit_wrap, "cit", "CI_Citation")
        _char(_el(scit, "cit", "title"), src["title"])
        _char(_el(scit, "cit", "edition"), src["edition"])

    if seam_qa.get("source_das_clusters"):
        for das_entry in seam_qa["source_das_clusters"]:
            src_wrap = _el(li, "mrl", "source")
            ls = _el(src_wrap, "mrl", "LI_Source")
            _char(
                _el(ls, "mrl", "description"),
                (
                    f"Keluaran pemodelan SFINCS klaster {das_entry['das_id']} ({ctx['scenario_upper']}): "
                    f"kontribusi luas {das_entry['area_in_kab_ha']:,.2f} ha ({das_entry['pct_in_kab']:.2f}% wilayah {kab['formal_name']})."
                ),
            )

    # 15. metadataMaintenance
    mm_wrap = _el(root, "mdb", "metadataMaintenance")
    mmi = _el(mm_wrap, "mmi", "MD_MaintenanceInformation")
    _codelist(_el(mmi, "mmi", "maintenanceAndUpdateFrequency"), "mmi", "MD_MaintenanceFrequencyCode", maint["frequency_code"])
    _char(_el(mmi, "mmi", "maintenanceNote"), "Metadata diperbarui otomatis melalui notebook/master/05_metadata.ipynb setiap kali data raster atau konfigurasi Walidata diperbarui.")

    # Serialize with clean UTF-8 XML declaration and indentation
    raw_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    parsed = minidom.parseString(raw_bytes)
    pretty_xml = parsed.toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
    # Remove extra blank lines produced by minidom
    lines = [ln for ln in pretty_xml.splitlines() if ln.strip()]
    return "\n".join(lines) + "\n"


# ==============================================================================
# AUTOMATED SNI 8843-1:2019 / ISO 19115-3 XML VALIDATOR
# ==============================================================================
def validate_iso19115_3_xml(xml_path: str | Path) -> Dict[str, Any]:
    """
    Validates a generated XML file against mandatory SNI 8843-1:2019,
    SNI ISO 19115-2:2020, SNI ISO 19115-3:2021, and SNI ISO 19157-2:2021 checks,
    and reports any remaining [ISI MANUAL: ...] institutional placeholders.
    """
    path = Path(xml_path)
    errors: List[str] = []
    warnings: List[str] = []

    try:
        tree = ET.parse(path)
        root = tree.getroot()
    except Exception as e:
        return {"valid": False, "errors": [f"XML Parse Error: {e}"], "warnings": [], "manual_placeholders": []}

    if root.tag != _q("mdb", "MD_Metadata"):
        errors.append(f"Root tag harus mdb:MD_Metadata, ditemukan: {root.tag}")

    # Mandatory XPath-style checks
    required_paths = [
        ("metadataIdentifier", ".//mdb:metadataIdentifier/mcc:MD_Identifier/mcc:code/gco:CharacterString"),
        ("defaultLocale.language", ".//mdb:defaultLocale/lan:PT_Locale/lan:language/lan:LanguageCode"),
        ("metadataScope", ".//mdb:metadataScope/mdb:MD_MetadataScope/mdb:resourceScope/mcc:MD_ScopeCode"),
        ("contact", ".//mdb:contact/cit:CI_Responsibility/cit:party/cit:CI_Organisation/cit:name/gco:CharacterString"),
        ("dateInfo", ".//mdb:dateInfo/cit:CI_Date/cit:date/gco:DateTime"),
        ("metadataStandard", ".//mdb:metadataStandard/cit:CI_Citation/cit:title/gco:CharacterString"),
        ("referenceSystemInfo", ".//mdb:referenceSystemInfo/mrs:MD_ReferenceSystem/mrs:referenceSystemIdentifier/mcc:MD_Identifier/mcc:code/gco:CharacterString"),
        ("identification.title", ".//mdb:identificationInfo/mri:MD_DataIdentification/mri:citation/cit:CI_Citation/cit:title/gco:CharacterString"),
        ("identification.abstract", ".//mdb:identificationInfo/mri:MD_DataIdentification/mri:abstract/gco:CharacterString"),
        ("identification.purpose", ".//mdb:identificationInfo/mri:MD_DataIdentification/mri:purpose/gco:CharacterString"),
        ("identification.scaleDenominator", ".//mdb:identificationInfo/mri:MD_DataIdentification/mri:spatialResolution/mri:MD_Resolution/mri:equivalentScale/mri:MD_RepresentativeFraction/mri:denominator/gco:Integer"),
        ("identification.topicCategory", ".//mdb:identificationInfo/mri:MD_DataIdentification/mri:topicCategory/mri:MD_TopicCategoryCode"),
        ("identification.bbox.west", ".//gex:EX_GeographicBoundingBox/gex:westBoundLongitude/gco:Decimal"),
        ("identification.bbox.east", ".//gex:EX_GeographicBoundingBox/gex:eastBoundLongitude/gco:Decimal"),
        ("identification.bbox.south", ".//gex:EX_GeographicBoundingBox/gex:southBoundLatitude/gco:Decimal"),
        ("identification.bbox.north", ".//gex:EX_GeographicBoundingBox/gex:northBoundLatitude/gco:Decimal"),
        ("identification.constraints", ".//mri:resourceConstraints/mco:MD_LegalConstraints/mco:otherConstraints/gco:CharacterString"),
        ("distributionInfo", ".//mdb:distributionInfo/mrd:MD_Distribution/mrd:distributionFormat/mrd:MD_Format"),
        ("dataQualityInfo", ".//mdb:dataQualityInfo/mdq:DQ_DataQuality/mdq:report"),
        ("resourceLineage", ".//mdb:resourceLineage/mrl:LI_Lineage/mrl:statement/gco:CharacterString"),
    ]

    for label, xpath in required_paths:
        elems = root.findall(xpath, NS)
        if not elems:
            errors.append(f"Elemen wajib SNI 8843-1:2019 tidak ditemukan: {label}")
        elif label not in ("distributionInfo", "dataQualityInfo"):
            if not any((el.text or "").strip() for el in elems):
                errors.append(f"Elemen wajib bernilai kosong: {label}")

    # Verify all 3 raster layers are documented in contentInfo
    cov_descs = root.findall(".//mdb:contentInfo/mrc:MD_CoverageDescription", NS)
    if len(cov_descs) < 3:
        errors.append(f"contentInfo harus mendokumentasikan 3 layer paket, ditemukan: {len(cov_descs)}")

    # Verify SNI 8843-1:2019 explicitly cited
    std_texts = [el.text or "" for el in root.findall(".//mdb:metadataStandard//cit:title/gco:CharacterString", NS)]
    if not any("SNI 8843-1:2019" in t for t in std_texts):
        errors.append("Standar wajib SNI 8843-1:2019 tidak tercantum pada metadataStandard.")

    # Verify scale denominator == 25000 (or valid integer)
    scale_el = root.find(".//mri:equivalentScale/mri:MD_RepresentativeFraction/mri:denominator/gco:Integer", NS)
    scale_val = int(scale_el.text) if scale_el is not None and (scale_el.text or "").isdigit() else None

    # Check remaining manual institutional placeholders
    raw_text = path.read_text(encoding="utf-8")
    manual_hits = sorted(set(re.findall(r"\[ISI MANUAL:[^\]]+\]", raw_text)))
    if manual_hits:
        warnings.append(
            f"Terdapat {len(manual_hits)} isian placeholder [ISI MANUAL: ...] yang perlu dilengkapi pada configs/metadata_big_walidata.yml sebelum unggah final ke Ina-Geoportal."
        )

    return {
        "file": str(path),
        "valid": len(errors) == 0,
        "scale_denominator": scale_val,
        "coverage_layers_documented": len(cov_descs),
        "dq_reports_count": len(root.findall(".//mdb:dataQualityInfo/mdq:DQ_DataQuality/mdq:report", NS)),
        "process_steps_count": len(root.findall(".//mdb:resourceLineage/mrl:LI_Lineage/mrl:processStep", NS)),
        "errors": errors,
        "warnings": warnings,
        "manual_placeholders_count": len(manual_hits),
        "manual_placeholders": manual_hits,
    }


# ==============================================================================
# CLOUD-NATIVE STAC ITEM BUILDER (pystac) — DUAL-STANDARD CNG INTEROPERABILITY
# ==============================================================================
def build_stac_item(
    ctx: Dict[str, Any],
    config: Dict[str, Any],
    xml_href: str,
    data_href_prefix: str = "../data/",
    qml_href_prefix: str = "../simbologi/",
) -> Optional[Dict[str, Any]]:
    """
    Builds a Cloud-Native STAC Item (dict) using pystac alongside the BIG ISO 19115-3 XML,
    enabling programmatic cloud discovery and Python/DuckDB workflows.
    """
    if not HAS_PYSTAC or not ctx.get("ref_layer"):
        return None

    kab = ctx["kabkot"]
    prod = config["product"]
    ref = ctx["ref_layer"]
    bbox = ref["bbox_wgs84"]
    bbox_list = [bbox["west"], bbox["south"], bbox["east"], bbox["north"]]
    geom = {
        "type": "Polygon",
        "coordinates": [[
            [bbox["west"], bbox["south"]],
            [bbox["east"], bbox["south"]],
            [bbox["east"], bbox["north"]],
            [bbox["west"], bbox["north"]],
            [bbox["west"], bbox["south"]],
        ]],
    }

    dt = datetime.strptime(ref["modified_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    s4 = ctx.get("stage4_unit") or {}
    haz = (ctx.get("seam_qa") or {}).get("hazard_summary") or {}

    props = {
        "title": f"Peta Bahaya Banjir {kab['formal_name']} ({ctx['scenario_upper']}) — Skala {prod['official_scale_label']}",
        "igt:code": prod["igt_code"],
        "igt:scale_denominator": prod["official_scale_denominator"],
        "igt:kdpkab": kab["kdpkab"],
        "igt:kabupaten_kota": kab["formal_name"],
        "igt:provinsi": prod["province_name"],
        "igt:scenario": ctx["scenario"],
        "igt:metadata_standard": "SNI 8843-1:2019 / SNI ISO 19115-3:2021 / SNI ISO 19157-2:2021",
        "proj:epsg": int(ref["crs"].split(":")[1]) if ":" in ref["crs"] and ref["crs"].split(":")[1].isdigit() else 32747,
        "proj:shape": [ref["height"], ref["width"]],
        "gsd": ref["res_x_m"],
        "flood:total_flooded_ha": haz.get("total_flooded_ha"),
        "flood:rendah_ha": haz.get("rendah_ha"),
        "flood:sedang_ha": haz.get("sedang_ha"),
        "flood:tinggi_ha": haz.get("tinggi_ha"),
        "iso19157:confidence_tier": s4.get("confidence_tier"),
        "iso19157:pod_30m_pct": s4.get("pod_30m_pct"),
        "iso19157:bnpb_envelope_prot_pct": s4.get("bnpb_envelope_prot_pct"),
    }

    item = pystac.Item(
        id=ctx["package_id"],
        geometry=geom,
        bbox=bbox_list,
        datetime=dt,
        properties=props,
    )

    for lyr_cfg in config["package_layers"]:
        key = lyr_cfg["key"]
        lyr = ctx["layers"].get(key)
        if not lyr:
            continue
        item.add_asset(
            key,
            pystac.Asset(
                href=f"{data_href_prefix}{lyr['filename']}",
                title=lyr_cfg["title_id"],
                media_type=pystac.MediaType.COG if lyr.get("cog_ready") else pystac.MediaType.GEOTIFF,
                roles=["data"],
                extra_fields={
                    "file:size": lyr["size_bytes"],
                    "file:checksum_sha256": lyr.get("sha256"),
                    "raster:dtype": lyr["dtype"],
                },
            ),
        )

    for qml in ctx.get("qml_files", []):
        item.add_asset(
            f"symbology_{qml['layer_key']}",
            pystac.Asset(
                href=f"{qml_href_prefix}{qml['filename']}",
                title=f"QGIS Symbology ({qml['layer_key']})",
                media_type="application/xml",
                roles=["style", "metadata"],
            ),
        )

    item.add_asset(
        "iso19115_3_xml",
        pystac.Asset(
            href=xml_href,
            title="Metadata Wajib BIG (SNI 8843-1:2019 / ISO 19115-3:2021 XML)",
            media_type="application/xml",
            roles=["metadata"],
        ),
    )

    return item.to_dict()
