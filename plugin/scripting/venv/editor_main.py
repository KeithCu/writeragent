#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Web Python editor child process (CodeMirror or Monaco in pywebview; runs in the user venv, not inside LibreOffice)."""

from __future__ import annotations

import contextlib
import json
import logging
import mimetypes
import os
import queue
import sys
import threading
import time
import traceback
from typing import Any, IO, NoReturn

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

_ipc_stream: IO[bytes] = sys.stdout.buffer


def _bootstrap_plugin_import_path() -> None:
    """Ensure the directory that contains the ``plugin`` package is on sys.path."""
    candidates = [
        os.path.join(_SCRIPT_DIR, "..", "..", ".."),
        os.path.join(_SCRIPT_DIR, "..", "..", "..", ".."),
    ]
    for raw in candidates:
        root = os.path.abspath(raw)
        if os.path.isdir(os.path.join(root, "plugin")) and root not in sys.path:
            sys.path.insert(0, root)
            break
    # Running as a script puts plugin/scripting/venv at sys.path[0], which could shadow venv packages.
    if _SCRIPT_DIR in sys.path:
        sys.path.remove(_SCRIPT_DIR)


def _fatal(msg: str, *, exc: BaseException | None = None) -> NoReturn:
    print(msg, file=sys.stderr, flush=True)
    if exc is not None:
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
    raise SystemExit(1)


log = logging.getLogger(__name__)

_bootstrap_plugin_import_path()

try:
    from plugin.framework.uno_bootstrap import register_alias_importer
    from plugin.scripting.sandbox_imports import install_alias_authorizer

    register_alias_importer()
    install_alias_authorizer()
except Exception as e:
    log.warning("Could not register alias importer in editor child process: %s", e)

_ASSETS_DIR = os.path.normpath(
    os.path.join(_SCRIPT_DIR, "..", "..", "contrib", "scripting", "assets", "editor")
)
try:
    from plugin.framework.ipc import claim_ipc_channel
    from plugin.scripting.editor_ipc import (
        CHILD_TO_PARENT_TYPES,
        EDITOR_DEFAULT_TITLE,
        PARENT_TO_CHILD_TYPES,
        message_type,
        normalize_target,
        read_message,
        session_id_of,
        stamp_session,
        write_message,
    )
    from plugin.scripting.venv.venv_sandbox import apply_auto_imports
except ImportError as e:
    _fatal(f"editor_main: cannot import plugin.scripting dependencies ({e}). sys.path={sys.path!r}", exc=e)

# jedi is optional: without it the editor runs with no autocomplete.
try:
    import jedi  # type: ignore
except ImportError:
    jedi = None


class JediSession:
    """Manages the persistent jedi.Environment for sub-10ms completions."""

    def __init__(self) -> None:
        self._env: Any = None
        if jedi is None:
            log.warning("jedi is not installed in the current Python environment")
            return

        try:
            self._env = jedi.create_environment(sys.executable)
            log.info("Successfully created persistent Jedi environment for %s", sys.executable)
        except Exception as e:
            log.warning("Could not create persistent Jedi environment, falling back to default: %s", e)

    def get_completions(self, code: str, line: int, column: int) -> dict[str, Any]:
        if jedi is None:
            return {"items": []}

        try:
            code, lines_added = apply_auto_imports(code)
            target_line = line + lines_added
            col_idx = max(0, column - 1)

            script = jedi.Script(code, environment=self._env)
            completions = script.complete(target_line, col_idx)

            items = []
            for idx, comp in enumerate(completions):
                doc = ""
                if idx < 20:
                    with contextlib.suppress(Exception):
                        doc = comp.docstring()

                items.append({
                    "label": comp.name,
                    "kind": comp.type,
                    "insertText": comp.name,
                    "detail": comp.description or "",
                    "documentation": doc or "",
                })

            return {"items": items}
        except Exception:
            log.exception("Jedi completions failed")
            return {"items": []}


class EditorSession:
    """Session identity and child process lifecycle under a single lock.

    The pipe reader stores the id from the latest ``load``. Messages the page
    sends carry that page's id through ``_write_parent``; ``ready``, ``flushed``,
    and a window-close ``closed`` stamp this stored id. Guarantees load,
    closed-stamping, and window destruction coordinate atomically without
    cross-lock races between pipe reader and GUI thread.
    """

    def __init__(self) -> None:
        self.lock: threading.Lock = threading.Lock()
        self.session_id: str = ""
        self.mode: str = ""
        self.target: dict[str, str] = {}
        self.closed_for: str | None = None
        self.shutting_down: bool = False
        self.gui_loop_entered: bool = False
        self.ready_sent: bool = False
        self.window: Any = None

    def _remember_locked(self, msg: dict[str, Any]) -> None:
        sid = session_id_of(msg)
        mode = str(msg.get("mode") or "")
        raw_target = msg.get("target")
        new_target = normalize_target(raw_target) if isinstance(raw_target, dict) else None
        if sid:
            self.session_id = sid
        if mode:
            self.mode = mode
        if new_target is not None:
            self.target = new_target

    def load(self, msg: dict[str, Any]) -> None:
        """Update session identity and clear closed_for in one lock hold so closed() sees the old pair or the new one, never a mix."""
        with self.lock:
            self._remember_locked(msg)
            self.closed_for = None

    def closed(self, expected_id: str = "") -> dict[str, Any] | None:
        """Return stamped closed message payload if not already closed for current session.

        When *expected_id* is set, a load that replaced the session under this
        lock leaves the newer id alone and returns None.
        """
        with self.lock:
            if expected_id and expected_id != self.session_id:
                return None
            if self.closed_for == self.session_id:
                return None
            self.closed_for = self.session_id
            return stamp_session(
                {"type": "closed"},
                session_id=self.session_id,
                mode=self.mode,
                target=dict(self.target),
            )

    def shutdown(self) -> Any | None:
        """Mark shutting down; return window to destroy if GUI loop was entered."""
        with self.lock:
            self.shutting_down = True
            if self.gui_loop_entered:
                return self.window
            return None

    def claim_gui_loop(self) -> bool:
        with self.lock:
            if self.shutting_down:
                return False
            self.gui_loop_entered = True
            return True

    def mark_ready(self) -> bool:
        with self.lock:
            if self.ready_sent:
                return False
            self.ready_sent = True
            return True

    def stamp(self, message: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            return stamp_session(
                message,
                session_id=self.session_id,
                mode=self.mode,
                target=dict(self.target),
            )


session = EditorSession()
_ui_queue: queue.Queue[dict[str, Any]] = queue.Queue()
_stdout_lock = threading.Lock()
_JEDI_CALL_TIMEOUT_SEC = 5.0


def _js_str(value: Any) -> str:
    return "" if value is None else str(value)


def _emit(message: dict[str, Any]) -> None:
    with _stdout_lock:
        write_message(_ipc_stream, message)


def _stamp_parent_message(
    message: dict[str, Any],
    session_id: str = "",
    mode: str = "",
    target: Any = None,
) -> dict[str, Any]:
    kind = message_type(message)
    # Child-side twin of PersistentEditor.send's check; the message is still sent.
    if kind not in CHILD_TO_PARENT_TYPES:
        log.warning("editor_main: type %s is not handled by the host", kind)
    if kind and kind != "ready":
        if session_id:
            return stamp_session(
                message,
                session_id=session_id,
                mode=mode,
                target=target if isinstance(target, dict) else None,
            )
        return session.stamp(message)
    return message


def _write_parent(
    message: dict[str, Any],
    session_id: str = "",
    mode: str = "",
    target: Any = None,
) -> None:
    """Write *message* to LibreOffice, stamped with a session id.

    A page call passes the id the window is showing. An empty *session_id*
    stamps the child's current session (``ready`` is left unstamped).
    """
    _emit(_stamp_parent_message(message, session_id=session_id, mode=mode, target=target))


def _send_ready_once() -> None:
    """Tell LibreOffice the GUI is up and stdin is ready for ``load`` messages."""
    if session.mark_ready():
        _write_parent({"type": "ready"})
        log.info("editor_main: sent ready")


def _send_closed_once() -> None:
    """Tell LibreOffice the editor session ended (Cancel, WM close, or process exit)."""
    payload = session.closed()
    if payload is not None:
        try:
            _emit(payload)
            log.info("editor_main: sent closed")
        except Exception:
            log.debug("editor_main: closed write failed", exc_info=True)


def _pipe_reader_loop(stdin: IO[bytes]) -> None:
    try:
        while True:
            with session.lock:
                if session.shutting_down:
                    break
            msg = read_message(stdin)
            if msg is None:
                break
            kind = message_type(msg)
            # Queue for poll_messages. Do not call evaluate_js here: this thread
            # is the stdin reader, and evaluate_js deadlocks GTK / WebView2.
            # editor_shell.js feeds polled messages into
            # handleScriptsManagerMessage, so a direct call also applied load twice.
            if kind == "flush":
                # Reply on this pipe so flushed sits behind every message the
                # window already sent; the host waits for it before opening.
                _write_parent({"type": "flushed", "seq": msg.get("seq")})
            elif kind in PARENT_TO_CHILD_TYPES:
                if kind == "load":
                    session.load(msg)
                _ui_queue.put(msg)
            elif kind == "closed":
                break
    except Exception:
        # A bad length desynchronizes the one pipe shared by every session,
        # and truncation already returns None and takes the same exit.
        log.exception("Editor pipe reader failed")
    finally:
        win_to_destroy = session.shutdown()
        log.info("editor_main: stdin reader finished; destroying window to exit event loop")
        if win_to_destroy is not None:
            with contextlib.suppress(Exception):  # Window may already be gone.
                win_to_destroy.destroy()


class EditorApi:
    """JS API exposed via pywebview (runs on the GUI thread)."""

    def __init__(self) -> None:
        self._jedi: JediSession | None = None
        self._jedi_thread: threading.Thread | None = None
        self._jedi_started: float = 0.0
        self._jedi_lock: threading.Lock = threading.Lock()
        self._completion_gen: int = 0
        self._dirty_seq: int = 0

    def poll_messages(self) -> list[dict[str, Any]]:
        batch: list[dict[str, Any]] = []
        while True:
            try:
                msg = _ui_queue.get_nowait()
            except queue.Empty:
                break
            batch.append(msg)
            if msg.get("type") == "load":
                # The stdin reader already applied this load to the session
                # before queueing it. Applying it again here would clear a
                # closed_for set by a close that arrived in between.
                log.info("editor_main: poll_messages received load; showing window")
                try:
                    if session.window is not None:
                        title = msg.get("title")
                        if title:
                            session.window.title = title
                        with contextlib.suppress(Exception):
                            session.window.restore()
                        session.window.show()
                        if hasattr(session.window, "on_top"):
                            with contextlib.suppress(Exception):
                                session.window.on_top = True
                                session.window.on_top = False
                        with contextlib.suppress(Exception):
                            session.window.focus()
                except Exception:
                    log.exception("editor_main: failed to show window on load")
        return batch

    def is_jedi_available(self) -> bool:
        return jedi is not None

    def _bump_completion_gen(self) -> int:
        # Overlapping API calls must not share a generation.
        with self._jedi_lock:
            self._completion_gen += 1
            return self._completion_gen

    def _run_completion(self, code: str, line: int, column: int, gen: int) -> dict[str, Any] | None:
        # Jedi completions run on a daemon thread so a hung worker does not block later requests or keep the editor process alive at exit.
        if jedi is None:
            return {"items": []}

        with self._jedi_lock:
            if self._jedi_thread is not None and self._jedi_thread.is_alive():
                if time.monotonic() - self._jedi_started < _JEDI_CALL_TIMEOUT_SEC:
                    return None
                self._jedi = None

            session = self._jedi
            done = threading.Event()
            box: dict[str, Any] = {}

            def _run(expected: Any, worker_gen: int) -> None:
                try:
                    if worker_gen != self._completion_gen:
                        box["result"] = {"items": []}
                        return
                    if expected is None:
                        active = JediSession()
                        with self._jedi_lock:
                            if self._jedi_thread is threading.current_thread():
                                self._jedi = active
                            else:
                                return
                    else:
                        active = expected
                    box["result"] = active.get_completions(code, line, column)
                finally:
                    done.set()

            worker = threading.Thread(target=_run, args=(session, gen), name="jedi", daemon=True)
            self._jedi_thread = worker
            self._jedi_started = time.monotonic()
            worker.start()

        if not done.wait(_JEDI_CALL_TIMEOUT_SEC):
            log.warning("Jedi completion timed out after %s s", _JEDI_CALL_TIMEOUT_SEC)
            return {"items": []}

        # worker.join() after done.wait() so the next completion does not see a still-alive _jedi_thread during unwind.
        worker.join()

        return box.get("result", {"items": []})

    def get_completions(self, code: str, line: int, column: int) -> dict[str, Any]:
        gen = self._bump_completion_gen()
        outcome = self._run_completion(code, line, column, gen)
        if outcome is None or gen != self._completion_gen:
            return {"items": []}
        return outcome

    def notify_dirty(
        self,
        dirty: bool = True,
        session_id: str = "",
        mode: str = "",
        target: Any = None,
        seq: int | None = None,
    ) -> None:
        payload = _stamp_parent_message(
            {"type": "dirty", "dirty": bool(dirty)},
            session_id=session_id,
            mode=mode,
            target=target,
        )
        # pywebview runs each JS API call on its own thread. Checking seq under
        # _stdout_lock keeps an older clean from landing on the pipe after a later edit.
        with _stdout_lock:
            if seq is not None:
                if seq <= self._dirty_seq:
                    return
                self._dirty_seq = seq
            write_message(_ipc_stream, payload)

    def notify_save(
        self,
        code: str,
        save_as_plain: bool = False,
        data_binding: str = "",
        action: str = "cell_save",
        session_id: str = "",
        mode: str = "",
        target: Any = None,
        script_name: str | None = None,
        request: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "save",
            "code": _js_str(code),
            "save_as_plain": bool(save_as_plain),
            "data_binding": _js_str(data_binding),
        }
        if action and action != "cell_save":
            payload["action"] = action
        if script_name is not None:
            payload["script_name"] = _js_str(script_name)
        if request is not None:
            payload["request"] = request
        _write_parent(payload, session_id=session_id, mode=mode, target=target)

    def notify_run(
        self,
        code: str,
        session_id: str = "",
        mode: str = "",
        target: Any = None,
        script_name: str | None = None,
    ) -> None:
        self.notify_save(code, action="run", session_id=session_id, mode=mode, target=target, script_name=script_name)

    def notify_stop_run(self, session_id: str = "", mode: str = "", target: Any = None) -> None:
        _write_parent({"type": "stop_run"}, session_id=session_id, mode=mode, target=target)

    def notify_save_script(
        self,
        code: str,
        session_id: str = "",
        mode: str = "",
        target: Any = None,
        script_name: str | None = None,
        request: int | None = None,
    ) -> None:
        self.notify_save(
            code,
            action="save",
            session_id=session_id,
            mode=mode,
            target=target,
            script_name=script_name,
            request=request,
        )

    def request_scripts(self, session_id: str = "") -> None:
        _write_parent({"type": "request_scripts"}, session_id=session_id)

    def save_script(
        self,
        name: str,
        code: str,
        origin: str = "user",
        requested: bool = False,
        session_id: str = "",
        request: int | None = None,
    ) -> None:
        _write_parent(
            {
                "type": "save_script",
                "name": name,
                "code": code,
                "origin": origin,
                "requested": bool(requested),
                "request": request,
            },
            session_id=session_id,
        )

    def delete_script(
        self,
        name: str,
        origin: str = "user",
        session_id: str = "",
        request: int | None = None,
    ) -> None:
        _write_parent(
            {"type": "delete_script", "name": name, "origin": origin, "request": request},
            session_id=session_id,
        )

    def select_script(self, name: str, session_id: str = "") -> None:
        _write_parent({"type": "select_script", "name": _js_str(name)}, session_id=session_id)

    def ask_unsaved(self, name: str, session_id: str = "") -> None:
        _write_parent({"type": "ask_unsaved", "name": _js_str(name)}, session_id=session_id)

    def notify_cancel(self, session_id: str = "") -> None:
        # A Close click for a buffer the pipe reader has already replaced must
        # not hide the window or end the newer session. The id check lives
        # inside closed() so a load cannot land between the check and the stamp.
        payload = session.closed(session_id)
        if payload is None:
            return
        log.info("editor_main: notify_cancel called; hiding window")
        try:
            _emit(payload)
            log.info("editor_main: sent closed")
        except Exception:
            log.debug("editor_main: closed write failed", exc_info=True)
        with contextlib.suppress(Exception):
            if session.window is not None:
                session.window.hide()


def _handle_window_closing() -> bool:
    """Hides the window instead of closing/destroying it, notifying the parent."""
    # Return True while shutting down so the window can be destroyed. False
    # cancels close and leaves the editor process running after stdin EOF.
    with session.lock:
        shutting_down = session.shutting_down
    if shutting_down:
        return True
    log.info("editor_main: intercepting window close. Hiding window instead.")
    _send_closed_once()
    with contextlib.suppress(Exception):
        if session.window is not None:
            session.window.hide()
    return False  # Aborts standard window close/destruction


def _bind_window_events(window: Any) -> None:
    """Fire ``ready`` after show; ``closed`` when the user closes the window (WM X button)."""
    events = getattr(window, "events", None)
    if events is None:
        return
    for name, handler in (
        ("closing", _handle_window_closing),
        ("closed", _send_closed_once),
    ):
        ev = getattr(events, name, None)
        if ev is None:
            continue
        try:
            ev += handler
            log.info("editor_main: hooked window.events.%s", name)
        except Exception:
            log.debug("editor_main: could not hook events.%s", name, exc_info=True)
    for name in ("loaded", "shown"):
        ev = getattr(events, name, None)
        if ev is None:
            continue
        try:
            ev += _send_ready_once
            log.info("editor_main: hooked window.events.%s for ready", name)
            return
        except Exception:
            log.debug("editor_main: could not hook events.%s", name, exc_info=True)


def static_asset_path(url_path: str, assets: str, rocher_root: str) -> str | None:
    """Map a request path to a file, or None.

    Reject ``..`` and absolute segments under ``/vs/`` so static assets cannot escape the rocher root.
    """
    if url_path in ("/", "/index.html"):
        return os.path.join(assets, "index.html")
    if url_path in (
        "/editor_shell.js",
        "/backend_monaco.js",
        "/backend_cm6.js",
        "/cm6/cm6.bundle.js",
        "/scripts_manager.js",
        "/style.css",
    ):
        rel = url_path.lstrip("/").replace("/", os.sep)
        return os.path.join(assets, rel)
    if not url_path.startswith("/vs/"):
        return None
    # ImportError passes an empty root. realpath("") is the cwd, which would
    # serve files outside the Monaco tree.
    if not rocher_root:
        return None
    root = os.path.realpath(rocher_root)
    raw_suffix = url_path[4:]
    # `/vs//etc/passwd` makes path[4:] absolute, so os.path.join drops the
    # rocher root. Refuse that form instead of re-rooting it under Monaco.
    # On Windows (3.13+) isabs("/etc/passwd") is False (no drive), so check
    # for a leading separator too.
    if raw_suffix.startswith(("/", "\\")) or os.path.isabs(raw_suffix):
        return None
    # The empty suffix is the rocher directory and only files are served.
    if not raw_suffix:
        return None
    candidate = os.path.realpath(os.path.normpath(os.path.join(root, raw_suffix)))
    try:
        if os.path.commonpath([candidate, root]) != root:
            return None
    except ValueError:
        return None
    return candidate


try:
    import rocher  # type: ignore[import-untyped]
    _ROCHER_ROOT: str = rocher.path()
except ImportError:
    _ROCHER_ROOT = ""


def _assets_dir() -> str:
    return os.path.abspath(os.environ.get("WRITERAGENT_EDITOR_ASSETS", _ASSETS_DIR))


def selected_backend() -> str:
    """Editor chosen by the host (scripting.python_editor) via WRITERAGENT_EDITOR_BACKEND."""
    return "monaco" if os.environ.get("WRITERAGENT_EDITOR_BACKEND") == "monaco" else "codemirror"


def wsgi_app(environ: dict[str, Any], start_response: Any) -> list[bytes]:
    path = environ.get("PATH_INFO", "")
    if path == "/editor_config.js":
        # index.html loads this before editor_shell.js.
        body = f"window.WA_EDITOR_BACKEND = {json.dumps(selected_backend())};\n".encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/javascript"), ("Content-Length", str(len(body)))])
        return [body]
    assets = _assets_dir()
    filepath = static_asset_path(path, assets, _ROCHER_ROOT)

    if filepath is not None and os.path.isfile(filepath):
        mime = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
        try:
            with open(filepath, "rb") as f:
                content = f.read()
            start_response("200 OK", [("Content-Type", mime), ("Content-Length", str(len(content)))])
            return [content]
        except Exception as e:
            log.exception("editor_main: failed to serve %s", filepath)
            start_response("500 Internal Server Error", [("Content-Type", "text/plain")])
            return [str(e).encode("utf-8")]
    start_response("404 Not Found", [("Content-Type", "text/plain")])
    return [b"Not Found"]


def main() -> None:
    global _ipc_stream
    _ipc_stream = claim_ipc_channel()

    logging.basicConfig(level=logging.INFO)
    assets = _assets_dir()
    index_html = os.path.join(assets, "index.html")
    if not os.path.isfile(index_html):
        _fatal(f"Editor assets not found: {index_html}")

    if selected_backend() == "codemirror":
        # CodeMirror ships in the extension, so rocher is not needed.
        for name in ("backend_cm6.js", os.path.join("cm6", "cm6.bundle.js")):
            if not os.path.isfile(os.path.join(assets, name)):
                _fatal(f"CodeMirror assets not found: {os.path.join(assets, name)}")
    else:
        # editor_shell.js loads vs/loader.js, which wsgi_app serves from _ROCHER_ROOT.
        # Without it the window never shows, so fail where the host shows stderr.
        loader_js = os.path.join(_ROCHER_ROOT, "loader.js")
        if not _ROCHER_ROOT or not os.path.isfile(loader_js):
            _fatal(
                f"Monaco assets not found: {loader_js} "
                "(install the 'rocher' package in the configured venv)"
            )

    try:
        import webview  # type: ignore[import-untyped]
    except ImportError as e:
        _fatal(f"pywebview is not installed in this interpreter: {e}", exc=e)

    api = EditorApi()
    log.info("editor_main: assets=%s index=%s argv0=%s", assets, index_html, sys.argv[0])
    print(f"editor_main: serving {index_html} via WSGI app", file=sys.stderr, flush=True)
    try:
        session.window = webview.create_window(
            EDITOR_DEFAULT_TITLE, url=wsgi_app, width=900, height=640, js_api=api, hidden=True
        )
    except Exception as e:
        _fatal(f"webview.create_window failed: {e}", exc=e)

    _bind_window_events(session.window)

    # Listen for parent messages after window and API events are set up.
    threading.Thread(target=_pipe_reader_loop, args=(sys.stdin.buffer,), name="editor-stdin-reader", daemon=True).start()

    start_kw: dict[str, Any] = {"debug": False, "http_server": True}
    gui = os.environ.get("WRITERAGENT_PYWEBVIEW_GUI", "").strip()
    if gui:
        start_kw["gui"] = gui

    try:
        if not session.claim_gui_loop():
            log.info("editor_main: stdin closed before the GUI loop; not calling webview.start")
            return
        webview.start(**start_kw)
    except Exception as e:
        _fatal(f"webview.start failed: {e}", exc=e)
    finally:
        _send_closed_once()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(1) from None
