from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from pptx import Presentation
from pptx.util import Inches

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docmd"


def run_docmd(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def test_slide_extraction(tmp_path: Path) -> None:
    presentation = Presentation()
    first = presentation.slides.add_slide(presentation.slide_layouts[1])
    first.shapes.title.text = "Intro"
    first.placeholders[1].text = "First point"
    first.notes_slide.notes_text_frame.text = "Remember this"

    second = presentation.slides.add_slide(presentation.slide_layouts[5])
    second.shapes.title.text = "Data"
    table = second.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(4), Inches(2)).table
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "A"
    table.cell(1, 1).text = "B"

    source = tmp_path / "sample.pptx"
    presentation.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "Intro" in result.stdout
    assert "First point" in result.stdout
    assert "Remember this" in result.stdout
    assert "Data" in result.stdout
    assert "| Name | Value |\n| --- | --- |\n| A | B |" in result.stdout
    assert result.stdout.index("Intro") < result.stdout.index("Data")


def test_markdown_layout(tmp_path: Path) -> None:
    presentation = Presentation()
    first = presentation.slides.add_slide(presentation.slide_layouts[1])
    first.shapes.title.text = "Intro"
    first.placeholders[1].text = "First point"
    first.notes_slide.notes_text_frame.text = "Remember this"

    second = presentation.slides.add_slide(presentation.slide_layouts[1])
    second.shapes.title.text = "Data"
    second.placeholders[1].text = "Second point"

    source = tmp_path / "layout.pptx"
    presentation.save(source)

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "## Slide 1: Intro" in result.stdout
    assert "## Slide 2: Data" in result.stdout
    assert "> **Speaker Notes:** Remember this" in result.stdout
    assert (
        result.stdout.index("## Slide 1: Intro")
        < result.stdout.index("---")
        < result.stdout.index("## Slide 2: Data")
    )


def test_pptx_comments(tmp_path: Path) -> None:
    import zipfile

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Review Slide"
    slide.placeholders[1].text = "Content"
    raw_path = tmp_path / "raw.pptx"
    presentation.save(raw_path)

    source = tmp_path / "comments.pptx"
    authors_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:cmAuthorLst xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:cmAuthor id="0" name="Bob" initials="B" lastIdx="1" clrIdx="0"/>'
        '</p:cmAuthorLst>'
    )
    comment_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:cmLst xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:cm authorId="0" dt="2026-12-01T00:00:00.000" idx="1">'
        '<p:pos x="0" y="0"/><p:text>Clarify chart axis</p:text>'
        '</p:cm>'
        '</p:cmLst>'
    )
    with zipfile.ZipFile(raw_path, "r") as zin, zipfile.ZipFile(source, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = (
                    data.decode("utf-8")
                    .replace(
                        "</Types>",
                        '<Override PartName="/ppt/commentAuthors.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.commentAuthors+xml"/>'
                        '<Override PartName="/ppt/comments/comment1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.comments+xml"/></Types>',
                    )
                    .encode("utf-8")
                )
            elif item.filename == "ppt/_rels/presentation.xml.rels":
                data = (
                    data.decode("utf-8")
                    .replace(
                        "</Relationships>",
                        '<Relationship Id="rId98" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/commentAuthors" Target="commentAuthors.xml"/></Relationships>',
                    )
                    .encode("utf-8")
                )
            elif item.filename == "ppt/slides/_rels/slide1.xml.rels":
                data = (
                    data.decode("utf-8")
                    .replace(
                        "</Relationships>",
                        '<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="../comments/comment1.xml"/></Relationships>',
                    )
                    .encode("utf-8")
                )
            zout.writestr(item, data)
        zout.writestr("ppt/commentAuthors.xml", authors_xml.encode("utf-8"))
        zout.writestr("ppt/comments/comment1.xml", comment_xml.encode("utf-8"))

    result = run_docmd(str(source), "--stdout", "--no-ocr")
    assert result.returncode == 0, result.stderr
    assert "> *[Slide Comment - Bob]*: Clarify chart axis" in result.stdout
