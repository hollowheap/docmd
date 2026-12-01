"""DOCX and PPTX converters, including review comments and tracked changes."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path

from .config import CorruptDocumentError, EncryptedDocumentError, IMAGE_MIME_TYPES, resolve_hook
from .verify import markdown_table


def open_office_source(source: Path, password: str | None, opener):
    import msoffcrypto
    from msoffcrypto.exceptions import FileFormatError

    try:
        with source.open("rb") as handle:
            try:
                office = msoffcrypto.OfficeFile(handle)
            except FileFormatError:
                office = None
            if office is not None and office.is_encrypted():
                if not password:
                    raise EncryptedDocumentError(f"encrypted document: {source}")
                try:
                    office.load_key(password=password)
                    decrypted = BytesIO()
                    office.decrypt(decrypted)
                except Exception as exc:
                    raise EncryptedDocumentError(f"invalid password: {source}") from exc
                decrypted.seek(0)
                return opener(decrypted)
            handle.seek(0)
            return opener(handle)
    except EncryptedDocumentError:
        raise
    except (FileNotFoundError, PermissionError):
        raise
    except Exception as exc:
        raise CorruptDocumentError(f"corrupt document: {source}") from exc


def pptx_table_rows(table) -> list[list[str]]:
    rows: list[list[str]] = []
    for row_index in range(len(table.rows)):
        row: list[str] = []
        for column_index in range(len(table.columns)):
            cell = table.cell(row_index, column_index)
            text = "" if cell.is_spanned else cell.text
            row.append(text)
        rows.append(row)
    return rows


def _format_comment_blockquote(kind: str, author: str, text: str) -> str:
    label = f"[{kind} - {author}]" if author else f"[{kind}]"
    lines = [line.rstrip() for line in text.strip().splitlines()]
    if not lines:
        return f"> *{label}*"
    out = [f"> *{label}*: {lines[0]}"]
    out.extend(f"> {line}" if line else ">" for line in lines[1:])
    return "\n".join(out)


def convert_docx(source: Path, include_images: bool, password: str | None = None) -> str:
    from docx import Document
    from docx.oxml import parse_xml
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx.text.run import Run

    opener_fn = resolve_hook("open_office_source", open_office_source)
    document = opener_fn(source, password, Document)
    content = list(document.iter_inner_content())
    paragraphs = [block for block in content if isinstance(block, Paragraph)]

    def style_size(style) -> float | None:
        seen = set()
        while style is not None and id(style) not in seen:
            seen.add(id(style))
            if style.font.size is not None:
                return style.font.size.pt
            style = style.base_style
        return None

    def run_size(run, paragraph) -> float | None:
        if run.font.size is not None:
            return run.font.size.pt
        return style_size(paragraph.style)

    def is_bold(paragraph) -> bool:
        runs = [run for run in paragraph.runs if run.text.strip()]
        if not runs:
            return False
        for run in runs:
            bold = run.bold
            if bold is None:
                style = paragraph.style
                seen = set()
                while (
                    style is not None
                    and id(style) not in seen
                    and style.font.bold is None
                ):
                    seen.add(id(style))
                    style = style.base_style
                bold = style.font.bold if style is not None else None
            if not bold:
                return False
        return True

    def paragraph_size(paragraph) -> float | None:
        sizes = []
        for run in paragraph.runs:
            if not run.text.strip():
                continue
            size = run_size(run, paragraph)
            if size is not None:
                sizes.append(size)
        return max(sizes) if sizes else None

    def is_list(paragraph) -> bool:
        name = getattr(getattr(paragraph, "style", None), "name", None) or ""
        style = name.lower()
        return style.startswith("list bullet") or style.startswith("list number")

    def heading_level(paragraph) -> int | None:
        name = getattr(getattr(paragraph, "style", None), "name", None) or ""
        style = name.lower()
        if not style.startswith("heading "):
            return None
        try:
            return min(max(int(style.split()[-1]), 1), 6)
        except ValueError:
            return None

    body_sizes = []
    for paragraph in paragraphs:
        if heading_level(paragraph) is not None or is_bold(paragraph):
            continue
        size = paragraph_size(paragraph)
        if size is not None:
            body_sizes.append(size)
    if body_sizes:
        body_size = max(set(body_sizes), key=body_sizes.count)
    else:
        try:
            body_size = style_size(document.styles["Normal"]) or 11.0
        except KeyError:
            body_size = 11.0

    heading_sizes: dict[float, int] = {}
    for level in range(1, 7):
        try:
            size = style_size(document.styles[f"Heading {level}"])
            if size is not None:
                heading_sizes.setdefault(size, level)
        except KeyError:
            pass

    promoted_sizes = []
    for paragraph in paragraphs:
        if heading_level(paragraph) is not None or is_list(paragraph):
            continue
        size = paragraph_size(paragraph)
        if size is not None and size > body_size + 0.5 and is_bold(paragraph):
            promoted_sizes.append(size)

    promoted_levels: dict[float, int] = {}
    next_level = 1
    for size in sorted(set(promoted_sizes), reverse=True):
        level = heading_sizes.get(size)
        if level is None:
            level = min(next_level, 6)
            next_level += 1
        promoted_levels[size] = level

    footnote_texts: dict[str, str] = {}
    endnote_texts: dict[str, str] = {}
    comments_map: dict[str, tuple[str, str]] = {}

    def load_notes(part_name: str, target: dict[str, str]) -> None:
        for part in document.part.package.iter_parts():
            if str(part.partname) != part_name:
                continue
            try:
                root = parse_xml(part.blob)
            except Exception:
                return
            for kind in ("footnote", "endnote"):
                for note in root.findall(qn(f"w:{kind}")):
                    note_id = note.get(qn("w:id"))
                    text = " ".join(
                        node.text or "" for node in note.iter(qn("w:t"))
                    ).strip()
                    if note_id and text:
                        target[str(note_id)] = text
            return

    def load_comments() -> None:
        for part in document.part.package.iter_parts():
            if str(part.partname) != "/word/comments.xml":
                continue
            try:
                root = parse_xml(part.blob)
            except Exception:
                return
            for comment in root.findall(qn("w:comment")):
                cid = comment.get(qn("w:id"))
                author = str(comment.get(qn("w:author")) or "").strip()
                text = " ".join(
                    node.text or "" for node in comment.iter(qn("w:t"))
                ).strip()
                if cid and text:
                    comments_map[str(cid)] = (author, text)
            return

    load_notes("/word/footnotes.xml", footnote_texts)
    load_notes("/word/endnotes.xml", endnote_texts)
    load_comments()

    used_notes: list[tuple[int, str]] = []
    note_numbers: dict[tuple[str, str], int] = {}
    emitted_comments: set[str] = set()

    def note_marker(kind: str, note_id: str) -> str:
        key = (kind, note_id)
        if key not in note_numbers:
            number = len(note_numbers) + 1
            note_numbers[key] = number
            source_map = footnote_texts if kind == "footnote" else endnote_texts
            used_notes.append((number, source_map[note_id]))
        return f"[^{note_numbers[key]}]"

    numbering: dict[tuple[str, int], tuple[str, int]] = {}
    try:
        numbering_root = document.part.numbering_part.element
        abstract_levels: dict[str, dict[int, tuple[str, int]]] = {}
        for abstract in numbering_root.findall(qn("w:abstractNum")):
            abstract_id = abstract.get(qn("w:abstractNumId"))
            levels: dict[int, tuple[str, int]] = {}
            for level in abstract.findall(qn("w:lvl")):
                level_id = int(level.get(qn("w:ilvl")) or 0)
                fmt_element = level.find(qn("w:numFmt"))
                start_element = level.find(qn("w:start"))
                fmt = (
                    fmt_element.get(qn("w:val"))
                    if fmt_element is not None
                    else "decimal"
                )
                start = (
                    int(start_element.get(qn("w:val")) or 1)
                    if start_element is not None
                    else 1
                )
                levels[level_id] = (fmt or "decimal", start)
            if abstract_id is not None:
                abstract_levels[str(abstract_id)] = levels
        for num in numbering_root.findall(qn("w:num")):
            num_id = num.get(qn("w:numId"))
            reference = num.find(qn("w:abstractNumId"))
            if num_id is None or reference is None:
                continue
            levels = abstract_levels.get(str(reference.get(qn("w:val"))), {})
            for level_id, (fmt, start) in levels.items():
                numbering[(str(num_id), level_id)] = (fmt, start)
    except Exception:
        numbering = {}

    def list_info(paragraph) -> tuple[str | None, int, str, int] | None:
        style_name = getattr(getattr(paragraph, "style", None), "name", None) or ""
        style_lower = style_name.lower()
        num_id: str | None = None
        level_id = 0
        p_pr = paragraph._p.pPr
        num_pr = p_pr.numPr if p_pr is not None else None
        if num_pr is not None:
            if num_pr.numId is not None:
                num_id = str(num_pr.numId.val)
            if num_pr.ilvl is not None:
                level_id = int(num_pr.ilvl.val)
        if num_id is not None:
            fmt, start = numbering.get((num_id, level_id), ("decimal", 1))
            return num_id, level_id, fmt, start
        if style_lower.startswith("list bullet"):
            return None, 0, "bullet", 1
        if style_lower.startswith("list number"):
            return None, 0, "decimal", 1
        return None

    def format_run(run) -> str:
        text = run.text
        if not text or not text.strip():
            return text
        name = (run.font.name or "").lower()
        if any(token in name for token in ("consol", "courier", "mono", "code", "menlo")):
            fence = "``" if "`" in text else "`"
            text = f"{fence}{text}{fence}"
        if run.italic:
            text = f"*{text}*"
        if run.bold:
            text = f"**{text}**"
        if run.font.strike:
            text = f"~~{text}~~"
        return text

    def paragraph_markdown(paragraph) -> str:
        parts: list[str] = []
        for child in paragraph._p.iterchildren():
            if child.tag == qn("w:r"):
                parts.append(format_run(Run(child, paragraph)))
                for kind, reference_tag in (
                    ("footnote", "w:footnoteReference"),
                    ("endnote", "w:endnoteReference"),
                ):
                    for reference in child.iter(qn(reference_tag)):
                        note_id = reference.get(qn("w:id"))
                        source_map = (
                            footnote_texts if kind == "footnote" else endnote_texts
                        )
                        if note_id and str(note_id) in source_map:
                            parts.append(note_marker(kind, str(note_id)))
            elif child.tag == qn("w:hyperlink"):
                relation_id = child.get(qn("r:id"))
                target = None
                if relation_id:
                    relation = document.part.rels.get(relation_id)
                    target = getattr(relation, "target_ref", None)
                link_text = "".join(
                    node.text or "" for node in child.iter(qn("w:t"))
                )
                if link_text:
                    parts.append(
                        f"[{link_text}]({target})" if target else link_text
                    )
            elif child.tag == qn("w:ins"):
                for run_element in child.iter(qn("w:r")):
                    parts.append(format_run(Run(run_element, paragraph)))
                    for kind, reference_tag in (
                        ("footnote", "w:footnoteReference"),
                        ("endnote", "w:endnoteReference"),
                    ):
                        for reference in run_element.iter(qn(reference_tag)):
                            note_id = reference.get(qn("w:id"))
                            source_map = (
                                footnote_texts
                                if kind == "footnote"
                                else endnote_texts
                            )
                            if note_id and str(note_id) in source_map:
                                parts.append(note_marker(kind, str(note_id)))
            elif child.tag == qn("w:del"):
                del_text = "".join(
                    node.text or "" for node in child.iter(qn("w:delText"))
                ).strip()
                if del_text:
                    parts.append(f"~~{del_text}~~")
        return "".join(parts).strip()

    def paragraph_comment_ids(element) -> list[str]:
        ids: list[str] = []
        for tag in ("w:commentReference", "w:commentRangeEnd"):
            for node in element.iter(qn(tag)):
                cid = node.get(qn("w:id"))
                if cid and str(cid) in comments_map and str(cid) not in ids:
                    ids.append(str(cid))
        return ids

    def append_images(element, target: list[str]) -> None:
        if not include_images:
            return
        seen: set[str] = set()
        for blip in element.xpath(".//a:blip"):
            relation_id = blip.get(qn("r:embed"))
            if (
                relation_id is None
                or relation_id in seen
                or relation_id not in document.part.related_parts
            ):
                continue
            seen.add(relation_id)
            image = document.part.related_parts[relation_id]
            if not getattr(image, "blob", None):
                continue
            encoded = base64.b64encode(image.blob).decode("ascii")
            target.append(f"![](data:{image.content_type};base64,{encoded})")

    def table_rows(table) -> list[list[str]]:
        rows: list[list[str]] = []
        for row in table.rows:
            values: list[str] = []
            previous = None
            for cell in row.cells:
                text = cell.text
                tc_pr = cell._tc.tcPr
                if tc_pr is not None:
                    vertical = tc_pr.find(qn("w:vMerge"))
                    if vertical is not None and vertical.get(qn("w:val")) != "restart":
                        text = ""
                if cell._tc is previous:
                    text = ""
                previous = cell._tc
                values.append(text)
            rows.append(values)
        return rows

    blocks: list[str] = []
    list_counters: dict[tuple[str, int], int] = {}
    for block in content:
        if isinstance(block, Paragraph):
            text = block.text.strip()
            markdown_text = paragraph_markdown(block)
            info = list_info(block)
            if text or markdown_text:
                level = heading_level(block)
                if level is None and info is None:
                    size = paragraph_size(block)
                    if size is not None and is_bold(block):
                        level = promoted_levels.get(size)
                if level is not None:
                    blocks.append(f"{'#' * level} {text}")
                    list_counters.clear()
                elif info is not None:
                    num_id, level_id, fmt, start = info
                    key = (num_id or "style", level_id)
                    if fmt == "bullet":
                        marker = "-"
                    else:
                        if key not in list_counters:
                            list_counters[key] = start - 1
                        list_counters[key] += 1
                        marker = f"{list_counters[key]}."
                    blocks.append(
                        f"{'  ' * level_id}{marker} {markdown_text or text}"
                    )
                else:
                    blocks.append(markdown_text or text)
                    list_counters.clear()
            for cid in paragraph_comment_ids(block._p):
                if cid not in emitted_comments:
                    emitted_comments.add(cid)
                    author, ctext = comments_map[cid]
                    blocks.append(_format_comment_blockquote("Comment", author, ctext))
            append_images(block._p, blocks)
        elif isinstance(block, Table):
            table = markdown_table(table_rows(block))
            if table:
                blocks.append("\n".join(table))
            for cid in paragraph_comment_ids(block._tbl):
                if cid not in emitted_comments:
                    emitted_comments.add(cid)
                    author, ctext = comments_map[cid]
                    blocks.append(_format_comment_blockquote("Comment", author, ctext))
            append_images(block._tbl, blocks)

    for cid, (author, ctext) in comments_map.items():
        if cid not in emitted_comments:
            blocks.append(_format_comment_blockquote("Comment", author, ctext))

    if used_notes:
        blocks.append(
            "\n".join(f"[^{number}]: {text}" for number, text in used_notes)
        )

    return "\n\n".join(blocks) + ("\n" if blocks else "")


def convert_pptx(source: Path, include_images: bool, password: str | None = None) -> str:
    import xml.etree.ElementTree as ET
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    opener_fn = resolve_hook("open_office_source", open_office_source)
    presentation = opener_fn(source, password, Presentation)
    slides = list(presentation.slides)
    blocks: list[str] = []

    authors_by_id: dict[str, str] = {}
    comments_by_part: dict[str, list[tuple[str, str]]] = {}
    try:
        for part in presentation.part.package.iter_parts():
            pname = str(part.partname)
            if pname == "/ppt/commentAuthors.xml":
                root = ET.fromstring(part.blob)
                for author_el in root.iter():
                    if author_el.tag.endswith("}cmAuthor"):
                        aid = author_el.attrib.get("id")
                        name = author_el.attrib.get("name", "").strip()
                        if aid is not None and name:
                            authors_by_id[str(aid)] = name
            elif pname.startswith("/ppt/comments/comment") and pname.endswith(".xml"):
                root = ET.fromstring(part.blob)
                slide_comments: list[tuple[str, str]] = []
                for cm in root.iter():
                    if cm.tag.endswith("}cm"):
                        aid = str(cm.attrib.get("authorId", ""))
                        text_parts = [
                            node.text or ""
                            for node in cm.iter()
                            if node.tag.endswith("}text")
                        ]
                        ctext = " ".join(p.strip() for p in text_parts if p.strip()).strip()
                        if ctext:
                            slide_comments.append((aid, ctext))
                if slide_comments:
                    comments_by_part[pname] = slide_comments
    except Exception:
        authors_by_id = {}
        comments_by_part = {}

    def collect_shapes(shape_list):
        items = []
        for shp in shape_list:
            if (
                getattr(shp, "shape_type", None) == MSO_SHAPE_TYPE.GROUP
                and hasattr(shp, "shapes")
            ):
                items.extend(collect_shapes(shp.shapes))
            else:
                items.append(shp)
        return items

    def shape_box(shape):
        top = getattr(shape, "top", None)
        left = getattr(shape, "left", None)
        width = getattr(shape, "width", None)
        height = getattr(shape, "height", None)
        top = 0 if top is None else int(top)
        left = 0 if left is None else int(left)
        width = 0 if width is None else int(width)
        height = 0 if height is None else int(height)
        return top, left, top + height, left + width

    def visual_order(shapes):
        band = 228_600  # a quarter inch in EMU
        return sorted(
            shapes,
            key=lambda shape: (
                shape_box(shape)[0] // band,
                shape_box(shape)[1],
            ),
        )

    def format_pptx_run(run) -> str:
        text = run.text
        if not text or not text.strip():
            return text
        if run.font.name and any(
            token in run.font.name.lower()
            for token in ("consol", "courier", "mono", "code", "menlo")
        ):
            text = f"`{text}`"
        if run.font.italic:
            text = f"*{text}*"
        if run.font.bold:
            text = f"**{text}**"
        return text

    def text_frame_blocks(text_frame) -> list[str]:
        lines: list[str] = []
        for paragraph in text_frame.paragraphs:
            text = "".join(format_pptx_run(run) for run in paragraph.runs).strip()
            if not text:
                continue
            level = max(0, int(getattr(paragraph, "level", 0) or 0))
            bullet = False
            p_pr = getattr(paragraph._p, "pPr", None)
            if p_pr is not None:
                bullet = bool(
                    p_pr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}buChar")
                    is not None
                    or p_pr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}buAutoNum")
                    is not None
                )
            if level > 0 or bullet:
                lines.append(f"{'  ' * level}- {text}")
            else:
                lines.append(text)
        return lines

    def chart_table(chart) -> list[str]:
        try:
            plot = chart.plots[0]
            categories = [str(category) for category in plot.categories]
            series = list(plot.series)
        except (AttributeError, IndexError, ValueError):
            return []
        if not series:
            return []
        rows = [["Category", *[str(s.name or f"Series {i}") for i, s in enumerate(series, 1)]]]
        for index, category in enumerate(categories):
            values = []
            for item in series:
                try:
                    value = item.values[index]
                except (IndexError, TypeError):
                    value = ""
                if value is None:
                    values.append("")
                elif isinstance(value, float) and value.is_integer():
                    values.append(str(int(value)))
                else:
                    values.append(str(value))
            rows.append([category, *values])
        return markdown_table(rows)

    def smartart_text(shape) -> list[str]:
        element = getattr(shape, "element", None)
        if element is None:
            return []
        texts = [node.text or "" for node in element.iter() if node.tag.endswith("}t")]
        return [text.strip() for text in texts if text.strip()]

    for index, slide in enumerate(slides, 1):
        title_shape = slide.shapes.title
        title = title_shape.text.strip() if title_shape is not None else ""
        heading = f"## Slide {index}"
        if title:
            heading += f": {title}"
        blocks.append(heading)

        ordered_shapes = visual_order(list(slide.shapes))
        for top_shape in ordered_shapes:
            for shape in collect_shapes([top_shape]):
                if title_shape is not None and shape.shape_id == title_shape.shape_id:
                    continue
                handled = False
                if getattr(shape, "has_text_frame", False):
                    text_lines = text_frame_blocks(shape.text_frame)
                    if text_lines:
                        blocks.append("\n".join(text_lines))
                        handled = True
                if getattr(shape, "has_table", False):
                    table = markdown_table(pptx_table_rows(shape.table))
                    if table:
                        blocks.append("\n".join(table))
                        handled = True
                if getattr(shape, "has_chart", False):
                    table = chart_table(shape.chart)
                    if table:
                        blocks.append("\n".join(table))
                        handled = True
                smartart = smartart_text(shape)
                if (
                    smartart
                    and not getattr(shape, "has_text_frame", False)
                    and not getattr(shape, "has_table", False)
                    and not getattr(shape, "has_chart", False)
                ):
                    blocks.append("\n".join(f"- {text}" for text in smartart))
                    handled = True
                if (
                    include_images
                    and getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.PICTURE
                ):
                    try:
                        image = shape.image
                    except (KeyError, ValueError):
                        image = None
                    if image is not None and getattr(image, "blob", None):
                        extension = (image.ext or "").lower()
                        mime_type = image.content_type or IMAGE_MIME_TYPES.get(
                            extension,
                            f"image/{extension}" if extension else "image/png",
                        )
                        encoded = base64.b64encode(image.blob).decode("ascii")
                        blocks.append(f"![](data:{mime_type};base64,{encoded})")
                    handled = True
                shape_type = getattr(shape, "shape_type", None)
                safe_types = {
                    MSO_SHAPE_TYPE.AUTO_SHAPE,
                    MSO_SHAPE_TYPE.TEXT_BOX,
                    MSO_SHAPE_TYPE.PLACEHOLDER,
                    MSO_SHAPE_TYPE.PICTURE,
                    MSO_SHAPE_TYPE.LINE,
                    MSO_SHAPE_TYPE.FREEFORM,
                    None,
                }
                if not handled and shape_type not in safe_types:
                    type_name = getattr(shape_type, "name", str(shape_type))
                    blocks.append(
                        f"<!-- docmd: omitted {type_name} shape on slide {index} -->"
                    )

        if comments_by_part and hasattr(slide, "part"):
            for rel in slide.part.rels.values():
                target_part = getattr(rel, "target_part", None)
                if target_part is not None:
                    pname = str(target_part.partname)
                    for aid, ctext in comments_by_part.get(pname, []):
                        author = authors_by_id.get(aid, "")
                        blocks.append(
                            _format_comment_blockquote("Slide Comment", author, ctext)
                        )

        if slide.has_notes_slide:
            notes_frame = getattr(slide.notes_slide, "notes_text_frame", None)
            notes = notes_frame.text.strip() if notes_frame is not None else ""
            if notes:
                note_lines = notes.splitlines()
                quoted = [f"> **Speaker Notes:** {note_lines[0]}"]
                quoted.extend(f"> {line}" for line in note_lines[1:])
                blocks.append("\n".join(quoted))
        if index < len(slides):
            blocks.append("---")

    return "\n\n".join(blocks) + ("\n" if blocks else "")
