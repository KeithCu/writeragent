"""Throwaway probe to reproduce ODT-save partial-replace numbering restart issue."""
from __future__ import annotations

import os
import tempfile
from typing import Any

import uno
from plugin.framework.uno_context import create_property_value, enum_has_more, execute_dispatch
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import accept_all_changes, reject_all_changes, reloaded_as, reloaded_as_docx


def _para_rows(doc: Any) -> list[tuple[str, int, bool, int, str]]:
    rows = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if not el.supportsService("com.sun.star.text.Paragraph"):
            continue
        rows.append((
            str(el.getString() or ""),
            int(el.getPropertyValue("NumberingLevel") or 0),
            bool(el.getPropertyValue("ParaIsNumberingRestart")),
            int(el.getPropertyValue("NumberingStartValue")),
            str(el.getPropertyValue("ListLabelString") or ""),
        ))
    return rows


def _seed_clauses(doc: Any, items: list[tuple[str, int, bool, int | None]]) -> None:
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, (body, lvl, restart, start) in enumerate(items):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        cur.setPropertyValue("NumberingLevel", lvl)
        if restart:
            cur.setPropertyValue("ParaIsNumberingRestart", True)
            if start is not None:
                cur.setPropertyValue("NumberingStartValue", start)
        text.insertString(cur, body, False)


def _undo(doc: Any, ctx: Any) -> None:
    doc.getUndoManager().undo()


def _save_to(doc: Any, suffix: str, filter_name: str) -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    url = uno.systemPathToFileUrl(path)
    doc.storeToURL(url, (create_property_value("FilterName", filter_name),))
    return path


def _run_case(
    ctx: Any,
    label: str,
    items: list[tuple[str, int, bool, int | None]],
    mode: str,
    start_para_idx: int,
    start_offset: int,
    end_para_idx: int,
    end_offset: int,
    old_content: str,
    new_content: str,
) -> None:
    def _apply(doc: Any):
        _seed_clauses(doc, items)
        seed = _para_rows(doc)
        tool_ctx = native_writer_tool_context(doc, ctx)
        doc.setPropertyValue("RecordChanges", True)
        if mode == "selection":
            paras = []
            enum = doc.getText().createEnumeration()
            while enum_has_more(enum):
                paras.append(enum.nextElement())
            text = doc.getText()
            sel = text.createTextCursorByRange(paras[start_para_idx].getStart())
            if start_offset:
                sel.goRight(start_offset, False)
            end_cur = text.createTextCursorByRange(paras[end_para_idx].getStart())
            if end_offset:
                end_cur.goRight(end_offset, False)
            sel.gotoRange(end_cur.getStart(), True)
            doc.getCurrentController().select(sel)
            res = ApplyDocumentContent().execute(tool_ctx, target="selection", content=new_content)
        else:
            res = ApplyDocumentContent().execute(
                tool_ctx, target="search", old_content=old_content, content=new_content
            )
        assert res.get("status") == "ok", (label, res)
        doc.setPropertyValue("RecordChanges", False)
        return seed

    results: dict[str, Any] = {}

    # 1. No save -> pending, Undo, Reject
    for action in ("undo", "reject"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed = _apply(doc)
            if action == "undo":
                results["seed"] = seed
                results["pending_nosave"] = _para_rows(doc)
                _undo(doc, ctx)
                results["nosave_undo"] = _para_rows(doc)
            else:
                reject_all_changes(doc, ctx)
                results["nosave_reject"] = _para_rows(doc)

    # 2. Save ODT -> pending after save, Undo on live doc, Reject on live doc, Reject on reloaded ODT
    for action in ("undo", "reject", "reload_reject"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            _apply(doc)
            path = None
            try:
                if action == "reload_reject":
                    with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
                        results["odt_reload_pending"] = _para_rows(reloaded)
                        reject_all_changes(reloaded, ctx)
                        results["odt_reload_reject"] = _para_rows(reloaded)
                else:
                    path = _save_to(doc, ".odt", "writer8")
                    if action == "undo":
                        results["pending_after_odt_save"] = _para_rows(doc)
                        _undo(doc, ctx)
                        results["odt_live_undo"] = _para_rows(doc)
                    else:
                        reject_all_changes(doc, ctx)
                        results["odt_live_reject"] = _para_rows(doc)
            finally:
                if path and os.path.exists(path):
                    os.unlink(path)

    # 3. Save DOCX -> Undo on live doc, Reject on live doc, Reject on reloaded DOCX
    for action in ("undo", "reject", "reload_reject"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            _apply(doc)
            path = None
            try:
                if action == "reload_reject":
                    with reloaded_as_docx(ctx, doc) as reloaded:
                        reject_all_changes(reloaded, ctx)
                        results["docx_reload_reject"] = _para_rows(reloaded)
                else:
                    path = _save_to(doc, ".docx", "MS Word 2007 XML")
                    if action == "undo":
                        _undo(doc, ctx)
                        results["docx_live_undo"] = _para_rows(doc)
                    else:
                        reject_all_changes(doc, ctx)
                        results["docx_live_reject"] = _para_rows(doc)
            finally:
                if path and os.path.exists(path):
                    os.unlink(path)

    seed = results["seed"]
    diffs = {k: v for k, v in results.items() if k not in ("seed", "pending_nosave", "pending_after_odt_save", "odt_reload_pending") and v != seed}
    print(f"=== CASE: {label} ===")
    if diffs:
        print("  SEED:              ", seed)
        print("  PENDING_NOSAVE:    ", results["pending_nosave"])
        print("  PENDING_AFTER_ODT: ", results["pending_after_odt_save"])
        print("  ODT_RELOAD_PENDING:", results["odt_reload_pending"])
        for k, v in diffs.items():
            print(f"  DIFF {k:18s}:", v)
    else:
        print("  ALL MATCH SEED!")


@native_test
def test_probe_odt_partial_restart_uno(ctx: Any) -> None:
    # Fixture 1: Two adjacent clauses, first has NO restart, second HAS restart=7
    items_two = [
        ("Clause one alpha", 0, False, None),
        ("Clause two beta", 0, True, 7),
        ("Clause three gamma", 0, False, None),
    ]
    for mode in ("selection", "search"):
        for content in ("<p>NEW</p>", "<p>NEW A</p><p>NEW B</p>"):
            _run_case(
                ctx,
                f"two_clauses_mid_to_mid mode={mode} content={content}",
                items_two,
                mode,
                start_para_idx=0,
                start_offset=len("Clause one "),
                end_para_idx=1,
                end_offset=len("Clause "),
                old_content="alpha\nClause ",
                new_content=content,
            )

    # Fixture 2: Clause 1 has no restart, Clause 2 has restart=1 (no explicit start value)
    items_two_r1 = [
        ("Clause one alpha", 0, False, None),
        ("Clause two beta", 0, True, None),
        ("Clause three gamma", 0, False, None),
    ]
    for mode in ("selection", "search"):
        for content in ("<p>NEW</p>", "<p>NEW A</p><p>NEW B</p>"):
            _run_case(
                ctx,
                f"two_clauses_r1_mid_to_mid mode={mode} content={content}",
                items_two_r1,
                mode,
                start_para_idx=0,
                start_offset=len("Clause one "),
                end_para_idx=1,
                end_offset=len("Clause "),
                old_content="alpha\nClause ",
                new_content=content,
            )

    # Fixture 3: Same as _seed_partial_clause_fixture, mid C2 to mid C3, and start C1 to mid C3
    items_seed = [
        ("C one alpha", 0, True, None),
        ("C two middle", 1, False, None),
        ("C three end", 0, True, 7),
        ("C four after", 0, False, None),
    ]
    for mode in ("selection", "search"):
        for content in ("<p>NEW</p>", "<p>NEW A</p><p>NEW B </p>"):
            _run_case(
                ctx,
                f"seed_c2_to_c3 mode={mode} content={content}",
                items_seed,
                mode,
                start_para_idx=1,
                start_offset=len("C two "),
                end_para_idx=2,
                end_offset=len("C three "),
                old_content="middle\nC three ",
                new_content=content,
            )
            _run_case(
                ctx,
                f"seed_c1start_to_c3 mode={mode} content={content}",
                items_seed,
                mode,
                start_para_idx=0,
                start_offset=0,
                end_para_idx=2,
                end_offset=len("C three "),
                old_content="C one alpha\nC two middle\nC three ",
                new_content=content,
            )
