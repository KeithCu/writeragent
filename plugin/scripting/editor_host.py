# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Python editor host (CodeMirror or Monaco web editor): spawn child process, pipe bridge, and session launch.

The open editor buffer is the focused `EditorSessionState` in `PersistentEditor.sessions`; nothing else holds it.

Concurrency:
_PROBE_LOCK guards the webview probe caches (_PROBE_CACHE, _PROBE_FAILURE_CACHE),
_probe_generation, _probe_wanted, and _probe_running. UI thread code only reads
cached results via cached_webview_probe and arms checks via _ensure_webview_probe.
The webview-probe worker thread is the only caller that runs ManagedSubprocess.run
for this probe and the only writer that stores results into the probe caches.
_PROBE_LOCK is never held across ManagedSubprocess.run.
"""

# =========================================================================================
# WARNING: PARITY INVARIANT WITH MONACO JAVASCRIPT FRONTEND
# If you modify IPC message handlers, dispatching, or session launch here,
# you MUST also update the corresponding JavaScript / Protocol files:
#   - Monaco Editor Script:     plugin/contrib/scripting/assets/editor/editor_shell.js
#   - JS Script Manager:        plugin/contrib/scripting/assets/editor/scripts_manager.js
#   - IPC Message Protocol:     plugin/scripting/editor_ipc.py
# =========================================================================================

from __future__ import annotations

import logging
import os
import select
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, cast

from plugin.chatbot.dialogs import confirm_unsaved_script_edit, msgbox_with_report
from plugin.framework.appearance import get_monaco_theme_info
from plugin.framework.config import configured_venv_path, get_config
from plugin.framework.event_bus import get_event_bus
from plugin.framework.i18n import _
from plugin.framework.ipc import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    read_pickle_frame,
    write_packed_frame_with_timeout,
)
from plugin.framework.managed_subprocess import ManagedSubprocess, kill_process_tree
from plugin.framework.queue_executor import MainThread, main, pump_tagged_work_queue
from plugin.framework.subprocess_env import scrub_subprocess_env
from plugin.framework.thread_guard import background, main_thread_only
from plugin.framework.uno_context import product_display_name
from plugin.framework.vcl_pumping import wait_while_pumping
from plugin.framework.worker_pool import StderrTail, quiet_close, run_in_background, start_stderr_drain
from plugin.scripting.config_limits import VENV_IPC_WRITE_TIMEOUT_SEC, python_exec_timeout
from plugin.scripting.document_scripts import (
    SCRIPT_PICKER_MESSAGE_TYPES,
    build_xdl_script_picker_state,
    document_scripts_identity,
    get_user_scripts,
    handle_editor_script_message,
    resolve_run_script_selection,
)
from plugin.scripting.editor_errors import (
    exception_traceback,
    failure_detail,
)
from plugin.scripting.editor_ipc import (
    PARENT_TO_CHILD_TYPES,
    message_type,
    pack_message,
    session_id_of,
    stamp_session,
    target_from_load,
    target_identity_key,
)
from plugin.scripting.editor_ui_strings import enrich_monaco_load_message
from plugin.scripting.sandbox import resolve_venv_python, wrap_command_for_sandbox
from plugin.scripting.venv_worker import (
    warm_venv_worker,
)

log = logging.getLogger(__name__)


# --- Launcher ---

_EDITOR_MAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "venv", "editor_main.py")
_ASSETS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contrib", "scripting", "assets", "editor")
)

_WEBVIEW_PROBE_CODE = """\
import sys
import traceback
try:
    import webview
    print(getattr(webview, "__file__", "ok"))
except Exception:
    traceback.print_exc()
    sys.exit(1)
"""

# Monaco's files come from the rocher package in the venv; CodeMirror ships in
# the extension (assets/editor/cm6), so only Monaco's probe imports rocher.
_WEBVIEW_PROBE_CODE_MONACO = _WEBVIEW_PROBE_CODE.replace("    import webview\n", "    import webview\n    import rocher\n")

EDITOR_BACKENDS = ("codemirror", "monaco")

# Tag for work that handle_waiting_messages drains on warm reopen:
# - Every blocking reader marshal through _run_on_main, because the reader thread
#   waits on it and cannot deliver ``flushed`` until it runs.
# - The ``ask_unsaved`` post, so the picker's unsaved-changes box runs before the
#   reopen asks its own question.
# Run completion posts stay untagged because a Run still in flight at reopen is
# handled by ``run_in_flight``.
_EDITOR_WORK_TAG = "editor_host"

# Idle budget for handle_waiting_messages, including after the self._marshal_timeout() job-start ceiling.
_FLUSH_IDLE_SEC = 1.0


def selected_editor_backend() -> str:
    """Return the configured web editor (scripting.python_editor): "codemirror" (default) or "monaco"."""
    value = str(get_config("scripting.python_editor") or "").strip().lower()
    return value if value in EDITOR_BACKENDS else "codemirror"


def build_editor_child_env() -> dict[str, str]:
    """Environment for editor subprocess (venv python + GUI session variables)."""
    env = scrub_subprocess_env(dict(os.environ), keep=("LD_LIBRARY_PATH",))
    env["WRITERAGENT_EDITOR_ASSETS"] = _ASSETS_DIR
    env["WRITERAGENT_EDITOR_BACKEND"] = selected_editor_backend()
    for key in (
        "DISPLAY",
        "XAUTHORITY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
    ):
        if key in os.environ and key not in env:
            env[key] = os.environ[key]
    return env


def resolve_editor_python() -> tuple[str | None, str]:
    """Return (venv python executable, error message). The web editor requires a user venv."""
    venv_dir = configured_venv_path()
    if not venv_dir:
        return (
            None,
            _(
                "Set the Python venv path in Settings → Python (same venv where you ran "
                "'uv pip install pywebview'). LibreOffice's built-in Python cannot run the editor."
            ),
        )
    exe = resolve_venv_python(venv_dir)
    if not exe:
        return (
            None,
            _(
                "No python executable found under configured venv: {0} "
                "(expected bin/python, Scripts/python.exe, or env-root python.exe)."
            ).format(venv_dir),
        )
    return exe, ""


_PROBE_LOCK = threading.Lock()
_probe_generation: int = 0
_probe_wanted: str | None = None
_probe_running: bool = False

_PROBE_CACHE: dict[str, tuple[bool, str]] = {}
# Failures only: (monotonic expiry, result). Successes stay in _PROBE_CACHE
# until the venv path changes.
_PROBE_FAILURE_CACHE: dict[str, tuple[float, tuple[bool, str]]] = {}
# Short on purpose: long enough that a 30s hung probe is not repeated on every
# menu open, short enough that installing pywebview is picked up without
# restarting LibreOffice.
_PROBE_FAILURE_TTL_SEC = 30.0


def _cached_probe_locked(exe: str) -> tuple[bool, str] | None:
    cached = _PROBE_CACHE.get(exe)
    if cached is not None and cached[0]:
        return cached
    failed = _PROBE_FAILURE_CACHE.get(exe)
    if failed is not None:
        expires_at, result = failed
        if time.monotonic() < expires_at:
            return result
        _PROBE_FAILURE_CACHE.pop(exe, None)
    return None


def reset_webview_probe_state_for_tests() -> None:
    """Clear the webview probe caches and worker flags.

    Tests only; there is no production caller. The probe state is five module globals shared with
    the `webview-probe` worker under `_PROBE_LOCK`, not fields of an object a test could build
    fresh, so tests call this between cases.
    """
    global _probe_generation, _probe_wanted, _probe_running
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()
        _PROBE_FAILURE_CACHE.clear()
        _probe_generation = 0
        _probe_wanted = None
        _probe_running = False


def cached_webview_probe(exe: str) -> tuple[bool, str] | None:
    """Return cached webview probe result for *exe*, or None if not cached or expired."""
    with _PROBE_LOCK:
        return _cached_probe_locked(exe)


def probe_webview_import(exe: str, *, apply_generation: int) -> tuple[bool, str]:
    """Return whether *exe* can ``import webview`` (pywebview package), with diagnostics.

    Blocks up to 30 s; call only from the ``webview-probe`` worker.
    Monaco also needs ``rocher`` (Monaco's files); CodeMirror does not.
    Successes stay cached until the venv path or scripting.python_editor changes. Failures are remembered
    for ``_PROBE_FAILURE_TTL_SEC``.
    """
    cached = cached_webview_probe(exe)
    if cached is not None:
        return cached

    def _remember_failure(result: tuple[bool, str]) -> tuple[bool, str]:
        # Failed probes are cached for a TTL so a broken or slow venv does not repeatedly trigger
        # background subprocess probes on every editor check. Once the TTL expires, the next check
        # can arm a fresh probe if the user has installed the missing packages.
        with _PROBE_LOCK:
            if apply_generation == _probe_generation:
                _PROBE_FAILURE_CACHE[exe] = (time.monotonic() + _PROBE_FAILURE_TTL_SEC, result)
        return result

    env = build_editor_child_env()
    probe_code = _WEBVIEW_PROBE_CODE_MONACO if env["WRITERAGENT_EDITOR_BACKEND"] == "monaco" else _WEBVIEW_PROBE_CODE
    try:
        r = ManagedSubprocess.run(
            wrap_command_for_sandbox([exe, "-c", probe_code], env=env),
            capture_output=True,
            timeout=30,
            env=env,
            text=True,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("probe_webview_import failed for %s: %s", exe, e, exc_info=True)
        return _remember_failure((False, failure_detail(exc=e)))
    detail = (r.stdout or "").strip()
    if r.stderr:
        detail = f"{detail}\n{r.stderr}".strip() if detail else r.stderr.strip()
    if r.returncode == 0:
        res = (True, detail)
        with _PROBE_LOCK:
            if apply_generation == _probe_generation:
                _PROBE_CACHE[exe] = res
                _PROBE_FAILURE_CACHE.pop(exe, None)
        return res
    if not detail:
        detail = f"exit code {r.returncode}"
    log.warning("probe_webview_import: %s returned %s: %s", exe, r.returncode, detail)
    return _remember_failure((False, detail))


def _spawn_probe_worker(exe: str) -> None:
    """Schedule the background probe worker outside the lock, rolling back on failure."""
    global _probe_running, _probe_wanted
    try:
        run_in_background(_webview_probe_worker, name="webview-probe", dedicated=False)
    except Exception:
        with _PROBE_LOCK:
            _probe_running = False
            if _probe_wanted == exe:
                _probe_wanted = None
        raise


def _ensure_webview_probe(exe: str) -> None:
    """Arm a background probe for *exe* if no cached result exists and no probe is running."""
    global _probe_wanted, _probe_running
    with _PROBE_LOCK:
        if _cached_probe_locked(exe) is not None:
            return
        if _probe_running or _probe_wanted is not None:
            return
        _probe_wanted = exe
        _probe_running = True

    _spawn_probe_worker(exe)


def _invalidate_webview_probe(exe: str | None) -> None:
    """Clear probe caches, invalidate in-flight probe generation, and queue *exe* if not None."""
    global _probe_generation, _probe_wanted, _probe_running
    start_worker = False
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()
        _PROBE_FAILURE_CACHE.clear()
        _probe_generation += 1
        _probe_wanted = exe
        if exe is not None and not _probe_running:
            _probe_running = True
            start_worker = True

    if start_worker and exe is not None:
        _spawn_probe_worker(exe)


def _webview_probe_worker() -> None:
    """Worker loop that drains requested webview probes outside the lock."""
    global _probe_wanted, _probe_running
    while True:
        with _PROBE_LOCK:
            exe = _probe_wanted
            _probe_wanted = None
            gen = _probe_generation
            if exe is None:
                _probe_running = False
                return
        try:
            probe_webview_import(exe, apply_generation=gen)
        except Exception:
            log.exception("Unexpected error in webview-probe worker for %s", exe)


def spawn_editor_process(exe: str) -> subprocess.Popen[bytes]:
    """Start editor_main.py through ManagedSubprocess.start and return that Popen; PersistentEditor.start starts the stderr drain (start_stderr_drain)."""
    # base_env is the full child environment from build_editor_child_env.
    # env= would overlay that onto os.environ and put scrubbed secrets back.
    # scrub_env=True is not used: build_editor_child_env already scrubbed the environment while keeping LD_LIBRARY_PATH.
    # drain_stderr stays false: PersistentEditor.start starts the stderr drain (start_stderr_drain).
    # register stays false: shutdown_all must not kill_tree this child.
    # log_start_failure stays false: launch_monaco_editor catches the original OSError.
    env = build_editor_child_env()
    managed = ManagedSubprocess(
        [exe, _EDITOR_MAIN],
        base_env=env,
        command_wrapper=wrap_command_for_sandbox,
        drain_stderr=False,
        register=False,
        log_start_failure=False,
        label="web-editor",
    )
    managed.start()
    return cast("subprocess.Popen[bytes]", managed.popen)


# --- Pipe bridge ---

_EDITOR_STDERR_TAIL_CHARS = 65536

# Set on a dirty session after the user picks Don't save. _register_load_session
# refuses to overwrite a live dirty buffer unless this is present.
_REPLACE_CONFIRMED = "replace_confirmed"


_EditorDeliver = Callable[[dict[str, Any]], None]
_EditorStart = Callable[[_EditorDeliver], None]


def error_frame(message: str, exc: BaseException | None = None) -> dict[str, Any]:
    """Build an editor ``error`` frame, with a traceback when *exc* is given."""
    frame: dict[str, Any] = {"type": "error", "message": message}
    if exc is not None:
        frame["traceback"] = exception_traceback(exc)
    return frame


class DeferredEditorResult:
    """A save whose web editor frame is delivered later, on the main thread.

    ``start(deliver)`` runs the venv wait off the UI-thread save path so the dialog stays
    responsive. ``deliver`` is called once with the same dict a synchronous ``on_save`` would have
    returned. ``stop`` cancels the run and is wired to the editor's Stop button for as long as the
    result is pending. ``stored_name`` is the script whose stored text now matches what is being
    run; empty when the Run stored nothing.
    """

    _start: _EditorStart
    stop: Callable[[], None] | None
    stored_name: str

    def __init__(
        self,
        start: _EditorStart,
        *,
        stop: Callable[[], None] | None = None,
        stored_name: str = "",
    ) -> None:
        self._start = start
        self.stop = stop
        self.stored_name = stored_name

    def start(self, deliver: _EditorDeliver) -> None:
        self._start(deliver)


EditorSaveCallback = Callable[..., dict[str, Any] | DeferredEditorResult]


@dataclass
class EditorSessionState:
    """One logical buffer: save callbacks + identity. Process is shared."""

    session_id: str
    mode: str
    target: dict[str, str]
    on_save: EditorSaveCallback | None = None
    on_closed: Callable[[], None] | None = None
    dirty: bool = False
    pending_load: dict[str, Any] | None = None
    pending_on_save: EditorSaveCallback | None = None
    pending_on_closed: Callable[[], None] | None = None
    stop_run: Callable[[], None] | None = None
    # Reusing this session_id bumps generation so a close captured before the reuse cannot end the new buffer.
    generation: int = 0
    # Flush seq at the last reuse. Frames sent before that flush stay ignored until the child answers it.
    reopened_at_flush: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def _clear_pending(self) -> None:
        self.pending_load = None
        self.pending_on_save = None
        self.pending_on_closed = None

    @property
    def target_key(self) -> tuple[str, ...]:
        return target_identity_key(self.mode, self.target)


def _poll_readable(stream: Any, timeout: float) -> bool:
    """POSIX select. Windows pipes are not selectable, so the caller blocks in read."""
    if sys.platform == "win32":
        return True
    ready, _unused_w, _unused_x = select.select([stream], [], [], timeout)
    return bool(ready)


def _set_target_script_name(state: EditorSessionState, name: str) -> None:
    # script_name is part of target_key (editor_ipc.py), so reopening the same document reuses the session for the picked script.
    text = name.strip()
    if text:
        state.target["script_name"] = text
    else:
        state.target.pop("script_name", None)


class PersistentEditor:
    """Manages a single web editor subprocess (CodeMirror or Monaco) and keeps it alive in the background."""

    _stdin_lock: threading.Lock
    _stderr_tail: StderrTail | None
    _ready_event: threading.Event
    _save_lock: threading.Lock

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdin_lock = threading.Lock()
        self._stderr_tail = None
        self._ready_event = threading.Event()
        self._save_lock = threading.Lock()
        self._save_tokens: dict[tuple[str, str], object] = {}
        self._flush_event: threading.Event | None = None
        self._flush_seq: int = 0
        # Highest flush seq the child has answered. A reuse stamped with a later seq still has leftover frames.
        self._answered_flush_seq: int = 0
        # Child whose ready event the spawner is waiting for, so a second edit waits on the same start instead of loading early.
        self._starting_proc: subprocess.Popen[bytes] | None = None
        # Monotonic deadline of that start so waiting commands do not outlive the spawner's budget.
        self._start_deadline: float = 0.0

        self.sessions: dict[str, EditorSessionState] = {}
        self.focused_id: str | None = None
        self.executor: MainThread = main
        self.ctx: Any = None
        self.run_script_doc: Any = None
        self.run_script_doc_url: str | None = None

    def focused(self) -> EditorSessionState | None:
        if not self.focused_id:
            return None
        return self.sessions.get(self.focused_id)

    def lookup(self, session_id: str) -> EditorSessionState | None:
        return self.sessions.get(session_id) if session_id else None

    def find_by_target(self, mode: str, target: dict[str, str]) -> EditorSessionState | None:
        key = target_identity_key(mode, target)
        for state in self.sessions.values():
            if state.target_key == key:
                return state
        return None

    def register_session(self, state: EditorSessionState) -> EditorSessionState:
        self.sessions[state.session_id] = state
        self.focused_id = state.session_id
        return state

    def end_session(self, session_id: str, *, call_closed: bool) -> None:
        state = self.sessions.pop(session_id, None)
        if state is None:
            return
        with self._save_lock:
            for key in [k for k in self._save_tokens if k[0] == session_id]:
                self._save_tokens.pop(key, None)
            state._clear_pending()
        if self.focused_id == session_id:
            self.focused_id = next(iter(self.sessions), None)
        if not self.sessions:
            self.run_script_doc = None
            self.run_script_doc_url = None
        if call_closed and state.on_closed is not None:
            try:
                state.on_closed()
            except Exception:
                log.exception("Editor on_closed failed while ending session %s", session_id)

    def end_all_sessions(self) -> None:
        """End every registered session and run each on_closed.

        Used when the child is gone (terminate, or a launch that finds it dead)
        so no buffer of a dead process stays registered."""
        for state in list(self.sessions.values()):
            self.end_session(state.session_id, call_closed=True)

    def resolve_incoming(self, msg: dict[str, Any]) -> EditorSessionState | None:
        sid = session_id_of(msg)
        if sid:
            state = self.lookup(sid)
            if state is None:
                log.warning("editor_host: ignored message type=%s for unknown session_id=%s", message_type(msg), sid)
            return state
        return self.focused()

    @property
    def is_running(self) -> bool:
        proc = self._proc
        if proc is None:
            return False
        return proc.poll() is None

    @property
    def is_starting(self) -> bool:
        """True while the spawner is waiting for ``ready`` from the current child."""
        return self._starting_proc is not None and self._proc is self._starting_proc

    def begin_start(self, proc: subprocess.Popen[bytes], *, timeout_sec: float) -> None:
        """Record *proc* and its ready deadline for the duration of the spawner's wait."""
        self._starting_proc = proc
        self._start_deadline = time.monotonic() + timeout_sec

    def end_start(self, proc: subprocess.Popen[bytes]) -> None:
        """Clear the starting marker when *proc* is still the active start attempt."""
        if self._starting_proc is proc:
            self._starting_proc = None

    def start_wait_remaining(self) -> float:
        """Seconds left before the current start attempt's ready deadline expires."""
        return max(0.0, self._start_deadline - time.monotonic())

    def start(self, proc: subprocess.Popen[bytes]) -> None:
        """Start the stderr drain and pipe reader threads for the spawned process."""
        tail = start_stderr_drain(
            proc.stderr,
            max_tail_chars=_EDITOR_STDERR_TAIL_CHARS,
            name="editor-stderr-drain",
        )
        with self._stdin_lock:
            self._proc = proc
            self._stderr_tail = tail
        # A new child never answers the previous child's flush, so leftover frames from that wait are gone.
        self._answered_flush_seq = self._flush_seq
        self._ready_event.clear()
        run_in_background(self._read_loop, proc, tail, name="editor-pipe-reader", dedicated=True)

    def terminate(self) -> None:
        """Force terminate the subprocess and its WebEngine children.

        Whichever thread clears ``self._proc`` under ``_stdin_lock`` kills the process tree,
        reaps the leader (or hands it to the shared reaper), and closes stdin. The pipe reader
        closes stdout; the stderr drain closes stderr at EOF.
        """
        with self._stdin_lock:
            proc, self._proc = self._proc, None
        if proc is not None:
            self._stop_process(proc)

    def _stop_process(self, proc: subprocess.Popen[bytes]) -> None:
        """Kill *proc*'s process tree, reap the leader, and close stdin.

        Call only after claiming *proc* by swapping ``self._proc`` to ``None`` under ``_stdin_lock``.
        Spawn uses ``start_new_session`` (POSIX ``setsid`` in the child). ``proc.terminate()``
        leaves Qt/WebEngine grandchildren alive, and a surviving parent is then reused as if it
        were healthy. ``ManagedSubprocess.close()`` (SIGTERM, 3s wait, reaper) and ``kill_tree()``
        (no wait, no pipe close) are a different shutdown, so this path calls ``kill_process_tree``
        directly and only uses ``ManagedSubprocess.wrap_existing(...).abandon()`` if the leader is
        still alive after the 2s wait. ``kill_process_tree`` runs even when ``poll()`` is already
        set to reach surviving grandchildren in the session group.
        """
        try:
            # Sample liveness before kill_process_tree: poll() already reaped a dead leader,
            # so only a leader this call killed needs wait().
            leader_alive = proc.poll() is None
            kill_process_tree(proc)
            if leader_alive:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    # The tree kill already sent SIGKILL; the shared reaper waits so the leader is not left a zombie.
                    ManagedSubprocess.wrap_existing(proc, label="web-editor").abandon()
        except OSError:
            pass
        quiet_close(proc.stdin)

    def send(self, message: dict[str, Any], *, session: EditorSessionState | None = None) -> None:
        """Thread-safe write to child stdin. Session messages get ``session_id`` + ``target``."""
        kind = message_type(message)
        # flush is answered by the child's pipe reader (editor_main.py:303) and is never queued for the page.
        if kind and kind not in PARENT_TO_CHILD_TYPES and kind != "flush":
            log.warning("editor_host: type %s is not queued by the editor child", kind)
        sid = session_id_of(message)
        state = session or (self.lookup(sid) if sid else self.focused())
        if kind and state is not None:
            message = stamp_session(
                message,
                session_id=state.session_id,
                mode=state.mode,
                target=state.target,
            )
        timed_out = False
        with self._stdin_lock:
            proc = self._proc
            if proc is None:
                raise RuntimeError("No editor process is running")
            exit_code = proc.poll()
            if exit_code is not None:
                detail = self.read_stderr_tail()
                raise RuntimeError(f"Editor process already exited (code={exit_code}). {detail}")
            if proc.stdin is None:
                raise RuntimeError("Editor process stdin is closed")
            frame = pack_message(message)
            try:
                write_packed_frame_with_timeout(
                    proc.stdin,
                    frame,
                    VENV_IPC_WRITE_TIMEOUT_SEC,
                    is_alive=lambda: proc.poll() is None,
                )
            except BrokenPipeError as e:
                detail = self.read_stderr_tail()
                raise RuntimeError(f"Editor process closed stdin. {detail}") from e
            except subprocess.TimeoutExpired:
                timed_out = True

        if timed_out:
            log.warning("editor_host: stdin write timed out after %ss; editor unresponsive", VENV_IPC_WRITE_TIMEOUT_SEC)
            # write_packed_frame_with_timeout caps stdin writes so a child that stops reading cannot
            # block the UI thread indefinitely; a timed-out write tears down the editor because
            # partial frames must not be reused.
            terminate_persistent_editor()
            detail = self.read_stderr_tail()
            raise RuntimeError(f"Editor unresponsive. {detail}")

    def read_stderr_tail(self) -> str:
        """Return stderr already captured by the drain thread."""
        tail = self._stderr_tail
        return tail.text().strip() if tail is not None else ""

    def handle_waiting_messages(self) -> bool:
        """Drain child messages that are still in the pipe before a new open.

        The reader handles one frame at a time and waits on the UI thread for
        save, close, and picker work, so a later dirty or closed can still be
        unread when the menu command runs. ``flush`` is answered by the child's
        pipe reader, so ``flushed`` arrives after those earlier frames. The wait
        drains only editor-tagged MainThread work so those marshalled jobs can
        finish while unrelated work (such as chat tool calls) stays queued in
        FIFO order until the menu command returns.

        One editor marshal budget (``self._marshal_timeout()``) limits how long
        new editor jobs are started; the ``_FLUSH_IDLE_SEC`` idle budget still
        applies after that ceiling so a reader released by the last job can
        deliver its remaining frames. Returns ``False`` only when the ceiling
        passed and ``flushed`` never arrived. A missing window, failed send, or
        silent child returns ``True`` so the open path is unchanged for them.
        Until ``flushed`` arrives, ``closed`` and ``dirty`` frames for a session
        reused since they were sent are ignored. That guard applies whenever
        ``flushed`` has not arrived, including when the wait ends on the idle
        budget before the ceiling.
        """
        if not self.is_running or self.focused() is None:
            return True
        done = threading.Event()
        self._flush_seq += 1
        seq = self._flush_seq
        self._flush_event = done
        try:
            self.send({"type": "flush", "seq": seq})
        except Exception:
            log.exception("Editor flush could not be sent")
            # No reply will come, so a later reuse must not keep waiting on this seq.
            self._answered_flush_seq = seq
            return True
        wall_limit = self._marshal_timeout()
        wall_deadline = time.monotonic() + wall_limit
        idle = 0.0
        while True:
            # Past the ceiling no further job is started, but the reader still gets the idle budget
            # to apply the frames behind the job that just finished.
            if time.monotonic() < wall_deadline and pump_tagged_work_queue(_EDITOR_WORK_TAG, executor=self.executor):
                continue
            if done.is_set() or idle >= _FLUSH_IDLE_SEC:
                break
            wait_sec = min(0.02, _FLUSH_IDLE_SEC - idle)
            t0 = time.monotonic()
            if done.wait(wait_sec):
                continue
            idle += max(wait_sec, time.monotonic() - t0)
        if done.is_set() or time.monotonic() < wall_deadline:
            return True
        log.warning("editor_host: flush not answered within the %.1fs wall-clock limit", wall_limit)
        return False

    def note_session_reopened(self, state: EditorSessionState) -> None:
        """Stamp *state* with the flush seq in progress so leftover frames from before that flush are ignored."""
        state.reopened_at_flush = self._flush_seq

    def _is_stale_before_flush(self, state: EditorSessionState) -> bool:
        # The pipe is ordered: a frame read before flushed N was sent before a reuse stamped at flush N.
        return state.reopened_at_flush > self._answered_flush_seq

    def wait_for_ready(self, ctx: Any, timeout_sec: float = 30.0) -> bool:
        """Wait for ``ready`` while pumping LibreOffice UI events."""
        deadline = time.monotonic() + timeout_sec
        while True:
            if self._ready_event.is_set():
                return True
            proc = self._proc
            exit_code = None if proc is None else proc.poll()
            if proc is None or exit_code is not None:
                log.error("Editor child exited before ready (code=%s). stderr=%s", exit_code, self.read_stderr_tail())
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            wait_while_pumping(self._ready_event, ctx, timeout=min(0.25, remaining))
        if self._ready_event.is_set():
            return True
        log.error("Editor ready timeout (%ss). stderr=%s", timeout_sec, self.read_stderr_tail())
        return False

    @background
    def _read_loop(self, proc: subprocess.Popen[bytes], tail: StderrTail | None) -> None:
        try:
            if proc.stdout is not None:
                self._read_incoming(proc, proc.stdout)
        except Exception:
            log.exception("Editor pipe reader failed")
        finally:
            log.info("editor_host: persistent reader loop finished.")
            orphaned: list[str] = []
            with self._stdin_lock:
                owned = self._proc is proc
                if owned:
                    self._proc = None
                    # Sessions for a new child are registered only after start() publishes
                    # the new _proc under this lock, so this snapshot contains only this child's sessions.
                    orphaned = list(self.sessions)
            if owned:
                # Release the child on any exit, not only when poll() is None: a live leader with
                # no reader leaves is_running true so the next open reuses a dead session, and a
                # leader that already exited can still have Qt/WebEngine grandchildren in its
                # session group and open pipes. The reader is the one party that always sees the exit.
                self._stop_process(proc)
            quiet_close(proc.stdout)
            if owned:
                self._handle_disconnect(orphaned)
            else:
                log.info("editor_host: old reader loop ignored disconnect (superseded by new process)")
            if tail is not None:
                text = tail.finish_text(1.0)
                if text:
                    log.debug("editor child stderr:\n%s", text)

    def _read_editor_message(self, proc: subprocess.Popen[bytes], stdout: Any) -> dict[str, Any] | None:
        """Read one editor frame with a deadline so a partial length prefix cannot hang."""
        msg = read_pickle_frame(
            stdout,
            30.0,
            max_payload_bytes=DEFAULT_MAX_PAYLOAD_BYTES,
            frame_label="editor message",
            require_dict=True,
            is_alive=lambda: proc.poll() is None,
        )
        return cast("dict[str, Any] | None", msg)

    def _read_incoming(self, proc: subprocess.Popen[bytes], stdout: Any) -> None:
        while proc.poll() is None:
            if sys.platform == "win32":
                try:
                    msg = self._read_editor_message(proc, stdout)
                except subprocess.TimeoutExpired:
                    # Idle pipe: no bytes consumed, keep waiting. A stalled partial
                    # frame has already been pulled into the helper's buffer, so the
                    # next read raises and the reader exits.
                    continue
            else:
                if not _poll_readable(stdout, 0.5):
                    continue
                msg = self._read_editor_message(proc, stdout)
            if msg is None:
                break
            if self._proc is proc:
                self._dispatch_incoming(msg)
            else:
                log.warning("editor_host: ignored incoming message from old process")

    def _marshal_timeout(self) -> float:
        """UI wait for a save/close. Matches python_exec_timeout plus slack so long script budgets are not cut off at a fixed 60s."""
        return float(python_exec_timeout()) + 5.0

    def _run_on_main(self, fn: Callable[[], None], label: str) -> Exception | None:
        """Queue *fn* on the UI thread. Return the marshal failure, else None."""
        try:
            self.executor.call(fn, timeout=self._marshal_timeout(), bound_scope=None, work_tag=_EDITOR_WORK_TAG)
        except Exception as exc:
            log.exception("%s timed out" if isinstance(exc, TimeoutError) else "%s marshal failed", label)
            return exc
        return None

    def _report_marshal_failure(self, send: Callable[[dict[str, Any]], None], timed_out: bool, messages: tuple[str, str], who: str) -> None:
        timed_out_message, failed_message = messages
        message = timed_out_message if timed_out else failed_message
        # A bare send here lets a broken pipe escape _dispatch_incoming and terminate() the editor. Log and continue.
        try:
            send(error_frame(message))
        except Exception:
            log.warning("Editor %s could not send timeout error frame" if timed_out else "Editor %s could not send marshal-failure error frame", who, exc_info=True)

    def set_run_script_document(self, doc: Any | None) -> None:
        self.run_script_doc = doc
        self.run_script_doc_url = document_scripts_identity(doc) if doc is not None else None

    def _on_ask_unsaved(self, msg: dict[str, Any]) -> None:
        """Answer the picker's unsaved-edit question with the native Yes/No/Cancel box."""
        target_session = self.resolve_incoming(msg)
        name = str(msg.get("name") or "")

        def _ask() -> None:
            choice = confirm_unsaved_monaco_edit(self.ctx, name)
            try:
                self.send({"type": "unsaved_choice", "choice": choice}, session=target_session)
            except Exception:
                log.exception("Editor could not send unsaved_choice")

        # post, not execute: the modal box waits on the user, not a timeout.
        self.executor.post(_ask, bound_scope=None, work_tag=_EDITOR_WORK_TAG)

    def _take_pending(
        self, state: EditorSessionState
    ) -> tuple[dict[str, Any], EditorSaveCallback, Callable[[], None]] | None:
        """Claim the load queued by queue_save_then_load; a timed-out save clears it under the same lock."""
        with self._save_lock:
            if state.pending_load is None or state.pending_on_save is None:
                return None
            queued = (state.pending_load, state.pending_on_save, state.pending_on_closed or (lambda: None))
            state._clear_pending()
            return queued

    def _load_after_save(
        self,
        state: EditorSessionState,
        queued: tuple[dict[str, Any], EditorSaveCallback, Callable[[], None]],
    ) -> None:
        load, on_save, on_closed = queued
        load = _refresh_load(load)
        if state.stop_run is None:
            self.end_session(state.session_id, call_closed=True)
        else:
            # The requested save just stored this buffer, so the load may replace it.
            state.dirty = False
        _activate_load(load, on_save, on_closed)

    def _on_picker(self, msg: dict[str, Any]) -> None:
        kind = message_type(msg)
        # Capture before resolve_incoming: a load for another document ends the old session
        # before it changes these, so a session still found here owns this document.
        session_doc, session_doc_url = self.run_script_doc, self.run_script_doc_url
        target_session = self.resolve_incoming(msg)
        if session_id_of(msg) and target_session is None:
            return
        requested = kind == "save_script" and msg.get("requested") is True and target_session is not None
        request_id = msg.get("request") if kind in ("save_script", "delete_script") else None
        queued: tuple[dict[str, Any], EditorSaveCallback, Callable[[], None]] | None = None

        def _picker_send(reply: dict[str, Any]) -> None:
            nonlocal queued
            if requested and target_session is not None and reply.get("status_ok_text"):
                queued = self._take_pending(target_session)
                if queued is not None:
                    reply = {**reply, "load_follows": True}
            if request_id is not None:
                reply = {**reply, "reply_to": request_id}
            if target_session is not None and target_session.mode == "run_script":
                selected = reply.get("selected_script_name")
                if isinstance(selected, str):
                    _set_target_script_name(target_session, selected)
            self.send(reply, session=target_session)

        def _handle_picker() -> None:
            try:
                handle_editor_script_message(
                    kind,
                    msg,
                    # Document captured when the message arrived, not whichever window is open now.
                    session_doc=session_doc,
                    session_doc_url=session_doc_url,
                    send=_picker_send,
                )
                # Keep target["script_name"] in step for the unsaved-changes label.
                if kind == "select_script" and target_session is not None and target_session.mode == "run_script":
                    _set_target_script_name(target_session, str(msg.get("name") or ""))
                if queued is not None and target_session is not None:
                    self._load_after_save(target_session, queued)
            except Exception as e:
                log.exception("Editor script picker failed")
                try:
                    _picker_send(error_frame(str(e), e))
                except Exception:
                    log.exception("Editor script picker could not send the error frame")
            finally:
                if requested and target_session is not None and queued is None:
                    self._take_pending(target_session)

        exc = self._run_on_main(_handle_picker, "Editor script picker")
        if exc is not None:
            if requested and target_session is not None:
                with self._save_lock:
                    target_session._clear_pending()
            self._report_marshal_failure(_picker_send, isinstance(exc, TimeoutError), (_("The script list update timed out."), _("The script list update failed.")), "script picker")

    def _on_dirty(self, msg: dict[str, Any]) -> None:
        state = self.resolve_incoming(msg)
        if state is None:
            return
        if self._is_stale_before_flush(state):
            log.info("editor_host: ignored stale dirty before flush for session_id=%s", state.session_id)
            return
        state.dirty = bool(msg.get("dirty"))

    def _save_superseded(self, token_key: tuple[str, str], token: object) -> bool:
        """True when a newer save of *token_key* replaced *token*, or its session ended. Call with _save_lock held."""
        return self._save_tokens.get(token_key) is not token

    def _on_save(self, msg: dict[str, Any]) -> None:
        state = self.resolve_incoming(msg)
        if state is None:
            return
        code = msg.get("code")
        if not isinstance(code, str):
            code = ""

        save_as_plain = bool(msg.get("save_as_plain"))
        data_binding = msg.get("data_binding")
        if data_binding is not None and not isinstance(data_binding, str):
            data_binding = str(data_binding)
        action = msg.get("action", "cell_save")
        if not isinstance(action, str):
            action = "cell_save"
        save_kwargs: dict[str, Any] = {}
        raw_script_name = msg.get("script_name")
        if isinstance(raw_script_name, str):
            save_kwargs["script_name"] = raw_script_name
        request_id = msg.get("request")
        captured = state
        token_key = (captured.session_id, action)
        token = object()
        with self._save_lock:
            # Preserve an in-flight Run's token so a refused, errored, or failed-marshal
            # same-session second Run can restore it.
            prev_token = self._save_tokens.get(token_key)
            self._save_tokens[token_key] = token

        def _reply_payload(payload: dict[str, Any]) -> dict[str, Any]:
            out = {**payload, "action": action}
            if request_id is not None:
                out["reply_to"] = request_id
            return out

        def _send_save(payload: dict[str, Any], *, restore_token: object = None) -> None:
            with self._save_lock:
                # A deferred Run delivers on a later UI turn. A newer save of
                # the same (session_id, action) replaces this token so a stale result is dropped.
                # The shell compares the live buffer with what was saved or run and sends dirty=false
                # only when nothing was typed since; clearing dirty here would hide text typed after Save.
                if self._save_superseded(token_key, token):
                    return
                if restore_token is not None:
                    self._save_tokens[token_key] = restore_token
                else:
                    self._save_tokens.pop(token_key, None)
            # self.send() runs outside _save_lock so a write timeout can terminate the child without
            # deadlocking the pipe reader, which also needs _save_lock in _on_save.
            self.send(_reply_payload(payload), session=captured)

        def _handle_save() -> None:
            with self._save_lock:
                if self._save_superseded(token_key, token):
                    # end_session removes its session's save tokens, so a save still
                    # queued when its session ends is skipped here. A timed-out call
                    # never gets this far: MainThread.call cancels it.
                    log.warning("Editor save skipped: session ended or superseded")
                    return
            try:
                on_save = captured.on_save
                if on_save is not None:
                    result = on_save(code, save_as_plain, data_binding, action, **save_kwargs)
                else:
                    result = {"type": "saved", "ok": True}
                if isinstance(result, DeferredEditorResult):
                    captured.stop_run = result.stop

                    def deliver(payload: dict[str, Any]) -> None:
                        captured.stop_run = None
                        if not isinstance(payload, dict):
                            payload = error_frame(_("Script execution failed."))
                        try:
                            _send_save(payload)
                        except Exception:
                            log.exception("Editor run result could not be sent")

                    if result.stored_name:
                        # Update only this script before the run starts: the user may switch
                        # scripts while a long run is in flight, and a failed run still stored its text.
                        # A full scripts_list would also write the remembered script and answer a pending
                        # Save or Delete. Log failures so result.start still runs and clears the run flag.
                        try:
                            self.send(
                                {"type": "script_stored", "name": result.stored_name, "code": code},
                                session=captured,
                            )
                        except Exception:
                            log.exception("Editor could not send script_stored after Run save")

                    try:
                        result.start(deliver)
                    except Exception as e:
                        captured.stop_run = None
                        log.exception("Editor run failed to start")
                        _send_save(error_frame(str(e), e))
                    # This path is Monaco Run (action="run"). pending_load is applied
                    # only by the synchronous success path below, which is what request_save
                    # hits (#btn-save → action="save"). Applying the queued load from
                    # deliver would switch buffers when a run finishes.
                    return
                if not isinstance(result, dict):
                    result = {"type": "saved", "ok": True}
                saved = bool(result.get("type") == "saved" or result.get("ok"))
                if saved:
                    queued = self._take_pending(captured)
                else:
                    queued = None
                    if action != "run":
                        # Clear a queued load when a save fails so a later unrelated save does not jump to it.
                        with self._save_lock:
                            captured._clear_pending()
                if queued is not None:
                    # Tell the child not to unlock on saved when load is about to replace the buffer.
                    result = {**result, "load_follows": True}
                _send_save(result, restore_token=prev_token if not saved else None)
                if queued is not None:
                    try:
                        self._load_after_save(captured, queued)
                    except Exception as e:
                        # The saved reply already released this save's token and told the shell a load follows,
                        # so send the error directly; it is the only frame that unlocks the shell.
                        log.exception("Editor load after save failed")
                        self.send(_reply_payload(error_frame(str(e), e)), session=captured)
            except Exception as e:
                log.exception("Editor save handler failed")
                if action != "run":
                    with self._save_lock:
                        captured._clear_pending()
                try:
                    _send_save(error_frame(str(e), e), restore_token=prev_token)
                except Exception:
                    log.exception("Editor save handler could not send the error frame")

        exc = self._run_on_main(_handle_save, "Editor save handler")
        if exc is not None:
            with self._save_lock:
                if self._save_tokens.get(token_key) is token:
                    if prev_token is not None:
                        self._save_tokens[token_key] = prev_token
                    else:
                        self._save_tokens.pop(token_key, None)
                captured._clear_pending()
            self._report_marshal_failure(
                lambda payload: self.send(_reply_payload(payload), session=captured),
                isinstance(exc, TimeoutError),
                (_("Saving the script timed out."), _("Saving the script failed.")),
                "save handler",
            )

    def _on_stop_run(self, msg: dict[str, Any]) -> None:
        state = self.resolve_incoming(msg)
        if state is None:
            return

        def _stop() -> None:
            stop = state.stop_run
            if stop is not None:
                stop()

        # Marshal to the UI thread so stop_run stays owned by the same thread as _handle_save and deliver.
        self._run_on_main(_stop, "Editor stop handler")

    def _on_close(self, msg: dict[str, Any]) -> None:
        log.info("editor_host: received closed")
        state = self.resolve_incoming(msg)
        if state is None:
            return
        # Capture generation before the stale check so a reuse between the two cannot stamp the new buffer.
        captured_gen = state.generation
        if self._is_stale_before_flush(state):
            log.info("editor_host: ignored stale closed before flush for session_id=%s", state.session_id)
            return
        captured_state = state
        captured_id = state.session_id
        captured_on_closed = state.on_closed

        def _handle_close() -> None:
            current = self.lookup(captured_id)
            # The frame named this session before a reuse or end; applying it now would tear down the live buffer.
            if current is not captured_state or captured_state.generation != captured_gen:
                log.info("editor_host: ignored stale closed for reopened or ended session_id=%s", captured_id)
                return
            try:
                if captured_on_closed is not None:
                    captured_on_closed()
            except Exception:
                log.exception("Editor on_closed failed")
            finally:
                self.end_session(captured_id, call_closed=False)

        self._run_on_main(_handle_close, "Editor close handler")

    def _on_ready(self, msg: dict[str, Any]) -> None:
        # The child's GUI loop is up; wait_for_ready may now send the first load.
        self._ready_event.set()

    def _on_flushed(self, msg: dict[str, Any]) -> None:
        # An older seq does not end the wait in progress, but it does release sessions reopened at that flush.
        self._answered_flush_seq = msg["seq"]
        if msg["seq"] != self._flush_seq:
            return
        done = self._flush_event
        if done is not None:
            done.set()

    def _incoming_handlers(self) -> dict[str, _EditorDeliver]:
        """Handler for each child-to-parent type (editor_ipc.CHILD_TO_PARENT_TYPES).

        Built per message from bound methods, so a test that patches one method
        on an instance is the method that runs.
        """
        return {
            "ready": self._on_ready,
            "flushed": self._on_flushed,
            "closed": self._on_close,
            "dirty": self._on_dirty,
            "save": self._on_save,
            "stop_run": self._on_stop_run,
            "ask_unsaved": self._on_ask_unsaved,
            **dict.fromkeys(SCRIPT_PICKER_MESSAGE_TYPES, self._on_picker),
        }

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        try:
            kind = message_type(msg)
            handler = self._incoming_handlers().get(kind)
            if handler is None:
                log.debug("Editor child message: %s", kind)
                return
            handler(msg)
        except Exception:
            log.exception("Editor incoming message dispatch failed type=%s", message_type(msg))

    def _handle_disconnect(self, session_ids: list[str]) -> None:
        """End each snapshotted session on the UI thread when the child disconnects.

        Ending by id through ``end_session`` ensures each ``on_closed`` runs at most once,
        even when a launch purge has already ended those sessions.
        """
        def _handle_close() -> None:
            for sid in session_ids:
                self.end_session(sid, call_closed=True)

        self._run_on_main(_handle_close, "Editor disconnect handler")


_PERSISTENT_EDITOR = PersistentEditor()
# After a failed window start, skip the web editor until restart or an editor/venv setting change.
# Without this, every later edit repeats the wait of up to 45 s and the error box.
_WEB_EDITOR_START_FAILED = False
# Bumped when those settings change, so a start that was already waiting cannot
# put the skip flag back after the user picked a new venv or editor.
_WEB_EDITOR_START_GEN = 0


def _mark_web_editor_start_failed() -> None:
    global _WEB_EDITOR_START_FAILED
    _WEB_EDITOR_START_FAILED = True


def clear_web_editor_start_failed() -> None:
    """Allow the web editor to launch again after an editor or venv setting change."""
    global _WEB_EDITOR_START_FAILED
    _WEB_EDITOR_START_FAILED = False


def terminate_persistent_editor() -> None:
    """End every session (on_closed runs) and force terminate the editor process."""
    _PERSISTENT_EDITOR.end_all_sessions()
    _PERSISTENT_EDITOR.terminate()


def _on_config_changed(**kwargs: Any) -> None:
    global _WEB_EDITOR_START_GEN
    key = kwargs.get("key", "")
    changed = kwargs.get("keys") or ()
    # Settings OK emits one event with key="" and the changed names in keys, so both are checked.
    venv_changed = key == "scripting.python_venv_path" or "scripting.python_venv_path" in changed
    force_changed = (
        key == "scripting.force_internal_script_editor"
        or "scripting.force_internal_script_editor" in changed
    )
    editor_changed = key == "scripting.python_editor" or "scripting.python_editor" in changed
    if not venv_changed and not force_changed and not editor_changed:
        return

    clear_web_editor_start_failed()
    _WEB_EDITOR_START_GEN += 1

    if venv_changed or editor_changed:
        # The probe checks different packages per editor (rocher only for Monaco).
        log.info("editor_host: venv path or python_editor changed, terminating background editor process")
        exe = resolve_probeable_editor_python()
        try:
            _invalidate_webview_probe(exe)
        except Exception:
            log.exception("editor_host: failed to schedule webview probe on config change")

    if force_changed:
        log.info("editor_host: scripting.force_internal_script_editor changed, terminating background editor process")

    terminate_persistent_editor()


get_event_bus().subscribe("config:changed", _on_config_changed)


def resolve_probeable_editor_python() -> str | None:
    """Return configured venv Python executable if the web editor is enabled and configured, else None."""
    if get_config("scripting.force_internal_script_editor"):
        log.debug("web editor bypassed by scripting.force_internal_script_editor")
        return None
    exe, err = resolve_editor_python()
    if not exe:
        log.debug("web editor venv python unavailable (%s)", err)
        return None
    return exe


def arm_webview_probe_at_startup() -> None:
    """Arm the webview probe on the background pool at startup if configured."""
    exe = resolve_probeable_editor_python()
    if exe is not None:
        _ensure_webview_probe(exe)


# --- Session launch ---


def monaco_editor_available() -> tuple[str | None, bool]:
    """Return (venv python exe, True) when the web editor can launch, else (exe or None, False)."""
    exe = resolve_probeable_editor_python()
    if not exe:
        return None, False
    if _WEB_EDITOR_START_FAILED:
        log.debug("monaco_editor_available: previous web editor start failed, using the built-in editor")
        return exe, False
    if _PERSISTENT_EDITOR.is_running:
        log.debug("monaco_editor_available: editor process already running, skipping probe")
        return exe, True
    cached = cached_webview_probe(exe)
    if cached is None:
        _ensure_webview_probe(exe)
        return exe, False
    if not cached[0]:
        log.debug("monaco_editor_available: webview probe failed for %s: %s", exe, cached[1][:200])
    return exe, cached[0]


def monaco_session_needs_flush() -> bool:
    """True when the running web editor window has unsaved edits, in any mode."""
    editor = _PERSISTENT_EDITOR
    if not editor.is_running:
        return False
    focused = editor.focused()
    if focused is None:
        return False
    return focused.dirty


def focused_monaco_buffer_label() -> str:
    """Short name for the unsaved-changes question (cell, script, or formula)."""
    focused = _PERSISTENT_EDITOR.focused()
    if focused is None:
        return ""
    target = focused.target
    if focused.mode == "calc_cell":
        return target.get("cell_address", "")
    if focused.mode == "run_script":
        return target.get("script_name", "")
    if focused.mode == "init_script":
        return _("the initialization script")
    if focused.mode == "latex":
        resource = target.get("resource", "")
        if resource and resource != "insert":
            return resource
        return _("the LaTeX formula")
    return target.get("resource", "")


def _dirty_blocks_replace(state: EditorSessionState) -> bool:
    """True when *state* is a live unsaved buffer the user has not discarded."""
    if not state.dirty:
        return False
    if state.extra.get(_REPLACE_CONFIRMED) is True:
        return False
    return _PERSISTENT_EDITOR.is_running


class DirtyBufferError(RuntimeError):
    """Refused to replace a live web editor buffer that still has unsaved edits."""


@main_thread_only
def confirm_unsaved_monaco_edit(ctx: Any, label: str) -> str:
    """Ask Save / Don't save / Cancel. Returns ``save``, ``discard``, or ``cancel``."""
    return confirm_unsaved_script_edit(ctx, label, log_label="confirm_unsaved_monaco_edit")


def prepare_monaco_buffer_replace(
    ctx: Any,
    load_message: dict[str, Any],
    on_save: EditorSaveCallback,
    on_closed: Callable[[], None],
) -> str:
    """Confirm or queue a save before a load replaces the focused buffer.

    Returns ``proceed`` (flush finished with nothing dirty, or the user
    discarded), ``queued`` (request_save is in flight; do not load yet), or
    ``cancel``. A second call after discard returns ``proceed`` without asking
    again. "queued" means request_save was sent; if the focused session is
    already gone, the result is "cancel" so the caller does not load.
    """
    flushed = _PERSISTENT_EDITOR.handle_waiting_messages()
    if flushed and not monaco_session_needs_flush():
        return "proceed"
    focused = _PERSISTENT_EDITOR.focused()
    if focused is None:
        return "proceed"
    if focused.extra.get(_REPLACE_CONFIRMED) is True:
        return "proceed"
    choice = confirm_unsaved_monaco_edit(ctx, focused_monaco_buffer_label())
    if choice == "cancel":
        return "cancel"
    if choice == "save":
        if not queue_save_then_load(load_message, on_save, on_closed):
            return "cancel"
        return "queued"
    focused.extra[_REPLACE_CONFIRMED] = True
    return "proceed"


def _register_load_session(
    ipc_message: dict[str, Any],
    on_save: EditorSaveCallback,
    on_closed: Callable[[], None],
) -> tuple[EditorSessionState, dict[str, Any]]:
    """Bind *ipc_message* to a session (reuse same target; replace focused if different).

    Every target holds the document's ``doc_uid``, so two documents never share a session, and a
    Run Script editor never shows Stop for another document's run. For ``run_script``, the same
    document keeps its running session for any script name.
    """
    mode = str(ipc_message.get("mode") or "calc_cell")
    target = target_from_load(ipc_message)
    ipc_message["mode"] = mode
    ipc_message["target"] = target

    existing = _PERSISTENT_EDITOR.find_by_target(mode, target)
    focused = _PERSISTENT_EDITOR.focused()
    if (
        existing is None
        and mode == "run_script"
        and focused is not None
        and focused.mode == mode
        and focused.stop_run is not None
        and focused.target.get("doc_uid") == target.get("doc_uid")
    ):
        # The same document keeps its running session for any script name, because only that
        # session's stop_run and session id can stop the run and receive its reply.
        existing = focused
    blocked = existing if existing is not None and _dirty_blocks_replace(existing) else None
    if blocked is None and existing is None and focused is not None and _dirty_blocks_replace(focused):
        blocked = focused
    if blocked is not None:
        # Dirty buffers must not be replaced silently when switching mode or target;
        # launch_monaco_editor must confirm or save first. Without this check, Run Script, init, and
        # LaTeX edits could be overwritten without on_save or on_closed.
        raise DirtyBufferError(
            f"Refusing to replace dirty Monaco session {blocked.session_id} ({blocked.mode})"
        )

    run_script_doc = ipc_message.pop("run_script_doc", None)
    ipc_message.pop("doc", None)
    # A callable cannot go on the pickle pipe.
    ipc_message.pop("_refresh", None)

    if existing is not None:
        # Mark before mutating so a leftover closed/dirty cannot land on the reused buffer.
        _PERSISTENT_EDITOR.note_session_reopened(existing)
        existing.on_save = on_save
        existing.on_closed = on_closed
        existing.target = target
        existing.mode = mode
        existing.dirty = False
        existing.generation += 1
        existing.extra.pop(_REPLACE_CONFIRMED, None)
        # Reuse makes this target current, so any queued switch is cancelled;
        # a pending load left here would be applied by a later unrelated save.
        existing._clear_pending()
        # register_session sets focus for a new session; a reused one is focused here.
        _PERSISTENT_EDITOR.focused_id = existing.session_id
        state = existing
    else:
        if focused is not None:
            # One visible buffer: switching targets ends the previous session.
            _PERSISTENT_EDITOR.end_session(focused.session_id, call_closed=True)
        state = EditorSessionState(
            session_id=uuid.uuid4().hex,
            mode=mode,
            target=target,
            on_save=on_save,
            on_closed=on_closed,
        )
        _PERSISTENT_EDITOR.register_session(state)

    # Set after the previous session ends, because end_session clears the document when the last session goes.
    _PERSISTENT_EDITOR.set_run_script_document(run_script_doc if mode == "run_script" else None)

    stamped = stamp_session(ipc_message, session_id=state.session_id, mode=mode, target=target)
    # Read this session's own stop_run rather than the per-document _monaco_run_in_flight set,
    # because only this session's stop_run cancels the run and only its session_id receives the completion frame.
    stamped["run_in_flight"] = state.stop_run is not None
    return state, stamped


def _refresh_load(load: dict[str, Any]) -> dict[str, Any]:
    """Re-read stored text for a load that was built before a save or unsaved-changes question.

    An old copy would replace text stored since. ``run_script`` re-reads the selected
    script here. A ``calc_cell`` load carries ``_refresh`` because this module
    does not own the cell.
    """
    refresh = load.get("_refresh")
    if callable(refresh):
        load = cast("dict[str, Any]", refresh(load))
    if load.get("mode") != "run_script":
        return load
    doc = load.get("run_script_doc")
    name, code = resolve_run_script_selection(
        doc, build_xdl_script_picker_state(doc, get_user_scripts())
    )
    return {**load, "code": code, "selected_script_name": name, "script_name": name}


def _activate_load(
    ipc_message: dict[str, Any],
    on_save: EditorSaveCallback,
    on_closed: Callable[[], None],
) -> EditorSessionState:
    """Register or reuse a session and send ``load`` (process already up)."""
    state, stamped = _register_load_session(ipc_message, on_save, on_closed)
    _PERSISTENT_EDITOR.send(stamped, session=state)
    return state


def queue_save_then_load(
    load_message: dict[str, Any],
    on_save: EditorSaveCallback,
    on_closed: Callable[[], None],
) -> bool:
    """Ask the web editor to save the current buffer, then load *load_message*."""
    focused = _PERSISTENT_EDITOR.focused()
    if focused is None:
        return False
    # Only enrich on this path. launch_monaco_editor has not attached ui yet.
    focused.pending_load = enrich_monaco_load_message(dict(load_message))
    focused.pending_on_save = on_save
    focused.pending_on_closed = on_closed
    try:
        _PERSISTENT_EDITOR.send({"type": "request_save"}, session=focused)
        return True
    except Exception:
        # The queued load must not fire on a later unrelated save when the
        # request never reached the child.
        focused._clear_pending()
        raise


def launch_monaco_editor(
    ctx: Any,
    *,
    exe: str,
    load_message: dict[str, Any],
    on_save: EditorSaveCallback,
    on_closed: Callable[[], None] | None = None,
) -> bool:
    """Start or reuse the web editor child and send *load_message*.

    Returns True when the editor matches the request: the load was sent, the
    user kept the current buffer, a save-then-load was queued, or a later
    command loaded during this call's start (this call's content was not
    loaded). Returns False only when the child failed to start or the load
    could not be sent; when this call waited on another command's start that
    failed, it returns False with no error box and no skip flag.
    A failed start of a child this call spawned also makes
    ``monaco_editor_available`` return False until restart or an editor/venv
    setting change. A load failure on a reused window, or a start whose wait
    overlapped such a setting change, leaves the next open free to try again.
    """
    title = product_display_name(ctx)
    # None until this call spawns; a reused window never records a start attempt.
    attempt: int | None = None

    def _launch_fail(summary: str, report_title: str, detail: str = "") -> bool:
        # The box is one sentence; stderr and tracebacks stay in the log and Report bug.
        if detail:
            log.error("%s\n%s", summary, detail)
        else:
            log.error("%s", summary)
        if attempt is not None and attempt == _WEB_EDITOR_START_GEN:
            _mark_web_editor_start_failed()
        msgbox_with_report(ctx, title, summary, reportable=True, report_title=report_title, report_extra=detail)
        return False

    _PERSISTENT_EDITOR.ctx = ctx
    # ui is attached once, after the unsaved-changes gate (queue_save_then_load enriches its own copy).
    ipc_message = dict(load_message)
    closed_handler = on_closed if on_closed is not None else (lambda: None)

    # Unless the caller supplied one, compute the theme for every load so switching cells or reopening picks up a LibreOffice theme change.
    if "theme" not in ipc_message:
        # run_script_doc stays on the message until _register_load_session, so Cancel or a failed launch never retargets or pins the picker document.
        doc_for_theme = ipc_message.get("doc") or ipc_message.get("run_script_doc")
        ipc_message["theme"] = get_monaco_theme_info(doc=doc_for_theme, ctx=ctx)
        log.debug("editor_host: chosen theme: %s", ipc_message["theme"])

    # One gate covers cell, Run Script, init script and LaTeX: the user is asked before any load replaces a dirty buffer.
    # Cancel and queued save return before the dead-session purge and the
    # load. Discard is marked on the session so _register_load_session may
    # replace it.
    decision = prepare_monaco_buffer_replace(ctx, ipc_message, on_save, closed_handler)
    if decision != "proceed":
        return True

    if _PERSISTENT_EDITOR.is_running:
        if _PERSISTENT_EDITOR.is_starting:
            # This command runs inside the spawner's pump and waits for that same start.
            # This wait cannot pump (process_events_to_idle skips a nested pump in vcl_pumping.py),
            # so LibreOffice does not repaint until ready, the child's exit, or the spawner's
            # deadline; cleanup, the skip flag, and the error box stay with the spawner.
            log.info("editor_host: waiting for starting editor background process")
            if not _PERSISTENT_EDITOR.wait_for_ready(ctx, timeout_sec=_PERSISTENT_EDITOR.start_wait_remaining()):
                log.info("editor_host: editor start failed while waiting; falling back to the built-in editor")
                return False
        else:
            log.info("editor_host: reusing running editor background process")
    else:
        # End the dead child's buffers before spawning so the same target cannot reuse their
        # session id (which the late disconnect handler would then end under the new child),
        # and kill and reap what remains of the old process tree.
        terminate_persistent_editor()
        log.info("editor_host: spawning new editor background process")
        attempt = _WEB_EDITOR_START_GEN
        try:
            proc = spawn_editor_process(exe)
        except OSError as e:
            return _launch_fail(_("Could not start the Python editor."), "Python editor spawn failed", failure_detail(exc=e))

        _PERSISTENT_EDITOR.start(proc)
        _PERSISTENT_EDITOR.begin_start(proc, timeout_sec=45.0)
        try:
            ready = _PERSISTENT_EDITOR.wait_for_ready(ctx, timeout_sec=_PERSISTENT_EDITOR.start_wait_remaining())
        finally:
            _PERSISTENT_EDITOR.end_start(proc)

        if not ready:
            detail = _PERSISTENT_EDITOR.read_stderr_tail()
            # terminate_persistent_editor ends the sessions and kills the child;
            # a live child with no session would make the next open skip wait_for_ready.
            terminate_persistent_editor()
            return _launch_fail(_("The Python editor window did not start."), "Python editor did not start", detail)

        # Finite pre-warm, same as the native script dialog; the shared daemon pool
        # is for this; dedicated=True is for servers, pipe drains, and jobs another
        # thread joins.
        run_in_background(warm_venv_worker, name="warm-venv-worker", dedicated=False)

    if not _PERSISTENT_EDITOR.is_running:
        detail = _PERSISTENT_EDITOR.read_stderr_tail()
        return _launch_fail(_("The Python editor exited before it could load your code."), "Python editor exited early", detail)

    if attempt is not None and _PERSISTENT_EDITOR.focused() is not None:
        # terminate_persistent_editor() above ended every session, so a session here means a later
        # edit command waited on this start and has already loaded its content.
        return True

    # Re-read stored text before _activate_load ends the old session, and outside the
    # IPC try block so a read failure leaves an open session untouched.
    try:
        ipc_message = _refresh_load(ipc_message)
    except Exception:
        focused = _PERSISTENT_EDITOR.focused()
        if focused is None:
            terminate_persistent_editor()
        else:
            # The buffer was not replaced, so a later open must ask about unsaved edits again.
            focused.extra.pop(_REPLACE_CONFIRMED, None)
        raise

    try:
        ipc_message = enrich_monaco_load_message(ipc_message)
        _activate_load(ipc_message, on_save, closed_handler)
    except DirtyBufferError:
        # The confirm gate should have queued, cancelled, or marked discard.
        # Killing the child here would throw away the buffer we just refused
        # to replace.
        log.error("editor_host: refused to replace a dirty editor buffer")
        return True
    except Exception as e:
        ipc_detail = "\n\n".join(filter(None, [_PERSISTENT_EDITOR.read_stderr_tail(), exception_traceback(e)]))
        # Same as the ready-timeout path: a live child with no session makes
        # the next open skip the webview probe.
        terminate_persistent_editor()
        return _launch_fail(_("Could not talk to the Python editor."), "Python editor IPC failed", ipc_detail)

    return True
