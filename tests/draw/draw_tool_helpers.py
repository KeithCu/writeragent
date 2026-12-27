# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run registered tools against native Impress and Draw documents in UNO tests."""

from __future__ import annotations

import json
import time
from typing import Any

from plugin.doc.text_helpers import iter_elements
from plugin.tests.testing_utils import TestingFactory


def settle_urp() -> None:
    """Wait for async URP releases before looking up or enumerating the same object again."""
    time.sleep(0.05)


def settled_shape(page: Any, index: int) -> Any:
    """Wait for async URP ~SvxShape releases, then fetch *index* once.

    Releasing a tool's local UNO shape proxy sends an asynchronous one-way URP
    release on TID ``releasehack`` (binaryurp/source/bridge.cxx:
    Bridge::makeReleaseCall). If SvxShape::~SvxShape
    (svx/source/unodraw/unoshape.cxx) runs after SdrObject::getUnoShape
    (svx/source/svdraw/svdobj.cxx) creates a new wrapper for a fresh
    ``page.getByIndex``, it detaches the new wrapper. Settling once after a
    shape-creating tool and keeping the returned proxy alive lets later tools
    reuse the same wrapper with no further sleep.
    """
    settle_urp()
    return page.getByIndex(index)


def settled_shapes(page: Any) -> list[Any]:
    """Wait for async URP ~SvxShape releases, then fetch and hold every shape on *page*.

    See ``settled_shape`` for the URP release-race details.
    """
    settle_urp()
    return [page.getByIndex(i) for i in range(int(page.getCount()))]


def settled_text(text: Any) -> list[tuple[Any, list[Any]]]:
    """Wait for async URP releases, then return each paragraph of a shape's *text* with its portions, all held.

    SvxUnoTextContentEnumeration and SvxUnoTextRangeEnumeration (editeng/source/uno/unotext2.cxx)
    look through the text's live ranges, and a range leaves that list only in its destructor, which a
    release runs on another URP thread without SolarMutex. Creating an enumeration while an earlier
    paragraph or portion is being released can hand out the freed object: it lacks its interfaces, or
    soffice aborts on a corrupted heap. So no proxy is dropped until all are read.
    """
    settle_urp()
    return [(para, list(iter_elements(para.createEnumeration()))) for para in list(iter_elements(text.createEnumeration()))]


def exec_tool(doc: Any, ctx: Any, name: str, args: dict[str, Any], *, doc_type: str = "impress") -> Any:
    """Run tool *name* with *args* and return its result dict."""
    return TestingFactory.execute_tool(doc, ctx, name, args, doc_type=doc_type)


def exec_tool_json(doc: Any, ctx: Any, name: str, args: dict[str, Any], *, doc_type: str = "impress") -> str:
    """Run tool *name* and return its result as JSON text, for tests that parse or print it."""
    return json.dumps(exec_tool(doc, ctx, name, args, doc_type=doc_type))
