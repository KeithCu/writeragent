# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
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
"""Runtime guard for UNO main-thread affinity (Layer A).

On by default in non-release bundles (dev-deploy, ``make build``). Release OXT
bundles replace this module with a no-op stub. Opt out in dev:
``WRITERAGENT_UNO_THREAD_GUARD=0``.

When active:
- Calls to guarded UNO sources from a background thread raise immediately
  with a stack trace naming the offending call and (if tagged) the worker task.
- Returned PyUNO objects are wrapped in a transparent proxy that asserts on
  every subsequent access/call, so arbitrary object-graph walks are covered
  with zero per-site annotations.

When inactive, violations log a warning with full stack (no crash).

See docs/framework/uno-thread-safety.md (Layer A).

Concurrency: each background job is tagged with a name in
**thread-local** storage when ``run_in_background`` starts, so a
violation message can say ``run_search`` instead of a reused pool thread
name. ``_violation_ui_lock`` guards ``_violation_dialog_open`` so only
one process-wide violation dialog can be open at a time; further
violations are logged until the dialog returns. This module
**detects** wrong-thread UNO access; it does not move work to the UI
thread — use ``MainThread`` / ``main.call`` for that.
Untagged ``_DummyThread`` is LO dispatch; a background-task tag overrides it.
"""

from __future__ import annotations

import functools
import os
import threading
import traceback
import logging
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from collections.abc import Callable

from plugin.framework.i18n import _

log = logging.getLogger("writeragent.threadguard")

# Non-release bundles ship this full module with guard on by default.
# Release bundles replace this file with a stub (GUARD_ON = False).
# Opt out in dev: WRITERAGENT_UNO_THREAD_GUARD=0
GUARD_ON = os.environ.get("WRITERAGENT_UNO_THREAD_GUARD", "1") == "1"
THREAD_VIOLATION_MARK = "UNO thread violation"

# Thread-local storage for background task identity (set at birth in run_in_background).
_bg = threading.local()

# Thread-local storage for synchronous host/bridge dispatch context (Yellow context).
# When active on a non-main thread, main.call must refuse immediately
# to prevent lock inversion deadlocks against the waiting main thread (#402).
_sync_host = threading.local()


class sync_host_dispatch:  # Named like a function: callers write ``with sync_host_dispatch():``.
    """Mark the calling thread as executing within a synchronous host/bridge dispatch (Yellow context).

    While in this context off the main thread, blocking operations that wait on the
    LibreOffice main thread (such as main.call) will immediately raise
    RuntimeError rather than deadlocking for 30s.

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _prev: bool

    def __init__(self) -> None:
        self._prev = False

    def __enter__(self) -> None:
        self._prev = getattr(_sync_host, "active", False)
        _sync_host.active = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        _sync_host.active = self._prev


def in_sync_host_dispatch() -> bool:
    """Return True if the current thread is executing within a synchronous host dispatch."""
    return getattr(_sync_host, "active", False)


# In dev builds untagged Dummy-N is current so LO status/dispatch upcalls run inline.
UNTAGGED_DUMMY_IS_CURRENT = True
# Dev marker present only in development checkouts; stripped release stub lacks this.
DEV_GUARD = True


# In-flight violation dialog flag. Only one process-wide violation dialog may be
# open at a time; further violations are logged until that dialog returns.
_violation_dialog_open: bool = False
_violation_ui_lock = threading.Lock()
_thread_violation_ui: Callable[[Any, str, str], None] | None = None


def set_thread_violation_ui(fn: Callable[[Any, str, str], None] | None) -> None:
    """Register UI callback for thread violations; ``None`` clears."""
    global _thread_violation_ui
    _thread_violation_ui = fn


def set_background_task(name: str | None) -> None:
    """Tag the current thread as a background worker task (for better diagnostics).

    Pass None to clear the task name when a pooled worker finishes so the next
    job is not blamed under a stale task id. It does not arm another dialog.
    """
    _bg.task_name = name


def get_background_task_name() -> str | None:
    return getattr(_bg, "task_name", None)


class background_if_dummy_thread:  # Named like a function: callers write ``with background_if_dummy_thread(name):``.
    """Tag a PyUNO Dummy carrier so ``main.is_current()`` stays false.

    A ``threading.Thread``, the Python main thread, and the designated
    pump thread are unchanged. Call this at LO entry points whose body
    must keep marshaling (proofreading PE2I, ``=PY()`` / ``=PROMPT()``).

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _name: str
    _prev: str | None
    _active: bool

    def __init__(self, name: str) -> None:
        self._name = name
        self._prev = None
        self._active = False

    def __enter__(self) -> None:
        if isinstance(threading.current_thread(), threading._DummyThread):
            self._prev = get_background_task_name()
            set_background_task(self._name)
            self._active = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if self._active:
            set_background_task(self._prev)


def _notify_thread_violation(msg: str) -> None:
    """Log always; post one dialog except under test_inline; the post is unscoped so Stop cannot drop it."""
    log.error(msg, stack_info=True)
    # Cycle: queue_executor imports thread_guard at module top.
    from plugin.framework.queue_executor import Policy, main

    if main.policy is Policy.test_inline:
        return
    # Capture full stack trace for display
    stack_trace = "".join(traceback.format_stack())
    full_msg = f"{msg}\n\nStack trace:\n{stack_trace}"
    # Marshal bootstrap (_get_async_callback) holds MainThread._init_lock.
    # A blocking call() from here deadlocks if the UI thread is waiting or if
    # the calling thread was dispatched synchronously from an external UNO call (#402).
    # Only post asynchronously when AsyncCallback is available; never block the worker.
    if not main.is_marshal_ready():
        return

    # Only one violation dialog is shown at a time.
    global _violation_dialog_open
    with _violation_ui_lock:
        if _violation_dialog_open:
            return
        _violation_dialog_open = True

    def _show_popup() -> None:
        try:
            # Cycle: uno_context imports thread_guard at module top.
            from plugin.framework.uno_context import get_ctx

            ui = _thread_violation_ui
            if ui is None:
                log.error("thread-violation UI is not registered")
                return
            # nosemgrep: uno-off-main-thread
            ui(get_ctx(), _("UNO Thread Violation"), full_msg)
        except Exception:
            log.exception("Failed to show thread violation message box")
        finally:
            global _violation_dialog_open
            with _violation_ui_lock:
                _violation_dialog_open = False

    try:
        # Post with bound_scope=None so cancellation does not drop the dialog and leave the flag stuck.
        main.post(_show_popup, bound_scope=None)
    except Exception:
        log.exception("Failed to post thread violation message box on main thread")
        with _violation_ui_lock:
            _violation_dialog_open = False


def assert_main_thread(what: str) -> None:
    """Raise (if guard on) or log warning+stack (if guard off) when off the main thread."""
    # Cycle: queue_executor imports thread_guard at module top.
    from plugin.framework.queue_executor import main

    if main.is_current():
        return
    task = get_background_task_name() or threading.current_thread().name
    msg = "%s: %r touched UNO from background task %r; marshal via main.call()." % (THREAD_VIOLATION_MARK, what, task)
    if GUARD_ON:
        _notify_thread_violation(msg)
        raise RuntimeError(msg)
    log.warning(msg, stack_info=True)


def main_thread_only(fn: Any) -> Any:
    """Decorator: assert main thread on entry. Use on UNO source functions."""

    @functools.wraps(fn)
    def wrapper(*a: Any, **k: Any) -> Any:
        assert_main_thread(getattr(fn, "__qualname__", str(fn)))
        return fn(*a, **k)

    return wrapper


def background(fn: Any) -> Any:
    """Decorator: mark a function as background-only (blue for Layer C Semgrep).

    Warns if invoked on the main thread; documents intent for static analysis.
    See docs/framework/uno-thread-safety.md (Layer C).
    """

    @functools.wraps(fn)
    def wrapper(*a: Any, **k: Any) -> Any:
        # Cycle: queue_executor imports thread_guard at module top.
        from plugin.framework.queue_executor import main

        if main.is_current():
            log.warning("@background fn %r ran on the main thread", getattr(fn, "__qualname__", str(fn)))
        return fn(*a, **k)

    return wrapper


def _is_pyuno(obj: Any) -> bool:
    """Heuristic: is this a real PyUNO object we should guard?"""
    if obj is None:
        return False
    # Structs (PropertyValue, etc.) are pass-by-value; wrapping them breaks
    # TypeDetection / loadComponentFromURL which require real structs in tuples.
    if hasattr(obj, "__pyunostruct__"):
        return False
    t = type(obj)
    # PyUNO_callable is not wrapped so method invocations keep native PyUNO return values.
    if "pyuno" in t.__module__:
        return True
    # Many UNO objects support XInterface.queryInterface
    for cls in t.__mro__:
        if "queryInterface" in cls.__dict__:
            return True
    return False


class _UnoThreadGuardProxy:
    """Transparent debug wrapper around a PyUNO object.

    Every attribute access and call runs assert_main_thread, then recursively
    wraps any PyUNO result so the guard follows the object graph. A method
    lookup returns the raw PyUNO_callable. Calling that callable does not
    enter this proxy, and the value it returns is not wrapped here.

    Plain Python values pass through. Only installed when GUARD_ON.
    """

    def __init__(self, target: Any) -> None:
        # Use object.__setattr__ to avoid triggering our own __setattr__ during init
        object.__setattr__(self, "_target", target)

    # --- Attribute access (methods and properties) ---
    def __getattr__(self, name: str) -> Any:
        # Avoid recursion when unpickling or copying before _target is assigned.
        if name == "_target":
            raise AttributeError(name)
        # hasattr() uses this path. Returning False off-thread would hide UNO
        # probes from the guard (including pickle/IPython dunder lookups).
        assert_main_thread(f"UNO.{name}")
        val = getattr(self._target, name)
        return _wrap_uno(val)

    def __dir__(self) -> list[str]:
        assert_main_thread("UNO dir")
        return dir(self._target)

    # --- Assignment to properties (e.g. para.NumberingRules = rules) ---
    def __setattr__(self, name: str, value: Any) -> None:
        # Only _target is stored locally on the proxy.
        if name == "_target":
            object.__setattr__(self, name, value)
            return
        assert_main_thread(f"UNO set .{name}")
        # Unwrap if caller is handing a proxy back into UNO
        setattr(self._target, name, unwrap_uno(value))

    # --- Invocation ---
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        assert_main_thread("UNO() call")
        # Unwrap any proxy args (defensive)
        clean_args = tuple(unwrap_uno(a) for a in args)
        clean_kwargs = {k: unwrap_uno(v) for k, v in kwargs.items()}
        # PyUNO_invoke (pyuno.cxx) unwraps args and returns bare Python values; no uno.Any on results.
        res = self._target(*clean_args, **clean_kwargs)
        return _wrap_uno(res)

    # --- UNO-specific entry points that return interfaces we must also guard ---
    def queryInterface(self, *args: Any, **kwargs: Any) -> Any:
        assert_main_thread("UNO.queryInterface")
        res = self._target.queryInterface(*args, **kwargs)
        return _wrap_uno(res)

    def getTypes(self, *args: Any, **kwargs: Any) -> Any:
        assert_main_thread("UNO.getTypes")
        return self._target.getTypes(*args, **kwargs)

    # --- Diagnostics / transparency ---
    # Assert before touching _target, and do not catch that RuntimeError.
    # These dunders do not go through __getattr__. Swallowing Exception
    # would let a log on a worker enter PyUNO and hide the violation behind
    # a fallback string. The guard's RuntimeError is an Exception.
    def __repr__(self) -> str:
        assert_main_thread("UNO repr")
        try:
            return f"<UNOProxy for {self._target!r}>"
        except RuntimeError:
            raise
        except Exception:
            return "<UNOProxy>"

    def __str__(self) -> str:
        assert_main_thread("UNO str")
        try:
            return str(self._target)
        except RuntimeError:
            raise
        except Exception:
            return "<UNOProxy>"

    # --- Protocols. Implicit dunders skip __getattr__, so they are declared here. ---
    def __iter__(self) -> Iterator[Any]:
        # Assert on every pull, before the raw iterator advances. One assert
        # here then lets next() walk UNO with no check. A later edit that
        # asserts inside ``for item in it`` is too late: that loop calls
        # next() before the body.
        assert_main_thread("UNO iter")
        it = iter(self._target)

        def _guarded() -> Iterator[Any]:
            while True:
                assert_main_thread("UNO iter")
                try:
                    item = next(it)
                except StopIteration:
                    return
                yield _wrap_uno(item)

        return _guarded()

    def __bool__(self) -> bool:
        assert_main_thread("UNO bool")
        return bool(self._target)

    def __len__(self) -> int:
        assert_main_thread("UNO len")
        return len(self._target)

    def __getitem__(self, key: Any) -> Any:
        assert_main_thread("UNO getitem")
        return _wrap_uno(self._target[key])

    def __next__(self) -> Any:
        # Implicit special methods do not use __getattr__. __iter__ guards
        # the for-loop path; it is not __next__. Release _wrap_uno returns
        # the raw object, so next() on an iterator succeeds, but next(proxy)
        # raises TypeError in dev without this. Assert, then delegate, and
        # wrap a PyUNO item the same way __getitem__ does.
        assert_main_thread("UNO next")
        return _wrap_uno(next(self._target))

    def __setitem__(self, key: Any, value: Any) -> None:
        assert_main_thread("UNO setitem")
        self._target[unwrap_uno(key)] = unwrap_uno(value)

    def __delitem__(self, key: Any) -> None:
        assert_main_thread("UNO delitem")
        del self._target[unwrap_uno(key)]

    def __contains__(self, item: object) -> bool:
        assert_main_thread("UNO contains")
        return unwrap_uno(item) in self._target

    def __enter__(self) -> Any:
        assert_main_thread("UNO enter")
        entered = self._target.__enter__()
        # ``with raw as x`` is ``x is raw`` when __enter__ returns self.
        # A fresh proxy here would make dev identity disagree with release.
        if entered is self._target:
            return self
        return _wrap_uno(entered)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        assert_main_thread("UNO exit")
        return self._target.__exit__(exc_type, exc, tb)

    def __eq__(self, other: object) -> bool:
        # Dev-only proxy must not break ``doc is active``-style equality:
        # without this, ``proxy == unwrapped`` is False for the same UNO object.
        assert_main_thread("UNO eq")
        return self._target == unwrap_uno(other)

    def __ne__(self, other: object) -> bool:
        assert_main_thread("UNO ne")
        return self._target != unwrap_uno(other)

    def __lt__(self, other: object) -> bool:
        assert_main_thread("UNO lt")
        return self._target < unwrap_uno(other)

    def __le__(self, other: object) -> bool:
        assert_main_thread("UNO le")
        return self._target <= unwrap_uno(other)

    def __gt__(self, other: object) -> bool:
        assert_main_thread("UNO gt")
        return self._target > unwrap_uno(other)

    def __ge__(self, other: object) -> bool:
        assert_main_thread("UNO ge")
        return self._target >= unwrap_uno(other)

    def __hash__(self) -> int:
        # Assert main thread because __eq__ and hash compare UNO objects.
        assert_main_thread("UNO hash")
        return hash(self._target)

    # Intentionally not overridden: __int__, __index__, __float__, __format__,
    # __reduce__, __copy__, __deepcopy__, __getstate__, __setstate__.
    # Implicit special methods do not use __getattr__, so these do not reach
    # _target (TypeError or object's default). copy and pickle restore
    # __dict__["_target"] and are covered by test_proxy_copy / test_proxy_pickle.


def guard_uno(obj: Any) -> Any:
    """Attach viral UNO thread guard at a document/service boundary (alias of ``_wrap_uno``)."""
    return _wrap_uno(obj)


def _wrap_uno(obj: Any) -> Any:
    """Wrap a PyUNO object with the guard proxy (only when GUARD_ON).

    PyUNO usually returns UNO containers (``__iter__`` / ``__getitem__`` wrap).
    A Python ``list``/``tuple`` of interfaces (e.g. ``getControls()``) would
    otherwise escape. Recurses into nested ``list``/``tuple``/``dict`` **values** (not dict keys).
    """
    if not GUARD_ON:
        return obj
    if isinstance(obj, _UnoThreadGuardProxy):
        return obj
    if isinstance(obj, list):
        return [_wrap_uno(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_wrap_uno(x) for x in obj)
    if isinstance(obj, dict):
        return {k: _wrap_uno(v) for k, v in obj.items()}
    if not _is_pyuno(obj):
        return obj
    return _UnoThreadGuardProxy(obj)


def is_guard_proxy(obj: Any) -> bool:
    """Return True if *obj* is a thread-guard proxy built by ``guard_uno``."""
    return isinstance(obj, _UnoThreadGuardProxy)


def unwrap_uno(obj: Any) -> Any:
    """Return the underlying UNO target if obj is one of our proxies.

    Tuples/lists of proxies (PropertyValue media descriptors) must unwrap
    too: C++ load/detect rejects a tuple of Python proxy objects.
    """
    if isinstance(obj, _UnoThreadGuardProxy):
        return obj._target
    if isinstance(obj, list):
        return [unwrap_uno(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(unwrap_uno(x) for x in obj)
    if isinstance(obj, dict):
        return {k: unwrap_uno(v) for k, v in obj.items()}
    return obj


__all__ = [
    "guard_uno",
    "assert_main_thread",
    "main_thread_only",
    "background",
    "background_if_dummy_thread",
    "sync_host_dispatch",
    "in_sync_host_dispatch",
    "set_background_task",
    "get_background_task_name",
    "set_thread_violation_ui",
    "UNTAGGED_DUMMY_IS_CURRENT",
    "is_guard_proxy",
    "unwrap_uno",
    "GUARD_ON",
    "THREAD_VIOLATION_MARK",
]
