"""Full-duplex document exporters (MD/CSV -> DOCX/PPTX/PDF/XLSX) and XLSX reader."""

from __future__ import annotations

import base64
import csv
import html as html_lib
import re
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

from .ast import markdown_to_pandoc_ast, pandoc_ast_to_gfm
from .config import DATA_URI_RE, IMAGE_MIME_TYPES
from .office import open_office_source
from .verify import markdown_table

_NAMED_COLORS = {
    "black": "000000",
    "white": "FFFFFF",
    "red": "FF0000",
    "green": "008000",
    "blue": "0000FF",
    "navy": "000080",
    "gray": "808080",
    "grey": "808080",
    "lightgray": "D3D3D3",
    "lightgrey": "D3D3D3",
    "darkgray": "A9A9A9",
    "silver": "C0C0C0",
    "yellow": "FFFF00",
    "orange": "FFA500",
    "teal": "008080",
    "purple": "800080",
}

_DEFAULT_PDF_CSS = """
body {
    font-family: sans-serif;
    font-size: 10.5pt;
    line-height: 1.45;
    color: #1f2328;
}
h1, h2, h3, h4, h5, h6 {
    color: #0f172a;
    margin-top: 14pt;
    margin-bottom: 6pt;
}
h1 { font-size: 20pt; border-bottom: 1px solid #d0d7de; padding-bottom: 4pt; }
h2 { font-size: 15pt; }
h3 { font-size: 12.5pt; }
p { margin-top: 0; margin-bottom: 8pt; }
code {
    font-family: monospace;
    background-color: #f6f8fa;
    padding: 1pt 3pt;
    font-size: 9.5pt;
}
pre {
    font-family: monospace;
    background-color: #f6f8fa;
    border: 1px solid #d0d7de;
    padding: 8pt;
    font-size: 9pt;
    white-space: pre-wrap;
}
blockquote {
    border-left: 3px solid #d0d7de;
    padding-left: 10pt;
    color: #57606a;
    margin-left: 0;
}
table {
    border-collapse: collapse;
    width: 100%;
    margin-bottom: 10pt;
}
th, td {
    border: 1px solid #d0d7de;
    padding: 5pt 8pt;
    text-align: left;
}
th {
    background-color: #f6f8fa;
    font-weight: bold;
}
hr {
    border: none;
    border-top: 1px solid #d0d7de;
    margin: 12pt 0;
}
img {
    max-width: 100%;
}
"""


def parse_css_rules(css_text: str | None) -> dict[str, dict[str, str]]:
    """Parse flat CSS selector blocks into {selector: {property: value}}."""
    if not css_text:
        return {}
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    rules: dict[str, dict[str, str]] = {}
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", cleaned):
        raw_selectors, body = match.groups()
        props: dict[str, str] = {}
        for decl in body.split(";"):
            if ":" not in decl:
                continue
            prop, val = decl.split(":", 1)
            prop = prop.strip().lower()
            val = val.strip()
            if prop and val:
                props[prop] = val
        if not props:
            continue
        for sel in raw_selectors.split(","):
            key = " ".join(sel.strip().lower().split())
            if key:
                rules.setdefault(key, {}).update(props)
    return rules


def _parse_hex_color(value: str | None) -> str | None:
    if not value:
        return None
    token = value.strip().lower()
    if token in _NAMED_COLORS:
        return _NAMED_COLORS[token]
    if token.startswith("#"):
        raw = token[1:]
        if len(raw) == 3 and all(ch in "0123456789abcdef" for ch in raw):
            return "".join(ch * 2 for ch in raw).upper()
        if len(raw) == 6 and all(ch in "0123456789abcdef" for ch in raw):
            return raw.upper()
    return None


def _parse_pt_size(value: str | None) -> float | None:
    if not value:
        return None
    token = value.strip().lower()
    if token.endswith("pt"):
        try:
            return float(token[:-2].strip())
        except ValueError:
            return None
    if token.endswith("px"):
        try:
            return float(token[:-2].strip()) * 0.75
        except ValueError:
            return None
    try:
        return float(token)
    except ValueError:
        return None


def _resolve_image_bytes(
    url: str, base_dir: Path | None = None
) -> tuple[bytes, str] | None:
    if url.startswith("data:"):
        m = re.match(r"^data:(image/[^;]+);base64,([A-Za-z0-9+/=\s]+)$", url)
        if not m:
            return None
        try:
            return base64.b64decode(m.group(2)), m.group(1)
        except Exception:
            return None
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        return None
    clean_url = unquote(url.split("#", 1)[0].split("?", 1)[0])
    candidate = Path(clean_url)
    if not candidate.is_absolute() and base_dir is not None:
        candidate = base_dir / candidate
    if not candidate.is_file():
        return None
    ext = candidate.suffix.lower().lstrip(".")
    mime = IMAGE_MIME_TYPES.get(ext, "image/png")
    try:
        return candidate.read_bytes(), mime
    except OSError:
        return None


def _inline_plain_text(inlines: list[dict[str, object]]) -> str:
    return pandoc_ast_to_gfm({"blocks": [{"t": "Plain", "c": inlines}]}).strip()


def _inlines_to_html(
    inlines: list[dict[str, object]], base_dir: Path | None = None
) -> str:
    parts: list[str] = []
    for node in inlines:
        tag = node.get("t")
        content = node.get("c")
        if tag == "Str":
            parts.append(html_lib.escape(str(content)))
        elif tag == "Space":
            parts.append(" ")
        elif tag == "SoftBreak":
            parts.append("\n")
        elif tag == "LineBreak":
            parts.append("<br/>")
        elif tag == "Emph":
            parts.append(f"<em>{_inlines_to_html(content, base_dir)}</em>")
        elif tag == "Strong":
            parts.append(f"<strong>{_inlines_to_html(content, base_dir)}</strong>")
        elif tag == "Code":
            parts.append(f"<code>{html_lib.escape(str(content[1]))}</code>")
        elif tag == "Math":
            parts.append(f"<code>{html_lib.escape(str(content[1]))}</code>")
        elif tag == "Link":
            label = _inlines_to_html(content[1], base_dir)
            url = html_lib.escape(str(content[2][0]), quote=True)
            parts.append(f'<a href="{url}">{label}</a>')
        elif tag == "Image":
            alt = html_lib.escape(_inline_plain_text(content[1]), quote=True)
            url = str(content[2][0])
            resolved = _resolve_image_bytes(url, base_dir)
            if resolved is not None:
                raw, mime = resolved
                b64 = base64.b64encode(raw).decode("ascii")
                src = f"data:{mime};base64,{b64}"
            else:
                src = html_lib.escape(url, quote=True)
            parts.append(f'<img src="{src}" alt="{alt}"/>')
    return "".join(parts)


def _blocks_to_html(
    blocks: list[dict[str, object]], base_dir: Path | None = None
) -> str:
    parts: list[str] = []
    for block in blocks:
        tag = block.get("t")
        content = block.get("c")
        if tag == "Header":
            level = min(max(int(content[0]), 1), 6)
            parts.append(f"<h{level}>{_inlines_to_html(content[2], base_dir)}</h{level}>")
        elif tag in {"Para", "Plain"}:
            parts.append(f"<p>{_inlines_to_html(content, base_dir)}</p>")
        elif tag == "CodeBlock":
            parts.append(f"<pre><code>{html_lib.escape(str(content[1]))}</code></pre>")
        elif tag == "BlockQuote":
            parts.append(f"<blockquote>{_blocks_to_html(content, base_dir)}</blockquote>")
        elif tag == "BulletList":
            items = "".join(
                f"<li>{_blocks_to_html(item, base_dir)}</li>" for item in content
            )
            parts.append(f"<ul>{items}</ul>")
        elif tag == "OrderedList":
            items = "".join(
                f"<li>{_blocks_to_html(item, base_dir)}</li>" for item in content[1]
            )
            parts.append(f"<ol>{items}</ol>")
        elif tag == "HorizontalRule":
            parts.append("<hr/>")
        elif tag == "RawBlock":
            if str(content[0]).lower() == "html":
                parts.append(str(content[1]))
        elif tag == "Table":
            head_rows = content[3][1] if len(content) > 3 else []
            body_rows = content[4][0][3] if len(content) > 4 and content[4] else []
            thead = ""
            if head_rows:
                ths = "".join(
                    f"<th>{_blocks_to_html(cell[4], base_dir)}</th>"
                    for cell in head_rows[0][1]
                )
                thead = f"<thead><tr>{ths}</tr></thead>"
            tbody_rows = []
            for row in body_rows:
                tds = "".join(
                    f"<td>{_blocks_to_html(cell[4], base_dir)}</td>"
                    for cell in row[1]
                )
                tbody_rows.append(f"<tr>{tds}</tr>")
            tbody = f"<tbody>{''.join(tbody_rows)}</tbody>" if tbody_rows else ""
            parts.append(f"<table>{thead}{tbody}</table>")
    return "\n".join(parts)


def ast_to_html(ast_doc: dict[str, object], base_dir: Path | None = None) -> str:
    """Render a Pandoc JSON AST dictionary into an HTML5 document string."""
    body = _blocks_to_html(list(ast_doc.get("blocks", [])), base_dir=base_dir)
    return f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"/></head><body>{body}</body></html>"


def export_markdown_to_pdf(
    markdown: str,
    output: Path,
    css_text: str | None = None,
    base_dir: Path | None = None,
) -> None:
    """Render Markdown to PDF via PyMuPDF Story with optional CSS styling."""
    import pymupdf

    ast_doc = markdown_to_pandoc_ast(markdown)
    html_str = ast_to_html(ast_doc, base_dir=base_dir)
    combined_css = _DEFAULT_PDF_CSS + ("\n" + css_text if css_text else "")

    output.parent.mkdir(parents=True, exist_ok=True)
    story = pymupdf.Story(html=html_str, user_css=combined_css)
    writer = pymupdf.DocumentWriter(str(output))
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (54, 54, -54, -54)
    more = 1
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev, None)
        writer.end_page()
    writer.close()


def _apply_css_to_docx_run(run, style_props: dict[str, str]) -> None:
    from docx.shared import Pt, RGBColor

    color = _parse_hex_color(style_props.get("color"))
    if color:
        run.font.color.rgb = RGBColor.from_string(color)
    size = _parse_pt_size(style_props.get("font-size"))
    if size:
        run.font.size = Pt(size)
    family = style_props.get("font-family")
    if family:
        run.font.name = family.split(",")[0].strip().strip("\"'")
    if style_props.get("font-weight") == "bold":
        run.bold = True
    if style_props.get("font-style") == "italic":
        run.italic = True


def _add_inlines_to_docx_para(
    para,
    inlines: list[dict[str, object]],
    base_dir: Path | None = None,
    style_props: dict[str, str] | None = None,
    bold: bool = False,
    italic: bool = False,
) -> None:
    from docx.shared import Inches

    for node in inlines:
        tag = node.get("t")
        content = node.get("c")
        if tag == "Str":
            run = para.add_run(str(content))
            if bold:
                run.bold = True
            if italic:
                run.italic = True
            if style_props:
                _apply_css_to_docx_run(run, style_props)
        elif tag == "Space":
            para.add_run(" ")
        elif tag in {"SoftBreak", "LineBreak"}:
            para.add_run("\n")
        elif tag == "Strong":
            _add_inlines_to_docx_para(
                para, content, base_dir, style_props, bold=True, italic=italic
            )
        elif tag == "Emph":
            _add_inlines_to_docx_para(
                para, content, base_dir, style_props, bold=bold, italic=True
            )
        elif tag in {"Code", "Math"}:
            run = para.add_run(str(content[1]))
            run.font.name = "Courier New"
            if bold:
                run.bold = True
            if italic:
                run.italic = True
        elif tag == "Link":
            _add_inlines_to_docx_para(
                para, content[1], base_dir, style_props, bold=bold, italic=italic
            )
        elif tag == "Image":
            resolved = _resolve_image_bytes(str(content[2][0]), base_dir)
            if resolved is not None:
                raw, _ = resolved
                try:
                    run = para.add_run()
                    run.add_picture(BytesIO(raw), width=Inches(5.5))
                except Exception:
                    alt = _inline_plain_text(content[1])
                    if alt:
                        para.add_run(f"[{alt}]")


def _clear_docx_body(doc) -> None:
    body = doc._body._body
    for child in list(body):
        if not child.tag.endswith("}sectPr"):
            body.remove(child)


def _add_docx_blocks(
    doc,
    blocks: list[dict[str, object]],
    css_rules: dict[str, dict[str, str]],
    base_dir: Path | None = None,
) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches

    body_props = css_rules.get("body", {})
    for block in blocks:
        tag = block.get("t")
        content = block.get("c")
        if tag == "Header":
            level = min(max(int(content[0]), 1), 9)
            style_name = f"Heading {level}"
            try:
                para = doc.add_paragraph(style=style_name)
            except KeyError:
                para = doc.add_paragraph()
            props = {**body_props, **css_rules.get(f"h{level}", {})}
            _add_inlines_to_docx_para(para, content[2], base_dir, props)
        elif tag in {"Para", "Plain"}:
            para = doc.add_paragraph()
            props = {**body_props, **css_rules.get("p", {})}
            _add_inlines_to_docx_para(para, content, base_dir, props)
        elif tag == "BulletList":
            for item in content:
                try:
                    para = doc.add_paragraph(style="List Bullet")
                except KeyError:
                    para = doc.add_paragraph()
                    para.add_run("- ")
                if item and item[0].get("t") in {"Para", "Plain"}:
                    _add_inlines_to_docx_para(para, item[0]["c"], base_dir, body_props)
                else:
                    _add_docx_blocks(doc, item, css_rules, base_dir)
        elif tag == "OrderedList":
            for idx, item in enumerate(content[1], start=int(content[0][0])):
                try:
                    para = doc.add_paragraph(style="List Number")
                except KeyError:
                    para = doc.add_paragraph()
                    para.add_run(f"{idx}. ")
                if item and item[0].get("t") in {"Para", "Plain"}:
                    _add_inlines_to_docx_para(para, item[0]["c"], base_dir, body_props)
                else:
                    _add_docx_blocks(doc, item, css_rules, base_dir)
        elif tag == "BlockQuote":
            for inner in content:
                para = doc.add_paragraph()
                para.paragraph_format.left_indent = Inches(0.35)
                if inner.get("t") in {"Para", "Plain"}:
                    _add_inlines_to_docx_para(
                        para, inner["c"], base_dir, body_props, italic=True
                    )
        elif tag == "CodeBlock":
            para = doc.add_paragraph()
            run = para.add_run(str(content[1]))
            run.font.name = "Courier New"
        elif tag == "HorizontalRule":
            para = doc.add_paragraph()
            p_pr = para._p.get_or_add_pPr()
            p_bdr = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            bottom.set(qn("w:val"), "single")
            bottom.set(qn("w:sz"), "6")
            bottom.set(qn("w:space"), "1")
            bottom.set(qn("w:color"), "CCCCCC")
            p_bdr.append(bottom)
            p_pr.append(p_bdr)
        elif tag == "Table":
            head_rows = content[3][1] if len(content) > 3 else []
            body_rows = content[4][0][3] if len(content) > 4 and content[4] else []
            all_rows = list(head_rows) + list(body_rows)
            if not all_rows:
                continue
            ncols = max(len(r[1]) for r in all_rows)
            if ncols == 0:
                continue
            table = doc.add_table(rows=len(all_rows), cols=ncols)
            try:
                table.style = "Table Grid"
            except KeyError:
                pass
            for r_idx, row in enumerate(all_rows):
                is_header = r_idx < len(head_rows)
                for c_idx, cell_node in enumerate(row[1]):
                    cell = table.cell(r_idx, c_idx)
                    cell.text = ""
                    p = cell.paragraphs[0]
                    cell_blocks = cell_node[4]
                    if cell_blocks and cell_blocks[0].get("t") in {"Para", "Plain"}:
                        _add_inlines_to_docx_para(
                            p,
                            cell_blocks[0]["c"],
                            base_dir,
                            body_props,
                            bold=is_header,
                        )


def export_markdown_to_docx(
    markdown: str,
    output: Path,
    template_path: Path | None = None,
    css_text: str | None = None,
    base_dir: Path | None = None,
) -> None:
    """Export Markdown AST to a DOCX file, optionally using a template and CSS."""
    from docx import Document

    doc = Document(str(template_path)) if template_path is not None else Document()
    if template_path is not None:
        _clear_docx_body(doc)

    ast_doc = markdown_to_pandoc_ast(markdown)
    css_rules = parse_css_rules(css_text)
    _add_docx_blocks(doc, list(ast_doc.get("blocks", [])), css_rules, base_dir=base_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output))


def _split_ast_into_slides(blocks: list[dict[str, object]]) -> list[list[dict[str, object]]]:
    has_hr = any(block.get("t") == "HorizontalRule" for block in blocks)
    slides: list[list[dict[str, object]]] = []
    current: list[dict[str, object]] = []
    for block in blocks:
        tag = block.get("t")
        if has_hr and tag == "HorizontalRule":
            if current:
                slides.append(current)
                current = []
            continue
        if not has_hr and tag == "Header" and int(block["c"][0]) in {1, 2} and current:
            slides.append(current)
            current = []
        current.append(block)
    if current:
        slides.append(current)
    return slides or [[]]


def _extract_speaker_note(block: dict[str, object]) -> str | None:
    if block.get("t") != "BlockQuote":
        return None
    text = pandoc_ast_to_gfm({"blocks": block["c"]}).strip()
    m = re.match(r"^(?:\*\*)?Speaker Notes:(?:\*\*)?\s*(.*)$", text, flags=re.DOTALL)
    if not m:
        return None
    return m.group(1).strip()


def _apply_css_to_pptx_run(run, props: dict[str, str]) -> None:
    from pptx.dml.color import RGBColor
    from pptx.util import Pt

    color = _parse_hex_color(props.get("color"))
    if color:
        run.font.color.rgb = RGBColor.from_string(color)
    size = _parse_pt_size(props.get("font-size"))
    if size:
        run.font.size = Pt(size)
    family = props.get("font-family")
    if family:
        run.font.name = family.split(",")[0].strip().strip("\"'")
    if props.get("font-weight") == "bold":
        run.font.bold = True
    if props.get("font-style") == "italic":
        run.font.italic = True


def _add_inlines_to_pptx_para(
    para,
    inlines: list[dict[str, object]],
    props: dict[str, str] | None = None,
    bold: bool = False,
    italic: bool = False,
) -> None:
    for node in inlines:
        tag = node.get("t")
        content = node.get("c")
        if tag == "Str":
            run = para.add_run()
            run.text = str(content)
            if bold:
                run.font.bold = True
            if italic:
                run.font.italic = True
            if props:
                _apply_css_to_pptx_run(run, props)
        elif tag == "Space":
            run = para.add_run()
            run.text = " "
        elif tag in {"SoftBreak", "LineBreak"}:
            run = para.add_run()
            run.text = "\n"
        elif tag == "Strong":
            _add_inlines_to_pptx_para(para, content, props, bold=True, italic=italic)
        elif tag == "Emph":
            _add_inlines_to_pptx_para(para, content, props, bold=bold, italic=True)
        elif tag in {"Code", "Math"}:
            run = para.add_run()
            run.text = str(content[1])
            run.font.name = "Courier New"
        elif tag == "Link":
            _add_inlines_to_pptx_para(para, content[1], props, bold=bold, italic=italic)


def _clear_pptx_slides(prs) -> None:
    sld_id_lst = prs.slides._sldIdLst
    for sld_id in list(sld_id_lst):
        r_id = sld_id.rId
        prs.part.drop_rel(r_id)
        sld_id_lst.remove(sld_id)


def export_markdown_to_pptx(
    markdown: str,
    output: Path,
    template_path: Path | None = None,
    css_text: str | None = None,
    base_dir: Path | None = None,
) -> None:
    """Export Markdown AST (split on `---`) to PPTX, with optional template and CSS."""
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    if template_path is not None:
        prs = Presentation(str(template_path))
        _clear_pptx_slides(prs)
    else:
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)

    css_rules = parse_css_rules(css_text)
    body_props = {**css_rules.get("body", {}), **css_rules.get(".slide", {})}
    title_props = {**body_props, **css_rules.get("h1", {}), **css_rules.get("h2", {})}
    text_props = {**body_props, **css_rules.get("p", {})}

    ast_doc = markdown_to_pandoc_ast(markdown)
    slide_groups = _split_ast_into_slides(list(ast_doc.get("blocks", [])))

    layout_idx = 1 if len(prs.slide_layouts) > 1 else 0
    slide_layout = prs.slide_layouts[layout_idx]

    for group in slide_groups:
        slide = prs.slides.add_slide(slide_layout)
        bg_hex = _parse_hex_color(body_props.get("background-color") or body_props.get("background"))
        if bg_hex:
            fill = slide.background.fill
            fill.solid()
            fill.fore_color.rgb = RGBColor.from_string(bg_hex)

        title_text: str | None = None
        notes: list[str] = []
        body_blocks: list[dict[str, object]] = []
        tables: list[dict[str, object]] = []
        images: list[tuple[bytes, str]] = []

        for block in group:
            note = _extract_speaker_note(block)
            if note is not None:
                notes.append(note)
                continue
            if block.get("t") == "Header" and title_text is None:
                title_text = _inline_plain_text(block["c"][2])
                continue
            if block.get("t") == "Table":
                tables.append(block)
                continue
            if block.get("t") in {"Para", "Plain"}:
                inlines = block["c"]
                if len(inlines) == 1 and inlines[0].get("t") == "Image":
                    resolved = _resolve_image_bytes(str(inlines[0]["c"][2][0]), base_dir)
                    if resolved is not None:
                        images.append(resolved)
                        continue
            body_blocks.append(block)

        if slide.shapes.title is not None and title_text is not None:
            tf = slide.shapes.title.text_frame
            tf.clear()
            p = tf.paragraphs[0]
            run = p.add_run()
            run.text = title_text
            _apply_css_to_pptx_run(run, title_props)

        body_placeholder = None
        for shape in slide.placeholders:
            if shape.placeholder_format.idx == 1:
                body_placeholder = shape
                break

        if body_blocks:
            if body_placeholder is not None:
                tf = body_placeholder.text_frame
                tf.clear()
                first_para = True
            else:
                box = slide.shapes.add_textbox(
                    Inches(0.75), Inches(1.5), Inches(11.8), Inches(5.2)
                )
                tf = box.text_frame
                tf.word_wrap = True
                first_para = True

            def _next_para(level: int = 0):
                nonlocal first_para
                p = tf.paragraphs[0] if first_para else tf.add_paragraph()
                first_para = False
                p.level = level
                return p

            for block in body_blocks:
                tag = block.get("t")
                content = block.get("c")
                if tag == "Header":
                    p = _next_para(0)
                    _add_inlines_to_pptx_para(p, content[2], title_props, bold=True)
                elif tag in {"Para", "Plain"}:
                    p = _next_para(0)
                    _add_inlines_to_pptx_para(p, content, text_props)
                elif tag == "BulletList":
                    for item in content:
                        p = _next_para(0)
                        if item and item[0].get("t") in {"Para", "Plain"}:
                            _add_inlines_to_pptx_para(p, item[0]["c"], text_props)
                elif tag == "OrderedList":
                    for idx, item in enumerate(content[1], start=int(content[0][0])):
                        p = _next_para(0)
                        r = p.add_run()
                        r.text = f"{idx}. "
                        _apply_css_to_pptx_run(r, text_props)
                        if item and item[0].get("t") in {"Para", "Plain"}:
                            _add_inlines_to_pptx_para(p, item[0]["c"], text_props)
                elif tag == "CodeBlock":
                    p = _next_para(0)
                    r = p.add_run()
                    r.text = str(content[1])
                    r.font.name = "Courier New"
                    r.font.size = Pt(12)
                elif tag == "BlockQuote":
                    for inner in content:
                        if inner.get("t") in {"Para", "Plain"}:
                            p = _next_para(0)
                            _add_inlines_to_pptx_para(p, inner["c"], text_props, italic=True)
        elif body_placeholder is not None and (tables or images):
            sp = body_placeholder._element
            sp.getparent().remove(sp)

        top_y = Inches(4.0 if body_blocks else 1.6)
        for tbl_block in tables:
            content = tbl_block["c"]
            head_rows = content[3][1] if len(content) > 3 else []
            body_rows = content[4][0][3] if len(content) > 4 and content[4] else []
            all_rows = list(head_rows) + list(body_rows)
            if not all_rows:
                continue
            ncols = max(len(r[1]) for r in all_rows)
            if ncols == 0:
                continue
            shape = slide.shapes.add_table(
                len(all_rows), ncols, Inches(0.75), top_y, Inches(11.8), Inches(0.4 * len(all_rows))
            )
            tbl = shape.table
            for r_idx, row in enumerate(all_rows):
                for c_idx, cell_node in enumerate(row[1]):
                    cell = tbl.cell(r_idx, c_idx)
                    cell.text = pandoc_ast_to_gfm({"blocks": cell_node[4]}).strip()
            top_y += Inches(0.45 * len(all_rows) + 0.2)

        for img_bytes, _ in images:
            try:
                slide.shapes.add_picture(
                    BytesIO(img_bytes), Inches(1.5), top_y, height=Inches(3.2)
                )
                top_y += Inches(3.4)
            except Exception:
                pass

        if notes:
            notes_tf = slide.notes_slide.notes_text_frame
            notes_tf.text = "\n\n".join(notes)

    output.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output))


def _coerce_excel_value(raw: str):
    if raw == "":
        return ""
    if raw.startswith("="):
        return raw
    stripped = raw.strip()
    if re.fullmatch(r"-?(?:0|[1-9]\d*)", stripped):
        try:
            return int(stripped)
        except ValueError:
            return raw
    if re.fullmatch(r"-?(?:0|[1-9]\d*)\.\d+", stripped):
        try:
            return float(stripped)
        except ValueError:
            return raw
    return raw


def _apply_css_to_excel_cell(cell, props: dict[str, str]) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    if not props:
        return
    bg = _parse_hex_color(props.get("background-color") or props.get("background"))
    if bg:
        cell.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")

    font_kwargs: dict[str, object] = {}
    fg = _parse_hex_color(props.get("color"))
    if fg:
        font_kwargs["color"] = fg
    if props.get("font-weight") == "bold":
        font_kwargs["bold"] = True
    if props.get("font-style") == "italic":
        font_kwargs["italic"] = True
    size = _parse_pt_size(props.get("font-size"))
    if size:
        font_kwargs["size"] = size
    family = props.get("font-family")
    if family:
        font_kwargs["name"] = family.split(",")[0].strip().strip("\"'")
    if font_kwargs:
        cell.font = Font(**font_kwargs)

    h_align = props.get("text-align")
    v_align = props.get("vertical-align")
    if h_align or v_align:
        cell.alignment = Alignment(
            horizontal=h_align if h_align in {"left", "center", "right"} else None,
            vertical=v_align if v_align in {"top", "center", "bottom"} else None,
        )

    border_spec = props.get("border")
    if border_spec:
        b_color = "D0D7DE"
        for tok in border_spec.split():
            parsed = _parse_hex_color(tok)
            if parsed:
                b_color = parsed
                break
        side = Side(style="thin", color=b_color)
        cell.border = Border(left=side, right=side, top=side, bottom=side)

    num_fmt = props.get("number-format") or props.get("--number-format")
    if num_fmt:
        cell.number_format = num_fmt.strip("\"'")


def _write_sheet_rows(
    ws,
    rows: list[list[str]],
    css_rules: dict[str, dict[str, str]],
) -> None:
    from openpyxl.utils import get_column_letter

    table_props = css_rules.get("table", {})
    th_props = {**table_props, **css_rules.get("thead", {}), **css_rules.get("th", {})}
    td_props = {**table_props, **css_rules.get("tbody", {}), **css_rules.get("td", {})}
    even_props = css_rules.get("tr:nth-child(even)", {})
    odd_props = css_rules.get("tr:nth-child(odd)", {})

    col_widths: dict[int, float] = {}
    for r_idx, row in enumerate(rows, start=1):
        for c_idx, raw_val in enumerate(row, start=1):
            val = _coerce_excel_value(raw_val)
            cell = ws.cell(row=r_idx, column=c_idx, value=val)
            col_props = {
                **css_rules.get(f"col:nth-child({c_idx})", {}),
                **css_rules.get(f".col-{c_idx}", {}),
            }
            if r_idx == 1:
                merged = {**th_props, **col_props}
                if not css_rules:
                    merged.setdefault("font-weight", "bold")
                    merged.setdefault("background-color", "#F6F8FA")
            else:
                row_stripe = even_props if r_idx % 2 == 0 else odd_props
                merged = {**td_props, **row_stripe, **col_props}
            _apply_css_to_excel_cell(cell, merged)

            text_len = len(str(val))
            col_widths[c_idx] = max(col_widths.get(c_idx, 8), min(text_len + 4, 50))

    for c_idx, width in col_widths.items():
        col_props = {
            **css_rules.get(f"col:nth-child({c_idx})", {}),
            **css_rules.get(f".col-{c_idx}", {}),
        }
        w_spec = col_props.get("width")
        if w_spec:
            m = re.match(r"^(\d+(?:\.\d+)?)\s*(?:ch|px)?$", w_spec.strip())
            if m:
                val = float(m.group(1))
                width = val / 7.5 if "px" in w_spec else val
        ws.column_dimensions[get_column_letter(c_idx)].width = width


def export_csv_to_xlsx(
    source: Path,
    output: Path,
    css_text: str | None = None,
    template_path: Path | None = None,
) -> None:
    """Convert a CSV file into a styled XLSX workbook."""
    import openpyxl

    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))

    wb = openpyxl.load_workbook(str(template_path)) if template_path is not None else openpyxl.Workbook()
    ws = wb.active
    if template_path is None:
        ws.title = source.stem[:31] or "Sheet1"
    _write_sheet_rows(ws, rows, parse_css_rules(css_text))
    output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output))


def export_markdown_to_xlsx(
    markdown: str,
    output: Path,
    css_text: str | None = None,
    template_path: Path | None = None,
) -> None:
    """Extract Markdown tables into XLSX sheets with optional template and CSS."""
    import openpyxl

    ast_doc = markdown_to_pandoc_ast(markdown)
    tables = [b for b in ast_doc.get("blocks", []) if b.get("t") == "Table"]
    if not tables:
        raise ValueError("no Markdown tables found to export to XLSX")

    wb = openpyxl.load_workbook(str(template_path)) if template_path is not None else openpyxl.Workbook()
    css_rules = parse_css_rules(css_text)

    for idx, tbl in enumerate(tables):
        content = tbl["c"]
        head_rows = content[3][1] if len(content) > 3 else []
        body_rows = content[4][0][3] if len(content) > 4 and content[4] else []
        rows: list[list[str]] = []
        for row in list(head_rows) + list(body_rows):
            rows.append(
                [pandoc_ast_to_gfm({"blocks": cell[4]}).strip() for cell in row[1]]
            )
        ws = wb.active if idx == 0 else wb.create_sheet(title=f"Table {idx + 1}")
        _write_sheet_rows(ws, rows, css_rules)

    output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output))


def convert_xlsx(source: Path, password: str | None = None) -> str:
    """Convert an XLSX workbook to GitHub Flavored Markdown tables per sheet."""
    import openpyxl

    wb = open_office_source(
        source, password, lambda src: openpyxl.load_workbook(src, data_only=True)
    )
    sections: list[str] = []
    for name in wb.sheetnames:
        ws = wb[name]
        rows: list[list[str]] = []
        for row in ws.iter_rows(values_only=True):
            str_row = ["" if cell is None else str(cell) for cell in row]
            if any(cell.strip() for cell in str_row):
                rows.append(str_row)
        if not rows:
            continue
        table_md = markdown_table(rows)
        if table_md:
            sections.append(f"## Sheet: {name}\n\n{table_md}")
    return "\n\n".join(sections) + ("\n" if sections else "")
