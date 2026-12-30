# WriterAgent - Python Compute Service tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from compute_service.config import ComputeSettings, ConfigError, clamp_timeout_ms, load_settings
from compute_service.formula_worker import _handle_request
from compute_service.formula_pool import FormulaProcessPool, shutdown_formula_pool
from compute_service.json_egress import normalize_execute_response, sanitize_for_strict_json, to_dumb_json_value
from tests.compute_service.multipart_encode import encode_multipart_vision
from compute_service.server import create_wsgi_app
from compute_service.vision import shutdown_vision_pool
from compute_service.wsgi_server import request_conn
from plugin.framework.child_runtime import Deadline
from plugin.framework.managed_subprocess import kill_process_tree


def _wsgi_vision_post(app, meta: dict[str, Any], image: bytes | bytearray | None = None, *, headers: dict[str, str] | None = None, send_host: bool = True) -> tuple[str, list[tuple[str, str]], dict]:
    ct, body = encode_multipart_vision(meta, image)
    hdrs = {"Content-Type": ct}
    if headers:
        hdrs.update(headers)
    return _wsgi_post(app, body, path="/v1/vision", headers=hdrs, send_host=send_host)


class _RecordingSemaphore(threading.Semaphore):
    """Semaphore that records contended acquire timeouts without sleeping."""

    def __init__(self, value: int = 1) -> None:
        super().__init__(value)
        self.recorded_timeouts: list[float | None] = []

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if super().acquire(blocking=False):
            return True
        self.recorded_timeouts.append(timeout)
        return False


def _wsgi_post(app, body: bytes | None, *, path: str = "/v1/session/reset", query: str = "", headers: dict[str, str] | None = None, send_host: bool = True) -> tuple[str, list[tuple[str, str]], dict]:
    status_holder: list[str] = []
    header_holder: list[tuple[str, str]] = []

    def start_response(status: str, resp_headers: list) -> None:
        status_holder.append(status)
        header_holder.extend(resp_headers)

    payload = b"" if body is None else body
    environ: dict = {"PATH_INFO": path, "REQUEST_METHOD": "POST", "QUERY_STRING": query, "wsgi.input": io.BytesIO(payload)}
    if body is None:
        environ["CONTENT_LENGTH"] = ""
    else:
        environ["CONTENT_LENGTH"] = str(len(payload))
    if headers:
        for key, value in headers.items():
            env_key = "HTTP_" + key.upper().replace("-", "_")
            if key.lower() == "content-type":
                environ["CONTENT_TYPE"] = value
            elif key.lower() == "remote-addr":
                environ["REMOTE_ADDR"] = value
            else:
                environ[env_key] = value
    if send_host and "HTTP_HOST" not in environ:
        environ["HTTP_HOST"] = "127.0.0.1"
    out = b"".join(app(environ, start_response))
    parsed = json.loads(out.decode("utf-8")) if out else {}
    return status_holder[0], header_holder, parsed


from plugin.version import EXTENSION_VERSION
from tests.compute_service.conftest import get_free_port, wait_until


@pytest.fixture(scope="module")
def compute_server_info():
    port = get_free_port()
    from compute_service.server import WSGIDualStackServer

    # Keyless loopback — matches local-dev default. Extra workers so the
    # shared sessions this module keeps do not occupy every process;
    # isolated calls are not allowed to run on those processes.
    app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=port, workers=4))
    server = WSGIDualStackServer("", port, listener_threads=16)
    server.set_app(app)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield port, server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    # The first /v1/execute builds the process-global pool. Stop it here so
    # a later module on this worker does not reuse those children.
    shutdown_formula_pool()
    shutdown_vision_pool()


@pytest.fixture(scope="module")
def compute_url(compute_server_info):
    port, _ = compute_server_info
    return f"http://127.0.0.1:{port}"


def _post_execute(url: str, payload: dict, path: str = "/v1/execute") -> dict:
    if not path.startswith("/"):
        path = f"/v1/execute{path}"
    req = urllib.request.Request(f"{url}{path}", data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
        # Response must be strict JSON (no NaN tokens) — already verified by json.loads
        return body


class TestJsonEgressUnit:
    def test_nan_inf_to_null(self) -> None:
        assert sanitize_for_strict_json(float("nan")) is None
        assert sanitize_for_strict_json(float("inf")) is None
        assert sanitize_for_strict_json({"a": float("-inf"), "b": 1.5}) == {"a": None, "b": 1.5}
        # Round-trip with allow_nan=False
        json.dumps(sanitize_for_strict_json([float("nan"), 1.0]), allow_nan=False)

    def test_ndarray_to_lists(self) -> None:
        import numpy as np

        out = to_dumb_json_value(np.array([[1.0, float("nan")], [3.0, 4.0]]))
        assert out == [[1.0, None], [3.0, 4.0]]

    def test_zero_d_object_array_holding_numpy_scalar(self) -> None:
        import numpy as np

        # item() on a 0-d object array returns the numpy scalar unchanged,
        # which json.dumps rejects unless it is converted.
        out_int = to_dumb_json_value(np.array(np.int64(5), dtype=object))
        assert out_int == 5 and type(out_int) is int
        out_bool = to_dumb_json_value(np.array(np.bool_(True), dtype=object))
        assert out_bool is True
        out_nan = to_dumb_json_value(np.array(np.float32("nan"), dtype=object))
        assert out_nan is None
        json.dumps([out_int, out_bool, out_nan], allow_nan=False)

    def test_split_grid_unpacked_to_lists(self) -> None:
        from plugin.scripting.payload_codec import child_pack_result

        import numpy as np

        packed = child_pack_result(np.arange(120).reshape(10, 12))
        assert isinstance(packed, dict) and packed.get("__wa_payload__") == "split_grid"
        out = to_dumb_json_value(packed)
        assert isinstance(out, list)
        assert len(out) == 10
        assert out[0] == list(range(12))

    def test_nested_image_is_not_copied_into_result(self) -> None:
        img = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
        out = normalize_execute_response({"status": "ok", "result": {"title": "t", "plot": img}, "stdout": ""})
        assert out["status"] == "ok"
        images = out.get("images") or []
        assert len(images) == 1
        assert images[0]["format"] == "png"
        assert images[0]["data_b64"]
        assert out["result"] == {"title": "t", "plot": None}
        assert "data_b64" not in json.dumps(out["result"])

    def test_image_past_finder_depth_stays_inline(self) -> None:
        """find_image_payloads stops descending past depth 12; a deeper plot stays inline rather than becoming null.

        Depth is counted from the result root. The value under ``buried`` is
        one level down, so 13 wrappers put the plot at depth 14 (missed) and
        12 wrappers put it at depth 13 (listed, inside a depth-12 container).
        """
        from plugin.scripting.payload_codec import find_image_payloads

        def _wrap(obj: dict[str, Any], levels: int) -> dict[str, Any]:
            wrapped = obj
            for _idx in range(levels):
                wrapped = {"n": wrapped}
            return wrapped

        shallow = {"__wa_payload__": "image", "format": "png", "data": b"shallow"}
        deep = {"__wa_payload__": "image", "format": "png", "data": b"deep-png"}
        missed = _wrap(deep, 13)
        listed_nest = _wrap(deep, 12)
        missed_tree = {"plot": shallow, "buried": missed}
        listed_tree = {"plot": shallow, "buried": listed_nest}
        assert [img["data"] for img in find_image_payloads(missed_tree)] == [b"shallow"]
        assert [img["data"] for img in find_image_payloads(listed_tree)] == [b"shallow", b"deep-png"]

        out = normalize_execute_response({"status": "ok", "result": missed_tree, "stdout": ""})
        assert len(out.get("images") or []) == 1
        assert out["result"]["plot"] is None
        node = out["result"]["buried"]
        for _idx in range(13):
            assert isinstance(node, dict)
            node = node["n"]
        assert node.get("format") == "png"
        assert node.get("data_b64")

        listed = normalize_execute_response({"status": "ok", "result": listed_tree, "stdout": ""})
        assert len(listed.get("images") or []) == 2
        leaf = listed["result"]["buried"]
        for _idx in range(12):
            leaf = leaf["n"]
        assert leaf is None

    def test_unlisted_image_dict_is_not_nulled(self) -> None:
        """A plot the finder did not return stays in result when another plot is listed."""
        listed = {"__wa_payload__": "image", "format": "png", "data": b"png"}
        # str data fails is_image_payload, so find_image_payloads skips it.
        unlisted = {"__wa_payload__": "image", "format": "png", "data": "not-bytes"}
        out = normalize_execute_response({"status": "ok", "result": {"a": listed, "b": unlisted}, "stdout": ""})
        assert len(out.get("images") or []) == 1
        assert out["result"]["a"] is None
        assert out["result"]["b"] == {"format": "png", "data_b64": "not-bytes"}

    def test_image_tag_without_data_stays_a_dict(self) -> None:
        """A tagged dict with no payload bytes is not an images[] entry."""
        bare = {"__wa_payload__": "image"}
        out = normalize_execute_response({"status": "ok", "result": bare, "stdout": ""})
        assert out["result"] == bare
        assert "images" not in out

        nested = normalize_execute_response({"status": "ok", "result": {"a": dict(bare), "b": 1}, "stdout": ""})
        assert nested["result"] == {"a": bare, "b": 1}
        assert "images" not in nested

        empty = {"__wa_payload__": "image", "data": "", "format": "png"}
        out_empty = normalize_execute_response({"status": "ok", "result": empty, "stdout": ""})
        assert out_empty["result"] == empty
        assert "images" not in out_empty

        multi = normalize_execute_response({"status": "ok", "result": {"__wa_payload__": "multi_data", "items": [dict(bare)]}, "stdout": ""})
        assert multi["result"] == [bare]
        assert "images" not in multi

        real = {"__wa_payload__": "image", "format": "png", "data": b"abc"}
        mixed = normalize_execute_response({"status": "ok", "result": {"__wa_payload__": "multi_data", "items": [real, dict(bare)]}, "stdout": ""})
        assert mixed["result"] == [None, bare]
        assert len(mixed["images"]) == 1
        assert mixed["images"][0]["data_b64"] == base64.b64encode(b"abc").decode("ascii")

        text = normalize_execute_response({"status": "ok", "result": {"__wa_payload__": "image", "format": "png", "data": "abc"}, "stdout": ""})
        assert text["result"] is None
        assert text["images"] == [{"format": "png", "data_b64": "abc"}]

        raw = normalize_execute_response({"status": "ok", "result": {"__wa_payload__": "image", "data": b"abc"}, "stdout": ""})
        assert raw["result"] is None
        assert raw["images"] == [{"format": "png", "data_b64": base64.b64encode(b"abc").decode("ascii")}]

    def test_set_frozenset_bytes_bytearray_complex_egress(self) -> None:
        # Unorderable after NaN -> None conversion keeps all elements without failing strict JSON.
        nan_set = to_dumb_json_value({float("nan"), 1.0})
        assert isinstance(nan_set, list) and len(nan_set) == 2 and set(nan_set) == {None, 1.0}

        # Image payload bytes stay base64-encoded while standalone bytes/bytearray/complex/sets convert.
        img = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
        out = normalize_execute_response(
            {
                "status": "ok",
                "result": {"plot": img, "raw": b"abc", "buf": bytearray(b"xy"), "z": 1 + 2j, "tags": {2, 1}, "frozen": frozenset({"b", "a"})},
                "stdout": "",
            }
        )
        assert out["status"] == "ok"
        assert out["result"] == {"plot": None, "raw": "b'abc'", "buf": "bytearray(b'xy')", "z": "(1+2j)", "tags": [1, 2], "frozen": ["a", "b"]}
        assert len(out["images"]) == 1
        assert base64.b64decode(out["images"][0]["data_b64"]) == b"\x89PNG"
        json.dumps(out, allow_nan=False)


class TestTimeoutHelpers:
    def test_timeout_ms_rounds_up(self) -> None:
        assert clamp_timeout_ms(1500, default=30, maximum=600) == 2
        assert clamp_timeout_ms(1000, default=30, maximum=600) == 1
        assert clamp_timeout_ms(1500.7, default=30, maximum=600) == 2
        assert clamp_timeout_ms(1, default=30, maximum=600) == 1
        assert clamp_timeout_ms(0, default=30, maximum=600) == 30
        assert clamp_timeout_ms(-5, default=30, maximum=600) == 30
        assert clamp_timeout_ms(None, default=30, maximum=600) == 30
        assert clamp_timeout_ms(99_999_000, default=30, maximum=600) == 600

    def test_max_timeout_sec_1800_honored(self) -> None:
        assert clamp_timeout_ms(1_200_000, default=30, maximum=1800) == 1200
        assert clamp_timeout_ms(99_999_000, default=30, maximum=1800) == 1800
        res = json.loads(_handle_request({"code": "result = 42", "timeout_sec": 1200})["result_json"])
        assert res["status"] == "ok"
        assert res["result"] == 42
        res2 = json.loads(_handle_request({"code": "result = 43", "timeout_sec": 1200})["result_json"])
        assert res2["status"] == "ok"
        assert res2["result"] == 43


class TestExecuteLocal:
    def test_no_session_id_runs_isolated(self) -> None:
        r1 = json.loads(_handle_request({"code": "x = 7\nresult = x"})["result_json"])
        assert r1["status"] == "ok" and r1["result"] == 7
        r2 = json.loads(_handle_request({"code": "result = x"})["result_json"])
        assert r2["status"] == "error"

    def test_session_id_keeps_state(self) -> None:
        sid = "shared-test-session"
        r1 = json.loads(_handle_request({"code": "x = 11\nresult = x", "session_id": sid})["result_json"])
        assert r1["status"] == "ok" and r1["result"] == 11
        r2 = json.loads(_handle_request({"code": "result = x + 1", "session_id": sid})["result_json"])
        assert r2["status"] == "ok" and r2["result"] == 12

    def test_large_matrix_is_nested_lists_not_split_grid(self) -> None:
        r = json.loads(_handle_request({"code": "import numpy as np\nresult = np.arange(120).reshape(10, 12)"})["result_json"])
        assert r["status"] == "ok"
        assert isinstance(r["result"], list)
        assert r["result"][9][-1] == 119
        assert "__wa_payload__" not in (r["result"] if isinstance(r["result"], dict) else {})

    def test_nan_in_result_is_null(self) -> None:
        r = json.loads(_handle_request({"code": "result = float('nan')"})["result_json"])
        assert r["status"] == "ok"
        assert r["result"] is None
        json.dumps(r, allow_nan=False)

    def test_init_script_shared_seeds_session(self) -> None:
        sid = "shared-init-session"
        r1 = json.loads(_handle_request({"code": "CELL = 1\nresult = HELPER + 1", "session_id": sid, "init_script": "HELPER = 41"})["result_json"])
        assert r1["status"] == "ok", r1
        assert r1["result"] == 42
        r2 = json.loads(_handle_request({"code": "result = HELPER + CELL + 1", "session_id": sid, "init_script": "HELPER = 41"})["result_json"])
        assert r2["status"] == "ok", r2
        assert r2["result"] == 43

    def test_init_script_isolated_seeds_request(self) -> None:
        r = json.loads(_handle_request({"code": "result = HELPER", "init_script": "HELPER = 7"})["result_json"])
        assert r["status"] == "ok", r
        assert r["result"] == 7

    @pytest.mark.usefixtures("fresh_sandbox_sessions")
    def test_init_script_runs_once_isolated(self) -> None:
        from plugin.scripting.venv import venv_sandbox as vs

        init = "ONCE_ISO = 7"
        with patch.object(vs, "_run_on_executor", wraps=vs._run_on_executor) as mock_run:
            r1 = json.loads(_handle_request({"code": "result = ONCE_ISO", "init_script": init})["result_json"])
            r2 = json.loads(_handle_request({"code": "result = ONCE_ISO + 1", "init_script": init})["result_json"])
        assert r1["status"] == "ok" and r1["result"] == 7, r1
        assert r2["status"] == "ok" and r2["result"] == 8, r2
        # One init execution + two isolated cell executions (not init twice).
        assert mock_run.call_count == 3

    @pytest.mark.usefixtures("fresh_sandbox_sessions")
    def test_init_script_runs_once_shared(self) -> None:
        from plugin.scripting.venv import venv_sandbox as vs

        sid = "shared-init-once"
        init = "ONCE_SHARED = 10"
        with patch.object(vs, "_run_on_executor", wraps=vs._run_on_executor) as mock_run:
            r1 = json.loads(_handle_request({"code": "result = ONCE_SHARED", "session_id": sid, "init_script": init})["result_json"])
            r2 = json.loads(_handle_request({"code": "result = ONCE_SHARED + 1", "session_id": sid, "init_script": init})["result_json"])
        assert r1["status"] == "ok" and r1["result"] == 10, r1
        assert r2["status"] == "ok" and r2["result"] == 11, r2
        assert mock_run.call_count == 3

    @pytest.mark.usefixtures("fresh_sandbox_sessions")
    @pytest.mark.parametrize("removed", [None, "  \n\t"], ids=["absent", "blank"])
    def test_shared_init_removed_drops_old_bindings(self, removed: str | None) -> None:
        sid = "shared-init-removed"
        r1 = json.loads(_handle_request({"code": "CELL = 1\nresult = OLD_INIT", "session_id": sid, "init_script": "OLD_INIT = 5"})["result_json"])
        assert r1["status"] == "ok" and r1["result"] == 5, r1
        r2 = json.loads(_handle_request({"code": "result = OLD_INIT", "session_id": sid, "init_script": removed})["result_json"])
        assert r2["status"] == "error" and "OLD_INIT" in r2["error"], r2


class TestComputeHttp:
    def test_health(self, compute_url: str) -> None:
        with urllib.request.urlopen(f"{compute_url}/health") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data["status"] == "healthy"
            assert data["service"] == "python-compute"
            assert data["version"] == EXTENSION_VERSION

    def test_health_answers_while_listener_thread_is_blocked(self) -> None:
        """A cell holds the only listener thread. /health must still return.

        The old path peeked the socket and, on a miss, queued the probe on
        the same pool the cell occupies.
        """
        from compute_service.server import WSGIDualStackServer

        port = get_free_port()
        hold = threading.Event()
        started = threading.Event()

        def execute_fn(**_kwargs):
            started.set()
            assert hold.wait(timeout=10)
            return {"status": "ok", "result_json": b'{"status":"ok","result":1,"stdout":""}'}

        app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=port, workers=1), execute_fn=execute_fn)
        server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
        server.set_app(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        poster: threading.Thread | None = None
        try:

            def _post() -> None:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/execute", data=json.dumps({"code": "result = 1"}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    assert resp.status == 200

            poster = threading.Thread(target=_post)
            poster.start()
            assert started.wait(timeout=5)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode())["status"] == "healthy"
        finally:
            hold.set()
            if poster is not None:
                poster.join(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_health_never_starved_when_worker_semaphore_is_saturated(self) -> None:
        """When calculation requests wait on the worker semaphore, /health must still respond immediately.

        Execute admission waits for a permit while half the request budget remains
        instead of returning 503 at once. /health has a thread of its own. The
        overflow calls return 200 once the in-flight calculation releases the permit.
        """
        from compute_service.server import WSGIDualStackServer

        port = get_free_port()
        hold = threading.Event()
        started = threading.Event()

        def execute_fn(**_kwargs: Any) -> dict[str, Any]:
            started.set()
            assert hold.wait(timeout=10)
            return {"status": "ok", "result_json": b'{"status":"ok","result":1,"stdout":""}'}

        # 1 worker, semaphore size 1. listener_threads=8: overflow waits on the
        # permit instead of a fast 503.
        sem = threading.Semaphore(1)
        app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=port, workers=1), execute_fn=execute_fn, semaphore=sem)
        server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
        server.set_app(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        posters: list[threading.Thread] = []
        results: list[list[Any]] = [[] for _ in range(6)]
        try:

            def _post(out_list: list[Any]) -> None:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/execute", data=json.dumps({"code": "result = 1"}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        out_list.append((resp.status, json.loads(resp.read().decode())))
                except urllib.error.HTTPError as exc:
                    out_list.append((exc.code, json.loads(exc.read().decode())))
                except Exception as exc:
                    out_list.append((599, str(exc)))

            # Six posters, one worker permit. Listener threads are max(8, 1 + 4) = 8.
            # Overflow waits. Health must still return, and every execute is 200
            # once the permit is released.
            for idx in range(6):
                p = threading.Thread(target=_post, args=(results[idx],))
                p.start()
                posters.append(p)

            assert started.wait(timeout=5)
            # The active calculation is still held, and hold is only set in finally.
            # A starved /health waits for that permit and so never returns here: it
            # hits the urlopen timeout. Serving /health takes ~40us; the bound only
            # has to absorb this xdist worker's GIL and CPU contention (CI saw 0.513s
            # with 6 workers on a 4-vCPU runner), so 2s keeps it well clear of that.
            t0 = time.perf_counter()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                t_elapsed = time.perf_counter() - t0
                assert resp.status == 200
                assert json.loads(resp.read().decode())["status"] == "healthy"
                assert t_elapsed < 2.0, f"/health took too long: {t_elapsed:.3f}s"

            # The in-flight calculation still holds the permit. Overflow must be
            # waiting, not already answered with 503.
            time.sleep(0.05)
            assert not any(item for item in results), f"overflow answered while the worker was held: {results!r}"
        finally:
            hold.set()
            for p in posters:
                p.join(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        statuses = [r[0][0] for r in results if r]
        assert statuses.count(200) == 6
        assert statuses.count(503) == 0

    def test_slow_upload_waits_when_workers_busy(self) -> None:
        """When workers are busy, a new request waits instead of returning 503.

        The body stays unread until a permit is held. /health still answers
        during that short wait.
        """
        from compute_service.server import WSGIDualStackServer

        port = get_free_port()
        hold = threading.Event()
        started = threading.Event()

        def execute_fn(**_kwargs: Any) -> dict[str, Any]:
            started.set()
            assert hold.wait(timeout=10)
            return {"status": "ok", "result_json": b'{"status":"ok","result":1,"stdout":""}'}

        sem = threading.Semaphore(1)
        app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=port, workers=1), execute_fn=execute_fn, semaphore=sem)
        server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
        server.set_app(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        poster: threading.Thread | None = None
        try:

            def _post() -> None:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/execute", data=json.dumps({"code": "result = 1"}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=15):
                        pass
                except Exception:
                    pass

            poster = threading.Thread(target=_post)
            poster.start()
            assert started.wait(timeout=5)

            # Send headers with Content-Length: 1000000 but send no body data.
            # Admission waits for a permit before the body is read, so this
            # does not get an immediate 503.
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.4)
            sock.connect(("127.0.0.1", port))
            req_headers = b"POST /v1/execute HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n"
            sock.sendall(req_headers)
            try:
                early = sock.recv(4096)
            except OSError:
                early = b""
            assert b"503 Service Unavailable" not in early

            # /health remains immediately responsive
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode())["status"] == "healthy"
            sock.close()
        finally:
            hold.set()
            if poster is not None:
                poster.join(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_brief_pool_wait_returns_200_not_503(self) -> None:
        """A permit held for a few milliseconds queues the next call. It does not 503.

        This service runs at 200-400 rps, so that wait is the steady state.
        """
        hold = threading.Event()
        started = threading.Event()
        release_seen = threading.Event()

        def execute_fn(**_kwargs: Any) -> dict[str, Any]:
            if not started.is_set():
                started.set()
                assert hold.wait(timeout=5)
                release_seen.set()
            return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

        sem = threading.Semaphore(1)
        entered_wait = threading.Event()
        real_acquire = sem.acquire

        def watching_acquire(*args: Any, **kwargs: Any) -> bool:
            if started.is_set() and not release_seen.is_set():
                entered_wait.set()
            acquired = real_acquire(*args, **kwargs)
            return bool(acquired)

        sem.acquire = watching_acquire  # type: ignore[method-assign]
        app = create_wsgi_app(ComputeSettings(workers=1), execute_fn=execute_fn, semaphore=sem)
        body = json.dumps({"code": "result = 1"}).encode("utf-8")
        first = threading.Thread(target=lambda: _wsgi_post(app, body, path="/v1/execute"))
        first.start()
        assert started.wait(timeout=5)
        answered = threading.Event()
        outcome: dict[str, tuple[str, dict[str, Any]]] = {}

        def second() -> None:
            status, _headers, parsed = _wsgi_post(app, body, path="/v1/execute")
            outcome["out"] = (status, parsed)
            answered.set()

        waiter = threading.Thread(target=second)
        waiter.start()
        assert entered_wait.wait(timeout=5)
        assert not answered.is_set()
        hold.set()
        assert answered.wait(timeout=5)
        first.join(timeout=5)
        waiter.join(timeout=5)
        status, parsed = outcome["out"]
        assert status.startswith("200")
        assert parsed.get("code") != "WORKER_POOL_BUSY"

    def test_pool_busy_until_deadline_returns_503(self) -> None:
        """503 only after the admission wait runs out, not on a brief busy.

        The admission wait is half the request budget (0.5 s here, 15 s of
        the 30 s production default), recorded at the semaphore.
        """
        hold = threading.Event()
        started = threading.Event()
        sem = _RecordingSemaphore(1)

        def execute_fn(**_kwargs: Any) -> dict[str, Any]:
            started.set()
            assert hold.wait(timeout=5)
            return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

        app = create_wsgi_app(ComputeSettings(workers=1, default_timeout_sec=1), execute_fn=execute_fn, semaphore=sem)
        body = json.dumps({"code": "result = 1"}).encode("utf-8")
        first = threading.Thread(target=lambda: _wsgi_post(app, body, path="/v1/execute"))
        first.start()
        assert started.wait(timeout=5)
        status, _headers, parsed = _wsgi_post(app, body, path="/v1/execute")
        hold.set()
        first.join(timeout=5)
        assert len(sem.recorded_timeouts) == 1
        assert sem.recorded_timeouts[0] is not None and 0.2 <= sem.recorded_timeouts[0] <= 0.6
        assert status.startswith("503")
        assert parsed.get("code") == "WORKER_POOL_BUSY"

    def test_simple_execution(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": "result = 3 ** 4"})
        assert body["status"] == "ok"
        assert body["result"] == 81

    @pytest.mark.nightly
    def test_id_echo_on_success(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"id": "test-req-1", "code": "result = 42"})
        assert body["status"] == "ok"
        assert body["result"] == 42
        assert body.get("id") == "test-req-1"

    def test_id_echo_on_execution_error(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"id": "test-req-err", "code": "import subprocess\nresult = 1"})
        assert body["status"] == "error"
        assert body.get("id") == "test-req-err"

    def test_id_echo_on_bad_request(self, compute_url: str) -> None:
        req = urllib.request.Request(f"{compute_url}/v1/execute", data=json.dumps({"id": "test-bad-req", "code": 12345}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body.get("id") == "test-bad-req"
        assert body.get("status") == "error"

    def test_numpy_mean(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": "import numpy as np\nresult = float(np.mean(data))", "data": [[10, 20, 30, 40]]})
        assert body["status"] == "ok"
        assert body["result"] == 25.0

    @pytest.mark.nightly
    def test_error_field_not_only_message(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": "import subprocess\nresult = 1"})
        assert body["status"] == "error"
        assert "not allowed" in body.get("error", "")

    @pytest.mark.nightly
    def test_harmless_os_read_allowed(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": "import os\nresult = os.name"})
        assert body["status"] == "ok"
        assert isinstance(body["result"], str)

    @pytest.mark.nightly
    def test_ndarray_matrix_over_http(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": "import numpy as np\nresult = np.array([[1.0, float('nan')], [3.0, 4.0]])"})
        assert body["status"] == "ok"
        assert body["result"] == [[1.0, None], [3.0, 4.0]]

    def test_shared_session_via_query_param(self, compute_url: str) -> None:
        sid = "http-query-session-1"
        r1 = _post_execute(compute_url, {"code": "x = 42\nresult = x", "mode": "shared"}, path=f"?session_id={sid}")
        assert r1["status"] == "ok" and r1["result"] == 42
        r2 = _post_execute(compute_url, {"code": "result = x + 8", "mode": "shared"}, path=f"?session_id={sid}")
        assert r2["status"] == "ok" and r2["result"] == 50

    def test_url_encoded_query_param(self, compute_url: str) -> None:
        r1 = _post_execute(compute_url, {"code": "x = 99\nresult = x", "mode": "shared"}, path="?session_id=my%20doc%202026")
        assert r1["status"] == "ok" and r1["result"] == 99
        r2 = _post_execute(compute_url, {"code": "result = x", "mode": "shared"}, path="?session_id=my%20doc%202026")
        assert r2["status"] == "ok" and r2["result"] == 99

    def test_session_id_in_json_body_returns_400(self, compute_url: str) -> None:
        value, value_2, value_3, expected, value_4 = ("session_id", "body-sid-req", "bad-body-sid", "body-sid-req", "query parameter")
        req = urllib.request.Request(f"{compute_url}/v1/execute", data=json.dumps({"id": value_2, "code": "result = 1", value: value_3}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body.get("id") == expected
        assert body.get("status") == "error"
        assert value_4 in body.get("error", "")

    def test_session_reset_clears_shared_names(self, compute_url: str) -> None:
        """After shared executes, reset drops the kernel so later shared code cannot see prior names."""
        sid = "http-reset-session-1"
        r1 = _post_execute(compute_url, {"code": "prior_name = 7\nresult = prior_name", "mode": "shared"}, path=f"?session_id={sid}")
        assert r1["status"] == "ok" and r1["result"] == 7

        req = urllib.request.Request(f"{compute_url}/v1/session/reset?session_id={sid}", data=json.dumps({"id": "reset-corr"}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            reset_body = json.loads(resp.read().decode("utf-8"))
        assert reset_body.get("status") == "ok"
        assert reset_body.get("id") == "reset-corr"

        r2 = _post_execute(compute_url, {"code": "result = prior_name", "mode": "shared"}, path=f"?session_id={sid}")
        assert r2["status"] == "error"
        assert "prior_name" in r2.get("error", "") or "NameError" in r2.get("error", "")

    @pytest.mark.nightly
    def test_matplotlib_images_top_level(self, compute_url: str) -> None:
        body = _post_execute(compute_url, {"code": ("import matplotlib.pyplot as plt\nfig, ax = plt.subplots()\nax.plot([0, 1], [0, 1])\nresult = fig")})
        assert body["status"] == "ok"
        assert body.get("result") is None
        images = body.get("images") or []
        assert len(images) == 1
        assert images[0].get("format") == "png"
        decoded = base64.b64decode(images[0]["data_b64"])
        assert decoded.startswith(b"\x89PNG\r\n\x1a\n")

    @pytest.mark.nightly
    def test_response_rejects_literal_nan_token(self, compute_url: str) -> None:
        # Server uses allow_nan=False; body was already loaded by json.loads in _post_execute
        body = _post_execute(compute_url, {"code": "result = [float('nan'), float('inf')]"})
        assert body["result"] == [None, None]

    def test_dual_stack_connectivity(self, compute_server_info) -> None:
        port, server = compute_server_info
        has_ipv6 = hasattr(server, "sockets") and any(s.family == socket.AF_INET6 for s in server.sockets)
        if not has_ipv6 and server.address_family != socket.AF_INET6:
            pytest.skip("IPv6 dual-stack not supported or fallback occurred")

        # Test IPv4 localhost
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode())["status"] == "healthy"

        # Test IPv6 localhost
        with urllib.request.urlopen(f"http://[::1]:{port}/health") as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode())["status"] == "healthy"


class TestComputeSettings:
    def test_log_level_default_and_custom(self) -> None:
        s1 = load_settings(environ={})
        assert s1.log_level == "INFO"

        s2 = load_settings(environ={"PYTHON_COMPUTE_LOG_LEVEL": "debug"})
        assert s2.log_level == "DEBUG"

        s3 = load_settings(environ={"PYTHON_COMPUTE_LOG_LEVEL": "warn"})
        assert s3.log_level == "WARNING"

        s4 = load_settings(environ={"PYTHON_COMPUTE_LOG_LEVEL": "WARNING"})
        assert s4.log_level == "WARNING"

        with pytest.raises(Exception) as exc_info:
            load_settings(environ={"PYTHON_COMPUTE_LOG_LEVEL": "INVALID_LEVEL"})
        assert "Invalid log_level" in str(exc_info.value)

    def test_keyless_ok(self) -> None:
        s = load_settings(environ={"PYTHON_COMPUTE_HOST": "127.0.0.1", "PYTHON_COMPUTE_PORT": "8000"})
        assert s.host == "127.0.0.1"
        assert not s.auth_required

    def test_settings_repr_hides_api_key(self) -> None:
        s = ComputeSettings(api_key="super-secret-key")
        r = repr(s)
        assert "super-secret-key" not in r
        assert "api_key" not in r

    def test_keyless_cors_and_dns_rebinding(self) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda sid, **_kw: {"status": "ok"})

        # Origin header gets 403
        status, headers, body = _wsgi_post(app, b"{}", headers={"Origin": "http://evil.example"})
        assert status.startswith("403")
        assert body.get("code") == "CROSS_ORIGIN_REFUSED"

        # Host header not loopback gets 403
        status, headers, body = _wsgi_post(app, b"{}", headers={"Host": "evil.example:8000"})
        assert status.startswith("403")
        assert body.get("code") == "CROSS_ORIGIN_REFUSED"

        # No Origin, loopback Host gets 400 (which means it passed the CORS pre-check and failed on empty body execute)
        status, headers, body = _wsgi_post(app, b"{}", headers={"Host": "127.0.0.1:8000"})
        assert status.startswith("400")

        # No Origin and no Host is 403. HTTP/1.0 may omit Host; a missing Host must not skip the loopback check.
        status, headers, body = _wsgi_post(app, b"{}", headers={}, send_host=False)
        assert status.startswith("403")
        assert body.get("code") == "CROSS_ORIGIN_REFUSED"

    @pytest.mark.parametrize(
        ("host", "allowed"),
        [
            ("[::1]", True),
            ("[::1]:8000", True),
            ("[::1]evil.com", False),
            ("[::1", False),
            ("[::1]:", False),
            ("[::1]:evil", False),
        ],
    )
    def test_keyless_bracketed_ipv6_host_validation(self, host: str, allowed: bool) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda sid, **_kw: {"status": "ok"})
        status, _headers, body = _wsgi_post(app, b"{}", headers={"Host": host})
        if allowed:
            assert status.startswith("400")
            assert body.get("code") != "CROSS_ORIGIN_REFUSED"
        else:
            assert status.startswith("403")
            assert body.get("code") == "CROSS_ORIGIN_REFUSED"

    def test_keyed_cors_and_dns_rebinding_allowed(self) -> None:
        app = create_wsgi_app(ComputeSettings(api_key="secret"), reset_fn=lambda sid, **_kw: {"status": "ok"})

        # Valid key, cross-origin/non-loopback host is accepted (returns 400 because body is empty, not 403 CORS)
        status, headers, body = _wsgi_post(app, b"{}", headers={"Origin": "http://evil.example", "Host": "evil.example:8000", "Authorization": "Bearer secret"})
        assert status.startswith("400")
        assert body.get("code") != "CROSS_ORIGIN_REFUSED"

        # A key allows a missing Host. The loopback check is keyless only.
        status, headers, body = _wsgi_post(app, b"{}", headers={"Authorization": "Bearer secret"}, send_host=False)
        assert status.startswith("400")
        assert body.get("code") != "CROSS_ORIGIN_REFUSED"

    def test_wildcard_without_key_is_rejected(self) -> None:
        """A non-loopback bind without a key must fail inside load_settings."""
        with pytest.raises(ConfigError, match="API key"):
            load_settings(environ={"PYTHON_COMPUTE_HOST": "0.0.0.0", "PYTHON_COMPUTE_PORT": "8000"})
        with pytest.raises(ConfigError, match="API key"):
            load_settings(environ={"PYTHON_COMPUTE_HOST": "::"})
        with pytest.raises(ConfigError, match="API key"):
            ComputeSettings(host="0.0.0.0")

    def test_env_api_key_and_host(self) -> None:
        s = load_settings(environ={"PYTHON_COMPUTE_HOST": "0.0.0.0", "PYTHON_COMPUTE_PORT": "9001", "PYTHON_COMPUTE_API_KEY": "secret-token"})
        assert s.host == "0.0.0.0"
        assert s.port == 9001
        assert s.api_key == "secret-token"
        assert s.auth_required

    def test_key_file_strips_trailing_newline(self, tmp_path) -> None:
        key_path = tmp_path / "key"
        key_path.write_text("abc123\n", encoding="utf-8")
        s = load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.api_key == "abc123"

    def test_cli_key_file_beats_env_key(self, tmp_path) -> None:
        key_path = tmp_path / "key"
        key_path.write_text("from-file", encoding="utf-8")
        s = load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_API_KEY": "from-env", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.api_key == "from-file"

    def test_config_json_nested(self, tmp_path) -> None:
        cfg = tmp_path / "python-compute.json"
        key_path = tmp_path / "secret"
        key_path.write_text("json-secret", encoding="utf-8")
        cfg.write_text(json.dumps({"listen": {"host": "127.0.0.1", "port": 8123}, "auth": {"api_key_file": str(key_path)}, "limits": {"max_body_bytes": 4096, "default_timeout_sec": 12, "idle_worker_ttl_sec": 1800.0}}), encoding="utf-8")
        s = load_settings(config_path=cfg, environ={})
        assert s.port == 8123
        assert s.api_key == "json-secret"
        assert s.max_body_bytes == 4096
        assert s.default_timeout_sec == 12
        assert s.idle_worker_ttl_sec == 1800.0

    def test_image_formats_default(self) -> None:
        assert load_settings(environ={}).image_formats == ("png", "jpeg", "webp")
        assert ComputeSettings().image_formats == ("png", "jpeg", "webp")

    def test_image_formats_json_section(self, tmp_path) -> None:
        cfg = tmp_path / "images.json"
        cfg.write_text(json.dumps({"images": {"formats": ["webp", "PNG"]}, "listen": {"host": "127.0.0.1"}}), encoding="utf-8")
        s = load_settings(config_path=cfg, environ={})
        assert s.image_formats == ("webp", "png")

    def test_image_formats_env(self) -> None:
        s = load_settings(environ={"PYTHON_COMPUTE_IMAGE_FORMATS": "svg, png", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.image_formats == ("svg", "png")
        folded = load_settings(environ={"PYTHON_COMPUTE_IMAGE_FORMATS": "JPEG, Png", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert folded.image_formats == ("jpeg", "png")

    def test_image_formats_svg_allowed(self, tmp_path) -> None:
        assert ComputeSettings(image_formats=("svg",)).image_formats == ("svg",)
        cfg = tmp_path / "svg.json"
        cfg.write_text(json.dumps({"images": {"formats": ["SVG", "png"]}, "listen": {"host": "127.0.0.1"}}), encoding="utf-8")
        assert load_settings(config_path=cfg, environ={}).image_formats == ("svg", "png")

    @pytest.mark.parametrize(
        ("value", "match"),
        [
            pytest.param(["gif"], "Invalid image format 'gif'", id="gif"),
            pytest.param(["bmp"], "Invalid image format 'bmp'", id="bmp"),
            pytest.param([], "must not be empty", id="empty-list"),
            pytest.param(["png", "png"], "Duplicate image format 'png'", id="duplicate"),
            pytest.param(["png", "PNG"], "Duplicate image format 'png'", id="duplicate-case"),
            pytest.param("png,PNG", "Duplicate image format 'png'", id="duplicate-env-string"),
        ],
    )
    def test_image_formats_rejected(self, value: Any, match: str) -> None:
        with pytest.raises(ConfigError, match=match):
            ComputeSettings(image_formats=value)

    def test_image_formats_empty_json_list_rejected(self, tmp_path) -> None:
        cfg = tmp_path / "empty-images.json"
        cfg.write_text(json.dumps({"images": {"formats": []}, "listen": {"host": "127.0.0.1"}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="must not be empty"):
            load_settings(config_path=cfg, environ={})

    def test_image_formats_unknown_key_rejected(self, tmp_path) -> None:
        cfg = tmp_path / "bad-images.json"
        cfg.write_text(json.dumps({"images": {"quality": 80}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="Unknown images key 'quality'"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ({"port": 8123, "workers": 3}, "Unknown config key 'port'"),
            ({"limits": {"unknown_limit": 5}}, "Unknown limits key 'unknown_limit'"),
            ({"engine": {"compiled": True}}, "Unknown config key 'engine'"),
        ],
    )
    def test_unknown_config_keys_rejected(self, tmp_path, payload: dict[str, Any], match: str) -> None:
        cfg = tmp_path / "unknown.json"
        cfg.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ConfigError, match=match):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

    def test_unknown_env_ignored(self) -> None:
        ignored = load_settings(environ={"PYTHON_COMPUTE_UNKNOWN_SETTING": "9", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert ignored.workers == 2

    def test_raw_api_key_in_json_fails_closed(self, tmp_path) -> None:
        cfg = tmp_path / "python-compute.json"
        cfg.write_text(json.dumps({"auth": {"api_key": "from-json"}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="api_key"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        cfg.write_text(json.dumps({"api_key": "top-level"}), encoding="utf-8")
        with pytest.raises(ConfigError, match="api_key"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

    def test_idle_worker_ttl_env(self) -> None:
        s = load_settings(environ={"PYTHON_COMPUTE_IDLE_WORKER_TTL_SEC": "7200.0", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.idle_worker_ttl_sec == 7200.0

    def test_cli_host_overrides_config(self, tmp_path) -> None:
        cfg = tmp_path / "cfg.json"
        cfg.write_text(json.dumps({"listen": {"host": "0.0.0.0", "port": 8000}}), encoding="utf-8")
        s = load_settings({"host": "127.0.0.1"}, config_path=cfg, environ={})
        assert s.host == "127.0.0.1"
        assert not s.auth_required

    def test_env_overrides_json_config(self, tmp_path) -> None:
        """Environment variables must take precedence over JSON config values (#1365)."""
        cfg = tmp_path / "cfg.json"
        cfg.write_text(json.dumps({"listen": {"port": 8000}, "limits": {"default_timeout_sec": 15, "workers": 3}}), encoding="utf-8")
        s = load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1", "PYTHON_COMPUTE_PORT": "9000", "PYTHON_COMPUTE_DEFAULT_TIMEOUT_SEC": "25", "PYTHON_COMPUTE_WORKERS": "4"})
        assert s.port == 9000
        assert s.default_timeout_sec == 25
        assert s.workers == 4

    def test_workers_default(self) -> None:
        s = load_settings(environ={})
        assert s.workers == 2
        assert s.threads == 2  # workers + ocr_workers, vision off
        direct = ComputeSettings()
        assert direct.workers == 2
        assert direct.threads == 2

    def test_workers_env_and_cli(self) -> None:
        s = load_settings(environ={"PYTHON_COMPUTE_WORKERS": "5", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.workers == 5
        assert s.threads == 5
        s2 = load_settings({"workers": 1}, environ={"PYTHON_COMPUTE_WORKERS": "5", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s2.workers == 1
        assert s2.threads == 1
        both = load_settings(environ={"PYTHON_COMPUTE_WORKERS": "4", "PYTHON_COMPUTE_OCR_WORKERS": "2", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert both.threads == 6

    def test_load_settings_empty_env_falls_back_to_default(self) -> None:
        s_empty = load_settings(environ={"PYTHON_COMPUTE_PORT": "", "PYTHON_COMPUTE_API_KEY": "", "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s_empty.port == 8000

    def test_ocr_timeout_exceeding_max_timeout_rejected(self) -> None:
        """ocr_timeout_sec cannot exceed max_timeout_sec (#1365)."""
        with pytest.raises(ConfigError, match="ocr_timeout_sec cannot exceed max_timeout_sec"):
            ComputeSettings(ocr_timeout_sec=700, max_timeout_sec=600)
        with pytest.raises(ConfigError, match="ocr_timeout_sec cannot exceed max_timeout_sec"):
            # When max_timeout_sec is lower than default ocr_timeout_sec (60)
            ComputeSettings(max_timeout_sec=30)
        with pytest.raises(ConfigError, match="ocr_timeout_sec cannot exceed max_timeout_sec"):
            load_settings(environ={"PYTHON_COMPUTE_HOST": "127.0.0.1", "PYTHON_COMPUTE_MAX_TIMEOUT_SEC": "30"})
        s = ComputeSettings(ocr_timeout_sec=20, max_timeout_sec=30)
        assert s.ocr_timeout_sec == 20
        assert s.max_timeout_sec == 30

    def test_workers_invalid(self) -> None:
        with pytest.raises(ConfigError):
            load_settings({"workers": 0}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

    @pytest.mark.parametrize(
        "value, value_2, value_3, match",
        [
            # Negative idle_worker_ttl_sec must be rejected by validate().
            pytest.param("neg_idle_ttl.json", "idle_worker_ttl_sec", 5, "idle_worker_ttl_sec", id="test_negative_idle_worker_ttl_rejected")
        ],
    )
    def test_negative_idle_worker_ttl_rejected(self, tmp_path, value, value_2, value_3, match) -> None:
        cfg = tmp_path / value
        cfg.write_text(json.dumps({"limits": {value_2: -value_3}}), encoding="utf-8")
        with pytest.raises(ConfigError, match=match):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

    def test_env_api_key_keeps_surrounding_spaces(self, tmp_path) -> None:
        """Env and key-file secrets must NOT be strip()ed; surrounding spaces round-trip intact."""
        key = " secret "
        s = load_settings(environ={"PYTHON_COMPUTE_API_KEY": key, "PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert s.api_key == key
        key_path = tmp_path / "key_spaces"
        # Leading and trailing spaces with no trailing newline
        key_path.write_bytes(b" secret ")
        from_file = load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert from_file.api_key == s.api_key

    def test_json_bool_and_fractional_int_fields_rejected(self, tmp_path) -> None:
        """JSON true and 8000.9 must not become a worker count or a port.

        int(True) is 1 and int(8000.9) is 8000. A whole-number float stays valid.
        """
        cfg = tmp_path / "cfg.json"
        cfg.write_text(json.dumps({"listen": {"port": 8000.9}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="Invalid integer for port"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

        cfg.write_text(json.dumps({"limits": {"workers": 2.2}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="Invalid integer for workers"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})

        cfg.write_text(json.dumps({"ocr": {"workers": True}}), encoding="utf-8")
        with pytest.raises(ConfigError, match="Invalid integer for ocr_workers"):
            load_settings(config_path=cfg, environ={})

        cfg.write_text(json.dumps({"listen": {"port": 8000.0}}), encoding="utf-8")
        loaded = load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert loaded.port == 8000

    def test_nonfinite_and_huge_numbers_are_config_errors(self, tmp_path) -> None:
        """Infinity / 1e9999 and an oversized JSON integer raise ConfigError.

        json.loads yields inf for those port values and int(inf) raises
        OverflowError; float() of an oversized JSON integer also raises
        OverflowError. Both are mapped to ConfigError.
        """
        for name, body in (("inf.json", '{"listen": {"port": Infinity}}'), ("huge-exp.json", '{"listen": {"port": 1e9999}}')):
            cfg = tmp_path / name
            cfg.write_text(body, encoding="utf-8")
            with pytest.raises(ConfigError, match="Invalid integer for port") as exc_info:
                load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
            assert isinstance(exc_info.value.__cause__, OverflowError)

        ttl = tmp_path / "ttl.json"
        ttl.write_text('{"limits": {"idle_worker_ttl_sec": ' + ("1" + "0" * 400) + "}}", encoding="utf-8")
        with pytest.raises(ConfigError, match="idle_worker_ttl_sec must be a number") as exc_info:
            load_settings(config_path=ttl, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert isinstance(exc_info.value.__cause__, OverflowError)

    @pytest.mark.parametrize("token", ["Infinity", "NaN", "1e9999"])
    def test_nonfinite_ttl_rejected_from_json_and_env(self, tmp_path, token: str) -> None:
        """Infinity, NaN, and 1e9999 must not land in a TTL.

        json.loads and float() turn those into inf/nan. inf < 0 and nan < 0
        are false, so the old >= 0 check let them through and the reaper
        never evicted.
        """
        field = "idle_worker_ttl_sec"
        env_name = "PYTHON_COMPUTE_IDLE_WORKER_TTL_SEC"
        cfg = tmp_path / "ttl.json"
        cfg.write_text(f'{{"limits": {{"{field}": {token}}}}}', encoding="utf-8")
        with pytest.raises(ConfigError, match=rf"{field} must be a finite number"):
            load_settings(config_path=cfg, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        with pytest.raises(ConfigError, match=rf"{field} must be a finite number"):
            load_settings(environ={"PYTHON_COMPUTE_HOST": "127.0.0.1", env_name: token})

    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
    def test_compute_settings_rejects_nonfinite_ttl(self, value: float) -> None:
        """Direct construction skips _as_float. validate() still rejects non-finite TTLs."""
        field = "idle_worker_ttl_sec"
        with pytest.raises(ConfigError, match=rf"{field} must be a finite number"):
            kwargs: dict[str, Any] = {field: value}
            ComputeSettings(**kwargs)

    def test_non_utf8_key_and_config_files_are_config_errors(self, tmp_path) -> None:
        """Binary key and config files raise ConfigError, not UnicodeDecodeError."""
        key_path = tmp_path / "key.bin"
        key_path.write_bytes(b"\xff\xfe")
        with pytest.raises(ConfigError, match="api_key_file") as exc_info:
            load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert isinstance(exc_info.value.__cause__, UnicodeDecodeError)

        cfg = tmp_path / "cfg.bin"
        cfg.write_bytes(b"\xff\xfe")
        with pytest.raises(ConfigError, match="Cannot read config file") as exc_info:
            load_settings(config_path=cfg, environ={})
        assert isinstance(exc_info.value.__cause__, UnicodeDecodeError)

    def test_unreadable_key_file_reports_uid_and_mode(self, tmp_path) -> None:
        """Permission denied includes the process uid and the file mode and owner.

        A mode-600 mount read as another uid looks like a bad filename without
        those details. Root ignores mode bits, so this only runs unprivileged.
        Mode 000 is restored so the tmp directory can be deleted.
        """

        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            pytest.skip("mode 000 is still readable as root")
        key_path = tmp_path / "key"
        key_path.write_text("secret", encoding="utf-8")
        key_path.chmod(0)
        try:
            with pytest.raises(ConfigError, match="Cannot read api_key_file") as exc_info:
                load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
            message = str(exc_info.value)
        finally:
            key_path.chmod(0o600)
        assert f"process uid={os.geteuid()}" in message
        assert "file mode=0" in message
        assert f"owner={os.getuid()}" in message
        assert isinstance(exc_info.value.__cause__, PermissionError)

    def test_dual_stack_port_zero_bind(self) -> None:
        """Verify WSGIDualStackServer binds cleanly when port=0 and assigns matching port."""
        from compute_service.server import WSGIDualStackServer

        server = WSGIDualStackServer("127.0.0.1", 0, listener_threads=16)
        try:
            assert len(server.sockets) >= 1
            port = server.server_address[1]
            assert port > 0
            for sock in server.sockets:
                assert sock.getsockname()[1] == port
        finally:
            server.server_close()


@pytest.fixture(scope="class")
def auth_server():
    """One HTTP server for the class; clear `executed` between tests via autouse below."""
    port = get_free_port()
    from compute_service.server import WSGIDualStackServer

    executed: list[str] = []

    def fake_execute(**kwargs):
        executed.append(kwargs["code"])
        return {"status": "ok", "result": 1, "stdout": ""}

    reset_calls: list[str] = []

    def fake_reset(session_id: str, **_kw):
        reset_calls.append(session_id)
        return {"status": "ok"}

    settings = ComputeSettings(host="127.0.0.1", port=port, api_key="correct-secret")
    app = create_wsgi_app(settings, execute_fn=fake_execute, reset_fn=fake_reset)
    server = WSGIDualStackServer("127.0.0.1", port, listener_threads=16)
    server.set_app(app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", executed, reset_calls
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


class TestBearerAuthHttp:
    @pytest.fixture(autouse=True)
    def _clear_executed(self, auth_server):
        _url, executed, reset_calls = auth_server
        executed.clear()
        reset_calls.clear()
        yield

    def _post(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(f"{url}/v1/execute", data=json.dumps({"code": "result = 1"}).encode("utf-8"), headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8")
            return err.code, json.loads(body) if body else {}

    def test_health_public(self, auth_server) -> None:
        url, executed, reset_calls = auth_server
        with urllib.request.urlopen(f"{url}/health") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["status"] == "healthy"
            assert data["service"] == "python-compute"
            assert data["version"] == EXTENSION_VERSION
        assert executed == []
        assert reset_calls == []

    def test_correct_bearer(self, auth_server) -> None:
        url, executed, _reset_calls = auth_server
        status, body = self._post(url, {"Authorization": "Bearer correct-secret"})
        assert status == 200
        assert body["result"] == 1
        assert executed == ["result = 1"]

    def test_missing_bearer(self, auth_server) -> None:
        url, executed, _reset_calls = auth_server
        status, body = self._post(url)
        assert status == 401
        assert body.get("status") == "error"
        assert executed == []

    def test_wrong_bearer(self, auth_server) -> None:
        url, executed, _reset_calls = auth_server
        status, body = self._post(url, {"Authorization": "Bearer wrong"})
        assert status == 401
        assert executed == []

    def test_malformed_bearer(self, auth_server) -> None:
        url, executed, _reset_calls = auth_server
        status, _body = self._post(url, {"Authorization": "Token correct-secret"})
        assert status == 401
        assert executed == []

    def test_www_authenticate_header(self, auth_server) -> None:
        url, _executed, _reset_calls = auth_server
        req = urllib.request.Request(f"{url}/v1/execute", data=b'{"code":"result=1"}', headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req)
        assert ei.value.headers.get("WWW-Authenticate") == "Bearer"

    def test_hmac_rejects_tokens_of_different_length(self, auth_server) -> None:
        """Removing the len() pre-check means compare_digest is always called.
        Tokens of any length that don't match must still be rejected with 401."""
        url, executed, _reset_calls = auth_server
        # shorter, longer, empty — all must be rejected
        for bad_token in ["x", "correct-secret-plus-extra", ""]:
            status, body = self._post(url, {"Authorization": f"Bearer {bad_token}"})
            assert status == 401, f"Expected 401 for token {bad_token!r}, got {status}"
            assert body.get("status") == "error"
        assert executed == []

    def _post_reset(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(f"{url}/v1/session/reset?session_id=auth-reset-1", data=b"{}", headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8")
            return err.code, json.loads(body) if body else {}

    def test_reset_correct_bearer(self, auth_server) -> None:
        url, executed, reset_calls = auth_server
        status, body = self._post_reset(url, {"Authorization": "Bearer correct-secret"})
        assert status == 200
        assert body.get("status") == "ok"
        assert reset_calls == ["auth-reset-1"]
        assert executed == []

    def test_reset_missing_bearer(self, auth_server) -> None:
        url, executed, reset_calls = auth_server
        status, body = self._post_reset(url)
        assert status == 401
        assert body.get("status") == "error"
        assert reset_calls == []
        assert executed == []

    def test_reset_wrong_bearer(self, auth_server) -> None:
        url, executed, reset_calls = auth_server
        status, body = self._post_reset(url, {"Authorization": "Bearer wrong"})
        assert status == 401
        assert reset_calls == []
        assert executed == []


class TestRequestBodyLimits:
    def test_negative_content_length_is_400(self) -> None:
        app = create_wsgi_app(ComputeSettings(), execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": "-1", "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(b'{"code":"result=1"}' * 5000)}
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("400")
        parsed = json.loads(body)
        assert parsed["status"] == "error"
        assert parsed.get("code") == "BAD_FRAMING"

    @pytest.mark.parametrize("raw_len", ["+12", " 12 ", "1_0", "²", "-1", "0"])
    def test_execute_rejects_non_ascii_digit_content_length(self, raw_len: str) -> None:
        app = create_wsgi_app(ComputeSettings(), execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        payload = b'{"code":"result=1"}'
        environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": raw_len, "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(payload)}
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("400")
        parsed = json.loads(body)
        assert parsed["code"] == "BAD_FRAMING"
        assert parsed["error"] == "Invalid Content-Length"
        assert request_conn(environ).close_connection is True

    @pytest.mark.parametrize("raw_len", ["+12", " 12 ", "1_0", "+0", " 0 ", "²", "-1"])
    def test_reset_rejects_non_ascii_digit_content_length(self, raw_len: str) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda _sid, **_kw: {"status": "ok"})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        environ = {
            "PATH_INFO": "/v1/session/reset",
            "REQUEST_METHOD": "POST",
            "QUERY_STRING": "session_id=s1",
            "CONTENT_LENGTH": raw_len,
            "HTTP_HOST": "127.0.0.1",
            "wsgi.input": io.BytesIO(b'{"id":"r1"}'),
        }
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("400")
        parsed = json.loads(body)
        assert parsed["code"] == "BAD_FRAMING"
        assert parsed["error"] == "Invalid Content-Length"
        assert request_conn(environ).close_connection is True

    @pytest.mark.parametrize(("raw_len", "expected_close"), [(None, False), ("", False), ("0", False), ("12", True), ("+12", True), (" 12 ", True), ("1_0", True), ("+0", True), (" 0 ", True), ("-1", True), ("²", True)])
    def test_health_closes_connection_on_declared_or_invalid_content_length(self, raw_len: str | None, expected_close: bool) -> None:
        app = create_wsgi_app(ComputeSettings())
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        environ: dict[str, Any] = {"PATH_INFO": "/health", "REQUEST_METHOD": "GET", "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(b"")}
        if raw_len is not None:
            environ["CONTENT_LENGTH"] = raw_len
        _ = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("200")
        assert request_conn(environ).close_connection is expected_close

    @pytest.mark.parametrize("raw_len", ["+12", " 12 ", "1_0", "-1", "²"])
    def test_drain_body_closes_on_non_ascii_digit_content_length(self, raw_len: str) -> None:
        from compute_service.server import _drain_body_before_error

        stream = io.BytesIO(b"123456789012")
        environ = {"CONTENT_LENGTH": raw_len, "wsgi.input": stream}
        _drain_body_before_error(environ)
        assert request_conn(environ).close_connection is True
        assert stream.tell() == 0

    @pytest.mark.parametrize("raw_len", [None, ""])
    def test_execute_missing_content_length_keeps_missing_message(self, raw_len: str | None) -> None:
        app = create_wsgi_app(ComputeSettings(), execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        environ: dict[str, Any] = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(b"{}")}
        if raw_len is not None:
            environ["CONTENT_LENGTH"] = raw_len
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("400")
        parsed = json.loads(body)
        assert parsed["code"] == "BAD_FRAMING"
        assert parsed["error"] == "Missing Content-Length"
        assert request_conn(environ).close_connection is True

    @pytest.mark.parametrize("raw_len", [None, "", "0"])
    def test_reset_empty_or_zero_content_length_still_succeeds(self, raw_len: str | None) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda _sid, **_kw: {"status": "ok"})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        environ: dict[str, Any] = {
            "PATH_INFO": "/v1/session/reset",
            "REQUEST_METHOD": "POST",
            "QUERY_STRING": "session_id=s1",
            "HTTP_HOST": "127.0.0.1",
            "wsgi.input": io.BytesIO(b""),
        }
        if raw_len is not None:
            environ["CONTENT_LENGTH"] = raw_len
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("200")
        assert json.loads(body)["status"] == "ok"

    def test_truncated_body_returns_400(self) -> None:
        """wsgi.input.read() returning fewer bytes than CONTENT_LENGTH must yield 400, not a
        misleading 'Invalid JSON' error."""
        app = create_wsgi_app(ComputeSettings(), execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""})
        status_holder: list[str] = []

        def start_response(status: str, _headers: list) -> None:
            status_holder.append(status)

        real_body = json.dumps({"code": "result = 1"}).encode("utf-8")
        # Report more bytes than we actually provide
        truncated = real_body[: len(real_body) // 2]
        environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(real_body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(truncated)}
        body = b"".join(app(environ, start_response))
        assert status_holder[0].startswith("400")
        parsed = json.loads(body)
        assert parsed["status"] == "error"
        assert "truncated" in parsed["error"]
        assert parsed.get("code") == "BAD_FRAMING"

    def test_vision_unhandled_exception_is_json_500(self) -> None:
        fake_pool = MagicMock()
        fake_pool.execute.side_effect = RuntimeError("vision boom")
        app = create_wsgi_app(ComputeSettings(ocr_workers=1))
        with patch("compute_service.vision.get_vision_pool", return_value=fake_pool):
            status, _headers, body = _wsgi_vision_post(app, {"id": "v-x"}, b"png")
        assert status.startswith("500")
        assert body["status"] == "error"
        assert body.get("id") == "v-x"
        assert body["code"] == "INTERNAL_ERROR"
        assert "vision boom" not in body["error"]

    def test_execute_unhandled_exception_is_json_500(self) -> None:
        def boom_execute(*args, **kwargs):
            raise RuntimeError("execute boom")

        app = create_wsgi_app(ComputeSettings(), execute_fn=boom_execute)
        payload = json.dumps({"id": "ex-x", "code": "1+1"}).encode("utf-8")
        status, headers, body = _wsgi_post(app, payload, path="/v1/execute", headers={"Host": "127.0.0.1"})

        assert status.startswith("500")
        assert body["status"] == "error"
        assert body["code"] == "INTERNAL_ERROR"
        assert "execute boom" not in body["error"]
        assert body["id"] == "ex-x"

    def test_reset_unhandled_exception_is_json_500(self) -> None:
        def boom_reset(*args, **kwargs):
            raise RuntimeError("reset boom")

        app = create_wsgi_app(ComputeSettings(), reset_fn=boom_reset)
        payload = json.dumps({"id": "ex-x"}).encode("utf-8")
        status, headers, body = _wsgi_post(app, payload, path="/v1/session/reset", query="session_id=1", headers={"Host": "127.0.0.1"})

        assert status.startswith("500")
        assert body["status"] == "error"
        assert body["code"] == "INTERNAL_ERROR"
        assert "reset boom" not in body["error"]
        assert body["id"] == "ex-x"


class TestSessionResetHttp:
    @pytest.mark.parametrize(
        ("query", "payload", "expected_id"),
        [
            ("", b"{}", None),
            ("session_id=", b'{"id": "empty-sid"}', "empty-sid"),
            ("session_id=%20", b"{}", None),
        ],
    )
    def test_invalid_session_id_is_400(self, query: str, payload: bytes, expected_id: str | None) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda sid, **_kw: {"status": "ok"})
        status, _headers, body = _wsgi_post(app, payload, query=query)
        assert status.startswith("400")
        assert body.get("status") == "error"
        assert body.get("code") == "BAD_REQUEST_BODY"
        assert "session_id" in body.get("error", "")
        if expected_id is not None:
            assert body.get("id") == expected_id

    def test_session_id_in_body_is_400(self) -> None:
        reset_calls: list[str] = []

        def fake_reset(session_id: str, **_kw):
            reset_calls.append(session_id)
            return {"status": "ok"}

        app = create_wsgi_app(ComputeSettings(), reset_fn=fake_reset)
        status, _headers, body = _wsgi_post(app, json.dumps({"id": "body-sid", "session_id": "nope"}).encode("utf-8"), query="session_id=ok-query")
        assert status.startswith("400")
        assert body.get("id") == "body-sid"
        assert body.get("code") == "BAD_REQUEST_BODY"
        assert "query parameter" in body.get("error", "")
        assert reset_calls == []

    def test_unknown_session_is_200_ok(self) -> None:
        seen: list[str] = []

        def fake_reset(session_id: str, **_kw):
            seen.append(session_id)
            return {"status": "ok"}

        app = create_wsgi_app(ComputeSettings(), reset_fn=fake_reset)
        status, _headers, body = _wsgi_post(app, json.dumps({"id": "unk-1"}).encode("utf-8"), query="session_id=never-seen")
        assert status.startswith("200")
        assert body == {"id": "unk-1", "status": "ok"}
        assert seen == ["never-seen"]

    @pytest.mark.parametrize("value, query", [pytest.param(b"", "session_id=empty-body", id="test_empty_body_is_ok"), pytest.param(None, "session_id=no-cl", id="test_missing_content_length_is_ok")])
    def test_empty_body_is_ok(self, value, query) -> None:
        app = create_wsgi_app(ComputeSettings(), reset_fn=lambda sid, **_kw: {"status": "ok"})
        status, _headers, body = _wsgi_post(app, value, query=query)
        assert status.startswith("200")
        assert body == {"status": "ok"}

    def test_chunked_transfer_encoding_is_400(self) -> None:
        """Chunked Transfer-Encoding is rejected with 400 BAD_FRAMING on reset and execute."""
        reset_calls: list[str] = []

        def fake_reset(session_id: str, **_kw):
            reset_calls.append(session_id)
            return {"status": "ok"}

        app = create_wsgi_app(ComputeSettings(), reset_fn=fake_reset, execute_fn=lambda **_kw: {"status": "ok"})
        status, _headers, body = _wsgi_post(app, b"{}", query="session_id=chunked-sid", headers={"Transfer-Encoding": "chunked", "Content-Type": "application/json"})
        assert status.startswith("400")
        assert "chunked" in body.get("error", "").lower()
        assert body.get("code") == "BAD_FRAMING"
        assert reset_calls == []

        exec_status, _exec_headers, exec_body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute", headers={"Transfer-Encoding": "chunked", "Content-Type": "application/json"})
        assert exec_status.startswith("400")
        assert "chunked" in exec_body.get("error", "").lower()
        assert exec_body.get("code") == "BAD_FRAMING"

    def test_lease_failure_is_503(self) -> None:
        def busy_reset(_session_id: str, **_kw):
            return {"status": "error", "code": "WORKER_POOL_BUSY", "error": "Could not lease worker to reset session."}

        app = create_wsgi_app(ComputeSettings(), reset_fn=busy_reset)
        status, _headers, body = _wsgi_post(app, json.dumps({"id": "busy-1"}).encode("utf-8"), query="session_id=busy-sid")
        assert status.startswith("503")
        assert body.get("id") == "busy-1"
        assert body.get("status") == "error"
        assert body.get("code") == "WORKER_POOL_BUSY"

    @pytest.mark.parametrize(
        ("code", "expected_status", "req_id"),
        [
            pytest.param("WORKER_POOL_BUSY", "503", "ex-busy", id="pool-busy-503"),
            # A crash or empty frame may have run the cell, so it is not a retryable 503.
            pytest.param("WORKER_CRASHED", "500", "ex-dead", id="crash-not-retryable-500"),
            # A bad response frame killed the child; it is not a retryable 503.
            pytest.param("WORKER_IPC_ERROR", "500", "ex-ipc", id="ipc-error-not-retryable-500"),
            # An empty frame may have run the cell, so it is not a retryable 503.
            pytest.param("EMPTY_RESPONSE", "500", None, id="empty-response-not-retryable-500"),
            pytest.param("EXECUTION_TIMEOUT", "200", None, id="execution-timeout-stays-200"),
            # If the deadline expires between the handler pre-check and the pool check,
            # the pool returns QUEUE_TIMEOUT with no result_json; otherwise it would fall through to 200.
            pytest.param("QUEUE_TIMEOUT", "503", "q-late", id="queue-timeout-503"),
            pytest.param("SERVICE_SHUTDOWN", "503", "ex-down", id="shutdown-503"),
        ],
    )
    def test_execute_error_code_status_mapping(
        self, code: str, expected_status: str, req_id: str | None
    ) -> None:
        def fail_fn(**_kwargs):
            return {"status": "error", "code": code, "error": code}

        app = create_wsgi_app(ComputeSettings(), execute_fn=fail_fn)
        payload: dict[str, Any] = {"code": "result = 1"}
        if req_id is not None:
            payload["id"] = req_id
        status, _headers, body = _wsgi_post(app, json.dumps(payload).encode("utf-8"), path="/v1/execute")
        assert status.startswith(expected_status)
        assert body.get("code") == code
        if req_id is not None:
            assert body.get("id") == req_id

    @pytest.mark.parametrize(
        ("code", "expected_status"),
        [
            pytest.param("VISION_POOL_BUSY", "503", id="vision-pool-busy-503"),
            # Allowlist file failures return 400/413 client statuses.
            pytest.param("FILE_NOT_FOUND", "400", id="file-not-found-400"),
            pytest.param("FILE_TOO_LARGE", "413", id="file-too-large-413"),
            # VISION_UNAVAILABLE happens when the OCR module fails to import; must be 503.
            pytest.param("VISION_UNAVAILABLE", "503", id="vision-unavailable-503"),
            pytest.param("VISION_BACKEND_MISSING", "501", id="vision-backend-missing-501"),
        ],
    )
    def test_vision_error_code_status_mapping(self, code: str, expected_status: str) -> None:
        fake_pool = MagicMock()
        fake_pool.execute.return_value = {"id": "v-err", "status": "error", "code": code, "error": code}
        app = create_wsgi_app(ComputeSettings(ocr_workers=1))
        with patch("compute_service.vision.get_vision_pool", return_value=fake_pool):
            status, _headers, body = _wsgi_vision_post(app, {"id": "v-err"}, b"png")
        assert status.startswith(expected_status), code
        assert body.get("code") == code
        assert body.get("id") == "v-err"
        assert body.get("status") == "error"

    def test_non_ascii_bearer_and_key_file(self, tmp_path) -> None:
        """hmac.compare_digest on str raises TypeError for non-ASCII. That escaped the WSGI app."""
        from compute_service.server import authenticate_request

        key = "sécret-ключ"
        key_path = tmp_path / "key"
        key_path.write_text(key + "\n", encoding="utf-8")
        settings = load_settings({"api_key_file": key_path}, environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert settings.api_key == key

        err = authenticate_request({"HTTP_AUTHORIZATION": f"Bearer {key}"}, settings)
        assert err is None
        err_bad = authenticate_request({"HTTP_AUTHORIZATION": "Bearer café-nope"}, settings)
        assert err_bad == "invalid"

        ran: list[str] = []

        def execute_fn(**kwargs):
            ran.append(kwargs["code"])
            return {"status": "ok", "result": 1, "stdout": ""}

        app = create_wsgi_app(settings, execute_fn=execute_fn)
        bad_status, bad_headers, bad_body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute", headers={"Authorization": "Bearer café-nope"})
        assert bad_status.startswith("401")
        assert bad_body.get("error") == "Unauthorized"
        assert bad_body.get("code") == "UNAUTHORIZED"
        assert ("WWW-Authenticate", "Bearer") in bad_headers
        assert ran == []

        ok_status, _ok_headers, ok_body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute", headers={"Authorization": f"Bearer {key}"})
        assert ok_status.startswith("200")
        assert ok_body.get("status") == "ok"
        assert ran == ["result = 1"]

    def test_early_error_drains_body_401_and_413(self) -> None:
        """401 and 413 must drain wsgi.input (bounded for 413) so the connection is not broken."""
        key = "drain-secret-key"
        settings = ComputeSettings(api_key=key, max_body_bytes=1024)
        app = create_wsgi_app(settings)

        # 1. 401 Unauthorized drains the body
        body_401 = b"some request body for 401"
        stream_401 = io.BytesIO(body_401)
        status_holder: list[str] = []

        def start_response_401(status: str, headers: list) -> None:
            status_holder.append(status)

        environ_401 = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_LENGTH": str(len(body_401)), "wsgi.input": stream_401, "HTTP_AUTHORIZATION": "Bearer wrong-key"}
        res_iter = app(environ_401, start_response_401)
        _ = b"".join(res_iter)
        assert status_holder[0].startswith("401")
        assert stream_401.tell() == len(body_401)

        # 2. 413 Payload Too Large drains the body bounded to 64 KiB
        large_len = 100 * 1024  # 100 KiB > max_body_bytes (1024)
        stream_413 = io.BytesIO(b"x" * large_len)
        status_holder.clear()

        def start_response_413(status: str, headers: list) -> None:
            status_holder.append(status)

        environ_413 = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_LENGTH": str(large_len), "wsgi.input": stream_413, "HTTP_AUTHORIZATION": f"Bearer {key}"}
        res_iter = app(environ_413, start_response_413)
        _ = b"".join(res_iter)
        assert status_holder[0].startswith("413")
        # Bounded drain: should have read exactly 64 KiB (65536 bytes), NOT all 100 KiB
        assert stream_413.tell() == 64 * 1024

    def test_failed_auth_logging_and_rate_limit(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        import compute_service.server as server_mod

        # The rate-limit table is module state; start from empty.
        with server_mod._auth_warn_lock:
            server_mod._auth_warn_history.clear()
        settings = ComputeSettings(api_key="super-secret-key-123", host="127.0.0.1")
        app = create_wsgi_app(settings)

        with caplog.at_level(logging.WARNING, logger="compute_service"):
            # 1. First failure from 192.168.1.1 (missing) logs warning
            status, _headers, _body = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Remote-Addr": "192.168.1.1"})
            assert status.startswith("401")
            assert caplog.records

            # 2. Second failure from same IP and reason logs nothing (rate-limited)
            caplog.clear()
            status, _headers, _body = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Remote-Addr": "192.168.1.1"})
            assert status.startswith("401")
            assert not caplog.records

            # 3. Different reason from same IP logs warning without leaking credentials
            caplog.clear()
            status, _headers, _body = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Remote-Addr": "192.168.1.1", "Authorization": "Bearer wrong-key-xyz"})
            assert status.startswith("401")
            assert caplog.records
            # Never log authorization header or secret key
            assert "super-secret" not in caplog.text
            assert "wrong-key-xyz" not in caplog.text
            assert "Bearer" not in caplog.text

            # 4. Malformed reason logs without leaking credentials
            caplog.clear()
            status, _headers, _body = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Remote-Addr": "192.168.1.1", "Authorization": "Basic abc"})
            assert status.startswith("401")
            assert caplog.records
            assert "Basic" not in caplog.text

    def test_overflow_id_is_400(self) -> None:
        def execute_fn(**_kwargs):
            raise AssertionError("non-finite id must not run")

        app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
        status, _headers, body = _wsgi_post(app, b'{"id":1e9999,"code":"result = 1"}', path="/v1/execute")
        assert status.startswith("400")
        assert body.get("error") == "Invalid JSON"
        assert body.get("code") == "BAD_REQUEST_BODY"

    @pytest.mark.parametrize(
        ("meta_bytes", "expected_error", "expected_code"),
        [
            (b'{"id":1e9999}', "Invalid multipart vision body", None),
            (b'{"id":NaN}', "Invalid multipart vision body", None),
            (b'{"id":Infinity}', "Invalid multipart vision body", None),
            (b'{"id":[1e999]}', "Invalid multipart vision body", "BAD_REQUEST_BODY"),
            (b'{"id":{"n":1e999}}', "Invalid multipart vision body", "BAD_REQUEST_BODY"),
            (b'{"id":[1]}', "id must be a scalar", "INVALID_REQUEST"),
            (b'{"timeout_ms": 1e9999}', "Invalid multipart vision body", None),
        ],
    )
    def test_vision_invalid_multipart_meta_is_400(
        self, meta_bytes: bytes, expected_error: str, expected_code: str | None
    ) -> None:
        """Non-finite numbers or non-scalar ids in multipart meta return JSON 400."""

        app = create_wsgi_app(ComputeSettings(ocr_workers=1))
        try:
            boundary = "wa-test-bound"
            body = (
                (f'--{boundary}\r\nContent-Disposition: form-data; name="meta"\r\nContent-Type: application/json\r\n\r\n').encode("ascii")
                + meta_bytes
                + b"\r\n"
                + (f'--{boundary}\r\nContent-Disposition: form-data; name="image"\r\nContent-Type: application/octet-stream\r\n\r\nabcd\r\n--{boundary}--\r\n').encode("ascii")
            )
            status, _headers, resp_body = _wsgi_post(app, body, path="/v1/vision", headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            assert status.startswith("400")
            assert resp_body.get("error") == expected_error
            if expected_code is not None:
                assert resp_body.get("code") == expected_code
            assert "id" not in resp_body
        finally:
            shutdown_vision_pool()

    def test_vision_disabled_app_ignores_enabled_singleton(self) -> None:
        """ocr_workers=0 must stay 501 when the process-global pool is already enabled."""
        from compute_service import vision

        pool = vision.VisionProcessPool(settings=ComputeSettings(ocr_workers=0, idle_worker_ttl_sec=0))
        pool.num_workers = 1
        try:
            with patch.object(pool, "execute", return_value={"status": "ok", "text": "leaked"}) as execute:
                vision._POOL_SINGLETON._pool = pool
                app = create_wsgi_app(ComputeSettings())
                status, _headers, body = _wsgi_vision_post(app, {"id": "v-dis"}, b"png")
            assert status.startswith("501")
            assert body.get("code") == "VISION_SERVICE_DISABLED"
            assert "ocr_workers=0" in body.get("error", "")
            assert execute.call_count == 0
        finally:
            vision.shutdown_vision_pool()

    def test_execute_eval_error_stays_200(self) -> None:
        def failed(**_kwargs):
            return {"status": "error", "result_json": b'{"status":"error","error":"boom"}'}

        app = create_wsgi_app(ComputeSettings(), execute_fn=failed)
        status, _headers, body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute")
        assert status.startswith("200")
        assert body.get("error") == "boom"

    def test_execute_worker_fault_inside_result_json_stays_200(self) -> None:
        """Formula wraps WORKER_EXECUTION_ERROR in result_json. Those bytes stay 200.

        Re-statusing them to 500 would hide the cell text behind #N/A. The
        dict-shaped code (no result_json) is the 500 path.
        """
        raw = b'{"status":"error","code":"WORKER_EXECUTION_ERROR","error":"boom","stdout":""}'

        def failed(**_kwargs):
            return {"status": "error", "code": "WORKER_EXECUTION_ERROR", "result_json": raw}

        app = create_wsgi_app(ComputeSettings(), execute_fn=failed)
        status, _headers, body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute")
        assert status.startswith("200")
        assert body.get("code") == "WORKER_EXECUTION_ERROR"
        assert body.get("error") == "boom"

    def test_expired_accept_deadline_does_not_run(self) -> None:
        """Queue time counts against the cell timeout. A late request does not run."""

        def execute_fn(**_kwargs):
            raise AssertionError("expired request must not run")

        app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
        body = json.dumps({"id": "late", "code": "result = 1", "timeout_ms": 1000}).encode("utf-8")
        status_holder: list[str] = []

        def start_response(status: str, resp_headers: list) -> None:
            status_holder.append(status)
            del resp_headers

        environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(body)}
        request_conn(environ).accept_time = time.monotonic() - 5.0
        out = b"".join(app(environ, start_response))
        parsed = json.loads(out.decode("utf-8"))
        assert status_holder[0].startswith("503")
        assert parsed.get("code") == "QUEUE_TIMEOUT"
        assert parsed.get("id") == "late"
        assert parsed.get("status") == "error"

    def test_execute_admission_waits_for_request_timeout(self) -> None:
        """timeout_ms above the default is not cut off at default_timeout_sec.

        Otherwise the permit wait uses default_timeout_sec before the body is
        parsed, and a long request gets 503 prematurely.
        """
        sem = _RecordingSemaphore(0)

        # ocr_timeout_sec defaults to 60 and must stay <= max_timeout_sec.
        settings = ComputeSettings(default_timeout_sec=1, max_timeout_sec=30, ocr_timeout_sec=1, workers=1)
        app = create_wsgi_app(settings, execute_fn=lambda **_kwargs: {"status": "ok"}, semaphore=sem)
        body = json.dumps({"id": "slow", "code": "result = 1", "timeout_ms": 4000}).encode("utf-8")
        status, _headers, parsed = _wsgi_post(app, body, path="/v1/execute")
        assert len(sem.recorded_timeouts) == 1
        # Past the 1s default; 4000ms is a 4s budget, and execute waits half of that.
        assert sem.recorded_timeouts[0] is not None and 1.7 <= sem.recorded_timeouts[0] <= 2.1
        assert status.startswith("503")
        assert parsed.get("code") == "WORKER_POOL_BUSY"
        assert parsed.get("id") == "slow"

    def test_execute_admission_uses_default_when_timeout_omitted(self) -> None:
        sem = _RecordingSemaphore(0)

        settings = ComputeSettings(default_timeout_sec=1, max_timeout_sec=30, ocr_timeout_sec=1, workers=1)
        app = create_wsgi_app(settings, execute_fn=lambda **_kwargs: {"status": "ok"}, semaphore=sem)
        body = json.dumps({"id": "def", "code": "result = 1"}).encode("utf-8")
        status, _headers, parsed = _wsgi_post(app, body, path="/v1/execute")
        assert len(sem.recorded_timeouts) == 1
        assert sem.recorded_timeouts[0] is not None and 0 < sem.recorded_timeouts[0] <= 0.6
        assert status.startswith("503")
        assert parsed.get("code") == "WORKER_POOL_BUSY"

    def test_vision_admission_fails_fast_on_own_semaphore(self) -> None:
        main_sem = _RecordingSemaphore(1)
        vision_sem = _RecordingSemaphore(0)

        settings = ComputeSettings(ocr_timeout_sec=1, max_timeout_sec=30, ocr_workers=1)
        app = create_wsgi_app(settings, semaphore=main_sem, vision_semaphore=vision_sem)
        status, headers, parsed = _wsgi_vision_post(app, {"id": "vslow", "timeout_ms": 5000}, b"abcd")
        assert vision_sem.recorded_timeouts == [0]
        assert main_sem.recorded_timeouts == []
        assert status.startswith("503")
        assert ("Retry-After", "1") in headers
        assert parsed.get("code") == "VISION_POOL_BUSY"
        assert parsed.get("id") == "vslow"

    def test_vision_permits_isolate_execute_and_fail_fast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from compute_service.wsgi_server import vision_permits

        settings = ComputeSettings(workers=4, ocr_workers=1, ocr_timeout_sec=60)
        assert vision_permits(settings) == 2

        entered_lock = threading.Lock()
        entered = 0
        all_entered = threading.Event()
        release_vision = threading.Event()

        class _BlockingVisionPool:
            def execute(self, **kwargs: Any) -> dict[str, Any]:
                nonlocal entered
                with entered_lock:
                    entered += 1
                    if entered == 2:
                        all_entered.set()
                assert release_vision.wait(timeout=5.0)
                return {"status": "ok", "helper": kwargs["helper"], "full_text": "done"}

        monkeypatch.setattr("compute_service.vision.get_vision_pool", lambda _s: _BlockingVisionPool())
        app = create_wsgi_app(settings, execute_fn=lambda **_kw: {"status": "ok", "result_json": b'{"status":"ok","result":42}'})

        results: list[tuple[str, dict[str, Any]]] = []

        def run_vision(idx: int) -> None:
            status, _headers, parsed = _wsgi_vision_post(app, {"id": f"v{idx}", "timeout_ms": 60000}, b"img")
            results.append((status, parsed))

        threads = [threading.Thread(target=run_vision, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        try:
            assert all_entered.wait(timeout=5.0)

            exec_status, _exec_headers, exec_body = _wsgi_post(app, json.dumps({"id": "c1", "code": "result = 42"}).encode("utf-8"), path="/v1/execute")
            assert exec_status.startswith("200")
            assert exec_body["result"] == 42

            busy_status, busy_headers, busy_body = _wsgi_vision_post(app, {"id": "v2", "timeout_ms": 60000}, b"img")
            assert busy_status.startswith("503")
            assert ("Retry-After", "1") in busy_headers
            assert busy_body.get("code") == "VISION_POOL_BUSY"
            assert busy_body.get("id") == "v2"
        finally:
            release_vision.set()
            for t in threads:
                t.join(timeout=5.0)
        assert all(not t.is_alive() for t in threads)
        assert len(results) == 2
        assert all(status.startswith("200") for status, _ in results)

    def test_vision_releases_permit_after_answer_error_and_cut_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from compute_service.server import _ArrivalOrderSemaphore

        vision_sem = _ArrivalOrderSemaphore(1)
        settings = ComputeSettings(workers=1, ocr_workers=1, ocr_timeout_sec=10)
        mode = "ok"

        class _StubVisionPool:
            def execute(self, **kwargs: Any) -> dict[str, Any]:
                if mode == "error":
                    raise RuntimeError("boom")
                return {"status": "ok", "helper": kwargs["helper"], "full_text": "hi"}

        monkeypatch.setattr("compute_service.vision.get_vision_pool", lambda _s: _StubVisionPool())
        app = create_wsgi_app(settings, vision_semaphore=vision_sem)

        def assert_permit_free() -> None:
            assert vision_sem.acquire(timeout=0)
            vision_sem.release()

        # Answer
        status, _headers, parsed = _wsgi_vision_post(app, {"id": "ok-1"}, b"img")
        assert status.startswith("200") and parsed["status"] == "ok"
        assert_permit_free()

        # Error from vision pool
        mode = "error"
        status, _headers, parsed = _wsgi_vision_post(app, {"id": "err-1"}, b"img")
        assert status.startswith("500") and parsed["code"] == "INTERNAL_ERROR"
        assert_permit_free()

        # Cut connection while sending response under the held permit
        mode = "ok"
        ct, body = encode_multipart_vision({"id": "cut-resp"}, b"img")
        env = {"PATH_INFO": "/v1/vision", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_TYPE": ct, "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(body)}

        def broken_start_response(_status: str, _headers: list) -> None:
            raise BrokenPipeError("client disconnected")

        assert app(env, broken_start_response) == []
        assert request_conn(env).close_connection is True
        assert_permit_free()

        # Cut connection while reading request body (before permit)
        class _CutStream:
            def read(self, _n: int = -1) -> bytes:
                raise ConnectionResetError("connection reset")

        statuses: list[str] = []
        cut_env = {"PATH_INFO": "/v1/vision", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_TYPE": ct, "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": _CutStream()}
        b"".join(app(cut_env, lambda s, _h: statuses.append(s)))
        assert statuses[0].startswith("400")
        assert_permit_free()

        # Final request still runs with the permit free
        status, _headers, parsed = _wsgi_vision_post(app, {"id": "ok-2"}, b"img")
        assert status.startswith("200") and parsed["status"] == "ok"

    def test_unknown_mode_is_ignored(self) -> None:
        seen: dict[str, Any] = {}

        def execute_fn(**kwargs):
            seen.update(kwargs)
            return {"status": "ok", "result": 1, "stdout": ""}

        app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
        status, _headers, body = _wsgi_post(app, json.dumps({"id": "mode-1", "code": "result = 1", "mode": "Shared"}).encode("utf-8"), path="/v1/execute")
        assert status.startswith("200")
        assert body.get("id") == "mode-1"
        assert body.get("status") == "ok"
        assert "mode" not in seen and seen.get("session_id") is None

    def test_peel_init_script_over_cap_is_400(self) -> None:
        def execute_fn(**_kwargs):
            raise AssertionError("oversize init must not run")

        app = create_wsgi_app(ComputeSettings(max_code_chars=64), execute_fn=execute_fn)
        status, _headers, body = _wsgi_post(app, json.dumps({"id": "init-big", "code": "result = 1", "init_script": "i" * 65}).encode("utf-8"), path="/v1/execute")
        assert status.startswith("400")
        assert body.get("code") == "CODE_TOO_LARGE"
        assert body.get("id") == "init-big"

    @pytest.mark.parametrize("raw_id", [b"1e9999", b"NaN", b"Infinity", b"-Infinity"])
    def test_nonfinite_id_is_400_and_does_not_reset(self, raw_id: bytes) -> None:
        """json.loads accepts these. Echoing them crashed allow_nan=False after reset ran."""

        def reset_fn(_session_id: str, **_kwargs):
            raise AssertionError("non-finite id must not reset")

        app = create_wsgi_app(ComputeSettings(), reset_fn=reset_fn)
        status, _headers, body = _wsgi_post(app, b'{"id":' + raw_id + b"}", query="session_id=sid")
        assert status.startswith("400")
        assert body.get("error") == "Invalid JSON"
        assert "id" not in body

    @pytest.mark.parametrize("body_bytes", [b'{"id":[1e999]}', b'{"id":{"n":1e999}}', b'{"id":[1]}'])
    def test_reset_nested_nonfinite_id_is_400_and_does_not_reset(self, body_bytes: bytes) -> None:
        def reset_fn(_session_id: str, **_kwargs):
            raise AssertionError("non-finite id must not reset")

        app = create_wsgi_app(ComputeSettings(), reset_fn=reset_fn)
        status, _headers, body = _wsgi_post(app, body_bytes, query="session_id=sid")
        assert status.startswith("400")
        assert body.get("error") == "Invalid JSON"
        assert "id" not in body

    def test_auth_required_matches_execute(self) -> None:
        app = create_wsgi_app(ComputeSettings(api_key="reset-secret"), reset_fn=lambda sid, **_kw: {"status": "ok"})
        status, headers, body = _wsgi_post(app, b"{}", query="session_id=authed")
        assert status.startswith("401")
        assert body.get("status") == "error"
        assert ("WWW-Authenticate", "Bearer") in headers

        status_ok, _headers_ok, body_ok = _wsgi_post(app, b"{}", query="session_id=authed", headers={"Authorization": "Bearer reset-secret"})
        assert status_ok.startswith("200")
        assert body_ok.get("status") == "ok"


class TestImportBoundary:
    @pytest.mark.parametrize(
        "value",
        [
            # Config + auth app construction must not import plugin.framework.config
            #         or open writeragent.json (executor sandbox coupling is deferred to first execute).
            pytest.param(
                r"""
import builtins
import sys
from pathlib import Path

opened = []
_real_open = builtins.open

def _tracking_open(file, *args, **kwargs):
    path = Path(file) if not isinstance(file, Path) else file
    opened.append(str(path))
    return _real_open(file, *args, **kwargs)

builtins.open = _tracking_open

from compute_service.config import load_settings
from compute_service.server import authenticate_request, create_wsgi_app

s = load_settings(environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
app = create_wsgi_app(s)
err = authenticate_request({}, s)
assert err is None
assert "plugin.framework.config" not in sys.modules
assert not any(Path(p).name == "writeragent.json" for p in opened), opened
print("ok")
""",
                id="test_config_auth_startup_avoids_writeragent_config",
            ),
            # Master compute service server must not load heavy packages (numpy, sympy) into memory.
            pytest.param(
                r"""
import sys
from compute_service.config import load_settings
from compute_service.server import create_wsgi_app, WSGIDualStackServer

s = load_settings(environ={"PYTHON_COMPUTE_HOST": "127.0.0.1"})
app = create_wsgi_app(s)
assert "numpy" not in sys.modules, f"numpy was loaded into master process: {sys.modules.get('numpy')}"
assert "sympy" not in sys.modules, f"sympy was loaded into master process: {sys.modules.get('sympy')}"
print("ok")
""",
                id="test_server_startup_does_not_import_numpy_or_sympy",
            ),
        ],
    )
    def test_config_auth_startup_avoids_writeragent_config(self, value) -> None:
        repo = Path(__file__).resolve().parents[2]
        code = value
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(repo), capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        assert "ok" in proc.stdout

    def test_check_dependencies_exit_on_failure(self, monkeypatch, capsys) -> None:
        """check_dependencies should print error and exit with code 1 if worker pool reports failure."""
        from compute_service.server import check_dependencies

        mock_pool = MagicMock()
        mock_pool.check_dependencies.return_value = (False, "Error: fake_pkg is not installed")

        with pytest.raises(SystemExit) as exc_info:
            check_dependencies(mock_pool)

        assert exc_info.value.code == 1
        mock_pool.check_dependencies.assert_called_once_with()
        captured = capsys.readouterr()
        assert "Error: fake_pkg is not installed" in captured.err


def _run_docker_entrypoint(tmp_path, extra: dict[str, str]):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "ran"
    fake = bindir / "python"
    repo_root = Path(__file__).resolve().parents[2]
    fake_script = '#!/bin/sh\nexport PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"\n"$REAL_PYTHON" -c "from compute_service.config import load_settings; s = load_settings(); s.validate()" || exit 1\nprintf \'%s\\n\' "$@" > "$FAKE_OUT"\n'
    fake.write_text(fake_script, encoding="utf-8")
    fake.chmod(0o755)
    # /bin stays on PATH so /bin/sh can run; the fake python is first.
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_OUT": str(marker), "REAL_PYTHON": sys.executable, "REPO_ROOT": str(repo_root)}
    env.update(extra)
    script = repo_root / "compute_service" / "docker-entrypoint.sh"
    proc = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, check=False)
    ran = marker.read_text(encoding="utf-8") if marker.exists() else ""
    return proc, ran


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
class TestDockerEntrypoint:
    def test_wildcard_without_key_exits(self, tmp_path) -> None:
        proc, ran = _run_docker_entrypoint(tmp_path, {"PYTHON_COMPUTE_HOST": "0.0.0.0"})
        assert proc.returncode == 1
        assert ran == ""
        assert "PYTHON_COMPUTE_API_KEY" in proc.stderr

    def test_ipv6_wildcard_without_key_exits(self, tmp_path) -> None:
        proc, ran = _run_docker_entrypoint(tmp_path, {"PYTHON_COMPUTE_HOST": "::"})
        assert proc.returncode == 1
        assert ran == ""

    def test_wildcard_with_key_starts_server(self, tmp_path) -> None:
        proc, ran = _run_docker_entrypoint(tmp_path, {"PYTHON_COMPUTE_HOST": "0.0.0.0", "PYTHON_COMPUTE_API_KEY": "secret"})
        assert proc.returncode == 0
        assert "compute_service/server.py" in ran

    def test_loopback_without_key_starts_server(self, tmp_path) -> None:
        proc, ran = _run_docker_entrypoint(tmp_path, {"PYTHON_COMPUTE_HOST": "127.0.0.1"})
        assert proc.returncode == 0
        assert "compute_service/server.py" in ran


class _AcceptedConnectionHandler:
    """Request handler stand-in that does not treat the socket as a Mock spec.

    ``MagicMock(sock, address, server)`` binds the socket to ``spec``. A
    MagicMock socket then raises InvalidSpecError inside the listener thread.
    """

    def __init__(self, request: object, client_address: object, server: object) -> None:
        self.request = request
        self.client_address = client_address
        self.server = server


class TestListenerQueue:
    def test_busy_listener_pool_queues_instead_of_503(self) -> None:
        """A busy accept pool queues the connection below the ceiling.

        Below the accept ceiling, an extra accept waits for a thread instead
        of being rejected. A worker or vision permit waits until the request
        deadline, then 503.
        """
        from compute_service.wsgi_server import DualStackThreadPoolHTTPServer

        server = DualStackThreadPoolHTTPServer(("127.0.0.1", 0), _AcceptedConnectionHandler, max_threads=1)
        hold = threading.Event()
        running = threading.Event()

        def _occupy() -> None:
            running.set()
            hold.wait(timeout=5)

        try:
            server.executor.submit(_occupy)
            assert running.wait(timeout=2)
            # Below the ceiling, one extra task waits instead of a 503.
            server.executor.submit(_occupy)
            deadline = time.monotonic() + 2
            while server.executor._work_queue.qsize() < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.executor._work_queue.qsize() >= 1

            sock = MagicMock()
            before = server.executor._work_queue.qsize()
            server.process_request(sock, ("127.0.0.1", 9))
            sock.sendall.assert_not_called()
            sock.close.assert_not_called()
            assert server.executor._work_queue.qsize() == before + 1
        finally:
            hold.set()
            server.server_close()


def test_admission_permits_leave_two_listeners() -> None:
    from compute_service.server import admission_permits, listener_thread_count

    assert listener_thread_count(ComputeSettings(workers=2, ocr_workers=0).threads) == 8
    assert admission_permits(ComputeSettings(workers=2, ocr_workers=0)) == 6
    wide = ComputeSettings(workers=6, ocr_workers=2)
    assert listener_thread_count(wide.threads) == 12
    assert admission_permits(wide) == 10


def test_zero_ocr_workers_keeps_listeners_and_permits(monkeypatch: pytest.MonkeyPatch) -> None:
    from compute_service.server import admission_permits, listener_thread_count, results_poll_permits, run_server
    from compute_service.wsgi_server import vision_permits

    no_ocr = ComputeSettings(workers=2, ocr_workers=0)
    assert vision_permits(no_ocr) == 0
    assert listener_thread_count(no_ocr.threads) == 8
    assert admission_permits(no_ocr) == 6
    assert results_poll_permits(no_ocr) == 32

    seen_listeners: list[int] = []
    monkeypatch.setattr("compute_service.server.setup_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("compute_service.server.check_dependencies", lambda _pool: None)
    monkeypatch.setattr("compute_service.formula_pool.get_formula_pool", lambda _settings: MagicMock())
    monkeypatch.setattr("compute_service.formula_pool.shutdown_formula_pool", MagicMock())
    monkeypatch.setattr("compute_service.vision.get_vision_pool", lambda _settings: MagicMock())
    monkeypatch.setattr("compute_service.vision.shutdown_vision_pool", MagicMock())

    def record_server(_host: str, _port: int, *, listener_threads: int) -> None:
        seen_listeners.append(listener_threads)
        raise OSError(98, "stop after recording")

    monkeypatch.setattr("compute_service.server.WSGIDualStackServer", record_server)

    with pytest.raises(OSError):
        run_server(no_ocr)
    with_ocr = ComputeSettings(workers=4, ocr_workers=1)
    assert vision_permits(with_ocr) == 2
    with pytest.raises(OSError):
        run_server(with_ocr)

    assert seen_listeners == [
        listener_thread_count(no_ocr.threads) + results_poll_permits(no_ocr),
        listener_thread_count(with_ocr.threads) + results_poll_permits(with_ocr) + 2,
    ]


@pytest.mark.parametrize(
    ("payload", "req_id", "expected_status", "expected_code"),
    [
        # A worker fault with no result_json returns HTTP 500.
        pytest.param({"status": "error", "code": "VISION_WORKER_ERROR", "error": "worker blew up"}, "fault-1", "500", "VISION_WORKER_ERROR", id="vision-worker-fault-500"),
        pytest.param({"status": "error", "code": "WORKER_EXECUTION_ERROR", "error": "worker blew up"}, "fault-1", "500", "WORKER_EXECUTION_ERROR", id="worker-execution-fault-500"),
        # Empty result_json returns HTTP 500 EMPTY_RESPONSE.
        pytest.param({"status": "ok", "result_json": b""}, "empty-1", "500", "EMPTY_RESPONSE", id="empty-result-json-500"),
        # FILE_PATH_DENIED from the worker returns HTTP 400.
        pytest.param({"status": "error", "code": "FILE_PATH_DENIED", "error": "denied"}, "path-1", "400", "FILE_PATH_DENIED", id="file-path-denied-400"),
    ],
)
def test_send_execution_result_status_mapping(
    payload: dict[str, Any], req_id: str, expected_status: str, expected_code: str
) -> None:
    """_send_execution_result maps result codes and empty result_json to HTTP statuses."""
    from compute_service.server import _send_execution_result

    status_holder: list[str] = []

    def start_response(status: str, resp_headers: list) -> None:
        status_holder.append(status)
        del resp_headers

    out = _send_execution_result(start_response, payload, req_id)
    parsed = json.loads(b"".join(out))
    assert status_holder[0].startswith(expected_status)
    assert parsed.get("code") == expected_code
    assert parsed.get("id") == req_id
    assert "result_json" not in parsed


@pytest.mark.nightly
def test_queued_started_timeout_stays_200() -> None:
    """A cell that queued for over a second and then timed out is still HTTP 200."""
    app = create_wsgi_app(ComputeSettings(workers=1))
    try:
        warm_status, _warm_headers, warm = _wsgi_post(app, json.dumps({"id": "warm", "code": "result = 1"}).encode("utf-8"), path="/v1/execute")
        assert warm_status.startswith("200")
        assert warm.get("status") == "ok"

        body = json.dumps({"id": "loop", "code": "while True:\n    pass", "timeout_ms": 4000}).encode("utf-8")
        status_holder: list[str] = []

        def start_response(status: str, resp_headers: list) -> None:
            status_holder.append(status)
            del resp_headers

        environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(body)}
        # 1.2 s of a 4 s budget has already elapsed, so the remaining alarm is under the budget.
        request_conn(environ).accept_time = time.monotonic() - 1.2
        parsed = json.loads(b"".join(app(environ, start_response)).decode("utf-8"))
        assert status_holder[0].startswith("200")
        assert parsed.get("status") == "error"
        assert "maximum execution time" in parsed["error"]

        after_status, _after_headers, after = _wsgi_post(app, json.dumps({"id": "after", "code": "result = 2"}).encode("utf-8"), path="/v1/execute")
        assert after_status.startswith("200")
        assert after.get("status") == "ok"
    finally:
        shutdown_formula_pool()


def test_execute_past_half_budget_does_not_run() -> None:
    """Queue time still counts against the arrival clock. Past half the budget the cell never starts."""

    def execute_fn(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("a cell past half its budget must not run")

    app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
    body = json.dumps({"id": "late", "code": "result = 1", "timeout_ms": 4000}).encode("utf-8")
    status_holder: list[str] = []

    def start_response(status: str, resp_headers: list) -> None:
        status_holder.append(status)
        del resp_headers

    environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(body)}
    # 4 s budget, 1.5 s left: still usable, but less than half remains.
    request_conn(environ).accept_time = time.monotonic() - 2.5
    out = b"".join(app(environ, start_response))
    parsed = json.loads(out.decode("utf-8"))
    assert status_holder[0].startswith("503")
    assert parsed.get("code") == "QUEUE_TIMEOUT"
    assert parsed.get("id") == "late"


def test_result_json_worker_fault_bytes_are_forwarded_at_200() -> None:
    """The host must not re-dumps or re-status a forwarded cell body."""
    from compute_service.server import _send_execution_result

    raw = b'{"status":"error","code":"WORKER_EXECUTION_ERROR","error":"boom"}'
    status_holder: list[str] = []

    def start_response(status: str, resp_headers: list) -> None:
        status_holder.append(status)
        del resp_headers

    out = _send_execution_result(start_response, {"status": "error", "code": "WORKER_EXECUTION_ERROR", "result_json": raw}, "cell-1")
    assert status_holder[0].startswith("200")
    assert out == [raw]


def test_wrong_method_is_405() -> None:
    app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=9, workers=1), execute_fn=lambda **_kwargs: {"status": "ok"}, reset_fn=lambda _sid: {"status": "ok"})

    def call(method: str, path: str) -> tuple[str, list[tuple[str, str]]]:
        status_holder: list[str] = []
        header_holder: list[tuple[str, str]] = []

        def start_response(status: str, resp_headers: list) -> None:
            status_holder.append(status)
            header_holder.extend(resp_headers)

        environ = {"PATH_INFO": path, "REQUEST_METHOD": method, "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")}
        app(environ, start_response)
        return status_holder[0], header_holder

    status, headers = call("POST", "/health")
    assert status.startswith("405")
    assert ("Allow", "GET") in headers
    status, headers = call("GET", "/v1/execute")
    assert status.startswith("405")
    assert ("Allow", "POST") in headers
    status, headers = call("GET", "/no-such")
    assert status.startswith("404")


def test_send_execution_result_drops_unencodable_id() -> None:
    """The 500 fallback must still write when req_id itself is not strict JSON."""
    from compute_service.server import _send_execution_result

    status_holder: list[str] = []

    def start_response(status: str, resp_headers: list) -> None:
        status_holder.append(status)
        del resp_headers

    out = _send_execution_result(start_response, {"status": "ok", "result": float("nan")}, float("inf"))
    parsed = json.loads(b"".join(out))
    assert status_holder[0].startswith("500")
    assert parsed.get("code") == "INTERNAL_ERROR"
    assert "id" not in parsed
    assert "JSON encode failed" in parsed.get("error", "")


def test_partial_bind_address_in_use_raises() -> None:
    """One family in use must not leave the server up on the other family.

    ``socket.bind`` is read-only, so this holds 127.0.0.1 for real. ``::1``
    can still bind that port. The server must raise and release it.
    """
    import errno

    from compute_service.wsgi_server import DualStackThreadPoolHTTPServer

    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    port = holder.getsockname()[1]
    try:
        with pytest.raises(OSError) as excinfo:
            DualStackThreadPoolHTTPServer(("127.0.0.1", port), _AcceptedConnectionHandler)
        # POSIX raises EADDRINUSE; Windows Winsock raises WSAEACCES (10013 / EACCES)
        # on port binding conflicts without SO_REUSEADDR.
        assert excinfo.value.errno in (errno.EADDRINUSE, errno.EACCES)
        freed = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            freed.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            freed.bind(("::1", port))
        finally:
            freed.close()
    finally:
        holder.close()


def test_expect_100_continue_before_body() -> None:
    """curl waits about a second unless the server answers 100-continue."""
    from compute_service.server import WSGIDualStackServer

    port = get_free_port()
    seen: dict[str, str] = {}

    def execute_fn(**kwargs):
        seen["code"] = str(kwargs.get("code"))
        return {"status": "ok", "result_json": b'{"status":"ok","result":1,"stdout":""}'}

    app = create_wsgi_app(ComputeSettings(host="127.0.0.1", port=port, workers=1), execute_fn=execute_fn)
    server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
    server.set_app(app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        body = b'{"code":"result = 1"}'
        request = (f"POST /v1/execute HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nExpect: 100-continue\r\n\r\n").encode()
        sock.sendall(request)
        sock.settimeout(2)
        interim = b""
        while b"\r\n\r\n" not in interim:
            chunk = sock.recv(1024)
            assert chunk
            interim += chunk
        assert interim.startswith(b"HTTP/1.1 100")
        sock.sendall(body)
        rest = b""
        deadline = time.monotonic() + 5
        while b'"status"' not in rest and time.monotonic() < deadline:
            chunk = sock.recv(4096)
            if not chunk:
                break
            rest += chunk
        assert b'"ok"' in rest
        assert seen.get("code") == "result = 1"
    finally:
        if sock is not None:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_expect_100_oversized_body_gets_413_without_continue() -> None:
    """An oversized Content-Length gets 413 at once without sending 100 Continue."""
    from compute_service.server import WSGIDualStackServer

    port = get_free_port()
    settings = ComputeSettings(host="127.0.0.1", port=port, workers=1)

    def execute_fn(**_kwargs):
        raise AssertionError("oversized body must not run")

    server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
    server.max_body_bytes = settings.max_body_bytes
    server.set_app(create_wsgi_app(settings, execute_fn=execute_fn))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        request = (f"POST /v1/execute HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {settings.max_body_bytes + 1}\r\nExpect: 100-continue\r\n\r\n").encode()
        sock.sendall(request)
        sock.settimeout(2)
        response = b""
        while b"Request body too large" not in response:
            chunk = sock.recv(4096)
            assert chunk, response
            response += chunk
        assert response.startswith(b"HTTP/1.1 413")
        assert b" 100 " not in response
        body = json.loads(response.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
        assert body["code"] == "PAYLOAD_TOO_LARGE"
    finally:
        if sock is not None:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("raw_len", ["²", "9" * 5000])
def test_expect_100_invalid_content_length_does_not_crash(raw_len: str) -> None:
    """Non-ASCII or oversized-digit Content-Length values fall through to 400 instead of crashing."""
    from compute_service.server import WSGIDualStackServer

    port = get_free_port()
    settings = ComputeSettings(host="127.0.0.1", port=port, workers=1)
    server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
    server.max_body_bytes = settings.max_body_bytes
    server.set_app(create_wsgi_app(settings, execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        request = f"POST /v1/execute HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {raw_len}\r\nExpect: 100-continue\r\n\r\n".encode("latin1")
        sock.sendall(request)
        sock.settimeout(2)
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
            if b"HTTP/1.1 400" in response and b"\r\n\r\n" in response.split(b"HTTP/1.1 400", 1)[1]:
                break
        assert response.startswith(b"HTTP/1.1 100 Continue\r\n\r\n")
        assert b"HTTP/1.1 400" in response
    finally:
        if sock is not None:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_trailing_space_in_content_length_succeeds() -> None:
    """RFC 9110 trailing OWS on Content-Length is stripped at the HTTP boundary."""
    from compute_service.server import WSGIDualStackServer

    port = get_free_port()
    settings = ComputeSettings(host="127.0.0.1", port=port, workers=1)
    server = WSGIDualStackServer("127.0.0.1", port, listener_threads=8)
    server.max_body_bytes = settings.max_body_bytes
    server.set_app(create_wsgi_app(settings, execute_fn=lambda **_kw: {"status": "ok", "result": 1, "stdout": ""}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        body = b'{"code":"result=1"}'
        request = f"POST /v1/execute HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {len(body)} \r\nConnection: close\r\n\r\n".encode("ascii") + body
        sock.sendall(request)
        sock.settimeout(2)
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
        assert response.startswith(b"HTTP/1.1 200")
    finally:
        if sock is not None:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_dual_stack_closes_tcpserver_throwaway_socket(monkeypatch) -> None:
    """TCPServer.__init__ opens a socket even when bind_and_activate is False."""
    from compute_service.wsgi_server import DualStackThreadPoolHTTPServer

    created: list[socket.socket] = []
    real_socket = socket.socket

    def tracking(*args, **kwargs):
        sock = real_socket(*args, **kwargs)
        created.append(sock)
        return sock

    monkeypatch.setattr(socket, "socket", tracking)
    server = DualStackThreadPoolHTTPServer(("127.0.0.1", 0), _AcceptedConnectionHandler, max_threads=1)
    try:
        leaked = [sock for sock in created if sock not in server.sockets and sock.fileno() != -1]
        assert leaked == []
        assert created
        assert any(sock.fileno() == -1 for sock in created)
    finally:
        server.server_close()


def test_run_server_bind_oserror_is_clean(monkeypatch, capsys, caplog) -> None:
    """A failed listen prints the address and returns 1, without a traceback."""
    from compute_service.server import main, run_server

    monkeypatch.setattr("compute_service.server.setup_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("compute_service.server.check_dependencies", lambda pool: None)
    monkeypatch.setattr("compute_service.formula_pool.get_formula_pool", lambda settings: MagicMock())
    # Real shutdown(permanent=True) sets _closed even when no pool exists and
    # would poison later tests in this process. Assert the calls instead.
    formula_shutdown = MagicMock()
    vision_shutdown = MagicMock()
    monkeypatch.setattr("compute_service.formula_pool.shutdown_formula_pool", formula_shutdown)
    monkeypatch.setattr("compute_service.vision.shutdown_vision_pool", vision_shutdown)
    import plugin.scripting.payload_codec as payload_codec

    monkeypatch.setattr(payload_codec, "load_cython_accelerator", lambda: None)

    def boom(*_args, **_kwargs):
        raise OSError(98, "Address already in use")

    monkeypatch.setattr("compute_service.server.WSGIDualStackServer", boom)
    settings = ComputeSettings(host="127.0.0.1", port=1, workers=1, ocr_workers=0)
    with pytest.raises(OSError):
        run_server(settings)
    err = capsys.readouterr().err
    assert "127.0.0.1:1" in err
    assert "Traceback" not in err
    assert not any(r.exc_info for r in caplog.records)
    formula_shutdown.assert_called_once_with(permanent=True)
    vision_shutdown.assert_called_once_with(permanent=True)

    caplog.clear()
    monkeypatch.setattr("compute_service.server.load_settings", lambda **_kwargs: settings)
    assert main([]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert not any(r.exc_info for r in caplog.records)
    assert "127.0.0.1:1" in err
    assert formula_shutdown.call_count == 2
    assert vision_shutdown.call_count == 2


def _run_start_docker(tmp_path, env_extra: dict[str, str], cwd=None):
    """Run start-docker.sh against a docker that records argv and exits 0."""

    # A fresh dir per call. The fake docker appends, and one test invokes
    # the script twice from the same tmp_path.
    n = 0
    while (tmp_path / f"docker-argv-{n}").exists():
        n += 1
    run_dir = tmp_path / f"docker-argv-{n}"
    run_dir.mkdir()
    bindir = run_dir / "bin"
    bindir.mkdir()
    marker = run_dir / "args"
    fake = bindir / "docker"
    fake.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$DOCKER_ARGS"\nexit 0\n', encoding="utf-8")
    fake.chmod(0o755)
    script = Path(__file__).resolve().parents[2] / "compute_service" / "start-docker.sh"
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "DOCKER_ARGS": str(marker), "PYTHON_COMPUTE_IMAGE": "python-compute"}
    env.update(env_extra)
    proc = subprocess.run(["bash", str(script)], env=env, cwd=cwd, capture_output=True, text=True, check=False)
    lines = marker.read_text(encoding="utf-8").splitlines() if marker.is_file() else []
    return proc, lines, os.getuid(), os.getgid()


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_start_docker_does_not_put_api_key_in_argv(tmp_path) -> None:
    """start-docker.sh mounts a mode-600 temp file instead of passing the key in argv.

    Spaces and glob characters in the secret must not appear in any docker argument.
    """
    key = "sec ret *"
    proc, lines, uid, gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY": key})
    assert proc.returncode == 0, proc.stderr
    text = "\n".join(lines)
    assert key not in text
    assert "PYTHON_COMPUTE_API_KEY=" not in text
    assert "PYTHON_COMPUTE_API_KEY_FILE=/run/secrets/python_compute_api_key" in lines
    assert any(line.endswith(":/run/secrets/python_compute_api_key:ro") for line in lines)
    assert "--user" in lines
    assert f"{uid}:{gid}" in lines


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_start_docker_mounts_api_key_file_read_only(tmp_path) -> None:
    """The host key file is mounted; the container env points at the mount.

    Forwarding PYTHON_COMPUTE_API_KEY_FILE without -v made the process look
    for the host path inside the image and exit 2. Spaces and glob characters
    in the path must stay one docker argument. realpath is the mount source,
    so a symlinked tmp dir still matches one line.
    """

    key_file = tmp_path / "sec ret *" / "api key"
    key_file.parent.mkdir()
    key_file.write_text("from-file\n", encoding="utf-8")
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY_FILE": str(key_file)})
    assert proc.returncode == 0, proc.stderr
    mount = f"{os.path.realpath(key_file)}:/run/secrets/python_compute_api_key:ro"
    assert mount in lines
    assert "PYTHON_COMPUTE_API_KEY_FILE=/run/secrets/python_compute_api_key" in lines
    assert f"PYTHON_COMPUTE_API_KEY_FILE={key_file}" not in lines
    assert "PYTHON_COMPUTE_API_KEY=" not in lines


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_start_docker_env_key_wins_over_key_file(tmp_path) -> None:
    """load_settings prefers the env key. The script must mount only that."""

    key = "sec ret *"
    key_file = tmp_path / "host-key"
    key_file.write_text("from-file\n", encoding="utf-8")
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY": key, "PYTHON_COMPUTE_API_KEY_FILE": str(key_file)})
    assert proc.returncode == 0, proc.stderr
    text = "\n".join(lines)
    assert key not in text
    assert os.path.realpath(key_file) not in text
    assert "PYTHON_COMPUTE_API_KEY=" not in text
    assert any(line.endswith(":/run/secrets/python_compute_api_key:ro") for line in lines)


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_start_docker_resolves_relative_key_file_before_cd(tmp_path) -> None:
    """A relative key path resolves against the caller's cwd before cd to repo root.

    Otherwise a bare basename is treated as a docker named volume, and
    resolution after cd fails to find the caller's file.
    """

    caller = tmp_path / "elsewhere"
    nested = caller / "nested"
    nested.mkdir(parents=True)
    key_file = nested / "api key"
    key_file.write_text("from-file\n", encoding="utf-8")
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY_FILE": "nested/api key"}, cwd=caller)
    assert proc.returncode == 0, proc.stderr
    mount = f"{os.path.realpath(key_file)}:/run/secrets/python_compute_api_key:ro"
    assert mount in lines

    bare = caller / "apikey"
    bare.write_text("bare\n", encoding="utf-8")
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY_FILE": "apikey"}, cwd=caller)
    assert proc.returncode == 0, proc.stderr
    assert f"{os.path.realpath(bare)}:/run/secrets/python_compute_api_key:ro" in lines


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
@pytest.mark.parametrize("port", ["0", "65536", "nope", "-1"])
def test_start_docker_rejects_bad_port(tmp_path, port: str) -> None:
    """A bad PYTHON_COMPUTE_PORT fails before docker build."""
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY": "k", "PYTHON_COMPUTE_PORT": port})
    assert proc.returncode != 0
    assert "PYTHON_COMPUTE_PORT" in proc.stderr
    assert lines == []


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
@pytest.mark.parametrize(
    ("env_extra", "expected_mem"),
    [({}, "1g"), ({"PYTHON_COMPUTE_MEMORY": "256m"}, "256m")],
)
def test_start_docker_memory_default_and_override(tmp_path, env_extra: dict[str, str], expected_mem: str) -> None:
    """Default memory is 1g, and swap is pinned to the same value.

    --memory-swap equal to --memory disables extra swap. PYTHON_COMPUTE_MEMORY
    replaces both flags together.
    """
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY": "k", **env_extra})
    assert proc.returncode == 0, proc.stderr
    assert [line for line in lines if line.startswith("--memory=")] == [f"--memory={expected_mem}"]
    assert [line for line in lines if line.startswith("--memory-swap=")] == [f"--memory-swap={expected_mem}"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
@pytest.mark.parametrize(
    ("env_extra", "expected_port"),
    [({}, "8000"), ({"PYTHON_COMPUTE_PORT": "9001"}, "9001")],
)
def test_start_docker_publishes_python_compute_port(tmp_path, env_extra: dict[str, str], expected_port: str) -> None:
    """PYTHON_COMPUTE_PORT is both the published port and the listener."""
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY": "k", **env_extra})
    assert proc.returncode == 0, proc.stderr
    assert [line for line in lines if line.startswith("127.0.0.1:")] == [f"127.0.0.1:{expected_port}:{expected_port}"]
    assert [line for line in lines if line.startswith("PYTHON_COMPUTE_PORT=")] == [f"PYTHON_COMPUTE_PORT={expected_port}"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell script")
def test_start_docker_rejects_missing_key_file(tmp_path) -> None:
    """A missing key file must not become a Docker directory mount."""
    caller = tmp_path / "elsewhere"
    caller.mkdir()
    proc, lines, _uid, _gid = _run_start_docker(tmp_path, {"PYTHON_COMPUTE_API_KEY_FILE": "missing-key"}, cwd=caller)
    assert proc.returncode != 0
    assert "not a file" in proc.stderr
    assert lines == []


def test_dockerfile_runner_copy_can_import_worker_base(tmp_path) -> None:
    """The compute bundle must import the server without the rest of plugin/."""
    from scripts.build_compute_bundle import assemble_compute_bundle

    repo = Path(__file__).resolve().parents[2]

    app = tmp_path / "app"
    assemble_compute_bundle(str(repo), str(app), strip=True)

    proc = subprocess.run(
        [sys.executable, "-S", "-P", "-c", "import compute_service.worker_base, compute_service.server, compute_service.formula_worker, plugin.scripting.named_scripts"], cwd=app, env={"PYTHONPATH": str(app), "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def test_ocr_path_is_allowed_nonexistent_file(tmp_path) -> None:
    """ocr_path_is_allowed checks prefix allowlist even if file does not exist yet."""
    from compute_service.config import ocr_path_is_allowed

    missing = tmp_path / "does_not_exist.png"
    assert ocr_path_is_allowed(str(missing), (str(tmp_path),)) is True
    assert ocr_path_is_allowed(str(missing), ("/other/dir",)) is False


def test_ocr_path_is_allowed_root_directory() -> None:
    """Allowlisted root directory '/' must not fail due to double slash '//'."""
    from compute_service.config import ocr_path_is_allowed

    assert ocr_path_is_allowed("/tmp/image.png", ("/",)) is True
    assert ocr_path_is_allowed("/var/data/doc.pdf", ("/",)) is True


def test_address_string_avoids_reverse_dns() -> None:
    """_DeadlineRequestHandler.address_string must return raw IP without socket.getfqdn()."""
    from compute_service.server import WSGIDualStackServer

    server = WSGIDualStackServer("127.0.0.1", 0, listener_threads=8)
    try:
        handler_cls = server.RequestHandlerClass
        with patch("socket.getfqdn") as mock_fqdn:
            handler = handler_cls.__new__(handler_cls)
            handler.client_address = ("127.0.0.1", 54321)
            assert handler.address_string() == "127.0.0.1"
            mock_fqdn.assert_not_called()
    finally:
        server.server_close()


def test_source_text_from_part_unicode_chars() -> None:
    """_validate_source_text must count characters, not bytes, for UTF-8 code parts."""
    from compute_service.server import _validate_source_text
    from compute_service.json_forward import ExecuteRequestError

    # 10 Greek letters (each 2 bytes in UTF-8 = 20 bytes total)
    greek_code = "αβγδεζηθικ".encode("utf-8")
    assert len(greek_code) == 20
    # With limit=10, 10 characters should pass even though byte length is 20
    text = _validate_source_text(greek_code, limit=10, label="code", required=True)
    assert text == "αβγδεζηθικ"

    # With limit=9, 10 characters should be rejected
    with pytest.raises(ExecuteRequestError) as exc_info:
        _validate_source_text(greek_code, limit=9, label="code", required=True)
    assert exc_info.value.code == "CODE_TOO_LARGE"


def test_log_level_cli_arg() -> None:
    """--log-level CLI argument must be parsed and set in ComputeSettings."""
    from compute_service.server import _build_arg_parser, main

    parser = _build_arg_parser()
    args = parser.parse_args(["--log-level", "DEBUG"])
    assert args.log_level == "DEBUG"

    with patch("compute_service.server.run_server") as mock_run:
        assert main(["--log-level", "WARNING"]) == 0
        mock_run.assert_called_once()
        settings = mock_run.call_args[0][0]
        assert settings.log_level == "WARNING"


def test_accept_time_tracked_on_connection() -> None:
    """The accept map is keyed by the connection object, not id(conn)."""
    from compute_service.server import WSGIDualStackServer

    server = WSGIDualStackServer("127.0.0.1", 0, listener_threads=8)
    try:
        handler_cls = server.RequestHandlerClass
        handler = handler_cls.__new__(handler_cls)
        mock_conn = MagicMock()
        handler.connection = mock_conn
        handler.server = server
        handler.server._accept_times[mock_conn] = 12345.678
        handler.client_address = ("127.0.0.1", 54321)
        handler.request_version = "HTTP/1.1"
        handler.command = "GET"
        handler.path = "/health"
        import email.message

        handler.headers = email.message.Message()
        handler.rfile = io.BytesIO(b"")
        with patch.object(handler_cls, "setup"):
            environ = handler.get_environ()
            assert request_conn(environ).accept_time == 12345.678
    finally:
        server.server_close()
        assert len(server._accept_times) == 0


def test_wsgi_app_uses_the_current_formula_pool() -> None:
    """A replaced formula pool is used on the next execute and session reset.

    Otherwise bound methods stay pointed at the dead pool after
    ``shutdown_formula_pool()``.
    """
    first = MagicMock()
    second = MagicMock()
    first.execute.return_value = {"status": "ok", "result": 1}
    second.execute.return_value = {"status": "ok", "result": 2}
    first.reset_session.return_value = {"status": "ok"}
    second.reset_session.return_value = {"status": "ok"}
    current = {"pool": first}

    def get_pool(_settings: object = None) -> MagicMock:
        return current["pool"]

    payload = json.dumps({"code": "result = 1"}).encode("utf-8")
    with patch("compute_service.formula_pool.get_formula_pool", side_effect=get_pool) as get_mock:
        app = create_wsgi_app(ComputeSettings())
        status, _headers, body = _wsgi_post(app, payload, path="/v1/execute", headers={"Content-Type": "application/json"})
        assert status.startswith("200")
        assert body["result"] == 1
        reset_status, _reset_headers, reset_body = _wsgi_post(app, b"{}", query="session_id=wb1")
        assert reset_status.startswith("200")
        assert reset_body["status"] == "ok"
        first.execute.assert_called_once()
        first.reset_session.assert_called_once()
        assert first.reset_session.call_args.args[0] == "wb1"

        current["pool"] = second
        status, _headers, body = _wsgi_post(app, payload, path="/v1/execute", headers={"Content-Type": "application/json"})
        assert status.startswith("200")
        assert body["result"] == 2
        reset_status, _reset_headers, reset_body = _wsgi_post(app, b"{}", query="session_id=wb1")
        assert reset_status.startswith("200")
        assert reset_body["status"] == "ok"
        second.execute.assert_called_once()
        second.reset_session.assert_called_once()
        assert first.execute.call_count == 1
        assert first.reset_session.call_count == 1
        assert get_mock.call_count == 4


def test_run_with_logging_deadline_errors_before_headers() -> None:
    """A raise before headers sends one JSON 500 and releases the permit."""
    from compute_service.server import _Admission, _Route, _gated

    calls: list[str] = []

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: object = None) -> None:
        del headers, exc_info
        calls.append(status)

    def handle(_environ: Any, _start: Any, _settings: Any, _adm: Any) -> list[bytes]:
        raise RuntimeError("early")

    def prepare(_environ: Any, _settings: Any, _start: Any, _route: Any) -> tuple[_Admission | None, list[bytes] | None]:
        return (_Admission(deadline=Deadline(5.0), parsed={"id": "early"}, req_id="early"), None)

    sem = threading.Semaphore(1)
    route = _Route(prepare, handle, default_timeout_sec=5, busy_code="WORKER_POOL_BUSY", busy_message="busy")
    body = _gated({"PATH_INFO": "/v1/execute", "HTTP_HOST": "127.0.0.1"}, start_response, ComputeSettings(), sem, route)
    assert calls == ["500 Internal Server Error"]
    assert b"INTERNAL_ERROR" in b"".join(body)
    assert sem.acquire(timeout=0)
    assert not sem.acquire(timeout=0)


def test_bearer_scheme_case_insensitive() -> None:
    """RFC 7235: Bearer auth scheme prefix is case-insensitive."""
    settings = ComputeSettings(api_key="my-secret-key")
    app = create_wsgi_app(settings, execute_fn=lambda **kwargs: {"status": "ok", "result": 1})

    for header_val in ("Bearer my-secret-key", "bearer my-secret-key", "BEARER my-secret-key", "BeArEr my-secret-key"):
        status, headers, parsed = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Authorization": header_val, "Content-Type": "application/json"})
        assert status == "200 OK", f"Failed for header: {header_val}"
        assert parsed.get("status") == "ok"

    # Malformed prefix fails
    status, headers, parsed = _wsgi_post(app, b'{"code": "result = 1"}', path="/v1/execute", headers={"Authorization": "Token my-secret-key", "Content-Type": "application/json"})
    assert status == "401 Unauthorized"


def test_session_reset_budget_is_max_timeout_sec() -> None:
    """Reset admission deadline uses max_timeout_sec so it can outlast a long cell."""
    seen: list[Deadline] = []

    def fake_reset(sid: str, *, deadline: Deadline) -> dict[str, Any]:
        del sid
        seen.append(deadline)
        return {"status": "ok"}

    app = create_wsgi_app(ComputeSettings(default_timeout_sec=5, max_timeout_sec=90), reset_fn=fake_reset)
    status, _headers, parsed = _wsgi_post(app, b'{"id": "reset-budget"}', path="/v1/session/reset", query="session_id=s123", headers={"Content-Type": "application/json"})
    assert status == "200 OK"
    assert parsed.get("status") == "ok"
    assert len(seen) == 1
    assert seen[0].budget_sec == 90.0
    assert 5 < seen[0].left() <= 90


def test_vision_unknown_helper_is_400() -> None:
    """An unknown helper is rejected with HTTP 400 INVALID_REQUEST before reaching the pool."""

    class _Pool:
        def execute(self, **_kwargs: Any) -> dict[str, Any]:
            raise AssertionError("unknown helper must not reach the pool")

    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    with patch("compute_service.vision.get_vision_pool", return_value=_Pool()):
        status, _headers, body = _wsgi_vision_post(app, {"id": "bad-h", "helper": "detect_objects"}, b"png")
    assert status.startswith("400")
    assert body.get("code") == "INVALID_REQUEST"
    assert body.get("id") == "bad-h"
    assert "detect_objects" in str(body.get("error"))


def test_vision_blank_helper_defaults_to_extract_text() -> None:
    seen: list[str] = []

    class _Pool:
        def execute(self, **kwargs: Any) -> dict[str, Any]:
            seen.append(str(kwargs.get("helper")))
            return {"status": "ok", "id": kwargs.get("req_id")}

    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    with patch("compute_service.vision.get_vision_pool", return_value=_Pool()):
        for meta in ({"id": "def-h"}, {"id": "def-h", "helper": "  "}):
            status, _headers, parsed = _wsgi_vision_post(app, meta, b"png")
            assert status.startswith("200")
            assert parsed.get("status") == "ok"
    assert seen == ["extract_text", "extract_text"]


def test_vision_missing_image_is_400_with_code() -> None:
    """A vision request with no image returns HTTP 400 MISSING_IMAGE_SOURCE."""
    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    status, _headers, body = _wsgi_vision_post(app, {"id": "no-image", "helper": "extract_text"})
    assert status.startswith("400")
    assert body.get("code") == "MISSING_IMAGE_SOURCE"
    assert body.get("id") == "no-image"


def test_vision_blank_file_path_is_missing_image_source() -> None:
    """A blank file_path is no path. The worker's INVALID_FILE_PATH is not this response."""
    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    for raw_path in ("", "   "):
        status, _headers, body = _wsgi_vision_post(app, {"id": "blank-path", "helper": "extract_text", "file_path": raw_path})
        assert status.startswith("400")
        assert body.get("code") == "MISSING_IMAGE_SOURCE"
        assert body.get("id") == "blank-path"


def test_vision_rejects_image_and_file_path_together() -> None:
    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    status, _headers, body = _wsgi_vision_post(app, {"id": "both", "file_path": "/tmp/x.png"}, b"png")
    assert status.startswith("400")
    assert body.get("code") == "INVALID_REQUEST"
    assert body.get("id") == "both"


def test_session_reset_worker_error_returns_500() -> None:
    """Worker-side reset failure is server fault and returns HTTP 500 (not 400)."""
    settings = ComputeSettings()

    def fake_reset(sid: str, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "error", "error": "Worker failed to clear namespace"}

    app = create_wsgi_app(settings, reset_fn=fake_reset)
    status, headers, parsed = _wsgi_post(app, b'{"id": "test-reset"}', path="/v1/session/reset", query="session_id=s123", headers={"Content-Type": "application/json"})
    assert status == "500 Internal Server Error"
    assert parsed.get("status") == "error"
    assert parsed.get("id") == "test-reset"


def test_session_reset_infra_error_returns_503() -> None:
    """Infrastructure failure during reset returns HTTP 503."""
    settings = ComputeSettings()

    def fake_reset(sid: str, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "error", "code": "WORKER_POOL_BUSY", "error": "Pool busy"}

    app = create_wsgi_app(settings, reset_fn=fake_reset)
    status, headers, parsed = _wsgi_post(app, b'{"id": "test-reset"}', path="/v1/session/reset", query="session_id=s123", headers={"Content-Type": "application/json"})
    assert status == "503 Service Unavailable"
    assert parsed.get("code") == "WORKER_POOL_BUSY"


def test_mapped_status_json_encode_failure_is_500() -> None:
    """A JSON encode failure on a mapped error code returns HTTP 500 INTERNAL_ERROR."""

    def bad(**_kwargs: Any) -> dict[str, Any]:
        return {"status": "error", "code": "WORKER_POOL_BUSY", "error": object()}

    app = create_wsgi_app(ComputeSettings(), execute_fn=bad)
    status, _headers, body = _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute")
    assert status.startswith("500")
    assert body.get("code") == "INTERNAL_ERROR"
    assert "JSON encode failed" in body.get("error", "")


def test_result_too_large_maps_to_413() -> None:
    """Worker returning RESULT_TOO_LARGE maps to HTTP 413 Payload Too Large and omits internal namespace fields."""
    settings = ComputeSettings()

    def fake_execute(**kwargs: Any) -> dict[str, Any]:
        return {
            "id": kwargs.get("req_id"),
            "status": "error",
            "code": "RESULT_TOO_LARGE",
            "error": "IPC frame exceeded 33 MiB",
            "namespace_created": True,
            "namespace_gen": 7,
        }

    app = create_wsgi_app(settings, execute_fn=fake_execute)
    status, headers, parsed = _wsgi_post(app, b'{"code": "result = ' + b"x" * 100 + b'"}', path="/v1/execute", headers={"Content-Type": "application/json"})
    assert status == "413 Payload Too Large"
    assert parsed.get("code") == "RESULT_TOO_LARGE"
    assert "namespace_created" not in parsed
    assert "namespace_gen" not in parsed


def test_session_id_reserved_namespace_rejected() -> None:
    """Session IDs ending in :init or starting with isolated: are rejected with HTTP 400."""
    settings = ComputeSettings()
    app = create_wsgi_app(settings, execute_fn=lambda **kwargs: {"status": "ok"})

    for reserved_sid in ("user-session:init", "isolated:abc123", "calc", "notebook"):
        status, headers, parsed = _wsgi_post(app, b'{"code": "result = 1", "mode": "shared"}', path="/v1/execute", query=f"session_id={reserved_sid}", headers={"Content-Type": "application/json"})
        assert status == "400 Bad Request"
        assert parsed.get("code") == "INVALID_SESSION_ID"


def test_empty_multi_data_result() -> None:
    payload = {"status": "ok", "result": {"__wa_payload__": "multi_data", "items": []}}
    out = normalize_execute_response(payload)
    assert out["result"] == []


@pytest.fixture(scope="module")
def _shared_query_session_app():
    pool = FormulaProcessPool(settings=ComputeSettings(workers=1, default_timeout_sec=15))
    app = create_wsgi_app(ComputeSettings(host="127.0.0.1", workers=1), execute_fn=lambda **kw: pool.execute(**kw))
    try:
        yield app
    finally:
        pool.shutdown()
        shutdown_formula_pool()


@pytest.mark.nightly
def test_query_session_id_selects_shared_ignoring_client_mode(_shared_query_session_app) -> None:
    """?session_id= enables sticky shared state even when the body still says mode=isolated."""
    sid = "query-sid-overrides-mode"
    status1, _h1, first = _wsgi_post(_shared_query_session_app, json.dumps({"code": "x = 9\nresult = x", "mode": "isolated"}).encode("utf-8"), path="/v1/execute", query=f"session_id={sid}", headers={"Content-Type": "application/json"})
    assert status1.startswith("200") and first.get("result") == 9
    status2, _h2, second = _wsgi_post(_shared_query_session_app, json.dumps({"code": "result = x + 1", "mode": "shared"}).encode("utf-8"), path="/v1/execute", query=f"session_id={sid}", headers={"Content-Type": "application/json"})
    assert status2.startswith("200") and second.get("result") == 10
    status3, _h3, third = _wsgi_post(_shared_query_session_app, json.dumps({"code": "result = x", "mode": "bogus"}).encode("utf-8"), path="/v1/execute", query=f"session_id={sid}", headers={"Content-Type": "application/json"})
    assert status3.startswith("200") and third.get("result") == 9


@pytest.mark.nightly
def test_omitted_query_session_id_is_isolated_even_with_mode_shared(_shared_query_session_app) -> None:
    """Without ?session_id=, leftover mode=shared in JSON does not keep state."""
    _s1, _h1, r1 = _wsgi_post(_shared_query_session_app, json.dumps({"code": "flag = 3\nresult = flag", "mode": "shared"}).encode("utf-8"), path="/v1/execute", headers={"Content-Type": "application/json"})
    assert r1["status"] == "ok" and r1["result"] == 3
    _s2, _h2, r2 = _wsgi_post(_shared_query_session_app, json.dumps({"code": "result = flag", "mode": "shared"}).encode("utf-8"), path="/v1/execute", headers={"Content-Type": "application/json"})
    assert r2["status"] == "error"


def test_malformed_client_mode_is_ignored() -> None:
    """Arbitrary mode values are not validated; routing uses ?session_id= only."""
    seen: list[str] = []

    def execute_fn(**kwargs):
        seen.append(kwargs.get("session_id"))
        return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

    app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
    for mode in (False, 0, "Shared", "bogus"):
        body = json.dumps({"code": "result = 1", "mode": mode}).encode()
        status, _headers, _parsed = _wsgi_post(app, body, path="/v1/execute", headers={"Content-Type": "application/json"})
        assert status.startswith("200")
    assert seen == [None] * 4


def test_slow_body_drip_is_408(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow body drip respects the total body deadline and returns HTTP 408."""
    import compute_service.server as cs_server
    from compute_service.server import _read_request_body

    monkeypatch.setattr(cs_server, "REQUEST_READ_TIMEOUT_SEC", 0.15)

    class _Drip:
        def read1(self, _n: int) -> bytes:
            time.sleep(0.3)
            return b"x"

        def read(self, n: int) -> bytes:
            time.sleep(5)
            return b"x" * n

    statuses: list[str] = []

    def start_response(status: str, _headers: list, _exc_info: Any = None) -> None:
        statuses.append(status)

    environ = {"CONTENT_LENGTH": "100000", "wsgi.input": _Drip()}
    started = time.monotonic()
    body, err = _read_request_body(environ, ComputeSettings(), start_response)
    assert time.monotonic() - started < 2.0
    assert body is None
    assert err is not None
    assert statuses[0].startswith("408")
    parsed = json.loads(b"".join(err))
    assert parsed.get("code") == "READ_TIMEOUT"


def test_body_settimeout_failure_is_408() -> None:
    """A failed settimeout must not leave the previous socket timeout in force."""
    from compute_service.server import _read_request_body

    class _Boom:
        def settimeout(self, _value: float) -> None:
            raise OSError("cannot arm deadline")

    class _Drip:
        def read1(self, n: int) -> bytes:
            time.sleep(5)
            return b"x" * n

    statuses: list[str] = []

    def start_response(status: str, _headers: list, _exc_info: Any = None) -> None:
        statuses.append(status)

    environ = {"CONTENT_LENGTH": "1000", "wsgi.input": _Drip()}
    rc = request_conn(environ)
    rc.connection = _Boom()
    rc.accept_time = time.monotonic()
    started = time.monotonic()
    body, err = _read_request_body(environ, ComputeSettings(), start_response)
    assert time.monotonic() - started < 1.0
    assert body is None
    assert err is not None
    assert statuses[0].startswith("408")
    parsed = json.loads(b"".join(err))
    assert parsed.get("code") == "READ_TIMEOUT"


def test_drain_restores_socket_timeout() -> None:
    from compute_service.server import _drain_body_before_error

    class _Conn:
        def __init__(self, timeout: float | None) -> None:
            self.timeout = timeout

        def gettimeout(self) -> float | None:
            return self.timeout

        def settimeout(self, value: float | None) -> None:
            self.timeout = value

    class _Unread:
        def __init__(self) -> None:
            self.timeout = 30.0
            self.set_calls = 0

        def gettimeout(self) -> float:
            raise OSError("cannot read timeout")

        def settimeout(self, value: float | None) -> None:
            self.set_calls += 1
            self.timeout = value

    class _Body:
        def read(self, n: int) -> bytes:
            return b"x" * n

    body = _Body()
    conn = _Conn(30.0)
    env = {"CONTENT_LENGTH": "10", "wsgi.input": body}
    request_conn(env).connection = conn
    _drain_body_before_error(env)
    assert conn.timeout == 30.0

    # None is blocking. It must be restored, not left at the 1s drain budget.
    blocking = _Conn(None)
    env2 = {"CONTENT_LENGTH": "10", "wsgi.input": body}
    request_conn(env2).connection = blocking
    _drain_body_before_error(env2)
    assert blocking.timeout is None

    unread = _Unread()
    env3 = {"CONTENT_LENGTH": "10", "wsgi.input": body}
    request_conn(env3).connection = unread
    _drain_body_before_error(env3)
    assert unread.set_calls == 0
    assert unread.timeout == 30.0


def test_drain_body_uses_read_start_clock() -> None:
    """A queued request whose accept_time is past the body-read limit still drains its body."""
    import compute_service.server as cs

    env = {"CONTENT_LENGTH": "5", "wsgi.input": io.BytesIO(b"12345")}
    request_conn(env).accept_time = time.monotonic() - cs.REQUEST_READ_TIMEOUT_SEC - 1
    cs._drain_body_before_error(env)
    assert env["wsgi.input"].tell() == 5
    assert request_conn(env).close_connection is False


def test_app_close_connection_on_request_conn_reaches_handler_after_run() -> None:
    """wsgiref shallow-copies environ for the app; RequestConn is shared so handle() sees close_connection."""
    from compute_service.wsgi_server import DeadlineRequestHandler

    def closing_app(environ: dict[str, Any], start_response: Any):
        start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", "2")])
        # Yield first so wsgiref sends headers (cleanup_headers runs) before close_connection is set.
        yield b"{}"
        request_conn(environ).close_connection = True

    # Skip setup() because there is no socket.
    req_handler = object.__new__(DeadlineRequestHandler)
    req_handler.rfile = io.BytesIO(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
    req_handler.wfile = io.BytesIO()
    req_handler.connection = MagicMock()
    req_handler.client_address = ("127.0.0.1", 12345)
    req_handler.server = MagicMock()
    req_handler.server.server_name = "127.0.0.1"
    req_handler.server.server_port = 8765
    req_handler.server.base_environ = {
        "SERVER_NAME": "127.0.0.1",
        "GATEWAY_INTERFACE": "CGI/1.1",
        "SERVER_PORT": "8765",
        "REMOTE_HOST": "",
        "CONTENT_LENGTH": "",
        "SCRIPT_NAME": "",
    }
    req_handler.server.get_app.return_value = closing_app

    req_handler.handle()

    assert b"Connection: close" not in req_handler.wfile.getvalue()
    assert req_handler.close_connection is True


def test_gated_does_not_start_response_twice() -> None:
    """A failure after headers are sent must not call start_response again."""
    calls: list[str] = []

    def start_response(status: str, _headers: list, _exc_info: Any = None) -> None:
        if calls:
            raise AssertionError("start_response called twice")
        calls.append(status)

    def execute_fn(**_kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "result_json": b'{"status":"ok"}'}

    def boom(environ: dict, start: Any, settings: ComputeSettings, admission: Any, *, get_execute: Any = None) -> list[bytes]:
        del environ, settings, admission, get_execute
        start("200 OK", [("Content-Type", "application/json"), ("Content-Length", "2")])
        raise RuntimeError("after headers")

    with patch("compute_service.server._handle_execute", boom):
        app = create_wsgi_app(ComputeSettings(), execute_fn=execute_fn)
        out = b"".join(app({"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "QUERY_STRING": "", "CONTENT_LENGTH": "2", "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(b"{}")}, start_response))
    assert calls == ["200 OK"]
    assert out == b""


def test_gated_prepare_exception_is_json_internal_error() -> None:
    """An unexpected prepare failure stays on the JSON error path and takes no permit.

    A failure in prepare must be mapped to INTERNAL_ERROR, otherwise an
    unhandled error could escape as an unformatted HTML 500.
    """
    from compute_service.server import _Admission, _Route, _gated

    statuses: list[str] = []

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: object = None) -> None:
        del headers, exc_info
        statuses.append(status)

    def prepare(_environ: Any, _settings: Any, _start: Any, _route: Any) -> tuple[_Admission | None, list[bytes] | None]:
        raise RuntimeError("prepare blew up")

    def handle(_environ: Any, _start: Any, _settings: Any, _admission: _Admission) -> list[bytes]:
        return []

    sem = threading.Semaphore(1)
    route = _Route(prepare, handle, default_timeout_sec=5, busy_code="WORKER_POOL_BUSY", busy_message="busy")
    body = _gated({"PATH_INFO": "/v1/execute", "HTTP_HOST": "127.0.0.1"}, start_response, ComputeSettings(), sem, route)
    assert statuses == ["500 Internal Server Error"]
    assert b"INTERNAL_ERROR" in b"".join(body)
    assert sem.acquire(timeout=0)
    assert not sem.acquire(timeout=0)


def test_sticky_burst_fills_shared_permits() -> None:
    """Sticky calls waiting on one worker hold the shared permits, so an isolated call waits and then gets 503."""
    hold = threading.Event()
    entered = threading.Semaphore(0)

    def execute_fn(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("session_id"):
            entered.release()
            assert hold.wait(timeout=5)
        return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

    app = create_wsgi_app(ComputeSettings(workers=4, ocr_workers=0), execute_fn=execute_fn, semaphore=threading.Semaphore(2))
    body = json.dumps({"code": "result = 1", "mode": "shared"}).encode("utf-8")
    statuses: list[str] = []
    threads = [threading.Thread(target=lambda sid=sid: statuses.append(_wsgi_post(app, body, path="/v1/execute", query=f"session_id={sid}")[0])) for sid in ("a", "b")]
    for thread in threads:
        thread.start()
    try:
        for _unused in threads:
            assert entered.acquire(timeout=5)
        isolated, _headers, parsed = _wsgi_post(app, json.dumps({"code": "result = 1", "timeout_ms": 100}).encode("utf-8"), path="/v1/execute")
        assert isolated.startswith("503")
        assert parsed.get("code") == "WORKER_POOL_BUSY"
    finally:
        hold.set()
        for thread in threads:
            thread.join(timeout=5)
    assert statuses == ["200 OK", "200 OK"]
    assert _wsgi_post(app, json.dumps({"code": "result = 1"}).encode("utf-8"), path="/v1/execute")[0].startswith("200")


def test_invalid_base64_and_params_are_400() -> None:
    fake_pool = MagicMock()
    app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    json_payload = json.dumps({"id": "v", "helper": "extract_text"}).encode("utf-8")
    with patch("compute_service.vision.get_vision_pool", return_value=fake_pool):
        status, _headers, body = _wsgi_post(app, json_payload, path="/v1/vision", headers={"Content-Type": "application/json"})
    assert status.startswith("400")
    assert body.get("error") == "Invalid vision body"
    fake_pool.execute.assert_not_called()

    params_app = create_wsgi_app(ComputeSettings(ocr_workers=1))
    status, _headers, body = _wsgi_vision_post(params_app, {"params": ["nope"]}, b"png")
    assert status.startswith("400")
    assert body.get("code") == "INVALID_REQUEST"


def test_vision_image_bytes_not_parsed_as_json() -> None:
    raw_img = b"\xff\xfe{not-json"
    fake_pool = MagicMock()
    fake_pool.execute.return_value = {"status": "ok"}
    app = create_wsgi_app(ComputeSettings(ocr_workers=1))

    orig_loads = json.loads

    def guarded_loads(s, *args, **kwargs):
        if isinstance(s, (bytes, bytearray)) and raw_img in s:
            raise AssertionError("json.loads called with image bytes!")
        if isinstance(s, str) and "{not-json" in s:
            raise AssertionError("json.loads called with image string!")
        return orig_loads(s, *args, **kwargs)

    with patch("compute_service.vision.get_vision_pool", return_value=fake_pool), patch("compute_service.json_forward.json.loads", side_effect=guarded_loads):
        status, _headers, body = _wsgi_vision_post(app, {"id": "not-json-img"}, raw_img)
    assert status.startswith("200")
    fake_pool.execute.assert_called_once()
    assert fake_pool.execute.call_args.kwargs["image"] == raw_img


@pytest.mark.nightly
@pytest.mark.skipif(sys.platform == "win32", reason="subprocess SIGTERM is TerminateProcess and is not delivered to the Python handler")
def test_sigterm_abandons_inflight_execute_and_exits(tmp_path: Path) -> None:
    """SIGTERM during a slow cell closes the listener, logs the drain warning, and exits 0.

    The production drain is 30s (compute_service/wsgi_server.py HTTP_DRAIN_SEC).
    This test assigns compute_service.server.HTTP_DRAIN_SEC = 1.0 inside a
    tmp_path wrapper before main(). server.py binds that name with
    ``from compute_service.wsgi_server import HTTP_DRAIN_SEC``, so patching
    the wsgi_server module attribute does not affect run_server. 1.0 formats
    as ``1s`` via ``%.0f``. The cell sleeps 8s, which is longer than the 6s
    exit bound, so a shutdown that waits for the cell fails.

    Probed on this tree: listener refused ~20ms after SIGTERM, exactly one
    ``HTTP request drain exceeded 1s`` WARNING, exit 0 in about 1.0–1.5s.
    """
    repo = Path(__file__).resolve().parents[2]
    drain_sec = 1.0
    cell_sleep_sec = 8
    # Shorter than cell_sleep_sec. Observed shutdown was ~1.5s with start_new_session.
    exit_bound_sec = 6.0
    health_bound_sec = 10.0
    exec_bound_sec = 10.0
    refused_bound_sec = 2.0

    wrapper = tmp_path / "boot_short_drain.py"
    wrapper.write_text(f"import sys\nsys.path.insert(0, {str(repo)!r})\nimport compute_service.server as server\nserver.HTTP_DRAIN_SEC = {drain_sec!r}\nraise SystemExit(server.main())\n", encoding="utf-8")

    def _child_env() -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON_COMPUTE_")}
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(repo)
        env["WRITERAGENT_UNO_THREAD_GUARD"] = "0"
        env["MPLBACKEND"] = "Agg"
        return env

    def _pump(stream: Any, sink: list[str]) -> None:
        for line in iter(stream.readline, ""):
            sink.append(line)

    def _refused(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return False
        except ConnectionRefusedError:
            return True
        except OSError:
            return False

    proc: subprocess.Popen[str] | None = None
    lines: list[str] = []
    readers: list[threading.Thread] = []
    post_thread: threading.Thread | None = None
    post_done = threading.Event()
    try:
        last_log = ""
        bound_port = 0
        for _attempt in range(3):
            port = get_free_port()
            config_path = tmp_path / f"python-compute-{port}.json"
            config_path.write_text(json.dumps({"listen": {"host": "127.0.0.1", "port": port}, "ocr": {"workers": 0}, "logging": {"log_level": "DEBUG"}}), encoding="utf-8")
            cmd = [sys.executable, "-u", str(wrapper), "--config", str(config_path), "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--ocr-workers", "0", "--log-level", "DEBUG"]
            lines = []
            readers = []
            proc = subprocess.Popen(cmd, cwd=str(repo), env=_child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1, start_new_session=True)
            assert proc.stdout is not None and proc.stderr is not None
            for stream in (proc.stdout, proc.stderr):
                reader = threading.Thread(target=_pump, args=(stream, lines), daemon=True)
                reader.start()
                readers.append(reader)
            health_deadline = time.monotonic() + health_bound_sec
            healthy = False
            while time.monotonic() < health_deadline:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as resp:
                        body = resp.read().decode("utf-8")
                        healthy = resp.status == 200 and '"status": "healthy"' in body
                        break
                except (urllib.error.URLError, TimeoutError, OSError):
                    time.sleep(0.05)
            if healthy:
                bound_port = port
                break
            last_log = "".join(lines)
            if proc.poll() is not None and "Failed to bind" in last_log:
                proc = None
                continue
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc = None
            break
        assert proc is not None and bound_port != 0, last_log

        def _post() -> None:
            payload = json.dumps({"id": "slow-shutdown", "code": f"import time\ntime.sleep({cell_sleep_sec})\nresult = 1", "timeout_ms": 20000}).encode("utf-8")
            req = urllib.request.Request(f"http://127.0.0.1:{bound_port}/v1/execute", data=payload, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp.read()
            except Exception:
                # The abandoned cell closes the socket. The assertion is the
                # server log and the exit code, not this client error.
                pass
            finally:
                post_done.set()

        post_thread = threading.Thread(target=_post, daemon=True)
        post_thread.start()
        exec_deadline = time.monotonic() + exec_bound_sec
        while time.monotonic() < exec_deadline:
            if any("exec /v1/execute id='slow-shutdown'" in line for line in lines):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("".join(lines))
        assert proc.poll() is None, "".join(lines)

        # Listener must still be up until SIGTERM, or the later refused
        # check does not prove shutdown closed it.
        assert not _refused(bound_port)
        sig_at = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        refused_deadline = sig_at + refused_bound_sec
        refused = False
        while time.monotonic() < refused_deadline:
            if _refused(bound_port):
                refused = True
                break
            time.sleep(0.02)
        # Captured while the 8s cell is still running. After process exit the
        # port can be reused, so do not poll again.
        in_flight = not post_done.is_set()
        try:
            return_code = proc.wait(timeout=exit_bound_sec)
        except subprocess.TimeoutExpired:
            return_code = None
        elapsed = time.monotonic() - sig_at
        for reader in readers:
            reader.join(timeout=2)
        log_text = "".join(lines)
        assert refused, log_text
        assert in_flight, log_text
        assert return_code == 0, log_text
        assert elapsed < exit_bound_sec, log_text
        assert "Received repeated signal" not in log_text
        assert log_text.count("HTTP request drain exceeded") == 1
    finally:
        if proc is not None and proc.poll() is None:
            # SIGKILL, not a second SIGTERM. A second SIGTERM hits
            # os._exit(1) and fails the clean-exit assertion.
            kill_process_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if post_thread is not None:
            post_thread.join(timeout=5)


def test_drain_body_chunked_closes_connection() -> None:
    from compute_service.server import _drain_body_before_error

    # Chunked with no length marks close_connection and leaves input unread.
    stream1 = io.BytesIO(b"smuggled")
    env1 = {"HTTP_TRANSFER_ENCODING": "chunked", "wsgi.input": stream1}
    _drain_body_before_error(env1)
    assert request_conn(env1).close_connection is True
    assert stream1.tell() == 0

    # Content-Length with chunked encoding leaves bytes unconsumed and closes socket.
    stream2 = io.BytesIO(b"0\r\n\r\nGET /health...")
    env2 = {"HTTP_TRANSFER_ENCODING": "chunked", "CONTENT_LENGTH": "5", "wsgi.input": stream2}
    _drain_body_before_error(env2)
    assert request_conn(env2).close_connection is True
    assert stream2.tell() == 0

    # Content-Length without chunked header drains normally.
    stream3 = io.BytesIO(b"12345")
    env3 = {"CONTENT_LENGTH": "5", "wsgi.input": stream3}
    _drain_body_before_error(env3)
    assert request_conn(env3).close_connection is not True
    assert stream3.tell() == 5


def test_wsgi_chunked_401_closes_connection() -> None:
    settings = ComputeSettings(api_key="secret-key")
    app = create_wsgi_app(settings)
    smuggled = b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    stream = io.BytesIO(smuggled)
    status_holder: list[str] = []

    def start_response(status: str, headers: list) -> None:
        status_holder.append(status)

    environ = {"PATH_INFO": "/v1/execute", "REQUEST_METHOD": "POST", "HTTP_TRANSFER_ENCODING": "chunked", "HTTP_AUTHORIZATION": "Bearer wrong-key", "HTTP_HOST": "127.0.0.1", "wsgi.input": stream}
    out = b"".join(app(environ, start_response))
    assert status_holder[0].startswith("401")
    assert json.loads(out).get("code") == "UNAUTHORIZED"
    assert request_conn(environ).close_connection is True
    assert stream.read() == smuggled


def test_reset_queue_timeout_closes_connection() -> None:
    from compute_service.server import _Admission, _Route, _gated

    # Gated route timing out before execution.
    stream = io.BytesIO(b"smuggled GET /health")
    statuses: list[str] = []

    def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> None:
        statuses.append(status)

    def prepare(_environ: Any, _settings: Any, _start: Any, _route: Any) -> tuple[_Admission | None, list[bytes] | None]:
        return (_Admission(deadline=Deadline.from_absolute(1.0, 1.0), parsed={}), None)

    def handle(_environ: Any, _start: Any, _settings: Any, _admission: _Admission) -> list[bytes]:
        return []

    sem = threading.Semaphore(1)
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/session/reset", "QUERY_STRING": "session_id=abc", "HTTP_TRANSFER_ENCODING": "chunked", "HTTP_HOST": "127.0.0.1", "wsgi.input": stream}
    request_conn(env).accept_time = 0.0
    route = _Route(prepare, handle, default_timeout_sec=1, busy_code="WORKER_POOL_BUSY", busy_message="busy")
    res = _gated(env, start_response, ComputeSettings(), sem, route)
    payload = json.loads(b"".join(res).decode("utf-8"))
    assert statuses[0].startswith("503")
    assert payload.get("code") == "QUEUE_TIMEOUT"
    assert stream.tell() == 0

    # WSGI app rejects chunked reset early in prepare before taking a permit.
    app = create_wsgi_app(ComputeSettings())
    stream_app = io.BytesIO(b"smuggled GET /health")
    statuses_app: list[str] = []
    env_app = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/session/reset", "QUERY_STRING": "session_id=abc", "HTTP_TRANSFER_ENCODING": "chunked", "HTTP_HOST": "127.0.0.1", "wsgi.input": stream_app}
    request_conn(env_app).accept_time = 0.0
    _ = b"".join(app(env_app, lambda s, h: statuses_app.append(s)))
    assert statuses_app[0].startswith("400") or statuses_app[0].startswith("503")
    assert request_conn(env_app).close_connection is True
    assert stream_app.tell() == 0


def test_close_if_unread_body_sites() -> None:
    """A declared body left unread sets close_connection across all endpoints."""
    app = create_wsgi_app(ComputeSettings())

    test_cases = [
        ("GET", "/health", "5", "200 OK", True, None),
        ("POST", "/health", "5", "405 Method Not Allowed", True, "GET"),
        ("POST", "/nope", "5", "404 Not Found", True, None),
        ("GET", "/v1/execute", "5", "405 Method Not Allowed", True, "POST"),
        ("GET", "/health", None, "200 OK", False, None),
    ]

    for method, path, content_len, expected_status, expected_close, expected_allow in test_cases:
        status_holder: list[str] = []
        headers_holder: list[list[tuple[str, str]]] = []

        def start_response(status: str, headers: list[tuple[str, str]], _exc_info: Any = None) -> None:
            status_holder.append(status)
            headers_holder.append(headers)

        environ: dict[str, Any] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "HTTP_HOST": "127.0.0.1",
            "wsgi.input": io.BytesIO(b"12345" if content_len else b""),
        }
        if content_len is not None:
            environ["CONTENT_LENGTH"] = content_len

        _ = b"".join(app(environ, start_response))
        assert status_holder == [expected_status], f"Mismatch for {method} {path}"
        assert request_conn(environ).close_connection is expected_close, f"Close mismatch for {method} {path}"
        if expected_allow is not None:
            headers_dict = dict(headers_holder[0])
            assert headers_dict.get("Allow") == expected_allow


def test_vision_default_timeout_is_ocr_timeout() -> None:
    """Vision endpoint default deadline matches ocr_timeout_sec when timeout_ms is omitted."""
    recorded_deadline: list[Any] = []

    class FakeVisionPool:
        def execute(self, **kwargs: Any) -> dict[str, Any]:
            recorded_deadline.append(kwargs["deadline"])
            return {"status": "ok"}

    settings = ComputeSettings(ocr_timeout_sec=7, ocr_workers=1)
    app = create_wsgi_app(settings)
    fake_pool = FakeVisionPool()
    with patch("compute_service.vision.get_vision_pool", return_value=fake_pool):
        status, _headers, _body = _wsgi_vision_post(app, {"id": "vis-test"}, image=b"fake-image")

    assert status == "200 OK"
    assert len(recorded_deadline) == 1
    left = recorded_deadline[0].left()
    assert 6.0 < left <= 7.0


def test_reset_body_read_before_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    import compute_service.server as server_mod

    monkeypatch.setattr(server_mod, "admission_permits", lambda settings: 1)

    in_first_reset = threading.Event()
    unblock_first_reset = threading.Event()
    read_called_during_first = threading.Event()

    def mock_reset(session_id: str, **kwargs: Any) -> dict[str, Any]:
        del session_id, kwargs
        in_first_reset.set()
        unblock_first_reset.wait(timeout=5.0)
        return {"status": "ok"}

    settings = ComputeSettings()
    app = create_wsgi_app(settings, reset_fn=mock_reset)

    first_statuses: list[str] = []

    def run_first() -> None:
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/session/reset", "QUERY_STRING": "session_id=s1", "HTTP_HOST": "127.0.0.1", "wsgi.input": io.BytesIO(b'{"id":"first"}'), "CONTENT_LENGTH": str(len(b'{"id":"first"}'))}
        list(app(env, lambda s, h: first_statuses.append(s)))

    t1 = threading.Thread(target=run_first)
    t1.start()
    assert in_first_reset.wait(timeout=3.0)

    second_body = b'{"id":"second"}'
    second_stream = io.BytesIO(second_body)

    class CustomStream:
        def read(self, n: int = -1) -> bytes:
            if in_first_reset.is_set() and not unblock_first_reset.is_set():
                read_called_during_first.set()
            return second_stream.read(n)

    second_statuses: list[str] = []

    def run_second() -> None:
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/session/reset", "QUERY_STRING": "session_id=s2", "HTTP_HOST": "127.0.0.1", "wsgi.input": CustomStream(), "CONTENT_LENGTH": str(len(second_body))}
        list(app(env, lambda s, h: second_statuses.append(s)))

    t2 = threading.Thread(target=run_second)
    t2.start()

    assert read_called_during_first.wait(timeout=3.0)

    chunked_statuses: list[str] = []
    chunked_env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/session/reset", "QUERY_STRING": "session_id=s3", "HTTP_HOST": "127.0.0.1", "HTTP_TRANSFER_ENCODING": "chunked", "wsgi.input": io.BytesIO(b"smuggled")}
    _ = b"".join(app(chunked_env, lambda s, h: chunked_statuses.append(s)))
    assert chunked_statuses[0].startswith("400")

    unblock_first_reset.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert not t1.is_alive()
    assert not t2.is_alive()
    assert first_statuses[0].startswith("200")
    assert second_statuses[0].startswith("200")


def test_execute_receives_the_admission_deadline() -> None:
    """The handler builds one Deadline at admission and the pool receives that object, not a timeout to restart."""

    seen: dict[str, Any] = {}

    def execute_fn(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

    app = create_wsgi_app(ComputeSettings(workers=1), execute_fn=execute_fn)
    status, _headers, _parsed = _wsgi_post(app, json.dumps({"code": "result = 1", "timeout_ms": 7000}).encode("utf-8"), path="/v1/execute")
    assert status.startswith("200")
    clock = seen["deadline"]
    assert isinstance(clock, Deadline)
    assert clock.budget_sec == 7.0
    assert 6.0 < clock.left() <= 7.0
    assert "timeout_sec" not in seen


def test_arrival_order_semaphore_hands_permits_to_the_first_waiter() -> None:
    """A later acquire must not take a permit while an earlier waiter is queued."""
    from compute_service.server import _ArrivalOrderSemaphore

    sem = _ArrivalOrderSemaphore(1)
    assert sem.acquire(timeout=0)
    hold = threading.Event()
    got = threading.Event()

    def waiter() -> None:
        assert sem.acquire(timeout=5)
        got.set()
        assert hold.wait(timeout=5)
        sem.release()

    first = threading.Thread(target=waiter)
    first.start()
    wait_until(lambda: len(sem._waiters) == 1)
    sem.release()
    # A new caller must not take the permit the waiter was handed.
    assert not sem.acquire(timeout=0)
    hold.set()
    first.join(timeout=5)
    assert not first.is_alive()
    assert got.is_set()
    assert sem.acquire(timeout=0)


def test_arrival_order_semaphore_timeout_zero_does_not_wait() -> None:
    from compute_service.server import _ArrivalOrderSemaphore

    sem = _ArrivalOrderSemaphore(1)
    assert sem.acquire(timeout=0)
    assert not sem.acquire(timeout=0)
    sem.release()
    assert sem.acquire(timeout=0)


def test_arrival_order_semaphore_timeout_does_not_leave_a_waiter_queued() -> None:
    """A waiter that gives up must leave the queue so a later caller can take the permit."""
    from compute_service.server import _ArrivalOrderSemaphore

    sem = _ArrivalOrderSemaphore(1)
    assert sem.acquire(timeout=0)
    assert not sem.acquire(timeout=0.01)
    sem.release()
    assert sem.acquire(timeout=0)


def test_default_admission_serves_waiters_in_arrival_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production gate, not a test override, serves execute waiters in arrival order."""
    import compute_service.server as server_mod

    monkeypatch.setattr(server_mod, "admission_permits", lambda settings: 1)
    captured: list[server_mod._ArrivalOrderSemaphore] = []
    real = server_mod._ArrivalOrderSemaphore

    class _Capture(real):
        def __init__(self, value: int) -> None:
            super().__init__(value)
            captured.append(self)

    monkeypatch.setattr(server_mod, "_ArrivalOrderSemaphore", _Capture)

    hold = threading.Event()
    first_entered = threading.Event()
    order: list[str] = []

    def execute_fn(**kwargs: Any) -> dict[str, Any]:
        req_id = str(kwargs.get("req_id"))
        order.append(req_id)
        if req_id == "hold":
            first_entered.set()
            assert hold.wait(timeout=5)
        return {"status": "ok", "result_json": b'{"status":"ok","result":1}'}

    app = create_wsgi_app(ComputeSettings(workers=1), execute_fn=execute_fn)
    assert captured, "default admission must use the arrival-order gate"

    def post(req_id: str) -> None:
        _wsgi_post(app, json.dumps({"id": req_id, "code": "result = 1"}).encode("utf-8"), path="/v1/execute")

    holder = threading.Thread(target=post, args=("hold",))
    holder.start()
    assert first_entered.wait(timeout=5)
    gate = captured[0]

    first = threading.Thread(target=post, args=("first",))
    first.start()
    wait_until(lambda: len(gate._waiters) == 1)
    second = threading.Thread(target=post, args=("second",))
    second.start()
    wait_until(lambda: len(gate._waiters) == 2)

    hold.set()
    holder.join(timeout=5)
    first.join(timeout=5)
    second.join(timeout=5)
    assert not holder.is_alive() and not first.is_alive() and not second.is_alive()
    assert order == ["hold", "first", "second"]
