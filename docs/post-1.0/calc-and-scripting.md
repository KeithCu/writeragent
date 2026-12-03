# Post-1.0: Calc and scripting

Deferred Calc, `=PY`, spill, and scripting items from the Nov 24 (`1124f`) and Nov 28–30 triage rounds.

## Calc helpers and formulas

- Remaining helper-parity wave in `FU-CALC-HELPERS-9` after the four rows already queued (audit task 8): domain and error codes still listed under 2315–2319, `ISEVEN`/`ISODD` of an error, lookup and text-function mismatches, blank-cell `str()` cases, and `@propagate_errors` on the remaining distribution helpers (rows 2339, 2340, 2343, 2469–2480, 2506–2509, 2518, minus the queued four).
- Shrink the Calc helper list only if the importer prototype is revived (non-Writer audit item 28).
- Importer parity under the AGENTS rule (wait for a failing cell or a report): `np.int64` in six emitters, `DATE` rollover, `ISBLANK` of a lone empty cell [2658, 2659, 2665]; restore upstream cells first [2660].
- A native array formula that reads its own empty-growth anchor is accepted and shows zeros (`FU-PY-ARRAY-3`).
- `PyFormula.parse` can swallow a trailing `+SUM(...)` or `+TAKE(...)` as part of one `=PY` call, and drop an unknown-function hint (`FU-PY-ARRAY-3` row 2454; 2482 is the same case).
- Nested `=PY` leftovers in `FU-PY-ARRAY-3` (list returns before LibreOffice 26.8, generic `Error: ...` treated as ok, nested writes over their own data): revisit only if anything remains after the queued nested-`=PY` cut (non-Writer audit C13).
- Nested `=PY`: tighten `PyFormula.parse` so `nests_py_call` need not count calls [2586]; whether `PY_CIRCULAR` needs a block-sized suggestion [2573].

## Spills

- A deferred spill can inherit a stale record at the origin before `cleanup_orphans` (`FU-SPILL-EDGES`).
- A sheet renamed before the open hook ran keeps the old name (`FU-SPILL-EDGES`).
- After #3990, include the timer-order clear only if that case is still open (`FU-SPILL-EDGES` row 2462).
- `forget_key` / `clear` should `removeModifyListener` (`FU-SPILL-EDGES`).
- Spill ownership edges: Delete Cells with no used-area change (documented) [2636]; a delete plus a larger insert in one 0.1 s window [2637]; Undo of a row delete after the record shrank [2638].
- Stale spill edges: auto-spill switched off or the cell made an array formula [2669]; code-in-cell and duplicate formulas [2670]; a tail partly typed over [2671]; rename does not rekey `spill:` tokens [2673]. A sheet name with `:` is probably impossible in Calc [2678].
- No UNO test drives a real recalculation beside a data range [2655].

## Calc/Python scripts, plots, and CSV

- A New-list update while the Save box is open can drop the unsaved script edit (`FU-CALC-PY-SCRIPTS` row 2378). The Monaco editor now guards New; matching each `scripts_list` reply to its request is row [2657].
- A failed Delete also replaces the script editor text (`FU-CALC-PY-SCRIPTS` row 2351).
- With the flag on, opening a hidden research copy still reconciles formulas and can show the cap-hit box for that hidden document (`FU-CALC-PY-SCRIPTS` row 2353).
- Remaining Python traceback follow-ups after the two merged traceback commits: chained exceptions and `<lambda>` / `<genexpr>` frames on thread-pool timeouts (rows 1508, 1543), `return` through a failing `__exit__`, and the `except 5:` message (`FU-PY-TRACEBACKS-2` follow-ups).
- `delete_structure` inside an open outer undo group with `confirm=false` reports success and "One Ctrl+Z undoes the deletion" for a held-back delete (`manipulator.py`). Probe first [3090].
- Plot copies: which duplicate is kept after an XLSX round trip [2685]; check names in real Excel [2550].
- CSV: whether a named-sheet export keeps the inherited separator and encoding [2667].
