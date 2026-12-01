# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only Run Python Script sample loader for WriterAgent."""

from __future__ import annotations

import importlib.util
import os
from typing import Any

from plugin.framework.doc_type import is_draw, is_writer
from plugin.framework.i18n import N_, _

_SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")

_SAMPLE_FILES: tuple[tuple[str, str], ...] = (
    (N_("LowPolySunset"), "low_poly_sunset.py"),
    (N_("Penguin E-Bike"), "penguin_ebike.py"),
)


def _has_writeragent_api() -> bool:
    """True when the WriterAgent tool-proxy module is present (absent in LibrePy)."""
    try:
        return importlib.util.find_spec("plugin.scripting.writeragent_api") is not None
    except ModuleNotFoundError:
        return False


def supports_samples_manual(doc: Any) -> bool:
    """True when Run Python Script should expose Samples for *doc*."""
    if doc is None or not _has_writeragent_api():
        return False
    # is_draw covers both Draw and Impress documents.
    return is_writer(doc) or is_draw(doc)


def get_sample_script_templates() -> dict[str, str]:
    """Return built-in sample scripts keyed by display name, read from disk."""
    templates: dict[str, str] = {}
    for display_name, filename in _SAMPLE_FILES:
        path = os.path.join(_SAMPLES_DIR, filename)
        with open(path, encoding="utf-8") as fh:
            templates[_(display_name)] = fh.read()
    return templates
