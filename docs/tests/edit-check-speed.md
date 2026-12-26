# Edit-check speed on big Writer documents

**Recommendation:** Run `tests/edit_checks/run.py` inside LibreOffice via a Python `XJob` + `AsyncCallback` (external worker keeps watchdog and JSONL), then batch/deduplicate Writer snapshot calls and drop redundant snapshots in `runner.py`/`core.py`. This cuts a 2,300-paragraph / 150-table edit from ~160–290 s to **~3.9 s** projected (~1.5 s/edit in 5-edit chains, also projected) with **zero lost coverage**. Reject `.fodt` snapshots and style-skip heuristics.

## Measured times

These are the measurements taken before job 2 ([after](#job-2-result)). Built and timed by [`tests/edit_checks/bench_speed.py`](../../tests/edit_checks/bench_speed.py) on LibreOffice `26.8.3.1` (`Intel Core Ultra 7 258V`). Documents (no real files): **Small** `basic_document` (27p/2t), **Medium** 354p/5t (292 body + 58 cell), **Big** 2,307p/150t (560 body + 1,740 cell). URP is single-sample; in-process snapshots are medians of 3 warm alternating pairs on bare headless `soffice`.

|Approach|Metric|Small|Medium|Big|
|---|---|---:|---:|---:|
|**Baseline (URP)**|1 snapshot (`styles`/`body+rest`)|1.73s (0.74/0.99)|9.47s (0.74/8.73)|60.72s (0.88/59.84)|
||Save+reopen+read `.odt`+`.docx` (I/O)|5.00s (0.71)|16.13s (0.82)|172.05s (1.22)|
||1 edit (`check_edits`, reused base)|8.34s|35.10s|~293s¹|
|**1. In-process**|1 warm snapshot (`styles`/`body+rest`)|0.046s (0.023/0.022)|0.331s (0.026/0.305)|1.576s (0.044/1.532)|
||Save+reopen+read both (I/O)|0.99s (0.61)|1.72s (0.70)|4.95s (1.01)|
||1 edit (measured, 0 failures)|1.00s²|2.10s²|8.34s²|
|**2. `.fodt` file**|Export+parse URP (in-proc)|0.043s (0.034)|0.064s (0.063)|0.449s (0.246)|
||Save+reopen+`.fodt` both|0.80s|0.96s|1.81s|
|**3. `IsPhysical`**|Styles only (20–24/184, URP/in-proc)|0.25/0.008s|0.54/0.008s|0.82/0.008s|
|**5. Fewer calls**|1 snapshot (URP / warm in-proc)|1.46/0.033s|5.83/0.132s|41.66/0.676s|

¹ Projected (`2×snap+save_both`); calmer URP run was 41.39s snap, 78.87s `save_both` (~162s/edit). ² Bare `soffice` (`2.31/2.47/10.38s` under load).

Combined **1+5** cuts `save_both` to `0.68/0.97/2.37s` and 1 edit to `~0.8/~1.3/~3.9s`; adding **5-edit chaining (4)** reaches `~0.25/~0.45/~1.5s`/edit. The combined 1+5 and 5-edit figures are projected, not run: `save_both` is `.odt` I/O plus `.docx` I/O plus two fast snapshots, using the original document's snapshot time for both reopened files, and the per-edit chain figures come from the formula in section 4. Big `.odt`+`.docx` I/O is only `1.0–1.3s` (>99% of URP time is IPC).

## Ideas and what each gives up

### 1. Inside LibreOffice — **Keep (primary win)**
Activating a Python UNO `XJob` (`com.sun.star.loader.Python.activate`) on the VCL thread via `AsyncCallback` ([`redlined_contract_bench.py`](../../tests/writer/redlined_contract_bench.py)) speeds snapshots **29–39×** with **0 diffs** vs URP. On bare headless `soffice` (no OXT), Python starts on the URP thread (`pythonInit`, `pyuno/source/loader/pyuno_loader.cxx:198`) and PyUNO creates a new thread state per upcall (`PyThreadAttach`, `pyuno/source/module/pyuno_runtime.cxx:966-989`), so every `notify()` runs on a fresh `_DummyThread` and must call `install_from_environ(designated=threading.current_thread())` before `app.bootstrap`/tools. Keep the activated shim `@dataclass`-free (`pythonloader.py` omits `sys.modules`, breaking Python 3.14 `dataclasses`).

**Runner & trade-offs:** `run.py`'s external worker stays supervisor (`_NativeTestWatchdog`, `worker-N.jsonl`) and calls `XJob.execute()` **once per sequence** (doc/baseline stay in `soffice`), keeping per-sequence timeouts and crash isolation (`DisposedException` → `worker` + `not_run`). Lost: URP-only cross-thread release bugs (`SwXRedline::~SwXRedline`, `OnCopyTo` deadlocks — in-process matches production, CI stays on URP, `run.py` keeps `--urp`), VCL event pumping during `notify()` (fine headless), and `.venv`-only packages (must run in the external worker on saved paths).

### 2. From `.fodt` file — **Reject**
`isModified()` stays false, **but** flat XML export materializes paragraph style `Comment` on `basic_document` and adds a `Sort shapes` undo step when a draw shape is present. Dealbreakers (for only ~0.4s over 1+5 on Big): shares `SwXMLExport` with `.odt` (save-check circularity); omits rendered `ListLabelString`, evaluated `Section.IsCurrentlyVisible`, and effective inherited properties without reimplementing ODF inheritance/units; and clean edit+undo still mutates `<dc:date>`, `<meta:editing-duration>`, auto-styles, `officeooo:rsid`, and `xml:id`. Only `.fodt` sees fields outside `roundtrip.py` allowlists (body paragraph borders, `loext:theme-color`, hyphenation), direct-vs-inherited auto-styles, and full `<text:tracked-changes>`.

### 3. Only what can have changed (styles) — **Reject skip heuristic**
No UNO check is trustworthy: `SwXStyle` (`sw/inc/unoxstyle.hxx:126-160`) and `SwXStyleFamily` (`sw/source/core/unocore/unostyle.cxx:651-661`) listeners are stubs; `SfxHintId::StyleSheetModified` is C++-only; `getElementNames()` misses in-place edits; `UndoManager` titles miss `UndoLock`/compound undo; `allowed.parts` blinds `neighbours`. `IsPhysical`-only skips unused built-ins (except `CharacterStyles/Standard`, hardcoded `false` at `unostyle.cxx:2149-2152` even when mutated, and reads materialize via `PrepareStyleBase`), saving only ~15–36 ms in-process where full styles take 23–44 ms.

### 4. Fewer snapshots — **Keep zero-loss reuse; chain for bulk sweeps**
- *Zero-loss:* In `runner.py` (6→4 snaps), pass `initial_snapshot=base_open` **when there are no setup calls** (matching `effective_saved`) and reuse `check_edits`'s `undone` check in `_needs_doc_rebuild`; skip `saved_base` in `core.py` on `expect_refused=True`.
- *Trades:* Skipping `reset_doc()` after clean undo carries unseen state (`blind_spots.py`) and the redo stack into the next sequence, breaking standalone `(actions, seed)` replay — restrict to real files where reload dominates. Chaining $k$ edits amortizes save+undo to $1+3/k$ snaps and $2/k$ I/O per edit, trading per-edit attribution for bisect on failure. Never drop `undone`, `.odt`, or `.docx`.

### 5. Fewer UNO calls — **Done (~1.4–2.5× warm in-process)**
Only `SwXParagraph`, `SwXTextPortion`, `SwXTextCursor`, `SwXStyle`/`SwXPageStyle`, and `SwXTextSection` implement `getPropertyValues`; **`SwXTextTable`, `SwXTextTableRow`, `SwXCell`, `SwXFrame`/`Graphic`/`Embedded`, `SwXTextField`, `SwXFootnoteProperties`, and `SwXTextColumns` do not** (`sw/inc/unotbl.hxx`, `sw/inc/unoframe.hxx`). `SwXTextTable::getDataArray()` (`unotbl.cxx:2295`) throws only on nested (split) tables (`SwTable::IsTableComplex()`, `swtable.cxx:1445`), returns the narrowest row's width on column-span merges (silently dropping cells), and returns only `double | str`.

Lossless cuts (1.4× small, 2.5× medium, 2.3× big warm in-process): (1) hoist `rows.getByIndex(i)` (6×→1×/row) and `rows.getCount()` in `_table`; (2) gate the 5 cell calls discarded by `visible_elements` (`getString`, `getFormula`, `getValue`, `getType`, `NumberFormat`) out of `writer_snapshot`; (3) single `portion.getString()` and `getPropertyValues` (+`TextSection`) when `include_direct=False`; (4) `info.getProperties()` once in `shape_entry`; (5) single-pass `writer_snapshot` reusing `PageStyles`, `DrawPage`, body handles, and comments. *Coverage note:* the three benchmark docs do not exercise draw shapes, text frames, embedded objects, sections, indexes, endnotes, ruby, or header/footer objects.

## Plan (two medium jobs, both done)

Job 1 is done: `run.py` runs inside LibreOffice by default ([how to run](edit-checks.md#two-ways-to-run)). One "replace a word" on the Big document took 9.2 s with `--files`.

Job 1 is done: `run.py` runs inside LibreOffice by default ([how to run](edit-checks.md#two-ways-to-run)). One "replace a word" on the Big document took 9.2 s with `--files`. Job 2 is open.

**Job 1 — Run `tests/edit_checks/run.py` inside LibreOffice (`XJob`):**
1. Add dataclass-free `tests/edit_checks/inproc_worker.py` (`open`/`run_sequence`/`close` on `AsyncCallback`), calling `install_from_environ(designated=threading.current_thread())` at the start of **every** `notify()`.
2. Wire `run.py` `_run_worker` to call `XJob.execute()` per sequence under `_NativeTestWatchdog` and JSONL flushing (keep `--urp` fallback). Keep `reset_doc()` on synthetic fixtures; skip reload after clean undo only on real files.
3. **Done when:** `run.py --each` matches `--urp` on Writer/Calc/Impress; timeouts record `timeout`; mid-bucket `soffice` death records `worker` + `not_run`; Big single edit completes in **< 15 s**.

<a id="job-2-result"></a>
**Job 2 — fewer UNO calls and fewer snapshots** is in `tests/writer/roundtrip.py`, `tests/edit_checks/writer.py`, `runner.py` and `core.py`. Big document, in-process, measured with `bench_speed.py --docs big --modes inproc`:

| | Before | After |
|---|---:|---:|
| 1 warm snapshot | 1.61 s | 0.66 s |
| 1 edit (`check_edits`, reused base) | 8.30 s | 4.60 s |

- `snapshot(..., cell_content=False)` leaves out each cell's text, formula, value and number format. The cell type stays, because `header_table_kinds` needs it.
- `snapshot(..., parts=SnapshotParts())` hands back the body elements, header and footer texts, draw-page shapes and comment fields, so `writer_snapshot` does not walk them again.
- `runner.py` takes four snapshots for a clean edit: after the edit, the two saved copies and after Undo.
- A call that is expected to be refused takes no saved base. If it succeeds anyway, `landed` fails and there is no save comparison for it.
