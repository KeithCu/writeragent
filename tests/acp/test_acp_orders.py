# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of ACP agent backends on the chat sidebar.

A pretend person sends, stops, clears, and answers permission boxes while
the real ACP connection talks to a pretend CLI on the cooperative scheduler.
"""

from __future__ import annotations

import types
from unittest.mock import patch

import pytest

from plugin.acp.acp_backend import ACPBackend
from plugin.acp.acp_connection import ACPConnection
from plugin.chatbot.send_handlers import SendHandlersMixin
from tests.harness.acp_sim import PretendAgent, PromptRecord, run_acp_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders
from tests.harness.thread_scheduler import Scheduler, random_chooser

# 60 orders of each scenario pass; the file stays under 25 s at this count.
_DEFAULT_ORDERS = 10


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_acp_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/acp/test_acp_orders.py::test_{scenario}_orders",
    )


def test_calm_orders() -> None:
    _run_scenario("calm", _DEFAULT_ORDERS, respect_env=True)


def test_faults_orders() -> None:
    _run_scenario("faults", _DEFAULT_ORDERS, respect_env=True)


def test_killed_orders() -> None:
    _run_scenario("killed", _DEFAULT_ORDERS, respect_env=True)


def test_two_orders() -> None:
    _run_scenario("two", _DEFAULT_ORDERS, respect_env=True)


def test_close_orders() -> None:
    _run_scenario("close", _DEFAULT_ORDERS, respect_env=True)


def test_away_orders() -> None:
    _run_scenario("away", _DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for scenario, seed in (("calm", 0), ("calm", 1), ("calm", 7), ("faults", 3)):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_acp_order(r1, scenario)
        t2 = run_acp_order(r2, scenario)
        assert t1 == t2, f"{scenario} seed {seed} traces differ"
        assert r1.events == r2.events, f"{scenario} seed {seed} event logs differ"
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_cancel_wire_skips_session_cancel() -> None:
    with planted(ACPBackend, "_cancel_wire", 'conn.send_notification("session/cancel", {"sessionId": session_id})', "pass"):
        with pytest.raises(OrderFailure, match="session/cancel"):
            _run_scenario("faults", (5, 16))


def test_planted_submit_approval_always_allows() -> None:
    with planted(ACPBackend, "submit_approval", "result=_permission_result(options, approved)", "result=_permission_result(options, True)"):
        with pytest.raises(OrderFailure, match="allowed without a Yes"):
            _run_scenario("calm", (9, 11, 16))


def test_planted_cancel_pending_permissions_sends_nothing() -> None:
    with planted(ACPBackend, "_cancel_pending_permissions", "conn.send_response(request_id, result=cancelled_permission())", "pass"):
        with pytest.raises(OrderFailure, match="got 0 answers"):
            _run_scenario("faults", (1, 2))


def test_planted_cancel_grace_skips_kill() -> None:
    with planted(ACPBackend, "_arm_cancel_grace", "self._kill_turn_if_still_inflight(token, conn)", "pass"):
        with pytest.raises(OrderFailure, match="got a prompt while another one ran"):
            _run_scenario("faults", (40, 53, 16))


def test_planted_ensure_connection_keeps_dead_agent() -> None:
    with planted(ACPBackend, "_ensure_connection", "if existing is not None and existing.is_healthy and self._ready:", "if existing is not None and self._ready:"):
        with pytest.raises(OrderFailure, match="missing its answer"):
            _run_scenario("calm", (3, 12))


def test_planted_ensure_session_ignores_address() -> None:
    with planted(
        ACPBackend,
        "_ensure_session",
        "self._session_id and self._session_url == url_key and self._session_mcp_url == effective_mcp",
        "self._session_id and self._session_mcp_url == effective_mcp",
    ):
        with pytest.raises(OrderFailure, match="address"):
            _run_scenario("calm", (0, 5))


def test_planted_ensure_session_ignores_mcp() -> None:
    with planted(
        ACPBackend,
        "_ensure_session",
        "self._session_id and self._session_url == url_key and self._session_mcp_url == effective_mcp",
        "self._session_id and self._session_url == url_key",
    ):
        with pytest.raises(OrderFailure, match="MCP setting"):
            _run_scenario("calm", (6, 8))


def test_planted_retained_backend_skips_shutdown() -> None:
    with planted(SendHandlersMixin, "_retained_agent_backend", 'best_effort(held.shutdown, "ACP shutdown on backend switch")', "pass"):
        with pytest.raises(OrderFailure, match="live agents"):
            _run_scenario("calm", (0, 18))


def test_planted_reader_keeps_long_line_tail() -> None:
    with planted(
        ACPConnection,
        "_reader_loop",
        "                    while True:\n                        chunk = proc.stdout.readline(_STDOUT_LINE_MAX)\n                        if not chunk or b\"\\n\" in chunk:\n                            break\n                    continue",
        "                    continue",
    ):
        with pytest.raises(OrderFailure, match="too long"):
            _run_scenario("faults", (6, 12))


def test_planted_dispatch_skips_unknown_request_answer() -> None:
    with planted(
        ACPBackend,
        "_dispatch_notification",
        'conn.send_response(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})',
        "pass",
    ):
        with pytest.raises(OrderFailure, match="got 0 answers"):
            _run_scenario("faults", (3, 10))


def test_planted_refusal_shown_as_success() -> None:
    with planted(
        ACPBackend,
        "_finish_prompt_result",
        'queue.put((StreamQueueKind.ERROR, format_error_payload(RuntimeError(f"{self.display_name} refused the prompt."))))',
        "queue.put((StreamQueueKind.STREAM_DONE, None))",
    ):
        with pytest.raises(OrderFailure, match="shows no error"):
            _run_scenario("faults", (1, 28))


def test_planted_chunks_stored_twice() -> None:
    with planted(
        ACPBackend,
        "_handle_acp_update",
        '_queue_text_blocks(update.get("content"), queue, StreamQueueKind.CHUNK)',
        '_queue_text_blocks(update.get("content"), queue, StreamQueueKind.CHUNK); _queue_text_blocks(update.get("content"), queue, StreamQueueKind.CHUNK)',
    ):
        with pytest.raises(OrderFailure, match="stored piece"):
            _run_scenario("faults", (0, 3))


def test_planted_result_text_dropped() -> None:
    with planted(ACPBackend, "_finish_prompt_result", 'self._handle_acp_update({"content": content_blocks}, queue)', "pass"):
        with pytest.raises(OrderFailure, match="missing piece"):
            _run_scenario("faults", (5, 16))


def test_planted_yes_becomes_reject() -> None:
    with planted(ACPBackend, "submit_approval", "result=_permission_result(options, approved)", "result=_permission_result(options, False)"):
        with pytest.raises(OrderFailure, match="Yes did not arrive as allow"):
            _run_scenario("calm", (4, 12))


def test_planted_yes_becomes_cancelled() -> None:
    with planted(ACPBackend, "submit_approval", "result=_permission_result(options, approved)", "result=cancelled_permission()"):
        with pytest.raises(OrderFailure, match="Yes did not arrive as allow"):
            _run_scenario("faults", (40, 58))


def test_reply_marks_the_prompt_that_owns_the_request() -> None:
    with Scheduler(random_chooser(0)) as sched:
        world = types.SimpleNamespace(sched=sched, calm=True, note_swallowed=lambda _agent, _msg: None)
        agent = PretendAgent(world, ["hermes"])
        first = PromptRecord(
            agent=agent,
            session_id="s1",
            question="A-q1",
            prompt_text="A-q1",
            backend_id="hermes",
            model="sim-a",
            document_url="",
            mcp_on=False,
            had_manual=True,
            req_id=1,
        )
        second = PromptRecord(
            agent=agent,
            session_id="s1",
            question="A-q2",
            prompt_text="A-q2",
            backend_id="hermes",
            model="sim-a",
            document_url="",
            mcp_on=False,
            had_manual=False,
            req_id=2,
        )
        agent.prompts.extend((first, second))
        agent.current_prompt = second
        agent._reply(1, {"stopReason": "end_turn"})
        assert first.reply_delivered
        assert not second.reply_delivered


def test_delivery_record_matches_parsed_stdout_lines() -> None:
    from plugin.acp.acp_connection import _accept_message

    for seed in range(200):
        with Scheduler(random_chooser(seed)) as sched:
            world = types.SimpleNamespace(sched=sched, calm=True, note_swallowed=lambda _agent, _msg: None)
            agent = PretendAgent(world, ["hermes"])
            claims: dict[int, bool] = {}

            def write(idx: int, agent: PretendAgent = agent, claims: dict[int, bool] = claims) -> None:
                claims[idx] = agent._write_msg({"id": idx})

            for idx in range(4):
                sched.spawn(lambda idx=idx: write(idx))
            sched.run()
            lines = bytes(agent.raw_out).decode("utf-8", errors="replace").split("\n")
            seen = {
                accepted["id"]
                for line in lines
                if (accepted := _accept_message(line.strip())) is not None and "id" in accepted
            }
            for idx, delivered in claims.items():
                assert delivered == (idx in seen), f"seed {seed} message {idx}"


def test_permission_asked_as_agent_exits_after_stop() -> None:
    # The agent asks after Stop and exits in the same instant, so no answer is due.
    _run_scenario("killed", (225,))


def test_handshake_permission_owner_follows_next_prompt() -> None:
    orig = PretendAgent._choose_plans

    def ask_in_handshake(self: PretendAgent) -> None:
        orig(self)
        if self.session_plan == "ok":
            self.session_plan = "permission"
        if self.model_plan == "ok":
            self.model_plan = "permission"

    with patch.object(PretendAgent, "_choose_plans", ask_in_handshake):
        _run_scenario("faults", (27, 59))


def test_planted_model_never_sent() -> None:
    with planted(
        ACPBackend,
        "_select_session_model",
        '        self._request(\n            conn,\n            method,\n            {"sessionId": session_id, **params},\n            _SESSION_NEW_TIMEOUT_SEC,\n        )',
        "        pass",
    ):
        with pytest.raises(OrderFailure, match="used model"):
            _run_scenario("calm", (0, 1))


def test_planted_silence_counted_during_box() -> None:
    with planted(
        ACPConnection,
        "_wait_idle",
        "                if not self.waiting_for_user():\n                    return False",
        "                if True:\n                    return False",
    ):
        with pytest.raises(OrderFailure, match="silence limit ended a turn"):
            _run_scenario("away", (34,))


def test_planted_thought_stored_as_answer() -> None:
    with planted(
        ACPBackend,
        "_handle_acp_update",
        '_queue_text_blocks(update.get("content"), queue, StreamQueueKind.THINKING)',
        '_queue_text_blocks(update.get("content"), queue, StreamQueueKind.CHUNK)',
    ):
        with pytest.raises(OrderFailure, match="thinking text"):
            _run_scenario("faults", (1, 8))


def test_planted_permission_box_never_shown() -> None:
    with planted(ACPBackend, "_queue_permission_request", "reply_cancelled = self._user_stopped()", "reply_cancelled = True"):
        with pytest.raises(OrderFailure, match="never saw a box"):
            _run_scenario("calm", (1, 4))


def test_stop_during_acp_approval_records_stop() -> None:
    _run_scenario("away", (787095725,))
    _run_scenario("close", (787103529,))


def test_click_stop_distinguishes_acp_approval_from_change_button() -> None:
    from plugin.chatbot.send_state import ButtonAction
    from tests.harness.chat_sim import _click_stop

    def _make_chat(stop_action: ButtonAction) -> tuple[types.SimpleNamespace, types.SimpleNamespace, list[str]]:
        calls: list[str] = []
        send = types.SimpleNamespace(stopped_at=None, stopped_seq=None)
        seq = {"n": 0}

        def next_seq() -> int:
            seq["n"] += 1
            return seq["n"]

        world = types.SimpleNamespace(
            sched=types.SimpleNamespace(now=1.5),
            next_seq=next_seq,
            events=[],
            clicks=[],
            record=lambda _msg: None,
        )
        listener = types.SimpleNamespace(
            _approval_event=object(),
            _stop_button_action=stop_action,
        )
        stop_listener = types.SimpleNamespace(on_action_performed=lambda _e: calls.append("stop"))
        chat = types.SimpleNamespace(
            closed=False,
            letter="A",
            listener=listener,
            stop_listener=stop_listener,
            current_send=send,
            active_selection=None,
            world=world,
            idle=lambda: False,
        )
        return chat, send, calls

    acp_chat, acp_send, acp_calls = _make_chat(ButtonAction.IGNORE)
    _click_stop(acp_chat)  # type: ignore[arg-type]
    assert acp_send.stopped_at == 1.5
    assert acp_send.stopped_seq == 1
    assert acp_calls == ["stop"]

    web_chat, web_send, web_calls = _make_chat(ButtonAction.CHANGE)
    _click_stop(web_chat)  # type: ignore[arg-type]
    assert web_send.stopped_at is None
    assert web_send.stopped_seq is None
    assert web_calls == ["stop"]


def test_clear_race_seeds() -> None:
    _run_scenario("away", (787098686,))
    _run_scenario("calm", (787096384,))


def test_fs_request_finished_as_agent_exits_after_stop() -> None:
    _run_scenario("away", (787096759,))


def test_check_acp_world_fs_request_dead_before_reply_rule() -> None:
    from tests.harness import acp_sim

    def check(alive: bool, deaths: list[tuple[float, int]], asked_at: float) -> None:
        acp_world = types.SimpleNamespace(
            violations=[],
            scenario="away",
            chat_world=types.SimpleNamespace(sends=[], chats={}),
            prompts=[],
            boxes=[],
            permissions={},
            agents=[],
            session_news=[],
            client_answers={},
            deaths=deaths,
            clears=[],
            forgets=[],
            prompt_begin_seq={},
            live_agents=lambda: [],
            diagnostics=lambda: "",
            sched=types.SimpleNamespace(now=9.0),
            fs_requests=[
                acp_sim.FsRequest(
                    pid=7,
                    req_id=1003,
                    agent=types.SimpleNamespace(alive=alive),  # type: ignore[arg-type]
                    prompt=None,
                    asked_at=asked_at,
                )
            ],
        )
        with patch.object(acp_sim, "check_quiet_world", lambda *_a: None):
            acp_sim.check_acp_world(acp_world)  # type: ignore[arg-type]

    # Dead as the request finished arriving: no answer is due.
    check(False, [(4.0, 7)], 4.0)

    # Dead strictly after arrival without mid-wait kill: still must answer.
    with pytest.raises(AssertionError, match="request 1003 got 0 answers"):
        check(False, [(4.0, 7)], 3.0)

    # Still alive: still must answer.
    with pytest.raises(AssertionError, match="request 1003 got 0 answers"):
        check(True, [], 4.0)


def test_planted_clear_skips_forget_session() -> None:
    from plugin.chatbot.panel import ClearButtonListener

    with planted(ClearButtonListener, "on_action_performed", "sl._acp_backend.forget_session()", "pass"):
        with pytest.raises(OrderFailure, match="reused session .* after a Clear change"):
            _run_scenario("calm", (19, 29))
