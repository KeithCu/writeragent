# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build and inspect live Writer documents in UNO tests.

Every function except ``bookmark_service`` (and the ``reloaded_as`` / ``reloaded_as_docx``
context managers, which take ``(ctx, doc, ...)`` and yield a reloaded document) takes a real Writer document
(``@with_native_doc("writer")``). The document pool, tool contexts and fakes live in
``tests/testing_utils.py``.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import uno
from com.sun.star.awt import Size
from com.sun.star.beans import NamedValue
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.doc.document_helpers import DocumentService
from plugin.doc.text_helpers import iter_annotations, iter_elements, normalize_linebreaks
from plugin.framework.config import get_config, save
from plugin.framework.uno_context import create_property_value, enum_has_more, execute_dispatch, uno_any
from plugin.tests.testing_utils import TestingFactory
from plugin.writer import review_authors
from plugin.writer.specialized.bookmarks import BookmarkService

# com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_PARAGRAPH_BREAK = 0
_PARAGRAPH = "com.sun.star.text.Paragraph"
_TEXT_TABLE = "com.sun.star.text.TextTable"


def bookmark_service() -> BookmarkService:
    """A ``BookmarkService`` backed by a real ``DocumentService``, as the registry builds it."""
    return BookmarkService(SimpleNamespace(document=DocumentService()))


def clear_bookmarks(doc: Any) -> None:
    """Remove every bookmark on *doc*."""
    bms = doc.getBookmarks()
    for name in list(bms.getElementNames()):
        bms.getByName(name).dispose()


def bookmark_offset(doc: Any, name: str = "BM") -> int:
    """Return how many characters lie before bookmark *name*."""
    text = doc.getText()
    bm_anchor = doc.getBookmarks().getByName(name).getAnchor()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoRange(bm_anchor.getStart(), True)
    return len(cur.getString())


def add_range_bookmark(doc: Any, target_text: Any, start: Any, end: Any, name: str) -> None:
    """Insert a range bookmark named *name* covering *start* through *end*."""
    cur = target_text.createTextCursorByRange(start)
    cur.gotoRange(end, True)
    mark = doc.createInstance("com.sun.star.text.Bookmark")
    mark.setName(name)
    target_text.insertTextContent(cur, mark, True)


def add_comment(doc: Any, at: Any, author: str, content: str) -> None:
    """Insert a comment by *author*: a range comment over a non-empty *at*, a point comment at a collapsed one."""
    comment = doc.createInstance("com.sun.star.text.textfield.Annotation")
    comment.setPropertyValue("Author", author)
    comment.setPropertyValue("Content", content)
    at.getText().insertTextContent(at, comment, True)


def comment_paragraph(doc: Any, author: str) -> str:
    """Paragraph text containing the comment authored by *author*."""
    for ann in iter_annotations(doc):
        if str(ann.getPropertyValue("Author")) == author:
            anchor = ann.getAnchor()
            cur = anchor.getText().createTextCursorByRange(anchor.getStart())
            cur.gotoStartOfParagraph(False)
            cur.gotoEndOfParagraph(True)
            return str(cur.getString())
    raise AssertionError(f"comment by {author!r} not found")


def reset_body(doc: Any, ctx: Any, *paragraphs: str) -> None:
    """Stop recording, replace the body with *paragraphs*, then accept the redlines still listed."""
    text = doc.getText()
    doc.setPropertyValue("RecordChanges", False)
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    cursor.setString("")
    cursor.gotoStart(False)
    for i, paragraph in enumerate(paragraphs):
        if i:
            text.insertControlCharacter(cursor, _PARAGRAPH_BREAK, False)
        text.insertString(cursor, paragraph, False)
    if doc.getRedlines().getCount():
        accept_all_changes(doc, ctx)


def seed_styled_body(doc: Any, paragraphs: Sequence[tuple[str, str]]) -> None:
    """Stop recording, drop body tables, and make the body one paragraph per ``(ParaStyleName, text)``.

    One ``setString`` writes every paragraph, because Writer splits the string into paragraphs
    at each ``\\r`` (``DocInsertStringSplitCR`` in sw/source/core/unocore/unocrsrhelper.cxx,
    reached from ``SwXText::setString`` in sw/source/core/unocore/unotext.cxx). A matrix that
    re-seeds per case then makes one bridge call instead of one insert per paragraph and break.
    """
    doc.setPropertyValue("RecordChanges", False)
    tables = doc.getTextTables()
    while tables.getCount() > 0:
        tables.getByIndex(0).dispose()
    text = doc.getText()
    text.setString("\r".join(body for _style, body in paragraphs))
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    for idx, (style, _body) in enumerate(paragraphs):
        if idx:
            cursor.gotoNextParagraph(False)
        cursor.setPropertyValue("ParaStyleName", style)


def seed_three_paras(doc: Any, *, third_style: str | None = None) -> None:
    """Seed three paragraphs (``Keep before``, ``Replace me``, ``Keep after``) with RecordChanges off."""
    text = doc.getText()
    doc.setPropertyValue("RecordChanges", False)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep before", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Replace me", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", third_style or "Standard")
    text.insertString(cur, "Keep after", False)


def set_body_text(doc: Any, text_value: str) -> None:
    """Replace the whole Writer body with *text_value* (``\n`` starts a new paragraph)."""
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.gotoStart(False)
    text.insertString(cur, text_value, False)


def find_first(doc: Any, needle: str) -> Any:
    """Return the first range matching *needle* (plain search), or ``None``."""
    sd = doc.createSearchDescriptor()
    sd.setSearchString(needle)
    return doc.findFirst(sd)


def body_elements(text: Any) -> list[Any]:
    """Return every top-level paragraph and table directly inside *text*."""
    return list(iter_elements(text.createEnumeration()))


def body_paragraphs(text: Any) -> list[Any]:
    """Return the paragraphs directly inside *text* (body, header or cell), skipping tables."""
    return [el for el in body_elements(text) if el.supportsService(_PARAGRAPH)]


def body_texts(text: Any) -> list[str]:
    """Return the string of each paragraph directly inside *text*, skipping tables."""
    return [para.getString() for para in body_paragraphs(text)]


def body_shape(text: Any) -> list[tuple[str, str]]:
    """Return ``(ParaStyleName, text)`` per paragraph and ``("TABLE", "")`` per table in *text*."""
    out: list[tuple[str, str]] = []
    for el in iter_elements(text.createEnumeration()):
        if el.supportsService(_TEXT_TABLE):
            out.append(("TABLE", ""))
        else:
            out.append((str(el.getPropertyValue("ParaStyleName")), el.getString()))
    return out


def body_structure(text_obj: Any) -> list[str]:
    """``"TextTable"`` per table and ``"Paragraph:<text>"`` per paragraph of *text_obj*."""
    return ["TextTable" if style == "TABLE" else "Paragraph:" + text for style, text in body_shape(text_obj)]


def select_phrase(text_obj: Any, para: Any, phrase: str) -> Any:
    """Return a cursor covering the first occurrence of *phrase* in *para*."""
    start = para.getString().index(phrase)
    cur = text_obj.createTextCursorByRange(para.getStart())
    cur.goRight(start, False)
    cur.goRight(len(phrase), True)
    return cur


def insert_picture(
    doc: Any,
    at: Any,
    url: str,
    *,
    width: int = 1200,
    height: int = 1200,
    anchor: Any = AT_PARAGRAPH,
    name: str | None = None,
    title: str | None = None,
) -> Any:
    """Insert a ``TextGraphicObject`` at *at* pointing to *url* (embedded or missing file) and return it."""
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("GraphicURL", url)
    pic.setPropertyValue("AnchorType", anchor)
    pic.setSize(Size(width, height))
    at.getText().insertTextContent(at, pic, False)
    if name:
        pic.setName(name)
    if title is not None:
        pic.setPropertyValue("Title", title)
    return pic


def insert_text_frame(
    doc: Any,
    at: Any,
    *,
    width: int = 3000,
    height: int = 1000,
    anchor: Any = AT_PARAGRAPH,
    text: str = "",
    name: str | None = None,
    title: str | None = None,
    surround: Any = None,
) -> Any:
    """Insert a ``TextFrame`` at *at* and return it."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", anchor)
    frame.setSize(Size(width, height))
    if surround is not None:
        frame.setPropertyValue("Surround", surround)
    at.getText().insertTextContent(at, frame, False)
    if name:
        frame.setName(name)
    if title is not None:
        frame.setPropertyValue("Title", title)
    if text:
        frame.getText().setString(text)
    return frame


def insert_footnote(doc: Any, at: Any, text: str) -> Any:
    """Insert a footnote at *at* with body string *text* and return it."""
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    at.getText().insertTextContent(at, footnote, False)
    if text:
        footnote.getText().setString(text)
    return footnote


def insert_page_number_field(doc: Any, at: Any) -> Any:
    """Insert a ``PageNumber`` text field at *at* and return it."""
    page_num = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    at.getText().insertTextContent(at, page_num, False)
    return page_num


def set_text_columns(obj: Any, count: int, gap: int = 500) -> None:
    """Configure *count* columns with *gap* (1/100 mm) between them on a section or page style."""
    cols = obj.getPropertyValue("TextColumns")
    cols.setColumnCount(count)
    seq = list(cols.getColumns())
    for idx in range(count - 1):
        seq[idx].RightMargin = gap // 2
        seq[idx + 1].LeftMargin = gap // 2
    cols.setColumns(tuple(seq))
    obj.setPropertyValue("TextColumns", cols)


def insert_section(
    doc: Any,
    name: str,
    first: Any,
    last: Any | None = None,
    *,
    columns: int = 1,
    column_gap: int = 500,
) -> Any:
    """Wrap *first*..*last* in a named ``TextSection`` (with *columns* when > 1) and return it."""
    text = first.getText()
    cur = text.createTextCursorByRange(first.getStart())
    cur.gotoRange((last or first).getEnd(), True)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName(name)
    text.insertTextContent(cur, section, True)
    if columns > 1:
        set_text_columns(section, columns, gap=column_gap)
    return section


def insert_toc(doc: Any, at: Any, *, title: str = "Contents") -> Any:
    """Insert a ``ContentIndex`` (table of contents) at *at* and return it."""
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.setPropertyValue("Title", title)
    toc.setPropertyValue("CreateFromOutline", True)
    at.getText().insertTextContent(at, toc, False)
    return toc


def insert_watermark_shape(
    doc: Any,
    at: Any,
    text: str,
    *,
    name: str = "PowerPlusWaterMarkObject1",
) -> Any:
    """Insert a behind-text watermark ``CustomShape`` anchored at *at* (header text) and return it."""
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(12000, 3000))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shape.setPropertyValue("TextWrap", uno.Enum("com.sun.star.text.WrapTextMode", "THROUGH"))
    shape.setPropertyValue("Opaque", False)
    shape.setPropertyValue("FillColor", 0xC0C0C0)
    shape.setPropertyValue("FillTransparence", 50)
    shape.setPropertyValue("LineStyle", uno.Enum("com.sun.star.drawing.LineStyle", "NONE"))
    shape.setPropertyValue("RotateAngle", 4500)
    at.getText().insertTextContent(at, shape, False)
    shape.setName(name)
    shape.setString(text)
    return shape


# Paragraph and run properties reset when wiping or advancing past direct formatting.
RESET_PARA_PROPS: tuple[str, ...] = (
    "ParaAdjust",
    "ParaBottomMargin",
    "ParaTopMargin",
    "ParaLeftMargin",
    "ParaRightMargin",
    "CharWeight",
    "CharHeight",
    "CharColor",
    "CharColorTheme",
    "HyperLinkURL",
    "BreakType",
    "PageDescName",
    "PageNumberOffset",
)


def wipe_writer_doc(doc: Any) -> None:
    """Clear comments, notes, bookmarks, indexes, sections, objects, draw shapes, headers/footers, body text, and direct overrides from *doc*."""
    doc.setPropertyValue("RecordChanges", False)
    annotations: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        if fld.supportsService("com.sun.star.text.textfield.Annotation"):
            annotations.append(fld)
    for fld in annotations:
        fld.getAnchor().getText().removeTextContent(fld)

    for notes in (doc.getFootnotes(), doc.getEndnotes()):
        while notes.getCount() > 0:
            notes.getByIndex(0).dispose()

    clear_bookmarks(doc)

    indexes = doc.getDocumentIndexes()
    while indexes.getCount() > 0:
        indexes.getByIndex(0).dispose()

    sections = doc.getTextSections()
    while sections.getCount() > 0:
        sections.getByIndex(0).dispose()

    for collection in (
        doc.getGraphicObjects(),
        doc.getTextFrames(),
        doc.getEmbeddedObjects(),
        doc.getTextTables(),
    ):
        while collection.getCount() > 0:
            collection.getByIndex(0).dispose()

    page = doc.getDrawPage()
    while page.getCount() > 0:
        page.getByIndex(0).dispose()

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    for idx in range(page_styles.getCount()):
        style = page_styles.getByIndex(idx)
        sname = style.getName()
        if sname != "Standard" and not style.isInUse():
            continue
        for flag, region_props in (
            ("HeaderIsOn", ("HeaderText", "HeaderTextFirst", "HeaderTextLeft")),
            ("FooterIsOn", ("FooterText", "FooterTextFirst", "FooterTextLeft")),
        ):
            if style.getPropertyValue(flag) is True:
                for prop in region_props:
                    region = style.getPropertyValue(prop)
                    if region is not None:
                        reg_cur = region.createTextCursor()
                        reg_cur.gotoStart(False)
                        reg_cur.gotoEnd(True)
                        reg_cur.setString("")
                style.setPropertyValue(flag, False)
        if style.getPropertyValue("FirstIsShared") is not True:
            style.setPropertyValue("FirstIsShared", True)

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.setPropertyValue("ParaStyleName", "Standard")
    cur.setPropertyValue("NumberingStyleName", "")
    for prop in RESET_PARA_PROPS:
        cur.setPropertyToDefault(prop)
    # LibreOffice's lcl_RstAttr (sw/source/core/doc/docfmt.cxx:153-164, 214-220) preserves RES_BREAK
    # and RES_PAGEDESC during setPropertyToDefault, so clear them explicitly.
    cur.setPropertyValue("BreakType", uno.Enum("com.sun.star.style.BreakType", "NONE"))
    cur.setPropertyValue("PageDescName", "")

    heading1 = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    for prop in ("CharColor", "CharColorTheme"):
        heading1.setPropertyToDefault(prop)


def insert_named_table(
    doc: Any, name: str, rows: int, cols: int, cells: dict[str, str] | None = None, *, at: Any = None
) -> Any:
    """Insert a text table at *at* (the body or a cell; defaults to the end of the body) and return it. *cells* maps cell name to text."""
    host = doc.getText() if at is None else at.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(rows, cols)
    host.insertTextContent(host.getEnd() if at is None else at, table, False)
    table.setName(name)
    for cell_name, value in (cells or {}).items():
        table.getCellByName(cell_name).setString(value)
    return table


def portion_types(para: Any) -> list[tuple[str, str]]:
    """Return ``(TextPortionType, getString)`` pairs for *para*."""
    return [(str(p.TextPortionType), str(p.getString())) for p in iter_elements(para.createEnumeration())]


def merged_portions(para: Any) -> list[tuple[str, str]]:
    """Return ``portion_types(para)`` with adjacent ``Text`` runs merged."""
    merged: list[tuple[str, str]] = []
    for pt, s in portion_types(para):
        if pt == "Text" and merged and merged[-1][0] == "Text":
            merged[-1] = ("Text", merged[-1][1] + s)
        else:
            merged.append((pt, s))
    return merged


def insert_form_field(doc: Any, at: Any, kind: str, *, checked: bool = False) -> Any:
    """Insert a legacy ``"formtext"`` (holding ``"Goods"``), ``"checkbox"``, or ``"dropdown"`` (``("Yes", "No")``, index 0) fieldmark at *at*."""
    host = at.getText()
    if kind == "formtext":
        mark = doc.createInstance("com.sun.star.text.Fieldmark")
        host.insertTextContent(at, mark, False)
        mark.setFieldType("vnd.oasis.opendocument.field.FORMTEXT")
        inner = host.createTextCursorByRange(mark.getAnchor().getEnd())
        inner.goLeft(1, False)
        host.insertString(inner, "Goods", False)
        return mark
    if kind == "checkbox":
        mark = doc.createInstance("com.sun.star.text.FormFieldmark")
        host.insertTextContent(at, mark, False)
        mark.setFieldType("vnd.oasis.opendocument.field.FORMCHECKBOX")
        if checked:
            mark.setPropertyValue("Checked", True)
        return mark
    if kind == "dropdown":
        mark = doc.createInstance("com.sun.star.text.FormFieldmark")
        host.insertTextContent(at, mark, False)
        mark.setFieldType("vnd.oasis.opendocument.field.FORMDROPDOWN")
        params = mark.getParameters()
        uno.invoke(params, "insertByName", ("Dropdown_ListEntry", uno_any("[]string", ("Yes", "No"))))
        uno.invoke(params, "insertByName", ("Dropdown_Selected", uno_any("long", 0)))
        return mark
    raise ValueError(f"unknown form field kind: {kind!r}")


def build_chain_deletion_doc(doc: Any, text: Any) -> None:
    """Fill *text* with ``Keep GONE Line 1`` / ``Line OLD 2 match More`` and track-delete ``GONE `` and ``OLD ``.

    *text* is the body or a cell. The visible text is ``Keep Line 1`` / ``Line 2 match More``, so a
    needle spanning both paragraphs (``Line 1`` then ``Line 2 match``) only matches if search skips struck text.
    """
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Keep GONE Line 1", False)
    text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
    text.insertString(cur, "Line OLD 2 match More", False)
    paras = body_paragraphs(text)
    doc.setPropertyValue("RecordChanges", True)
    try:
        for para, keep, gone in ((paras[0], "Keep ", "GONE "), (paras[1], "Line ", "OLD ")):
            cursor = text.createTextCursorByRange(para.getStart())
            cursor.goRight(len(keep), False)
            cursor.goRight(len(gone), True)
            cursor.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@contextlib.contextmanager
def review_mode(mode: str) -> Iterator[None]:
    """Set ``doc.agent_edit_review_mode`` to *mode* for the block, then restore the prior value."""
    prior = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": mode})
    try:
        yield
    finally:
        save({"doc.agent_edit_review_mode": prior})


def accept_all_changes(doc: Any, ctx: Any) -> None:
    """Accept every tracked change through the command the user runs."""
    assert not doc.isReadonly(), "accept_all_changes is a no-op on a read-only document"
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")


def reject_all_changes(doc: Any, ctx: Any) -> None:
    """Reject every tracked change through the command the user runs."""
    assert not doc.isReadonly(), "reject_all_changes is a no-op on a read-only document"
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")


class reloaded_as:
    """Store *doc* with *filter_name* into a temp *suffix* file, reload hidden, and close and unlink on exit."""

    def __init__(self, ctx: Any, doc: Any, suffix: str, filter_name: str) -> None:
        self._ctx = ctx
        self._doc = doc
        self._suffix = suffix
        self._filter_name = filter_name
        self._path: str | None = None
        self._reloaded: Any = None

    @property
    def path(self) -> str:
        """Temp file path written by ``storeToURL`` while inside the ``with`` block."""
        assert self._path is not None
        return self._path

    def __enter__(self) -> Any:
        fd, path = tempfile.mkstemp(suffix=self._suffix)
        os.close(fd)
        self._path = path
        try:
            url = uno.systemPathToFileUrl(path)
            self._doc.storeToURL(url, (create_property_value("FilterName", self._filter_name),))
            desktop = self._ctx.getServiceManager().createInstanceWithContext(
                "com.sun.star.frame.Desktop", self._ctx
            )
            self._reloaded = desktop.loadComponentFromURL(
                url, "_blank", 0, (create_property_value("Hidden", True),)
            )
        except Exception:
            if os.path.exists(path):
                os.unlink(path)
            self._path = None
            raise
        return self._reloaded

    def __exit__(self, *_exc: object) -> None:
        if self._reloaded is not None:
            TestingFactory.close_doc(self._reloaded)
            self._reloaded = None
        if self._path is not None and os.path.exists(self._path):
            os.unlink(self._path)
            self._path = None
        return None


def reloaded_as_docx(ctx: Any, doc: Any) -> reloaded_as:
    """Store *doc* as ``.docx``, reload it hidden, and close and unlink on exit."""
    return reloaded_as(ctx, doc, ".docx", "MS Word 2007 XML")


def list_redlines(doc: Any) -> list[dict[str, str]]:
    """Return ``type``, ``RedlineComment`` and ``RedlineAuthor`` per redline, in redline-table order.

    Tests talk to LibreOffice over a URP pipe, which runs each release of a remote object
    on its own thread (``Bridge::makeReleaseCall``, binaryurp/source/bridge.cxx). The
    ``SwXRedline`` destructor takes no SolarMutex while it unregisters from the standard
    page style's notifier (``SwXRedline::~SwXRedline``, sw/source/core/unocore/unoredline.cxx),
    and the next ``getByIndex`` broadcasts on that same notifier (``SwXRedlines::GetObject``,
    sw/source/core/unocore/unoredlines.cxx). Dropping one redline and fetching the next at
    once can therefore corrupt soffice's heap and crash it. So every redline is fetched
    exactly once and all stay referenced until the last one has been read. ``getByIndex``
    is used because it takes the SolarMutex, which ``SwXRedlineEnumeration::nextElement``
    does not.
    """
    redlines = doc.getRedlines()
    held = [redlines.getByIndex(i) for i in range(redlines.getCount())]
    return [
        {
            "type": str(redline.getPropertyValue("RedlineType")),
            "RedlineComment": str(redline.getPropertyValue("RedlineComment")),
            "RedlineAuthor": str(redline.getPropertyValue("RedlineAuthor")),
        }
        for redline in held
    ]


def list_redline_types(doc: Any) -> list[str]:
    """Return the ``RedlineType`` of each redline, in enumeration order."""
    return [redline["type"] for redline in list_redlines(doc)]


def list_redline_texts(doc: Any) -> list[tuple[str, str]]:
    """Return ``(RedlineType, text)`` per redline, in redline-table order.

    Holds every redline until the scan finishes, for the same URP release reason as ``list_redlines``.
    """
    redlines = doc.getRedlines()
    held = [redlines.getByIndex(i) for i in range(redlines.getCount())]
    out: list[tuple[str, str]] = []
    for redline in held:
        kind = str(redline.getPropertyValue("RedlineType"))
        start = redline.getPropertyValue("RedlineStart")
        end = redline.getPropertyValue("RedlineEnd")
        cur = start.getText().createTextCursorByRange(start)
        cur.gotoRange(end, True)
        out.append((kind, str(cur.getString())))
    return out


@contextlib.contextmanager
def profile_name(ctx: Any, given: str, sn: str) -> Iterator[None]:
    """Set LibreOffice's UserProfile given/surname via configuration, restoring prior values on exit.

    Writes directly to ``/org.openoffice.UserProfile/Data`` without touching ``review_authors._state``,
    so tests exercise ``recording_author``'s profile lookup outside any review session.
    """
    provider = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.configuration.ConfigurationProvider", ctx
    )
    node = NamedValue(Name="nodepath", Value="/org.openoffice.UserProfile/Data")
    access = provider.createInstanceWithArguments(
        "com.sun.star.configuration.ConfigurationUpdateAccess", (node,)
    )
    prior = (
        str(access.getPropertyValue("givenname")),
        str(access.getPropertyValue("sn")),
        str(access.getPropertyValue("fathersname")),
    )
    access.setPropertyValue("givenname", given)
    access.setPropertyValue("sn", sn)
    access.setPropertyValue("fathersname", "")
    access.commitChanges()
    try:
        yield
    finally:
        access.setPropertyValue("givenname", prior[0])
        access.setPropertyValue("sn", prior[1])
        access.setPropertyValue("fathersname", prior[2])
        access.commitChanges()


@contextlib.contextmanager
def recording_as(doc: Any, ctx: Any, author: str = "Alice") -> Iterator[None]:
    """Record changes as *author* (another reviewer) for the duration of the block."""
    prior = review_authors.begin(ctx)
    try:
        assert review_authors.set_office_author(ctx, author) is True
        doc.setPropertyValue("RecordChanges", True)
        yield
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prior)


def strike_substring(
    doc: Any, xtext: Any, needle: str, *, ctx: Any = None, author: str | None = None
) -> None:
    """Strike the first occurrence of *needle* in *xtext* as a tracked deletion.

    Normalizes linebreaks so the offset counts one per paragraph break, as ``goRight`` does.
    """
    cur = xtext.createTextCursor()
    cur.gotoStart(False)
    idx = normalize_linebreaks(xtext.getString()).index(needle)
    cur.goRight(idx, False)
    cur.goRight(len(needle), True)
    if author is not None:
        assert ctx is not None
        with recording_as(doc, ctx, author):
            cur.setString("")
        return
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)


_SLANT_NONE = uno.Enum("com.sun.star.awt.FontSlant", "NONE")


def tagged_runs(doc: Any, idx: int = 0) -> list[tuple[str, str]]:
    """Return ``(text, tags)`` for each formatted or linked portion in paragraph *idx*."""
    para = body_paragraphs(doc.getText())[idx]
    out: list[tuple[str, str]] = []
    enum = para.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if portion.getPropertyValue("TextPortionType") != "Text":
            continue
        text = portion.getString()
        if not text:
            continue
        tags: list[str] = []
        if portion.getPropertyValue("CharWeight") > 100:
            tags.append("B")
        if portion.getPropertyValue("CharPosture") != _SLANT_NONE:
            tags.append("I")
        if portion.getPropertyValue("HyperLinkURL"):
            tags.append("L")
        if tags:
            out.append((text, "".join(tags)))
    return out


def streaming_redlines_probe(
    redline_type: str = "Format",
) -> tuple[Any, list[bool], list[bool]]:
    """Build a fake redlines collection that records whether item 1 was released before item 2 is read."""
    released: list[bool] = []
    seen_released_during_scan: list[bool] = []

    class _TrackedRL:
        def __del__(self) -> None:
            released.append(True)

        def getPropertyValue(self, name: str) -> Any:
            return redline_type if name == "RedlineType" else None

    class _CheckingRL:
        def getPropertyValue(self, name: str) -> Any:
            if name == "RedlineType":
                seen_released_during_scan.append(bool(released))
                return redline_type
            return None

    class _Enum:
        def __init__(self) -> None:
            self._step = 0

        def hasMoreElements(self) -> bool:
            return self._step < 2

        def nextElement(self) -> Any:
            self._step += 1
            return _TrackedRL() if self._step == 1 else _CheckingRL()

    class _Redlines:
        def getCount(self) -> int:
            return 2

        def createEnumeration(self) -> _Enum:
            return _Enum()

    return _Redlines(), released, seen_released_during_scan


def numbering_style_name(value: Any) -> str:
    """No list style is either None or "" depending on the property source."""
    if value is None:
        return ""
    return str(value).strip()


def seed_direct_margins(doc: Any) -> tuple[Any, int, int, tuple[int, int], Any, str]:
    """Seed 'old' with direct margins, line spacing, borders, and numbering."""
    doc.getText().setString("old")
    cursor = doc.getText().createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEndOfParagraph(True)

    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    style_name = cursor.getPropertyValue("ParaStyleName")
    style = para_styles.getByName(style_name)
    style_top = style.getPropertyValue("ParaTopMargin")
    style_left = style.getPropertyValue("ParaLeftMargin")

    cursor.setPropertyValue("ParaTopMargin", 777)
    cursor.setPropertyValue("ParaLeftMargin", 888)

    line_spacing = uno.createUnoStruct("com.sun.star.style.LineSpacing")
    line_spacing.Mode = 0
    line_spacing.Height = 150
    cursor.setPropertyValue("ParaLineSpacing", line_spacing)

    border = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    border.OuterLineWidth = 40
    border.Color = 0xFF0000
    for prop in ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder"):
        cursor.setPropertyValue(prop, border)

    cursor.setPropertyValue("NumberingStyleName", "Numbering 123")

    readback_top = int(cursor.getPropertyValue("ParaTopMargin"))
    readback_left = int(cursor.getPropertyValue("ParaLeftMargin"))
    readback_ls = cursor.getPropertyValue("ParaLineSpacing")
    readback_spacing = (int(readback_ls.Mode), int(readback_ls.Height))
    readback_border = cursor.getPropertyValue("LeftBorder")
    readback_num = numbering_style_name(cursor.getPropertyValue("NumberingStyleName"))

    style_ls = style.getPropertyValue("ParaLineSpacing")
    style_spacing = (int(style_ls.Mode), int(style_ls.Height))
    style_border = style.getPropertyValue("LeftBorder")

    assert readback_top != style_top
    assert readback_left != style_left
    assert readback_spacing != style_spacing
    assert (int(readback_border.OuterLineWidth), int(readback_border.Color)) != (
        int(style_border.OuterLineWidth),
        int(style_border.Color),
    )
    assert readback_num == "Numbering 123"

    return para_styles, readback_top, readback_left, readback_spacing, readback_border, readback_num


def word_run(text: str, rpr: str = "") -> str:
    """Build a WordprocessingML text run preserving whitespace."""
    props = "<w:rPr>%s</w:rPr>" % rpr if rpr else ""
    return '<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (props, text)


def word_field(code: str, result: str, rpr: str = "") -> str:
    """Build a WordprocessingML complex field with cached *result*."""
    props = "<w:rPr>%s</w:rPr>" % rpr if rpr else ""
    return (
        '<w:r>%s<w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r>%s<w:instrText xml:space="preserve"> %s </w:instrText></w:r>'
        '<w:r>%s<w:fldChar w:fldCharType="separate"/></w:r>'
        "%s"
        '<w:r>%s<w:fldChar w:fldCharType="end"/></w:r>'
    ) % (props, props, code, props, word_run(result, rpr), props)


def write_word_grid_docx(path: str, tables: Sequence[list[list[str]]]) -> None:
    """Write a .docx with one or more tables whose cells are plain text or raw run/field XML.

    A leading paragraph keeps LibreOffice from recalculating Word TableFormula
    fields on import, so a cached total such as ``$1,510.50`` is still visible
    before the row delete. Neighbouring tables are joined with ``<w:p/>`` so
    they stay separate.
    """
    parts: list[str] = []
    for rows in tables:
        n_cols = len(rows[0])
        tbl = "<w:tbl><w:tblPr/><w:tblGrid>%s</w:tblGrid>" % ('<w:gridCol w:w="2000"/>' * n_cols)
        for row in rows:
            tbl += "<w:tr>%s</w:tr>" % "".join(
                '<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/></w:tcPr><w:p>%s</w:p></w:tc>'
                % (cell if cell.startswith("<") else word_run(cell))
                for cell in row
            )
        parts.append(tbl + "</w:tbl>")
    body = "<w:p>%s</w:p>%s" % (word_run("Contract"), "<w:p/>".join(parts))
    ct = "http://schemas.openxmlformats.org/package/2006/"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="%scontent-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>" % ct,
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0"?><Relationships xmlns="%srelationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>" % ct,
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>%s</w:body></w:document>'
            % body,
        )


def load_word_docx(ctx: Any, *tables: list[list[str]]) -> Any:
    """Write a temporary Word .docx with *tables*, load it hidden, and unlink the file."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    try:
        write_word_grid_docx(path, tables)
        return desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(path),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
    finally:
        if os.path.exists(path):
            os.unlink(path)


_ITALIC = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")
# com.sun.star.awt.FontUnderline.SINGLE and com.sun.star.style.CaseMap.SMALLCAPS;
# raw ints keep this module importable under pytest without full UNO stubs.
_UNDERLINE_SINGLE = 1
_SMALLCAPS = 4

OWN_LOOK: dict[str, Any] = {
    "CharFontName": "DejaVu Sans",
    "CharHeight": 15.0,
    "CharColor": 0xFF0000,
    "CharHighlight": 0xFFFF00,
    "CharCaseMap": _SMALLCAPS,
    "CharUnderline": _UNDERLINE_SINGLE,
    "CharPosture": _ITALIC,
}


def apply_own_look(rng: Any) -> None:
    """Apply ``OWN_LOOK`` direct character formatting to *rng*."""
    for name, value in OWN_LOOK.items():
        rng.setPropertyValue(name, value)


def word_look(doc: Any, word: str) -> dict[str, Any]:
    """Read ``OWN_LOOK`` properties plus ``CharWeight`` on the first match of *word*."""
    rng = find_first(doc, word)
    assert rng is not None, word
    return {name: rng.getPropertyValue(name) for name in (*OWN_LOOK, "CharWeight")}


def assert_kept_look(look: dict[str, Any], *, bold: bool, label: str) -> None:
    """Assert that *look* kept every property in ``OWN_LOOK`` and has the expected weight."""
    assert look["CharFontName"] == "DejaVu Sans", f"{label}: {look}"
    assert float(look["CharHeight"]) == 15.0, f"{label}: {look}"
    assert int(look["CharColor"]) == 0xFF0000, f"{label}: {look}"
    assert int(look["CharHighlight"]) == 0xFFFF00, f"{label}: {look}"
    assert int(look["CharCaseMap"]) == _SMALLCAPS, f"{label}: {look}"
    assert int(look["CharUnderline"]) == _UNDERLINE_SINGLE, f"{label}: {look}"
    assert look["CharPosture"] == _ITALIC, f"{label}: {look}"
    if bold:
        assert float(look["CharWeight"]) >= 150.0, f"{label}: {look}"
    else:
        assert float(look["CharWeight"]) == 100.0, f"{label}: {look}"
