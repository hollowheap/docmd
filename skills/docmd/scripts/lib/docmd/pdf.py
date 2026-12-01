"""PDF extraction, single-pass rendering, layout semantics, math recovery, and annotations."""

from __future__ import annotations

import base64
import re
from pathlib import Path

from .config import (
    BudgetError,
    CorruptDocumentError,
    EncryptedDocumentError,
    IMAGE_MIME_TYPES,
    IMAGE_TEXT_PREFIX,
    LIST_ITEM_RE,
    OcrError,
    log_info,
    log_warning,
    resolve_hook,
)
from .ocr import (
    OcrEngine,
    cached_image_ocr,
    describe_image_with_vlm,
    extract_layout_blocks,
    load_layout_engine,
    load_ocr_engine,
    ocr_pdf_page,
    order_lines_by_layout,
    order_pdf_lines,
    page_image_coverage,
)
from .verify import (
    markdown_table,
    matches_any,
    normalize_text,
    token_similarity,
)

UNICODE_MATH_TO_LATEX = {
    "α": r"\alpha",
    "β": r"\beta",
    "γ": r"\gamma",
    "δ": r"\delta",
    "ε": r"\epsilon",
    "ζ": r"\zeta",
    "η": r"\eta",
    "θ": r"\theta",
    "λ": r"\lambda",
    "μ": r"\mu",
    "π": r"\pi",
    "ρ": r"\rho",
    "σ": r"\sigma",
    "τ": r"\tau",
    "φ": r"\phi",
    "ω": r"\omega",
    "Δ": r"\Delta",
    "Σ": r"\Sigma",
    "Π": r"\Pi",
    "Ω": r"\Omega",
    "∑": r"\sum",
    "∏": r"\prod",
    "∫": r"\int",
    "√": r"\sqrt",
    "∂": r"\partial",
    "∇": r"\nabla",
    "∞": r"\infty",
    "±": r"\pm",
    "×": r"\times",
    "÷": r"\div",
    "≤": r"\le",
    "≥": r"\ge",
    "≠": r"\ne",
    "≈": r"\approx",
    "≡": r"\equiv",
    "→": r"\to",
    "⇒": r"\Rightarrow",
    "∈": r"\in",
    "∉": r"\notin",
    "⊂": r"\subset",
    "⊆": r"\subseteq",
    "∪": r"\cup",
    "∩": r"\cap",
    "∀": r"\forall",
    "∃": r"\exists",
    "²": "^2",
    "³": "^3",
    "¹": "^1",
    "⁰": "^0",
    "⁴": "^4",
    "⁵": "^5",
    "⁶": "^6",
    "⁷": "^7",
    "⁸": "^8",
    "⁹": "^9",
}
_MATH_CHAR_RE = re.compile(
    "[" + re.escape("".join(UNICODE_MATH_TO_LATEX)) + "]"
)


def recover_math_text(text: str) -> str:
    """Convert Unicode math symbols and superscripts into LaTeX notation."""
    if not _MATH_CHAR_RE.search(text):
        return text
    converted = _MATH_CHAR_RE.sub(
        lambda m: UNICODE_MATH_TO_LATEX[m.group(0)] + " ", text
    )
    return " ".join(converted.split())


def open_pdf(source: Path, password: str | None = None):
    import pymupdf

    try:
        document = pymupdf.open(source)
    except (FileNotFoundError, PermissionError):
        raise
    except Exception as exc:
        raise CorruptDocumentError(f"corrupt document: {source}") from exc

    if document.needs_pass:
        if not password:
            document.close()
            raise EncryptedDocumentError(f"encrypted document: {source}")
        if not document.authenticate(password):
            document.close()
            raise EncryptedDocumentError(f"invalid password: {source}")
    return document


def extract_pdf_spans(source: Path, password: str | None = None) -> list[dict[str, object]]:
    document = open_pdf(source, password)
    spans: list[dict[str, object]] = []
    try:
        for page in document:
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        spans.append(
                            {
                                "text": span["text"],
                                "size": span["size"],
                                "bbox": span["bbox"],
                                "page": page.number,
                            }
                        )
    finally:
        document.close()
    return spans


def _line_link(page_links: list[dict[str, object]], bbox) -> str | None:
    cx = (bbox[0] + bbox[2]) / 2
    cy = (bbox[1] + bbox[3]) / 2
    for link in page_links:
        uri = link.get("uri")
        rect = link.get("from")
        if not uri or rect is None:
            continue
        if (
            rect.x0 - 2 <= cx <= rect.x1 + 2
            and rect.y0 - 2 <= cy <= rect.y1 + 2
        ):
            return str(uri)
    return None


def _render_page_once(
    page,
    dpi: int,
    max_image_pixels: int | None = None,
    cache: dict[int, tuple[object, bytes]] | None = None,
) -> tuple[object, bytes] | None:
    if cache is not None and page.number in cache:
        return cache[page.number]
    try:
        pixmap = page.get_pixmap(dpi=dpi)
        if pixmap.width <= 0 or pixmap.height <= 0:
            return None
        if max_image_pixels is not None and pixmap.width * pixmap.height > max_image_pixels:
            raise BudgetError(
                f"image budget exceeded for page {page.number + 1}: "
                f"{pixmap.width * pixmap.height} pixels (limit {max_image_pixels})"
            )
        png = pixmap.tobytes("png")
    except BudgetError:
        raise
    except Exception as exc:
        log_info(f"render: page {page.number + 1} unavailable ({exc})")
        return None
    if cache is not None:
        cache[page.number] = (pixmap, png)
    return pixmap, png


def layout_blocks_for_page(
    page,
    layout_engine,
    max_image_pixels: int | None = None,
    render_cache: dict[int, tuple[object, bytes]] | None = None,
) -> list[dict[str, object]]:
    if layout_engine is None:
        return []
    rendered = _render_page_once(
        page, dpi=150, max_image_pixels=max_image_pixels, cache=render_cache
    )
    if rendered is None:
        return []
    pixmap, image = rendered
    blocks = extract_layout_blocks(layout_engine, image)
    if not blocks or pixmap.width <= 0 or pixmap.height <= 0:
        return []
    scale_x = page.rect.width / pixmap.width
    scale_y = page.rect.height / pixmap.height
    return [
        {
            "bbox": (
                block["bbox"][0] * scale_x,
                block["bbox"][1] * scale_y,
                block["bbox"][2] * scale_x,
                block["bbox"][3] * scale_y,
            ),
            "class": block.get("class", "text"),
            "score": block.get("score", 0.0),
        }
        for block in blocks
    ]


def _bbox_contains(outer, inner, tolerance: float = 2.0) -> bool:
    return (
        outer[0] - tolerance <= inner[0]
        and outer[1] - tolerance <= inner[1]
        and inner[2] <= outer[2] + tolerance
        and inner[3] <= outer[3] + tolerance
    )


def detect_pdf_tables(
    lines: list[dict[str, object]],
    page_width: float,
    page_height: float,
    anchor_tolerance: float = 22.0,
    row_gap: float = 8.0,
    min_anchor_lines: int = 3,
    min_multi: int = 3,
    include_ocr: bool = False,
) -> list[dict[str, object]]:
    """Recover simple text tables from aligned x anchors on a PDF page."""
    candidates = [
        line
        for line in lines
        if (include_ocr or not line.get("ocr"))
        and not line.get("ocr_error")
        and not line.get("_in_table")
        and line["bbox"][1] > page_height * 0.07
        and line["bbox"][3] < page_height * 0.94
        and len(str(line["text"]).strip()) > 0
    ]
    if len(candidates) < 6:
        return []

    anchors: list[dict[str, object]] = []
    for line in sorted(candidates, key=lambda item: item["bbox"][0]):
        x = float(line["bbox"][0])
        if anchors and abs(x - float(anchors[-1]["x"])) <= anchor_tolerance:
            anchors[-1]["lines"].append(line)
            anchors[-1]["x"] = (
                float(anchors[-1]["x"]) * (len(anchors[-1]["lines"]) - 1) + x
            ) / len(anchors[-1]["lines"])
        else:
            anchors.append({"x": x, "lines": [line]})
    anchors = [
        anchor for anchor in anchors if len(anchor["lines"]) >= min_anchor_lines
    ]
    if len(anchors) < 2:
        return []

    def nearest_anchor(line) -> int | None:
        x = float(line["bbox"][0])
        best = min(anchors, key=lambda item: abs(float(item["x"]) - x))
        return (
            anchors.index(best)
            if abs(float(best["x"]) - x) <= anchor_tolerance + 4
            else None
        )

    rows: list[dict[str, object]] = []
    for line in sorted(candidates, key=lambda item: (item["bbox"][1], item["bbox"][0])):
        y0, y1 = float(line["bbox"][1]), float(line["bbox"][3])
        placed = False
        for row in reversed(rows[-3:]):
            if (
                y0 <= float(row["y1"]) + row_gap
                and y1 >= float(row["y0"]) - row_gap
            ):
                row["lines"].append(line)
                row["y0"] = min(float(row["y0"]), y0)
                row["y1"] = max(float(row["y1"]), y1)
                placed = True
                break
        if not placed:
            rows.append({"y0": y0, "y1": y1, "lines": [line]})

    for row in rows:
        row["anchors"] = {
            index
            for index in (nearest_anchor(line) for line in row["lines"])
            if index is not None
        }

    merged_rows: list[dict[str, object]] = []
    for row in rows:
        if (
            merged_rows
            and len(row["anchors"]) == 1
            and row["y0"] - float(merged_rows[-1]["y1"]) <= 25
        ):
            merged_rows[-1]["lines"].extend(row["lines"])
            merged_rows[-1]["anchors"] |= row["anchors"]
            merged_rows[-1]["y1"] = max(
                float(merged_rows[-1]["y1"]), float(row["y1"])
            )
            continue
        merged_rows.append(row)

    multi = [index for index, row in enumerate(merged_rows) if len(row["anchors"]) >= 2]
    if len(multi) < min_multi:
        return []

    runs: list[list[int]] = []
    for index in multi:
        if runs and index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    run = max(runs, key=len)
    start, end = run[0], run[-1]
    if end + 1 < len(merged_rows):
        trailing = merged_rows[end + 1]
        if float(trailing["y0"]) - float(merged_rows[end]["y1"]) <= 50:
            end += 1

    table_rows = merged_rows[start : end + 1]
    anchor_counts: dict[int, int] = {}
    for row in table_rows:
        if len(row["anchors"]) >= 2:
            for index in row["anchors"]:
                anchor_counts[index] = anchor_counts.get(index, 0) + 1
    table_anchors = sorted(
        index for index, count in anchor_counts.items() if count >= 2
    )
    if len(table_anchors) < 2 or len(table_rows) < 3:
        return []

    rows_out: list[list[str]] = []
    used_lines: list[dict[str, object]] = []
    for row in table_rows:
        cells: dict[int, list[str]] = {index: [] for index in table_anchors}
        for line in row["lines"]:
            index = nearest_anchor(line)
            if index in cells:
                cells[index].append(str(line["text"]).strip())
                used_lines.append(line)
        if any(cells[index] for index in table_anchors):
            rows_out.append(
                ["<br>".join(cells[index]) for index in table_anchors]
            )
    if len(rows_out) < 3:
        return []

    for line in used_lines:
        line["_in_table"] = True
    boxes = [line["bbox"] for line in used_lines]
    bbox = (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )
    return [
        {
            "text": "",
            "table": rows_out,
            "bbox": bbox,
            "page": used_lines[0]["page"],
            "page_height": page_height,
            "page_width": page_width,
            "size": 0.0,
        }
    ]


def _find_pymupdf_tables(
    page, page_lines: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Detect ruled/bordered PDF tables via PyMuPDF's native table finder."""
    try:
        finder = page.find_tables()
    except Exception:
        return []
    found = getattr(finder, "tables", None) or []
    results: list[dict[str, object]] = []
    for table in found:
        try:
            raw_rows = table.extract() or []
        except Exception:
            continue
        cleaned_rows: list[list[str]] = []
        for row in raw_rows:
            cleaned_row = [
                ""
                if cell is None
                else "<br>".join(
                    part.strip() for part in str(cell).splitlines() if part.strip()
                )
                for cell in row
            ]
            if any(cleaned_row):
                cleaned_rows.append(cleaned_row)
        if len(cleaned_rows) < 2:
            continue
        col_count = max(len(row) for row in cleaned_rows)
        if col_count == 0:
            continue
        padded = [row + [""] * (col_count - len(row)) for row in cleaned_rows]
        keep_cols = [
            idx for idx in range(col_count) if any(row[idx] for row in padded)
        ]
        if not keep_cols:
            continue
        normalized = [[row[idx] for idx in keep_cols] for row in padded]
        tbbox = tuple(float(v) for v in table.bbox)
        for line in page_lines:
            lbbox = line["bbox"]
            cx = (float(lbbox[0]) + float(lbbox[2])) / 2
            cy = (float(lbbox[1]) + float(lbbox[3])) / 2
            if (
                tbbox[0] - 2 <= cx <= tbbox[2] + 2
                and tbbox[1] - 2 <= cy <= tbbox[3] + 2
            ):
                line["_in_table"] = True
        results.append(
            {
                "text": "",
                "table": normalized,
                "bbox": tbbox,
                "page": page.number,
                "page_height": page.rect.height,
                "page_width": page.rect.width,
                "size": 0.0,
            }
        )
    return results


def extract_pdf_lines(
    source: Path,
    password: str | None = None,
    use_ocr: bool = True,
    ocr_engine: OcrEngine | None = None,
    document=None,
    layout_engine=None,
    max_image_pixels: int | None = None,
    layout_blocks_out: dict[int, list[dict[str, object]]] | None = None,
    render_cache: dict[int, tuple[object, bytes]] | None = None,
    low_confidence_pages_out: set[int] | None = None,
) -> list[dict[str, object]]:
    if use_ocr and ocr_engine is None:
        ocr_engine = load_ocr_engine()
    if layout_engine is None:
        layout_engine = ocr_engine if hasattr(ocr_engine, "layout") else None
    if layout_engine is None:
        layout_engine = load_layout_engine()
    if use_ocr and ocr_engine is not None and hasattr(ocr_engine, "ensure_loaded"):
        try:
            ocr_engine.ensure_loaded()
        except Exception as exc:
            raise OcrError(f"OCR engine failed to load: {exc}") from exc

    should_close = False
    if document is None:
        document = resolve_hook("open_pdf", open_pdf)(source, password)
        should_close = True
    if render_cache is None:
        render_cache = {}
    lines: list[dict[str, object]] = []
    try:
        for page in document:
            page_lines: list[dict[str, object]] = []
            page_links = page.get_links()
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    spans = line.get("spans", [])
                    text = "".join(span["text"] for span in spans).strip()
                    if not text:
                        continue
                    dominant = max(spans, key=lambda span: len(span["text"]))
                    page_lines.append(
                        {
                            "text": text,
                            "size": round(dominant["size"], 1),
                            "bbox": line["bbox"],
                            "page": page.number,
                            "page_height": page.rect.height,
                            "page_width": page.rect.width,
                            "link": _line_link(page_links, line["bbox"]),
                        }
                    )

            tables = _find_pymupdf_tables(page, page_lines)
            remaining_lines = [line for line in page_lines if not line.get("_in_table")]
            tables.extend(
                detect_pdf_tables(remaining_lines, page.rect.width, page.rect.height)
            )
            page_lines = [line for line in page_lines if not line.get("_in_table")]
            digital_texts = [str(line["text"]) for line in page_lines]
            for table in tables:
                for row in table["table"]:
                    digital_texts.extend(
                        cell.replace("<br>", " ") for cell in row if cell
                    )
            digital_characters = sum(len(text) for text in digital_texts)
            trigger_ocr = use_ocr and ocr_engine is not None and (
                digital_characters < 50 or page_image_coverage(page) > 0.6
            )

            # Single-pass page render: 200 DPI if OCR is needed, else 150 DPI for layout.
            if trigger_ocr or layout_engine is not None:
                _render_page_once(
                    page,
                    dpi=200 if trigger_ocr else 150,
                    max_image_pixels=max_image_pixels,
                    cache=render_cache,
                )

            if trigger_ocr:
                before_dropped = getattr(ocr_engine, "dropped_blocks", 0)
                rendered = render_cache.get(page.number)
                ocr_fn = resolve_hook("ocr_pdf_page", ocr_pdf_page)
                if ocr_fn is ocr_pdf_page:
                    ocr_lines = ocr_fn(
                        page,
                        ocr_engine,
                        digital_texts=digital_texts,
                        max_image_pixels=max_image_pixels,
                        rendered_pixmap=rendered[0] if rendered else None,
                        rendered_png=rendered[1] if rendered else None,
                    )
                else:
                    ocr_lines = ocr_fn(
                        page,
                        ocr_engine,
                        digital_texts=digital_texts,
                        max_image_pixels=max_image_pixels,
                    )
                after_dropped = getattr(ocr_engine, "dropped_blocks", 0)
                if ocr_lines is None:
                    if low_confidence_pages_out is not None:
                        low_confidence_pages_out.add(page.number)
                    page_lines.append(
                        {
                            "text": (
                                f"<!-- OCR failed for page {page.number + 1} -->"
                            ),
                            "size": 0.0,
                            "bbox": (0.0, 0.0, 0.0, 0.0),
                            "page": page.number,
                            "page_height": page.rect.height,
                            "page_width": page.rect.width,
                            "ocr_error": True,
                        }
                    )
                else:
                    if after_dropped > before_dropped and low_confidence_pages_out is not None:
                        low_confidence_pages_out.add(page.number)
                    for ocr_line in ocr_lines:
                        if not matches_any(str(ocr_line["text"]), digital_texts):
                            page_lines.append(ocr_line)
                    ocr_candidates = [
                        line for line in page_lines if line.get("ocr")
                    ]
                    if len(ocr_candidates) >= 6:
                        ocr_tables = detect_pdf_tables(
                            ocr_candidates,
                            page.rect.width,
                            page.rect.height,
                            anchor_tolerance=8,
                            row_gap=8,
                            min_anchor_lines=2,
                            min_multi=2,
                            include_ocr=True,
                        )
                        if ocr_tables:
                            page_lines = [
                                line
                                for line in page_lines
                                if not line.get("_in_table")
                            ]
                            tables.extend(ocr_tables)
            page_lines.extend(tables)

            blocks = layout_blocks_for_page(
                page,
                layout_engine,
                max_image_pixels=max_image_pixels,
                render_cache=render_cache,
            )
            if layout_blocks_out is not None:
                layout_blocks_out[page.number] = blocks
            if blocks:
                ordered = order_lines_by_layout(
                    page_lines,
                    page_width=page.rect.width,
                    page_height=page.rect.height,
                    layout_blocks=blocks,
                )
            else:
                ordered = order_pdf_lines(page_lines, page.rect.width)
            lines.extend(ordered)
    finally:
        if should_close:
            document.close()
    return lines


def strip_pdf_margins(lines: list[dict[str, object]]) -> list[dict[str, object]]:
    margin = 0.1
    margin_flags: list[bool] = []
    counts: dict[str, int] = {}
    for line in lines:
        height = line["page_height"]
        bbox = line["bbox"]
        in_margin = bbox[1] < height * margin or bbox[3] > height * (1 - margin)
        margin_flags.append(in_margin)
        if in_margin:
            key = " ".join(line["text"].split()).casefold()
            counts[key] = counts.get(key, 0) + 1

    page_number = re.compile(
        r"(?:page\s*)?[-–—]?\s*\d+\s*[-–—]?(?:\s*(?:/|of)\s*\d+)?",
        re.IGNORECASE,
    )
    kept: list[dict[str, object]] = []
    for line, in_margin in zip(lines, margin_flags):
        if line.get("table") or line.get("ocr_error") or not in_margin:
            kept.append(line)
            continue
        text = " ".join(str(line.get("text", "")).split())
        if not text:
            continue
        if counts[text.casefold()] >= 2 or page_number.fullmatch(text):
            continue
        kept.append(line)
    return kept


def _rects_overlap_ratio(box_a, box_b) -> float:
    ix0 = max(float(box_a[0]), float(box_b[0]))
    iy0 = max(float(box_a[1]), float(box_b[1]))
    ix1 = min(float(box_a[2]), float(box_b[2]))
    iy1 = min(float(box_a[3]), float(box_b[3]))
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(
        0.0, (float(box_a[2]) - float(box_a[0])) * (float(box_a[3]) - float(box_a[1]))
    )
    area_b = max(
        0.0, (float(box_b[2]) - float(box_b[0])) * (float(box_b[3]) - float(box_b[1]))
    )
    denom = min(area_a, area_b)
    return inter / denom if denom > 0 else 0.0


def _format_pdf_blockquote(label: str, body: str) -> str:
    lines = [line.rstrip() for line in body.strip().splitlines()]
    if not lines:
        return f"> *{label}*"
    formatted = [f"> *{label}*: {lines[0]}"]
    formatted.extend(f"> {line}" if line else ">" for line in lines[1:])
    return "\n".join(formatted)


def pdf_figure_blocks(
    document,
    layout_blocks_by_page: dict[int, list[dict[str, object]]],
    ocr_engine: OcrEngine | None = None,
    ocr_cache: dict[str, str] | None = None,
    max_image_pixels: int | None = None,
    vlm_url: str | None = None,
    vlm_model: str = "gpt-4o-mini",
    vlm_api_key: str | None = None,
    recovered_table_boxes: dict[int, list[tuple[float, float, float, float]]] | None = None,
) -> list[tuple[int, str]]:
    """Render vector figures, equations, and unrecovered tables for VLM or agent inspection."""
    if ocr_cache is None:
        ocr_cache = {}
    blocks: list[tuple[int, str]] = []
    prompts = {
        "figure": "Transcribe or summarize this figure concisely in GitHub Flavored Markdown.",
        "equation": "Transcribe this mathematical equation as clean LaTeX wrapped in $$...$$.",
        "table": "Transcribe this table into a valid GitHub Flavored Markdown table.",
    }
    for page in document:
        page_layout = layout_blocks_by_page.get(page.number, [])
        if not page_layout:
            continue
        raster_boxes: list[tuple[float, float, float, float]] = []
        try:
            for info in page.get_image_info(xrefs=True):
                bbox = info.get("bbox")
                if bbox:
                    raster_boxes.append(tuple(float(v) for v in bbox))
        except Exception:
            pass
        table_boxes = (recovered_table_boxes or {}).get(page.number, [])

        for block in page_layout:
            cls = str(block.get("class") or "")
            bbox = block["bbox"]
            if cls == "figure":
                if any(_rects_overlap_ratio(bbox, rbox) >= 0.35 for rbox in raster_boxes):
                    continue
            elif cls == "table":
                if any(_rects_overlap_ratio(bbox, tbox) >= 0.35 for tbox in table_boxes):
                    continue
            elif cls != "equation":
                continue

            try:
                pixmap = page.get_pixmap(dpi=150, clip=bbox)
            except Exception:
                continue
            if pixmap.width <= 0 or pixmap.height <= 0:
                continue
            if (
                max_image_pixels is not None
                and pixmap.width * pixmap.height > max_image_pixels
            ):
                raise BudgetError(
                    f"image budget exceeded on page {page.number + 1}: "
                    f"{pixmap.width * pixmap.height} pixels (limit {max_image_pixels})"
                )
            image = pixmap.tobytes("png")
            encoded = base64.b64encode(image).decode("ascii")
            title_cls = cls.capitalize()
            if vlm_url:
                blocks.append(
                    (page.number, f"![{title_cls} p.{page.number + 1}](data:image/png;base64,{encoded})")
                )
                vlm_text = describe_image_with_vlm(
                    image,
                    vlm_url,
                    vlm_model=vlm_model,
                    vlm_api_key=vlm_api_key,
                    prompt=prompts[cls],
                )
                if vlm_text:
                    blocks.append((page.number, _format_pdf_blockquote("[VLM]", vlm_text)))
                    continue
            else:
                blocks.append(
                    (
                        page.number,
                        f"![{title_cls} p.{page.number + 1} — inspect visually](data:image/png;base64,{encoded})",
                    )
                )
                blocks.append(
                    (
                        page.number,
                        f'<!-- docmd:visual-inspect kind="{cls}" page={page.number + 1} -->',
                    )
                )
            if ocr_engine is not None and cls == "figure":
                text = cached_image_ocr(ocr_engine, image, ocr_cache)
                if text:
                    blocks.append((page.number, f"{IMAGE_TEXT_PREFIX}{text}"))
    return blocks


def pdf_image_blocks(
    source: Path,
    password: str | None = None,
    use_ocr: bool = True,
    ocr_engine: OcrEngine | None = None,
    document=None,
    ocr_cache: dict[str, str] | None = None,
    max_image_pixels: int | None = None,
    vlm_url: str | None = None,
    vlm_model: str = "gpt-4o-mini",
    vlm_api_key: str | None = None,
) -> list[tuple[int, str]]:
    if use_ocr and ocr_engine is None:
        ocr_engine = load_ocr_engine()
    should_close = False
    if document is None:
        document = resolve_hook("open_pdf", open_pdf)(source, password)
        should_close = True
    if ocr_cache is None:
        ocr_cache = {}
    blocks: list[tuple[int, str]] = []
    try:
        for page in document:
            seen: set[int] = set()
            for image_info in page.get_images(full=True):
                xref = image_info[0]
                if xref <= 0 or xref in seen:
                    continue
                seen.add(xref)
                try:
                    extracted = document.extract_image(xref)
                except Exception:
                    continue
                image = extracted.get("image")
                if not image:
                    continue
                width = int(extracted.get("width") or 0)
                height = int(extracted.get("height") or 0)
                if (
                    max_image_pixels is not None
                    and width > 0
                    and height > 0
                    and width * height > max_image_pixels
                ):
                    raise BudgetError(
                        f"image budget exceeded on page {page.number + 1}: "
                        f"{width * height} pixels (limit {max_image_pixels})"
                    )
                extension = (extracted.get("ext") or "").lower()
                mime_type = IMAGE_MIME_TYPES.get(
                    extension,
                    f"image/{extension}" if extension else "image/png",
                )
                encoded = base64.b64encode(image).decode("ascii")
                blocks.append((page.number, f"![](data:{mime_type};base64,{encoded})"))
                if vlm_url:
                    vlm_text = describe_image_with_vlm(
                        image, vlm_url, vlm_model=vlm_model, vlm_api_key=vlm_api_key
                    )
                    if vlm_text:
                        blocks.append(
                            (page.number, _format_pdf_blockquote("[VLM]", vlm_text))
                        )
                        continue
                if ocr_engine is not None:
                    text = cached_image_ocr(ocr_engine, image, ocr_cache)
                    if text:
                        blocks.append((page.number, f"{IMAGE_TEXT_PREFIX}{text}"))
    finally:
        if should_close:
            document.close()
    return blocks


def _pdf_markup_text(page, annot) -> str:
    """Extract the text covered by a PDF text-markup annotation."""
    vertices = getattr(annot, "vertices", None) or []
    parts: list[str] = []
    if len(vertices) >= 4:
        for index in range(0, len(vertices) - 3, 4):
            quad = vertices[index : index + 4]
            xs = [point[0] for point in quad]
            ys = [point[1] for point in quad]
            rect = (min(xs), min(ys), max(xs), max(ys))
            snippet = page.get_text("text", clip=rect).strip()
            if snippet:
                parts.append(snippet)
    if not parts:
        snippet = page.get_text("text", clip=annot.rect).strip()
        if snippet:
            parts.append(snippet)
    return " ".join(" ".join(parts).split())


def pdf_annotation_blocks(
    document, include_forms: bool = True
) -> dict[int, list[dict[str, object]]]:
    """Extract comments, text markups, and AcroForm widget values per PDF page."""
    by_page: dict[int, list[dict[str, object]]] = {}
    markup_types = {"Highlight", "Underline", "Squiggly", "StrikeOut"}
    skip_types = {"Link", "Widget", "Popup"}

    for page in document:
        page_items: list[dict[str, object]] = []
        for annot in page.annots():
            annot_type = annot.type[1] if annot.type else ""
            if annot_type in skip_types:
                continue
            info = annot.info or {}
            author = str(info.get("title") or "").strip()
            content = str(info.get("content") or "").strip()
            y0 = float(annot.rect.y0) if getattr(annot, "rect", None) else 0.0

            if annot_type in markup_types:
                quoted = _pdf_markup_text(page, annot)
                if not quoted and not content:
                    continue
                label = f"[{annot_type} - {author}]" if author else f"[{annot_type}]"
                if quoted and content:
                    body = f'"{quoted}" - {content}'
                elif quoted:
                    body = f'"{quoted}"'
                else:
                    body = content
                page_items.append(
                    {
                        "y0": y0,
                        "kind": annot_type,
                        "author": author,
                        "quoted": quoted,
                        "content": content,
                        "block": _format_pdf_blockquote(label, body),
                    }
                )
            elif content:
                kind = "Note" if annot_type in {"Text", "FreeText"} else (annot_type or "Note")
                label = f"[{kind} - {author}]" if author else f"[{kind}]"
                page_items.append(
                    {
                        "y0": y0,
                        "kind": kind,
                        "author": author,
                        "quoted": "",
                        "content": content,
                        "block": _format_pdf_blockquote(label, content),
                    }
                )

        if include_forms:
            form_items: list[str] = []
            form_pairs: list[dict[str, str]] = []
            for widget in page.widgets():
                field_type = str(getattr(widget, "field_type_string", "") or "")
                value = "" if widget.field_value is None else str(widget.field_value).strip()
                if field_type == "Button" and not value:
                    continue
                name = str(widget.field_name or widget.field_label or "").strip()
                if not name and not value:
                    continue
                display_name = name or "field"
                display_value = value if value else "*(empty)*"
                form_items.append(f"- **{display_name}**: {display_value}")
                form_pairs.append({"name": display_name, "value": value})
            if form_items:
                page_items.append(
                    {
                        "y0": float("inf"),
                        "kind": "Form",
                        "fields": form_pairs,
                        "block": "> *[Form Fields]*:\n"
                        + "\n".join(f"> {item}" for item in form_items),
                    }
                )

        if page_items:
            by_page[page.number] = page_items
    return by_page


def _pdf_line_gap(previous: dict[str, object], line: dict[str, object]) -> float:
    return float(line["bbox"][1]) - float(previous["bbox"][3])


def _join_pdf_lines(texts: list[str]) -> str:
    result = ""
    for text in texts:
        cleaned = text.strip()
        if not cleaned:
            continue
        if (
            result.endswith("-")
            and len(result) >= 2
            and result[-2].isalpha()
            and cleaned[0].islower()
        ):
            result = result[:-1] + cleaned
        elif result:
            result = f"{result} {cleaned}"
        else:
            result = cleaned
    return result


def _pdf_list_text(text: str) -> str | None:
    match = LIST_ITEM_RE.match(text)
    if match is None:
        return None
    item = text[match.end() :].strip()
    if not item:
        return None
    return f"- {item}"


def _pdf_line_display_text(line: dict[str, object]) -> str:
    text = str(line.get("text", "")).strip()
    link = line.get("link")
    if link and text and "](" not in text:
        return f"[{text}]({link})"
    return text


def merge_linked_pdf_lines(
    lines: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Rejoin a link annotation that PyMuPDF split across adjacent lines."""
    merged: list[dict[str, object]] = []
    for line in lines:
        if merged:
            previous = merged[-1]
            same_link = (
                line.get("link")
                and previous.get("link") == line.get("link")
                and previous.get("page") == line.get("page")
                and not previous.get("table")
                and not line.get("table")
                and not previous.get("ocr_error")
                and not line.get("ocr_error")
            )
            if same_link:
                gap = float(line["bbox"][1]) - float(previous["bbox"][3])
                if gap <= 20:
                    left = str(previous["text"])
                    right = str(line["text"])
                    joiner = "" if "://" in left or "://" in right else " "
                    previous["text"] = left + joiner + right
                    previous["bbox"] = (
                        min(previous["bbox"][0], line["bbox"][0]),
                        min(previous["bbox"][1], line["bbox"][1]),
                        max(previous["bbox"][2], line["bbox"][2]),
                        max(previous["bbox"][3], line["bbox"][3]),
                    )
                    continue
        merged.append(line)
    return merged


def convert_pdf(
    source: Path,
    include_images: bool,
    password: str | None = None,
    use_ocr: bool = True,
    ocr_engine: OcrEngine | None = None,
    ocr_cache: dict[str, str] | None = None,
    layout_engine=None,
    max_pages: int | None = None,
    max_image_pixels: int | None = None,
    include_forms: bool = True,
    page_markers: bool = False,
    vlm_url: str | None = None,
    vlm_model: str = "gpt-4o-mini",
    vlm_api_key: str | None = None,
    metadata_out: dict[str, object] | None = None,
) -> str:
    if use_ocr and ocr_engine is None:
        ocr_engine = load_ocr_engine()
    if ocr_cache is None:
        ocr_cache = {}
    layout_blocks_by_page: dict[int, list[dict[str, object]]] = {}
    render_cache: dict[int, tuple[object, bytes]] = {}
    low_confidence_pages: set[int] = set()
    document = open_pdf(source, password)
    try:
        page_count = len(document)
        if max_pages is not None and page_count > max_pages:
            raise BudgetError(
                f"page budget exceeded for {source}: {page_count} pages "
                f"(limit {max_pages})"
            )
        lines = merge_linked_pdf_lines(
            strip_pdf_margins(
                extract_pdf_lines(
                    source,
                    password,
                    use_ocr,
                    ocr_engine,
                    document=document,
                    layout_engine=layout_engine,
                    max_image_pixels=max_image_pixels,
                    layout_blocks_out=layout_blocks_by_page,
                    render_cache=render_cache,
                    low_confidence_pages_out=low_confidence_pages,
                )
            )
        )
        recovered_table_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
        for line in lines:
            if line.get("table") and line.get("bbox"):
                recovered_table_boxes.setdefault(int(line["page"]), []).append(
                    tuple(float(v) for v in line["bbox"])
                )

        image_entries: list[tuple[int, str]] = []
        if include_images:
            image_entries.extend(
                pdf_image_blocks(
                    source,
                    password,
                    use_ocr,
                    ocr_engine,
                    document=document,
                    ocr_cache=ocr_cache,
                    max_image_pixels=max_image_pixels,
                    vlm_url=vlm_url,
                    vlm_model=vlm_model,
                    vlm_api_key=vlm_api_key,
                )
            )
            image_entries.extend(
                pdf_figure_blocks(
                    document,
                    layout_blocks_by_page,
                    ocr_engine=ocr_engine if use_ocr else None,
                    ocr_cache=ocr_cache,
                    max_image_pixels=max_image_pixels,
                    vlm_url=vlm_url,
                    vlm_model=vlm_model,
                    vlm_api_key=vlm_api_key,
                    recovered_table_boxes=recovered_table_boxes,
                )
            )
            for page_num in sorted(low_confidence_pages):
                rendered = render_cache.get(page_num)
                if rendered is None:
                    continue
                _, page_png = rendered
                if vlm_url:
                    vlm_text = describe_image_with_vlm(
                        page_png,
                        vlm_url,
                        vlm_model=vlm_model,
                        vlm_api_key=vlm_api_key,
                        prompt="OCR had low confidence on this page. Transcribe the page content cleanly in GitHub Flavored Markdown.",
                    )
                    if vlm_text:
                        image_entries.append(
                            (page_num, _format_pdf_blockquote("[VLM Page Fallback]", vlm_text))
                        )
                        continue
                encoded = base64.b64encode(page_png).decode("ascii")
                image_entries.append(
                    (
                        page_num,
                        f"![Page {page_num + 1} — low-confidence OCR; inspect visually](data:image/png;base64,{encoded})",
                    )
                )
                image_entries.append(
                    (
                        page_num,
                        f'<!-- docmd:visual-inspect kind="page" page={page_num + 1} -->',
                    )
                )
        annotations_by_page = pdf_annotation_blocks(
            document, include_forms=include_forms
        )
    finally:
        document.close()

    if metadata_out is not None:
        metadata_out["page_count"] = page_count
        metadata_out["annotations"] = [
            {
                "page": page_num + 1,
                "kind": item["kind"],
                "author": item.get("author", ""),
                "quoted": item.get("quoted", ""),
                "content": item.get("content", ""),
            }
            for page_num, items in sorted(annotations_by_page.items())
            for item in items
            if item.get("kind") != "Form"
        ]
        metadata_out["forms"] = [
            {"page": page_num + 1, "fields": item.get("fields", [])}
            for page_num, items in sorted(annotations_by_page.items())
            for item in items
            if item.get("kind") == "Form"
        ]

    page_text: dict[object, str] = {}
    for line in lines:
        if line.get("ocr_error"):
            continue
        page_number = line["page"]
        if line.get("table"):
            cells = [
                cell.replace("<br>", " ")
                for row in line["table"]
                for cell in row
            ]
            page_text[page_number] = (
                f"{page_text.get(page_number, '')} {' '.join(cells)}"
            )
            continue
        page_text[page_number] = f"{page_text.get(page_number, '')} {line['text']}"

    size_counts: dict[float, int] = {}
    for line in lines:
        if line.get("table") or line.get("ocr_error"):
            continue
        size = float(line["size"])
        size_counts[size] = size_counts.get(size, 0) + 1
    if not size_counts:
        images_only: dict[int, list[str]] = {}
        for page_number, block in image_entries:
            images_only.setdefault(page_number, []).append(block)
        empty_text_blocks: list[str] = []
        for page in sorted(set(images_only) | set(annotations_by_page)):
            if page_markers:
                empty_text_blocks.append(f"<!-- page {page + 1} -->")
            empty_text_blocks.extend(images_only.get(page, []))
            empty_text_blocks.extend(
                str(item["block"]) for item in annotations_by_page.get(page, [])
            )
        return "\n\n".join(empty_text_blocks) + (
            "\n" if empty_text_blocks else ""
        )

    body_size = min(size_counts, key=lambda size: (-size_counts[size], size))
    heading_sizes = sorted(
        (size for size in size_counts if size > body_size + 0.5),
        reverse=True,
    )
    heading_levels = {
        size: min(index, 3) for index, size in enumerate(heading_sizes, 1)
    }
    body_texts = {
        normalize_text(str(line["text"]))
        for line in lines
        if not line.get("table")
        and not line.get("ocr_error")
        and not line.get("ocr")
        and float(line["size"]) <= body_size + 0.5
    }

    images_by_page: dict[int, list[str]] = {}
    for page_number, block in image_entries:
        if block.startswith(IMAGE_TEXT_PREFIX):
            caption = block[len(IMAGE_TEXT_PREFIX) :]
            page_value = page_text.get(page_number, "")
            if caption and (
                " ".join(caption.split()).casefold()
                in " ".join(page_value.split()).casefold()
                or token_similarity(caption, page_value) >= 0.8
            ):
                log_info(
                    f"pdf: suppressed duplicate image text on page {page_number + 1}"
                )
                continue
        images_by_page.setdefault(page_number, []).append(block)

    # Median positive line gap per page drives paragraph breaks.
    page_gaps: dict[object, float] = {}
    for page_number in {line["page"] for line in lines}:
        page_lines = [line for line in lines if line["page"] == page_number]
        gaps = [
            _pdf_line_gap(previous, line)
            for previous, line in zip(page_lines, page_lines[1:])
            if _pdf_line_gap(previous, line) > 1
        ]
        if gaps:
            gaps.sort()
            page_gaps[page_number] = gaps[len(gaps) // 2]

    text_blocks: dict[int, list[tuple[float, str]]] = {}
    paragraph: list[str] = []
    paragraph_y0: float | None = None
    current_page: int | None = None
    previous_line: dict[str, object] | None = None

    def flush() -> None:
        nonlocal paragraph, paragraph_y0
        if paragraph and current_page is not None:
            y_val = paragraph_y0 if paragraph_y0 is not None else 0.0
            joined = recover_math_text(_join_pdf_lines(paragraph))
            text_blocks.setdefault(current_page, []).append((y_val, joined))
        paragraph = []
        paragraph_y0 = None

    for line in lines:
        if line["page"] != current_page:
            flush()
            current_page = line["page"]
            previous_line = None

        line_y0 = float(line["bbox"][1])
        if line.get("table"):
            flush()
            table = markdown_table(line["table"])
            if table:
                text_blocks.setdefault(current_page, []).append(
                    (line_y0, "\n".join(table))
                )
            previous_line = line
            continue
        if line.get("ocr_error"):
            flush()
            text_blocks.setdefault(current_page, []).append(
                (line_y0, str(line["text"]))
            )
            previous_line = line
            continue

        gap = None
        if previous_line is not None:
            gap = _pdf_line_gap(previous_line, line)
        if (
            paragraph
            and gap is not None
            and gap > max(8.0, page_gaps.get(current_page, 12.0) * 1.4)
        ):
            flush()

        text = str(line["text"])
        ocr_line = bool(line.get("ocr"))
        layout_cls = line.get("layout_class")
        if layout_cls == "equation":
            flush()
            math_expr = recover_math_text(text)
            text_blocks.setdefault(current_page, []).append(
                (line_y0, f"$$\n{math_expr}\n$$")
            )
            previous_line = line
            continue

        short_enough = len(text.split()) <= 12
        candidate_level = heading_levels.get(float(line["size"]))
        if candidate_level is None and layout_cls == "title" and short_enough and not ocr_line:
            candidate_level = 2
        if (
            candidate_level is not None
            and short_enough
            and not ocr_line
            and not LIST_ITEM_RE.match(text)
            and normalize_text(text) not in body_texts
        ):
            flush()
            text_blocks.setdefault(current_page, []).append(
                (line_y0, f"{'#' * candidate_level} {_pdf_line_display_text(line)}")
            )
        else:
            list_text = _pdf_list_text(text)
            if list_text is not None:
                flush()
                text_blocks.setdefault(current_page, []).append(
                    (line_y0, _pdf_line_display_text({**line, "text": list_text}))
                )
            else:
                if paragraph_y0 is None:
                    paragraph_y0 = line_y0
                paragraph.append(_pdf_line_display_text(line))
        previous_line = line
    flush()

    blocks: list[str] = []
    for page in sorted(
        set(text_blocks) | set(images_by_page) | set(annotations_by_page)
    ):
        if page_markers:
            blocks.append(f"<!-- page {page + 1} -->")
        page_text_blocks = text_blocks.get(page, [])
        page_annots = annotations_by_page.get(page, [])
        form_blocks: list[str] = []
        inline_annots: list[tuple[float, str]] = []
        for item in page_annots:
            if item.get("kind") == "Form":
                form_blocks.append(str(item["block"]))
            else:
                inline_annots.append((float(item["y0"]), str(item["block"])))
        inline_annots.sort(key=lambda entry: entry[0])

        annot_idx = 0
        for block_idx, (y_val, block_text) in enumerate(page_text_blocks):
            blocks.append(block_text)
            next_y = (
                page_text_blocks[block_idx + 1][0]
                if block_idx + 1 < len(page_text_blocks)
                else float("inf")
            )
            while annot_idx < len(inline_annots) and inline_annots[annot_idx][0] < next_y:
                blocks.append(inline_annots[annot_idx][1])
                annot_idx += 1
        while annot_idx < len(inline_annots):
            blocks.append(inline_annots[annot_idx][1])
            annot_idx += 1
        blocks.extend(images_by_page.get(page, []))
        blocks.extend(form_blocks)

    if ocr_engine is not None and getattr(ocr_engine, "dropped_blocks", 0):
        log_info(f"ocr: dropped {ocr_engine.dropped_blocks} low-confidence blocks")

    return "\n\n".join(blocks) + ("\n" if blocks else "")
