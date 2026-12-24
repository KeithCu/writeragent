# VBA functions to Python for `=PY()`: plan

**Status: being built, one PR at a time ([section 10](#10-pull-requests)).** Built so far (`plugin/calc/vba_import/`): reading the modules, finding the calling cells, the reasons a function stays VBA, the translation of a function into Python, functions that take a range, and the menu item that changes the cells after comparing their answers. The pitch is in [collabora-feature-menu.md § 11](../scripting/collabora-feature-menu.md#11-vba-functions--python-not-implemented).

Many Excel workbooks carry functions written in VBA and called from cells like built-in ones. This project translates the ones that take values and return a value into readable Python, and makes the cells call that Python through `=PY()`. Functions it cannot translate stay as they are, and the user is told why.

```vba
Function Commission(sales)                    def commission(sales):
  If sales > 10000 Then                           sales = vba.number(sales)
    Commission = sales * 0.08                     if sales > 10000:
  Else                                                return sales * 0.08
    Commission = sales * 0.05                     else:
  End If                                              return sales * 0.05
End Function
```

The right side is what the translator writes. `=Commission(B2)` becomes `=PY("commission(data)"; B2)`.

## Contents

1. [What was measured](#1-what-was-measured)
2. [Scope](#2-scope)
3. [Reading the VBA](#3-reading-the-vba)
4. [Parser](#4-parser)
5. [Generated Python](#5-generated-python)
6. [Where VBA and Python differ quietly](#6-where-vba-and-python-differ-quietly)
7. [Cells](#7-cells)
8. [What the user sees](#8-what-the-user-sees)
9. [How answers are checked](#9-how-answers-are-checked)
10. [Pull requests](#10-pull-requests)
11. [Later: which missing Office calls block the most](#11-later-which-missing-office-calls-block-the-most)
12. [Not known yet](#12-not-known-yet)

## 1. What was measured

**Real workbooks.** The [Enron spreadsheet corpus](https://github.com/SheetJS/enron_xls) (20,893 `.xls` files from one company's mail, 2000 to 2002):

| | Files |
|---|---:|
| Hold VBA code | 2,390 (11%) |
| Hold at least one `Function` | 623 (3%) |
| Call one of their own functions from a cell | 260 (1.2%) |

Many of those files are copies of the same workbook. They call 109 different functions. 22 of the 109 (107,000 of 268,000 cells) only take values and return one. Most of the others look things up on other sheets.

**The parser in the repo** ([parser.py](../../plugin/calc/vba_import/parser.py)) reads 1,933 of 1,933 functions in the Enron files. In the public collections it refuses 89 of 2,241, copies included: 86 of them contain conditional compilation, which is refused on purpose, and three do not compile in VBA either.

**Public code.** A parser instead of the earlier word search, with duplicates dropped, and with a function counted as blocked when a function it calls is blocked:

| Sample | Different functions | Take values, return one |
|---|---:|---:|
| Three collections (AllenMattson/VBA, Vitosh/VBA_personal, bluetata/concise-excel-vba) | 780 | 280 (36%) |
| x-vba/xlib, a library of cell functions | 390 | 261 (67%) |

The feature menu's 56% and 84% came from the word search and were upper bounds.

**The translator in the repo** ([translate.py](../../plugin/calc/vba_import/translate.py)) translates 363 of the 621 public functions that qualify (58%), and the functions behind 206,000 of the 268,000 Enron cells (77%). The 621 is a newer count than the 541 in the table: it takes two versions of a function for two, and it includes those that need one of the four worksheet functions below. Its answers were compared these ways:

| Compared with | Result |
|---|---|
| The answers Excel saved in the Enron `.xls` files, read with a separate library because LibreOffice drops them ([section 9](#9-how-answers-are-checked)) | 32,496 of 32,501 cells equal, in type and value; 19 functions, many cells in copies of one workbook. The other 5 read cells with a currency format ([section 6](#6-where-vba-and-python-differ-quietly)) |
| The same for the functions that call Excel's `NormSDist` | 100 cells: 10 errors in both, and 90 numbers that differ by less than 0.000001. Excel of that time took `NORMSDIST` from a formula good to 7 digits (Abramowitz and Stegun 26.2.17). With that formula in its place, 87 of the 90 differ by less than 1E-9, and the other 3 by less than 1E-8 |
| The answers Excel saved in 61 public `.xlsm` files, converted in LibreOffice through the menu item's code | 75 of 75 cells equal, in 14 files |
| LibreOffice Basic running the original on generated inputs, 322 functions finished | 273 equal on every input; 45 differ only in whether there is an error; 4 gave a different value at least once, each time where Basic does not do what Microsoft documents |
| The same for the functions that take a range: 392 calls with numbers, blanks and text in the range | 245 equal. 103 are errors here, where the function reads outside its range, calculates with text or uses a cell number with decimals. 44 gave a different value: an answer that was never set (0 here, as in Excel, and empty text from Basic), and three functions that Basic ends early, for example at `r(1)` of a range of one cell |
| The worked examples in xlib's comments | 106 equal, 5 not: the comment gives a number where the function returns text (3), an old name of the library, and an error where the code gives none |
| The same Python in both `=PY()` engines and outside them | 1,520 of 1,520 calls equal |

A prototype came first. Where it differed from Excel or Basic is where several rules in section 6 come from.

## 2. Scope

**In:** functions whose result depends only on their arguments, constants and other such functions. That includes a range argument that is only read for its values (`For Each c In rng`, `rng(i)`, `rng.Value`, `rng.Rows.Count`).

**Out, reported and left alone:**

- anything that reads or changes a cell it was not given, formats cells, shows a dialog, or uses files, the web, DLLs or other programs
- module variables that keep a value between calls, `Static`, classes, user-defined types
- answers that change between runs: `Rnd`, `Now`, `Date`, `Time`, `Timer`, and functions marked `Application.Volatile`. `=PY()` recalculates only when an argument changes, and there is no fixed answer to check against
- `On Error Resume Next`, `GoTo` outside the error-handler pattern, `GoSub`
- a workbook whose date base is not 1899-12-30
- `Currency`, `Decimal`, `Hex` and `Oct`, `Option Base`, fractional `Step`, and bitwise `And`/`Or`/`Not`, until a real file needs one. The rules are in section 6, but the first version refuses them

No new WriterAgent API is part of this plan. Section 11 has the numbers for choosing one later.

## 3. Reading the VBA

LibreOffice already does it. When it opens an `.xlsm`, `.xlsb` or `.xls`, every VBA module is in `doc.BasicLibraries` as text, also with macros disabled. Compared with a separate VBA extractor (olevba) on 406 modules from 200 workbooks, 405 were identical and one was missing. So there is **no file parser to write and no new dependency**.

- Skip the lines LibreOffice adds (`Rem Attribute VBA_ModuleType=…`, `Option VBASupport 1`). Line numbers in the report count without them, as in Excel's editor.
- Read standard modules (`VBAModule`). Sheet, workbook and class modules cannot hold functions that cells call.
- If the option *Load Basic code* (Load/Save, VBA Properties) is off, there is no text. Say so and name the option.
- **Pasted text** goes through the same parser and translator, for a function from a mail or a forum. It has no cells to convert and nothing to check against. The code path is there for the tests from PR 1; a box to paste into waits until someone asks.

## 4. Parser

Hand-written: a line joiner, a tokenizer, an expression parser with VBA's operator order, and a statement parser. LibreOffice's own Basic parser is not reachable from Python.

One rule: **a line the parser does not understand refuses the function that holds it, never the module, and is never skipped.** A function that contains conditional compilation (`#If VBA7`) is refused too. A statement or default value that nests more than 150 levels (about 150 `&` in one expression) counts as a line that is not understood, because the code that reads the tree calls itself for each level. A module constant or Enum member that nests past that limit, or that depends on `#If`, refuses the functions that use it and still hides a constant of that name in another module. A chain of functions or constants, each using the next, that is too long for Python to follow refuses the functions that depend on too much of it.

## 5. Generated Python

**Convert at the door, then plain Python.** A cell can hand over a number, text, a blank or an error, and VBA converts silently at every operator. Doing that at every operator in Python would be exact and unreadable. Instead each argument is converted once, on the first lines, and the body uses ordinary operators:

| Argument | First line | Blank | Text `"12"` | Text `"abc"` | Error cell |
|---|---|---|---|---|---|
| `As Double`, or no type but only used as a number | `x = vba.number(x)` | `0` | `12` | error | error |
| `As Long`, `As Integer`, `As Single`, `As Boolean`, `As Date` | `vba.long(x)` and so on | `0` / `False` | converted | error | error |
| `As String`, or no type but only used as text | `x = vba.text(x)` | `""` | `"12"` | `"abc"` | error |
| No type, used both ways | `x = vba.value(x)` | `None` | `"12"` | `"abc"` | error |

"Only used as a number" is decided from the body: an operand of `-`, `*`, `/`, `^`, `Mod`, `\`, compared with a number, or passed to `Abs`, `Int` and the like. If an argument without a type is also compared with, or added to, another value without a type, numeric text could change the answer (VBA joins two texts, and puts any text above any number). Then the door is `vba.number(x, text=False)`, which gives an error for text instead of guessing. An argument that is compared with `""` keeps its kind (`vba.value`), because a number would hide a blank.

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

**The helper module.** `plugin/scripting/vba.py`: standard library only, no UNO, imported in the generated code as `import writeragent.scripting.vba as vba`, with `plugin.scripting.vba` listed in `PUBLIC_PLUGIN_IMPORTS`. It has to be in both the LibrePy and the compute bundle. The `calc.*` helpers ship in LibrePy but not in the Collabora compute bundle, so translated code must not depend on them. The one it can borrow later, for `Format`, is [`number_format.py`](../../plugin/scripting/venv/number_format.py), which ships in both.

**Style.**

- `TaxBand` becomes `tax_band`. VBA names ignore case, so the spelling in the declaration wins. A name that Python or `=PY()` uses gets a trailing `_`: `str`, `len`, `data`, `ranges`, `result`, the pre-imported `np`, `pd`, `plt`, `dt`, `st`, `xl`, and the injected `run_sql`, `session_duckdb`, `scoped_dir`.
- `TaxBand = x` as the last step on a path becomes `return x`. Otherwise a local `result` holds it.
- Comments are kept, on their own line or behind the statement they stood behind.
- Variables are set at the top only when some path reads them before setting them.
- Syntax the sandbox refuses (`:=`, `match`, decorators, `yield`, `global`) is not generated. The import has to be written with `as`: the sandbox refuses `from writeragent.scripting import vba`.

## 6. Where VBA and Python differ quietly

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
| `"12" * 2` is 24 | `"1212"` | the door makes it a number |
| `0.1 + 0.2 & ""` is `0.3` | `0.30000000000000004` | `vba.text` (15 digits, `1E+20` form) |
| A blank equals both `0` and `""` | equals neither | the door, or `vba.compare` |
| A variable without a type that was never set is 0 in a sum and `""` as text | an error | it starts as `0` when it is only calculated with, else as `None` |
| `Left(s, 2) = n`: two values without a type compare by what they hold, and any text is above any number. A `String` makes the other side text | `False`, or an error for `<` | `vba.compare`, which gives an error for text that looks like a number; `vba.text` beside a `String` |
| A `Single` compared with a `Double`, a text or an untyped value rounds the other side to a `Single` | compare all 15 digits | `vba.single` around the other side |
| `Mid(s, 0)`, `Left(s, -1)` are errors | take from the other end of the string | a slice only when the start is known to be 1 or more, else `vba.mid`, `vba.left`, `vba.right` |
| `a(-1)` is an error | the last element | `vba.Array`: a list with a lower bound and checked index |
| `b = a` copies an array | both names share it | `.copy()` |
| A function changes a `ByRef` argument | the caller sees nothing | fine from a cell; refuse when another translated function passes a variable or an array element to it |
| After `For i = 1 To 3`, `i` is 4 | 3 | refuse if the counter is read after the loop or set inside it |
| `For x = 0 To 1 Step 0.1` adds up the step | `range` cannot | refuse |
| `"Due " & d` with a `Date` writes the short date of the user's region | the serial number, `Due 46378` | refuse text made from a `Date`, also after `Int`, `IIf` or a variable that can hold one, except `Format` with a fixed code; refuse the function when a calling cell passes a date-formatted cell to an argument used as text |
| `Chr(150)` is an en dash and `Asc("€")` is 128 (Windows code page) | `'\x96'` and 8364 | `chr` for a literal below 128, else `vba.chr`, `vba.asc`; `ChrW` and `AscW` are plain |
| `IsNumeric("$5")` and `IsNumeric("&H10")` are `True` | depends on the helper | `vba.isnumeric` answers for plain numbers and for text without digits, and is an error for the forms in between until Excel has settled them ([section 12](#12-not-known-yet)) |
| `CLng("&HFF")` is 255 | an error | `vba.number` reads `&H` and `&O`. `Val("&HFFFF")` is -1, as the literal is |
| `Len(x)` of a number counts bytes, of an untyped value its characters | an error, or the characters | refuse when `x` is a number or a logical value |
| `DateAdd("d", 1.5, d)` rounds the count | adds half a day | an error until Excel has settled which way ([section 12](#12-not-known-yet)) |
| A function that sets nothing returns `0`, `""` or `Empty`, and the cell shows `0` for `Empty` | an empty cell | end with `return 0` or `return ""` |
| `Trim` removes spaces only | `strip()` removes tabs too | `strip(" ")` |
| `Round(2.5)` is 2 | 2 | plain `round` for one argument; `Round(x, n)` is refused until Excel has settled how it treats `2.675` ([section 12](#12-not-known-yet)) |
| `r(i).Value` of a cell with a currency format has 4 decimals | all decimals | none: only the comparison with Excel's answer shows it, and then the function stays VBA |
| `r(1.5)`: which way Excel rounds the cell number is not known | an error | an error until Excel has settled it ([section 12](#12-not-known-yet)) |
| `Application.Max(x, 0)` skips `x` when it is a cell that is blank or has a text | `max` counts a blank as 0 | `max` for calculated numbers; refuse an argument, or a cell of a range, that is passed on as it is |
| `Application.IsNumber(True)` is `False` | `True` is an `int` | `type(x) in (int, float)` |
| `Hex(-1)` is `FFFF` for an Integer, `FFFFFFFF` for a Long | `-1` | refuse; later `vba.hex` with the declared size |
| `Option Compare Text` makes `=` and `InStr` ignore case | case matters | refuse until PR 6 |
| `Dim a(1 To n)` | lists start at 0 | the lower bound of `vba.Array` |
| `Exit Do` inside `While … Wend` leaves the `Do` around it | `break` leaves the `While` | refuse |
| A `Private Function` exists only in its module | one script holds all functions | other modules get VBA's own function of that name, or an unknown name; a name that two functions have is refused for every caller |

**Dates** stay serial numbers, as in the rest of the import. `Year(d)`, `DateAdd` and `Format` are helpers on serials. A date cell reaches `=PY()` as a plain number, so `IsDate(x)`, `TypeName(x)` and `VarType(x)` on an argument without a type are refused.

**`On Error GoTo label`** becomes `try` / `except` when the label is at the end, after `Exit Function`, and the handler does not `Resume`. `CVErr(xlErrNA)` returns the matching error value.

**Two things `=PY()` does to a cell before Python sees it** ([calc_addin_data.py](../../plugin/calc/calc_addin_data.py), `_unwrap_cell`):

- Empty text becomes a blank. A cell with `=IF(A1="";"";…)` counts as 0 here, while Excel gives `#VALUE!` for `""` into a `Double`. `IsEmpty` on an argument is refused, because it cannot tell the two apart. On a cell of a range it is translated, because real functions use it there to skip unused cells. A range that holds a formula giving `""` keeps the call as VBA.
- A logical cell becomes `1` or `0`. VBA sees `True` or `False`, which count as `-1` or `0`. `x = True` is refused when `x` has no type. A cell that passes a logical value to an argument that is not `As Boolean` stays VBA.

**Known differences that are accepted:**

- `Byte`, `Integer` and `Long` arithmetic that overflows is an error in Excel. The Python gives the correct larger number, also when it is stored in or returned as a typed whole number.
- Whole numbers above 2^53 are exact here, and a `Double` in VBA has about 15 digits: `x * x - 1E+16` for 100000001 gives 200000001 instead of 200000000.
- `And`, `Or` and `IIf` evaluate everything in VBA. `x <> 0 And 1 / x > 1` and `IIf(x = 0, 0, 1 / x)` are errors in Excel for 0, and give `False` and `0` here.
- Excel shows `#VALUE!` for any error inside a function. `=PY()` shows the kind: `#DIV/0!`, `#NUM!`, `#VALUE!`.
- A function that returns the text `"#N/A"` shows text in Excel and a real `#N/A` error here.
- A product of whole numbers above 1.8E308 is an overflow in Excel. Python has no limit there, and the cell shows an error or the digits.
- Characters outside the basic plane count as 2 in VBA's `Len` and 1 in Python.

## 7. Cells

Only the call is replaced, inside the formula it stands in:

| Before | After |
|---|---|
| `=COMMISSION(B2)` | `=PY("commission(data)"; B2)` |
| `=IF(C2>0;ROUND(TAXBAND(B2*12;"x");2);0)` | `=IF(C2>0;ROUND(PY("tax_band(data[0], data[1])"; B2*12; "x");2);0)` |

Calc evaluates the arguments and the rest of the formula, so this works for any formula and **does not touch the formula converter**. A later converter change could fold such a call into a fully converted formula.

- The functions go into the workbook's [initialization script](../enabling_numpy_in_libreoffice.md#initialization-scripts), in a block between two marker comments. Converting again replaces the functions that it converts and keeps the others, because cells may call them. Text outside the markers is the user's and is never changed. A function is refused when that text already defines one of its names. All scripts of a document share a limit of 900,000 bytes, and a read-only document takes none; both are reported before any cell changes.
- The whole new script is run once, in a session of its own, before it is stored. A script that fails is not saved, because it would break every `=PY()` cell in the workbook.
- Everything is tried in a hidden copy first. With macros off, a cell that calls a VBA function shows Excel's answer only until something makes it recalculate, and undo does not bring that answer back. So a cell whose function stays VBA is never touched.
- Such a cell still recalculates when it uses a cell that is converted, and then its answer is lost. The report counts and names these cells before anything is changed.
- A cell stays as it is when it passes a logical value to an argument that is not `As Boolean` (VBA counts `True` as -1), a date to an argument that may be used as text, or nothing at all (`F(A1;;2)`). So does a cell that also calls a function that stays VBA.
- Dates and logical values are recognised by the format of the cell that is passed and by the outermost function or comparison in the formula. A date from an expression (`F(A2+1)`) and a logical value from `IF()` are not; only a cell with an answer to compare with shows the difference.
- A blank cell arrives in `=PY()` as 0, but as a blank in a range. For an argument that may be used as text, where the two differ, and for a range argument, the cell passes `A1:A1`.
- A range is checked cell by cell for logical values, and for dates where the function may use a cell as text. A name counts as the cells it stands for; a relative name (`$D1`, or `Sheet1.$A$1` without `$` before the sheet, which is the same cell of whichever sheet uses it) or a name for whole columns (`$Sheet1.$A:$A`) does not give fixed cells, so any argument with one stays VBA. When the argument is a function that gives a range (`OFFSET`, `INDEX`, `INDIRECT`, `CHOOSE`), the cells are known only by comparing answers.
- A cell that passes more than `=PY()` takes at once (250,000 cells by default), or whole columns, stays as it is. A range that holds an error cell makes the whole call an error, also when the function would not have read that cell.
- An error proves nothing: a cell that gave an error before and gives one now is counted on its own in the report.
- A function named like a built-in one (`Max`) is never called by the cell. Excel uses its own, and so does Calc.
- Array formulas (`{=MONTHNAMES()}`), cells on a protected sheet and functions returning an array stay as they are.
- A function that returns `True` or `False` gives 1 or 0 through `=PY()`. Calc calculates with them in the same way, but a cell without a number format shows 1.
- The VBA modules are left in the workbook.
- In Collabora Online this needs the initialization script to reach the Python service, which is not merged there yet.

## 8. What the user sees

A menu item, **Convert VBA Functions to Python…** ([dialog.py](../../plugin/calc/vba_import/dialog.py)). It says what would happen to each function, and changes the workbook only after **Convert**:

> VBA functions that can be converted: 2 of 4. Cells that would change: 226. Macros are off, so a cell that keeps calling a VBA function shows an error as soon as it recalculates.
>
> TaxBand can be converted. Cells that give the answer Excel saved: 214.
>
> NextMonth can be converted. Cells without an answer to compare with: 12.
>
> GetRate stays VBA. Line 8 uses cells or sheets that are not arguments (Worksheets). Cells that call it: 40.
>
> Bonus stays VBA. Sheet1.D7 gave 120.0 instead of 121.0. Cells that call it: 9.

A reason names the line and the word that caused it. One undo step takes back the cells and the initialization script. A script that was edited since stays as it is.

It ships in WriterAgent and LibrePy (both the helper module and the menu item). The Collabora compute bundle ships the helper module, but converted workbooks run there only once Collabora sends the initialization script ([section 7](#7-cells)).

## 9. How answers are checked

**No single reference is right everywhere**, so there are three, in this order:

1. **Excel's saved answers.** A workbook stores the last result of every cell, so the user's own file can be checked at the moment of conversion, with no macro run.
   - **`.xlsm`:** read from the file itself (a zip of XML, standard library only), as long as the workbook has not been changed since it was opened. LibreOffice's own copy is not enough: with macros off it kept 689 of 950 such answers in ordinary cells and lost the rest, among them filled-down formulas (`t="shared"` in the file) and cells that depend on an array formula or on `TODAY()`.
   - They count as Excel's only when Excel wrote the file (`docProps/app.xml`).
   - **Any other file, or a workbook that was changed since:** the answer the cell shows now. With macros on that is LibreOffice Basic's. A cell that shows an error has no answer to compare with; in an `.xls` file with macros off that is all of them, because LibreOffice drops them on loading.
   - **Equal** means the same kind (number, text, error) and, for numbers, a difference of at most 1e-9 times the value, or 1e-9 for values below 1. One cell that differs means the function stays VBA, and so do the functions that call it.
2. **LibreOffice Basic** running the original on generated inputs (`Option VBASupport 1`, LibreOffice 25.2 or newer). For the test suite, not for users' files. Of 199 small probes in 26.8.3, about **40 did not do what Microsoft documents**. It gives 4 for `-2 ^ 2`, never overflows an `Integer`, shares an array on `b = a`, compares `"10" < 9` as text, accepts a negative length in `Mid`, and reads `nn` in `Format` as a weekday. A list of these is kept beside the test, each with the documented answer and its source, so that a match with Basic is not taken as proof there.
3. **Worked examples from xlib** (`=SubstrFind("One Two Three", "NE ", " THR") -> "#VALUE!"`), written by the author from Excel.

**Files that may go into the repo:** VBA written for the tests, and xlib, which is under the MIT license, with its notice. AllenMattson/VBA and Vitosh/VBA_personal have no license and concise-excel-vba is CC BY 4.0. Those and the Enron files are only downloaded to measure. The Enron files are other people's mail attachments.

## 10. Pull requests

Stacked, each with its tests. Percentages are of the public functions that qualify. Those for PR 5 to 7 add up the first reason the prototype gave for each refusal. A function can have a second reason, so they are upper limits.

| # | What | Measured by | Stop if |
|---|---|---|---|
| 1 | **Read and report** (built). `plugin/calc/vba_import/`: get the modules (`survey.py`), parse (`parser.py`, `nodes.py`), list each function with the cells that call it and what stops it from being converted (`scope.py`). | Reads 99% of the functions in the samples | below 95% |
| 2 | **Translate** (built: `translate.py`, `kinds.py`, `flow.py`, `plugin/scripting/vba.py`). Types, the door, arithmetic, comparison, `If`, `Select Case`, loops, one-dimensional arrays, common text, number and date functions, `vba.py`. No menu yet. | 54% translated; the table in section 6 as tests; Basic and xlib agree | a quiet difference turns up that is neither a rule nor on the list of accepted ones, and cannot be made one |
| 3 | **Cells** (built: `convert.py`, `saved_answers.py`, `dialog.py`). Replace calls, store the script, compare with saved answers, menu item, report. First version for users. | First test: saved answers are read from an `.xlsm`, filled-down formulas included. Then a real `=PY()` cell through the initialization script, and a wrong translation planted in the test is caught | saved answers cannot be read reliably |
| 4 | **Range arguments** (built: `ranges.py`) read for their values, also `As Object`. | 57% translated; Enron: 168,000 of 268,000 cells | |
| 4b | **Four worksheet functions** (built, in `kinds.py`): `NormSDist`, `Ln`, `Max` and `IsNumber`, called through `Application` or `WorksheetFunction`. They become `statistics.NormalDist().cdf`, `math.log`, `max` and `type(x) in (int, float)`. | 58% translated; Enron: 206,000 of 268,000 cells | |
| 5 | **More language:** `ParamArray`, arrays in a `Variant`, two dimensions, the `Mid` statement, `IsMissing`, omitted arguments. | At most 80% | it adds less than 10 points |
| 6 | **`Option Compare Text`, `On Error GoTo`, `CVErr`** | At most 91% | |
| 7 | **`Format`** with a fixed code, through `number_format.py`; codes where VBA and Calc differ (`nn`, `q`, `@`, named formats) translated or refused. | At most 94%; the last 6% change between runs | |

The plan stops after 4b until it is decided what comes next. In the Enron files, everything in PR 5 to 7 together would add about 6,000 cells to the 206,000 ([section 11](#11-later-which-missing-office-calls-block-the-most)).

## 11. Later: which missing Office calls block the most

For choosing API additions. "Only this" counts functions that would be convertible if that one thing existed. A function can need several. This table is from before 4b.

| Missing | Enron, called from cells (87 skipped): needs / only this | Three collections (500 skipped): needs / only this | xlib (129 skipped): needs / only this |
|---|---:|---:|---:|
| Reading cells or sheets that were not passed in | 64 / 63 | 159 / 87 | 47 / 2 |
| Excel worksheet functions from VBA (`Application.NormSDist`) | 13 / 11 | 64 / 43 | 0 / 0 |
| Windows API and DLL calls | 7 / 5 | 43 / 15 | 0 / 0 |
| Files, folders, environment | 0 / 0 | 53 / 35 | 52 / 7 |
| Message and input boxes | 0 / 0 | 72 / 19 | 0 / 0 |
| `Dictionary` and `Collection` | 0 / 0 | 51 / 15 | 10 / 9 |
| Web pages and requests | 0 / 0 | 38 / 12 | 10 / 3 |
| Regular expressions | 0 / 0 | 26 / 4 | 35 / 31 |
| Facts about Excel or the calling cell | 1 / 0 | 27 / 10 | 38 / 0 |
| Module variables, classes, own types (language, not an API) | 4 / 0 | 168 / 49 | 21 / 2 |

The same for the 62,000 Enron cells that stay VBA after 4b, by the number of cells:

| Missing | Cells that need it | Only this |
|---|---:|---:|
| Reading cells or sheets that were not passed in | 33,900 | 30,400 |
| More of the language (PR 5 to 7, module variables, `GoTo`) | 19,500 | 6,000 |
| Excel worksheet functions | 17,000 | 0 |
| DLL calls | 8,300 | 100 |

**Reading this list:**

- **More worksheet functions are the cheapest.** The four most used are built. The next in public code are `Match`, `Min`, `Substitute`, `Transpose`, `Sum` and `Average`, mostly on a whole range. `calc.*` already has them; it would have to ship in the compute bundle, or the few be added to `vba.py`.
- **Reading other cells unlocks the most functions and is the hard one.** A cell read inside the function is not an argument, so Calc does not know to recalculate when it changes. The safe form passes the sheet range as an extra argument, which works only when the address is fixed in the code.
- `Dictionary`, `Collection` and regular expressions need no Office at all. Python has them, and they are language work like PR 5.

## 12. Not known yet

- **How common this is today.** The only large sample is from 2002 and from one company. Customer files would answer it better.
- **A few answers only Excel can give.** Running this once in Excel's Immediate window or a module settles them. Until then the plan refuses or gives an error, so nothing waits for it:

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
  End Sub
  ```

  - `Round(2.675, 2)` is 2.67 if VBA rounds the stored number and 2.68 if it multiplies by 100 first.
  - `For i = 1 To 2.6` with `i As Long` runs three times if the end is rounded to the counter's type, as the translation does, and twice if not.
  - An untyped argument holding text and compared with a number: Microsoft's page says `"Blue" = 0` is an error. xlib depends on it being false, and its examples show that. When an argument is compared with both text and numbers, the plan follows xlib for text that is not a number and gives an error for numeric text. When it is only used as a number, text is an error at the door.
  - A cell number with decimals, `r(2.5)`: LibreOffice Basic reads the third cell, and `CLng(2.5)` is 2.
  - Numbers below 0.0001 turned into text are an error until the second line is known.
- **Speed.** Each converted call is one `=PY()` evaluation, and takes about 7 milliseconds: 1,200 cells took 9 seconds to compare and 9 to convert. The busiest Enron workbooks have over 10,000 such cells, so about a minute for each.

**Sources.** Microsoft: [comparison operators](https://learn.microsoft.com/en-us/openspecs/microsoft_general_purpose_programming_languages/ms-vbal/f8acd631-55c1-4199-bc1e-022aaab6d9c8) in the VBA language specification and [operator precedence](https://learn.microsoft.com/en-us/office/vba/Language/Reference/User-Interface-Help/operator-precedence). Measured on 2026-12-21 with LibreOffice 26.8.3 and `master` at a51f611.
