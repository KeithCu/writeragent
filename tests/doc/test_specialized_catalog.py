from __future__ import annotations

import json
from typing import Any

import pytest

from plugin.doc.peer_message import PEER_RESULT_TOOL_NAME, PEER_WORK_TOOL_NAME
from plugin.doc.specialized_catalog import (
    FINISH_TOOL_NAME,
    NO_EDIT_TOOL_NOTE,
    InnerToolCall,
    apply_inner_outcome,
    normalize_inner_result,
    partition_tool_errors,
    start_inner_payload,
)
from plugin.framework.constants import READ_DELEGATE_TOOL_NAME


def test_partition_tool_errors_same_tool_later_ok_is_recovered() -> None:
    err_x = {"status": "error", "message": "x failed"}
    ok_x = {"status": "ok"}
    ok_y = {"status": "ok"}
    err_x2 = {"status": "error", "message": "x failed again"}

    # [x err, x ok] -> ([], [calls1[0]])
    calls1 = [
        InnerToolCall("tool_x", err_x, mutating=True),
        InnerToolCall("tool_x", ok_x, mutating=True),
    ]
    unrecovered1, recovered1 = partition_tool_errors(calls1, finished=True)
    assert unrecovered1 == []
    assert recovered1 == [calls1[0]]

    # [x err, y ok] -> ([calls2[0]], [])
    calls2 = [
        InnerToolCall("tool_x", err_x, mutating=True),
        InnerToolCall("tool_y", ok_y, mutating=True),
    ]
    unrecovered2, recovered2 = partition_tool_errors(calls2, finished=True)
    assert unrecovered2 == [calls2[0]]
    assert recovered2 == []

    # [x err, x err] -> ([calls3[0], calls3[1]], [])
    calls3 = [
        InnerToolCall("tool_x", err_x, mutating=True),
        InnerToolCall("tool_x", err_x2, mutating=True),
    ]
    unrecovered3, recovered3 = partition_tool_errors(calls3, finished=True)
    assert unrecovered3 == [calls3[0], calls3[1]]
    assert recovered3 == []


def test_partition_tool_errors_changed_arguments_is_recovered() -> None:
    err = {"status": "error", "message": "Syntax error in python script"}
    ok = {"status": "ok", "result": "24133"}
    # A retry of the same tool with corrected arguments recovers the error.
    calls = [
        InnerToolCall("python_run_script", err, mutating=True),
        InnerToolCall("python_run_script", ok, mutating=True),
    ]
    unrecovered, recovered = partition_tool_errors(calls, finished=True)
    assert unrecovered == []
    assert recovered == [calls[0]]


_PEER_ERR = {"status": "error", "message": "Open the peer sidebar", "code": "PEER_SIDEBAR_NOT_OPEN"}
_READ_OK = {"status": "ok", "result": "Total: 42"}
_FINISH = {"status": "ok", "finished": True, "answer": "Total: 42"}


def test_apply_inner_outcome_peer_error_recovered_by_later_read() -> None:
    calls = [
        InnerToolCall(PEER_WORK_TOOL_NAME, _PEER_ERR, mutating=False),
        InnerToolCall(READ_DELEGATE_TOOL_NAME, _READ_OK, mutating=False),
        InnerToolCall(FINISH_TOOL_NAME, _FINISH, mutating=False),
    ]
    result = apply_inner_outcome(dict(_FINISH), _FINISH, calls, expect_edits=False)
    assert result["status"] == "ok"
    assert result["recovered_tool_errors"] == ["Open the peer sidebar"]
    assert "tool_errors" not in result


@pytest.mark.parametrize(
    "calls",
    [
        pytest.param([(PEER_WORK_TOOL_NAME, _PEER_ERR)], id="no-read"),
        pytest.param([(READ_DELEGATE_TOOL_NAME, _READ_OK), (PEER_WORK_TOOL_NAME, _PEER_ERR)], id="read-before-error"),
        pytest.param(
            [(PEER_WORK_TOOL_NAME, _PEER_ERR), (READ_DELEGATE_TOOL_NAME, {"status": "error", "message": "Open failed"})],
            id="read-failed",
        ),
        pytest.param(
            [(PEER_WORK_TOOL_NAME, _PEER_ERR), (READ_DELEGATE_TOOL_NAME, {"status": "incomplete", "message": "partial"})],
            id="read-incomplete",
        ),
        pytest.param([(PEER_WORK_TOOL_NAME, _PEER_ERR), ("research_list_nearby_files", {"status": "ok"})], id="other-tool"),
    ],
)
def test_apply_inner_outcome_peer_error_without_later_ok_read_is_error(calls: list[tuple[str, dict[str, Any]]]) -> None:
    inner = [InnerToolCall(name, result, mutating=False) for name, result in [*calls, (FINISH_TOOL_NAME, _FINISH)]]
    result = apply_inner_outcome(dict(_FINISH), _FINISH, inner, expect_edits=False)
    assert result["status"] == "error"
    assert result["tool_errors"][0] == {
        "tool": PEER_WORK_TOOL_NAME,
        "message": "Open the peer sidebar",
        "code": "PEER_SIDEBAR_NOT_OPEN",
    }


def test_apply_inner_outcome_peer_error_with_unfinished_run_is_error() -> None:
    # The finish call was rejected, so the run ended in plain text even though *calls* holds an ok finish.
    calls = [
        InnerToolCall(PEER_WORK_TOOL_NAME, _PEER_ERR, mutating=False),
        InnerToolCall(READ_DELEGATE_TOOL_NAME, _READ_OK, mutating=False),
        InnerToolCall(FINISH_TOOL_NAME, _FINISH, mutating=False),
    ]
    text = "Ran out of steps"
    result = apply_inner_outcome({"status": "ok", "result": text}, text, calls, expect_edits=False)
    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"


@pytest.mark.parametrize(("name", "mutating"), [("write_range", True), (PEER_RESULT_TOOL_NAME, False)])
def test_partition_tool_errors_read_does_not_recover_other_tools(name: str, mutating: bool) -> None:
    calls = [
        InnerToolCall(name, {"status": "error", "message": "failed"}, mutating=mutating),
        InnerToolCall(READ_DELEGATE_TOOL_NAME, _READ_OK, mutating=False),
        InnerToolCall(FINISH_TOOL_NAME, _FINISH, mutating=False),
    ]
    assert partition_tool_errors(calls, finished=True) == ([calls[0]], [])


def test_expects_edits_checks_read_only_domains() -> None:
    from plugin.doc.specialized_catalog import expects_edits

    assert expects_edits("structural") is True
    assert expects_edits("document_research") is False
    assert expects_edits("web_research") is False
    assert expects_edits(["footnotes"]) is True
    assert expects_edits(["document_research"]) is False
    assert expects_edits(["document_research", "web_research"]) is False
    assert expects_edits(["document_research", "footnotes"]) is True
    assert expects_edits([]) is False


def test_apply_inner_outcome_finish_only_stays_ok() -> None:
    answer = "No tools needed, task finished directly."
    final_ans = {"status": "ok", "finished": True, "answer": answer}
    calls = [InnerToolCall(FINISH_TOOL_NAME, final_ans, mutating=False)]

    # finish-only on an editing domain -> status "ok", finished true, answer kept, note == NO_EDIT_TOOL_NOTE
    payload_edit = dict(final_ans)
    result_edit = apply_inner_outcome(payload_edit, final_ans, calls, expect_edits=True)
    assert result_edit["status"] == "ok"
    assert result_edit["finished"] is True
    assert result_edit["answer"] == answer
    assert result_edit.get("note") == NO_EDIT_TOOL_NOTE
    assert result_edit["edits"] == {}
    assert json.dumps(result_edit).count(answer) == 1

    # finish-only on a read-only domain (document_research) -> status "ok", no note
    payload_ro = dict(final_ans)
    result_ro = apply_inner_outcome(payload_ro, final_ans, calls, expect_edits=False)
    assert result_ro["status"] == "ok"
    assert result_ro["finished"] is True
    assert result_ro["answer"] == answer
    assert "note" not in result_ro
    assert "edits" not in result_ro
    assert json.dumps(result_ro).count(answer) == 1


def test_apply_inner_outcome_recovered_error_stays_ok() -> None:
    err = {"status": "error", "message": "Syntax error in python script"}
    ok = {"status": "ok", "output": "24133"}
    finish = {"status": "ok", "finished": True, "answer": "The sum is 24133"}
    payload = dict(finish)
    calls = [
        InnerToolCall("python_run_script", err, mutating=True),
        InnerToolCall("python_run_script", ok, mutating=True),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]

    result = apply_inner_outcome(payload, finish, calls, expect_edits=True)
    assert result["status"] == "ok"
    assert result["finished"] is True
    assert result["recovered_tool_errors"] == ["Syntax error in python script"]
    assert result["edits"] == {"python_run_script": 1}
    assert "tool_errors" not in result
    assert "code" not in result


def test_apply_inner_outcome_error_after_edits_reports_edits_and_tool_errors() -> None:
    write_ok = {"status": "ok"}
    chart_err = {"status": "error", "code": "INVALID_RANGE", "message": "Invalid range address"}
    tree_err = {"status": "error", "message": "Tree unavailable"}
    finish = {"status": "ok", "finished": True, "answer": "Partial update"}
    payload = dict(finish)
    calls = [
        InnerToolCall("write_range", write_ok, mutating=True),
        InnerToolCall("write_range", write_ok, mutating=True),
        InnerToolCall("chart_upsert", chart_err, mutating=True),
        InnerToolCall("get_tree", tree_err, mutating=False),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]

    result = apply_inner_outcome(payload, finish, calls, expect_edits=True)
    assert result["status"] == "error"
    assert result["edits"] == {"write_range": 2}
    assert result["tool_errors"] == [
        {"tool": "chart_upsert", "code": "INVALID_RANGE", "message": "Invalid range address"},
        {"tool": "get_tree", "message": "Tree unavailable"},
    ]
    assert result["message"] == "Invalid range address; Tree unavailable"


def test_apply_inner_outcome_unrecovered_error_is_error() -> None:
    chart_err = {"status": "error", "message": "Invalid range address"}
    finish = {"status": "ok", "finished": True, "answer": "Chart created"}
    payload = dict(finish)
    calls = [
        InnerToolCall("chart_upsert", chart_err, mutating=True),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]

    result = apply_inner_outcome(payload, finish, calls, expect_edits=True)
    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    assert result["message"] == "Invalid range address"
    assert result["error"] == "Invalid range address"
    assert result["answer"] == "Chart created"


def test_apply_inner_outcome_read_only_calls_note() -> None:
    finish = {"status": "ok", "finished": True, "answer": "Inspected document"}

    calls_readonly = [
        InnerToolCall("get_tree", {"status": "ok"}, mutating=False),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]
    # expect_edits=True -> note attached
    payload1 = dict(finish)
    res1 = apply_inner_outcome(payload1, finish, calls_readonly, expect_edits=True)
    assert res1["status"] == "ok"
    assert res1.get("note") == NO_EDIT_TOOL_NOTE

    # expect_edits=False -> no note attached
    payload2 = dict(finish)
    res2 = apply_inner_outcome(payload2, finish, calls_readonly, expect_edits=False)
    assert res2["status"] == "ok"
    assert "note" not in res2

    # Mutating tool ran -> no note attached
    calls_mutating = [
        InnerToolCall("image_generate", {"status": "ok"}, mutating=True),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]
    payload3 = dict(finish)
    res3 = apply_inner_outcome(payload3, finish, calls_mutating, expect_edits=True)
    assert res3["status"] == "ok"
    assert "note" not in res3


def test_apply_inner_outcome_mutating_calls_no_note() -> None:
    finish = {"status": "ok", "finished": True, "answer": "Done"}
    payload = dict(finish)
    calls = [
        InnerToolCall("edit_shape", {"status": "ok"}, mutating=True),
        InnerToolCall(FINISH_TOOL_NAME, finish, mutating=False),
    ]
    result = apply_inner_outcome(payload, finish, calls=calls, expect_edits=True)
    assert result["status"] == "ok"
    assert result["finished"] is True
    assert "note" not in result
    assert "code" not in result


def test_apply_inner_outcome_incomplete_without_edits_has_note() -> None:
    final_ans = "Could not finish"
    calls_ro = [InnerToolCall("get_tree", {"status": "ok"}, mutating=False)]
    res_note = apply_inner_outcome({"status": "ok", "result": final_ans}, final_ans, calls_ro, expect_edits=True)
    assert res_note["status"] == "incomplete"
    assert res_note["note"] == NO_EDIT_TOOL_NOTE

    calls_mut = [InnerToolCall("edit_shape", {"status": "ok"}, mutating=True)]
    res_mut = apply_inner_outcome({"status": "ok", "result": final_ans}, final_ans, calls_mut, expect_edits=True)
    assert res_mut["status"] == "incomplete"
    assert res_mut["edits"] == {"edit_shape": 1}
    assert "note" not in res_mut

    res_ro_domain = apply_inner_outcome({"status": "ok", "result": final_ans}, final_ans, calls_ro, expect_edits=False)
    assert res_ro_domain["status"] == "incomplete"
    assert "note" not in res_ro_domain


def test_apply_inner_outcome_error_without_edits_has_note() -> None:
    read_err = {"status": "error", "message": "Bookmark not found"}
    calls = [InnerToolCall("get_tree", read_err, mutating=False)]
    result = apply_inner_outcome({"status": "ok", "result": ""}, "", calls, expect_edits=True)
    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    assert result["note"] == NO_EDIT_TOOL_NOTE


def test_apply_inner_outcome_plain_text_is_incomplete() -> None:
    final_ans = "text"
    payload = {"status": "ok", "result": "text"}
    result = apply_inner_outcome(payload, final_ans, calls=[], expect_edits=True)
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "text"
    assert "result" not in result


def test_apply_inner_outcome_none_final_ans_clears_result() -> None:
    final_ans = None
    payload = {"status": "ok", "result": ""}
    result = apply_inner_outcome(payload, final_ans, calls=[], expect_edits=True)
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == ""
    assert "result" not in result


def test_start_inner_payload_error_is_same_object() -> None:
    err = {"status": "error", "message": "user stopped"}
    result = start_inner_payload(err, ["footnotes"])
    assert result is err
    assert "domains" not in result


def test_start_inner_payload_status_dict_is_copied_with_domains() -> None:
    original = {"status": "ok", "value": 42}
    result = start_inner_payload(original, ["a", "b"])
    assert result is not original
    assert original == {"status": "ok", "value": 42}
    assert result == {"status": "ok", "value": 42, "domains": ["a", "b"]}


def test_start_inner_payload_plain_text() -> None:
    domains = ["footnotes"]
    res1 = start_inner_payload("hi", domains)
    assert res1 == {"status": "ok", "result": "hi", "domains": ["footnotes"]}

    res2 = start_inner_payload(None, domains)
    assert res2 == {"status": "ok", "result": "", "domains": ["footnotes"]}


def test_catalog_entries_narrowed_by_uno_services() -> None:
    import plugin.draw.headers_footers  # noqa: F401
    import plugin.draw.notes  # noqa: F401
    import plugin.draw.transitions  # noqa: F401
    from plugin.doc.specialized_catalog import catalog_entries_from_base
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE

    impress_only = {"headers_footers", "speaker_notes", "slide_transitions", "slide_layouts"}
    draw_domains = {
        e["domain"]
        for e in catalog_entries_from_base(agent_label="Draw", uno_services=frozenset({DRAW_DOCUMENT_SERVICE}))
    }
    assert impress_only.isdisjoint(draw_domains)
    assert "shapes" in draw_domains

    impress_domains = {
        e["domain"]
        for e in catalog_entries_from_base(agent_label="Draw", uno_services=frozenset({IMPRESS_DOCUMENT_SERVICE}))
    }
    assert impress_only <= impress_domains

    assert catalog_entries_from_base(agent_label="Draw", uno_services=frozenset()) == catalog_entries_from_base(
        agent_label="Draw"
    )


def test_live_catalog_hides_domains_that_cannot_run() -> None:
    from unittest.mock import patch

    from plugin.doc.specialized_catalog import catalog_entries_from_base
    from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE

    with (
        patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False),
        patch("plugin.mcp_client.client.configured_servers", return_value=[]),
    ):
        bootstrap = {e["domain"] for e in catalog_entries_from_base(agent_label="Writer")}
        assert {"vision", "mcp"} <= bootstrap

        live_services = {
            e["domain"]
            for e in catalog_entries_from_base(agent_label="Writer", uno_services=frozenset({TEXT_DOCUMENT_SERVICE}))
        }
        assert "vision" not in live_services
        assert "mcp" not in live_services

        live_ctx = {e["domain"] for e in catalog_entries_from_base(agent_label="Writer", ctx=object())}
        assert "vision" not in live_ctx
        assert "mcp" not in live_ctx

    with (
        patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False),
        patch("plugin.mcp_client.client.configured_servers", return_value=[{"name": "claw", "url": "http://localhost"}]),
    ):
        with_server = {
            e["domain"]
            for e in catalog_entries_from_base(agent_label="Writer", uno_services=frozenset({TEXT_DOCUMENT_SERVICE}))
        }
        assert "mcp" in with_server
        assert "vision" not in with_server


def test_chat_tier_domain_skipped_for_mcp_and_discovery() -> None:
    from unittest.mock import patch

    from plugin.doc.specialized_catalog import catalog_entries_from_base, get_specialized_domain_catalog

    with patch("plugin.mcp_client.client.configured_servers", return_value=[{"name": "claw", "url": "http://localhost"}]):
        discovery = {
            e["domain"]
            for e in get_specialized_domain_catalog(agent_label=None, ctx=object(), for_discovery=True)
        }
        assert "mcp" not in discovery
        assert "web_research" not in discovery
        for label in ("Writer", "Calc", "Draw"):
            for_mcp = {
                e["domain"]
                for e in catalog_entries_from_base(agent_label=label, ctx=object(), for_mcp=True)
            }
            assert "mcp" not in for_mcp
            assert "web_research" not in for_mcp
            chat_live = {e["domain"] for e in catalog_entries_from_base(agent_label=label, ctx=object())}
            assert "mcp" in chat_live
            assert "web_research" in chat_live
def test_loop_hint_shapes_states_units_for_every_label() -> None:
    from plugin.doc.specialized_catalog import loop_hint

    expected = loop_hint("shapes", None)
    assert expected != ""
    for label in ("Writer", "Calc", "Draw"):
        assert loop_hint("shapes", label) == expected


def test_every_catalog_domain_has_a_description() -> None:
    from collections import defaultdict

    from plugin.app import get_tools
    from plugin.doc.specialized_catalog import catalog_entries_from_base

    get_tools()
    for label in ("Writer", "Calc", "Draw"):
        entries = catalog_entries_from_base(agent_label=label)
        assert entries
        descs_by_domain: dict[str, list[str]] = defaultdict(list)
        for entry in entries:
            descs_by_domain[entry["domain"]].append(entry["description"].strip())
        for domain, descs in descs_by_domain.items():
            assert any(descs), f"{label} domain {domain!r} has an empty description"


def test_merged_vision_catalog_prefers_writer() -> None:
    from plugin.app import get_tools
    from plugin.doc.specialized_catalog import get_specialized_domain_catalog
    from plugin.writer.specialized_base import ToolWriterVisionBase

    get_tools()
    merged = {e["domain"]: e["description"] for e in get_specialized_domain_catalog(agent_label=None)}
    assert merged["vision"] == ToolWriterVisionBase.specialized_domain_description


def test_indexes_toc_read_rule_reaches_sub_agent_not_catalog() -> None:
    from plugin.doc.find_tools_tool import get_domain_guidance
    from plugin.doc.specialized_catalog import loop_hint
    from plugin.writer.specialized_base import ToolWriterIndexBase

    hint = loop_hint("indexes", "Writer")
    assert hint != ""
    assert get_domain_guidance("indexes", agent_label=None) == hint
    assert ToolWriterIndexBase.specialized_domain_description is not None
    assert hint not in ToolWriterIndexBase.specialized_domain_description


def test_normalize_inner_result_error_reports_edits() -> None:
    calls = [
        InnerToolCall("footnotes_insert", {"status": "ok"}, mutating=True),
        InnerToolCall("footnotes_delete", {"status": "error", "message": "boom"}, mutating=True),
    ]

    editing = normalize_inner_result(
        {"status": "error", "code": "USER_STOPPED", "message": "Stopped."},
        ["footnotes"],
        calls,
    )
    assert editing["status"] == "error"
    assert editing["code"] == "USER_STOPPED"
    assert editing["message"] == "Stopped."
    assert "tool_errors" not in editing
    assert editing["edits"] == {"footnotes_insert": 1}
    assert "note" not in editing

    ro = normalize_inner_result(
        {"status": "error", "code": "USER_STOPPED", "message": "Stopped."},
        ["document_research"],
        [],
    )
    assert ro == {"status": "error", "code": "USER_STOPPED", "message": "Stopped."}
    assert "edits" not in ro
    assert "note" not in ro


def test_record_edits_counts_failed_nested_delegation_that_edited() -> None:
    from plugin.doc.specialized_catalog import apply_inner_outcome, record_edits

    calls = [
        InnerToolCall(
            "delegate_to_subagent",
            {"status": "error", "code": "SPECIALIZED_TOOL_ERROR", "edits": {"python_run_script": 2}},
            mutating=True,
        ),
        InnerToolCall(
            "delegate_to_subagent",
            {"status": "error", "code": "SPECIALIZED_TOOL_ERROR", "edits": {}},
            mutating=True,
        ),
        InnerToolCall(
            "writer_insert_text",
            {"status": "error", "code": "TOOL_EXECUTION_ERROR"},
            mutating=True,
        ),
    ]
    payload: dict[str, object] = {}
    record_edits(payload, calls)
    assert payload["edits"] == {"delegate_to_subagent": 1}
    assert "note" not in payload

    outcome = apply_inner_outcome({}, None, [calls[0]], expect_edits=True)
    assert outcome["status"] == "error"
    assert outcome["edits"] == {"delegate_to_subagent": 1}
    assert outcome["tool_errors"]
