# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only Run Python Script sample loader for WriterAgent."""

from __future__ import annotations

import os
from typing import Any

from plugin.framework.doc_type import DocumentType, get_document_type
from plugin.scripting import host_rpc

_SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")

SAMPLE_FILES: tuple[tuple[str, str], ...] = (
    ("LowPolySunset", "low_poly_sunset.py"),
    ("Penguin E-Bike", "penguin_ebike.py"),
)

_SUPPORTED_DOC_TYPES = frozenset((DocumentType.WRITER, DocumentType.DRAW, DocumentType.IMPRESS))


def supports_samples_manual(doc: Any) -> bool:
    """True when Run Python Script should expose Samples for *doc*."""
    if host_rpc.writeragent_api_module() is None:
        return False
    # Samples draw in page-origin paper coordinates; Calc sheets have no paper origin.
    return get_document_type(doc) in _SUPPORTED_DOC_TYPES


def get_sample_script_templates() -> dict[str, str]:
    """Return built-in sample scripts keyed by display name, read from disk."""
    templates: dict[str, str] = {}
    for display_name, filename in SAMPLE_FILES:
        path = os.path.join(_SAMPLES_DIR, filename)
        with open(path, encoding="utf-8") as fh:
            templates[display_name] = fh.read()
    return templates
