# Labs

Your week folders (`weekNN-*/`) are **synced here from the Academy** and are not
committed to this repo. If this folder only has `common/`, `aiea.py` and the scaffold
files, run a sync:

```bash
aiea sync
```

You'll get every week you have open. Each week has a `README.md` (brief + milestones),
starter files to fill in, `test_milestones.py` (red until you build each milestone),
and templates for `REPORT.md` and `BRIEF.md`. Every model call goes through
`common/llm.py` (`from llm import LLM`) so tokens, latency and cost are logged to
`llm_calls.jsonl`.

## Choosing your model provider

You don't need an Anthropic account. The labs run on any of four providers; pick one in `labs/.env` (the bootstrap creates it from `.env.example`):

| `LLM_PROVIDER` | Key to set | `LLM_MODEL` |
|---|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY` | optional (defaults to `ANTHROPIC_MODEL`) |
| `openai` | `OPENAI_API_KEY` | required |
| `gemini` | `GEMINI_API_KEY` | required |
| `openai_compatible` | `LLM_BASE_URL`, plus `LLM_API_KEY` if the service needs one | required |

`openai_compatible` covers any service with an OpenAI-compatible API: OpenRouter (one key, many
models, Claude included), Groq, Together, Mistral, or **Ollama on your own machine for free**
(`LLM_BASE_URL=http://localhost:11434/v1`, no key). Take the model id from your provider's own
model list; the labs never guess one for you.

Nothing in your lab code changes. Every call goes through `common/llm.py`, and the labs write
messages in the Anthropic Messages format the lessons teach (text, image, `tool_use` and
`tool_result` blocks). For the other providers `llm.py` translates the request and translates the
reply back, so `result.raw` always has `.content`, `.stop_reason` and `.usage`.

**Before you pick, know these limits:**

- **Tool calling (Weeks 1 and 6, and the agent weeks after them) depends on the model.** Choose a
  model your provider lists as supporting tool or function calling. Small local models often
  write the tool call as plain text instead of making a real one, and the agent then stops
  after one step. If that happens, the model is the cause, not your code: switch models.
- **Week 2 needs a model that accepts images.** Check that it really reads the image: some
  local runtimes accept the request but never pass the image to the model, and the reply then
  says it cannot see one.
- **Reasoning ("thinking") models spend output tokens before they answer.** With a small
  `max_tokens` (some labs use 5 to 50 for one-word judge verdicts) a reasoning model can return
  an empty reply. Raise `max_tokens` or pick a non-reasoning model for those calls.
- **A few lessons cover Anthropic-only features** (prompt caching, thinking blocks). Read them as
  concepts; your provider may offer an equivalent under another name, or none.
- **The numbers in the reference solutions were produced with Anthropic's API** (a Claude model).
  Your accuracy, latency, token counts and cost will differ on another provider or model. That
  is expected and is not a failure: report your own numbers in `REPORT.md`.

The weekly loop:

```bash
aiea status 1        # run Week 1's milestone tests locally, see what's next
aiea hint 1 m2       # stuck on milestone m2? open the next hint
aiea submit 1        # full check (with holdout tests), recorded in the app
```

Only `aiea submit` counts toward your milestones. If something won't run, `aiea doctor`
prints one block you can paste into "Request help" in the app.
