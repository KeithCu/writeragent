# Calc conditional formatting — developer guide

This document is for maintainers who need to understand **how WriterAgent exposes LibreOffice Calc conditional formatting**, how that maps to **UNO**, what was implemented in the codebase, and **what work remains** for parity with rich spreadsheet UIs (including OnlyOffice-style “umbrella” features).
---

## 1. User-facing behavior (extension tools)

Conditional formatting tools live in the **specialized** tier (`conditional_formatting` domain). The main chat agent does **not** see them in the default tool list; callers use **`delegate_to_subagent`** with `domain: "conditional_formatting"`. See [`specialized-toolsets.md`](specialized-toolsets.md) and [`AGENTS.md`](../../AGENTS.md) (Calc section).

| Tool | Role |
|------|------|
| `conditional_formatting_add` | Append a **classic** rule: operator + optional formulas + **cell style name** or **inline formatting** (`bg_color`, `font_color`, `bold`) when the rule matches. |
| `conditional_formatting_list` | List rules on a range (or every conditional format on the active sheet, including rules on blank cells, when `range` is omitted; each rule then includes its `range` and per-range `index`). |
| `conditional_formatting_remove` | Remove one rule by **0-based** index, or **clear all** rules on the range if `rule_index` is omitted. |

Implementation: [`plugin/calc/conditional.py`](../../plugin/calc/conditional.py). Base class: `ToolCalcConditionalBase` in [`plugin/calc/base.py`](../../plugin/calc/base.py). The conditional sub-agent also receives core **`style_list`** (`family=CellStyles`) to discover valid cell style names.

An unknown style returns `INVALID_STYLE` with `details.hint` (calls `style_list` with `family='CellStyles'`) and an optional `details.similar`. `range` must name one block (`INVALID_PARAM`, `"Pass exactly one range."`), an out-of-range `rule_index` on remove returns `INVALID_PARAM`, and unreadable `formula1` / `formula2` expressions on add return `INVALID_PARAM` before any inline style is created. For `conditional_formatting_list`, an omitted or empty `range` lists every conditional format on the active sheet (including rules on blank cells) and adds `range` plus a per-range `index` to each rule. There is no catch-all code for conditional formatting errors; unexpected UNO failures reach `execute_safe`.

**Inline formatting:** Instead of passing an existing `style`, callers can pass `bg_color`, `font_color`, and/or `bold` (never both `style` and inline formatting). Calc creates (or reuses) a deterministic hidden `CellStyle` named `WA CF` plus the active components (e.g. `WA CF bg #FF0000 bold`, `Hidden=True`), and clears `CellBackgroundComplexColor` / `CharComplexColor` via `clear_complex_color` (`plugin/doc/visual_helpers.py`) with a native blank `XComplexColor` from an uninserted `RectangleShape` so `.xlsx` `<dxfs>` keeps the RGB colours instead of an inherited theme link. When that style already exists with the requested look as direct values on the style, the tool uses it and does not write style properties. A style with no values of its own does not count as having the look. The result includes `style` and `style_created` (`True` when newly inserted, `False` when reused). Hidden keeps the Styles deck clean while Calc's Conditional Formatting dialog still lists the style (`SfxStyleSearchBits::All`); `CellStyle` insertion is not undoable in LibreOffice (`styleuno.cxx`), so undoing the rule leaves the unused hidden style.

LibreOffice refuses every cell-style change while any sheet is protected (`lcl_AnyTabProtected`, `sc/source/ui/unoobj/styleuno.cxx`). Values set before the style is inserted are lost. If the matching `WA CF` style is missing or no longer has the requested look, `conditional_formatting_add` refuses with `CELLS_PROTECTED`, names the protected sheet, and tells the caller to pass `style` with an existing cell style such as `"Good"` or `"Bad"`. No style is inserted on that refusal.

---

## 2. LibreOffice UNO — two different models (critical)

LibreOffice exposes **two** ways to work with conditional formatting. WriterAgent’s tools use the **first** path for classic rules; when a range already has a **data bar, color scale, or icon set**, `conditional_formatting_add` keeps that format through the second path and adds the classic rule beside it.

### 2.1 Legacy / “table” conditional format (what we implement)

- **Property:** `ConditionalFormat` on a **`SheetCellRange`** (or a cursor spanning a used area).
- **UNO type:** [`TableConditionalFormat`](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1sheet_1_1TableConditionalFormat.html) implementing [`XSheetConditionalEntries`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XSheetConditionalEntries.html).
- **Add a rule:** [`addNew(sequence<PropertyValue>)`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XSheetConditionalEntries.html#ae6003e13d9f4a9723070b73f4b62c818). Supported properties include **`Operator`**, **`Formula1`**, **`Formula2`**, **`SourcePosition`**, **`StyleName`** (see IDL docs for the exact set).
- **Semantics:** The **first** matching rule in index order wins (documented on `TableConditionalFormat`).

This matches the classic “apply **named cell style** when condition X holds” workflow. It is **not** the same object model as Excel’s Data Bar / Icon Set dialogs, but it is stable, well-documented, and sufficient for value comparisons, formulas, and (on LibreOffice) duplicate detection via extended operator codes.

### 2.2 Sheet-level conditional formats container (“modern” API)

- **Property:** `ConditionalFormats` on the **sheet**, implementing [`XConditionalFormats`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XConditionalFormats.html).
- **Create:** `createByRange(XSheetCellRanges)` returns an **ID**; **`removeByID`** removes a block.
- **Each block:** [`ConditionalFormat`](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1sheet_1_1ConditionalFormat.html) service with **`XConditionalFormat.createEntry(Type, Position)`** where **`Type`** is [`ConditionEntryType`](https://api.libreoffice.org/docs/idl/ref/namespacecom_1_1sun_1_1star_1_1sheet_1_1ConditionEntryType.html): **CONDITION**, **COLORSCALE**, **DATABAR**, **ICONSET**, **DATE**, etc.
- **Polymorphic entries:** [`XConditionEntry`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XConditionEntry.html) — concrete services include [`DataBar`](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1sheet_1_1DataBar.html), **ColorScale**, **IconSet**, etc.

**Implication:** Rules created **only** through this newer pipeline may **not** appear in `getPropertyValue("ConditionalFormat")` on a cell range, and **vice versa**. When a live format on the range holds a data bar, color scale, icon set, or date condition, **`conditional_formatting_list`** reads the classic entries from the live sheet-level formats. Otherwise it reads the legacy range property.
---

## 3. Operators: `ConditionOperator` vs `ConditionOperator2`

The historical [`ConditionOperator`](https://www.openoffice.org/api/docs/common/ref/com/sun/star/sheet/ConditionOperator.html) enum (Apache OpenOffice baseline) ends at **`FORMULA`**.

LibreOffice adds **[`ConditionOperator2`](https://api.libreoffice.org/docs/idl/ref/namespacecom_1_1sun_1_1star_1_1sheet_1_1ConditionOperator2.html)** with at least:

| Code | Name |
|------|------|
| 10 | `DUPLICATE` |
| 11 | `NOT_DUPLICATE` |

These are still passed as the **`Operator`** property in `addNew` — the value is a **numeric** operator code (PyUNO may surface it as `int`-like constants from `ConditionOperator2`).

### Reading entries back

[`XSheetCondition`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XSheetCondition.html) `getOperator()` predates extended codes. For reliable round-tripping of **10** and **11**, use [`XSheetCondition2`](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XSheetCondition2.html) **`getConditionOperator()`** / **`setConditionOperator(long)`**.

WriterAgent follows the same pattern as [`plugin/calc/pivot.py`](../../plugin/calc/pivot.py): **`queryInterface(uno.getTypeByName("com.sun.star.sheet.XSheetCondition2"))`** — imported IDL classes are **not** passed directly to `queryInterface` in PyUNO.

Listing output includes:

- **`operator`**: stable string (e.g. `DUPLICATE`) via `_OPS` in [`plugin/calc/conditional.py`](../../plugin/calc/conditional.py) (unknown codes become `str(code)`).
- **`operator_code`**: present when `XSheetCondition2` succeeds (integer, e.g. `10`).
---

## 4. What we implemented in code (this iteration)

File: [`plugin/calc/conditional.py`](../../plugin/calc/conditional.py).

1. **`DUPLICATE` / `NOT_DUPLICATE`** on `conditional_formatting_add`  
   - Operator values use **`ConditionOperator2`** when importable, with fallback to **10** / **11**.  
   - **`formula1`** is **not** required for these operators (empty string is fine).

2. **Validation**  
   - **`BETWEEN` / `NOT_BETWEEN`** require **`formula2`**.  
   - Other operators (except duplicates) require non-empty **`formula1`**.

3. **`conditional_formatting_list`**  
   - Prefer **`XSheetCondition2.getConditionOperator()`** so extended codes map to **`DUPLICATE`** / **`NOT_DUPLICATE`** instead of opaque enum strings.  
   - Expose optional **`operator_code`** for debugging and agent reasoning.

4. **Missing `ConditionalFormat` container**  
   - If `getPropertyValue("ConditionalFormat")` returns **`None`**, we **`createInstanceWithContext("com.sun.star.sheet.TableConditionalFormat", ctx)`** via the document’s component context (see **`_ensure_table_conditional_format`**). This avoids a rare first-rule failure on some paths.

5. **`conditional_formatting_remove` and Undo**  
   - Clear-all checks the range's `getPropertyState("ConditionalFormat")`, so it also removes color scales, data bars, and icon sets, while remaining a no-op (no undo step) when no cell in the range carries a conditional-format attribute. It does not read `sheet.ConditionalFormats`, which keeps a stale entry over some cleared cells after a partial clear.
   - Split-ID recovery (`_read_conditional_format`) verifies that every sheet-level format touching the range holds the same classic rules, so a range with overlapping, different rules (or non-classic entries) lists none and refuses `rule_index` with `INVALID_PARAM`. When `ConditionalFormat` is already non-empty (e.g. a sub-range uniformly covered by two formats), `conditional_formatting_remove` (with `rule_index`) refuses with `INVALID_PARAM` if `_sheet_formats_covering` returns more than one entry. That helper returns `[]` when the range state is `DEFAULT_VALUE`, sorts full-coverage entries by `ID` (`ScCondFormatIndexes` is a sorted vector, `sc/inc/attrib.hxx:271`), reads `ConditionalFormatLocal` so formula text matches sheet-level separators, decimal comma, and localized function names, drops entries before the first match on `(Formula1, StyleName)`, then `Formula1` alone (range getters return programmatic style names, `fmtuno.cxx:532-535`, while sheet entries return display names, `condformatuno.cxx:769-771`), then `StyleName` alone (for relative formulas printed from a different source position), skipping non-classic entries while matching (while `_sheet_rule_signature` still returns `None` for them), and collapses identical remaining entries (from Undo split IDs) to one.
   - `conditional_formatting_add` uses the same `_sheet_formats_covering` check before creating any inline style, refusing true overlaps with `INVALID_PARAM` and advising clearing the range or editing in **Format ▸ Conditional ▸ Manage**. Classic-only overlaps still refuse rather than merging through `TableConditionalFormat` or mutating `XConditionalFormats` because `createEntry` (`condformatuno.cxx:466`) records no undo, `ScCondFormatEntryObj` (`condformatuno.cxx:67-76, 772-785`) omits `SourcePosition` and returns native-grammar formulas, non-classic entries cannot round-trip through `TableConditionalFormat`, and merging would resurrect rules left stale by `handleOneRange`. When `ConditionalFormat` reads empty on a non-`DEFAULT_VALUE` (mixed) range, `_collect_mixed_format_groups` checks the first sub-range of each `getUniqueCellFormatRanges()` group via `_sheet_formats_covering` before creating any inline style (all sub-ranges in a group share one cell pattern) and merges groups with identical rules into one `SheetCellRanges` write so rules like `DUPLICATE` stay intact across differently formatted cells. `conditional_formatting_add` refuses `DUPLICATE` / `NOT_DUPLICATE` only when more than one merged group remains (so a uniform non-classic format behaves like other operators). It then appends the rule (with `SourcePosition` at the target's top-left cell) to each merged group's snapshot, and inside one `UndoStepOrRollback` resets the whole range, writes the empty container to the whole range (so Redo clears stale entries when a sub-range rule is at the top), and writes each merged group back.
   - When the range already has a color scale, data bar, icon set, or date condition, the range `ConditionalFormat` setter would delete that format (`cellsuno.cxx:2233-2240`). Live formats come from `_sheet_formats_covering` on the first sub-range of each unique format group, so a stale list row after a partial clear is ignored. `_live_formats` returns `[]` immediately when no touching sheet format holds a special entry, so list and add stay cheap on classic-only sheets. If every live format covers exactly the add range and `ConditionalFormat` is `DIRECT_VALUE`, the tool appends a classic entry to the already attached sheet-level format. If the ranges differ, or the exact range is not `DIRECT_VALUE` after a partial clear, LibreOffice 26.8 and later get a separate `createByRange` format (that call attaches the format to the cells on 26.8; below 26.8 it would not draw until reload, so the tool leaves the existing format and says the rule was not added). A later add on that same exact range appends to the classic-only format already there instead of creating another, but only when that format is live on every cell of the range; after a partial clear a leftover list entry is skipped and a new format is created. Sheet-level entries store the style display name (`condformatuno.cxx:709`) and compile formulas in the document grammar (`condformatuno.cxx:716-718`), so the add writes `DisplayName` and prints formulas with the document's `FormulaConvention`. Undo records a snapshot with `setPropertyToDefault("UserDefinedAttributes")` (`ScUndoClearItems::Undo`, `undoblk.cxx:2206`). For an append, that restore puts the format back. For a format this add created, Undo also `removeByID`s it; when the snapshot was recorded, the native restore drops the dead ID that `removeByID` leaves on the cells (`condformatuno.cxx:363`). For a different-range add, the snapshot starts from the add range and grows until no sheet format sticks out of the box, and also includes every format on the sheet whose ID is at or above the lowest ID in the box, because LibreOffice gives restored formats new IDs starting at the highest remaining ID + 1 (`ScTable::CopyConditionalFormat`, `sc/source/core/data/table2.cxx:697-720`) while the cells keep their old IDs. If an array formula kept LibreOffice from recording the snapshot, Undo of an append leaves the data bar and the added rule; Redo then writes the rule a second time. If that array formula crosses the edge of the snapshot box, Undo of a created format removes the rule but the ID stays on the cells, and the next format created can take that ID and also apply there. `conditional_formatting_remove` with `rule_index` checks special formats before the multiple-format refusal: with no classic entry it reports that the range has no conditional formats; otherwise it refuses with `INVALID_PARAM` when a live format on the range also holds a special entry, because LibreOffice cannot drop one entry from that mixed format without losing the data bar, color scale, icon set, or date condition. Clear-all still removes every format on the range.
   - Both `conditional_formatting_add` and `conditional_formatting_remove` read `ConditionalFormat`, mutate the detached snapshot, then run `setPropertyToDefault("ConditionalFormat")` and write `ConditionalFormat` back inside `UndoStepOrRollback` (`_replace_conditional_format`). Because Calc's `SC_WID_UNO_CONDFMT` setter removes old rules without recording undo (and skips `ReplaceConditionalFormat` when cleared), the `setPropertyToDefault` reset records the prior rules for Ctrl+Z while the trailing write updates `sheet.ConditionalFormats` (and an extra redo action repeats the empty write when all rules are removed so Redo also clears `sheet.ConditionalFormats`).

6. **Tests**  
   - UNO: [`tests/calc/test_conditional_uno.py`](../../tests/calc/test_conditional_uno.py) — `test_calc_conditional_formatting` covers **BETWEEN** and **DUPLICATE** behavior (operator labels exercised indirectly).
---

## 5. What to do next (recommended roadmap)

### 5.1 Short term (same legacy API)

- Add UNO coverage for **`NOT_DUPLICATE`**, **`FORMULA`**, and **`NOT_BETWEEN`** if any regressions show up on specific LibreOffice versions.  
- Optional: expose **`SourcePosition`** in `conditional_formatting_add` for relative formulas (PropertyValue **`SourcePosition`** — see `XSheetConditionalEntries` docs).  
- Document in tool descriptions that **`conditional_formatting_list`** still omits the visual parameters of data bars, color scales, and icon sets.

### 5.2 Medium term (full listing)

- Implement **merged** listing: legacy range **`ConditionalFormat`** **plus** sheet **`ConditionalFormats`** entries whose **`Range`** intersects the requested range.  
- Define a clear JSON shape (e.g. `source: "legacy_range" | "sheet_conditional_formats"`) so LLMs do not confuse the two.

### 5.3 Larger feature (OnlyOffice “umbrella” parity for presets)

- New tools (or a structured sub-API) using **`XConditionalFormats.createByRange`**, **`ConditionalFormat.createEntry`**, and configuration of **`DataBar`**, **`ColorScale`**, **`IconSet`** services.  
- Expect **large** JSON schemas (many optional visual parameters) and substantial UNO testing.  
- Cross-reference: [`onlyofficeai_analysis.md`](../archive/onlyofficeai_analysis.md) §7.3 (preset helpers vs UNO).
---

## 6. Debugging tips

- **PyUNO `queryInterface`:** Use **`uno.getTypeByName("com.sun.star....")`** — see `query_interface` in [`calc_utils.py`](../../plugin/calc/calc_utils.py).  
- **First rule fails with no container:** Check **`_ensure_table_conditional_format`** and LO version; verify **`TableConditionalFormat`** service name.  
- **Operator shows wrong in UI but list looks right:** Compare **`operator_code`** from **`conditional_formatting_list`** against `_OPS` in [`conditional.py`](../../plugin/calc/conditional.py) (unknown codes become `str(code)`).  
- **Rules from UI missing in list:** User may have created **modern** CF — see §2.2; implement merged listing (§5.2).
---

## 7. Related files

| File | Purpose |
|------|---------|
| [`plugin/calc/conditional.py`](../../plugin/calc/conditional.py) | Tools + UNO helpers + `_OPS` |
| [`plugin/calc/base.py`](../../plugin/calc/base.py) | `ToolCalcConditionalBase`, `specialized_domain` |
| [`plugin/calc/bridge.py`](../../plugin/calc/bridge.py) | Range resolution |
| [`plugin/doc/specialized_base.py`](../../plugin/doc/specialized_base.py) | `delegate_to_subagent` (`DelegateToSubagent`) |
| [`specialized-toolsets.md`](specialized-toolsets.md) | Delegation overview |
| [`sheet-filter.md`](sheet-filter.md) | **Separate feature:** standard sheet filter / AutoFilter (`sheet_filter` domain) |
---

*Last updated to match the DUPLICATE / BETWEEN / XSheetCondition2 listing work and the dual-UNO documentation above.*

## 8. Not AutoFilter

**Standard sheet filtering** (AutoFilter / “hide rows that do not match”) is a **different** UNO surface (`XSheetFilterable`, `FilterOperator2`, `TableFilterField2`) from **conditional formatting** (`TableConditionalFormat`, `ConditionOperator`). It is documented and implemented separately: **[sheet-filter.md](sheet-filter.md)** (`sheet_filter` domain, tools `sheet_apply_filter`, `sheet_clear_filter`, `sheet_get_filter`).

For **compound logic** in *conditional formatting* rules, use operator **`FORMULA`** with a single Calc expression (e.g. `=AND($A1>5,$A1<10)` relative to the formatted range).
