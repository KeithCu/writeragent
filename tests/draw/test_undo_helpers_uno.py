# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the Draw/Impress text undo helpers."""

from com.sun.star.style.ParagraphAdjust import CENTER
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool, settled_shapes


def _paragraphs(shape):
    penum = shape.getText().createEnumeration()
    paras = []
    while enum_has_more(penum):
        paras.append(penum.nextElement())
    return paras


def _look(shape):
    return [
        (p.getString(), p.getPropertyValue("NumberingLevel"), p.getPropertyValue("CharHeight"), p.getPropertyValue("ParaAdjust"))
        for p in _paragraphs(shape)
    ]


@native_test
@with_native_doc("impress", reuse=False)
def test_undo_text_edit_with_direct_numbering_rules_uno(ctx, doc):
    """Paragraphs with their own NumberingRules (every .pptx paragraph has them) keep levels, sizes and alignment on Undo."""
    page = doc.getDrawPages().getByIndex(0)
    page.Layout = 1
    body = next(shape for shape in settled_shapes(page) if "OutlinerShape" in shape.getShapeType())
    xtext = body.getText()
    cur = xtext.createTextCursor()
    xtext.insertString(cur, "Top", False)
    cur.gotoEnd(False)
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.gotoEnd(False)
    xtext.insertString(cur, "Nested", False)

    top, nested = _paragraphs(body)
    top.setPropertyValue("NumberingLevel", 0)
    nested.setPropertyValue("NumberingLevel", 1)
    top.setPropertyValue("CharHeight", 27.0)
    top.setPropertyValue("ParaAdjust", CENTER)
    nested.setPropertyValue("CharHeight", 51.0)
    for para in (top, nested):
        # Writing the property back makes it DIRECT_VALUE, as PowerPoint import does.
        para.setPropertyValue("NumberingRules", para.getPropertyValue("NumberingRules"))
        assert para.getPropertyState("NumberingRules").value == "DIRECT_VALUE"

    before = _look(body)
    assert [row[1:3] for row in before] == [(0, 27.0), (1, 51.0)], before
    um = doc.getUndoManager()
    um.clear()

    res = exec_tool(doc, ctx, "placeholder_set_text", {"page": 0, "role": "body", "text": "New one\nNew two"})
    assert res.get("status") == "ok", res
    after = _look(body)

    um.undo()
    assert _look(body) == before

    um.redo()
    assert _look(body) == after
    assert body.getString() == "New one\nNew two"
