> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# A new result type: the consumer sweep

New `StackVar`, token types, or cell-result kinds break code assuming "not a value means string or empty". Sweep once in round 0 and put the table in the plan.

Grep at the base SHA and give every hit a row:

1. **Stack-type `switch` statements** in `sc/source/core/tool/interpr*.cxx` and their `default:` branch: `git grep -n 'case svString' -- engine/sc/source/core/tool/`. Decide every `svString` function for the new type: `Compare`, `ScT`, `GetMatrix`, `JumpMatrix`, `ScAnd`/`ScOr`/`ScXor`, `PutMatrixValue`, `IterateParameters`, `IterateParametersIfs`, `_MS` functions, `MATCH`, `XMATCH`, `FillEntry`, `XLOOKUP`, `GetDBParams`, `HYPERLINK`, `EXPAND`, `PERCENTOF`, `TYPE`, and all `SC_ADDINARG_*` cases of `ScExternal`. If the existing `default:` or fallback is memory-safe and gives an error or an empty value, leave the function alone: list it as undecided, and do not add an arm or a test.
2. **"Not a value" → string fallbacks:** `IsValue()` + `GetString()`, and `hasString()` / `hasNumeric()` on formula cells in `sc/source/core`. Check `ScInterpreter::IsString`, `ScValue`, `ScMatValue`, `GetCellString`, `GetStringForFormula`, `AppendTextOfCell`, `FillMatrixHandler`, `ToMatrixHandler`, `ResolveStaticReference`, `ScDBQueryDataIterator` (`DGET`), `ScRangeToSequence` (`lcl_HasErrors`, `FillMixedArray`), `ScColumn::HasStringData`, `CELL("TYPE")`, `CreateStringArr`, `CreateCellArr`, `SetSbxVariable`, `ScFunctionAccess::callFunction`.
3. **Exporters and formatters:** ODS, XLSX (`SaveXml`), XLS (`WriteContents`), HTML, CSV, dBase, `ScCellFormat::GetString` (number formats with text section), formula-to-value.
4. **Value iterators and aggregates:** `ScValueIterator` (`bTextAsZero` falls back to `0.0` when `GetErrorOrValue` fails, counting an image as `0` in `MINA`/`MAXA`/`AVERAGEA`/`STDEVA`/`VARA` and population forms) vs. single-ref `bTextAsZero && aCell.hasString()` (`ScMin`, `ScMax`, twins), which skip images lacking a string; this difference is Calc's default and is left alone. Check queries reading non-strings as numbers: binary search in `queryiter.cxx` and Top N autofilter in `table3.cxx`.
5. **Non-interpreter compare/copy paths:** iteration convergence in `formulacell.cxx` (circular image formulas never converge), Paste Special "values only", formula-to-value, and UNO cell type (`getType` and `getDataArray` must agree).
6. **Value travel paths:** single ref, range-to-matrix, non-origin matrix formula cells, direct token (`VLOOKUP`, `LAMBDA`), external ref, Basic arg, UNO `getDataArray`, threaded formula group.

Then:

- Mark a site `deliberate`—no new arm and no test—when its `default:` or fallback is memory-safe and gives an error, an empty value, or `0` (what a `LAMBDA` (`svCallable`) value gets at the same site). Mark `handled` only the sites needed for intended behavior, a crash or assertion, or memory/thread safety, and implement those in round 1.
- Keep tests to the basic intended behavior of the new type (and any crash, assertion, or lifetime/threading guard), not every consumer and every travel path.
- Key lifetime/threading logic on the raw token, not error-masked predicates: `ScFormulaResult::GetType()` returns `svError` when an error is set, so `IsImage()` is false even when holding an image token.
- State the convention with its exceptions in the commit message—reviewers test every site against that sentence.
