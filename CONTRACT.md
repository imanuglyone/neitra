# Дополнение 0.2 · ручные диапазоны и бинарные форматы

Экспорт v1/v2/v3/v4 принимает необязательные проверяемые `manual_redactions`. Ручные повторы выбираются отдельно; независимая проекция проверяет каждый выбранный диапазон, сохраняя невыбранные вхождения. PDF, XLSX и PNG/JPEG используют отдельный снимок v4, объявленные потери, одноразовое нативное согласие и проверку бинарного результата. Старые версии не получают права чтения новых форматов. Актуальные схемы и ограничения: [MANUAL_AND_BINARY_CONTRACT.md](docs/architecture/MANUAL_AND_BINARY_CONTRACT.md) и [BINARY_FORMATS.md](docs/architecture/BINARY_FORMATS.md). Готовность Windows-пакета подтверждается CI и отдельной приёмкой.

# Дополнение 0.1.4 · обозначения повторов

Экспорт получает необязательное поле `replacement_mode`: `mask` или `labels.v1`. Без поля сохраняется прежний `[СКРЫТО]`. Анализ и ответы не меняются. UI выбирает обозначения по умолчанию и показывает текущий способ замены; произвольная замена от клиента не принимается. Порядок, точные повторы и исключение коллизий заданы в [REPLACEMENT_LABELS.md](docs/architecture/REPLACEMENT_LABELS.md). Старые примеры ниже описывают legacy-режим.

Результат по-прежнему повторно читается и проверяется независимо; источник, снимок анализа и решения должны совпадать. Таблица исходных соответствий не записывается в журнал или отдельный файл. Обратная подстановка пока не поддерживается; ручное выделение добавлено в итерации 0.2 выше.

# Current contract notice — 2026-10-03

The v1 TXT contract below remains unchanged. Historical v2 restrictions at the end describe the earlier minimal DOCX snapshot. The current DOCX profile is `docx.word-text-to-txt.v2`: body/tables, headers/footers, footnotes/endnotes/comments become TXT; known formatting, properties and media are excluded by declared policy. The native host obtains one-use loss consent; unknown or unsafe parts block export. See docs/architecture/FORMAT_CONTRACT_V2.md for current constraints.

XML/CSV/JSON use the separate bounded snapshot v3 contract in docs/architecture/STRUCTURED_CONTRACT.md. They retain their extension and verify reopened structure against expected source-derived edits. Coverage describes inspected surfaces, never measured detection recall.

# Нейтра — вертикальный срез v0.1

Решение D-009: Tauri 2/Rust + React/TypeScript/Vite + Python 3.12 sidecar. Это новая кодовая база; установленный бинарный выпуск не является исходником. Контракт `v:1` ниже поддерживает **только текстовый файл UTF-8** (с BOM или без). `v:2` вводит узкий профиль DOCX, описанный в конце документа. Нет облака, обязательной LLM, локального HTTP-порта и фоновых сетевых запросов.

## Внешний контракт ядра

Один запрос и один ответ JSON UTF-8 через stdin/stdout в кадре `uint32 big-endian length + JSON bytes`; максимальный размер кадра 8 MiB. Sidecar не пишет диагностический текст в stdout. Версия сообщения `v: 1`. В первом срезе допустим один процесс на запрос; Rust держит очередь ровно из одного задания, timeout/kill и ресурсные ограничения уточняются в следующей версии. Пути не передаются через shell-строку. Неизвестный `op`, версия, поле, превышение лимита или ошибка чтения возвращают типизированную ошибку без текста документа.

`analyze` request: `{ "v":1, "op":"analyze", "path":"/absolute/path/file.txt" }`.

`analyze` response: `{ "v":1, "ok":true, "document": {"sha256":"hex", "size":123, "profile":"txt.utf8.v1", "coverage":"complete"}, "findings":[{"id":"stable per document", "category":"email|phone|inn|snils|person", "start":0, "end":8, "value":"exact input slice", "context":"at most 100 codepoints around occurrence", "confidence":"certain|possible", "origin":"visible_text", "reason":"short code"}], "uninspected":[] }`. Offsets count Unicode code points in decoded original text, end exclusive. `value` and `context` are intentionally transient and must never be written to logs/history. The filename may contain PII; it must not become the output basename.

`export` request: `{ "v":1, "op":"export", "path":"/absolute/path/file.txt", "source_sha256":"hex", "output_dir":"/absolute/path/dir", "decisions":[{"id":"finding-id", "action":"redact|keep"}] }`. Every finding requires an explicit decision in v0.1, including machine `certain`. No decision for unknown IDs, duplicates or a missing finding is accepted. The engine reanalyzes unchanged bytes and rejects a changed source. It writes a *new* generic named file, replaces accepted ranges with `[СКРЫТО]`, reopens the output using an independent read, checks each selected original value is absent from the text and reports residual candidates and any user-kept findings. The source is never overwritten; an output file is not advertised as verified until the checks pass. Error/unsupported/incomplete coverage never gets a success status.

`export` response: `{ "v":1, "ok":true, "output":{"path":"absolute new file", "sha256":"hex", "profile":"txt.utf8.v1", "check":"passed", "redacted":3, "kept":1, "residual_findings":1} }`. This states only a profile-specific check, not 100% absence of personal data. On failure: `{ "v":1, "ok":false, "error":{"code":"UPPER_SNAKE_CASE", "message":"user-safe text"} }`. Do not echo contents, values or input paths in error messages.

If two findings have the same original value and only one is redacted, the v0.1 verifier fails closed because that selected value is still present. Both can be redacted or both explicitly kept; later profiles may support a more precise verifier with independent occurrence tracking.

## Desktop bridge

Tauri commands are `select_files` (native TXT file picker, returns absolute paths and records canonical authorization), `select_output_dir` (returns and authorizes a directory), `read_preview({path})` (only a selected UTF-8 TXT; at most 1 MiB; returns `{text, sha256}` of the same bytes), `read_verified_output({path})` (only an output recorded after a successful checked export in this session; returns `{text, sha256}` up to 1 MiB after checking the current file hash), and `engine_request({request})` (forwards the framed v1 JSON and returns its JSON reply). The Rust host enforces that every analyze/export input path was selected in this session and every export destination was selected. Renderer-provided paths do not grant access merely by being present in a JSON object. For files within the preview limit, UI enables review only when the preview hash matches the analysis hash. Large TXT input up to 10 MiB is processed by the engine; preview above 1 MiB returns an explicit limit message, not a fabricated empty preview. Export still rechecks the source hash. The UI compares the verified output preview hash with the export response hash; if it cannot read the actual output, it labels the planned replacements as a plan instead of presenting them as the saved result.

### Tauri bridge additions in the experimental v2

The same `engine_request` transports v1 TXT and v2 DOCX requests; it does not grant access from a renderer-supplied path alone. The Rust host validates the exact request/response envelopes, recomputes the canonical v2 manifest digest, and verifies that findings reference valid spans and text ranges. After analysis it keeps the source hash, manifest digest, finding IDs and manifest surfaces in session memory; export must match that analysis and report exactly one valid part check per non-root surface. The host rejects `export_allowed=true` when coverage is incomplete, blocked, contains uninspected surfaces, or mislabels the deliberately excluded source filename. The native file picker currently accepts only `.txt` and `.docx`; v2 requests require a selected DOCX, and the output directory is separately selected through the native dialog.

Before the host grants a session-scoped `read_verified_output` permission, it canonicalizes the TXT path inside the selected destination directory, reopens the actual bytes, enforces a 12 MiB ceiling, validates UTF-8 and forbidden ASCII controls, and compares the computed SHA-256 with the sidecar's digest. A mismatch or read/validation error returns failure and stores no permission. `read_verified_output` is limited to 1 MiB for preview and rechecks the bytes' hash. If the complete verified output exceeds the preview limit, the UI may still report that export passed but must label the document preview as unavailable; failure to reopen/compare a smaller result must never produce a success state. This is a profile-specific integrity check, not a claim that all sensitive data has been found or removed.

## Boundaries and ownership

`engine/` owns Python package, sidecar protocol, TXT adapter, rules and tests. `ui/` owns React/TypeScript screens and theme; it does not implement file rewriting. `src-tauri/` owns Tauri commands, path selection, sidecar lifecycle and permissions. Shared JSON shape changes only by versioning this document and review by coordinator. UI preview is not proof of export validity. No developer may claim support of PDF/Office/archives from the first slice.

## Acceptance for the first slice

On synthetic UTF-8 input: find email and formatted RU phone; show context and categories; accept/reject separately; create a new file; retain rejected values with explicit status; check output by reopening; fail closed on source change, malformed UTF-8, unsupported extension, missing decisions, and output directory equal to source file. Automated tests must include those branches, overlapping matches, duplicate values, and no modification of input. At this stage scanner recall and false-positive rates are unknown; measured quality is a separate QAL task.

## Добавление v2: ограниченный DOCX → новый TXT

Схема и проверяемые инварианты описаны в [`docs/architecture/FORMAT_CONTRACT_V2.md`](docs/architecture/FORMAT_CONTRACT_V2.md). `v:1` не меняется. В `v:2` выбранный через нативный диалог DOCX сначала получает манифест всех ZIP-записей, связей и причин непроверенного покрытия. Ответ `analyze.ok:true` означает только сформированный отчёт; при `coverage:incomplete` или `export_allowed:false` экспорт запрещён. Сигнатура, локальные/центральные ZIP-заголовки, смещения и отсутствие неиндексированных байтов входят в проверку строгого профиля.

Экспорт возможен только для незашифрованного минимального OPC DOCX из ровно `[Content_Types].xml`, `_rels/.rels`, `word/document.xml` с ограниченной грамматикой `w:p/w:r/w:t`, без других частей, свойств, стилей, исправлений, комментариев, вложений, изображений и активного содержимого. Выход — **TXT UTF-8**, не отредактированный DOCX; интерфейс отдельно просит подтвердить потерю оформления для каждого файла. Известное ограничение: сейчас Rust проверяет только литерал `accepted_loss_policy`, без собственного нативного диалога или одноразового подтверждения; это нужно закрыть до выпуска. Все находки требуют решения, а источник, манифест и IDs сверяются с анализом того же сеанса перед записью. Новый TXT создаётся во временном файле, повторно открывается и проверяется, публикуется под случайным именем, затем вновь читается; исходник не перезаписывается. Хост выдаёт право открыть результат только при `OutputCheck.status=passed` и совпадении пути/хеша.

Текущая реализация и новый офлайн NSIS остаются диагностическими до прохождения Windows CI и ручной проверки GUI на целевом ПК. Обычные Word-документы чаще получат блокировку и предупреждение. `coverage:complete` относится к структуре **этого узкого профиля**, а не к полноте поиска ПДн; измеренного качества на реальных DOCX нет. PDF, XLSX, PPTX, CSV, XML, JSON, HTML, EML и ZIP присутствуют лишь в изолированных прототипах и не являются профилями приложения.
