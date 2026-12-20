> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# A new result type: the consumer sweep

Adding a `StackVar`, a token type or a cell-result kind changes the meaning of every line that assumed "a formula cell that is not a value is a string or empty". Do the sweep once, in round 0, and put the table in the plan.

Grep these, at the base sha, and give every hit a row:

1. **Every `switch` on the stack type** in `sc/source/core/tool/interpr*.cxx` and what its `default:` does: `git grep -n 'case svString' -- engine/sc/source/core/tool/`. Each function with an `svString` case needs a decision for the new type. Key sites to check: `Compare`, `ScT`, `GetMatrix`, `JumpMatrix`, `ScAnd`/`ScOr`/`ScXor`, `PutMatrixValue`, `IterateParameters`, `IterateParametersIfs`, the `_MS` functions, `MATCH`, `XMATCH`, `FillEntry`, `XLOOKUP`, `GetDBParams`, `HYPERLINK`, `EXPAND`, `PERCENTOF`, `TYPE`, and all `SC_ADDINARG_*` cases of `ScExternal`.
2. **Every fallback from "not a value" to a string**: `IsValue()` followed by `GetString()`, and `hasString()` / `hasNumeric()` on a formula cell, under `sc/source/core`. Key sites: `ScInterpreter::IsString`, `ScValue`, `ScMatValue`, `GetCellString`, `GetStringForFormula`, `AppendTextOfCell`, `FillMatrixHandler`, `ToMatrixHandler`, `ResolveStaticReference`, `ScDBQueryDataIterator` (`DGET`), `ScRangeToSequence` (`lcl_HasErrors`, `FillMixedArray`), `ScColumn::HasStringData`, `CELL("TYPE")`, `CreateStringArr`, `CreateCellArr`, `SetSbxVariable`, `ScFunctionAccess::callFunction`.
3. **Every exporter and formatter**: ODS, XLSX (`SaveXml`), XLS (`WriteContents`), HTML, CSV, dBase, `ScCellFormat::GetString` (a number format with a text section), formula-to-value.
4. **Every iterator and aggregate that reads a cell as a value**: `ScValueIterator` (`bTextAsZero`: after `GetErrorOrValue` fails, its fallback returns 0.0, so an image in a range counts as 0 in `MINA`/`MAXA`/`AVERAGEA`/`STDEVA`/`VARA` and their population forms), and the single-reference `bTextAsZero && aCell.hasString()` sites (`ScMin`, `ScMax` and their twins), which skip an image because it has no string. For each, the row says what the function does with text and what it does with the new type, so range, single reference and direct argument agree. The same question applies to the query side: the sorted-range binary search in `queryiter.cxx` and the Top N autofilter in `table3.cxx` both read a non-string cell as a number.
5. **Every place that compares or copies a result without going through the interpreter**: the iteration convergence test in `formulacell.cxx` (a circular formula with an image result never converges), Paste Special "values only", formula-to-value, and the UNO cell type (`getType`, `getDataArray`, which must agree with each other).
6. **Every way the value travels**: a single reference, a range that becomes a matrix, a matrix formula's non-origin cells, a direct token from `VLOOKUP` or a `LAMBDA`, an external reference, a Basic argument, a UNO `getDataArray`, a threaded formula group.

Then:

- Write the code for every `handled` row in round 1, not as findings arrive.
- Write one table-driven test per way of travelling: each function on a reference, on a range, and on `VLOOKUP(1;A1:B1;2;0)` for the direct case. Each row carries its formula in the assertion message.
- Lifetime and threading code keys on the raw token, not on a predicate an error can mask. `ScFormulaResult::GetType()` answers `svError` whenever an error is set, so `IsImage()` is false for a result that still holds an image token.
- The commit message states the convention with its exceptions. The sentence a reviewer tests every site against has to be exactly true.
