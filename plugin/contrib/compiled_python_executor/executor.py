# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""The compiled engine: the sandbox policy as guards inside compiled code.

This engine rewrites a script's syntax tree once, so that each place where a value enters the
script calls a guard, then compiles the tree and lets CPython run it. ``_rewrite`` holds the
rewriter and ``_guards`` the guards. This module compiles and runs the result, keeps the time limit,
and turns failures into the errors a caller gets. See docs/scripting/compiled-py-engine-plan.md.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import functools
import itertools
import os
import re
import signal
import sys
import threading
import time
import warnings
import weakref
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextvars import copy_context
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast, final

from . import _gates
from ._gates import CodeError, CodeTimeout, ExecutionTimeoutError, InterpreterError, truncate_content
from ._guards import _MAX_VERDICTS, _Guards
from ._modules import BASE_BUILTIN_MODULES
from ._rewrite import _bind, _Refusal, _Rewriter, _Source, _source_of
from ._validate import _MAX_CACHED_SOURCE_CHARS, TOO_DEEPLY_NESTED, get_hot_entry, rejection_lineno
from .policy import Policy, SandboxPolicy, active_host, active_policy, applied

if TYPE_CHECKING:
    import types
    from collections.abc import Callable, Generator, Iterable, Mapping

Interrupt = Literal["none", "signal", "thread"]
_INTERRUPTS = frozenset({"none", "signal", "thread"})

# Statements a script may use beyond ``_gates.BASE_SYNTAX``. A function that changes a cell's name has to
# say so with one of these.
EXTRA_SYNTAX: frozenset[type[ast.stmt]] = frozenset({ast.Global, ast.Nonlocal})

# After the time limit the alarm repeats, so a script that discards one alarm inside a blocking call meets the next.
_ALARM_REPEAT_SEC = 0.2
# The watchdog comes after the alarm, whose traceback shows where the script was.
# With an exact request deadline or in time_limited the delay is 0 so the limit is not overshot.
_WATCHDOG_DELAY_SEC = 0.1

_MAX_CODES = 256
_MAX_POLICIES = 8


def _limit_message(timeout_seconds: float | None) -> str:
    if timeout_seconds is None:
        return "Code execution ran past its deadline"
    return f"Code execution exceeded the maximum execution time of {timeout_seconds} seconds"


@final
class Runner:
    """Runs one script at a time and stops it at its deadline.

    Executors that share a runner share its deadline and guards. A script can call functions that another
    executor made, and those stop at this script's deadline only if both executors have the same runner.
    An executor gets a runner of its own unless it is given one. ``evaluate`` refuses a second thread that
    enters while a script is running. That check is not a lock, so threads that start scripts independently
    each need a runner of their own. ``time_limited`` joins the running script's deadline.

    A script on the fallback thread (``call_on_thread``) can outlive its time limit. With *drain_on_timeout*
    the engine waits for it before the caller gets the timeout; without it the caller calls ``drain`` later,
    before the next run.
    """

    def __init__(self, *, drain_on_timeout: bool = True) -> None:
        self.drain_on_timeout = drain_on_timeout
        # Holding this lock means that time is up. ``locked`` is a C call without arguments that
        # returns a bool, the cheapest test compiled code can make of something that changes.
        self._time_up = threading.Lock()
        self.expired = self._time_up.locked
        self.active = False
        self.thread_ident = 0
        self.limit_message = ""
        self.value: Any = None
        self.state: dict[Any, Any] = {}
        self.result_stored = False
        self.last_result_stored = False
        self._verdicts: list[Callable[[], Any]] = []
        self._changed = threading.Condition()
        self._deadline: float | None = None
        self._next_look: float | None = None
        self._watchdog: threading.Thread | None = None
        self._guard_sets: OrderedDict[Any, _Guards] = OrderedDict()
        # A script left running on the fallback thread: its future, the seconds to wait for it, its pool.
        self._pending: tuple[Future[Any], float, ThreadPoolExecutor] | None = None
        # What ``drain`` calls once that script has ended.
        self._when_drained: Callable[[], Any] | None = None
        _RUNNERS.add(self)

    def _after_fork(self) -> None:
        # The parent's watchdog thread does not survive fork() and may have held
        # _changed or remained queued as a waiter on it.
        self._changed = threading.Condition()
        self._next_look = None
        self._watchdog = None

    def begin(
        self,
        timeout_seconds: float | None,
        *,
        deadline: float | None = None,
        watchdog_delay: float = _WATCHDOG_DELAY_SEC,
    ) -> None:
        """Start a run on this thread. ``end`` has to follow, however the run goes."""
        self.thread_ident = threading.get_ident()
        self.limit_message = _limit_message(timeout_seconds)
        with self._changed:
            self._deadline = None
            if deadline is None and timeout_seconds is not None:
                deadline = time.monotonic() + timeout_seconds
            # The caller can give up on a worker thread before the script begins there. ``abandon`` found no active run
            # to stop then, so the script has to start with its time up.
            abandoned = self._pending is not None and not self._pending[0].done()
            if abandoned or (deadline is not None and deadline <= time.monotonic()):
                self.expire()
            else:
                if self.expired():
                    self._time_up.release()
                if deadline is not None:
                    self._watch_until(deadline + watchdog_delay)
            # Under the lock, so that ``abandon`` either finds the run active or has come before the check above.
            self.active = True

    @property
    def deadline(self) -> float | None:
        return self._deadline

    def end(self) -> None:
        """Forget the run. A second call finishes the work when an alarm cut the first one short.

        The deadline stays armed until ``begin`` sets the next one, so a thread the script started stops at it too.
        """
        self._forget_verdicts()
        # From here on ``_repeat_alarm`` lets the alarm pass: the script has ended, and what follows has to finish.
        self.active = False
        with self._changed:
            self.value, self.state, self.result_stored = None, {}, False

    def running_here(self) -> bool:
        """Whether this thread is inside a run."""
        return self.active and self.thread_ident == threading.get_ident()

    def expire(self) -> None:
        self._time_up.acquire(blocking=False)

    def abandon(self) -> _Frames | None:
        """Give up waiting for a script on another thread. It stops at its next deadline check.

        Returns where the script was, or ``None`` if it has ended by itself or not begun.
        """
        with self._changed:
            if not self.active:
                return None
            self.expire()
            return _running_frames(self.thread_ident)

    def _watch_until(self, deadline: float) -> None:
        """Have the time run out at *deadline*, whatever the script does to signals and handlers.

        The thread sleeps on between runs and ends when it wakes with no deadline set. A new run wakes it only
        if it would look too late.
        """
        self._deadline = deadline
        # A thread can die before it enters _watch, such as from a trace hook of the host, and is then still in the slot.
        if self._watchdog is None or not self._watchdog.is_alive():
            # The thread only waits and marks the run's time as up, so it touches no object of the host.
            watchdog = threading.Thread(target=self._watch, name="py-time-limit", daemon=True)  # nosemgrep: raw-uno-thread-ban
            watchdog.start()
            self._watchdog = watchdog
        elif self._next_look is None or self._next_look > deadline:
            self._changed.notify()

    def _watch(self) -> None:
        with self._changed:
            try:
                while self._deadline is not None:
                    now = time.monotonic()
                    if now >= self._deadline:
                        self._deadline = None
                        self.expire()
                        break
                    self._next_look = self._deadline
                    # A longer wait, such as for an infinite limit, is an OverflowError.
                    self._changed.wait(min(self._deadline - now, threading.TIMEOUT_MAX))
            finally:
                # Also when the wait raises, such as a MemoryError: the thread stays alive while threading.excepthook runs, and a run that begins then would notify a thread that no longer waits.
                self._next_look = None
                self._watchdog = None

    def note_verdict(self, forget: Callable[[], Any]) -> None:
        """Remember how to drop a verdict on an object of the script. A class of a script holds its whole session."""
        if len(self._verdicts) >= _MAX_VERDICTS:
            self._forget_verdicts()
        self._verdicts.append(forget)

    def _forget_verdicts(self) -> None:
        noted = self._verdicts[:]
        for forget in noted:
            forget()
        del self._verdicts[: len(noted)]

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Stop script code that is called outside a run after *seconds*, with ``ExecutionTimeoutError``.

        The deadline of the last run stays armed. Without a new one, a function of the script would fail here once that has passed.
        """
        if self.active:
            yield
            return
        self.begin(seconds, watchdog_delay=0.0)
        try:
            yield
        finally:
            self.end()

    def guards_for(self, static_tools: dict[str, Any], authorized_imports: list[str]) -> _Guards:
        """The guards for the active policy and these tools, reused so that verdicts and compiled cells carry over."""
        key = (
            frozenset(authorized_imports),
            active_policy(),
            # The guards hold the tools, so an id in the key cannot be reused while the entry exists.
            frozenset((name, id(tool)) for name, tool in static_tools.items()),
        )
        guards = self._guard_sets.get(key)
        if guards is None:
            guards = self._guard_sets[key] = _Guards(static_tools, authorized_imports, self, _ENGINE_TYPES)
            if len(self._guard_sets) > _MAX_POLICIES:
                self._guard_sets.popitem(last=False)
        self._guard_sets.move_to_end(key)
        return guards

    def call_on_thread(
        self,
        func: Callable[[], Any],
        timeout_seconds: float,
        *,
        message: str | None = None,
    ) -> Any:
        """Call *func* on another thread and return its result, for when no alarm can be installed.

        The thread runs in a copy of the caller's context, so the policy and the embedding application's
        context variables hold there too. It cannot be killed: the deadline check stops Python code, but a
        blocked C call runs until it returns. A Ctrl-C that ends the wait abandons a script that is still running.
        """
        pool = ThreadPoolExecutor(max_workers=1)
        future: Future[Any] = pool.submit(copy_context().run, func)
        # The grace has to exceed the usual overrun of a script that does stop, such as a time.sleep slightly
        # over the limit. With exactly timeout_seconds it would race that script and report it as stuck.
        left_running = (future, min(max(float(timeout_seconds), 0.0) + 2.0, threading.TIMEOUT_MAX), pool)
        try:
            result = future.result(timeout=min(timeout_seconds, threading.TIMEOUT_MAX))
        except FuturesTimeoutError:
            self._pending = left_running
            raise ExecutionTimeoutError(_limit_message(timeout_seconds) if message is None else message)
        except BaseException:
            # The script's own exception arrives here too, with the future done.
            if future.done() or future.cancel():
                pool.shutdown(wait=False)
            else:
                self._pending = left_running
                self.abandon()
            raise
        pool.shutdown(wait=False)
        return result

    def when_drained(self, func: Callable[[], Any]) -> None:
        """Have ``drain`` call *func* once the script left on the fallback thread has ended. Without such a script nothing happens."""
        if self._pending is not None:
            self._when_drained = func

    def still_running(self) -> bool:
        """Whether a script left on the fallback thread has not ended yet.

        One that has ended is drained here, so what ``when_drained`` was given runs before the next script and not after it.
        """
        return self._pending is not None and (not self._pending[0].done() or self.drain())

    def drain(self) -> bool:
        """Wait for a script left running on the fallback thread. True means that it is still running.

        Such a script cannot be stopped, so a worker process should exit. The wait is bounded, and there is
        none when no script was left behind. A script that is still running stays on record, so a later call
        waits for it again. The call that finds it ended calls the function given to ``when_drained``.
        """
        if self._pending is None:
            return False
        future, grace, pool = self._pending
        try:
            # exception(), not result(): the timeout is already the outcome, so the script's own later error is not raised here.
            future.exception(timeout=grace)
        except FuturesTimeoutError:
            return True
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        self._pending = None
        when_drained, self._when_drained = self._when_drained, None
        if when_drained is not None:
            when_drained()
        return False


# An at-fork hook cannot be unregistered, so one hook serves all runners. The references are weak so that it keeps none alive.
_RUNNERS: weakref.WeakSet[Runner] = weakref.WeakSet()


def _reset_runners_after_fork() -> None:
    for runner in _RUNNERS:
        runner._after_fork()


if hasattr(os, "register_at_fork"):  # absent on Windows
    os.register_at_fork(after_in_child=_reset_runners_after_fork)


# ---------------------------------------------------------------------------
# Running a script
# ---------------------------------------------------------------------------


def _bound_names(body: Iterable[ast.AST]) -> set[str]:
    names: set[str] = set()
    for node in itertools.chain.from_iterable(map(ast.walk, body)):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.ExceptHandler)) and node.name:
            names.add(node.name)
    return names


def _compile(code: str, label: str, module: ast.Module, guards: _Guards, state: dict[Any, Any]) -> types.CodeType:
    # A tool the session or the script has rebound is an ordinary name, so its calls need the guards.
    rebound = guards.direct.intersection(state)
    key = (code, label, rebound)
    compiled = guards.codes.get(key)
    if compiled is not None:
        guards.codes.move_to_end(key)
        return compiled
    # *module* is the cached parse, shared with later runs, so the rewrite works on a parse of its own.
    direct = guards.direct - rebound - _bound_names(module.body)
    try:
        tree = _Rewriter(guards.tool_names, direct).rewrite(ast.parse(code))
        with warnings.catch_warnings():
            # A placeholder is a string constant in call position, which CPython warns about.
            warnings.simplefilter("ignore", SyntaxWarning)
            plain = compile(tree, label, "exec", dont_inherit=True)
    except RecursionError:
        raise InterpreterError(TOO_DEEPLY_NESTED) from None
    compiled = _bind(plain, guards.table, _Source(label, code, active_policy()))
    if len(code) <= _MAX_CACHED_SOURCE_CHARS:
        guards.codes[key] = compiled
        if len(guards.codes) > _MAX_CODES:
            guards.codes.popitem(last=False)
    return compiled


_Frames = list[tuple[tuple[str, str, str], ast.Pass]]


def _script_frame(code: types.CodeType, line: int) -> _Frames:
    """The ``_gates`` traceback entry for a frame of *code* at *line*; empty when it is not a script's frame.

    A frame that the alarm stops at its very first instruction has no line yet, and gets line 1.
    """
    source = _source_of(code)
    return [] if source is None else [((code.co_name, source.code, source.label), source.line_node(line or 1))]


def _traceback_frames(exc: BaseException) -> _Frames:
    """The script's frames in the traceback of *exc*, innermost first."""
    frames: _Frames = []
    trace = _gates._real_traceback(exc)
    while trace is not None:
        frames += _script_frame(trace.tb_frame.f_code, trace.tb_lineno)
        trace = trace.tb_next
    return frames[::-1]


def _running_frames(thread_ident: int) -> _Frames:
    """The script's frames on a thread that is still running, innermost first."""
    frames: _Frames = []
    frame = sys._current_frames().get(thread_ident)
    while frame is not None:
        frames += _script_frame(frame.f_code, frame.f_lineno)
        frame = frame.f_back
    return frames


def _user_traceback(exc: BaseException, code: str, handled: BaseException | None) -> str:
    """``_gates``'s traceback text, from the real tracebacks of *exc* and the exceptions it chains from.

    The walk stops at *handled*, the exception that was being handled when the run began. It can belong to an outer
    script, whose ``__str__`` must not run under the policy of this one. The outer run formats it under its own.
    """
    if exc is handled:
        # The script raised that exception again. What it chains from came before the run.
        return _gates._format_user_traceback(exc, code, {id(exc): _traceback_frames(exc)})
    frames_of: dict[int, _Frames] = {}
    seen = {id(handled)}
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        frames = _traceback_frames(link)
        if frames:
            frames_of[id(link)] = frames
        cause = _gates._real_cause(link)
        if cause is not None:
            link = cause
            if _gates._real_traceback(cause) is None:
                # A cause that was never raised: the empty list makes it print its one line.
                frames_of.setdefault(id(cause), [])
        else:
            link = None if _gates._real_suppress_context(link) else _gates._real_context(link)
    return _gates._format_user_traceback(exc, code, frames_of)


def format_user_traceback(exc: BaseException, code: str) -> str:
    """CPython-style traceback of *exc*'s user frames (and its cause chain), with no host paths."""
    return _user_traceback(exc, code, None)


def _rejection(message: str, code: str, filename: str) -> InterpreterError:
    """The error for a script that is refused before it runs, with the refused line as its traceback."""
    error = InterpreterError(message)
    line = rejection_lineno(message)
    if line is not None:
        entry = (("<module>", code, filename), _Source(filename, code).line_node(line))
        error.user_traceback = _gates._format_user_frames(InterpreterError(message.partition("\n")[0]), [entry], code)
    return error


_UNBOUND_LOCAL_RE = re.compile(r"local variable '(\w+)'")


def _safe_str(exc: BaseException) -> str:
    try:
        # A __str__ of the script can return its own subclass of str, whose __format__ would run in the caller's
        # f-string. str.__str__ makes a plain str of it.
        return str.__str__(str(exc))
    except (Exception, SystemExit):
        # A passed time limit and a Ctrl-C are neither, and go on.
        return "<exception str() failed>"


def _name_error_text(exc: NameError, source: str, line: int, state: dict[Any, Any]) -> str:
    """The text of *exc*, raised at *line* of *source*, with what the script's author can do about it."""
    text = _safe_str(exc)
    tree = ast.parse(source)
    unbound = _UNBOUND_LOCAL_RE.search(text) if type(exc) is UnboundLocalError else None
    if unbound is not None:
        name = unbound.group(1)
        # ast.walk goes outside in, so the last one is the function that failed and the others enclose it.
        around = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.lineno <= line <= (node.end_lineno or 0)]
        if any(
            name in _bound_names([function.args, *(node for node in function.body if node is not around[-1])])
            for function in around[:-1]
        ):
            return f"{text}. Add `nonlocal {name}` at the top of the function to change the outer function's {name}."
        if name in state:
            return f"{text}. Add `global {name}` at the top of the function to change the {name} outside it."
        return text
    name = exc.name
    if type(name) is not str or text != f"name '{name}' is not defined":
        return text
    hint = active_host().name_hints.get(name)
    if any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name and node.lineno <= line <= (node.end_lineno or 0)
        for node in ast.walk(tree)
    ):
        text = f"Forbidden function evaluation: '{name}' is not among the explicitly allowed tools or defined/imported in the preceding code"
    if hint is None:
        text += _gates._close_match_hint(name, [other for other in state if other not in ("__builtins__", name)], label="variables")
    return text if hint is None else f"{text}. {hint}"


def _failed_at(exc: Exception) -> tuple[int, int]:
    """The line and column of the cell's own statements where *exc* came up."""
    trace = _gates._real_traceback(exc)
    while trace is not None:
        script = trace.tb_frame.f_code
        if _source_of(script) is not None:
            # This module can run on Python 3.10, which has no co_positions(); tb_lasti can be -1 before execution enters bytecode.
            positions = getattr(script, "co_positions", None)
            if positions is not None and trace.tb_lasti >= 0:
                _line, _end, column, _end_column = next(
                    itertools.islice(positions(), trace.tb_lasti // 2, None),
                    (0, 0, 0, 0),
                )
                return trace.tb_lineno, column or 0
            return trace.tb_lineno, 0
        trace = trace.tb_next
    return 1, 0


def _failure(exc: Exception, code: str, module: ast.Module, at: tuple[int, int]) -> InterpreterError:
    """The error a caller of the executor gets for *exc*. *at* picks the statement, of several on one line too."""
    before = [node for node in module.body if (node.lineno, node.col_offset) <= at]
    statement = before[-1] if before else module.body[0]
    # An uncaught NameError is labelled InterpreterError so that Calc shows #VALUE! and not #NAME?.
    kind = "InterpreterError" if issubclass(type(exc), (NameError, _Refusal)) else _gates._type_name(exc)
    segment = ast.get_source_segment(code, statement)
    assert segment is not None
    # The line that failed can be deep inside a long statement, which is named by its first line only.
    first_line = _gates.PHYSICAL_LINE_END_RE.split(segment, maxsplit=1)[0]
    return InterpreterError(f"Code execution failed at line {at[0]}, in '{first_line}' due to: {kind}: {_safe_str(exc)}")


def _repeat_alarm(runner: Runner) -> None:
    """Make the alarm that ``_gates.timeout`` armed set the deadline too, and repeat.

    ``_gates.timeout`` cancels the timer and restores the handler it replaced when the script is done.
    Outside a run the alarm does nothing: it has come after the script's end, and would cut the cleanup short.
    """
    # Win32 returns before the alarm calls so Windows ty never type-checks them. Without an alarm,
    # ``_gates.timeout`` runs the script on a thread, so ``evaluate`` does not come here.
    if sys.platform == "win32":
        return
    raise_timeout = signal.getsignal(signal.SIGALRM)
    assert callable(raise_timeout)

    def on_alarm(signum: int, frame: types.FrameType | None) -> None:
        if runner.active:
            runner.expire()
            raise_timeout(signum, frame)

    signal.signal(signal.SIGALRM, on_alarm)
    remaining, _interval = signal.getitimer(signal.ITIMER_REAL)
    deadline = runner.deadline
    if deadline is not None:
        remaining = min(remaining, max(deadline - time.monotonic(), 0.001))
    signal.setitimer(signal.ITIMER_REAL, remaining, _ALARM_REPEAT_SEC)


_STILL_RUNNING = "An earlier script ran past its time limit and is still running. Try again when it has stopped."


def evaluate(
    code: str,
    static_tools: dict[str, Any],
    custom_tools: dict[str, Any],
    state: dict[Any, Any],
    authorized_imports: list[str],
    max_print_outputs_length: int = _gates.DEFAULT_MAX_LEN_OUTPUT,
    timeout_seconds: float | None = _gates.MAX_EXECUTION_TIME_SECONDS,
    filename: str = _gates.USER_CODE_FILE,
    script_builtins: dict[str, Any] | None = None,
    deadline: float | None = None,
    *,
    runner: Runner,
    interrupt: Interrupt = "signal",
    wrap_system_exit: bool = False,
) -> Any:
    """Run *code* in *state* on *runner*, under the active policy, and return its value.

    *script_builtins* is the namespace behind the script's globals. A caller that keeps it across
    runs lets functions of an earlier cell see the custom tools of this one. With *wrap_system_exit* a
    ``SystemExit`` in the script raises ``CodeError``.
    """
    if runner.still_running():
        # A refused script must not leave the prints of the previous one in the state.
        state.pop(_gates._PRINT_OUTPUTS_KEY, None)
        raise InterpreterError(_STILL_RUNNING)
    if runner.active and runner.thread_ident != threading.get_ident():
        # Taken for a library of the running script, this one would write its names, prints and value into that script's state.
        raise InterpreterError("Another thread is running a script on this runner. Give each thread its own Runner.")
    # Before the validation, so that a script refused there does not leave the prints of the previous one in the state.
    printed = _gates.PrintContainer(max_length=max_print_outputs_length)
    state[_gates._PRINT_OUTPUTS_KEY] = printed
    hot = get_hot_entry(code, EXTRA_SYNTAX)
    if hot.error is not None:
        raise _rejection(hot.error, code, filename)
    module = hot.module
    assert module is not None

    static_tools = {**static_tools, "print": _gates._sandboxed_print}
    guards = runner.guards_for(static_tools, authorized_imports)

    names = {**guards.builtins, **custom_tools, **guards.tools}
    if script_builtins is None:
        script_builtins = names
    elif script_builtins.keys() != names.keys() or any(script_builtins[name] is not value for name, value in names.items()):
        script_builtins.clear()
        script_builtins.update(names)

    # A named library loads while its cell runs, on the cell's time.
    in_a_cell = runner.active

    def run() -> Any:
        outer = runner.value, runner.state, runner.result_stored
        handled = sys.exc_info()[1]
        if not in_a_cell:
            runner.begin(
                timeout_seconds,
                deadline=deadline,
                watchdog_delay=0.0 if deadline is not None or interrupt == "none" else _WATCHDOG_DELAY_SEC,
            )
            if interrupt == "signal" and timeout_seconds is not None and threading.current_thread() is threading.main_thread():
                _repeat_alarm(runner)
            runner.last_result_stored = False
        runner.value, runner.state, runner.result_stored = None, state, False
        state["__builtins__"] = script_builtins
        print_stack = _gates._get_print_stack()
        print_stack.append(printed)
        failure: CodeError | None = None
        try:
            if module.body:
                compiled = _compile(code, filename, module, guards, state)
                # The script's own checks come after its first statement, so one that has no time left must not start.
                if not runner.expired():
                    # The script, with its guards compiled in.
                    exec(compiled, state)  # nosec B102
            if runner.expired():
                raise ExecutionTimeoutError(runner.limit_message)
            return runner.value
        except ExecutionTimeoutError as exc:
            exc.user_traceback = _user_traceback(exc, code, handled)
            raise
        except SystemExit as exc:
            if not wrap_system_exit:
                raise
            # The text can come from the script's own __str__. Here the policy, the audit window and the time limit
            # still hold for that code.
            failure = CodeError(f"Code execution failed due to: SystemExit: {_safe_str(exc)}")
            failure.user_traceback = _user_traceback(exc, code, handled)
        except _Refusal as refusal:
            error = _failure(refusal, code, module, (refusal.node.lineno, refusal.node.col_offset))
            entry = (("<module>", code, filename), refusal.node)
            error.user_traceback = _gates._format_user_frames(InterpreterError(str(refusal)), [entry], code)
            raise error from None
        except Exception as exc:
            # Reading or setting an attribute of *exc* can run code of the script's exception class. When that fails
            # or exits, the error loses its detail, and what the script's code raised does not get out.
            try:
                frames = _traceback_frames(exc)
                # Without frames it comes from _compile: the script has not run, so no statement of it failed.
                if not (active_host().passthrough(exc) or (issubclass(type(exc), InterpreterError) and not frames)):
                    # Not isinstance, which also believes a __class__ that the script's class defines.
                    if issubclass(type(exc), NameError) and frames:
                        (_function, source, _label), node = frames[0]
                        exc.args = (_name_error_text(cast("NameError", exc), source, node.lineno, state),)
                    failure = _failure(exc, code, module, _failed_at(exc))
                    failure.user_traceback = _user_traceback(exc, code, handled)
            except (Exception, SystemExit):
                failure = InterpreterError(f"Code execution failed due to: {_gates._type_name(exc)}: {_safe_str(exc)}")
            if failure is None:
                raise
        finally:
            print_stack.pop()
            printed.value = truncate_content(str(printed), max_length=max_print_outputs_length)
            # Functions keep the builtins they were made with. Nothing else may read this name from the state.
            state.pop("__builtins__", None)
            stored = runner.result_stored
            if in_a_cell:
                runner.value, runner.state = outer[0], outer[1]
                runner.result_stored = (outer[2] or stored) if outer[1] is state else outer[2]
            else:
                runner.last_result_stored = stored
                runner.end()
        # Raised here and not where the script's exception is handled, which would become its __context__: a host that
        # logs the error would then run that exception's __str__ outside the audit window.
        raise failure

    if in_a_cell:
        return run()
    printing = len(_gates._get_print_stack())
    if interrupt == "thread" and (deadline is not None or timeout_seconds is not None):
        wait = deadline - time.monotonic() if deadline is not None else timeout_seconds
        assert wait is not None
        limited: Callable[[], Any] = functools.partial(
            runner.call_on_thread,
            run,
            wait,
            message=_limit_message(timeout_seconds),
        )
    elif timeout_seconds is None or interrupt == "none":
        limited = run
    else:
        limited = _gates.timeout(timeout_seconds, runner.call_on_thread)(run)
    try:
        return limited()
    except ExecutionTimeoutError as exc:
        # On another thread the script can still be running.
        frames = None if runner.thread_ident == threading.get_ident() else runner.abandon()
        if frames is None and not exc.user_traceback:
            # The limit passed while ``run`` was reading an exception of the script. Only the frames of the timeout are
            # shown: reading that exception again would run its code after the limit.
            frames = _traceback_frames(exc)
        if frames is not None:
            exc.user_traceback = _gates._format_user_traceback(exc, code, {id(exc): frames})
        if runner.drain_on_timeout:
            runner.drain()
        raise
    finally:
        if runner.running_here():
            # The alarm came during the cleanup of ``run``.
            del _gates._get_print_stack()[printing:]
            state.pop("__builtins__", None)
            runner.end()


@final
class SandboxExecutor:
    """The engine's executor for an embedding host: blocklist ``SandboxPolicy``, process-wide ``Host`` import rule, and engine exceptions.

    The package's public ``CompiledPythonExecutor`` (the smolagents adapter, allowlist-by-default) lives in
    ``smolagents.py`` and is what the package root exports.

    *additional_authorized_imports* names modules a script may import although the policy blocks them.
    *additional_functions* are callables a script sees next to the base tools and cannot rebind.
    *timeout_seconds* limits one run; None means no limit.
    *policy* is in force while a script runs and inside ``time_limited``; None means the strict one.
    *runner* holds the deadline. Executors whose functions call each other should share one; None makes a private one.

    The ``final_answer`` tool of smolagents' agents is not supported here.
    """

    def __init__(
        self,
        additional_authorized_imports: list[str],
        max_print_outputs_length: int | None = None,
        additional_functions: dict[str, Callable[..., Any]] | None = None,
        timeout_seconds: int | None = _gates.MAX_EXECUTION_TIME_SECONDS,
        *,
        policy: SandboxPolicy | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.policy: SandboxPolicy = SandboxPolicy() if policy is None else policy
        self.runner: Runner = Runner() if runner is None else runner
        self.custom_tools: dict[str, Any] = {}
        self.state: dict[Any, Any] = {"__name__": "__main__"}
        self.max_print_outputs_length: int = (
            _gates.DEFAULT_MAX_LEN_OUTPUT if max_print_outputs_length is None else max_print_outputs_length
        )
        self.additional_authorized_imports = additional_authorized_imports
        # No check here that these modules are installed: one that is missing fails with
        # ModuleNotFoundError at the script's own import line.
        self.authorized_imports = list(set(BASE_BUILTIN_MODULES) | set(self.additional_authorized_imports) | self.policy.extras)
        self.additional_functions = additional_functions or {}
        self.static_tools = {**_gates.BASE_PYTHON_TOOLS, **self.additional_functions}
        self.timeout_seconds = timeout_seconds
        self._script_builtins: dict[str, Any] = {}
        self.deadline: float | None = None

    def __call__(self, code_action: str, filename: str = _gates.USER_CODE_FILE) -> _gates.CodeOutput:
        output = self.evaluate(code_action, self.state, filename)
        return _gates.CodeOutput(output=output, logs=_gates.print_outputs_from_state(self.state), is_final_answer=False)

    def send_variables(self, variables: dict[str, Any]) -> None:
        self.state.update(variables)

    def evaluate(self, code: str, state: dict[Any, Any], filename: str) -> Any:
        """Run *code* in *state* with this executor's tools, policy and limits."""
        with applied(self.policy):
            return evaluate(
                code,
                static_tools=self.static_tools,
                custom_tools=self.custom_tools,
                state=state,
                authorized_imports=self.authorized_imports,
                max_print_outputs_length=self.max_print_outputs_length,
                timeout_seconds=self.timeout_seconds,
                filename=filename,
                script_builtins=self._script_builtins,
                deadline=self.deadline,
                runner=self.runner,
            )

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Run script code that is called outside a run under this executor's policy, for at most *seconds*."""
        with applied(self.policy), self.runner.time_limited(seconds):
            yield


# Opens the audit window of a run. ``audit.install`` sets it, so without the hook a run opens none.
audit_window: Callable[[Policy], contextlib.AbstractContextManager[None]] | None = None


@dataclasses.dataclass(frozen=True)
class Result:
    """What a run gave: the value of its last statement and what it printed.

    The run's deadline stays armed after the run. Call a function or a method of *value* that the script
    defined inside ``Executor.time_limited``; outside it, the call fails once that deadline has passed.
    """

    value: Any
    stdout: str


def _raise_code_timeout(exc: ExecutionTimeoutError, runner: Runner) -> NoReturn:
    """Raise the public error for *exc*, which is no ``Exception`` so that a script cannot catch it by accident.

    Inside a script that is running on this thread the limit is that script's, so *exc* itself goes on to end it.
    It goes on without ``from None``, which would hide the exception that script was handling from its traceback.
    """
    if runner.running_here():
        raise exc
    error = CodeTimeout(str(exc))
    error.user_traceback = exc.user_traceback
    raise error from None


class Executor:
    """Runs Python scripts as compiled code under a ``Policy`` and keeps their names in ``state`` across runs.

    *timeout* is the per-run limit in seconds; ``timeout=None`` with no *deadline* means no time limit.
    *interrupt* chooses how a time limit stops a script:
    - ``"none"`` (default): deadline flag checked at loop, function, statement and tool boundaries; leaves ``SIGALRM`` alone and works on any thread.
    - ``"signal"``: arms ``SIGALRM`` on the main thread (falls back to a worker thread elsewhere); requires a whole number of seconds >= 1, otherwise ``run`` raises a plain ``TypeError`` (not ``CodeError``). With ``"signal"``, a *deadline* is checked by the flag only and no alarm is armed for it.
    - ``"thread"``: runs each call on a worker thread, where a blocked C call cannot be stopped at the limit (*timeout* or *deadline*). By default ``run`` then waits for the script once more, for the same time plus 2 seconds, before it raises ``CodeTimeout``. With ``Runner(drain_on_timeout=False)`` it raises at the limit and the caller calls ``runner.drain()``. Until a script that is still running has ended, the runner refuses the next one.

    *deadline* on ``run`` is a ``time.monotonic()`` timestamp that replaces *timeout* for that run.
    *require_audit* refuses construction with ``RuntimeError`` unless ``audit.install()`` has been called.
    A nested or concurrent call to ``run`` on the same executor is refused; run the inner script on
    a second ``Executor`` that shares ``runner``. The inner script runs on the outer one's time: its own
    *timeout*, *interrupt* and *deadline* are ignored.
    """

    policy: Policy
    functions: dict[str, Callable[..., Any]]
    timeout: float | None
    interrupt: Interrupt
    runner: Runner
    max_stdout: int
    state: dict[Any, Any]
    stdout: str
    _script_builtins: dict[str, Any]
    _run_lock: threading.Lock

    def __init__(
        self,
        *,
        policy: Policy | None = None,
        functions: Mapping[str, Callable[..., Any]] | None = None,
        timeout: float | None = _gates.MAX_EXECUTION_TIME_SECONDS,
        interrupt: Interrupt = "none",
        runner: Runner | None = None,
        max_stdout: int = _gates.DEFAULT_MAX_LEN_OUTPUT,
        require_audit: bool = False,
    ) -> None:
        if interrupt not in _INTERRUPTS:
            raise ValueError(f"Unknown interrupt mode: {interrupt!r}. Expected 'none', 'signal', or 'thread'.")
        if require_audit and audit_window is None:
            raise RuntimeError("require_audit=True needs the audit hook: call audit.install() first.")
        self.policy = Policy() if policy is None else policy
        self.functions = dict(functions) if functions is not None else {}
        self.timeout = timeout
        self.interrupt = interrupt
        self.runner = Runner() if runner is None else runner
        self.max_stdout = max_stdout
        self.state = {"__name__": "__main__"}
        self.stdout = ""
        self._script_builtins = {}
        self._run_lock = threading.Lock()

    def run(
        self,
        code: str,
        *,
        variables: Mapping[str, Any] | None = None,
        filename: str = _gates.USER_CODE_FILE,
        deadline: float | None = None,
    ) -> Result:
        """Run *code* in ``self.state`` under ``self.policy`` and return its value and printed text.

        A failure raises ``CodeError``, also for a ``SystemExit`` in the script, and a passed limit raises
        ``CodeTimeout``. Other exceptions that are no ``Exception``, such as ``KeyboardInterrupt``, come out unchanged.
        So does the host's own ``SystemExit`` while ``run`` waits for a script on a worker thread. A host signal handler
        that exits while the script runs on the main thread looks like the script's exit and gives ``CodeError``.
        """
        if not self._run_lock.acquire(blocking=False):
            raise InterpreterError(
                "This executor is already running a script. Run the inner script on a second Executor that shares its runner."
            )
        try:
            # ``evaluate`` asks this too, but there the ``when_drained`` function of an ended script would overwrite
            # *variables*, and the audit window of this run would block its file access.
            if self.runner.still_running():
                raise InterpreterError(_STILL_RUNNING)
            static_tools: dict[str, Any] = {
                **_gates.BASE_PYTHON_TOOLS,
                **({"open": open} if self.policy.files else {}),
                **self.functions,
            }
            if variables:
                self.state.update(variables)
            opened = contextlib.nullcontext() if audit_window is None else audit_window(self.policy)
            with opened, applied(self.policy):
                value = evaluate(
                    code,
                    static_tools=static_tools,
                    custom_tools={},
                    state=self.state,
                    authorized_imports=[],
                    max_print_outputs_length=self.max_stdout,
                    timeout_seconds=None if deadline is not None else self.timeout,
                    filename=filename,
                    script_builtins=self._script_builtins,
                    deadline=deadline,
                    runner=self.runner,
                    interrupt=self.interrupt,
                    wrap_system_exit=True,
                )
        except ExecutionTimeoutError as exc:
            _raise_code_timeout(exc, self.runner)
        finally:
            try:
                stdout = self.stdout = str(self.state.pop(_gates._PRINT_OUTPUTS_KEY, ""))
            finally:
                self._run_lock.release()
        return Result(value, stdout)

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Call a script's functions outside a run, under this executor's policy and for at most *seconds*.

        Past the limit the block raises ``CodeTimeout``. Inside a run on the same runner, that run's deadline applies instead.
        """
        opened = contextlib.nullcontext() if audit_window is None else audit_window(self.policy)
        handled = sys.exc_info()[1]
        try:
            with opened, applied(self.policy):
                try:
                    with self.runner.time_limited(seconds):
                        yield
                        # A call that blocked past the limit and then returned has met no check.
                        if self.runner.expired():
                            raise ExecutionTimeoutError(self.runner.limit_message)
                except ExecutionTimeoutError as exc:
                    # Reading the chained exceptions can run script code, so it happens inside the audit window. Inside
                    # a run they are that script's, and the run reads them under its own policy.
                    if not self.runner.running_here():
                        exc.user_traceback = _user_traceback(exc, "", handled)
                    raise
        except ExecutionTimeoutError as exc:
            _raise_code_timeout(exc, self.runner)


# A script holding one of these could change its own policy, authorized imports, or limits.
_ENGINE_TYPES: tuple[type, ...] = (SandboxExecutor, Executor, Runner)
