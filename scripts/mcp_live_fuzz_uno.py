#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO helper for ``mcp_live_fuzz`` and ``mcp_typing_check``: create documents, dump them, undo, ping.

Runs under LibreOffice's own Python. The host fuzzer talks to this process
with one JSON object per line on stdin and stdout. MCP agents never use this
pipe; they talk HTTP. The user types with xdotool.
"""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException


def _prop(name: str, value: Any) -> PropertyValue:
    item = PropertyValue()
    item.Name = name
    item.Value = value
    return item


def _connect(accept: str) -> Any:
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
    url = "uno:%sStarOffice.ComponentContext" % accept
    last: BaseException | None = None
    for delay in (0.4, 0.6, 1.0, 1.5, 2.0, 3.0, 4.0):
        try:
            return resolver.resolve(url)
        except NoConnectException as exc:
            last = exc
            time.sleep(delay)
    raise RuntimeError("could not connect to LibreOffice: %s" % last)


def _desktop(ctx: Any) -> Any:
    return ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)


def _walk(enum: Any) -> list[Any]:
    items: list[Any] = []
    # Same sal_Bool check as plugin.framework.uno_context.enum_has_more: this
    # helper runs under LibreOffice's Python, where plugin is not on sys.path.
    while enum.hasMoreElements() is True:
        items.append(enum.nextElement())
    return items


def _col_letter(col: int) -> str:
    """0-based column index to A1 letters (0 -> A, 26 -> AA)."""
    letters = ""
    n = col + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _writer_dump(doc: Any) -> str:
    parts = [str(doc.getText().getString() or "")]
    notes = doc.getFootnotes()
    for idx in range(notes.getCount()):
        parts.append(str(notes.getByIndex(idx).getText().getString() or ""))
    for para in _walk(doc.getText().createEnumeration()):
        if not para.supportsService("com.sun.star.text.Paragraph"):
            continue
        for portion in _walk(para.createEnumeration()):
            if str(getattr(portion, "TextPortionType", "") or "") != "Annotation":
                continue
            field = portion.TextField
            parts.append(str(field.getPropertyValue("Content") or ""))
    return "\n".join(parts)


def _calc_dump(doc: Any) -> str:
    """Dump non-empty cells as ``Sheet1.A3:text``, plus notes and chart names.

    Empty cells are left out so the start/end comparison does not depend on
    how far the used area grew. Addresses are absolute: ``gotoStartOfUsedArea``
    starts at the first used column (``sc/source/ui/unoobj/cursuno.cxx``
    ``gotoStartOfUsedArea``, ``GetDataStart``), not at column A.
    """
    parts: list[str] = []
    sheets = doc.getSheets()
    for sidx in range(sheets.getCount()):
        sheet = sheets.getByIndex(sidx)
        sheet_name = str(sheet.getName())
        parts.append("SHEET:" + sheet_name)
        cursor = sheet.createCursor()
        cursor.gotoStartOfUsedArea(False)
        cursor.gotoEndOfUsedArea(True)
        addr = cursor.getRangeAddress()
        for row in range(addr.StartRow, addr.EndRow + 1):
            for col in range(addr.StartColumn, addr.EndColumn + 1):
                cell = sheet.getCellByPosition(col, row)
                text = str(cell.getString() or "")
                if text:
                    parts.append("%s.%s%d:%s" % (sheet_name, _col_letter(col), row + 1, text))
                annotation = cell.getAnnotation()
                if annotation is not None:
                    note = str(annotation.getString() or "")
                    if note:
                        parts.append("NOTE:" + note)
        # chart_upsert names the chart with addNewByName; that name is the OLE
        # persist name, and the shape's Name property can be empty
        # (sc/source/ui/unoobj/chartuno.cxx addNewByName,
        # svx/source/svdraw/svdoole2.cxx SdrOle2Obj constructor,
        # svx/source/unodraw/unoshape.cxx SDRATTR_OBJECTNAME).
        charts = sheet.getCharts()
        for chart_name in charts.getElementNames():
            parts.append("CHART:" + str(chart_name))
    return "\n".join(parts)


def _dump(doc: Any) -> str:
    if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return _calc_dump(doc)
    return _writer_dump(doc)


def _undo_count(doc: Any) -> int:
    # XUndoManager (offapi/com/sun/star/document/XUndoManager.idl) lists titles;
    # it has no getUndoActionCount.
    titles = doc.getUndoManager().getAllUndoActionTitles() or ()
    return len(titles)


def _bring_to_front(doc: Any) -> None:
    frame = doc.getCurrentController().getFrame()
    frame.getContainerWindow().toFront()
    frame.activate()


def _set_title(doc: Any, title: str) -> None:
    doc.getDocumentProperties().Title = title
    frame = doc.getCurrentController().getFrame()
    frame.setTitle(title)


# What a flat ODF file holds besides the document: times, window state, ids that
# are new in every save, what LibreOffice fills in when it draws a page, and the
# preview picture of a chart (VCLMTF).
_XML_NOISE = re.compile(
    r"<office:(settings|scripts|font-face-decls)>.*?</office:\1>"
    r"|<(meta:creation-date|meta:editing-duration|meta:editing-cycles|meta:generator|dc:date)>[^<]*</\2>"
    r'|<meta:user-defined meta:name="WriterAgent[^>]*>[^<]*</meta:user-defined>'
    r"|(?<=__Annotation__)\d+_\d+|(?<=__RefHeading___Toc)\d+_\d+"
    r"|<office:binary-data>\s*VkNMTVRG[^<]*</office:binary-data>"
    # Writer's table styles, which some exports leave out.
    r"|<table:table-template .*?</table:table-template>"
    r'|<style:style style:name="[^"]*\.\d+" (?:style:display-name="[^"]*" )?style:family="table-cell".*?</style:style>'
    r"|(?<=<text:tab/>)\d+(?=</text:a>)"
    r"|<meta:document-statistic[^>]*>|<office:forms[^>]*/>|<text:soft-page-break/>"
    r'| (?:xml:id|text:use-soft-page-breaks|text:time-value|text:date-value|draw:z-index|draw:notify-on-update-of-ranges|(?:officeooo|loext):(?:paragraph-)?rsid)="[^"]*"',
    re.S,
)
_EMPTY_ELEMENT = re.compile(r"<([\w:-]+)([^<>]*)></\1>")
_FLAT_FILTERS = {
    "com.sun.star.text.TextDocument": "OpenDocument Text Flat XML",
    "com.sun.star.sheet.SpreadsheetDocument": "OpenDocument Spreadsheet Flat XML",
    "com.sun.star.presentation.PresentationDocument": "OpenDocument Presentation Flat XML",
    "com.sun.star.drawing.DrawingDocument": "OpenDocument Drawing Flat XML",
}


def _xml(doc: Any, path: str) -> str:
    """The whole document as flat ODF without the parts that differ in every save."""
    filter_name = next(name for service, name in _FLAT_FILTERS.items() if doc.supportsService(service))
    doc.storeToURL(uno.systemPathToFileUrl(path), (_prop("FilterName", filter_name),))
    with open(path, encoding="utf-8") as handle:
        text = _XML_NOISE.sub("", handle.read())
    text = re.sub(r"<chart:[^>]*>", lambda tag: re.sub(r' svg:\w+="[^"]*"', "", tag[0]), text)
    # A page number is 0 until the page is drawn.
    text = re.sub(r"(<text:page-(?:number|count)[^>]*>)[^<]*", r"\1", text)
    return _EMPTY_ELEMENT.sub(r"<\1\2/>", re.sub(r">\s+<", "><", text))


def _load_charts(doc: Any) -> None:
    """Load every chart. One that nobody has shown yet is saved again as it was read, with fewer details."""
    if doc.supportsService("com.sun.star.text.TextDocument"):
        return
    pages = doc.getDrawPages()
    for page in map(pages.getByIndex, range(pages.getCount())):
        for shape in map(page.getByIndex, range(page.getCount())):
            if shape.supportsService("com.sun.star.drawing.OLE2Shape"):
                shape.getPropertyValue("Model")


def _user_place(doc: Any) -> Any:
    """Where the user types: the second paragraph, cell A3, or the shape USER."""
    if doc.supportsService("com.sun.star.text.TextDocument"):
        return _walk(doc.getText().createEnumeration())[1]
    if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return doc.getSheets().getByIndex(0).getCellByPosition(0, 2)
    page = doc.getDrawPages().getByIndex(0)
    return next(shape for shape in map(page.getByIndex, range(page.getCount())) if shape.getName() == "USER")


def _kind_of(doc: Any) -> str:
    if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return "calc"
    return "writer"


class Helper:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.desktop = _desktop(ctx)
        self.docs: dict[str, Any] = {}
        self.uids: dict[str, str] = {}

    def ping(self) -> dict[str, Any]:
        # Touch the desktop so a frozen office fails this call.
        self.desktop.getCurrentComponent()
        return {"ok": True}

    def create_docs(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        created: list[dict[str, Any]] = []
        for spec in specs:
            kind = spec["kind"]
            factory = "private:factory/swriter" if kind == "writer" else "private:factory/scalc"
            hidden = (_prop("Hidden", False),)
            doc = self.desktop.loadComponentFromURL(factory, "_blank", 0, hidden)
            title = spec["title"]
            _set_title(doc, title)
            user_line = spec.get("user_line") or ""
            if kind == "writer":
                text = doc.getText()
                cursor = text.createTextCursor()
                # Writer splits paragraphs only on \r; \n stays a line break
                # inside the paragraph (sw/source/core/unocore/unocrsrhelper.cxx
                # DocInsertStringSplitCR). The empty paragraph keeps the caret
                # off the anchor's start, where agents insert with
                # position="before" (plugin/writer/apply_document_content.py).
                text.insertString(cursor, user_line + "\r\r" + spec["anchor"] + "\r", False)
            url = ""
            save_path = spec.get("save_path") or ""
            if save_path:
                file_url = uno.systemPathToFileUrl(save_path)
                doc.storeAsURL(file_url, (_prop("FilterName", "writer8" if kind == "writer" else "calc8"),))
                url = str(doc.getURL() or file_url)
            # Session start is after setup. Clearing undo makes "as it was at
            # the start" mean the prepared document, including the Writer anchor.
            doc.getUndoManager().clear()
            self.docs[spec["id"]] = doc
            uid = str(doc.RuntimeUID)
            self.uids[spec["id"]] = uid
            created.append(
                {
                    "id": spec["id"],
                    "kind": kind,
                    "title": title,
                    "uid": uid,
                    "url": url,
                    "anchor": spec.get("anchor") or "",
                    "user_line": user_line,
                    "saved": bool(save_path),
                }
            )
        return {"ok": True, "docs": created}

    def _open_models(self) -> list[Any]:
        models: list[Any] = []
        enum = self.desktop.getComponents().createEnumeration()
        for model in _walk(enum):
            try:
                if model.supportsService("com.sun.star.document.OfficeDocument"):
                    models.append(model)
            except Exception:
                continue
        return models

    def _all_docs(self) -> list[tuple[str, Any, bool]]:
        """Planned documents, then every other visible open one as ``other0``, ``other1``..."""
        planned_uids = set(self.uids.values())
        others = []
        for model in self._open_models():
            try:
                if str(model.RuntimeUID) in planned_uids:
                    continue
                # Calc insert_html keeps a hidden Writer that holds the last HTML
                # it pasted (plugin/calc/rich_html.py _take_hidden_writer). That
                # document is not one of the user's. A hidden frame reports
                # IsHidden (framework/source/services/frame.cxx
                # FramePropHandle::IsHidden).
                frame = model.getCurrentController().getFrame()
                if frame.getPropertyValue("IsHidden"):
                    continue
                others.append(model)
            except Exception:
                continue
        return [(doc_id, doc, False) for doc_id, doc in self.docs.items()] + [
            ("other%d" % idx, model, True) for idx, model in enumerate(others)
        ]

    def snapshot(self) -> dict[str, Any]:
        """Dump planned documents and any other visible open office document.

        LibreOffice's ``--writer`` start-up window stays open and is not in
        the plan. An unnamed edit can land there, so the dump includes it.
        Hidden documents, such as the Writer Calc ``insert_html`` keeps, are
        left out.
        """
        out: list[dict[str, Any]] = []
        for doc_id, doc, extra in self._all_docs():
            entry: dict[str, Any] = {"id": doc_id, "extra": extra}
            try:
                entry.update(kind=_kind_of(doc), text=_dump(doc))
            except Exception as exc:
                entry.update(kind="writer", text="", error=str(exc))
            out.append(entry)
        return {"ok": True, "docs": out}

    def undo_all(self) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        for doc_id, doc, _extra in self._all_docs():
            try:
                # Undo over UNO in a background spreadsheet can change the
                # document in front (LibreOffice). Bring this one forward first.
                if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
                    _bring_to_front(doc)
                undo = doc.getUndoManager()
                start_count = _undo_count(doc)
                steps: list[dict[str, Any]] = []
                guard = 0
                while undo.isUndoPossible() and guard < 120:
                    undo.undo()
                    steps.append({"after": _dump(doc)})
                    guard += 1
                out.append(
                    {
                        "id": doc_id,
                        "undo_count": start_count,
                        "steps": steps,
                        "after": _dump(doc),
                    }
                )
            except Exception as exc:
                out.append(
                    {
                        "id": doc_id,
                        "undo_count": 0,
                        "steps": [],
                        "after": "",
                        "error": str(exc),
                    }
                )
        return {"ok": True, "docs": out}

    def new_fixture(self, kind: str) -> dict[str, Any]:
        """A new document with the place where the user types. Closes the start-up window."""
        # Writer marks typed text with the id of the editing session, which text
        # set over UNO does not get, and each mark makes a style of its own.
        provider = self.ctx.ServiceManager.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", self.ctx)
        config = provider.createInstanceWithArguments(
            "com.sun.star.configuration.ConfigurationUpdateAccess",
            (_prop("nodepath", "/org.openoffice.Office.Writer/Comparison"),),
        )
        config.StoreRSID = False
        config.commitChanges()
        others = self._open_models()
        factory = {"writer": "swriter", "calc": "scalc", "draw": "sdraw", "impress": "simpress"}[kind]
        doc = self.desktop.loadComponentFromURL("private:factory/" + factory, "_blank", 0, ())
        for model in others:
            model.close(True)
        if kind == "writer":
            doc.getText().setString("First line\r\r")
        elif kind in ("draw", "impress"):
            shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
            shape.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", 1000, 4000))
            shape.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 9000, 2000))
            doc.getDrawPages().getByIndex(0).add(shape)
            shape.setName("USER")
        self.docs["fixture"] = doc
        return {"ok": True, "uid": str(doc.RuntimeUID)}

    def save_fixture(self, path: str) -> dict[str, Any]:
        doc = self.docs["fixture"]
        doc.storeToURL(uno.systemPathToFileUrl(path), ())
        return {"ok": True}

    def open_case(self, doc_id: str, path: str, title: str, text: str, select: str) -> dict[str, Any]:
        """Open an untitled copy of the fixture with *text* in the user's place.

        *select* is ``""`` (the cursor stands there), ``"text"`` (the text is
        selected) or ``"cells"`` (Calc: a block of cells starting there).
        """
        doc = self.desktop.loadComponentFromURL(uno.systemPathToFileUrl(path), "_blank", 0, (_prop("AsTemplate", True),))
        self.docs[doc_id] = doc
        doc.getCurrentController().getFrame().setTitle(title)
        _load_charts(doc)
        if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
            # A sheet nobody has changed yet is saved as it was read, with other style names.
            for sheet in map(doc.getSheets().getByIndex, range(doc.getSheets().getCount())):
                cell = sheet.getCellRangeByName("Z99")
                cell.setString("x")
                cell.setString("")
        place = _user_place(doc)
        if text:
            place.setString(text)
        controller = doc.getCurrentController()
        if doc.supportsService("com.sun.star.text.TextDocument"):
            view = controller.getViewCursor()
            view.gotoRange(place.getStart(), False)
            view.gotoRange(place.getEnd(), bool(select))
        elif select == "cells":
            controller.select(doc.getSheets().getByIndex(0).getCellRangeByName("A3:B4"))
        else:
            controller.select(place)
        doc.getUndoManager().clear()
        doc.setModified(False)
        return {"ok": True, "uid": str(doc.RuntimeUID)}

    def xml(self, doc_id: str, path: str) -> dict[str, Any]:
        return {"ok": True, "xml": _xml(self.docs[doc_id], path)}

    def close_all(self) -> dict[str, Any]:
        for doc_id, doc in list(self.docs.items()):
            try:
                doc.close(True)
            except Exception:
                try:
                    doc.dispose()
                except Exception:
                    pass
            self.docs.pop(doc_id, None)
            self.uids.pop(doc_id, None)
        return {"ok": True}

    def refresh_open(self) -> dict[str, Any]:
        """Drop documents the user closed from the outside.

        A closed Writer document throws from RuntimeUID
        (``sw/source/uibase/uno/unotxdoc.cxx`` ``ThrowIfInvalid``), so this
        compares the uid saved at ``create_docs`` with the uids still open.
        """
        live: dict[str, Any] = {}
        live_uids: dict[str, str] = {}
        open_uids: set[str] = set()
        for model in self._open_models():
            try:
                open_uids.add(str(model.RuntimeUID))
            except Exception:
                continue
        for doc_id, doc in self.docs.items():
            uid = self.uids[doc_id]
            if uid in open_uids:
                live[doc_id] = doc
                live_uids[doc_id] = uid
        self.docs = live
        self.uids = live_uids
        return {"ok": True, "open": list(live)}


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: mcp_live_fuzz_uno.py <accept>", file=sys.stderr)
        return 2
    helper = Helper(_connect(sys.argv[1]))
    handlers = {
        "ping": lambda _msg: helper.ping(),
        "create_docs": lambda msg: helper.create_docs(msg["docs"]),
        "snapshot": lambda _msg: helper.snapshot(),
        "undo_all": lambda _msg: helper.undo_all(),
        "new_fixture": lambda msg: helper.new_fixture(msg["kind"]),
        "save_fixture": lambda msg: helper.save_fixture(msg["path"]),
        "open_case": lambda msg: helper.open_case(msg["id"], msg["path"], msg["title"], msg["text"], msg["select"]),
        "xml": lambda msg: helper.xml(msg["id"], msg["path"]),
        "close_all": lambda _msg: helper.close_all(),
        "refresh_open": lambda _msg: helper.refresh_open(),
        "quit": lambda _msg: {"ok": True, "quit": True},
    }
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            op = msg["op"]
            reply = handlers[op](msg)
        except Exception as exc:
            reply = {"ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        if reply.get("quit"):
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
