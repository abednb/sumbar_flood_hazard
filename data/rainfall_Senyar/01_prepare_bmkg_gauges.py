"""
01_prepare_bmkg_gauges.py
=========================
Step 1 of the Siklon Senyar (November 2025) rainfall preparation workflow.

Parses `data_raw/rainfall/SenyarSumatera_siklontop5_harian.xlsx` without requiring openpyxl,
converts Excel serial dates to ISO-8601 dates, audits metadata quirks (censored Top-10 filter,
missing dates, Sumatera Utara Kabupaten bug), spatially joins Sumatera Barat stations to the
17 authoritative DAS clusters (`data/das_clusters/sumbar_das_cluster.gpkg`), and exports:
  - gauges/senyar_bmkg_all_daily.csv       : Cleaned daily extreme records (all Sumatera)
  - gauges/senyar_bmkg_sumbar_daily.csv    : Cleaned daily extreme records (Sumbar + border stations)
  - gauges/senyar_bmkg_stations_sumbar.gpkg: Station summary points (EPSG:32747 + EPSG:4326 attributes)
  - gauges/senyar_bmkg_stations_all.gpkg   : All 62 Sumatera station points (EPSG:4326)
  - gauges/bmkg_gauge_audit.json           : Machine-readable provenance & QA report
  - qc_plots/01_bmkg_station_coverage.png  : Spatial coverage & multi-day rainfall diagnostic plot

Usage (from project root, using workspace .venv):
    .\\.venv\\Scripts\\python.exe data\\rainfall_Senyar\\01_prepare_bmkg_gauges.py
"""

from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Tuple

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def _init_project_env() -> Path:
    """Resolve project root and initialize PROJ/GDAL paths via scripts/_env.py."""
    here = Path(__file__).resolve()
    project_root = here.parents[2]
    if str(project_root / "scripts") not in sys.path:
        sys.path.insert(0, str(project_root / "scripts"))
    try:
        import _env  # noqa: F401
    except Exception:
        site_packages = Path(sys.prefix) / "Lib" / "site-packages"
        proj_dir = (site_packages / "rasterio" / "proj_data").resolve()
        gdal_dir = (site_packages / "rasterio" / "gdal_data").resolve()
        if proj_dir.exists():
            os.environ["PROJ_DATA"] = str(proj_dir)
            os.environ["PROJ_LIB"] = str(proj_dir)
        if gdal_dir.exists():
            os.environ["GDAL_DATA"] = str(gdal_dir)
    return project_root


def read_xlsx_sheet_native(xlsx_path: Path, sheet_index: int = 0) -> pd.DataFrame:
    """
    Reads an .xlsx worksheet using Python's standard library (zipfile + ElementTree),
    avoiding extra third-party Excel dependencies in the pinned HydroMT environment.
    """
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        names = set(zf.namelist())

        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            sst_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sst_root.findall("m:si", ns):
                txt = "".join(
                    t.text or ""
                    for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                )
                shared_strings.append(txt)

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {r.attrib["Id"]: r.attrib["Target"] for r in rels_root}

        sheets = wb_root.findall(".//m:sheet", ns)
        if not sheets or sheet_index >= len(sheets):
            raise IndexError(f"Sheet index {sheet_index} not found in {xlsx_path}")
        rel_id = sheets[sheet_index].attrib[
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        ]
        target = "xl/" + rel_map[rel_id].lstrip("/")
        sheet_root = ET.fromstring(zf.read(target))

        def _col_to_idx(cell_ref: str) -> int:
            letters = "".join(ch for ch in cell_ref if ch.isalpha())
            idx = 0
            for ch in letters:
                idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
            return idx - 1

        raw_rows: List[Dict[int, object]] = []
        max_col = 0
        for row_el in sheet_root.findall(".//m:sheetData/m:row", ns):
            rec: Dict[int, object] = {}
            for c_el in row_el.findall("m:c", ns):
                ci = _col_to_idx(c_el.attrib["r"])
                max_col = max(max_col, ci)
                ctype = c_el.attrib.get("t")
                v_el = c_el.find("m:v", ns)
                is_el = c_el.find("m:is", ns)
                if v_el is not None and v_el.text is not None:
                    val = shared_strings[int(v_el.text)] if ctype == "s" else v_el.text
                elif is_el is not None:
                    val = "".join(
                        x.text or ""
                        for x in is_el.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                    )
                else:
                    val = None
                rec[ci] = val
            raw_rows.append(rec)

    headers = [str(raw_rows[0].get(i, f"col_{i}")).strip() for i in range(max_col + 1)]
    data = [[r.get(i) for i in range(max_col + 1)] for r in raw_rows[1:]]
    return pd.DataFrame(data, columns=headers)


def prepare_bmkg_gauges(project_root: Path) -> Dict[str, object]:
    work_dir = project_root / "data" / "rainfall_Senyar"
    for sub in ("gauges", "raw_gpm", "intermediate", "output", "qc_plots"):
        (work_dir / sub).mkdir(parents=True, exist_ok=True)

    xlsx_path = project_root / "data_raw" / "rainfall" / "SenyarSumatera_siklontop5_harian.xlsx"
    if not xlsx_path.exists():
        raise FileNotFoundError(f"Source Excel not found: {xlsx_path}")

    df = read_xlsx_sheet_native(xlsx_path)

    # Numeric & date standardization
    num_cols = [
        "Lintang", "Bujur", "Tanggal", "Curah_Hujan",
        "rank_desc", "persentil", "persen_kejarangan", "stasiun_no",
    ]
    for col in num_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # Excel serial date epoch (1899-12-30 accounts for Excel 1900 leap-year bug)
    df["date"] = (pd.to_datetime("1899-12-30") + pd.to_timedelta(df["Tanggal"], unit="D")).dt.strftime("%Y-%m-%d")
    df = df.rename(
        columns={
            "ID_Stasiun": "station_id",
            "Nama_Stasiun": "station_name",
            "Provinsi": "province",
            "Kabupaten": "kabupaten_raw",
            "Lintang": "lat",
            "Bujur": "lon",
            "Curah_Hujan": "rain_mm_day",
        }
    )

    # Flag source metadata issues cleanly without silently deleting valid coordinates
    df["qa_flag"] = "ok"
    sumut_mask = df["province"].astype(str).str.strip() == "Sumatera Utara"
    df.loc[sumut_mask, "qa_flag"] = "sumut_kabupaten_metadata_bug_coords_ok"

    # Identify Sumatera Barat stations + nearby Sumut border stations within 0.5 deg of Sumbar DAS bbox
    das_path = project_root / "data" / "das_clusters" / "sumbar_das_cluster.gpkg"
    das_gdf = gpd.read_file(das_path)
    das_4326 = das_gdf.to_crs("EPSG:4326")
    minlon, minlat, maxlon, maxlat = das_4326.total_bounds

    in_sumbar_prov = df["province"].astype(str).str.strip() == "Sumatera Barat"
    in_sumbar_buffer = (
        (df["lon"] >= minlon - 0.5)
        & (df["lon"] <= maxlon + 0.5)
        & (df["lat"] >= minlat - 0.5)
        & (df["lat"] <= maxlat + 0.5)
    )
    df["in_sumbar_domain"] = in_sumbar_prov
    df["in_sumbar_fusion_buffer"] = in_sumbar_prov | in_sumbar_buffer

    # Spatial join unique stations to Sumbar DAS clusters
    st_summary = (
        df.groupby(["station_name", "province", "kabupaten_raw", "lat", "lon", "in_sumbar_domain", "in_sumbar_fusion_buffer", "qa_flag"], dropna=False)
        .agg(
            station_id=("station_id", "first"),
            days_recorded=("rain_mm_day", "count"),
            first_date=("date", "min"),
            last_date=("date", "max"),
            max_daily_mm=("rain_mm_day", "max"),
            sum_recorded_mm=("rain_mm_day", "sum"),
            best_rank=("rank_desc", "min"),
        )
        .reset_index()
    )

    st_all_gdf = gpd.GeoDataFrame(
        st_summary,
        geometry=gpd.points_from_xy(st_summary["lon"], st_summary["lat"]),
        crs="EPSG:4326",
    )
    st_all_utm = st_all_gdf.to_crs(das_gdf.crs)
    joined = gpd.sjoin(st_all_utm, das_gdf[["ID_Cluster", "geometry"]], how="left", predicate="within")
    joined = joined.drop(columns=["index_right"], errors="ignore").rename(columns={"ID_Cluster": "das_cluster"})

    # Map das_cluster back onto the daily table
    das_lookup = joined.set_index("station_name")["das_cluster"].to_dict()
    df["das_cluster"] = df["station_name"].map(das_lookup)

    # Save cleaned CSVs
    gauges_dir = work_dir / "gauges"
    cols_out = [
        "station_id", "station_name", "province", "kabupaten_raw", "das_cluster",
        "lat", "lon", "date", "rain_mm_day", "rank_desc", "persentil",
        "in_sumbar_domain", "in_sumbar_fusion_buffer", "qa_flag",
    ]
    all_csv = gauges_dir / "senyar_bmkg_all_daily.csv"
    df[cols_out].sort_values(["province", "station_name", "date"]).to_csv(all_csv, index=False)

    sb_buf_csv = gauges_dir / "senyar_bmkg_sumbar_and_border_daily.csv"
    df_sb_buf = df[df["in_sumbar_fusion_buffer"]][cols_out].sort_values(["province", "station_name", "date"])
    df_sb_buf.to_csv(sb_buf_csv, index=False)

    # Save GeoPackages (all Sumatera in EPSG:4326; Sumbar+border in project UTM EPSG:32747)
    all_gpkg = gauges_dir / "senyar_bmkg_stations_all_4326.gpkg"
    joined.to_crs("EPSG:4326").to_file(all_gpkg, driver="GPKG")

    sb_gpkg = gauges_dir / "senyar_bmkg_stations_sumbar_32747.gpkg"
    sb_utm = joined[joined["in_sumbar_fusion_buffer"]].copy()
    sb_utm.to_file(sb_gpkg, driver="GPKG")

    # Compute audit summary
    all_das_ids = sorted(das_gdf["ID_Cluster"].astype(str).unique().tolist())
    covered_das = sorted(joined[joined["in_sumbar_domain"]]["das_cluster"].dropna().astype(str).unique().tolist())
    uncovered_das = sorted(set(all_das_ids) - set(covered_das))

    sb_daily = df[df["in_sumbar_domain"]]
    all_dates = sorted(df["date"].unique().tolist())
    sb_dates = sorted(sb_daily["date"].unique().tolist())
    missing_sb_dates = sorted(set(all_dates) - set(sb_dates))

    audit = {
        "source_file": str(xlsx_path.relative_to(project_root)),
        "units_assumed": "mm/day (24-hour BMKG synoptic daily accumulation; UTC/WIB window to be verified against GPM IMERG)",
        "data_nature": "Censored extreme-event table (historical Top-10 daily extremes per station; missing dates are NOT zero rainfall)",
        "date_range_all_sumatera": [min(all_dates), max(all_dates)],
        "dates_present_sumbar": sb_dates,
        "dates_missing_in_sumbar": missing_sb_dates,
        "total_rows_all": int(len(df)),
        "unique_stations_all": int(df["station_name"].nunique()),
        "sumbar_rows": int(len(sb_daily)),
        "sumbar_unique_stations": int(sb_daily["station_name"].nunique()),
        "border_buffer_stations_outside_sumbar": sorted(
            joined[(~joined["in_sumbar_domain"]) & (joined["in_sumbar_fusion_buffer"])]["station_name"].tolist()
        ),
        "das_clusters_total": len(all_das_ids),
        "das_clusters_covered_by_sumbar_gauges": covered_das,
        "das_clusters_uncovered": uncovered_das,
        "sumbar_max_daily_mm": float(sb_daily["rain_mm_day"].max()),
        "sumbar_max_recorded_multiday_mm": float(
            joined[joined["in_sumbar_domain"]]["sum_recorded_mm"].max()
        ),
        "known_metadata_issues": [
            "All Sumatera Utara rows have kabupaten_raw='Kab. Deli Serdang' and null station_id (source spreadsheet bug; coordinates remain valid).",
            "Censored at rank_desc <= 10 (percentile >= 0.9927); cannot be interpolated standalone across Sumatera Barat.",
        ],
        "outputs": {
            "all_daily_csv": str(all_csv.relative_to(project_root)),
            "sumbar_border_daily_csv": str(sb_buf_csv.relative_to(project_root)),
            "all_stations_gpkg": str(all_gpkg.relative_to(project_root)),
            "sumbar_stations_gpkg": str(sb_gpkg.relative_to(project_root)),
        },
    }

    audit_path = gauges_dir / "bmkg_gauge_audit.json"
    audit_path.write_text(json.dumps(audit, indent=2), encoding="utf-8")

    # Generate diagnostic coverage & daily rainfall plot
    plot_path = work_dir / "qc_plots" / "01_bmkg_station_coverage.png"
    _make_coverage_plot(das_4326, joined.to_crs("EPSG:4326"), sb_daily, plot_path)

    print("=== STEP 1 COMPLETE: BMKG SIKLON SENYAR GAUGE AUDIT ===")
    print(f"Workspace          : {work_dir}")
    print(f"Sumbar stations    : {audit['sumbar_unique_stations']} ({audit['sumbar_rows']} station-day records)")
    print(f"Border stations    : {audit['border_buffer_stations_outside_sumbar']}")
    print(f"DAS covered        : {len(covered_das)}/{len(all_das_ids)} -> {covered_das}")
    print(f"Missing Sumbar day : {missing_sb_dates}")
    print(f"Audit JSON         : {audit_path}")
    print(f"Coverage QC plot   : {plot_path}")
    return audit


def _make_coverage_plot(
    das_4326: gpd.GeoDataFrame,
    stations_4326: gpd.GeoDataFrame,
    sb_daily: pd.DataFrame,
    out_path: Path,
) -> None:
    fig, (ax_map, ax_bar) = plt.subplots(1, 2, figsize=(15, 6.8), gridspec_kw={"width_ratios": [1.15, 1.0]})

    # Left panel: Spatial distribution over 17 Sumbar DAS clusters
    das_4326.plot(ax=ax_map, facecolor="#eef2f7", edgecolor="#6b7280", linewidth=0.7)
    covered_ids = set(stations_4326[stations_4326["in_sumbar_domain"]]["das_cluster"].dropna())
    das_cov = das_4326[das_4326["ID_Cluster"].isin(covered_ids)]
    if not das_cov.empty:
        das_cov.plot(ax=ax_map, facecolor="#dbeafe", edgecolor="#1d4ed8", linewidth=1.0, alpha=0.75)

    for _, row in das_4326.iterrows():
        c = row.geometry.representative_point()
        ax_map.text(c.x, c.y, str(row["ID_Cluster"]), fontsize=6.8, color="#374151", ha="center", va="center", alpha=0.8)

    sb_pts = stations_4326[stations_4326["in_sumbar_domain"]]
    buf_pts = stations_4326[(~stations_4326["in_sumbar_domain"]) & (stations_4326["in_sumbar_fusion_buffer"])]

    sc = ax_map.scatter(
        sb_pts["lon"], sb_pts["lat"],
        s=sb_pts["days_recorded"] * 45 + 35,
        c=sb_pts["max_daily_mm"],
        cmap="YlOrRd", vmin=60, vmax=230,
        edgecolors="#111827", linewidths=0.8, zorder=5,
        label="Sumbar BMKG gauges (size = recorded days)",
    )
    if not buf_pts.empty:
        ax_map.scatter(
            buf_pts["lon"], buf_pts["lat"],
            s=90, marker="^", c=buf_pts["max_daily_mm"],
            cmap="YlOrRd", vmin=60, vmax=230,
            edgecolors="#065f46", linewidths=1.1, zorder=6,
            label="Nearby Sumut border gauge (Muara Soma)",
        )
        for _, r in buf_pts.iterrows():
            if r["lat"] <= 1.1:
                ax_map.annotate(
                    f"{r['station_name']} ({r['max_daily_mm']:.0f} mm)",
                    (r["lon"], r["lat"]), xytext=(7, 4), textcoords="offset points",
                    fontsize=7.5, color="#065f46", fontweight="bold",
                )

    # Label top 5 wettest Sumbar stations with non-overlapping callout offsets
    label_offsets = {
        "Lubuk Basung": (-88, 12),
        "Padang Laring": (24, 18),
        "Malalo": (28, -2),
        "Pariaman": (-82, -16),
        "Sunur": (-68, -32),
    }
    for _, r in sb_pts.nlargest(5, "max_daily_mm").iterrows():
        st = str(r["station_name"])
        dx, dy = label_offsets.get(st, (8, 4))
        ax_map.annotate(
            f"{st} ({r['max_daily_mm']:.0f} mm)",
            (r["lon"], r["lat"]),
            xytext=(dx, dy), textcoords="offset points",
            fontsize=7.2, fontweight="bold", color="#111827",
            arrowprops=dict(arrowstyle="-", color="#4b5563", lw=0.7),
            bbox=dict(boxstyle="round,pad=0.18", facecolor="white", alpha=0.88, edgecolor="#d1d5db", lw=0.6),
            zorder=8,
        )

    cbar = plt.colorbar(sc, ax=ax_map, fraction=0.04, pad=0.02)
    cbar.set_label("Max Recorded 1-Day Rainfall (mm/day)")
    ax_map.set_xlim(98.4, 102.1)
    ax_map.set_ylim(-3.5, 1.15)
    ax_map.set_xlabel("Longitude (°E)")
    ax_map.set_ylabel("Latitude (°N)")
    ax_map.set_title("BMKG Siklon Senyar Gauge Coverage over Sumbar DAS\n(Blue = 7/17 DAS with >=1 gauge; Grey = 10 unmonitored DAS)", fontsize=10.5, fontweight="bold")
    ax_map.legend(loc="lower left", fontsize=8, framealpha=0.9)
    ax_map.grid(True, linestyle="--", alpha=0.35)

    # Right panel: Matrix/heatmap of recorded daily values across 23-28 Nov 2025
    all_6_days = ["2025-11-23", "2025-11-24", "2025-11-25", "2025-11-26", "2025-11-27", "2025-11-28"]
    piv = sb_daily.pivot_table(index="station_name", columns="date", values="rain_mm_day")
    piv = piv.reindex(columns=all_6_days)
    piv = piv.loc[piv.sum(axis=1).sort_values(ascending=False).index]

    mat = piv.values
    im = ax_bar.imshow(mat, cmap="YlGnBu", aspect="auto", vmin=50, vmax=225)
    ax_bar.set_xticks(range(len(all_6_days)))
    ax_bar.set_xticklabels([d[5:] for d in all_6_days], fontsize=8.5)
    ax_bar.set_yticks(range(len(piv.index)))
    ax_bar.set_yticklabels(piv.index, fontsize=8)
    ax_bar.set_xlabel("Date in Nov 2025 (Blank = censored / not in Top-10, NOT 0 mm)")
    ax_bar.set_title("Sumbar Station Records by Day (23–28 Nov 2025)\nNotice 26 Nov is completely absent due to Top-10 filter", fontsize=10.5, fontweight="bold")

    for i in range(mat.shape[0]):
        for j in range(mat.shape[1]):
            v = mat[i, j]
            if np.isfinite(v):
                ax_bar.text(j, i, f"{v:.0f}", ha="center", va="center", fontsize=7.5,
                            color="white" if v > 145 else "#111827", fontweight="bold")
            else:
                ax_bar.text(j, i, "—", ha="center", va="center", fontsize=7.5, color="#9ca3af")

    cbar2 = plt.colorbar(im, ax=ax_bar, fraction=0.04, pad=0.02)
    cbar2.set_label("Recorded Daily Rainfall (mm/day)")

    plt.suptitle("Step 1 QA Audit: BMKG Siklon Senyar Raw Excel Gauges (Before NASA GPM Fusion)", fontsize=12.5, fontweight="bold")
    plt.tight_layout()
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    root = _init_project_env()
    prepare_bmkg_gauges(root)
