# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Random-target Calc edits drawn from a snapshot, for everyday workbooks and real files."""

from __future__ import annotations

import copy
import random
from collections.abc import Callable, Sequence
from typing import Any

from plugin.calc.address_utils import (
    format_address,
    format_range,
    index_to_column,
    parse_address,
    parse_range_string,
    quote_sheet_name,
)
from tests.edit_checks.calc import (
    CALC_APP,
    Allowed,
    CalcSnap,
    _apply_col_delete,
    _apply_col_insert,
    _apply_row_insert,
    _conditional_by_cell,
    _rewrite_formula,
    apply_row_delete,
    delete_adds_ref_error,
    merged_addrs,
    qualify,
)
from tests.edit_checks.calc_workbooks import DEFAULT_WORKBOOK, WORKBOOK_NAMES, open_workbook
from tests.edit_checks.core import SAMPLE_TEXTS, Action, AppTarget, Call, CheckName

CalcCall = Call[CalcSnap, Allowed]

OK_REFUSALS: frozenset[str] = frozenset({"INVALID_PARAM", "REFS_WOULD_BREAK", "SPILL_BLOCKED", "CELLS_PROTECTED"})
_COLORS = ("#CC3300", "#1A5FB4", "#26A269", "#E5A50A", "#613583")
_FONT_SIZES = (10.0, 12.0, 14.0)
_NUMBER_FORMATS = ("0.00", "#,##0", "0%")
_ACTIVE_WORKBOOK = DEFAULT_WORKBOOK
_CELL_NAME_NAMES = ("Q1_Sales", "H1Total")


def set_active_workbook(name: str) -> None:
    """Select which everyday workbook ``--app calc-random`` opens."""
    global _ACTIVE_WORKBOOK
    if name not in WORKBOOK_NAMES:
        raise ValueError(f"unknown workbook {name!r}; expected {', '.join(WORKBOOK_NAMES)}")
    _ACTIVE_WORKBOOK = name


def open_active_workbook(ctx: Any) -> Any:
    return open_workbook(ctx, _ACTIVE_WORKBOOK)


def _rect_addrs(sc: int, sr: int, ec: int, er: int) -> list[str]:
    return [format_address(c, r) for r in range(sr, er + 1) for c in range(sc, ec + 1)]


def _rect_keys(sheet: str, sc: int, sr: int, ec: int, er: int) -> frozenset[tuple[str, str]]:
    return frozenset((sheet, addr) for addr in _rect_addrs(sc, sr, ec, er))


def _call(
    args: dict[str, Any],
    allowed: Allowed,
    landed: Callable[[CalcSnap, CalcSnap], bool],
    *,
    skip_save_formats: frozenset[str] = frozenset(),
) -> CalcCall:
    return CalcCall(
        args=args,
        allowed=allowed,
        landed=landed,
        ok_refusal_codes=OK_REFUSALS,
        skip_save_formats=skip_save_formats,
    )


def editable_sheets(view: CalcSnap) -> list[str]:
    """Visible, unprotected sheets, in workbook order."""
    return [str(item["name"]) for item in view["sheets"] if item["visible"] and not item["protected"]]


def used_box(view: CalcSnap, sheet: str) -> tuple[int, int, int, int]:
    """Used-area box of *sheet* as ``(start_col, start_row, end_col, end_row)``."""
    (sc, sr), (ec, er) = parse_range_string(view["by_sheet"][sheet]["used"])
    return sc, sr, ec, er


def neighbour_box(view: CalcSnap, sheet: str) -> tuple[int, int, int, int]:
    """Used area plus one row and column on each side, clipped at A1."""
    sc, sr, ec, er = used_box(view, sheet)
    return max(0, sc - 1), max(0, sr - 1), ec + 1, er + 1


def draw_sheet(view: CalcSnap, rng: random.Random) -> str | None:
    sheets = editable_sheets(view)
    if not sheets:
        return None
    return rng.choice(sheets)


def draw_block(
    view: CalcSnap,
    rng: random.Random,
    *,
    min_w: int = 1,
    min_h: int = 1,
    max_w: int = 3,
    max_h: int = 3,
    sheet: str | None = None,
    used_only: bool = False,
) -> tuple[str, int, int, int, int] | None:
    """Draw a sheet and a block inside or just beside its used area."""
    if sheet is None:
        sheet = draw_sheet(view, rng)
    if sheet is None or sheet not in view["by_sheet"]:
        return None
    left, top, right, bottom = used_box(view, sheet) if used_only else neighbour_box(view, sheet)
    width = rng.randint(min_w, max_w)
    height = rng.randint(min_h, max_h)
    max_sc = max(left, right - width + 1)
    max_sr = max(top, bottom - height + 1)
    sc = rng.randint(left, max_sc)
    sr = rng.randint(top, max_sr)
    ec = min(sc + width - 1, right)
    er = min(sr + height - 1, bottom)
    return sheet, sc, sr, ec, er


def _hex_to_rgb(hex_color: str) -> int:
    return int(hex_color.lstrip("#"), 16)


def _sheet_has_filter(view: CalcSnap, sheet: str) -> bool:
    body = view["by_sheet"][sheet]
    if body.get("filter") or body.get("filtered_rows"):
        return True
    return any(item["area"][0] == sheet and item.get("auto_filter") for item in view["databases"])


def _overlaps_merge(body: dict[str, Any], sc: int, sr: int, ec: int, er: int) -> bool:
    wanted = set(_rect_addrs(sc, sr, ec, er))
    return bool(wanted & merged_addrs(body["merges"]))


def _shift_formula(formula: str, sheet: str, dcol: int, drow: int, *, keep_absolute_rows: bool = False) -> str:
    """Shift *formula* with the test-side rewriter, keeping ``$`` and other-sheet refs as LibreOffice does."""

    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col + dcol, row + drow)

    return _rewrite_formula(
        formula,
        sheet,
        sheet,
        mapper,
        relative_to_origin=not keep_absolute_rows,
        keep_absolute_rows=keep_absolute_rows,
        off_sheet_ref=True,
    )


def expected_fill(formula: str, sc: int, sr: int, ec: int, er: int, sheet: str = "") -> dict[str, str]:
    """Formula text of each cell after filling *formula* from the top-left of the block."""
    out: dict[str, str] = {}
    for row in range(sr, er + 1):
        for col in range(sc, ec + 1):
            out[format_address(col, row)] = _shift_formula(formula, sheet, col - sc, row - sr)
    return out


def expected_copy(
    view: CalcSnap,
    src_sheet: str,
    ssc: int,
    ssr: int,
    sec: int,
    ser: int,
    dst_sheet: str,
    dsc: int,
    dsr: int,
) -> dict[str, dict[str, Any]]:
    """Destination cells after copying a block: content, look, and shifted formulas."""
    src_cells = view["by_sheet"][src_sheet]["cells"]
    dcol, drow = dsc - ssc, dsr - ssr
    out: dict[str, dict[str, Any]] = {}
    for row in range(ssr, ser + 1):
        for col in range(ssc, sec + 1):
            src = src_cells.get(format_address(col, row))
            dest_addr = format_address(col + dcol, row + drow)
            if src is None:
                out[dest_addr] = {"formula": "", "shown": "", "data": "", "type": "EMPTY", "look": None}
                continue
            moved = copy.deepcopy(src)
            if src["type"] == "FORMULA":
                moved["formula"] = _shift_formula(str(src["formula"]), src_sheet, dcol, drow)
            out[dest_addr] = moved
    return out


def _sort_key(cell: dict[str, Any] | None) -> tuple[int, float, str]:
    """Calc-like ascending key: numbers, then text, then errors, then blanks.

    LibreOffice puts texts before errors (``sc/source/core/data/table3.cxx:1573-1597``).
    An empty-string formula result is a text, not a blank.
    """
    if cell is None:
        return (3, 0.0, "")
    if cell.get("error"):
        return (2, 0.0, "")
    data = cell.get("data")
    if cell.get("type") in ("VALUE", "FORMULA") and isinstance(data, (int, float)) and cell.get("shown", "") != "":
        return (0, float(data), "")
    shown = str(cell.get("shown", ""))
    if shown == "" and cell.get("type") != "FORMULA":
        return (3, 0.0, "")
    return (1, 0.0, shown.lower())


def expected_sort(
    view: CalcSnap,
    sheet: str,
    sc: int,
    sr: int,
    ec: int,
    er: int,
    sort_col: int,
    *,
    has_header: bool,
) -> dict[str, dict[str, Any]]:
    """Cells of the sort range after a stable one-column sort, with formulas kept relative to the row."""
    cells = view["by_sheet"][sheet]["cells"]
    first = sr + 1 if has_header else sr
    data_rows = list(range(first, er + 1))
    indexed = [(_sort_key(cells.get(format_address(sort_col, row))), index, row) for index, row in enumerate(data_rows)]
    indexed.sort(key=lambda item: item[0])
    order = [row for _key, _index, row in indexed]
    out: dict[str, dict[str, Any]] = {}
    if has_header:
        for col in range(sc, ec + 1):
            addr = format_address(col, sr)
            if addr in cells:
                out[addr] = copy.deepcopy(cells[addr])
            else:
                out[addr] = {"formula": "", "shown": "", "data": "", "type": "EMPTY", "look": None}
    for dest_row, src_row in zip(data_rows, order):
        shift = dest_row - src_row
        for col in range(sc, ec + 1):
            src_addr = format_address(col, src_row)
            dest_addr = format_address(col, dest_row)
            src = cells.get(src_addr)
            if src is None:
                out[dest_addr] = {"formula": "", "shown": "", "data": "", "type": "EMPTY", "look": None}
                continue
            moved = copy.deepcopy(src)
            if src["type"] == "FORMULA":
                # LibreOffice does not shift references to other sheets when it sorts.
                moved["formula"] = _shift_formula(str(src["formula"]), sheet, 0, shift, keep_absolute_rows=True)
            out[dest_addr] = moved
    return out


def _cells_match(after_cells: dict[str, Any], expected: dict[str, dict[str, Any]], *, formulas: bool = True) -> bool:
    for addr, want in expected.items():
        got = after_cells.get(addr)
        if want.get("type") == "EMPTY" or (want.get("formula") == "" and want.get("shown") == "" and got is None):
            if got is None or got.get("shown", "") == "":
                continue
            return False
        if got is None:
            return False
        if formulas and want.get("type") == "FORMULA":
            want_formula = str(want.get("formula", ""))
            got_formula = str(got.get("formula", ""))
            if "#REF!" in want_formula or "#REF!" in got_formula:
                if ("#REF!" in want_formula) != ("#REF!" in got_formula):
                    return False
            elif got_formula != want_formula:
                return False
        elif want.get("type") != got.get("type") or want.get("data") != got.get("data"):
            return False
        if want.get("look") is not None and got.get("look") != want.get("look"):
            return False
    return True


def _range_holds_array(body: dict[str, Any], sc: int, sr: int, ec: int, er: int) -> bool:
    for addr in _rect_addrs(sc, sr, ec, er):
        cell = body["cells"].get(addr)
        if cell is not None and cell.get("array"):
            return True
    return False


def _make_write_value(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    drawn = draw_block(view, rng, max_w=1, max_h=1)
    if drawn is None:
        return None
    sheet, sc, sr, _ec, _er = drawn
    addr = format_address(sc, sr)
    value = rng.choice((rng.randint(1, 900), rng.choice(SAMPLE_TEXTS[:2])))

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        if cell is None:
            return False
        if isinstance(value, (int, float)):
            return cell.get("data") == float(value)
        return cell.get("shown") == str(value)

    return _call(
        {"range": [qualify(sheet, addr)], "values": value},
        Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed,
    )


def _hides_look(body: dict[str, Any], cleared: Sequence[str], written: Sequence[str] = ()) -> bool:
    """True when emptying *cleared* leaves a formatted blank outside the used area, where the snapshot cannot see it."""
    cells, blank = body["cells"], body["default_look"]

    def keeps_used(addr: str, cell: dict[str, Any]) -> bool:
        look = cell["look"]
        # A fill or border counts as used (sc/source/core/data/table1.cxx, ScTable::GetPrintArea).
        return (
            (addr not in cleared and cell["type"] != "EMPTY")
            or not look["IsCellBackgroundTransparent"]
            or any(width for width, _color in look["borders"])
        )

    kept = [parse_address(a) for a in (*written, *(a for a, c in cells.items() if keeps_used(a, c)))]
    last_col = max((col for col, _row in kept), default=-1)
    last_row = max((row for _col, row in kept), default=-1)
    return any(
        cell["look"] != blank and (col > last_col or row > last_row)
        for addr, cell in cells.items()
        for col, row in (parse_address(addr),)
    )


def _make_write_block(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    drawn = draw_block(view, rng, min_w=2, min_h=2, max_w=3, max_h=3)
    if drawn is None:
        return None
    sheet, sc, sr, ec, er = drawn
    values: list[list[Any]] = []
    written: list[tuple[str, Any]] = []
    cleared: list[str] = []
    for row in range(sr, er + 1):
        line: list[Any] = []
        for col in range(sc, ec + 1):
            addr = format_address(col, row)
            if rng.random() < 0.3:
                line.append(None)
                cleared.append(addr)
            else:
                item = rng.randint(1, 80)
                line.append(item)
                written.append((addr, item))
        values.append(line)
    if not written:
        values[0][0] = 7
        written.append((format_address(sc, sr), 7))
        if format_address(sc, sr) in cleared:
            cleared.remove(format_address(sc, sr))
    if _hides_look(view["by_sheet"][sheet], cleared, tuple(addr for addr, _val in written)):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        if any(cells.get(addr, {}).get("data") != float(val) for addr, val in written):
            return False
        return all(cells.get(addr, {}).get("shown", "") == "" for addr in cleared)

    allowed = frozenset((sheet, addr) for addr, _val in written) | frozenset((sheet, addr) for addr in cleared)
    return _call(
        {"range": [qualify(sheet, format_range(sc, sr, ec, er))], "values": values},
        Allowed(content=allowed, formula_results=True),
        landed,
    )


def _formula_shapes(
    view: CalcSnap, sheet: str, sc: int, sr: int, ec: int, er: int, rng: random.Random
) -> str:
    used_sc, used_sr, used_ec, used_er = used_box(view, sheet)
    outside = [
        format_address(col, row)
        for row in range(used_sr, used_er + 1)
        for col in range(used_sc, used_ec + 1)
        if not (sc <= col <= ec and sr <= row <= er)
    ]
    if len(outside) >= 2:
        left, above = rng.sample(outside, 2)
        left_col, left_row = parse_address(left)
        above_col, above_row = parse_address(above)
        # LibreOffice reorders a range whose corners are not top-left to bottom-right.
        top_left = format_address(min(left_col, above_col), min(left_row, above_row))
        bottom_right = format_address(max(left_col, above_col), max(left_row, above_row))
        shapes = [f"={left}*2", f"=${index_to_column(above_col)}${above_row + 1}", f"=SUM({top_left}:{bottom_right})", "=1+1"]
    elif outside:
        left = outside[0]
        shapes = [f"={left}*2", f"=SUM({left}:{left})", "=1+1"]
    else:
        shapes = ["=1+1"]
    others = [name for name in editable_sheets(view) if name != sheet]
    if others:
        other = rng.choice(others)
        shapes.append(f"={quote_sheet_name(other)}.A1")
    names = [item["name"] for item in view["names"] if item["scope"] in ("global", sheet)]
    if names:
        shapes.append(f"=SUM({rng.choice(names)})")
    return rng.choice(shapes)


def _make_write_formula(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    drawn = draw_block(view, rng, max_w=1, max_h=1)
    if drawn is None:
        return None
    sheet, sc, sr, _ec, _er = drawn
    addr = format_address(sc, sr)
    formula = _formula_shapes(view, sheet, sc, sr, sc, sr, rng)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell.get("formula") == formula

    return _call(
        {"range": [qualify(sheet, addr)], "values": formula},
        Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed,
    )


def _make_fill(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    down = rng.choice((True, False))
    drawn = draw_block(view, rng, min_w=1 if down else 2, min_h=2 if down else 1, max_w=1 if down else 4, max_h=4 if down else 1)
    if drawn is None:
        return None
    sheet, sc, sr, ec, er = drawn
    if down:
        ec = sc
    else:
        er = sr
    if sc == ec and sr == er:
        return None
    formula = _formula_shapes(view, sheet, sc, sr, ec, er, rng)
    expected = expected_fill(formula, sc, sr, ec, er, sheet)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        return all(cells.get(addr, {}).get("formula") == text for addr, text in expected.items())

    return _call(
        {"range": [qualify(sheet, format_range(sc, sr, ec, er))], "values": formula},
        Allowed(cells=_rect_keys(sheet, sc, sr, ec, er), formula_results=True),
        landed,
    )


def _copied_labels(labels: list[str], ssc: int, ssr: int, sec: int, ser: int, dsc: int, dsr: int) -> list[str]:
    dcol, drow = dsc - ssc, dsr - ssr
    out: list[str] = []
    for label in labels:
        (msc, msr), (mec, mer) = parse_range_string(label)
        if ssc <= msc and ssr <= msr and mec <= sec and mer <= ser:
            out.append(format_range(msc + dcol, msr + drow, mec + dcol, mer + drow))
    return out


def _make_copy_block(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    source = draw_block(view, rng, min_w=1, min_h=1, max_w=2, max_h=2)
    if source is None:
        return None
    src_sheet, ssc, ssr, sec, ser = source
    src_body = view["by_sheet"][src_sheet]
    if any(row in src_body["filtered_rows"] for row in range(ssr, ser + 1)):
        return None
    # Copying one cell of an array writes a broken array formula (follow-up 7786).
    if _range_holds_array(src_body, ssc, ssr, sec, ser):
        return None
    dest_sheet = src_sheet if rng.random() < 0.5 else (draw_sheet(view, rng) or src_sheet)
    dest = draw_block(view, rng, min_w=1, min_h=1, max_w=1, max_h=1, sheet=dest_sheet)
    if dest is None:
        return None
    _ds, dsc, dsr, _dec, _der = dest
    height, width = ser - ssr + 1, sec - ssc + 1
    dec, der = dsc + width - 1, dsr + height - 1
    if dest_sheet == src_sheet and not (dec < ssc or dsc > sec or der < ssr or dsr > ser):
        return None
    expected = expected_copy(view, src_sheet, ssc, ssr, sec, ser, dest_sheet, dsc, dsr)
    dest_keys = _rect_keys(dest_sheet, dsc, dsr, dec, der)
    src_comments = {
        item["cell"]: item
        for item in src_body["comments"]
        if item["cell"] in set(_rect_addrs(ssc, ssr, sec, ser))
    }
    src_validation = {
        item["cell"]: item
        for item in src_body["validation"]
        if item["cell"] in set(_rect_addrs(ssc, ssr, sec, ser))
    }
    src_cf = _conditional_by_cell(src_body["conditional"], src_sheet)
    expected_merges = _copied_labels(src_body["merges"], ssc, ssr, sec, ser, dsc, dsr)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        dest_body = after["by_sheet"].get(dest_sheet, {})
        if not _cells_match(dest_body.get("cells", {}), expected):
            return False
        dest_comments = {item["cell"]: item for item in dest_body.get("comments", [])}
        dcol, drow = dsc - ssc, dsr - ssr
        for src_addr, item in src_comments.items():
            col, row = parse_address(src_addr)
            dest_item = dest_comments.get(format_address(col + dcol, row + drow))
            if dest_item is None or dest_item.get("text") != item.get("text"):
                return False
        dest_validation = {item["cell"]: item for item in dest_body.get("validation", [])}
        for src_addr, item in src_validation.items():
            col, row = parse_address(src_addr)
            dest_item = dest_validation.get(format_address(col + dcol, row + drow))
            if dest_item is None:
                return False
            want = {key: value for key, value in item.items() if key != "cell"}
            got = {key: value for key, value in dest_item.items() if key != "cell"}
            if got != want:
                return False
        dest_merges = set(dest_body.get("merges", []))
        if any(label not in dest_merges for label in expected_merges):
            return False
        dest_cf = _conditional_by_cell(dest_body.get("conditional", []), dest_sheet)
        for src_addr in _rect_addrs(ssc, ssr, sec, ser):
            col, row = parse_address(src_addr)
            dest_addr = format_address(col + dcol, row + drow)
            if dest_cf.get(dest_addr, []) != src_cf.get(src_addr, []):
                return False
        return True

    return _call(
        {"range": [qualify(dest_sheet, format_address(dsc, dsr))], "source": qualify(src_sheet, format_range(ssc, ssr, sec, ser))},
        Allowed(
            cells=dest_keys,
            formula_results=True,
            comments=dest_keys,
            validation=dest_keys,
            conditional=dest_keys,
            merges=frozenset(
                (dest_sheet, label)
                for label in view["by_sheet"][dest_sheet]["merges"]
                if _merge_hits(label, dsc, dsr, dec, der)
            )
            | frozenset((dest_sheet, label) for label in expected_merges),
        ),
        landed,
    )


def _merge_hits(label: str, sc: int, sr: int, ec: int, er: int) -> bool:
    (msc, msr), (mec, mer) = parse_range_string(label)
    return not (mec < sc or msc > ec or mer < sr or msr > er)


def _make_clear(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    drawn = draw_block(view, rng, max_w=2, max_h=2)
    if drawn is None:
        return None
    sheet, sc, sr, ec, er = drawn
    addrs = _rect_addrs(sc, sr, ec, er)
    if _hides_look(view["by_sheet"][sheet], addrs):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        return all(cells.get(addr, {}).get("shown", "") == "" for addr in addrs)

    return _call(
        {"range": [qualify(sheet, format_range(sc, sr, ec, er))], "values": ""},
        Allowed(content=_rect_keys(sheet, sc, sr, ec, er), formula_results=True),
        landed,
    )


def _styled_look(look: dict[str, Any], kind: str, args: dict[str, Any]) -> dict[str, Any]:
    out = dict(look)
    if kind == "bold":
        out["CharWeight"] = 150.0
    elif kind == "color":
        out["CellBackColor"] = _hex_to_rgb(str(args["bg_color"]))
        out["IsCellBackgroundTransparent"] = False
    elif kind == "size":
        out["CharHeight"] = args["font_size"]
    elif kind == "number_format":
        out["number_format"] = args["number_format"]
    return out


def _make_style(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    # Formatted blank cells outside the used area are not in the snapshot, so a
    # style draw has to stay inside that area or landed cannot see the look.
    drawn = draw_block(view, rng, max_w=2, max_h=2, used_only=True)
    if drawn is None:
        return None
    sheet, sc, sr, ec, er = drawn
    kind = rng.choice(("bold", "color", "size", "number_format", "borders"))
    args: dict[str, Any] = {"range": [qualify(sheet, format_range(sc, sr, ec, er))]}
    if kind == "bold":
        args["bold"] = True
    elif kind == "color":
        args["bg_color"] = rng.choice(_COLORS)
    elif kind == "size":
        args["font_size"] = rng.choice(_FONT_SIZES)
    elif kind == "number_format":
        args["number_format"] = rng.choice(_NUMBER_FORMATS)
    else:
        args["border_mode"] = "all"
    keys = _rect_keys(sheet, sc, sr, ec, er)
    body = view["by_sheet"][sheet]
    default_look = body.get("default_look") or {}

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        before_cells = body["cells"]
        for addr in _rect_addrs(sc, sr, ec, er):
            got = cells.get(addr)
            old = before_cells.get(addr, {}).get("look") or default_look
            look = (got or {}).get("look") or {}
            if kind == "borders":
                borders = look.get("borders")
                if borders is None or borders == ((0, 0), (0, 0), (0, 0), (0, 0)):
                    return False
                continue
            want = _styled_look(old, kind, args)
            got_look = {key: value for key, value in look.items() if key != "borders"}
            want_look = {key: value for key, value in want.items() if key != "borders"}
            if got_look != want_look:
                return False
        return True

    return _call(args, Allowed(look=keys, formula_results=True), landed)


def _make_insert(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    sc, sr, ec, er = used_box(view, sheet)
    if rng.choice((True, False)):
        at = rng.randint(sr, er)

        def landed(before: CalcSnap, after: CalcSnap) -> bool:
            expected = _apply_row_insert(before, sheet, at)
            want = expected["by_sheet"][sheet]["cells"]
            got = after["by_sheet"].get(sheet, {}).get("cells", {})
            return all(
                got.get(addr, {}).get("formula") == cell.get("formula")
                for addr, cell in want.items()
            )

        return _call(
            {"structure_type": "rows", "start": at + 1, "count": 1, "sheet": sheet},
            Allowed(insert_row=(sheet, at), formula_results=True),
            landed,
        )
    at = rng.randint(sc, ec)

    def landed_col(before: CalcSnap, after: CalcSnap) -> bool:
        expected = _apply_col_insert(before, sheet, at)
        want = expected["by_sheet"][sheet]["cells"]
        got = after["by_sheet"].get(sheet, {}).get("cells", {})
        return all(
            got.get(addr, {}).get("formula") == cell.get("formula")
            for addr, cell in want.items()
        )

    return _call(
        {"structure_type": "columns", "start": index_to_column(at), "count": 1, "sheet": sheet},
        Allowed(insert_col=(sheet, at), formula_results=True),
        landed_col,
    )


def _make_delete(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    sc, sr, ec, er = used_box(view, sheet)
    if rng.choice((True, False)):
        if er < sr:
            return None
        at = rng.randint(sr, er)
        # Board issue 84: a #REF! left by a delete can come back to life.
        if delete_adds_ref_error(view, sheet, at, axis="row"):
            return None

        def landed(before: CalcSnap, after: CalcSnap) -> bool:
            expected = apply_row_delete(before, sheet, at)
            want = expected["by_sheet"][sheet]["cells"]
            got = after["by_sheet"].get(sheet, {}).get("cells", {})
            return all(got.get(addr, {}).get("formula") == cell.get("formula") for addr, cell in want.items())

        return _call(
            {"structure_type": "rows", "start": at + 1, "count": 1, "sheet": sheet},
            Allowed(delete_row=(sheet, at), formula_results=True),
            landed,
        )
    if ec < sc:
        return None
    at = rng.randint(sc, ec)
    if delete_adds_ref_error(view, sheet, at, axis="col"):
        return None

    def landed_col(before: CalcSnap, after: CalcSnap) -> bool:
        expected = _apply_col_delete(before, sheet, at)
        want = expected["by_sheet"][sheet]["cells"]
        got = after["by_sheet"].get(sheet, {}).get("cells", {})
        return all(got.get(addr, {}).get("formula") == cell.get("formula") for addr, cell in want.items())

    return _call(
        {"structure_type": "columns", "start": index_to_column(at), "count": 1, "sheet": sheet},
        Allowed(delete_col=(sheet, at), formula_results=True),
        landed_col,
    )


def _make_sort(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    # Board issue 87: a sort of another range can drop a filter on the same sheet.
    if _sheet_has_filter(view, sheet):
        return None
    sc, sr, ec, er = used_box(view, sheet)
    if er - sr < 2 or ec < sc:
        return None
    body = view["by_sheet"][sheet]
    if _overlaps_merge(body, sc, sr, ec, er):
        return None
    # Board 7783: LibreOffice refuses to sort a range that holds an array formula
    # (sc/source/ui/docshell/dbdocfun.cxx:666-673, bNoMatrixAtAll).
    if _range_holds_array(body, sc, sr, ec, er):
        return None
    sort_col = rng.randint(sc, ec)
    expected = expected_sort(view, sheet, sc, sr, ec, er, sort_col, has_header=True)
    data_rows = range(sr + 1, er + 1)
    addrs = [format_address(col, row) for row in data_rows for col in range(sc, ec + 1)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        after_cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        before_cells = before["by_sheet"][sheet]["cells"]
        if any(
            after_cells.get(format_address(col, sr), {}).get("shown") != before_cells.get(format_address(col, sr), {}).get("shown")
            for col in range(sc, ec + 1)
        ):
            return False
        return _cells_match(after_cells, expected, formulas=True)

    return _call(
        {
            "range": [qualify(sheet, format_range(sc, sr, ec, er))],
            "sort_column": sort_col - sc,
            "has_header": True,
        },
        Allowed(
            cells=frozenset((sheet, addr) for addr in addrs),
            formula_results=True,
            comments=frozenset((sheet, addr) for addr in addrs),
            validation=frozenset((sheet, addr) for addr in addrs),
            sort_rows=(sheet, sc, sr + 1, ec, er),
        ),
        landed,
    )


def _filter_range(view: CalcSnap, sheet: str) -> tuple[int, int, int, int] | None:
    sc, sr, ec, er = used_box(view, sheet)
    if er <= sr or ec < sc:
        return None
    return sc, sr, ec, er


def _make_clear_filter(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    del rng
    for sheet in editable_sheets(view):
        if not _sheet_has_filter(view, sheet):
            continue
        area = _filter_range(view, sheet)
        if area is None:
            continue
        sc, sr, ec, er = area
        db_names = frozenset(item["name"] for item in view["databases"] if item["area"][0] == sheet)

        def landed_clear(_before: CalcSnap, after: CalcSnap, sheet: str = sheet) -> bool:
            return not after["by_sheet"][sheet]["filtered_rows"]

        return _call(
            {"range": [qualify(sheet, format_range(sc, sr, ec, er))], "has_header": True},
            Allowed(filter_rows=(sheet, sr + 1, er), database_filters=db_names),
            landed_clear,
        )
    return None


def _make_filter(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    body = view["by_sheet"][sheet]
    if _sheet_has_filter(view, sheet):
        return None
    area = _filter_range(view, sheet)
    if area is None:
        return None
    sc, sr, ec, er = area
    field = rng.randint(0, ec - sc)
    values = [
        str(body["cells"].get(format_address(sc + field, row), {}).get("shown", ""))
        for row in range(sr + 1, er + 1)
    ]
    choices = [value for value in values if value]
    if not choices:
        return None
    wanted = rng.choice(choices)
    expected_hidden = [row for row in range(sr + 1, er + 1) if str(body["cells"].get(format_address(sc + field, row), {}).get("shown", "")) != wanted]

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        hidden = [row for row in after["by_sheet"][sheet]["filtered_rows"] if sr + 1 <= row <= er]
        return hidden == expected_hidden

    return _call(
        {
            "range": [qualify(sheet, format_range(sc, sr, ec, er))],
            "has_header": True,
            "criteria": [{"field": field, "operator": "EQUAL", "value": wanted}],
        },
        Allowed(filter_rows=(sheet, sr + 1, er)),
        landed,
    )


def _make_rename_name(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    if not view["names"]:
        return None
    item = rng.choice(view["names"])
    new_name = f"{item['name']}X"
    taken = {(entry["scope"], entry["name"]) for entry in view["names"]}
    if (item["scope"], new_name) in taken:
        return None

    def landed_rename(_before: CalcSnap, after: CalcSnap) -> bool:
        names = {(entry["scope"], entry["name"]) for entry in after["names"]}
        return (item["scope"], item["name"]) not in names and (item["scope"], new_name) in names

    args: dict[str, Any] = {"name": item["name"], "new_name": new_name}
    if item["scope"] != "global":
        args["scope"] = item["scope"]
    return _call(args, Allowed(name_renamed=(item["scope"], item["name"], new_name), formula_results=True), landed_rename)


def _make_name(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    drawn = draw_block(view, rng, max_w=1, max_h=1, sheet=sheet)
    if drawn is None:
        return None
    _s, sc, sr, _ec, _er = drawn
    if rng.random() < 0.25:
        name = rng.choice(_CELL_NAME_NAMES)
    else:
        name = f"RandName{rng.randrange(10, 99)}"
    if any(item["name"] == name for item in view["names"]):
        return None
    content = f"${quote_sheet_name(sheet)}.${index_to_column(sc)}${sr + 1}"

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return any(item["name"] == name and item.get("content") == content for item in after["names"])

    return _call(
        {"name": name, "content": content},
        Allowed(names=frozenset({("global", name)})),
        landed,
    )


def _make_sheet_copy(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheets = editable_sheets(view)
    if not sheets:
        return None
    name = rng.choice(sheets)
    body = view["by_sheet"][name]
    names = {item["name"] for item in view["sheets"]}
    new_name = f"{name}Copy"
    suffix = 2
    while new_name in names:
        new_name = f"{name}Copy{suffix}"
        suffix += 1
    skip = frozenset({".xlsx"}) if any(cell.get("runs") for cell in body["cells"].values()) else frozenset()

    def landed_copy(_before: CalcSnap, after: CalcSnap) -> bool:
        return new_name in {item["name"] for item in after["sheets"]}

    return _call(
        {"source": name, "new_name": new_name},
        Allowed(sheet_copied=(name, new_name)),
        landed_copy,
        skip_save_formats=skip,
    )


def _make_sheet_rename(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheets = editable_sheets(view)
    if not sheets:
        return None
    name = rng.choice(sheets)
    names = {item["name"] for item in view["sheets"]}
    new_name = f"{name}X"
    if new_name in names:
        return None

    def landed_rename(_before: CalcSnap, after: CalcSnap) -> bool:
        after_names = {item["name"] for item in after["sheets"]}
        return name not in after_names and new_name in after_names

    return _call(
        {"old_name": name, "new_name": new_name},
        Allowed(sheet_renamed=(name, new_name)),
        landed_rename,
    )


def _make_sheet_move(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheets = editable_sheets(view)
    if len(view["sheets"]) < 2 or not sheets:
        return None
    name = rng.choice(sheets)
    position = rng.randrange(0, len(view["sheets"]))
    current = next(index for index, item in enumerate(view["sheets"]) if item["name"] == name)
    if position == current:
        position = (position + 1) % len(view["sheets"])

    def landed_move(_before: CalcSnap, after: CalcSnap) -> bool:
        return after["sheets"][position]["name"] == name

    return _call(
        {"sheet": name, "position": position},
        Allowed(sheet_moved=(name, position), active_sheet=True),
        landed_move,
    )


def _substring_hits(view: CalcSnap, sheet: str, word: str) -> list[str]:
    needle = word.lower()
    hits: list[str] = []
    for addr, cell in view["by_sheet"][sheet]["cells"].items():
        if needle in str(cell.get("shown", "")).lower() or needle in str(cell.get("formula", "")).lower():
            hits.append(addr)
    return hits


def _make_replace(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    unique: list[tuple[str, str, str]] = []
    for sheet, body in view["by_sheet"].items():
        if sheet not in editable_sheets(view):
            continue
        for addr, cell in body["cells"].items():
            text = str(cell.get("shown", ""))
            if cell.get("type") == "TEXT" and text.isalpha() and len(text) >= 4:
                hits = _substring_hits(view, sheet, text)
                if hits == [addr]:
                    unique.append((sheet, text, addr))
    if not unique:
        return None
    sheet, text, addr = rng.choice(unique)
    replacement = f"{text}X"

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell.get("shown") == replacement

    return _call(
        {"search": text, "replace": replacement, "sheet": sheet},
        Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed,
    )


def _make_merge(view: CalcSnap, rng: random.Random) -> CalcCall | None:
    sheet = draw_sheet(view, rng)
    if sheet is None:
        return None
    body = view["by_sheet"][sheet]
    if body["merges"] and rng.random() < 0.5:
        label = rng.choice(body["merges"])
        (sc, sr), (ec, er) = parse_range_string(label)

        def landed_unmerge(_before: CalcSnap, after: CalcSnap) -> bool:
            return label not in after["by_sheet"][sheet]["merges"]

        return _call(
            {"range": [qualify(sheet, label)], "unmerge": True},
            Allowed(merges=frozenset({(sheet, label)}), look=_rect_keys(sheet, sc, sr, ec, er)),
            landed_unmerge,
        )
    drawn = draw_block(view, rng, min_w=2, min_h=1, max_w=2, max_h=2, sheet=sheet)
    if drawn is None:
        return None
    _s, sc, sr, ec, er = drawn
    if _overlaps_merge(body, sc, sr, ec, er):
        return None
    occupied = set(body["cells"]) | merged_addrs(body["merges"])
    # A merge of empty cells past the used area is not in the snapshot.
    if not any(format_address(col, row) in occupied for row in range(sr, er + 1) for col in range(sc, ec + 1)):
        return None
    label = format_range(sc, sr, ec, er)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return label in after["by_sheet"][sheet]["merges"]

    return _call(
        {"range": [qualify(sheet, label)]},
        Allowed(cells=_rect_keys(sheet, sc, sr, ec, er), merges=frozenset({(sheet, label)}), look=_rect_keys(sheet, sc, sr, ec, er)),
        landed,
    )


WRITE_VALUE = Action("random_write_value", "write_range", "cells", _make_write_value)
WRITE_BLOCK = Action("random_write_block", "write_range", "cells", _make_write_block)
WRITE_FORMULA = Action("random_write_formula", "write_range", "cells", _make_write_formula)
FILL = Action("random_fill", "write_range", "cells", _make_fill)
COPY_BLOCK = Action("random_copy_block", "write_range", "cells", _make_copy_block)
CLEAR = Action("random_clear", "write_range", "cells", _make_clear)
STYLE = Action("random_style", "set_style", "look", _make_style)
INSERT = Action("random_insert", "insert_structure", "structure", _make_insert)
DELETE = Action("random_delete", "delete_structure", "structure", _make_delete)
SORT = Action("random_sort", "sort_range", "cells", _make_sort)
FILTER = Action("random_filter", "sheet_apply_filter", "filter", _make_filter)
CLEAR_FILTER = Action("random_clear_filter", "sheet_clear_filter", "filter", _make_clear_filter)
NAME = Action("random_name", "named_range_add", "names", _make_name)
RENAME_NAME = Action("random_rename_name", "named_range_edit", "names", _make_rename_name)
SHEET_COPY = Action("random_sheet_copy", "sheet_copy", "sheets", _make_sheet_copy)
SHEET_RENAME = Action("random_sheet_rename", "sheet_rename", "sheets", _make_sheet_rename)
SHEET_MOVE = Action("random_sheet_move", "sheet_move", "sheets", _make_sheet_move)
REPLACE = Action("random_replace", "replace_cells", "cells", _make_replace)
MERGE = Action("random_merge", "merge_cells", "structure", _make_merge)

# Fourteen kinds from the plan; insert/delete, filter/clear, add/rename, and copy/rename/move
# each need their own tool, so the catalog has one Action per tool.
# Sheet delete is left out because of issue 83.
CALC_RANDOM_ACTIONS: tuple[Action[CalcSnap, Allowed], ...] = (
    WRITE_VALUE,
    WRITE_BLOCK,
    WRITE_FORMULA,
    FILL,
    COPY_BLOCK,
    CLEAR,
    STYLE,
    INSERT,
    DELETE,
    SORT,
    FILTER,
    CLEAR_FILTER,
    NAME,
    RENAME_NAME,
    SHEET_COPY,
    SHEET_RENAME,
    SHEET_MOVE,
    REPLACE,
    MERGE,
)

# Random draws may miss a known Undo bug, so --each must not treat a passing draw as XPASS.
CALC_RANDOM_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("random_replace", "undo"): "Undo of Replace All can leave formula results stale (issue 57)",
    ("random_insert", "undo"): "Undo of an inserted row or column can drop number formats (issue 88)",
    ("random_delete", "undo"): "Undo of a deleted row or column can drop number formats (issue 88)",
    ("random_copy_block", "undo"): "Undo of a copied block leaves dependent sums stale (follow-up 7784)",
    ("random_write_formula", "undo"): "Undo leaves an inherited percent format on General formula cells (follow-up 7785)",
    ("random_fill", "undo"): "Undo leaves an inherited percent format on General formula cells (follow-up 7785)",
    ("random_style", "undo"): "Undo leaves an inherited percent format on General formula cells (follow-up 7785)",
}

CALC_RANDOM_TARGET: AppTarget[CalcSnap, Allowed] = AppTarget(
    name="calc-random",
    app=CALC_APP,
    actions=CALC_RANDOM_ACTIONS,
    known_failures=CALC_RANDOM_KNOWN_FAILURES,
    open_doc=open_active_workbook,
)
