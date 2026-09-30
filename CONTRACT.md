# Нейтра — вертикальный срез v0.1

Решение D-009: Tauri 2/Rust + React/TypeScript/Vite + Python 3.12 sidecar. Это новая кодовая база; установленный бинарный выпуск не является исходником. На первом срезе поддерживается **только текстовый файл UTF-8** (с BOM или без). Это проверяемый профиль, остальные расширения должны получить явный отказ. Нет облака, обязательной LLM, локального HTTP-порта и фоновых сетевых запросов.

## Внешний контракт ядра

Один запрос и один ответ JSON UTF-8 через stdin/stdout в кадре `uint32 big-endian length + JSON bytes`; максимальный размер кадра 8 MiB. Sidecar не пишет диагностический текст в stdout. Версия сообщения `v: 1`. В первом срезе допустим один процесс на запрос; Rust держит очередь ровно из одного задания, timeout/kill и ресурсные ограничения уточняются в следующей версии. Пути не передаются через shell-строку. Неизвестный `op`, версия, поле, превышение лимита или ошибка чтения возвращают типизированную ошибку без текста документа.

`analyze` request: `{ "v":1, "op":"analyze", "path":"/absolute/path/file.txt" }`.

`analyze` response: `{ "v":1, "ok":true, "document": {"sha256":"hex", "size":123, "profile":"txt.utf8.v1", "coverage":"complete"}, "findings":[{"id":"stable per document", "category":"email|phone|inn|snils|person", "start":0, "end":8, "value":"exact input slice", "context":"at most 100 codepoints around occurrence", "confidence":"certain|possible", "origin":"visible_text", "reason":"short code"}], "uninspected":[] }`. Offsets count Unicode code points in decoded original text, end exclusive. `value` and `context` are intentionally transient and must never be written to logs/history. The filename may contain PII; it must not become the output basename.

`export` request: `{ "v":1, "op":"export", "path":"/absolute/path/file.txt", "source_sha256":"hex", "output_dir":"/absolute/path/dir", "decisions":[{"id":"finding-id", "action":"redact|keep"}] }`. Every finding requires an explicit decision in v0.1, including machine `certain`. No decision for unknown IDs, duplicates or a missing finding is accepted. The engine reanalyzes unchanged bytes and rejects a changed source. It writes a *new* generic named file, replaces accepted ranges with `[СКРЫТО]`, reopens the output using an independent read, checks each selected original value is absent from the text and reports residual candidates and any user-kept findings. The source is never overwritten; an output file is not advertised as verified until the checks pass. Error/unsupported/incomplete coverage never gets a success status.

`export` response: `{ "v":1, "ok":true, "output":{"path":"absolute new file", "sha256":"hex", "profile":"txt.utf8.v1", "check":"passed", "redacted":3, "kept":1, "residual_findings":1} }`. This states only a profile-specific check, not 100% absence of personal data. On failure: `{ "v":1, "ok":false, "error":{"code":"UPPER_SNAKE_CASE", "message":"user-safe text"} }`. Do not echo contents, values or input paths in error messages.

If two findings have the same original value and only one is redacted, the v0.1 verifier fails closed because that selected value is still present. Both can be redacted or both explicitly kept; later profiles may support a more precise verifier with independent occurrence tracking.

## Desktop bridge

Tauri commands are `select_files` (native TXT file picker, returns absolute paths and records canonical authorization), `select_output_dir` (returns and authorizes a directory), `read_preview({path})` (only a selected UTF-8 TXT; at most 1 MiB; returns `{text, sha256}` of the same bytes), `read_verified_output({path})` (only an output recorded after a successful checked export in this session; returns `{text, sha256}` up to 1 MiB after checking the current file hash), and `engine_request({request})` (forwards the framed v1 JSON and returns its JSON reply). The Rust host enforces that every analyze/export input path was selected in this session and every export destination was selected. Renderer-provided paths do not grant access merely by being present in a JSON object. For files within the preview limit, UI enables review only when the preview hash matches the analysis hash. Large TXT input up to 10 MiB is processed by the engine; preview above 1 MiB returns an explicit limit message, not a fabricated empty preview. Export still rechecks the source hash. The UI compares the verified output preview hash with the export response hash; if it cannot read the actual output, it labels the planned replacements as a plan instead of presenting them as the saved result.

## Boundaries and ownership

`engine/` owns Python package, sidecar protocol, TXT adapter, rules and tests. `ui/` owns React/TypeScript screens and theme; it does not implement file rewriting. `src-tauri/` owns Tauri commands, path selection, sidecar lifecycle and permissions. Shared JSON shape changes only by versioning this document and review by coordinator. UI preview is not proof of export validity. No developer may claim support of PDF/Office/archives from the first slice.

## Acceptance for the first slice

On synthetic UTF-8 input: find email and formatted RU phone; show context and categories; accept/reject separately; create a new file; retain rejected values with explicit status; check output by reopening; fail closed on source change, malformed UTF-8, unsupported extension, missing decisions, and output directory equal to source file. Automated tests must include those branches, overlapping matches, duplicate values, and no modification of input. At this stage scanner recall and false-positive rates are unknown; measured quality is a separate QAL task.
