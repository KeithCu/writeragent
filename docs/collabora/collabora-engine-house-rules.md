# Collabora engine house rules for `=PY()` work

Core doc: read in full before touching Python compute code in Collabora Online/Office (`engine/scaddins/source/pythoncompute/`, `engine/sc/`, `kit/`, `wsd/`, `net/`). Role and domain cards live under [Specialized cards](#specialized-cards). History/rationale: [numpy-jailsafe.md](../scripting/numpy-jailsafe.md). Feature designs: [plot plan](../calc/collabora-engine-plot-plan.md), [spill plan](../calc/collabora-engine-spill-plan.md).

Source: Gerrit reviews by Michael Meeks, Tomaž Vajngerl, and Kohei Yoshida.

## 1. The shape, in one page

| Layer | Thread | Does | Does not |
|---|---|---|---|
| Compute service (Python, writeragent) | separate process, outside kit | Runs user code in sandboxed worker; dumps kit-safe JSON once (`status`, `result`, `error`, `stdout`, `images[]` with `format` and `data_b64`) and forwards bytes | Touch the document, run inside kit jail |
| coolwsd `DocumentBroker` | broker thread (`ASSERT_CORRECT_THREAD`) | Feature flag; parses `pythoncompute:` document frames in `handleInput` (no view session); drops duplicate in-flight/queued ids silently (a reply would finish the AddIn's waiting request); `http::Session` multipart POST (8 in flight/doc + FIFO; shared/reset: 1/doc); caps parts/responses at `max_payload_bytes`; replies via document-level `pythoncomputeresult:` | Decode images, retry POST, hold strong broker ref across threads, route through `ClientSession` |
| kit `PythonComputeEmitter` | kit poll thread | Sets `COOL_PYTHON_COMPUTE`; calls `pythoncompute_take_requests()` without Solar; sends each request as one binary `pythoncompute:` frame (`Document::sendFrame`: header line with id, lengths, flags, then part bytes); passes results to `pythoncompute_complete()` (takes Solar); spreadsheets only | Mutate document, decode base64, insert graphics (`.uno:InsertGraphic` hits a view cursor; `=PY()` is async/multi-view), address a frame to a view |
| AddIn `scaddins/pythoncompute` (`addin`, `anyjson`, `bridge`, `volatile`) | SolarMutex only | UNO `getPy` / `getPython`, `#BUSY!` volatile, param-to-volatile weak cache, JSON to `Any`, decodes first image to cell image result (Kohei, 21132) | Link `svx`/`sc`, construct draw objects, keep a timer, hold `std::mutex` |
| `sc` core | main thread; `ocExternal` is never threaded | Cells, draw page, undo. Queues in interpret, flushes after outermost interpret. `ScDocShell::m_aPythonRecalcIdle` (one-shot from `DoFlushDocInfo` on `PythonInitScript`/`PythonSharedSession` change; stopped at `LoadFinished`/`~ScDocShell`) returns keeping baseline if `IsInInterpreter()`, `IsInDocShellRecalc()`, or `IsInUndo()`, letting next property event or `=PY()` recalc apply it | Mutate draw page in `IsInInterpreter()`, XML import, or undo/redo restore; self-re-arm Idle or keep retry `Timer` (stuck `IsInUndo()` after `ScUndoDeleteTab::Redo` busy-loops) |

Update this table and the invariants in the same commit whenever layer behavior changes (new wire part, queue limit, session mode, setting).

Error policy is fixed: add no `FormulaError` values or new Online error protocol.

Exception: reviewers may explicitly request a new `FormulaError`. `FormulaError::Busy` (1001, reserved 1001+ formula-state range) was requested by Kohei Yoshida (21451).

| Cell shows | Kind | Meaning |
|---|---|---|
| `#BUSY!` | `FormulaError::Busy` | Queued or in flight; leaves shapes untouched. Returned as double error (like `#VALUE!`) so it propagates. Check error code, never display text |
| `#DISABLED` | string | Feature flag off |
| `#VALUE!` | `FormulaError::NoValue` | Deterministic failure: `status=error`, bad JSON, missing `result`, malformed images-only payload. Sticky until params change. Clears dependent state (e.g. plots) |
| `#N/A` | `FormulaError::NotAvailable` | No emitter, superseded. Not cached |
| transient `#VALUE!` | `TransientError` | Payload over cap, held bytes refused, 503-style replies. Retries after `kRetryAfterMs` (30 s). Keeps last good state |

## 2. Invariants

Never regress these. IDs `#1`–`#19` are stable across `collabora-decided/` logs, grouped by layer; next ID is `#20`.

### All layers

- **#1 — Compute is out of the kit.** No NumPy, `split_grid`, or Pickle in C++; kit never loads a user venv.
- **#2 — Off by default; disabled build means gone.** `security.python_compute.enable` defaults to `false`. `--disable-python-compute` removes the library, CppUnit, and IDL (`gb_Helper_optional,PYTHON_COMPUTE`). Guard feature tests and call sites with `HAVE_FEATURE_PYTHON_COMPUTE`.
- **#3 — One knob set; bound every input.** Settings are `enable`, `url`, `api_key`, `timeout_secs`, `max_payload_bytes`, and `session`; no new settings or retry loops. Cap every new service/document string or array with one named constant decided in the plan ([CEHR-PLANNING.md](CEHR-PLANNING.md#planning-a-feature), item 6)—never "unbounded". Share one byte definition across components (wsd trims before counting, like `bridge.cxx`).
- **#7 — Nothing escapes an `extern "C"`, UNO, or poll-callback boundary.** `catch (...)` at the edge; UNO exceptions do not derive from `std::exception`.
- **#13 — State travels out of band.** Pending is `FormulaError::Busy`; cleared, disabled, and failed are flags/enums on the result interface. Never compare display strings to decide state (`check_collabora_diff.py` flags display-string comparisons in production C++). Text seen by Python or cache keys is non-localized and cannot collide with user input. Real errors use real `FormulaError`; config-known state (`security.python_compute.enable`) passes from config rather than being inferred from replies (Kohei, 24834). Share literals across modules via one constant or a matching test.

### wsd, kit, and net/

- **#8 — Never lock a broker `weak_ptr` off the broker thread.** Lock only inside an `http::Session` handler on the broker's `SocketPoll`, or capture `weak_ptr<SocketPoll>` and `addCallback` to lock on the broker thread; never lock in a destructor or arbitrary-thread callback.
- **#14 — Every exit of an async start replies, frees, and drains.** Every `return`, `catch`, stop, and never-ran-handler path of `startPythonCompute*` replies to kit, erases the in-flight entry, and calls `finishPythonCompute` to drain the queue. Missed exits leave permanent `#BUSY!`. Use a scope guard; force each exit in `UnitPythonCompute`.
- **#15 — Redact secrets at the sink.** Keep capabilities (session id, API key, bearer token) out of URL queries unless the plan specifies. Redact inside dump/log functions (`Request::dumpState`, `Response::dumpState`, `StreamSocket::dumpState` for both buffers, `Session::create` errors, hex dumps, `ex.what()` from `Poco::URI`), not at callers. Assert the secret is absent from the dump output itself.

### AddIn (scaddins/pythoncompute) and sc core

- **#4 — SolarMutex 1+ε.** Shared AddIn state is Solar-only. `take_requests` asserts Solar is not held; `complete` takes it. Snapshot, release, then `finish()`.
- **#5 — Callbacks only queue work.** AddIn wakeup uses `addCallback`. Interpreter hooks queue; flush runs at existing `ProcessPendingMatrixResizes` sites after outermost interpret. Never move or rename that drain. Adding any `Idle`, `Timer`, posted event, or skip-while-saving requires a plan decision explaining why the existing drain cannot serve; never add one from a review sketch in a fix round.
- **#6 — Never cache retryable failures.** Success and service errors are sticky; no-emitter, pending timeout, and transient errors are not.
- **#9 — Transient keeps, deterministic clears.** Transient errors keep last good state and shapes; deterministic errors clear them. `#BUSY!` touches nothing. With two `=PY()` calls in one formula, one call's empty/pending result never clears the other's owned state.
- **#10 — One `orcus::json_parser` pass, strict UTF-8.** `anyjson.cxx` owns Core's wire side and parses once with `orcus::json_parser` (`id`, `status`, `error`, `transient`, `images`, `result`); no hand-written parser or second pass over the reply or `result` (Kohei, 24834). Orcus checks syntax only, so the handler validates keys, types, strict UTF-8, depth limit at array/object start, and rejects objects inside `result` (Kohei, 24834). No Poco in Core; no merge into QuickJS/jsuno; `null`/`[]`/`[[]]` become an empty cell; lists become `ScMatrix`. Build JSON with `tools::JsonWriter`/`Poco::JSON::Object`, never concatenation. Port accept/reject tests before replacing a parser.
- **#11 — Decode in the AddIn; bound before decode.** Decode image bytes in the AddIn (not `sc`) and return one general image formula token per cell, with no separate `ScDocument`/`ScFormulaCell` storage (Kohei, 21132). Pre-check byte, count, and structural allowlists from decoder source ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)). Decode with the detected format (never `GRFILTER_FORMAT_DONTKNOW`) and re-check decoded size afterward.
- **#12 — Cost scales with pending work, not document size.** One page walk per sheet per flush; skip when unchanged. No `O(cells × objects)` hot paths. Put the cheapest guard (`HasPythonPlots()`, empty-map check) first on paint/per-cell paths.
- **#16 — Destructors and side tables avoid the address.** Never query cell store, table, or column from `~ScFormulaCell` or another destructor (columns may already be gone on close/`DeleteTabs`). Key side tables by object, or update `ScAddress` keys across `URM_INSDEL`, `URM_MOVE`, `CopyTab`, `DeleteTab`, and undo clones.
- **#17 — One convention per result type, written once.** Align calc stack, range iterators, and UI heuristics; `Err:502`, `Err:504`, `0`, or `""` in a calc path is a defect unless the consumer table ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md)) marks it `deliberate`. Image result: `#VALUE!` on ref, range, or direct stack; skipped where text is skipped (e.g. `SUM`/`COUNT` over a ref); `""` in UI heuristics (sort/filter entries, validation, autocomplete); never a number, text, or blank.
- **#18 — Share heavy token objects, never copy.** Hold `Graphic` or other main-thread-only objects as `std::shared_ptr<const T>`. `Clone()` shares the pointer, equality is pointer identity, and calc threads never create or drop the last reference (by-value members deep-copy animated `Graphic` on workers).
- **#19 — Disabled, not hidden.** Set `bDisable` in state methods for inapplicable commands, matching adjacent sparkline/note slots. Never put `SfxVisibilityItem` (`check_collabora_diff.py` flags it): the dispatch controller latches hidden state and ignores subsequent queries. Online context menus already omit `enabled: false`.

## Specialized cards

Always include this core. Attach only the cards relevant to a pool job; a job uses only this core and its attached cards.

### By role

- Planning a feature: [CEHR-PLANNING.md](CEHR-PLANNING.md) (plan structure, lifecycle matrix template, questions to settle, sibling sets to grep).
- Coding or fixing a change: [CEHR-CODING.md](CEHR-CODING.md) (house style, comment style, implementing, fix rounds, author's pre-review pass).
- Writing, changing, or auditing tests: [CEHR-TESTING.md](CEHR-TESTING.md) (build and test inventory, Jenkins rules, clang plugins, test quality and clarity).
- Reviewing a change or triaging review rounds: [CEHR-REVIEWING.md](CEHR-REVIEWING.md) (severity, landing bar, reviewer rules).
- Writing commit messages or pushing to Gerrit: [CEHR-COMMITS.md](CEHR-COMMITS.md) (commit format, trailers, push rules, `commit-tree` recipe).

### By domain / task

*The planner compiles the concrete `file:line` rows of the domain cards attached to the job into the plan in Round 0; the coder executes those compiled rows.*

- Adding a value kind, token type, `StackVar`, cell state, or result flag: [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md) (consumer sweep).
- Passing bytes to an image decoder or untrusted markup to a foreign importer: [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md) (decoder inventory, allowlists, importer rules).
- Changing anything drawn on screen, in tiles, print, PDF, or the browser vector client: [CEHR-RENDERERS.md](CEHR-RENDERERS.md) (multi-renderer rules and visual table).
- Adding a cache, eviction, lifetime, or new outcome across a process boundary: [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md) (new-outcome table and consumer trace).
