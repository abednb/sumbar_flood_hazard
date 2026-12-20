"""
tuning_config.py
================
Declarative, 100% Numeric Fine-Tuning & Indonesian Basin Archetype Resolver
for HydroMT-SFINCS across all 38 Indonesian provinces (Aceh EPSG:32646 to Papua EPSG:32754).

All user-facing fine-tuning knobs are direct PHYSICAL NUMBERS WITH UNITS (zero confusing
True/False switches!):
  - `grid_res_m`          : 40 or 80 [m]       (2D computational grid size; subgrid stays 10 m)
  - `river_depth_trunk_m` : 0.80 - 3.00 [m]    (main trunk river depth; tributaries scale smoothly)
  - `river_width_trunk_m` : 22.0 - 45.0 [m]    (fallback trunk width; expanded via rivers_ar.gpkg)
  - `river_manning_n`     : 0.028 - 0.045      (river channel roughness)
  - `gorge_breach_max_m`  : 0.0 - 10.0 [m]     (max FABDEM canyon/bridge dam breaching; 0 = off)
  - `coastal_mhhw_m`      : 0.00 - 2.50 [m]    (local Pushidrosal MHHW tide; 0.0 = inland basin)
  - `rainfall_arf`        : 0.75 - 1.00        (areal rainfall multiplier; 1.00 = no reduction)
  - `cn_amc_level`        : 1.0 - 3.0          (soil wetness: 2.0 normal, 2.5 wet, 3.0 saturated; None = auto)
  - `ks_recovery_mmhr`    : 0.0 - 2.0 [mm/hr]  (soil infiltration recovery rate)
  - `max_wse_jump_m`      : 0.50 - 1.50 [m]    (10 m downscaling cliff-guard ceiling)

Standardized engineering constant (locked, not a fine-tuning knob):
  - `recession_hours`     : 72 [hours]         (standardized 3-day post-storm drainage across all basins)

Backward-compatible aliases (`resolution_preset`, `river_profile`, `max_gorge_breach_m`,
`amc_condition`, `apply_arf`) remain seamlessly mapped for legacy scripts & tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARCHETYPES_YML = PROJECT_ROOT / "configs" / "indonesia_basin_archetypes.yml"

FALLBACK_RIVER_PROFILES: Dict[str, Dict[str, Any]] = {
    "silted_alluvial": {
        "description": "Small-to-medium aggraded/silted Indonesian alluvial rivers (v2.2 baseline)",
        "rivwth_small_m": 8.0,
        "rivwth_named_m": 15.0,
        "rivwth_trunk_m": 22.0,
        "rivwth_poly_max_m": 250.0,
        "rivdph_small_m": 0.35,
        "rivdph_named_m": 0.55,
        "rivdph_trunk_m": 0.80,
        "manning_n": 0.045,
        "max_gorge_breach_m": 0.0,
    },
    "incised_trunk": {
        "description": "Large intermontane basins (>1,500 km2) & incised mountain gorges",
        "rivwth_small_m": 10.0,
        "rivwth_named_m": 20.0,
        "rivwth_trunk_m": 35.0,
        "rivwth_poly_max_m": 300.0,
        "rivdph_small_m": 0.50,
        "rivdph_named_m": 1.20,
        "rivdph_trunk_m": 2.20,
        "manning_n": 0.035,
        "max_gorge_breach_m": 8.0,
    },
    "mega_alluvial": {
        "description": "Wide lowland trunk rivers in Kalimantan, East Sumatra & Papua",
        "rivwth_small_m": 12.0,
        "rivwth_named_m": 25.0,
        "rivwth_trunk_m": 45.0,
        "rivwth_poly_max_m": 400.0,
        "rivdph_small_m": 0.60,
        "rivdph_named_m": 1.50,
        "rivdph_trunk_m": 3.00,
        "manning_n": 0.032,
        "max_gorge_breach_m": 4.0,
    },
    "urban_channelized": {
        "description": "Engineered, dredged, or concrete-lined urban river corridors",
        "rivwth_small_m": 8.0,
        "rivwth_named_m": 15.0,
        "rivwth_trunk_m": 25.0,
        "rivwth_poly_max_m": 250.0,
        "rivdph_small_m": 0.60,
        "rivdph_named_m": 1.20,
        "rivdph_trunk_m": 2.00,
        "manning_n": 0.030,
        "max_gorge_breach_m": 5.0,
    },
}

STANDARD_RECESSION_HOURS: int = 72

DEFAULT_TUNING_PARAMS: Dict[str, Any] = {
    "archetype": "default",
    "grid_res_m": 80,
    "river_depth_trunk_m": 0.80,
    "river_width_trunk_m": 22.0,
    "river_manning_n": 0.045,
    "gorge_breach_max_m": 0.0,
    "recession_hours": STANDARD_RECESSION_HOURS,  # Locked national standard (72 h)
    "infiltration_mode": "cnb",
    "cn_amc_level": None,         # None = auto (2.0 for RP2-10, 3.0 for RP25-100); or 1.0-3.0
    "ks_recovery_mmhr": 0.0,
    "coastal_mhhw_m": 0.80,
    "rainfall_arf": 1.00,         # 1.00 = no reduction; 0.75-0.95 = areal reduction multiplier
    "max_wse_jump_m": 1.00,
    "rationale": "National v2.3 numeric baseline defaults (standardized 72h recession)",
}

GRID_RES_CONFIG_MAP: Dict[int, Tuple[str, str, float]] = {
    80: ("fast_80m_10m", "configs/sfincs_standalone_build_80m_fast.yml", 80.0),
    40: ("highres_40m_10m", "configs/sfincs_standalone_build.yml", 40.0),
}

PRESET_TO_GRID_RES: Dict[str, int] = {
    "fast_80m_10m": 80,
    "highres_40m_10m": 40,
}


def _canon_das_key(val: Any) -> str:
    """Canonicalizes cluster keys so 'DAS_107' == 'DAS107' == '107' == 'das_107'."""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    low = s.lower()
    for pref in ("das_", "das"):
        if low.startswith(pref):
            low = low[len(pref):].lstrip("_- ")
            break
    return "".join(ch for ch in low if ch.isalnum())


def load_archetypes_file(
    archetypes_yml: Optional[Union[str, Path]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Loads `(basin_archetypes, river_profiles)` from YAML with safe fallback."""
    path = Path(archetypes_yml) if archetypes_yml else DEFAULT_ARCHETYPES_YML
    if not path.is_absolute():
        cand = PROJECT_ROOT / path
        if cand.exists():
            path = cand

    if not path.exists():
        return {}, dict(FALLBACK_RIVER_PROFILES)

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    archetypes = data.get("basin_archetypes") or {}
    river_profiles = dict(FALLBACK_RIVER_PROFILES)
    river_profiles.update(data.get("river_profiles") or {})
    return archetypes, river_profiles


def get_river_profile_spec(
    river_profile: str = "silted_alluvial",
    archetypes_yml: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Returns hydraulic geometry parameters for a named river profile."""
    _, profiles = load_archetypes_file(archetypes_yml)
    key = str(river_profile or "silted_alluvial").strip().lower()
    if key not in profiles:
        raise ValueError(
            f"Unknown river_profile '{river_profile}'. Available: {sorted(profiles.keys())}"
        )
    return dict(profiles[key])


def load_das_overrides(
    overrides_yml: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Loads a province/project per-DAS override YAML file if provided and existing."""
    if not overrides_yml:
        return {"region_name": None, "default_archetype": None, "das_overrides": {}}
    path = Path(overrides_yml)
    if not path.is_absolute():
        cand = PROJECT_ROOT / path
        if cand.exists():
            path = cand
    if not path.exists():
        print(f"[INFO] DAS overrides YAML not found at '{overrides_yml}'; using baseline/archetype settings.")
        return {"region_name": None, "default_archetype": None, "das_overrides": {}}

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        "region_name": raw.get("region_name"),
        "default_archetype": raw.get("default_archetype"),
        "das_overrides": raw.get("das_overrides") or {},
        "source_file": str(path),
    }


def _normalize_entry_to_numeric(entry: Dict[str, Any], river_profiles: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Translates any legacy string/boolean keys seamlessly into canonical numeric physical knobs."""
    out: Dict[str, Any] = {}
    for k, v in entry.items():
        if k == "description":
            continue
        if k == "resolution_preset" and v in PRESET_TO_GRID_RES:
            out["grid_res_m"] = PRESET_TO_GRID_RES[v]
        elif k == "river_profile" and v is not None:
            spec = river_profiles.get(str(v).strip().lower())
            if spec is None:
                raise ValueError(f"Unknown river_profile '{v}'. Available: {sorted(river_profiles.keys())}")
            out.setdefault("river_depth_trunk_m", float(spec["rivdph_trunk_m"]))
            out.setdefault("river_width_trunk_m", float(spec["rivwth_trunk_m"]))
            out.setdefault("river_manning_n", float(spec["manning_n"]))
            out.setdefault("gorge_breach_max_m", float(spec.get("max_gorge_breach_m", 0.0)))
            out["river_profile"] = str(v).strip().lower()
        elif k == "max_gorge_breach_m":
            if v is not None:
                out["gorge_breach_max_m"] = float(v)
        elif k == "amc_condition":
            if v is None:
                out["cn_amc_level"] = None
            elif str(v).strip().lower() in {"amc2", "amc-ii", "2"}:
                out["cn_amc_level"] = 2.0
            elif str(v).strip().lower() in {"amc3", "amc-iii", "3"}:
                out["cn_amc_level"] = 3.0
            elif str(v).strip().lower() in {"amc1", "amc-i", "1"}:
                out["cn_amc_level"] = 1.0
        elif k == "apply_arf":
            out["apply_arf"] = bool(v)
            if bool(v) and "rainfall_arf" not in entry:
                out["rainfall_arf"] = None
        else:
            out[k] = v
    return out


def resolve_das_tuning(
    das_id: str,
    base_defaults: Optional[Dict[str, Any]] = None,
    basin_archetype: Optional[str] = None,
    overrides_yml: Optional[Union[str, Path]] = None,
    archetypes_yml: Optional[Union[str, Path]] = None,
    explicit_overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Resolves the final 100% numeric fine-tuning parameter dictionary for `das_id`.

    Precedence (lowest -> highest):
      1. `DEFAULT_TUNING_PARAMS` merged with `base_defaults` (Notebook Cell 02 settings)
      2. `default_archetype` from `overrides_yml` (if any)
      3. `basin_archetype` explicitly selected by user (if any)
      4. Per-DAS entry in `overrides_yml` (first its `archetype`, then its explicit numeric keys)
      5. `explicit_overrides` passed directly by caller (non-None keys)
    """
    archetypes, river_profiles = load_archetypes_file(archetypes_yml)
    ov_bundle = load_das_overrides(overrides_yml)
    das_map = ov_bundle.get("das_overrides") or {}

    resolved = dict(DEFAULT_TUNING_PARAMS)
    if base_defaults:
        resolved.update(_normalize_entry_to_numeric(base_defaults, river_profiles))

    applied_sources = ["base_defaults"]

    def _apply_archetype(arch_name: Optional[str], tag: str) -> None:
        if not arch_name:
            return
        key = str(arch_name).strip()
        if key not in archetypes:
            raise ValueError(
                f"Unknown basin archetype '{arch_name}'. Available: {sorted(archetypes.keys())}"
            )
        resolved.update(_normalize_entry_to_numeric(archetypes[key], river_profiles))
        resolved["archetype"] = key
        applied_sources.append(f"{tag}:{key}")

    # 2. Province default archetype
    _apply_archetype(ov_bundle.get("default_archetype"), "yaml_default_archetype")

    # 3. User-selected global archetype
    _apply_archetype(basin_archetype, "selected_archetype")

    # 4. Per-DAS override lookup (exact match first, then canonicalized ID match)
    das_entry = None
    matched_key = None
    if str(das_id) in das_map:
        das_entry = das_map[str(das_id)]
        matched_key = str(das_id)
    else:
        target_canon = _canon_das_key(das_id)
        for k, v in das_map.items():
            if _canon_das_key(k) == target_canon:
                das_entry = v
                matched_key = str(k)
                break

    if isinstance(das_entry, dict):
        if das_entry.get("archetype"):
            _apply_archetype(das_entry["archetype"], f"das_override_archetype({matched_key})")
        norm_entry = _normalize_entry_to_numeric(
            {k: v for k, v in das_entry.items() if k != "archetype"},
            river_profiles,
        )
        resolved.update(norm_entry)
        applied_sources.append(f"das_override:{matched_key}")

    # 5. Direct programmatic overrides
    if explicit_overrides:
        norm_exp = _normalize_entry_to_numeric(
            {k: v for k, v in explicit_overrides.items() if v is not None},
            river_profiles,
        )
        resolved.update(norm_exp)
        applied_sources.append("explicit_kwargs")

    # Validate & derive grid config from numeric `grid_res_m` (40 or 80 m)
    grid_res = int(round(float(resolved.get("grid_res_m", 80))))
    if grid_res not in GRID_RES_CONFIG_MAP:
        raise ValueError(
            f"Unsupported grid_res_m={grid_res}. Supported 10m-subgrid computational grid sizes: {sorted(GRID_RES_CONFIG_MAP.keys())} m."
        )
    preset_name, cfg_file, ext_dist = GRID_RES_CONFIG_MAP[grid_res]
    resolved["grid_res_m"] = grid_res
    resolved["resolution_preset"] = preset_name
    resolved["config_file"] = cfg_file
    resolved["max_ext_dist_m"] = ext_dist

    # Clamp & mirror numeric physical levers + backward-compatible alias fields
    resolved["river_depth_trunk_m"] = max(0.20, min(10.0, float(resolved.get("river_depth_trunk_m", 0.80))))
    resolved["river_width_trunk_m"] = max(8.0, min(250.0, float(resolved.get("river_width_trunk_m", 22.0))))
    resolved["river_manning_n"] = max(0.015, min(0.15, float(resolved.get("river_manning_n", 0.045))))
    resolved["gorge_breach_max_m"] = max(0.0, min(20.0, float(resolved.get("gorge_breach_max_m", 0.0))))
    resolved["max_gorge_breach_m"] = resolved["gorge_breach_max_m"]  # Backward-compatible alias
    resolved["coastal_mhhw_m"] = max(0.0, float(resolved.get("coastal_mhhw_m") or 0.0))
    if resolved.get("rainfall_arf") is not None:
        resolved["rainfall_arf"] = max(0.50, min(1.50, float(resolved["rainfall_arf"])))
    resolved["ks_recovery_mmhr"] = max(0.0, float(resolved.get("ks_recovery_mmhr") or 0.0))
    resolved["max_wse_jump_m"] = max(0.10, float(resolved.get("max_wse_jump_m", 1.00)))
    if resolved.get("cn_amc_level") is not None:
        resolved["cn_amc_level"] = max(1.0, min(3.0, float(resolved["cn_amc_level"])))

    # Locked national engineering standards (NOT user fine-tuning toggles!)
    resolved["recession_hours"] = STANDARD_RECESSION_HOURS
    resolved["safe_river_burn"] = True
    resolved.setdefault("apply_arf", False)

    resolved["das_id"] = str(das_id)
    resolved["region_name"] = ov_bundle.get("region_name")
    resolved["applied_sources"] = applied_sources
    return resolved


def format_tuning_summary(tuning: Dict[str, Any]) -> str:
    """Returns a compact, purely numeric physical summary string for notebook logs."""
    amc_val = tuning.get("cn_amc_level")
    amc_txt = "auto" if amc_val is None else f"{float(amc_val):.1f}"
    arf_val = tuning.get("rainfall_arf")
    arf_txt = "auto-WMO" if arf_val is None else f"{float(arf_val):.2f}"
    return (
        f"[{tuning.get('das_id')}] Numeric Tuning ({tuning.get('archetype')}) -> "
        f"dx={tuning.get('grid_res_m')}m | "
        f"riv_dph={tuning.get('river_depth_trunk_m'):.2f}m, riv_w={tuning.get('river_width_trunk_m'):.0f}m, "
        f"riv_n={tuning.get('river_manning_n'):.3f} | "
        f"breach={tuning.get('gorge_breach_max_m'):.1f}m | "
        f"AMC={amc_txt}, ks={tuning.get('ks_recovery_mmhr', 0.0):.2f}mm/h | "
        f"MHHW=+{float(tuning.get('coastal_mhhw_m') or 0.0):.2f}m | "
        f"ARF={arf_txt} | "
        f"cliff<={float(tuning.get('max_wse_jump_m', 1.0)):.2f}m | recess={STANDARD_RECESSION_HOURS}h (std)"
    )


def write_tuning_audit_json(tuning: Dict[str, Any], out_json: Union[str, Path]) -> Path:
    """Persists resolved fine-tuning parameters alongside qa_report.json for full auditability."""
    out_p = Path(out_json)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(tuning, indent=2, default=str), encoding="utf-8")
    return out_p
