# AI Engineer Academy — Labs

Your hands-on lab workspace for the AI Engineer Academy. This repo is a **thin shell**:
it ships the tooling, but the actual week-by-week labs are **synced into it from the
Academy app** based on *your* progress. You only ever get the weeks you have open —
future weeks, holdout tests and reference solutions stay on the server until you reach them.

## Quick start (GitHub Codespaces — recommended)

1. In the Academy app, open **Labs → Set up your lab** (`/labs/setup`) and generate a token.
2. In GitHub, add two **Codespaces secrets** (Settings → Codespaces → Secrets), both
   scoped to this repo:
   - `AIEA_LABS_TOKEN` — paste the token from step 1
   - the API key for the model provider you chose: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or
     `GEMINI_API_KEY` (needed to *run* labs live; tests pass without it). Also add `LLM_PROVIDER`
     (`anthropic`, `openai`, `gemini` or `openai_compatible`) and, for anything but Anthropic,
     `LLM_MODEL`. See `labs/README.md` → "Choosing your model provider".
3. Click **Code → Codespaces → Create codespace**. On first boot it installs
   dependencies and the `aiea` command, syncs your open weeks, and runs `aiea doctor`.

## The `aiea` command

| Command | What it does |
|---|---|
| `aiea sync` | Pull the weeks you have open (run it when a new week opens). Never overwrites a file you've edited. |
| `aiea status [week]` | Run the week's milestone tests locally and print what to do next. |
| `aiea submit [week]` | Run the full check (including private holdout tests) and record it in the app. This is the only way milestones count. |
| `aiea hint <week> <milestone>` | Open the next hint for a milestone, e.g. `aiea hint 1 m2`. |
| `aiea doctor` | Check Python, packages, token and connection. Paste its output into "Request help" if you're stuck. |
| `aiea help` | List the commands. |

`[week]` defaults to your latest synced week. Every command ends by telling you the next step.

## Local setup (optional)

```bash
export AIEA_LABS_TOKEN=aiea_live_...   # from /labs/setup in the app
bash labs/bootstrap.sh                 # venv + deps + aiea + sync + doctor
source labs/.venv/bin/activate
aiea status
```

Windows: `pwsh labs/bootstrap.ps1`, then `labs\.venv\Scripts\Activate.ps1`.

## What's in here

- `labs/aiea.py` — the `aiea` command (installed by `pip install -e .` from `labs/`).
- `labs/common/llm.py` — the single model-call choke point every lab imports (`from llm import LLM`).
- `labs/labs_sync.py` — kept for old instructions; same as `aiea sync`.
- `labs/pytest.ini`, `labs/requirements.txt`, `labs/.env.example` — the Python scaffold.
- `labs/weekNN-*/` — **appears after you sync** (not committed to this repo).
