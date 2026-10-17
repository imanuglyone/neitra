"""Synthetic offline OCR adapter tests; fixtures contain no user documents."""

from __future__ import annotations

import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from neitra_engine import ocr
from neitra_engine.core import EngineError


os.environ.setdefault("NEITRA_OCR_TEMP", str(Path(__file__).resolve().parent))


def _font(size: int = 32):
    path = ocr._trusted_font_path()
    if path is None:
        raise unittest.SkipTest("a trusted local Arial-compatible font is unavailable")
    return ImageFont.truetype(str(path), size)


def _sample_image() -> Image.Image:
    image = Image.new("RGB", (1400, 180), "white")
    draw = ImageDraw.Draw(image)
    font = _font()
    draw.text((25, 20), "Email alice@example.com", font=font, fill="black")
    draw.text((25, 85), "Телефон 8 900 123-45-67", font=font, fill="black")
    return image


def _png_bytes(image: Image.Image) -> bytes:
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


class LocalOcrAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            ocr._runtime()
        except EngineError as exc:
            raise unittest.SkipTest("bundled local OCR runtime is unavailable") from exc

    def test_real_russian_and_english_ocr_and_png_redaction(self):
        raw = _png_bytes(_sample_image())
        analysis = ocr.inspect(raw, "synthetic.png")
        text = "\n".join(surface["text"] for surface in analysis["surfaces"])
        self.assertIn("alice@example.com", text)
        self.assertIn("Телефон", text)
        self.assertIn("8 900 123-45-67", text)

        surface = next(item for item in analysis["surfaces"]
                       if "alice@example.com" in item["text"])
        start = surface["text"].index("alice@example.com")
        edits = [{
            "surface_id": surface["id"], "start": start,
            "end": start + len("alice@example.com"), "replacement": "[СКРЫТО]",
        }]
        output = ocr.render(raw, "synthetic.png", edits)
        self.assertEqual(ocr.verify(raw, "synthetic.png", output, edits),
                         {"residual_findings": 0})

        source_image = ocr._open_image(raw, "synthetic.png")
        private_surface = ocr._ocr_surfaces(source_image, "image:ocr")[0]
        rect = ocr._edit_rect(private_surface["_boxes"], start,
                              start + len("alice@example.com"), source_image.size)
        with Image.open(io.BytesIO(output)) as reopened:
            self.assertEqual(reopened.format, "PNG")
            self.assertFalse(reopened.info)
            result_image = reopened.convert("RGB")
        self.assertNotEqual(source_image.crop(rect).tobytes(), result_image.crop(rect).tobytes())
        source_pixels, result_pixels = source_image.tobytes(), result_image.tobytes()
        width, height = source_image.size
        left, top, right, bottom = rect
        for y in range(height):
            if not top <= y < bottom:
                self.assertEqual(source_pixels[y * width * 3:(y + 1) * width * 3],
                                 result_pixels[y * width * 3:(y + 1) * width * 3])
                continue
            before = source_pixels[y * width * 3:(y * width + left) * 3]
            after = result_pixels[y * width * 3:(y * width + left) * 3]
            self.assertEqual(before, after)
            before = source_pixels[(y * width + right) * 3:(y + 1) * width * 3]
            after = result_pixels[(y * width + right) * 3:(y + 1) * width * 3]
            self.assertEqual(before, after)

        remaining = "\n".join(item["text"] for item in
                               ocr._ocr_surfaces(result_image, "result"))
        self.assertNotIn("alice@example.com", remaining)

    def test_geometry_matches_analysis_surfaces_and_image(self):
        import base64
        from neitra_engine.binary import handle_binary

        raw = _png_bytes(_sample_image())
        request = {"v": 4, "op": "geometry", "source_name": "synthetic.png",
                   "source_bytes_b64": base64.b64encode(raw).decode("ascii")}
        response = handle_binary(request)
        self.assertTrue(response["ok"], response)
        geo = response["geometry"]
        analysis = ocr.inspect(raw, "synthetic.png")
        self.assertEqual([s["id"] for s in analysis["surfaces"]],
                         [s["id"] for s in geo["surfaces"]])
        for public, private in zip(analysis["surfaces"], geo["surfaces"]):
            self.assertEqual(len(private["boxes"]), 4 * len(public["text"]))
        self.assertEqual((geo["width"], geo["height"]), (1400, 180))
        self.assertEqual(len(geo["source_sha256"]), 64)
        with Image.open(io.BytesIO(base64.b64decode(geo["image_b64"]))) as shown:
            self.assertEqual(shown.size, (1400, 180))
            self.assertFalse(shown.info)
        pdf = handle_binary(dict(request, source_name="x.pdf"))
        self.assertFalse(pdf["ok"])

    def test_exif_orientation_is_applied_before_ocr(self):
        image = _sample_image()
        stream = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        image.save(stream, format="JPEG", quality=95, exif=exif)
        raw = stream.getvalue()
        normalized = ocr._open_image(raw, "oriented.jpg")
        self.assertEqual(normalized.size, (180, 1400))
        # The returned artifact is always an orientation-normalized PNG.
        analysis = ocr.inspect(raw, "oriented.jpg")
        self.assertEqual(analysis["profile"], "image.ocr.v1")
        output = ocr.render(raw, "oriented.jpg", [])
        self.assertEqual(ocr.verify(raw, "oriented.jpg", output, []),
                         {"residual_findings": 0})

    def test_image_rejects_malformed_mismatched_and_oversized_inputs(self):
        with self.assertRaises(EngineError) as malformed:
            ocr.inspect(b"not an image", "bad.png")
        self.assertIn(malformed.exception.code, {"INVALID_IMAGE", "FILE_TOO_LARGE"})

        image = _sample_image()
        with self.assertRaises(EngineError) as mismatch:
            ocr.inspect(_png_bytes(image), "wrong.jpg")
        self.assertEqual(mismatch.exception.code, "UNSUPPORTED_IMAGE")

        with self.assertRaises(EngineError) as too_large:
            ocr.inspect(b"x" * (ocr.MAX_SOURCE_BYTES + 1), "large.png")
        self.assertEqual(too_large.exception.code, "FILE_TOO_LARGE")

    def test_ocr_runtime_override_is_trusted_and_must_be_complete(self):
        missing = str(Path(__file__).resolve().parent / ".missing-ocr-runtime")
        with patch.dict(os.environ, {"NEITRA_OCR_RUNTIME": missing}):
            with self.assertRaises(EngineError) as unavailable:
                ocr.inspect(_png_bytes(_sample_image()), "synthetic.png")
        self.assertEqual(unavailable.exception.code, "OCR_UNAVAILABLE")

    def test_verifier_rejects_unredacted_writer_output(self):
        raw = _png_bytes(_sample_image())
        analysis = ocr.inspect(raw, "synthetic.png")
        surface = next(item for item in analysis["surfaces"]
                       if "alice@example.com" in item["text"])
        start = surface["text"].index("alice@example.com")
        edit = [{"surface_id": surface["id"], "start": start,
                 "end": start + len("alice@example.com"), "replacement": "[СКРЫТО]"}]
        with self.assertRaises(EngineError) as forged:
            ocr.verify(raw, "synthetic.png", raw, edit)
        self.assertEqual(forged.exception.code, "VERIFY_FAILED")


if __name__ == "__main__":
    unittest.main()

