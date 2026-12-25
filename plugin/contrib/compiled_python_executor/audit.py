# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Process-wide ``sys.addaudithook`` backstop for ``compiled_python_executor``.

The per-callable gates in ``_gates`` only see the callable the script holds, so
standard-library wrappers that call ``open``, ``subprocess.Popen``, ``socket`` or ``ctypes``
internally reach the OS unless an audit hook watches the underlying events.

The embedding application installs the hook once at startup by calling ``install()``. After that,
``Executor.run`` and ``Executor.time_limited`` open an audit window automatically (and callers using
``SandboxExecutor`` directly open one with ``window(policy)``). Outside any open window and any
script-owned thread, the hook is inert.

Asker rule: for a mapped event, walk outward from the event skipping transparent frames
(standard-library files and pseudo-files such as ``<frozen importlib._bootstrap>``). The first
other frame decides: a script code object (``_rewrite.script_policy``) judges the event by the
policy that script was compiled under; the engine modules ``executor``, ``_rewrite``, ``_guards`` or
``_gates`` mean the current run asked; site-packages or host code means that caller asked and the
event is allowed. If the whole stack is transparent, the owning thread decides (a thread started by
the script vs. a host thread). On Python 3.12+, when the thread decides, a thread the script owns is
judged by the policy of the run that started it, even after that run returns or while another run
with a different policy is active.

Subinterpreters raise no creation audit event on 3.13/3.14 and audit hooks are per interpreter, so
``install`` also wraps ``_interpreters.create`` / ``_xxsubinterpreters.create`` (refusing calls
for any sandboxed run whose policy does not open that module, without a frame walk so libraries
creating an interpreter for a script are also refused) and blocks ``_testcapi``,
``_testinternalcapi`` and ``_testlimitedcapi`` in ``sys.modules`` (in addition to
``DANGEROUS_MODULES``).

Not covered by this hook:
- subinterpreters created outside the wrapped ``create`` functions: raw values inside a library's
  own container can still reach C code outside ``map``/``starmap``/``accumulate``/``reduce`` (for
  example a thread pool's ``map``), and a third-party C extension can call the C API directly;
- third-party or host code between the script and the primitive (e.g. ``pd.read_csv(url)``);
- C extensions that raise no audit event (e.g. duckdb, ``_gdbm``, ``_dbm``);
- directory listing (``os.listdir``, ``os.scandir``);
- deferred callables the host runs later (``atexit.register``, ``weakref.finalize``);
- script code the host calls on the main thread outside a run and outside ``Executor.time_limited``;
- a raw ``_thread`` thread that outlives its run (on Python 3.12+ starting one needs ``_thread``
  opened): it is unrestricted while no run is active and gets the active run's policy otherwise,
  because only ``threading.Thread`` objects are tracked;
- on Python 3.11 (no thread-start audit event): a leftover script thread starting another thread
  after the run returns, and a leftover thread from a strict run that finishes while a wider run
  is still open (it is recorded when the last window closes and takes that wider policy);
- frozen applications whose standard-library file names are relative rather than under
  ``_STDLIB_DIR``.

Known false-refusal limits (opposite direction from the gaps above):
- Cython or C extension code has no Python frame of its own, so standard-library Python it calls
  directly is blamed on the calling script frame;
- a finalizer (``weakref.finalize``) or ``__del__`` of a host or library object that the garbage
  collector runs during a script is treated as the script's;
- host functions defined in ``<stdin>`` or ``<string>`` code have pseudo-filenames starting with
  ``<`` and are treated as transparent, so events they raise during a run count as the script's;
- a thread that host code starts while serving a script's tool call counts as the script's, also
  after the run, so start shared pools before the first run or submit host functions to them;
- on Python 3.11 (no thread-start audit event): a host thread started during a run or an
  ``Executor.time_limited`` block counts as the script's.
"""

from __future__ import annotations

import contextlib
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

from . import _gates, _guards, _rewrite, executor
from .policy import GATED_ROOTS, NETWORK_BLOCKED_MODULES, PROCESS_MODULES, SandboxPolicy, matches_prefix

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from .policy import Policy

_FILES, _PROCESS, _NETWORK, _CTYPES, _THREAD, _AUDIT = "files", "process", "network", "ctypes", "thread", "audit"
_EVENT_KIND: dict[str, str] = {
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
_REASONS: dict[str, str] = {
    _FILES: "file access is blocked unless the policy has files=True",
    _PROCESS: "running programs is blocked unless the policy has process=True",
    _NETWORK: "networking is blocked unless the policy has network=True",
    _CTYPES: "ctypes is blocked in the sandbox",
    _THREAD: "threads not started by threading.Thread are blocked in the sandbox",
    _AUDIT: "audit hooks, tracing and remote execution are blocked in the sandbox",
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class _Capabilities(NamedTuple):
    files: bool
    process: bool
    network: bool
    opened: frozenset[str]  # top-level modules whose own functions the script may call
    trusts: Callable[[str, str], bool]  # (stdlib module, event kind) -> it may do this for the script


class _Owner(NamedTuple):
    policy: SandboxPolicy | Policy
    run: object  # identifies the outermost run; nested runs share it


class _Window(NamedTuple):
    threads: dict[int, threading.Thread]  # holding them keeps ids unique
    thread_hooks: tuple[Any, Any]  # (threading.gettrace(), threading.getprofile())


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
# call. The guards of _guards call them, and a script that loads a named library runs _rewrite and
# executor. Their frames count as the script asking; the frames of an engine file missing here would
# pass as host code.
_ENGINE_FILES = frozenset(
    {
        _gates.check_safer_result.__code__.co_filename,
        _guards._refuse.__code__.co_filename,
        _rewrite.script_policy.__code__.co_filename,
        executor.evaluate.__code__.co_filename,
    }
)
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

# Before Python 3.12 starting a thread raises no audit event, so a thread's owner is known only by when it was born.
_THREAD_EVENTS = sys.version_info >= (3, 12)
_LOCK = threading.Lock()
_RUNS: dict[object, tuple[int, _Owner]] = {}  # window -> (the thread that opened it, its owner)
_WINDOW: _Window | None = None
_SCRIPT_THREADS: dict[int, tuple[weakref.ref[threading.Thread], _Owner]] = {}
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


def _run_here() -> _Owner | None:
    """The owner of the innermost run this thread opened."""
    ident = threading.get_ident()
    return next((owner for thread, owner in reversed(list(_RUNS.values())) if thread == ident), None)


def _unknown_owner() -> _Owner | None:
    """The owner of a script's thread whose start was not seen: the open run, with all switches off if several differ."""
    owners = [owner for _thread, owner in list(_RUNS.values())]
    if not owners:
        return None
    first = owners[0]
    return first if all(o.policy == first.policy for o in owners) else first._replace(policy=SandboxPolicy())


def _thread_owner(frame: types.FrameType) -> _Owner | None:
    """The owner of the current thread when a script started it, else None. *frame* is any frame of its stack."""
    while frame.f_back is not None:
        frame = frame.f_back
    if frame.f_code is _BOOTSTRAP_CODE:
        thread = frame.f_locals["self"]
        # Before the lookup: window() records a surviving thread and then closes, so one of the two reads finds the owner.
        win = _WINDOW
        unrecorded = None if _THREAD_EVENTS or win is None or id(thread) in win.threads else _unknown_owner()
        entry = _SCRIPT_THREADS.get(id(thread))
        return entry[1] if entry is not None and entry[0]() is thread else unrecorded
    # A thread that is not a threading.Thread (raw _thread or C-created) counts as the script's while a run is open.
    return None if threading.get_ident() == threading.main_thread().ident else _unknown_owner()


def _remember(thread: threading.Thread, owner: _Owner) -> None:
    key = id(thread)
    # The weakref callback takes no lock because GC can run it on a thread that already holds _LOCK.
    _SCRIPT_THREADS[key] = (weakref.ref(thread, lambda _ref: _SCRIPT_THREADS.pop(key, None)), owner)


def on_ended_run_thread() -> bool:
    """True on a thread that belongs to a script whose run has ended, also while a later run is active."""
    owner = _run_here() or _thread_owner(sys._getframe())
    return owner is not None and not any(active.run is owner.run for _thread, active in list(_RUNS.values()))


@functools.lru_cache(maxsize=64)
def _capabilities(policy: SandboxPolicy | Policy) -> _Capabilities:
    if isinstance(policy, SandboxPolicy):
        process = policy.os
        opened = frozenset(name.split(".", 1)[0] for name in policy.extra)
    else:
        process = policy.process
        # An ``Allow`` entry is often needed just to import a module (logging, xml, asyncio), so only the
        # modules that exist for a switch open what the switch is about.
        opened = policy.relaxed_roots & GATED_ROOTS

    def trusts(module: str, kind: str) -> bool:
        if isinstance(policy, SandboxPolicy):
            # "Extra modules" names what the user trusts to do its own internal work.
            return module.partition(".")[0] in opened
        capability = matches_prefix(module, PROCESS_MODULES) or (
            kind == _NETWORK and matches_prefix(module, NETWORK_BLOCKED_MODULES)
        )
        return capability and policy.allows(module)

    return _Capabilities(
        files=policy.files,
        process=process or not opened.isdisjoint(("os", "posix", "nt", "subprocess", "multiprocessing", "pty")),
        network=policy.network or not opened.isdisjoint(("socket", "_socket", "asyncio")),
        opened=opened,
        trusts=trusts,
    )


def _guarded_create(mod_name: str, real_create: Any) -> Any:
    @functools.wraps(real_create)
    def create(*args: Any, **kwargs: Any) -> Any:
        owner = _run_here() or _thread_owner(sys._getframe())
        if owner is not None and mod_name not in _capabilities(owner.policy).opened:
            raise PermissionError("Sandbox: subinterpreters are blocked in the sandbox")
        return real_create(*args, **kwargs)

    delattr(create, "__wrapped__")
    return create


def _guard_subinterpreters() -> None:
    """Block C-API test modules and wrap subinterpreter ``create`` because audit hooks are per interpreter.

    These mutations to ``sys.modules`` and the interpreter modules last for the life of the process,
    like the audit hook.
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
    if kind is None or not (_RUNS or _SCRIPT_THREADS):
        return
    top = sys._getframe().f_back
    frame = top
    policy: SandboxPolicy | Policy | None = None
    modules: list[Any] = []  # the standard-library modules between the script and the event
    engine = host = importing = socketpair = False
    while frame is not None:
        code = frame.f_code
        policy = _rewrite.script_policy(code)
        if policy is not None:
            break
        filename = code.co_filename
        if filename in _ENGINE_FILES:
            engine = True
        elif not _is_transparent(filename):
            host = not engine
            break
        elif not engine:
            modules.append(frame.f_globals.get("__name__"))
            if filename == _IMPORT_FILE:
                importing = True
            elif filename == _SOCKET_FILE and code.co_name in _SOCKETPAIR_NAMES:
                socketpair = True
        frame = frame.f_back
    here, thread_owner = _run_here(), _thread_owner(sys._getframe())
    owner = here or thread_owner
    if policy is not None:
        # A script's function that the host calls outside every run is the host's own doing.
        owner = _Owner(policy, owner.run if owner is not None else None) if owner is not None or _RUNS else None
    if kind == _THREAD and owner is not None:
        # Also when host code asked: the thread belongs to whoever this thread is working for.
        starter = args[0]
        if type(starter) is types.MethodType and starter.__func__ is _BOOTSTRAP and isinstance(starter.__self__, threading.Thread):
            _remember(starter.__self__, owner)
            return
    if owner is None or host or (policy is None and not engine and thread_owner is None):
        return
    caps = _capabilities(owner.policy)
    if any(type(m) is str and caps.trusts(m, kind) for m in modules):
        return
    if kind == _FILES:
        # not modules: a direct call from the script is decided by the gates. NumPy's C file
        # functions open through the calling frame (_guards._from_this_frame), so the
        # hook cannot tell them from io.open.
        # importing: importing an allowed module reads .py and .pyc files.
        # int first arg: subprocess.Popen.__init__ wraps its pipe descriptors with io.open(fd) (Lib/subprocess.py).
        if caps.files or not modules or importing or type(args[0]) is int:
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
        if not caps.opened.isdisjoint(("ctypes", "_ctypes")):
            return
    elif kind == _THREAD:
        if "_thread" in caps.opened:
            return
    elif (
        "sys" in caps.opened
        or (
            # Thread._bootstrap_inner applies the process-wide threading trace/profile hooks to
            # every new thread (Lib/threading.py, Thread._bootstrap_inner). Allow it only while
            # both hooks are still the host's snapshot from when the window opened.
            event in ("sys.settrace", "sys.setprofile")
            and top is not None
            and top.f_code is _BOOTSTRAP_INNER_CODE
            and (win := _WINDOW) is not None
            and threading.gettrace() is win.thread_hooks[0]
            and threading.getprofile() is win.thread_hooks[1]
        )
    ):
        return
    # PermissionError is an OSError, so stdlib callers such as linecache.updatecache (Lib/linecache.py)
    # swallow it and tracebacks lose source text instead of failing.
    raise PermissionError(f"Sandbox: {_REASONS[kind]} ({event})")


def install(reasons: Mapping[str, str] | None = None) -> None:
    """Install the process-wide audit hook and wire it into ``Executor.run`` and ``Executor.time_limited``.

    Call at startup; safe to call more than once (later calls are no-ops). A run already active
    when this is called has no window and stays unaudited; every later run opens one. If an
    existing audit hook refuses new hooks, its exception is raised and nothing is installed.

    Process-wide effects (lasting for the life of the interpreter, like the audit hook):
    sets ``_testcapi``, ``_testinternalcapi`` and ``_testlimitedcapi`` to ``None`` in
    ``sys.modules``, and wraps ``_interpreters.create`` / ``_xxsubinterpreters.create``.
    """
    global _INSTALLED
    with _LOCK:
        if _INSTALLED:
            return
        # sys.addaudithook swallows an existing hook's refusal and adds nothing (Python/sysmodule.c,
        # sys_addaudithook_impl); raising the same event here lets that refusal reach the caller.
        sys.audit("sys.addaudithook")
        _REASONS.update(reasons or {})
        sys.addaudithook(_hook)
        _guard_subinterpreters()
        executor.audit_window = window
        _INSTALLED = True


@contextlib.contextmanager
def window(policy: SandboxPolicy | Policy) -> Generator[None]:
    """Open an audit window for *policy* on this thread for the duration of a run."""
    global _WINDOW
    key = object()
    outer = _run_here() or _thread_owner(sys._getframe())
    with _LOCK:
        # Reuse the first host snapshot on nested runs so threads started by the outer script are not
        # reclassified as host and hooks installed by the script are not mistaken for the host's.
        if _WINDOW is None:
            threads = {id(t): t for t in threading.enumerate() if id(t) not in _SCRIPT_THREADS}
            _WINDOW = _Window(threads, (threading.gettrace(), threading.getprofile()))
        _RUNS[key] = (threading.get_ident(), _Owner(policy, outer.run if outer is not None else object()))
    try:
        yield
    finally:
        with _LOCK:
            last = len(_RUNS) == 1
            try:
                if last and not _THREAD_EVENTS and (opened := _WINDOW) is not None:
                    # Without thread-start events (Python 3.11), remember surviving threads born during the run.
                    # The run stays open until they are recorded, so the hook always finds their owner.
                    owner = _RUNS[key][1]
                    for thread in threading.enumerate():
                        if id(thread) not in opened.threads and id(thread) not in _SCRIPT_THREADS:
                            _remember(thread, owner)
            finally:
                if last:
                    _WINDOW = None
                del _RUNS[key]
