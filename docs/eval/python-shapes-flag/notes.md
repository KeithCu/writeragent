# Notes — python domain → shapes American flag

Purpose: **eval-1** native LO task for the short Ask that must go **python domain →
shapes via `run_venv_python_script`**. Same family as “Ask the python
domain to create an American flag using the shapes domain tools.”

The user message is exactly [`prompt.writeragent.txt`](prompt.writeragent.txt).
Do not lengthen it and do not add a flag few-shot.

## What this is not

| Path | Why it is not this slot |
|------|-------------------------|
| OpenRouter-only `--backend string` | No honest `run_venv_python_script` / `domain=python`. It cannot run this Ask alone. |
| `smol_examples` flag few-shot | Already rejected. The shapes example stays a generic ring of circles. |
| [`draw-primary-deliverable/`](../eval-2/draw-primary-deliverable/) | Draw process-flow map. Different problem. This slot is **Writer**. |

## Document

Writer, shapes on the Writer draw page. Headed runs used Writer
Untitled documents, not `.odg`. No research fixture. No peer.

## Oracle

Eval-1 task `python_shapes_flag` (`backend=lo`) runs this gate
([`scripts/prompt_optimization/python_shapes_flag_oracle.py`](../../../scripts/prompt_optimization/python_shapes_flag_oracle.py))
on the harness tool trace plus a headless Writer `.odt` export
(`flag_eval.py`). It does not read `writeragent_debug.log`. The oracle
CLI can also score a standalone `.odt` plus `writeragent_debug.log`.

Hard gate in [`rubric.md`](rubric.md): executed python
specialized path, `delegate_tool_domains` including shapes,
`run_venv_python_script`, and a page-scale composite of stripe-like
rects (some star-like or canton shapes if present). Group /
`shape_group` is a **bonus** (Writer `ShapeCollection` bug, #927).

**Calibration:** gpt-oss-**20b** on latest master / #926 already
succeeds path-wise on this Ask. The flag is recognizable and the stars
are imperfect. That almost-flag is a good matrix-floor outcome. Do not
require a perfect 50-star canton for HAPPY / pass. Messy or
under-counted stars are soft partial credit. Fail only the wrong route
(images / PNG), no venv, a tiny ~1900 HMM speck, or a blank page.

Outer tool-loop rounds are a **recorded metric**, not a check. The
debug log’s last `Tool-calling loop START (max N rounds)` is the budget.
`Tool loop round N` lines (DEBUG, 0-based) after that START are the
rounds used. A missing line stays unset and does not fail.

## Board picture

`--score` copies `Thumbnails/thumbnail.png` out of the saved Writer
`.odt` to `preview.png` in the stamp. LibreOffice writes that thumbnail
on save, so each model entry gets a picture from the same file the
oracle already reads. A hand-built zip with no thumbnail leaves
`preview` unset. The hard gate stays the python path and the page-scale
stripes.

## Not changed

- String-harness dataset, prompts, and few-shots
- Everyday `chatbot.max_tool_rounds` default (15)
- Draw-primary process map

## Open

- The marker `"create_shape safe_create"` in `scripts/prompt_optimization/python_shapes_flag_oracle.py` matches no log line `[4785]`.
