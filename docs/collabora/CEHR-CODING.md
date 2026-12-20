> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Coding, style, and fixing

## House style

- New files use `engine/TEMPLATE.SOURCECODE.HEADER` (MPL only, `fill-column: 100`). Do not rewrite headers of existing files.
- C++ namespace `co::pythoncompute`. UNO identity `org.collaboraoffice.sheet.addin.*`. Use `cpo::uno` instead of `com::sun::star::` (enforced by `check_collabora_diff.py`). Source files are `addin`, `anyjson`, `bridge`, `volatile`; no `pythoncompute_` prefix on filenames. C ABI symbols keep the prefix.
- Use the helper that already exists: `o3tl::trim`, `tools::JsonWriter::finishAndGetAsStdString()`, `comphelper::containerToSequence`, `comphelper::Base64`, `GraphicFilter`, the `ScDrawLayer` anchor helpers, `ScDrawObjData::Type`. Before writing a helper, grep for one.
- Smallest correct diff. No drive-by refactors, forwarders, re-exports, renames of shared names, or header tidying for its own sake. If a line is unnecessary, remove it.
- Comments are present-tense invariants. No "used to", "Bugfix:", war stories, round numbers, or model names in code, comments, or test names. No sentence in a comment, README, or commit message describes an earlier patch set. Comment voice, density and form follow [Comment style](#comment-style).
- Feature guards go on call sites in the `.cxx` that includes `config_features.h`, not in headers (`check_collabora_diff.py` flags it). A small generic helper may stay unguarded only if it is correct for every object and build.
- Keep a whole feature together in one commit (or one intentional feature series); do not split out small shared-code helpers or refactors into separate commits unless a Collabora reviewer asks for it. When a reviewer asks for a split to make review easier, split as asked, for example core, rendering, UI command, add-in (Kohei, 21132).
- A bug that already exists in shared code and that the feature does not need fixed in order to work (an upstream undo slip, existing `net/` logging) goes into its own change and does not block the feature.
- Each unguarded change to shared behavior gets one test that does not use `=PY()`, in a binary that is not feature-gated (`sc_ucalc_spilled_range` style).
- Where a test goes depends on what it tests, not on how many lines it has. A general test of shared behavior goes in the matching general upstream file, even when it is large (for example, spill-engine tests belong in `ucalc_spilled_range.cxx`). A feature-specific test (one that uses `=PY()`, an image result, or any other feature of ours) never goes in a shared upstream file; it goes in a file the feature owns, with its own makefile if needed (`ucalc_pythoncompute.cxx`, `ucalc_imageresult.cxx`, `PythonComputeTest.cxx`, `ImageCellTest.cxx`). A few general tests (tens to a few hundred lines) added to a shared file such as `ucalc.cxx` or `tiledrendering.cxx` are fine.
- A patch's own test file reads top to bottom, with the happy cases first and then a clearly labeled long tail of unhappy cases grouped by theme, each group under a short section comment, so a reviewer can see the coverage at a glance.
- Section comments in a test file are one plain line with no banners (`check_collabora_diff.py`): `// <Theme>` for a happy group (only when there is more than one) and `// Error cases: <theme>` for an unhappy group (e.g. `// Error cases: oversized images`). Do not rename tests just to align prefixes.
- Leave alone every file that was untracked when you started (`coolkitconfig.xcu`, `diff.txt`, `diff2.txt`, `gerrit-commit-tree.sh`, and the like). Never stage them. Never `pkill soffice` or switch the laptop checkout's branch.
- Build files take upstream's current shape. Forkit objects go in `gbuild/StaticLibrary_forkit.mk`; unit tests link `libtesthelpers.la $(CPPUNIT_LIBS)`. After a rebase, run `git range-diff` and confirm the change is mergeable.
- English-only help and cell strings are accepted for now; say so in the cover letter rather than translating two strings in isolation. This covers text a person reads. Text handed to Python or used in a cache key is a stable ASCII token ([invariant 13](collabora-engine-house-rules.md#2-invariants)).
- Delete dead branches. Do not look up an id you just minted with a monotonic counter.
- Keep `sc` core free of feature special cases: no `=PY()` branch, flag, or PY-specific state behind `HAVE_FEATURE_PYTHON_COMPUTE` in `ScDocument`, `ScFormulaCell`, `ScInterpreter`, or cell rendering code (`HAVE_FEATURE_PYTHON_COMPUTE` in `sc/source/core/` and cell rendering is flagged by `check_collabora_diff.py`). Extend the core with general mechanisms that PY can use without knowing about PY (Kohei, 21451, 21132; [invariants 11 and 13](collabora-engine-house-rules.md#2-invariants)).
- New static functions are lowerCamelCase with no `lcl_` prefix (`check_collabora_diff.py` flags new `lcl_` declarations). Do not rename existing ones.
- Modern C++ signatures: return `std::optional<T>` for "a value or failure" instead of a bool plus an output reference, and take `std::string_view` for read-only string parameters so call sites pass literals directly (Kohei, 24834). Key a container by the type its callers already hold (`OUString`) rather than converting to a separate key type at each lookup.
- Parse JSON with a real parser, never by scanning bytes: `orcus::json_parser` in production ([invariant 10](collabora-engine-house-rules.md#2-invariants)), `boost::property_tree::read_json` in tests.

## Comment style

**Test comments**

- Put one or two plain `//` lines above `CPPUNIT_TEST_FIXTURE` (not `/** ... */`) stating the observable contract as a present-tense rule. Use `"should"` for per-step expected outcomes, never `"would"`. No `Given:`/`When:`/`Then:` openers (checked by `check_collabora_diff.py`) and no pre-merge notes such as "passes without this change" ([CEHR-TESTING.md](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail)). Describe what the user, view, or document sees—never internal C++ symbols or source filenames.
- Give anonymous-namespace test helpers a one-line `//` (or single-line `/** ... */`) description of the conversion or query. Above local lambdas inside a test, put a plain `//` imperative one-liner.
- Signpost multi-step tests with action-and-outcome comments (`// Insert a row above G5 to move the group down.`), not generic `// Check that ...` comments (indented `// Check that ...`, pre-merge notes like `passes without this`, and `TODO`/`FIXME` are flagged by `check_collabora_diff.py`).
- Annotate wire shapes, magic numbers, and first-call side effects right where they happen: compact `//` JSON snippets with `<id>`/`<UUID>` placeholders below the call, tile sizes (`// Covers A1:C15.`), cell coordinates (`// E1:E2`, `// J10`), and non-obvious boolean args (`/*bRecord*/ true, /*bApi*/ true`).
- Explain a shared setup or invariant once on the first test, section, or helper that needs it. Keep the plain section headings of [House style](#house-style).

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

**Production comments**

- Keep comments lean: at most about 10 to 15 percent of lines, sentences of about 10 to 15 words, single space after periods, and no comment block of 40 or more words (`check_collabora_diff.py`). Use multi-line blocks only for genuinely subtle invariants.
- **Omit** comments on self-evident getters, setters, trivial bodies, and `.cxx` definitions already documented in the `.hxx`. In an overload family, comment the first overload once and leave siblings bare unless their contract diverges (for example, writing the whole range, not a delta).
- **Place** short comments on non-obvious private members (what they hold, when they reset) and enum values. Put architectural or lifetime limits after a blank line in the type doc (`Document-level: it must not depend on a view.`). Use a short trailing `//` fragment without a period on non-obvious early returns or `continue` branches (`continue; // nothing changed`).
- **Markers & names:** in `.hxx`, use `/** ... */` (single-line when brief, multi-line for structs, aliases, or multi-sentence contracts) or `///` on public declarations, and plain `//` on private members and enum values. In `.cxx`, use plain `//` for file-local helpers and inside functions. Always cite exact parameter names (`rPos`, `rNew`, `pOld`, `aKind`, `nTab`).
- **Voice:** open helper and step comments with an imperative (`Get`, `Write`, `Collect`, `Test whether`, `Skip`), never `The ...`, `Whether ...`, or third-person verbs (`Starts`, `Adds`). Name types and aliases as tight noun phrases (`One styled table: its range, and whether its cells can be edited.`, `The entries of a sheet, keyed by table name.`).
- **Vocabulary:** prefer plain concrete words (`holds`, `gets`, `keeps`, `sends`, `writes`, `widened to`, `whole, not delta`, `counted from 1`, `none for a regular one`) and explicit nullability (`pOld is null for a new entry, and pNew is null for a removed one.`). Avoid filler (`ensures`, `handles the case where`, `Note that`, `Here we`, `appropriately`, `properly`, `robustly`, `This guarantees that`) and phrasing tells (`such as`, clauses chained with `so`, semicolons in prose, `e.g.`, stacked `of` phrases, casual `we`).
- Assume a LibreOffice maintainer reader. State the one-line consequence for this code, not how another module works internally. State each rule once, drop comments that restate the code, and keep every qualifying condition and edge-case guard when shortening a comment.

```cpp
// In .hxx:
/** One changed entry. pOld is null for a new entry, and pNew is null for a removed one. */
template <typename Entry> struct EntryChange
{
    const Entry* pOld = nullptr;
    const Entry* pNew = nullptr;
};

/**
 * Enters and resizes the array formulas of a document.
 *
 * Document-level: it must not depend on the doc shell or a view.
 */
class ArrayManager
{
    // Ranges changed by a resize and not repainted yet.
    ScRangeList maResizedRanges;

    /** Collect entries that differ between this state and rNew. */
    Changes collectChanges(const State& rNew) const;
};

// In .cxx:
// Get the range at rPos, widened to its merged area.
ScRange getMergedRange(ScDocument& rDoc, const ScAddress& rPos);

// Write values that differ from pOld, or all of them when pOld is null.
void putChangedValues(JsonWriter& rWriter, const Entry* pOld, const Entry& rNew);
// For a simple range, write the whole thing, not delta.
void putChangedValues(JsonWriter& rWriter, const Range2D*, const Range2D& rNew);
void putChangedValues(JsonWriter& rWriter, const OtherEntry* pOld, const OtherEntry& rNew);

// Inside a function (non-obvious invariant or skip branch only):
// A new group gets an empty entry here.
ScRangeList& rRanges = aJoinedRanges[aGroupId];
if (pOld && *pOld == rNew)
    continue; // nothing changed
```

## Implementing

- Execute the planner's compiled `file:line` checklist directly; do not re-run Round-0 discovery or open domain cards unless a fix round adds new state or triggers a class sweep.
- Do not build or run tests locally ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)). Jenkins (`gerrit_linux_gcc_main` and `gerrit_linux_clang_dbgutil_main`, which build with Python compute enabled and run `scaddins_pythoncompute`, `unit-python-compute`, `sc_ucalc`, and `sc_tiledrendering`) is the build. Inspect new C++ against `engine/compilerplugins/clang` before upload.
- Run `python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py` (pass `--repo` with the worktree you are editing) before writing `STATUS: UNBUILT`, and fix every hit.
- **Prove the prose.** After every fix, grep the commit message, the README, `coolwsd.xml.in`, `wsd/protocol.txt`, the IDL comments, and nearby code comments for each symbol, number, and behavior you changed or removed. Every "every", "never", "all", "strict", or "RFC" in them has a test that enumerates the set, or weaker wording.
- Do not commit, amend, push, stash, rebase, or switch branches from an agent session, and never add `Signed-off-by`, `Co-Authored-By`, or `Change-Id`; only Keith or the supervisor commits ([CEHR-COMMITS.md](CEHR-COMMITS.md)).
- Put deviations in `STATUS.md`: what was skipped, why, which test could not be reached and by which binary. Claims in a status file are produced by a command (`git grep`, `wc -c`, a test run), not from memory.
- End with `STATUS: DONE`, `STATUS: UNBUILT`, or `STATUS: STUCK <reason>`.

## Fix rounds

Skip on Round 1; follow when applying review findings.

- **Test first for every reported bug.** Write the test the review asked for and trace it through the current code before changing production code. If the trace shows the test would pass unchanged, report `NO-REPRO` with the trace and do not add code. Test-first is what catches a fix that is already redundant.
- **Mutation check by trace.** For each new test, state in `STATUS.md` which line of the fix it depends on and why it fails without it.
- A fix sketch from a review is a hint. Reproduce, then take the smallest correct change, which may differ from the sketch. A sketch that breaks an invariant in [collabora-engine-house-rules.md](collabora-engine-house-rules.md#2-invariants) is not applied; say so in `STATUS.md`.
- **Fix the class, not the instance.** When a finding names one site, enumerate the class ([CEHR-PLANNING.md](CEHR-PLANNING.md#sibling-sets-to-grep-in-round-0)) in the same round, fix it at the lowest common choke point, and list each site as handled or parked in `STATUS.md`.
- **A fix that adds state is a small feature.** A fix that adds a cache, an eviction, a guard scope, a flag, a state item or a new lifetime gets its own rows in the plan's tables before it is coded: its consumers ([CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)), its siblings ([CEHR-PLANNING.md](CEHR-PLANNING.md#sibling-sets-to-grep-in-round-0)) and its cost. If the smallest fix needs a mechanism, say so in `STATUS.md` and have that mechanism reviewed as new code, with the interdiff, in the next round. A mechanism in shared code (a cache eviction in drawinglayer, a re-ask rule in the browser's resource tracker, a paint-order change for every document) goes in its own change below the feature, with its own test that does not use the feature ([House style](#house-style)). Folded into the feature commit, the next reviewer asks for the split.
- **A finding in a class triggers the sweep, once.** When a reviewer reports the second site of a class (a second `default:` that gives `Err:502`, a second chunk type the pre-check ignores), stop fixing sites. Do the round-0 sweep for that class ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder), and [CEHR-RENDERERS.md](CEHR-RENDERERS.md)), put the table in the decided file, and fix or park every row in one round.
- **Do not fix a mechanism that has an open question.** If a finding needs Keith's decision, the change stops until he decides. No fix or review round runs on that mechanism in the meantime.
- Do not edit the decided file or the matrix from a fix round. Propose the sentence in `STATUS.md`. A decided-file entry says "fixed" only with the SHA and `file:line` that contain the fix.

## Author's pre-review pass

Before the first review, copy the template below into `STATUS.md` and fill every line from a command or a trace. References: [test quality](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail), [build & clang plugins](CEHR-TESTING.md#jenkins-is-the-build), [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), and [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md).

```markdown
## Author's pre-review pass

1. **New tests -> production line (or `guard`):**
   - `<TestName>`: `<file:line>` — fails without it because `<reason>`
2. **Commit-message / README claims (`every`, `any`, `only`, `always`, `never`, bounds):**
   - `<quoted claim>` -> `<enumerating test or weakened wording>`
3. **Table grep counts (only if a fix round added state or triggered a class sweep; otherwise link `PLAN.md` rows):**
   - `<domain table>`: `<command>` — `<N hits>` / `<M rows>`
4. **New loops on paint, push, or per-cell paths:**
   - `<file:line>`: N = `<bound>`, runs `<frequency>`
5. **Guard scopes (`EnableUndo(false)`, clip, map mode):**
   - `<file:line>`: covers `<first stmt>` .. `<last stmt>`, restored on every exit via `<RAII / path>`
6. **Style & clang-plugin checks (every added line, tests included):**
   - `scripts/check_collabora_diff.py`: `<exact summary / 0 hits>`
   - Manual clang-plugin pass:
     - `override`: `<checked / N/A>`
     - redundant `virtual`: `<checked / N/A>`
     - C-style casts: `<checked / N/A>`
     - unused symbols: `<checked / N/A>`
7. **Refusal / error tests (neighbour ruled out):**
   - `<TestName>`: same assertion could come from `<neighbour>`, ruled out by `<input detail>`
8. **Cross-module error-path claims (`retried`, `refused before decode`, etc.):**
   - `<claim>` -> `<other_module/file:line>`

## Deviations / parked / unresolved

- `<none, or skipped row + reason + unreachable test/binary>`

STATUS: DONE | UNBUILT | STUCK <reason>
```

Each takes the author minutes.
