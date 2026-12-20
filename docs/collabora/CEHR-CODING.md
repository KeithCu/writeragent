> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Coding, style, and fixing

## House style

- New files use `engine/TEMPLATE.SOURCECODE.HEADER` (MPL only, `fill-column: 100`); leave existing headers unchanged.
- C++ namespace `co::pythoncompute`; UNO identity `org.collaboraoffice.sheet.addin.*`. Use `cpo::uno`, not `com::sun::star::` (`check_collabora_diff.py`). Name source files `addin`, `anyjson`, `bridge`, `volatile` (no `pythoncompute_` prefix); C ABI symbols keep it.
- Reuse existing helpers (`o3tl::trim`, `tools::JsonWriter::finishAndGetAsStdString()`, `comphelper::containerToSequence`, `comphelper::Base64`, `GraphicFilter`, `ScDrawLayer` anchor helpers, `ScDrawObjData::Type`); grep before writing a new one.
- Smallest correct diff. No drive-by refactors, forwarders, re-exports, renames of shared names, or header tidying. Delete unnecessary lines.
- Present-tense invariant comments only. No "used to", "Bugfix:", war stories, round numbers, or model names in code, comments, or tests. Never describe earlier patch sets in comments, READMEs, or commit messages. See [Comment style](#comment-style).
- Place feature guards on call sites in `.cxx` files including `config_features.h`, not in headers (`check_collabora_diff.py` flags it). Keep a small generic helper unguarded only if correct for every object and build.
- Keep to the scoped plan; put pre-existing shared-code bugs and shared mechanisms in separate changes, never folded in mid-fix.
- Test placement, layout, and test comments follow [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow).
- Leave initially untracked files alone (`coolkitconfig.xcu`, `diff.txt`, `diff2.txt`, `gerrit-commit-tree.sh`, etc.); never stage them. Never `pkill soffice` or switch the laptop checkout's branch.
- Match upstream build-file shape. Forkit objects go in `gbuild/StaticLibrary_forkit.mk`; unit tests link `libtesthelpers.la $(CPPUNIT_LIBS)`. After rebasing, verify mergeability with `git range-diff`.
- English-only help and cell strings are accepted for now; note this in the cover letter rather than translating isolated strings. Text sent to Python or cache keys is a stable ASCII token ([invariant 13](collabora-engine-house-rules.md#2-invariants)).
- Delete dead branches. Do not look up an id you just minted with a monotonic counter.
- Keep `sc` core free of feature special cases: no `=PY()` branch, flag, or PY-specific state behind `HAVE_FEATURE_PYTHON_COMPUTE` in `ScDocument`, `ScFormulaCell`, `ScInterpreter`, or cell rendering (`check_collabora_diff.py` flags it in `sc/source/core/` and rendering). Extend core with general mechanisms (Kohei, 21451, 21132; [invariants 11 and 13](collabora-engine-house-rules.md#2-invariants)).
- Name new static functions lowerCamelCase with no `lcl_` prefix (`check_collabora_diff.py` flags new `lcl_` declarations). Leave existing ones alone.
- Modern C++ signatures: return `std::optional<T>` instead of `bool` plus out-ref; take `std::string_view` for read-only strings so callers pass literals (Kohei, 24834). Key containers by the type callers already hold (`OUString`).
- Parse JSON with a real parser, never byte scanning: `orcus::json_parser` in production ([invariant 10](collabora-engine-house-rules.md#2-invariants)), `boost::property_tree::read_json` in tests.

## Comment style

Production comments follow these rules. For tests, see [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow).

- **Density:** ~10–15% of lines, ~10–15 words/sentence, single space after periods, no 40+-word block (`check_collabora_diff.py`); multi-line only for subtle invariants.
- **Omit:** self-evident getters/setters, trivial bodies, `.cxx` copies of `.hxx` docs, and identical sibling overloads.
- **Place:** non-obvious private members (contents, reset trigger), enum values, architectural/lifetime limits (after a blank line in the type doc), and trailing `//` fragments without periods on non-obvious returns/`continue`.
- **Markers & names:** `.hxx`: `/** ... */` or `///` (public), `//` (private/enum). `.cxx`: `//`. Cite exact parameter names (`rPos`, `aKind`, `nTab`).
- **Voice:** imperatives for helpers/steps (`Get`, `Write`, `Collect`, `Test whether`, `Skip`), never `The`/`Whether`/third-person (`Starts`, `Adds`). Noun phrases for types/aliases.
- **Vocabulary & reader:** write for a LibreOffice maintainer—state once, drop restatements, keep every condition/guard. Prefer concrete verbs (`holds`, `gets`, `keeps`, `sends`, `writes`, `counted from 1`, `none for a regular one`) and explicit nullability. Avoid filler (`ensures`, `handles the case where`, `Note that`, `Here we`, `appropriately`, `properly`, `robustly`, `This guarantees that`) and tells (`such as`, `so`-clauses, prose semicolons, `e.g.`, stacked `of`, casual `we`).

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

- Execute the planner's compiled `file:line` checklist directly; skip Round-0 discovery and domain cards unless a fix round adds state or triggers a class sweep.
- Never build or run tests locally ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)). Jenkins (`gerrit_linux_gcc_main` and `gerrit_linux_clang_dbgutil_main`: Python compute enabled, runs `scaddins_pythoncompute`, `unit-python-compute`, `sc_ucalc`, `sc_tiledrendering`) is the build. Check new C++ against the clang-plugin rules in [CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build) before upload.
- Run `python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py --repo <worktree>` before writing `STATUS: UNBUILT`; fix every hit.
- **Prove the prose.** After each fix, grep the commit message, README, `coolwsd.xml.in`, `wsd/protocol.txt`, IDL comments, and nearby comments for every changed or removed symbol, number, and behavior. Back every "every", "never", "all", "strict", or "RFC" with an enumerating test or weaken the wording.
- Never commit, amend, push, stash, rebase, or switch branches from an agent session, and never add `Signed-off-by`, `Co-Authored-By`, or `Change-Id`; only Keith or the supervisor commits ([CEHR-COMMITS.md](CEHR-COMMITS.md)).
- Record deviations in `STATUS.md`: skipped items, reasons, and unreachable tests/binaries. Back status-file claims with command output (`git grep`, `wc -c`, test run), never memory.
- End with `STATUS: DONE`, `STATUS: UNBUILT`, or `STATUS: STUCK <reason>`.

## Fix rounds

Skip on Round 1; apply when fixing review findings.

- **Test first for every reported bug.** Write the requested test and trace it on current code before editing production code. If it passes unchanged, report `NO-REPRO` with the trace and add no code.
- **Mutation check by trace.** For each new test, note in `STATUS.md` which fix line it depends on and why it fails without it.
- Treat review fix sketches as hints: reproduce, then make the smallest correct change. Skip sketches that break an invariant in [collabora-engine-house-rules.md](collabora-engine-house-rules.md#2-invariants) and note why in `STATUS.md`.
- **Fix the class, not the instance.** When a finding names one site, enumerate the class ([CEHR-PLANNING.md](CEHR-PLANNING.md#sibling-sets-to-grep-in-round-0)) in the same round, fix at the lowest common choke point, and list every site as handled or parked in `STATUS.md`.
- **A fix adding state is a small feature.** Add rows in the plan's tables before coding any new cache, eviction, guard scope, flag, state item, or lifetime: consumers ([CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)), siblings ([CEHR-PLANNING.md](CEHR-PLANNING.md#sibling-sets-to-grep-in-round-0)), and cost. Flag any new mechanism in `STATUS.md` for interdiff review next round. Shared-code mechanisms (drawinglayer eviction, browser resource-tracker re-ask, all-document paint order) go in their own commit below the feature with a non-feature test ([House style](#house-style)).
- **A second site in a class triggers the sweep, once.** On a second finding in a class (another `default:` returning `Err:502`, another ignored chunk type), stop fixing individual sites. Run the round-0 sweep ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder), [CEHR-RENDERERS.md](CEHR-RENDERERS.md)), record the table in the decided file, and fix or park every row in one round.
- **Pause on open questions.** If a finding needs Keith's decision, stop work on that mechanism—no fix or review runs until decided.
- Never edit the decided file or matrix from a fix round; propose text in `STATUS.md`. Mark a decided-file entry "fixed" only with its SHA and `file:line`.

## Author's pre-review pass

Before Round-1 review, copy this template into `STATUS.md` and fill each line from a command or trace. Refs: [test quality](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail), [build & clang plugins](CEHR-TESTING.md#jenkins-is-the-build), [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md).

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
