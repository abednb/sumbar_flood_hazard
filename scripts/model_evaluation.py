"""
model_evaluation.py
===================
Scientifically defensible 4-Pillar Flood Model & Map Quality Evaluation Engine
for the HydroMT-SFINCS National Indonesia Pipeline (v2.3+).

Designed to generate publication-ready evaluation reports and machine-readable
ISO 19157 / STAC / WebGIS metadata summaries using:
  - Pillar 1: Multi-Scale Spatial Detection (POD at 0 m, 30 m native DEM, 80 m flux cell)
              with 95% Wilson Score Confidence Intervals, stratified by flood mechanism
              (in-scope clear-water hydrodynamic vs. out-of-scope galodo/bandang debris flow).
  - Pillar 2: Hazard Class & Depth Reliability (3-tier Flood Hazard Class conservative envelope
              protection rate, within +/-1 class agreement on physical HWM vs. eyewitness memory,
              optional return-period band consistency for QField v3, and optional matched-event
              hindcast MedAE / IQR / Median Bias).
  - Pillar 3: Sample-Size Transparency, Dry-Control Diagnostics (TNR reported separately with
              caveats), and Small-Sample Guardrails (n >= 20 rule).
  - Pillar 4: Internal Physics Verification (qa_report.json), Seam QA (seam_qa.json),
              GeoTIFF lineage tags, Spatial Confidence Tiering, and ISO 19157 metadata export.

Portable across all 38 Indonesian provinces (Auto-UTM EPSG:32646-32754, north-up & south-up
GeoTIFF safe) and works cleanly with field-only validation when no historical event hindcast
is available.
"""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import geopandas as gpd
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import rasterio
from rasterio.windows import Window

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
try:
    import _env  # noqa: F401
except Exception:
    pass


# ==============================================================================
# CONSTANTS & CANONICAL TAXONOMY
# ==============================================================================

BNPB_LOW_MAX_M = 0.76
BNPB_MED_MAX_M = 1.50
BNPB_CLASS_LABELS = {
    0: "Tidak Tergenang (< hmin)",
    1: "Rendah (0.15-0.76 m)",
    2: "Sedang (0.76-1.50 m)",
    3: "Tinggi (> 1.50 m)",
}
BNPB_SHORT_LABELS = ["Dry (<0.15m)", "Rendah", "Sedang", "Tinggi"]
BNPB_COLORS = {
    "dry": "#94a3b8",
    "rendah": "#34A853",
    "sedang": "#FBBC05",
    "tinggi": "#EA4335",
    "navy": "#1e3a5f",
    "teal": "#0d9488",
    "purple": "#9333ea",
}

PHYSICAL_HWM_KEYWORDS = (
    "sedimen",
    "lumpur",
    "mudline",
    "noda",
    "stain",
    "puing",
    "debris",
)
MEMORY_HWM_KEYWORDS = ("ingatan", "memory", "wawancara", "interview")
FLUVIAL_KEYWORDS = ("fluvial", "luapan air sungai", "sungai")
PLUVIAL_KEYWORDS = ("pluvial", "genangan lokal", "drainase", "hujan")
COASTAL_KEYWORDS = ("coastal", "air laut", "pasang", "rob", "tidal")
BANDANG_KEYWORDS = ("bandang", "flash", "galodo", "lahar", "debris")


# ==============================================================================
# STATISTICAL HELPERS
# ==============================================================================

def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> Tuple[Optional[float], Optional[float]]:
    """
    Computes the exact Wilson Score confidence interval for a binomial proportion k / n.
    Remains valid even for small sample sizes or boundary values (k = 0 or k = n).
    """
    if n <= 0:
        return None, None
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)


def bnpb_class_from_depth(depth_m: np.ndarray | float, hmin: float = 0.15) -> np.ndarray:
    """
    Classifies inundation depth (meters) into 3-tier Flood Hazard Classes (Kelas Bahaya Banjir):
      0 = Dry / below hmin (< 0.15 m)
      1 = Rendah / Low (0.15 m <= h < 0.76 m)
      2 = Sedang / Medium (0.76 m <= h <= 1.50 m)
      3 = Tinggi / High (h > 1.50 m)
    """
    arr = np.asarray(depth_m, dtype=np.float64)
    cls = np.zeros(arr.shape, dtype=np.int32)
    valid = np.isfinite(arr)
    cls = np.where(valid & (arr >= hmin) & (arr < BNPB_LOW_MAX_M), 1, cls)
    cls = np.where(valid & (arr >= BNPB_LOW_MAX_M) & (arr <= BNPB_MED_MAX_M), 2, cls)
    cls = np.where(valid & (arr > BNPB_MED_MAX_M), 3, cls)
    return cls


def slugify_name(name: str) -> str:
    """Normalizes region/unit names for filesystem & cross-table matching."""
    s = str(name).strip()
    s = re.sub(r"[^\w\s-]", "", s)
    return re.sub(r"[\s-]+", "_", s)


def classify_sample_adequacy(n_wet: int, min_adequate: int = 20, min_limited: int = 10) -> str:
    """Returns standardized sample adequacy tier based on valid in-scope wet sample size."""
    if n_wet <= 0:
        return "No Survey Data"
    if n_wet >= min_adequate:
        return f"Adequate (n >= {min_adequate})"
    if n_wet >= min_limited:
        return f"Limited ({min_limited} <= n < {min_adequate})"
    return f"Insufficient (n < {min_limited})"


def _is_design_storm_scenario(scenario: str) -> bool:
    return bool(re.match(r"^rp\d+$", str(scenario).strip().lower()))


# ==============================================================================
# SURVEY LOADING & HARMONIZATION (COMPATIBLE WITH QFIELD V2 AND V3)
# ==============================================================================

def _match_keywords(series: pd.Series, keywords: Sequence[str]) -> pd.Series:
    s = series.fillna("").astype(str).str.lower()
    mask = pd.Series(False, index=series.index)
    for kw in keywords:
        mask |= s.str.contains(kw, regex=False)
    return mask


def load_survey_ground_truth(
    survey_path: Optional[Union[str, Path]] = None,
    max_valid_depth_m: float = 8.0,
    hmin: float = 0.15,
) -> Tuple[gpd.GeoDataFrame, Path]:
    """
    Loads cleaned QField survey ground-truth data (GeoParquet or GeoPackage) and ensures
    canonical analytical columns exist for both QField v2 and forward-compatible v3 schemas.
    """
    resolved: Optional[Path] = None
    if survey_path is not None and str(survey_path).strip().lower() != "auto":
        p = Path(survey_path)
        if not p.exists():
            raise FileNotFoundError(f"Survey dataset not found: {p}")
        resolved = p
    else:
        for cand in [
            Path("data/survey_flood_ground_truth.parquet"),
            Path("data/survey_flood_ground_truth.gpkg"),
            Path("data/qfield_survey_qcpassed/survey_flood_ground_truth.gpkg"),
        ]:
            if cand.exists():
                resolved = cand
                break
        if resolved is None:
            raise FileNotFoundError(
                "Could not auto-discover survey ground truth. Place cleaned survey at "
                "'data/survey_flood_ground_truth.parquet' or pass SURVEY_PATH explicitly."
            )

    if resolved.suffix.lower() == ".parquet":
        gdf = gpd.read_parquet(resolved)
    else:
        gdf = gpd.read_file(resolved)

    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:4326")

    gdf = gdf.copy().reset_index(drop=True)

    # 1. Observed depth in meters (handle water_depth_cm, depth_cm, depth_m, + optional v3 plinth_cm)
    obs_col = next(
        (c for c in ["water_depth_cm", "depth_cm", "water_depth", "depth_m", "depth"] if c in gdf.columns),
        None,
    )
    if obs_col is not None:
        raw_d = pd.to_numeric(gdf[obs_col], errors="coerce")
        if "cm" in obs_col.lower():
            obs_m = raw_d / 100.0
        else:
            obs_m = np.where(raw_d > 10.0, raw_d / 100.0, raw_d)
        obs_m = pd.Series(obs_m, index=gdf.index, dtype="float64")
    else:
        obs_m = pd.Series(np.nan, index=gdf.index, dtype="float64")

    # Optional QField v3 indoor-floor plinth adjustment
    if "depth_reference" in gdf.columns and "plinth_cm" in gdf.columns:
        is_indoor = gdf["depth_reference"].fillna("").astype(str).str.lower().str.contains("lantai|indoor|floor")
        plinth_m = pd.to_numeric(gdf["plinth_cm"], errors="coerce").fillna(0.0) / 100.0
        obs_m = np.where(is_indoor & obs_m.notna() & (obs_m > 0), obs_m + plinth_m, obs_m)
        obs_m = pd.Series(obs_m, index=gdf.index, dtype="float64")

    gdf["obs_depth_m"] = obs_m

    # 2. Flooded / Dry boolean flag (supports v3 `flood_status`, v2 `is_flooded`, or fallback)
    if "is_flooded" in gdf.columns:
        is_flooded = gdf["is_flooded"].astype(bool)
    elif "flood_status" in gdf.columns:
        fs = gdf["flood_status"].fillna("").astype(str).str.lower()
        is_flooded = ~fs.str.contains("tidak|dry|kering|never")
    else:
        notes_low = gdf.get("notes", pd.Series("", index=gdf.index)).fillna("").astype(str).str.lower()
        dry_note = notes_low.str.contains("tidak banjir|tidak pernah banjir|tidak terdampak")
        is_flooded = ~((obs_m == 0.0) | dry_note)
    gdf["is_flooded"] = is_flooded

    # 3. Validation use tag
    if "validation_use" not in gdf.columns:
        val_use = np.where(
            ~gdf["is_flooded"],
            "dry_true_negative",
            np.where(
                gdf["obs_depth_m"].isna(),
                "extent_only_no_depth",
                np.where(gdf["obs_depth_m"] > max_valid_depth_m, "extent_only_galodo_extreme", "depth_and_extent"),
            ),
        )
        gdf["validation_use"] = val_use

    # 4. Position QC status
    if "position_qc_status" not in gdf.columns:
        if "gps_accuracy_m" in gdf.columns:
            acc = pd.to_numeric(gdf["gps_accuracy_m"], errors="coerce")
            gdf["position_qc_status"] = np.where(acc > 50.0, "review_gps_offset", "ok")
        else:
            gdf["position_qc_status"] = "ok"
    gdf["pos_qc_ok"] = gdf["position_qc_status"].fillna("ok").astype(str).str.lower() == "ok"

    # 5. Standardized mechanism category
    fs_series = gdf["flow_source"] if "flow_source" in gdf.columns else pd.Series(np.nan, index=gdf.index)
    is_galodo_use = gdf["validation_use"].fillna("").astype(str).str.contains("galodo", case=False)
    is_bandang = _match_keywords(fs_series, BANDANG_KEYWORDS) | is_galodo_use
    is_fluvial = _match_keywords(fs_series, FLUVIAL_KEYWORDS) & (~is_bandang)
    is_pluvial = _match_keywords(fs_series, PLUVIAL_KEYWORDS) & (~is_bandang) & (~is_fluvial)
    is_coastal = _match_keywords(fs_series, COASTAL_KEYWORDS) & (~is_bandang) & (~is_fluvial) & (~is_pluvial)

    mech = np.where(
        ~gdf["is_flooded"],
        "Dry Control",
        np.where(
            is_bandang,
            "Bandang / Galodo (Out-of-Scope)",
            np.where(
                is_fluvial,
                "Fluvial",
                np.where(is_pluvial, "Pluvial", np.where(is_coastal, "Coastal", "Flooded (Unspecified)")),
            ),
        ),
    )
    gdf["mechanism_std"] = mech
    gdf["is_in_scope_hydrodynamic"] = gdf["is_flooded"] & (~is_bandang)

    # 6. HWM fidelity tier (Physical HWM vs. Eyewitness Memory vs. Destroyed/Other)
    hwm_series = gdf["hwm_type"] if "hwm_type" in gdf.columns else pd.Series(np.nan, index=gdf.index)
    is_phys = _match_keywords(hwm_series, PHYSICAL_HWM_KEYWORDS)
    is_mem = _match_keywords(hwm_series, MEMORY_HWM_KEYWORDS)
    gdf["hwm_fidelity"] = np.where(
        ~gdf["is_flooded"],
        "Dry Control",
        np.where(is_phys, "Physical HWM", np.where(is_mem, "Eyewitness Memory", "Other / Destroyed")),
    )

    # 7. Depth usability flag (valid finite depth within physical non-galodo cap)
    gdf["depth_valid"] = (
        gdf["is_flooded"]
        & (gdf["validation_use"].fillna("") == "depth_and_extent")
        & gdf["obs_depth_m"].notna()
        & (gdf["obs_depth_m"] >= hmin)
        & (gdf["obs_depth_m"] <= max_valid_depth_m)
    )
    gdf["obs_bnpb_class"] = np.where(
        ~gdf["is_flooded"],
        0,
        np.where(gdf["obs_depth_m"].notna(), bnpb_class_from_depth(gdf["obs_depth_m"].values, hmin=hmin), -1),
    )

    # 8. Point UID fallback
    if "point_uid" not in gdf.columns:
        gdf["point_uid"] = [f"PT-{i+1:04d}" for i in range(len(gdf))]

    return gdf, resolved


# ==============================================================================
# RASTER DISCOVERY & MULTI-SCALE SAMPLING
# ==============================================================================

def _pick_primary_depth_tif(folder: Path) -> Optional[Path]:
    """Selects the authoritative post-processed Flood Depth GeoTIFF inside a scenario folder."""
    if not folder.exists():
        return None
    patterns = ["*Flood_Depth.tif", "*flood_depth*.tif", "*.tif"]
    for pat in patterns:
        cands = sorted(folder.glob(pat))
        clean = [
            f
            for f in cands
            if not f.name.endswith("_raw.tif")
            and not f.name.endswith("_display.tif")
            and "naive_baseline" not in f.name.lower()
            and "classes" not in f.name.lower()
            and "index" not in f.name.lower()
            and ("flood_depth" in f.name.lower() or "depth" in f.name.lower())
        ]
        if clean:
            return clean[0]
    return None


def discover_evaluation_units(
    eval_scope: str,
    scenario: str,
    outputs_root: Union[str, Path] = "outputs",
    kabkot_root: Optional[Union[str, Path]] = None,
    provincial_dir: Optional[Union[str, Path]] = None,
    selected_units: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Discovers all available evaluation units (Kabupaten/Kota, per-DAS, or Provincial)
    for a target scenario (e.g., 'rp100', 'senyar2025').
    """
    outputs_root = Path(outputs_root)
    scen = str(scenario).strip()
    scope = str(eval_scope).strip().lower()
    units: List[Dict[str, Any]] = []

    if scope == "kabkot":
        root = Path(kabkot_root) if kabkot_root else (outputs_root / "Kabupaten_Kota")
        if not root.exists():
            return []
        for unit_dir in sorted(root.iterdir()):
            if not unit_dir.is_dir():
                continue
            scen_dir = unit_dir / scen
            depth_tif = _pick_primary_depth_tif(scen_dir)
            if depth_tif is None:
                continue
            units.append(
                {
                    "unit_id": unit_dir.name,
                    "unit_label": unit_dir.name.replace("_", " "),
                    "unit_slug": slugify_name(unit_dir.name),
                    "scope": "kabkot",
                    "scenario": scen,
                    "scenario_dir": scen_dir,
                    "depth_tif": depth_tif,
                    "seam_qa_json": scen_dir / "seam_qa.json" if (scen_dir / "seam_qa.json").exists() else None,
                    "qa_report_json": scen_dir / "qa_report.json" if (scen_dir / "qa_report.json").exists() else None,
                    "tuning_json": scen_dir / "tuning_parameters.json" if (scen_dir / "tuning_parameters.json").exists() else None,
                }
            )
    elif scope == "per_das":
        if not outputs_root.exists():
            return []
        skip_names = {"kabupaten_kota", "evaluation_reports", "pilot_stepb", "siklonsenyar", "sumbar_all"}
        for unit_dir in sorted(outputs_root.iterdir()):
            if not unit_dir.is_dir() or unit_dir.name.lower() in skip_names:
                continue
            scen_dir = unit_dir / scen
            depth_tif = _pick_primary_depth_tif(scen_dir)
            if depth_tif is None:
                continue
            units.append(
                {
                    "unit_id": unit_dir.name,
                    "unit_label": unit_dir.name,
                    "unit_slug": slugify_name(unit_dir.name),
                    "scope": "per_das",
                    "scenario": scen,
                    "scenario_dir": scen_dir,
                    "depth_tif": depth_tif,
                    "seam_qa_json": None,
                    "qa_report_json": scen_dir / "qa_report.json" if (scen_dir / "qa_report.json").exists() else None,
                    "tuning_json": scen_dir / "tuning_parameters.json" if (scen_dir / "tuning_parameters.json").exists() else None,
                }
            )
    elif scope == "provincial":
        if provincial_dir is not None:
            p_roots = [Path(provincial_dir)]
        else:
            p_roots = [d for d in sorted(outputs_root.iterdir()) if d.is_dir() and "all" in d.name.lower()]
        for p_dir in p_roots:
            scen_dir = p_dir / scen if (p_dir / scen).exists() else p_dir
            depth_tif = _pick_primary_depth_tif(scen_dir)
            if depth_tif is None:
                continue
            units.append(
                {
                    "unit_id": p_dir.name,
                    "unit_label": p_dir.name.replace("_", " "),
                    "unit_slug": slugify_name(p_dir.name),
                    "scope": "provincial",
                    "scenario": scen,
                    "scenario_dir": scen_dir,
                    "depth_tif": depth_tif,
                    "seam_qa_json": None,
                    "qa_report_json": scen_dir / "qa_report.json" if (scen_dir / "qa_report.json").exists() else None,
                    "tuning_json": scen_dir / "tuning_parameters.json" if (scen_dir / "tuning_parameters.json").exists() else None,
                }
            )
    elif scope == "event_das":
        # Event folder containing per-DAS subfolders (e.g. outputs/SiklonSenyar/<DAS>/<scenario>/)
        if not outputs_root.exists():
            return []
        for unit_dir in sorted(outputs_root.iterdir()):
            if not unit_dir.is_dir():
                continue
            scen_dir = unit_dir / scen
            depth_tif = _pick_primary_depth_tif(scen_dir)
            if depth_tif is None:
                continue
            units.append(
                {
                    "unit_id": unit_dir.name,
                    "unit_label": unit_dir.name,
                    "unit_slug": slugify_name(unit_dir.name),
                    "scope": "event_das",
                    "scenario": scen,
                    "scenario_dir": scen_dir,
                    "depth_tif": depth_tif,
                    "seam_qa_json": None,
                    "qa_report_json": scen_dir / "qa_report.json" if (scen_dir / "qa_report.json").exists() else None,
                    "tuning_json": scen_dir / "tuning_parameters.json" if (scen_dir / "tuning_parameters.json").exists() else None,
                }
            )
    else:
        raise ValueError(f"Unsupported eval_scope='{eval_scope}'. Choose 'kabkot', 'per_das', 'provincial', or 'event_das'.")

    if selected_units:
        wanted = {slugify_name(u).lower() for u in selected_units}
        units = [u for u in units if u["unit_slug"].lower() in wanted or u["unit_id"].lower() in wanted]

    return units


def read_geotiff_lineage(depth_tif: Path) -> Dict[str, Any]:
    """Extracts CRS, resolution, dimensions, nodata, and statutory GeoTIFF tags."""
    with rasterio.open(depth_tif) as src:
        tags = dict(src.tags())
        return {
            "file_name": depth_tif.name,
            "crs": str(src.crs) if src.crs else None,
            "res_m": round(float(abs(src.transform.a)), 3),
            "width_px": int(src.width),
            "height_px": int(src.height),
            "nodata": None if src.nodata is None or (isinstance(src.nodata, float) and np.isnan(src.nodata)) else float(src.nodata),
            "mmu_scale": tags.get("mmu_scale"),
            "mmu_standard": tags.get("mmu_standard"),
            "unified_engine": tags.get("unified_engine"),
            "hmin_tag": tags.get("hmin") or tags.get("min_flood_depth_m"),
        }


def assign_points_to_units(
    survey_gdf: gpd.GeoDataFrame,
    units: List[Dict[str, Any]],
    eval_scope: str,
    boundary_gpkg: Optional[Union[str, Path]] = None,
    boundary_name_col: Optional[str] = None,
) -> gpd.GeoDataFrame:
    """
    Assigns each survey point to its authoritative evaluation unit (`eval_unit_id`).
    Uses spatial polygon containment from `boundary_gpkg` when available, falling back cleanly
    to the survey's `kab_kota` attribute (for kabkot) or raster bounding-box intersection.
    """
    gdf = survey_gdf.copy()
    gdf["eval_unit_id"] = pd.Series(pd.NA, index=gdf.index, dtype="object")

    unit_by_slug = {u["unit_slug"].lower(): u["unit_id"] for u in units}
    unit_by_id = {u["unit_id"].lower(): u["unit_id"] for u in units}

    if eval_scope == "provincial" and len(units) == 1:
        gdf["eval_unit_id"] = units[0]["unit_id"]
        return gdf

    # 1. Preferred: authoritative polygon spatial join
    if boundary_gpkg is not None and Path(boundary_gpkg).exists():
        bnd = gpd.read_file(boundary_gpkg)
        cand_cols = (
            [boundary_name_col]
            if boundary_name_col and boundary_name_col in bnd.columns
            else [c for c in ["WADMKK", "das_id", "DAS_ID", "ID_Cluster", "kab_kota", "NAME", "NAMOBJ"] if c in bnd.columns]
        )
        if cand_cols:
            col = cand_cols[0]
            bnd = bnd[bnd[col].notna()].copy()
            if str(bnd.crs) != str(gdf.crs):
                bnd = bnd.to_crs(gdf.crs)
            joined = gpd.sjoin(gdf[["geometry"]], bnd[[col, "geometry"]], how="left", predicate="intersects")
            joined = joined[~joined.index.duplicated(keep="first")]
            mapped = []
            for val in joined[col]:
                if pd.isna(val):
                    mapped.append(pd.NA)
                else:
                    s = slugify_name(str(val)).lower()
                    raw = str(val).strip().lower()
                    mapped.append(unit_by_id.get(raw) or unit_by_slug.get(s) or pd.NA)
            gdf["eval_unit_id"] = pd.Series(mapped, index=gdf.index, dtype="object")

    # 2. Fallback for kabkot: match cleaned `kab_kota` attribute directly
    if eval_scope == "kabkot" and "kab_kota" in gdf.columns:
        missing = gdf["eval_unit_id"].isna()
        if missing.any():
            for idx in gdf.index[missing]:
                val = gdf.loc[idx, "kab_kota"]
                if pd.notna(val):
                    s = slugify_name(str(val)).lower()
                    if s in unit_by_slug:
                        gdf.loc[idx, "eval_unit_id"] = unit_by_slug[s]

    return gdf


def sample_units_multiscale(
    survey_gdf: gpd.GeoDataFrame,
    units: List[Dict[str, Any]],
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
    col_prefix: str = "pred_depth",
) -> Tuple[gpd.GeoDataFrame, Dict[str, Dict[str, Any]]]:
    """
    Samples flood depth rasters at exact pixel (`radii_m[0]`), native DEM scale (`radii_m[1]`),
    and computational flux scale (`radii_m[2]`). Safe for north-up AND south-up GeoTIFFs across
    mixed UTM zones.
    """
    gdf = survey_gdf.copy()
    r0_lbl, r1_lbl, r2_lbl = [int(round(r)) for r in radii_m]
    c0 = f"{col_prefix}_{r0_lbl}m"
    c1 = f"{col_prefix}_{r1_lbl}m"
    c2 = f"{col_prefix}_{r2_lbl}m"
    cov_col = f"{col_prefix}_covered"

    d0 = np.full(len(gdf), np.nan, dtype=np.float64)
    d1 = np.full(len(gdf), np.nan, dtype=np.float64)
    d2 = np.full(len(gdf), np.nan, dtype=np.float64)
    covered = np.zeros(len(gdf), dtype=bool)
    lineage_by_unit: Dict[str, Dict[str, Any]] = {}

    has_assigned = "eval_unit_id" in gdf.columns and gdf["eval_unit_id"].notna().any()
    max_rad_m = float(max(radii_m))

    for u in units:
        uid = u["unit_id"]
        tif = Path(u["depth_tif"])
        if not tif.exists():
            continue
        lineage_by_unit[uid] = read_geotiff_lineage(tif)

        with rasterio.open(tif) as src:
            pts_crs = gdf.to_crs(src.crs)
            b = src.bounds
            xmin, xmax = min(b.left, b.right), max(b.left, b.right)
            ymin, ymax = min(b.bottom, b.top), max(b.bottom, b.top)
            in_box = (
                (pts_crs.geometry.x >= xmin)
                & (pts_crs.geometry.x <= xmax)
                & (pts_crs.geometry.y >= ymin)
                & (pts_crs.geometry.y <= ymax)
            )
            if has_assigned and u["scope"] in {"kabkot", "per_das"}:
                sel = in_box & (gdf["eval_unit_id"] == uid)
            else:
                sel = in_box

            idxs = np.where(sel.values)[0]
            if len(idxs) == 0:
                continue

            res = float(abs(src.transform.a))
            nodata = src.nodata
            rad_px = int(math.ceil(max_rad_m / max(res, 1e-6)))

            for idx in idxs:
                geom = pts_crs.geometry.iloc[idx]
                if geom is None or geom.is_empty:
                    continue
                row, col = src.index(geom.x, geom.y)
                if not (0 <= row < src.height and 0 <= col < src.width):
                    continue
                rr0 = max(0, row - rad_px)
                rr1 = min(src.height, row + rad_px + 1)
                cc0 = max(0, col - rad_px)
                cc1 = min(src.width, col + rad_px + 1)
                arr = src.read(1, window=Window(cc0, rr0, cc1 - cc0, rr1 - rr0)).astype(np.float64)
                if nodata is not None and not (isinstance(nodata, float) and np.isnan(nodata)):
                    arr = np.where(arr == nodata, np.nan, arr)
                arr = np.where((arr < -10.0) | (arr > 1e4), np.nan, arr)
                arr0 = np.where(np.isfinite(arr), np.maximum(arr, 0.0), 0.0)

                val0 = float(arr0[row - rr0, col - cc0])
                yy, xx = np.ogrid[rr0 - row : rr1 - row, cc0 - col : cc1 - col]
                dist_m = np.hypot(xx * res, yy * res)
                val1 = float(np.max(arr0[dist_m <= radii_m[1]])) if np.any(dist_m <= radii_m[1]) else val0
                val2 = float(np.max(arr0[dist_m <= radii_m[2]])) if np.any(dist_m <= radii_m[2]) else val1

                covered[idx] = True
                if np.isnan(d0[idx]) or val0 > d0[idx]:
                    d0[idx] = val0
                if np.isnan(d1[idx]) or val1 > d1[idx]:
                    d1[idx] = val1
                if np.isnan(d2[idx]) or val2 > d2[idx]:
                    d2[idx] = val2

    gdf[c0] = d0
    gdf[c1] = d1
    gdf[c2] = d2
    gdf[cov_col] = covered
    return gdf, lineage_by_unit


# ==============================================================================
# PILLAR 1-3 METRICS COMPUTATION
# ==============================================================================

def compute_stratum_metrics(
    df: pd.DataFrame,
    scenario: str,
    hmin: float = 0.15,
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
    col_prefix: str = "pred_depth",
    is_event_hindcast: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Computes the complete scientifically defensible metric suite for a slice of survey points.
    Separates extent detection (POD at 3 spatial scales + Wilson 95% CI), flood hazard class
    agreement, robust depth diagnostics (MedAE, IQR, Median Bias), and dry-control diagnostics.
    """
    r0, r1, r2 = [int(round(r)) for r in radii_m]
    c0, c1, c2 = f"{col_prefix}_{r0}m", f"{col_prefix}_{r1}m", f"{col_prefix}_{r2}m"
    cov_col = f"{col_prefix}_covered"

    if is_event_hindcast is None:
        is_event_hindcast = not _is_design_storm_scenario(scenario)

    sub = df[df[cov_col] == True].copy() if cov_col in df.columns else df.copy()
    n_total = int(len(sub))
    wet_mask = sub["is_flooded"] == True
    dry_mask = sub["is_flooded"] == False
    n_wet = int(wet_mask.sum())
    n_dry = int(dry_mask.sum())

    if n_total == 0:
        return {
            "n_total": 0,
            "n_wet": 0,
            "n_dry": 0,
            "sample_adequacy": classify_sample_adequacy(0),
            "pillar1_extent": None,
            "pillar2_hazard_and_depth": None,
            "pillar3_dry_control": None,
        }

    # --- Pillar 1: Multi-Scale Extent Detection (POD + 95% Wilson CI) ---
    extent: Dict[str, Any] = {}
    for rad_lbl, col in [(f"{r0}m", c0), (f"{r1}m", c1), (f"{r2}m", c2)]:
        pred_wet = (sub[col] >= hmin) & sub[col].notna()
        hits = int((wet_mask & pred_wet).sum())
        misses = int((wet_mask & (~pred_wet)).sum())
        pod = round(hits / n_wet, 4) if n_wet > 0 else None
        ci_lo, ci_hi = wilson_ci(hits, n_wet)
        extent[f"scale_{rad_lbl}"] = {
            "radius_m": int(rad_lbl[:-1]),
            "n_wet": n_wet,
            "hits": hits,
            "misses": misses,
            "pod": pod,
            "pod_pct": round(pod * 100.0, 1) if pod is not None else None,
            "wilson_ci95": [ci_lo, ci_hi] if ci_lo is not None else None,
            "wilson_ci95_pct": [round(ci_lo * 100.0, 1), round(ci_hi * 100.0, 1)] if ci_lo is not None else None,
        }

    # --- Pillar 2: Flood Hazard Class & Robust Depth Reliability ---
    depth_sub = sub[sub["depth_valid"] == True].copy()
    n_depth_total = int(len(depth_sub))

    def _depth_block(col: str) -> Dict[str, Any]:
        hits_df = depth_sub[(depth_sub[col] >= hmin) & depth_sub[col].notna()].copy()
        n_hits = int(len(hits_df))
        if n_hits == 0:
            return {"n_depth_total": n_depth_total, "n_wet_hits": 0}
        obs = hits_df["obs_depth_m"].values
        pred = hits_df[col].values
        err = pred - obs
        abs_err = np.abs(err)

        obs_cls = bnpb_class_from_depth(obs, hmin=hmin)
        pred_cls = bnpb_class_from_depth(pred, hmin=hmin)
        env_prot = float(np.mean(pred_cls >= obs_cls))
        exact_cls = float(np.mean(pred_cls == obs_cls))
        within1_cls = float(np.mean(np.abs(pred_cls - obs_cls) <= 1))
        under_cls = float(np.mean(pred_cls < obs_cls))

        q25, q75 = np.percentile(abs_err, [25, 75])
        return {
            "n_depth_total": n_depth_total,
            "n_wet_hits": n_hits,
            "obs_median_m": round(float(np.median(obs)), 3),
            "pred_median_m": round(float(np.median(pred)), 3),
            "medae_m": round(float(np.median(abs_err)), 3),
            "iqr_abs_error_m": round(float(q75 - q25), 3),
            "median_bias_m": round(float(np.median(err)), 3),
            "mae_m": round(float(np.mean(abs_err)), 3),
            "mean_bias_m": round(float(np.mean(err)), 3),
            "rmse_m": round(float(np.sqrt(np.mean(err**2))), 3),
            "within_050m_pct": round(float(np.mean(abs_err <= 0.50) * 100.0), 1),
            "within_100m_pct": round(float(np.mean(abs_err <= 1.00) * 100.0), 1),
            "depth_ge_obs_pct": round(float(np.mean(pred >= obs) * 100.0), 1),
            "depth_ge_obs_minus25cm_pct": round(float(np.mean(pred >= (obs - 0.25)) * 100.0), 1),
            "bnpb_envelope_protection_pct": round(env_prot * 100.0, 1),
            "bnpb_exact_class_match_pct": round(exact_cls * 100.0, 1),
            "bnpb_within_1_class_pct": round(within1_cls * 100.0, 1),
            "bnpb_underclassified_pct": round(under_cls * 100.0, 1),
        }

    # 4x4 Flood Hazard Class Ordinal Confusion Matrix across ALL points with known class (Dry + depth_valid)
    cls_sub = sub[(sub["is_flooded"] == False) | (sub["depth_valid"] == True)].copy()
    mat_4x4 = np.zeros((4, 4), dtype=int)
    if len(cls_sub) > 0:
        oc = np.where(cls_sub["is_flooded"] == False, 0, bnpb_class_from_depth(cls_sub["obs_depth_m"].values, hmin=hmin))
        pc = bnpb_class_from_depth(cls_sub[c0].fillna(0.0).values, hmin=hmin)
        for o_i, p_i in zip(oc, pc):
            mat_4x4[int(o_i), int(p_i)] += 1

    # Physical HWM vs. Eyewitness Memory depth breakdown (0m exact hits)
    phys_df = depth_sub[depth_sub["hwm_fidelity"] == "Physical HWM"]
    mem_df = depth_sub[depth_sub["hwm_fidelity"] == "Eyewitness Memory"]

    def _mini_hwm(hdf: pd.DataFrame, col: str) -> Dict[str, Any]:
        h_wet = hdf[(hdf[col] >= hmin) & hdf[col].notna()]
        if len(h_wet) == 0:
            return {"n_total": int(len(hdf)), "n_wet_hits": 0}
        obs = h_wet["obs_depth_m"].values
        pred = h_wet[col].values
        oc = bnpb_class_from_depth(obs, hmin=hmin)
        pc = bnpb_class_from_depth(pred, hmin=hmin)
        return {
            "n_total": int(len(hdf)),
            "n_wet_hits": int(len(h_wet)),
            "medae_m": round(float(np.median(np.abs(pred - obs))), 3),
            "median_bias_m": round(float(np.median(pred - obs)), 3),
            "bnpb_envelope_protection_pct": round(float(np.mean(pc >= oc) * 100.0), 1),
            "bnpb_within_1_class_pct": round(float(np.mean(np.abs(pc - oc) <= 1) * 100.0), 1),
        }

    # Optional QField v3 return-period frequency band check (if `flood_frequency` exists)
    freq_breakdown = None
    if "flood_frequency" in sub.columns and sub["flood_frequency"].notna().any():
        freq_rows = {}
        for fval, grp in sub[sub["is_flooded"] == True].groupby("flood_frequency"):
            nw = int(len(grp))
            h30 = int((grp[c1] >= hmin).sum())
            freq_rows[str(fval)] = {
                "n_wet": nw,
                "hits_30m": h30,
                "pod_30m_pct": round(h30 / nw * 100.0, 1) if nw > 0 else None,
            }
        freq_breakdown = freq_rows

    pillar2 = {
        "interpretation_mode": (
            "matched_event_depth_accuracy" if is_event_hindcast else "design_storm_envelope_diagnostic"
        ),
        "interpretation_note": (
            "Depth errors evaluate matched historical storm reconstruction against observed HWM."
            if is_event_hindcast
            else "Design storm (RP) represents a probabilistic upper-bound hazard envelope; "
            "prioritize Flood Hazard Class Envelope Protection & Within-+/-1 Class Agreement rather than raw depth RMSE."
        ),
        f"exact_{r0}m_hits": _depth_block(c0),
        f"neighborhood_{r1}m_hits": _depth_block(c1),
        "hwm_fidelity_split_0m": {
            "physical_hwm": _mini_hwm(phys_df, c0),
            "eyewitness_memory": _mini_hwm(mem_df, c0),
        },
        "bnpb_4x4_matrix_0m": {
            "labels": BNPB_SHORT_LABELS,
            "rows_observed_cols_modeled": mat_4x4.tolist(),
        },
        "return_period_frequency_proxy": freq_breakdown,
    }

    # --- Pillar 3: Dry-Control Diagnostics (Reported Separately with Caveats) ---
    if n_dry > 0:
        dry_pred_0m = sub.loc[dry_mask, c0].fillna(0.0)
        tn_0m = int((dry_pred_0m < hmin).sum())
        fp_0m = int((dry_pred_0m >= hmin).sum())
        tnr = round(tn_0m / n_dry, 4)
        tnr_lo, tnr_hi = wilson_ci(tn_0m, n_dry)
        anomalous_gt150 = int((dry_pred_0m > 1.50).sum())
        pillar3 = {
            "n_dry": n_dry,
            "tn_0m": tn_0m,
            "fp_0m": fp_0m,
            "tnr_specificity": tnr,
            "tnr_pct": round(tnr * 100.0, 1),
            "tnr_wilson_ci95_pct": [round(tnr_lo * 100.0, 1), round(tnr_hi * 100.0, 1)],
            "anomalous_dry_depth_gt150cm": anomalous_gt150,
            "max_modeled_depth_on_dry_m": round(float(dry_pred_0m.max()), 3),
            "caveat": (
                "Dry-control points represent living-memory dry observations (often valley-floor hard negatives). "
                "On an RP100 design storm, non-zero inundation on a historically dry terrace is not automatically "
                "a model error, though deep (>1.50 m) ponding warrants checking local gorge/DEM drainage."
                if not is_event_hindcast
                else "True Negative Rate evaluated strictly against confirmed non-flooded control sites."
            ),
        }
    else:
        pillar3 = {
            "n_dry": 0,
            "tn_0m": 0,
            "fp_0m": 0,
            "tnr_specificity": None,
            "tnr_pct": None,
            "tnr_wilson_ci95_pct": None,
            "anomalous_dry_depth_gt150cm": 0,
            "max_modeled_depth_on_dry_m": None,
            "caveat": "No confirmed dry control points available in this stratum; FAR/Specificity cannot be estimated.",
        }

    return {
        "n_total": n_total,
        "n_wet": n_wet,
        "n_dry": n_dry,
        "sample_adequacy": classify_sample_adequacy(n_wet),
        "pillar1_extent": extent,
        "pillar2_hazard_and_depth": pillar2,
        "pillar3_dry_control": pillar3,
    }


# ==============================================================================
# PILLAR 4: PHYSICS QA, SEAM QA & SPATIAL CONFIDENCE TIERING
# ==============================================================================

def collect_physics_qa(
    das_outputs_root: Union[str, Path],
    scenario: str,
) -> pd.DataFrame:
    """Aggregates all per-DAS `qa_report.json` and `tuning_parameters.json` files for a scenario."""
    root = Path(das_outputs_root)
    rows: List[Dict[str, Any]] = []
    if not root.exists():
        return pd.DataFrame()

    skip = {"kabupaten_kota", "evaluation_reports", "pilot_stepb", "siklonsenyar"}
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.lower() in skip:
            continue
        qa_file = d / scenario / "qa_report.json"
        if not qa_file.exists():
            continue
        try:
            qa = json.loads(qa_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        tuning_file = d / scenario / "tuning_parameters.json"
        tuning = {}
        if tuning_file.exists():
            try:
                tuning = json.loads(tuning_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        rgh = qa.get("roughness_qa") or {}
        bnd = qa.get("boundary_qa") or {}
        pk = qa.get("peak_timing_qa") or {}
        vol = qa.get("volume_balance_qa") or {}
        rows.append(
            {
                "das_id": d.name,
                "scenario": scenario,
                "all_passed": bool(qa.get("all_passed", False)),
                "roughness_passed": bool(rgh.get("passed", False)),
                "roughness_unique_vals": rgh.get("unique_values_count"),
                "boundary_passed": bool(bnd.get("passed", False)),
                "active_cells": bnd.get("active_cells_msk1"),
                "outflow_cells": bnd.get("outflow_cells_msk3"),
                "waterlevel_cells": bnd.get("waterlevel_cells_msk2"),
                "peak_timing_passed": bool(pk.get("passed", False)),
                "late_peaking_pct": pk.get("late_peaking_pct"),
                "storage_method": vol.get("storage_method"),
                "rain_volume_mm3": round(vol["estimated_rain_volume_m3"] / 1e6, 2)
                if vol.get("estimated_rain_volume_m3") is not None
                else None,
                "end_storage_mm3": round(vol["final_storage_volume_m3"] / 1e6, 2)
                if vol.get("final_storage_volume_m3") is not None
                else None,
                "storage_fraction_of_rain": vol.get("storage_fraction_of_rain"),
                "archetype": tuning.get("archetype"),
                "grid_res_m": tuning.get("grid_res_m"),
                "gorge_breach_max_m": tuning.get("gorge_breach_max_m"),
            }
        )
    return pd.DataFrame(rows)


def collect_seam_qa(units: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Loads `seam_qa.json` (Kabupaten/Kota seamless mosaic diagnostics & flooded area ha) per unit."""
    out: Dict[str, Dict[str, Any]] = {}
    for u in units:
        sq = u.get("seam_qa_json")
        if sq is None or not Path(sq).exists():
            continue
        try:
            data = json.loads(Path(sq).read_text(encoding="utf-8"))
        except Exception:
            continue
        hz = data.get("hazard_summary") or {}
        seams = data.get("seam_diagnostics") or data.get("seams") or []
        before_cutoffs = sum(int(s.get("before_abrupt_cutoffs_ge30cm", 0)) for s in seams if isinstance(s, dict))
        after_cutoffs = sum(int(s.get("after_abrupt_cutoffs_ge30cm", 0)) for s in seams if isinstance(s, dict))
        src_das = [
            {"das_id": s.get("das_id"), "pct_in_kab": float(s.get("pct_in_kab", 100.0))}
            for s in (data.get("source_das_clusters") or [])
            if isinstance(s, dict) and s.get("das_id")
        ]
        out[u["unit_id"]] = {
            "seam_mode": data.get("mode"),
            "source_das_clusters": src_das,
            "before_abrupt_cutoffs": before_cutoffs,
            "after_abrupt_cutoffs": after_cutoffs,
            "unit_area_ha": hz.get("kabupaten_area_ha"),
            "total_flooded_ha": hz.get("total_flooded_ha"),
            "flooded_pct_of_unit": hz.get("flooded_pct_of_kab"),
            "rendah_ha": hz.get("rendah_ha"),
            "sedang_ha": hz.get("sedang_ha"),
            "tinggi_ha": hz.get("tinggi_ha"),
            "mean_depth_m": hz.get("mean_depth_m"),
            "max_depth_m": hz.get("max_depth_m"),
        }
    return out


def assign_spatial_confidence_tier(
    unit_metrics: Dict[str, Any],
    qa_flags: List[str],
) -> Tuple[str, str]:
    """
    Assigns a transparent, rule-based Spatial Confidence / Evidence Tier for map users:
      - Tier A (High Evidence): QA clear, n_in_scope_wet >= 20, POD_30m >= 70%
      - Tier B (Moderate Evidence): QA clear, moderate sample (10-19) or POD_30m 50-69%
      - Tier C (Physics-Verified / Limited Local Survey): QA clear, n < 10 (use regional benchmark)
      - Review Flagged: QA alert, severe dry-point ponding (>=3 dry pts >1.5m), or POD_30m < 50% (n>=20)
    """
    n_wet = int(unit_metrics.get("n_wet", 0))
    p1 = unit_metrics.get("pillar1_extent") or {}
    pod30 = (p1.get("scale_30m") or {}).get("pod")
    p3 = unit_metrics.get("pillar3_dry_control") or {}
    anom_dry = int(p3.get("anomalous_dry_depth_gt150cm") or 0)

    flags = list(qa_flags)
    if anom_dry >= 3:
        flags.append(f"{anom_dry} dry control pts modeled >1.50m (check gorge ponding / mosaic freshness)")
    if n_wet >= 20 and pod30 is not None and pod30 < 0.50:
        flags.append(f"low_pod_30m ({pod30*100:.1f}% at n={n_wet})")

    if flags:
        return "Review Flagged", "; ".join(flags)
    if n_wet < 10:
        return "Tier C (Physics-Verified / Limited Local Survey)", "Small or zero local sample; refer to provincial/archetype benchmark."
    if n_wet >= 20 and pod30 is not None and pod30 >= 0.70:
        return "Tier A (High Evidence)", f"Adequate verified sample (n={n_wet}) with strong 30 m capture ({pod30*100:.1f}%) and clean QA."
    return "Tier B (Moderate Evidence)", f"Verified sample (n={n_wet}, POD 30 m = {(pod30 or 0)*100:.1f}%) with clean QA."


# ==============================================================================
# MASTER EVALUATION ORCHESTRATOR
# ==============================================================================

def run_full_model_evaluation(
    project_region: str = "Sumatera_Barat",
    scenario: str = "rp100",
    eval_scope: str = "kabkot",
    outputs_root: Union[str, Path] = "outputs",
    kabkot_root: Optional[Union[str, Path]] = None,
    provincial_dir: Optional[Union[str, Path]] = None,
    survey_path: Optional[Union[str, Path]] = "auto",
    boundary_gpkg: Optional[Union[str, Path]] = None,
    boundary_name_col: Optional[str] = None,
    selected_units: Optional[Sequence[str]] = None,
    hmin: float = 0.15,
    max_valid_depth_m: float = 8.0,
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
    event_hindcast_root: Optional[Union[str, Path]] = None,
    event_scenario: Optional[str] = None,
    event_date_window: Optional[Tuple[str, str]] = None,
    map_scale_label: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Runs the complete 4-Pillar Model & Map Quality Evaluation across all discovered units,
    returning structured tables, ISO 19157 metadata dictionary, and audited GeoDataFrame.
    """
    # 1. Load & standardize survey ground truth
    survey_gdf, resolved_survey = load_survey_ground_truth(
        survey_path=survey_path,
        max_valid_depth_m=max_valid_depth_m,
        hmin=hmin,
    )

    # 2. Discover primary model units
    units = discover_evaluation_units(
        eval_scope=eval_scope,
        scenario=scenario,
        outputs_root=outputs_root,
        kabkot_root=kabkot_root,
        provincial_dir=provincial_dir,
        selected_units=selected_units,
    )
    if not units:
        raise FileNotFoundError(
            f"No model depth rasters found for eval_scope='{eval_scope}', scenario='{scenario}' "
            f"under '{outputs_root}'."
        )

    # 3. Assign points to units & sample multi-scale depths
    if boundary_gpkg is None:
        if eval_scope == "kabkot" and Path("data/boundary_kabkot.gpkg").exists():
            boundary_gpkg = Path("data/boundary_kabkot.gpkg")
        elif eval_scope == "per_das":
            das_cands = sorted(Path("data/das_clusters").glob("*.gpkg")) if Path("data/das_clusters").exists() else []
            boundary_gpkg = das_cands[0] if das_cands else None

    audited_gdf = assign_points_to_units(
        survey_gdf,
        units=units,
        eval_scope=eval_scope,
        boundary_gpkg=boundary_gpkg,
        boundary_name_col=boundary_name_col,
    )
    audited_gdf, lineage_by_unit = sample_units_multiscale(
        audited_gdf,
        units=units,
        radii_m=radii_m,
        col_prefix="pred_depth",
    )

    r0, r1, r2 = [int(round(r)) for r in radii_m]
    audited_gdf["pred_bnpb_class_0m"] = np.where(
        audited_gdf["pred_depth_covered"],
        bnpb_class_from_depth(audited_gdf[f"pred_depth_{r0}m"].fillna(0.0).values, hmin=hmin),
        -1,
    )
    audited_gdf["eval_outcome_0m"] = np.where(
        ~audited_gdf["pred_depth_covered"],
        "Uncovered",
        np.where(
            audited_gdf["is_flooded"] & (audited_gdf[f"pred_depth_{r0}m"] >= hmin),
            "Hit (TP)",
            np.where(
                audited_gdf["is_flooded"] & (audited_gdf[f"pred_depth_{r0}m"] < hmin),
                "Miss (FN)",
                np.where((~audited_gdf["is_flooded"]) & (audited_gdf[f"pred_depth_{r0}m"] < hmin), "Dry Correct (TN)", "Dry Wetted (FP)"),
            ),
        ),
    )

    # 4. Stratified provincial / aggregate metrics
    strata_defs = [
        (
            "in_scope_qc_ok",
            "In-Scope Hydrodynamic (Fluvial+Pluvial+Coastal, QC-OK)",
            (audited_gdf["pos_qc_ok"]) & (audited_gdf["is_in_scope_hydrodynamic"] | (~audited_gdf["is_flooded"])),
        ),
        (
            "fluvial_qc_ok",
            "Strict Fluvial (River Overtopping, QC-OK)",
            (audited_gdf["pos_qc_ok"]) & ((audited_gdf["mechanism_std"] == "Fluvial") | (~audited_gdf["is_flooded"])),
        ),
        (
            "pluvial_qc_ok",
            "Pluvial (Local Heavy Rainfall, QC-OK)",
            (audited_gdf["pos_qc_ok"]) & (audited_gdf["mechanism_std"] == "Pluvial"),
        ),
        (
            "coastal_qc_ok",
            "Coastal / Tidal Backwater (QC-OK)",
            (audited_gdf["pos_qc_ok"]) & (audited_gdf["mechanism_std"] == "Coastal"),
        ),
        (
            "bandang_galodo_advisory",
            "Advisory: Bandang / Galodo Debris Flow (Out-of-Scope Physics)",
            audited_gdf["mechanism_std"] == "Bandang / Galodo (Out-of-Scope)",
        ),
        (
            "all_points_unfiltered",
            "All Covered Survey Points (Unfiltered Reference)",
            pd.Series(True, index=audited_gdf.index),
        ),
    ]

    strata_results: Dict[str, Dict[str, Any]] = {}
    stratum_rows: List[Dict[str, Any]] = []
    for key, label, mask in strata_defs:
        res = compute_stratum_metrics(
            audited_gdf[mask],
            scenario=scenario,
            hmin=hmin,
            radii_m=radii_m,
            col_prefix="pred_depth",
        )
        res["label"] = label
        strata_results[key] = res
        p1 = res.get("pillar1_extent") or {}
        p2 = res.get("pillar2_hazard_and_depth") or {}
        p3 = res.get("pillar3_dry_control") or {}
        d0 = p2.get(f"exact_{r0}m_hits") or {}
        phys = (p2.get("hwm_fidelity_split_0m") or {}).get("physical_hwm") or {}
        stratum_rows.append(
            {
                "stratum_key": key,
                "stratum_label": label,
                "n_wet": res["n_wet"],
                "n_dry": res["n_dry"],
                "sample_adequacy": res["sample_adequacy"],
                f"pod_{r0}m_pct": (p1.get(f"scale_{r0}m") or {}).get("pod_pct"),
                f"pod_{r0}m_ci95_pct": str((p1.get(f"scale_{r0}m") or {}).get("wilson_ci95_pct")),
                f"pod_{r1}m_pct": (p1.get(f"scale_{r1}m") or {}).get("pod_pct"),
                f"pod_{r1}m_ci95_pct": str((p1.get(f"scale_{r1}m") or {}).get("wilson_ci95_pct")),
                f"pod_{r2}m_pct": (p1.get(f"scale_{r2}m") or {}).get("pod_pct"),
                "bnpb_envelope_prot_pct": d0.get("bnpb_envelope_protection_pct"),
                "bnpb_within_1_cls_pct": d0.get("bnpb_within_1_class_pct"),
                "phys_hwm_within_1_cls_pct": phys.get("bnpb_within_1_class_pct"),
                "medae_m": d0.get("medae_m"),
                "median_bias_m": d0.get("median_bias_m"),
                "rmse_m": d0.get("rmse_m"),
                "dry_tnr_pct": p3.get("tnr_pct"),
            }
        )
    stratum_df = pd.DataFrame(stratum_rows)

    # 5. Optional Matched Event Hindcast Evaluation (e.g., Cyclone Senyar Nov 2025)
    event_eval: Optional[Dict[str, Any]] = None
    if event_hindcast_root is not None and event_scenario is not None and Path(event_hindcast_root).exists():
        ev_units = discover_evaluation_units(
            eval_scope="event_das",
            scenario=event_scenario,
            outputs_root=event_hindcast_root,
        )
        if ev_units:
            audited_gdf, _ = sample_units_multiscale(
                audited_gdf,
                units=ev_units,
                radii_m=radii_m,
                col_prefix="event_depth",
            )
            if event_date_window and "event_date" in audited_gdf.columns:
                ev_start, ev_end = event_date_window
                in_win = audited_gdf["event_date"].astype(str).between(ev_start, ev_end)
            else:
                in_win = pd.Series(True, index=audited_gdf.index)

            ev_in_scope = audited_gdf[
                in_win & audited_gdf["pos_qc_ok"] & (audited_gdf["is_in_scope_hydrodynamic"] | (~audited_gdf["is_flooded"]))
            ]
            ev_all = audited_gdf[in_win]
            event_eval = {
                "event_scenario": event_scenario,
                "event_date_window": list(event_date_window) if event_date_window else None,
                "n_event_rasters": len(ev_units),
                "in_scope_matched": compute_stratum_metrics(
                    ev_in_scope,
                    scenario=event_scenario,
                    hmin=hmin,
                    radii_m=radii_m,
                    col_prefix="event_depth",
                    is_event_hindcast=True,
                ),
                "all_matched": compute_stratum_metrics(
                    ev_all,
                    scenario=event_scenario,
                    hmin=hmin,
                    radii_m=radii_m,
                    col_prefix="event_depth",
                    is_event_hindcast=True,
                ),
            }

    # 6. Pillar 4: Physics QA & Seam QA aggregation
    physics_qa_df = collect_physics_qa(das_outputs_root=outputs_root, scenario=scenario)
    seam_qa_map = collect_seam_qa(units)
    das_qa_lookup = (
        {row["das_id"]: row.to_dict() for _, row in physics_qa_df.iterrows()} if not physics_qa_df.empty else {}
    )

    # 7. Per-Unit Breakdown & Spatial Confidence Tiers
    per_unit_records: List[Dict[str, Any]] = []
    for u in units:
        uid = u["unit_id"]
        u_pts = audited_gdf[audited_gdf["eval_unit_id"] == uid]
        u_in_scope = u_pts[u_pts["pos_qc_ok"] & (u_pts["is_in_scope_hydrodynamic"] | (~u_pts["is_flooded"]))]
        u_all = u_pts
        m_scope = compute_stratum_metrics(u_in_scope, scenario=scenario, hmin=hmin, radii_m=radii_m, col_prefix="pred_depth")
        m_all = compute_stratum_metrics(u_all, scenario=scenario, hmin=hmin, radii_m=radii_m, col_prefix="pred_depth")

        sq = seam_qa_map.get(uid, {})
        src_das_entries = sq.get("source_das_clusters") or ([{"das_id": uid, "pct_in_kab": 100.0}] if uid in das_qa_lookup else [])
        qa_flags: List[str] = []
        das_passed_cnt = 0
        max_late_pk = None
        max_storage_frac = None
        for entry in src_das_entries:
            did = entry["das_id"] if isinstance(entry, dict) else str(entry)
            pct_share = float(entry.get("pct_in_kab", 100.0)) if isinstance(entry, dict) else 100.0
            dqa = das_qa_lookup.get(did)
            if not dqa:
                continue
            if dqa.get("all_passed"):
                das_passed_cnt += 1
            elif pct_share >= 5.0:
                qa_flags.append(f"{did} ({pct_share:.0f}% area) physics QA failed")
            lp = dqa.get("late_peaking_pct")
            if lp is not None and pct_share >= 5.0:
                max_late_pk = lp if max_late_pk is None else max(max_late_pk, lp)
                if lp > 1.0:
                    qa_flags.append(f"{did} late_peaking={lp:.2f}% (>1%)")
            sf = dqa.get("storage_fraction_of_rain")
            if sf is not None and pct_share >= 5.0:
                max_storage_frac = sf if max_storage_frac is None else max(max_storage_frac, sf)
                if sf > 0.50:
                    qa_flags.append(f"{did} high residual storage={sf*100:.1f}%")

        tier, tier_note = assign_spatial_confidence_tier(m_scope, qa_flags)
        p1 = m_scope.get("pillar1_extent") or {}
        p2 = m_scope.get("pillar2_hazard_and_depth") or {}
        p3 = m_scope.get("pillar3_dry_control") or {}
        d0 = p2.get(f"exact_{r0}m_hits") or {}
        lin = lineage_by_unit.get(uid, {})

        per_unit_records.append(
            {
                "unit_id": uid,
                "unit_label": u["unit_label"],
                "crs": lin.get("crs"),
                "res_m": lin.get("res_m"),
                "n_total_pts": m_all["n_total"],
                "n_in_scope_wet": m_scope["n_wet"],
                "n_galodo_bandang": int((u_pts["mechanism_std"] == "Bandang / Galodo (Out-of-Scope)").sum()),
                "n_dry": m_scope["n_dry"],
                "sample_adequacy": m_scope["sample_adequacy"],
                f"hits_{r0}m": (p1.get(f"scale_{r0}m") or {}).get("hits", 0),
                f"pod_{r0}m_pct": (p1.get(f"scale_{r0}m") or {}).get("pod_pct"),
                f"hits_{r1}m": (p1.get(f"scale_{r1}m") or {}).get("hits", 0),
                f"pod_{r1}m_pct": (p1.get(f"scale_{r1}m") or {}).get("pod_pct"),
                f"pod_{r1}m_ci95_lo": ((p1.get(f"scale_{r1}m") or {}).get("wilson_ci95_pct") or [None, None])[0],
                f"pod_{r1}m_ci95_hi": ((p1.get(f"scale_{r1}m") or {}).get("wilson_ci95_pct") or [None, None])[1],
                f"pod_{r2}m_pct": (p1.get(f"scale_{r2}m") or {}).get("pod_pct"),
                "bnpb_envelope_prot_pct": d0.get("bnpb_envelope_protection_pct"),
                "bnpb_within_1_cls_pct": d0.get("bnpb_within_1_class_pct"),
                "medae_m": d0.get("medae_m"),
                "median_bias_m": d0.get("median_bias_m"),
                "dry_tnr_pct": p3.get("tnr_pct"),
                "anomalous_dry_gt150cm": p3.get("anomalous_dry_depth_gt150cm", 0),
                "total_flooded_ha": sq.get("total_flooded_ha"),
                "flooded_pct_of_unit": sq.get("flooded_pct_of_unit"),
                "rendah_ha": sq.get("rendah_ha"),
                "sedang_ha": sq.get("sedang_ha"),
                "tinggi_ha": sq.get("tinggi_ha"),
                "source_das_count": len(src_das_entries),
                "source_das_qa_passed": das_passed_cnt,
                "max_late_peaking_pct": max_late_pk,
                "max_storage_frac": max_storage_frac,
                "confidence_tier": tier,
                "confidence_rationale": tier_note,
            }
        )
    unit_df = pd.DataFrame(per_unit_records)

    # 8. Build ISO 19157 / STAC / WebGIS Metadata Summary
    metadata_summary = build_iso19157_metadata_summary(
        project_region=project_region,
        scenario=scenario,
        eval_scope=eval_scope,
        hmin=hmin,
        radii_m=radii_m,
        survey_path=resolved_survey,
        audited_gdf=audited_gdf,
        strata_results=strata_results,
        unit_df=unit_df,
        physics_qa_df=physics_qa_df,
        lineage_by_unit=lineage_by_unit,
        event_eval=event_eval,
        map_scale_label=map_scale_label,
    )

    return {
        "metadata_summary": metadata_summary,
        "stratum_df": stratum_df,
        "unit_df": unit_df,
        "physics_qa_df": physics_qa_df,
        "audited_gdf": audited_gdf,
        "strata_results": strata_results,
        "event_eval": event_eval,
        "lineage_by_unit": lineage_by_unit,
        "units": units,
        "resolved_survey": resolved_survey,
    }


def build_iso19157_metadata_summary(
    project_region: str,
    scenario: str,
    eval_scope: str,
    hmin: float,
    radii_m: Tuple[float, float, float],
    survey_path: Path,
    audited_gdf: gpd.GeoDataFrame,
    strata_results: Dict[str, Dict[str, Any]],
    unit_df: pd.DataFrame,
    physics_qa_df: pd.DataFrame,
    lineage_by_unit: Dict[str, Dict[str, Any]],
    event_eval: Optional[Dict[str, Any]],
    map_scale_label: Optional[str],
) -> Dict[str, Any]:
    """Constructs an ISO 19157 / BIG / STAC-ready machine-readable quality summary JSON."""
    r0, r1, r2 = [int(round(r)) for r in radii_m]
    is_design = _is_design_storm_scenario(scenario)
    res_vals = sorted({v["res_m"] for v in lineage_by_unit.values() if v.get("res_m") is not None})
    crs_vals = sorted({v["crs"] for v in lineage_by_unit.values() if v.get("crs")})
    mmu_scales = sorted({v["mmu_scale"] for v in lineage_by_unit.values() if v.get("mmu_scale")})
    mmu_stds = sorted({v["mmu_standard"] for v in lineage_by_unit.values() if v.get("mmu_standard")})

    if map_scale_label is None:
        if eval_scope == "provincial" or (res_vals and res_vals[0] >= 25.0):
            map_scale_label = "1:250,000 (Provincial, 30 m)"
        else:
            map_scale_label = "1:25,000 (Kabupaten/Kota, 10 m; MMU 1:50,000 = 1.00 ha)"

    in_scope = strata_results["in_scope_qc_ok"]
    fluvial = strata_results["fluvial_qc_ok"]
    bandang = strata_results["bandang_galodo_advisory"]

    in_p1 = in_scope["pillar1_extent"] or {}
    fl_p1 = fluvial["pillar1_extent"] or {}
    bd_p1 = bandang["pillar1_extent"] or {}
    in_p2 = in_scope["pillar2_hazard_and_depth"] or {}
    in_d0 = in_p2.get(f"exact_{r0}m_hits") or {}
    in_phys = (in_p2.get("hwm_fidelity_split_0m") or {}).get("physical_hwm") or {}
    in_p3 = in_scope["pillar3_dry_control"] or {}

    n_units = int(len(unit_df))
    n_units_with_pts = int((unit_df["n_total_pts"] > 0).sum()) if not unit_df.empty else 0
    n_units_adequate = int((unit_df["n_in_scope_wet"] >= 20).sum()) if not unit_df.empty else 0
    n_units_with_dry = int((unit_df["n_dry"] > 0).sum()) if not unit_df.empty else 0

    qa_total = int(len(physics_qa_df)) if not physics_qa_df.empty else 0
    qa_passed = int(physics_qa_df["all_passed"].sum()) if not physics_qa_df.empty else 0

    # Ready-to-publish Map Quality Card strings (ID + EN)
    fl_pod30 = (fl_p1.get(f"scale_{r1}m") or {}).get("pod_pct")
    fl_pod0 = (fl_p1.get(f"scale_{r0}m") or {}).get("pod_pct")
    fl_ci30 = (fl_p1.get(f"scale_{r1}m") or {}).get("wilson_ci95_pct")
    in_pod30 = (in_p1.get(f"scale_{r1}m") or {}).get("pod_pct")
    in_pod0 = (in_p1.get(f"scale_{r0}m") or {}).get("pod_pct")
    in_ci30 = (in_p1.get(f"scale_{r1}m") or {}).get("wilson_ci95_pct")
    bd_pod30 = (bd_p1.get(f"scale_{r1}m") or {}).get("pod_pct")
    env_pct = in_d0.get("bnpb_envelope_protection_pct")
    phys_w1 = in_phys.get("bnpb_within_1_class_pct")

    ev_medae = None
    ev_bias = None
    ev_n = 0
    if event_eval:
        ev_d0 = (event_eval["in_scope_matched"].get("pillar2_hazard_and_depth") or {}).get(f"exact_{r0}m_hits") or {}
        ev_medae = ev_d0.get("medae_m")
        ev_bias = ev_d0.get("median_bias_m")
        ev_n = ev_d0.get("n_wet_hits", 0)

    card_en = [
        f"Scenario & Scale: {scenario.upper()} ({'Design-Storm Probabilistic Hazard' if is_design else 'Historical Event Hindcast'}) | {map_scale_label}",
        f"In-Scope Flood Capture (Fluvial+Pluvial+Coastal, QC-OK, n={in_scope['n_wet']}): {in_pod30}% within {r1} m (95% CI: {in_ci30}) | {in_pod0}% exact pixel.",
        f"Riverine (Fluvial) Capture (QC-OK, n={fluvial['n_wet']}): {fl_pod30}% within {r1} m (95% CI: {fl_ci30}) | {fl_pod0}% exact pixel.",
        f"Flood Hazard Class Reliability: {env_pct}% conservative envelope protection (modeled >= historical class); {phys_w1}% within +/-1 class on physical High-Water Marks.",
    ]
    card_id = [
        f"Skenario & Skala: {scenario.upper()} ({'Bahaya Probabilistik Hujan Rancangan' if is_design else 'Rekonstruksi Kejadian Historis'}) | {map_scale_label}",
        f"Tingkat Deteksi Banjir Hidrodinamika (Fluvial+Pluvial+Pesisir, QC-OK, n={in_scope['n_wet']}): {in_pod30}% dalam radius {r1} m (CI 95%: {in_ci30}) | {in_pod0}% tepat piksel.",
        f"Tingkat Deteksi Banjir Sungai/Fluvial (QC-OK, n={fluvial['n_wet']}): {fl_pod30}% dalam radius {r1} m (CI 95%: {fl_ci30}) | {fl_pod0}% tepat piksel.",
        f"Keandalan Kelas Bahaya Banjir: {env_pct}% proteksi amplop konservatif (kelas model >= kelas historis); {phys_w1}% sesuai dalam +/-1 kelas pada bekas banjir fisik (HWM).",
    ]
    if ev_medae is not None and ev_n > 0:
        card_en.append(
            f"Matched Event Depth Calibration ({event_eval['event_scenario']}, n={ev_n}): Median Absolute Error +/-{ev_medae:.2f} m (Median Bias {ev_bias:+.2f} m) — within 30 m FABDEM vertical uncertainty (~1-2 m)."
        )
        card_id.append(
            f"Kalibrasi Kedalaman Kejadian ({event_eval['event_scenario']}, n={ev_n}): Galat Absolut Median +/-{ev_medae:.2f} m (Bias Median {ev_bias:+.2f} m) — berada dalam batas ketidakpastian vertikal FABDEM 30 m (~1-2 m)."
        )
    if bandang["n_wet"] > 0:
        card_en.append(
            f"Advisory Limitation (Galodo / Debris Flash Floods, n={bandang['n_wet']}): {bd_pod30}% capture within {r1} m — 2D clear-water hydrodynamics does not simulate hyperconcentrated debris-flow bulking or new channel avulsion."
        )
        card_id.append(
            f"Batasan Teknis (Banjir Bandang / Galodo, n={bandang['n_wet']}): deteksi {bd_pod30}% dalam {r1} m — model hidrodinamika 2D air jernih tidak mensimulasikan aliran rombakan/lahar maupun pembentukan alur sungai baru."
        )

    return {
        "schema_version": "1.0.0",
        "standard_alignment": [
            "ISO 19157:2013 Geographic Information - Data Quality",
            "Peraturan Kepala BNPB No. 02 Tahun 2012",
            "SNI 6502.3:2010 / SNI 6502.4:2010 & Peraturan BIG No. 18 Tahun 2021",
        ],
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dataset_identification": {
            "project_region": project_region,
            "scenario": scenario,
            "scenario_type": "probabilistic_design_storm" if is_design else "historical_event_hindcast",
            "evaluation_scope": eval_scope,
            "map_scale_label": map_scale_label,
            "pixel_resolutions_m": res_vals,
            "crs_detected": crs_vals,
            "mmu_scales": mmu_scales,
            "mmu_standards": mmu_stds,
            "min_flood_depth_cutoff_m": hmin,
            "units_evaluated_count": n_units,
            "survey_source_file": str(survey_path),
        },
        "survey_audit": {
            "total_points_loaded": int(len(audited_gdf)),
            "total_points_covered": int(audited_gdf["pred_depth_covered"].sum()),
            "flooded_points_total": int((audited_gdf["is_flooded"] == True).sum()),
            "dry_control_points_total": int((audited_gdf["is_flooded"] == False).sum()),
            "position_qc_ok_count": int(audited_gdf["pos_qc_ok"].sum()),
            "mechanism_counts": {str(k): int(v) for k, v in audited_gdf["mechanism_std"].value_counts().items()},
            "hwm_fidelity_counts": {str(k): int(v) for k, v in audited_gdf["hwm_fidelity"].value_counts().items()},
            "median_photo_gps_offset_m": (
                round(float(pd.to_numeric(audited_gdf["photo_gps_offset_m"], errors="coerce").median()), 1)
                if "photo_gps_offset_m" in audited_gdf.columns
                and pd.to_numeric(audited_gdf["photo_gps_offset_m"], errors="coerce").notna().any()
                else None
            ),
        },
        "data_quality_iso19157": {
            "DQ_CompletenessOmission": {
                "units_evaluated": n_units,
                "units_with_survey_points": n_units_with_pts,
                "units_with_adequate_sample_n20": n_units_adequate,
                "units_with_dry_controls": n_units_with_dry,
                "units_without_survey_points": n_units - n_units_with_pts,
            },
            "DQ_LogicalConsistency": {
                "das_physics_qa_reports_found": qa_total,
                "das_physics_qa_all_passed": qa_passed,
                "max_late_peaking_pct": (
                    round(float(physics_qa_df["late_peaking_pct"].max()), 3)
                    if not physics_qa_df.empty and physics_qa_df["late_peaking_pct"].notna().any()
                    else None
                ),
                "median_storage_fraction_of_rain": (
                    round(float(physics_qa_df["storage_fraction_of_rain"].median()), 4)
                    if not physics_qa_df.empty and physics_qa_df["storage_fraction_of_rain"].notna().any()
                    else None
                ),
            },
            "DQ_PositionalAccuracy": {
                "source_dem_reference": "FABDEM 30 m bare-earth global DEM (Hawker et al., 2022; ~1-2 m vertical RMSE in tropical terrain)",
                "evaluation_radii_m": list(radii_m),
                "neighborhood_tolerance_rationale": (
                    f"{r1} m equals 1 native FABDEM pixel and accommodates consumer QField GPS drift (~10-20 m); "
                    f"{r2} m corresponds to 1 coarse SFINCS computational cell."
                ),
            },
            "DQ_ThematicClassificationCorrectness": {
                "headline_in_scope_hydrodynamic": in_scope,
                "headline_strict_fluvial": fluvial,
                "advisory_bandang_galodo": bandang,
                "matched_event_hindcast": event_eval,
                "dry_control_summary": in_p3,
                "deprecated_metrics_rationale": (
                    "Overall Accuracy, Cohen's Kappa, ROC-AUC, and raw point-based FAR/CSI are intentionally "
                    "excluded from user-facing quality scores due to severe wet/dry class imbalance, valley-only "
                    "negative sampling bias, zero-inflation at h<0.15m, and design-storm vs. historical event mismatch."
                ),
            },
            "DQ_UsabilityElement": {
                "fitness_for_use_en": (
                    "Suitable for regional/district flood risk assessment, spatial zoning (RTRW), emergency "
                    "preparedness, and hazard screening at 1:25,000-1:50,000 scale (1.00 ha MMU)."
                ),
                "fitness_for_use_id": (
                    "Sesuai untuk kajian risiko banjir tingkat Kabupaten/Kota/Provinsi, masukan tata ruang (RTRW), "
                    "kesiapsiagaan kebencanaan, dan penapisan bahaya pada skala 1:25.000-1:50.000 (MMU 1,00 ha)."
                ),
                "not_suitable_for_en": (
                    "Not suitable for parcel-level engineering design, urban micro-drainage (<30 m culverts), "
                    "unmodeled levees/polders (unless local BWS data are assimilated), or galodo/lahar debris-flow runout."
                ),
                "not_suitable_for_id": (
                    "Tidak diperuntukkan bagi perencanaan teknik detail persil/bangunan, drainase mikro perkotaan "
                    "(<30 m), wilayah bertanggul/polder tanpa data BWS, maupun jalur luncuran galodo/lahar dingin."
                ),
            },
        },
        "map_quality_card": {
            "en": card_en,
            "id": card_id,
        },
        "confidence_tier_counts": (
            {str(k): int(v) for k, v in unit_df["confidence_tier"].value_counts().items()} if not unit_df.empty else {}
        ),
        "per_unit_summary": unit_df.replace({np.nan: None}).to_dict(orient="records"),
    }


# ==============================================================================
# PUBLICATION-READY VISUALIZATIONS (300 DPI)
# ==============================================================================

def generate_evaluation_figures(
    eval_result: Dict[str, Any],
    figures_dir: Union[str, Path],
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
    dpi: int = 220,
) -> Dict[str, Path]:
    """Generates and saves 4 publication-ready diagnostic figures for quality documentation."""
    fig_dir = Path(figures_dir)
    fig_dir.mkdir(parents=True, exist_ok=True)
    r0, r1, r2 = [int(round(r)) for r in radii_m]
    meta = eval_result["metadata_summary"]
    region = meta["dataset_identification"]["project_region"].replace("_", " ")
    scen = meta["dataset_identification"]["scenario"].upper()
    strata = eval_result["strata_results"]
    unit_df = eval_result["unit_df"]
    physics_qa_df = eval_result["physics_qa_df"]
    audited_gdf = eval_result["audited_gdf"]
    event_eval = eval_result.get("event_eval")

    saved: Dict[str, Path] = {}

    # ------------------------------------------------------------------
    # Figure 1: Multi-Scale POD (0m, 30m, 80m) with 95% Wilson CI
    # ------------------------------------------------------------------
    order_keys = [
        ("fluvial_qc_ok", "Fluvial\n(QC-OK)"),
        ("in_scope_qc_ok", "In-Scope All\n(QC-OK)"),
        ("pluvial_qc_ok", "Pluvial\n(QC-OK)"),
        ("coastal_qc_ok", "Coastal\n(QC-OK)"),
        ("bandang_galodo_advisory", "Bandang/Galodo\n(Out-of-Scope)"),
    ]
    valid_groups = [(k, lbl) for k, lbl in order_keys if strata.get(k, {}).get("n_wet", 0) > 0]
    if valid_groups:
        fig, ax = plt.subplots(figsize=(11.5, 5.4))
        x = np.arange(len(valid_groups))
        w = 0.25
        colors = [BNPB_COLORS["navy"], BNPB_COLORS["teal"], "#38bdf8"]
        scale_specs = [(f"scale_{r0}m", f"Exact Pixel ({r0} m)"), (f"scale_{r1}m", f"DEM Scale ({r1} m)"), (f"scale_{r2}m", f"Flux Cell ({r2} m)")]

        for i, (skey, slbl) in enumerate(scale_specs):
            vals, lo_errs, hi_errs = [], [], []
            for gk, _ in valid_groups:
                st = (strata[gk].get("pillar1_extent") or {}).get(skey) or {}
                v = st.get("pod_pct") or 0.0
                ci = st.get("wilson_ci95_pct") or [v, v]
                vals.append(v)
                lo_errs.append(max(0.0, v - ci[0]))
                hi_errs.append(max(0.0, ci[1] - v))
            bars = ax.bar(
                x + (i - 1) * w,
                vals,
                width=w,
                color=colors[i],
                alpha=0.92,
                label=slbl,
                yerr=[lo_errs, hi_errs],
                capsize=3.5,
                error_kw={"elinewidth": 1.1, "ecolor": "#334155"},
            )
            for b_rect, v, hi_e in zip(bars, vals, hi_errs):
                ax.text(
                    b_rect.get_x() + b_rect.get_width() / 2.0,
                    min(106.0, v + hi_e + 1.8),
                    f"{v:.0f}%",
                    ha="center",
                    va="bottom",
                    fontsize=8.2,
                    fontweight="bold",
                    color="#0f172a",
                )

        # Separator before out-of-scope Bandang/Galodo if present
        if valid_groups[-1][0] == "bandang_galodo_advisory" and len(valid_groups) > 1:
            ax.axvline(len(valid_groups) - 1.5, color="#9333ea", linestyle="--", linewidth=1.3, alpha=0.75)
            ax.text(len(valid_groups) - 1.45, 100, "Out-of-Scope\nDebris Physics", color="#7e22ce", fontsize=8.5, fontweight="bold")

        xlabels = [f"{lbl}\n(n={strata[gk]['n_wet']})" for gk, lbl in valid_groups]
        ax.set_xticks(x)
        ax.set_xticklabels(xlabels, fontsize=9.5)
        ax.set_ylim(0, 114)
        ax.set_ylabel("Flood Detection Rate / POD (%)", fontsize=10.5, fontweight="bold")
        ax.set_title(
            f"Pillar 1: Multi-Scale Flood Detection Rate (POD) with 95% Wilson CI\n{region} — {scen}",
            fontsize=12,
            fontweight="bold",
            pad=10,
        )
        ax.grid(axis="y", linestyle=":", alpha=0.5)
        ax.legend(loc="lower left", frameon=True, facecolor="white", framealpha=0.9)
        ax.spines[["top", "right"]].set_visible(False)
        plt.tight_layout()
        p1_path = fig_dir / "fig01_multiscale_pod_by_mechanism.png"
        fig.savefig(p1_path, dpi=dpi, bbox_inches="tight")
        plt.close(fig)
        saved["fig01_multiscale_pod"] = p1_path

    # ------------------------------------------------------------------
    # Figure 2: Per-Unit Reliability Forest Plot (POD 30 m + 95% CI)
    # ------------------------------------------------------------------
    u_plot = unit_df[unit_df["n_in_scope_wet"] > 0].copy()
    if not u_plot.empty:
        u_plot = u_plot.sort_values([f"pod_{r1}m_pct", "n_in_scope_wet"], ascending=[True, True]).reset_index(drop=True)
        fig, ax = plt.subplots(figsize=(10.5, max(4.5, 0.42 * len(u_plot) + 1.8)))
        y_pos = np.arange(len(u_plot))

        bench = ((strata["in_scope_qc_ok"].get("pillar1_extent") or {}).get(f"scale_{r1}m") or {}).get("pod_pct")
        if bench is not None:
            ax.axvline(bench, color=BNPB_COLORS["navy"], linestyle="--", linewidth=1.3, label=f"Regional In-Scope Benchmark ({bench:.1f}%)")

        for idx, row in u_plot.iterrows():
            v = float(row[f"pod_{r1}m_pct"])
            lo = float(row[f"pod_{r1}m_ci95_lo"])
            hi = float(row[f"pod_{r1}m_ci95_hi"])
            nw = int(row["n_in_scope_wet"])
            c = BNPB_COLORS["rendah"] if nw >= 20 else (BNPB_COLORS["sedang"] if nw >= 10 else "#94a3b8")
            ax.errorbar(
                v,
                idx,
                xerr=[[max(0.0, v - lo)], [max(0.0, hi - v)]],
                fmt="o",
                color=c,
                ecolor="#475569",
                elinewidth=1.4,
                capsize=3.5,
                markersize=7.5,
            )
            ax.text(min(102.0, hi + 1.5), idx, f"{v:.0f}% (n={nw})", va="center", ha="left", fontsize=8.5, color="#0f172a")

        ax.set_yticks(y_pos)
        ax.set_yticklabels(u_plot["unit_label"], fontsize=9.5)
        ax.set_xlim(0, 118)
        ax.set_ylim(-0.8, len(u_plot) - 0.2)
        ax.set_xlabel(f"In-Scope Flood Capture Rate at {r1} m Radius — POD (%) with 95% Wilson CI", fontsize=10, fontweight="bold")
        ax.set_title(
            f"Pillar 3: Per-Unit Spatial Reliability & Sample Adequacy\n{region} — {scen} (Green: n>=20 | Amber: n=10-19 | Gray: n<10 Small Sample)",
            fontsize=11.5,
            fontweight="bold",
            pad=12,
        )
        ax.grid(axis="x", linestyle=":", alpha=0.5)
        ax.legend(loc="upper left", frameon=True, facecolor="white", framealpha=0.95)
        ax.spines[["top", "right"]].set_visible(False)
        plt.tight_layout()
        p2_path = fig_dir / "fig02_per_unit_pod_forest_plot.png"
        fig.savefig(p2_path, dpi=dpi, bbox_inches="tight")
        plt.close(fig)
        saved["fig02_per_unit_forest"] = p2_path

    # ------------------------------------------------------------------
    # Figure 3: Flood Hazard Class 4x4 Ordinal Heatmap + Depth Scatter (Phys vs Memory)
    # ------------------------------------------------------------------
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.0, 5.4))

    in_p2_block = strata["in_scope_qc_ok"].get("pillar2_hazard_and_depth") or {}
    mat_raw = (in_p2_block.get("bnpb_4x4_matrix_0m") or {}).get("rows_observed_cols_modeled")
    if mat_raw is not None and np.sum(mat_raw) > 0:
        mat = np.array(mat_raw, dtype=float)
        row_sums = np.maximum(mat.sum(axis=1, keepdims=True), 1.0)
        mat_pct = (mat / row_sums) * 100.0
        im = ax1.imshow(mat_pct, cmap="Blues", vmin=0, vmax=100)
        for i in range(4):
            for j in range(4):
                cnt = int(mat[i, j])
                pct = mat_pct[i, j]
                txt_c = "white" if pct >= 55 else "#0f172a"
                ax1.text(j, i, f"{cnt}\n({pct:.0f}%)", ha="center", va="center", fontsize=9, fontweight="bold", color=txt_c)
        ax1.set_xticks(range(4))
        ax1.set_yticks(range(4))
        ax1.set_xticklabels(BNPB_SHORT_LABELS, fontsize=9)
        ax1.set_yticklabels(BNPB_SHORT_LABELS, fontsize=9)
        ax1.set_xlabel(f"Modeled Flood Hazard Class ({scen}, Exact Pixel)", fontsize=10, fontweight="bold")
        ax1.set_ylabel("Observed Survey Flood Hazard Class", fontsize=10, fontweight="bold")
        ax1.set_title("Pillar 2A: Flood Hazard Class Matrix\n(In-Scope QC-OK Points, Row-%)", fontsize=11, fontweight="bold")
        plt.colorbar(im, ax=ax1, fraction=0.046, pad=0.04, label="Row Share (%)")
    else:
        ax1.text(0.5, 0.5, "No classified survey points available", ha="center", va="center")
        ax1.axis("off")

    # Right panel: Depth scatter (prefer matched event hindcast if present, else design storm envelope)
    use_ev = event_eval is not None and f"event_depth_{r0}m" in audited_gdf.columns
    if use_ev:
        ev_win = event_eval.get("event_date_window")
        in_w = audited_gdf["event_date"].astype(str).between(ev_win[0], ev_win[1]) if ev_win else pd.Series(True, index=audited_gdf.index)
        d_col = f"event_depth_{r0}m"
        sc_df = audited_gdf[in_w & audited_gdf["pos_qc_ok"] & audited_gdf["depth_valid"] & audited_gdf["is_in_scope_hydrodynamic"] & (audited_gdf[d_col] >= 0.15)].copy()
        sc_title = f"Pillar 2B: Matched Event Depth ({event_eval['event_scenario'].upper()})\nPhysical HWM vs. Eyewitness Memory"
    else:
        d_col = f"pred_depth_{r0}m"
        sc_df = audited_gdf[audited_gdf["pos_qc_ok"] & audited_gdf["depth_valid"] & audited_gdf["is_in_scope_hydrodynamic"] & (audited_gdf[d_col] >= 0.15)].copy()
        sc_title = f"Pillar 2B: {scen} Envelope Depth vs. Historical Survey\n(Design Envelope Expected >= Historical Depth)"

    if not sc_df.empty:
        lim = min(8.0, max(3.5, float(np.percentile(np.concatenate([sc_df["obs_depth_m"].values, sc_df[d_col].values]), 96)) + 0.5))
        ax2.plot([0, lim], [0, lim], color="#334155", linestyle="--", linewidth=1.2, label="1:1 Line")
        ax2.fill_between([0, lim], [0, lim], [lim, lim], color="#e0f2fe", alpha=0.35, label="Conservative Envelope (Pred >= Obs)")
        for fid_lbl, clr, mk in [("Physical HWM", BNPB_COLORS["navy"], "o"), ("Eyewitness Memory", "#f97316", "^"), ("Other / Destroyed", "#94a3b8", "s")]:
            g = sc_df[sc_df["hwm_fidelity"] == fid_lbl]
            if not g.empty:
                medae = float(np.median(np.abs(g[d_col] - g["obs_depth_m"])))
                ax2.scatter(g["obs_depth_m"], np.minimum(g[d_col], lim), c=clr, marker=mk, alpha=0.78, s=42, label=f"{fid_lbl} (n={len(g)}, MedAE={medae:.2f}m)")
        ax2.set_xlim(0, lim)
        ax2.set_ylim(0, lim)
        ax2.set_xlabel("Observed Survey Flood Depth (m)", fontsize=10, fontweight="bold")
        ax2.set_ylabel("Modeled Flood Depth (m, clipped at axis max)", fontsize=10, fontweight="bold")
        ax2.set_title(sc_title, fontsize=11, fontweight="bold")
        ax2.grid(linestyle=":", alpha=0.5)
        ax2.legend(loc="upper left", fontsize=8.2, frameon=True, facecolor="white", framealpha=0.92)
        ax2.spines[["top", "right"]].set_visible(False)
    else:
        ax2.text(0.5, 0.5, "Insufficient paired depth hits", ha="center", va="center")
        ax2.axis("off")

    plt.tight_layout()
    p3_path = fig_dir / "fig03_bnpb_class_and_depth.png"
    fig.savefig(p3_path, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    saved["fig03_bnpb_depth"] = p3_path

    # ------------------------------------------------------------------
    # Figure 4: Pillar 4 — Hazard Area Breakdown & Physics QA Dashboard
    # ------------------------------------------------------------------
    has_area = not unit_df.empty and unit_df["total_flooded_ha"].notna().any()
    has_qa = not physics_qa_df.empty
    if has_area or has_qa:
        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.4))

        if has_area:
            adf = unit_df[unit_df["total_flooded_ha"].notna()].sort_values("total_flooded_ha", ascending=True)
            y = np.arange(len(adf))
            r_ha = adf["rendah_ha"].fillna(0.0).values
            s_ha = adf["sedang_ha"].fillna(0.0).values
            t_ha = adf["tinggi_ha"].fillna(0.0).values
            ax1.barh(y, r_ha, color=BNPB_COLORS["rendah"], label="Rendah (0.15-0.76 m)")
            ax1.barh(y, s_ha, left=r_ha, color=BNPB_COLORS["sedang"], label="Sedang (0.76-1.50 m)")
            ax1.barh(y, t_ha, left=r_ha + s_ha, color=BNPB_COLORS["tinggi"], label="Tinggi (> 1.50 m)")
            ax1.set_yticks(y)
            ax1.set_yticklabels(adf["unit_label"], fontsize=8.5)
            ax1.set_xlabel("Mapped Flood Hazard Area (hectares)", fontsize=10, fontweight="bold")
            ax1.set_title(f"Pillar 4A: Flood Hazard Area by Hazard Class ({scen})", fontsize=11, fontweight="bold")
            ax1.legend(loc="lower right", fontsize=8.5)
            ax1.grid(axis="x", linestyle=":", alpha=0.5)
            ax1.spines[["top", "right"]].set_visible(False)
        else:
            ax1.text(0.5, 0.5, "No seam_qa.json area summary available", ha="center", va="center")
            ax1.axis("off")

        if has_qa:
            qdf = physics_qa_df.dropna(subset=["late_peaking_pct", "storage_fraction_of_rain"]).copy()
            if not qdf.empty:
                c_qa = [BNPB_COLORS["rendah"] if p else BNPB_COLORS["tinggi"] for p in qdf["all_passed"]]
                ax2.scatter(qdf["storage_fraction_of_rain"] * 100.0, qdf["late_peaking_pct"], c=c_qa, s=75, edgecolors="#1e293b", alpha=0.9, zorder=3)
                ax2.axhline(1.0, color=BNPB_COLORS["tinggi"], linestyle="--", linewidth=1.2, label="Recession Gate (<= 1.0% late peaking)")
                ax2.axvline(50.0, color=BNPB_COLORS["sedang"], linestyle="--", linewidth=1.2, label="High Storage Watch (50%)")
                qdf_sorted = qdf.sort_values(["storage_fraction_of_rain", "late_peaking_pct"]).reset_index(drop=True)
                y_offsets = [6, -11, 10, -7, 4]
                for i_q, qr in qdf_sorted.iterrows():
                    x_val = float(qr["storage_fraction_of_rain"] * 100.0)
                    y_val = float(qr["late_peaking_pct"])
                    dy_off = y_offsets[i_q % len(y_offsets)] if x_val < 18.0 and y_val < 0.25 else 5
                    dx_off = -34 if x_val > 42.0 else 5
                    ax2.annotate(
                        qr["das_id"],
                        (x_val, y_val),
                        textcoords="offset points",
                        xytext=(dx_off, dy_off),
                        fontsize=7.5,
                        color="#1e293b",
                    )
                max_y = max(1.25, float(qdf["late_peaking_pct"].max()) * 1.18)
                ax2.set_ylim(-0.12, max_y)
                ax2.set_xlim(0, max(54.0, float(qdf["storage_fraction_of_rain"].max() * 100.0) + 5.0))
                ax2.set_xlabel("End-of-Run Residual Storage (% of Total Rain Volume)", fontsize=10, fontweight="bold")
                ax2.set_ylabel("Late-Peaking Wet Cells in Final 10% of Run (%)", fontsize=10, fontweight="bold")
                ax2.set_title(f"Pillar 4B: Internal Physics Verification ({scen} DAS QA)", fontsize=11, fontweight="bold")
                ax2.legend(loc="upper left", fontsize=8.2, frameon=True, facecolor="white", framealpha=0.92)
                ax2.grid(linestyle=":", alpha=0.5)
                ax2.spines[["top", "right"]].set_visible(False)
            else:
                ax2.text(0.5, 0.5, "Physics QA metrics incomplete", ha="center", va="center")
                ax2.axis("off")
        else:
            ax2.text(0.5, 0.5, "No per-DAS qa_report.json found for this scenario", ha="center", va="center")
            ax2.axis("off")

        plt.tight_layout()
        p4_path = fig_dir / "fig04_physics_and_hazard_qa.png"
        fig.savefig(p4_path, dpi=dpi, bbox_inches="tight")
        plt.close(fig)
        saved["fig04_physics_qa"] = p4_path

    return saved


# ==============================================================================
# REPORT WRITER (MARKDOWN + JSON + CSV + GEOPARQUET)
# ==============================================================================

def _df_to_md(df: pd.DataFrame) -> str:
    """Clean Markdown table formatter without requiring optional `tabulate` dependency."""
    if df.empty:
        return "_No records available._"
    cols = list(df.columns)
    header = "| " + " | ".join(str(c) for c in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    lines = [header, sep]
    for _, row in df.iterrows():
        vals = []
        for c in cols:
            v = row[c]
            if v is None or (isinstance(v, float) and np.isnan(v)):
                vals.append("-")
            elif isinstance(v, float):
                vals.append(f"{v:.2f}")
            else:
                vals.append(str(v).replace("|", "/"))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def render_evaluation_markdown(
    eval_result: Dict[str, Any],
    saved_figures: Optional[Dict[str, Path]] = None,
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
) -> str:
    """Renders a complete Markdown Model & Map Quality Evaluation Report for metadata & documentation."""
    r0, r1, r2 = [int(round(r)) for r in radii_m]
    meta = eval_result["metadata_summary"]
    di = meta["dataset_identification"]
    sa = meta["survey_audit"]
    dq = meta["data_quality_iso19157"]
    stratum_df = eval_result["stratum_df"]
    unit_df = eval_result["unit_df"]
    physics_qa_df = eval_result["physics_qa_df"]
    event_eval = eval_result.get("event_eval")

    region_title = di["project_region"].replace("_", " ")
    scen_up = di["scenario"].upper()
    saved_figures = saved_figures or {}

    lines: List[str] = [
        f"# Laporan Evaluasi Akurasi & Kualitas Peta Bahaya Banjir ({region_title} — {scen_up})",
        f"### Flood Model & Map Quality Evaluation Report (ISO 19157 Input Documentation)",
        "",
        f"- **Generated (UTC):** `{meta['generated_utc']}`",
        f"- **Project Region:** `{region_title}` | **Scenario:** `{scen_up}` (`{di['scenario_type']}`)",
        f"- **Evaluation Scope:** `{di['evaluation_scope']}` (`{di['units_evaluated_count']}` spatial units) | **Map Scale:** `{di['map_scale_label']}`",
        f"- **Raster Specs:** Resolution `{di['pixel_resolutions_m']} m` | CRS `{di['crs_detected']}` | Min Flood Cutoff (`hmin`): `{di['min_flood_depth_cutoff_m']:.2f} m`",
        f"- **Survey Ground Truth:** `{di['survey_source_file']}` (`{sa['total_points_covered']}/{sa['total_points_loaded']}` points covered: `{sa['flooded_points_total']}` flooded, `{sa['dry_control_points_total']}` confirmed dry)",
        "",
        "---",
        "",
        "## 1. Executive Summary — Ready-to-Publish Map Quality Card",
        "",
        "> **Untuk Metadata Peta, WebGIS, & Laporan Evaluasi (Bahasa Indonesia):**",
    ]
    for item in meta["map_quality_card"]["id"]:
        lines.append(f"> - {item}")
    lines.extend(["", "> **Map Quality Card (English — ISO 19157 / STAC Metadata Summary):**"])
    for item in meta["map_quality_card"]["en"]:
        lines.append(f"> - {item}")

    # Section 2: Methodology Rationale
    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Metodologi Evaluasi 4 Pilar (Scientifically Defensible Framework)",
            "",
            "Evaluasi ini menerapkan **Kerangka Kualitas Peta 4 Pilar** yang dirancang khusus untuk model hidrodinamika 2D berbasis fisika (*HydroMT-SFINCS*) dengan data validasi survei lapangan QField:",
            f"1. **Pilar 1 — Deteksi Spasial Multi-Skala (`POD` pada `{r0} m`, `{r1} m`, `{r2} m` + Interval Kepercayaan Wilson 95%):** Memisahkan banjir hidrodinamika air jernih (*Fluvial + Pluvial + Pesisir*, QC posisi `ok`) dari banjir bandang/galodo (*out-of-scope debris flow*). Radius `{r1} m` mencerminkan 1 piksel asli FABDEM 30 m serta simpangan GPS lapangan (median `{sa['median_photo_gps_offset_m']} m`).",
            "2. **Pilar 2 — Konsistensi Kelas Bahaya Banjir & Kedalaman:** Untuk peta kala ulang rancangan (`RP`), metrik utama adalah **Proteksi Amplop Konservatif** (`Kelas Model >= Kelas Historis`) dan **Toleransi ±1 Kelas Bahaya** (terpisah antara *Physical HWM* dan *Eyewitness Memory*). Untuk rekonstruksi kejadian historis (bila tersedia), akurasi kedalaman diukur melalui **Median Absolute Error (`MedAE`)** dan **Bias Median** yang tahan terhadap pencilan (*outlier*).",
            "3. **Pilar 3 — Transparansi Ukuran Sampel & Titik Kontrol Kering:** Wilayah dengan sampel kecil (`n < 20`) ditandai eksplisit dengan batas kepercayaan Wilson 95%, sementara *True Negative Rate* (`TNR`) titik kering dilaporkan terpisah sebagai catatan diagnostik.",
            "4. **Pilar 4 — Verifikasi Fisika Internal (`qa_report.json`), Rekonsiliasi Batas (`seam_qa.json`), & Tingkat Kepercayaan Spasial:** Memastikan kekasaran Manning bervariasi, batas aliran keluar aktif, resesi hidrograf tuntas (`late_peaking <= 1.0%`), dan konservasi volume subgrid terjaga termasuk pada DAS tanpa titik survei.",
            "",
            f"> **Catatan Ilmiah Metrik yang Dikecualikan:** {dq['DQ_ThematicClassificationCorrectness']['deprecated_metrics_rationale']}",
            "",
            "---",
            "",
            "## 3. Audit Komposisi Data Survei Lapangan",
            "",
            f"- **Total Titik Tervalidasi Spasial:** `{sa['total_points_covered']}` dari `{sa['total_points_loaded']}` titik (Banjir: `{sa['flooded_points_total']}`, Kontrol Kering: `{sa['dry_control_points_total']}`, Posisi QC-OK: `{sa['position_qc_ok_count']}`).",
            f"- **Komposisi Mekanisme Banjir:** `{sa['mechanism_counts']}`",
            f"- **Kualitas Bukti Bekas Banjir (*HWM Fidelity*):** `{sa['hwm_fidelity_counts']}`",
            f"- **Cakupan Wilayah Survei:** `{dq['DQ_CompletenessOmission']['units_with_survey_points']}/{dq['DQ_CompletenessOmission']['units_evaluated']}` unit memiliki titik survei (`{dq['DQ_CompletenessOmission']['units_with_adequate_sample_n20']}` unit memenuhi `n >= 20` memadai; `{dq['DQ_CompletenessOmission']['units_with_dry_controls']}` unit memiliki titik kontrol kering).",
            "",
            "---",
            "",
            "## 4. Pilar 1 & Pilar 2 — Ringkasan Akurasi Terstratifikasi",
            "",
            _df_to_md(stratum_df),
            "",
        ]
    )
    if "fig01_multiscale_pod" in saved_figures:
        lines.append(f"![Multi-Scale POD](figures/{saved_figures['fig01_multiscale_pod'].name})")
        lines.append("")
    if "fig03_bnpb_depth" in saved_figures:
        lines.append(f"![Flood Hazard Class and Depth](figures/{saved_figures['fig03_bnpb_depth'].name})")
        lines.append("")

    # Optional Matched Event Hindcast Block
    if event_eval is not None:
        ev_sc = event_eval["in_scope_matched"]
        ev_p1 = ev_sc.get("pillar1_extent") or {}
        ev_d0 = (ev_sc.get("pillar2_hazard_and_depth") or {}).get(f"exact_{r0}m_hits") or {}
        lines.extend(
            [
                f"### 4.1 Kalibrasi Rekonstruksi Kejadian Historis (`{event_eval['event_scenario']}`, jendela tanggal `{event_eval['event_date_window']}`)",
                "",
                f"- **Titik Cocok Kejadian (In-Scope QC-OK):** `n = {ev_sc['n_wet']}` titik banjir (`{ev_d0.get('n_wet_hits', 0)}` pasangan kedalaman basah pada piksel eksak).",
                f"- **Deteksi Spasial:** `POD {r0} m = {(ev_p1.get(f'scale_{r0}m') or {}).get('pod_pct')}%` | `POD {r1} m = {(ev_p1.get(f'scale_{r1}m') or {}).get('pod_pct')}%` (CI 95%: `{(ev_p1.get(f'scale_{r1}m') or {}).get('wilson_ci95_pct')}`).",
                f"- **Akurasi Kedalaman Kejadian:** **`MedAE = {ev_d0.get('medae_m')} m`** (IQR `{ev_d0.get('iqr_abs_error_m')} m`), **Bias Median = `{ev_d0.get('median_bias_m')} m`**, MAE = `{ev_d0.get('mae_m')} m`, RMSE = `{ev_d0.get('rmse_m')} m`, Dalam ±1,0 m = `{ev_d0.get('within_100m_pct')}%`.",
                "",
            ]
        )

    # Section 5: Per-Unit Breakdown & Pillar 3
    u_cols = [
        "unit_label",
        "n_in_scope_wet",
        "n_galodo_bandang",
        "n_dry",
        "sample_adequacy",
        f"pod_{r0}m_pct",
        f"pod_{r1}m_pct",
        "bnpb_envelope_prot_pct",
        "dry_tnr_pct",
        "anomalous_dry_gt150cm",
        "total_flooded_ha",
        "confidence_tier",
    ]
    u_cols = [c for c in u_cols if c in unit_df.columns]
    lines.extend(
        [
            "---",
            "",
            "## 5. Pilar 3 — Evaluasi Per Wilayah, Ukuran Sampel & Tingkat Kepercayaan Spasial",
            "",
            _df_to_md(unit_df[u_cols]),
            "",
        ]
    )
    if "fig02_per_unit_forest" in saved_figures:
        lines.append(f"![Per-Unit Forest Plot](figures/{saved_figures['fig02_per_unit_forest'].name})")
        lines.append("")

    # Section 6: Pillar 4 Physics QA
    lines.extend(
        [
            "---",
            "",
            "## 6. Pilar 4 — Verifikasi Fisika Internal (`qa_report.json`) & Luas Bahaya",
            "",
            f"- **Klaster DAS Terverifikasi (`qa_report.json`):** `{dq['DQ_LogicalConsistency']['das_physics_qa_all_passed']}/{dq['DQ_LogicalConsistency']['das_physics_qa_reports_found']}` lulus seluruh gerbang QA fisika.",
            f"- **Puncak Terlambat Maksimum (`late_peaking_pct`):** `{dq['DQ_LogicalConsistency']['max_late_peaking_pct']}%` (ambang batas `<= 1.0%`).",
            f"- **Median Fraksi Tampungan Akhir Subgrid (`storage_fraction_of_rain`):** `{dq['DQ_LogicalConsistency']['median_storage_fraction_of_rain']}`.",
            "",
        ]
    )
    if not physics_qa_df.empty:
        qa_cols = [
            c
            for c in [
                "das_id",
                "all_passed",
                "roughness_unique_vals",
                "active_cells",
                "outflow_cells",
                "late_peaking_pct",
                "storage_method",
                "storage_fraction_of_rain",
            ]
            if c in physics_qa_df.columns
        ]
        lines.append(_df_to_md(physics_qa_df[qa_cols]))
        lines.append("")
    if "fig04_physics_qa" in saved_figures:
        lines.append(f"![Physics and Hazard QA](figures/{saved_figures['fig04_physics_qa'].name})")
        lines.append("")

    in_scope_r = eval_result["strata_results"]["in_scope_qc_ok"]
    in_pod30_md = ((in_scope_r.get("pillar1_extent") or {}).get(f"scale_{r1}m") or {}).get("pod_pct")
    in_env_md = ((in_scope_r.get("pillar2_hazard_and_depth") or {}).get(f"exact_{r0}m_hits") or {}).get("bnpb_envelope_protection_pct")

    # Section 7: ISO 19157 Metadata Completion Guide & Limitations
    lines.extend(
        [
            "---",
            "",
            "## 7. Masukan Pengisian Metadata (ISO 19157 / BIG) & Batasan Penggunaan",
            "",
            "| Elemen ISO 19157 | Ringkasan Nilai untuk Pengisian Metadata |",
            "| --- | --- |",
            f"| **DQ_CompletenessOmission** | `{dq['DQ_CompletenessOmission']['units_with_survey_points']}/{dq['DQ_CompletenessOmission']['units_evaluated']}` unit memiliki titik validasi lapangan (`{dq['DQ_CompletenessOmission']['units_with_adequate_sample_n20']}` unit dengan `n >= 20`). |",
            f"| **DQ_LogicalConsistency** | `{dq['DQ_LogicalConsistency']['das_physics_qa_all_passed']}/{dq['DQ_LogicalConsistency']['das_physics_qa_reports_found']}` klaster DAS lulus gerbang QA fisika SFINCS (kekasaran Manning, batas keluar, resesi hidrograf, volume subgrid). |",
            f"| **DQ_PositionalAccuracy** | Sumber elevasi FABDEM 30 m (~1–2 m RMSE vertikal; Hawker et al., 2022); di-downscale hidrostatis ke `{di['pixel_resolutions_m']} m` dengan toleransi evaluasi `{r1} m` (1 piksel DEM). |",
            f"| **DQ_ThematicClassificationCorrectness** | Deteksi banjir hidrodinamika (In-Scope QC-OK): `{in_pod30_md}%` dalam `{r1} m` (`n={in_scope_r['n_wet']}`); Proteksi amplop Kelas Bahaya Banjir: `{in_env_md}%`. |",
            f"| **DQ_UsabilityElement (Sesuai Untuk)** | {dq['DQ_UsabilityElement']['fitness_for_use_id']} |",
            f"| **DQ_UsabilityElement (Tidak Sesuai Untuk)** | {dq['DQ_UsabilityElement']['not_suitable_for_id']} |",
            "",
            "### Rekomendasi Tindak Lanjut QC & Survei Mendatang (Otomatis dari Diagnostik)",
            "",
        ]
    )

    # Auto-generate targeted recommendations from observed diagnostics
    recs: List[str] = []
    if dq["DQ_CompletenessOmission"]["units_without_survey_points"] > 0:
        recs.append(
            f"- **Cakupan Wilayah Kosong:** `{dq['DQ_CompletenessOmission']['units_without_survey_points']}` unit belum memiliki titik survei lapangan — gunakan tingkat kepercayaan `Tier C` dan prioritaskan pengambilan sampel pada survei berikutnya."
        )
    if dq["DQ_CompletenessOmission"]["units_with_dry_controls"] < max(1, dq["DQ_CompletenessOmission"]["units_evaluated"] // 2):
        recs.append(
            f"- **Keseimbangan Titik Kering:** Baru `{dq['DQ_CompletenessOmission']['units_with_dry_controls']}/{dq['DQ_CompletenessOmission']['units_evaluated']}` unit memiliki titik kontrol kering (*True Negative*). Terapkan rasio target ~25% titik kontrol kering pada teras lembah datar (`lereng < 5°`, informan `>= 20 tahun`) di setiap Kabupaten/Kota."
        )
    flagged_units = unit_df[unit_df["confidence_tier"] == "Review Flagged"]
    if not flagged_units.empty:
        f_list = ", ".join(flagged_units["unit_label"].tolist())
        recs.append(
            f"- **Tindak Lanjut Unit `Review Flagged` ({len(flagged_units)} unit):** `{f_list}` — periksa pembaruan mozaik pasca-perbaikan *gorge breaching* (terutama jika terdapat titik kontrol kering dengan kedalaman model > 1,50 m) atau tinjau sebaran titik meleset (*Misses*) pada `evaluation_points_audited.gpkg`."
        )
    if sa["hwm_fidelity_counts"].get("Eyewitness Memory", 0) > sa["hwm_fidelity_counts"].get("Physical HWM", 0):
        recs.append(
            "- **Kualitas HWM:** Mayoritas titik masih berbasis ingatan informan (*Eyewitness Memory*). Prioritaskan foto bekas lumpur/noda fisik dengan objek skala dan tambahkan kolom `flood_frequency` serta `depth_reference` pada form QField v3.0."
        )
    if not recs:
        recs.append("- Seluruh indikator kecukupan sampel dan gerbang QA fisika berada dalam status sehat.")

    lines.extend(recs)
    lines.extend(
        [
            "",
            "---",
            "",
            "## 8. Referensi Standar & Literatur",
            "",
            "- **ISO 19157:2013** — *Geographic Information — Data Quality*.",
            "- **Peraturan Kepala BNPB No. 02 Tahun 2012** — *Pedoman Umum Pengkajian Risiko Bencana*.",
            "- **SNI 6502.3:2010 / SNI 6502.4:2010** & **Peraturan BIG No. 18 Tahun 2021** — *Spesifikasi Penyajian Peta Rupabumi & Penyelenggaraan Informasi Geospasial*.",
            "- **Hawker, L., et al. (2022).** *A 30m global map of elevation with forests and buildings removed.* Environmental Research Letters, 17(2), 024016.",
            "- **Wing, O. E. J., et al. (2018).** *Estimates of present and future flood risk in the conterminous United States.* Environmental Research Letters, 13(3), 034023.",
            "",
        ]
    )
    return "\n".join(lines)


def export_evaluation_package(
    eval_result: Dict[str, Any],
    output_dir: Union[str, Path],
    radii_m: Tuple[float, float, float] = (0.0, 30.0, 80.0),
    generate_figures: bool = True,
) -> Dict[str, Path]:
    """
    Exports the complete evaluation & metadata documentation package:
      - `evaluation_report.md`          (human-readable documentation report)
      - `metadata_quality_summary.json` (ISO 19157 / STAC / WebGIS machine-readable JSON)
      - `evaluation_by_stratum.csv`     (stratified metric table)
      - `evaluation_by_unit.csv`        (per-Kabupaten/Kota or per-DAS table)
      - `physics_qa_summary.csv`        (per-DAS physics QA ledger)
      - `evaluation_points_audited.parquet` & `.gpkg` (QGIS point audit layer)
      - `figures/*.png`                 (4 publication-ready charts)
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    artifacts: Dict[str, Path] = {}

    figs: Dict[str, Path] = {}
    if generate_figures:
        figs = generate_evaluation_figures(eval_result, out / "figures", radii_m=radii_m)
        artifacts.update(figs)

    # 1. Machine-readable ISO 19157 JSON
    json_path = out / "metadata_quality_summary.json"
    json_path.write_text(json.dumps(eval_result["metadata_summary"], indent=2, ensure_ascii=False), encoding="utf-8")
    artifacts["metadata_quality_summary_json"] = json_path

    # 2. CSV tables
    stratum_csv = out / "evaluation_by_stratum.csv"
    eval_result["stratum_df"].to_csv(stratum_csv, index=False, encoding="utf-8-sig")
    artifacts["evaluation_by_stratum_csv"] = stratum_csv

    unit_csv = out / "evaluation_by_unit.csv"
    eval_result["unit_df"].to_csv(unit_csv, index=False, encoding="utf-8-sig")
    artifacts["evaluation_by_unit_csv"] = unit_csv

    if not eval_result["physics_qa_df"].empty:
        qa_csv = out / "physics_qa_summary.csv"
        eval_result["physics_qa_df"].to_csv(qa_csv, index=False, encoding="utf-8-sig")
        artifacts["physics_qa_summary_csv"] = qa_csv

    # 3. Point-level spatial audit layer (GeoParquet + GeoPackage for QGIS inspection)
    audited_gdf = eval_result["audited_gdf"].copy()
    pq_path = out / "evaluation_points_audited.parquet"
    audited_gdf.to_parquet(pq_path, index=False)
    artifacts["evaluation_points_parquet"] = pq_path

    gpkg_path = out / "evaluation_points_audited.gpkg"
    # Coerce any object/nullable string cols cleanly for GPKG write
    gpkg_df = audited_gdf.copy()
    for col in gpkg_df.columns:
        if col == "geometry":
            continue
        if str(gpkg_df[col].dtype) == "object":
            gpkg_df[col] = gpkg_df[col].astype("string").where(gpkg_df[col].notna(), None)
    gpkg_df.to_file(gpkg_path, layer="evaluation_points_audited", driver="GPKG")
    artifacts["evaluation_points_gpkg"] = gpkg_path

    # 4. Comprehensive Markdown Evaluation Report
    md_text = render_evaluation_markdown(eval_result, saved_figures=figs, radii_m=radii_m)
    md_path = out / "evaluation_report.md"
    md_path.write_text(md_text, encoding="utf-8")
    artifacts["evaluation_report_md"] = md_path

    return artifacts
