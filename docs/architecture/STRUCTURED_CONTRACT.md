# Дополнение 0.1.4 · обозначения повторов

Экспорт получает необязательное поле `replacement_mode`: `mask` или `labels.v1`. Без поля сохраняется прежний `[СКРЫТО]`. Анализ и ответы не меняются. UI выбирает обозначения по умолчанию и показывает текущий способ замены; произвольная замена от клиента не принимается. Порядок, точные повторы и исключение коллизий заданы в [REPLACEMENT_LABELS.md](REPLACEMENT_LABELS.md). Старые примеры ниже описывают legacy-режим.

Результат по-прежнему повторно читается и проверяется независимо; источник, снимок анализа и решения должны совпадать. Таблица исходных соответствий не записывается в журнал или отдельный файл. Обратная подстановка и ручное выделение пока не поддерживаются.

# Structured file profiles

The structured engine profiles inspect immutable snapshots of XML, CSV, and
JSON files. The renderer passes a selected path to the Rust bridge; the bridge
reads that file once, removes the path from the engine request, and sends only
the simple file name and base64 encoded bytes. The Python engine does not reopen
the renderer path.

## Engine requests

Analysis requests have exactly these fields:

~~~json
{"v":3,"op":"analyze","source_name":"report.json","source_bytes_b64":"..."}
~~~

Export requests add the analyzed source hash, profile, surface manifest digest,
complete decision list, and user selected output directory:

~~~json
{"v":3,"op":"export","source_name":"report.json","source_bytes_b64":"...","source_sha256":"...","profile":"json.tree.v1","manifest_digest":"...","decisions":[{"id":"...","action":"redact"}],"output_dir":"..."}
~~~

The accepted profiles are xml.infoset.v1, csv.cells.v1, and json.tree.v1.
The snapshot limit is 2 MiB. Parsing is bounded to 30,000 structural nodes,
10,000 visible string surfaces and findings, depth 64, a five second parsing
budget, a 4 MiB preview, and an 8 MiB JSON response.

## Analysis response

Successful analysis returns document, preview, findings, surfaces, and
manifest_digest. Each surface has an opaque id, a numeric structural location,
and its inspected text. XML and JSON locations use child/key indexes rather
than document names or raw JSON keys.

The preview is exactly the surface text joined with one newline. Findings use
Unicode codepoint offsets into that preview and also include surface-local
offsets. The manifest digest is SHA-256 over the canonical JSON encoding of the
ordered surface list using UTF-8, sorted object keys, and compact separators.

coverage: complete means every supported visible string surface was inspected
by the configured detectors. It does not promise that the detectors recognize
every possible PII value.

## Profile behavior

- **XML:** element text, text after child elements, attributes, CDATA,
  comments, and processing-instruction data are inspected. DTDs and entity
  declarations are rejected. Element names, attribute names, namespace
  declarations, and processing-instruction targets are structural; a detector
  match in one rejects the document because editing it could change meaning.
  Export preserves the parsed XML structure and reports
  xml-lexical-normalization.v1.
- **CSV:** all cells are inspected, including quoted multiline cells. The
  delimiter must be unambiguous among comma, semicolon, tab, and pipe. Cells
  that appear to start formulas are rejected; literal Russian phone numbers
  beginning with +7 remain supported. Export preserves row and cell values
  while normalizing quoting and line endings, reported as
  csv-lexical-normalization.v1.
- **JSON:** all string values and object keys are inspected. Duplicate source
  keys, non-finite numeric constants, excessive depth, and keys that collide
  after redaction are rejected. Numeric tokens are retained without floating
  point conversion. Export preserves ordered object members and array
  structure while normalizing whitespace and string escaping, reported as
  json-lexical-normalization.v1.

Repeated identical findings must receive the same action. Export requires an
exact decision for every current finding and rejects source-hash or manifest
mismatches.

## Export verification

The engine writes a randomized same-extension file in the selected directory
through a temporary staged file. It reopens that file, reparses it, compares
the full profile structure with the expected structure after decisions, checks
selected values for residue, and publishes only after verification. Successful
responses return a nested output object containing the published path, output
and source hashes, profile, manifest digest, redacted and kept counts, residual
findings, verification flags, and the declared lexical losses.

## Candidate rules and independent verification

Structured profiles additionally use bounded Russian PII candidate rules: person, address, passport, birthdate, account, organization, INN, SNILS, OGRN and KPP. Ambiguous shapes require semantic XML field, JSON key or CSV header hints. Hints stay local and are absent from manifest locations and reasons. All candidates remain possible; synthetic tests and candidate counts are not precision/recall measurements. Numeric JSON tokens remain unchanged and are not candidate string surfaces.

The expected export structure is derived from the original source before writer mutation, with a separate replacement algorithm. Adversarial serializer tests reject destruction of an unrelated field for all three formats. Source-derived expected structure is compared with the reopened serialized output.
