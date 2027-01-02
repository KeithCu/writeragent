# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""User-defined document property helpers.

Kept apart from ``document_helpers`` so light callers (grammar persistence, LibrePy)
do not load the chat-context module.
"""

from __future__ import annotations

import json
import logging
from typing import Any, final

import uno

from plugin.framework import thread_guard
from plugin.framework.errors import (
    DocumentDisposedError,
    UnoObjectError,
    reraise_if_disposed,
    uno_call,
)

log = logging.getLogger(__name__)


@final
class keep_unmodified:
    """Restore ``isModified()`` after a user-defined property write, only when it started clean.

    Adding or removing a user-defined property marks the document modified.
    A file the user already edited stays dirty. A failed ``isModified()`` read counts as modified.
    Implemented as a class rather than ``@contextmanager`` so any pyuno exception unwinding
    through the ``with`` body is not rewritten by generator ``__exit__``.
    """

    _raw_doc: Any
    _was_unmodified: bool

    def __init__(self, raw_doc: Any) -> None:
        self._raw_doc = raw_doc
        self._was_unmodified = False

    def __enter__(self) -> keep_unmodified:
        try:
            self._was_unmodified = not bool(self._raw_doc.isModified())
        except Exception:
            log.debug("udprops: isModified failed", exc_info=True)
            self._was_unmodified = False
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        if not self._was_unmodified:
            return
        try:
            self._raw_doc.setModified(False)
        except Exception:
            log.debug("udprops: setModified(False) failed", exc_info=True)


def _user_defined_property_exists(props: Any, name: str) -> bool:
    """True iff ``name`` is on the PropertyBag (``XPropertySet``, not ``XNameAccess``)."""
    try:
        return bool(props.getPropertySetInfo().hasPropertyByName(name))
    except Exception as exc:
        log.debug("hasPropertyByName failed for %s (%s)", name, type(exc).__name__)
        return False


def _user_defined_properties(model: Any) -> Any:
    """Return the unwrapped UserDefinedProperties bag, or None when absent.

    PropertyBag hasPropertyByName / addProperty is unreliable through the
    guard proxy; unwrap the model then talk to the raw PropertyBag.
    """
    doc_props = _document_properties_bag(model)
    if doc_props is None:
        return None
    return thread_guard.unwrap_uno(
        uno_call(lambda: doc_props.UserDefinedProperties, "Get user-defined properties")
    )


def read_document_property(model: Any, name: str, default: Any = None) -> Any:
    """Read a custom document property from the model, raising on UNO failures.

    Returns *default* only when there is no model, when the document has no
    ``UserDefinedProperties`` bag (where ``set_document_property`` also cannot
    write), or when the property is confirmed absent.
    """
    props = _user_defined_properties(model)
    if props is None:
        return default
    if uno_call(lambda: bool(props.getPropertySetInfo().hasPropertyByName(name)), "Check property existence"):
        return uno_call(lambda: props.getPropertyValue(name), "Get property value")
    return default


def read_json_dict_property(model: Any, name: str) -> dict[str, Any] | None:
    """Read and parse a JSON-object document property.

    Returns ``None`` when reading the property fails (so callers do not mark
    an unloaded registry as loaded), ``{}`` when the property is absent, empty,
    or unparsable, and the decoded ``dict`` otherwise. Re-raises disposal.
    """
    try:
        raw = read_document_property(model, name, None)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("Failed to load %s from document property", name)
        return None
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"Expected dict in {name}, got {type(payload).__name__}")
    except Exception:
        log.warning("%s payload is unparsable; resetting to empty", name, exc_info=True)
        return {}
    return payload


def get_document_property(model: Any, name: str, default: Any = None) -> Any:
    """Get a custom document property from the model.

    Called from XFilter.filter() on LO's dispatch thread (Dummy-* when the
    client is a socket bootstrap), so this is not @main_thread_only.
    """
    try:
        return read_document_property(model, name, default)
    except UnoObjectError:
        log.exception("get_document_property failed")
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("Unexpected error in get_document_property")
    return default


def set_document_property(model: Any, name: str, value: Any) -> bool:
    """Set a custom document property in the model.

    Same dispatch-thread note as get_document_property (notebook File Open).
    """
    try:
        props = _user_defined_properties(model)
        if props is None:
            return False

        if _user_defined_property_exists(props, name):
            uno_call(lambda: props.setPropertyValue(name, str(value)), "Set property value")
        else:
            REMOVABLE = uno.getConstantByName("com.sun.star.beans.PropertyAttribute.REMOVABLE")
            uno_call(lambda: props.addProperty(name, REMOVABLE, str(value)), "Add property")
        return True

    except UnoObjectError:
        doc_url = ""
        readonly = ""
        try:
            raw_model = thread_guard.unwrap_uno(model)
            if hasattr(raw_model, "getURL"):
                doc_url = raw_model.getURL() or ""
            if hasattr(raw_model, "isReadonly"):
                readonly = str(raw_model.isReadonly())
        except Exception as exc:
            log.debug("set_document_property url/readonly probe failed (%s)", type(exc).__name__)

        log.exception("set_document_property error (url=%s, readonly=%s)", doc_url, readonly)
        raise

def _document_properties_bag(model: Any) -> Any | None:
    """Return the unwrapped ``getDocumentProperties()`` object, or None when there is no model or bag.

    The sidebar reads its session properties before it checks for a model, so a
    missing model must read as "no properties" rather than as a UNO failure.
    """
    raw_model = thread_guard.unwrap_uno(model)
    if raw_model is None:
        return None
    return uno_call(raw_model.getDocumentProperties, "Get document properties")


def user_defined_property_types(model: Any) -> dict[str, str]:
    """Map each existing user-defined property name to its UNO type name."""
    props = _user_defined_properties(model)
    if props is None:
        return {}
    try:
        info = uno_call(props.getPropertySetInfo, "Get user-defined property set info")
        return {
            prop.Name: prop.Type.typeName
            for prop in uno_call(info.getProperties, "List user-defined properties")
            if prop.Name
        }
    except DocumentDisposedError:
        raise
    except Exception:
        log.exception("user_defined_property_types failed")
        return {}


def list_user_defined_document_properties(model: Any) -> list[str]:
    """Sorted names on the document's UserDefinedProperties bag (may be empty)."""
    return sorted(user_defined_property_types(model))


_BUILTIN_DOCUMENT_PROPERTY_FIELDS: tuple[tuple[str, str], ...] = (
    ("title", "Title"),
    ("subject", "Subject"),
    ("author", "Author"),
    ("description", "Description"),
)


def read_builtin_document_properties(model: Any) -> dict[str, Any]:
    """Built-in metadata on ``getDocumentProperties()`` (strings + keyword list)."""
    doc_props = _document_properties_bag(model)
    if doc_props is None:
        return {**{k: "" for k, _unused in _BUILTIN_DOCUMENT_PROPERTY_FIELDS}, "keywords": []}
    out: dict[str, Any] = {}
    for field_key, attr in _BUILTIN_DOCUMENT_PROPERTY_FIELDS:

        def _read_field(a: str = attr, dp: Any = doc_props) -> str:
            return str(getattr(dp, a) or "")

        out[field_key] = uno_call(_read_field, f"Read {attr}")
    keywords_raw = uno_call(lambda: doc_props.Keywords, "Read Keywords")
    out["keywords"] = [str(k) for k in keywords_raw]
    return out


def write_builtin_document_properties(model: Any, **fields: Any) -> list[str]:
    """Write built-in metadata fields present in *fields*. Returns keys updated."""
    doc_props = _document_properties_bag(model)
    if doc_props is None:
        return []
    updated: list[str] = []
    for field_key, attr in _BUILTIN_DOCUMENT_PROPERTY_FIELDS:
        if field_key not in fields:
            continue
        val = fields[field_key]

        def _write_attr(a: str = attr, v: Any = val, dp: Any = doc_props) -> None:
            setattr(dp, a, str(v))

        uno_call(_write_attr, f"Write {attr}")
        updated.append(field_key)
    if "keywords" in fields:
        kw = fields["keywords"]

        def _write_keywords(k: Any = kw, dp: Any = doc_props) -> None:
            dp.Keywords = tuple(str(item) for item in k)

        uno_call(_write_keywords, "Write Keywords")
        updated.append("keywords")
    return updated


def remove_document_property(doc: Any, name: str) -> bool:
    """Remove a custom document property. True when it is absent afterwards."""
    try:
        props = _user_defined_properties(doc)
        if props is None or not _user_defined_property_exists(props, name):
            return True
        uno_call(lambda: props.removeProperty(name), "Remove property")
        return not _user_defined_property_exists(props, name)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("remove_document_property %s failed (%s)", name, type(exc).__name__)
        return False
