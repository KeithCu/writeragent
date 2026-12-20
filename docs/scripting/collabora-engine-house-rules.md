# Collabora engine house rules for `=PY()` work

This is the one document a planner, coder, or reviewer must read in full before touching the Python compute code in the Collabora Online and Collabora Office trees (`engine/scaddins/source/pythoncompute/`, `engine/sc/`, `kit/`, `wsd/`, `net/`). It holds the rules. It does not hold history or architecture rationale; those are in [numpy-jailsafe.md](numpy-jailsafe.md). Feature designs live in `docs/calc/` ([plot plan](../calc/collabora-engine-plot-plan.md), [spill plan](../calc/collabora-engine-spill-plan.md)).

The rules come from these sources: Michael Meeks's and Tomaž Vajngerl's Gerrit reviews of 8122 and 8123, the bug classes fixed during those series, the twenty-odd review rounds of the plot-image branch in November 2026, and the eight-change stack of 21–22 November 2026 (19188 to 21287), which took 77 fix jobs and up to 16 review rounds per change, and Kohei Yoshida's Gerrit reviews of 21451, 24834 and 21132 in December 2026, and the four-commit image stack of 12–13 December 2026 (core, render, uno, addin), which went through seven review rounds (three council rounds and four traced rounds) and still had three blocking findings in the last one. Where a rule says "never", a reviewer has already asked for it once.

The image stack is the source of sections 5.4 to 5.7. Almost every blocking finding in its seven rounds fell into one of four classes, and each class could have been closed in the plan:

| Class | What happened | Closed by |
|---|---|---|
| A new result type met code that knew only numbers and text | Each round found more sites: `&`, `ISTEXT`, `VALUE`, `TRANSPOSE`, a range read as a matrix, `DGET`, `MATCH`, `TYPE`, add-in array arguments, XLS export, `callFunction`. About 40 sites over six rounds | Section 5.4: one sweep in round 0 |
| A size pre-check and the decoder read different bytes | SVG `data:` images, a GIF frame against its logical screen, PNG `msOG`, the BMP animation trailer, GIF frame count, a chunk before IHDR, zTXt chunks, fdAT chunks. One or two per round for five rounds | Section 5.5: an allowlist written from the decoder's source |
| A fix added a mechanism, and the mechanism was the next round's finding | A visibility item that latched; an undo guard that started after the constructor; a cache eviction that the browser turned into a permanent blank; a delayed release keyed on a test that an error result defeats | Sections 5.7 and 6: a fix that adds state is a small feature |
| Several renderers, one rule | Grid-line pixel, mark order, sparkline order, the data-bar early return, right-to-left mirroring: each differed between the paint path, the primitive builder and the browser | Section 5.6 |

The rules worked where they were applied. The Insert > Image undo change (14 December) did the sibling sweep of section 5.3 before its review, labelled its one guard test, and came back with no blocker and no high. The add-in commit reviewed the same day had a sound decoder and still got two blockers, both clang plugin errors that a checklist catches (section 4.1).

Two process faults added rounds on top: reviewers were not given the list of decided items, so they raised them again (section 7), and tests that could not fail were reported in every round (section 4.2).

Every review prompt and every coding prompt includes this document. A prompt that asks for "a thorough code review" without it gets findings these rules already settle.

## 1. The shape, in one page

| Layer | Thread | Does | Does not |
|---|---|---|---|
| Compute service (Python, writeragent) | its own process, out of the kit | Runs user code in a sandboxed worker, dumps kit-safe JSON once (`status`, `result`, `error`, `stdout`, `images[]` with `format` and `data_b64`), forwards those bytes | Touch the document, run inside the kit jail |
| coolwsd `DocumentBroker` | broker thread (`ASSERT_CORRECT_THREAD`) | Feature flag; receives the kit's `pythoncompute:` document frame in `handleInput` (no view session in the path) and parses its parts; drops, with no reply, a request whose id is already in flight or queued (a reply would finish the request the AddIn still waits for); `http::Session` multipart POST, 8 in flight per document plus FIFO; shared and reset: one at a time per document; request parts and response capped by `max_payload_bytes`; result sent to the kit as a document-level `pythoncomputeresult:` message | Decode images, retry a POST, hold a strong broker reference across threads, route a compute request through a `ClientSession` |
| kit `PythonComputeEmitter` | kit poll thread | Sets `COOL_PYTHON_COMPUTE`, calls `pythoncompute_take_requests()` without Solar and sends each request to coolwsd as one `pythoncompute:` document frame (`Document::sendFrame`, binary: a header line naming the id, part lengths and flags, then the part bytes), hands results to `pythoncompute_complete()` which takes Solar itself; spreadsheet documents only | Mutate the document, decode base64, insert graphics, address a frame to a view |
| AddIn `scaddins/pythoncompute` (`addin`, `anyjson`, `bridge`, `volatile`) | SolarMutex only | UNO `getPy` / `getPython`, `#BUSY!` volatile, param to volatile weak cache, JSON to `Any`, decode of the first image to the cell's image result (Kohei, 21132) | Link `svx` or `sc`, construct draw objects, keep a timer, hold a `std::mutex` |
| `sc` core | main thread; `ocExternal` is never threaded | Everything that touches cells, the draw page, or undo. Queues work during interpret and flushes it after the outermost interpret. `ScDocShell::m_aPythonRecalcIdle`: a one-shot debounce that `DoFlushDocInfo` arms only when `PythonInitScript` or `PythonSharedSession` really changed, stopped at `LoadFinished` and in `~ScDocShell`; when it fires during `IsInInterpreter()`, `IsInDocShellRecalc()` or `IsInUndo()` it returns and leaves the baseline, so the change applies at the next property event or when a =PY() cell next recalculates | Mutate the draw page while `IsInInterpreter()`, during XML import, or while undo or redo is still restoring objects; re-arm the Idle from its own handler or hold a retry `Timer` (a stuck `IsInUndo()`, for example after `ScUndoDeleteTab::Redo`, turns a re-arm into a busy loop that never recalculates; the next property event or =PY() recalculation picks the change up) |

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

Never regress these. Each has a test or a reviewer note behind it.

1. **Compute is out of the kit.** No NumPy, `split_grid`, or Pickle in C++. The kit never loads a user venv.
2. **Off at run time by default, and a disabled build means gone.** `security.python_compute.enable` defaults to `false`. `--disable-python-compute` removes the library, the CppUnit, and the IDL (`gb_Helper_optional,PYTHON_COMPUTE`). Tests and call sites that name the feature are under `HAVE_FEATURE_PYTHON_COMPUTE`.
3. **One knob set, and every input has a bound.** The settings are `enable`, `url`, `api_key`, `timeout_secs`, `max_payload_bytes`, and `session`. No new settings and no retry loops. Every new string or array that comes from the service or from the document has a maximum, written as one named constant and decided in the plan (section 5, item 6); "unbounded" is never the default. A limit has one byte definition in both components (wsd trims before it counts, like `bridge.cxx`).
4. **SolarMutex 1+ε.** Shared AddIn state is Solar-only. `take_requests` asserts Solar is not held; `complete` takes it. Snapshot, release, then `finish()`.
5. **Callbacks only queue work.** The AddIn wakeup does `addCallback`. Interpreter hooks queue; the flush runs at the existing `ProcessPendingMatrixResizes` sites after the outermost interpret. Do not move or rename that drain. A new `Idle`, `Timer`, or posted event anywhere is a plan decision that names why the existing drain cannot serve; a fix round never adds one from a review sketch.
6. **Never cache a failure the next recalc should retry.** Finished success and service errors are sticky; no-emitter, pending timeout, and transient errors are not.
7. **Nothing escapes an `extern "C"`, UNO, or poll-callback boundary.** `catch (...)` at the edge; UNO exceptions do not derive from `std::exception`.
8. **Never lock a broker `weak_ptr` off the broker thread.** Either lock inside an `http::Session` handler guaranteed to run on the broker's `SocketPoll`, or capture `weak_ptr<SocketPoll>` and `addCallback` to lock on the broker thread; never lock a broker `weak_ptr` in a destructor or arbitrary-thread callback.
9. **Transient keeps, deterministic clears.** A transient error keeps the last good cell state and shapes; a deterministic error removes them. `#BUSY!` touches nothing. With two `=PY()` calls in one formula, one call's empty or pending result never clears what the other call owns.
10. **One `orcus::json_parser` pass over the reply, strict UTF-8.** `anyjson.cxx` owns the Core side of the wire and parses the reply once with `orcus::json_parser`, picking up `id`, `status`, `error`, `transient`, `images` and the `result` value in that one pass; no hand-written JSON parser and no second pass over the reply or over `result` (Kohei, 24834). orcus only checks that the text is valid JSON, so the handler checks the structure itself (which keys, and the type of each value), checks that strings are valid UTF-8, and treats an object inside `result` as an error (Kohei, 24834). JSON is written with `tools::JsonWriter`. No Poco in Core, no merge into QuickJS/jsuno. `null`, `[]`, `[[]]` are an empty cell; lists become `ScMatrix`. Build JSON with a writer (`tools::JsonWriter`, `Poco::JSON::Object`), never by string concatenation. When a parser is replaced or moved, port the old parser's accept and reject tests first; the swap to the shared splitters lost whitespace handling and strictness twice.
11. **Decode in the AddIn, bound before decode.** The AddIn decodes the image bytes, not `sc`, and returns the image as the cell's result (Kohei, 21132). The image lives only in the cell's result, as a general image formula token, one image per cell, with no other storage in `ScDocument` or `ScFormulaCell` (Kohei, 21132). The service is trusted to run code, but its bytes are still bounded: the AddIn applies the byte and count caps before it decodes, decodes with the same format it detected (not `GRFILTER_FORMAT_DONTKNOW` after a separate sniff), and checks the decoded size again. The pre-check is an allowlist of structure, written from the decoder's source (section 5.5): it refuses whatever it does not name, and it bounds counts and CPU time as well as pixels. A check that names the bad chunk types one at a time is a denylist, and a denylist found one more type per round for five rounds.
12. **Cost scales with the pending work, not the document.** One page walk per sheet per flush. Skip when nothing changed. No `O(cells × objects)` paths on a hot path. In a paint or per-cell path the cheapest test (`HasPythonPlots()`, an empty-map check) comes first.
13. **State travels out of band.** Pending is `FormulaError::Busy`; cleared, disabled, and failed are flags or enum values on the result interface. Code never compares a display string to decide state, and nothing that Python or a cache key sees is localized text or can collide with what a user might type. A literal shared by two modules has one constant, or a test that asserts both sides match.
14. **Every exit of an async start replies, frees, and drains.** Each `return`, `catch`, stop, and never-ran-handler path of a `startPythonCompute*`-style function does three things: replies to the kit, erases its entry from the in-flight set, and calls `finishPythonCompute` so the queue moves. A missed exit is a permanent `#BUSY!`. Use a scope guard, and force each exit in a `UnitPythonCompute` scenario.
15. **Secrets are redacted at the sink.** A capability (session id, API key, bearer token) does not go in a URL query unless the plan says so. Redaction lives in the dump and log functions themselves (`Request::dumpState`, `Response::dumpState`, `StreamSocket::dumpState` for both buffers, `Session::create` errors, hex dumps, `ex.what()` from `Poco::URI`), not at each caller. The test asserts the secret is absent from the dump output, not only that a helper redacts.
16. **Destructors and side tables do not go through the address.** Never look up the cell store, table, or column from `~ScFormulaCell` or another destructor; the column can already be gone on document close and `DeleteTabs`. A side table keyed by `ScAddress` either follows every reference update (`URM_INSDEL`, `URM_MOVE`, `CopyTab`, `DeleteTab`, undo clone) or is keyed by the object.
17. **A result type has one convention, written once.** For an image result: in a calculation path it is `#VALUE!`, whether it arrives as a cell reference, in a range, or directly on the stack; where text in the same position is skipped (`SUM` and `COUNT` over a reference) it is skipped; in a UI heuristic (sort and filter entries, validation, autocomplete) it is an empty string; it is never a number, never text, and not blank. A site that gives `Err:502`, `Err:504`, 0 or `""` in a calculation path is a defect unless the plan's consumer table (section 5.4) lists it as deliberate.
18. **A heavy object in a token is shared, never copied.** A token that carries a `Graphic` or another object with main-thread-only construction or destruction holds it as `std::shared_ptr<const T>`. `Clone()` shares the pointer, equality is pointer identity, and a calculation thread never creates or drops the last reference. A by-value member cost one round (an animated `Graphic` deep-copies on a worker).
19. **Disabled, not hidden.** A command that does not apply to the current cell sets `bDisable` in its state method, as the sparkline and note slots beside it do. It does not put an `SfxVisibilityItem`: the dispatch controller latches a hidden state and ignores the next fresh query. The Online context menu already leaves out an entry with `enabled: false`. Hiding cost two rounds and a detour through an sfx2 change the feature did not need.

## 3. House style

These are the review notes that came back on 8122 and 8123. Apply them before upload so they do not come back again.

- New files use `engine/TEMPLATE.SOURCECODE.HEADER` (MPL only, `fill-column: 100`). Do not rewrite headers of existing files.
- C++ namespace `co::pythoncompute`. UNO identity `org.collaboraoffice.sheet.addin.*`. UNO types are `cpo::uno`, not `com::sun::star`. Source files are `addin`, `anyjson`, `bridge`, `volatile`; no `pythoncompute_` prefix on filenames. C ABI symbols keep the prefix.
- Use the helper that already exists: `o3tl::trim`, `tools::JsonWriter::finishAndGetAsStdString()`, `comphelper::containerToSequence`, `comphelper::Base64`, `GraphicFilter`, the `ScDrawLayer` anchor helpers, `ScDrawObjData::Type`. Before writing a helper, grep for one.
- Smallest correct diff. No drive-by refactors, forwarders, re-exports, renames of shared names, or header tidying for its own sake. If a line is unnecessary, remove it.
- Comments are present-tense invariants. No "used to", "Bugfix:", war stories, round numbers, or model names in code, comments, or test names. No sentence in a comment, README, or commit message describes an earlier patch set. Comment voice, density and form follow section 4.4.
- Feature guards go on call sites in the `.cxx` that includes `config_features.h`. Do not pull `config_features.h` into `document.hxx` or another widely included header. A small generic helper may stay unguarded only if it is correct for every object and build.
- Keep a whole feature together in one commit (or one intentional feature series); do not split out small shared-code helpers or refactors into separate commits unless a Collabora reviewer asks for it. When a reviewer asks for a split to make review easier, split as asked, for example core, rendering, UI command, add-in (Kohei, 21132).
- A bug that already exists in shared code and that the feature does not need fixed in order to work (an upstream undo slip, existing `net/` logging) goes into its own change and does not block the feature. Folding existing `net/` log redaction into the shared-session commit cost seven consecutive review rounds.
- Each unguarded change to shared behavior gets one test that does not use `=PY()`, in a binary that is not feature-gated (`sc_ucalc_spilled_range` style).
- Where a test goes depends on what it tests, not on how many lines it has. A general test of shared behavior goes in the matching general upstream file, even when it is large: 19201's 67 spill-engine tests (about 2,400 lines) belong in `ucalc_spilled_range.cxx`. A feature-specific test (one that uses `=PY()`, an image result, or any other feature of ours) never goes in a shared upstream file; it goes in a file the feature owns, with its own makefile if needed (`ucalc_pythoncompute.cxx`, `ucalc_imageresult.cxx`, `PythonComputeTest.cxx`, `ImageCellTest.cxx`). Adding about 1,800 lines of `=PY()` tests to an already large shared file was the mistake this rule prevents. A few general tests (tens to a few hundred lines) added to a shared file such as `ucalc.cxx` or `tiledrendering.cxx` are fine.
- A patch's own test file reads top to bottom, with the happy cases first and then a clearly labeled long tail of unhappy cases grouped by theme, each group under a short section comment, so a reviewer can see the coverage at a glance.
- Section comments in a test file are one plain comment line with no decoration: `// <Theme>` for a happy group (only needed when there is more than one happy group) and `// Error cases: <theme>` for an unhappy group, for example `// Error cases: oversized images`; no banners such as `// --- X ---` or `==`/`--` frames. Upstream Calc groups tests by splitting files by topic and by shared test-name prefixes, not by banners: none of the 82 files in `engine/sc/qa/unit` has a banner, only 8 of the 884 engine `qa` `.cxx` files have section labels at all (written `// --- X ---`), and `ucalc_formula.cxx` has 40 `testFormula*` and 14 `testFunc*` tests. Tests inside a group keep or share a name prefix where they already do; do not rename tests just for this.
- Agents add no `Signed-off-by`, `Co-Authored-By`, or `Change-Id`. Only Keith or the supervisor commits. Cursor's git wrapper appends a `Co-authored-by: Cursor` trailer to `git commit` and `--amend`; use the `commit-tree` recipe in section 9 instead.
- Leave alone every file that was untracked when you started (`coolkitconfig.xcu`, `diff.txt`, `diff2.txt`, `gerrit-commit-tree.sh`, and the like). Never stage them. Never `pkill soffice` or switch the laptop checkout's branch.
- Build files take upstream's current shape. Forkit objects go in `gbuild/StaticLibrary_forkit.mk`; unit tests link `libtesthelpers.la $(CPPUNIT_LIBS)`. After a rebase, run `git range-diff` and confirm the change is mergeable.
- English-only help and cell strings are accepted for now; say so in the cover letter rather than translating two strings in isolation. This covers text a person reads. Text handed to Python or used in a cache key is a stable ASCII token (invariant 13).
- Delete dead branches. Do not look up an id you just minted with a monotonic counter.
- Keep `sc` core free of feature special cases: no `=PY()` branch, flag, or PY-specific state behind `HAVE_FEATURE_PYTHON_COMPUTE` in `ScDocument`, `ScFormulaCell`, `ScInterpreter`, or the cell rendering code. Extend the core with a general feature that PY can use, which does not know about PY (Kohei, 21451, 21132). A feature state reaches Calc through a channel every formula already understands (an error value the add-in returns), not a display string plus a side flag. An image result is a general image formula token stored as the formula cell's result, like the callable token used for LAMBDA (Kohei, 21132).
- New static functions are lowerCamelCase with no `lcl_` prefix (Kohei: an old rule he wants gone). Do not rename existing ones.
- Modern C++ signatures: return `std::optional<T>` for "a value or failure" instead of a bool plus an output reference, and take `std::string_view` for read-only string parameters so call sites pass literals directly (Kohei, 24834). Key a container by the type its callers already hold (`OUString`) rather than converting to a separate key type at each lookup.
- No in-band signals. A text value that looks like an error, or a reply string the caller pattern-matches to infer state, is fragile. A state that is really an error is a real `FormulaError`; a state the configuration already knows (`security.python_compute.enable`) is passed in from the configuration, not inferred from a reply (Kohei, 24834).
- Parse JSON with a real parser, in tests too; never scan the bytes. The `=PY()` reply is read with `orcus::json_parser` in one pass (invariant 10, Kohei, 24834). Its handler sees each array and object start, so a depth limit goes there. Tests have `boost::property_tree::read_json`.
- An experimental feature is opt-in in `configure.ac` on both the engine and the Online side (`--enable-x`, default off). Before the default changes, a Jenkins job or distro config passes the flag, or the feature's tests stop running without anyone noticing.

## 4. Build and test inventory

| Target | What it reaches | Source |
|---|---|---|
| `make -C engine CppunitTest_scaddins_pythoncompute` | JSON to `Any`, envelope, images array, cache identity, limits, volatile `finish` | `engine/scaddins/qa/pythoncompute.cxx` |
| `make -C engine CppunitTest_comphelper_json` | The shared JSON splitters and inferred-`Any` parser; every strictness case belongs here | `engine/comphelper/qa/unit/json.cxx` |
| `make -C engine CppunitTest_sc_ucalc` | `ScDocument` without a view; `CalcAll`, `ProcessPendingMatrixResizes`, undo manager, `MoveBlock`, sort, sheet operations | `engine/sc/qa/unit/ucalc.cxx` |
| `make -C engine CppunitTest_sc_ucalc_pythoncompute` | The `=PY()` tests on a view-less `ScDocument`: links `pythoncompute` and calls the `bridge.h` hooks | `engine/sc/CppunitTest_sc_ucalc_pythoncompute.mk` |
| `make -C engine CppunitTest_sc_ucalc_spilled_range` | Dynamic-array spill without `=PY()`; the home for non-PY tests of shared spill changes | `engine/sc/CppunitTest_sc_ucalc_spilled_range.mk` |
| `make -C engine CppunitTest_sc_anchor_test` | Anchors, `saveAndReload` (ODS), live view where the test opens one | `engine/sc/qa/unit/anchor.cxx` |
| `make -C engine CppunitTest_sc_tiledrendering` | Live `ScTabViewShell` and `ScDrawView`, `.uno:` dispatch, `paintTile`, LOK invalidation callbacks | `engine/sc/qa/unit/tiledrendering/tiledrendering.cxx` |
| `make -C engine CppunitTest_sc_tiledrendering_pythoncompute` | The `=PY()` image tests on a live view: tile invalidation when an image result arrives (`engine/sc/Module_sc.mk`, gated on `PYTHON_COMPUTE` and `LINUX`) | `engine/sc/qa/unit/tiledrendering/PythonComputeTest.cxx` |
| `make -C engine CppunitTest_sc_image_cell` | The image formula result tests: drawing the image in its cell in the view, tiles, print and PDF, and Place Image over Cells (`engine/sc/Module_sc.mk`; moved out of `sc_tiledrendering`) | `engine/sc/qa/unit/tiledrendering/ImageCellTest.cxx` |
| `unithttplib` | `http::Request`, `Session`, multipart body, dump and log redaction | `test/HttpRequestTests.cpp` |
| `scripts/run-wsdunit unit-python-compute` | kit to wsd to HTTP wire, caps, FIFO, disabled, close mid-flight, every async-start exit. Asserts cell text only; it cannot see shapes | `test/UnitPythonCompute.cpp` |

`saveAndReload` already exists in `sc/qa/unit` (`anchor.cxx`, `cond_format.cxx`, `scshapetest.cxx`, `subsequent_export_test*.cxx`). A view-level test already exists in tiledrendering. Do not say a persistence or view test needs new infrastructure.

Nothing is built or run locally. Jenkins builds and runs these targets on each uploaded patch set.

### 4.1 Jenkins is the build

**No local builds.** Code is compiled and tests run only by Jenkins on an uploaded patch set. Reviews may read code before Jenkins has finished, but a test does not count as passing until Jenkins has run it. Because nothing compiles before upload, read new code as a compiler would: includes, declarations, types, `->` versus `.`, and whether each new test's setup is accepted by the code it calls. On the 21–22 November stack, reviewers found a missing include, a `->` typo, a test whose setup the code refuses, and a crash in `~ScFormulaCell`, each one or more rounds late.

- A status file that says a check was "reasoned" or done "by inspection" is not `DONE`; it says `UNBUILT` until Jenkins has run it.
- After a restack, check the restacked change against the new base's declarations by reading them; a patch that applies cleanly can still fail to compile against the new base.
- When you change behavior, grep the existing tests for the old behavior before you finish; an unchanged test that asserts the opposite is a build break waiting for Jenkins.
- A new test target (`CppunitTest_*.mk` plus its `Module_*.mk` line) gets a row in the table above in the same change, and the first Jenkins run is checked to see that the target executed. A gated target that never runs looks the same as one that passes.
- **The clang plugins are errors on `gerrit_linux_clang_dbgutil_main`, and the local gcc build has none.** Check every new line against these before upload:
  - `cppunitassertequals`: no `CPPUNIT_ASSERT(a == b)` (use `CPPUNIT_ASSERT_EQUAL(expected, actual)`), and no `CPPUNIT_ASSERT(a && b)` (two asserts). Both were in the add-in tests and would have stopped the whole test binary from compiling.
  - `unnecessarygetstr`: no `.getStr()` where the receiver builds a `std::string` or `OString` from it, including an implicit conversion at a call site (`aMap.contains(aOString.getStr())`). Pass `std::string(aOString)`. A neighbouring line that assigns with `operator=(const char*)` does not trip the plugin, so precedent in the same file is not proof.
  - Unused variables, parameters and static functions, including a test helper that only a later commit in the stack uses.
  - `override` on every overriding method, no redundant `virtual`, no C-style casts.
  - For anything else new, read the matching file under `engine/compilerplugins/clang/test/`; each plugin's test lists the exact patterns it rejects.
- A test's precondition is checked against the constructor it uses. `Graphic(GDIMetaFile())` has a preferred size of 1 by 1, not empty, so a test that asserted "empty" could not pass.
- "No local builds" covers the repo. A claim about how a third-party library behaves (libpng, libjpeg, libwebp, zlib) is settled by a scratch probe against the system library, in a directory outside the repo, with the same callbacks and limits the tree configures. Say what was run. Both PNG findings of the last image round were measured this way (a 7.8 MB file reaching 7.6 GiB; 400,000 chunks taking 52 s); reading alone had passed the same code in three earlier rounds.

### 4.2 A test counts only if it can fail

A test counts only if it fails when the fix is reverted. Since tests do not run locally, the status names the branch the test reaches and why reverting the fix changes the result; Jenkins then runs it. Each of these let a real bug through:

- **Use an input that tells the two outcomes apart.** Non-ASCII and escaped text for an encoding claim, not `result=1`. An error other than `#DIV/0!` for "the error is kept", since division produces `#DIV/0!` by itself. A function whose result differs between the two paths, not `N`/`TYPE` where `IsErrFunc` makes both agree.
- **Exact counts.** `==`, never `>= 1`. A loose count hid a double recalc.
- **Reach the path you name.** A matrix-argument test uses `InsertMatrixFormula`; `SetString` does not give array context and never reaches `svMatrix`. A threading test contains a `=PY()` call, and it reads every cell of the formula group: one that reads a single cell cannot show that threading ran, since only that cell is interpreted when threading is skipped.
- **No wall-clock windows** as proof that something did not happen, and no assert on state that is in memory by construction (a flag checked after `saveAndReload` that was never written to the file).
- **One negative control per gate**: a non-PY add-in through the same path, a non-plot shape, a document without the property.
- **A new bound is tested at 0, 1, and limit + 1.**
- **A fix to a predicate or heuristic gets one test row per input shape** (each byte alignment, each RPN sibling shape, each operator). Fixes that handled only the reported shape regressed the neighbouring one three times.
- **When two checks refuse the same input, the test needs an input only one of them refuses.** A pre-decode check followed by a post-decode check, an add-in check followed by a vcl refusal, `FillInfo` skipping a hidden column before the new guard sees it: in each case the test passed with the new code deleted. Either build the input that gets past the other check (pad a GIF past the reader's own size guard, give a PNG a malformed `acTL` that libpng recovers from), or delete the redundant check. This came back in every round of the image stack.
- **The assertion separates the outcome from its neighbours.** If two different behaviours give the same asserted value, the test proves neither. A refusal helper that checks only `#VALUE!` also passes when the code falls back to "result missing"; assert that the error text is not that one. An order test (check pending, then decode) needs an input whose result differs by order: an undecodable image gives a transient error one way and `#VALUE!` the other, while a good image gives the same result either way. An assertion on data collected in one process (wsd's transient set) cannot show what another process (the add-in) decided.
- **Each row of a table-driven test carries its name** in the assertion message (`"17 tEXt"`, `"2 PLTE"`), not the first 200 characters of a reply that several rows share.
- **Each row of an allowlist has an accept test** with a real input that uses it (a palette PNG for PLTE), as well as the refusals at limit + 1. Without it, deleting the row breaks real files and no test.
- **A "not saved" or "written as" test asserts on what was written**, the XML or the record bytes. A save-and-reload test proves nothing when the importer recalculates every formula, as the XLS importer does.
- **Read state the way the user's path reads it.** `SfxBindings::QueryState` bypasses the dispatch controller, so it could not see the latched visibility that broke the context menu. A context-menu command is tested through the menu JSON. A helper that writes to the object it inspects (`ScDrawLayer::GetObjDataTab` stores the tab it is given) cannot test that field.
- **An ordering or latching bug needs the order that latches.** Go to the state that sticks first (a cell without the image, then idle, then the cell with it), not the order the feature is normally shown in.
- **A test that passes on the parent is labelled in the status, not in the code.** If a test is kept as a guard or a negative control, the pre-review `STATUS.md` labels it "guard" (section 6). Its source comment says only what the test checks, in the style of section 4.4. A note such as "passes without this change; guards X" describes the patch against its parent, not the code, and does not belong in a comment that lands upstream. A guard that is left out of `STATUS.md` is reported as a finding in every round. A test that asserts a state another paint step overwrites is such a control (the edited cell's opaque edit fill covers the image, so "no image shown" holds with or without the guard); label it as a control in `STATUS.md` and list the untested guard in the decided file.
- **An exact count on process-wide state needs its own scope.** `UnitPythonComputeImages` asserts `TransientErrors.size() == 1` on a static set that other scenarios in the same binary write. Clear the state at the start of the scenario, or assert on the entry by key.
- **Test inputs come from the real producers, not only from the author.** Every MathML test built its formula with a single `<mrow>` under `<math>`; MathJax puts several children there, and that shape was broken. The service's own Pillow path wrote an `iCCP` chunk the allowlist refused. Each producer named in the plan has one test whose input is that producer's actual output.
- **A hunk with no deterministic test is listed once**, in the decided file, with the reason (which thread drops the last reference can only be seen with TSan; a dialog-only path whose tested twin makes the same move; a branch that needs an unexported class to reach). Then no reviewer reports it again. The delayed-release hunks were reported in six of seven rounds.

### 4.3 A test a reviewer can follow

- A short summary of one or two lines above each test says what it checks, and a `//` note before a step explains what that step sets up or checks when it is not obvious, including an expected value that is not obvious (why a count is still 1). The model is `engine/sc/qa/unit/tiledrendering/CellCursorTest.cxx` (section 4.4).
- One idea per test. Split a test that walks many cases, and drop cases that go through code the patch does not touch.
- `ScAddress` variables carry their A1 name (`aA1`, `aB1`, `aOtherA1`), because the formulas in the test use A1 references.
- No JSON in string literals: helpers take typed values and build the reply with `tools::JsonWriter` (`completeOk(2)`, `completeOk("#BUSY!")`).
- Assert only what the patch decides. When a reviewer leaves a behavior open (does `ISERROR` treat Busy as an error?), no assertion and no commit-message sentence settles it.
- Do not pin a by-product of the implementation. A test that asserts an accidental outcome (a value 63 arrays deep comes out as `[1]`) makes that outcome a promise; drop it, and if the behavior should change, say so in a follow-up instead (Kohei, 24834).
- Before adding a test, check whether an existing test already covers the code, or can be minimally extended to cover it. A second test of the same code adds review time and nothing else (Kohei, 24834).
- Do not assert on error message text; messages are reworded for good reasons. Assert the error code, or that the message is not empty, and when tests must tell error conditions apart, give the result an enum of conditions (`ResultKind`) and assert on that. A message passed through unchanged from the reply may be asserted (Kohei, 24834).

### 4.4 Comment style

Test comments and production comments each follow a template written by Kohei Yoshida:

- **Test comments:** `engine/sc/qa/unit/tiledrendering/CellCursorTest.cxx`.
- **Production comments:** `engine/sc/source/core/data/MatrixFormulas.cxx` and `engine/sc/inc/MatrixFormulas.hxx`, with `engine/sc/source/ui/view/SheetInventory.cxx` and `engine/sc/source/ui/inc/SheetInventory.hxx` as a second reference.

**Test comments**

- A summary of one or two lines above the test says what it checks, using "should" rather than "would". No `Given:` / `When:` / `Then:` openers, and no pre-merge notes such as "passes without this change" (section 4.2).
- Test prose describes what the user or the document sees. It does not name internal C++ symbols, source files, or implementation details.
- Do not repeat the summary under the test as a generic `// Check that ...` step comment. Write a step comment only where a multi-step test needs a signpost or an expected value is not obvious.
- Explain a shared setup or invariant once, on the first test, section, or helper that needs it. A brief repeat is fine where it helps a reader at that spot, but not the same boilerplate on every test (one anchor-character note appeared 13 times in the MathML tests).
- Keep the plain section headings of section 3.

**Production comments**

- Keep them lean: at most about 10 to 15 percent of lines, sentences of about 10 to 15 words, and no comment blocks of 40 or more words. Use a multi-line comment only for a genuinely subtle invariant.
- Open a helper or step comment with an imperative (`Get`, `Write`, `Collect`, `Test whether`, `Skip`), and name the actual parameters where that helps. Do not open with `The ...`, `Whether ...`, or a third-person verb (`Starts`, `Adds`).
- Use plain `//` on file-local helpers in a `.cxx`. Keep `///` or `/** */` for declarations in a `.hxx`.
- Avoid the phrasing tells `such as`, clauses chained with `so`, semicolons in prose, `e.g.`, and stacked `of` phrases.
- Assume the reader is a LibreOffice maintainer. State the one-line consequence for this code, not how another module (StarMath, the HTML tokenizer, the table builders) works internally.
- State each rule or invariant once, and drop a comment that only restates the code beside it.
- When shortening a comment, keep every qualifying condition and edge-case guard that changes its meaning. Shortening that drops a condition changes what the comment says.

## 5. Planning a feature

The plan is the spec that implementation and review are measured against. It must contain, in this order:

1. **Base and scope.** The base commit recorded as a sha, the branch, and what is out of scope for this change.
2. **Decisions.** One sentence each, with the `file:line` evidence, for every choice the brief left open. Where two mechanisms were possible, name the rejected one and why.
3. **Questions for Keith, asked before coding.** Every behavior, Excel-compatibility, policy, or interface question the planner cannot settle from the code, each with options and a recommendation. Coding does not start on a mechanism with an open question. Section 5.2 lists the questions that come up on every feature.
4. **The one mechanism.** Identity, ownership, or lifetime is decided once. Prefer an existing Calc concept (an `ScDrawObjData::Type`, a listener, a reference-update hook) over a name, a position, or a side table. A mechanism that Calc rewrites on ordinary paths (shape names, main-anchor cells, positions) is not an identity.
5. **Sibling-site table.** For each new flag, guard, hook, or branch, every reader and writer of the state it protects, one line per site, each `handled` or `parked`. Section 5.3 names the sets to grep.
6. **Bounds table.** For each new string or array from the service or the document: its maximum, where it is stored, and how often it is re-sent, re-hashed, or copied (per cell, per paint, per state frame).
7. **Skew table**, for any change to request or response JSON, a URL, a `dlsym` symbol, or IDL: new kit with old service, old kit with new service, new `sc` with old AddIn, each with the resulting cell text. New `dlsym` symbols are optional at load. Service claims are checked by running the exact emitted JSON through WriterAgent (`calc_range.materialize_inputs` for inputs), not assumed. The README Wire section names the WriterAgent version required.
8. **Consumer table**, for any new value kind, token type, `StackVar`, cell state or result flag: the convention in one sentence (invariant 17), then every site that reads a cell result or switches on the stack type, each `handled`, `deliberate: <what the user sees>` or `parked` (section 5.4).
9. **Decoder inventory**, for any bytes handed to a parser or decoder: per accepted format, what the decoder allocates or loops over, and the bound for each (section 5.5).
10. **Renderer table**, for anything drawn: one row per visual rule, one column per renderer (section 5.6).
11. **New-outcome table**, for any cache, eviction, lifetime or state the change adds: each outcome that was impossible before, and what every consumer does with it (section 5.7).
12. **Lifecycle matrix.** Every event in the template below, with `handle`, `accept`, or `out of scope`, a one-line why, and the test binary for each `handle`. An `accept` on a formula-composition row (`IFERROR`, two calls, `LET`/`LAMBDA`, function wizard) also states what the user sees. There is one matrix per feature, kept with the change's decided file (`collabora-decided/<change>.md`); it is frozen after round 1, fix jobs do not write their own, and new cells go to a follow-up list.
13. **Hard tests named for round 1.** At least: a persistence round trip, a view-level path, a structural operation, and undo of the most common edit. These are written with the first implementation, not debated later.
14. **Pre-existing bugs.** Anything found in shared code during research, each as its own change (section 3). If the feature will call the buggy shared pattern, grep every caller of the pattern now and decide one home for the fix. The two-undo-step picture insert was found in the feature, fixed for paste only, found again for Insert > Image, split out, and found a third time for an SVG title, over four rounds.
15. **Stack shape.** Which branch sits on which, and for each test file, which commit first adds the APIs it calls. Each commit is correct when it is the top of the stack: if it relies on a later commit (render fills a cache that only gc empties), either reorder them or say so in its `Limitations:` block. "Render without gc never evicts" was reported in two rounds running because neither was done. Round 1 of the image stack found the add-in branch not stacked on core, so its tests could not compile.
16. **Landing bar.** Section 7's default unless the plan says otherwise.
17. **Acceptance.** Which Jenkins targets (section 4.1) cover the change's tests.

The planner reads this document, the brief, the feature's design doc, and the code. The planner does not read history sections or prior review logs.

### 5.1 Lifecycle matrix template

Use these rows for any feature. Delete rows that cannot apply; do not skip rows because they look unlikely. The plot-image branch found one new row per review round for ten rounds, and the November stack found the rows marked † the same way.

| Group | Events |
|---|---|
| Cell store | recalc; lazy or async interpret after `TrackFormulas`; overwrite with a value; overwrite with a non-feature formula; overwrite with another feature formula; Delete Contents and the Delete key; formula-to-value; bulk `SetValues`, `SetFormulaCells`, `TransferCellValuesTo`, `CopyCellValuesFrom`; defined-name redefine; `IF`, `CHOOSE`, `IFERROR` branch not reached; error-argument short-circuit; two identical calls in one formula; two distinct calls in one formula, also in a shared session †; a formula that refers to its own cell †; function wizard and `ScSimpleFormulaCalculator`; conditional format and validation formulas; `LET` or `LAMBDA` in the cell's own formula; a `LAMBDA` value held in another cell; a threaded formula group that reaches `=PY()` through a `LAMBDA` or a name †; a cell clone (does it copy each transient bit?) †; each early return of `InterpretTail` (where is each transient bit cleared?) †; a compile-error formula † |
| Sheet structure | insert and delete row or column; insert, delete, move, copy sheet, and `DeleteTabs` of several †; cut-and-paste and drag move (`URM_MOVE`) †; sort with and without "include images"; hide, filter, unhide row or column; merge, including a merged range whose last row is hidden †; right-to-left sheet |
| Draw layer | user move and resize; Anchor menu To Cell, To Cell resize-with-cell, To Page; draw-mode copy and paste; Ctrl+drag copy; cross-sheet drag move; cell copy and paste; cut and paste; drag-move of a block; name-dialog rename; `MakeNameUnique` on paste; group and ungroup |
| Rendering † | `ScGridWindow::DrawContent`; print and PDF (`ScPrintFunc`); `DrawToDev` callers (copy as image, thumbnail, `docuno` render); `DrawRotated`; cell protection "Hide all" and "Hide when printing" (`sc::isCellContentHidden`, `lcl_HidePrint`); merged origin scrolled out of view; a state change that leaves the cell value unchanged (it needs an explicit `PostPaint` or broadcast, and a tiledrendering test of the invalidation). Grep the callers of `DrawSparklines` and `DrawStrings` for the full renderer list |
| Persistence and undo | ODS save and reload; XLSX save and reload; undo and redo of every `handle` row above; a fix that drops state on delete also restores it on undo; clipboard and undo documents; flush during import or in-progress undo; document close |
| Online | lazy interpret during tile paint; interpret during export; result arriving for an off-screen cell; a cell that was never painted (other sheet, AutoCalc off) †; several views and tile invalidation; manual recalc mode |
| UI † | read-only document and read-only view; protected sheet; in-place edit active; each surface: menubar, notebookbar, context menu (`readOnlyDisabled` is ignored for non-UNO commands, so a non-UNO command needs its own check); item shown when the feature or the service is off; each transition of a status or popup: none to error, error to the same error, error to another error, error to none, error to `#BUSY!`, cursor move between two cells with the same formula text |
| Wire and wsd † | each field absent, `null`, wrong type, empty, over its cap; pretty-printed input; trailing garbage; non-200 replies; every exit path of each new wsd command (invariant 14), with its reply, its `protocol.txt` line, and its browser string; document closing mid-request; no editable view present; when two components hold a timeout for one operation, which fires first |
| Settings and document properties † | property added, removed, re-added with the same value, changed during recalc, undo, or load; dialog remove-all then re-add; a document with no `=PY()` cells; each session mode; setting changed while kits are running; first evaluation before the setting is installed |

### 5.2 Questions to settle in the plan

Each of these was decided by Keith only after several rounds had polished the other answer. Ask the ones that apply, with a recommendation.

- **What does Excel do?** Probe live Excel or cite a source; do not write "as in Excel" from memory. (Row growth for in-cell images was tuned for four rounds, then removed to match Excel.)
- **What does the cell hold** when the visible result is not a value (an image, a pending call)? An image is the cell's result, as a general image token (Kohei, 21132); otherwise empty, like an Excel picture in a cell, unless decided otherwise.
- **What is bounded, and at what size?** Every new field (invariant 3). Which image formats, and is a compressed or vector format worth its decode risk? Each accepted format costs a decoder audit (section 5.5) and, on the image stack, about one review round. Recommend the smallest set that serves the feature (PNG is matplotlib's default) and add formats as follow-up changes.
- **What does a consumer see?** For a new result type, the one-sentence convention of invariant 17, including the direct-on-stack case and what `TYPE`, `CELL("TYPE")`, `ISTEXT`, `ISBLANK`, `N` and `COUNTA` answer.
- **Is it saved, and in which formats?** For each export filter (ODS, XLSX, XLS, HTML, CSV, dBase), what is written and what a reload shows.
- **How much is retained?** Memory per result, how many results a document can hold, and whether there is a budget. This was asked in round 2 and raised again in rounds 3, 5 and 6, because the answer ("no budget") was in a triage file and not in the plan.
- **What does it draw over?** Grid line, borders (thick ones too), text, marks, sparklines, data bars. An inset or a z-order is a decision. "Leave it" is an answer, and it goes in the plan so reviewers stop raising it.
- **Hidden or disabled?** Invariant 19 answers it; say which surfaces show the command.
- **Who sees it?** Tracebacks, stdout, and errors in a shared document; what goes to logs and admin dumps.
- **What scope does a command have** (one user, one document, every session), does it confirm, and when is it shown?
- **How does a runtime change reach running kits**, or is "needs new kits" the documented answer?
- **Interface shape.** New methods on an existing UNO interface or a new interface; nothing has shipped, so reshape now if there is a reason.
- **Version skew.** Must kit and service ship together? Which WriterAgent version is the minimum?
- **Composition.** Two calls in one cell: which wins? Nested `LET`/`LAMBDA`? A reference to the cell itself?
- **Error vocabulary.** What Python receives for an error cell (stable ASCII tokens), and whether a 1×1 range behaves like a single reference. Describe arguments by Calc stack type (`svSingleRef`, `svDoubleRef`, `svMatrix`), not "single cell".

### 5.3 Sibling sets to grep in round 0

A guard that lands on one site and misses its twin was the largest code-defect class in November: "pending keeps the previous spill" gained one more site per round for four rounds. List these in the plan's sibling-site table before writing code.

- Every exit of `InterpretTail` (matrix, scalar, error, empty RPN, compile error) and `ScInterpreter::Init`.
- Both drain sites of `ProcessPendingMatrixResizes`, and `ScDocShell::ResolveSpilledOutputs`.
- Every caller of `Mark`/`UnmarkFormulaSpilled`, `MarkPendingMatrixResize`, `ResizeMatrixFormula`, and each `SetPython*` setter.
- Every `IsIn*()` guard the neighbouring code already checks: `IsInInterpreter`, `IsInLayoutStrings`, `IsInDtorClear`, `IsThreadedGroupCalcInProgress`, `IsMatrixResizeGuarded`, `IsInUndo`.
- The `ScFormulaCell` copy constructor and clone paths, for every new member.
- Every operator in a family (`+ - * / ^ & =` and the comparison matrix path), not only the one in the bug report.
- Every `SC_ADDINARG_*` case and every stack-type case in `ScExternal`; both `FillMixedArray` overloads.
- Every `URM_*` mode, and Insert, Delete, Move, and Copy tab.
- Every renderer (the Rendering row above).
- Every log and dump site of a URL, header, or buffer: `grep -n 'getUrl()\|dumpState\|dumpHex\|ex.what()' net/ wsd/`.
- Every UI surface that shows or gates the command; a gate duplicated in two files (`inputhdl.cxx` and `tabvwsha.cxx`) becomes one function.
- For a new command slot: the `HasEditView` finish-input switch in `ScCellShell::ExecuteEdit` (a slot missing from it reads the cell before the edit is committed); the state method against the execute method (state must not interpret; execute may); read-only document and read-only view; the browser allowlist in `Definitions.MenuCommands.ts`.
- For any code that creates a draw object: everything the constructor and the setters record as undo before the insert (`SdrGrafObj`'s constructor sets name, title and description for an SVG), and every other caller of the same create-name-insert pattern (`lcl_InsertGraphic`, `PasteGraphic`, `PasteDraw`).
- For anything the kit sends to the browser: the client code that consumes it (`browser/src/`), including what the client does on an error or a miss.
- For an undo bracket that is added or moved: everything inside it that has a document-wide side effect (`EnsureGraphicNames` names every unnamed picture on every sheet, so inside a paste group one undo un-names them all), and the label the outermost bracket gives the undo list for every caller, not only the feature's. Where the object is not yet inserted, undo off around the setup is the svx precedent (`SdrEditView::InsertObjectAtView`) and leaves nothing to undo.

### 5.4 A new result type: the consumer sweep

Adding a `StackVar`, a token type or a cell-result kind changes the meaning of every line that assumed "a formula cell that is not a value is a string or empty". Reviewers found these sites one batch per round for six rounds. Do the sweep once, in round 0, and put the table in the plan.

Grep these, at the base sha, and give every hit a row:

1. **Every `switch` on the stack type** in `sc/source/core/tool/interpr*.cxx` and what its `default:` does: `git grep -n 'case svString' -- engine/sc/source/core/tool/`. Each function with an `svString` case needs a decision for the new type. The ones missed on the image stack: `Compare`, `ScT`, `GetMatrix`, `JumpMatrix`, `ScAnd`/`ScOr`/`ScXor`, `PutMatrixValue`, `IterateParameters`, `IterateParametersIfs`, the `_MS` functions, `MATCH`, `XMATCH`, `FillEntry`, `XLOOKUP`, `GetDBParams`, `HYPERLINK`, `EXPAND`, `PERCENTOF`, `TYPE`, and all `SC_ADDINARG_*` cases of `ScExternal`.
2. **Every fallback from "not a value" to a string**: `IsValue()` followed by `GetString()`, and `hasString()` / `hasNumeric()` on a formula cell, under `sc/source/core`. Missed: `ScInterpreter::IsString`, `ScValue`, `ScMatValue`, `GetCellString`, `GetStringForFormula`, `AppendTextOfCell`, `FillMatrixHandler`, `ToMatrixHandler`, `ResolveStaticReference`, `ScDBQueryDataIterator` (`DGET`), `ScRangeToSequence` (`lcl_HasErrors`, `FillMixedArray`), `ScColumn::HasStringData`, `CELL("TYPE")`, `CreateStringArr`, `CreateCellArr`, `SetSbxVariable`, `ScFunctionAccess::callFunction`.
3. **Every exporter and formatter**: ODS, XLSX (`SaveXml`), XLS (`WriteContents`), HTML, CSV, dBase, `ScCellFormat::GetString` (a number format with a text section), formula-to-value.
4. **Every iterator and aggregate that reads a cell as a value**: `ScValueIterator` (`bTextAsZero`: after `GetErrorOrValue` fails, its fallback returns 0.0, so an image in a range counts as 0 in `MINA`/`MAXA`/`AVERAGEA`/`STDEVA`/`VARA` and their population forms), and the single-reference `bTextAsZero && aCell.hasString()` sites (`ScMin`, `ScMax` and their twins), which skip an image because it has no string. For each, the row says what the function does with text and what it does with the new type, so range, single reference and direct argument agree. The same question applies to the query side: the sorted-range binary search in `queryiter.cxx` and the Top N autofilter in `table3.cxx` both read a non-string cell as a number.
5. **Every place that compares or copies a result without going through the interpreter**: the iteration convergence test in `formulacell.cxx` (a circular formula with an image result never converges), Paste Special "values only", formula-to-value, and the UNO cell type (`getType`, `getDataArray`, which must agree with each other).
6. **Every way the value travels**: a single reference, a range that becomes a matrix, a matrix formula's non-origin cells, a direct token from `VLOOKUP` or a `LAMBDA`, an external reference, a Basic argument, a UNO `getDataArray`, a threaded formula group.

Then:

- Write the code for every `handled` row in round 1, not as findings arrive.
- Write one table-driven test per way of travelling: each function on a reference, on a range, and on `VLOOKUP(1;A1:B1;2;0)` for the direct case. Each row carries its formula in the assertion message.
- Lifetime and threading code keys on the raw token, not on a predicate an error can mask. `ScFormulaResult::GetType()` answers `svError` whenever an error is set, so `IsImage()` is false for a result that still holds an image token.
- The commit message states the convention with its exceptions. "Reading a number or text from it is #VALUE!" was contradicted by the commit's own tests for three rounds; the sentence a reviewer tests every site against has to be exactly true.

### 5.5 Bytes handed to a decoder

A pre-check that reads a header and trusts it is only as good as the agreement between the header reader and the decoder. On the image stack they disagreed in eight ways, found over five rounds. Before accepting a format, read the vcl reader and the bundled library's limits, and fill in this table in the plan:

| Question, per accepted format | Where the answer was missed |
|---|---|
| Does the size detector read the same bytes the decoder uses for its allocation? | PNG: the detector read fixed offsets and the decoder took a chunk before IHDR. GIF: the detector read the logical screen and the decoder allocated each frame's own size |
| Can the file make the decoder decode something else? | SVG `data:` images in any format; PNG `msOG` (an embedded GIF); a BMP trailer that starts an animation reader |
| What does the decoder store or allocate per item, whatever the pixel size? | PNG zTXt, iTXt and iCCP (8 MB each, about 1,000 allowed); APNG fcTL and fdAT chunks stored even with no acTL |
| What does it loop over, and is any step worse than linear? | GIF frames (800,000 one-pixel frames); a sorted insert per fdAT chunk (quadratic) |
| What does it do with truncated or corrupt data? | PNG, JPEG and GIF keep a partial image and report success. A JPEG that hits vcl's 100-scan limit, or has only a header, comes back as a black image of the declared size, so "bounded by 100 scans" is not a refusal |
| Does another detector claim the bytes first? | A WebP whose first 8 KiB contain `<svg` is detected as SVG |
| What are the library's compiled limits, and does vcl set any? | libpng `USER_CHUNK_MALLOC_MAX` and `USER_CHUNK_CACHE_MAX`; vcl sets none |
| What bounds the CPU time, and is the bound ours or inherited? | JPEG: only vcl's 100-scan limit bounds a progressive file at 16 Mpx; it was not named and not measured |
| Where does an allocation failure go? | vcl catches `std::bad_alloc` for the bitmap and reports a plain decode failure, so "a decode out of memory is retried" was false for the one allocation that matters |
| Does a later re-decode use the same format? | Swap-in goes through `GfxLink::LoadNative` with the link's own type, so it does; check it for any new path |
| Does the decoder re-parse its header on each incremental feed? | vcl feeds libwebp 4096 bytes at a time and libwebp restarts the VP8L header on every append: quadratic (11.5 MiB took 45 s) |
| Does the decoder keep inflating or decompressing after the image is complete? | GIF LZW: `bOverreadBlock` is cleared after each block, so a 12 MiB GIF with one 64x64 frame decompressed and dropped 30 GiB. PNG IDAT after the last row is inflated and dropped |
| What does it allocate per header field, not per pixel? | WebP prefix groups: 65,536 groups x 5,004 codes = 1.3 GiB from 295 KiB |
| Does the format detector itself scan the whole file before our bound runs? | `Detect(true)` calls `IsGIFAnimated`, which walks every frame |

Rules that follow:

- **Allowlist.** The pre-check walks the container and accepts only the structure it names (for PNG: IHDR first with length 13, then a fixed set of chunk types, each with a count or size bound, then IEND). Everything else is refused. Refusing slightly more than the decoder would is the right side to err on.
- **Three bounds, not one**: pixels, items (frames, chunks) and bytes before decode. Each is a named constant, tested at 0, 1 and limit + 1.
- **The post-decode check stays** as a backstop, and its comment says which inputs only it catches, or that it catches none.
- **Probe the library** for any claim about what it accepts (section 4.1), and for the decode time of the worst accepted input of each format. An inherited bound (a vcl or library limit the pre-check relies on) is named in the code comment and the README. Inflating or decompressing data after the image is complete and dropping it (PNG IDAT, GIF LZW) is one class of inherited bound.
- **A format whose bound cannot be read from a short header walk is not accepted.** WebP (prefix groups, header re-parse per feed) and GIF (LZW after the frame, the detector's frame walk) are the examples.
- **Each allowlist row is justified by a writer**: which real producer (matplotlib, Pillow) emits the chunk. A harmless fixed-size chunk that common writers emit (gAMA, sRGB, cHRM) is a decision for the plan, not for a later round.
- **Each producer's real output is run through the allowlist** in round 0, in every mode the producer has: matplotlib's default, and Pillow with and without a colour profile (Pillow writes `iCCP` when the image has one, and the allowlist turned those images into `#VALUE!`). Where the allowlist stays narrow, the producer is changed to fit it (strip the profile in the service).
- **When a format or option is dropped on one side of the wire, grep the other repo.** The add-in stopped accepting WebP while the service's config still offered `webp` as a plot format.
- **The measured decode time of the worst accepted input is in the README**, per format, with the size of the input (a 1.1 KB arithmetic-coded progressive JPEG at 4096 x 4096 takes about 1 s; a 12.5 MB PNG of 1 x 1 pixels inflates and drops 12.9 GiB in about 0.9 s). Stated, they are a decision; unstated, they are a finding in each round.
- **A comment that says a check "changes no result" is tested or weakened.** Two such comments were wrong: the pre-check refused inputs the decoder would have cut short.
- **A sentence about another module's error path is traced to where that module catches.** "Retried", "transient" and "refused" are claims about code in vcl or a library, not about the add-in's own `catch`.
- **A decoder limit that belongs in shared code** (`png_set_chunk_malloc_max` in vcl) is its own change; the add-in does not wait for it.
- **The message and README say "refused before decode" only for what the pre-check refuses.** Anything decoded and then refused is described that way.

### 5.6 More than one renderer

A cell is drawn by `ScOutputData` (window, tiles, print, PDF, `DrawToDev`), by `CellPrimitiveBuilder` (primitive tiles and vector content) and by the browser's vector client. Each visual rule gets a row in the plan and a cell per renderer, with the `file:line` that implements it:

- the rectangle, and which pixel holds the grid line and the border;
- the fit rule (one shared helper, not two copies);
- z-order against background, borders, sparklines, text, marks;
- each hide condition (Show Formula, protection, Hide when printing, the cell being edited, a data bar or icon set with "show value" off, a conditional format that hides the value, `bEmptyCellText`). All renderers call one shared predicate; two hand-written lists disagreed in the first round and again in the eighth. Shared helpers go where the shared ones already are (`CellTextFit.hxx`), not in one renderer's header;
- anything drawn by more than one block or tile (a merged range across a block boundary): drawn once or clipped per block, with a test that uses a half-transparent image, since an opaque one hides a double draw;
- what each paint costs for one large image: a direct `Graphic::Draw` rescales the full bitmap for every tile it touches;
- wrappers and clips (a tagged-PDF element, a pushed clip region) are opened when the first item is found, not once per call in every document;
- right-to-left: who mirrors, the engine or the client, for a bitmap and for a decomposed vector graphic;
- a merged range: origin out of view, origin in another block, hidden rows and columns inside it;
- cost per paint: no loop over the rows of a merge or the cells of a sheet (invariant 12);
- repaint trigger versus drawn extent: a merged image draws from any cell of its range, but `FindChanged` only looks at the formula cells in the scan, so a change is missed when the origin is outside the scanned rows or columns. Vector content has the same gap in another form: a result change marks only the origin row dirty, so when that row is hidden the partial rebuild skips the visible rows of the merge and the browser loses the image (and merged text) while tiles keep it. For each renderer, name what is marked dirty and what is redrawn, with the origin hidden, filtered and out of view.

Every z-order comment names the renderer it describes: window and tiles put the image under the text, the builder, browser and print over it. A comment that says "as in" another renderer was wrong.

A change to the order or geometry of something every document draws (formula marks, error marks, sparklines) is a shared change (section 3): move only what the feature needs, and give it its own test without the feature.

### 5.7 A new outcome and its consumers

When a change makes something possible that could not happen before, every consumer of that thing was written without it. List each new outcome and trace each consumer, across the process boundary:

| New outcome | Consumer that was not written for it |
|---|---|
| The kit can answer `notfound` for a graphic (eviction) | The browser marks the checksum unavailable for good, so the cell stays blank in that view |
| A slot can be hidden | The dispatch controller latches the hidden state |
| A formula cell result can be neither value nor string | Section 5.4 |
| A token can hold an object that must die on the main thread | Every `Clone()` and every result replacement on a calculation thread |
| `SetName` on a new object records undo | Every caller that names an object before inserting it |

For a cache or an eviction, also state: who holds a reference to an entry and for how long (each view, each client, across an inactive tab), what a late request gets, what the walk costs when the cache is empty, and what it costs per push in a long session (a walk over every row ever served grows with the session; a count per entry or a "names changed" flag does not). A grace period is described in the unit it is counted in ("one more answer by any view of the document"), so nobody reads it as a time or as per client.

A fix in a component several applications share (`VectorResourceTracker`, `Primitive2dJsonProcessor`, `VectorResourceCache`) says which applications it changes, and is scoped to Calc unless the others need it. Clearing a client's "unavailable" mark must separate "the kit no longer has it" (ask again when named) from "the browser could not decode it" (do not). The sink that records "unavailable" takes the cause (`notfound`, decode failure, no data), so a flag on a shared tracker is not set for causes the engine cannot reverse, and clearing removes only the `notfound` marks, never every unavailable mark. The rule held; `replacePart` still cleared every mark.

### 5.8 Feeding a foreign importer

When a change hands untrusted markup to an existing importer (MathML from HTML import or paste to starmath's MathML importer), the importer was written for its own files and the change adds a new way in. The plan lists, from the importer's source:

- **its amplification**: where a small input makes a large allocation or loop (a matrix table is resized to columns x rows from the declared sizes; a stack rescan per tag is quadratic);
- **its drop rules, at four levels, not one**. An allowlist of element names matched the importer's tables exactly and still let through three blocking losses:
  - *element*: unknown elements and their subtrees are dropped silently;
  - *attribute*: an attribute changes which code path an element takes (`<mover>` with any attribute goes to `HandleAccent`, and the accent is lost; `<mfrac linethickness="0">` becomes a plain fraction; `<menclose notation>` is ignored);
  - *structure*: the same elements in another arrangement mean something else (several children directly under `<math>` become one line each; an odd script count in `<mmultiscripts>` drops one);
  - *content*: text is re-read as the target's own syntax (`<mi>div</mi>`, `in`, `or` vanish as StarMath keywords; long entity names are cut at a shorter known one), and an annotation in the target's own format (`StarMath 5.0`) replaces the whole formula;
- **its failure modes**: what it throws and from which phase. starmath throws `std::range_error` from layout, not from parsing, at a node depth (1024) lower than the collector's own bound, and the caller caught only `uno::Exception`. The entry's depth bound is the importer's lowest one, and the call is wrapped for `std::exception`;
- **its success report**: whether "loaded" means "read something". A wrong `xmlns` on the root loads an empty formula and reports success; check the result is not empty before dropping the fallback text;
- **what stays alive**: one loaded document per object until layout, so the number of objects per import is a bound like any other;
- **its limits**: every limit the new entry exposes gets a test at limit and limit + 1.

**Probe the stock importer with real producer output in round 0.** Collect one sample each from the producers that matter (for MathML: MathJax, KaTeX, pandoc, Wikipedia, LaTeXML, Word's HTML), with an accent, a binomial, a matrix, a numbered equation and a multi-part expression. Load each in the system LibreOffice (`soffice --convert-to`, a `.mml` file) and read back the formula text. This is the importer equivalent of the library probe in section 4.1, it takes minutes, and it is how both the accent loss and the one-line-per-child loss were found, in round 6, after five rounds of reading the collector. The samples then become the tests (section 4.2).

**What to do with an importer weakness.** The importer's own fix is a separate change (section 5, item 14). The new entry still has to choose, per weakness, in the plan:

- *normalise* where a rewrite makes the input safe (wrap the root's children in one `<mrow>`);
- *refuse* (keep the text) where it cannot (an accent attribute, a `StarMath` annotation, a namespace other than MathML), until the importer is fixed;
- *state* it in `Limitations:` with the measured cost where neither is wanted (table size).

"Pre-existing" does not lower the severity when the new entry is what makes common input reach it: a crash or a silently wrong formula from a web page is a blocker for the entry, whoever wrote the importer.

## 6. Implementing and fixing

- Do not build or run tests locally (section 4.1). Jenkins (`gerrit_linux_gcc_main` and `gerrit_linux_clang_dbgutil_main`, which build with Python compute enabled and run `scaddins_pythoncompute`, `unit-python-compute`, `sc_ucalc`, and `sc_tiledrendering`) is the build. Inspect new C++ against `engine/compilerplugins/clang` before upload.
- **Test first for every reported bug.** Write the test the review asked for and trace it through the current code before changing production code. If the trace shows the test would pass unchanged, report `NO-REPRO` with the trace and do not add code. On the plot-image branch, three of eleven approved fixes in one round were redundant, and test-first was the only step that caught them.
- **Mutation check by trace.** For each new test, state in `STATUS.md` which line of the fix it depends on and why it fails without it.
- A fix sketch from a review is a hint. Reproduce, then take the smallest correct change, which may differ from the sketch. Three sketches applied as written caused the next round's finding ("erase the entry" without a reply or drain; `readOnlyDisabled` on a non-UNO command; a cell-store lookup added to a destructor). A sketch that breaks an invariant in section 2 is not applied; say so in `STATUS.md`.
- **Fix the class, not the instance.** When a finding names one site, enumerate the class (section 5.3) in the same round, fix it at the lowest common choke point, and list each site as handled or parked in `STATUS.md`. Row delete, formula-to-value, `SetValues`, and name recompilation are one class; they surfaced in four separate rounds because nobody did this. Credential redaction took seven rounds one call site at a time.
- **A fix that adds state is a small feature.** A fix that adds a cache, an eviction, a guard scope, a flag, a state item or a new lifetime gets its own rows in the plan's tables before it is coded: its consumers (section 5.7), its siblings (section 5.3) and its cost. Three of the last four blocking findings on the image stack were in code a fix round had added: the visibility item, the undo guard that began after the constructor, and the bitmap-cache eviction. If the smallest fix needs a mechanism, say so in `STATUS.md` and have that mechanism reviewed as new code, with the interdiff, in the next round. A mechanism in shared code (a cache eviction in drawinglayer, a re-ask rule in the browser's resource tracker, a paint-order change for every document) goes in its own change below the feature, with its own test that does not use the feature (section 3). Folded into the feature commit it made that commit four changes in one, and the next reviewer asked for the split.
- **A finding in a class triggers the sweep, once.** When a reviewer reports the second site of a class (a second `default:` that gives `Err:502`, a second chunk type the pre-check ignores), stop fixing sites. Do the round-0 sweep for that class (sections 5.4 to 5.6), put the table in the decided file, and fix or park every row in one round.
- **Do not fix a mechanism that has an open question.** If a finding needs Keith's decision, the change stops until he decides. No fix or review round runs on that mechanism in the meantime; rounds spent refining row growth, the README wire paragraphs, and the `#BUSY!` string compare were all deleted by the decisions that followed.
- **Prove the prose.** After every fix, grep the commit message, the README, `coolwsd.xml.in`, `wsd/protocol.txt`, the IDL comments, and nearby code comments for each symbol, number, and behavior you changed or removed. Every "every", "never", "all", "strict", or "RFC" in them has a test that enumerates the set, or weaker wording. Prose that disagreed with the code was the largest finding class of the whole stack (about 90 findings), and most of it was written by a fix round.
- A fix prompt for one change does not include message or documentation nits; those are batched into the last amend (section 8).
- Put deviations in `STATUS.md`: what was skipped, why, which test could not be reached and by which binary. Claims in a status file are produced by a command (`git grep`, `wc -c`, a test run), not from memory.
- Do not edit the decided file or the matrix from a fix round. Propose the sentence in `STATUS.md`. A decided-file entry says "fixed" only with the SHA and `file:line` that contain the fix; ten entries said "fixed" for code that was in no revision.
- End with `STATUS: DONE`, `STATUS: UNBUILT`, or `STATUS: STUCK <reason>`.

## 7. Reviewing

Severity, defined once so the verdict means something:

| Severity | Means | Needs |
|---|---|---|
| blocker | Data loss, crash or use-after-free, unbounded growth, silent deletion without undo, wrong-cell or wrong-sheet mutation, build or link failure in a supported configuration, a test that cannot pass | A `file:line` trace the fixer can walk, or test code |
| high | A `handle` cell of the matrix is not met, or an invariant in section 2 is violated | A trace |
| medium | A gap outside the matrix, a `handle` cell without a test, or cost that grows with document size on a hot path | A sentence |
| nit | Style, naming, comments, duplication | Optional |

**Landing bar.** Ready to land means no blocker and no high. Mediums and nits are listed and go to the final batch or a follow-up; they do not block, and a reviewer is not asked whether they should. The reviewer ends with `Blocking findings: N`, and that line is the only verdict; "MERGE AFTER FIXES" on a list of lows is not a verdict. The human decides landing.

Rules for the reviewer:

- Read this document, the change's decided file, the matrix, and `RECONSIDER-collabora.md` before the diff. Do not reopen an `accept`, an `out of scope` cell, a decided item, or a parked item without new evidence, and say what the evidence is (`file:line`, a trace, a failing test). "Not re-litigating, but" is reopening. Twelve decided or parked items were raised again in November, some three times.
- **Every review brief carries the decided list**, including a brief for a "fresh" review. Fresh means the reviewer has not seen earlier findings; it does not mean the reviewer is ignorant of decisions. The brief quotes the settled items and the dropped items with their one-line reasons (for the image stack: no memory budget, thick borders left, the delayed-release test, the 15-twip strip, `WIP:` subjects, terse messages). On the image stack the traced rounds were briefed without that list and raised eleven settled items again, some in three rounds, and one dropped item (token-pointer change detection) was then implemented because nobody saw it had been dropped. A decision made during triage is copied into the change's decided file the same day; a decision that lives only in a triage report does not exist for the next reviewer.
- **The decided file exists from round 0**, at `collabora-decided/<change>.md`, even when it holds only the plan's answers. Two reviews on 14 December still opened with "no decided file was supplied"; one of them took the settled items from this document instead, which only works for the items listed here. A review job that cannot find the file stops and says so.
- **A decided entry is a full sentence and is kept true.** An entry that is only an identifier from another report ("HM-B1, HM-S1/S4/S5 settled") cannot be checked, so the reviewer raises the item again. When code moves away from a decision, the same change marks the entry "superseded by <sha>: <new rule>". File 675 still listed the old paint order and two "dropped" items that had since been implemented, and three reviewers spent time reconciling it. A finding that is neither fixed nor refused is entered as parked with its reason on the day of the triage; "rescale per paint" was reported in rounds 5 and 6 because it was in neither state.
- **The brief names the angles for the kind of change.** A brief that says "review this commit" gets a diff review. The round-6 briefs listed the questions of sections 5.4 to 5.8 for each commit (for the importer: "enumerate the elements the importer handles and compare with what the check lets through; try the output of each producer") and allowed probes outside the repo; that is what found the three importer blockers. Reviewers that read only the diff, the council included, could not see them, because the defect was in code the diff does not touch.
- **A boundary gets a reviewer who reads the other side.** For bytes handed to a decoder, markup handed to an importer, or a message handed to the browser, one reviewer in round 1 is told to read and probe the consumer, not the patch.
- **Every review job is given this document.** A review written without it asked for a commit split, a release note and a "MERGE AFTER FIXES" verdict, all of which the rules settle.
- **After a rework, the interdiff gets the most care.** The reviewer is given the previous reviewed sha and reads `git diff <old> <new>` first, as new code with no history. Fix-round code produced most late blocking findings.
- **Hunt the class.** A reviewer who finds one site of a class (one more switch without the new case, one more chunk type) greps for the rest before reporting, and reports the class with its site list, so the fixer gets one finding and not one per round.
- **Do not raise:** `WIP:` in a subject; "build and run locally"; message length or the missing "what was missing / Now" shape (section 9); a test that is labelled a guard or control; a hunk the decided file lists as untestable. A council triage ends with `Blocking findings: N` like any other review, not with "MERGE AFTER FIXES" or "APPROVE".
- **A cheap reviewer's "APPROVE" on a mechanism is not evidence.** One approved the undo path after checking only the insert and missed the rename action before it; one approved the renderer and missed the grid-line pixel on every image cell. Use the cheaper reviewers to widen the search, and count a path as checked only when the triage names the `file:line` trace.
- **A security-sensitive change gets one attacker-style review in round 1**, by the strongest reviewer, with the decoder inventory (section 5.5) in hand and permission to probe libraries outside the repo.
- **Trace, do not skim.** Walk each new path through the layers with concrete values: the interpreter, the AddIn, the kit, wsd, and back. For each new test, trace its setup through the code and confirm the setup is accepted and the assertion can fail. Check each sentence of the commit message against the diff. Every clean verdict from a diff-reading review was overturned by a reviewer who traced: a six-step livelock, two timers racing, a destructor running after its column, a test whose row delete `HasBlockMatrixFragment` refuses.
- Verify a claim at `file:line` before reporting it, and do not write "verified" or "would fail without the fix" without having traced it. For a claim about Calc behavior, probe live Calc.
- Round 1 reviews the whole diff against the matrix. Every later round reviews the delta since the last reviewed commit plus closure of the prior findings. Do not re-read the squash for new nits. The last round is one full trace of the whole change (section 8).
- List every finding with an explicit severity tag (`**BLOCKER**`, `**HIGH**`, `**MEDIUM**`, `**LOW**`, or `**NIT**`). Keep a complete, severity-tagged inventory of all nits and minor findings (no cap). Nits are listed separately from the DO / DO NOT / PARK triage; they do not block landing.
- No "INFO, no action" entries, no finding you call unreachable yourself, and no hardening for a state that cannot occur.
- A fix sketch names the smallest change and the existing helper, and does not break an invariant in section 2 (no new idle flush, setting, or protocol). Before proposing one, check the precedent next to the code (what the sibling slot, the sibling renderer, the sibling insert path already does) and check the sketch's own premise at `file:line`. Two round-1 sketches on the image stack were wrong (a "redundant" undo bracket that was needed, a "needless" assignment the constructor made necessary), and one sent the stack through an sfx2 dependency that `bDisable` made unnecessary. A test proposal is test code using existing helpers and names the binary. "Add a test for X" without code is a nit.
- A bug that predates the patch, including behavior of a parent change in the stack, is labelled `pre-existing` and proposed as a separate change. It is not a finding against the patch.
- Do not ask for a commit split, a clang-format reflow of untouched lines, or dropping `WIP:`; sections 3 and 9 settle those.
- In round 1, read new tests against section 4.3 and new names against section 3. Kohei's Code-Review-1 on 21451 PS9 was 13 comments of this kind and no logic bug; for a Collabora reviewer these are not optional nits.
- Do not build in a checkout other reviewers are reading. Hand the test code to the fixer, who runs it first (section 6).
- Output in this order: findings with severity and `file:line` (including every nit); root causes marked `change` or `accept`; DO, DO NOT, PARK lists; then a separate complete nit inventory. End with `Blocking findings: N`.

## 8. Round budget

| Round | Work | Exit |
|---|---|---|
| 0 | Plan with every item in section 5, including the tables of 5.4 to 5.8 that apply and the probes they call for (library, stock importer, producer output); Keith answers the questions | No open question on any mechanism; every table row is `handled`, `deliberate` or `parked` |
| 1 | Implement with the hard tests and every `handled` row; the author's pre-review pass (below); one full-diff review against the matrix and the tables by the strongest reviewer available; test-first fixes | Every `handle` cell and `handled` row has code and a test |
| 2 | Delta review on the landing bar; test-first fixes | No blocker, no high |
| 3 | One full trace of the whole change by the strongest reviewer; then one final amend with every batched message, README, and nit item | `Blocking findings: 0`; land |

- **The author's pre-review pass.** Before the first review, the coder writes into `STATUS.md`, each produced by a command or a trace:
  1. For every new test: the production line it depends on, or the label "guard" (section 4.2).
  2. For every sentence of the commit message and README that says "every", "any", "only", "always", "never" or names a bound: the test that enumerates it, or weaker wording.
  3. The grep output behind each table of sections 5.4 to 5.7, with the count of hits and the count of rows.
  4. For every new loop on a paint, push or per-cell path: what N is and how often it runs.
  5. For every guard scope (`EnableUndo(false)`, a clip, a map mode): the first and last statement it covers, and that it is restored on every exit.
  6. The clang plugin checklist of section 4.1, run over every added line, tests included.
  7. For every refusal or error test: the other behaviour that would give the same assertion, and why the input rules it out (section 4.2).
  8. For every sentence about an error path in another module ("retried", "refused before decode"): the `file:line` in that module that makes it true.

  Each of these was a finding in at least three rounds of the image stack, and each takes the author minutes.
- **The strongest reviewer goes first, not last.** A cheaper reviewer converging means only that it has run out of things it can see. In November each such convergence was followed by a stronger reviewer finding a high or a crash, on four changes.
- **`Blocking findings: 0` ends the loop.** An approval does not queue another job. Nits never count as real bugs for the purpose of another round.
- **Prefer bottom-up.** Work on the lowest moving change first where you can; every amend below forces a restack and a re-review above. Jumping to a higher change is allowed when it is not blocked by the one below. Four message-and-docs amends of 19188 in one afternoon forced three restacks of 21132. A review of a SHA that has been superseded is discarded, not triaged.
- **Message and documentation edits happen once**, in the final amend after the code has converged, unless a sentence has become false.
- At the limit, land as experimental with the accepted limitations in the commit message, or split the commit. "Not ready" with no finish line is not an outcome. The plot-image branch ran eleven single rounds and four parallel rounds; the last two parallel rounds found no blocker and no high and still said "not ready" five times each, because no bar had been set.

## 9. Commits and Gerrit

- Series shape: keep whole features together (do not split a single feature into tiny separable helper commits unless a reviewer asks). Stack dependent features cleanly on top of each other so each commit builds and passes on its own.
- Commit message rules:
  - The subject starts with an area prefix (`sc:`, `kit:`, `wsd:`, `CODA:`, `mocha:`). Keep `WIP:` in front while the change has open `TODO:` lines.
  - The body is plain paragraphs: what the user saw or what was missing, then the cause or mechanism, then a "Now ..." paragraph with what the patch does. Aim for about 400 to 1,000 bytes of prose. Once a message has been uploaded, it stays terse and close to its uploaded wording: small word changes and at most one added line per round (Keith, December 2026). A reviewer checks that each sentence is true and that real limitations are listed; length and shape are not findings.
  - A sentence that states the feature's contract ("reading a number or text from it is #VALUE!", "decoded to 16 Mpx", "anything else is #VALUE!") is written with its exceptions, because reviewers test every site against it. If the exceptions do not fit, weaken the sentence.
  - Leave out reviewer notes (why another approach would not help, lists of other places that look similar), guard bookkeeping, function-by-function narration, minor edge cases, test names, and any mention of earlier patch sets or review rounds.
  - Real limitations and `TODO:` lines are always kept in full, in a short `Limitations:` or `TODO:` block after the prose. They are how future work items are tracked, so never cut them to make the size target.
  - Subject plus body is at most 1690 bytes (`wc -c`), so the message with trailers stays under 1800 and Windows Jenkins does not hit `environment is too large`. If the limitations push it over, shorten the prose, not the limitations.
  - Trailers are `Change-Id` and exactly one `Signed-off-by: Keith Curtis`. No `Tests:` line and no AI or `Co-Authored-By` attribution.
- The subject starts with `WIP: ` on every change that is not yet ready for Collabora's review. Work still owed on an unguarded change is a `TODO:` line.
- Every sentence in the message is true of the diff. After trimming for the byte cap, read each remaining sentence against the diff again; trimming twice turned an accurate sentence into a false one.
- One push approval covers one push. No Gerrit comments or reviewer adds without approval. Diff the patch-set file list against the previous one before pushing.
- Cover letter: issue #16010, experimental and default off, non-goals, residual risk.
- Work a Collabora reviewer calls unrelated to the patch (a configure default, a parser swap) goes up as its own Gerrit change; it is not added to the patch set under review.

Commit without Cursor's trailer:

```bash
# index already has what you want (git add / git add -u)
MSG_FILE=$(mktemp)
# write the intended message into $MSG_FILE: body, Change-Id, Signed-off-by; nothing else
export GIT_AUTHOR_NAME='Keith Curtis' GIT_AUTHOR_EMAIL='keithcu@gmail.com'
export GIT_AUTHOR_DATE="$(date -R)"          # or: git log -1 --format=%aD  when replacing HEAD
export GIT_COMMITTER_NAME='Keith Curtis' GIT_COMMITTER_EMAIL='keithcu@gmail.com'
TREE=$(git write-tree)
PARENT=$(git rev-parse HEAD)                 # new commit on top of HEAD
# PARENT=$(git rev-parse HEAD^)              # instead: replace HEAD (new Gerrit patch set)
NEW=$(git commit-tree "$TREE" -p "$PARENT" -F "$MSG_FILE")
git reset --soft "$NEW"
rm -f "$MSG_FILE"
git log -1 --format='%B' | grep -iE 'Co-authored-by|Cursor' || echo clean
git push cogerrit HEAD:refs/for/main
```

## 10. Do not

- Add a setting or a retry loop, or leave a new service or document field without a named maximum.
- Add a `std::mutex` to the AddIn, or a timer.
- Put NumPy, `split_grid`, or Pickle in C++, or a user venv in the kit.
- Insert graphics from the kit (`.uno:InsertGraphic` lands on a view cursor; `=PY()` is async and multi-view).
- Add `FormulaError` values, unless a Collabora reviewer asks (section 1), or a new Online error protocol.
- Merge `anyjson` into QuickJS/jsuno, or use Poco in Core. Parse the reply with a hand-written parser, or in more than one pass (invariant 10, Kohei, 24834).
- Use a shape name, a position, or a main-anchor cell as identity. Compare a display string to learn state.
- Mutate the draw page during interpret, XML import, or in-progress undo or redo. Move the Interpret-tail drain. Add an idle or posted flush, or skip-while-saving, without a plan decision.
- Look up a cell, column, or table from a destructor.
- Put a capability in a URL query, or redact it per call site.
- Pull `config_features.h` into `document.hxx`. Guard a generic fix behind the feature flag.
- Implement a review's fix sketch before reproducing the bug.
- Add a value kind, token type or cell state without the consumer sweep of section 5.4.
- Bound a decoder by a header alone, or by a list of bad chunk types. Accept a format whose decoder nobody has read.
- Hide a command with `SfxVisibilityItem`; disable it.
- Add an eviction, a cache or a guard scope in a fix round without tracing what its consumers do with the new outcome.
- Brief a reviewer without the decided list.
- Write `CPPUNIT_ASSERT(a == b)` or `CPPUNIT_ASSERT(a && b)`, or pass `.getStr()` to something that builds a string from it.
- Put a document-wide side effect inside an undo group, or fold a shared-code mechanism into a feature commit.
- Fix the second site of a class without sweeping the class.
- Build or run tests locally, or report a test as passing before Jenkins has run it.
- Fix or review a mechanism while a question about it is waiting for Keith,.
- Queue another round after `Blocking findings: 0`.
- Forbid a test in a fix prompt. If a test is expensive, the plan says so with a reason.
- Grow the decided file by appending reviewer prose. Add one rule row with a one-line why.
- Commit, amend, push, stash, rebase, or switch branches from an agent session.
