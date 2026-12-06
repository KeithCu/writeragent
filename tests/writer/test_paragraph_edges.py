# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer paragraph-edge growth helpers (plugin/writer/paragraph_edges.py)."""
from unittest.mock import MagicMock

import pytest

from plugin.tests.testing_utils import FakeUnoEnum
from plugin.writer.paragraph_edges import grow_to_paragraph_over_edge_space


class _StrRange:
    """A [a, b) range over a string, with paragraph-edge moves for grow_to_paragraph_over_edge_space."""

    def __init__(self, text, a, b, *, portions=None):
        self.text, self.a, self.b = text, a, b
        self._portions = portions

    def getText(self):
        return self.text

    def getStart(self):
        return _StrRange(self.text, self.a, self.a, portions=self._portions)

    def getEnd(self):
        return _StrRange(self.text, self.b, self.b, portions=self._portions)

    def getString(self):
        return self.text.s[self.a:self.b]

    def createEnumeration(self):
        kinds = self._portions if self._portions is not None else ["Text"]
        portions = []
        for kind in kinds:
            portion = MagicMock()
            portion.getPropertyValue.return_value = kind
            portions.append(portion)
        para = MagicMock()
        para.createEnumeration.return_value = FakeUnoEnum(portions)
        return FakeUnoEnum([para])

    def isStartOfParagraph(self):
        return self.a == 0 or self.text.s[self.a - 1] == "\n"

    def isEndOfParagraph(self):
        return self.b == len(self.text.s) or self.text.s[self.b] == "\n"

    def gotoStartOfParagraph(self, expand):
        nl = self.text.s.rfind("\n", 0, self.a)
        pos = 0 if nl == -1 else nl + 1
        self.a = pos
        if not expand:
            self.b = pos

    def gotoEndOfParagraph(self, expand):
        nl = self.text.s.find("\n", self.b)
        pos = len(self.text.s) if nl == -1 else nl
        self.b = pos
        if not expand:
            self.a = pos

    def gotoRange(self, other, expand):
        if expand:
            self.b = other.b
        else:
            self.a = self.b = other.a


class _StrText:
    def __init__(self, s, *, portions=None):
        self.s = s
        self._portions = portions

    def createTextCursorByRange(self, rng):
        return _StrRange(self, rng.a, rng.b, portions=self._portions)

    def match(self, word):
        at = self.s.index(word)
        return _StrRange(self, at, at + len(word), portions=self._portions)


@pytest.mark.parametrize("body, word, expected", [
    ("KEY trail ", "KEY trail", "KEY trail "),
    ("  lead KEY", "lead KEY", "  lead KEY"),
    ("\u202fLead KEY\t", "Lead KEY", "\u202fLead KEY\t"),
    ("Alpha\nKEY trail \nOmega", "KEY trail", "KEY trail "),
    # Partial match with non-space text outside must stay partial
    ("Alpha before.", "Alpha", "Alpha"),
    ("Alpha KEY trail ", "KEY trail", "KEY trail"),
])
def test_grow_to_paragraph_over_edge_space(body, word, expected):
    text = _StrText(body)
    assert grow_to_paragraph_over_edge_space(text.match(word), spaces=True).getString() == expected


def test_grow_to_paragraph_over_edge_space_anchor_keeps_edge_spaces():
    text = _StrText("KEY trail ")
    found = text.match("KEY trail")
    assert grow_to_paragraph_over_edge_space(found, spaces=False) is found


def test_grow_to_paragraph_over_edge_space_skips_non_text_portions():
    text = _StrText("KEY trail ", portions=["Annotation"])
    found = text.match("KEY trail")
    assert grow_to_paragraph_over_edge_space(found, spaces=True) is found


def test_grow_to_paragraph_over_edge_space_raises_when_enumeration_fails():
    class _FailingRange(_StrRange):
        def createEnumeration(self):
            raise RuntimeError("enumeration failed")

    class _FailingText(_StrText):
        def createTextCursorByRange(self, rng):
            return _FailingRange(self, rng.a, rng.b, portions=self._portions)

    text = _FailingText("KEY trail ")
    with pytest.raises(RuntimeError, match="enumeration failed"):
        grow_to_paragraph_over_edge_space(text.match("KEY trail"), spaces=True)
