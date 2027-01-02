# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for grammar persistence and language changes."""

from __future__ import annotations

from typing import Any
from com.sun.star.beans import PropertyValue
from plugin.testing_runner import native_test
from tests.testing_utils import with_native_doc


@native_test
@with_native_doc("writer")
def test_apply_language_change_retags_only_matching_paragraph(ctx: Any, doc: Any) -> None:
    """When multiple paragraphs contain the same sentence, only the one matching paragraph_text is retagged."""
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_worker import apply_language_change

    try:
        text = doc.getText()
        cursor = text.createTextCursor()
        # Paragraph 1
        para1_text = "Before text. This is a duplicate sentence. After text 1."
        text.insertString(cursor, para1_text, False)
        # Paragraph 2
        text.insertControlCharacter(cursor, 0, False)
        para2_text = "Different context. This is a duplicate sentence. After text 2."
        text.insertString(cursor, para2_text, False)

        doc_id = "test-retag-doc"
        gp.grammar_registry.clear_all()
        dp = gp.get_persistence(doc_id, model=doc)
        assert dp is not None

        # Apply language change targeting the duplicate sentence in paragraph 2
        success = apply_language_change(
            doc_id,
            "This is a duplicate sentence.",
            "fr-FR",
            start_pos=19,
            paragraph_text=para2_text,
        )
        assert success is True

        enum = text.createEnumeration()
        p1 = enum.nextElement()
        p2 = enum.nextElement()

        p2_cursor = text.createTextCursorByRange(p2.getStart())
        p2_cursor.goRight(19, False)
        p2_cursor.goRight(len("This is a duplicate sentence."), True)
        loc2 = p2_cursor.getPropertyValue("CharLocale")
        assert loc2.Language == "fr" and loc2.Country == "FR"

        p1_cursor = text.createTextCursorByRange(p1.getStart())
        p1_cursor.goRight(13, False)
        p1_cursor.goRight(len("This is a duplicate sentence."), True)
        loc1 = p1_cursor.getPropertyValue("CharLocale")
        assert not (loc1.Language == "fr" and loc1.Country == "FR")
    finally:
        gp.grammar_registry.clear_all()


@native_test
@with_native_doc("writer")
def test_store_to_url_keeps_clean_source_doc_unmodified(ctx: Any, doc: Any) -> None:
    """Saving a copy via storeToURL (.odt and .docx) writes grammar cache without dirtying the clean source."""
    import os
    import tempfile
    import zipfile
    import uno
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_proofread_locale import GRAMMAR_DOC_CACHE_UDPROP

    doc_id = "test-copy-clean-doc"
    gp.grammar_registry.clear_all()
    try:
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "A clean sentence for save a copy.", False)

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_path = os.path.join(tmpdir, "source.odt")
            copy_odt = os.path.join(tmpdir, "copy.odt")
            copy_docx = os.path.join(tmpdir, "copy.docx")

            doc.storeAsURL(uno.systemPathToFileUrl(orig_path), ())
            assert doc.isModified() is False

            dp = gp.get_persistence(doc_id, model=doc)
            assert dp is not None
            dp.ensure_identity("llm:test-model")
            dp.put("fp_copy_test", "en-US", [])

            doc.storeToURL(uno.systemPathToFileUrl(copy_odt), ())
            assert doc.isModified() is False

            docx_filter = PropertyValue()
            docx_filter.Name = "FilterName"
            docx_filter.Value = "MS Word 2007 XML"
            doc.storeToURL(uno.systemPathToFileUrl(copy_docx), (docx_filter,))
            assert doc.isModified() is False

            with zipfile.ZipFile(copy_odt) as zf:
                meta_xml = zf.read("meta.xml").decode("utf-8")
            assert GRAMMAR_DOC_CACHE_UDPROP in meta_xml
            assert "fp_copy_test" in meta_xml

            with zipfile.ZipFile(copy_docx) as zf:
                custom_xml = zf.read("docProps/custom.xml").decode("utf-8")
            assert GRAMMAR_DOC_CACHE_UDPROP in custom_xml
            assert "fp_copy_test" in custom_xml
    finally:
        gp.grammar_registry.clear_all()
