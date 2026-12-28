# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the pure real-sidebar click checks and deterministic planner."""

from __future__ import annotations

import copy
from typing import Any

from plugin.framework.client.shim_helpers import snapshot_text
from tests.chatbot.sidebar_click_checks import (
    STOP_BANNER,
    calc_cell_for_edit,
    check_session,
    extract_question_and_round,
    plan_reply,
    plan_session,
)


def _good_record() -> dict[str, Any]:
    """A clean two-window session with multi-round tool calls that passes all six checks."""
    return {
        "seed": 42,
        "active_docs": ["W", "C"],
        "actions": [
            {"kind": "ask", "doc": "W", "question": "Q-W1", "t": 0.1},
            {"kind": "ask", "doc": "C", "question": "Q-C1", "t": 0.3},
            {"kind": "ask", "doc": "W", "question": "Q-W2", "t": 2.5},
        ],
        "requests": [
            {
                "doc": "W",
                "question": "Q-W1",
                "round": 0,
                "t_received": 0.15,
                "t_done": 0.45,
                "messages": [
                    {"role": "system", "content": "Writer system prompt"},
                    {"role": "user", "content": "Q-W1\n\n" + snapshot_text("Session start.")},
                ],
                "planned_pieces": ["tW1.0.0", "tW1.0.1"],
                "tool_calls": [
                    {
                        "name": "apply_content",
                        "edit_id": "E-W1-0-0",
                        "cell": None,
                        "complete": True,
                        "t_complete": 0.45,
                    },
                    {
                        "name": "get_tree",
                        "edit_id": None,
                        "cell": None,
                        "complete": True,
                        "t_complete": 0.45,
                    },
                ],
                "broke_off": False,
            },
            {
                "doc": "W",
                "question": "Q-W1",
                "round": 1,
                "t_received": 0.60,
                "t_done": 0.90,
                "messages": [
                    {"role": "system", "content": "Writer system prompt"},
                    {"role": "user", "content": "Q-W1"},
                    {
                        "role": "assistant",
                        "content": "tW1.0.0 tW1.0.1 ",
                        "tool_calls": [
                            {"id": "call_w1_0", "function": {"name": "apply_content", "arguments": '{"content":["<p>E-W1-0-0</p>"]}'}},
                            {"id": "call_w1_1", "function": {"name": "get_tree", "arguments": "{}"}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_w1_0", "content": '{"status":"ok"}'},
                    {"role": "tool", "tool_call_id": "call_w1_1", "content": '{"tree":[]}'},
                ],
                "planned_pieces": ["tW1.1.0"],
                "tool_calls": [],
                "broke_off": False,
            },
            {
                "doc": "C",
                "question": "Q-C1",
                "round": 0,
                "t_received": 0.35,
                "t_done": 0.65,
                "messages": [
                    {"role": "system", "content": "Calc system prompt"},
                    {"role": "user", "content": "Q-C1"},
                ],
                "planned_pieces": ["tC1.0.0"],
                "tool_calls": [
                    {
                        "name": "write_range",
                        "edit_id": "E-C1-0-0",
                        "cell": "A1",
                        "complete": True,
                        "t_complete": 0.65,
                    }
                ],
                "broke_off": False,
            },
            {
                "doc": "C",
                "question": "Q-C1",
                "round": 1,
                "t_received": 0.80,
                "t_done": 1.00,
                "messages": [
                    {"role": "system", "content": "Calc system prompt"},
                    {"role": "user", "content": "Q-C1"},
                    {
                        "role": "assistant",
                        "content": "tC1.0.0 ",
                        "tool_calls": [
                            {"id": "call_c1_0", "function": {"name": "write_range", "arguments": '{"range":["A1"],"values":[["E-C1-0-0"]]}'}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_c1_0", "content": '{"status":"ok"}'},
                ],
                "planned_pieces": ["tC1.1.0", "tC1.1.1"],
                "tool_calls": [],
                "broke_off": False,
            },
            {
                "doc": "W",
                "question": "Q-W2",
                "round": 0,
                "t_received": 2.55,
                "t_done": 2.80,
                "messages": [
                    {"role": "system", "content": "Writer system prompt"},
                    {"role": "user", "content": "Q-W1"},
                    {"role": "assistant", "content": "tW1.0.0 tW1.0.1 tW1.1.0"},
                    {"role": "user", "content": "Q-W2"},
                ],
                "planned_pieces": ["tW2.0.0", "tW2.0.1"],
                "tool_calls": [],
                "broke_off": False,
            },
        ],
        "final_state": {
            "W": {
                "at_rest": True,
                "rest_wait_s": 0.4,
                "stop_enabled": False,
                "send_label": "Record",
                "stored_rows": [
                    {"role": "system", "content": "Writer system prompt"},
                    {"role": "user", "content": "Q-W1"},
                    {"role": "assistant", "content": "tW1.0.0 tW1.0.1 "},
                    {"role": "assistant", "content": "tW1.1.0 "},
                    {"role": "user", "content": "Q-W2"},
                    {"role": "assistant", "content": "tW2.0.0 tW2.0.1 "},
                ],
                "shown_text": "Welcome\nYou: Q-W1\nAssistant: tW1.0.0 tW1.0.1 tW1.1.0\nYou: Q-W2\nAssistant: tW2.0.0 tW2.0.1",
                "doc_text": "Session start.\nE-W1-0-0",
                "closed": False,
            },
            "C": {
                "at_rest": True,
                "rest_wait_s": 0.2,
                "stop_enabled": False,
                "send_label": "Send",
                "stored_rows": [
                    {"role": "system", "content": "Calc system prompt"},
                    {"role": "user", "content": "Q-C1"},
                    {"role": "assistant", "content": "tC1.0.0 "},
                    {"role": "assistant", "content": "tC1.1.0 tC1.1.1 "},
                ],
                "shown_text": "Welcome\nYou: Q-C1\nAssistant: tC1.0.0 tC1.1.0 tC1.1.1",
                "doc_text": "E-C1-0-0",
                "closed": False,
            },
        },
    }


def test_good_record_passes_all_checks() -> None:
    assert check_session(_good_record()) == []


def test_check1_detects_hung_chat_and_bad_buttons() -> None:
    rec = _good_record()
    rec["final_state"]["W"]["at_rest"] = False
    rec["final_state"]["W"]["stop_enabled"] = True
    rec["final_state"]["C"]["send_label"] = "Stop Rec"
    problems = check_session(rec)
    assert any("check1(W)" in p and "come to rest" in p for p in problems)
    assert any("check1(W)" in p and "not grey" in p for p in problems)
    assert any("check1(C)" in p and "Stop Rec" in p for p in problems)


def test_check2_detects_missing_or_reordered_stored_and_shown() -> None:
    rec = _good_record()
    rec["final_state"]["W"]["stored_rows"] = [
        {"role": "system", "content": "Writer system prompt"},
        {"role": "user", "content": "Q-W1"},
        {"role": "user", "content": "Q-W1"},
        {"role": "assistant", "content": "tW1.0.1 tW1.0.0 tW1.1.0"},
        {"role": "user", "content": "Q-W2"},
    ]
    rec["final_state"]["C"]["shown_text"] = "You: Q-C1\nAssistant: tC1.1.0 tC1.0.0 tC1.1.1"
    problems = check_session(rec)
    assert any("check2(W)" in p and "stored 2 times" in p for p in problems)
    assert any("check2(W)" in p and "no stored answer row" in p for p in problems)
    assert any("check2(C)" in p and "shown tokens" in p for p in problems)


def test_check2_allows_prefix_after_stop_or_breakoff_and_rejects_non_prefix() -> None:
    rec = _good_record()
    rec["actions"].append(
        {"kind": "stop", "doc": "C", "t": 0.9, "stop_enabled_before": True, "question": "Q-C1"}
    )
    rec["final_state"]["C"]["stored_rows"] = [
        {"role": "system", "content": "Calc system prompt"},
        {"role": "user", "content": "Q-C1"},
        {"role": "assistant", "content": "tC1.0.0 "},
        {"role": "assistant", "content": f"\n{STOP_BANNER}\n"},
    ]
    rec["final_state"]["C"]["shown_text"] = f"You: Q-C1\nAssistant: tC1.0.0\n{STOP_BANNER}"
    assert check_session(rec) == []

    # Skipping the first piece is not a prefix, even after Stop.
    bad = copy.deepcopy(rec)
    bad["final_state"]["C"]["shown_text"] = f"You: Q-C1\nAssistant: tC1.1.0\n{STOP_BANNER}"
    problems = check_session(bad)
    assert any("check2(C)" in p and "not a prefix" in p for p in problems)

    # Reply that broke off also allows a prefix.
    broke = _good_record()
    broke["requests"][3]["broke_off"] = True
    broke["final_state"]["C"]["stored_rows"] = [
        {"role": "system", "content": "Calc system prompt"},
        {"role": "user", "content": "Q-C1"},
        {"role": "assistant", "content": "tC1.0.0 tC1.1.0 [API error: EOF]"},
    ]
    broke["final_state"]["C"]["shown_text"] = "You: Q-C1\nAssistant: tC1.0.0 tC1.1.0 [API error: EOF]"
    assert check_session(broke) == []


def test_check3_detects_duplicate_missing_incomplete_and_post_stop_edits_or_requests() -> None:
    # Duplicate edit in Writer doc.
    dup = _good_record()
    dup["final_state"]["W"]["doc_text"] = "Session start.\nE-W1-0-0\nE-W1-0-0"
    assert any("check3(W)" in p and "2 times" in p for p in check_session(dup))

    # Missing completed edit in Calc doc.
    missing = _good_record()
    missing["final_state"]["C"]["doc_text"] = ""
    assert any("check3(C)" in p and "missing" in p for p in check_session(missing))

    # Incomplete tool-call edit landed.
    incomp = _good_record()
    incomp["requests"][0]["tool_calls"][0]["complete"] = False
    assert any("check3(W)" in p and "incomplete" in p for p in check_session(incomp))

    # Request sent more than 0.5 s after effective Stop, and edit completed after Stop + 0.5 s.
    post_stop = _good_record()
    post_stop["actions"].insert(
        1, {"kind": "stop", "doc": "W", "t": 0.2, "stop_enabled_before": True, "question": "Q-W1"}
    )
    post_stop["requests"][0]["tool_calls"][0]["t_complete"] = 0.85  # > 0.2 + 0.5
    post_stop["requests"][1]["t_received"] = 0.90  # > 0.2 + 0.5
    problems = check_session(post_stop)
    assert any("check3(W)" in p and "sent at 0.900s after Stop" in p for p in problems)
    assert any("check3(W)" in p and "landed after Stop" in p for p in problems)


def test_check3_allows_edit_within_half_second_grace_after_stop() -> None:
    rec = _good_record()
    rec["actions"].insert(
        1, {"kind": "stop", "doc": "W", "t": 0.20, "stop_enabled_before": True, "question": "Q-W1"}
    )
    # Round 0 edit finished at 0.45 s (within 0.20 + 0.50 s grace); round 1 sent at 0.60 s (within grace).
    assert check_session(rec) == []


def test_check4_detects_cross_doc_leaks() -> None:
    # Calc word in Writer document.
    leak_doc = _good_record()
    leak_doc["final_state"]["W"]["doc_text"] += "\nE-C1-0-0"
    assert any("check4(W)" in p and "document contains C" in p for p in check_session(leak_doc))

    # Writer word in Calc shown chat.
    leak_chat = _good_record()
    leak_chat["final_state"]["C"]["shown_text"] += " tW1.0.0"
    assert any("check4(C)" in p and "shown chat contains W" in p for p in check_session(leak_chat))

    # Writer word in Calc request messages.
    leak_req = _good_record()
    leak_req["requests"][2]["messages"][1]["content"] = "Q-C1 leaked Q-W1"
    assert any("check4(C)" in p and "request #2 contains W" in p for p in check_session(leak_req))


def test_check5_detects_missing_tool_result_and_duplicate_question_in_request() -> None:
    missing_res = _good_record()
    # Drop the second tool result from W round 1.
    missing_res["requests"][1]["messages"].pop()
    assert any("check5(W)" in p and "call_w1_1" in p for p in check_session(missing_res))

    dup_q = _good_record()
    dup_q["requests"][4]["messages"].append({"role": "user", "content": "Q-W1"})
    assert any("check5(W)" in p and "Q-W1 2 times" in p for p in check_session(dup_q))


def test_check6_detects_stopped_banner_without_stop_and_handles_grey_stop() -> None:
    spurious = _good_record()
    spurious["final_state"]["W"]["shown_text"] += f"\n{STOP_BANNER}"
    assert any("check6(W)" in p for p in check_session(spurious))

    spurious_db = _good_record()
    spurious_db["final_state"]["C"]["stored_rows"].append({"role": "assistant", "content": STOP_BANNER})
    assert any("check6(C)" in p for p in check_session(spurious_db))

    # Grey Stop: passes both without [Stopped by user] (full reply) and with it (prefix).
    grey_full = _good_record()
    grey_full["actions"].append(
        {"kind": "stop", "doc": "C", "t": 1.2, "stop_enabled_before": False, "question": "Q-C1"}
    )
    assert check_session(grey_full) == []

    grey_stopped = copy.deepcopy(grey_full)
    grey_stopped["final_state"]["C"]["shown_text"] = f"You: Q-C1\nAssistant: tC1.0.0\n{STOP_BANNER}"
    grey_stopped["final_state"]["C"]["stored_rows"] = [
        {"role": "system", "content": "Calc system prompt"},
        {"role": "user", "content": "Q-C1"},
        {"role": "assistant", "content": "tC1.0.0 "},
        {"role": "assistant", "content": STOP_BANNER},
    ]
    assert check_session(grey_stopped) == []


def test_clear_and_closed_calc_handled_cleanly() -> None:
    cleared = _good_record()
    cleared["actions"].append({"kind": "clear", "doc": "C", "t": 1.5})
    cleared["final_state"]["C"]["stored_rows"] = [{"role": "system", "content": "Calc system prompt"}]
    cleared["final_state"]["C"]["shown_text"] = "Welcome"
    assert check_session(cleared) == []

    # Cleared question still present in shown text is caught by Check 2.
    bad_clear = copy.deepcopy(cleared)
    bad_clear["final_state"]["C"]["shown_text"] = "Welcome\nYou: Q-C1\nAssistant: tC1.0.0"
    assert any("check2(C)" in p and "cleared question Q-C1" in p for p in check_session(bad_clear))

    # Late assistant row stored after Clear with no preceding user row is caught by Check 2.
    orphan_after_clear = copy.deepcopy(cleared)
    orphan_after_clear["final_state"]["C"]["stored_rows"] = [
        {"role": "system", "content": "Calc system prompt"},
        {"role": "assistant", "content": "tC1.0.0 tC1.1.0 "},
    ]
    problems = check_session(orphan_after_clear)
    assert any("check2(C)" in p and "orphan stored assistant row" in p for p in problems)
    assert any("check2(C)" in p and "cleared question Q-C1" in p for p in problems)

    # Closed Calc replaced with a fresh blank Calc passes.
    closed_calc = _good_record()
    closed_calc["actions"].append({"kind": "close_calc", "doc": "C", "t": 1.2})
    closed_calc["final_state"]["C"] = {
        "at_rest": True,
        "rest_wait_s": 0.1,
        "stop_enabled": False,
        "send_label": "Record",
        "stored_rows": [{"role": "system", "content": "Calc system prompt"}],
        "shown_text": "Welcome",
        "doc_text": "",
        "closed": True,
    }
    assert check_session(closed_calc) == []

    for field, leaked_value in (
        ("stored_rows", [{"role": "system", "content": "Calc system prompt"}, {"role": "user", "content": "Q-C1"}]),
        ("shown_text", "You: Q-C1"),
        ("doc_text", "E-C1-0-0"),
    ):
        leaked = copy.deepcopy(closed_calc)
        leaked["final_state"]["C"][field] = leaked_value
        problems = check_session(leaked)
        assert any(
            "check4(C)" in p and "replacement holds word(s) of the closed document" in p
            for p in problems
        ), f"expected check4(C) closed-doc leak for {field}, got {problems}"


def test_check2_detects_question_that_never_reached_model() -> None:
    rec = _good_record()
    rec["actions"][0]["sent"] = False
    problems = check_session(rec)
    assert any("check2(W)" in p and "Q-W1 never reached the model" in p for p in problems)


def test_check3_detects_late_request_after_stop_even_after_next_ask() -> None:
    rec = _good_record()
    rec["actions"].insert(
        1, {"kind": "stop", "doc": "W", "t": 1.0, "stop_enabled_before": True, "question": "Q-W1"}
    )
    # Q-W2 is asked at 2.5 s; a late Q-W1 round-2 request arrives at 9.0 s (past Q-W2's ask time).
    rec["requests"].append(
        {
            "doc": "W",
            "question": "Q-W1",
            "round": 2,
            "t_received": 9.0,
            "t_done": 9.2,
            "messages": [
                {"role": "system", "content": "Writer system prompt"},
                {"role": "user", "content": "Q-W1"},
            ],
            "planned_pieces": [],
            "tool_calls": [],
            "broke_off": False,
        }
    )
    problems = check_session(rec)
    assert any("check3(W)" in p and "Q-W1 round 2" in p and "9.000s" in p for p in problems)


def test_snapshot_header_is_stripped_for_question_extraction_and_check5() -> None:
    tail = snapshot_text("Session start.\nnote mentioning Q-W1 and Q-W9 in doc")
    q, r = extract_question_and_round(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Q-W3"},
                    {"type": "text", "text": "\n\n" + tail},
                ],
            },
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ]
    )
    assert (q, r) == ("Q-W3", 1)

    rec = _good_record()
    rec["requests"][0]["messages"][1]["content"] = "Q-W1\n\n" + snapshot_text("Body repeating Q-W1")
    assert check_session(rec) == []


def test_planner_is_deterministic_and_within_bounds() -> None:
    assert plan_session(12345) == plan_session(12345)
    assert plan_reply(12345, "Q-W2", 0) == plan_reply(12345, "Q-W2", 0)
    assert calc_cell_for_edit(1, 0, 0) != calc_cell_for_edit(1, 0, 1)
    assert calc_cell_for_edit(1, 1, 0) != calc_cell_for_edit(2, 0, 0)

    q, r = extract_question_and_round(
        [
            {"role": "user", "content": "Q-W3\n\n" + snapshot_text("body")},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ]
    )
    assert (q, r) == ("Q-W3", 1)

    for seed in range(50):
        rep = plan_reply(seed, "Q-C2", 0)
        assert 0 <= len(rep["content_pieces"]) <= 25
        assert all(0.0 <= gap <= 0.090 for _piece, gap in rep["content_pieces"])
        assert len(rep["tool_calls"]) <= 3
