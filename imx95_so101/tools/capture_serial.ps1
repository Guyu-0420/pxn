[CmdletBinding()]
param(
    [string]$PortName = "COM15",
    [int]$BaudRate = 115200,
    [int]$SyncIntervalSeconds = 60,
    [string]$Branch = "main",
    [switch]$NoSync
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$logDir = Join-Path $repoRoot "imx95_so101\logs"
$rawLogPath = Join-Path $logDir "imx95_serial.raw.log"
$trackedLogPath = Join-Path $logDir "imx95_serial.log"
$syncScript = Join-Path $PSScriptRoot "sync_serial_log.ps1"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Protect-SerialText {
    param([string]$Text)

    $clean = $Text

    # Remove terminal control responses while keeping readable log content.
    $clean = [regex]::Replace($clean, "\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)", "")
    $clean = [regex]::Replace($clean, "\x1B\[[0-?]*[ -/]*[@-~]", "")

    # Redact values that should not be published in a public repository.
    $clean = [regex]::Replace(
        $clean,
        '(?i)\b(machine[ -]?id|boot[ -]?id|invocation[ -]?id|invitation[ -]?id|uid|uuid|serial(?: number)?|password|passwd|token|secret|api[_-]?key|mac(?: address)?)(\s*[:=]\s*)[^;\s,]+',
        '$1$2<redacted>'
    )
    $clean = [regex]::Replace(
        $clean,
        '(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b',
        '<MAC>'
    )

    return $clean
}

function Start-BackgroundSync {
    if ($NoSync -or $SyncIntervalSeconds -le 0) {
        return $null
    }

    return Start-Job -ScriptBlock {
        param(
            [string]$ScriptPath,
            [string]$Root,
            [string]$RemoteBranch,
            [int]$IntervalSeconds
        )

        while ($true) {
            Start-Sleep -Seconds $IntervalSeconds
            try {
                & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $ScriptPath `
                    -RepoRoot $Root `
                    -Branch $RemoteBranch `
                    -NonInteractive `
                    -Quiet
            } catch {
                # Keep the interactive serial session alive when Git or network is unavailable.
            }
        }
    } -ArgumentList $syncScript, $repoRoot, $Branch, $SyncIntervalSeconds
}

function Invoke-FinalSync {
    if ($NoSync) {
        return
    }

    try {
        & $syncScript -RepoRoot $repoRoot -Branch $Branch -NonInteractive
    } catch {
        Write-Warning "Serial log was saved locally, but remote sync failed: $($_.Exception.Message)"
        Write-Host "Run this after fixing Git authentication/network:"
        Write-Host "  powershell -ExecutionPolicy Bypass -File `"$syncScript`""
    }
}

$port = New-Object System.IO.Ports.SerialPort
$port.PortName = $PortName
$port.BaudRate = $BaudRate
$port.Parity = [System.IO.Ports.Parity]::None
$port.DataBits = 8
$port.StopBits = [System.IO.Ports.StopBits]::One
$port.Handshake = [System.IO.Ports.Handshake]::None
$port.DtrEnable = $false
$port.RtsEnable = $false

$rawWriter = $null
$trackedWriter = $null
$syncJob = $null

try {
    $port.Open()

    $rawWriter = New-Object System.IO.StreamWriter($rawLogPath, $true, $utf8NoBom)
    $trackedWriter = New-Object System.IO.StreamWriter($trackedLogPath, $true, $utf8NoBom)
    $rawWriter.AutoFlush = $true
    $trackedWriter.AutoFlush = $true

    $timestamp = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ssK")
    $sessionHeader = "`r`n===== SERIAL SESSION $timestamp | $PortName | ${BaudRate} 8N1 =====`r`n"
    $rawHeader = $sessionHeader
    $trackedHeader = "`r`n# ===== SERIAL SESSION $timestamp | $PortName | ${BaudRate} 8N1 =====`r`n"
    $rawWriter.Write($rawHeader)
    $trackedWriter.Write($trackedHeader)

    Write-Host "Opened $PortName at $BaudRate 8N1."
    Write-Host "Tracked log: $trackedLogPath"
    Write-Host "Raw log (not committed): $rawLogPath"
    Write-Host "Press Ctrl+C to stop and sync."

    $syncJob = Start-BackgroundSync
    $buffer = New-Object byte[] 4096
    $running = $true

    while ($running) {
        $readCount = 0
        if ($port.IsOpen -and $port.BytesToRead -gt 0) {
            $readCount = $port.Read($buffer, 0, [Math]::Min($buffer.Length, $port.BytesToRead))
        }

        if ($readCount -gt 0) {
            $text = $utf8NoBom.GetString($buffer, 0, $readCount)
            $rawWriter.Write($text)
            $safeText = Protect-SerialText -Text $text
            $trackedWriter.Write($safeText)
            [Console]::Out.Write($text)
        }

        if (-not [Console]::IsInputRedirected) {
            while ([Console]::KeyAvailable) {
                $key = [Console]::ReadKey($true)
                if (($key.Modifiers -band [ConsoleModifiers]::Control) -and $key.Key -eq [ConsoleKey]::C) {
                    $running = $false
                    break
                }

                $out = $null
                switch ($key.Key) {
                    ([ConsoleKey]::Enter)      { $out = "`r" }
                    ([ConsoleKey]::Backspace)  { $out = [string][char]8 }
                    ([ConsoleKey]::Tab)        { $out = "`t" }
                    ([ConsoleKey]::Escape)     { $out = [string][char]27 }
                    ([ConsoleKey]::UpArrow)    { $out = "$([char]27)[A" }
                    ([ConsoleKey]::DownArrow)  { $out = "$([char]27)[B" }
                    ([ConsoleKey]::RightArrow) { $out = "$([char]27)[C" }
                    ([ConsoleKey]::LeftArrow)  { $out = "$([char]27)[D" }
                    ([ConsoleKey]::Home)       { $out = "$([char]27)[H" }
                    ([ConsoleKey]::End)        { $out = "$([char]27)[F" }
                    ([ConsoleKey]::Delete)     { $out = "$([char]27)[3~" }
                    default {
                        if ($key.KeyChar -ne [char]0) {
                            $out = [string]$key.KeyChar
                        }
                    }
                }

                if ($null -ne $out -and $port.IsOpen) {
                    $port.Write($out)
                }
            }
        }

        Start-Sleep -Milliseconds 15
    }
} catch {
    if ($_.Exception -is [System.Management.Automation.PipelineStoppedException]) {
        # Normal Ctrl+C handling.
    } else {
        throw
    }
} finally {
    if ($null -ne $syncJob) {
        Stop-Job -Job $syncJob -ErrorAction SilentlyContinue
        Remove-Job -Job $syncJob -Force -ErrorAction SilentlyContinue
    }
    if ($null -ne $rawWriter) {
        $rawWriter.Dispose()
    }
    if ($null -ne $trackedWriter) {
        $trackedWriter.Dispose()
    }
    if ($port.IsOpen) {
        $port.Close()
    }
    $port.Dispose()
    Invoke-FinalSync
}
