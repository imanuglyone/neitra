"""Diagnostic DOCX inventory. Never treats a package as anonymized or writes it.

The public report deliberately contains neither document text nor part names,
relationship targets, or metadata values. IDs only refer to this invocation.
"""

from __future__ import annotations

from collections import Counter, deque
from contextlib import ExitStack
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
import unicodedata
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_PART = 8 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_XML = 2 * 1024 * 1024
MAX_XML_ELEMENTS = 100_000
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
        for index, _ in enumerate(root.iter()):
            if index >= MAX_XML_ELEMENTS:
                raise InventoryError("XML_LIMIT_EXCEEDED")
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
    if name == "word/comments.xml" or re.fullmatch(r"word/comments(?:Extended|Ids|Extensible)\.xml", name):
        return "comments"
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


def _open_source(path: Path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_ARCHIVE:
        raise InventoryError("SOURCE_UNSUPPORTED")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        after = os.fstat(fd)
        if (not stat.S_ISREG(after.st_mode) or after.st_size > MAX_ARCHIVE or
                (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)):
            raise InventoryError("SOURCE_CHANGED")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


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


def _block(blockers: list[dict[str, object]], code: str, part_id: int | None = None) -> None:
    entry: dict[str, object] = {"code": code}
    if part_id is not None:
        entry["part_id"] = part_id
    if entry not in blockers:
        blockers.append(entry)


def inventory(path: str | Path) -> dict[str, object]:
    """Return bounded structural report; `status` is never an export success."""
    path = Path(path)
    try:
        with ExitStack() as stack:
            source = stack.enter_context(_open_source(path))
            if source.read(4) != b"PK\x03\x04":
                raise InventoryError("ZIP_SIGNATURE_INVALID")
            source.seek(0)
            zf = stack.enter_context(zipfile.ZipFile(source))
            infos = zf.infolist()
            if not infos or len(infos) > MAX_ENTRIES:
                raise InventoryError("ZIP_LIMIT_EXCEEDED")
            seen: set[str] = set()
            total = 0
            by_name: dict[str, tuple[int, bytes]] = {}
            blockers: list[dict[str, object]] = []
            if zf.comment:
                _block(blockers, "ZIP_COMMENT_UNREVIEWED")
            for info in infos:
                key = _safe_name(info.filename)
                if key in seen:
                    raise InventoryError("ZIP_DUPLICATE_NAME")
                seen.add(key)
                if info.is_dir():
                    # A diagnostic report cannot say it counted all entries
                    # while silently dropping directory records. Revisit with
                    # an explicit directory-node contract in a later profile.
                    raise InventoryError("ZIP_DIRECTORY_ENTRY_UNSUPPORTED")
                if info.flag_bits & 1:
                    raise InventoryError("ZIP_ENCRYPTED")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise InventoryError("ZIP_COMPRESSION_UNSUPPORTED")
                if info.file_size > MAX_PART:
                    raise InventoryError("ZIP_LIMIT_EXCEEDED")
                total += info.file_size
                if total > MAX_TOTAL or (info.file_size > 64 * 1024 and
                                         info.file_size > max(1, info.compress_size) * MAX_RATIO):
                    raise InventoryError("ZIP_LIMIT_EXCEEDED")
                if info.create_system == 3 and stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK:
                    raise InventoryError("ZIP_SYMLINK")
                part_id = len(by_name) + 1
                by_name[info.filename] = (part_id, _read_bounded(zf, info))
                if info.extra:
                    _block(blockers, "ZIP_EXTRA_UNREVIEWED", part_id)

        if "[Content_Types].xml" not in by_name or "_rels/.rels" not in by_name:
            raise InventoryError("OPC_REQUIRED_PART_MISSING")
        defaults, overrides = _content_types(by_name["[Content_Types].xml"][1])
        if "word/document.xml" not in by_name:
            raise InventoryError("DOCX_MAIN_MISSING")
        if overrides.get("word/document.xml") != MAIN_CT:
            raise InventoryError("DOCX_MAIN_TYPE_UNSUPPORTED")

        roles: Counter[str] = Counter()
        parts: list[dict[str, object]] = []
        rels: list[dict[str, object]] = []
        graph: dict[str, set[str]] = {}
        for name, (part_id, raw) in by_name.items():
            role = _role(name)
            roles[role] += 1
            parts.append({"id": part_id, "role": role, "size": len(raw)})
            if role in ("unknown", "embedded_opaque", "media_opaque", "custom_xml_opaque", "signature_opaque"):
                _block(blockers, "PART_" + role.upper(), part_id)
            if role not in ("content_types", "relationships"):
                ctype = overrides.get(name, defaults.get(name.rsplit(".", 1)[-1].casefold()))
                if not ctype:
                    _block(blockers, "CONTENT_TYPE_MISSING", part_id)
                if ctype and ("macroenabled" in ctype.casefold() or "vba" in ctype.casefold()):
                    _block(blockers, "ACTIVE_CONTENT", part_id)
                if name.lower().endswith((".xml", ".rels")):
                    node = _reject_xml_features(raw)
                    if role == "body":
                        tags = {elem.tag.rsplit("}", 1)[-1] for elem in node.iter()}
                        if tags.intersection({"ins", "del", "moveFrom", "moveTo", "delText"}):
                            _block(blockers, "TRACKED_REVISIONS", part_id)
            if role != "relationships":
                continue
            source = _rel_source(name)
            if source and source not in by_name:
                _block(blockers, "REL_SOURCE_MISSING", part_id)
            node = _reject_xml_features(raw)
            if node.tag != f"{{{REL_NS}}}Relationships":
                raise InventoryError("REL_XML_INVALID")
            ids: set[str] = set()
            for item in node:
                if item.tag != f"{{{REL_NS}}}Relationship":
                    raise InventoryError("REL_XML_INVALID")
                rel_id, rel_type, target = item.get("Id"), item.get("Type"), item.get("Target")
                mode = item.get("TargetMode", "Internal")
                if not rel_id or not rel_type or not target or rel_id in ids or mode not in ("Internal", "External"):
                    raise InventoryError("REL_XML_INVALID")
                ids.add(rel_id)
                if len(rels) >= MAX_RELATIONSHIPS:
                    raise InventoryError("REL_LIMIT_EXCEEDED")
                kind = KNOWN_REL.get(rel_type, "unknown")
                source_id = by_name[source][0] if source in by_name else None
                target_id = None
                if mode == "External":
                    _block(blockers, "REL_EXTERNAL", part_id)
                else:
                    resolved = _resolve(source, target)
                    if resolved not in by_name:
                        _block(blockers, "REL_TARGET_MISSING", part_id)
                    else:
                        target_id = by_name[resolved][0]
                        graph.setdefault(source, set()).add(resolved)
                if kind == "unknown":
                    _block(blockers, "REL_TYPE_UNKNOWN", part_id)
                if kind in ("customXml", "customXmlProps", "oleObject", "package", "hyperlink"):
                    _block(blockers, "REL_OPAQUE_OR_ACTIVE", part_id)
                rels.append({"source_id": source_id, "target_id": target_id,
                             "kind": kind, "external": mode == "External"})

        if "word/document.xml" not in graph.get("", set()):
            _block(blockers, "DOCX_MAIN_UNLINKED")
        reachable = {""}
        queue = deque([""])
        while queue:
            for target in graph.get(queue.popleft(), set()):
                if target not in reachable:
                    reachable.add(target)
                    queue.append(target)
        for name, (part_id, _) in by_name.items():
            if _role(name) not in ("content_types", "relationships") and name not in reachable:
                _block(blockers, "PART_UNREACHABLE", part_id)
        return {"profile": "docx.inventory.probe.v1", "status": "blocked" if blockers else "inventory_only",
                "part_count": len(parts), "relationship_count": len(rels),
                "roles": dict(sorted(roles.items())), "parts": parts, "relationships": rels,
                "blockers": blockers}
    except InventoryError as exc:
        return {"profile": "docx.inventory.probe.v1", "status": "blocked",
                "blockers": [{"code": exc.code}]}
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError):
        return {"profile": "docx.inventory.probe.v1", "status": "blocked",
                "blockers": [{"code": "SOURCE_READ_FAILED"}]}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python inventory.py FILE.docx")
    print(json.dumps(inventory(sys.argv[1]), ensure_ascii=False, sort_keys=True))

