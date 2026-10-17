"""Strict, dependency-free adapter for the bounded XLSX cells profile.

Only ordinary cell strings and worksheet names are editable. The adapter
rebuilds the ZIP package from validated parts and strips workbook properties,
comments, hyperlinks, defined names, and unreferenced shared strings.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from io import BytesIO
import posixpath
import re
import stat
import struct
import time
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

from .core import EngineError, _fail

PROFILE = "xlsx.cells.v1"
DECLARED_LOSSES = ["xlsx-clean-workbook.v1"]
WARNINGS = [
    "Удаляются свойства книги, комментарии, гиперссылки, определённые имена и неиспользуемые строки.",
]

MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_PARTS = 2_000
MAX_PART_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_RATIO = 100
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_XML_NODES = 300_000
MAX_XML_DEPTH = 64
MAX_XML_TEXT = 4 * 1024 * 1024
MAX_SHEETS = 100
MAX_CELLS = 20_000
MAX_SURFACES = 20_000
MAX_TEXT_CHARS = 2_000_000
MAX_SECONDS = 5

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
XML_NS = "http://www.w3.org/XML/1998/namespace"
TAG_T = f"{{{MAIN_NS}}}t"
TAG_R = f"{{{MAIN_NS}}}r"
TAG_RPR = f"{{{MAIN_NS}}}rPr"
TAG_SI = f"{{{MAIN_NS}}}si"
TAG_IS = f"{{{MAIN_NS}}}is"
TAG_C = f"{{{MAIN_NS}}}c"
TAG_V = f"{{{MAIN_NS}}}v"
TAG_F = f"{{{MAIN_NS}}}f"
TAG_REL = f"{{{PKG_REL_NS}}}Relationship"
TAG_OVERRIDE = f"{{{CT_NS}}}Override"
TAG_DEFAULT = f"{{{CT_NS}}}Default"
REL_ID = f"{{{DOC_REL_NS}}}id"

REL_BASE = DOC_REL_NS + "/"
PKG_REL_BASE = PKG_REL_NS + "/"
CORE_PROPERTIES_REL = PKG_REL_BASE + "metadata/core-properties"

_SHEET_PART = re.compile(r"xl/worksheets/sheet[1-9][0-9]*\.xml\Z")
_SHEET_RELS = re.compile(r"xl/worksheets/_rels/sheet[1-9][0-9]*\.xml\.rels\Z")
_COMMENT_PART = re.compile(
    r"(?:xl/comments[1-9][0-9]*\.xml|"
    r"xl/threadedComments/threadedComment[1-9][0-9]*\.xml|"
    r"xl/persons/person\.xml|"
    r"xl/drawings/(?:vmlDrawing|commentsDrawing)[1-9][0-9]*\.vml)\Z"
)
_CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)\Z")
_NATURAL = re.compile(r"[0-9]+\Z")
_XML_DANGEROUS = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

ET.register_namespace("", MAIN_NS)
ET.register_namespace("r", DOC_REL_NS)


@dataclass
class _Sheet:
    index: int
    name_node: ET.Element
    path: str
    root: ET.Element
    rels_path: str | None = None


@dataclass
class _SurfaceRef:
    surface: dict[str, str]
    kind: str
    sheet_index: int | None = None
    cell: ET.Element | None = None
    string_index: int | None = None
    value_node: ET.Element | None = None
    text_container: ET.Element | None = None


@dataclass
class _Package:
    parts: dict[str, bytes]
    trees: dict[str, ET.Element]
    workbook: ET.Element
    workbook_rels: ET.Element
    root_rels: ET.Element
    content_types: ET.Element
    sheets: list[_Sheet]
    shared_items: list[ET.Element]
    surfaces: list[dict[str, str]]
    surface_refs: dict[str, _SurfaceRef]
    drop_parts: set[str] = field(default_factory=set)
    sheet_rels: dict[str, ET.Element] = field(default_factory=dict)
    shared_path: str | None = None
    parsed_chars: int = 0
    deadline: float = 0.0


def _err(code: str, message: str) -> None:
    _fail(code, message)


def _tag(namespace: str, local: str) -> str:
    return f"{{{namespace}}}{local}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _name_ok(name: str) -> bool:
    if (not name or name.startswith("/") or "\\" in name or "\x00" in name
            or ":" in name or "%" in name or name.endswith("/")):
        return False
    parts = name.split("/")
    return all(part and part not in (".", "..") for part in parts)


def _category(path: str) -> str | None:
    if path in {
        "[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
        "xl/_rels/workbook.xml.rels", "xl/styles.xml",
        "xl/sharedStrings.xml", "xl/theme/theme1.xml",
        "docProps/core.xml", "docProps/app.xml", "docProps/custom.xml",
    }:
        return path
    if _SHEET_PART.fullmatch(path):
        return "worksheet"
    if _SHEET_RELS.fullmatch(path):
        return "worksheet_rels"
    if _COMMENT_PART.fullmatch(path):
        return "removable_comment"
    return None


def _zip_layout(raw: bytes, zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    if len(raw) < 22 or raw[:4] != b"PK\x03\x04":
        _err("INVALID_XLSX", "Пакет XLSX повреждён или имеет неподдерживаемую структуру.")
    if len(raw) > MAX_INPUT_BYTES:
        _err("FILE_TOO_LARGE", "Пакет XLSX превышает ограничение размера.")
    if raw[-22:-18] != b"PK\x05\x06":
        _err("INVALID_XLSX", "Пакет XLSX повреждён или содержит лишние данные.")
    eocd = raw[-22:]
    disk, cd_disk, disk_entries, all_entries, cd_size, cd_offset, comment_size = struct.unpack(
        "<HHHHIIH", eocd[4:22]
    )
    if (disk or cd_disk or disk_entries != all_entries or comment_size
            or all_entries in (0xFFFF,) or cd_size in (0xFFFFFFFF,) or cd_offset in (0xFFFFFFFF,)
            or cd_offset + cd_size != len(raw) - 22 or zf.start_dir != cd_offset):
        _err("INVALID_XLSX", "Пакет XLSX повреждён или содержит неподдерживаемые ZIP-данные.")
    infos = zf.infolist()
    if not infos or len(infos) > MAX_PARTS or len(infos) != all_entries:
        _err("RESOURCE_LIMIT", "Число частей XLSX превышает ограничение.")

    names: set[str] = set()
    normalized: dict[str, str] = {}
    total = 0
    spans: list[tuple[int, int]] = []
    for info in infos:
        name = info.filename
        if not _name_ok(name):
            _err("UNSAFE_ZIP_PATH", "Пакет XLSX содержит небезопасный путь.")
        key = unicodedata.normalize("NFC", name).casefold()
        if name in names or (key in normalized and normalized[key] != name):
            _err("DUPLICATE_ZIP_PART", "Пакет XLSX содержит повторяющиеся части.")
        names.add(name)
        normalized[key] = name
        mode = info.external_attr >> 16
        if (info.flag_bits & 1 or stat.S_ISLNK(mode)
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            _err("UNSUPPORTED_ZIP_FEATURE", "Пакет XLSX использует неподдерживаемое сжатие.")
        if info.extra or info.comment or info.file_size > MAX_PART_BYTES:
            _err("RESOURCE_LIMIT", "Часть XLSX превышает ограничение безопасности.")
        total += info.file_size
        if (total > MAX_TOTAL_BYTES
                or info.file_size > MAX_RATIO * max(1, info.compress_size)):
            _err("RESOURCE_LIMIT", "Пакет XLSX превышает ограничение распаковки.")

        offset = info.header_offset
        if offset < 0 or offset + 30 > cd_offset:
            _err("INVALID_XLSX", "Пакет XLSX содержит неверный ZIP-заголовок.")
        try:
            header = struct.unpack("<IHHHHHIIIHH", raw[offset:offset + 30])
        except struct.error:
            _err("INVALID_XLSX", "Пакет XLSX содержит неверный ZIP-заголовок.")
        sig, _version, flags, method, _mtime, _mdate, crc, csize, usize, name_len, extra_len = header
        if sig != 0x04034B50 or flags != info.flag_bits or method != info.compress_type or extra_len:
            _err("INVALID_XLSX", "ZIP-заголовки XLSX не согласованы.")
        local_name_bytes = raw[offset + 30:offset + 30 + name_len]
        try:
            local_name = local_name_bytes.decode("utf-8" if flags & 0x800 else "cp437", "strict")
        except UnicodeDecodeError:
            _err("INVALID_XLSX", "Пакет XLSX содержит неверное имя части.")
        if local_name != name or (not (flags & 8) and (crc != info.CRC or csize != info.compress_size
                                                       or usize != info.file_size)):
            _err("INVALID_XLSX", "ZIP-заголовки XLSX не согласованы.")
        data_start = offset + 30 + name_len
        data_end = data_start + info.compress_size
        if data_end > cd_offset:
            _err("INVALID_XLSX", "Пакет XLSX содержит неверный размер части.")
        if flags & 8:
            descriptor_start = data_end
            if raw[descriptor_start:descriptor_start + 4] == b"PK\x07\x08":
                descriptor_start += 4
            if descriptor_start + 12 > cd_offset:
                _err("INVALID_XLSX", "Пакет XLSX содержит неверное описание части.")
            dcrc, dcsize, dusize = struct.unpack("<III", raw[descriptor_start:descriptor_start + 12])
            if (dcrc, dcsize, dusize) != (info.CRC, info.compress_size, info.file_size):
                _err("INVALID_XLSX", "ZIP-заголовки XLSX не согласованы.")
            data_end = descriptor_start + 12
        spans.append((offset, data_end))

    spans.sort()
    cursor = 0
    for start, end in spans:
        if start != cursor or end < start:
            _err("INVALID_XLSX", "Пакет XLSX содержит лишние или пересекающиеся ZIP-данные.")
        cursor = end
    if cursor != cd_offset:
        _err("INVALID_XLSX", "Пакет XLSX содержит лишние ZIP-данные.")
    return infos


def _relationship_source(path: str) -> str:
    if path == "_rels/.rels":
        return ""
    match = re.fullmatch(r"(.+)/_rels/([^/]+)\.rels", path)
    if not match:
        _err("UNKNOWN_XLSX_PART", "Пакет XLSX содержит неподдерживаемые связи.")
    return f"{match[1]}/{match[2]}"


def _resolve_target(source: str, target: str) -> str:
    if (not target or "\\" in target or "\x00" in target or "%" in target
            or "?" in target or "#" in target):
        _err("UNSAFE_RELATIONSHIP", "Пакет XLSX содержит небезопасную ссылку.")
    if target.startswith("/"):
        resolved = target[1:]
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
    if not _name_ok(resolved):
        _err("UNSAFE_RELATIONSHIP", "Пакет XLSX содержит небезопасную ссылку.")
    return resolved


def _parse_xml(path: str, data: bytes, deadline: float) -> ET.Element:
    if len(data) > MAX_XML_BYTES or _XML_DANGEROUS.search(data):
        _err("UNSAFE_XML", "Пакет XLSX содержит неподдерживаемый XML.")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, RecursionError):
        _err("INVALID_XLSX_XML", "Часть XLSX содержит повреждённый XML.")
    stack = [(root, 1)]
    nodes = chars = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        chars += len(node.text or "") + len(node.tail or "")
        chars += sum(len(k) + len(v) for k, v in node.attrib.items())
        if nodes > MAX_XML_NODES or depth > MAX_XML_DEPTH or chars > MAX_XML_TEXT:
            _err("RESOURCE_LIMIT", "Структура XML XLSX превышает ограничение.")
        if time.monotonic() > deadline:
            _err("RESOURCE_LIMIT", "Превышено ограничение сложности XLSX.")
        stack.extend((child, depth + 1) for child in reversed(list(node)))
    return root


# Namespace and relationship URLs fill structural XML; only personal data blocks.
_STRUCTURAL_OK = frozenset({"url", "ip"})


def _check_aux_text(node: ET.Element) -> None:
    """Fail closed on private-looking data outside supported editable surfaces."""
    from .pii_rules import candidates

    values = [node.text or "", *(node.attrib.values())]
    for value in values:
        if value and any(item[2] not in _STRUCTURAL_OK for item in candidates(value)):
            _err("UNSUPPORTED_PRIVATE_SURFACE", "Книга содержит текст вне поддерживаемых полей.")


def _check_aux_subtree(node: ET.Element) -> None:
    from .pii_rules import candidates

    for item in node.iter():
        values = [item.text or "", item.tail or "", *item.attrib.values()]
        if any(value and any(item[2] not in _STRUCTURAL_OK for item in candidates(value)) for value in values):
            _err("UNSUPPORTED_PRIVATE_SURFACE", "Книга содержит текст вне поддерживаемых полей.")


def _validate_sheet_name(value: str) -> None:
    if (not value or len(value) > 31 or len(value.encode("utf-16-le")) // 2 > 31
            or value[0] == "'" or value[-1] == "'"
            or any(ch in value for ch in "[]:*?/\\")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        _err("INVALID_SHEET_NAME", "Имя листа превышает ограничения XLSX.")


def _rich_segments(container: ET.Element) -> tuple[bool, list[tuple[str, ET.Element | None]]]:
    children = list(container)
    if not children:
        text = container.text or ""
        return False, [(text, None)]
    if all(child.tag == TAG_T for child in children):
        if len(children) != 1 or any(list(child) for child in children):
            _err("UNSUPPORTED_RICH_TEXT", "Книга содержит неподдерживаемое форматирование текста.")
        return False, [(children[0].text or "", None)]
    segments: list[tuple[str, ET.Element | None]] = []
    for run in children:
        if run.tag != TAG_R or run.attrib:
            _err("UNSUPPORTED_RICH_TEXT", "Книга содержит неподдерживаемое форматирование текста.")
        rpr = None
        text_node = None
        for child in run:
            if child.tag == TAG_RPR and rpr is None and text_node is None:
                rpr = child
            elif child.tag == TAG_T and text_node is None:
                text_node = child
            else:
                _err("UNSUPPORTED_RICH_TEXT", "Книга содержит неподдерживаемое форматирование текста.")
        if text_node is None or list(text_node):
            _err("UNSUPPORTED_RICH_TEXT", "Книга содержит неподдерживаемое форматирование текста.")
        segments.append((text_node.text or "", rpr))
    return True, segments


def _rich_text(container: ET.Element) -> str:
    _rich, segments = _rich_segments(container)
    return "".join(text for text, _rpr in segments)


def _canon(node: ET.Element):
    return (node.tag, tuple(sorted(node.attrib.items())), node.text, node.tail,
            tuple(_canon(child) for child in node))


def _rich_signature(container: ET.Element):
    rich, segments = _rich_segments(container)
    if not rich:
        return ("plain", segments[0][0] if segments else "")
    result = []
    for text, rpr in segments:
        style = _canon(rpr) if rpr is not None else None
        if result and result[-1][1] == style:
            result[-1] = (result[-1][0] + text, style)
        else:
            result.append((text, style))
    return ("rich", tuple(result))


def _cell_address(value: str) -> tuple[int, int]:
    matched = _CELL_REF.fullmatch(value or "")
    if not matched:
        _err("INVALID_CELL_REFERENCE", "Книга содержит неверный адрес ячейки.")
    col = 0
    for char in matched[1]:
        col = col * 26 + ord(char) - 64
    row = int(matched[2])
    if col > 16_384 or row > 1_048_576:
        _err("RESOURCE_LIMIT", "Книга содержит адрес ячейки за пределами XLSX.")
    return row, col


def _content_type_maps(root: ET.Element) -> tuple[dict[str, str], dict[str, str]]:
    if root.tag != _tag(CT_NS, "Types"):
        _err("INVALID_CONTENT_TYPES", "Типы содержимого XLSX повреждены.")
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    for child in root:
        if child.tag == TAG_DEFAULT:
            ext, ctype = child.get("Extension"), child.get("ContentType")
            if not ext or not ctype or ext.lower() in defaults:
                _err("INVALID_CONTENT_TYPES", "Типы содержимого XLSX повреждены.")
            defaults[ext.lower()] = ctype
        elif child.tag == TAG_OVERRIDE:
            part, ctype = child.get("PartName"), child.get("ContentType")
            if (not part or not part.startswith("/") or not _name_ok(part[1:])
                    or not ctype or part[1:] in overrides):
                _err("INVALID_CONTENT_TYPES", "Типы содержимого XLSX повреждены.")
            overrides[part[1:]] = ctype
        else:
            _err("INVALID_CONTENT_TYPES", "Типы содержимого XLSX повреждены.")
    if set(defaults) - {"xml", "rels", "vml"}:
        _err("UNKNOWN_CONTENT_TYPE", "Книга содержит неподдерживаемые типы данных.")
    return defaults, overrides


def _read_rels(path: str, root: ET.Element) -> list[ET.Element]:
    if root.tag != _tag(PKG_REL_NS, "Relationships"):
        _err("INVALID_RELATIONSHIPS", "Связи частей XLSX повреждены.")
    ids: set[str] = set()
    result = []
    source = _relationship_source(path)
    for rel in root:
        if rel.tag != TAG_REL or not rel.get("Id") or not rel.get("Type") or not rel.get("Target"):
            _err("INVALID_RELATIONSHIPS", "Связи частей XLSX повреждены.")
        rid = rel.get("Id")
        if rid in ids:
            _err("INVALID_RELATIONSHIPS", "Связи частей XLSX повреждены.")
        ids.add(rid)
        mode = rel.get("TargetMode")
        if mode not in (None, "Internal", "External"):
            _err("UNSAFE_RELATIONSHIP", "Книга содержит неподдерживаемую ссылку.")
        rel_type, target = rel.get("Type", ""), rel.get("Target", "")
        if mode == "External":
            if rel_type == REL_BASE + "hyperlink" and _SHEET_RELS.fullmatch(path):
                continue
            _err("EXTERNAL_LINK", "Книга содержит внешнюю связь.")
        if rel_type == REL_BASE + "hyperlink":
            if not _SHEET_RELS.fullmatch(path):
                _err("UNSUPPORTED_RELATIONSHIP", "Книга содержит неподдерживаемую связь.")
            continue
        resolved = _resolve_target(source, target)
        result.append(rel)
        rel.attrib["_resolved_target"] = resolved
    return result


def _clean_rels_node(root: ET.Element, removable_types: set[str]) -> None:
    for child in list(root):
        if child.get("Type") in removable_types:
            root.remove(child)
            continue
        child.attrib.pop("_resolved_target", None)


def _parse_package(raw: bytes, source_name: str) -> _Package:
    if (not isinstance(raw, bytes) or not isinstance(source_name, str)
            or not source_name or "/" in source_name or "\\" in source_name
            or "\x00" in source_name or len(source_name) > 255):
        _err("INVALID_REQUEST", "Неверное имя снимка файла.")
    if source_name.rsplit(".", 1)[-1].lower() != "xlsx":
        _err("UNSUPPORTED_FORMAT", "Поддерживается профиль XLSX.")
    if len(raw) > MAX_INPUT_BYTES:
        _err("FILE_TOO_LARGE", "Пакет XLSX превышает ограничение размера.")
    deadline = time.monotonic() + MAX_SECONDS
    try:
        zf = zipfile.ZipFile(BytesIO(raw), "r")
    except (zipfile.BadZipFile, OSError, ValueError):
        _err("INVALID_XLSX", "Пакет XLSX повреждён или не является ZIP-книгой.")
    with zf:
        infos = _zip_layout(raw, zf)
        names = {info.filename for info in infos}
        for name in names:
            if _category(name) is None:
                _err("UNKNOWN_XLSX_PART", "Книга содержит неподдерживаемую часть XLSX.")
        required = {"[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
                    "xl/_rels/workbook.xml.rels"}
        if not required.issubset(names):
            _err("INVALID_XLSX", "В пакете XLSX отсутствуют обязательные части.")
        try:
            parts = {info.filename: zf.read(info) for info in infos}
        except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError):
            _err("INVALID_XLSX", "Пакет XLSX повреждён.")

    cats = {name: _category(name) for name in parts}
    trees: dict[str, ET.Element] = {}
    for name, data in parts.items():
        if cats[name] in ("removable_comment", "docProps/core.xml", "docProps/app.xml",
                           "docProps/custom.xml"):
            continue
        if name.endswith((".xml", ".rels")):
            trees[name] = _parse_xml(name, data, deadline)
    total_xml_nodes = sum(1 for tree in trees.values() for _node in tree.iter())
    total_xml_chars = sum(
        len(node.text or "") + len(node.tail or "")
        + sum(len(key) + len(value) for key, value in node.attrib.items())
        for tree in trees.values() for node in tree.iter()
    )
    if total_xml_nodes > MAX_XML_NODES or total_xml_chars > MAX_XML_TEXT:
        _err("RESOURCE_LIMIT", "Структура XML XLSX превышает ограничение.")

    content_types = trees["[Content_Types].xml"]
    defaults, overrides = _content_type_maps(content_types)
    for name in parts:
        if name == "[Content_Types].xml":
            continue
        ctype = overrides.get(name, defaults.get(name.rsplit(".", 1)[-1].lower()))
        if not ctype:
            _err("UNKNOWN_CONTENT_TYPE", "Книга содержит часть без известного типа данных.")
        if name.endswith(".rels") and "relationships" not in ctype:
            _err("INVALID_CONTENT_TYPES", "Тип связи XLSX не соответствует содержимому.")

    root_rels = trees["_rels/.rels"]
    workbook_rels = trees["xl/_rels/workbook.xml.rels"]
    workbook = trees["xl/workbook.xml"]
    root_relationships = _read_rels("_rels/.rels", root_rels)
    workbook_relationships = _read_rels("xl/_rels/workbook.xml.rels", workbook_rels)
    rels_paths = [name for name in names if name.endswith(".rels")]
    if set(rels_paths) - {"_rels/.rels", "xl/_rels/workbook.xml.rels"} - {
        name for name in names if _SHEET_RELS.fullmatch(name)
    }:
        _err("UNKNOWN_XLSX_PART", "Книга содержит неподдерживаемые связи.")
    sheet_rels = {name: trees[name] for name in names if _SHEET_RELS.fullmatch(name)}
    sheet_rels_relationships = {name: _read_rels(name, tree)
                                for name, tree in sheet_rels.items()}

    root_rels_by_type = {rel.get("Type"): rel for rel in root_relationships}
    office = root_rels_by_type.get(REL_BASE + "officeDocument")
    if office is None or office.get("_resolved_target") != "xl/workbook.xml":
        _err("INVALID_RELATIONSHIPS", "Связи основной книги XLSX повреждены.")
    for rel in root_relationships:
        rel_type = rel.get("Type", "")
        if rel is office:
            continue
        if rel_type in (CORE_PROPERTIES_REL, REL_BASE + "extended-properties",
                        REL_BASE + "custom-properties"):
            continue
        _err("UNSUPPORTED_RELATIONSHIP", "Книга содержит неподдерживаемую связь.")

    workbook_rel_by_id: dict[str, tuple[ET.Element, str]] = {}
    relationship_targets: set[str] = {"xl/workbook.xml"}
    for rel in workbook_relationships:
        rel_type = rel.get("Type", "")
        target = rel.get("_resolved_target")
        if not target or target not in names:
            _err("DANGLING_RELATIONSHIP", "Связь части XLSX не найдена.")
        if rel_type in (REL_BASE + "worksheet", REL_BASE + "styles",
                        REL_BASE + "sharedStrings", REL_BASE + "theme"):
            if target not in names or target.startswith("docProps/") or _COMMENT_PART.fullmatch(target):
                _err("DANGLING_RELATIONSHIP", "Связь части XLSX не найдена.")
            workbook_rel_by_id[rel.get("Id", "")] = (rel, target)
            relationship_targets.add(target)
        elif rel_type in (REL_BASE + "person", REL_BASE + "threadedComment"):
            if not _COMMENT_PART.fullmatch(target):
                _err("UNSUPPORTED_RELATIONSHIP", "Книга содержит неподдерживаемые комментарии.")
        else:
            _err("UNSUPPORTED_RELATIONSHIP", "Книга содержит неподдерживаемую связь.")

    if workbook.tag != _tag(MAIN_NS, "workbook"):
        _err("INVALID_XLSX", "Основная часть XLSX повреждена.")
    allowed_workbook_children = {
        "fileVersion", "fileSharing", "workbookPr", "workbookProtection", "bookViews",
        "sheets", "definedNames", "calcPr", "fileRecoveryPr", "functionGroups",
    }
    for child in workbook:
        if _local(child.tag) not in allowed_workbook_children:
            _err("UNSUPPORTED_WORKBOOK_FEATURE", "Книга содержит неподдерживаемую структуру.")
        if _local(child.tag) in ("externalReferences", "definedNames"):
            # Names and external references are removed or blocked below.
            if _local(child.tag) == "externalReferences":
                _err("EXTERNAL_LINK", "Книга содержит внешнюю связь.")
        if _local(child.tag) not in ("sheets", "definedNames"):
            _check_aux_subtree(child)

    sheets_node = workbook.find(_tag(MAIN_NS, "sheets"))
    if sheets_node is None or not list(sheets_node) or len(sheets_node) > MAX_SHEETS:
        _err("RESOURCE_LIMIT", "Число листов XLSX превышает ограничение.")
    names_seen: set[str] = set()
    sheets: list[_Sheet] = []
    for index, sheet_node in enumerate(sheets_node):
        if sheet_node.tag != _tag(MAIN_NS, "sheet"):
            _err("INVALID_XLSX", "Список листов XLSX повреждён.")
        name = sheet_node.get("name", "")
        _validate_sheet_name(name)
        key = name.casefold()
        if key in names_seen:
            _err("SHEET_NAME_COLLISION", "В книге есть совпадающие имена листов.")
        names_seen.add(key)
        rid = sheet_node.get(REL_ID)
        relation = workbook_rel_by_id.get(rid or "")
        if relation is None or relation[0].get("Type") != REL_BASE + "worksheet":
            _err("INVALID_RELATIONSHIPS", "Связь листа XLSX не найдена.")
        sheet_path = relation[1]
        if not _SHEET_PART.fullmatch(sheet_path) or sheet_path not in trees:
            _err("UNSUPPORTED_WORKSHEET", "Лист XLSX использует неподдерживаемую часть.")
        root = trees[sheet_path]
        if root.tag != _tag(MAIN_NS, "worksheet"):
            _err("INVALID_XLSX", "Лист XLSX повреждён.")
        if sheet_node.get("state", "visible") not in ("visible", "hidden", "veryHidden"):
            _err("INVALID_XLSX", "Состояние листа XLSX повреждено.")
        sheets.append(_Sheet(index, sheet_node, sheet_path, root))
        relationship_targets.add(sheet_path)
        rels_path = posixpath.join("xl/worksheets/_rels", posixpath.basename(sheet_path) + ".rels")
        if rels_path in sheet_rels:
            sheets[-1].rels_path = rels_path
            relationship_targets.add(rels_path)
            for rel in sheet_rels_relationships[rels_path]:
                target = rel.get("_resolved_target")
                rel_type = rel.get("Type", "")
                if rel_type not in (REL_BASE + "comments", REL_BASE + "vmlDrawing",
                                     REL_BASE + "threadedComment", REL_BASE + "person"):
                    _err("UNSUPPORTED_RELATIONSHIP", "Лист XLSX содержит неподдерживаемую связь.")
                if not target or target not in names or not _COMMENT_PART.fullmatch(target):
                    _err("UNSUPPORTED_RELATIONSHIP", "Лист XLSX содержит неподдерживаемые комментарии.")
                relationship_targets.add(target)

    for rid, (rel, target) in workbook_rel_by_id.items():
        rel_type = rel.get("Type", "")
        if rel_type == REL_BASE + "worksheet" and target not in {s.path for s in sheets}:
            _err("UNSUPPORTED_WORKSHEET", "Книга содержит несвязанный лист XLSX.")
        if rel_type == REL_BASE + "sharedStrings":
            if target != "xl/sharedStrings.xml" or target not in trees:
                _err("INVALID_XLSX", "Таблица общих строк XLSX повреждена.")
        if rel_type == REL_BASE + "styles" and target != "xl/styles.xml":
            _err("UNSUPPORTED_STYLES", "Книга использует неподдерживаемые стили XLSX.")
        if rel_type == REL_BASE + "theme" and target != "xl/theme/theme1.xml":
            _err("UNSUPPORTED_THEME", "Книга использует неподдерживаемую тему XLSX.")

    shared_path = "xl/sharedStrings.xml" if "xl/sharedStrings.xml" in names else None
    if shared_path and not any(rel.get("Type") == REL_BASE + "sharedStrings"
                               and rel.get("_resolved_target") == shared_path
                               for rel in workbook_relationships):
        _err("INVALID_RELATIONSHIPS", "Таблица общих строк XLSX не связана с книгой.")
    if "xl/sharedStrings.xml" in names and shared_path not in trees:
        _err("INVALID_XLSX", "Таблица общих строк XLSX повреждена.")

    for path, rels in sheet_rels_relationships.items():
        if path not in {sheet.rels_path for sheet in sheets}:
            _err("UNSUPPORTED_RELATIONSHIP", "Книга содержит связи несвязанного листа.")
        for rel in rels:
            target = rel.get("_resolved_target")
            if (rel.get("Type") not in (REL_BASE + "hyperlink", REL_BASE + "comments",
                                         REL_BASE + "vmlDrawing", REL_BASE + "threadedComment",
                                         REL_BASE + "person")
                    or not target or target not in names or not _COMMENT_PART.fullmatch(target)):
                _err("UNSUPPORTED_RELATIONSHIP", "Лист XLSX содержит неподдерживаемую связь.")

    shared_items: list[ET.Element] = []
    if shared_path:
        sst = trees[shared_path]
        if sst.tag != _tag(MAIN_NS, "sst"):
            _err("INVALID_XLSX", "Таблица общих строк XLSX повреждена.")
        for child in sst:
            if child.tag != TAG_SI:
                _err("UNSUPPORTED_SHARED_STRINGS", "Таблица общих строк содержит неподдерживаемые данные.")
            _rich_text(child)
            for node in child.iter():
                if node.tag == TAG_RPR:
                    _check_aux_subtree(node)
            shared_items.append(child)

    surfaces: list[dict[str, str]] = []
    surface_refs: dict[str, _SurfaceRef] = {}
    total_cells = total_chars = 0

    def add_surface(location: str, text: str, kind: str, **extra) -> str:
        nonlocal total_chars
        if len(surfaces) >= MAX_SURFACES:
            _err("RESOURCE_LIMIT", "Число строковых полей XLSX превышает ограничение.")
        if "\x00" in text or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
            _err("UNSUPPORTED_XLSX_TEXT", "Книга содержит неподдерживаемые символы.")
        total_chars += len(text)
        if total_chars > MAX_TEXT_CHARS:
            _err("RESOURCE_LIMIT", "Объём строк XLSX превышает ограничение.")
        sid = f"s{len(surfaces)}"
        surface = {"id": sid, "location": location, "text": text}
        surfaces.append(surface)
        surface_refs[sid] = _SurfaceRef(surface, kind, **extra)
        return sid

    # Sheet names are surfaces before cell values, in workbook order.
    for sheet in sheets:
        add_surface(f"workbook/sheet[{sheet.index}]/name", sheet.name_node.get("name", ""),
                    "sheet_name", sheet_index=sheet.index)

    shared_use: dict[int, int] = {}
    seen_paths = {sheet.path for sheet in sheets}
    if len(seen_paths) != len(sheets):
        _err("INVALID_RELATIONSHIPS", "Книга повторяет связь листа XLSX.")
    for sheet in sheets:
        root = sheet.root
        allowed_sheet_children = {
            "sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData",
            "sheetCalcPr", "sheetProtection", "protectedRanges", "scenarios", "autoFilter",
            "sortState", "dataConsolidate", "customSheetViews", "mergeCells",
            "phoneticPr", "conditionalFormatting", "dataValidations", "hyperlinks",
            "printOptions", "pageMargins", "pageSetup", "headerFooter", "rowBreaks",
            "colBreaks", "customProperties", "cellWatches", "ignoredErrors", "smartTags",
            "legacyDrawing",
        }
        for child in root:
            local = _local(child.tag)
            if local not in allowed_sheet_children:
                _err("UNSUPPORTED_WORKSHEET_FEATURE", "Лист содержит неподдерживаемую структуру XLSX.")
            if local in ("hyperlinks", "legacyDrawing"):
                continue
            if local == "sheetData":
                continue
            _check_aux_subtree(child)
        data_node = root.find(_tag(MAIN_NS, "sheetData"))
        if data_node is None:
            continue
        seen_rows: set[int] = set()
        seen_cells: set[str] = set()
        for row_node in data_node:
            if row_node.tag != _tag(MAIN_NS, "row"):
                _err("INVALID_XLSX", "Строки листа XLSX повреждены.")
            row_text = row_node.get("r", "")
            if not _NATURAL.fullmatch(row_text):
                _err("INVALID_XLSX", "Строки листа XLSX повреждены.")
            row_num = int(row_text)
            if row_num > 1_048_576 or row_num in seen_rows:
                _err("INVALID_XLSX", "Строки листа XLSX повреждены.")
            seen_rows.add(row_num)
            for cell in row_node:
                if cell.tag != TAG_C:
                    _err("UNSUPPORTED_WORKSHEET_FEATURE", "Строка содержит неподдерживаемые данные XLSX.")
                total_cells += 1
                if total_cells > MAX_CELLS:
                    _err("RESOURCE_LIMIT", "Число ячеек XLSX превышает ограничение.")
                address = cell.get("r", "")
                cell_row, _col = _cell_address(address)
                if cell_row != row_num or address in seen_cells:
                    _err("INVALID_CELL_REFERENCE", "Книга содержит повторяющийся или неверный адрес ячейки.")
                seen_cells.add(address)
                if any(node.tag == TAG_F for node in cell.iter()):
                    _err("XLSX_FORMULA", "Формулы XLSX не поддерживаются.")
                cell_type = cell.get("t")
                value = cell.find(TAG_V)
                inline = cell.find(TAG_IS)
                if cell_type == "s":
                    if value is None or inline is not None or not _NATURAL.fullmatch(value.text or ""):
                        _err("INVALID_XLSX", "Строковая ячейка XLSX повреждена.")
                    string_index = int(value.text or "")
                    if string_index >= len(shared_items):
                        _err("INVALID_XLSX", "Строковая ячейка ссылается на отсутствующий текст.")
                    shared_use[string_index] = shared_use.get(string_index, 0) + 1
                    text = _rich_text(shared_items[string_index])
                    add_surface(f"sheet[{sheet.index}]!{address}", text, "shared_cell",
                                sheet_index=sheet.index, cell=cell, string_index=string_index)
                elif cell_type == "inlineStr":
                    if inline is None or value is not None:
                        _err("INVALID_XLSX", "Встроенная строковая ячейка повреждена.")
                    text = _rich_text(inline)
                    add_surface(f"sheet[{sheet.index}]!{address}", text, "inline_cell",
                                sheet_index=sheet.index, cell=cell, text_container=inline)
                elif cell_type == "str":
                    if value is None or inline is not None:
                        _err("INVALID_XLSX", "Строковая ячейка XLSX повреждена.")
                    add_surface(f"sheet[{sheet.index}]!{address}", value.text or "", "str_cell",
                                sheet_index=sheet.index, cell=cell, value_node=value)
                elif cell_type in (None, "n", "b", "d", "e"):
                    if inline is not None:
                        _err("INVALID_XLSX", "Ячейка XLSX содержит неверный тип данных.")
                    if cell_type in ("b", "d", "e") and value is None:
                        _err("INVALID_XLSX", "Ячейка XLSX повреждена.")
                    if cell_type == "b" and (value.text or "") not in ("0", "1"):
                        _err("INVALID_XLSX", "Логическая ячейка XLSX повреждена.")
                else:
                    _err("UNSUPPORTED_CELL_TYPE", "Книга содержит неподдерживаемый тип ячейки.")
                for node in cell.iter():
                    if _local(node.tag).lower() in ("formula", "formula1", "formula2"):
                        _err("XLSX_FORMULA", "Формулы XLSX не поддерживаются.")

    if shared_path:
        # Shared entries not referenced by cells are discarded on output.
        pass
    elif shared_use:
        _err("INVALID_XLSX", "Книга ссылается на отсутствующую таблицу строк.")

    # Private-looking text in package metadata-like fields is not silently copied.
    ignored_cell_text_tags = {TAG_V, TAG_IS, TAG_T}
    for path, tree in trees.items():
        if path in ("xl/workbook.xml", "xl/sharedStrings.xml") or _SHEET_PART.fullmatch(path):
            continue
        if path in ("[Content_Types].xml", "_rels/.rels", "xl/_rels/workbook.xml.rels"):
            for node in tree.iter():
                if node.tag == TAG_REL and node.get("Type", "").endswith("/hyperlink"):
                    continue
                if node.text and node.text.strip():
                    _check_aux_text(node)
                for key, val in node.attrib.items():
                    if key != "_resolved_target" and val:
                        _check_aux_text(ET.Element("aux", {key: val}))
        elif _SHEET_RELS.fullmatch(path):
            for node in tree.iter():
                if node.get("Type", "").endswith("/hyperlink"):
                    continue
                for val in node.attrib.values():
                    _check_aux_text(ET.Element("aux", {"value": val}))
        else:
            # Styles and themes are copied only after every stored string is checked.
            _check_aux_subtree(tree)

    # Check formula tags outside worksheets too, including metadata that may survive.
    for path, tree in trees.items():
        if path.startswith("docProps/") or _COMMENT_PART.fullmatch(path):
            continue
        if any(_local(node.tag).lower() in ("externalreferences", "oleobjects", "controls")
               for node in tree.iter()):
            _err("UNSUPPORTED_XLSX_FEATURE", "Книга содержит объект или внешние данные.")
        if any(_local(node.tag).lower() in ("formula", "formula1", "formula2")
               for node in tree.iter()):
            _err("XLSX_FORMULA", "Формулы XLSX не поддерживаются.")

    removable = {"docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"}
    removable.update(name for name in names if _COMMENT_PART.fullmatch(name))
    for name, root in sheet_rels.items():
        for rel in list(root):
            if rel.get("Type", "").endswith("/hyperlink"):
                continue
            removable.add(rel.get("_resolved_target", ""))
    removable.discard("")
    # Every ordinary part is reachable from the workbook; only policy-deleted
    # properties and comment assets may be orphaned.
    rels_parts = {name for name in names if name.endswith(".rels")}
    rels_parts -= {"_rels/.rels", "xl/_rels/workbook.xml.rels"}
    referenced = set(relationship_targets)
    referenced.update(name for name in names if name.endswith(".rels"))
    referenced.update({"[Content_Types].xml", "_rels/.rels", "xl/_rels/workbook.xml.rels"})
    for name in names - removable:
        if name not in referenced:
            _err("ORPHAN_XLSX_PART", "Книга содержит несвязанную часть XLSX.")

    # Ensure no unsupported external-workbook, drawing, media, or embedded parts
    # made it through the allowlist and relation checks.
    if any(name.startswith(("xl/externalLinks/", "xl/media/", "xl/charts/",
                            "xl/embeddings/", "xl/drawings/")) and name not in removable
           for name in names):
        _err("UNSUPPORTED_XLSX_FEATURE", "Книга содержит рисунок, диаграмму или встроенный объект.")

    return _Package(parts, trees, workbook, workbook_rels, root_rels, content_types,
                    sheets, shared_items, surfaces, surface_refs, removable,
                    sheet_rels, shared_path, total_chars, deadline)


def _validated_edits(package: _Package, edits: list[dict]) -> dict[str, list[tuple[int, int, str]]]:
    if not isinstance(edits, list) or len(edits) > MAX_SURFACES * 10:
        _err("EDIT_INVALID", "Список диапазонов XLSX неверен.")
    grouped: dict[str, list[tuple[int, int, str]]] = {}
    for item in edits:
        if not isinstance(item, dict) or set(item) != {"surface_id", "start", "end", "replacement"}:
            _err("EDIT_INVALID", "Диапазон XLSX имеет неверный состав полей.")
        sid, start, end, replacement = (item["surface_id"], item["start"],
                                         item["end"], item["replacement"])
        if (not isinstance(sid, str) or sid not in package.surface_refs
                or type(start) is not int or type(end) is not int or start < 0 or end <= start
                or not isinstance(replacement, str) or not replacement or len(replacement) > 512
                or "\x00" in replacement or any(0xD800 <= ord(ch) <= 0xDFFF for ch in replacement)):
            _err("EDIT_INVALID", "Диапазон XLSX неверен.")
        text = package.surface_refs[sid].surface["text"]
        if end > len(text) or not text[start:end].strip():
            _err("EDIT_INVALID", "Диапазон XLSX выходит за границы строки.")
        grouped.setdefault(sid, []).append((start, end, replacement))
    for sid, spans in grouped.items():
        spans.sort()
        previous = 0
        for start, end, _replacement in spans:
            if start < previous:
                _err("EDIT_INVALID", "Диапазоны XLSX пересекаются.")
            previous = end
    return grouped


def _apply_plain(text: str, spans: list[tuple[int, int, str]]) -> str:
    out = text
    for start, end, replacement in reversed(spans):
        out = out[:start] + replacement + out[end:]
    return out


def _styled_chars(container: ET.Element):
    rich, segments = _rich_segments(container)
    chars: list[tuple[str, ET.Element | None, tuple | None]] = []
    for text, rpr in segments:
        key = _canon(rpr) if rpr is not None else None
        chars.extend((ch, rpr, key) for ch in text)
    return rich, chars


def _set_text_node(node: ET.Element, text: str) -> None:
    node.text = text
    space_attr = _tag(XML_NS, "space")
    if text and (text[0].isspace() or text[-1].isspace()):
        node.set(space_attr, "preserve")
    elif space_attr in node.attrib:
        del node.attrib[space_attr]


def _apply_rich(container: ET.Element, spans: list[tuple[int, int, str]]) -> None:
    rich, chars = _styled_chars(container)
    if not rich:
        text = "".join(item[0] for item in chars)
        new_text = _apply_plain(text, spans)
        for child in list(container):
            container.remove(child)
        node = ET.SubElement(container, TAG_T)
        _set_text_node(node, new_text)
        return
    current = [(ch, deepcopy(rpr), key) for ch, rpr, key in chars]
    for start, end, replacement in reversed(spans):
        if end > len(current):
            _err("EDIT_INVALID", "Диапазон XLSX выходит за границы строки.")
        template = current[start][1]
        key = current[start][2]
        current[start:end] = [(ch, deepcopy(template), key) for ch in replacement]
    for child in list(container):
        container.remove(child)
    groups: list[tuple[list[str], ET.Element | None, tuple | None]] = []
    for ch, rpr, key in current:
        if groups and groups[-1][2] == key:
            groups[-1][0].append(ch)
        else:
            groups.append(([ch], deepcopy(rpr), key))
    if not groups:
        groups = [([], None, None)]
    for text_chars, rpr, _key in groups:
        run = ET.SubElement(container, TAG_R)
        if rpr is not None:
            run.append(rpr)
        node = ET.SubElement(run, TAG_T)
        _set_text_node(node, "".join(text_chars))


def _expected_surfaces(package: _Package, grouped: dict[str, list[tuple[int, int, str]]]):
    result = {}
    names = []
    for surface in package.surfaces:
        sid = surface["id"]
        ref = package.surface_refs[sid]
        if ref.kind == "sheet_name":
            spans = [(start, end, replacement.translate(str.maketrans({"[": "【", "]": "】"})))
                     for start, end, replacement in grouped.get(sid, [])]
            text = _apply_plain(surface["text"], spans)
            _validate_sheet_name(text)
            names.append(text.casefold())
        else:
            text = _apply_plain(surface["text"], grouped.get(sid, []))
        result[sid] = text
    if len(set(names)) != len(names):
        _err("SHEET_NAME_COLLISION", "Скрытие создаёт совпадающие имена листов.")
    return result


def _verify_expected_surfaces(package: _Package,
                              grouped: dict[str, list[tuple[int, int, str]]]):
    """Verifier-side projection, including Excel-safe sheet-label brackets."""
    expected: dict[str, str] = {}
    projected_names: set[str] = set()
    bracket_map = {"[": "【", "]": "】"}
    for surface in package.surfaces:
        sid = surface["id"]
        text = surface["text"]
        replacements = grouped.get(sid, [])
        is_sheet_name = package.surface_refs[sid].kind == "sheet_name"
        if replacements:
            pieces = list(text)
            for start, end, replacement in reversed(replacements):
                token = replacement.translate(str.maketrans(bracket_map)) if is_sheet_name else replacement
                pieces[start:end] = list(token)
            text = "".join(pieces)
        if is_sheet_name:
            _validate_sheet_name(text)
            folded = text.casefold()
            if folded in projected_names:
                _err("SHEET_NAME_COLLISION", "Скрытие создаёт совпадающие имена листов.")
            projected_names.add(folded)
        expected[sid] = text
    return expected


def _strip_hyperlinks(sheet_root: ET.Element) -> None:
    for parent in sheet_root.iter():
        for child in list(parent):
            if _local(child.tag) in ("hyperlinks", "legacyDrawing"):
                parent.remove(child)


def _edit_package(package: _Package, grouped: dict[str, list[tuple[int, int, str]]], expected: dict[str, str]) -> None:
    # Replace workbook sheet names in place after the independent limit/collision check.
    for sheet in package.sheets:
        sid = next(surface["id"] for surface in package.surfaces
                   if package.surface_refs[surface["id"]].kind == "sheet_name"
                   and package.surface_refs[surface["id"]].sheet_index == sheet.index)
        sheet.name_node.set("name", expected[sid])

    for sid, spans in grouped.items():
        ref = package.surface_refs[sid]
        if ref.kind == "sheet_name":
            continue
        if ref.kind == "shared_cell":
            if ref.cell is None or ref.string_index is None:
                _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
            cell = ref.cell
            container = deepcopy(package.shared_items[ref.string_index])
            container.tag = TAG_IS
            _apply_rich(container, spans)
            for child in list(cell):
                cell.remove(child)
            cell.set("t", "inlineStr")
            cell.append(container)
        elif ref.kind == "inline_cell":
            if ref.text_container is None:
                _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
            _apply_rich(ref.text_container, spans)
        elif ref.kind == "str_cell":
            if ref.value_node is None:
                _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
            ref.value_node.text = expected[sid]
        else:
            _err("EDIT_INVALID", "Диапазон XLSX нельзя изменить.")

    # Remove comment and hyperlink relationships and all metadata properties.
    drop_rel_types = {
        CORE_PROPERTIES_REL, REL_BASE + "extended-properties",
        REL_BASE + "custom-properties", REL_BASE + "hyperlink",
        REL_BASE + "comments", REL_BASE + "vmlDrawing",
        REL_BASE + "threadedComment", REL_BASE + "person",
    }
    _clean_rels_node(package.root_rels, drop_rel_types)
    _clean_rels_node(package.workbook_rels, drop_rel_types)
    for path, root in package.sheet_rels.items():
        _clean_rels_node(root, drop_rel_types)
    for sheet in package.sheets:
        _strip_hyperlinks(sheet.root)

    defined_names = package.workbook.find(_tag(MAIN_NS, "definedNames"))
    if defined_names is not None:
        package.workbook.remove(defined_names)

    # Rebuild shared strings from entries still referenced by unedited cells.
    if package.shared_path:
        references: dict[int, int] = {}
        for sheet in package.sheets:
            for cell in sheet.root.iter(TAG_C):
                if cell.get("t") == "s":
                    value = cell.find(TAG_V)
                    if value is None or not _NATURAL.fullmatch(value.text or ""):
                        _err("VERIFY_FAILED", "Ссылка на строку XLSX повреждена.")
                    old_index = int(value.text or "")
                    references[old_index] = references.get(old_index, 0) + 1
        ordered = sorted(references)
        remap = {old: new for new, old in enumerate(ordered)}
        for sheet in package.sheets:
            for cell in sheet.root.iter(TAG_C):
                if cell.get("t") == "s":
                    value = cell.find(TAG_V)
                    value.text = str(remap[int(value.text or "")])
        sst = package.trees[package.shared_path]
        for child in list(sst):
            sst.remove(child)
        for old in ordered:
            sst.append(deepcopy(package.shared_items[old]))
        sst.set("count", str(sum(references.values())))
        sst.set("uniqueCount", str(len(ordered)))

    # No hidden, unsupported package entries can be carried to the output.
    for path in package.drop_parts:
        package.parts.pop(path, None)
        package.trees.pop(path, None)
    for path, tree in list(package.trees.items()):
        if path.endswith(".rels") and not list(tree) and path not in ("_rels/.rels", "xl/_rels/workbook.xml.rels"):
            package.parts.pop(path, None)
            package.trees.pop(path, None)

    # Remove content type declarations only for removed overrides. Defaults stay
    # harmless and make output reconstruction independent from ZIP member order.
    removed = set(package.drop_parts) | {path for path in package.parts if path.endswith(".rels")
                                         and path not in package.trees}
    for child in list(package.content_types):
        if child.tag == TAG_OVERRIDE and child.get("PartName", "").lstrip("/") in removed:
            package.content_types.remove(child)


def _xml_bytes(root: ET.Element) -> bytes:
    try:
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    except (TypeError, ValueError):
        _err("VERIFY_FAILED", "Не удалось сформировать безопасный XLSX.")


def _build_output(package: _Package) -> bytes:
    stream = BytesIO()
    try:
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in sorted(package.parts):
                data = _xml_bytes(package.trees[path]) if path in package.trees else package.parts[path]
                info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                zf.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
        _err("VERIFY_FAILED", "Не удалось сформировать безопасный XLSX.")
    return stream.getvalue()


def _sheet_signature(package: _Package, sheet: _Sheet, expected: dict[str, str] | None):
    sid_by_cell: dict[str, str] = {}
    for sid, ref in package.surface_refs.items():
        if ref.kind in ("shared_cell", "inline_cell", "str_cell") and ref.sheet_index == sheet.index:
            assert ref.cell is not None
            sid_by_cell[ref.cell.get("r", "")] = sid

    def visit(node: ET.Element):
        if node.tag == TAG_C:
            address = node.get("r", "")
            sid = sid_by_cell.get(address)
            cell_type = node.get("t")
            if cell_type in ("s", "inlineStr", "str"):
                if sid is None:
                    _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
                if cell_type == "s":
                    value = node.find(TAG_V)
                    if value is None or not _NATURAL.fullmatch(value.text or ""):
                        _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
                    index = int(value.text or "")
                    if index >= len(package.shared_items):
                        _err("VERIFY_FAILED", "Ячейка XLSX ссылается на отсутствующий текст.")
                    text = _rich_text(package.shared_items[index])
                    style = _rich_signature(package.shared_items[index])
                elif cell_type == "inlineStr":
                    inline = node.find(TAG_IS)
                    if inline is None:
                        _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
                    text = _rich_text(inline)
                    style = _rich_signature(inline)
                else:
                    value = node.find(TAG_V)
                    text = value.text or "" if value is not None else ""
                    style = ("plain", text)
                if expected is not None:
                    wanted = expected[sid]
                    # Rich style is checked separately against an expected style
                    # projection below; this text check catches all stored values.
                    if text != wanted:
                        _err("VERIFY_FAILED", "Скрытый текст XLSX отличается от ожидаемого.")
                attrs = tuple(sorted((key, val) for key, val in node.attrib.items() if key != "t"))
                return ("cell-text", attrs, text, style, node.tail)
            attrs = tuple(sorted(node.attrib.items()))
            return ("cell-value", attrs, tuple(visit(child) for child in node), node.text, node.tail)
        if _local(node.tag) in ("hyperlinks", "legacyDrawing"):
            return None
        children = tuple(item for child in node if (item := visit(child)) is not None)
        return (node.tag, tuple(sorted(node.attrib.items())), node.text, node.tail, children)

    return visit(sheet.root)


def _expected_rich_for_surface(source: _Package, sid: str, spans: list[tuple[int, int, str]]):
    ref = source.surface_refs[sid]
    if ref.kind == "shared_cell":
        return _rich_signature(source.shared_items[ref.string_index])
    if ref.kind == "inline_cell":
        return _rich_signature(ref.text_container)
    return ("plain", source.surface_refs[sid].surface["text"])


def _projected_signature(package: _Package, sheet: _Sheet,
                         expected: dict[str, str] | None = None,
                         grouped: dict[str, list[tuple[int, int, str]]] | None = None):
    sid_by_cell = {}
    for sid, ref in package.surface_refs.items():
        if ref.kind in ("shared_cell", "inline_cell", "str_cell") and ref.sheet_index == sheet.index:
            sid_by_cell[ref.cell.get("r", "")] = sid

    def visit(node):
        if node.tag == TAG_C:
            address = node.get("r", "")
            sid = sid_by_cell.get(address)
            kind = node.get("t")
            attrs = tuple(sorted((key, value) for key, value in node.attrib.items()
                                 if key != "t"))
            if kind in ("s", "inlineStr", "str"):
                if sid is None:
                    _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
                if kind == "s":
                    v = node.find(TAG_V)
                    if v is None or not _NATURAL.fullmatch(v.text or ""):
                        _err("VERIFY_FAILED", "Ячейка XLSX не прошла проверку.")
                    index = int(v.text or "")
                    if index >= len(package.shared_items):
                        _err("VERIFY_FAILED", "Ячейка XLSX ссылается на отсутствующий текст.")
                    text = _rich_text(package.shared_items[index])
                    richsig = _rich_signature(package.shared_items[index])
                elif kind == "inlineStr":
                    inline = node.find(TAG_IS)
                    if inline is None:
                        _err("VERIFY_FAILED", "Ячейка XLSX повреждена.")
                    text = _rich_text(inline)
                    richsig = _rich_signature(inline)
                else:
                    v = node.find(TAG_V)
                    text = (v.text or "") if v is not None else ""
                    richsig = ("plain", text)
                if expected is not None and text != expected[sid]:
                    _err("VERIFY_FAILED", "Скрытый текст XLSX отличается от ожидаемого.")
                desired = (expected[sid] if expected is not None else
                           _apply_plain(text, (grouped or {}).get(sid, [])))
                if expected is None and grouped and sid in grouped:
                    spans = grouped[sid]
                    # Calculate projected rich styles without invoking the writer.
                    ref = package.surface_refs[sid]
                    container = (package.shared_items[ref.string_index] if ref.kind == "shared_cell"
                                 else ref.text_container)
                    if container is not None:
                        rich, chars = _styled_chars(container)
                        if rich:
                            current = [(ch, _canon(rpr) if rpr is not None else None)
                                       for ch, rpr, _key in chars]
                            for start, end, replacement in reversed(spans):
                                style = current[start][1]
                                current[start:end] = [(ch, style) for ch in replacement]
                            packed = []
                            for ch, style in current:
                                if packed and packed[-1][1] == style:
                                    packed[-1] = (packed[-1][0] + ch, style)
                                else:
                                    packed.append((ch, style))
                            richsig = ("rich", tuple(packed))
                        else:
                            richsig = ("plain", desired)
                return ("text-cell", attrs, desired,
                        richsig, node.tail)
            value = node.find(TAG_V)
            return ("typed-cell", tuple(sorted(node.attrib.items())),
                    None if value is None else value.text, node.text, node.tail)
        if _local(node.tag) in ("hyperlinks", "legacyDrawing"):
            return None
        children = tuple(item for child in node if (item := visit(child)) is not None)
        return (node.tag, tuple(sorted(node.attrib.items())), node.text, node.tail, children)

    return visit(sheet.root)


def _part_signature(package: _Package, path: str, expected_names: dict[int, str] | None = None):
    root = package.trees.get(path)
    if root is None:
        return None
    if path == "xl/workbook.xml":
        copy_root = deepcopy(root)
        defined = copy_root.find(_tag(MAIN_NS, "definedNames"))
        if defined is not None:
            copy_root.remove(defined)
        if expected_names is not None:
            sheet_nodes = copy_root.find(_tag(MAIN_NS, "sheets"))
            for index, node in enumerate(sheet_nodes if sheet_nodes is not None else []):
                node.set("name", expected_names[index])
        return _canon(copy_root)
    if path == "[Content_Types].xml":
        defaults, overrides = _content_type_maps(root)
        return (tuple(sorted(defaults.items())), tuple(sorted(overrides.items())))
    if path == "xl/sharedStrings.xml":
        return None
    if path.endswith(".rels"):
        # Ignore policy-deleted links, and compare the retained relationships.
        removable = {REL_BASE + "hyperlink", CORE_PROPERTIES_REL,
                     REL_BASE + "extended-properties", REL_BASE + "custom-properties",
                     REL_BASE + "comments", REL_BASE + "vmlDrawing",
                     REL_BASE + "threadedComment", REL_BASE + "person"}
        kept = []
        for child in root:
            if child.get("Type") in removable:
                continue
            rel_copy = deepcopy(child)
            rel_copy.attrib.pop("_resolved_target", None)
            kept.append(_canon(rel_copy))
        return tuple(sorted(kept, key=repr))
    return _canon(root)


def _verify_structure(source: _Package, output: _Package,
                      expected: dict[str, str], grouped: dict[str, list[tuple[int, int, str]]]) -> None:
    expected_parts = set(source.parts) - set(source.drop_parts)
    # Relationship parts that only carried removed comments or hyperlinks vanish.
    for path, tree in source.sheet_rels.items():
        remaining = [child for child in tree if not child.get("Type", "").endswith((
            "/hyperlink", "/comments", "/vmlDrawing", "/threadedComment", "/person"))]
        if not remaining:
            expected_parts.discard(path)
    if set(output.parts) != expected_parts:
        _err("VERIFY_FAILED", "Состав частей XLSX отличается от ожидаемого.")

    expected_names = {}
    for sheet in source.sheets:
        sid = next(sid for sid, ref in source.surface_refs.items()
                   if ref.kind == "sheet_name" and ref.sheet_index == sheet.index)
        expected_names[sheet.index] = expected[sid]
    if len(output.sheets) != len(source.sheets):
        _err("VERIFY_FAILED", "Число листов XLSX изменилось.")

    # Per-cell comparison verifies both visible text and rich-run styling. A
    # separate tree signature checks layout, cell attributes, hidden states,
    # dimensions, styles, formulas, and all non-cell worksheet data.
    output_by_path = {sheet.path: sheet for sheet in output.sheets}
    for src_sheet, out_sheet in zip(source.sheets, output.sheets):
        if src_sheet.path != out_sheet.path:
            _err("VERIFY_FAILED", "Порядок или идентичность листов XLSX изменились.")
        src = _projected_signature(source, src_sheet, grouped=grouped)
        out = _projected_signature(output, out_sheet, expected=expected)
        if src != out:
            _err("VERIFY_FAILED", "Структура ячеек XLSX отличается от ожидаемой.")

    for path in expected_parts:
        if path == "xl/sharedStrings.xml":
            # Every output string is referenced. Cell-level signatures above
            # independently check visible values and rich-run formatting.
            shared = output.shared_items
            refs = set()
            for sheet in output.sheets:
                for cell in sheet.root.iter(TAG_C):
                    if cell.get("t") == "s":
                        value = cell.find(TAG_V)
                        refs.add(int(value.text or ""))
            if refs != set(range(len(shared))):
                _err("VERIFY_FAILED", "В выходном файле остались неиспользуемые строки.")
            continue
        if _SHEET_PART.fullmatch(path):
            continue
        if _SHEET_RELS.fullmatch(path) and path not in output.parts:
            continue
        if path == "[Content_Types].xml":
            src_defaults, src_overrides = _content_type_maps(source.content_types)
            expected_overrides = {key: value for key, value in src_overrides.items()
                                  if key not in source.drop_parts}
            out_defaults, out_overrides = _content_type_maps(output.content_types)
            if (src_defaults != out_defaults or expected_overrides != out_overrides):
                _err("VERIFY_FAILED", "Типы содержимого XLSX изменились неожиданно.")
            continue
        src_sig = _part_signature(source, path, expected_names)
        out_sig = _part_signature(output, path)
        if src_sig != out_sig:
            _err("VERIFY_FAILED", "Содержимое части XLSX изменилось неожиданно.")

    # The source rich style projection above needs selected ranges applied to
    # each original rich run. Check those edited surfaces explicitly.
    for sid, spans in grouped.items():
        ref = source.surface_refs[sid]
        if ref.kind not in ("shared_cell", "inline_cell"):
            continue
        source_container = (source.shared_items[ref.string_index] if ref.kind == "shared_cell"
                            else ref.text_container)
        output_ref = output.surface_refs.get(sid)
        if output_ref is None:
            _err("VERIFY_FAILED", "Строковое поле XLSX исчезло.")
        output_container = (output.shared_items[output_ref.string_index]
                            if output_ref.kind == "shared_cell" else output_ref.text_container)
        if output_ref.kind == "str_cell":
            expected_style = ("plain", expected[sid])
            actual_style = ("plain", output_ref.surface["text"])
        else:
            expected_style = _rich_signature(output_container) if source_container is None else None
            # Calculate the expected styled text from the source independently
            # of the writer's XML tree mutations.
            rich, chars = _styled_chars(source_container)
            if not rich:
                expected_style = ("plain", expected[sid])
            else:
                current = [(ch, _canon(rpr) if rpr is not None else None)
                           for ch, rpr, _key in chars]
                for start, end, replacement in reversed(spans):
                    style = current[start][1]
                    current[start:end] = [(ch, style) for ch in replacement]
                packed = []
                for ch, style in current:
                    if packed and packed[-1][1] == style:
                        packed[-1] = (packed[-1][0] + ch, style)
                    else:
                        packed.append((ch, style))
                expected_style = ("rich", tuple(packed))
            actual_style = _rich_signature(output_container) if output_container is not None else None
        if expected_style != actual_style:
            _err("VERIFY_FAILED", "Форматирование строкового поля XLSX изменилось неожиданно.")


def inspect(raw: bytes, source_name: str) -> dict:
    """Read workbook surfaces without writing or returning source paths."""
    try:
        package = _parse_package(raw, source_name)
        return {"profile": PROFILE, "surfaces": package.surfaces,
                "declared_losses": list(DECLARED_LOSSES), "warnings": list(WARNINGS),
                "block_codes": []}
    except EngineError as exc:
        return {"profile": PROFILE, "surfaces": [],
                "declared_losses": list(DECLARED_LOSSES), "warnings": [],
                "block_codes": [exc.code]}


def render(raw: bytes, source_name: str, edits: list[dict]) -> bytes:
    """Create a fresh XLSX package containing only the bounded clean profile."""
    package = _parse_package(raw, source_name)
    grouped = _validated_edits(package, edits)
    expected = _expected_surfaces(package, grouped)
    _edit_package(package, grouped, expected)
    return _build_output(package)


def verify(raw: bytes, source_name: str, output: bytes, edits: list[dict]) -> dict:
    """Independently reopen and compare the staged XLSX to the source projection."""
    try:
        source = _parse_package(raw, source_name)
        grouped = _validated_edits(source, edits)
        expected = _verify_expected_surfaces(source, grouped)
        actual = _parse_package(output, "verified.xlsx")
        if len(source.surfaces) != len(actual.surfaces):
            _err("VERIFY_FAILED", "Число строковых полей XLSX изменилось.")
        for before, after in zip(source.surfaces, actual.surfaces):
            if (before["id"] != after["id"] or before["location"] != after["location"]
                    or expected[before["id"]] != after["text"]):
                _err("VERIFY_FAILED", "Скрытый текст XLSX отличается от ожидаемого.")
        _verify_structure(source, actual, expected, grouped)
        from .pii_rules import candidates
        residuals = sum(len(candidates(surface["text"])) for surface in actual.surfaces)
        return {"residual_findings": residuals}
    except EngineError as exc:
        if exc.code == "VERIFY_FAILED":
            raise
        raise EngineError("VERIFY_FAILED", "Не удалось независимо проверить результат XLSX.") from exc
    except Exception as exc:
        raise EngineError("VERIFY_FAILED", "Не удалось независимо проверить результат XLSX.") from exc
