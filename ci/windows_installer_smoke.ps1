# Verify the actual NSIS installation on a disposable Windows CI runner.
# This checks installed files, shortcuts, the sidecar and uninstall cleanup.
# A CI runner with WebView2 already present does not prove installation without that runtime.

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
    if ($snapshot.ContainsKey($key) -and
        [string]::Equals([string]$snapshot[$key].CreationDate, [string]$process.CreationDate, [StringComparison]::Ordinal)) {
        return $false
    }
    if ($script:baselineProcesses.ContainsKey($key) -and
        [string]::Equals([string]$script:baselineProcesses[$key].CreationDate, [string]$process.CreationDate, [StringComparison]::Ordinal)) {
        return $false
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

function Stop-NeitraTrackedProcess([pscustomobject]$tracked) {
    $key = [string]$tracked.Id
    $current = Get-NeitraProcessById $tracked.Id
    if ($null -eq $current) {
        [void]$script:trackedProcesses.Remove($key)
        return
    }

    $currentPath = [string]$current.ExecutablePath
    if ([string]::IsNullOrWhiteSpace($currentPath)) {
        throw "Cannot verify executable path for tracked process $($tracked.Name) with PID $($tracked.Id); keeping it tracked."
    }
    $currentPath = [IO.Path]::GetFullPath($currentPath)
    $sameProcess = $current.Name -ceq $tracked.Name -and
        [string]::Equals([string]$current.CreationDate, [string]$tracked.CreationDate, [StringComparison]::Ordinal) -and
        [string]::Equals($currentPath, $tracked.Path, [StringComparison]::OrdinalIgnoreCase)
    if (-not $sameProcess) {
        [void]$script:trackedProcesses.Remove($key)
        return
    }

    Stop-Process -Id $tracked.Id -Force -ErrorAction Stop
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        $current = Get-NeitraProcessById $tracked.Id
        if ($null -eq $current) {
            [void]$script:trackedProcesses.Remove($key)
            return
        }
        $sameProcessIdentity = $current.Name -ceq $tracked.Name -and
            [string]::Equals([string]$current.CreationDate, [string]$tracked.CreationDate, [StringComparison]::Ordinal)
        if (-not $sameProcessIdentity) {
            [void]$script:trackedProcesses.Remove($key)
            return
        }

        $currentPath = [string]$current.ExecutablePath
        if ([string]::IsNullOrWhiteSpace($currentPath)) {
            # CIM can temporarily omit this field while a verified process is
            # terminating. Keep its PID tracked and wait for disappearance.
            Start-Sleep -Milliseconds 250
            continue
        }
        $currentPath = [IO.Path]::GetFullPath($currentPath)
        if (-not [string]::Equals($currentPath, $tracked.Path, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Executable path changed for tracked process $($tracked.Name) with PID $($tracked.Id); keeping it tracked."
        }
        Start-Sleep -Milliseconds 250
    }
    throw "Tracked process $($tracked.Name) with PID $($tracked.Id) did not stop within 10 seconds."
}

function Stop-NeitraTrackedProcesses([string]$installDir) {
    Register-NeitraInstallProcesses $installDir

    $mainProcesses = @($script:trackedProcesses.Values | Where-Object { $_.Name -ieq 'neitra.exe' })
    foreach ($process in $mainProcesses) {
        Stop-NeitraTrackedProcess $process
    }

    # A sidecar may be created just after the GUI process exits. Observe briefly,
    # register only new processes from this installation directory, then stop them.
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    while ([DateTime]::UtcNow -lt $deadline) {
        Register-NeitraInstallProcesses $installDir
        Start-Sleep -Milliseconds 250
    }
    Register-NeitraInstallProcesses $installDir

    foreach ($process in @($script:trackedProcesses.Values)) {
        Stop-NeitraTrackedProcess $process
    }
    if ($script:trackedProcesses.Count -ne 0) {
        throw 'One or more tracked Neitra processes remain after cleanup.'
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

function Set-NeitraShortcutIcon([string]$shortcutPath, [string]$iconPath) {
    if ([string]::IsNullOrWhiteSpace($iconPath)) {
        throw 'Cannot seed a shortcut with a blank icon path.'
    }
    $bytes = [IO.File]::ReadAllBytes($shortcutPath)
    if ($bytes.Length -lt 76 -or [BitConverter]::ToUInt32($bytes, 0) -ne 76) {
        throw "Shortcut $shortcutPath does not have a valid Shell Link header."
    }

    $flags = [BitConverter]::ToUInt32($bytes, 20)
    $cursor = 76
    if ($flags -band 0x00000001) {
        if ($cursor + 2 -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated IDList size." }
        $cursor += 2 + [BitConverter]::ToUInt16($bytes, $cursor)
        if ($cursor -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated IDList." }
    }
    if ($flags -band 0x00000002) {
        if ($cursor + 4 -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated LinkInfo size." }
        $linkInfoSize = [int][BitConverter]::ToUInt32($bytes, $cursor)
        if ($linkInfoSize -lt 28 -or $cursor + $linkInfoSize -gt $bytes.Length) {
            throw "Shortcut $shortcutPath has an invalid LinkInfo size ($linkInfoSize)."
        }
        $cursor += $linkInfoSize
    }
    $stringDataStart = $cursor
    $isUnicode = [bool]($flags -band 0x00000080)
    $ansiEncoding = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage)
    $strings = [ordered]@{
        Description = ''
        RelativePath = ''
        WorkingDirectory = ''
        Arguments = ''
        IconLocation = ''
    }
    foreach ($field in @(
        @{ Flag = 0x00000004; Name = 'Description' },
        @{ Flag = 0x00000008; Name = 'RelativePath' },
        @{ Flag = 0x00000010; Name = 'WorkingDirectory' },
        @{ Flag = 0x00000020; Name = 'Arguments' },
        @{ Flag = 0x00000040; Name = 'IconLocation' }
    )) {
        if ($flags -band $field.Flag) {
            if ($cursor + 2 -gt $bytes.Length) { throw "Shortcut $shortcutPath has truncated $($field.Name) StringData." }
            $characterCount = [int][BitConverter]::ToUInt16($bytes, $cursor)
            $cursor += 2
            $byteCount = $characterCount * $(if ($isUnicode) { 2 } else { 1 })
            if ($cursor + $byteCount -gt $bytes.Length) { throw "Shortcut $shortcutPath has truncated $($field.Name) text." }
            if ($isUnicode) {
                $strings[$field.Name] = [Text.Encoding]::Unicode.GetString($bytes, $cursor, $byteCount)
            } else {
                $strings[$field.Name] = $ansiEncoding.GetString($bytes, $cursor, $byteCount)
            }
            $cursor += $byteCount
        }
    }

    $strings.IconLocation = $iconPath
    $stringsEnd = $cursor
    $extraDataStream = New-Object IO.MemoryStream
    $extraDataWriter = New-Object IO.BinaryWriter($extraDataStream)
    $iconEnvironmentBlockCount = 0
    try {
        while ($cursor -lt $bytes.Length) {
            if ($cursor + 4 -gt $bytes.Length) {
                throw "Shortcut $shortcutPath has a truncated ExtraData block size."
            }
            $blockStart = $cursor
            $blockSize = [int][BitConverter]::ToUInt32($bytes, $cursor)
            if ($blockSize -eq 0) {
                # Preserve the terminal block and any trailing bytes verbatim.
                $extraDataWriter.Write($bytes, $cursor, $bytes.Length - $cursor)
                $cursor = $bytes.Length
                break
            }
            if ($blockSize -lt 8 -or $cursor + $blockSize -gt $bytes.Length) {
                throw "Shortcut $shortcutPath has an invalid ExtraData block size ($blockSize)."
            }
            $signature = [BitConverter]::ToUInt32($bytes, $cursor + 4)
            if ($signature -eq 2684354567) {
                if ($blockSize -ne 0x314) {
                    throw "Shortcut $shortcutPath has an invalid IconEnvironmentDataBlock size ($blockSize)."
                }
                $iconEnvironmentBlockCount++
            } else {
                $extraDataWriter.Write($bytes, $blockStart, $blockSize)
            }
            $cursor += $blockSize
        }
    } finally {
        $extraDataWriter.Flush()
        $extraDataWriter.Dispose()
    }
    if (($flags -band 0x00004000) -and $iconEnvironmentBlockCount -ne 1) {
        throw "Shortcut $shortcutPath sets HasExpIcon but has $iconEnvironmentBlockCount IconEnvironmentDataBlocks."
    }
    if ($iconEnvironmentBlockCount -gt 1) {
        throw "Shortcut $shortcutPath has multiple IconEnvironmentDataBlocks."
    }

    $prefix = New-Object byte[] $stringDataStart
    [Array]::Copy($bytes, 0, $prefix, 0, $stringDataStart)
    $updatedFlags = [uint32](($flags -bor 0x000000C0) -band 0xFFFFBFFF)
    [Array]::Copy([BitConverter]::GetBytes($updatedFlags), 0, $prefix, 20, 4)
    [Array]::Copy([BitConverter]::GetBytes([int]0), 0, $prefix, 56, 4)

    $stream = New-Object IO.MemoryStream
    $writer = New-Object IO.BinaryWriter($stream)
    try {
        $writer.Write($prefix)
        foreach ($field in @(
            @{ Flag = 0x00000004; Name = 'Description' },
            @{ Flag = 0x00000008; Name = 'RelativePath' },
            @{ Flag = 0x00000010; Name = 'WorkingDirectory' },
            @{ Flag = 0x00000020; Name = 'Arguments' },
            @{ Flag = 0x00000040; Name = 'IconLocation' }
        )) {
            if (($updatedFlags -band $field.Flag) -or ($flags -band $field.Flag)) {
                $value = [string]$strings[$field.Name]
                if ($value.Length -gt [UInt16]::MaxValue) {
                    throw "Shortcut $shortcutPath has an overlong $($field.Name) value."
                }
                $writer.Write([uint16]$value.Length)
                $writer.Write([Text.Encoding]::Unicode.GetBytes($value))
            }
        }
        $extraData = $extraDataStream.ToArray()
        if ($extraData.Length -gt 0) { $writer.Write($extraData) }
        $writer.Flush()
        [IO.File]::WriteAllBytes($shortcutPath, $stream.ToArray())
    } finally {
        $writer.Dispose()
        $stream.Dispose()
        $extraDataStream.Dispose()
    }
}

function Get-NeitraShortcutIconPath([string]$iconLocation) {
    if ([string]::IsNullOrWhiteSpace($iconLocation)) {
        throw 'The Neitra shortcut has a blank IconLocation.'
    }
    $iconPath = $iconLocation.Trim().Trim('"')
    if ($iconPath -match '^(.*),\s*-?\d+$') {
        $iconPath = $Matches[1].Trim().Trim('"')
    }
    if ([string]::IsNullOrWhiteSpace($iconPath)) {
        throw "The Neitra shortcut has an invalid IconLocation: '$iconLocation'."
    }
    return [IO.Path]::GetFullPath($iconPath)
}

function Get-NeitraLinkInfoString([byte[]]$bytes, [int]$linkInfoStart, [int]$linkInfoEnd, [uint32]$relativeOffset, [bool]$unicode, [Text.Encoding]$ansiEncoding) {
    if ($relativeOffset -eq 0) {
        return ''
    }
    $offset = $linkInfoStart + [int]$relativeOffset
    if ($offset -lt $linkInfoStart -or $offset -ge $linkInfoEnd) {
        throw "Shell Link LinkInfo string offset $relativeOffset is outside LinkInfo."
    }

    $end = $offset
    if ($unicode) {
        while ($end + 1 -lt $linkInfoEnd -and ($bytes[$end] -ne 0 -or $bytes[$end + 1] -ne 0)) {
            $end += 2
        }
        if ($end + 1 -ge $linkInfoEnd) {
            throw 'Shell Link LinkInfo Unicode string is not terminated within LinkInfo.'
        }
        return [Text.Encoding]::Unicode.GetString($bytes, $offset, $end - $offset)
    }

    while ($end -lt $linkInfoEnd -and $bytes[$end] -ne 0) {
        $end++
    }
    if ($end -ge $linkInfoEnd) {
        throw 'Shell Link LinkInfo ANSI string is not terminated within LinkInfo.'
    }
    return $ansiEncoding.GetString($bytes, $offset, $end - $offset)
}

function Assert-NeitraShortcutIcon([string]$shortcutPath, [string]$expectedIconPath) {
    $metadata = Get-NeitraShortcutMetadata $shortcutPath
    if (-not $metadata.HasIconLocation -or [string]::IsNullOrWhiteSpace($metadata.IconLocation)) {
        throw "Shell Link bytes for $shortcutPath do not contain an explicit icon path (Flags=$($metadata.LinkFlags), IconLocation='$($metadata.IconLocation)', IconIndex=$($metadata.IconIndex))."
    }
    if ($metadata.IconIndex -ne 0) {
        throw "Shell Link bytes for $shortcutPath select icon index $($metadata.IconIndex), expected 0."
    }
    $actualIconPath = Get-NeitraShortcutIconPath ("$($metadata.IconLocation),$($metadata.IconIndex)")
    if (-not [string]::Equals(
        $actualIconPath,
        [IO.Path]::GetFullPath($expectedIconPath),
        [StringComparison]::OrdinalIgnoreCase
    )) {
        throw "Shell Link bytes for $shortcutPath point to icon '$actualIconPath' instead of '$expectedIconPath' (Flags=$($metadata.LinkFlags), IconIndex=$($metadata.IconIndex))."
    }
    if ($metadata.HasExpIcon) {
        if (-not $metadata.HasIconEnvironmentBlock -or [string]::IsNullOrWhiteSpace($metadata.IconEnvironmentPath)) {
            throw "Shell Link bytes for $shortcutPath set HasExpIcon but lack a usable IconEnvironmentDataBlock."
        }
        $expandedIconPath = [Environment]::ExpandEnvironmentVariables($metadata.IconEnvironmentPath)
        $actualEnvironmentIconPath = [IO.Path]::GetFullPath($expandedIconPath)
        if (-not [string]::Equals(
            $actualEnvironmentIconPath,
            [IO.Path]::GetFullPath($expectedIconPath),
            [StringComparison]::OrdinalIgnoreCase
        )) {
            throw "Shell Link IconEnvironmentDataBlock resolves to '$actualEnvironmentIconPath' instead of '$expectedIconPath'."
        }
    }
}

function Get-NeitraShortcutMetadata([string]$shortcutPath) {
    $bytes = [IO.File]::ReadAllBytes($shortcutPath)
    if ($bytes.Length -lt 76 -or [BitConverter]::ToUInt32($bytes, 0) -ne 76) {
        throw "Shortcut $shortcutPath does not have a valid Shell Link header."
    }

    $flags = [BitConverter]::ToUInt32($bytes, 20)
    $cursor = 76
    if ($flags -band 0x00000001) {
        if ($cursor + 2 -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated IDList size." }
        $idListSize = [BitConverter]::ToUInt16($bytes, $cursor)
        $cursor += 2 + $idListSize
        if ($cursor -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated IDList." }
    }

    $targetPath = ''
    if ($flags -band 0x00000002) {
        if ($cursor + 4 -gt $bytes.Length) { throw "Shortcut $shortcutPath has a truncated LinkInfo header." }
        $linkInfoStart = $cursor
        $linkInfoSize = [int][BitConverter]::ToUInt32($bytes, $linkInfoStart)
        $linkInfoEnd = $linkInfoStart + $linkInfoSize
        if ($linkInfoSize -lt 28 -or $linkInfoEnd -gt $bytes.Length) {
            throw "Shortcut $shortcutPath has an invalid LinkInfo size ($linkInfoSize)."
        }
        $linkInfoHeaderSize = [int][BitConverter]::ToUInt32($bytes, $linkInfoStart + 4)
        if ($linkInfoHeaderSize -lt 28 -or $linkInfoHeaderSize -gt $linkInfoSize) {
            throw "Shortcut $shortcutPath has an invalid LinkInfo header size ($linkInfoHeaderSize)."
        }
        $linkInfoFlags = [BitConverter]::ToUInt32($bytes, $linkInfoStart + 8)
        $localBasePathOffset = [BitConverter]::ToUInt32($bytes, $linkInfoStart + 16)
        $commonSuffixOffset = [BitConverter]::ToUInt32($bytes, $linkInfoStart + 24)
        $localBasePathUnicodeOffset = [uint32]0
        $commonSuffixUnicodeOffset = [uint32]0
        if ($linkInfoHeaderSize -ge 36) {
            $localBasePathUnicodeOffset = [BitConverter]::ToUInt32($bytes, $linkInfoStart + 28)
            $commonSuffixUnicodeOffset = [BitConverter]::ToUInt32($bytes, $linkInfoStart + 32)
        }
        $ansiEncoding = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage)
        $localBasePath = ''
        $commonSuffix = ''
        if ($linkInfoFlags -band 0x00000001) {
            if ($localBasePathUnicodeOffset -ne 0) {
                $localBasePath = Get-NeitraLinkInfoString $bytes $linkInfoStart $linkInfoEnd $localBasePathUnicodeOffset $true $ansiEncoding
            } else {
                $localBasePath = Get-NeitraLinkInfoString $bytes $linkInfoStart $linkInfoEnd $localBasePathOffset $false $ansiEncoding
            }
            if ($commonSuffixUnicodeOffset -ne 0) {
                $commonSuffix = Get-NeitraLinkInfoString $bytes $linkInfoStart $linkInfoEnd $commonSuffixUnicodeOffset $true $ansiEncoding
            } else {
                $commonSuffix = Get-NeitraLinkInfoString $bytes $linkInfoStart $linkInfoEnd $commonSuffixOffset $false $ansiEncoding
            }
            $targetPath = "$localBasePath$commonSuffix"
        }
        $cursor = $linkInfoEnd
    }

    $strings = @{
        Description = ''
        RelativePath = ''
        WorkingDirectory = ''
        Arguments = ''
        IconLocation = ''
    }
    $unicodeStrings = [bool]($flags -band 0x00000080)
    foreach ($field in @(
        @{ Flag = 0x00000004; Name = 'Description' },
        @{ Flag = 0x00000008; Name = 'RelativePath' },
        @{ Flag = 0x00000010; Name = 'WorkingDirectory' },
        @{ Flag = 0x00000020; Name = 'Arguments' },
        @{ Flag = 0x00000040; Name = 'IconLocation' }
    )) {
        if ($flags -band $field.Flag) {
            if ($cursor + 2 -gt $bytes.Length) { throw "Shortcut $shortcutPath has truncated $($field.Name) StringData." }
            $characterCount = [int][BitConverter]::ToUInt16($bytes, $cursor)
            $cursor += 2
            $byteCount = $characterCount * $(if ($unicodeStrings) { 2 } else { 1 })
            if ($cursor + $byteCount -gt $bytes.Length) { throw "Shortcut $shortcutPath has truncated $($field.Name) text." }
            if ($unicodeStrings) {
                $strings[$field.Name] = [Text.Encoding]::Unicode.GetString($bytes, $cursor, $byteCount)
            } else {
                $strings[$field.Name] = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage).GetString($bytes, $cursor, $byteCount)
            }
            $cursor += $byteCount
        }
    }

    $stringDataEnd = $cursor
    $hasExpIcon = [bool]($flags -band 0x00004000)
    $iconEnvironmentBlockCount = 0
    $iconEnvironmentPath = ''
    $otherExtraDataStream = New-Object IO.MemoryStream
    $otherExtraDataWriter = New-Object IO.BinaryWriter($otherExtraDataStream)
    try {
        while ($cursor -lt $bytes.Length) {
            if ($cursor + 4 -gt $bytes.Length) {
                throw "Shortcut $shortcutPath has a truncated ExtraData block size."
            }
            $blockStart = $cursor
            $blockSize = [int][BitConverter]::ToUInt32($bytes, $cursor)
            if ($blockSize -eq 0) {
                $otherExtraDataWriter.Write($bytes, $cursor, $bytes.Length - $cursor)
                $cursor = $bytes.Length
                break
            }
            if ($blockSize -lt 8 -or $cursor + $blockSize -gt $bytes.Length) {
                throw "Shortcut $shortcutPath has an invalid ExtraData block size ($blockSize)."
            }
            $signature = [BitConverter]::ToUInt32($bytes, $cursor + 4)
            if ($signature -eq 2684354567) {
                if ($blockSize -ne 0x314) {
                    throw "Shortcut $shortcutPath has an invalid IconEnvironmentDataBlock size ($blockSize)."
                }
                $iconEnvironmentBlockCount++
                if ($iconEnvironmentBlockCount -gt 1) {
                    throw "Shortcut $shortcutPath has multiple IconEnvironmentDataBlocks."
                }

                $ansiBuffer = New-Object byte[] 260
                [Array]::Copy($bytes, $cursor + 8, $ansiBuffer, 0, $ansiBuffer.Length)
                $ansiLength = [Array]::IndexOf($ansiBuffer, [byte]0)
                if ($ansiLength -lt 0) { $ansiLength = $ansiBuffer.Length }
                $ansiIconPath = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage).GetString($ansiBuffer, 0, $ansiLength)

                $unicodeOffset = $cursor + 8 + 260
                $unicodeLength = 520
                for ($index = 0; $index + 1 -lt 520; $index += 2) {
                    if ($bytes[$unicodeOffset + $index] -eq 0 -and $bytes[$unicodeOffset + $index + 1] -eq 0) {
                        $unicodeLength = $index
                        break
                    }
                }
                $unicodeIconPath = [Text.Encoding]::Unicode.GetString($bytes, $unicodeOffset, $unicodeLength)
                $iconEnvironmentPath = if (-not [string]::IsNullOrWhiteSpace($unicodeIconPath)) { $unicodeIconPath } else { $ansiIconPath }
            } else {
                $otherExtraDataWriter.Write($bytes, $blockStart, $blockSize)
            }
            $cursor += $blockSize
        }
    } finally {
        $otherExtraDataWriter.Flush()
        $otherExtraDataWriter.Dispose()
    }
    if ($hasExpIcon -and $iconEnvironmentBlockCount -ne 1) {
        throw "Shortcut $shortcutPath sets HasExpIcon but has $iconEnvironmentBlockCount IconEnvironmentDataBlocks."
    }

    if ([string]::IsNullOrWhiteSpace($targetPath)) {
        $targetPath = $strings.RelativePath
    }
    return [pscustomobject]@{
        TargetPath = [string]$targetPath
        Arguments = [string]$strings.Arguments
        WorkingDirectory = [string]$strings.WorkingDirectory
        Description = [string]$strings.Description
        HasIconLocation = [bool]($flags -band 0x00000040)
        IconLocation = [string]$strings.IconLocation
        IconIndex = [BitConverter]::ToInt32($bytes, 56)
        HasExpIcon = $hasExpIcon
        HasIconEnvironmentBlock = ($iconEnvironmentBlockCount -eq 1)
        IconEnvironmentPath = [string]$iconEnvironmentPath
        ExtraDataPreservedBase64 = [Convert]::ToBase64String($otherExtraDataStream.ToArray())
        StringDataEnd = $stringDataEnd
        LinkFlags = ('0x{0:X8}' -f $flags)
    }
}

function Test-NeitraShortcutParser {
    $testPath = Join-Path ([IO.Path]::GetTempPath()) ("NeitraLinkParserSmoke-" + [Guid]::NewGuid().ToString('N') + '.lnk')
    $targetPath = Join-Path $env:SystemRoot 'System32\notepad.exe'
    $targetDir = Split-Path -Parent $targetPath
    $iconPath = Join-Path $env:SystemRoot 'System32\shell32.dll'
    $shell = $null
    $link = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($testPath)
        $link.TargetPath = $targetPath
        $link.Arguments = '/NeitraParserSmoke'
        $link.WorkingDirectory = $targetDir
        $link.Description = 'Neitra Shell Link parser smoke test'
        $link.IconLocation = "$iconPath,0"
        $link.Save()
    } finally {
        if ($link -and [Runtime.InteropServices.Marshal]::IsComObject($link)) {
            [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($link)
        }
        if ($shell -and [Runtime.InteropServices.Marshal]::IsComObject($shell)) {
            [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell)
        }
    }

    try {
        $metadata = Get-NeitraShortcutMetadata $testPath
        foreach ($property in @('TargetPath', 'Arguments', 'WorkingDirectory', 'Description', 'IconLocation', 'IconIndex')) {
            if ($property -eq 'IconIndex') {
                if ($metadata.$property -ne 0) { throw "Synthetic Shell Link parser returned $property=$($metadata.$property), expected 0." }
            } elseif (-not [string]::Equals([string]$metadata.$property, [string]$(switch ($property) {
                'TargetPath' { $targetPath }
                'Arguments' { '/NeitraParserSmoke' }
                'WorkingDirectory' { $targetDir }
                'Description' { 'Neitra Shell Link parser smoke test' }
                'IconLocation' { $iconPath }
            }), [StringComparison]::OrdinalIgnoreCase)) {
                throw "Synthetic Shell Link parser returned $property='$($metadata.$property)' unexpectedly."
            }
        }
        if (-not $metadata.HasIconLocation) { throw 'Synthetic Shell Link parser did not see HasIconLocation.' }
        if (-not $metadata.HasExpIcon -or -not $metadata.HasIconEnvironmentBlock) {
            throw 'Synthetic Shell Link fixture did not contain HasExpIcon and its IconEnvironmentDataBlock.'
        }
        $expandedFixtureIcon = [Environment]::ExpandEnvironmentVariables($metadata.IconEnvironmentPath)
        if (-not [string]::Equals(
            [IO.Path]::GetFullPath($expandedFixtureIcon),
            [IO.Path]::GetFullPath($iconPath),
            [StringComparison]::OrdinalIgnoreCase
        )) {
            throw "Synthetic IconEnvironmentDataBlock resolved to '$expandedFixtureIcon' instead of '$iconPath'."
        }
        Assert-NeitraShortcutIcon $testPath $iconPath

        $unicodeIconPath = Join-Path ([IO.Path]::GetTempPath()) 'Иконка Neitra smoke.ico'
        Set-NeitraShortcutIcon $testPath $unicodeIconPath
        $updated = Get-NeitraShortcutMetadata $testPath
        if (-not [string]::Equals($updated.IconLocation, $unicodeIconPath, [StringComparison]::Ordinal) -or
            -not $updated.HasIconLocation -or
            $updated.IconIndex -ne 0 -or
            $updated.HasExpIcon -or
            $updated.HasIconEnvironmentBlock) {
            throw "Unicode fixture did not preserve the exact icon path and index: '$($updated.IconLocation)', index $($updated.IconIndex)."
        }
        if (-not [string]::Equals(
            $metadata.ExtraDataPreservedBase64,
            $updated.ExtraDataPreservedBase64,
            [StringComparison]::Ordinal
        )) {
            throw 'Unicode icon seeding changed unrelated Shell Link ExtraData or its terminal block.'
        }
        foreach ($property in @('TargetPath', 'Arguments', 'WorkingDirectory', 'Description')) {
            if (-not [string]::Equals([string]$metadata.$property, [string]$updated.$property, [StringComparison]::Ordinal)) {
                throw "Unicode icon seeding changed shortcut $property from '$($metadata.$property)' to '$($updated.$property)'."
            }
        }
    } finally {
        Remove-Item -LiteralPath $testPath -Force -ErrorAction SilentlyContinue
    }
    Write-Host 'Synthetic Shell Link binary parser verified.'
}

function Invoke-NeitraShortcut([System.IO.FileInfo]$shortcut, [string]$mainExe, [string]$installDir, [string]$expectedIconPath) {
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
        $rawMetadata = Get-NeitraShortcutMetadata $shortcut.FullName
        Write-Host "Shortcut: $($shortcut.FullName)"
        Write-Host "  TargetPath='$target'; Arguments='$arguments'; WorkingDirectory='$workingDirectory'; Description='$description'; IconLocation='$iconLocation'"
        Write-Host "  ShellLink bytes: Flags=$($rawMetadata.LinkFlags); TargetPath='$($rawMetadata.TargetPath)'; Arguments='$($rawMetadata.Arguments)'; WorkingDirectory='$($rawMetadata.WorkingDirectory)'; Description='$($rawMetadata.Description)'; HasIconLocation=$($rawMetadata.HasIconLocation); IconLocation='$($rawMetadata.IconLocation)'; IconIndex=$($rawMetadata.IconIndex); HasExpIcon=$($rawMetadata.HasExpIcon); IconEnvironmentPath='$($rawMetadata.IconEnvironmentPath)'"
        Write-Host "  Length=$($item.Length); LastWriteTimeUtc=$($item.LastWriteTimeUtc.ToString('o'))"
        Assert-NeitraShortcutIcon $shortcut.FullName $expectedIconPath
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
    $desktopShortcuts = @(Get-NeitraDesktopShortcuts)
    if ($desktopShortcuts.Count -ne 1) {
        throw "Expected one desktop shortcut in the isolated smoke run; found $($desktopShortcuts.Count)."
    }
    $expectedIconPath = Join-Path $installDir ("neitra-icon-$($config.version).ico")
    foreach ($shortcut in @(Get-NeitraShortcuts)) {
        Invoke-NeitraShortcut $shortcut $mainExe $installDir $expectedIconPath
    }
}

function Assert-NeitraShortcutIcons([string]$installDir) {
    $expectedIconPath = Join-Path $installDir ("neitra-icon-$($config.version).ico")
    foreach ($shortcut in @(Get-NeitraShortcuts)) {
        Assert-NeitraShortcutIcon $shortcut.FullName $expectedIconPath
    }
}

Test-NeitraShortcutParser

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

$installDir = Join-Path ([IO.Path]::GetTempPath()) ("NeitraInstallerSmoke-" + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $installDir) {
    throw 'The unique smoke installation directory already exists.'
}
$installStarted = $false
$installedIcon = Join-Path $installDir ("neitra-icon-$($config.version).ico")
$script:baselineProcesses = Get-NeitraProcessSnapshot
try {
    $mainExe = Join-Path $installDir 'neitra.exe'
    $legacyIconPath = Join-Path $installDir 'neitra-icon-legacy.ico'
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

    $sidecar = Join-Path $installDir 'neitra-engine.exe'
    $uninstaller = Join-Path $installDir 'uninstall.exe'
    $installedRuntime = Join-Path $installDir '_internal'
    $stagedIcon = 'src-tauri/icons/icon.ico'
    foreach ($file in @($mainExe, $sidecar, $uninstaller)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "The installed package is missing $file"
        }
    }
    if (-not (Test-Path -LiteralPath $installedIcon -PathType Leaf)) {
        throw "The installed package is missing the shortcut icon $installedIcon"
    }
    if ((Get-FileHash -LiteralPath $stagedIcon -Algorithm SHA256).Hash -ne
        (Get-FileHash -LiteralPath $installedIcon -Algorithm SHA256).Hash) {
        throw 'The installed shortcut icon does not match the staged ICO asset.'
    }
    $desktopShortcutPath = Join-Path $desktopDir $shortcutName
    if (-not (Test-Path -LiteralPath $desktopShortcutPath -PathType Leaf)) {
        # Some Tauri versions skip Desktop creation in silent mode. Copy the
        # real Start menu link into the disposable runner's Desktop slot.
        $startShortcuts = @(Get-NeitraStartShortcuts)
        if ($startShortcuts.Count -ne 1) {
            throw "Cannot seed the Desktop smoke shortcut; found $($startShortcuts.Count) Start menu shortcuts."
        }
        Copy-Item -LiteralPath $startShortcuts[0].FullName -Destination $desktopShortcutPath
    }
    if (-not (Test-Path -LiteralPath $installedRuntime -PathType Container)) {
        throw "The installed package is missing $installedRuntime"
    }
    Assert-NeitraShortcuts $mainExe $installDir

    # Simulate shortcuts carried forward from a release whose IconLocation
    # did not point to a branded ICO. /UPDATE makes NSIS keep the existing
    # shortcuts, so the hook must repair each IconLocation itself.
    $shortcutMetadataBeforeUpdate = @{}
    foreach ($shortcut in @(Get-NeitraShortcuts)) {
        $beforeSeed = Get-NeitraShortcutMetadata $shortcut.FullName
        Set-NeitraShortcutIcon $shortcut.FullName $legacyIconPath
        $afterSeed = Get-NeitraShortcutMetadata $shortcut.FullName
        Assert-NeitraShortcutIcon $shortcut.FullName $legacyIconPath
        if (-not [string]::Equals([string]$beforeSeed.TargetPath, [string]$afterSeed.TargetPath, [StringComparison]::OrdinalIgnoreCase) -or
            -not [string]::Equals([string]$beforeSeed.Arguments, [string]$afterSeed.Arguments, [StringComparison]::Ordinal) -or
            -not [string]::Equals([string]$beforeSeed.WorkingDirectory, [string]$afterSeed.WorkingDirectory, [StringComparison]::OrdinalIgnoreCase) -or
            -not [string]::Equals([string]$beforeSeed.Description, [string]$afterSeed.Description, [StringComparison]::Ordinal)) {
            throw "The stale-icon fixture changed launch metadata for $($shortcut.FullName)."
        }
        $shortcutMetadataBeforeUpdate[$shortcut.FullName] = $afterSeed
    }
    $updateExitCode = Invoke-NeitraInstallerProcess -filePath $installers[0].FullName -action 'Silent NSIS icon-refresh update' -timeoutSeconds 180 -additionalArguments @('/UPDATE', "/D=$installDir")
    if ($updateExitCode -ne 0) {
        throw "Silent NSIS icon-refresh update failed with exit code $updateExitCode."
    }
    if ((Get-FileHash -LiteralPath $stagedIcon -Algorithm SHA256).Hash -ne
        (Get-FileHash -LiteralPath $installedIcon -Algorithm SHA256).Hash) {
        throw 'The shortcut icon changed or disappeared during the update pass.'
    }
    Assert-NeitraShortcutIcons $installDir
    foreach ($shortcut in @(Get-NeitraShortcuts)) {
        $before = $shortcutMetadataBeforeUpdate[$shortcut.FullName]
        $after = Get-NeitraShortcutMetadata $shortcut.FullName
        if (-not [string]::Equals([string]$before.TargetPath, [string]$after.TargetPath, [StringComparison]::OrdinalIgnoreCase) -or
            -not [string]::Equals([string]$before.Arguments, [string]$after.Arguments, [StringComparison]::Ordinal) -or
            -not [string]::Equals([string]$before.WorkingDirectory, [string]$after.WorkingDirectory, [StringComparison]::OrdinalIgnoreCase) -or
            -not [string]::Equals([string]$before.Description, [string]$after.Description, [StringComparison]::Ordinal)) {
            throw "The icon-refresh update changed launch metadata for $($shortcut.FullName)."
        }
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
    Write-Host "Installed NSIS package, icon-refresh update and sidecar verified at $installDir"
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
        # Last bounded process scan before uninstall. Only processes whose PID,
        # name, creation time and executable path match a new install process
        # can be stopped by Stop-NeitraTrackedProcesses.
        $processCleanupError = $null
        try {
            Stop-NeitraTrackedProcesses $installDir
        } catch {
            $processCleanupError = $_.Exception.Message
            Write-Warning "Could not stop every tracked process before uninstall: $processCleanupError"
        }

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
                    -not (Test-Path -LiteralPath $installedIcon) -and
                    @(Get-NeitraShortcuts).Count -eq 0) {
                    break
                }
                Start-Sleep -Seconds 1
            }
            if (@(Get-NeitraInstallEntries).Count -ne 0 -or
                (Test-Path -LiteralPath (Join-Path $installDir 'neitra.exe')) -or
                (Test-Path -LiteralPath (Join-Path $installDir 'neitra-engine.exe')) -or
                (Test-Path -LiteralPath $installedIcon) -or
                @(Get-NeitraShortcuts).Count -ne 0) {
                throw 'Silent NSIS uninstallation left its registry entry, executables, shortcut icon or shortcuts.'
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
        if (-not [string]::IsNullOrWhiteSpace($processCleanupError)) {
            throw "Process cleanup failed before uninstall: $processCleanupError"
        }
    }
}
