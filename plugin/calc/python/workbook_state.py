# SPDX-License-Identifier: GPL-3.0-or-later
"""Workbook state — single runtime state per open Calc document."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
import weakref

from plugin.framework.errors import best_effort
from plugin.framework.queue_executor import main
from plugin.framework.deadline_thread import DeadlineThread
from plugin.framework.thread_guard import main_thread_only, unwrap_uno
from plugin.framework.uno_context import get_runtime_uid
from plugin.scripting.session_manager import calc_workbook_base_session_id

if TYPE_CHECKING:
    from plugin.calc.python.deferred_results import DeferredResult
    from plugin.calc.python.spill import SpillRecord

_LOCK = threading.RLock()
_STATES: weakref.WeakKeyDictionary[Any, WorkbookState] = weakref.WeakKeyDictionary()
# PyUNO objects often reject weakref. Those ids are stored with a strong reference
# to the object so Python cannot reuse the id for a different document before unload.
_STATE_BY_DOC_ID: dict[int, tuple[WorkbookState, Any]] = {}


def _doc_objects(doc: Any) -> list[Any]:
    """*doc* and its unwrapped UNO target, without calling UNO methods."""
    objects = [doc]
    raw = unwrap_uno(doc)
    if raw is not None and raw is not doc:
        objects.append(raw)
    return objects


SETTLE_DELAY_SEC = 0.1


class Debounce:
    """Per-workbook debounce: one DeadlineThread, many keyed callbacks."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._entries: dict[str, tuple[Callable[[], None], float]] = {}
        self._timer: DeadlineThread | None = None

    def _arm_timer_locked(self) -> None:
        if not self._entries:
            if self._timer is not None:
                self._timer.cancel()
            return
        next_deadline = min(deadline for _unused, deadline in self._entries.values())
        delay = max(0.0, next_deadline - time.monotonic())
        if self._timer is None:
            self._timer = DeadlineThread(self._on_timer, name="calc-debounce")
        self._timer.arm(delay)

    def _on_timer(self) -> None:
        now = time.monotonic()
        due: list[Callable[[], None]] = []
        with self._lock:
            for k, (fn, deadline) in list(self._entries.items()):
                if deadline <= now:
                    due.append(fn)
                    del self._entries[k]
            self._arm_timer_locked()
        for fn in due:
            main.post(fn)

    def schedule(self, key: str, delay: float, fn: Callable[[], None]) -> None:
        """Store *fn* and arm for *delay* seconds from now (reschedules *key*)."""
        with self._lock:
            self._entries[key] = (fn, time.monotonic() + delay)
            self._arm_timer_locked()

    def cancel(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)
            self._arm_timer_locked()

    def cancel_all(self) -> None:
        with self._lock:
            self._entries.clear()
            if self._timer is not None:
                self._timer.stop()
                self._timer = None

    def flush_for_tests(self, key: str) -> None:
        """Tests only: run *key*'s callback now on the calling thread instead of waiting for the timer."""
        with self._lock:
            ent = self._entries.pop(key, None)
            self._arm_timer_locked()
        if ent is not None:
            ent[0]()

    def rekey(self, old_key: str, new_key: str) -> None:
        with self._lock:
            ent = self._entries.pop(old_key, None)
            if ent is None:
                return
            self._entries[new_key] = ent
            self._arm_timer_locked()

    def pending_for_tests(self) -> frozenset[str]:
        """Tests only: keys still waiting for their timer."""
        with self._lock:
            return frozenset(self._entries)


@dataclass
class WorkbookState:
    key: str
    spills: dict[tuple[str, int, int], "SpillRecord"] = field(default_factory=dict)  # (sheet, row, col)
    # sheet name -> (EndRow, EndColumn) last seen by spill/cleanup; memory-only witness, never saved.
    used_ends: dict[str, tuple[int, int]] = field(default_factory=dict)
    loaded: bool = False
    listeners: dict[str, Any] = field(default_factory=dict)  # sheet name -> dispatcher
    debounce: Debounce = field(default_factory=Debounce)
    _dirty_spill_doc: Any = field(default=None, repr=False)
    prior_keys: set[str] = field(default_factory=set)
    # Pending spill generations keyed by (sheet, row, col) so an already-posted write
    # cannot overwrite a newer result.
    pending_spills: dict[tuple[str, int, int], int] = field(default_factory=dict)
    # Results of =PY() calls whose cell is not known yet, by code; UI thread only.
    deferred_results: dict[str, list["DeferredResult"]] = field(default_factory=dict)
    # Cells whose spill write is running now or led to it, mapped to the value the formula
    # returned for the written grid; empty outside perform_deferred_spill, UI thread only.
    spill_echo: dict[tuple[str, int, int], Any] = field(default_factory=dict)
    _spill_seq: int = 0
    # The document's settings block for =PY() calls (plugin.calc.python.doc_settings), read once;
    # None until then.
    calc_settings: dict[str, Any] | None = None

    def mark_spill_registry_dirty(self, doc: Any) -> None:
        """Schedule a single non-re-armed settle-delay registry save if not already dirty."""
        if self._dirty_spill_doc is not None:
            return
        self._dirty_spill_doc = doc
        self.debounce.schedule("spill-registry", SETTLE_DELAY_SEC, self.flush_spill_registry)

    def flush_spill_registry(self) -> None:
        """Persist the spill registry once if dirty, cancelling any pending timer."""
        doc = self._dirty_spill_doc
        if doc is None:
            return
        self._dirty_spill_doc = None
        self.debounce.cancel("spill-registry")
        # Lazy: spill imports WorkbookState at its top.
        from plugin.calc.python.spill import save_spill_registry_for_doc

        save_spill_registry_for_doc(doc, self)

    def queue_pending_spill(self, reg_key: tuple[str, int, int]) -> int:
        with _LOCK:
            self._spill_seq += 1
            gen = self._spill_seq
            self.pending_spills[reg_key] = gen
            return gen

    def finish_pending_spill(self, reg_key: tuple[str, int, int], gen: int) -> bool:
        with _LOCK:
            if self.pending_spills.get(reg_key) != gen:
                return False
            del self.pending_spills[reg_key]
            return True

    def supersede_pending_spill(self, reg_key: tuple[str, int, int]) -> None:
        with _LOCK:
            self.pending_spills.pop(reg_key, None)

    def has_pending_spill(self, reg_key: tuple[str, int, int]) -> bool:
        with _LOCK:
            return reg_key in self.pending_spills

    def may_have_spill(self, code: str) -> bool:
        """True when a cell with *code* may have spilled values beside it, a write is still queued, or the registry is not loaded yet."""
        return not self.loaded or bool(self.pending_spills) or any(r.code == code and r.rows * r.cols > 1 for r in self.spills.values())

    def has_spill_activity(self) -> bool:
        with _LOCK:
            return bool(self.spills or self.pending_spills)

    def scheduled_key_matches(self, scheduled: str) -> bool:
        """True when *scheduled* is this workbook's current or superseded lifecycle id."""
        if not scheduled:
            return False
        if self.key == scheduled or self.key == f"calc:{scheduled}" or f"calc:{self.key}" == scheduled:
            return True
        return scheduled in self.prior_keys

    def detach_listeners(self) -> None:
        """Remove registered SheetModifyDispatcher listeners from their sheet objects."""
        listeners = list(self.listeners.values())
        self.listeners.clear()
        for listener in listeners:
            best_effort(listener.detach, "detach sheet modify listener")

    def clear(self) -> None:
        """Drop this workbook's spills, listeners, and debounce timers."""
        self.spills.clear()
        self.used_ends.clear()
        self.listeners.clear()
        self._dirty_spill_doc = None
        self.deferred_results.clear()
        self.spill_echo.clear()
        self.debounce.cancel_all()
        with _LOCK:
            self.pending_spills.clear()
        self.loaded = False

    @classmethod
    def _remember(cls, doc: Any, state: WorkbookState) -> None:
        with _LOCK:
            for obj in _doc_objects(doc):
                # Strong ref: PyUNO often rejects weakref, and id() can be reused.
                _STATE_BY_DOC_ID[id(obj)] = (state, obj)
                try:
                    _STATES[obj] = state
                except TypeError:
                    pass

    @classmethod
    def forget_key(cls, key: str) -> None:
        """Drop the cached state for an unloaded workbook and detach its sheet listeners."""
        if not key:
            return
        to_clear: list[WorkbookState] = []
        with _LOCK:
            for obj, st in list(_STATES.items()):
                if st.scheduled_key_matches(key):
                    _STATES.pop(obj, None)
                    to_clear.append(st)
            for doc_id, entry in list(_STATE_BY_DOC_ID.items()):
                if entry[0].scheduled_key_matches(key):
                    _STATE_BY_DOC_ID.pop(doc_id, None)
                    to_clear.append(entry[0])
        # Detach and clear outside _LOCK because both make UNO / timer-join calls.
        # forget_key must detach because the document can stay open after its state is
        # forgotten (the pooled Calc test document); on unload LibreOffice disposes the
        # listeners itself (sc/source/ui/unoobj/cellsuno.cxx:1483-1503).
        for st in to_clear:
            st.detach_listeners()
            st.clear()

    @classmethod
    def by_key(cls, key: str) -> WorkbookState | None:
        """Return the state whose lifecycle key matches *key* (exact or scheduled alias)."""
        if not key:
            return None
        with _LOCK:
            return next((st for st in cls.all_states() if st.scheduled_key_matches(key)), None)

    @classmethod
    def all_states(cls) -> list[WorkbookState]:
        """Return all active WorkbookState instances across all open documents."""
        with _LOCK:
            seen: set[int] = set()
            res: list[WorkbookState] = []
            for st in _STATES.values():
                if id(st) not in seen:
                    seen.add(id(st))
                    res.append(st)
            for entry in _STATE_BY_DOC_ID.values():
                st = entry[0]
                if id(st) not in seen:
                    seen.add(id(st))
                    res.append(st)
            return res

    @classmethod
    def reset_for_tests(cls) -> None:
        """Clear every workbook state, including its armed debounce timers, then forget it. For tests only."""
        with _LOCK:
            for st in cls.all_states():
                st.clear()
            _STATES.clear()
            _STATE_BY_DOC_ID.clear()

    @classmethod
    def lookup(cls, doc: Any | None) -> WorkbookState | None:
        """Return workbook state, creating or rekeying on the UI thread when needed."""
        return cls.for_doc(doc) or cls.known(doc)

    @classmethod
    @main_thread_only
    def _install_unload_listener(cls, doc: Any, state: WorkbookState) -> None:
        # Lazy import: workbook_lifecycle imports WorkbookState at module level.
        from plugin.calc.python.workbook_lifecycle import ensure_calc_workbook_unload_resets_python

        best_effort(
            lambda: ensure_calc_workbook_unload_resets_python(doc, state=state),
            "python workbook unload listener install",
        )

    @classmethod
    def known(cls, doc: Any | None) -> WorkbookState | None:
        """Lookup existing state recorded on UI thread. No UNO."""
        if doc is None:
            return None
        objects = _doc_objects(doc)
        with _LOCK:
            for obj in objects:
                try:
                    found = _STATES.get(obj)
                except TypeError:
                    entry = _STATE_BY_DOC_ID.get(id(obj))
                    found = entry[0] if entry is not None else None
                if found is not None:
                    return found
        return None

    @classmethod
    def for_doc(cls, doc: Any | None) -> WorkbookState | None:
        """UI thread only: return existing state or create one."""
        if doc is None or not main.is_current():
            return None

        uid = get_runtime_uid(doc)
        state = cls.known(doc)
        if state is not None:
            if uid and uid != state.key:
                old_key = state.key
                state.prior_keys.add(old_key)
                state.key = uid
                # Lazy: workbook_lifecycle imports WorkbookState from this module at its top.
                from plugin.calc.python.workbook_lifecycle import rekey_listener

                rekey_listener(old_key, uid)
            cls._install_unload_listener(doc, state)
            return state

        key = uid or calc_workbook_base_session_id(doc)

        existing = cls.by_key(key)
        if existing is not None:
            cls._remember(doc, existing)
            cls._install_unload_listener(doc, existing)
            return existing

        state = cls(key=key)
        cls._remember(doc, state)

        cls._install_unload_listener(doc, state)
        return state
