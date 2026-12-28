# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for the live fuzzer helper: user cursor, and hidden documents."""

from __future__ import annotations

from com.sun.star.beans import PropertyValue

from plugin.testing_runner import native_test
from scripts.mcp_live_fuzz_uno import Helper


def _dispatch(ctx, doc, command: str) -> None:
    helper = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.frame.DispatchHelper", ctx
    )
    helper.executeDispatch(doc.getCurrentController().getFrame(), command, "", 0, ())


def _type_at_user_line_end(ctx, doc, word: str) -> None:
    _dispatch(ctx, doc, ".uno:GoToStartOfDoc")
    _dispatch(ctx, doc, ".uno:GoToNextPara")
    _dispatch(ctx, doc, ".uno:GoLeft")
    view = doc.getCurrentController().getViewCursor()
    view.getText().insertString(view, word, False)


@native_test
def test_user_cursor_reaches_the_end_of_the_user_line(ctx):
    helper = Helper(ctx)
    spec = {
        "id": "d0",
        "kind": "writer",
        "title": "WAFuzz-cursor-d0",
        "anchor": "ANCHORd0",
        "user_line": "USERd0",
    }
    try:
        created = helper.create_docs([spec])
        assert created.get("ok"), created
        doc = helper.docs["d0"]
        _type_at_user_line_end(ctx, doc, " typed")
        first = str(doc.getText().getString() or "").splitlines()[0]
        assert first == "USERd0 typed", first

        text = doc.getText()
        end = text.getEnd()
        text.insertString(end, "\rAGENT", False)
        _type_at_user_line_end(ctx, doc, " more")
        first = str(doc.getText().getString() or "").splitlines()[0]
        assert first == "USERd0 typed more", first
    finally:
        helper.close_all()


@native_test
def test_snapshot_leaves_out_a_hidden_document(ctx):
    helper = Helper(ctx)
    hidden = None
    word = "HIDDENfuzz9z"
    try:
        prop = PropertyValue()
        prop.Name = "Hidden"
        prop.Value = True
        hidden = helper.desktop.loadComponentFromURL(
            "private:factory/swriter", "_blank", 0, (prop,)
        )
        hidden.getText().setString(word)
        snap = helper.snapshot()
        assert snap.get("ok"), snap
        for entry in snap["docs"]:
            assert word not in (entry.get("text") or ""), entry
    finally:
        if hidden is not None:
            try:
                hidden.close(True)
            except Exception:
                hidden.dispose()
        helper.close_all()
