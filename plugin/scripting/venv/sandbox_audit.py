# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Process-wide ``sys.addaudithook`` backstop for the Python sandbox.

The per-callable gates in ``_gates`` only see the callable the script holds, so
standard-library wrappers that call ``open``, ``subprocess.Popen``, ``socket`` or ``ctypes``
internally reach the OS unless an audit hook watches the underlying events.

Asker rule: for a mapped event, walk outward from the event skipping transparent frames
(standard-library files and pseudo-files such as ``<frozen importlib._bootstrap>``). The first
other frame decides: a script code object (``executor.is_script_code``), the engine
module ``executor`` or ``_gates`` (its policy functions) means the script asked; site-packages
or host ``plugin.*`` code means that caller asked and the event is allowed. If the whole stack is
transparent, the owning thread decides (a thread born during a run or started by the script vs. a
host thread that pre-dated the window). A thread the script owns is always judged by the grants of
the run that started it, even while a later run with other grants is active.

Subinterpreters raise no creation audit event on 3.13/3.14 and audit hooks are per interpreter, so
``activate`` also wraps ``_interpreters.create`` / ``_xxsubinterpreters.create`` (refusing calls
for any sandboxed run whose Extra modules do not name that module, without a frame walk so
libraries creating an interpreter for a script are also refused) and blocks ``_testcapi``,
``_testinternalcapi`` and ``_testlimitedcapi`` in ``sys.modules`` (in addition to
``DANGEROUS_MODULES``).

Not covered by this hook:
- subinterpreters created outside the wrapped ``create`` functions: a chain of C functions that
  starts at ``sys.modules.get``, or a library function that resolves names internally (such as the
  factories of ``logging.config.dictConfig``), can still reach a function that undoes these guards,
  and a third-party C extension can call the C API directly;
- third-party or host code between the script and the primitive (e.g. ``pd.read_csv(url)``);
- C extensions that raise no audit event (e.g. duckdb, ``_gdbm``, ``_dbm``);
- directory listing (``os.listdir``, ``os.scandir``);
- deferred callables the host runs later (``atexit.register``, ``weakref.finalize``);
- script code the host calls on the main thread outside a run;
- a raw ``_thread`` thread that outlives its run (on Python 3.12+ starting one needs ``_thread`` in
  Extra modules): it is unrestricted while no run is active and gets the active run's grants
  otherwise, because only ``threading.Thread`` objects are tracked;
- on Python 3.11 (no thread-start audit event): a leftover script thread starting another thread
  after the run returns.

Known false-refusal limits (opposite direction from the gaps above):
- Cython or C extension code has no Python frame of its own, so standard-library Python it calls
  directly is blamed on the calling script frame;
- a finalizer (``weakref.finalize``) or ``__del__`` of a host or library object that the garbage
  collector runs during a script is treated as the script's.
"""

from __future__ import annotations

import functools
import importlib
import mimetypes
import os
import sys
import threading
import types
import weakref
import zoneinfo
from typing import TYPE_CHECKING, Any, NamedTuple

from plugin.contrib.compiled_python_executor import _gates
from plugin.contrib.compiled_python_executor.executor import evaluate, is_script_code

if TYPE_CHECKING:
    from plugin.contrib.compiled_python_executor.policy import SandboxPolicy

_FILES, _PROCESS, _NETWORK, _CTYPES, _THREAD, _AUDIT = range(6)
_EVENT_KIND: dict[str, int] = {
    **dict.fromkeys(
        (
            "open",
            "os.remove",
            "os.rmdir",
            "os.rename",
            "os.mkdir",
            "os.link",
            "os.symlink",
            "os.truncate",
            "os.chmod",
            "os.chown",
            "os.utime",
            "sqlite3.connect",
        ),
        _FILES,
    ),
    **dict.fromkeys(
        (
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.spawn",
            "os.fork",
            "os.forkpty",
            "os.startfile",
            "os.startfile/2",
            "pty.spawn",
            "_winapi.CreateProcess",
            "webbrowser.open",
        ),
        _PROCESS,
    ),
    **dict.fromkeys(
        (
            "socket.connect",
            "socket.bind",
            "socket.sendto",
            "socket.sendmsg",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.getnameinfo",
        ),
        _NETWORK,
    ),
    **dict.fromkeys(("ctypes.dlopen", "ctypes.dlsym", "ctypes.dlsym/handle"), _CTYPES),
    **dict.fromkeys(("_thread.start_new_thread", "_thread.start_joinable_thread"), _THREAD),
    **dict.fromkeys(("sys.addaudithook", "sys.remote_exec", "sys.settrace", "sys.setprofile"), _AUDIT),
}
# Same wording as _blocked_import_hint in venv_sandbox.py, which is not wrapped in _() either.
_REASON = {
    _FILES: "file access is blocked unless 'Allow file access' is on in Settings",
    _PROCESS: "running programs is blocked unless 'Allow OS access' is on in Settings",
    _NETWORK: "networking is blocked unless 'Allow network access' is on in Settings",
    _CTYPES: "ctypes is blocked in the sandbox",
    _THREAD: "threads not started by threading.Thread are blocked in the sandbox",
    _AUDIT: "audit hooks, tracing and remote execution are blocked in the sandbox",
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class Capabilities(NamedTuple):
    files: bool
    process: bool
    network: bool
    extra_roots: frozenset[str]
    run: object  # identifies the outermost run; nested runs share it


class _Window(NamedTuple):
    caps: Capabilities
    host_threads: dict[int, threading.Thread]  # alive when the window opened; holding them keeps ids unique
    host_thread_hooks: tuple[Any, Any]  # (threading.gettrace(), threading.getprofile()) when the window opened


_STDLIB_DIR = os.path.join(os.path.dirname(os.__file__), "")
_SITE_ROOTS = tuple(os.path.join(p, "") for p in sys.path if "site-packages" in p or "dist-packages" in p)
# Read-only opens under these roots stay allowed with files off: stdlib and site-packages (for
# inspect.getsource and tracebacks), plus the initial zoneinfo.TZPATH. pandas' Cython builds the
# pure-Python ZoneInfo (Lib/zoneinfo/_zoneinfo.py, ZoneInfo._new_instance) and available_timezones
# probes each file (Lib/zoneinfo/_tzpath.py, valid_key); Cython has no frame of its own, so these
# opens reach the script frame. Snapshotted at import so zoneinfo.reset_tzpath cannot widen the list.
_READABLE_ROOTS = (_STDLIB_DIR, *_SITE_ROOTS, *(os.path.join(p, "") for p in zoneinfo.TZPATH))
# The policy functions of _gates run on the script's behalf, between the script
# frame and the event: evaluate_import, and the wrappers _maybe_wrap_callable puts around a library
# call. Their frames count as the script asking; without _gates here they would pass as host code.
_ENGINE_FILES = frozenset({_gates.check_safer_result.__code__.co_filename, evaluate.__code__.co_filename})
_IMPORT_FILE = "<frozen importlib._bootstrap>"
# socket._fallback_socketpair binds and connects on loopback to build a pair, and asyncio event loops need one (Lib/socket.py).
_SOCKET_FILE = _STDLIB_DIR + "socket.py"
_SOCKETPAIR_NAMES = frozenset({"socketpair", "_fallback_socketpair"})
# Fixed files the standard library reads for itself: mimetypes.init reads mimetypes.knownfiles
# (Lib/mimetypes.py); freedesktop_os_release, _mac_ver_xml and libc_ver without an argument read
# the others (Lib/platform.py).
_READABLE_FILES = frozenset(
    (
        *mimetypes.knownfiles,
        "/etc/os-release",
        "/usr/lib/os-release",
        "/System/Library/CoreServices/SystemVersion.plist",
        os.path.realpath(sys.executable),
    )
)
# threading.Thread.start hands the bound Thread._bootstrap to _thread, so it is the outermost
# frame of every threading.Thread and its first local is the Thread (Lib/threading.py, Thread.start).
# Thread._bootstrap_inner applies threading.gettrace() / getprofile() to each new thread
# (Lib/threading.py, Thread._bootstrap_inner). Read from __dict__ because both are omitted from typeshed.
_BOOTSTRAP = threading.Thread.__dict__["_bootstrap"]
_BOOTSTRAP_CODE = _BOOTSTRAP.__code__
_BOOTSTRAP_INNER_CODE = threading.Thread.__dict__["_bootstrap_inner"].__code__

_LOCK = threading.Lock()
_RUNS: dict[object, Capabilities] = {}
_WINDOW: _Window | None = None
_SCRIPT_THREADS: dict[int, tuple[weakref.ref[threading.Thread], Capabilities]] = {}
_INSTALLED = False
_TRANSPARENT: dict[str, bool] = {}
_SUBINTERPRETER_CREATORS = ("_interpreters", "_xxsubinterpreters")
_TEST_CAPI_MODULES = ("_testcapi", "_testinternalcapi", "_testlimitedcapi")


def _is_transparent(filename: str) -> bool:
    known = _TRANSPARENT.get(filename)
    if known is None:
        known = _TRANSPARENT[filename] = filename.startswith("<") or (
            filename.startswith(_STDLIB_DIR) and not filename.startswith(_SITE_ROOTS)
        )
    return known


def _thread_caps(bottom: types.FrameType, window: _Window | None) -> Capabilities | None:
    """The capabilities of the current thread when the script owns it, else None. *bottom* is its outermost frame."""
    if bottom.f_code is _BOOTSTRAP_CODE:
        thread = bottom.f_locals["self"]
        entry = _SCRIPT_THREADS.get(id(thread))
        if entry is not None and entry[0]() is thread:
            return entry[1]
        if window is not None and id(thread) not in window.host_threads:
            return window.caps
    # Any non-main thread that is not a threading.Thread (e.g. raw _thread or C-created) acting inside a window counts as the script's.
    elif window is not None and threading.get_ident() != threading.main_thread().ident:
        return window.caps
    return None


def _remember(thread: threading.Thread, caps: Capabilities) -> None:
    key = id(thread)
    # The weakref callback takes no lock because GC can run it on a thread that already holds _LOCK.
    _SCRIPT_THREADS[key] = (weakref.ref(thread, lambda _ref: _SCRIPT_THREADS.pop(key, None)), caps)


def _run_caps() -> tuple[types.FrameType | None, Capabilities | None, Capabilities | None, _Window | None]:
    """Return ``(caller, caps, owner, window)`` when the calling frame is acting for a sandboxed run."""
    window = _WINDOW
    if window is None and not _SCRIPT_THREADS:
        return None, None, None, None
    asker = sys._getframe(1)
    bottom = asker
    while bottom.f_back is not None:
        bottom = bottom.f_back
    # A thread the script owns keeps the grants of the run that started it, whatever window is open now.
    owner = _thread_caps(bottom, window)
    return asker.f_back, owner or (window.caps if window is not None else None), owner, window


def on_ended_run_thread() -> bool:
    """True on a thread that belongs to a script whose run has ended, also while a later run is active."""
    _frame, _caps, owner, window = _run_caps()
    return owner is not None and (window is None or owner.run is not window.caps.run)


def _guarded_create(mod_name: str, real_create: Any) -> Any:
    @functools.wraps(real_create)
    def create(*args: Any, **kwargs: Any) -> Any:
        _frame, caps, _owner, _window = _run_caps()
        if caps is not None and mod_name not in caps.extra_roots:
            raise PermissionError("Sandbox: subinterpreters are blocked in the sandbox")
        return real_create(*args, **kwargs)

    delattr(create, "__wrapped__")
    return create


def _guard_subinterpreters() -> None:
    """Block C-API test modules and wrap subinterpreter ``create`` because audit hooks are per interpreter.

    These mutations to ``sys.modules`` and the interpreter modules last for the life of the worker
    process, like the audit hook.
    """
    modules: Any = sys.modules
    for name in _TEST_CAPI_MODULES:
        modules[name] = None
    for name in _SUBINTERPRETER_CREATORS:
        try:
            mod: Any = importlib.import_module(name)
        except ImportError:
            continue
        mod.create = _guarded_create(name, mod.create)


def _hook(event: str, args: tuple[Any, ...], _kind: Any = _EVENT_KIND.get) -> None:
    """Enforce sandbox capabilities on mapped audit events according to the asker rule."""
    kind = _kind(event)
    if kind is None:
        return
    frame, caps, owner, window = _run_caps()
    if caps is None:
        # Window closed: only script-owned threads stay restricted, so the main thread and host threads are allowed.
        return
    top = frame
    wrappers = 0
    importing = socketpair = False
    while frame is not None:
        code = frame.f_code
        filename = code.co_filename
        if filename in _ENGINE_FILES or is_script_code(code):
            break
        if not _is_transparent(filename):
            return
        if caps.extra_roots:
            # A stdlib module listed in "Extra modules" is trusted to do its own internal work.
            module = frame.f_globals.get("__name__")
            if type(module) is str and module.partition(".")[0] in caps.extra_roots:
                return
        if filename == _IMPORT_FILE:
            importing = True
        elif filename == _SOCKET_FILE and code.co_name in _SOCKETPAIR_NAMES:
            socketpair = True
        wrappers += 1
        frame = frame.f_back
    if frame is None and owner is None:
        # The whole stack is transparent and the thread is not the script's.
        return
    if kind == _FILES:
        # wrappers == 0: a direct call from the script is decided by the gates. NumPy's C file
        # functions open through the calling frame (executor._from_this_frame), so the
        # hook cannot tell them from io.open.
        # importing: importing an allowed module reads .py and .pyc files.
        # int first arg: subprocess.Popen.__init__ wraps its pipe descriptors with io.open(fd) (Lib/subprocess.py).
        if caps.files or wrappers == 0 or importing or type(args[0]) is int:
            return
        if event == "open" and not args[2] & _WRITE_FLAGS:
            path = args[0]
            if type(path) is str and (
                path in _READABLE_FILES or (os.path.isabs(path) and os.path.normpath(path).startswith(_READABLE_ROOTS))
            ):
                return
    elif kind == _PROCESS:
        if caps.process:
            return
    elif kind == _NETWORK:
        if caps.network or socketpair:
            return
    elif kind == _CTYPES:
        if not caps.extra_roots.isdisjoint(("ctypes", "_ctypes")):
            return
    elif kind == _THREAD:
        starter = args[0]
        if type(starter) is types.MethodType and starter.__func__ is _BOOTSTRAP and isinstance(starter.__self__, threading.Thread):
            _remember(starter.__self__, caps)
            return
        if "_thread" in caps.extra_roots:
            return
    elif (
        "sys" in caps.extra_roots
        or (
            # Thread._bootstrap_inner applies the process-wide threading trace/profile hooks to
            # every new thread (Lib/threading.py, Thread._bootstrap_inner). Allow it only while
            # both hooks are still the host's snapshot from when the window opened.
            event in ("sys.settrace", "sys.setprofile")
            and top is not None
            and top.f_code is _BOOTSTRAP_INNER_CODE
            and window is not None
            and threading.gettrace() is window.host_thread_hooks[0]
            and threading.getprofile() is window.host_thread_hooks[1]
        )
    ):
        return
    # PermissionError is an OSError, so stdlib callers such as linecache.updatecache (Lib/linecache.py)
    # swallow it and tracebacks lose source text instead of failing.
    raise PermissionError(f"Sandbox: {_REASON[kind]} ({event})")


def _capabilities(policy: SandboxPolicy) -> Capabilities:
    roots = frozenset(name.split(".", 1)[0] for name in policy.extra)
    return Capabilities(
        files=policy.files,
        process=policy.os or not roots.isdisjoint(("os", "posix", "nt", "subprocess", "multiprocessing", "pty")),
        network=policy.network or not roots.isdisjoint(("socket", "_socket", "asyncio")),
        extra_roots=roots,
        run=object(),
    )


def _strictest() -> Capabilities:
    runs = list(_RUNS.values())
    return Capabilities(
        files=all(c.files for c in runs),
        process=all(c.process for c in runs),
        network=all(c.network for c in runs),
        extra_roots=frozenset.intersection(*(c.extra_roots for c in runs)),
        run=runs[0].run,
    )


def activate(policy: SandboxPolicy) -> object:
    """Open an audit window for *policy* (installing the hook lazily once) and return a token for ``deactivate``."""
    global _INSTALLED, _WINDOW
    token = object()
    with _LOCK:
        if not _INSTALLED:
            sys.addaudithook(_hook)
            _guard_subinterpreters()
            _INSTALLED = True
        _RUNS[token] = _capabilities(policy)
        # Reuse the first host snapshot on nested runs so threads started by the outer script are not
        # reclassified as host and hooks installed by the script are not mistaken for the host's.
        if _WINDOW is not None:
            host = _WINDOW.host_threads
            host_hooks = _WINDOW.host_thread_hooks
        else:
            host = {id(t): t for t in threading.enumerate() if id(t) not in _SCRIPT_THREADS}
            host_hooks = (threading.gettrace(), threading.getprofile())
        _WINDOW = _Window(_strictest(), host, host_hooks)
    return token


def deactivate(token: object) -> None:
    """Close the audit window opened by ``activate`` for *token* and remember threads born during the run."""
    global _WINDOW
    with _LOCK:
        window = _WINDOW
        assert window is not None  # narrows the type; activate() opened it for this token
        del _RUNS[token]
        if _RUNS:
            _WINDOW = _Window(_strictest(), window.host_threads, window.host_thread_hooks)
            return
        # Record surviving threads born during the run so leftover script threads stay restricted after the window closes.
        for thread in threading.enumerate():
            if id(thread) not in window.host_threads and id(thread) not in _SCRIPT_THREADS:
                _remember(thread, window.caps)
        _WINDOW = None
