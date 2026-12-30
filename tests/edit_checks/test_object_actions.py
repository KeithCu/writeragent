# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for what the object edits accept as landed, on hand-made snapshots."""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest

from tests.edit_checks.object_actions import OBJECT_ACTIONS, OBJECT_TARGETS, ObjCall
from tests.edit_checks.object_snapshot import object_differences

_SALES = (("Apples", 3.0, 1.5), ("Pears", 5.0, 2.0), ("Plums", 2.0, 3.0))


def _call(app: str, name: str, view: Any) -> ObjCall:
    action = next(action for action in OBJECT_ACTIONS[app] if action.name == name)
    call = action.make(view, random.Random(0))
    assert call is not None
    return call


def _snap(page: int, **objects: Any) -> Any:
    pages: list[dict[str, Any]] = [{} for _idx in range(page + 1)]
    pages[page] = {f"{page}/{name}": obj for name, obj in objects.items()}
    return {"_objects": pages, "_meta": {}}


def _chart(series: int) -> dict[str, Any]:
    """A Calc chart of the first *series* number columns of Sales.A1:C4."""
    chart = {
        "diagram_type": "BarDiagram",
        "titles": {"main": ""},
        "row_descriptions": tuple(row[0] for row in _SALES),
        "col_descriptions": ("Qty", "Price")[:series],
        "data": tuple(row[1 : series + 1] for row in _SALES),
    }
    return {"kind": "chart", "name": "C", "ranges": ("old",), "chart": chart}


def _with_zero_data(snap: Any) -> Any:
    out = copy.deepcopy(snap)
    chart = out["_objects"][0]["0/C"]["chart"]
    chart["data"] = tuple(tuple(0.0 for _v in row) for row in chart["data"])
    return out


def test_calc_chart_edits_check_the_plotted_values() -> None:
    edited = _snap(0, C=_chart(2))
    edit = _call("calc", "chart_data", _snap(0, C=_chart(1)))
    assert edit.landed(_snap(0, C=_chart(1)), edited)
    assert not edit.landed(_snap(0, C=_chart(1)), _with_zero_data(edited))

    create = _call("calc", "chart_create", _snap(0))
    chart = _chart(1)
    kind = {"bar": "Bar", "column": "Bar", "line": "Line", "pie": "Pie"}[create.args["chart_type"]]
    chart["chart"].update(diagram_type=f"{kind}Diagram", titles={"main": create.args["title"]})
    created = _snap(0, C=chart)
    assert create.landed(_snap(0), created)
    assert not create.landed(_snap(0), _with_zero_data(created))


def test_only_a_chart_data_edit_may_change_the_source_range() -> None:
    before = _snap(0, C=_chart(1))
    after = copy.deepcopy(before)
    after["_objects"][0]["0/C"]["ranges"] = ("new",)
    assert object_differences(before, after, _call("calc", "chart_titles", before).allowed)
    assert object_differences(before, after, _call("calc", "chart_data", before).allowed) == []


def test_batch_create_checks_each_shape_type() -> None:
    old = {"kind": "preset", "Type": "rectangle", "name": "Old", "RotateAngle": 0, "AnchorType": None}
    before = _snap(3, Old=old)
    call = _call("impress", "shape_many_create", before)
    made = {
        f"New{i}": {
            **old,
            "kind": {"text": "textbox", "line": "line"}.get(args["shape_type"], "preset"),
            "Type": args["shape_type"],
            "text": args.get("text", ""),
            "pos": (args["x"], args["y"]),
            "size": (args["width"], args["height"]),
        }
        for i, args in enumerate(call.args["shapes"])
    }
    assert call.landed(before, _snap(3, Old=old, **made))
    stars = {name: {**obj, "kind": "preset", "Type": "star5"} for name, obj in made.items()}
    assert not call.landed(before, _snap(3, Old=old, **stars))


def test_fill_control_keeps_the_other_control_fields() -> None:
    control = {"model": "Edit", "group": "Field", "label": "Name", "text": "start"}
    before = _snap(3, Field={"kind": "control", "name": "Field", "control": control})
    call = _call("impress", "shape_fill_control", before)
    filled = {**control, "text": call.args["fields"][0]["value"]}
    assert call.landed(before, _snap(3, Field={"kind": "control", "name": "Field", "control": filled}))
    relabelled = {**filled, "label": "Changed"}
    assert not call.landed(before, _snap(3, Field={"kind": "control", "name": "Field", "control": relabelled}))


def _recharted(snap: Any, **changes: Any) -> Any:
    out = copy.deepcopy(snap)
    out["_objects"][0]["0/C"]["chart"].update(changes)
    return out


def test_chart_colors_expects_every_series_to_change() -> None:
    before = _snap(0, C=_chart(2))
    before["_objects"][0]["0/C"]["chart"]["colors"] = (1, 2)
    call = _call("calc", "chart_colors", before)
    color = int(call.args["colors"][0][1:], 16)
    assert call.landed(before, _recharted(before, colors=(color, color)))
    assert not call.landed(before, _recharted(before, colors=(color, 2)))


@pytest.mark.parametrize(("key", "other"), [("percent", "stacked"), ("stacked", "percent")])
def test_chart_stacking_flag_switches_the_other_off(key: str, other: str) -> None:
    before = _snap(0, C=_chart(2))
    before["_objects"][0]["0/C"]["chart"].update({key: False, other: True})
    call = _call("calc", f"chart_{key}", before)
    assert call.landed(before, _recharted(before, **{key: True, other: False}))
    assert not call.landed(before, _recharted(before, **{key: True}))


def test_calc_object_known_failures_for_version_include_rotated_shape_bugs_before_26_8() -> None:
    target = OBJECT_TARGETS["calc"]
    old_known = target.known_for_version((26, 2))
    new_known = target.known_for_version((26, 8))
    for name in ("shape_connect", "shape_diagram_custom", "shape_edit_rotate"):
        assert (name, "save.xlsx") in old_known
        assert (name, "save.xlsx") not in new_known
    # shape_diagram_vertical_flow already has a version-independent connector-loop entry, kept via setdefault.
    assert "connector loops" in old_known[("shape_diagram_vertical_flow", "save.xlsx")]
    assert "connector loops" in new_known[("shape_diagram_vertical_flow", "save.xlsx")]
