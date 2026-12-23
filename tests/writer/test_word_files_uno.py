# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write over a folder of real Word files, set in ``WRITERAGENT_WORD_FILES``.

For every ``.docx`` in the folder, the whole document and then one paragraph of each kind are
read with ``get_content`` and written back unchanged with ``apply_content``. A printed line per
write says ``same``, ``hidden`` (only properties no reader can see changed), ``refused`` with the
tool's code, ``FAILED`` with an error the tool did not plan for, or ``VISIBLE`` with what changed.
The test fails on those last two. The files stay out of the repository: see docs/writer/real-document-corpus.md.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.writer.roundtrip import block_span_for, content_str, differences, snapshot, visible
from tests.writer.test_corpus_uno import _opened

_PARAGRAPHS_PER_FILE = 8


def _paragraphs(elements: list[dict[str, Any]], place: str = "body") -> Iterator[tuple[str, dict[str, Any]]]:
    for item in elements:
        if "table" in item:
            for _name, _text, _props, inner in item["cells"]:
                yield from _paragraphs(inner, "cell")
        elif item["text"].strip():
            yield place, item


def _one_of_each_kind(snap: dict[str, Any]) -> list[tuple[str, str]]:
    """Place and text of the first paragraph of each style, list state, alignment and mix of runs."""
    found = list(_paragraphs(snap["body"]))
    picked: dict[tuple[Any, ...], tuple[str, str]] = {}
    for place, para in found:
        text = para["text"]
        # A search for text that stands in the document twice is refused as ambiguous.
        if sum(text in other["text"] for _place, other in found) > 1:
            continue
        runs = tuple(sorted({run[0] for run in para["runs"]}))
        looks = min(len({run[1] for run in para["runs"] if run[0] == "text"}), 3)
        kind = (place, para["ParaStyleName"], bool(para["ListLabelString"]), para["ParaAdjust"], runs, looks, "\t" in text)
        picked.setdefault(kind, (place, text))
    return list(picked.values())[:_PARAGRAPHS_PER_FILE]


def _outcome(before: dict[str, Any], doc: Any, wrote: dict[str, Any]) -> tuple[str, str]:
    after = snapshot(doc)
    seen = differences(visible(before), visible(after))
    if seen:
        return "VISIBLE", "; ".join(seen)[:600]
    if wrote.get("code") == "TOOL_EXECUTION_ERROR":
        return "FAILED", str(wrote.get("message"))
    if wrote.get("status") != "ok":
        return "refused", str(wrote.get("code") or wrote.get("message"))
    return ("hidden" if after != before else "same"), ""


def _check_file(ctx: Any, path: Path) -> Iterator[tuple[str, str, str]]:
    """Yield ``(what was written, outcome, detail)`` for each write-back."""

    def tool(doc: Any, name: str, **args: Any) -> dict[str, Any]:
        return TestingFactory.execute_tool(doc, ctx, name, args, doc_type="writer")

    with _opened(ctx, path) as doc:
        before = snapshot(doc)
        read = tool(doc, "get_content")
        assert read.get("status") == "ok", read
        yield "document", *_outcome(before, doc, tool(doc, "apply_content", target="full_document", content=read["content"]))
    html = content_str(read["content"])
    with ExitStack() as stack:
        doc = None
        for place, text in _one_of_each_kind(before):
            span = block_span_for(html, text)
            if span is None:
                yield f"{place} {text[:40]!r}", "not found in the read", ""
                continue
            if doc is None:
                doc = stack.enter_context(_opened(ctx, path))
            wrote = tool(doc, "apply_content", target="search", old_content=span[2], content=span[2])
            outcome, detail = _outcome(before, doc, wrote)
            yield f"{place} {text[:40]!r}", outcome, detail
            if outcome in ("VISIBLE", "hidden"):
                # Later paragraphs are checked on a fresh copy, so one change is reported once.
                stack.pop_all().close()
                doc = None


@native_test(timeout=7200)
def test_word_files_uno(ctx: Any) -> None:
    folder = os.environ.get("WRITERAGENT_WORD_FILES")
    if not folder:
        raise unittest.SkipTest("set WRITERAGENT_WORD_FILES to a folder of .docx files")
    sources = sorted(Path(folder).glob("*.docx"))
    assert sources, f"no .docx files in {folder}"
    totals: Counter[str] = Counter()
    damaged: list[str] = []
    for source in sources:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            copy = Path(work) / "in.docx"
            shutil.copyfile(source, copy)
            for what, outcome, detail in _check_file(ctx, copy):
                line = f"{source.name} {what}: {outcome} {detail}".rstrip()
                print(line, flush=True)
                totals[outcome] += 1
                if outcome in ("VISIBLE", "FAILED"):
                    damaged.append(line)
    print(dict(totals), flush=True)
    assert not damaged, "\n".join(damaged)
