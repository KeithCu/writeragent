# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Draw/Impress undo helpers: rich-text snapshots, live re-lookup, and master snapshots.

LibreOffice records no undo steps when Draw/Impress properties, shape text, notes,
table cells, or master assignments are written through UNO. These helpers pair
``compound_undo.add_undo_action`` with value snapshots and live re-lookup so Undo
and Redo never touch deleted shapes or slides and restore mixed formatting, fields
(hyperlinks), and bullets.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import logging
from typing import TYPE_CHECKING, Any, TypeVar, cast

import uno

from plugin.doc.compound_undo import add_undo_action, is_undo_locked
from plugin.doc.visual_helpers import clear_complex_color
from plugin.draw.bridge import find_notes_shape, shape_has_text
from plugin.draw.shape_clone import FILL_STYLE_PROPS, SHAPE_CLONE_PROPS, fill_style_kind, read_prop, write_prop
from plugin.draw.tree import find_shape_on_page, iter_shape_addresses
from plugin.framework.errors import uno_read, uno_write
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import enum_has_more, uno_any, uno_same

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_T = TypeVar("_T")
_MISSING = object()
_PLACEHOLDER_PREFIX = "com.sun.star.presentation."
_PARAGRAPH_BREAK = 0  # com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_DIRECT_VALUE = uno.Enum("com.sun.star.beans.PropertyState", "DIRECT_VALUE")

_PARA_PROPS: tuple[str, ...] = (
    "ParaAdjust", "ParaLeftMargin", "ParaRightMargin", "ParaTopMargin", "ParaBottomMargin",
    "ParaFirstLineIndent", "ParaLineSpacing", "ParaTabStops", "NumberingLevel",
    "NumberingStartValue", "ParaIsNumberingRestart", "WritingMode",
)
_CHAR_PROPS: tuple[str, ...] = (
    "CharFontName", "CharFontStyleName", "CharHeight", "CharWeight", "CharPosture", "CharColor",
    "CharUnderline", "CharUnderlineColor", "CharUnderlineHasColor", "CharStrikeout",
    "CharEscapement", "CharEscapementHeight", "CharKerning", "CharShadowed", "CharContoured",
    "CharCaseMap", "CharBackColor", "CharBackTransparent",
)


def unlocked_undo_manager(doc: Any) -> Any | None:
    """Return *doc*'s undo manager when present and unlocked, else None."""
    if doc is None:
        return None
    um = uno_read(lambda: unwrap_uno(doc).getUndoManager(), None)
    return None if (um is None or is_undo_locked(um)) else um


@dataclass(frozen=True)
class PageRef:
    index: int
    name: str
    custom_name: bool


@dataclass(frozen=True)
class ShapeRef:
    page: PageRef
    name: str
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
    pages = uno_read(lambda: doc.getDrawPages(), None)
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
    ordinal: int | None = None
    if not name and stype.startswith(_PLACEHOLDER_PREFIX):
        seen = 0
        for _a, candidate, _parent in iter_shape_addresses(page):
            if uno_same(candidate, shape):
                ordinal = seen
                break
            if _shape_type_str(candidate) == stype:
                seen += 1
    return ShapeRef(page=capture_page_ref(page, page_index), name=name, addr=addr, shape_type=stype, type_ordinal=ordinal)


def _find_named_on_page(page: Any, wanted: str) -> Any | None:
    for _addr, candidate, _parent in iter_shape_addresses(page):
        if _exact_shape_name(candidate) == wanted:
            return candidate
    return None


def resolve_live_shape(
    doc: Any,
    ref: ShapeRef,
    *,
    name_override: str | None = None,
    addr_override: int | str | None = None,
) -> Any | None:
    """Re-locate a shape by page and name (falling back to placeholder ordinal or address).

    Returns None when the slide or shape no longer exists so Undo/Redo never touches
    a deleted ``SdrObject``.
    """
    wanted_name = ref.name if name_override is None else name_override.strip()
    page = resolve_live_page(doc, ref.page)
    if wanted_name:
        if page is not None:
            found = _find_named_on_page(page, wanted_name)
            if found is not None:
                return found
        # Slide may have moved under a default positional name; accept a unique deck-wide match.
        pages = uno_read(lambda: doc.getDrawPages(), None)
        if pages is not None:
            matches: list[Any] = []
            for i in range(int(pages.getCount())):
                found = _find_named_on_page(pages.getByIndex(i), wanted_name)
                if found is not None:
                    matches.append(found)
                    if len(matches) > 1:
                        break
            if len(matches) == 1:
                return matches[0]
        return None

    if page is None:
        return None
    if ref.type_ordinal is not None and ref.shape_type:
        seen = 0
        for _addr, candidate, _parent in iter_shape_addresses(page):
            if _shape_type_str(candidate) == ref.shape_type:
                if seen == ref.type_ordinal:
                    return candidate
                seen += 1
        return None

    target_addr = ref.addr if addr_override is None else addr_override
    _idx, shape, _parent, err = find_shape_on_page(page, index=target_addr)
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
    return masters.getByIndex(ref.index) if 0 <= ref.index < count else None


def write_shape_property(shape: Any, name: str, value: Any) -> None:
    """Write a snapshotted shape property, wrapping UNO sequences and ComplexColor nulls."""
    if name == "Name":
        shape.Name = value
    elif name == "CustomShapeGeometry":
        uno.invoke(shape, "setPropertyValue", cast("Any", (name, uno_any("[]com.sun.star.beans.PropertyValue", tuple(value)))))
    elif name == "PolyPolygon":
        uno.invoke(shape, "setPropertyValue", cast("Any", (name, uno_any("[][]com.sun.star.awt.Point", value))))
    elif name in ("FillComplexColor", "LineComplexColor") and value is None:
        uno.invoke(shape, "setPropertyValue", cast("Any", (name, uno_any("com.sun.star.util.XComplexColor", None))))
    else:
        shape.setPropertyValue(name, value)


def _xtext_of(target: Any) -> Any:
    return uno_read(lambda: target.getText(), None) or target


def _snapshot_text_field(field: Any) -> tuple[str, tuple[tuple[str, Any], ...]] | None:
    services = tuple(uno_read(lambda: field.getSupportedServiceNames(), ()) or ())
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
        and (val := uno_read(partial(field.getPropertyValue, prop.Name), _MISSING)) is not _MISSING
    ]
    return (svc, tuple(props))


def snapshot_edit_text(target: Any) -> tuple[Any, ...]:
    """Snapshot an EditEngine ``XText`` with paragraphs, bullets, character runs, and fields."""
    xtext = _xtext_of(target)
    penum = uno_read(lambda: xtext.createEnumeration(), None)
    if penum is None:
        return ("plain", str(xtext.getString() or ""))

    paras: list[tuple[Any, Any, Any]] = []
    while enum_has_more(penum):
        para = penum.nextElement()
        p_states = uno_read(lambda: para.getPropertyStates(_PARA_PROPS), None)
        p_vals = uno_read(lambda: para.getPropertyValues(_PARA_PROPS), None)
        p_direct = (
            tuple((n, v) for n, st, v in zip(_PARA_PROPS, p_states, p_vals) if st == _DIRECT_VALUE and v is not None)
            if p_states is not None and p_vals is not None
            else ()
        )
        num_rules: tuple[Any, ...] | None = None
        if uno_read(lambda: para.getPropertyState("NumberingRules"), None) == _DIRECT_VALUE:
            nr = uno_read(lambda: para.getPropertyValue("NumberingRules"), None)
            if nr is not None:
                num_rules = tuple(nr.getByIndex(i) for i in range(int(nr.getCount())))

        portions: list[tuple[Any, ...]] = []
        renum = uno_read(lambda: para.createEnumeration(), None)
        if renum is not None:
            while enum_has_more(renum):
                port = renum.nextElement()
                ptype = uno_read(lambda: port.getPropertyValue("TextPortionType"), "Text")
                c_vals_raw = uno_read(lambda: port.getPropertyValues(_CHAR_PROPS), None)
                c_vals = tuple(c_vals_raw) if c_vals_raw is not None else ()
                if ptype == "TextField":
                    tf = uno_read(lambda: port.getPropertyValue("TextField"), None)
                    f_snap = _snapshot_text_field(tf) if tf is not None else None
                    portions.append(("TextField", str(port.getString() or ""), c_vals, f_snap))
                else:
                    portions.append(("Text", str(port.getString() or ""), c_vals, None))
        else:
            portions.append(("Text", str(para.getString() or ""), (), None))
        paras.append((p_direct, num_rules, tuple(portions)))
    return ("rich", tuple(paras))


def restore_edit_text(doc: Any, target: Any, snap: tuple[Any, ...]) -> None:
    """Restore a snapshot taken by :func:`snapshot_edit_text` onto *target*."""
    xtext = _xtext_of(target)
    if snap[0] == "plain":
        xtext.setString(snap[1])
        return

    paras = snap[1]
    xtext.setString("")
    cur = xtext.createTextCursor()
    for p_idx, (_p_direct, _num_rules, portions) in enumerate(paras):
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
                xtext.insertString(cur, text, False)
            else:
                continue
            if c_vals:
                cur.gotoEnd(False)
                seg = xtext.createTextCursorByRange(seg_start)
                seg.gotoRange(cur, True)
                cur_vals = uno_read(lambda: seg.getPropertyValues(_CHAR_PROPS), None)
                if cur_vals is not None:
                    # SvxUnoTextRangeBase::_setPropertyToDefault passes InvalidateItem to
                    # QuickSetAttribs (editeng/source/uno/unotext.cxx:1293-1299), leaving sticky
                    # char attributes behind; write each differing value directly.
                    for cname, cur_v, want_v in zip(_CHAR_PROPS, cur_vals, c_vals):
                        if want_v is not None and cur_v != want_v:
                            seg.setPropertyValue(cname, want_v)

    # Apply paragraph attributes on SvxUnoTextContent so SetParaAttribs runs with nPara != -1
    # (editeng/source/uno/unotext2.cxx:SvxUnoTextContent::setPropertyToDefault).
    penum = uno_read(lambda: xtext.createEnumeration(), None)
    if penum is None:
        return
    p_idx = 0
    while enum_has_more(penum) and p_idx < len(paras):
        para = penum.nextElement()
        p_direct, num_rules, _portions = paras[p_idx]
        for pname in _PARA_PROPS:
            uno_write(partial(para.setPropertyToDefault, pname))
        if num_rules is not None:
            nr = uno_read(lambda: para.getPropertyValue("NumberingRules"), None)
            if nr is not None:
                for lvl, rule in enumerate(num_rules):
                    nr.replaceByIndex(lvl, rule)
                para.setPropertyValue("NumberingRules", nr)
        else:
            uno_write(partial(para.setPropertyToDefault, "NumberingRules"))
        for pn, pv in p_direct:
            para.setPropertyValue(pn, pv)
        p_idx += 1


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
    return [(n, v) for n in names if (v := read_prop(obj, n, _MISSING)) is not _MISSING]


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
    if bg is not None and (style := read_prop(bg, "FillStyle", _MISSING)) is not _MISSING:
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
