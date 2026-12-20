> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Coding, style, and fixing

## House style

- New files use `engine/TEMPLATE.SOURCECODE.HEADER` (MPL only, `fill-column: 100`). Do not rewrite headers of existing files.
- C++ namespace `co::pythoncompute`. UNO identity `org.collaboraoffice.sheet.addin.*`. Use `cpo::uno` instead of `com::sun::star::` (enforced by `check_collabora_diff.py`). Source files are `addin`, `anyjson`, `bridge`, `volatile`; no `pythoncompute_` prefix on filenames. C ABI symbols keep the prefix.
- Use the helper that already exists: `o3tl::trim`, `tools::JsonWriter::finishAndGetAsStdString()`, `comphelper::containerToSequence`, `comphelper::Base64`, `GraphicFilter`, the `ScDrawLayer` anchor helpers, `ScDrawObjData::Type`. Before writing a helper, grep for one.
- Smallest correct diff. No drive-by refactors, forwarders, re-exports, renames of shared names, or header tidying for its own sake. If a line is unnecessary, remove it.
- Comments are present-tense invariants. No "used to", "Bugfix:", war stories, round numbers, or model names in code, comments, or test names. No sentence in a comment, README, or commit message describes an earlier patch set. Comment voice, density and form follow [Comment style](#comment-style).
- Feature guards go on call sites in the `.cxx` that includes `config_features.h`, not in headers (`check_collabora_diff.py` flags it). A small generic helper may stay unguarded only if it is correct for every object and build.
- Implement the scoped change as planned; separate pre-existing shared-code bugs or shared mechanisms go in their own separate change per the plan, never folded in mid-fix.
- Test placement, layout, and test comments follow [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow).
- Leave alone every file that was untracked when you started (`coolkitconfig.xcu`, `diff.txt`, `diff2.txt`, `gerrit-commit-tree.sh`, and the like). Never stage them. Never `pkill soffice` or switch the laptop checkout's branch.
- Build files take upstream's current shape. Forkit objects go in `gbuild/StaticLibrary_forkit.mk`; unit tests link `libtesthelpers.la $(CPPUNIT_LIBS)`. After a rebase, run `git range-diff` and confirm the change is mergeable.
- English-only help and cell strings are accepted for now; say so in the cover letter rather than translating two strings in isolation. This covers text a person reads. Text handed to Python or used in a cache key is a stable ASCII token ([invariant 13](collabora-engine-house-rules.md#2-invariants)).
- Delete dead branches. Do not look up an id you just minted with a monotonic counter.
- Keep `sc` core free of feature special cases: no `=PY()` branch, flag, or PY-specific state behind `HAVE_FEATURE_PYTHON_COMPUTE` in `ScDocument`, `ScFormulaCell`, `ScInterpreter`, or cell rendering code (`HAVE_FEATURE_PYTHON_COMPUTE` in `sc/source/core/` and cell rendering is flagged by `check_collabora_diff.py`). Extend the core with general mechanisms that PY can use without knowing about PY (Kohei, 21451, 21132; [invariants 11 and 13](collabora-engine-house-rules.md#2-invariants)).
- New static functions are lowerCamelCase with no `lcl_` prefix (`check_collabora_diff.py` flags new `lcl_` declarations). Do not rename existing ones.
- Modern C++ signatures: return `std::optional<T>` for "a value or failure" instead of a bool plus an output reference, and take `std::string_view` for read-only string parameters so call sites pass literals directly (Kohei, 24834). Key a container by the type its callers already hold (`OUString`) rather than converting to a separate key type at each lookup.
- Parse JSON with a real parser, never by scanning bytes: `orcus::json_parser` in production ([invariant 10](collabora-engine-house-rules.md#2-invariants)), `boost::property_tree::read_json` in tests.

## Comment style

Production comments follow the rules below. For test files, follow [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow).

- Keep comments lean: ~10–15% of lines, ~10–15 words per sentence, single space after periods, and no block of 40+ words (`check_collabora_diff.py`). Use multi-line blocks only for subtle invariants.
- **Omit** comments on self-evident getters/setters, trivial bodies, `.cxx` definitions already documented in `.hxx`, and sibling overloads unless their contract diverges (e.g. writing the whole range, not a delta).
- **Place** short comments on non-obvious private members (what they hold, when they reset) and enum values. Put architectural or lifetime limits after a blank line in the type doc. Use a trailing `//` fragment without a period on non-obvious early returns or `continue` branches (`continue; // nothing changed`).
- **Markers & names:** in `.hxx`, use `/** ... */` or `///` on public declarations and `//` on private members and enum values. In `.cxx`, use `//`. Cite exact parameter names (`rPos`, `rNew`, `pOld`, `aKind`, `nTab`).
- **Voice:** open helper and step comments with an imperative (`Get`, `Write`, `Collect`, `Test whether`, `Skip`), never `The ...`, `Whether ...`, or third-person verbs (`Starts`, `Adds`). Write type/alias docs as tight noun phrases.
- **Vocabulary:** use concrete words (`holds`, `gets`, `keeps`, `sends`, `writes`, `widened to`, `whole, not delta`, `counted from 1`, `none for a regular one`) and explicit nullability (`pOld is null for a new entry, and pNew is null for a removed one.`). Avoid filler (`ensures`, `handles the case where`, `Note that`, `Here we`, `appropriately`, `properly`, `robustly`, `This guarantees that`) and phrasing tells (`such as`, `so`-clauses, semicolons in prose, `e.g.`, stacked `of` phrases, casual `we`).
- Assume a LibreOffice maintainer reader: state each rule once, drop comments that restate code, and keep every qualifying condition and edge-case guard when shortening.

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
- Do not build or run tests locally ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)). Jenkins (`gerrit_linux_gcc_main` and `gerrit_linux_clang_dbgutil_main`, which build with Python compute enabled and run `scaddins_pythoncompute`, `unit-python-compute`, `sc_ucalc`, and `sc_tiledrendering`) is the build. Inspect new C++ against the clang-plugin rules in [CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build) before upload.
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
   - `check_collabora_diff.py`: `<exact summary / 0 hits>`; manual clang-plugin check (`override`, no redundant `virtual`, no C-style casts, no unused symbols in this commit): `<checked>`
7. **Refusal / error tests (neighbour ruled out):**
   - `<TestName>`: same assertion could come from `<neighbour>`, ruled out by `<input detail>`
8. **Cross-module error-path claims (`retried`, `refused before decode`, etc.):**
   - `<claim>` -> `<other_module/file:line>`

## Deviations / parked / unresolved

- `<none, or skipped row + reason + unreachable test/binary>`

STATUS: DONE | UNBUILT | STUCK <reason>
```

Each takes the author minutes.
