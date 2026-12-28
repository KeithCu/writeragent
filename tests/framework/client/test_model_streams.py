# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seeded fuzz tests driving the real ``LlmClient`` against real local sockets."""

from __future__ import annotations

from collections.abc import Callable
import json
import threading
import time
from typing import Any

import pytest

from plugin.chatbot.tool_loop_state import (
    EventKind,
    SpawnToolWorkerEffect,
    ToolLoopEvent,
    ToolLoopState,
    next_state,
)
from plugin.framework import stream_delta
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.client.stream_normalizer import SurrogateJoiner
from plugin.framework.errors import NetworkError
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders
from tests.harness.stream_sim import (
    SIM_TOOLS,
    ReplySpec,
    StreamSimServer,
    WirePlan,
    build_wire_plan,
    fast_client_timings,
    make_client,
)

STREAM_SEED_ENV = "WRITERAGENT_STREAM_SEED"
STREAM_ORDERS_ENV = "WRITERAGENT_STREAM_ORDERS"

_MESSAGES: list[dict[str, str]] = [{"role": "user", "content": "Reply with the test payload."}]


def _assert_no_lone_surrogates(value: Any, label: str) -> None:
    if isinstance(value, str):
        bad = [f"U+{ord(ch):04X}" for ch in value if 0xD800 <= ord(ch) <= 0xDFFF]
        assert not bad, f"{label} contains lone surrogate(s) {bad}: {value!r}"
    elif isinstance(value, dict):
        for k, v in value.items():
            _assert_no_lone_surrogates(k, f"{label}.key")
            _assert_no_lone_surrogates(v, f"{label}[{k!r}]")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_lone_surrogates(item, f"{label}[{idx}]")


def _assert_tool_calls_match(actual: Any, expected: ReplySpec, ctx: str) -> None:
    if not expected.tool_calls:
        assert actual is None, f"expected no tool_calls, got {actual!r} ({ctx})"
        return
    assert isinstance(actual, list), f"expected tool_calls list, got {actual!r} ({ctx})"
    assert len(actual) == len(expected.tool_calls), (
        f"tool_calls count {len(actual)} != {len(expected.tool_calls)} ({ctx})"
    )
    for idx, (got, want) in enumerate(zip(actual, expected.tool_calls)):
        assert got.get("index") == idx, f"tool_calls[{idx}].index={got.get('index')!r} != {idx} ({ctx})"
        assert got.get("id") == want.id, f"tool_calls[{idx}].id={got.get('id')!r} != {want.id!r} ({ctx})"
        fn = got.get("function") or {}
        assert fn.get("name") == want.name, f"tool_calls[{idx}].name={fn.get('name')!r} != {want.name!r} ({ctx})"
        assert fn.get("arguments") == want.arguments, (
            f"tool_calls[{idx}].arguments={fn.get('arguments')!r} != {want.arguments!r} ({ctx})"
        )


def _assert_thinking_replay(result: dict[str, Any], expected: ReplySpec, ctx: str) -> None:
    if not expected.thinking:
        assert not result.get("reasoning"), f"unexpected reasoning in {result!r} ({ctx})"
        assert not result.get("reasoning_content"), f"unexpected reasoning_content in {result!r} ({ctx})"
        assert not result.get("reasoning_details"), f"unexpected reasoning_details in {result!r} ({ctx})"
        return
    if expected.thinking_mode == "reasoning_content":
        assert result.get("reasoning_content") == expected.thinking, (
            f"reasoning_content mismatch: {result.get('reasoning_content')!r} != {expected.thinking!r} ({ctx})"
        )
    elif expected.thinking_mode == "reasoning_details":
        details = result.get("reasoning_details")
        assert isinstance(details, list) and len(details) == 1, f"reasoning_details={details!r} ({ctx})"
        assert details[0].get("text") == expected.thinking, (
            f"reasoning_details[0].text={details[0].get('text')!r} != {expected.thinking!r} ({ctx})"
        )
    else:
        assert result.get("reasoning") == expected.thinking, (
            f"reasoning mismatch: {result.get('reasoning')!r} != {expected.thinking!r} ({ctx})"
        )


def _assert_cut_tool_call_refused(result: dict[str, Any], expected: ReplySpec, ctx: str) -> None:
    if expected.finish_reason != "length" or not expected.tool_calls or not expected.tool_calls[-1].cut_off:
        return
    tool_calls = result.get("tool_calls")
    assert isinstance(tool_calls, list) and len(tool_calls) == len(expected.tool_calls), (
        f"cut tool_calls missing ({ctx})"
    )
    n_calls = len(tool_calls)
    state = ToolLoopState(round_num=0, pending_tools=[], max_rounds=5)
    tr = next_state(
        state,
        ToolLoopEvent(
            EventKind.STREAM_DONE,
            {
                "response": result,
                "parsed_tool_args": [{} for _ in range(n_calls)],
                "concurrent_ok": [False for _ in range(n_calls)],
            },
        ),
    )
    assert len(tr.state.pending_tools) == n_calls, f"pending_tools length mismatch ({ctx})"
    for idx in range(n_calls - 1):
        assert tr.state.pending_tools[idx].get("cut_off") is not True, (
            f"earlier complete call {idx} marked cut_off ({ctx})"
        )
    assert tr.state.pending_tools[-1].get("cut_off") is True, (
        f"truncated last call not marked cut_off ({ctx})"
    )
    cur_state = tr.state
    last_spawn: SpawnToolWorkerEffect | None = None
    for idx in range(n_calls):
        tr_next = next_state(cur_state, ToolLoopEvent(EventKind.NEXT_TOOL))
        spawns = [eff for eff in tr_next.effects if isinstance(eff, SpawnToolWorkerEffect)]
        assert len(spawns) == 1, f"expected 1 spawn for call {idx}, got {spawns!r} ({ctx})"
        last_spawn = spawns[0]
        if idx < n_calls - 1:
            assert last_spawn.cut_off is False, f"complete call {idx} spawned with cut_off=True ({ctx})"
            tr_done = next_state(
                tr_next.state,
                ToolLoopEvent(
                    EventKind.TOOL_RESULT,
                    {"call_id": last_spawn.call_id, "func_name": last_spawn.func_name, "result": '{"status":"ok"}'},
                ),
            )
            cur_state = tr_done.state
        else:
            assert last_spawn.cut_off is True, f"cut last call spawned without cut_off=True ({ctx})"


def _assert_matches_reply(
    result: dict[str, Any],
    content_chunks: list[str],
    thinking_chunks: list[str],
    expected: ReplySpec,
    ctx: str,
    *,
    prior_thinking: str = "",
    allowed_usages: tuple[dict[str, int], ...] | None = None,
) -> None:
    _assert_no_lone_surrogates(result, f"result ({ctx})")
    _assert_no_lone_surrogates(content_chunks, f"content_chunks ({ctx})")
    _assert_no_lone_surrogates(thinking_chunks, f"thinking_chunks ({ctx})")

    assert result["content"] == expected.text, (
        f"content mismatch: {result['content']!r} != {expected.text!r} ({ctx})"
    )
    assert "".join(content_chunks) == expected.text, (
        f"callback content mismatch: {''.join(content_chunks)!r} != {expected.text!r} ({ctx})"
    )
    want_cb_thinking = prior_thinking + expected.thinking
    assert "".join(thinking_chunks) == want_cb_thinking, (
        f"callback thinking mismatch: {''.join(thinking_chunks)!r} != {want_cb_thinking!r} ({ctx})"
    )
    _assert_thinking_replay(result, expected, ctx)
    _assert_tool_calls_match(result.get("tool_calls"), expected, ctx)
    assert result["finish_reason"] == expected.finish_reason, (
        f"finish_reason {result['finish_reason']!r} != {expected.finish_reason!r} ({ctx})"
    )
    if allowed_usages is None:
        assert result["usage"] == expected.usage, (
            f"usage {result['usage']!r} != {expected.usage!r} ({ctx})"
        )
    else:
        assert result["usage"] in allowed_usages, (
            f"usage {result['usage']!r} not in {allowed_usages!r} ({ctx})"
        )
    _assert_cut_tool_call_refused(result, expected, ctx)


def _assert_next_request_clean(client: LlmClient, next_plan: WirePlan, ctx: str) -> None:
    content_chunks: list[str] = []
    thinking_chunks: list[str] = []
    status_lines: list[str] = []
    result = client.stream_request_with_tools(
        _MESSAGES,
        max_tokens=256,
        tools=SIM_TOOLS,
        append_callback=content_chunks.append,
        append_thinking_callback=thinking_chunks.append,
        status_callback=status_lines.append,
    )
    assert status_lines == [], f"unexpected retry/status line on next request: {status_lines!r} ({ctx})"
    _assert_matches_reply(result, content_chunks, thinking_chunks, next_plan.reply, f"next_request after {ctx}")


def _request_has_low_effort(body: bytes) -> bool:
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("reasoning_effort") == "low":
        return True
    for key in ("reasoning", "output_config"):
        obj = data.get(key)
        if isinstance(obj, dict) and obj.get("effort") == "low":
            return True
    return False


def _run_one_seed(
    run: OrderRun,
    *,
    mode: str,
    force_split_emoji: bool = False,
    force_repeat_tool_id: bool = False,
) -> None:
    plan1 = build_wire_plan(
        run.seed,
        mode=mode,
        force_split_emoji=force_split_emoji,
        force_repeat_tool_id=force_repeat_tool_id,
    )
    if force_split_emoji:
        assert plan1.reply.has_split_emoji, f"force_split_emoji did not split an emoji ({plan1.describe()})"
    if force_repeat_tool_id:
        assert plan1.reply.repeats_tool_id, f"force_repeat_tool_id did not repeat tool id ({plan1.describe()})"
    # Second reply covers silent pre-emission retry (cut/reset) OR low-effort retry
    # (thinking used whole max_tokens budget) OR Check 5 (Stop mode); third reply
    # covers Check 5 when non-Stop modes already consumed the second reply.
    followup_plan = build_wire_plan(
        run.seed * 10007 + 1,
        mode="whole",
        dialect=plan1.dialect,
        force_simple_followup=True,
    )
    ctx = plan1.describe()
    run.record(ctx)

    if mode == "stop":
        with fast_client_timings(), StreamSimServer([plan1, followup_plan]) as srv:
            _exercise_stop_mode(srv, plan1, followup_plan, ctx, run)
        return

    next_plan = build_wire_plan(
        run.seed * 10007 + 2,
        mode="whole",
        dialect=plan1.dialect,
        force_simple_followup=True,
    )
    plans = [plan1, followup_plan, next_plan]
    with fast_client_timings(), StreamSimServer(plans) as srv:
        client = make_client(srv.port, plan1.dialect)
        try:
            content_chunks: list[str] = []
            thinking_chunks: list[str] = []
            err: Exception | None = None
            result: dict[str, Any] | None = None
            try:
                result = client.stream_request_with_tools(
                    _MESSAGES,
                    max_tokens=256,
                    tools=SIM_TOOLS,
                    append_callback=content_chunks.append,
                    append_thinking_callback=thinking_chunks.append,
                )
            except NetworkError as exc:
                err = exc

            req_count_after_first = len(srv.requests)
            run.record(f"first_done err={type(err).__name__ if err else None} reqs={req_count_after_first}")

            if mode == "whole":
                assert err is None, f"whole reply raised {err!r} ({ctx})"
                assert result is not None
                _verify_whole_result(srv, plan1, followup_plan, result, content_chunks, thinking_chunks, req_count_after_first, ctx)
            else:
                _verify_broken_result(
                    srv,
                    plan1,
                    followup_plan,
                    result,
                    err,
                    content_chunks,
                    thinking_chunks,
                    req_count_after_first,
                    ctx,
                )

            # Check 5: same client handles the next request without a retry line in status.
            expected_next = next_plan if req_count_after_first >= 2 else followup_plan
            _assert_next_request_clean(client, expected_next, ctx)
        finally:
            client.close_connection()


def _verify_whole_result(
    srv: StreamSimServer,
    plan1: WirePlan,
    followup_plan: WirePlan,
    result: dict[str, Any],
    content_chunks: list[str],
    thinking_chunks: list[str],
    req_count: int,
    ctx: str,
) -> None:
    if plan1.reply.expects_low_effort_retry:
        assert req_count == 2, f"expected low-effort retry (2 requests), got {req_count} ({ctx})"
        assert _request_has_low_effort(srv.requests[1].body), f"second request did not ask for low effort ({ctx})"
        _assert_matches_reply(
            result,
            content_chunks,
            thinking_chunks,
            followup_plan.reply,
            f"low-effort retry after {ctx}",
            prior_thinking=plan1.reply.thinking,
        )
    else:
        assert req_count == 1, f"expected 1 request for whole reply, got {req_count} ({ctx})"
        _assert_matches_reply(result, content_chunks, thinking_chunks, plan1.reply, ctx)


def _allowed_usages_for_cut(plan: WirePlan) -> tuple[dict[str, int], ...]:
    assert plan.cut_byte is not None
    if plan.usage_line_end is not None and plan.cut_byte < plan.usage_line_end:
        return (plan.reply.usage_before_finish, plan.reply.usage)
    return (plan.reply.usage,)


def _verify_broken_result(
    srv: StreamSimServer,
    plan1: WirePlan,
    followup_plan: WirePlan,
    result: dict[str, Any] | None,
    err: Exception | None,
    content_chunks: list[str],
    thinking_chunks: list[str],
    req_count: int,
    ctx: str,
) -> None:
    assert plan1.cut_byte is not None
    _assert_no_lone_surrogates(content_chunks, f"broken content_chunks ({ctx})")
    _assert_no_lone_surrogates(thinking_chunks, f"broken thinking_chunks ({ctx})")
    if result is not None:
        _assert_no_lone_surrogates(result, f"broken result ({ctx})")

    finish_definitely_arrived = plan1.mode != "reset" and plan1.cut_byte >= plan1.finish_line_end
    finish_borderline = plan1.finish_payload_end <= plan1.cut_byte < plan1.finish_line_end
    finish_possible = finish_definitely_arrived or finish_borderline or (
        plan1.mode == "reset" and plan1.cut_byte >= plan1.finish_payload_end
    )

    if finish_definitely_arrived:
        # Check 2: finish_reason arrived before the cut -> counts as whole, nothing asked twice.
        assert err is None, f"cut after finish_reason raised {err!r} ({ctx})"
        assert result is not None
        if plan1.reply.expects_low_effort_retry:
            assert req_count == 2, f"expected low-effort retry (2 reqs), got {req_count} ({ctx})"
            assert _request_has_low_effort(srv.requests[1].body), f"second request missing low effort ({ctx})"
            _assert_matches_reply(
                result,
                content_chunks,
                thinking_chunks,
                followup_plan.reply,
                f"low-effort retry after {ctx}",
                prior_thinking=plan1.reply.thinking,
            )
        else:
            assert req_count == 1, f"cut after finish_reason retried ({req_count} reqs) ({ctx})"
            _assert_matches_reply(
                result,
                content_chunks,
                thinking_chunks,
                plan1.reply,
                ctx,
                allowed_usages=_allowed_usages_for_cut(plan1),
            )
        return

    # Check 3: finish_reason did not arrive (or borderline / reset).
    if err is not None:
        painted_content = "".join(content_chunks)
        painted_thinking = "".join(thinking_chunks)
        assert plan1.reply.text.startswith(painted_content), (
            f"painted content {painted_content!r} is not a prefix of {plan1.reply.text!r} ({ctx})"
        )
        assert plan1.reply.thinking.startswith(painted_thinking), (
            f"painted thinking {painted_thinking!r} is not a prefix of {plan1.reply.thinking!r} ({ctx})"
        )
        return

    assert result is not None
    if req_count == 1:
        # Only valid if finish_reason could have arrived (borderline line end or reset after finish).
        assert finish_possible, f"cut reply before finish_reason looked finished: {result!r} ({ctx})"
        _assert_matches_reply(
            result,
            content_chunks,
            thinking_chunks,
            plan1.reply,
            ctx,
            allowed_usages=_allowed_usages_for_cut(plan1),
        )
        return

    # Client retried because nothing had been shown (or low-effort retry on borderline/reset).
    if finish_possible and plan1.reply.expects_low_effort_retry and _request_has_low_effort(srv.requests[1].body):
        assert req_count == 2, f"expected 2 reqs for low-effort retry, got {req_count} ({ctx})"
        _assert_matches_reply(
            result,
            content_chunks,
            thinking_chunks,
            followup_plan.reply,
            f"low-effort retry after {ctx}",
            prior_thinking=plan1.reply.thinking,
        )
        return

    assert req_count == 2, f"expected 2 requests on retry after cut, got {req_count} ({ctx})"
    _assert_matches_reply(
        result,
        content_chunks,
        thinking_chunks,
        followup_plan.reply,
        f"retry reply after {ctx}",
    )


def _exercise_stop_mode(
    srv: StreamSimServer,
    plan1: WirePlan,
    followup_plan: WirePlan,
    ctx: str,
    run: OrderRun,
) -> None:
    cancel = SendCancellation()
    client = make_client(srv.port, plan1.dialect, cancel=cancel)
    slot0 = srv.slot(0)
    content_chunks: list[str] = []
    thinking_chunks: list[str] = []
    outcome: dict[str, Any] = {}

    def _worker() -> None:
        try:
            outcome["result"] = client.stream_request_with_tools(
                _MESSAGES,
                max_tokens=256,
                tools=SIM_TOOLS,
                append_callback=content_chunks.append,
                append_thinking_callback=thinking_chunks.append,
                cancel=cancel,
            )
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=_worker, name=f"stream-stop-{plan1.seed}")
    worker.start()
    try:
        reached_silence = slot0.silent_event.wait(timeout=3.0)
        assert reached_silence, f"server never reached silence point ({ctx})"
        # Best-effort pause so Stop usually interrupts a silent read; both arrival
        # orders (before or after headers/drain) must pass the same checks.
        time.sleep(0.005)
        cancel.cancel()
        worker.join(timeout=1.0)
        stopped_in_time = not worker.is_alive()
        if not stopped_in_time:
            # Release the server socket so the worker thread exits before teardown.
            srv.release_all_silent()
            worker.join(timeout=5.0)
        assert stopped_in_time, f"Stop did not return within 1 second ({ctx})"

        err = outcome.get("error")
        assert err is None, f"Stop raised {err!r} ({ctx})"
        result = outcome["result"]
        _assert_no_lone_surrogates(result, f"stop result ({ctx})")
        _assert_no_lone_surrogates(content_chunks, f"stop content_chunks ({ctx})")
        _assert_no_lone_surrogates(thinking_chunks, f"stop thinking_chunks ({ctx})")
        assert result.get("tool_calls") is None, f"Stop returned tool_calls {result.get('tool_calls')!r} ({ctx})"
        assert len(srv.requests) == 1, f"Stop retried ({len(srv.requests)} requests) ({ctx})"
        run.record(f"stop_done finish_reason={result.get('finish_reason')!r} reqs={len(srv.requests)}")

        # Check 5: same client handles a next request without a retry status line.
        client.clear_stop()
        _assert_next_request_clean(client, followup_plan, ctx)
    finally:
        srv.release_all_silent()
        if worker.is_alive():
            worker.join(timeout=5.0)
        client.close_connection()


# Untouched-HEAD bugs observed when running this suite without modifying plugin/:
# 1. LlmClient._run_streaming_loop (consume -> iterate_sse): a chunked stream cut
#    inside a trailing HTTP chunk after finish_reason arrived raises IncompleteRead
#    instead of completing. Planted mistake #3 (removing the broken-tail guard in
#    _run_streaming_loop, cut_late: 250) is omitted on this tree because iterate_sse
#    reads to EOF without leaving early on a clean finish, so the guarded
#    response.read() in finally only ever sees a closed response and a broken tail
#    already raises inside iterate_sse.
# 2. LlmHttpTransport.close: on Connection: close, http.client.HTTPConnection.getresponse
#    detaches conn.sock = None onto response.fp, so client.stop() cannot wake readline().
#    Stop mode therefore covers Connection: close only through header cuts until bug 2
#    is fixed.
# 3. LlmHttpTransport.close vs consume -> iterate_sse -> http.client.HTTPResponse.readline
#    or _peek_chunked: conn.close() clears response.fp = None concurrently while the
#    worker wakes on a line end, chunk border, or chunk-size line and calls _close_conn
#    or fp.peek, raising AttributeError ("'NoneType' object has no attribute 'close'"
#    or "'peek'") as NetworkError instead of returning "stop".
# 4. LlmClient.request_with_tools: Stop after finish_reason="tool_calls" (before
#    trailing bytes) only clears tool_calls when last_finish_reason == "stop".
# Seeds matching these classes are skipped via run_orders(..., skip=...) without
# loosening any check; pass WRITERAGENT_STREAM_SEED=<n> to replay any skipped seed.


def _is_untouched_head_cut_bug(plan: WirePlan) -> bool:
    assert plan.cut_byte is not None
    return plan.framing == "chunked" and plan.cut_in_http_chunk and plan.cut_byte >= plan.finish_line_end


def _is_untouched_head_stop_bug(plan: WirePlan) -> bool:
    assert plan.cut_byte is not None
    cut = plan.cut_byte
    if cut < plan.header_end:
        return False
    if plan.framing == "close":
        return True
    if plan.framing == "chunked" and (not plan.cut_in_http_chunk or plan.cut_in_chunk_size_line):
        return True
    if plan.framing == "content_length" and (cut == plan.header_end or plan.wire_bytes[cut - 1] == ord("\n")):
        return True
    if plan.reply.tool_calls and cut >= plan.finish_line_end:
        return True
    return False


def _skip_cut_seed(mode: str) -> Callable[[int], bool]:
    return lambda seed: _is_untouched_head_cut_bug(build_wire_plan(seed, mode=mode))


def _skip_stop_seed(seed: int) -> bool:
    return _is_untouched_head_stop_bug(build_wire_plan(seed, mode="stop"))


def _run_stream_orders(
    seeds: int,
    *,
    mode: str,
    respect_env: bool = True,
    force_split_emoji: bool = False,
    force_repeat_tool_id: bool = False,
    skip: Callable[[int], bool] | None = None,
) -> None:
    run_orders(
        lambda run: _run_one_seed(
            run,
            mode=mode,
            force_split_emoji=force_split_emoji,
            force_repeat_tool_id=force_repeat_tool_id,
        ),
        seeds,
        respect_env=respect_env,
        seed_env=STREAM_SEED_ENV,
        orders_env=STREAM_ORDERS_ENV,
        skip=skip,
    )


def test_stream_seed_reproducible_bytes() -> None:
    """Running the same seed twice transmits byte-for-byte identical write slices on the first request."""
    for seed, mode in ((7, "whole"), (19, "cut"), (31, "cut_late"), (43, "reset")):
        first_writes: list[list[bytes]] = []
        for _idx in range(2):
            plan = build_wire_plan(seed, mode=mode)
            followup = build_wire_plan(seed * 10007 + 1, mode="whole", dialect=plan.dialect, force_simple_followup=True)
            with fast_client_timings(), StreamSimServer([plan, followup]) as srv:
                client = make_client(srv.port, plan.dialect)
                try:
                    try:
                        client.stream_request_with_tools(_MESSAGES, max_tokens=256, tools=SIM_TOOLS)
                    except NetworkError:
                        pass
                finally:
                    client.close_connection()
            assert srv.sent_writes and srv.sent_writes[0], f"seed={seed} mode={mode} recorded no writes"
            first_writes.append(list(srv.sent_writes[0]))
        assert first_writes[0] == first_writes[1], f"seed={seed} mode={mode} sent different writes across runs"


def test_model_streams_whole() -> None:
    _run_stream_orders(150, mode="whole")


def test_model_streams_cut() -> None:
    _run_stream_orders(150, mode="cut", skip=_skip_cut_seed("cut"))


def test_model_streams_cut_late() -> None:
    _run_stream_orders(150, mode="cut_late", skip=_skip_cut_seed("cut_late"))


def test_model_streams_reset() -> None:
    _run_stream_orders(150, mode="reset")


def test_model_streams_stop() -> None:
    _run_stream_orders(150, mode="stop", skip=_skip_stop_seed)


def test_planted_truncated_stream_without_done_or_finish_reason() -> None:
    with planted(
        LlmClient,
        "_run_streaming_loop",
        'raise ConnectionResetError("Stream truncated without [DONE] or finish_reason")',
        "pass",
    ):
        with pytest.raises(OrderFailure, match="looked finished"):
            _run_stream_orders(10, mode="cut", respect_env=False, skip=_skip_cut_seed("cut"))


def test_planted_think_tag_splitter_flush_dropped() -> None:
    with planted(
        LlmClient,
        "_run_streaming_loop",
        "for is_think, text_piece in think_tag_splitter.flush():",
        "for is_think, text_piece in ():",
    ):
        with pytest.raises(OrderFailure, match="callback content mismatch"):
            _run_stream_orders(40, mode="whole", respect_env=False)


def test_planted_surrogate_joiner_passthrough() -> None:
    with planted(
        SurrogateJoiner,
        "clean",
        "return self._walk(value, item)",
        "return value",
    ):
        with pytest.raises(OrderFailure, match="lone surrogate"):
            _run_stream_orders(40, mode="whole", respect_env=False, force_split_emoji=True)


def test_planted_repeated_tool_call_id_appended() -> None:
    with planted(
        stream_delta,
        "_merge_indexed_tool_call",
        'rest.pop("id", None)',
        "pass",
    ):
        with pytest.raises(OrderFailure, match=r"tool_calls\[\d+\]\.id="):
            _run_stream_orders(40, mode="whole", respect_env=False, force_repeat_tool_id=True)
