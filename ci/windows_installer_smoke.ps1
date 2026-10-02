# Verify the actual NSIS installation on a disposable Windows CI runner.
# This checks installed files, shortcuts, the sidecar and uninstall cleanup.
# A CI runner with WebView2 already present does not prove installation without that runtime.

param([switch]$RunProcessCleanupFaultTests)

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
$uninstallRoot = 'Registry::HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Uninstall'
$script:baselineProcesses = @{}
$script:trackedProcesses = @{}
$script:skipCleanupDelayForTests = $false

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

function Test-NeitraCreationDateValue([object]$value) {
    if ($null -eq $value -or [string]::IsNullOrWhiteSpace([string]$value)) { return $false }
    if ($value -is [datetime]) { return $value -ne [datetime]::MinValue }
    $raw = [string]$value
    $parsed = [datetime]::MinValue
    if ([datetime]::TryParse($raw, [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind, [ref]$parsed)) {
        return $parsed -ne [datetime]::MinValue
    }
    $match = [regex]::Match($raw, '^(?<date>\d{14})\.\d{6}[+-]\d{3}$')
    return $match.Success -and [datetime]::TryParseExact($match.Groups['date'].Value, 'yyyyMMddHHmmss',
        [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::None, [ref]$parsed)
}

function Invoke-NeitraCleanupDelay([int]$milliseconds) {
    if ($script:skipCleanupDelayForTests) { return }
    Start-Sleep -Milliseconds $milliseconds
}

function Invoke-NeitraStopProcess([int]$processId) {
    Stop-Process -Id $processId -Force -ErrorAction Stop
}

function Get-NeitraProcesses {
    $items = @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'neitra.exe' OR Name = 'neitra-engine.exe'")
    foreach ($item in $items) {
        $executablePath = [string]$item.ExecutablePath
        if ([string]::IsNullOrWhiteSpace($executablePath)) {
            throw "Cannot verify executable path for process $($item.Name) with PID $($item.ProcessId)."
        }
        [pscustomobject]@{
            Id = [int]$item.ProcessId
            Name = [string]$item.Name
            CreationDate = [string]$item.CreationDate
            Path = [IO.Path]::GetFullPath($executablePath)
        }
    }
}

function Get-NeitraProcessSnapshot {
    $snapshot = @{}
    foreach ($process in @(Get-NeitraProcesses)) {
        $snapshot[[string]$process.Id] = $process
    }
    return $snapshot
}

function Test-NeitraProcessIsNew([pscustomobject]$process, [hashtable]$snapshot) {
    $key = [string]$process.Id
    foreach ($knownSnapshot in @($snapshot, $script:baselineProcesses)) {
        if (-not $knownSnapshot.ContainsKey($key)) { continue }
        $previous = $knownSnapshot[$key]
        $samePath = [string]::Equals([string]$previous.Path, [string]$process.Path, [StringComparison]::OrdinalIgnoreCase)
        if (-not $samePath) { return $true }

        $previousDateValid = Test-NeitraCreationDateValue $previous.CreationDate
        $currentDateValid = Test-NeitraCreationDateValue $process.CreationDate
        if (-not $previousDateValid -or -not $currentDateValid) {
            return $false
        }
        if ([string]::Equals([string]$previous.CreationDate, [string]$process.CreationDate, [StringComparison]::Ordinal)) {
            return $false
        }
    }
    return $true
}

function Get-NeitraInstallProcesses([string]$installDir) {
    $mainExe = [IO.Path]::GetFullPath((Join-Path $installDir 'neitra.exe'))
    $sidecar = [IO.Path]::GetFullPath((Join-Path $installDir 'neitra-engine.exe'))
    foreach ($process in @(Get-NeitraProcesses)) {
        if ([string]::Equals($process.Path, $mainExe, [StringComparison]::OrdinalIgnoreCase) -or
            [string]::Equals($process.Path, $sidecar, [StringComparison]::OrdinalIgnoreCase)) {
            $process
        }
    }
}

function Register-NeitraInstallProcesses([string]$installDir) {
    foreach ($process in @(Get-NeitraInstallProcesses $installDir)) {
        if (Test-NeitraProcessIsNew $process $script:baselineProcesses) {
            $script:trackedProcesses[[string]$process.Id] = $process
        }
    }
}

function Wait-NeitraMainProcess([string]$mainExe, [string]$installDir, [hashtable]$beforeLaunch) {
    $expectedPath = [IO.Path]::GetFullPath($mainExe)
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ([DateTime]::UtcNow -lt $deadline) {
        foreach ($process in @(Get-NeitraInstallProcesses $installDir)) {
            if ($process.Name -ieq 'neitra.exe' -and
                [string]::Equals($process.Path, $expectedPath, [StringComparison]::OrdinalIgnoreCase) -and
                (Test-NeitraProcessIsNew $process $beforeLaunch)) {
                $script:trackedProcesses[[string]$process.Id] = $process
                return $process
            }
        }
        Start-Sleep -Milliseconds 250
    }
    throw "Launching a product shortcut did not start neitra.exe from $expectedPath within 30 seconds."
}

function Get-NeitraProcessById([int]$processId) {
    Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $processId" -ErrorAction Stop
}

function Stop-NeitraTrackedProcess([pscustomobject]$tracked, [scriptblock]$queryProcess = $null, [scriptblock]$stopProcess = $null, [scriptblock]$delay = $null) {
    $key = [string]$tracked.Id
    $stopRequested = $false
    $lastState = 'No successful CIM query yet.'
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        try {
            if ($null -ne $queryProcess) {
                $current = & $queryProcess $tracked.Id
            } else {
                $current = Get-NeitraProcessById $tracked.Id
            }
        } catch {
            $lastState = "CIM query failed: $($_.Exception.Message)"
            if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
            continue
        }

        # A successful query that returns no row is the only completion proof.
        if ($null -eq $current) {
            [void]$script:trackedProcesses.Remove($key)
            return
        }

        if (-not (Test-NeitraCreationDateValue $tracked.CreationDate) -or
            -not (Test-NeitraCreationDateValue $current.CreationDate)) {
            $lastState = 'CreationDate was missing or invalid; PID remains tracked.'
            if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
            continue
        }

        $sameIdentity = $current.Name -ceq $tracked.Name -and
            [string]::Equals([string]$current.CreationDate, [string]$tracked.CreationDate, [StringComparison]::Ordinal)
        if (-not $sameIdentity) {
            $lastState = 'PID identity changed; retaining the tracked PID without stopping it.'
            if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
            continue
        }

        $currentPath = $null
        if ($current.PSObject.Properties['ExecutablePath']) {
            $currentPath = [string]$current.ExecutablePath
        }
        if ([string]::IsNullOrWhiteSpace([string]$currentPath) -and $current.PSObject.Properties['Path']) {
            $currentPath = [string]$current.Path
        }
        if ([string]::IsNullOrWhiteSpace($currentPath)) {
            $lastState = 'ExecutablePath is unavailable; PID remains tracked.'
            if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
            continue
        }
        try {
            $currentPath = [IO.Path]::GetFullPath($currentPath)
        } catch {
            $lastState = 'ExecutablePath is invalid; PID remains tracked.'
            if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
            continue
        }
        if (-not [string]::Equals($currentPath, [string]$tracked.Path, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Executable path changed for tracked process $($tracked.Name) with PID $($tracked.Id); keeping it tracked."
        }

        if (-not $stopRequested) {
            if ($null -ne $stopProcess) {
                & $stopProcess $tracked.Id
            } else {
                Invoke-NeitraStopProcess $tracked.Id
            }
            $stopRequested = $true
        }
        $lastState = 'Stop requested; waiting for successful CIM confirmation that the PID is absent.'
        if ($null -ne $delay) { & $delay 250 } else { Invoke-NeitraCleanupDelay 250 }
    }
    throw "Could not confirm termination of tracked process $($tracked.Name) with PID $($tracked.Id) within 10 seconds. $lastState"
}

function Register-NeitraInstallProcessesWithRetry([string]$installDir, [int]$timeoutSeconds = 10) {
    $deadline = [DateTime]::UtcNow.AddSeconds($timeoutSeconds)
    $lastError = 'No successful process inventory query.'
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            Register-NeitraInstallProcesses $installDir
            return
        } catch {
            $lastError = $_.Exception.Message
            Start-Sleep -Milliseconds 250
        }
    }
    throw "Could not verify Neitra processes from '$installDir' within $timeoutSeconds seconds. $lastError"
}

function Stop-NeitraTrackedProcesses([string]$installDir) {
    Register-NeitraInstallProcessesWithRetry $installDir

    $mainProcesses = @($script:trackedProcesses.Values | Where-Object { $_.Name -ieq 'neitra.exe' })
    foreach ($process in $mainProcesses) {
        Stop-NeitraTrackedProcess $process
    }

    # Observe briefly for a sidecar that is created just after the GUI exits.
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    $lastInventoryError = $null
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            Register-NeitraInstallProcesses $installDir
            $lastInventoryError = $null
        } catch {
            $lastInventoryError = $_.Exception.Message
        }
        Start-Sleep -Milliseconds 250
    }
    try {
        Register-NeitraInstallProcesses $installDir
        $lastInventoryError = $null
    } catch {
        $lastInventoryError = $_.Exception.Message
    }
    if (-not [string]::IsNullOrWhiteSpace($lastInventoryError)) {
        throw "Could not complete final Neitra process inventory: $lastInventoryError"
    }

    foreach ($process in @($script:trackedProcesses.Values)) {
        Stop-NeitraTrackedProcess $process
    }
    if ($script:trackedProcesses.Count -ne 0) {
        throw "One or more tracked Neitra processes remain. Tracked PID(s): $($script:trackedProcesses.Keys -join ', ')."
    }
}

function Assert-NeitraProcessCleanup([string]$installDir, [scriptblock]$cleanupAction = $null) {
    try {
        if ($null -ne $cleanupAction) {
            & $cleanupAction $installDir
        } else {
            Stop-NeitraTrackedProcesses $installDir
        }
    } catch {
        $trackedPids = @($script:trackedProcesses.Keys)
        if ($trackedPids.Count -eq 0) {
            $pidText = '<none recorded; process inventory failed before registration>'
        } else {
            $pidText = $trackedPids -join ', '
        }
        throw "Refusing to run uninstall or delete the installation while process exit is unconfirmed. Tracked PID(s): $pidText. $($_.Exception.Message)"
    }
}

function Invoke-NeitraInstallerProcess([string]$filePath, [string]$action, [int]$timeoutSeconds, [string[]]$additionalArguments = @()) {
    $arguments = @('/S') + @($additionalArguments)
    $process = Start-Process -FilePath $filePath -ArgumentList $arguments -PassThru
    if (-not $process.WaitForExit($timeoutSeconds * 1000)) {
        $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
        if (Test-Path -LiteralPath $taskkill -PathType Leaf) {
            & $taskkill /PID "$($process.Id)" /T /F *> $null
        } else {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        }
        [void]$process.WaitForExit(10000)
        throw "$action timed out after $timeoutSeconds seconds."
    }
    $process.Refresh()
    return [int]$process.ExitCode
}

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

function Invoke-NeitraShortcut([System.IO.FileInfo]$shortcut, [string]$mainExe, [string]$installDir) {
    $beforeLaunch = Get-NeitraProcessSnapshot
    $shell = $null
    $link = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($shortcut.FullName)
        $target = [string]$link.TargetPath
        $arguments = [string]$link.Arguments
        $workingDirectory = [string]$link.WorkingDirectory
        $description = [string]$link.Description
        $iconLocation = [string]$link.IconLocation
        $item = Get-Item -LiteralPath $shortcut.FullName
        Write-Host "Shortcut: $($shortcut.FullName)"
        Write-Host "  TargetPath='$target'; Arguments='$arguments'; WorkingDirectory='$workingDirectory'; Description='$description'; IconLocation='$iconLocation'"
        Write-Host "  Length=$($item.Length); LastWriteTimeUtc=$($item.LastWriteTimeUtc.ToString('o'))"
        if (-not [string]::IsNullOrWhiteSpace($target) -and
            -not [string]::Equals($target, $mainExe, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Shortcut $($shortcut.FullName) targets '$target' instead of '$mainExe'."
        }
        if ([string]::IsNullOrWhiteSpace($target)) {
            Write-Host 'Shortcut target metadata is blank; verifying its actual launch path.'
        }
    } finally {
        if ($link -and [Runtime.InteropServices.Marshal]::IsComObject($link)) {
            [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($link)
        }
        if ($shell -and [Runtime.InteropServices.Marshal]::IsComObject($shell)) {
            [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell)
        }
    }

    Start-Process -FilePath $shortcut.FullName | Out-Null
    $launched = Wait-NeitraMainProcess $mainExe $installDir $beforeLaunch
    Write-Host "Shortcut launch verified: PID=$($launched.Id), ExecutablePath=$($launched.Path)"
    Stop-NeitraTrackedProcesses $installDir
}

function Assert-NeitraShortcuts([string]$mainExe, [string]$installDir) {
    $startShortcuts = @(Get-NeitraStartShortcuts)
    if ($startShortcuts.Count -ne 1) {
        throw "Expected one per-user Start menu shortcut; found $($startShortcuts.Count)."
    }
    # Desktop shortcut is checked when present because the installer lets the
    # user choose it and silent-mode behavior can vary by Tauri version.
    foreach ($shortcut in @(Get-NeitraShortcuts)) {
        Invoke-NeitraShortcut $shortcut $mainExe $installDir
    }
}

if (@(Get-NeitraInstallEntries).Count -ne 0) {
    throw 'The CI runner already has this application version installed.'
}
if (@(Get-NeitraShortcuts).Count -ne 0) {
    throw 'The CI runner already has shortcuts with this product name.'
}

function Invoke-NeitraProcessCleanupFaultTests {
    $script:testProcess = [pscustomobject]@{
        Id = 456
        Name = 'neitra.exe'
        CreationDate = '20261002120000.000000+000'
        Path = 'C:\Temp\NeitraInstallerSmoke-test\neitra.exe'
    }
    $query = {
        param($processId)
        $script:testQueryCalls++
        switch ($script:testMode) {
            'recover' {
                if ($script:testQueryCalls -eq 1) { throw 'injected transient CIM failure' }
                if ($script:testQueryCalls -eq 2) {
                    return [pscustomobject]@{ Id=456; Name='neitra.exe'; CreationDate=$null; Path=$script:testProcess.Path }
                }
                if ($script:testQueryCalls -eq 3) {
                    return [pscustomobject]@{ Id=456; Name='neitra.exe'; CreationDate='invalid'; Path=$script:testProcess.Path }
                }
                if ($script:testQueryCalls -eq 4) { return $script:testProcess }
                return $null
            }
            'cim-error' { throw 'injected persistent CIM failure' }
            'missing-date' {
                return [pscustomobject]@{ Id=456; Name='neitra.exe'; CreationDate=$null; Path=$script:testProcess.Path }
            }
            'invalid-date' {
                return [pscustomobject]@{ Id=456; Name='neitra.exe'; CreationDate='invalid'; Path=$script:testProcess.Path }
            }
            'stuck' { return $script:testProcess }
        }
    }
    $stop = { param($processId) $script:testStopCalls++ }
    $noWait = { param($milliseconds) }

    $script:trackedProcesses = @{}
    $script:trackedProcesses['456'] = $script:testProcess
    $script:testMode = 'recover'
    $script:testQueryCalls = 0
    $script:testStopCalls = 0
    $null = Stop-NeitraTrackedProcess $script:testProcess $query $stop $noWait
    if ($script:trackedProcesses.ContainsKey('456') -or $script:testQueryCalls -ne 5 -or $script:testStopCalls -ne 1) {
        throw 'Recoverable CIM and date fault test failed.'
    }
    Write-Host 'PASS: transient CIM error and missing/invalid CreationDate recover after confirmed PID absence.'

    foreach ($mode in @('cim-error', 'missing-date', 'invalid-date', 'stuck')) {
        $script:trackedProcesses = @{}
        $script:trackedProcesses['456'] = $script:testProcess
        $script:testMode = $mode
        $script:testQueryCalls = 0
        $script:testStopCalls = 0
        $threw = $false
        try {
            $null = Stop-NeitraTrackedProcess $script:testProcess $query $stop $noWait
        } catch {
            $threw = $true
        }
        $expectedStopCount = if ($mode -eq 'stuck') { 1 } else { 0 }
        if (-not $threw -or -not $script:trackedProcesses.ContainsKey('456') -or
            $script:testQueryCalls -ne 40 -or $script:testStopCalls -ne $expectedStopCount) {
            throw "Fail-closed fault test '$mode' failed."
        }
        Write-Host "PASS: $mode retains PID and fails after 40 bounded polls."
    }

    $script:trackedProcesses = @{}
    $gateThrew = $false
    $uninstallCalled = $false
    $removeItemCalled = $false
    $failCleanup = { param($installDir) throw 'injected cleanup failure' }
    try {
        Assert-NeitraProcessCleanup $env:TEMP $failCleanup
        $uninstallCalled = $true
        $removeItemCalled = $true
    } catch {
        $gateThrew = $_.Exception.Message -like 'Refusing to run uninstall or delete*'
    }
    if (-not $gateThrew -or $uninstallCalled -or $removeItemCalled) {
        throw 'Cleanup failure gate did not block downstream uninstall and Remove-Item operations.'
    }

    $source = [IO.File]::ReadAllText($PSCommandPath) -replace "`r`n?", "`n"
    $finallyStart = $source.LastIndexOf("`nfinally {`n    if ([string]::IsNullOrWhiteSpace(`$installDir))", [StringComparison]::Ordinal)
    if ($finallyStart -lt 0) {
        throw 'Static cleanup ordering check could not locate finally.'
    }
    $gateIndex = $source.IndexOf('Assert-NeitraProcessCleanup $installDir', $finallyStart)
    $uninstallIndex = $source.IndexOf('Invoke-NeitraInstallerProcess $uninstaller', $finallyStart)
    $removeIndex = $source.IndexOf('Remove-Item -LiteralPath $canonicalInstallDir', $finallyStart)
    if ($gateIndex -lt $finallyStart -or $uninstallIndex -lt $gateIndex -or $removeIndex -lt $gateIndex) {
        throw 'Static cleanup ordering check failed: process gate must precede uninstall and directory deletion.'
    }
    Write-Host 'PASS: failed process cleanup gate blocks uninstall and Remove-Item.'
}

if ($RunProcessCleanupFaultTests) {
    Invoke-NeitraProcessCleanupFaultTests
    return
}

$installers = @(Get-ChildItem -LiteralPath 'src-tauri/target/release/bundle/nsis' -Filter '*-setup.exe' -File)
if ($installers.Count -ne 1) {
    throw "Expected exactly one NSIS setup executable; found $($installers.Count)."
}

$installDir = Join-Path ([IO.Path]::GetTempPath()) ("NeitraInstallerSmoke-" + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $installDir) {
    throw 'The unique smoke installation directory already exists.'
}
$installStarted = $false
$script:baselineProcesses = Get-NeitraProcessSnapshot
try {
    $installStarted = $true
    $installExitCode = Invoke-NeitraInstallerProcess -filePath $installers[0].FullName -action 'Silent NSIS installation' -timeoutSeconds 180 -additionalArguments @("/D=$installDir")
    if ($installExitCode -ne 0) {
        throw "Silent NSIS installation failed with exit code $installExitCode."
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
    $registeredInstallDir = ([string]$entries[0].InstallLocation).Trim().Trim('"')
    if (-not [IO.Path]::IsPathFullyQualified($registeredInstallDir)) {
        throw "InstallLocation is not an absolute path: $registeredInstallDir"
    }
    if (-not [string]::Equals(
        [IO.Path]::GetFullPath($registeredInstallDir),
        [IO.Path]::GetFullPath($installDir),
        [StringComparison]::OrdinalIgnoreCase
    )) {
        throw "The installer used '$registeredInstallDir' instead of the isolated smoke directory '$installDir'."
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
    Assert-NeitraShortcuts $mainExe $installDir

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
    if ([string]::IsNullOrWhiteSpace($installDir)) {
        $cleanupEntries = @(Get-NeitraInstallEntries)
        if ($cleanupEntries.Count -eq 1) {
            if (-not $cleanupEntries[0].PSObject.Properties['InstallLocation']) {
                throw 'Cannot safely recover InstallLocation for cleanup.'
            }
            $recoveredDir = ([string]$cleanupEntries[0].InstallLocation).Trim().Trim('"')
            if (-not [IO.Path]::IsPathFullyQualified($recoveredDir)) {
                throw 'Cannot safely recover an absolute InstallLocation for cleanup.'
            }
            $installDir = $recoveredDir
        } elseif ($cleanupEntries.Count -gt 1) {
            throw 'Cannot safely identify a unique install location for cleanup.'
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($installDir)) {
        # This gate must complete before either uninstaller or partial-directory cleanup.
        Assert-NeitraProcessCleanup $installDir

        $uninstaller = Join-Path $installDir 'uninstall.exe'
        if (Test-Path -LiteralPath $uninstaller -PathType Leaf) {
            $removeExitCode = Invoke-NeitraInstallerProcess $uninstaller 'Silent NSIS uninstallation' 120
            if ($removeExitCode -ne 0) {
                throw "Silent NSIS uninstallation failed with exit code $removeExitCode."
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
        } elseif ($installStarted -and (Test-Path -LiteralPath $installDir -PathType Container)) {
            # /D selected this unique, previously absent directory. If setup failed
            # before creating an uninstaller, only this owned directory is removed.
            $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
            $expectedPrefix = $tempRoot + '\NeitraInstallerSmoke-'
            $canonicalInstallDir = [IO.Path]::GetFullPath($installDir)
            if (-not $canonicalInstallDir.StartsWith($expectedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Refusing to clean a partial installation outside the unique smoke temp directory.'
            }

            foreach ($shortcut in @(Get-NeitraShortcuts)) {
                Remove-Item -LiteralPath $shortcut.FullName -Force -ErrorAction Stop
            }
            Remove-Item -LiteralPath $canonicalInstallDir -Recurse -Force -ErrorAction Stop
            if (Test-Path -LiteralPath $canonicalInstallDir) {
                throw 'The partial NSIS installation directory remains after cleanup.'
            }

            foreach ($entry in @(Get-NeitraInstallEntries)) {
                if (-not $entry.PSObject.Properties['InstallLocation'] -or
                    -not $entry.PSObject.Properties['PSPath']) {
                    throw 'Cannot safely identify the stale uninstall entry for partial-install cleanup.'
                }
                $entryInstallDir = ([string]$entry.InstallLocation).Trim().Trim('"')
                if (-not [IO.Path]::IsPathFullyQualified($entryInstallDir) -or
                    -not [string]::Equals(
                        [IO.Path]::GetFullPath($entryInstallDir),
                        $canonicalInstallDir,
                        [StringComparison]::OrdinalIgnoreCase
                    )) {
                    throw 'Refusing to remove an uninstall entry that does not point to the isolated smoke directory.'
                }
                Remove-Item -LiteralPath ([string]$entry.PSPath) -Recurse -Force -ErrorAction Stop
            }
            Write-Host "Removed partial NSIS installation at $canonicalInstallDir."
        }

        if (@(Get-NeitraInstallEntries).Count -ne 0) {
            throw 'An application uninstall entry remains after cleanup.'
        }
        $remainingProcesses = @(Get-NeitraInstallProcesses $installDir)
        if ($remainingProcesses.Count -ne 0) {
            throw 'Neitra processes from the installation directory remain after uninstall.'
        }
    }
}
