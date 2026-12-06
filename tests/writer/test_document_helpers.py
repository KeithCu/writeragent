import pytest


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
