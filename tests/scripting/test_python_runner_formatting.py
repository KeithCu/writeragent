# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.scripting import python_runner as pr
from plugin.scripting.python_runner import format_result_for_writer, format_elapsed_time, is_shape_tool_status_result
from plugin.tests.testing_utils import DisposedException, mark_calc

class TestPythonRunnerFormatting:
    def test_format_elapsed_time(self):
        # Minutes and seconds
        assert format_elapsed_time(60.0) == "1m 0s"
        assert format_elapsed_time(75.3) == "1m 15s"
        assert format_elapsed_time(125.9) == "2m 5s"

        # Seconds and hundreds
        assert format_elapsed_time(1.0) == "1.00s"
        assert format_elapsed_time(3.45) == "3.45s"
        assert format_elapsed_time(59.999) == "1m 0s" # rounded boundary case (1m 0s)

        # Milliseconds (1-999 ms)
        assert format_elapsed_time(0.999) == "999 ms"
        assert format_elapsed_time(0.5) == "500 ms"
        assert format_elapsed_time(0.001) == "1 ms"

        # Less than 1 millisecond
        assert format_elapsed_time(0.0005) == "<1 ms"
        assert format_elapsed_time(0.0) == "<1 ms"

    @pytest.mark.parametrize(
        "value, expected, value_2, expected_2",
        [
            pytest.param("hello", "hello", 123, "123", id="test_format_string"),
            pytest.param(0, "0", 0.0, "0.0", id="test_format_zero"),
        ],
    )
    def test_format_string(self, value, expected, value_2, expected_2):
        assert format_result_for_writer(value) == expected
        assert format_result_for_writer(value_2) == expected_2

    def test_format_escapes_html_specials_for_insert(self):
        assert format_result_for_writer("<b>&</b>") == "&lt;b&gt;&amp;&lt;/b&gt;"
        table = format_result_for_writer([["<td>", "a&b"]])
        assert "<td>&lt;td&gt;</td>" in table
        assert "<td>a&amp;b</td>" in table


    def test_is_shape_tool_status_result(self):
        assert (is_shape_tool_status_result({
            "status": "ok",
            "message": "Created star24",
            "index": 0,
            "page": 0,
            "shape_count_after": 1,
            "geometry_applied": True,
        }))
        assert (is_shape_tool_status_result({
            "status": "ok",
            "message": "Shape updated",
            "page": 0,
            "index": 1,
            "name": "Box1",
        }))
        assert not (is_shape_tool_status_result({"title": "Hello", "summary": "world"}))
        assert not (is_shape_tool_status_result("Created star24"))
        assert not (is_shape_tool_status_result(None))


    def test_format_list_of_lists(self):
        data = [["A", "B"], [1, 2]]
        expected = '<table border="1"><tr><td>A</td><td>B</td></tr><tr><td>1</td><td>2</td></tr></table>'
        assert format_result_for_writer(data) == expected

    def test_format_list_of_dicts(self):
        data = [{"Name": "Alice", "Age": 30}, {"Name": "Bob", "Age": 25}]
        expected = '<table border="1"><thead><tr><th>Name</th><th>Age</th></tr></thead><tbody><tr><td>Alice</td><td>30</td></tr><tr><td>Bob</td><td>25</td></tr></tbody></table>'
        assert format_result_for_writer(data) == expected

    def test_format_list_of_dicts_non_string_keys(self):
        data = [{1: "a", 2: "b"}, {1: "c", "3": "d"}]
        result = format_result_for_writer(data)
        assert "<th>1</th><th>2</th><th>3</th>" in result
        assert "<td>a</td><td>b</td><td></td>" in result
        assert "<td>c</td><td></td><td>d</td>" in result

    def test_format_list_of_dicts_matching_string_key_on_later_row(self):
        data = [{1: "a"}, {"1": "b"}]
        result = format_result_for_writer(data)
        assert "<th>1</th>" in result
        assert result.count("<th>") == 1
        assert "<td>a</td>" in result
        assert "<td>b</td>" in result

    def test_format_list_of_dicts_union_of_keys(self):
        # Union of keys in first-seen order across dict rows
        data = [{"a": 1, "b": 2}, {"b": 3, "c": 4}, {"d": 5}]
        result = format_result_for_writer(data)
        assert "<th>a</th><th>b</th><th>c</th><th>d</th>" in result
        assert "<td>1</td><td>2</td><td></td><td></td>" in result
        assert "<td></td><td>3</td><td>4</td><td></td>" in result
        assert "<td></td><td></td><td></td><td>5</td>" in result

    def test_format_list_mixed_dict_and_non_dict_rows(self):
        # Mixed dict and non-dict rows must not crash or drop columns
        data = [{"a": 1, "b": 2}, "plain string row", {"b": 3, "c": 4}]
        result = format_result_for_writer(data)
        assert "<th>a</th><th>b</th><th>c</th>" in result
        assert "<td>plain string row</td><td></td><td></td>" in result

    def test_format_list_mixed_iterables_and_scalars(self):
        # Lists with mixed tuples/lists and scalar values
        data = [["A", "B"], "single", [1, 2]]
        result = format_result_for_writer(data)
        assert "<tr><td>A</td><td>B</td></tr>" in result
        assert "<tr><td>single</td></tr>" in result
        assert "<tr><td>1</td><td>2</td></tr>" in result

    def test_format_complex_dict_order(self):
        # We now respect insertion order strictly.
        data = {
            "title": "My Title",
            "data": [{"A": 1}],
            "total": 100,
            "summary_text": "Finish"
        }
        res = format_result_for_writer(data)

        # Order should be: title, data, total, summary_text
        title_idx = res.find("My Title")
        data_idx = res.find("data")
        total_idx = res.find("total")
        summary_idx = res.find("Finish")

        assert title_idx < data_idx
        assert data_idx < total_idx
        assert total_idx < summary_idx

        # Priority keys (title, summary_text) should NOT have labels
        # but SHOULD be bold
        assert "<p><b>My Title</b></p>" in res
        assert "<p><b>Finish</b></p>" in res
        assert "<b>title:</b>" not in res
        assert "<b>summary_text:</b>" not in res
        # Non-priority keys SHOULD have labels
        assert "<b>total:</b>" in res

    def test_format_priority_keys_non_string(self):
        data = {
            "title": 12345,
            "summary": 99.9,
            "message": True,
            "result": {"nested": "value"}
        }
        res = format_result_for_writer(data)
        assert "<p><b>12345</b></p>" in res
        assert "<p><b>99.9</b></p>" in res
        assert "<p><b>True</b></p>" in res
        assert "<p><b>{&#x27;nested&#x27;: &#x27;value&#x27;}</b></p>" in res
        assert "<b>title:</b>" not in res
        assert "<b>summary:</b>" not in res
        assert "<b>message:</b>" not in res
        assert "<b>result:</b>" not in res

    def test_empty_or_none(self):
        assert format_result_for_writer(None) == ""
        assert format_result_for_writer([]) == ""
        assert format_result_for_writer("") == ""


def _calc_doc_with_selection(start_col: int = 0, start_row: int = 0):
    addr = MagicMock()
    addr.StartColumn = start_col
    addr.StartRow = start_row
    selection = MagicMock()
    selection.getRangeAddress.return_value = addr
    controller = MagicMock()
    controller.getSelection.return_value = selection
    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value = controller
    doc.isReadonly.return_value = False
    sheet = controller.getActiveSheet.return_value
    sheet.getCellByPosition.return_value.getSpreadsheet.return_value.isProtected.return_value = False
    return doc


def test_insert_result_into_calc_primitive():
    from plugin.scripting.python_runner import insert_result_into_calc

    doc = _calc_doc_with_selection(0, 0)
    ctx = MagicMock()
    with patch("plugin.scripting.python_runner.insert_cell_html_rich") as mock_rich:
        insert_result_into_calc(doc, ctx, 42)
    mock_rich.assert_called_once_with(doc, ctx, "A1", "42")


def test_insert_result_into_calc_list_at_selection():
    from plugin.scripting.python_runner import insert_result_into_calc

    doc = _calc_doc_with_selection(1, 2)
    ctx = MagicMock()
    rows = [["a", "b"], [1, 2]]
    with patch("plugin.scripting.python_runner.insert_cell_html_rich") as mock_rich:
        insert_result_into_calc(doc, ctx, rows)
    mock_rich.assert_called_once()
    assert mock_rich.call_args[0][2] == "B3"
    assert '<table border="1">' in mock_rich.call_args[0][3]


def test_insert_result_into_calc_dict_title_and_table():
    from plugin.scripting.python_runner import insert_result_into_calc

    doc = _calc_doc_with_selection(0, 0)
    ctx = MagicMock()
    result = {"title": "My Title", "rows": [{"A": 1, "B": 2}]}
    with patch("plugin.scripting.python_runner.insert_cell_html_rich") as mock_rich:
        insert_result_into_calc(doc, ctx, result)
    mock_rich.assert_called_once()
    assert mock_rich.call_args[0][2] == "A1"
    html_arg = mock_rich.call_args[0][3]
    assert "My Title" in html_arg
    assert '<table border="1">' in html_arg


def test_insert_result_into_calc_dataframe_envelope():
    from plugin.scripting.payload_codec import PAYLOAD_DATAFRAME
    from plugin.scripting.python_runner import insert_result_into_calc

    doc = _calc_doc_with_selection(0, 0)
    ctx = MagicMock()
    envelope = {"__wa_payload__": PAYLOAD_DATAFRAME, "columns": ["a"], "data": [[1]]}
    with patch("plugin.scripting.python_runner.insert_cell_html_rich") as mock_rich:
        insert_result_into_calc(doc, ctx, envelope)
    mock_rich.assert_called_once()
    assert mock_rich.call_args[0][2] == "A1"
    html_arg = mock_rich.call_args[0][3]
    assert "<th>a</th>" in html_arg
    assert "<td>1</td>" in html_arg


def test_insert_result_into_calc_exception_propagates():
    """A failed insert must not look like success. The caller reports ok=False."""

    from plugin.scripting.python_runner import insert_result_into_calc

    doc = MagicMock()
    doc.getCurrentController.side_effect = RuntimeError("no controller")
    with pytest.raises(RuntimeError, match="no controller"):
        insert_result_into_calc(doc, MagicMock(), 1)

def test_finish_script_execution_skips_shape_status_dict():
    from plugin.scripting.python_runner import PreparedScript, _finish_script_execution

    doc = MagicMock()
    prepared = PreparedScript(
        ctx=MagicMock(),
        doc=doc,
        code="result = {}",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id=None,
        script_session_id=None,
    )
    with (
        patch("plugin.scripting.python_runner.get_post_venv_domains", return_value=()),
        patch("plugin.scripting.python_runner.is_calc", return_value=True),
        patch("plugin.scripting.python_runner.insert_cell_html_rich") as rich,
    ):
        _finish_script_execution(
            prepared,
            {
                "status": "ok",
                "result": {
                    "status": "ok",
                    "message": "Created star24",
                    "index": 0,
                    "page": 0,
                    "shape_count_after": 1,
                    "geometry_applied": True,
                },
            },
        )
    rich.assert_not_called()


def _egress_spec(insert):
    return SimpleNamespace(
        post_venv_calc_only=False,
        is_result=lambda value: True,
        insert=insert,
        format_ok=lambda **k: {},
    )


def test_try_rps_post_venv_reraises_document_disposed():
    with pytest.raises(DocumentDisposedError):
        pr.try_rps_post_venv(
            _egress_spec(MagicMock(side_effect=DisposedException("gone"))),
            ctx=MagicMock(),
            doc=MagicMock(),
            result_data={"a": 1},
            t0=0.0,
            stdout=None,
        )


def test_try_rps_post_venv_reports_ordinary_insert_error():
    out = pr.try_rps_post_venv(
        _egress_spec(MagicMock(side_effect=RuntimeError("boom"))),
        ctx=MagicMock(),
        doc=MagicMock(),
        result_data={"a": 1},
        t0=0.0,
        stdout=None,
    )
    assert out["ok"] is False
    assert "Failed to insert result" in out["message"]


def test_finish_script_execution_reraises_document_disposed():
    prepared = pr.PreparedScript(
        ctx=MagicMock(),
        doc=MagicMock(),
        code="x",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:x",
        script_session_id=None,
    )
    with (
        patch.object(pr, "is_calc", return_value=True),
        patch.object(pr, "insert_result_into_calc", side_effect=DisposedException("gone")),
    ):
        with pytest.raises(DocumentDisposedError):
            pr._finish_script_execution(prepared, {"status": "ok", "result": "hi"})


def test_finish_script_execution_no_output_text_and_flag():
    prepared = pr.PreparedScript(
        ctx=MagicMock(),
        doc=MagicMock(),
        code="x",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:x",
        script_session_id=None,
    )
    outcome = pr._finish_script_execution(prepared, {"status": "ok", "result": None, "stdout": ""})
    assert outcome["ok"] is True
    assert outcome["no_output"] is True
    assert re.search(r"returned no result and produced no output\. \(took .+\)$", outcome["status_ok_text"])


def test_finish_script_execution_unsupported_document_keeps_took_suffix():
    prepared = pr.PreparedScript(
        ctx=MagicMock(),
        doc=MagicMock(),
        code="x",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:x",
        script_session_id=None,
    )
    with (
        patch.object(pr, "is_calc", return_value=False),
        patch.object(pr, "is_writer", return_value=False),
        patch.object(pr, "is_draw", return_value=False),
    ):
        outcome = pr._finish_script_execution(prepared, {"status": "ok", "result": "hi"})
    assert outcome["ok"] is False
    assert re.match(r"^Unsupported document type for result insertion\. \(took .+\)$", outcome["message"])


def test_finish_script_execution_cancelled_is_stopped_outcome():
    prepared = pr.PreparedScript(
        ctx=MagicMock(),
        doc=MagicMock(),
        code="x = 1",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:x",
        script_session_id=None,
    )
    with (
        patch.object(pr, "insert_result_into_calc") as mock_calc,
        patch.object(pr, "insert_content_at_position") as mock_writer,
    ):
        outcome = pr._finish_script_execution(
            prepared,
            {"status": "error", "code": "CANCELLED", "message": "Python worker stopped by user"},
        )
    assert outcome["ok"] is False
    assert outcome["stopped"] is True
    assert outcome["message"].startswith("Script stopped. (took ")
    mock_calc.assert_not_called()
    mock_writer.assert_not_called()


def test_finish_script_execution_stdout_only_skips_insert_on_draw_and_unsupported():
    prepared = pr.PreparedScript(
        ctx=MagicMock(),
        doc=MagicMock(),
        code="print('hi')",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:x",
        script_session_id=None,
    )
    with (
        patch.object(pr, "is_calc", return_value=False),
        patch.object(pr, "is_writer", return_value=False),
        patch.object(pr, "is_draw", return_value=True),
        patch.object(pr, "msgbox") as mock_msgbox,
    ):
        draw_outcome = pr._finish_script_execution(prepared, {"status": "ok", "result": None, "stdout": "hi\n"})
    mock_msgbox.assert_not_called()
    assert draw_outcome["ok"] is True
    assert draw_outcome["stdout"] == "hi\n"

    with (
        patch.object(pr, "is_calc", return_value=False),
        patch.object(pr, "is_writer", return_value=False),
        patch.object(pr, "is_draw", return_value=False),
    ):
        other_outcome = pr._finish_script_execution(prepared, {"status": "ok", "result": None, "stdout": "hi\n"})
    assert other_outcome["ok"] is True
    assert other_outcome["stdout"] == "hi\n"
