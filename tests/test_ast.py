from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from docx import Document

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docmd"
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from docmd.ast import PANDOC_API_VERSION, markdown_to_pandoc_ast, pandoc_ast_to_gfm


def run_docmd(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def test_pandoc_ast_roundtrip() -> None:
    md = (
        "# Title\n\n"
        "Hello *world* with **bold** and $x^2$.\n\n"
        "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "- item one\n- item two\n\n"
        "> *[Note]*: check\n"
    )
    ast = markdown_to_pandoc_ast(md, meta={"source": "doc.pdf"})
    assert ast["pandoc-api-version"] == PANDOC_API_VERSION
    assert ast["meta"]["source"] == {"t": "MetaString", "c": "doc.pdf"}
    rendered = pandoc_ast_to_gfm(ast)
    assert "# Title" in rendered
    assert "*world*" in rendered
    assert "**bold**" in rendered
    assert "$x^2$" in rendered
    assert "| A | B |" in rendered
    assert "- item one" in rendered
    assert "> *[Note]*: check" in rendered


def test_cli_pandoc_json(tmp_path: Path) -> None:
    doc = Document()
    doc.add_heading("AST Heading", level=1)
    doc.add_paragraph("AST body text.")
    source = tmp_path / "ast.docx"
    doc.save(source)

    stdout_res = run_docmd(str(source), "--stdout", "--pandoc-json")
    assert stdout_res.returncode == 0, stdout_res.stderr
    payload = json.loads(stdout_res.stdout)
    assert payload["pandoc-api-version"] == PANDOC_API_VERSION
    assert any(block["t"] == "Header" for block in payload["blocks"])

    out_md = tmp_path / "out" / "ast.md"
    file_res = run_docmd(str(source), "-o", str(out_md), "--pandoc-json")
    assert file_res.returncode == 0, file_res.stderr
    assert out_md.is_file()
    assert out_md.with_suffix(".pandoc.json").is_file()
