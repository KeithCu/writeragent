# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Additional Calc edit actions extending :mod:`tests.edit_checks.calc`."""

from __future__ import annotations

import math
import random
import re
from collections.abc import Callable
from typing import Any

from plugin.calc.address_utils import (
    format_address,
    format_range,
    parse_address,
    parse_range_string,
    split_sheet_prefix,
)
from tests.edit_checks.calc import (
    CALC_ACTIONS,
    CALC_APP,
    NO_CHANGE,
    Allowed,
    CalcSnap,
    apply_row_delete,
    empty_cell,
    filter_header_is_region,
    merged_addrs,
    occupied_addrs,
    open_basic_calc,
    pivot_header_cells,
    qualify,
    row_signature,
    sales_data,
    text_cells,
    value_cells,
)
from tests.edit_checks.core import SAMPLE_TEXTS, Action, AppTarget, Call, CheckName

_COLORS = ("#CC3300", "#1A5FB4", "#26A269", "#E5A50A", "#613583", "#000000")
_FONT_SIZES = (2.0, 12.0, 96.0)
_COL_WIDTHS_MM = (12.0, 32.0, 65.0)
_ROW_HEIGHTS_MM = (6.0, 12.0, 28.0)
_DURATIONS = (
    ("PT1H30M", 1.5 / 24.0),
    ("PT0H45M", 0.75 / 24.0),
    ("PT30H", 30.0 / 24.0),
)


def _hex_to_rgb(hex_color: str) -> int:
    return int(hex_color.lstrip("#"), 16)


def _rect_addrs(sc: int, sr: int, ec: int, er: int) -> list[str]:
    return [format_address(c, r) for r in range(sr, er + 1) for c in range(sc, ec + 1)]


def _rect_keys(sheet: str, sc: int, sr: int, ec: int, er: int) -> frozenset[tuple[str, str]]:
    return frozenset((sheet, addr) for addr in _rect_addrs(sc, sr, ec, er))


def _block_values_match(cells: dict[str, Any], sc: int, sr: int, values: list[list[Any]]) -> bool:
    for r_off, row_vals in enumerate(values):
        for c_off, expected in enumerate(row_vals):
            got = cells.get(format_address(sc + c_off, sr + r_off), {})
            if isinstance(expected, (int, float)):
                if got.get("data") != float(expected):
                    return False
            elif got.get("shown") != str(expected):
                return False
    return True


def _row_delete_adds_ref_error(view: CalcSnap, target_sheet: str, row_idx: int) -> bool:
    """True when deleting 0-based *row_idx* on *target_sheet* introduces a new ``#REF!`` in any formula or named range."""
    after = apply_row_delete(view, target_sheet, row_idx)
    for sheet_name, body in after["by_sheet"].items():
        orig_cells = view["by_sheet"][sheet_name]["cells"]
        for addr, cell in body["cells"].items():
            if cell["type"] != "FORMULA" or "#REF!" not in str(cell["formula"]):
                continue
            if sheet_name == target_sheet:
                col, row = parse_address(addr)
                orig_addr = format_address(col, row if row < row_idx else row + 1)
            else:
                orig_addr = addr
            orig_formula = str(orig_cells.get(orig_addr, {}).get("formula", ""))
            if "#REF!" not in orig_formula:
                return True
    orig_names = {(n["scope"], n["name"]): str(n["content"]) for n in view["names"]}
    for item in after["names"]:
        new_content = str(item["content"])
        if "#REF!" in new_content and "#REF!" not in orig_names.get((item["scope"], item["name"]), ""):
            return True
    return False


def _cell_range_free(view: CalcSnap, sheet: str, sc: int, sr: int, ec: int, er: int) -> bool:
    body = view["by_sheet"].get(sheet)
    if body is None:
        return False
    occupied = occupied_addrs(body)
    return all(addr not in occupied for addr in _rect_addrs(sc, sr, ec, er))


def _find_free_block(
    view: CalcSnap,
    sheet: str,
    width: int,
    height: int,
    *,
    start_row: int = 4,
    start_col: int = 0,
    max_row: int = 20,
    max_col: int = 12,
) -> tuple[int, int, int, int] | None:
    body = view["by_sheet"].get(sheet)
    if body is None:
        return None
    occupied = occupied_addrs(body)
    blocked_rows = set(body["hidden_rows"]) | set(body["filtered_rows"])
    for r in range(start_row, max_row):
        if any((r + dr) in blocked_rows for dr in range(height)):
            continue
        for c in range(start_col, max_col):
            if all(format_address(c + dc, r + dr) not in occupied for dr in range(height) for dc in range(width)):
                return (c, r, c + width - 1, r + height - 1)
    return None


def _pick_non_active_sheet(view: CalcSnap, *, visible: bool | None = None, protected: bool | None = None) -> str | None:
    active = view.get("active_sheet")
    for item in view["sheets"]:
        if item["name"] == active:
            continue
        if visible is not None and item["visible"] is not visible:
            continue
        if protected is not None and item["protected"] is not protected:
            continue
        return str(item["name"])
    return None


# --- write_range actions ----------------------------------------------------


def _make_write_fill_scalar(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    addrs = ("E2", "E3", "E4")
    val = float(rng.choice((1, 42, 9999)))

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"]["Sales"]["cells"]
        return all(cells.get(a, {}).get("data") == val and cells.get(a, {}).get("type") == "VALUE" for a in addrs)

    return Call(
        args={"range": ["Sales.E2:E4"], "values": str(int(val))},
        allowed=Allowed(cells=frozenset(("Sales", a) for a in addrs), formula_results=True),
        landed=landed,
    )


def _make_write_block_with_blanks(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Costs" not in view["by_sheet"]:
        return None
    cells = view["by_sheet"]["Costs"]["cells"]
    # Costs.A3:B4 mixes occupied row 3 with blank row 4 so write_range hits its blank-cell path.
    if "A3" not in cells or "A4" in cells or "B4" in cells:
        return None
    n1, n2 = float(rng.randrange(1, 50)), float(rng.randrange(51, 500))
    values = [["Plum", n1], ["Date", n2]]

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        return (
            c.get("A3", {}).get("shown") == "Plum"
            and c.get("B3", {}).get("data") == n1
            and c.get("A4", {}).get("shown") == "Date"
            and c.get("B4", {}).get("data") == n2
        )

    return Call(
        args={"range": ["Costs.A3:B4"], "values": values},
        allowed=Allowed(
            content=frozenset({("Costs", "A3"), ("Costs", "B3")}),
            cells=frozenset({("Costs", "A4"), ("Costs", "B4")}),
            formula_results=True,
        ),
        landed=landed,
    )


def _make_write_over_2000_cells(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Costs" not in view["by_sheet"]:
        return None
    # 20 cols x 105 rows = 2,100 cells (> 2,000 threshold), within snapshot caps (64 cols, 256 rows).
    sc, sr, ec, er = 0, 10, 19, 114
    if not _cell_range_free(view, "Costs", sc, sr, ec, er):
        return None
    base = rng.randrange(1, 20)
    rows = [[base + r_idx + c_idx for c_idx in range(20)] for r_idx in range(105)]

    return Call(
        args={"range": ["Costs.A11:T115"], "values": rows},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er)),
        landed=lambda _b, after: _block_values_match(after["by_sheet"]["Costs"]["cells"], sc, sr, rows),
    )


def _make_write_from_top_left(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    nrows = rng.choice((1, 2, 4))
    ncols = rng.choice((2, 3))
    block = _find_free_block(view, "Costs", ncols, nrows, start_row=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    top_left = format_address(sc, sr)
    values: list[list[Any]] = [
        [rng.choice(SAMPLE_TEXTS), *(float(rng.randrange(2, 999)) for _c in range(ncols - 1))]
        for _r in range(nrows)
    ]

    return Call(
        args={"range": [qualify("Costs", top_left)], "values": values},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er)),
        landed=lambda _b, after: _block_values_match(after["by_sheet"]["Costs"]["cells"], sc, sr, values),
    )


def _make_write_mixed_formulas_values(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    block = _find_free_block(view, "Costs", 3, 2, start_row=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    b1, b2 = float(rng.randrange(2, 20)), float(rng.randrange(21, 50))
    ref1 = format_address(sc + 1, sr)
    ref2 = format_address(sc + 1, er)
    values = [["Widget", b1, f"={ref1}*3"], ["Gadget", b2, f"={ref2}*3"]]
    label = format_range(sc, sr, ec, er)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        return (
            c.get(format_address(sc, sr), {}).get("shown") == "Widget"
            and c.get(ref1, {}).get("data") == b1
            and c.get(format_address(ec, sr), {}).get("formula") == f"={ref1}*3"
            and c.get(format_address(ec, sr), {}).get("data") == b1 * 3.0
            and c.get(format_address(ec, er), {}).get("data") == b2 * 3.0
        )

    return Call(
        args={"range": [qualify("Costs", label)], "values": values},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er), formula_results=True),
        landed=landed,
    )


def _make_write_dynamic_array_sort(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    sales_cells = view["by_sheet"]["Sales"]["cells"]
    if not all(sales_cells.get(a, {}).get("type") == "VALUE" for a in ("B2", "B3", "B4")):
        return None
    block = _find_free_block(view, "Costs", 1, 3, start_row=1, start_col=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    origin = format_address(sc, sr)
    expected_vals = sorted(float(sales_cells[a]["data"]) for a in ("B2", "B3", "B4"))

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        got = [c.get(format_address(sc, r), {}).get("data") for r in range(sr, er + 1)]
        return got == expected_vals and c.get(origin, {}).get("array") is not None

    return Call(
        args={"range": [qualify("Costs", origin)], "values": "=SORT(Sales.B2:B4)"},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er), formula_results=True),
        landed=landed,
    )


def _make_write_array_true(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    sales_cells = view["by_sheet"]["Sales"]["cells"]
    if not all(sales_cells.get(a, {}).get("type") == "VALUE" for a in ("B2", "B3", "B4")):
        return None
    block = _find_free_block(view, "Costs", 1, 3, start_row=1, start_col=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    label = format_range(sc, sr, ec, er)
    expected_vals = [float(sales_cells[a]["data"]) + 1.0 for a in ("B2", "B3", "B4")]

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        got = [c.get(format_address(sc, r), {}).get("data") for r in range(sr, er + 1)]
        return got == expected_vals and all(c.get(format_address(sc, r), {}).get("array") == label for r in range(sr, er + 1))

    return Call(
        args={"range": [qualify("Costs", label)], "values": "=Sales.B2:B4+1", "array": True},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er), formula_results=True),
        landed=landed,
    )


def _make_write_replace_array(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        for cell in body["cells"].values():
            arr = cell.get("array")
            if arr is None:
                continue
            (sc, sr), (ec, er) = parse_range_string(arr)
            nrows, ncols = er - sr + 1, ec - sc + 1
            base = rng.randrange(10, 80)
            values = [[float(base + r * ncols + c) for c in range(ncols)] for r in range(nrows)]

            def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                ac = after["by_sheet"][sheet]["cells"]
                for r in range(nrows):
                    for c in range(ncols):
                        got = ac.get(format_address(sc + c, sr + r), {})
                        if got.get("array") is not None or got.get("type") != "VALUE" or got.get("data") != values[r][c]:
                            return False
                return True

            return Call(
                args={"range": [qualify(sheet, arr)], "values": values},
                allowed=Allowed(cells=_rect_keys(sheet, sc, sr, ec, er), formula_results=True),
                landed=landed,
            )
    return None


def _make_write_duration(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    sheet = "Sales"
    if sheet not in view["by_sheet"]:
        return None
    addr = empty_cell(view, sheet)
    if addr is None:
        return None
    iso_text, expected_days = rng.choice(_DURATIONS)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"][sheet]["cells"].get(addr)
        if cell is None or cell["type"] != "VALUE" or not isinstance(cell["data"], float):
            return False
        fmt = str(cell["look"]["number_format"]).upper()
        return math.isclose(cell["data"], expected_days, rel_tol=1e-6) and ("HH" in fmt or "MM" in fmt)

    return Call(
        args={"range": [qualify(sheet, addr)], "values": iso_text},
        allowed=Allowed(cells=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_write_text_apostrophe(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    block = _find_free_block(view, "Costs", 3, 1, start_row=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    label = format_range(sc, sr, ec, er)
    sent = [["O'Brien", "''quoted", "'=1+1"]]
    expected = ("O'Brien", "'quoted", "=1+1")

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        return all(
            c.get(format_address(sc + i, sr), {}).get("type") == "TEXT"
            and c.get(format_address(sc + i, sr), {}).get("shown") == exp
            for i, exp in enumerate(expected)
        )

    return Call(
        args={"range": [qualify("Costs", label)], "values": sent},
        allowed=Allowed(cells=_rect_keys("Costs", sc, sr, ec, er)),
        landed=landed,
    )


def _make_write_formatted_strings(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    # Find two adjacent cells whose number_format is already non-General (e.g. formatted by setup).
    for sheet, body in view["by_sheet"].items():
        cells = body["cells"]
        formatted = sorted(
            (parse_address(addr), addr, cell["look"]["number_format"])
            for addr, cell in cells.items()
            if cell["look"]["number_format"] not in ("General", "@")
        )
        by_coord = {coord: (addr, fmt) for coord, addr, fmt in formatted}
        for (col, row), (addr1, fmt1) in by_coord.items():
            nxt = by_coord.get((col, row + 1))
            if nxt is not None:
                addr2, fmt2 = nxt
                rng_label = f"{addr1}:{addr2}"

                def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                    ac = after["by_sheet"][sheet]["cells"]
                    c1, c2 = ac.get(addr1, {}), ac.get(addr2, {})
                    return (
                        c1.get("type") == "TEXT"
                        and c1.get("shown") == "1,234"
                        and c1.get("look", {}).get("number_format") == fmt1
                        and c2.get("type") == "TEXT"
                        and c2.get("shown") == "50%"
                        and c2.get("look", {}).get("number_format") == fmt2
                    )

                return Call(
                    args={"range": [qualify(sheet, rng_label)], "values": [["1,234"], ["50%"]]},
                    allowed=Allowed(content=frozenset({(sheet, addr1), (sheet, addr2)}), formula_results=True),
                    landed=landed,
                )
    return None


def _make_write_read_rows_one_change(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    cells = view["by_sheet"]["Sales"]["cells"]
    required = _rect_addrs(0, 1, 3, 3)  # A2:D4
    if not all(a in cells for a in required):
        return None
    rows: list[list[Any]] = []
    for r in range(1, 4):
        row_vals: list[Any] = []
        for c in range(0, 4):
            cell = cells[format_address(c, r)]
            if cell["type"] == "FORMULA":
                row_vals.append(cell["formula"])
            elif cell["type"] == "VALUE":
                row_vals.append(cell["data"])
            else:
                row_vals.append(cell["shown"])
        rows.append(row_vals)
    old_qty = float(cells["B3"]["data"])
    new_qty = old_qty + float(rng.randrange(1, 9))
    rows[1][1] = new_qty

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Sales"]["cells"]
        return c.get("B3", {}).get("data") == new_qty and c.get("D3", {}).get("formula") == "=B3*C3"

    return Call(
        args={"range": ["Sales.A2:D4"], "values": rows},
        allowed=Allowed(content=frozenset({("Sales", "B3")}), formula_results=True),
        landed=landed,
    )


def _make_write_blanks_in_block(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Costs" not in view["by_sheet"]:
        return None
    cells = view["by_sheet"]["Costs"]["cells"]
    if not all(a in cells for a in ("A2", "B2", "A3", "B3")):
        return None
    v1, v2 = float(rng.randrange(1, 20)), float(rng.randrange(21, 90))
    values: list[list[Any]] = [[v1, None], ["", v2]]

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Costs"]["cells"]
        return (
            c.get("A2", {}).get("data") == v1
            and c.get("B2", {}).get("shown", "") == ""
            and c.get("A3", {}).get("shown", "") == ""
            and c.get("B3", {}).get("data") == v2
        )

    return Call(
        args={"range": ["Costs.A2:B3"], "values": values},
        allowed=Allowed(
            content=frozenset({("Costs", "A2"), ("Costs", "B2"), ("Costs", "B3")}),
            cells=frozenset({("Costs", "A3")}),
            formula_results=True,
        ),
        landed=landed,
    )


def _make_write_several_ranges(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"] or "Costs" not in view["by_sheet"]:
        return None
    a1 = empty_cell(view, "Sales")
    a2 = empty_cell(view, "Costs")
    if a1 is None or a2 is None:
        return None
    val = float(rng.randrange(10, 999))

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c1 = after["by_sheet"]["Sales"]["cells"].get(a1, {})
        c2 = after["by_sheet"]["Costs"]["cells"].get(a2, {})
        return c1.get("data") == val and c2.get("data") == val

    return Call(
        args={"range": [qualify("Sales", a1), qualify("Costs", a2)], "values": str(int(val))},
        allowed=Allowed(cells=frozenset({("Sales", a1), ("Costs", a2)}), formula_results=True),
        landed=landed,
    )


def _make_write_named_range(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    entry = next((item for item in view["names"] if item["name"] == "QtyBlock"), None)
    if entry is None:
        return None
    sheet_part, local = split_sheet_prefix(entry["content"].replace("$", ""))
    sheet = sheet_part or entry["base"][0]
    if sheet not in view["by_sheet"]:
        return None
    (sc, sr), (ec, er) = parse_range_string(local)
    nrows, ncols = er - sr + 1, ec - sc + 1
    base = rng.randrange(10, 60)
    values = [[float(base + r * ncols + c) for c in range(ncols)] for r in range(nrows)]

    return Call(
        args={"range": ["QtyBlock"], "values": values},
        allowed=Allowed(content=_rect_keys(sheet, sc, sr, ec, er), formula_results=True),
        landed=lambda _b, after: _block_values_match(after["by_sheet"][sheet]["cells"], sc, sr, values),
    )


def _make_copy_filtered_block(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if not filter_header_is_region(view) or "Summary" not in view["by_sheet"]:
        return None
    sales = view["by_sheet"]["Sales"]
    if not sales["filtered_rows"]:
        return None
    block = _find_free_block(view, "Summary", 2, 4, start_row=4)
    if block is None:
        return None
    sc, sr, ec, er = block
    dest_top = format_address(sc, sr)
    visible_src_rows = [r for r in range(2, 6) if r not in sales["filtered_rows"]]

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        dst = after["by_sheet"]["Summary"]["cells"]
        for offset, src_r in enumerate(visible_src_rows):
            for col_off in range(2):
                src_cell = sales["cells"].get(format_address(5 + col_off, src_r), {})
                dst_cell = dst.get(format_address(sc + col_off, sr + offset), {})
                if dst_cell.get("shown") != src_cell.get("shown"):
                    return False
        # Filtered rows were omitted, so the slot past the last visible row stays empty.
        extra_row = sr + len(visible_src_rows)
        return all(format_address(sc + c, extra_row) not in dst for c in range(2))

    return Call(
        args={"range": [qualify("Summary", dest_top)], "source": "Sales.F3:G6"},
        allowed=Allowed(cells=_rect_keys("Summary", sc, sr, ec, er), formula_results=True),
        landed=landed,
    )


def _make_write_over_hidden_rows(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        manual_hidden = [r for r in body["hidden_rows"] if r not in body["filtered_rows"] and 1 <= r <= 30]
        if not manual_hidden:
            continue
        hr = manual_hidden[0]
        sr, er = hr - 1, hr + 1
        sc, ec = 0, 1
        if not _cell_range_free(view, sheet, sc, sr, ec, er):
            continue
        base = rng.randrange(1, 50)
        values = [[f"R{i}", float(base + i)] for i in range(3)]
        label = format_range(sc, sr, ec, er)

        def landed(_b: CalcSnap, after: CalcSnap) -> bool:
            sh = after["by_sheet"][sheet]
            return hr in sh["hidden_rows"] and all(
                sh["cells"].get(format_address(0, sr + i), {}).get("shown") == f"R{i}"
                and sh["cells"].get(format_address(1, sr + i), {}).get("data") == float(base + i)
                for i in range(3)
            )

        return Call(
            args={"range": [qualify(sheet, label)], "values": values},
            allowed=Allowed(cells=_rect_keys(sheet, sc, sr, ec, er)),
            landed=landed,
        )
    return None


# --- replace_cells actions --------------------------------------------------


def _make_replace_regex(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    sales = view["by_sheet"].get("Sales")
    if sales is None:
        return None
    filtered = set(sales["filtered_rows"])
    matches: list[tuple[str, str]] = []
    for addr, cell in sales["cells"].items():
        if cell["type"] == "TEXT" and parse_address(addr)[1] not in filtered:
            if re.search(r"^(Apple|Pear)s$", cell["shown"]):
                matches.append((addr, re.sub(r"^(Apple|Pear)s$", r"\1_R", cell["shown"])))
    if not matches:
        return None

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        c = after["by_sheet"]["Sales"]["cells"]
        return all(c.get(addr, {}).get("shown") == new_txt for addr, new_txt in matches)

    return Call(
        args={"search": "^(Apple|Pear)s$", "replace": "$1_R", "regex": True, "sheet": "Sales"},
        allowed=Allowed(content=frozenset(("Sales", addr) for addr, _t in matches), formula_results=True),
        landed=landed,
    )


def _make_replace_all_sheets(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    pivot_headers = pivot_header_cells(view)
    by_text: dict[str, list[tuple[str, str]]] = {}
    for sheet, addr, text in text_cells(view):
        if parse_address(addr)[1] in view["by_sheet"][sheet]["filtered_rows"]:
            continue
        if text.isalpha() and len(text) >= 4:
            by_text.setdefault(text, []).append((sheet, addr))
    multi = [
        (txt, locs)
        for txt, locs in by_text.items()
        if len({s for s, _a in locs}) >= 2 and not any(loc in pivot_headers for loc in locs)
    ]
    if not multi:
        return None
    text, locs = multi[0]
    replacement = f"{text}All"

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        return all(
            after["by_sheet"][sheet]["cells"].get(addr, {}).get("shown") == replacement
            for sheet, addr in locs
        )

    return Call(
        args={"search": text, "replace": replacement, "all_sheets": True},
        allowed=Allowed(content=frozenset(locs), formula_results=True),
        landed=landed,
    )


# --- insert_html actions ----------------------------------------------------


def _make_insert_html_action(
    name: str,
    sheet: str,
    *,
    is_table: bool = False,
) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        if sheet not in view["by_sheet"]:
            return None
        if is_table:
            block = _find_free_block(view, sheet, 2, 3, start_row=1, start_col=9, max_col=16)
            if block is None:
                return None
            sc, sr, ec, er = block
            origin = format_address(sc, sr)
            tag = f"T{rng.randrange(10, 99)}"
            html = f"<table><tr><td>{tag}</td><td>H2</td></tr><tr><td>10</td><td>20</td></tr></table>"
            # Observed offset: origin stays empty and the 2x2 table lands one row lower at
            # (sc..sc+1, sr+1..sr+2). insert_cell_html_rich pastes via insertTransferable ->
            # PasteFromTransferable (sc/source/ui/unoobj/viewuno.cxx:2170), which selects RTF for
            # Writer transferables (sc/source/ui/view/viewfun3.cxx:677-686); Calc's RTF parser
            # allocates a row for every paragraph outside a table (ScRTFParser::ProcToken RTF_PAR,
            # sc/source/filter/rtf/rtfparse.cxx:369-383), and insert_cell_html_rich likely leaves an
            # empty paragraph before the table.
            expected_cells = (
                (format_address(sc, sr + 1), tag),
                (format_address(sc + 1, sr + 1), "H2"),
                (format_address(sc, sr + 2), "10"),
                (format_address(sc + 1, sr + 2), "20"),
            )

            def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                c = after["by_sheet"][sheet]["cells"]
                return origin not in c and all(c.get(a, {}).get("shown") == val for a, val in expected_cells)

            return Call(
                args={"cell": qualify(sheet, origin), "html": html},
                allowed=Allowed(cells=_rect_keys(sheet, sc, sr, ec, er)),
                landed=landed,
            )

        addr = empty_cell(view, sheet)
        if addr is None:
            return None
        token = f"Rich{rng.randrange(10, 99)}"
        html = f"<p><b>{token}</b> and <i>italic</i></p>"

        def landed_cell(_b: CalcSnap, after: CalcSnap) -> bool:
            cell = after["by_sheet"][sheet]["cells"].get(addr, {})
            runs = cell.get("runs")
            if not isinstance(runs, list):
                return False
            has_bold = any(token in text and weight > 100.0 for text, weight, _p in runs)
            has_italic = any("italic" in text and posture == "ITALIC" for text, _w, posture in runs)
            return has_bold and has_italic

        return Call(
            args={"cell": qualify(sheet, addr), "html": html},
            allowed=Allowed(cells=frozenset({(sheet, addr)})),
            landed=landed_cell,
        )

    return Action(name, "insert_html", "cells", make)


# --- evaluate_formula action ------------------------------------------------


def _make_evaluate_formula(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    return Call(
        args={"formula": "=SUM(B2:B4)*2", "cell": "E2"},
        allowed=NO_CHANGE,
        landed=lambda before, after: before == after,
        expect_undo=False,
    )


# --- set_style actions (shared helper) --------------------------------------


def _make_style_action(
    name: str,
    make: Callable[[CalcSnap, random.Random], Call[CalcSnap, Allowed] | None],
) -> Action[CalcSnap, Allowed]:
    return Action(name, "set_style", "look", make)


def _spec_size_color(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = text_cells(view)
    if not cands:
        return None
    sheet, addr, _t = rng.choice(cands)
    size = rng.choice(_FONT_SIZES)
    color = rng.choice(_COLORS)
    rgb = _hex_to_rgb(color)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return (
            look["CharHeight"] == size
            and look["CharColor"] == rgb
            and look.get("CharColorTheme", -1) == -1
        )

    return Call(
        args={"range": [qualify(sheet, addr)], "font_size": size, "font_color": color},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _spec_background(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = [
        (s, a)
        for s, a, _t in text_cells(view)
        if view["by_sheet"][s]["cells"][a]["look"]["IsCellBackgroundTransparent"]
    ]
    if not cands:
        return None
    sheet, addr = rng.choice(cands)
    color = rng.choice(_COLORS)
    rgb = _hex_to_rgb(color)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return (
            look["CellBackColor"] == rgb
            and look.get("CellBackColorTheme", -1) == -1
            and look["IsCellBackgroundTransparent"] is False
        )

    return Call(
        args={"range": [qualify(sheet, addr)], "bg_color": color},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _spec_align_wrap(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = [
        (s, a)
        for s, a, _t in text_cells(view)
        if not view["by_sheet"][s]["cells"][a]["look"]["IsTextWrapped"]
    ]
    if not cands:
        return None
    sheet, addr = rng.choice(cands)
    h_align = rng.choice(("left", "center", "right"))
    v_align = rng.choice(("top", "center", "bottom"))
    v_expected = {"top": 1, "center": 2, "bottom": 3}[v_align]

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return (
            look["HoriJustify"] == h_align.upper()
            and look["VertJustify"] == v_expected
            and look["IsTextWrapped"] is True
        )

    return Call(
        args={"range": [qualify(sheet, addr)], "h_align": h_align, "v_align": v_align, "wrap_text": True},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


# Expected (top, bottom, left, right) edge presence on Costs.A2:B3 for each border mode.
_BORDER_MASKS: dict[str, tuple[tuple[bool, bool, bool, bool], ...]] = {
    "all": (
        (True, True, True, True),
        (True, True, True, True),
        (True, True, True, True),
        (True, True, True, True),
    ),
    "outline": (
        (True, False, True, False),   # A2: top, left
        (True, False, False, True),   # B2: top, right
        (False, True, True, False),   # A3: bottom, left
        (False, True, False, True),   # B3: bottom, right
    ),
    "inner": (
        (False, True, False, True),   # A2: bottom, right
        (False, True, True, False),   # B2: bottom, left
        (True, False, False, True),   # A3: top, right
        (True, False, True, False),   # B3: top, left
    ),
}


def _edges_match(borders: tuple[tuple[int, int], ...], mask: tuple[bool, bool, bool, bool], rgb: int) -> bool:
    return all(
        (w > 0 and col == rgb) if want else w == 0
        for (w, col), want in zip(borders, mask, strict=True)
    )


def _spec_borders(mode: str) -> Callable[[CalcSnap, random.Random], Call[CalcSnap, Allowed] | None]:
    def spec(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        if "Costs" not in view["by_sheet"]:
            return None
        cells = view["by_sheet"]["Costs"]["cells"]
        if not all(a in cells for a in ("A2", "B2", "A3", "B3")):
            return None
        if mode == "none":
            has_border = any(
                any(w > 0 for w, _c in cells[a]["look"]["borders"]) for a in ("A2", "B2", "A3", "B3")
            )
            if not has_border:
                return None

            def landed_none(_b: CalcSnap, after: CalcSnap) -> bool:
                ac = after["by_sheet"]["Costs"]["cells"]
                return all(all(w == 0 for w, _c in ac[a]["look"]["borders"]) for a in ("A2", "B2", "A3", "B3"))

            return Call(
                args={"range": ["Costs.A2:B3"], "border_mode": "none"},
                allowed=Allowed(look=_rect_keys("Costs", 0, 1, 1, 2)),
                landed=landed_none,
            )

        color = rng.choice(_COLORS)
        rgb = _hex_to_rgb(color)
        masks = _BORDER_MASKS[mode]

        def landed_mode(_b: CalcSnap, after: CalcSnap) -> bool:
            ac = after["by_sheet"]["Costs"]["cells"]
            return all(
                _edges_match(ac[addr]["look"]["borders"], mask, rgb)
                for addr, mask in zip(("A2", "B2", "A3", "B3"), masks, strict=True)
            )

        return Call(
            args={"range": ["Costs.A2:B3"], "border_mode": mode, "border_color": color},
            allowed=Allowed(look=_rect_keys("Costs", 0, 1, 1, 2)),
            landed=landed_mode,
        )

    return spec


def _spec_col_width(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    width_mm = rng.choice(_COL_WIDTHS_MM)
    expected = round(width_mm * 100)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        widths = dict(after["by_sheet"]["Sales"]["col_widths"])
        return abs(widths.get(1, -1) - expected) <= 5

    return Call(
        args={"range": ["Sales.B1"], "column_width_mm": width_mm},
        allowed=Allowed(col_widths=frozenset({("Sales", 1)})),
        landed=landed,
    )


def _spec_row_height(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    height_mm = rng.choice(_ROW_HEIGHTS_MM)
    expected = round(height_mm * 100)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        heights = dict(after["by_sheet"]["Sales"]["row_heights"])
        got = heights.get(2)
        return got is not None and abs(got - expected) <= 5

    return Call(
        args={"range": ["Sales.A3"], "row_height_mm": height_mm},
        allowed=Allowed(row_heights=frozenset({("Sales", 2)})),
        landed=landed,
    )


def _spec_autofit(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Sales" not in view["by_sheet"]:
        return None
    before_w = dict(view["by_sheet"]["Sales"]["col_widths"]).get(0)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        widths = dict(after["by_sheet"]["Sales"]["col_widths"])
        heights = dict(after["by_sheet"]["Sales"]["row_heights"])
        got_w = widths.get(0)
        if got_w is None or heights.get(0) is not None:
            return False
        # A column explicitly widened in setup (>= 50 mm) must shrink; an already-fitted column may stay unchanged.
        return got_w < before_w if (before_w is not None and before_w >= 5000) else True

    return Call(
        args={"range": ["Sales.A1"], "autofit": "both"},
        allowed=Allowed(col_widths=frozenset({("Sales", 0)}), row_heights=frozenset({("Sales", 0)})),
        landed=landed,
    )


def _spec_style_multi(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = [
        (s, a)
        for s, a, _v in value_cells(view)
        if view["by_sheet"][s]["cells"][a]["look"]["CharWeight"] <= 100.0
    ]
    if not cands:
        return None
    sheet, addr = rng.choice(cands)
    fg = rng.choice(_COLORS)
    bg = "#E8F4FA"
    size = 13.0

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return (
            look["CharWeight"] > 100.0
            and look["CharPosture"] == "ITALIC"
            and look["CharHeight"] == size
            and look["CharColor"] == _hex_to_rgb(fg)
            and look.get("CharColorTheme", -1) == -1
            and look["CellBackColor"] == _hex_to_rgb(bg)
            and look.get("CellBackColorTheme", -1) == -1
            and look["HoriJustify"] == "RIGHT"
            and look["IsTextWrapped"] is True
            and look["number_format"] == "0.00"
            and all(w > 0 for w, _c in look["borders"])
        )

    return Call(
        args={
            "range": [qualify(sheet, addr)],
            "bold": True,
            "italic": True,
            "font_size": size,
            "font_color": fg,
            "bg_color": bg,
            "h_align": "right",
            "wrap_text": True,
            "border_mode": "outline",
            "number_format": "0.00",
        },
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _spec_themed_font_color(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = [
        (s, a)
        for s, sheet in view["by_sheet"].items()
        for a, cell in sheet["cells"].items()
        if cell["look"].get("CharColorTheme", -1) >= 4
    ]
    if not cands:
        return None
    sheet, addr = rng.choice(cands)
    color = "#CC3300"
    rgb = _hex_to_rgb(color)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return look["CharColor"] == rgb and look.get("CharColorTheme", -1) == -1

    return Call(
        args={"range": [qualify(sheet, addr)], "font_color": color},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _spec_themed_fill_color(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    cands = [
        (s, a)
        for s, sheet in view["by_sheet"].items()
        for a, cell in sheet["cells"].items()
        if cell["look"].get("CellBackColorTheme", -1) >= 0
    ]
    if not cands:
        return None
    sheet, addr = rng.choice(cands)
    color = "#009933"
    rgb = _hex_to_rgb(color)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        look = after["by_sheet"][sheet]["cells"][addr]["look"]
        return (
            look["CellBackColor"] == rgb
            and look.get("CellBackColorTheme", -1) == -1
            and look["IsCellBackgroundTransparent"] is False
        )

    return Call(
        args={"range": [qualify(sheet, addr)], "bg_color": color},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _spec_themed_range_color(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    # Target cells must share one font theme (here Default style's theme color 1 on Sales.C3:D4,
    # outside Sales.B2:B4's conditional format): ScCellRangesBase::SetOnePropertyValue
    # (sc/source/ui/unoobj/cellsuno.cxx:2115-2117) calls ClearInvalidItems() on the merged pattern,
    # and lcl_MergeDeep (sc/source/core/data/attarray.cxx:924-953) invalidates differing items, so
    # a mixed-color range drops the theme link on its own.
    sales = view["by_sheet"].get("Sales")
    if sales is None:
        return None
    cells = sales["cells"]
    target_addrs = ("C3", "D3", "C4", "D4")
    if not all(addr in cells for addr in target_addrs):
        return None
    themes = {cells[addr]["look"].get("CharColorTheme", -1) for addr in target_addrs}
    if len(themes) != 1 or next(iter(themes)) < 0:
        return None
    fg = "#CC3300"
    fg_rgb = _hex_to_rgb(fg)

    def landed(_b: CalcSnap, after: CalcSnap) -> bool:
        for addr in target_addrs:
            look = after["by_sheet"]["Sales"]["cells"][addr]["look"]
            if look["CharColor"] != fg_rgb or look.get("CharColorTheme", -1) != -1:
                return False
        return True

    return Call(
        args={"range": ["Sales.C3:D4"], "font_color": fg},
        allowed=Allowed(look=frozenset(("Sales", addr) for addr in target_addrs)),
        landed=landed,
    )


# --- conditional_formatting actions -----------------------------------------


def _cf_ranges_cells(sheet: str, ranges: list[str]) -> frozenset[tuple[str, str]]:
    return frozenset((sheet, addr) for addr in merged_addrs(ranges))


def _make_cf_add_action(
    name: str,
    range_str: str,
    args_extra: dict[str, Any],
    *,
    expect_op: int,
    expect_style_prefix: str = "",
) -> Action[CalcSnap, Allowed]:
    sheet, local = split_sheet_prefix(range_str)
    assert sheet is not None
    (sc, sr), (ec, er) = parse_range_string(local)

    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        if sheet not in view["by_sheet"]:
            return None
        # Allow any existing CF overlapping this range to split cleanly while untouched CF ranges stay strict.
        target_keys = _rect_keys(sheet, sc, sr, ec, er)
        allowed_cf = set(target_keys)
        for entry in view["by_sheet"][sheet]["conditional"]:
            entry_keys = _cf_ranges_cells(sheet, entry["ranges"])
            if entry_keys & target_keys:
                allowed_cf |= entry_keys

        want_f1 = args_extra.get("formula1")
        want_f2 = args_extra.get("formula2")
        want_bg = _hex_to_rgb(args_extra["bg_color"]) if "bg_color" in args_extra else None
        want_fg = _hex_to_rgb(args_extra["font_color"]) if "font_color" in args_extra else None
        want_bold = args_extra.get("bold")
        is_inline = want_bg is not None or want_fg is not None or want_bold is not None

        def landed(_b: CalcSnap, after: CalcSnap) -> bool:
            for entry in after["by_sheet"][sheet]["conditional"]:
                if local not in entry["ranges"]:
                    continue
                for rule in entry["rules"]:
                    if rule.get("operator") != expect_op:
                        continue
                    style_name = str(rule.get("style", ""))
                    if expect_style_prefix and not style_name.startswith(expect_style_prefix):
                        continue
                    if is_inline and not style_name:
                        continue
                    if want_f1 is not None and str(rule.get("formula1", "")) != want_f1:
                        continue
                    if want_f2 is not None and str(rule.get("formula2", "")) != want_f2:
                        continue
                    if is_inline:
                        sl = rule.get("style_look")
                        if not isinstance(sl, dict):
                            continue
                        if want_bg is not None and (
                            sl.get("CellBackColor") != want_bg or sl.get("IsCellBackgroundTransparent") is not False
                        ):
                            continue
                        if want_fg is not None and sl.get("CharColor") != want_fg:
                            continue
                        if want_bold is not None and (sl.get("CharWeight", 100.0) > 100.0) is not bool(want_bold):
                            continue
                    return True
            return False

        return Call(
            args={"range": [range_str], **args_extra},
            allowed=Allowed(conditional=frozenset(allowed_cf)),
            landed=landed,
        )

    return Action(name, "conditional_formatting_add", "conditional", make)


def _make_cf_partial_overlap(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        for entry in body["conditional"]:
            for label in entry["ranges"]:
                (sc, sr), (ec, er) = parse_range_string(label)
                if er - sr < 2:
                    continue
                sub_label = format_range(sc, sr, ec, er - 1)
                orig_rules = list(entry["rules"])
                allowed_cf = _cf_ranges_cells(sheet, entry["ranges"])

                def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                    after_cf = after["by_sheet"][sheet]["conditional"]
                    has_sub = any(
                        sub_label in item["ranges"]
                        and any(
                            r.get("operator") == 1  # ConditionFormatOperator.LESS
                            and r.get("formula1") == "3"
                            and r.get("style") == "Bad"
                            for r in item["rules"]
                        )
                        and all(orig in item["rules"] for orig in orig_rules)
                        for item in after_cf
                    )
                    last_cell = format_address(sc, er)
                    tail_kept = any(
                        last_cell in merged_addrs(item["ranges"])
                        and all(orig in item["rules"] for orig in orig_rules)
                        for item in after_cf
                    )
                    return has_sub and tail_kept

                return Call(
                    args={
                        "range": [qualify(sheet, sub_label)],
                        "operator": "LESS",
                        "formula1": "3",
                        "style": "Bad",
                    },
                    allowed=Allowed(conditional=allowed_cf),
                    landed=landed,
                )
    return None


def _make_cf_remove_action(name: str, *, remove_one: bool) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        min_rules = 2 if remove_one else 1
        for sheet, body in view["by_sheet"].items():
            for entry in body["conditional"]:
                if len(entry["rules"]) < min_rules or not entry["ranges"]:
                    continue
                label = entry["ranges"][0]
                allowed_cf = _cf_ranges_cells(sheet, entry["ranges"])
                remaining = entry["rules"][1:] if remove_one else []
                args: dict[str, Any] = {"range": [qualify(sheet, label)]}
                if remove_one:
                    args["rule_index"] = 0

                def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                    matched = [item for item in after["by_sheet"][sheet]["conditional"] if label in item["ranges"]]
                    if not remove_one:
                        return not matched
                    return len(matched) == 1 and matched[0]["rules"] == remaining

                return Call(args=args, allowed=Allowed(conditional=allowed_cf), landed=landed)
        return None

    return Action(name, "conditional_formatting_remove", "conditional", make)


# --- merge_cells actions ----------------------------------------------------


def _make_merge_center_action(name: str, *, center: bool) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        sales = view["by_sheet"].get("Sales")
        if sales is None:
            return None
        occupied = occupied_addrs(sales)
        _start, (_ec, last_row) = parse_range_string(sales["used"])
        for row in range(6, min(last_row + 2, 12)):
            left, right = format_address(7, row - 1), format_address(8, row - 1)
            if left not in occupied and right not in occupied:
                label = f"{left}:{right}"

                def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                    sh = after["by_sheet"]["Sales"]
                    if label not in sh["merges"]:
                        return False
                    cell = sh["cells"].get(left)
                    if center:
                        return cell is not None and cell["look"]["HoriJustify"] == "CENTER" and cell["look"]["VertJustify"] == 2
                    return cell is None or cell["look"]["HoriJustify"] != "CENTER"

                return Call(
                    args={"range": [f"Sales.{label}"], "center": center},
                    allowed=Allowed(
                        cells=frozenset({("Sales", left), ("Sales", right)}),
                        merges=frozenset({("Sales", label)}),
                    ),
                    landed=landed,
                )
        return None

    return Action(name, "merge_cells", "structure", make)


def _make_unmerge(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        if not body["merges"]:
            continue
        label = body["merges"][0]
        (sc, sr), (ec, er) = parse_range_string(label)

        def landed(_b: CalcSnap, after: CalcSnap) -> bool:
            return label not in after["by_sheet"][sheet]["merges"]

        return Call(
            args={"range": [qualify(sheet, label)], "unmerge": True},
            allowed=Allowed(merges=frozenset({(sheet, label)}), look=_rect_keys(sheet, sc, sr, ec, er)),
            landed=landed,
        )
    return None


# --- sort_range actions -----------------------------------------------------


def _make_sort_then_by(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    area = sales_data(view)
    if area is None:
        return None
    sheet, sc, sr, ec, er = area
    if sheet not in view["by_sheet"] or er <= sr:
        return None
    data_rows = range(sr + 1, er + 1)
    addrs = [format_address(c, r) for r in data_rows for c in range(sc, ec + 1)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        bc = before["by_sheet"][sheet]["cells"]
        ac = after["by_sheet"][sheet]["cells"]
        b_rows = sorted((row_signature(bc, sheet, r, sc, ec) for r in data_rows), key=repr)
        a_rows = [row_signature(ac, sheet, r, sc, ec) for r in data_rows]
        keys = [(ac[format_address(sc + 1, r)]["data"], ac[format_address(sc, r)]["shown"]) for r in data_rows]
        expected = sorted(keys, key=lambda pair: (-pair[0], pair[1]))
        return sorted(a_rows, key=repr) == b_rows and keys == expected

    return Call(
        args={
            "range": [f"{sheet}.{format_range(sc, sr, ec, er)}"],
            "sort_column": 1,
            "ascending": False,
            "then_by": [{"column": 0, "ascending": True}],
            "has_header": True,
        },
        allowed=Allowed(
            cells=frozenset((sheet, a) for a in addrs),
            formula_results=True,
            comments=frozenset((sheet, a) for a in addrs),
            validation=frozenset((sheet, a) for a in addrs),
            sort_rows=(sheet, sc, sr + 1, ec, er),
        ),
        landed=landed,
    )


def _make_sort_filtered(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if not filter_header_is_region(view):
        return None
    sales = view["by_sheet"]["Sales"]
    if not sales["filtered_rows"]:
        return None
    data_rows = range(3, 6)  # F4:G6 (0-based rows 3..5)
    addrs = [format_address(c, r) for r in data_rows for c in (5, 6)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        bc = before["by_sheet"]["Sales"]["cells"]
        ac = after["by_sheet"]["Sales"]["cells"]
        b_rows = sorted((row_signature(bc, "Sales", r, 5, 6) for r in data_rows), key=repr)
        a_rows = sorted((row_signature(ac, "Sales", r, 5, 6) for r in data_rows), key=repr)
        scores = [ac[format_address(6, r)]["data"] for r in data_rows]
        return ac.get("F3", {}).get("shown") == "Region" and a_rows == b_rows and scores == sorted(scores, reverse=True)

    return Call(
        args={"range": ["Sales.F3:G6"], "sort_column": 1, "ascending": False, "has_header": True},
        allowed=Allowed(
            cells=frozenset(("Sales", a) for a in addrs),
            filter_rows=("Sales", 3, 5),
        ),
        landed=landed,
    )


# --- insert_structure / delete_structure actions ----------------------------


def _make_insert_column(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    area = sales_data(view)
    if area is None or area[0] not in view["by_sheet"]:
        return None
    sheet = area[0]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        b_area = sales_data(before)
        a_area = sales_data(after)
        return (
            b_area is not None
            and a_area is not None
            and a_area[1] == b_area[1] + 1
            and a_area[3] == b_area[3] + 1
        )

    return Call(
        args={"structure_type": "columns", "start": "A", "count": 1, "sheet": sheet},
        allowed=Allowed(insert_col=(sheet, 0), formula_results=True),
        landed=landed,
    )


def _make_delete_row_action(name: str, *, confirm: bool) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        costs = view["by_sheet"].get("Costs")
        if costs is None or "B3" not in costs["cells"]:
            return None
        args: dict[str, Any] = {"structure_type": "rows", "start": 3, "count": 1, "sheet": "Costs"}
        if confirm:
            args["confirm"] = True
            prior_b4 = costs["cells"].get("B4")

            def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                ac = after["by_sheet"]["Costs"]["cells"]
                if prior_b4 is None:
                    return "B3" not in ac
                got = ac.get("B3")
                return got is not None and got.get("data") == prior_b4["data"] and got.get("shown") == prior_b4["shown"]

            return Call(
                args=args,
                allowed=Allowed(delete_row=("Costs", 2), formula_results=True),
                landed=landed,
            )
        # Only expect a refusal when deleting Costs row 3 introduces a new #REF! in a formula or named range.
        if not _row_delete_adds_ref_error(view, "Costs", 2):
            return None
        return Call(
            args=args,
            allowed=NO_CHANGE,
            landed=lambda _b, _a: False,
            expect_refused=True,
        )

    return Action(name, "delete_structure", "structure", make)


# --- sheet_apply_filter actions ---------------------------------------------


def _make_filter_multi(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if not filter_header_is_region(view):
        return None
    cells = view["by_sheet"]["Sales"]["cells"]
    expected_hidden = [
        r
        for r in range(3, 6)
        if not (
            cells.get(format_address(5, r), {}).get("shown") == "East"
            and isinstance(cells.get(format_address(6, r), {}).get("data"), (int, float))
            and float(cells[format_address(6, r)]["data"]) > 15
        )
    ]
    return Call(
        args={
            "range": ["Sales.F3:G6"],
            "has_header": True,
            "criteria": [
                {"field": 0, "operator": "EQUAL", "value": "East"},
                {"field": 1, "operator": "GREATER", "value": 15, "connection": "AND"},
            ],
        },
        allowed=Allowed(filter_rows=("Sales", 3, 5)),
        landed=lambda _b, after: (
            [r for r in after["by_sheet"]["Sales"]["filtered_rows"] if 3 <= r <= 5] == expected_hidden
        ),
    )


def _make_filter_second(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    area = sales_data(view)
    if area is None or area[0] != "Sales":
        return None
    _s, sc, sr, ec, er = area
    sales = view["by_sheet"]["Sales"]
    if not sales["filtered_rows"]:
        return None
    expected_hidden = [
        r
        for r in range(sr + 1, er + 1)
        if sales["cells"].get(format_address(sc, r), {}).get("shown") != "Apples"
    ]
    return Call(
        args={
            "range": [f"Sales.{format_range(sc, sr, ec, er)}"],
            "has_header": True,
            "criteria": [{"field": 0, "operator": "EQUAL", "value": "Apples"}],
        },
        allowed=Allowed(filter_rows=("Sales", sr + 1, er), database_filters=frozenset({"SalesData"})),
        landed=lambda _b, after: (
            [r for r in after["by_sheet"]["Sales"]["filtered_rows"] if sr + 1 <= r <= er] == expected_hidden
        ),
    )


# --- sheet_hide, sheet_protect, sheet_switch actions ------------------------


def _make_sheet_flag_action(name: str, tool: str, param: str, flag_key: str, target_val: bool) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        sheet = _pick_non_active_sheet(
            view,
            visible=(not target_val) if flag_key == "visible" else None,
            protected=(not target_val) if flag_key == "protected" else None,
        )
        if sheet is None:
            return None
        allowed = (
            Allowed(sheet_visible=frozenset({sheet}))
            if flag_key == "visible"
            else Allowed(sheet_protected=frozenset({sheet}))
        )

        def landed(_b: CalcSnap, after: CalcSnap) -> bool:
            entry = next((s for s in after["sheets"] if s["name"] == sheet), None)
            return entry is not None and entry[flag_key] is target_val

        return Call(args={"sheet": sheet, param: target_val}, allowed=allowed, landed=landed)

    return Action(name, tool, "sheets", make)


def _make_sheet_switch_action(name: str, *, back_to_first: bool) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        active = view.get("active_sheet")
        visible = [s["name"] for s in view["sheets"] if s["visible"]]
        if len(visible) < 2:
            return None
        if back_to_first:
            target = visible[0]
            if active == target:
                return None
        else:
            # Pick a non-first visible sheet so a following sheet_switch_back still has visible[0] to return to.
            target = next((s for s in visible[1:] if s != active), None)
            if target is None:
                return None
        return Call(
            args={"sheet": target},
            allowed=Allowed(active_sheet=True),
            landed=lambda _b, after: after.get("active_sheet") == target,
            expect_undo=False,
        )

    return Action(name, "sheet_switch", "sheets", make)


# --- named_range actions ----------------------------------------------------


def _make_add_name_sheet(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    if "Costs" not in view["by_sheet"]:
        return None
    name = f"CostRef{rng.randrange(10, 99)}"
    if any(item["scope"] == "Costs" and item["name"] == name for item in view["names"]):
        return None
    expected = {"scope": "Costs", "name": name, "content": "$Costs.$A$1:$B$3", "base": ("Costs", 0, 0), "flags": 0}
    return Call(
        args={"name": name, "content": "$Costs.$A$1:$B$3", "scope": "Costs"},
        allowed=Allowed(names=frozenset({("Costs", name)})),
        landed=lambda _b, after: expected in after["names"],
    )


def _make_name_edit_action(name: str, kind: str) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        if kind == "rename":
            entry = next((item for item in view["names"] if item["name"] == "QtyBlock"), None)
            if entry is None:
                return None
            new_name = f"QtyBlock{rng.randrange(10, 99)}"
            scope = entry["scope"]

            def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                has_new = any(i["scope"] == scope and i["name"] == new_name for i in after["names"])
                no_old = not any(i["scope"] == scope and i["name"] == "QtyBlock" for i in after["names"])
                return has_new and no_old

            return Call(
                args={"name": "QtyBlock", "new_name": new_name, "scope": scope},
                allowed=Allowed(name_renamed=(scope, "QtyBlock", new_name)),
                landed=landed,
            )

        entry = next((item for item in view["names"] if item["scope"] != "global"), None)
        if entry is None:
            return None
        scope, nm = entry["scope"], entry["name"]
        allowed = Allowed(names=frozenset({(scope, nm)}))
        if kind == "content":
            new_content = f"${scope}.$B$2:$B$3"
            return Call(
                args={"name": nm, "scope": scope, "content": new_content},
                allowed=allowed,
                landed=lambda _b, after: {**entry, "content": new_content} in after["names"],
            )
        if kind == "base":
            return Call(
                args={"name": nm, "scope": scope, "base_cell": f"{scope}.B2"},
                allowed=allowed,
                landed=lambda _b, after: {**entry, "base": (scope, 1, 1)} in after["names"],
            )
        # flags
        return Call(
            args={"name": nm, "scope": scope, "flags": ["print_area"]},
            allowed=allowed,
            landed=lambda _b, after: {**entry, "flags": 2} in after["names"],
        )

    return Action(name, "named_range_edit", "names", make)


def _make_name_delete(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    entry = next((item for item in view["names"] if item["scope"] != "global"), None) or (
        view["names"][0] if view["names"] else None
    )
    if entry is None:
        return None
    scope, nm = entry["scope"], entry["name"]
    return Call(
        args={"name": nm, "scope": scope},
        allowed=Allowed(names=frozenset({(scope, nm)})),
        landed=lambda _b, after: not any(i["scope"] == scope and i["name"] == nm for i in after["names"]),
    )


def _make_names_from_titles(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    costs = view["by_sheet"].get("Costs")
    if costs is None:
        return None
    h1, h2 = costs["cells"].get("A1", {}).get("shown"), costs["cells"].get("B1", {}).get("shown")
    if not h1 or not h2:
        return None
    if any(i["scope"] == "Costs" and i["name"] in (h1, h2) for i in view["names"]):
        return None
    # ScDocFunc::CreateOneName (sc/source/ui/docshell/docfunc.cxx:5387-5388, 5455-5457)
    # anchors each top-border name at its title cell with absolute data-column content and flags 0.
    expected = (
        {"scope": "Costs", "name": h1, "content": "$Costs.$A$2:$A$3", "base": ("Costs", 0, 0), "flags": 0},
        {"scope": "Costs", "name": h2, "content": "$Costs.$B$2:$B$3", "base": ("Costs", 1, 0), "flags": 0},
    )
    return Call(
        args={"range": ["Costs.A1:B3"], "border": "top", "scope": "Costs"},
        allowed=Allowed(names=frozenset({("Costs", h1), ("Costs", h2)})),
        landed=lambda _b, after: all(item in after["names"] for item in expected),
    )


# --- pivot_table actions ----------------------------------------------------


def _make_pivot_create_action(
    name: str,
    *,
    pivot_name: str,
    source_sheet: str,
    source_range: str,
    dest_sheet: str,
    dest_cell: str,
    row_fields: list[str],
    data_fields: list[str],
    data_functions: dict[str, str] | None = None,
    page_fields: list[str] | None = None,
    page_filters: dict[str, Any] | None = None,
) -> Action[CalcSnap, Allowed]:
    def make(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
        if source_sheet not in view["by_sheet"] or dest_sheet not in view["by_sheet"]:
            return None
        if any(p["name"] == pivot_name for body in view["by_sheet"].values() for p in body["pivots"]):
            return None
        (src_sc, src_sr), (src_ec, src_er) = parse_range_string(source_range)
        src_cells = view["by_sheet"][source_sheet]["cells"]
        headers = {
            src_cells.get(format_address(c, src_sr), {}).get("shown")
            for c in range(src_sc, src_ec + 1)
        }
        needed_fields = set(row_fields) | set(data_fields) | set(page_fields or ())
        if not (needed_fields <= headers):
            return None
        args: dict[str, Any] = {
            "name": pivot_name,
            "source_range": source_range,
            "source_sheet": source_sheet,
            "destination_sheet": dest_sheet,
            "destination_cell": dest_cell,
            "row_fields": row_fields,
            "data_fields": data_fields,
        }
        if data_functions:
            args["data_functions"] = data_functions
        if page_fields:
            args["page_fields"] = page_fields
        if page_filters:
            args["page_filters"] = page_filters

        expected_source = (source_sheet, src_sc, src_sr, src_ec, src_er)
        expected_start = (dest_sheet, *parse_address(dest_cell))

        def landed(_b: CalcSnap, after: CalcSnap) -> bool:
            piv = next((p for p in after["by_sheet"][dest_sheet]["pivots"] if p["name"] == pivot_name), None)
            if piv is None or piv.get("source") != expected_source or piv["output"][:3] != expected_start:
                return False
            by_name = {f["name"]: f for f in piv["fields"]}
            if any(by_name.get(fld, {}).get("orientation") != "ROW" for fld in row_fields):
                return False
            for fld in data_fields:
                expected_fn = (data_functions or {}).get(fld, "SUM")
                if (
                    by_name.get(fld, {}).get("orientation") != "DATA"
                    or by_name.get(fld, {}).get("function") != expected_fn
                ):
                    return False
            if page_fields:
                for fld in page_fields:
                    if by_name.get(fld, {}).get("orientation") != "PAGE":
                        return False
            if page_filters:
                vals = {str(f["value"]) for f in piv.get("filter", [])}
                if not all(str(v) in vals for v in page_filters.values()):
                    return False
            return True

        return Call(
            args=args,
            allowed=Allowed(pivots=frozenset({(dest_sheet, pivot_name)})),
            landed=landed,
        )

    return Action(name, "pivot_table_create", "pivots", make)


def _make_pivot_refresh(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        for piv in body["pivots"]:
            fields = piv.get("fields") or []
            row_fields = [f for f in fields if f.get("orientation") == "ROW"]
            page_fields = [f for f in fields if f.get("orientation") == "PAGE"]
            if len(row_fields) != 1 or page_fields or piv.get("filter"):
                continue
            src_sheet, src_sc, src_sr, src_ec, src_er = piv["source"]
            src_body = view["by_sheet"].get(src_sheet)
            if src_body is None:
                continue
            src_cells = src_body["cells"]
            field_name = row_fields[0]["name"]
            field_col = next(
                (
                    c
                    for c in range(src_sc, src_ec + 1)
                    if src_cells.get(format_address(c, src_sr), {}).get("shown") == field_name
                ),
                None,
            )
            if field_col is None:
                continue
            distinct_vals = {
                src_cells.get(format_address(field_col, r), {}).get("shown", "")
                for r in range(src_sr + 1, src_er + 1)
            }
            # ScDPOutput::CalcSizes (sc/source/core/data/dpoutput.cxx:875-899): filter button,
            # empty row, header row, one row per distinct value, and total row -> N + 4 rows.
            expected_rows = len(distinct_vals) + 4
            out_sh, out_sc, out_sr, out_ec, out_er = piv["output"]
            if out_er - out_sr + 1 == expected_rows:
                continue
            expected_output = (out_sh, out_sc, out_sr, out_ec, out_sr + expected_rows - 1)
            pname = piv["name"]

            def landed(_b: CalcSnap, after: CalcSnap) -> bool:
                return {**piv, "output": expected_output} in after["by_sheet"][sheet]["pivots"]

            return Call(
                args={"name": pname, "sheet": sheet},
                allowed=Allowed(pivots=frozenset({(sheet, pname)})),
                landed=landed,
                # An .xlsx file refreshes pivot tables on open, so unedited and edited .xlsx copies match.
                skip_save_formats=frozenset({".xlsx"}),
            )
    return None


def _make_pivot_delete(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        if body["pivots"]:
            pname = body["pivots"][0]["name"]
            return Call(
                args={"name": pname, "sheet": sheet},
                allowed=Allowed(pivots=frozenset({(sheet, pname)})),
                landed=lambda _b, after: not any(p["name"] == pname for p in after["by_sheet"][sheet]["pivots"]),
            )
    return None


# --- cell_comment actions ---------------------------------------------------


def _make_comment_edit(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        if not body["comments"]:
            continue
        item = body["comments"][0]
        addr = item["cell"]
        new_text = f"{rng.choice(SAMPLE_TEXTS)} [{rng.randrange(100, 999)}]"
        return Call(
            args={"cell": qualify(sheet, addr), "text": new_text},
            allowed=Allowed(comments=frozenset({(sheet, addr)})),
            landed=lambda b, after: (
                len(after["by_sheet"][sheet]["comments"]) == len(b["by_sheet"][sheet]["comments"])
                and {**item, "text": new_text} in after["by_sheet"][sheet]["comments"]
            ),
        )
    return None


def _make_comment_delete(view: CalcSnap, _rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    for sheet, body in view["by_sheet"].items():
        if not body["comments"]:
            continue
        addr = body["comments"][0]["cell"]
        return Call(
            args={"cell": qualify(sheet, addr)},
            allowed=Allowed(comments=frozenset({(sheet, addr)})),
            landed=lambda b, after: (
                len(after["by_sheet"][sheet]["comments"]) == len(b["by_sheet"][sheet]["comments"]) - 1
                and not any(c["cell"] == addr for c in after["by_sheet"][sheet]["comments"])
            ),
        )
    return None


# --- Action registry --------------------------------------------------------

WRITE_FILL_SCALAR = Action("write_fill_scalar", "write_range", "cells", _make_write_fill_scalar)
WRITE_BLOCK_WITH_BLANKS = Action("write_block_with_blanks", "write_range", "cells", _make_write_block_with_blanks)
WRITE_OVER_2000_CELLS = Action("write_over_2000_cells", "write_range", "cells", _make_write_over_2000_cells)
WRITE_FROM_TOP_LEFT = Action("write_from_top_left", "write_range", "cells", _make_write_from_top_left)
WRITE_MIXED_FORMULAS_VALUES = Action("write_mixed_formulas_values", "write_range", "cells", _make_write_mixed_formulas_values)
WRITE_DYNAMIC_ARRAY_SORT = Action("write_dynamic_array_sort", "write_range", "cells", _make_write_dynamic_array_sort)
WRITE_ARRAY_TRUE = Action("write_array_true", "write_range", "cells", _make_write_array_true)
WRITE_REPLACE_ARRAY = Action("write_replace_array", "write_range", "cells", _make_write_replace_array)
WRITE_DURATION = Action("write_duration", "write_range", "cells", _make_write_duration)
WRITE_TEXT_APOSTROPHE = Action("write_text_apostrophe", "write_range", "cells", _make_write_text_apostrophe)
WRITE_FORMATTED_STRINGS = Action("write_formatted_strings", "write_range", "cells", _make_write_formatted_strings)
WRITE_READ_ROWS_ONE_CHANGE = Action("write_read_rows_one_change", "write_range", "cells", _make_write_read_rows_one_change)
WRITE_BLANKS_IN_BLOCK = Action("write_blanks_in_block", "write_range", "cells", _make_write_blanks_in_block)
WRITE_SEVERAL_RANGES = Action("write_several_ranges", "write_range", "cells", _make_write_several_ranges)
WRITE_NAMED_RANGE = Action("write_named_range", "write_range", "cells", _make_write_named_range)
WRITE_COPY_FILTERED_BLOCK = Action("write_copy_filtered_block", "write_range", "cells", _make_copy_filtered_block)
WRITE_OVER_HIDDEN_ROWS = Action("write_over_hidden_rows", "write_range", "cells", _make_write_over_hidden_rows)

REPLACE_REGEX = Action("replace_regex", "replace_cells", "cells", _make_replace_regex)
REPLACE_ALL_SHEETS = Action("replace_all_sheets", "replace_cells", "cells", _make_replace_all_sheets)

INSERT_HTML_RICH = _make_insert_html_action("insert_html_rich", "Sales")
INSERT_HTML_OTHER_SHEET = _make_insert_html_action("insert_html_other_sheet", "Costs")
INSERT_HTML_TABLE = _make_insert_html_action("insert_html_table", "Sales", is_table=True)

EVALUATE_FORMULA = Action("evaluate_formula", "evaluate_formula", "formulas", _make_evaluate_formula)

SET_SIZE_COLOR = _make_style_action("set_size_color", _spec_size_color)
SET_BACKGROUND = _make_style_action("set_background", _spec_background)
SET_ALIGN_WRAP = _make_style_action("set_align_wrap", _spec_align_wrap)
SET_BORDERS_ALL = _make_style_action("set_borders_all", _spec_borders("all"))
SET_BORDERS_OUTLINE = _make_style_action("set_borders_outline", _spec_borders("outline"))
SET_BORDERS_INNER = _make_style_action("set_borders_inner", _spec_borders("inner"))
SET_BORDERS_NONE = _make_style_action("set_borders_none", _spec_borders("none"))
SET_COL_WIDTH = _make_style_action("set_col_width", _spec_col_width)
SET_ROW_HEIGHT = _make_style_action("set_row_height", _spec_row_height)
SET_AUTOFIT = _make_style_action("set_autofit", _spec_autofit)
SET_STYLE_MULTI = _make_style_action("set_style_multi", _spec_style_multi)
SET_THEMED_FONT_COLOR = _make_style_action("set_themed_font_color", _spec_themed_font_color)
SET_THEMED_FILL_COLOR = _make_style_action("set_themed_fill_color", _spec_themed_fill_color)
SET_THEMED_RANGE_COLOR = _make_style_action("set_themed_range_color", _spec_themed_range_color)

CF_ADD_VALUE = _make_cf_add_action(
    "cf_add_value",
    "Sales.C2:C4",
    {"operator": "BETWEEN", "formula1": "1", "formula2": "2.5", "style": "Good"},
    expect_op=6,  # ConditionFormatOperator.BETWEEN
    expect_style_prefix="Good",
)
CF_ADD_FORMULA = _make_cf_add_action(
    "cf_add_formula",
    "Sales.A2:A4",
    {"operator": "FORMULA", "formula1": "B2>3", "style": "Bad"},
    expect_op=24,  # ConditionFormatOperator.EXPRESSION
    expect_style_prefix="Bad",
)
CF_ADD_DUPLICATES = _make_cf_add_action(
    "cf_add_duplicates",
    "Sales.F4:F6",
    {"operator": "DUPLICATE", "style": "Warning"},
    expect_op=8,  # ConditionFormatOperator.DUPLICATE
    expect_style_prefix="Warning",
)
CF_ADD_INLINE = _make_cf_add_action(
    "cf_add_inline",
    "Sales.G4:G6",
    {"operator": "GREATER", "formula1": "15", "bg_color": "#FFE0E0", "font_color": "#990000", "bold": True},
    expect_op=2,  # ConditionFormatOperator.GREATER
    expect_style_prefix="",
)
CF_ADD_PARTIAL_OVERLAP = Action("cf_add_partial_overlap", "conditional_formatting_add", "conditional", _make_cf_partial_overlap)
CF_REMOVE_ONE = _make_cf_remove_action("cf_remove_one", remove_one=True)
CF_REMOVE_ALL = _make_cf_remove_action("cf_remove_all", remove_one=False)

MERGE_CELLS_CENTER = _make_merge_center_action("merge_cells_center", center=True)
MERGE_CELLS_NO_CENTER = _make_merge_center_action("merge_cells_no_center", center=False)
UNMERGE_CELLS = Action("unmerge_cells", "merge_cells", "structure", _make_unmerge)

SORT_THEN_BY = Action("sort_then_by", "sort_range", "cells", _make_sort_then_by)
SORT_FILTERED = Action("sort_filtered", "sort_range", "cells", _make_sort_filtered)

INSERT_COLUMN = Action("insert_column", "insert_structure", "structure", _make_insert_column)
DELETE_ROW_REFUSED = _make_delete_row_action("delete_row_refused", confirm=False)
DELETE_ROW_CONFIRM = _make_delete_row_action("delete_row_confirm", confirm=True)

FILTER_MULTI_CONDITIONS = Action("filter_multi_conditions", "sheet_apply_filter", "filter", _make_filter_multi)
FILTER_SECOND = Action("filter_second", "sheet_apply_filter", "filter", _make_filter_second)

SHEET_HIDE = _make_sheet_flag_action("sheet_hide", "sheet_hide", "visible", "visible", False)
SHEET_UNHIDE = _make_sheet_flag_action("sheet_unhide", "sheet_hide", "visible", "visible", True)
SHEET_PROTECT = _make_sheet_flag_action("sheet_protect", "sheet_protect", "protect", "protected", True)
SHEET_UNPROTECT = _make_sheet_flag_action("sheet_unprotect", "sheet_protect", "protect", "protected", False)
SHEET_SWITCH = _make_sheet_switch_action("sheet_switch", back_to_first=False)
SHEET_SWITCH_BACK = _make_sheet_switch_action("sheet_switch_back", back_to_first=True)

ADD_NAME_SHEET = Action("add_name_sheet", "named_range_add", "names", _make_add_name_sheet)
NAME_EDIT_RENAME = _make_name_edit_action("name_edit_rename", "rename")
NAME_EDIT_CONTENT = _make_name_edit_action("name_edit_content", "content")
NAME_EDIT_BASE = _make_name_edit_action("name_edit_base", "base")
NAME_EDIT_FLAGS = _make_name_edit_action("name_edit_flags", "flags")
NAME_DELETE = Action("name_delete", "named_range_delete", "names", _make_name_delete)
NAME_CREATE_FROM_TITLES = Action("name_create_from_titles", "named_range_create_from_titles", "names", _make_names_from_titles)

PIVOT_CREATE_PLAIN = _make_pivot_create_action(
    "pivot_create_plain",
    pivot_name="CostsPivot",
    source_sheet="Costs",
    source_range="A1:B3",
    dest_sheet="Summary",
    dest_cell="C10",
    row_fields=["Item"],
    data_fields=["Cost"],
)
PIVOT_CREATE_DATA_FUNCTIONS = _make_pivot_create_action(
    "pivot_create_data_functions",
    pivot_name="SalesAvgPivot",
    source_sheet="Sales",
    source_range="A1:D4",
    dest_sheet="Summary",
    dest_cell="G1",
    row_fields=["Item"],
    data_fields=["Total"],
    data_functions={"Total": "AVERAGE"},
)
PIVOT_CREATE_PAGE_FIELDS = _make_pivot_create_action(
    "pivot_create_page_fields",
    pivot_name="SalesPagePivot",
    source_sheet="Sales",
    source_range="A1:D4",
    dest_sheet="Summary",
    dest_cell="G3",
    row_fields=["Price"],
    data_fields=["Total"],
    page_fields=["Item"],
    page_filters={"Item": "Apples"},
)
PIVOT_REFRESH = Action("pivot_refresh", "pivot_table_refresh", "pivots", _make_pivot_refresh)
PIVOT_DELETE = Action("pivot_delete", "pivot_table_delete", "pivots", _make_pivot_delete)

COMMENT_EDIT = Action("comment_edit", "cell_comment_add", "comments", _make_comment_edit)
COMMENT_DELETE = Action("comment_delete", "cell_comment_delete", "comments", _make_comment_delete)

CALC_EXTRA_ACTIONS: tuple[Action[CalcSnap, Allowed], ...] = (
    WRITE_FILL_SCALAR,
    WRITE_BLOCK_WITH_BLANKS,
    WRITE_OVER_2000_CELLS,
    WRITE_FROM_TOP_LEFT,
    WRITE_MIXED_FORMULAS_VALUES,
    WRITE_DYNAMIC_ARRAY_SORT,
    WRITE_ARRAY_TRUE,
    WRITE_REPLACE_ARRAY,
    WRITE_DURATION,
    WRITE_TEXT_APOSTROPHE,
    WRITE_FORMATTED_STRINGS,
    WRITE_READ_ROWS_ONE_CHANGE,
    WRITE_BLANKS_IN_BLOCK,
    WRITE_SEVERAL_RANGES,
    WRITE_NAMED_RANGE,
    WRITE_COPY_FILTERED_BLOCK,
    WRITE_OVER_HIDDEN_ROWS,
    REPLACE_REGEX,
    REPLACE_ALL_SHEETS,
    INSERT_HTML_RICH,
    INSERT_HTML_OTHER_SHEET,
    INSERT_HTML_TABLE,
    EVALUATE_FORMULA,
    SET_SIZE_COLOR,
    SET_BACKGROUND,
    SET_ALIGN_WRAP,
    SET_BORDERS_ALL,
    SET_BORDERS_OUTLINE,
    SET_BORDERS_INNER,
    SET_BORDERS_NONE,
    SET_COL_WIDTH,
    SET_ROW_HEIGHT,
    SET_AUTOFIT,
    SET_STYLE_MULTI,
    SET_THEMED_FONT_COLOR,
    SET_THEMED_FILL_COLOR,
    SET_THEMED_RANGE_COLOR,
    CF_ADD_VALUE,
    CF_ADD_FORMULA,
    CF_ADD_DUPLICATES,
    CF_ADD_INLINE,
    CF_ADD_PARTIAL_OVERLAP,
    CF_REMOVE_ONE,
    CF_REMOVE_ALL,
    MERGE_CELLS_CENTER,
    MERGE_CELLS_NO_CENTER,
    UNMERGE_CELLS,
    SORT_THEN_BY,
    SORT_FILTERED,
    INSERT_COLUMN,
    DELETE_ROW_REFUSED,
    DELETE_ROW_CONFIRM,
    FILTER_MULTI_CONDITIONS,
    FILTER_SECOND,
    SHEET_HIDE,
    SHEET_UNHIDE,
    SHEET_PROTECT,
    SHEET_UNPROTECT,
    SHEET_SWITCH,
    SHEET_SWITCH_BACK,
    ADD_NAME_SHEET,
    NAME_EDIT_RENAME,
    NAME_EDIT_CONTENT,
    NAME_EDIT_BASE,
    NAME_EDIT_FLAGS,
    NAME_DELETE,
    NAME_CREATE_FROM_TITLES,
    PIVOT_CREATE_PLAIN,
    PIVOT_CREATE_DATA_FUNCTIONS,
    PIVOT_CREATE_PAGE_FIELDS,
    PIVOT_REFRESH,
    PIVOT_DELETE,
    COMMENT_EDIT,
    COMMENT_DELETE,
)

ALL_CALC_ACTIONS: tuple[Action[CalcSnap, Allowed], ...] = CALC_ACTIONS + CALC_EXTRA_ACTIONS

# Known Calc product failures keyed by (action, check) -> one-line reason.
# Shared by the native UNO test and runner.py; any entry that starts passing fails until removed.
CALC_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("write_over_2000_cells", "undo"): "write_range over 2,000 cells uses setDataArray, whose undo does not clear previously-empty cells",
    ("write_formatted_strings", "undo"): "write_range of '1,234'/'50%' over formatted cells leaves '@' number format after undo",
    ("insert_html_other_sheet", "neighbours"): "insert_html selects the target cell on another sheet and leaves active_sheet changed",
    ("insert_html_table", "save"): "insert_html table cells have empty CharFontName open while .ods reloads Liberation Sans and .xlsx reloads Arial",
    ("set_borders_all", "undo"): "set_style border_mode='all' does not restore cleared borders on undo",
    ("set_borders_outline", "undo"): "set_style border_mode='outline' does not restore cleared borders on undo",
    ("set_borders_inner", "undo"): "set_style border_mode='inner' does not restore cleared borders on undo",
    ("set_borders_none", "undo"): "set_style border_mode='none' does not restore removed borders on undo",
    ("set_size_color", "landed"): "WA-THEME-COLORS",
    ("set_style_multi", "landed"): "WA-THEME-COLORS",
    ("set_themed_font_color", "landed"): "WA-THEME-COLORS",
    ("set_themed_font_color", "save"): "WA-THEME-COLORS",
    ("set_themed_fill_color", "landed"): "WA-THEME-COLORS",
    ("set_themed_fill_color", "save"): "WA-THEME-COLORS",
    ("set_themed_range_color", "landed"): "WA-THEME-COLORS",
    ("set_themed_range_color", "save"): "WA-THEME-COLORS",
    ("cf_add_partial_overlap", "undo"): "conditional_formatting_add on part of an older rule's range leaves the split range on undo",
    ("cf_remove_one", "undo"): "conditional_formatting_remove by rule_index clears the conditional format entry on undo",
    ("cf_remove_all", "undo"): "conditional_formatting_remove clear-all records no undo step",
    ("delete_row_refused", "refused"): "delete_structure held-back rollback on another sheet leaves active_sheet switched",
    ("name_edit_rename", "neighbours"): "named_range_edit rename does not update formulas referencing the renamed name",
    ("pivot_create_page_fields", "save"): "pivot_table_create page_filters are dropped on .xlsx export/reload",
    ("pivot_refresh", "undo"): "pivot_table_refresh records no undo step",
    ("sheet_delete", "undo"): "sheet_delete undo restores the sheet without its pivot table",
}

# Precondition tool calls for Calc actions whose target needs state absent from the untouched basic workbook.
CALC_SETUP_BEFORE: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {
    "write_formatted_strings": (
        ("set_style", {"range": ["Sales.E2"], "number_format": "#,##0"}),
        ("set_style", {"range": ["Sales.E3"], "number_format": "0%"}),
    ),
    "set_borders_none": (("set_style", {"range": ["Costs.A2:B3"], "border_mode": "all"}),),
    "set_autofit": (("set_style", {"range": ["Sales.A1"], "column_width_mm": 60.0}),),
    "cf_remove_one": (
        ("conditional_formatting_add", {"range": ["Sales.B2:B4"], "operator": "LESS", "formula1": "2", "style": "Bad"}),
    ),
    "sheet_unhide": (("sheet_create", {"sheet": "Spare"}), ("sheet_hide", {"sheet": "Spare", "visible": False})),
    "sheet_unprotect": (("sheet_create", {"sheet": "Locked"}), ("sheet_protect", {"sheet": "Locked", "protect": True})),
    "sheet_switch_back": (("sheet_switch", {"sheet": "Costs"}),),
    "name_edit_rename": (("write_range", {"range": ["Sales.E2"], "values": "=SUM(QtyBlock)"}),),
    "pivot_refresh": (("write_range", {"range": ["Sales.A4"], "values": "Pears"}),),
}

CALC_TARGET: AppTarget[CalcSnap, Allowed] = AppTarget(
    name="calc",
    app=CALC_APP,
    actions=ALL_CALC_ACTIONS,
    known_failures=CALC_KNOWN_FAILURES,
    open_doc=open_basic_calc,
    setup_before=CALC_SETUP_BEFORE,
)
