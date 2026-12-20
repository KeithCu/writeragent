"""Build the =PY() data argument for a translated formula in unit tests."""

from __future__ import annotations

from typing import Any

from plugin.scripting.calc_range import CalcRange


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
