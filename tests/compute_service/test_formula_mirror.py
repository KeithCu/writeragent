# WriterAgent - Python Compute Service geometric recalc mirror tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end and deterministic tests for GeometricSessionManager and /v1/session/sync and /v1/session/results HTTP routes."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
import io
import json
import threading
import time
from typing import Any

import pytest

from compute_service import error_codes as ec
from compute_service import formula_mirror
from compute_service.config import ComputeSettings
from compute_service.formula_mirror import FormulaPoolLike, GeometricSessionManager
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import dumps_response
from compute_service.server import create_wsgi_app
from compute_service.wsgi_server import results_poll_permits
from plugin.framework.child_runtime import Deadline
from tests.compute_service.conftest import wait_until


def _wsgi_call(
    app: Callable[[dict[str, Any], Any], list[bytes]],
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes | dict[str, Any] | None = None,
    content_type: str = "application/json",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "CONTENT_TYPE": content_type,
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_HOST": "127.0.0.1:8000",
        "REMOTE_ADDR": "127.0.0.1",
        "wsgi.input": io.BytesIO(raw),
    }
    if headers:
        for k, v in headers.items():
            environ[f"HTTP_{k.upper().replace('-', '_')}"] = v
    status_holder: list[str] = []
    headers_holder: dict[str, str] = {}

    def start_response(status: str, resp_headers: list[tuple[str, str]]) -> None:
        status_holder.append(status)
        for k, v in resp_headers:
            headers_holder[k.lower()] = v

    chunks = app(environ, start_response)
    code = int(status_holder[0].split(" ", 1)[0])
    return code, headers_holder, b"".join(chunks)


def _post_json(
    app: Callable[[dict[str, Any], Any], list[bytes]],
    path: str,
    payload: dict[str, Any],
    *,
    session_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], bytes]:
    query = f"session_id={session_id}" if session_id is not None else ""
    code, _hdrs, raw = _wsgi_call(app, "POST", path, query=query, body=payload, headers=headers)
    return code, json.loads(raw.decode("utf-8")), raw


def _collect_until(
    app: Callable[[dict[str, Any], Any], list[bytes]],
    session_id: str,
    *,
    after: int,
    count: int | None = None,
    until_idle: bool = False,
    max_polls: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Poll /v1/session/results until *count* results arrive and/or running becomes False."""
    collected: list[dict[str, Any]] = []
    cur = after
    last_reply: dict[str, Any] = {}
    for _idx in range(max_polls):
        code, reply, _raw = _post_json(app, "/v1/session/results", {"after": cur}, session_id=session_id)
        assert code == 200
        last_reply = reply
        assert reply["status"] == "ok"
        for item in reply["results"]:
            collected.append(item)
            cur = max(cur, item["seq"])
        count_ok = count is None or len(collected) >= count
        idle_ok = (not until_idle) or (not reply["running"])
        if count_ok and idle_ok:
            return collected, last_reply
    raise AssertionError(f"Timed out polling {session_id}: collected={collected!r}, last_reply={last_reply!r}")


def _make_mirror(
    pool: FormulaPoolLike,
    settings: ComputeSettings,
    *,
    max_results: int | None = None,
    max_result_bytes: int | None = None,
) -> GeometricSessionManager:
    return GeometricSessionManager(lambda: pool, settings, max_results=max_results, max_result_bytes=max_result_bytes)


def _runner_thread_alive(session_id: str) -> bool:
    name = f"GeometricSessionManager-{session_id}"
    return any(t.name == name and t.is_alive() for t in threading.enumerate())


class _FakePool:
    """Controlled fake FormulaProcessPool for deterministic timing, crashes, and races."""

    def __init__(
        self,
        exec_fn: Callable[..., dict[str, Any]] | None = None,
        reset_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._exec_fn = exec_fn
        self._reset_fn = reset_fn
        self.exec_calls: list[dict[str, Any]] = []
        self.reset_calls: list[str] = []
        self.lock = threading.Lock()

    def execute(
        self,
        code: str,
        *,
        data_json: bytes | None = None,
        session_id: str | None = None,
        init_script: str | None = None,
        req_id: str | None = None,
        deadline: Deadline,
        reset_to_init: bool = False,
    ) -> dict[str, Any]:
        call = {
            "code": code,
            "data_json": data_json,
            "session_id": session_id,
            "init_script": init_script,
            "req_id": req_id,
            "deadline": deadline,
            "reset_to_init": reset_to_init,
        }
        with self.lock:
            self.exec_calls.append(call)
        if self._exec_fn is not None:
            return self._exec_fn(**call)
        return _ok_env(code)

    def reset_session(self, session_id: str, *, deadline: Deadline) -> dict[str, Any]:
        del deadline
        with self.lock:
            self.reset_calls.append(session_id)
        if self._reset_fn is not None:
            return self._reset_fn(session_id)
        return {"status": "ok"}


def _ok_env(value: Any, *, raw_result_bytes: bytes | None = None, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if raw_result_bytes is not None:
        body = b'{"status": "ok", "result": ' + raw_result_bytes + b', "stdout": ""}'
    else:
        payload: dict[str, Any] = {"status": "ok", "result": value, "stdout": ""}
        if images:
            payload["images"] = images
        body = dumps_response(payload)
    return {"id": None, "status": "ok", "result_json": body, "namespace_gen": 1}


def _err_env(msg: str, *, code: str | None = None) -> dict[str, Any]:
    body = dumps_response({"status": "error", "error": msg, "stdout": ""})
    env: dict[str, Any] = {"id": None, "status": "error", "result_json": body, "namespace_gen": 1}
    if code is not None:
        env["code"] = code
    return env


@pytest.fixture(scope="module")
def real_pool() -> Iterator[FormulaProcessPool]:
    pool = FormulaProcessPool(settings=ComputeSettings(workers=1, idle_worker_ttl_sec=0, default_timeout_sec=10))
    try:
        yield pool
    finally:
        pool.shutdown()


# Happy path: end-to-end design-doc worked examples on a real worker pool


def test_doc_pass1_and_pass2_replay_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=2.0, results_poll_sec=1.0, mirror_idle_sec=60.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-pass12"
    try:
        # Pass 1 step 2: five cells known, three bodies supplied, C5 and Sheet2.A1 missing
        code, rep1, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "id": "cs-1",
                "cells": [[0, 0, 0], [0, 2, 0], [0, 2, 2], [0, 4, 2], [1, 0, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = data * 2; x", "data": 5, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 2, 0], "code": "y = x + 1; y", "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 2, 2], "code": "float(sum(map(sum, data)))", "data": [[1, 2], [3, 4]], "waits_on": [], "seen": 0},
                ],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep1 == {"id": "cs-1", "status": "ok", "pass_id": 1, "started": True, "missing": [[0, 4, 2], [1, 0, 0]]}

        # First three cells complete while runner waits at C5 for code
        first3, _ = _collect_until(app, sid, after=0, count=3)
        assert [(r["seq"], r["cell"], r["status"], r["result"]) for r in first3] == [
            (1, [0, 0, 0], "ok", 10),
            (2, [0, 2, 0], "ok", 11),
            (3, [0, 2, 2], "ok", 10.0),
        ]

        # Pass 1 step 3: off-screen Sheet2.A1 arrives (feeds pass 1, does not restart)
        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "id": "cs-2",
                "partial": True,
                "cells": None,
                "ops": [{"op": "set", "cell": [1, 0, 0], "code": "x + y", "waits_on": [], "seen": 0}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep2 == {"id": "cs-2", "status": "ok", "pass_id": 1, "started": False, "missing": [[0, 4, 2]]}

        # Pass 1 step 4: C5 arrives with waits_on A1 and seen=1 (feeds pass 1)
        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "id": "cs-3",
                "partial": True,
                "cells": None,
                "ops": [{"op": "set", "cell": [0, 4, 2], "code": "data + 1", "data": 10, "waits_on": [[0, 0, 0]], "seen": 1}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep3 == {"id": "cs-3", "status": "ok", "pass_id": 1, "started": False, "missing": []}

        rest, last1 = _collect_until(app, sid, after=3, count=2, until_idle=True)
        assert [(r["seq"], r["cell"], r["status"], r["result"]) for r in rest] == [
            (4, [0, 4, 2], "ok", 11),
            (5, [1, 0, 0], "ok", 21),
        ]
        assert last1["running"] is False

        # Pass 2: B1 edit -> A1 data becomes 6; pass 2 runs A1, A3, C3 and pauses at C5 waiting for seen>=6
        code, rep4, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "id": "cs-4",
                "partial": True,
                "cells": None,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x = data * 2; x", "data": 6, "waits_on": [], "seen": 5}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep4["started"] is True
        assert rep4["pass_id"] == 2

        p2_first3, _ = _collect_until(app, sid, after=5, count=3)
        assert [(r["seq"], r["pass_id"], r["cell"], r["result"]) for r in p2_first3] == [
            (6, 2, [0, 0, 0], 12),
            (7, 2, [0, 2, 0], 13),
            (8, 2, [0, 2, 2], 10.0),
        ]

        # Calc delivers C5 fresh data=12 with seen=6 -> feeds pass 2
        code, rep5, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "id": "cs-5",
                "partial": True,
                "cells": None,
                "ops": [{"op": "set", "cell": [0, 4, 2], "code": "data + 1", "data": 12, "waits_on": [[0, 0, 0]], "seen": 6}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep5["started"] is False
        assert rep5["pass_id"] == 2

        p2_rest, last2 = _collect_until(app, sid, after=8, count=2, until_idle=True)
        assert [(r["seq"], r["pass_id"], r["cell"], r["result"]) for r in p2_rest] == [
            (9, 2, [0, 4, 2], 13),
            (10, 2, [1, 0, 0], 25),
        ]
        assert last2["running"] is False
    finally:
        mirror.shutdown()


def test_batch_edit_add_delete_and_reset_namespace_toggle(real_pool: FormulaProcessPool, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-add-del"
    try:
        # Initial two cells: A1 defines z, A2 reads z
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "z = 10\nz"},
                    {"op": "set", "cell": [0, 1, 0], "code": "z + 5"},
                ],
            },
            session_id=sid,
        )
        r1, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert [r["result"] for r in r1] == [10, 15]

        # Batch edit several cells at once + add a third cell A3 in one sync -> single pass
        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "z = 20\nz"},
                    {"op": "set", "cell": [0, 1, 0], "code": "z + 1"},
                    {"op": "set", "cell": [0, 2, 0], "code": "z * 2"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep2["started"] is True and rep2["pass_id"] == 2
        r2, _ = _collect_until(app, sid, after=2, count=3, until_idle=True)
        assert [(r["cell"], r["result"]) for r in r2] == [([0, 0, 0], 20), ([0, 1, 0], 21), ([0, 2, 0], 40)]

        # Delete A1 with reset_namespace_per_pass=True -> z disappears on pass 3
        monkeypatch.setattr(formula_mirror, "reset_namespace_per_pass", True)
        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "delete", "cell": [0, 0, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep3["started"] is True and rep3["pass_id"] == 3
        r3, _ = _collect_until(app, sid, after=5, count=2, until_idle=True)
        assert r3[0]["status"] == "error"
        assert "z" in r3[0]["error"]

        # Re-add A1, run pass 4, then delete A1 with reset_namespace_per_pass=False -> z lingers
        _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "z = 77\nz"}]},
            session_id=sid,
        )
        r4, _ = _collect_until(app, sid, after=7, count=3, until_idle=True)
        assert [r["result"] for r in r4] == [77, 78, 154]

        monkeypatch.setattr(formula_mirror, "reset_namespace_per_pass", False)
        _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "delete", "cell": [0, 0, 0]}]},
            session_id=sid,
        )
        r5, _ = _collect_until(app, sid, after=10, count=2, until_idle=True)
        assert [(r["status"], r["result"]) for r in r5] == [("ok", 78), ("ok", 154)]
    finally:
        mirror.shutdown()


def test_init_script_runs_once_shallow_snapshot_and_reset_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-init-snap"
    init_v1 = "INIT_RUNS = [1]\nBASE = 100\ndef init_fn(v): return v + BASE"
    try:
        # Pass 1: init_script runs once; cell 0 mutates INIT_RUNS, rebinds BASE, defines helper_fn
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "INIT_RUNS.append('c0')\nBASE = 999\ndef helper_fn(v): return v * 3\nhelper_fn(2)"},
                    {"op": "set", "cell": [0, 1, 0], "code": "[len(INIT_RUNS), BASE, init_fn(1), helper_fn(4)]"},
                ],
                "init_script": init_v1,
            },
            session_id=sid,
        )
        r1, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert r1[0]["result"] == 6
        assert r1[1]["result"] == [2, 999, 101, 12]

        # Delete cell 0 -> pass 2 restores post-init snapshot without rerunning init_script:
        # INIT_RUNS kept its mutation (shallow ref, init did NOT rerun), BASE reverted to 100.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "delete", "cell": [0, 0, 0]},
                    {"op": "set", "cell": [0, 1, 0], "code": "[len(INIT_RUNS), BASE, init_fn(1)]"},
                ],
                "init_script": init_v1,
            },
            session_id=sid,
        )
        r2, _ = _collect_until(app, sid, after=2, count=1, until_idle=True)
        assert r2[0]["status"] == "ok", r2[0]
        assert r2[0]["result"] == [2, 100, 101]

        # Confirm helper_fn is also gone when called directly (custom_tools cleared)
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 1, 0], "code": "helper_fn(1)"}],
                "init_script": init_v1,
            },
            session_id=sid,
        )
        r3, _ = _collect_until(app, sid, after=3, count=1, until_idle=True)
        assert r3[0]["status"] == "error"

        # Explicit reset=True reruns init_script once -> fresh INIT_RUNS of length 1
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 1, 0], "code": "[len(INIT_RUNS), BASE]"}],
                "init_script": init_v1,
                "reset": True,
            },
            session_id=sid,
        )
        r4, _ = _collect_until(app, sid, after=4, count=1, until_idle=True)
        assert r4[0]["status"] == "ok"
        assert r4[0]["result"] == [1, 100]

        # Changing init_script reruns reset_session + new init_script
        _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [], "init_script": "INIT_RUNS = [1, 2, 3]\nBASE = 500"},
            session_id=sid,
        )
        r5, _ = _collect_until(app, sid, after=5, count=1, until_idle=True)
        assert r5[0]["status"] == "ok"
        assert r5[0]["result"] == [3, 500]

        # Removing init_script clears init bindings on the next pass
        _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [], "init_script": None},
            session_id=sid,
        )
        r6, _ = _collect_until(app, sid, after=6, count=1, until_idle=True)
        assert r6[0]["status"] == "error"
    finally:
        mirror.shutdown()


def test_moves_order_preserving_vs_order_changing_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-moves"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 2, 0], [0, 4, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "v = 1\nv"},
                    {"op": "set", "cell": [0, 2, 0], "code": "v = v + 10\nv"},
                    {"op": "set", "cell": [0, 4, 0], "code": "v = v * 2\nv"},
                ],
            },
            session_id=sid,
        )
        r1, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert [r["result"] for r in r1] == [1, 11, 22]

        # Row insert at row 1 shifts (0,2,0)->(0,3,0) and (0,4,0)->(0,5,0): order preserved -> no pass
        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "move", "from": [0, 2, 0], "to": [0, 3, 0]},
                    {"op": "move", "from": [0, 4, 0], "to": [0, 5, 0]},
                ],
            },
            session_id=sid,
        )
        assert code == 200
        assert rep2["started"] is False
        assert rep2["pass_id"] == 1

        # Move (0,5,0) above (0,3,0) to (0,1,0): order changed -> starts pass 2 in new order
        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "move", "from": [0, 5, 0], "to": [0, 1, 0]}]},
            session_id=sid,
        )
        assert code == 200
        assert rep3["started"] is True
        assert rep3["pass_id"] == 2
        r2, _ = _collect_until(app, sid, after=3, count=3, until_idle=True)
        assert [(r["cell"], r["result"]) for r in r2] == [([0, 0, 0], 1), ([0, 1, 0], 2), ([0, 3, 0], 12)]
    finally:
        mirror.shutdown()


def test_execute_and_session_reset_unchanged_alongside_mirror(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, execute_fn=real_pool.execute, reset_fn=real_pool.reset_session, mirror=mirror)
    sid = "doc-coexist"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0]],
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "shared_k = 42\nshared_k"}],
            },
            session_id=sid,
        )
        r1, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert r1[0]["result"] == 42

        # /v1/execute on the same session_id sees the sticky namespace unchanged
        code, exec_rep, _ = _post_json(app, "/v1/execute", {"id": "e1", "code": "shared_k + 8"}, session_id=sid)
        assert code == 200
        assert exec_rep == {"id": "e1", "status": "ok", "result": 50, "stdout": ""}

        # /v1/session/reset works normally
        code, rst_rep, _ = _post_json(app, "/v1/session/reset", {"id": "r1"}, session_id=sid)
        assert code == 200
        assert rst_rep == {"id": "r1", "status": "ok"}

        # After reset, shared_k is gone on /v1/execute
        code, exec_rep2, _ = _post_json(app, "/v1/execute", {"id": "e2", "code": "shared_k"}, session_id=sid)
        assert code == 200
        assert exec_rep2["status"] == "error"
    finally:
        mirror.shutdown()


def test_real_pool_sandbox_timeout_classified_as_timeout(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, default_timeout_sec=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-real-timeout"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "import time\ntime.sleep(4)", "timeout_ms": 1000},
                    # The timeout kills the worker, so this cell runs on a fresh one that first loads the
                    # sandbox. A 1 s budget can run out on a busy CI runner before the cell starts.
                    {"op": "set", "cell": [0, 1, 0], "code": "99", "timeout_ms": 10000},
                ],
            },
            session_id=sid,
        )
        results, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert results[0]["status"] == "timeout"
        assert "error" in results[0]
        assert results[1]["status"] == "ok" and results[1]["result"] == 99
    finally:
        mirror.shutdown()


# Happy path: deterministic mid-pass edits, moves, forward-read settling, pool resolver, and raw splicing


def test_mid_pass_edit_ran_vs_unreached_and_nonblocking_sync() -> None:
    entered_c0 = threading.Event()
    release_c0 = threading.Event()

    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "slow0":
            entered_c0.set()
            release_c0.wait(timeout=5.0)
            return _ok_env(1)
        if kw["code"] == "fast0":
            return _ok_env(10)
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "mid-pass"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "slow0"},
                    {"op": "set", "cell": [0, 1, 0], "code": "c1_old"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c2"},
                ],
            },
            session_id=sid,
        )
        assert entered_c0.wait(timeout=5.0)

        # While cell 0 is running, sync editing unreached cell 1 feeds pass 1 without restarting
        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 1, 0], "code": "c1_new"}]},
            session_id=sid,
        )
        assert code == 200 and rep2["started"] is False and rep2["pass_id"] == 1

        # Order-preserving move while cell 0 is running rekeys running pass without cancelling
        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "move", "from": [0, 2, 0], "to": [0, 5, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep3["started"] is False and rep3["pass_id"] == 1

        # Editing the running cell 0 cancels pass 1 and queues pass 2 without blocking sync
        code, rep4, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "fast0"}]},
            session_id=sid,
        )
        assert code == 200 and rep4["started"] is True and rep4["pass_id"] == 2

        release_c0.set()
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert [(r["pass_id"], r["cell"], r["result"]) for r in res] == [
            (2, [0, 0, 0], 10),
            (2, [0, 1, 0], "c1_new"),
            (2, [0, 5, 0], "c2"),
        ]
    finally:
        release_c0.set()
        mirror.shutdown()


def test_forward_read_settles_mid_pass_and_post_pass_then_real_edit_reruns() -> None:
    entered_c2 = threading.Event()
    release_c2 = threading.Event()

    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "c2":
            entered_c2.set()
            release_c2.wait(timeout=5.0)
            return _ok_env(30)
        if kw["code"] == "c1":
            return _ok_env(20)
        return _ok_env(json.loads(kw["data_json"]) if kw["data_json"] else 0)

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "fwd-read"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 4, 0], [1, 0, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 1, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 0},
                    {"op": "set", "cell": [0, 4, 0], "code": "c1"},
                    {"op": "set", "cell": [1, 0, 0], "code": "c2"},
                ],
            },
            session_id=sid,
        )
        assert entered_c2.wait(timeout=5.0)
        r_mid, _ = _collect_until(app, sid, after=0, count=2)
        assert [r["seq"] for r in r_mid] == [1, 2]

        # Mid-pass forward read settle for (0,4,0) which changed at seq=2 -> no new pass
        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 20, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 2}],
            },
            session_id=sid,
        )
        assert code == 200 and rep2["started"] is False and rep2["pass_id"] == 1

        release_c2.set()
        r_end, _ = _collect_until(app, sid, after=2, count=1, until_idle=True)
        assert r_end[0]["seq"] == 3

        # Post-pass forward read settle for (1,0,0) which changed at seq=3 -> settles against last_pass
        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 30, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 3}],
            },
            session_id=sid,
        )
        assert code == 200 and rep3["started"] is False and rep3["pass_id"] == 1

        # Subsequent real edit to A1 with same seen=3 starts pass 2
        code, rep4, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 99, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 3}],
            },
            session_id=sid,
        )
        assert code == 200 and rep4["started"] is True and rep4["pass_id"] == 2
        r_p2, _ = _collect_until(app, sid, after=3, count=3, until_idle=True)
        assert r_p2[0]["result"] == 99
    finally:
        release_c2.set()
        mirror.shutdown()


def test_raw_result_splicing_preserves_exact_worker_bytes() -> None:
    raw_value = '[[1,  2], ["café",  null]]'.encode("utf-8")
    pool = _FakePool(exec_fn=lambda **_kw: _ok_env(None, raw_result_bytes=raw_value))
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "grid"}]},
            session_id="raw-splice",
        )
        for _idx in range(20):
            code, reply, raw_body = _post_json(app, "/v1/session/results", {"after": 0}, session_id="raw-splice")
            assert code == 200
            if reply["results"]:
                assert raw_value in raw_body
                assert reply["results"][0]["result"] == [[1, 2], ["café", None]]
                break
        else:
            raise AssertionError("No result received")
    finally:
        mirror.shutdown()


def test_pool_resolver_follows_replaced_pool() -> None:
    pool1 = _FakePool(exec_fn=lambda **_kw: _ok_env("from-pool-1"))
    pool2 = _FakePool(exec_fn=lambda **_kw: _ok_env("from-pool-2"))
    active: list[_FakePool] = [pool1]
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = GeometricSessionManager(lambda: active[0], settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "pool-swap"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x"}]},
            session_id=sid,
        )
        r1, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert r1[0]["result"] == "from-pool-1"

        # Simulate shutdown_formula_pool() + new get_formula_pool(): next pass uses pool2
        active[0] = pool2
        _post_json(app, "/v1/session/sync", {"partial": True, "run": True, "reset": True}, session_id=sid)
        r2, _ = _collect_until(app, sid, after=1, count=1, until_idle=True)
        assert r2[0]["result"] == "from-pool-2"
        assert pool2.reset_calls == [sid]
    finally:
        mirror.shutdown()


# Unhappy path: crashes, timeouts, infra errors, runner guard, skipped cells, reset failure


@pytest.mark.parametrize(
    ("err_code", "err_msg", "cell_ran"),
    [
        (ec.WORKER_CRASHED, "worker died", True),
        (ec.WORKER_POOL_BUSY, "pool busy", False),
        (ec.QUEUE_TIMEOUT, "queue expired", False),
        (ec.RESULT_TOO_LARGE, "frame too large", True),
    ],
)
def test_worker_infra_error_reported_without_restarting_pass(err_code: str, err_msg: str, cell_ran: bool) -> None:
    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "fail":
            return {"status": "error", "code": err_code, "error": err_msg}
        return _ok_env("tail-ok")

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = f"infra-{err_code}"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "fail"},
                    {"op": "set", "cell": [0, 1, 0], "code": "tail"},
                ],
            },
            session_id=sid,
        )
        res, last = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert last["running"] is False
        assert [r["pass_id"] for r in res] == [1, 1]
        assert res[0]["status"] == "error"
        assert err_code in res[0]["error"] and err_msg in res[0]["error"]
        if cell_ran:
            assert res[1]["status"] == "ok" and res[1]["result"] == "tail-ok"
            # An oversized result comes from a live worker that already applied reset_to_init; a second one would wipe the cell's names.
            assert pool.exec_calls[1]["reset_to_init"] is (err_code != ec.RESULT_TOO_LARGE)
        else:
            # A cell no worker ran ends the pass: the tail gets the same error instead of running without it.
            assert res[1]["status"] == "error" and err_code in res[1]["error"]
            assert [c["code"] for c in pool.exec_calls] == ["fail"]
    finally:
        mirror.shutdown()


def test_forward_read_update_after_pass_ended_early_does_not_start_a_pass() -> None:
    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "c":
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "busy"}
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "settle-after-early-end"
    try:
        # A reads B, which comes later; C never runs, so pass 1 ends early after B's result changed.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a", "data": 1, "waits_on": [[0, 1, 0]], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        b_seq = next(r["seq"] for r in res if r["cell"] == [0, 1, 0])

        # Calc sends A's new data once it has seen B's result: that only settles A for the next pass.
        code, rep, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a", "data": 2, "waits_on": [[0, 1, 0]], "seen": b_seq}]},
            session_id=sid,
        )
        assert code == 200 and rep["started"] is False
    finally:
        mirror.shutdown()


def test_unrun_error_on_cell0_ends_pass_and_next_pass_still_resets() -> None:
    busy_once = [True]

    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "c0" and busy_once[0]:
            busy_once[0] = False
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "busy"}
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "unrun-armed"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "c0"},
                    {"op": "set", "cell": [0, 1, 0], "code": "c1"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c2"},
                ],
            },
            session_id=sid,
        )
        r1, last1 = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert last1["running"] is False
        assert [(r["cell"], r["status"]) for r in r1] == [([0, 0, 0], "error"), ([0, 1, 0], "error"), ([0, 2, 0], "error")]
        assert all(ec.WORKER_POOL_BUSY in r["error"] for r in r1)

        # The worker never got cell 0, so the next pass still asks it to restore the post-init namespace.
        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        r2, _ = _collect_until(app, sid, after=r1[-1]["seq"], count=3, until_idle=True)
        assert [r["status"] for r in r2] == ["ok", "ok", "ok"]
        assert [(c["code"], c["reset_to_init"]) for c in pool.exec_calls] == [("c0", True), ("c0", True), ("c1", False), ("c2", False)]
    finally:
        mirror.shutdown()


def test_host_and_sandbox_timeouts_classified_as_timeout() -> None:
    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "host_to":
            return {"status": "error", "code": ec.EXECUTION_TIMEOUT, "error": "host timeout"}
        if kw["code"] == "sandbox_to":
            return _err_env("Code execution exceeded 1s", code=ec.EXECUTION_TIMEOUT)
        return _ok_env("done")

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "to-kinds"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "host_to"},
                    {"op": "set", "cell": [0, 1, 0], "code": "sandbox_to"},
                    {"op": "set", "cell": [0, 2, 0], "code": "tail"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert res[0]["status"] == "timeout" and ec.EXECUTION_TIMEOUT in res[0]["error"]
        assert res[1]["status"] == "timeout" and "exceeded" in res[1]["error"]
        assert res[2]["status"] == "ok" and res[2]["result"] == "done"
    finally:
        mirror.shutdown()


def test_runner_unhandled_exception_publishes_internal_error_and_stays_alive() -> None:
    boom = [True]

    def flaky_exec(**kw: Any) -> Any:
        if boom[0]:
            boom[0] = False
            # Returning None makes _run_pass raise AttributeError outside _call_execute,
            # exercising _run_session's top-level guard without touching private attributes.
            return None
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=flaky_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "runner-guard"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
            session_id=sid,
        )
        r1, last1 = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert last1["running"] is False
        assert r1[0]["status"] == "error"
        assert ec.INTERNAL_ERROR in r1[0]["error"]

        # Runner stayed alive and handles the next pass cleanly
        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        r2, last2 = _collect_until(app, sid, after=1, count=1, until_idle=True)
        assert last2["running"] is False
        assert r2[0]["status"] == "ok" and r2[0]["result"] == "a"
    finally:
        mirror.shutdown()


def test_reset_failure_reports_every_cell_and_retries_next_pass() -> None:
    fail_reset = [True]

    def reset_fn(_sid: str) -> dict[str, Any]:
        if fail_reset[0]:
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "cannot reset now"}
        return {"status": "ok"}

    pool = _FakePool(reset_fn=reset_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "rst-fail"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                ],
                "reset": True,
            },
            session_id=sid,
        )
        r1, last1 = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert last1["running"] is False
        assert [(r["cell"], r["status"]) for r in r1] == [([0, 0, 0], "error"), ([0, 1, 0], "error")]
        assert all(ec.WORKER_POOL_BUSY in r["error"] and "cannot reset now" in r["error"] for r in r1)
        assert pool.exec_calls == []

        fail_reset[0] = False
        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        r2, _ = _collect_until(app, sid, after=r1[-1]["seq"], count=2, until_idle=True)
        assert [r["status"] for r in r2] == ["ok", "ok"]
        assert len(pool.reset_calls) == 2
        assert pool.exec_calls[0]["reset_to_init"] is False
    finally:
        mirror.shutdown()


def _three_cell_sync(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
        "ops": [
            {"op": "set", "cell": [0, 0, 0], "code": "a"},
            {"op": "set", "cell": [0, 1, 0], "code": "b"},
            {"op": "set", "cell": [0, 2, 0], "code": "c"},
        ],
    }
    body.update(extra)
    return body


def _pass_results_by_cell(results: list[dict[str, Any]], pass_id: int) -> dict[tuple[int, ...], dict[str, Any]]:
    return {tuple(r["cell"]): r for r in results if r["pass_id"] == pass_id}


def test_runner_exception_gives_every_later_cell_a_result() -> None:
    def exec_fn(**kw: Any) -> Any:
        # None is not an envelope, so _run_pass raises and _run_session's guard ends the pass.
        return None if kw["code"] == "b" else _ok_env(kw["code"])

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "guard-all-cells"
    try:
        _post_json(app, "/v1/session/sync", _three_cell_sync(), session_id=sid)
        res, last = _collect_until(app, sid, after=0, until_idle=True)
        assert last["running"] is False
        by_cell = _pass_results_by_cell(res, 1)
        assert sorted(by_cell) == [(0, 0, 0), (0, 1, 0), (0, 2, 0)]
        assert by_cell[(0, 1, 0)]["status"] == "error"
    finally:
        mirror.shutdown()


def test_unrun_infra_error_mid_pass_does_not_run_later_cells_without_it() -> None:
    # A busy pool never ran cell b, so its names are missing from the shared namespace. Running
    # cell c next would give it errors Excel never shows; the pass has to run b again first or stop.
    busy_once = [True]

    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "b" and busy_once[0]:
            busy_once[0] = False
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "busy"}
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "busy-mid-pass"
    try:
        _post_json(app, "/v1/session/sync", _three_cell_sync(), session_id=sid)
        res, last = _collect_until(app, sid, after=0, until_idle=True)
        assert last["running"] is False
        codes = [c["code"] for c in pool.exec_calls]
        first_b = codes.index("b")
        assert codes[first_b + 1 : first_b + 2] != ["c"], codes
        assert sorted(_pass_results_by_cell(res, 1)) == [(0, 0, 0), (0, 1, 0), (0, 2, 0)]
    finally:
        mirror.shutdown()


def test_skipped_cell_gets_next_seq_and_later_cells_still_run() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=0.05, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "skip-test"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [{"op": "set", "cell": [0, 1, 0], "code": "second"}],
            },
            session_id=sid,
        )
        res, last = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert last["running"] is False
        assert res[0] == {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "skipped"}
        assert res[1] == {"seq": 2, "pass_id": 1, "cell": [0, 1, 0], "status": "ok", "result": "second"}
    finally:
        mirror.shutdown()


# Unhappy path: limits, unknown_session, out_of_order, ring trimming, refill, and idle expiry


def test_mirror_limits_413_leaves_mirror_unchanged() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, max_mirror_cells=2, max_mirror_bytes=40, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    try:
        code, body, _ = _post_json(
            app,
            "/v1/session/sync",
            {"id": "lim-1", "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]]},
            session_id="too-big-init",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE and body["id"] == "lim-1"
        code, poll_rep, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id="too-big-init")
        assert code == 200 and poll_rep["status"] == "unknown_session"

        code, rep, _ = _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
            session_id="live-lim",
        )
        assert code == 200 and rep["status"] == "ok"
        _collect_until(app, "live-lim", after=0, count=1, until_idle=True)

        code, body, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c"},
                ],
            },
            session_id="live-lim",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE

        code, body, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x" * 50}]},
            session_id="live-lim",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE

        code, rep_ok, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "set", "cell": [0, 1, 0], "code": "ok"}]},
            session_id="live-lim",
        )
        assert code == 200 and rep_ok["status"] == "ok"
    finally:
        mirror.shutdown()


def test_unknown_session_on_sync_and_poll() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    try:
        delta = {"partial": True, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}], "run": True, "reset": True}
        code, rep, _ = _post_json(app, "/v1/session/sync", delta, session_id="missing")
        assert code == 200 and rep == {"status": "unknown_session", "pass_id": None, "started": False, "missing": []}
        assert mirror.session_status("missing") is None
        code, poll_rep, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id="missing")
        assert code == 200 and poll_rep["status"] == "unknown_session"
        assert pool.exec_calls == [] and pool.reset_calls == []
    finally:
        mirror.shutdown()


def test_partial_sync_with_misplaced_delete_or_move_is_out_of_order_and_changes_nothing() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "ooo-ops"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                ],
            },
            session_id=sid,
        )
        _collect_until(app, sid, after=0, count=2, until_idle=True)

        # Delete unknown, move unknown source, move onto occupied unmoved cell. Each request also carries
        # a valid set, init_script, run and reset, none of which may take effect.
        for bad_op in (
            {"op": "delete", "cell": [0, 9, 9]},
            {"op": "move", "from": [0, 9, 9], "to": [0, 8, 8]},
            {"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]},
        ):
            payload = {"partial": True, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "leaked"}, bad_op], "init_script": "leaked = 1", "run": True, "reset": True}
            code, rep, _ = _post_json(app, "/v1/session/sync", payload, session_id=sid)
            assert code == 200 and rep == {"status": "out_of_order", "pass_id": 1, "started": False, "missing": []}

        # Deltas carry no sequence number: the same empty one is accepted twice and starts nothing.
        for _idx in range(2):
            code, rep, _ = _post_json(app, "/v1/session/sync", {"partial": True}, session_id=sid)
            assert code == 200 and rep == {"status": "ok", "pass_id": 1, "started": False, "missing": []}

        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        res, _ = _collect_until(app, sid, after=2, count=2, until_idle=True)
        assert [(r["cell"], r["result"]) for r in res] == [([0, 0, 0], "a"), ([0, 1, 0], "b")]
        assert pool.reset_calls == []
    finally:
        mirror.shutdown()


@pytest.mark.parametrize("flag", [{}, {"partial": False}], ids=["omitted", "false"])
def test_result_ring_count_trim_and_refill_monotonic_seq(flag: dict[str, bool]) -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings, max_results=2)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "ring-count"
    try:
        # Run 2 cells (seq 1..2) without acknowledging them, then run again (seq 3..4) so count trimming drops seq 1..2.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                ],
            },
            session_id=sid,
        )

        def _first_pass_idle() -> bool:
            _code, rep, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
            return rep["status"] == "ok" and len(rep["results"]) == 2 and not rep["running"]

        wait_until(_first_pass_idle)

        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        # Nothing has been acknowledged, so after=0 goes out_of_order only because count trimming dropped older entries.
        wait_until(lambda: _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)[1]["status"] == "out_of_order")
        r_trim, _ = _collect_until(app, sid, after=2, count=2, until_idle=True)
        assert [r["seq"] for r in r_trim] == [3, 4]

        # A full snapshot on a live session drops cell [0, 1, 0], clears ring/trim and continues seq monotonically (5)
        snapshot = {**flag, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "fresh"}]}
        code, rep_refill, _ = _post_json(app, "/v1/session/sync", snapshot, session_id=sid)
        assert code == 200 and rep_refill == {"status": "ok", "pass_id": 3, "started": True, "missing": []}
        r_refill, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [(r["seq"], r["result"]) for r in r_refill] == [(5, "fresh")]

        # Resending the identical snapshot still starts a pass.
        code, rep_again, _ = _post_json(app, "/v1/session/sync", snapshot, session_id=sid)
        assert code == 200 and rep_again == {"status": "ok", "pass_id": 4, "started": True, "missing": []}
    finally:
        mirror.shutdown()


def test_result_ring_byte_trim_and_ack_trim() -> None:
    pool = _FakePool(exec_fn=lambda **kw: _ok_env(kw["code"] * 10))
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    # Each result is 12 bytes ("aaaaaaaaaa"), so max_result_bytes=20 fits 1 entry and trims older ones
    mirror = _make_mirror(pool, settings, max_results=100, max_result_bytes=20)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "ring-bytes"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c"},
                ],
            },
            session_id=sid,
        )
        # seq 2 byte-trims seq 1, so after=0 becomes out_of_order.
        wait_until(lambda: _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)[1]["status"] == "out_of_order")
        # seq 2 now exists, so after=1 goes stale only once seq 3 byte-trims seq 2.
        wait_until(lambda: _post_json(app, "/v1/session/results", {"after": 1}, session_id=sid)[1]["status"] == "out_of_order")
        res, _ = _collect_until(app, sid, after=2, count=1, until_idle=True)
        assert [(r["seq"], r["result"]) for r in res] == [(3, "c" * 10)]

        # Acknowledging after=3 drops seq 3 from the ring so polling after=2 now gets out_of_order
        code, ack_rep, _ = _post_json(app, "/v1/session/results", {"after": 3}, session_id=sid)
        assert code == 200 and ack_rep["status"] == "ok" and ack_rep["results"] == []
        code, after_ack, _ = _post_json(app, "/v1/session/results", {"after": 2}, session_id=sid)
        assert code == 200 and after_ack["status"] == "out_of_order"
    finally:
        mirror.shutdown()


def test_poll_after_ahead_of_next_seq_returns_out_of_order() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=30.0)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "stale-after"
    try:
        # Simulate service restart: client sends a full snapshot to a fresh mirror (next_seq restarts at 1)
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "fresh"}]},
            session_id=sid,
        )
        # Polling with stale pre-restart after=500 returns out_of_order immediately instead of hanging 30s
        code, rep, _ = _post_json(app, "/v1/session/results", {"after": 500}, session_id=sid)
        assert code == 200 and rep["status"] == "out_of_order" and rep["results"] == []

        # Resetting after=0 retrieves the new result
        res, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [(r["seq"], r["result"]) for r in res] == [(1, "fresh")]
    finally:
        mirror.shutdown()


def test_idle_expiry_drops_session_and_stops_runner() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=0.5, results_poll_sec=0.5, mirror_idle_sec=0.12)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "idle-sess"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "hi"}]},
            session_id=sid,
        )
        _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert mirror.session_status(sid) is not None

        wait_until(lambda: mirror.session_status(sid) is None and not _runner_thread_alive(sid))

        code, rep, _ = _post_json(app, "/v1/session/sync", {"partial": True}, session_id=sid)
        assert code == 200 and rep["status"] == "unknown_session"
    finally:
        mirror.shutdown()


def test_poll_semaphore_isolates_sync_and_execute_and_gates_excess_polls() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.15, mirror_idle_sec=60.0)
    mirror = _make_mirror(pool, settings)
    main_sem = threading.Semaphore(2)
    poll_sem = threading.Semaphore(1)
    app = create_wsgi_app(
        settings,
        execute_fn=lambda **_kw: _ok_env(7),
        semaphore=main_sem,
        poll_semaphore=poll_sem,
        mirror=mirror,
    )
    sid = "poll-iso"
    poll_result: list[tuple[int, dict[str, Any]]] = []

    def _run_poll() -> None:
        code, body, _ = _post_json(app, "/v1/session/results", {"after": 1}, session_id=sid)
        poll_result.append((code, body))

    try:
        assert results_poll_permits(settings) == 32
        _post_json(
            app,
            "/v1/session/sync",
            {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
            session_id=sid,
        )
        _collect_until(app, sid, after=0, count=1, until_idle=True)

        t1 = threading.Thread(target=_run_poll)
        t1.start()
        wait_until(lambda: (st := mirror.session_status(sid)) is not None and st.active_polls == 1)

        # While every poll_semaphore slot is occupied, /v1/execute and /v1/session/sync still return 200 OK
        code_exec, rep_exec, _ = _post_json(app, "/v1/execute", {"code": "1+1"})
        assert code_exec == 200 and rep_exec["result"] == 7
        code_sync, rep_sync, _ = _post_json(app, "/v1/session/sync", {"partial": True}, session_id=sid)
        assert code_sync == 200 and rep_sync["status"] == "ok"

        t1.join(timeout=3.0)
        assert not t1.is_alive()
        assert poll_result[0][0] == 200 and poll_result[0][1]["results"] == []

        # Hold poll_semaphore directly to verify excess polls are deterministically gated with 503
        assert poll_sem.acquire(blocking=False)
        try:
            code_busy, rep_busy, _ = _post_json(app, "/v1/session/results", {"after": 1}, session_id=sid)
            assert code_busy == 503 and rep_busy["code"] == ec.WORKER_POOL_BUSY
            code_sync2, rep_sync2, _ = _post_json(app, "/v1/session/sync", {"partial": True}, session_id=sid)
            assert code_sync2 == 200 and rep_sync2["status"] == "ok"
        finally:
            poll_sem.release()
    finally:
        mirror.shutdown()


def test_http_validation_auth_session_id_and_code_limits() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, api_key="top-secret", max_code_chars=64, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    auth = {"Authorization": "Bearer top-secret"}
    try:
        code, body, _ = _post_json(app, "/v1/session/sync", {}, session_id="s1")
        assert code == 401 and body["code"] == ec.UNAUTHORIZED
        code, body, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id="s1")
        assert code == 401 and body["code"] == ec.UNAUTHORIZED

        for path, payload in (("/v1/session/sync", {}), ("/v1/session/results", {"after": 0})):
            code, body, _ = _post_json(app, path, payload, session_id=None, headers=auth)
            assert code == 400 and body["code"] == ec.BAD_REQUEST_BODY
            code, body, _ = _post_json(app, path, payload, session_id="", headers=auth)
            assert code == 400 and body["code"] == ec.BAD_REQUEST_BODY
            code, body, _ = _post_json(app, path, payload, session_id="foo:init", headers=auth)
            assert code == 400 and body["code"] == ec.INVALID_SESSION_ID
            code, body, _ = _post_json(app, path, payload, session_id="isolated:abc", headers=auth)
            assert code == 400 and body["code"] == ec.INVALID_SESSION_ID

        code, body, _ = _post_json(app, "/v1/session/sync", {"ops": [{"op": "nope"}]}, session_id="s1", headers=auth)
        assert code == 400 and body["code"] == ec.BAD_CELL_OP
        code, body, _ = _post_json(app, "/v1/session/sync", {"cells": [[0, 2, 0], [0, 1, 0]]}, session_id="s1", headers=auth)
        assert code == 400 and body["code"] == ec.CELLS_NOT_SORTED
        code, _hdrs, raw = _wsgi_call(app, "POST", "/v1/session/sync", query="session_id=s1", body=b"{bad json", headers=auth)
        assert code == 400 and json.loads(raw)["code"] == ec.BAD_REQUEST_BODY

        code, body, _ = _post_json(
            app,
            "/v1/session/sync",
            {"id": "c1", "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x" * 65}]},
            session_id="s1",
            headers=auth,
        )
        assert code == 400 and body["code"] == ec.CODE_TOO_LARGE and body["id"] == "c1"
        code, body, _ = _post_json(
            app,
            "/v1/session/sync",
            {"id": "c2", "init_script": "y" * 65},
            session_id="s1",
            headers=auth,
        )
        assert code == 400 and body["code"] == ec.CODE_TOO_LARGE and body["id"] == "c2"

        code, hdrs, _ = _wsgi_call(app, "GET", "/v1/session/sync", query="session_id=s1", headers=auth)
        assert code == 405 and hdrs["allow"] == "POST"
    finally:
        mirror.shutdown()


def test_graceful_shutdown_wakes_polls_stops_runners_and_returns_503() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=30.0, mirror_idle_sec=60.0)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "shut-sess"
    poll_out: list[tuple[int, dict[str, Any]]] = []

    _post_json(
        app,
        "/v1/session/sync",
        {"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
        session_id=sid,
    )
    _collect_until(app, sid, after=0, count=1, until_idle=True)

    def _wait_poll() -> None:
        code, body, _ = _post_json(app, "/v1/session/results", {"id": "p-shut", "after": 1}, session_id=sid)
        poll_out.append((code, body))

    t = threading.Thread(target=_wait_poll)
    t.start()
    wait_until(lambda: (st := mirror.session_status(sid)) is not None and st.active_polls == 1)

    mirror.shutdown(wait=True, timeout=3.0)
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert mirror.session_status(sid) is None
    assert not _runner_thread_alive(sid)
    assert poll_out == [(200, {"id": "p-shut", "status": "ok", "pass_id": 1, "running": False, "results": []})]

    code, body, _ = _post_json(app, "/v1/session/sync", {"id": "s-after"}, session_id=sid)
    assert code == 503 and body["code"] == ec.SERVICE_SHUTDOWN and body["id"] == "s-after"
    code, body, _ = _post_json(app, "/v1/session/results", {"id": "r-after", "after": 0}, session_id=sid)
    assert code == 503 and body["code"] == ec.SERVICE_SHUTDOWN and body["id"] == "r-after"


def test_empty_first_cell_still_resets_namespace_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=2.0, results_poll_sec=1.0, mirror_idle_sec=60.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "empty-first-reset"
    try:
        code, rep1, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = 5; x"},
                    {"op": "set", "cell": [0, 1, 0], "code": "1"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep1["status"] == "ok"
        res1, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert [(r["cell"], r["status"], r["result"]) for r in res1] == [([0, 0, 0], "ok", 5), ([0, 1, 0], "ok", 1)]

        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": ""},
                    {"op": "set", "cell": [0, 1, 0], "code": "x"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep2["status"] == "ok" and rep2["started"] is True
        res2, _ = _collect_until(app, sid, after=2, count=2, until_idle=True)
        by_cell = {tuple(r["cell"]): r for r in res2}
        assert by_cell[(0, 1, 0)]["status"] == "error"
    finally:
        mirror.shutdown()


def test_buffered_results_follow_order_preserving_move() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "move-ring"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "A"},
                    {"op": "set", "cell": [0, 2, 0], "code": "B"},
                ],
            },
            session_id=sid,
        )

        def _done_unacked() -> bool:
            _code, rep, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
            return rep["status"] == "ok" and len(rep["results"]) == 2 and not rep["running"]

        wait_until(_done_unacked)

        code, rep_move, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "move", "from": [0, 2, 0], "to": [0, 3, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep_move["status"] == "ok" and rep_move["started"] is False

        code, poll_rep, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
        assert code == 200 and poll_rep["status"] == "ok"
        assert [(r["cell"], r["result"]) for r in poll_rep["results"]] == [([0, 0, 0], "A"), ([0, 3, 0], "B")]
    finally:
        mirror.shutdown()


def test_large_results_do_not_wedge_later_syncs() -> None:
    pool = _FakePool(exec_fn=lambda **_kw: _ok_env("a" * 798))
    settings = ComputeSettings(workers=1, max_mirror_bytes=1024, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings, max_result_bytes=10**6)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "large-results"
    try:
        code, rep1, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep1["status"] == "ok"
        _collect_until(app, sid, after=0, count=2, until_idle=True)

        code, rep2, _ = _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        assert code == 200 and rep2["status"] == "ok" and rep2["started"] is True
    finally:
        mirror.shutdown()


def test_restarted_pass_keeps_unseen_dependency_wait() -> None:
    pool = _FakePool(exec_fn=lambda **kw: _ok_env(json.loads(kw["data_json"]) if kw["code"] == "B" else "newA"))
    settings = ComputeSettings(workers=1, cell_wait_sec=30.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "restart-dep-wait"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "A"},
                    {"op": "set", "cell": [0, 1, 0], "code": "B", "data": "oldA", "waits_on": [[0, 0, 0]], "seen": 0},
                ],
            },
            session_id=sid,
        )
        res1, _ = _collect_until(app, sid, after=0, count=1)
        assert [(r["cell"], r["result"]) for r in res1] == [([0, 0, 0], "newA")]

        code, rep2, _ = _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        assert code == 200 and rep2["status"] == "ok" and rep2["started"] is True
        res2, _ = _collect_until(app, sid, after=1, count=1)
        assert [(r["cell"], r["result"]) for r in res2] == [([0, 0, 0], "newA")]

        code, poll_wait, _ = _post_json(app, "/v1/session/results", {"after": 2}, session_id=sid)
        assert code == 200 and poll_wait["status"] == "ok" and poll_wait["results"] == []

        code, rep3, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 1, 0], "code": "B", "data": "newA", "waits_on": [[0, 0, 0]], "seen": 2},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep3["status"] == "ok"
        res3, _ = _collect_until(app, sid, after=2, count=1, until_idle=True)
        assert [(r["cell"], r["result"]) for r in res3] == [([0, 1, 0], "newA")]
    finally:
        mirror.shutdown()


@pytest.mark.parametrize("oversized", ["", "A", "B"])
def test_lost_kernel_mid_pass_reruns_pass_once(oversized: str) -> None:
    b_calls = 0
    gen = 1

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal b_calls, gen
        if kw["code"] == "B":
            b_calls += 1
            if b_calls == 1:
                gen += 1
        if kw["code"] == oversized and b_calls <= 1:
            return {"status": "error", "code": ec.RESULT_TOO_LARGE, "error": "frame too large", "namespace_gen": gen}
        return {**_ok_env(kw["code"]), "namespace_gen": gen}

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = f"lost-kernel-{oversized}"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "A"},
                    {"op": "set", "cell": [0, 1, 0], "code": "B"},
                    {"op": "set", "cell": [0, 2, 0], "code": "C"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=4, until_idle=True)
        assert [r["cell"] for r in res] == [[0, 0, 0], [0, 0, 0], [0, 1, 0], [0, 2, 0]]
        assert [c["code"] for c in pool.exec_calls] == ["A", "B", "A", "B", "C"]
    finally:
        mirror.shutdown()


def test_explicit_reset_mid_pass_reruns_pass_once() -> None:
    ns: dict[str, int] = {}
    has_ns = False
    gen = 0
    in_cell1 = threading.Event()
    reset_started = threading.Event()
    cell1_done = threading.Event()
    reset_done = threading.Event()
    reset_reply: list[tuple[int, dict[str, Any]]] = []
    cell1_calls = 0

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal has_ns, gen, cell1_calls
        code = kw["code"]
        if code == "x + y" and not reset_done.is_set():
            assert reset_done.wait(timeout=5.0)
        created = not has_ns
        if created:
            gen += 1
        has_ns = True
        if kw["reset_to_init"] and not created:
            ns.clear()
        if code == "x = 1":
            ns["x"] = 1
            env = _ok_env(1)
        elif code == "y = 2":
            cell1_calls += 1
            if cell1_calls == 1:
                in_cell1.set()
                assert reset_started.wait(timeout=5.0)
            ns["y"] = 2
            if cell1_calls == 1:
                cell1_done.set()
            env = _ok_env(2)
        else:
            if "x" not in ns or "y" not in ns:
                env = _err_env("name 'x' is not defined")
            else:
                env = _ok_env(ns["x"] + ns["y"])
        env["namespace_gen"] = gen
        return env

    def _reset(_sid: str) -> dict[str, Any]:
        nonlocal has_ns
        reset_started.set()
        assert cell1_done.wait(timeout=5.0)
        ns.clear()
        has_ns = False
        reset_done.set()
        return {"status": "ok"}

    pool = _FakePool(exec_fn=_exec, reset_fn=_reset)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, reset_fn=pool.reset_session, mirror=mirror)
    sid = "explicit-reset-mid-pass"

    def _send_reset() -> None:
        code, body, _ = _post_json(app, "/v1/session/reset", {}, session_id=sid)
        reset_reply.append((code, body))

    reset_thread = threading.Thread(target=_send_reset)
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = 1"},
                    {"op": "set", "cell": [0, 1, 0], "code": "y = 2"},
                    {"op": "set", "cell": [0, 2, 0], "code": "x + y"},
                ],
            },
            session_id=sid,
        )
        assert in_cell1.wait(timeout=5.0)
        reset_thread.start()
        res, _ = _collect_until(app, sid, after=0, count=5, until_idle=True)
        reset_thread.join(timeout=5.0)
        assert reset_reply == [(200, {"status": "ok"})]
        assert [r["status"] for r in res] == ["ok", "ok", "ok", "ok", "ok"]
        assert [(r["cell"], r["result"]) for r in res] == [
            ([0, 0, 0], 1),
            ([0, 1, 0], 2),
            ([0, 0, 0], 1),
            ([0, 1, 0], 2),
            ([0, 2, 0], 3),
        ]
        assert [c["code"] for c in pool.exec_calls] == ["x = 1", "y = 2", "x + y", "x = 1", "y = 2", "x + y"]
        assert pool.exec_calls[3]["reset_to_init"] is True
    finally:
        reset_started.set()
        cell1_done.set()
        reset_done.set()
        if reset_thread.is_alive():
            reset_thread.join(timeout=5.0)
        mirror.shutdown()


def test_namespace_gen_change_mid_pass_reruns_at_most_once() -> None:
    gen = 0

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal gen
        gen += 1
        return {**_ok_env(kw["code"]), "namespace_gen": gen}

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "ns-created-once"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "A"},
                    {"op": "set", "cell": [0, 1, 0], "code": "B"},
                    {"op": "set", "cell": [0, 2, 0], "code": "C"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=4, until_idle=True)
        assert [r["result"] for r in res] == ["A", "A", "B", "C"]
        assert [c["code"] for c in pool.exec_calls] == ["A", "B", "A", "B", "C"]
    finally:
        mirror.shutdown()


def test_empty_first_cell_session_reset_on_second_does_not_rerun() -> None:
    def _exec(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "":
            body = dumps_response({"status": "error", "code": ec.MISSING_CODE, "error": "Missing or invalid 'code' parameter", "stdout": ""})
            return {"id": None, "status": "error", "result_json": body, "namespace_gen": 1}
        return {**_ok_env(kw["code"]), "namespace_gen": 2}

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "empty-first-no-rerun"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": ""},
                    {"op": "set", "cell": [0, 1, 0], "code": "A"},
                    {"op": "set", "cell": [0, 2, 0], "code": "B"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert [c["code"] for c in pool.exec_calls] == ["", "A", "B"]
        assert [(r["cell"], r["status"]) for r in res] == [([0, 0, 0], "error"), ([0, 1, 0], "ok"), ([0, 2, 0], "ok")]
    finally:
        mirror.shutdown()


def test_host_kill_first_cell_session_reset_on_second_does_not_rerun() -> None:
    def _exec(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "hang":
            return {"status": "error", "code": ec.EXECUTION_TIMEOUT, "error": "Execution exceeded maximum timeout of 3 seconds."}
        return {**_ok_env(99), "namespace_gen": 2}

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "host-kill-first-no-rerun"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "hang"},
                    {"op": "set", "cell": [0, 1, 0], "code": "99"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert [c["code"] for c in pool.exec_calls] == ["hang", "99"]
        assert [(r["cell"], r["status"]) for r in res] == [([0, 0, 0], "timeout"), ([0, 1, 0], "ok")]
        assert res[1]["result"] == 99
    finally:
        mirror.shutdown()


def test_excess_results_poll_returns_503_without_waiting() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, results_poll_sec=30.0)
    mirror = _make_mirror(pool, settings)
    poll_sem = threading.Semaphore(1)
    app = create_wsgi_app(settings, poll_semaphore=poll_sem, mirror=mirror)
    reply: list[tuple[int, dict[str, Any]]] = []

    def _poll() -> None:
        code, body, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id="unknown-poll")
        reply.append((code, body))

    assert poll_sem.acquire(blocking=False)
    t = threading.Thread(target=_poll)
    try:
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert len(reply) == 1
        assert reply[0][0] == 503 and reply[0][1]["code"] == ec.WORKER_POOL_BUSY
    finally:
        poll_sem.release()
        t.join(timeout=5.0)
        mirror.shutdown()


def test_lone_surrogate_code_syncs_without_500() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "surrogate-cell"
    try:
        raw_body = b'{"cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "\\ud800"}]}'
        code, _hdrs, raw = _wsgi_call(app, "POST", "/v1/session/sync", query=f"session_id={sid}", body=raw_body)
        body = json.loads(raw.decode("utf-8"))
        assert code == 200 and body["status"] == "ok"
        res, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert len(res) == 1 and res[0]["cell"] == [0, 0, 0]
    finally:
        mirror.shutdown()


def test_empty_mirror_reset_reports_running_until_done() -> None:
    release = threading.Event()

    def _blocking_reset(_sid: str) -> dict[str, Any]:
        release.wait(timeout=5.0)
        return {"status": "ok"}

    pool = _FakePool(reset_fn=_blocking_reset)
    settings = ComputeSettings(workers=1, results_poll_sec=0.05)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "empty-reset-running"
    try:
        code, rep, _ = _post_json(app, "/v1/session/sync", {"cells": [], "reset": True}, session_id=sid)
        assert code == 200 and rep["status"] == "ok"
        wait_until(lambda: bool(pool.reset_calls))

        code, poll_busy, _ = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
        assert code == 200 and poll_busy["status"] == "ok" and poll_busy["running"] is True

        release.set()
        wait_until(lambda: not _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)[1]["running"])
    finally:
        release.set()
        mirror.shutdown()


def test_evicted_runner_drains_before_reconnected_session_executes() -> None:
    old_entered = threading.Event()
    old_release = threading.Event()
    events: list[tuple[str, str]] = []
    ev_lock = threading.Lock()

    def _exec(**kw: Any) -> dict[str, Any]:
        code = kw["code"]
        with ev_lock:
            events.append(("exec_start", code))
        if code == "old":
            old_entered.set()
            assert old_release.wait(timeout=5.0)
        with ev_lock:
            events.append(("exec_end", code))
        return _ok_env(code)

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.2, mirror_idle_sec=10.0)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "evict-drain-exec"
    try:
        code, rep1, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "old"},
                    {"op": "set", "cell": [0, 1, 0], "code": "old2"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep1["status"] == "ok"
        assert old_entered.wait(timeout=5.0)

        with mirror._lock:
            old_sess = mirror._sessions[sid]
            with old_sess.cond:
                old_sess.last_poll = time.monotonic() - 100.0
        mirror._evict_idle_sessions()
        assert mirror.session_status(sid) is None

        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0]],
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "new"}],
            },
            session_id=sid,
        )
        assert code == 200 and rep2["status"] == "ok"
        wait_until(lambda: (st := mirror.session_status(sid)) is not None and st.runner_alive)
        # Wait briefly while the old runner is still blocked; the new runner must not touch the pool yet.
        time.sleep(0.05)
        with pool.lock:
            assert [c["code"] for c in pool.exec_calls] == ["old"]
            assert pool.reset_calls == []

        old_release.set()
        res, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [r["result"] for r in res] == ["new"]
        assert [c["code"] for c in pool.exec_calls] == ["old", "new"]
        assert events == [("exec_start", "old"), ("exec_end", "old"), ("exec_start", "new"), ("exec_end", "new")]
    finally:
        old_release.set()
        mirror.shutdown()


def test_evicted_runner_blocked_in_reset_drains_before_reconnected_session() -> None:
    reset_entered = threading.Event()
    reset_release = threading.Event()
    events: list[tuple[str, str]] = []
    ev_lock = threading.Lock()

    def _reset(session_id: str) -> dict[str, Any]:
        with ev_lock:
            events.append(("reset_start", session_id))
        reset_entered.set()
        assert reset_release.wait(timeout=5.0)
        with ev_lock:
            events.append(("reset_end", session_id))
        return {"status": "ok"}

    def _exec(**kw: Any) -> dict[str, Any]:
        code = kw["code"]
        with ev_lock:
            events.append(("exec_start", code))
        with ev_lock:
            events.append(("exec_end", code))
        return _ok_env(code)

    pool = _FakePool(exec_fn=_exec, reset_fn=_reset)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.2, mirror_idle_sec=10.0)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "evict-drain-reset"
    try:
        code, rep1, _ = _post_json(
            app,
            "/v1/session/sync",
            {"cells": [], "reset": True},
            session_id=sid,
        )
        assert code == 200 and rep1["status"] == "ok"
        assert reset_entered.wait(timeout=5.0)

        with mirror._lock:
            old_sess = mirror._sessions[sid]
            with old_sess.cond:
                old_sess.last_poll = time.monotonic() - 100.0
        mirror._evict_idle_sessions()
        assert mirror.session_status(sid) is None

        code, rep2, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0]],
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "after_reset"}],
            },
            session_id=sid,
        )
        assert code == 200 and rep2["status"] == "ok"
        wait_until(lambda: (st := mirror.session_status(sid)) is not None and st.runner_alive)
        time.sleep(0.05)
        with pool.lock:
            assert pool.exec_calls == []
            assert pool.reset_calls == [sid]

        reset_release.set()
        res, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [r["result"] for r in res] == ["after_reset"]
        assert pool.reset_calls == [sid]
        assert events == [("reset_start", sid), ("reset_end", sid), ("exec_start", "after_reset"), ("exec_end", "after_reset")]
    finally:
        reset_release.set()
        mirror.shutdown()


def test_shutdown_waits_for_evicted_draining_runner() -> None:
    exec_entered = threading.Event()
    exec_release = threading.Event()

    def _exec(**kw: Any) -> dict[str, Any]:
        exec_entered.set()
        assert exec_release.wait(timeout=5.0)
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.2, mirror_idle_sec=10.0)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "shutdown-evicted-runner"
    shut_done = threading.Event()
    shut_thread: threading.Thread | None = None
    try:
        code, rep, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0]],
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "slow"}],
            },
            session_id=sid,
        )
        assert code == 200 and rep["status"] == "ok"
        assert exec_entered.wait(timeout=5.0)

        with mirror._lock:
            old_sess = mirror._sessions[sid]
            with old_sess.cond:
                old_sess.last_poll = time.monotonic() - 100.0
        mirror._evict_idle_sessions()
        assert mirror.session_status(sid) is None

        def _shut() -> None:
            mirror.shutdown(wait=True, timeout=5.0)
            shut_done.set()

        shut_thread = threading.Thread(target=_shut, daemon=True)
        shut_thread.start()
        assert not shut_done.wait(timeout=0.05)

        exec_release.set()
        assert shut_done.wait(timeout=5.0)
        shut_thread.join(timeout=5.0)
        assert not shut_thread.is_alive()
        assert not _runner_thread_alive(sid)
    finally:
        exec_release.set()
        if shut_thread is not None:
            shut_thread.join(timeout=5.0)
        mirror.shutdown()


@pytest.mark.parametrize("reset_per_pass", [True, False])
def test_mid_pass_session_reset_rearms_reset_to_init(monkeypatch: pytest.MonkeyPatch, reset_per_pass: bool) -> None:
    monkeypatch.setattr(formula_mirror, "reset_namespace_per_pass", reset_per_pass)
    cell1_calls = 0

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal cell1_calls
        env = _ok_env(kw["code"])
        if kw["code"] == "y = 2; y":
            cell1_calls += 1
            if cell1_calls == 1:
                env["namespace_gen"] = 2
        return env

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = f"mid-pass-rearm-{reset_per_pass}"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = 1; x"},
                    {"op": "set", "cell": [0, 1, 0], "code": "y = 2; y"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert [r["status"] for r in res] == ["ok", "ok", "ok"]
        assert [(c["code"], c["reset_to_init"]) for c in pool.exec_calls] == [
            ("x = 1; x", reset_per_pass),
            ("y = 2; y", False),
            ("x = 1; x", reset_per_pass),
            ("y = 2; y", False),
        ]
    finally:
        mirror.shutdown()


def test_reply_less_timeout_keeps_reset_to_init_armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formula_mirror, "reset_namespace_per_pass", True)
    c0_calls = 0
    c1_calls = 0

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal c0_calls, c1_calls
        code = kw["code"]
        if code == "c1":
            c1_calls += 1
            if c1_calls == 1:
                return {**_ok_env("c1"), "namespace_gen": 2}
        if code == "c0":
            c0_calls += 1
            if c0_calls == 2:
                return {
                    "status": "error",
                    "code": ec.EXECUTION_TIMEOUT,
                    "error": "Execution exceeded maximum timeout of 3 seconds.",
                }
        return _ok_env(code)

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "reply-less-timeout-reset-to-init"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "c0"},
                    {"op": "set", "cell": [0, 1, 0], "code": "c1"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert [r["status"] for r in res] == ["ok", "timeout", "ok"]
        assert [(c["code"], c["reset_to_init"]) for c in pool.exec_calls] == [
            ("c0", True),
            ("c1", False),
            ("c0", True),
            ("c1", True),
        ]
    finally:
        mirror.shutdown()


def test_reset_then_interleaved_execute_mid_pass_reruns_pass_once_real_pool(real_pool: FormulaProcessPool) -> None:
    """An interleaved /v1/execute after /v1/session/reset consumes namespace_created, yet namespace_gen triggers rerun."""
    settings = ComputeSettings(workers=1, cell_wait_sec=30.0, results_poll_sec=1.0, mirror_idle_sec=60.0)
    mirror = _make_mirror(real_pool, settings)
    app = create_wsgi_app(settings, execute_fn=real_pool.execute, reset_fn=real_pool.reset_session, mirror=mirror)
    sid = "reset-interleave-gen-real"
    try:
        # Start with cell 2 and cell 3 missing so the runner pauses after cell 1 while we reset and run /v1/execute.
        code, _, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0], [0, 3, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = 1; x"},
                    {"op": "set", "cell": [0, 1, 0], "code": "y = 2; y"},
                ],
            },
            session_id=sid,
        )
        assert code == 200
        first2, _ = _collect_until(app, sid, after=0, count=2)
        assert [(r["cell"], r["status"], r["result"]) for r in first2] == [
            ([0, 0, 0], "ok", 1),
            ([0, 1, 0], "ok", 2),
        ]

        reset_code, reset_body, _ = _post_json(app, "/v1/session/reset", {}, session_id=sid)
        assert reset_code == 200 and reset_body["status"] == "ok"

        exec_code, exec_body, _ = _post_json(app, "/v1/execute", {"code": "z = 99\nresult = z", "mode": "shared"}, session_id=sid)
        assert exec_code == 200 and exec_body["status"] == "ok" and exec_body["result"] == 99

        sync_code, _, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 2, 0], "code": "x + y"},
                    {"op": "set", "cell": [0, 3, 0], "code": "x * 10"},
                ],
            },
            session_id=sid,
        )
        assert sync_code == 200
        tail, last = _collect_until(app, sid, after=2, count=4, until_idle=True)
        assert last["running"] is False
        assert [(r["cell"], r["status"], r["result"]) for r in tail] == [
            ([0, 0, 0], "ok", 1),
            ([0, 1, 0], "ok", 2),
            ([0, 2, 0], "ok", 3),
            ([0, 3, 0], "ok", 10),
        ]
    finally:
        mirror.shutdown()


def test_oversized_first_cell_disarms_reset_to_init_for_second_cell() -> None:
    """An oversized first-cell reply already applied reset_to_init; cell 2 must keep the names cell 1 set."""
    ns: dict[str, int] = {}

    def _exec(**kw: Any) -> dict[str, Any]:
        if kw["reset_to_init"]:
            ns.clear()
        if kw["code"] == "x = 1; 'a' * 70_000_000":
            ns["x"] = 1
            return {"status": "error", "code": ec.RESULT_TOO_LARGE, "error": "frame too large", "namespace_gen": 1}
        if "x" not in ns:
            return _err_env("name 'x' is not defined")
        return _ok_env(ns["x"] + 1)

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "oversized-first-cell"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x = 1; 'a' * 70_000_000"},
                    {"op": "set", "cell": [0, 1, 0], "code": "x + 1"},
                ],
            },
            session_id=sid,
        )
        res, _ = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert res[0]["status"] == "error" and ec.RESULT_TOO_LARGE in res[0]["error"]
        assert res[1]["status"] == "ok" and res[1]["result"] == 2
        assert [(c["code"], c["reset_to_init"]) for c in pool.exec_calls] == [
            ("x = 1; 'a' * 70_000_000", True),
            ("x + 1", False),
        ]
    finally:
        mirror.shutdown()


def test_pool_execute_exception_stops_pass_as_unrun() -> None:
    def _exec(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "c0":
            raise RuntimeError("pool exploded")
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "pool-exc-unrun"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "c0"},
                    {"op": "set", "cell": [0, 1, 0], "code": "c1"},
                ],
            },
            session_id=sid,
        )
        res, last = _collect_until(app, sid, after=0, count=2, until_idle=True)
        assert last["running"] is False
        assert [c["code"] for c in pool.exec_calls] == ["c0"]
        assert [(r["cell"], r["status"]) for r in res] == [([0, 0, 0], "error"), ([0, 1, 0], "error")]
        assert all(ec.INTERNAL_ERROR in r["error"] for r in res)
    finally:
        mirror.shutdown()


@pytest.mark.parametrize("separate_move", [False, True])
def test_deleted_row_leaves_no_changed_wait_for_moved_cell(separate_move: bool) -> None:
    s_entered = threading.Event()
    release_s = threading.Event()
    first_s = True

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal first_s
        if kw["code"] == "s":
            if first_s:
                first_s = False
            else:
                s_entered.set()
                release_s.wait(timeout=10.0)
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=30.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = f"deleted-row-wait-{int(separate_move)}"
    # When the move arrives in a second sync (insert row at 0), row 0 (a) moves into deleted row 1.
    d_dep = [0, 0, 0] if separate_move else [0, 2, 0]
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0], [0, 3, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b1"},
                    {"op": "set", "cell": [0, 2, 0], "code": "s"},
                    {"op": "set", "cell": [0, 3, 0], "code": "d", "waits_on": [d_dep], "seen": 0},
                ],
            },
            session_id=sid,
        )
        res1_head, _ = _collect_until(app, sid, after=0, count=3, max_polls=4)
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 3, 0], "code": "d", "waits_on": [d_dep], "seen": res1_head[-1]["seq"]}],
            },
            session_id=sid,
        )
        res1_tail, last1 = _collect_until(app, sid, after=res1_head[-1]["seq"], count=1, until_idle=True, max_polls=4)
        assert last1["running"] is False
        after1 = res1_tail[-1]["seq"]

        # Edit b and record that d has already seen all pass-1 results. Pass 2 runs a and b2
        # (marking [0,1,0] changed at seq 6), then blocks inside s before reaching d.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 1, 0], "code": "b2"},
                    {"op": "set", "cell": [0, 3, 0], "code": "d", "waits_on": [d_dep], "seen": after1},
                ],
            },
            session_id=sid,
        )
        assert s_entered.wait(timeout=5.0)
        res2, _ = _collect_until(app, sid, after=after1, count=2, max_polls=4)
        after2 = res2[-1]["seq"]
        assert [(r["cell"], r["result"]) for r in res2] == [([0, 0, 0], "a"), ([0, 1, 0], "b2")]

        if separate_move:
            code, rep_del, _ = _post_json(
                app,
                "/v1/session/sync",
                {"partial": True, "ops": [{"op": "delete", "cell": [0, 1, 0]}]},
                session_id=sid,
            )
            assert code == 200 and rep_del["status"] == "ok"
            code, rep_mov, _ = _post_json(
                app,
                "/v1/session/sync",
                {
                    "partial": True,
                    "ops": [
                        {"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]},
                        {"op": "move", "from": [0, 2, 0], "to": [0, 3, 0]},
                        {"op": "move", "from": [0, 3, 0], "to": [0, 4, 0]},
                    ],
                },
                session_id=sid,
            )
            assert code == 200 and rep_mov["status"] == "ok"
            expected_pass_id = rep_mov["pass_id"]
            expected_cells = [[0, 1, 0], [0, 3, 0], [0, 4, 0]]
        else:
            code, rep_del, _ = _post_json(
                app,
                "/v1/session/sync",
                {
                    "partial": True,
                    "ops": [
                        {"op": "delete", "cell": [0, 1, 0]},
                        {"op": "move", "from": [0, 2, 0], "to": [0, 1, 0]},
                        {"op": "move", "from": [0, 3, 0], "to": [0, 2, 0]},
                    ],
                },
                session_id=sid,
            )
            assert code == 200 and rep_del["status"] == "ok"
            expected_pass_id = rep_del["pass_id"]
            expected_cells = [[0, 0, 0], [0, 1, 0], [0, 2, 0]]

        release_s.set()
        # With cell_wait_sec=30.0 and at most 4 * 0.5s of polling, the polls run out long before cell_wait_sec if d waits.
        res3, last3 = _collect_until(app, sid, after=after2, count=3, until_idle=True, max_polls=4)
        assert last3["running"] is False
        assert [(r["pass_id"], r["cell"], r["result"]) for r in res3] == [
            (expected_pass_id, expected_cells[0], "a"),
            (expected_pass_id, expected_cells[1], "s"),
            (expected_pass_id, expected_cells[2], "d"),
        ]
    finally:
        release_s.set()
        mirror.shutdown()


def test_deleted_row_leaves_no_changed_in_last_pass() -> None:
    s_entered = threading.Event()
    release_s = threading.Event()
    s_calls = 0

    def _exec(**kw: Any) -> dict[str, Any]:
        nonlocal s_calls
        if kw["code"] == "s":
            s_calls += 1
            if s_calls == 2:
                s_entered.set()
                release_s.wait(timeout=10.0)
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=30.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "deleted-row-last-pass"
    try:
        # Row 0 (x) forward-reads row 2 (b); row 3 (s) holds pass 2 open while b is deleted.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0], [0, 3, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d0", "waits_on": [[0, 2, 0]], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": "a"},
                    {"op": "set", "cell": [0, 2, 0], "code": "b1"},
                    {"op": "set", "cell": [0, 3, 0], "code": "s"},
                ],
            },
            session_id=sid,
        )
        res1, last1 = _collect_until(app, sid, after=0, count=4, until_idle=True, max_polls=4)
        assert last1["running"] is False
        after1 = res1[-1]["seq"]

        # Edit b so pass 2 marks [0,2,0] changed at after2, then blocks in s before pass 2 ends.
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d0", "waits_on": [[0, 2, 0]], "seen": after1},
                    {"op": "set", "cell": [0, 2, 0], "code": "b2"},
                ],
            },
            session_id=sid,
        )
        assert s_entered.wait(timeout=5.0)
        res2, _ = _collect_until(app, sid, after=after1, count=3, max_polls=4)
        after2 = res2[-1]["seq"]
        assert [(r["cell"], r["result"]) for r in res2] == [([0, 0, 0], "x"), ([0, 1, 0], "a"), ([0, 2, 0], "b2")]

        # Delete b mid-pass and let pass 3 finish so last_pass becomes pass 3 (no [0,2,0] entry).
        code, rep_del, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "delete", "cell": [0, 2, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep_del["status"] == "ok"
        release_s.set()
        res3, last3 = _collect_until(app, sid, after=after2, count=3, until_idle=True, max_polls=4)
        assert last3["running"] is False

        # Move a from row 1 into deleted row 2 while idle (rekeys last_pass without starting a pass).
        code, rep_mov, _ = _post_json(
            app,
            "/v1/session/sync",
            {"partial": True, "ops": [{"op": "move", "from": [0, 1, 0], "to": [0, 2, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep_mov["status"] == "ok" and rep_mov["started"] is False

        # A data-only update on x with seen jumping from after1 to after2 must NOT be mistaken for
        # settling against deleted b's stale changed marker carried into last_pass.
        code, rep_upd, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d1", "waits_on": [[0, 2, 0]], "seen": after2},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep_upd["status"] == "ok" and rep_upd["started"] is True
        _collect_until(app, sid, after=res3[-1]["seq"], count=3, until_idle=True, max_polls=4)
        x_data = [json.loads(c["data_json"]) for c in pool.exec_calls if c["code"] == "x"]
        assert x_data[-1] == "d1"
    finally:
        release_s.set()
        mirror.shutdown()


def test_full_snapshot_drops_deleted_cell_changed_marker() -> None:
    block_code: str | None = None
    q_entered = threading.Event()
    p_entered = threading.Event()
    release_q = threading.Event()
    release_p = threading.Event()

    def _exec(**kw: Any) -> dict[str, Any]:
        if kw["code"] == block_code == "q":
            q_entered.set()
            release_q.wait(timeout=10.0)
        elif kw["code"] == block_code == "p":
            p_entered.set()
            release_p.wait(timeout=10.0)
        return _ok_env(kw["code"])

    pool = _FakePool(exec_fn=_exec)
    settings = ComputeSettings(workers=1, cell_wait_sec=30.0, results_poll_sec=0.5)
    mirror = _make_mirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "full-snapshot-deleted-row"
    try:
        _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0], [0, 3, 0], [0, 4, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d0", "waits_on": [[0, 2, 0]], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": "p"},
                    {"op": "set", "cell": [0, 2, 0], "code": "b1"},
                    {"op": "set", "cell": [0, 3, 0], "code": "q"},
                    {"op": "set", "cell": [0, 4, 0], "code": "r"},
                ],
            },
            session_id=sid,
        )
        res1, last1 = _collect_until(app, sid, after=0, count=5, until_idle=True, max_polls=4)
        assert last1["running"] is False
        after1 = res1[-1]["seq"]

        # Edit b in row 2 and block pass 2 in q after b2 publishes its changed marker.
        block_code = "q"
        _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "run": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d0", "waits_on": [[0, 2, 0]], "seen": after1},
                    {"op": "set", "cell": [0, 2, 0], "code": "b2"},
                ],
            },
            session_id=sid,
        )
        assert q_entered.wait(timeout=5.0)
        res2, _ = _collect_until(app, sid, after=after1, count=3, max_polls=4)
        assert [(r["cell"], r["result"]) for r in res2] == [([0, 0, 0], "x"), ([0, 1, 0], "p"), ([0, 2, 0], "b2")]

        # Send a full snapshot with b deleted and r moved into row 2; block pass 3 in p after x runs.
        block_code = "p"
        code, rep_full, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0], [0, 3, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d0", "waits_on": [[0, 2, 0]], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": "p"},
                    {"op": "set", "cell": [0, 2, 0], "code": "r"},
                    {"op": "set", "cell": [0, 3, 0], "code": "q"},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep_full["status"] == "ok"
        release_q.set()
        assert p_entered.wait(timeout=5.0)
        res3, _ = _collect_until(app, sid, after=0, count=1, max_polls=4)
        sx = res3[-1]["seq"]
        assert res3[0]["cell"] == [0, 0, 0]

        # A data-only update on x must start a new pass rather than settling against deleted b2.
        code, rep_upd, _ = _post_json(
            app,
            "/v1/session/sync",
            {
                "partial": True,
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "x", "data": "d1", "waits_on": [[0, 2, 0]], "seen": sx},
                ],
            },
            session_id=sid,
        )
        assert code == 200 and rep_upd["status"] == "ok" and rep_upd["started"] is True
        release_p.set()
        _collect_until(app, sid, after=sx, count=4, until_idle=True, max_polls=4)
        x_data = [json.loads(c["data_json"]) for c in pool.exec_calls if c["code"] == "x"]
        assert x_data[-1] == "d1"
    finally:
        release_q.set()
        release_p.set()
        mirror.shutdown()


def test_deleted_cells_waiting_result_is_not_given_to_the_cell_that_takes_its_place() -> None:
    go_on = threading.Event()

    def exec_fn(**kw: Any) -> dict[str, Any]:
        if kw["code"] == "b":
            go_on.wait(10)
        return _ok_env(kw["code"])

    mirror = _make_mirror(_FakePool(exec_fn), ComputeSettings(workers=1, results_poll_sec=0.2))
    app = create_wsgi_app(ComputeSettings(workers=1), mirror=mirror)
    sid = "deleted-result"
    try:
        _post_json(app, "/v1/session/sync", {"cells": [[0, 0, 0], [0, 1, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}, {"op": "set", "cell": [0, 1, 0], "code": "b"}]}, session_id=sid)
        _collect_until(app, sid, after=0, count=1)
        # a's result is in, b still runs. Delete row 1: b moves up before the client has asked again.
        _post_json(app, "/v1/session/sync", {"partial": True, "ops": [{"op": "delete", "cell": [0, 0, 0]}, {"op": "move", "from": [0, 1, 0], "to": [0, 0, 0]}]}, session_id=sid)
        _code, rep, _raw = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
        assert [r["result"] for r in rep["results"]] == []
        assert mirror._sessions[sid].results_bytes == 0
        go_on.set()
        results, _last = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [(r["cell"], r["result"]) for r in results] == [([0, 0, 0], "b")]
    finally:
        go_on.set()
        mirror.shutdown()


def test_results_come_in_parts_that_fit_the_clients_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formula_mirror, "_MAX_REPLY_BYTES", 250)
    mirror = _make_mirror(_FakePool(lambda **kw: _ok_env(kw["code"] * 100)), ComputeSettings(workers=1, results_poll_sec=0.2))
    app = create_wsgi_app(ComputeSettings(workers=1), mirror=mirror)
    sid = "parts"
    try:
        _post_json(app, "/v1/session/sync", {"cells": [[0, i, 0] for i in range(5)], "ops": [{"op": "set", "cell": [0, i, 0], "code": "abcde"[i]} for i in range(5)]}, session_id=sid)
        wait_until(lambda: mirror._sessions[sid].current is None)
        sizes, after = [], 0
        while True:
            _code, rep, _raw = _post_json(app, "/v1/session/results", {"after": after}, session_id=sid)
            if not rep["results"]:
                break
            sizes.append((len(rep["results"]), rep["running"]))
            after = rep["results"][-1]["seq"]
        assert [n for n, _running in sizes] == [2, 2, 1]
        assert [running for _n, running in sizes] == [True, True, False]
        assert after == 5
    finally:
        mirror.shutdown()


def test_reply_limit_counts_error_text_as_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formula_mirror, "_MAX_REPLY_BYTES", 200)
    # Each error is 40 bytes in UTF-8 but 122 bytes once escaped for the reply, so only one fits.
    error = "é" * 20
    mirror = _make_mirror(_FakePool(lambda **_kw: _err_env(error)), ComputeSettings(workers=1, results_poll_sec=0.2))
    app = create_wsgi_app(ComputeSettings(workers=1), mirror=mirror)
    sid = "escaped-errors"
    try:
        _post_json(app, "/v1/session/sync", {"cells": [[0, i, 0] for i in range(2)], "ops": [{"op": "set", "cell": [0, i, 0], "code": "a"} for i in range(2)]}, session_id=sid)
        wait_until(lambda: mirror._sessions[sid].current is None)
        _code, first, _raw = _post_json(app, "/v1/session/results", {"after": 0}, session_id=sid)
        assert [r["cell"] for r in first["results"]] == [[0, 0, 0]]
        _code, second, _raw = _post_json(app, "/v1/session/results", {"after": first["results"][0]["seq"]}, session_id=sid)
        assert [(r["cell"], r["error"]) for r in second["results"]] == [([0, 1, 0], error)]
    finally:
        mirror.shutdown()


_TOO_LARGE_ERROR = "The result is too large to show (1 MB, limit 0 MB). Return fewer rows or a smaller picture."


def _too_large_env(kind: str, fill: str = "x") -> dict[str, Any]:
    """A worker reply over a 500-byte _MAX_ONE_RESULT_BYTES, in its value or in its picture."""
    if kind == "value":
        return _ok_env(fill * 600)
    # 450 raw bytes fit the limit, but their 600 base64 characters do not.
    data_b64 = base64.b64encode(fill.encode() * 450).decode("ascii")
    return _ok_env("small", images=[{"format": "png", "data_b64": data_b64}])


@pytest.mark.parametrize("kind", ["value", "image"])
def test_too_large_result_becomes_an_error_and_the_pass_goes_on(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.setattr(formula_mirror, "_MAX_ONE_RESULT_BYTES", 500)
    fill = ["x"]
    pool = _FakePool(lambda **kw: _too_large_env(kind, fill[0]) if kw["code"] == "b" else _ok_env(kw["code"]))
    # The ring holds the error but not the original result, so counting the original would trim the first result.
    mirror = _make_mirror(pool, ComputeSettings(workers=1, results_poll_sec=0.2), max_result_bytes=400)
    app = create_wsgi_app(ComputeSettings(workers=1), mirror=mirror)
    sid = "too-large"
    try:
        _post_json(app, "/v1/session/sync", _three_cell_sync(), session_id=sid)
        wait_until(lambda: mirror._sessions[sid].current is None)
        results, last = _collect_until(app, sid, after=0, until_idle=True)
        assert last["running"] is False
        assert results == [
            {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": "a"},
            {"seq": 2, "pass_id": 1, "cell": [0, 1, 0], "status": "error", "error": _TOO_LARGE_ERROR},
            {"seq": 3, "pass_id": 1, "cell": [0, 2, 0], "status": "ok", "result": "c"},
        ]

        # Another oversized result shows the client the same error, so no dependent cell waits for it.
        fill[0] = "y"
        _post_json(app, "/v1/session/sync", {"partial": True, "run": True}, session_id=sid)
        results, _last = _collect_until(app, sid, after=3, count=3, until_idle=True)
        assert results[1]["error"] == _TOO_LARGE_ERROR
        last_pass = mirror._sessions[sid].last_pass
        assert last_pass is not None and last_pass.changed == {}
    finally:
        mirror.shutdown()


def test_too_large_cell_edited_to_a_small_value_delivers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formula_mirror, "_MAX_ONE_RESULT_BYTES", 500)
    mirror = _make_mirror(_FakePool(lambda **kw: _too_large_env("value") if kw["code"] == "b" else _ok_env(kw["code"])), ComputeSettings(workers=1, results_poll_sec=0.2))
    app = create_wsgi_app(ComputeSettings(workers=1), mirror=mirror)
    sid = "too-large-fixed"
    try:
        _post_json(app, "/v1/session/sync", _three_cell_sync(), session_id=sid)
        results, _last = _collect_until(app, sid, after=0, count=3, until_idle=True)
        assert results[1]["status"] == "error"

        _code, rep, _raw = _post_json(app, "/v1/session/sync", {"partial": True, "ops": [{"op": "set", "cell": [0, 1, 0], "code": "small"}]}, session_id=sid)
        assert rep["started"] is True
        results, _last = _collect_until(app, sid, after=3, count=3, until_idle=True)
        fixed = _pass_results_by_cell(results, rep["pass_id"])[(0, 1, 0)]
        assert (fixed["status"], fixed["result"]) == ("ok", "small")
    finally:
        mirror.shutdown()
