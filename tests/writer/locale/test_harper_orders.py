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
from pathlib import Path
import random
import stat
import sys
import threading
import time
from typing import Any

import pytest

from plugin.writer.locale.harper import (
    HarperRuntime,
    harper_ensure_ready_async,
    shutdown_harper_runtime,
)
import plugin.writer.locale.harper as harper_module
from tests.harness.order_runs import OrderRun, kill_live_pids, planted, record_started_pids, run_orders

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

def _garbage():
    sys.stdout.buffer.write(b"not-an-lsp-frame\r\n\r\n")
    sys.stdout.buffer.flush()

plan_path = os.environ["HARPER_ORDER_PLAN"]
state_path = plan_path + ".state"
log_path = plan_path + ".log"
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

def _log(kind):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, "text": text}) + "\n")
        fh.flush()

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
    if action not in ("ok", "slow"):
        _log("fault")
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
            _log("killed")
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


def _assert_fake_clients(binary: Path) -> None:
    expected = str(binary)
    for client in harper_module.runtime.clients.values():
        assert client.binary_path == expected, (
            f"Harper started {client.binary_path!r} instead of the fake {expected!r}"
        )


def _expected_errors(sentence: str) -> int:
    return sentence.count("eror")


def _log_rows(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if line:
            rows.append(json.loads(line))
    return rows


def _logged_for(log_path: Path, sentence: str) -> int:
    return sum(1 for row in _log_rows(log_path) if row.get("text") == sentence)


def _check_result(sentence: str, res: dict[str, Any], log_path: Path) -> None:
    if res.get("gave_up"):
        logged = _logged_for(log_path, sentence)
        assert logged >= 3, (
            f"{sentence!r} gave up after {logged} logged faults; production retries 3 times"
        )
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
    got_lock: threading.Lock,
    log_path: Path,
) -> None:
    for sentence in sentences:
        with got_lock:
            if sentence in got:
                continue
        res, elapsed = _lint_once(sentence, cfg, ctx)
        assert elapsed <= _LINT_LIMIT_SEC, f"lint of {sentence!r} took {elapsed:.2f}s"
        if res is None:
            return
        _check_result(sentence, res, log_path)
        with got_lock:
            got[sentence] = res


def _join_harper_threads() -> list[str]:
    """Wait for in-flight ensure and lint workers before shutdown or a new Harper test.

    ``mark_idle()`` can clear RESOLVING while a start job is still running, so
    joining these threads is what stops a late client install after shutdown.
    Returns the names still alive after the wait so the caller can shut the
    runtime down and reap children before asserting the list is empty.
    """
    deadline = time.monotonic() + 5.0
    while True:
        pending = [
            thread
            for thread in threading.enumerate()
            if thread.name in ("harper-ensure-ready", "harper-lint-wait")
        ]
        if not pending:
            return []
        for thread in pending:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            return [thread.name for thread in pending if thread.is_alive()]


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


def _sentence(rng: random.Random, seed: int, index: int) -> str:
    if rng.random() >= 0.6:
        return f"Sentence {seed}-{index} is clean."
    n_err = rng.choice((1, 1, 2, 3))
    return f"Sentence {seed}-{index} has " + " ".join(["eror"] * n_err) + "."


def run_harper_order(run: OrderRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(run.seed)
    order_dir = tmp_path / f"harper-{run.seed}"
    order_dir.mkdir()
    binary = order_dir / "harper-ls"
    _write_fake_harper(binary)
    n_sentences = rng.randint(2, 8)
    sentences = [_sentence(rng, run.seed, i) for i in range(n_sentences)]
    plan = {"steps": _fault_steps(rng, rng.randint(3, 8))}
    plan_path = order_dir / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    log_path = Path(str(plan_path) + ".log")
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("HARPER_ORDER_PLAN", str(plan_path))
    _ACTIVE_BINARY["path"] = str(binary)
    monkeypatch.setattr(harper_module, "runtime", HarperRuntime())
    got: dict[str, dict[str, Any]] = {}
    ctx = object()
    two_walks = rng.random() < 0.35
    run.record(f"sentences={sentences} two_walks={two_walks} steps={plan['steps']}")
    live: list[int] = []
    leftover_clients: list[str] = []
    stuck: list[str] = []
    got_lock = threading.Lock()
    stop_walkers = threading.Event()
    threads: list[threading.Thread] = []
    with record_started_pids() as started:
        try:
            _await_ready(str(order_dir))
            _assert_fake_clients(binary)
            deadline = time.monotonic() + _SENTENCE_WAIT_SEC
            walk_errors: list[BaseException] = []

            def walker() -> None:
                try:
                    while True:
                        if stop_walkers.is_set():
                            return
                        with got_lock:
                            pending = [s for s in sentences if s not in got]
                        if not pending:
                            return
                        if time.monotonic() > deadline:
                            raise AssertionError(f"no result within 25s: {pending}")
                        _walk(sentences, str(order_dir), ctx, got, got_lock, log_path)
                        with got_lock:
                            pending = [s for s in sentences if s not in got]
                        if pending:
                            if stop_walkers.is_set():
                                return
                            harper_ensure_ready_async(str(order_dir), "en-US")
                            time.sleep(0.01)
                except BaseException as exc:
                    walk_errors.append(exc)

            threads.append(threading.Thread(target=walker, name=f"walk-{run.seed}-0"))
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
        finally:
            stop_walkers.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(timeout=3.0)
            stuck = _join_harper_threads()
            shutdown_harper_runtime()
            live = kill_live_pids(started)
            leftover_clients = list(harper_module.runtime.clients)
    assert not live, f"harper-ls still alive: {live}"
    assert not leftover_clients, f"Harper clients left after shutdown: {leftover_clients}"
    assert not stuck, f"Harper threads still running: {stuck}"


def _run_orders(
    tmp_path: Path,
    orders: int | tuple[int, ...],
    *,
    respect_env: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_orders(
        lambda run: run_harper_order(run, tmp_path, monkeypatch),
        orders,
        respect_env=respect_env,
        seed_env=_SEED_ENV,
        orders_env=_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/writer/locale/test_harper_orders.py::test_harper_orders",
    )


def _patch_harper(monkeypatch: pytest.MonkeyPatch) -> None:
    # A leftover ensure or lint worker from an earlier test would pick up the
    # fake get_harper_binary, or its process would be recorded and reported as
    # harper-ls still alive. Join those threads before any patch or recording.
    leftover = _join_harper_threads()
    assert not leftover, (
        f"Harper threads left over from an earlier test: {leftover}"
    )
    monkeypatch.setattr(harper_module, "_LINT_BUDGET_SEC", 1.0)
    monkeypatch.setattr(harper_module, "_DIALOG_LINT_BUDGET_SEC", 1.0)
    monkeypatch.setattr(harper_module, "_INIT_BUDGET_SEC", 1.0)
    # The real 30 s cooldown is longer than the 25 s sentence limit.
    monkeypatch.setattr(harper_module, "_HARPER_FAIL_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(harper_module.main, "post", lambda *args, **kwargs: None)
    monkeypatch.setattr(harper_module, "get_harper_binary", _fake_harper_binary)


@pytest.mark.nightly
def test_harper_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_harper(monkeypatch)
    _run_orders(tmp_path, _DEFAULT_ORDERS, respect_env=True, monkeypatch=monkeypatch)


def _fixed_kill_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, wait_sec: float) -> None:
    order_dir = tmp_path / "fixed"
    order_dir.mkdir(exist_ok=True)
    binary = order_dir / "harper-ls"
    _write_fake_harper(binary)
    killer = "This killer sentence has an eror and KILLTOKEN."
    others = ["Clean sentence one.", "Another eror here.", "Clean sentence two."]
    plan_path = order_dir / "plan.json"
    plan_path.write_text(json.dumps({"kill_token": "KILLTOKEN", "steps": []}), encoding="utf-8")
    log_path = Path(str(plan_path) + ".log")
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("HARPER_ORDER_PLAN", str(plan_path))
    _ACTIVE_BINARY["path"] = str(binary)
    monkeypatch.setattr(harper_module, "runtime", HarperRuntime())
    ctx = object()
    live: list[int] = []
    leftover_clients: list[str] = []
    stuck: list[str] = []
    with record_started_pids() as started:
        try:
            _await_ready(str(order_dir))
            _assert_fake_clients(binary)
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
                    assert elapsed <= _LINT_LIMIT_SEC, f"lint of {sentence!r} took {elapsed:.2f}s"
                    if res is None:
                        harper_ensure_ready_async(str(order_dir), "en-US")
                        break
                    _check_result(sentence, res, log_path)
                    got[sentence] = res
            assert got[killer].get("gave_up") is True
            deaths = sum(1 for row in _log_rows(log_path) if row.get("kind") == "killed")
            assert deaths == 3, f"killer sentence died {deaths} times, expected 3"
            for sentence in others:
                assert sentence in got
                assert not got[sentence].get("gave_up")
        finally:
            stuck = _join_harper_threads()
            shutdown_harper_runtime()
            live = kill_live_pids(started)
            leftover_clients = list(harper_module.runtime.clients)
    assert not live, f"harper-ls still alive: {live}"
    assert not leftover_clients, f"Harper clients left after shutdown: {leftover_clients}"
    assert not stuck, f"Harper threads still running: {stuck}"


def test_sentence_that_kills_harper_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_harper(monkeypatch)
    _fixed_kill_case(tmp_path, monkeypatch, wait_sec=_SENTENCE_WAIT_SEC)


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
            _fixed_kill_case(tmp_path, monkeypatch, wait_sec=2.5)
