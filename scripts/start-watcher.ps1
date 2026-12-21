
# ============================================================
# NOMAD Experiment Watcher - Background Startup
# ============================================================

$ErrorActionPreference = "Stop"

# Project root (parent of scripts directory)
$ProjectRoot = Split-Path -Parent $PSScriptRoot

# Python executable
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

# Runtime and log directories
$RunDir = Join-Path $ProjectRoot "run"
$LogDir = Join-Path $ProjectRoot "logs"

$PidFile = Join-Path $RunDir "watcher.pid"

$StdOutLog = Join-Path $LogDir "watcher-console.log"
$StdErrLog = Join-Path $LogDir "watcher-error.log"

# ------------------------------------------------------------
# 1. Validate paths
# ------------------------------------------------------------

if (!(Test-Path $PythonExe)) {
    Write-Host "ERROR: Python executable not found:"
    Write-Host $PythonExe
    Write-Host "Check your virtual environment."
    exit 1
}

New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# ------------------------------------------------------------
# 2. Check whether watcher is already running
# ------------------------------------------------------------

if (Test-Path $PidFile) {

    $ExistingPid = Get-Content $PidFile -ErrorAction SilentlyContinue

    if ($ExistingPid -match '^\d+$') {

        $ExistingProcess = Get-CimInstance Win32_Process `
            -Filter "ProcessId = $ExistingPid" `
            -ErrorAction SilentlyContinue

        if (
            $ExistingProcess -and
            $ExistingProcess.CommandLine -match "nomad_experiment_watcher.main"
        ) {
            Write-Host "NOMAD Experiment Watcher is already running."
            Write-Host "PID: $ExistingPid"
            exit 0
        }
    }

    # Remove stale PID file
    Remove-Item $PidFile -Force
}

# ------------------------------------------------------------
# 3. Start watcher in the background
# ------------------------------------------------------------

$Timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

Add-Content $StdOutLog "`n[$Timestamp] Starting NOMAD Experiment Watcher"

try {

    $Process = Start-Process `
        -FilePath $PythonExe `
        -ArgumentList "-m nomad_experiment_watcher.main" `
        -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $StdOutLog `
        -RedirectStandardError $StdErrLog `
        -PassThru

    # Give Python a moment to initialize
    Start-Sleep -Seconds 3

    # Check whether process survived startup
    $Process.Refresh()

    if ($Process.HasExited) {
        Write-Host "ERROR: Watcher exited during startup."
        Write-Host "Check logs:"
        Write-Host $StdOutLog
        Write-Host $StdErrLog
        exit 1
    }

    # Save process ID
    Set-Content -Path $PidFile -Value $Process.Id

    Write-Host "NOMAD Experiment Watcher started successfully."
    Write-Host "PID: $($Process.Id)"
    Write-Host "Application log: $ProjectRoot\logs\watcher.log"
    Write-Host "Console log: $StdOutLog"
    Write-Host "Error log: $StdErrLog"

}
catch {

    Write-Host "Failed to start NOMAD Experiment Watcher."
    Write-Host $_.Exception.Message
    exit 1
}
