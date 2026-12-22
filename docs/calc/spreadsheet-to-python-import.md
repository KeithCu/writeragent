# Converting spreadsheet formulas to `=PY()`

Back to [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md).

**WriterAgent → Convert Sheet to Python…** rewrites the formulas of an open Calc or Excel sheet as `=PY()` cells that give the same values. This is the one document about it: how to use it, how it works, what stays a Calc formula and why, the `calc.*` helpers it writes, how well it does on real workbooks, and what is left.

Close neighbours with their own documents:

- [What shape the data has inside `=PY()`](py-data-shapes.md)
- [Microsoft's Python in Excel, `xl()` and the converter for those files](../scripting/ms-py-compatibility.md)
- [A workbook's own VBA functions](vba-functions-to-python-plan.md) (a plan)

**Status (December 2026):** works and is in the WriterAgent extension. LibrePy and the Collabora compute bundle do not have it. On 188 public workbooks, 98.2% of the 61,168 converted cells match Calc, and the others get their Calc formula back. See [Results](#results) and [What is still worth doing](#what-is-still-worth-doing).

## Contents

1. [Using it](#using-it)
2. [What converts and what stays](#what-converts-and-what-stays)
3. [How it works](#how-it-works)
4. [How values are kept the same as in Calc](#how-values-are-kept-the-same-as-in-calc)
5. [The `calc.*` helpers](#the-calc-helpers)
6. [The document settings block](#the-document-settings-block)
7. [`TEXT()` number formats](#text-number-formats)
8. [Results](#results)
9. [What is still worth doing](#what-is-still-worth-doing)
10. [Notes for whoever changes it](#notes-for-whoever-changes-it)
11. [Open](#open)

## Using it

Open the workbook in Calc and choose **WriterAgent → Convert Sheet to Python…** (also in the chat panel's menu). It is a menu command, not a chat tool.

| Option | Default | Meaning |
| --- | --- | --- |
| Scope | Active sheet | Or the selected range. There is no "all sheets" |
| Output mode | New sheet | A new sheet `PythonImport` (then `PythonImport 2`, …) beside the original. "In-place replacement" writes over the sheet |
| Preserve number formats | on | Copies the number format of constants to the new sheet |
| Verify recalc | on | Compares every converted cell with Calc's value and puts the Calc formula back where they differ |
| Vectorize columns when safe | on | Lets a filled-down column of one simple formula share one piece of code |

A message box then gives the counts and, when verify put formulas back, the first of them. It does not list the cells that stayed Calc formulas or say why. The report has that, but nothing shows it yet.

**Limits of the new sheet.** Only values, formulas and the number formats of constants go across. A formula cell loses its format, so a date shows as `46378` and `50.00%` as `0.5`. Colors, column widths, pivot tables and names defined on the original sheet are not copied either. Converting in place keeps them all.

**Links to missing files.** Calc shows the last value it stored for a link to another file. The converter writes every formula again, also the ones it leaves alone, and a link whose file is missing then shows an error. This happens in place too.

## What converts and what stays

| Before | After |
| --- | --- |
| `=SUM(B2:B9)` | `=PY("calc.sum_(data)";B2:B9)` |
| `=ROUND(B2*C2;2)` | `=PY("calc.round_(data[0] * data[1], 2)";B2;C2)` |
| `=SUMIF(A2:A9;"East";B2:B9)` | `=PY("calc.sumif(data[0], 'East', data[1])";A2:A9;B2:B9)` |
| `=IFERROR(B2/C2;0)` | `=PY("calc.iferror(lambda: data[0] / data[1], 0)";B2;C2)` |
| `=TEXT(B2;"0.00")` | `=PY("calc.fmt(data, '0.00')";B2)` |

A long formula is laid out over several lines, one `IF` branch to a line:

```calc
=IF(B2>1000;"High tier customer";IF(B2>500;"Middle tier customer";IF(B2>100;"Low tier customer";"No tier")))
```

```python
(
    'High tier customer' if data > 1000
    else 'Middle tier customer' if data > 500
    else 'Low tier customer' if data > 100
    else 'No tier'
)
```

Every range the formula reads is an argument of `=PY()`, so Calc still knows what depends on what and recalculates in the right order. The code never looks a cell up by itself. This is the difference from Excel's `xl("A1:B10")`, where the reference is inside the code.

Constants, text and existing `=PY()` cells are kept. A formula with no function call, such as `=A1*2` or `=B3`, stays a Calc formula on purpose: Python would add nothing.

About 420 functions convert: arithmetic, logic, lookups, dates, text, statistics, finance, database, complex numbers, base conversion and the newer array functions. The exact list is `FUNCTION_EMITTERS` and `_EXCEL_2010_NAMES` in [`translate.py`](../../plugin/calc/spreadsheet_import/translate.py).

### Formulas that stay native

These keep their Calc formula. In the first group that is a choice, because a Python version could be wrong later even when it is right today.

| Formula | Why |
| --- | --- |
| `ISTEXT` or `ISLOGICAL` of one cell, `=ISBLANK(A1)` alone, a named single cell tested for blank, more than three `ISBLANK` tests of single cells in one formula | One empty cell reaches `=PY()` as `0` |
| `IFERROR(A1;…)`, `IFNA(A1;…)`, `ISERROR(A1)`, `ISERR(A1)`, `ISNA(A1)` | An error in `A1` stops `=PY()` before the code runs. `IFERROR(A1/B1;0)` converts, and catches the errors its own calculation makes |
| `SUBTOTAL`, and `AGGREGATE` with options other than 4 and 6 | They skip filtered rows and other subtotals, which `=PY()` cannot see |
| Text written straight into `SUM`, `PRODUCT`, `MAXA` and similar; `COUNT` of a calculated range | Calc's rules there differ from those for cells |
| Array formulas `{=…}` | Not translated. They are copied as array formulas |
| `INDIRECT`, `OFFSET`, `CELL`, `INFO`, `SHEET`, `ISFORMULA`, `GETPIVOTDATA`, `MULTIPLE.OPERATIONS`, `STYLE`, `HYPERLINK`, `DDE`, `WEBSERVICE` | They need the document or the network |
| References to another file, `#REF!` in the formula, a range operator such as intersection | Left as they are |
| A formula beside an Excel table that reads the table's row, and items such as `[[#Headers];[Price]]` | The cell would not follow the table when rows move. Inside the table, `Sales[[#This Row];[Price]]` becomes the cell it means |
| Code longer than 1,023 characters | LibreOffice's limit for one piece of text in a formula |
| Circular references, `=PROMPT()` | Left as they are |
| Functions with no translation yet | See [the helper backlog](#functions-with-no-translation) |

## How it works

The code is in [`plugin/calc/spreadsheet_import/`](../../plugin/calc/spreadsheet_import/). `pipeline.py` runs the steps in this order:

1. **Read** (`ingest.py`, `graph.py`): values and formulas of the used area in two bulk reads. Each cell gets a type, and circular references are found. The search settings, named ranges and tables of the document are read too.
2. **Translate** (`table_refs.py`, `preprocess.py`, `translate.py`): table references become cells, the formula is parsed, and the tree becomes one Python expression plus the ranges it reads. Formulas arrive in Calc's API grammar, so functions are looked up by those names (`ZGZ` is `RRI`, and `DURATION` is `PDURATION`).
3. **Share columns** (`vectorize.py`): a filled-down column that applies the same element-by-element math to one numeric cell per row passes the whole column.
4. **Write** (`emit.py`, `pretty.py`, `range_clip.py`, `preserve.py`): the code is laid out, whole-column references are cut to the used area, and the sheet is written.
5. **Verify** (`verify.py`): Calc recalculates everything. A converted cell must match within 1e-13 of its size, or 1e-9; text must be equal. A cell that does not match gets its Calc formula back, and the rest is checked again, until nothing changes.

Verify has two blind spots. It sees today's inputs only, which is why the first group above stays native. And it does not tell one error value from another. Formulas that change by themselves (`NOW`, `RAND`) rarely match, so they normally stay native. Excel's trim references (`A1:.A10`) convert, but Calc shows `#NAME?` for them, so verify always puts them back; turn verify off to keep them.

The report gives each cell that stayed native a reason: `UNSUPPORTED_FUNCTION`, `UNSUPPORTED_ARITY`, `PARSE_ERROR`, `CODE_TOO_LONG`, `PROMPT`, `ARRAY_FORMULA`, `CIRCULAR_REF`, `EMIT_ERROR` or `VERIFY_MISMATCH`.

## How values are kept the same as in Calc

- **Empty cells.** One empty cell arrives as `0`; an empty cell in a range arrives as `None`, or as NaN in a numeric range of 100 cells or more. So a formula that compares a cell with `""`, joins it with `&`, or looks it up passes it as the one-cell range `A2:A2`, which arrives empty. `ISBLANK` of a cell inside a larger formula is passed as Calc's own `ISBLANK(A2)`.
- **Comparing.** `calc.compare` follows Calc: an empty cell equals both `0` and `""`, text compares without case (unless the document says otherwise), and any number is less than any text.
- **Arithmetic with text and ranges.** A cell that holds text is read as a number, as Calc does (`calc.num`). A range in arithmetic goes through `calc.arith_cells`: empty is 0, text is `#VALUE!`, an error stays that error.
- **Logic.** `calc.and_` and `calc.or_` skip text and empty cells in ranges. TRUE counts as 1 in arithmetic.
- **Errors.** A calculation that fails gives Calc's error for it, and `calc.iferror`, `calc.ifna` and `calc.iserror` catch those inside the formula.
- **One value from a range.** Where a function takes one value and gets a column, Calc reads the cell on the formula's own row. The one-value functions and lookups do the same, for named columns too.
- **Left-out arguments.** `SUM(A1:A3;)` reads the missing one as 0, in the functions where Calc does.
- **Search settings.** Wildcards, regular expressions and whole-cell matching follow the document. A setting other than Calc's default is written into the formula as `calc.searching(…)`.
- **Known gap.** A cell whose formula returns `""` arrives as empty, so in range arithmetic it gives 0 where Calc gives `#VALUE!`.

## The `calc.*` helpers

Where plain Python would give a different answer from Calc, the code calls a helper: `calc.sumif`, `calc.xlookup`, `calc.networkdays`. There are 370, in `plugin/scripting/venv/calc_functions_*.py`, and any `=PY()` cell or script in WriterAgent can use them. `calc` is there without an import, like `np` and `pd`.

Some have no Calc function of their own and are useful in hand-written code:

| Helper | Use |
| --- | --- |
| `calc.numbers(r)` | The numbers of a range without blanks and text, ready for `np.mean` and the like |
| `calc.matches(value, ">10")`, `calc.mask(range, "ab*")` | Calc's criteria text as a test or a True/False array |
| `calc.todate(serial)`, `calc.toserial(date)` | Calc's date numbers to Python dates and back |

LibrePy leaves the helpers out for now ([why](../scripting/librepy-split.md#calc-parity-xl-helpers-deferred-from-librepy)), and so does the Collabora compute bundle, so converted sheets need WriterAgent.

### Microsoft `xl()` and WriterAgent `calc.*`

They do different jobs. Microsoft's `xl("A1:C10", headers=True)` brings cells into Python, usually as a DataFrame. WriterAgent does that with the arguments of `=PY()`. `calc.*` does the calculation the way a spreadsheet function would; Microsoft has nothing like it, because in Excel `SUMIF` stays in an Excel formula. For files that use `xl()`, see [ms-py-compatibility.md](../scripting/ms-py-compatibility.md).

## The document settings block

`=PY()` code runs in another process, or on a server with no office, so a helper cannot ask Calc for the document's settings. The office reads them once per document and sends them with each call. Recalculation makes no UNO calls for them. They are taken not to change while the document is open; **Reset Python Session** reads them again.

- **Reading:** [`plugin/calc/python/doc_settings.py`](../../plugin/calc/python/doc_settings.py), kept in the document's `WorkbookState`, normally filled when the document opens.
- **Sending:** the field `calc_settings` of `SandboxRequest`. The compute service takes the same field in its request; Collabora does not send it yet.
- **Using:** [`plugin/scripting/venv/doc_settings.py`](../../plugin/scripting/venv/doc_settings.py), `doc_settings()`, standard library only.

It is a plain dict. Every key may be missing, and then the helpers use Calc's default for en-US.

| Keys | From | Used by |
| --- | --- | --- |
| `null_date` | the document's `NullDate` | all date helpers |
| `search` (`w`, `r` or `p`, then `x` for part of a cell), `ignore_case` | the document's Calculate options | criteria and lookups; `=` and `<>` on text |
| `calc_as_shown` | the same | nothing yet |
| `locale`, separators, `am`, `pm`, `general`, `true_word`, `false_word`, quarters, months, days, `week_start`, `week_min_days`, `calendar`, `format_currency`, `format_currency_code` | the office's locale setting, through `LocaleData` | `TEXT()` |
| `date_order`, `currency` | the same | nothing yet: meant for `DATEVALUE` and `VALUE` |

With no block, text compares without case, as in Excel. A new Calc document is case sensitive, and the block says so.

## `TEXT()` number formats

`calc.fmt` formats a value the way Calc's `TEXT()` does, with a Python port of LibreOffice's number formatter in [`number_format.py`](../../plugin/scripting/venv/number_format.py). Its names and comments point to the C++ it follows (`zforscan.cxx`, `zformat.cxx`, `ScInterpreter::ScText`).

- **Covered:** number, percent, currency, scientific, fraction, date, time and text codes; up to four sections with conditions; `[H]`; `General`; `[$€-407]` symbols; and the month cases of Slavic languages. Colors are read and ignored.
- **Locale:** names and separators come from the settings block, which follows the office's locale setting, as Calc's formatter does. In another locale a code may be English or local (`YYYY-MM-DD`, `JJJJ-MM-TT`), and the port chooses as Calc does.
- **Not covered:** other numerals and spelled-out numbers (`[NatNum1]`), other calendars and eras, and names in a language other than en-US and the office's own. A formula with such a code stays native; in hand-written code `calc.fmt` gives `#VALUE!`.
- **When it changes:** compare it with a live Calc, with values and codes in two columns, `=TEXT(A1;B1)` in a third, and `format_value` on the same pairs. The port was checked this way with 46,000 pairs in en-US and 5,900 in each of 15 other locales.

## Results

Measured on December 21, 2026 in LibreOffice 26.8 on master plus pull requests 4772 to 4776. Each workbook was opened, every sheet converted, and every converted cell compared with Calc's value.

| Workbooks | Formulas with a function | Converted | Match Calc | Of those converted |
| :--- | ---: | ---: | ---: | ---: |
| 58 test workbooks | 12,749 | 9,747 | 9,650 | 99.0% |
| Five real financial models among them | 3,693 | 3,625 | 3,625 | 100% |
| 60 business workbooks (Enron) | 28,281 | 19,449 | 19,309 | 99.3% |
| 70 newer workbooks (GitHub) | 40,576 | 31,972 | 31,138 | 97.4% |

- The **58 test workbooks** are the ones the converter was fixed against: five financial models and the function test files of LibreOffice, Gnumeric, Apache POI, pycel and `formulas`.
- The **130 others** were picked afterwards to see how it does on files it had never met: spreadsheets from the public Enron e-mail release, and Excel files that each come from a different GitHub repository. Pull requests 4773 to 4775 fix most of what they showed.
- Another 69,576 formulas have no function call and stay native on purpose. They are not in the table.
- In 56 of the 122 fresh workbooks that have such formulas, every one converts and matches.

### What does not convert

17,436 formulas in the 130 fresh workbooks:

| Cause | Cells | Workbooks |
| :--- | ---: | ---: |
| Array formulas | 7,716 | 21 |
| Links to another file | 3,814 | 12 |
| `SUBTOTAL` | 1,457 | 3 |
| `#REF!` in the formula itself | 1,320 | 16 |
| The workbook's own VBA functions | 1,211 | 3 |
| `IFERROR`, `ISNA` or `ISERROR` of a plain reference | 647 | 3 |
| Excel's `@` operator, which Calc does not know | 359 | 1 |
| `OFFSET` | 189 | 4 |
| Table references that do not follow the row | 116 | 4 |
| `GETPIVOTDATA` | 113 | 3 |
| Code over 1,023 characters | 98 | 3 |
| Functions we could still add (`FORECAST.ETS.*`, `ROMAN`, `QUARTILE.EXC`, `CHISQ.TEST`) | 78 | 6 |
| Everything else | about 320 | |

### What converts but differs

974 cells in the 130 workbooks. Verify puts the Calc formula back in all of them.

| Cause | Cells | Workbooks |
| :--- | ---: | ---: |
| Names defined on the original sheet, and `INDEX` of an empty cell in a long range, both [fixable](#fix-these-first) | about 355 | 1 |
| `ISNUMBER` of a cell that holds an error | 314 | 1 |
| Errors in the inputs, where Calc and Python stop at different points | about 130 | several |
| `NOW`, random numbers and what depends on them | about 120 | several |
| Dates in a file that counts from 1904, an empty `VLOOKUP` result, others | about 55 | several |

### Speed

A converted cell takes 6 to 16 ms to recalculate, so a sheet with 7,000 of them takes about 25 seconds, where Calc needs almost none. The cost is one call to Python per cell. The converter can do little about it, and the faster `=PY()` engine is separate work.

## What is still worth doing

**Recommendation: stop adding functions, fix four things in the menu command, then make the code easier to read.** Coverage has reached the point where more of it helps very few workbooks. Of 17,436 formulas left in the fresh workbooks, 78 need a function we could add. Array formulas are the largest group, but most of the ones that could convert are in one workbook. The rest are links to missing files, broken references, VBA, or formulas that are better left to Calc.

The match rates above do not show the four problems below. They were found by running the menu command itself and using the sheet it makes.

### Fix these first

| | Problem | Seen in | Work |
| :--- | :--- | :--- | :--- |
| 1 | **The new sheet loses formats, names and pivot tables.** Dates show as `46378`, percentages as `0.5`, and colors and widths are gone. Formulas that use a name defined on the original sheet, or read its pivot table, show an error. A link to a missing file loses its stored value. | Every conversion to a new sheet with a date, percentage or currency result. One workbook has 532 wrong cells from missing names, three have about 120 from missing pivot tables, and one has 53 from a missing linked file | Small. Copy the original sheet, and write only the cells that convert. Copying alone fixed the four workbooks with missing names and pivot tables |
| 2 | **`$` is dropped from references.** `=SUM($A$1:$A$3)` becomes `…;A1:A3)`. The value is right, but copying the cell down then reads the wrong cells, without any error. | 13,213 of 61,168 converted cells, in 70 workbooks | Small. Keep the reference as it was written |
| 3 | **Looking up an empty cell in a range of 100 cells or more goes wrong.** `INDEX`, `VLOOKUP` and `XLOOKUP` give `#NUM!` where Calc gives 0 or nothing, and `IF(INDEX(…)<>0;…)` takes the wrong branch. Verify catches it only if the cell is empty on the day of conversion. | 531 cells in one workbook when it is converted in place. Any lookup table with a hole can hit it | Small. The helper gets NaN for the empty cell and should treat it as empty |
| 4 | **Nobody is told what stayed native.** The message box gives counts only. | Every conversion | Small. The report already has each cell and its reason; list them in the box or on a sheet |

### Worth it only if someone asks

| What | Would gain | Work |
| :--- | :--- | :--- |
| Array formulas that fill one cell | About 1,500 formulas, but 1,310 of them are in one workbook. In a quick trial, 1,174 of 2,287 gave Calc's value | Medium: no one-row reading inside them, a cell-by-cell `IF`, and `calc.mmult` and others must return arrays that can be calculated with |
| Array formulas that fill a range | 127 in the 130 workbooks; 30 worked in the trial | Large |
| `ISNUMBER` and similar of a cell that holds an error | 314 cells in one workbook. `=PY()` never runs when an argument is an error | Stay native: small. Convert: large |
| Dates in files that count from 1904 | 17 cells in one workbook | Small |

### Leave alone

Links to other files, `#REF!`, `SUBTOTAL`, `IFERROR` of a plain reference, `OFFSET`, `INDIRECT`, `GETPIVOTDATA`, and an AI model that guesses at the remaining formulas. Calc does these correctly now, and a Python version would be slower or could be wrong later. VBA functions have [their own plan](vba-functions-to-python-plan.md).

### Easier to read: pick from this list

The layout and extra parentheses are done. These would come next, best first. Shares are of the 61,168 converted cells.

| | Now | Could be | Cells | Work |
| :--- | :--- | :--- | ---: | :--- |
| A | `calc.round_(data[0] * data[1], 2)` | `price, qty = data` on the first line, then `calc.round_(price * qty, 2)`, with names from the column headers and `data[0]` kept where there is no clear header | 45% | Medium |
| B | `calc.compare(data[0], '=', 'Yes')` | `calc.eq(data[0], 'Yes')`, and `calc.is_empty(data[0])` for a test against `""` | 20% | Small |
| C | `calc.py_str(calc.py_str(calc.left(data[0], 3)) + calc.py_str('-')) + calc.py_str(data[1])` | `calc.concat(calc.left(data[0], 3), '-', data[1])` | 7% | Small |
| D | `np.mean(calc.numbers(data))`, `calc.max_or_zero(calc.numbers(data))` | `calc.average(data)`, `calc.max(data)` | 7% | Small, but it reverses the earlier choice to have no helpers for plain totals |
| E | `calc.logical(calc.and_(data[0] > 0, data[1] < 5))` | `data[0] > 0 and data[1] < 5` when each part is a plain test | 2% | Small |
| F | `0 if calc.iserror_raised(lambda: calc.iserror(x), 'iserror') else x` | `calc.iferror(lambda: x, 0)` | 1% | Small |
| G | `50 * 0.01`, `np.float64(2)` | `0.5`, `2` | 1% | Small |

A changes the most cells and helps the most. B, C, E, F and G together are about one pull request. The one-cell range `A2:A2` (20% of cells) looks odd but has to stay, since it is how an empty cell arrives as empty.

## Notes for whoever changes it

- **New helpers** go in the `calc_functions_*.py` file for their first letter and in its `__all__`. The files are split by letter on purpose. A change to a Calc rule needs a failing cell or a user's report ([`plugin/scripting/AGENTS.md`](../../plugin/scripting/AGENTS.md)).
- **Names** are lower case with underscores for dots (`networkdays_intl`). A Python keyword gets a trailing underscore (`and_`, `or_`). Inside the helper modules, a helper that shares a built-in's name hides it, so call `builtins.filter` or `builtins.complex` there.
- **Rules for blanks, text and errors** are shared in `calc_functions_util.py`. Use them, and name the `interpr*.cxx` function a rule comes from.
- **SciPy and numpy-financial** load on first use (`scipy_stats()`, `npf_result`), so `calc` works without them.
- **An emitter for a missing helper** converts and then fails in the cell. `test_calc_helper_name_and_arity_contracts` calls every emitter and checks each helper it names.
- **A renamed function needs no helper.** `_EXCEL_2010_NAMES` sends `STDEV.S` and similar names to the older function's emitter.
- **Ten Analysis add-in functions** (`_NATIVE_DOUBLE_ADDINS`, such as `ISEVEN_ADD` and `GCD_EXCEL2003`) stay native because they differ from the Calc function with the same short name.

Tests:

| Where | What |
| --- | --- |
| `tests/calc/test_spreadsheet_import_*.py` | One file per step, and `_translate` for the Python each formula becomes |
| `tests/calc/test_spreadsheet_import_*_uno.py` | Whole conversions in a running LibreOffice, including the five workbooks in `tests/fixtures/spreadsheet_import_corpus/` |
| `tests/scripting/test_calc_functions_*.py` | What the helpers return |
| `tests/scripting/test_number_format.py`, `tests/scripting/test_doc_settings.py`, `tests/calc/python/test_doc_settings_uno.py` | `TEXT()` and the settings block |

### Functions with no translation

These stay native. Almost none of them turned up in the 130 fresh workbooks, so wait for a workbook that needs one.

| Group | Functions |
| --- | --- |
| Statistics, simple with SciPy | `BETA.DIST`, `BETA.INV`, `CHISQ.DIST`, `CHISQ.INV`, `CHISQ.TEST`, `CONFIDENCE.T`, `F.DIST`, `F.INV`, `F.TEST`, `HYPGEOM.DIST`, `LOGNORM.DIST`, `NEGBINOM.DIST`, `T.DIST`, `T.DIST.RT`, `T.DIST.2T`, `T.INV`, `B`, `PERMUTATIONA`, `PHI`, `SKEWP` |
| Statistics with their own rules | `PERCENTILE.EXC`, `QUARTILE.EXC`, `PERCENTRANK.EXC`, `RANK.AVG`, `MODE.MULT` |
| Finance | `PRICE`, `YIELD`, `PRICEDISC`, `PRICEMAT`, `RECEIVED`, `TBILLEQ`, `TBILLPRICE`, `TBILLYIELD`, `ODDLYIELD`, `OPT_*` |
| Rounding | `CEILING.MATH`, `CEILING.PRECISE`, `FLOOR.MATH`, `FLOOR.PRECISE` |
| Dates | `DAYSINMONTH`, `DAYSINYEAR`, `ISLEAPYEAR`, `WEEKSINYEAR`, `WEEKS`, `MONTHS`, `YEARS`, `EASTERSUNDAY` |
| Text and others | `ROMAN`, `BAHTTEXT`, `ROT13`, `LENB` and the other byte functions, `CONVERT`, `FOURIER`, `COLOR`, `ERROR.TYPE` |

Not worth a helper at all:

- **Python does it better:** `LET`, `LAMBDA`, `GOALSEEK`, `GROUPBY`, `PIVOTBY`, and forecasting. The [Forecast domain](../scripting/numpy-domains.md) does that for scripts, so `FORECAST.ETS.*` would be much work for little.
- **Need the document or the network:** the functions in [the table above](#formulas-that-stay-native), and Excel's `STOCKHISTORY`, `IMAGE`, `TRANSLATE` and `COPILOT`.

## Open

- `[fidelity S many]` The new sheet loses the formats of formula cells, colors, widths and names defined on the original sheet; copy the sheet and write only the cells that convert, which also keeps the stored values of links to missing files. (§ Fix these first)
- `[fidelity S many]` `$` is dropped from references, so a converted cell cannot be copied down. (§ Fix these first)
- `[fidelity S few]` `INDEX`, `VLOOKUP` and `XLOOKUP` of an empty cell in a range of 100 cells or more give `#NUM!`. (§ Fix these first)
- `[feature S many]` Show which cells stayed native and why; the report has it. (§ Fix these first)
- `[feature M few]` Easier code: names instead of `data[0]`, shorter comparisons and joins. (§ Easier to read)
- `[feature M few]` Array formulas that fill one cell. (§ Worth it only if someone asks)
- `[feature S few]` An "all sheets" scope in the dialog.
- `[fidelity S few]` `VALUE`, `NUMBERVALUE` and `DATEVALUE` read text by the document's locale; the settings block already carries what they need.
