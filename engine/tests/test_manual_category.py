from __future__ import annotations

import json
from pathlib import Path
import unittest

from neitra_engine.manual import infer_category, manual_findings

VECTORS = json.loads((Path(__file__).with_name("manual_category_vectors.json")).read_text(encoding="utf-8"))


class ManualCategoryTest(unittest.TestCase):
    def test_shared_vectors(self):
        for item in VECTORS:
            with self.subTest(text=item["text"], start=item["start"]):
                self.assertEqual(infer_category(item["text"], item["start"], item["end"]), item["category"])

    def test_manual_finding_carries_the_inferred_category(self):
        surfaces = [{"id": "s", "location": "x", "text": "Паспорт серия 2523 №"}]
        found = manual_findings([{"surface_id": "s", "start": 14, "end": 18}], surfaces, [])
        self.assertEqual(found[0]["category"], "passport")


if __name__ == "__main__":
    unittest.main()
