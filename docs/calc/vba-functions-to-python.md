# VBA functions to Python for `=PY()`

Back to [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md).

Many Excel workbooks carry functions written in VBA and called from cells like built-in ones. **Convert VBA Functions to Python…** translates the ones that take values and return a value into readable Python, and makes the cells call that Python through `=PY()`. Functions it cannot translate stay as they are, and the user is told why.

```vba
Function Commission(sales)                    def commission(sales):
  If sales > 10000 Then                           sales = vba.number(sales)
    Commission = sales * 0.08                     if sales > 10000:
  Else                                                return sales * 0.08
    Commission = sales * 0.05                     else:
  End If                                              return sales * 0.05
End Function
```

The right side is what the translator writes. `=Commission(B2)` becomes `=PY("commission(data)"; B2)`. The [sheet converter](spreadsheet-to-python-import.md) does the same for Calc's own functions.

**Status (December 2026):** works and is in WriterAgent and LibrePy. It translates 58% of the public functions that only take values, and the functions behind 77% of the cells that call one in a large set of real workbooks. See [Results](#results) and [What could come next](#what-could-come-next).

## Contents

1. [Using it](#using-it)
2. [What converts and what stays](#what-converts-and-what-stays)
3. [How it works](#how-it-works)
4. [Generated Python](#generated-python)
5. [Where VBA and Python differ quietly](#where-vba-and-python-differ-quietly)
6. [Cells](#cells)
7. [How answers are checked](#how-answers-are-checked)
8. [Results](#results)
9. [Notes for whoever changes it](#notes-for-whoever-changes-it)
10. [What could come next](#what-could-come-next)
11. [Open](#open)

## Using it

Open the workbook and choose **WriterAgent → Convert VBA Functions to Python…** or **LibrePy → Convert VBA Functions to Python…** (also in the chat panel or Python sidebar menu). It says what would happen to each function, and changes the workbook only after **Convert**:

> VBA functions that can be converted: 2 of 4. Cells that would change: 226. Macros are off, so a cell that keeps calling a VBA function shows an error as soon as it recalculates.
>
> TaxBand can be converted. Cells that give the answer Excel saved: 214.
>
> NextMonth can be converted. Cells without an answer to compare with: 12.
>
> GetRate stays VBA. Line 8 uses cells or sheets that are not arguments (Worksheets). Cells that call it: 40.
>
> Bonus stays VBA. Sheet1.D7 gave 120.0 instead of 121.0. Cells that call it: 9.

A reason names the line and the word that caused it. One undo step takes back the cells and the initialization script. A script that was edited since stays as it is. The VBA modules are left in the workbook.

## What converts and what stays

**Converts:** functions whose result depends only on their arguments, constants and other such functions. That covers arithmetic, comparisons, `If`, `Select Case`, loops, one-dimensional arrays, the common text, number and date functions, and a range argument that is only read for its values (`For Each c In rng`, `rng(i)`, `rng.Value`, `rng.Rows.Count`). Four worksheet functions convert too, called through `Application` or `WorksheetFunction`: `NormSDist`, `Ln`, `Max` and `IsNumber` become `statistics.NormalDist().cdf`, `math.log`, `max` and `type(x) in (int, float)`.

**Stays VBA, with the reason in the report:**

- anything that reads or changes a cell it was not given, formats cells, shows a dialog, or uses files, the web, DLLs or other programs
- module variables that keep a value between calls, `Static`, classes, user-defined types
- answers that change between runs: `Rnd`, `Now`, `Date`, `Time`, `Timer`, and functions marked `Application.Volatile`. `=PY()` recalculates only when an argument changes, and there is no fixed answer to check against
- `On Error`, `CVErr` and `IsError`, `GoTo`, `GoSub`
- every function of a workbook whose date base is not 1899-12-30
- `Format`, `Hex` and `Oct`, `Currency` and `Decimal`, arrays of two dimensions, `ParamArray`, an untyped optional argument without a default, `Option Base`, `Option Compare Text`, fractional `Step`, and bitwise `And`/`Or`/`Not`

## How it works

The code is in [`plugin/calc/vba_import/`](../../plugin/calc/vba_import/):

| Step | File | What it does |
|---|---|---|
| Read | `survey.py` | Gets the workbook's modules and lists its functions with the cells that call them |
| Parse | `parser.py`, `nodes.py` | One module's text into a tree |
| Qualify | `scope.py` | Says what stops a function from being converted |
| Translate | `translate.py`, `kinds.py`, `flow.py`, `ranges.py` | Python for one function: what kind of value each variable holds, which paths set it, how ranges are read |
| Convert | `convert.py`, `saved_answers.py` | Tries everything in a hidden copy, compares the answers, then writes the script and the cells |
| Report | `dialog.py` | The text above and the **Convert** button |
| Run | [`plugin/scripting/vba.py`](../../plugin/scripting/vba.py) | The helpers that translated code calls |

**Reading the VBA.** LibreOffice already does it. When it opens an `.xlsm`, `.xlsb` or `.xls`, every VBA module is in `doc.BasicLibraries` as text, also with macros disabled. Compared with a separate VBA extractor (olevba) on 406 modules from 200 workbooks, 405 were identical and one was missing. So there is no file parser and no extra dependency.

- The lines LibreOffice adds (`Rem Attribute VBA_ModuleType=…`, `Option VBASupport 1`) are skipped. Line numbers in the report count without them, as in Excel's editor.
- Only standard modules (`VBAModule`) are read. Sheet, workbook and class modules cannot hold functions that cells call.
- If the option *Load Basic code* (Load/Save, VBA Properties) is off, there is no text. The report says so and names the option.

**The parser** is hand-written, because LibreOffice's own Basic parser is not reachable from Python: a line joiner, a tokenizer, an expression parser with VBA's operator order, and a statement parser. One rule: **a line it does not understand refuses the function that holds it, never the module, and is never skipped.** Conditional compilation (`#If VBA7`) and code that nests more than 150 levels count as such lines. A constant with that problem refuses the functions that use it.

## Generated Python

**Convert once, then plain Python.** A cell can hand over a number, text, a blank or an error, and VBA converts silently at every operator. Doing that at every operator in Python would be exact and unreadable, so each argument is converted once, on the first lines, and the body uses ordinary operators:

| Argument | First line | Blank | Text `"12"` | Text `"abc"` | Error cell |
|---|---|---|---|---|---|
| `As Double`, or no type but only used as a number | `x = vba.number(x)` | `0` | `12` | error | error |
| `As Long`, `As Integer`, `As Single`, `As Boolean`, `As Date` | `vba.long(x)` and so on | `0` / `False` | converted | error | error |
| `As String`, or no type but only used as text | `x = vba.text(x)` | `""` | `"12"` | `"abc"` | error |
| No type, used both ways | `x = vba.value(x)` | `None` | `"12"` | `"abc"` | error |

"Only used as a number" is decided from the body: an operand of `-`, `*`, `/`, `^`, `Mod`, `\`, compared with a number, or passed to `Abs`, `Int` and the like. If an argument without a type is also compared with, or added to, another value without a type, numeric text could change the answer (VBA joins two texts, and puts any text above any number). Then the first line is `vba.number(x, text=False)`, which gives an error for text instead of guessing. An argument that is compared with `""` keeps its kind (`vba.value`), because a number would hide a blank.

**Ranges** ([ranges.py](../../plugin/calc/vba_import/ranges.py)). An argument that the body reads cell by cell, or passes to such an argument, starts with `x = vba.cells(x)`. All the ways to read it become a few:

| VBA | Python |
|---|---|
| `r(i)`, `r.Item(i)`, `r.Cells(i).Value` | `r.cell(i)`, counted along the first row, then the next |
| `r(i, j)`, `r.Cells(i, j).Value2` | `r.cell(i, j)` |
| `r.Rows.Count`, `r.Columns.Count`, `r.Count`, `r.Cells.Count` | `r.rows`, `r.columns`, `r.count` |
| `For Each c In r` … `c.Value` | `for c in r:` … `c` |
| `IsEmpty(r(i))` | `r.cell(i) is None` |

What a cell holds is not known, so each use converts it: `total + vba.number(r.cell(i))`. An `As Range` argument that is only read as one value (`r` or `r.Value`) is an ordinary argument without a type. Reading outside the range is an error, because VBA would read the neighbouring cells and `=PY()` does not have them. Anything else on a range (`Offset`, `Address`, `Row`, a written cell) is refused.

**The way out.** A path that ends in an untyped value can end in `Empty`, which Excel shows as 0 and `=PY()` as an empty cell. Only those functions return through `vba.result(x)`. The 0 is right for a cell and for a caller that calculates with it (`F(1) * 2`), because VBA counts `Empty` as 0 there, so that is converted. It is wrong as text, where `"item" & F(1)` adds nothing in VBA, so a function that uses the answer as text is refused. If `F` has a path that sets no answer at all, any use other than calculating (`F(1) = 0`, `v = F(1)`) is refused too. A whole number too large for a cell is an error there and in the helpers, as in VBA; plain Python would return its digits as text.

**A helper only where the plain operator would be silently wrong.** `a * b`, `a > b` and `len(s)` stay as they are when both types are known. `vba.mod(a, b)` appears because Python's `%` gives another sign.

**The helper module.** `plugin/scripting/vba.py` uses the standard library only and no UNO. Generated code imports it as `import writeragent.scripting.vba as vba`; `PUBLIC_PLUGIN_IMPORTS` in [`sandbox_imports.py`](../../plugin/scripting/sandbox_imports.py) allows that. It ships in WriterAgent, LibrePy and the Collabora compute bundle. The `calc.*` helpers are not in the compute bundle, so translated code must not depend on them.

**Style.**

- `TaxBand` becomes `tax_band`. VBA names ignore case, so the spelling in the declaration wins. A name that Python or `=PY()` uses gets a trailing `_`: `str`, `len`, `data`, `ranges`, `result`, the pre-imported `np`, `pd`, `plt`, `dt`, `st`, `xl`, and the injected `run_sql`, `session_duckdb`, `scoped_dir`.
- `TaxBand = x` as the last step on a path becomes `return x`. Otherwise a local `result` holds it.
- Comments are kept, on their own line or behind the statement they stood behind.
- Variables are set at the top only when some path reads them before setting them.
- Syntax the sandbox refuses (`:=`, `match`, decorators, `yield`, `global`) is not generated. The import has to be written with `as`: the sandbox refuses `from writeragent.scripting import vba`.

## Where VBA and Python differ quietly

"Quietly" means Python gives an answer and it is a different one. These need a rule. Where Python would stop with an error the cell shows it, which is safe.

| VBA | Plain Python would | Rule |
|---|---|---|
| `7 \ 2`, `-7 \ 2`, `7.5 \ 2`: round both to whole numbers (halves to even), then cut toward zero | floor: `-7 // 2` is `-4` | `vba.idiv` |
| `-7 Mod 3` is `-1`, `7.6 Mod 3` is `2` | `2` and `1.6` | `vba.mod` |
| `Dim n As Long: n = 2.5` gives 2 | keep 2.5 | `vba.long` (halves to even, range checked) on every assignment or return whose value is not known to be whole; the same for a typed `For` counter's start, end and step |
| `As Single` keeps about 7 digits, and cells show it: Excel saved `715.52001953125` for a function returning `Single` | keep 15 digits | `vba.single` on assignment and return |
| `True` is `-1` in arithmetic | `1` | `vba.number(flag)` |
| `And`, `Or`, `Not` work on bits: `5 And 3` is 1, `Not 1` is -2 | return an operand, or `False` | `and`/`or`/`not` when both sides are Boolean, otherwise refuse |
| `-2 ^ 2` is -4 and `2 ^ 3 ^ 2` is 64 | -4 and 512 | parentheses |
| `(-8) ^ (1/3)` is an error | a complex number | `vba.power` unless the exponent is a whole-number literal |
| `"3" + "4"` is `"34"`, `"3" + 4` is 7 | same, then an error | plain `+` for known types, else `vba.add` |
| `"12" * 2` is 24 | `"1212"` | the first line makes it a number |
| `0.1 + 0.2 & ""` is `0.3` | `0.30000000000000004` | `vba.text` (15 digits, `1E+20` form) |
| A blank equals both `0` and `""` | equals neither | the first line, or `vba.compare` |
| A variable without a type that was never set is 0 in a sum and `""` as text | an error | it starts as `0` when it is only calculated with, else as `None` |
| `Left(s, 2) = n`: two values without a type compare by what they hold, and any text is above any number. A `String` makes the other side text | `False`, or an error for `<` | `vba.compare`, which gives an error for text that looks like a number; `vba.text` beside a `String` |
| A `Single` compared with a `Double`, a text or an untyped value rounds the other side to a `Single` | compare all 15 digits | `vba.single` around the other side |
| `Mid(s, 0)`, `Left(s, -1)` are errors | take from the other end of the string | a slice only when the start is known to be 1 or more, else `vba.mid`, `vba.left`, `vba.right` |
| `a(-1)` is an error | the last element | `vba.Array`: a list with its own lower bound (`Dim a(1 To n)`) and a checked index |
| `b = a` copies an array | both names share it | `.copy()` |
| A function changes a `ByRef` argument | the caller sees nothing | fine from a cell; refuse when another translated function passes a variable or an array element to it |
| After `For i = 1 To 3`, `i` is 4 | 3 | refuse if the counter is read after the loop or set inside it |
| `"Due " & d` with a `Date` writes the short date of the user's region | the serial number, `Due 46378` | refuse text made from a `Date`, also after `Int`, `IIf` or a variable that can hold one; refuse the function when a calling cell passes a date-formatted cell to an argument used as text |
| `Chr(150)` is an en dash and `Asc("€")` is 128 (Windows code page) | `'\x96'` and 8364 | `chr` for a literal below 128, else `vba.chr`, `vba.asc`; `ChrW` and `AscW` are plain |
| `IsNumeric("$5")` and `IsNumeric("&H10")` are `True` | depends on the helper | `vba.isnumeric` answers for plain numbers and for text without digits, and is an error for the forms in between until Excel has settled them ([open question](#what-only-excel-can-answer)) |
| `CLng("&HFF")` is 255 | an error | `vba.number` reads `&H` and `&O`. `Val("&HFFFF")` is -1, as the literal is |
| `Len(x)` of a number counts bytes, of an untyped value its characters | an error, or the characters | refuse when `x` is a number or a logical value |
| `DateAdd("d", 1.5, d)` rounds the count | adds half a day | an error until Excel has settled which way ([open question](#what-only-excel-can-answer)) |
| A function that sets nothing returns `0`, `""` or `Empty`, and the cell shows `0` for `Empty` | an empty cell | end with `return 0` or `return ""` |
| `Round(2.5)` is 2 | 2 | plain `round` for one argument; `Round(x, n)` is refused until Excel has settled how it treats `2.675` ([open question](#what-only-excel-can-answer)) |
| `r(i).Value` of a cell with a currency format has 4 decimals | all decimals | none: only the comparison with Excel's answer shows it, and then the function stays VBA |
| `r(1.5)`: which way Excel rounds the cell number is not known | an error | an error until Excel has settled it ([open question](#what-only-excel-can-answer)) |
| `Application.Max(x, 0)` skips `x` when it is a cell that is blank or has a text | `max` counts a blank as 0 | `max` for calculated numbers; refuse an argument, or a cell of a range, that is passed on as it is |
| `Application.IsNumber(True)` is `False` | `True` is an `int` | `type(x) in (int, float)` |
| `Exit Do` inside `While … Wend` leaves the `Do` around it | `break` leaves the `While` | refuse |
| A `Private Function` exists only in its module | one script holds all functions | other modules get VBA's own function of that name, or an unknown name; a name that two functions have is refused for every caller |

**Dates** stay serial numbers, as in the rest of the import. `Year(d)` and `DateAdd` are helpers on serials. A date cell reaches `=PY()` as a plain number, so `IsDate(x)`, `TypeName(x)` and `VarType(x)` on an argument without a type are refused.

**Two things `=PY()` does to a cell before Python sees it** ([calc_addin_data.py](../../plugin/calc/calc_addin_data.py), `_unwrap_cell`):

- Empty text becomes a blank. A cell with `=IF(A1="";"";…)` counts as 0 here, while Excel gives `#VALUE!` for `""` into a `Double`. `IsEmpty` on an argument is refused, because it cannot tell the two apart. On a cell of a range it is translated, because real functions use it there to skip unused cells. A range that holds a formula giving `""` keeps the call as VBA.
- A logical cell becomes `1` or `0`. VBA sees `True` or `False`, which count as `-1` or `0`. `x = True` is refused when `x` has no type. A cell that passes a logical value to an argument that is not `As Boolean` stays VBA.

**Known differences that are accepted:**

- `Byte`, `Integer` and `Long` arithmetic that overflows is an error in Excel. The Python gives the correct larger number, also when it is stored in or returned as a typed whole number.
- Whole numbers above 2^53 are exact here, and a `Double` in VBA has about 15 digits: `x * x - 1E+16` for 100000001 gives 200000001 instead of 200000000.
- `And`, `Or` and `IIf` evaluate everything in VBA. `x <> 0 And 1 / x > 1` and `IIf(x = 0, 0, 1 / x)` are errors in Excel for 0, and give `False` and `0` here.
- Excel shows `#VALUE!` for any error inside a function. `=PY()` shows the kind: `#DIV/0!`, `#NUM!`, `#VALUE!`.
- A function that returns the text `"#N/A"` shows text in Excel and a real `#N/A` error here.

## Cells

Only the call is replaced, inside the formula it stands in:

| Before | After |
|---|---|
| `=COMMISSION(B2)` | `=PY("commission(data)"; B2)` |
| `=IF(C2>0;ROUND(TAXBAND(B2*12;"x");2);0)` | `=IF(C2>0;ROUND(PY("tax_band(data[0], data[1])"; B2*12; "x");2);0)` |

Calc evaluates the arguments and the rest of the formula, so this works for any formula and is separate from the sheet converter.

**The script.** The functions go into the workbook's [initialization script](../enabling_numpy_in_libreoffice.md#initialization-scripts), in a block between two marker comments. Converting again replaces the functions that it converts and keeps the others, because cells may call them. Text outside the markers is the user's and is never changed; a function is refused when that text already defines one of its names. The whole new script is run once, in a session of its own, before it is stored, because a script that fails would break every `=PY()` cell in the workbook. All scripts of a document share a limit of 900,000 bytes, and a read-only document takes none; both are reported before any cell changes.

**What each call passes.** A blank cell arrives in `=PY()` as 0, but as a blank in a range. For an argument that may be used as text, where the two differ, and for a range argument, the cell passes `A1:A1`. A function that returns `True` or `False` gives 1 or 0 through `=PY()`. Calc calculates with them in the same way, but a cell without a number format shows 1.

**Cells that keep calling VBA**, also when the function converts:

- the call passes a logical value to an argument that is not `As Boolean` (VBA counts `True` as -1), a date to an argument that may be used as text, or nothing at all (`F(A1;;2)`)
- the formula also calls a function that stays VBA
- the call passes more than `=PY()` takes at once (250,000 cells by default), whole columns, or a name that does not stand for fixed cells
- array formulas (`{=MONTHNAMES()}`), cells on a protected sheet, and functions that return an array

Dates and logical values are recognised by the format of the cell that is passed and by the outermost function or comparison in the formula; in a range, cell by cell. A date from an expression (`F(A2+1)`), a logical value from `IF()` and the cells behind `OFFSET` or `INDIRECT` are not recognised. There only a cell with an answer to compare with shows the difference.

**Losing an answer.** With macros off, a cell that calls a VBA function shows Excel's answer only until something makes it recalculate, and undo does not bring that answer back. That is why everything is tried in a hidden copy first, and why a cell whose function stays VBA is never touched. Such a cell still recalculates when it uses a cell that is converted. The report counts and names these cells before anything is changed.

## How answers are checked

**No single reference is right everywhere**, so there are three.

1. **The answers Excel saved**, for every conversion on the user's own file. A workbook stores the last result of every cell, so it can be checked with no macro run.
   - **`.xlsm`:** read from the file itself (a zip of XML, standard library only), when Excel wrote the file (`docProps/app.xml`) and the workbook has not been changed since it was opened. LibreOffice's own copy is not enough: with macros off it kept 689 of 950 such answers in ordinary cells and lost the rest.
   - **Any other file, or a workbook that was changed since:** the answer the cell shows now. With macros on that is LibreOffice Basic's. A cell that shows an error has nothing to compare with; in an `.xls` file with macros off that is all of them, because LibreOffice drops the saved answers on loading.
   - **Equal** means the same kind (number, text, error) and, for numbers, a difference of at most 1e-9 times the value, or 1e-9 for values below 1. One cell that differs means the function stays VBA, and so do the functions that call it. An error before and an error now proves nothing, and is counted on its own.
2. **LibreOffice Basic** running the original with `Option VBASupport 1` on generated inputs. For the test suite and for measuring, not for users' files. Of 199 small probes, about 40 did not do what Microsoft documents: it gives 4 for `-2 ^ 2`, never overflows an `Integer`, shares an array on `b = a`, and compares `"10" < 9` as text. So a match with Basic is not proof there, and the tests hold the documented answer.
3. **Worked examples from xlib** (`=SubstrFind("One Two Three", "NE ", " THR") -> "#VALUE!"`), written by its author from Excel.

### The files

| Corpus | What it is | Used for |
|---|---|---|
| [Enron spreadsheets](https://github.com/SheetJS/enron_xls) | 20,893 `.xls` files from one company's mail, 2000 to 2002. 2,390 hold VBA code, 623 hold a `Function`, and 260 call one of their own from a cell. Many are copies of the same workbook | How many real cells convert, and Excel's saved answers for them |
| AllenMattson/VBA, Vitosh/VBA_personal, bluetata/concise-excel-vba | Three public VBA collections, 780 different functions. 280 (36%) only take values and return one | The parser, how many functions convert, and Basic against Python |
| x-vba/xlib | A library of functions made for cells, 390 different ones. 261 (67%) only take values and return one | The same, and its worked examples |
| 61 public `.xlsm` files | Workbooks that call their own functions, with the answers of a newer Excel | The whole menu item in LibreOffice |

The saved answers of the `.xls` files were read with a separate library, because LibreOffice drops them. Duplicate functions are counted once, and a function counts as blocked when a function it calls is blocked.

## Results

Measured in December 2026 with LibreOffice 26.8.3.

**How much converts**

| | |
|---|---|
| Functions the parser reads, Enron | 1,933 of 1,933 |
| Functions the parser reads, public collections, copies included | 2,152 of 2,241. 86 of the others contain conditional compilation, and three do not compile in VBA either |
| Public functions that only take values and are translated | 363 of 621 (58%) |
| Enron cells whose function is translated | 206,000 of 268,000 (77%) |

The 621 is more than the 280 and 261 of the table above together, because two versions of a function count as two, and because it includes those that need one of the four worksheet functions.

**Whether the answers are right**

| Compared with | Result |
|---|---|
| Excel's saved answers in the Enron files | 53,572 of 53,579 cells equal. Five of the others read cells with a currency format, and two get an error for a cell that holds the text `8/` |
| The same for functions that call `NormSDist` | 1,337 cells: 626 are errors in both, and 711 numbers differ by less than 0.000001. Excel of that time took `NORMSDIST` from a formula good to 7 digits (Abramowitz and Stegun 26.2.17). With that formula in its place they differ by less than 1E-8 |
| Excel's saved answers in the 61 `.xlsm` files, converted through the menu item's code | 75 of 75 cells equal, in 14 files |
| LibreOffice Basic on generated inputs, 322 functions | 275 equal on every input, 43 differ only in whether there is an error, and 4 gave a different value, each time where Basic does not do what Microsoft documents |
| The same for functions that take a range, 392 calls with numbers, blanks and text | 245 equal. 103 are errors here, where the function reads outside its range, calculates with text or uses a cell number with decimals. 44 differ in value: an answer that was never set (0 here, as in Excel, and empty text from Basic), and three functions that Basic ends early |
| The worked examples in xlib | 106 of 111 equal. In the others the comment and the VBA code disagree |

**What the comparisons were good for.** Many of the rules under [Where VBA and Python differ quietly](#where-vba-and-python-differ-quietly) came from them and not from reading the documentation: that cells show the 7 digits of a `Single`, that `Empty` has to stay apart from 0, and that old Excel had its own `NORMSDIST`.

**Speed.** Each converted call is one `=PY()` evaluation of about 7 milliseconds: 1,200 cells took 9 seconds to compare and 9 to convert. The busiest Enron workbooks have over 10,000 such cells, so about a minute for each.

## Notes for whoever changes it

- **A new quiet difference** needs a rule in the table above, a test with the documented answer, or a refusal. Guessing is the one thing the translator must not do.
- **Names** that Python or `=PY()` uses come from `free_name` in [`input_names.py`](../../plugin/calc/spreadsheet_import/input_names.py), shared with the sheet converter.
- **How a value becomes a number or text** is decided in one place, `plugin/scripting/vba.py`. Translated code calls it and has no conversions of its own.
- **Files that may go into the repo:** VBA written for the tests, and xlib, which is under the MIT license, with its notice. AllenMattson/VBA and Vitosh/VBA_personal have no license and concise-excel-vba is CC BY 4.0. Those and the Enron files, which are other people's mail attachments, are only downloaded to measure.

Tests:

| Where | What |
|---|---|
| `tests/calc/vba_import/test_parser.py`, `test_scope.py`, `test_translate.py` | Reading, the reasons a function stays VBA, and the Python each function becomes |
| `tests/calc/vba_import/test_convert.py` | Formulas, the script block and the comparison of answers |
| `tests/calc/vba_import/test_*_uno.py` | A running LibreOffice: finding functions and cells, Basic against the translation, and whole conversions with undo |
| `tests/scripting/test_vba.py` | The helpers, with the documented answers |

Sources: Microsoft's [comparison operators](https://learn.microsoft.com/en-us/openspecs/microsoft_general_purpose_programming_languages/ms-vbal/f8acd631-55c1-4199-bc1e-022aaab6d9c8) in the VBA language specification and [operator precedence](https://learn.microsoft.com/en-us/office/vba/Language/Reference/User-Interface-Help/operator-precedence).

## What could come next

What the Enron cells that stay VBA would need. A cell can need several things, and "only this" counts those that would convert if that one thing existed:

| Missing | Cells that need it | Only this |
|---|---:|---:|
| Reading cells or sheets that were not passed in | 33,300 | 29,800 |
| More of the language | 19,500 | 6,000 |
| Excel worksheet functions | 17,000 | 0 |
| DLL calls | 8,300 | 100 |

- **Reading other cells** unlocks the most and is the hard one. A cell read inside the function is not an argument, so Calc does not know to recalculate when it changes. The safe form passes the sheet range as an extra argument of the cell, which works only when the address is fixed in the code. In a trial count that takes the Enron cells from 77% to about 81%, nearly all in copies of two workbook designs. It adds almost nothing for public functions.
- **More of the language** is what public functions need. The most common first reasons among the 258 that are not translated yet: `IsError` (19), statements such as `Mid(s, 2, 1) = "x"` (18), an array passed where a range is read (16), `Hex` (15), arrays in a plain variable (14), named arguments (12), `Round(x, n)` (12), `CVErr` (10), `On Error GoTo` (10, whose usual form, a handler at the end of the function, can become `try` / `except`), and `Max` of a range or an argument (10). A function often has a second reason behind the first.
- **More worksheet functions.** The next in public code are `Match`, `Min`, `Substitute`, `Transpose`, `Sum` and `Average`, mostly on a whole range. `calc.*` already has them; it would have to ship in the compute bundle, or the few be added to `vba.py`.
- **`Dictionary`, `Collection` and regular expressions** need no Office at all, since Python has them. 19 functions of the three collections and 40 of xlib wait only for these.
- **`Format`** with a fixed code can go through [`number_format.py`](../../plugin/scripting/venv/number_format.py), with the codes where VBA and Calc differ (`nn`, `q`, `@`, named formats) translated or refused.
- **Collabora Online.** Macros are off there, so this is where converted functions help most. It needs the initialization script to reach the Python service, which Collabora does not send yet.
- **Newer workbooks.** The only large sample is from 2002 and from one company. Files from today's customers would show how common this is now and what to add first.

### What only Excel can answer

Running this once in Excel settles a few cases. Until then the translator refuses or gives an error for them, except where noted.

```vba
Sub AskExcel()
  Dim v, w
  Debug.Print Round(2.675, 2), Round(1.005, 2), Round(0.285, 2)
  Debug.Print 0.0000123456789 & "", 0.00001 & "", 0.0001 & "", 1E+15 & ""
  Dim i As Long: For i = 1 To 2.6: Debug.Print i;: Next: Debug.Print
  Debug.Print IsNumeric("$5"), IsNumeric("5%"), IsNumeric("(5)"), IsNumeric("&H10")
  v = "Blue": Debug.Print v = 0, v > 0
  Debug.Print Range("A1:A9")(1.5).Row, Range("A1:A9")(2.5).Row
  v = "5": w = 5: Debug.Print v = 5, v = w, v > 4
  Debug.Print CDbl(DateAdd("d", 1.5, 0)), CDbl(DateAdd("d", 2.5, 0))
End Sub
```

- `Round(2.675, 2)` is 2.67 if VBA rounds the stored number and 2.68 if it multiplies by 100 first.
- `For i = 1 To 2.6` with `i As Long` runs three times if the end is rounded to the counter's type, as the translation does, and twice if not.
- `"Blue" = 0` in a variable without a type is an error on Microsoft's page. xlib depends on it being false, and its examples show that. The translation follows xlib for text that is not a number and gives an error for numeric text.
- `r(2.5)`: LibreOffice Basic reads the third cell, and `CLng(2.5)` is 2.
- Numbers below 0.0001 turned into text are an error until the second line is known.

## Open

- `[feature L few]` Pass the sheet ranges that a VBA function reads at a fixed address as extra arguments. (§ What could come next)
- `[feature M few]` More VBA language: `Mid` statement, `IsError`, `Hex`, arrays in a variable, named arguments. (§ What could come next)
- `[feature S few]` `Match`, `Min`, `Substitute`, `Transpose`, `Sum` and `Average` called from VBA. (§ What could come next)
- `[fidelity S few]` Run `AskExcel` once in Excel and settle `Round(x, n)`, `IsNumeric` and `r(1.5)`. (§ What only Excel can answer)
