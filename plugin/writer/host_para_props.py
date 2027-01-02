# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Snapshot and restore of the direct paragraph properties a block write replaces.

``range_host_paragraphs`` / ``host_paragraphs_from_elements`` record each old
paragraph's style, direct paragraph properties, and text (``HostPara``) before the
write clears it, including a direct empty ``NumberingStyleName`` (numbering
turned off). ``restore_host_para_props`` gives them back to the imported
paragraphs and clears values ``SwHTMLParser`` stamped from the import target.
``raise_if_direct_breaks_lost`` refuses an untracked write that dropped a
direct break or page style on paragraph 2 or later, using the same paragraph
pairing as restore except that items after the first in a count-changed list
are restored without their break and treated as unpaired. ``pair_hosts_by_text``
is that text matcher, including
when the element counts are equal. The direct paragraph property tables and the shared-item
reset helper here are also used by the StarWriter import engine in
``html_import``. This module does not import ``html_import``. LibrePy ships
it because ``html_import`` and ``html_block_replace`` import it.
"""

from __future__ import annotations

import difflib
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from plugin.doc.compound_undo import ControllerLock
from plugin.doc.text_helpers import (
    CLEARABLE_PARA_PROPERTIES,
    UNIT_PARA_PROPERTIES,
    direct_para_values,
    enumerable_range,
    iter_elements,
    reset_properties_to_default,
    set_para_props,
    set_paragraph_background,
    visible_portions,
)
from plugin.framework.errors import ToolExecutionError
from plugin.framework.uno_context import supports_service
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


def supported_para_names(para: Any, names: Sequence[str]) -> tuple[str, ...]:
    """The *names* that *para* has; some hyphenation and typography names exist only on newer LibreOffice."""
    info = para.getPropertySetInfo()
    return tuple(n for n in names if info.hasPropertyByName(n))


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
    """Paragraph style, direct paragraph properties, and text of one paragraph a block write replaces.

    ``props`` also holds ``NumberingStyleName`` ``""`` when that paragraph had numbering
    turned off directly. A direct list is not saved: putting it back would overwrite
    numbering the new content asked for.
    """

    style: str
    props: dict[str, Any]
    text: str = ""


def hosts_have_props(hosts: Sequence[HostPara | None]) -> bool:
    """True when a host saved direct paragraph properties.

    A ``HostPara`` is a non-empty tuple and always truthy. Restore and the break check
    only act on hosts with saved properties.
    """
    return any(host is not None and host.props for host in hosts)


def host_paragraphs_from_elements(elements: Iterable[Any]) -> tuple[HostPara | None, ...]:
    """Style, direct paragraph properties, and text for each element in *elements*; None for a table.

    A paragraph whose ``NumberingStyleName`` is direct and empty also saves that empty
    name, so a later restore can keep numbering off. ``NumberingStyleName`` is not in
    ``HOST_PARA_PROPERTIES``: saving a direct list there would put it back over new text.
    """
    hosts: list[HostPara | None] = []
    names: tuple[str, ...] = ()
    for el in elements:
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            hosts.append(None)
            continue
        if not names:
            names = supported_para_names(el, HOST_PARA_PROPERTIES)
        props = direct_para_values(el, names)
        # Word numId 0 and a heading whose number was turned off store a direct empty name.
        if (
            el.getPropertyState("NumberingStyleName").value == "DIRECT_VALUE"
            and not el.getPropertyValue("NumberingStyleName")
        ):
            props["NumberingStyleName"] = ""
        hosts.append(
            HostPara(el.getPropertyValue("ParaStyleName"), props, el.getString())
        )
    return tuple(hosts)


def range_host_paragraphs(rng: Any) -> tuple[HostPara | None, ...]:
    """Style, direct paragraph properties, and text of each element *rng* covers, in order; None for a table.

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
    list_records: Sequence[html_import_styles.BlockRecord] | None = None,
) -> None:
    """Restore saved direct paragraph properties onto *new_elems* and clear stamped values.

    *hosts* comes from ``range_host_paragraphs`` / ``host_paragraphs_from_elements`` before the
    write. A ``None`` host leaves its element as imported: a table, or a slot the caller
    restores itself. Callers pass the bounded imported elements in *new_elems* and leave out
    a partial write's rejoined tail. When the import made exactly ``len(hosts)`` elements,
    element *k* takes ``hosts[k]``. Otherwise, when *first_host_kept* is true and
    *list_records* is None, element 0 takes ``hosts[0]`` and every later element is unmapped:
    no old paragraph's properties come back to it, and any *stamped* values it did not ask
    for are cleared so it shows its paragraph style's own values. When *first_host_kept* is
    true and *list_records* is provided (an untracked rewrite of a single same-kind list),
    leading list-item paragraphs pair the first item with ``hosts[0]``, the last leading
    list item with ``hosts[-1]``, and every item between them with a shared host holding
    the style and non-break properties all old interior items agree on (or, when the old
    list has no interior item, the old last item's non-break properties with the old first
    item's ``ParaBottomMargin``); break and page-style properties are stripped after
    element 0, and elements after that list stay unmapped. When supplied, *list_records*
    is also reused as the block records instead of re-parsing *content*. When
    *first_host_kept* is false (such as ``full_document``
    or header/footer rewrites, which clear the region first) and the counts differ, old and
    new paragraphs are paired by text so a surviving line keeps its direct layout. Exact
    text matches first; a changed block then matches without digits so a page-number field
    can still pair. Pairing runs only when at least one line matched that way; with no
    surviving line the write is new text and every imported element stays unmapped. Blank
    paragraphs pair only between those matched lines. When the old first paragraph moves
    off the first slot, it keeps layout such as tab stops and margins and leaves its break
    and page style on the new first paragraph. A new line with no old partner stays unmapped.

    A paragraph whose style differs from the old paragraph's does not regain the old
    paragraph's properties, though stamped attributes it did not ask for are still cleared.
    A name set by that block's ``data-lo-para``, non-break inline ``style="..."``, or own
    alignment wins. A list the content asks for (``in_list`` or ``data-lo-list*``) keeps
    its own ``NumberingStyleName``, so numbering-off from the old paragraph does not
    overwrite it. A centered formula-only paragraph keeps its ``ParaAdjust``, like a
    ``data-lo-para`` name. A direct value already on the new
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

    While Track Changes records, the first block's inline values do not count: the import
    runs without ``_drop_leading_block_guard`` and can drop them, so the old value comes back.
    Its top and bottom margins do count, because ``apply_block_lo_styles`` writes them itself.
    """
    elems = list(new_elems)
    pairs = _host_pairs(
        elems, hosts, first_host_kept=first_host_kept, list_records=list_records
    )
    block_records = (
        list_records
        if list_records is not None
        else html_import_styles.extract_block_lo_styles(content).records
    )
    # Read before the block below turns recording off.
    recording = record_changes.is_recording_changes(model)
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
            if rec is not None and rec.inline_para_props and not (recording and para_idx == 0):
                # Keep break and page-style names out of explicit_uno so inline CSS never
                # clears an existing break or page style.
                explicit_uno |= rec.inline_para_props - frozenset(BREAK_CHECK_PROPS)
            if rec is not None:
                # Without this a named margin that equals the style's value looks dropped.
                explicit_uno |= rec.margin_props()
                # A list the content asks for owns NumberingStyleName; restoring numbering-off
                # would strip that list from the imported paragraph.
                if rec.in_list or rec.has_list_attrs():
                    explicit_uno.add("NumberingStyleName")
            # place_formulas centers a display formula's paragraph before this restore runs.
            # Treat that centering as content so it is neither reset as a stamp nor overwritten
            # by the host's ParaAdjust.
            if "ParaAdjust" in stamped and is_display_formula_paragraph(para, visible_portions(para)):
                explicit_uno.add("ParaAdjust")
            explicit_uno |= {UNIT_PARA_PROPERTIES[name] for name in explicit_uno & UNIT_PARA_PROPERTIES.keys()}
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


def _match_para_text(text: str) -> str:
    """Digit-free text used to pair a changed block when counts differ.

    Digits are dropped so a page-number field that reads as ``1`` on the snapshot
    still matches the same line when the imported field reads as ``0`` or empty.
    A line that is only a page number keeps a ``#`` key so it can still pair.
    """
    compact = " ".join("".join(ch for ch in text if not ch.isdigit()).split())
    if compact:
        return compact
    if any(ch.isdigit() for ch in text):
        return "#"
    return ""


def _without_breaks(host: HostPara) -> HostPara:
    """Copy *host* without break or page-style properties so an added or moved paragraph does not repeat them."""
    return host._replace(
        props={name: value for name, value in host.props.items() if name not in BREAK_CHECK_PROPS}
    )


def _between_host(hosts: Sequence[HostPara | None]) -> HostPara:
    """Shared host for list items between the first and last when a rewritten list changes length.

    With old interior items, keep only their shared style and non-break properties so no
    item-specific override moves onto another item. Without old interior items, take the
    old last item's non-break properties and the old first item's bottom margin so neither
    end's outer spacing opens a gap inside the list.
    """
    paras = [h for h in hosts if h is not None]
    inner = paras[1:-1]
    if inner:
        base = inner[0]
        if any(h.style != base.style for h in inner):
            return HostPara("", {})
        return base._replace(props={
            k: v
            for k, v in base.props.items()
            if k not in BREAK_CHECK_PROPS and all(k in h.props and h.props[k] == v for h in inner)
        })
    first, last = paras[0], paras[-1]
    props = {k: v for k, v in last.props.items() if k not in BREAK_CHECK_PROPS and k != "ParaBottomMargin"}
    if "ParaBottomMargin" in first.props:
        props["ParaBottomMargin"] = first.props["ParaBottomMargin"]
    return last._replace(props=props)


def _host_pairs(
    elems: Sequence[Any],
    hosts: Sequence[HostPara | None],
    *,
    first_host_kept: bool,
    list_records: Sequence[html_import_styles.BlockRecord] | None = None,
) -> list[tuple[Any, HostPara | None]]:
    """Pair each imported element with the host whose properties restore should apply.

    Equal counts pair by position. When the counts differ and *first_host_kept* is
    true, only element 0 takes ``hosts[0]`` and later elements stay unmapped unless
    *list_records* marks a rewritten list. In that case, leading list-item paragraphs
    pair the first item with ``hosts[0]``, the last leading list item with ``hosts[-1]``,
    and every item between them with ``_between_host(hosts)``, stripping break and
    page-style properties after element 0; elements after that list stay unmapped. When
    *first_host_kept* is false, surviving lines pair by text. After a text pair, the
    first new paragraph keeps the old first paragraph's break and page style.
    """
    if len(elems) == len(hosts):
        return list(zip(elems, hosts))
    if first_host_kept:
        # No paragraph style is named "", so an unmapped element only loses the stamp.
        unmapped = HostPara("", {})
        if list_records is None:
            return [(el, hosts[0] if idx == 0 else unmapped) for idx, el in enumerate(elems)]
        n = 0
        for el in elems:
            if (
                not supports_service(el, "com.sun.star.text.Paragraph")
                or n >= len(list_records)
                or not list_records[n].in_list
            ):
                break
            n += 1
        between = _between_host(hosts)
        pairs: list[tuple[Any, HostPara | None]] = []
        host: HostPara | None
        for idx, el in enumerate(elems):
            if idx >= n:
                host = unmapped
            elif idx == 0:
                host = hosts[0]
            elif idx == n - 1:
                host = _without_breaks(hosts[-1]) if hosts[-1] is not None else None
            else:
                host = between
            pairs.append((el, host))
        return pairs
    pairs = pair_hosts_by_text(elems, hosts)
    # The first new paragraph keeps the old first paragraph's break and page style.
    first = hosts[0] if hosts else None
    if first is not None:
        for new_idx, (elem, host) in enumerate(pairs):
            if new_idx > 0 and host is first:
                pairs[new_idx] = (elem, _without_breaks(first))
                break
    return pairs


def pair_hosts_by_text(
    elems: Sequence[Any],
    hosts: Sequence[HostPara | None],
) -> list[tuple[Any, HostPara | None]]:
    """Pair imported elements with old hosts by paragraph text.

    Only non-empty paragraphs go into ``difflib``, so a run of blanks cannot outrank
    real lines and pairing stays cheap on documents with many empty paragraphs.
    Exact text matches first; the digit-free key runs only inside a ``replace`` block
    so lines that differ only by number keep their own layout. A same-length
    ``replace`` on that second pass still pairs a line whose wording changed, but
    only after at least one line matched exactly or without digits. With no
    surviving line the write is new text, not an edit, so every element stays
    unmapped. Empty paragraphs pair only in the gaps between those matched lines.
    An inserted line stays unmapped. Each paired host is the original object, so
    a caller can match it by identity.
    """
    old = [(i, host.text) for i, host in enumerate(hosts) if host is not None and host.text]
    new_paras = [
        (i, el.getString())
        for i, el in enumerate(elems)
        if supports_service(el, "com.sun.star.text.Paragraph")
    ]
    new = [(i, text) for i, text in new_paras if text]
    anchors: list[tuple[int, int]] = []
    matched = False

    def match(
        old_block: list[tuple[int, str]],
        new_block: list[tuple[int, str]],
        key: Callable[[str], str],
        last: bool,
    ) -> None:
        nonlocal matched
        ops = difflib.SequenceMatcher(
            None,
            [key(text) for _idx, text in old_block],
            [key(text) for _idx, text in new_block],
            autojunk=False,
        ).get_opcodes()
        for op, a1, a2, b1, b2 in ops:
            matched = matched or op == "equal"
            if op == "equal" or (last and op == "replace" and a2 - a1 == b2 - b1):
                anchors.extend((old_block[a1 + k][0], new_block[b1 + k][0]) for k in range(a2 - a1))
            elif op == "replace" and not last:
                match(old_block[a1:a2], new_block[b1:b2], _match_para_text, True)

    match(old, new, lambda text: text, False)
    # With no surviving line this is a new text, not an edit.
    if not matched:
        return [(el, None) for el in elems]

    pairs: list[tuple[Any, HostPara | None]] = [(el, None) for el in elems]
    for old_idx, new_idx in anchors:
        pairs[new_idx] = (elems[new_idx], hosts[old_idx])
    # Empty paragraphs share one text, so pair them only between lines that already matched.
    bounds = [(-1, -1), *anchors, (len(hosts), len(elems))]
    for (old_lo, new_lo), (old_hi, new_hi) in zip(bounds, bounds[1:]):
        old_empty = [
            idx
            for idx in range(old_lo + 1, old_hi)
            if (host := hosts[idx]) is not None and not host.text
        ]
        new_empty = [
            idx
            for idx, text in new_paras
            if new_lo < idx < new_hi and not text
        ]
        for old_idx, new_idx in zip(old_empty, new_empty):
            pairs[new_idx] = (elems[new_idx], hosts[old_idx])
    return pairs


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
    first_host_kept: bool,
    partial_last: bool = False,
    code: str = "OBJECT_IN_REPLACE_RANGE",
    full_document: bool = False,
) -> None:
    """Raise inside the write's undo group when an untracked replace drops a direct break or page style on paragraph 2+.

    *hosts* is the pre-clear element snapshot; index 0 keeps its host paragraph's break and
    page style, so indices ``1..len(hosts)-1`` are checked against *new_elems*. Pairing is
    the same as ``restore_host_para_props``: equal counts by position, *first_host_kept*
    leaving later hosts unmapped when the counts differ (items after the first in a
    count-changed list are restored without their break, so this check treats them as
    unpaired), and a full-region rewrite pairing surviving lines by text. When
    *partial_last* is true and the counts differ, the last
    replaced paragraph's surviving tail is rejoined onto ``new_elems[-1]`` whenever at
    least two elements remain, so ``hosts[-1]`` maps to ``new_elems[-1]``. Callers run this
    inside the write's undo group so raising rolls the edit back cleanly.
    """
    expected = [
        (idx, brks)
        for idx in range(1, len(hosts))
        if (host := hosts[idx]) is not None and (brks := _direct_para_breaks(host.props))
    ]
    if not expected:
        return
    elems = list(new_elems) if isinstance(new_elems, Sequence) else list(new_elems())
    if partial_last and len(elems) != len(hosts):
        pairs = [(elems[-1], hosts[-1])] if len(elems) >= 2 else []
    else:
        pairs = _host_pairs(elems, hosts, first_host_kept=first_host_kept)
    # Keyed by identity because equal hosts are common. A first host that moved off slot 0
    # is paired as a copy without its break, so it is not found here; index 0 is never checked.
    paired = {id(host): elem for elem, host in pairs}
    lost_labels: list[str] = []
    dropped_break = False
    for idx, wanted in expected:
        target = paired.get(id(hosts[idx]))
        if target is not None and supports_service(target, "com.sun.star.text.Paragraph"):
            actual = set(_direct_para_breaks(direct_para_values(target, BREAK_CHECK_PROPS)))
        else:
            actual = set()
        for kind_tag, val, off in wanted:
            if (kind_tag, val, off) not in actual:
                lost_labels.append(direct_break_label(kind_tag, val))
                dropped_break = dropped_break or target is None
    if lost_labels:
        subject = ", ".join(dict.fromkeys(lost_labels))
        raise ToolExecutionError(
            object_lock_message(subject, code=code, full_document=full_document, dropped_break=dropped_break),
            code=code,
        )
