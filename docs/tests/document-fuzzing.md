# Document fuzzing (`tests/edit_checks/`)

This is the fuzzer for edits in Writer, Calc, Impress and Draw. It makes changes with WriterAgent's own tools, one at a time, in long random chains or on real files, and after each change asks: did it happen, and did **only** that happen? The code calls one such change an *edit check*.

| Check | Question |
|---|---|
| `landed` | Is the change there? |
| `neighbours` | Is everything else as it was? |
| `save` | Does it survive saving and reopening, in LibreOffice's own format and in Microsoft's? |
| `undo` | Is it one undo step, and does Undo bring the old document back? Calc also checks that formula results are not stale, and compares after each undone edit. Undo of Replace All can leave those results stale (LibreOffice `ScUndoReplace::Undo`, board issue 57). |
| `refused` | If the tool said no, did it leave the document alone and give a specific error code? |

The round trips of [Word files](word-files-round-trip.md) and [Excel files](excel-files-round-trip.md) are the simpler relative: they write the same content back, so nothing at all may change. [Compute fuzzing](compute-fuzzing.md) covers the compute service, which has no document. [Chat and script editor fuzzing](chat-and-editor-fuzzing.md) covers the sidebar and the script window.

## How it works

1. An **edit** (`Action`) looks at a snapshot of the document and picks a target with a seeded random generator, such as a word, a cell range or a slide. It returns the tool call, what that call may change (`allowed`) and how to see that it worked (`landed`). When the document has no target for it, it is skipped.
2. The **tool** runs as it would for a model, through WriterAgent's tool registry.
3. A second **snapshot** is compared with the first. A snapshot holds everything the checks can see: text and its looks, styles, tables, pictures, shapes, charts, headers, notes, comments, names, slide layouts and more.
4. The document is **saved and reopened** in both formats. What LibreOffice changes when it saves the untouched document is measured first and doesn't count. When an edit changes a page property, the saved file must hold the same new value.
5. **Undo** runs until the document should be back where it started, and is compared again. Calc chains compare after every undone edit with the state before that edit, and stop at the first Undo that differs.

Whether the checks can be trusted is tested too: faults are planted on purpose, such as doing the edit twice, in the wrong place or with an extra undo step, and each must be caught. `blind_spots.py` changes the properties of Writer's objects one by one and lists those a snapshot doesn't notice.

### What it can edit

| | Edits |
|---|---|
| Writer | 207: text through `apply_content`, tables, styles, pages, headers, notes, fields, indexes, sections, comments |
| Calc | 98: cells, formulas, sorting, rows and columns, sheets, filters, names, pivot tables, conditional formatting, comments |
| Impress and Draw | 66 and 22: slides, layouts, masters, designs, notes, transitions, footers, shapes, tables |
| [Objects](#objects), all four | about 340: shapes, pictures, charts, frames, form fields, formulas, document properties |

A plain unit test ([`test_guard.py`](../../tests/edit_checks/test_guard.py)) fails when a tool that changes documents has no edit and isn't on the list of those left out with a reason.

## Running it

`run.py` needs a Python that has `uno`. It starts its own LibreOffices and never touches yours. After `.venv/bin/python tests/edit_checks/run.py`:

| To run | Options |
|---|---|
| Every edit once | `--each` (Writer), or with `--app calc`, `impress` or `draw` |
| Every edit of objects | `--each --app writer-objects` (or `calc-`, `impress-`, `draw-objects`) |
| Pairs, or a sequence of your own | `--pairs`, or `--actions "write_value,sort_range"` |
| [Random chains](#random-chains), each failure cut down | `--chains 100 --length 10-10 --shrink` |
| Your own Writer files | `--files /path/to/docs --each` |
| Everyday Calc workbooks, random targets | `--app calc-random` (budget), or `--workbook ledger` or `--workbook mixed` |
| Your own Calc files | `--files /path/to/books --app calc-random --each` |
| [Built documents](#built-documents) | `--each --recipes all` |
| The [combination map](#combination-map) | `--map pairs` (or `triples`, `all`) |
| The same change [in two ways](#two-ways-to-make-the-same-change) | `--two-ways` |
| What the snapshots don't notice | not `run.py` but `python -m tests.edit_checks.blind_spots` |

Useful with all of them: `--workers 4`, `--known` (leave out known failures), `--timeout SEC` for one chain, and `--out FILE`, then `--summary FILE`. `--seed N` gives other targets, except with `--two-ways`, which draws nothing. A failure prints the shortest command that replays it.

The checks run inside LibreOffice, which is [many times faster](document-fuzzing-speed.md) than over its connection. A crash or a hang costs that one chain, and the next runs in a new LibreOffice. `--urp` goes over the connection instead, for bugs that only happen there; add it to a replay command when the failing run used it.

**Where it runs by itself.** The `*_uno.py` suites here run in the [nightly workflow](../../.github/workflows/nightly-uno.yml), not on pull requests, because they take too long (about 37 minutes on 3 parallel workers; the four full object-edit suites take 3–9 minutes each). They include every object edit alone in all four apps, saved and reopened in the native and the Office format. The plain unit tests beside them run on every pull request. The long runs are started by hand.

## What was run

From December 25 to 28, 2026, in LibreOffice 26.8.3, with Track Changes off:

| Run | Size |
|---|---|
| Every edit alone, in all four apps | about 390, then about 340 on objects |
| Pairs | 676 in Writer, 222 in Calc, 94 in Impress |
| Combination map | every pair (146) and every group of three (1,056) |
| Random chains on built documents | about 380 chains of 3 to 50 edits, and about 350 with charts, shapes and form fields |
| Random chains on 89 real Word files | about 700 chains of 2 to 50 edits, and about 90 with charts, shapes and form fields |
| Headers, footers and table cells of about 230 real Word files, alone, in chains and at the edges of formatted words | about 7,600 edits, [described with the Word files](word-files-round-trip.md#headers-footers-and-table-cells) |
| Chart edits on 39 real Excel files | about 1,000 |
| Long chains on three everyday workbooks (below) | 616 of 10, 20 and 50 edits, and about 190 with charts, shapes, pictures, form fields and the rarer edits |
| The same chains on real Excel files | 339 of 10 edits on 193 files, 80 of 20 on the 80 smallest, and 40 of 20 with charts, shapes and the rarer edits |
| Two ways, same result | 904 cases in Writer, 386 in Calc, 174 on slides |
| Results worked out in Python instead of the five checks, on made-up documents and 164 real Word, Excel and PowerPoint files | about 11,000 edits, with throwaway scripts that are not in the repository |

What it is good at finding, going by those runs:

- **Damage beside the edit:** a watermark lost when a header was rewritten, a bullet or page break gone next to new text, a table that merged with its neighbor.
- **Undo:** edits that left no step, several steps, or one that didn't bring everything back. These turned up in every app, and mostly in chains.
- **Quietly wrong numbers:** a copied sheet whose formulas still pointed at the old one, totals after a deleted row.
- **Wrong answers:** a tool that said "ok" although nothing, or only part, was done.
- **Crashes**, nearly all in LibreOffice itself.

Most failures in the long chains were false alarms: page and list numbers that rightly move, rounding, and what LibreOffice changes when it saves. Each one was built into the checks. When a run fails now, it may also be a bug of LibreOffice's own. The usual ones are extra undo steps ("Sort shapes", "Change style"), comment replies, connector sizes and chart titles that change on saving, and crashes on Undo of a grouped Word text box or a new slide table.

**The Calc chains.** The basic workbook is small and most of its edits aim at fixed cells, which shows what a tool does wrong by itself and little of what goes wrong on an ordinary sheet. So these chains had workbooks of their own: a household budget with totals, shares and a sheet of rates, a list of orders with a filter, a dropdown and a report, and one with everything awkward in it (quotes in sheet names, text numbers, an array formula, merged cells, hidden rows). Every edit drew its target anywhere on any sheet, and its expected result was worked out from the snapshot before it. Those scripts had two more checks: after each edit everything is calculated again, and a cell that then changes had been showing an old number; and what a chart shows is held against its cells. The first is now part of every Calc run of `run.py` (reported under `neighbours` after an edit, under `undo` while undoing); the second is not in the repository yet. The real files are the smaller ones of the [Excel round trip](excel-files-round-trip.md#the-excel-files).

What they were good at:

- **Formulas that change without a word**, after Replace, after filling one down whose names look like cells (`Q1_Sales`), or on a sheet that was moved.
- **A right value that shows wrong**, such as a number in a cell that held TRUE before.
- **Ordinary things in the way of an edit**: a total row in a sort, rows hidden by a filter, merged cells, pivot tables, one protected sheet. The tool said "ok", or gave an error that explained nothing.
- **Undo after several steps** in LibreOffice itself, mostly after deleting a sheet or sorting.

Cut down, nearly every bug of WriterAgent's needed one edit on the right cell, not a long chain. LibreOffice's own mostly took two or three steps. So varied workbooks and random targets matter more than length, and chains of 10 are enough for WriterAgent. The real files added what nobody thinks of putting in a test: names, tables and pivot tables as people make them.

## What isn't covered

- **Track Changes.** Every run has it off, and the tracking tools have no edits.
- **Impress and Draw beyond their basic document.** Built documents, the combination map and two ways are for Writer only. Calc has everyday workbooks (`--app calc-random`) and `--files` for `.xlsx`.
- **All pairs**, and the whole combination map (`--map all`), have not been run.
- **Redo after cell and sheet edits in Calc.** The Calc chains left it out, because LibreOffice crashes on it too often to compare anything. Only the object edits (`--app calc-objects`) include Redo.
- **Large workbooks.** The Calc chains stopped at files with 4,000 filled or formatted cells, which leaves out 71 of the 264 real ones, because every edit compares the whole workbook.
- **Blank cells outside a sheet's used area**, and the properties `blind_spots.py` leaves out, each group with its reason. Random Calc inserts stay inside the used area, and a clear or block write that would leave a formatted blank outside it is skipped.
- **Microsoft Office.** Nothing opens a saved file in Word, Excel or PowerPoint.
- **Mouse, keyboard, fonts and how a page looks.**

## Ideas for later

### Open

- `[eng M many]` Bring the checks against results worked out in Python into the repository, for text, tables, Calc values and slides, with Undo and Redo.
- `[eng M many]` Run everything a second time with Track Changes on once plain edits stay quiet, with one more check: after Reject All the document reads as it did before.
- `[eng M many]` Built documents, the combination map and two ways for Calc and Impress; so far two ways was tried there by hand.
- `[eng S many]` In Calc, compare the text a cell shows with what its value should look like in its format. A number that shows as TRUE was found by luck, in a saved file.
- `[eng S many]` In Calc, hold what a chart shows against its cells after each edit.
- `[eng M many]` Edits on Excel tables: rows added below one, a renamed column header, a formula with `[#This Row]`. The chains met tables only where a real file had one.
- `[eng M few]` Pivot tables and array formulas as targets of the Calc chains on other workbooks, not only as things in the way.
- `[eng M few]` Chains on large workbooks, comparing only the sheets that an edit can reach.
- `[eng S few]` Redo after cell and sheet edits in Calc, once LibreOffice stops crashing on it.
- `[eng S many]` Spend a run on the tools whose files changed since the last one, with a record of which lines ran, so new code gets the most tries.
- `[eng S few]` Run the pairs that were never run: all edits within one area, then `--map all`.

## The kinds of runs

### Random chains

They find bugs that need several edits, and damage that builds up.

- Each chain picks a random half of the edits and draws only from those, so common ones don't hide rare ones. In Writer it also builds its own random document; Calc, Impress and Draw use the basic one, `--app calc-random` uses the chosen everyday workbook, and `--files` uses each file.
- A chain's seed comes from `--seed` and its number, so chain 57 is the same in a run of 60 as in a run of 1,000. Each edit draws from its own generator, so taking one out leaves the choices of the others as they are.
- A failing chain runs once more on a new document. If it doesn't fail again it is marked `flaky` and doesn't fail the run. Crashes and timeouts always count. The timeout is for the whole chain (120 seconds), so raise it for long ones.
- `--shrink` takes the shortest chain of each kind of failure and drops edits, then parts of the document, as long as the same failure stays, for at most 40 tries. Other failures it meets on the way are listed, not followed.

### Your own files

`--files` takes one `.docx`, `.doc`, `.odt` or `.rtf` file or a folder of them, or with `--app calc` or `--app calc-random` one `.xlsx` or a folder of them. Each is copied first, and the original is never opened. Files that can't be opened are listed as `unusable`, and the run goes on. Every Writer file gets tags for what it holds, such as `tables`, `lists` or `footnotes`; `--tag lists` runs only those, and `--summary` shows for each failure how many files it hit, the smallest one and the command to replay it. Keep real documents outside the repository.

### Built documents

[`recipes.py`](../../tests/edit_checks/recipes.py) builds Writer documents from a short list of parts, each a kind (18, such as a heading, list, table, picture or watermark) in a place (10, such as the body, a table cell, a header or a footnote). Every part gets words of its own, so an edit always has one clear target. `--recipe` takes a name, the JSON that a failure prints, or `random:SEED:SIZE`.

### Combination map

[`squares.py`](../../tests/edit_checks/squares.py) lists what can be tried where in Writer: 10 places, 13 kinds of content, 5 actions (before, after, replace, delete, restyle) and 8 surroundings, such as next to a table or in an empty document. `--map pairs` runs the fewest squares that cover every combination of two, `triples` of three. Squares that can't exist, or that a tool refuses on purpose, are marked as such. `--square place/content/action/surroundings` runs one, and `--map-report FILE...` prints a grid of the results.

### Two ways to make the same change

The five checks see whether an edit broke something, not whether the result is what was asked for. [`two_ways.py`](../../tests/edit_checks/two_ways.py) shows that without expected results written by hand. It makes the same change in two ways and compares:

- **The same place in two calls:** text after one paragraph equals text before the next.
- **What was asked for is there:** the bold, size, color, style or list in the HTML shows on those words, whatever stands beside them.
- **The same content anywhere:** new text in a table cell, header, frame or footnote looks as it does in the body.

`--case NAME` runs one of them.

### Objects

[`object_actions.py`](../../tests/edit_checks/object_actions.py) edits shapes, pictures, charts, frames, form fields, formulas and document properties, each written once for all four apps. [`object_snapshot.py`](../../tests/edit_checks/object_snapshot.py) reads every object on top of the app's own snapshot, so an edit can name the one property it may change. [`saved_shapes.py`](../../tests/edit_checks/saved_shapes.py) leaves out what LibreOffice changes about an untouched shape on saving. Chart edits hang over the connection, so run them without `--urp`.

## Adding an edit

1. Write an `Action` in the module of its area (below). Take the target from the snapshot, with the generator it is given.
2. Say in `allowed` what may change, as narrowly as you can, and in `landed` how to see it.
3. A tool that is left out on purpose goes into `LEFT_OUT` with its reason. An edit that fails today goes into the app's known failures with its reason; it is reported as `XPASS`, and has to be removed, once it passes. A known save failure names its format, such as `save.docx`, so a new failure in the other format still shows. The sorted classification of those tables lives in [`KNOWN_FAILURES.md`](../../tests/edit_checks/KNOWN_FAILURES.md). `--app calc-random --each` does not treat a passing random draw as `XPASS`, because that draw may miss a known Undo bug.
4. A new check needs a planted fault that it catches, in the app's `*_faults.py`.

When a failure is LibreOffice's doing, allow exactly that in the comparison, and write the reason and the place in its source in a comment there. Those comments are the list of what each check allows: [`writer.py`](../../tests/edit_checks/writer.py), [`calc.py`](../../tests/edit_checks/calc.py) and [`impress.py`](../../tests/edit_checks/impress.py).

## The files

| | |
|---|---|
| [`core.py`](../../tests/edit_checks/core.py) | the five checks, for any app |
| [`run.py`](../../tests/edit_checks/run.py), [`inproc_worker.py`](../../tests/edit_checks/inproc_worker.py) | the command, and the part that runs inside LibreOffice |
| [`runner.py`](../../tests/edit_checks/runner.py) | what the nightly suites call; `run_generic_faults_smoke` checks one action per generic fault on each registered app; `main(["--faults"])` runs the planted faults |
| [`chains.py`](../../tests/edit_checks/chains.py), [`shrink.py`](../../tests/edit_checks/shrink.py), `recipes.py`, `squares.py`, `two_ways.py` | the kinds of runs above |
| [`saved_files.py`](../../tests/edit_checks/saved_files.py) | a second reader for saved Office files, without LibreOffice |
| [`generic_faults.py`](../../tests/edit_checks/generic_faults.py), `faults.py`, `calc_faults.py`, `impress_faults.py` | planted faults |
| `writer.py`, `calc.py`, `impress.py` | each app's snapshot, comparison and basic document |
| [`calc_workbooks.py`](../../tests/edit_checks/calc_workbooks.py), [`calc_random.py`](../../tests/edit_checks/calc_random.py) | everyday Calc workbooks, and edits whose target is drawn from the snapshot |
| `writer_actions.py`, `text.py`, `tables.py`, `styles.py`, `pages.py`, `notes.py`, `sections.py`, `comments.py`; `calc_actions.py`; `impress_actions.py` | the edits; [`writer_catalog.py`](../../tests/edit_checks/writer_catalog.py) says which Writer ones run nightly |

Each has its unit tests beside it as `test_<module>.py`, which need no LibreOffice, and its native ones as `test_…_uno.py`. One native suite alone: `make test-uno-full FILTER=tests/edit_checks/test_calc_edit_checks_uno.py`.
