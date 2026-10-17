"""Raster-only PDF adapter with local OCR and source-derived verification."""

from __future__ import annotations

import difflib
import hashlib
import io
import math
import re
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Any

from .core import EngineError, _fail
from . import ocr

PROFILE = "pdf.raster-pages.v1"
DECLARED_LOSSES = ["pdf-raster-pages.v1"]
WARNINGS = ["ocr-visual-review-required.v1"]
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_PAGES = 20
RENDER_DPI = 200
MAX_PAGE_PIXELS = 10_000_000
MAX_TOTAL_PIXELS = 80_000_000
MAX_PAGE_TEXT = 250_000
MAX_TOTAL_TEXT = 1_000_000
MAX_SURFACES = 6_000
MAX_OCR_MAPPING_CHARS = 512
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
OCR_PASS_BUDGET_SECONDS = 80.0
OCR_PAGE_TIMEOUT_SECONDS = 15.0
_NAME_RE = re.compile(r"[^/\\\x00]{1,255}\Z")


def _check_name(source_name: str) -> None:
    if not isinstance(source_name, str) or not _NAME_RE.fullmatch(source_name):
        _fail("INVALID_REQUEST", "Неверное имя снимка файла.")
    if Path(source_name).suffix.lower() != ".pdf":
        _fail("UNSUPPORTED_FORMAT", "Поддерживается только PDF.")


def _open_pdf(raw: bytes, source_name: str):
    _check_name(source_name)
    if not isinstance(raw, bytes) or not raw:
        _fail("INVALID_PDF", "Не удалось прочитать PDF.")
    if len(raw) > MAX_SOURCE_BYTES:
        _fail("FILE_TOO_LARGE", "PDF превышает ограничение размера 10 МиБ.")
    if b"%PDF-" not in raw[:1024]:
        _fail("INVALID_PDF", "Файл не является корректным PDF.")
    try:
        from pypdf import PdfReader
        import pypdfium2 as pdfium

        # PDFium accepts some files encrypted with an empty user password.
        # Reject the encryption dictionary itself, even when the PDF opens.
        # Scanner software often writes small structural errors that pypdf's
        # strict mode rejects although PDFium reads the file fine. The
        # preflight is therefore lenient; it only has to spot encryption.
        encrypted = False
        try:
            encrypted = bool(PdfReader(io.BytesIO(raw), strict=False).is_encrypted)
        except Exception:
            encrypted = b"/Encrypt" in raw
        if encrypted:
            _fail("PDF_ENCRYPTED", "PDF с паролем не поддерживается.")
        doc = pdfium.PdfDocument(raw)
        count = len(doc)
        if count < 1:
            doc.close()
            _fail("INVALID_PDF", "PDF не содержит страниц.")
        if count > MAX_PAGES:
            doc.close()
            _fail("RESOURCE_LIMIT", f"PDF содержит больше {MAX_PAGES} страниц.")
        return doc
    except EngineError:
        raise
    except Exception as exc:
        # PDFium's diagnostics may contain source-controlled strings. Keep them
        # out of the protocol response and all logs.
        raise EngineError("INVALID_PDF", "Не удалось прочитать PDF; файл может быть повреждён или защищён паролем.") from exc


def _render_page(page):
    try:
        from PIL import Image
        import pypdfium2.raw as pdfium_c

        width_pt, height_pt = page.get_size()
        rotation = page.get_rotation()
        if (not math.isfinite(width_pt) or not math.isfinite(height_pt)
                or width_pt <= 0 or height_pt <= 0
                or width_pt > 14_400 or height_pt > 14_400
                or rotation not in (0, 90, 180, 270)):
            _fail("RESOURCE_LIMIT", "Размер или ориентация страницы PDF не поддерживается.")
        scale = RENDER_DPI / 72
        # PDFium reports page size after applying the document's intrinsic
        # /Rotate entry. Passing that rotation back to render() would apply it
        # a second time and swap the dimensions incorrectly.
        expected_width = math.ceil(width_pt * scale)
        expected_height = math.ceil(height_pt * scale)
        if (expected_width < 1 or expected_height < 1
                or expected_width > 12_000 or expected_height > 12_000
                or expected_width * expected_height > MAX_PAGE_PIXELS):
            _fail("RESOURCE_LIMIT", "Страница PDF превышает ограничение в пикселях.")
        bitmap = page.render(
            scale=scale, rotation=0,
            fill_color=(255, 255, 255, 255), draw_annots=True,
            may_draw_forms=True, force_bitmap_format=pdfium_c.FPDFBitmap_BGRA,
            rev_byteorder=True,
        )
        rgba = bitmap.to_pil().convert("RGBA")
        canvas = Image.new("RGB", rgba.size, "white")
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        if canvas.size != (expected_width, expected_height):
            _fail("INVALID_PDF", "Размер отрендеренной страницы не прошёл проверку.")
        return canvas, (float(width_pt), float(height_pt), int(rotation))
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError("INVALID_PDF", "Не удалось безопасно отобразить страницу PDF.") from exc


def _text_surfaces(page, page_index: int, image_size: tuple[int, int], geometry) -> list[dict[str, Any]]:
    width_pt, height_pt, rotation = geometry
    if rotation != 0:
        # OCR boxes are already in the rotated rendered coordinate space.
        # Keep reading the source layer for resource/format validation, but do
        # not expose geometry that we cannot map to those pixels exactly.
        textpage = page.get_textpage()
        try:
            text = textpage.get_text_range()
            if len(text) > MAX_PAGE_TEXT:
                _fail("RESOURCE_LIMIT", "Текстовый слой PDF превышает ограничение.")
        finally:
            textpage.close()
        return []
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
        if len(text) > MAX_PAGE_TEXT:
            _fail("RESOURCE_LIMIT", "Текстовый слой PDF превышает ограничение.")
        scale = RENDER_DPI / 72
        boxes: list[tuple[float, float, float, float] | None] = []
        for index, char in enumerate(text):
            if char.isspace() or ord(char) < 32:
                boxes.append(None)
                continue
            try:
                left, bottom, right, top = textpage.get_charbox(index)
                if not all(math.isfinite(value) for value in (left, bottom, right, top)):
                    boxes.append(None)
                    continue
                box = (left * scale, (height_pt - top) * scale,
                       right * scale, (height_pt - bottom) * scale)
                if box[2] <= box[0] or box[3] <= box[1]:
                    boxes.append(None)
                else:
                    boxes.append(box)
            except Exception:
                boxes.append(None)
        surfaces: list[dict[str, Any]] = []
        offset = 0
        line_index = 0
        for part in text.splitlines(keepends=True):
            content = part.rstrip("\r\n")
            if content.strip():
                line_index += 1
                char_boxes = boxes[offset:offset + len(content)]
                if len(char_boxes) != len(content):
                    char_boxes = [None] * len(content)
                surfaces.append({
                    "id": f"pdf:p{page_index + 1:04d}:text:l{line_index:04d}",
                    "location": f"page {page_index + 1} text line {line_index}",
                    "text": content, "_boxes": char_boxes,
                })
            offset += len(part)
        if not text.endswith(("\n", "\r")) and offset < len(text):
            content = text[offset:]
            if content.strip():
                line_index += 1
                surfaces.append({
                    "id": f"pdf:p{page_index + 1:04d}:text:l{line_index:04d}",
                    "location": f"page {page_index + 1} text line {line_index}",
                    "text": content, "_boxes": boxes[offset:offset + len(content)],
                })
        return surfaces
    finally:
        textpage.close()


def _normalized_line(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if not char.isspace())


def _ocr_page_surfaces(image, page_index: int, text_surfaces: list[dict[str, Any]], deadline: float):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _fail("OCR_TIMEOUT", "Превышено общее время локального распознавания PDF.")
    lines = ocr._ocr_surfaces(
        image, f"pdf:p{page_index + 1:04d}:ocr",
        timeout=min(OCR_PAGE_TIMEOUT_SECONDS, remaining),
    )
    text_norms = [_normalized_line(item["text"]) for item in text_surfaces]
    text_rects = []
    for item in text_surfaces:
        boxes = [box for box in item["_boxes"] if box is not None]
        if boxes:
            text_rects.append((min(box[0] for box in boxes), min(box[1] for box in boxes),
                               max(box[2] for box in boxes), max(box[3] for box in boxes)))
    result = []
    for line in lines:
        norm = _normalized_line(line["text"])
        if not norm:
            continue
        ocr_boxes = [box for box in line["_boxes"] if box is not None]
        ocr_rect = (min(box[0] for box in ocr_boxes), min(box[1] for box in ocr_boxes),
                    max(box[2] for box in ocr_boxes), max(box[3] for box in ocr_boxes)) if ocr_boxes else None
        represented = any(norm in candidate
                          or difflib.SequenceMatcher(None, norm, candidate,
                                                     autojunk=False).ratio() >= 0.95
                          for candidate in text_norms if candidate)
        if not represented and ocr_rect:
            ocr_area = max(1, (ocr_rect[2] - ocr_rect[0]) * (ocr_rect[3] - ocr_rect[1]))
            for text_rect in text_rects:
                overlap_width = max(0, min(ocr_rect[2], text_rect[2]) - max(ocr_rect[0], text_rect[0]))
                overlap_height = max(0, min(ocr_rect[3], text_rect[3]) - max(ocr_rect[1], text_rect[1]))
                if overlap_width * overlap_height / ocr_area >= 0.8:
                    represented = True
                    break
        if not represented:
            result.append(line)
    return result, lines


def _source_pages(raw: bytes, source_name: str, *, recognize_all: bool,
                  edits: list[dict[str, Any]] | None = None):
    doc = _open_pdf(raw, source_name)
    selected = edits or []
    needed_ocr_pages = {
        int(match.group(1)) - 1
        for edit in selected if isinstance(edit, dict)
        for match in [re.match(r"pdf:p(\d{4}):", edit.get("surface_id", ""))]
        if match
    }
    if recognize_all:
        needed_ocr_pages = set(range(len(doc)))
    budget = min(170.0, max(OCR_PASS_BUDGET_SECONDS, 20.0 + 10.0 * len(doc)))
    deadline = time.monotonic() + budget
    images = []
    all_surfaces: list[dict[str, Any]] = []
    ocr_by_page: dict[int, list[dict[str, Any]]] = {}
    total_pixels = 0
    total_text = 0
    try:
        for page_index in range(len(doc)):
            page = doc[page_index]
            try:
                image, geometry = _render_page(page)
                total_pixels += image.width * image.height
                if total_pixels > MAX_TOTAL_PIXELS:
                    _fail("RESOURCE_LIMIT", "PDF превышает суммарное ограничение в пикселях.")
                text_surfaces = _text_surfaces(page, page_index, image.size, geometry)
                total_text += sum(len(item["text"]) for item in text_surfaces)
                if total_text > MAX_TOTAL_TEXT:
                    _fail("RESOURCE_LIMIT", "Текст PDF превышает суммарное ограничение.")
                surfaces = text_surfaces
                if page_index in needed_ocr_pages:
                    unmatched_ocr, all_ocr = _ocr_page_surfaces(image, page_index, text_surfaces, deadline)
                    surfaces = surfaces + unmatched_ocr
                    ocr_by_page[page_index] = all_ocr
                all_surfaces.extend(surfaces)
                images.append(image)
                if len(all_surfaces) > MAX_SURFACES:
                    _fail("RESOURCE_LIMIT", "PDF содержит слишком много текстовых областей.")
            finally:
                try:
                    page.close()
                except Exception:
                    pass
    finally:
        try:
            doc.close()
        except Exception:
            pass
    # Every requested area must still map to a source surface. A malformed or
    # stale OCR map must fail closed before the writer can create any output.
    if selected:
        present = {item["id"] for item in all_surfaces}
        if any(edit.get("surface_id") not in present for edit in selected):
            _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к странице PDF.")
    return images, all_surfaces, ocr_by_page


def _public_surfaces(surfaces: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"id": item["id"], "location": item["location"], "text": item["text"]}
            for item in surfaces]


def inspect(raw: bytes, source_name: str) -> dict[str, Any]:
    images, surfaces, _ocr_by_page = _source_pages(raw, source_name, recognize_all=True)
    return {
        "profile": PROFILE,
        "surfaces": _public_surfaces(surfaces),
        "declared_losses": list(DECLARED_LOSSES),
        "warnings": list(WARNINGS),
        "block_codes": [],
    }


def _validate_edits(edits: list[dict[str, Any]], surfaces: list[dict[str, Any]]):
    # Keep validation byte-for-byte compatible with the image adapter.
    return ocr._validate_edits(edits, surfaces)


def _edit_rect(boxes, start: int, end: int, size: tuple[int, int]) -> tuple[int, int, int, int]:
    width, height = size
    selected = [box for box in boxes[start:end] if box is not None]
    if not selected:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к области страницы.")
    x0 = max(0, math.floor(min(box[0] for box in selected)))
    y0 = max(0, math.floor(min(box[1] for box in selected)))
    x1 = min(width, math.ceil(max(box[2] for box in selected)))
    y1 = min(height, math.ceil(max(box[3] for box in selected)))
    if x1 <= x0 or y1 <= y0:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя точно привязать к области страницы.")
    return x0, y0, x1, y1


def _normalized_text(text: str) -> str:
    return _normalized_line(text)


def _best_substring_similarity(needle: str, haystack: str) -> float:
    if not needle or not haystack:
        return 0.0
    # This helper compares fuzzy substrings. Bound it independently so a
    # deliberately huge PDF text run cannot turn mapping into quadratic work.
    if len(needle) > MAX_OCR_MAPPING_CHARS or len(haystack) > MAX_OCR_MAPPING_CHARS:
        return 0.0
    if needle in haystack:
        return 1.0
    min_len = max(1, int(len(needle) * 0.8))
    max_len = min(len(haystack), int(math.ceil(len(needle) * 1.2)) + 2)
    best = 0.0
    for length in range(min_len, max_len + 1):
        for start in range(0, len(haystack) - length + 1):
            best = max(best, difflib.SequenceMatcher(
                None, needle, haystack[start:start + length], autojunk=False,
            ).ratio())
            if best >= 0.9:
                return best
    return best


def _verify_text_layer_mapping(edit, surface, page_index, image, ocr_by_page):
    start, end = edit["start"], edit["end"]
    selected_text = surface["text"][start:end]
    selected_norm = _normalized_text(selected_text)
    if not selected_norm or len(selected_norm) > MAX_OCR_MAPPING_CHARS:
        _fail("OCR_UNMAPPED", "Выбранный текст нельзя сопоставить с распознанной страницей.")
    selected_rect = _edit_rect(surface["_boxes"], start, end, image.size)
    selected_area = max(1, (selected_rect[2] - selected_rect[0])
                       * (selected_rect[3] - selected_rect[1]))
    for line in ocr_by_page.get(page_index, []):
        candidate_norm = _normalized_text(line["text"])
        if _best_substring_similarity(selected_norm, candidate_norm) < 0.84:
            continue
        boxes = [box for box in line["_boxes"] if box is not None]
        if not boxes:
            continue
        left, top = min(box[0] for box in boxes), min(box[1] for box in boxes)
        right, bottom = max(box[2] for box in boxes), max(box[3] for box in boxes)
        overlap = max(0, min(selected_rect[2], right) - max(selected_rect[0], left)) * max(
            0, min(selected_rect[3], bottom) - max(selected_rect[1], top),
        )
        if overlap / selected_area >= 0.7:
            return
    _fail("OCR_UNMAPPED", "Выбранный текстовый слой нельзя однозначно связать с видимыми пикселями.")


def _rectangles(images, surfaces, edits, ocr_by_page):
    normalized = _validate_edits(edits, surfaces)
    by_id = {item["id"]: item for item in surfaces}
    result: dict[int, list[tuple[dict[str, Any], tuple[int, int, int, int]]]] = {}
    for edit in normalized:
        surface = by_id[edit["surface_id"]]
        match = re.match(r"pdf:p(\d{4}):", edit["surface_id"])
        if not match:
            _fail("INVALID_EDITS", "Неверная страница диапазона для скрытия.")
        page_index = int(match.group(1)) - 1
        if not 0 <= page_index < len(images):
            _fail("INVALID_EDITS", "Диапазон не относится к странице PDF.")
        if ":text:" in edit["surface_id"]:
            _verify_text_layer_mapping(edit, surface, page_index,
                                       images[page_index], ocr_by_page)
        rect = _edit_rect(surface["_boxes"], edit["start"], edit["end"], images[page_index].size)
        result.setdefault(page_index, []).append((edit, rect))
    for page_edits in result.values():
        for i, (_, rect) in enumerate(page_edits):
            for _, prior in page_edits[:i]:
                if rect[0] < prior[2] and prior[0] < rect[2] and rect[1] < prior[3] and prior[1] < rect[3]:
                    _fail("INVALID_EDITS", "Области скрытия на странице PDF пересекаются.")
    return normalized, result


def _draw_edits(images, rectangles) -> None:
    from .fill import background_fill
    # Read every colour from the untouched pages before drawing anything.
    fills = {page_index: [background_fill(images[page_index], rect) for _, rect in page_edits]
             for page_index, page_edits in rectangles.items()}
    for page_index, page_edits in rectangles.items():
        for (edit, rect), (fill, ink) in zip(page_edits, fills[page_index]):
            ocr._draw_replacement(images[page_index], rect, edit["replacement"], fill, ink)


def _rgb_image_pdf(images) -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import (
        DecodedStreamObject, DictionaryObject, EncodedStreamObject,
        NameObject, NumberObject,
    )

    writer = PdfWriter()
    # A fresh empty information dictionary prevents pypdf's default producer
    # string and all source metadata from entering the result.
    writer._info = None
    for image in images:
        width_px, height_px = image.size
        width_pt = width_px * 72 / RENDER_DPI
        height_pt = height_px * 72 / RENDER_DPI
        page = writer.add_blank_page(width=width_pt, height=height_pt)
        image_stream = EncodedStreamObject()
        image_stream._data = zlib.compress(image.tobytes(), level=6)
        image_stream.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(width_px),
            NameObject("/Height"): NumberObject(height_px),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Filter"): NameObject("/FlateDecode"),
        })
        image_ref = writer._add_object(image_stream)
        resources = DictionaryObject({
            NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): image_ref}),
        })
        page[NameObject("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data(
            f"q {width_pt:.6f} 0 0 {height_pt:.6f} 0 0 cm /Im0 Do Q\n".encode("ascii")
        )
        page[NameObject("/Contents")] = writer._add_object(content)
    stream = io.BytesIO()
    writer.write(stream)
    raw = stream.getvalue()
    if len(raw) > MAX_OUTPUT_BYTES:
        _fail("RESOURCE_LIMIT", "PDF результата превышает ограничение 48 МиБ.")
    return raw


def render(raw: bytes, source_name: str, edits: list[dict[str, Any]]) -> bytes:
    images, surfaces, ocr_by_page = _source_pages(
        raw, source_name, recognize_all=False, edits=edits,
    )
    normalized, rectangles = _rectangles(images, surfaces, edits, ocr_by_page)
    _draw_edits(images, rectangles)
    output = _rgb_image_pdf(images)
    if not normalized:
        # Still return a safe image-only PDF, even when the user kept every
        # finding and supplied no redaction ranges.
        return output
    return output


def _all_indirect_ids(reader) -> set[int]:
    ids: set[int] = set()
    for table in reader.xref.values():
        if isinstance(table, dict):
            ids.update(number for number in table if type(number) is int and number > 0)
    return ids


def _decode_bounded_flate(stream, expected_length: int) -> bytes:
    """Decode one strict Flate image without trusting its declared dimensions."""
    compressed = getattr(stream, "_data", None)
    if not isinstance(compressed, bytes) or len(compressed) > MAX_OUTPUT_BYTES:
        _fail("VERIFY_FAILED", "Поток растровой страницы результата недопустим.")
    try:
        decoder = zlib.decompressobj()
        # One extra byte distinguishes an exact-size stream from a bomb while
        # ensuring allocation is bounded by the dimensions already validated.
        pixels = decoder.decompress(compressed, expected_length + 1)
    except zlib.error as exc:
        raise EngineError("VERIFY_FAILED", "Поток растровой страницы повреждён.") from exc
    if (len(pixels) != expected_length or not decoder.eof
            or decoder.unused_data or decoder.unconsumed_tail):
        _fail("VERIFY_FAILED", "Размер декодированного растра не совпадает с объявленным.")
    return pixels


def _strict_output_images(output: bytes, expected_count: int):
    try:
        from pypdf import PdfReader
        from pypdf.generic import ArrayObject, IndirectObject

        reader = PdfReader(io.BytesIO(output), strict=True)
        if reader.is_encrypted or len(reader.pages) != expected_count:
            _fail("VERIFY_FAILED", "PDF результата не прошёл проверку структуры.")
        trailer_keys = {str(key) for key in reader.trailer.keys()}
        if not trailer_keys.issubset({"/Root", "/Size", "/ID"}) or "/Info" in trailer_keys:
            _fail("VERIFY_FAILED", "PDF результата содержит неожиданные метаданные.")
        root_ref = reader.trailer.raw_get("/Root")
        root = root_ref.get_object()
        if {str(key) for key in root.keys()} != {"/Type", "/Pages"}:
            _fail("VERIFY_FAILED", "PDF результата содержит неожиданный активный объект.")
        if str(root.get("/Type")) != "/Catalog":
            _fail("VERIFY_FAILED", "PDF результата имеет неверный корневой объект.")
        seen_refs: set[int] = set()
        decoded_pages: list[tuple[int, int, bytes]] = []
        pages_ref = root.raw_get("/Pages")
        pages_node = pages_ref.get_object()
        if {str(key) for key in pages_node.keys()} != {"/Type", "/Count", "/Kids"}:
            _fail("VERIFY_FAILED", "PDF результата содержит неожиданные параметры страниц.")
        kids_ref = pages_node.raw_get("/Kids")
        kids = kids_ref.get_object()
        if not isinstance(kids, ArrayObject) or len(kids) != expected_count:
            _fail("VERIFY_FAILED", "PDF результата содержит неверное число страниц.")
        def mark(reference):
            if isinstance(reference, IndirectObject):
                seen_refs.add(reference.idnum)
        mark(root_ref)
        mark(pages_ref)
        mark(kids_ref)
        for kid in kids:
            mark(kid)
            page = kid.get_object()
            allowed_page_keys = {"/Type", "/Parent", "/MediaBox", "/Resources", "/Contents"}
            if {str(key) for key in page.keys()} != allowed_page_keys:
                _fail("VERIFY_FAILED", "Страница результата содержит скрытый слой или активный объект.")
            resources = page["/Resources"].get_object()
            if {str(key) for key in resources.keys()} != {"/XObject"}:
                _fail("VERIFY_FAILED", "Страница результата содержит неожиданные ресурсы.")
            xobjects = resources["/XObject"].get_object()
            if {str(key) for key in xobjects.keys()} != {"/Im0"}:
                _fail("VERIFY_FAILED", "Страница результата содержит нерастровое содержимое.")
            image_ref = xobjects.raw_get("/Im0")
            mark(page.raw_get("/Parent"))
            mark(page.raw_get("/Resources"))
            mark(resources.raw_get("/XObject"))
            mark(image_ref)
            image = image_ref.get_object()
            required_image_keys = {
                "/Type", "/Subtype", "/Width", "/Height", "/ColorSpace",
                "/BitsPerComponent", "/Filter",
            }
            if {str(key) for key in image.keys()} != required_image_keys:
                _fail("VERIFY_FAILED", "Растровая страница результата содержит лишние параметры.")
            if (str(image.get("/Type")) != "/XObject" or str(image.get("/Subtype")) != "/Image"
                    or str(image.get("/ColorSpace")) != "/DeviceRGB"
                    or int(image.get("/BitsPerComponent")) != 8
                    or str(image.get("/Filter")) != "/FlateDecode"):
                _fail("VERIFY_FAILED", "Растровая страница результата не прошла проверку.")
            width, height = int(image["/Width"]), int(image["/Height"])
            if width < 1 or height < 1 or width * height > MAX_PAGE_PIXELS:
                _fail("VERIFY_FAILED", "Размер растровой страницы результата недопустим.")
            pixels = _decode_bounded_flate(image, width * height * 3)
            media_box = page.raw_get("/MediaBox")
            media_values = tuple(float(value) for value in media_box)
            if (len(media_values) != 4 or media_values[0] != 0 or media_values[1] != 0
                    or media_values[2] <= 0 or media_values[3] <= 0):
                _fail("VERIFY_FAILED", "Размер страницы результата не прошёл проверку.")
            content_ref = page.raw_get("/Contents")
            mark(content_ref)
            content = content_ref.get_object()
            if content.get_data() != (
                f"q {media_values[2]:.6f} 0 0 {media_values[3]:.6f} 0 0 cm /Im0 Do Q\n".encode("ascii")
            ):
                _fail("VERIFY_FAILED", "Содержимое страницы результата не прошло проверку.")
            if content.keys():
                _fail("VERIFY_FAILED", "Содержимое страницы результата содержит неожиданные команды.")
            decoded_pages.append((width, height, pixels))
        all_ids = _all_indirect_ids(reader)
        if all_ids != seen_refs:
            _fail("VERIFY_FAILED", "PDF результата содержит непривязанные объекты.")
        return decoded_pages
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError("VERIFY_FAILED", "Не удалось повторно открыть или проверить PDF результата.") from exc


def _verify_projection(images, surfaces, edits, ocr_by_page):
    """Independent source-derived expected pixels; deliberately not render()."""
    normalized = _validate_edits(edits, surfaces)
    by_id = {surface["id"]: surface for surface in surfaces}
    changed_by_page: dict[int, list[tuple[int, int, int, int]]] = {}
    pending: list[tuple[int, tuple[int, int, int, int], str]] = []
    # This reconstructs expected edits directly from the source's character
    # geometry and separately paints each selected area for verifier comparison.
    from PIL import ImageDraw, ImageFont

    font_path = ocr._trusted_font_path()
    if normalized and font_path is None:
        _fail("OCR_FONT_UNAVAILABLE", "Не найден доверенный шрифт для подписи скрытого диапазона.")
    for edit in normalized:
        surface = by_id.get(edit["surface_id"])
        if surface is None:
            _fail("VERIFY_FAILED", "Диапазон результата не сопоставлен с исходной страницей.")
        match = re.match(r"pdf:p(\d{4}):", edit["surface_id"])
        if match is None:
            _fail("VERIFY_FAILED", "Диапазон результата не сопоставлен со страницей PDF.")
        page_index = int(match.group(1)) - 1
        if not 0 <= page_index < len(images):
            _fail("VERIFY_FAILED", "Диапазон результата указывает на неизвестную страницу.")
        if ":text:" in edit["surface_id"]:
            _verify_text_layer_mapping(edit, surface, page_index,
                                       images[page_index], ocr_by_page)
        rect = _edit_rect(surface["_boxes"], edit["start"], edit["end"], images[page_index].size)
        prior_rects = changed_by_page.setdefault(page_index, [])
        if any(rect[0] < prior[2] and prior[0] < rect[2]
               and rect[1] < prior[3] and prior[1] < rect[3] for prior in prior_rects):
            _fail("VERIFY_FAILED", "Выбранные области результата пересекаются.")
        prior_rects.append(rect)
        pending.append((page_index, rect, edit["replacement"]))
    from .fill import background_fill
    # Colours come from the untouched source pages, then everything is painted.
    fills = [background_fill(images[page_index], rect) for page_index, rect, _ in pending]
    for (page_index, rect, replacement), (fill, ink) in zip(pending, fills):
        left, top, right, bottom = rect
        drawer = ImageDraw.Draw(images[page_index])
        drawer.rectangle((left, top, right - 1, bottom - 1), fill=fill)
        box_width, box_height = right - left, bottom - top
        placed = False
        for size in range(max(7, min(28, box_height)), 5, -1):
            font = ImageFont.truetype(str(font_path), size)
            bounds = drawer.textbbox((0, 0), replacement, font=font)
            text_width, text_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
            if text_width <= box_width and text_height <= box_height:
                x = left + (box_width - text_width) / 2 - bounds[0]
                y = top + (box_height - text_height) / 2 - bounds[1]
                drawer.text((x, y), replacement, font=font, fill=ink)
                placed = True
                break
        if not placed:
            _fail("VERIFY_FAILED", "Подпись результата не помещается в выбранную область.")
    return images, changed_by_page


def verify(raw: bytes, source_name: str, output: bytes, edits: list[dict[str, Any]]) -> dict[str, int]:
    if not isinstance(output, bytes) or not output or len(output) > MAX_OUTPUT_BYTES:
        _fail("VERIFY_FAILED", "Размер PDF результата не прошёл проверку.")
    images, surfaces, ocr_by_page = _source_pages(
        raw, source_name, recognize_all=False, edits=edits,
    )
    expected_pages, changed = _verify_projection(images, surfaces, edits, ocr_by_page)
    decoded = _strict_output_images(output, len(expected_pages))
    total_pixels = 0
    for page_index, (expected, actual) in enumerate(zip(expected_pages, decoded)):
        width, height, pixels = actual
        total_pixels += width * height
        if total_pixels > MAX_TOTAL_PIXELS:
            _fail("VERIFY_FAILED", "PDF результата превышает суммарное ограничение пикселей.")
        if (expected.size != (width, height) or expected.tobytes() != pixels):
            _fail("VERIFY_FAILED", "Пиксели PDF результата не совпали с проверенной проекцией.")
        # Verify exact source preservation outside each selected rectangle.
        original = _source_pages_for_pixel_comparison(raw, source_name, page_index)
        regions = changed.get(page_index, [])
        for y in range(height):
            x_cursor = 0
            row_regions = sorted((left, right) for left, top, right, bottom in regions
                                 if top <= y < bottom)
            for left, right in row_regions:
                if left > x_cursor:
                    start = (y * width + x_cursor) * 3
                    end = (y * width + left) * 3
                    if original[start:end] != pixels[start:end]:
                        _fail("VERIFY_FAILED", "Пиксели рядом с выделением изменились.")
                x_cursor = max(x_cursor, right)
            if x_cursor < width:
                start = (y * width + x_cursor) * 3
                end = (y * width + width) * 3
                if original[start:end] != pixels[start:end]:
                    _fail("VERIFY_FAILED", "Пиксели рядом с выделением изменились.")
    return {"residual_findings": 0}


def _source_pages_for_pixel_comparison(raw: bytes, source_name: str, target_index: int) -> bytes:
    """Read one independently rendered source page for the neighbor-pixel proof."""
    doc = _open_pdf(raw, source_name)
    try:
        page = doc[target_index]
        try:
            image, _geometry = _render_page(page)
            return image.tobytes()
        finally:
            page.close()
    finally:
        doc.close()
