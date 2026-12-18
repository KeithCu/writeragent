# WriterAgent - Python Compute Service geometric recalc mirror tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end and deterministic tests for CellMirror and /v1/cells/* HTTP routes."""

from __future__ import annotations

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
from compute_service.formula_mirror import CellMirror
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import dumps_response
from compute_service.server import create_wsgi_app
from compute_service.wsgi_server import results_poll_permits
from plugin.framework.child_runtime import Deadline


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
    """Poll /v1/cells/results until *count* results arrive and/or running becomes False."""
    collected: list[dict[str, Any]] = []
    cur = after
    last_reply: dict[str, Any] = {}
    for _idx in range(max_polls):
        code, reply, _raw = _post_json(app, "/v1/cells/results", {"after": cur}, session_id=session_id)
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
    return {"id": None, "status": "ok", "result_json": body, "namespace_created": False}


def _err_env(msg: str, *, code: str | None = None) -> dict[str, Any]:
    body = dumps_response({"status": "error", "error": msg, "stdout": ""})
    env: dict[str, Any] = {"id": None, "status": "error", "result_json": body, "namespace_created": False}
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
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-pass12"
    try:
        # Pass 1 step 2: five cells known, three bodies supplied, C5 and Sheet2.A1 missing
        code, rep1, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "id": "cs-1",
                "sync_id": 1,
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
        assert rep1 == {"id": "cs-1", "status": "ok", "sync_id": 1, "pass_id": 1, "started": True, "missing": [[0, 4, 2], [1, 0, 0]]}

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
            "/v1/cells/sync",
            {
                "id": "cs-2",
                "sync_id": 2,
                "cells": None,
                "ops": [{"op": "set", "cell": [1, 0, 0], "code": "x + y", "waits_on": [], "seen": 0}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep2 == {"id": "cs-2", "status": "ok", "sync_id": 2, "pass_id": 1, "started": False, "missing": [[0, 4, 2]]}

        # Pass 1 step 4: C5 arrives with waits_on A1 and seen=1 (feeds pass 1)
        code, rep3, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "id": "cs-3",
                "sync_id": 3,
                "cells": None,
                "ops": [{"op": "set", "cell": [0, 4, 2], "code": "data + 1", "data": 10, "waits_on": [[0, 0, 0]], "seen": 1}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
            session_id=sid,
        )
        assert code == 200
        assert rep3 == {"id": "cs-3", "status": "ok", "sync_id": 3, "pass_id": 1, "started": False, "missing": []}

        rest, last1 = _collect_until(app, sid, after=3, count=2, until_idle=True)
        assert [(r["seq"], r["cell"], r["status"], r["result"]) for r in rest] == [
            (4, [0, 4, 2], "ok", 11),
            (5, [1, 0, 0], "ok", 21),
        ]
        assert last1["running"] is False

        # Pass 2: B1 edit -> A1 data becomes 6; pass 2 runs A1, A3, C3 and pauses at C5 waiting for seen>=6
        code, rep4, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "id": "cs-4",
                "sync_id": 4,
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
            "/v1/cells/sync",
            {
                "id": "cs-5",
                "sync_id": 5,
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
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-add-del"
    try:
        # Initial two cells: A1 defines z, A2 reads z
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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
            "/v1/cells/sync",
            {
                "sync_id": 2,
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
            "/v1/cells/sync",
            {"sync_id": 3, "ops": [{"op": "delete", "cell": [0, 0, 0]}]},
            session_id=sid,
        )
        assert code == 200 and rep3["started"] is True and rep3["pass_id"] == 3
        r3, _ = _collect_until(app, sid, after=5, count=2, until_idle=True)
        assert r3[0]["status"] == "error"
        assert "z" in r3[0]["error"]

        # Re-add A1, run pass 4, then delete A1 with reset_namespace_per_pass=False -> z lingers
        _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 4, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "z = 77\nz"}]},
            session_id=sid,
        )
        r4, _ = _collect_until(app, sid, after=7, count=3, until_idle=True)
        assert [r["result"] for r in r4] == [77, 78, 154]

        monkeypatch.setattr(formula_mirror, "reset_namespace_per_pass", False)
        _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 5, "ops": [{"op": "delete", "cell": [0, 0, 0]}]},
            session_id=sid,
        )
        r5, _ = _collect_until(app, sid, after=10, count=2, until_idle=True)
        assert [(r["status"], r["result"]) for r in r5] == [("ok", 78), ("ok", 154)]
    finally:
        mirror.shutdown()


def test_init_script_runs_once_shallow_snapshot_and_reset_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-init-snap"
    # Module-level list tracks init executions without relying on worker globals
    init_v1 = "INIT_RUNS = [1]\nBASE = 100\ndef init_fn(v): return v + BASE"
    try:
        # Pass 1: init_script runs once; cell 0 mutates INIT_RUNS, rebinds BASE, defines helper_fn
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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
            "/v1/cells/sync",
            {
                "sync_id": 2,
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
        # INIT_RUNS still has 2 elements (init_script did not rerun), BASE reverted to 100
        assert r2[0]["result"] == [2, 100, 101]

        # Confirm helper_fn is also gone when called directly (custom_tools cleared)
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 3,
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
            "/v1/cells/sync",
            {
                "sync_id": 4,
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
            "/v1/cells/sync",
            {
                "sync_id": 5,
                "ops": [],
                "init_script": "INIT_RUNS = [1, 2, 3]\nBASE = 500",
            },
            session_id=sid,
        )
        r5, _ = _collect_until(app, sid, after=5, count=1, until_idle=True)
        assert r5[0]["status"] == "ok"
        assert r5[0]["result"] == [3, 500]

        # Removing init_script clears init bindings on the next pass
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 6,
                "ops": [],
                "init_script": None,
            },
            session_id=sid,
        )
        r6, _ = _collect_until(app, sid, after=6, count=1, until_idle=True)
        assert r6[0]["status"] == "error"
    finally:
        mirror.shutdown()


def test_moves_order_preserving_vs_order_changing_real_pool(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-moves"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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
            "/v1/cells/sync",
            {
                "sync_id": 2,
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
            "/v1/cells/sync",
            {
                "sync_id": 3,
                "ops": [{"op": "move", "from": [0, 5, 0], "to": [0, 1, 0]}],
            },
            session_id=sid,
        )
        assert code == 200
        assert rep3["started"] is True
        assert rep3["pass_id"] == 2
        r2, _ = _collect_until(app, sid, after=3, count=3, until_idle=True)
        # New order: v=1 (1), then v=v*2 (2), then v=v+10 (12)
        assert [(r["cell"], r["result"]) for r in r2] == [([0, 0, 0], 1), ([0, 1, 0], 2), ([0, 3, 0], 12)]
    finally:
        mirror.shutdown()


def test_execute_and_session_reset_unchanged_alongside_mirror(real_pool: FormulaProcessPool) -> None:
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=1.0)
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, execute_fn=real_pool.execute, reset_fn=real_pool.reset_session, mirror=mirror)
    sid = "doc-coexist"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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
    mirror = CellMirror(real_pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "doc-real-timeout"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "import time\ntime.sleep(4)", "timeout_ms": 1000},
                    {"op": "set", "cell": [0, 1, 0], "code": "99"},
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


# Happy path: deterministic mid-pass edits, moves, forward-read settling, and raw splicing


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
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "mid-pass"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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

        # While cell 0 is running, sync editing unreached cell 1 returns immediately without restarting pass 1
        code, rep2, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 2, "ops": [{"op": "set", "cell": [0, 1, 0], "code": "c1_new"}]},
            session_id=sid,
        )
        assert code == 200
        assert rep2["started"] is False
        assert rep2["pass_id"] == 1

        # Order-preserving move while cell 0 is running rekeys running pass without cancelling
        code, rep3, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 3, "ops": [{"op": "move", "from": [0, 2, 0], "to": [0, 5, 0]}]},
            session_id=sid,
        )
        assert code == 200
        assert rep3["started"] is False
        assert rep3["pass_id"] == 1

        # Editing the running cell 0 cancels pass 1 and queues pass 2 without blocking sync
        code, rep4, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 4, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "fast0"}]},
            session_id=sid,
        )
        assert code == 200
        assert rep4["started"] is True
        assert rep4["pass_id"] == 2

        # Release old cell 0 -> its cancelled result is discarded, pass 2 runs all 3 cells with updated c1_new & moved c2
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
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "fwd-read"
    try:
        # A1 reads forward from C5 ((0,4,0)) and Sheet2.A1 ((1,0,0))
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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

        # Mid-pass forward read settle for (0,4,0) which changed at seq=2 -> no new pass, pass 1 continues
        code, rep2, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 2,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 20, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 2}],
            },
            session_id=sid,
        )
        assert code == 200
        assert rep2["started"] is False and rep2["pass_id"] == 1

        release_c2.set()
        r_end, _ = _collect_until(app, sid, after=2, count=1, until_idle=True)
        assert r_end[0]["seq"] == 3

        # Post-pass forward read settle for (1,0,0) which changed at seq=3 -> settles against last_pass, no new pass
        code, rep3, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 3,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 30, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 3}],
            },
            session_id=sid,
        )
        assert code == 200
        assert rep3["started"] is False and rep3["pass_id"] == 1

        # Subsequent real edit to A1 with same seen=3 is NOT a forward-read settle -> starts pass 2
        code, rep4, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 4,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": "c0", "data": 99, "waits_on": [[0, 4, 0], [1, 0, 0]], "seen": 3}],
            },
            session_id=sid,
        )
        assert code == 200
        assert rep4["started"] is True and rep4["pass_id"] == 2
        r_p2, _ = _collect_until(app, sid, after=3, count=3, until_idle=True)
        assert r_p2[0]["result"] == 99
    finally:
        release_c2.set()
        mirror.shutdown()


def test_raw_result_splicing_preserves_exact_worker_bytes() -> None:
    # Distinct spacing/unicode inside worker result_json proves host did not re-loads/re-dumps it
    raw_value = '[[1,  2], ["café",  null]]'.encode("utf-8")
    pool = _FakePool(exec_fn=lambda **_kw: _ok_env(None, raw_result_bytes=raw_value))
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "grid"}]},
            session_id="raw-splice",
        )
        # Poll directly and inspect raw response bytes
        for _idx in range(20):
            code, reply, raw_body = _post_json(app, "/v1/cells/results", {"after": 0}, session_id="raw-splice")
            assert code == 200
            if reply["results"]:
                assert raw_value in raw_body
                assert reply["results"][0]["result"] == [[1, 2], ["café", None]]
                break
        else:
            raise AssertionError("No result received")
    finally:
        mirror.shutdown()


# Unhappy path: crashes, timeouts, infra errors, skipped cells, reset failure


def test_worker_crash_timeouts_and_infra_errors_mid_pass() -> None:
    def exec_fn(**kw: Any) -> dict[str, Any]:
        c = kw["code"]
        if c == "busy":
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "pool busy"}
        if c == "crash":
            return {"status": "error", "code": ec.WORKER_CRASHED, "error": "worker died"}
        if c == "qtimeout":
            return {"status": "error", "code": ec.QUEUE_TIMEOUT, "error": "queue expired"}
        if c == "big":
            return {"status": "error", "code": ec.RESULT_TOO_LARGE, "error": "frame too large"}
        if c == "host_to":
            return {"status": "error", "code": ec.EXECUTION_TIMEOUT, "error": "host timeout"}
        if c == "sandbox_to":
            return _err_env("Code execution exceeded 1s", code=ec.EXECUTION_TIMEOUT)
        return _ok_env(f"ok:{c}")

    pool = _FakePool(exec_fn=exec_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "err-pass"
    try:
        codes = ["busy", "crash", "qtimeout", "big", "host_to", "sandbox_to", "tail"]
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
                "cells": [[0, i, 0] for i in range(len(codes))],
                "ops": [{"op": "set", "cell": [0, i, 0], "code": c} for i, c in enumerate(codes)],
            },
            session_id=sid,
        )
        res, last = _collect_until(app, sid, after=0, count=len(codes), until_idle=True)
        assert last["running"] is False
        assert all(r["pass_id"] == 1 for r in res)

        assert res[0]["status"] == "error" and ec.WORKER_POOL_BUSY in res[0]["error"] and "pool busy" in res[0]["error"]
        assert res[1]["status"] == "error" and ec.WORKER_CRASHED in res[1]["error"] and "worker died" in res[1]["error"]
        assert res[2]["status"] == "error" and ec.QUEUE_TIMEOUT in res[2]["error"]
        assert res[3]["status"] == "error" and ec.RESULT_TOO_LARGE in res[3]["error"]
        assert res[4]["status"] == "timeout" and ec.EXECUTION_TIMEOUT in res[4]["error"]
        assert res[5]["status"] == "timeout" and "exceeded" in res[5]["error"]
        assert res[6]["status"] == "ok" and res[6]["result"] == "ok:tail"

        # Because cell 0 returned an unrun error (WORKER_POOL_BUSY), reset_to_init stayed armed for cell 1
        assert pool.exec_calls[0]["reset_to_init"] is True
        assert pool.exec_calls[1]["reset_to_init"] is True
        assert pool.exec_calls[2]["reset_to_init"] is False
    finally:
        mirror.shutdown()


def test_reset_failure_reports_cell0_error_and_retries_next_pass() -> None:
    fail_reset = [True]

    def reset_fn(_sid: str) -> dict[str, Any]:
        if fail_reset[0]:
            return {"status": "error", "code": ec.WORKER_POOL_BUSY, "error": "cannot reset now"}
        return {"status": "ok"}

    pool = _FakePool(reset_fn=reset_fn)
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "rst-fail"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": "a"},
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                ],
                "reset": True,
            },
            session_id=sid,
        )
        r1, last1 = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert last1["running"] is False
        assert r1[0]["cell"] == [0, 0, 0]
        assert r1[0]["status"] == "error"
        assert ec.WORKER_POOL_BUSY in r1[0]["error"] and "cannot reset now" in r1[0]["error"]
        # Neither cell ran while reset failed
        assert pool.exec_calls == []

        # Next pass retries pending reset and succeeds
        fail_reset[0] = False
        _post_json(app, "/v1/cells/sync", {"sync_id": 2, "run": True}, session_id=sid)
        r2, _ = _collect_until(app, sid, after=1, count=2, until_idle=True)
        assert [r["status"] for r in r2] == ["ok", "ok"]
        assert len(pool.reset_calls) == 2
        # Because reset_session ran on pass 2, cell 0 did not also pass reset_to_init
        assert pool.exec_calls[0]["reset_to_init"] is False
    finally:
        mirror.shutdown()


def test_skipped_cell_gets_next_seq_and_later_cells_still_run() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=0.05, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "skip-test"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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


# Unhappy path: limits, out_of_order, unknown_session, refill, trim, and idle expiry


def test_mirror_limits_413_leaves_mirror_unchanged() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, max_mirror_cells=2, max_mirror_bytes=40, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    try:
        # Initial sync_id=1 exceeding max_mirror_cells returns 413 and does not create the session
        code, body, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"id": "lim-1", "sync_id": 1, "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]]},
            session_id="too-big-init",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE and body["id"] == "lim-1"
        code, poll_rep, _ = _post_json(app, "/v1/cells/results", {"after": 0}, session_id="too-big-init")
        assert code == 200 and poll_rep["status"] == "unknown_session"

        # Valid initial session with 1 cell
        code, rep, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
            session_id="live-lim",
        )
        assert code == 200 and rep["status"] == "ok"
        _collect_until(app, "live-lim", after=0, count=1, until_idle=True)

        # Exceeding max_mirror_cells on live session returns 413 without bumping sync_id
        code, body, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 2,
                "ops": [
                    {"op": "set", "cell": [0, 1, 0], "code": "b"},
                    {"op": "set", "cell": [0, 2, 0], "code": "c"},
                ],
            },
            session_id="live-lim",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE

        # Exceeding max_mirror_bytes on live session returns 413 without bumping sync_id
        code, body, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 2, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x" * 50}]},
            session_id="live-lim",
        )
        assert code == 413 and body["code"] == ec.MIRROR_TOO_LARGE

        # Mirror still expects sync_id=2
        code, rep_ok, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 2, "ops": [{"op": "set", "cell": [0, 1, 0], "code": "ok"}]},
            session_id="live-lim",
        )
        assert code == 200 and rep_ok["status"] == "ok" and rep_ok["sync_id"] == 2
    finally:
        mirror.shutdown()


def test_unknown_session_out_of_order_refill_and_trimmed_results() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "ooo-sess"
    try:
        # Unknown session on sync > 1 and poll
        code, rep, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 2}, session_id=sid)
        assert code == 200 and rep["status"] == "unknown_session" and rep["sync_id"] == 0
        code, poll_rep, _ = _post_json(app, "/v1/cells/results", {"after": 0}, session_id=sid)
        assert code == 200 and poll_rep["status"] == "unknown_session"

        # Seed session with two cells
        code, rep1, _ = _post_json(
            app,
            "/v1/cells/sync",
            {
                "sync_id": 1,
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

        # sync_id gap -> out_of_order, mirror untouched
        code, rep_gap, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 3}, session_id=sid)
        assert code == 200 and rep_gap["status"] == "out_of_order" and rep_gap["sync_id"] == 1

        # Delete unknown cell -> out_of_order, sync_id still 1
        code, rep_del, _ = _post_json(
            app, "/v1/cells/sync", {"sync_id": 2, "ops": [{"op": "delete", "cell": [0, 9, 9]}]}, session_id=sid
        )
        assert code == 200 and rep_del["status"] == "out_of_order" and rep_del["sync_id"] == 1

        # Move unknown source -> out_of_order
        code, rep_msrc, _ = _post_json(
            app, "/v1/cells/sync", {"sync_id": 2, "ops": [{"op": "move", "from": [0, 9, 9], "to": [0, 8, 8]}]}, session_id=sid
        )
        assert code == 200 and rep_msrc["status"] == "out_of_order" and rep_msrc["sync_id"] == 1

        # Move onto occupied unmoved cell -> out_of_order
        code, rep_mcol, _ = _post_json(
            app, "/v1/cells/sync", {"sync_id": 2, "ops": [{"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]}]}, session_id=sid
        )
        assert code == 200 and rep_mcol["status"] == "out_of_order" and rep_mcol["sync_id"] == 1

        # Valid sync_id=2 still accepted, then duplicate sync_id=2 is out_of_order
        code, rep2, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 2}, session_id=sid)
        assert code == 200 and rep2["status"] == "ok" and rep2["sync_id"] == 2
        code, rep2_dup, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 2}, session_id=sid)
        assert code == 200 and rep2_dup["status"] == "out_of_order" and rep2_dup["sync_id"] == 2

        # Trim results ring to small cap and verify poll before trimmed_before_seq returns out_of_order
        mirror._max_results = 2
        _post_json(app, "/v1/cells/sync", {"sync_id": 3, "run": True}, session_id=sid)
        r_trim, _ = _collect_until(app, sid, after=2, count=2, until_idle=True)
        assert [r["seq"] for r in r_trim] == [3, 4]
        code, poll_old, _ = _post_json(app, "/v1/cells/results", {"after": 1}, session_id=sid)
        assert code == 200 and poll_old["status"] == "out_of_order"
        # after==trimmed_before_seq (2) is valid
        code, poll_edge, _ = _post_json(app, "/v1/cells/results", {"after": 2}, session_id=sid)
        assert code == 200 and poll_edge["status"] == "ok" and [r["seq"] for r in poll_edge["results"]] == [3, 4]

        # Refill sync_id=1 on live session clears results/trim and continues seq monotonically (5)
        code, rep_refill, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "fresh"}]},
            session_id=sid,
        )
        assert code == 200 and rep_refill["status"] == "ok" and rep_refill["sync_id"] == 1 and rep_refill["started"] is True
        r_refill, _ = _collect_until(app, sid, after=0, count=1, until_idle=True)
        assert [(r["seq"], r["result"]) for r in r_refill] == [(5, "fresh")]
    finally:
        mirror.shutdown()


def test_idle_expiry_drops_session_and_stops_runner() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=0.5, results_poll_sec=0.5, mirror_idle_sec=0.12)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "idle-sess"
    try:
        _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "hi"}]},
            session_id=sid,
        )
        _collect_until(app, sid, after=0, count=1, until_idle=True)
        with mirror._lock:
            runner = mirror._sessions[sid].runner
        assert runner is not None

        # Wait for idle reaper to evict session and stop runner
        runner.join(timeout=3.0)
        assert not runner.is_alive()

        code, rep, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 2}, session_id=sid)
        assert code == 200 and rep["status"] == "unknown_session"
    finally:
        mirror.shutdown()


def test_poll_semaphore_isolates_sync_and_execute_and_gates_excess_polls() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=0.15, mirror_idle_sec=60.0)
    mirror = CellMirror(pool, settings)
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
        code, body, _ = _post_json(app, "/v1/cells/results", {"after": 1}, session_id=sid)
        poll_result.append((code, body))

    try:
        assert results_poll_permits(settings) == 32
        _post_json(
            app,
            "/v1/cells/sync",
            {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
            session_id=sid,
        )
        _collect_until(app, sid, after=0, count=1, until_idle=True)

        # Occupy the sole poll_semaphore slot with a waiting poll (after=1, no seq>1 yet)
        t1 = threading.Thread(target=_run_poll)
        t1.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with mirror._lock:
                sess = mirror._sessions[sid]
            with sess.cond:
                if sess.active_polls == 1:
                    break
            time.sleep(0.01)
        assert sess.active_polls == 1

        # While every poll_semaphore slot is occupied, /v1/execute and /v1/cells/sync still return 200 OK
        code_exec, rep_exec, _ = _post_json(app, "/v1/execute", {"code": "1+1"})
        assert code_exec == 200 and rep_exec["result"] == 7
        code_sync, rep_sync, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 2}, session_id=sid)
        assert code_sync == 200 and rep_sync["status"] == "ok"

        t1.join(timeout=3.0)
        assert not t1.is_alive()
        assert poll_result[0][0] == 200 and poll_result[0][1]["results"] == []

        # Hold poll_semaphore directly to verify excess polls are deterministically gated with 503
        assert poll_sem.acquire(blocking=False)
        try:
            code_busy, rep_busy, _ = _post_json(app, "/v1/cells/results", {"after": 1}, session_id=sid)
            assert code_busy == 503 and rep_busy["code"] == ec.WORKER_POOL_BUSY
            code_sync2, rep_sync2, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 3}, session_id=sid)
            assert code_sync2 == 200 and rep_sync2["status"] == "ok"
        finally:
            poll_sem.release()
    finally:
        mirror.shutdown()


def test_http_validation_auth_session_id_and_code_limits() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, api_key="top-secret", max_code_chars=64, results_poll_sec=0.5)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    auth = {"Authorization": "Bearer top-secret"}
    try:
        # 401 without Bearer token on both routes
        code, body, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 1}, session_id="s1")
        assert code == 401 and body["code"] == ec.UNAUTHORIZED
        code, body, _ = _post_json(app, "/v1/cells/results", {"after": 0}, session_id="s1")
        assert code == 401 and body["code"] == ec.UNAUTHORIZED

        # Missing, empty, and reserved ?session_id= on both routes
        for path, payload in (("/v1/cells/sync", {"sync_id": 1}), ("/v1/cells/results", {"after": 0})):
            code, body, _ = _post_json(app, path, payload, session_id=None, headers=auth)
            assert code == 400 and body["code"] == ec.BAD_REQUEST_BODY
            code, body, _ = _post_json(app, path, payload, session_id="", headers=auth)
            assert code == 400 and body["code"] == ec.BAD_REQUEST_BODY
            code, body, _ = _post_json(app, path, payload, session_id="foo:init", headers=auth)
            assert code == 400 and body["code"] == ec.INVALID_SESSION_ID
            code, body, _ = _post_json(app, path, payload, session_id="isolated:abc", headers=auth)
            assert code == 400 and body["code"] == ec.INVALID_SESSION_ID

        # Parser error codes mapped to 400
        code, body, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 1, "ops": [{"op": "nope"}]}, session_id="s1", headers=auth)
        assert code == 400 and body["code"] == ec.BAD_CELL_OP
        code, body, _ = _post_json(app, "/v1/cells/sync", {"sync_id": 1, "cells": [[0, 2, 0], [0, 1, 0]]}, session_id="s1", headers=auth)
        assert code == 400 and body["code"] == ec.CELLS_NOT_SORTED
        code, _hdrs, raw = _wsgi_call(app, "POST", "/v1/cells/sync", query="session_id=s1", body=b"{bad json", headers=auth)
        assert code == 400 and json.loads(raw)["code"] == ec.BAD_REQUEST_BODY

        # CODE_TOO_LARGE on SetCell.code and init_script
        code, body, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"id": "c1", "sync_id": 1, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "x" * 65}]},
            session_id="s1",
            headers=auth,
        )
        assert code == 400 and body["code"] == ec.CODE_TOO_LARGE and body["id"] == "c1"
        code, body, _ = _post_json(
            app,
            "/v1/cells/sync",
            {"id": "c2", "sync_id": 1, "init_script": "y" * 65},
            session_id="s1",
            headers=auth,
        )
        assert code == 400 and body["code"] == ec.CODE_TOO_LARGE and body["id"] == "c2"

        # GET returns 405 Method Not Allowed
        code, hdrs, _ = _wsgi_call(app, "GET", "/v1/cells/sync", query="session_id=s1", headers=auth)
        assert code == 405 and hdrs["allow"] == "POST"
    finally:
        mirror.shutdown()


def test_graceful_shutdown_wakes_polls_stops_runners_and_returns_503() -> None:
    pool = _FakePool()
    settings = ComputeSettings(workers=1, cell_wait_sec=1.0, results_poll_sec=30.0, mirror_idle_sec=60.0)
    mirror = CellMirror(pool, settings)
    app = create_wsgi_app(settings, mirror=mirror)
    sid = "shut-sess"
    poll_out: list[tuple[int, dict[str, Any]]] = []

    _post_json(
        app,
        "/v1/cells/sync",
        {"sync_id": 1, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": "a"}]},
        session_id=sid,
    )
    _collect_until(app, sid, after=0, count=1, until_idle=True)

    with mirror._lock:
        sess = mirror._sessions[sid]
        runner = sess.runner
    assert runner is not None

    def _wait_poll() -> None:
        code, body, _ = _post_json(app, "/v1/cells/results", {"id": "p-shut", "after": 1}, session_id=sid)
        poll_out.append((code, body))

    t = threading.Thread(target=_wait_poll)
    t.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with sess.cond:
            if sess.active_polls == 1:
                break
        time.sleep(0.01)
    assert sess.active_polls == 1

    # Shutdown wakes the 30s poll immediately and joins the runner
    mirror.shutdown(wait=True, timeout=3.0)
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert not runner.is_alive()
    assert poll_out == [(200, {"id": "p-shut", "status": "ok", "pass_id": 1, "running": False, "results": []})]

    # Post-shutdown sync and results return 503 SERVICE_SHUTDOWN
    code, body, _ = _post_json(app, "/v1/cells/sync", {"id": "s-after", "sync_id": 1}, session_id=sid)
    assert code == 503 and body["code"] == ec.SERVICE_SHUTDOWN and body["id"] == "s-after"
    code, body, _ = _post_json(app, "/v1/cells/results", {"id": "r-after", "after": 0}, session_id=sid)
    assert code == 503 and body["code"] == ec.SERVICE_SHUTDOWN and body["id"] == "r-after"
