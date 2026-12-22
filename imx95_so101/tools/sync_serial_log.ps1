[CmdletBinding()]
param(
    [string]$RepoRoot = "",
    [string]$LogRelativePath = "imx95_so101/logs/imx95_serial.log",
    [string]$Branch = "main",
    [string]$CommitMessage = "Update i.MX95 serial log",
    [switch]$NoPush,
    [switch]$NonInteractive,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
}

function Write-Status {
    param([string]$Message)
    if (-not $Quiet) {
        Write-Host $Message
    }
}

if ($NonInteractive) {
    $env:GIT_TERMINAL_PROMPT = "0"
    $env:GCM_INTERACTIVE = "Never"
}

$git = (Get-Command git -ErrorAction Stop).Source
$repoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
$logFullPath = Join-Path $repoRoot $LogRelativePath

if (-not (Test-Path -LiteralPath $logFullPath -PathType Leaf)) {
    throw "Serial log does not exist: $logFullPath"
}

function Invoke-Git {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & $git -C $repoRoot @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "git $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

function Get-RequiredIdentity {
    param([string]$Key, [string]$LogFormat)
    $value = (& $git -C $repoRoot config --get $Key 2>$null)
    if ([string]::IsNullOrWhiteSpace($value)) {
        $value = (& $git -C $repoRoot log -1 "--format=$LogFormat" 2>$null)
    }
    if ([string]::IsNullOrWhiteSpace($value)) {
        throw "Git identity is not configured. Set user.name and user.email first."
    }
    return $value.Trim()
}

Write-Status "[serial-sync] Fetching origin/$Branch..."
Invoke-Git pull --rebase --autostash origin $Branch | Out-Null

$status = & $git -C $repoRoot status --porcelain -- $LogRelativePath
if ($LASTEXITCODE -ne 0) {
    throw "Unable to inspect serial log status."
}

if (-not [string]::IsNullOrWhiteSpace(($status -join "`n"))) {
    $userName = Get-RequiredIdentity -Key "user.name" -LogFormat "%an"
    $userEmail = Get-RequiredIdentity -Key "user.email" -LogFormat "%ae"

    Invoke-Git add -- $LogRelativePath | Out-Null
    Invoke-Git -c "user.name=$userName" -c "user.email=$userEmail" commit -m $CommitMessage | Out-Null
    Write-Status "[serial-sync] Created commit: $CommitMessage"
} else {
    Write-Status "[serial-sync] Serial log has no new changes."
}

if ($NoPush) {
    Write-Status "[serial-sync] Push skipped because -NoPush was specified."
    return
}

$ahead = (& $git -C $repoRoot rev-list --count "origin/$Branch..HEAD").Trim()
if ($ahead -eq "0") {
    Write-Status "[serial-sync] Remote is already up to date."
    return
}

Write-Status "[serial-sync] Pushing $ahead commit(s) to origin/$Branch..."
try {
    Invoke-Git push origin $Branch | Out-Null
} catch {
    Write-Status "[serial-sync] First push failed; retrying after rebase..."
    Invoke-Git pull --rebase --autostash origin $Branch | Out-Null
    Invoke-Git push origin $Branch | Out-Null
}

Write-Status "[serial-sync] Remote serial log is up to date."
