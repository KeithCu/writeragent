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
                    {"type": "com.sun.star.drawing.CustomShape", "name": "", "size": (1004, 1995), "pos": (505, 595), "fill": 9},
                    # Beyond _ROUNDING (5) on size -> preserved.
                    {"type": "com.sun.star.drawing.CustomShape", "name": "", "size": (1006, 2000), "pos": (500, 600), "fill": 2},
                    {"type": "com.sun.star.drawing.CustomShape", "name": "Keep", "size": (100, 100), "fill": 3},
                ]
            }
        }
    }

    [out_open], out_init, out_final = match_saved_shapes([open_snap], saved, saved, ".xlsx")
    open_shapes = out_open["by_sheet"]["S1"]["shapes"]
    assert [s["name"] for s in open_shapes] == ["CustomShape 1", "CustomShape 2", "Keep"]
    assert all(s["type"] == "com.sun.star.drawing.CustomShape" for s in open_shapes)

    assert [s["name"] for s in out_final["by_sheet"]["S1"]["shapes"]] == ["CustomShape 1", "CustomShape 2", "Keep"]
    assert out_init["by_sheet"]["S1"]["shapes"] == out_final["by_sheet"]["S1"]["shapes"]
    s1, s2, s3 = out_final["by_sheet"]["S1"]["shapes"]
    assert s1["size"] == (1000, 2000)
    assert s1["pos"] == (500, 600)
    assert s1["fill"] == 9
    assert s2["size"] == (1006, 2000)
    assert s3["size"] == (100, 100)


def test_writer_snaps_whole_matching_shape_and_strips_anchors_when_shapes_change() -> None:
    body_before = [{"text": "p", "runs": [("text", (), "p")], "anchored": []}]
    body_after = [
        {"text": "p", "runs": [("text", (), "p"), ("object", "shape", "AT_CHARACTER")], "anchored": [("shape", "AT_CHARACTER")]}
    ]
    rounded_match_before = {"size": (1000, 2000), "pos": (100, 200), "fill": 1}
    rounded_match_after = {"size": (1005, 1995), "pos": (96, 204), "fill": 1}
    changed_before = {"size": (3000, 4000), "pos": (100, 200), "fill": 1}
    changed_after = {"size": (3001, 4000), "pos": (100, 200), "fill": 2}
    initial = {"body": body_before, "parts": {"shapes": [rounded_match_before, changed_before]}}
    open_final = {"body": body_after, "parts": {"shapes": [rounded_match_before, changed_before, {"size": (500, 500)}]}}
    final = {"body": copy.deepcopy(body_after), "parts": {"shapes": [rounded_match_after, changed_after]}}

    [odt_s0, odt_s1], odt_init, odt_final = match_saved_shapes([initial, open_final], initial, final, ".odt")
    assert odt_final["parts"]["shapes"] == sorted([rounded_match_before, changed_after], key=repr)
    assert ("object", "shape", "AT_CHARACTER") in odt_s1["body"][0]["runs"]
    assert ("object", "shape", "AT_CHARACTER") in odt_final["body"][0]["runs"]
    assert odt_s0["body"] == body_before
    assert odt_init["body"] == body_before

    [docx_s0, docx_s1], docx_init, docx_final = match_saved_shapes([initial, open_final], initial, final, ".docx")
    assert docx_final["parts"]["shapes"] == sorted([rounded_match_before, changed_after], key=repr)
    for snap in (docx_s0, docx_s1, docx_init, docx_final):
        assert snap["body"][0]["runs"] == [("text", (), "p")]


def test_writer_pairs_shapes_by_content_not_position() -> None:
    alpha = {"type": "CustomShape", "text": "Alpha", "size": (3000, 1499), "LeftMargin": 2, "RightMargin": -2}
    beta = {"type": "CustomShape", "text": "Beta", "size": (3000, 1499), "LeftMargin": 0, "RightMargin": 0}
    blank = {"type": "CustomShape", "text": "", "size": (2000, 2), "LeftMargin": 0, "RightMargin": 0}
    before = sorted([alpha, beta], key=repr)
    # Changing Beta's text to empty moves it ahead of Alpha when sorted by repr.
    after = sorted([blank, alpha], key=repr)
    initial = {"body": [], "parts": {"shapes": before}}
    final = {"body": [], "parts": {"shapes": after}}

    _states, _init, out_final = match_saved_shapes([initial], initial, final, ".docx")
    assert out_final["parts"]["shapes"] == after


def test_writer_keeps_docx_shape_anchors_when_shapes_are_unchanged() -> None:
    p0 = {"text": "first", "runs": [("text", (), "first"), ("object", "shape", "AT_CHARACTER")], "anchored": []}
    p1 = {"text": "second", "runs": [("text", (), "second")], "anchored": []}
    moved_final = {
        "body": [
            {"text": "first", "runs": [("text", (), "first")], "anchored": []},
            {"text": "second", "runs": [("text", (), "second"), ("object", "shape", "AT_CHARACTER")], "anchored": []},
        ],
        "parts": {"shapes": [{"size": (1000, 2000)}]},
    }
    initial = {"body": [p0, p1], "parts": {"shapes": [{"size": (1000, 2000)}]}}

    [out_s0, out_s1], out_init, out_final = match_saved_shapes([initial, copy.deepcopy(initial)], initial, moved_final, ".docx")
    assert ("object", "shape", "AT_CHARACTER") in out_s0["body"][0]["runs"]
    assert ("object", "shape", "AT_CHARACTER") in out_s1["body"][0]["runs"]
    assert ("object", "shape", "AT_CHARACTER") in out_init["body"][0]["runs"]
    assert ("object", "shape", "AT_CHARACTER") in out_final["body"][1]["runs"]


def test_writer_snaps_matching_shape_even_when_shape_counts_differ() -> None:
    matched = {"size": (1000, 2000)}
    extra = {"size": (500, 500)}
    initial = {"body": [], "parts": {"shapes": [matched]}}
    final = {"body": [], "parts": {"shapes": [{"size": (1001, 2000)}, extra]}}
    _states, _init, out_final = match_saved_shapes([initial], initial, final, ".odt")
    assert out_final["parts"]["shapes"] == sorted([matched, extra], key=repr)


def test_writer_snaps_small_move_in_open_and_saved_copies() -> None:
    before = {"size": (4001, 1000), "position": (7999, 6001)}
    moved = {"size": (4001, 1000), "position": (7999, 5999)}
    open_init = {"body": [], "parts": {"shapes": [before]}}
    open_final = {"body": [], "parts": {"shapes": [moved]}}
    saved_init = {"body": [], "parts": {"shapes": [before]}}
    saved_final = {"body": [], "parts": {"shapes": [moved]}}

    [out_s0, out_s1], out_init, out_final = match_saved_shapes([open_init, open_final], saved_init, saved_final, ".odt")
    assert out_s0["parts"]["shapes"] == out_s1["parts"]["shapes"]
    assert out_init["parts"]["shapes"] == out_final["parts"]["shapes"]


def test_writer_keeps_large_open_move_when_saved_copy_only_has_rounding() -> None:
    before = {"size": (4001, 1000), "position": (7999, 6001)}
    open_moved = {"size": (4001, 1000), "position": (5001, 6001)}
    saved_noise = {"size": (4001, 1000), "position": (7998, 6003)}
    open_init = {"body": [], "parts": {"shapes": [before]}}
    open_final = {"body": [], "parts": {"shapes": [open_moved]}}
    saved_init = {"body": [], "parts": {"shapes": [before]}}
    saved_final = {"body": [], "parts": {"shapes": [saved_noise]}}

    [out_s0, out_s1], out_init, out_final = match_saved_shapes([open_init, open_final], saved_init, saved_final, ".odt")
    assert out_s0["parts"]["shapes"] != out_s1["parts"]["shapes"]
    assert out_init["parts"]["shapes"] == out_final["parts"]["shapes"]


def test_other_format_returns_snapshots_unchanged() -> None:
    snap = {"parts": {"shapes": [{"size": (10, 10)}]}}
    states, out_init, out_final = match_saved_shapes([snap], snap, snap, ".ods")
    assert states == [snap]
    assert out_init is snap
    assert out_final is snap
