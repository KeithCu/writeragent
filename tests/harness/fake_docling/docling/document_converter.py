# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pretend docling.document_converter executing JSON plans embedded in image bytes."""

from __future__ import annotations

import html
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

from fake_docling_plan import BIG_TEXT_BYTES, consume_ctor_fault, decode_plan, log_event


class FakeDocument:
    """Minimal DoclingDocument exposing export_to_html, export_to_dict, and export_to_markdown."""

    def __init__(self, name: str, *, empty: bool = False, big_bytes: int = 0) -> None:
        self._name = name
        self._empty = empty
        self._big_bytes = big_bytes
        self.tables: list[Any] = []
        self.pages: dict[int, Any] = {}

    def export_to_html(
        self,
        image_mode: Any = None,
        formula_to_mathml: bool = True,
        split_page_view: bool = False,
    ) -> str:
        del image_mode, formula_to_mathml, split_page_view
        if self._empty:
            return ""
        safe = html.escape(self._name)
        extra = ("x" * self._big_bytes) if self._big_bytes else ""
        return (
            "<!DOCTYPE html><html><head><style>"
            "h1 { color: #111; } p { margin: 0.4em 0; } table { border-collapse: collapse; }"
            "</style></head><body>"
            f"<h1>Heading {safe}</h1>"
            f"<p>{safe} {extra}</p>"
            "<table><thead><tr><th>Name</th><th>Value</th></tr></thead>"
            f"<tbody><tr><td>{safe}</td><td>123</td></tr></tbody></table>"
            "</body></html>"
        )

    def export_to_dict(self) -> dict[str, Any]:
        if self._empty:
            return {"texts": [], "tables": []}
        text = f"{self._name} " + ("x" * self._big_bytes) if self._big_bytes else self._name
        return {
            "texts": [
                {
                    "text": text,
                    "label": "text",
                    "prov": [{"page_no": 1, "bbox": {"l": 0, "t": 0, "r": 100, "b": 20, "coord_origin": "TOPLEFT"}}],
                }
            ],
            "tables": [],
        }

    def export_to_markdown(self) -> str:
        return "" if self._empty else self._name


class PdfFormatOption:
    def __init__(self, *, pipeline_options: Any = None) -> None:
        self.pipeline_options = pipeline_options


class ImageFormatOption:
    def __init__(self, *, pipeline_options: Any = None) -> None:
        self.pipeline_options = pipeline_options


def _print_noise(label: str) -> None:
    try:
        sys.stdout.write(f"fake-docling stdout noise {label}\n")
        sys.stdout.flush()
        sys.stderr.write(f"fake-docling stderr noise {label}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        return


def _start_noisy_thread(name: str) -> None:
    def _later() -> None:
        time.sleep(0.05)
        _print_noise(f"thread {name}")

    thread = threading.Thread(target=_later, daemon=True)
    thread.start()


class DocumentConverter:
    def __init__(self, *, allowed_formats: Any = None, format_options: Any = None) -> None:
        self.allowed_formats = allowed_formats
        self.format_options = format_options
        log_event("ctor")
        if consume_ctor_fault():
            raise RuntimeError("DocumentConverter init failed")

    def initialize_pipeline(self, fmt: Any) -> None:
        log_event("init_pipeline", fmt=str(fmt))

    def convert(self, stream: Any) -> SimpleNamespace:
        plan = decode_plan(stream.stream.read())
        op = str(plan.get("op") or "work")
        name = str(plan.get("name") or "")
        log_event("convert", name=name, op=op)

        if op == "work":
            return SimpleNamespace(document=FakeDocument(name))
        if op == "slow":
            time.sleep(float(plan.get("delay", 0.4)))
            return SimpleNamespace(document=FakeDocument(name))
        if op == "empty":
            return SimpleNamespace(document=FakeDocument(name, empty=True))
        if op == "raise_convert":
            raise RuntimeError(f"convert failed for {name}")
        if op == "memory_error":
            raise MemoryError()
        if op == "recursion_error":
            raise RecursionError("maximum recursion depth exceeded")
        if op == "system_exit":
            raise SystemExit(1)
        if op == "keyboard_interrupt":
            raise KeyboardInterrupt()
        if op == "os_exit":
            os._exit(2)
        if op == "sigsegv":
            os.kill(os.getpid(), signal.SIGSEGV)
            time.sleep(5.0)
            raise RuntimeError("sigsegv did not terminate")
        if op == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(5.0)
            raise RuntimeError("sigkill did not terminate")
        if op == "hang":
            time.sleep(float(plan.get("delay", 30.0)))
            return SimpleNamespace(document=FakeDocument(name))
        if op == "noisy":
            _print_noise(name)
            return SimpleNamespace(document=FakeDocument(name))
        if op == "thread_print":
            _start_noisy_thread(name)
            return SimpleNamespace(document=FakeDocument(name))
        if op == "big_text":
            return SimpleNamespace(
                document=FakeDocument(name, big_bytes=int(plan.get("big_bytes", BIG_TEXT_BYTES)))
            )
        raise ValueError(f"unknown fake_docling op: {op!r}")
