# Сборка Windows x64

Инструкция повторяет основные шаги [`windows-build.yml`](../../.github/workflows/windows-build.yml). Все команды выполняются в PowerShell из корня клона репозитория. Результат — диагностический неподписанный NSIS-установщик; этот процесс не выпускает релиз и не подписывает приложение.

## Среда

- Windows x64 и компоненты сборки Tauri 2 для Windows/MSVC.
- Python 3.12 x64.
- Node.js 20 и npm.
- Rust stable с MSVC toolchain; workflow использует `rustup`.
- Сеть нужна сборочной машине для установки зависимостей и инструментов.

## 1. Проверить Python-ядро и собрать sidecar

Команды должны завершаться с кодом `0`. При первой ошибке остановитесь и сначала устраните её.

```powershell
$env:PYTHONPATH = Join-Path $PWD 'engine'
python -m unittest discover -s engine/tests -v
if ($LASTEXITCODE -ne 0) { throw 'Python tests failed' }

Push-Location engine
try {
    python -m pip install --disable-pip-version-check "pyinstaller==6.15.0"
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller install failed' }

    python -m PyInstaller --noconfirm --clean --onedir --contents-directory _internal --name neitra-engine sidecar_entry.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed' }
}
finally {
    Pop-Location
}
```

Здесь намеренно используется PyInstaller `--onedir`: Tauri упаковывает `neitra-engine.exe` и полный непустой каталог `_internal` как отдельные части sidecar. Не заменяйте этот вариант на `--onefile`.

## 2. Проверить и передать sidecar в Tauri

```powershell
python ci/windows_sidecar_smoke.py engine/dist/neitra-engine/neitra-engine.exe
if ($LASTEXITCODE -ne 0) { throw 'Frozen sidecar smoke failed' }

python src-tauri/stage_sidecar.py engine/dist/neitra-engine
if ($LASTEXITCODE -ne 0) { throw 'Sidecar staging failed' }
```

Smoke запускает замороженный движок. Скрипт `stage_sidecar.py` проверяет, что exe — Windows x64, и копирует его вместе с `_internal` в `src-tauri/binaries/`, откуда Tauri включает обе части в пакет.

## 3. Собрать интерфейс

```powershell
Push-Location ui
try {
    npm ci
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed' }

    node scripts/startup-smoke.mjs
    if ($LASTEXITCODE -ne 0) { throw 'UI startup smoke failed' }

    npm run build
    if ($LASTEXITCODE -ne 0) { throw 'UI build failed' }
}
finally {
    Pop-Location
}
```

## 4. Проверить Rust и собрать установщик

```powershell
rustup toolchain install stable --profile minimal
if ($LASTEXITCODE -ne 0) { throw 'Rust toolchain install failed' }
rustup default stable
if ($LASTEXITCODE -ne 0) { throw 'Could not select Rust stable' }

cargo metadata --locked --manifest-path src-tauri/Cargo.toml --format-version 1 > $null
if ($LASTEXITCODE -ne 0) { throw 'Locked dependency check failed' }

cargo test --locked --manifest-path src-tauri/Cargo.toml --lib
if ($LASTEXITCODE -ne 0) { throw 'Rust tests failed' }

.\ui\node_modules\.bin\tauri.cmd build
if ($LASTEXITCODE -ne 0) { throw 'Tauri build failed' }

git diff --exit-code -- src-tauri/Cargo.lock
if ($LASTEXITCODE -ne 0) { throw 'Cargo.lock changed during build' }
```

Сборка создаёт NSIS-пакет в `src-tauri/target/release/bundle/nsis/`. Затем workflow проверяет установку и удаление командой:

```powershell
.\ci\windows_installer_smoke.ps1
```

## Текущий проверенный кандидат

[Windows CI #41](https://github.com/imanuglyone/neitra/actions/runs/37179637506) и [Engine CI #37](https://github.com/imanuglyone/neitra/actions/runs/37179637504) — success на исходном commit `ba6b7ca193e12406d8c7da60170db8f7853a177c`. 100 Python-проверок (99 PASS, 1 POSIX-only skip), 49 Rust-проверок; frontend, frozen/installed sidecar для пяти форматов и двух режимов замен, NSIS установка/обновление значков/ярлыки/удаление прошли. Это диагностическая CI-проверка, а не ручная приёмка GUI на целевом компьютере.

Артефакт Windows run — неподписанный диагностический установщик; ссылка доступна до 11 октября 2026 года. Описание ограничений пакета и ручной проверки — в [DELIVERY.md](../installer/DELIVERY.md) и [WINDOWS_SMOKE.md](../project/WINDOWS_SMOKE.md).
