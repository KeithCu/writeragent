"""Build the =PY() data argument for a translated formula in unit tests."""

from __future__ import annotations

from typing import Any

from plugin.scripting.calc_range import CalcRange

# An empty cell, as opposed to one that holds ="" (written "").
BLANK = object()


def _cell_name(name: str) -> str:
    """"Sheet1.$A$1:$A$1" or "A1" -> "A1"."""
    return name.split(":")[0].rsplit(".", 1)[-1].rsplit("!", 1)[-1].replace("$", "").upper()


def cell_data(res: Any, cells: dict[str, Any]) -> Any:
    """``data`` for ``res`` as Calc passes it, from what each cell holds.

    ``cells`` maps a cell (A1) to BLANK, "" (a ="" cell), a number or text. Calc passes a single
    cell A1 with an empty cell as 0 and "" as None, the one-cell range A1:A1 with both as None,
    and ISBLANK(A1) as its own value.
    """
    out = []
    for name in res.data_ranges:
        if name.upper().startswith("ISBLANK("):
            out.append(CalcRange([[1 if cells[_cell_name(name[8:-1])] is BLANK else 0]]))
            continue
        value = cells[_cell_name(name)]
        if ":" in name:
            out.append(CalcRange([[None if value is BLANK or value == "" else value]]))
        else:
            out.append(CalcRange([[0 if value is BLANK else None if value == "" else value]]))
    return out[0] if len(out) == 1 else out


def with_blank_flags(res: Any, data: Any, blank: tuple[int, ...] = ()) -> Any:
    """``data`` for the ranges of ``res``, followed by Calc's ISBLANK of each tested cell.

    ``data`` is what the test would pass for the ranges alone: one value for one range, or a
    list for several. ``blank`` lists the tested cells (in order) that are empty; the others
    are not.
    """
    flags = [name for name in res.data_ranges if name.upper().startswith("ISBLANK(")]
    if not flags:
        return data
    count = len(res.data_ranges) - len(flags)
    cells = [] if count == 0 else [data] if count == 1 else list(data)
    return cells + [CalcRange([[1 if i in blank else 0]]) for i in range(len(flags))]
