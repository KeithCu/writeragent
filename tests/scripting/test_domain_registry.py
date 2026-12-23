# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Structural tests for the trusted-helper domain registry."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.scripting.domain_registry import (
    PICKER_WIRING,
    POST_VENV_DOMAIN_ORDER,
    WIRING_TABLE,
    get_domain_wiring,
)
from plugin.scripting.helper_domain import _RUN_DATA_BINDING_CALLS


def test_sheet_runner_rows_set_every_field_the_sheet_runner_reads():
    sheet_rows = [w for w in WIRING_TABLE if w.runner == "sheet"]
    assert sheet_rows
    for w in sheet_rows:
        assert w.error_code and w.helper_domain and w.rpc_domain and w.empty_data_message, w.id


def test_registry_module_attr_targets_resolve():
    # These modules import without a live LibreOffice (vision_egress, vision_runner,
    # vision_templates, viz, symbolic, units, text_analytics, quant_egress,
    # optimize, forecast, analysis_egress, duckdb_sql, analysis).
    from plugin.scripting.domain_registry import _resolve_module_attr

    targets: list[str] = []
    for w in WIRING_TABLE:
        targets.append(w.insert_ref)
        if w.is_result_ref is not None:
            targets.append(w.is_result_ref)
        if w.insert_kwargs_from_code is not None:
            targets.append(w.insert_kwargs_from_code)
    for p in PICKER_WIRING:
        if p.templates_ref is not None:
            targets.append(p.templates_ref)
        targets.append(p.supports_ref)

    for target in targets:
        assert target.count(":") == 1, target
        mod_name, attr_name = target.split(":")
        assert "." in mod_name, target
        assert attr_name.isidentifier(), target
        fn = _resolve_module_attr(target)
        assert callable(fn), target


def test_helper_rows_have_registered_names():
    from plugin.scripting.helper_registry import names

    for w in WIRING_TABLE:
        if w.helper_domain is not None:
            assert len(names(w.helper_domain)) > 0, f"Expected non-empty names for {w.id} (helper_domain={w.helper_domain})"


def test_wiring_and_post_venv_and_run_import_binding_agree():
    """Same domain ids in WIRING_TABLE and POST_VENV_DOMAIN_ORDER.

    Picker is not 1:1 (text is wiring-only) — do not assert that.
    Order of the two wiring lists is intentionally different; only membership is shared.
    The toolbar is Calc-only for every name, including run_viz, so it is not compared to post_venv_calc_only.
    """
    wiring_ids = {w.id for w in WIRING_TABLE}
    assert set(POST_VENV_DOMAIN_ORDER) == wiring_ids
    for run_name in _RUN_DATA_BINDING_CALLS:
        assert run_name.startswith("run_")
        domain_id = run_name[len("run_") :]
        assert domain_id in wiring_ids


def test_calc_only_insert_passes_document_then_context():
    """Calc egress is (doc, ctx, result). Swapping those args inserts into the wrong object."""
    ctx, doc = object(), object()
    result = {"helper": "x"}
    for wiring in WIRING_TABLE:
        seen: dict[str, tuple[object, ...]] = {}

        def _record(*args: object, **_kwargs: object) -> int:
            seen["args"] = args
            return 2

        with patch("plugin.scripting.domain_registry._resolve_module_attr", return_value=_record):
            wiring.insert(ctx, doc, result)
        if wiring.post_venv_calc_only:
            assert seen["args"] == (doc, ctx, result), wiring.id
        else:
            assert seen["args"] == (ctx, doc, result), wiring.id


def test_calc_only_insert_forwards_kwargs():
    wiring = next(w for w in WIRING_TABLE if w.post_venv_calc_only)
    ctx, doc, result = object(), object(), {"helper": "x"}
    seen: dict[str, object] = {}

    def _record(*args: object, **kwargs: object) -> int:
        seen["args"] = args
        seen["kwargs"] = kwargs
        return 3

    with patch("plugin.scripting.domain_registry._resolve_module_attr", return_value=_record):
        assert wiring.insert(ctx, doc, result, start_col=4) == 3
    assert seen["args"] == (doc, ctx, result)
    assert seen["kwargs"] == {"start_col": 4}


def test_vision_html_block_count_ignores_tag_prefixes():
    wiring = next(w for w in WIRING_TABLE if w.id == "vision")
    html = (
        "<html><head><title>t</title></head><header></header><hr>"
        "<pre>no</pre><param name='p'/><p>a</p><p class='x'>b</p>"
        "<h2>c</h2><table><tr><td>d</td></tr></table>"
    )
    out = wiring.format_ok(
        result={"helper": "extract_structure", "html": html, "metrics": {"table_count": 1}},
        t0=0.0,
        insert_outcome=("inserted", False),
    )
    assert "4 blocks" in out["status_ok_text"]
    assert "1 tables" in out["status_ok_text"]


def test_picker_domains_unique_origins_and_prefixes():
    domains = PICKER_WIRING
    origins = [d.origin for d in domains]
    prefixes = [d.display_prefix for d in domains]
    assert len(origins) == len(set(origins))
    assert len(prefixes) == len(set(prefixes))


def test_picker_supports_returns_false_when_check_raises():
    from plugin.scripting.domain_registry import PickerWiring

    wiring = PickerWiring(
        origin="test",
        display_prefix="[Test] ",
        title="Test",
        supports_ref="plugin.scripting.domain_registry:does_not_exist",
    )
    assert wiring.supports(object()) is False


def test_sql_is_result_handles_missing_duckdb_sql():
    # LibrePy bundles omit duckdb_sql; ImportError must return False so other domains still run.

    sql_wiring = next(w for w in WIRING_TABLE if w.id == "sql")

    with patch("plugin.scripting.domain_registry._resolve_module_attr", side_effect=ImportError("No module named 'plugin.scripting.duckdb_sql'")):
        assert sql_wiring.is_result({"some": "result"}) is False


def test_is_reserved_script_name():
    from plugin.scripting.domain_registry import is_reserved_script_name, RESERVED_SCRIPT_PREFIXES

    assert is_reserved_script_name("[Doc] MyScript") is True
    assert is_reserved_script_name("[Vision] extract_text") is True
    assert is_reserved_script_name("[Analysis] describe_data") is True
    assert is_reserved_script_name("MyScript") is False
    assert is_reserved_script_name("DocScript") is False
    for prefix in RESERVED_SCRIPT_PREFIXES:
        assert is_reserved_script_name(f"{prefix} test") is True


def test_rps_spec_insert_forwards_return_value():
    wiring = next(w for w in WIRING_TABLE if w.id == "viz")

    with patch("plugin.scripting.domain_registry._resolve_module_attr", return_value=lambda *a, **kw: 42):
        assert wiring.insert(object(), object(), {}) == 42

    with patch("plugin.scripting.domain_registry._resolve_module_attr", return_value=lambda *a, **kw: "empty"):
        assert wiring.insert(object(), object(), {}) == "empty"

    with patch("plugin.scripting.domain_registry._resolve_module_attr", return_value=lambda *a, **kw: None):
        assert wiring.insert(object(), object(), {}) is None


@pytest.mark.parametrize("helper", ["extract_text", "extract_structure"])
def test_try_rps_post_venv_vision_empty_reports_no_text(helper):
    from plugin.scripting.python_runner import try_rps_post_venv

    wiring = get_domain_wiring("vision")
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"

    result_data = {
        "status": "ok",
        "helper": helper,
        "full_text": "",
        "tables": [],
        "html": "<h1>image</h1><p></p>",
        "metrics": {"line_count": 0, "block_count": 0, "table_count": 0},
    }
    out = try_rps_post_venv(wiring, ctx=MagicMock(), doc=doc, result_data=result_data, t0=0.0, stdout=None)
    assert out is not None
    assert "No text detected." in out["status_ok_text"]
    assert "Inserted" not in out["status_ok_text"]


@pytest.mark.parametrize(
    ("outcome", "expected_note"),
    [
        ("image_deleted", "Source images deleted: 1."),
        ("image_kept", "Image kept because LibreOffice cannot record deleting it as a tracked change."),
    ],
)
def test_try_rps_post_venv_vision_source_image_note(outcome, expected_note):
    from plugin.scripting.python_runner import try_rps_post_venv

    wiring = get_domain_wiring("vision")
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    result_data = {
        "status": "ok",
        "helper": "extract_text",
        "full_text": "hello",
        "html": "<p>hello</p>",
        "metrics": {"line_count": 1},
    }
    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=(outcome, False)):
        out = try_rps_post_venv(wiring, ctx=MagicMock(), doc=doc, result_data=result_data, t0=0.0, stdout=None)
    assert out is not None
    assert expected_note in out["status_ok_text"]


def test_try_rps_post_venv_vision_inserted_reports_inserted_message():
    from plugin.scripting.python_runner import try_rps_post_venv

    wiring = get_domain_wiring("vision")
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    result_data = {
        "status": "ok",
        "helper": "extract_text",
        "full_text": "hello",
        "html": "<p>hello</p>",
        "metrics": {"line_count": 1},
    }
    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)):
        out = try_rps_post_venv(wiring, ctx=MagicMock(), doc=doc, result_data=result_data, t0=0.0, stdout=None)
    assert out is not None
    assert "Inserted formatted HTML" in out["status_ok_text"]


def test_picker_supports_matches_post_venv_calc_only():
    by_id = {w.id: w for w in WIRING_TABLE}
    for row in PICKER_WIRING:
        if row.origin not in by_id:
            # Picker-only sections (such as samples) supply their own templates_ref and are not post-venv domains.
            assert row.templates_ref is not None
            assert row.supports_ref.count(":") == 1
            continue
        if by_id[row.origin].post_venv_calc_only:
            assert row.supports_ref == "plugin.framework.doc_type:is_calc"
        else:
            assert row.supports_ref != "plugin.framework.doc_type:is_calc"
            assert row.supports_ref.count(":") == 1
    assert set(by_id) - {row.origin for row in PICKER_WIRING} == {"text"}


def test_units_format_ok_joins_formatted_list():
    wiring = next(w for w in WIRING_TABLE if w.id == "units")
    out = wiring.format_ok(
        result={
            "helper": "convert_quantity",
            "formatted": ["36 km/h", "72 km/h"],
            "text": "2 quantities converted",
        },
        t0=0.0,
    )
    assert "36 km/h, 72 km/h" in out["status_ok_text"]
    assert "['36 km/h'" not in out["status_ok_text"]


def test_picker_rows_without_templates_ref_use_their_wiring_row():
    # Vision, SQL, and Samples supply external template builders; all other picker rows
    # resolve templates directly from their WIRING_TABLE row via get_domain_wiring.
    assert {row.origin for row in PICKER_WIRING if row.templates_ref is not None} == {"vision", "sql", "samples"}
    for row in PICKER_WIRING:
        if row.templates_ref is None:
            templates = row.templates()
            assert templates == get_domain_wiring(row.origin).templates()
            assert len(templates) > 0
