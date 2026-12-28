# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""DEBUG observability and sidebar status helpers for the grammar worker."""

from __future__ import annotations

import logging
import threading
from typing import Any, cast

from plugin.framework.event_bus import get_event_bus
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main, pump_main_thread_work_queue
from plugin.framework.worker_pool import run_in_background
from plugin.framework.uno_context import (
    desktop_create_is_unsafe,
    get_ctx,
    is_libreharper,
)
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.writer.locale import grammar_persistence, grammar_settings

log = logging.getLogger("writeragent.grammar")


def grammar_obs(event: str, **fields: Any) -> None:
    """DEBUG-only observability for queue / worker (grep ``[grammar] obs`` in logs)."""
    if not log.isEnabledFor(logging.DEBUG):
        return
    kv = " ".join(f"{k}={v!r}" for k, v in fields.items())
    log.debug("[grammar] obs %s %s", event, kv)


def slice_preview_debug(text: str, max_len: int = 72) -> str:
    """Compact one-line preview for DEBUG logs (avoid dumping huge paragraphs)."""
    if not text:
        return ""
    chars: list[str] = []
    in_whitespace = False
    started = False
    limit = max_len + 1
    for ch in text:
        if ch.isspace():
            if started and not in_whitespace:
                chars.append(" ")
                in_whitespace = True
                if len(chars) == limit:
                    break
        else:
            started = True
            in_whitespace = False
            chars.append(ch)
            if len(chars) == limit:
                break
    if not chars:
        return ""
    if len(chars) > max_len:
        return f"{''.join(chars[:max_len])}\u2026"
    if chars[-1] == " ":
        chars.pop()
    return "".join(chars)


_TERMINAL_STATUS_PHASES = ("done", "ready", "failed")
# Terminal phases that end the status-bar indicator; a grammar-check "failed" stays until the next update.
# A Harper start failure paints, then ends after this pause so the page number and word count return.
_ENDING_STATUS_PHASES = ("done", "ready")
_HARPER_START_FAILURE_VISIBLE_SEC = 10.0


def _frame_from_controller(obj: Any) -> Any | None:
    if obj is None:
        return None
    try:
        controller = obj.getCurrentController()
        if controller is None:
            return None
        return controller.getFrame()
    except Exception:
        return None


def _frame_from_bound_grammar_docs() -> Any | None:
    """Frame from a Writer model already bound by proofreading — no Desktop create."""
    with grammar_persistence.grammar_registry.lock:
        persistences = list(grammar_persistence.grammar_registry.doc_persistence_instances.values())
    for persistence in persistences:
        frame = _frame_from_controller(persistence.model)
        if frame is not None:
            return frame
    return None


def _frame_from_existing_desktop_singleton(ctx: Any) -> Any | None:
    """Look up ``theDesktop`` only when it cannot SEGV; never create Desktop.

    Register-time uno.bin has no VCL. ``get_desktop`` fail-softs there, but
    ``getValueByName(theDesktop)`` can still instantiate and SEGV (#768).
    Skip singleton lookup on helper ctxs.
    No existing Desktop → fail soft (status paint is optional).
    """
    if ctx is None or desktop_create_is_unsafe():
        return None
    try:
        desktop = cast("Any", ctx.getValueByName("/singletons/com.sun.star.frame.theDesktop"))
        if desktop is None:
            return None
        frame = desktop.getCurrentFrame()
        if frame is not None:
            return frame
        component = desktop.getCurrentComponent()
        return _frame_from_controller(component) if component is not None else None
    except Exception:
        return None


def resolve_status_bar_frame(ctx: Any) -> Any | None:
    """Resolve a frame for XStatusIndicator without creating Desktop.

    Prefer the current Desktop frame so a message lands in the window the user
    is working in when two documents are open. If Desktop is missing or unsafe
    to look up, use a bound proofreading document. Missing frame → skip paint
    (do not call ``get_desktop`` / ``get_active_document``).
    """
    frame = _frame_from_existing_desktop_singleton(ctx)
    if frame is not None:
        return frame
    return _frame_from_bound_grammar_docs()


class GrammarStatus:
    """Base sink for grammar proofreading status updates."""

    _lock: threading.Lock
    _status_inflight: int
    _pending_done: tuple[str, dict[str, Any]] | None
    # Tracks whether any batch in the current cycle failed so end_status_cycle
    # does not emit a synthetic skipped done that would erase the error.
    _cycle_failed: bool

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status_inflight = 0
        self._pending_done = None
        self._cycle_failed = False

    def _deliver(
        self,
        phase: str,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        """Deliver a status update. ``routine=True`` marks steady-state per-keystroke text; the
        LibreHarper status-bar sink must not paint it unless the phase is terminal and an
        indicator is already active or a paint that opens one is queued (issue #768).
        """
        pass

    def start(self, text: str, *, result: str = "", routine: bool = False) -> None:
        self._deliver("start", text, result=result, routine=routine)

    def request(
        self,
        text: str,
        *,
        result: str = "",
        preview_source: str | None = None,
        routine: bool = False,
    ) -> None:
        self._deliver("request", text, result=result, preview_source=preview_source, routine=routine)

    def done(
        self,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        self._deliver(
            "done",
            text,
            result=result,
            elapsed_ms=elapsed_ms,
            preview_source=preview_source,
            length_hint=length_hint,
            routine=routine,
        )

    def ready(self, text: str, *, result: str) -> None:
        """Harper (or another engine) became ready: terminal, so the status bar ends its indicator after showing *result*."""
        self._deliver("ready", text, result=result)

    def failed(self, text: str, *, result: str = "") -> None:
        with self._lock:
            self._cycle_failed = True
            self._pending_done = None
        self._deliver("failed", text, result=result)

    def cancel_pending_status(self) -> None:
        """Stop a timed status-bar dismiss, if this sink scheduled one."""
        return

    def relay_status_update(
        self,
        phase: str,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        """Deliver one status phase without touching begin/end cycle counters (composite sinks)."""
        self._deliver(
            phase,
            text,
            result=result,
            elapsed_ms=elapsed_ms,
            preview_source=preview_source,
            length_hint=length_hint,
            routine=routine,
        )

    def begin_status_cycle(self) -> None:
        """Mark one batch in flight (sidebar/status-bar done is deferred)."""
        with self._lock:
            if self._status_inflight == 0:
                # Only reset at cycle start so a parallel batch does not wipe a sibling's failure.
                self._cycle_failed = False
            self._status_inflight += 1

    def record_done_status(
        self,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        """Remember the latest chunk result; emitted when the last in-flight batch finishes."""
        with self._lock:
            self._pending_done = (
                text,
                {
                    "result": result,
                    "elapsed_ms": elapsed_ms,
                    "preview_source": preview_source,
                    "length_hint": length_hint,
                    "routine": routine,
                },
            )

    def end_status_cycle(self) -> None:
        """Drop one in-flight count and emit one terminal done when all parallel batches finish.

        A failed cycle emits no done, so the failure stays visible.
        """
        pending: tuple[str, dict[str, Any]] | None = None
        cycle_failed = False
        with self._lock:
            had_cycle = self._status_inflight > 0
            if had_cycle:
                self._status_inflight -= 1
            last = self._status_inflight == 0
            if last:
                pending = self._pending_done
                cycle_failed = self._cycle_failed
                self._pending_done = None
                self._cycle_failed = False
        if pending is not None:
            text, kw = pending
            self.done(text, **kw)
        elif had_cycle and last and not cycle_failed:
            # Skip synthetic done after a failure because terminal phases paint over active errors.
            self.done("batch", result="skipped")


class SidebarGrammarStatus(GrammarStatus):
    """WriterAgent: relay status to the sidebar event bus."""

    def _deliver(
        self,
        phase: str,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        try:
            if preview_source is not None:
                raw = preview_source.strip() or "(empty)"
                preview = slice_preview_debug(raw, 10)
                length = len(raw) if length_hint is None else length_hint
            else:
                preview = slice_preview_debug(text.strip() or "(empty)", 10)
                length = len(text)
            get_event_bus().emit(
                "grammar:status",
                phase=phase,
                preview=preview,
                length=length,
                result=result,
                elapsed_ms=elapsed_ms,
            )
        except Exception as e:
            log.debug("[grammar] sidebar status emit failed: %s", e, exc_info=True)


class StatusBarGrammarStatus(GrammarStatus):
    """LibreHarper: update the LibreOffice window status bar using XStatusIndicator."""

    _indicator: Any
    _label: str
    _opens_pending: int
    _status_token: int
    _dismiss_cancel: threading.Event | None
    _dismiss_handle: Any

    def __init__(self, label: str = "LibreHarper") -> None:
        super().__init__()
        self._indicator = None
        self._label = label
        self._opens_pending = 0
        self._status_token = 0
        self._dismiss_cancel = None
        self._dismiss_handle = None

    def is_active(self) -> bool:
        """True when an indicator is open or a paint that may open one is still queued."""
        with self._lock:
            if self._opens_pending:
                return True
        return self._indicator is not None

    def _opening_settled(self) -> None:
        with self._lock:
            self._opens_pending -= 1

    def _paint_opening(self, phase: str, result: str, routine: bool, text: str = "") -> None:
        try:
            self._paint(phase, result, routine, text)
        finally:
            self._opening_settled()

    def cancel_pending_status(self) -> None:
        """Wake a waiting Harper-failure dismiss so the dedicated thread can exit."""
        cancel = self._dismiss_cancel
        handle = self._dismiss_handle
        self._dismiss_cancel = None
        self._dismiss_handle = None
        if cancel is not None:
            cancel.set()
        # Join off the wait: the dismiss thread only posts to main, so this cannot
        # wait on the UI thread. A 1 s cap keeps a stuck post from freezing paint.
        if handle is not None:
            handle.join(timeout=1.0)

    def _schedule_harper_failure_dismiss(self, token: int) -> None:
        """End the Harper start-failure line after a short pause so the normal bar returns."""
        self.cancel_pending_status()
        cancel = threading.Event()
        self._dismiss_cancel = cancel

        def _wait() -> None:
            if cancel.wait(_HARPER_START_FAILURE_VISIBLE_SEC):
                return
            try:
                main.post(self._dismiss_harper_failure, token, bound_scope=None)
            except Exception:
                log.debug("[grammar] Harper failure status dismiss skipped", exc_info=True)

        # Dedicated: the wait is joined from cancel_pending_status, and a pool slot must stay free.
        self._dismiss_handle = run_in_background(_wait, name="harper-start-failure-status", dedicated=True)

    def _dismiss_harper_failure(self, token: int) -> None:
        if token != self._status_token:
            return
        indicator = self._indicator
        self._indicator = None
        if indicator is not None:
            indicator.end()

    def _deliver(
        self,
        phase: str,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        try:
            if routine and (
                phase not in _TERMINAL_STATUS_PHASES or not self.is_active()
            ):
                return
            if desktop_create_is_unsafe():
                return

            opens = not routine and phase not in _ENDING_STATUS_PHASES
            if opens:
                with self._lock:
                    self._opens_pending += 1
            try:
                # bound_scope=None: a chat Stop must not drop a queued paint, or the count never settles.
                main.post(self._paint_opening if opens else self._paint, phase, result, routine, text, bound_scope=None)
            except Exception:
                if opens:
                    self._opening_settled()
                log.debug("Failed to post status bar update to main thread", exc_info=True)
                return

            # The grammar worker is blocked in harper-ls, so the queued setText paints only after main drains its queue and idles VCL.
            # VCL idle pumping uses main.post, not main.call, so a blocked grammar worker
            # does not time out and abort the lint; force=False respects chat drain ownership.
            def _pump() -> None:
                pump_main_thread_work_queue(max_items=8)
                process_events_to_idle(get_ctx(), force=False)

            try:
                main.post(_pump)
            except Exception as e:
                log.warning("[grammar] Harper status UI pump skipped: %s", e)
        except Exception as e:
            log.debug("[grammar] status bar emit failed: %s", e, exc_info=True)

    def _paint(self, phase: str, result: str, routine: bool, text: str = "") -> None:
        """Update the LibreOffice window status bar using XStatusIndicator."""
        self.cancel_pending_status()
        self._status_token += 1
        token = self._status_token
        prefix = self._label
        harper_start_failure = phase == "failed" and text == "Harper"
        if phase == "done":
            detail = _("Grammar check complete")
        elif harper_start_failure:
            detail = result or _("couldn't start the grammar checker. It tries again while you write.")
        elif phase == "failed":
            detail = _("Failed ({result})").format(result=result) if result else _("Grammar check failed")
        else:
            detail = result or _("Checking…")
        msg = f"{prefix}: {detail}"

        # XStatusIndicator start/setText/end run Application::Reschedule
        # (framework/source/helper/statusindicatorfactory.cxx StatusIndicatorFactory::impl_reschedule),
        # which runs queued main.post work, including later _paint calls, before returning.
        # self._indicator is updated before each of those calls so a nested _paint sees
        # the current indicator and never starts a second one that nothing ends.
        try:
            # Grammar was turned off while this check was in flight: no later cycle would end the line, so end silently.
            if phase == "failed" and not grammar_settings.is_grammar_enabled():
                routine = True
            if routine or phase in _ENDING_STATUS_PHASES:
                indicator = self._indicator
                self._indicator = None
                if indicator is not None:
                    if not routine:
                        indicator.setText(msg)
                        indicator.setValue(100)
                    indicator.end()
                return
            frame = resolve_status_bar_frame(get_ctx())
            if frame is None:
                return
            indicator = self._indicator
            if indicator is None:
                indicator = frame.createStatusIndicator()
                if indicator is None:
                    return
                self._indicator = indicator
                indicator.start(msg, 100)
            else:
                indicator.setText(msg)
                indicator.setValue(100 if phase == "failed" else 50)
            if harper_start_failure:
                # Cycle: harper.py imports get_grammar_status from this module.
                from plugin.writer.locale.harper import note_harper_start_failure_shown

                note_harper_start_failure_shown()
                self._schedule_harper_failure_dismiss(token)
        except Exception as e:
            log.debug("[grammar] _paint failed: %s", e)
            self._indicator = None


def _should_paint_writeragent_status_bar(
    phase: str,
    status_bar: StatusBarGrammarStatus,
    *,
    bus_has_subscribers: bool,
) -> bool:
    """Whether WriterAgent should mirror this grammar update on the LO status bar.

    Failures always paint. When nobody listens on ``grammar:status`` (e.g. Calc
    sidebar drops the event), paint so progress is still visible. For any
    terminal phase, paint when a bar indicator is already active or a paint
    that opens one is queued so a prior failure or progress line can end
    cleanly instead of leaving a stale bar (issue #768).

    ``bus_has_subscribers`` can change before delivery; an extra or missed bar
    paint is benign.
    """
    if phase == "failed":
        return True
    if not bus_has_subscribers:
        return True
    if phase in _TERMINAL_STATUS_PHASES and status_bar.is_active():
        return True
    return False


class WriterAgentGrammarStatus(GrammarStatus):
    """WriterAgent: sidebar bus plus optional status-bar fallback."""

    _sidebar: SidebarGrammarStatus
    _status_bar: StatusBarGrammarStatus

    def __init__(self) -> None:
        super().__init__()
        self._sidebar = SidebarGrammarStatus()
        self._status_bar = StatusBarGrammarStatus(label="Grammar")
        get_event_bus().subscribe("config:changed", self._on_config_changed, weak=True)

    def _on_config_changed(self, **data: Any) -> None:
        """Clear the sidebar grammar line and end the status-bar line on an engine change.

        An engine change is a new grammar engine, model, LLM endpoint or API key; the
        result already shown no longer applies.
        """
        if grammar_settings.engine_settings_changed(data.get("keys") or ()):
            self._status_bar.done("", routine=True)
            self._sidebar.relay_status_update("cleared", "")

    def _deliver(
        self,
        phase: str,
        text: str,
        *,
        result: str = "",
        elapsed_ms: int | None = None,
        preview_source: str | None = None,
        length_hint: int | None = None,
        routine: bool = False,
    ) -> None:
        self._sidebar.relay_status_update(
            phase,
            text,
            result=result,
            elapsed_ms=elapsed_ms,
            preview_source=preview_source,
            length_hint=length_hint,
            routine=routine,
        )
        if _should_paint_writeragent_status_bar(
            phase,
            self._status_bar,
            bus_has_subscribers=get_event_bus().has_subscribers("grammar:status"),
        ):
            self._status_bar.relay_status_update(
                phase,
                text,
                result=result,
                elapsed_ms=elapsed_ms,
                preview_source=preview_source,
                length_hint=length_hint,
                routine=routine,
            )

    def cancel_pending_status(self) -> None:
        self._status_bar.cancel_pending_status()


_STATUS_SINK: GrammarStatus | None = None
# The proofreader, the grammar workers, and the Harper thread can all make the first call.
_STATUS_SINK_LOCK = threading.Lock()


def get_grammar_status() -> GrammarStatus:
    """Return the active GrammarStatus sink (chosen once per product)."""
    global _STATUS_SINK
    with _STATUS_SINK_LOCK:
        if _STATUS_SINK is None:
            _STATUS_SINK = StatusBarGrammarStatus() if is_libreharper() else WriterAgentGrammarStatus()
        return _STATUS_SINK


def set_grammar_status(sink: GrammarStatus | None) -> None:
    """Install a status sink.

    Production never calls this: ``get_grammar_status`` picks the sink once per product.
    Tests install a recording sink here instead of patching ``_STATUS_SINK``.
    """
    global _STATUS_SINK
    previous = _STATUS_SINK
    _STATUS_SINK = sink
    if previous is not None:
        previous.cancel_pending_status()
