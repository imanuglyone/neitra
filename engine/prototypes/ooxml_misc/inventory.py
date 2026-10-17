"""Warning-only, bounded XLSX/PPTX OPC package inventory prototype.

No document contents are exported. The report is intentionally unsuitable as
proof that a document has been anonymized.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import stat
import struct
import time
import unicodedata
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_PARTS = 2000
MAX_PART_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_RATIO = 100
MAX_XML_BYTES = 8 * 1024 * 1024

REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"


@dataclass
class Part:
    name: str
    size: int
    sha256: str | None = None
    content_type: str | None = None
    surface: str = "unknown"
    reachable: bool = False
    xml_text_nodes: int | None = None
    xml_text_chars: int | None = None
    formula_count: int | None = None
    hidden_sheet_count: int | None = None
    hidden_slide_count: int | None = None
    relation_count: int | None = None


@dataclass
class Blocker:
    code: str
    part: str | None = None
    detail: str | None = None


@dataclass
class Report:
    profile: str
    status: str = "WARNING_ONLY"
    input_sha256: str | None = None
    parts: list[Part] = field(default_factory=list)
    blockers: list[Blocker] = field(default_factory=list)
    elapsed_ms: int = 0

    def add(self, code: str, part: str | None = None, detail: str | None = None) -> None:
        blocker = Blocker(code, part, detail)
        if blocker not in self.blockers:
            self.blockers.append(blocker)

    def to_dict(self) -> dict:
        return asdict(self)


def _local_header_matches(handle, info: zipfile.ZipInfo) -> tuple[bool, int]:
    """Catch central/local name, method and flag conflicts; never extract paths."""
    handle.seek(info.header_offset)
    header = handle.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        return False, 0
    (_, _, flags, method, _, _, _, _, _, name_len, extra_len) = struct.unpack(
        "<IHHHHHIIIHH", header
    )
    if name_len > 4096 or extra_len > 65535:
        return False, extra_len
    raw_name = handle.read(name_len)
    # Compare bytes using the encoding required by the ZIP Unicode flag.
    try:
        local_name = raw_name.decode("utf-8" if flags & 0x800 else "cp437")
    except UnicodeDecodeError:
        return False, extra_len
    return (
        local_name == info.filename
        and method == info.compress_type
        and (flags & (0x01 | 0x08 | 0x800))
        == (info.flag_bits & (0x01 | 0x08 | 0x800))
    ), extra_len


def _safe_name(name: str) -> bool:
    return bool(name) and not (
        name.startswith("/")
        or name.startswith("\\")
        or "\\" in name
        or "\x00" in name
        or any(segment in ("", ".", "..") for segment in name.rstrip("/").split("/"))
        or re.match(r"^[A-Za-z]:", name)
    )


def _xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML_BYTES or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I):
        raise ValueError("XML_LIMIT_OR_DTD")
    return ET.fromstring(data)


def _surface(name: str, profile: str) -> str:
    lower = name.lower()
    if lower == "[content_types].xml" or lower.endswith(".rels"):
        return "package_control"
    if "_xmlsignatures/" in lower or "signature" in lower:
        return "digital_signature"
    if "vbaproject" in lower or "activex/" in lower:
        return "active_content"
    if "embeddings/" in lower or "oleobject" in lower:
        return "embedded_object"
    if "externallinks/" in lower or "connections" in lower or "querytables/" in lower:
        return "external_data"
    if "/media/" in lower:
        return "image_or_media_text_possible"
    if lower.startswith("docprops/"):
        return "properties"
    if "comment" in lower or "person" in lower or "author" in lower:
        return "comment_or_author"
    if profile == "xlsx":
        if lower.startswith("xl/worksheets/"):
            return "worksheet"
        if lower.startswith("xl/sharedstrings"):
            return "shared_strings"
        if lower.startswith("xl/drawings/") or "vml" in lower:
            return "drawing_or_shape"
        if lower.startswith("xl/charts/"):
            return "chart"
        if lower.startswith("xl/pivot"):
            return "pivot_data"
        if lower.startswith("xl/"):
            return "spreadsheet_other"
    else:
        if lower.startswith("ppt/notes"):
            return "speaker_notes_or_notes_master"
        if lower.startswith("ppt/slidemasters/") or lower.startswith("ppt/slidelayouts/"):
            return "master_or_layout"
        if lower.startswith("ppt/slides/"):
            return "slide"
        if lower.startswith("ppt/"):
            return "presentation_other"
    return "unknown"


def _rels_source(name: str) -> str | None:
    if name == "_rels/.rels":
        return ""
    folder, base = posixpath.split(name)
    if not folder.endswith("/_rels") or not base.endswith(".rels"):
        return None
    return posixpath.join(folder[:-6], base[:-5])


def _resolve(source: str, target: str) -> str | None:
    # OPC references may carry a fragment, never a package part in its own right.
    target = target.split("#", 1)[0]
    if not target or target.startswith("//") or "\\" in target or "?" in target:
        return None
    if target.startswith("/"):
        candidate = target.lstrip("/")
    else:
        candidate = posixpath.join(posixpath.dirname(source), target)
    normalized = posixpath.normpath(candidate)
    if not _safe_name(normalized) or normalized.startswith("../") or normalized == "..":
        return None
    return normalized


def _content_types(data: bytes) -> tuple[dict[str, str], dict[str, str]]:
    root = _xml(data)
    if root.tag != f"{{{CT_NS}}}Types":
        raise ValueError("CONTENT_TYPES_ROOT")
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    for child in root:
        if child.tag == f"{{{CT_NS}}}Default":
            key, value = child.get("Extension"), child.get("ContentType")
            if not key or not value or key.lower() in defaults:
                raise ValueError("CONTENT_TYPE_DUPLICATE_OR_MISSING")
            defaults[key.lower()] = value
        elif child.tag == f"{{{CT_NS}}}Override":
            key, value = child.get("PartName"), child.get("ContentType")
            if not key or not value or not key.startswith("/") or key[1:] in overrides:
                raise ValueError("CONTENT_TYPE_DUPLICATE_OR_MISSING")
            overrides[key[1:]] = value
        else:
            raise ValueError("CONTENT_TYPE_UNKNOWN_CHILD")
    return defaults, overrides


def inspect(path: str | Path) -> Report:
    started = time.monotonic()
    path = Path(path)
    report = Report(profile=path.suffix.lower().lstrip("."))
    try:
        if report.profile not in ("xlsx", "pptx"):
            report.add("UNSUPPORTED_PROFILE")
            return report
        if path.stat().st_size > MAX_INPUT_BYTES:
            report.add("INPUT_SIZE_LIMIT")
            return report
        report.input_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        with path.open("rb") as raw, zipfile.ZipFile(raw) as zf:
            infos = zf.infolist()
            if zf.comment:
                report.add("ARCHIVE_COMMENT", detail=f"bytes={len(zf.comment)}")
            if infos and min(i.header_offset for i in infos) != 0:
                report.add("ZIP_PREFIX_DATA")
            # Standard ZIP64 also ends in a conventional EOCD locator.
            raw.seek(max(0, path.stat().st_size - 65557))
            tail = raw.read()
            eocd_found = False
            for offset in range(len(tail) - 22, -1, -1):
                if tail[offset : offset + 4] == b"PK\x05\x06":
                    declared = struct.unpack_from("<H", tail, offset + 20)[0]
                    if offset + 22 + declared == len(tail):
                        eocd_found = True
                        break
            if not eocd_found:
                report.add("ZIP_TRAILING_DATA_OR_EOCD_MISMATCH")
            if len(infos) > MAX_PARTS:
                report.add("PART_COUNT_LIMIT")
                return report
            names: set[str] = set()
            normalized_names: dict[str, str] = {}
            total = 0
            parts = {}
            for info in infos:
                name = info.filename
                if name in names:
                    report.add("DUPLICATE_PART", name)
                names.add(name)
                normalized = unicodedata.normalize("NFC", name).casefold()
                if normalized in normalized_names and normalized_names[normalized] != name:
                    report.add("NORMALIZED_NAME_COLLISION", name)
                normalized_names[normalized] = name
                if not _safe_name(name):
                    report.add("UNSAFE_PART_NAME", name)
                local_matches, local_extra_len = _local_header_matches(raw, info)
                if not local_matches:
                    report.add("LOCAL_CENTRAL_MISMATCH", name)
                if local_extra_len:
                    report.add("ZIP_LOCAL_EXTRA_FIELD", name, f"bytes={local_extra_len}")
                if info.flag_bits & 1:
                    report.add("ENCRYPTED_PART", name)
                if info.comment:
                    report.add("ZIP_ENTRY_COMMENT", name, f"bytes={len(info.comment)}")
                if info.extra:
                    report.add("ZIP_EXTRA_FIELD", name, f"bytes={len(info.extra)}")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    report.add("UNSUPPORTED_COMPRESSION", name)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    report.add("SYMLINK_PART", name)
                total += info.file_size
                if info.file_size > MAX_PART_BYTES or total > MAX_TOTAL_BYTES:
                    report.add("EXPANSION_SIZE_LIMIT", name)
                if info.file_size > MAX_RATIO * max(1, info.compress_size):
                    report.add("EXPANSION_RATIO_LIMIT", name)
                if name.endswith("/"):
                    continue
                part = Part(name, info.file_size, surface=_surface(name, report.profile))
                report.parts.append(part)
                parts[name] = part
                if part.surface in ("digital_signature", "active_content", "embedded_object", "external_data"):
                    report.add(part.surface.upper(), name)
            # Never decompress a package that exceeded any limit or has ambiguous paths.
            fatal = {"DUPLICATE_PART", "NORMALIZED_NAME_COLLISION", "UNSAFE_PART_NAME", "LOCAL_CENTRAL_MISMATCH", "ENCRYPTED_PART", "UNSUPPORTED_COMPRESSION", "SYMLINK_PART", "EXPANSION_SIZE_LIMIT", "EXPANSION_RATIO_LIMIT"}
            if any(b.code in fatal for b in report.blockers):
                return report

            required = {"[Content_Types].xml", "_rels/.rels"}
            required.add("xl/workbook.xml" if report.profile == "xlsx" else "ppt/presentation.xml")
            for name in required - names:
                report.add("REQUIRED_PART_MISSING", name)
            if "[Content_Types].xml" not in names:
                return report
            try:
                defaults, overrides = _content_types(zf.read("[Content_Types].xml"))
            except (ET.ParseError, ValueError, RuntimeError) as exc:
                report.add("INVALID_CONTENT_TYPES", detail=type(exc).__name__)
                return report
            for part in report.parts:
                extension = part.name.rsplit(".", 1)[-1].lower()
                part.content_type = overrides.get(part.name, defaults.get(extension))
                if not part.content_type:
                    report.add("UNKNOWN_CONTENT_TYPE", part.name)
                if part.surface == "unknown":
                    report.add("UNKNOWN_PART", part.name)

            # Hash all bounded entries and parse XML. Limit XML syntax as well as size.
            graph: dict[str, set[str]] = {}
            for part in report.parts:
                info = zf.getinfo(part.name)
                try:
                    data = zf.read(info)
                except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError):
                    report.add("PART_READ_FAILED", part.name)
                    continue
                part.sha256 = hashlib.sha256(data).hexdigest()
                if part.name.lower().endswith((".xml", ".rels", ".vml")):
                    try:
                        root = _xml(data)
                    except (ET.ParseError, ValueError) as exc:
                        report.add("XML_PARSE_FAILED", part.name, str(exc)[:80])
                        continue
                    part.xml_text_nodes = sum(bool((node.text or "").strip()) for node in root.iter())
                    part.xml_text_chars = sum(len(node.text or "") for node in root.iter())
                    part.formula_count = sum(node.tag == f"{{{SS_NS}}}f" for node in root.iter())
                    if part.formula_count:
                        report.add("FORMULA_REQUIRES_POLICY", part.name)
                    if part.name == "xl/workbook.xml":
                        part.hidden_sheet_count = sum(
                            node.tag == f"{{{SS_NS}}}sheet" and node.get("state", "visible") != "visible"
                            for node in root.iter()
                        )
                        if part.hidden_sheet_count:
                            report.add("HIDDEN_SHEETS", part.name, str(part.hidden_sheet_count))
                    if part.name.startswith("ppt/slides/slide") and root.tag == f"{{{P_NS}}}sld":
                        part.hidden_slide_count = int(root.get("show", "1") in ("0", "false", "False"))
                        if part.hidden_slide_count:
                            report.add("HIDDEN_SLIDE", part.name)
                    if part.name.endswith(".rels"):
                        source = _rels_source(part.name)
                        if source is None:
                            report.add("UNEXPECTED_RELATIONSHIP_PATH", part.name)
                            continue
                        if source and source not in parts:
                            report.add("RELATIONSHIP_SOURCE_MISSING", part.name)
                        if root.tag != f"{{{REL_NS}}}Relationships":
                            report.add("INVALID_RELATIONSHIPS", part.name)
                            continue
                        ids: set[str] = set()
                        part.relation_count = 0
                        for rel in root:
                            part.relation_count += 1
                            if rel.tag != f"{{{REL_NS}}}Relationship" or not all(rel.get(k) for k in ("Id", "Type", "Target")):
                                report.add("INVALID_RELATIONSHIP", part.name)
                                continue
                            if rel.get("Id") in ids:
                                report.add("DUPLICATE_RELATIONSHIP_ID", part.name)
                            ids.add(rel.get("Id"))
                            if rel.get("TargetMode") == "External":
                                report.add("EXTERNAL_RELATIONSHIP", part.name)
                                continue
                            if rel.get("TargetMode") not in (None, "Internal"):
                                report.add("UNKNOWN_TARGET_MODE", part.name)
                                continue
                            target = _resolve(source, rel.get("Target"))
                            if target is None:
                                report.add("UNSAFE_RELATIONSHIP_TARGET", part.name)
                            elif target not in parts:
                                report.add("DANGLING_RELATIONSHIP", part.name)
                            else:
                                graph.setdefault(source, set()).add(target)
            seen = {""}
            pending = [""]
            while pending:
                source = pending.pop()
                for target in graph.get(source, ()):
                    if target not in seen:
                        seen.add(target)
                        pending.append(target)
            for part in report.parts:
                part.reachable = part.name in seen
                if part.name not in seen and part.name != "[Content_Types].xml":
                    # Relation sidecar is reachable iff its source part is.
                    source = _rels_source(part.name)
                    if source not in seen:
                        report.add("ORPHAN_PART", part.name)
            main = "xl/workbook.xml" if report.profile == "xlsx" else "ppt/presentation.xml"
            if main in parts and not parts[main].reachable:
                report.add("MAIN_PART_UNREACHABLE", main)
            # A package may have a different internal type despite its extension.
            main_type = parts.get(main).content_type if main in parts else None
            expected = "spreadsheetml.sheet.main+xml" if report.profile == "xlsx" else "presentationml.presentation.main+xml"
            if not main_type or expected not in main_type:
                report.add("PROFILE_CONTENT_TYPE_MISMATCH", main)
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        report.add("PACKAGE_OPEN_FAILED", detail=type(exc).__name__)
    finally:
        report.elapsed_ms = int((time.monotonic() - started) * 1000)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="Local XLSX/PPTX file (report may expose part names)")
    args = parser.parse_args()
    print(json.dumps(inspect(args.file).to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

