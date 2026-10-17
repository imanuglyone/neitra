from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import unittest

from quality.evaluate import (
    FixtureError, METRIC_NA, _metrics, evaluate, load_fixture,
    score_document, validate_fixture,
)

FIXTURES = Path(__file__).resolve().parents[1] / "quality" / "fixtures"


class QualityTests(unittest.TestCase):
    def test_all_synthetic_fixtures_have_valid_codepoint_positions(self) -> None:
        for path in sorted(FIXTURES.glob("*.json")):
            with self.subTest(fixture=path.stem):
                fixture = load_fixture(path)
                raw = validate_fixture(fixture)
                decoded = raw.decode("utf-8")
                for gold in fixture["gold"]:
                    self.assertEqual(decoded[gold["start"]:gold["end"]], gold["surface"])
        self.assertEqual(len(list(FIXTURES.glob("*.json"))), 12)

    def test_bom_is_one_codepoint_and_misaligned_offset_fails(self) -> None:
        fixture = load_fixture(FIXTURES / "01_bom_ru.json")
        self.assertTrue(validate_fixture(fixture).startswith(b"\xef\xbb\xbf"))
        self.assertEqual(fixture["gold"][0]["start"], fixture["text"].index("ivan") + 1)
        wrong = deepcopy(fixture)
        wrong["gold"][0]["start"] -= 1
        with self.assertRaisesRegex(FixtureError, "INVALID_GOLD_OFFSET"):
            validate_fixture(wrong)

    def test_emoji_uses_codepoints_not_utf16_units(self) -> None:
        fixture = load_fixture(FIXTURES / "02_emoji_offset.json")
        decoded = validate_fixture(fixture).decode("utf-8")
        self.assertEqual(decoded[fixture["gold"][0]["start"]:fixture["gold"][0]["end"]],
                         fixture["gold"][0]["surface"])
        wrong = deepcopy(fixture)
        wrong["gold"][0]["start"] += 1  # UTF-16 would count the emoji twice.
        with self.assertRaisesRegex(FixtureError, "INVALID_GOLD_OFFSET"):
            validate_fixture(wrong)

    def test_wrong_boundary_duplicate_and_invalid_schema_fail(self) -> None:
        fixture = load_fixture(FIXTURES / "03_duplicate_email.json")
        wrong = deepcopy(fixture)
        wrong["gold"][1]["end"] -= 1
        with self.assertRaisesRegex(FixtureError, "INVALID_GOLD_OFFSET"):
            validate_fixture(wrong)
        wrong = deepcopy(fixture)
        wrong["gold"][1] = wrong["gold"][0]
        with self.assertRaisesRegex(FixtureError, "OVERLAPPING_GOLD"):
            validate_fixture(wrong)
        wrong = deepcopy(fixture)
        wrong["gold"][0]["start"] = True  # bool is an int subclass in Python.
        with self.assertRaisesRegex(FixtureError, "INVALID_GOLD_OFFSET"):
            validate_fixture(wrong)
        wrong = deepcopy(fixture)
        wrong["not_reviewed"] = "unknown"
        with self.assertRaisesRegex(FixtureError, "INVALID_FIXTURE_FIELDS"):
            validate_fixture(wrong)

    def test_exact_one_to_one_counts_wrong_category_boundary_and_duplicate(self) -> None:
        gold = [{"category": "email", "start": 0, "end": 5},
                {"category": "phone", "start": 10, "end": 20}]
        predicted = [{"category": "email", "start": 0, "end": 5},
                     {"category": "email", "start": 0, "end": 5},
                     {"category": "email", "start": 10, "end": 20},
                     {"category": "phone", "start": 10, "end": 19}]
        self.assertEqual(score_document(gold, predicted), {
            "email": {"tp": 1, "fp": 2, "fn": 0},
            "phone": {"tp": 0, "fp": 1, "fn": 1},
        })

    def test_zero_denominators_are_na(self) -> None:
        empty = score_document([], [])
        for category in ("email", "phone"):
            self.assertEqual(_metrics(empty[category]), {
                "tp": 0, "fp": 0, "fn": 0, "gold": 0, "predictions": 0,
                "precision": METRIC_NA, "recall": METRIC_NA, "fn_rate": METRIC_NA,
            })
        only_fp = _metrics({"tp": 0, "fp": 1, "fn": 0})
        self.assertEqual(only_fp["precision"], 0.0)
        self.assertEqual(only_fp["recall"], METRIC_NA)

    def test_report_is_aggregate_synthetic_only_and_contains_no_values(self) -> None:
        report = evaluate(FIXTURES)
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertEqual(report["dataset_kind"], "synthetic_only")
        self.assertEqual(report["quality_claim"], "regression_only")
        self.assertEqual(report["fixture_count"], 12)
        self.assertEqual(report["categories"]["email"]["gold"], 6)
        self.assertEqual(report["categories"]["phone"]["gold"], 5)
        for fixture_path in FIXTURES.glob("*.json"):
            fixture = load_fixture(fixture_path)
            self.assertNotIn(fixture["text"], serialized)
            for gold in fixture["gold"]:
                self.assertNotIn(gold["surface"], serialized)
            self.assertNotIn(str(fixture_path), serialized)


if __name__ == "__main__":
    unittest.main()

