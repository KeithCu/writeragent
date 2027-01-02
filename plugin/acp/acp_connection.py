# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Generic Agent Communication Protocol (ACP) adapter over stdio JSON-RPC.

Supports initial handshakes, prompt sessions, and streaming notifications
acting as an ACP client connected to a supporting agent binary backend.
"""

from __future__ import annotations

from plugin.framework.thread_guard import background
import json
import logging
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plugin.framework.client.stream_normalizer import SurrogateJoiner, has_surrogate_escape
from plugin.framework.errors import NetworkError, ToolExecutionError
from plugin.framework.worker_pool import BackgroundHandle, StderrTail, run_in_background
from plugin.framework.managed_subprocess import ManagedSubprocess, kill_process_tree

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


class ACPTimeoutError(ToolExecutionError):
    """An ACP request got no accepted stdout for its whole idle budget."""


_JSONRPC_VERSION = "2.0"
_STDOUT_LINE_MAX = 1024 * 1024
# A child of a dead agent can hold stdout open, so EOF never comes.
# After this much silence the rest of the process tree is killed.
_DEAD_CHILD_SILENCE_SEC = 2.0
# Not a JSON-RPC id. None is a valid id, so rejection cannot use None.
_BAD_ID = object()


def _canonical_id(value: Any) -> Any:
    """Pending-map key for a JSON-RPC id, or ``_BAD_ID``.

    Applied only to responses (no ``method``). ``bool`` subclasses ``int``,
    and ``True`` hashes equal to ``1``, so a JSON ``true`` id would complete
    the in-flight integer request. A whole-number float hashes the same way:
    JSON ``1.0`` must become ``1``. ``1.5`` would be a float key we never
    send. NaN and infinities fail ``is_integer()`` and take the same reject.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return _BAD_ID


@dataclass
class _Pending:
    """One in-flight JSON-RPC request."""

    event: threading.Event
    response: Any = None


@dataclass
class _QueuedWrite:
    """One stdin line. ``fail_req_id`` is set for ``send_request``."""

    proc: subprocess.Popen[bytes]
    data: bytes
    fail_req_id: int | None = None


@dataclass
class _QueuedStop:
    """Close stdin and kill this process. Carries the ``stop()`` snapshot."""

    proc: subprocess.Popen[bytes]


def cancelled_permission() -> dict[str, Any]:
    """Return the ACP ``cancelled`` permission-request outcome payload."""
    return {"outcome": {"outcome": "cancelled"}}


def _accept_message(line: str) -> dict[str, Any] | None:
    """Return a JSON-RPC object, or None for stray stdout.

    A line that is valid JSON but not an object (a number, boolean, string or list) is ignored,
    so stray stdout does not stop the reader or hang a prompt. A response whose id is not a
    JSON-RPC id type is ignored the same way. Strict ``json.loads`` is used because
    ``safe_json_loads`` would repair a log line into an object.
    A log prefix may itself contain ``{``. After a failed load the scan advances to the next
    ``{`` in the remaining text. A line that already starts with ``{`` is not retried, so a
    truncated object is not cut down to a nested object.
    """
    payload = line.lstrip()
    # Prefix retries walk later '{' characters. A line that already starts
    # with '{' is JSON or broken JSON, so a nested object is not the message.
    scan_prefix = not payload.startswith("{")
    msg: Any = None
    parsed = False
    while True:
        try:
            msg = json.loads(payload)
            parsed = True
            break
        except (ValueError, RecursionError):
            if not scan_prefix:
                break
            search_from = 1 if payload.startswith("{") else 0
            idx = payload.find("{", search_from)
            if idx < 0:
                break
            payload = payload[idx:]
    if not parsed:
        log.debug("Non-JSON output: %s", payload[:200])
        return None
    if not isinstance(msg, dict):
        log.debug("Non-object JSON output: %s", payload[:200])
        return None
    # Canonicalize only response ids (no method); agent requests keep their original id.
    if "id" in msg and "method" not in msg:
        canonical = _canonical_id(msg["id"])
        if canonical is _BAD_ID:
            log.debug("Non-JSON-RPC id output: %s", payload[:200])
            return None
        msg["id"] = canonical
    return msg


def _kill_acp_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill ``proc`` and its descendants.

    ``terminate()`` and ``kill()`` signal only the direct child. A wrapper
    (node, npx, a shell script) can exit and leave a grandchild holding
    stdout, so ``readline`` never sees EOF. ``BufferedReader.close()`` does
    not unblock that read: it waits on the same lock ``readline`` holds.
    """
    try:
        kill_process_tree(proc)
    except Exception:
        log.debug("ACP process tree kill failed", exc_info=True)
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            log.debug("ACP process kill failed", exc_info=True)


class ACPConnection:
    """Manages a JSON-RPC stdio connection to an ACP subprocess."""

    _cmd_line: list[str]
    _env: dict[str, str] | None
    _cwd: str | None
    _lock: threading.Lock
    _request_id: int
    _running: bool
    _closed: bool
    _notify_callback: Any
    _write_queue: queue.Queue[Any]
    _writer_thread: BackgroundHandle | None
    _inbound_cv: threading.Condition
    _last_inbound_at: float
    _managed: ManagedSubprocess | None
    waiting_for_user: Callable[[], bool]

    def __init__(self, cmd_line: list[str], env: dict[str, str] | None = None, cwd: str | None = None) -> None:
        self._cmd_line = cmd_line
        self._env = env
        self._cwd = cwd
        self._proc: subprocess.Popen[bytes] | None = None
        self._managed = None
        self._lock = threading.Lock()
        self._request_id = 0
        self._pending: dict[Any, _Pending] = {}
        self._stderr_drain: StderrTail | None = None
        self._running = False
        # Set when the writer runs a stop item. A later enqueue must not
        # start another writer: the previous one has exited, and stdin is closed.
        self._closed = False
        self._notify_callback = None
        self._write_queue = queue.Queue()
        self._writer_thread = None
        self._inbound_cv = threading.Condition()
        self._last_inbound_at = time.monotonic()
        # True while an approval card is open. The agent is silent because the
        # user has not answered yet, so that silence does not end the request.
        self.waiting_for_user = lambda: False

    def _notify_idle(self, at: float | None = None) -> None:
        with self._inbound_cv:
            if at is not None:
                self._last_inbound_at = at
            self._inbound_cv.notify_all()

    def start(self) -> None:
        """Spawn the ACP subprocess."""
        log.info("Spawning: %s", " ".join(self._cmd_line))

        from plugin.scripting.sandbox import wrap_command_for_sandbox

        self._managed = ManagedSubprocess(
            self._cmd_line,
            env=self._env,
            cwd=self._cwd,
            command_wrapper=wrap_command_for_sandbox,
        )
        self._managed.start()
        self._proc = self._managed.popen
        self._stderr_drain = self._managed.stderr_tail
        self._running = True
        # One thread owns stdin for the life of the child. Request writes,
        # notifications, and the kill all go through it.
        self._ensure_writer()
        run_in_background(self._reader_loop, name="acp-reader", dedicated=True)

    def _wake_pending(self, message: str) -> None:
        """Fail in-flight ``send_request`` calls that have no response yet.

        ``_running`` is cleared under the same lock that registers a waiter,
        so a request that arrives after this sweep fails immediately instead
        of waiting out its timeout. A response already stored is kept.
        """
        with self._lock:
            self._running = False
        self._fail(message, only_unanswered=False)

    def _complete_null_id(self, msg: dict[str, Any]) -> None:
        """Deliver a JSON-RPC error whose id is null.

        A parse error cannot echo the request id, so the id is null. Such an
        error fails the in-flight waiters; it is not sent down the notification path.
        """
        error = msg.get("error")
        if error is None:
            log.debug("ACP response with null id and no error")
            return
        text = error.get("message", str(error)) if isinstance(error, dict) else str(error)
        waiting = self._fail(text, only_unanswered=True)
        if not waiting:
            log.debug("ACP null-id error with no waiter: %s", text)
            return
        if waiting > 1:
            log.warning("ACP null-id error applied to %s in-flight requests", waiting)

    def _fail(self, message: str, *req_ids: int, only_unanswered: bool = False) -> int:
        """Store ``message`` on matching waiters. Takes ``_lock``."""
        with self._lock:
            failed = 0
            if req_ids:
                for req_id in req_ids:
                    entry = self._pending.get(req_id)
                    if entry is not None and entry.response is None:
                        entry.response = {"error": {"message": message}}
                        entry.event.set()
                        failed += 1
            else:
                for entry in self._pending.values():
                    if entry.response is None:
                        entry.response = {"error": {"message": message}}
                        entry.event.set()
                        failed += 1
                    elif not only_unanswered:
                        entry.event.set()
                        failed += 1
            self._notify_idle()
            return failed

    def stop(self) -> None:
        """Terminate the subprocess and unblock in-flight ``send_request`` calls.

        stop() wakes every pending send_request with a cancellation error before terminating the child.
        """
        self._wake_pending("ACP process stopped")
        with self._lock:
            proc = self._proc
            # Claim it so a concurrent shutdown does not terminate twice.
            self._proc = None
            # Leave _stderr_drain intact for the reader finally block and stderr_text().
        if proc is None:
            return

        # Stdin writes and stdin.close() on the calling thread freeze the UI
        # when the pipe buffer is full. One writer thread owns the pipe.
        # Queued lines, including session/cancel, run before this stop item
        # closes stdin and kills the tree. The bytes are written if the pipe
        # accepts them. This does not wait for the agent to read them.
        self._enqueue(_QueuedStop(proc))

        def _watchdog_terminate() -> None:
            # Kill only when wait times out (writer blocked in a full-pipe write).
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                # _kill_acp_tree logs a failed tree kill and falls back to proc.kill itself, so no retry is needed here.
                _kill_acp_tree(proc)
            except OSError:
                # TimeoutExpired is handled above and is not an OSError.
                # Any other wait() failure is OSError.
                log.debug("ACP stop watchdog wait failed", exc_info=True)

        run_in_background(_watchdog_terminate, name="acp-stop-watchdog", dedicated=True)

    def _ensure_writer(self) -> None:
        """Start the stdin thread once. Tests that skip ``start()`` enqueue first."""
        with self._lock:
            self._start_writer_unlocked()

    def _start_writer_unlocked(self) -> None:
        """Start the stdin thread. Caller holds ``_lock``."""
        if self._closed or self._writer_thread is not None:
            return
        self._writer_thread = run_in_background(self._writer_drain_loop, name="acp-writer", dedicated=True)

    def _enqueue(self, item: _QueuedWrite | _QueuedStop) -> None:
        """Queue one stdin item. A closed connection fails a request write.

        The closed check, writer start, and put share _lock so stopped writers don't restart.
        """
        fail_id: int | None = None
        with self._lock:
            if self._closed:
                if isinstance(item, _QueuedWrite):
                    fail_id = item.fail_req_id
            else:
                self._start_writer_unlocked()
                self._write_queue.put(item)
        if fail_id is not None:
            self._fail("Failed to write to ACP: connection closed", fail_id)

    def _fail_writes_behind_stop(self) -> None:
        """Fail request writes queued after the stop item. The writer has set ``_closed``."""
        closed_msg = "Failed to write to ACP: connection closed"
        while True:
            try:
                leftover = self._write_queue.get_nowait()
            except queue.Empty:
                return
            if isinstance(leftover, _QueuedWrite) and leftover.fail_req_id is not None:
                self._fail(closed_msg, leftover.fail_req_id)

    @background
    def _writer_drain_loop(self) -> None:
        try:
            while True:
                item = self._write_queue.get()
                if isinstance(item, _QueuedStop):
                    # Set before close/kill so a racing enqueue cannot start
                    # a second writer onto a pipe this thread is about to close.
                    with self._lock:
                        self._closed = True
                    self._fail_writes_behind_stop()
                    proc = item.proc
                    try:
                        if proc.stdin:
                            proc.stdin.close()
                    except (OSError, ValueError):
                        # A broken pipe is OSError. close() on a pipe stop()
                        # already closed raises ValueError, which is not an OSError.
                        # Either one must still reach the tree kill below.
                        log.debug("ACP stdin close failed", exc_info=True)
                    # Kill process group; child's death closes write end and unblocks readline.
                    _kill_acp_tree(proc)
                    try:
                        proc.wait(timeout=3)
                    except (OSError, subprocess.TimeoutExpired):
                        # The 3s timeout is TimeoutExpired, and that class
                        # is not an OSError. Other wait() failures are OSError.
                        # Unregister below still runs.
                        log.debug("ACP process wait failed", exc_info=True)
                    if self._managed is not None:
                        self._managed.unregister()
                    break
                stdin = item.proc.stdin
                if stdin is None:
                    if item.fail_req_id is not None:
                        self._fail("Failed to write to ACP: stdin is closed", item.fail_req_id)
                    else:
                        log.debug("ACP stdin write skipped: stdin is closed")
                    continue
                try:
                    stdin.write(item.data)
                    stdin.flush()
                except (OSError, ValueError) as exc:
                    # A closed pipe during stop is expected. Debug keeps a
                    # failed session/cancel visible without an error traceback.
                    # A request write must still unblock send_request.
                    # BrokenPipeError is OSError. A pipe stop() already closed
                    # raises ValueError, which is not an OSError.
                    log.debug("ACP stdin write failed", exc_info=True)
                    if item.fail_req_id is not None:
                        self._fail(f"Failed to write to ACP: {exc}", item.fail_req_id)
                except Exception:
                    log.exception("ACP stdin writer failed")
                    if item.fail_req_id is not None:
                        self._fail("Failed to write to ACP: stdin writer failed", item.fail_req_id)
        finally:
            with self._lock:
                self._writer_thread = None

    @property
    def is_alive(self) -> bool:
        # Snapshot _proc to avoid race with stop() clearing it.
        proc = self._proc
        return proc is not None and proc.poll() is None

    @property
    def is_healthy(self) -> bool:
        # Reader exit clears _running and does not by itself reap a live child.
        with self._lock:
            running = self._running
        return running and self.is_alive

    def stderr_text(self) -> str:
        """Stderr already captured by the live drain. Does not join that thread."""
        drain = self._stderr_drain
        if drain is None:
            return ""
        return drain.text()

    def _next_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    def begin_request(self, method: str, params: Any = None) -> tuple[int, threading.Event, str]:
        """Enqueue a JSON-RPC request and return a handle for ``await_response``.

        Split from the wait so the backend can enqueue while holding its state
        lock; ``stop()`` then cannot queue ``session/cancel`` ahead of the request.
        """
        if not self.is_alive:
            raise ToolExecutionError("ACP process is not running")

        req_id = self._next_id()
        msg = {"jsonrpc": _JSONRPC_VERSION, "id": req_id, "method": method, "params": params if params is not None else {}}
        line = json.dumps(msg) + "\n"

        event = threading.Event()
        with self._lock:
            # stop() may have swept _pending and dropped _proc between the
            # is_alive check above and this registration. Registering after
            # that sweep would wait until timeout: the event is never set.
            if not self._running or self._proc is None:
                raise ToolExecutionError("ACP process is not running")
            # stop() sets self._proc to None between two loads of it. The write
            # below must use the process from this locked check. Re-reading
            # self._proc (`if self._proc and self._proc.stdin`) hits None.stdin
            # and raises AttributeError, which is not BrokenPipeError or
            # OSError, so it escapes the handler. A pipe stop() already closed
            # raises ValueError ("I/O operation on closed file"), which is the
            # same failed write.
            proc = self._proc
            self._pending[req_id] = _Pending(event)

        log.debug("→ %s (id=%s)", method, req_id)
        # Stdin writes go through the writer thread so a full pipe cannot block the caller.
        try:
            self._enqueue(_QueuedWrite(proc, line.encode("utf-8"), req_id))
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            raise
        return (req_id, event, method)

    def await_response(self, handle: tuple[int, threading.Event, str], timeout: float = 120) -> Any:
        """Wait for an in-flight request response started with begin_request."""
        req_id, event, method = handle

        if not self._wait_idle(event, timeout):
            with self._lock:
                self._pending.pop(req_id, None)
                proc = self._proc
            if proc is not None and proc.poll() is not None:
                _kill_acp_tree(proc)
                raise ToolExecutionError("ACP error: ACP process terminated")
            raise ACPTimeoutError(f"ACP request {method} timed out after {timeout}s")

        with self._lock:
            entry = self._pending.pop(req_id, None)

        resp = entry.response if entry is not None else None
        # JSON-RPC null means no error; only non-null fails the request.
        err = resp.get("error") if resp else None
        if err is not None:
            msg_str = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            details: dict[str, Any] | None = None
            if isinstance(err, dict):
                code = err.get("code")
                if isinstance(code, int) and not isinstance(code, bool):
                    details = {"rpc_code": code}
            raise ToolExecutionError(f"ACP error: {msg_str}", details=details)

        return resp.get("result") if resp else None

    def send_request(self, method: str, params: Any = None, timeout: float = 120) -> Any:
        """Send a JSON-RPC request and wait for the response."""
        return self.await_response(self.begin_request(method, params), timeout)

    def _wait_idle(self, event: threading.Event, timeout: float) -> bool:
        """True when ``event`` is set before ``timeout`` seconds of silence.

        Wakes when an inbound line updates the idle clock, or when the response/failure event is set.
        Silence while ``waiting_for_user`` is true does not count: the agent is
        blocked on a permission answer. A dead child that left a grandchild
        holding stdout is treated as finished after ``_DEAD_CHILD_SILENCE_SEC``.
        """
        with self._inbound_cv:
            self._last_inbound_at = time.monotonic()
            while True:
                if event.is_set():
                    return True
                idle_for = time.monotonic() - self._last_inbound_at
                if idle_for >= timeout:
                    if not self.waiting_for_user():
                        return False
                    self._last_inbound_at = time.monotonic()
                    continue
                proc = self._proc
                if proc is not None and proc.poll() is not None and idle_for >= _DEAD_CHILD_SILENCE_SEC:
                    return False
                self._inbound_cv.wait(timeout=min(timeout - idle_for, _DEAD_CHILD_SILENCE_SEC))

    def send_notification(self, method: str, params: Any = None) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        msg = {"jsonrpc": _JSONRPC_VERSION, "method": method, "params": params if params is not None else {}}
        line = json.dumps(msg) + "\n"
        self._enqueue(_QueuedWrite(proc, line.encode("utf-8")))

    def send_response(self, msg_id: Any, result: Any = None, error: Any = None) -> None:
        """Send a JSON-RPC response to a request from the agent."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        msg = {"jsonrpc": _JSONRPC_VERSION, "id": msg_id}
        if error is not None:
            msg["error"] = error
        else:
            # Only None means omitted result; False, 0, [], and "" are valid JSON values.
            msg["result"] = result if result is not None else {}

        line = json.dumps(msg) + "\n"
        self._enqueue(_QueuedWrite(proc, line.encode("utf-8")))
        # The agent was waiting for this. Its silence starts now.
        self._notify_idle(time.monotonic())

    def _answer_without_callback(self, method: str, msg_id: Any) -> None:
        """Reply to an agent request that arrived after the turn callback was cleared."""
        if method == "session/request_permission":
            self.send_response(msg_id, result=cancelled_permission())
            return
        self.send_response(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})

    def set_notification_callback(self, callback: Any) -> None:
        """Set a callback(method, params, msg_id) for incoming notifications."""
        self._notify_callback = callback

    @background
    def _reader_loop(self) -> None:
        """Read JSON-RPC messages from stdout and dispatch them."""
        log.info("Reader loop started")
        joiner = SurrogateJoiner()
        try:
            # Popen.poll() becomes set the moment the child exits, even with unread stdout.
            # The loop therefore does not test poll(): a child can write its session/prompt
            # response and exit while this thread is inside a callback, and readline() still
            # returns that line, then b"" at EOF. Waiters with no response are failed by the
            # sweep in finally.
            while self._running:
                # stop() sets self._proc to None between the while test and
                # self._proc.stdout. Copy the process once per iteration.
                # None means stop() already claimed it; leave without touching
                # stdout. Re-reading raises AttributeError and the except
                # logs "Reader error".
                proc = self._proc
                if proc is None:
                    break
                try:
                    if proc.stdout is None:
                        break
                    raw = proc.stdout.readline(_STDOUT_LINE_MAX)
                    if not raw:
                        break
                    if len(raw) == _STDOUT_LINE_MAX and b"\n" not in raw:
                        log.warning("ACP stdout line exceeded maximum length (%d bytes); discarding", _STDOUT_LINE_MAX)
                        while True:
                            chunk = proc.stdout.readline(_STDOUT_LINE_MAX)
                            if not chunk or b"\n" in chunk:
                                break
                        continue
                    # Popen is binary: `raw` is bytes and `line` is the decoded text `_accept_message` parses.
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    msg = _accept_message(line)
                    if msg is None:
                        continue
                    # A lone UTF-16 half from a split emoji crashes LibreOffice in PyUNO.
                    if has_surrogate_escape(line) or joiner.has_pending:
                        try:
                            msg = joiner.clean(msg)
                        except NetworkError:
                            # A deeply nested line can RecursionError inside clean;
                            # skip that line and keep reading later messages.
                            log.debug("ACP stdout surrogate clean failed", exc_info=True)
                            continue
                    # Silence is what times out a prompt. Any accepted line,
                    # including session/update, resets that clock.
                    self._notify_idle(time.monotonic())

                    if "id" in msg and msg["id"] is None and "method" not in msg:
                        self._complete_null_id(msg)
                        continue

                    if "id" in msg and msg["id"] is not None and "method" not in msg:
                        # Response to our request. Assign under the same lock
                        # _wake_pending uses, so a stop sweep cannot observe a
                        # missing response and overwrite this one.
                        req_id = msg["id"]
                        with self._lock:
                            entry = self._pending.get(req_id)
                            if entry:
                                entry.response = msg
                                entry.event.set()
                                self._notify_idle()
                            else:
                                log.warning("Response for unknown id=%s", req_id)
                    else:
                        # Notification or Request from the agent
                        method = msg.get("method", "")
                        params = msg.get("params", {})
                        msg_id = msg.get("id")
                        # Read callback into local once to prevent race with shutdown() clearing it.
                        callback = self._notify_callback
                        if callback:
                            try:
                                callback(method, params, msg_id)
                            except Exception:
                                log.exception("Notification callback error")
                        elif msg_id is not None and method:
                            self._answer_without_callback(method, msg_id)

                except Exception:
                    if self._running:
                        log.exception("Reader error")
                    break
        finally:
            # A child exit, stdout EOF or an unexpected exception ends this loop.
            # Wake every pending request, as stop() does, so a prompt does not wait on a dead child.
            self._wake_pending("ACP process terminated")
            # Reader exit clears _running but leaves poll() None. Kill the child
            # tree so orphaned background processes do not linger.
            proc = self._proc
            if proc is not None and proc.poll() is None:
                _kill_acp_tree(proc)
            # Live drain already collected stderr; log a bounded tail for debugging.
            drain = self._stderr_drain
            if drain is not None:
                stderr_text = drain.finish_text().strip()
                if stderr_text:
                    log.warning("ACP stderr: %s", stderr_text[:500])

            log.info("Reader loop ended")
