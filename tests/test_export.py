from __future__ import annotations

import base64
import subprocess
import sys
from pathlib import Path

import openpyxl
import pymupdf
from docx import Document
from pptx import Presentation

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docmd"


def run_docmd(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def test_md_to_docx_with_template_and_css(tmp_path: Path) -> None:
    img_path = tmp_path / "dot.png"
    img_path.write_bytes(PNG_1X1)

    template = tmp_path / "template.docx"
    tpl_doc = Document()
    tpl_doc.add_paragraph("Placeholder to clear")
    tpl_doc.save(template)

    css_path = tmp_path / "style.css"
    css_path.write_text("h1 { color: #1f4e79; }\np { font-size: 11pt; }\n", encoding="utf-8")

    md_path = tmp_path / "report.md"
    md_path.write_text(
        "# Quarterly Report\n\n"
        "Summary with **bold** and *italic* and `code`.\n\n"
        "- First item\n"
        "- Second item\n\n"
        "| Metric | Value |\n"
        "| --- | --- |\n"
        "| Revenue | 42 |\n\n"
        f"![Dot]({img_path.name})\n",
        encoding="utf-8",
    )

    out_docx = tmp_path / "report.docx"
    res = run_docmd(
        str(md_path),
        "-o",
        str(out_docx),
        "--template",
        str(template),
        "--css",
        str(css_path),
    )
    assert res.returncode == 0, res.stderr
    assert out_docx.is_file()

    doc = Document(str(out_docx))
    texts = [p.text for p in doc.paragraphs if p.text.strip()]
    assert "Placeholder to clear" not in texts
    assert "Quarterly Report" in texts
    assert len(doc.tables) == 1
    assert doc.tables[0].cell(0, 0).text == "Metric"
    assert doc.tables[0].cell(1, 1).text == "42"

    # Round-trip back to Markdown.
    rt = run_docmd(str(out_docx), "--stdout")
    assert rt.returncode == 0, rt.stderr
    assert "# Quarterly Report" in rt.stdout
    assert "Revenue" in rt.stdout


def test_md_to_pptx_splits_on_hr_and_preserves_notes(tmp_path: Path) -> None:
    template = tmp_path / "deck_tpl.pptx"
    tpl_prs = Presentation()
    tpl_prs.slides.add_slide(tpl_prs.slide_layouts[0])
    tpl_prs.save(template)

    css_path = tmp_path / "deck.css"
    css_path.write_text(
        ".slide { background-color: #f8fafc; }\n"
        "h1 { color: #0f172a; }\n"
        "p { color: #334155; }\n",
        encoding="utf-8",
    )

    md_path = tmp_path / "slides.md"
    md_path.write_text(
        "## Intro\n\n"
        "- Point A\n"
        "- Point B\n\n"
        "> **Speaker Notes:** Welcome everyone.\n\n"
        "---\n\n"
        "## Metrics\n\n"
        "| Q | Rev |\n"
        "| --- | --- |\n"
        "| Q1 | 100 |\n\n"
        "> **Speaker Notes:** Strong Q1.\n",
        encoding="utf-8",
    )

    out_pptx = tmp_path / "slides.pptx"
    res = run_docmd(
        str(md_path),
        "-o",
        str(out_pptx),
        "--template",
        str(template),
        "--css",
        str(css_path),
    )
    assert res.returncode == 0, res.stderr
    assert out_pptx.is_file()

    prs = Presentation(str(out_pptx))
    assert len(prs.slides) == 2
    assert prs.slides[0].shapes.title.text == "Intro"
    assert "Welcome everyone." in prs.slides[0].notes_slide.notes_text_frame.text
    assert prs.slides[1].shapes.title.text == "Metrics"
    assert "Strong Q1." in prs.slides[1].notes_slide.notes_text_frame.text

    # Round-trip back to Markdown.
    rt = run_docmd(str(out_pptx), "--stdout", "--no-ocr")
    assert rt.returncode == 0, rt.stderr
    assert "## Slide 1: Intro" in rt.stdout
    assert "Welcome everyone." in rt.stdout
    assert "## Slide 2: Metrics" in rt.stdout


def test_md_to_pdf_with_css(tmp_path: Path) -> None:
    css_path = tmp_path / "pdf.css"
    css_path.write_text(
        "h1 { color: #1d4ed8; font-size: 22pt; }\n"
        "th { background-color: #e2e8f0; }\n",
        encoding="utf-8",
    )
    md_path = tmp_path / "doc.md"
    md_path.write_text(
        "# Design Spec\n\n"
        "Styled paragraph with `inline` code.\n\n"
        "| Item | Status |\n"
        "| --- | --- |\n"
        "| Export | Ready |\n",
        encoding="utf-8",
    )

    out_pdf = tmp_path / "doc.pdf"
    res = run_docmd(str(md_path), "-o", str(out_pdf), "--css", str(css_path))
    assert res.returncode == 0, res.stderr
    assert out_pdf.is_file()

    pdf = pymupdf.open(str(out_pdf))
    try:
        assert len(pdf) >= 1
        text = pdf[0].get_text()
        assert "Design Spec" in text
        assert "Export" in text
        assert "Ready" in text
    finally:
        pdf.close()


def test_csv_to_xlsx_with_css_and_roundtrip(tmp_path: Path) -> None:
    csv_path = tmp_path / "budget.csv"
    csv_path.write_text(
        "Category,Amount,Zip\n"
        "Compute,1200,01234\n"
        "Storage,350.50,02138\n"
        "Total,=SUM(B2:B3),00000\n",
        encoding="utf-8",
    )
    css_path = tmp_path / "sheet.css"
    css_path.write_text(
        "th { background-color: #1e293b; color: #ffffff; font-weight: bold; }\n"
        "tr:nth-child(even) { background-color: #f1f5f9; }\n"
        "col:nth-child(2) { text-align: right; number-format: \"$#,##0.00\"; width: 18ch; }\n",
        encoding="utf-8",
    )

    out_xlsx = tmp_path / "budget.xlsx"
    res = run_docmd(str(csv_path), "-o", str(out_xlsx), "--css", str(css_path))
    assert res.returncode == 0, res.stderr
    assert out_xlsx.is_file()

    wb = openpyxl.load_workbook(str(out_xlsx))
    ws = wb.active
    assert ws["A1"].value == "Category"
    assert ws["A1"].font.bold is True
    assert ws["A1"].fill.start_color.rgb.endswith("1E293B")
    assert ws["B2"].value == 1200
    assert ws["B3"].value == 350.5
    assert ws["B4"].value == "=SUM(B2:B3)"
    assert ws["C2"].value == "01234"
    assert ws["B2"].alignment.horizontal == "right"
    assert ws["B2"].number_format == "$#,##0.00"
    assert ws.column_dimensions["B"].width == 18

    # Round-trip XLSX -> Markdown.
    rt = run_docmd(str(out_xlsx), "--stdout")
    assert rt.returncode == 0, rt.stderr
    assert "## Sheet: budget" in rt.stdout
    assert "| Category | Amount | Zip |" in rt.stdout
    assert "| Compute | 1200 | 01234 |" in rt.stdout


def test_export_errors_on_missing_template_css_or_stdout(tmp_path: Path) -> None:
    md_path = tmp_path / "note.md"
    md_path.write_text("# Hello\n", encoding="utf-8")

    missing_tpl = run_docmd(
        str(md_path), "-o", str(tmp_path / "out.docx"), "--template", str(tmp_path / "nope.docx")
    )
    assert missing_tpl.returncode == 1
    assert "template not found" in missing_tpl.stderr

    missing_css = run_docmd(
        str(md_path), "-o", str(tmp_path / "out.pdf"), "--css", str(tmp_path / "nope.css")
    )
    assert missing_css.returncode == 1
    assert "stylesheet not found" in missing_css.stderr

    bad_stdout = run_docmd(str(md_path), "--to", "docx", "--stdout")
    assert bad_stdout.returncode == 1
    assert "--stdout is not supported" in bad_stdout.stderr
