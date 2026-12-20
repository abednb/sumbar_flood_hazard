"""
clean_qfield_survey.py
======================
Supervision QC & Standardization Engine for QField flood ground-truth surveys.

Pipeline Flow (Bronze -> QC Gate -> Silver / Gold):
  - Raw compiled input (Bronze, immutable): `data_raw/qfield_survey/`
  - Optional supervisor overrides:          `data/qfield_qc_overrides.csv`
  - QC-passed per-Kabupaten folders:        `data/qfield_survey_qcpassed/<Kab>/`
      * `<Kab>_Data.gpkg` (single clean `flood_hwm_survey` layer, EPSG:4326)
      * `<Kab>_photos/`   (EXIF-orientation-corrected photos + `_unlinked_extra/`)
  - Provincial master ground-truth layers:
      * `data/survey_flood_ground_truth.gpkg`    (layer `flood_hwm_survey`, EPSG:4326)
      * `data/survey_flood_ground_truth.parquet` (Cloud-Native GeoParquet, EPSG:4326)
  - QC artifacts:
      * `data/qfield_survey_qcpassed/qc_summary.csv`
      * `data/qfield_survey_qcpassed/qc_manifest.json`
      * `data/qfield_survey_qcpassed/qc_review_map.html`

Used both from CLI (`python scripts/clean_qfield_survey.py`) and interactively
from `notebook/master/00b_qfield_survey_qc.ipynb`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from PIL import Image, ImageOps
from shapely.geometry import Point

script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))
import _env  # noqa: F401

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".webp", ".bmp"}

# Official V2 QField column order (matches Field Survey.qgz & survey_flood_ground_truth.qml)
V2_CORE_COLS = [
    "surveyor_id",
    "event_date",
    "hwm_type",
    "water_depth_cm",
    "flood_duration",
    "flow_source",
    "land_cover_ground",
    "photo_hwm",
    "interviewee_role",
    "interviewee_name",
    "notes",
]

ENRICHED_COLS = [
    "point_uid",
    "source_key",
    "kab_kota",
    "kecamatan",
    "desa_kel",
    "is_flooded",
    "validation_use",
    "photo_status",
    "photo_exif_orient_orig",
    "photo_gps_offset_m",
    "dem_elev_m",
    "dem_slope_deg",
    "position_qc_status",
    "extra_photos",
    "source_folder",
    "qa_flags",
]

OVERRIDE_COLUMNS = [
    "source_key",
    "point_uid",
    "action",
    "override_lat",
    "override_lon",
    "override_depth_cm",
    "override_duration_hrs",
    "override_event_date",
    "override_is_flooded",
    "override_validation_use",
    "rotate_photo_deg",
    "override_photo_file",
    "qc_reviewer",
    "qc_notes",
]

KAB_CODE_MAP = {
    "Agam": "AGM",
    "Dharmasraya": "DHR",
    "Kepulauan Mentawai": "MTW",
    "Kota Bukittinggi": "BKT",
    "Kota Padang": "PDG",
    "Kota Padang Panjang": "PPJ",
    "Kota Pariaman": "PRM",
    "Kota Payakumbuh": "PYK",
    "Kota Sawahlunto": "SWL",
    "Kota Solok": "KSL",
    "Lima Puluh Kota": "LPK",
    "Padang Pariaman": "PPR",
    "Pasaman": "PSM",
    "Pasaman Barat": "PSB",
    "Pesisir Selatan": "PSL",
    "Sijunjung": "SJJ",
    "Solok": "SLK",
    "Solok Selatan": "SLS",
    "Tanah Datar": "TDR",
}

COLUMN_RENAME_MAP = {
    "surveyor_i": "surveyor_id",
    "water_dept": "water_depth_cm",
    "flood_dura": "flood_duration",
    "flood_duration_hrs": "flood_duration",
    "flow_sourc": "flow_source",
    "land_cover": "land_cover_ground",
    "interviewe": "interviewee_role",
    "intervie_1": "interviewee_name",
}

SURVEYOR_CANONICAL_MAP = {
    "abed": "Abed",
    "abes": "Abed",
    "dimas": "Dimas",
    "galih": "Galih",
    "yusuf": "Yusuf",
    "alvio": "Alvio",
    "agus": "Agus",
    "ali": "Ali",
    "iman": "Iman",
    "randhi": "Randhi",
    "ridho": "Ridho",
    "taufik": "Taufik",
    "elgo": "Elgo",
    "imas": "Imas",
    "pasaman": "Tim Pasaman",
    "pasaman barat": "Tim Pasaman Barat",
    "pasbar": "Tim Pasaman Barat",
    "pas ar": "Tim Pasaman Barat",
    "tanah datar": "Tim Tanah Datar",
    "tanah datat": "Tim Tanah Datar",
    "tanah datar8": "Tim Tanah Datar",
    "tqnah datar": "Tim Tanah Datar",
    "padang pariaman": "Tim Padang Pariaman",
    "tim padang pariaman": "Tim Padang Pariaman",
    "riza/payakumbuh": "Riza / Payakumbuh",
    "riza/payakumbu": "Riza / Payakumbuh",
    "payakumbuah": "Tim Payakumbuh",
}

HWM_TYPE_MAP = {
    "Eye-witness memory only": ("Hanya sebatas ingatan Informan", "v1_en_hwm_harmonized"),
    "Mudline on wall / pillar": ("Bekas sedimen/lumpur pada dinding", "v1_en_hwm_harmonized"),
    "Debris caught on fence / tree": ("Puing tersangkut di pagar/pohon", "v1_en_hwm_harmonized"),
    "Water stain on building interior": ("Noda bekas banjir pada interior bangunan", "v1_en_hwm_harmonized"),
}

FLOW_SOURCE_MAP = {
    "River Bank Overtopping (Fluvial)": ("Luapan Air Sungai (Fluvial)", "v1_en_flow_source_harmonized", None),
    "Tidal / Coastal Backwater": ("Air Laut (Coastal)", "v1_en_flow_source_harmonized", None),
    "Local Heavy Rainfall / Runoff (Pluvial)": (
        "Genangan Lokal Hujan Intensitas Tinggi (Pluvial)",
        "v1_en_flow_source_harmonized",
        None,
    ),
    "Clogged Bridge / Culvert Drainage": (
        "Genangan Lokal Hujan Intensitas Tinggi (Pluvial)",
        "v1_en_flow_source_harmonized",
        "Sumber asli: Drainase/Jembatan Tersumbat",
    ),
}

LAND_COVER_MAP = {
    "Perkebunan / Kabun Campuran": ("Perkebunan / Kebun Campuran", "landcover_typo_fixed"),
    "Permukiman Padat": ("Permukiman / Lahan Terbangun", "v1_landcover_harmonized"),
    "Hutan / Perkebunan Padat": ("Hutan", "v1_landcover_harmonized"),
    "Dense Settlement / Paved Concrete": ("Permukiman / Lahan Terbangun", "v1_en_landcover_harmonized"),
    "Paddy Field / Agriculture": ("Lahan Sawah / Pertanian", "v1_en_landcover_harmonized"),
    "Shrub / Bare Soil": ("Semak / Tanah Kosong", "v1_en_landcover_harmonized"),
    "Riparian / Dense Forest": ("Hutan", "v1_en_landcover_harmonized"),
}


# -----------------------------------------------------------------------------
# General Helpers
# -----------------------------------------------------------------------------

def kab_slug(kab_name: str) -> str:
    """Converts official WADMKK name to clean underscore filename prefix (e.g. 'Lima Puluh Kota' -> 'Lima_Puluh_Kota')."""
    return re.sub(r"\s+", "_", kab_name.strip())


def clean_str(val: Any) -> Optional[str]:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    s = str(val).strip()
    if not s or s.lower() in {"nan", "none", "null"}:
        return None
    return s


def md5_file(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _to_float(val: Any) -> float:
    if hasattr(val, "numerator") and hasattr(val, "denominator"):
        return float(val.numerator) / float(val.denominator) if val.denominator else 0.0
    if isinstance(val, tuple) and len(val) == 2:
        return float(val[0]) / float(val[1]) if val[1] else 0.0
    return float(val)


def read_photo_exif(img_path: Path) -> Dict[str, Any]:
    """Reads image dimensions, EXIF orientation tag (274), capture datetime, and WGS84 GPS."""
    info: Dict[str, Any] = {
        "width": None,
        "height": None,
        "orientation": 1,
        "datetime": None,
        "lat": None,
        "lon": None,
        "error": None,
    }
    try:
        with Image.open(img_path) as im:
            info["width"], info["height"] = im.size
            exif = im.getexif()
            if not exif:
                return info
            ori = exif.get(274, 1)
            info["orientation"] = int(ori) if ori is not None else 1
            info["datetime"] = exif.get(36867) or exif.get(306)
            try:
                ifd = exif.get_ifd(34665)
                if ifd and ifd.get(36867):
                    info["datetime"] = ifd.get(36867)
            except Exception:
                pass
            try:
                gps = exif.get_ifd(34853)
                if gps and 2 in gps and 4 in gps:
                    lat_dms, lon_dms = gps[2], gps[4]
                    lat_ref = gps.get(1, "N")
                    lon_ref = gps.get(3, "E")
                    lat = _to_float(lat_dms[0]) + _to_float(lat_dms[1]) / 60.0 + _to_float(lat_dms[2]) / 3600.0
                    lon = _to_float(lon_dms[0]) + _to_float(lon_dms[1]) / 60.0 + _to_float(lon_dms[2]) / 3600.0
                    if lat_ref in ("S", b"S"):
                        lat = -lat
                    if lon_ref in ("W", b"W"):
                        lon = -lon
                    if -5.0 <= lat <= 3.0 and 97.0 <= lon <= 104.0:
                        info["lat"] = round(lat, 6)
                        info["lon"] = round(lon, 6)
            except Exception:
                pass
    except Exception as exc:
        info["error"] = str(exc)
    return info


def read_exif_gps(img_path: Path) -> Tuple[Optional[float], Optional[float]]:
    ex = read_photo_exif(img_path)
    return ex["lat"], ex["lon"]


def copy_and_fix_photo_orientation(
    src: Path,
    dst: Path,
    fix_exif_orientation: bool = True,
    extra_rotate_cw_deg: int = 0,
    jpeg_quality: int = 92,
) -> Tuple[bool, int]:
    """
    Copies `src` to `dst`, physically transposing pixels upright when EXIF Orientation
    is 2..8 (or when supervisor requests manual clockwise rotation `extra_rotate_cw_deg`).
    Resets EXIF Orientation tag (274) to 1 while preserving GPS and DateTime EXIF tags.

    Returns `(was_rotated, original_exif_orientation)`.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    rot_cw = int(extra_rotate_cw_deg or 0) % 360
    ext = src.suffix.lower()

    try:
        with Image.open(src) as im:
            exif = im.getexif()
            orig_ori = int(exif.get(274, 1)) if exif else 1
            needs_exif_fix = fix_exif_orientation and orig_ori in {2, 3, 4, 5, 6, 7, 8}
            needs_manual_rot = rot_cw != 0

            if not needs_exif_fix and not needs_manual_rot:
                shutil.copy2(src, dst)
                return False, orig_ori

            out_im = ImageOps.exif_transpose(im) if needs_exif_fix else im.copy()
            if needs_manual_rot:
                # PIL rotates counter-clockwise, so negate CW degrees
                out_im = out_im.rotate(-rot_cw, expand=True)

            # Reset Orientation tag to 1 (Normal) while preserving GPS & DateTime tags
            if exif:
                exif[274] = 1
                exif_bytes = exif.tobytes()
            else:
                exif_bytes = None

            if ext in {".jpg", ".jpeg"}:
                if out_im.mode not in ("RGB", "L"):
                    out_im = out_im.convert("RGB")
                save_kwargs: Dict[str, Any] = {"quality": jpeg_quality, "subsampling": 0}
                if exif_bytes:
                    save_kwargs["exif"] = exif_bytes
                out_im.save(dst, format="JPEG", **save_kwargs)
            else:
                out_im.save(dst)
            return True, orig_ori
    except Exception:
        shutil.copy2(src, dst)
        return False, 1


def extract_photo_date(photo_ref: Optional[str]) -> Optional[str]:
    if not photo_ref:
        return None
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", str(photo_ref))
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.search(r"(20\d{2})-(\d{2})-(\d{2})", str(photo_ref))
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return None


def approx_dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return float(np.hypot((lat1 - lat2) * 111320.0, (lon1 - lon2) * 111320.0 * np.cos(np.radians(lat1))))


# -----------------------------------------------------------------------------
# Attribute Harmonization & Logic Rules
# -----------------------------------------------------------------------------

def standardize_surveyor(raw: Optional[str], source_layer: Optional[str], flags: List[str]) -> Optional[str]:
    s = clean_str(raw)
    if s is None:
        if source_layer and "a3aba209" in str(source_layer) and "dimas" not in str(source_layer).lower():
            flags.append("surveyor_inferred_from_layer")
            return "Tim Padang Pariaman"
        return None
    key = re.sub(r"\s+", " ", s).lower()
    if key in SURVEYOR_CANONICAL_MAP:
        canon = SURVEYOR_CANONICAL_MAP[key]
        if canon != raw:
            flags.append("surveyor_standardized")
        return canon
    titled = " ".join(w.capitalize() for w in s.split())
    if titled != raw:
        flags.append("surveyor_case_fixed")
    return titled


def parse_v1_interviewee(raw_nr: Optional[str], flags: List[str]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Splits V1 combined `interviewee_name_role` into (interviewee_role, interviewee_name, note_extra)."""
    s = clean_str(raw_nr)
    if not s:
        return None, None, None

    low = s.lower()
    flags.append("v1_interviewee_split")

    if "/" in s:
        left, right = [p.strip() for p in s.split("/", 1)]
        rlow = right.lower()
        name = " ".join(w.capitalize() for w in left.split())
        if "bpbd" in rlow or "damkar" in rlow:
            inst = "BPBD" if "bpbd" in rlow else "Damkar"
            return "Petugas Lapangan dari Instansi terkait", f"{name} ({inst})", None
        if "pemilik" in rlow or "warga" in rlow or "penghuni" in rlow:
            return "Penghuni atau Pemilik Bangunan", name, None
        return "Penghuni atau Pemilik Bangunan", name, f"Info informan: {s}"

    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        p0_low, p1_low = parts[0].lower(), parts[1].lower()
        if any(k in p0_low for k in ["wali jorong", "wali nagari", "wali nagri", "staf jorong", "sekretaris"]):
            if "wali jorong" in p0_low or "staf jorong" in p0_low:
                return "Kepala Dusun atau sejenisnya", None, f"Informan: {s}"
            if "wali nagari" in p0_low or "wali nagri" in p0_low:
                return "Kepala Desa / Lurah", None, f"Informan: {s}"
            if "sekretaris kecamatan" in p0_low:
                return "Sekretaris Camat", None, f"Informan: {s}"
        else:
            name = " ".join(w.upper() if w.lower() == "ss" else w.capitalize() for w in parts[0].split())
            if "wali nagari" in p1_low or "wali nagri" in p1_low:
                return "Kepala Desa / Lurah", name, None
            if "sekretaris kecamatan" in p1_low:
                return "Sekretaris Camat", name, None
            if "kasi kecamatan" in p1_low or "kasi kesra" in p1_low:
                return "Petugas Lapangan dari Instansi terkait", name, None
            if "wali jorong" in p1_low:
                return "Kepala Dusun atau sejenisnya", name, None
            return "Petugas Lapangan dari Instansi terkait", name, f"Jabatan: {parts[1]}"

    if any(k in low for k in ["wali jorong", "wali jurong"]):
        return "Kepala Dusun atau sejenisnya", None, None
    if any(k in low for k in ["wali nagari", "wali nagri"]):
        return "Kepala Desa / Lurah", None, None
    if "sekretaris kecamatan" in low:
        return "Sekretaris Camat", None, None
    if any(k in low for k in ["kasi kesra", "kasi kecamatan", "staff kelurahan", "staf kelurahan", "bpbd", "petugas desa", "pejabat desa"]):
        if "bpbd" in low:
            return "Petugas Lapangan dari Instansi terkait", "BPBD", None
        if "petugas desa" in low:
            return "Petugas Lapangan dari Instansi terkait", None, "Informan: Petugas Desa"
        if "pejabat desa" in low:
            return "Petugas Lapangan dari Instansi terkait", None, "Informan: Pejabat Desa"
        return "Petugas Lapangan dari Instansi terkait", None, None
    if any(k in low for k in ["penghuni", "pemilik rumah", "pemilik lahan", "pemilik bangunan", "warga"]):
        return "Penghuni atau Pemilik Bangunan", None, None
    if "marbot" in low:
        return "Ketua Adat atau Tokoh Masyarakat", None, "Informan: Marbot Masjid"

    name_clean = " ".join(w.capitalize() for w in s.split())
    return "Penghuni atau Pemilik Bangunan", name_clean, None


def standardize_interviewee(
    role: Optional[str], name: Optional[str], v1_nr: Optional[str], flags: List[str]
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    r = clean_str(role)
    n = clean_str(name)

    if r is None and n is None and clean_str(v1_nr) is not None:
        return parse_v1_interviewee(v1_nr, flags)

    if n == "-":
        n = None
        flags.append("dash_name_cleared")

    if n is not None:
        n_low = n.lower()
        if n_low == "bpbd":
            if n != "BPBD":
                flags.append("interviewee_case_fixed")
            n = "BPBD"
            if r is None:
                r = "Petugas Lapangan dari Instansi terkait"
                flags.append("role_inferred_from_name")
        elif n_low in {"kepala desa", "kepala nagari", "walinagari"}:
            if r is None:
                r = "Kepala Desa / Lurah"
                flags.append("role_inferred_from_name")
            n = None
            flags.append("role_removed_from_name")
        else:
            titled = " ".join(w.upper() if w.lower() == "bpbd" else w.capitalize() for w in n.split())
            if titled != name:
                flags.append("interviewee_case_fixed")
            n = titled

    return r, n, None


def parse_duration_hours(raw_dur: Any, notes: Optional[str], flags: List[str]) -> Tuple[Optional[float], Optional[str]]:
    """Converts numeric or Indonesian free-text flood duration into numeric hours (float)."""
    s = clean_str(raw_dur)

    if s is None:
        if notes:
            m = re.search(r"tergenang\s+selama\s+(\d+)\s*hari", notes.lower())
            if m:
                hrs = float(m.group(1)) * 24.0
                flags.append("duration_recovered_from_notes")
                return hrs, None
        return None, None

    try:
        return float(s.replace(",", ".")), None
    except ValueError:
        pass

    low = s.lower()
    flags.append("duration_parsed_from_text")

    if re.fullmatch(r"24\s*x\s*7", low):
        return 168.0, None
    if "tinggi 2 hari" in low and "surut 4 hari" in low:
        return 96.0, f"Durasi asli: {s}"
    if "3 hari jalan" in low and "7hari" in low:
        return 72.0, f"Durasi asli: {s}"
    if "seminggu" in low:
        return 168.0, f"Durasi asli: {s}"

    m_wk_rng = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*minggu", low)
    if m_wk_rng:
        mid_wk = (float(m_wk_rng.group(1)) + float(m_wk_rng.group(2))) / 2.0
        return round(mid_wk * 168.0, 1), f"Durasi asli: {s}"

    m_day_rng = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*hari", low)
    if m_day_rng:
        mid_d = (float(m_day_rng.group(1)) + float(m_day_rng.group(2))) / 2.0
        return round(mid_d * 24.0, 1), f"Durasi asli: {s}"

    m_day = re.search(r"(\d+(?:\.\d+)?)\s*hari", low)
    if m_day:
        return round(float(m_day.group(1)) * 24.0, 1), None

    m_hr = re.search(r"(\d+(?:\.\d+)?)\s*jam", low)
    if m_hr:
        extra = f"Durasi asli: {s}" if len(low) > len(m_hr.group(0)) + 2 else None
        return round(float(m_hr.group(1)), 1), extra

    return None, f"Durasi tidak terurai: {s}"


def is_confirmed_dry(depth_val: Optional[float], hwm: Optional[str], notes: Optional[str]) -> bool:
    """Identifies confirmed non-flooded (True Negative) ground-truth points without false positives."""
    if depth_val is not None and depth_val == 0.0:
        return True
    if depth_val is not None and depth_val > 0.0:
        return False
    if hwm is not None:
        return False
    if not notes:
        return False
    nlow = notes.lower()
    if any(k in nlow for k in ["tetapi", "tapi ketika"]):
        return False
    dry_phrases = [
        "tidak banjir",
        "tidak pernah banjir",
        "tidak pernah terjadi banjir",
        "tidak ada banjir",
        "tidak terdampak banjir",
        "belum pernah terjadi banjir",
        "belum pernah terdampak banjir",
        "tidak sampai meluap",
    ]
    return any(p in nlow for p in dry_phrases)


def append_note(base_note: Optional[str], extra: Optional[str]) -> Optional[str]:
    b = clean_str(base_note)
    e = clean_str(extra)
    if b and e:
        if e.lower() in b.lower():
            return b
        return f"{b} | {e}"
    return b or e


# -----------------------------------------------------------------------------
# Supervisor Override CSV Template & Loader
# -----------------------------------------------------------------------------

def ensure_overrides_template(overrides_csv: Path) -> Path:
    """Creates an empty documented QC overrides CSV template if it does not yet exist."""
    overrides_csv.parent.mkdir(parents=True, exist_ok=True)
    if not overrides_csv.exists():
        pd.DataFrame(columns=OVERRIDE_COLUMNS).to_csv(overrides_csv, index=False, encoding="utf-8-sig")
    return overrides_csv


def load_qc_overrides(overrides_csv: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Loads supervisor QC overrides indexed by `source_key` (preferred) or `point_uid`."""
    if overrides_csv is None or not Path(overrides_csv).exists():
        return {}
    odf = pd.read_csv(overrides_csv, dtype=str)
    if odf.empty:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for _, row in odf.iterrows():
        sk = clean_str(row.get("source_key"))
        uid = clean_str(row.get("point_uid"))
        key = sk or uid
        if not key or key.startswith("#"):
            continue
        out[key] = {c: clean_str(row.get(c)) for c in OVERRIDE_COLUMNS if c in odf.columns}
    return out


# -----------------------------------------------------------------------------
# Stage 1: Raw Inventory & Schema Diagnostics
# -----------------------------------------------------------------------------

def inspect_raw_inventory(raw_dir: Path) -> pd.DataFrame:
    """Scans `data_raw/qfield_survey/` and returns a per-folder structural audit table."""
    rows = []
    for folder in sorted(raw_dir.iterdir()):
        if not folder.is_dir():
            continue
        gpkgs = sorted(folder.glob("*.gpkg"))
        subdirs = [d.name for d in sorted(folder.iterdir()) if d.is_dir()]
        other_files = [f.name for f in sorted(folder.iterdir()) if f.is_file() and f.suffix.lower() != ".gpkg"]
        photos = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in PHOTO_EXTS]

        n_extra_layers = 0
        n_pt_rows = 0
        schema_tag = "none"
        orient_rot_cnt = 0

        for p in photos:
            ex = read_photo_exif(p)
            if ex["orientation"] in {2, 3, 4, 5, 6, 7, 8}:
                orient_rot_cnt += 1

        for gpkg in gpkgs:
            conn = sqlite3.connect(str(gpkg))
            tables = [r[0] for r in conn.execute("SELECT table_name FROM gpkg_contents").fetchall()]
            conn.close()
            for t in tables:
                gdf = gpd.read_file(gpkg, layer=t)
                gtypes = set(gdf.geometry.geom_type.dropna().unique()) if "geometry" in gdf.columns else set()
                if gtypes & {"Point", "MultiPoint"}:
                    n_pt_rows += len(gdf)
                    cols = set(gdf.columns)
                    if "surveyor_i" in cols:
                        schema_tag = "Shapefile-Truncated (10-char)"
                    elif "photo_wa" in cols:
                        schema_tag = "V2 + Linked WA/GPSMap"
                    elif "layer" in cols and "path" in cols:
                        schema_tag = "V2 + QGIS Merge Cols"
                    elif "interviewee_name_role" in cols:
                        sample_hwm = set(gdf["hwm_type"].dropna().astype(str).unique()) if "hwm_type" in cols else set()
                        if any(v in HWM_TYPE_MAP for v in sample_hwm):
                            schema_tag = "V1 Legacy (English QML)"
                        else:
                            schema_tag = "V1 Legacy (Indonesian)"
                    else:
                        schema_tag = "V2 Standard"
                else:
                    n_extra_layers += 1

        rows.append({
            "raw_folder": folder.name,
            "gpkg_files": ", ".join(p.name for p in gpkgs),
            "point_rows": n_pt_rows,
            "extra_polygon_layers": n_extra_layers,
            "schema_detected": schema_tag,
            "photo_subdirs": ", ".join(subdirs),
            "photos_on_disk": len(photos),
            "rotated_exif_photos": orient_rot_cnt,
            "other_root_files": ", ".join(other_files),
        })
    return pd.DataFrame(rows)


def load_raw_survey(raw_dir: Path) -> Tuple[gpd.GeoDataFrame, Dict[str, List[Path]]]:
    """Reads only Point survey layers from all raw Kabupaten folders and inventories all image files."""
    gdfs: List[gpd.GeoDataFrame] = []
    folder_photos: Dict[str, List[Path]] = {}

    for folder in sorted(raw_dir.iterdir()):
        if not folder.is_dir():
            continue
        photos = [p for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix.lower() in PHOTO_EXTS]
        folder_photos[folder.name] = photos

        for gpkg in sorted(folder.glob("*.gpkg")):
            conn = sqlite3.connect(str(gpkg))
            tables = [r[0] for r in conn.execute("SELECT table_name FROM gpkg_contents").fetchall()]
            conn.close()
            for t in tables:
                gdf = gpd.read_file(gpkg, layer=t)
                if gdf.empty or "geometry" not in gdf.columns:
                    continue
                gtypes = set(gdf.geometry.geom_type.dropna().unique())
                if not (gtypes & {"Point", "MultiPoint"}):
                    continue
                gdf = gdf.to_crs("EPSG:4326") if gdf.crs is not None else gdf.set_crs("EPSG:4326")
                gdf = gdf.rename(columns=COLUMN_RENAME_MAP)
                gdf["_source_folder"] = folder.name
                gdf["_source_gpkg"] = gpkg.name
                gdf["_source_layer_orig"] = t
                gdf["_source_row"] = range(len(gdf))
                gdfs.append(gdf)

    combined = gpd.GeoDataFrame(pd.concat(gdfs, ignore_index=True), crs="EPSG:4326")
    return combined, folder_photos


def deduplicate_and_filter(df: gpd.GeoDataFrame) -> Tuple[gpd.GeoDataFrame, Dict[str, Any]]:
    """Removes exact cross-folder duplicates and completely empty ghost taps."""
    dropped_log: Dict[str, List[str]] = {"exact_duplicates": [], "empty_ghosts": [], "excluded_by_qc": []}

    core_check = [
        c for c in [
            "surveyor_id", "event_date", "hwm_type", "water_depth_cm", "flood_duration",
            "flow_source", "land_cover_ground", "photo_hwm", "interviewee_role",
            "interviewee_name", "interviewee_name_role", "notes"
        ] if c in df.columns
    ]
    keep_mask = np.ones(len(df), dtype=bool)
    for idx, r in df.iterrows():
        filled = sum(1 for c in core_check if clean_str(r.get(c)) is not None)
        if filled <= 1 and clean_str(r.get("notes")) is None and clean_str(r.get("photo_hwm")) is None and pd.isna(r.get("water_depth_cm")):
            keep_mask[idx] = False
            dropped_log["empty_ghosts"].append(f"{r['_source_folder']}#{r['_source_row']}")

    df = df[keep_mask].reset_index(drop=True)

    df_utm = df.to_crs("EPSG:32747")
    xs, ys = df_utm.geometry.x.values, df_utm.geometry.y.values
    dup_drop = set()
    for i in range(len(df)):
        if i in dup_drop:
            continue
        p1 = clean_str(df.loc[i, "photo_hwm"])
        b1 = Path(p1.replace("\\", "/")).name.lower() if p1 else ""
        for j in range(i + 1, len(df)):
            if j in dup_drop:
                continue
            if df.loc[i, "_source_folder"] == df.loc[j, "_source_folder"]:
                continue
            dist = float(np.hypot(xs[i] - xs[j], ys[i] - ys[j]))
            p2 = clean_str(df.loc[j, "photo_hwm"])
            b2 = Path(p2.replace("\\", "/")).name.lower() if p2 else ""
            if dist < 1.0 and b1 and b1 == b2:
                dup_drop.add(j)
                dropped_log["exact_duplicates"].append(
                    f"Dropped {df.loc[j, '_source_folder']}#{df.loc[j, '_source_row']} "
                    f"(exact dup of {df.loc[i, '_source_folder']}#{df.loc[i, '_source_row']}, photo={b1})"
                )

    df = df.drop(index=list(dup_drop)).reset_index(drop=True)
    return df, dropped_log


def sample_dem_elevation_and_slope(
    gdf_4326: gpd.GeoDataFrame, dem_path: Optional[Path]
) -> Tuple[np.ndarray, np.ndarray]:
    """Samples elevation (m) and local 3x3 terrain slope (degrees) from FABDEM at each point."""
    n = len(gdf_4326)
    elevs = np.full(n, np.nan, dtype=np.float64)
    slopes = np.full(n, np.nan, dtype=np.float64)
    if dem_path is None or not Path(dem_path).exists() or n == 0:
        return elevs, slopes

    with rasterio.open(dem_path) as src:
        pts_dem = gdf_4326.to_crs(src.crs)
        H, W = src.height, src.width
        nodata = src.nodata
        is_geo = src.crs.is_geographic
        res_x, res_y = abs(src.transform.a), abs(src.transform.e)

        for i, geom in enumerate(pts_dem.geometry):
            if geom is None or geom.is_empty:
                continue
            try:
                r, c = src.index(geom.x, geom.y)
                if not (1 <= r < H - 1 and 1 <= c < W - 1):
                    continue
                win = rasterio.windows.Window(c - 1, r - 1, 3, 3)
                patch = src.read(1, window=win).astype(np.float64)
                if nodata is not None:
                    patch = np.where(patch == nodata, np.nan, patch)
                patch = np.where((patch <= -500.0) | (patch >= 1e5), np.nan, patch)
                center = patch[1, 1]
                if np.isfinite(center):
                    elevs[i] = round(float(center), 1)
                if np.isfinite(patch).all():
                    if is_geo:
                        dx_m = res_x * 111320.0 * np.cos(np.radians(geom.y))
                        dy_m = res_y * 111320.0
                    else:
                        dx_m, dy_m = res_x, res_y
                    dz_dx = ((patch[0, 2] + 2 * patch[1, 2] + patch[2, 2]) - (patch[0, 0] + 2 * patch[1, 0] + patch[2, 0])) / (8.0 * dx_m)
                    dz_dy = ((patch[2, 0] + 2 * patch[2, 1] + patch[2, 2]) - (patch[0, 0] + 2 * patch[0, 1] + patch[0, 2])) / (8.0 * dy_m)
                    slopes[i] = round(float(np.degrees(np.arctan(np.hypot(dz_dx, dz_dy)))), 2)
            except Exception:
                continue

    return elevs, slopes


# -----------------------------------------------------------------------------
# Stage 2: Clean, Harmonize, Diagnose & Apply Supervisor Overrides (In-Memory)
# -----------------------------------------------------------------------------

def stage_clean_and_diagnose(
    raw_dir: Path,
    boundary_kabkot: Path,
    boundary_kec: Path,
    boundary_desa: Path,
    dem_path: Optional[Path] = None,
    lakes_path: Optional[Path] = None,
    overrides_csv: Optional[Path] = None,
    max_gps_offset_m: float = 150.0,
    max_slope_deg: float = 15.0,
) -> Dict[str, Any]:
    """
    Runs full deduplication, schema harmonization, attribute/logic cleaning,
    photo resolution, EXIF GPS & orientation diagnostics, DEM slope checks,
    and supervisor overrides in-memory for interactive QC review before export.
    """
    raw_df, folder_photos = load_raw_survey(raw_dir)
    n_raw = len(raw_df)
    df, dropped_log = deduplicate_and_filter(raw_df)
    overrides = load_qc_overrides(overrides_csv)

    # Pre-index photos per raw folder
    folder_photo_by_name: Dict[str, Dict[str, Path]] = {}
    folder_photo_by_stem: Dict[str, Dict[str, Path]] = {}
    exif_cache_by_path: Dict[Path, Dict[str, Any]] = {}
    for fname, plist in folder_photos.items():
        folder_photo_by_name[fname] = {p.name.lower(): p for p in plist}
        folder_photo_by_stem[fname] = {p.stem.lower(): p for p in plist}
        for p in plist:
            exif_cache_by_path[p] = read_photo_exif(p)

    # Load boundaries
    kab_gdf = gpd.read_file(boundary_kabkot).to_crs("EPSG:4326")
    kab_col = "WADMKK" if "WADMKK" in kab_gdf.columns else "NAMOBJ"
    kab_diss = kab_gdf[[kab_col, "geometry"]].dissolve(by=kab_col, as_index=False)
    kec_gdf = gpd.read_file(boundary_kec).to_crs("EPSG:4326")[["WADMKC", "geometry"]]
    desa_gdf = gpd.read_file(boundary_desa).to_crs("EPSG:4326")
    desa_col = "NAMOBJ" if "NAMOBJ" in desa_gdf.columns else "WADMKD"
    desa_sub = desa_gdf[[desa_col, "geometry"]]

    major_lakes_union = None
    if lakes_path is not None and Path(lakes_path).exists():
        lg = gpd.read_file(lakes_path).to_crs("EPSG:32747")
        lg["area_km2"] = lg.geometry.buffer(0).area / 1e6
        big_lakes = lg[lg["area_km2"] >= 5.0].to_crs("EPSG:4326")
        if not big_lakes.empty:
            major_lakes_union = big_lakes.geometry.union_all()

    # Apply coordinate overrides FIRST (so spatial join uses corrected coordinates!)
    df["_source_key"] = df.apply(lambda r: f"{r['_source_folder']}#{int(r['_source_row'])}", axis=1)

    # Pre-check within-folder duplicate photo refs using original coordinates
    dup_photo_keep_key: Dict[Tuple[str, str], Tuple[str, int]] = {}
    for (fld, pref), grp in df.groupby(["_source_folder", "photo_hwm"], dropna=True):
        if len(grp) > 1:
            bname = Path(str(pref).replace("\\", "/")).name.lower()
            pfile = folder_photo_by_name.get(fld, {}).get(bname)
            ex = exif_cache_by_path.get(pfile, {}) if pfile else {}
            plat, plon = ex.get("lat"), ex.get("lon")
            if plat is not None and plon is not None:
                best_key, best_d = None, 1e18
                for _, gr in grp.iterrows():
                    d = approx_dist_m(gr.geometry.y, gr.geometry.x, plat, plon)
                    if d < best_d:
                        best_d = d
                        best_key = (gr["_source_folder"], int(gr["_source_row"]))
                dup_photo_keep_key[(fld, bname)] = best_key
            else:
                first_r = grp.iloc[0]
                dup_photo_keep_key[(fld, bname)] = (first_r["_source_folder"], int(first_r["_source_row"]))

    folder_exif_gps_list: Dict[str, List[Tuple[Path, float, float]]] = {}
    for fld in set(k[0] for k in dup_photo_keep_key.keys()):
        items = []
        for p in folder_photos.get(fld, []):
            ex = exif_cache_by_path[p]
            if ex["lat"] is not None and ex["lon"] is not None:
                items.append((p, ex["lat"], ex["lon"]))
        folder_exif_gps_list[fld] = items

    # Apply exclude / reposition overrides before spatial join
    keep_idx = []
    pos_override_applied: Dict[str, str] = {}
    for idx, r in df.iterrows():
        sk = r["_source_key"]
        ov = overrides.get(sk)
        if ov and (ov.get("action") or "").lower() == "exclude":
            dropped_log["excluded_by_qc"].append(f"{sk} ({ov.get('qc_notes') or 'excluded by QC'})")
            continue
        if ov:
            act = (ov.get("action") or "").lower()
            if act == "set_coords" and ov.get("override_lat") and ov.get("override_lon"):
                new_lat = float(ov["override_lat"])
                new_lon = float(ov["override_lon"])
                df.at[idx, "geometry"] = Point(new_lon, new_lat)
                pos_override_applied[sk] = "qc_coords_overridden"
            elif act == "use_photo_gps":
                raw_p = clean_str(r.get("photo_hwm"))
                if raw_p:
                    bn = Path(raw_p.replace("\\", "/")).name.lower()
                    pf = folder_photo_by_name.get(r["_source_folder"], {}).get(bn) or folder_photo_by_stem.get(r["_source_folder"], {}).get(Path(bn).stem)
                    if pf and exif_cache_by_path[pf]["lat"] is not None:
                        ex = exif_cache_by_path[pf]
                        df.at[idx, "geometry"] = Point(ex["lon"], ex["lat"])
                        pos_override_applied[sk] = "qc_repositioned_to_photo_gps"
        keep_idx.append(idx)

    df = df.loc[keep_idx].reset_index(drop=True)

    # Spatial join with BIG admin boundaries
    sj_kab = gpd.sjoin(df[["geometry"]], kab_diss, how="left", predicate="within")
    sj_kab = sj_kab[~sj_kab.index.duplicated(keep="first")]
    df["_kab_kota"] = sj_kab[kab_col].values

    if df["_kab_kota"].isna().any():
        missing_idx = df[df["_kab_kota"].isna()].index
        sj_near = gpd.sjoin_nearest(df.loc[missing_idx, ["geometry"]].to_crs("EPSG:32747"), kab_diss.to_crs("EPSG:32747"), how="left")
        sj_near = sj_near[~sj_near.index.duplicated(keep="first")]
        df.loc[missing_idx, "_kab_kota"] = sj_near[kab_col].values

    sj_kec = gpd.sjoin(df[["geometry"]], kec_gdf, how="left", predicate="within")
    sj_kec = sj_kec[~sj_kec.index.duplicated(keep="first")]
    df["_kecamatan"] = sj_kec["WADMKC"].values

    sj_desa = gpd.sjoin(df[["geometry"]], desa_sub, how="left", predicate="within")
    sj_desa = sj_desa[~sj_desa.index.duplicated(keep="first")]
    df["_desa_kel"] = sj_desa[desa_col].values

    # Deterministic sort
    df = df.sort_values(["_kab_kota", "_source_folder", "_source_row"]).reset_index(drop=True)

    # Sample DEM elevation & slope
    dem_elevs, dem_slopes = sample_dem_elevation_and_slope(df, dem_path)

    cleaned_rows: List[Dict[str, Any]] = []
    linked_source_paths: set[Path] = set()
    linked_source_md5s: set[str] = set()
    missing_photos_report: List[Dict[str, Any]] = []
    qa_flag_counter = Counter()
    kab_seq = Counter()

    for pos_i, r in df.iterrows():
        flags: List[str] = []
        src_folder = str(r["_source_folder"])
        src_row = int(r["_source_row"])
        sk = str(r["_source_key"])
        kab = str(r["_kab_kota"])
        slug = kab_slug(kab)
        kab_seq[kab] += 1
        code = KAB_CODE_MAP.get(kab, slug[:3].upper())
        point_uid = f"SB-{code}-{kab_seq[kab]:03d}"

        ov = overrides.get(sk) or overrides.get(point_uid) or {}
        if sk in pos_override_applied:
            flags.append(pos_override_applied[sk])

        expected_kab_raw = src_folder.replace("QField ", "").replace("Limapuluh Kota", "Lima Puluh Kota")
        if expected_kab_raw.lower() != kab.lower():
            flags.append(f"reassigned_from_{kab_slug(expected_kab_raw)}")

        # 1. Notes + V1 floor elevation & flow velocity preservation
        note = clean_str(r.get("notes"))
        if note is not None:
            note = re.sub(r"\s+", " ", note).strip()

        v1_floor = pd.to_numeric(r.get("floor_elevation_cm"), errors="coerce")
        if pd.notna(v1_floor) and float(v1_floor) > 0:
            note = append_note(note, f"Elevasi lantai: {int(round(float(v1_floor)))} cm")
        v1_vel = clean_str(r.get("flow_velocity_est")) if "flow_velocity_est" in r.index else None
        if v1_vel is not None:
            note = append_note(note, f"Estimasi kecepatan aliran: {v1_vel}")

        # 2. Surveyor ID
        surveyor = standardize_surveyor(r.get("surveyor_id"), r.get("layer"), flags)

        # 3. HWM type
        hwm = clean_str(r.get("hwm_type"))
        if hwm in HWM_TYPE_MAP:
            hwm, hwm_flag = HWM_TYPE_MAP[hwm]
            flags.append(hwm_flag)

        # 4. Water depth (cm) & dry-point logic
        raw_depth = pd.to_numeric(r.get("water_depth_cm"), errors="coerce")
        depth_cm: Optional[float] = None if pd.isna(raw_depth) else float(raw_depth)

        if depth_cm is not None and 0.0 < depth_cm < 5.0:
            flags.append(f"depth_unit_m_to_cm({depth_cm}m->{depth_cm*100:.0f}cm)")
            depth_cm = round(depth_cm * 100.0, 1)

        if depth_cm is None and note:
            m_m = re.search(r"ketinggian\s+mencapai\s+(\d+(?:[.,]\d+)?)\s*meter", note.lower())
            if m_m:
                depth_cm = round(float(m_m.group(1).replace(",", ".")) * 100.0, 1)
                flags.append("depth_recovered_from_notes")

        dry = is_confirmed_dry(depth_cm, hwm, note)
        is_flooded = not dry

        # 5. Flood duration (hours)
        dur_hrs, dur_extra_note = parse_duration_hours(r.get("flood_duration"), note, flags)
        if dur_extra_note:
            note = append_note(note, dur_extra_note)

        # 6. Flow source & land cover
        flow_src = clean_str(r.get("flow_source"))
        if flow_src in FLOW_SOURCE_MAP:
            flow_src, fs_flag, fs_note = FLOW_SOURCE_MAP[flow_src]
            flags.append(fs_flag)
            if fs_note:
                note = append_note(note, fs_note)
        lc = clean_str(r.get("land_cover_ground"))
        if lc in LAND_COVER_MAP:
            lc, lc_flag = LAND_COVER_MAP[lc]
            flags.append(lc_flag)

        # 7. Event date & typo fixes
        ev_date = clean_str(r.get("event_date"))

        if dry:
            if depth_cm is None:
                depth_cm = 0.0
                flags.append("dry_depth_set_0")
            if dur_hrs is None or dur_hrs != 0.0:
                dur_hrs = 0.0
                flags.append("dry_duration_set_0")
            if ev_date is not None:
                ev_date = None
                flags.append("dry_event_date_cleared")
            if flow_src is not None:
                flow_src = None
                flags.append("dry_flow_source_cleared")
            hwm = None
        else:
            photo_dt = extract_photo_date(clean_str(r.get("photo_hwm")))
            if ev_date and photo_dt:
                if ev_date > photo_dt and ev_date.startswith("2026-11-"):
                    ev_date = "2025-" + ev_date[5:]
                    flags.append("event_date_year_typo_fixed")
                elif ev_date == photo_dt:
                    flags.append("event_date_equals_survey_date")
            if ev_date == "2025-05-12" and note and "2024" in note:
                ev_date = "2024-05-12"
                flags.append("event_date_year_typo_fixed")

        # 8. Interviewee role & name
        i_role, i_name, i_extra = standardize_interviewee(
            r.get("interviewee_role"),
            r.get("interviewee_name"),
            r.get("interviewee_name_role") if "interviewee_name_role" in r.index else None,
            flags,
        )
        if i_extra:
            note = append_note(note, i_extra)

        # Apply attribute overrides from supervisor QC CSV if present
        if ov.get("override_depth_cm"):
            depth_cm = float(ov["override_depth_cm"])
            flags.append("qc_depth_overridden")
        if ov.get("override_duration_hrs"):
            dur_hrs = float(ov["override_duration_hrs"])
            flags.append("qc_duration_overridden")
        if ov.get("override_event_date"):
            ev_date = ov["override_event_date"]
            flags.append("qc_event_date_overridden")
        if ov.get("override_is_flooded"):
            is_flooded = ov["override_is_flooded"].lower() in {"true", "1", "yes"}
            if not is_flooded:
                depth_cm = 0.0
                dur_hrs = 0.0
            flags.append("qc_is_flooded_overridden")
        if ov.get("qc_notes"):
            note = append_note(note, f"[QC: {ov['qc_notes']}]")

        # 9. Photo resolution + EXIF GPS offset & orientation diagnostics
        raw_photo = ov.get("override_photo_file") or clean_str(r.get("photo_hwm"))
        if ov.get("override_photo_file"):
            flags.append("qc_photo_overridden")
        resolved_photo_file: Optional[Path] = None
        photo_filename: Optional[str] = None
        photo_status = "not_recorded"

        if raw_photo is not None:
            bname = Path(raw_photo.replace("\\", "/")).name
            bname_low = bname.lower()

            if (
                not ov.get("override_photo_file")
                and (src_folder, bname_low) in dup_photo_keep_key
                and dup_photo_keep_key[(src_folder, bname_low)] != (src_folder, src_row)
            ):
                relinked_file, best_d = None, 30.0
                for cand_p, clat, clon in folder_exif_gps_list.get(src_folder, []):
                    if cand_p.name.lower() == bname_low:
                        continue
                    d = approx_dist_m(r.geometry.y, r.geometry.x, clat, clon)
                    if d < best_d:
                        best_d = d
                        relinked_file = cand_p
                if relinked_file is not None:
                    resolved_photo_file = relinked_file
                    photo_filename = relinked_file.name
                    photo_status = "linked"
                    flags.append(f"dup_photo_relinked_by_gps({best_d:.1f}m)")
                else:
                    resolved_photo_file = None
                    photo_filename = None
                    photo_status = "cleared_duplicate_ref"
                    flags.append("dup_photo_ref_cleared")
            else:
                if bname_low in folder_photo_by_name.get(src_folder, {}):
                    resolved_photo_file = folder_photo_by_name[src_folder][bname_low]
                    photo_filename = resolved_photo_file.name
                    photo_status = "linked"
                elif Path(bname_low).stem in folder_photo_by_stem.get(src_folder, {}):
                    resolved_photo_file = folder_photo_by_stem[src_folder][Path(bname_low).stem]
                    photo_filename = resolved_photo_file.name
                    photo_status = "linked"
                    flags.append("photo_ext_mismatch_fixed")
                elif Path(raw_photo).exists():
                    resolved_photo_file = Path(raw_photo)
                    photo_filename = resolved_photo_file.name
                    photo_status = "linked"
                else:
                    resolved_photo_file = None
                    photo_filename = bname
                    photo_status = "missing_file"
                    flags.append("photo_file_missing")
                    missing_photos_report.append({
                        "point_uid": point_uid,
                        "source_key": sk,
                        "kab_kota": kab,
                        "source_folder": src_folder,
                        "source_row": src_row,
                        "expected_filename": bname,
                    })

        photo_exif_ori: Optional[int] = None
        photo_gps_lat: Optional[float] = None
        photo_gps_lon: Optional[float] = None
        photo_gps_offset: Optional[float] = None
        manual_rot_deg = int(float(ov["rotate_photo_deg"])) if ov.get("rotate_photo_deg") else 0

        if resolved_photo_file is not None:
            linked_source_paths.add(resolved_photo_file)
            linked_source_md5s.add(md5_file(resolved_photo_file))
            ex = exif_cache_by_path.get(resolved_photo_file) or read_photo_exif(resolved_photo_file)
            photo_exif_ori = ex.get("orientation")
            if photo_exif_ori in {2, 3, 4, 5, 6, 7, 8}:
                flags.append(f"photo_exif_orient_fixed(ori={photo_exif_ori})")
            if manual_rot_deg % 360 != 0:
                flags.append(f"photo_manual_rotated({manual_rot_deg}deg)")
            if ex.get("lat") is not None and ex.get("lon") is not None:
                photo_gps_lat, photo_gps_lon = ex["lat"], ex["lon"]
                photo_gps_offset = round(approx_dist_m(r.geometry.y, r.geometry.x, photo_gps_lat, photo_gps_lon), 1)

        # 10. Secondary linked photos (Solok photo_wa & photo_gpsmap)
        extra_photo_files: List[Path] = []
        extra_photo_names: List[str] = []
        seen_extra = {photo_filename.lower()} if photo_filename else set()
        for ecol in ("photo_wa", "photo_gpsmap"):
            if ecol in r.index and clean_str(r.get(ecol)):
                for part in str(r[ecol]).split(";"):
                    part = part.strip()
                    if not part:
                        continue
                    eb = Path(part.replace("\\", "/")).name
                    eb_low = eb.lower()
                    if eb_low in seen_extra:
                        continue
                    ep = folder_photo_by_name.get(src_folder, {}).get(eb_low)
                    if ep is None:
                        ep = folder_photo_by_stem.get(src_folder, {}).get(Path(eb_low).stem)
                    if ep is not None:
                        seen_extra.add(ep.name.lower())
                        extra_photo_files.append(ep)
                        extra_photo_names.append(ep.name)
                        linked_source_paths.add(ep)
                        linked_source_md5s.add(md5_file(ep))

        # 11. Spatial Positioning QC Status
        elev_m = None if np.isnan(dem_elevs[pos_i]) else float(dem_elevs[pos_i])
        slope_deg = None if np.isnan(dem_slopes[pos_i]) else float(dem_slopes[pos_i])
        in_major_lake = bool(major_lakes_union is not None and r.geometry.within(major_lakes_union))

        if sk in pos_override_applied:
            pos_qc = "corrected_by_qc"
        elif in_major_lake:
            pos_qc = "review_in_lake"
            flags.append("position_inside_major_lake")
        elif photo_gps_offset is not None and photo_gps_offset > max_gps_offset_m:
            pos_qc = "review_gps_offset"
            flags.append(f"photo_gps_offset_gt_{int(max_gps_offset_m)}m")
        elif is_flooded and slope_deg is not None and slope_deg > max_slope_deg:
            pos_qc = "review_steep_slope"
            flags.append(f"steep_slope_gt_{int(max_slope_deg)}deg")
        else:
            pos_qc = "ok"

        # 12. Validation Use Classification
        note_low = (note or "").lower()
        if ov.get("override_validation_use"):
            val_use = ov["override_validation_use"]
            flags.append("qc_validation_use_overridden")
        elif not is_flooded:
            val_use = "dry_true_negative"
        elif depth_cm is None:
            val_use = "extent_only_no_depth"
        elif (
            depth_cm > 800.0
            or (flow_src == "Bandang (Flash)" and depth_cm >= 500.0)
            or ("ngarai sianok" in note_low)
            or ("galodo" in note_low and depth_cm >= 500.0)
            or ("lahar dingin" in note_low and depth_cm >= 500.0)
        ):
            val_use = "extent_only_galodo_extreme"
            flags.append("extreme_galodo_depth_flagged")
        else:
            val_use = "depth_and_extent"

        for f in flags:
            qa_flag_counter[f.split("(")[0]] += 1

        cleaned_rows.append({
            "geometry": r.geometry,
            "surveyor_id": surveyor,
            "event_date": ev_date,
            "hwm_type": hwm,
            "water_depth_cm": depth_cm,
            "flood_duration": dur_hrs,
            "flow_source": flow_src,
            "land_cover_ground": lc,
            "photo_hwm": None,
            "interviewee_role": i_role,
            "interviewee_name": i_name,
            "notes": note,
            "point_uid": point_uid,
            "source_key": sk,
            "kab_kota": kab,
            "kecamatan": clean_str(r.get("_kecamatan")),
            "desa_kel": clean_str(r.get("_desa_kel")),
            "is_flooded": bool(is_flooded),
            "validation_use": val_use,
            "photo_status": photo_status,
            "photo_exif_orient_orig": photo_exif_ori,
            "photo_gps_offset_m": photo_gps_offset,
            "dem_elev_m": elev_m,
            "dem_slope_deg": slope_deg,
            "position_qc_status": pos_qc,
            "extra_photos": None,
            "source_folder": src_folder,
            "qa_flags": "|".join(flags) if flags else None,
            # Internal staging helpers (dropped on export)
            "_photo_filename": photo_filename,
            "_resolved_photo_file": resolved_photo_file,
            "_manual_rot_deg": manual_rot_deg,
            "_photo_gps_lat": photo_gps_lat,
            "_photo_gps_lon": photo_gps_lon,
            "_extra_photo_files": extra_photo_files,
            "_extra_photo_names": extra_photo_names,
        })

    staged_gdf = gpd.GeoDataFrame(cleaned_rows, crs="EPSG:4326")
    return {
        "staged_gdf": staged_gdf,
        "raw_dir": raw_dir,
        "n_raw": n_raw,
        "folder_photos": folder_photos,
        "linked_source_paths": linked_source_paths,
        "linked_source_md5s": linked_source_md5s,
        "exif_cache_by_path": exif_cache_by_path,
        "kab_diss": kab_diss,
        "kab_col": kab_col,
        "dropped_log": dropped_log,
        "missing_photos_report": missing_photos_report,
        "qa_flag_counter": qa_flag_counter,
        "overrides_applied_count": len(overrides),
    }


# -----------------------------------------------------------------------------
# Stage 3: Interactive Folium QC Review Map Generator
# -----------------------------------------------------------------------------

def generate_qc_review_map(
    staged_gdf: gpd.GeoDataFrame,
    out_html: Optional[Path] = None,
    max_gps_offset_m: float = 150.0,
):
    """Creates a multi-layer interactive Folium map for Supervision QC spatial review."""
    import folium

    center_lat = float(staged_gdf.geometry.y.mean())
    center_lon = float(staged_gdf.geometry.x.mean())
    m = folium.Map(location=[center_lat, center_lon], zoom_start=8, tiles=None)

    folium.TileLayer("OpenStreetMap", name="OpenStreetMap").add_to(m)
    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        attr="Google Satellite Hybrid",
        name="Google Satellite Hybrid",
        show=True,
    ).add_to(m)

    tier_styles = {
        "depth_and_extent": ("Depth & Extent (Calibration)", "#1d4ed8"),
        "dry_true_negative": ("Dry / True Negative (0 cm)", "#16a34a"),
        "extent_only_no_depth": ("Extent Only (No Depth)", "#d97706"),
        "extent_only_galodo_extreme": ("Extreme Galodo / Flash (>=5m)", "#dc2626"),
    }

    groups = {}
    for tier, (label, _) in tier_styles.items():
        fg = folium.FeatureGroup(name=f"{label} ({int((staged_gdf['validation_use'] == tier).sum())})", show=True)
        fg.add_to(m)
        groups[tier] = fg

    fg_offset = folium.FeatureGroup(
        name=f"QC Review: GPS Offset > {int(max_gps_offset_m)}m ({int((staged_gdf['position_qc_status'] == 'review_gps_offset').sum())})",
        show=True,
    )
    fg_offset.add_to(m)

    fg_slope = folium.FeatureGroup(
        name=f"QC Review: Steep Slope / Lake ({int(staged_gdf['position_qc_status'].isin(['review_steep_slope', 'review_in_lake']).sum())})",
        show=True,
    )
    fg_slope.add_to(m)

    for _, r in staged_gdf.iterrows():
        lat, lon = float(r.geometry.y), float(r.geometry.x)
        tier = r["validation_use"]
        _, color = tier_styles.get(tier, ("Other", "#6b7280"))

        depth_txt = f"{r['water_depth_cm']:.0f} cm" if pd.notna(r["water_depth_cm"]) else "NULL"
        dur_txt = f"{r['flood_duration']:.1f} hrs" if pd.notna(r["flood_duration"]) else "NULL"
        off_txt = f"{r['photo_gps_offset_m']:.1f} m" if pd.notna(r["photo_gps_offset_m"]) else "No EXIF GPS"
        slp_txt = f"{r['dem_slope_deg']:.1f}° (elev {r['dem_elev_m']:.0f} m)" if pd.notna(r["dem_slope_deg"]) else "N/A"
        popup_html = (
            f"<div style='font-family:sans-serif;font-size:12px;width:280px'>"
            f"<b>{r['point_uid']}</b> | <code>{r['source_key']}</code><br>"
            f"<b>Admin:</b> {r['kab_kota']} / {r['kecamatan']} / {r['desa_kel']}<br>"
            f"<b>Tier:</b> <span style='color:{color}'><b>{tier}</b></span><br>"
            f"<b>Depth / Dur:</b> {depth_txt} / {dur_txt}<br>"
            f"<b>Source:</b> {r['flow_source']}<br>"
            f"<b>Surveyor / Date:</b> {r['surveyor_id']} | {r['event_date']}<br>"
            f"<b>Pos QC:</b> {r['position_qc_status']} | Offset: {off_txt} | Slope: {slp_txt}<br>"
            f"<b>Photo:</b> {r['photo_status']} (EXIF ori={r['photo_exif_orient_orig']})<br>"
            f"<b>QA Flags:</b> {r['qa_flags'] or 'None'}<br>"
            f"<b>Notes:</b> {(str(r['notes'])[:160] if pd.notna(r['notes']) else '-')}"
            f"</div>"
        )

        folium.CircleMarker(
            location=[lat, lon],
            radius=6,
            color="#ffffff",
            weight=1.2,
            fill=True,
            fill_color=color,
            fill_opacity=0.9,
            tooltip=f"{r['point_uid']} ({depth_txt}) - {r['kab_kota']}",
            popup=folium.Popup(popup_html, max_width=300),
        ).add_to(groups.get(tier, m))

        if r["position_qc_status"] == "review_gps_offset" and pd.notna(r.get("_photo_gps_lat")):
            plat, plon = float(r["_photo_gps_lat"]), float(r["_photo_gps_lon"])
            folium.PolyLine(
                locations=[[lat, lon], [plat, plon]],
                color="#f97316",
                weight=2.2,
                dash_array="6,6",
                tooltip=f"{r['point_uid']} offset: {r['photo_gps_offset_m']:.0f} m (QField -> Photo EXIF)",
            ).add_to(fg_offset)
            folium.CircleMarker(
                location=[plat, plon],
                radius=4,
                color="#f97316",
                fill=True,
                fill_color="#fed7aa",
                fill_opacity=0.9,
                tooltip=f"Photo EXIF GPS for {r['point_uid']} ({r['source_key']})",
            ).add_to(fg_offset)

        if r["position_qc_status"] in {"review_steep_slope", "review_in_lake"}:
            folium.CircleMarker(
                location=[lat, lon],
                radius=10,
                color="#9333ea",
                weight=2.5,
                fill=False,
                tooltip=f"{r['point_uid']}: {r['position_qc_status']} ({slp_txt})",
            ).add_to(fg_slope)

    folium.LayerControl(collapsed=False).add_to(m)
    if out_html is not None:
        out_html.parent.mkdir(parents=True, exist_ok=True)
        m.save(str(out_html))
    return m


# -----------------------------------------------------------------------------
# Stage 4: Export QC-Passed Folders, Orientation-Corrected Photos & Master Gold
# -----------------------------------------------------------------------------

def export_qcpassed_outputs(
    staged: Dict[str, Any],
    out_dir: Path,
    master_gpkg: Path,
    master_parquet: Path,
    fix_photo_orientation: bool = True,
    export_review_map: bool = True,
    qc_reviewer: str = "Supervision Team",
) -> Dict[str, Any]:
    """
    Exports final QC-passed per-Kabupaten folders (`<Kab>_Data.gpkg` & orientation-corrected
    `<Kab>_photos/`), provincial master GeoPackage & GeoParquet, interactive QC review map,
    and JSON/CSV audit manifests.
    """
    clean_gdf: gpd.GeoDataFrame = staged["staged_gdf"].copy()
    raw_dir: Path = staged["raw_dir"]
    folder_photos: Dict[str, List[Path]] = staged["folder_photos"]
    linked_source_paths: set[Path] = staged["linked_source_paths"]
    linked_source_md5s: set[str] = staged["linked_source_md5s"]
    exif_cache_by_path: Dict[Path, Dict[str, Any]] = staged["exif_cache_by_path"]
    kab_diss: gpd.GeoDataFrame = staged["kab_diss"]
    kab_col: str = staged["kab_col"]

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rel_root_prefix = out_dir.name  # e.g. "qfield_survey_qcpassed"
    copied_primary_count = 0
    copied_secondary_count = 0
    rotated_photos_count = 0
    per_kab_stats = []

    out_cols = V2_CORE_COLS + ENRICHED_COLS + ["geometry"]

    for kab, grp in clean_gdf.groupby("kab_kota", sort=True):
        slug = kab_slug(str(kab))
        kab_dir = out_dir / slug
        photos_dir = kab_dir / f"{slug}_photos"
        photos_dir.mkdir(parents=True, exist_ok=True)

        kab_photo_col = []
        kab_extra_col = []
        kab_copied_p = 0
        kab_copied_s = 0
        kab_rotated = 0

        for idx, r in grp.iterrows():
            pfile: Optional[Path] = r["_resolved_photo_file"]
            pname: Optional[str] = r["_photo_filename"]
            rot_deg = int(r.get("_manual_rot_deg") or 0)

            if pfile is not None and pname is not None:
                dst = photos_dir / pname
                if not dst.exists():
                    was_rot, _ = copy_and_fix_photo_orientation(
                        pfile, dst, fix_exif_orientation=fix_photo_orientation, extra_rotate_cw_deg=rot_deg
                    )
                    copied_primary_count += 1
                    kab_copied_p += 1
                    if was_rot:
                        rotated_photos_count += 1
                        kab_rotated += 1
                rel_local = f"{slug}_photos/{pname}"
                rel_master = f"data/{rel_root_prefix}/{slug}/{slug}_photos/{pname}"
            elif pname is not None and r["photo_status"] == "missing_file":
                rel_local = f"{slug}_photos/{pname}"
                rel_master = f"data/{rel_root_prefix}/{slug}/{slug}_photos/{pname}"
            else:
                rel_local = None
                rel_master = None

            kab_photo_col.append(rel_local)
            clean_gdf.at[idx, "photo_hwm"] = rel_master

            efiles: List[Path] = r["_extra_photo_files"]
            enames: List[str] = r["_extra_photo_names"]
            if efiles:
                local_extras, master_extras = [], []
                for ef, en in zip(efiles, enames):
                    dst_e = photos_dir / en
                    if not dst_e.exists():
                        was_rot_e, _ = copy_and_fix_photo_orientation(
                            ef, dst_e, fix_exif_orientation=fix_photo_orientation
                        )
                        copied_secondary_count += 1
                        kab_copied_s += 1
                        if was_rot_e:
                            rotated_photos_count += 1
                            kab_rotated += 1
                    local_extras.append(f"{slug}_photos/{en}")
                    master_extras.append(f"data/{rel_root_prefix}/{slug}/{slug}_photos/{en}")
                kab_extra_col.append(";".join(local_extras))
                clean_gdf.at[idx, "extra_photos"] = ";".join(master_extras)
            else:
                kab_extra_col.append(None)
                clean_gdf.at[idx, "extra_photos"] = None

        kab_export = grp.copy()
        kab_export["photo_hwm"] = kab_photo_col
        kab_export["extra_photos"] = kab_extra_col
        kab_export = gpd.GeoDataFrame(kab_export[out_cols], crs="EPSG:4326")

        gpkg_out = kab_dir / f"{slug}_Data.gpkg"
        kab_export.to_file(gpkg_out, layer="flood_hwm_survey", driver="GPKG")

        per_kab_stats.append({
            "kab_kota": kab,
            "folder_slug": slug,
            "gpkg_file": gpkg_out.name,
            "photos_folder": photos_dir.name,
            "total_points": int(len(kab_export)),
            "flooded_points": int(kab_export["is_flooded"].sum()),
            "dry_points": int((~kab_export["is_flooded"]).sum()),
            "depth_and_extent": int((kab_export["validation_use"] == "depth_and_extent").sum()),
            "extent_only_galodo_extreme": int((kab_export["validation_use"] == "extent_only_galodo_extreme").sum()),
            "extent_only_no_depth": int((kab_export["validation_use"] == "extent_only_no_depth").sum()),
            "pos_qc_review": int((kab_export["position_qc_status"] != "ok").sum()),
            "photos_linked": int((kab_export["photo_status"] == "linked").sum()),
            "photos_missing_file": int((kab_export["photo_status"] == "missing_file").sum()),
            "photos_not_recorded": int(kab_export["photo_status"].isin(["not_recorded", "cleared_duplicate_ref"]).sum()),
            "photos_orientation_fixed": kab_rotated,
            "primary_files_copied": kab_copied_p,
            "secondary_files_copied": kab_copied_s,
            "unlinked_extra_archived": 0,
        })

    # Archive unique unlinked extra site photos into `<Kab>_photos/_unlinked_extra/` (orientation-fixed too!)
    seen_extra_md5: set[str] = set(linked_source_md5s)
    unlinked_archived = []
    skipped_dup_waste = 0
    stats_by_kab = {s["kab_kota"]: s for s in per_kab_stats}

    for fld, plist in sorted(folder_photos.items()):
        fallback_kab = fld.replace("QField ", "").replace("Limapuluh Kota", "Lima Puluh Kota")
        for p in plist:
            if p in linked_source_paths:
                continue
            h = md5_file(p)
            if h in seen_extra_md5:
                skipped_dup_waste += 1
                continue
            seen_extra_md5.add(h)

            ex = exif_cache_by_path.get(p) or read_photo_exif(p)
            target_kab = fallback_kab
            if ex["lat"] is not None and ex["lon"] is not None:
                pt_gdf = gpd.GeoDataFrame(geometry=gpd.points_from_xy([ex["lon"]], [ex["lat"]]), crs="EPSG:4326")
                sj = gpd.sjoin(pt_gdf, kab_diss, how="left", predicate="within")
                if len(sj) and pd.notna(sj.iloc[0][kab_col]):
                    target_kab = str(sj.iloc[0][kab_col])

            slug = kab_slug(target_kab)
            extra_dir = out_dir / slug / f"{slug}_photos" / "_unlinked_extra"
            extra_dir.mkdir(parents=True, exist_ok=True)
            dst = extra_dir / p.name
            if dst.exists():
                src_tag = kab_slug(fld.replace("QField ", ""))
                dst = extra_dir / f"{src_tag}_{p.name}"
            was_rot_u, _ = copy_and_fix_photo_orientation(p, dst, fix_exif_orientation=fix_photo_orientation)
            if was_rot_u:
                rotated_photos_count += 1
            unlinked_archived.append({
                "source": f"{fld}/{p.relative_to(raw_dir / fld)}".replace("\\", "/"),
                "destination": str(dst.relative_to(out_dir)).replace("\\", "/"),
                "kab_kota": target_kab,
                "orientation_fixed": was_rot_u,
            })
            if target_kab in stats_by_kab:
                stats_by_kab[target_kab]["unlinked_extra_archived"] += 1

    # Export Provincial Master GeoPackage & GeoParquet
    master_export = gpd.GeoDataFrame(clean_gdf[out_cols].copy(), crs="EPSG:4326")
    master_gpkg.parent.mkdir(parents=True, exist_ok=True)
    if master_gpkg.exists():
        master_gpkg.unlink()
    master_export.to_file(master_gpkg, layer="flood_hwm_survey", driver="GPKG")

    master_parquet.parent.mkdir(parents=True, exist_ok=True)
    try:
        master_export.to_parquet(master_parquet, index=False)
    except ImportError as exc:
        print(f"      [WARN] Skipping GeoParquet export ({exc}). Install pyarrow to enable.")

    # Export interactive QC review map HTML
    review_map_path = out_dir / "qc_review_map.html"
    if export_review_map:
        try:
            generate_qc_review_map(clean_gdf, out_html=review_map_path)
        except Exception as exc:
            print(f"      [WARN] Could not export Folium QC map ({exc}).")

    summary_df = pd.DataFrame(per_kab_stats).sort_values("kab_kota")
    summary_df.to_csv(out_dir / "qc_summary.csv", index=False, encoding="utf-8-sig")

    manifest = {
        "qc_timestamp_utc": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "qc_reviewer": qc_reviewer,
        "raw_input_dir": str(raw_dir),
        "qcpassed_output_dir": str(out_dir),
        "master_gpkg": str(master_gpkg),
        "master_parquet": str(master_parquet),
        "photo_orientation_autofix_enabled": fix_photo_orientation,
        "counts": {
            "raw_points": staged["n_raw"],
            "dropped_exact_duplicates": len(staged["dropped_log"]["exact_duplicates"]),
            "dropped_empty_ghosts": len(staged["dropped_log"]["empty_ghosts"]),
            "excluded_by_qc": len(staged["dropped_log"]["excluded_by_qc"]),
            "final_unique_points": int(len(master_export)),
            "flooded_points": int(master_export["is_flooded"].sum()),
            "dry_true_negative_points": int((~master_export["is_flooded"]).sum()),
            "validation_use_breakdown": master_export["validation_use"].value_counts().to_dict(),
            "position_qc_breakdown": master_export["position_qc_status"].value_counts().to_dict(),
            "photo_status_breakdown": master_export["photo_status"].value_counts().to_dict(),
            "primary_photos_copied": copied_primary_count,
            "secondary_photos_copied": copied_secondary_count,
            "photos_orientation_fixed_total": rotated_photos_count,
            "unlinked_extra_photos_archived": len(unlinked_archived),
            "duplicate_waste_photos_skipped": skipped_dup_waste,
            "supervisor_overrides_loaded": staged["overrides_applied_count"],
        },
        "qa_flags_summary": dict(staged["qa_flag_counter"].most_common()),
        "dropped_records": staged["dropped_log"],
        "missing_photos_to_recover": staged["missing_photos_report"],
        "unlinked_extra_archived": unlinked_archived,
        "per_kabupaten": per_kab_stats,
    }
    with open(out_dir / "qc_manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)

    return manifest


def clean_qfield_pipeline(
    raw_dir: Path,
    clean_dir: Path,
    master_gpkg: Path,
    master_parquet: Path,
    boundary_kabkot: Path,
    boundary_kec: Path,
    boundary_desa: Path,
    dem_path: Optional[Path] = None,
    lakes_path: Optional[Path] = None,
    overrides_csv: Optional[Path] = None,
    fix_photo_orientation: bool = True,
) -> Dict[str, Any]:
    """One-shot CLI wrapper executing staging + QC-passed export."""
    print(f"[1/2] Staging, cleaning, and diagnosing raw surveys from {raw_dir} ...")
    staged = stage_clean_and_diagnose(
        raw_dir=raw_dir,
        boundary_kabkot=boundary_kabkot,
        boundary_kec=boundary_kec,
        boundary_desa=boundary_desa,
        dem_path=dem_path,
        lakes_path=lakes_path,
        overrides_csv=overrides_csv,
    )
    print(f"      Staged {len(staged['staged_gdf'])} unique points (from {staged['n_raw']} raw).")

    print(f"[2/2] Exporting QC-passed folders & orientation-corrected photos to {clean_dir} ...")
    manifest = export_qcpassed_outputs(
        staged=staged,
        out_dir=clean_dir,
        master_gpkg=master_gpkg,
        master_parquet=master_parquet,
        fix_photo_orientation=fix_photo_orientation,
    )

    c = manifest["counts"]
    print("\n=== QFIELD QC-PASSED EXPORT COMPLETE ===")
    print(f"  Final unique points        : {c['final_unique_points']} (from {c['raw_points']} raw)")
    print(f"  Validation tiers           : {c['validation_use_breakdown']}")
    print(f"  Position QC status         : {c['position_qc_breakdown']}")
    print(f"  Photo status               : {c['photo_status_breakdown']}")
    print(f"  Photos orientation fixed   : {c['photos_orientation_fixed_total']} upright-transposed")
    print(f"  Extra photos archived      : {c['unlinked_extra_photos_archived']} (skipped {c['duplicate_waste_photos_skipped']} dup waste)")
    print(f"  Missing files to recover   : {len(manifest['missing_photos_to_recover'])}")
    print(f"  QC-Passed Dir              : {clean_dir}")
    print(f"  Master GPKG                : {master_gpkg}")
    print(f"  Master GeoParquet          : {master_parquet}")
    return manifest


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="QC, standardize, and export QField West Sumatra flood survey data.")
    parser.add_argument("--raw-dir", default=str(root / "data_raw" / "qfield_survey"))
    parser.add_argument("--out-dir", default=str(root / "data" / "qfield_survey_qcpassed"))
    parser.add_argument("--master-gpkg", default=str(root / "data" / "survey_flood_ground_truth.gpkg"))
    parser.add_argument("--master-parquet", default=str(root / "data" / "survey_flood_ground_truth.parquet"))
    parser.add_argument("--kabkot", default=str(root / "data" / "boundary_kabkot.gpkg"))
    parser.add_argument("--kecamatan", default=str(root / "data" / "boundary_kecamatan.gpkg"))
    parser.add_argument("--desakel", default=str(root / "data" / "boundary_desakel.gpkg"))
    parser.add_argument("--dem", default=str(root / "data_raw" / "fabdem" / "FABDEM30m_Sumbar.tif"))
    parser.add_argument("--lakes", default=str(root / "data" / "lake.gpkg"))
    parser.add_argument("--overrides", default=str(root / "data" / "qfield_qc_overrides.csv"))
    parser.add_argument("--no-fix-orientation", action="store_true", help="Skip EXIF photo orientation transpose")
    args = parser.parse_args()

    clean_qfield_pipeline(
        raw_dir=Path(args.raw_dir),
        clean_dir=Path(args.out_dir),
        master_gpkg=Path(args.master_gpkg),
        master_parquet=Path(args.master_parquet),
        boundary_kabkot=Path(args.kabkot),
        boundary_kec=Path(args.kecamatan),
        boundary_desa=Path(args.desakel),
        dem_path=Path(args.dem) if Path(args.dem).exists() else None,
        lakes_path=Path(args.lakes) if Path(args.lakes).exists() else None,
        overrides_csv=Path(args.overrides) if Path(args.overrides).exists() else None,
        fix_photo_orientation=not args.no_fix_orientation,
    )


if __name__ == "__main__":
    main()
