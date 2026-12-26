[CmdletBinding()]
param(
    [ValidateRange(1, 300)]
    [int]$TimeoutSeconds = 30,

    [switch]$Force
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RunDirectory = Join-Path $ProjectRoot "run"
$PidFile = Join-Path $RunDirectory "watcher.pid"
$StopFile = Join-Path $RunDirectory "watcher.stop"

if (-not (Test-Path -LiteralPath $PidFile -PathType Leaf)) {
    Write-Host "No watcher PID file found. The watcher may already be stopped."
    exit 0
}

$PidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
$WatcherPid = 0

if (-not [int]::TryParse($PidText, [ref]$WatcherPid)) {
    throw "Invalid PID in $PidFile. Verify that no watcher is running before removing this file manually."
}

$Process = Get-Process -Id $WatcherPid -ErrorAction SilentlyContinue
if (-not $Process) {
    Remove-Item -LiteralPath $PidFile -Force
    Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
    Write-Host "Removed stale PID file. The watcher is not running."
    exit 0
}

$ProcessInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $WatcherPid" -ErrorAction SilentlyContinue
if (-not $ProcessInfo -or $ProcessInfo.CommandLine -notmatch "nomad_experiment_watcher\.main") {
    throw "PID $WatcherPid does not identify the NOMAD watcher. Refusing to stop an unrelated process."
}

New-Item -ItemType Directory -Path $RunDirectory -Force | Out-Null
Set-Content -LiteralPath $StopFile -Value (Get-Date -Format o) -Encoding ASCII

Write-Host "Requested graceful shutdown for watcher PID $WatcherPid..."
$Deadline = (Get-Date).AddSeconds($TimeoutSeconds)

while ((Get-Process -Id $WatcherPid -ErrorAction SilentlyContinue) -and (Get-Date) -lt $Deadline) {
    Start-Sleep -Milliseconds 500
}

$RemainingProcess = Get-Process -Id $WatcherPid -ErrorAction SilentlyContinue
if ($RemainingProcess) {
    if (-not $Force) {
        Write-Warning "The watcher has not stopped after $TimeoutSeconds seconds."
        Write-Warning "It may be finishing a scan or upload. Inspect the logs, or rerun with -Force if termination is necessary."
        exit 1
    }

    Write-Warning "Force-stopping watcher PID $WatcherPid."
    Stop-Process -Id $WatcherPid -Force
    Wait-Process -Id $WatcherPid -Timeout 10 -ErrorAction SilentlyContinue
}

Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
Write-Host "NOMAD Experiment Watcher stopped."
