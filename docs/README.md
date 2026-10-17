# Документация

Начните с [README проекта](../README.md) для текущих возможностей и ограничений. [Состояние проекта](project/PROJECT_STATE.md) содержит датированный рабочий снимок; для сборки используйте [BUILD.md](development/BUILD.md).

## Для пользователей

- [README проекта](../README.md) — возможности кандидата, поддерживаемые форматы и текущие ограничения.
- [WINDOWS_SMOKE.md](project/WINDOWS_SMOKE.md) — ручная проверка установленного приложения на вымышленных файлах.
- [Поставка Windows](installer/DELIVERY.md) — состав диагностического установщика и ещё не проверенные сценарии.

## Сборка и вклад в проект

- [Сборка Windows x64](development/BUILD.md) — повторение основных шагов CI и упаковка sidecar.
- [CONTRIBUTING.md](../CONTRIBUTING.md) — как подготовить вклад.
- [SECURITY.md](../SECURITY.md) — как сообщить о проблеме безопасности.
- [Windows build workflow](../.github/workflows/windows-build.yml) — точные шаги CI.

## Форматные контракты

- [CONTRACT.md](../CONTRACT.md) — внешний контракт ядра и desktop bridge.
- [FORMAT_CONTRACT_V2.md](architecture/FORMAT_CONTRACT_V2.md) — поверхности документов и ограниченный DOCX → TXT профиль.
- [STRUCTURED_CONTRACT.md](architecture/STRUCTURED_CONTRACT.md) — XML, CSV и JSON: структуры, правила анализа и проверка экспорта.
- [CSV_CONTRACT_DRAFT.md](architecture/CSV_CONTRACT_DRAFT.md) — проектный черновик; его предположения могут расходиться с текущим профилем CSV.

## Дизайн и интерфейс

- [PRISM.md](design/PRISM.md) — выбранное направление визуального оформления.
- [UI_REFERENCES.md](design/UI_REFERENCES.md) — заметки по макету и взаимодействию.
- Скриншоты в `assets/` — рендер настоящих UI-компонентов с вымышленным адаптером; они не подтверждают работу установленного GUI.

## Проект и качество

- [PROJECT_STATE.md](project/PROJECT_STATE.md) — актуальный на указанную дату статус и открытые проверки.
- [ROADMAP.md](project/ROADMAP.md) — направления дальнейшей работы.
- [QUALITY_REPORT.md](project/QUALITY_REPORT.md) — результаты измерений и их границы.
- [RISKS.md](project/RISKS.md) — известные риски и ограничения готовности.
- [ARCHITECTURE.md](project/ARCHITECTURE.md) — обзор компонентов.
- [DECISIONS.md](project/DECISIONS.md) — принятые решения.
- [DEVELOPMENT_PLAN.md](project/DEVELOPMENT_PLAN.md) и [BACKLOG.md](project/BACKLOG.md) — план и список задач.

## История

- [CHANGELOG.md](../CHANGELOG.md) — заметки об изменениях.
- [HANDOFF_LOG.md](project/HANDOFF_LOG.md) — записи о передаче работ и прежних проверках.

## Прототипы

Эти материалы фиксируют отдельные исследования. Само наличие прототипа не означает поддержку формата в приложении.

- [DOCX](../engine/prototypes/docx/README.md)
- [OOXML и другие части Office](../engine/prototypes/ooxml_misc/README.md)
- [PDF](../engine/prototypes/pdf/README.md)
- [Структурированные форматы](../engine/prototypes/structured/README.md)
- [Проверки качества ядра](../engine/quality/README.md)

## Обозначения повторов

[Контракт labels.v1](architecture/REPLACEMENT_LABELS.md): точные повторы, режим экспорта и независимая проверка.
