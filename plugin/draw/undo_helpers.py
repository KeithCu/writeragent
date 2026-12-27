# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Undo helpers for shapes in every app and for slides: rich-text snapshots, live re-lookup, and master snapshots.

LibreOffice records no undo steps when Draw/Impress properties, shape text, notes,
table cells, or master assignments are written through UNO. These helpers pair
``compound_undo.add_undo_action`` with value snapshots and live re-lookup so Undo
and Redo never touch deleted shapes or slides and restore mixed formatting, fields
(hyperlinks), soft line breaks, and bullets.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import logging
from typing import TYPE_CHECKING, Any, TypeVar, cast

import uno

from plugin.doc.compound_undo import MISSING_PROP, add_undo_action, unlocked_undo_manager, write_object_value
from plugin.doc.visual_helpers import clear_complex_color
from plugin.draw.bridge import DrawBridge, find_notes_shape, shape_has_text
from plugin.draw.shape_clone import FILL_STYLE_PROPS, SHAPE_CLONE_PROPS, fill_style_kind, read_prop, write_prop
from plugin.draw.tree import find_shape_on_page, iter_shape_addresses
from plugin.framework.errors import uno_read, uno_write
from plugin.framework.uno_context import enum_has_more, uno_any, uno_same

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

_T = TypeVar("_T")
_PLACEHOLDER_PREFIX = "com.sun.star.presentation."
_PARAGRAPH_BREAK = 0  # com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_LINE_BREAK = 1  # com.sun.star.text.ControlCharacter.LINE_BREAK
_READONLY_ATTR = 16  # com.sun.star.beans.PropertyAttribute.READONLY
_DIRECT_VALUE = uno.Enum("com.sun.star.beans.PropertyState", "DIRECT_VALUE")

# Complex-colour properties return UNO interface proxies that compare unequal on every read,
# which would make no-op checks always see a change; exclude them from text snapshots.
_CHAR_EXCLUDED = frozenset({"CharComplexColor", "CharBackgroundComplexColor"})
_PARA_EXCLUDED = frozenset({"NumberingRules", "NumberingIsNumber", "ParaUserDefinedAttributes"})


@dataclass(frozen=True)
class PageRef:
    index: int
    name: str
    custom_name: bool


@dataclass(frozen=True)
class ShapeRef:
    page: PageRef
    shape: Any
    name: str
    name_ordinal: int | None
    name_count: int
    addr: int | str
    shape_type: str
    type_ordinal: int | None


@dataclass(frozen=True)
class MasterRef:
    name: str
    index: int


def capture_page_ref(page: Any, index: int) -> PageRef:
    name = str(uno_read(lambda: page.Name, "") or "").strip()
    return PageRef(index=index, name=name, custom_name=bool(name) and name != f"page{index + 1}")


def resolve_live_page(doc: Any, ref: PageRef) -> Any | None:
    # A Writer document has one page and no getDrawPages(), so ask the bridge.
    pages = uno_read(lambda: DrawBridge(doc).get_pages(), None)
    if pages is None:
        return None
    count = int(pages.getCount())
    if ref.custom_name:
        for i in range(count):
            p = pages.getByIndex(i)
            if str(uno_read(lambda: p.Name, "") or "").strip() == ref.name:
                return p
        return None
    return pages.getByIndex(ref.index) if 0 <= ref.index < count else None


def _exact_shape_name(shape: Any) -> str:
    return str(uno_read(lambda: shape.Name, "") or "").strip()


def _shape_type_str(shape: Any) -> str:
    return str(uno_read(lambda: shape.getShapeType(), "") or "")


def capture_shape_ref(page: Any, page_index: int, shape: Any, addr: int | str) -> ShapeRef:
    name = _exact_shape_name(shape)
    stype = _shape_type_str(shape)
    name_ordinal: int | None = None
    name_count = 0
    type_ordinal: int | None = None
    for _a, candidate, _parent in iter_shape_addresses(page):
        if _exact_shape_name(candidate) == name:
            if uno_same(candidate, shape):
                name_ordinal = name_count
            name_count += 1
    if not name and stype.startswith(_PLACEHOLDER_PREFIX):
        seen = 0
        for _a, candidate, _parent in iter_shape_addresses(page):
            if uno_same(candidate, shape):
                type_ordinal = seen
                break
            if _shape_type_str(candidate) == stype:
                seen += 1
    return ShapeRef(
        page=capture_page_ref(page, page_index),
        shape=shape,
        name=name,
        name_ordinal=name_ordinal,
        name_count=name_count,
        addr=addr,
        shape_type=stype,
        type_ordinal=type_ordinal,
    )


def resolve_live_shape(doc: Any, ref: ShapeRef) -> Any | None:
    """Return the captured shape while it is still on its slide, or re-locate it.

    The captured shape is checked first because LibreOffice records no undo step
    when a group member is deleted, so addresses and same-name counts can shift
    while the captured shape is still there. Otherwise looks up a named shape by
    name and ordinal, an unnamed placeholder by its position among placeholders
    of its type (without a count check), or another unnamed shape by address,
    returning None when the slide or shape no longer exists or when the number
    of shapes with that name (or with no name) changed so Undo/Redo does not
    write to a deleted or unrelated ``SdrObject``.
    """
    page = resolve_live_page(doc, ref.page)
    if page is None:
        return None

    shapes = [c for _addr, c, _parent in iter_shape_addresses(page)]
    if any(uno_same(c, ref.shape) for c in shapes):
        return ref.shape

    matches = [c for c in shapes if _exact_shape_name(c) == ref.name]

    if ref.name:
        if len(matches) != ref.name_count or ref.name_ordinal is None or ref.name_ordinal >= len(matches):
            return None
        candidate = matches[ref.name_ordinal]
        if ref.shape_type and _shape_type_str(candidate) != ref.shape_type:
            return None
        return candidate

    if ref.type_ordinal is not None and ref.shape_type:
        seen = 0
        for _addr, candidate, _parent in iter_shape_addresses(page):
            if _shape_type_str(candidate) == ref.shape_type:
                if seen == ref.type_ordinal:
                    return candidate
                seen += 1
        return None

    if len(matches) != ref.name_count:
        return None

    _idx, shape, _parent, err = find_shape_on_page(page, index=ref.addr)
    if err or shape is None or (ref.shape_type and _shape_type_str(shape) != ref.shape_type):
        return None
    return shape


def resolve_live_notes_shape(doc: Any, ref: PageRef) -> Any | None:
    page = resolve_live_page(doc, ref)
    return find_notes_shape(uno_read(lambda: page.getNotesPage(), None)) if page is not None else None


def capture_master_ref(doc: Any, master: Any) -> MasterRef:
    name = str(uno_read(lambda: master.Name, "") or "").strip()
    masters = uno_read(lambda: doc.getMasterPages(), None)
    idx = -1
    if masters is not None:
        for i in range(int(masters.getCount())):
            if uno_same(masters.getByIndex(i), master):
                idx = i
                break
    return MasterRef(name=name, index=idx)


def resolve_live_master(doc: Any, ref: MasterRef) -> Any | None:
    masters = uno_read(lambda: doc.getMasterPages(), None)
    if masters is None:
        return None
    count = int(masters.getCount())
    if ref.name:
        for i in range(count):
            m = masters.getByIndex(i)
            if str(uno_read(lambda: m.Name, "") or "").strip() == ref.name:
                return m
        return None
    return masters.getByIndex(ref.index) if 0 <= ref.index < count else None


def write_custom_shape_geometry(shape: Any, props: Sequence[Any]) -> None:
    """Write ``CustomShapeGeometry`` via ``uno.invoke`` with a typed ``PropertyValue`` sequence."""
    seq = uno_any("[]com.sun.star.beans.PropertyValue", tuple(props))
    uno.invoke(shape, "setPropertyValue", cast("Any", ("CustomShapeGeometry", seq)))


def write_poly_polygon(shape: Any, poly: Any) -> None:
    """Write ``PolyPolygon`` via ``uno.invoke`` with a typed ``[][]awt.Point`` sequence."""
    pts = uno_any("[][]com.sun.star.awt.Point", poly)
    uno.invoke(shape, "setPropertyValue", cast("Any", ("PolyPolygon", pts)))


def write_shape_property(shape: Any, name: str, value: Any) -> None:
    """Write a snapshotted shape property, wrapping UNO sequences and ComplexColor nulls."""
    if name == "Name":
        shape.Name = value
    elif name == "CustomShapeGeometry":
        write_custom_shape_geometry(shape, value)
    elif name == "PolyPolygon":
        write_poly_polygon(shape, value)
    elif name in ("FillComplexColor", "LineComplexColor") and value is None:
        uno.invoke(shape, "setPropertyValue", cast("Any", (name, uno_any("com.sun.star.util.XComplexColor", None))))
    else:
        write_object_value(shape, name, value)


def _xtext_of(target: Any) -> Any:
    return uno_read(lambda: target.getText(), None) or target


def _writable_prop_names(
    obj: Any,
    prefixes: tuple[str, ...],
    excluded: frozenset[str],
    *,
    extra: tuple[str, ...] = (),
) -> tuple[str, ...]:
    info = uno_read(lambda: obj.getPropertySetInfo(), None)
    if info is None:
        return ()
    names = [
        str(prop.Name)
        for prop in info.getProperties()
        if not (int(prop.Attributes) & _READONLY_ATTR)
        and str(prop.Name) not in excluded
        and (str(prop.Name).startswith(prefixes) or str(prop.Name) in extra)
    ]
    names.sort()
    return tuple(names)


def _snapshot_text_field(field: Any) -> tuple[str, tuple[tuple[str, Any], ...]] | None:
    services: tuple[Any, ...] = tuple(uno_read(lambda: field.getSupportedServiceNames(), ()) or ())
    svc = next((str(s) for s in services if ".TextField." in str(s)), None)
    if svc is None:
        return None
    info = uno_read(lambda: field.getPropertySetInfo(), None)
    if info is None:
        return (svc, ())
    props = [
        (prop.Name, val)
        for prop in info.getProperties()
        if prop.Name not in ("Anchor", "TextFieldType")
        and (val := uno_read(partial(field.getPropertyValue, prop.Name), MISSING_PROP)) is not MISSING_PROP
    ]
    return (svc, tuple(props))


class _NumberingRules:
    """A paragraph's NumberingRules, compared by content.

    The UNO object is an independent copy of the rules (SvxCreateNumRule, editeng unonrule.cxx).
    Copying its levels through getByIndex would lose the bullet distance, which
    getNumberingRuleByIndex reports as FirstLineOffset.
    """

    def __init__(self, rules: Any) -> None:
        self.rules: Any = rules

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _NumberingRules) and self.rules.compare(self.rules, other.rules) == 0


def snapshot_edit_text(target: Any) -> tuple[Any, ...]:
    """Snapshot an EditEngine ``XText`` with paragraphs, bullets, character runs, and fields."""
    xtext = _xtext_of(target)
    penum = uno_read(lambda: xtext.createEnumeration(), None)
    if penum is None:
        return ("plain", str(xtext.getString() or ""))

    para_names: tuple[str, ...] | None = None
    char_names: tuple[str, ...] | None = None
    paras: list[tuple[Any, ...]] = []
    # UNO tests run this over a bridge that releases dropped proxies on another thread.
    # ~SvxUnoTextRangeBase (editeng/source/uno/unotext.cxx) then edits the text's range
    # list without the SolarMutex while the next createEnumeration walks it (unotext2.cxx).
    # Hold every paragraph and portion so this walk releases none before it ends.
    held: list[Any] = []
    while enum_has_more(penum):
        para = penum.nextElement()
        held.append(para)
        if para_names is None:
            para_names = _writable_prop_names(para, ("Para", "Numbering"), _PARA_EXCLUDED, extra=("WritingMode",))
        p_direct: tuple[tuple[str, Any], ...] = ()
        if para_names:
            p_states = uno_read(lambda: para.getPropertyStates(para_names), None)
            p_vals = uno_read(lambda: para.getPropertyValues(para_names), None)
            if p_states is not None and p_vals is not None:
                p_direct = tuple(
                    (n, v) for n, st, v in zip(para_names, p_states, p_vals) if st == _DIRECT_VALUE and v is not None
                )
        # NumberingIsNumber reports PropertyState.DEFAULT_VALUE even when explicitly toggled off.
        num_is_number = uno_read(lambda: para.getPropertyValue("NumberingIsNumber"), MISSING_PROP)
        num_rules: _NumberingRules | None = None
        if uno_read(lambda: para.getPropertyState("NumberingRules"), None) == _DIRECT_VALUE:
            nr = uno_read(lambda: para.getPropertyValue("NumberingRules"), None)
            if nr is not None:
                num_rules = _NumberingRules(nr)

        portions: list[tuple[Any, ...]] = []
        has_content = False
        first_empty_cvals: tuple[Any, ...] = ()
        renum = uno_read(lambda: para.createEnumeration(), None)
        if renum is not None:
            while enum_has_more(renum):
                port = renum.nextElement()
                held.append(port)
                if char_names is None:
                    char_names = _writable_prop_names(port, ("Char",), _CHAR_EXCLUDED)
                ptype = uno_read(lambda: port.getPropertyValue("TextPortionType"), "Text")
                c_vals_raw = uno_read(lambda: port.getPropertyValues(char_names), None) if char_names else None
                c_vals = tuple(c_vals_raw) if c_vals_raw is not None else ()
                if ptype == "TextField":
                    tf = uno_read(lambda: port.getPropertyValue("TextField"), None)
                    f_snap = _snapshot_text_field(tf) if tf is not None else None
                    portions.append(("TextField", str(port.getString() or ""), c_vals, f_snap))
                    has_content = True
                else:
                    text_str = str(port.getString() or "")
                    if text_str:
                        has_content = True
                    elif not first_empty_cvals and c_vals:
                        first_empty_cvals = c_vals
                    portions.append(("Text", text_str, c_vals, None))
        else:
            text_str = str(para.getString() or "")
            if text_str:
                has_content = True
            portions.append(("Text", text_str, (), None))

        empty_c_vals: tuple[Any, ...] = ()
        if not has_content:
            if char_names is None:
                char_names = _writable_prop_names(para, ("Char",), _CHAR_EXCLUDED)
            if first_empty_cvals:
                empty_c_vals = first_empty_cvals
            elif char_names:
                raw_empty = uno_read(lambda: para.getPropertyValues(char_names), None)
                empty_c_vals = tuple(raw_empty) if raw_empty is not None else ()

        paras.append((p_direct, num_is_number, num_rules, tuple(portions), empty_c_vals))
    return ("rich", char_names or (), tuple(paras))


def _apply_differing_char_props(target: Any, char_names: tuple[str, ...], want_vals: tuple[Any, ...]) -> None:
    if not char_names or not want_vals:
        return
    cur_vals = uno_read(lambda: target.getPropertyValues(char_names), None)
    if cur_vals is None:
        return
    # SvxUnoTextRangeBase::_setPropertyToDefault passes InvalidateItem to
    # QuickSetAttribs (editeng/source/uno/unotext.cxx:1293-1299), leaving sticky
    # char attributes behind; write each differing value directly.
    for cname, cur_v, want_v in zip(char_names, cur_vals, want_vals):
        if want_v is not None and cur_v != want_v:
            uno_write(partial(target.setPropertyValue, cname, want_v))


def _shared_para_char_vals(portions: tuple[tuple[Any, ...], ...], empty_c_vals: tuple[Any, ...]) -> tuple[Any, ...]:
    """Return per-property values shared across every portion of a paragraph (None where runs differ)."""
    non_empty = [c_vals for _kind, text, c_vals, f_snap in portions if c_vals and (text or f_snap is not None)]
    if not non_empty:
        return empty_c_vals
    if len(non_empty) == 1:
        return non_empty[0]
    first = non_empty[0]
    return tuple(val if all(other[i] == val for other in non_empty[1:]) else None for i, val in enumerate(first))


def restore_edit_text(doc: Any, target: Any, snap: tuple[Any, ...]) -> None:
    """Restore a snapshot taken by :func:`snapshot_edit_text` onto *target* in three passes."""
    xtext = _xtext_of(target)
    if snap[0] == "plain":
        xtext.setString(snap[1])
        return

    # Local import breaks a cycle: importing plugin.writer loads apply_document_content,
    # which imports plugin.draw.undo_helpers.
    from plugin.writer.style_values import typed_property_value

    char_names: tuple[str, ...] = snap[1]
    paras = snap[2]

    # Pass 1: insert paragraphs, text, soft line breaks, and fields without attribute writes.
    xtext.setString("")
    cur = xtext.createTextCursor()
    kept_cursors: list[tuple[Any, tuple[Any, ...]]] = []
    for p_idx, (_p_direct, _num_is_number, _num_rules, portions, _empty_c_vals) in enumerate(paras):
        if p_idx > 0:
            cur.gotoEnd(False)
            xtext.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
        for kind, text, c_vals, f_snap in portions:
            cur.gotoEnd(False)
            seg_start = xtext.createTextCursorByRange(cur)
            if kind == "TextField" and f_snap is not None:
                svc, f_props = f_snap
                field = doc.createInstance(svc)
                for fn, fv in f_props:
                    uno_write(partial(field.setPropertyValue, fn, fv))
                xtext.insertTextContent(cur, field, False)
            elif text:
                if "\n" in text:
                    for part_idx, part in enumerate(text.split("\n")):
                        if part_idx > 0:
                            cur.gotoEnd(False)
                            xtext.insertControlCharacter(cur, _LINE_BREAK, False)
                        if part:
                            cur.gotoEnd(False)
                            xtext.insertString(cur, part, False)
                else:
                    xtext.insertString(cur, text, False)
            else:
                continue
            if char_names and c_vals:
                cur.gotoEnd(False)
                seg = xtext.createTextCursorByRange(seg_start)
                seg.gotoRange(cur, True)
                kept_cursors.append((seg, c_vals))

    # Pass 2: reset and restore paragraph attributes on SvxUnoTextContent before character runs.
    # SvxUnoTextRangeBase::_setPropertyToDefault builds a fresh SfxItemSet and calls
    # SetParaAttribs(nPara, aSet) (editeng/source/uno/unotext.cxx:1273-1301), replacing the
    # paragraph's whole attribute set, so one call resets the paragraph. Writing character
    # properties shared by the whole paragraph (and empty paragraphs) at paragraph level keeps
    # later whole-shape formatting edits (apply_character_properties) from being shadowed by
    # unnecessary portion-level overrides.
    penum = uno_read(lambda: xtext.createEnumeration(), None)
    if penum is not None:
        p_idx = 0
        while enum_has_more(penum) and p_idx < len(paras):
            para = penum.nextElement()
            p_direct, num_is_number, num_rules, portions, empty_c_vals = paras[p_idx]
            uno_write(partial(para.setPropertyToDefault, "ParaAdjust"))
            if num_rules is not None:
                uno_write(partial(para.setPropertyValue, "NumberingRules", num_rules.rules))
            for pn, pv in p_direct:
                # A plain tuple of structs (ParaTabStops) is stored as an empty list, so it is typed.
                value = typed_property_value(pn, pv)
                uno_write(partial(uno.invoke, para, "setPropertyValue", cast("Any", (pn, value))))
            if num_is_number is not MISSING_PROP:
                uno_write(partial(para.setPropertyValue, "NumberingIsNumber", num_is_number))
            shared_c_vals = _shared_para_char_vals(portions, empty_c_vals)
            _apply_differing_char_props(para, char_names, shared_c_vals)
            p_idx += 1

    # Pass 3: restore per-portion character differences on each kept cursor.
    for seg, c_vals in kept_cursors:
        _apply_differing_char_props(seg, char_names, c_vals)


def edit_text_with_undo(
    doc: Any,
    title: str,
    resolve_target: Callable[[], Any | None],
    edit: Callable[[], _T],
) -> _T:
    """Run *edit* on an EditEngine text target and record one undo step when text or formatting changed."""
    um = unlocked_undo_manager(doc)
    target = resolve_target() if um is not None else None
    if um is None or target is None:
        return edit()
    before = snapshot_edit_text(target)
    result = edit()
    target_after = resolve_target()
    if target_after is None:
        return result
    after = snapshot_edit_text(target_after)
    if after == before:
        return result

    def _apply(snap: tuple[Any, ...]) -> None:
        live = resolve_target()
        if live is not None:
            restore_edit_text(doc, live, snap)

    add_undo_action(um, title, partial(_apply, before), partial(_apply, after))
    return result


def _read_props_list(obj: Any, names: tuple[str, ...]) -> list[tuple[str, Any]]:
    return [(n, v) for n in names if (v := read_prop(obj, n, MISSING_PROP)) is not MISSING_PROP]


def _fill_extra_props(obj: Any, kind: str) -> list[tuple[str, Any]]:
    if kind not in FILL_STYLE_PROPS:
        return []
    main_p, extra_p = FILL_STYLE_PROPS[kind]
    names = (main_p, extra_p) if extra_p else (main_p,)
    return _read_props_list(obj, names)


def _snapshot_master_shape(shape: Any) -> dict[str, Any]:
    stype = _shape_type_str(shape)
    props = _read_props_list(shape, SHAPE_CLONE_PROPS)
    fill_kind = fill_style_kind(read_prop(shape, "FillStyle"))
    if fill_kind not in ("none", "solid"):
        props.extend(_fill_extra_props(shape, fill_kind))
    return {
        "type": stype,
        "props": props,
        "graphic": read_prop(shape, "Graphic", None) if "GraphicObject" in stype else None,
        "children": [_snapshot_master_shape(shape.getByIndex(i)) for i in range(int(shape.getCount()))] if "GroupShape" in stype else [],
        "text_snap": snapshot_edit_text(shape) if shape_has_text(shape) else None,
        "pos": shape.getPosition(),
        "size": shape.getSize(),
    }


def _recreate_master_shape(doc: Any, container: Any, snap: dict[str, Any]) -> Any:
    clone = doc.createInstance(snap["type"])
    container.add(clone)
    for name, val in snap["props"]:
        if write_prop(clone, name, val) and name in ("FillColor", "LineColor"):
            clear_complex_color(clone, "FillComplexColor" if name == "FillColor" else "LineComplexColor")
    if snap["graphic"] is not None:
        write_prop(clone, "Graphic", snap["graphic"])
    for child in snap["children"]:
        _recreate_master_shape(doc, clone, child)
    if snap["text_snap"] is not None and shape_has_text(clone):
        restore_edit_text(doc, clone, snap["text_snap"])
    clone.setPosition(snap["pos"])
    clone.setSize(snap["size"])
    return clone


def snapshot_master_page(master: Any, page_props: tuple[str, ...]) -> dict[str, Any]:
    """Snapshot a cloned master page in memory so Redo can rebuild it without reopening a ``.otp``."""
    bg_props: list[tuple[str, Any]] = []
    bg = read_prop(master, "Background", None)
    if bg is not None and (style := read_prop(bg, "FillStyle", MISSING_PROP)) is not MISSING_PROP:
        bg_props.append(("FillStyle", style))
        bg_props.extend(_fill_extra_props(bg, fill_style_kind(style)))
    return {
        "page_props": _read_props_list(master, (*page_props, "Width", "Height")),
        "bg_props": bg_props,
        "shapes": [_snapshot_master_shape(master.getByIndex(i)) for i in range(int(master.getCount()))],
    }


def recreate_master_page(doc: Any, snap: dict[str, Any], clear_shapes: Callable[[Any], Any]) -> Any:
    """Recreate a master page from :func:`snapshot_master_page` inside *doc*."""
    masters = doc.getMasterPages()
    master = masters.insertNewByIndex(int(masters.getCount()))
    clear_shapes(master)
    for p, v in snap["page_props"]:
        write_prop(master, p, v)
    bg = read_prop(master, "Background", None)
    if bg is not None:
        for p, v in snap["bg_props"]:
            write_prop(bg, p, v)
    for shape_snap in snap["shapes"]:
        _recreate_master_shape(doc, master, shape_snap)
    return master
