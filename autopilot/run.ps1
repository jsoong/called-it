# Starts the autopilot and restarts it if it crashes. It stops for good when the build finishes, when you run
# `autopilot stop`, at the feature freeze, or after 5 crashes in a row.
#   pwsh -File autopilot\run.ps1            (or: powershell -ExecutionPolicy Bypass -File autopilot\run.ps1)
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "py" }
$env:PYTHONUTF8 = "1"
$host.UI.RawUI.WindowTitle = "Called It autopilot"
$crashes = 0
while ($true) {
    & $py autopilot\autopilot.py run
    $code = $LASTEXITCODE
    if ($code -eq 0) { Write-Host "Autopilot exited normally."; break }
    $crashes++
    if ($crashes -ge 5) { Write-Host "Autopilot failed 5 times in a row; see .autopilot\runner.log"; break }
    Write-Host "Autopilot exited with code $code; restarting in 60 s (Ctrl+C to cancel)..."
    Start-Sleep -Seconds 60
}
