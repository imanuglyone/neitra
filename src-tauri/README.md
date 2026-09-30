# Tauri host — вертикальный срез v0.1

Команды `invoke` для UI:

| Команда | Аргументы | Результат |
|---|---|---|
| `select_files` | нет | `string[]` с каноническими путями выбранных TXT; `[]` при отмене |
| `select_output_dir` | нет | `string \| null`; `null` при отмене |
| `read_preview` | `{path: string}` | `{text: string}`; только ранее выбранный TXT UTF-8, максимум 1 МиБ |
| `engine_request` | `{request: object}` | ответ ядра `{v:1,ok,...}` или типизированная ошибка той же формы |

Выбор файлов и папки происходит в нативном диалоге из Rust. Пути, переданные
напрямую со страницы без выбора, не проходят авторизацию. Все запросы к
Python отправляются кадром `uint32 big-endian + JSON`, ответ читается как сырые
байты (до 8 МиБ), вывод в stderr никогда не логируется. Каждое задание ждёт
очереди из одного обработчика; предельное время — 60 секунд. В приложение
не добавлены сетевой сервер, права на JavaScript shell или JavaScript fs.

`devUrl` в `tauri.conf.json` используется только для Vite при разработке;
установленная версия загружает собранные файлы `../ui/dist`.

## Сборка Windows x64

Сначала собираются UI и Python sidecar `onedir`, затем на Windows запускают
`python src-tauri/stage_sidecar.py engine/dist/neitra-engine` из каталога
`neitra`. Для `externalBin` Tauri использует
`binaries/neitra-engine-x86_64-pc-windows-msvc.exe`; ресурсы из `_internal`
попадают в `$RESOURCE/_internal`, а на Windows `$RESOURCE` — каталог основного
exe. Скрипт проверяет две части поставки и копирует их в `src-tauri/binaries`.
После сборки проверяют NSIS-пакет на машине без установленного Python.

Обычный мастер установки — штатный NSIS от Tauri, режим `currentUser`.
Фактическую возможность установки без администратора, WebView2, подпись,
антивирус и среду исполнения проверяют на целевых ПК. Сквозная Windows-сборка
в данном Linux workspace не проводилась: здесь отсутствуют `cargo` и `rustc`.

Документация: [Tauri sidecar](https://v2.tauri.app/develop/sidecar/),
[диалоги](https://v2.tauri.app/plugin/dialog/),
[NSIS](https://v2.tauri.app/distribute/windows-installer/),
[resources](https://v2.tauri.app/develop/resources/),
[сырые события shell](https://docs.rs/tauri-plugin-shell/latest/tauri_plugin_shell/process/enum.CommandEvent.html).
