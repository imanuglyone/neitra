"""Replacement-mode validation and per-file semantic label planning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

MASK_MODE = "mask"
LABELS_MODE = "labels.v1"
REPLACEMENT_MODES = frozenset({MASK_MODE, LABELS_MODE})

CATEGORY_LABEL_NAMES = {
    "email": "ПОЧТА",
    "phone": "ТЕЛЕФОН",
    "inn": "ИНН",
    "snils": "СНИЛС",
    "person": "ФИО",
    "address": "АДРЕС",
    "passport": "ПАСПОРТ",
    "birthdate": "ДАТА РОЖДЕНИЯ",
    "account": "СЧЁТ",
    "organization": "ОРГАНИЗАЦИЯ",
    "ogrn": "ОГРН",
    "kpp": "КПП",
    "document": "ДОКУМЕНТ",
    "vehicle": "ТРАНСПОРТ",
    "ip": "IP-АДРЕС", "url": "ССЫЛКА",
}


def valid_replacement_mode(value: Any) -> bool:
    return type(value) is str and value in REPLACEMENT_MODES


def plan_replacement_labels(
    findings: Iterable[Mapping[str, Any]], source_surfaces: Iterable[str],
) -> dict[str, str]:
    """Return a label for every finding, reserving numbers against source text."""
    source_text = "\x00".join(source_surfaces)
    next_numbers: dict[str, int] = {}
    by_pair: dict[tuple[str, str], str] = {}
    by_finding: dict[str, str] = {}

    for finding in findings:
        category = finding["category"]
        value = finding["value"]
        pair = (category, value)
        label = by_pair.get(pair)
        if label is None:
            number = next_numbers.get(category, 0) + 1
            category_name = CATEGORY_LABEL_NAMES[category]
            while f"[{category_name} {number}]" in source_text:
                number += 1
            label = f"[{category_name} {number}]"
            by_pair[pair] = label
            next_numbers[category] = number
        by_finding[finding["id"]] = label

    return by_finding
