"""Offline OCR adapter for PNG/JPEG images.

The OCR executable and language data are resolved from the trusted application
runtime, never from a request.  OCR coordinates are kept private and rebuilt
from the immutable source when an export is rendered or verified.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from .core import EngineError, _fail

PROFILE = "image.ocr.v1"
DECLARED_LOSSES = ["image-reencode.v1"]
WARNINGS = ["ocr-visual-review-required.v1"]
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
MAX_IMAGE_SIDE = 12_000
MAX_OCR_OUTPUT_BYTES = 2 * 1024 * 1024
OCR_PAGE_TIMEOUT_SECONDS = 4.0
OCR_PASS_BUDGET_SECONDS = 32.0
_NAME_RE = re.compile(r"[^/\\\x00]{1,255}\Z")


def _source_name(source_name: str, suffixes: tuple[str, ...]) -> str:
    if not isinstance(source_name, str) or not _NAME_RE.fullmatch(source_name):
        _fail("INVALID_REQUEST", "Неверное имя снимка файла.")
    suffix = Path(source_name).suffix.lower()
    if suffix not in suffixes:
        _fail("UNSUPPORTED_FORMAT", "Поддерживаются изображения PNG и JPEG.")
    return suffix


def _runtime() -> tuple[Path, Path]:
    """Return the trusted OCR root and binary, or a non-sensitive error."""
    override = os.environ.get("NEITRA_OCR_RUNTIME")
    if override:
        roots = [Path(override)]
    else:
        roots = [
            Path(sys.executable).resolve().parent / "_internal" / "ocr",
            Path(sys.executable).resolve().parent / "ocr",
            Path(__file__).resolve().parents[1] / "runtime" / "ocr",
        ]
    exe_name = "tesseract.exe" if os.name == "nt" else "tesseract"
    for candidate in roots:
        try:
            root = candidate.resolve(strict=True)
            exe = (root / exe_name).resolve(strict=True)
            tessdata = (root / "tessdata").resolve(strict=True)
            if not root.is_dir() or not tessdata.is_dir():
                continue
            if not exe.is_file() or not exe.is_relative_to(root):
                continue
            if not all((tessdata / f"{lang}.traineddata").is_file()
                       for lang in ("eng", "rus")):
                continue
            return root, exe
        except (OSError, RuntimeError, ValueError):
            continue
    _fail("OCR_UNAVAILABLE", "Локальный модуль OCR с русским и английским языками недоступен.")


def _open_image(raw: bytes, source_name: str):
    _source_name(source_name, (".png", ".jpg", ".jpeg"))
    if not isinstance(raw, bytes) or not raw:
        _fail("INVALID_IMAGE", "Не удалось прочитать изображение.")
    if len(raw) > MAX_SOURCE_BYTES:
        _fail("FILE_TOO_LARGE", "Изображение превышает ограничение размера 10 МиБ.")
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError

        with Image.open(io.BytesIO(raw)) as opened:
            extension = Path(source_name).suffix.lower()
            expected_format = "PNG" if extension == ".png" else "JPEG"
            if (opened.format != expected_format or getattr(opened, "n_frames", 1) != 1):
                _fail("UNSUPPORTED_IMAGE", "Поддерживаются только однослойные PNG и JPEG.")
            width, height = opened.size
            _check_dimensions(width, height)
            oriented = ImageOps.exif_transpose(opened)
            # Re-encoding through RGB strips EXIF, profiles, comments, and
            # ancillary chunks. Transparent source pixels are shown on white.
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = oriented.convert("RGB")
            _check_dimensions(*image.size)
            return image
    except EngineError:
        raise
    except Exception as exc:
        # Do not expose decoder details; they can contain private paths or data.
        from PIL import Image

        if isinstance(exc, getattr(Image, "DecompressionBombError", ())):
            _fail("RESOURCE_LIMIT", "Изображение превышает ограничение размера в пикселях.")
        _fail("INVALID_IMAGE", "Не удалось прочитать изображение.")


def _check_dimensions(width: int, height: int) -> None:
    if (type(width) is not int or type(height) is not int or width < 1 or height < 1
            or width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE
            or width * height > MAX_IMAGE_PIXELS):
        _fail("RESOURCE_LIMIT", "Размер изображения превышает безопасное ограничение.")


def _parse_box_file(raw: bytes, width: int, height: int) -> list[dict[str, Any]]:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        _fail("OCR_FAILED", "Локальный модуль OCR вернул неподдерживаемый результат.")
    glyphs: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) == 5:
            glyph, numbers = " ", fields
        elif len(fields) >= 6:
            glyph, numbers = " ".join(fields[:-5]), fields[-5:]
        else:
            _fail("OCR_FAILED", "Локальный модуль OCR вернул неподдерживаемый результат.")
        try:
            left, bottom, right, top, page_index = (int(value) for value in numbers)
        except ValueError:
            _fail("OCR_FAILED", "Локальный модуль OCR вернул неподдерживаемый результат.")
        if page_index != 0:
            continue
        if not glyph:
            glyph = " "
        # One Tesseract box must correspond to one Unicode codepoint so the
        # editor's codepoint ranges remain faithful to the geometry map.
        if len(glyph) != 1 or any(ord(ch) < 32 and ch not in "\t\n\r" for ch in glyph):
            _fail("OCR_UNMAPPED", "OCR-диапазон нельзя точно привязать к области изображения.")
        if (left < 0 or bottom < 0 or right > width or top > height
                or right <= left or top <= bottom):
            _fail("OCR_UNMAPPED", "OCR-диапазон нельзя точно привязать к области изображения.")
        # Tesseract box coordinates start at the image's lower-left corner.
        glyphs.append({
            "text": glyph,
            "box": (left, height - top, right, height - bottom),
        })
    return glyphs


def _runtime_env(tessdata: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    env["TESSDATA_PREFIX"] = str(tessdata.parent)
    return env


def _ocr_glyphs(image, *, timeout: float | None = None) -> list[dict[str, Any]]:
    """Run local Tesseract once; retain only bounded character boxes."""
    from PIL import Image

    root, executable = _runtime()
    tessdata = (root / "tessdata").resolve(strict=True)
    allowed = timeout if timeout is not None else OCR_PAGE_TIMEOUT_SECONDS
    if allowed <= 0:
        _fail("OCR_TIMEOUT", "Превышено время локального распознавания.")
    temp_root = os.environ.get("NEITRA_OCR_TEMP")
    with tempfile.TemporaryDirectory(prefix="neitra-ocr-", dir=temp_root) as tmp_name:
        tmp = Path(tmp_name)
        input_path = tmp / "page.png"
        output_base = tmp / "result"
        box_path = tmp / "result.box"
        image.save(input_path, format="PNG", optimize=False)
        args = [
            str(executable), str(input_path), str(output_base),
            "--tessdata-dir", str(tessdata),
            "-l", "rus+eng", "--oem", "1", "--psm", "6",
            "-c", "tessedit_create_boxfile=1",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            completed = subprocess.run(
                args, shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(tmp), env=_runtime_env(tessdata), timeout=allowed,
                check=False, creationflags=creationflags,
            )
        except subprocess.TimeoutExpired:
            _fail("OCR_TIMEOUT", "Превышено время локального распознавания.")
        except OSError as exc:
            raise EngineError("OCR_UNAVAILABLE", "Локальный модуль OCR недоступен.") from exc
        if completed.returncode != 0 or not box_path.is_file():
            _fail("OCR_FAILED", "Локальное распознавание не удалось завершить.")
        if box_path.stat().st_size > MAX_OCR_OUTPUT_BYTES:
            _fail("RESOURCE_LIMIT", "Результат OCR превышает безопасное ограничение.")
        boxes = box_path.read_bytes()
    return _parse_box_file(boxes, image.width, image.height)


def _lines_from_glyphs(glyphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group makebox glyphs into stable lines while retaining per-codepoint boxes."""
    if not glyphs:
        return []
    groups: list[list[dict[str, Any]]] = []
    centers: list[float] = []
    heights = [item["box"][3] - item["box"][1]
               for item in glyphs if item["text"].strip()]
    median_height = sorted(heights)[len(heights) // 2] if heights else 8
    line_tolerance = max(3.0, median_height * 0.55)
    for glyph in glyphs:
        top, bottom = glyph["box"][1], glyph["box"][3]
        center = (top + bottom) / 2
        if not groups or abs(center - centers[-1]) > line_tolerance:
            groups.append([glyph])
            centers.append(center)
        else:
            groups[-1].append(glyph)
            centers[-1] = sum((item["box"][1] + item["box"][3]) / 2
                              for item in groups[-1]) / len(groups[-1])
    result: list[dict[str, Any]] = []
    for index, group in enumerate(groups, 1):
        chars: list[str] = []
        boxes: list[tuple[int, int, int, int] | None] = []
        previous = None
        for glyph in group:
            char, box = glyph["text"], glyph["box"]
            if char != " " and previous is not None:
                previous_box = previous["box"]
                gap = box[0] - previous_box[2]
                if gap > max(2.0, median_height * 0.42):
                    chars.append(" ")
                    boxes.append((previous_box[2], min(previous_box[1], box[1]),
                                  box[0], max(previous_box[3], box[3])))
            if char != " " or chars:
                chars.append(char)
                boxes.append(box)
            previous = glyph
        while chars and chars[-1].isspace():
            chars.pop()
            boxes.pop()
        text = "".join(chars)
        if text:
            result.append({"line": index, "text": text, "boxes": boxes})
    return result


def _ocr_surfaces(image, prefix: str, *, timeout: float | None = None) -> list[dict[str, Any]]:
    lines = _lines_from_glyphs(_ocr_glyphs(image, timeout=timeout))
    return [
        {"id": f"{prefix}:l{line['line']:04d}",
         "location": f"{prefix} line {line['line']}",
         "text": line["text"], "_boxes": line["boxes"]}
        for line in lines
    ]


def _public_surfaces(surfaces: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"id": item["id"], "location": item["location"], "text": item["text"]}
            for item in surfaces]


def inspect(raw: bytes, source_name: str) -> dict[str, Any]:
    """Inspect an immutable PNG/JPEG snapshot using local rus+eng OCR."""
    _source_name(source_name, (".png", ".jpg", ".jpeg"))
    image = _open_image(raw, source_name)
    surfaces = _ocr_surfaces(image, "image:ocr")
    return {
        "profile": PROFILE,
        "surfaces": _public_surfaces(surfaces),
        "declared_losses": list(DECLARED_LOSSES),
        "warnings": list(WARNINGS),
        "block_codes": [],
    }


def _validate_edits(edits: list[dict[str, Any]], surfaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(edits, list) or len(edits) > 10_000:
        _fail("INVALID_EDITS", "Неверный список диапазонов для скрытия.")
    by_id = {item["id"]: item for item in surfaces}
    normalized: list[dict[str, Any]] = []
    intervals: dict[str, list[tuple[int, int]]] = {}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"surface_id", "start", "end", "replacement"}:
            _fail("INVALID_EDITS", "Неверный состав диапазона для скрытия.")
        surface_id, start, end, replacement = (edit["surface_id"], edit["start"],
                                                edit["end"], edit["replacement"])
        if (not isinstance(surface_id, str) or type(start) is not int or type(end) is not int
                or not isinstance(replacement, str) or not replacement or len(replacement) > 100
                or any(ord(char) < 32 for char in replacement)):
            _fail("INVALID_EDITS", "Неверный диапазон для скрытия.")
        surface = by_id.get(surface_id)
        if surface is None or not (0 <= start < end <= len(surface["text"])):
            _fail("INVALID_EDITS", "Диапазон не относится к найденной текстовой области.")
        if not surface["text"][start:end].strip():
            _fail("INVALID_EDITS", "Для скрытия требуется непустой текст.")
        for old_start, old_end in intervals.setdefault(surface_id, []):
            if start < old_end and old_start < end:
                _fail("INVALID_EDITS", "Диапазоны для скрытия пересекаются.")
        intervals[surface_id].append((start, end))
        normalized.append({"surface_id": surface_id, "start": start, "end": end,
                           "replacement": replacement})
    return normalized


def _edit_rect(boxes, start: int, end: int, size: tuple[int, int]) -> tuple[int, int, int, int]:
    width, height = size
    selected = [box for box in boxes[start:end] if box is not None]
    if not selected:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к области изображения.")
    x0 = max(0, min(int(box[0]) for box in selected))
    y0 = max(0, min(int(box[1]) for box in selected))
    x1 = min(width, max(int(box[2]) for box in selected))
    y1 = min(height, max(int(box[3]) for box in selected))
    if x1 <= x0 or y1 <= y0:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к области изображения.")
    return x0, y0, x1, y1


def _trusted_font_path() -> Path | None:
    if os.name == "nt":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        candidate = system_root / "Fonts" / "arial.ttf"
        return candidate if candidate.is_file() else None
    candidates = (
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/Library/Fonts/Arial.ttf"),
    )
    return next((item for item in candidates if item.is_file()), None)


def _draw_replacement(image, rect: tuple[int, int, int, int], replacement: str) -> None:
    from PIL import ImageDraw, ImageFont

    left, top, right, bottom = rect
    box_width, box_height = right - left, bottom - top
    if box_width < 1 or box_height < 1:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к области изображения.")
    draw = ImageDraw.Draw(image)
    draw.rectangle((left, top, right - 1, bottom - 1), fill=(255, 255, 255))
    font_path = _trusted_font_path()
    if font_path is None:
        _fail("OCR_FONT_UNAVAILABLE", "Не найден доверенный шрифт для подписи скрытого диапазона.")
    for font_size in range(max(7, min(28, box_height)), 5, -1):
        font = ImageFont.truetype(str(font_path), font_size)
        bounds = draw.textbbox((0, 0), replacement, font=font)
        text_width, text_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if text_width <= box_width and text_height <= box_height:
            x = left + (box_width - text_width) / 2 - bounds[0]
            y = top + (box_height - text_height) / 2 - bounds[1]
            draw.text((x, y), replacement, font=font, fill=(0, 0, 0))
            return
    _fail("REPLACEMENT_TOO_LARGE", "Подпись скрытого значения не помещается в выделенную область.")


def _apply_image_edits(image, surfaces: list[dict[str, Any]], edits: list[dict[str, Any]]) -> set[tuple[int, int, int, int]]:
    normalized = _validate_edits(edits, surfaces)
    by_id = {item["id"]: item for item in surfaces}
    rects = []
    for edit in normalized:
        surface = by_id[edit["surface_id"]]
        rect = _edit_rect(surface["_boxes"], edit["start"], edit["end"], image.size)
        for prior in rects:
            if rect[0] < prior[2] and prior[0] < rect[2] and rect[1] < prior[3] and prior[1] < rect[3]:
                _fail("INVALID_EDITS", "Области скрытия пересекаются.")
        rects.append(rect)
    for edit, rect in zip(normalized, rects):
        _draw_replacement(image, rect, edit["replacement"])
    return set(rects)


def render(raw: bytes, source_name: str, edits: list[dict[str, Any]]) -> bytes:
    """Write a fresh metadata-free PNG with OCR-selected areas replaced."""
    image = _open_image(raw, source_name)
    surfaces = _ocr_surfaces(image, "image:ocr")
    _apply_image_edits(image, surfaces, edits)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=False)
    encoded = output.getvalue()
    if len(encoded) > 48 * 1024 * 1024:
        _fail("RESOURCE_LIMIT", "Результат изображения превышает ограничение 48 МиБ.")
    return encoded


def _read_clean_png(output: bytes):
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(output)) as opened:
            if opened.format != "PNG" or getattr(opened, "n_frames", 1) != 1:
                _fail("VERIFY_FAILED", "Результат не является однослойным PNG.")
            image = opened.copy()
            _check_dimensions(*image.size)
            if image.mode != "RGB" or opened.info:
                _fail("VERIFY_FAILED", "Результат содержит лишние параметры изображения.")
            if ImageOps.exif_transpose(image).size != image.size:
                _fail("VERIFY_FAILED", "Ориентация результата не прошла проверку.")
            return image
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError("VERIFY_FAILED", "Не удалось повторно открыть результат изображения.") from exc


def verify(raw: bytes, source_name: str, output: bytes, edits: list[dict[str, Any]]) -> dict[str, int]:
    """Rebuild expected pixels separately and compare the reopened PNG exactly."""
    source = _open_image(raw, source_name)
    expected = source.copy()
    # Fresh OCR from the source verifies all ranges and their pixel mapping;
    # this path does not call the writer or read any writer-side buffers.
    surfaces = _ocr_surfaces(source, "image:ocr")
    normalized = _validate_edits(edits, surfaces)
    by_id = {item["id"]: item for item in surfaces}
    rects: list[tuple[int, int, int, int]] = []
    for edit in normalized:
        surface = by_id[edit["surface_id"]]
        rect = _edit_rect(surface["_boxes"], edit["start"], edit["end"], expected.size)
        if any(rect[0] < prior[2] and prior[0] < rect[2]
               and rect[1] < prior[3] and prior[1] < rect[3] for prior in rects):
            _fail("VERIFY_FAILED", "Области скрытия результата пересекаются.")
        rects.append(rect)
    # Intentionally reconstruct this pixel projection in the verifier instead
    # of calling render() or _apply_image_edits().
    from PIL import ImageDraw, ImageFont

    font_path = _trusted_font_path()
    if normalized and font_path is None:
        _fail("OCR_FONT_UNAVAILABLE", "Не найден доверенный шрифт для подписи скрытого диапазона.")
    draw = ImageDraw.Draw(expected)
    for edit, (left, top, right, bottom) in zip(normalized, rects):
        draw.rectangle((left, top, right - 1, bottom - 1), fill=(255, 255, 255))
        box_width, box_height = right - left, bottom - top
        placed = False
        for font_size in range(max(7, min(28, box_height)), 5, -1):
            font = ImageFont.truetype(str(font_path), font_size)
            bounds = draw.textbbox((0, 0), edit["replacement"], font=font)
            text_width, text_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
            if text_width <= box_width and text_height <= box_height:
                x = left + (box_width - text_width) / 2 - bounds[0]
                y = top + (box_height - text_height) / 2 - bounds[1]
                draw.text((x, y), edit["replacement"], font=font, fill=(0, 0, 0))
                placed = True
                break
        if not placed:
            _fail("VERIFY_FAILED", "Подпись скрытого значения не помещается в область.")
    actual = _read_clean_png(output)
    if actual.size != expected.size or actual.tobytes() != expected.tobytes():
        _fail("VERIFY_FAILED", "Пиксели результата не совпали с ожидаемой проекцией.")
    # Prove that all pixels outside the explicitly selected rectangles remain
    # byte-for-byte equal to the EXIF-normalized source image.
    src_bytes, out_bytes = source.tobytes(), actual.tobytes()
    width, height = source.size
    preserved = bytearray(b"\x01") * (width * height)
    for left, top, right, bottom in rects:
        for y in range(top, bottom):
            start = y * width + left
            end = y * width + right
            preserved[start:end] = b"\x00" * (end - start)
    for pixel_index, unchanged in enumerate(preserved):
        if unchanged:
            offset = pixel_index * 3
            if src_bytes[offset:offset + 3] != out_bytes[offset:offset + 3]:
                _fail("VERIFY_FAILED", "Пиксели рядом с выделением изменились.")
    return {"residual_findings": 0}
