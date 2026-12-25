# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for shared helper-domain template glue."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from plugin.framework.errors import CalcError
from plugin.scripting.helper_domain import (
    ScriptFacts,
    build_helper_script_template,
    format_elapsed_time,
    rps_error_outcome,
    rps_insert_failed_outcome,
    rps_ok_outcome,
    supports_calc_or_writer_manual,
)
import pytest
from plugin.tests.testing_utils import DisposedException, mark_calc


def test_build_run_import_template_has_header_and_import():
    body = build_helper_script_template(
        helper="convert_quantity",
        params={"value": 10, "from": "m/s", "to": "km/h"},
        description="Convert",
        import_module="writeragent.scripting.units",
        run_name="run_units",
        data_expr="None",
        positional_args=("value", "from", "to"),
        extra_comment_lines=("# Edit the run call below, then Run.",),
    )
    assert not body.startswith("# writeragent:")
    assert body.startswith("# Convert")
    assert "convert_quantity(10, 'm/s', 'km/h')" in body
    assert "from writeragent.scripting.units import convert_quantity" in body


def test_build_run_import_template_with_data():
    body = build_helper_script_template(
        helper="convert_quantity",
        params={"value": "data", "from": "m/s", "to": "km/h"},
        description="Convert",
        import_module="writeragent.scripting.units",
        run_name="run_units",
        data_expr="data",
        positional_args=("value", "from", "to"),
    )
    assert "convert_quantity(data, 'm/s', 'km/h')" in body


def test_parse_run_import_call_params_reads_body():
    code = (
        'result = run_units({"helper": "convert_quantity", "params": {"value":"20","to_unit":"mm/h"}}, None, {})\n'
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_units")
    assert spec is not None
    assert spec["params"] == {"value": "20", "to_unit": "mm/h"}


def test_parse_run_import_call_spec_reads_helper_and_params():
    code = (
        'result = run_text_analytics({"helper": "entities", "params": {"lang": "de"}}, text, document_context)\n'
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_text_analytics")
    assert spec == {"helper": "entities", "params": {"lang": "de"}}


def test_print_is_not_a_run_import_or_helper_spec():
    code = 'print("hi")\n'
    assert ScriptFacts.from_source(code).calls("run_text_analytics") is False
    assert ScriptFacts.from_source(code).first_run_spec("run_text_analytics") is None


def test_writeragent_import_call_is_a_helper_spec():
    code = (
        "from writeragent.scripting.units import convert_quantity\n"
        'result = convert_quantity(10, "m", "km")\n'
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_units")
    assert spec is not None
    assert spec["helper"] == "convert_quantity"
    assert spec["params"] == {"value": 10, "from": "m", "to": "km"}
    assert ScriptFacts.from_source(code).calls("run_text_analytics") is False


@pytest.mark.parametrize(
    ("code", "run_name", "expected"),
    [
        (
            "from writeragent.scripting.units import convert_quantity\n"
            'convert_quantity(data, from_unit="m/s", to_unit="km/h")\n',
            "run_units",
            {"helper": "convert_quantity", "params": {"value": "data", "from_unit": "m/s", "to_unit": "km/h"}},
        ),
        (
            "from writeragent.scripting.units import convert_quantity\n"
            'convert_quantity(1, "m", "km", value=5)\n',
            "run_units",
            {"helper": "convert_quantity", "params": {"value": 5, "from": "m", "to": "km"}},
        ),
        (
            "from writeragent.scripting.units import convert_quantity\n"
            'convert_quantity(data, "m")\n',
            "run_units",
            {"helper": "convert_quantity", "params": {"value": "data", "from": "m"}},
        ),
        (
            "from writeragent.scripting.units import format_quantity\n"
            'format_quantity(50, "m", ".2f")\n',
            "run_units",
            {"helper": "format_quantity", "params": {"magnitude": 50, "units": "m", "format_spec": ".2f"}},
        ),
        (
            "from writeragent.scripting.units import format_quantity\n"
            "format_quantity(50)\n",
            "run_units",
            {"helper": "format_quantity", "params": {"magnitude": 50}},
        ),
        (
            "from writeragent.scripting.units import parse_quantity\n"
            'parse_quantity("10 m/s")\n',
            "run_units",
            {"helper": "parse_quantity", "params": {"quantity": "10 m/s"}},
        ),
        (
            "from writeragent.scripting.units import check_dimensionality\n"
            'check_dimensionality("10 m", "10 ft")\n',
            "run_units",
            {"helper": "check_dimensionality", "params": {"quantity_a": "10 m", "quantity_b": "10 ft"}},
        ),
        (
            "from writeragent.scripting.units import check_dimensionality\n"
            'check_dimensionality("10 m")\n',
            "run_units",
            {"helper": "check_dimensionality", "params": {"quantity_a": "10 m"}},
        ),
        (
            "from writeragent.scripting.analysis import describe_data\n"
            "describe_data(data)\n",
            "run_analysis",
            {"helper": "describe_data", "params": {}},
        ),
    ],
    ids=[
        "convert_kwargs",
        "convert_pos_and_kw_override",
        "convert_pos_prefix",
        "format_pos_all",
        "format_pos_one",
        "parse_pos",
        "dim_two_args",
        "dim_one_arg",
        "analysis_describe_data",
    ],
)
def test_direct_call_units_positional_prefix_and_keywords(code, run_name, expected):
    assert ScriptFacts.from_source(code).first_run_spec(run_name) == expected


def test_parse_run_import_call_null_byte_returns_none():
    assert ScriptFacts.from_source("\x00").first_run_spec("\x00") is None


def test_format_elapsed_time_buckets_and_rounding():
    assert format_elapsed_time(0.0005) == "<1 ms"
    assert format_elapsed_time(0.05).endswith("ms")
    assert format_elapsed_time(0.999) == "999 ms"
    assert format_elapsed_time(2.5) == "2.50s"
    assert "m" in format_elapsed_time(65)
    # format_elapsed_time rounds to two decimals before choosing minutes vs seconds.
    # Values like 59.999s must show as 1m 0s, and sub-second times stay in milliseconds.
    assert format_elapsed_time(59.999) == "1m 0s"
    assert format_elapsed_time(59.994) == "59.99s"


def test_parse_run_import_call_params_nested_unary():
    code = (
        'result = run_units({"helper": "h", "params": {"n": -5, "items": [-1, 2], '
        '"pos": +3, "dbl": -(-4)}}, None, {})\n'
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_units")
    assert spec is not None
    assert spec["params"] == {"n": -5, "items": [-1, 2], "pos": 3, "dbl": 4}


def test_rps_insert_failed_outcome_empty_str_uses_repr():
    class Blank(Exception):
        def __str__(self) -> str:
            return "  "

    out = rps_insert_failed_outcome(Blank(), t0=0.0)
    assert out["ok"] is False
    assert "Blank()" in out["message"]
    assert "result:  (" not in out["message"]


def test_rps_insert_failed_outcome_logs_type_and_exc_info(caplog):
    """RPS insert-fail path must log str/repr and exc_info so Arch debug shows UNO errors."""
    import logging

    err = RuntimeError("insertDocumentFromURL")
    with caplog.at_level(logging.ERROR, logger="writeragent.scripting"):
        out = rps_insert_failed_outcome(err, t0=0.0)
    assert out["ok"] is False
    assert "insertDocumentFromURL" in out["message"]
    assert any(r.exc_info is not None and "RuntimeError" in r.getMessage() for r in caplog.records)


def test_script_uses_run_import_in_comment_not_matched():
    code = "# run_vision(data)\nresult = 42\n"
    assert ScriptFacts.from_source(code).calls("run_vision") is False


def test_build_helper_script_template_bare_data_only_for_injected_data():
    template = build_helper_script_template(
        helper="describe_data",
        params={"column": "data", "data": "data"},
        description="Describe",
        import_module="writeragent.scripting.analysis",
        run_name="run_analysis",
        data_expr="data",
    )
    assert "column='data'" in template
    assert "data=data" in template


def test_direct_call_unresolved_name_is_omitted():
    code = (
        "from writeragent.scripting.units import convert_quantity\n"
        "convert_quantity(user_var)\n"
    )
    assert ScriptFacts.from_source(code).first_run_spec("run_units") == {
        "helper": "convert_quantity",
        "params": {},
    }


def test_unresolved_output_style_is_omitted():
    code = (
        "from writeragent.scripting.units import convert_quantity\n"
        "convert_quantity(1, 'm', 'km', output_style=style_var)\n"
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_units")
    assert spec is not None
    assert spec["params"] == {
        "value": 1,
        "from": "m",
        "to": "km",
    }


def test_literal_none_is_kept():
    code = (
        "from writeragent.scripting.units import convert_quantity\n"
        "convert_quantity(None)\n"
    )
    assert ScriptFacts.from_source(code).first_run_spec("run_units") == {
        "helper": "convert_quantity",
        "params": {"value": None},
    }


def test_unresolved_list_and_dict_value_are_omitted():
    code = (
        'result = run_units({"helper": "convert_quantity", "params": {"value": user_var, "to": "km", "items": [1, user_var]}}, None, {})\n'
    )
    spec = ScriptFacts.from_source(code).first_run_spec("run_units")
    assert spec is not None
    assert spec["params"] == {"to": "km"}


def test_run_trusted_calc_data_helper_sheet_disposal_propagates():
    from plugin.scripting.domain_registry import get_domain_wiring
    from plugin.scripting.helper_domain import run_trusted_calc_data_helper
    from plugin.framework.errors import DocumentDisposedError

    row = get_domain_wiring("forecast")
    client_mock = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.calc_addin_data.resolve_python_data", return_value=([[1]], None)),
        patch("plugin.calc.bridge.CalcBridge") as mock_bridge,
        patch("plugin.scripting.client.run_forecast", client_mock),
    ):
        mock_bridge.return_value.get_active_sheet.side_effect = DisposedException("disposed")
        with pytest.raises(DocumentDisposedError):
            run_trusted_calc_data_helper(
                MagicMock(),
                MagicMock(),
                row,
                helper="forecast_time_series",
                data=[[1]],
            )
    client_mock.assert_not_called()


def test_run_trusted_calc_data_helper_sheet_name_failure_is_best_effort():
    from plugin.scripting.domain_registry import get_domain_wiring
    from plugin.scripting.helper_domain import run_trusted_calc_data_helper

    class RuntimeException(Exception):
        pass

    row = get_domain_wiring("forecast")
    client_mock = MagicMock(return_value={"status": "ok"})
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.calc_addin_data.resolve_python_data", return_value=([[1]], None)),
        patch("plugin.calc.bridge.CalcBridge") as mock_bridge,
        patch("plugin.scripting.client.run_forecast", client_mock),
    ):
        mock_bridge.return_value.get_active_sheet.side_effect = RuntimeError("no sheet")
        res1 = run_trusted_calc_data_helper(
            MagicMock(),
            MagicMock(),
            row,
            helper="forecast_time_series",
            data=[[1]],
        )
        assert res1 == {"status": "ok"}
        client_mock.assert_called_once()
        _, kwargs1 = client_mock.call_args
        assert kwargs1.get("context") is None

        client_mock.reset_mock()
        mock_bridge.return_value.get_active_sheet.side_effect = RuntimeException("runtime err")
        res2 = run_trusted_calc_data_helper(
            MagicMock(),
            MagicMock(),
            row,
            helper="forecast_time_series",
            data=[[1]],
        )
        assert res2 == {"status": "ok"}
        client_mock.assert_called_once()
        _, kwargs2 = client_mock.call_args
        assert kwargs2.get("context") is None


def test_supports_calc_or_writer_manual():
    assert supports_calc_or_writer_manual(None) is False

    doc_writer = MagicMock()
    doc_writer.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    assert supports_calc_or_writer_manual(doc_writer) is True

    doc_calc = mark_calc(MagicMock())
    assert supports_calc_or_writer_manual(doc_calc) is True

    doc_other = MagicMock()
    doc_other.supportsService.return_value = False
    assert supports_calc_or_writer_manual(doc_other) is False


def test_needs_data_binding_on_calc_domains():

    calc_doc = object()
    with patch("plugin.framework.doc_type.is_calc", return_value=True):
        assert ScriptFacts.from_source(
            "from writeragent.scripting.analysis import run_analysis\nresult = run_analysis(...)\n",
        ).needs_data_binding(doc=calc_doc) is True
        assert ScriptFacts.from_source(
            'from writeragent.scripting.forecast import run_forecast\nresult = run_forecast({"helper": "forecast_time_series", "params": {}}, data, {})\n',
        ).needs_data_binding(doc=calc_doc) is True
        assert ScriptFacts.from_source("# writeragent:text helper=full params={}\n").needs_data_binding(doc=calc_doc) is False
        assert ScriptFacts.from_source('print("hi")\n').needs_data_binding(doc=calc_doc) is False


def test_needs_data_binding_for_direct_helper_templates():
    from plugin.scripting.domain_registry import get_domain_wiring
    from plugin.scripting.duckdb_sql import get_sql_script_templates

    calc_doc = object()
    with patch("plugin.framework.doc_type.is_calc", return_value=True):
        assert ScriptFacts.from_source(
            get_domain_wiring("analysis").templates()["describe_data"],
        ).needs_data_binding(doc=calc_doc) is True
        assert ScriptFacts.from_source(
            get_sql_script_templates()["query_sheet_sql"],
        ).needs_data_binding(doc=calc_doc) is True


def test_needs_data_binding_ignores_comments_and_non_calc():

    calc_doc = object()
    non_calc_doc = object()

    def is_calc_mock(doc: object) -> bool:
        return doc is calc_doc

    viz_code = "from writeragent.scripting.viz import quick_plot\nresult = quick_plot()\n"

    with patch("plugin.framework.doc_type.is_calc", side_effect=is_calc_mock):
        assert ScriptFacts.from_source("# run_analysis(foo)\n").needs_data_binding(doc=calc_doc) is False
        assert ScriptFacts.from_source('x = "run_analysis("\n').needs_data_binding(doc=calc_doc) is False
        assert ScriptFacts.from_source("run_analysis()\n").needs_data_binding(doc=calc_doc) is True
        assert (
            ScriptFacts.from_source(
                "result = writeragent.scripting.analysis.run_analysis()\n",
            ).needs_data_binding(doc=calc_doc)
            is True
        )
        assert ScriptFacts.from_source("query_folder_sql()\n").needs_data_binding(doc=calc_doc) is True
        assert (
            ScriptFacts.from_source(
                "import writeragent.scripting.analysis as analysis\nresult = analysis.describe_data()\n",
            ).needs_data_binding(doc=calc_doc)
            is True
        )
        assert (
            ScriptFacts.from_source(
                "import writeragent.scripting.analysis\nresult = writeragent.scripting.analysis.describe_data()\n",
            ).needs_data_binding(doc=calc_doc)
            is False
        )
        assert ScriptFacts.from_source("run_analysis(\n").needs_data_binding(doc=calc_doc) is True
        assert ScriptFacts.from_source("run_viz()\n").needs_data_binding(doc=non_calc_doc) is False
        assert ScriptFacts.from_source(viz_code).needs_data_binding(doc=non_calc_doc) is False
        assert ScriptFacts.from_source(viz_code).needs_data_binding(doc=calc_doc) is True


def test_rps_error_outcome_without_run_clock_keeps_message():
    assert rps_error_outcome("boom", t0=None) == {"ok": False, "message": "boom"}
    assert rps_error_outcome("boom", t0=None, traceback="tb") == {
        "ok": False,
        "message": "boom",
        "traceback": "tb",
    }


def test_rps_ok_outcome_no_output_flag():
    out = rps_ok_outcome("done", result=None, stdout=None, no_output=True)
    assert out == {"ok": True, "status_ok_text": "done", "result": None, "no_output": True}
    assert "stdout" not in out

    out_normal = rps_ok_outcome("done", result=42)
    assert out_normal == {"ok": True, "status_ok_text": "done", "result": 42}
    assert "no_output" not in out_normal
    assert "stdout" not in out_normal


def test_escape_for_html_insert_single_escapes():
    from plugin.scripting.helper_domain import escape_for_html_insert

    escaped = escape_for_html_insert("<b>&")
    assert escaped == "&lt;b&gt;&amp;"
    assert escape_for_html_insert(3) == "3"


@pytest.mark.verification
def test_parse_run_import_call_spec_literal() -> None:
    code1 = 'run_sql({"helper": "query_folder_sql", "params": {"files": ["a.csv"]}})'
    spec1 = ScriptFacts.from_source(code1).first_run_spec("run_sql")
    assert isinstance(spec1, dict)
    assert spec1.get("helper") == "query_folder_sql"
    assert spec1.get("params") == {"files": ["a.csv"]}


@pytest.mark.parametrize(
    ("doc_type", "should_succeed"),
    [
        ("calc", True),
        ("draw", False),
        (None, False),
    ],
)
def test_run_domain_symbolic_uses_passed_doc_type(doc_type: str | None, should_succeed: bool) -> None:
    from plugin.framework.errors import ToolExecutionError
    from plugin.scripting.helper_domain import run_domain

    doc = mark_calc(MagicMock())
    kwargs: dict[str, object] = {"helper": "symbolic_simplify", "params": {"expression": "x + x"}}
    if doc_type is not None:
        kwargs["doc_type"] = doc_type

    with patch("plugin.scripting.client.run_symbolic", return_value={"status": "ok"}) as mock_run_symbolic:
        if should_succeed:
            res = run_domain("math", MagicMock(), doc, **kwargs)
            assert res == {"status": "ok"}
            mock_run_symbolic.assert_called_once()
        else:
            with pytest.raises(ToolExecutionError, match="Writer or Calc"):
                run_domain("math", MagicMock(), doc, **kwargs)
            mock_run_symbolic.assert_not_called()
    doc.supportsService.assert_not_called()


def test_rps_insert_failed_outcome_uses_user_facing_undo_unavailable_message() -> None:
    from plugin.doc.compound_undo import undo_unavailable_error
    from plugin.scripting.helper_domain import rps_insert_failed_outcome

    out = rps_insert_failed_outcome(undo_unavailable_error("this insert"), t0=0.0)
    assert out["ok"] is False
    assert "not recording undo" in out["message"]
    assert "Tell the user" not in out["message"]
    assert "Do not repeat the call" not in out["message"]


@pytest.mark.parametrize("readonly", [True, False])
def test_rps_insert_failed_outcome_hides_agent_text_of_calc_refusals(readonly) -> None:
    from plugin.calc.manipulator import check_editable

    doc = MagicMock()
    doc.isReadonly.return_value = readonly
    with patch("plugin.calc.manipulator.range_has_locked_cell", return_value=True), pytest.raises(CalcError) as exc_info:
        check_editable(doc, cell_range=MagicMock())

    out = rps_insert_failed_outcome(exc_info.value, t0=0.0)
    assert out["ok"] is False
    assert str(exc_info.value) not in out["message"]
    assert "sheet_protect" not in out["message"] and "Ask the user" not in out["message"]
