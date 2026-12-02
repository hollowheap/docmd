---
name: docmd
description: Convert DOCX, PPTX, and PDF documents into GitHub Flavored Markdown.
license: MIT
compatibility: Requires `uv` to run the bundled PEP 723 script. OCR uses OpenVINO PP-OCRv6 models and needs no system binaries.
agents: engineer, worker
disable-model-invocation: true
metadata:
  version: "0.2.1"
---

# docmd

Convert Office documents and PDFs into GitHub Flavored Markdown.

## When to use

Use `docmd` when an agent or developer needs readable Markdown from `.docx`,
`.pptx`, or `.pdf` files, including extracted images, slide notes, and OCR text.

## Install

```bash
npx skills@1.7.4 add hollowheap/docmd --skill docmd
```

The skill ships one single-file PEP 723 script. `uv` runs it and resolves its
dependencies on first use.

## CLI

Paths are relative to this skill directory.

```bash
uv run --script scripts/docmd <input-path> [-o <out-path>] [--stdout]
      [--no-images] [--forms | --no-forms] [--no-ocr] [--no-sanitize]
      [--page-markers] [--json] [--pandoc-json]
      [--template <path>] [--css <path>] [--to <fmt>]
      [--vlm-url <url>] [--vlm-model <model>]
      [--password <secret>] [--verify] [-j <n>] [-q] [-v] [-h]
```

- `--stdout` writes Markdown to standard output and inlines images as data URIs.
- Full-duplex export: pass a `.md` or `.csv` input with `-o out.{docx,pptx,pdf,xlsx}`
  (or `--to <fmt>`) to generate Office/PDF files. PPTX splits slides on `---`
  (or top-level headings); `> **Speaker Notes:**` populates slide notes.
- `--template <path>` applies a `.docx`, `.pptx`, or `.xlsx` template;
  `--css <path>` (`--style`) styles PDF, XLSX, DOCX, or PPTX output.
- File mode writes `<name>.md` next to a sibling `<name>.assets/` directory.
- Output normalizes smart quotes, dashes, ellipses, and invisible spaces; code
  and link destinations are preserved. `--no-sanitize` disables this pass.
- `--jobs N` converts up to N documents concurrently for directory input
  (default: 2). A failed batch stops at the first failure in sorted order.
- `--verify` checks GFM table columns, code fences, and inline, reference, and
  HTML asset links.
- Prefer `DOCMD_PASSWORD` over `--password`, which exposes the secret in argv.
- Exit codes: `0` success, `1` CLI or runtime failure, `2` corrupt document,
  `3` encrypted document without a valid password.

## OCR

- `DOCMD_OCR_DEVICE=cpu|gpu|npu|auto` selects OpenVINO hardware. Default:
  `auto` (NPU, then GPU, then CPU).
- `DOCMD_OCR_MODEL=tiny|small` selects the PP-OCRv6 model. Default: `tiny`.
- `DOCMD_OCR_THREADS=N` limits OpenVINO CPU inference threads. Default:
  `min(4, cpu_count)`.
- `DOCMD_OCR_CONFIDENCE=0.0..1.0` sets the OCR score gate. Default: `0.5`.
  Invalid OCR environment values abort with exit `1`.

## Consuming output

- Read headings, tables, annotations, form fields, and speaker notes directly as Markdown.
- Use `--stdout` for piped workflows; images are inlined as data URIs.
- Use `--json` for structured metadata or `--pandoc-json` for a Pandoc-compatible AST.
- **Agent visual fallback (no VLM setup required):** When `--vlm-url` is not configured, `docmd` crops complex `figure`, `equation`, unrecovered `table`, and low-confidence OCR `page` regions into `<name>.assets/` and marks them with `<!-- docmd:visual-inspect kind="..." page=... -->`. If you are a multimodal agent, inspect those referenced image files directly with your vision capability to read charts, verify LaTeX equations, or transcribe complex tables.
- Use `--verify` before downstream processing to catch broken tables, fences,
  or asset links.

## References

- `references/docx.md` — DOCX headings, lists, tables, images, and a sample.
- `references/pptx.md` — PPTX slides, speaker notes, tables, and a sample.
- `references/pdf.md` — PDF layout inference, OCR policy, and a sample.

Each guide ships a runnable sample under `references/fixtures/`.

## Verify

`uv run --script scripts/docmd <input> --verify` exits 0 and reports no broken tables, code fences, or asset links.
