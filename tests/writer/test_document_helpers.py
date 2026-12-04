import sys
from types import SimpleNamespace

import pytest

from plugin.doc.udprops import get_document_property, set_document_property
from plugin.writer.edit_review import (
    TABLE_SELECTION_MESSAGE,
    TRACKED_SELECTION_MESSAGE,
    TableInSelection,
    TrackedChangesInSelection,
    WriterStreamedAppendSession,
    WriterStreamedRewriteSession,
    build_writer_rewrite_prompt,
)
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


class _MutableTextRange(_Span):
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


class _MockDoc:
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


class _UserDefinedPropertySetInfo:
    def __init__(self, owner):
        self._owner = owner

    def hasPropertyByName(self, name):
        return name in self._owner.values

    def getProperties(self):
        class _Prop:
            def __init__(self, name):
                self.Name = name

        return tuple(_Prop(name) for name in self._owner.values)


class _UserDefinedProperties:
    """Mirrors LibreOffice's ``UserDefinedProperties`` (``PropertyBag``).

    Real bag exposes ``getPropertySetInfo()`` + ``addProperty`` + ``setPropertyValue``
    + ``getPropertyValue``, but NOT ``hasByName`` (it is not an ``XNameAccess``).
    """

    def __init__(self):
        self.values = {}
        self.add_calls = []
        self.set_calls = []

    def getPropertySetInfo(self):
        return _UserDefinedPropertySetInfo(self)

    def addProperty(self, name, _attrs, value):
        if name in self.values:
            raise RuntimeError("Property name or handle already used")
        self.add_calls.append((name, value))
        self.values[name] = value

    def setPropertyValue(self, name, value):
        if name not in self.values:
            raise RuntimeError("Unknown property")
        self.set_calls.append((name, value))
        self.values[name] = value
        return None

    def getPropertyValue(self, name):
        if name not in self.values:
            raise RuntimeError("Unknown property")
        return self.values[name]


class _DocWithUserDefinedProperties:
    def __init__(self, props):
        self._props = props

    def getDocumentProperties(self):
        class _DocProps:
            def __init__(self, user_props):
                self.UserDefinedProperties = user_props

        return _DocProps(self._props)


def test_build_writer_rewrite_prompt_interpolates_args():
    prompt = build_writer_rewrite_prompt("ORIG", "INSTR")
    assert "ORIG" in prompt
    assert "INSTR" in prompt
    assert prompt.index("INSTR") < prompt.index("ORIG")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows xdist worker crashitem after ~300s hang; mock-only (CI 41744668351)",
)
def test_writer_streamed_rewrite_session_abort_restores_original_text():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    session.append_chunk("Partial")
    session.abort_and_restore()

    assert doc.undo.undone is True
    assert doc.undo.redo_cleared is True
    assert doc.getPropertyValue("RecordChanges") is False
    assert doc.undo.left is True


def test_writer_streamed_rewrite_session_abort_empty_does_not_undo_previous_edit():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    # If the context was empty and discarded by LibreOffice leaveUndoContext,
    # the top undo title is the user's previous action, not the session title.
    doc.undo.discard_empty_context = True
    doc.undo.titles = ["Typing: hello"]
    session.append_chunk("Partial")
    session.abort_and_restore()

    assert doc.undo.undone is False
    assert doc.undo.titles == ["Typing: hello"]
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_abort_does_not_undo_prior_same_title_on_stack():
    """Top title matching our session title is not enough; the stack must have changed."""
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    doc.undo.discard_empty_context = True
    doc.undo.titles = ["WriterAgent: Edit selection"]

    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    session.abort_and_restore()

    assert doc.undo.undone is False
    assert doc.undo.titles == ["WriterAgent: Edit selection"]
    assert text_range._buf.text == "Original"


def test_writer_streamed_rewrite_session_fallback_keeps_generated_text():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    session.append_chunk("Generated")
    text_range._buf.fail_once_on = "Generated"
    warning = session.finish()

    assert warning is not None
    assert "generated text was kept" in warning
    assert text_range._buf.text == "Generated"
    assert doc.getPropertyValue("RecordChanges") is False
    assert doc.undo.left is True


def test_writer_streamed_rewrite_session_finish_without_tracking_leaves_undo_context():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    assert doc.undo.entered is True
    assert session.finish() is None
    assert doc.undo.left is True
    assert doc.undo.undone is True


def test_writer_streamed_rewrite_session_empty_finish_restores_original():
    """No model text must not erase the selection or record a deletion of it."""
    for recording in (False, True):
        doc = _MockDoc(recording=recording)
        text_range = _MutableTextRange(doc, "Original")
        session = WriterStreamedRewriteSession(doc, text_range, "Original")

        assert text_range._buf.text == ""
        assert session.finish() is None
        assert doc.undo.undone is True
        assert doc.undo.redo_cleared is True
        assert doc.getPropertyValue("RecordChanges") is recording
        assert doc.undo.left is True


def test_writer_streamed_rewrite_session_abort_fallback_when_compound_undo_never_opened():
    class NoUndoDoc(_MockDoc):
        def getUndoManager(self):
            return None

    doc = NoUndoDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_abort_fallback_when_undo_raises():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.undo = failing_undo
    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_empty_finish_fallback_when_undo_fails():
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.undo = failing_undo
    assert session.finish() is None
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_append_session_abort_collapses_when_recording():
    doc = _MockDoc(recording=True)
    text_range = _MutableTextRange(doc, "Orig.")
    session = WriterStreamedAppendSession(doc, text_range, "Orig.")
    session.append_chunk(" More")
    session.abort_and_restore()

    assert text_range._buf.text == "Orig. More"
    assert text_range._buf.writes[-1] == (True, " More")
    assert doc.getPropertyValue("RecordChanges") is True
    assert doc.undo.left is True


def test_writer_streamed_rewrite_session_whitespace_chunk_is_kept():
    """Whitespace the model sent is a real rewrite, not an empty result."""
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    session.append_chunk(" ")
    assert session.finish() is None
    assert text_range._buf.text == " "
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_append_session_empty_finish_closes_undo_context():
    doc = _MockDoc(recording=True)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedAppendSession(doc, text_range, "Original")
    assert doc.undo.entered is True
    assert session.finish() is None
    assert doc.undo.left is True
    assert doc.getPropertyValue("RecordChanges") is True


def test_set_document_property_updates_existing_without_readding(monkeypatch):
    """Regression: ``UserDefinedProperties`` exposes existence via ``getPropertySetInfo``,
    not ``hasByName``. The old check fell through to ``addProperty`` even when the
    property already existed and second saves raised ``Property name or handle already used``.
    """
    props = _UserDefinedProperties()
    props.values["WriterAgentGrammarCache"] = "{}"
    doc = _DocWithUserDefinedProperties(props)

    monkeypatch.setattr("plugin.doc.udprops.uno.getConstantByName", lambda _name: 1)

    set_document_property(doc, "WriterAgentGrammarCache", '{"fp":[]}')

    assert props.values["WriterAgentGrammarCache"] == '{"fp":[]}'
    assert props.set_calls == [("WriterAgentGrammarCache", '{"fp":[]}')]
    assert props.add_calls == []


def test_set_document_property_creates_missing_property(monkeypatch):
    """First save on a doc that has never stored the cache must call addProperty()."""
    props = _UserDefinedProperties()
    doc = _DocWithUserDefinedProperties(props)

    monkeypatch.setattr("plugin.doc.udprops.uno.getConstantByName", lambda _name: 1)

    set_document_property(doc, "WriterAgentGrammarCache", '{"fp":[]}')

    assert props.values["WriterAgentGrammarCache"] == '{"fp":[]}'
    assert props.add_calls == [("WriterAgentGrammarCache", '{"fp":[]}')]
    assert props.set_calls == []


def test_get_document_property_returns_default_when_missing_without_warning():
    """First open: property doesn't exist yet. Old code warned via the
    ``Get property value fallback`` path; existence check via PropertySetInfo
    means we now return ``default`` quietly."""
    props = _UserDefinedProperties()
    doc = _DocWithUserDefinedProperties(props)

    assert get_document_property(doc, "WriterAgentGrammarCache", default=None) is None


def test_get_document_property_returns_existing_value():
    props = _UserDefinedProperties()
    props.values["WriterAgentGrammarCache"] = '{"fp":[1]}'
    doc = _DocWithUserDefinedProperties(props)

    assert get_document_property(doc, "WriterAgentGrammarCache", default=None) == '{"fp":[1]}'


def test_document_helpers_import_does_not_load_calc_analyzer():
    """document_helpers must not import SheetAnalyzer/CalcBridge at module load."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    code = (
        "import sys, types\n"
        "if 'pyuno' not in sys.modules:\n"
        "    _mod = types.ModuleType('pyuno')\n"
        "    _mod.getComponentContext = lambda: None\n"
        "    sys.modules['pyuno'] = _mod\n"
        "if 'uno' not in sys.modules:\n"
        "    sys.modules['uno'] = types.ModuleType('uno')\n"
        "import plugin.doc.document_helpers\n"
        "assert 'plugin.calc.analyzer' not in sys.modules\n"
        "assert 'plugin.calc.bridge' not in sys.modules\n"
        "assert 'plugin.draw.bridge' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": repo_root},
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ── DocumentService.doc_key + cache invalidation (Nelson item 3) ──


class _KeyDoc:
    def __init__(self, uid="", url=""):
        self._uid = uid
        self._url = url

    def getRuntimeUID(self):
        return self._uid

    def getURL(self):
        return self._url


class _FakeCacheModel:
    def __init__(self, uid, url=""):
        self._uid = uid
        self._url = url
        self.modify_listeners = []
        self.doc_listeners = []
        self.dead = False

    def getRuntimeUID(self):
        if self.dead:
            raise RuntimeError("disposed")
        return self._uid

    def getURL(self):
        if self.dead:
            raise RuntimeError("disposed")
        return self._url

    def addModifyListener(self, listener):
        self.modify_listeners.append(listener)

    def removeModifyListener(self, listener):
        self.modify_listeners.remove(listener)

    def addDocumentEventListener(self, listener):
        self.doc_listeners.append(listener)

    def removeDocumentEventListener(self, listener):
        self.doc_listeners.remove(listener)


def _clear_cache_listener_state():
    import plugin.doc.document_helpers as dh

    dh._CACHE_LISTENERS.clear()
    dh._IGNORE_DEPTH = 0


def test_doc_key_prefers_runtime_uid_then_url_never_id():
    from plugin.doc.document_helpers import UNKNOWN_DOC_KEY, DocumentService
    from plugin.framework.uno_context import normalize_doc_url

    _clear_cache_listener_state()
    svc = DocumentService()
    assert svc.doc_key(_KeyDoc(uid="42", url="file:///docs/a.odt")) == "uid:42"
    assert svc.doc_key(_KeyDoc(uid="", url="file:///docs/a.odt/")) == "url:" + normalize_doc_url(
        "file:///docs/a.odt/"
    )
    untitled = _KeyDoc(uid="7", url="")
    assert svc.doc_key(untitled) == "uid:7"
    unknown = _KeyDoc()
    assert svc.doc_key(unknown) == UNKNOWN_DOC_KEY
    assert svc.doc_key(unknown) != id(unknown)
    assert svc.doc_key(None) == UNKNOWN_DOC_KEY


def test_doc_key_geturl_error_is_unknown_not_id():
    from plugin.doc.document_helpers import UNKNOWN_DOC_KEY, DocumentService

    class _Boom:
        def getRuntimeUID(self):
            return ""

        def getURL(self):
            raise RuntimeError("disposed")

    svc = DocumentService()
    boom = _Boom()
    assert svc.doc_key(boom) == UNKNOWN_DOC_KEY
    assert svc.doc_key(boom) != id(boom)


def test_ignore_cache_invalidation_is_reentrant_and_drops_emits():
    from types import SimpleNamespace

    from plugin.doc.document_helpers import DocumentService
    from plugin.framework.event_bus import get_event_bus

    _clear_cache_listener_state()
    svc = DocumentService()
    model = _FakeCacheModel("7")
    assert svc.doc_key(model) == "uid:7"
    assert len(model.modify_listeners) == 1

    received = []

    def handler(**kwargs):
        received.append(kwargs)

    bus = get_event_bus()
    bus.subscribe("document:cache_invalidated", handler)
    try:
        event = SimpleNamespace(Source=model)
        model.modify_listeners[0].modified(event)
        assert received and received[-1].get("doc") is model
        received.clear()
        with svc.ignore_cache_invalidation():
            with svc.ignore_cache_invalidation():
                model.modify_listeners[0].modified(event)
            model.modify_listeners[0].modified(event)
        assert received == []
        model.modify_listeners[0].modified(event)
        assert received and received[-1].get("doc") is model
    finally:
        bus.unsubscribe("document:cache_invalidated", handler)
        _clear_cache_listener_state()


def test_closed_doc_emit_uses_stored_key_without_touching_model():
    from plugin.doc.document_helpers import DocumentService
    from plugin.framework.event_bus import get_event_bus

    _clear_cache_listener_state()
    svc = DocumentService()
    model = _FakeCacheModel("gone")
    svc.doc_key(model)
    model.dead = True

    received = []

    def handler(**kwargs):
        received.append(kwargs)

    bus = get_event_bus()
    bus.subscribe("document:cache_invalidated", handler)
    try:
        model.modify_listeners[0].disposing(None)
        assert received == [{"key": "uid:gone"}]
        assert "uid:gone" not in __import__(
            "plugin.doc.document_helpers", fromlist=["_CACHE_LISTENERS"]
        )._CACHE_LISTENERS
    finally:
        bus.unsubscribe("document:cache_invalidated", handler)
        _clear_cache_listener_state()


def test_cache_listener_dedupes_by_uid_and_recycle_does_not_evict_new():
    import plugin.doc.document_helpers as dh
    from plugin.doc.document_helpers import DocumentService

    _clear_cache_listener_state()
    svc = DocumentService()
    first = _FakeCacheModel("R")
    second = _FakeCacheModel("R")
    svc.doc_key(first)
    svc.doc_key(second)
    assert len(dh._CACHE_LISTENERS) == 1
    assert len(first.modify_listeners) == 1
    assert second.modify_listeners == []

    old = dh._CACHE_LISTENERS["uid:R"].modify
    replacement = dh._CacheModifyListener("uid:R")
    dh._CACHE_LISTENERS["uid:R"].modify = replacement
    old.disposing(None)
    assert "uid:R" in dh._CACHE_LISTENERS
    assert dh._CACHE_LISTENERS["uid:R"].modify is replacement
    _clear_cache_listener_state()


# --- Extend/Edit Selection must not accept or flatten existing redlines ---


class _Portion:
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


class _Paragraph:
    def __init__(self, portions):
        self._portions = list(portions)

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)

    def getString(self):
        return "".join(portion.getString() for portion in self._portions)

    def getPropertyValue(self, name):
        raise RuntimeError("paragraph has no %s" % name)


class _RedlineCursor(_MutableTextRange):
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


class _PortionCursor(_MutableTextRange):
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


class _BoomCursor(_MutableTextRange):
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


class _MenuDoc(_MockDoc):
    def __init__(self, text_range, recording=True):
        super().__init__(recording=recording)
        self.CurrentController = _MenuController(text_range)


def _tracked_cursor(kind):
    return _RedlineCursor([
        _Paragraph([
            _Portion("Text", text="Hello"),
            _Portion("Redline", kind),
            _Portion("Text", text="there"),
            _Portion("Redline", kind),
        ])
    ])


@pytest.mark.parametrize("kind", ["Insert", "Delete"])
@pytest.mark.parametrize("session_cls", [WriterStreamedRewriteSession, WriterStreamedAppendSession])
def test_streamed_session_refuses_tracked_insert_or_delete(kind, session_cls):
    doc = _MockDoc(recording=True)
    text_range = _tracked_cursor(kind)
    with pytest.raises(TrackedChangesInSelection) as raised:
        session_cls(doc, text_range, "Hello there")
    assert str(raised.value) == TRACKED_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.props["RecordChanges"] is True
    assert doc.undo.entered is False


def test_streamed_session_refuses_portion_level_insert():
    doc = _MockDoc(recording=True)
    text_range = _PortionCursor([
        _Portion("Text", text="Hello"),
        _Portion("Redline", "Insert"),
        _Portion("Text", text="x"),
        _Portion("Redline", "Insert"),
    ])
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedAppendSession(doc, text_range, "Hellox")
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_streamed_session_refuses_unreadable_redline_type():
    class _Unreadable(_Portion):
        def getPropertyValue(self, name):
            if name == "TextPortionType":
                return "Redline"
            raise RuntimeError("type unreadable")

    doc = _MockDoc(recording=True)
    text_range = _PortionCursor([_Portion("Text", text="Hello"), _Unreadable("Redline")])
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedRewriteSession(doc, text_range, "Hello")
    assert text_range.set_calls == []
    assert doc.writes == []


def test_streamed_session_refuses_when_portion_walk_fails():
    doc = _MockDoc(recording=True)
    text_range = _BoomCursor()
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedRewriteSession(doc, text_range, "Hello")
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


@pytest.mark.parametrize("session_cls", [WriterStreamedRewriteSession, WriterStreamedAppendSession])
def test_streamed_session_refuses_format_redline(session_cls):
    doc = _MockDoc(recording=True)
    text_range = _RedlineCursor([
        _Paragraph([_Portion("Text", text="Hello"), _Portion("Redline", "Format")])
    ])
    with pytest.raises(TrackedChangesInSelection):
        session_cls(doc, text_range, "Hello")
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


@pytest.mark.parametrize("session_cls", [WriterStreamedRewriteSession, WriterStreamedAppendSession])
def test_streamed_session_refuses_table_in_selection(session_cls):
    class _TableNode:
        def supportsService(self, name):
            return name == "com.sun.star.text.TextTable"

        def getPropertyValue(self, name):
            raise RuntimeError("no %s" % name)

    doc = _MockDoc(recording=True)
    text_range = _RedlineCursor([_TableNode()])
    with pytest.raises(TableInSelection) as raised:
        session_cls(doc, text_range, "Hello")
    assert str(raised.value) == TABLE_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_do_extend_selection_refuses_deletion_only_without_writing(monkeypatch):
    from plugin.writer import editselection

    text_range = _RedlineCursor([
        _Paragraph([
            _Portion("Redline", "Delete"),
            _Portion("Text", text="gone"),
            _Portion("Redline", "Delete"),
        ])
    ])
    doc = _MenuDoc(text_range, recording=True)
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_extend_selection(object(), doc)

    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TRACKED_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_do_edit_selection_refuses_tracked_insert_before_prompt(monkeypatch):
    from plugin.writer import editselection

    text_range = _tracked_cursor("Insert")
    doc = _MenuDoc(text_range, recording=True)
    messages = []
    prompts = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(
        editselection,
        "prompt_for_edit_instructions",
        lambda *args, **kwargs: prompts.append(args) or ("x", ""),
    )
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert prompts == []
    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TRACKED_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []


def test_do_edit_selection_shows_table_message(monkeypatch):
    from plugin.writer import editselection

    class _TableNode:
        def supportsService(self, name):
            return name == "com.sun.star.text.TextTable"

        def getPropertyValue(self, name):
            raise RuntimeError("no %s" % name)

    text_range = _RedlineCursor([_TableNode()])
    doc = _MenuDoc(text_range, recording=True)
    messages = []
    prompts = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(
        editselection,
        "prompt_for_edit_instructions",
        lambda *args, **kwargs: prompts.append(args) or ("x", ""),
    )
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert prompts == []
    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TABLE_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []


def test_do_extend_selection_clean_range_still_streams(monkeypatch):
    from plugin.writer import editselection

    text_range = _MutableTextRange(None, "Hello")
    doc = _MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: "")
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_extend_selection(object(), doc)

    assert messages == []
    assert len(streams) == 1
    assert text_range._buf.text == "Hello"
    assert doc.props["RecordChanges"] is False


def test_do_edit_selection_clean_range_still_clears_and_streams(monkeypatch):
    from plugin.writer import editselection

    text_range = _MutableTextRange(None, "Hello")
    doc = _MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "prompt_for_edit_instructions", lambda *args, **kwargs: ("shorter", ""))
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert messages == []
    assert len(streams) == 1
    assert text_range._buf.text == ""



from plugin.writer import editselection


@pytest.mark.parametrize(
    ("entry_fn", "expected_text"),
    [
        pytest.param(editselection.do_extend_selection, "Hellomore", id="extend_selection"),
        pytest.param(editselection.do_edit_selection, "more", id="edit_selection"),
    ],
)
def test_selection_edit_entry_observes_stop_checker(monkeypatch, entry_fn, expected_text):
    text_range = _MutableTextRange(None, "Hello")
    doc = _MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "prompt_for_edit_instructions", lambda *args, **kwargs: ("shorter", ""))
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)

    class _Ctx:
        def stop_checker(self) -> bool:
            return True

    def stream_completion_mock(*args, **kwargs):
        streams.append(args)
        assert "stop_checker" not in kwargs
        apply_chunk = args[5]
        # Stop does not drop a chunk already in hand (#1273).
        apply_chunk("more")

    monkeypatch.setattr(editselection, "stream_completion", stream_completion_mock)

    entry_fn(_Ctx(), doc)

    assert len(streams) == 1
    assert text_range._buf.text == expected_text


def test_do_extend_selection_failure_visible(monkeypatch):
    from plugin.writer import editselection

    text_range = _MutableTextRange(None, "Hello")
    doc = _MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []

    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: "")
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)

    def stream_completion_mock(ctx, client, prompt, system_prompt, max_tokens, apply_chunk, on_done, on_error, stop_checker=None, **_unused):
        on_error(ValueError("simulated stream failure"))

    monkeypatch.setattr(editselection, "stream_completion", stream_completion_mock)

    editselection.do_extend_selection(object(), doc)

    assert len(messages) == 1
    assert "simulated stream failure" in messages[0][2]


def test_document_helpers_unohelper_import_error():
    """Verify document_helpers handles unohelper ImportError gracefully."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    # macOS fix_uno_import.py can put LibreOffice uno.py on the venv path without pyuno;
    # importing uno then pulls pyuno and the child dies before the unohelper handler.
    # Stub pyuno and uno first (same pattern as the analyzer-import test) so this child
    # never loads the office binary. Windows is skipped because that .pth loads LO's native pyuno.
    code = (
        "import sys, types\n"
        "if 'pyuno' not in sys.modules:\n"
        "    _pyuno = types.ModuleType('pyuno')\n"
        "    _pyuno.getComponentContext = lambda: None\n"
        "    sys.modules['pyuno'] = _pyuno\n"
        "if 'uno' not in sys.modules:\n"
        "    sys.modules['uno'] = types.ModuleType('uno')\n"
        "class _BlockedImporter:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'unohelper' or fullname.startswith('unohelper.'):\n"
        "            raise ImportError('unohelper blocked for test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockedImporter())\n"
        "import plugin.doc.document_helpers as dh\n"
        "assert dh._HAVE_UNO_LISTENERS is False\n"
        "assert dh._unohelper is None\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": repo_root},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_writer_has_math_ole_returns_false_on_error():
    from unittest.mock import MagicMock
    from plugin.doc.document_helpers import _writer_has_math_ole

    doc = MagicMock()
    doc.getEmbeddedObjects.side_effect = RuntimeError("embedded objects boom")
    has_math = _writer_has_math_ole(doc)
    assert has_math is False


def test_get_document_context_for_chat_writer_uno_object_error():
    from unittest.mock import MagicMock, patch
    from plugin.doc.document_helpers import get_document_context_for_chat
    from plugin.framework.errors import UnoObjectError

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    with patch("plugin.doc.text_helpers.read_visible_body", side_effect=UnoObjectError("disposed")):
        with patch("plugin.doc.text_helpers.get_selection_text", return_value="my selection"):
            res = get_document_context_for_chat(doc)
    assert "[Document text reading failed. Active selection: my selection]" in res


def test_append_finish_fallback_names_a_failed_setstring(monkeypatch):
    """Fallback setString failures are still named in the finish warning.

    RecordChanges is not part of that report: the property set does not fail
    on a live document, so finish() does not catch it.
    """
    monkeypatch.setattr(
        "plugin.writer.review_scan.snapshot_redline_ids",
        lambda _doc: (set(), True),
    )
    monkeypatch.setattr(
        "plugin.writer.review_authors.begin",
        lambda _ctx: ("prior",),
    )
    monkeypatch.setattr(
        "plugin.writer.review_authors.end",
        lambda _ctx, _prior: None,
    )
    doc = _MockDoc(recording=False)
    text_range = _MutableTextRange(doc, "Original")
    session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
    session.append_chunk(" more")

    text_range._buf.fail_always_on = " more"
    warning = session.finish()
    assert warning is not None
    assert "setString failed" in warning
    assert "text was kept" not in warning


def test_ignore_cache_invalidation_preserves_pyuno_exception_and_restores_depth():
    from plugin.doc import document_helpers
    from plugin.doc.document_helpers import DocumentService
    from tests.uno_fakes import PyUnoSimulatedException

    svc = DocumentService()
    start_depth = document_helpers._IGNORE_DEPTH
    err = PyUnoSimulatedException("cache ignore boom")

    with pytest.raises(PyUnoSimulatedException) as caught:
        with svc.ignore_cache_invalidation():
            assert document_helpers._IGNORE_DEPTH == start_depth + 1
            raise err

    assert caught.value is err
    assert document_helpers._IGNORE_DEPTH == start_depth
