# One-command on-ramp for the student labs workspace (Windows / PowerShell).
# Creates a venv, installs deps and the `aiea` command, pulls your open weeks, runs `aiea doctor`.
# Safe to re-run. From the repo root:  pwsh labs/bootstrap.ps1
$ErrorActionPreference = 'Stop'

Set-Location -Path $PSScriptRoot

$py = if (Get-Command python -ErrorAction SilentlyContinue) { 'python' } else { 'python3' }

Write-Host '==> Creating virtual environment (.venv)'
& $py -m venv .venv

$venvPython = Join-Path '.venv' 'Scripts/python.exe'

Write-Host '==> Upgrading pip'
& $venvPython -m pip install --quiet --upgrade pip

Write-Host '==> Installing requirements'
& $venvPython -m pip install --quiet -r requirements.txt

if (-not (Test-Path '.env')) {
  if (Test-Path '.env.example') {
    Copy-Item '.env.example' '.env'
    Write-Host '==> Created .env from .env.example — set LLM_PROVIDER and the API key for that provider'
  }
}

Write-Host '==> Installing the aiea command'
& $venvPython -m pip install --quiet -e .

$aiea = Join-Path '.venv' 'Scripts/aiea.exe'

Write-Host '==> Syncing your open labs'
& $aiea sync
if ($LASTEXITCODE -ne 0) { Write-Host '==> Sync skipped (set AIEA_LABS_TOKEN, then run: aiea sync)' }

Write-Host '==> Checking your setup'
& $aiea doctor
if ($LASTEXITCODE -ne 0) { Write-Host '==> Some checks need attention (see above), then run: aiea doctor' }

Write-Host ''
Write-Host 'Done. Activate the env with:  labs\.venv\Scripts\Activate.ps1'
Write-Host 'Then:  aiea status   (what is next)   |   aiea submit 1   (record your work)   |   aiea help'
exit 0
