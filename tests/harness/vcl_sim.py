# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend LibreOffice event loop shared by chat and editor order runs.

Chat and editor worlds both need AsyncCallback events, posted clicks or jobs,
and a ServiceManager that returns this loop. One loop owns the
``sched.choose(2, "vcl_kind")`` pick so a fix to click-versus-callback order
lands in one place. Chat planted tests name seeds, so this loop must not add
or drop a choose or a yield on the chat path.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import contextvars
import threading
from typing import Any

from plugin.framework.queue_executor import MainThread


class FakeCallback:
    """Minimal stand-in for UNO ``XCallback``."""

    def __init__(self, fn: Callable[[], None]) -> None:
        self._fn = fn

    def notify(self, aData: Any = None) -> None:
        del aData
        self._fn()


class FakeVclLoop:
    """One LibreOffice event-loop thread with AsyncCallback events and clicks."""

    def __init__(
        self,
        world: Any,
        *,
        before_event: Callable[[], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        fresh_context: bool = False,
    ) -> None:
        self.world = world
        self.before_event = before_event
        self.on_error = on_error
        self.fresh_context = fresh_context
        tf = world.sched.threading_facade(passthrough=True)
        self._cond = tf.Condition(tf.Lock())
        self.callbacks: deque[tuple[Any, Any]] = deque()
        self.clicks: deque[Callable[[], None]] = deque()
        self._closed = False
        self.errors: list[BaseException] = []

    def addCallback(self, callback: Any, data: Any) -> None:
        with self._cond:
            self.callbacks.append((callback, data))
            self._cond.notify()

    def post_click(self, fn: Callable[[], None]) -> None:
        with self._cond:
            self.clicks.append(fn)
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _pop_event(self, *, wait: bool) -> tuple[Callable[[], None] | None, Any, Any] | None:
        with self._cond:
            if wait:
                while not self.callbacks and not self.clicks and not self._closed:
                    self._cond.wait()
            if not self.callbacks and not self.clicks:
                return None
            take_click = False
            if self.callbacks and self.clicks:
                take_click = self.world.sched.choose(2, "vcl_kind") == 1
            elif self.clicks:
                take_click = True
            if take_click:
                return (self.clicks.popleft(), None, None)
            callback, data = self.callbacks.popleft()
            return (None, callback, data)

    def _run_event(self, click: Callable[[], None] | None, callback: Any, data: Any, *, nested: bool) -> None:
        if self.before_event is not None:
            self.before_event()
        try:
            if not nested and self.fresh_context:
                contextvars.Context().run(click if click is not None else (lambda: callback.notify(data)))
            elif click is not None:
                click()
            else:
                callback.notify(data)
        except BaseException as exc:
            self.errors.append(exc)
            if self.on_error is not None:
                self.on_error(exc)
            else:
                self.world.record(f"t={self.world.sched.now:.3f} vcl exception {type(exc).__name__}: {exc}")
            raise

    def pump(self) -> None:
        MainThread.designated = threading.current_thread()
        while True:
            item = self._pop_event(wait=True)
            if item is None:
                return
            click, callback, data = item
            self._run_event(click, callback, data, nested=False)

    def pump_to_idle(self) -> None:
        """Drain queued events synchronously on the caller's stack, like VCLXToolkit::processEventsToIdle."""
        while True:
            item = self._pop_event(wait=False)
            if item is None:
                return
            click, callback, data = item
            self._run_event(click, callback, data, nested=True)

    def call_on_main(self, fn: Callable[[], Any]) -> Any:
        """Post *fn* on the VCL thread and wait until it has run."""
        done = self.world.sched.threading_facade(passthrough=True).Event()
        box: dict[str, Any] = {}

        def _run() -> None:
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["exc"] = exc
            finally:
                done.set()

        self.post_click(_run)
        done.wait()
        if "exc" in box:
            raise box["exc"]
        return box.get("value")


class FakeServiceManager:
    """Fake UNO ServiceManager returning the pretend AsyncCallback service."""

    def __init__(self, vcl: Any, *, expected_ctx: Any = None) -> None:
        self._vcl = vcl
        self._expected_ctx = expected_ctx

    def createInstanceWithContext(self, name: str, ctx: Any) -> Any:
        if self._expected_ctx is not None:
            assert ctx is self._expected_ctx, "unexpected component context"
        if name == "com.sun.star.awt.AsyncCallback":
            return self._vcl
        if name == "com.sun.star.awt.Toolkit":
            return _FakeToolkit(self._vcl)
        raise RuntimeError(f"unexpected service {name!r}")


class _FakeToolkit:
    def __init__(self, vcl: FakeVclLoop) -> None:
        self._vcl = vcl

    def processEventsToIdle(self) -> None:
        self._vcl.pump_to_idle()


class FakeContext:
    """Component context whose ServiceManager is the pretend VCL host."""

    def __init__(self, vcl: FakeVclLoop) -> None:
        self.ServiceManager = FakeServiceManager(vcl)

    def getServiceManager(self) -> FakeServiceManager:
        return self.ServiceManager

    def getValueByName(self, name: str) -> None:
        del name
        return None
