"""Bounded format inventory and a deliberately narrow CSV rewrite experiment.

No function in this module publishes a file or claims that sensitive data was
fully detected. Callers must authorize paths and independently verify a staged
output before publishing it. Error codes never include source content.
"""

from __future__ import annotations

import csv
from array import array
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import io
import json
from pathlib import PurePosixPath
import re
import stat
import xml.etree.ElementTree as ET
import zipfile


MAX_BYTES = 1024 * 1024
MAX_ZIP_MEMBERS = 64
MAX_ZIP_EXPANDED = 2 * 1024 * 1024
MAX_CSV_ROWS = 10_000
MAX_CSV_COLUMNS = 200
MAX_CSV_FIELD = 64 * 1024
REDACTION = "[СКРЫТО]"


class ProfileError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Surface:
    location: str
    kind: str
    state: str  # parsed, opaque, blocked; never inferred from filename alone
    byte_start: int | None = None  # half-open range of the encoded source
    byte_end: int | None = None


@dataclass(frozen=True)
class Inventory:
    profile: str
    exportable: bool
    surfaces: tuple[Surface, ...]
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class CsvEdit:
    row: int
    column: int
    start: int  # Unicode codepoint offset within decoded cell value
    end: int


@dataclass(frozen=True)
class CsvLocation:
    row: int
    column: int
    cell_byte_start: int  # includes optional enclosing CSV quotes
    cell_byte_end: int
    value_length: int  # Unicode codepoints after CSV decoding


@dataclass(frozen=True)
class CsvSelection:
    cell: CsvLocation
    source_byte_start: int
    source_byte_end: int


def _bounded_utf8(raw: bytes) -> str:
    if len(raw) > MAX_BYTES:
        raise ProfileError("SIZE_LIMIT")
    if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        raise ProfileError("ENCODING_UNSUPPORTED")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ProfileError("ENCODING_UNSUPPORTED") from exc
    if "\ufeff" in text or "\x00" in text:
        raise ProfileError("ENCODING_UNSUPPORTED")
    return text


def _csv_bytes(rows: list[list[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=",", quotechar='"',
                        doublequote=True, quoting=csv.QUOTE_MINIMAL,
                        lineterminator="\r\n")
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _check_csv_cell(value: str) -> None:
    if len(value) > MAX_CSV_FIELD:
        raise ProfileError("FIELD_LIMIT")
    if any((ord(ch) < 32 and ch not in "\t\r\n") or ord(ch) == 127 for ch in value):
        raise ProfileError("CONTROL_CHARACTER")
    # Spreadsheet applications may interpret such cells as formulas. Leading
    # whitespace/control characters can hide a formula trigger.
    if value.lstrip().startswith(("=", "+", "-", "@")):
        raise ProfileError("FORMULA_CELL")


def _reject_semicolon_dialect(text: str) -> None:
    """Do not silently interpret a semicolon-delimited file as one column."""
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
            raise ProfileError("CSV_DIALECT_UNSUPPORTED")
        position += 1


def parse_csv(raw: bytes) -> list[list[str]]:
    """Accept only canonical comma/CRLF UTF-8 CSV, with a rectangular grid.

    Canonicality removes dialect ambiguity, permissive quote parsing, and
    divergent treatment of bare newlines. This rejects many legitimate CSVs.
    """
    text = _bounded_utf8(raw)
    if not text or "\x00" in text:
        raise ProfileError("CSV_EMPTY_OR_BINARY")
    _reject_semicolon_dialect(text)
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=",",
                            quotechar='"', doublequote=True, strict=True)
        rows = []
        for row in reader:
            if len(rows) >= MAX_CSV_ROWS or len(row) > MAX_CSV_COLUMNS:
                raise ProfileError("GRID_LIMIT")
            for cell in row:
                _check_csv_cell(cell)
            rows.append(row)
    except csv.Error as exc:
        raise ProfileError("CSV_MALFORMED") from exc
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise ProfileError("CSV_NOT_RECTANGULAR")
    if _csv_bytes(rows) != raw:
        raise ProfileError("CSV_NOT_CANONICAL")
    return rows


def _csv_locations(raw: bytes, wanted: tuple[int, int] | None = None,
                   interval: tuple[int, int] | None = None) -> tuple[list[CsvLocation], CsvSelection | None]:
    """Lex canonical CSV to map decoded cell coordinates to source byte spans.

    `parse_csv` must already have accepted the input. The lexer is intentionally
    separate, and its cell counts/lengths are cross-checked with csv.reader.
    """
    text = raw.decode("utf-8", errors="strict")
    byte_at = array("I", [0])
    for char in text:
        byte_at.append(byte_at[-1] + len(char.encode("utf-8")))
    positions = []
    selection = None
    row = column = i = 0
    while i < len(text):
        begin = i
        char_ranges: list[tuple[int, int]] = []
        value_length = 0
        if text[i] == '"':
            i += 1
            while i < len(text):
                if text[i] == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        if wanted == (row, column):
                            char_ranges.append((i, i + 2))
                        value_length += 1
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    if wanted == (row, column):
                        char_ranges.append((i, i + 1))
                    value_length += 1
                    i += 1
        else:
            while i < len(text) and text[i] not in ",\r\n":
                if wanted == (row, column):
                    char_ranges.append((i, i + 1))
                value_length += 1
                i += 1
        location = CsvLocation(row, column, byte_at[begin], byte_at[i], value_length)
        positions.append(location)
        if wanted == (row, column) and interval is not None:
            start, end = interval
            if not (0 <= start < end <= len(char_ranges)):
                raise ProfileError("EDIT_INVALID")
            selection = CsvSelection(location, byte_at[char_ranges[start][0]],
                                     byte_at[char_ranges[end - 1][1]])
        if text[i:i + 1] == ",":
            i += 1
            column += 1
        elif text[i:i + 2] == "\r\n":
            i += 2
            row += 1
            column = 0
        else:
            raise ProfileError("CSV_MAPPING_FAILED")
    return positions, selection


def csv_locations(raw: bytes) -> tuple[CsvLocation, ...]:
    rows = parse_csv(raw)
    positions, _ = _csv_locations(raw)
    if [(position.row, position.column, position.value_length) for position in positions] != [
        (r, c, len(cell)) for r, row in enumerate(rows) for c, cell in enumerate(row)
    ]:
        raise ProfileError("CSV_MAPPING_FAILED")
    return tuple(positions)


def locate_csv_span(raw: bytes, row: int, column: int, start: int, end: int) -> CsvSelection:
    """Map a value's Unicode [start,end) to exact source bytes of one CSV cell."""
    rows = parse_csv(raw)
    if not (0 <= row < len(rows) and 0 <= column < len(rows[row]) and
            0 <= start < end <= len(rows[row][column])):
        raise ProfileError("EDIT_INVALID")
    positions, result = _csv_locations(raw, (row, column), (start, end))
    if len(positions) != sum(map(len, rows)) or result is None or \
            result.cell.value_length != len(rows[row][column]):
        raise ProfileError("CSV_MAPPING_FAILED")
    return result


def csv_inventory(raw: bytes) -> Inventory:
    positions = csv_locations(raw)
    return Inventory("csv.canonical.utf8.v0", True,
                     tuple(Surface(f"row:{item.row}/cell:{item.column}", "cell", "parsed",
                                   item.cell_byte_start, item.cell_byte_end)
                           for item in positions), ())


def rewrite_csv(raw: bytes, edits: list[CsvEdit]) -> bytes:
    """Replace selected cell substrings; verify every untouched cell and shape.

    This is an in-memory prototype. An integrating engine must bind edits to a
    source hash and findings, stage/reopen output on disk, and never publish on
    any validation failure. All edits use the fixed neutral replacement.
    """
    original = parse_csv(raw)
    revised = [list(row) for row in original]
    by_cell: dict[tuple[int, int], list[CsvEdit]] = {}
    selected: set[str] = set()
    for edit in edits:
        if not isinstance(edit, CsvEdit) or not (0 <= edit.row < len(original)):
            raise ProfileError("EDIT_INVALID")
        if not (0 <= edit.column < len(original[edit.row])):
            raise ProfileError("EDIT_INVALID")
        cell = original[edit.row][edit.column]
        if not (0 <= edit.start < edit.end <= len(cell)):
            raise ProfileError("EDIT_INVALID")
        selected.add(cell[edit.start:edit.end])
        by_cell.setdefault((edit.row, edit.column), []).append(edit)
    if not by_cell:
        raise ProfileError("EDIT_REQUIRED")
    for (row, column), items in by_cell.items():
        cell = original[row][column]
        offset = len(cell)
        for edit in sorted(items, key=lambda item: item.start, reverse=True):
            if edit.end > offset:
                raise ProfileError("EDIT_OVERLAP")
            cell = cell[:edit.start] + REDACTION + cell[edit.end:]
            offset = edit.start
        revised[row][column] = cell
    out = _csv_bytes(revised)
    reopened = parse_csv(out)
    if reopened != revised or len(reopened) != len(original):
        raise ProfileError("OUTPUT_CHECK_FAILED")
    if any(reopened[r][c] != original[r][c]
           for r, row in enumerate(original) for c, _ in enumerate(row)
           if (r, c) not in by_cell):
        raise ProfileError("OUTPUT_CHECK_FAILED")
    input_locations = csv_locations(raw)
    output_locations = csv_locations(out)
    for before, after in zip(input_locations, output_locations, strict=True):
        if (before.row, before.column) not in by_cell and \
                raw[before.cell_byte_start:before.cell_byte_end] != \
                out[after.cell_byte_start:after.cell_byte_end]:
            raise ProfileError("OUTPUT_CHECK_FAILED")
    if any(value in cell for value in selected for row in reopened for cell in row):
        raise ProfileError("RESIDUAL_SELECTED_VALUE")
    return out


def json_inventory(raw: bytes) -> Inventory:
    text = _bounded_utf8(raw)

    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ProfileError("JSON_DUPLICATE_KEY")
            result[key] = value
        return result

    def reject_constant(_: str) -> None:
        raise ProfileError("JSON_NONFINITE_NUMBER")

    try:
        root = json.loads(text, object_pairs_hook=unique_pairs,
                          parse_constant=reject_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProfileError("JSON_MALFORMED_OR_DEEP") from exc
    surfaces = []
    stack = [("$", root, 0)]
    while stack:
        path, value, depth = stack.pop()
        if depth > 64 or len(surfaces) > 10_000:
            raise ProfileError("STRUCTURE_LIMIT")
        if isinstance(value, dict):
            for index, (key, item) in enumerate(value.items()):
                location = f"{path}/key:{index}"
                surfaces.append(Surface(location, "object_key", "parsed"))
                stack.append((f"{path}/value:{index}", item, depth + 1))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                stack.append((f"{path}/item:{index}", item, depth + 1))
        else:
            kind = "string" if isinstance(value, str) else "scalar"
            surfaces.append(Surface(path, kind, "parsed"))
    return Inventory("json.inventory.v0", False, tuple(surfaces),
                     ("NO_JSON_EXPORT_PROFILE", "SCALAR_IDENTIFIERS_REQUIRE_DETECTOR"))


def xml_inventory(raw: bytes) -> Inventory:
    text = _bounded_utf8(raw)
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ProfileError("XML_DTD_OR_ENTITY")
    if re.search(r"<\?xml-stylesheet\b", text, re.IGNORECASE):
        raise ProfileError("XML_EXTERNAL_STYLESHEET")
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
        root = ET.fromstring(text, parser=parser)
    except (ET.ParseError, RecursionError) as exc:
        raise ProfileError("XML_MALFORMED_OR_DEEP") from exc
    surfaces = []
    stack = [("/", root, 0)]
    while stack:
        path, node, depth = stack.pop()
        if depth > 64 or len(surfaces) > 10_000:
            raise ProfileError("STRUCTURE_LIMIT")
        if node.tag is ET.Comment:
            kind = "comment"
        elif node.tag is ET.ProcessingInstruction:
            kind = "processing_instruction"
        else:
            kind = "element"
        surfaces.append(Surface(path, kind, "parsed"))
        for index, _ in enumerate(node.attrib):
            surfaces.append(Surface(f"{path}/attribute:{index}", "attribute", "parsed"))
        if node.text:
            surfaces.append(Surface(f"{path}/text", "text", "parsed"))
        if node.tail:
            surfaces.append(Surface(f"{path}/tail", "text", "parsed"))
        for index, child in reversed(list(enumerate(node))):
            stack.append((f"{path}/child:{index}", child, depth + 1))
    return Inventory("xml.inventory.v0", False, tuple(surfaces),
                     ("NO_XML_EXPORT_PROFILE", "NAMESPACES_AND_REFERENCES_UNVERIFIED"))


class _HtmlInventory(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.surfaces: list[Surface] = []
        self.blockers = {"NO_HTML_EXPORT_PROFILE", "HTML_PARSER_IS_RECOVERY_BASED"}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.surfaces.append(Surface(f"tag:{len(self.surfaces)}", tag, "parsed"))
        if tag in {"script", "style", "template", "iframe", "object", "embed", "svg", "canvas"}:
            self.blockers.add("HTML_ACTIVE_OR_EMBEDDED_CONTENT")
        for key, value in attrs:
            self.surfaces.append(Surface(f"attribute:{len(self.surfaces)}", key, "parsed"))
            if key in {"src", "href", "srcset", "data", "poster"} or (value and value.startswith("data:")):
                self.blockers.add("HTML_EXTERNAL_OR_EMBEDDED_RESOURCE")
            if key == "hidden" or (key == "style" and value and
                                   re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", value, re.I)):
                self.blockers.add("HTML_HIDDEN_CONTENT")

    def handle_data(self, data: str) -> None:
        if data:
            self.surfaces.append(Surface(f"text:{len(self.surfaces)}", "text", "parsed"))

    def handle_comment(self, data: str) -> None:
        self.surfaces.append(Surface(f"comment:{len(self.surfaces)}", "comment", "parsed"))

    def handle_decl(self, decl: str) -> None:
        self.surfaces.append(Surface(f"declaration:{len(self.surfaces)}", "declaration", "parsed"))


def html_inventory(raw: bytes) -> Inventory:
    text = _bounded_utf8(raw)
    parser = _HtmlInventory()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, RecursionError) as exc:
        raise ProfileError("HTML_MALFORMED_OR_DEEP") from exc
    if len(parser.surfaces) > 10_000:
        raise ProfileError("STRUCTURE_LIMIT")
    return Inventory("html.inventory.v0", False, tuple(parser.surfaces),
                     tuple(sorted(parser.blockers)))


def eml_inventory(raw: bytes) -> Inventory:
    if len(raw) > MAX_BYTES:
        raise ProfileError("SIZE_LIMIT")
    try:
        mail = BytesParser(policy=policy.default).parsebytes(raw)
    except (ValueError, RecursionError) as exc:
        raise ProfileError("EML_MALFORMED_OR_DEEP") from exc
    surfaces = []
    stack = [("mail", mail, 0)]
    blockers = {"NO_EML_EXPORT_PROFILE"}
    while stack:
        path, part, depth = stack.pop()
        if depth > 16 or len(surfaces) > 128:
            raise ProfileError("STRUCTURE_LIMIT")
        if part.defects:
            blockers.add("EML_DEFECT")
        for index, _ in enumerate(part.items()):
            surfaces.append(Surface(f"{path}/header:{index}", "header", "parsed"))
        if part.is_multipart():
            blockers.add("EML_MULTIPART")
            for index, child in reversed(list(enumerate(part.iter_parts()))):
                stack.append((f"{path}/part:{index}", child, depth + 1))
        else:
            if part.get_filename() or part.get_content_disposition() == "attachment":
                blockers.add("EML_ATTACHMENT")
                state = "opaque"
            else:
                state = "parsed" if part.get_content_type() == "text/plain" else "opaque"
            if state == "opaque":
                blockers.add("EML_OPAQUE_PART")
            # A text/plain payload still needs strict codec/transfer decoding.
            if state == "parsed":
                try:
                    codec = part.get_content_charset() or "us-ascii"
                    payload = part.get_payload(decode=True)
                    if payload is None:
                        raise ValueError("no decoded payload")
                    payload.decode(codec, errors="strict")
                except (LookupError, UnicodeError, ValueError):
                    blockers.add("EML_UNDECODABLE_TEXT")
                    state = "opaque"
            surfaces.append(Surface(f"{path}/body", part.get_content_type(), state))
    return Inventory("eml.inventory.v0", False, tuple(surfaces), tuple(sorted(blockers)))


def zip_inventory(raw: bytes) -> Inventory:
    if len(raw) > MAX_BYTES:
        raise ProfileError("SIZE_LIMIT")
    surfaces = []
    blockers = {"NO_ZIP_EXPORT_PROFILE"}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > MAX_ZIP_MEMBERS:
                raise ProfileError("ZIP_MEMBER_LIMIT")
            names = set()
            total = 0
            for index, item in enumerate(members):
                name = item.filename
                parts = name.rstrip("/").split("/")
                if (not name or name.startswith("/") or "\\" in name or ":" in name or
                    any(part in {"", ".", ".."} or part.endswith((".", " ")) for part in parts)):
                    raise ProfileError("ZIP_UNSAFE_PATH")
                folded = name.casefold()
                if folded in names:
                    raise ProfileError("ZIP_DUPLICATE_PATH")
                names.add(folded)
                if item.flag_bits & 1:
                    raise ProfileError("ZIP_ENCRYPTED")
                if stat.S_ISLNK(item.external_attr >> 16):
                    raise ProfileError("ZIP_SYMLINK")
                if item.file_size > MAX_ZIP_EXPANDED or total + item.file_size > MAX_ZIP_EXPANDED:
                    raise ProfileError("ZIP_EXPANSION_LIMIT")
                if item.file_size > 100 * max(1, item.compress_size):
                    raise ProfileError("ZIP_RATIO_LIMIT")
                total += item.file_size
                if not item.is_dir():
                    with archive.open(item) as stream:
                        decoded = stream.read(item.file_size + 1)
                    if len(decoded) != item.file_size:
                        raise ProfileError("ZIP_SIZE_MISMATCH")
                    blockers.add("ZIP_MEMBER_CONTENT_UNINSPECTED")
                    if PurePosixPath(name).suffix.lower() in {".zip", ".docx", ".xlsx", ".pptx", ".eml"}:
                        blockers.add("ZIP_NESTED_CONTAINER")
                surfaces.append(Surface(f"member:{index}", "directory" if item.is_dir() else "file", "opaque"))
    except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError) as exc:
        raise ProfileError("ZIP_UNREADABLE") from exc
    return Inventory("zip.inventory.v0", False, tuple(surfaces), tuple(sorted(blockers)))

