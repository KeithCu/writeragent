# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2027 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for tool_loop_actions."""

from __future__ import annotations

from typing import Any

from plugin.chatbot.chat_session import ChatSession
from plugin.chatbot.tool_loop_actions import mark_untitled_document_modified
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from tests.testing_utils import TestingFactory


@native_test
def test_untitled_doc_with_chat_stays_modified_after_undo(ctx: Any) -> None:
    """Undoing typing made before a chat send must leave an untitled Writer doc modified."""
    doc = get_desktop(ctx).loadComponentFromURL(
        "private:factory/swriter",
        "_blank",
        0,
        (create_property_value("Hidden", True),),
    )
    try:
        doc.setModified(False)
        text = doc.getText()
        text.insertString(text.getEnd(), "draft", False)
        assert doc.isModified() is True

        mark_untitled_document_modified(doc, ChatSession(session_id="doc-undo-test"))
        assert doc.isModified() is True

        undo_mgr = doc.getUndoManager()
        undos = 0
        while undo_mgr.isUndoPossible():
            undo_mgr.undo()
            undos += 1
        assert undos >= 1
        assert doc.isModified() is True
    finally:
        TestingFactory.close_doc(doc)
