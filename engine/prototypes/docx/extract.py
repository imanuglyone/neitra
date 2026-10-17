"""Deliberately tiny DOCX logical-text experiment, without an export operation.

This is NOT a supported or safe anonymization profile. It refuses everything
outside the three-part OPC package and document/body/paragraph/run/text grammar.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from io import BytesIO
from pathlib import Path
import re
from typing import Callable, Any
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from inventory import (
    CT_NS, MAIN_CT, MAX_ARCHIVE, MAX_XML, OFFICE_REL, REL_NS, InventoryError,
    _open_source, _read_bounded, _reject_xml_features, inventory,
)

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
ALLOWED_PARTS = frozenset(("[Content_Types].xml", "_rels/.rels", "word/document.xml"))
EXPORT_PLAN = {
    "target_format": "TXT_UTF8",
    "operation": "new_file_only_unimplemented",
    "losses": (
        "DOCX formatting and styles are discarded",
        "DOCX package structure and editability are discarded",
        "Paragraphs become LF characters with no source XML text node",
    ),
    "status": "hypothesis_not_verified_export",
}


class MinimalProfileError(Exception):
    def __init__(self, code: str, *, blockers: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.blockers = blockers


@dataclass(frozen=True)
class TextSegment:
    """Decoded Unicode codepoint interval of one source `w:t` XML text node."""

    logical_start: int
    logical_end: int
    node_index: int
    node_start: int
    node_end: int
    part: str = "word/document.xml"


@dataclass(frozen=True)
class Extracted:
    text: str = field(repr=False)
    source_sha256: str
    segments: tuple[TextSegment, ...]
    plan: dict[str, object]

    def map_span(self, start: int, end: int) -> tuple[TextSegment, ...]:
        """Map a half-open logical range into source nodes or refuse a gap."""
        if not (0 <= start < end <= len(self.text)):
            raise MinimalProfileError("RANGE_INVALID")
        mapped: list[TextSegment] = []
        for segment in self.segments:
            left = max(start, segment.logical_start)
            right = min(end, segment.logical_end)
            if left < right:
                mapped.append(TextSegment(
                    logical_start=left, logical_end=right,
                    node_index=segment.node_index,
                    node_start=segment.node_start + left - segment.logical_start,
                    node_end=segment.node_start + right - segment.logical_start,
                ))
        if sum(segment.logical_end - segment.logical_start for segment in mapped) != end - start:
            raise MinimalProfileError("RANGE_SYNTHETIC_GAP")
        return tuple(mapped)


def _no_attributes(element: ET.Element, tag: str) -> None:
    if element.tag != f"{{{WORD_NS}}}{tag}" or element.attrib:
        raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")


def _no_meaningful_tail(element: ET.Element) -> None:
    if element.tail and element.tail.strip():
        raise MinimalProfileError("DOCUMENT_MIXED_CONTENT")


def _strict_xml(raw: bytes) -> ET.Element:
    # ElementTree drops comments and processing instructions by default. This
    # narrow grammar must refuse them rather than silently dropping a surface.
    without_declaration = re.sub(rb"^<\?xml\s[^?]*\?>", b"", raw, count=1, flags=re.I)
    if b"<!" in without_declaration or b"<?" in without_declaration:
        raise MinimalProfileError("XML_MARKUP_UNSUPPORTED")
    try:
        return _reject_xml_features(raw)
    except InventoryError as exc:
        raise MinimalProfileError(exc.code) from exc


def _strict_package(parts: dict[str, bytes]) -> ET.Element:
    if set(parts) != ALLOWED_PARTS:
        raise MinimalProfileError("PART_SET_UNSUPPORTED")
    types = _strict_xml(parts["[Content_Types].xml"])
    if (types.tag != f"{{{CT_NS}}}Types" or types.attrib or len(types) != 3 or
            (types.text and types.text.strip())):
        raise MinimalProfileError("CONTENT_TYPES_UNSUPPORTED")
    seen: set[tuple[str, str, str]] = set()
    for element in types:
        if element.tag == f"{{{CT_NS}}}Default":
            if set(element.attrib) != {"Extension", "ContentType"} or list(element) or element.text:
                raise MinimalProfileError("CONTENT_TYPES_UNSUPPORTED")
            seen.add(("default", element.attrib["Extension"], element.attrib["ContentType"]))
        elif element.tag == f"{{{CT_NS}}}Override":
            if set(element.attrib) != {"PartName", "ContentType"} or list(element) or element.text:
                raise MinimalProfileError("CONTENT_TYPES_UNSUPPORTED")
            seen.add(("override", element.attrib["PartName"], element.attrib["ContentType"]))
        else:
            raise MinimalProfileError("CONTENT_TYPES_UNSUPPORTED")
        _no_meaningful_tail(element)
    if seen != {
        ("default", "rels", "application/vnd.openxmlformats-package.relationships+xml"),
        ("default", "xml", "application/xml"),
        ("override", "/word/document.xml", MAIN_CT),
    }:
        raise MinimalProfileError("CONTENT_TYPES_UNSUPPORTED")
    rels = _strict_xml(parts["_rels/.rels"])
    if (rels.tag != f"{{{REL_NS}}}Relationships" or rels.attrib or len(rels) != 1 or
            (rels.text and rels.text.strip())):
        raise MinimalProfileError("RELATIONSHIPS_UNSUPPORTED")
    rel = rels[0]
    if (rel.tag != f"{{{REL_NS}}}Relationship" or
            set(rel.attrib) != {"Id", "Type", "Target"} or not rel.get("Id") or
            rel.get("Type") != OFFICE_REL + "officeDocument" or
            rel.get("Target") != "word/document.xml" or list(rel) or rel.text):
        raise MinimalProfileError("RELATIONSHIPS_UNSUPPORTED")
    _no_meaningful_tail(rel)
    return _strict_xml(parts["word/document.xml"])


def _text_and_segments(root: ET.Element) -> tuple[str, tuple[TextSegment, ...]]:
    _no_attributes(root, "document")
    if root.text and root.text.strip():
        raise MinimalProfileError("DOCUMENT_MIXED_CONTENT")
    if len(root) != 1:
        raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
    body = root[0]
    _no_attributes(body, "body")
    if body.text and body.text.strip():
        raise MinimalProfileError("DOCUMENT_MIXED_CONTENT")
    if not len(body):
        raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
    pieces: list[str] = []
    spans: list[TextSegment] = []
    cursor = 0
    node_index = 0
    for paragraph_index, paragraph in enumerate(body):
        _no_attributes(paragraph, "p")
        if paragraph.text and paragraph.text.strip():
            raise MinimalProfileError("DOCUMENT_MIXED_CONTENT")
        if not len(paragraph):
            raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
        if paragraph_index:
            pieces.append("\n")
            cursor += 1
        for run in paragraph:
            _no_attributes(run, "r")
            if (run.text and run.text.strip()) or not len(run):
                raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
            for text_node in run:
                if text_node.tag != f"{{{WORD_NS}}}t" or list(text_node):
                    raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
                if text_node.attrib not in ({}, {XML_SPACE: "preserve"}):
                    raise MinimalProfileError("DOCUMENT_GRAMMAR_UNSUPPORTED")
                value = text_node.text or ""
                if text_node.attrib == {} and value != value.strip(" \t\n\r"):
                    raise MinimalProfileError("WHITESPACE_SEMANTICS_UNSUPPORTED")
                if "\n" in value or "\r" in value or any(ord(ch) < 32 and ch != "\t" for ch in value):
                    raise MinimalProfileError("TEXT_CONTROL_UNSUPPORTED")
                if value:
                    pieces.append(value)
                    spans.append(TextSegment(cursor, cursor + len(value), node_index, 0, len(value)))
                    cursor += len(value)
                node_index += 1
                _no_meaningful_tail(text_node)
            _no_meaningful_tail(run)
        _no_meaningful_tail(paragraph)
    _no_meaningful_tail(body)
    return "".join(pieces), tuple(spans)


def extract_minimal(path: str | Path) -> Extracted:
    """Extract a strict three-part DOCX profile; perform no write/export."""
    path = Path(path)
    try:
        with _open_source(path) as source:
            raw = source.read(MAX_ARCHIVE + 1)
        if len(raw) > MAX_ARCHIVE:
            raise MinimalProfileError("SOURCE_TOO_LARGE")
        source_sha256 = hashlib.sha256(raw).hexdigest()
        report = inventory(path)
        if report["status"] != "inventory_only":
            raise MinimalProfileError("INVENTORY_BLOCKED", blockers=tuple(
                item["code"] for item in report["blockers"]
            ))
        with _open_source(path) as source:
            if hashlib.sha256(source.read(MAX_ARCHIVE + 1)).hexdigest() != source_sha256:
                raise MinimalProfileError("SOURCE_CHANGED")
        with ZipFile(BytesIO(raw)) as zf:
            names = zf.namelist()
            if len(names) != 3 or set(names) != ALLOWED_PARTS or zf.comment or any(
                info.extra or info.is_dir() or info.file_size > MAX_XML for info in zf.infolist()
            ):
                raise MinimalProfileError("PART_SET_UNSUPPORTED")
            parts = {info.filename: _read_bounded(zf, info) for info in zf.infolist()}
        root = _strict_package(parts)
        text, segments = _text_and_segments(root)
        with _open_source(path) as source:
            if hashlib.sha256(source.read(MAX_ARCHIVE + 1)).hexdigest() != source_sha256:
                raise MinimalProfileError("SOURCE_CHANGED")
        return Extracted(text=text, source_sha256=source_sha256,
                         segments=segments, plan=dict(EXPORT_PLAN))
    except InventoryError as exc:
        raise MinimalProfileError(exc.code) from exc


def baseline_findings(
    extracted: Extracted, detector: Callable[[str, str], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Use the existing TXT detector by injection, attaching precise XML origins."""
    result: list[dict[str, Any]] = []
    for finding in detector(extracted.text, extracted.source_sha256):
        origins = extracted.map_span(finding["start"], finding["end"])
        result.append({**finding, "origin": "docx.body.text",
                       "source_ranges": [vars(item) for item in origins]})
    return result

