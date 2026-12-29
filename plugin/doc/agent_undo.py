# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-document undo snapshots for /undo and for ``document_undo``.

Undo titles are the only cheap stack identity UNO exposes; we refuse when the
current stack no longer matches the recorded ``after`` snapshot. When the undo
stack hits LibreOffice's cap (default 100, ``Office.Common/Undo/Steps`` in
``officecfg/registry/schema/org/openoffice/Office/Common.xcs``) and a new
step's title matches a step that fell off the bottom, ``after`` can equal
``before`` and ``/undo`` records nothing. ``document_undo`` keeps a separate
record of how many steps at the top of each document's stack are the agent's.
Module-level entries are tiny and are not pruned when a document closes.
"""

from __future__ import annotations

import logging
from contextlib import ContextDecorator, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plugin.doc.compound_undo import undo_titles
from plugin.doc.document_helpers import compute_doc_key, is_cacheable_doc_key
from plugin.framework.doc_type import is_impress
from plugin.framework.errors import reraise_if_disposed
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _AgentUndoRecord:
    before: tuple[str, ...]
    after: tuple[str, ...]
    steps: int


_records: dict[str, _AgentUndoRecord] = {}
_pending_before: dict[str, tuple[str, ...]] = {}


@dataclass(frozen=True)
class _ToolUndoRecord:
    titles: tuple[str, ...]
    steps: int


# Separate from ``_records``: /undo undoes one sidebar turn, while
# ``document_undo`` may walk several consecutive agent tool edits.
_tool_records: dict[str, _ToolUndoRecord] = {}


def compute_undo_steps(before: tuple[str, ...], after: tuple[str, ...]) -> int:
    """Smallest k>0 with after[k:] == before[:len(after) - k] (newest-first stacks).

    An empty overlap proves nothing about who made the remaining steps, so k
    is accepted only when nothing fell off the bottom
    (``len(after) - k == len(before)``) or steps fell off at the undo-list
    limit (``len(after) >= len(before)`` and ``len(after) - k > 0``).
    Otherwise the count is unknown and this returns 0.
    """
    # Match prefix of ``before`` to suffix of ``after``: new undo steps sit at the
    # front of the newest-first title list; k is how many were pushed on top.
    for k in range(1, len(after) + 1):
        tail = len(after) - k
        if after[k:] == before[:tail]:
            if tail == len(before) or (len(after) >= len(before) and tail > 0):
                return k
            return 0
    return 0


def record_tool_mutation(
    doc: Any,
    before: tuple[str, ...] | None,
    after: tuple[str, ...] | None,
    prev: tuple[tuple[str, ...], int] | None,
) -> None:
    """Remember the undo list after a mutating tool and how many top steps are the agent's.

    *prev* is the record read when this tracking bracket started. When *before*
    equals that record's titles, the new steps add to the count. When it does
    not, the document changed in between, so the count starts again with the
    new steps. An unchanged list keeps the record, because a tool that changed
    nothing must not cost the agent its earlier steps. Counting from the entry
    record lets an outer bracket keep steps a nested bracket already wrote,
    even when a later user edit reused the same titles. Unreadable titles, or a
    stack change ``compute_undo_steps`` cannot measure, drop the record so
    ``document_undo`` refuses.
    """
    key = compute_doc_key(doc)
    if not is_cacheable_doc_key(key):
        return
    if before is None or after is None:
        _tool_records.pop(key, None)
        return
    if after == before:
        return
    new_steps = compute_undo_steps(before, after)
    if new_steps <= 0:
        _tool_records.pop(key, None)
        return
    own = prev[1] + new_steps if prev is not None and before == prev[0] else new_steps
    _tool_records[key] = _ToolUndoRecord(titles=after, steps=min(own, len(after)))


def _undo_titles_or_unknown(doc: Any) -> tuple[str, ...] | None:
    """Undo titles, or None when the read fails, including a closed document.

    Tracking must never decide a tool's result, so disposal is treated as
    unknown titles and the runner reports the closed document. ``undo_titles``
    already logs an ordinary read failure and returns None; only a closed
    document reaches this except.
    """
    try:
        return undo_titles(doc)
    except Exception:
        log.debug("Could not read undo titles for document_undo tracking")
        return None


class track_tool_undo(ContextDecorator):
    """Record undo titles around UI-thread work that may edit *doc*.

    Never raises and never replaces the tool's result. Call this only around
    work that holds the UI thread; wrapping an async tool as a whole would
    count the user's edits made while it ran. The record is read on entry
    with *before*, so an outer bracket counts from what was known before it
    started even if a nested bracket writes a record of its own.

    Class rather than ``@contextmanager`` so a UNO exception that leaves the
    block keeps its type (docs/framework/exception-policy.md). ContextDecorator
    lets SmolToolAdapter wrap the main-thread hop as ``track_tool_undo(doc)(call)``.
    """

    _doc: Any
    _before: tuple[str, ...] | None
    _prev: tuple[tuple[str, ...], int] | None

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._before = None
        self._prev = None

    def __enter__(self) -> None:
        self._before = _undo_titles_or_unknown(self._doc)
        self._prev = tool_undo_record(self._doc)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        try:
            record_tool_mutation(self._doc, self._before, _undo_titles_or_unknown(self._doc), self._prev)
        except Exception:
            log.exception("Could not record undo titles after a mutating tool")


def tool_undo_record(doc: Any) -> tuple[tuple[str, ...], int] | None:
    """Remembered undo titles and own-step count for *doc*, or None when nothing is remembered."""
    key = compute_doc_key(doc)
    if not is_cacheable_doc_key(key):
        return None
    record = _tool_records.get(key)
    if record is None:
        return None
    return record.titles, record.steps


def remember_tool_undo_after(doc: Any, undone: int | None) -> None:
    """Store the shorter undo list and remaining own-step count after ``document_undo``.

    *undone* is None when undo failed mid-call: the remaining count is then
    unknown, so the record is dropped and the next ``document_undo`` refuses.
    """
    key = compute_doc_key(doc)
    if not is_cacheable_doc_key(key):
        return
    if undone is None:
        _tool_records.pop(key, None)
        return
    record = _tool_records.get(key)
    after = undo_titles(doc)
    if record is None or after is None:
        _tool_records.pop(key, None)
        return
    remaining = record.steps - undone
    if remaining <= 0:
        _tool_records.pop(key, None)
        return
    _tool_records[key] = _ToolUndoRecord(titles=after, steps=remaining)


def record_agent_turn_before(doc: Any) -> None:
    key = compute_doc_key(doc)
    if not is_cacheable_doc_key(key):
        return
    titles = undo_titles(doc)
    if titles is not None:
        _pending_before[key] = titles


def cancel_pending_agent_turn(doc: Any) -> None:
    """Drop a turn-start snapshot without recording (e.g. /formula owns undo)."""
    key = compute_doc_key(doc)
    if is_cacheable_doc_key(key):
        _pending_before.pop(key, None)


def record_agent_turn_after(doc: Any) -> None:
    key = compute_doc_key(doc)
    if not is_cacheable_doc_key(key):
        return
    before = _pending_before.pop(key, None)
    if before is None:
        return
    after = undo_titles(doc)
    if after is None or after == before:
        return
    steps = compute_undo_steps(before, after)
    if steps <= 0:
        return
    _records[key] = _AgentUndoRecord(before=before, after=after, steps=steps)


def clear_agent_undo_record(doc: Any) -> None:
    key = compute_doc_key(doc)
    _records.pop(key, None)
    _pending_before.pop(key, None)


def undo_last_agent_edit(doc: Any) -> str:
    key = compute_doc_key(doc)
    record = _records.get(key)
    if record is None:
        return _("There is no agent edit to undo.")
    current = undo_titles(doc)
    if current is None:
        return _("There is no agent edit to undo.")
    if current != record.after:
        return _("The document was edited since the last agent edit.")
    try:
        um = doc.getUndoManager()
        guard: AbstractContextManager[Any] = nullcontext()
        if is_impress(doc):
            # lazy: weight, only Impress needs the draw bridge.
            from plugin.draw.bridge import SlideSorterGuard

            guard = SlideSorterGuard(doc, "agent_undo: could not restore the Slide Sorter page")
        with guard:
            for _unused in range(record.steps):
                um.undo()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("agent_undo: undo failed")
        return _("Could not undo the last agent edit.")
    clear_agent_undo_record(doc)
    return _("Undid the last agent edit ({0} steps)").format(record.steps)
