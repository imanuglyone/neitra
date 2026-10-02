"""Isolated CSV canonical-v1 spike. Not wired into sidecar, host, or UI.

The parser is strict and local. It never evaluates spreadsheet formulas.
Formula-like prefixes are ambiguity flags, not proof that a value is a formula.
"""
from __future__ import annotations

from array import array
import csv
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Callable, Iterable


PROFILE = "csv.canonical.utf8.v1"
DIALECT_ID = "comma-crlf-quoted-double.v1"
MAX_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024  # spike hypothesis; bounded expansion headroom
MAX_ROWS = 10_000
MAX_COLUMNS = 200
MAX_CELLS = 20_000  # preliminary spike limit; measure before product use
MAX_FIELD = 64 * 1024
MAX_RESPONSE_BYTES = 6 * 1024 * 1024  # budget inside the current 8 MiB frame
REDACTION = "[СКРЫТО]"
FORMULA_PREFIXES = ("=", "+", "-", "@")


class CsvProfileError(ValueError):
    """Stable, content-free failure code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class CsvCleanupError(CsvProfileError):
    """Cleanup did not remove every generated path; never signals export success."""

    def __init__(self, error_numbers: tuple[int | None, ...], unresolved_count: int):
        super().__init__("OUTPUT_CLEANUP_FAILED")
        # Keep diagnostics content-free: do not retain paths or OS error messages.
        self.error_numbers = error_numbers
        self.unresolved_count = unresolved_count


@dataclass(frozen=True)
class CsvCell:
    row: int
    column: int
    text: str  # transient document data; never log or persist
    byte_start: int  # raw CSV cell syntax, including enclosing quotes
    byte_end: int
    spreadsheet_risk: bool


@dataclass(frozen=True)
class CsvInspection:
    profile: str
    dialect_id: str
    source_sha256: str
    analysis_digest: str
    row_count: int
    column_count: int
    cells: tuple[CsvCell, ...]
    coverage: str = "complete"  # structural parse coverage, not PII recall

    @property
    def risk_cells(self) -> tuple[tuple[int, int], ...]:
        return tuple((cell.row, cell.column) for cell in self.cells if cell.spreadsheet_risk)


@dataclass(frozen=True)
class CsvSelection:
    row: int
    column: int
    start_cp: int
    end_cp: int


@dataclass(frozen=True)
class CsvMappedRange:
    selection: CsvSelection
    source_byte_start: int
    source_byte_end: int


@dataclass(frozen=True)
class CsvEdit:
    row: int
    column: int
    start_cp: int
    end_cp: int
    expected_text: str


@dataclass(frozen=True)
class CsvPlan:
    source_sha256: str
    output_bytes: bytes
    output_sha256: str
    edits: tuple[CsvEdit, ...]
    risk_cells_to_redact: tuple[tuple[int, int], ...]
    mapped_ranges: tuple[CsvMappedRange, ...]


@dataclass(frozen=True)
class CsvCheck:
    output_sha256: str
    checked_cells: int
    unchanged_cells: int
    edited_cells: int
    risk_cells_redacted: int
    staging_reopened: bool = True
    published_reopened: bool = False


@dataclass(frozen=True)
class CsvFileExport:
    path: str
    check: CsvCheck


def _decode(
    raw: bytes, *, max_bytes: int | None = None,
    limit_code: str = "RESOURCE_LIMIT",
) -> str:
    if not isinstance(raw, bytes):
        raise CsvProfileError("INVALID_INPUT")
    if max_bytes is None:
        max_bytes = MAX_BYTES
    if len(raw) > max_bytes:
        raise CsvProfileError(limit_code)
    if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        raise CsvProfileError("ENCODING_UNSUPPORTED")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise CsvProfileError("ENCODING_UNSUPPORTED") from exc
    if "\ufeff" in text or "\x00" in text:
        raise CsvProfileError("ENCODING_UNSUPPORTED")
    return text


def _outside_quote_counts(text: str) -> tuple[int, int]:
    commas = semicolons = 0
    quoted = False
    position = 0
    while position < len(text):
        ch = text[position]
        if ch == '"':
            if quoted and text[position:position + 2] == '""':
                position += 2
                continue
            quoted = not quoted
        elif not quoted:
            if ch == ",":
                commas += 1
            elif ch == ";":
                semicolons += 1
        position += 1
    return commas, semicolons


def _check_cell(cell: str) -> None:
    if len(cell) > MAX_FIELD:
        raise CsvProfileError("FIELD_LIMIT")
    if any((ord(ch) < 32 and ch not in "\t\r\n") or ord(ch) == 127 for ch in cell):
        raise CsvProfileError("CONTROL_CHARACTER")


def _serialize(rows: list[list[str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(
        stream, delimiter=",", quotechar='"', doublequote=True,
        quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n",
    )
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def _check_output_budget(output: bytes) -> None:
    if len(output) > MAX_OUTPUT_BYTES:
        raise CsvProfileError("OUTPUT_LIMIT")


def _parse(
    raw: bytes, *, max_bytes: int | None = None,
    limit_code: str = "RESOURCE_LIMIT",
) -> tuple[str, list[list[str]]]:
    if max_bytes is None:
        max_bytes = MAX_BYTES
    text = _decode(raw, max_bytes=max_bytes, limit_code=limit_code)
    if not text:
        raise CsvProfileError("CSV_EMPTY")
    commas, semicolons = _outside_quote_counts(text)
    # A semicolon-only file is ambiguous under a comma-only profile. A
    # semicolon in a comma-delimited field remains ordinary data.
    if semicolons and not commas:
        raise CsvProfileError("CSV_DIALECT_AMBIGUOUS")
    try:
        reader = csv.reader(
            io.StringIO(text, newline=""), delimiter=",", quotechar='"',
            doublequote=True, strict=True,
        )
        rows: list[list[str]] = []
        cell_count = 0
        for row in reader:
            if len(rows) >= MAX_ROWS or len(row) > MAX_COLUMNS:
                raise CsvProfileError("GRID_LIMIT")
            cell_count += len(row)
            if cell_count > MAX_CELLS:
                raise CsvProfileError("CELL_LIMIT")
            for cell in row:
                _check_cell(cell)
            rows.append(row)
    except csv.Error as exc:
        raise CsvProfileError("CSV_MALFORMED") from exc
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise CsvProfileError("CSV_NOT_RECTANGULAR")
    if _serialize(rows) != raw:
        raise CsvProfileError("CSV_NOT_CANONICAL")
    return text, rows


def _lex(
    text: str,
    rows: list[list[str]],
    requested: dict[tuple[int, int], list[tuple[int, CsvSelection]]] | None = None,
) -> tuple[tuple[CsvCell, ...], dict[int, CsvMappedRange]]:
    # Input/output profiles are capped well below 2**32 bytes.
    byte_at = array("I", [0])
    for char in text:
        byte_at.append(byte_at[-1] + len(char.encode("utf-8")))

    cells: list[CsvCell] = []
    mapped: dict[int, CsvMappedRange] = {}
    row = column = position = 0
    while position < len(text):
        begin = position
        decoded: list[str] = []
        requests = (requested or {}).get((row, column), [])
        char_ranges: list[tuple[int, int]] = []
        if text[position] == '"':
            position += 1
            while position < len(text):
                if text[position] == '"':
                    if position + 1 < len(text) and text[position + 1] == '"':
                        decoded.append('"')
                        if requests:
                            char_ranges.append((position, position + 2))
                        position += 2
                    else:
                        position += 1
                        break
                else:
                    decoded.append(text[position])
                    if requests:
                        char_ranges.append((position, position + 1))
                    position += 1
        else:
            while position < len(text) and text[position] not in ",\r\n":
                decoded.append(text[position])
                if requests:
                    char_ranges.append((position, position + 1))
                position += 1
        if row >= len(rows) or column >= len(rows[row]):
            raise CsvProfileError("CSV_MAPPING_FAILED")
        value = rows[row][column]
        if "".join(decoded) != value:
            raise CsvProfileError("CSV_MAPPING_FAILED")
        cells.append(CsvCell(
            row=row, column=column, text=value,
            byte_start=byte_at[begin], byte_end=byte_at[position],
            spreadsheet_risk=value.lstrip().startswith(FORMULA_PREFIXES),
        ))
        for request_index, selection in requests:
            if not (
                type(selection.start_cp) is int and type(selection.end_cp) is int
                and 0 <= selection.start_cp < selection.end_cp <= len(char_ranges)
            ):
                raise CsvProfileError("EDIT_INVALID")
            mapped[request_index] = CsvMappedRange(
                selection,
                byte_at[char_ranges[selection.start_cp][0]],
                byte_at[char_ranges[selection.end_cp - 1][1]],
            )
        if text[position:position + 1] == ",":
            column += 1
            position += 1
        elif text[position:position + 2] == "\r\n":
            row += 1
            column = 0
            position += 2
        else:
            raise CsvProfileError("CSV_MAPPING_FAILED")
    if len(cells) != sum(map(len, rows)):
        raise CsvProfileError("CSV_MAPPING_FAILED")
    return tuple(cells), mapped


def _analysis_digest(
    source_sha256: str, rows: int, columns: int, cells: tuple[CsvCell, ...],
) -> str:
    # Content is already bound by source_sha256; no cell text enters this digest.
    projection = {
        "profile": PROFILE,
        "dialect": DIALECT_ID,
        "source_sha256": source_sha256,
        "dimensions": [rows, columns],
        "cells": [
            [cell.row, cell.column, cell.byte_start, cell.byte_end, cell.spreadsheet_risk]
            for cell in cells
        ],
        "mapping": "utf8-codepoint-cell-map.v1",
    }
    canonical = json.dumps(projection, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def _check_response_budget(cells: tuple[CsvCell, ...], rows: int, columns: int) -> None:
    # Conservative inventory-only estimate. The future analyzer must enforce
    # the same budget again after adding spans, findings, and context.
    payload = {
        "v": 3, "ok": True,
        "csv": {
            "dialect_id": DIALECT_ID, "row_count": rows, "column_count": columns,
            "cells": [
                [cell.row, cell.column, cell.text, cell.byte_start, cell.byte_end,
                 ["spreadsheet_interpretation_ambiguous"] if cell.spreadsheet_risk else []]
                for cell in cells
            ],
        },
    }
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > MAX_RESPONSE_BYTES:
        raise CsvProfileError("RESPONSE_TOO_LARGE")


def inspect_csv(raw: bytes) -> CsvInspection:
    text, rows = _parse(raw)
    cells, _ = _lex(text, rows)
    row_count, column_count = len(rows), len(rows[0])
    _check_response_budget(cells, row_count, column_count)
    digest = hashlib.sha256(raw).hexdigest()
    return CsvInspection(
        PROFILE, DIALECT_ID, digest,
        _analysis_digest(digest, row_count, column_count, cells),
        row_count, column_count, cells,
    )


def map_csv_spans(raw: bytes, selections: list[CsvSelection]) -> tuple[CsvMappedRange, ...]:
    text, rows = _parse(raw)
    if not isinstance(selections, list):
        raise CsvProfileError("EDIT_INVALID")
    requested: dict[tuple[int, int], list[tuple[int, CsvSelection]]] = {}
    for index, selection in enumerate(selections):
        if not isinstance(selection, CsvSelection):
            raise CsvProfileError("EDIT_INVALID")
        if type(selection.row) is not int or type(selection.column) is not int:
            raise CsvProfileError("EDIT_INVALID")
        if not (0 <= selection.row < len(rows) and 0 <= selection.column < len(rows[selection.row])):
            raise CsvProfileError("EDIT_INVALID")
        requested.setdefault((selection.row, selection.column), []).append((index, selection))
    _, result = _lex(text, rows, requested)
    if len(result) != len(selections):
        raise CsvProfileError("CSV_MAPPING_FAILED")
    return tuple(result[index] for index in range(len(selections)))


def _expected_rows(
    inspection: CsvInspection,
    edits: Iterable[CsvEdit],
    risk_cells_to_redact: Iterable[tuple[int, int]],
) -> tuple[list[list[str]], tuple[CsvMappedRange, ...]]:
    rows = [[cell.text for cell in inspection.cells[r * inspection.column_count:
                                                     (r + 1) * inspection.column_count]]
            for r in range(inspection.row_count)]
    edits = tuple(edits)
    risk_cells = tuple(risk_cells_to_redact)
    if any(
        not isinstance(coordinate, tuple) or len(coordinate) != 2
        or type(coordinate[0]) is not int or type(coordinate[1]) is not int
        for coordinate in risk_cells
    ):
        raise CsvProfileError("EDIT_INVALID")
    if len(set(risk_cells)) != len(risk_cells):
        raise CsvProfileError("EDIT_INVALID")
    if set(risk_cells) != set(inspection.risk_cells):
        raise CsvProfileError("SPREADSHEET_RISK_UNRESOLVED")
    if not edits and not risk_cells:
        raise CsvProfileError("EDIT_REQUIRED")

    by_cell: dict[tuple[int, int], list[CsvEdit]] = {}
    for edit in edits:
        if not isinstance(edit, CsvEdit):
            raise CsvProfileError("EDIT_INVALID")
        if type(edit.row) is not int or type(edit.column) is not int:
            raise CsvProfileError("EDIT_INVALID")
        if not (0 <= edit.row < inspection.row_count and 0 <= edit.column < inspection.column_count):
            raise CsvProfileError("EDIT_INVALID")
        if (edit.row, edit.column) in risk_cells:
            raise CsvProfileError("EDIT_CONFLICT")
        value = rows[edit.row][edit.column]
        if (
            type(edit.start_cp) is not int or type(edit.end_cp) is not int
            or not (0 <= edit.start_cp < edit.end_cp <= len(value))
            or not isinstance(edit.expected_text, str)
            or value[edit.start_cp:edit.end_cp] != edit.expected_text
        ):
            raise CsvProfileError("SPAN_CHANGED")
        by_cell.setdefault((edit.row, edit.column), []).append(edit)

    for coordinate in risk_cells:
        row, column = coordinate
        if (
            type(row) is not int or type(column) is not int
            or not (0 <= row < inspection.row_count and 0 <= column < inspection.column_count)
            or not inspection.cells[row * inspection.column_count + column].spreadsheet_risk
        ):
            raise CsvProfileError("EDIT_INVALID")
        rows[row][column] = REDACTION

    for (row, column), items in by_cell.items():
        value = rows[row][column]
        previous = len(value)
        for edit in sorted(items, key=lambda item: item.start_cp, reverse=True):
            if edit.end_cp > previous:
                raise CsvProfileError("EDIT_OVERLAP")
            value = value[:edit.start_cp] + REDACTION + value[edit.end_cp:]
            previous = edit.start_cp
        rows[row][column] = value

    selections = [
        CsvSelection(e.row, e.column, e.start_cp, e.end_cp) for e in edits
    ]
    return rows, map_csv_spans_from_inspection(inspection, selections)


def map_csv_spans_from_inspection(
    inspection: CsvInspection, selections: list[CsvSelection],
) -> tuple[CsvMappedRange, ...]:
    # Reconstruct the exact canonical source from inspected cells and validate
    # byte positions against the recorded source-cell ranges.
    rows = [[cell.text for cell in inspection.cells[r * inspection.column_count:
                                                     (r + 1) * inspection.column_count]]
            for r in range(inspection.row_count)]
    raw = _serialize(rows)
    if hashlib.sha256(raw).hexdigest() != inspection.source_sha256:
        raise CsvProfileError("SOURCE_CHANGED")
    return map_csv_spans(raw, selections)


def plan_csv_replacements(
    raw: bytes,
    expected_sha256: str,
    edits: list[CsvEdit],
    risk_cells_to_redact: list[tuple[int, int]] | None = None,
) -> CsvPlan:
    inspection = inspect_csv(raw)
    if inspection.source_sha256 != expected_sha256:
        raise CsvProfileError("SOURCE_CHANGED")
    if not isinstance(edits, list):
        raise CsvProfileError("EDIT_INVALID")
    risk_cells = risk_cells_to_redact or []
    if not isinstance(risk_cells, list):
        raise CsvProfileError("EDIT_INVALID")
    expected_rows, mapped = _expected_rows(inspection, edits, risk_cells)
    output = _serialize(expected_rows)
    _check_output_budget(output)
    plan = CsvPlan(
        inspection.source_sha256, output, hashlib.sha256(output).hexdigest(),
        tuple(edits), tuple(risk_cells), mapped,
    )
    verify_csv_bytes(raw, plan, output)
    return plan


def verify_csv_bytes(source_raw: bytes, plan: CsvPlan, staged_bytes: bytes) -> CsvCheck:
    """Recompute expected edited cells from source and decisions, then parse staging."""
    if (
        not isinstance(plan, CsvPlan) or not isinstance(staged_bytes, bytes)
        or not isinstance(plan.output_bytes, bytes)
    ):
        raise CsvProfileError("VERIFY_FAILED")
    if len(staged_bytes) > MAX_OUTPUT_BYTES or len(plan.output_bytes) > MAX_OUTPUT_BYTES:
        raise CsvProfileError("OUTPUT_LIMIT")
    source = inspect_csv(source_raw)
    if source.source_sha256 != plan.source_sha256:
        raise CsvProfileError("SOURCE_CHANGED")

    expected_rows, mapped = _expected_rows(
        source, plan.edits, plan.risk_cells_to_redact,
    )
    if mapped != plan.mapped_ranges:
        raise CsvProfileError("VERIFY_FAILED")
    expected_bytes = _serialize(expected_rows)
    _check_output_budget(expected_bytes)
    if (
        expected_bytes != plan.output_bytes
        or hashlib.sha256(expected_bytes).hexdigest() != plan.output_sha256
        or staged_bytes != expected_bytes
    ):
        raise CsvProfileError("VERIFY_FAILED")

    output_text, output_rows = _parse(
        staged_bytes, max_bytes=MAX_OUTPUT_BYTES, limit_code="OUTPUT_LIMIT",
    )
    if len(output_rows) != source.row_count or any(
        len(row) != source.column_count for row in output_rows
    ):
        raise CsvProfileError("VERIFY_FAILED")
    if output_rows != expected_rows:
        raise CsvProfileError("VERIFY_FAILED")

    output_cells, _ = _lex(output_text, output_rows)
    edited = {(edit.row, edit.column) for edit in plan.edits}
    edited.update(plan.risk_cells_to_redact)
    for original, result in zip(source.cells, output_cells, strict=True):
        if (original.row, original.column) in edited:
            continue
        source_syntax = source_raw[original.byte_start:original.byte_end]
        output_syntax = staged_bytes[result.byte_start:result.byte_end]
        if original.text != result.text or source_syntax != output_syntax:
            raise CsvProfileError("VERIFY_FAILED")
    for edit in plan.edits:
        if any(edit.expected_text in cell.text for cell in output_cells):
            raise CsvProfileError("RESIDUAL_SELECTED_VALUE")
    return CsvCheck(
        hashlib.sha256(staged_bytes).hexdigest(), len(output_cells),
        len(output_cells) - len(edited), len(edited),
        len(plan.risk_cells_to_redact),
    )


def export_csv_file(
    source_raw: bytes,
    expected_sha256: str,
    edits: list[CsvEdit],
    output_dir: str | os.PathLike[str],
    risk_cells_to_redact: list[tuple[int, int]] | None = None,
) -> CsvFileExport:
    """Write, reopen, verify, no-clobber publish, and reopen the CSV output.

    Path authorization is intentionally outside this prototype and belongs to
    the future Rust host. The caller must supply a user-selected directory.
    """
    plan = plan_csv_replacements(
        source_raw, expected_sha256, edits, risk_cells_to_redact,
    )
    directory = Path(output_dir).resolve()
    if not directory.is_dir():
        raise CsvProfileError("OUTPUT_DIR_INVALID")
    temporary: Path | None = None
    published: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".neitra-csv-", suffix=".tmp", dir=directory)
        temporary = Path(temp_name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(plan.output_bytes)
            stream.flush()
            os.fsync(stream.fileno())

        staged = temporary.read_bytes()
        check = verify_csv_bytes(source_raw, plan, staged)
        if check.output_sha256 != plan.output_sha256:
            raise CsvProfileError("VERIFY_FAILED")

        # A hard link publishes atomically and fails if the target already
        # exists. It is same-directory and never replaces an existing file.
        for _ in range(8):
            candidate = directory / f"neitra-{secrets.token_hex(12)}.csv"
            try:
                os.link(temporary, candidate)
                published = candidate
                break
            except FileExistsError:
                continue
        if published is None:
            raise CsvProfileError("OUTPUT_PUBLISH_FAILED")

        temporary.unlink()
        temporary = None
        final_bytes = published.read_bytes()
        final_check = verify_csv_bytes(source_raw, plan, final_bytes)
        if final_check.output_sha256 != plan.output_sha256:
            raise CsvProfileError("VERIFY_FAILED")
        final_check = CsvCheck(
            final_check.output_sha256, final_check.checked_cells,
            final_check.unchanged_cells, final_check.edited_cells,
            final_check.risk_cells_redacted, True, True,
        )
        return CsvFileExport(str(published), final_check)
    except CsvProfileError:
        cleanup_paths(temporary, published)
        raise
    except OSError as exc:
        cleanup_paths(temporary, published)
        raise CsvProfileError("OUTPUT_IO_FAILED") from exc


def cleanup_paths(
    temporary: Path | None,
    published: Path | None,
    *,
    unlink: Callable[[Path], None] | None = None,
) -> tuple[int | None, ...]:
    """Attempt every generated path independently, then retry remaining paths.

    A persistent OS denial cannot be overridden by application code. In that
    case CsvCleanupError is raised with unresolved_count > 0 and export remains
    failed; paths and OS messages are intentionally omitted from the error.
    """
    unlink_path = unlink or (lambda path: path.unlink(missing_ok=True))
    targets: list[Path] = []
    for path in (temporary, published):
        if path is not None and path not in targets:
            targets.append(path)

    error_numbers: list[int | None] = []

    def is_missing(path: Path) -> bool:
        try:
            path.stat()
        except FileNotFoundError:
            return True
        except OSError as exc:
            error_numbers.append(exc.errno)
            return False
        return False

    # First pass attempts both targets even if the first one fails.
    for path in targets:
        try:
            unlink_path(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            error_numbers.append(exc.errno)

    remaining = [path for path in targets if not is_missing(path)]
    for path in remaining:
        try:
            unlink_path(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            error_numbers.append(exc.errno)

    unresolved = [path for path in remaining if not is_missing(path)]
    if unresolved:
        raise CsvCleanupError(tuple(error_numbers), len(unresolved))
    return tuple(error_numbers)
