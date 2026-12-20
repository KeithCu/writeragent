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

`saveAndReload` exists in `sc/qa/unit` (`anchor.cxx`, `cond_format.cxx`, `scshapetest.cxx`, `subsequent_export_test*.cxx`), and view-level tests exist in tiledrendering—neither needs new infrastructure.

Never build or run the Collabora repo locally; Jenkins runs these targets per patch set.

## Jenkins is the build

**No local builds.** Jenkins builds and runs tests on uploaded patch sets; tests count as passing only after Jenkins runs them. Read new code like a compiler (includes, declarations, types, `->` vs. `.`, whether test setup is accepted by called code).

- Mark checks done "by inspection" or "reasoned" as `UNBUILT`, never `DONE`, until Jenkins runs them.
- After restacking, check declarations against the new base—clean applies can still fail to compile.
- On behavior changes, grep existing tests for the old behavior to prevent stale assertion breaks.
- Add new test targets (`CppunitTest_*.mk` + `Module_*.mk`) to the table above in the same change, and verify the first Jenkins run actually executes them (gated skipped targets look green).
- **Clang plugins are errors on `gerrit_linux_clang_dbgutil_main` (absent on local gcc).** `scripts/check_collabora_diff.py` checks `cppunitassertequals` and `unnecessarygetstr`; check the rest manually:
  - `cppunitassertequals`: `CPPUNIT_ASSERT_EQUAL(expected, actual)` for `==`, separate asserts for `&&`.
  - `unnecessarygetstr`: `std::string(aOString)`, not `.getStr()`, in string constructors/map lookups.
  - Unused variables, parameters, and static functions (including helpers only a later commit uses).
  - `override` on overrides; no redundant `virtual` or C-style casts.
  - For other new constructs, inspect matching tests in `engine/compilerplugins/clang/test/`.
- Check test preconditions against constructors: `Graphic(GDIMetaFile())` has preferred size 1×1, not empty.
- **Forbidden locally:** building/running tests in Collabora `engine`/`online`, switching branches on the laptop checkout, `pkill soffice`.
- **Allowed local probes (outside repo, e.g. `/tmp`):** C/C++ probes against system libraries (`libpng`, `libjpeg`, `libwebp`, `zlib`) using tree callbacks/limits; running emitted JSON through local `writeragent` venv (`calc_range.materialize_inputs`); headless probes on stock system LibreOffice/Calc (`soffice --headless -env:UserInstallation=file:///tmp/...`). Report what ran.

## A test counts only if it can fail

A test counts only if reverting the fix breaks it. State in `STATUS.md` which branch it reaches and why reverting fails it; Jenkins executes it.

- **Distinguish outcomes via input.** Non-ASCII/escaped text for encoding (not `result=1`); an error other than `#DIV/0!` for "error preserved" (division produces `#DIV/0!` anyway); a function whose result differs between paths (not `N`/`TYPE` where `IsErrFunc` agrees).
- **Exact counts:** `==`, never `>= 1` (`check_collabora_diff.py` flags `>= 1`; loose counts hide double recalcs).
- **Reach the named path.** Matrix-arg tests use `InsertMatrixFormula` (`SetString` skips array context and `svMatrix`). Threading tests include `=PY()` and read every cell of the formula group (reading one skips threading checks).
- **No wall-clock windows** proving absence, and no asserts on in-memory-only flags after `saveAndReload`.
- **One negative control per gate:** non-PY add-in through same path, non-plot shape, doc without property.
- **Bounds:** test at 0, 1, and limit + 1.
- **Predicates/heuristics:** one test row per input shape (byte alignment, RPN sibling, operator).
- **Bypass duplicate checks.** When two checks refuse the same input (pre-/post-decode, add-in/vcl, `FillInfo` skipping hidden columns before a new guard), craft an input only the target check refuses (pad GIF past reader guard; malformed `acTL` libpng recovers from) or delete the redundant check.
- **Separate outcome from neighbours.** Asserting only `#VALUE!` matches fallback "result missing"—assert it isn't that error text. Order tests (pending vs. decode) need an input whose outcome differs by order (undecodable image: transient vs. `#VALUE!`). In-process data (wsd's transient set) cannot prove another process's decision (the add-in's).
- **Name table rows** in assertion messages (`"17 tEXt"`, `"2 PLTE"`), not a shared 200-char reply prefix.
- **Accept-test every allowlist row** with real input (palette PNG for PLTE) alongside limit + 1 refusals.
- **Verify "not saved"/"written as" on output bytes/XML**, not reload (XLS importer recalculates all formulas).
- **Read state via the user's path.** `SfxBindings::QueryState` bypasses the dispatch controller (misses latched visibility)—test context menus via menu JSON. Mutating helpers (`ScDrawLayer::GetObjDataTab` writes the tab passed) cannot test that field.
- **Trigger latching order:** visit the sticky state first (cell without image, idle, then cell with image).
- **Label guards in `STATUS.md`, not source comments.** Mark guards/negative controls in `STATUS.md` ([CEHR-CODING.md](CEHR-CODING.md#authors-pre-review-pass)); source comments describe only what the test checks per [CEHR-CODING.md](CEHR-CODING.md#comment-style), never `"passes without this change; guards X"`. List guards/untested overwrites in `STATUS.md` and the decided file.
- **Scope counts on process-wide state.** `UnitPythonComputeImages` asserts `TransientErrors.size() == 1` on a shared static set—clear at scenario start or assert by key.
- **Include real producer outputs** for every producer named in the plan.
- **List untestable hunks once** in the decided file with reason (TSan-only ref drop, dialog twin, unexported class).

## A test a reviewer can follow

- Add one non-`PY()` test per unguarded shared-behavior change in an ungated binary (`sc_ucalc_spilled_range` style).
- **Placement follows subject, not size.** Shared-behavior tests go in the matching general upstream file even when large (e.g. `ucalc_spilled_range.cxx`); feature-specific tests (`=PY()`, image results, etc.) go in feature-owned files with their own makefile if needed (`ucalc_pythoncompute.cxx`, `ucalc_imageresult.cxx`, `PythonComputeTest.cxx`, `ImageCellTest.cxx`). Small general additions (tens to hundreds of lines) in `ucalc.cxx`/`tiledrendering.cxx` are fine.
- Order feature test files top to bottom: happy cases first, then unhappy cases grouped by theme under one-line banner-free section comments (`check_collabora_diff.py`): `// <Theme>` (only with multiple happy groups) and `// Error cases: <theme>` (e.g. `// Error cases: oversized images`). Don't rename tests just to align prefixes.
- **Test comments:** 1–2 plain `//` lines above `CPPUNIT_TEST_FIXTURE` (not `/** ... */`) stating the observable contract in present tense. Use `"should"` for step outcomes, never `"would"`. Describe user/view/document outcomes—no internal C++ symbols or filenames. No `Given:`/`When:`/`Then:`, no pre-merge notes (`"passes without this change"`), no generic `// Check that ...` (`check_collabora_diff.py`).
- Give anonymous-namespace helpers one-line `//` (or single-line `/** ... */`) descriptions of conversion/query; put plain `//` imperative one-liners above local lambdas.
- Signpost multi-step tests with action-and-outcome comments (`// Insert a row above G5 to move the group down.`) and non-obvious expected values (why count stays 1). Annotate wire shapes, magic numbers, and first-call side effects inline: compact `//` JSON with `<id>`/`<UUID>` placeholders below the call, tile sizes (`// Covers A1:C15.`), coordinates (`// E1:E2`, `// J10`), and boolean args (`/*bRecord*/ true, /*bApi*/ true`).
- Explain shared setup or invariants once on the first test, section, or helper needing them.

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
- One idea per test; split multi-case tests and drop cases touching unpatched code.
- Name `ScAddress` vars for their A1 coordinates (`aA1`, `aB1`, `aOtherA1`).
- No JSON string literals (`scripts/check_collabora_diff.py` flags them): helpers take typed values and build replies via `tools::JsonWriter` (`completeOk(2)`, `completeOk("#BUSY!")`).
- Assert only what the patch decides—leave reviewer-open questions unasserted in tests and commit messages.
- Don't pin implementation by-products (e.g. 63-deep array yielding `[1]`); drop them or note desired changes as follow-ups (Kohei, 24834).
- Reuse or minimally extend existing tests covering the same code (Kohei, 24834).
- Assert error codes or non-emptiness, never error wording; use an enum (`ResultKind`) when distinguishing error conditions. Pass-through reply messages may be asserted (Kohei, 24834).
