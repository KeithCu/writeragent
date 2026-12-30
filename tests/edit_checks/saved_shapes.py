# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""What LibreOffice changes about an untouched shape when it saves a file and opens it again.

:func:`match_saved_shapes` takes those changes out of the snapshots before the object edits' save
check compares them. Everything else about a shape still counts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from tests.edit_checks.impress import _rewrite_connectors

Snap = dict[str, Any]

# 1/100 mm. The Office formats store EMU and LibreOffice rounds both ways; a flipped shape moves up to 4 in .odt too.
_ROUNDING = 5
_GEOMETRY = frozenset({"size", "pos", "position", "place", "LeftMargin", "RightMargin", "TopMargin", "BottomMargin"})
# An Office file has one shape element for all of these, and LibreOffice opens it as a CustomShape.
_CUSTOM = frozenset({"TextShape", "RectangleShape", "EllipseShape", "PolyPolygonShape", "ClosedBezierShape"})
_NO_FILL = frozenset({"ConnectorShape", "LineShape"})
# .pptx gets the Microsoft font that has the same letter widths.
_OFFICE_FONTS = {"Arial": "Liberation Sans", "Times New Roman": "Liberation Serif", "Courier New": "Liberation Mono"}
_START, _LEFT = 5, 0  # ParagraphAdjust as stored: .pptx has no "start", left-to-right text comes back as "left"


def _near(value: Any, reference: Any) -> Any:
    """*reference* where *value* differs from it by rounding only, else *value*."""
    if isinstance(value, tuple) and isinstance(reference, tuple) and len(value) == len(reference):
        return tuple(_near(v, r) for v, r in zip(value, reference))
    if type(value) is int and type(reference) is int and abs(value - reference) <= _ROUNDING:
        return reference
    return value


def _snap_geometry(shape: Any, reference: Any) -> Any:
    if not isinstance(shape, Mapping) or not isinstance(reference, Mapping):
        return shape
    return {key: _near(val, reference.get(key)) if key in _GEOMETRY else val for key, val in shape.items()}


def _custom_type(shape: Mapping[str, Any]) -> dict[str, Any]:
    prefix, _dot, kind = str(shape["type"]).rpartition(".")
    return {**shape, "type": f"{prefix}{_dot}CustomShape"} if kind in _CUSTOM else dict(shape)


def _pptx_shape(shape: Mapping[str, Any]) -> dict[str, Any]:
    out = _custom_type(shape)
    if shape["type"] in _NO_FILL:
        out["fill"] = None
    if isinstance(out.get("rotation"), int):
        # A line's angle is worked out from its end points, which .pptx rounds, so it comes back a few 1/100 degree off.
        out["rotation"] = round(out["rotation"], -1)
    if "text" in out:
        out["text"] = [_pptx_paragraph(par) for par in out["text"]]
    if "children" in out:
        out["children"] = [_pptx_shape(child) for child in out["children"]]
    return out


def _pptx_paragraph(par: Mapping[str, Any]) -> dict[str, Any]:
    runs = [
        (text, tuple((name, _OFFICE_FONTS.get(val, val) if name == "CharFontName" else val) for name, val in props), *rest)
        for text, props, *rest in par["runs"]
    ]
    return {**par, "runs": type(par["runs"])(runs), "align": _LEFT if par.get("align") == _START else par.get("align")}


def _pptx_snap(snap: Snap) -> Snap:
    """*snap* without form controls, which .pptx drops, and with each shape as .pptx can hold it."""
    slides = []
    for slide in snap["slides"]:
        kept = [idx for idx, shape in enumerate(slide["shapes"]) if shape["type"] != "ControlShape"]
        shapes = _rewrite_connectors([slide["shapes"][idx] for idx in kept], {old: new for new, old in enumerate(kept)})
        slides.append({**slide, "shapes": [_pptx_shape(shape) for shape in shapes]})
    return {**snap, "slides": slides}


def _xlsx_sheet(sheet: Mapping[str, Any]) -> dict[str, Any]:
    """*sheet* with each shape as .xlsx can hold it, and a name for each shape that lost its own.

    A shape without a name goes by its place in the drawing order, which every edit before it moves.
    """
    counts: Counter[str] = Counter()
    shapes = []
    for shape in sheet["shapes"]:
        shape = _custom_type(shape)
        kind = shape["type"].rpartition(".")[2]
        if not shape["name"]:
            counts[kind] += 1
            shape = {**shape, "name": f"{kind} {counts[kind]}"}
        shapes.append(shape)
    return {**sheet, "shapes": shapes}


def _xlsx_snap(snap: Snap) -> Snap:
    return {**snap, "by_sheet": {name: _xlsx_sheet(sheet) for name, sheet in snap["by_sheet"].items()}}


def _snap_xlsx_geometry(saved: Snap, opened: Snap) -> Snap:
    sheets = dict(saved["by_sheet"])
    for name, sheet in opened["by_sheet"].items():
        if name in sheets:
            by_name = {shape["name"]: shape for shape in sheet["shapes"]}
            sheets[name] = {**sheets[name], "shapes": [_snap_geometry(shape, by_name.get(shape["name"])) for shape in sheets[name]["shapes"]]}
    return {**saved, "by_sheet": sheets}


def _without_shape_anchors(blocks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """*blocks* without the drawing shapes anchored in them: .docx turns "to paragraph" into "to character"."""
    return [
        {**block, "runs": [run for run in block["runs"] if tuple(run[:2]) != ("object", "shape")]} if "runs" in block else dict(block)
        for block in blocks
    ]


def _shape_state(snap: Snap) -> tuple[int, list[list[tuple[Any, ...]]], list[Any]]:
    """What changes when an edit adds, deletes, moves, or re-anchors a shape in a Writer snapshot."""
    body = snap["body"]
    runs = [
        [tuple(run) for run in block.get("runs", ()) if tuple(run[:2]) == ("object", "shape")]
        for block in body
    ]
    return len(snap["parts"]["shapes"]), runs, [block.get("anchored") for block in body]


def _snap_shapes(snap: Snap, reference: Snap) -> Snap:
    """*snap* with each shape that differs from one in *reference* by rounding only replaced by that one."""
    rest, shapes = list(reference["parts"]["shapes"]), []
    after = snap["parts"]["shapes"]
    for new in after:
        same = next((old for old in rest if _snap_geometry(new, old) == old), None)
        if same is not None:
            rest.remove(same)
        shapes.append(new if same is None else same)
    return {**snap, "parts": {**snap["parts"], "shapes": type(after)(sorted(shapes, key=repr))}}


def _writer_snaps(states: list[Snap], initial: Snap, final: Snap, fmt: str) -> tuple[list[Snap], Snap, Snap]:
    # An edit can move a shape by no more than rounding does. Snapping the open and the saved
    # copies alike keeps such a move from looking like one the saved file lost. A move this small
    # is no longer checked for being lost on save, and a move close to _ROUNDING can still be
    # reported wrongly if it is snapped in one pair and not the other.
    states = [*states[:-1], _snap_shapes(states[-1], states[0])]
    final = _snap_shapes(final, initial)
    # When the edit leaves shapes untouched, both saved copies went through the same .docx
    # anchor conversion, so keeping the runs still catches a moved or re-anchored shape.
    if fmt == ".docx" and _shape_state(states[0]) != _shape_state(states[-1]):
        states = [{**s, "body": _without_shape_anchors(s["body"])} for s in states]
        initial = {**initial, "body": _without_shape_anchors(initial["body"])}
        final = {**final, "body": _without_shape_anchors(final["body"])}
    return states, initial, final


def match_saved_shapes(states: Sequence[Snap], initial: Snap, final: Snap, fmt: str) -> tuple[list[Snap], Snap, Snap]:
    """Return the open *states* and the two saved copies with LibreOffice's own shape changes for *fmt* taken out."""
    states = list(states)
    if fmt == ".pptx":
        return [_pptx_snap(s) for s in states], _pptx_snap(initial), _pptx_snap(final)
    if fmt == ".xlsx":
        states = [_xlsx_snap(s) for s in states]
        return states, _snap_xlsx_geometry(_xlsx_snap(initial), states[0]), _snap_xlsx_geometry(_xlsx_snap(final), states[-1])
    if fmt in (".odt", ".docx"):
        return _writer_snaps(states, initial, final, fmt)
    return states, initial, final
