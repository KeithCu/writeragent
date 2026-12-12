# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared in-memory Writer document fake for search, selection and apply-content unit tests."""
import re
from unittest.mock import MagicMock, patch

from plugin.tests.testing_utils import TestingFactory
from plugin.writer.apply_document_content import ApplyDocumentContent


class _SampleFakeCursor:
    def __init__(self, doc, pos=0):
        self.doc = doc
        self.pos = pos
        self.end_pos = pos

    def gotoStart(self, select=False):
        self.pos = 0
        if not select:
            self.end_pos = 0

    # This fake treats the entire document as a single paragraph.
    def gotoStartOfParagraph(self, select=False):
        self.gotoStart(select)

    def gotoEndOfParagraph(self, select=False):
        n = len(self.doc.text)
        self.end_pos = n
        if not select:
            self.pos = n

    def getStart(self):
        return _SampleFakeCursor(self.doc, self.pos)

    def getEnd(self):
        return _SampleFakeCursor(self.doc, self.end_pos)

    def gotoRange(self, r, select=False):
        target = r.pos if hasattr(r, "pos") else r
        if select:
            self.end_pos = target
        else:
            self.pos = target
            self.end_pos = target

    def getString(self):
        return self.doc.text[self.pos:self.end_pos]

    def goLeft(self, count=1, select=False):
        return False

    def goRight(self, count=1, select=False):
        return False

    def getPropertyValue(self, name):
        return None

    def createEnumeration(self):
        return self.doc.createEnumeration()


class _SampleFakeRange:
    def __init__(self, doc, start, end):
        self.doc = doc
        self.start = start
        self.end = end

    @property
    def pos(self):
        return self.start

    def getString(self):
        return self.doc.text[self.start:self.end]

    def getStart(self):
        return _SampleFakeCursor(self.doc, self.start)

    def getEnd(self):
        return _SampleFakeCursor(self.doc, self.end)

    def getText(self):
        return self.doc


class _SampleFakeSearchDescriptor:
    def __init__(self):
        self.SearchString = ""
        self.SearchCaseSensitive = False
        self.SearchRegularExpression = False


class SampleFakeDoc:
    def __init__(self, text):
        self.text = text
        self.controller = MagicMock()
        self.controller.getViewCursor.return_value = MagicMock()
        um = MagicMock()
        um.isLocked.return_value = False
        self.getUndoManager = MagicMock(return_value=um)
        # A document with no indexes and no sections.
        self.getDocumentIndexes = MagicMock(return_value=MagicMock(hasElements=MagicMock(return_value=False)))
        self.getTextSections = MagicMock(return_value=MagicMock(hasElements=MagicMock(return_value=False)))

    def getCurrentController(self):
        return self.controller

    def getText(self):
        return self

    def createEnumeration(self):
        enum = MagicMock()
        enum.hasMoreElements.return_value = False
        return enum

    def compareRegionStarts(self, left, right):
        lp = left.pos
        rp = right.pos
        return 1 if lp < rp else (-1 if lp > rp else 0)

    def createTextCursor(self):
        return _SampleFakeCursor(self, 0)

    def createTextCursorByRange(self, r):
        pos = r.pos if hasattr(r, "pos") else r
        return _SampleFakeCursor(self, pos)

    def createSearchDescriptor(self):
        return _SampleFakeSearchDescriptor()

    def _find_from(self, sd, start_pos):
        pat = sd.SearchString
        hay = self.text[start_pos:]
        if getattr(sd, "SearchRegularExpression", False):
            flags = 0 if getattr(sd, "SearchCaseSensitive", False) else re.IGNORECASE
            m = re.search(pat, hay, flags)
            if m:
                return _SampleFakeRange(self, start_pos + m.start(), start_pos + m.end())
            return None
        cs = getattr(sd, "SearchCaseSensitive", False)
        hay_cmp = hay if cs else hay.lower()
        pat_cmp = pat if cs else pat.lower()
        idx = hay_cmp.find(pat_cmp)
        if idx != -1:
            return _SampleFakeRange(self, start_pos + idx, start_pos + idx + len(pat))
        return None

    def findFirst(self, sd):
        return self._find_from(sd, 0)

    def findNext(self, pos_or_range, sd):
        start = pos_or_range.pos if hasattr(pos_or_range, "pos") else (pos_or_range if isinstance(pos_or_range, int) else 0)
        return self._find_from(sd, start)

    def getDrawPage(self):
        dp = MagicMock()
        dp.getCount.return_value = 0
        return dp

    def getTextFields(self):
        tf = MagicMock()
        tf.createEnumeration.return_value.hasMoreElements.return_value = False
        return tf

    def getRedlines(self):
        rl = MagicMock()
        rl.getCount.return_value = 0
        return rl


def sample_apply_replace(doc, old_content, content, *, all_matches=False, case_sensitive=None) -> dict:
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    def fake_replace_preserving(model, target_range, new_text, *args, **kwargs):
        model.text = model.text[:target_range.start] + new_text + model.text[target_range.end:]

    kwargs = {"content": [content], "target": "search", "old_content": old_content}
    if all_matches:
        kwargs["all_matches"] = True
    if case_sensitive is not None:
        kwargs["case_sensitive"] = case_sensitive

    with patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.edit_review_wait_seconds", return_value=0), \
         patch("plugin.writer.surgical_replace.replace_preserving_format", side_effect=fake_replace_preserving), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=MagicMock()):
        return ApplyDocumentContent().execute(ctx, **kwargs)
