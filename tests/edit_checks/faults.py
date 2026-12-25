# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Planted post-edit faults verifying that each check in :mod:`tests.edit_checks` catches its bug class."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Generic
from unittest.mock import patch

import uno
from com.sun.star.text import GraphicCrop
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.compound_undo import UndoLock
from plugin.framework.uno_context import enum_has_more, uno_any
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, AllowT, App, CheckName, Failure, SnapT, check_edits
from tests.edit_checks.writer import REFUSED_CALL, REPLACE_WORD, SET_TABLE_CELL, Allowed, WriterSnap
from tests.writer.doc_builders import body_elements, body_paragraphs

_EDITED_WORD_RE = re.compile(r"([A-Za-z]{4,})Edited\d{3}")
_PARAGRAPH_SERVICE = "com.sun.star.text.Paragraph"
_SAVE_ONLY_SUFFIX = " [saved-only drift]"


@dataclass(frozen=True)
class PlantedFault(Generic[SnapT, AllowT]):
    """One planted fault paired with the action it follows and the check(s) that must catch it."""

    name: str
    caught_by: frozenset[CheckName]
    action: Action[SnapT, AllowT]
    apply: Callable[[Any], None]
    on_save_only: bool = False
    restore: Callable[[Any], None] | None = None
    in_undo: bool = False
    expected_paths: tuple[str, ...] = ()


def _untouched_paragraphs(doc: Any) -> list[Any]:
    return [para for para in body_paragraphs(doc.getText()) if _EDITED_WORD_RE.search(para.getString()) is None]


def _edited_paragraph_and_match(doc: Any) -> tuple[int, list[Any], re.Match[str]]:
    paras = body_paragraphs(doc.getText())
    for idx, para in enumerate(paras):
        match = _EDITED_WORD_RE.search(para.getString())
        if match is not None:
            return idx, paras, match
    raise AssertionError("no edited word token found in body paragraphs")


def _replace_para_span(doc: Any, para: Any, start: int, length: int, replacement: str) -> None:
    cur = doc.getText().createTextCursorByRange(para.getStart())
    if start:
        cur.goRight(start, False)
    cur.goRight(length, True)
    cur.setString(replacement)


def fault_revert_edit(doc: Any) -> None:
    """The edit is taken back inside the tool's undo group while the tool still reports ok."""
    with UndoLock(doc, hide=True):
        idx, paras, match = _edited_paragraph_and_match(doc)
        _replace_para_span(doc, paras[idx], match.start(), len(match.group(0)), match.group(1))


def fault_wrong_paragraph(doc: Any) -> None:
    """The edited text lands in an adjacent paragraph instead of the targeted one."""
    with UndoLock(doc, hide=True):
        idx, paras, match = _edited_paragraph_and_match(doc)
        _replace_para_span(doc, paras[idx], match.start(), len(match.group(0)), match.group(1))
        neighbour = paras[idx + 1 if idx + 1 < len(paras) else idx - 1]
        doc.getText().insertString(neighbour.getEnd(), f" {match.group(0)}", False)


def fault_other_para_font_size(doc: Any) -> None:
    """Another paragraph's font size changes."""
    with UndoLock(doc, hide=True):
        para = next(p for p in _untouched_paragraphs(doc) if p.getString().strip())
        cur = doc.getText().createTextCursorByRange(para.getStart())
        cur.gotoEndOfParagraph(True)
        cur.setPropertyValue("CharHeight", float(cur.getPropertyValue("CharHeight")) + 4.0)


def fault_other_para_space_below(doc: Any) -> None:
    """Another paragraph's space below changes."""
    with UndoLock(doc, hide=True):
        para = _untouched_paragraphs(doc)[0]
        para.setPropertyValue("ParaBottomMargin", int(para.getPropertyValue("ParaBottomMargin") or 0) + 500)


def fault_other_para_loses_style(doc: Any) -> None:
    """Another paragraph loses its paragraph style."""
    with UndoLock(doc, hide=True):
        para = next(
            p for p in _untouched_paragraphs(doc) if str(p.getPropertyValue("ParaStyleName")) != "Standard"
        )
        para.setPropertyValue("ParaStyleName", "Standard")


def fault_other_para_list_type_changes(doc: Any) -> None:
    """Another list's numbering type switches from decimal numbers to uppercase letters."""
    with UndoLock(doc, hide=True):
        list_paras = [p for p in _untouched_paragraphs(doc) if str(p.getPropertyValue("NumberingStyleName") or "")]
        if not list_paras:
            raise AssertionError("no numbered list paragraphs found")
        for para in list_paras:
            para.setPropertyValue("NumberingStyleName", "Numbering ABC")


def fault_other_table_cell_wiped(doc: Any) -> None:
    """A sibling cell inside the edited table is cleared during a single-cell edit."""
    with UndoLock(doc, hide=True):
        table = doc.getTextTables().getByIndex(0)
        for name in table.getCellNames():
            cell = table.getCellByName(name)
            text = cell.getString()
            if text and not text.startswith("CellVal "):
                cell.setString("")
                return
    raise AssertionError("no unedited non-empty sibling cell found")


def fault_other_para_text_changes(doc: Any) -> None:
    """Another paragraph's text changes."""
    with UndoLock(doc, hide=True):
        para = _untouched_paragraphs(doc)[0]
        doc.getText().insertString(para.getEnd(), " stray", False)


def fault_other_para_lost(doc: Any) -> None:
    """Another paragraph is deleted."""
    with UndoLock(doc, hide=True):
        elements = body_elements(doc.getText())
        for idx in range(len(elements) - 1):
            el = elements[idx]
            nxt = elements[idx + 1]
            if not (el.supportsService(_PARAGRAPH_SERVICE) and nxt.supportsService(_PARAGRAPH_SERVICE)):
                continue
            if _EDITED_WORD_RE.search(el.getString()) is not None:
                continue
            has_special = False
            portions = el.createEnumeration()
            while enum_has_more(portions):
                pkind = str(portions.nextElement().getPropertyValue("TextPortionType"))
                if pkind in ("Footnote", "Annotation", "AnnotationEnd"):
                    has_special = True
            if has_special:
                continue
            cur = doc.getText().createTextCursorByRange(el.getStart())
            cur.gotoRange(nxt.getStart(), True)
            cur.setString("")
            return
    raise AssertionError("no deletable neighbour paragraph found")


def fault_other_para_duplicated(doc: Any) -> None:
    """Another paragraph appears twice."""
    with UndoLock(doc, hide=True):
        para = _untouched_paragraphs(doc)[0]
        copy_text = para.getString()
        cur = doc.getText().createTextCursorByRange(para.getEnd())
        doc.getText().insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        doc.getText().insertString(cur, copy_text, False)


def fault_other_para_loses_bold(doc: Any) -> None:
    """A word loses its bold formatting in another paragraph."""
    with UndoLock(doc, hide=True):
        for para in _untouched_paragraphs(doc):
            offset = 0
            portions = para.createEnumeration()
            while enum_has_more(portions):
                portion = portions.nextElement()
                text = portion.getString()
                if (
                    str(portion.getPropertyValue("TextPortionType")) == "Text"
                    and text
                    and float(portion.getPropertyValue("CharWeight") or 100.0) > 100.0
                ):
                    cur = doc.getText().createTextCursorByRange(para.getStart())
                    if offset:
                        cur.goRight(offset, False)
                    cur.goRight(len(text), True)
                    cur.setPropertyValue("CharWeight", 100.0)
                    return
                offset += len(text)
    raise AssertionError("no bold word found in untouched paragraphs")


def fault_header_text_changes(doc: Any) -> None:
    """The header's text changes during a body edit."""
    with UndoLock(doc, hide=True):
        style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        header = style.getPropertyValue("HeaderText")
        header.setString("Corrupted header")


def fault_comment_lost(doc: Any) -> None:
    """An existing comment is removed."""
    with UndoLock(doc, hide=True):
        fenum = doc.getTextFields().createEnumeration()
        while enum_has_more(fenum):
            fld = fenum.nextElement()
            if fld.supportsService("com.sun.star.text.textfield.Annotation"):
                fld.getAnchor().getText().removeTextContent(fld)
                return
    raise AssertionError("no comment found to remove")


def fault_bookmark_lost(doc: Any) -> None:
    """An existing bookmark is removed (preferring one covering the edited word)."""
    with UndoLock(doc, hide=True):
        bm_coll = doc.getBookmarks()
        names = list(bm_coll.getElementNames())
        if not names:
            raise AssertionError("no bookmark found to remove")
        target = bm_coll.getByName(names[0])
        for name in names:
            bm = bm_coll.getByName(name)
            if _EDITED_WORD_RE.search(bm.getAnchor().getString()) is not None:
                target = bm
                break
        target.getAnchor().getText().removeTextContent(target)


def fault_header_picture_lost(doc: Any) -> None:
    """A picture anchored in the header is removed during a body edit."""
    with UndoLock(doc, hide=True):
        gfx_coll = doc.getGraphicObjects()
        for name in gfx_coll.getElementNames():
            gfx = gfx_coll.getByName(name)
            anchor = gfx.getAnchor()
            if anchor is not None and anchor.getText().getImplementationName() == "SwXHeadFootText":
                anchor.getText().removeTextContent(gfx)
                return
    raise AssertionError("no header picture found to remove")


def fault_footnote_text_changes(doc: Any) -> None:
    """A footnote's text changes."""
    with UndoLock(doc, hide=True):
        doc.getFootnotes().getByIndex(0).getText().setString("Corrupted footnote body.")


def fault_table_column_width_changes(doc: Any) -> None:
    """A table's column separator shifts."""
    with UndoLock(doc, hide=True):
        table = doc.getTextTables().getByIndex(0)
        seps = list(table.getPropertyValue("TableColumnSeparators"))
        seps[0].Position = seps[0].Position + 1500 if seps[0].Position < 7000 else seps[0].Position - 1500
        uno.invoke(
            table,
            "setPropertyValue",
            ("TableColumnSeparators", uno_any("[]com.sun.star.text.TableColumnSeparator", tuple(seps))),
        )


def fault_page_margin_changes(doc: Any) -> None:
    """The page margin changes."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("LeftMargin", int(style.getPropertyValue("LeftMargin")) + 500)


def fault_paragraph_changed_only_in_saved_file(doc: Any) -> None:
    """Mutate an untouched paragraph strictly around export so only the saved file differs."""
    para = _untouched_paragraphs(doc)[-1]
    doc.getText().insertString(para.getEnd(), _SAVE_ONLY_SUFFIX, False)


def _restore_saved_only_paragraph(doc: Any) -> None:
    for para in body_paragraphs(doc.getText()):
        txt = para.getString()
        if txt.endswith(_SAVE_ONLY_SUFFIX):
            _replace_para_span(doc, para, len(txt) - len(_SAVE_ONLY_SUFFIX), len(_SAVE_ONLY_SUFFIX), "")
            return


def fault_undo_cleared(doc: Any) -> None:
    """The undo list is cleared without a tool warning."""
    doc.getUndoManager().clear()


def fault_two_undo_steps(doc: Any) -> None:
    """The edit leaves two undo steps instead of one."""
    um = doc.getUndoManager()
    um.enterUndoContext("Stray extra step")
    try:
        para = body_paragraphs(doc.getText())[-1]
        doc.getText().insertString(para.getEnd(), " ", False)
        cur = doc.getText().createTextCursorByRange(para.getEnd())
        cur.goLeft(1, True)
        cur.setString("")
    finally:
        um.leaveUndoContext()


def fault_refused_changed_document(doc: Any) -> None:
    """A refused call mutates the document anyway."""
    para = body_paragraphs(doc.getText())[0]
    doc.getText().insertString(para.getEnd(), " leaked", False)


def fault_page_style_sharing(doc: Any) -> None:
    """A page style's header-sharing switch and header distance change."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("FirstIsShared", False)
    style.setPropertyValue("HeaderBodyDistance", int(style.getPropertyValue("HeaderBodyDistance") or 0) + 300)


def fault_table_margin_and_keep(doc: Any) -> None:
    """A table's margin and keep-together rule change."""
    with UndoLock(doc, hide=True):
        table = doc.getTextTables().getByIndex(0)
        table.setPropertyValue("TopMargin", int(table.getPropertyValue("TopMargin") or 0) + 350)
        table.setPropertyValue("KeepTogether", not bool(table.getPropertyValue("KeepTogether")))


def fault_table_row_height_and_split(doc: Any) -> None:
    """A table row's height and split flag change."""
    with UndoLock(doc, hide=True):
        row = doc.getTextTables().getByIndex(0).getRows().getByIndex(0)
        row.setPropertyValue("IsAutoHeight", False)
        row.setPropertyValue("Height", int(row.getPropertyValue("Height") or 0) + 600)
        row.setPropertyValue("IsSplitAllowed", not bool(row.getPropertyValue("IsSplitAllowed")))


def fault_shape_rotation_and_fill(doc: Any) -> None:
    """A drawing shape's rotation and fill color change."""
    with UndoLock(doc, hide=True):
        page = doc.getDrawPage()
        for idx in range(page.getCount()):
            shp = page.getByIndex(idx)
            if shp.getShapeType() != "FrameShape":
                shp.setPropertyValue("RotateAngle", int(shp.getPropertyValue("RotateAngle") or 0) + 4500)
                shp.setPropertyValue("FillColor", 0x336699)
                return
    raise AssertionError("no drawing shape found")


def fault_chart_title_and_data(doc: Any) -> None:
    """An embedded chart's title and data change."""
    with UndoLock(doc, hide=True):
        embeds = doc.getEmbeddedObjects()
        for name in embeds.getElementNames():
            emb = embeds.getByName(name)
            if str(emb.getPropertyValue("CLSID") or "").upper() == "12DCAE26-281F-416F-A234-C3086127382E":
                chart_doc = emb.getEmbeddedObject()
                chart_doc.setPropertyValue("HasMainTitle", True)
                chart_doc.getTitle().String = "Altered Chart Title"
                chart_doc.getData().setData(((99.0, 88.0), (77.0, 66.0)))
                return
    raise AssertionError("no embedded chart found")


def fault_picture_crop_and_alt(doc: Any) -> None:
    """A picture's crop and alt-text description change."""
    with UndoLock(doc, hide=True):
        pic = doc.getGraphicObjects().getByIndex(0)
        crop = GraphicCrop()
        crop.Left = 200
        pic.setPropertyValue("GraphicCrop", crop)
        pic.setPropertyValue("Description", "Altered picture description")


def fault_frame_protection_and_bg(doc: Any) -> None:
    """A frame's protection flag and background color change."""
    with UndoLock(doc, hide=True):
        frame = doc.getTextFrames().getByIndex(0)
        frame.setPropertyValue("PositionProtected", not bool(frame.getPropertyValue("PositionProtected")))
        frame.setPropertyValue("BackColor", 0xCCFFCC)


def fault_section_indent_and_condition(doc: Any) -> None:
    """A section's indent and hide condition change."""
    with UndoLock(doc, hide=True):
        sec = doc.getTextSections().getByIndex(0)
        sec.setPropertyValue("SectionLeftMargin", int(sec.getPropertyValue("SectionLeftMargin") or 0) + 400)
        sec.setPropertyValue("Condition", "1 == 0")


def fault_note_settings_prefix(doc: Any) -> None:
    """Footnote settings prefix changes."""
    with UndoLock(doc, hide=True):
        settings = doc.getFootnoteSettings()
        settings.setPropertyValue("Prefix", "[")


def fault_comment_resolved_and_parent(doc: Any) -> None:
    """A comment's resolved flag toggles and a reply points to a different parent comment."""
    with UndoLock(doc, hide=True):
        anns: list[Any] = []
        fenum = doc.getTextFields().createEnumeration()
        while enum_has_more(fenum):
            fld = fenum.nextElement()
            if fld.supportsService("com.sun.star.text.textfield.Annotation"):
                anns.append(fld)
        reply = next((a for a in anns if a.getPropertyValue("ParentName")), None)
        if reply is None:
            raise AssertionError("no reply comment found")
        old_parent = reply.getPropertyValue("ParentName")
        other_parent = next(
            (a for a in anns if not a.getPropertyValue("ParentName") and a.getPropertyValue("Name") != old_parent),
            None,
        )
        if other_parent is None:
            raise AssertionError("no second parent comment found")
        reply.setPropertyValue("Resolved", not bool(reply.getPropertyValue("Resolved")))
        reply.setPropertyValue("ParentName", other_parent.getPropertyValue("Name"))


def fault_unused_style_definition(doc: Any) -> None:
    """An unused paragraph style's font size changes."""
    style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("UnusedStyle")
    style.setPropertyValue("CharHeight", float(style.getPropertyValue("CharHeight")) + 4.0)


def fault_document_properties(doc: Any) -> None:
    """Document title and custom property change."""
    dp = doc.getDocumentProperties()
    dp.Title = "Altered Document Title"
    dp.getUserDefinedProperties().setPropertyValue("ClientCode", "ALT-999")


def run_with_fault(
    ctx: Any,
    doc: Any,
    app: App[Any, Any],
    fault: PlantedFault[Any, Any],
    *,
    seed: int,
    initial_saved: dict[str, Any] | None = None,
) -> list[Failure]:
    """Run ``fault.action`` through :func:`check_edits` with *fault* injected immediately after the edit."""
    real_exec = TestingFactory.execute_tool
    armed = False

    check_save = "save" in fault.caught_by

    if fault.on_save_only:
        orig_save = app.save_snapshots
        restore = fault.restore

        def faulty_save_snapshots(save_ctx: Any, save_doc: Any) -> dict[str, Any]:
            if not armed:
                return orig_save(save_ctx, save_doc)
            # Corrupt on the main thread strictly across storeToURL; re-entering UNO from a C++
            # OnCopyTo listener deadlocks BinaryURP against the SolarMutex held by storeToURL.
            with UndoLock(save_doc):
                fault.apply(save_doc)
            try:
                return orig_save(save_ctx, save_doc)
            finally:
                with UndoLock(save_doc):
                    restore(save_doc)

        active_app = replace(app, save_snapshots=faulty_save_snapshots)

        def arm_after_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal armed
            res = real_exec(target_doc, *args, **kwargs)
            armed = True
            return res

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=arm_after_exec):
            return check_edits(
                ctx, doc, active_app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
            )

    def faulty_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if fault.in_undo:
            # Damage inside the tool's undo step so undo restores it and only neighbours/landed can catch it.
            um = target_doc.getUndoManager()
            um.enterUndoContext("planted fault")
            try:
                res = real_exec(target_doc, *args, **kwargs)
                fault.apply(target_doc)
            finally:
                um.leaveUndoContext()
            return res
        res = real_exec(target_doc, *args, **kwargs)
        fault.apply(target_doc)
        return res

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=faulty_exec):
        return check_edits(
            ctx, doc, app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
        )


FAULT_BOOKMARK_LOST = PlantedFault("bookmark_lost", frozenset({"neighbours"}), REPLACE_WORD, fault_bookmark_lost)
FAULT_HEADER_PICTURE_LOST = PlantedFault(
    "header_picture_lost", frozenset({"neighbours"}), REPLACE_WORD, fault_header_picture_lost
)

PLANTED_FAULTS: tuple[PlantedFault[WriterSnap, Allowed], ...] = (
    PlantedFault("edit_taken_back", frozenset({"landed"}), REPLACE_WORD, fault_revert_edit),
    PlantedFault("wrong_paragraph", frozenset({"landed", "neighbours"}), REPLACE_WORD, fault_wrong_paragraph),
    PlantedFault("other_table_cell_wiped", frozenset({"landed"}), SET_TABLE_CELL, fault_other_table_cell_wiped),
    PlantedFault("other_para_font_size", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_font_size),
    PlantedFault("other_para_space_below", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_space_below),
    PlantedFault("other_para_loses_style", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_loses_style),
    PlantedFault(
        "other_para_list_type_changes",
        frozenset({"neighbours"}),
        SET_TABLE_CELL,
        fault_other_para_list_type_changes,
    ),
    PlantedFault("other_para_text_changes", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_text_changes),
    PlantedFault("other_para_lost", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_lost),
    PlantedFault("other_para_duplicated", frozenset({"neighbours"}), REPLACE_WORD, fault_other_para_duplicated),
    PlantedFault("other_para_loses_bold", frozenset({"neighbours"}), SET_TABLE_CELL, fault_other_para_loses_bold),
    PlantedFault("header_text_changes", frozenset({"neighbours"}), REPLACE_WORD, fault_header_text_changes),
    PlantedFault("comment_lost", frozenset({"neighbours"}), REPLACE_WORD, fault_comment_lost),
    PlantedFault("footnote_text_changes", frozenset({"neighbours"}), REPLACE_WORD, fault_footnote_text_changes),
    PlantedFault(
        "table_column_width_changes", frozenset({"neighbours"}), REPLACE_WORD, fault_table_column_width_changes
    ),
    PlantedFault("page_margin_changes", frozenset({"neighbours"}), REPLACE_WORD, fault_page_margin_changes),
    PlantedFault(
        "saved_file_only",
        frozenset({"save"}),
        REPLACE_WORD,
        fault_paragraph_changed_only_in_saved_file,
        on_save_only=True,
        restore=_restore_saved_only_paragraph,
    ),
    PlantedFault("undo_cleared", frozenset({"undo"}), REPLACE_WORD, fault_undo_cleared),
    PlantedFault("two_undo_steps", frozenset({"undo"}), REPLACE_WORD, fault_two_undo_steps),
    PlantedFault("refused_changed_doc", frozenset({"refused"}), REFUSED_CALL, fault_refused_changed_document),
)

# One planted fault per expanded Writer snapshot property group; each must be caught by ``neighbours``.
SNAPSHOT_PROPERTY_FAULTS: tuple[PlantedFault[WriterSnap, Allowed], ...] = (
    PlantedFault(
        "page_style_sharing",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_page_style_sharing,
        expected_paths=("header.props.Standard.FirstIsShared", "header.props.Standard.HeaderBodyDistance"),
    ),
    PlantedFault(
        "table_margin_and_keep",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_table_margin_and_keep,
        expected_paths=(".TopMargin", ".KeepTogether"),
    ),
    PlantedFault(
        "table_row_height_and_split",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_table_row_height_and_split,
        expected_paths=(".row_props[0].Height", ".row_props[0].IsAutoHeight", ".row_props[0].IsSplitAllowed"),
    ),
    PlantedFault(
        "shape_rotation_and_fill",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_shape_rotation_and_fill,
        expected_paths=("shapes[", ".RotateAngle", ".FillColor"),
    ),
    PlantedFault(
        "chart_title_and_data",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_chart_title_and_data,
        expected_paths=("embedded[", ".titles.main", ".values"),
    ),
    PlantedFault(
        "picture_crop_and_alt",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_picture_crop_and_alt,
        expected_paths=("graphics[", ".GraphicCrop", ".Description"),
    ),
    PlantedFault(
        "frame_protection_and_bg",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_frame_protection_and_bg,
        expected_paths=("frames[", ".PositionProtected", ".BackColor"),
    ),
    PlantedFault(
        "section_indent_and_condition",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_section_indent_and_condition,
        expected_paths=("sections[0].SectionLeftMargin", "sections[0].Condition"),
    ),
    PlantedFault(
        "note_settings_prefix",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_note_settings_prefix,
        expected_paths=("note_settings.footnote.Prefix",),
    ),
    PlantedFault(
        "comment_resolved_and_parent",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_comment_resolved_and_parent,
        expected_paths=("comments[", "Parent two", "True"),
    ),
    PlantedFault(
        "unused_style_definition",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_unused_style_definition,
        expected_paths=("styles.ParagraphStyles.UnusedStyle.CharHeight",),
    ),
    PlantedFault(
        "document_properties",
        frozenset({"neighbours"}),
        REPLACE_WORD,
        fault_document_properties,
        expected_paths=("document.Title", "document.custom.ClientCode"),
    ),
)
