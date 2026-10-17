"""Bounded in-memory DOCX structural inspection and supported Word text projection.

The returned detail contains source paths, targets and potentially sensitive
text. Keep it in a per-job memory scope; never log or serialize it by default.
No export is performed here, and eligibility is not output verification.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from io import BytesIO
import hashlib
import posixpath
import re
import stat
import struct
import unicodedata
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile
import zlib

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_PART = 8 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_XML = 2 * 1024 * 1024
MAX_XML_ELEMENTS = 100_000
MAX_XML_DEPTH = 256
MAX_ENTRIES = 2_000
MAX_RELATIONSHIPS = 10_000
MAX_RATIO = 200

CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships/"
MS_REL = "http://schemas.microsoft.com/office/2007/relationships/"
MAIN_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"

KNOWN_REL = {
    OFFICE_REL + name: name for name in (
        "officeDocument", "styles", "settings", "webSettings", "fontTable",
        "theme", "numbering", "header", "footer", "comments", "footnotes",
        "endnotes", "image", "hyperlink", "extended-properties", "custom-properties",
        "customXml", "customXmlProps", "oleObject", "package", "diagramData",
        "chart", "glossaryDocument", "people", "commentsExtended",
    )
}
KNOWN_REL.update({
    PKG_REL + "metadata/core-properties": "core-properties",
    PKG_REL + "metadata/thumbnail": "thumbnail",
    MS_REL + "stylesWithEffects": "stylesWithEffects",
})


class InventoryError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _reject_xml_features(raw: bytes) -> ET.Element:
    # ElementTree does not fetch remote entities, but expansion and DTD are
    # outside this prototype. Block them before parsing, including UTF-16 XML.
    if len(raw) > MAX_XML:
        raise InventoryError("XML_LIMIT_EXCEEDED")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw:
        raise InventoryError("XML_ENCODING_UNSUPPORTED")
    if re.search(rb"<!\s*(DOCTYPE|ENTITY)\b", raw, flags=re.I):
        raise InventoryError("XML_DTD_UNSUPPORTED")
    try:
        root = ET.fromstring(raw)
        stack = [(root, 1)]
        count = 0
        while stack:
            node, depth = stack.pop()
            count += 1
            if count > MAX_XML_ELEMENTS or depth > MAX_XML_DEPTH:
                raise InventoryError("XML_LIMIT_EXCEEDED")
            stack.extend((child, depth + 1) for child in node)
        return root
    except ET.ParseError as exc:
        raise InventoryError("XML_MALFORMED") from exc


def _safe_name(name: str) -> str:
    if not name or name.startswith(("/", "\\")) or "\\" in name or ":" in name:
        raise InventoryError("ZIP_UNSAFE_NAME")
    if any(part in ("", ".", "..") for part in name.rstrip("/").split("/")):
        raise InventoryError("ZIP_UNSAFE_NAME")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise InventoryError("ZIP_UNSAFE_NAME")
    return unicodedata.normalize("NFC", name.rstrip("/")).casefold()


def _role(name: str) -> str:
    if name == "[Content_Types].xml":
        return "content_types"
    if name == "_rels/.rels" or re.fullmatch(r"(?:[^/]+/)+_rels/[^/]+\.rels", name):
        return "relationships"
    if name == "word/document.xml":
        return "body"
    if re.fullmatch(r"word/header\d+\.xml", name):
        return "header"
    if re.fullmatch(r"word/footer\d+\.xml", name):
        return "footer"
    if name == "word/comments.xml":
        return "comments"
    if re.fullmatch(r"word/comments(?:Extended|Ids|Extensible)\.xml", name):
        return "ancillary_xml"
    if name in ("word/footnotes.xml", "word/endnotes.xml"):
        return "notes"
    if name in ("docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"):
        return "properties"
    if name.startswith("word/embeddings/"):
        return "embedded_opaque"
    if name.startswith("word/media/") or name.startswith("docProps/thumbnail."):
        return "media_opaque"
    if name.startswith("customXml/"):
        return "custom_xml_opaque"
    if name.startswith("_xmlsignatures/"):
        return "signature_opaque"
    if name in (
        "word/styles.xml", "word/stylesWithEffects.xml", "word/settings.xml",
        "word/webSettings.xml", "word/fontTable.xml", "word/numbering.xml",
    ) or name.startswith("word/theme/"):
        return "ancillary_xml"
    return "unknown"


def _rel_source(name: str) -> str:
    if name == "_rels/.rels":
        return ""
    directory, base = name.rsplit("/_rels/", 1)
    return f"{directory}/{base[:-5]}"  # remove .rels


def _resolve(source: str, target: str) -> str:
    parsed = urlsplit(target)
    if (not target or parsed.scheme or parsed.netloc or parsed.query or parsed.fragment
            or target.startswith("/") or "\\" in target or "%" in target):
        raise InventoryError("REL_UNSAFE_TARGET")
    result = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
    if result == ".." or result.startswith("../") or result in (".", ""):
        raise InventoryError("REL_UNSAFE_TARGET")
    return result


def _read_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    result = bytearray()
    try:
        with zf.open(info) as stream:
            while chunk := stream.read(64 * 1024):
                result.extend(chunk)
                if len(result) > MAX_PART or len(result) > info.file_size:
                    raise InventoryError("ZIP_LIMIT_EXCEEDED")
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, EOFError) as exc:
        raise InventoryError("ZIP_READ_FAILED") from exc
    if len(result) != info.file_size:
        raise InventoryError("ZIP_SIZE_MISMATCH")
    return bytes(result)



def _content_types(raw: bytes) -> tuple[dict[str, str], dict[str, str]]:
    root = _reject_xml_features(raw)
    if root.tag != f"{{{CT_NS}}}Types":
        raise InventoryError("CONTENT_TYPES_INVALID")
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    for item in root:
        if item.tag == f"{{{CT_NS}}}Default":
            key, value = item.get("Extension"), item.get("ContentType")
            if not key or not value or key.casefold() in defaults:
                raise InventoryError("CONTENT_TYPES_INVALID")
            defaults[key.casefold()] = value
        elif item.tag == f"{{{CT_NS}}}Override":
            key, value = item.get("PartName"), item.get("ContentType")
            if not key or not key.startswith("/") or not value or key[1:] in overrides:
                raise InventoryError("CONTENT_TYPES_INVALID")
            overrides[key[1:]] = value
        else:
            raise InventoryError("CONTENT_TYPES_INVALID")
    return defaults, overrides



class DocxInspectionError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DocxPart:
    path: str
    ordinal: int
    role: str
    size: int
    sha256: str | None
    coverage: str
    block_code: str | None


@dataclass(frozen=True)
class DocxRelationship:
    source_path: str
    target_path: str | None
    external_target: str | None
    kind: str
    block_code: str | None


@dataclass(frozen=True)
class DocxBlocker:
    code: str
    part_path: str | None


@dataclass(frozen=True)
class TextSegment:
    logical_start: int
    logical_end: int
    node_index: int
    node_start: int
    node_end: int
    part: str = "word/document.xml"


@dataclass(frozen=True)
class DocxTextPart:
    path: str
    text: str = field(repr=False)
    logical_start: int
    segments: tuple[TextSegment, ...]

    def map_span(self, start: int, end: int) -> tuple[TextSegment, ...]:
        if not (0 <= start < end <= len(self.text)):
            raise DocxInspectionError("RANGE_INVALID")
        mapped: list[TextSegment] = []
        for segment in self.segments:
            left = max(start, segment.logical_start)
            right = min(end, segment.logical_end)
            if left < right:
                mapped.append(TextSegment(
                    left, right, segment.node_index,
                    segment.node_start + left - segment.logical_start,
                    segment.node_start + right - segment.logical_start,
                    segment.part,
                ))
        if sum(item.logical_end - item.logical_start for item in mapped) != end - start:
            raise DocxInspectionError("RANGE_SYNTHETIC_GAP")
        return tuple(mapped)


@dataclass(frozen=True)
class DocxInspection:
    source_sha256: str
    parts: tuple[DocxPart, ...]
    relationships: tuple[DocxRelationship, ...]
    blockers: tuple[DocxBlocker, ...]
    text: str | None = field(repr=False)
    segments: tuple[TextSegment, ...]
    text_parts: tuple[DocxTextPart, ...]
    eligible_for_text_export: bool

    def map_span(self, start: int, end: int) -> tuple[TextSegment, ...]:
        if self.text is None or not (0 <= start < end <= len(self.text)):
            raise DocxInspectionError("RANGE_INVALID")
        mapped: list[TextSegment] = []
        for segment in self.segments:
            left, right = max(start, segment.logical_start), min(end, segment.logical_end)
            if left < right:
                mapped.append(TextSegment(
                    left, right, segment.node_index,
                    segment.node_start + left - segment.logical_start,
                    segment.node_start + right - segment.logical_start,
                    segment.part,
                ))
        if sum(item.logical_end - item.logical_start for item in mapped) != end - start:
            raise DocxInspectionError("RANGE_SYNTHETIC_GAP")
        return tuple(mapped)


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_MINIMAL_PARTS = frozenset(("[Content_Types].xml", "_rels/.rels", "word/document.xml"))


def _zip_layout_block(raw: bytes, infos: list[zipfile.ZipInfo]) -> str | None:
    """Require every byte of a narrow export candidate to belong to ZIP records.

    zipfile accepts prepended/appended bytes and data descriptors. Such bytes
    could retain source content outside the three OPC parts, so this E profile
    accepts only a contiguous, single-disk, non-ZIP64 archive with ordinary
    local headers, central records and an un-commented EOCD.
    """
    if len(raw) < 22 or raw[-22:-18] != b"PK\x05\x06":
        return "ZIP_LAYOUT_UNINSPECTED"
    try:
        (_, disk, cd_disk, on_disk, total, cd_size, cd_offset,
         comment_len) = struct.unpack_from("<4s4H2IH", raw, len(raw) - 22)
        if (disk or cd_disk or on_disk != total or total != len(infos)
                or total == 0xffff or cd_size == 0xffffffff
                or cd_offset == 0xffffffff or comment_len
                or cd_offset + cd_size != len(raw) - 22):
            return "ZIP_LAYOUT_UNINSPECTED"
        cursor = cd_offset
        local_ranges: list[tuple[int, int]] = []
        expanded_total = 0
        for info in infos:
            if cursor + 46 > cd_offset + cd_size or raw[cursor:cursor + 4] != b"PK\x01\x02":
                return "ZIP_LAYOUT_UNINSPECTED"
            flag, method = struct.unpack_from("<HH", raw, cursor + 8)
            crc, compressed, expanded = struct.unpack_from("<III", raw, cursor + 16)
            name_len, extra_len, entry_comment, entry_disk = struct.unpack_from("<4H", raw, cursor + 28)
            local_offset = struct.unpack_from("<I", raw, cursor + 42)[0]
            end = cursor + 46 + name_len + extra_len + entry_comment
            if (end > cd_offset + cd_size or extra_len or entry_comment or entry_disk
                    # The only accepted part names are ASCII, and the strict
                    # DOCX subset uses ordinary ZIP flags. Reject all bit flags
                    # so encryption, descriptors, patched headers, and obscure
                    # compression options cannot expand this profile silently.
                    or flag & ~(0x800 | 0x8) or compressed == 0xffffffff
                    or expanded == 0xffffffff or local_offset == 0xffffffff
                    or flag != info.flag_bits or method != info.compress_type
                    or crc != info.CRC or compressed != info.compress_size
                    or expanded != info.file_size or local_offset != info.header_offset):
                return "ZIP_LAYOUT_UNINSPECTED"
            central_name = raw[cursor + 46:cursor + 46 + name_len]
            try:
                decoded_name = info.filename.encode("utf-8" if flag & 0x800 else "ascii")
            except UnicodeEncodeError:
                return "ZIP_LAYOUT_UNINSPECTED"
            if b"\x00" in central_name or central_name != decoded_name:
                # ZipInfo truncates names at NUL. Compare the raw directory
                # bytes to the complete decoded name before using it as a key.
                return "ZIP_LAYOUT_UNINSPECTED"
            expanded_total += expanded
            if (expanded > MAX_PART or expanded_total > MAX_TOTAL
                    or (expanded > 64 * 1024
                        and expanded > max(1, compressed) * MAX_RATIO)):
                # Enforce the same expansion limits before this independent
                # DEFLATE pass; the main inventory checks these again after.
                return "ZIP_LAYOUT_UNINSPECTED"
            if local_offset + 30 > cd_offset or raw[local_offset:local_offset + 4] != b"PK\x03\x04":
                return "ZIP_LAYOUT_UNINSPECTED"
            local_flag, local_method = struct.unpack_from("<HH", raw, local_offset + 6)
            local_crc, local_compressed, local_expanded = struct.unpack_from("<III", raw, local_offset + 14)
            local_name_len, local_extra_len = struct.unpack_from("<HH", raw, local_offset + 26)
            data_start = local_offset + 30 + local_name_len + local_extra_len
            data_end = data_start + compressed
            descriptor = bool(flag & 0x8)
            if (local_flag != flag or local_method != method
                    or (not descriptor and (local_crc != crc or local_compressed != compressed or local_expanded != expanded))
                    or (descriptor and (local_crc not in (0, crc) or local_compressed not in (0, compressed) or local_expanded not in (0, expanded)))
                    or local_extra_len or local_name_len != name_len
                    or raw[local_offset + 30:local_offset + 30 + name_len] != central_name
                    or data_end > cd_offset):
                return "ZIP_LAYOUT_UNINSPECTED"
            # zipfile's Deflate reader accepts trailing bytes after the end of
            # the DEFLATE stream. Those bytes are part of the ZIP entry but are
            # invisible to the XML parser, so independently require that the
            # compressed payload is consumed exactly and yields the declared
            # size and CRC. Bound expansion before asking zlib to decode it.
            if method == zipfile.ZIP_DEFLATED:
                if expanded > MAX_PART:
                    return "ZIP_LAYOUT_UNINSPECTED"
                inflater = zlib.decompressobj(-15)
                decoded = inflater.decompress(raw[data_start:data_end], expanded + 1)
                if (len(decoded) != expanded or not inflater.eof
                        or inflater.unused_data or inflater.unconsumed_tail
                        or zlib.crc32(decoded) & 0xffffffff != crc):
                    return "ZIP_LAYOUT_UNINSPECTED"
            elif method == zipfile.ZIP_STORED:
                if compressed != expanded or zlib.crc32(raw[data_start:data_end]) & 0xffffffff != crc:
                    return "ZIP_LAYOUT_UNINSPECTED"
            else:
                return "ZIP_LAYOUT_UNINSPECTED"
            record_end = data_end
            if descriptor:
                if raw[record_end:record_end + 4] == b"PK\x07\x08":
                    record_end += 4
                if record_end + 12 > cd_offset or struct.unpack_from("<III", raw, record_end) != (crc, compressed, expanded):
                    return "ZIP_LAYOUT_UNINSPECTED"
                record_end += 12
            local_ranges.append((local_offset, record_end))
            cursor = end
        if cursor != cd_offset + cd_size:
            return "ZIP_LAYOUT_UNINSPECTED"
        local_cursor = 0
        for start, end in sorted(local_ranges):
            if start != local_cursor:
                return "ZIP_LAYOUT_UNINSPECTED"
            local_cursor = end
        if local_cursor != cd_offset:
            return "ZIP_LAYOUT_UNINSPECTED"
    except (struct.error, ValueError, zlib.error):
        return "ZIP_LAYOUT_UNINSPECTED"
    return None


def _strict_xml(raw: bytes) -> ET.Element:
    remaining = re.sub(rb"^<\?xml\s[^?]*\?>", b"", raw, count=1, flags=re.I)
    if b"<!" in remaining or b"<?" in remaining:
        raise DocxInspectionError("XML_MARKUP_UNSUPPORTED")
    try:
        return _reject_xml_features(raw)
    except InventoryError as exc:
        raise DocxInspectionError(exc.code) from exc


def _strict_minimal_text(raw_parts: dict[str, bytes]) -> tuple[str, tuple[TextSegment, ...]]:
    if set(raw_parts) != _MINIMAL_PARTS:
        raise DocxInspectionError("PART_SET_UNSUPPORTED")
    types = _strict_xml(raw_parts["[Content_Types].xml"])
    if types.tag != f"{{{CT_NS}}}Types" or types.attrib or (types.text and types.text.strip()) or len(types) != 3:
        raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
    descriptors: list[tuple[str, str, str]] = []
    for item in types:
        if item.tag == f"{{{CT_NS}}}Default" and set(item.attrib) == {"Extension", "ContentType"}:
            descriptors.append(("default", item.attrib["Extension"], item.attrib["ContentType"]))
        elif item.tag == f"{{{CT_NS}}}Override" and set(item.attrib) == {"PartName", "ContentType"}:
            descriptors.append(("override", item.attrib["PartName"], item.attrib["ContentType"]))
        else:
            raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
        if list(item) or item.text or (item.tail and item.tail.strip()):
            raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
    if set(descriptors) != {
        ("default", "rels", "application/vnd.openxmlformats-package.relationships+xml"),
        ("default", "xml", "application/xml"),
        ("override", "/word/document.xml", MAIN_CT),
    }:
        raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
    rels = _strict_xml(raw_parts["_rels/.rels"])
    if rels.tag != f"{{{REL_NS}}}Relationships" or rels.attrib or (rels.text and rels.text.strip()) or len(rels) != 1:
        raise DocxInspectionError("RELATIONSHIPS_UNSUPPORTED")
    rel = rels[0]
    if (rel.tag != f"{{{REL_NS}}}Relationship" or
            set(rel.attrib) != {"Id", "Type", "Target"} or not rel.get("Id") or
            rel.get("Type") != OFFICE_REL + "officeDocument" or
            rel.get("Target") != "word/document.xml" or list(rel) or rel.text or
            (rel.tail and rel.tail.strip())):
        raise DocxInspectionError("RELATIONSHIPS_UNSUPPORTED")

    document = _strict_xml(raw_parts["word/document.xml"])
    if document.tag != f"{{{_W}}}document" or document.attrib or len(document) != 1 or (document.text and document.text.strip()):
        raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
    body = document[0]
    if body.tag != f"{{{_W}}}body" or body.attrib or not len(body) or (body.text and body.text.strip()):
        raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
    pieces: list[str] = []
    segments: list[TextSegment] = []
    cursor = 0
    node_index = 0
    for para_index, paragraph in enumerate(body):
        if (paragraph.tag != f"{{{_W}}}p" or paragraph.attrib or not len(paragraph) or
                (paragraph.text and paragraph.text.strip())):
            raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
        if para_index:
            pieces.append("\n")
            cursor += 1
        for run in paragraph:
            if run.tag != f"{{{_W}}}r" or run.attrib or not len(run) or (run.text and run.text.strip()):
                raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
            for text_node in run:
                if text_node.tag != f"{{{_W}}}t" or list(text_node) or text_node.attrib not in ({}, {_XML_SPACE: "preserve"}):
                    raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
                value = text_node.text or ""
                if not text_node.attrib and value != value.strip(" \t\n\r"):
                    raise DocxInspectionError("WHITESPACE_SEMANTICS_UNSUPPORTED")
                if "\n" in value or "\r" in value or any(ord(ch) < 32 and ch != "\t" for ch in value):
                    raise DocxInspectionError("TEXT_CONTROL_UNSUPPORTED")
                if value:
                    pieces.append(value)
                    segments.append(TextSegment(cursor, cursor + len(value), node_index, 0, len(value)))
                    cursor += len(value)
                node_index += 1
                if text_node.tail and text_node.tail.strip():
                    raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
            if run.tail and run.tail.strip():
                raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
        if paragraph.tail and paragraph.tail.strip():
            raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
    if body.tail and body.tail.strip():
        raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
    return "".join(pieces), tuple(segments)


_TEXT_ROLES = frozenset(("body", "header", "footer", "notes", "comments"))
_EXCLUDED_ROLES = frozenset(("properties", "ancillary_xml", "media_opaque"))


def _word_text_parts(raw_parts: dict[str, bytes]) -> tuple[DocxTextPart, ...]:
    """Project each supported Word text surface independently."""
    projected: list[DocxTextPart] = []
    paths = sorted((p for p in raw_parts if _role(p) in _TEXT_ROLES),
                   key=lambda p: (p != "word/document.xml", p))
    for path in paths:
        root = _reject_xml_features(raw_parts[path])
        expected = {"body": "document", "header": "hdr", "footer": "ftr",
                    "comments": "comments", "notes": path.rsplit("/", 1)[1][:-4]}[_role(path)]
        if root.tag != f"{{{_W}}}{expected}":
            raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
        if any(e.tag in {f"{{{_W}}}{n}" for n in (
            "ins", "del", "moveFrom", "moveTo", "delText", "altChunk", "object", "subDoc",
        )} for e in root.iter()):
            raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
        pieces: list[str] = []
        segments: list[TextSegment] = []
        cursor = 0
        node_index = 0
        paragraph_count = 0

        def visit(node: ET.Element) -> None:
            nonlocal cursor, node_index, paragraph_count
            if node.tag == f"{{{_W}}}p":
                if paragraph_count:
                    pieces.append("\n")
                    cursor += 1
                paragraph_count += 1
            if node.tag == f"{{{_W}}}t":
                value = node.text or ""
                if (list(node) or node.attrib not in ({}, {_XML_SPACE: "preserve"}) or
                        any(ord(c) < 32 and c not in "\t\n" for c in value)):
                    raise DocxInspectionError("TEXT_CONTROL_UNSUPPORTED")
                if value:
                    pieces.append(value)
                    segments.append(TextSegment(cursor, cursor + len(value), node_index, 0, len(value), path))
                    cursor += len(value)
                node_index += 1
            elif node.tag in (f"{{{_W}}}tab",):
                pieces.append("\t")
                cursor += 1
            elif node.tag in (f"{{{_W}}}br", f"{{{_W}}}cr"):
                pieces.append("\n")
                cursor += 1
            else:
                for child in node:
                    visit(child)

        visit(root)
        projected.append(DocxTextPart(path, "".join(pieces), 0, tuple(segments)))
    return tuple(projected)


def _combine_text_parts(
    parts: tuple[DocxTextPart, ...],
) -> tuple[str, tuple[TextSegment, ...], tuple[DocxTextPart, ...]]:
    """Join surfaces for the plain-text output while retaining part-local maps."""
    pieces: list[str] = []
    segments: list[TextSegment] = []
    combined_parts: list[DocxTextPart] = []
    cursor = 0
    for index, part in enumerate(parts):
        if index:
            pieces.append("\n")
            cursor += 1
        start = cursor
        pieces.append(part.text)
        for segment in part.segments:
            segments.append(TextSegment(
                segment.logical_start + start, segment.logical_end + start,
                segment.node_index, segment.node_start, segment.node_end, segment.part,
            ))
        combined_parts.append(DocxTextPart(part.path, part.text, start, part.segments))
        cursor += len(part.text)
    return "".join(pieces), tuple(segments), tuple(combined_parts)


def _word_text(raw_parts: dict[str, bytes]) -> tuple[str, tuple[TextSegment, ...]]:
    """Text-only projection: formatting/metadata/media never enter this stream."""
    text, segments, _ = _combine_text_parts(_word_text_parts(raw_parts))
    return text, segments


def _verify_word_text(raw_parts: dict[str, bytes]) -> tuple[str, tuple[TextSegment, ...]]:
    """Independent event traversal; does not reuse the extractor or its ranges."""
    output_parts: list[tuple[str, str, tuple[TextSegment, ...]]] = []
    paths = sorted((p for p in raw_parts if _role(p) in _TEXT_ROLES),
                   key=lambda p: (p != "word/document.xml", p))
    for path in paths:
        _reject_xml_features(raw_parts[path])
        part_output: list[str] = []
        part_ranges: list[TextSegment] = []
        position = 0
        node_index = 0
        paragraphs = 0
        for event, node in ET.iterparse(BytesIO(raw_parts[path]), events=("start", "end")):
            if event == "start" and node.tag == f"{{{_W}}}p":
                if paragraphs:
                    part_output.append("\n")
                    position += 1
                paragraphs += 1
            if event != "end":
                continue
            if node.tag == f"{{{_W}}}t":
                value = node.text or ""
                if value:
                    part_ranges.append(TextSegment(
                        position, position + len(value), node_index, 0, len(value), path,
                    ))
                    part_output.append(value)
                    position += len(value)
                node_index += 1
            elif node.tag == f"{{{_W}}}tab":
                part_output.append("\t")
                position += 1
            elif node.tag in (f"{{{_W}}}br", f"{{{_W}}}cr"):
                part_output.append("\n")
                position += 1
        value = "".join(part_output)
        output_parts.append((path, value, tuple(part_ranges)))
    output = ""
    shifted: list[TextSegment] = []
    cursor = 0
    for index, (path, value, part_ranges) in enumerate(output_parts):
        if index:
            output += "\n"
            cursor += 1
        shifted.extend(TextSegment(
            segment.logical_start + cursor, segment.logical_end + cursor,
            segment.node_index, segment.node_start, segment.node_end, segment.part,
        ) for segment in part_ranges)
        output += value
        cursor += len(value)
    return output, tuple(shifted)


def verify_minimal_text_projection(raw: bytes) -> tuple[str, tuple[TextSegment, ...]]:
    """Reopen a DOCX and independently rebuild the supported text projection.

    This traversal does not reuse the inspection's text or ranges. It
    independently counts text nodes and paragraph separators in each supported
    part. The strict three-part grammar remains an optimization for the minimal
    fixture; expanded documents use the general Word-part event traversal.
    """
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = [item.filename for item in infos]
            if _zip_layout_block(raw, infos):
                raise DocxInspectionError("ZIP_LAYOUT_UNINSPECTED")
            if len(names) != len(set(names)):
                raise DocxInspectionError("ZIP_DUPLICATE_NAME")
            raw_parts = {item.filename: _read_bounded(archive, item) for item in infos}

        if set(raw_parts) != _MINIMAL_PARTS:
            return _verify_word_text(raw_parts)
        # Standard Word grammar is wider than the original tiny fixture.
        try:
            _strict_minimal_text(raw_parts)
        except DocxInspectionError:
            return _verify_word_text(raw_parts)

        types = _strict_xml(raw_parts["[Content_Types].xml"])
        expected_types = {
            ("default", "rels", "application/vnd.openxmlformats-package.relationships+xml"),
            ("default", "xml", "application/xml"),
            ("override", "/word/document.xml", MAIN_CT),
        }
        if (types.tag != f"{{{CT_NS}}}Types" or types.attrib or
                (types.text and types.text.strip()) or len(types) != 3):
            raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
        descriptors: set[tuple[str, str, str]] = set()
        for item in types:
            if item.tag == f"{{{CT_NS}}}Default" and set(item.attrib) == {"Extension", "ContentType"}:
                descriptors.add(("default", item.attrib["Extension"], item.attrib["ContentType"]))
            elif item.tag == f"{{{CT_NS}}}Override" and set(item.attrib) == {"PartName", "ContentType"}:
                descriptors.add(("override", item.attrib["PartName"], item.attrib["ContentType"]))
            else:
                raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
            if list(item) or item.text or (item.tail and item.tail.strip()):
                raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")
        if descriptors != expected_types:
            raise DocxInspectionError("CONTENT_TYPES_UNSUPPORTED")

        rels = _strict_xml(raw_parts["_rels/.rels"])
        if (rels.tag != f"{{{REL_NS}}}Relationships" or rels.attrib or
                (rels.text and rels.text.strip()) or len(rels) != 1):
            raise DocxInspectionError("RELATIONSHIPS_UNSUPPORTED")
        relation = rels[0]
        if (relation.tag != f"{{{REL_NS}}}Relationship" or
                set(relation.attrib) != {"Id", "Type", "Target"} or
                not relation.get("Id") or relation.get("Type") != OFFICE_REL + "officeDocument" or
                relation.get("Target") != "word/document.xml" or list(relation) or
                relation.text or (relation.tail and relation.tail.strip())):
            raise DocxInspectionError("RELATIONSHIPS_UNSUPPORTED")

        document = _strict_xml(raw_parts["word/document.xml"])
        if (document.tag != f"{{{_W}}}document" or document.attrib or len(document) != 1 or
                (document.text and document.text.strip())):
            raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
        body = document[0]
        if (body.tag != f"{{{_W}}}body" or body.attrib or not len(body) or
                (body.text and body.text.strip())):
            raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")

        pieces: list[str] = []
        segments: list[TextSegment] = []
        cursor = 0
        node_index = 0
        for paragraph_index, paragraph in enumerate(body):
            if (paragraph.tag != f"{{{_W}}}p" or paragraph.attrib or not len(paragraph) or
                    (paragraph.text and paragraph.text.strip())):
                raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
            if paragraph_index:
                pieces.append("\n")
                cursor += 1
            for run in paragraph:
                if (run.tag != f"{{{_W}}}r" or run.attrib or not len(run) or
                        (run.text and run.text.strip())):
                    raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
                for text_node in run:
                    if (text_node.tag != f"{{{_W}}}t" or list(text_node) or
                            text_node.attrib not in ({}, {_XML_SPACE: "preserve"})):
                        raise DocxInspectionError("DOCUMENT_GRAMMAR_UNSUPPORTED")
                    value = text_node.text or ""
                    if not text_node.attrib and value != value.strip(" \t\n\r"):
                        raise DocxInspectionError("WHITESPACE_SEMANTICS_UNSUPPORTED")
                    if "\n" in value or "\r" in value or any(ord(ch) < 32 and ch != "\t" for ch in value):
                        raise DocxInspectionError("TEXT_CONTROL_UNSUPPORTED")
                    if value:
                        pieces.append(value)
                        segments.append(TextSegment(cursor, cursor + len(value), node_index, 0, len(value)))
                        cursor += len(value)
                    node_index += 1
                    if text_node.tail and text_node.tail.strip():
                        raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
                if run.tail and run.tail.strip():
                    raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
            if paragraph.tail and paragraph.tail.strip():
                raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
        if body.tail and body.tail.strip():
            raise DocxInspectionError("DOCUMENT_MIXED_CONTENT")
        return "".join(pieces), tuple(segments)
    except DocxInspectionError:
        raise
    except InventoryError as exc:
        raise DocxInspectionError(exc.code) from exc
    except (OSError, ValueError, EOFError, zipfile.BadZipFile, KeyError,
            zipfile.LargeZipFile) as exc:
        raise DocxInspectionError("TEXT_PROJECTION_VERIFY_FAILED") from exc


def inspect_docx(raw: bytes) -> DocxInspection:
    """Inventory every ZIP entry and OPC relationship, then project supported Word text parts.

    `eligible_for_text_export` is a decision input. It never means an output
    exists, was reopened, or was checked for residual sensitive content.
    """
    if not isinstance(raw, bytes) or len(raw) > MAX_ARCHIVE:
        raise DocxInspectionError("SOURCE_LIMIT_EXCEEDED")
    if not raw.startswith(b"PK\x03\x04"):
        raise DocxInspectionError("ZIP_SIGNATURE_INVALID")
    parts: list[DocxPart] = []
    relations: list[DocxRelationship] = []
    blockers: list[DocxBlocker] = []
    raw_parts: dict[str, bytes] = {}
    seen_names: set[str] = set()

    def block(code: str, path: str | None = None) -> None:
        blocker = DocxBlocker(code, path)
        if blocker not in blockers:
            blockers.append(blocker)

    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_ENTRIES:
                raise DocxInspectionError("ZIP_LIMIT_EXCEEDED")
            layout_block = _zip_layout_block(raw, infos)
            if layout_block:
                block(layout_block)
            if archive.comment:
                block("ZIP_COMMENT_UNREVIEWED")
            declared_total = 0
            for ordinal, info in enumerate(infos):
                path = info.filename
                part_block: str | None = None
                try:
                    key = _safe_name(path)
                    if key in seen_names:
                        part_block = "ZIP_DUPLICATE_NAME"
                    seen_names.add(key)
                except InventoryError as exc:
                    part_block = exc.code
                if info.is_dir():
                    part_block = part_block or "ZIP_DIRECTORY_ENTRY_UNSUPPORTED"
                if info.flag_bits & 1:
                    part_block = part_block or "ZIP_ENCRYPTED"
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    part_block = part_block or "ZIP_COMPRESSION_UNSUPPORTED"
                if info.create_system == 3 and stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK:
                    part_block = part_block or "ZIP_SYMLINK"
                if info.extra:
                    part_block = part_block or "ZIP_EXTRA_UNREVIEWED"
                declared_total += info.file_size
                if (info.file_size > MAX_PART or declared_total > MAX_TOTAL or
                        (info.file_size > 64 * 1024 and info.file_size > max(1, info.compress_size) * MAX_RATIO)):
                    raise DocxInspectionError("ZIP_LIMIT_EXCEEDED")
                content = None
                if not info.is_dir() and not (info.flag_bits & 1) and info.compress_type in (
                    zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED
                ):
                    try:
                        content = _read_bounded(archive, info)
                    except InventoryError as exc:
                        raise DocxInspectionError(exc.code) from exc
                    if path not in raw_parts:
                        raw_parts[path] = content
                role = _role(path)
                if role in ("unknown", "embedded_opaque", "custom_xml_opaque", "signature_opaque"):
                    part_block = part_block or "PART_" + role.upper()
                parts.append(DocxPart(path, ordinal, role, info.file_size,
                                      hashlib.sha256(content).hexdigest() if content is not None else None,
                                      "inventory_only" if content is not None else "unreadable", part_block))
                if part_block:
                    block(part_block, path)

        if "[Content_Types].xml" not in raw_parts or "_rels/.rels" not in raw_parts:
            raise DocxInspectionError("OPC_REQUIRED_PART_MISSING")
        try:
            defaults, overrides = _content_types(raw_parts["[Content_Types].xml"])
        except InventoryError as exc:
            raise DocxInspectionError(exc.code) from exc
        if overrides.get("word/document.xml") != MAIN_CT:
            block("DOCX_MAIN_TYPE_UNSUPPORTED", "word/document.xml")

        graph: dict[str, set[str]] = {}
        for part in parts:
            path = part.path
            content = raw_parts.get(path)
            if content is None:
                continue
            if part.role not in ("content_types", "relationships"):
                ctype = overrides.get(path, defaults.get(path.rsplit(".", 1)[-1].casefold()))
                if not ctype:
                    block("CONTENT_TYPE_MISSING", path)
                elif "macroenabled" in ctype.casefold() or "vba" in ctype.casefold():
                    block("ACTIVE_CONTENT", path)
                if path.lower().endswith(".xml"):
                    try:
                        node = _reject_xml_features(content)
                    except InventoryError as exc:
                        raise DocxInspectionError(exc.code) from exc
                    if part.role == "body" and any(
                        element.tag.rsplit("}", 1)[-1] in {"ins", "del", "moveFrom", "moveTo", "delText"}
                        for element in node.iter()
                    ):
                        block("TRACKED_REVISIONS", path)
            if part.role != "relationships":
                continue
            try:
                source = _rel_source(path)
                node = _reject_xml_features(content)
            except InventoryError as exc:
                raise DocxInspectionError(exc.code) from exc
            if node.tag != f"{{{REL_NS}}}Relationships":
                raise DocxInspectionError("REL_XML_INVALID")
            if source and source not in raw_parts:
                block("REL_SOURCE_MISSING", path)
            ids: set[str] = set()
            for item in node:
                if item.tag != f"{{{REL_NS}}}Relationship":
                    raise DocxInspectionError("REL_XML_INVALID")
                rel_id, typ, target = item.get("Id"), item.get("Type"), item.get("Target")
                mode = item.get("TargetMode", "Internal")
                if not rel_id or not typ or not target or rel_id in ids or mode not in ("Internal", "External"):
                    raise DocxInspectionError("REL_XML_INVALID")
                ids.add(rel_id)
                if len(relations) >= MAX_RELATIONSHIPS:
                    raise DocxInspectionError("REL_LIMIT_EXCEEDED")
                kind = KNOWN_REL.get(typ, "unknown")
                rel_block: str | None = None
                target_path: str | None = None
                external_target: str | None = None
                if mode == "External":
                    external_target = target
                    if kind not in ("hyperlink", "image"):
                        rel_block = "REL_EXTERNAL"
                else:
                    try:
                        target_path = _resolve(source, target)
                    except InventoryError:
                        rel_block = "REL_UNSAFE_TARGET"
                    if target_path and target_path not in raw_parts:
                        rel_block = rel_block or "REL_TARGET_MISSING"
                    if target_path and target_path in raw_parts:
                        graph.setdefault(source, set()).add(target_path)
                if kind == "unknown":
                    rel_block = rel_block or "REL_TYPE_UNKNOWN"
                if kind in ("customXml", "customXmlProps", "oleObject", "package"):
                    rel_block = rel_block or "REL_OPAQUE_OR_ACTIVE"
                relations.append(DocxRelationship(source, target_path, external_target, kind, rel_block))
                if rel_block:
                    block(rel_block, path)
        if "word/document.xml" not in graph.get("", set()):
            block("DOCX_MAIN_UNLINKED")
        reachable = {""}
        queue = deque([""])
        while queue:
            for target in graph.get(queue.popleft(), set()):
                if target not in reachable:
                    reachable.add(target)
                    queue.append(target)
        for part in parts:
            if part.role not in ("content_types", "relationships") and part.role not in _EXCLUDED_ROLES and part.path not in reachable:
                block("PART_UNREACHABLE", part.path)

        text: str | None = None
        segments: tuple[TextSegment, ...] = ()
        text_parts: tuple[DocxTextPart, ...] = ()
        try:
            if set(raw_parts) == _MINIMAL_PARTS and len(parts) == 3:
                try:
                    text, segments = _strict_minimal_text(raw_parts)
                    _, _, text_parts = _combine_text_parts((DocxTextPart(
                        "word/document.xml", text, 0, segments,
                    ),))
                except DocxInspectionError:
                    text, segments, text_parts = _combine_text_parts(_word_text_parts(raw_parts))
            else:
                text, segments, text_parts = _combine_text_parts(_word_text_parts(raw_parts))
        except (DocxInspectionError, InventoryError) as exc:
            block(exc.code, "word/document.xml")
        if text is not None:
            parts = [DocxPart(p.path, p.ordinal, p.role, p.size, p.sha256,
                              ("strict_text" if p.role in _TEXT_ROLES else
                               "excluded_by_policy" if p.role in _EXCLUDED_ROLES else "structural"), p.block_code)
                     for p in parts]
        return DocxInspection(
            source_sha256=hashlib.sha256(raw).hexdigest(), parts=tuple(parts),
            relationships=tuple(relations), blockers=tuple(blockers),
            text=text, segments=segments, text_parts=text_parts,
            eligible_for_text_export=not blockers and text is not None,
        )
    except (OSError, ValueError, EOFError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise DocxInspectionError("ZIP_READ_FAILED") from exc
