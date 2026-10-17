from __future__ import annotations

import io
import unittest

from PIL import Image, ImageDraw

from neitra_engine import ocr
from neitra_engine.core import EngineError
from neitra_engine.manual import export_fields, validate_areas


def scribbled_png() -> bytes:
    """A pale page with a hand-written-looking scribble OCR cannot read."""
    image = Image.new("RGB", (400, 200), (250, 240, 200))
    draw = ImageDraw.Draw(image)
    for i in range(8):
        draw.line((60 + i * 20, 60, 90 + i * 20, 120 - (i % 3) * 15), fill=(30, 30, 120), width=3)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


class PixelAreaTest(unittest.TestCase):
    def test_area_is_filled_with_the_page_colour_and_verifies(self):
        raw = scribbled_png()
        area = (50, 50, 240, 130)
        output = ocr.render(raw, "page.png", [], [area])
        self.assertEqual(ocr.verify(raw, "page.png", output, [], [area]), {"residual_findings": 0})
        result = Image.open(io.BytesIO(output)).convert("RGB")
        self.assertEqual(result.getpixel((100, 90)), (250, 240, 200))
        self.assertEqual(result.getpixel((10, 10)), (250, 240, 200))

    def test_verifier_rejects_a_result_that_did_not_hide_the_area(self):
        raw = scribbled_png()
        area = (50, 50, 240, 130)
        untouched = ocr.render(raw, "page.png", [], [])
        with self.assertRaises(EngineError) as raised:
            ocr.verify(raw, "page.png", untouched, [], [area])
        self.assertEqual(raised.exception.code, "VERIFY_FAILED")

    def test_verifier_rejects_extra_changes_outside_the_area(self):
        raw = scribbled_png()
        area = (50, 50, 240, 130)
        image = Image.open(io.BytesIO(ocr.render(raw, "page.png", [], [area]))).convert("RGB")
        image.putpixel((5, 5), (0, 0, 0))
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        with self.assertRaises(EngineError):
            ocr.verify(raw, "page.png", buffer.getvalue(), [], [area])

    def test_area_outside_the_image_is_refused(self):
        with self.assertRaises(EngineError) as raised:
            ocr.render(scribbled_png(), "page.png", [], [(10, 10, 500, 100)])
        self.assertEqual(raised.exception.code, "INVALID_EDITS")

    def test_area_schema_is_strict(self):
        good = {"x0": 1, "y0": 2, "x1": 50, "y1": 40}
        self.assertEqual(validate_areas([good]), [(1, 2, 50, 40)])
        for bad in (
            "x", [{"x0": 1, "y0": 2, "x1": 3, "y1": 40}], [{"x0": 1.5, "y0": 2, "x1": 50, "y1": 40}],
            [{"x0": True, "y0": 2, "x1": 50, "y1": 40}], [{"x0": -1, "y0": 2, "x1": 50, "y1": 40}],
            [dict(good, z=1)], [good] * 201, [{"x0": 1, "y0": 2, "x1": 20000, "y1": 40}],
        ):
            with self.subTest(bad=bad), self.assertRaises(EngineError):
                validate_areas(bad)

    def test_full_export_through_the_coordinator_hides_the_area(self):
        import base64
        import hashlib
        import tempfile
        from pathlib import Path
        from neitra_engine.binary import handle_binary

        raw = scribbled_png()
        encoded = base64.b64encode(raw).decode()
        analysis = handle_binary({"v": 4, "op": "analyze", "source_name": "page.png", "source_bytes_b64": encoded})
        self.assertTrue(analysis["ok"], analysis)
        with tempfile.TemporaryDirectory() as folder:
            request = {
                "v": 4, "op": "export", "source_name": "page.png", "source_bytes_b64": encoded,
                "source_sha256": hashlib.sha256(raw).hexdigest(), "profile": analysis["document"]["profile"],
                "manifest_digest": analysis["manifest_digest"], "output_dir": folder, "decisions": [],
                "manual_areas": [{"x0": 50, "y0": 50, "x1": 240, "y1": 130}],
            }
            response = handle_binary(request)
            self.assertTrue(response["ok"], response)
            written = Path(response["output"]["path"])
            self.assertEqual(Image.open(written).convert("RGB").getpixel((100, 90)), (250, 240, 200))
            # The same request without areas still works, and non-screenshots refuse areas.
            request.pop("manual_areas")
            self.assertTrue(handle_binary(request)["ok"])

    def test_only_the_screenshot_export_accepts_areas(self):
        request = {"v": 4, "op": "export", "manual_areas": []}
        self.assertFalse(export_fields(request, {"v", "op"}))
        self.assertTrue(export_fields(request, {"v", "op"}, areas=True))


if __name__ == "__main__":
    unittest.main()
