# Edit checks (`tests/edit_checks/`)

`tests/edit_checks/` judges single tool edits and short edit chains across five invariants so tests notice collateral damage outside the targeted spot, not just whether the requested text appeared.

## Layout

- [`tests/edit_checks/core.py`](../../tests/edit_checks/core.py) — App-independent types (`Action`, `Call`, `App`, `Failure`) and `check_edits(ctx, doc, app, actions, seed)`. Free of Writer-only assumptions so Calc and Draw adapters can share the same engine.
- [`tests/edit_checks/writer.py`](../../tests/edit_checks/writer.py) — `WRITER_APP`, `Allowed(replaced, added, removed, parts)`, false-alarm normalisations built on [`tests/writer/roundtrip.py`](../../tests/writer/roundtrip.py) (`snapshot`, `visible`, `differences`) and [`tests/writer/doc_builders.py`](../../tests/writer/doc_builders.py) (`reloaded_as`, `reloaded_as_docx`), plus starter Writer actions.
- [`tests/edit_checks/faults.py`](../../tests/edit_checks/faults.py) — Planted post-edit faults simulating buggy tool side effects across every check.
- [`tests/edit_checks/test_edit_checks_uno.py`](../../tests/edit_checks/test_edit_checks_uno.py) — Native UNO suite running the starter actions, planted faults, and `KNOWN_FAILURES` classification (entries that start passing fail the test until removed).

## The five checks

1. **`landed`** — The tool returned `status == "ok"` and `Call.landed(before, after)` holds.
2. **`neighbours`** — Nothing outside `Call.allowed` changed from the snapshot before the edit.
3. **`save`** — Saving and reopening (`.odt` and `.docx` for Writer) preserves the open document's added/removed block structure and edited block texts, while every untouched block and part matches the unedited document saved in the same format.
4. **`undo`** — Each edit records one undo step (restarting from the post-edit state when the tool explicitly reports that a page-style toggle cleared LibreOffice's undo stack), and undoing them all restores the baseline snapshot.
5. **`refused`** — Any tool error leaves the document and undo stack untouched and carries a specific error code rather than `TOOL_EXECUTION_ERROR`.
