#!/usr/bin/env bash
# One-command on-ramp for the student labs workspace: create a venv, install deps and
# the `aiea` command, pull your open weeks from the Academy, then run `aiea doctor`.
# Safe to re-run. From the repo root: bash labs/bootstrap.sh
set -euo pipefail

cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY=python
fi

echo "==> Creating virtual environment (.venv)"
"$PY" -m venv .venv

# shellcheck disable=SC1091
source .venv/bin/activate

echo "==> Upgrading pip"
python -m pip install --quiet --upgrade pip

echo "==> Installing requirements"
python -m pip install --quiet -r requirements.txt

if [ ! -f .env ]; then
  if [ -f .env.example ]; then
    cp .env.example .env
    echo "==> Created .env from .env.example — set LLM_PROVIDER and the API key for that provider"
  fi
fi

echo "==> Installing the aiea command"
python -m pip install --quiet -e .

echo "==> Syncing your open labs"
# Needs AIEA_LABS_TOKEN (and optionally AIEA_API_BASE) in the env.
aiea sync || echo "==> Sync skipped (set AIEA_LABS_TOKEN, then run: aiea sync)"

echo "==> Checking your setup"
# Not fatal: a missing token shouldn't break the Codespace build. Fix what it marks.
aiea doctor || echo "==> Some checks need attention (see above), then run: aiea doctor"

echo
echo "Done. Activate the env with:  source labs/.venv/bin/activate"
echo "Then:  aiea status   (what's next)   ·   aiea submit 1   (record your work)   ·   aiea help"
