# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend LibreOffice, pipes, and window for script-editor thread-order runs.

``editor_host.py``, ``_run_python_monaco``, ``document_scripts.py``,
``queue_executor.py``, and the child's ``editor_main.py`` stay real. The page
is the real ``editor_shell.js`` and ``scripts_manager.js`` in
``tests/harness/editor_page.js``. Pipes, the process, pywebview, settings,
document properties, script runs, and the unsaved-changes question are pretend
and run on :class:`tests.harness.thread_scheduler.Scheduler`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
import concurrent.futures  # noqa: F401  — child load swaps stdlib modules; import before that
import copy
import importlib.util
import io
import json
import logging
import os
import pickle
import random
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

from plugin.framework import queue_executor, vcl_pumping, worker_pool
from plugin.framework.queue_executor import MainThread, Policy, main
from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.scripting import document_scripts, editor_host, python_runner, sample_scripts
from plugin.scripting.editor_host import PersistentEditor
from plugin.scripting.editor_ipc import pack_message, read_message
from plugin.scripting.sample_scripts import SAMPLES_DISPLAY_PREFIX, get_sample_script_templates
from plugin.scripting.venv import venv_sandbox  # noqa: F401  — child load swaps stdlib modules; import before that
from tests.harness.order_runs import OrderRun
from tests.harness.thread_scheduler import Scheduler, patched, random_chooser
from tests.harness.vcl_sim import FakeCallback, FakeContext, FakeVclLoop

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_PAGE_JS = os.path.join(_REPO, "tests", "harness", "editor_page.js")
_EDITOR_MAIN = os.path.join(_REPO, "plugin", "scripting", "venv", "editor_main.py")
_SHELL_JS = os.path.join(_REPO, "plugin", "contrib", "scripting", "assets", "editor", "editor_shell.js")
_MANAGER_JS = os.path.join(_REPO, "plugin", "contrib", "scripting", "assets", "editor", "scripts_manager.js")
_NEW_TEMPLATE = '# A simple script\nresult = "Hello from Python!"\n'
# Short pauses keep dirty, save, and run replies in flight when the next action runs.
_PAUSE_SEC = (0.0, 0.0, 0.04, 0.04, 0.08, 0.2, 0.6, 1.5, 3.0)
_BUSY_SLEEP_SEC = (0.2, 0.6, 1.5)
_RUN_SEC = (0.0, 0.1, 1.0, 5.0)
_ASK_SEC = (0.1, 0.4, 0.8, 1.2, 2.0)
_POLL_SEC = 0.08
_QUIET_SEC = 0.4
_SWITCH_SEC = 0.15
_NO_TYPE_SEC = 0.2
_ACTIONS_PER_ORDER = 12
# Short bursts the planted mistakes need: a keystroke right after Save/Run,
# a keystroke then an open from LibreOffice, and choose-then-type-then-open.
_BURST_PAUSE_SEC = (0.0, 0.02, 0.04)
_PAGE_PROC: subprocess.Popen[str] | None = None
_CHILD_SEQ = 0
_SESSION_WAIT_SEC = 3.0
# Logged exception types that belong to an order and are not a product fault:
# RuntimeError is a send to an editor process that was killed or has exited,
# TimeoutError is the disconnect handler waiting for the LibreOffice loop after
# the order closed it, and AssertionError is one of this harness's own failed
# checks raised inside a LibreOffice callback (it is already in world.failures).
_EXPECTED_LOG_EXC = (RuntimeError, TimeoutError, AssertionError)

EDITOR_SEED_ENV = "WRITERAGENT_EDITOR_SEED"
EDITOR_ORDERS_ENV = "WRITERAGENT_EDITOR_ORDERS"


class _LoggedExceptionHandler(logging.Handler):
    """Record a logged exception whose type is not an expected kill or timeout."""

    def __init__(self, world: EditorWorld) -> None:
        super().__init__(level=logging.ERROR)
        self.world = world

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info is None or record.exc_info[0] is None:
            return
        exc_type = record.exc_info[0]
        if issubclass(exc_type, _EXPECTED_LOG_EXC):
            return
        self.world.logged_errors.append(f"logged {exc_type.__name__}")


class MessagePipe:
    """One direction of the editor pipe: pickle-copied messages, scheduler wait on read."""

    def __init__(self, world: EditorWorld) -> None:
        self.world = world
        self.messages: list[dict[str, Any]] = []
        self._chunks: deque[bytes] = deque()
        self._eof = False
        tf = world.sched.threading_facade(passthrough=True)
        self._cv = tf.Condition(tf.Lock())

    def send_obj(self, message: dict[str, Any]) -> None:
        copied = pickle.loads(pickle.dumps(message, protocol=5))
        self.messages.append(copied)
        frame = pack_message(copied)
        with self._cv:
            if self._eof:
                raise BrokenPipeError("editor pipe closed")
            self._chunks.append(frame)
            self._cv.notify_all()
        time.sleep(0)

    def close(self) -> None:
        with self._cv:
            self._eof = True
            self._cv.notify_all()

    def wait(self, timeout: float) -> bool:
        deadline = self.world.sched.now + max(0.0, timeout)
        with self._cv:
            while not self._chunks and not self._eof:
                remaining = deadline - self.world.sched.now
                if remaining <= 0:
                    return False
                self._cv.wait(remaining)
            return bool(self._chunks)

    def read(self, n: int = -1) -> bytes:
        with self._cv:
            while not self._chunks and not self._eof:
                self._cv.wait()
            if not self._chunks:
                return b""
            chunk = self._chunks[0]
            if n < 0 or n >= len(chunk):
                self._chunks.popleft()
                return chunk
            self._chunks[0] = chunk[n:]
            return chunk[:n]

    def read_message(self) -> dict[str, Any] | None:
        return read_message(self)  # type: ignore[arg-type]


class WriteEnd:
    """Host stdin / child stdout: unpack frames, pickle-copy, forward to the peer pipe."""

    def __init__(self, pipe: MessagePipe) -> None:
        self.pipe = pipe
        self._buf = bytearray()

    def write(self, data: bytes) -> int:
        self._buf.extend(data)
        while len(self._buf) >= 4:
            size = int.from_bytes(self._buf[:4], "big")
            if len(self._buf) < 4 + size:
                break
            payload = bytes(self._buf[4 : 4 + size])
            del self._buf[: 4 + size]
            message = pickle.loads(payload)
            if not isinstance(message, dict):
                raise ValueError("editor message must be a dict")
            self.pipe.send_obj(message)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.pipe.close()

    def fileno(self) -> int:
        raise OSError("no fileno")


class FakeProc:
    """Pretend editor child process that can be killed."""

    def __init__(self, world: EditorWorld, stdin: WriteEnd, stdout: MessagePipe) -> None:
        global _CHILD_SEQ
        _CHILD_SEQ += 1
        self.world = world
        # pid 0 is refused by both kill_process_tree branches (pid <= 1 on POSIX,
        # ``not pid`` on Windows; plugin/framework/managed_subprocess.py:639, :683),
        # which then call proc.kill() instead of looking up a real process group.
        self.pid = 0
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = io.BytesIO()
        self._code: int | None = None
        self.window: FakeWindow | None = None

    def poll(self) -> int | None:
        return self._code

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0 if self._code is None else self._code

    def kill(self) -> None:
        self.kill_now()

    def kill_now(self) -> None:
        if self._code is None:
            self._code = -9
        self.stdin.close()
        self.stdout.close()
        # Destroy this process's window, not whichever window a later spawn published.
        if self.window is not None:
            self.window.destroy()


class FakeWindow:
    """pywebview window stand-in: shown or hidden, with loaded/shown/closing/closed hooks."""

    def __init__(self, world: EditorWorld, gui_done: Any) -> None:
        self.world = world
        self.gui_done = gui_done
        self.title = " "
        self.visible = False
        self.on_top = False
        self._destroyed = False
        self.events = _WindowEvents()

    def show(self) -> None:
        self.visible = True
        if self.world.window is self:
            self.world.page_visible = True

    def hide(self) -> None:
        self.visible = False
        # A killed window can hide after the next spawn has already shown its own.
        if self.world.window is self:
            self.world.page_visible = False

    def restore(self) -> None:
        return None

    def focus(self) -> None:
        return None

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.hide()
        self.events.closed.fire()
        self.gui_done.set()


class _HookList:
    def __init__(self) -> None:
        self._handlers: list[Callable[..., Any]] = []

    def __iadd__(self, handler: Callable[..., Any]) -> _HookList:
        self._handlers.append(handler)
        return self

    def fire(self, *args: Any) -> Any:
        result = None
        for handler in list(self._handlers):
            result = handler(*args)
        return result


class _WindowEvents:
    def __init__(self) -> None:
        self.closing = _HookList()
        self.closed = _HookList()
        self.loaded = _HookList()
        self.shown = _HookList()


class FakeDoc:
    """Document with RuntimeUID, URL, type, and an in-memory script property map."""

    def __init__(self, uid: str, url: str, *, calc: bool) -> None:
        self.RuntimeUID = uid
        self._url = url
        self._calc = calc
        self.scripts: dict[str, str] = {}
        self.scripts_payload = json.dumps({"version": 1, "scripts": {}})
        self.cell_code = "result = 1\n"

    def getURL(self) -> str:
        return self._url

    def isReadonly(self) -> bool:
        return False

    def supportsService(self, name: str) -> bool:
        if self._calc:
            return name == "com.sun.star.sheet.SpreadsheetDocument"
        return name == "com.sun.star.text.TextDocument"

    def getCurrentController(self) -> None:
        return None

    def getPropertyValue(self, name: str) -> Any:
        if name == "RuntimeUID":
            return self.RuntimeUID
        raise AttributeError(name)


class PageClient:
    """One node process that serves every order."""

    def __init__(self) -> None:
        self.proc = _ensure_page_proc()
        self.lock = threading.Lock()

    def cmd(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("editor page process exited")
        reply = json.loads(line)
        return reply


def _ensure_page_proc() -> subprocess.Popen[str]:
    global _PAGE_PROC
    if _PAGE_PROC is not None and _PAGE_PROC.poll() is None:
        return _PAGE_PROC
    _PAGE_PROC = subprocess.Popen(
        ["node", _PAGE_JS],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    return _PAGE_PROC


def _load_editor_main(sched: Scheduler, world: EditorWorld) -> Any:
    name = f"_editor_orders_main_{_CHILD_SEQ}_{id(sched)}"
    world.child_modules.append(name)
    spec = importlib.util.spec_from_file_location(name, _EDITOR_MAIN)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load editor_main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    saved = {key: sys.modules.get(key) for key in ("threading", "time", "queue")}
    sys.modules["threading"] = sched.threading_facade(passthrough=True)
    sys.modules["time"] = sched.time_facade()
    sys.modules["queue"] = sched.queue_facade()
    try:
        spec.loader.exec_module(mod)
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    return mod


class EditorWorld:
    """One seeded order: documents, page, child, host, and the pretend person."""

    def __init__(self, run: OrderRun, sched: Scheduler, *, scenario: str, replacements: dict[str, list[list[str]]] | None = None) -> None:
        self.run = run
        self.sched = sched
        self.scenario = scenario
        self.rng = random.Random(run.seed + 17)
        self.busy = scenario != "idle"
        self.any_order = scenario in ("busy_any", "busy_kill")
        self.kill_windows = scenario == "busy_kill"
        self.replacements = replacements or {"shell": [], "manager": []}
        self.page = PageClient()
        self.vcl = FakeVclLoop(self, before_event=self._busy_sleep, on_error=self._vcl_error)
        self.ctx = FakeContext(self.vcl)
        self.docs = [
            FakeDoc("uid-a", "file:///tmp/editor-a.ods", calc=True),
            FakeDoc("uid-b", "file:///tmp/editor-b.ods", calc=True),
            FakeDoc("uid-c", "file:///tmp/editor-c.odt", calc=False),
        ]
        self.docs[0].scripts = {"one": "doc a one\n"}
        self.docs[1].scripts = {"one": "doc b one\n"}
        self.docs[0].scripts_payload = json.dumps({"version": 1, "scripts": dict(self.docs[0].scripts)})
        self.docs[1].scripts_payload = json.dumps({"version": 1, "scripts": dict(self.docs[1].scripts)})
        # Samples live on disk in production; keep a per-order copy so a Save cannot rewrite the repo.
        self.samples = dict(get_sample_script_templates())
        self.initial_samples = dict(self.samples)
        self.config: dict[str, Any] = {
            "saved_python_scripts": {"alpha": "alpha code\n", "beta": "beta code\n"},
            "last_python_script_name_calc": "alpha",
            "last_python_script_name_writer": "alpha",
            "scripting.python_venv_path": "/fake/venv",
            "scripting.force_internal_script_editor": False,
            "scripting.python_editor": "codemirror",
        }
        self.current_doc = self.docs[0]
        self.child_mod: Any = None
        self.api: Any = None
        self.proc: FakeProc | None = None
        self.window: FakeWindow | None = None
        self.page_visible = False
        self.page_state: dict[str, Any] = {}
        self.shown_pairs: set[tuple[str, str, str]] = set()
        self.typed_since_load = False
        self.loaded_text = ""
        self.discarded = False
        self.deleted = False
        self.closed_window = False
        self.last_open: tuple[str, str] | None = None
        self.last_open_ok = False
        self.cancel_or_save_fail = False
        self.save_asked_session: str | None = None
        self.delete_request: int | None = None
        self.last_open_at = -1.0
        self.focus = "lo"
        self.failures: list[str] = []
        self.ask_names: list[str] = []
        self.checking_ask = False
        self.pending_new_or_delete = False
        self.save_as_from = ""
        self.child_errors: list[str] = []
        self.logged_errors: list[str] = []
        self.child_modules: list[str] = []
        self.alive = True
        self.step = 0
        self.host_to_child: MessagePipe | None = None
        self.child_to_host: MessagePipe | None = None

    def record(self, entry: str) -> None:
        self.run.record(f"t={self.sched.now:.3f} {entry}")

    def fail(self, message: str) -> None:
        self.failures.append(message)
        raise AssertionError(message)

    def _busy_sleep(self) -> None:
        if self.busy and self.rng.random() < 0.30:
            time.sleep(self.rng.choice(_BUSY_SLEEP_SEC))

    def _vcl_error(self, exc: BaseException) -> None:
        # Record without raising: FakeVclLoop re-raises the original callback error.
        self.failures.append(f"LibreOffice callback raised {type(exc).__name__}: {exc}")

    def page_cmd(self, payload: dict[str, Any]) -> dict[str, Any]:
        reply = self.page.cmd(payload)
        self._absorb_page(reply)
        self._drain_page_calls(reply)
        self._check_clean_matches_store()
        return self.page_state

    def _absorb_page(self, reply: dict[str, Any]) -> None:
        if reply.get("errors"):
            self.fail("page error: " + "; ".join(str(e) for e in reply["errors"]))
        prev_session = str(self.page_state.get("session") or "")
        # Check replacements against typing on the buffer that is about to change.
        excused_replace = False
        for item in reply.get("replaced") or []:
            self._check_replace(item)
            if str(item.get("old") or "") and (self.discarded or self.deleted or self.closed_window):
                excused_replace = True
        # Don't save, Delete, and Close only excuse the replace of the buffer they left.
        if excused_replace:
            self.discarded = False
            self.deleted = False
            self.closed_window = False
        self.page_state = reply
        script = str(reply.get("script") or "")
        text = str(reply.get("text") or "")
        session = str(reply.get("session") or "")
        if session and session != prev_session:
            self.typed_since_load = False
            self.loaded_text = text
            self.discarded = False
            self.deleted = False
            self.closed_window = False
        if self.save_as_from and script and script != self.save_as_from:
            focused = editor_host._PERSISTENT_EDITOR.focused()
            host_name = ""
            if focused is not None:
                host_name = str(focused.target.get("script_name") or "")
            if host_name == script:
                self.save_as_from = ""
        doc_uid = ""
        focused = editor_host._PERSISTENT_EDITOR.focused()
        if focused is not None:
            doc_uid = focused.target.get("doc_uid", "")
        if script:
            self.shown_pairs.add((doc_uid, script, text))

    def _drain_page_calls(self, reply: dict[str, Any]) -> None:
        calls = list(reply.get("calls") or [])
        while calls:
            results = self._run_api_calls(calls)
            next_calls: list[dict[str, Any]] = []
            for call, result, error in results:
                payload: dict[str, Any] = {"cmd": "answer", "id": call["id"]}
                if error is not None:
                    # A kill can close the pipe after the poller has already seen a live process.
                    if self.proc is None or self.proc.poll() is not None:
                        return
                    payload["error"] = str(error)
                    self.fail(f"page call {call['name']} failed: {error}")
                else:
                    payload["result"] = result
                answered = self.page.cmd(payload)
                self._absorb_page(answered)
                # The page numbers each Delete; its reply reaches the page in a poll.
                if call["name"] == "delete_script":
                    self.delete_request = call["args"][3]
                elif call["name"] == "poll_messages" and self.delete_request is not None and any(m.get("reply_to") == self.delete_request for m in result):
                    self.delete_request = None
                next_calls.extend(answered.get("calls") or [])
            calls = next_calls

    def _run_api_calls(self, calls: list[dict[str, Any]]) -> list[tuple[dict[str, Any], Any, BaseException | None]]:
        if self.api is None or self.proc is None or self.proc.poll() is not None:
            return [(call, [] if call["name"] == "poll_messages" else None, None) for call in calls]
        if not self.any_order or len(calls) == 1:
            out = []
            for call in calls:
                out.append(self._invoke_api(call))
            return out
        boxes: list[dict[str, Any]] = [{} for _ in calls]
        handles = []
        for idx, call in enumerate(calls):
            def _run(i: int = idx, c: dict[str, Any] = call) -> None:
                boxes[i]["row"] = self._invoke_api(c)

            handles.append(self.sched.spawn(_run, f"api-{call['name']}"))
        for handle in handles:
            handle.join()
        return [box["row"] for box in boxes]

    def _invoke_api(self, call: dict[str, Any]) -> tuple[dict[str, Any], Any, BaseException | None]:
        name = call["name"]
        args = call.get("args") or []
        try:
            method = getattr(self.api, name)
            result = method(*args)
            return call, result, None
        except BaseException as exc:
            # A kill closes the pipe under an in-flight page call; that is not a child bug.
            if self.proc is None or self.proc.poll() is not None:
                return call, None, exc
            self.child_errors.append(f"{name}: {exc}")
            return call, None, exc

    def snapshot_page(self) -> dict[str, Any]:
        reply = self.page.cmd({"cmd": "state"})
        self._absorb_page(reply)
        self._drain_page_calls(reply)
        return self.page_state

    def stored_map(self) -> dict[tuple[str, str], str]:
        stored: dict[tuple[str, str], str] = {}
        for name, code in (self.config.get("saved_python_scripts") or {}).items():
            stored[("", name)] = code
        for doc in self.docs:
            for name, code in doc.scripts.items():
                stored[(doc.RuntimeUID, f"[Doc] {name}")] = code
        for name, code in self.samples.items():
            stored[("", f"{SAMPLES_DISPLAY_PREFIX}{name}")] = code
        return stored

    def _check_replace(self, item: dict[str, Any]) -> None:
        old = str(item.get("old") or "")
        unsaved = bool(item.get("unsaved"))
        if not unsaved:
            return
        # A load can clear the box to "" and then write the new buffer; empty text is not a lost edit.
        if not old:
            return
        if not self.typed_since_load:
            return
        if self.discarded or self.deleted or self.closed_window:
            return
        stored_texts = set(self.stored_map().values())
        stored_texts.update(doc.cell_code for doc in self.docs)
        if old in stored_texts or old == self.loaded_text or old == _NEW_TEMPLATE:
            return
        self.fail(f"window text replaced while unsaved and not stored: {old!r}")

    def check_step(self) -> None:
        if self.page_visible or (self.proc is not None and self.proc.poll() is None):
            self.snapshot_page()
        stored = self.stored_map()
        initial = {
            ("", "alpha"): "alpha code\n",
            ("", "beta"): "beta code\n",
            ("uid-a", "[Doc] one"): "doc a one\n",
            ("uid-b", "[Doc] one"): "doc b one\n",
        }
        for sample_name, sample_code in self.initial_samples.items():
            initial[("", f"{SAMPLES_DISPLAY_PREFIX}{sample_name}")] = sample_code
        for (doc_uid, name), code in stored.items():
            if code == _NEW_TEMPLATE or initial.get((doc_uid, name)) == code:
                continue
            shown = any(pair[1] == name and pair[2] == code for pair in self.shown_pairs if (not doc_uid or pair[0] in ("", doc_uid)))
            if not shown:
                self.fail(f"stored {name!r} with text the window never showed")
        if self.checking_ask and self.ask_names and not self.pending_new_or_delete:
            shown = str(self.page_state.get("script") or "")
            asked = self.ask_names[-1]
            focused = editor_host._PERSISTENT_EDITOR.focused()
            # The list box can lag the load; waShownScript is the name the text belongs to.
            # After Save As the page uses the new name at once, before the host list reply.
            allowed = {shown, "this script", "this editor"}
            if self.save_as_from:
                allowed.add(self.save_as_from)
            if focused is not None and focused.mode == "calc_cell":
                allowed.add(str(focused.target.get("cell_address") or ""))
            if asked and asked not in allowed:
                self.fail(f"unsaved question named {asked!r} while the window showed {shown!r}")
        if self.vcl.errors:
            self.fail(f"LibreOffice saw {self.vcl.errors[0]!r}")
        if self.child_errors:
            self.fail(self.child_errors[0])
        if self.logged_errors:
            self.fail(self.logged_errors[0])
        # A later keystroke can dirty the buffer again; catch a false clean as soon as the window reports it.
        self._check_clean_matches_store()

    def _check_clean_matches_store(self) -> None:
        """When the window says the buffer is clean, the stored script or cell is that text."""
        if not self.page_visible:
            return
        focused = editor_host._PERSISTENT_EDITOR.focused()
        if focused is None or bool(self.page_state.get("dirty")):
            return
        # Host mode changes before the page applies the load; wait until both sides show the same session.
        if str(self.page_state.get("session") or "") != focused.session_id:
            return
        manager = bool((self.page_state.get("visible") or {}).get("manager"))
        if focused.mode == "run_script" and not manager:
            return
        if focused.mode == "calc_cell" and manager:
            return
        text = str(self.page_state.get("text") or "")
        if focused.mode == "run_script":
            # After Delete the page has no name until the list reply; the host target can still name the old script.
            name = str(self.page_state.get("script") or "")
            stored = self.stored_map()
            doc_uid = focused.target.get("doc_uid", "")
            key = (doc_uid, name) if name.startswith("[Doc] ") else ("", name)
            if name and key in stored and stored[key].rstrip() != text.rstrip() and stored.get(("", name), "").rstrip() != text.rstrip():
                self.fail(f"clean window text does not match stored script {name!r}")
        elif focused.mode == "calc_cell":
            doc_uid = focused.target.get("doc_uid", "")
            cell = next((doc.cell_code for doc in self.docs if doc.RuntimeUID == doc_uid), None)
            if cell is not None and cell.rstrip() != text.rstrip():
                self.fail("clean window text does not match the stored cell")

    def check_quiet(self) -> None:
        self.snapshot_page()
        focused = editor_host._PERSISTENT_EDITOR.focused()
        running = editor_host._PERSISTENT_EDITOR.is_running
        page_session = str(self.page_state.get("session") or "")
        page_dirty = bool(self.page_state.get("dirty"))
        if running and focused is not None and self.page_visible:
            if page_session and page_session != focused.session_id:
                self.fail(f"window session {page_session!r} != host {focused.session_id!r}")
            if bool(focused.dirty) != page_dirty:
                self.fail(f"unsaved mismatch window={page_dirty} host={focused.dirty}")
        self._check_clean_matches_store()
        status = str(self.page_state.get("status") or "")
        run_label = str(self.page_state.get("runLabel") or "")
        stop_shown = run_label == "Stop"
        run_live = focused is not None and focused.stop_run is not None
        # Nobody sees a hidden window, and every load sets the button from run_in_flight
        # (editor_shell.js:236, stamped on each load at plugin/scripting/editor_host.py:1349).
        if self.page_visible:
            if self.page_state.get("readOnly"):
                self.fail("window still locked after quiet")
            if stop_shown and not run_live:
                self.fail("Stop button with no run")
            if "Saving" in status:
                self.fail(f"status still {status!r}")
        if focused is not None and focused.pending_load is not None:
            self.fail("waiting load still queued")
        if editor_host._PERSISTENT_EDITOR._save_tokens:
            self.fail("save token still held")
        if (not running or not self.page_visible) and editor_host._PERSISTENT_EDITOR.sessions:
            self.fail("closed or killed window left a session")
        if any(doc.RuntimeUID in python_runner._monaco_run_in_flight for doc in self.docs):
            if not run_live:
                self.fail("document cannot run a script again")
        # A Save answer that left the same session dirty did not store the text,
        # so the queued load was dropped and the window stays on that document.
        failed_save = (
            self.save_asked_session is not None
            and focused is not None
            and focused.session_id == self.save_asked_session
            and bool(focused.dirty)
        )
        if self.last_open_ok and self.page_visible and not self.cancel_or_save_fail and not failed_save and self.last_open is not None:
            kind, ident = self.last_open
            manager = bool((self.page_state.get("visible") or {}).get("manager"))
            shown_uid = "" if focused is None else str(focused.target.get("doc_uid") or "")
            if kind == "scripts" and ((focused is not None and focused.mode != "run_script") or not manager or shown_uid != ident):
                self.fail("window does not show the scripts that were opened last")
            if kind == "cell" and ((focused is not None and focused.mode != "calc_cell") or manager or shown_uid != ident):
                self.fail("window does not show the cell that was opened last")


def _person(world: EditorWorld) -> None:
    time.sleep(0.05)
    world.vcl.call_on_main(lambda: _open_scripts(world, world.docs[0]))
    for _ in range(_ACTIONS_PER_ORDER):
        if not world.alive:
            return
        time.sleep(world.rng.choice(_PAUSE_SEC))
        world.step += 1
        # One kill in 15 steps: 1 in 100 almost never kills inside 12 actions,
        # so the default orders would barely exercise a killed window.
        if world.kill_windows and world.rng.randrange(15) == 0:
            _kill_window(world)
        action = world.rng.randrange(14)
        did: str | None = None
        try:
            did = _do_action(world, action)
        except Exception as exc:
            world.fail(f"person action raised {type(exc).__name__}: {exc}")
        world.check_step()
        _run_burst(world, did)
    _settle(world)
    world.check_quiet()
    if world.proc is not None:
        world.proc.kill_now()
    deadline = world.sched.now + _SESSION_WAIT_SEC
    while editor_host._PERSISTENT_EDITOR.sessions and world.sched.now < deadline:
        time.sleep(0.05)
    if editor_host._PERSISTENT_EDITOR.sessions:
        world.fail("killed window left a session")
    world.alive = False
    world.vcl.close()


def _burst_pause(world: EditorWorld) -> None:
    time.sleep(world.rng.choice(_BURST_PAUSE_SEC))


def _burst_type(world: EditorWorld) -> None:
    if not world.page_visible or world.proc is None or world.proc.poll() is not None:
        return
    state = world.snapshot_page()
    if state.get("readOnly"):
        return
    if world.sched.now - world.last_open_at < _NO_TYPE_SEC:
        return
    text = str(state.get("text") or "") + world.rng.choice(("x", "y", "z", "\n"))
    world.deleted = False
    world.discarded = False
    world.closed_window = False
    world.typed_since_load = True
    world.page_cmd({"cmd": "type", "text": text})
    world.record(f"burst type {text!r}")


def _burst_open(world: EditorWorld) -> None:
    _switch_focus(world, "lo")
    world.vcl.call_on_main(lambda: _open_scripts(world, world.current_doc))
    world.record("burst open")


def _run_burst(world: EditorWorld, did: str | None) -> None:
    if did in ("save", "run"):
        _burst_pause(world)
        _burst_type(world)
        world.check_step()
    elif did == "type":
        _burst_pause(world)
        _burst_open(world)
        world.check_step()
    elif did == "choose":
        _burst_pause(world)
        _burst_type(world)
        world.check_step()
        _burst_pause(world)
        _burst_open(world)
        world.check_step()


def _switch_focus(world: EditorWorld, target: str) -> None:
    if world.focus != target:
        time.sleep(_SWITCH_SEC)
        world.focus = target


def _do_action(world: EditorWorld, action: int) -> str | None:
    if action <= 8:
        # A hidden or killed window is reopened from LibreOffice, so the person
        # takes the window-switch time before that open.
        if not world.page_visible or world.proc is None or world.proc.poll() is not None:
            _switch_focus(world, "lo")
            world.vcl.call_on_main(lambda: _open_scripts(world, world.current_doc))
            return None
        _switch_focus(world, "editor")
        state = world.snapshot_page()
        visible = state.get("visible") or {}
        manager = bool(visible.get("manager"))
        if action == 0:
            if world.sched.now - world.last_open_at < _NO_TYPE_SEC:
                return None
            if state.get("readOnly"):
                return None
            text = str(state.get("text") or "") + world.rng.choice(("x", "y", "z", "\n"))
            world.deleted = False
            world.discarded = False
            world.closed_window = False
            world.typed_since_load = True
            world.page_cmd({"cmd": "type", "text": text})
            world.record(f"type {text!r}")
            return "type"
        if action == 1:
            world.page_cmd({"cmd": "click", "id": "btn-save"})
            world.record("save")
            return "save"
        if action == 2:
            if not visible.get("run"):
                return None
            world.page_cmd({"cmd": "click", "id": "btn-run"})
            world.record("run")
            return "run"
        if action == 3:
            # Same click as action 2: the doubled weight on Run/Stop is on purpose.
            if not visible.get("run"):
                return None
            world.page_cmd({"cmd": "click", "id": "btn-run"})
            world.record("stop-or-run")
            return "run"
        if action == 4:
            if not manager:
                return None
            names = list(state.get("list") or [])
            if not names:
                return None
            current = str(state.get("script") or "")
            if world.rng.random() < 1 / 3 and current in names:
                idx = names.index(current)
                name = names[idx - 1]
            else:
                name = world.rng.choice(names)
            world.page_cmd({"cmd": "choose", "name": name})
            world.record(f"choose {name}")
            return "choose"
        if action == 5:
            if not manager:
                return None
            world.page_cmd({"cmd": "click", "id": "btn-new-script"})
            state = world.snapshot_page()
            if (state.get("visible") or {}).get("modal"):
                name = f"n{world.rng.randrange(1000)}"
                world.pending_new_or_delete = True
                world.page_cmd({"cmd": "modal", "name": name, "attach": world.rng.random() < 0.5})
                world.record(f"new {name}")
            return None
        if action == 6:
            if not manager:
                return None
            world.page_cmd({"cmd": "click", "id": "btn-save-as"})
            state = world.snapshot_page()
            if (state.get("visible") or {}).get("modal"):
                name = f"s{world.rng.randrange(1000)}"
                world.save_as_from = str(state.get("script") or "")
                world.page_cmd({"cmd": "modal", "name": name, "attach": world.rng.random() < 0.5})
                world.record(f"save as {name}")
            return None
        if action == 7:
            if not manager:
                return None
            session = str(state.get("session") or "")
            world.delete_request = None
            world.pending_new_or_delete = True
            world.deleted = True
            world.page_cmd({"cmd": "click", "id": "btn-delete-script"})
            world.record("delete")
            # Built-in helpers and an empty picker send no delete.
            if world.delete_request is None:
                world.pending_new_or_delete = False
                world.deleted = False
                return None
            # Wait until the page has the reply, or a load has ended the session
            # the delete was sent for (LibreOffice drops that delete).
            deadline = world.sched.now + 12.0
            while world.delete_request is not None:
                if world.sched.now >= deadline:
                    world.fail("delete reply never came")
                time.sleep(0.05)
                if str(world.snapshot_page().get("session") or "") != session:
                    break
            else:
                # The reply has replaced the buffer, so Delete excuses nothing later.
                world.deleted = False
            world.delete_request = None
            world.pending_new_or_delete = False
            return None
        world.closed_window = True
        world.page_cmd({"cmd": "click", "id": "btn-cancel"})
        world.record("close")
        return None
    _switch_focus(world, "lo")
    if action <= 11:
        doc = world.docs[action - 9]
        world.vcl.call_on_main(lambda d=doc: _open_scripts(world, d))
    else:
        doc = world.docs[action - 12]
        world.vcl.call_on_main(lambda d=doc: _open_cell(world, d))
    return None


def _open_scripts(world: EditorWorld, doc: FakeDoc) -> None:
    world.current_doc = doc
    world.last_open = ("scripts", doc.RuntimeUID)
    world.cancel_or_save_fail = False
    world.save_asked_session = None
    try:
        ok = python_runner._run_python_monaco(
            world.ctx,
            doc,
            initial_code="",
            selected_script_name="",
            exe="/fake/python",
        )
        world.last_open_ok = bool(ok)
        world.last_open_at = world.sched.now
        world.record(f"open scripts {doc.RuntimeUID} ok={ok}")
    except Exception as exc:
        world.last_open_ok = False
        world.cancel_or_save_fail = True
        world.record(f"open scripts failed {exc}")
        raise


def _open_cell(world: EditorWorld, doc: FakeDoc) -> None:
    world.current_doc = doc
    world.last_open = ("cell", doc.RuntimeUID)
    world.cancel_or_save_fail = False
    world.save_asked_session = None

    def on_save(code: str, _plain: bool, data_binding: str | None = None, _action: str = "cell_save", **_kwargs: Any) -> dict[str, Any]:
        del data_binding
        doc.cell_code = code
        return {"type": "saved", "ok": True, "status_ok_text": "Saved."}

    load_msg = {
        "type": "load",
        "mode": "calc_cell",
        "language": "python",
        "code": doc.cell_code,
        "title": "Python cell editor",
        "save_label": "Save",
        "show_plain_text": True,
        "show_data_binding": True,
        "cell_address": "A1",
        "doc_url": doc.getURL(),
        "doc_uid": doc.RuntimeUID,
        "resource": "A1",
    }
    ok = editor_host.launch_monaco_editor(world.ctx, exe="/fake/python", load_message=load_msg, on_save=on_save)
    world.last_open_ok = bool(ok)
    world.last_open_at = world.sched.now
    world.record(f"open cell {doc.RuntimeUID} ok={ok}")


def _settle(world: EditorWorld) -> None:
    """Wait until runs, saves, and LibreOffice callbacks have been idle for 0.4 s."""
    deadline = world.sched.now + 12.0
    quiet_since: float | None = None
    while world.sched.now < deadline:
        focused = editor_host._PERSISTENT_EDITOR.focused()
        busy = bool(world.vcl.callbacks or world.vcl.clicks)
        if focused is not None and (focused.stop_run is not None or focused.pending_load is not None):
            busy = True
        if editor_host._PERSISTENT_EDITOR._save_tokens:
            busy = True
        if any(doc.RuntimeUID in python_runner._monaco_run_in_flight for doc in world.docs):
            busy = True
        if world.proc is not None and world.proc.poll() is None:
            state = world.snapshot_page()
            status = str(state.get("status") or "")
            run_label = str(state.get("runLabel") or "")
            if "Saving" in status or run_label == "Stop":
                busy = True
            if not world.page_visible and editor_host._PERSISTENT_EDITOR.sessions:
                busy = True
            page_session = str(state.get("session") or "")
            if focused is not None and page_session and page_session != focused.session_id:
                busy = True
            if focused is not None and world.page_visible and bool(focused.dirty) != bool(state.get("dirty")):
                busy = True
            manager = bool((state.get("visible") or {}).get("manager"))
            if focused is not None and focused.mode == "run_script" and world.page_visible and not manager:
                busy = True
            if focused is not None and focused.mode == "calc_cell" and world.page_visible and manager:
                busy = True
        elif editor_host._PERSISTENT_EDITOR.sessions:
            busy = True
        if busy:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = world.sched.now
        elif world.sched.now - quiet_since >= _QUIET_SEC:
            return
        time.sleep(0.05)


def _kill_window(world: EditorWorld) -> None:
    if world.proc is not None and world.proc.poll() is None:
        world.record("kill window")
        world.closed_window = True
        world.proc.kill_now()


def _page_poller(world: EditorWorld) -> None:
    while world.alive:
        time.sleep(_POLL_SEC)
        if not world.alive:
            return
        if world.proc is None or world.proc.poll() is not None:
            continue
        try:
            world.page_cmd({"cmd": "poll"})
        except AssertionError:
            raise
        except Exception as exc:
            if world.alive:
                world.fail(f"poll failed: {exc}")
            return


def _ask_unsaved(world: EditorWorld, label: str) -> str:
    world.ask_names.append(label)
    world.snapshot_page()
    world.checking_ask = True
    try:
        world.check_step()
    finally:
        world.checking_ask = False
    # The question stays up while LibreOffice keeps running callbacks.
    delay = world.rng.choice(_ASK_SEC)
    end = world.sched.now + delay
    while world.sched.now < end:
        world.vcl.pump_to_idle()
        time.sleep(min(0.05, max(0.0, end - world.sched.now)))
    choice = world.rng.choice(("save", "discard", "cancel"))
    if choice == "discard":
        world.discarded = True
    if choice == "cancel":
        world.cancel_or_save_fail = True
    if choice == "save":
        focused = editor_host._PERSISTENT_EDITOR.focused()
        world.save_asked_session = None if focused is None else focused.session_id
    world.record(f"ask {label!r} -> {choice}")
    return choice


def _fake_run(world: EditorWorld, ctx: Any, doc: Any, code: str, *, on_complete: Callable[[dict[str, Any]], None], data_range: str | None = None, cancel: SendCancellation | None = None) -> None:
    del ctx, doc, code, data_range

    def worker() -> None:
        duration = world.rng.choice(_RUN_SEC)
        end = world.sched.now + duration
        while world.sched.now < end:
            if cancel is not None and is_cancelled(cancel):
                main.post(on_complete, {"ok": False, "message": "Stopped.", "status": "cancelled"})
                return
            time.sleep(min(0.05, max(0.0, end - world.sched.now)))
        if world.rng.random() < 0.15:
            main.post(on_complete, {"ok": False, "message": "run failed", "traceback": "Traceback: boom"})
            return
        main.post(on_complete, {"ok": True, "status_ok_text": "Script executed successfully."})

    worker_pool.run_in_background(worker, name="native-run-python-script", dedicated=True)


@contextmanager
def world_cm(seed: int, run: OrderRun, *, scenario: str, replacements: dict[str, list[list[str]]] | None = None) -> Generator[EditorWorld, None, None]:
    if shutil.which("node") is None:
        raise RuntimeError("node not installed")
    choose = random_chooser(seed)
    line_files: tuple[str, ...] = ()
    line_share = 0.0
    early_jump = 0.0
    if scenario == "busy_kill":
        line_files = (
            os.path.realpath(editor_host.__file__),
            os.path.realpath(python_runner.__file__),
            os.path.realpath(_EDITOR_MAIN),
        )
        line_share = 0.02
        early_jump = 0.02
    orig_policy = MainThread._policy
    orig_designated = MainThread.designated
    orig_poke = MainThread.poke
    orig_main_dict = dict(main.__dict__)
    orig_vcl_lock = vcl_pumping._vcl_pump_lock
    orig_sec_lock = vcl_pumping._secondary_idle_lock
    orig_editor = editor_host._PERSISTENT_EDITOR
    patches: list[Any] = []
    created: EditorWorld | None = None
    handler: _LoggedExceptionHandler | None = None
    try:
        with Scheduler(choose, max_steps=80_000, max_virtual_sec=600.0, line_files=line_files, line_share=line_share, line_seed=seed, early_jump=early_jump) as sched:
            run.scheduler = sched
            world = EditorWorld(run, sched, scenario=scenario, replacements=replacements)
            created = world
            handler = _LoggedExceptionHandler(world)
            logging.getLogger().addHandler(handler)
            run.record(f"config: scenario={scenario}")

            def spawn_editor_process(exe: str) -> FakeProc:
                del exe
                gui_done = sched.threading_facade(passthrough=True).Event()
                host_to_child = MessagePipe(world)
                child_to_host = MessagePipe(world)
                stdin = WriteEnd(host_to_child)
                proc = FakeProc(world, stdin, child_to_host)
                child = _load_editor_main(sched, world)
                child._ipc_stream = WriteEnd(child_to_host)
                api = child.EditorApi()
                window = FakeWindow(world, gui_done)
                proc.window = window
                child.session.window = window
                child._bind_window_events(window)
                # Publish only after the new child is wired. Loading the child can
                # yield, and a page poll that sees a live proc would otherwise call
                # the killed child's api on a closed pipe.
                world.host_to_child = host_to_child
                world.child_to_host = child_to_host
                world.proc = proc
                world.child_mod = child
                world.api = api
                world.window = window

                def child_main() -> None:
                    # passthrough Thread is a real OS thread; the pipe reader must
                    # stay on the scheduler so MessagePipe waits can yield.
                    sched.spawn(lambda: child._pipe_reader_loop(host_to_child), "editor-stdin-reader")
                    window.events.loaded.fire()
                    window.events.shown.fire()
                    if not child.session.claim_gui_loop():
                        return
                    gui_done.wait()
                    child._send_closed_once()

                sched.spawn(child_main, "editor-child")
                return proc

            orig_get = document_scripts.config.get_config

            def get_config(key: str) -> Any:
                if key in world.config:
                    return copy.deepcopy(world.config[key])
                return orig_get(key)

            def save_config(patch: dict[str, Any], *, event_key: str | None = None) -> None:
                del event_key
                for key, value in patch.items():
                    world.config[key] = copy.deepcopy(value)

            def get_document_property(model: Any, name: str, default: Any = None) -> Any:
                if name != document_scripts.DOCUMENT_SCRIPTS_UDPROP:
                    return default
                return getattr(model, "scripts_payload", None)

            def set_document_property(model: Any, name: str, value: Any) -> bool:
                if name != document_scripts.DOCUMENT_SCRIPTS_UDPROP:
                    return False
                parsed = json.loads(str(value))
                scripts = parsed.get("scripts") if isinstance(parsed, dict) else {}
                model.scripts = dict(scripts or {})
                model.scripts_payload = str(value)
                world.check_step()
                return True

            orig_save_user = document_scripts.save_user_script
            orig_save_sample = document_scripts.save_sample_script

            def save_user_script(name: str, code: str) -> Any:
                result = orig_save_user(name, code)
                world.check_step()
                return result

            def sample_templates() -> dict[str, str]:
                return dict(world.samples)

            def save_sample_script(name: str, code: str) -> Any:
                if name not in world.samples:
                    return orig_save_sample(name, code)
                world.samples[name] = code
                world.check_step()
                return None

            patches = [
                patch.object(editor_host, "spawn_editor_process", spawn_editor_process),
                patch.object(editor_host, "monaco_editor_available", lambda: ("/fake/python", True)),
                patch.object(editor_host, "resolve_editor_python", lambda: ("/fake/python", "")),
                patch.object(editor_host, "kill_process_tree", lambda proc: proc.kill_now() if hasattr(proc, "kill_now") else None),
                patch.object(editor_host, "warm_venv_worker", lambda: None),
                patch.object(editor_host, "get_monaco_theme_info", lambda **kwargs: {"monaco": "vs", "is_dark": False, "bg": 0}),
                patch.object(editor_host, "confirm_unsaved_monaco_edit", lambda ctx, label: _ask_unsaved(world, label)),
                patch.object(editor_host, "msgbox_with_report", lambda *a, **k: None),
                patch.object(editor_host, "_poll_readable", lambda stream, timeout: stream.wait(timeout) if hasattr(stream, "wait") else True),
                patch.object(PersistentEditor, "_read_editor_message", lambda self, proc, stdout: stdout.read_message() if hasattr(stdout, "read_message") else None),
                patch.object(python_runner, "monaco_editor_available", lambda: ("/fake/python", True)),
                patch.object(python_runner, "start_native_script_run", lambda ctx, doc, code, **kwargs: _fake_run(world, ctx, doc, code, **kwargs)),
                patch.object(python_runner, "msgbox_with_report", lambda *a, **k: None),
                patch.object(document_scripts.config, "get_config", get_config),
                patch.object(document_scripts.config, "save", save_config),
                patch.object(document_scripts, "get_document_property", get_document_property),
                patch.object(document_scripts, "set_document_property", set_document_property),
                patch.object(document_scripts, "save_user_script", save_user_script),
                patch.object(document_scripts, "save_sample_script", save_sample_script),
                patch.object(document_scripts, "get_sample_script_templates", sample_templates),
                patch.object(sample_scripts, "get_sample_script_templates", sample_templates),
                patch.object(queue_executor, "make_xcallback", FakeCallback),
            ]
            patch_modules = (editor_host, python_runner, document_scripts, sample_scripts, queue_executor, vcl_pumping, worker_pool, sys.modules[__name__])
            with patched(sched, patch_modules, passthrough_threading=True, patch_queue=True):
                tf = sched.threading_facade(passthrough=True)
                vcl_pumping._vcl_pump_lock = tf.Lock()
                vcl_pumping._secondary_idle_lock = tf.Lock()
                vcl_pumping._vcl_pump_depth = 0
                vcl_pumping._secondary_idle_in_flight = False
                main.__init__(None)
                MainThread.install(Policy.production, designated=None, poke=None)
                for item in patches:
                    item.start()
                try:
                    python_runner._monaco_run_in_flight.clear()
                    editor_host._PERSISTENT_EDITOR = PersistentEditor()
                    editor_host.reset_webview_probe_state_for_tests()
                    main.set_context(world.ctx)

                    def driver() -> None:
                        world.page_cmd({"cmd": "reset", "replacements": world.replacements})
                        vcl_handle = sched.spawn(world.vcl.pump, "vcl")
                        poll_handle = sched.spawn(lambda: _page_poller(world), "page-poll")
                        person_handle = sched.spawn(lambda: _person(world), "person")
                        person_handle.join()
                        world.alive = False
                        world.vcl.close()
                        vcl_handle.join()
                        poll_handle.join(timeout=1.0)

                    sched.spawn(driver, "driver")
                    try:
                        sched.run()
                    except Exception:
                        if world.failures:
                            raise AssertionError(world.failures[0])
                        raise
                    yield world
                finally:
                    # Stop the pretend process while kill_process_tree is still patched,
                    # so teardown cannot look up FakeProc's pid on the real OS.
                    try:
                        editor_host.terminate_persistent_editor()
                    except Exception:
                        pass
                    for item in reversed(patches):
                        item.stop()
                    python_runner._monaco_run_in_flight.clear()
    finally:
        if handler is not None:
            logging.getLogger().removeHandler(handler)
        if created is not None:
            for name in created.child_modules:
                sys.modules.pop(name, None)
        editor_host._PERSISTENT_EDITOR = orig_editor
        main.__dict__.clear()
        main.__dict__.update(orig_main_dict)
        MainThread.install(orig_policy, designated=orig_designated, poke=orig_poke)
        vcl_pumping._vcl_pump_lock = orig_vcl_lock
        vcl_pumping._secondary_idle_lock = orig_sec_lock


def run_editor_order(run: OrderRun, scenario: str, *, replacements: dict[str, list[list[str]]] | None = None) -> list[tuple[float, str, str]]:
    """Run one editor order for *run.seed* and return the scheduler trace."""
    with world_cm(run.seed, run, scenario=scenario, replacements=replacements) as world:
        if world.failures:
            raise AssertionError(world.failures[0])
        if world.logged_errors:
            raise AssertionError(world.logged_errors[0])
        return list(world.sched.trace)
