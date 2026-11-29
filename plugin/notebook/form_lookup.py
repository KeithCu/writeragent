# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Locate Writer notebook form control models (draw page + text enumeration fallback)."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any

from plugin.framework.errors import best_effort
from plugin.framework.uno_context import enum_has_more, uno_same

_CONTROL_SHAPE_TYPE = "com.sun.star.drawing.ControlShape"


@dataclass
class ControlIndex:
    doc: Any
    models_by_name: dict[str, Any]
    shapes_by_name: dict[str, Any]


_local = threading.local()


def _current_control_index() -> ControlIndex | None:
    # crosshair: off  # threading.local() is engine-hostile
    return getattr(_local, "index", None)


class control_lookup_scope:  # Named like a function: callers write ``with control_lookup_scope(doc):``.
    """Hold a draw-page control index for *doc* on this thread across nested calls.

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _doc: Any
    _prev: ControlIndex | None
    _restore: bool

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._prev = None
        self._restore = False

    def __enter__(self) -> None:
        # crosshair: off  # threading.local() is engine-hostile
        if self._doc is None:
            return None
        prev = _current_control_index()
        if prev is not None and uno_same(prev.doc, self._doc):
            return None
        idx = build_control_index(self._doc)
        self._prev = prev
        self._restore = True
        _local.index = idx

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if self._restore:
            _local.index = self._prev


def build_control_index(doc: Any) -> ControlIndex:
    """Snapshot draw-page form control models and shapes once for *doc*; a None *doc* yields an empty index."""
    if doc is None:
        return ControlIndex(doc=None, models_by_name={}, shapes_by_name={})
    models: dict[str, Any] = {}
    shapes: dict[str, Any] = {}
    dp = doc.getDrawPage()
    count = dp.getCount()
    for i in range(count):
        shape = dp.getByIndex(i)
        if shape.getShapeType() != _CONTROL_SHAPE_TYPE:
            continue
        model = shape.Control
        if model is None:
            continue
        name = model.Name
        if name:
            models.setdefault(name, model)
            shapes.setdefault(name, shape)
    if not models:
        _collect_models_from_text(doc, models)
    return ControlIndex(doc=doc, models_by_name=models, shapes_by_name=shapes)


def _index_for(doc: Any) -> ControlIndex:
    idx = _current_control_index()
    if idx is not None and uno_same(idx.doc, doc):
        return idx
    return build_control_index(doc)


def _unwrap_form_model(obj: Any) -> Any | None:
    if obj is None:
        return None
    if hasattr(obj, "Text"):
        return obj
    control = getattr(obj, "Control", None)
    if control is not None:
        return control
    if hasattr(obj, "Name"):
        return obj
    return None


def _model_from_text_portion(portion: Any) -> Any | None:
    ptype = portion.getPropertyValue("TextPortionType")
    if ptype != "Frame":
        return None
    for attr in ("TextField", "TextContent", "TextEmbeddedObject"):
        embedded = getattr(portion, attr, None)
        model = _unwrap_form_model(embedded)
        if model is not None:
            return model
    return None


def _collect_models_from_text(doc: Any, by_name: dict[str, Any]) -> None:
    """Fallback for tests and LO builds that expose controls only via text portions."""
    text = doc.getText()
    enum = text.createEnumeration()
    while enum_has_more(enum):
        block = enum.nextElement()
        # TextTable blocks have no portion enumeration. Skip the block.
        portion_enum = best_effort(
            lambda: block.createEnumeration(),
            "notebook form lookup: text block has no portion enumeration",
        )
        if portion_enum is None:
            continue
        while enum_has_more(portion_enum):
            portion = portion_enum.nextElement()
            model = _model_from_text_portion(portion)
            if model is None:
                continue
            name = model.Name
            if name and name not in by_name:
                by_name[name] = model


def find_form_control_model_by_name(doc: Any, control_name: str) -> Any | None:
    return _index_for(doc).models_by_name.get(control_name)


def find_control_shape_by_name(doc: Any, control_name: str) -> Any | None:
    """Draw-page ControlShape for *control_name*, or None.

    Text-portion fallback stores models only, so a name that exists only
    there still has no shape. Callers use ``shape.getAnchor()``.
    """
    return _index_for(doc).shapes_by_name.get(control_name)


def read_code_from_field(doc: Any, field_name: str) -> str | None:
    """Read multiline source from an in-flow form ``TextField`` by control name.

    ``None`` means the control is gone. ``""`` means the field is there and
    empty. Run All treats them differently.
    """
    model = find_form_control_model_by_name(doc, field_name)
    if model is None or not hasattr(model, "Text"):
        return None
    return str(model.Text or "")
