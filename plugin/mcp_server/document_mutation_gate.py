# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
"""Per-document mutation gate for MCP tools/call.

Serializes mutating MCP runs that share a normalized document key.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from collections.abc import Generator

from plugin.framework.errors import WriterAgentException
from plugin.framework.send_cancellation import SendCancellation, SendCancelled, is_cancelled

log = logging.getLogger(__name__)

_CANCEL_POLL_SEC = 0.05
_doc_gates: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
_doc_gates_guard = threading.Lock()


def get_document_mutation_gate(doc_key: str) -> threading.Lock:
    # Callers hold a strong local reference for the whole acquire/release;
    # a gate no caller holds may be collected.
    with _doc_gates_guard:
        gate = _doc_gates.get(doc_key)
        if gate is None:
            gate = threading.Lock()
            _doc_gates[doc_key] = gate
        return gate


def _acquire_gate(gate: threading.Lock, timeout: float, cancel: SendCancellation | None) -> bool:
    """Acquire *gate* within *timeout*, polling *cancel* so a cancelled caller does not wait out the timeout.

    Not ``send_cancellation.acquire_unless_cancelled``: the gate needs a deadline and must
    distinguish timeout (``BusyError``) from Stop (``SendCancelled``).
    """
    if is_cancelled(cancel):
        raise SendCancelled()
    if gate.acquire(blocking=False):
        return True
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if gate.acquire(timeout=min(_CANCEL_POLL_SEC, remaining)):
            return True
        if is_cancelled(cancel):
            raise SendCancelled()


@contextmanager
def document_mutation_gate(
    doc_key: str,
    *,
    timeout: float = 30.0,
    cancel: SendCancellation | None = None,
) -> Generator[None, None, None]:
    gate = get_document_mutation_gate(doc_key)
    if not _acquire_gate(gate, timeout, cancel):
        log.warning("MCP document_mutation_gate timed out after %.2fs waiting for %s", timeout, doc_key)
        raise BusyError("Timed out waiting for another edit to this document. Retry in a moment.")
    try:
        yield
    finally:
        gate.release()


class BusyError(WriterAgentException):
    """A tool run is already in progress (global or per-document lock)."""

    code: str = "SERVER_BUSY"
