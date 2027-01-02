# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Live Writer checks for plugin.chatbot.rich_text_paste hidden-doc rendering."""

from __future__ import annotations

from unittest.mock import patch

from plugin.testing_runner import native_test


@native_test
def test_failed_message_keeps_earlier_formatting(ctx):
    """Rolling back a failed hidden-doc message deletes only its own span, not earlier formatting."""
    from plugin.chatbot import rich_text_paste
    from plugin.chatbot.rich_text_paste import (
        configure_hidden_writer_for_chat,
        create_hidden_html_writer,
        render_messages_to_hidden_doc,
    )
    from plugin.framework.scratch_writer import close_scratch_document
    from plugin.framework.uno_context import enum_has_more

    real_append = rich_text_paste.append_rich_text_with_span
    calls = {"n": 0}

    def _fail_third(doc, text, role="assistant", style_window=None, *, sheet_names=None):
        calls["n"] += 1
        ok, added = real_append(doc, text, role=role, style_window=style_window, sheet_names=sheet_names)
        if calls["n"] == 3:
            return False, ""
        return ok, added

    items = [
        ("user", "q1"),
        (
            "assistant",
            "<p><b>bold</b> text</p><ul><li>alpha</li><li>beta</li></ul>"
            "<table><tr><td>h1</td><td>h2</td></tr><tr><td>c1</td><td>c2</td></tr></table>",
        ),
        (
            "assistant",
            "<p>will fail <i>x</i></p><table><tr><td>t2</td></tr></table>",
        ),
    ]

    doc = create_hidden_html_writer(ctx)
    assert doc is not None
    try:
        configure_hidden_writer_for_chat(doc)
        with patch.object(rich_text_paste, "append_rich_text_with_span", side_effect=_fail_third):
            render_messages_to_hidden_doc(doc, items)

        bold_weights = []
        list_items = {}
        paras = doc.getText().createEnumeration()
        while enum_has_more(paras):
            para = paras.nextElement()
            if not para.supportsService("com.sun.star.text.Paragraph"):
                continue
            para_text = para.getString().strip()
            if para_text in ("alpha", "beta"):
                list_items[para_text] = bool(para.getPropertyValue("NumberingIsNumber"))
            portions = para.createEnumeration()
            while enum_has_more(portions):
                portion = portions.nextElement()
                if portion.getString() == "bold":
                    bold_weights.append(float(portion.CharWeight))

        assert bold_weights and bold_weights[0] == 150.0, "bold run lost: %r" % bold_weights
        assert list_items == {"alpha": True, "beta": True}, "list numbering lost: %r" % list_items
        assert doc.getTextTables().getCount() == 1, "expected Table1 kept and Table2 deleted, got %d" % doc.getTextTables().getCount()

        body = doc.getText().getString()
        assert "Assistant:" in body, "missing Assistant label in body: %r" % body
        tail = body.rsplit("Assistant:", 1)[-1]
        assert "will fail x" in tail and "t2" in tail, "plain fallback row missing at tail: %r" % body
        assert "<" not in body, "raw tags left in body: %r" % body
    finally:
        close_scratch_document(doc)

    # Also exercise the empty-body (anchor is None) rollback branch, including a leading table.
    def _fail_first(doc, text, role="assistant", style_window=None, *, sheet_names=None):
        real_append(doc, text, role=role, style_window=style_window, sheet_names=sheet_names)
        return False, ""

    first_doc = create_hidden_html_writer(ctx)
    assert first_doc is not None
    try:
        configure_hidden_writer_for_chat(first_doc)
        with patch.object(rich_text_paste, "append_rich_text_with_span", side_effect=_fail_first):
            render_messages_to_hidden_doc(
                first_doc,
                [("assistant", "<p>first fails</p><table><tr><td>t1</td></tr></table>")],
            )
        assert first_doc.getTextTables().getCount() == 0, "failed first message left its table"
        first_body = first_doc.getText().getString()
        assert "first fails" in first_body and "<" not in first_body, first_body
    finally:
        close_scratch_document(first_doc)
