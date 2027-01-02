# Converting spreadsheet formulas to `=PY()`

Back to [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md).

**WriterAgent → Convert Sheet to Python…** (or **LibrePy → Convert Sheet to Python…**) rewrites the formulas of an open Calc or Excel sheet as `=PY()` cells that give the same values. This is the one document about it: how to use it, how it works, what stays a Calc formula and why, the `calc.*` helpers it writes, how well it does on real workbooks, and what is left.

Close neighbours with their own documents:

- [What shape the data has inside `=PY()`](py-data-shapes.md)
- [Microsoft's Python in Excel, `xl()` and the converter for those files](../scripting/ms-py-compatibility.md)
- [A workbook's own VBA functions to Python](vba-functions-to-python.md)

**Status (December 2026):** works and is in WriterAgent and LibrePy. The Collabora compute bundle does not have it. On 188 public workbooks, 98.3% of the 61,266 converted cells match Calc, and with **Verify recalc** on (the default) the others get their Calc formula back. See [Results](#results) and [What is still worth doing](#what-is-still-worth-doing).

## Contents

1. [Using it](#using-it)
2. [What converts and what stays](#what-converts-and-what-stays)
3. [Readable code](#readable-code)
4. [How it works](#how-it-works)
5. [How values are kept the same as in Calc](#how-values-are-kept-the-same-as-in-calc)
6. [The `calc.*` helpers](#the-calc-helpers)
7. [The document settings block](#the-document-settings-block)
8. [`TEXT()` number formats](#text-number-formats)
9. [Results](#results)
10. [What is still worth doing](#what-is-still-worth-doing)
11. [Notes for whoever changes it](#notes-for-whoever-changes-it)
12. [Open](#open)

## Using it

Open the workbook in Calc and choose **WriterAgent → Convert Sheet to Python…** or **LibrePy → Convert Sheet to Python…** (also in the chat panel or Python sidebar menu). It converts the workbook of the window whose menu was used. It is a menu command, not a chat tool.

| Option | Default | Meaning |
| --- | --- | --- |
| Scope | Active sheet | Or the selected range: only its formulas convert, and a new sheet still holds the whole sheet. There is no "all sheets" |
| Output mode | New sheet | A copy of the sheet at the end of the workbook, `PythonImport` (then `PythonImport 2`, …), with the converted formulas in it. "In-place replacement" changes the sheet itself |
| Verify recalc | on | Compares every converted cell with Calc's value and puts the Calc formula back where they differ |
| Vectorize columns when safe | on | Lets a filled-down column of one simple formula share one piece of code |

A message box then gives the counts and lists the cells that stayed Calc formulas, with the reason:

```text
Converted 671 / 779 formula cells (86.1%)

These stayed Calc formulas:
J15, AO21:AO107 (88): ISNA is not converted here
20 formula(s) without a function, like =A1*2, stay as they are.
```

Long lists are cut. When verify put formulas back, those cells are in the list too, and the first one's two values are shown.

Only cells that convert are written. Formats, colors, widths, names, charts and pivot tables stay as they were. Any conversion is refused when the workbook is read-only (turn on Edit Mode first), and in-place conversion is refused when the sheet is protected and a cell to be written is locked.

A conversion is one undo step, and one that fails partway is rolled back.

The copy also holds the `=PY()` cells the sheet already had. If such a cell spills its result into the cells next to it, there are now two with the same code, and each updates its own spill. Copying a sheet by hand does the same. Two cases cannot pair a cell with its own result: an argument that is not a plain cell, range, or name, and a workbook with Precision as shown. With Precision as shown, two or more cells with the same code get no spill or plot. A cell with such an argument gets none when another cell with the same code has plain arguments, or when another such cell shows the same value. A plot cell then has a note that says why.

## What converts and what stays

| Before | After |
| --- | --- |
| `=SUM(B2:B9)` | `=PY("calc.sum_(data)";B2:B9)` |
| `=ROUND(B2*C2;2)` | `=PY("calc.round_(data[0] * data[1], 2)";B2;C2)` |
| `=SUMIF(A2:A9;"East";B2:B9)` | `=PY("calc.sumif(data[0], 'East', data[1])";A2:A9;B2:B9)` |
| `=IFERROR(B2/C2;0)` | `=PY("calc.iferror(lambda: data[0] / data[1], 0)";B2;C2)` |
| `=TEXT(B2;"0.00")` | `=PY("calc.fmt(data, '0.00')";B2)` |
| `=LEFT(A2;3)&"-"&B2` | `=PY("calc.join(calc.left(data[0], 3), '-', data[1])";A2:A2;B2:B2)` |
| `=IF(ISERROR(B2/C2);"";B2/C2)` | `=PY("calc.iferror(lambda: data[0] / data[1], '')";B2;C2)` |

Every range the formula reads is an argument of `=PY()`, so Calc still knows what depends on what and recalculates in the right order. A reference keeps its `$` signs, so a converted cell can be copied down like the original. There are two exceptions. `ROW`, `COLUMN`, `ROWS` and `COLUMNS` are written as a number (a filled-down column using such a number can share its code like one with the number typed in), and a column that shares one piece of code reads one range for all its rows. A whole column or row is cut to the used cells: `F:F` becomes `F$1:F$55`, and data added below row 55 later is not read. The code never looks a cell up by itself. This is the difference from Excel's `xl("A1:B10")`, where the reference is inside the code.

Constants, text and existing `=PY()` cells are kept. A formula with no function call, such as `=A1*2` or `=B3`, stays a Calc formula on purpose: Python would add nothing.

About 420 functions convert: arithmetic, logic, lookups, dates, text, statistics, finance, database, complex numbers, base conversion and the newer array functions. The exact list is `FUNCTION_EMITTERS` and `_EXCEL_2010_NAMES` in [`translate.py`](../../plugin/calc/spreadsheet_import/translate.py).

### Formulas that stay native

These keep their Calc formula. In the first group that is a choice, because a Python version could be wrong later even when it is right today.

| Formula | Why |
| --- | --- |
| `ISTEXT`, `ISNONTEXT` or `ISLOGICAL` of one cell, `=ISBLANK(A1)` alone, `COUNTBLANK` of a named range, a named single cell tested for blank or passed to `SWITCH` (except when the switched value is logical, as in `SWITCH(TRUE();RATE;…)`), more than three `ISBLANK` tests of single cells in one formula | One empty cell reaches `=PY()` as `0` |
| `IFERROR(A1;…)`, `IFNA(A1;…)`, `ISERROR(A1)`, `ISERR(A1)`, `ISNA(A1)` | An error in `A1` stops `=PY()` before the code runs. `IFERROR(A1/B1;0)` converts, and catches the errors its own calculation makes |
| `SUBTOTAL`, and `AGGREGATE` with options other than 4 and 6 | They skip filtered rows and other subtotals, which `=PY()` cannot see |
| Text written straight into `SUM`, `PRODUCT`, `MAXA` and similar; `COUNT` of a calculated range | Calc's rules there differ from those for cells |
| Array formulas `{=…}` | Not translated |
| `INDIRECT`, `OFFSET`, `CELL`, `INFO`, `SHEET`, `ISFORMULA`, `GETPIVOTDATA`, `MULTIPLE.OPERATIONS`, `STYLE`, `HYPERLINK`, `DDE`, `WEBSERVICE` | They need the document or the network |
| References to another file, `#REF!` in the formula, a range operator such as intersection | Left as they are |
| A formula beside an Excel table that reads the table's row, and items such as `[[#Headers];[Price]]` | The cell would not follow the table when rows move. Inside the table, `Sales[[#This Row];[Price]]` becomes the cell it means |
| A number too large for a double, such as `1E400` | Python reads it as infinity, which has no literal in `=PY()` code |
| Formulas whose generated code exceeds Python's 200-level bracket limit (for example, 200+ chained operators) | Python refuses to compile more than 200 nested parentheses |
| Circular references, `=PROMPT()` | Left as they are |
| Functions with no translation yet | See [the helper backlog](#functions-with-no-translation) |

## Readable code

The code is meant to be read and edited by a person, not only to give the right number. What the converter does for that:

| Calc | Plain translation | What is written |
| :--- | :--- | :--- |
| `=ROUND(B2*C2;2)` under the headers Price and Qty | `calc.round_(data[0] * data[1], 2)` | `price, qty = data` on the first line, then `calc.round_(price * qty, 2)` |
| `=IF(A2>0;1;0)` | `1 if data > 0 else 0` | an `if` / `else` block |
| `A2="Yes"` | `calc.compare(data[0], '=', 'Yes')` | `calc.eq(data[0], 'Yes')`, and `calc.is_empty(data[0])` for a test against `""` |
| `LEFT(A2;3)&"-"&B2` | a chain of `calc.py_str(…) + calc.py_str(…)` | `calc.join(calc.left(data[0], 3), '-', data[1])` |
| `AND(A2>0;B2<5)` | `calc.and_(data[0] > 0, data[1] < 5)` | `data[0] > 0 and data[1] < 5`, when each part is a plain test |
| `IF(ISERROR(x);0;x)` | a test of `x` and then `x` again | `calc.iferror(lambda: x, 0)` |
| `50%` | `50 * 0.01` | `0.5` |

Parentheses that are not needed are left out, and long tests and sums break one per line.

**Names for the inputs.** When a formula has two or more inputs with labels on the sheet, a first line unpacks `data` into those names. `=ROUND(+C16/(1-C20)+(C18+C19);4)-C16` becomes:

```python
index, fuel, comm, surcharges = data
calc.round_(index / (1 - fuel) + (comm + surcharges), 4) - index
```

At least half of the inputs need a clear label; an input without one keeps `data[i]`. Formulas with one input, columns that share one piece of code, and sheets converted in shared kernel mode keep `data` too. In the 188 sample workbooks, 26,450 converted cells have two or more inputs and code of their own. All inputs got a name in 60% of them, some in 20%, and none in the rest.

**Blocks for `IF`.** An `IF` or `IFS` that gives the cell its value is written as a standard `if`/`elif`/`else` block, and so is an `IF` directly in one of its branches. This is 43% of the converted cells.

```calc
=IF(B2>1000;"High tier customer";IF(B2>500;"Middle tier customer";"No tier"))
```

```python
if data > 1000:
	'High tier customer'
elif data > 500:
	'Middle tier customer'
else:
	'No tier'
```

`IFS` ends in `else:` with `calc.na()`, and a two-argument `IF` ends in `else:` with `False`. An `IF` inside a larger expression stays `x if test else y`.

**Tabs.** Each indent level is one tab, which makes a shorter formula than four spaces. The CodeMirror and Monaco **Edit Python in Cell** editors show a tab 4 columns wide and continue with tabs. The built-in fallback dialog cannot type one: to add a line inside a block there, paste a tab copied from another line, because Python refuses a block that mixes tabs and spaces. Calc's formula bar turns each tab into a single space on Enter; the code still runs the same.

**Long code.** Calc limits each string literal to 1,022 UTF-16 units, so longer code is written as joined literals (`"…"&"…"`). **Edit Python in Cell** shows it as one script.

**What has to stay.** The one-cell range `A2:A2` looks odd, but it is how an empty cell arrives as empty ([below](#how-values-are-kept-the-same-as-in-calc)).

## How it works

The code is in [`plugin/calc/spreadsheet_import/`](../../plugin/calc/spreadsheet_import/). `pipeline.py` runs the steps in this order:

1. **Read** (`ingest.py`, `graph.py`): values and formulas of the used area in two bulk reads. Each cell gets a type, and circular references are found. The search settings, named ranges and tables of the document are read too.
2. **Translate** (`table_refs.py`, `preprocess.py`, `translate.py`): table references become cells, the formula is parsed, and the tree becomes one Python expression plus the ranges it reads. Formulas arrive in Calc's API grammar, so functions are looked up by those names (`ZGZ` is `RRI`, and `DURATION` is `PDURATION`).
3. **Share columns** (`vectorize.py`): a filled-down column that applies the same element-by-element math to one numeric cell per row passes the whole column. A column whose shared code would pass Python's 200-level bracket limit keeps separate code in each cell.
4. **Name the inputs** (`input_names.py`): for non-vectorized formulas with two or more inputs, each named range or table column uses its own name, a cell or one-column/one-row range takes the header above it or the label at its left, and a multi-column, multi-row block takes `table` (or the other sheet's name). Every cell of a filled run shares the names of its first cell: inputs that move down take headers above, and inputs that move right take labels at the left. Each referenced sheet is read once from `A1` to its furthest named-able input (clipped to the used area) and skipped above 1,000,000 cells; shared kernel mode skips naming altogether so cell assignments cannot pollute workbook globals. This gate checks the mode at conversion time only, so a workbook converted with names should not later be run in shared kernel mode. A formula keeps `data[i]` when fewer than half of its inputs get a name or when a chosen name is already used in the code.
5. **Write** (`emit.py`, `pretty.py`, `range_clip.py`, `preserve.py`): the code is laid out (with the unpacking first line when inputs are named, and top-level `IF`/`IFS` as an `if`/`elif`/`else` block; `run_sheet_conversion(statements=False)` keeps one expression), whole-column references are cut to the used area, the sheet is copied unless it is converted in place, and the new formulas are written. On a copy, formulas, sheet-local names, conditional formats and validations are pointed back at the sheets the source uses.
6. **Verify** (`verify.py`): Calc recalculates everything. A converted cell must match within 1e-13 of its size, or 1e-9; text must be equal. A cell that does not match gets its Calc formula back, and the rest is checked again, until nothing changes.

Verify sees today's inputs only, which is why the first group above stays native. It compares the error value, so a cell whose `=PY()` error differs from Calc's gets its formula back. Formulas that change by themselves (`NOW`, `RAND`) rarely match, so they normally stay native. Excel's trim references (`A1:.A10`) convert, but Calc shows `#NAME?` for them, so verify always puts them back; turn verify off to keep them.

The report gives each cell that stayed native a reason: `UNSUPPORTED_FUNCTION`, `UNSUPPORTED_ARITY`, `PARSE_ERROR`, `PROMPT`, `ARRAY_FORMULA`, `CIRCULAR_REF`, `EMIT_ERROR` or `VERIFY_MISMATCH`.

## How values are kept the same as in Calc

- **Empty cells.** One empty cell arrives as `0`; an empty cell in a range arrives as `None`, or as NaN in a numeric range of 100 cells or more. So a formula that compares a cell with `""` (written `calc.is_empty(data)`), joins it with `&`, looks it up, or switches on it (`SWITCH` cell and case cells, except when the switched value is logical) passes it as the one-cell range `A2:A2`, which arrives empty; an error in a cell passed as `A2:A2` shows `Err:504` instead of its own error. `ISBLANK` of a cell inside a larger formula is passed as Calc's own `ISBLANK(A2)`. An empty cell that `INDEX`, `XLOOKUP`, `VLOOKUP`, `HLOOKUP` or `LOOKUP` finds is 0 in arithmetic and `""` as text; alone, the first two show 0 and the others an empty cell, as in Calc. In `MATCH`, an empty cell found by `VLOOKUP`, `HLOOKUP` or `LOOKUP` counts as 0 and one from `INDEX` or `XLOOKUP` stays empty. The same holds for the switched value of `SWITCH`. An empty case counts as 0 when the switched value is a number and as `""` when it is text.
- **Comparing.** `calc.eq`, `calc.ne`, `calc.lt`, `calc.le`, `calc.gt` and `calc.ge` are `calc.compare` under the name of the sign, following Calc: an empty cell equals both `0` and `""`, text compares without case (unless the document says otherwise), and any number is less than any text. They are written when a side is a range or holds text when the sheet is converted; two number cells keep the plain sign. Text that spells an error, such as `"#N/A"`, compares as text when it is quoted, joined or in a single cell, and in a comparison written with one of these helpers, an error in a compared side is the result of the `IF`, `IFS` or `NOT` that tests it. `SWITCH` uses `calc.switch`, where the switched value decides whether cases compare as text (always case-insensitive) or as numbers, and a case that fails is skipped unless the switched value is 0 or empty.
- **Joined text.** `&` and `CONCATENATE` are written as one `calc.join(…)`, which writes each part as Calc does and drops empty cells. For `&`, the leftmost error wins, so a computed part after another computed one is passed as a function.
- **Arithmetic with text and ranges.** A cell that holds text is read as a number, as Calc does (`calc.num`). A range in arithmetic goes through `calc.arith_cells`: empty is 0, text is `#VALUE!`, an error stays that error. A percent of anything is divided by 100, as Calc divides, and the exponent of `^` is written as a decimal number.
- **Logic.** `AND`/`OR` of plain tests are Python's `and`/`or`; anything else keeps `calc.and_`/`calc.or_`, because Python would stop before a later test's error, and those helpers skip text and empty cells in ranges. TRUE counts as 1 in arithmetic.
- **Errors.** A calculation that fails gives Calc's error for it, and `calc.iferror`, `calc.ifna` and `calc.iserror` catch those inside the formula. `IF(ISERROR(x);y;x)` is written `calc.iferror(lambda: x, y)`.
- **One value from a range.** Where a function takes one value and gets a column, Calc reads the cell on the formula's own row. The one-value functions and lookups do the same, for named columns too.
- **Left-out arguments.** `SUM(A1:A3;)` reads the missing one as 0, in the functions where Calc does.
- **Search settings.** Wildcards, regular expressions and whole-cell matching follow the document. A setting other than Calc's default is written into the formula as `calc.searching(…)`.
- **Known gap.** A cell whose formula returns `""` arrives as empty, so in range arithmetic it gives 0 where Calc gives `#VALUE!`.

## The `calc.*` helpers

Where plain Python would give a different answer from Calc, the code calls a helper: `calc.sumif`, `calc.xlookup`, `calc.networkdays`. There are 381, in `plugin/scripting/venv/calc_functions_*.py`, and any `=PY()` cell or script in WriterAgent or LibrePy can use them. `calc` is there without an import, like `np` and `pd`.

Some have no Calc function of their own and are useful in hand-written code:

| Helper | Use |
| --- | --- |
| `calc.numbers(r)` | The numbers of a range without blanks and text, ready for `np.mean` and the like |
| `calc.matches(value, ">10")`, `calc.mask(range, "ab*")` | Calc's criteria text as a test or a True/False array |
| `calc.todate(serial)`, `calc.toserial(date)` | Calc's date numbers to Python dates and back |
| `calc.is_empty(cell)` | True for an empty cell or `""` (pass the cell as `A2:A2`) |
| `calc.join(a, b, …)` | Join parts as text the way Calc's `&` does, with empty cells adding nothing (pass the cell as `A2:A2`) |

LibrePy ships the helpers too ([details](../scripting/librepy-split.md#calc-parity-helpers-and-spreadsheet-converters)); the Collabora compute bundle leaves them out, so converted sheets need WriterAgent or LibrePy.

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
| `null_date`, as `[year, month, day]` | the document's `NullDate` | all date helpers |
| `search` (`w`, `r` or `p`, then `x` for part of a cell), `ignore_case` | the document's Calculate options | criteria and lookups; `=` and `<>` on text |
| `calc_as_shown` | the same | nothing yet |
| `locale`, `decimal_sep`, `group_sep` and the other separators, `am`, `pm`, `general`, `true_word`, `false_word`, quarters, months, days, `week_start`, `week_min_days`, `calendar`, `format_currency`, `format_currency_code` | the office's locale setting, through `LocaleData` | `TEXT()` |
| `date_order`, `currency` | the same | nothing yet: meant for `DATEVALUE` and `VALUE` |

With no block, text compares without case, as in Excel. A new Calc document is case sensitive, and the block says so.

## `TEXT()` number formats

`calc.fmt` formats a value the way Calc's `TEXT()` does, with a Python port of LibreOffice's number formatter in [`number_format.py`](../../plugin/scripting/venv/number_format.py). Its names and comments point to the C++ it follows (`zforscan.cxx`, `zformat.cxx`, `ScInterpreter::ScText`).

- **Covered:** number, percent, currency, scientific, fraction, date, time and text codes; up to four sections with conditions; `[H]`; `General`; `[$€-407]` symbols; and the month cases of Slavic languages. Colors are read and ignored.
- **Locale:** names and separators come from the settings block, which follows the office's locale setting, as Calc's formatter does. In another locale a code may be English or local (`YYYY-MM-DD`, `JJJJ-MM-TT`), and the port chooses as Calc does.
- **Not covered:** other numerals and spelled-out numbers (`[NatNum1]`), other calendars and eras, and names in a language other than en-US and the office's own. A formula with such a code written in it stays native. A code read from a cell is not checked, and `calc.fmt` gives `#VALUE!` for it, as in hand-written code.
- **When it changes:** compare it with a live Calc, with values and codes in two columns, `=TEXT(A1;B1)` in a third, and `format_value` on the same pairs. The port was checked this way with 46,000 pairs in en-US and 5,900 in each of 15 other locales.

## Results

Measured in December 2026 with LibreOffice 26.8.3. Each workbook was opened, every sheet converted, and every converted cell compared with Calc's own value for it, which is taken as right.

| Workbooks | What they are |
| :--- | :--- |
| 58 test workbooks | The ones the converter was developed against: five real financial models, and the function test files of LibreOffice, Gnumeric, Apache POI, pycel and `formulas` |
| 60 business workbooks | From the public Enron e-mail release, 2000 to 2002, picked afterwards to see how it does on files it had never met |
| 70 newer workbooks | Excel files that each come from a different GitHub repository, picked afterwards too |

| Workbooks | Formulas with a function | Converted | Match Calc | Of those converted |
| :--- | ---: | ---: | ---: | ---: |
| 58 test workbooks | 12,749 | 9,747 | 9,650 | 99.0% |
| Five real financial models among them | 3,693 | 3,625 | 3,625 | 100% |
| 60 business workbooks (Enron) | 28,281 | 19,547 | 19,407 | 99.3% |
| 70 newer workbooks (GitHub) | 40,576 | 31,972 | 31,146 | 97.4% |

Another 69,576 formulas have no function call and stay native on purpose. They are not in the table.

### What does not convert

17,338 formulas in the 130 workbooks it had never met:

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
| Functions without a translation (`FORECAST.ETS.*`, `ROMAN`, `QUARTILE.EXC`, `CHISQ.TEST`) | 78 | 6 |
| Everything else | about 320 | |

### What converts but differs

966 cells in the 130 workbooks. Verify puts the Calc formula back in them.

| Cause | Cells | Workbooks |
| :--- | ---: | ---: |
| Two plain cells compared when one holds text (`=IF(A1<B1;…)`), which Calc orders and Python does not | about 175 | 1 |
| Names defined on the original sheet. Only the measuring script loses them; a real conversion keeps them | about 180 | 1 |
| `ISNUMBER` of a cell that holds an error | 314 | 1 |
| Errors in the inputs, where Calc and Python stop at different points | about 130 | several |
| `NOW`, random numbers and what depends on them | about 120 | several |
| Dates in a file that counts from 1904, and others | about 50 | several |

### Speed

A converted cell takes about 4 ms to recalculate, and most sheets lie between 2 and 11 ms. The largest one, with 7,045 converted cells, takes 27 seconds, where Calc needs almost none. The cost is one call to Python per cell, so the converter can do little about it.

## What is still worth doing

Coverage has reached the point where more functions help very few workbooks: of the 17,338 formulas left above, 78 need one that could be added. Most of the rest are links to missing files, broken references, VBA, or formulas that are better left to Calc. With more time, these are the things to consider:

| What | Would gain | Work |
| :--- | :--- | :--- |
| Compare two cells by Calc's rules when one holds text | About 175 cells in one workbook, and equal text in another case (`abc`, `ABC`) | Small: arithmetic already knows which cells hold text |
| Array formulas that fill one cell | About 1,500 formulas, but 1,310 of them are in one workbook. In a quick trial, 1,174 of 2,287 gave Calc's value | Medium: no one-row reading inside them, a cell-by-cell `IF`, and `calc.mmult` and others must return arrays that can be calculated with |
| Array formulas that fill a range | 127 in the 130 workbooks; 30 worked in the trial | Large |
| Shorter plain totals: `calc.average(data)` for `np.mean(calc.numbers(data))`, `calc.max(data)` for `calc.max_or_zero(calc.numbers(data))` | Easier to read in about 7% of the converted cells | Small, but it reverses the earlier choice to have no helpers for plain totals |
| `ISNUMBER` and similar of a cell that holds an error | 314 cells in one workbook. `=PY()` never runs when an argument is an error | Keep them native: small. Convert them: large |
| Dates in files that count from 1904 | 17 cells in one workbook | Small |
| Fewer calls to Python on large sheets, by sharing code over more kinds of filled-down columns | Speed, since the time goes into the number of calls | Not studied |

**Leave alone:** links to other files, `#REF!`, `SUBTOTAL`, `IFERROR` of a plain reference, `OFFSET`, `INDIRECT`, `GETPIVOTDATA`, and an AI model that guesses at the remaining formulas. Calc does these correctly now, and a Python version would be slower or could be wrong later. A workbook's own VBA functions have [their own converter](vba-functions-to-python.md).

## Notes for whoever changes it

- **New helpers** go in the `calc_functions_*.py` file for their first letter and in its `__all__`. The files are split by letter on purpose. A helper that is another spelling of an existing one sits beside it (`eq` … `ge` beside `compare` in `calc_functions_a_c.py`, since the letter files cannot import from it). A change to a Calc rule needs a failing cell or a user's report ([`plugin/scripting/AGENTS.md`](../../plugin/scripting/AGENTS.md)).
- **Names** are lower case with underscores for dots (`networkdays_intl`). A Python keyword gets a trailing underscore (`and_`, `or_`). Inside the helper modules, a helper that shares a built-in's name hides it, so call `builtins.filter` or `builtins.complex` there.
- **Rules for blanks, text and errors** are shared in `calc_functions_util.py`. Use them, and name the `interpr*.cxx` function a rule comes from.
- **SciPy and numpy-financial** load on first use (`scipy_stats()`, `npf_result`), so `calc` works without them.
- **An emitter for a missing helper** converts and then fails in the cell. `test_calc_helper_name_and_arity_contracts` calls every emitter and checks each helper it names.
- **A renamed function needs no helper.** `_EXCEL_2010_NAMES` sends `STDEV.S` and similar names to the older function's emitter.
- **Ten Analysis add-in functions** (`_NATIVE_DOUBLE_ADDINS`, such as `ISEVEN_ADD` and `GCD_EXCEL2003`) stay native because they differ from the Calc function with the same short name.
- **Taken names:** `free_name` in [`input_names.py`](../../plugin/calc/spreadsheet_import/input_names.py) owns the list of Python and `=PY()` names that generated identifiers must avoid (by appending `_`), shared by both the Calc formula converter and the VBA converter.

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

- `[fidelity S few]` Compare two plain cells by Calc's rules when one of them holds text. (§ What is still worth doing)
- `[feature M few]` Array formulas that fill one cell. (§ What is still worth doing)
- `[feature S few]` Shorter code for plain totals: `calc.average(data)`, `calc.max(data)`. (§ What is still worth doing)
- `[feature S few]` An "all sheets" scope in the dialog.
- `[fidelity S few]` `VALUE`, `NUMBERVALUE` and `DATEVALUE` read text by the document's locale; the settings block already carries what they need.
