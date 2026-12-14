# Run — Collaborative Cadaver Program Proposal trial

Manual Writer chat trial. Not wired into `dataset.py` / `run_eval`.
Harness debug, not a multi-model benchmark.

## Setup

1. Close LibreOffice first. From the repo root, start the headed helper **with `--task cadaver-proposal --launch`**. It starts `soffice` with `WRITERAGENT_EVAL_MAX_TOOL_ROUNDS=50` and `WRITERAGENT_EVAL_CHAT_MAX_TOKENS=32768` (the profile config is not touched). The budgets stay in that LibreOffice until you quit it, so quit it before ordinary use, including after Ctrl-C.

   ```bash
   .venv/bin/python scripts/eval_2_headed.py --task cadaver-proposal --launch
   ```

   `--launch` copies **only** `fixtures/Cadaver Budget.xlsx` into
   `$TMP/writeragent-eval2-cadaver` (override with `--trial-dir`), writes
   a blank `Collaborative Cadaver Program Proposal.odt` there, and opens
   that blank proposal in Writer. Prompt, rubric, gold, notes, the gold
   proposal, and fixture siblings stay outside that folder so
   `document_research` cannot list them. Do **not** open `fixtures/` or
   this task directory. The budget file is research / read-only — do not
   treat it as a second writable deliverable.

   Headed start is **50** rounds (80 is fine if a trial stalls; schema max
   is **200** so a temporary `writeragent.json` bump will not clamp). Do
   not raise the everyday default (15). Trailing args run a command as the
   session (`-- soffice --writer proposal.odt`) and skip staging — use that
   only if the proposal is already in a clean dir with the budget beside it.
   Confirm in the debug log: `Tool-calling loop START (max 50 rounds)` and
   `_do_send: config loaded: max_tokens=32768`.
2. Set the chat model to `openai/gpt-oss-120b:nitro`.
3. Paste the full contents of `prompt.writeragent.txt` as the user message. Do not paste `prompt.gdpval.txt`.

## After the run

Create `runs/<stamp>-gpt-oss-120b/` (example: `runs/20260908-1530-gpt-oss-120b/`) and save:

| File | Contents |
|------|----------|
| `prompt_used.txt` | Exact text sent (should match `prompt.writeragent.txt`) |
| `thinking_and_tools.md` | Model thinking plus tool calls |
| `final_proposal.odt` | Writer doc after the agent finished (the staged trial-dir proposal, not `gold/`) |
| `notes.txt` | Observer notes: failures, extra files created, rubric mismatches, timing |

Then score the saved proposal. Ready / STREAM_DONE is ignored — an empty body fails:

```bash
.venv/bin/python scripts/eval_2_headed.py --task cadaver-proposal --score runs/<stamp>-gpt-oss-120b/final_proposal.odt
```

See [`rubric.eval2.md`](rubric.eval2.md). Leave gold under `gold/` and this `run.md` unchanged when adding a trial.
