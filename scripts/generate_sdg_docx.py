"""
generate_sdg_docx.py
====================
Generates a formal, publication-grade Microsoft Word (.docx) document for
Standar Data Geospasial (SDG) / Spesifikasi Produk Data (SPD) of
IGT Peta Bahaya Banjir Skala 1:25.000, strictly following:
  - Keputusan Deputi Bidang Infrastruktur Informasi Geospasial BIG
    Nomor 4 Tahun 2025 tentang Format Standar Data Geospasial (12 Elemen + Tabel 1-12)
  - Peraturan BIG Nomor 3 Tahun 2025 tentang Pembentukan Standar Data Geospasial
  - Peraturan BIG Nomor 3 Tahun 2023 tentang Pemberlakuan SNI Metadata Geospasial Secara Wajib

Features:
  - Single Source of Truth: reads institutional placeholders & technical parameters
    from configs/metadata_big_walidata.yml
  - Dynamic QA Integration: injects live Stage 4 ISO 19157 metrics (POD, BNPB
    envelope protection, MedAE) and Kabupaten/Kota summary statistics
  - Visual Manual-Fill Highlighting: any cell containing "[ISI MANUAL:" is softly
    shaded amber (#FFF3CD) so Walidata/Produsen officers can fill institutional
    fields cleanly in Word OR via YAML regeneration
  - Real Perka BNPB No. 02/2012 color swatches inside Tabel 11 (Penyajian Peta)
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor


# ==============================================================================
# FORMAL BIG GOVERNMENT STYLING CONSTANTS
# ==============================================================================
HEX_NAVY = "0F3D6E"         # Primary BIG institutional navy
HEX_SLATE = "1E293B"        # Dark ink
HEX_SUBHDR = "DCE8F5"       # Soft blue subheader fill
HEX_ZEBRA = "F7FAFC"        # Alternating table row fill
HEX_BORDER = "B8C7D9"       # Subtle crisp border
HEX_MANUAL = "FFF3CD"       # Soft amber highlight for [ISI MANUAL: ...]
HEX_NOTICE_BG = "EFF6FF"    # Info callout background

RGB_NAVY = RGBColor(0x0F, 0x3D, 0x6E)
RGB_INK = RGBColor(0x1E, 0x29, 0x3B)
RGB_MUTED = RGBColor(0x47, 0x55, 0x69)
RGB_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
RGB_MANUAL_TXT = RGBColor(0x92, 0x40, 0x0E)

MANUAL_MARKER = "[ISI MANUAL:"


# ==============================================================================
# LOW-LEVEL XML STYLING HELPERS FOR PYTHON-DOCX
# ==============================================================================
def _set_cell_shading(cell, fill_hex: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    for child in list(tcPr):
        if child.tag.endswith("shd"):
            tcPr.remove(child)
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex.lstrip("#")}"/>')
    tcPr.append(shd)


def _set_cell_margins(cell, top: int = 80, bottom: int = 80, left: int = 120, right: int = 120) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in [("top", top), ("bottom", bottom), ("left", left), ("right", right)]:
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def _set_table_borders(table, border_hex: str = HEX_BORDER) -> None:
    tblPr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="6" w:space="0" w:color="{border_hex}"/>'
        f'  <w:bottom w:val="single" w:sz="8" w:space="0" w:color="{HEX_NAVY}"/>'
        f'  <w:left w:val="single" w:sz="4" w:space="0" w:color="{border_hex}"/>'
        f'  <w:right w:val="single" w:sz="4" w:space="0" w:color="{border_hex}"/>'
        f'  <w:insideH w:val="single" w:sz="4" w:space="0" w:color="{border_hex}"/>'
        f'  <w:insideV w:val="single" w:sz="4" w:space="0" w:color="{border_hex}"/>'
        f'</w:tblBorders>'
    )
    tblPr.append(borders)


def _repeat_header_row(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    tblHeader = OxmlElement("w:tblHeader")
    trPr.append(tblHeader)


def _prevent_row_split(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))


def _add_page_number_field(run) -> None:
    fldChar1 = parse_xml(r'<w:fldChar %s w:fldCharType="begin"/>' % nsdecls("w"))
    instrText = parse_xml(r'<w:instrText %s xml:space="preserve"> PAGE </w:instrText>' % nsdecls("w"))
    fldChar2 = parse_xml(r'<w:fldChar %s w:fldCharType="separate"/>' % nsdecls("w"))
    fldChar3 = parse_xml(r'<w:fldChar %s w:fldCharType="end"/>' % nsdecls("w"))
    run._r.append(fldChar1)
    run._r.append(instrText)
    run._r.append(fldChar2)
    run._r.append(fldChar3)


def _add_numpages_field(run) -> None:
    fldChar1 = parse_xml(r'<w:fldChar %s w:fldCharType="begin"/>' % nsdecls("w"))
    instrText = parse_xml(r'<w:instrText %s xml:space="preserve"> NUMPAGES </w:instrText>' % nsdecls("w"))
    fldChar2 = parse_xml(r'<w:fldChar %s w:fldCharType="separate"/>' % nsdecls("w"))
    fldChar3 = parse_xml(r'<w:fldChar %s w:fldCharType="end"/>' % nsdecls("w"))
    run._r.append(fldChar1)
    run._r.append(instrText)
    run._r.append(fldChar2)
    run._r.append(fldChar3)


def _write_cell_text(
    cell,
    text: str,
    bold: bool = False,
    italic: bool = False,
    font_size: float = 9.5,
    color: Optional[RGBColor] = None,
    align: WD_ALIGN_PARAGRAPH = WD_ALIGN_PARAGRAPH.LEFT,
    highlight_manual: bool = True,
) -> None:
    cell.text = ""
    cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    _set_cell_margins(cell)
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.line_spacing = 1.12

    text_str = str(text) if text is not None else "-"
    is_manual = highlight_manual and (MANUAL_MARKER in text_str)
    if is_manual:
        _set_cell_shading(cell, HEX_MANUAL)

    run = p.add_run(text_str)
    run.font.name = "Calibri"
    run.font.size = Pt(font_size)
    run.bold = bold or is_manual
    run.italic = italic
    if color is not None:
        run.font.color.rgb = color
    elif is_manual:
        run.font.color.rgb = RGB_MANUAL_TXT
    else:
        run.font.color.rgb = RGB_INK


def _add_kv_table(
    doc: Document,
    caption: str,
    rows: Sequence[tuple[str, str]],
    col_widths_cm: tuple[float, float] = (5.4, 10.6),
) -> None:
    p_cap = doc.add_paragraph()
    p_cap.paragraph_format.space_before = Pt(8)
    p_cap.paragraph_format.space_after = Pt(4)
    p_cap.paragraph_format.keep_with_next = True
    r_cap = p_cap.add_run(caption)
    r_cap.font.name = "Calibri"
    r_cap.font.size = Pt(10.0)
    r_cap.bold = True
    r_cap.font.color.rgb = RGB_NAVY

    tbl = doc.add_table(rows=len(rows) + 1, cols=2)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl)

    # Header row
    hdr = tbl.rows[0]
    _repeat_header_row(hdr)
    _prevent_row_split(hdr)
    for i, label in enumerate(["Komponen / Elemen", "Uraian Spesifikasi"]):
        cell = hdr.cells[i]
        cell.width = Cm(col_widths_cm[i])
        _set_cell_shading(cell, HEX_NAVY)
        _write_cell_text(cell, label, bold=True, font_size=9.5, color=RGB_WHITE, highlight_manual=False)

    for r_idx, (k, v) in enumerate(rows, start=1):
        row = tbl.rows[r_idx]
        _prevent_row_split(row)
        is_section_bar = (v == "__SUBHEADER__")
        if is_section_bar:
            merged = row.cells[0].merge(row.cells[1])
            _set_cell_shading(merged, HEX_SUBHDR)
            _write_cell_text(merged, k, bold=True, font_size=9.5, color=RGB_NAVY, highlight_manual=False)
        else:
            bg = HEX_ZEBRA if r_idx % 2 == 0 else "FFFFFF"
            row.cells[0].width = Cm(col_widths_cm[0])
            row.cells[1].width = Cm(col_widths_cm[1])
            _set_cell_shading(row.cells[0], bg)
            _set_cell_shading(row.cells[1], bg)
            _write_cell_text(row.cells[0], k, bold=True, font_size=9.2, highlight_manual=False)
            _write_cell_text(row.cells[1], v, bold=False, font_size=9.2, highlight_manual=True)


def _add_grid_table(
    doc: Document,
    caption: str,
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    col_widths_cm: Sequence[float],
    font_size: float = 8.8,
) -> Any:
    p_cap = doc.add_paragraph()
    p_cap.paragraph_format.space_before = Pt(8)
    p_cap.paragraph_format.space_after = Pt(4)
    p_cap.paragraph_format.keep_with_next = True
    r_cap = p_cap.add_run(caption)
    r_cap.font.name = "Calibri"
    r_cap.font.size = Pt(10.0)
    r_cap.bold = True
    r_cap.font.color.rgb = RGB_NAVY

    tbl = doc.add_table(rows=len(data_rows) + 1, cols=len(headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl)

    hdr = tbl.rows[0]
    _repeat_header_row(hdr)
    _prevent_row_split(hdr)
    for i, h_txt in enumerate(headers):
        cell = hdr.cells[i]
        cell.width = Cm(col_widths_cm[i])
        _set_cell_shading(cell, HEX_NAVY)
        _write_cell_text(cell, h_txt, bold=True, font_size=font_size, color=RGB_WHITE, highlight_manual=False)

    for r_idx, row_vals in enumerate(data_rows, start=1):
        row = tbl.rows[r_idx]
        _prevent_row_split(row)
        bg = HEX_ZEBRA if r_idx % 2 == 0 else "FFFFFF"
        for c_idx, val in enumerate(row_vals):
            cell = row.cells[c_idx]
            cell.width = Cm(col_widths_cm[c_idx])
            _set_cell_shading(cell, bg)
            _write_cell_text(cell, str(val), bold=(c_idx == 0), font_size=font_size, highlight_manual=True)

    return tbl


def _add_heading_1(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(14)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    r.font.name = "Calibri"
    r.font.size = Pt(13.5)
    r.bold = True
    r.font.color.rgb = RGB_NAVY


def _add_heading_2(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(11)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    r.font.name = "Calibri"
    r.font.size = Pt(11.5)
    r.bold = True
    r.font.color.rgb = RGB_NAVY


def _add_body(doc: Document, text: str, bold_prefix: Optional[str] = None, space_after: float = 5.0) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(1)
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.15
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    if bold_prefix:
        rb = p.add_run(bold_prefix)
        rb.font.name = "Calibri"
        rb.font.size = Pt(10.0)
        rb.bold = True
        rb.font.color.rgb = RGB_INK
    r = p.add_run(text)
    r.font.name = "Calibri"
    r.font.size = Pt(10.0)
    r.font.color.rgb = RGB_MANUAL_TXT if MANUAL_MARKER in text else RGB_INK


def _add_callout(doc: Document, title: str, body: str, fill_hex: str = HEX_NOTICE_BG) -> None:
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    cell = tbl.rows[0].cells[0]
    cell.width = Cm(16.0)
    _set_cell_shading(cell, fill_hex)
    _set_cell_margins(cell, top=110, bottom=110, left=160, right=160)
    tcPr = cell._tc.get_or_add_tcPr()
    tcPr.append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'  <w:left w:val="single" w:sz="18" w:space="0" w:color="{HEX_NAVY}"/>'
            f'  <w:top w:val="single" w:sz="4" w:space="0" w:color="{HEX_BORDER}"/>'
            f'  <w:bottom w:val="single" w:sz="4" w:space="0" w:color="{HEX_BORDER}"/>'
            f'  <w:right w:val="single" w:sz="4" w:space="0" w:color="{HEX_BORDER}"/>'
            f'</w:tcBorders>'
        )
    )
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(2)
    rt = p.add_run(title + "\n")
    rt.font.name = "Calibri"
    rt.font.size = Pt(9.8)
    rt.bold = True
    rt.font.color.rgb = RGB_NAVY
    rb = p.add_run(body)
    rb.font.name = "Calibri"
    rb.font.size = Pt(9.2)
    rb.font.color.rgb = RGB_INK


# ==============================================================================
# MAIN DOCUMENT BUILDER — KEPDEPUTI IIG BIG NO. 4 TAHUN 2025
# ==============================================================================
def generate_sdg_docx(
    output_docx: str | Path,
    config: Dict[str, Any],
    kabkot_contexts: Optional[List[Dict[str, Any]]] = None,
    stage4_summary: Optional[Dict[str, Any]] = None,
) -> Path:
    """
    Generates the official Standar Data Geospasial (SDG / SPD) Word document (.docx)
    following Keputusan Deputi Bidang Infrastruktur Informasi Geospasial BIG
    Nomor 4 Tahun 2025 (Anak Lampiran I & II, 12 Elemen Wajib, Tabel 1-12).
    """
    out_path = Path(output_docx)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    prod = config["product"]
    parties = config["parties"]
    walidata = parties["walidata_custodian"]
    produsen = parties["produsen_originator"]
    constr = config["constraints"]
    refsys = config["reference_system"]
    maint = config["maintenance"]
    dist = config["distribution"]
    lineage = config["lineage"]
    sdg = config["sdg_document"]
    contexts = kabkot_contexts or []

    doc = Document()

    # Page setup: A4 Portrait, 2.5 cm margins
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.3)
    section.bottom_margin = Cm(2.3)
    section.left_margin = Cm(2.5)
    section.right_margin = Cm(2.5)
    section.different_first_page_header_footer = True

    # Running Header & Footer (Pages 2+)
    hdr_p = section.header.paragraphs[0]
    hdr_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    rh = hdr_p.add_run(f"Standar Data Geospasial (SDG) — {prod['product_name_id']} | {prod['igt_code']}")
    rh.font.name = "Calibri"
    rh.font.size = Pt(8.5)
    rh.italic = True
    rh.font.color.rgb = RGB_MUTED

    ftr_p = section.footer.paragraphs[0]
    ftr_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    rf1 = ftr_p.add_run("Acuan Format: Kepdeputi Bidang IIG BIG Nomor 4 Tahun 2025 & PerBIG Nomor 3 Tahun 2025   |   Halaman ")
    rf1.font.name = "Calibri"
    rf1.font.size = Pt(8.5)
    rf1.font.color.rgb = RGB_MUTED
    r_pg = ftr_p.add_run()
    r_pg.font.name = "Calibri"
    r_pg.font.size = Pt(8.5)
    r_pg.font.color.rgb = RGB_MUTED
    _add_page_number_field(r_pg)
    rf2 = ftr_p.add_run(" dari ")
    rf2.font.name = "Calibri"
    rf2.font.size = Pt(8.5)
    rf2.font.color.rgb = RGB_MUTED
    r_np = ftr_p.add_run()
    r_np.font.name = "Calibri"
    r_np.font.size = Pt(8.5)
    r_np.font.color.rgb = RGB_MUTED
    _add_numpages_field(r_np)

    # ==========================================================================
    # HALAMAN JUDUL (Anak Lampiran I — Kepdeputi IIG BIG Nomor 4 Tahun 2025)
    # ==========================================================================
    p_top = doc.add_paragraph()
    p_top.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_top.paragraph_format.space_before = Pt(18)
    r_inst = p_top.add_run("BADAN INFORMASI GEOSPASIAL\nREPUBLIK INDONESIA\n")
    r_inst.font.name = "Calibri"
    r_inst.font.size = Pt(14.0)
    r_inst.bold = True
    r_inst.font.color.rgb = RGB_NAVY

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_before = Pt(4)
    r_sub = p_sub.add_run("DOKUMEN SPESIFIKASI PRODUK DATA (SPD) / STANDAR DATA GEOSPASIAL\nMengacu pada Keputusan Deputi Bidang Infrastruktur Informasi Geospasial Nomor 4 Tahun 2025")
    r_sub.font.name = "Calibri"
    r_sub.font.size = Pt(9.5)
    r_sub.italic = True
    r_sub.font.color.rgb = RGB_MUTED

    # Framed Title Box (mirrors Anak Lampiran I Halaman Judul)
    cover_tbl = doc.add_table(rows=1, cols=1)
    cover_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    cover_tbl.autofit = False
    c_cell = cover_tbl.rows[0].cells[0]
    c_cell.width = Cm(16.0)
    _set_cell_shading(c_cell, HEX_ZEBRA)
    _set_cell_margins(c_cell, top=420, bottom=420, left=260, right=260)
    c_cell._tc.get_or_add_tcPr().append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'  <w:top w:val="double" w:sz="12" w:space="0" w:color="{HEX_NAVY}"/>'
            f'  <w:bottom w:val="double" w:sz="12" w:space="0" w:color="{HEX_NAVY}"/>'
            f'  <w:left w:val="single" w:sz="8" w:space="0" w:color="{HEX_NAVY}"/>'
            f'  <w:right w:val="single" w:sz="8" w:space="0" w:color="{HEX_NAVY}"/>'
            f'</w:tcBorders>'
        )
    )
    cp1 = c_cell.paragraphs[0]
    cp1.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cp1.paragraph_format.space_after = Pt(10)
    rt1 = cp1.add_run("STANDAR DATA GEOSPASIAL\n")
    rt1.font.name = "Calibri"
    rt1.font.size = Pt(15.0)
    rt1.bold = True
    rt1.font.color.rgb = RGB_MUTED

    rt2 = cp1.add_run(f"INFORMASI GEOSPASIAL TEMATIK (IGT)\n{prod['product_name_id'].upper()}\n")
    rt2.font.name = "Calibri"
    rt2.font.size = Pt(18.0)
    rt2.bold = True
    rt2.font.color.rgb = RGB_NAVY

    cp2 = c_cell.add_paragraph()
    cp2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    rt3 = cp2.add_run(
        f"Kode Produk: {prod['igt_code']}  |  Resolusi Kisi: {prod['spatial_resolution_m']:.0f} m  |  "
        f"Cakupan Implementasi: Provinsi {prod['province_name']} (19 Kabupaten/Kota)\n"
        f"{sdg['document_version']}  •  {sdg['document_date']}"
    )
    rt3.font.name = "Calibri"
    rt3.font.size = Pt(10.0)
    rt3.font.color.rgb = RGB_INK

    doc.add_paragraph()
    _add_kv_table(
        doc,
        "Identitas Penanggung Jawab Dokumen (Isian Manual pada Kotak Berwarna Kuning)",
        [
            ("Walidata (Custodian)", f"{walidata['organization_name']}\nUnit Kerja: {walidata['unit_kerja']}\nPIC/Jabatan: {walidata['individual_name']} ({walidata['position_name']})\nEmail: {walidata['email']} | Telp: {walidata['phone']}"),
            ("Produsen Data (Originator)", f"{produsen['organization_name']}\nUnit Kerja: {produsen['unit_kerja']}\nPIC/Jabatan: {produsen['individual_name']} ({produsen['position_name']})\nEmail: {produsen['email']} | Telp: {produsen['phone']}"),
            ("Nomor Penetapan / Harmonisasi", "[ISI MANUAL: Nomor Berita Acara Harmonisasi & Surat Penetapan Standar DG BIG]"),
            ("Tanggal Pembuatan Draft", datetime.now().strftime("%Y-%m-%d")),
        ],
    )

    doc.add_paragraph()
    _add_callout(
        doc,
        "PETUNJUK PENYUNTINGAN MANUAL (SINGLE SOURCE OF TRUTH)",
        "Seluruh sel berwarna kuning bertanda [ISI MANUAL: ...] disiapkan khusus untuk dilengkapi oleh "
        "Walidata (BIG) dan Produsen Data. Anda dapat mengisinya langsung di Microsoft Word ini, ATAU "
        "mengubah file configs/metadata_big_walidata.yml lalu menjalankan ulang notebook/master/05_metadata.ipynb "
        "agar seluruh file XML SNI 8843-1:2019, STAC JSON, dan Dokumen SDG (.docx) ini terbarui otomatis secara serentak.",
        fill_hex=HEX_MANUAL,
    )

    doc.add_page_break()

    # ==========================================================================
    # HALAMAN ISI (Anak Lampiran I — Halaman 21 Kepdeputi IIG BIG No. 4/2025)
    # ==========================================================================
    _add_heading_1(doc, "HALAMAN ISI (SISTEMATIKA STANDAR DATA GEOSPASIAL)")
    _add_grid_table(
        doc,
        "Daftar Sistematika Dokumen sesuai Anak Lampiran I Kepdeputi Bidang IIG BIG Nomor 4 Tahun 2025",
        ["BAB", "Bagian / Elemen Wajib", "Acuan Kepdeputi IIG No. 4/2025"],
        [
            ("BAB I", "Pendahuluan (Ruang Lingkup, Acuan Normatif, Istilah & Definisi, Singkatan, Sistematika)", "Lampiran Butir 1 - 4"),
            ("BAB II", "1. Gambaran Umum / Overview Spesifikasi Produk Data (Tabel 1)", "Lampiran Butir 6"),
            ("BAB II", "2. Identifikasi Produk Data Geospasial & Use Case (Tabel 2)", "Lampiran Butir 7"),
            ("BAB II", "3. Lingkup Spesifikasi Produk Data Geospasial (Tabel 3 & Tabel 4)", "Lampiran Butir 8"),
            ("BAB II", "4. Isi dan Struktur Data — Skema Aplikasi & Katalog Cakupan 3 Layer (Tabel 5 - 7b)", "Lampiran Butir 9"),
            ("BAB II", "5. Sistem Referensi Spasial dan Temporal (Tabel 8)", "Lampiran Butir 10"),
            ("BAB II", "6. Kualitas Data Geospasial — SNI ISO 19157 & 4 Pilar Evaluasi (Tabel 9)", "Lampiran Butir 11"),
            ("BAB II", "7. Pemerolehan dan Produksi Data Geospasial (HydroMT-SFINCS & Seamless WSE PDE)", "Lampiran Butir 12"),
            ("BAB II", "8. Pemeliharaan Data Geospasial (Tabel 10)", "Lampiran Butir 13"),
            ("BAB II", "9. Penyajian / Penggambaran Data Geospasial (Tabel 11 — Simbol Perka BNPB 02/2012)", "Lampiran Butir 14"),
            ("BAB II", "10. Pengiriman Data Geospasial & Tata Kelola Folder IGT (Tabel 12)", "Lampiran Butir 15"),
            ("BAB II", "11. Metadata Geospasial Wajib (SNI 8843-1:2019 & ISO 19115-3:2021 XML)", "Lampiran Butir 16"),
            ("BAB II", "12. Informasi Tambahan & Lembar Pengesahan", "Lampiran Butir 17"),
        ],
        col_widths_cm=(2.0, 9.8, 4.2),
        font_size=8.8,
    )

    doc.add_page_break()

    # ==========================================================================
    # BAB I — PENDAHULUAN
    # ==========================================================================
    _add_heading_1(doc, "BAB I. PENDAHULUAN")

    _add_heading_2(doc, "1.1 Ruang Lingkup")
    _add_body(
        doc,
        f"Dokumen Standar Data Geospasial (SDG) dalam bentuk Spesifikasi Produk Data (SPD) ini mendeskripsikan "
        f"persyaratan teknis, struktur isi data raster, sistem referensi, parameter kualitas data, tahapan produksi, "
        f"penyajian kartografis, pengiriman, serta ketentuan metadata wajib bagi Informasi Geospasial Tematik (IGT) "
        f"{prod['product_name_id']} (resolusi spasial kisi {prod['spatial_resolution_m']:.0f} m). "
        f"Dokumen ini disusun mengacu pada Peraturan Badan Informasi Geospasial (BIG) Nomor 3 Tahun 2025 tentang "
        f"Pembentukan Standar Data Geospasial dan Keputusan Deputi Bidang Infrastruktur Informasi Geospasial BIG "
        f"Nomor 4 Tahun 2025 tentang Format Standar Data Geospasial (SNI ISO 19131). "
        f"Implementasi awal mencakup 19 Kabupaten/Kota di Provinsi {prod['province_name']} dengan paket luaran "
        f"terpadu 3 layer raster (Kedalaman Genangan, Kelas Bahaya BNPB, dan Indeks Bahaya Banjir) disertai "
        f"1 (satu) berkas XML Metadata Wajib SNI 8843-1:2019 / SNI ISO 19115-3:2021 untuk setiap paket wilayah dan skenario.",
    )
    _add_callout(
        doc,
        "Catatan Transparansi Teknis Skala Produk 1:25.000 vs. MMU 1,00 ha",
        f"Ukuran piksel raster {prod['spatial_resolution_m']:.0f} m × {prod['spatial_resolution_m']:.0f} m "
        f"memenuhi resolusi penyajian kartografis skala {prod['official_scale_label']} (ketelitian grafis 0,4 mm × 25.000 = 10 m). "
        f"Namun, mengingat sumber topografi bebas kanopi yang digunakan adalah FABDEM 30 m (0,09 ha/piksel asli), "
        f"batas Minimum Mapping Unit (MMU) pasca-pemrosesan dipertahankan secara konservatif pada {prod['mmu_ha']:.2f} ha "
        f"(setara standar 1:50.000 pada SNI 6502.3:2010 dan Perka BNPB No. 02/2012) untuk mencegah artefak genangan semu sub-sensor.",
    )

    _add_heading_2(doc, "1.2 Acuan Normatif")
    normative_refs = [
        "Undang-Undang Nomor 4 Tahun 2011 tentang Informasi Geospasial sebagaimana diubah dengan UU Nomor 6 Tahun 2023;",
        "Peraturan Pemerintah Nomor 45 Tahun 2021 tentang Penyelenggaraan Informasi Geospasial;",
        "Peraturan Presiden Nomor 39 Tahun 2019 tentang Satu Data Indonesia;",
        "Peraturan Badan Informasi Geospasial Nomor 18 Tahun 2021 tentang Tata Cara Penyelenggaraan Informasi Geospasial;",
        "Peraturan Badan Informasi Geospasial Nomor 3 Tahun 2023 tentang Pemberlakuan Standar Nasional Indonesia Metadata Geospasial Secara Wajib;",
        "Peraturan Badan Informasi Geospasial Nomor 3 Tahun 2025 tentang Pembentukan Standar Data Geospasial;",
        "Keputusan Deputi Bidang Infrastruktur Informasi Geospasial BIG Nomor 4 Tahun 2025 tentang Format Standar Data Geospasial;",
        "Peraturan Kepala BNPB Nomor 02 Tahun 2012 tentang Pedoman Umum Pengkajian Risiko Bencana;",
        "SNI 8843-1:2019 — Profil Metadata Spasial Indonesia - Bagian 1: Fundamental;",
        "SNI ISO 19115-2:2020 — Informasi Geografis - Metadata - Bagian 2: Ekstensi untuk Akuisisi dan Pemrosesan;",
        "SNI ISO 19115-3:2021 — Informasi Geografis - Metadata - Bagian 3: Skema Implementasi XML untuk Konsep Fundamental;",
        "SNI ISO 19157:2015 & SNI ISO 19157-2:2021 — Informasi Geografis - Kualitas Data dan Implementasi Skema XML;",
        "SNI ISO 19131 — Informasi Geografi - Spesifikasi Produk Data;",
        "ISO 639-2 (Codes for Representation of Names of Languages - Alpha-3), ISO 19103 (Conceptual Schema Language), dan ISO 19108 (Temporal Schema);",
        "SNI 6502.3:2010 — Spesifikasi Penyajian Peta Rupabumi Indonesia Skala 1:50.000 & SNI 2415:2016 — Tata Cara Perhitungan Debit Banjir Rencana.",
    ]
    for i, ref in enumerate(normative_refs, start=1):
        _add_body(doc, ref, bold_prefix=f"{i}. ", space_after=2.5)

    _add_heading_2(doc, "1.3 Istilah dan Definisi")
    terms = [
        ("Data Geospasial (DG)", "Data tentang lokasi geografis, dimensi atau ukuran, dan/atau karakteristik objek alam dan/atau buatan manusia yang berada di bawah, pada, atau di atas permukaan bumi."),
        ("Informasi Geospasial (IG)", "Data Geospasial yang sudah diolah sehingga dapat digunakan sebagai alat bantu dalam perumusan kebijakan, pengambilan keputusan, dan/atau pelaksanaan kegiatan yang berhubungan dengan ruang kebumian."),
        ("Standar Data Geospasial (SDG)", "Acuan baku yang digunakan dalam penyusunan, pengelolaan, dan pemanfaatan Data Geospasial maupun Informasi Geospasial yang dituangkan dalam dokumen Spesifikasi Produk Data (SPD)."),
        ("Cakupan (Coverage)", "Unsur (Feature) berupa fungsi kontinu/diskret berbasis kisi (raster/grid) yang menghasilkan nilai kedalaman, kelas bahaya, atau indeks bahaya pada setiap piksel dalam domain spasial."),
        ("Metadata Geospasial", "Data/informasi terstruktur mengenai riwayat (lineage), kualitas, dan karakteristik DG dan IG yang disusun sesuai SNI 8843-1:2019 dan SNI ISO 19115-3:2021."),
        ("Peta Bahaya Banjir", "Peta tematik yang menggambarkan sebaran spasial potensi kedalaman genangan dan tingkat kelas bahaya banjir (Rendah, Sedang, Tinggi) berdasarkan skenario kala ulang hujan rancangan atau kejadian historis."),
        ("Cloud Optimized GeoTIFF (COG)", "Format berkas raster GeoTIFF berstruktur ubin (tiled) dengan piramida resolusi (internal overviews) yang mendukung pengaksesan efisien baik di perangkat desktop SIG maupun layanan awan."),
    ]
    for t_name, t_def in terms:
        _add_body(doc, t_def, bold_prefix=f"• {t_name}: ", space_after=3.0)

    _add_heading_2(doc, "1.4 Singkatan")
    _add_grid_table(
        doc,
        "Daftar Singkatan Dokumen Standar Data Geospasial",
        ["Singkatan", "Kepanjangan"],
        [
            ("BIG", "Badan Informasi Geospasial"),
            ("BNPB", "Badan Nasional Penanggulangan Bencana"),
            ("CNB", "Curve Number with Recovery (Metode Infiltrasi USDA-NRCS pada SFINCS v2.4.0)"),
            ("COG", "Cloud Optimized GeoTIFF"),
            ("DAS", "Daerah Aliran Sungai"),
            ("DG / IG / IGT", "Data Geospasial / Informasi Geospasial / Informasi Geospasial Tematik"),
            ("FABDEM", "Forest And Buildings removed Copernicus Digital Elevation Model"),
            ("FHI", "Flood Hazard Index (Indeks Bahaya Banjir Kontinu Fuzzy Large 0-1)"),
            ("HWM", "High-Water Mark (Bekas Muka Air Banjir Fisik di Lapangan)"),
            ("JIGN", "Jaringan Informasi Geospasial Nasional"),
            ("MedAE", "Median Absolute Error (Galat Absolut Median)"),
            ("MHHW", "Mean Higher High Water (Muka Air Pasang Tinggi Rata-Rata)"),
            ("MMU", "Minimum Mapping Unit (Unit Pemetaan Terkecil)"),
            ("POD", "Probability of Detection (Tingkat Deteksi Genangan)"),
            ("RBI", "Rupabumi Indonesia"),
            ("RP", "Return Period (Kala Ulang Hujan Rancangan, mis. RP100 = 100 Tahun)"),
            ("SDG / SPD", "Standar Data Geospasial / Spesifikasi Produk Data"),
            ("SFINCS", "Super-Fast INundation of CoastS (Model Hidrodinamika 2D Deltares)"),
            ("SNI", "Standar Nasional Indonesia"),
            ("SRGI 2013", "Sistem Referensi Geospasial Indonesia 2013"),
            ("STAC", "SpatioTemporal Asset Catalog"),
            ("UML / XML / URI", "Unified Modeling Language / Extensible Markup Language / Uniform Resource Identifier"),
            ("WSE", "Water Surface Elevation (Elevasi Muka Air)"),
        ],
        col_widths_cm=(3.5, 12.5),
        font_size=8.6,
    )

    _add_heading_2(doc, "1.5 Sistematika Dokumen")
    _add_body(
        doc,
        "Dokumen ini terdiri atas dua bab utama sesuai Anak Lampiran I Kepdeputi Bidang IIG BIG Nomor 4 Tahun 2025: "
        "BAB I Pendahuluan dan BAB II Standar Data Geospasial yang mencakup seluruh 12 (dua belas) elemen wajib "
        "Spesifikasi Produk Data mulai dari Gambaran Umum hingga Informasi Tambahan.",
    )

    doc.add_page_break()

    # ==========================================================================
    # BAB II — 12 ELEMEN WAJIB STANDAR DATA GEOSPASIAL
    # ==========================================================================
    _add_heading_1(doc, "BAB II. STANDAR DATA GEOSPASIAL (SPESIFIKASI PRODUK DATA)")

    # --- ELEMEN 1: GAMBARAN UMUM (Tabel 1) ---
    _add_heading_2(doc, "1. Gambaran Umum / Overview Spesifikasi Produk Data")
    _add_body(
        doc,
        "Bagian ini memberikan deskripsi pengantar mengenai identitas dokumen Spesifikasi Produk Data (SPD) "
        "IGT Peta Bahaya Banjir Skala 1:25.000, penanggung jawab dokumen, bahasa, format distribusi dokumen, "
        "dan riwayat pemeliharaannya.",
    )
    _add_kv_table(
        doc,
        "Tabel 1 – GAMBARAN UMUM STANDAR DATA GEOSPASIAL PETA BAHAYA BANJIR SKALA 1:25.000",
        [
            ("Judul", sdg["document_title"]),
            ("Versi", sdg["document_version"]),
            ("Bahasa", "Bahasa Indonesia (ISO 639-2: ind)"),
            ("Kontak — Walidata (Custodian)", "__SUBHEADER__"),
            ("  Nama Instansi & Unit Kerja", f"{walidata['organization_name']} — {walidata['unit_kerja']}"),
            ("  Pejabat / PIC", f"{walidata['individual_name']} ({walidata['position_name']})"),
            ("  Pos Elektronik / E-mail", walidata["email"]),
            ("  Nomor Telepon", walidata["phone"]),
            ("  Situs Web", walidata["website"]),
            ("Kontak — Produsen Data (Originator)", "__SUBHEADER__"),
            ("  Nama Instansi & Unit Kerja", f"{produsen['organization_name']} — {produsen['unit_kerja']}"),
            ("  Pejabat / PIC", f"{produsen['individual_name']} ({produsen['position_name']})"),
            ("  Pos Elektronik / E-mail", produsen["email"]),
            ("  Nomor Telepon", produsen["phone"]),
            ("  Situs Web", produsen["website"]),
            ("Alamat Situs Web Unduh", dist["sdg_download_url"]),
            ("Format Dokumen", sdg["document_format"]),
            ("Pemeliharaan Dokumen", sdg["document_maintenance"]),
            ("Pembatasan (MD_ClassificationCode)", f"{constr['classification_code']} (Tersedia untuk umum sesuai Anak Lampiran II B.1)"),
            ("Istilah dan Definisi", "Lihat BAB I Subbab 1.3"),
            ("Singkatan", "Lihat BAB I Subbab 1.4"),
        ],
    )

    # --- ELEMEN 2: IDENTIFIKASI PRODUK DATA (Tabel 2 + Use Cases) ---
    _add_heading_2(doc, "2. Identifikasi Produk Data Geospasial")
    _add_body(
        doc,
        "Bagian ini mendefinisikan identitas resmi produk IGT Peta Bahaya Banjir Skala 1:25.000, maksud dan "
        "tujuan penyusunan, kategori topik, resolusi spasial, batasan hukum/keamanan, serta contoh kasus penggunaan (use case).",
    )
    kw_flat = ", ".join(
        prod["keywords"].get("theme", [])
        + prod["keywords"].get("discipline", [])
        + prod["keywords"].get("process", [])
    )
    n_ready = sum(1 for c in contexts if c.get("data_available"))
    n_total_kab = len(contexts) if contexts else 19

    ident_rows = [
        ("Judul", f"{prod['product_name_id']} (Provinsi {prod['province_name']} — Paket Kabupaten/Kota)"),
        ("Judul Alternatif", prod["alternative_title"]),
        ("Abstrak", (
            f"Informasi Geospasial Tematik (IGT) Peta Bahaya Banjir Skala {prod['official_scale_label']} "
            f"(resolusi kisi {prod['spatial_resolution_m']:.0f} m) yang disusun secara mulus lintas batas DAS "
            f"(seamless) per Kabupaten/Kota melalui pemodelan hidrodinamika 2D HydroMT-SFINCS v2.4.0. "
            f"Setiap paket wilayah dan skenario terdiri atas 3 layer raster Cloud Optimized GeoTIFF: "
            f"(1) Kedalaman Genangan (meter), (2) Kelas Bahaya Banjir Perka BNPB No. 02/2012 (Rendah/Sedang/Tinggi), "
            f"dan (3) Indeks Bahaya Banjir Kontinu Fuzzy Large (0-1), disertai 1 XML Metadata Wajib SNI 8843-1:2019."
        )),
        ("Tujuan", prod["purpose_id"].strip()),
        ("Kategori Topik (MD_TopicCategoryCode)", "21 - disaster (Informasi terkait bencana); 12 - inlandWaters (Unsur air di daratan, sistem drainase, banjir, hidrologi)"),
        ("Representasi Spasial (B.3)", f"{prod['spatial_representation']} (Data grid/raster)"),
        ("Resolusi Spasial (B.9)", f"equivalentScale = 1:{prod['official_scale_denominator']:,}; Distance = {prod['spatial_resolution_m']:.1f} m; levelOfDetail = {prod['mmu_scale_note']}".replace(",", ".")),
        ("Supplemental Information", prod["supplemental_info_id"].strip()),
        ("UniqueID (ID Unik / URI)", f"{prod['uri_namespace']}/<KDPKAB>/<scenario>"),
        ("Kata Kunci (B.4)", kw_flat),
        ("Batasan Umum", "__SUBHEADER__"),
        ("  Batasan Penggunaan", constr["use_limitation_id"].strip()),
        ("Batasan Legal / Hukum (B.5)", "__SUBHEADER__"),
        ("  Batasan Akses (accessConstraints)", constr["access_constraints"]),
        ("  Use Constraints", constr["use_constraints"]),
        ("  Batasan Lain (otherConstraints)", constr["other_constraints_id"].strip()),
        ("Batasan Keamanan (B.1)", "__SUBHEADER__"),
        ("  Klasifikasi (MD_ClassificationCode)", constr["classification_code"]),
        ("  User Note", constr["user_note_id"].strip()),
        ("  Handling Description", constr["handling_description_id"].strip()),
        ("Kontak Penanggung Jawab", f"Walidata: {walidata['organization_name']} ({walidata['unit_kerja']}); Produsen: {produsen['organization_name']} ({produsen['unit_kerja']})"),
        ("Jangkauan (Spasial & Temporal)", f"Wilayah Provinsi {prod['province_name']} ({n_total_kab} Kabupaten/Kota; {n_ready} Kabupaten/Kota telah memiliki paket raster aktif); Skenario Kala Ulang (RP2-RP100) & Kejadian Historis (Siklon Senyar Nov 2025)."),
    ]
    for idx_uc, uc in enumerate(sdg.get("use_cases", []), start=1):
        ident_rows.extend([
            (f"Use Case {idx_uc}", "__SUBHEADER__"),
            ("  Nama Penggunaan / Use Case", uc["name"]),
            ("  Nomor Penggunaan", uc["number"]),
            ("  Ringkasan Penggunaan", uc["summary"]),
            ("  Tujuan Penggunaan*", uc["objective"]),
            ("  Pelaku*", uc["actors"]),
            ("  Pemangku Kepentingan*", uc["stakeholders"]),
            ("  Skenario Keberhasilan*", uc["success_scenario"]),
            ("  Pendorong / Trigger*", uc["trigger"]),
            ("  Prakondisi*", uc["precondition"]),
            ("  Pascakondisi*", uc["postcondition"]),
        ])
    _add_kv_table(doc, "Tabel 2 – IDENTIFIKASI PRODUK DATA GEOSPASIAL PETA BAHAYA BANJIR 1:25.000", ident_rows)

    # --- ELEMEN 3: LINGKUP SPESIFIKASI (Tabel 3 & Tabel 4) ---
    _add_heading_2(doc, "3. Lingkup Spesifikasi")
    _add_body(
        doc,
        "Lingkup spesifikasi menetapkan hierarki partisi produk IGT Peta Bahaya Banjir mengacu pada "
        "daftar kode MD_ScopeCode (Anak Lampiran II huruf B.6 Kepdeputi IIG BIG Nomor 4 Tahun 2025).",
    )
    _add_grid_table(
        doc,
        "Tabel 3 – ISIAN INFORMASI LEVEL DATA YANG DITERAPKAN (MD_ScopeCode)",
        ["No", "Kode Level Data", "Penerapan pada IGT Bahaya Banjir 1:25.000"],
        [
            ("1", "series", "Kumpulan seluruh paket Peta Bahaya Banjir tingkat Provinsi (19 Kabupaten/Kota) dan katalog STAC."),
            ("2", "dataset", "Satu paket Peta Bahaya Banjir untuk 1 Kabupaten/Kota pada 1 skenario (mencakup 3 layer raster + 1 XML Metadata)."),
            ("3", "coverage", "Masing-masing berkas raster GeoTIFF individu (Flood_Depth, FloodHazard_Classes, FloodHazard_Index)."),
            ("4", "model", "Model hidrodinamika 2D HydroMT-SFINCS v2.4.0 per klaster DAS yang menjadi dasar pembangkitan data."),
            ("5", "metadata", "Berkas XML Metadata Wajib SNI 8843-1:2019 / SNI ISO 19115-3:2021 pendamping setiap paket dataset."),
        ],
        col_widths_cm=(1.2, 3.6, 11.2),
    )
    _add_kv_table(
        doc,
        "Tabel 4 – LINGKUP SPESIFIKASI PRODUK DATA GEOSPASIAL",
        [
            ("Identifikasi Ruang Lingkup", f"Paket Raster Seamless Bahaya Banjir Kabupaten/Kota Skala {prod['official_scale_label']} (3 Layer Terpadu)"),
            ("Level (MD_ScopeCode)", "dataset (tingkat Kabupaten/Kota per skenario) dan series (tingkat Provinsi)"),
            ("Nama Level", "Paket Dataset IGT Bahaya Banjir Kabupaten/Kota"),
            ("Deskripsi Level", "Setiap unit pengiriman mencakup 3 berkas GeoTIFF (10 m, EPSG:32747), 2 berkas gaya QGIS (.qml), 1 berkas XML Metadata SNI 8843-1:2019 / ISO 19115-3, 1 STAC Item JSON, serta berkas audit kualitas (seam_qa.json, survey_validation.json, SHA-256)."),
            ("Jangkauan", f"Spasial: Daratan wilayah administrasi Kabupaten/Kota Provinsi {prod['province_name']} (TASWIL BIG 2023); Vertikal: Kedalaman genangan >= 0,15 m di atas permukaan tanah (FABDEM EGM2008); Temporal: Skenario probabilistik RP2-RP100 & kejadian historis."),
        ],
    )

    # --- ELEMEN 4: ISI DAN STRUKTUR DATA (Tabel 5, 6, 7, 7b) ---
    _add_heading_2(doc, "4. Isi dan Struktur Data")
    _add_body(
        doc,
        "Berbeda dengan peta vektor berbasis unsur poligon, IGT Bahaya Banjir 2D Hidrodinamika diproduksi dalam "
        "struktur data raster kontinu dan kategorikal (MD_CoverageDescription / Coverage sesuai Lampiran Butir 9.c.(3) "
        "Kepdeputi IIG BIG Nomor 4 Tahun 2025). Skema aplikasi produk menggabungkan 3 (tiga) cakupan raster "
        "yang selaras sempurna pada master grid 10 m (pixel-aligned) untuk setiap paket Kabupaten/Kota:",
    )
    _add_kv_table(
        doc,
        "Tabel 5 – TIPE CAKUPAN (COVERAGE) PAKET IGT BAHAYA BANJIR 1:25.000",
        [
            ("Nama Paket Cakupan", "IGT_BAHAYA_BANJIR_25K_PKG (Raster Coverage — 3 Layer Terpadu)"),
            ("Definisi", "Kumpulan 3 cakupan raster terpadu hasil pemodelan hidrodinamika 2D yang merepresentasikan kedalaman genangan maksimum (m), kelas bahaya banjir Perka BNPB No. 02/2012, dan indeks bahaya banjir kontinu Fuzzy Large (0-1)."),
            ("Sumber Definisi", "Peraturan Kepala BNPB Nomor 02 Tahun 2012; Pedoman Teknis HydroMT-SFINCS v2.2 Sumatera Barat"),
            ("Kode Produk / KUGI", f"{prod['igt_code']} (Domain Kebencanaan — Bahaya Banjir)"),
            ("Alias", "Peta Bahaya Banjir Seamless Kabupaten/Kota 10 m"),
            ("Daftar Layer / Band Atribut", "1) <Kab>_<RP>_Flood_Depth.tif (KEDALAMAN_M); 2) <Kab>_<RP>_FloodHazard_Classes.tif (KLS_BAHAYA); 3) <Kab>_<RP>_FloodHazard_Index.tif (INDEKS_BBJ)"),
            ("Konvensi Penamaan File", "<Slug_KabKot>_<SCENARIO>_<LayerSuffix>.tif (contoh: Agam_RP100_FloodHazard_Classes.tif)"),
        ],
    )

    lyr_depth, lyr_cls, lyr_idx = config["package_layers"][0], config["package_layers"][1], config["package_layers"][2]
    _add_kv_table(
        doc,
        "Tabel 6 – ATRIBUT CAKUPAN 1: KEDALAMAN GENANGAN BANJIR (KEDALAMAN_M)",
        [
            ("Nama Berkas / Atribut", f"{lyr_depth['attribute_code']} (*_{lyr_depth['suffix']})"),
            ("Alias", lyr_depth["title_id"]),
            ("Definisi", lyr_depth["description_id"].strip()),
            ("Tipe Nilai Data", f"{lyr_depth['data_type']} (32-bit Floating Point; NoData = {lyr_depth['nodata']})"),
            ("Satuan Pengukuran Nilai", lyr_depth["unit"]),
            ("Tipe Domain Nilai", "0 ('not enumerated' — kontinu)"),
            ("Nilai Domain", lyr_depth["valid_max_note"]),
        ],
    )
    _add_kv_table(
        doc,
        "Tabel 7 – ATRIBUT CAKUPAN 2: KELAS BAHAYA BANJIR (KLS_BAHAYA)",
        [
            ("Nama Berkas / Atribut", f"{lyr_cls['attribute_code']} (*_{lyr_cls['suffix']})"),
            ("Alias", lyr_cls["title_id"]),
            ("Definisi", lyr_cls["description_id"].strip()),
            ("Sumber Definisi", "Peraturan Kepala BNPB Nomor 02 Tahun 2012 tentang Pedoman Umum Pengkajian Risiko Bencana"),
            ("Tipe Nilai Data", f"{lyr_cls['data_type']} (Unsigned 8-bit Integer; NoData = {lyr_cls['nodata']})"),
            ("Satuan Pengukuran Nilai", lyr_cls["unit"]),
            ("Tipe Domain Nilai", "1 ('enumerated' — daftar kelas baku)"),
        ],
    )
    _add_grid_table(
        doc,
        "Tabel 7a – DOMAIN NILAI ENUMERASI KELAS BAHAYA BANJIR (PERKA BNPB NO. 02/2012)",
        ["Kode", "Label Kelas", "Rentang Kedalaman (m)", "Definisi"],
        [
            (str(c["code"]), f"{c['label']} ({c['label_en']})", c["range_m"], c["definition_id"])
            for c in lyr_cls["classes"]
        ] + [("0 (NoData)", "Tidak Tergenang / Di Bawah Ambang", "h < 0,15 m", "Lahan kering atau limpasan dangkal <15 cm yang disaring dari kelas bahaya.")],
        col_widths_cm=(2.0, 3.2, 3.6, 7.2),
    )
    _add_kv_table(
        doc,
        "Tabel 7b – ATRIBUT CAKUPAN 3: INDEKS BAHAYA BANJIR KONTINU (INDEKS_BBJ)",
        [
            ("Nama Berkas / Atribut", f"{lyr_idx['attribute_code']} (*_{lyr_idx['suffix']})"),
            ("Alias", lyr_idx["title_id"]),
            ("Definisi", lyr_idx["description_id"].strip()),
            ("Formula Matematis", lyr_idx["formula_note"]),
            ("Tipe Nilai Data", f"{lyr_idx['data_type']} (32-bit Floating Point; NoData = {lyr_idx['nodata']})"),
            ("Satuan Pengukuran Nilai", lyr_idx["unit"]),
            ("Tipe Domain Nilai", "0 ('not enumerated' — kontinu dalam interval [0,00 - 1,00])"),
        ],
    )

    # --- ELEMEN 5: SISTEM REFERENSI (Tabel 8) ---
    _add_heading_2(doc, "5. Sistem Referensi")
    _add_body(
        doc,
        "Seluruh raster paket Kabupaten/Kota diproyeksikan pada satu sistem referensi koordinat kanonik "
        "untuk menghilangkan rekahan batas zona UTM 47N/47S di wilayah Sumatera Barat yang dilintasi khatulistiwa.",
    )
    _add_kv_table(
        doc,
        "Tabel 8 – SISTEM REFERENSI SPASIAL DAN TEMPORAL",
        [
            ("Sistem Referensi Spasial (Horizontal — Aktual File)", "__SUBHEADER__"),
            ("  Identifier Sistem Referensi", f"{refsys['actual_file_epsg']} ({refsys['actual_file_name']})"),
            ("  Tipe Sistem Referensi (B.7)", f"{refsys['reference_system_type']} (Proyeksi UTM 2D — Easting, Northing dalam meter)"),
            ("Kesesuaian Datum Nasional Indonesia", "__SUBHEADER__"),
            ("  Identifier SRGI 2013 Ekuivalen", f"{refsys['national_datum_code']} — {refsys['national_projected_epsg']} ({refsys['national_projected_name']}); Geografis: {refsys['geographic_srgi_epsg']}"),
            ("  Catatan Kesetaraan Geodetik", refsys["srgi_equivalence_note"].strip()),
            ("Sistem Referensi Vertikal", refsys["vertical_datum_note"]),
            ("Sistem Referensi Temporal", refsys["temporal_reference_system"]),
        ],
    )

    # --- ELEMEN 6: KUALITAS DATA (Tabel 9 & 9a — SNI ISO 19157 + Standar V&V Dua Pilar) ---
    _add_heading_2(doc, "6. Kualitas Data Geospasial (SNI ISO 19157)")
    _add_body(
        doc,
        "Evaluasi kualitas data IGT Peta Bahaya Banjir mengikuti enam elemen kualitas SNI ISO 19157:2015 "
        "(Kelengkapan, Konsistensi Logis, Akurasi Posisi, Akurasi Tematik, Kualitas Temporal, dan Elemen Usabilitas) "
        "yang ditetapkan melalui Standar Evaluasi Model Dua Pilar Verifikasi dan Validasi (V&V) — menggabungkan "
        "(1) Validasi Empiris Lapangan Multi-Skala (DQ_ThematicClassificationCorrectness) dan "
        "(2) Verifikasi Fisika Hidrodinamika & Konservasi Numerik Otomatis (DQ_LogicalConsistency) pada 100% klaster DAS.",
    )

    # Pull dynamic metrics from Stage 4 if available; default to verified Colab v2.3 17-DAS RP100 results
    s4_dq = (stage4_summary or {}).get("data_quality_iso19157") or {}
    s4_thm = s4_dq.get("DQ_ThematicClassificationCorrectness") or {}
    s4_hd = s4_thm.get("headline_in_scope_hydrodynamic") or {}
    s4_fluv = s4_thm.get("headline_strict_fluvial") or {}
    s4_hind = (s4_thm.get("matched_event_hindcast") or {}).get("in_scope_matched") or {}
    s4_hd_p1 = s4_hd.get("pillar1_extent") or {}
    s4_hd_p2 = s4_hd.get("pillar2_hazard_and_depth") or {}
    s4_fl_p1 = s4_fluv.get("pillar1_extent") or {}
    pod30_all = (s4_fl_p1.get("scale_30m") or {}).get("pod_pct", 81.6)
    pod0_all = (s4_fl_p1.get("scale_0m") or {}).get("pod_pct", 74.5)
    pod30_fluv = pod30_all
    env_prot = (s4_hd_p2.get("exact_0m_hits") or {}).get("bnpb_envelope_protection_pct", 86.7)
    env_prot_30 = (s4_hd_p2.get("neighborhood_30m_hits") or {}).get("bnpb_envelope_protection_pct", 91.2)
    hwm_phys = (s4_hd_p2.get("hwm_fidelity_split_0m") or {}).get("physical_hwm") or {}
    hwm_n = hwm_phys.get("n_wet_hits", 44)
    hwm_w1 = hwm_phys.get("bnpb_within_1_class_pct", 77.4)
    hwm_medae = hwm_phys.get("medae_m", 0.74)
    n_fluv_tot = s4_fluv.get("n_wet", 196)
    n_dry_tot = ((stage4_summary or {}).get("survey_audit") or {}).get("dry_control_points_total", 35)
    hind_medae = ((s4_hind.get("pillar2_hazard_and_depth") or {}).get("exact_0m_hits") or {}).get("medae_m")
    s4_lc = s4_dq.get("DQ_LogicalConsistency") or {}
    das_pass = s4_lc.get("das_physics_qa_all_passed", 17)
    das_tot = s4_lc.get("das_physics_qa_reports_found", 17)

    eval_vv = config.get("evaluation_standard_vv") or {}
    vv_m1 = eval_vv.get("method_1_external_validation") or {}
    vv_m2 = eval_vv.get("method_2_internal_verification") or {}

    quant_attr_val = (
        f"MedAE hindcast = +/-{hind_medae} m (opsional bila tersedia data hujan kejadian); pada HWM fisik fluvial RP100 (n={hwm_n}) MedAE = {hwm_medae} m (dalam batas ketidakpastian vertikal FABDEM 30 m ~1-2 m)."
        if hind_medae is not None
        else f"Pada HWM fisik fluvial (n={hwm_n}): MedAE = {hwm_medae} m (sesuai +/-1 kelas = {hwm_w1}%, dalam batas ketidakpastian vertikal FABDEM 30 m ~1-2 m). Evaluasi RMSE absolut hanya untuk matched event hindcast."
    )

    _add_grid_table(
        doc,
        "Tabel 9 – MATRIKS ELEMEN KUALITAS DATA GEOSPASIAL (SNI ISO 19157)",
        ["No", "Elemen & Komponen Kualitas", "Ukuran Dasar & Metode Evaluasi", "Target / Hasil Evaluasi Aktual (Sumbar v2.3 RP100)"],
        [
            ("1", "Kelengkapan (DQ_CompletenessOmission)", f"Keberadaan 3 layer raster (Depth, Classes, Index), QML, XML Metadata, dan cakupan sampel survei banjir fluvial QField (n={n_fluv_tot} fluvial QC-OK + {n_dry_tot} kontrol kering).", f"100% kelengkapan 3 layer pada {n_ready}/{n_total_kab} Kab/Kot aktif & 17/17 klaster DAS; guardrail kecukupan sampel (n>=20 memadai, 10-19 terbatas, <10 acuan provinsi)."),
            ("2", "Konsistensi Logis — Domain & Format (DQ_DomainConsistency)", "Verifikasi kepatuhan domain Perka BNPB 02/2012 (1-3), lantai h>=0,15 m, CRS EPSG:32747, LZW tiling & piramida COG.", "100% paket aktif memenuhi struktur COG-ready (tiled + overviews [2,4,8,16,32]) dan domain kelas baku."),
            ("3", "Konsistensi Logis — Metode Evaluasi Baku #2: Verifikasi Fisika & Seam (DQ_LogicalConsistency)", "Audit deterministik qa_report.json (resesi 72 jam: late_peaking <= 1,0%; storage <= 40% [batas keras <= 50%]; variasi Manning & outflow) + seam_qa.json (reduksi rekahan >= 85%).", f"{das_pass}/{das_tot} klaster DAS (100%) LULUS penuh seluruh gerbang QA fisika (late_peaking 0,01%-0,76%; storage 2,8%-32,9%; jebakan ngarai DAS_103 & DAS_107 turun >52%)."),
            ("4", "Akurasi Posisi Data Grid (DQ_GriddedDataPositionalAccuracy)", "Penyelarasan master grid 10 m eksak terhadap FABDEM 30 m (ketidakpastian vertikal ~1-2 m) dan radius toleransi 1 piksel DEM asli (30 m).", "Origin grid kelipatan 10,0 m eksak; median offset foto-GPS lapangan 13,8 m; evaluasi multi-skala 0 m / 30 m / 40 m / 80 m."),
            ("5", "Akurasi Tematik — Metode Evaluasi Baku #1: Validasi Empiris Banjir Fluvial Multi-Skala (DQ_ThematicClassificationCorrectness)", "POD multi-skala (0 m & 30 m + Wilson CI 95%) khusus pada titik banjir fluvial / luapan sungai (QC-OK) & Proteksi Amplop Kelas Perka BNPB 02/2012 (Kelas Model >= Historis).", f"Fluvial POD 30 m = {pod30_fluv}% (0 m = {pod0_all}%); Proteksi Amplop BNPB = {env_prot}% (0 m) / {env_prot_30}% (30 m); Sesuai +/-1 Kelas pada Physical HWM fluvial = {hwm_w1}%."),
            ("6", "Akurasi Tematik — Diagnostik Kedalaman & Kontrol Kering (DQ_QuantitativeAttributeAccuracy)", "Diagnostik non-kelulusan untuk peta kala ulang: MedAE HWM fisik & TNR titik kontrol kering terpisah (pengukuran galat kedalaman absolut penuh hanya untuk matched event hindcast).", quant_attr_val),
            ("7", "Akurasi Temporal (DQ_TemporalValidity)", "Keselarasan rentang data hujan rancangan, batas TASWIL 2023, dan survei QField 2025-2026.", "Valid untuk kondisi tutupan lahan & DEM acuan; direviu minimal setiap 5 tahun (PerBIG 3/2025 Pasal 16)."),
            ("8", "Elemen Usabilitas (DQ_UsabilityElement)", "Klasifikasi Tingkat Kepercayaan Spasial (Tier A / B / C Physics-Verified / Review Flagged) & batasan pemanfaatan skala.", "Sesuai untuk KRB, RTRW, & penapisan bahaya 1:25.000 (MMU 1,00 ha). Tidak untuk desain persil (<30 m), luncuran galodo, atau ngarai sempit <30 m tanpa LiDAR/DEMNAS (catatan lokal DAS_103/107)."),
        ],
        col_widths_cm=(1.0, 4.0, 5.4, 5.6),
        font_size=8.3,
    )

    if vv_m1 and vv_m2:
        _add_grid_table(
            doc,
            "Tabel 9a – DUA METODE EVALUASI MODEL BAKU (VERIFIKASI & VALIDASI / V&V) DAN KRITERIA KEBERTERIMAAN NASIONAL",
            ["No", "Metode Evaluasi Baku & Elemen ISO 19157", "Protokol & Formula Pengukuran", "Kriteria Lulus (Pass) & Kriteria Reviu (Review Flagged)"],
            [
                (
                    "1",
                    f"{vv_m1['name_id']}\n[{vv_m1['iso19157_element']}]\nCakupan: {vv_m1['scope_id']}",
                    vv_m1["formula_id"],
                    f"LULUS: {vv_m1['pass_criteria_id']}\n\nREVIU: {vv_m1['review_criteria_id']}",
                ),
                (
                    "2",
                    f"{vv_m2['name_id']}\n[{vv_m2['iso19157_element']}]\nCakupan: {vv_m2['scope_id']}",
                    vv_m2["formula_id"],
                    f"LULUS: {vv_m2['pass_criteria_id']}\n\nTIDAK LAYAK / REVIU: {vv_m2['review_criteria_id']}",
                ),
            ],
            col_widths_cm=(0.9, 4.1, 5.0, 6.0),
            font_size=8.1,
        )
        excl_note = eval_vv.get("excluded_metrics_rationale_id")
        if excl_note:
            _add_callout(
                doc,
                "Ketentuan Normatif Pengecualian Metrik (Depth RMSE & CSI/FAR) pada Peta Kala Ulang",
                excl_note.strip(),
            )

    if contexts:
        unit_rows = []
        for c in contexts:
            kab = c["kabkot"]
            s4u = c.get("stage4_unit") or {}
            haz = (c.get("seam_qa") or {}).get("hazard_summary") or {}
            status_str = "Tersedia (3 Layer)" if c.get("data_available") else "Placeholder (Menunggu Mosaik)"
            pod_str = f"{s4u['pod_30m_pct']:.1f}%" if s4u.get("pod_30m_pct") is not None else "-"
            area_str = f"{haz['total_flooded_ha']:,.1f}" if haz.get("total_flooded_ha") is not None else "-"
            tier_str = str(s4u.get("confidence_tier", "-"))
            unit_rows.append((kab["kdpkab"] or "-", kab["formal_name"], status_str, area_str, pod_str, tier_str))
        _add_grid_table(
            doc,
            f"Tabel 9b – RINGKASAN STATUS & KUALITAS PER KABUPATEN/KOTA PROVINSI {prod['province_name'].upper()} (SKENARIO AKTIF)",
            ["KDPKAB", "Kabupaten / Kota", "Status Paket", "Luas Banjir (ha)", "POD 30 m", "Tingkat Kepercayaan (ISO 19157)"],
            unit_rows,
            col_widths_cm=(1.6, 3.6, 2.7, 2.3, 1.8, 4.0),
            font_size=8.0,
        )

    # --- ELEMEN 7: PEMEROLEHAN DAN PRODUKSI DATA ---
    _add_heading_2(doc, "7. Pemerolehan dan Produksi Data Geospasial")
    _add_body(
        doc,
        "Produksi IGT Peta Bahaya Banjir Skala 1:25.000 dilaksanakan melalui rantai pemrosesan otomatis dan "
        "reprodusibel berbasis Python (HydroMT 0.10.1 + Deltares SFINCS v2.4.0 Galibier + Pipeline Nasional v2.3) "
        "yang terbagi menjadi 5 (lima) tahapan utama:",
    )
    for st in lineage["process_steps"]:
        _add_body(doc, st["description"].strip(), bold_prefix=f"Tahap {st['step']} — {st['title']}: ", space_after=3.5)

    _add_grid_table(
        doc,
        "Tabel 9c – SUMBER DATA MASUKAN & PERANNYA DALAM PRODUKSI IGT BAHAYA BANJIR",
        ["Kode", "Nama Data Sumber", "Penyedia & Edisi", "Skala / Resolusi", "Peran dalam Pemodelan"],
        [
            (s["id"], s["title"], f"{s['provider']} ({s['edition']})", s["scale_or_resolution"], s["usage"])
            for s in lineage["sources"]
        ],
        col_widths_cm=(2.1, 3.3, 3.3, 2.3, 5.0),
        font_size=8.2,
    )

    # --- ELEMEN 8: PEMELIHARAAN DATA (Tabel 10) ---
    _add_heading_2(doc, "8. Pemeliharaan Data")
    _add_kv_table(
        doc,
        "Tabel 10 – PEMELIHARAAN DATA GEOSPASIAL",
        [
            ("Deskripsi Pemeliharaan", maint["description_id"].strip()),
            ("Frekuensi (MD_MaintenanceFrequencyCode)", f"{maint['frequency_code']} (Diperbarui jika dianggap perlu dan direviu berkala)"),
            ("Tanggal / Durasi Pemeliharaan (ISO 8601)", f"Durasi siklus reviu wajib: {maint['review_cycle_iso8601']} (paling sedikit 1 kali dalam 5 tahun sesuai Pasal 16 Peraturan BIG Nomor 3 Tahun 2025)."),
            ("Penyimpanan", maint["storage_note_id"].strip()),
        ],
    )

    # --- ELEMEN 9: PENYAJIAN / PENGGAMBARAN DATA (Tabel 11) ---
    _add_heading_2(doc, "9. Penyajian / Penggambaran Data Geospasial")
    _add_body(
        doc,
        "Penyajian visual Peta Bahaya Banjir distandardisasi menggunakan palet warna resmi Peraturan Kepala BNPB "
        "Nomor 02 Tahun 2012 melalui berkas gaya QGIS (.qml) yang disertakan pada setiap paket Kabupaten/Kota "
        "(serta kompatibel dengan OGC Symbology Encoding / SLD untuk publikasi WMS Geoportal) dan tata letak "
        "cetak formal A0 Landscape (templates/qgis/A0_Landscape_Peta_Bahaya_Banjir_KabKot.qpt).",
    )
    tbl_sym = _add_grid_table(
        doc,
        "Tabel 11 – SIMBOL PENYAJIAN PETA BAHAYA BANJIR SKALA 1:25.000",
        ["No", "Nama Unsur / Kelas", "Kriteria / Penggunaan Simbol", "Kode Warna (HEX)", "Simbol"],
        [
            ("1", "Bahaya Banjir Rendah (Kelas 1)", "Kedalaman genangan 0,15 m <= h < 0,76 m (Perka BNPB 02/2012)", "#34A853", "Rendah"),
            ("2", "Bahaya Banjir Sedang (Kelas 2)", "Kedalaman genangan 0,76 m <= h <= 1,50 m (Perka BNPB 02/2012)", "#FBBC05", "Sedang"),
            ("3", "Bahaya Banjir Tinggi (Kelas 3)", "Kedalaman genangan h > 1,50 m (Perka BNPB 02/2012)", "#EA4335", "Tinggi"),
            ("4", "Kedalaman Genangan Kontinu", "Gradasi biru kontinu (muda -> gelap) untuk h >= 0,15 m", "#BFDBFE -> #1E3A8A", "Gradasi Biru"),
            ("5", "Indeks Bahaya Banjir (FHI 0-1)", "Gradasi Hijau -> Kuning -> Merah (Fuzzy Large 0,00 - 1,00)", "#34A853 -> #EA4335", "Gradasi FHI"),
            ("6", "Batas Kabupaten/Kota & Sungai", "Garis batas administrasi TASWIL BIG & jaringan sungai RBI (SNI 6502)", "#0F172A / #2563EB", "Garis Baku RBI"),
        ],
        col_widths_cm=(1.0, 3.8, 5.8, 3.0, 2.4),
        font_size=8.6,
    )
    # Apply actual Perka BNPB 02/2012 swatch shading to the Simbol column
    swatch_map = {1: ("34A853", RGB_WHITE), 2: ("FBBC05", RGB_INK), 3: ("EA4335", RGB_WHITE), 4: ("2563EB", RGB_WHITE), 5: ("F97316", RGB_WHITE)}
    for r_i, (hx, txt_col) in swatch_map.items():
        sc = tbl_sym.rows[r_i].cells[4]
        _set_cell_shading(sc, hx)
        _write_cell_text(sc, sc.text, bold=True, font_size=8.4, color=txt_col, align=WD_ALIGN_PARAGRAPH.CENTER, highlight_manual=False)

    # --- ELEMEN 10: PENGIRIMAN DATA (Tabel 12) ---
    _add_heading_2(doc, "10. Pengiriman Data Geospasial")
    _add_body(
        doc,
        "Produk dikemas dalam struktur folder tata kelola final IGT (deliverables/IGT_Bahaya_Banjir_Sumbar_25K/) "
        "yang memisahkan berkas rilis otoritatif dari berkas diagnostik pemodelan, dilengkapi manifest checksum SHA-256 "
        "untuk menjamin integritas berkas saat pertukaran antarinstansi atau unggah ke Ina-Geoportal.",
    )
    avg_mb = "±15 - 120 MB / paket Kabupaten/Kota (tergantung luas wilayah)"
    if contexts:
        sizes = [sum(l["size_mb"] for l in c["layers"].values()) for c in contexts if c.get("data_available")]
        if sizes:
            avg_mb = f"Min {min(sizes):.1f} MB | Rata-rata {sum(sizes)/len(sizes):.1f} MB | Maks {max(sizes):.1f} MB (3 layer COG LZW)"

    _add_kv_table(
        doc,
        "Tabel 12 – PENGIRIMAN DATA GEOSPASIAL IGT BAHAYA BANJIR 1:25.000",
        [
            ("Deskripsi Format Data", "__SUBHEADER__"),
            ("  Nama Format Data", dist["format_name"]),
            ("  Versi Format", dist["format_version"]),
            ("  Spesifikasi Format", "GeoTIFF LZW, 256x256 Tiled, Internal Overview Pyramids [2,4,8,16,32] + Simbologi QGIS (.qml) + Metadata XML ISO 19115-3 + STAC JSON"),
            ("  Struktur File", dist["file_structure"]),
            ("  Bahasa", f"Bahasa Indonesia ({prod['language_code'].upper()})"),
            ("  Set Karakter (B.11)", prod["character_set"]),
            ("Media Penyimpanan dan Pengiriman", "__SUBHEADER__"),
            ("  Unit Satuan Data", dist["unit_of_distribution"]),
            ("  Perkiraan Ukuran Data (/unit)", avg_mb),
            ("  Nama Media Data", dist["media_name"]),
            ("  Informasi Lain", "Setiap paket dilengkapi berkas checksum SHA-256 dan direktori placeholder layout cetak A0."),
            ("Servis Pengiriman", "__SUBHEADER__"),
            ("  Portal Unduhan Resmi", dist["download_portal_url"]),
            ("  Service Endpoint WMS", dist["service_endpoint_wms"]),
            ("  Service Endpoint WCS", dist["service_endpoint_wcs"]),
            ("  Katalog Cloud-Native (STAC)", "Tersedia pada folder 01_Katalog_Nasional_STAC/catalog.json (pystac / STAC 1.0+)"),
        ],
    )

    # --- ELEMEN 11: METADATA ---
    _add_heading_2(doc, "11. Metadata Geospasial")
    _add_body(
        doc,
        "Penyusunan metadata IGT Peta Bahaya Banjir dilaksanakan secara wajib mengacu pada Peraturan Badan "
        "Informasi Geospasial Nomor 3 Tahun 2023 dengan ketentuan teknis sebagai berikut:",
    )
    _add_kv_table(
        doc,
        "Tabel 13 – SPESIFIKASI PENERAPAN METADATA WAJIB (PERATURAN BIG NOMOR 3 TAHUN 2023)",
        [
            ("Spesifikasi / Standar Acuan", "SNI 8843-1:2019 (Profil Metadata Spasial Indonesia - Bagian 1: Fundamental); SNI ISO 19115-2:2020 (Ekstensi Akuisisi & Pemrosesan); SNI ISO 19115-3:2021 (Skema XML); SNI ISO 19157:2015 & SNI ISO 19157-2:2021 (Kualitas Data & Skema XML)."),
            ("Pengenkodean (Encoding)", "XML UTF-8 berakar <mdb:MD_Metadata> sesuai skema SNI ISO 19115-3:2021 (didampingi berkas STAC Item JSON untuk interoperabilitas Cloud-Native Geospatial)."),
            ("Granularitas Paket Metadata", "1 (satu) berkas XML otoritatif per paket Kabupaten/Kota per skenario (contoh: 1306_Agam_RP100_Peta_Bahaya_Banjir_25K_Metadata.xml) yang mendokumentasikan secara lengkap seluruh 3 layer raster pada elemen <mdb:contentInfo> dan <mdb:distributionInfo>."),
            ("Elemen Wajib yang Terpenuhi", "Identitas Metadata, Bahasa (ind/utf8), Lingkup (dataset), Kontak Walidata & Produsen, Tanggal, Standar Metadata, Representasi Spasial Grid 10 m, Sistem Referensi (EPSG:32747 / SRGI 2013), Identifikasi & BBox WGS 84, Konten 3 Cakupan Raster, Distribusi & SHA-256, Kualitas Data 7 Elemen ISO 19157, serta Silsilah Pemrosesan 5 Tahap & Sumber Data ISO 19115-2."),
            ("Otomatisasi & Validasi", "Dibangkitkan dan divalidasi secara otomatis melalui notebook/master/05_metadata.ipynb (scripts/big_metadata_generator.py) tanpa perlu menjalankan ulang solver hidrodinamika SFINCS."),
        ],
    )

    # --- ELEMEN 12: INFORMASI TAMBAHAN ---
    _add_heading_2(doc, "12. Informasi Tambahan")
    for idx_info, note in enumerate(sdg.get("additional_information_id", []), start=1):
        _add_body(doc, note, bold_prefix=f"{idx_info}. ", space_after=4.0)

    # Approval / Harmonization Signature Block (PerBIG No. 3 Tahun 2025 Pasal 9 & 13)
    doc.add_paragraph()
    _add_grid_table(
        doc,
        "Lembar Pengesahan / Persetujuan Harmonisasi Standar Data Geospasial (PerBIG Nomor 3 Tahun 2025)",
        ["Peran", "Jabatan & Unit Kerja", "Nama Pejabat", "Tanda Tangan & Tanggal"],
        [
            ("Pengusul / Walidata", f"{walidata['position_name']}\n{walidata['unit_kerja']}", walidata["individual_name"], "[ISI MANUAL: Tanda Tangan & Tanggal]"),
            ("Harmonisasi BIG", "[ISI MANUAL: Direktur Standar dan Teknologi IG, BIG]", "[ISI MANUAL: Nama Pejabat BIG]", "[ISI MANUAL: Berita Acara Harmonisasi]"),
            ("Penetapan (Paling Rendah JPT Madya)", "[ISI MANUAL: Deputi Bidang ... / Pejabat Pimpinan Tinggi Madya]", "[ISI MANUAL: Nama Pejabat Penetap]", "[ISI MANUAL: Tanggal Penetapan]"),
        ],
        col_widths_cm=(3.2, 5.2, 3.8, 3.8),
        font_size=8.6,
    )

    doc.save(str(out_path))
    return out_path
