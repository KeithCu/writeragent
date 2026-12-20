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

Test comments and production comments each follow a template written by Kohei Yoshida:

- **Test comments:** `engine/sc/qa/unit/tiledrendering/CellCursorTest.cxx`.
- **Production comments:** `engine/sc/source/core/data/MatrixFormulas.cxx` and `engine/sc/inc/MatrixFormulas.hxx`, with `engine/sc/source/ui/view/SheetInventory.cxx` and `engine/sc/source/ui/inc/SheetInventory.hxx` as a second reference.

**Test comments**

- A summary of one or two lines above the test says what it checks, using "should" rather than "would" (no `Given:`/`When:`/`Then:` openers; checked by `check_collabora_diff.py`), and no pre-merge notes such as "passes without this change" ([CEHR-TESTING.md](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail)).
- Test prose describes what the user or the document sees. It does not name internal C++ symbols, source files, or implementation details.
- Do not repeat the summary under the test as a generic `// Check that ...` step comment. Write a step comment only where a multi-step test needs a signpost or an expected value is not obvious (indented `// Check that ...`, pre-merge notes like `passes without this`, and `TODO`/`FIXME` are flagged by `check_collabora_diff.py`).
- Explain a shared setup or invariant once, on the first test, section, or helper that needs it. A brief repeat is fine where it helps a reader at that spot, but not the same boilerplate on every test.
- Keep the plain section headings of [House style](#house-style).

**Production comments**

- Keep them lean: at most about 10 to 15 percent of lines, sentences of about 10 to 15 words, and no comment blocks of 40 or more words (`check_collabora_diff.py`). Use a multi-line comment only for a genuinely subtle invariant.
- Open a helper or step comment with an imperative (`Get`, `Write`, `Collect`, `Test whether`, `Skip`), and name the actual parameters where that helps. Do not open with `The ...`, `Whether ...`, or a third-person verb (`Starts`, `Adds`).
- Use plain `//` on file-local helpers in a `.cxx`. Keep `///` or `/** */` for declarations in a `.hxx`.
- Avoid the phrasing tells `such as`, clauses chained with `so`, semicolons in prose, `e.g.`, and stacked `of` phrases.
- Assume the reader is a LibreOffice maintainer. State the one-line consequence for this code, not how another module (StarMath, the HTML tokenizer, the table builders) works internally.
- State each rule or invariant once, and drop a comment that only restates the code beside it.
- When shortening a comment, keep every qualifying condition and edge-case guard that changes its meaning. Shortening that drops a condition changes what the comment says.

## Implementing

- Execute the planner's compiled `file:line` checklist directly; do not re-run Round-0 discovery or open domain cards unless a fix round adds new state or triggers a class sweep.
- Do not build or run tests locally ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)). Jenkins (`gerrit_linux_gcc_main` and `gerrit_linux_clang_dbgutil_main`, which build with Python compute enabled and run `scaddins_pythoncompute`, `unit-python-compute`, `sc_ucalc`, and `sc_tiledrendering`) is the build. Inspect new C++ against `engine/compilerplugins/clang` before upload.
- Run `python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py` (pass `--repo` if needed) before writing `STATUS: UNBUILT`, and fix every hit.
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
