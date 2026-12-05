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
