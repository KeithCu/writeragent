> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Planning a feature

The plan is the spec that implementation and review are measured against, and compiles triggered domain rules and Round-0 discovery into concrete checklists for the coder. It must contain, in this order:

1. **Base and scope.** The base commit recorded as a sha, the branch, and what is out of scope for this change.
2. **Decisions.** One sentence each, with the `file:line` evidence, for every choice the brief left open. Where two mechanisms were possible, name the rejected one and why.
3. **Questions for Keith, asked before coding.** Every behavior, Excel-compatibility, policy, or interface question the planner cannot settle from the code, each with options and a recommendation. Coding does not start on a mechanism with an open question. [Questions to settle in the plan](#questions-to-settle-in-the-plan) lists the questions that come up on every feature.
4. **The one mechanism.** Identity, ownership, or lifetime is decided once. Prefer an existing Calc concept (an `ScDrawObjData::Type`, a listener, a reference-update hook) over a name, a position, or a side table. A mechanism that Calc rewrites on ordinary paths (shape names, main-anchor cells, positions) is not an identity.
5. **Sibling-site table.** For each new flag, guard, hook, or branch, every reader and writer of the state it protects, one line per site, each `handled` or `parked`. [Sibling sets to grep in round 0](#sibling-sets-to-grep-in-round-0) names the sets to grep.
6. **Bounds table.** For each new string or array from the service or the document: its maximum, where it is stored, and how often it is re-sent, re-hashed, or copied (per cell, per paint, per state frame).
7. **Skew table** [If triggered; otherwise write `N/A` in one line.], for any change to request or response JSON, a URL, a `dlsym` symbol, or IDL: new kit with old service, old kit with new service, new `sc` with old AddIn, each with the resulting cell text. New `dlsym` symbols are optional at load. Service claims are checked by running the exact emitted JSON through WriterAgent (`calc_range.materialize_inputs` for inputs), not assumed. The README Wire section names the WriterAgent version required.
8. **Consumer table** [If triggered; otherwise write `N/A` in one line.], for any new value kind, token type, `StackVar`, cell state or result flag: the convention in one sentence ([invariant 17](collabora-engine-house-rules.md#2-invariants)), then every site that reads a cell result or switches on the stack type, each `handled`, `deliberate: <what the user sees>` or `parked` ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md)).
9. **Decoder inventory** [If triggered; otherwise write `N/A` in one line.], for any bytes handed to a parser or decoder: per accepted format, what the decoder allocates or loops over, and the bound for each ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)).
10. **Renderer table** [If triggered; otherwise write `N/A` in one line.], for anything drawn: one row per visual rule, one column per renderer ([CEHR-RENDERERS.md](CEHR-RENDERERS.md)).
11. **New-outcome table** [If triggered; otherwise write `N/A` in one line.], for any cache, eviction, lifetime or state the change adds: each outcome that was impossible before, and what every consumer does with it ([CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)).
12. **Lifecycle matrix.** Every event in the template below, with `handle`, `accept`, or `out of scope`, a one-line why, and the test binary for each `handle`. An `accept` on a formula-composition row (`IFERROR`, two calls, `LET`/`LAMBDA`, function wizard) also states what the user sees. There is one matrix per feature, kept with the change's decided file (`collabora-decided/<change>.md`); it is frozen after round 1, fix jobs do not write their own, and new cells go to a follow-up list.
13. **Hard tests named for round 1.** At least: a persistence round trip, a view-level path, a structural operation, and undo of the most common edit. These are written with the first implementation, not debated later.
14. **Pre-existing bugs.** Anything found in shared code during research, each as its own change ([CEHR-CODING.md](CEHR-CODING.md#house-style)). If the feature will call the buggy shared pattern, grep every caller of the pattern now and decide one home for the fix.
15. **Stack shape.** Which branch sits on which, and for each test file, which commit first adds the APIs it calls. Each commit is correct when it is the top of the stack: if it relies on a later commit (render fills a cache that only gc empties), either reorder them or say so in its `Limitations:` block.
16. **Landing bar.** [CEHR-REVIEWING.md](CEHR-REVIEWING.md#reviewing)'s default unless the plan says otherwise.
17. **Acceptance.** Which Jenkins targets ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)) cover the change's tests.

The planner reads this document, the brief, the feature's design doc, and the code. The planner does not read history sections or prior review logs.

## Compiling checklists for the coder

The planner hands the coder finished answers, not research tasks:

- Never tell the coder "follow `CEHR-RESULT-TYPES.md`" or "grep sibling sites". Read every triggered domain card ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)), run the Round-0 greps and library, importer, or producer probes, and compile the answers into concrete `file:line` rows in `PLAN.md`.
- Every `handled` row names the exact `file:line` site, the exact change, and the existing helper to call (`o3tl::trim`, `tools::JsonWriter`, `comphelper::Base64`, `ScDrawLayer` helpers, etc.).
- Every Round-1 test row names the target binary (`CppunitTest_*` / `UnitPythonCompute`), the concrete input or producer sample, and the exact assertion separating the outcome from its neighbours.
- Draft settled and parked decisions in `PLAN.md` (the supervisor and Keith freeze them into `collabora-decided/<change>.md` after Round-0 questions are answered; the planner does not create or edit decided files).

This skeleton is the canonical format for items 2, 5–11, and 13 above (put `N/A` for untriggered tables instead of emitting empty blocks). Copy it into `PLAN.md`:

```markdown
### Compiled site checklist (items 5 & 8–11)

| Status | file:line | Required change | Helper / convention |
|---|---|---|---|
| handled | `sc/source/...:123` | ... | `o3tl::trim` / existing helper |
| deliberate | `sc/source/...:456` | leave as `<what user sees>` | [invariant 17](collabora-engine-house-rules.md#2-invariants) |
| parked | `sc/source/...:789` | defer to `<follow-up>` | `collabora-decided/<change>.md` |

### Bounds & skew (items 6–7)

| Field / boundary | Max / rule | Storage / reuse | Skew result |
|---|---|---|---|
| `<field / wire part>` | `<named constant>` | `<owner; re-send / copy rate>` | `<new/old kit/service/AddIn cell text>` |

### Round-1 test checklist (item 13)

| Test / binary | Concrete input / producer | Distinguishing assertion | Compiled row |
|---|---|---|---|
| `CppunitTest_<name>` / `UnitPythonCompute` | `<literal input or captured producer sample>` | `<exact result vs. neighbour>` | `sc/source/...:123` |

### Settled / parked decisions (item 2)

Drafted here for the supervisor and Keith to freeze into `collabora-decided/<change>.md`:

- **<topic>:** <one-line rule and why>.
```

## Lifecycle matrix template

**Include only the groups and events that intersect the layers touched by this change** (for example, omit Draw layer, Rendering, and UI for a pure `wsd`/`net` wire change). Within applicable groups, do not skip rows because they look unlikely.

| Group | Events |
|---|---|
| Cell store | recalc; lazy or async interpret after `TrackFormulas`; overwrite with a value; overwrite with a non-feature formula; overwrite with another feature formula; Delete Contents and the Delete key; formula-to-value; bulk `SetValues`, `SetFormulaCells`, `TransferCellValuesTo`, `CopyCellValuesFrom`; defined-name redefine; `IF`, `CHOOSE`, `IFERROR` branch not reached; error-argument short-circuit; two identical calls in one formula; two distinct calls in one formula, also in a shared session; a formula that refers to its own cell; function wizard and `ScSimpleFormulaCalculator`; conditional format and validation formulas; `LET` or `LAMBDA` in the cell's own formula; a `LAMBDA` value held in another cell; a threaded formula group that reaches `=PY()` through a `LAMBDA` or a name; a cell clone (does it copy each transient bit?); each early return of `InterpretTail` (where is each transient bit cleared?); a compile-error formula |
| Sheet structure | insert and delete row or column; insert, delete, move, copy sheet, and `DeleteTabs` of several; cut-and-paste and drag move (`URM_MOVE`); sort with and without "include images"; hide, filter, unhide row or column; merge, including a merged range whose last row is hidden; right-to-left sheet |
| Draw layer | user move and resize; Anchor menu To Cell, To Cell resize-with-cell, To Page; draw-mode copy and paste; Ctrl+drag copy; cross-sheet drag move; cell copy and paste; cut and paste; drag-move of a block; name-dialog rename; `MakeNameUnique` on paste; group and ungroup |
| Rendering | `ScGridWindow::DrawContent`; print and PDF (`ScPrintFunc`); `DrawToDev` callers (copy as image, thumbnail, `docuno` render); `DrawRotated`; cell protection "Hide all" and "Hide when printing" (`sc::isCellContentHidden`, `lcl_HidePrint`); merged origin scrolled out of view; a state change that leaves the cell value unchanged (it needs an explicit `PostPaint` or broadcast, and a tiledrendering test of the invalidation). Grep the callers of `DrawSparklines` and `DrawStrings` for the full renderer list |
| Persistence and undo | ODS save and reload; XLSX save and reload; undo and redo of every `handle` row above; a fix that drops state on delete also restores it on undo; clipboard and undo documents; flush during import or in-progress undo; document close |
| Online | lazy interpret during tile paint; interpret during export; result arriving for an off-screen cell; a cell that was never painted (other sheet, AutoCalc off); several views and tile invalidation; manual recalc mode |
| UI | read-only document and read-only view; protected sheet; in-place edit active; each surface: menubar, notebookbar, context menu (`readOnlyDisabled` is ignored for non-UNO commands, so a non-UNO command needs its own check); item shown when the feature or the service is off; each transition of a status or popup: none to error, error to the same error, error to another error, error to none, error to `#BUSY!`, cursor move between two cells with the same formula text |
| Wire and wsd | each field absent, `null`, wrong type, empty, over its cap; pretty-printed input; trailing garbage; non-200 replies; every exit path of each new wsd command ([invariant 14](collabora-engine-house-rules.md#2-invariants)), with its reply, its `protocol.txt` line, and its browser string; document closing mid-request; no editable view present; when two components hold a timeout for one operation, which fires first |
| Settings and document properties | property added, removed, re-added with the same value, changed during recalc, undo, or load; dialog remove-all then re-add; a document with no `=PY()` cells; each session mode; setting changed while kits are running; first evaluation before the setting is installed |

## Questions to settle in the plan

Ask the ones that apply, with a recommendation.

- **What does Excel do?** Probe live Excel or cite a source; do not write "as in Excel" from memory.
- **What does the cell hold** when the visible result is not a value (an image, a pending call)? An image is the cell's result, as a general image token (Kohei, 21132); otherwise empty, like an Excel picture in a cell, unless decided otherwise.
- **What is bounded, and at what size?** Every new field ([invariant 3](collabora-engine-house-rules.md#2-invariants)). Which image formats, and is a compressed or vector format worth its decode risk? Each accepted format costs a decoder audit ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)). Recommend the smallest set that serves the feature (PNG is matplotlib's default) and add formats as follow-up changes.
- **What does a consumer see?** For a new result type, the one-sentence convention of [invariant 17](collabora-engine-house-rules.md#2-invariants), including the direct-on-stack case and what `TYPE`, `CELL("TYPE")`, `ISTEXT`, `ISBLANK`, `N` and `COUNTA` answer.
- **Is it saved, and in which formats?** For each export filter (ODS, XLSX, XLS, HTML, CSV, dBase), what is written and what a reload shows.
- **How much is retained?** Memory per result, how many results a document can hold, and whether there is a budget. Record the answer (including "no budget") in the plan, not only in a triage file.
- **What does it draw over?** Grid line, borders (thick ones too), text, marks, sparklines, data bars. An inset or a z-order is a decision. "Leave it" is an answer, and it goes in the plan so reviewers stop raising it.
- **Hidden or disabled?** [Invariant 19](collabora-engine-house-rules.md#2-invariants) answers it; say which surfaces show the command.
- **Who sees it?** Tracebacks, stdout, and errors in a shared document; what goes to logs and admin dumps.
- **What scope does a command have** (one user, one document, every session), does it confirm, and when is it shown?
- **How does a runtime change reach running kits**, or is "needs new kits" the documented answer?
- **Interface shape.** New methods on an existing UNO interface or a new interface; nothing has shipped, so reshape now if there is a reason.
- **Version skew.** Must kit and service ship together? Which WriterAgent version is the minimum?
- **Composition.** Two calls in one cell: which wins? Nested `LET`/`LAMBDA`? A reference to the cell itself?
- **Error vocabulary.** What Python receives for an error cell (stable ASCII tokens), and whether a 1×1 range behaves like a single reference. Describe arguments by Calc stack type (`svSingleRef`, `svDoubleRef`, `svMatrix`), not "single cell".

## Sibling sets to grep in round 0

List these in the plan's sibling-site table before writing code.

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
