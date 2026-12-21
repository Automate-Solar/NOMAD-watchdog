
# ============================================================
# NOMAD Experiment Watcher - Background Shutdown
# ============================================================

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot

$RunDir = Join-Path $ProjectRoot "run"
$PidFile = Join-Path $RunDir "watcher.pid"

# ------------------------------------------------------------
# 1. Check PID file
# ------------------------------------------------------------

if (!(Test-Path $PidFile)) {
    Write-Host "No watcher PID file found."
    Write-Host "The watcher may already be stopped."
    exit 0
}

$WatcherPid = Get-Content $PidFile -ErrorAction SilentlyContinue

if ($WatcherPid -notmatch '^\d+$') {
    Write-Host "Invalid PID file. Removing it."
    Remove-Item $PidFile -Force
    exit 1
}

# ------------------------------------------------------------
# 2. Find process
# ------------------------------------------------------------

$Process = Get-CimInstance Win32_Process `
    -Filter "ProcessId = $WatcherPid" `
    -ErrorAction SilentlyContinue

if (!$Process) {
    Write-Host "Watcher process is not running."
    Remove-Item $PidFile -Force
    exit 0
}

# Avoid terminating an unrelated process if PID was reused
if ($Process.CommandLine -notmatch "nomad_experiment_watcher.main") {
    Write-Host "PID does not belong to the NOMAD Experiment Watcher."
    Write-Host "Not stopping this process."
    exit 1
}

# ------------------------------------------------------------
# 3. Stop watcher
# ------------------------------------------------------------

Write-Host "Stopping NOMAD Experiment Watcher..."
Write-Host "PID: $WatcherPid"

try {

    Stop-Process -Id ([int]$WatcherPid) -Force

    Start-Sleep -Seconds 2

    $RemainingProcess = Get-Process `
        -Id ([int]$WatcherPid) `
        -ErrorAction SilentlyContinue

    if ($RemainingProcess) {
        Write-Host "ERROR: Watcher is still running."
        exit 1
    }

    Remove-Item $PidFile -Force

    Write-Host "NOMAD Experiment Watcher stopped."

}
catch {

    Write-Host "Failed to stop watcher."
    Write-Host $_.Exception.Message
    exit 1
}
