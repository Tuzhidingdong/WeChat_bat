function Resolve-OpenCodeCliPath {
    param(
        [string]$PreferredPath = "",
        [string]$AppDataDir = $env:APPDATA
    )

    if ($PreferredPath -and (Test-Path -LiteralPath $PreferredPath -PathType Leaf)) {
        return (Resolve-Path -LiteralPath $PreferredPath).Path
    }

    if ($AppDataDir) {
        $CliRoot = Join-Path $AppDataDir "ai.opencode.desktop\cli"
        if (Test-Path -LiteralPath $CliRoot -PathType Container) {
            $Candidates = foreach ($Dir in (Get-ChildItem -LiteralPath $CliRoot -Directory -ErrorAction SilentlyContinue)) {
                $ExePath = Join-Path $Dir.FullName "opencode-cli.exe"
                if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
                    continue
                }
                $VerMatch = [regex]::Match($Dir.Name, "(\d+)\.(\d+)\.(\d+)")
                $ParsedVersion = if ($VerMatch.Success) {
                    [version]::new(
                        [int]$VerMatch.Groups[1].Value,
                        [int]$VerMatch.Groups[2].Value,
                        [int]$VerMatch.Groups[3].Value
                    )
                } else {
                    [version]"0.0.0"
                }
                [pscustomobject]@{
                    Path = $ExePath
                    Version = $ParsedVersion
                    LastWriteTimeUtc = $Dir.LastWriteTimeUtc
                }
            }
            $Best = $Candidates |
                Sort-Object -Property @(
                    @{ Expression = "Version"; Descending = $true },
                    @{ Expression = "LastWriteTimeUtc"; Descending = $true }
                ) |
                Select-Object -First 1
            if ($Best) {
                return (Resolve-Path -LiteralPath $Best.Path).Path
            }
        }
    }

    $OpenCodeCommand = Get-Command opencode -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($OpenCodeCommand) {
        return $OpenCodeCommand.Source
    }

    return $null
}

function Test-OpenCodeCliVersion {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [version]$MinVersion = [version]"2.2.5"
    )

    $OpenCodeVersionText = (& $Path --version 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Cannot execute OpenCode CLI: $OpenCodeVersionText"
    }
    $OpenCodeVersionMatch = [regex]::Match($OpenCodeVersionText, "(\d+)\.(\d+)\.(\d+)")
    if (-not $OpenCodeVersionMatch.Success) {
        throw "Cannot parse OpenCode CLI version: $OpenCodeVersionText"
    }
    $OpenCodeVersion = [version]::new(
        [int]$OpenCodeVersionMatch.Groups[1].Value,
        [int]$OpenCodeVersionMatch.Groups[2].Value,
        [int]$OpenCodeVersionMatch.Groups[3].Value
    )
    if ($OpenCodeVersion -lt $MinVersion) {
        throw "OpenCode CLI $MinVersion or newer is required. Detected: $OpenCodeVersionText"
    }
    return [pscustomobject]@{
        Path = (Resolve-Path -LiteralPath $Path).Path
        VersionText = $OpenCodeVersionText
        Version = $OpenCodeVersion
    }
}

function Save-WindowsRuntimeConfig {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Runtime
    )

    $ConfigDir = Split-Path -Parent $Path
    if ($ConfigDir) {
        New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
    }
    $TemporaryConfig = "$Path.$PID.tmp"
    try {
        $Json = $Runtime | ConvertTo-Json -Depth 4
        # Write UTF-8 without BOM so Python's utf-8 JSON readers can consume it safely.
        [System.IO.File]::WriteAllText(
            $TemporaryConfig,
            $Json + [Environment]::NewLine,
            [System.Text.UTF8Encoding]::new($false)
        )
        Move-Item -LiteralPath $TemporaryConfig -Destination $Path -Force
    } finally {
        if (Test-Path -LiteralPath $TemporaryConfig) {
            Remove-Item -LiteralPath $TemporaryConfig -Force -ErrorAction SilentlyContinue
        }
    }
}
