"""Markdown verification, typography normalisation, asset extraction, and JSON export."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
import unicodedata
from pathlib import Path
from urllib.parse import quote, unquote

from .config import (
    ASSET_FILE_RE,
    DATA_URI_RE,
    HTML_IMAGE_RE,
    IMAGE_EXTENSIONS,
    INLINE_PROTECT_RE,
    LINK_RE,
    REFERENCE_DEF_RE,
    TABLE_DELIMITER_CELL_RE,
    TABLE_ERROR,
    TYPOGRAPHY_TRANSLATION,
)

DISALLOWED_CATEGORY_RANGES = [
    (0, 8), (11, 12), (14, 31), (127, 159), (173, 173), (1536, 1541),
    (1564, 1564), (1757, 1757), (1807, 1807), (2192, 2193), (2274, 2274),
    (6158, 6158), (8203, 8207), (8234, 8238), (8288, 8292), (8294, 8303),
    (55296, 63743), (65279, 65279), (65529, 65531), (69821, 69821),
    (69837, 69837), (78896, 78911), (113824, 113827), (119155, 119162),
    (917505, 917505), (917536, 917631), (983040, 1048573), (1048576, 1114109),
]
_DISALLOWED_TRANSLATION: dict[int, None] | None = None


def get_disallowed_translation() -> dict[int, None]:
    global _DISALLOWED_TRANSLATION
    if _DISALLOWED_TRANSLATION is None:
        _DISALLOWED_TRANSLATION = {
            cp: None
            for start, end in DISALLOWED_CATEGORY_RANGES
            for cp in range(start, end + 1)
        }
    return _DISALLOWED_TRANSLATION


def normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[a-z0-9]+", normalized))


def token_similarity(left: str, right: str) -> float:
    a = set(normalize_text(left).split())
    b = set(normalize_text(right).split())
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def text_matches(left: str, right: str, threshold: float = 0.8) -> bool:
    na = normalize_text(left)
    nb = normalize_text(right)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) >= 4 and (na in nb or nb in na):
        return True
    return token_similarity(left, right) >= threshold


def matches_any(text: str, candidates: list[str], threshold: float = 0.8) -> bool:
    return any(text_matches(text, candidate, threshold) for candidate in candidates)


def markdown_table(rows: list[list[str]]) -> list[str]:
    width = max((len(row) for row in rows), default=0)
    if width == 0:
        return []

    normalized = []
    for row in rows:
        cells = [
            cell.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\n", "<br>")
            .replace("\v", "<br>")
            .replace("|", "\\|")
            .strip()
            for cell in row
        ]
        normalized.append(cells + [""] * (width - len(cells)))

    header = "| " + " | ".join(normalized[0]) + " |"
    separator = "| " + " | ".join("---" for _ in range(width)) + " |"
    return [header, separator, *("| " + " | ".join(row) + " |" for row in normalized[1:])]


def split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]

    cells = []
    cell = []
    escaped = False
    code_len = 0
    i = 0
    n = len(stripped)
    while i < n:
        char = stripped[i]
        if escaped:
            cell.append(char)
            escaped = False
            i += 1
        elif char == "\\":
            cell.append(char)
            escaped = True
            i += 1
        elif char == "`":
            run_len = 0
            while i + run_len < n and stripped[i + run_len] == "`":
                run_len += 1
            cell.append("`" * run_len)
            if code_len == 0:
                code_len = run_len
            elif code_len == run_len:
                code_len = 0
            i += run_len
        elif char == "|" and code_len == 0:
            cells.append("".join(cell).strip())
            cell = []
            i += 1
        else:
            cell.append(char)
            i += 1
    cells.append("".join(cell).strip())
    return cells


def is_table_delimiter(line: str) -> bool:
    if "|" not in line:
        return False
    cells = split_table_row(line)
    return bool(cells) and all(
        TABLE_DELIMITER_CELL_RE.fullmatch(cell) for cell in cells
    )


def unquote_markdown_line(line: str) -> str:
    """Strip blockquote markers so quoted tables are checked like top-level ones."""
    stripped = line.lstrip()
    while stripped.startswith(">"):
        stripped = stripped[1:].lstrip()
    return stripped


def fence_info(line: str) -> tuple[str, int, str] | None:
    stripped = line.lstrip()
    if not stripped or stripped[0] not in ("`", "~"):
        return None
    char = stripped[0]
    count = 0
    while count < len(stripped) and stripped[count] == char:
        count += 1
    if count < 3:
        return None
    info = stripped[count:].strip()
    return (char, count, info)


def fence_marker(line: str) -> str | None:
    info = fence_info(line)
    return (info[0] * info[1]) if info is not None else None


def verify_markdown_counts(
    markdown: str, base_dir: Path | None = None
) -> tuple[list[str], dict[str, int]]:
    errors: list[str] = []
    counts = {"fences": 0, "tables": 0, "links": 0, "images": 0}
    fence_state: tuple[str, int] | None = None
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        info = fence_info(line)
        if info is not None:
            if fence_state is None:
                fence_state = (info[0], info[1])
                counts["fences"] += 1
            elif fence_state[0] == info[0] and info[1] >= fence_state[1] and not info[2]:
                fence_state = None
            index += 1
            continue
        if fence_state is None and index + 1 < len(lines):
            header = unquote_markdown_line(line)
            delimiter = unquote_markdown_line(lines[index + 1])
            if "|" in header and is_table_delimiter(delimiter):
                header_count = len(split_table_row(header))
                mismatch = len(split_table_row(delimiter)) != header_count
                counts["tables"] += 1
                index += 2
                while index < len(lines):
                    row = unquote_markdown_line(lines[index])
                    if not row.strip() or "|" not in row:
                        break
                    if len(split_table_row(row)) != header_count:
                        mismatch = True
                    index += 1
                if mismatch:
                    errors.append(TABLE_ERROR)
                continue
        index += 1
    if fence_state is not None:
        errors.append("unbalanced code fence")

    asset_lines = []
    fence_state = None
    for line in lines:
        info = fence_info(line)
        if info is not None:
            if fence_state is None:
                fence_state = (info[0], info[1])
            elif fence_state[0] == info[0] and info[1] >= fence_state[1] and not info[2]:
                fence_state = None
            continue
        if fence_state is None:
            asset_lines.append(line)

    base = (Path.cwd() if base_dir is None else Path(base_dir)).resolve()

    def check_target(target: str) -> None:
        target = target.strip()
        if not target or target.startswith("#"):
            return
        lowered = target.lower()
        if lowered.startswith(
            ("http://", "https://", "mailto:", "data:", "file:", "//")
        ):
            return
        link = target.split("#", 1)[0].split("?", 1)[0]
        if not link:
            return
        resolved = (base / unquote(link)).resolve()
        if not resolved.is_relative_to(base):
            errors.append(f"missing asset: {target}")
            return
        if not resolved.is_file():
            errors.append(f"missing asset: {target}")
        elif resolved.stat().st_size == 0:
            errors.append(f"zero-byte asset: {target}")

    for line in asset_lines:
        match = LINK_RE.search(line)
        while match is not None:
            target = (match.group(1) or match.group(2) or "").strip()
            if match.group(0).lstrip().startswith("!"):
                counts["images"] += 1
            else:
                counts["links"] += 1
            check_target(target)
            match = LINK_RE.search(line, match.end())

    for match in HTML_IMAGE_RE.finditer("\n".join(asset_lines)):
        target = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        counts["images"] += 1
        check_target(target)

    for line in asset_lines:
        stripped = unquote_markdown_line(line)
        match = REFERENCE_DEF_RE.match(stripped)
        if match is None:
            continue
        target = match.group(2).strip()
        if target.startswith("<") and ">" in target:
            target = target[1 : target.index(">")]
        else:
            target = target.split()[0] if target.split() else ""
        counts["links"] += 1
        check_target(target)

    return errors, counts


def verify_markdown(markdown: str, base_dir: Path | None = None) -> list[str]:
    return verify_markdown_counts(markdown, base_dir)[0]


def _normalize_prose(segment: str) -> str:
    text = unicodedata.normalize("NFC", segment)
    text = text.translate(get_disallowed_translation())
    return text.translate(TYPOGRAPHY_TRANSLATION)


def _normalize_markdown_line(line: str) -> str:
    if REFERENCE_DEF_RE.match(line):
        return line
    parts: list[str] = []
    position = 0
    for match in INLINE_PROTECT_RE.finditer(line):
        parts.append(_normalize_prose(line[position : match.start()]))
        parts.append(match.group(0))
        position = match.end()
    parts.append(_normalize_prose(line[position:]))
    return "".join(parts)


def normalize_typography(markdown: str) -> str:
    """Normalise prose typography without rewriting code or link destinations."""
    lines = markdown.splitlines(keepends=True)
    output: list[str] = []
    fence_state: tuple[str, int] | None = None
    for line in lines:
        body = line.rstrip("\r\n")
        suffix = line[len(body) :]
        info = fence_info(body)
        if info is not None:
            output.append(body + suffix)
            if fence_state is None:
                fence_state = (info[0], info[1])
            elif fence_state[0] == info[0] and info[1] >= fence_state[1] and not info[2]:
                fence_state = None
            continue
        if fence_state is not None:
            output.append(body + suffix)
        else:
            output.append(_normalize_markdown_line(body) + suffix)
    return "".join(output)


def sanitize_ascii(markdown: str) -> str:
    """Backward-compatible alias for normalize_typography."""
    return normalize_typography(markdown)


def _clear_generated_assets(assets: Path) -> None:
    if not assets.is_dir():
        return
    for path in assets.iterdir():
        if path.is_file() and ASSET_FILE_RE.match(path.name):
            path.unlink()
    try:
        assets.rmdir()
    except OSError:
        pass


def write_markdown(markdown: str, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    assets = output.parent / f"{output.stem}.assets"
    if not DATA_URI_RE.search(markdown):
        output.write_text(markdown, encoding="utf-8")
        _clear_generated_assets(assets)
        return

    temp_assets = assets.with_name(
        f".{assets.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    if temp_assets.exists():
        shutil.rmtree(temp_assets)
    temp_assets.mkdir(parents=True)
    counter = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        content_type = match.group(2)
        extension = IMAGE_EXTENSIONS.get(content_type, ".bin")
        name = f"image-{counter:03d}{extension}"
        (temp_assets / name).write_bytes(base64.b64decode(match.group(3)))
        href = quote(f"{assets.name}/{name}")
        return f"![{match.group(1)}]({href})"

    rendered = DATA_URI_RE.sub(replace, markdown)
    if assets.is_dir():
        for path in assets.iterdir():
            if path.is_file() and not ASSET_FILE_RE.match(path.name):
                shutil.copy2(path, temp_assets / path.name)
        shutil.rmtree(assets)
    temp_assets.replace(assets)
    output.write_text(rendered, encoding="utf-8")


def build_json_payload(
    source: Path, markdown: str, metadata: dict[str, object] | None = None
) -> str:
    payload: dict[str, object] = {
        "source": str(source),
        "format": source.suffix.lower().lstrip("."),
        "markdown": markdown,
    }
    if metadata:
        payload.update(metadata)
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
