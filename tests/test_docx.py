from __future__ import annotations

import base64
import subprocess
import sys
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.shared import Pt

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docmd"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Zl1sAAAAASUVORK5CYII="
)


def run_docmd(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def test_block_extraction(tmp_path: Path) -> None:
    document = Document()
    document.add_heading("Title", level=1)
    document.add_paragraph("Body text")
    document.add_paragraph("First item", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "A"
    table.cell(1, 1).text = "B"
    document.add_picture(BytesIO(PNG))
    source = tmp_path / "sample.docx"
    document.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "# Title" in result.stdout
    assert "Body text" in result.stdout
    assert "- First item" in result.stdout
    assert "| Name | Value |\n| --- | --- |\n| A | B |" in result.stdout
    assert "data:image/png;base64," in result.stdout
    assert result.stdout.index("# Title") < result.stdout.index("Body text")
    assert result.stdout.index("Body text") < result.stdout.index("- First item")


def test_heading_promotion(tmp_path: Path) -> None:
    document = Document()
    for level in range(1, 7):
        document.add_heading(f"Heading level {level}", level=level)

    document.add_paragraph("Body text")
    for text, size in (
        ("Large bold", 20),
        ("Medium bold", 16),
        ("Same size bold", 11),
    ):
        paragraph = document.add_paragraph()
        run = paragraph.add_run(text)
        run.bold = True
        run.font.size = Pt(size)

    source = tmp_path / "headings.docx"
    document.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    for level in range(1, 7):
        assert f"{'#' * level} Heading level {level}" in result.stdout
    assert "# Large bold" in result.stdout
    assert "## Medium bold" in result.stdout
    assert "Same size bold" in result.stdout
    assert "## Same size bold" not in result.stdout


def test_numbered_list_markers(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("First bullet", style="List Bullet")
    document.add_paragraph("First number", style="List Number")
    document.add_paragraph("Second number", style="List Number")
    source = tmp_path / "lists.docx"
    document.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "- First bullet" in result.stdout
    assert "1. First number" in result.stdout
    assert "2. Second number" in result.stdout
    assert (
        result.stdout.index("- First bullet")
        < result.stdout.index("1. First number")
        < result.stdout.index("2. Second number")
    )


def test_image_only_paragraph(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Before")
    document.add_picture(BytesIO(PNG))
    source = tmp_path / "image.docx"
    document.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "\n\n\n" not in result.stdout
    blocks = result.stdout.strip().split("\n\n")
    assert blocks[0] == "Before"
    assert len(blocks) == 2
    assert blocks[1].startswith("![](data:image/png;base64,")


def test_docx_comments_and_deletions(tmp_path: Path) -> None:
    import zipfile
    from docx.oxml import parse_xml

    document = Document()
    para = document.add_paragraph("Kept text")
    del_el = parse_xml(
        '<w:del xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" w:id="1" w:author="Alice">'
        '<w:r><w:delText>removed</w:delText></w:r></w:del>'
    )
    para._p.append(del_el)
    ref_el = parse_xml(
        '<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:commentReference w:id="7"/></w:r>'
    )
    para._p.append(ref_el)

    raw_path = tmp_path / "raw_comments.docx"
    document.save(raw_path)

    source = tmp_path / "comments.docx"
    comments_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment w:id="7" w:author="Alice">'
        '<w:p><w:r><w:t>Review this section</w:t></w:r></w:p>'
        '</w:comment>'
        '</w:comments>'
    )
    with zipfile.ZipFile(raw_path, "r") as zin, zipfile.ZipFile(source, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                text = data.decode("utf-8").replace(
                    "</Types>",
                    '<Override PartName="/word/comments.xml" '
                    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/></Types>',
                )
                data = text.encode("utf-8")
            elif item.filename == "word/_rels/document.xml.rels":
                text = data.decode("utf-8").replace(
                    "</Relationships>",
                    '<Relationship Id="rId99" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" '
                    'Target="comments.xml"/></Relationships>',
                )
                data = text.encode("utf-8")
            zout.writestr(item, data)
        zout.writestr("word/comments.xml", comments_xml.encode("utf-8"))

    result = run_docmd(str(source), "--stdout")
    assert result.returncode == 0, result.stderr
    assert "Kept text" in result.stdout
    assert "~~removed~~" in result.stdout
    assert "> *[Comment - Alice]*: Review this section" in result.stdout
