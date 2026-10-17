"""Snapshot-only XML, CSV, and JSON profiles with bounded visible-text coverage.

The profiles preserve parsed structure and disclose their lexical normalization
on export. XML structural names and namespace declarations are checked for the
supported detector patterns and rejected when a match cannot be safely edited.
Coverage describes inspected string surfaces, not guaranteed PII recall.
"""
from __future__ import annotations

import base64
import binascii
import csv
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid
from xml.dom import minidom, Node
from xml.parsers import expat

from .core import EngineError, _fail, _findings, _validate_decisions, _new_text
from .replacement_labels import (
    LABELS_MODE,
    MASK_MODE,
    plan_replacement_labels,
    valid_replacement_mode,
)

MAX_BYTES = 2 * 1024 * 1024
MAX_NODES = 30_000
MAX_SURFACES = 10_000
MAX_FINDINGS = 10_000
MAX_DEPTH = 64
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PROFILES = {'.xml': 'xml.infoset.v1', '.csv': 'csv.cells.v1', '.json': 'json.tree.v1'}
DECLARED_LOSSES = {
    '.xml': ['xml-lexical-normalization.v1'],
    '.csv': ['csv-lexical-normalization.v1'],
    '.json': ['json-lexical-normalization.v1'],
}
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
PHONE_LITERAL = re.compile(r'\+?[78](?:[ \t\u00a0().-]*[0-9]){10}\Z')
FORMULA_ARITHMETIC = re.compile(r'^[+-]\s*[0-9].*[=()+*/^&%]')


def _object(value, fields):
    if not isinstance(value, dict) or set(value) != fields:
        _fail('INVALID_REQUEST', 'Неверный состав полей запроса.')


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()


def _is_formula_cell(value):
    candidate = value.lstrip()
    if candidate.startswith(('=', '@')):
        return True
    if candidate.startswith(('+', '-')):
        if PHONE_LITERAL.fullmatch(candidate):
            return False
        if re.match(r'^[+-]\s*[A-Za-z_]', candidate):
            return True
        if FORMULA_ARITHMETIC.search(candidate):
            return True
    return False


def _snapshot(request):
    name, encoded = request['source_name'], request['source_bytes_b64']
    if (not isinstance(name, str) or not name or '/' in name or '\\' in name
            or '\x00' in name or len(name) > 255):
        _fail('INVALID_REQUEST', 'Неверное имя снимка файла.')
    extension = Path(name).suffix.lower()
    if extension not in PROFILES:
        _fail('UNSUPPORTED_FORMAT', 'Поддерживаются XML, CSV и JSON.')
    if not isinstance(encoded, str) or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
        _fail('FILE_TOO_LARGE', 'Снимок превышает ограничение 2 МиБ.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        _fail('INVALID_REQUEST', 'Неверный снимок файла.')
    if len(raw) > MAX_BYTES:
        _fail('FILE_TOO_LARGE', 'Снимок превышает ограничение 2 МиБ.')
    return raw, extension, hashlib.sha256(raw).hexdigest()


class _JsonNumber:
    """A JSON number token retained verbatim so parsing cannot round it."""

    __slots__ = ('token',)

    def __init__(self, token: str) -> None:
        self.token = token

    def __eq__(self, other) -> bool:
        return isinstance(other, _JsonNumber) and self.token == other.token


def _json_structure(value):
    if isinstance(value, _JsonNumber):
        return ('number', value.token)
    if value is None:
        return ('null',)
    if type(value) is bool:
        return ('boolean', value)
    if isinstance(value, str):
        return ('string', value)
    if isinstance(value, list):
        return ('array', tuple(_json_structure(item) for item in value))
    if isinstance(value, dict):
        return ('object', tuple((key, _json_structure(item)) for key, item in value.items()))
    raise TypeError('unsupported parsed JSON value')


def _json_serialize(value, depth=0):
    """Serialize parsed JSON with stable indentation while keeping raw numbers."""
    if isinstance(value, _JsonNumber):
        return value.token
    if value is None:
        return 'null'
    if type(value) is bool:
        return 'true' if value else 'false'
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        if not value:
            return '[]'
        indent = '  ' * (depth + 1)
        close = '  ' * depth
        parts = [indent + _json_serialize(item, depth + 1) for item in value]
        return '[\n' + ',\n'.join(parts) + '\n' + close + ']'
    if isinstance(value, dict):
        if not value:
            return '{}'
        indent = '  ' * (depth + 1)
        close = '  ' * depth
        parts = [indent + json.dumps(key, ensure_ascii=False) + ': '
                 + _json_serialize(item, depth + 1) for key, item in value.items()]
        return '{\n' + ',\n'.join(parts) + '\n' + close + '}'
    raise TypeError('unsupported parsed JSON value')


def _xml_signature(node):
    attrs = ()
    if node.attributes:
        attrs = tuple(sorted(
            (node.attributes.item(index).name,
             node.attributes.item(index).namespaceURI,
             node.attributes.item(index).value)
            for index in range(node.attributes.length)
        ))
    data = node.data if node.nodeType in (
        Node.TEXT_NODE, Node.CDATA_SECTION_NODE, Node.COMMENT_NODE,
        Node.PROCESSING_INSTRUCTION_NODE,
    ) else None
    return (
        node.nodeType, node.nodeName, node.namespaceURI,
        getattr(node, 'prefix', None), getattr(node, 'localName', None),
        attrs, data, tuple(_xml_signature(child) for child in node.childNodes),
    )


def _csv_rows(text, delimiter, deadline):
    """Read a candidate dialect without retaining over-limit documents."""
    reader = csv.reader(io.StringIO(text, newline=''), delimiter=delimiter, strict=True)
    rows = []
    cell_count = 0
    record_count = 0
    uniform_width = None
    uniform = True
    nonempty_records = 0
    overflow = False
    for row in reader:
        record_count += 1
        if record_count > MAX_NODES:
            overflow = True
        if row:
            nonempty_records += 1
            if uniform_width is None:
                uniform_width = len(row)
            elif uniform_width != len(row):
                uniform = False
            cell_count += len(row)
            if cell_count > MAX_SURFACES:
                overflow = True
        if not overflow:
            rows.append(row)
        if time.monotonic() > deadline:
            _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности документа.')
    return rows, nonempty_records > 0 and uniform and (uniform_width or 0) > 1, overflow


def _parse(raw, extension):
    deadline = time.monotonic() + 5
    surfaces, setters = [], []

    def add(location, value, setter):
        if len(surfaces) >= MAX_SURFACES or time.monotonic() > deadline:
            _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности документа.')
        if '\x00' in value or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            _fail('UNSUPPORTED_FORMAT', 'Документ содержит неподдерживаемые символы.')
        surfaces.append({'id': f's{len(surfaces)}', 'location': location, 'text': value})
        setters.append(setter)

    if extension == '.xml':
        parser = expat.ParserCreate()
        depth, nodes = 0, 0

        def reject(*_):
            _fail('UNSAFE_XML', 'DTD и сущности XML не поддерживаются.')

        def start(_name, _attrs):
            nonlocal depth, nodes
            depth += 1
            nodes += 1 + len(_attrs)
            if depth > MAX_DEPTH or nodes > MAX_NODES or time.monotonic() > deadline:
                _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности XML.')

        def end(_name):
            nonlocal depth
            depth -= 1

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.StartDoctypeDeclHandler = reject
        parser.EntityDeclHandler = reject
        parser.ExternalEntityRefHandler = reject
        parser.Parse(raw, True)
        tree = minidom.parseString(raw)
        stack = [(tree, '/xml', 0)]
        while stack:
            node, location, level = stack.pop()
            if level > MAX_DEPTH + 1:
                _fail('RESOURCE_LIMIT', 'Превышена глубина XML.')
            if node.nodeType == Node.ELEMENT_NODE:
                if _findings(node.tagName, '0' * 64):
                    _fail('UNSUPPORTED_XML_NAME', 'Данные в структурных именах XML не поддерживаются.')
                for index in range(node.attributes.length):
                    attr = node.attributes.item(index)
                    if _findings(attr.name, '0' * 64):
                        _fail('UNSUPPORTED_XML_NAME', 'Данные в именах и пространствах XML не поддерживаются.')
                    if attr.name.startswith('xmlns'):
                        if _findings(attr.value, '0' * 64):
                            _fail('UNSUPPORTED_XML_NAME', 'Данные в именах и пространствах XML не поддерживаются.')
                    else:
                        add(f'{location}/a{index}', attr.value,
                            lambda value, attr=attr: setattr(attr, 'value', value))
            elif node.nodeType in (
                Node.TEXT_NODE, Node.CDATA_SECTION_NODE, Node.COMMENT_NODE,
                Node.PROCESSING_INSTRUCTION_NODE,
            ):
                if node.nodeType == Node.PROCESSING_INSTRUCTION_NODE and _findings(node.target, '0' * 64):
                    _fail('UNSUPPORTED_XML_NAME', 'Данные в имени инструкции XML не поддерживаются.')
                add(location, node.data, lambda value, node=node: setattr(node, 'data', value))
            for index in reversed(range(len(node.childNodes))):
                stack.append((node.childNodes[index], f'{location}/n{index}', level + 1))
        return surfaces, setters, lambda: tree.toxml(encoding='utf-8'), lambda: _xml_signature(tree)

    text = raw.decode('utf-8-sig', errors='strict')
    if extension == '.json':
        depth, quoted, escaped = 0, False, False
        for ch in text:
            if quoted:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    quoted = False
            elif ch == '"':
                quoted = True
            elif ch in '[{':
                depth += 1
                if depth > MAX_DEPTH:
                    _fail('RESOURCE_LIMIT', 'Превышена глубина JSON.')
            elif ch in ']}':
                depth -= 1

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    _fail('DUPLICATE_JSON_KEY', 'Повторяющиеся ключи JSON не поддерживаются.')
                result[key] = value
            return result

        def invalid_constant(_value):
            _fail('INVALID_JSON', 'Нечисловые значения JSON не поддерживаются.')

        parsed = json.loads(text, object_pairs_hook=pairs, parse_int=_JsonNumber,
                            parse_float=_JsonNumber, parse_constant=invalid_constant)
        root = [parsed]
        stack = [(root, 0, '/json')]
        containers = []
        visited = 0
        while stack:
            container, key, location = stack.pop()
            value = container[key]
            visited += 1
            if visited > MAX_NODES or time.monotonic() > deadline:
                _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности JSON.')
            if isinstance(value, str):
                add(location, value,
                    lambda replacement, container=container, key=key: container.__setitem__(key, replacement))
            elif isinstance(value, dict):
                keys = list(value)
                mutable_keys = list(keys)
                containers.append((value, keys, mutable_keys))
                for index, item_key in enumerate(keys):
                    add(f'{location}/k{index}', item_key,
                        lambda replacement, index=index, keys=mutable_keys: keys.__setitem__(index, replacement))
                    stack.append((value, item_key, f'{location}/v{index}'))
            elif isinstance(value, list):
                for index in reversed(range(len(value))):
                    stack.append((value, index, f'{location}/i{index}'))

        def transform_keys():
            for container, old_keys, new_keys in reversed(containers):
                if len(set(new_keys)) != len(new_keys):
                    _fail('JSON_KEY_COLLISION', 'Скрытие создаёт совпадающие ключи JSON.')
                values = [container[key] for key in old_keys]
                container.clear()
                container.update(zip(new_keys, values))
            containers.clear()

        def serialize_json():
            transform_keys()
            return _json_serialize(root[0]).encode('utf-8')

        return surfaces, setters, serialize_json, lambda: _json_structure(root[0])

    candidates = []
    comma_candidate = None
    for delimiter in (',', ';', '\t', '|'):
        try:
            parsed_rows = _csv_rows(text, delimiter, deadline)
        except csv.Error:
            continue
        if delimiter == ',':
            comma_candidate = parsed_rows
        rows, valid, overflow = parsed_rows
        if valid:
            candidates.append((delimiter, rows, overflow))
    if len(candidates) > 1:
        _fail('AMBIGUOUS_CSV', 'Не удалось однозначно определить разделитель CSV.')
    if candidates:
        delimiter, rows, overflow = candidates[0]
        if overflow:
            _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности документа.')
    else:
        delimiter = ','
        if comma_candidate is None:
            try:
                comma_candidate = _csv_rows(text, delimiter, deadline)
            except csv.Error:
                _fail('INVALID_CSV', 'CSV повреждён или содержит неверную строку.')
        rows, _valid, overflow = comma_candidate
        if overflow:
            _fail('RESOURCE_LIMIT', 'Превышено ограничение сложности документа.')
        if any(len(row) > 1 for row in rows):
            _fail('INVALID_CSV', 'CSV содержит строки разной ширины.')

    for row_index, row in enumerate(rows):
        for cell_index, cell in enumerate(row):
            if _is_formula_cell(cell):
                _fail('CSV_FORMULA', 'Формулы CSV не поддерживаются; сохраните значения ячеек.')
            add(f'/csv/r{row_index}/c{cell_index}', cell,
                lambda value, row=row, index=cell_index: row.__setitem__(index, value))

    def serialize_csv():
        stream = io.StringIO(newline='')
        csv.writer(stream, delimiter=delimiter, quoting=csv.QUOTE_ALL,
                   lineterminator='\r\n' if '\r\n' in text else '\n').writerows(rows)
        return stream.getvalue().encode('utf-8')

    return surfaces, setters, serialize_csv, lambda: rows


def _semantic_hints(raw, extension, surfaces, original):
    """Derive field labels locally; never include private keys in manifest paths."""
    hints = {}
    if extension == '.xml':
        tree = minidom.parseString(raw)
        stack = [(tree, '/xml', '')]
        while stack:
            node, location, parent_hint = stack.pop()
            hint = parent_hint
            if node.nodeType == Node.ELEMENT_NODE:
                name = node.localName or node.nodeName
                hint = f'{parent_hint.split()[-1] if parent_hint else ""} {name}'.strip()
                for index in range(node.attributes.length):
                    attr = node.attributes.item(index)
                    hints[f'{location}/a{index}'] = f'{name} {attr.localName or attr.name}'
            else:
                hints[location] = parent_hint
            for index, child in enumerate(node.childNodes):
                stack.append((child, f'{location}/n{index}', hint))
    elif extension == '.json':
        tree = json.loads(raw.decode('utf-8-sig'), parse_int=_JsonNumber, parse_float=_JsonNumber)
        stack = [(tree, '/json', '')]
        while stack:
            value, location, hint = stack.pop()
            if isinstance(value, dict):
                for index, (key, child) in enumerate(value.items()):
                    stack.append((child, f'{location}/v{index}', key))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    stack.append((child, f'{location}/i{index}', hint))
            elif isinstance(value, str):
                hints[location] = hint
    else:
        headers = original[0] if original else []
        for surface in surfaces:
            match = re.fullmatch(r'/csv/r([0-9]+)/c([0-9]+)', surface['location'])
            if match and int(match[1]) > 0 and int(match[2]) < len(headers):
                hints[surface['location']] = headers[int(match[2])]
    return hints


def _structured_findings(text, digest, hint):
    from .pii_rules import candidates
    findings = []
    for start, end, category, reason in candidates(text, hint):
        value = text[start:end]
        identity = f'{digest}:{category}:{start}:{end}:{value}'
        left = max(0, start - max(0, (100 - (end - start)) // 2))
        right = min(len(text), left + 100)
        if end - start <= 100 and right < end:
            right = end
        if right - left > 100:
            left = max(0, right - 100)
        findings.append({'id': hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24],
                         'category': category, 'start': start, 'end': end,
                         'value': value, 'context': text[left:right],
                         'confidence': 'possible', 'origin': 'visible_text', 'reason': reason})
    return findings


def _analysis(raw, extension, digest):
    surfaces, setters, serialize, signature = _parse(raw, extension)
    hints = _semantic_hints(raw, extension, surfaces, signature())
    preview_parts, findings = [], []
    cursor = 0
    for index, surface in enumerate(surfaces):
        if index:
            preview_parts.append('\n')
            cursor += 1
        for finding in _structured_findings(surface['text'], digest + ':' + surface['id'],
                                            hints.get(surface['location'], '')):
            finding.update(surface_id=surface['id'], local_start=finding['start'],
                           local_end=finding['end'])
            finding['start'] += cursor
            finding['end'] += cursor
            findings.append(finding)
        preview_parts.append(surface['text'])
        cursor += len(surface['text'])
        if len(findings) > MAX_FINDINGS:
            _fail('RESOURCE_LIMIT', 'Превышено ограничение размера результатов.')
    preview = ''.join(preview_parts)
    if len(preview.encode('utf-8')) > MAX_PREVIEW_BYTES:
        _fail('RESOURCE_LIMIT', 'Превышено ограничение размера результатов.')
    return surfaces, setters, serialize, signature, preview, findings


def _independent_expected_signature(
    raw, extension, surfaces, findings, choices, original, replacement_mode,
):
    """Derive expected structure from source, without the writer's mutated tree."""
    expected_labels = {}
    if replacement_mode == LABELS_MODE:
        # Reconstruct the expectation locally instead of trusting the producer's plan.
        category_names = {
            'email': 'ПОЧТА', 'phone': 'ТЕЛЕФОН', 'inn': 'ИНН',
            'snils': 'СНИЛС', 'person': 'ФИО', 'address': 'АДРЕС',
            'passport': 'ПАСПОРТ', 'birthdate': 'ДАТА РОЖДЕНИЯ',
            'account': 'СЧЁТ', 'organization': 'ОРГАНИЗАЦИЯ',
            'ogrn': 'ОГРН', 'kpp': 'КПП', 'document': 'ДОКУМЕНТ',
            'vehicle': 'ТРАНСПОРТ',
            'ip': 'IP-АДРЕС', 'url': 'ССЫЛКА',
        }
        original_text = '\x00'.join(surface['text'] for surface in surfaces)
        next_number = {}
        pair_labels = {}
        for finding in findings:
            category, value = finding['category'], finding['value']
            pair = (category, value)
            label = pair_labels.get(pair)
            if label is None:
                number = next_number.get(category, 0) + 1
                while f"[{category_names[category]} {number}]" in original_text:
                    number += 1
                label = f"[{category_names[category]} {number}]"
                pair_labels[pair] = label
                next_number[category] = number
            expected_labels[finding['id']] = label

    replacements = {}
    for surface in surfaces:
        text = surface['text']
        spans = sorted((finding for finding in findings
                        if finding['surface_id'] == surface['id']),
                       key=lambda finding: finding['local_start'])
        previous_end = 0
        for finding in spans:
            start, end = finding['local_start'], finding['local_end']
            if start < previous_end or end <= start or text[start:end] != finding['value']:
                _fail('VERIFY_FAILED', 'Диапазоны исходных полей не прошли проверку.')
            previous_end = end
        expected = list(text)
        for finding in reversed(spans):
            if choices[finding['id']] == 'redact':
                token = ('[СКРЫТО]' if replacement_mode == MASK_MODE
                         else expected_labels[finding['id']])
                expected[finding['local_start']:finding['local_end']] = list(token)
        replacements[surface['location']] = ''.join(expected)

    if extension == '.xml':
        # Source was already preflighted for DTD/entities, depth and size.
        source_tree = minidom.parseString(raw)

        def xml_expected(node, location):
            attrs = ()
            if node.attributes:
                attrs = tuple(sorted(
                    (node.attributes.item(index).name,
                     node.attributes.item(index).namespaceURI,
                     replacements.get(f'{location}/a{index}', node.attributes.item(index).value))
                    for index in range(node.attributes.length)
                ))
            data = None
            if node.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE,
                                 Node.COMMENT_NODE, Node.PROCESSING_INSTRUCTION_NODE):
                data = replacements.get(location, node.data)
            return (node.nodeType, node.nodeName, node.namespaceURI,
                    getattr(node, 'prefix', None), getattr(node, 'localName', None),
                    attrs, data, tuple(xml_expected(child, f'{location}/n{index}')
                                       for index, child in enumerate(node.childNodes)))

        return xml_expected(source_tree, '/xml')

    if extension == '.json':
        source_tree = json.loads(raw.decode('utf-8-sig'), parse_int=_JsonNumber,
                                 parse_float=_JsonNumber)

        def json_expected(value, location):
            if isinstance(value, _JsonNumber):
                return ('number', value.token)
            if value is None:
                return ('null',)
            if type(value) is bool:
                return ('boolean', value)
            if isinstance(value, str):
                return ('string', replacements.get(location, value))
            if isinstance(value, list):
                return ('array', tuple(json_expected(item, f'{location}/i{index}')
                                       for index, item in enumerate(value)))
            keys, entries = set(), []
            for index, (key, item) in enumerate(value.items()):
                expected_key = replacements.get(f'{location}/k{index}', key)
                if expected_key in keys:
                    _fail('JSON_KEY_COLLISION', 'Скрытие создаёт совпадающие ключи JSON.')
                keys.add(expected_key)
                entries.append((expected_key, json_expected(item, f'{location}/v{index}')))
            return ('object', tuple(entries))

        return json_expected(source_tree, '/json')

    rows = copy.deepcopy(original)
    for surface in surfaces:
        matched = re.fullmatch(r'/csv/r([0-9]+)/c([0-9]+)', surface['location'])
        if not matched:
            _fail('VERIFY_FAILED', 'Положение ячейки не прошло проверку.')
        row, column = map(int, matched.groups())
        if row >= len(rows) or column >= len(rows[row]) or rows[row][column] != surface['text']:
            _fail('VERIFY_FAILED', 'Положение ячейки не прошло проверку.')
        rows[row][column] = replacements[surface['location']]
    return rows


def _export(request):
    from .manual import export_fields, manual_findings
    fields = {'v', 'op', 'source_name', 'source_bytes_b64', 'source_sha256',
              'profile', 'manifest_digest', 'decisions', 'output_dir'}
    if not export_fields(request, fields):
        _fail('INVALID_REQUEST', 'Неверный состав полей запроса.')
    replacement_mode = request.get('replacement_mode', MASK_MODE)
    if not valid_replacement_mode(replacement_mode):
        _fail('INVALID_REQUEST', 'Неверный способ замены.')
    if (not isinstance(request['source_sha256'], str) or not SHA256.fullmatch(request['source_sha256'])
            or not isinstance(request['manifest_digest'], str)
            or not SHA256.fullmatch(request['manifest_digest'])):
        _fail('INVALID_REQUEST', 'Неверный контрольный хеш документа.')
    raw, extension, digest = _snapshot(request)
    if digest != request['source_sha256']:
        _fail('SOURCE_CHANGED', 'Снимок изменился после анализа.')
    if request['profile'] != PROFILES[extension]:
        _fail('UNSUPPORTED_PROFILE', 'Профиль не соответствует файлу.')
    surfaces, setters, serialize, signature, _, findings = _analysis(raw, extension, digest)
    manifest = _digest(surfaces)
    if manifest != request['manifest_digest']:
        _fail('MANIFEST_CHANGED', 'Состав файла изменился после анализа.')
    automatic_ids = {f['id'] for f in findings}
    findings += manual_findings(request.get('manual_redactions', []), surfaces, findings)
    choices = _validate_decisions(request['decisions'], findings)
    selected = {finding['value'] for finding in findings if choices[finding['id']] == 'redact'
                and finding.get('reason') != 'manual.selection.v1'}
    if any(finding['value'] in selected and choices[finding['id']] != 'redact'
           for finding in findings if finding.get('reason') != 'manual.selection.v1'):
        _fail('CONFLICTING_DECISIONS', 'Одинаковым значениям нужны одинаковые решения.')
    expected = _independent_expected_signature(raw, extension, surfaces, findings,
                                               choices, signature(), replacement_mode)
    replacement_texts = (plan_replacement_labels(
        findings, (surface['text'] for surface in surfaces),
    ) if replacement_mode == LABELS_MODE else None)
    for surface, setter in zip(surfaces, setters):
        local = [dict(finding, start=finding['local_start'], end=finding['local_end'])
                 for finding in findings if finding['surface_id'] == surface['id']]
        setter(_new_text(surface['text'], local, choices, replacement_texts))
    result = serialize()
    target_dir = request['output_dir']
    if not isinstance(target_dir, str) or not target_dir or not os.path.isabs(target_dir) or '\x00' in target_dir:
        _fail('INVALID_REQUEST', 'Требуется абсолютный путь папки результата.')
    directory = Path(target_dir)
    if not directory.is_dir():
        _fail('INVALID_OUTPUT_DIR', 'Папка результата недоступна.')
    descriptor = -1
    staged = published = None
    try:
        descriptor, name = tempfile.mkstemp(prefix='.neitra-', suffix='.tmp', dir=directory)
        staged = Path(name)
        with os.fdopen(descriptor, 'wb') as stream:
            descriptor = -1
            stream.write(result)
            stream.flush()
            os.fsync(stream.fileno())
        reopened = staged.read_bytes()
        checked, _, _, reopened_signature = _parse(reopened, extension)
        if reopened != result or reopened_signature() != expected:
            _fail('VERIFY_FAILED', 'Структура результата не прошла проверку.')
        # Full source-derived structure equality proves each selected occurrence
        # was replaced, while retaining equal text in unrelated fields (e.g. a
        # country code outside an address). A global substring ban would erase
        # intentionally preserved fields and cannot verify semantic occurrences.
        output_digest = hashlib.sha256(reopened).hexdigest()
        output_hints = _semantic_hints(reopened, extension, checked, reopened_signature())
        residual_findings = sum(len(_structured_findings(surface['text'], output_digest,
                                output_hints.get(surface['location'], ''))) for surface in checked)
        if residual_findings != sum(choices[fid] == 'keep' for fid in automatic_ids):
            _fail('VERIFY_FAILED', 'Повторный поиск не совпал с принятыми решениями.')
        for _ in range(4):
            candidate = directory / f'neitra-{uuid.uuid4().hex}{extension}'
            try:
                os.link(staged, candidate)
                published = candidate
                break
            except FileExistsError:
                continue
        if published is None:
            _fail('WRITE_FAILED', 'Не удалось создать результат.')
        if published.read_bytes() != reopened:
            _fail('VERIFY_FAILED', 'Опубликованный результат изменился.')
        staged.unlink()
        staged = None
        return {'v': 3, 'ok': True, 'output': {
            'path': str(published.absolute()), 'sha256': output_digest,
            'profile': PROFILES[extension], 'verified': True, 'reopened': True,
            'source_sha256': digest, 'manifest_digest': manifest,
            'redacted': sum(action == 'redact' for action in choices.values()),
            'kept': sum(action == 'keep' for action in choices.values()),
            'residual_findings': residual_findings,
            'declared_losses': DECLARED_LOSSES[extension],
        }}
    except Exception as exc:
        cleanup_failed = False
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                cleanup_failed = True
        for path in (published, staged):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    cleanup_failed = True
        if cleanup_failed:
            _fail('OUTPUT_CLEANUP_FAILED', 'Не удалось удалить непроверенный результат.')
        if isinstance(exc, EngineError):
            raise
        raise EngineError('VERIFY_FAILED', 'Не удалось записать и проверить результат.') from exc


def _bounded_response(response):
    if len(json.dumps(response, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > MAX_RESPONSE_BYTES:
        _fail('RESOURCE_LIMIT', 'Превышено ограничение размера результатов.')
    return response


def handle_structured(request):
    try:
        if not isinstance(request, dict) or type(request.get('v')) is not int or request['v'] != 3:
            _fail('UNSUPPORTED_VERSION', 'Версия запроса не поддерживается.')
        if request.get('op') == 'export':
            return _bounded_response(_export(request))
        if request.get('op') != 'analyze':
            _fail('UNKNOWN_OPERATION', 'Операция не поддерживается.')
        _object(request, {'v', 'op', 'source_name', 'source_bytes_b64'})
        raw, extension, digest = _snapshot(request)
        surfaces, _, _, _, preview, findings = _analysis(raw, extension, digest)
        response = {'v': 3, 'ok': True, 'document': {
            'sha256': digest, 'size': len(raw), 'profile': PROFILES[extension],
            'coverage': 'complete', 'export_allowed': True},
            'preview': preview, 'findings': findings, 'surfaces': surfaces,
            'manifest_digest': _digest(surfaces)}
        return _bounded_response(response)
    except EngineError as exc:
        return {'v': 3, 'ok': False, 'error': {'code': exc.code, 'message': exc.message}}
    except UnicodeDecodeError:
        return {'v': 3, 'ok': False, 'error': {'code': 'INVALID_UTF8', 'message': 'Требуется корректный UTF-8.'}}
    except (ValueError, expat.ExpatError, csv.Error):
        return {'v': 3, 'ok': False, 'error': {'code': 'INVALID_FORMAT', 'message': 'Документ повреждён или формат не поддерживается.'}}
    except Exception:
        return {'v': 3, 'ok': False, 'error': {'code': 'INTERNAL_ERROR', 'message': 'Внутренняя ошибка обработки.'}}
