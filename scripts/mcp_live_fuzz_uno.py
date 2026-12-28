#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO helper for ``mcp_live_fuzz``: create documents, dump them, undo, ping.

Runs under LibreOffice's own Python. The host fuzzer talks to this process
with one JSON object per line on stdin and stdout. MCP agents never use this
pipe; they talk HTTP. The user types with xdotool.
"""

from __future__ import annotations

import json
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
    parts: list[str] = []
    sheets = doc.getSheets()
    for sidx in range(sheets.getCount()):
        sheet = sheets.getByIndex(sidx)
        parts.append("SHEET:" + str(sheet.getName()))
        cursor = sheet.createCursor()
        cursor.gotoStartOfUsedArea(False)
        cursor.gotoEndOfUsedArea(True)
        addr = cursor.getRangeAddress()
        for row in range(addr.StartRow, addr.EndRow + 1):
            row_cells: list[str] = []
            for col in range(addr.StartColumn, addr.EndColumn + 1):
                cell = sheet.getCellByPosition(col, row)
                text = str(cell.getString() or "")
                row_cells.append(text)
                annotation = cell.getAnnotation()
                if annotation is not None:
                    note = str(annotation.getString() or "")
                    if note:
                        parts.append("NOTE:" + note)
            parts.append("R%d:%s" % (row, "|".join(row_cells)))
        draw = sheet.getDrawPage()
        for didx in range(draw.getCount()):
            parts.append("SHAPE:" + str(draw.getByIndex(didx).Name))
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


class Helper:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.desktop = _desktop(ctx)
        self.docs: dict[str, Any] = {}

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
            if kind == "writer":
                text = doc.getText()
                cursor = text.createTextCursor()
                text.insertString(cursor, spec["anchor"] + "\n", False)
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
            created.append(
                {
                    "id": spec["id"],
                    "kind": kind,
                    "title": title,
                    "uid": str(doc.RuntimeUID),
                    "url": url,
                    "anchor": spec.get("anchor") or "",
                }
            )
        return {"ok": True, "docs": created}

    def snapshot(self) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        for doc_id, doc in list(self.docs.items()):
            try:
                out.append(
                    {
                        "id": doc_id,
                        "text": _dump(doc),
                        "undo_count": _undo_count(doc),
                        "closed": False,
                    }
                )
            except Exception as exc:
                out.append({"id": doc_id, "text": "", "undo_count": 0, "closed": True, "error": str(exc)})
                self.docs.pop(doc_id, None)
        return {"ok": True, "docs": out}

    def undo_all(self) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        for doc_id, doc in list(self.docs.items()):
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
                    before = _dump(doc)
                    undo.undo()
                    after = _dump(doc)
                    steps.append({"before": before, "after": after})
                    guard += 1
                out.append(
                    {
                        "id": doc_id,
                        "undo_count": start_count,
                        "steps": steps,
                        "after": _dump(doc),
                        "closed": False,
                    }
                )
            except Exception as exc:
                out.append({"id": doc_id, "undo_count": 0, "steps": [], "after": "", "closed": True, "error": str(exc)})
                self.docs.pop(doc_id, None)
        return {"ok": True, "docs": out}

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
        return {"ok": True}

    def refresh_open(self) -> dict[str, Any]:
        """Drop documents the user closed from the outside."""
        live: dict[str, Any] = {}
        enum = self.desktop.getComponents().createEnumeration()
        open_uids: set[str] = set()
        for model in _walk(enum):
            try:
                if model.supportsService("com.sun.star.document.OfficeDocument"):
                    open_uids.add(str(model.RuntimeUID))
            except Exception:
                continue
        for doc_id, doc in self.docs.items():
            try:
                if str(doc.RuntimeUID) in open_uids:
                    live[doc_id] = doc
            except Exception:
                continue
        self.docs = live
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
