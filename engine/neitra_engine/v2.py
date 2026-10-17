"""Experimental v2 DOCX snapshot gate and verified Word-text-to-TXT exporter.

DOCX inventory, extraction, and export stay separate from TXT v1. Export is
limited to the explicit ``docx.word-text-to-txt.v2`` profile and fails closed
when any required part or ZIP/OPC structure remains uninspected.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile
from typing import Any
import uuid
import zipfile

from .core import _findings as detect_findings, EngineError
from .docx_minimal import (
    DocxInspection,
    DocxInspectionError,
    TextSegment,
    inspect_docx,
    verify_minimal_text_projection,
)
from .replacement_labels import (
    LABELS_MODE,
    MASK_MODE,
    plan_replacement_labels,
    valid_replacement_mode,
)

V = 2
PROFILE = "docx.inventory-only.v1"
OUTPUT_PROFILE = "docx.word-text-to-txt.v2"
LOSS_POLICY = "docx-to-plain-text.v1"
MAX_SOURCE_BYTES = 10 * 1024 * 1024
HEX_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class V2Error(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(code: str, message: str) -> None:
    raise V2Error(code, message)


def _object(value: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        _fail("INVALID_REQUEST", "Некорректные поля запроса.")
    return value


def _absolute(value: Any) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        _fail("INVALID_REQUEST", "Требуется абсолютный путь.")
    return Path(value)


def _hash(value: Any) -> str:
    if not isinstance(value, str) or HEX_SHA256.fullmatch(value) is None:
        _fail("INVALID_REQUEST", "Некорректный контрольный хеш.")
    return value


def _decisions(value: Any) -> dict[str, str]:
    if not isinstance(value, list):
        _fail("INVALID_DECISIONS", "Некорректный список решений.")
    decisions: dict[str, str] = {}
    for item in value:
        entry = _object(item, {"id", "action"})
        if not isinstance(entry["id"], str) or not entry["id"]:
            _fail("INVALID_DECISIONS", "Некорректный список решений.")
        if entry["action"] not in ("redact", "keep") or entry["id"] in decisions:
            _fail("INVALID_DECISIONS", "Некорректный список решений.")
        decisions[entry["id"]] = entry["action"]
    return decisions


def _source_name(value: Any) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or "\x00" in value:
        _fail("INVALID_SOURCE_NAME", "Некорректное имя исходного файла.")
    if (
        any(char in value for char in "/\\<>:\"|?*")
        or any(ord(char) < 32 for char in value)
        or value.endswith((" ", "."))
        or PurePosixPath(value).name != value
        or PureWindowsPath(value).name != value
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or PureWindowsPath(value).drive
    ):
        _fail("INVALID_SOURCE_NAME", "Имя исходного файла должно быть одним именем DOCX.")
    if not value.lower().endswith(".docx") or len(value) <= len(".docx"):
        _fail("UNSUPPORTED_PROFILE", "Профиль файла не поддерживается.")
    return value


def _source_snapshot(source_name: Any, encoded: Any) -> tuple[bytes, str, str]:
    name = _source_name(source_name)
    if not isinstance(encoded, str):
        _fail("INVALID_REQUEST", "Некорректные байты исходного файла.")
    max_encoded = 4 * ((MAX_SOURCE_BYTES + 2) // 3)
    if len(encoded) > max_encoded:
        _fail("RESOURCE_LIMIT", "Файл превышает ограничение обработки.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise V2Error("INVALID_REQUEST", "Некорректные байты исходного файла.") from exc
    if base64.b64encode(raw).decode("ascii") != encoded:
        _fail("INVALID_REQUEST", "Некорректное кодирование исходного файла.")
    if len(raw) > MAX_SOURCE_BYTES:
        _fail("RESOURCE_LIMIT", "Файл превышает ограничение обработки.")
    return raw, hashlib.sha256(raw).hexdigest(), name


def _node(
    *, ident: str, parent: str | None, path: str, ordinal: int,
    kind: str, declared: str | None, detected: str | None,
    size: int | None, digest: str | None, visibility: str,
    coverage: str, code: str | None,
    extractor: str = "docx.inventory-gate.v1",
) -> dict[str, Any]:
    return {
        "id": ident, "parent_id": parent, "structural_path": path,
        "ordinal": ordinal, "kind": kind, "declared_type": declared,
        "detected_type": detected, "size": size, "sha256": digest,
        "visibility": visibility, "coverage": coverage,
        "extractor": extractor, "block_code": code, "links": [],
    }


def _digest(manifest: dict[str, Any]) -> str:
    # Stable for identical input bytes and inventory policy. Never log this
    # projection: structural paths may themselves reveal personal data.
    projection = {
        "schema": manifest["schema"], "extractor": "docx.inventory-gate.v1",
        "nodes": sorted(manifest["nodes"], key=lambda n: (n["structural_path"], n["ordinal"])),
    }
    serialized = json.dumps(projection, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _inspect(raw: bytes) -> DocxInspection:
    try:
        return inspect_docx(raw)
    except DocxInspectionError as exc:
        # The code names contain no source text or path.
        raise V2Error(exc.code, "Структура DOCX не прошла проверку.") from exc


def _verified_inventory(
    inspection: DocxInspection, raw: bytes, source_name: str,
) -> tuple[dict[str, Any], list[dict[str, str]], list[str]]:
    """Project inspected parts into the public transient v2 shape."""
    root = _node(
        ident="root", parent=None, path="/", ordinal=0, kind="container",
        declared="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        detected="opc.docx", size=len(raw), digest=inspection.source_sha256,
        visibility="unknown", coverage="inspected", code=None,
    )
    filename = _node(
        ident="source-name", parent="root", path="/source-filename", ordinal=0,
        kind="filename", declared="text", detected="unicode_text",
        size=len(source_name.encode("utf-8")), digest=None, visibility="metadata",
        coverage="excluded_by_policy", code=None,
        extractor="generic-output-name.v1",
    )
    nodes = [root, filename]
    id_by_path: dict[str, str] = {}
    counts: dict[str, int] = {}
    uninspected: list[dict[str, str]] = []
    codes = {block.code for block in inspection.blockers}
    blockers_by_path: dict[str, list[str]] = {}
    for blocker in inspection.blockers:
        if blocker.part_path:
            blockers_by_path.setdefault(blocker.part_path, []).append(blocker.code)
    if "ZIP_LAYOUT_UNINSPECTED" in codes:
        nodes.append(_node(
            ident="zip-layout", parent="root", path="/zip-structure", ordinal=0,
            kind="unindexed_bytes_or_zip_structure", declared=None, detected=None,
            size=None, digest=None, visibility="unknown", coverage="opaque",
            code="ZIP_LAYOUT_UNINSPECTED",
        ))
        uninspected.append({"surface_id": "zip-layout", "code": "ZIP_LAYOUT_UNINSPECTED"})
    if "ZIP_COMMENT_UNREVIEWED" in codes:
        uninspected.append({"surface_id": "zip-comment", "code": "ZIP_COMMENT_UNREVIEWED"})
    for index, part in enumerate(inspection.parts):
        ordinal = counts.get(part.path, 0)
        counts[part.path] = ordinal + 1
        ident = f"zip-{index}"
        id_by_path.setdefault(part.path, ident)
        reason = part.block_code or next(iter(blockers_by_path.get(part.path, ())), None)
        coverage = ("opaque" if reason else
                    "excluded_by_policy" if part.coverage == "excluded_by_policy" else
                    "inspected" if part.coverage in ("strict_text", "structural") else "opaque")
        nodes.append(_node(
            ident=ident, parent="root", path="/" + part.path, ordinal=ordinal,
            kind="zip_entry", declared=None, detected=f"docx.{part.role}",
            size=part.size, digest=part.sha256,
            visibility="visible" if part.role in ("body", "header", "footer", "notes", "comments") else "metadata",
            coverage=coverage, code=reason,
        ))
        if reason:
            uninspected.append({"surface_id": ident, "code": reason})
            codes.add(reason)
    for index, relation in enumerate(inspection.relationships):
        parent_path = relation.source_path or "_rels/.rels"
        source_id = id_by_path.get(parent_path, "root")
        target_id = id_by_path.get(relation.target_path or "")
        rel_id = f"rel-{index}"
        node = _node(
            ident=rel_id, parent=source_id, path=f"/{parent_path}#relationship[{index}]",
            ordinal=index, kind="relationship", declared=relation.kind,
            detected=relation.kind, size=None, digest=None, visibility="metadata",
            coverage="inspected" if relation.block_code is None else "opaque",
            code=relation.block_code,
        )
        node["links"] = [{
            "target_id": target_id,
            "external_target": relation.external_target,
            "status": "external" if relation.external_target else (
                "resolved" if target_id else "unresolved"
            ),
        }]
        nodes.append(node)
        if node["block_code"]:
            uninspected.append({"surface_id": rel_id, "code": node["block_code"]})
            codes.add(node["block_code"])
    represented = {(entry["surface_id"], entry["code"]) for entry in uninspected}
    for blocker in inspection.blockers:
        surface_id = (id_by_path.get(blocker.part_path, "root")
                      if blocker.part_path else
                      "zip-comment" if blocker.code == "ZIP_COMMENT_UNREVIEWED" else
                      "zip-layout" if blocker.code == "ZIP_LAYOUT_UNINSPECTED" else "root")
        marker = (surface_id, blocker.code)
        if marker not in represented:
            uninspected.append({"surface_id": surface_id, "code": blocker.code})
            represented.add(marker)
    # ZIP comments and extra fields must not disappear behind a successful
    # entry count. Strict eligibility already rejects all such fields.
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.comment:
            nodes.append(_node(
                ident="zip-comment", parent="root", path="/zip-comment", ordinal=0,
                kind="archive_comment", declared="bytes", detected=None,
                size=len(archive.comment), digest=hashlib.sha256(archive.comment).hexdigest(),
                visibility="metadata", coverage="opaque", code="ZIP_COMMENT_UNREVIEWED",
            ))
            uninspected.append({"surface_id": "zip-comment", "code": "ZIP_COMMENT_UNREVIEWED"})
            codes.add("ZIP_COMMENT_UNREVIEWED")
        for index, info in enumerate(archive.infolist()):
            for field, value in (("extra", info.extra), ("comment", info.comment)):
                if not value:
                    continue
                ident = f"zip-{index}-{field}"
                nodes.append(_node(
                    ident=ident, parent=f"zip-{index}",
                    path=f"/{info.filename}#{field}", ordinal=index,
                    kind=f"zip_{field}", declared="bytes", detected=None,
                    size=len(value), digest=hashlib.sha256(value).hexdigest(),
                    visibility="metadata", coverage="opaque", code="ZIP_FIELD_UNREVIEWED",
                ))
                uninspected.append({"surface_id": ident, "code": "ZIP_FIELD_UNREVIEWED"})
                codes.add("ZIP_FIELD_UNREVIEWED")
    return {"schema": 1, "root_id": "root", "nodes": nodes}, uninspected, sorted(codes)


def _classified(raw: bytes, source_name: str) -> tuple[DocxInspection, dict[str, Any], list[dict[str, str]], list[str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    inspection = _inspect(raw)
    manifest, uninspected, codes = _verified_inventory(inspection, raw, source_name)
    texts: list[dict[str, Any]] = []
    spans: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    surfaces = {node["structural_path"]: node for node in manifest["nodes"]
                if node["kind"] == "zip_entry"}
    for part in inspection.text_parts:
        surface = surfaces.get("/" + part.path)
        if surface is None:
            codes = sorted(set(codes) | {"SPAN_UNMAPPABLE"})
            uninspected.append({"surface_id": "root", "code": "SPAN_UNMAPPABLE"})
            continue
        text_id = f"text-{surface['id']}"
        texts.append({"id": text_id, "surface_id": surface["id"], "text": part.text})
        for candidate in detect_findings(part.text, inspection.source_sha256):
            try:
                origins = part.map_span(candidate["start"], candidate["end"])
            except DocxInspectionError:
                codes = sorted(set(codes) | {"SPAN_UNMAPPABLE"})
                uninspected.append({"surface_id": surface["id"], "code": "SPAN_UNMAPPABLE"})
                continue
            span_id = f"span-{len(spans)}"
            source_part = origins[0].part
            finding_id = hashlib.sha256(
                (f"{inspection.source_sha256}:{part.path}:{candidate['category']}:"
                 f"{candidate['start']}:{candidate['end']}:{candidate['value']}").encode("utf-8")
            ).hexdigest()[:24]
            spans.append({
                "id": span_id, "surface_id": surface["id"], "channel": "native_text",
                "logical_text_id": text_id, "start": candidate["start"],
                "end": candidate["end"], "source_ranges": [{
                    "node_path": f"/{segment.part}:#w:t[{segment.node_index}]",
                    "start": segment.node_start, "end": segment.node_end,
                } for segment in origins],
                "location": {"type": "docx_xml", "part": "/" + source_part,
                             "node_indices": [segment.node_index for segment in origins]},
                "normalization_version": "identity.v1",
            })
            findings.append({
                "id": finding_id, "category": candidate["category"],
                "span_ids": [span_id], "confidence": candidate["confidence"],
                "reason": candidate["reason"], "origin": "rules.v1",
                "value": candidate["value"], "context": candidate["context"],
            })
    return inspection, manifest, uninspected, codes, texts, spans, findings


def _analyze(request: dict[str, Any]) -> dict[str, Any]:
    _object(request, {"v", "op", "source_name", "source_bytes_b64"})
    raw, source_hash, source_name = _source_snapshot(
        request["source_name"], request["source_bytes_b64"],
    )
    inspection, manifest, uninspected, codes, texts, spans, findings = _classified(raw, source_name)
    if inspection.source_sha256 != source_hash:
        _fail("SOURCE_CHANGED", "Исходный файл изменился при анализе.")
    eligible = inspection.eligible_for_text_export and not codes
    return {
        "v": V, "ok": True,
        "document": {
            "sha256": source_hash, "size": len(raw),
            "profile": OUTPUT_PROFILE if inspection.text is not None else PROFILE,
            "coverage": "complete" if eligible else "incomplete",
            "export_allowed": eligible,
            "block_codes": codes, "manifest_digest": _digest(manifest),
        },
        "manifest": manifest, "texts": texts, "spans": spans, "findings": findings,
        "uninspected": uninspected,
    }


def _replace(
    text: str, spans: list[dict[str, Any]], findings: list[dict[str, Any]],
    choices: dict[str, str], part_offsets: dict[str, int],
    replacement_texts: dict[str, str] | None = None,
) -> str:
    by_id = {span["id"]: span for span in spans}
    edits: list[tuple[int, int, str, str]] = []
    for finding in findings:
        span = by_id[finding["span_ids"][0]]
        path = span["location"]["part"].lstrip("/")
        if path not in part_offsets:
            _fail("SPAN_UNMAPPABLE", "Не удалось точно определить место находки.")
        edits.append((part_offsets[path] + span["start"],
                      part_offsets[path] + span["end"],
                      choices[finding["id"]], finding["id"]))
    edits.sort()
    pieces: list[str] = []
    offset = 0
    for start, end, action, finding_id in edits:
        if start < offset or not (start < end <= len(text)):
            _fail("SPAN_UNMAPPABLE", "Не удалось точно определить место находки.")
        replacement = ("[СКРЫТО]" if replacement_texts is None
                       else replacement_texts[finding_id])
        pieces.extend((text[offset:start], replacement if action == "redact" else text[start:end]))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces)


def _independent_expected_output(
    source_text: str, spans: list[dict[str, Any]], findings: list[dict[str, Any]],
    choices: dict[str, str], source_segments: tuple[TextSegment, ...],
    source_texts: list[dict[str, Any]], manifest: dict[str, Any],
    replacement_mode: str,
) -> str:
    """Rebuild part-local reviewed edits from the independently reopened DOCX map."""
    by_id = {span["id"]: span for span in spans}
    text_by_id = {item["id"]: item for item in source_texts}
    path_by_surface = {
        node["id"]: node["structural_path"].lstrip("/")
        for node in manifest["nodes"] if node["kind"] == "zip_entry"
    }
    if (len(by_id) != len(spans) or len(text_by_id) != len(source_texts) or
            set(choices) != {item["id"] for item in findings}):
        _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
    joined_parts: list[str] = []
    for index, item in enumerate(source_texts):
        if (not isinstance(item.get("id"), str) or
                not isinstance(item.get("surface_id"), str) or
                not isinstance(item.get("text"), str) or
                path_by_surface.get(item["surface_id"]) is None):
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
        value = item["text"]
        if index:
            joined_parts.append("\n")
        joined_parts.append(value)
    if "".join(joined_parts) != source_text:
        _fail("VERIFY_FAILED", "Проверка исходной карты текста не пройдена.")
    # This verifier derives the expected label plan independently of the writer.
    # Keep its category table and assignment loop separate from the shared planner.
    expected_labels: dict[str, str] = {}
    if replacement_mode == LABELS_MODE:
        expected_names = {
            "email": "ПОЧТА", "phone": "ТЕЛЕФОН", "inn": "ИНН",
            "snils": "СНИЛС", "person": "ФИО", "address": "АДРЕС",
            "passport": "ПАСПОРТ", "birthdate": "ДАТА РОЖДЕНИЯ",
            "account": "СЧЁТ", "organization": "ОРГАНИЗАЦИЯ",
            "ogrn": "ОГРН", "kpp": "КПП", "document": "ДОКУМЕНТ",
            "vehicle": "ТРАНСПОРТ",
            "ip": "IP-АДРЕС", "url": "ССЫЛКА",
        }
        original_text = "\x00".join(item["text"] for item in source_texts)
        counts: dict[str, int] = {}
        pair_labels: dict[tuple[str, str], str] = {}
        for item in findings:
            category, value = item["category"], item["value"]
            pair = (category, value)
            label = pair_labels.get(pair)
            if label is None:
                number = counts.get(category, 0) + 1
                while f"[{expected_names[category]} {number}]" in original_text:
                    number += 1
                label = f"[{expected_names[category]} {number}]"
                pair_labels[pair] = label
                counts[category] = number
            expected_labels[item["id"]] = label

    edits: list[tuple[int, int, str, str]] = []
    for finding in findings:
        span_ids = finding.get("span_ids")
        if not isinstance(span_ids, list) or len(span_ids) != 1 or span_ids[0] not in by_id:
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
        span = by_id[span_ids[0]]
        start, end = span["start"], span["end"]
        action = choices[finding["id"]]
        text_id = span.get("logical_text_id")
        text_entry = text_by_id.get(text_id)
        location = span.get("location")
        source_ranges = span.get("source_ranges")
        if (type(start) is not int or type(end) is not int or text_entry is None or
                not (0 <= start < end <= len(text_entry["text"])) or
                span.get("surface_id") != text_entry.get("surface_id") or
                not isinstance(location, dict) or location.get("type") != "docx_xml" or
                not isinstance(location.get("part"), str) or
                path_by_surface.get(text_entry.get("surface_id")) != location.get("part", "").lstrip("/") or
                not isinstance(source_ranges, list) or not source_ranges):
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
        part_path = location["part"].lstrip("/")
        indices = location.get("node_indices")
        if not isinstance(indices, list) or len(indices) != len(source_ranges):
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
        global_start: int | None = None
        global_end: int | None = None
        covered = 0
        for item, node_index in zip(source_ranges, indices):
            if (not isinstance(item, dict) or type(node_index) is not int or
                    item.get("node_path") != f"/{part_path}:#w:t[{node_index}]" or
                    type(item.get("start")) is not int or type(item.get("end")) is not int or
                    not (0 <= item["start"] < item["end"])):
                _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
            matches = [segment for segment in source_segments
                       if segment.part == part_path and segment.node_index == node_index]
            if len(matches) != 1:
                _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
            segment = matches[0]
            if item["end"] > segment.node_end:
                _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
            left = segment.logical_start + item["start"] - segment.node_start
            right = segment.logical_start + item["end"] - segment.node_start
            if global_end is not None and left != global_end:
                _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
            if global_start is None:
                global_start = left
            global_end = right
            covered += item["end"] - item["start"]
        if (global_start is None or global_end is None or covered != end - start or
                global_end - global_start != end - start or
                source_text[global_start:global_end] != text_entry["text"][start:end]):
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
        edits.append((global_start, global_end, action, finding["id"]))
    ordered = sorted(edits)
    if any(ordered[index][0] < ordered[index - 1][1] for index in range(1, len(ordered))):
        _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
    characters = list(source_text)
    for start, end, action, finding_id in reversed(ordered):
        if action == "redact":
            token = "[СКРЫТО]" if replacement_mode == MASK_MODE else expected_labels[finding_id]
            characters[start:end] = list(token)
        elif action != "keep":
            _fail("VERIFY_FAILED", "Проверка карты текста не пройдена.")
    return "".join(characters)


def _reject_conflicting_duplicate_decisions(
    findings: list[dict[str, Any]], choices: dict[str, str],
) -> None:
    actions_by_value: dict[str, set[str]] = {}
    for finding in findings:
        if finding.get('reason') == 'manual.selection.v1':
            continue
        actions_by_value.setdefault(finding["value"], set()).add(choices[finding["id"]])
    if any(len(actions) > 1 for actions in actions_by_value.values()):
        _fail("VERIFY_FAILED", "Одинаковые значения получили разные решения; экспорт заблокирован.")


def _check_parts(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for node in manifest["nodes"]:
        if node["id"] == "root":
            continue
        if node["kind"] == "zip_entry" and node["detected_type"] in (
            "docx.body", "docx.header", "docx.footer", "docx.notes", "docx.comments",
        ):
            checks.append({
                "source_surface_id": node["id"], "disposition": "replaced_verified",
                "output_surface_ids": ["out-txt"],
                "checks": ["source-text-projection.v1", "independent-text-transform.v1",
                           "reopened-output-equality.v1"],
            })
        else:
            checks.append({
                "source_surface_id": node["id"],
                "disposition": "removed_by_declared_policy", "output_surface_ids": [],
                "checks": ["generic-output-name.v1" if node["kind"] == "filename"
                           else LOSS_POLICY],
            })
    return checks


def _write_verified_txt(
    directory: Path, source_raw: bytes, source_hash: str, source_text: str,
    source_segments: tuple[TextSegment, ...], source_texts: list[dict[str, Any]], result: str,
    spans: list[dict[str, Any]], findings: list[dict[str, Any]], choices: dict[str, str],
    manifest: dict[str, Any], replacement_mode: str,
) -> tuple[Path, str, int]:
    staged: Path | None = None
    published: Path | None = None
    descriptor = -1
    raw = result.encode("utf-8")
    try:
        descriptor, name = tempfile.mkstemp(prefix=".neitra-", suffix=".tmp", dir=directory)
        staged = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Rebuild the projection independently from the same immutable bytes
        # that the host supplied; never reopen a renderer-provided source path.
        if hashlib.sha256(source_raw).hexdigest() != source_hash:
            _fail("SOURCE_CHANGED", "Снимок исходного файла изменился.")
        try:
            projected, projected_segments = verify_minimal_text_projection(source_raw)
        except DocxInspectionError as exc:
            raise V2Error("VERIFY_FAILED", "Проверка исходной карты текста не пройдена.") from exc
        if projected != source_text or projected_segments != source_segments:
            _fail("VERIFY_FAILED", "Проверка исходной карты текста не пройдена.")
        expected = _independent_expected_output(
            projected, spans, findings, choices, projected_segments, source_texts,
            manifest, replacement_mode,
        )
        # A new UTF-8 parse is intentionally independent of the DOCX reader.
        checked = staged.read_bytes()
        decoded = checked.decode("utf-8", errors="strict")
        if checked != raw or decoded != result or decoded != expected:
            _fail("VERIFY_FAILED", "Проверка результата не пройдена.")
        if hashlib.sha256(source_raw).hexdigest() != source_hash:
            _fail("SOURCE_CHANGED", "Снимок исходного файла изменился до сохранения.")
        digest = hashlib.sha256(checked).hexdigest()
        residual = len(detect_findings(decoded, digest))
        if len(_check_parts(manifest)) != len(manifest["nodes"]) - 1:
            _fail("VERIFY_FAILED", "Проверка частей результата не пройдена.")
        for _ in range(4):
            target = directory / f"neitra-{uuid.uuid4().hex}.txt"
            try:
                os.link(staged, target)
                published = target
                break
            except FileExistsError:
                continue
        if published is None:
            _fail("WRITE_FAILED", "Не удалось создать имя результата.")
        if published.read_bytes() != checked:
            _fail("VERIFY_FAILED", "Проверка опубликованного результата не пройдена.")
        if hashlib.sha256(source_raw).hexdigest() != source_hash:
            _fail("SOURCE_CHANGED", "Снимок исходного файла изменился до завершения экспорта.")
        staged.unlink()
        return published, digest, residual
    except (V2Error, OSError, UnicodeDecodeError) as exc:
        if descriptor >= 0:
            os.close(descriptor)
        leftover = False
        for candidate in (published, staged):
            if candidate is not None:
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    leftover = True
        if leftover:
            raise V2Error("OUTPUT_CLEANUP_FAILED", "Не удалось удалить непроверенный результат.") from exc
        if isinstance(exc, V2Error):
            raise
        raise V2Error("VERIFY_FAILED", "Не удалось записать и проверить результат.") from exc


def _export(request: dict[str, Any]) -> dict[str, Any]:
    from .manual import export_fields, manual_findings
    fields = {"v", "op", "source_name", "source_bytes_b64",
              "source_sha256", "manifest_digest", "output_dir",
              "output_profile", "decisions"}
    if not export_fields(request, fields):
        _fail("INVALID_REQUEST", "Некорректные поля запроса.")
    replacement_mode = request.get("replacement_mode", MASK_MODE)
    if not valid_replacement_mode(replacement_mode):
        _fail("INVALID_REQUEST", "Некорректный способ замены.")
    source_hash = _hash(request["source_sha256"])
    manifest_digest = _hash(request["manifest_digest"])
    if request["output_profile"] != OUTPUT_PROFILE:
        _fail("UNSUPPORTED_PROFILE", "Профиль результата не поддерживается.")
    _absolute(request["output_dir"])
    _decisions(request["decisions"])
    raw, actual_hash, source_name = _source_snapshot(
        request["source_name"], request["source_bytes_b64"],
    )
    if actual_hash != source_hash:
        _fail("SOURCE_CHANGED", "Исходный файл изменился после анализа.")
    inspection, manifest, _, codes, texts, spans, findings = _classified(raw, source_name)
    if _digest(manifest) != manifest_digest:
        _fail("MANIFEST_CHANGED", "Состав файла изменился после анализа.")
    if not inspection.eligible_for_text_export or codes or inspection.text is None:
        _fail("INCOMPLETE_COVERAGE", "Некоторые части документа не проверены.")
    by_span = {s['id']: s for s in spans}
    automatic = [dict(f, surface_id=by_span[f['span_ids'][0]]['logical_text_id'],
        local_start=by_span[f['span_ids'][0]]['start'], local_end=by_span[f['span_ids'][0]]['end'])
        for f in findings]
    manual = manual_findings(request.get('manual_redactions', []), texts, automatic)
    parts = {f"text-{s['id']}": s['structural_path'].lstrip('/')
             for s in manifest['nodes'] if s['kind'] == 'zip_entry'}
    for finding in manual:
        text_id = finding['surface_id']
        part = next((p for p in inspection.text_parts if p.path == parts.get(text_id)), None)
        if part is None:
            _fail('INVALID_MANUAL_RANGE', 'Выделение не совпадает с частью документа.')
        try:
            origins = part.map_span(finding['local_start'], finding['local_end'])
        except DocxInspectionError:
            _fail('INVALID_MANUAL_RANGE', 'Выделение включает неподдерживаемый разрыв текста.')
        sid = f"span-{len(spans)}"
        entry = next(t for t in texts if t['id'] == text_id)
        spans.append(dict(id=sid, surface_id=entry['surface_id'], channel='native_text',
            logical_text_id=text_id, start=finding['local_start'], end=finding['local_end'],
            source_ranges=[dict(node_path=f"/{s.part}:#w:t[{s.node_index}]",start=s.node_start,end=s.node_end) for s in origins],
            location=dict(type='docx_xml',part='/'+part.path,node_indices=[s.node_index for s in origins]),
            normalization_version='identity.v1'))
        findings.append({k: finding[k] for k in ('id','category','value','context','confidence','origin','reason')} | {'span_ids':[sid]})
    choices = _decisions(request["decisions"])
    if set(choices) != {finding["id"] for finding in findings}:
        _fail("INVALID_DECISIONS", "Требуются решения для всех находок.")
    _reject_conflicting_duplicate_decisions(findings, choices)
    target_dir = _absolute(request["output_dir"])
    if not target_dir.is_dir():
        _fail("INVALID_OUTPUT_DIR", "Папка результата недоступна.")
    replacement_texts = (plan_replacement_labels(
        findings, (item["text"] for item in texts),
    ) if replacement_mode == LABELS_MODE else None)
    replacement = _replace(
        inspection.text, spans, findings, choices,
        {part.path: part.logical_start for part in inspection.text_parts},
        replacement_texts,
    )
    target, digest, residual = _write_verified_txt(
        target_dir, raw, source_hash, inspection.text, inspection.segments, texts, replacement,
        spans, findings, choices, manifest, replacement_mode,
    )
    check = {
        "status": "passed", "source_sha256": source_hash,
        "output_sha256": digest, "output_profile": OUTPUT_PROFILE,
        "verifier": "docx.source-text-projection.v1+txt.independent-transform.v1+txt.reopen.v1+source-inventory.v1",
        "reopened": True,
        "part_checks": _check_parts(manifest), "residual_findings": residual,
        "declared_losses": [LOSS_POLICY], "failure_codes": [],
    }
    return {"v": V, "ok": True, "output": {
        "path": str(target.absolute()), "sha256": digest, "profile": OUTPUT_PROFILE,
        "redacted": sum(action == "redact" for action in choices.values()),
        "kept": sum(action == "keep" for action in choices.values()), "check": check,
    }}


def handle_v2(request: Any) -> dict[str, Any]:
    """Validate a single v2 request and fail closed on uninspected DOCX parts."""
    try:
        if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != V:
            _fail("UNSUPPORTED_VERSION", "Версия запроса не поддерживается.")
        operation = request.get("op")
        if operation == "analyze":
            return _analyze(request)
        if operation == "export":
            return _export(request)
        _fail("UNKNOWN_OPERATION", "Операция не поддерживается.")
    except (V2Error, EngineError) as exc:
        return {"v": V, "ok": False, "error": {"code": exc.code, "message": exc.message}}
    except Exception:
        return {"v": V, "ok": False, "error": {
            "code": "INTERNAL_ERROR", "message": "Внутренняя ошибка обработки.",
        }}
