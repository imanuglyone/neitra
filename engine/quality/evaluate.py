"""Exact-match, synthetic-only baseline for the TXT email/phone suggestions."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import tempfile
from typing import Any

from neitra_engine.core import MAX_SOURCE_BYTES, PROFILE, handle

CATEGORIES = ("email", "phone")
FIELDS = {"schema_version", "id", "family_id", "profile", "source_channel",
          "encoding", "bom", "text", "fully_reviewed", "gold"}
GOLD_FIELDS = {"category", "start", "end", "surface"}
METRIC_NA = "N/A"


class FixtureError(ValueError):
    """Public error codes never include fixture content or filesystem paths."""


def _pairs_unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise FixtureError("DUPLICATE_FIELD")
        obj[key] = value
    return obj


def load_fixture(path: Path) -> dict[str, Any]:
    try:
        item = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_pairs_unique)
    except FixtureError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FixtureError("INVALID_FIXTURE_JSON") from exc
    validate_fixture(item)
    return item


def validate_fixture(item: Any) -> bytes:
    """Return exact source bytes; validate gold against decoded code-point offsets."""
    if not isinstance(item, dict) or set(item) != FIELDS:
        raise FixtureError("INVALID_FIXTURE_FIELDS")
    if (type(item["schema_version"]) is not int or item["schema_version"] != 1
            or item["profile"] != PROFILE or item["source_channel"] != "visible_text"
            or item["encoding"] != "utf-8" or item["fully_reviewed"] is not True
            or type(item["bom"]) is not bool):
        raise FixtureError("INVALID_FIXTURE_PROFILE")
    for name in ("id", "family_id"):
        value = item[name]
        if (not isinstance(value, str) or not value
                or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in value)):
            raise FixtureError("INVALID_FIXTURE_ID")
    text = item["text"]
    if not isinstance(text, str) or text.startswith("\ufeff"):
        raise FixtureError("INVALID_FIXTURE_TEXT")
    try:
        raw = (b"\xef\xbb\xbf" if item["bom"] else b"") + text.encode("utf-8", "strict")
        decoded = raw.decode("utf-8", "strict")
    except UnicodeError as exc:
        raise FixtureError("INVALID_FIXTURE_TEXT") from exc
    if (len(raw) > MAX_SOURCE_BYTES
            or any((ord(ch) < 32 and ch not in "\t\n\r") or ch == "\x7f" for ch in decoded)):
        raise FixtureError("INVALID_FIXTURE_TEXT")
    gold = item["gold"]
    if not isinstance(gold, list):
        raise FixtureError("INVALID_GOLD")
    ranges: list[tuple[int, int]] = []
    for mention in gold:
        if (not isinstance(mention, dict) or set(mention) != GOLD_FIELDS
                or mention["category"] not in CATEGORIES
                or type(mention["start"]) is not int or type(mention["end"]) is not int
                or not isinstance(mention["surface"], str)
                or not 0 <= mention["start"] < mention["end"] <= len(decoded)
                or decoded[mention["start"]:mention["end"]] != mention["surface"]):
            raise FixtureError("INVALID_GOLD_OFFSET")
        ranges.append((mention["start"], mention["end"]))
    ranges.sort()
    if any(left[1] > right[0] for left, right in zip(ranges, ranges[1:])):
        raise FixtureError("OVERLAPPING_GOLD")
    return raw


def score_document(gold: list[dict[str, Any]], predictions: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Multiset matching means a duplicate prediction incurs an FP."""
    def keys(items: list[dict[str, Any]]) -> Counter[tuple[str, int, int]]:
        result: Counter[tuple[str, int, int]] = Counter()
        for item in items:
            category, start, end = item["category"], item["start"], item["end"]
            if category not in CATEGORIES or type(start) is not int or type(end) is not int or start < 0 or end <= start:
                raise FixtureError("INVALID_MENTION")
            result[(category, start, end)] += 1
        return result

    expected, actual = keys(gold), keys(predictions)
    matched = expected & actual
    return {
        category: {
            "tp": sum(n for (cat, _, _), n in matched.items() if cat == category),
            "fp": sum(n for (cat, _, _), n in actual.items() if cat == category)
                  - sum(n for (cat, _, _), n in matched.items() if cat == category),
            "fn": sum(n for (cat, _, _), n in expected.items() if cat == category)
                  - sum(n for (cat, _, _), n in matched.items() if cat == category),
        }
        for category in CATEGORIES
    }


def _ratio(numerator: int, denominator: int) -> float | str:
    return numerator / denominator if denominator else METRIC_NA


def _metrics(counts: dict[str, int]) -> dict[str, int | float | str]:
    tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
    return {**counts, "gold": tp + fn, "predictions": tp + fp,
            "precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
            "fn_rate": _ratio(fn, tp + fn)}


def evaluate(fixtures_dir: Path) -> dict[str, Any]:
    paths = sorted(fixtures_dir.glob("*.json"))
    if not paths:
        raise FixtureError("NO_FIXTURES")
    counts = {category: {"tp": 0, "fp": 0, "fn": 0} for category in CATEGORIES}
    seen_ids: set[str] = set()
    families: set[str] = set()
    for path in paths:
        item = load_fixture(path)
        if item["id"] in seen_ids:
            raise FixtureError("DUPLICATE_FIXTURE_ID")
        seen_ids.add(item["id"])
        families.add(item["family_id"])
        raw = validate_fixture(item)
        with tempfile.TemporaryDirectory(prefix="neitra-quality-") as folder:
            source = Path(folder) / "source.txt"
            source.write_bytes(raw)
            response = handle({"v": 1, "op": "analyze", "path": str(source)})
        if not response.get("ok"):
            raise FixtureError("ANALYSIS_FAILED")
        if (response["document"]["profile"] != PROFILE
                or response["document"]["coverage"] != "complete"
                or response["uninspected"]):
            raise FixtureError("INCOMPLETE_TXT_EXTRACTION")
        scored = score_document(item["gold"], response["findings"])
        for category in CATEGORIES:
            for name in ("tp", "fp", "fn"):
                counts[category][name] += scored[category][name]
    return {
        "schema_version": 1, "dataset_kind": "synthetic_only",
        "measurement": "suggested_for_review_exact", "quality_claim": "regression_only",
        "profile": PROFILE, "source_channel": "visible_text",
        "fixture_count": len(paths), "family_count": len(families),
        "categories": {category: _metrics(counts[category]) for category in CATEGORIES},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic TXT regression counts only")
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).parent / "fixtures")
    parser.add_argument("--output", type=Path, help="Optional aggregate JSON report")
    args = parser.parse_args()
    try:
        report = evaluate(args.fixtures)
        serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(serialized, encoding="utf-8")
        else:
            print(serialized, end="")
    except (FixtureError, OSError) as exc:
        # No fixture text, output pathname or engine message is ever echoed.
        import sys
        print(exc.args[0] if isinstance(exc, FixtureError) else "REPORT_WRITE_FAILED", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

