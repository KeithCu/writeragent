> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Build and test inventory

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
| `make -C engine CppunitTest_sc_image_cell` | The image formula result tests: drawing the image in its cell in the view, tiles, print and PDF, and Place Image over Cells (`engine/sc/Module_sc.mk`) | `engine/sc/qa/unit/tiledrendering/ImageCellTest.cxx` |
| `unithttplib` | `http::Request`, `Session`, multipart body, dump and log redaction | `test/HttpRequestTests.cpp` |
| `scripts/run-wsdunit unit-python-compute` | kit to wsd to HTTP wire, caps, FIFO, disabled, close mid-flight, every async-start exit. Asserts cell text only; it cannot see shapes | `test/UnitPythonCompute.cpp` |

`saveAndReload` already exists in `sc/qa/unit` (`anchor.cxx`, `cond_format.cxx`, `scshapetest.cxx`, `subsequent_export_test*.cxx`). A view-level test already exists in tiledrendering. Do not say a persistence or view test needs new infrastructure.

The Collabora repo is never built or run locally; Jenkins builds and runs these targets on each uploaded patch set.

## Jenkins is the build

**No local builds.** Code is compiled and tests run only by Jenkins on an uploaded patch set. Reviews may read code before Jenkins has finished, but a test does not count as passing until Jenkins has run it. Because nothing compiles before upload, read new code as a compiler would: includes, declarations, types, `->` versus `.`, and whether each new test's setup is accepted by the code it calls. A missing include, a `->` typo, or a test whose setup the code refuses is otherwise caught only by Jenkins.

- A status file that says a check was "reasoned" or done "by inspection" is not `DONE`; it says `UNBUILT` until Jenkins has run it.
- After a restack, check the restacked change against the new base's declarations by reading them; a patch that applies cleanly can still fail to compile against the new base.
- When you change behavior, grep the existing tests for the old behavior before you finish; an unchanged test that asserts the opposite is a build break waiting for Jenkins.
- A new test target (`CppunitTest_*.mk` plus its `Module_*.mk` line) gets a row in the table above in the same change, and the first Jenkins run is checked to see that the target executed. A gated target that never runs looks the same as one that passes.
- **The clang plugins are errors on `gerrit_linux_clang_dbgutil_main`, and the local gcc build has none.** `scripts/check_collabora_diff.py` checks `cppunitassertequals` and `unnecessarygetstr` automatically; check the rest manually before upload:
  - `cppunitassertequals`: use `CPPUNIT_ASSERT_EQUAL(expected, actual)` for `==` and separate asserts for `&&`.
  - `unnecessarygetstr`: pass `std::string(aOString)` instead of `.getStr()` into string constructors or map lookups.
  - Unused variables, parameters and static functions, including a test helper that only a later commit in the stack uses.
  - `override` on every overriding method, no redundant `virtual`, no C-style casts.
  - For anything else new, read the matching file under `engine/compilerplugins/clang/test/`; each plugin's test lists the exact patterns it rejects.
- A test's precondition is checked against the constructor it uses. `Graphic(GDIMetaFile())` has a preferred size of 1 by 1, not empty.
- **Forbidden locally:** building or running tests inside the Collabora `engine`/`online` checkout, switching branches on the laptop checkout, or running `pkill soffice`.
- **Allowed local probes (outside the repo, e.g. `/tmp`):** scratch C/C++ probes against system libraries (`libpng`, `libjpeg`, `libwebp`, `zlib`) with the same callbacks and limits the tree configures; running emitted JSON through the local `writeragent` Python venv (`calc_range.materialize_inputs`); and headless probes against stock system LibreOffice/Calc (`soffice --headless -env:UserInstallation=file:///tmp/...` with an isolated profile so a running desktop LibreOffice session is never touched). Say what was run.

## A test counts only if it can fail

A test counts only if it fails when the fix is reverted. Since tests do not run locally, the status names the branch the test reaches and why reverting the fix changes the result; Jenkins then runs it.

- **Use an input that tells the two outcomes apart.** Non-ASCII and escaped text for an encoding claim, not `result=1`. An error other than `#DIV/0!` for "the error is kept", since division produces `#DIV/0!` by itself. A function whose result differs between the two paths, not `N`/`TYPE` where `IsErrFunc` makes both agree.
- **Exact counts.** `==`, never `>= 1` (`check_collabora_diff.py` flags `>= 1`). A loose count hides a double recalc.
- **Reach the path you name.** A matrix-argument test uses `InsertMatrixFormula`; `SetString` does not give array context and never reaches `svMatrix`. A threading test contains a `=PY()` call, and it reads every cell of the formula group: one that reads a single cell cannot show that threading ran, since only that cell is interpreted when threading is skipped.
- **No wall-clock windows** as proof that something did not happen, and no assert on state that is in memory by construction (a flag checked after `saveAndReload` that was never written to the file).
- **One negative control per gate**: a non-PY add-in through the same path, a non-plot shape, a document without the property.
- **A new bound is tested at 0, 1, and limit + 1.**
- **A fix to a predicate or heuristic gets one test row per input shape** (each byte alignment, each RPN sibling shape, each operator).
- **When two checks refuse the same input, the test needs an input only one of them refuses.** A pre-decode check followed by a post-decode check, an add-in check followed by a vcl refusal, `FillInfo` skipping a hidden column before the new guard sees it: otherwise the test passes with the new code deleted. Either build the input that gets past the other check (pad a GIF past the reader's own size guard, give a PNG a malformed `acTL` that libpng recovers from), or delete the redundant check.
- **The assertion separates the outcome from its neighbours.** If two different behaviours give the same asserted value, the test proves neither. A refusal helper that checks only `#VALUE!` also passes when the code falls back to "result missing"; assert that the error text is not that one. An order test (check pending, then decode) needs an input whose result differs by order: an undecodable image gives a transient error one way and `#VALUE!` the other, while a good image gives the same result either way. An assertion on data collected in one process (wsd's transient set) cannot show what another process (the add-in) decided.
- **Each row of a table-driven test carries its name** in the assertion message (`"17 tEXt"`, `"2 PLTE"`), not the first 200 characters of a reply that several rows share.
- **Each row of an allowlist has an accept test** with a real input that uses it (a palette PNG for PLTE), as well as the refusals at limit + 1. Without it, deleting the row breaks real files and no test.
- **A "not saved" or "written as" test asserts on what was written**, the XML or the record bytes. A save-and-reload test proves nothing when the importer recalculates every formula, as the XLS importer does.
- **Read state the way the user's path reads it.** `SfxBindings::QueryState` bypasses the dispatch controller, so it cannot see latched visibility. A context-menu command is tested through the menu JSON. A helper that writes to the object it inspects (`ScDrawLayer::GetObjDataTab` stores the tab it is given) cannot test that field.
- **An ordering or latching bug needs the order that latches.** Go to the state that sticks first (a cell without the image, then idle, then the cell with it), not the order the feature is normally shown in.
- **A test that passes on the parent is labelled in the status, not in the code.** If a test is kept as a guard or a negative control, the pre-review `STATUS.md` labels it "guard" ([CEHR-CODING.md](CEHR-CODING.md#authors-pre-review-pass)). Its source comment says only what the test checks, in the style of [CEHR-CODING.md](CEHR-CODING.md#comment-style). A note such as "passes without this change; guards X" describes the patch against its parent, not the code, and does not belong in a comment that lands upstream. A guard that is left out of `STATUS.md` is reported again. A test that asserts a state another paint step overwrites is such a control; label it as a control in `STATUS.md` and list the untested guard in the decided file.
- **An exact count on process-wide state needs its own scope.** `UnitPythonComputeImages` asserts `TransientErrors.size() == 1` on a static set that other scenarios in the same binary write. Clear the state at the start of the scenario, or assert on the entry by key.
- **Test inputs come from the real producers, not only from the author.** Each producer named in the plan has one test whose input is that producer's actual output.
- **A hunk with no deterministic test is listed once**, in the decided file, with the reason (which thread drops the last reference can only be seen with TSan; a dialog-only path whose tested twin makes the same move; a branch that needs an unexported class to reach). Then no reviewer reports it again.

## A test a reviewer can follow

- Each unguarded change to shared behavior gets one test that does not use `=PY()`, in a binary that is not feature-gated (`sc_ucalc_spilled_range` style).
- Where a test goes depends on what it tests, not on how many lines it has. A general test of shared behavior goes in the matching general upstream file, even when it is large (for example, spill-engine tests belong in `ucalc_spilled_range.cxx`). A feature-specific test (one that uses `=PY()`, an image result, or any other feature of ours) never goes in a shared upstream file; it goes in a file the feature owns, with its own makefile if needed (`ucalc_pythoncompute.cxx`, `ucalc_imageresult.cxx`, `PythonComputeTest.cxx`, `ImageCellTest.cxx`). A few general tests (tens to a few hundred lines) added to a shared file such as `ucalc.cxx` or `tiledrendering.cxx` are fine.
- A patch's own test file reads top to bottom, with happy cases first and then a clearly labeled long tail of unhappy cases grouped by theme under short section comments. Section comments are one plain line with no banners (`check_collabora_diff.py`): `// <Theme>` for a happy group (only when there is more than one) and `// Error cases: <theme>` for an unhappy group (e.g. `// Error cases: oversized images`). Do not rename tests just to align prefixes.
- **Test comments:** put one or two plain `//` lines above `CPPUNIT_TEST_FIXTURE` (not `/** ... */`) stating the observable contract in present tense. Use `"should"` for per-step outcomes, never `"would"`. Describe what the user, view, or document sees—never internal C++ symbols or source filenames. No `Given:`/`When:`/`Then:` openers, no pre-merge notes such as `"passes without this change"` ([A test counts only if it can fail](#a-test-counts-only-if-it-can-fail)), and no generic `// Check that ...` comments (all checked by `check_collabora_diff.py`).
- Give anonymous-namespace test helpers a one-line `//` (or single-line `/** ... */`) description of the conversion or query. Above local lambdas inside a test, put a plain `//` imperative one-liner.
- Signpost multi-step tests with action-and-outcome comments (`// Insert a row above G5 to move the group down.`), including non-obvious expected values (why a count is still 1). Annotate wire shapes, magic numbers, and first-call side effects inline: compact `//` JSON snippets with `<id>`/`<UUID>` placeholders below the call, tile sizes (`// Covers A1:C15.`), cell coordinates (`// E1:E2`, `// J10`), and non-obvious boolean args (`/*bRecord*/ true, /*bApi*/ true`).
- Explain a shared setup or invariant once on the first test, section, or helper that needs it.

```cpp
// A change to the inventory of a sheet is pushed to every view as a delta. A
// large change is sent as an invalidation.
CPPUNIT_TEST_FIXTURE(ScTiledRenderingTest, testSheetInventoryDeltaCallback)
{
    // Enter a formula and paint the tile covering A1:C15 to trigger recalc.
    auto enterFormula = ...;

    // First pull switches on change notifications.
    getCommandResponse(*pModelObj, ".uno:RangeState?part=0");

    // Insert a table in A1:C4. Every view should receive its full entry.
    aFunc.AddDBTable(u"Table1"_ustr, ScRange(0, 0, 0, 2, 3, 0),
                     /*bHeader*/ true, /*bRecord*/ true, /*bApi*/ true, ...);
    // {"partId": "<id>", "tables": {"Table1": {"range": [0, 0, 2, 3], "editable": true}}}
}
```
- One idea per test. Split a test that walks many cases, and drop cases that go through code the patch does not touch.
- `ScAddress` variables carry their A1 name (`aA1`, `aB1`, `aOtherA1`), because the formulas in the test use A1 references.
- No JSON in string literals (`scripts/check_collabora_diff.py` flags them): helpers take typed values and build the reply with `tools::JsonWriter` (`completeOk(2)`, `completeOk("#BUSY!")`).
- Assert only what the patch decides. When a reviewer leaves a behavior open (does `ISERROR` treat Busy as an error?), no assertion and no commit-message sentence settles it.
- Do not pin a by-product of the implementation. A test that asserts an accidental outcome (a value 63 arrays deep comes out as `[1]`) makes that outcome a promise; drop it, and if the behavior should change, say so in a follow-up instead (Kohei, 24834).
- Before adding a test, check whether an existing test already covers the code, or can be minimally extended to cover it. A second test of the same code adds review time and nothing else (Kohei, 24834).
- Do not assert on error message text; messages are reworded for good reasons. Assert the error code, or that the message is not empty, and when tests must tell error conditions apart, give the result an enum of conditions (`ResultKind`) and assert on that. A message passed through unchanged from the reply may be asserted (Kohei, 24834).
