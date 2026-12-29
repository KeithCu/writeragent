# WriterAgent - tests for document user-defined properties

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from plugin.doc.udprops import (
    get_document_property,
    keep_unmodified,
    list_user_defined_document_properties,
    read_builtin_document_properties,
    remove_document_property,
    set_document_property,
    write_builtin_document_properties,
)
from plugin.framework.errors import DocumentDisposedError, UnoObjectError
from plugin.tests.testing_utils import DisposedException
from tests.doc.udprops_fakes import (
    DocWithUserDefinedProperties,
    UserDefinedProperties,
)


def test_get_document_property_missing_api_returns_default():
    class _Model:
        pass

    assert get_document_property(_Model(), "WriterAgentSessionID", default="x") == "x"


def test_null_model_reads_default_and_cannot_write_without_error_log(caplog):
    with caplog.at_level(logging.DEBUG, logger="plugin.doc.udprops"):
        assert get_document_property(None, "WriterAgentSessionID", default="d") == "d"
        assert get_document_property(None, "WriterAgentSessionURL") is None
        assert set_document_property(None, "WriterAgentSessionID", "v") is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_get_document_property_disposed():
    doc = MagicMock()
    doc.getDocumentProperties.side_effect = DocumentDisposedError("stale")

    with pytest.raises(DocumentDisposedError):
        get_document_property(doc, "SomeProp")


def test_get_document_property_raw_disposed_on_user_defined_properties():
    class _DisposedDocProps:
        @property
        def UserDefinedProperties(self):
            raise DisposedException("doc props gone")

    doc = MagicMock()
    doc.getDocumentProperties.return_value = _DisposedDocProps()

    with pytest.raises(DocumentDisposedError):
        get_document_property(doc, "SomeProp", default="fallback")


def test_set_document_property_disposed():
    doc = MagicMock()
    doc.getDocumentProperties.side_effect = DocumentDisposedError("stale")

    with pytest.raises(DocumentDisposedError):
        set_document_property(doc, "SomeProp", "Value")


def test_set_document_property_raw_disposed_on_user_defined_properties():
    class _DisposedDocProps:
        @property
        def UserDefinedProperties(self):
            raise DisposedException("doc props gone")

    doc = MagicMock()
    doc.getDocumentProperties.return_value = _DisposedDocProps()

    with pytest.raises(DocumentDisposedError):
        set_document_property(doc, "SomeProp", "Value")


def test_set_document_property_twice_uses_set_not_add():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    assert set_document_property(doc, "P", "one") is True
    assert set_document_property(doc, "P", "two") is True
    assert props.values["P"] == "two"
    assert len(props.add_calls) == 1
    assert props.set_calls == [("P", "two")]


def test_set_document_property_no_bag_returns_false():
    class _NoBag:
        def getDocumentProperties(self):
            return None

    assert set_document_property(_NoBag(), "P", "v") is False

    class _NoUserDefined:
        def getDocumentProperties(self):
            class _PropsWithoutUserDefined:
                UserDefinedProperties = None
            return _PropsWithoutUserDefined()

    assert set_document_property(_NoUserDefined(), "P", "v") is False


def test_set_document_property_add_collision_raises_uno_object_error():
    class _Info:
        def hasPropertyByName(self, name):
            return False

    class _PropsCollision:
        def getPropertySetInfo(self):
            return _Info()

        def addProperty(self, name, attrs, value):
            raise RuntimeError("Property name or handle already used")

    doc = DocWithUserDefinedProperties(_PropsCollision())
    with pytest.raises(UnoObjectError):
        set_document_property(doc, "P", "v")


def test_remove_document_property_absent_and_present():
    class _NoBag:
        def getDocumentProperties(self):
            return None

    assert remove_document_property(_NoBag(), "P") is True

    class _RemovableProps(UserDefinedProperties):
        def removeProperty(self, name):
            del self.values[name]

    props = _RemovableProps()
    doc = DocWithUserDefinedProperties(props)
    assert set_document_property(doc, "P", "val") is True
    assert remove_document_property(doc, "P") is True
    assert "P" not in props.values
    assert remove_document_property(doc, "P") is True


def test_remove_document_property_failure_returns_false():
    class _FailProps(UserDefinedProperties):
        def removeProperty(self, name):
            raise RuntimeError("nope")

    props = _FailProps()
    doc = DocWithUserDefinedProperties(props)
    assert set_document_property(doc, "P", "val") is True
    assert remove_document_property(doc, "P") is False


def test_set_document_property_error_path_probes_raw_model(monkeypatch):
    class _Guard:
        def __getattr__(self, name):
            raise AssertionError("the guard proxy must not be touched in the error path")

    raw = MagicMock()
    raw.getDocumentProperties.side_effect = UnoObjectError("boom")
    raw.getURL.return_value = "file:///tmp/x.odt"
    raw.isReadonly.return_value = False
    monkeypatch.setattr("plugin.framework.thread_guard.unwrap_uno", lambda obj: raw)
    with pytest.raises(UnoObjectError):
        set_document_property(_Guard(), "P", "v")
    raw.getURL.assert_called_once()


def test_list_user_defined_document_properties_sorted():
    props = UserDefinedProperties()
    props.values["Zebra"] = "z"
    props.values["Alpha"] = "a"
    doc = DocWithUserDefinedProperties(props)
    assert list_user_defined_document_properties(doc) == ["Alpha", "Zebra"]


def test_read_and_write_builtin_document_properties():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)

    class _DocProps:
        def __init__(self):
            self.UserDefinedProperties = props
            self.Title = "old"
            self.Subject = ""
            self.Author = ""
            self.Description = ""
            self.Keywords = ()

    bag = _DocProps()
    doc.getDocumentProperties = lambda: bag
    read = read_builtin_document_properties(doc)
    assert read["title"] == "old"
    updated = write_builtin_document_properties(doc, title="new", keywords=["a", "b"])
    assert updated == ["title", "keywords"]
    assert bag.Title == "new"
    assert bag.Keywords == ("a", "b")


def test_read_document_property_raises_on_uno_failure_and_returns_default_when_absent():
    from plugin.doc.udprops import read_document_property

    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    assert read_document_property(doc, "Missing", "fallback") == "fallback"

    props.values["Present"] = "ok"
    assert read_document_property(doc, "Present") == "ok"

    class _FailingInfo:
        def getPropertySetInfo(self):
            raise RuntimeError("info boom")

    with pytest.raises(UnoObjectError):
        read_document_property(DocWithUserDefinedProperties(_FailingInfo()), "Present")

    class _FailingValue:
        def getPropertySetInfo(self):
            class _Info:
                def hasPropertyByName(self, _name):
                    return True

            return _Info()

        def getPropertyValue(self, _name):
            raise RuntimeError("value boom")

    with pytest.raises(UnoObjectError):
        read_document_property(DocWithUserDefinedProperties(_FailingValue()), "Present")


def test_read_json_dict_property_outcomes(monkeypatch):
    from plugin.doc.udprops import read_json_dict_property
    from plugin.framework.errors import DocumentDisposedError

    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)

    assert read_json_dict_property(doc, "Missing") == {}

    props.values["Blank"] = "   "
    assert read_json_dict_property(doc, "Blank") == {}

    props.values["BadJson"] = "{not json"
    assert read_json_dict_property(doc, "BadJson") == {}

    props.values["NotDict"] = "[1, 2, 3]"
    assert read_json_dict_property(doc, "NotDict") == {}

    props.values["Good"] = '{"sheets": {"Sheet1": {"A2": "A1"}}}'
    assert read_json_dict_property(doc, "Good") == {"sheets": {"Sheet1": {"A2": "A1"}}}

    monkeypatch.setattr(
        "plugin.doc.udprops.read_document_property",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert read_json_dict_property(doc, "Err") is None

    monkeypatch.setattr(
        "plugin.doc.udprops.read_document_property",
        lambda *_a, **_k: (_ for _ in ()).throw(DocumentDisposedError("gone")),
    )
    with pytest.raises(DocumentDisposedError):
        read_json_dict_property(doc, "Disposed")


class _FlagDoc:
    def __init__(self, *, modified: bool = False) -> None:
        self._modified = modified

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, modified: bool) -> None:
        self._modified = bool(modified)


def test_keep_unmodified_restores_a_clean_document() -> None:
    doc = _FlagDoc()
    with keep_unmodified(doc):
        doc.setModified(True)
    assert doc.isModified() is False


def test_keep_unmodified_leaves_an_already_modified_document_modified() -> None:
    doc = _FlagDoc(modified=True)
    with keep_unmodified(doc):
        doc.setModified(True)
    assert doc.isModified() is True


def test_keep_unmodified_treats_a_failed_is_modified_read_as_modified() -> None:
    doc = MagicMock()
    doc.isModified.side_effect = RuntimeError("cannot read modified")
    with keep_unmodified(doc):
        pass
    doc.setModified.assert_not_called()
