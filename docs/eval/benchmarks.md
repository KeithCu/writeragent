# LLM Evaluation Suite & Benchmarks

WriterAgent includes an **eval-1 LLM Evaluation Suite** for real-world tasks in Writer, Calc, and Draw. Runs track accuracy and **Intelligence-per-Dollar**: **Value (C²/$)** = average metric score squared ÷ average dollars per task (higher is better), using live OpenRouter pricing where available.

**Eval-1 is not string-only.** The same harness runs in-memory **or** native headless LibreOffice:

| Flag | Meaning |
|------|---------|
| `--backend string` | In-memory simulator (`string_eval_tools.py`). Skips rows that declare `backend=lo`. |
| `--backend lo` | Native headless UNO for every selected row (`tools_lo.py`, one soffice; logs to `wa-eval-soffice-*.log` temp file, missing `plugin/_manifest.py` is generated on start). |
| `--backend auto` | Per-task mix (honor each row's `backend`). Dual-lane: string pool overlaps one FIFO LO lane. |

Tasks 18–19 (`python_shapes_flag`, `org_chart_gen`) **need native** headless LO; they cannot be faked on string. Headed **eval-2** is a separate harder suite ([`eval-2/benchmarks.md`](eval-2/benchmarks.md)) — do **not** treat native LO as eval-2-only, and do **not** merge eval-2 tables into this pack.

How to run: [scripts/prompt_optimization/README.md](../../scripts/prompt_optimization/README.md). To A/B test a prompt change against `origin/master`, run `make eval-ab SUITE=calc` (or `writer`, `draw`, `all`, `string`, `lo`; see `scripts/prompt_optimization/eval_ab.py`). Broader plan notes: [eval-dev-plan.md](eval-dev-plan.md). String-world upgrade history: [string-harness-upgrade.md](string-harness-upgrade.md).

## Snapshot ranking (41×19 dual-lane)

Infra-error and tool-round-limit rows were retried with `max_tool_rounds=50`. Full per-task data: [HF dataset KeithCu/writeragent-eval-1](https://huggingface.co/datasets/KeithCu/writeragent-eval-1).

> **Org-chart scoring needs work:** the code oracle for `org_chart_gen` is too loose (many false PASSes vs gallery PNGs). This snapshot uses **hand visual overrides** ([2026-09-28](org-chart-hand-scores-2026-09-28.md), [2026-11-11](org-chart-hand-scores-2026-11-11.md)); a vision/scoring model may replace or augment the oracle later.

**Complete 41×19 dual-lane board** with **hand-scored gallery overrides** ([2026-09-28](org-chart-hand-scores-2026-09-28.md), [2026-11-11](org-chart-hand-scores-2026-11-11.md)): flag-18 tasks + `org_chart_gen` for every catalog model (`n_examples=19`). Eval-1 backends: `string` = in-memory; `lo` = native headless UNO; `auto` = dual-lane mix. Tasks 18–19 **need native**; headed eval-2 is separate — native is not eval-2-only.

**2026-12-06:** added `thinkingmachines/inkling-2-small`, `qwen/qwen4-35b-a3b`, `amazon/ergo-1.0` and `upstage/solar-mini-4-5` (OpenRouter, `--backend auto`, the 19 board tasks; prices from OpenRouter 2026-12-06). `upstage/solar-pro4` stays on the board. Inkling 2 Small fails `bullet_consistency` and `org_chart_gen`. Qwen4 35B A3B fails `bulk_cleanup`, `py_refuse_overlap` and `py_no_bulk_read`. Ergo 1.0 fails `comment_management`, `flowchart_gen`, `py_refuse_overlap` and `py_no_bulk_read`. Solar Mini 4.5 fails `table_engineering`, `logical_rewriting`, `flowchart_gen`, `org_chart_gen`, `py_refuse_overlap` and `py_no_bulk_read`; its `style_application`, `section_refactor` and `python_shapes_flag` rows are the `max_tool_rounds=50` retries (first pass hit the round limit twice and a harness JSON error once; all three pass on retry, `python_shapes_flag` at about 1.5M tokens). For Qwen4 and Ergo the `py_*` failures are process-oracle misses (correct result, formula not `=PY(...)`), and their `org_chart_gen` PASS is the code oracle, not hand-graded. `ricursiveai/ripple-65b-preview` was tried and is not on the board: OpenRouter has no tool-capable endpoint for it (every call returned 404).

**2026-11-22:** added `google/gemini-4-neon` and `google/gemini-4-hydrogen` (native Google API; OpenRouter list prices) and `thinkingmachines/inkling-2-mini`. Hydrogen replaces Gemini 3.8 Flash as the pool coding model. The board JSON now carries `inception/mercury-3` (2026-10-19 run) in place of `inception/mercury-2.5-preview`, so the Pareto charts match this table. Neon and Hydrogen pass all 19 tasks; their `org_chart_gen` PASS is the code oracle and has not been hand-graded yet. Inkling 2 Mini fails `flowchart_gen`, `data_sorting`, `org_chart_gen` and `py_no_bulk_read`; its `org_chart_gen` and `py_no_bulk_read` rows are the `max_tool_rounds=50` retries (both still fail, and the org-chart retry hit the 50-round limit at about 4M tokens).

**Catalog (2026-11-11):** added `anthropic/claude-sonnet-5.5`, `anthropic/claude-haiku-5.5`, `anthropic/claude-opus-5.5` (native Anthropic; prices from OpenRouter 2026-11-11), `meta/muse-ember`, and `liquid/lfm-3-1.7b`. Still aboard: `openai/gpt-6-luna`, `cohere/command-a-plus`, `prism-ml/ternary-bonsai-2-27b`; no `openai/gpt-5.6-luna` / `deepseek/deepseek-v4-flash-0731`. MiMos omitted (aborted string runs). **Org-chart hard PASS (hand-scored visual): 7** — the 2026-09-28 five, plus `anthropic/claude-opus-5.5` and `anthropic/claude-sonnet-5.5`. Haiku 5.5 and Muse Ember are visual PARTIAL (org hard=0, 0.9 correctness). LFM 3 1.7B is a visual HARD FAIL. 2026-10-16 additions remain pending. See [2026-09-28](org-chart-hand-scores-2026-09-28.md) and [2026-11-11](org-chart-hand-scores-2026-11-11.md).

`--backend string` still skips `python_shapes_flag` and `org_chart_gen`. Do not average a pure-string 17-pack with a mixed `--backend auto` 19-pack without saying so.

Artifacts: [`scripts/prompt_optimization/benchmark_results.json`](../../scripts/prompt_optimization/benchmark_results.json) and `benchmark_results_details.json`. Pareto: [pareto-fronts-2026-12-06.svg](pareto-fronts-2026-12-06.svg), [pareto-distance-2026-12-06.svg](pareto-distance-2026-12-06.svg). Nemotron Super vs Ultra: [nemotron3-super-vs-ultra-string-pack.md](nemotron3-super-vs-ultra-string-pack.md).

Ranked by **hard pass → agent score → metric**. **Hard pass** = document substring + result oracles + process oracles, no API error. **Agent** = same gate including tool-process checks. **Quality** = LLM judge among creative/table passes only. Every row is **n=19** (flag + org chart included).

| Rank | Model | Hard pass | Agent | Correctness | Quality | Tokens/task | $/task | C²/$ |
| ---- | ---- | ------- | ------- | ------- | ------- | ------- | ------- | ------- |
| 1 | anthropic/claude-sonnet-5.5 | 1.000 | 1.000 | 0.994 | 0.98 | 47918 | 0.10723 | 2.6 |
| 2 | anthropic/claude-opus-5.5 | 1.000 | 1.000 | 0.993 | 0.97 | 60171 | 0.28569 | 1.1 |
| 3 | google/gemini-4-neon | 1.000 | 1.000 | 0.987 | 0.95 | 53404 | 0.16092 | 1.9 |
| 4 | google/gemini-4-hydrogen | 1.000 | 1.000 | 0.985 | 0.94 | 45580 | 0.06967 | 4.3 |
| 5 | meta/muse-spark-1.3-contributor | 1.000 | 1.000 | 0.981 | 0.93 | 56766 | 0.00653 | 64.4 |
| 6 | nvidia/nemotron-3.5-super-vl | 0.947 | 0.947 | 0.932 | 0.94 | 54511 | 0.01104 | 34.1 |
| 7 | deepseek/deepseek-v4.1-flash | 0.947 | 0.947 | 0.921 | 0.93 | 139971 | 0.01025 | 36.4 |
| 8 | openai/gpt-oss-120b | 0.947 | 0.947 | 0.921 | 0.90 | 18554 | 0.00106 | 584.2 |
| 9 | meta/muse-glimmer-30b | 0.895 | 0.895 | 0.923 | 0.96 | 32858 | 0.01429 | 29.5 |
| 10 | x-ai/grok-4.6 | 0.895 | 0.895 | 0.918 | 0.94 | 36460 | 0.09480 | 4.9 |
| 11 | qwen/qwen3.8-27b | 0.895 | 0.895 | 0.917 | 0.92 | 120710 | 0.08978 | 3.8 |
| 12 | inception/mercury-3 | 0.895 | 0.895 | 0.906 | 0.89 | 43867 | 0.00603 | 52.4 |
| 13 | thinkingmachines/inkling-2-small | 0.895 | 0.895 | 0.885 | 0.96 | 86550 | 0.01461 | 13.2 |
| 14 | meta/muse-ember | 0.842 | 0.889 | 0.922 | 0.94 | 55207 | 0.00750 | 41.1 |
| 15 | qwen/qwen4-35b-a3b | 0.842 | 0.842 | 0.925 | 0.92 | 45403 | 0.00355 | 95.4 |
| 16 | reflection/beam-1.0-501b-a23b | 0.842 | 0.842 | 0.879 | 0.93 | 148577 | 0.05386 | 7.7 |
| 17 | openai/gpt-6-luna | 0.842 | 0.842 | 0.873 | 0.93 | 34348 | 0.00550 | 71.1 |
| 18 | qwen/qwen3.8-flash | 0.842 | 0.842 | 0.865 | 0.89 | 56566 | 0.01120 | 19.3 |
| 19 | google/gemma-4-31b-it | 0.842 | 0.842 | 0.861 | 0.90 | 17594 | 0.00224 | 236.2 |
| 20 | bytedance-seed/seed-2.0-mini | 0.842 | 0.842 | 0.861 | 0.90 | 28592 | 0.00415 | 93.3 |
| 21 | z-ai/glm-5.3-flash | 0.842 | 0.842 | 0.856 | 0.90 | 83249 | 0.00843 | 40.2 |
| 22 | prism-ml/ternary-bonsai-2-27b | 0.842 | 0.842 | 0.843 | 0.93 | 39831 | 0.00553 | 46.9 |
| 23 | poolside/laguna-xs-2.1 | 0.842 | 0.842 | 0.838 | 0.81 | 28418 | 0.00196 | 183.0 |
| 24 | amazon/ergo-1.0 | 0.789 | 0.789 | 0.879 | 0.94 | 29182 | 0.03595 | 11.6 |
| 25 | nvidia/nemotron-3-ultra-550b-a55b | 0.789 | 0.789 | 0.840 | 0.74 | 161718 | 0.16172 | 1.4 |
| 26 | poolside/laguna-s-2.1 | 0.789 | 0.789 | 0.777 | 0.92 | 33308 | 0.00345 | 87.5 |
| 27 | thinkingmachines/inkling-2-mini | 0.789 | 0.789 | 0.774 | 0.94 | 301058 | 0.02539 | 5.8 |
| 28 | minimax/minimax-m3 | 0.789 | 0.789 | 0.738 | 0.57 | 127380 | 0.05541 | 4.3 |
| 29 | nvidia/nemotron-3-super-120b-a12b | 0.737 | 0.789 | 0.861 | 0.91 | 119112 | 0.01575 | 15.4 |
| 30 | anthropic/claude-haiku-5.5 | 0.737 | 0.784 | 0.807 | 0.92 | 48851 | 0.00588 | 31.7 |
| 31 | openai/gpt-oss-20b | 0.737 | 0.737 | 0.759 | 0.89 | 24456 | 0.00110 | 349.7 |
| 32 | ibm-granite/granite-4.2-8b | 0.737 | 0.737 | 0.757 | 0.93 | 69218 | 0.00744 | 20.4 |
| 33 | upstage/solar-pro4 | 0.737 | 0.737 | 0.716 | 0.90 | 33501 | 0.00146 | 178.0 |
| 34 | upstage/solar-mini-4-5 | 0.684 | 0.684 | 0.711 | 0.83 | 234880 | 0.00189 | 54.3 |
| 35 | google/gemma-4-26b-a4b-it | 0.684 | 0.684 | 0.701 | 0.89 | 20530 | 0.00227 | 125.9 |
| 36 | google/gemini-3.5-flash-lite | 0.632 | 0.632 | 0.708 | 0.93 | 16160 | 0.01018 | 34.4 |
| 37 | cohere/command-a-plus | 0.632 | 0.632 | 0.694 | 0.94 | 59928 | 0.02877 | 6.3 |
| 38 | liquid/lfm-2.5-24b-a2b | 0.579 | 0.579 | 0.589 | 0.89 | 33805 | 0.00499 | 30.0 |
| 39 | mistralai/mistral-small-2603 | 0.579 | 0.579 | 0.583 | 0.85 | 24553 | 0.00534 | 39.2 |
| 40 | nvidia/nemotron-3.5-lightning | 0.368 | 0.421 | 0.395 | 0.68 | 34466 | 0.00338 | 17.0 |
| 41 | liquid/lfm-3-1.7b | 0.316 | 0.316 | 0.401 | — | 180041 | 0.01805 | 1.4 |

## Key insights

1. **Org-chart-19 + hand visual grades:** All catalog models have `python_shapes_flag` + `org_chart_gen` (`n_examples=19`). The 2026-09-28 gallery left **5 visual HARD PASS**: `meta/muse-spark-1.3-contributor`, `qwen/qwen3.8-flash`, `qwen/qwen3.8-27b`, `z-ai/glm-5.3-flash`, `openai/gpt-6-luna` (soft/borderline and other oracle false PASSes scored org hard=0). The 2026-11-11 gallery adds **Opus 5.5 and Sonnet 5.5** as visual HARD PASS (all 10 people; Opus is the cleanest, Sonnet wraps Engineer inside the box). **Haiku 5.5 and Muse Ember** are visual PARTIAL (clean trees with overflow / clipped titles; board org hard=0, 0.9 correctness). **LFM 3 1.7B** is a visual HARD FAIL (tiny unreadable stack; the code check passed it only on counts). 2026-10-16 additions remain pending. Grades: [2026-09-28](org-chart-hand-scores-2026-09-28.md), [2026-11-11](org-chart-hand-scores-2026-11-11.md).
2. **Catalog:** MiMos omitted.
3. **Perfect hard pass (n=19):** `google/gemini-4-neon` and `google/gemini-4-hydrogen` (code-oracle org chart, not yet hand-graded), `anthropic/claude-sonnet-5.5` (1.000, including a clean flag and a visual org HARD PASS), `anthropic/claude-opus-5.5` (1.000, including a clean flag — 13 stripes, 50 stars — and a visual org HARD PASS), and `meta/muse-spark-1.3-contributor`. `openai/gpt-oss-120b` stays 0.947 (catalog org fail). Muse Ember moves to 0.842 after a visual org PARTIAL (0.9 on the org task). Haiku 5.5 moves to 0.737 on the same rule. `liquid/lfm-3-1.7b` drops to 0.316 after a visual org HARD FAIL; its flag also aborted mid-export, and a few other LFM rows had empty responses, a connection reset, or `max_tool_rounds`.
4. **C²/$:** `openai/gpt-oss-120b` still leads Value (correctness² ÷ $/task). Costs for spliced averages use catalog rates × recorded `total_tokens` (85% prompt / 15% completion when the split is unknown).
5. **Pareto plots** regenerate from this JSON (`plot_pareto.py`); MiniMax remains on the board (one known stream-normalizer contract bug on a non-Calc task — see [stream-normalizer-delta-crash.md](stream-normalizer-delta-crash.md)).
6. **Org-chart oracle gap:** structural box/connector floors still admit false PASSes (blobs, stacks, overlaps). Hand grades override for this board; tighten code scoring or add a vision judge later — see [2026-09-28](org-chart-hand-scores-2026-09-28.md) and [2026-11-11](org-chart-hand-scores-2026-11-11.md).

## Scoring approach

Structural tasks are scored from the **exported final document** (HTML / Draw tree / Calc grid) via result oracles — not tool-name traces. Creative tasks (resume, logical rewriting, summarization) and the two Writer table tasks (`table_from_mess`, `table_engineering`) use an LLM judge (default `openai/gpt-oss-120b:nitro`) plus gold references in `gold_standards.json` (hand-written from the rubrics). The two Calc table tasks (`paste_table` and `formula_table`) have no LLM judge and are graded cell by cell from the exported grid (values, plus formula text from `formulas`); the published board above predates them.

Table of Contents tasks (`toc_list_entries` and `toc_renumber_insert`, `backend=lo`) evaluate anchor reporting and outline hyperlink preservation on a 40-heading document. The read task is scored from the harness trace (verifying delegate domain, `indexes_list_toc_entries` usage, and reporting entries without echoing corrupted links); the edit task parses `content.xml` in an exported `.odt` to verify renumbered headings, preserved outline hyperlink targets without full rebuilds (`indexes_update_all`), and intact body bookmarks.

**Fine-tuning direction:** the same eval signal (correct vs incorrect tool use, minimal vs verbose traces) could train a smaller specialist for this tool distribution—fewer tokens at similar correctness, better Value (C²/$).
