# Excel files: read-then-write round trips

If an assistant reads cells and writes the same content back, the workbook should look and calculate the same. This page is about that check for Calc's `read_range` and `write_range` on real workbooks saved by Excel: what it found, what was fixed, and how to run it on your own files. [Word files](word-files-round-trip.md) have the same check for Writer, and [edit checks](edit-checks.md) judge real edits.

## What 264 real Excel files showed

On December 24, 2026, the check ran over 264 workbooks from 171 public GitHub repositories (budgets, dashboards, gradebooks, finance models, risk registers, templates), in LibreOffice 26.8.3. In a copy of each file it wrote blocks of cells back, then single cells, then one formula filled down where Excel had filled it down, and then copied each sheet's content to a new sheet. The open workbook was compared before and after, so what LibreOffice changes when it opens an `.xlsx` doesn't count.

262 files could be compared, and 102 of them had a change that a reader or a formula would notice. A file can have several:

| What happened | Files | Fix |
|---|---|---|
| Words with their own formatting in a cell lost it (bold, color, superscript) | 40 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| An array formula, or Excel's `FILTER`, `UNIQUE` and `SEQUENCE`, turned into fixed values | 34 | [#4922](https://github.com/KeithCu/writeragent/pull/4922) |
| A number kept as text turned into a number; long IDs lost digits | 22 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| A cell comment was deleted | 16 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| A link in a cell was lost | 16 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| Writing part of an array formula emptied the rest of it | 13 | [#4922](https://github.com/KeithCu/writeragent/pull/4922) |
| Text that starts with `=` turned into a formula, often an error | 5 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| A time hidden behind a date format was dropped, or fractions of a second were cut | 5 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |
| Text that looks like a date turned into a date | 3 | [#4919](https://github.com/KeithCu/writeragent/pull/4919) |

Two finds beside the count:

- **Protected sheets and read-only workbooks (17 files):** locked cells were overwritten when the block had a blank cell; otherwise the tool showed a bare LibreOffice error, or said "ok" and changed nothing. It now refuses with `CELLS_PROTECTED` or `READ_ONLY` ([#4918](https://github.com/KeithCu/writeragent/pull/4918)).
- **Filtered sheets (both files with an active filter):** a copy left out the hidden rows and still reported all of them as copied. It still leaves them out, as Excel and Calc do, and now says so ([#4916](https://github.com/KeithCu/writeragent/pull/4916)).

Fonts, fills, borders, merged cells, column widths, hidden rows, conditional formatting, validation, names and charts all stayed as they were.

### With all four fixes

On December 27 the test now in the repository ran over the same 264 files: 16,709 blocks, 8,512 single cells and 4,455 filled-down formulas.

| Result | Files |
|---|---|
| Nothing changed | 252 |
| A change | 1 |
| Too big to compare (more than 2,000 rows) | 11 |

The one change is in a file with an array formula that LibreOffice can't read when it opens the file; it shows `Err:520` there before any write. In 17 files some writes were refused, nearly always because the sheet is protected. With the code from before the fixes, the same test shows the damage in all 18 damaged files it was tried on.

### Left alone

- Table formulas whose column title has a line break (2 files) break when they are typed in again, because LibreOffice can't read back its own text for them. An unchanged write leaves them alone.
- On a copied sheet, `GETPIVOTDATA` formulas show `#REF!`, because the pivot table isn't copied with them.

### Not checked

- Saving back to `.xlsx`. The [edit checks](edit-checks.md) save and reopen, on their own workbook.
- Only 2 files had an active filter, so the set says little about filtered sheets.
- Copying a sheet's content was part of the first run only; the test in the repository leaves it out.

## Run it on your own files

[`tests/calc/test_excel_files_uno.py`](../../tests/calc/test_excel_files_uno.py) runs over a folder of `.xlsx` files, and is skipped without the variable:

```bash
WRITERAGENT_EXCEL_FILES=~/excel-files make test-uno-full FILTER=tests/calc/test_excel_files_uno.py
```

For each file it writes back every block of 8 columns by 10 rows that holds something, then up to about two dozen cells of different kinds alone on each sheet, then the first formula of each column that is one formula filled down. Each of the three prints one line:

```text
budget.xlsx 31 blocks: same
budget.xlsx 60 single cells: same
budget.xlsx 29 filled formulas: same
```

| Outcome | Meaning |
|---|---|
| `same` | Nothing changed. |
| `VISIBLE` | Something changed; the line lists the cells with the value before and after. |
| `refused` | The tool turned a write down with a planned code, such as `CELLS_PROTECTED`. The line has the number of writes and the first place. |
| `FAILED` | An error the tool did not plan for. |
| `too big` | A sheet goes past 256 columns or 2,000 rows, the limit of the comparison. |

The test fails on `VISIBLE` and `FAILED`. Results of formulas are not compared, because `TODAY` and `RAND` move by themselves; the formulas are. The originals are never opened, only copies. Keep the files out of the repository unless their license allows it.

The comparison is the workbook snapshot of the edit checks ([`tests/edit_checks/calc.py`](../../tests/edit_checks/calc.py)).

## Ideas for later

### Open

- `[eng M many]` Make real edits in real Excel files with the [edit checks](edit-checks.md): `run.py --files` takes Writer documents only.
- `[eng S few]` Add files with an active filter, which the set hardly has, and compare a copied sheet with its original as the first run did.
- `[feature S many]` Accept whole columns and rows such as `B:B` and `3:3` in the Calc tools, which answer "Invalid start cell address" today; `B1:B1048576` works.
