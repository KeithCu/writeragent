# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO tests: _range_holds_as_char_graphic must hold only for the target's own character.

Probe findings (2026-12-11, LibreOffice 26.8, headless): a text cursor's one-character
expansion with an empty getString() is any as-char object, not only the target graphic: a
neighbouring as-char graphic or text frame, a comment anchor, a page-number field. At the end
of a paragraph, table cell or document goRight(1, True) fails and leaves an empty range.
"""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from plugin.testing_runner import native_test
from plugin.vision.vision_egress import _range_holds_as_char_graphic, _should_step_over_as_char_graphic
from tests.testing_utils import logo_32_path, with_native_doc


def _graphic(doc: Any, name: str) -> Any:
    g = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    g.setPropertyValue("AnchorType", AS_CHARACTER)
    g.setPropertyValue("Width", 1000)
    g.setPropertyValue("Height", 1000)
    g.setName(name)
    return g


def _frame(doc: Any, name: str) -> Any:
    f = doc.createInstance("com.sun.star.text.TextFrame")
    f.setPropertyValue("AnchorType", AS_CHARACTER)
    f.setPropertyValue("Width", 1000)
    f.setPropertyValue("Height", 1000)
    f.setName(name)
    return f


def _build(text: Any, parts: list[Any]) -> None:
    """Fill *text* from strings and TextContent objects, in order, appending at the end."""
    text.setString("")
    cur = text.createTextCursor()
    for part in parts:
        cur.gotoEnd(False)
        if isinstance(part, str):
            text.insertString(cur, part, False)
        else:
            text.insertTextContent(cur, part, False)


def _at(text: Any, chars: int) -> Any:
    cur = text.createTextCursor()
    cur.gotoStart(False)
    if chars:
        cur.goRight(chars, False)
    return cur


def _holds(text: Any, cursor: Any, target: Any) -> bool:
    """The production probe: one character to the right of *cursor*."""
    probe = text.createTextCursorByRange(cursor)
    probe.goRight(1, True)
    return bool(_range_holds_as_char_graphic(probe, target))


def _check(failures: list[str], label: str, text: Any, cursor: Any, target: Any, expected: bool) -> None:
    got = _holds(text, cursor, target)
    if got is not expected:
        failures.append("%s: expected %s, got %s" % (label, expected, got))
    step = _should_step_over_as_char_graphic(cursor, target)
    if step is not expected:
        failures.append("%s (step-over wrapper): expected %s, got %s" % (label, expected, step))


@native_test
@with_native_doc("writer", reuse=False)
def test_range_holds_as_char_graphic_neighbours_uno(ctx: Any, doc: Any) -> None:
    failures: list[str] = []
    text = doc.getText()
    # AB[G1][G2]CD: the character right of G1 is another graphic.
    g1, g2 = _graphic(doc, "G1"), _graphic(doc, "G2")
    _build(text, ["AB", g1, g2, "CD"])
    _check(failures, "adjacent: before G1, target G1", text, _at(text, 2), g1, True)
    _check(failures, "adjacent: before G2, target G2", text, _at(text, 3), g2, True)
    _check(failures, "adjacent: after G1, target G1 (G2 is right of it)", text, _at(text, 3), g1, False)
    _check(failures, "adjacent: before G1, target G2", text, _at(text, 2), g2, False)
    _check(failures, "adjacent: after G2, target G2 (text right of it)", text, _at(text, 4), g2, False)
    # Other empty-string as-char objects right of the cursor are never the target.
    other = _graphic(doc, "OTHER")
    for label, make in (
        ("comment anchor", lambda: doc.createInstance("com.sun.star.text.textfield.Annotation")),
        ("as-char text frame", lambda: _frame(doc, "FR1")),
        ("page-number field", lambda: doc.createInstance("com.sun.star.text.textfield.PageNumber")),
        ("footnote", lambda: doc.createInstance("com.sun.star.text.Footnote")),
        ("other graphic", lambda: _graphic(doc, "OTHER2")),
    ):
        _build(text, ["AB", make(), "CD"])
        _check(failures, "%s right of cursor, target OTHER" % label, text, _at(text, 2), other, False)
    # Text-only ranges.
    g3 = _graphic(doc, "G3")
    _build(text, ["AB", g3, "CD"])
    _check(failures, "text-only: at start", text, _at(text, 0), g3, False)
    _check(failures, "text-only: after C", text, _at(text, 4), g3, False)
    _check(failures, "cursor on the graphic", text, _at(text, 2), g3, True)
    _check(failures, "cursor after the graphic", text, _at(text, 3), g3, False)
    # The anchor of a real as-char graphic is the position of its own character.
    anchor_cursor = text.createTextCursorByRange(g3.getAnchor())
    _check(failures, "cursor from the graphic's own anchor", text, anchor_cursor, g3, True)
    assert not failures, "\n".join(failures)


@native_test
@with_native_doc("writer", reuse=False)
def test_range_holds_as_char_graphic_boundaries_and_tables_uno(ctx: Any, doc: Any) -> None:
    failures: list[str] = []
    text = doc.getText()
    # Last character of the document: goRight(1, True) cannot move, the range stays empty.
    g = _graphic(doc, "B1")
    _build(text, ["AB", g])
    _check(failures, "graphic last in document: before", text, _at(text, 2), g, True)
    probe = text.createTextCursorByRange(_at(text, 3))
    assert probe.goRight(1, True) is False
    assert _range_holds_as_char_graphic(probe, g) is False, "empty range at document end is not the graphic"
    # Graphic at paragraph end; next paragraph has text.
    g = _graphic(doc, "B2")
    _build(text, ["AB", g])
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Next", False)
    _check(failures, "paragraph end: before", text, _at(text, 2), g, True)
    _check(failures, "paragraph end: after (paragraph break right of it)", text, _at(text, 3), g, False)
    # Graphic at paragraph start.
    g = _graphic(doc, "B3")
    _build(text, [g, "CD"])
    _check(failures, "paragraph start: before", text, _at(text, 0), g, True)
    _check(failures, "paragraph start: after", text, _at(text, 1), g, False)
    # Table: A1 = AB[G]CD, B1 empty, A2 = only a graphic.
    g, g2 = _graphic(doc, "T1"), _graphic(doc, "T2")
    text.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.createTextCursor(), tbl, False)
    a1 = tbl.getCellByName("A1").getText()
    _build(a1, ["AB", g, "CD"])
    _check(failures, "cell A1: before G", a1, _at(a1, 2), g, True)
    _check(failures, "cell A1: after G", a1, _at(a1, 3), g, False)
    b1 = tbl.getCellByName("B1").getText()
    probe = b1.createTextCursor()
    probe.goRight(1, True)
    assert _range_holds_as_char_graphic(probe, g) is False, "empty cell range must not hold a graphic of another cell"
    a2 = tbl.getCellByName("A2").getText()
    _build(a2, [g2])
    _check(failures, "cell A2 only G: before", a2, _at(a2, 0), g2, True)
    probe = a2.createTextCursorByRange(_at(a2, 1))
    assert probe.goRight(1, True) is False
    assert _range_holds_as_char_graphic(probe, g2) is False, "empty range at cell end is not the graphic"
    assert not failures, "\n".join(failures)
