"""Strict UTF-8 CSV cell profile; pure byte operations, no filesystem I/O.

This module does not detect personal data, authorize paths, or publish output.
It supplies a conservative cell inventory, exact source byte coordinates, and
an in-memory rewrite/check for a future versioned document contract.
"""

from __future__ import annotations

from array import array
import csv
from dataclasses import dataclass
import hashlib
import io


PROFILE = "csv.canonical.utf8.v1"
DIALECT_ID = "comma-crlf-quoted-double.v1"
MAX_BYTES = 1024 * 1024
MAX_ROWS = 10_000
MAX_COLUMNS = 200
MAX_FIELD = 64 * 1024
REDACTION = "[СКРЫТО]"


class CsvProfileError(ValueError):
    """A stable, content-free reason for rejecting the current profile."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CsvCell:
    row: int
    column: int
    text: str  # transient; never log or persist this object
    byte_start: int  # encoded cell syntax, quotes included; half-open
    byte_end: int


@dataclass(frozen=True)
class CsvInspection:
    profile: str
    dialect_id: str
    source_sha256: str
    row_count: int
    column_count: int
    cells: tuple[CsvCell, ...]
    coverage: str = "complete"  # structural cell coverage, not PII recall
    uninspected: tuple[str, ...] = ()


@dataclass(frozen=True)
class CsvSelectionRequest:
    row: int
    column: int
    start: int  # decoded cell value, Unicode codepoints, half-open
    end: int


@dataclass(frozen=True)
class CsvMappedSpan:
    request: CsvSelectionRequest
    source_byte_start: int
    source_byte_end: int


@dataclass(frozen=True)
class CsvEdit:
    row: int
    column: int
    start: int
    end: int
    expected_text: str


@dataclass(frozen=True)
class CsvPlan:
    source_sha256: str
    output_bytes: bytes  # staging input, never a published file
    output_sha256: str
    edits: tuple[CsvEdit, ...]
    mapped_spans: tuple[CsvMappedSpan, ...]


@dataclass(frozen=True)
class CsvByteCheck:
    output_sha256: str
    checked_cells: int
    # This proves only checks over these bytes. Filesystem reread/publish and
    # independent format checks remain the responsibility of the caller.


def _decode(raw: bytes) -> str:
    if not isinstance(raw, bytes):
        raise CsvProfileError("INVALID_INPUT")
    if len(raw) > MAX_BYTES:
        raise CsvProfileError("SIZE_LIMIT")
    if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        raise CsvProfileError("ENCODING_UNSUPPORTED")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise CsvProfileError("ENCODING_UNSUPPORTED") from exc
    if "\ufeff" in text or "\x00" in text:
        raise CsvProfileError("ENCODING_UNSUPPORTED")
    return text


def _reject_semicolon_dialect(text: str) -> None:
    quoted = False
    position = 0
    while position < len(text):
        ch = text[position]
        if ch == '"':
            if quoted and text[position:position + 2] == '""':
                position += 2
                continue
            quoted = not quoted
        elif ch == ";" and not quoted:
            raise CsvProfileError("CSV_DIALECT_UNSUPPORTED")
        position += 1


def _check_cell(cell: str) -> None:
    if len(cell) > MAX_FIELD:
        raise CsvProfileError("FIELD_LIMIT")
    if any((ord(ch) < 32 and ch not in "\t\r\n") or ord(ch) == 127 for ch in cell):
        raise CsvProfileError("CONTROL_CHARACTER")
    if cell.lstrip().startswith(("=", "+", "-", "@")):
        raise CsvProfileError("FORMULA_CELL")


def _serialize(rows: list[list[str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=",", quotechar='"',
                        doublequote=True, quoting=csv.QUOTE_MINIMAL,
                        lineterminator="\r\n")
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def _parse(raw: bytes) -> tuple[str, list[list[str]]]:
    text = _decode(raw)
    if not text:
        raise CsvProfileError("CSV_EMPTY_OR_BINARY")
    _reject_semicolon_dialect(text)
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=",",
                            quotechar='"', doublequote=True, strict=True)
        rows = []
        for row in reader:
            if len(rows) >= MAX_ROWS or len(row) > MAX_COLUMNS:
                raise CsvProfileError("GRID_LIMIT")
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


def _lex(raw: bytes, text: str, rows: list[list[str]],
         requested: dict[tuple[int, int], list[tuple[int, CsvSelectionRequest]]]
         | None = None) -> tuple[tuple[CsvCell, ...], dict[int, CsvMappedSpan]]:
    byte_at = array("I", [0])
    for char in text:
        byte_at.append(byte_at[-1] + len(char.encode("utf-8")))
    cells = []
    mapped = {}
    row = column = i = 0
    while i < len(text):
        begin = i
        cell_chars = []
        requests = (requested or {}).get((row, column), [])
        char_ranges: list[tuple[int, int]] = []
        if text[i] == '"':
            i += 1
            while i < len(text):
                if text[i] == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        cell_chars.append('"')
                        if requests:
                            char_ranges.append((i, i + 2))
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    cell_chars.append(text[i])
                    if requests:
                        char_ranges.append((i, i + 1))
                    i += 1
        else:
            while i < len(text) and text[i] not in ",\r\n":
                cell_chars.append(text[i])
                if requests:
                    char_ranges.append((i, i + 1))
                i += 1
        if row >= len(rows) or column >= len(rows[row]) or \
                "".join(cell_chars) != rows[row][column]:
            raise CsvProfileError("CSV_MAPPING_FAILED")
        cells.append(CsvCell(row, column, rows[row][column], byte_at[begin], byte_at[i]))
        for index, request in requests:
            if not (0 <= request.start < request.end <= len(char_ranges)):
                raise CsvProfileError("EDIT_INVALID")
            mapped[index] = CsvMappedSpan(request,
                                          byte_at[char_ranges[request.start][0]],
                                          byte_at[char_ranges[request.end - 1][1]])
        if text[i:i + 1] == ",":
            column += 1
            i += 1
        elif text[i:i + 2] == "\r\n":
            row += 1
            column = 0
            i += 2
        else:
            raise CsvProfileError("CSV_MAPPING_FAILED")
    if len(cells) != sum(map(len, rows)):
        raise CsvProfileError("CSV_MAPPING_FAILED")
    return tuple(cells), mapped


def inspect_csv(raw: bytes) -> CsvInspection:
    text, rows = _parse(raw)
    cells, _ = _lex(raw, text, rows)
    return CsvInspection(PROFILE, DIALECT_ID, hashlib.sha256(raw).hexdigest(),
                         len(rows), len(rows[0]), cells)


def map_csv_spans(raw: bytes, selections: list[CsvSelectionRequest]) -> tuple[CsvMappedSpan, ...]:
    text, rows = _parse(raw)
    wanted: dict[tuple[int, int], list[tuple[int, CsvSelectionRequest]]] = {}
    if not isinstance(selections, list):
        raise CsvProfileError("EDIT_INVALID")
    for index, item in enumerate(selections):
        if not isinstance(item, CsvSelectionRequest) or \
                not (0 <= item.row < len(rows) and 0 <= item.column < len(rows[item.row])):
            raise CsvProfileError("EDIT_INVALID")
        wanted.setdefault((item.row, item.column), []).append((index, item))
    _, mapped = _lex(raw, text, rows, wanted)
    if len(mapped) != len(selections):
        raise CsvProfileError("CSV_MAPPING_FAILED")
    return tuple(mapped[index] for index in range(len(selections)))


def plan_csv_replacements(raw: bytes, expected_sha256: str,
                          edits: list[CsvEdit]) -> CsvPlan:
    source = inspect_csv(raw)
    if source.source_sha256 != expected_sha256:
        raise CsvProfileError("SOURCE_CHANGED")
    if not isinstance(edits, list) or not edits:
        raise CsvProfileError("EDIT_REQUIRED")
    rows = [[cell.text for cell in source.cells[r * source.column_count:
                                               (r + 1) * source.column_count]]
            for r in range(source.row_count)]
    edited = [list(row) for row in rows]
    by_cell: dict[tuple[int, int], list[CsvEdit]] = {}
    for item in edits:
        if not isinstance(item, CsvEdit) or \
                not (0 <= item.row < source.row_count and 0 <= item.column < source.column_count):
            raise CsvProfileError("EDIT_INVALID")
        value = rows[item.row][item.column]
        if not (0 <= item.start < item.end <= len(value)) or \
                not isinstance(item.expected_text, str) or \
                value[item.start:item.end] != item.expected_text:
            raise CsvProfileError("SPAN_CHANGED")
        by_cell.setdefault((item.row, item.column), []).append(item)
    for (row, column), items in by_cell.items():
        value = rows[row][column]
        previous = len(value)
        for item in sorted(items, key=lambda e: e.start, reverse=True):
            if item.end > previous:
                raise CsvProfileError("EDIT_OVERLAP")
            value = value[:item.start] + REDACTION + value[item.end:]
            previous = item.start
        edited[row][column] = value
    selections = [CsvSelectionRequest(e.row, e.column, e.start, e.end) for e in edits]
    mapped = map_csv_spans(raw, selections)
    output = _serialize(edited)
    plan = CsvPlan(source.source_sha256, output, hashlib.sha256(output).hexdigest(),
                   tuple(edits), mapped)
    verify_csv_bytes(raw, plan, output)
    return plan


def verify_csv_bytes(source_raw: bytes, plan: CsvPlan, staged_bytes: bytes) -> CsvByteCheck:
    """Check supplied bytes. Caller must separately reread staged/published files."""
    if not isinstance(plan, CsvPlan) or not isinstance(staged_bytes, bytes):
        raise CsvProfileError("VERIFY_FAILED")
    source = inspect_csv(source_raw)
    if source.source_sha256 != plan.source_sha256:
        raise CsvProfileError("SOURCE_CHANGED")
    if staged_bytes != plan.output_bytes or \
            hashlib.sha256(staged_bytes).hexdigest() != plan.output_sha256:
        raise CsvProfileError("VERIFY_FAILED")
    output = inspect_csv(staged_bytes)
    if (source.row_count, source.column_count) != (output.row_count, output.column_count):
        raise CsvProfileError("VERIFY_FAILED")
    edited = {(item.row, item.column) for item in plan.edits}
    for original, result in zip(source.cells, output.cells, strict=True):
        if (original.row, original.column) in edited:
            continue
        if original.text != result.text or \
                source_raw[original.byte_start:original.byte_end] != \
                staged_bytes[result.byte_start:result.byte_end]:
            raise CsvProfileError("VERIFY_FAILED")
    if any(edit.expected_text in cell.text for edit in plan.edits for cell in output.cells):
        raise CsvProfileError("RESIDUAL_SELECTED_VALUE")
    return CsvByteCheck(output.source_sha256, len(output.cells))

