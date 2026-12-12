# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Writer document reads and report insert in text_analytics_egress."""

from __future__ import annotations

import pytest

from plugin.tests.testing_utils import DisposedException, FakeUnoEnum
from plugin.writer import text_analytics_egress as egress


def test_get_writer_sections_emits_heading_once(monkeypatch):
    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)
    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.build_heading_tree",
        lambda doc: {"children": [{"text": "Introduction", "para_index": 0, "children": []}]},
    )

    class FakeEl:
        def __init__(self, text, is_para=True):
            self.text = text
            self._is_para = is_para

        def supportsService(self, name):
            return self._is_para and name == "com.sun.star.text.Paragraph"

    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.get_string_without_tracked_deletions",
        lambda el, state=None: getattr(el, "text", ""),
    )

    class FakeDoc:
        def __init__(self, elements):
            self.elements = elements

        def getText(self):
            return self

        def createEnumeration(self):
            return FakeUnoEnum(self.elements)

    doc1 = FakeDoc([
        FakeEl("Introduction"),
        FakeEl("The body has enough words to pass the length filter easily."),
    ])
    secs1 = egress._get_writer_sections(doc1)
    expected1 = "Introduction\nThe body has enough words to pass the length filter easily."
    assert secs1 == [expected1]
    assert "Introduction\nIntroduction" not in secs1[0]

    # Second case: non-paragraph (table) before heading, para_index 1
    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.build_heading_tree",
        lambda doc: {"children": [{"text": "Introduction", "para_index": 1, "children": []}]},
    )
    doc2 = FakeDoc([
        FakeEl("Table content", is_para=False),
        FakeEl("Introduction"),
        FakeEl("This body is definitely long enough to remain."),
    ])
    secs2 = egress._get_writer_sections(doc2)
    expected2 = "Introduction\nThis body is definitely long enough to remain."
    assert secs2 == [expected2]


def test_get_writer_sections_fallback_calls_writer_text_once(monkeypatch):
    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)
    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.build_heading_tree",
        lambda doc: {"children": [{"text": "Hi", "para_index": 0, "children": []}]},
    )

    class FakeEl:
        def __init__(self, text):
            self.text = text

        def supportsService(self, name):
            return name == "com.sun.star.text.Paragraph"

    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.get_string_without_tracked_deletions",
        lambda el, state=None: getattr(el, "text", ""),
    )

    class FakeDoc:
        def getText(self):
            return self

        def createEnumeration(self):
            return FakeUnoEnum([FakeEl("Hi"), FakeEl("x")])

    call_count = 0

    def fake_get_writer_text(doc):
        nonlocal call_count
        call_count += 1
        return "full document text that is long enough"

    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_text", fake_get_writer_text)

    res = egress._get_writer_sections(FakeDoc())
    assert call_count == 1
    assert res == ["full document text that is long enough"]


def test_selection_scope_does_not_fall_through_to_document(monkeypatch):
    class FakeDoc:
        def supportsService(self, service):
            return service == "com.sun.star.text.TextDocument"

        def getCurrentController(self):
            class Controller:
                def getSelection(self):
                    class Sel:
                        def getCount(self):
                            return 0

                    return Sel()

            return Controller()

        def getText(self):
            raise AssertionError("getText should not be called for selection scope")

    def forbidden_sections(doc):
        raise AssertionError("_get_writer_sections should not be called for selection scope")

    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_sections", forbidden_sections)

    text, ctx = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics", scope="selection")
    assert text == ""


def test_selection_scope_topics_uses_selection_string(monkeypatch):
    monkeypatch.setattr(
        "plugin.writer.text_analytics_egress.get_selection_text",
        lambda _doc: "A" * 30,
    )
    monkeypatch.setattr("plugin.writer.text_analytics_egress.get_doc_language", lambda doc: "de")

    class FakeDoc:
        def supportsService(self, service):
            return service == "com.sun.star.text.TextDocument"

    def forbidden_sections(doc):
        raise AssertionError("_get_writer_sections should not be called for selection scope")

    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_sections", forbidden_sections)

    text, ctx = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics", scope="selection")
    assert text == "A" * 30
    assert ctx == {"lang": "de"}


def test_whole_scope_topics_still_uses_sections(monkeypatch):
    monkeypatch.setattr("plugin.framework.doc_type.is_writer", lambda doc: True)

    class FakeDoc:
        def getCurrentController(self):
            raise AssertionError("getCurrentController should not be called for whole scope")

    call_count = 0

    def fake_sections(doc):
        nonlocal call_count
        call_count += 1
        return ["section 1", "section 2"]

    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_sections", fake_sections)

    text1, _ = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics")
    assert text1 == ["section 1", "section 2"]

    text2, _ = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics", scope="whole")
    assert text2 == ["section 1", "section 2"]

    text3, _ = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics", scope="other")
    assert text3 == ["section 1", "section 2"]

    assert call_count == 3


def test_selection_extraction_failure_returns_empty(monkeypatch):
    class FakeDoc:
        def supportsService(self, service):
            return service == "com.sun.star.text.TextDocument"

        def getCurrentController(self):
            class Controller:
                def getSelection(self):
                    raise RuntimeError("controller dead")

            return Controller()

    text, _ = egress.resolve_text_analytics_document_inputs(FakeDoc(), "readability", scope="selection")
    assert text == ""


def test_insert_empty_ok_result_raises_and_inserts_nothing(monkeypatch):
    from plugin.framework.errors import ToolExecutionError

    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)
    captured_html = []

    def fake_insert(doc, ctx, html, pos):
        captured_html.append(html)

    monkeypatch.setattr("plugin.writer.text_analytics_egress.insert_content_at_position", fake_insert)

    class FakeDoc:
        def getCurrentController(self):
            raise RuntimeError("no controller")

    doc = FakeDoc()
    with pytest.raises(ToolExecutionError) as exc_info:
        egress.insert_text_analytics_result_into_doc(None, doc, {"status": "ok", "result": {}, "note": "empty text"})
    assert "empty text" in str(exc_info.value)
    assert len(captured_html) == 0


def test_insert_topic_inner_error_raises(monkeypatch):
    from plugin.framework.errors import ToolExecutionError

    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)
    captured_html = []

    def fake_insert(doc, ctx, html, pos):
        captured_html.append(html)

    monkeypatch.setattr("plugin.writer.text_analytics_egress.insert_content_at_position", fake_insert)

    class FakeDoc:
        def getCurrentController(self):
            raise RuntimeError("no controller")

    doc = FakeDoc()
    with pytest.raises(ToolExecutionError) as exc_info:
        egress.insert_text_analytics_result_into_doc(
            None, doc, {"status": "ok", "result": {"topics": [], "error": "topic_model_failed: boom"}}
        )
    assert "topic_model_failed" in str(exc_info.value)
    assert len(captured_html) == 0


def test_writer_text_reraises_disposal_and_skips_getstring(monkeypatch):
    from plugin.framework.errors import DocumentDisposedError

    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)

    class DisposedDoc:
        def getText(self):
            raise DisposedException("closed")

    with pytest.raises(DocumentDisposedError):
        egress._get_writer_text(DisposedDoc())

    get_text_calls = 0

    class RuntimeDoc:
        def getText(self):
            nonlocal get_text_calls
            get_text_calls += 1
            raise RuntimeError("other error")

    assert egress._get_writer_text(RuntimeDoc()) == ""
    assert get_text_calls == 1

    class DisposedSelectionDoc:
        def supportsService(self, service):
            return service == "com.sun.star.text.TextDocument"

        def getCurrentController(self):
            class Controller:
                def getSelection(self):
                    raise DisposedException("closed")

            return Controller()

    with pytest.raises(DocumentDisposedError):
        egress.resolve_text_analytics_document_inputs(DisposedSelectionDoc(), "readability", scope="selection")

    class RuntimeSelectionDoc:
        def supportsService(self, service):
            return service == "com.sun.star.text.TextDocument"

        def getCurrentController(self):
            class Controller:
                def getSelection(self):
                    raise RuntimeError("other error")

            return Controller()

    text, _ = egress.resolve_text_analytics_document_inputs(RuntimeSelectionDoc(), "readability", scope="selection")
    assert text == ""

    class DummyDoc:
        pass

    def raise_disposed(d):
        raise DisposedException("closed")

    monkeypatch.setattr("plugin.writer.text_analytics_egress.build_heading_tree", raise_disposed)
    with pytest.raises(DocumentDisposedError):
        egress._get_writer_sections(DummyDoc())

    def raise_runtime(d):
        raise RuntimeError("heading tree error")

    monkeypatch.setattr("plugin.writer.text_analytics_egress.build_heading_tree", raise_runtime)
    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_text", lambda d: "fallback text long enough")
    assert egress._get_writer_sections(DummyDoc()) == ["fallback text long enough"]


def test_get_writer_sections_hides_multi_paragraph_tracked_deletions(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    monkeypatch.setattr("plugin.writer.text_analytics_egress.is_writer", lambda doc: True)

    p_head = FakeUnoPara([FakeUnoPortion("Text", "Heading One")], OutlineLevel=1)
    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Visible start "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "deleted one"),
    ], OutlineLevel=0)
    p2 = FakeUnoPara([FakeUnoPortion("Text", "deleted middle paragraph")], OutlineLevel=0)
    p3 = FakeUnoPara([
        FakeUnoPortion("Text", "deleted tail "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "and visible ending that is long enough."),
    ], OutlineLevel=0)

    class Doc:
        def getText(self):
            return self

        def createEnumeration(self):
            return FakeUnoEnum([p_head, p1, p2, p3])

        def getRedlines(self):
            class _Redlines:
                def hasElements(self):
                    return True

                def getCount(self):
                    return 0

                def createEnumeration(self):
                    return FakeUnoEnum([])

            return _Redlines()

    sections = egress._get_writer_sections(Doc())
    assert len(sections) == 1
    assert "Visible start" in sections[0]
    assert "visible ending" in sections[0]
    assert "deleted" not in sections[0]


def test_resolve_text_analytics_document_inputs_sets_sentiment_model(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeDoc:
        pass

    monkeypatch.setattr("plugin.writer.text_analytics_egress.get_config", lambda key: "org/custom" if key == "text_analytics_sentiment_model" else "")
    monkeypatch.setattr("plugin.writer.text_analytics_egress._get_writer_sections", lambda doc: ["section one"])
    monkeypatch.setattr("plugin.writer.text_analytics_egress.get_doc_language", lambda doc: None)

    text, ctx = egress.resolve_text_analytics_document_inputs(FakeDoc(), "sentiment")
    assert text == ["section one"]
    assert ctx["model"] == "org/custom"

    _text_topics, topics_ctx = egress.resolve_text_analytics_document_inputs(FakeDoc(), "topics")
    assert "model" not in topics_ctx
