# LibrePy and LibreHarper on their own in LibreOffice

LibrePy and LibreHarper ship a part of WriterAgent's code, but they start, register and quit in their own way. The unit tests check that nothing is missing from the two bundles. This run looked at what they can't show: each built extension installed alone in a fresh LibreOffice, used with mouse and keyboard, in random orders. Then the extensions were installed together.

Related: [the extension split](../scripting/librepy-split.md), [the grammar checker](../writer/grammar-checker-plan.md), [process and network failure fuzzing](failure-fuzzing.md), and the older [manual plan for LibrePy](../archive/librepy-manual-qa-plan.md).

## How it was done

The scripts were made for this run and aren't in the repository. What they need is little:

1. **The built extension.** `make build-core` and `make build-harper`, then `unopkg add` into an empty profile. The profile is copied for each start, so every session begins as a first start. unopkg refuses to run as root.
2. **A private screen.** Xvfb, a window manager and xdotool. The clicks and keys are real ones, so focus, menus and modal boxes behave as they do for a user.
3. **A way in.** UNO over a pipe reads cells, text and dialogs. A small macro in the profile runs Python inside soffice. Calls from outside arrive on a thread of their own, which isn't what a click does. So the scripts pass their work to `com.sun.star.awt.AsyncCallback`, which runs it on the main thread. Without that, some bugs hide and others are only the script's own.
4. **An answer that is known beforehand.** Each formula carries its own number, such as `result=[7101,7102] #n7101`, so what a cell has to show follows from its text. In Writer every typed word is unique and has to be there once.

For LibreHarper the real harper-ls ran, and the wavy lines were counted on a picture of the window. Sentences like "It is a old house." give exactly one short line, so the number of lines follows from the text.

## What was tried

On December 28, 2026, in LibreOffice 26.8 on Linux. The bugs below were seen on master `4f12db5`.

| Part | Sessions | What happened in them |
|---|---|---|
| LibrePy in Calc | about 100, 25 steps each | formulas of ten kinds typed, edited, copied, undone; data changed; rows moved; sheets copied; the editor, scripts, settings, the sidebar; session reset; Python child killed; save and reopen as .ods and .xlsx |
| LibrePy in Writer | about 90 | imported notebooks run, stopped and run from a cell; LaTeX; scripts; text analytics; typing in between; save and reopen |
| The script window with pywebview | about 25 | cells and scripts opened, typed, saved, left unsaved, closed; the window's process killed |
| LibreHarper in Writer | about 40, 30 steps each | typing at the end and in the middle, cut, paste, undo, up to three documents, harper-ls killed, save and reopen, the spelling dialog |

By hand, each once or a few times:

- every entry of the LibrePy menu in Calc, Writer, Draw and Impress, both converters, and a workbook with VBA functions
- a Python environment without NumPy, one without a window toolkit, and a path that doesn't exist
- quitting LibreOffice while a cell, a script, a notebook or a download runs
- changing the sheet while the cell editor is open: rows and sheets added and deleted, the document closed
- LibreHarper's first start with a download, without a network, with GitHub refusing, and with an outdated harper-ls
- emoji, combined accents and hard spaces before a mistake
- LibrePy, LibreHarper and WriterAgent installed in pairs, in both orders

## What it found

Little of it came from the random steps. Most came from looking at a plain situation that no test had: a new document closed again, two extensions installed, a formula filled down, a note typed under a notebook. These describe the build that was tested; the ones still there are under Open or in the linked docs. Some examples:

- All three extensions name their package `plugin`, and the first one loaded wins. LibreHarper installs beside LibrePy or WriterAgent without a message, and then one of them can fail to load. LibrePy and WriterAgent don't install together at all: unopkg stops with an error ([why](../scripting/librepy-split.md#coexistence-options)).
- A new spreadsheet counted as changed before the user did anything.
- Cells with the same code couldn't be told apart, so their spills kept old numbers ([still open](../calc/geometric-recalc-order.md#open)).
- Running a notebook again removed the user's text and tables below a cell.
- After harper-ls died, it was running again within a second, but some paragraphs kept no wavy lines until somebody edited them. Only the random sessions showed this.

What held up: killed Python children, quitting in the middle of work, the converters, saving and reopening, and the position of the wavy lines with any kind of character.

## Things to know for the next run

- Many failures were the script's own. Keys go to the wrong window right after a document opens. Writer capitalises the first word. A blank cell is NaN in `data`, so its sum is an error. `Text.getString()` can leave out tables. Two sessions that save to the same file look like a freeze, because one waits in the box about a locked document.
- A fragment under 15 characters, not counting spaces, without a full stop isn't grammar checked, by design.
- In a fresh profile with LibreHarper and WriterAgent, LibreOffice picks WriterAgent's proofreader for English, also while its grammar setting is off. A checker that was configured earlier stays first.
- The release build drops debug and info messages, so a quiet log says little. Look at the window.

## Open

- `[eng M few]` Put the session scripts into the repository as a run by hand, like the sidebar fuzzer, so that LibrePy.oxt and LibreHarper.oxt get random use before each release.
- `[eng S many]` Install LibreHarper beside LibrePy and beside WriterAgent in the nightly tests, in both orders, and create one service of each.
- `[eng S many]` After each random session, close the untouched documents and expect no question about saving.
- `[eng S few]` Look again if it shows up once more: LibreOffice aborted once in about 90 Writer sessions, right after Run All in a notebook. It didn't come back in directed tries.
- `[eng S few]` Run both extensions on Windows and macOS. Paths, the download and the script window differ there; only Linux was tried.
- `[eng S few]` Update an installed LibrePy or LibreHarper to a newer version while LibreOffice holds documents from the old one.
- `[eng S few]` Try LibrePy with a user interface in another language. Texts in dialogs were only looked at in English.
- `[eng S few]` Bring the wavy lines back after harper-ls restarts. The request to check again can arrive while Writer is still in the pass that found harper-ls dead, and is then lost.
- `[eng S few]` Keep a table below a notebook cell when the cell runs again. `clear_cell_output` doesn't stop at tables.
- `[feature S few]` Put a table result of Run Python Script on the selected cell. It lands one row below, because LibreOffice puts a pasted table there.
- `[feature S few]` Check short headings and list items with LibreHarper. The limit of 15 characters saves model requests and keeps half-typed text from being checked. Harper runs locally, so only the second reason applies to it.
