"""Synthetic PDF/OCR tests; all page content is generated in memory."""

from __future__ import annotations

import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import zlib

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from neitra_engine import ocr, paged
from neitra_engine.core import EngineError


os.environ.setdefault("NEITRA_OCR_TEMP", str(Path(__file__).resolve().parent))


def _font(size: int = 32):
    path = ocr._trusted_font_path()
    if path is None:
        raise unittest.SkipTest("a trusted local Arial-compatible font is unavailable")
    return ImageFont.truetype(str(path), size)


def _scan_png() -> bytes:
    image = Image.new("RGB", (1400, 180), "white")
    draw = ImageDraw.Draw(image)
    font = _font()
    draw.text((25, 20), "Email alice@example.com", font=font, fill="black")
    draw.text((25, 85), "Телефон 8 900 123-45-67", font=font, fill="black")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _scanned_pdf() -> bytes:
    png = _scan_png()
    stream = io.BytesIO()
    canvas = Canvas(stream, pagesize=(504, 64.8))
    canvas.drawImage(ImageReader(io.BytesIO(png)), 0, 0, width=504, height=64.8)
    canvas.save()
    return stream.getvalue()


def _vector_pdf() -> bytes:
    stream = io.BytesIO()
    canvas = Canvas(stream, pagesize=(612, 792))
    canvas.setTitle("Sensitive Source Document Title")
    canvas.drawString(72, 720, "Contact alice@example.com")
    canvas.save()
    return stream.getvalue()


def _edit(analysis, value: str = "alice@example.com"):
    surface = next(item for item in analysis["surfaces"] if value in item["text"])
    start = surface["text"].index(value)
    return [{"surface_id": surface["id"], "start": start,
             "end": start + len(value), "replacement": "[СКРЫТО]"}]


def _outside_rect_equal(source: bytes, output: bytes, width: int, height: int,
                        rect: tuple[int, int, int, int]) -> None:
    left, top, right, bottom = rect
    for y in range(height):
        row_start, row_end = y * width * 3, (y + 1) * width * 3
        if not top <= y < bottom:
            assert source[row_start:row_end] == output[row_start:row_end]
            continue
        assert source[row_start:(y * width + left) * 3] == output[row_start:(y * width + left) * 3]
        assert source[(y * width + right) * 3:row_end] == output[(y * width + right) * 3:row_end]


class PagedPdfAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            ocr._runtime()
        except EngineError as exc:
            raise unittest.SkipTest("bundled local OCR runtime is unavailable") from exc

    def test_pdf_text_layer_maps_to_pixels_and_output_has_only_fresh_images(self):
        raw = _vector_pdf()
        analysis = paged.inspect(raw, "synthetic.pdf")
        self.assertEqual(analysis["profile"], "pdf.raster-pages.v1")
        self.assertIn("alice@example.com", "\n".join(x["text"] for x in analysis["surfaces"]))
        edits = _edit(analysis)
        output = paged.render(raw, "synthetic.pdf", edits)
        self.assertEqual(paged.verify(raw, "synthetic.pdf", output, edits),
                         {"residual_findings": 0})
        self.assertNotIn(b"Sensitive Source Document Title", output)

        reader = PdfReader(io.BytesIO(output), strict=True)
        self.assertNotIn("/Info", reader.trailer)
        catalog = reader.trailer.raw_get("/Root").get_object()
        self.assertEqual({str(key) for key in catalog.keys()}, {"/Type", "/Pages"})
        page = reader.pages[0]
        resources = page["/Resources"]
        self.assertEqual({str(key) for key in resources.keys()}, {"/XObject"})
        self.assertEqual({str(key) for key in resources["/XObject"].keys()}, {"/Im0"})
        self.assertNotIn("/Annots", page)
        self.assertNotIn("/OpenAction", catalog)

        document = paged._open_pdf(raw, "synthetic.pdf")
        source_page = document[0]
        try:
            source_image, geometry = paged._render_page(source_page)
            private_surfaces = paged._text_surfaces(source_page, 0, source_image.size, geometry)
        finally:
            source_page.close()
            document.close()
        surface = next(item for item in private_surfaces
                       if item["id"] == edits[0]["surface_id"])
        rect = paged._edit_rect(surface["_boxes"], edits[0]["start"],
                                edits[0]["end"], source_image.size)
        decoded = paged._strict_output_images(output, 1)[0]
        self.assertEqual(source_image.size, decoded[:2])
        self.assertNotEqual(source_image.crop(rect).tobytes(),
                            Image.frombytes("RGB", decoded[:2], decoded[2]).crop(rect).tobytes())
        _outside_rect_equal(source_image.tobytes(), decoded[2],
                            source_image.width, source_image.height, rect)

        result_image = Image.frombytes("RGB", decoded[:2], decoded[2])
        recognized_output = "\n".join(item["text"] for item in
                                         ocr._ocr_surfaces(result_image, "output"))
        self.assertNotIn("alice@example.com", recognized_output)

    def test_pdfium_intrinsic_rotation_is_applied_once(self):
        reader = PdfReader(io.BytesIO(_vector_pdf()), strict=True)
        reader.pages[0].rotate(90)
        writer = PdfWriter()
        writer.add_page(reader.pages[0])
        rotated_stream = io.BytesIO()
        writer.write(rotated_stream)

        document = paged._open_pdf(rotated_stream.getvalue(), "rotated.pdf")
        page = document[0]
        try:
            width_pt, height_pt = page.get_size()
            self.assertEqual(page.get_rotation(), 90)
            rendered, geometry = paged._render_page(page)
            expected_size = (round(width_pt * paged.RENDER_DPI / 72),
                             round(height_pt * paged.RENDER_DPI / 72))
            self.assertEqual(rendered.size, expected_size)
            self.assertEqual(geometry[2], 90)
        finally:
            page.close()
            document.close()

    def test_scanned_pdf_runs_russian_and_english_ocr_and_redacts(self):
        raw = _scanned_pdf()
        analysis = paged.inspect(raw, "scan.pdf")
        text = "\n".join(item["text"] for item in analysis["surfaces"])
        self.assertIn("alice@example.com", text)
        self.assertIn("Телефон", text)
        self.assertIn("8 900 123-45-67", text)
        edits = _edit(analysis)
        output = paged.render(raw, "scan.pdf", edits)
        self.assertEqual(paged.verify(raw, "scan.pdf", output, edits),
                         {"residual_findings": 0})
        decoded = paged._strict_output_images(output, 1)[0]
        recognized_output = "\n".join(item["text"] for item in
                                         ocr._ocr_surfaces(Image.frombytes("RGB", decoded[:2], decoded[2]),
                                                           "output"))
        self.assertNotIn("alice@example.com", recognized_output)

    def test_verifier_rejects_forged_writer_that_keeps_original_pixels(self):
        raw = _scanned_pdf()
        analysis = paged.inspect(raw, "scan.pdf")
        edits = _edit(analysis)
        # Simulate a compromised writer that skips its redaction pass but still
        # emits a structurally valid image-only PDF.
        with patch.object(paged, "_draw_edits", lambda _images, _rectangles: None):
            forged = paged.render(raw, "scan.pdf", edits)
        with self.assertRaises(EngineError) as rejected:
            paged.verify(raw, "scan.pdf", forged, edits)
        self.assertEqual(rejected.exception.code, "VERIFY_FAILED")

    def test_verifier_bounds_forged_flate_image_expansion(self):
        # This tiny compressed payload expands to 32 MiB, despite the image
        # dictionary declaring only one RGB pixel. The verifier must stop at
        # the declared byte count plus one, rather than materializing the bomb.
        compressor = zlib.compressobj()
        block = b"x" * (64 * 1024)
        compressed_parts = [compressor.compress(block) for _ in range(512)]
        compressed_parts.append(compressor.flush())
        bomb = b"".join(compressed_parts)
        self.assertLess(len(bomb), 64 * 1024)

        with patch.object(paged.zlib, "compress", return_value=bomb):
            forged = paged._rgb_image_pdf([Image.new("RGB", (1, 1), "white")])
        with self.assertRaises(EngineError) as rejected:
            paged.verify(_vector_pdf(), "synthetic.pdf", forged, [])
        self.assertEqual(rejected.exception.code, "VERIFY_FAILED")

    def test_malformed_encrypted_oversized_and_many_page_pdfs_fail_closed(self):
        with self.assertRaises(EngineError) as malformed:
            paged.inspect(b"not a pdf", "bad.pdf")
        self.assertEqual(malformed.exception.code, "INVALID_PDF")

        encrypted_writer = PdfWriter()
        encrypted_writer.add_blank_page(width=612, height=792)
        encrypted_writer.encrypt("secret")
        encrypted_stream = io.BytesIO()
        encrypted_writer.write(encrypted_stream)
        with self.assertRaises(EngineError) as encrypted:
            paged.inspect(encrypted_stream.getvalue(), "locked.pdf")
        self.assertEqual(encrypted.exception.code, "PDF_ENCRYPTED")

        with self.assertRaises(EngineError) as too_large:
            paged.inspect(b"%PDF-1.7\n" + b"x" * paged.MAX_SOURCE_BYTES,
                          "oversized.pdf")
        self.assertEqual(too_large.exception.code, "FILE_TOO_LARGE")

        many_stream = io.BytesIO()
        many = Canvas(many_stream, pagesize=(100, 100))
        for _ in range(paged.MAX_PAGES + 1):
            many.drawString(5, 50, "Page")
            many.showPage()
        many.save()
        with self.assertRaises(EngineError) as many_pages:
            paged.inspect(many_stream.getvalue(), "many.pdf")
        self.assertEqual(many_pages.exception.code, "RESOURCE_LIMIT")

        large_stream = io.BytesIO()
        large = Canvas(large_stream, pagesize=(3000, 3000))
        large.drawString(10, 10, "Large")
        large.save()
        with self.assertRaises(EngineError) as pixels:
            paged.inspect(large_stream.getvalue(), "large-page.pdf")
        self.assertEqual(pixels.exception.code, "RESOURCE_LIMIT")


if __name__ == "__main__":
    unittest.main()
