# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :func:`~tests.edit_checks.saved_shapes.match_saved_shapes`."""

from __future__ import annotations

import copy
from typing import Any

from tests.edit_checks.saved_shapes import match_saved_shapes


def _pptx_snap(shapes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"slides": [{"shapes": shapes}]}


def test_pptx_drops_controls_rewrites_connectors_and_normalizes_shapes() -> None:
    rect = {
        "type": "RectangleShape",
        "fill": 0x112233,
        "rotation": 123,
        "text": [
            {
                "align": 5,
                "runs": (
                    ("hi", (("CharFontName", "Arial"), ("CharHeight", 12))),
                    ("yo", (("CharFontName", "DejaVu Sans"),)),
                ),
            },
            {"align": 2, "runs": []},
        ],
    }
    ctrl = {"type": "ControlShape"}
    line = {"type": "LineShape", "fill": 0xFFFFFF}
    conn = {
        "type": "ConnectorShape",
        "fill": 0x445566,
        "connector": {"start": (0,), "end": (1,)},
    }
    group = {
        "type": "GroupShape",
        "children": [{"type": "EllipseShape", "fill": 0xAABBCC}],
    }
    snap = _pptx_snap([rect, ctrl, line, conn, group])

    [out], _init, _final = match_saved_shapes([snap], snap, snap, ".pptx")
    shapes = out["slides"][0]["shapes"]
    assert len(shapes) == 4

    out_rect, out_line, out_conn, out_group = shapes
    assert out_rect["type"] == "CustomShape"
    assert out_rect["fill"] == 0x112233
    assert out_rect["rotation"] == 120
    assert out_rect["text"][0]["align"] == 0
    assert out_rect["text"][0]["runs"] == (
        ("hi", (("CharFontName", "Liberation Sans"), ("CharHeight", 12))),
        ("yo", (("CharFontName", "DejaVu Sans"),)),
    )
    assert out_rect["text"][1]["align"] == 2

    assert out_line["fill"] is None
    assert out_conn["fill"] is None
    assert out_conn["connector"] == {"start": (0,), "end": None}

    assert out_group["type"] == "GroupShape"
    assert out_group["children"][0]["type"] == "CustomShape"
    assert out_group["children"][0]["fill"] == 0xAABBCC


def test_xlsx_names_unnamed_shapes_normalizes_types_and_snaps_geometry_only() -> None:
    open_snap = {
        "by_sheet": {
            "S1": {
                "shapes": [
                    {"type": "com.sun.star.drawing.RectangleShape", "name": "", "size": (1000, 2000), "pos": (500, 600), "fill": 1},
                    {"type": "com.sun.star.drawing.RectangleShape", "name": "", "size": (1000, 2000), "pos": (500, 600), "fill": 2},
                    {"type": "com.sun.star.drawing.EllipseShape", "name": "Keep", "size": (100, 100), "fill": 3},
                ]
            }
        }
    }
    saved = {
        "by_sheet": {
            "S1": {
                "shapes": [
                    # Within _ROUNDING (5) on size and pos -> snapped to open_snap; fill differs -> kept.
                    {"type": "com.sun.star.drawing.CustomShape", "name": "RectangleShape 1", "size": (1004, 1995), "pos": (505, 595), "fill": 9},
                    # Beyond _ROUNDING (5) on size -> preserved.
                    {"type": "com.sun.star.drawing.CustomShape", "name": "RectangleShape 2", "size": (1006, 2000), "pos": (500, 600), "fill": 2},
                    {"type": "com.sun.star.drawing.CustomShape", "name": "Keep", "size": (100, 100), "fill": 3},
                ]
            }
        }
    }

    [out_open], out_init, out_final = match_saved_shapes([open_snap], saved, saved, ".xlsx")
    open_shapes = out_open["by_sheet"]["S1"]["shapes"]
    assert [s["name"] for s in open_shapes] == ["RectangleShape 1", "RectangleShape 2", "Keep"]
    assert all(s["type"] == "com.sun.star.drawing.CustomShape" for s in open_shapes)

    assert out_init["by_sheet"]["S1"]["shapes"] == out_final["by_sheet"]["S1"]["shapes"]
    s1, s2, s3 = out_final["by_sheet"]["S1"]["shapes"]
    assert s1["size"] == (1000, 2000)
    assert s1["pos"] == (500, 600)
    assert s1["fill"] == 9
    assert s2["size"] == (1006, 2000)
    assert s3["size"] == (100, 100)


def test_writer_snaps_geometry_and_strips_shape_anchors_only_for_docx() -> None:
    body = [{"text": "p", "runs": [("text", (), "p"), ("object", "shape", "S1")]}]
    initial = {
        "body": body,
        "parts": {"shapes": [{"size": (1000, 2000), "pos": (100, 200), "fill": 1}]},
    }
    final = {
        "body": copy.deepcopy(body),
        "parts": {"shapes": [{"size": (1005, 1994), "pos": (96, 204), "fill": 2}]},
    }

    [odt_state], odt_init, odt_final = match_saved_shapes([initial], initial, final, ".odt")
    assert odt_final["parts"]["shapes"][0] == {"size": (1000, 1994), "pos": (100, 200), "fill": 2}
    assert ("object", "shape", "S1") in odt_state["body"][0]["runs"]
    assert ("object", "shape", "S1") in odt_init["body"][0]["runs"]
    assert ("object", "shape", "S1") in odt_final["body"][0]["runs"]

    [docx_state], docx_init, docx_final = match_saved_shapes([initial], initial, final, ".docx")
    assert docx_final["parts"]["shapes"][0] == {"size": (1000, 1994), "pos": (100, 200), "fill": 2}
    for snap in (docx_state, docx_init, docx_final):
        assert snap["body"][0]["runs"] == [("text", (), "p")]


def test_writer_keeps_geometry_when_shape_counts_differ() -> None:
    initial = {"body": [], "parts": {"shapes": [{"size": (1000, 2000)}]}}
    final = {"body": [], "parts": {"shapes": [{"size": (1001, 2000)}, {"size": (500, 500)}]}}
    _states, _init, out_final = match_saved_shapes([initial], initial, final, ".odt")
    assert out_final["parts"]["shapes"][0]["size"] == (1001, 2000)


def test_other_format_returns_snapshots_unchanged() -> None:
    snap = {"parts": {"shapes": [{"size": (10, 10)}]}}
    states, out_init, out_final = match_saved_shapes([snap], snap, snap, ".ods")
    assert states == [snap]
    assert out_init is snap
    assert out_final is snap
