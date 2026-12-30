# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Plan encoding, logging, and fake-venv setup for the pretend Docling engine."""

from __future__ import annotations

import json
import os
import site
import time
from typing import Any

PLAN_PREFIX = b"PLAN"
RUN_ENV = "WA_FAKE_DOCLING_DIR"
RAISE_CTOR_FILE = "raise_ctor"
BIG_TEXT_BYTES = 3 * 1024 * 1024


def run_dir() -> str:
    path = os.environ.get(RUN_ENV, "").strip()
    if not path:
        raise RuntimeError(f"{RUN_ENV} is not set")
    return path


def encode_plan(plan: dict[str, Any]) -> bytes:
    """Encode a picture plan as ``PLAN`` followed by UTF-8 JSON."""
    return PLAN_PREFIX + json.dumps(plan).encode("utf-8")


def decode_plan(raw: bytes) -> dict[str, Any]:
    """Decode picture bytes produced by :func:`encode_plan`."""
    if not raw.startswith(PLAN_PREFIX):
        raise ValueError("picture bytes do not start with PLAN")
    data = json.loads(raw[len(PLAN_PREFIX) :].decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("picture plan must be a JSON object")
    return data


def log_event(event: str, **fields: Any) -> None:
    """Append one JSON event line to ``calls.log`` in the run folder."""
    row = {"t": time.time(), "pid": os.getpid(), "event": event, **fields}
    path = os.path.join(run_dir(), "calls.log")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()


def read_log(run: str) -> list[dict[str, Any]]:
    """Read all JSON event lines logged in *run*."""
    path = os.path.join(run, "calls.log")
    if not os.path.isfile(path):
        return []
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def consume_ctor_fault() -> bool:
    """Return True and remove the marker once when a constructor failure is scheduled."""
    marker = os.path.join(run_dir(), RAISE_CTOR_FILE)
    try:
        os.remove(marker)
    except FileNotFoundError:
        return False
    return True


def make_fake_venv(venv_dir: str, python: str) -> str:
    """Create a pip-less venv exposing ``fake_docling`` and the test env's site-packages.

    Listing ``fake_docling`` first lets ``docling``, ``docling_core``, ``rapidocr``,
    and ``onnxruntime`` resolve to the pretend modules while ``css_inline`` and
    ``latex2mathml`` stay the real packages from the test environment.
    """
    # Host-only boundary: match voicebox so the module stays standalone in fake workers.
    from tests.harness.speech_orders import make_pth_venv

    return make_pth_venv(
        venv_dir,
        python,
        "fake_docling.pth",
        [os.path.dirname(os.path.abspath(__file__)), *site.getsitepackages()],
    )
