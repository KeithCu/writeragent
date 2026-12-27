# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""In-process UNO job for testing Writer chart insert Undo inside LibreOffice.

Over an external UNO pipe, idle layout runs between calls and masks the
``SwOleClient::ViewChanged`` step that gets pushed after ``chart_upsert`` returns.
Running on soffice's main thread via ``com.sun.star.loader.Python`` and
``AsyncCallback`` reproduces what the extension sees (same pattern as
``tests/writer/redlined_contract_bench.py``).

The job uses the ``plugin`` already loaded, bound, and bootstrapped inside
soffice rather than purging ``sys.modules``. In a linked worktree the runner
builds the extension from the files on disk, on GitHub Actions it uses the
registered build, and in the main checkout it uses the installed extension
(``testing_runner._seed_throwaway_profile``).

LibreOffice's ``pythonloader.py`` leaves this module out of ``sys.modules``, which
breaks ``@dataclass`` on Python 3.14, so no dataclasses may be defined here.
"""

from __future__ import annotations

import json
import threading
import traceback
from typing import Any

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.beans import NamedValue, PropertyValue
from com.sun.star.task import XJob

from plugin import app
from plugin.doc.compound_undo import undo_titles
from plugin.framework.config import get_config, save
from plugin.framework.scratch_writer import close_scratch_document
from plugin.framework.tool import ToolContext

IMPL_NAME = "org.extension.writeragent.tests.ChartUndoInproc"


def run_in_soffice(ctx: Any, *, hidden: bool) -> dict[str, Any]:
    """Insert a chart past page 1 inside soffice, trigger layout, undo and redo."""
    loader = ctx.getServiceManager().createInstanceWithContext("com.sun.star.loader.Python", ctx)
    factory = loader.activate(IMPL_NAME, "", uno.systemPathToFileUrl(__file__), None)
    raw = factory.createInstanceWithContext(ctx).execute((NamedValue("hidden", json.dumps(hidden)),))
    reply: dict[str, Any] = json.loads(raw)
    if "error" in reply:
        raise AssertionError(reply["error"])
    return reply


def _pv(name: str, value: Any) -> Any:
    pv = PropertyValue()
    pv.Name = name
    pv.Value = value
    return pv


def _run_case(ctx: Any, hidden: bool) -> dict[str, Any]:
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    doc = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (_pv("Hidden", hidden),))
    try:
        text = doc.getText()
        cur = text.createTextCursor()
        for idx in range(60):
            text.insertString(cur, f"Paragraph {idx}", False)
            if idx < 59:
                text.insertControlCharacter(cur, 0, False)
        ctrl = doc.getCurrentController()
        ctrl.getViewCursor().gotoStart(False)
        pages_before = ctrl.getPropertyValue("PageCount")
        um = doc.getUndoManager()
        um.clear()

        prev_mode = get_config("doc.agent_edit_review_mode")
        save({"doc.agent_edit_review_mode": "off"})
        try:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
            res = app.get_tools().execute(
                "chart_upsert",
                tctx,
                chart_type="bar",
                headers=["Cat", "Val"],
                rows=[["A", 1], ["B", 2]],
            )
        finally:
            save({"doc.agent_edit_review_mode": prev_mode})

        pages_after_insert = ctrl.getPropertyValue("PageCount")
        titles_after_layout = list(undo_titles(doc) or ())
        embeds_before_undo = doc.getEmbeddedObjects().getCount()
        um.undo()
        ctrl.getPropertyValue("PageCount")
        embeds_after_undo = doc.getEmbeddedObjects().getCount()
        titles_after_undo = list(undo_titles(doc) or ())
        assert titles_after_undo == [], titles_after_undo
        um.redo()
        ctrl.getPropertyValue("PageCount")
        embeds_after_redo = doc.getEmbeddedObjects().getCount()
        titles_after_redo = list(undo_titles(doc) or ())
        return {
            "hidden": hidden,
            "res_status": res.get("status"),
            "pages_before": pages_before,
            "pages_after_insert": pages_after_insert,
            "titles_after_layout": titles_after_layout,
            "embeds_before_undo": embeds_before_undo,
            "embeds_after_undo": embeds_after_undo,
            "titles_after_undo": titles_after_undo,
            "embeds_after_redo": embeds_after_redo,
            "titles_after_redo": titles_after_redo,
        }
    finally:
        close_scratch_document(doc)


class _MainThreadCall(unohelper.Base, XCallback):
    def __init__(self, ctx: Any, hidden: bool) -> None:
        self.ctx = ctx
        self.hidden = hidden
        self.reply: dict[str, Any] = {}
        self.done = threading.Event()

    def notify(self, _data: Any) -> None:
        try:
            self.reply = _run_case(self.ctx, self.hidden)
        except BaseException:
            self.reply = {"error": traceback.format_exc()}
        finally:
            self.done.set()


class ChartUndoInproc(unohelper.Base, XJob):
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def execute(self, args: Any) -> str:
        hidden = json.loads({a.Name: a.Value for a in args}["hidden"])
        call = _MainThreadCall(self.ctx, hidden)
        poster = self.ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", self.ctx)
        poster.addCallback(call, None)
        # No timeout here: the test runner watchdog owns it.
        call.done.wait()
        return json.dumps(call.reply)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(ChartUndoInproc, IMPL_NAME, ("com.sun.star.task.Job",))
