# Сборочный артефакт Python sidecar

Перед сборкой под Windows x64 положите исполняемый файл Python-ядра с именем
`neitra-engine-x86_64-pc-windows-msvc.exe` в эту папку. Путь в `externalBin`
при этом остаётся `binaries/neitra-engine`; Tauri удаляет суффикс целевой
платформы при упаковке. Обмен с ядром идёт через stdin/stdout, без аргументов
командной строки и HTTP-порта.

Для Python `onedir` обязателен каталог `_internal` с библиотеками, который
сопровождает exe. Скрипт `../stage_sidecar.py` копирует этот каталог из
результата PyInstaller, а `bundle.resources` кладёт его рядом с боковым exe в
Windows-установке. Без него Tauri-сборка должна завершиться ошибкой.

