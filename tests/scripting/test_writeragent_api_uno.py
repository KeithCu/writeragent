# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import json
from unittest.mock import patch

import plugin.scripting.writeragent_api as api
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.sample_scripts import get_sample_script_templates
from plugin.scripting.venv_worker import run_code_in_user_venv
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile


def _assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"Expected {exc_type.__name__} to be raised")


def _run_in_venv(code: str) -> dict:
    """Run *code* as Run Python Script does, in the venv worker, with its tool calls on ``api.call_host_tool``."""
    with patch(
        "plugin.scripting.host_rpc.execute_tool", lambda tool, args=None, **_kw: api.call_host_tool(tool, **(args or {}))
    ):
        return run_code_in_user_venv(code, timeout_sec=55)


@native_test
@with_native_doc("writer")
def test_writer_collections_uno(ctx, doc):
    orig = api.call_host_tool
    api.call_host_tool = lambda tool, **kw: TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type="writer")
    try:
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "Body", False)
        cursor.gotoStart(False)
        cursor.gotoEnd(True)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("Mark")
        text.insertTextContent(cursor, bm, True)

        assert [b.name for b in api.bookmark] == ["Mark"]
        assert api.bookmark["Mark"].text == "Body"
        del api.bookmark["Mark"]
        assert "Mark" not in api.bookmark
        _assert_raises(KeyError, lambda: api.bookmark["Mark"])

        api.frame.insert(target="beginning", name="F1", text="Inside")
        assert api.frame["F1"].content == "Inside"
        assert api.frame["F1"].name == "F1"
        del api.frame["F1"]
        assert len(api.frame) == 0

        api.section.create("S1", "paragraph:0")
        assert api.section["S1"].column_count == 1
        del api.section["S1"]
        _assert_raises(KeyError, lambda: api.section.__delitem__("S1"))
    finally:
        api.call_host_tool = orig


@native_test
@with_native_doc("calc")
def test_calc_collections_uno(ctx, doc):
    orig = api.call_host_tool
    api.call_host_tool = lambda tool, **kw: TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type="calc")
    try:
        sn = doc.getSheets().getByIndex(0).getName()

        api.sheet.create("Extra")
        assert api.sheet["Extra"].visible is True
        del api.sheet["Extra"]
        _assert_raises(KeyError, lambda: api.sheet["Extra"])

        exc = _assert_raises(RuntimeError, lambda: api.sheet.__delitem__(sn))
        assert getattr(exc, "code", None) == "INVALID_PARAM"

        api.calc.write_range(
            ["A1:B6"],
            values=[
                ["Month", "Sales"],
                ["Jan", "100"],
                ["Feb", "150"],
                ["Mar", "200"],
                ["Apr", "250"],
                ["May", "300"],
            ],
        )
        api.pivot_table.create(
            name="WA_P",
            source_range="A1:B6",
            source_sheet=sn,
            destination_sheet=sn,
            destination_cell="D1",
            row_fields=["Month"],
            column_fields=[],
            data_fields=["Sales"],
            page_fields=[],
        )
        assert api.pivot_table["WA_P"].sheet == sn
        del api.pivot_table["WA_P"]
        assert "WA_P" not in api.pivot_table
    finally:
        api.call_host_tool = orig


@native_test
@with_native_doc("writer")
def test_writer_comments_pythonic_uno(ctx, doc):
    orig = api.call_host_tool
    api.call_host_tool = lambda tool, **kw: TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type="writer")
    try:
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "Alpha Beta", False)

        r = api.comment.add("first", search="Alpha")
        assert r.name
        assert "status" not in r

        api.comment.add("second", search="Beta")
        assert sorted(c.content for c in api.comment) == ["first", "second"]

        exc = _assert_raises(RuntimeError, lambda: api.comment.add("x", search="Nowhere"))
        assert getattr(exc, "code", None) == "OLD_CONTENT_NOT_FOUND"
    finally:
        api.call_host_tool = orig


@native_test(nightly=True)
@repo_venv_in_profile()
@with_native_doc("draw", reuse=False)
def test_image_get_array_draw_page_uno(ctx, doc):
    orig = api.call_host_tool
    api.call_host_tool = lambda tool, **kw: TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type="draw")
    try:
        api.shape.upsert(
            "create",
            shape_type="rectangle",
            name="red_box",
            x=2000,
            y=2000,
            width=8000,
            height=6000,
            fill_color="#FF0000",
            line_style="none",
        )
        res = _run_in_venv(
            "import writeragent as wa\n"
            "rgba = wa.image.get_array(page=0)\n"
            "red = (rgba[:, :, 0] > 200) & (rgba[:, :, 1] < 60) & (rgba[:, :, 2] < 60)\n"
            "result = [rgba.ndim, rgba.shape[2], str(rgba.dtype), bool(red.any())]"
        )
        assert res["status"] == "ok", res
        assert res["result"] == [3, 4, "uint8", True], "Expected red pixels from the rendered rectangle: %s" % res
    finally:
        api.call_host_tool = orig


def _run_sample_twice(
    ctx,
    doc,
    doc_type: str,
    code: str,
    group_name: str,
    expected_result: str | None = None,
    *,
    create_keep_me: bool = True,
) -> list[dict]:
    """Run a sample script twice in the venv worker and verify group uniqueness."""
    register_alias_importer()
    orig_call = api.call_host_tool
    api.call_host_tool = lambda tool, **kw: TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type=doc_type)
    try:
        if create_keep_me:
            api.shape.upsert(
                "create",
                shape_type="rectangle",
                name="KeepMe",
                origin="page",
                x=1000,
                y=1000,
                width=1500,
                height=1000,
                fill_color="#00AA00",
            )
        runs: list[dict] = []
        for _run_idx in range(2):
            res = _run_in_venv(code)
            assert res["status"] == "ok", res
            assert res.get("result") == expected_result, res
            runs.append(res)
            top_names = [s["name"] for s in api.shape.get_summary()["shapes"] if isinstance(s["index"], int)]
            assert top_names.count("KeepMe") == 1, top_names
            assert top_names.count(group_name) == 1, top_names
        return runs
    finally:
        api.call_host_tool = orig_call


@native_test(timeout=180, nightly=True)
@repo_venv_in_profile()
@with_native_doc("draw", reuse=False)
def test_sample_sunset_draw_uno(ctx, doc):
    sunset_code = get_sample_script_templates()["LowPolySunset"]
    runs = _run_sample_twice(ctx, doc, "draw", sunset_code, "LowPolySunset", "188 triangles")
    for run in runs:
        summary = json.loads(run["stdout"])
        assert summary["batch"] is False, summary
        assert summary["errors"] == [], summary
        assert summary["group_err"] is None, summary
        assert summary["pieces_created"] == 188, summary

    # Extra case: batch upsert_many path replaces the same group cleanly.
    batch_code = sunset_code.replace("BATCH_CREATE = False", "BATCH_CREATE = True", 1)
    batch_runs = _run_sample_twice(
        ctx, doc, "draw", batch_code, "LowPolySunset", "188 triangles", create_keep_me=False
    )
    for run in batch_runs:
        summary = json.loads(run["stdout"])
        assert summary["batch"] is True, summary
        assert summary["errors"] == [], summary
        assert summary["group_err"] is None, summary
        assert summary["pieces_created"] == 188, summary


@native_test(timeout=90, nightly=True)
@repo_venv_in_profile()
@with_native_doc("draw", reuse=False)
def test_sample_sunset_rollback_draw_uno(ctx, doc):
    sunset_code = get_sample_script_templates()["LowPolySunset"]
    batch_code = sunset_code.replace("BATCH_CREATE = False", "BATCH_CREATE = True", 1)
    register_alias_importer()
    orig_call = api.call_host_tool

    def _fail_group(tool, **kw):
        if tool == "shape_group":
            return {"status": "error", "code": "GROUP_FAIL", "message": "cannot group"}
        return TestingFactory.execute_tool(doc, ctx, tool, kw, doc_type="draw")

    api.call_host_tool = _fail_group
    try:
        api.shape.upsert(
            "create",
            shape_type="rectangle",
            name="KeepMe",
            origin="page",
            x=1000,
            y=1000,
            width=1500,
            height=1000,
            fill_color="#00AA00",
        )
        res = _run_in_venv(batch_code)
        assert res["status"] == "ok", res
        assert res.get("result") == "0 triangles", res
        summary = json.loads(res["stdout"])
        assert summary["group_err"], summary
        assert summary["pieces_created"] == 0, summary
        assert summary["top_count"] == 1, summary
        top_names = [s["name"] for s in api.shape.get_summary()["shapes"] if isinstance(s["index"], int)]
        assert top_names == ["KeepMe"], top_names
    finally:
        api.call_host_tool = orig_call


@native_test(timeout=90, nightly=True)
@repo_venv_in_profile()
@with_native_doc("draw", reuse=False)
def test_sample_penguin_draw_uno(ctx, doc):
    penguin_code = get_sample_script_templates()["Penguin E-Bike"]
    _run_sample_twice(ctx, doc, "draw", penguin_code, "PenguinFoldingEBike")


@native_test(timeout=180, nightly=True)
@repo_venv_in_profile()
@with_native_doc("writer", reuse=False)
def test_sample_sunset_writer_uno(ctx, doc):
    sunset_code = get_sample_script_templates()["LowPolySunset"]
    runs = _run_sample_twice(ctx, doc, "writer", sunset_code, "LowPolySunset", "188 triangles")
    for run in runs:
        summary = json.loads(run["stdout"])
        assert summary["batch"] is False, summary
        assert summary["errors"] == [], summary
        assert summary["group_err"] is None, summary
        assert summary["pieces_created"] == 188, summary


@native_test(timeout=90, nightly=True)
@repo_venv_in_profile()
@with_native_doc("writer", reuse=False)
def test_sample_penguin_writer_uno(ctx, doc):
    penguin_code = get_sample_script_templates()["Penguin E-Bike"]
    _run_sample_twice(ctx, doc, "writer", penguin_code, "PenguinFoldingEBike")


@native_test(timeout=180, nightly=True)
@repo_venv_in_profile()
@with_native_doc("calc", reuse=False)
def test_sample_sunset_calc_uno(ctx, doc):
    sunset_code = get_sample_script_templates()["LowPolySunset"]
    runs = _run_sample_twice(ctx, doc, "calc", sunset_code, "LowPolySunset", "188 triangles")
    for run in runs:
        summary = json.loads(run["stdout"])
        assert summary["batch"] is False, summary
        assert summary["errors"] == [], summary
        assert summary["group_err"] is None, summary
        assert summary["pieces_created"] == 188, summary


@native_test(timeout=90, nightly=True)
@repo_venv_in_profile()
@with_native_doc("calc", reuse=False)
def test_sample_penguin_calc_uno(ctx, doc):
    penguin_code = get_sample_script_templates()["Penguin E-Bike"]
    _run_sample_twice(ctx, doc, "calc", penguin_code, "PenguinFoldingEBike")
