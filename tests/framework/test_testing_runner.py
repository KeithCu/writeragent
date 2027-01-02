# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for native-runner progress and CLI filter helpers."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import plugin.framework.config as config_mod
from plugin.framework.event_bus import get_event_bus
import plugin.testing_runner as tr
from tests.harness.strip_bundle import skip_if_release_build

from plugin.testing_runner import (
    _APPLICATION_ERROR_MARKER,
    _exit_after_summary,
    _dotted_functions_for,
    _expand_bare_test_filters,
    _function_name_matches,
    _is_case_id,
    _module_matches_filters,
    _parse_dotted_selector,
    _native_suite_save,
    _native_suite_sort_key,
    _test_function_filters,
    collect_post_test_death,
    current_office,
    expand_soak_pair,
    probe_uno_bridge,
    record_test_end,
    record_test_start,
)


@pytest.fixture(autouse=True)
def _keep_helpers_unwrapped(monkeypatch) -> None:
    """The runner wraps these for its whole process; here that would reach later tests, which have no office.

    Also clears WRITERAGENT_UNO_TIER so make test-bot WRITERAGENT_UNO_TIER=... does not leak into unit tests.
    """
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr("tests.harness.vcl_main._UNGUARDED_HELPERS", ())
    monkeypatch.setattr("tests.harness.vcl_main._SOLARMUTEX_CALLBACKS", ())


def test_test_function_filters_skips_module_path_tokens() -> None:
    assert _test_function_filters(["test_cells_uno", "tests/calc/foo.py"]) == []
    assert _test_function_filters(["test_read_range_format_info_performance"]) == [
        "test_read_range_format_info_performance"
    ]


def test_parse_dotted_selector_forms() -> None:
    assert _parse_dotted_selector("tests/writer/test_foo_uno.py") is None
    assert _parse_dotted_selector("tests/writer/test_foo_uno.test_a_uno") == (
        "tests/writer/test_foo_uno.py",
        ["test_a_uno"],
    )
    assert _parse_dotted_selector("tests/writer/test_foo_uno.test_a_uno,test_b_uno") == (
        "tests/writer/test_foo_uno.py",
        ["test_a_uno", "test_b_uno"],
    )
    assert _parse_dotted_selector("tests/writer/test_foo_uno.py.test_a_uno") == (
        "tests/writer/test_foo_uno.py",
        ["test_a_uno"],
    )
    assert _parse_dotted_selector("test_foo_uno.test_a_uno") == (
        "test_foo_uno.py",
        ["test_a_uno"],
    )
    assert _parse_dotted_selector("test_cells_uno") is None
    assert _parse_dotted_selector("tests/calc/foo.py") is None
    assert _parse_dotted_selector("E") is None


def test_test_function_filters_skips_dotted_selectors() -> None:
    assert _test_function_filters(["tests/writer/test_foo_uno.test_a_uno", "E"]) == ["E"]
    assert _test_function_filters(["test_foo_uno.py.test_a_uno"]) == []


def test_module_matches_and_dotted_functions_for_file(tmp_path: Path) -> None:
    path = tmp_path / "test_foo_uno.py"
    path.write_text(
        "def test_a_uno(ctx):\n    return\n\ndef test_b_uno(ctx):\n    return\n",
        encoding="utf-8",
    )
    full = str(path)
    assert _module_matches_filters(full, [f"{full[:-3]}.test_a_uno"]) is True
    assert _module_matches_filters(full, [str(tmp_path / "test_other_uno.test_a_uno")]) is False
    assert _module_matches_filters(full, ["test_foo_uno.test_a_uno"]) is True
    assert _dotted_functions_for(full, [f"{full[:-3]}.test_a_uno,test_b_uno"]) == [
        "test_a_uno",
        "test_b_uno",
    ]
    assert _dotted_functions_for(full, ["tests/other/test_other_uno.test_a_uno"]) is None


def test_expand_bare_test_filters_unique_and_ambiguous(tmp_path: Path) -> None:
    repo = tmp_path
    tests = repo / "tests"
    one = tests / "writer" / "test_foo_uno.py"
    left = tests / "calc" / "test_dup_uno.py"
    right = tests / "draw" / "test_dup_uno.py"
    one.parent.mkdir(parents=True)
    left.parent.mkdir(parents=True)
    right.parent.mkdir(parents=True)
    for path in (one, left, right):
        path.write_text("def test_a_uno(ctx):\n    return\n", encoding="utf-8")
    candidates = [str(one), str(left), str(right)]
    expanded, err = _expand_bare_test_filters(
        ["test_foo_uno.test_a_uno", "E"], candidates, str(repo)
    )
    assert err is None
    assert expanded == [f"{str(one)[:-3]}.test_a_uno", "E"]
    expanded, err = _expand_bare_test_filters(["test_foo_uno.py"], candidates, str(repo))
    assert err is None
    assert expanded == [str(one)]
    expanded, err = _expand_bare_test_filters(["test_foo_uno"], candidates, str(repo))
    assert err is None
    assert expanded == [str(one)]
    expanded, err = _expand_bare_test_filters(
        ["tests/writer/test_foo_uno.test_a_uno"], candidates, str(repo)
    )
    assert err is None
    assert expanded == ["tests/writer/test_foo_uno.test_a_uno"]
    _, err = _expand_bare_test_filters(["test_dup_uno.py"], candidates, str(repo))
    assert err is not None
    assert "test_dup_uno.py matches more than one file; pass a path:" in err
    err_paths = err.replace(os.sep, "/")
    assert "tests/calc/test_dup_uno.py" in err_paths
    assert "tests/draw/test_dup_uno.py" in err_paths
    _, err = _expand_bare_test_filters(["test_missing_uno.test_a_uno"], candidates, str(repo))
    assert err == "no test file named test_missing_uno.py under tests/"
    expanded, err = _expand_bare_test_filters(
        ["test_read_range_format_info_performance"], candidates, str(repo)
    )
    assert err is None
    assert expanded == ["test_read_range_format_info_performance"]


def test_test_function_filters_accepts_packet_letter_and_case_id() -> None:
    assert _test_function_filters(["E", "f3a", "B"]) == ["E", "f3a", "B"]
    assert _test_function_filters(["tests/chatbot/test_mock_llm_sidebar_uno.py", "E"]) == ["E"]


def test_is_case_id() -> None:
    assert _is_case_id("f3a") is True
    assert _is_case_id("e9") is True
    assert _is_case_id("b1a") is True
    assert _is_case_id("f") is False
    assert _is_case_id("f10") is True
    assert _is_case_id("test_f1") is False


def test_function_name_matches_packet_letter() -> None:
    assert _function_name_matches("test_f18_event_ping_then_hello", ["F"]) is True
    assert _function_name_matches("test_f3a_hang_the_stream_then_hello", ["f"]) is True
    assert _function_name_matches("test_b1a_stop_ramble_then_hello", ["B"]) is True
    assert _function_name_matches("test_e9c_hitl_change", ["E"]) is True
    assert _function_name_matches("test_c1_say_nothing_truncated_then_hello", ["C"]) is True
    assert _function_name_matches("test_d1_think_out_loud_thinking_then_html", ["D"]) is True
    assert _function_name_matches("test_foo_bar", ["F"]) is False
    assert _function_name_matches("test_e7_outline_delegate", ["B"]) is False
    assert _function_name_matches("test_p1_total_row_peer_roundtrip", ["P"]) is True
    assert _function_name_matches("test_p2_wait_after_accepted_deadlocks_peer", ["p"]) is True
    assert _function_name_matches("test_p3_busy_then_queue_reply", ["P"]) is True
    assert _function_name_matches("test_p3_writer_busy_queues_calc_reply", ["P"]) is True
    assert _function_name_matches("test_p3_writer_busy_queues_calc_reply", ["p3"]) is True
    assert _function_name_matches("test_panel_factory", ["P"]) is False


def test_function_name_matches_case_id_no_prefix_bleed() -> None:
    assert _function_name_matches("test_f1_crash_the_stream_then_hello", ["f1"]) is True
    assert _function_name_matches("test_f10_truncated_json_then_hello", ["f1"]) is False
    assert _function_name_matches("test_f10_truncated_json_then_hello", ["f10"]) is True
    assert _function_name_matches("test_e9a_hitl_accept", ["e9"]) is False
    assert _function_name_matches("test_e9a_hitl_accept", ["e9a"]) is True


def test_function_name_matches_full_test_name() -> None:
    name = "test_e7_outline_delegate"
    assert _function_name_matches(name, [name]) is True
    assert _function_name_matches("test_e7_outline_delegate_extra", ["test_e7_outline_delegate"]) is True
    assert _function_name_matches("test_e70_other", ["test_e7"]) is False


def test_module_matches_filters_by_path_or_def_name(tmp_path: Path) -> None:
    path = tmp_path / "test_cells_uno.py"
    path.write_text("def test_read_range_format_info_performance(ctx, doc):\n    return\n", encoding="utf-8")
    full = str(path)
    assert _module_matches_filters(full, ["test_cells_uno"]) is True
    assert _module_matches_filters(full, ["test_read_range_format_info_performance"]) is True
    assert _module_matches_filters(full, ["test_unrelated_other"]) is False


def test_module_matches_filters_by_packet_letter(tmp_path: Path) -> None:
    path = tmp_path / "test_mock_llm_sidebar_uno.py"
    path.write_text(
        "def test_f1_crash(ctx):\n    return\n\ndef test_e7_outline(ctx):\n    return\n",
        encoding="utf-8",
    )
    full = str(path)
    assert _module_matches_filters(full, ["E"]) is True
    assert _module_matches_filters(full, ["B"]) is False
    assert _module_matches_filters(full, ["f1"]) is True
    assert _module_matches_filters(full, ["f10"]) is False


def test_cli_filters_default_empty() -> None:
    assert isinstance(current_office().options.filters, list)
    assert current_office().options.filters == []


def test_probe_uno_bridge_states() -> None:
    assert probe_uno_bridge(None) == "no_probe"
    assert probe_uno_bridge(object()) == "no_probe"

    class _Alive:
        def getServiceManager(self) -> object:
            return object()

    assert probe_uno_bridge(_Alive()) == "alive"

    class _Dead:
        def getServiceManager(self) -> None:
            raise RuntimeError("Binary URP bridge disposed during call")

    assert probe_uno_bridge(_Dead()) == "disposed"

    class _Boom:
        def getServiceManager(self) -> None:
            raise ValueError("no desktop")

    assert probe_uno_bridge(_Boom()) == "error:ValueError"


def test_function_name_matches_draw_tree_prefix_bleed() -> None:
    """FILTER=test_get_draw_tree also selects the blank/label test; --pair must not."""
    assert _function_name_matches(
        "test_get_draw_tree_marks_blank_and_label_hint",
        ["test_get_draw_tree"],
    ) is True
    assert "test_get_draw_tree_marks_blank_and_label_hint" not in expand_soak_pair("tree-math")


def test_note_stderr_line_sets_salabort_flag() -> None:
    office = current_office()
    office.reset_death_signals(clear_proc=True)
    assert office.consume_application_error() is False
    office.note_stderr_line("warn: something else")
    assert office.consume_application_error() is False
    office.note_stderr_line("  %s  " % _APPLICATION_ERROR_MARKER)
    assert office.consume_application_error() is True
    assert office.consume_application_error() is False
    office.reset_death_signals(clear_proc=True)


def test_collect_post_test_death_application_error() -> None:
    office = current_office()
    office.reset_lifecycle_breadcrumb()
    office.reset_death_signals(clear_proc=True)
    office.note_stderr_line(_APPLICATION_ERROR_MARKER)
    reason = collect_post_test_death(None)
    assert reason is not None
    office.reset_death_signals(clear_proc=True)


def test_collect_post_test_death_soffice_exit() -> None:
    class _DeadProc:
        pid = 123

        def poll(self) -> int:
            return 1

    office = current_office()
    office.reset_lifecycle_breadcrumb()
    office.reset_death_signals(clear_proc=True)
    tr._office.soffice_proc = _DeadProc()
    assert office.soffice_exit_code() == 1
    reason = collect_post_test_death(None)
    assert reason is not None
    office.reset_death_signals(clear_proc=True)


@pytest.mark.parametrize(
    ("paths", "expected_before_pairs"),
    [
        # GHA 34551644954: other suites must run before leftover peer docs.
        pytest.param(
            [
                "/tmp/tests/chatbot/test_peer_message_uno.py",
                "/tmp/tests/doc/test_text_helpers_uno.py",
                "/tmp/tests/chatbot/test_slash_popup_uno.py",
            ],
            [
                ("test_slash_popup_uno.py", "test_text_helpers_uno.py"),
                ("test_text_helpers_uno.py", "test_peer_message_uno.py"),
            ],
            id="puts_peer_last",
        ),
        # GHA 34616287301: leftover Math Draw hung notebook import-filter load.
        pytest.param(
            [
                "/tmp/tests/chatbot/test_peer_message_uno.py",
                "/tmp/tests/draw/test_draw_uno.py",
                "/tmp/tests/notebook/test_import_filter_uno.py",
                "/tmp/tests/draw/test_draw_forms_uno.py",
                "/tmp/tests/impress/test_impress_uno.py",
            ],
            [
                ("test_import_filter_uno.py", "test_draw_uno.py"),
                ("test_draw_forms_uno.py", "test_draw_uno.py"),
                ("test_impress_uno.py", "test_draw_uno.py"),
                ("test_draw_uno.py", "test_peer_message_uno.py"),
            ],
            id="puts_draw_uno_before_peer",
        ),
        # GHA 34648929578: leftover paste Writers poisoned Hidden Budget_read.
        pytest.param(
            [
                "/tmp/tests/calc/test_formulas_uno.py",
                "/tmp/tests/calc/test_rich_html_uno.py",
                "/tmp/tests/chatbot/test_slash_popup_uno.py",
                "/tmp/tests/doc/test_document_research_uno.py",
                "/tmp/tests/notebook/test_import_filter_uno.py",
                "/tmp/tests/draw/test_draw_uno.py",
                "/tmp/tests/chatbot/test_peer_message_uno.py",
            ],
            [
                ("test_slash_popup_uno.py", "test_formulas_uno.py"),
                ("test_document_research_uno.py", "test_formulas_uno.py"),
                ("test_import_filter_uno.py", "test_rich_html_uno.py"),
                ("test_formulas_uno.py", "test_draw_uno.py"),
                ("test_rich_html_uno.py", "test_draw_uno.py"),
                ("test_draw_uno.py", "test_peer_message_uno.py"),
            ],
            id="defers_html_paste_after_doc_research",
        ),
        # GHA 37406913485: designs must not inherit the bridge suite's recycle.
        pytest.param(
            [
                "/tmp/tests/draw/test_draw_forms_uno.py",
                "/tmp/tests/draw/test_bridge_uno.py",
                "/tmp/tests/doc/test_visual_helpers_uno.py",
                "/tmp/tests/draw/test_designs_uno.py",
                "/tmp/tests/calc/test_cells_uno.py",
                "/tmp/tests/draw/test_draw_uno.py",
            ],
            [
                ("test_cells_uno.py", "test_visual_helpers_uno.py"),
                ("test_visual_helpers_uno.py", "test_designs_uno.py"),
                ("test_designs_uno.py", "test_bridge_uno.py"),
                ("test_bridge_uno.py", "test_draw_forms_uno.py"),
                ("test_draw_forms_uno.py", "test_draw_uno.py"),
            ],
            id="runs_designs_before_bridge",
        ),
    ],
)
def test_native_suite_sort_key_windows_ordering(
    monkeypatch,
    paths: list[str],
    expected_before_pairs: list[tuple[str, str]],
) -> None:
    """Windows native suite ordering isolates leftover docs and recycle boundaries."""

    monkeypatch.setattr(tr.sys, "platform", "win32")
    names = [p.rsplit("/", 1)[-1] for p in sorted(paths, key=_native_suite_sort_key)]
    for earlier, later in expected_before_pairs:
        assert names.index(earlier) < names.index(later)


def test_native_suite_sort_key_posix_keeps_path_order(monkeypatch) -> None:
    """Linux PR CI must not defer draw_uno; POSIX still closes Math OLE."""

    monkeypatch.setattr(tr.sys, "platform", "linux")
    paths = [
        "/tmp/tests/chatbot/test_peer_message_uno.py",
        "/tmp/tests/draw/test_draw_uno.py",
        "/tmp/tests/notebook/test_import_filter_uno.py",
        "/tmp/tests/draw/test_designs_uno.py",
        "/tmp/tests/draw/test_bridge_uno.py",
    ]
    assert sorted(paths, key=_native_suite_sort_key) == sorted(paths)


def test_office_recycle_request_is_consumed_once() -> None:
    """Recycle requests preserve distinct reasons and clear on consume."""
    office = current_office()
    office.consume_recycle_request()
    assert office.consume_recycle_request() == ""
    office.request_recycle("timeout")
    office.request_recycle("draw close skipped")
    office.request_recycle("timeout")
    assert office.consume_recycle_request() == "timeout, draw close skipped"
    assert office.consume_recycle_request() == ""
    office.request_recycle("")
    assert office.consume_recycle_request() == "unspecified"


def test_recycle_harness_office_forgets_old_office_and_logs_reason(monkeypatch) -> None:
    import tests.testing_utils as tu

    office = current_office()
    saved_proc = office.soffice_proc
    saved_user_profile = office.options.use_user_profile
    new_ctx = object()
    keeper_sentinel = object()
    logged: list[str] = []

    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: None)
    monkeypatch.setattr(tr.time, "sleep", lambda _s: None)
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "1234")
    monkeypatch.setattr(tr, "_bootstrap_office", lambda: new_ctx)
    monkeypatch.setattr(tr, "_rebootstrap_ctx", lambda _ctx: None)
    monkeypatch.setattr(tr, "_open_keeper", lambda _ctx: keeper_sentinel)
    monkeypatch.setattr(tr, "_progress_verbose", lambda msg: logged.append(msg))
    monkeypatch.setattr(office.options, "use_user_profile", False)

    tu._NATIVE_DOC_POOL.clear()
    tu._NATIVE_DOC_POOL[(1, "writer", True)] = object()
    tu._set_windows_leftover_open(3)
    try:
        got_ctx, got_keeper = tr._recycle_harness_office(object(), "timeout")
        assert got_ctx is new_ctx
        assert got_keeper is keeper_sentinel
        assert tu._windows_leftover_open() == 0
        assert len(tu._NATIVE_DOC_POOL) == 0
        assert any("reason=timeout" in line for line in logged)
    finally:
        tu._NATIVE_DOC_POOL.clear()
        tu._set_windows_leftover_open(0)
        office.soffice_proc = saved_proc
        office.options.use_user_profile = saved_user_profile


def test_alias_runner_module_points_package_name_at_main(monkeypatch) -> None:
    fake_main = types.ModuleType("__main__")
    monkeypatch.setattr(tr, "__name__", "__main__")
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    monkeypatch.delitem(sys.modules, "plugin.testing_runner", raising=False)
    tr._alias_runner_module()
    assert sys.modules["plugin.testing_runner"] is fake_main


def test_alias_runner_module_is_noop_when_imported() -> None:
    tr._alias_runner_module()
    assert sys.modules["plugin.testing_runner"] is tr


def test_exit_after_summary_hard_exits_on_clean_pass(monkeypatch) -> None:
    """GHA 35527291175: pyuno GC SIGABRT after total_passed must not fail make."""

    seen: list[int] = []

    def fake_exit(code: int) -> None:
        seen.append(code)
        raise SystemExit("hard-exit")

    monkeypatch.setattr(tr.os, "_exit", fake_exit)
    try:
        _exit_after_summary(0)
    except SystemExit as exc:
        assert exc.args == ("hard-exit",)
    else:
        raise AssertionError("expected os._exit on clean pass")
    assert seen == [0]


def test_exit_after_summary_keeps_systemexit_on_failure(monkeypatch) -> None:
    def boom(code: int) -> None:
        raise AssertionError(f"os._exit must not hide failures, got {code}")

    monkeypatch.setattr(tr.os, "_exit", boom)
    try:
        _exit_after_summary(1)
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("expected SystemExit(1) on failure")


def test_native_suite_save_forwards_text_model_event_key(monkeypatch) -> None:
    """Sidebar setup calls set_text_model, which always passes event_key."""
    from plugin.framework.client.model_fetcher import set_text_model

    captured: list[tuple[dict[str, object], str | None]] = []

    def original(patch: dict[str, object], *, event_key: str | None = None) -> None:
        captured.append((patch, event_key))

    override: dict[str, object] = {}

    def wrapper(patch: dict[str, object], *, event_key: str | None = None) -> None:
        _native_suite_save(
            patch,
            event_key=event_key,
            ctx=object(),
            review_mode_override=override,
            original_save=original,
        )

    monkeypatch.setattr("plugin.framework.client.model_fetcher.get_config", lambda key: "")
    monkeypatch.setattr("plugin.framework.client.model_fetcher.save", wrapper)

    set_text_model("mock-model", update_lru=False)
    assert captured == [({"text_model": "mock-model"}, None)]

    set_text_model("mapped-model", update_lru=False, event_key="ai.text_model")
    assert captured[-1] == ({"text_model": "mapped-model"}, "ai.text_model")


def test_native_suite_save_review_mode_keeps_mapped_event_key(monkeypatch) -> None:
    emitted: list[tuple[str, dict[str, object]]] = []

    def emit(event: str, **data: object) -> None:
        emitted.append((event, dict(data)))

    monkeypatch.setattr(get_event_bus(), "emit", emit)
    override: dict[str, object] = {}
    ctx = object()

    def original(patch: dict[str, object], *, event_key: str | None = None) -> None:
        raise AssertionError("review mode stays in memory")

    _native_suite_save(
        {"doc.agent_edit_review_mode": "record"},
        event_key=None,
        ctx=ctx,
        review_mode_override=override,
        original_save=original,
    )
    assert override["doc.agent_edit_review_mode"] == "record"
    assert emitted == [("config:changed", {"ctx": ctx})]

    _native_suite_save(
        {"doc.agent_edit_review_mode": "wait"},
        event_key="ai.review",
        ctx=ctx,
        review_mode_override=override,
        original_save=original,
    )
    assert override["doc.agent_edit_review_mode"] == "wait"
    assert emitted[-1] == ("config:changed", {"key": "ai.review", "value": "wait", "ctx": ctx})


def test_uno_module_import_error_fails_the_run(monkeypatch, tmp_path) -> None:
    """A *_uno.py that fails to import must set total_failed so main() exits 1."""
    plugin_dir = tmp_path / "plugin"
    tests_dir = tmp_path / "tests"
    plugin_dir.mkdir()
    tests_dir.mkdir()
    (tests_dir / "test_r48_import_fail_uno.py").write_text(
        "from os import no_such_writeragent_pkg_r48a\n",
        encoding="utf-8",
    )
    (tests_dir / "test_r48_syntax_uno.py").write_text("def (\n", encoding="utf-8")
    (tests_dir / "test_r48_skip_native_uno.py").write_text(
        "SKIP_NATIVE_RUN_ALL = True\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "filters", [])
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    leaked = (
        "plugin.tests.test_r48_import_fail_uno",
        "plugin.tests.test_r48_syntax_uno",
        "plugin.tests.test_r48_skip_native_uno",
    )
    try:
        ctx = types.SimpleNamespace(getServiceManager=lambda: object())
        summary = json.loads(tr.run_all_tests(ctx))
    finally:
        for key in leaked:
            sys.modules.pop(key, None)

    assert int(summary.get("total_failed", 0) or 0) == 2
    names = {entry["name"] for entry in summary["suites"]}
    assert "test_r48_import_fail_uno" in names
    assert "test_r48_syntax_uno" in names
    assert "test_r48_skip_native_uno" not in names
    by_name = {entry["name"]: entry for entry in summary["suites"]}
    assert by_name["test_r48_import_fail_uno"]["failed"] == 1
    assert any("ImportError" in line for line in by_name["test_r48_import_fail_uno"]["log"])
    assert by_name["test_r48_syntax_uno"]["failed"] == 1
    assert any("SyntaxError" in line for line in by_name["test_r48_syntax_uno"]["log"])


def test_clean_test_does_not_probe_pids(monkeypatch) -> None:
    calls = []

    def counting_pids() -> str:
        calls.append(1)
        return "1"

    monkeypatch.setattr(tr, "_soffice_pids", counting_pids)
    current_office().reset_death_signals(clear_proc=True)
    current_office().reset_lifecycle_breadcrumb()
    record_test_start("s.a")
    assert len(calls) == 1
    record_test_end("s.a", "OK")
    assert len(calls) == 1

    class FakeCtx:
        def getServiceManager(self):
            return object()

    assert collect_post_test_death(FakeCtx()) is None
    assert len(calls) == 1
    record_test_start("s.b")
    assert len(calls) == 1


def test_dead_office_still_probes_pids(monkeypatch) -> None:
    calls = []

    def counting_pids() -> str:
        calls.append(1)
        return "1"

    monkeypatch.setattr(tr, "_soffice_pids", counting_pids)

    class DeadProc:
        pid = 123

        def poll(self):
            return 1

    monkeypatch.setattr(tr._office, "soffice_proc", DeadProc())
    reason = collect_post_test_death(None)
    assert reason is not None
    assert len(calls) > 0


def test_soffice_pids_probe_passes_timeout(monkeypatch) -> None:
    recorded_calls: list[dict[str, Any]] = []

    def fake_check_output(*args: Any, **kwargs: Any) -> str:
        recorded_calls.append(kwargs)
        return ""

    monkeypatch.setattr(tr.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(tr.sys, "platform", "linux")
    assert tr._soffice_pids() == "-"
    assert len(recorded_calls) == 2
    assert all(kw.get("timeout") == 2 for kw in recorded_calls)

    recorded_calls.clear()
    monkeypatch.setattr(tr.sys, "platform", "win32")
    assert tr._soffice_pids() == "-"
    assert len(recorded_calls) == 1
    assert recorded_calls[0].get("timeout") == 2


def test_soffice_pids_scopes_pgrep_to_owned_office_group(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []

    def fake_check_output(cmd: list[str], **_kwargs: Any) -> str:
        seen_cmds.append(list(cmd))
        return "4242\n"

    monkeypatch.setattr(tr.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(tr.sys, "platform", "linux")
    monkeypatch.setattr(tr._office, "soffice_proc", None)
    assert tr._soffice_pids() == "4242"
    assert seen_cmds == [["pgrep", "-x", "soffice.bin"], ["pgrep", "-x", "soffice"]]

    seen_cmds.clear()
    monkeypatch.setattr(tr._office, "soffice_proc", types.SimpleNamespace(pid=9876))
    assert tr._soffice_pids() == "4242"
    assert seen_cmds == [
        ["pgrep", "-g", "9876", "-x", "soffice.bin"],
        ["pgrep", "-g", "9876", "-x", "soffice"],
    ]


def test_progress_appends_timestamp_only_to_suite_and_test_lines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re

    tr._progress("SUITE start writer.sample_uno")
    tr._progress("TEST call writer.sample_uno.test_ok")
    tr._progress("BOOTSTRAP stripped venv dir")
    lines = capsys.readouterr().err.splitlines()
    assert re.fullmatch(r"SUITE start writer\.sample_uno t=\d+\.\d{2}", lines[0]), lines[0]
    assert re.fullmatch(r"TEST call writer\.sample_uno\.test_ok t=\d+\.\d{2}", lines[1]), lines[1]
    assert lines[2] == "BOOTSTRAP stripped venv dir"


def _run_filter_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    suite_names: tuple[str, ...] | dict[str, str],
    filters: list[str],
    *,
    shard: int = 0,
) -> dict[str, Any]:
    plugin_dir = tmp_path / "plugin"
    tests_dir = tmp_path / "tests"
    plugin_dir.mkdir(exist_ok=True)
    tests_dir.mkdir(exist_ok=True)
    default_body = (
        "from plugin.testing_runner import native_test\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
    )
    items = (
        suite_names.items()
        if isinstance(suite_names, dict)
        else ((name, default_body) for name in suite_names)
    )
    names: list[str] = []
    for name, body in items:
        names.append(name)
        (tests_dir / name).write_text(body, encoding="utf-8")

    opts = tr.current_office().options
    monkeypatch.setattr(opts, "use_user_profile", False)
    monkeypatch.setattr(opts, "filters", list(filters))
    monkeypatch.setattr(opts, "soak_repeat", 1)
    monkeypatch.setattr(opts, "shard", shard)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    mod_names = [f"plugin.tests.{name[:-3]}" for name in names]
    try:
        ctx = types.SimpleNamespace(getServiceManager=lambda: object())
        return json.loads(tr.run_all_tests(ctx))
    finally:
        for mod_name in mod_names:
            sys.modules.pop(mod_name, None)


def test_typo_filter_fails_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary = _run_filter_discovery(monkeypatch, tmp_path, ("test_ok_uno.py",), ["no_such_test_zzz"])
    assert summary.get("total_failed") == 1
    discovery_suites = [s for s in summary["suites"] if s["name"] == "discovery"]
    assert len(discovery_suites) == 1
    assert discovery_suites[0]["failed"] == 1


@pytest.mark.parametrize(
    "bad_filter",
    [
        "tests/test_typo_uno.py",
        "tests/test_typo_uno.test_missing",
        "test_typo_uno",
    ],
)
def test_unmatched_path_filter_beside_matching_suite_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_filter: str
) -> None:
    ok_suite = tmp_path / "tests" / "test_ok_uno.py"
    summary = _run_filter_discovery(
        monkeypatch, tmp_path, ("test_ok_uno.py",), [str(ok_suite), bad_filter]
    )
    assert summary.get("total_failed") == 1
    assert summary.get("total_passed") == 0
    assert [s["name"] for s in summary["suites"]] == ["discovery"]
    msg = summary["suites"][0]["log"][0]
    assert bad_filter in msg
    assert "path/test_file.test_name" in msg


def test_sharded_path_filters_run_each_shards_file_and_fail_on_typo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    suite_names = ("test_a_uno.py", "test_b_uno.py")
    rels = [f"tests/{name}" for name in suite_names]
    shard_files = {shard: tr._select_shard_paths(rels, shard) for shard in (1, 2)}
    assert all(len(paths) == 1 for paths in shard_files.values())

    for shard, expected in shard_files.items():
        summary = _run_filter_discovery(monkeypatch, tmp_path, suite_names, rels, shard=shard)
        assert summary.get("total_failed", 0) == 0
        assert summary.get("total_passed") == 1
        assert [s["name"] for s in summary["suites"]] == [Path(expected[0]).stem]

    typo = "tests/typo_uno.py"
    summary = _run_filter_discovery(
        monkeypatch, tmp_path, suite_names, [*rels, typo], shard=1
    )
    assert summary.get("total_failed") == 1
    assert summary.get("total_passed") == 0
    assert [s["name"] for s in summary["suites"]] == ["discovery"]
    msg = summary["suites"][0]["log"][0]
    assert typo in msg
    assert all(rel not in msg for rel in rels)


@pytest.mark.parametrize(
    ("filters", "expected_suite"),
    [
        (["test_ok", "test_typo"], "discovery"),
        (["tests/test_ok_uno.py", "test_ok", "test_typo"], "discovery"),
        (["tests/test_ok_uno.test_ok,test_typo"], "test_ok_uno"),
        (["tests/test_ok_uno.py.test_ok,test_typo"], "test_ok_uno"),
    ],
)
def test_unmatched_function_selector_beside_matching_selector_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    filters: list[str],
    expected_suite: str,
) -> None:
    summary = _run_filter_discovery(monkeypatch, tmp_path, ("test_ok_uno.py",), filters)
    assert summary.get("total_failed") == 1
    assert summary.get("total_passed") == 0
    assert [s["name"] for s in summary["suites"]] == [expected_suite]
    msg = summary["suites"][0]["log"][0]
    assert "['test_typo']" in msg
    assert "tier='all'" in msg


def test_dotted_typo_in_skip_native_run_all_facade_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    suites = {
        "test_a_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_ok(ctx):\n"
            "    pass\n"
        ),
        "test_fac_uno.py": (
            "SKIP_NATIVE_RUN_ALL = True\n"
            "def test_real(ctx):\n"
            "    pass\n"
        ),
    }
    summary = _run_filter_discovery(
        monkeypatch, tmp_path, suites, ["test_ok", "tests/test_fac_uno.test_typo"]
    )
    assert summary.get("total_failed") == 1
    by_name = {s["name"]: s for s in summary["suites"]}
    assert by_name["test_fac_uno"]["failed"] == 1
    assert "['test_typo']" in by_name["test_fac_uno"]["log"][0]


def test_unmatched_packet_and_case_id_beside_match_fail_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    suites = {
        "test_packets_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_f1_sample(ctx):\n"
            "    pass\n"
        )
    }
    for bad_pair, missing, present in ((["F", "Z"], "Z", "F"), (["f1", "f99"], "f99", "f1")):
        summary = _run_filter_discovery(monkeypatch, tmp_path, suites, bad_pair)
        assert summary.get("total_failed") == 1
        assert summary.get("total_passed") == 0
        assert [s["name"] for s in summary["suites"]] == ["discovery"]
        msg = summary["suites"][0]["log"][0]
        assert repr(missing) in msg
        assert repr(present) not in msg


def test_sharded_function_filters_allow_cross_shard_match_and_fail_on_typo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    suites = {
        name: (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            f"def {fn}(ctx):\n"
            "    pass\n"
        )
        for name, fn in (("test_a_uno.py", "test_alpha"), ("test_b_uno.py", "test_beta"))
    }
    rels = [f"tests/{name}" for name in suites]
    shard_files = {shard: tr._select_shard_paths(rels, shard) for shard in (1, 2)}
    assert all(len(paths) == 1 for paths in shard_files.values())

    for shard, expected in shard_files.items():
        summary = _run_filter_discovery(
            monkeypatch, tmp_path, suites, ["test_alpha", "test_beta"], shard=shard
        )
        assert summary.get("total_failed", 0) == 0
        assert summary.get("total_passed") == 1
        assert [s["name"] for s in summary["suites"]] == [Path(expected[0]).stem]

    summary = _run_filter_discovery(
        monkeypatch, tmp_path, suites, ["test_alpha", "test_typo"], shard=1
    )
    assert summary.get("total_failed") == 1
    assert summary.get("total_passed") == 0
    assert [s["name"] for s in summary["suites"]] == ["discovery"]
    assert "test_typo" in summary["suites"][0]["log"][0]


def test_run_module_suite_fails_missing_dotted_function_beside_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @tr.native_test
    def test_ok(ctx=None):
        return None

    def test_helper(ctx=None):
        return None

    module = types.SimpleNamespace(
        __file__="/tmp/tests/test_sample_uno.py",
        test_ok=test_ok,
        test_helper=test_helper,
    )
    opts = tr.current_office().options
    monkeypatch.setattr(opts, "filters", ["/tmp/tests/test_sample_uno.test_ok,test_helper"])
    monkeypatch.setattr(opts, "tier", "all")
    passed, failed, suite_log = tr.run_module_suite(object(), module, "test_sample_uno")
    assert (passed, failed) == (0, 1)
    assert "test_helper" in suite_log[0]
    assert "test_ok" not in suite_log[0]


def test_run_module_suite_skips_nightly_dotted_function_under_pr_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @tr.native_test
    def test_ok(ctx=None):
        return None

    @tr.native_test(nightly=True)
    def test_slow(ctx=None):
        return None

    module = types.SimpleNamespace(
        __file__="/tmp/tests/test_sample_uno.py",
        test_ok=test_ok,
        test_slow=test_slow,
    )
    opts = tr.current_office().options
    monkeypatch.setattr(opts, "filters", ["/tmp/tests/test_sample_uno.test_ok,test_slow"])
    monkeypatch.setattr(opts, "tier", "pr")
    passed, failed, _suite_log = tr.run_module_suite(object(), module, "test_sample_uno")
    assert (passed, failed) == (1, 0)


def test_missing_tests_tree_fails_the_run(monkeypatch, tmp_path) -> None:
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()

    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    summary = json.loads(tr.run_all_tests(object()))
    assert summary.get("total_failed") == 1
    discovery_suites = [s for s in summary["suites"] if s["name"] == "discovery"]
    assert len(discovery_suites) == 1
    assert discovery_suites[0]["failed"] == 1


def test_run_all_tests_restores_config_module(monkeypatch, tmp_path) -> None:
    import plugin.framework.config as config_mod

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    orig = (config_mod.get_config, config_mod.save, config_mod.get_config_dict)
    tr.run_all_tests(object())
    assert (config_mod.get_config, config_mod.save, config_mod.get_config_dict) == orig


def test_uno_shards_cover_every_suite_file() -> None:
    """Each discovered *_uno.py lands in exactly one shard, and no shard is empty."""
    repo_root = Path(__file__).resolve().parents[2]
    paths = sorted(p.relative_to(repo_root).as_posix() for p in (repo_root / "tests").rglob("test_*_uno.py"))
    assigned = tr._uno_shards_for(paths)
    assert set(assigned) == set(paths)
    assert set(assigned.values()) == set(range(1, tr.UNO_SHARD_COUNT + 1))


def test_uno_shard_durations_pack_nearly_even() -> None:
    """Recorded durations should pack into nearly equal shards; refresh the file when they drift."""
    durations = tr._load_uno_shard_durations()
    assigned = tr._uno_shards_for(list(durations))
    totals = [0.0] * tr.UNO_SHARD_COUNT
    for path, seconds in durations.items():
        totals[assigned[path] - 1] += seconds
    assert max(totals) - min(totals) <= 1.0


def test_new_suite_file_does_not_move_recorded_files() -> None:
    """A new suite path joins a shard without changing where any recorded file runs."""
    durations = tr._load_uno_shard_durations()
    new_paths = ["tests/writer/test_zz_new_suite_uno.py", "tests/calc/test_aa_new_suite_uno.py"]
    assert not set(new_paths) & set(durations)
    before = tr._uno_shards_for(list(durations))
    after = tr._uno_shards_for([*durations, *new_paths])
    assert {path: after[path] for path in durations} == before
    assert all(after[path] in range(1, tr.UNO_SHARD_COUNT + 1) for path in new_paths)


def test_pack_uno_subset_balances_durations_and_fills_every_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Subset packing balances known durations and keeps every worker non-empty."""
    assert tr.pack_uno_subset([], workers=3) == []
    fake_durations = {
        "tests/a/test_slow_uno.py": 40.0,
        "tests/a/test_med1_uno.py": 20.0,
        "tests/a/test_med2_uno.py": 20.0,
        "tests/a/test_fast1_uno.py": 10.0,
        "tests/a/test_fast2_uno.py": 10.0,
        "tests/a/test_fast3_uno.py": 10.0,
        "tests/a/test_fast4_uno.py": 10.0,
    }
    monkeypatch.setattr(tr, "_load_uno_shard_durations", lambda: fake_durations)
    groups = tr.pack_uno_subset(list(fake_durations), workers=3)
    assert len(groups) == 3
    assert all(groups)
    flat = [item for group in groups for item in group]
    assert sorted(flat) == sorted(fake_durations)
    totals = [sum(fake_durations[path] for path in group) for group in groups]
    assert sorted(totals) == [40.0, 40.0, 40.0]

    # Unknown paths all take the median duration and split evenly by count.
    unknown = [f"tests/x/test_unknown_{idx}_uno.py" for idx in range(7)]
    unknown_groups = tr.pack_uno_subset(unknown, workers=3)
    assert sorted(len(group) for group in unknown_groups) == [2, 2, 3]
    assert sorted(item for group in unknown_groups for item in group) == sorted(unknown)

    with pytest.raises(ValueError):
        tr.pack_uno_subset(["tests/a/test_slow_uno.py"], workers=0)


def test_deleted_suite_file_does_not_move_the_rest() -> None:
    durations = tr._load_uno_shard_durations()
    paths = list(durations)
    full = tr._uno_shards_for(paths)
    without_one = tr._uno_shards_for(paths[1:])
    assert {path: full[path] for path in paths[1:]} == without_one


def test_pr_ci_shard_matrix_runs_every_shard() -> None:
    """The CI matrix must list every runner shard, or the files in a missing shard never run."""
    skip_if_release_build(".github/ not in stripped release tree")
    yaml = pytest.importorskip("yaml")
    workflow = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pr-ci.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    shard_job = jobs["test-uno-shard"]
    assert shard_job["name"] == f"UNO Shard ${{{{ matrix.shard }}}}/{tr.UNO_SHARD_COUNT} (${{{{ matrix.os }}}})"
    assert shard_job["strategy"]["matrix"]["shard"] == list(range(1, tr.UNO_SHARD_COUNT + 1))
    assert "test-uno" not in jobs
    run_steps = [step.get("run", "") for step in shard_job["steps"]]
    assert any(
        'timeout -k 60 23m make test-uno-shard SHARD="${{ matrix.shard }}" WORKERS=3 TIER=pr' in cmd
        and "WRITERAGENT_UNO_TEST_TIMEOUT" not in cmd
        and 'make test-uno-full FILTER="--shard ${{ matrix.shard }} --tier pr"' in cmd
        for cmd in run_steps
    )
    upload_steps = [
        step
        for step in shard_job["steps"]
        if step.get("with", {}).get("path") == "/tmp/writeragent-test-uno-logs-*"
    ]
    assert len(upload_steps) == 1
    upload_step = upload_steps[0]
    assert "(failure() || cancelled()) && runner.os == 'Linux'" in upload_step["if"]
    assert upload_step["with"]["if-no-files-found"] == "ignore"
    assert "shard${{ matrix.shard }}" in upload_step["with"]["name"]


def test_discover_uno_files_partitions_pr_tier_across_shards_and_workers() -> None:
    """Every PR-tier suite runs exactly once across both shards and 3 workers per shard."""
    repo_root = Path(__file__).resolve().parents[2]
    all_pr = tr.discover_uno_files(repo_root, tier="pr")
    assert all_pr
    assert not [path for path in all_pr if tr.is_nightly_uno_file(path)]
    assert not [
        path
        for path in all_pr
        if Path(path).name in tr._USER_PROFILE_ONLY_UNO or Path(path).name in tr._DEMO_ONLY_UNO
    ]

    seen: list[str] = []
    for shard in range(1, tr.UNO_SHARD_COUNT + 1):
        shard_files = tr.discover_uno_files(repo_root, tier="pr", shard=shard)
        chunks = tr.pack_uno_subset(shard_files, workers=3)
        assert len(chunks) == 3
        assert all(chunks)
        for chunk in chunks:
            seen.extend(chunk)
    assert len(seen) == len(set(seen))
    assert sorted(seen) == all_pr


def test_nightly_uno_workflow_runs_nightly_tier_only() -> None:
    """Nightly workflow runs on schedule/dispatch only and runs the nightly tier."""
    skip_if_release_build(".github/ not in stripped release tree")
    yaml = pytest.importorskip("yaml")
    workflow = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "nightly-uno.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    # PyYAML parses bare YAML `on:` as boolean True.
    triggers = data.get("on", data.get(True))
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert "pull_request" not in triggers
    run_steps = [step.get("run", "") for step in data["jobs"]["nightly-uno"]["steps"]]
    assert any('make test-uno-nightly' in cmd for cmd in run_steps)


def test_nightly_uno_workflow_runs_full_roundtrip_pass() -> None:
    """Nightly workflow runs the full round-trip matrix and all other @roundtrip suites."""
    skip_if_release_build(".github/ not in stripped release tree")
    yaml = pytest.importorskip("yaml")
    repo_root = Path(__file__).resolve().parents[2]
    workflow = repo_root / ".github" / "workflows" / "nightly-uno.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    job = data["jobs"]["roundtrip-full"]
    assert str(job["env"]["WRITERAGENT_ROUNDTRIP_FULL"]) == "1"
    run_steps = [step.get("run", "") for step in job["steps"]]
    assert any("make test-roundtrip" in cmd and "test-roundtrip-suites" not in cmd for cmd in run_steps)
    assert any("make test-roundtrip-suites" in cmd for cmd in run_steps)

    if shutil.which("make") is None:
        pytest.skip("make not on PATH")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "WRITERAGENT_UNO_TIER"}
    }
    proc = subprocess.run(
        ["make", "-n", "-C", str(repo_root), "test-roundtrip-suites"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WRITERAGENT_ROUNDTRIP_FULL=1" in proc.stdout
    assert "--tier all" in proc.stdout
    # Compare the target's dry-run file list against every test_*_uno.py with a line-start @roundtrip.
    in_recipe = sorted(set(re.findall(r"tests/[^\s'\"]+test_[^\s'\"]+_uno\.py", proc.stdout)))
    expected = sorted(
        str(path.relative_to(repo_root)).replace(os.sep, "/")
        for path in (repo_root / "tests").rglob("test_*_uno.py")
        if re.search(r"(?m)^@roundtrip\b", path.read_text(encoding="utf-8"))
        and path.relative_to(repo_root).as_posix() != "tests/writer/test_roundtrip_uno.py"
    )
    assert expected
    assert in_recipe == expected


def test_uno_shard_durations_excludes_nightly_dirs() -> None:
    """Nightly-only directory weights must not distort PR shard packing."""
    durations = tr._load_uno_shard_durations()
    assert not [path for path in durations if tr.is_nightly_uno_file(path)]


def test_parse_cli_args_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tr.current_office().options, "tier", "pr")
    assert tr._parse_cli_args(["test_cells_uno"]) == ["test_cells_uno"]
    assert tr.current_office().options.tier == "all"
    assert tr._parse_cli_args(["--shard", "2", "--tier", "pr", "test_html_import_uno"]) == [
        "test_html_import_uno"
    ]
    assert tr.current_office().options.shard == 2
    assert tr.current_office().options.tier == "pr"
    assert tr._parse_cli_args(["--tier", "nightly"]) == []
    assert tr.current_office().options.tier == "nightly"
    with pytest.raises(SystemExit):
        tr._parse_cli_args(["--tier", "invalid"])


def test_discover_uno_files_sidebar_clicks_requires_user_profile_and_name() -> None:
    """test_sidebar_clicks_uno.py runs only under --user-profile when explicitly named."""
    repo_root = Path(__file__).resolve().parents[2]
    plain_user_profile = tr.discover_uno_files(repo_root, use_user_profile=True)
    assert "tests/chatbot/test_mock_llm_sidebar_uno.py" in plain_user_profile
    assert "tests/chatbot/test_sidebar_clicks_uno.py" not in plain_user_profile

    packet_b = tr.discover_uno_files(repo_root, use_user_profile=True, filters=["B"])
    assert "tests/chatbot/test_sidebar_clicks_uno.py" not in packet_b

    named = tr.discover_uno_files(
        repo_root, use_user_profile=True, filters=["tests/chatbot/test_sidebar_clicks_uno.py"]
    )
    assert "tests/chatbot/test_sidebar_clicks_uno.py" in named

    headless_named = tr.discover_uno_files(
        repo_root, use_user_profile=False, filters=["tests/chatbot/test_sidebar_clicks_uno.py"]
    )
    assert "tests/chatbot/test_sidebar_clicks_uno.py" not in headless_named


def test_run_all_tests_tier_partition_is_complementary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR and nightly tiers partition the suite cleanly while default 'all' runs everything."""
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    files = {
        "tests/edit_checks/test_ec_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_ec_one_uno(ctx=None):\n"
            "    pass\n"
        ),
        "tests/writer/test_partial_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "def _wrapped_test(fn):\n"
            "    return native_test(fn)\n"
            "@_wrapped_test\n"
            "def test_fast_part_uno(ctx=None):\n"
            "    pass\n"
            "@native_test(nightly=True)\n"
            "def test_slow_part_uno(ctx=None):\n"
            "    pass\n"
        ),
        "tests/writer/test_all_moved_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_only_slow_uno(ctx=None):\n"
            "    pass\n"
        ),
        "tests/writer/test_fast_uno.py": (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_quick_uno(ctx=None):\n"
            "    pass\n"
        ),
    }
    for rel, content in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    monkeypatch.setattr(
        tr,
        "NIGHTLY_UNO_PATHS",
        frozenset({"tests/edit_checks", "tests/writer/test_all_moved_uno.py"}),
    )
    opts = tr.current_office().options
    monkeypatch.setattr(opts, "use_user_profile", False)
    monkeypatch.setattr(opts, "filters", [])
    monkeypatch.setattr(opts, "soak_repeat", 1)
    monkeypatch.setattr(opts, "shard", 0)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    def _run_tier(tier: str) -> tuple[set[str], set[str]]:
        monkeypatch.setattr(opts, "tier", tier)
        summary = json.loads(tr.run_all_tests(types.SimpleNamespace(getServiceManager=lambda: object())))
        assert not summary.get("total_failed"), summary
        suites = {entry["name"] for entry in summary["suites"]}
        tests = {
            f"{entry['name']}.{line.removeprefix('Running test: ').split(' — ')[0]}"
            for entry in summary["suites"]
            for line in entry["log"]
            if line.startswith("Running test: ")
        }
        return suites, tests

    mod_names = (
        "plugin.tests.edit_checks.test_ec_uno",
        "plugin.tests.writer.test_partial_uno",
        "plugin.tests.writer.test_all_moved_uno",
        "plugin.tests.writer.test_fast_uno",
    )
    try:
        all_suites, all_tests = _run_tier("all")
        pr_suites, pr_tests = _run_tier("pr")
        nightly_suites, nightly_tests = _run_tier("nightly")
    finally:
        for name in mod_names:
            sys.modules.pop(name, None)

    assert all_suites == {
        "edit_checks.test_ec_uno",
        "writer.test_partial_uno",
        "writer.test_all_moved_uno",
        "writer.test_fast_uno",
    }
    assert pr_suites == {"writer.test_partial_uno", "writer.test_fast_uno"}
    assert nightly_suites == {
        "edit_checks.test_ec_uno",
        "writer.test_partial_uno",
        "writer.test_all_moved_uno",
    }
    assert pr_tests == {
        "writer.test_partial_uno.test_fast_part_uno",
        "writer.test_fast_uno.test_quick_uno",
    }
    assert nightly_tests == {
        "edit_checks.test_ec_uno.test_ec_one_uno",
        "writer.test_partial_uno.test_slow_part_uno",
        "writer.test_all_moved_uno.test_only_slow_uno",
    }
    assert pr_tests.isdisjoint(nightly_tests)
    assert pr_tests | nightly_tests == all_tests


def test_pr_tier_fails_a_file_whose_tests_all_moved_to_nightly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Such a file belongs in NIGHTLY_UNO_PATHS; passing with 0 tests would hide that PR CI skips it."""
    monkeypatch.setattr(tr.current_office().options, "tier", "pr")
    monkeypatch.setattr(tr.current_office().options, "filters", [])

    @tr.native_test(nightly=True)
    def test_only_uno(ctx=None):
        return None

    module = types.SimpleNamespace(test_only_uno=test_only_uno)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "writer.test_all_nightly_uno")
    assert (passed, failed) == (0, 1)
    assert any("tier='pr'" in line for line in suite_log)


def test_nightly_mark_lengthens_the_watchdog() -> None:
    marked = tr.native_test(nightly=True)(lambda: None)
    assert tr._native_test_timeout_sec(marked._timeout_sec) > tr._NATIVE_TEST_TIMEOUT_SEC
    assert tr.native_test(nightly=True, timeout=300)(lambda: None)._timeout_sec == 300


def test_next_suite_waits_for_a_setting_the_last_one_restored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "writeragent.json"
    config.write_text("{}", encoding="utf-8")
    waits: list[float] = []
    monkeypatch.setattr(tr, "throwaway_writeragent_json", lambda: config)
    monkeypatch.setattr(tr, "time", types.SimpleNamespace(time=lambda: 1000.0, sleep=waits.append))
    for changed_at in (999.0, 900.0):
        os.utime(config, (changed_at, changed_at))
        tr._wait_out_config_cache()
    assert waits == [pytest.approx(1.1), 0.0]


def test_slow_pr_tier_test_gets_a_ci_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tr.current_office().options, "filters", [])
    monkeypatch.setattr(tr, "_PR_TEST_WARN_SEC", -1)
    nightly_fn = tr.native_test(nightly=True)(lambda: None)
    nightly_fn.__name__ = "test_nightly_uno"
    module = types.SimpleNamespace(
        test_slow_uno=tr.native_test(lambda: None),
        test_nightly_uno=nightly_fn,
    )
    module.test_slow_uno.__name__ = "test_slow_uno"
    for tier, github_actions, warned in (
        ("all", "true", False),
        ("pr", "", False),
        ("pr", "true", True),
    ):
        monkeypatch.setattr(tr.current_office().options, "tier", tier)
        if github_actions:
            monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
        else:
            monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        assert tr.run_module_suite(object(), module, "writer.test_slow_uno")[1] == 0
        out = capsys.readouterr()
        combined = out.out + out.err
        assert ("::warning title=Slow PR test::writer.test_slow_uno.test_slow_uno" in combined) is warned
        if tier == "pr":
            assert "skipping 1 test(s) outside tier=pr in writer.test_slow_uno: test_nightly_uno" in combined
        else:
            assert "skipping" not in combined


def test_shard_option_limits_discovery_to_its_files(monkeypatch, tmp_path) -> None:
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    rels = ("tests/calc/test_shard_one_uno.py", "tests/writer/test_zz_shard_three_uno.py")
    for rel in rels:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("from os import no_such_writeragent_pkg_shard\n", encoding="utf-8")

    assigned = tr._uno_shards_for(list(rels))
    chosen = rels[-1]
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "filters", [])
    monkeypatch.setattr(tr.current_office().options, "soak_repeat", 1)
    monkeypatch.setattr(tr.current_office().options, "shard", assigned[chosen])
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    try:
        ctx = types.SimpleNamespace(getServiceManager=lambda: object())
        summary = json.loads(tr.run_all_tests(ctx))
    finally:
        sys.modules.pop("plugin.tests.calc.test_shard_one_uno", None)
        sys.modules.pop("plugin.tests.writer.test_zz_shard_three_uno", None)

    assert {entry["name"] for entry in summary["suites"]} == {"writer.test_zz_shard_three_uno"}


def test_run_all_tests_skips_wa_probe_dirs_unless_explicitly_filtered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Full/shard discovery skips uno-probe throwaway dirs; explicit probe filters still run."""
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    probe_ok = tmp_path / "tests" / f"{tr.PROBE_DIR_PREFIX}111" / "test_probe_one_uno.py"
    probe_other = tmp_path / "tests" / f"{tr.PROBE_DIR_PREFIX}222" / "test_probe_two_uno.py"
    normal = tmp_path / "tests" / "writer" / "test_normal_uno.py"
    for path in (probe_ok, probe_other, normal):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "from plugin.testing_runner import native_test\n@native_test\ndef test_ok(ctx=None):\n    pass\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "soak_repeat", 1)
    monkeypatch.setattr(tr.current_office().options, "shard", 0)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr("plugin.framework.uno_context.set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda _ctx=None: "")
    monkeypatch.setattr("plugin.app.bootstrap", lambda ctx=None: None)
    monkeypatch.setattr("plugin.framework.uno_context.get_desktop", lambda ctx=None: None)

    ctx = types.SimpleNamespace(getServiceManager=lambda: object())
    mod_names = (
        f"plugin.tests.{tr.PROBE_DIR_PREFIX}111.test_probe_one_uno",
        f"plugin.tests.{tr.PROBE_DIR_PREFIX}222.test_probe_two_uno",
        "plugin.tests.writer.test_normal_uno",
    )
    try:
        monkeypatch.setattr(tr.current_office().options, "filters", [])
        unfiltered = json.loads(tr.run_all_tests(ctx))
        assert {entry["name"] for entry in unfiltered["suites"]} == {"writer.test_normal_uno"}

        monkeypatch.setattr(tr.current_office().options, "filters", [str(probe_ok)])
        targeted = json.loads(tr.run_all_tests(ctx))
        assert {entry["name"] for entry in targeted["suites"]} == {
            f"{tr.PROBE_DIR_PREFIX}111.test_probe_one_uno"
        }
    finally:
        for name in mod_names:
            sys.modules.pop(name, None)


def test_parse_cli_args_shard(monkeypatch) -> None:
    monkeypatch.setattr(tr.current_office().options, "shard", 0)
    assert tr._parse_cli_args(["--shard", "2", "test_cells_uno"]) == ["test_cells_uno"]
    assert tr.current_office().options.shard == 2
    with pytest.raises(SystemExit):
        tr._parse_cli_args(["--shard", str(tr.UNO_SHARD_COUNT + 1)])


def test_parse_cli_args_visible_and_filters(monkeypatch) -> None:
    monkeypatch.delenv("WRITERAGENT_UNO_USER_PROFILE", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_SOAK", raising=False)
    monkeypatch.setattr(tr.current_office().options, "show_window", False)
    assert tr._parse_cli_args(["--visible", "tests/x/test_cells_uno.py", "E"]) == [
        "tests/x/test_cells_uno.py",
        "E",
    ]
    assert tr.current_office().options.show_window is True


def test_parse_cli_args_repeat_forms() -> None:
    assert tr._parse_cli_args(["--repeat", "3"]) == []
    assert tr.current_office().options.soak_repeat == 3
    assert tr._parse_cli_args(["--repeat=3"]) == []
    assert tr.current_office().options.soak_repeat == 3


def test_parse_cli_args_rejects_bad_repeat() -> None:
    with pytest.raises(SystemExit):
        tr._parse_cli_args(["--repeat", "abc"])


def test_parse_cli_args_pair_expands(monkeypatch) -> None:
    # _parse_cli_args sets office options; restore it so later run_module_suite tests on the same xdist worker are not filtered.
    monkeypatch.setattr(tr.current_office().options, "exact_function_names", [])
    assert tr._parse_cli_args(["--pair", "tree-math"]) == [
        "test_get_draw_tree",
        "test_insert_math_draw",
    ]
    assert tr.current_office().options.exact_function_names == [
        "test_get_draw_tree",
        "test_insert_math_draw",
    ]


def test_parse_cli_args_user_profile_sets_env(monkeypatch) -> None:
    monkeypatch.delenv("WRITERAGENT_UNO_USER_PROFILE", raising=False)
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    tr._parse_cli_args(["--user-profile"])
    assert tr.current_office().options.use_user_profile is True
    assert os.environ["WRITERAGENT_UNO_USER_PROFILE"] == "1"


@pytest.mark.parametrize(
    ("suite_name", "expected_modules_attr"),
    [
        ("calc.tests", "CALC_MENU_UNIT_MODULES"),
        ("calc.integration_tests", "CALC_MENU_INTEGRATION_MODULES"),
    ],
)
def test_calc_menu_suite_names_dispatch_to_calc_fallbacks(monkeypatch, suite_name, expected_modules_attr) -> None:
    """Regression (#2584): main.RunCalcTests passes "calc.tests"; the generic
    rule derives "run_tests_tests", which would discover zero tests and report
    a false-green 0 passed / 0 failed."""
    import tests.calc.test_calc_uno as calc_menu

    seen: list[tuple[str, ...]] = []

    def fake_aggregated(_ctx: Any, module_names: tuple[str, ...]) -> tuple[int, int, list[str]]:
        seen.append(module_names)
        return len(module_names), 0, []

    monkeypatch.setattr(calc_menu, "_run_calc_menu_aggregated", fake_aggregated)
    passed, failed, _log = tr.run_module_suite(object(), calc_menu, suite_name)

    expected = getattr(calc_menu, expected_modules_attr)
    assert seen == [expected]
    assert passed == len(expected) > 0
    assert failed == 0


def test_rebootstrap_follows_the_new_office_profile(monkeypatch, tmp_path: Path) -> None:
    import plugin.app as app_mod
    import plugin.framework.queue_executor as qe_mod
    import plugin.framework.uno_context as uno_ctx_mod

    def _fake_ctx(user_config: Path) -> Any:
        user_config.mkdir(parents=True, exist_ok=True)
        path_settings = types.SimpleNamespace(UserConfig=str(user_config))
        sm = types.SimpleNamespace(createInstanceWithContext=lambda _name, _ctx: path_settings)
        return types.SimpleNamespace(getServiceManager=lambda: sm)

    ctx_a = _fake_ctx(tmp_path / "profile_a" / "user" / "config")
    ctx_b = _fake_ctx(tmp_path / "profile_b" / "user" / "config")

    monkeypatch.setattr(uno_ctx_mod, "set_fallback_ctx", lambda _ctx: None)
    monkeypatch.setattr(qe_mod.main, "set_context", lambda _ctx: None)
    monkeypatch.setattr(tr, "_ensure_writeragent_bind", lambda: None)
    monkeypatch.setattr(app_mod, "bootstrap", lambda ctx=None: None)
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    config_mod.reset_config_for_tests()

    tr._rebootstrap_ctx(ctx_a)
    config_mod.save({"scripting.python_session_mode": "shared"})
    assert config_mod.get_config("scripting.python_session_mode") == "shared"

    tr._rebootstrap_ctx(ctx_b)
    assert config_mod.get_config("scripting.python_session_mode") == "isolated"

    config_mod.save({"scripting.python_session_mode": "shared"})
    cfg_b = tmp_path / "profile_b" / "user" / "config" / "writeragent.json"
    assert cfg_b.is_file()
    assert config_mod.parse_config_json_text(cfg_b.read_text(encoding="utf-8")) == {
        "scripting.python_session_mode": "shared"
    }


def test_recycle_resets_and_reattaches_office_hooks(monkeypatch, tmp_path) -> None:
    """After an office recycle, stale registries/hooks clear and the new office gets fresh listeners."""
    import plugin.app as app_mod
    import plugin.calc.python.editor_context_menu as ecm
    import plugin.calc.python.workbook_lifecycle as wl
    import plugin.doc.document_helpers as dh
    import plugin.framework.queue_executor as qe_mod
    import plugin.framework.scratch_writer as sw
    import plugin.framework.uno_context as uno_ctx_mod
    import plugin.notebook.notebook_controls as nc
    from tests.testing_utils import forget_office_documents

    attached: list[tuple[str, Any]] = []

    def _fake_ctx(label: str, user_config: Path) -> Any:
        user_config.mkdir(parents=True, exist_ok=True)
        path_settings = types.SimpleNamespace(UserConfig=str(user_config))
        broadcaster = types.SimpleNamespace(
            addDocumentEventListener=lambda listener: attached.append((label, listener))
        )

        desktop = types.SimpleNamespace(
            getCurrentComponent=lambda: None,
            getFrames=lambda: types.SimpleNamespace(getCount=lambda: 0),
        )

        def _create(service: str, _ctx: Any) -> Any:
            if service == "com.sun.star.frame.GlobalEventBroadcaster":
                return broadcaster
            if service == "com.sun.star.frame.Desktop":
                return desktop
            return path_settings

        sm = types.SimpleNamespace(createInstanceWithContext=_create)
        return types.SimpleNamespace(getServiceManager=lambda: sm)

    ctx_a = _fake_ctx("office_a", tmp_path / "office_a" / "config")
    ctx_b = _fake_ctx("office_b", tmp_path / "office_b" / "config")
    current_ctx = [ctx_a]

    office = current_office()
    saved_proc = office.soffice_proc
    saved_user_profile = office.options.use_user_profile
    monkeypatch.setattr(uno_ctx_mod, "set_fallback_ctx", lambda ctx: current_ctx.__setitem__(0, ctx))
    monkeypatch.setattr(uno_ctx_mod, "get_ctx", lambda: current_ctx[0])
    monkeypatch.setattr(dh, "get_ctx", lambda: current_ctx[0])
    monkeypatch.setattr(qe_mod.main, "set_context", lambda _ctx: None)
    monkeypatch.setattr(tr, "_ensure_writeragent_bind", lambda: None)
    monkeypatch.setattr(app_mod, "bootstrap", lambda ctx=None: None)
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: None)
    monkeypatch.setattr(tr.time, "sleep", lambda _s: None)
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "4321")
    monkeypatch.setattr(tr, "_bootstrap_office", lambda: ctx_b)
    monkeypatch.setattr(tr, "_open_keeper", lambda _ctx: None)
    monkeypatch.setattr(office.options, "use_user_profile", False)
    monkeypatch.setattr(dh, "_OPEN_DOC_TYPES_CALLBACK", None)

    forget_office_documents()
    config_mod.reset_config_for_tests()
    try:
        tr._rebootstrap_ctx(ctx_a)
        doc_types_seen: list[frozenset[str]] = []
        dh.DocumentService().watch_open_doc_types(doc_types_seen.append)

        # 3 hooks from _rebootstrap_ctx (ecm, wl, nc) + 1 from watch_open_doc_types.
        assert [label for label, _l in attached] == ["office_a"] * 4

        # Simulate per-document state accumulated on office_a before recycle.
        wl._LISTENERS["uid-1"] = types.SimpleNamespace(_workbook_session_id="calc:old")  # type: ignore[assignment]
        sw._scratch_uids.add("1")
        ecm._registered_controllers.append(object())
        nc._warned_no_container.add("uid-1")

        got_ctx, _keeper = tr._recycle_harness_office(ctx_a, "timeout")
        assert got_ctx is ctx_b
        assert wl._LISTENERS == {}
        assert sw.is_scratch_uid("1") is False
        assert ecm._registered_controllers == []
        assert nc._warned_no_container == set()
        assert [label for label, _l in attached] == ["office_a"] * 4 + ["office_b"] * 4
        assert len({id(listener) for _label, listener in attached}) == 8
    finally:
        monkeypatch.setattr(dh, "_OPEN_DOC_TYPES_CALLBACK", None)
        forget_office_documents()
        config_mod.reset_config_for_tests()
        office.soffice_proc = saved_proc
        office.options.use_user_profile = saved_user_profile


def _run_two_uno_suites(
    monkeypatch,
    tmp_path,
    suite_a_body: str,
    ctx: Any,
    *,
    filters: list[str] | None = None,
    soak_repeat: int = 1,
    proc: Any = None,
    suite_b_body: str | None = None,
) -> dict[str, Any]:
    plugin_dir = tmp_path / "plugin"
    tests_dir = tmp_path / "tests"
    plugin_dir.mkdir()
    tests_dir.mkdir()
    (tests_dir / "test_a_uno.py").write_text(suite_a_body, encoding="utf-8")
    (tests_dir / "test_b_uno.py").write_text(
        suite_b_body
        or (
            "from plugin.testing_runner import native_test\n"
            "@native_test\n"
            "def test_b_ok(ctx):\n"
            "    pass\n"
        ),
        encoding="utf-8",
    )

    office = tr.current_office()
    office.reset_death_signals(clear_proc=True)
    office.soffice_proc = proc
    office.consume_recycle_request()
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    monkeypatch.setattr(office.options, "use_user_profile", False)
    monkeypatch.setattr(office.options, "filters", filters or [])
    monkeypatch.setattr(office.options, "soak_repeat", soak_repeat)
    monkeypatch.setattr("plugin.framework.constants.get_plugin_dir", lambda: str(plugin_dir))
    monkeypatch.setattr(tr, "_rebootstrap_ctx", lambda _ctx: None)
    monkeypatch.setattr(tr, "_open_keeper", lambda _ctx: None)

    try:
        return json.loads(tr.run_all_tests(ctx))
    finally:
        office.reset_death_signals(clear_proc=True)
        office.consume_recycle_request()
        sys.modules.pop("plugin.tests.test_a_uno", None)
        sys.modules.pop("plugin.tests.test_b_uno", None)


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Binary URP bridge already disposed"),
        RuntimeError("null component context service manager"),
    ],
)
def test_dead_office_between_suites_fails_the_run(monkeypatch, tmp_path, exc: Exception) -> None:
    """An office the runner did not start that dies between suites stops the run and marks it failed."""
    bootstrap_calls: list[int] = []
    monkeypatch.setattr(tr, "_bootstrap_office", lambda *_a, **_k: bootstrap_calls.append(1))

    class _Ctx:
        dead = False

        def getServiceManager(self):
            if self.dead:
                raise exc
            return object()

    suite_a = (
        "from plugin.testing_runner import native_test, teardown\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
        "@teardown\n"
        "def _td(ctx):\n"
        "    ctx.dead = True\n"
    )
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, _Ctx())

    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "test_b_uno" not in names
    assert "office" in names
    assert bootstrap_calls == []


def test_failed_recycle_fails_the_run(monkeypatch, tmp_path) -> None:
    """A failed office recycle between suites must fail the run."""
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: None)
    monkeypatch.setattr(
        tr,
        "_bootstrap_office",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no office")),
    )

    suite_a = (
        "from plugin.testing_runner import current_office, native_test\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    current_office().request_recycle('test')\n"
    )
    ctx = types.SimpleNamespace(getServiceManager=lambda: object())
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, ctx)

    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "test_b_uno" not in names
    assert "office" in names


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, "0"),
        (255, "255"),
        (-11, "-11"),
        (3221225477, "3221225477 (0xC0000005)"),
    ],
)
def test_format_exit_code_shows_windows_status_in_hex(code: int, expected: str) -> None:
    assert tr._format_exit_code(code) == expected


def test_dead_office_reports_exit_code_once(monkeypatch, tmp_path, capsys) -> None:
    """When URP dies mid-test, the runner reports the exit code once, recycles, and runs later suites."""

    class _FakeProc:
        def poll(self) -> int:
            return 3221225477

        def wait(self, timeout: int | None = None) -> int:
            return 3221225477

    bootstrap_calls: list[int] = []

    def _fake_bootstrap() -> object:
        bootstrap_calls.append(1)
        return types.SimpleNamespace(getServiceManager=lambda: object())

    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")
    monkeypatch.setattr(tr, "_bootstrap_office", _fake_bootstrap)
    monkeypatch.setattr(tr.time, "sleep", lambda _sec: None)
    suite_a = (
        "from plugin.testing_runner import current_office, native_test\n"
        "@native_test\n"
        "def test_boom(ctx):\n"
        "    current_office().soffice_proc = ctx.proc\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
    )
    ctx = types.SimpleNamespace(getServiceManager=lambda: object(), proc=_FakeProc())
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, ctx)

    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=3221225477 (0xC0000005)") == 1
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_b_uno" in names
    assert "office" not in names
    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1
    assert bootstrap_calls == [1]


@pytest.mark.parametrize("mode", ["raise", "stderr_marker"])
def test_office_abort_in_test_recycles_and_lists_rest_of_suite(monkeypatch, mode: str) -> None:
    """An abort mid-test in a runner-owned soffice requests a recycle and notes skipped tests."""
    office = tr.current_office()
    office.reset_death_signals(clear_proc=True)
    office.consume_recycle_request()
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    monkeypatch.setattr(office, "soffice_proc", types.SimpleNamespace(poll=lambda: None, pid=123))
    ran: list[str] = []

    try:
        def test_first(ctx=None):
            if mode == "raise":
                raise RuntimeError("Binary URP bridge disposed during call")
            print(tr._APPLICATION_ERROR_MARKER, file=sys.stderr)

        def test_after(ctx=None):
            ran.append("after")

        module = types.SimpleNamespace(test_first=test_first, test_after=test_after)
        for fn in (test_first, test_after):
            tr.native_test(fn)

        passed, failed, suite_log = tr.run_module_suite(
            types.SimpleNamespace(getServiceManager=lambda: object()),
            module,
            "fake.abort",
        )

        assert ran == []
        assert passed == 0
        assert failed == 1
        assert office.urp_bridge_dead is False
        assert office.consume_recycle_request() == "office abort"
        assert "NOT RUN after office abort: test_after" in suite_log
    finally:
        office.reset_death_signals(clear_proc=True)
        office.consume_recycle_request()


def test_office_abort_in_last_suite_reports_exit_and_skips_recycle(monkeypatch, tmp_path, capsys) -> None:
    """An abort in the last suite reports the exit code and stops soffice without recycling."""

    class _FakeProc:
        def poll(self) -> int:
            return 3221225477

        def wait(self, timeout: int | None = None) -> int:
            return 3221225477

    bootstrap_calls: list[int] = []
    terminate_calls: list[int] = []
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")
    monkeypatch.setattr(tr, "_bootstrap_office", lambda *_a, **_k: bootstrap_calls.append(1))
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: terminate_calls.append(1))

    suite_a = (
        "from plugin.testing_runner import current_office, native_test\n"
        "@native_test\n"
        "def test_boom(ctx):\n"
        "    current_office().soffice_proc = ctx.proc\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
    )
    ctx = types.SimpleNamespace(getServiceManager=lambda: object(), proc=_FakeProc())
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, ctx, filters=["test_a_uno"])

    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=3221225477 (0xC0000005)") == 1
    assert bootstrap_calls == []
    assert terminate_calls == [1]
    assert summary.get("total_failed") == 1


def test_office_abort_in_last_suite_of_soak_round_recycles_for_next_round(monkeypatch, tmp_path) -> None:
    """An abort in the last suite of a non-final soak round recycles soffice before the next round."""

    class _FakeProc:
        def poll(self) -> int:
            return 3221225477

        def wait(self, timeout: int | None = None) -> int:
            return 3221225477

    class _OldCtx:
        state = [0]
        proc = _FakeProc()

        def getServiceManager(self):
            if self.state[0]:
                raise RuntimeError("Binary URP bridge already disposed")
            return object()

    bootstrap_calls: list[int] = []

    def _fake_bootstrap() -> object:
        bootstrap_calls.append(1)
        return types.SimpleNamespace(getServiceManager=lambda: object(), state=[1])

    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")
    monkeypatch.setattr(tr, "_bootstrap_office", _fake_bootstrap)
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: None)
    monkeypatch.setattr(tr.time, "sleep", lambda _sec: None)

    suite_a = (
        "from plugin.testing_runner import current_office, native_test\n"
        "@native_test\n"
        "def test_boom(ctx):\n"
        "    if ctx.state[0]:\n"
        "        return\n"
        "    current_office().soffice_proc = ctx.proc\n"
        "    ctx.state[0] = 1\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        _OldCtx(),
        filters=["test_a_uno"],
        soak_repeat=2,
    )

    assert bootstrap_calls == [1]
    assert summary.get("total_failed") == 1
    assert summary.get("total_passed") == 1
    assert "office" not in [entry["name"] for entry in summary["suites"]]


def test_soffice_resources_note_samples_only_soffice_bin(monkeypatch) -> None:
    recorded_pids: list[int] = []
    csv_out = (
        '"soffice.exe","100","Console","1","10 K"\r\n'
        '"soffice.bin","200","Console","1","120 K"\r\n'
        '"python.exe","300","Console","1","50 K"\r\n'
    )
    monkeypatch.setattr(tr.subprocess, "check_output", lambda *_a, **_k: csv_out)

    def fake_resources(pid: int) -> tr._ProcessResources:
        recorded_pids.append(pid)
        return tr._ProcessResources(
            gdi=10, gdi_peak=20, user=30, user_peak=40, handles=50, private_mb=128
        )

    monkeypatch.setattr(tr, "_win32_process_resources", fake_resources)
    note = tr._soffice_resources_note()
    assert recorded_pids == [200]
    assert "pid=200 gdi=10/20 user=30/40 handles=50 private_mb=128" in note

    monkeypatch.setattr(tr.sys, "platform", "win32")
    assert tr._soffice_pids() == "100,200"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 API test")
def test_win32_process_resources_reads_this_process() -> None:
    r = tr._win32_process_resources(os.getpid())
    assert r.handles > 0
    assert r.private_mb >= 1
    assert r.gdi_peak >= r.gdi
    assert r.user_peak >= r.user


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 event log test")
def test_windows_crash_event_query_runs() -> None:
    lines = tr._windows_crash_event_lines()
    assert all(not line.startswith("unavailable") for line in lines)


def test_dead_office_after_last_suite_fails_the_run(monkeypatch, tmp_path, capsys) -> None:
    """An office that dies in the last suite's teardown must still fail the run and report exit."""
    monkeypatch.setattr(tr, "_bootstrap_office", lambda *_a, **_k: None)
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")

    class _FakeProc:
        def poll(self) -> int:
            return 3221225477

        def wait(self, timeout: int | None = None) -> int:
            return 3221225477

    class _Ctx:
        dead = False
        proc = _FakeProc()

        def getServiceManager(self):
            if self.dead:
                raise RuntimeError("Binary URP bridge already disposed")
            return object()

    suite_a = (
        "from plugin.testing_runner import current_office, native_test, teardown\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
        "@teardown\n"
        "def _td(ctx):\n"
        "    ctx.dead = True\n"
        "    current_office().soffice_proc = ctx.proc\n"
    )
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, _Ctx(), filters=["test_a_uno"])

    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "office" in names
    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=3221225477 (0xC0000005)") == 1


def test_last_suite_skipped_recycle_does_not_probe_wedged_office(monkeypatch, tmp_path) -> None:
    """When the last suite skips recycle (skip_keeper_close), do not probe a wedged office."""
    terminated: list[int] = []
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: terminated.append(1))

    class _Ctx:
        dead = False

        def getServiceManager(self):
            if self.dead:
                raise RuntimeError("wedged office")
            return object()

    suite_a = (
        "from plugin.testing_runner import current_office, native_test, teardown\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
        "@teardown\n"
        "def _td(ctx):\n"
        "    ctx.dead = True\n"
        "    current_office().request_recycle('test')\n"
    )
    summary = _run_two_uno_suites(monkeypatch, tmp_path, suite_a, _Ctx(), filters=["test_a_uno"])

    assert summary.get("total_passed") == 1
    assert summary.get("total_failed", 0) == 0
    assert terminated == [1]


class _FakeRunnerProc:
    def __init__(self, exit_code: int = 134) -> None:
        self._exit_code = exit_code

    def poll(self) -> None:
        return None

    def wait(self, timeout: int | None = None) -> int:
        return self._exit_code


class _FakeDeadableCtx:
    def __init__(self, dead: bool = False) -> None:
        self.dead = dead

    def getServiceManager(self) -> object:
        if self.dead:
            raise RuntimeError("Binary URP bridge already disposed")
        return object()


def _install_fake_recycle(monkeypatch, *, fail: bool = False) -> list[int]:
    bootstrap_calls: list[int] = []

    def _fake_bootstrap() -> object:
        bootstrap_calls.append(1)
        if fail:
            raise RuntimeError("no office")
        return types.SimpleNamespace(getServiceManager=lambda: object())

    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")
    monkeypatch.setattr(tr, "_bootstrap_office", _fake_bootstrap)
    monkeypatch.setattr(tr, "_terminate_bootstrap_soffice", lambda: None)
    monkeypatch.setattr(tr.time, "sleep", lambda _sec: None)
    return bootstrap_calls


@pytest.mark.parametrize("dead_at_start", [False, True])
def test_office_death_before_suite_recycles_and_records_office_failure(
    monkeypatch, tmp_path, capsys, dead_at_start: bool
) -> None:
    """A runner-owned soffice found dead before a suite is recycled, recorded once, and later suites run."""
    bootstrap_calls = _install_fake_recycle(monkeypatch)
    suite_a = (
        "from plugin.testing_runner import native_test, teardown\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
        "@teardown\n"
        "def _td(ctx):\n"
        "    ctx.dead = True\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        _FakeDeadableCtx(dead=dead_at_start),
        proc=_FakeRunnerProc(),
    )

    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=134") == 1
    assert bootstrap_calls == [1]
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "test_b_uno" in names
    office_entries = [entry for entry in summary["suites"] if entry["name"] == "office"]
    assert len(office_entries) == 1
    assert office_entries[0]["failed"] == 1
    expected_suite = "test_a_uno.py" if dead_at_start else "test_b_uno.py"
    assert f"office died before {expected_suite}; office recycled" in office_entries[0]["log"]
    assert summary.get("total_passed") == 2
    assert summary.get("total_failed") == 1


def test_office_death_before_suite_failed_recycle_records_one_office_failure(
    monkeypatch, tmp_path, capsys
) -> None:
    """A pre-suite death whose recycle fails stops the run and records one office failure."""
    bootstrap_calls = _install_fake_recycle(monkeypatch, fail=True)
    suite_a = (
        "from plugin.testing_runner import native_test, teardown\n"
        "@native_test\n"
        "def test_ok(ctx):\n"
        "    pass\n"
        "@teardown\n"
        "def _td(ctx):\n"
        "    ctx.dead = True\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        _FakeDeadableCtx(dead=False),
        proc=_FakeRunnerProc(),
    )

    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=134") == 1
    assert bootstrap_calls == [1]
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "test_b_uno" not in names
    office_entries = [entry for entry in summary["suites"] if entry["name"] == "office"]
    assert len(office_entries) == 1
    assert office_entries[0]["failed"] == 1
    assert (
        "office died before test_b_uno.py; office recycle failed; remaining suites did not run"
        in office_entries[0]["log"]
    )
    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1


def test_office_abort_in_setup_recycles_and_runs_later_suites(monkeypatch, tmp_path, capsys) -> None:
    """A URP bridge abort in @setup requests a recycle, logs skipped tests, and runs later suites."""
    bootstrap_calls = _install_fake_recycle(monkeypatch)
    suite_a = (
        "from plugin.testing_runner import native_test, setup\n"
        "@setup\n"
        "def _setup(ctx):\n"
        "    ctx.dead = True\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
        "@native_test\n"
        "def test_never(ctx):\n"
        "    pass\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        _FakeDeadableCtx(dead=False),
        proc=_FakeRunnerProc(),
    )

    err = capsys.readouterr().err
    assert err.count("OFFICE EXIT soffice_exit=134") == 1
    assert bootstrap_calls == [1]
    names = [entry["name"] for entry in summary["suites"]]
    assert "test_b_uno" in names
    assert "office" not in names
    assert summary.get("total_passed") == 1
    assert summary.get("total_failed") == 1
    suite_a_entry = next(entry for entry in summary["suites"] if entry["name"] == "test_a_uno")
    assert "NOT RUN after office abort: test_never" in suite_a_entry["log"]


def test_office_abort_in_setup_without_runner_office_stops_the_run(monkeypatch, tmp_path, capsys) -> None:
    """A URP bridge abort in @setup on a menu run (soffice_proc=None) marks URP dead and stops the run ([4353])."""
    bootstrap_calls = _install_fake_recycle(monkeypatch)
    suite_a = (
        "from plugin.testing_runner import native_test, setup\n"
        "@setup\n"
        "def _setup(ctx):\n"
        "    ctx.dead = True\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
        "@native_test\n"
        "def test_never(ctx):\n"
        "    pass\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        _FakeDeadableCtx(dead=False),
    )

    err = capsys.readouterr().err
    assert "ABORT: URP bridge disposed at test_a_uno setup:" in err
    assert bootstrap_calls == []
    assert tr.current_office().urp_bridge_dead is True
    names = [entry["name"] for entry in summary["suites"]]
    assert names == ["test_a_uno"]
    assert summary.get("total_passed") == 0
    assert summary.get("total_failed") == 1
    suite_a_entry = summary["suites"][0]
    assert "NOT RUN after office abort: test_never" in suite_a_entry["log"]


def test_run_all_tests_uses_recycled_ctx_after_mid_suite_timeout(monkeypatch, tmp_path) -> None:
    """After a mid-suite timeout recycle, the next suite must run on the new office context."""
    office = tr.current_office()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.2)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")

    class _Ctx:
        def __init__(self, *, recycled: bool = False) -> None:
            self.dead = False
            self.recycled = recycled
            self.killed = False

        def getServiceManager(self) -> object:
            if self.dead:
                raise RuntimeError("Binary URP bridge already disposed")
            return object()

    start_ctx = _Ctx()
    new_ctx = _Ctx(recycled=True)

    def fake_kill(_proc: object) -> None:
        start_ctx.killed = True

    monkeypatch.setattr(tr, "kill_process_tree", fake_kill)

    def fake_recycle(_old_ctx: object, _reason: str) -> tuple[object, None]:
        start_ctx.dead = True
        office.soffice_proc = _FakeRunnerProc()
        return new_ctx, None

    monkeypatch.setattr(tr, "_recycle_harness_office", fake_recycle)

    suite_a = (
        "import time\n"
        "from plugin.testing_runner import native_test\n"
        "@native_test\n"
        "def test_hangs(ctx):\n"
        "    deadline = time.monotonic() + 3\n"
        "    while not ctx.killed:\n"
        "        if time.monotonic() > deadline:\n"
        "            raise AssertionError('watchdog did not kill')\n"
        "        time.sleep(0.01)\n"
        "    raise RuntimeError('Binary URP bridge disposed during call')\n"
        "@native_test\n"
        "def test_after(ctx):\n"
        "    assert ctx.recycled\n"
    )
    suite_b = (
        "from plugin.testing_runner import native_test\n"
        "@native_test\n"
        "def test_b_ok(ctx):\n"
        "    assert ctx.recycled\n"
    )
    summary = _run_two_uno_suites(
        monkeypatch,
        tmp_path,
        suite_a,
        start_ctx,
        proc=_FakeRunnerProc(),
        suite_b_body=suite_b,
    )

    names = [entry["name"] for entry in summary["suites"]]
    assert "test_a_uno" in names
    assert "test_b_uno" in names
    assert "office" not in names
    suite_b_entry = next(entry for entry in summary["suites"] if entry["name"] == "test_b_uno")
    assert suite_b_entry.get("failed", 0) == 0
    assert summary.get("total_passed") == 2
    assert summary.get("total_failed") == 1
