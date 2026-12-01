# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity helper for Writer UNO tests.

Two entry points:
- ``assert_roundtrip(ctx, doc, op="full")`` snapshots *doc*, reads via ``get_content``, writes back
  via ``apply_content`` for each target selected by *op* (``"full"``, ``"paragraph"``, ``"list"``,
  or ``"span"``), and asserts the snapshot is unchanged. Returns the number of write-backs run.
- ``@roundtrip`` decorates a ``@with_native_doc("writer")`` test to run ``assert_roundtrip`` on the
  document's final state.

Normalisations (and nothing else):
- ``ListId`` is mapped to its order-of-first-appearance ordinal because write-backs generate new ids.
- Autostyle names (``P1``, ``T1``) are omitted; effective paragraph and character properties are
  compared instead.
- ``SoftPageBreak`` portions are skipped because they depend on layout.
- ``uno.Enum`` values are compared by ``.value``.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, Literal

import uno

from plugin.app import get_tools
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory, pinned_writer_tool_context
from tests.writer.doc_builders import body_elements

RoundTripOp = Literal["full", "paragraph", "list", "span"]
OPS: tuple[RoundTripOp, ...] = ("full", "paragraph", "list", "span")


class RoundtripMismatchError(AssertionError):
    """Raised when a read-then-write cycle changes the document snapshot."""

_CHAR = (
    "CharWeight",
    "CharPosture",
    "CharUnderline",
    "CharStrikeout",
    "CharEscapement",
    "CharHeight",
    "CharFontName",
    "CharColor",
    "CharBackColor",
    "CharStyleName",
    "HyperLinkURL",
)
_PARA = (
    "ParaStyleName",
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
)
_LIST = (
    "NumberingStyleName",
    "NumberingLevel",
    "ListLabelString",
    "NumberingIsNumber",
    "ParaIsNumberingRestart",
)
_TABLE = "com.sun.star.text.TextTable"


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, uno.Enum) else value


def _object(obj: Any) -> tuple[Any, ...]:
    if obj.supportsService("com.sun.star.text.TextFrame"):
        kind, text = "frame", obj.getText().getString()
    elif obj.supportsService("com.sun.star.text.TextGraphicObject"):
        kind, text = "graphic", ""
    else:
        return ("shape", obj.getName(), _plain(obj.getPropertyValue("AnchorType")))
    size = obj.getSize()
    return (kind, obj.getName(), _plain(obj.getPropertyValue("AnchorType")), size.Width, size.Height, text)


def _contents(range_: Any) -> list[tuple[Any, ...]]:
    found: list[tuple[Any, ...]] = []
    contents = range_.createContentEnumeration("com.sun.star.text.TextContent")
    while enum_has_more(contents):
        found.append(_object(contents.nextElement()))
    return found


def _paragraph(para: Any, lists: dict[str, int]) -> dict[str, Any]:
    runs: list[tuple[Any, ...]] = []
    portions = para.createEnumeration()
    while enum_has_more(portions):
        portion = portions.nextElement()
        kind = portion.getPropertyValue("TextPortionType")
        if kind == "SoftPageBreak":
            continue
        if kind == "Frame":
            runs.extend(("object", *obj) for obj in _contents(portion))
        elif kind != "Text":
            runs.append((kind,))
        elif portion.getString():
            look = tuple(_plain(portion.getPropertyValue(name)) for name in _CHAR)
            if runs and runs[-1][:2] == ("text", look):
                runs[-1] = ("text", look, runs[-1][2] + portion.getString())
            else:
                runs.append(("text", look, portion.getString()))
    list_id = para.getPropertyValue("ListId")
    return {
        "text": para.getString(),
        **{name: _plain(para.getPropertyValue(name)) for name in _PARA + _LIST},
        "list": lists.setdefault(list_id, len(lists)) if list_id else None,
        "runs": runs,
        "anchored": _contents(para),
    }


def snapshot(doc: Any) -> dict[str, Any]:
    """Return a normalised structural snapshot of *doc*'s body and redline count."""
    lists: dict[str, int] = {}
    body: list[dict[str, Any]] = []
    for item in body_elements(doc.getText()):
        if item.supportsService(_TABLE):
            body.append({"table": [(name, item.getCellByName(name).getString()) for name in item.getCellNames()]})
        else:
            body.append(_paragraph(item, lists))
    return {"body": body, "redlines": doc.getRedlines().getCount()}


def _differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    if before["redlines"] != after["redlines"]:
        return [f"redlines: {before['redlines']} -> {after['redlines']}"]
    old, new = before["body"], after["body"]
    if len(old) != len(new):
        return [f"{len(old)} -> {len(new)} body elements: {[e.get('text') for e in new]}"]
    diffs: list[str] = []
    for i, (a, b) in enumerate(zip(old, new)):
        if ("table" in a) != ("table" in b):
            diffs.append(f"[{i}] kind: {'table' if 'table' in a else 'paragraph'} -> {'table' if 'table' in b else 'paragraph'}")
            continue
        for key in a:
            if a[key] != b[key]:
                diffs.append(f"[{i}] {key}: {a[key]!r} -> {b[key]!r}")
    return diffs


def _select(doc: Any, first: int, last: int, inset: int = 0) -> None:
    text = doc.getText()
    elements = body_elements(text)
    cursor = text.createTextCursorByRange(elements[first].getStart())
    cursor.goRight(inset, False)
    end = text.createTextCursorByRange(elements[last].getEnd())
    end.goLeft(inset, False)
    cursor.gotoRange(end.getStart(), True)
    doc.getCurrentController().select(cursor)


def _ranges(op: RoundTripOp, before: dict[str, Any]) -> list[tuple[int, int, int]]:
    body = before["body"]
    # Skip empty paragraphs: a collapsed selection reads "", which apply_content refuses with INVALID_PARAM.
    paras = [i for i, e in enumerate(body) if "table" not in e and e["text"]]
    if op == "paragraph":
        return [(i, i, 0) for i in paras]
    if op == "list":
        groups: dict[int, list[int]] = {}
        for i in paras:
            # Skip chapter Outline numbering; it is controlled by heading levels rather than a list block.
            if body[i]["list"] is not None and body[i]["NumberingStyleName"] != "Outline":
                groups.setdefault(body[i]["list"], []).append(i)
        return [(g[0], g[-1], 0) for g in groups.values()]
    return [(paras[0], paras[-1], 1)] if len(paras) > 1 else []


def _write_back(ctx: Any, doc: Any, selected: tuple[int, int, int] | None) -> str:
    if selected is None:
        read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
        assert read.get("status") == "ok", read
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "full_document", "content": read["content"]}, doc_type="writer"
        )
    else:
        _select(doc, *selected)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="selection")
        assert read.get("status") == "ok", read
        wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=read["content"])
    assert wrote.get("status") == "ok", wrote
    return read["content"]


def assert_roundtrip(ctx: Any, doc: Any, op: RoundTripOp = "full") -> int:
    """Assert that read-then-write of *doc* under *op* leaves its snapshot unchanged."""
    before = snapshot(doc)
    targets: list[tuple[int, int, int] | None] = [None] if op == "full" else list(_ranges(op, before))
    for selected in targets:
        html = _write_back(ctx, doc, selected)
        changed = _differences(before, snapshot(doc))
        if changed:
            raise RoundtripMismatchError(
                f"{op} write-back of {selected or 'the document'} changed it:\n"
                + "\n".join(changed)
                + f"\nread: {html[:600]}"
            )
    return len(targets)


def roundtrip(test: Callable[..., None]) -> Callable[[Any, Any], None]:
    """Decorator under ``@with_native_doc("writer")`` that asserts ``full`` round-trip after the test."""

    @functools.wraps(test)
    def wrapper(ctx: Any, doc: Any) -> None:
        test(ctx=ctx, doc=doc)
        assert_roundtrip(ctx, doc)

    return wrapper
