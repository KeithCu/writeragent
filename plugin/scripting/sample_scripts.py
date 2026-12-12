# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run Python Script sample loader for WriterAgent."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from plugin.framework.constants import SCRIPT_ORIGIN_SAMPLES
from plugin.framework.doc_type import DocumentType, get_document_type
from plugin.scripting import host_tool_call
from plugin.scripting.domain_registry import PICKER_WIRING, picker_display_name

if TYPE_CHECKING:
    from collections.abc import Sequence

_SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")

SAMPLE_FILES: tuple[tuple[str, str], ...] = (
    ("LowPolySunset", "low_poly_sunset.py"),
    ("Penguin E-Bike", "penguin_ebike.py"),
)

SAMPLES_DISPLAY_PREFIX = next(row.display_prefix for row in PICKER_WIRING if row.origin == SCRIPT_ORIGIN_SAMPLES)

# LowPolySunset spans full Draw-page width, so Writer defaults to the more compact Penguin E-Bike.
_DEFAULT_SAMPLE_BY_DOC_TYPE: dict[DocumentType, str] = {
    DocumentType.WRITER: "Penguin E-Bike",
    DocumentType.CALC: "LowPolySunset",
    DocumentType.DRAW: "LowPolySunset",
    DocumentType.IMPRESS: "LowPolySunset",
}

_SUPPORTED_DOC_TYPES = frozenset((DocumentType.WRITER, DocumentType.CALC, DocumentType.DRAW, DocumentType.IMPRESS))


def supports_samples_manual(doc: Any) -> bool:
    """True when Run Python Script should expose Samples for *doc*."""
    if host_tool_call.writeragent_api_module() is None:
        return False
    # In Calc the samples draw from the active sheet's drawing origin on a left-to-right sheet (top-left of A1), the same as page origin in Draw.
    return get_document_type(doc) in _SUPPORTED_DOC_TYPES


def default_sample_script_name(doc: Any | None, names: Sequence[str]) -> str:
    """Return the default or fallback script display name for *doc* (``doc=None`` falls back to ``names[0]``)."""
    bare_name = _DEFAULT_SAMPLE_BY_DOC_TYPE.get(get_document_type(doc))
    if bare_name:
        default_name = picker_display_name(SAMPLES_DISPLAY_PREFIX, bare_name)
        if default_name in names:
            return default_name
    return names[0] if names else ""


def sample_script_path(name: str) -> str | None:
    """Return the disk path for sample script *name*, or None if unknown."""
    for display_name, filename in SAMPLE_FILES:
        if display_name == name:
            return os.path.join(_SAMPLES_DIR, filename)
    return None


def get_sample_script_templates() -> dict[str, str]:
    """Return built-in sample scripts keyed by display name, read from disk."""
    templates: dict[str, str] = {}
    for display_name, filename in SAMPLE_FILES:
        path = os.path.join(_SAMPLES_DIR, filename)
        try:
            with open(path, encoding="utf-8") as fh:
                templates[display_name] = fh.read()
        except FileNotFoundError:
            # LibrePy bundles omit samples/; skip missing files instead of failing.
            continue
    return templates
