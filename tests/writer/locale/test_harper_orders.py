# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random Harper walks against a scripted harper-ls that dies, hangs, or lies.

``HarperRuntime`` talks LSP on real pipes. A small Python harper-ls finds
``eror`` and offers ``error``. Writer's walk stops at the first sentence
with no result and starts the next walk at the first sentence.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import signal
import stat
import sys
import threading
import time
from typing import Any

import pytest

from plugin.writer.locale.harper import (
    HarperRuntimeState,
    harper_ensure_ready_async,
    shutdown_harper_runtime,
)
import plugin.writer.locale.harper as harper_module
from tests.harness.order_runs import OrderRun, planted, run_orders
from tests.testing_utils import pid_is_alive

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX harper-ls signals")

_DEFAULT_ORDERS = 20
_SEED_ENV = "WRITERAGENT_HARPER_SEED"
_ORDERS_ENV = "WRITERAGENT_HARPER_ORDERS"
_SENTENCE_WAIT_SEC = 25.0
_LINT_LIMIT_SEC = 2.9
_ACTIVE_BINARY = {"path": ""}
_FAKE_HARPER = r'''#!PYTHON
import json
import os
import signal
import sys
import time

def _read():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("ascii").partition(":")
        headers[key.strip().lower()] = value.strip()
    n = int(headers["content-length"])
    return json.loads(sys.stdin.buffer.read(n).decode("utf-8"))

def _write(payload):
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()

def _cut():
    sys.stdout.buffer.write(b"Content-Length: 80\r\n\r\n{\"jsonrpc\":")
    sys.stdout.buffer.flush()
    time.sleep(30)

def _garbage():
    sys.stdout.buffer.write(b"not-an-lsp-frame\r\n\r\n")
    sys.stdout.buffer.flush()

plan_path = os.environ["HARPER_ORDER_PLAN"]
state_path = plan_path + ".state"
with open(plan_path, encoding="utf-8") as fh:
    plan = json.load(fh)
kill_token = plan.get("kill_token") or ""
if os.path.isfile(state_path):
    with open(state_path, encoding="utf-8") as fh:
        steps = json.load(fh)
else:
    steps = list(plan.get("steps") or [])
uri = ""
version = 0
text = ""

def _save_steps():
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(steps, fh)

def _apply(when):
    while steps and steps[0].get("when") not in (when, "any"):
        # A start-only fault that missed initialize must not stall later phases.
        if steps[0].get("when") == "start" and when != "start":
            steps.pop(0)
            _save_steps()
            continue
        break
    if not steps or steps[0].get("when") not in (when, "any"):
        return "ok"
    step = steps.pop(0)
    _save_steps()
    action = step.get("do") or "ok"
    if action == "slow":
        time.sleep(0.25)
        return "ok"
    if action == "die":
        os._exit(1)
    if action == "hang":
        time.sleep(1.5)
        return "ok"
    if action == "cut":
        _cut()
        os._exit(1)
    if action == "garbage":
        _garbage()
        return "skip"
    if action == "stop":
        os.kill(os.getpid(), signal.SIGSTOP)
        return "ok"
    if action == "fail_start":
        os._exit(1)
    return "ok"

while True:
    msg = _read()
    if msg is None:
        break
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        if _apply("start") == "skip":
            continue
        _write({"jsonrpc": "2.0", "id": req_id, "result": {"capabilities": {}}})
        continue
    if method == "initialized":
        continue
    if method in ("textDocument/didOpen", "textDocument/didChange"):
        params = msg.get("params") or {}
        doc = params.get("textDocument") or {}
        uri = doc.get("uri") or uri
        if method == "textDocument/didOpen":
            text = doc.get("text") or ""
            version = int(doc.get("version") or 1)
        else:
            changes = params.get("contentChanges") or [{}]
            text = (changes[0] or {}).get("text") or ""
            version = int(doc.get("version") or version + 1)
        if kill_token and kill_token in text:
            os._exit(1)
        if _apply("errors") == "skip":
            continue
        diagnostics = []
        start = 0
        while True:
            idx = text.find("eror", start)
            if idx < 0:
                break
            diagnostics.append({
                "range": {
                    "start": {"line": 0, "character": idx},
                    "end": {"line": 0, "character": idx + 4},
                },
                "message": "spelling",
                "code": "Spellcheck",
            })
            start = idx + 4
        _write({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "version": version, "diagnostics": diagnostics},
        })
        continue
    if method == "textDocument/codeAction":
        if _apply("suggestions") == "skip":
            continue
        diag = ((msg.get("params") or {}).get("context") or {}).get("diagnostics") or [{}]
        rng = (diag[0] or {}).get("range") or {
            "start": {"line": 0, "character": 0},
            "end": {"line": 0, "character": 4},
        }
        _write({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": [{
                "title": "error",
                "kind": "quickfix",
                "edit": {"changes": {uri: [{"range": rng, "newText": "error"}]}},
            }],
        })
        continue
    if req_id is not None:
        _write({"jsonrpc": "2.0", "id": req_id, "result": None})
'''


def _write_fake_harper(path: Path) -> None:
    path.write_text(_FAKE_HARPER.replace("#!PYTHON", f"#!{sys.executable}"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _fake_harper_binary(*_args: object, **_kwargs: object) -> str:
    path = _ACTIVE_BINARY["path"]
    assert path, "fake harper-ls path is not set"
    return path


def _client_pids() -> list[int]:
    pids: list[int] = []
    for client in harper_module.runtime.clients.values():
        proc = client.proc
        if proc is not None:
            pids.append(int(proc.pid))
    return pids


def _assert_fake_clients(binary: Path) -> None:
    expected = str(binary)
    for client in harper_module.runtime.clients.values():
        assert client.binary_path == expected, (
            f"Harper started {client.binary_path!r} instead of the fake {expected!r}"
        )


def _reap_pids(pids: list[int]) -> None:
    for pid in set(pids):
        if not pid_is_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGCONT)
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _expected_errors(sentence: str) -> int:
    return sentence.count("eror")


def _check_result(sentence: str, res: dict[str, Any]) -> None:
    if res.get("gave_up"):
        return
    errors = res.get("errors")
    assert isinstance(errors, list), f"{sentence!r} result has no errors list: {res}"
    assert len(errors) == _expected_errors(sentence), (
        f"{sentence!r} expected {_expected_errors(sentence)} errors, got {errors}"
    )
    for err in errors:
        suggestions = err.get("suggestions") or []
        assert suggestions, f"{sentence!r} error has no suggestion: {err}"
        assert err.get("wrong") == "eror"
        assert "error" in suggestions


def _lint_once(sentence: str, cfg: str, ctx: object) -> tuple[dict[str, Any] | None, float]:
    started = time.monotonic()
    res = harper_module.harper_try_lint(sentence, cfg, bcp47="en-US", ctx=ctx)
    return res, time.monotonic() - started


def _walk(
    sentences: list[str],
    cfg: str,
    ctx: object,
    got: dict[str, dict[str, Any]],
    lint_times: list[float],
    got_lock: threading.Lock,
) -> None:
    for sentence in sentences:
        with got_lock:
            if sentence in got:
                continue
        res, elapsed = _lint_once(sentence, cfg, ctx)
        lint_times.append(elapsed)
        assert elapsed <= _LINT_LIMIT_SEC, f"lint of {sentence!r} took {elapsed:.2f}s"
        if res is None:
            return
        _check_result(sentence, res)
        with got_lock:
            got[sentence] = res


def _wait_ensure_settled() -> None:
    """Wait until a background ensure job is no longer installing a client."""
    deadline = time.monotonic() + 2.0
    quiet_since: float | None = None
    while time.monotonic() < deadline:
        if harper_module.runtime.state is HarperRuntimeState.RESOLVING:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= 0.05:
            return
        time.sleep(0.01)


def _release_runtime() -> None:
    """Close cached clients and wait until a stuck lint worker drops runtime.lock.

    ``shutdown`` returns without clearing ``clients`` when the lint worker still
    holds the lock, so retry once that lock is free. An ensure job that finishes
    after shutdown can install the previous order's harper-ls, so wait for that
    job first and shut down again if a client reappears.
    """
    deadline = time.monotonic() + 2.0
    while True:
        _wait_ensure_settled()
        shutdown_harper_runtime()
        if harper_module.runtime.lock.acquire(timeout=0.05):
            leftover = list(harper_module.runtime.clients.values())
            harper_module.runtime.clients.clear()
            harper_module.runtime.lock.release()
            for client in leftover:
                client.close()
            if (
                not harper_module.runtime.clients
                and harper_module.runtime.state is not HarperRuntimeState.RESOLVING
            ):
                return
        if time.monotonic() >= deadline:
            return
        harper_module.runtime.abort_lint()
        time.sleep(0.02)


def _await_ready(cfg: str, timeout: float = 0.8) -> None:
    deadline = time.monotonic() + timeout
    harper_ensure_ready_async(cfg, "en-US")
    while time.monotonic() < deadline:
        if harper_module.runtime.is_ready():
            return
        harper_ensure_ready_async(cfg, "en-US")
        time.sleep(0.02)


def _fault_steps(rng: random.Random, n: int) -> list[dict[str, str]]:
    # Most steps succeed so 20 orders stay inside the file's time budget.
    # Die, hang, slow, cut, garbage, stop, and fail_start still appear.
    actions = (
        "ok", "ok", "ok", "ok", "ok", "ok", "ok", "ok", "ok", "ok",
        "ok", "ok", "ok", "ok",
        "die", "slow", "cut", "garbage", "hang", "stop", "fail_start",
    )
    steps: list[dict[str, str]] = []
    for _ in range(n):
        action = rng.choice(actions)
        if action == "fail_start":
            when = "start"
        else:
            when = rng.choice(("errors", "suggestions", "any"))
        steps.append({"when": when, "do": action})
    return steps


def run_harper_order(run: OrderRun, tmp_path: Path) -> None:
    rng = random.Random(run.seed)
    order_dir = tmp_path / f"harper-{run.seed}"
    order_dir.mkdir()
    binary = order_dir / "harper-ls"
    _write_fake_harper(binary)
    n_sentences = rng.randint(2, 8)
    sentences = []
    for i in range(n_sentences):
        if rng.random() < 0.6:
            sentences.append(f"Sentence {run.seed}-{i} has an eror.")
        else:
            sentences.append(f"Sentence {run.seed}-{i} is clean.")
    plan = {"steps": _fault_steps(rng, rng.randint(3, 8))}
    plan_path = order_dir / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    os.environ["HARPER_ORDER_PLAN"] = str(plan_path)
    _ACTIVE_BINARY["path"] = str(binary)
    _release_runtime()
    pids: list[int] = []
    got: dict[str, dict[str, Any]] = {}
    lint_times: list[float] = []
    ctx = object()
    two_walks = rng.random() < 0.35
    run.record(f"sentences={sentences} two_walks={two_walks} steps={plan['steps']}")
    try:
        _await_ready(str(order_dir))
        _assert_fake_clients(binary)
        pids.extend(_client_pids())
        deadline = time.monotonic() + _SENTENCE_WAIT_SEC
        walk_errors: list[BaseException] = []
        got_lock = threading.Lock()

        def walker() -> None:
            try:
                while True:
                    with got_lock:
                        pending = [s for s in sentences if s not in got]
                    if not pending:
                        return
                    if time.monotonic() > deadline:
                        raise AssertionError(f"no result within 25s: {pending}")
                    _walk(sentences, str(order_dir), ctx, got, lint_times, got_lock)
                    with got_lock:
                        pending = [s for s in sentences if s not in got]
                    if pending:
                        harper_ensure_ready_async(str(order_dir), "en-US")
                        time.sleep(0.01)
            except BaseException as exc:
                walk_errors.append(exc)

        threads = [threading.Thread(target=walker, name=f"walk-{run.seed}-0")]
        if two_walks:
            threads.append(threading.Thread(target=walker, name=f"walk-{run.seed}-1"))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=_SENTENCE_WAIT_SEC + 5.0)
            assert not thread.is_alive(), f"{thread.name} still running"
        if walk_errors:
            raise walk_errors[0]
        missing = [s for s in sentences if s not in got]
        assert not missing, f"no result within 25s: {missing}"
        _assert_fake_clients(binary)
        pids.extend(_client_pids())
    finally:
        pids.extend(_client_pids())
        _release_runtime()
        os.environ.pop("HARPER_ORDER_PLAN", None)
        live = [pid for pid in set(pids) if pid_is_alive(pid)]
        leftover_clients = list(harper_module.runtime.clients)
        _reap_pids(pids)
        assert not live, f"harper-ls still alive: {live}"
        assert not leftover_clients, f"Harper clients left after shutdown: {leftover_clients}"


def _run_orders(tmp_path: Path, orders: int | tuple[int, ...], *, respect_env: bool) -> None:
    run_orders(
        lambda run: run_harper_order(run, tmp_path),
        orders,
        respect_env=respect_env,
        seed_env=_SEED_ENV,
        orders_env=_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/writer/locale/test_harper_orders.py::test_harper_orders",
    )


def _patch_harper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harper_module, "_LINT_BUDGET_SEC", 1.0)
    monkeypatch.setattr(harper_module, "_DIALOG_LINT_BUDGET_SEC", 1.0)
    monkeypatch.setattr(harper_module, "_INIT_BUDGET_SEC", 1.0)
    monkeypatch.setattr(harper_module, "_HARPER_FAIL_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(harper_module, "_HARPER_CANCEL_JOIN_SEC", 0.2)
    monkeypatch.setattr(harper_module.main, "post", lambda *args, **kwargs: None)
    monkeypatch.setattr(harper_module, "get_harper_binary", _fake_harper_binary)


def test_harper_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_harper(monkeypatch)
    _run_orders(tmp_path, _DEFAULT_ORDERS, respect_env=True)


def _fixed_kill_case(tmp_path: Path, *, wait_sec: float) -> None:
    order_dir = tmp_path / "fixed"
    order_dir.mkdir(exist_ok=True)
    binary = order_dir / "harper-ls"
    _write_fake_harper(binary)
    killer = "This killer sentence has an eror and KILLTOKEN."
    others = ["Clean sentence one.", "Another eror here.", "Clean sentence two."]
    plan_path = order_dir / "plan.json"
    plan_path.write_text(json.dumps({"kill_token": "KILLTOKEN", "steps": []}), encoding="utf-8")
    os.environ["HARPER_ORDER_PLAN"] = str(plan_path)
    _ACTIVE_BINARY["path"] = str(binary)
    _release_runtime()
    ctx = object()
    pids: list[int] = []
    try:
        _await_ready(str(order_dir))
        _assert_fake_clients(binary)
        pids.extend(_client_pids())
        sentences = [others[0], killer, others[1], others[2]]
        got: dict[str, dict[str, Any]] = {}
        deadline = time.monotonic() + wait_sec
        while any(s not in got for s in sentences):
            if time.monotonic() > deadline:
                missing = [s for s in sentences if s not in got]
                raise AssertionError(f"no result within {wait_sec:g}s: {missing}")
            for sentence in sentences:
                if sentence in got:
                    continue
                res, elapsed = _lint_once(sentence, str(order_dir), ctx)
                pids.extend(_client_pids())
                assert elapsed <= _LINT_LIMIT_SEC, f"lint of {sentence!r} took {elapsed:.2f}s"
                if res is None:
                    harper_ensure_ready_async(str(order_dir), "en-US")
                    break
                _check_result(sentence, res)
                got[sentence] = res
        assert got[killer].get("gave_up") is True
        for sentence in others:
            assert sentence in got
            assert not got[sentence].get("gave_up")
    finally:
        pids.extend(_client_pids())
        _release_runtime()
        os.environ.pop("HARPER_ORDER_PLAN", None)
        live = [pid for pid in set(pids) if pid_is_alive(pid)]
        leftover_clients = list(harper_module.runtime.clients)
        _reap_pids(pids)
        assert not live, f"harper-ls still alive: {live}"
        assert not leftover_clients, f"Harper clients left after shutdown: {leftover_clients}"


def test_sentence_that_kills_harper_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_harper(monkeypatch)
    _fixed_kill_case(tmp_path, wait_sec=_SENTENCE_WAIT_SEC)


def test_planted_failed_tries_are_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_harper(monkeypatch)
    with planted(
        harper_module,
        "harper_try_lint",
        "runtime.failed_lints[text] += 1",
        "pass",
    ):
        with pytest.raises(AssertionError, match="no result within"):
            _fixed_kill_case(tmp_path, wait_sec=2.5)
