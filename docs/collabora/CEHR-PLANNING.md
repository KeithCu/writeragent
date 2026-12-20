> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Planning a feature

The plan defines the spec for implementation and review, compiling triggered domain rules and Round-0 discovery into coder checklists. `PLAN.md` follows this numbered order; the tables under items 2, 5, 6, and 13 are its only templates.

1. **Base and scope.** Base commit SHA, branch, and explicit out-of-scope items.
2. **Decisions.** One sentence per choice left open by the brief, with `file:line` evidence; name rejected alternatives and why.

   Write the decisions in this form:

   ```markdown
   ### Settled / parked decisions (item 2)

   Drafted here for the supervisor and Keith to freeze into `collabora-decided/<change>.md`:

   - **<topic>:** <one-line rule and why>.
   ```
3. **Questions for Keith, before coding.** Behavior, Excel-compatibility, policy, or interface questions unsettled by code, each with options and a recommendation. Coding waits on open mechanism questions. See [Questions to settle in the plan](#questions-to-settle-in-the-plan).
4. **The one mechanism.** Decide identity, ownership, and lifetime once. Prefer existing Calc concepts (`ScDrawObjData::Type`, listener, reference-update hook) over names, positions, or side tables—Calc rewrites shape names, main anchors, and positions on ordinary paths.
5. **Sibling-site table.** For each new flag, guard, hook, or branch, list every reader/writer (`handled` or `parked`, one line each). See [Sibling sets to grep in round 0](#sibling-sets-to-grep-in-round-0).

   Items 5 and 8–11 share this one table. An untriggered item among 8–11 is one `N/A` line, not an empty table.

   ```markdown
   ### Compiled site checklist (items 5 & 8–11)

   | Status | file:line | Required change | Helper / convention |
   |---|---|---|---|
   | handled | `sc/source/...:123` | ... | `o3tl::trim` / existing helper |
   | deliberate | `sc/source/...:456` | leave as `<what user sees>` | [invariant 17](collabora-engine-house-rules.md#2-invariants) |
   | parked | `sc/source/...:789` | defer to `<follow-up>` | `collabora-decided/<change>.md` |
   ```
6. **Bounds table.** For each new service/document string or array: max, storage, and re-send/re-hash/copy rate (per cell, paint, or state frame).

   Items 6 and 7 share this one table. If item 7 is untriggered, write `N/A` in the skew column.

   ```markdown
   ### Bounds & skew (items 6–7)

   | Field / boundary | Max / rule | Storage / reuse | Skew result |
   |---|---|---|---|
   | `<field / wire part>` | `<named constant>` | `<owner; re-send / copy rate>` | `<new/old kit/service/AddIn cell text>` |
   ```
7. **Skew table** [`N/A` if untriggered]. For JSON, URL, `dlsym`, or IDL changes: new kit/old service, old kit/new service, new `sc`/old AddIn, with resulting cell text. Optional-load new `dlsym` symbols. Run emitted JSON through WriterAgent (`calc_range.materialize_inputs` for inputs); record required WriterAgent version in README Wire.
8. **Consumer table** [`N/A` if untriggered]. For new value kinds, token types, `StackVar`, cell states, or result flags: one-sentence convention ([invariant 17](collabora-engine-house-rules.md#2-invariants)), then every result-reading/stack-switch site marked `handled`, `deliberate: <what the user sees>`, or `parked` ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md)). Record triggered rows in the compiled site checklist under item 5.
9. **Decoder inventory** [`N/A` if untriggered]. For bytes handed to a parser/decoder: per accepted format, what it allocates/loops over and its bound ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)). Record triggered rows in the compiled site checklist under item 5.
10. **Renderer table** [`N/A` if untriggered]. For anything drawn: one row per visual rule, one column per renderer ([CEHR-RENDERERS.md](CEHR-RENDERERS.md)). Record triggered rows in the compiled site checklist under item 5.
11. **New-outcome table** [`N/A` if untriggered]. For new caches, evictions, lifetimes, or states: each newly possible outcome and every consumer's action ([CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)). Record triggered rows in the compiled site checklist under item 5.
12. **Lifecycle matrix.** Every event in the [lifecycle matrix template](#lifecycle-matrix-template) groups that intersect the layers this change touches, marked `handle`, `accept`, or `out of scope`, with one-line why and test binary per `handle`. `accept` on formula composition (`IFERROR`, two calls, `LET`/`LAMBDA`, function wizard) states what the user sees. One matrix per feature in `collabora-decided/<change>.md`, frozen after round 1 (follow-ups go to a separate list; fix jobs don't write their own).
13. **Hard tests named for round 1.** At minimum: persistence round trip, view-level path, structural operation, and undo of the common edit—written with Round-1 code.

   ```markdown
   ### Round-1 test checklist (item 13)

   | Test / binary | Concrete input / producer | Distinguishing assertion | Compiled row |
   |---|---|---|---|
   | `CppunitTest_<name>` / `UnitPythonCompute` | `<literal input or captured producer sample>` | `<exact result vs. neighbour>` | `sc/source/...:123` |
   ```
14. **Pre-existing bugs.** Shared-code findings, each its own change ([CEHR-CODING.md](CEHR-CODING.md#house-style)). If the feature calls the buggy pattern, grep all callers now and pick one home for the fix.
15. **Stack shape.** Branch stacking and which commit first introduces APIs each test file calls. Keep every commit correct as top of stack (e.g. if render fills a cache only a later gc empties, reorder or note in `Limitations:`).
16. **Landing bar.** [CEHR-REVIEWING.md](CEHR-REVIEWING.md#reviewing) default unless overridden.
17. **Acceptance.** Jenkins targets ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)) covering the change.

Read this doc, the brief, the design doc, and the code—skip history sections and prior review logs.

## Compiling checklists for the coder

Hand the coder finished answers, not research tasks:

- Never tell the coder to "follow `CEHR-RESULT-TYPES.md`" or "grep sibling sites". Run Round-0 greps and library/importer/producer probes from every triggered card ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)), and compile concrete `file:line` rows into `PLAN.md`.
- Every `handled` row names the exact `file:line`, required change, and existing helper (`o3tl::trim`, `tools::JsonWriter`, `comphelper::Base64`, `ScDrawLayer` helpers, etc.).
- Every Round-1 test row names the binary (`CppunitTest_*` / `UnitPythonCompute`), concrete input or producer sample, and assertion separating the outcome from neighbours.
- Draft settled/parked decisions in `PLAN.md`; supervisor and Keith freeze them into `collabora-decided/<change>.md` after Round-0 answers.

## Lifecycle matrix template

**Include only groups and events intersecting touched layers** (omit Draw layer, Rendering, and UI for a pure `wsd`/`net` wire change). Within applicable groups, keep every row.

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

Ask applicable questions with a recommendation:

- **Excel behavior:** probe live Excel or cite a source; never claim "as in Excel" from memory.
- **Cell contents** when visible result is not a value (image, pending): image result is a general image token (Kohei, 21132); otherwise empty, like Excel picture-in-cell, unless decided otherwise.
- **Bounds and sizes:** every new field ([invariant 3](collabora-engine-house-rules.md#2-invariants)). Each accepted image format requires a decoder audit ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)); start with the smallest set (PNG is matplotlib's default) and add formats in follow-ups.
- **Consumer view:** one-sentence convention ([invariant 17](collabora-engine-house-rules.md#2-invariants)), including direct-on-stack and `TYPE`, `CELL("TYPE")`, `ISTEXT`, `ISBLANK`, `N`, `COUNTA`.
- **Persistence:** per export filter (ODS, XLSX, XLS, HTML, CSV, dBase), what is written and what reloads.
- **Retention:** memory per result, document max, and whether there is a budget (record "no budget" explicitly in the plan).
- **Draw layering:** grid lines, borders (including thick), text, marks, sparklines, data bars. Decide insets/z-order or explicitly record "leave it".
- **Hidden or disabled:** [invariant 19](collabora-engine-house-rules.md#2-invariants) answers it; list visible surfaces.
- **Visibility:** tracebacks, stdout, errors in shared docs; logs and admin dumps.
- **Command scope:** one user, one document, or every session; confirmation; when shown.
- **Runtime config propagation:** how changes reach running kits, or document "needs new kits".
- **Interface shape:** extend an existing UNO interface or add a new one (nothing shipped yet, so reshape now if justified).
- **Version skew:** must kit and service ship together? Minimum WriterAgent version?
- **Composition:** two calls in one cell (which wins?), nested `LET`/`LAMBDA`, self-reference.
- **Error vocabulary:** stable ASCII tokens Python receives; whether 1×1 ranges match single refs. Use Calc stack types (`svSingleRef`, `svDoubleRef`, `svMatrix`), not "single cell".

## Sibling sets to grep in round 0

Put these in the sibling-site table before coding:

- Every `InterpretTail` exit (matrix, scalar, error, empty RPN, compile error) and `ScInterpreter::Init`.
- Both `ProcessPendingMatrixResizes` drains and `ScDocShell::ResolveSpilledOutputs`.
- Every caller of `Mark`/`UnmarkFormulaSpilled`, `MarkPendingMatrixResize`, `ResizeMatrixFormula`, and each `SetPython*` setter.
- Neighbouring `IsIn*()` guards: `IsInInterpreter`, `IsInLayoutStrings`, `IsInDtorClear`, `IsThreadedGroupCalcInProgress`, `IsMatrixResizeGuarded`, `IsInUndo`.
- `ScFormulaCell` copy constructor and clone paths for every new member.
- Every operator in a family (`+ - * / ^ & =` and comparison matrix path), not just the reported one.
- Every `SC_ADDINARG_*` case and stack-type case in `ScExternal`; both `FillMixedArray` overloads.
- Every `URM_*` mode, and Insert, Delete, Move, Copy tab.
- Every renderer (Rendering row above).
- Every URL/header/buffer log or dump site: `grep -n 'getUrl()\|dumpState\|dumpHex\|ex.what()' net/ wsd/`.
- Every UI surface showing/gating the command; unify duplicated gates (`inputhdl.cxx` and `tabvwsha.cxx`).
- New command slots: `HasEditView` finish-input switch in `ScCellShell::ExecuteEdit` (missing slot reads pre-edit cell); state (must not interpret) vs. execute (may); read-only doc/view; browser allowlist in `Definitions.MenuCommands.ts`.
- Draw-object creation: undo recorded by constructor/setters before insert (`SdrGrafObj` sets name/title/description for SVG), and sibling create-name-insert callers (`lcl_InsertGraphic`, `PasteGraphic`, `PasteDraw`).
- Kit-to-browser messages: `browser/src/` consumers, including error/miss handling.
- Added/moved undo brackets: document-wide side effects inside (`EnsureGraphicNames` names every unnamed picture on every sheet, so one undo inside a paste group un-names them all), and outermost undo label for all callers. For not-yet-inserted objects, turn undo off around setup per `SdrEditView::InsertObjectAtView`.
