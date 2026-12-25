# Edit checks (`tests/edit_checks/`)

`tests/edit_checks/` judges single tool edits and short edit chains across five invariants so tests notice collateral damage outside the targeted spot, not just whether the requested text appeared.

## Layout

- [`tests/edit_checks/core.py`](../../tests/edit_checks/core.py) — App-independent types (`Action`, `Call`, `App`, `Failure`) and `check_edits(ctx, doc, app, actions, seed)`. Free of Writer-only assumptions so Calc and Draw adapters can share the same engine.
- [`tests/edit_checks/writer.py`](../../tests/edit_checks/writer.py) — `WRITER_APP`, `Allowed(replaced, added, removed, parts)`, false-alarm normalisations built on [`tests/writer/roundtrip.py`](../../tests/writer/roundtrip.py) (`snapshot`, `visible`, `visible_elements`, `differences`) and [`tests/writer/doc_builders.py`](../../tests/writer/doc_builders.py) (`reloaded_as`, `reloaded_as_docx`), plus starter Writer actions.
- [`tests/edit_checks/faults.py`](../../tests/edit_checks/faults.py) — Planted post-edit faults simulating buggy tool side effects across every check.
- [`tests/edit_checks/test_edit_checks_uno.py`](../../tests/edit_checks/test_edit_checks_uno.py) — Native UNO suite running the starter actions, planted faults, and `KNOWN_FAILURES` classification (entries that start passing fail the test until removed).

## The five checks

1. **`landed`** — The tool returned `status == "ok"` and `Call.landed(before, after)` holds. An unexpected refusal on a normal edit (`Call.expect_refused=False`, the default) fails `landed` with the error code and message, and an expected refusal (`Call.expect_refused=True`) that returns `ok` fails `landed` too.
2. **`neighbours`** — Nothing outside `Call.allowed` changed from the snapshot before the edit.
3. **`save`** — Saving and reopening (`.odt` and `.docx` for Writer) always runs after edits even if an earlier check failed (non-save planted faults may opt out with `check_save=False`). It compares the saved-file delta (`initial_saved -> final_saved`) against the open-document delta (`history[0] -> history[-1]`): untouched blocks and parts must match the unedited document saved in the same format so LibreOffice's own export losses do not count. For body blocks, headers/footers (independent of page style names), comments, and notes, added texts must match exactly when export left the removed block unchanged; when export already altered the removed block (for example merged tables, `Chapter` fields reloaded as `GetReference`, or flattened multiline comments), the delta is split into units (paragraphs, nameless table cells, notes, or comments), unchanged units are cancelled, and the removed-unit count and net new words must match. Added body blocks must also keep the same nearest preceding kept-block anchor (when export did not alter that anchor), and changes to any other part (`page`, `bookmarks`, `sections`, `frames`, `graphics`, `embedded`, `shapes`, `indexes`, `redlines`) must appear in the saved file.
4. **`undo`** — Each edit records one undo step (restarting from the post-edit state when the tool explicitly reports that a page-style toggle cleared LibreOffice's undo stack), and undoing them all restores the baseline snapshot.
5. **`refused`** — Any tool error (whether expected or unexpected) leaves the document and undo stack untouched and carries a specific error code rather than `TOOL_EXECUTION_ERROR`.
