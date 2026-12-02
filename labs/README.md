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

The weekly loop:

```bash
aiea status 1        # run Week 1's milestone tests locally, see what's next
aiea hint 1 m2       # stuck on milestone m2? open the next hint
aiea submit 1        # full check (with holdout tests), recorded in the app
```

Only `aiea submit` counts toward your milestones. If something won't run, `aiea doctor`
prints one block you can paste into "Request help" in the app.
