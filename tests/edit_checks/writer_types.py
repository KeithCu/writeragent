# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared Writer snapshot and allowance types for edit-check modules.

``writer_actions`` appends actions from ``text``, ``tables``, and ``styles``, and those
modules need ``Allowed`` while they load. Keeping the types here lets either side import first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

WriterSnap = dict[str, Any]
# How a header replace treats one header table; ``writer._header_table_kind`` decides it from the raw snapshot.
HeaderTableKind = Literal["plain", "formatted", "unpreservable"]


@dataclass(frozen=True)
class Allowed:
    """How many Writer body blocks may change, and which non-body parts may change."""

    replaced: int = 0
    added: int = 0
    removed: int = 0
    parts: frozenset[str] = frozenset()
    # The snapshot before the edit without what it deletes; non-body parts are compared against it.
    lost_before: WriterSnap | None = field(default=None, compare=False)


NO_CHANGE = Allowed()
