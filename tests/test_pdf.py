from __future__ import annotations

import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pymupdf

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docmd"


def run_docmd(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def load_docmd() -> ModuleType:
    loader = SourceFileLoader("docmd_cli", str(SCRIPT))
    spec = spec_from_file_location("docmd_cli", SCRIPT, loader=loader)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_span_extraction(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Report Title", fontsize=24)
    page.insert_text((72, 120), "Body text", fontsize=11)
    source = tmp_path / "sample.pdf"
    document.save(source)
    document.close()

    docmd = load_docmd()
    spans = docmd.extract_pdf_spans(source)

    assert any(span["text"] == "Report Title" and span["size"] > 20 for span in spans)
    assert all(span["bbox"] for span in spans)

    result = run_docmd(str(source), "--stdout")
    assert result.returncode == 0, result.stderr
    assert "Report Title" in result.stdout
    assert "Body text" in result.stdout


def test_heading_inference(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Document Title", fontsize=24)
    page.insert_text((72, 120), "Section", fontsize=18)
    page.insert_text((72, 160), "Subsection", fontsize=14)
    page.insert_text((72, 200), "Body text with enough characters to avoid OCR fallback.", fontsize=10)
    source = tmp_path / "headings.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "# Document Title" in result.stdout
    assert "## Section" in result.stdout
    assert "### Subsection" in result.stdout
    assert "Body text" in result.stdout
    assert "# Body text" not in result.stdout


def test_column_order(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    for x, y, text in (
        (72, 120, "Left one"),
        (320, 120, "Right one"),
        (72, 160, "Left two"),
        (320, 160, "Right two"),
    ):
        page.insert_text((x, y), text, fontsize=11)
    source = tmp_path / "columns.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert (
        result.stdout.index("Left one")
        < result.stdout.index("Left two")
        < result.stdout.index("Right one")
        < result.stdout.index("Right two")
    )


def test_header_footer_suppression(tmp_path: Path) -> None:
    document = pymupdf.open()
    for page_number in (1, 2):
        page = document.new_page()
        page.insert_text((72, 30), "Running Header", fontsize=9)
        page.insert_text((72, 120), f"Body page {page_number}", fontsize=11)
        page.insert_text((300, 810), f"Page {page_number}", fontsize=9)
    source = tmp_path / "margins.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout")

    assert result.returncode == 0, result.stderr
    assert "Running Header" not in result.stdout
    assert "Page 1" not in result.stdout
    assert "Page 2" not in result.stdout
    assert "Body page 1" in result.stdout
    assert "Body page 2" in result.stdout
    assert "# Body page 1" not in result.stdout


def test_page_order(tmp_path: Path) -> None:
    document = pymupdf.open()
    for page_index in range(3):
        page = document.new_page()
        page.insert_text((72, 72), f"Page {page_index} first line", fontsize=11)
        page.insert_text((72, 120), f"Page {page_index} second line", fontsize=11)
    source = tmp_path / "pages.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout", "--no-ocr")

    assert result.returncode == 0, result.stderr
    positions = [
        result.stdout.index(f"Page {page_index} {line}")
        for page_index in range(3)
        for line in ("first line", "second line")
    ]
    assert positions == sorted(positions)


def test_pdf_comments_and_highlights(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text(
        (72, 72),
        "Alpha highlighted sentence for review.\nSecond line of text with enough words for digital mode.",
        fontsize=11,
    )
    highlight_rect = page.search_for("highlighted sentence")[0]
    highlight = page.add_highlight_annot(highlight_rect)
    highlight.set_info(content="Verify citation", title="Alice")
    highlight.update()

    strike_rect = page.search_for("Second line")[0]
    strike = page.add_strikeout_annot(strike_rect)
    strike.update()

    note = page.add_text_annot((72, 160), "Line one note\nLine two note")
    note.set_info(title="Bob")
    note.update()

    source = tmp_path / "annotated.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout", "--no-ocr", "--verify")

    assert result.returncode == 0, result.stderr
    assert '> *[Highlight - Alice]*: "highlighted sentence" - Verify citation' in result.stdout
    assert '> *[StrikeOut]*: "Second line"' in result.stdout
    assert "> *[Note - Bob]*: Line one note\n> Line two note" in result.stdout


def test_pdf_form_widgets(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()

    name_widget = pymupdf.Widget()
    name_widget.field_name = "applicant_name"
    name_widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    name_widget.rect = pymupdf.Rect(72, 72, 220, 92)
    name_widget.field_value = "Jane Doe"
    page.add_widget(name_widget)

    agree_widget = pymupdf.Widget()
    agree_widget.field_name = "terms_accepted"
    agree_widget.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
    agree_widget.rect = pymupdf.Rect(72, 110, 90, 128)
    agree_widget.field_value = True
    page.add_widget(agree_widget)

    submit_widget = pymupdf.Widget()
    submit_widget.field_name = "submit_btn"
    submit_widget.field_type = pymupdf.PDF_WIDGET_TYPE_BUTTON
    submit_widget.rect = pymupdf.Rect(72, 140, 140, 160)
    page.add_widget(submit_widget)

    source = tmp_path / "form.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout", "--no-ocr", "--verify")

    assert result.returncode == 0, result.stderr
    assert "> *[Form Fields]*:" in result.stdout
    assert "> - **applicant_name**: Jane Doe" in result.stdout
    assert "> - **terms_accepted**: Yes" in result.stdout
    assert "submit_btn" not in result.stdout


def test_pdf_forms_toggle(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text(
        (72, 72),
        "Application header with enough characters for digital text.",
        fontsize=11,
    )
    name_widget = pymupdf.Widget()
    name_widget.field_name = "applicant_name"
    name_widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    name_widget.rect = pymupdf.Rect(72, 110, 220, 130)
    name_widget.field_value = "Jane Doe"
    page.add_widget(name_widget)

    source = tmp_path / "toggle_form.pdf"
    document.save(source)
    document.close()

    disabled = run_docmd(str(source), "--stdout", "--no-ocr", "--no-forms")
    assert disabled.returncode == 0, disabled.stderr
    assert "Application header" in disabled.stdout
    assert "Form Fields" not in disabled.stdout
    assert "applicant_name" not in disabled.stdout

    enabled = run_docmd(str(source), "--stdout", "--no-ocr", "--forms")
    assert enabled.returncode == 0, enabled.stderr
    assert "> *[Form Fields]*:" in enabled.stdout
    assert "> - **applicant_name**: Jane Doe" in enabled.stdout


def test_pdf_ruled_table(tmp_path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text(
        (72, 48),
        "Quarterly summary with enough digital characters to avoid OCR fallback.",
        fontsize=11,
    )
    page.draw_rect(pymupdf.Rect(72, 72, 272, 132))
    page.draw_line((72, 102), (272, 102))
    page.draw_line((172, 72), (172, 132))
    page.insert_text((80, 92), "Metric", fontsize=10)
    page.insert_text((180, 92), "Score", fontsize=10)
    page.insert_text((80, 122), "Latency", fontsize=10)
    page.insert_text((180, 122), "12ms", fontsize=10)

    source = tmp_path / "ruled_table.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout", "--no-ocr", "--verify")

    assert result.returncode == 0, result.stderr
    assert "| Metric | Score |" in result.stdout
    assert "| Latency | 12ms |" in result.stdout


def test_pdf_page_markers_and_spatial_annotations(tmp_path: Path) -> None:
    document = pymupdf.open()
    page1 = document.new_page()
    page1.insert_text(
        (72, 120),
        "First paragraph line one at top of page one.",
        fontsize=11,
    )
    page1.insert_text(
        (72, 140),
        "First paragraph line two continues here.",
        fontsize=11,
    )
    page1.insert_text(
        (72, 160),
        "First paragraph line three ends here.",
        fontsize=11,
    )
    page1.insert_text(
        (72, 280),
        "Second paragraph much lower on page one with enough words.",
        fontsize=11,
    )
    note = page1.add_text_annot((72, 180), "Top note")
    note.set_info(title="Alice")
    note.update()

    page2 = document.new_page()
    page2.insert_text(
        (72, 72),
        "Page two body text with enough digital characters to avoid OCR.",
        fontsize=11,
    )

    source = tmp_path / "spatial.pdf"
    document.save(source)
    document.close()

    result = run_docmd(str(source), "--stdout", "--no-ocr", "--page-markers")

    assert result.returncode == 0, result.stderr
    assert "<!-- page 1 -->" in result.stdout
    assert "<!-- page 2 -->" in result.stdout
    assert (
        result.stdout.index("First paragraph")
        < result.stdout.index("> *[Note - Alice]*: Top note")
        < result.stdout.index("Second paragraph")
    )


def test_pdf_json_output(tmp_path: Path) -> None:
    import json

    document = pymupdf.open()
    page = document.new_page()
    page.insert_text(
        (72, 72),
        "Document body with enough digital text to skip OCR fallback.",
        fontsize=11,
    )
    note = page.add_text_annot((72, 110), "JSON note")
    note.update()
    widget = pymupdf.Widget()
    widget.field_name = "status"
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.rect = pymupdf.Rect(72, 140, 200, 160)
    widget.field_value = "approved"
    page.add_widget(widget)

    source = tmp_path / "meta.pdf"
    document.save(source)
    document.close()

    stdout_res = run_docmd(str(source), "--stdout", "--no-ocr", "--json")
    assert stdout_res.returncode == 0, stdout_res.stderr
    payload = json.loads(stdout_res.stdout)
    assert payload["format"] == "pdf"
    assert payload["page_count"] == 1
    assert payload["annotations"][0]["content"] == "JSON note"
    assert payload["forms"][0]["fields"] == [{"name": "status", "value": "approved"}]

    out_md = tmp_path / "out" / "meta.md"
    file_res = run_docmd(str(source), "-o", str(out_md), "--no-ocr", "--json")
    assert file_res.returncode == 0, file_res.stderr
    assert out_md.is_file()
    assert out_md.with_suffix(".json").is_file()


def test_pdf_vector_figure_crop_and_vlm(tmp_path: Path) -> None:
    import json
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps(
                {"choices": [{"message": {"content": "Bar chart showing growth"}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        document = pymupdf.open()
        page = document.new_page()
        page.draw_rect(pymupdf.Rect(72, 72, 220, 180))
        page.draw_line((80, 160), (200, 90))
        source = tmp_path / "vector_fig.pdf"
        document.save(source)
        document.close()

        docmd = load_docmd()
        opened = docmd.open_pdf(source)
        try:
            entries = docmd.pdf_figure_blocks(
                opened,
                {0: [{"bbox": (70.0, 70.0, 225.0, 185.0), "class": "figure", "score": 0.9}]},
                vlm_url=f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions",
            )
        finally:
            opened.close()

        assert any(block.startswith("![Figure p.1](data:image/png;base64,") for _, block in entries)
        assert any("> *[VLM]*: Bar chart showing growth" in block for _, block in entries)
    finally:
        server.shutdown()
        server.server_close()


def test_pdf_math_recovery_visual_cues_and_single_render(tmp_path: Path) -> None:
    docmd = load_docmd()
    assert docmd.recover_math_text("∑ α ≤ β²") == r"\sum \alpha \le \beta ^2"

    document = pymupdf.open()
    page = document.new_page()
    page.draw_rect(pymupdf.Rect(72, 72, 220, 140))
    source = tmp_path / "eq_fig.pdf"
    document.save(source)
    document.close()

    opened = docmd.open_pdf(source)
    try:
        entries = docmd.pdf_figure_blocks(
            opened,
            {
                0: [
                    {"bbox": (70.0, 70.0, 225.0, 145.0), "class": "equation", "score": 0.9},
                    {"bbox": (70.0, 160.0, 225.0, 230.0), "class": "table", "score": 0.9},
                ]
            },
        )
    finally:
        opened.close()

    assert any("![Equation p.1 — inspect visually](data:image/png;base64," in b for _, b in entries)
    assert any('<!-- docmd:visual-inspect kind="equation" page=1 -->' in b for _, b in entries)
    assert any('<!-- docmd:visual-inspect kind="table" page=1 -->' in b for _, b in entries)

    # Verify single-pass page render cache: 1 get_pixmap call per page even with OCR + layout.
    class FakePage:
        number = 0
        rect = pymupdf.Rect(0, 0, 612, 792)
        render_calls = 0

        def get_links(self):
            return []

        def get_text(self, *args, **kwargs):
            return {"blocks": []}

        def get_image_info(self, *args, **kwargs):
            return []

        def get_pixmap(self, dpi=150, **kwargs):
            self.render_calls += 1
            pix = pymupdf.open().new_page().get_pixmap(dpi=72)
            return pix

    class FakeOcr:
        dropped_blocks = 0

        def ensure_loaded(self):
            pass

        def __call__(self, data):
            return ([], None)

        def layout(self, data):
            class Res:
                boxes = []
                class_names = ()
                scores = ()

            return Res()

    fake_page = FakePage()
    docmd.extract_pdf_lines(
        source,
        use_ocr=True,
        ocr_engine=FakeOcr(),
        document=[fake_page],
    )
    assert fake_page.render_calls == 1
