# Collabora engine house rules for `=PY()` work

This is the core document every planner, coder, and reviewer must read in full before touching the Python compute code in the Collabora Online and Collabora Office trees (`engine/scaddins/source/pythoncompute/`, `engine/sc/`, `kit/`, `wsd/`, `net/`). It holds the shared architecture and invariants; specialized role and domain cards live in `CEHR-*.md` linked under [Specialized cards](#specialized-cards) at the bottom. It does not hold history or architecture rationale; those are in [numpy-jailsafe.md](../scripting/numpy-jailsafe.md). Feature designs live in `docs/calc/` ([plot plan](../calc/collabora-engine-plot-plan.md), [spill plan](../calc/collabora-engine-spill-plan.md)).

The rules come from the Gerrit reviews of Michael Meeks, Tomaž Vajngerl and Kohei Yoshida.

## 1. The shape, in one page

| Layer | Thread | Does | Does not |
|---|---|---|---|
| Compute service (Python, writeragent) | its own process, out of the kit | Runs user code in a sandboxed worker, dumps kit-safe JSON once (`status`, `result`, `error`, `stdout`, `images[]` with `format` and `data_b64`), forwards those bytes | Touch the document, run inside the kit jail |
| coolwsd `DocumentBroker` | broker thread (`ASSERT_CORRECT_THREAD`) | Feature flag; parses `pythoncompute:` document frames in `handleInput` (no view session); drops duplicate in-flight/queued ids with no reply (a reply would finish the request the AddIn still waits for); `http::Session` multipart POST (8 in flight/doc + FIFO; shared/reset: 1/doc); caps parts and responses at `max_payload_bytes`; replies via document-level `pythoncomputeresult:` | Decode images, retry a POST, hold a strong broker ref across threads, route through `ClientSession` |
| kit `PythonComputeEmitter` | kit poll thread | Sets `COOL_PYTHON_COMPUTE`; calls `pythoncompute_take_requests()` without Solar; sends each request as one binary `pythoncompute:` frame (`Document::sendFrame`: header line with id, lengths, flags, then part bytes); passes results to `pythoncompute_complete()` (takes Solar itself); spreadsheets only | Mutate the document, decode base64, insert graphics (`.uno:InsertGraphic` hits a view cursor; `=PY()` is async and multi-view), address a frame to a view |
| AddIn `scaddins/pythoncompute` (`addin`, `anyjson`, `bridge`, `volatile`) | SolarMutex only | UNO `getPy` / `getPython`, `#BUSY!` volatile, param to volatile weak cache, JSON to `Any`, decode of the first image to the cell's image result (Kohei, 21132) | Link `svx` or `sc`, construct draw objects, keep a timer, hold a `std::mutex` |
| `sc` core | main thread; `ocExternal` is never threaded | Cells, draw page, undo. Queues work in interpret, flushes after outermost interpret. `ScDocShell::m_aPythonRecalcIdle` (one-shot from `DoFlushDocInfo` on `PythonInitScript`/`PythonSharedSession` change; stopped at `LoadFinished`/`~ScDocShell`) returns leaving baseline if `IsInInterpreter()`, `IsInDocShellRecalc()`, or `IsInUndo()`, so the next property event or `=PY()` recalc applies it | Mutate draw page in `IsInInterpreter()`, XML import, or undo/redo restore; self-re-arm the Idle or keep a retry `Timer` (stuck `IsInUndo()` after `ScUndoDeleteTab::Redo` busy-loops) |

A change that alters what a layer does (a new wire part, a queue limit, a session mode, a new setting) updates this table and the invariants in the same commit that changes the code, so the next planner does not start from a stale shape.

Error policy, fixed. Do not add `FormulaError` values or a new Online error protocol.

Exception: adding a new `FormulaError` value is allowed when a reviewer explicitly asks for it. `FormulaError::Busy` (1001, in the reserved 1001+ formula-state range) was requested by Kohei Yoshida in the 21451 review.

| Cell shows | Kind | Meaning |
|---|---|---|
| `#BUSY!` | `FormulaError::Busy` | Request queued or in flight; never touches existing shapes. The AddIn returns it as a double error, like `#VALUE!`, so it propagates to every formula that uses the cell. Code learns "pending" from the error code, never from the text |
| `#DISABLED` | string | Feature flag off |
| `#VALUE!` | `FormulaError::NoValue` | Deterministic failure: `status=error`, bad JSON, missing `result`, malformed images-only payload. Sticky until params change. Clears dependent state (for example plots) |
| `#N/A` | `FormulaError::NotAvailable` | No emitter, superseded. Not cached |
| transient `#VALUE!` | `TransientError` | Payload over cap, held bytes refused, 503-style replies. Retries after `kRetryAfterMs` (30 s). Keeps the last good state |

## 2. Invariants

Never regress these. IDs `#1`–`#19` are stable across `collabora-decided/` logs and grouped by layer; the next new invariant is `#20`.

### All layers

- **#1 — Compute is out of the kit.** No NumPy, `split_grid`, or Pickle in C++. The kit never loads a user venv.
- **#2 — Off at run time by default, and a disabled build means gone.** `security.python_compute.enable` defaults to `false`. `--disable-python-compute` removes the library, the CppUnit, and the IDL (`gb_Helper_optional,PYTHON_COMPUTE`). Tests and call sites that name the feature are under `HAVE_FEATURE_PYTHON_COMPUTE`.
- **#3 — One knob set, and every input has a bound.** The settings are `enable`, `url`, `api_key`, `timeout_secs`, `max_payload_bytes`, and `session`. No new settings and no retry loops. Every new string or array that comes from the service or from the document has a maximum, written as one named constant and decided in the plan ([CEHR-PLANNING.md](CEHR-PLANNING.md#planning-a-feature), item 6); "unbounded" is never the default. A limit has one byte definition in both components (wsd trims before it counts, like `bridge.cxx`).
- **#7 — Nothing escapes an `extern "C"`, UNO, or poll-callback boundary.** `catch (...)` at the edge; UNO exceptions do not derive from `std::exception`.
- **#13 — State travels out of band.** Pending is `FormulaError::Busy`; cleared, disabled, and failed are flags or enum values on the result interface. Code never compares a display string to decide state (display-string comparisons in production C++ are flagged by `check_collabora_diff.py`), and nothing that Python or a cache key sees is localized text or can collide with what a user might type. A state that is really an error is a real `FormulaError`, and a state the configuration already knows (`security.python_compute.enable`) is passed in from the configuration rather than inferred from a reply (Kohei, 24834). A literal shared by two modules has one constant, or a test that asserts both sides match.

### wsd, kit, and net/

- **#8 — Never lock a broker `weak_ptr` off the broker thread.** Either lock inside an `http::Session` handler guaranteed to run on the broker's `SocketPoll`, or capture `weak_ptr<SocketPoll>` and `addCallback` to lock on the broker thread; never lock a broker `weak_ptr` in a destructor or arbitrary-thread callback.
- **#14 — Every exit of an async start replies, frees, and drains.** Each `return`, `catch`, stop, and never-ran-handler path of a `startPythonCompute*`-style function does three things: replies to the kit, erases its entry from the in-flight set, and calls `finishPythonCompute` so the queue moves. A missed exit is a permanent `#BUSY!`. Use a scope guard, and force each exit in a `UnitPythonCompute` scenario.
- **#15 — Secrets are redacted at the sink.** A capability (session id, API key, bearer token) does not go in a URL query unless the plan says so. Redaction lives in the dump and log functions themselves (`Request::dumpState`, `Response::dumpState`, `StreamSocket::dumpState` for both buffers, `Session::create` errors, hex dumps, `ex.what()` from `Poco::URI`), not at each caller. The test asserts the secret is absent from the dump output, not only that a helper redacts.

### AddIn (scaddins/pythoncompute) and sc core

- **#4 — SolarMutex 1+ε.** Shared AddIn state is Solar-only. `take_requests` asserts Solar is not held; `complete` takes it. Snapshot, release, then `finish()`.
- **#5 — Callbacks only queue work.** The AddIn wakeup does `addCallback`. Interpreter hooks queue; the flush runs at the existing `ProcessPendingMatrixResizes` sites after the outermost interpret. Do not move or rename that drain. A new `Idle`, `Timer`, or posted event anywhere, or skip-while-saving, is a plan decision that names why the existing drain cannot serve; a fix round never adds one from a review sketch.
- **#6 — Never cache a failure the next recalc should retry.** Finished success and service errors are sticky; no-emitter, pending timeout, and transient errors are not.
- **#9 — Transient keeps, deterministic clears.** A transient error keeps the last good cell state and shapes; a deterministic error removes them. `#BUSY!` touches nothing. With two `=PY()` calls in one formula, one call's empty or pending result never clears what the other call owns.
- **#10 — One `orcus::json_parser` pass over the reply, strict UTF-8.** `anyjson.cxx` owns the Core side of the wire and parses the reply once with `orcus::json_parser` (`id`, `status`, `error`, `transient`, `images`, `result`); no hand-written JSON parser or second pass over the reply or `result` (Kohei, 24834). Because orcus checks only JSON syntax, the handler validates keys, value types, strict UTF-8, a depth limit at array/object start, and rejects an object inside `result` (Kohei, 24834). No Poco in Core; no merge into QuickJS/jsuno; `null`/`[]`/`[[]]` are an empty cell; lists become `ScMatrix`. Build JSON with a writer (`tools::JsonWriter`, `Poco::JSON::Object`), never string concatenation. When replacing or moving a parser, port its accept/reject tests first.
- **#11 — Decode in the AddIn, bound before decode.** The AddIn decodes image bytes (not `sc`) and returns a general image formula token, one per cell, with no separate storage in `ScDocument` or `ScFormulaCell` (Kohei, 21132). Before decode, apply byte, count, and structural-allowlist pre-checks written from the decoder's source ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)). Decode with the detected format (never `GRFILTER_FORMAT_DONTKNOW`), and re-check decoded size after decode.
- **#12 — Cost scales with the pending work, not the document.** One page walk per sheet per flush. Skip when nothing changed. No `O(cells × objects)` paths on a hot path. In a paint or per-cell path the cheapest test (`HasPythonPlots()`, an empty-map check) comes first.
- **#16 — Destructors and side tables do not go through the address.** Never look up the cell store, table, or column from `~ScFormulaCell` or another destructor; the column can already be gone on document close and `DeleteTabs`. A side table keyed by `ScAddress` either follows every reference update (`URM_INSDEL`, `URM_MOVE`, `CopyTab`, `DeleteTab`, undo clone) or is keyed by the object.
- **#17 — A result type has one convention, written once.** Define one convention across calc stack, range iterators, and UI heuristics; `Err:502`, `Err:504`, `0`, or `""` in a calculation path is a defect unless the plan's consumer table ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md)) marks it `deliberate`. For an image result: `#VALUE!` on ref, range, or direct stack; skipped where text is skipped (e.g. `SUM`/`COUNT` over a ref); `""` in UI heuristics (sort/filter entries, validation, autocomplete); never a number, text, or blank.
- **#18 — A heavy object in a token is shared, never copied.** A token that carries a `Graphic` or another object with main-thread-only construction or destruction holds it as `std::shared_ptr<const T>`. `Clone()` shares the pointer, equality is pointer identity, and a calculation thread never creates or drops the last reference. A by-value member deep-copies an animated `Graphic` on a worker.
- **#19 — Disabled, not hidden.** A command that does not apply to the current cell sets `bDisable` in its state method, as the sparkline and note slots beside it do. It does not put an `SfxVisibilityItem` (flagged by `check_collabora_diff.py`): the dispatch controller latches a hidden state and ignores the next fresh query. The Online context menu already leaves out an entry with `enabled: false`.

## Specialized cards

This core is always included. Whoever creates a pool job chooses which of the cards below are attached to it; a job uses only the core and the cards attached to it. The list says what each card covers.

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
