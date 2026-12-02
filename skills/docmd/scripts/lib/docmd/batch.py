"""Document dispatch, batch worker orchestration, and CLI entrypoint."""

from __future__ import annotations

import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .ast import build_pandoc_json
from .config import (
    BudgetError,
    ConversionOptions,
    CorruptDocumentError,
    EXPORT_EXTENSIONS,
    EncryptedDocumentError,
    OcrConfig,
    OcrError,
    READABLE_EXTENSIONS,
    SOURCE_TEXT_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
    build_parser,
    log_warning,
    set_quiet,
)
from .export import (
    convert_xlsx,
    export_csv_to_xlsx,
    export_markdown_to_docx,
    export_markdown_to_pdf,
    export_markdown_to_pptx,
    export_markdown_to_xlsx,
)
from .ocr import OcrCache, OcrEngine, load_ocr_engine
from .office import convert_docx, convert_pptx
from .pdf import convert_pdf
from .verify import (
    _clear_generated_assets,
    build_json_payload,
    markdown_table,
    normalize_typography,
    verify_markdown_counts,
    write_markdown,
)


def convert_document(
    source: Path,
    include_images: bool = True,
    password: str | None = None,
    use_ocr: bool = True,
    ocr_engine: OcrEngine | None = None,
    ocr_cache: dict[str, str] | None = None,
    max_pages: int | None = None,
    max_image_pixels: int | None = None,
    include_forms: bool = True,
    page_markers: bool = False,
    vlm_url: str | None = None,
    vlm_model: str = "gpt-4o-mini",
    vlm_api_key: str | None = None,
    metadata_out: dict[str, object] | None = None,
) -> str:
    suffix = source.suffix.lower()
    if suffix not in READABLE_EXTENSIONS:
        raise ValueError(f"unsupported input format: {source.suffix}")
    try:
        if suffix == ".docx":
            return convert_docx(source, include_images, password)
        if suffix == ".pptx":
            return convert_pptx(source, include_images, password)
        if suffix == ".xlsx":
            return convert_xlsx(source, password)
        return convert_pdf(
            source,
            include_images,
            password,
            use_ocr,
            ocr_engine=ocr_engine,
            ocr_cache=ocr_cache,
            max_pages=max_pages,
            max_image_pixels=max_image_pixels,
            include_forms=include_forms,
            page_markers=page_markers,
            vlm_url=vlm_url,
            vlm_model=vlm_model,
            vlm_api_key=vlm_api_key,
            metadata_out=metadata_out,
        )
    except (CorruptDocumentError, EncryptedDocumentError, OcrError, BudgetError):
        raise
    except Exception as exc:
        raise CorruptDocumentError(f"corrupt document: {source}") from exc


def discover_documents(source: Path, exclude: Path | None = None) -> list[Path]:
    documents = []
    excluded = exclude.resolve() if exclude is not None else None
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        if excluded is not None and path.resolve().is_relative_to(excluded):
            continue
        relative = path.relative_to(source)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.suffix.lower() in SUPPORTED_EXTENSIONS:
            documents.append(path)
    return sorted(documents)


def exit_code_for(exc: Exception) -> int:
    if isinstance(exc, EncryptedDocumentError):
        return 3
    if isinstance(exc, CorruptDocumentError):
        return 2
    return 1


def convert_source(
    source: Path,
    options: ConversionOptions,
    ocr_engine: OcrEngine | None = None,
    ocr_cache: dict[str, str] | None = None,
    metadata_out: dict[str, object] | None = None,
) -> tuple[str | None, int]:
    try:
        try:
            size = source.stat().st_size
        except OSError:
            size = 0
        if size > options.max_bytes:
            raise BudgetError(
                f"byte budget exceeded for {source}: {size} bytes "
                f"(limit {options.max_bytes})"
            )
        markdown = convert_document(
            source,
            include_images=options.include_images,
            password=options.password,
            use_ocr=options.use_ocr,
            ocr_engine=ocr_engine,
            ocr_cache=ocr_cache,
            max_pages=options.max_pages,
            max_image_pixels=options.max_image_pixels,
            include_forms=options.include_forms,
            page_markers=options.page_markers,
            vlm_url=options.vlm_url,
            vlm_model=options.vlm_model,
            vlm_api_key=options.vlm_api_key,
            metadata_out=metadata_out,
        )
        if not markdown.strip():
            raise CorruptDocumentError(
                f"no content could be extracted from {source}"
            )
    except Exception as exc:
        print(f"docmd: error: {exc}", file=sys.stderr)
        return None, exit_code_for(exc)
    if options.sanitize:
        markdown = normalize_typography(markdown)
    return markdown, 0


def report_verify_errors(markdown: str, base_dir: Path) -> int:
    from .config import log_info

    errors, counts = verify_markdown_counts(markdown, base_dir)
    log_info(
        "verify: checked "
        f"{counts['fences']} fence(s), {counts['tables']} table(s), "
        f"{counts['links']} link(s), {counts['images']} image(s)"
    )
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


def document_output_path(out: Path, source: Path, document: Path) -> Path:
    relative = document.relative_to(source)
    return out / relative.parent / f"{relative.stem}.md"


def convert_one(
    document: Path,
    output: Path,
    options: ConversionOptions,
    ocr_engine: OcrEngine | None = None,
    ocr_cache: dict[str, str] | None = None,
    announce: bool = True,
) -> int:
    metadata: dict[str, object] | None = {} if options.json_output else None
    markdown, status = convert_source(
        document,
        options,
        ocr_engine=ocr_engine,
        ocr_cache=ocr_cache,
        metadata_out=metadata,
    )
    if status != 0:
        return status
    try:
        write_markdown(markdown or "", output)
        if options.json_output:
            output.with_suffix(".json").write_text(
                build_json_payload(document, markdown or "", metadata),
                encoding="utf-8",
            )
        if options.pandoc_json:
            output.with_suffix(".pandoc.json").write_text(
                build_pandoc_json(markdown or "", meta={"source": document.name}),
                encoding="utf-8",
            )
    except OSError as exc:
        print(f"docmd: error: cannot write {output}: {exc}", file=sys.stderr)
        return 1
    if options.verify:
        try:
            verified_text = output.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"docmd: error: cannot read {output}: {exc}", file=sys.stderr)
            return 1
        if report_verify_errors(verified_text, output.parent):
            return 1
    if announce and not options.quiet:
        print(f"docmd: wrote {output}", file=sys.stderr)
    return 0


def commit_staged_output(staged: Path, final: Path) -> None:
    final.parent.mkdir(parents=True, exist_ok=True)
    staged_assets = staged.parent / f"{staged.stem}.assets"
    final_assets = final.parent / f"{final.stem}.assets"
    if staged_assets.is_dir():
        final_assets.mkdir(parents=True, exist_ok=True)
        for path in final_assets.iterdir():
            if path.is_file():
                from .config import ASSET_FILE_RE

                if ASSET_FILE_RE.match(path.name):
                    path.unlink()
        for path in staged_assets.iterdir():
            shutil.move(str(path), final_assets / path.name)
        try:
            staged_assets.rmdir()
        except OSError:
            pass
    else:
        _clear_generated_assets(final_assets)
    for suffix in (".json", ".pandoc.json"):
        staged_sidecar = staged.with_suffix(suffix)
        if staged_sidecar.is_file():
            staged_sidecar.replace(final.with_suffix(suffix))
    staged.replace(final)


def convert_directory(
    source: Path, out: Path, options: ConversionOptions
) -> int:
    if options.stdout:
        print(
            "docmd: error: --stdout is not supported for directory input",
            file=sys.stderr,
        )
        return 1
    documents = discover_documents(source, exclude=out)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"docmd: error: cannot create output directory: {exc}", file=sys.stderr)
        return 1
    if not documents:
        return 0

    seen_outputs: dict[Path, Path] = {}
    for document in documents:
        dest = document_output_path(out, source, document)
        if dest in seen_outputs:
            print(
                f"docmd: error: stem collision: '{document}' and '{seen_outputs[dest]}' both target '{dest}'",
                file=sys.stderr,
            )
            return 1
        seen_outputs[dest] = document

    ocr_engine = load_ocr_engine() if options.use_ocr else None
    ocr_cache = OcrCache()
    stage_root = Path(tempfile.mkdtemp(prefix=".docmd-stage-", dir=out))
    results: dict[Path, tuple[Path, int]] = {}

    def staged_path(document: Path) -> Path:
        relative = document.relative_to(source)
        return stage_root / relative.parent / f"{relative.stem}.md"

    try:
        if options.jobs == 1:
            for document in documents:
                output = staged_path(document)
                status = convert_one(
                    document,
                    output,
                    options,
                    ocr_engine=ocr_engine,
                    ocr_cache=ocr_cache,
                    announce=False,
                )
                results[document] = (output, status)
        else:
            def run_worker(doc: Path, output_path: Path) -> tuple[Path, int]:
                status = convert_one(
                    doc,
                    output_path,
                    options,
                    ocr_engine=ocr_engine,
                    ocr_cache=ocr_cache,
                    announce=False,
                )
                return (output_path, status)

            with ThreadPoolExecutor(max_workers=options.jobs) as pool:
                futures = {
                    pool.submit(run_worker, document, staged_path(document)): document
                    for document in documents
                }
                for future in as_completed(futures):
                    document = futures[future]
                    output_path, status = future.result()
                    results[document] = (output_path, status)

        first_error: int | None = None
        for document in documents:
            staged, status = results[document]
            if status != 0:
                first_error = status
                break
            final = document_output_path(out, source, document)
            try:
                commit_staged_output(staged, final)
            except OSError as exc:
                print(f"docmd: error: cannot write {final}: {exc}", file=sys.stderr)
                first_error = 1
                break
            if not options.quiet:
                print(f"docmd: wrote {final}", file=sys.stderr)
        if first_error is not None:
            for stale in documents[documents.index(document) :]:
                final = document_output_path(out, source, stale)
                try:
                    if final.is_file():
                        final.unlink()
                    _clear_generated_assets(final.parent / f"{final.stem}.assets")
                except OSError as exc:
                    log_warning(f"cannot remove stale output {final}: {exc}")
        return first_error or 0
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def _export_source(source: Path, args, options: ConversionOptions) -> int:
    import csv

    src_ext = source.suffix.lower()
    out = Path(args.out)
    if options.to_format:
        target_ext = f".{options.to_format}"
    elif out.suffix:
        target_ext = out.suffix.lower()
    else:
        target_ext = ".xlsx" if src_ext == ".csv" else ".docx"

    valid_targets = EXPORT_EXTENSIONS | {".md"}
    if target_ext not in valid_targets:
        print(f"docmd: error: unsupported output format: {target_ext}", file=sys.stderr)
        return 1

    if options.stdout and target_ext != ".md":
        print(
            f"docmd: error: --stdout is not supported for {target_ext} output",
            file=sys.stderr,
        )
        return 1

    template_path: Path | None = None
    if options.template:
        template_path = Path(options.template)
        if not template_path.is_file():
            print(f"docmd: error: template not found: {template_path}", file=sys.stderr)
            return 1

    css_text: str | None = None
    if options.css:
        css_path = Path(options.css)
        if not css_path.is_file():
            print(f"docmd: error: stylesheet not found: {css_path}", file=sys.stderr)
            return 1
        try:
            css_text = css_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"docmd: error: cannot read stylesheet: {exc}", file=sys.stderr)
            return 1

    if not options.stdout:
        if out.is_dir() or not out.suffix:
            output = out / f"{source.stem}{target_ext}"
        else:
            output = out
        try:
            if output.resolve() == source.resolve():
                print(
                    f"docmd: error: output path is the input path: {output}",
                    file=sys.stderr,
                )
                return 1
        except OSError:
            pass
    else:
        output = out

    try:
        if src_ext == ".csv" and target_ext == ".xlsx":
            export_csv_to_xlsx(
                source, output, css_text=css_text, template_path=template_path
            )
            return 0

        if src_ext == ".csv":
            with source.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
            markdown = markdown_table(rows)
            if markdown and not markdown.endswith("\n"):
                markdown += "\n"
        else:
            markdown = source.read_text(encoding="utf-8")

        if target_ext == ".md":
            if options.stdout:
                sys.stdout.reconfigure(encoding="utf-8")
                sys.stdout.write(markdown)
                return 0
            write_markdown(markdown, output)
            return 0
        if target_ext == ".docx":
            export_markdown_to_docx(
                markdown,
                output,
                template_path=template_path,
                css_text=css_text,
                base_dir=source.parent,
            )
        elif target_ext == ".pptx":
            export_markdown_to_pptx(
                markdown,
                output,
                template_path=template_path,
                css_text=css_text,
                base_dir=source.parent,
            )
        elif target_ext == ".pdf":
            export_markdown_to_pdf(
                markdown,
                output,
                css_text=css_text,
                base_dir=source.parent,
            )
        elif target_ext == ".xlsx":
            export_markdown_to_xlsx(
                markdown,
                output,
                css_text=css_text,
                template_path=template_path,
            )
    except (OSError, ValueError) as exc:
        print(f"docmd: error: {exc}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    args = build_parser().parse_args()
    set_quiet(args.quiet)
    if not args.input_path or not args.input_path.strip():
        print("docmd: error: input path cannot be empty", file=sys.stderr)
        return 1
    if args.jobs < 1:
        print("docmd: error: --jobs must be at least 1", file=sys.stderr)
        return 1
    if args.password:
        log_warning(
            "--password exposes the secret in the process list; "
            "prefer DOCMD_PASSWORD"
        )
    try:
        if not args.no_ocr:
            OcrConfig.from_env()
        options = ConversionOptions.from_args(args)
    except ValueError as exc:
        print(f"docmd: error: {exc}", file=sys.stderr)
        return 1
    source = Path(args.input_path)
    if not source.exists():
        print(f"docmd: error: input not found: {source}", file=sys.stderr)
        return 1

    if source.is_dir():
        return convert_directory(source, Path(args.out), options)

    if source.suffix.lower() in SOURCE_TEXT_EXTENSIONS:
        return _export_source(source, args, options)

    metadata: dict[str, object] | None = {} if options.json_output else None
    markdown, status = convert_source(source, options, metadata_out=metadata)
    if status != 0:
        return status

    if options.stdout:
        if options.verify and report_verify_errors(markdown or "", Path.cwd()):
            return 1
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            if options.pandoc_json:
                sys.stdout.write(
                    build_pandoc_json(markdown or "", meta={"source": source.name})
                )
            elif options.json_output:
                sys.stdout.write(build_json_payload(source, markdown or "", metadata))
            else:
                sys.stdout.write(markdown or "")
        except BrokenPipeError:
            pass
        return 0

    out = Path(args.out)
    if out.is_dir() or not out.suffix:
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"docmd: error: cannot create output directory: {exc}", file=sys.stderr)
            return 1
        output = out / f"{source.stem}.md"
    else:
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"docmd: error: cannot create output directory: {exc}", file=sys.stderr)
            return 1
        output = out

    try:
        if output.resolve() == source.resolve():
            print(
                f"docmd: error: output path is the input path: {output}",
                file=sys.stderr,
            )
            return 1
    except OSError:
        pass

    try:
        write_markdown(markdown or "", output)
        if options.json_output:
            output.with_suffix(".json").write_text(
                build_json_payload(source, markdown or "", metadata),
                encoding="utf-8",
            )
        if options.pandoc_json:
            output.with_suffix(".pandoc.json").write_text(
                build_pandoc_json(markdown or "", meta={"source": source.name}),
                encoding="utf-8",
            )
    except OSError as exc:
        print(f"docmd: error: cannot write output: {exc}", file=sys.stderr)
        return 1

    if options.verify:
        try:
            verified_text = output.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"docmd: error: cannot read output: {exc}", file=sys.stderr)
            return 1
        if report_verify_errors(verified_text, output.parent):
            return 1
    return 0
