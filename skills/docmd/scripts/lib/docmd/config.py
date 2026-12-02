"""Configuration, CLI parser, constants, and exception hierarchy for docmd."""

from __future__ import annotations

import argparse
import os
import re
import sys

VERSION = "0.2.1"

IMAGE_MIME_TYPES = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "wmf": "image/x-wmf",
    "emf": "image/x-emf",
    "jpx": "image/jpx",
    "jp2": "image/jp2",
    "jbig2": "image/jbig2",
}
IMAGE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/x-wmf": ".wmf",
    "image/x-emf": ".emf",
    "image/jpx": ".jpx",
    "image/jp2": ".jp2",
    "image/jbig2": ".jbig2",
}
IMAGE_TEXT_PREFIX = "> *[Image Text]*: "
SUPPORTED_EXTENSIONS = {".docx", ".pptx", ".pdf"}
READABLE_EXTENSIONS = SUPPORTED_EXTENSIONS | {".xlsx"}
EXPORT_EXTENSIONS = {".docx", ".pptx", ".pdf", ".xlsx"}
SOURCE_TEXT_EXTENSIONS = {".md", ".markdown", ".csv"}
TABLE_DELIMITER_CELL_RE = re.compile(r"^:?-{3,}:?$")
TABLE_ERROR = "table row column count does not match header"
LINK_RE = re.compile(
    r"!?\[[^\]]*\]\(\s*(?:<([^>]+)>|((?:[^()]|\([^()]*\))+?))(?:\s+[\"'][^)]*[\"'])?\s*\)"
)
REFERENCE_DEF_RE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(\S.*)$")
HTML_IMAGE_RE = re.compile(
    r"<img\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
    re.IGNORECASE,
)
LIST_ITEM_RE = re.compile(
    r"^\s*[\u00b7\u2022\u25aa\u25ab\u25e6\u25cf\u25cb\u25a0\u25a1\u2013\u2014\u2043\-]\s+"
)
INLINE_PROTECT_RE = re.compile(
    r"(`+[^`]*?`+|!?\[[^\]]*\]\([^)]*\)|<[^>]+>|(?:https?://|www\.)\S+)"
)
DATA_URI_RE = re.compile(
    r"!\[([^\]]*)\]\(data:(image/[^;)]+);base64,([A-Za-z0-9+/=]+)\)"
)
ASSET_FILE_RE = re.compile(r"^image-\d{3,}\.[A-Za-z0-9]+$")

TYPOGRAPHY_TRANSLATION = str.maketrans(
    {
        0x00A0: " ",
        0x2007: " ",
        0x200B: "",
        0x200C: "",
        0x200D: "",
        0x2010: "-",
        0x2011: "-",
        0x2012: "-",
        0x2013: "-",
        0x2014: "-",
        0x2015: "-",
        0x2018: "'",
        0x2019: "'",
        0x201A: "'",
        0x201B: "'",
        0x201C: '"',
        0x201D: '"',
        0x201E: '"',
        0x201F: '"',
        0x2026: "...",
        0x202F: " ",
        0x205F: " ",
        0x2060: "",
        0x3000: " ",
        0xFEFF: "",
        0xFFFD: "",
    }
)
# Retained for callers that used the old name; this is typography normalisation.
ASCII_TRANSLATION = TYPOGRAPHY_TRANSLATION

_QUIET = False


def set_quiet(quiet: bool) -> None:
    global _QUIET
    _QUIET = quiet


def log_info(message: str) -> None:
    if not _QUIET:
        print(f"docmd: {message}", file=sys.stderr)


def log_warning(message: str) -> None:
    print(f"docmd: warning: {message}", file=sys.stderr)


_CLI_NAMESPACES: list[dict[str, object]] = []


def register_cli_namespace(namespace: dict[str, object]) -> None:
    if all(existing is not namespace for existing in _CLI_NAMESPACES):
        _CLI_NAMESPACES.append(namespace)


def resolve_hook(name: str, default):
    for ns in reversed(_CLI_NAMESPACES):
        candidate = ns.get(name)
        if candidate is not None and candidate is not default:
            return candidate
    return default


class CorruptDocumentError(Exception):
    """The input is not a readable document of the declared format."""


class EncryptedDocumentError(Exception):
    """The input is encrypted and no valid password was supplied."""


class OcrError(RuntimeError):
    """The OCR backend could not be loaded or configured."""


class BudgetError(RuntimeError):
    """A configured resource budget was exceeded."""


def _env_budget(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"invalid {name} {raw!r}: expected a positive integer") from exc
    if value <= 0:
        raise ValueError(f"invalid {name} {raw!r}: expected a positive integer")
    return value


class ConversionOptions:
    def __init__(
        self,
        include_images: bool = True,
        include_forms: bool = True,
        use_ocr: bool = True,
        password: str | None = None,
        verify: bool = False,
        quiet: bool = False,
        stdout: bool = False,
        jobs: int = 1,
        sanitize: bool = True,
        page_markers: bool = False,
        json_output: bool = False,
        pandoc_json: bool = False,
        vlm_url: str | None = None,
        vlm_model: str = "gpt-4o-mini",
        vlm_api_key: str | None = None,
        max_bytes: int | None = None,
        max_pages: int | None = None,
        max_image_pixels: int | None = None,
        template: str | None = None,
        css: str | None = None,
        to_format: str | None = None,
    ) -> None:
        if jobs < 1:
            raise ValueError("jobs must be at least 1")
        self.include_images = include_images
        self.include_forms = include_forms
        self.use_ocr = use_ocr
        self.password = password
        self.verify = verify
        self.quiet = quiet
        self.stdout = stdout
        self.jobs = jobs
        self.sanitize = sanitize
        self.page_markers = page_markers
        self.json_output = json_output
        self.pandoc_json = pandoc_json
        self.vlm_url = vlm_url
        self.vlm_model = vlm_model
        self.vlm_api_key = vlm_api_key
        self.template = template
        self.css = css
        self.to_format = to_format
        self.max_bytes = (
            max_bytes
            if max_bytes is not None
            else _env_budget("DOCMD_MAX_BYTES", 100 * 1024 * 1024)
        )
        self.max_pages = (
            max_pages
            if max_pages is not None
            else _env_budget("DOCMD_MAX_PAGES", 2_000)
        )
        self.max_image_pixels = (
            max_image_pixels
            if max_image_pixels is not None
            else _env_budget("DOCMD_MAX_IMAGE_PIXELS", 100_000_000)
        )

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "ConversionOptions":
        password = args.password or os.environ.get("DOCMD_PASSWORD")
        vlm_url = args.vlm_url or os.environ.get("DOCMD_VLM_URL")
        vlm_model = args.vlm_model or os.environ.get("DOCMD_VLM_MODEL") or "gpt-4o-mini"
        vlm_api_key = os.environ.get("DOCMD_VLM_API_KEY")
        return cls(
            include_images=not args.no_images,
            include_forms=args.forms,
            use_ocr=not args.no_ocr,
            password=password,
            verify=args.verify,
            quiet=args.quiet,
            stdout=args.stdout,
            jobs=max(1, args.jobs),
            sanitize=not args.no_sanitize,
            page_markers=args.page_markers,
            json_output=args.json,
            pandoc_json=args.pandoc_json,
            vlm_url=vlm_url,
            vlm_model=vlm_model,
            vlm_api_key=vlm_api_key,
            template=args.template,
            css=args.css,
            to_format=args.to,
        )


class OcrConfig:
    VALID_DEVICES = ("auto", "cpu", "gpu", "npu")
    VALID_MODELS = ("tiny", "small")

    def __init__(
        self,
        device: str = "auto",
        model: str = "tiny",
        threads: int | None = None,
        confidence: float | None = None,
    ) -> None:
        self.device = device
        self.model = model
        self.confidence = 0.5 if confidence is None else confidence
        self.compiled_device = ""
        self.threads = (
            min(4, os.cpu_count() or 1)
            if threads is None or threads <= 0
            else threads
        )

    @classmethod
    def from_env(cls) -> "OcrConfig":
        device = os.environ.get("DOCMD_OCR_DEVICE", "auto").strip().lower()
        model = os.environ.get("DOCMD_OCR_MODEL", "tiny").strip().lower()
        if device not in cls.VALID_DEVICES:
            raise ValueError(
                f"invalid DOCMD_OCR_DEVICE {device!r}; "
                f"accepted values: {', '.join(cls.VALID_DEVICES)}"
            )
        if model not in cls.VALID_MODELS:
            raise ValueError(
                f"invalid DOCMD_OCR_MODEL {model!r}; "
                f"accepted values: {', '.join(cls.VALID_MODELS)}"
            )
        env_threads = os.environ.get("DOCMD_OCR_THREADS")
        threads = None
        if env_threads is not None and env_threads.strip():
            try:
                threads = int(env_threads)
            except ValueError as exc:
                raise ValueError(
                    f"invalid DOCMD_OCR_THREADS {env_threads!r}: expected an integer"
                ) from exc
        env_confidence = os.environ.get("DOCMD_OCR_CONFIDENCE")
        confidence = None
        if env_confidence is not None and env_confidence.strip():
            try:
                confidence = float(env_confidence)
            except ValueError as exc:
                raise ValueError(
                    f"invalid DOCMD_OCR_CONFIDENCE {env_confidence!r}: expected a number"
                ) from exc
            if not 0.0 <= confidence <= 1.0:
                raise ValueError(
                    f"invalid DOCMD_OCR_CONFIDENCE {env_confidence!r}: expected 0.0 to 1.0"
                )
        return cls(
            device=device,
            model=model,
            threads=threads,
            confidence=confidence,
        )

    def device_candidates(self) -> tuple[str, ...]:
        if self.device == "cpu":
            return ()
        if self.device == "gpu":
            return ("GPU",)
        if self.device == "npu":
            return ("NPU",)
        return ("NPU", "GPU")


class DocmdArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = DocmdArgumentParser(
        prog="docmd",
        description="Convert Office documents and PDFs to GitHub Flavored Markdown.",
    )
    parser.add_argument("input_path", metavar="INPUT", help="Input document or directory.")
    parser.add_argument(
        "-o",
        "--out",
        metavar="PATH",
        default="./out",
        help="Output file or directory (default: ./out/).",
    )
    parser.add_argument("--stdout", action="store_true", help="Write Markdown to stdout.")
    parser.add_argument("--no-images", action="store_true", help="Omit extracted images.")
    parser.add_argument(
        "--forms",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include or omit PDF form fields (default: enabled).",
    )
    parser.add_argument("--no-ocr", action="store_true", help="Disable OCR.")
    parser.add_argument(
        "--no-sanitize",
        action="store_true",
        help="Disable typography normalisation.",
    )
    parser.add_argument(
        "--page-markers",
        action="store_true",
        help="Emit <!-- page N --> comments in PDF output.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON metadata alongside Markdown (or to stdout with --stdout).",
    )
    parser.add_argument(
        "--pandoc-json",
        action="store_true",
        help="Emit Pandoc-compatible JSON AST alongside Markdown (or to stdout with --stdout).",
    )
    parser.add_argument(
        "--vlm-url",
        metavar="URL",
        help="Optional OpenAI-compatible VLM endpoint for figure/equation escalation (or DOCMD_VLM_URL).",
    )
    parser.add_argument(
        "--vlm-model",
        metavar="MODEL",
        help="Model name for --vlm-url (default: DOCMD_VLM_MODEL or gpt-4o-mini).",
    )
    parser.add_argument(
        "--template",
        metavar="PATH",
        help="Optional template file (.docx, .pptx, .xlsx) for export styling.",
    )
    parser.add_argument(
        "--css",
        "--style",
        dest="css",
        metavar="PATH",
        help="Optional CSS stylesheet for PDF, XLSX, DOCX, or PPTX export.",
    )
    parser.add_argument(
        "--to",
        metavar="FORMAT",
        choices=("docx", "pptx", "pdf", "xlsx", "md"),
        help="Target output format when converting Markdown or CSV (docx, pptx, pdf, xlsx, md).",
    )
    parser.add_argument("--password", metavar="SECRET", help="Password for encrypted documents.")
    parser.add_argument("--verify", action="store_true", help="Verify generated Markdown.")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=2,
        metavar="N",
        help="Maximum concurrent documents for directory input (default: 2).",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress progress logs.")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
        help="Show version information.",
    )
    return parser
