"""
igt_governance.py
=================
Governs and manages the publication-ready Final Product Folder Structure for
IGT Peta Bahaya Banjir Skala 1:25.000 (Badan Informasi Geospasial — BIG).

Responsibilities:
  1. Provision a clean, standardized BIG delivery hierarchy for ALL Kabupaten/Kota
     in the administrative boundary registry (including pre-provisioned placeholders
     for districts still awaiting Stage 3 seamless mosaicking).
  2. Separate authoritative deliverable assets (3 COG-ready GeoTIFFs, QML styles,
     1 SNI 8843-1:2019 / ISO 19115-3 XML, STAC Item JSON, QA reports, SHA-256)
     from raw modeling/diagnostic files (*_naive_baseline.tif, seam_*.png, *.aux.xml).
  3. Support zero-duplication NTFS hardlinks ("hardlink"), physical copies ("copy"),
     or lightweight placeholder staging ("metadata_only"), plus optional ZIP release
     packaging.
  4. Generate a provincial STAC Catalog (pystac), live Governance Readiness Registry
     (CSV + JSON), XML validation audit report, and human-readable SOP README.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import pystac
    HAS_PYSTAC = True
except ImportError:
    HAS_PYSTAC = False

from scripts.big_metadata_generator import (
    build_iso19115_3_xml,
    build_stac_item,
    collect_kabkot_package_context,
    compute_sha256,
    load_kabkot_registry,
    load_metadata_config,
    load_stage4_evaluation,
    validate_iso19115_3_xml,
)
from scripts.generate_sdg_docx import generate_sdg_docx


def _stage_file(src: Path, dst: Path, mode: str = "hardlink") -> str:
    """
    Stages a deliverable file into the governed IGT folder using hardlink (zero
    extra disk space on same NTFS volume, falls back to copy) or full copy.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if mode == "hardlink":
        try:
            os.link(src, dst)
            return "hardlink"
        except OSError:
            shutil.copy2(src, dst)
            return "copy_fallback"
    elif mode == "copy":
        shutil.copy2(src, dst)
        return "copy"
    return "skipped"


def _write_placeholder_readme(path: Path, title: str, lines: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = f"{title}\n{'=' * len(title)}\n\n" + "\n".join(lines) + "\n"
    path.write_text(content, encoding="utf-8")


def _write_package_summary_md(
    dst_path: Path,
    ctx: Dict[str, Any],
    val_report: Dict[str, Any],
    config: Dict[str, Any],
) -> None:
    kab = ctx["kabkot"]
    prod = config["product"]
    haz = (ctx.get("seam_qa") or {}).get("hazard_summary") or {}
    s4 = ctx.get("stage4_unit") or {}
    lines = [
        f"# Ringkasan Paket IGT Bahaya Banjir — {kab['formal_name']} ({ctx['scenario_upper']})",
        "",
        f"- **Package ID:** `{ctx['package_id']}`",
        f"- **Kode Kemendagri (KDPKAB):** `{kab['kdpkab']}`",
        f"- **Skala Resmi / Resolusi:** `{prod['official_scale_label']}` (`{prod['spatial_resolution_m']:.0f} m`; MMU `{prod['mmu_ha']:.2f} ha`)",
        f"- **Standar Metadata:** `SNI 8843-1:2019`, `SNI ISO 19115-2:2020`, `SNI ISO 19115-3:2021`, `SNI ISO 19157-2:2021`",
        f"- **Validasi XML Wajib BIG:** `{'LULUS' if val_report.get('valid') else 'PERLU PERBAIKAN'}` "
        f"(Placeholder manual tersisa: `{val_report.get('manual_placeholders_count', 0)}`)",
        f"- **Klaster DAS Penyusun ({len(ctx['source_das_ids'])}):** `{', '.join(ctx['source_das_ids']) or '-'}`",
        "",
        "## Isi 3 Layer Raster Paket",
        "| Layer | Nama Berkas | Tipe Data | Ukuran (MB) | COG-Ready | SHA-256 (16 hex awal) |",
        "| :--- | :--- | :---: | :---: | :---: | :--- |",
    ]
    for lyr_cfg in config["package_layers"]:
        linfo = ctx["layers"].get(lyr_cfg["key"])
        if linfo:
            sha_short = (linfo.get("sha256") or "-")[:16]
            lines.append(
                f"| {lyr_cfg['title_id']} | `{linfo['filename']}` | `{linfo['dtype']}` | "
                f"{linfo['size_mb']:.2f} | `{'Ya' if linfo['cog_ready'] else 'Tidak'}` | `{sha_short}...` |"
            )

    if haz:
        lines.extend([
            "",
            "## Ringkasan Luas Genangan (Perka BNPB No. 02/2012)",
            f"- **Total Genangan:** `{haz.get('total_flooded_ha', 0):,.2f} ha` (`{haz.get('flooded_pct_of_kab', 0):.2f}%` luas wilayah)",
            f"- **Rendah (`0,15 - <0,76 m`):** `{haz.get('rendah_ha', 0):,.2f} ha`",
            f"- **Sedang (`0,76 - 1,50 m`):** `{haz.get('sedang_ha', 0):,.2f} ha`",
            f"- **Tinggi (`> 1,50 m`):** `{haz.get('tinggi_ha', 0):,.2f} ha`",
        ])

    if s4:
        lines.extend([
            "",
            "## Ringkasan Evaluasi Kualitas ISO 19157 (Stage 4)",
            f"- **Tingkat Kepercayaan Spasial:** `{s4.get('confidence_tier', '-')}`",
            f"- **POD 0 m / 30 m / 80 m:** `{s4.get('pod_0m_pct', '-')}%` / `{s4.get('pod_30m_pct', '-')}%` / `{s4.get('pod_80m_pct', '-')}%` (n_in_scope=`{s4.get('n_in_scope_wet', 0)}`)",
            f"- **Proteksi Amplop Kelas BNPB:** `{s4.get('bnpb_envelope_prot_pct', '-')}%` | **Sesuai +/-1 Kelas:** `{s4.get('bnpb_within_1_cls_pct', '-')}%`",
            f"- **Catatan Evaluasi:** {s4.get('confidence_rationale', '-')}",
        ])

    if ctx.get("qa_flags"):
        lines.extend(["", "## Catatan Reviu QA Walidata"])
        for flg in ctx["qa_flags"]:
            lines.append(f"- {flg}")

    dst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_governance_readme(
    root_dir: Path,
    config: Dict[str, Any],
    registry_rows: List[Dict[str, Any]],
    scenario: str,
) -> Path:
    prod = config["product"]
    n_tot = len(registry_rows)
    n_ready = sum(1 for r in registry_rows if r["governance_status"] == "READY_FOR_PUBLISH")
    n_qa = sum(1 for r in registry_rows if r["governance_status"] == "READY_WITH_QA_NOTES")
    n_pend = sum(1 for r in registry_rows if r["governance_status"] == "PENDING_MOSAIC_PLACEHOLDER")
    manual_cnt = max((r.get("manual_placeholders_remaining", 0) for r in registry_rows), default=0)

    readme_path = root_dir / "00_Dokumen_SDG_SPD" / "README_Tata_Kelola_IGT.md"
    lines = [
        f"# Tata Kelola Produk Final IGT {prod['product_name_id']} — Provinsi {prod['province_name']}",
        "",
        f"Direktori ini merupakan **ruang rilis terkelola (*Governed Final Product Staging Area*)** untuk "
        f"publikasi resmi Informasi Geospasial Tematik (IGT) Bahaya Banjir oleh **Badan Informasi Geospasial (BIG)** "
        f"sebagai Walidata sesuai:",
        "- **Peraturan BIG Nomor 3 Tahun 2023** (Metadata Geospasial Wajib: SNI 8843-1:2019, SNI ISO 19115-2:2020, SNI ISO 19115-3:2021, SNI ISO 19157:2015, SNI ISO 19157-2:2021)",
        "- **Peraturan BIG Nomor 3 Tahun 2025** (Pembentukan Standar Data Geospasial)",
        "- **Keputusan Deputi Bidang IIG BIG Nomor 4 Tahun 2025** (Format Standar Data Geospasial / SPD)",
        "",
        "## Ringkasan Kesiapan Rilis (Skenario Aktif: `" + scenario.upper() + "`)",
        f"- **Total Wilayah Administrasi (TASWIL BIG):** `{n_tot}` Kabupaten/Kota",
        f"- **Siap Publikasi Penuh (`READY_FOR_PUBLISH`):** `{n_ready}` Kabupaten/Kota",
        f"- **Lengkap dengan Catatan Reviu QA (`READY_WITH_QA_NOTES`):** `{n_qa}` Kabupaten/Kota",
        f"- **Placeholder Menunggu Mosaik Stage 3 (`PENDING_MOSAIC_PLACEHOLDER`):** `{n_pend}` Kabupaten/Kota",
        f"- **Isian Manual Unit Kerja Walidata/Produsen Tersisa:** `{manual_cnt}` placeholder `[ISI MANUAL: ...]` pada `configs/metadata_big_walidata.yml`",
        "",
        "## Struktur Direktori Final IGT",
        "```text",
        f"{root_dir.name}/",
        "├── 00_Dokumen_SDG_SPD/                 # Dokumen Standar Data Geospasial (.docx) Kepdeputi 4/2025 & SOP",
        "├── 01_Katalog_Nasional_STAC/           # Katalog Cloud-Native STAC (catalog.json), Registry CSV/JSON, Audit XML",
        "├── 02_Peta_Layout_Cetak/               # Placeholder PDF/PNG Layout Cetak A0 tingkat Provinsi & Kabupaten/Kota",
        "├── 03_Data_Raster_Kabupaten_Kota/      # 19 Folder Terkelola berindeks Kode Kemendagri (<KDPKAB>_<KabKot>/)",
        "│   └── <KDPKAB>_<KabKot>/<SCENARIO>/",
        "│       ├── data/                       # HANYA 3 COG-ready GeoTIFF final (Depth, Classes, Index)",
        "│       ├── simbologi/                  # Gaya QGIS (.qml) standar Perka BNPB No. 02/2012",
        "│       ├── metadata/                   # 1 XML SNI 8843-1/ISO 19115-3 + STAC Item JSON + Ringkasan MD",
        "│       ├── kualitas_data/              # seam_qa.json, survey_validation.json, das_physics_qa.json, SHA256SUMS.txt",
        "│       └── layout_peta/                # Placeholder ekspor Layout A0 Kabupaten/Kota",
        "└── 04_Paket_Distribusi_ZIP/            # Arsip ZIP opsional siap unggah ke Ina-Geoportal / JIGN",
        "```",
        "",
        "## Daftar Periksa Sebelum Publikasi Resmi BIG (Pre-Publish Checklist)",
        "1. [ ] Lengkapi seluruh isian `[ISI MANUAL: ...]` pada `configs/metadata_big_walidata.yml` (Unit Kerja Walidata BIG, Produsen Data, Email, Telepon, URL Geoportal).",
        "2. [ ] Jalankan ulang `notebook/master/05_metadata.ipynb` agar seluruh XML SNI 8843-1:2019, STAC JSON, dan Dokumen SDG `.docx` terbarui serentak tanpa placeholder tersisa.",
        "3. [ ] Tinjau wilayah berstatus `READY_WITH_QA_NOTES` (khususnya klaster DAS_103 / DAS_107 / DAS_112 atau piksel kedalaman >25 m) bersama tim teknis Walidata.",
        "4. [ ] Selesaikan mosaik Stage 3 untuk wilayah berstatus `PENDING_MOSAIC_PLACEHOLDER` (bila termasuk cakupan rilis provinsi utuh).",
        "5. [ ] Tempatkan hasil ekspor layout A0 PDF/PNG pada folder `layout_peta/` masing-masing wilayah dan `02_Peta_Layout_Cetak/`.",
        "6. [ ] Uji impor 1 sampel berkas `*_Metadata.xml` pada BIG Metadata Editor / Palapa / Ina-Geoportal.",
    ]
    readme_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return readme_path


def run_igt_governance_pipeline(
    config_path: str | Path,
    boundary_gpkg: str | Path,
    kabkot_outputs_root: str | Path,
    das_outputs_root: str | Path,
    deliverables_root: str | Path,
    scenario: str = "rp100",
    eval_report_dir: Optional[str | Path] = None,
    selected_kabkot: Optional[List[str]] = None,
    stage_mode: str = "hardlink",
    mirror_xml_to_outputs: bool = True,
    generate_stac: bool = True,
    generate_sdg_word: bool = True,
    create_zip_bundles: bool = False,
    compute_stats: bool = True,
    compute_hashes: bool = True,
) -> Dict[str, Any]:
    """
    Executes the full end-to-end Stage 5 BIG Metadata, SDG Word Document, and
    IGT Final Product Folder Governance workflow without rerunning SFINCS.
    """
    config = load_metadata_config(config_path)
    kabkot_records = load_kabkot_registry(boundary_gpkg)

    if selected_kabkot:
        sel_norm = {s.strip().lower().replace(" ", "_") for s in selected_kabkot}
        kabkot_records = [
            r for r in kabkot_records
            if r["slug"].lower() in sel_norm or r["wadmkk"].lower() in {s.strip().lower() for s in selected_kabkot}
        ]

    stage4_summary, stage4_by_unit = load_stage4_evaluation(eval_report_dir)

    root_dir = Path(deliverables_root)
    sdg_dir = root_dir / "00_Dokumen_SDG_SPD"
    stac_dir = root_dir / "01_Katalog_Nasional_STAC"
    layout_root = root_dir / "02_Peta_Layout_Cetak"
    raster_root = root_dir / "03_Data_Raster_Kabupaten_Kota"
    zip_root = root_dir / "04_Paket_Distribusi_ZIP"

    for d in [sdg_dir, stac_dir, layout_root, raster_root, zip_root]:
        d.mkdir(parents=True, exist_ok=True)

    _write_placeholder_readme(
        layout_root / "README_PLACEHOLDER.txt",
        "PLACEHOLDER LAYOUT PETA CETAK A0 (IGT BAHAYA BANJIR 1:25.000)",
        [
            "Tempatkan hasil ekspor peta cetak A0 (PDF 300 DPI / PNG) tingkat Provinsi dan kompilasi",
            "Kabupaten/Kota pada direktori ini menggunakan template resmi:",
            "  - templates/qgis/A0_Landscape_Peta_Bahaya_Banjir_KabKot.qpt",
            "  - templates/qgis/A0_Landscape_Peta_Bahaya_Banjir_Provinsi.qpt",
        ],
    )
    if not create_zip_bundles:
        _write_placeholder_readme(
            zip_root / "README_PLACEHOLDER.txt",
            "PLACEHOLDER PAKET DISTRIBUSI ZIP (INA-GEOPORTAL / JIGN)",
            [
                "Set CREATE_ZIP_BUNDLES = True pada notebook/master/05_metadata.ipynb apabila",
                "ingin membangkitkan paket arsip .zip siap unggah untuk setiap Kabupaten/Kota.",
            ],
        )

    scen_upper = scenario.upper()
    contexts: List[Dict[str, Any]] = []
    registry_rows: List[Dict[str, Any]] = []
    validation_reports: List[Dict[str, Any]] = []

    # Optional provincial STAC Catalog
    stac_catalog = None
    if generate_stac and HAS_PYSTAC:
        prod = config["product"]
        stac_catalog = pystac.Catalog(
            id=f"{prod['igt_code']}-{prod['province_name'].upper().replace(' ', '_')}-{scen_upper}",
            title=f"Katalog STAC IGT {prod['product_name_id']} — Provinsi {prod['province_name']} ({scen_upper})",
            description=(
                f"Katalog Cloud-Native Geospatial (STAC) pendamping Metadata Wajib BIG (SNI 8843-1:2019 / "
                f"SNI ISO 19115-3:2021) untuk 19 Kabupaten/Kota Provinsi {prod['province_name']}."
            ),
        )

    for kab in kabkot_records:
        slug = kab["slug"]
        kdp_compact = kab["kdpkab_compact"]
        folder_name = f"{kdp_compact}_{slug}"
        pkg_root = raster_root / folder_name / scen_upper
        dir_data = pkg_root / "data"
        dir_sym = pkg_root / "simbologi"
        dir_meta = pkg_root / "metadata"
        dir_qa = pkg_root / "kualitas_data"
        dir_lay = pkg_root / "layout_peta"
        for sub in [dir_data, dir_sym, dir_meta, dir_qa, dir_lay]:
            sub.mkdir(parents=True, exist_ok=True)

        _write_placeholder_readme(
            dir_lay / "README_PLACEHOLDER.txt",
            f"PLACEHOLDER LAYOUT PETA A0 — {kab['formal_name']} ({scen_upper})",
            [
                f"Wilayah : {kab['formal_name']} (KDPKAB: {kab['kdpkab']})",
                f"Skenario: {scen_upper} | Skala Resmi: {config['product']['official_scale_label']}",
                f"Simpan ekspor peta cetak A0 PDF/PNG pada folder ini dengan format penamaan:",
                f"  {kdp_compact}_{slug}_{scen_upper}_Layout_A0_25K.pdf",
            ],
        )

        ctx = collect_kabkot_package_context(
            kabkot_record=kab,
            scenario=scenario,
            kabkot_outputs_root=kabkot_outputs_root,
            das_outputs_root=das_outputs_root,
            config=config,
            stage4_summary=stage4_summary,
            stage4_unit_row=stage4_by_unit.get(slug),
            compute_stats=compute_stats,
            compute_hashes=compute_hashes,
        )
        contexts.append(ctx)

        if not ctx["data_available"]:
            _write_placeholder_readme(
                dir_data / "README_PENDING_MOSAIC.txt",
                f"PLACEHOLDER TERKELOLA — MENUNGGU OUTPUT STAGE 3 ({kab['formal_name']})",
                [
                    f"Kode Kemendagri (KDPKAB): {kab['kdpkab']}",
                    f"Status                  : PENDING_MOSAIC_PLACEHOLDER",
                    f"Berkas raster yang belum ditemukan di {ctx['source_dir']}:",
                    *[f"  - {m}" for m in ctx["missing_layers"]],
                    "",
                    "Langkah tindak lanjut:",
                    "1. Jalankan notebook/master/03_KabupatenKota_seamless_flood_hazard.ipynb untuk wilayah ini.",
                    "2. Jalankan ulang notebook/master/05_metadata.ipynb untuk mengisi data, metadata XML, dan checksum.",
                ],
            )
            registry_rows.append({
                "kdpkab": kab["kdpkab"],
                "folder_name": folder_name,
                "kabupaten_kota": kab["formal_name"],
                "scenario": scen_upper,
                "governance_status": "PENDING_MOSAIC_PLACEHOLDER",
                "layers_found": len(ctx["layers"]),
                "layers_expected": len(config["package_layers"]),
                "total_size_mb": 0.0,
                "cog_ready_all": False,
                "xml_filename": "",
                "xml_valid": False,
                "manual_placeholders_remaining": 0,
                "confidence_tier": "Belum Tersedia",
                "pod_30m_pct": None,
                "total_flooded_ha": None,
                "qa_flags": f"Missing rasters: {', '.join(ctx['missing_layers'])}",
                "package_dir": str(pkg_root),
            })
            continue

        # Remove stale pending notice if data has since been produced
        stale_notice = dir_data / "README_PENDING_MOSAIC.txt"
        if stale_notice.exists():
            stale_notice.unlink()

        # 1. Stage authoritative 3 GeoTIFFs + QML files (never copying naive_baseline or aux.xml!)
        checksum_entries: List[str] = []
        if stage_mode in ("hardlink", "copy"):
            for lyr_cfg in config["package_layers"]:
                linfo = ctx["layers"][lyr_cfg["key"]]
                src_tif = Path(linfo["path"])
                dst_tif = dir_data / src_tif.name
                _stage_file(src_tif, dst_tif, mode=stage_mode)
                if linfo.get("sha256"):
                    checksum_entries.append(f"{linfo['sha256']}  data/{src_tif.name}")
            for qml in ctx["qml_files"]:
                src_qml = Path(qml["path"])
                dst_qml = dir_sym / src_qml.name
                _stage_file(src_qml, dst_qml, mode=stage_mode)
                if qml.get("sha256"):
                    checksum_entries.append(f"{qml['sha256']}  simbologi/{src_qml.name}")

        # 2. Generate & save ONE authoritative SNI 8843-1:2019 / ISO 19115-3 XML per package
        xml_text = build_iso19115_3_xml(ctx, config)
        xml_path = dir_meta / ctx["xml_filename"]
        xml_path.write_text(xml_text, encoding="utf-8")

        if mirror_xml_to_outputs:
            src_pkg_dir = Path(ctx["source_dir"])
            if src_pkg_dir.exists():
                (src_pkg_dir / ctx["xml_filename"]).write_text(xml_text, encoding="utf-8")

        if compute_hashes:
            checksum_entries.append(f"{compute_sha256(xml_path)}  metadata/{xml_path.name}")

        # 3. Validate generated XML against mandatory SNI 8843-1:2019 rules
        val_report = validate_iso19115_3_xml(xml_path)
        validation_reports.append({
            "package_id": ctx["package_id"],
            "kabupaten_kota": kab["formal_name"],
            **val_report,
        })

        # 4. Generate Cloud-Native STAC Item JSON (dual-standard CNG)
        if generate_stac and HAS_PYSTAC:
            stac_dict = build_stac_item(
                ctx,
                config,
                xml_href=f"./{xml_path.name}",
                data_href_prefix="../data/",
                qml_href_prefix="../simbologi/",
            )
            if stac_dict:
                stac_item_path = dir_meta / ctx["stac_filename"]
                stac_item_path.write_text(json.dumps(stac_dict, indent=2, ensure_ascii=False), encoding="utf-8")
                if stac_catalog is not None:
                    rel_item_href = os.path.relpath(stac_item_path, stac_dir).replace("\\", "/")
                    stac_catalog.add_link(
                        pystac.Link(
                            rel=pystac.RelType.ITEM,
                            target=rel_item_href,
                            media_type=pystac.MediaType.JSON,
                            title=f"{kab['formal_name']} ({scen_upper})",
                        )
                    )

        # 5. Stage QA evidence files + SHA-256 manifest + human-readable package summary
        if ctx["seam_qa"] is not None:
            (dir_qa / "seam_qa.json").write_text(json.dumps(ctx["seam_qa"], indent=2, ensure_ascii=False), encoding="utf-8")
        if ctx["survey_validation"] is not None:
            (dir_qa / "survey_validation.json").write_text(json.dumps(ctx["survey_validation"], indent=2, ensure_ascii=False), encoding="utf-8")
        (dir_qa / "das_physics_qa.json").write_text(json.dumps(ctx["das_physics_qa"], indent=2, ensure_ascii=False), encoding="utf-8")
        (dir_qa / "xml_validation.json").write_text(json.dumps(val_report, indent=2, ensure_ascii=False), encoding="utf-8")
        if checksum_entries:
            (dir_qa / "SHA256SUMS.txt").write_text("\n".join(checksum_entries) + "\n", encoding="utf-8")

        _write_package_summary_md(dir_meta / "RINGKASAN_PAKET.md", ctx, val_report, config)

        # 6. Optional ZIP release bundle
        if create_zip_bundles and stage_mode in ("hardlink", "copy"):
            zip_path = zip_root / f"{kdp_compact}_{slug}_{scen_upper}_IGT_Bahaya_Banjir_25K.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fpath in sorted(pkg_root.rglob("*")):
                    if fpath.is_file():
                        zf.write(fpath, arcname=str(fpath.relative_to(pkg_root)))

        # Determine governance status
        has_qa_notes = len(ctx["qa_flags"]) > 0
        if not val_report["valid"]:
            gov_status = "XML_VALIDATION_ERROR"
        elif has_qa_notes:
            gov_status = "READY_WITH_QA_NOTES"
        else:
            gov_status = "READY_FOR_PUBLISH"

        s4u = ctx.get("stage4_unit") or {}
        haz = (ctx.get("seam_qa") or {}).get("hazard_summary") or {}
        registry_rows.append({
            "kdpkab": kab["kdpkab"],
            "folder_name": folder_name,
            "kabupaten_kota": kab["formal_name"],
            "scenario": scen_upper,
            "governance_status": gov_status,
            "layers_found": len(ctx["layers"]),
            "layers_expected": len(config["package_layers"]),
            "total_size_mb": round(sum(l["size_mb"] for l in ctx["layers"].values()), 2),
            "cog_ready_all": all(l["cog_ready"] for l in ctx["layers"].values()),
            "xml_filename": xml_path.name,
            "xml_valid": val_report["valid"],
            "manual_placeholders_remaining": val_report["manual_placeholders_count"],
            "confidence_tier": s4u.get("confidence_tier", "Belum Dievaluasi"),
            "pod_30m_pct": s4u.get("pod_30m_pct"),
            "total_flooded_ha": haz.get("total_flooded_ha"),
            "qa_flags": " | ".join(ctx["qa_flags"]),
            "package_dir": str(pkg_root),
        })

    # Save provincial STAC Catalog
    stac_catalog_path = None
    if stac_catalog is not None:
        stac_catalog_path = stac_dir / "catalog.json"
        stac_catalog.set_self_href(str(stac_catalog_path))
        stac_catalog_path.write_text(json.dumps(stac_catalog.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")

    # Save Governance Registry CSV & JSON + XML Validation Audit
    reg_csv = stac_dir / "igt_governance_registry.csv"
    reg_json = stac_dir / "igt_governance_registry.json"
    audit_json = stac_dir / "xml_validation_audit.json"

    if registry_rows:
        with reg_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(registry_rows[0].keys()))
            writer.writeheader()
            writer.writerows(registry_rows)

    reg_payload = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "igt_code": config["product"]["igt_code"],
        "official_scale": config["product"]["official_scale_label"],
        "scenario": scen_upper,
        "stage_mode": stage_mode,
        "summary_counts": {
            "total_kabkot": len(registry_rows),
            "ready_for_publish": sum(1 for r in registry_rows if r["governance_status"] == "READY_FOR_PUBLISH"),
            "ready_with_qa_notes": sum(1 for r in registry_rows if r["governance_status"] == "READY_WITH_QA_NOTES"),
            "pending_mosaic_placeholder": sum(1 for r in registry_rows if r["governance_status"] == "PENDING_MOSAIC_PLACEHOLDER"),
            "xml_valid_count": sum(1 for r in registry_rows if r["xml_valid"]),
        },
        "packages": registry_rows,
    }
    reg_json.write_text(json.dumps(reg_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    audit_json.write_text(json.dumps(validation_reports, indent=2, ensure_ascii=False), encoding="utf-8")

    # Generate official SDG / SPD Microsoft Word (.docx) document (Kepdeputi IIG BIG No. 4/2025)
    sdg_docx_path = None
    if generate_sdg_word:
        sdg_docx_path = sdg_dir / f"SDG_SPD_{config['product']['igt_code']}_Peta_Bahaya_Banjir_1_25000_BIG.docx"
        generate_sdg_docx(
            output_docx=sdg_docx_path,
            config=config,
            kabkot_contexts=contexts,
            stage4_summary=stage4_summary,
        )

    # Write Governance SOP README
    readme_path = _write_governance_readme(root_dir, config, registry_rows, scenario)

    return {
        "deliverables_root": str(root_dir),
        "sdg_docx_path": str(sdg_docx_path) if sdg_docx_path else None,
        "stac_catalog_path": str(stac_catalog_path) if stac_catalog_path else None,
        "registry_csv": str(reg_csv),
        "registry_json": str(reg_json),
        "audit_json": str(audit_json),
        "governance_readme": str(readme_path),
        "summary_counts": reg_payload["summary_counts"],
        "registry_rows": registry_rows,
        "validation_reports": validation_reports,
    }
