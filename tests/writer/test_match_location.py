# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Where a search match sits. No LibreOffice."""
from unittest.mock import MagicMock

import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException


def test_uno_read_probes_raise_on_disposal_and_default_otherwise():
    from plugin.writer.match_location import _prop, _safe_name, describe_match_location, enclosing_paragraph_text

    class RuntimeException(Exception):
        pass

    closed = MagicMock()
    closed.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        describe_match_location(closed, MagicMock())

    odd = MagicMock()
    odd.getText.side_effect = RuntimeException("uno")
    odd.getString.return_value = "raw"
    assert describe_match_location(odd, MagicMock()) == "body"
    assert enclosing_paragraph_text(odd, MagicMock()) == "raw"

    # getName/getPropertyValue failures still fall back to the attribute.
    obj = MagicMock()
    obj.getName.side_effect = RuntimeException("uno")
    obj.Name = "Shape 1"
    assert _safe_name(obj) == "Shape 1"
    obj.getPropertyValue.side_effect = RuntimeException("uno")
    obj.CellName = "B2"
    assert _prop(obj, "CellName") == "B2"


def test_header_footer_label_disposed_style_walk_propagates():
    from plugin.writer.match_location import _header_footer_label

    fake_text = MagicMock()
    fake_text.ImplementationName = "SwXHeadFootText"
    doc = MagicMock()
    doc.getStyleFamilies.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        _header_footer_label(fake_text, doc)


def test_location_labeler_cache_does_not_alias_reused_id():
    """The labeler's cache keeps each header/footer text alive so its id cannot be reused for another text while cached."""
    import gc
    import weakref

    from plugin.writer.match_location import LocationLabeler

    class FakeHeadFoot:
        ImplementationName = "SwXHeadFootText"

        def __init__(self, kind: str) -> None:
            self.kind = kind

        def __eq__(self, other: object) -> bool:
            return isinstance(other, FakeHeadFoot) and self.kind == other.kind

        def __hash__(self) -> int:
            return hash(self.kind)

        def createTextCursorByRange(self, _start):
            cur = MagicMock()
            cur.getPropertyValue.return_value = None
            return cur

    class FakePageStyle:
        def getName(self):
            return "Standard"

        def isInUse(self):
            return True

        HeaderText = FakeHeadFoot("header")
        FooterText = FakeHeadFoot("footer")

    styles = MagicMock()
    styles.getCount.return_value = 1
    styles.getByIndex.return_value = FakePageStyle()
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = styles
    doc.getDocumentIndexes.return_value.hasElements.return_value = False

    def _found(text_obj):
        found = MagicMock()
        found.getText.return_value = text_obj
        found.getStart.return_value = MagicMock()
        return found

    labeler = LocationLabeler(doc)
    first_text = FakeHeadFoot("header")
    first_ref = weakref.ref(first_text)
    assert labeler.describe(_found(first_text)) == "header (page style 'Standard')"
    del first_text
    gc.collect()
    assert first_ref() is not None

    second_text = FakeHeadFoot("footer")
    assert labeler.describe(_found(second_text)) == "footer (page style 'Standard')"
