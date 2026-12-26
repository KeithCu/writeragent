# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for nbsp_normalize (the post-import U+00A0 pass)."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import body_texts, insert_named_table, reset_body


@native_test
def test_import_after_leading_table_restores_spaces_uno(ctx: Any) -> None:
    """A rewrite right after a leading table has its first character and a leading table normalized."""
    for recording in (False, True):
        for content in ("<p>&nbsp;Hello there</p>", "<table><tr><td>a &nbsp;b</td></tr></table><p>New words</p>"):
            case = (recording, content)
            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
                reset_body(doc, ctx, "Amber p3", "Tail")
                start = doc.getText().createTextCursor()
                start.gotoStart(False)
                insert_named_table(doc, "T1", 1, 1, at=start)
                doc.setPropertyValue("RecordChanges", recording)

                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx), target="search", old_content="Amber p3", content=content
                )

                assert res.get("status") == "ok", (case, res)
                if content.startswith("<table>"):
                    tables = doc.getTextTables()
                    new = [tables.getByName(n) for n in tables.getElementNames() if n != "T1"]
                    assert [t.getCellByName("A1").getString() for t in new] == ["a  b"], case
                else:
                    assert " Hello there" in "".join(body_texts(doc.getText())), (case, body_texts(doc.getText()))
