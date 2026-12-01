"""Pure-Python Pandoc-compatible JSON AST builder and GFM converter."""

from __future__ import annotations

import json
import re

from .verify import fence_info, is_table_delimiter, split_table_row, unquote_markdown_line

PANDOC_API_VERSION = [1, 23, 1]

_INLINE_TOKEN_RE = re.compile(
    r"(`[^`]+`|\$[^$\n]+\$|!\[[^\]]*\]\([^)]+\)|\[[^\]]+\]\([^)]+\)|\*\*[^*]+\*\*|\*[^*]+\*)"
)
_IMAGE_OR_LINK_RE = re.compile(r"^(!?)\[([^\]]*)\]\(([^)]+)\)$")
_ORDERED_LIST_RE = re.compile(r"^(\d+)[.)]\s+(.*)$")
_BULLET_LIST_RE = re.compile(r"^[-*+]\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def p_str(text: str) -> dict[str, object]:
    return {"t": "Str", "c": text}


def p_space() -> dict[str, object]:
    return {"t": "Space"}


def p_softbreak() -> dict[str, object]:
    return {"t": "SoftBreak"}


def p_linebreak() -> dict[str, object]:
    return {"t": "LineBreak"}


def p_emph(inlines: list[dict[str, object]]) -> dict[str, object]:
    return {"t": "Emph", "c": inlines}


def p_strong(inlines: list[dict[str, object]]) -> dict[str, object]:
    return {"t": "Strong", "c": inlines}


def p_code(text: str) -> dict[str, object]:
    return {"t": "Code", "c": [["", [], []], text]}


def p_math(text: str, display: bool = False) -> dict[str, object]:
    kind = {"t": "DisplayMath" if display else "InlineMath"}
    return {"t": "Math", "c": [kind, text]}


def p_link(inlines: list[dict[str, object]], url: str, title: str = "") -> dict[str, object]:
    return {"t": "Link", "c": [["", [], []], inlines, [url, title]]}


def p_image(inlines: list[dict[str, object]], url: str, title: str = "") -> dict[str, object]:
    return {"t": "Image", "c": [["", [], []], inlines, [url, title]]}


def _plain_words(text: str) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    parts = re.split(r"(\s+)", text)
    for part in parts:
        if not part:
            continue
        if part.isspace():
            out.append(p_space())
        else:
            out.append(p_str(part))
    return out


def parse_inlines(text: str) -> list[dict[str, object]]:
    """Parse GFM inline spans into Pandoc inline AST nodes."""
    inlines: list[dict[str, object]] = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        if match.start() > pos:
            inlines.extend(_plain_words(text[pos : match.start()]))
        token = match.group(0)
        if token.startswith("`") and token.endswith("`"):
            inlines.append(p_code(token[1:-1]))
        elif token.startswith("$") and token.endswith("$"):
            inlines.append(p_math(token[1:-1], display=False))
        elif token.startswith("**") and token.endswith("**"):
            inlines.append(p_strong(parse_inlines(token[2:-2])))
        elif token.startswith("*") and token.endswith("*"):
            inlines.append(p_emph(parse_inlines(token[1:-1])))
        else:
            lm = _IMAGE_OR_LINK_RE.match(token)
            if lm:
                bang, label, url = lm.groups()
                if bang:
                    inlines.append(p_image(parse_inlines(label), url))
                else:
                    inlines.append(p_link(parse_inlines(label), url))
            else:
                inlines.extend(_plain_words(token))
        pos = match.end()
    if pos < len(text):
        inlines.extend(_plain_words(text[pos:]))
    return inlines


def p_header(level: int, inlines: list[dict[str, object]], ident: str = "") -> dict[str, object]:
    return {"t": "Header", "c": [level, [ident, [], []], inlines]}


def p_para(inlines: list[dict[str, object]]) -> dict[str, object]:
    return {"t": "Para", "c": inlines}


def p_plain(inlines: list[dict[str, object]]) -> dict[str, object]:
    return {"t": "Plain", "c": inlines}


def p_code_block(text: str, lang: str = "") -> dict[str, object]:
    classes = [lang] if lang else []
    return {"t": "CodeBlock", "c": [["", classes, []], text]}


def p_raw_block(fmt: str, text: str) -> dict[str, object]:
    return {"t": "RawBlock", "c": [fmt, text]}


def p_blockquote(blocks: list[dict[str, object]]) -> dict[str, object]:
    return {"t": "BlockQuote", "c": blocks}


def p_bullet_list(items: list[list[dict[str, object]]]) -> dict[str, object]:
    return {"t": "BulletList", "c": items}


def p_ordered_list(
    items: list[list[dict[str, object]]], start: int = 1
) -> dict[str, object]:
    attrs = [start, {"t": "Decimal"}, {"t": "Period"}]
    return {"t": "OrderedList", "c": [attrs, items]}


def _pandoc_cell(text: str) -> list[object]:
    blocks = [p_plain(parse_inlines(text))] if text else []
    return [["", [], []], {"t": "AlignDefault"}, 1, 1, blocks]


def p_table(rows: list[list[str]]) -> dict[str, object]:
    width = max((len(r) for r in rows), default=0)
    colspecs = [[{"t": "AlignDefault"}, {"t": "ColWidthDefault"}] for _ in range(width)]
    header_rows = [[["", [], []], [_pandoc_cell(c) for c in rows[0]]]] if rows else []
    body_rows = [
        [["", [], []], [_pandoc_cell(c) for c in row]] for row in rows[1:]
    ]
    head = [["", [], []], header_rows]
    bodies = [[["", [], []], 0, [], body_rows]] if body_rows else []
    foot = [["", [], []], []]
    return {"t": "Table", "c": [["", [], []], [None, []], colspecs, head, bodies, foot]}


def markdown_to_pandoc_ast(
    markdown: str, meta: dict[str, object] | None = None
) -> dict[str, object]:
    """Convert GFM Markdown into a Pandoc 1.23.1-compatible JSON AST."""
    lines = markdown.splitlines()
    blocks: list[dict[str, object]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        info = fence_info(line)
        if info is not None:
            fence_char, fence_len, lang = info
            code_lines: list[str] = []
            i += 1
            while i < n:
                end_info = fence_info(lines[i])
                if (
                    end_info is not None
                    and end_info[0] == fence_char
                    and end_info[1] >= fence_len
                    and not end_info[2]
                ):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            blocks.append(p_code_block("\n".join(code_lines), lang))
            continue

        if line.strip().startswith("<!--") and line.strip().endswith("-->"):
            blocks.append(p_raw_block("html", line.strip()))
            i += 1
            continue

        if line.strip().startswith("$$"):
            math_lines = [line.strip().removeprefix("$$")]
            if math_lines[0].endswith("$$") and len(line.strip()) > 2:
                expr = math_lines[0][:-2].strip()
                blocks.append(p_para([p_math(expr, display=True)]))
                i += 1
                continue
            i += 1
            while i < n:
                cur = lines[i].strip()
                if cur.endswith("$$"):
                    math_lines.append(cur[:-2])
                    i += 1
                    break
                math_lines.append(cur)
                i += 1
            blocks.append(p_para([p_math("\n".join(math_lines).strip(), display=True)]))
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            blocks.append(p_header(len(hm.group(1)), parse_inlines(hm.group(2).strip())))
            i += 1
            continue

        if i + 1 < n and "|" in line and is_table_delimiter(lines[i + 1]):
            header_cells = split_table_row(line)
            rows = [header_cells]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(split_table_row(lines[i]))
                i += 1
            blocks.append(p_table(rows))
            continue

        if line.lstrip().startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                quote_lines.append(unquote_markdown_line(lines[i]))
                i += 1
            inner = markdown_to_pandoc_ast("\n".join(quote_lines))["blocks"]
            blocks.append(p_blockquote(inner))
            continue

        if _BULLET_LIST_RE.match(line.lstrip()):
            items: list[list[dict[str, object]]] = []
            while i < n and _BULLET_LIST_RE.match(lines[i].lstrip()):
                bm = _BULLET_LIST_RE.match(lines[i].lstrip())
                assert bm is not None
                items.append([p_plain(parse_inlines(bm.group(1).strip()))])
                i += 1
            blocks.append(p_bullet_list(items))
            continue

        om = _ORDERED_LIST_RE.match(line.lstrip())
        if om:
            start = int(om.group(1))
            items = []
            while i < n:
                cur_m = _ORDERED_LIST_RE.match(lines[i].lstrip())
                if not cur_m:
                    break
                items.append([p_plain(parse_inlines(cur_m.group(2).strip()))])
                i += 1
            blocks.append(p_ordered_list(items, start=start))
            continue

        para_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and fence_info(lines[i]) is None
            and not _HEADING_RE.match(lines[i])
            and not lines[i].lstrip().startswith(">")
            and not _BULLET_LIST_RE.match(lines[i].lstrip())
            and not _ORDERED_LIST_RE.match(lines[i].lstrip())
            and not (i + 1 < n and "|" in lines[i] and is_table_delimiter(lines[i + 1]))
        ):
            para_lines.append(lines[i].strip())
            i += 1
        blocks.append(p_para(parse_inlines(" ".join(para_lines))))

    pandoc_meta: dict[str, object] = {}
    if meta:
        for key, value in meta.items():
            pandoc_meta[key] = {"t": "MetaString", "c": str(value)}
    return {
        "pandoc-api-version": PANDOC_API_VERSION,
        "meta": pandoc_meta,
        "blocks": blocks,
    }


def _inlines_to_gfm(inlines: list[dict[str, object]]) -> str:
    parts: list[str] = []
    for node in inlines:
        t = node.get("t")
        c = node.get("c")
        if t == "Str":
            parts.append(str(c))
        elif t == "Space":
            parts.append(" ")
        elif t in {"SoftBreak", "LineBreak"}:
            parts.append("\n")
        elif t == "Emph":
            parts.append(f"*{_inlines_to_gfm(c)}*")
        elif t == "Strong":
            parts.append(f"**{_inlines_to_gfm(c)}**")
        elif t == "Code":
            parts.append(f"`{c[1]}`")
        elif t == "Math":
            kind = c[0]["t"]
            parts.append(f"$${c[1]}$$" if kind == "DisplayMath" else f"${c[1]}$")
        elif t == "Link":
            parts.append(f"[{_inlines_to_gfm(c[1])}]({c[2][0]})")
        elif t == "Image":
            parts.append(f"![{_inlines_to_gfm(c[1])}]({c[2][0]})")
    return "".join(parts)


def pandoc_ast_to_gfm(doc: dict[str, object]) -> str:
    """Render a Pandoc JSON AST back to GitHub Flavored Markdown."""
    out: list[str] = []
    for block in doc.get("blocks", []):
        t = block.get("t")
        c = block.get("c")
        if t == "Header":
            out.append(f"{'#' * int(c[0])} {_inlines_to_gfm(c[2])}")
        elif t in {"Para", "Plain"}:
            out.append(_inlines_to_gfm(c))
        elif t == "CodeBlock":
            classes = c[0][1]
            lang = classes[0] if classes else ""
            out.append(f"```{lang}\n{c[1]}\n```")
        elif t == "RawBlock":
            out.append(str(c[1]))
        elif t == "BlockQuote":
            inner = pandoc_ast_to_gfm({"blocks": c}).strip()
            out.append("\n".join(f"> {line}" if line else ">" for line in inner.splitlines()))
        elif t == "BulletList":
            out.append(
                "\n".join(
                    f"- {pandoc_ast_to_gfm({'blocks': item}).strip()}"
                    for item in c
                )
            )
        elif t == "OrderedList":
            start = int(c[0][0])
            out.append(
                "\n".join(
                    f"{start + idx}. {pandoc_ast_to_gfm({'blocks': item}).strip()}"
                    for idx, item in enumerate(c[1])
                )
            )
        elif t == "Table":
            head_rows = c[3][1]
            body_rows = c[4][0][3] if c[4] else []
            all_rows = head_rows + body_rows
            rendered_rows = []
            for row in all_rows:
                cells = [
                    pandoc_ast_to_gfm({"blocks": cell[4]}).strip().replace("\n", "<br>")
                    for cell in row[1]
                ]
                rendered_rows.append("| " + " | ".join(cells) + " |")
            if rendered_rows:
                width = len(all_rows[0][1])
                sep = "| " + " | ".join("---" for _ in range(width)) + " |"
                out.append("\n".join([rendered_rows[0], sep, *rendered_rows[1:]]))
    return "\n\n".join(out) + ("\n" if out else "")


def build_pandoc_json(markdown: str, meta: dict[str, object] | None = None) -> str:
    ast = markdown_to_pandoc_ast(markdown, meta=meta)
    return json.dumps(ast, indent=2, ensure_ascii=False) + "\n"
