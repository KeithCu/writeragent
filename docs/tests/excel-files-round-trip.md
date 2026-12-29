# Excel files: read-then-write round trips

An assistant that reads cells and sends the same content back should leave the workbook looking and calculating the same. This test does exactly that with Calc's two main tools on real workbooks saved by Excel, and compares the workbook before and after. It tests WriterAgent's own reading and writing; LibreOffice is taken to be right, so whatever it changes when it opens an `.xlsx` doesn't count.

[Word files](word-files-round-trip.md) have the same test for Writer. [Document fuzzing](document-fuzzing.md) makes real edits, where something does change.

## How it works

[`tests/calc/test_excel_files_uno.py`](../../tests/calc/test_excel_files_uno.py) opens a copy of each file in LibreOffice and keeps it open for three rounds:

| Round | What it reads and writes back | Why |
|---|---|---|
| Blocks | every block of 8 columns by 10 rows that holds something | the size a model gets back in full from one read |
| Single cells | up to about two dozen cells on each sheet, alone: the first of each type, look and mix of formatted words, cells with a comment, and text that looks like a number or a formula | a block write and a one-cell write take different paths |
| Filled formulas | the first formula of each column where Excel had filled one formula down, written over that whole column part (about 40 rows at most) | it should give Excel's own formulas back |

Before the first round and after each one, the workbook snapshot of the fuzzer ([`tests/edit_checks/calc.py`](../../tests/edit_checks/calc.py)) records every sheet: values, formulas, types, fonts, fills, borders and number formats, words formatted on their own, links, comments, merged cells, column widths, hidden rows, conditional formatting, validation, names, charts, pivot tables, filters and protection. The two are then compared. Results of formulas are left out, because `TODAY` and `RAND` move by themselves; the formulas are in.

### The APIs it exercises

| Direction | Tool | What it does |
|---|---|---|
| Read | `read_range` | gives rows of values, plus the formulas, and marks text that would read as something else, such as `'007` or `'=x` ([`inspector.py`](../../plugin/calc/inspector.py)) |
| Write | `write_range` with rows | works out for each value whether it is a number, date, text or formula, and leaves a cell alone when it already holds that ([`manipulator.py`](../../plugin/calc/manipulator.py)) |
| Write | `write_range` with one formula over a range | fills it down with its references moved ([`formula_fill.py`](../../plugin/calc/formula_fill.py)) |

A small workbook built in code makes the same trip on every pull request, together with a check that a lost link is noticed.

## The Excel files

264 workbooks from 171 public GitHub repositories, at most three from each, found by searching for everyday kinds of spreadsheets: budgets, invoices, timesheets, gradebooks, sales dashboards, company valuations, inventory lists, Gantt charts, risk registers, surveys, engineering and statistics sheets. All were last saved by Excel. A few are in Chinese, Russian and other languages.

They hold 1,042 sheets and about 177,000 formulas. Files that have each thing:

| In the file | Files | In the file | Files |
|---|---|---|---|
| formulas | 203 | words formatted on their own in a cell | 42 |
| merged cells | 132 | validation lists | 39 |
| names | 119 | array formulas | 35 |
| charts | 99 | comments | 27 |
| conditional formatting | 76 | filters | 24 |
| tables | 60 | protected sheets | 17 |
| pivot tables | 56 | links | 16 |

The run of December 27, 2026, in LibreOffice 26.8.3, made 16,709 block writes, 8,512 single-cell writes and 4,455 formula fills. 252 files came back unchanged. 11 were too big to compare. One has an array formula that LibreOffice can't read when it opens the file, and it changed. In 17 files the tool turned some writes down, nearly always because the sheet is protected.

The first run, a few days earlier, showed a change in 102 files. Things it found that small made-up sheets had missed: bold words inside a cell, comments and links that a write removed, long IDs that lost digits, and Excel's `FILTER` and `UNIQUE` formulas that turned into fixed values.

The set has only two files where a filter hides rows, so it says little about those. Nothing is saved back to `.xlsx` here; the fuzzer does that on its own workbook.

## Run it on your own files

```bash
WRITERAGENT_EXCEL_FILES=~/excel-files make test-uno-full FILTER=tests/calc/test_excel_files_uno.py
```

```text
budget.xlsx 31 blocks: same
budget.xlsx 60 single cells: same
budget.xlsx 29 filled formulas: same
```

| Outcome | Meaning |
|---|---|
| `same` | Nothing changed. |
| `VISIBLE` | Something changed; the line lists the cells with the value before and after. |
| `refused` | The tool turned a write down with a planned code, such as `CELLS_PROTECTED`. |
| `FAILED` | An error the tool did not plan for. |
| `too big` | A sheet goes past 256 columns or 2,000 rows, the limit of the comparison. |

The test fails on `VISIBLE` and `FAILED`. Only copies are opened. Keep the files out of the repository unless their license allows it.

## Ideas for later

Other pairs in Calc that read something and write it back:

| Pair | Worth a round trip? |
|---|---|
| Values to Python and back: a `=PY()` that returns the range it was given ([`payload_codec.py`](../../plugin/scripting/payload_codec.py)) | **Yes.** It is WriterAgent's own format, used by every `=PY()`. Its tests use made-up grids; real sheets bring odd dates, errors, blanks and mixed columns. |
| Charts (`chart_get_info`, `chart_upsert`) | **Yes.** 99 of the files have one. Sending a chart's own title, type and axis titles back should change nothing, and charts have many properties to lose. |
| Conditional formatting (`conditional_formatting_list`, then `_remove` and `_add`) | **Maybe.** 76 files have rules. The list gives the style by name, so what the add tool can't express is what this would show. |
| Names (`named_range_get_info`, `named_range_edit`) | **Cheap.** One name, one formula text, 119 files. |
| Excel's own Python cells, to `=PY()` and back ([`excel_py_convert`](../../plugin/calc/excel_py_convert/)) | **Exists.** `make excel-py-roundtrip` runs it over a folder of sample workbooks. |
| Filters and comments | **Hardly.** Little to lose, few files, and the fuzzer edits them. |
| `insert_html` | **No.** Nothing reads cells back as HTML. |

### Open

- `[eng S many]` Send every sheet of the real Excel files through a `=PY()` that returns its input, and compare the values.
- `[eng S many]` Send each chart's and each name's own settings back in the real Excel files and expect no change.
- `[eng M many]` Run the in-repo fuzzer on the real Excel files with `run.py --files --app calc` or `--app calc-random`. The chains so far used throwaway scripts; see Document fuzzing.
- `[eng S few]` Add files where a filter hides rows; the set has two.
- `[feature S many]` Accept whole columns and rows such as `B:B` and `3:3` in the Calc tools, which answer "Invalid start cell address" today; `B1:B1048576` works.
