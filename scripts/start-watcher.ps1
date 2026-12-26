[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RunDirectory = Join-Path $ProjectRoot "run"
$LogDirectory = Join-Path $ProjectRoot "logs"
$PidFile = Join-Path $RunDirectory "watcher.pid"
$StopFile = Join-Path $RunDirectory "watcher.stop"

$ApplicationLog = Join-Path $LogDirectory "watcher.log"
$StdoutLog = Join-Path $LogDirectory "watcher-stdout.log"
$StderrLog = Join-Path $LogDirectory "watcher-stderr.log"
$ConfigFile = Join-Path $ProjectRoot "config\config.yaml"

if (-not (Test-Path -LiteralPath $ConfigFile -PathType Leaf)) {
    throw "Missing configuration: $ConfigFile. Copy config/config.example.yaml to config/config.yaml and edit it first."
}

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    $PythonCommand = Get-Command python -CommandType Application -ErrorAction SilentlyContinue
    if (-not $PythonCommand) {
        throw "Python was not found. Create .venv in the project root or add Python to PATH."
    }
    $Python = $PythonCommand.Source
}

New-Item -ItemType Directory -Path $RunDirectory, $LogDirectory -Force | Out-Null

if (Test-Path -LiteralPath $PidFile) {
    $ExistingPidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
    $ExistingPid = 0

    if ([int]::TryParse($ExistingPidText, [ref]$ExistingPid)) {
        $ExistingProcess = Get-Process -Id $ExistingPid -ErrorAction SilentlyContinue

        if ($ExistingProcess) {
            $ProcessInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ExistingPid" -ErrorAction SilentlyContinue
            if ($ProcessInfo -and $ProcessInfo.CommandLine -match "nomad_experiment_watcher\.main") {
                Write-Host "NOMAD Experiment Watcher is already running (PID $ExistingPid)."
                Write-Host "Application log: $ApplicationLog"
                exit 0
            }

            throw "PID $ExistingPid is active but does not identify the NOMAD watcher. Refusing to start another instance."
        }
    }

    Remove-Item -LiteralPath $PidFile -Force
}

# Clear stale stop requests before starting a new process.
Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue

# The application uses this value to locate config, runtime and stop files.
$env:NOMAD_WATCHER_HOME = $ProjectRoot

$Process = Start-Process -FilePath $Python -ArgumentList @("-m", "nomad_experiment_watcher.main") -WorkingDirectory $ProjectRoot -WindowStyle Hidden -RedirectStandardOutput $StdoutLog -RedirectStandardError $StderrLog -PassThru

# Write the PID immediately so the process can be stopped even during startup.
Set-Content -LiteralPath $PidFile -Value $Process.Id -Encoding ASCII

Start-Sleep -Seconds 2
$Process.Refresh()

if ($Process.HasExited) {
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    throw "The watcher exited during startup (exit code $($Process.ExitCode)). Check $StderrLog and $ApplicationLog."
}

Write-Host "NOMAD Experiment Watcher started in the background."
Write-Host "PID: $($Process.Id)"
Write-Host "Application log: $ApplicationLog"
Write-Host "Standard output: $StdoutLog"
Write-Host "Standard error: $StderrLog"
