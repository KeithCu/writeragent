# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seeded orders that drive the real ``LlmClient`` against a busy local server.

Each order starts a ``ThreadingHTTPServer`` on 127.0.0.1. One to four clients
send one to four named requests. The server picks a fault from
``random.Random(f"{seed}{name}{try}")``: a good answer, 429/503/529/500,
a connection reset, a reply cut in the middle, a 0.4 s delay, or a 3 s stall.
A third of the clients get Stop after 0 to 2 s. After the busy phase the
server answers every request, and two follow-up calls check that a spent
retry gap is cleared.

``WRITERAGENT_BUSY_ORDERS`` raises the order count; ``WRITERAGENT_BUSY_SEED``
replays one seed. A replay is close, not exact: retry jitter is seeded per
client thread, but real sockets still add timing noise.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import random
import socket
import struct
import sys
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.client import http_transport, request_controls
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.client.request_controls import (
    RetryBudget,
    reset_host_pacing_for_tests,
    reset_local_unverified_hosts_for_tests,
)
from plugin.framework.errors import NetworkError, ToolExecutionError
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.order_runs import OrderFailure, OrderRun, planted, resolve_seeds, run_orders

BUSY_SEED_ENV = "WRITERAGENT_BUSY_SEED"
BUSY_ORDERS_ENV = "WRITERAGENT_BUSY_ORDERS"

_DEFAULT_ORDERS = 8
_MAX_PARALLEL_ORDERS = 8
_RETRY_MAX_DELAY_SEC = 1.2
_RETRY_MIN_DELAY_SEC = 0.05
_REQUEST_TIMEOUT_SEC = 2.0
_REQUEST_LIMIT_SEC = 25.0
_MAX_TRIES = 5
_STOP_RETURN_SEC = 0.4
_HEALTHY_SECOND_SEC = 0.6
_SLOW_SEC = 0.4
_STALL_SEC = 3.0
_MODEL = "busy-server-model"
_TOOL_NAME = "lookup"
_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": _TOOL_NAME,
            "description": "Look up the request name",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
            },
        },
    }
]
# 14 slots: the listed faults fill 13, and a second cut fills the 14th.
_OUTCOMES: tuple[str, ...] = (
    "answer",
    "answer",
    "answer",
    "429",
    "429",
    "429",
    "503",
    "529",
    "500",
    "reset",
    "cut",
    "slow",
    "stall",
    "cut",
)
_RETRY_AFTER_CHOICES: tuple[str | None, ...] = (
    None,
    "0",
    "1",
    "0.3",
    "5000",
    "abc",
    "-5",
    "",
    "nan",
    "inf",
    "date",
)
_ERROR_STATUS = {"429": 429, "503": 503, "529": 529, "500": 500}


def _answer_text(name: str) -> str:
    return f"answer:{name}"


def _tool_arguments(name: str) -> str:
    return json.dumps({"name": name}, separators=(",", ":"))


def _split_five(text: str) -> list[str]:
    size = -(-len(text) // 5)
    return [text[i * size : (i + 1) * size] for i in range(5)]


def _last_message_name(body: bytes) -> str:
    payload = json.loads(body.decode("utf-8"))
    messages = payload["messages"]
    content = messages[-1]["content"]
    return str(content)


def _request_wants_stream(body: bytes) -> bool:
    payload = json.loads(body.decode("utf-8"))
    return bool(payload.get("stream"))


def _retry_after_header(rng: random.Random) -> str | None:
    choice = rng.choice(_RETRY_AFTER_CHOICES)
    if choice == "date":
        return formatdate(time.time() + 1.0, usegmt=True)
    return choice


def _sync_text_body(name: str) -> bytes:
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _answer_text(name)},
                "finish_reason": "stop",
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")


def _sync_tool_body(name: str) -> bytes:
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{name}",
                            "type": "function",
                            "function": {"name": _TOOL_NAME, "arguments": _tool_arguments(name)},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")


def _sse_bytes(events: list[dict[str, Any]]) -> bytes:
    lines = [b"data: " + json.dumps(event).encode("utf-8") + b"\n\n" for event in events]
    lines.append(b"data: [DONE]\n\n")
    return b"".join(lines)


def _stream_text_body(name: str) -> bytes:
    text = _answer_text(name)
    mid = max(1, len(text) // 2)
    return _sse_bytes(
        [
            {"choices": [{"delta": {"role": "assistant", "content": text[:mid]}}]},
            {"choices": [{"delta": {"content": text[mid:]}, "finish_reason": "stop"}]},
        ]
    )


def _stream_tool_body(name: str) -> bytes:
    args = _tool_arguments(name)
    parts = _split_five(args)
    events: list[dict[str, Any]] = [
        {
            "choices": [
                {
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{name}",
                                "type": "function",
                                "function": {"name": _TOOL_NAME, "arguments": parts[0]},
                            }
                        ],
                    }
                }
            ]
        }
    ]
    for part in parts[1:]:
        events.append(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [{"index": 0, "function": {"arguments": part}}],
                        }
                    }
                ]
            }
        )
    events.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    return _sse_bytes(events)


def _reset_connection(conn: socket.socket) -> None:
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        conn.close()
    except OSError:
        pass


@dataclass
class _BusyState:
    seed: int
    healthy: threading.Event = field(default_factory=threading.Event)
    shutdown: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    tries: dict[str, int] = field(default_factory=dict)
    parse_failures: list[str] = field(default_factory=list)

    def next_try(self, name: str) -> int:
        with self.lock:
            nxt = self.tries.get(name, 0) + 1
            self.tries[name] = nxt
            return nxt

    def tries_for(self, name: str) -> int:
        with self.lock:
            return self.tries.get(name, 0)

    def record_parse_failure(self, detail: str) -> None:
        with self.lock:
            self.parse_failures.append(detail)


class _BusyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    state: _BusyState

    def handle_error(self, request: object, client_address: object) -> None:
        # Stop and connection resets close the socket while this handler is
        # still reading or writing; those disconnects are part of the order.
        err = sys.exc_info()[1]
        if isinstance(err, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, json.JSONDecodeError)):
            return
        super().handle_error(request, client_address)


class _BusyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        try:
            body = self.rfile.read(length) if length else b"{}"
        except OSError:
            return
        if length and len(body) < length:
            return
        server = self.server
        assert isinstance(server, _BusyHTTPServer)
        state = server.state
        try:
            name = _last_message_name(body)
            stream = _request_wants_stream(body)
        except (ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            state.record_parse_failure(f"{type(exc).__name__}: {exc}")
            return
        attempt = state.next_try(name)
        if state.healthy.is_set():
            self._write_answer(name, stream, rng=random.Random(f"{state.seed}{name}{attempt}"))
            return
        rng = random.Random(f"{state.seed}{name}{attempt}")
        outcome = _OUTCOMES[rng.randrange(len(_OUTCOMES))]
        if outcome in _ERROR_STATUS:
            self._write_error(_ERROR_STATUS[outcome], rng)
            return
        if outcome == "reset":
            _reset_connection(self.connection)
            # rfile still holds the socket, so close() alone leaves the fd
            # open and the handler waits for another request. Closing the
            # connection after the handler returns sends the RST.
            self.close_connection = True
            return
        if outcome == "slow":
            if state.shutdown.wait(_SLOW_SEC):
                return
            self._write_answer(name, stream, rng)
            return
        if outcome == "stall":
            if state.shutdown.wait(_STALL_SEC):
                return
            self._write_answer(name, stream, rng)
            return
        if outcome == "cut":
            self._write_cut(name, stream, rng)
            return
        self._write_answer(name, stream, rng)

    def _write_error(self, status: int, rng: random.Random) -> None:
        payload = json.dumps({"error": {"message": f"busy {status}"}}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        retry_after = _retry_after_header(rng)
        if retry_after is not None:
            self.send_header("Retry-After", retry_after)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            return

    def _answer_payload(self, name: str, stream: bool, rng: random.Random) -> tuple[bytes, str]:
        as_tool = rng.randrange(2) == 0
        if stream:
            body = _stream_tool_body(name) if as_tool else _stream_text_body(name)
            return body, "text/event-stream"
        body = _sync_tool_body(name) if as_tool else _sync_text_body(name)
        return body, "application/json"

    def _write_answer(self, name: str, stream: bool, rng: random.Random) -> None:
        body, content_type = self._answer_payload(name, stream, rng)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return

    def _write_cut(self, name: str, stream: bool, rng: random.Random) -> None:
        body, content_type = self._answer_payload(name, stream, rng)
        cut_at = max(1, len(body) // 2)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body[:cut_at])
        except OSError:
            return
        try:
            self.wfile.flush()
        except OSError:
            return
        self.close_connection = True


@contextmanager
def _busy_server(seed: int) -> Iterator[_BusyHTTPServer]:
    state = _BusyState(seed=seed)
    httpd = _BusyHTTPServer(("127.0.0.1", 0), _BusyHandler)
    httpd.state = state
    thread = threading.Thread(target=httpd.serve_forever, name=f"busy-server-{seed}", daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        state.shutdown.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5.0)


class _ThreadSeededRandom(threading.local):
    """Retry jitter uses ``random.random()`` on the calling thread.

    Seeding from the thread name makes a replay follow the same client.
    """

    def __init__(self) -> None:
        self._rng = random.Random(threading.current_thread().name)

    def random(self) -> float:
        return self._rng.random()


@contextmanager
def _patched_retry_delays() -> Iterator[None]:
    with (
        patch.object(request_controls, "RETRY_MAX_DELAY_SEC", _RETRY_MAX_DELAY_SEC),
        patch.object(request_controls, "RETRY_MIN_DELAY_SEC", _RETRY_MIN_DELAY_SEC),
        patch.object(http_transport, "RETRY_MAX_DELAY_SEC", _RETRY_MAX_DELAY_SEC),
        patch.object(request_controls, "random", _ThreadSeededRandom()),
    ):
        yield


def _make_client(port: int) -> LlmClient:
    config: dict[str, Any] = {
        "endpoint": f"http://127.0.0.1:{port}",
        "api_key": "test-key",
        "model": _MODEL,
        "request_timeout": _REQUEST_TIMEOUT_SEC,
    }
    return LlmClient(config, MagicMock(), register_with_send=False)


def _messages(name: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": name}]


@dataclass
class _CallOutcome:
    name: str
    stream: bool
    started: float
    elapsed: float
    result: dict[str, Any] | None
    error: BaseException | None
    chunks: list[str]
    stopped: bool
    stop_latency: float | None


def _run_one_call(
    client: LlmClient,
    name: str,
    *,
    stream: bool,
    scope: SendCancellation,
) -> _CallOutcome:
    chunks: list[str] = []
    started = time.monotonic()
    result: dict[str, Any] | None = None
    error: BaseException | None = None
    try:
        kwargs: dict[str, Any] = {
            "messages": _messages(name),
            "max_tokens": 64,
            "tools": _TOOLS,
            "cancel": scope,
        }
        if stream:
            kwargs["append_callback"] = chunks.append
            result = client.stream_request_with_tools(**kwargs)
        else:
            result = client.request_with_tools(**kwargs)
    except Exception as exc:
        error = exc
    elapsed = time.monotonic() - started
    return _CallOutcome(
        name=name,
        stream=stream,
        started=started,
        elapsed=elapsed,
        result=result,
        error=error,
        chunks=chunks,
        stopped=scope.is_cancelled(),
        stop_latency=None,
    )


def _assert_allowed_error(error: BaseException, ctx: str) -> None:
    assert isinstance(error, (NetworkError, ToolExecutionError)), (
        f"unexpected {type(error).__name__}: {error!r} ({ctx})"
    )


def _tool_arguments_complete(tool_calls: Any, name: str, ctx: str) -> None:
    assert isinstance(tool_calls, list) and tool_calls, f"tool_calls missing ({ctx})"
    for idx, call in enumerate(tool_calls):
        fn = call.get("function") or {}
        raw = fn.get("arguments")
        assert isinstance(raw, str), f"tool_calls[{idx}].arguments is {raw!r} ({ctx})"
        assert raw == _tool_arguments(name), (
            f"tool_calls[{idx}].arguments={raw!r} is not complete for {name} ({ctx})"
        )


def _check_call(outcome: _CallOutcome, tries: int, ctx: str) -> None:
    shown = "".join(outcome.chunks)
    text = _answer_text(outcome.name)
    assert text.startswith(shown), (
        f"streamed text {shown!r} does not belong to {outcome.name} ({ctx})"
    )
    assert outcome.elapsed <= _REQUEST_LIMIT_SEC, (
        f"{outcome.name} took {outcome.elapsed:.3f}s ({ctx})"
    )
    assert tries <= _MAX_TRIES, f"{outcome.name} used {tries} tries ({ctx})"
    if outcome.error is not None:
        _assert_allowed_error(outcome.error, ctx)
        return
    assert outcome.result is not None
    result = outcome.result
    if outcome.stopped:
        tool_calls = result.get("tool_calls")
        if tool_calls:
            _tool_arguments_complete(tool_calls, outcome.name, ctx)
        return
    tool_calls = result.get("tool_calls")
    if tool_calls:
        _tool_arguments_complete(tool_calls, outcome.name, ctx)
        return
    content = result.get("content") or ""
    assert content == text, f"answer {content!r} does not belong to {outcome.name} ({ctx})"
    if outcome.stream:
        assert shown == text, f"streamed text {shown!r} != {text!r} ({ctx})"


def _client_worker(
    port: int,
    seed: int,
    client_idx: int,
    n_requests: int,
    stop_after: float | None,
    outcomes: list[_CallOutcome],
    lock: threading.Lock,
) -> None:
    rng = random.Random(f"{seed}:client:{client_idx}")
    scope = SendCancellation()
    client = _make_client(port)
    scope.register_client(client)
    stopper: threading.Thread | None = None
    stop_fired_at: list[float] = []
    client_done = threading.Event()

    def _stop() -> None:
        assert stop_after is not None
        if client_done.wait(stop_after):
            return
        stop_fired_at.append(time.monotonic())
        scope.cancel()

    if stop_after is not None:
        stopper = threading.Thread(target=_stop, name=f"busy-stop-{seed}-{client_idx}")
        stopper.start()
    try:
        for req_idx in range(n_requests):
            name = f"c{client_idx}r{req_idx}"
            stream = rng.randrange(2) == 0
            outcome = _run_one_call(client, name, stream=stream, scope=scope)
            if stop_fired_at:
                fired = stop_fired_at[0]
                ended = outcome.started + outcome.elapsed
                if fired <= ended:
                    outcome.stop_latency = max(0.0, ended - fired)
            with lock:
                outcomes.append(outcome)
            if scope.is_cancelled():
                break
    finally:
        client_done.set()
        if stopper is not None:
            stopper.join(timeout=3.0)
        client.close_connection()


def _healthy_followup(port: int, state: _BusyState, ctx: str) -> None:
    client = _make_client(port)
    try:
        first_name = "healthy-1"
        started = time.monotonic()
        first = _run_one_call(client, first_name, stream=True, scope=SendCancellation())
        first_elapsed = time.monotonic() - started
        _check_call(first, state.tries_for(first_name), ctx=f"{ctx} healthy-1")
        assert first.error is None, f"healthy first request failed: {first.error!r} ({ctx})"
        assert first_elapsed <= _RETRY_MAX_DELAY_SEC + _HEALTHY_SECOND_SEC, (
            f"healthy first request took {first_elapsed:.3f}s ({ctx})"
        )
        second_name = "healthy-2"
        started = time.monotonic()
        second = _run_one_call(client, second_name, stream=True, scope=SendCancellation())
        second_elapsed = time.monotonic() - started
        _check_call(second, state.tries_for(second_name), ctx=f"{ctx} healthy-2")
        assert second.error is None, f"healthy second request failed: {second.error!r} ({ctx})"
        assert second_elapsed < _HEALTHY_SECOND_SEC, (
            f"healthy second request took {second_elapsed:.3f}s ({ctx})"
        )
    finally:
        client.close_connection()


def run_busy_order(run: OrderRun) -> None:
    rng = random.Random(run.seed)
    n_clients = rng.randint(1, 4)
    request_counts = [rng.randint(1, 4) for _ in range(n_clients)]
    stop_flags = [rng.random() < (1.0 / 3.0) for _ in range(n_clients)]
    stop_delays = [rng.uniform(0.0, 2.0) for _ in range(n_clients)]
    run.record(
        f"clients={n_clients} requests={request_counts} stop={stop_flags} delays={[round(d, 3) for d in stop_delays]}"
    )

    with _busy_server(run.seed) as httpd:
        port = int(httpd.server_address[1])
        outcomes: list[_CallOutcome] = []
        worker_errors: list[BaseException] = []
        lock = threading.Lock()

        def _run_client(idx: int) -> None:
            try:
                _client_worker(
                    port,
                    run.seed,
                    idx,
                    request_counts[idx],
                    stop_delays[idx] if stop_flags[idx] else None,
                    outcomes,
                    lock,
                )
            except Exception as exc:
                with lock:
                    worker_errors.append(exc)

        workers = [
            threading.Thread(
                target=_run_client,
                args=(idx,),
                name=f"busy-client-{run.seed}-{idx}",
            )
            for idx in range(n_clients)
        ]
        for worker in workers:
            worker.start()
        join_budget = _REQUEST_LIMIT_SEC * max(request_counts) + 5.0
        for worker in workers:
            worker.join(timeout=join_budget)
            assert not worker.is_alive(), f"client {worker.name} still running ({run.seed})"
        if worker_errors:
            raise worker_errors[0]

        ctx = f"seed={run.seed}"
        state = httpd.state
        assert not state.parse_failures, (
            f"server could not parse request bodies: {state.parse_failures} ({ctx})"
        )
        for idx in range(n_clients):
            client_outcomes = [outcome for outcome in outcomes if outcome.name.startswith(f"c{idx}r")]
            if stop_flags[idx]:
                assert client_outcomes, f"client {idx} with Stop produced no outcomes ({ctx})"
            else:
                assert len(client_outcomes) == request_counts[idx], (
                    f"client {idx} produced {len(client_outcomes)} outcomes, "
                    f"expected {request_counts[idx]} ({ctx})"
                )
        for outcome in outcomes:
            tries = state.tries_for(outcome.name)
            run.record(
                f"{outcome.name} stream={outcome.stream} tries={tries} "
                f"elapsed={outcome.elapsed:.3f} err={type(outcome.error).__name__ if outcome.error else None} "
                f"stopped={outcome.stopped}"
            )
            _check_call(outcome, tries, f"{ctx} {outcome.name}")
            if outcome.stop_latency is not None and outcome.stopped:
                assert outcome.stop_latency <= _STOP_RETURN_SEC, (
                    f"Stop returned in {outcome.stop_latency:.3f}s ({ctx} {outcome.name})"
                )

        state.healthy.set()
        _healthy_followup(port, state, ctx)


def _run_busy_orders_parallel(seeds: int | list[int], *, respect_env: bool = True) -> None:
    seed_list = resolve_seeds(
        seeds,
        respect_env=respect_env,
        seed_env=BUSY_SEED_ENV,
        orders_env=BUSY_ORDERS_ENV,
    )
    # Each order binds its own port, so host-gap keys stay separate.
    # A per-order reset_host_pacing_for_tests() would clear another
    # order's gap while that order is still running.
    reset_host_pacing_for_tests()
    reset_local_unverified_hosts_for_tests()
    with ThreadPoolExecutor(max_workers=_MAX_PARALLEL_ORDERS) as pool:
        futures = [
            pool.submit(run_orders, run_busy_order, [seed], respect_env=False, seed_env=BUSY_SEED_ENV)
            for seed in seed_list
        ]
        failures = [str(exc) for future in futures if (exc := future.exception()) is not None]
    if failures:
        raise OrderFailure("\n\n".join(failures))


def test_busy_server_orders() -> None:
    with _patched_retry_delays():
        _run_busy_orders_parallel(_DEFAULT_ORDERS)


def test_planted_clear_pacing_gap_when_unspent_noop() -> None:
    with _patched_retry_delays(), planted(
        RetryBudget,
        "clear_pacing_gap_when_unspent",
        "if self.sends_left == RETRY_MAX_ATTEMPTS:\n        clear_host_gap(self._transport.pacing_key_for_model(model))",
        "return",
    ):
        with pytest.raises(OrderFailure, match="healthy second request took"):
            _run_busy_orders_parallel([46], respect_env=False)


def test_planted_wait_abortable_loop_stop_check_removed() -> None:
    loop_check = "        if is_cancelled(cancel):\n            return False\n        remaining = deadline - now()"
    with _patched_retry_delays(), planted(
        request_controls,
        "wait_abortable",
        loop_check,
        "        remaining = deadline - now()",
    ), planted(
        http_transport,
        "wait_abortable",
        loop_check,
        "        remaining = deadline - now()",
    ):
        with pytest.raises(OrderFailure, match="Stop returned"):
            _run_busy_orders_parallel([32], respect_env=False)
