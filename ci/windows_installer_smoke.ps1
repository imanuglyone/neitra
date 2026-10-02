# Verify the actual NSIS installation on a disposable Windows CI runner.
# This checks installed files, shortcuts and the sidecar. A CI runner with
# WebView2 already present does not prove installation without that runtime.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$config = Get-Content -LiteralPath 'src-tauri/tauri.conf.json' -Raw | ConvertFrom-Json
if ($config.bundle.windows.nsis.installMode -ne 'currentUser') {
    throw 'The installer smoke test expects the currentUser NSIS install mode.'
}
if ($config.bundle.windows.webviewInstallMode.type -ne 'offlineInstaller') {
    throw 'The installer smoke test expects the bundled offline WebView2 installer.'
}

$programsDir = [Environment]::GetFolderPath('Programs')
$desktopDir = [Environment]::GetFolderPath('DesktopDirectory')
$shortcutName = "$($config.productName).lnk"

function Get-NeitraStartShortcuts {
    if (Test-Path -LiteralPath $programsDir) {
        Get-ChildItem -LiteralPath $programsDir -Filter $shortcutName -File -Recurse
    }
}

function Get-NeitraDesktopShortcuts {
    if (Test-Path -LiteralPath $desktopDir) {
        Get-ChildItem -LiteralPath $desktopDir -Filter $shortcutName -File
    }
}

function Get-NeitraShortcuts {
    Get-NeitraStartShortcuts
    Get-NeitraDesktopShortcuts
}

function Assert-NeitraShortcuts([string]$mainExe) {
    $startShortcuts = @(Get-NeitraStartShortcuts)
    if ($startShortcuts.Count -ne 1) {
        throw "Expected one per-user Start menu shortcut; found $($startShortcuts.Count)."
    }
    # Desktop shortcut is checked when present. The interactive installer lets
    # the user choose it, while silent-mode behavior can vary by Tauri version.
    $shortcuts = @(Get-NeitraShortcuts)
    $shell = New-Object -ComObject WScript.Shell
    foreach ($shortcut in $shortcuts) {
        $target = $shell.CreateShortcut($shortcut.FullName).TargetPath
        if (-not [string]::Equals($target, $mainExe, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Shortcut $($shortcut.FullName) targets $target instead of $mainExe"
        }
    }
}

$uninstallRoot = 'Registry::HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Uninstall'

function Get-NeitraInstallEntries {
    if (-not (Test-Path -LiteralPath $uninstallRoot)) {
        return
    }
    $matching = @(
        Get-ChildItem -LiteralPath $uninstallRoot | ForEach-Object {
            $entry = Get-ItemProperty -LiteralPath $_.PSPath
            if ($entry.PSObject.Properties['DisplayName'] -and
                $entry.PSObject.Properties['DisplayVersion'] -and
                $entry.DisplayName -eq $config.productName -and
                $entry.DisplayVersion -eq $config.version) {
                $entry
            }
        }
    )
    return $matching
}

if (@(Get-NeitraInstallEntries).Count -ne 0) {
    throw 'The CI runner already has this application version installed.'
}
if (@(Get-NeitraShortcuts).Count -ne 0) {
    throw 'The CI runner already has shortcuts with this product name.'
}

$installers = @(Get-ChildItem -LiteralPath 'src-tauri/target/release/bundle/nsis' -Filter '*-setup.exe' -File)
if ($installers.Count -ne 1) {
    throw "Expected exactly one NSIS setup executable; found $($installers.Count)."
}

$installDir = $null
try {
    $install = Start-Process -FilePath $installers[0].FullName -ArgumentList '/S' -Wait -PassThru
    if ($install.ExitCode -ne 0) {
        throw "Silent NSIS installation failed with exit code $($install.ExitCode)."
    }

    $entries = @()
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        $entries = @(Get-NeitraInstallEntries)
        if ($entries.Count -gt 0) { break }
        Start-Sleep -Seconds 1
    }
    if ($entries.Count -ne 1) {
        throw "Expected one matching per-user uninstall entry; found $($entries.Count)."
    }
    if (-not $entries[0].PSObject.Properties['InstallLocation']) {
        throw 'The uninstall entry does not contain InstallLocation.'
    }
    $installDir = ([string]$entries[0].InstallLocation).Trim().Trim('"')
    if (-not [IO.Path]::IsPathFullyQualified($installDir)) {
        throw "InstallLocation is not an absolute path: $installDir"
    }

    $mainExe = Join-Path $installDir 'neitra.exe'
    $sidecar = Join-Path $installDir 'neitra-engine.exe'
    $uninstaller = Join-Path $installDir 'uninstall.exe'
    $installedRuntime = Join-Path $installDir '_internal'
    foreach ($file in @($mainExe, $sidecar, $uninstaller)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "The installed package is missing $file"
        }
    }
    if (-not (Test-Path -LiteralPath $installedRuntime -PathType Container)) {
        throw "The installed package is missing $installedRuntime"
    }
    Assert-NeitraShortcuts $mainExe

    $stagedSidecar = 'src-tauri/binaries/neitra-engine-x86_64-pc-windows-msvc.exe'
    if ((Get-FileHash -LiteralPath $stagedSidecar -Algorithm SHA256).Hash -ne
        (Get-FileHash -LiteralPath $sidecar -Algorithm SHA256).Hash) {
        throw 'The installed sidecar does not match the staged executable.'
    }

    $stagedRuntime = (Resolve-Path -LiteralPath 'src-tauri/binaries/_internal').ProviderPath
    $stagedFiles = @(Get-ChildItem -LiteralPath $stagedRuntime -Recurse -File)
    $installedFiles = @(Get-ChildItem -LiteralPath $installedRuntime -Recurse -File)
    if ($stagedFiles.Count -eq 0 -or $stagedFiles.Count -ne $installedFiles.Count) {
        throw 'The installed _internal file count does not match the staged runtime.'
    }
    foreach ($file in $stagedFiles) {
        $relative = [IO.Path]::GetRelativePath($stagedRuntime, $file.FullName)
        $installedFile = Join-Path $installedRuntime $relative
        if (-not (Test-Path -LiteralPath $installedFile -PathType Leaf)) {
            throw "The installed runtime is missing $relative"
        }
        if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne
            (Get-FileHash -LiteralPath $installedFile -Algorithm SHA256).Hash) {
            throw "The installed runtime differs from the staged file $relative"
        }
    }

    python ci/windows_sidecar_smoke.py $sidecar
    if ($LASTEXITCODE -ne 0) {
        throw "The installed sidecar smoke test failed with exit code $LASTEXITCODE."
    }
    Write-Host "Installed NSIS package and sidecar verified at $installDir"
}
finally {
    if ($installDir) {
        $uninstaller = Join-Path $installDir 'uninstall.exe'
        if (Test-Path -LiteralPath $uninstaller -PathType Leaf) {
            $remove = Start-Process -FilePath $uninstaller -ArgumentList '/S' -Wait -PassThru
            if ($remove.ExitCode -ne 0) {
                throw "Silent NSIS uninstallation failed with exit code $($remove.ExitCode)."
            }
            for ($attempt = 0; $attempt -lt 30; $attempt++) {
                if (@(Get-NeitraInstallEntries).Count -eq 0 -and
                    -not (Test-Path -LiteralPath (Join-Path $installDir 'neitra.exe')) -and
                    -not (Test-Path -LiteralPath (Join-Path $installDir 'neitra-engine.exe')) -and
                    @(Get-NeitraShortcuts).Count -eq 0) {
                    break
                }
                Start-Sleep -Seconds 1
            }
            if (@(Get-NeitraInstallEntries).Count -ne 0 -or
                (Test-Path -LiteralPath (Join-Path $installDir 'neitra.exe')) -or
                (Test-Path -LiteralPath (Join-Path $installDir 'neitra-engine.exe')) -or
                @(Get-NeitraShortcuts).Count -ne 0) {
                throw 'Silent NSIS uninstallation left its registry entry, executables or shortcuts.'
            }
            Write-Host 'Silent NSIS uninstallation verified.'
        }
    }
}
