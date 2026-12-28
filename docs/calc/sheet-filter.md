# Calc standard filter (AutoFilter-style) — developer guide

This document describes **sheet data filtering** in LibreOffice Calc: hiding rows that do not match criteria (the same feature family as **Data → AutoFilter** and **Standard Filter** in the UI). It is **not** related to **conditional formatting** (cell styles based on values). For conditional formatting, see [conditional-formatting.md](conditional-formatting.md).

---

## 1. User-facing behavior (extension tools)

Sheet filter tools live in the **specialized** tier with domain **`sheets`**. The main chat agent does not see them in the default tool list; use **`delegate_to_subagent`** with `domain: "sheets"`. See [specialized-toolsets.md](specialized-toolsets.md).

| Tool | Role |
|------|------|
| `sheet_apply_filter` | Apply one or more conditions (`TableFilterField2` + `FilterOperator2`) to a **data range**. |
| `sheet_clear_filter` | Remove the filter on that range (show all rows again). |
| `sheet_get_filter` | Read back active criteria (round-trip / debugging). |

`sheet_apply_filter` and `sheet_clear_filter` refuse a protected sheet with `CELLS_PROTECTED`, matching Calc's Data menu (`ScCellShell::GetDBState`, `sc/source/ui/view/cellsh2.cxx`). They stay allowed when that sheet's protection has **Use AutoFilter** switched on. UNO does not expose the option flags, so the tools read `autoFilter="false"` from an in-memory xlsx copy (`storeToURL("private:stream")` with `Calc MS Excel 2007 XML`). An ODS copy is not used: saving as `calc8` asks to re-type SHA-512 sheet passwords, and plain ODF 1.3 omits `loext:table-protection`. A sheet name longer than 31 UTF-16 units is treated as not allowing AutoFilter, because xlsx export temporarily renames those sheets (`XclExpXmlStream::validateTabNames` uses `OUString::getLength()`, `sc/source/filter/excel/xestream.cxx`) and a waiting `INDIRECT` formula can keep `#REF!`. `ScCellRangeObj::filter` (`sc/source/ui/unoobj/cellsuno.cxx`) does not check protection, so without this refusal a filter would hide rows on a protected sheet.

`write_range` with `source` leaves out rows hidden by a filter (matching Calc Copy/Paste) and reports them in `rows_filtered_out`, while rows hidden by hand are copied. `search_cells` and `replace_cells` include rows a filter hides; see [search-replace.md](search-replace.md).

Implementation: [`plugin/calc/sheet_filter.py`](../../plugin/calc/sheet_filter.py). Base class: `ToolCalcSheetBase` in [`plugin/calc/base.py`](../../plugin/calc/base.py). Operator labels and JSON → `TableFilterField2` parsing: [`plugin/calc/sheet_filter_criteria.py`](../../plugin/calc/sheet_filter_criteria.py).

---

## 2. LibreOffice UNO model (summary)

- **`XSheetFilterable`** on a **`SheetCellRange`**: call **`createFilterDescriptor`**, configure the descriptor, then **`filter(descriptor)`**.
- **`XSheetFilterDescriptor2`**: **`setFilterFields2` / `getFilterFields2`** with **`com.sun.star.sheet.TableFilterField2`** structs.
- Each **`TableFilterField2`** has:
  - **`Field`**: 0-based **column index within the filtered range** (left column = 0).
  - **`Operator`**: a **`FilterOperator2` long (see [FilterOperator2](https://api.libreoffice.org/docs/idl/ref/namespacecom_1_1sun_1_1star_1_1sheet_1_1FilterOperator2.html)).
  - **`Connection`**: **`FilterConnection.AND`** or **`OR`** vs the previous condition (the first condition still uses a connection value; use **AND**).
  - **`IsNumeric`**, **`NumericValue`**, **`StringValue`**: value payload as appropriate for the operator.
- Descriptor **`ContainsHeader`**: when `true`, the **first row** of `range` is treated as headers (not filtered as a data row).

Wildcards (`*`, `?`) in string conditions follow Calc’s usual rules when **`UseRegularExpressions`** / case options are set on the descriptor; the WriterAgent tools currently expose **`has_header`** only—extend the implementation if you need those properties explicitly.

---

## 3. Criteria JSON shape (`sheet_apply_filter`)

Each element of **`criteria`** is an object:

| Property | Required | Description |
|----------|----------|-------------|
| `field` | yes | 0-based column index within `range`. |
| `operator` | yes | `FilterOperator2` name (e.g. `EQUAL`, `CONTAINS`, `BEGINS_WITH`, `GREATER`, `EMPTY`, `TOP_VALUES`). |
| `value` | usually | Filter value as string. Omit for `EMPTY` / `NOT_EMPTY`. For `TOP_VALUES` / `TOP_PERCENT` / `BOTTOM_*`, pass a numeric string. |
| `is_numeric` | no | If `true`, `value` is interpreted as a number (`NumericValue`). |
| `connection` | no | `AND` or `OR` vs the **previous** row (meaningful from the second criterion onward). |

### AND and OR (`connection`)

**Does UNO support AND and OR?** Yes. Each `TableFilterField2` after the first carries a **`Connection`** (`FilterConnection.AND` or `FilterConnection.OR`) that specifies how **this** row combines with the **immediately previous** row. That is the full Standard Filter / AutoFilter boolean model exposed to UNO—there is no separate “expression tree” API for sheet filters.

**How WriterAgent maps JSON:** On the **first** criterion, any `connection` value is **ignored**; the implementation always sets AND (LibreOffice still expects a connection on every struct). From the **second** criterion onward, omitting `connection` defaults to **AND**. Values are case-insensitive (`"and"` / `"or"` are fine).

**How conditions combine:** Criteria form a **single linear chain**, combined **left to right** (same as **Data → Standard Filter** in Calc). So three rows with connections `c2`, `c3` mean:

`((condition1) c2 condition2) c3 condition3`

Examples:

- **Two tests, both required (AND):** column 0 equals `X` **and** column 1 greater than 100 — second object has no `connection` or `"connection": "AND"`:
  `[{"field": 0, "operator": "EQUAL", "value": "X"}, {"field": 1, "operator": "GREATER", "value": "100", "is_numeric": true}]`
- **Either condition (OR):** column **B** (`field` 1) contains `east` **or** column **D** (`field` 3) contains `west` — second object uses `"connection": "OR"`:
  `[{"field": 1, "operator": "CONTAINS", "value": "east"}, {"field": 3, "operator": "CONTAINS", "value": "west", "connection": "OR"}]`
- **Mixed:** `A AND B OR C` is `((A AND B) OR C)` — list `A`, then `B` with default or explicit AND, then `C` with `"connection": "OR"`.

**Expressivity:** The filter is **not** a general boolean formula with arbitrary parentheses (e.g. `(A OR B) AND (C OR D)` is not necessarily the same as any single left-associative chain of four OR/AND links). If the needed logic does not match a linear chain, use **helper columns**, **multiple filter steps**, or **different tools**—not something missing from the `connection` field itself.

### `sheet_get_filter` and `connection`

`sheet_get_filter` reports `connection` from the `FilterConnection` enum's value (`"AND"` or `"OR"`). An OR chain reads back as `"OR"`, which `tests/calc/test_sheet_filter_uno.py` pins. The first criterion's `connection` value is meaningless.

---

Further single-condition examples:

- Text contains `east` in column **B** of range `A1:D10` (header row):  
  `criteria`: `[{"field": 1, "operator": "CONTAINS", "value": "east"}]`, `has_header`: `true`.
- Numeric greater than 100 in column **C**:  
  `{"field": 2, "operator": "GREATER", "value": "100", "is_numeric": true}`.

---

## 4. Related files

Future scope, pass-through ideas, and out-of-scope workflows are in **§5** below.

| File | Purpose |
|------|---------|
| [`plugin/calc/sheet_filter_criteria.py`](../../plugin/calc/sheet_filter_criteria.py) | `FilterOperator2` labels + JSON → `TableFilterField2` field tuple parsing (covered by sheet-filter UNO tests in [`tests/calc/test_sheet_filter_uno.py`](../../tests/calc/test_sheet_filter_uno.py), e.g. `test_calc_sheet_filter_apply_get_clear`). |
| [`plugin/calc/sheet_filter.py`](../../plugin/calc/sheet_filter.py) | Tools + UNO helpers. |
| [`plugin/calc/bridge.py`](../../plugin/calc/bridge.py) | Range resolution. |

---

## 5. Future development and roadmap

Audience: maintainers of WriterAgent’s Calc **standard filter** tools (`sheet_apply_filter`, `sheet_get_filter`, `sheet_clear_filter`). This is **not** a product roadmap for end users; it records **intentional scope**, **UNO facts**, and **candidate extensions** with risk notes.

### 5.1 Design constraint (current)

**We mirror UNO’s Standard Filter model only.** The implementation maps JSON to:

- `com.sun.star.sheet.XSheetFilterable` + `createFilterDescriptor` / `filter`
- `com.sun.star.sheet.XSheetFilterDescriptor2` (`setFilterFields2` / `getFilterFields2`)
- `com.sun.star.sheet.TableFilterField2` (field index, `FilterOperator2`, `FilterConnection`, numeric/string payload)
- Descriptor property `ContainsHeader` via `XPropertySet` on the filter descriptor

We **do not** add a second semantic layer (e.g. arbitrary boolean AST, SQL-like `WHERE`, or automatic helper-column synthesis) inside the extension. That keeps behavior aligned with **Data → Standard Filter** in Calc and reduces divergence bugs between what the UI would do and what the tool does.

For **linear AND/OR** semantics and expressivity limits, see **§3** above. Anything that cannot be expressed as a linear chain is out of scope unless we add **non-UNO** workflows (see **§5.4**).

### 5.2 UNO surface already covered

Implementation split: criteria parsing + operator labels in [`plugin/calc/sheet_filter_criteria.py`](../../plugin/calc/sheet_filter_criteria.py); UNO wiring in [`plugin/calc/sheet_filter.py`](../../plugin/calc/sheet_filter.py).

| Area | Status |
|------|--------|
| `TableFilterField2.Field` | Mapped as JSON `field` (0-based within range). |
| `FilterOperator2` | Mapped by name via [`sheet_filter_criteria.py`](../../plugin/calc/sheet_filter_criteria.py); unknown names raise `ToolExecutionError` (`INVALID_PARAM`) (`resolve_filter_operator_code`). |
| `FilterConnection` (AND/OR) | Mapped as JSON `connection` from the **second** criterion onward; first row always AND (ignored in JSON, matches LO convention). |
| `IsNumeric` / `NumericValue` / `StringValue` | Via `is_numeric` + `value` heuristics and operator classes (e.g. TOP_*, EMPTY). |
| `ContainsHeader` | `has_header` on apply/clear. |
| Round-trip for debugging | `sheet_get_filter` reads `getFilterFields2` and maps back to JSON-shaped dicts. |

### 5.3 UNO descriptor features not exposed (pass-through candidates)

The filter descriptor implements additional properties (exact set varies slightly by LO version). These are **candidates for future pass-through** parameters on `sheet_apply_filter` / `sheet_get_filter` because they do not change the boolean model—only string matching and output behavior.

**Typical examples** (verify against your target LO IDL / `SheetFilterDescriptor` service):

- **`UseRegularExpressions`** — treat `*` / `?` (and regex if LO interprets as regex) in string comparisons.
- **`IsCaseSensitive`** — case-sensitive string matches.
- **`CopyOutputData`**, **`OutputPosition`**, **`SaveOutputPosition`** — copy filtered rows to another range instead of hiding rows (different UX; test carefully with `filter()` semantics).

**Implementation sketch when needed:**

1. After `createFilterDescriptor`, keep existing `XPropertySet` query on `fd`.
2. Add optional tool kwargs with defaults matching current behavior (e.g. regex off if unset).
3. Extend `sheet_get_filter` to return these when readable.
4. Add UNO tests that set each flag and assert via `getPropertyValue` or visible behavior.

**Risk:** Some properties interact with operators (e.g. regex + `CONTAINS`). Prefer **one property at a time** behind kwargs with integration tests.

### 5.4 Higher-level features (explicitly not UNO — higher risk)

These would be **new product behavior**, not UNO mapping. Treat as separate proposals; each needs its own design and test plan.

#### Helper-column or “effective filter” workflows

**Problem:** Linear AND/OR chains cannot express every boolean formula (e.g. `(A ∨ B) ∧ (C ∨ D)` may not equal any single chain of four links).

**Possible approach:** A **separate** tool (or orchestration in the agent) that writes a temporary column with `=IF(…)` or similar, filters on that column, then optionally deletes the column. **Not** a small extension to `criteria[]`—it’s a different feature with formula locale, sheet churn, and undo expectations.

#### Multi-pass filtering

Apply filter, user/agent edits, apply another filter. Scripting that reliably is **stateful** (active filter on range, sheet cursor). Prefer documenting patterns for the LLM over adding opaque “pipelines” in-process unless there is a clear UX need.

#### Query / advanced filter from named ranges / database range

LibreOffice also supports **Advanced Filter** / database-oriented APIs (`com.sun.star.sheet.DatabaseRange`, query descriptors). That is a **different UNO surface** than `XSheetFilterable` on a cell range. If we ever need it, add **new tools** rather than overloading `sheet_apply_filter`.

### 5.5 Engineering checklist for any change

1. **IDL first:** Confirm property names and types on the LO version you ship against (`SheetFilterDescriptor`, `TableFilterField2`).
2. **JSON schema:** Extend `parameters` on the tool class so models get accurate enums/descriptions.
3. **Docs:** Update the contract sections in this document (**§§1–4**).
4. **Tests:** Unit tests for pure parsing (`parse_sheet_filter_criterion`, operator resolution); UNO tests for apply/get/clear and any new descriptor field.
5. **Failure modes:** Missing `XSheetFilterDescriptor2` on old builds is already a hard error—keep messages actionable.

---

## 6. References

- [SheetFilterDescriptor](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1sheet_1_1SheetFilterDescriptor.html)
- [TableFilterField2](https://api.libreoffice.org/docs/idl/ref/structcom_1_1sun_1_1star_1_1sheet_1_1TableFilterField2.html)
- [XSheetFilterable](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XSheetFilterable.html)
- DevGuide: [Spreadsheet Documents — Filtering](https://wiki.documentfoundation.org/Documentation/DevGuide/Spreadsheet_Documents#Filtering)

## Open

- `[fidelity S few]` Expose the filter descriptor's regex, case-sensitivity and copy-output properties as optional `sheet_apply_filter` parameters. (§ 5.3 UNO descriptor features not exposed)
- `[idea M few]` Helper-column "effective filter" workflow for boolean logic a linear AND/OR chain cannot express. (§ 5.4 Higher-level features)
- `[feature M few]` New tools for Calc Advanced Filter and database-range queries, kept separate from `sheet_apply_filter`. (§ 5.4 Higher-level features)
