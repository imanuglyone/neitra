# Итерация 0.2.0 · ручные диапазоны, PDF/XLSX/OCR

Рабочий контракт от 04.10.2026; готовность определяется тестами и Windows CI. Источник не перезаписывается. Legacy v1/v2/v3 анализ и запросы без новых полей сохраняют семантику.

## Ручное выделение

Экспорт v1/v2/v3 и v4 принимает необязательный `manual_redactions`: массив до 1000 элементов точной формы `{surface_id, start, end}`. Индексы — Unicode codepoints, полуоткрытый диапазон. TXT поверхность `txt:body`; DOCX — `texts[].id`; XML/CSV/JSON и v4 — `surfaces[].id`. Диапазон лежит строго внутри одной поверхности, содержит непустой не только пробельный текст и не пересекает автоматические или другие ручные находки. Переход через границу поля/части отклоняется. Неизвестные поля/поверхности, bool вместо int, отрицательные/обратные/повторные/пересекающиеся диапазоны отклоняются до записи.

Ручная находка имеет ID `manual:{surface_id}:{start}:{end}`, категорию document, reason `manual.selection.v1`, origin visible_text, confidence possible. Значение и контекст заново извлекает ядро из проверенного снимка; renderer не отправляет исходный текст или произвольную замену. Порядок меток: все автоматические находки в прежнем порядке, затем ручные в порядке поверхностей/start/end. Это сохраняет автоматические метки. Writer сортирует по координатам, verifier независимо проверяет полную ожидаемую проекцию. Decisions содержат все автоматические и ручные ID ровно один раз. Legacy без диапазонов работает как раньше.

UI: выделение в оригинале и команда «Скрыть выделенное»; явно сообщить пересечение/границу. Удаление ручного диапазона и его добавление входят в общий Undo/Redo до 50 действий. История хранит диапазоны вместе с решениями, очищает устаревший результат; экспорт запрещает изменения. Ручные диапазоны включены в поиск, подсветку, план замен и массовое действие. Повторы вручную не угадываются; отдельное выделение каждого вхождения, обычные автоматические точные повторы сохраняются.

## Новые форматы · протокол v4

Desktop analyze: `{v:4,op:"analyze",path}`. Host читает только файл из доверенного диалога, ограничивает размер и передаёт sidecar snapshot `{v,op,source_name,source_bytes_b64}`. Export desktop: `{v:4,op:"export",path,source_sha256,profile,manifest_digest,output_dir,decisions,replacement_mode?,manual_redactions?}`. Host привязывает к тому же анализу/снимку/папке и одноразовому нативному согласию на объявленные потери. Sidecar получает source_name/source_bytes_b64 вместо path. Новая версия не расширяет полномочия старых.

Analyze response: v4/ok, document `{sha256,size,profile,coverage,export_allowed,block_codes}`, preview, surfaces `{id,location,text}`, findings (форма structured v3), manifest_digest, declared_losses, warnings. Preview — join surface texts with LF; глобальные координаты включают один LF между поверхностями. Hash manifest — SHA256 UTF8 JSON surfaces, ensure_ascii=False, sort_keys=True, separators=(',',':'). Blocked document не экспортируется; никакой «всё очищено» гарантии по отсутствию находок.

Export response: v4/ok/output `{path,sha256,profile,verified:true,reopened:true,source_sha256,manifest_digest,redacted,kept,residual_findings,declared_losses}`. Результат проверяется в staging и после атомарной публикации случайного имени без перезаписи. Host повторно проверяет bytes hash, расширение, профили/счётчики/согласие/потери. Просмотр бинарного результата — отдельный статус проверки, не UTF8 decode.

## Интерфейс адаптеров Python

`xlsx.py` и `paged.py` предоставляют `inspect(raw:bytes, source_name:str)->dict`, `render(raw,source_name,edits:list[dict])->bytes`, `verify(raw,source_name,output:bytes,edits:list[dict])->dict`.

inspect keys: profile, surfaces, declared_losses, warnings, block_codes. Surface — только id/location/text, deterministic stable order; дополнительные внутренние данные допустимы, не отправляются наружу. Нет block_codes означает допустимый профиль. Edits точной формы `{surface_id,start,end,replacement}`, только выбранные redact-диапазоны; replacement назначает координатор по mask/labels contract. verify заново читает исходник и результат, независимо восстанавливает ожидаемый output и сверяет все изменённые и соседние данные. Возвращает `{residual_findings:int}`; при несоответствии EngineError VERIFY_FAILED. Не вызывать render внутри verifier. inspect/render/verify не пишут пользовательские файлы и не логируют пути/содержимое; staging/publication принадлежит binary.py. Все лимиты до разворачивания/рендеринга/запуска OCR.

## Объявленные профили

- XLSX `xlsx.cells.v1` → XLSX: обычные значения ячеек и имена листов, включая hidden sheets/rows/columns. Только ограниченный профиль без макросов, формул, внешних связей, рисунков/диаграмм/объектов и неизвестных OOXML parts. Числа/dates/bools остаются неизменны, текстовые поля сканируются и заменяются, названия листов проверяются на коллизии и ограничения Excel. Свойства автора/комментарии/гиперссылки/defined names либо сканируются, либо явно удаляются по политике `xlsx-clean-workbook.v1`; не копировать исходный ZIP целиком. Безопасно сохранённый выход остаётся XLSX.
- PDF `pdf.raster-pages.v1` → PDF: каждая видимая страница рендерится, OCR rus+eng всех страниц + текстовый слой, диапазоны привязаны к областям. Новый PDF содержит только заново созданные изображения страниц; исходные тексты/attachments/forms/annotations/JS/metadata не переносятся (`pdf-raster-pages.v1`). Подпись/формы/поиск/редактируемый текст теряются, OCR требует визуальной проверки. Если текстовый слой и OCR неоднозначно соотносятся, не объявлять полный охват; блокировать неотображаемые выбранные диапазоны. Соседние пиксели вне объявленных областей должны сохраняться; labels ограничены областью удаления.
- PNG/JPEG `image.ocr.v1` → PNG: OCR rus+eng локально, выделение в извлечённом тексте заменяет соответствующие области. Новый PNG без исходного metadata (`image-reencode.v1`). Слишком большие/многокадровые/неизвестные изображения отклоняются. OCR не является гарантией распознавания.

## Приёмка

Unicode/emoji, подмена source/manifest, неизвестные диапазоны, пересечения, соседний текст, keep, коллизии меток/листов, формулы/links/media, сканированный PDF, русский/английский OCR, repeat/undo/focus/две темы. Проверка forged writer независимым verifier. Windows frozen+installed sidecar включает реальные PDF/XLSX/OCR и manual примеры, pinned offline OCR runtime/languages и notices. TEST.XML и разметка остаются локальными. Main не объединяется автоматически.
