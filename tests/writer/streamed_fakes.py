# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared Writer selection and document fakes for test_streamed_edit.py and test_editselection.py."""
from types import SimpleNamespace

from plugin.tests.testing_utils import FakeUnoEnum


class _Buffer:
    def __init__(self, doc=None, text="initial"):
        self.doc = doc
        self.text = text
        self.spans = []
        self.writes = []
        self.fail_once_on = None
        self.fail_always_on = None

    def span(self, start=0, end=None):
        if end is None:
            end = len(self.text)
        s = _Span(self, start, end)
        self.spans.append(s)
        return s

    def createTextCursorByRange(self, rng):
        return self.span(rng.start, rng.end)

    def _replace(self, span, value):
        if self.fail_always_on is not None and value == self.fail_always_on:
            raise RuntimeError("setString failed")
        if self.fail_once_on is not None and value == self.fail_once_on:
            self.fail_once_on = None
            raise RuntimeError("tracked write failed")
        recording = self.doc.getPropertyValue("RecordChanges") if self.doc is not None else False
        self.writes.append((recording, value))
        start, end = span.start, span.end
        old_len = end - start
        new_len = len(value)
        self.text = self.text[:start] + value + self.text[end:]
        for other in self.spans:
            if other is span:
                continue
            def _adj(pos):
                if pos > end:
                    pos -= old_len
                elif pos > start:
                    pos = start
                if pos >= start:
                    pos += new_len
                return pos
            other.start = _adj(other.start)
            other.end = _adj(other.end)
        span.start = start
        span.end = start + new_len


class _Span:
    def __init__(self, buf, start, end):
        self._buf = buf
        self.start = start
        self.end = end
        self.set_calls = []

    def getText(self):
        return self._buf

    def getStart(self):
        return self._buf.span(self.start, self.start)

    def getEnd(self):
        return self._buf.span(self.end, self.end)

    def getString(self):
        return self._buf.text[self.start:self.end]

    def setString(self, value):
        self.set_calls.append(value)
        self._buf._replace(self, value)


class MutableTextRange(_Span):
    def __init__(self, doc=None, text="initial"):
        buf = _Buffer(doc, text)
        super().__init__(buf, 0, len(text))
        buf.spans.append(self)


class _MockUndoManager:
    def __init__(self):
        self.entered = False
        self.left = False
        self.undone = False
        self.redo_cleared = False
        self.titles = []
        self.discard_empty_context = False
        self._open = False
        self.current_title = ""

    def isLocked(self) -> bool:
        return False

    def enterUndoContext(self, title: str) -> None:
        self.entered = True
        self._open = True
        self.current_title = title
        assert "WriterAgent" in title
        self.titles.insert(0, title)

    def leaveUndoContext(self) -> None:
        self.left = True
        if self._open:
            if self.discard_empty_context and self.titles and self.titles[0] == self.current_title:
                self.titles.pop(0)
            self._open = False

    def getAllUndoActionTitles(self):
        return tuple(self.titles)

    def isUndoPossible(self) -> bool:
        return not self._open and bool(self.titles)

    def undo(self) -> None:
        self.undone = True
        if self.titles:
            self.titles.pop(0)

    def clearRedo(self) -> None:
        self.redo_cleared = True


class MockDoc:
    def __init__(self, recording=True):
        self.props = {"RecordChanges": recording}
        self.writes = []
        self.undo = _MockUndoManager()

    def getPropertyValue(self, name):
        return self.props[name]

    def setPropertyValue(self, name, value):
        self.writes.append((name, value))
        self.props[name] = value

    def getUndoManager(self):
        return self.undo

    def getRedlines(self):
        return SimpleNamespace(
            hasElements=lambda: False,
            getCount=lambda: 0,
            createEnumeration=lambda: SimpleNamespace(hasMoreElements=lambda: False),
        )


class Portion:
    def __init__(self, portion_type, redline_type=None, text="x"):
        self._portion_type = portion_type
        self._redline_type = redline_type
        self._text = text

    def getPropertyValue(self, name):
        if name == "TextPortionType":
            return self._portion_type
        if name == "RedlineType":
            if self._redline_type is None:
                raise RuntimeError("no redline type")
            return self._redline_type
        raise RuntimeError(name)

    def getString(self):
        return self._text


class Paragraph:
    def __init__(self, portions):
        self._portions = list(portions)

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)

    def getString(self):
        return "".join(portion.getString() for portion in self._portions)

    def getPropertyValue(self, name):
        raise RuntimeError("paragraph has no %s" % name)


class RedlineCursor(MutableTextRange):
    """Cursor enumeration yields paragraphs; each paragraph yields portions."""

    def __init__(self, paragraphs):
        super().__init__()
        self._paragraphs = list(paragraphs)
        self.set_calls = []

    def setString(self, value):
        self.set_calls.append(value)
        super().setString(value)

    def createEnumeration(self):
        return FakeUnoEnum(self._paragraphs)


class PortionCursor(MutableTextRange):
    """Range whose own enumeration is the portion list (a paragraph selection)."""

    def __init__(self, portions):
        super().__init__()
        self._portions = list(portions)
        self.set_calls = []

    def setString(self, value):
        self.set_calls.append(value)
        super().setString(value)

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)


class _BoomEnum:
    def hasMoreElements(self):
        raise RuntimeError("enum failed")


class BoomCursor(MutableTextRange):
    def __init__(self):
        super().__init__()
        self.set_calls = []

    def setString(self, value):
        self.set_calls.append(value)
        super().setString(value)

    def createEnumeration(self):
        return _BoomEnum()


class _IndexSelection:
    def __init__(self, text_range):
        self._text_range = text_range

    def getCount(self):
        return 1

    def getByIndex(self, index):
        return self._text_range


class _MenuController:
    def __init__(self, text_range):
        self._selection = _IndexSelection(text_range)

    def getSelection(self):
        return self._selection


class MenuDoc(MockDoc):
    def __init__(self, text_range, recording=True):
        super().__init__(recording=recording)
        self.CurrentController = _MenuController(text_range)


def tracked_cursor(kind):
    return RedlineCursor([
        Paragraph([
            Portion("Text", text="Hello"),
            Portion("Redline", kind),
            Portion("Text", text="there"),
            Portion("Redline", kind),
        ])
    ])
