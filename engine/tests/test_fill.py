from __future__ import annotations

import unittest

from PIL import Image, ImageDraw

from neitra_engine.fill import background_fill
from neitra_engine.ocr import _apply_image_edits, _draw_replacement


class BackgroundFillTest(unittest.TestCase):
    def test_fill_matches_a_coloured_row_and_ignores_the_text_inside(self):
        image = Image.new("RGB", (200, 60), (255, 243, 205))
        ImageDraw.Draw(image).rectangle((60, 20, 120, 40), fill=(20, 20, 20))
        fill, ink = background_fill(image, (60, 20, 121, 41))
        self.assertEqual(fill, (255, 243, 205))
        self.assertEqual(ink, (0, 0, 0))

    def test_dark_background_gets_light_text(self):
        image = Image.new("RGB", (120, 40), (24, 22, 30))
        fill, ink = background_fill(image, (30, 10, 90, 30))
        self.assertEqual(fill, (24, 22, 30))
        self.assertEqual(ink, (255, 255, 255))

    def test_rectangle_touching_the_image_edge_still_samples_what_is_left(self):
        image = Image.new("RGB", (100, 40), (200, 220, 240))
        fill, _ink = background_fill(image, (0, 0, 100, 20))
        self.assertEqual(fill, (200, 220, 240))

    def test_whole_image_rectangle_falls_back_to_white(self):
        image = Image.new("RGB", (30, 20), (10, 10, 10))
        self.assertEqual(background_fill(image, (0, 0, 30, 20)), ((255, 255, 255), (0, 0, 0)))

    def test_drawing_uses_the_given_colours(self):
        image = Image.new("RGB", (160, 50), (230, 240, 255))
        _draw_replacement(image, (20, 10, 140, 40), "[ФИО 1]", (230, 240, 255), (0, 0, 0))
        self.assertEqual(image.getpixel((21, 11)), (230, 240, 255))

    def test_result_does_not_depend_on_edit_order(self):
        surfaces = [
            {"id": "a", "text": "abc", "_boxes": [(20, 10, 40, 30)] * 3},
            {"id": "b", "text": "abc", "_boxes": [(44, 10, 64, 30)] * 3},
        ]
        edits = [
            {"surface_id": "a", "start": 0, "end": 3, "replacement": "X"},
            {"surface_id": "b", "start": 0, "end": 3, "replacement": "Y"},
        ]
        results = []
        for ordered in (edits, list(reversed(edits))):
            image = Image.new("RGB", (100, 40), (250, 230, 230))
            _apply_image_edits(image, surfaces, ordered)
            results.append(image.tobytes())
        self.assertEqual(results[0], results[1])


if __name__ == "__main__":
    unittest.main()
