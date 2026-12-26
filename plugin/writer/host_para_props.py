# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Snapshot and restore of the direct paragraph properties a block write replaces.

``range_host_paragraphs`` / ``host_paragraphs_from_elements`` record each old
paragraph's style and direct paragraph properties (``HostPara``) before the
write clears it. ``restore_host_para_props`` gives them back to the imported
paragraphs and clears values ``SwHTMLParser`` stamped from the import target.
``raise_if_direct_breaks_lost`` refuses an untracked write that dropped a
direct break or page style on paragraph 2 or later. The direct paragraph
property tables and the ``setPropertyValues`` / shared-item reset helpers here
are also used by the StarWriter import engine in ``html_import``. This module
does not import ``html_import``. LibrePy ships it because ``html_import`` and
``html_block_replace`` import it.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence, cast

import uno

from plugin.doc.compound_undo import ControllerLock
from plugin.doc.text_helpers import (
    CLEARABLE_PARA_PROPERTIES,
    enumerable_range,
    iter_elements,
    reset_properties_to_default,
    set_paragraph_background,
    visible_portions,
)
from plugin.framework.errors import ToolExecutionError
from plugin.framework.uno_context import supports_service, uno_any
from . import html_import_styles, record_changes
from .edit_locks import BLOCKING_BREAK_TYPES, BREAK_CHECK_PROPS, direct_break_label, object_lock_message
from .math.math_mml_export import is_display_formula_paragraph


_STAMPED_CHAR_STYLE_PROPS = (
    "CharHeight",
    "CharHeightAsian",
    "CharHeightComplex",
    "CharPosture",
    "CharPostureAsian",
    "CharPostureComplex",
    "CharColor",
    "CharWeight",
    "CharWeightAsian",
    "CharWeightComplex",
    "CharFontName",
    "CharFontNameAsian",
    "CharFontNameComplex",
)

# Direct paragraph properties in SwHTMLParser::CallParser's GetParaAttr item set
# (sw/source/filter/html/swhtml.cxx:586-591: RES_PARATR_BEGIN..RES_PARATR_CONNECT_BORDER
# excluding RES_PARATR_NUMRULE, plus RES_LR_SPACE..RES_UL_SPACE and XATTR_FILL_*).
# CLEARABLE_PARA_PROPERTIES also brings in ParaKeepTogether (RES_KEEP), which sits outside
# GetParaAttr; that is harmless in STAMPED_STYLE_PROPS because SwHTMLParser never stamps it,
# so clear_stamped_style_attrs only ever clears values that actually landed as direct overrides.
_STAMPED_PARA_PROPERTIES = CLEARABLE_PARA_PROPERTIES + (
    "ParaLineSpacing",
    "ParaContextMargin",
    "ParaTabStops",
    "ParaWidows",
    "ParaOrphans",
    "ParaIsHyphenation",
    "ParaHyphenationNoCaps",
    "ParaHyphenationNoLastWord",
    "ParaHyphenationMaxLeadingChars",
    "ParaHyphenationMaxTrailingChars",
    "ParaHyphenationCompoundMinLeadingChars",
    "ParaHyphenationCompoundMinTrailingChars",
    "ParaHyphenationMaxHyphens",
    "ParaHyphenationMinWordLength",
    "ParaHyphenationZone",
    "ParaHyphenationZoneAlways",
    "ParaHyphenationZoneColumn",
    "ParaHyphenationZonePage",
    "ParaHyphenationZoneSpread",
    "ParaHyphenationKeep",
    "ParaHyphenationKeepType",
    "ParaHyphenationKeepLine",
    "ParaRegisterModeActive",
    "ParaVertAlignment",
    "SnapToGrid",
    "DropCapFormat",
    "DropCapWholeWord",
    "ParaExpandSingleWord",
    "ParaLastLineAdjust",
    "ParaIsHangingPunctuation",
    "ParaIsCharacterDistance",
    "ParaIsForbiddenRules",
    "ParaIsConnectBorder",
)

# Direct paragraph properties outside swhtml.cxx:586-591 (copied by lcl_CopyStyle,
# DocumentRedlineManager.cxx:433-436, or left on reused host paragraphs).
_NON_STAMPED_PARA_PROPERTIES = (
    "LeftBorder",
    "RightBorder",
    "TopBorder",
    "BottomBorder",
    "LeftBorderDistance",
    "RightBorderDistance",
    "TopBorderDistance",
    "BottomBorderDistance",
    "ParaShadowFormat",
    "OutlineLevel",
    "WritingMode",
    "WritingModeAutomatic",
)

STAMPED_STYLE_PROPS = _STAMPED_CHAR_STYLE_PROPS + _STAMPED_PARA_PROPERTIES

# All non-break direct paragraph properties dropped on absorb paragraphs and restored
# across block/redline writes.
ABSORB_PARA_PROPERTIES = _STAMPED_PARA_PROPERTIES + _NON_STAMPED_PARA_PROPERTIES

# Direct paragraph properties a block or header/footer write gives back to each imported
# paragraph that takes an old paragraph's place; PageDescName must precede PageNumberOffset.
# SwTextNode::MakeNewTextNode (sw/source/core/txtnode/ndtxt.cxx:3117-3163) strips break and page
# style from appended nodes, and lcl_RstAttr (sw/source/core/doc/docfmt.cxx:120-216) will not
# reset them anyway, so they are never part of the stamp.
HOST_PARA_PROPERTIES = ABSORB_PARA_PROPERTIES + (
    "BreakType",
    "PageDescName",
    "PageNumberOffset",
)

# UNO properties that share one Writer SfxPoolItem (RES_UL_SPACE, RES_BOX, RES_PARATR_ADJUST,
# RES_PARATR_DROP, RES_PARATR_HYPHENZONE): resetting or setting one affects its siblings.
_SHARED_ITEM_GROUPS = (
    frozenset({"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"}),
    frozenset({
        "LeftBorder",
        "RightBorder",
        "TopBorder",
        "BottomBorder",
        "LeftBorderDistance",
        "RightBorderDistance",
        "TopBorderDistance",
        "BottomBorderDistance",
    }),
    frozenset({"ParaAdjust", "ParaLastLineAdjust", "ParaExpandSingleWord"}),
    frozenset({"DropCapFormat", "DropCapWholeWord"}),
    frozenset(n for n in _STAMPED_PARA_PROPERTIES if "Hyphenation" in n),
)


# An indent measured in characters, as East Asian Word files have, reads as None under its plain name,
# which cannot be written back. The unit name carries the number with its unit.
_UNIT_PROPERTIES = {
    "ParaLeftMargin": "ParaLeftMarginUnit",
    "ParaRightMargin": "ParaRightMarginUnit",
    "ParaFirstLineIndent": "ParaFirstLineIndentUnit",
}


def supported_para_names(para: Any, names: Sequence[str]) -> tuple[str, ...]:
    """The *names* that *para* has; some hyphenation and typography names exist only on newer LibreOffice."""
    info = para.getPropertySetInfo()
    return tuple(n for n in names if info.hasPropertyByName(n))


_TYPED_SEQUENCE_PROPS = {
    "ParaTabStops": "[]com.sun.star.style.TabStop",
    "CharInteropGrabBag": "[]com.sun.star.beans.PropertyValue",
    "ParaInteropGrabBag": "[]com.sun.star.beans.PropertyValue",
}


def set_para_props(target: Any, props: Mapping[str, Any]) -> None:
    """Write *props* onto *target* in one ``setPropertyValues`` call.

    The call is one ``SwUnoCursorHelper::SetPropertyValues`` (``unoobj.cxx``) that
    applies the values in mapping order to one item set. So ``PageDescName`` before
    ``PageNumberOffset`` behaves like two writes in that order. A rejected value raises
    and none of the batch is set.

    Sequence-typed properties in ``_TYPED_SEQUENCE_PROPS`` (``ParaTabStops`` as ``[]TabStop``
    for ``SvxTabStopItem::PutValue`` in ``editeng/source/items/paraitem.cxx``, and
    ``CharInteropGrabBag`` / ``ParaInteropGrabBag`` as ``[]PropertyValue``) are wrapped with
    ``uno_any`` because Writer rejects an untyped ``[]any``. ``uno.invoke`` keeps the nested
    ``uno.Any`` typed before LibreOffice 26.8.
    """
    if not props:
        return
    values = tuple(
        uno_any(_TYPED_SEQUENCE_PROPS[n], v) if n in _TYPED_SEQUENCE_PROPS else v
        for n, v in props.items()
    )
    uno.invoke(target, "setPropertyValues", cast("Any", (tuple(props), values)))


def reset_para_props_preserving_siblings(
    para: Any,
    to_reset: Sequence[str],
    *,
    should_keep: Callable[[str, Any], bool],
) -> None:
    """Reset *to_reset* on *para* while preserving direct siblings in shared ``SfxPoolItem`` groups."""
    if not to_reset:
        return
    reset_set = set(to_reset)
    saved: list[tuple[str, Any]] = []
    for group in _SHARED_ITEM_GROUPS:
        if not (group & reset_set):
            continue
        siblings = tuple(group - reset_set)
        if not siblings:
            continue
        for sib in supported_para_names(para, siblings):
            if para.getPropertyState(sib).value == "DIRECT_VALUE":
                val = para.getPropertyValue(sib)
                if should_keep(sib, val):
                    saved.append((sib, val))
    reset_properties_to_default(para, to_reset)
    set_para_props(para, dict(saved))


class HostPara(NamedTuple):
    """Paragraph style and direct paragraph properties of one paragraph a block write replaces."""

    style: str
    props: dict[str, Any]


def hosts_have_props(hosts: Sequence[HostPara | None]) -> bool:
    """True when a host saved direct paragraph properties.

    A ``HostPara`` is a non-empty tuple and always truthy. Restore and the break check
    only act on hosts with saved properties.
    """
    return any(host is not None and host.props for host in hosts)


def direct_para_values(para: Any, names: Sequence[str]) -> dict[str, Any]:
    """Direct values of *names* on *para*; a solid fill is stored once under ``ParaBackColor``.

    Every name must exist on *para*: ``getPropertyStates`` rejects the whole batch otherwise.
    """
    names = tuple(names)
    direct = tuple(n for n, st in zip(names, para.getPropertyStates(names)) if st.value == "DIRECT_VALUE")
    kept = dict(zip(direct, para.getPropertyValues(direct))) if direct else {}
    # A direct solid fill lives in XATTR_FILL* (see set_paragraph_background) and is stored once
    # under ParaBackColor; a style-inherited fill is not captured.
    if "ParaBackColor" in kept and para.getPropertyValue("FillStyle").value == "SOLID":
        kept["ParaBackColor"] = para.getPropertyValue("FillColor")
    for name, unit_name in _UNIT_PROPERTIES.items():
        if name in kept and kept[name] is None:
            del kept[name]
            kept[unit_name] = para.getPropertyValue(unit_name)
    return kept


def host_paragraphs_from_elements(elements: Iterable[Any]) -> tuple[HostPara | None, ...]:
    """Style and direct paragraph properties for each element in *elements*; None for a table."""
    hosts: list[HostPara | None] = []
    names: tuple[str, ...] = ()
    for el in elements:
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            hosts.append(None)
            continue
        if not names:
            names = supported_para_names(el, HOST_PARA_PROPERTIES)
        hosts.append(HostPara(el.getPropertyValue("ParaStyleName"), direct_para_values(el, names)))
    return tuple(hosts)


def range_host_paragraphs(rng: Any) -> tuple[HostPara | None, ...]:
    """Style and direct paragraph properties of each element *rng* covers, in order; None for a table.

    Enumerates through ``enumerable_range`` so a range inside a table cell yields the cell's
    paragraphs rather than the outer table.
    """
    return host_paragraphs_from_elements(iter_elements(enumerable_range(rng).createEnumeration()))


def imported_para_props(host: HostPara | None) -> dict[str, Any]:
    """Return properties ``SwHTMLParser`` stamps or copies onto every imported paragraph from *host*."""
    if host is None:
        return {}
    return {k: v for k, v in host.props.items() if k in ABSORB_PARA_PROPERTIES}


def restore_host_para_props(
    model: Any,
    new_elems: Iterable[Any],
    hosts: Sequence[HostPara | None],
    content: str,
    *,
    stamped: Mapping[str, Any],
    first_host_kept: bool,
) -> None:
    """Restore saved direct paragraph properties onto *new_elems* and clear stamped values.

    *hosts* comes from ``range_host_paragraphs`` / ``host_paragraphs_from_elements`` before the
    write. A ``None`` host leaves its element as imported: a table, or a slot the caller
    restores itself. Callers pass the bounded imported elements in *new_elems* and leave out
    a partial write's rejoined tail. When the import made exactly ``len(hosts)`` elements,
    element *k* takes ``hosts[k]``. Otherwise, when *first_host_kept* is true, element 0
    takes ``hosts[0]`` and every later element is unmapped: no old paragraph's properties
    come back to it, and any *stamped* values it did not ask for are cleared so it shows its
    paragraph style's own values. When *first_host_kept* is false (such as ``full_document``
    or header/footer rewrites, which clear the region first), a count mismatch changes
    nothing.

    A paragraph whose style differs from the old paragraph's does not regain the old
    paragraph's properties, though stamped attributes it did not ask for are still cleared.
    A name set by that block's ``data-lo-para``, inline ``style="..."``, or own alignment wins.
    A centered formula-only paragraph keeps its ``ParaAdjust``, like a ``data-lo-para`` name. A direct value already on the new
    paragraph is kept when it differs from the old paragraph's value, from *stamped*, and from
    the paragraph style's value. *stamped* holds the import target's direct
    ``ABSORB_PARA_PROPERTIES`` attributes, which reach every imported paragraph via
    ``SwHTMLParser::SetTextCollAttrs`` (``sw/source/filter/html/swhtml.cxx:4835-4856``) stamping
    and ``SwTextNode::MakeNewTextNode`` (``sw/source/core/txtnode/ndtxt.cxx:3117-3163``,
    ``:3243``) copying; a stamped value absent from the mapped host is reset to default.

    States are read once per paragraph because shared ``SfxPoolItem`` groups (such as
    ``RES_UL_SPACE`` and ``RES_BOX``) couple several UNO names; resetting a stamped name
    preserves direct siblings and writes back any host sibling in the same group. Each
    paragraph's restored properties are written in one call. Writes are untracked: a
    recorded write keeps the struck old paragraphs, and Reject restores them.
    """
    elems = list(new_elems)
    if len(elems) == len(hosts):
        pairs: list[tuple[Any, HostPara | None]] = list(zip(elems, hosts))
    elif first_host_kept:
        # No paragraph style is named "", so an unmapped element only loses the stamp.
        unmapped = HostPara("", {})
        pairs = [(el, hosts[0] if idx == 0 else unmapped) for idx, el in enumerate(elems)]
    else:
        return
    block_records = html_import_styles.extract_block_lo_styles(content).records
    # Layout waits until this batch of paragraph writes ends (SwXTextDocument::lockControllers, unotxdoc.cxx).
    with ControllerLock(model), record_changes.record_changes(model, False):
        para_idx = -1
        for para, host in pairs:
            if not supports_service(para, "com.sun.star.text.Paragraph"):
                continue
            para_idx += 1
            if host is None:
                continue
            para_style = para.getPropertyValue("ParaStyleName")
            same_style = para_style == host.style
            target_props = host.props if same_style else {}
            if not target_props and not stamped:
                continue
            rec = block_records[para_idx] if para_idx < len(block_records) else None
            css = rec.para_css() if rec is not None else None
            explicit_uno = (
                {u for u, _unused in html_import_styles.parse_data_lo_para(css)[0].values()}
                if css
                else set()
            )
            if rec is not None and rec.inline_para_props:
                explicit_uno |= rec.inline_para_props
            # place_formulas centers a display formula's paragraph before this restore runs.
            # Treat that centering as content so it is neither reset as a stamp nor overwritten
            # by the host's ParaAdjust.
            if "ParaAdjust" in stamped and is_display_formula_paragraph(para, visible_portions(para)):
                explicit_uno.add("ParaAdjust")
            explicit_uno |= {_UNIT_PROPERTIES[name] for name in explicit_uno & _UNIT_PROPERTIES.keys()}
            check_names = tuple(dict.fromkeys((*target_props, *stamped)))
            current = direct_para_values(para, check_names)
            to_reset = [
                name
                for name, stamp_val in stamped.items()
                if name not in target_props
                and name not in explicit_uno
                and name in current
                and current[name] == stamp_val
            ]
            reset_set = set(to_reset)
            if to_reset:
                reset_para_props_preserving_siblings(
                    para,
                    to_reset,
                    should_keep=lambda sib, val: (
                        sib not in target_props and (sib in explicit_uno or val != stamped.get(sib))
                    ),
                )
            shared_with_touched = {
                p for g in _SHARED_ITEM_GROUPS if g & (explicit_uno | reset_set) for p in g
            }
            writes: dict[str, Any] = {}
            style_values: dict[str, Any] | None = None
            for name, value in target_props.items():
                if name in explicit_uno:
                    continue
                if name not in shared_with_touched and name in current:
                    if current[name] == value:
                        continue
                    if current[name] != stamped.get(name):
                        if style_values is None:
                            # Clearing one property of a shared item makes its siblings direct with their style's value.
                            style_values = _style_values(model, para_style, tuple(current))
                        if current[name] != style_values.get(name):
                            continue
                if name == "ParaBackColor":
                    set_paragraph_background(para, value)
                else:
                    writes[name] = value
            set_para_props(para, writes)


def _style_values(model: Any, style_name: str, names: tuple[str, ...]) -> dict[str, Any]:
    """The values paragraph style *style_name* gives for *names*."""
    style = model.getStyleFamilies().getByName("ParagraphStyles").getByName(style_name)
    known = supported_para_names(style, names)
    return dict(zip(known, style.getPropertyValues(known))) if known else {}


def _direct_para_breaks(props: Mapping[str, Any]) -> list[tuple[str, str, int | None]]:
    """Direct break and page-style entries from a ``direct_para_values`` mapping.

    Only positive ``PageNumberOffset`` values are tracked (0 and None are treated as no restart,
    matching ``direct_page_break`` and ``page.py``; an explicit restart at page 0 in
    LibreOffice 7+ is not distinguished from no restart).
    """
    out: list[tuple[str, str, int | None]] = []
    bt = props.get("BreakType")
    if bt is not None:
        bt_val = bt.value
        if isinstance(bt_val, str) and bt_val in BLOCKING_BREAK_TYPES:
            out.append(("break", bt_val, None))
    pd = props.get("PageDescName")
    if isinstance(pd, str) and pd:
        raw_off = props.get("PageNumberOffset")
        off = raw_off if isinstance(raw_off, int) and raw_off > 0 else None
        out.append(("page", pd, off))
    return out


def raise_if_direct_breaks_lost(
    hosts: Sequence[HostPara | None],
    new_elems: Sequence[Any] | Callable[[], Sequence[Any]],
    *,
    partial_last: bool = False,
    code: str = "OBJECT_IN_REPLACE_RANGE",
    full_document: bool = False,
) -> None:
    """Raise inside the write's undo group when an untracked replace drops a direct break or page style on paragraph 2+.

    *hosts* is the pre-clear element snapshot; index 0 keeps its host paragraph's break and
    page style, so indices ``1..len(hosts)-1`` are checked against *new_elems*. When
    *partial_last* is true, the last replaced paragraph's surviving tail is rejoined onto
    ``new_elems[-1]`` whenever at least two elements remain, so ``hosts[-1]`` maps to
    ``new_elems[-1]`` even when the total element count changed. Callers run this inside the
    write's undo group so raising rolls the edit back cleanly.
    """
    expected = [
        (idx, brks)
        for idx in range(1, len(hosts))
        if (host := hosts[idx]) is not None and (brks := _direct_para_breaks(host.props))
    ]
    if not expected:
        return
    elems = list(new_elems) if isinstance(new_elems, Sequence) else list(new_elems())
    same_count = len(elems) == len(hosts)
    lost_labels: list[str] = []
    for idx, wanted in expected:
        if same_count:
            target = elems[idx]
        elif partial_last and idx == len(hosts) - 1 and len(elems) >= 2:
            target = elems[-1]
        else:
            target = None
        if target is not None and supports_service(target, "com.sun.star.text.Paragraph"):
            actual = set(_direct_para_breaks(direct_para_values(target, BREAK_CHECK_PROPS)))
        else:
            actual = set()
        for kind_tag, val, off in wanted:
            if (kind_tag, val, off) not in actual:
                lost_labels.append(direct_break_label(kind_tag, val))
    if lost_labels:
        subject = ", ".join(dict.fromkeys(lost_labels))
        raise ToolExecutionError(
            object_lock_message(subject, code=code, full_document=full_document),
            code=code,
        )
