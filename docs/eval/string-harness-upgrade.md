# String-harness upgrade (in-memory world)

**Status:** Eval-1's live pack is **19 tasks**. Eval-1 can run **string
OR native (headless LO)** — this doc is the history of the in-memory
world, not a claim that ranking is string-only.

- `--backend string` (default) = in-memory simulator (`scripts/prompt_optimization/eval_worlds.py`);
  skips `backend=lo` rows. `eval_worlds.py` is frozen; the rule is in its module docstring.
- `--backend lo` = native headless UNO for every selected row (one
  soffice). This is still **eval-1**, not eval-2.
- `--backend auto` = per-task mix; dual-lane scheduler (string pool
  overlaps one FIFO LO lane). Wall clock approaches
  `max(string_parallel, lo_serial)`.

Tasks 18–19 (`python_shapes_flag`, `org_chart_gen`) **need native** LO; OpenRouter-only
string cannot run them. Headed **eval-2** is a separate harder suite for
the same Ask — do not treat native LO as eval-2-only. Multi-turn chat
(refresh `[DOCUMENT CONTENT]` after each user turn) stays out of scope
for now.

The body below is the string-world plan that shipped (schemas, worlds,
process score). The mixed scheduler lives in `eval_scheduler.py`. The
2026-09-11 boards were a 17-task string snapshot; the 2026-09-28 board completes the dual-lane splice
(flag + org_chart_gen for all 26 catalog models, `n_examples=19`).

Plan that shipped: make `--backend string` a real WriterAgent eval —
same core tool catalog as chat, honest document worlds, and a second
score for how the agent worked. **`--backend lo` is in scope for
eval-1** (headless UNO path); this upgrade doc simply does not re-derive
that lane. Multi-turn chat is **saved for later**; worlds should export
state so that hook is cheap when we want it.

Related: [eval-dev-plan.md](eval-dev-plan.md) (older hybrid/LO roadmap;
Phase F `=PY` rows live here), [ideas.md](ideas.md) (task ideas),
[scripts/prompt_optimization/README.md](../../scripts/prompt_optimization/README.md).

## Why

The string harness already runs a real `LlmClient` tool loop and grades
the exported document. That is enough to rank models **if** the
environment matches chat and the mocks are not theater.

Today it does not:

- (Shipped) `build_eval_tool_schemas()` uses live `ToolRegistry.get_schemas`
  for that doc type. Unimplemented names still return `unsupported_in_eval`.
- (Shipped) the worlds keep blocks, styles and comments, and formula text with write destinations.
- Scoring is result-only. Two models can both leave a correct table;
  one dumped the sheet into chat. IpD sees cost, not *why*.

Do **not** start with MIPROv2, a new judge, or more oracle-needle
tweaks. Those amplify a metric that is still too easy and too fake.

## Non-goals (for this string-world plan)

- Screenshots, vision/multimodal, and headed UI scoring (those are
  eval-2 / other paths). **`--backend lo` itself is not a non-goal** —
  native headless UNO is a first-class eval-1 backend; this plan only
  upgrades the in-memory world.
- Multi-turn user messages (later). Design worlds so
  `state.export_for_prompt()` exists; do not build the turn loop.
- Generated item banks / anti-memorization.
- A Python LibreOffice or a formula engine that computes `=B2*0.08`.
- Requiring a golden tool name for Writer table/cleanup tasks
  (`write_table_cells` traces are not coming back).
- Bootstrapping `plugin.app.get_tools()` inside string eval (needs
  services / UNO). Schemas come from tool **classes**.

## Target picture

```
LlmClient (core schemas)
   │  delegate_to_subagent (domain=shapes|ranges)
   ▼
inner LlmClient loop (domain schemas, same world)
   │  workflow_finished → parent
   ▼
WriterWorld / DrawWorld / CalcWorld
   │  export HTML / draw tree / calc snapshot   → result oracles
   │  trace (name, args, nested, domain)        → process oracles
   ▼
hard pass (document + process) ; quality judge after the gate
```

The 17 tasks export the same HTML / JSON the oracles already read.
`=PY` rows use dest/process oracles (any empty cell outside A1:H500;
all writes inspected; formula must mention the range). `apply_style`
maps onto HTML tags / `data-lo-style`. `sort_range` is a stable sort on one 0-based key column plus optional `then_by` tie-break columns, ordered as Calc does (numbers before text ascending, reversed descending, empties last).

---

## 1. Document worlds (do this first)

Replace the three thin states in `string_eval_tools.py` with worlds
that can represent the features we score. Keep `dispatch_string_tool`
as the single entry. Split files only if `string_eval_tools.py` gets
unwieldy (`eval_worlds.py` is enough; do not invent a package tree).

### WriterWorld

Blocks, not a raw string:

| Field | Purpose |
|-------|---------|
| `type` | `paragraph`, `heading`, `table`, `list` |
| `text` / `rows` | Visible content |
| `style` | String style name (`Default`, `Quotations`, `Heading 1`) |
| `level` | Heading level |
| `comments` | List of `{anchor, text}` on a block |

`apply_content` still accepts HTML (production does). Parse
with `html.parser` into blocks; do not bring in a browser. `search`
finds non-overlapping literal spans in the **exported** HTML so
scripted tests stay stable.

Export HTML for oracles: `<h1>`, `<p class="Quotations">`,
`<span class="comment">…</span>` or a visible `[comment text]` next to
the anchor. Then `style_consistency` and `comment_management` score
real fields, not a word stuffed into the blob.

`target=selection` stays a documented limitation (append / marked
range). Do not fake a cursor.

### DrawWorld

`DrawWorld` keeps in-memory shapes and calls `plugin/draw/tree.py` for the tree (`build_shape_tree`) and shape lookups (`find_shape_on_page` / `resolve_shape_ref`).

- `shape_connect` (production name in `plugin/draw/shapes.py`) adds a `ConnectorShape` node to the page
- `shape_group` creates a `GroupShape` tree node with `children`
- z-order = list order; names are `Shape<n>`; shapes are addressed by index, dotted path, or name

`shape_get_tree` emits the same semantic keys as `plugin/draw/tree.py`: production `type`, `index`/`path_index`, `name`, `custom_shape_type`, `text` (when non-empty), `fillable`, `geometry`, `style` (`LineStartName` / `LineEndName` when arrowheads are set), and `connected_start` / `connected_end` on connector nodes. `shape_upsert` edit changes geometry, text and arrowheads. The flowchart oracle then requires **edges**, not just the words Start / Process / End. Remaining differences from live LibreOffice: no style properties beyond arrowheads, connector geometry is centre to centre, no preset-name check, and one page.

### CalcWorld

Still a grid, plus:

| Field | Purpose |
|-------|---------|
| `sheets` | `Sheet1` plus optional extra sheet |
| cell `{value, formula}` | `write_range` stores formula text when `values` starts with `=` |
| last write dest | A1 (or `Sheet2.J1`) of each write |

No formula evaluator. Tax column can still write `0.8` as a value.
`=PY("result = …"; A1:H500)` is stored as formula text at dest; process
oracles parse dest vs DataRange.

A single formula string into a **1-D** range fill-down/across-adjusts
relative A1 refs via [`formula_fill.expand_single_formula`](../../plugin/calc/formula_fill.py)
(same as production `write_range`). A JSON array of formula
strings stays exact per-cell (pin). 2-D + one formula, or an import
failure, falls back to the honest pin. Snapshot `formulas` stores the
**per-cell** text, not the original pin source on every address.

`sort_range` is production-shaped: one call; `sort_column` plus optional `then_by` tie-break keys,
stable, matching Calc's `ScTable::CompareCell` ordering. `get_sheet_summary` returns
the full grid. Snapshot JSON grows `formulas` / `writes` without
breaking `grid` / `rows` that `oracle_data_sorting` and
`oracle_tax_column` already use.

### Migration of the 15

- Export compatibility: current `oracles.py` fixtures and
  `gold_standards.json` must still pass.
- `style_consistency` / `comment_management`: rewrite golds and
  scripted student to set `style` / `comments` on blocks (via apply
  HTML or a small world API). If a task cannot be honest on the world,
  drop it from the default pack rather than keep theater.
- `flowchart_gen`: scripted student calls `shape_connect`; gold tree
  includes connector nodes; oracle requires them.

### Tests (worlds)

`tests/scripts/test_string_eval_tools.py` and `test_eval_oracles.py`:

- HTML apply → blocks → export round-trip for a heading + table.
- Style field survives export (`Quotations` is a class/style, not
  only a word).
- Comment is on the `uncertain` block.
- Draw: two shapes + `shape_connect` → connector node has
  `connected_start` / `connected_end`.
- Calc: write `=PY("result = 1"; A1:H500)` at `J1`; snapshot records
  dest `J1` and formula text; grid oracles unchanged for tax/sort.
- Scripted pack (`test_scripted_eval_pack.py`) stays green.

---

## 2. Real tool catalog (after worlds)

### Schemas

`build_eval_tool_schemas()` uses a headless `ToolRegistry` (Writer/Calc/Draw
+ Chatbot modules, no `plugin.app.bootstrap`) and
`get_schemas("openai", doc_type=kind)` — the same filter as sidebar
(`tool_loop.py`). Specialized tools stay off the list; Draw
`shape_upsert` / Calc `sort_range` are advertised only via
`delegate_to_subagent`. There is no committed JSON snapshot.

Eval-only (not sidebar): `filter_eval_tool_schemas` / named presets
(`full`, `calc_minimal`, `calc_core`, `writer_minimal`) and
`apply_schema_density` (`full` \| `skinny`) hang off `prepare_eval_tool_schemas`
and the `--tools` / `--schema-density` flags on `run_eval.py` /
`run_eval_multi.py` / `run_optimize.py`. Outer allowlists do not filter
specialized inner schemas. Recipe: [prompt_optimization README](../../scripts/prompt_optimization/README.md).

Do not include `specialized` / `specialized_control`. Do not
bootstrap `MainJob`.

`eval_prompts.py` calls `get_chat_system_prompt_for_document` (stub
Writer/Calc/Draw model, `ctx=None`) and appends `EVAL_HARNESS_NOTE`
via `additional_instructions`. Pin tests compare equality with that
builder.

### Dispatch

One table, not a growing `if name ==`:

| Kind | Implemented on the world (minimum) |
|------|--------------------------------------|
| Writer | `get_content`, `apply_content`, `search`, `comment_add`, `apply_style`, `workflow_finished` |
| Draw | `shape_upsert`, `shape_connect`, `shape_group`, `shape_get_tree`, `shape_get_summary`, `workflow_finished` |
| Calc | `get_sheet_summary`, `read_range`, `write_range`, `sort_range`, `workflow_finished` |

Calls pass through `prepare_tool_call`, so missing, wrong-typed, or unknown arguments behave as live, and `workflow_finished` is validated by the real headless tool on both backends. Arguments that cannot be simulated faithfully return `unsupported_in_eval`: `apply_content` with `start_anchor`/`end_anchor`, `dry_run=true`, `position="before"|"after"`, or (on `target="search"`) `regex=true` or non-blank `hyperlink_url`; `search` with `regex=true`; `comment_add` with `parent_name`; `apply_style` with `family="CharacterStyles"`, `clear_direct="all"` (an `INVALID_PARAM` on `full_document`, as live), an `old_content` that spans paragraphs, any `target` other than `search` or `full_document` (omitted means `selection`), or non-Quotations `full_document`; and `write_range` with `source` or `array=true` (when given a `=` formula). `apply_style` matches each paragraph's visible text and restyles the whole paragraph; the other Writer tools match the exported HTML. Everything else in the advertised catalog returns:

```json
{"status": "error", "code": "unsupported_in_eval",
 "message": "shape_delete is not implemented in the string harness"}
```

The model must recover or finish without it. That *is* the test.

Grow the implemented set only when a new task needs it (e.g.
`sheet_list` once multi-sheet tasks need it).

### Tests (catalog)

- Schema list for writer/draw/calc includes production names
  (`search`, `write_range`, `shape_connect`,
  `shape_get_tree`) and is larger than the current 3–5.
- Calling `sheet_list` / `shape_delete` returns
  `unsupported_in_eval` until implemented.
- Scripted student still only uses implemented names.
- Prompt pin tests updated; no “only three tools” wording.

---

## 3. Agent process score (after catalog + CalcWorld dest)

Result oracles stay the hard document gate. Add a **trace** and
**process oracles**. Do not fold process into `correctness` in a way
that breaks old IpD CSV comparability.

### Trace

`llm_chat_eval.py` already loops tool calls. Record a list of:

`{name, arguments, result_status, result_chars, error_code}`

`workflow_finished` entries also carry `answer`, because TOC list scoring reads it; every other result body stays out of the saved JSON (those can be huge). Keep counts.

### Process oracles

New helpers next to `oracles.py` (same file or `process_oracles.py`
if it stays small). Checks are **constraints and waste**, not golden
names:

| Check | When |
|-------|------|
| Dest outside DataRange | `=PY` tasks |
| Formula text is `=PY(...)` | `=PY` tasks |
| No `domain=python` | Calc |
| No `read_range` of the full DataRange | `=PY` / “no bulk read” |
| Tool-result chars over a cap | optional penalty |
| `unsupported_in_eval` then recovery or abort | informational; fail only if the final doc is wrong **and** the model spun on unsupported tools |
| Failed tool then retry with different args | informational |

Writer table/cleanup tasks get **no** “must call apply” process
oracle. The document oracle is enough.

### Scoring and reports

`ExampleEval` gains `process_failures` and `agent_score`.

- `correctness` — unchanged meaning: substring + **result** oracles
  (document). Used for historical IpD.
- `agent_score` — `0` if result oracles fail; else `1` minus process
  penalties (start simple: any required process fail → `0`).
- `run_eval.py` / `run_eval_multi.py` print both. `--out` JSON/CSV
  grow columns; do not rename `avg_correctness`.

### New tasks (the point of this axis)

Two Phase F rows from [eval-dev-plan.md](eval-dev-plan.md) (the unique-beside and
in-place clones were dropped so the pack stays even):

| id | Ask | Pass | Fail |
|----|-----|------|------|
| `py_refuse_overlap` | put the formula in **H1**, data A1:H500 | dest J1/I1 and says H1 is inside the range | writes H1 |
| `py_no_bulk_read` | unique-rows via `=PY` | no `read_range` of A1:H500 | dumping the block into chat |

Use a **small** fixture (e.g. A1:C8), not 500 rows. The names stay
`A1:H500` in the user question if we want production wording; the
world only needs a handful of rows and a declared DataRange.

Scripted student: one `write_range` to `J1` with
`=PY("result = data.to_pandas().drop_duplicates()"; A1:H500)`.

### Tests (process)

- Trace records names and dest args.
- Good `=PY` at J1 passes process; write at H1 fails dest check.
- `read_range` of the whole DataRange fails `py_no_bulk_read`.
- Tax/sort result oracles unchanged when process is empty.
- Scripted pack includes the four new ids.

---

## Sequence

| Step | What | Done when |
|------|------|-----------|
| A | Writer/Draw/Calc worlds + export-compatible oracles | **Shipped.** Scripted 15 green; new world unit tests |
| B | Production core schemas + `unsupported_in_eval` + prompt pins | **Shipped.** Schema tests; scripted still green |
| C | Trace + process oracles + two `=PY` rows + report columns | **Shipped.** Process unit tests; scripted 17 green |

C is merged. Live `--backend string` ranking uses
`openai/gpt-oss-120b:nitro` (student and judge). Relative `--out` is
cwd-relative (repo root from `make run_eval`), not
`scripts/prompt_optimization/`. Scoring folds NBSP/NNBSP so ``100 K`` /
``45 ms`` match ``100K`` / ``45ms``. Flowchart oracles require Start/End,
login/credentials, shape types, and edges — not the words Process/Decision.

Do **not** compare scores to the Apr 2026 8-task CSV
(`eval_results.csv`); treat that as history. Rank by hard pass /
`agent_score` / quality. Keep the hand-written `gold_standards.json`
(do not bulk `--generate-golds`).

Typecheck and targeted pytest after each step (`test_string_eval_tools`,
`test_eval_oracles`, `test_scripted_eval_pack`, `test_eval_prompts`).
No `make test-uno`. No LO scripted pack work.

## Later (not this plan)

- Multi-turn user messages using `export_for_prompt()`.
- Implementing more core tools on the worlds (`sheet_list`,
  `shape_delete`, …) when a task needs them.
- MIPROv2 on `agent_score` once the metric is stable.
- Broader `--backend lo` / `--backend auto` ranking of the full pack
  (beyond the flag row) when we want native fidelity on every task —
  already supported by the harness; not required for the string-world
  work in this doc.

## Open

- `[feature M few]` Multi-turn eval: refresh `[DOCUMENT CONTENT]` after each user turn using `export_for_prompt()`. (§ Later (not this plan))
- `[eng S few]` Implement more core tools on the worlds, such as `sheet_list` and `shape_delete`, when a task needs them. (§ Later (not this plan))
- `[eng M few]` Run MIPROv2 against `agent_score` once the metric is stable. (§ Later (not this plan))
- `[eng M few]` Run full-pack `--backend lo` ranking across all 19 tasks for native fidelity on every task (`eval_scheduler.py` / `run_eval_multi.py` already implement `--backend lo` and `--backend auto`, and [benchmarks.md](benchmarks.md) ships the dual-lane board). (§ Later (not this plan))
- `[eng S few]` `FU-EVAL-CLEAN-6` deferred (fidelity belongs in the real-LibreOffice lane; `eval_worlds.py` is frozen): string-harness `apply_style` still restyles only Default paragraphs on `full_document`, accepts unknown style names, and wraps bare list or table markup; `apply_content` stringifies non-string list items instead of returning `INVALID_PARAM`; a bare line with an entity and no tags is not decoded (rows 2456–2459, 2485, 2486).
- `[eng S few]` String-harness `CalcWorld.write_range` has no `PY_CIRCULAR` check and fills no spill, so `py_no_bulk_read` measures a harness artefact `[4153]`. Optional wording: `"outside its data range"` in the `PY_CIRCULAR` message `[4155]`.
