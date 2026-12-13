param(
    [int]$Port = 8765,
    [switch]$Browser,
    [switch]$NoOpen
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "Creating virtual environment (.venv)..." -ForegroundColor White
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Failed to create .venv. Make sure Python 3.10+ is on PATH." }
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -r requirements.txt
    & $Python -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw "Failed to install dependencies." }
}

$GuiArgs = @("-m", "discord_ai_trainer.gui", "--port", "$Port", "--root", "$Root")
if ($Browser) { $GuiArgs += "--browser" }
if ($NoOpen)  { $GuiArgs += "--no-open" }

& $Python @GuiArgs
