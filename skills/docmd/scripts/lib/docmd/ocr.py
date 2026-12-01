"""Offline OCR, RapidLayout block ordering, and optional VLM escalation."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import threading
import urllib.error
import urllib.request

from .config import BudgetError, OcrConfig, log_info, log_warning
from .verify import matches_any


def _accelerator_compile(
    core,
    model,
    compile_model,
    config: OcrConfig,
    disabled: dict[str, bool],
    compile_config: dict | None = None,
):
    candidates = config.device_candidates()
    if not candidates:
        return None
    try:
        available = getattr(core, "available_devices", [])
    except Exception:
        available = []
    for device in candidates:
        if disabled.get(device) or device not in available:
            continue
        try:
            compiled = compile_model(
                core, model, device_name=device, config=compile_config
            )
            config.compiled_device = device
            return compiled
        except Exception:
            disabled[device] = True
    return None


def _build_ocr_engine(config: OcrConfig):
    from openvino import Core
    from rapidocr import RapidOCR
    from rapidocr.utils.typings import EngineType, ModelType, OCRVersion

    original_compile = Core.compile_model
    disabled = {"GPU": False, "NPU": False}

    def patched_compile(self, model, device_name=None, compile_config=None):
        if device_name and str(device_name).upper() != "CPU":
            return original_compile(
                self, model, device_name=device_name, config=compile_config
            )
        compiled = _accelerator_compile(
            self, model, original_compile, config, disabled, compile_config
        )
        if compiled is not None:
            return compiled
        config.compiled_device = "CPU"
        return original_compile(
            self, model, device_name="CPU", config=compile_config
        )

    model_type = ModelType.TINY if config.model == "tiny" else ModelType.SMALL
    params = {
        "Det.engine_type": EngineType.OPENVINO,
        "Det.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_type": model_type,
        "Rec.engine_type": EngineType.OPENVINO,
        "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Rec.model_type": model_type,
        "Cls.engine_type": EngineType.OPENVINO,
        "Global.log_level": "error",
    }
    if config.threads > 0:
        params["EngineConfig.openvino.inference_num_threads"] = config.threads

    Core.compile_model = patched_compile
    try:
        engine = RapidOCR(params=params)
        if hasattr(engine, "_load_det_model"):
            engine._load_det_model()
        if hasattr(engine, "_load_rec_model"):
            engine._load_rec_model()
        return engine
    finally:
        Core.compile_model = original_compile


class OcrEngine:
    def __init__(self, config: OcrConfig | None = None) -> None:
        self.config = config or OcrConfig.from_env()
        self._engine = None
        self._layout_engine = None
        self._lock = threading.Lock()
        self.dropped_blocks = 0

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._engine is None:
                self._engine = _build_ocr_engine(self.config)
                log_info(
                    "ocr: compiled on "
                    f"{self.config.compiled_device or 'CPU'} "
                    f"({self.config.model} model)"
                )

    def __call__(self, data):
        with self._lock:
            if self._engine is None:
                self._engine = _build_ocr_engine(self.config)
                log_info(
                    "ocr: compiled on "
                    f"{self.config.compiled_device or 'CPU'} "
                    f"({self.config.model} model)"
                )
            return self._engine(data)

    def record_dropped(self, count: int = 1) -> None:
        if count > 0:
            with self._lock:
                self.dropped_blocks += count

    def layout(self, data: bytes):
        with self._lock:
            if self._layout_engine is None:
                from rapid_layout import RapidLayout

                self._layout_engine = RapidLayout()
            return self._layout_engine(data)


def load_ocr_engine(config: OcrConfig | None = None) -> OcrEngine:
    return OcrEngine(config)


class LayoutEngine:
    def __init__(self) -> None:
        self._engine = None
        self._lock = threading.Lock()

    def __call__(self, data: bytes):
        with self._lock:
            if self._engine is None:
                from rapid_layout import RapidLayout

                self._engine = RapidLayout()
            return self._engine(data)


def load_layout_engine() -> LayoutEngine:
    return LayoutEngine()


class OcrCache(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.Lock()

    def get_or_set(self, key: str, func) -> str:
        with self._lock:
            if key in self:
                return self[key]
            if len(self) >= 1000:
                self.clear()
        val = func()
        with self._lock:
            self[key] = val
            return val


def order_pdf_lines(
    lines: list[dict[str, object]],
    page_width: float,
) -> list[dict[str, object]]:
    if len(lines) < 2:
        return lines

    gap = max(24.0, page_width * 0.1)
    ordered = sorted(lines, key=lambda line: line["bbox"][0])
    clusters: list[list[dict[str, object]]] = []
    for line in ordered:
        x0 = line["bbox"][0]
        if not clusters or x0 - clusters[-1][-1]["bbox"][0] > gap:
            clusters.append([line])
        else:
            clusters[-1].append(line)

    merged: list[list[dict[str, object]]] = []
    for cluster in clusters:
        if merged:
            previous_x1 = max(line["bbox"][2] for line in merged[-1])
            cluster_x0 = min(line["bbox"][0] for line in cluster)
            if cluster_x0 < previous_x1:
                merged[-1].extend(cluster)
                continue
        merged.append(cluster)

    if len(merged) < 2:
        return sorted(lines, key=lambda line: (line["bbox"][1], line["bbox"][0]))

    ordered_lines: list[dict[str, object]] = []
    for cluster in sorted(merged, key=lambda group: min(line["bbox"][0] for line in group)):
        ordered_lines.extend(
            sorted(cluster, key=lambda line: (line["bbox"][1], line["bbox"][0]))
        )
    return ordered_lines


def ocr_items(engine, data):
    result = engine(data)
    if isinstance(result, tuple):
        yield from result[0] or []
        return
    boxes = getattr(result, "boxes", None)
    texts = getattr(result, "txts", None) or ()
    scores = getattr(result, "scores", None) or ()
    if boxes is None:
        return
    yield from zip(boxes, texts, scores)


def page_image_coverage(page) -> float:
    page_area = max(1.0, page.rect.width * page.rect.height)
    largest = 0.0
    try:
        infos = page.get_image_info()
    except Exception:
        return 0.0
    for info in infos:
        bbox = info.get("bbox")
        if not bbox:
            continue
        area = max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])
        largest = max(largest, area)
    return largest / page_area


def ocr_confidence_threshold(engine) -> float:
    config = getattr(engine, "config", None)
    value = getattr(config, "confidence", 0.5)
    return 0.5 if value is None else float(value)


def ocr_pdf_page(
    page,
    engine,
    digital_texts: list[str] | None = None,
    max_image_pixels: int | None = None,
    rendered_pixmap=None,
    rendered_png: bytes | None = None,
) -> list[dict[str, object]] | None:
    if hasattr(engine, "ensure_loaded"):
        engine.ensure_loaded()
    pixmap = rendered_pixmap
    if pixmap is None:
        try:
            pixmap = page.get_pixmap(dpi=200)
        except Exception as exc:
            log_warning(f"OCR failed for page {page.number + 1}: {exc}")
            return None
    if not pixmap or pixmap.width <= 0 or pixmap.height <= 0:
        return None
    if max_image_pixels is not None and pixmap.width * pixmap.height > max_image_pixels:
        raise BudgetError(
            f"image budget exceeded for page {page.number + 1}: "
            f"{pixmap.width * pixmap.height} pixels (limit {max_image_pixels})"
        )
    scale_x = page.rect.width / pixmap.width
    scale_y = page.rect.height / pixmap.height
    threshold = ocr_confidence_threshold(engine)
    digital_texts = digital_texts or []

    image_bytes = rendered_png if rendered_png is not None else pixmap.tobytes("png")
    lines: list[dict[str, object]] = []
    try:
        items = list(ocr_items(engine, image_bytes))
    except Exception as exc:
        log_warning(f"OCR failed for page {page.number + 1}: {exc}")
        return None
    for item in items:
        box, text, score = item
        text = text.strip()
        if not text or score is None or math.isnan(score) or score < threshold:
            if hasattr(engine, "record_dropped"):
                engine.record_dropped()
            continue
        if len(text) <= 2 and not matches_any(text, digital_texts):
            if hasattr(engine, "record_dropped"):
                engine.record_dropped()
            continue
        xs = [point[0] for point in box]
        ys = [point[1] for point in box]
        bbox = (
            min(xs) * scale_x,
            min(ys) * scale_y,
            max(xs) * scale_x,
            max(ys) * scale_y,
        )
        lines.append(
            {
                "text": text,
                "size": round(bbox[3] - bbox[1], 1),
                "bbox": bbox,
                "page": page.number,
                "page_height": page.rect.height,
                "page_width": page.rect.width,
                "ocr": True,
                "confidence": float(score),
            }
        )
    return lines


def extract_layout_blocks(engine, image: bytes) -> list[dict[str, object]]:
    """Extract layout blocks using RapidLayout if available."""
    if engine is None:
        return []
    layout_fn = getattr(engine, "layout", None) or (engine if callable(engine) else None)
    if layout_fn is None:
        return []
    try:
        res = layout_fn(image)
        boxes = getattr(res, "boxes", None)
        classes = getattr(res, "class_names", None) or ()
        scores = getattr(res, "scores", None) or ()
        if boxes is None:
            return []
        blocks: list[dict[str, object]] = []
        for box, cls, score in zip(boxes, classes, scores):
            if score is None or math.isnan(score) or score < 0.4:
                continue
            blocks.append(
                {
                    "bbox": (
                        float(box[0]),
                        float(box[1]),
                        float(box[2]),
                        float(box[3]),
                    ),
                    "class": str(cls),
                    "score": float(score),
                }
            )
        return blocks
    except Exception as exc:
        if not getattr(engine, "_layout_failed", False):
            setattr(engine, "_layout_failed", True)
            log_info(f"layout: unavailable ({exc}); using geometric ordering")
        return []


def order_lines_by_layout(
    lines: list[dict[str, object]],
    page_width: float,
    page_height: float,
    layout_blocks: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    if len(lines) < 2:
        return lines

    if not layout_blocks:
        return order_pdf_lines(lines, page_width)

    block_lines: list[list[dict[str, object]]] = [[] for _ in layout_blocks]
    unassigned: list[dict[str, object]] = []

    for line in lines:
        cx = (line["bbox"][0] + line["bbox"][2]) / 2
        cy = (line["bbox"][1] + line["bbox"][3]) / 2

        matched_idx = None
        min_area = float("inf")

        for idx, block in enumerate(layout_blocks):
            bx0, by0, bx1, by1 = block["bbox"]
            if (bx0 - 5 <= cx <= bx1 + 5) and (by0 - 5 <= cy <= by1 + 5):
                area = max(1.0, (bx1 - bx0) * (by1 - by0))
                if area < min_area:
                    min_area = area
                    matched_idx = idx

        if matched_idx is not None:
            line["layout_class"] = layout_blocks[matched_idx].get("class", "text")
            block_lines[matched_idx].append(line)
        else:
            unassigned.append(line)

    def block_key(idx: int):
        block = layout_blocks[idx]
        cls = block.get("class", "text")
        b = block["bbox"]
        priority = 1
        if cls == "header" or (
            b[3] < page_height * 0.15 and (b[2] - b[0]) > page_width * 0.5
        ):
            priority = 0
        elif cls == "footer" or (
            b[1] > page_height * 0.85 and (b[2] - b[0]) > page_width * 0.5
        ):
            priority = 2
        return (priority, round(b[1] / 30), b[0])

    ordered_block_indices = sorted(range(len(layout_blocks)), key=block_key)

    result: list[dict[str, object]] = []
    for idx in ordered_block_indices:
        b_lines = block_lines[idx]
        if not b_lines:
            continue
        bw = layout_blocks[idx]["bbox"][2] - layout_blocks[idx]["bbox"][0]
        result.extend(order_pdf_lines(b_lines, bw))

    if unassigned:
        result.extend(order_pdf_lines(unassigned, page_width))

    return result


def ocr_image_text(engine, image: bytes) -> str:
    if hasattr(engine, "ensure_loaded"):
        engine.ensure_loaded()
    try:
        raw_items = list(ocr_items(engine, image))
    except Exception as exc:
        log_warning(f"OCR failed for image: {exc}")
        return ""
    threshold = ocr_confidence_threshold(engine)
    lines: list[dict[str, object]] = []
    for box, text, score in raw_items:
        cleaned = text.strip()
        if not cleaned or score is None or math.isnan(score) or score < threshold:
            if hasattr(engine, "record_dropped"):
                engine.record_dropped()
            continue
        if len(cleaned) <= 2:
            if hasattr(engine, "record_dropped"):
                engine.record_dropped()
            continue
        xs = [point[0] for point in box]
        ys = [point[1] for point in box]
        lines.append(
            {
                "text": cleaned,
                "bbox": (min(xs), min(ys), max(xs), max(ys)),
            }
        )
    if not lines:
        return ""
    max_x = max(line["bbox"][2] for line in lines)
    max_y = max(line["bbox"][3] for line in lines)
    layout_blocks = extract_layout_blocks(engine, image)
    ordered = order_lines_by_layout(
        lines,
        page_width=max_x,
        page_height=max_y,
        layout_blocks=layout_blocks,
    )
    return " ".join(line["text"] for line in ordered)


def cached_image_ocr(
    ocr_engine: OcrEngine, image: bytes, ocr_cache: dict[str, str]
) -> str:
    digest = hashlib.sha256(image).hexdigest()
    if hasattr(ocr_cache, "get_or_set"):
        return ocr_cache.get_or_set(digest, lambda: ocr_image_text(ocr_engine, image))
    if digest not in ocr_cache:
        if len(ocr_cache) >= 1000:
            ocr_cache.clear()
        try:
            ocr_cache[digest] = ocr_image_text(ocr_engine, image)
        except Exception:
            ocr_cache[digest] = ""
    return ocr_cache[digest]


def describe_image_with_vlm(
    image_bytes: bytes,
    vlm_url: str,
    vlm_model: str = "gpt-4o-mini",
    vlm_api_key: str | None = None,
    prompt: str = "Transcribe or summarize this figure concisely in GitHub Flavored Markdown.",
) -> str:
    """Escalate an image crop to an OpenAI-compatible VLM endpoint."""
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": vlm_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
    }
    headers = {"Content-Type": "application/json"}
    if vlm_api_key:
        headers["Authorization"] = f"Bearer {vlm_api_key}"
    request = urllib.request.Request(
        vlm_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
        choices = data.get("choices") or []
        if choices:
            content = (choices[0].get("message") or {}).get("content") or ""
            return str(content).strip()
    except Exception as exc:
        log_warning(f"vlm: escalation failed ({exc})")
    return ""
