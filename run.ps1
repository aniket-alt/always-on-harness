# Dev launcher for Windows PowerShell.
# Opens the worker and scheduler in their own windows (so you can see their
# logs on camera) and runs the console chat in this one.
#
#   powershell -ExecutionPolicy Bypass -File .\run.ps1
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

# Find Python. On Windows it is usually 'python', not 'python3'.
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $pyCmd) { throw "Python not found on PATH. Install Python 3.11+ and reopen PowerShell." }
$python = $pyCmd.Source
Write-Host "python:  $python"

# Child processes inherit process-scope environment variables.
[Environment]::SetEnvironmentVariable("PYTHONPATH", $root)

# Load .env if present (KEY=VALUE lines, # comments ignored).
if (Test-Path ".env") {
    Get-Content ".env" | ForEach-Object {
        if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$') {
            [Environment]::SetEnvironmentVariable($matches[1], $matches[2].Trim())
        }
    }
}
if (-not [Environment]::GetEnvironmentVariable("HARNESS_SCHEDULER_POLL")) {
    # Snappier timers while recording.
    [Environment]::SetEnvironmentVariable("HARNESS_SCHEDULER_POLL", "5")
}
Write-Host "engine:  $([Environment]::GetEnvironmentVariable('HARNESS_ENGINE'))"

& $python -m harness.agentctl init

$worker = Start-Process powershell -PassThru -WorkingDirectory $root `
    -ArgumentList "-NoExit", "-Command", "& '$python' -m harness.worker"
$sched  = Start-Process powershell -PassThru -WorkingDirectory $root `
    -ArgumentList "-NoExit", "-Command", "& '$python' -m harness.scheduler"
Write-Host "worker pid $($worker.Id), scheduler pid $($sched.Id)"

Start-Sleep -Milliseconds 700
try {
    & $python channels\console.py
}
finally {
    foreach ($p in @($worker, $sched)) {
        if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
    }
    Write-Host "worker and scheduler stopped."
}
