# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live Writer: fire notebook ▶ via ``getControl`` / ``XButton``, not ``run_cell()`` alone.

Confirms a successful run leaves ``nb_run_*`` and ``nb_cell_*_code`` on the draw
page, writes stdout as its own paragraph, and a re-click replaces output without
eating the following markdown heading.
"""

from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import uno
from com.sun.star.beans import PropertyValue

from plugin.framework.scratch_writer import close_scratch_document
from plugin.framework.uno_context import enum_has_more, execute_dispatch
from plugin.notebook.cell_registry import cell_id_to_hex, load_registry
from plugin.notebook.form_lookup import find_control_shape_by_name
from plugin.notebook.layout import IMAGE_OMITTED_TEXT, OUTPUT_IMAGE_TITLE, PARAGRAPH_BREAK
from plugin.notebook.notebook_runner import (
    _code_field_paragraph_end,
    _execute_and_apply,
    _leading_text_cursor,
    _paragraph_has_frame,
    apply_run_result,
    clear_cell_output,
    find_run_from_here_index,
    flush_ui_idle,
    update_in_prompt,
)
from plugin.notebook.writer_importer import import_ipynb_to_writer, output_para_style, resolve_para_style
from plugin.scripting.payload_codec import pack_image_envelope
from plugin.testing_runner import current_office, native_test
from plugin.tests.testing_utils import with_native_doc
from tests.notebook.notebook_uno_helpers import (
    anchor_paragraph_string as _anchor_paragraph_string,
    draw_control_names as _draw_control_names,
    output_text_for_cell as _output_text_for_cell,
    paragraphs as _paragraphs,
)

_SENTINEL = "WA_NB_SENTINEL"
_AFTER_HEADING = "After code heading"
_PNG_1X1_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
_PNG_1X1 = base64.b64decode(_PNG_1X1_B64)


def _layout(doc) -> list[tuple[str, bool]]:
    text = doc.getText()
    enum = text.createEnumeration()
    rows: list[tuple[str, bool]] = []
    while enum_has_more(enum):
        para = enum.nextElement()
        cur = text.createTextCursorByRange(para.getStart())
        rows.append((str(para.getString() or ""), _paragraph_has_frame(cur)))
    return rows


def _tiny_ipynb_path() -> Path:
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": "# Before code\n"},
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": f"print({_SENTINEL!r})\n",
            },
            {"cell_type": "markdown", "metadata": {}, "source": f"## {_AFTER_HEADING}\n"},
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


def _consecutive_code_cells_ipynb_path() -> Path:
    """Two code cells back-to-back (medium In[2]/In[3] layout)."""
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('first')\nprint('still first')\n",
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('second cell source')\n",
            },
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


def _assert_controls_present(doc, cell) -> None:
    names = _draw_control_names(doc)
    run_name = f"nb_run_{cell_id_to_hex(cell.cell_id)}"
    assert run_name in names, f"{run_name} missing from draw page: {names}"
    assert cell.code_field_name in names, f"{cell.code_field_name} missing from draw page: {names}"
    gutter = _anchor_paragraph_string(doc, run_name)
    assert gutter.strip().startswith("In ["), f"▶ not on In [n]: row: {gutter!r}"
    field_para = _anchor_paragraph_string(doc, cell.code_field_name)
    assert not field_para.strip().startswith("In ["), f"field shares gutter para: {field_para!r}"


def _assert_stdout_not_mashed(doc) -> list[tuple[str, str]]:
    paras = _paragraphs(doc)
    sentinel_paras = [t for _s, t in paras if _SENTINEL in t]
    assert sentinel_paras, f"stdout {_SENTINEL!r} missing from body: {paras!r}"
    for text in sentinel_paras:
        assert "Cell 3: Markdown" not in text, f"stdout mashed onto next heading: {text!r}"
        assert _AFTER_HEADING not in text, f"stdout mashed onto following markdown: {text!r}"
    assert any(_AFTER_HEADING in t for _s, t in paras), f"following markdown missing after run: {paras!r}"
    assert not any(t.strip() == "Output" for _s, t in paras), f"visible Output heading: {paras!r}"
    import re as _re

    body = "\n".join(t for _s, t in paras)
    assert _re.search(r"Cell \d+: Markdown", body) is None
    return paras


def _assert_stdout_own_paragraph(doc) -> None:
    _assert_stdout_not_mashed(doc)
    body = doc.getText().getString() or ""
    assert _AFTER_HEADING in body
    assert "Before code" in body


def _control_view_for_model(doc, model):
    """Click-test resolver. Production wiring must not call getControl per button.

    getControl may return None. The view is on XControlAccess, and PyUNO
    queryInterface needs uno.getTypeByName.
    """
    from plugin.framework.errors import best_effort
    from plugin.notebook.notebook_controls import _query_interface

    try:
        controller = doc.getCurrentController()
        if controller is None:
            return None
        if hasattr(controller, "getControl"):
            view = best_effort(
                lambda: controller.getControl(model),
                "notebook controls: controller.getControl failed",
            )
            if view is not None:
                return view
        access = _query_interface(controller, "com.sun.star.view.XControlAccess")
        if access is None:
            return None
        return access.getControl(model)
    except Exception:
        return None


def _fire_run_button_via_get_control(_ctx, doc, hex_id: str) -> str:
    """Click ▶ through the live control view. Returns how the click was delivered."""
    import uno

    from plugin.notebook.form_lookup import find_form_control_model_by_name
    from plugin.notebook.notebook_controls import (
        _query_interface,
        form_run_listeners,
        prune_dead_listeners,
    )

    model = find_form_control_model_by_name(doc, f"nb_run_{hex_id}")
    assert model is not None, f"no form model nb_run_{hex_id}"
    control = _control_view_for_model(doc, model)
    assert control is not None, "getControl returned no live view for ▶"
    btn = _query_interface(control, "com.sun.star.awt.XButton")
    assert btn is not None, "live view is not XButton"

    # XAccessibleAction.doAccessibleAction is delivered on a VCL worker
    # (Dummy-1). Dev UNO thread guard then aborts run_cell before output.
    # Fire the live XActionListener on this (main) thread instead.
    evt = uno.createUnoStruct("com.sun.star.awt.ActionEvent")
    evt.Source = control
    evt.ActionCommand = str(getattr(model, "Name", "") or "")
    prune_dead_listeners()
    matched = form_run_listeners(doc)
    assert len(matched) == 1, f"form listener list mismatch: {len(matched)}"
    # Fire the shared listener — a real click delivers one ActionEvent with Source=button.
    for lis in matched:
        lis.actionPerformed(evt)
    return "action-listener"


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_import_wires_form_listener_without_getcontrol_loop(ctx, doc):
    """Import must attach one form-level listener, not N controller.getControl(model)."""
    from plugin.notebook.notebook_controls import form_run_listeners

    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        hex_id = cell_id_to_hex(state.code_cells[0].cell_id)
        assert len(form_run_listeners(doc)) == 1

        fake_result = {"status": "ok", "stdout": f"{_SENTINEL}\n", "result": None}
        runs: list[str] = []

        def _exec(*_a, **_k):
            runs.append("run")
            return fake_result

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            _fire_run_button_via_get_control(ctx, doc, hex_id)
        assert len(runs) == 1, f"first ▶ must run once, got {len(runs)}"
        # Re-import / bootstrap must not stack listeners (untitled RuntimeUID de-dupe).
        from plugin.notebook.notebook_controls import wire_all_notebook_run_buttons

        wire_all_notebook_run_buttons(ctx, doc)
        wire_all_notebook_run_buttons(ctx, doc)
        assert len(form_run_listeners(doc)) == 1
        runs.clear()
        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            _fire_run_button_via_get_control(ctx, doc, hex_id)
        assert len(runs) == 1, f"re-wire must not triple-fire, got {len(runs)}"
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_button_getcontrol_keeps_controls_and_splits_output(ctx, doc):
    from plugin.notebook.notebook_controls import (
        ensure_form_design_mode_off,
        wire_all_notebook_run_buttons,
    )
    from plugin.notebook.form_lookup import read_code_from_field

    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)

        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        src = read_code_from_field(doc, cell.code_field_name)
        assert _SENTINEL in src
        _assert_controls_present(doc, cell)

        ensure_form_design_mode_off(doc)
        wired = wire_all_notebook_run_buttons(ctx, doc)
        assert wired == 1, f"expected one form-level listener, got {wired}"

        boxes: list = []

        def _capture(c, title, message, *, box_type=1):
            boxes.append((str(title), str(message), box_type))

        hex_id = cell_id_to_hex(cell.cell_id)
        fake_result = {"status": "ok", "stdout": f"{_SENTINEL}\n", "result": None}
        with (
            patch("plugin.notebook.notebook_runner.msgbox", _capture),
            patch("plugin.notebook.notebook_runner.execute_code", return_value=fake_result),
        ):
            how = _fire_run_button_via_get_control(ctx, doc, hex_id)
        print(f"notebook ▶ delivered via {how}; msgboxes={boxes!r} paras={_paragraphs(doc)!r}", flush=True)
        flush_ui_idle(ctx)

        _assert_controls_present(doc, cell)
        _assert_stdout_own_paragraph(doc)
        assert all("empty" not in msg.lower() for _t, msg, _b in boxes), boxes

        before_count = sum(1 for _s, t in _paragraphs(doc) if _SENTINEL in t)
        with (
            patch("plugin.notebook.notebook_runner.msgbox", _capture),
            patch("plugin.notebook.notebook_runner.execute_code", return_value=fake_result),
        ):
            _fire_run_button_via_get_control(ctx, doc, hex_id)
        flush_ui_idle(ctx)

        _assert_controls_present(doc, cell)
        _assert_stdout_own_paragraph(doc)
        after_count = sum(1 for _s, t in _paragraphs(doc) if _SENTINEL in t)
        assert after_count == 1, (
            f"re-click appended stdout paras: before={before_count} after={after_count} "
            f"paras={_paragraphs(doc)!r}"
        )
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_first_of_consecutive_code_cells_keeps_next_controls(ctx, doc):
    """Running cell N must not delete cell N+1's ▶, TextField, or source (medium In[2]/In[3])."""
    from plugin.notebook.notebook_controls import (
        ensure_form_design_mode_off,
        wire_all_notebook_run_buttons,
    )
    from plugin.notebook.form_lookup import read_code_from_field

    ipynb = _consecutive_code_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        first, second = state.code_cells
        assert "second cell source" in read_code_from_field(doc, second.code_field_name)
        _assert_controls_present(doc, first)
        _assert_controls_present(doc, second)

        ensure_form_design_mode_off(doc)
        assert wire_all_notebook_run_buttons(ctx, doc) == 1

        fake = {"status": "ok", "stdout": "first\nstill first\n", "result": None}
        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", return_value=fake),
        ):
            _fire_run_button_via_get_control(ctx, doc, cell_id_to_hex(first.cell_id))
        flush_ui_idle(ctx)

        names = _draw_control_names(doc)
        print(f"after run first cell draw={names!r} paras={_paragraphs(doc)!r}", flush=True)
        _assert_controls_present(doc, first)
        _assert_controls_present(doc, second)
        src2 = read_code_from_field(doc, second.code_field_name)
        assert "second cell source" in src2, f"next cell source eaten: {src2!r} names={names!r}"
        body = doc.getText().getString() or ""
        assert "In [2]:" in body or "In [ ]:" in body
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_apply_run_result_stdout_is_own_paragraph(ctx, doc):
    """Live Writer: stdout under the code cell must not concatenate onto the next heading."""
    from plugin.notebook.cell_registry import insert_output_start_bookmark, new_code_cell_entry
    from plugin.notebook.layout import STYLE_MD_H2, STYLE_NOTEBOOK_IN
    from plugin.notebook.notebook_runner import apply_run_result, clear_cell_output
    from plugin.notebook.writer_importer import (
        _append_body_paragraph,
        _ensure_notebook_import_styles,
    )

    _ensure_notebook_import_styles(doc)
    _append_body_paragraph(doc, "In [ ]:", STYLE_NOTEBOOK_IN, lead_break=False)
    cell = new_code_cell_entry(0, None, "nb_cell_0_code")
    insert_output_start_bookmark(doc, cell.output_start_bookmark)
    _append_body_paragraph(doc, _AFTER_HEADING, STYLE_MD_H2, lead_break=True)

    def _gap() -> int:
        paras = _paragraphs(doc)
        i_out = next(i for i, (_s, t) in enumerate(paras) if _SENTINEL in t)
        i_next = next(i for i, (_s, t) in enumerate(paras) if _AFTER_HEADING in t)
        return i_next - i_out

    apply_run_result(doc, cell, {"status": "ok", "stdout": f"{_SENTINEL}\n", "result": None}, ctx=ctx)
    _assert_stdout_not_mashed(doc)
    assert _AFTER_HEADING in (doc.getText().getString() or "")
    gap1 = _gap()
    assert gap1 >= 1, f"next heading mashed onto stdout: {_paragraphs(doc)!r}"

    clear_cell_output(doc, cell)
    apply_run_result(doc, cell, {"status": "ok", "stdout": f"{_SENTINEL}\n", "result": None}, ctx=ctx)
    _assert_stdout_not_mashed(doc)
    assert sum(1 for _s, t in _paragraphs(doc) if _SENTINEL in t) == 1
    assert _AFTER_HEADING in (doc.getText().getString() or "")
    assert "Cell 3: Markdown" not in (doc.getText().getString() or "")
    assert _empty_paras_between_output_and_content(doc) <= 1
    gap2 = _gap()
    assert gap2 == gap1, f"re-run ate spacer: first={gap1} second={gap2} paras={_paragraphs(doc)!r}"
    assert _AFTER_HEADING not in next(t for _s, t in _paragraphs(doc) if _SENTINEL in t)


_SMALL_IPYNB = Path(__file__).resolve().parents[1] / "fixtures" / "introduction-to-numpy-small.ipynb"


def _empty_paras_between_output_and_content(doc) -> int:
    """Blank paragraphs after the first code gutter before stdout or the next cell."""
    seen_gutter = False
    empties = 0
    for _style, text in _paragraphs(doc):
        stripped = text.strip()
        if not seen_gutter:
            if stripped.startswith("In [") or stripped.startswith("[In [") or stripped == "Output":
                seen_gutter = True
            continue
        if stripped.startswith("In [") or stripped.startswith("[In [") or stripped.startswith("Cell "):
            break
        if not stripped:
            empties += 1
            continue
        break
    return empties


def _gutter_line_for_cell(doc, cell) -> str:
    from plugin.notebook.form_lookup import find_control_shape_by_name as _find_control_shape_by_name

    shape = _find_control_shape_by_name(doc, cell.code_field_name)
    if shape is not None:
        try:
            text = doc.getText()
            cursor = text.createTextCursorByRange(shape.getAnchor())
            if cursor.gotoPreviousParagraph(False):
                cursor.gotoStartOfParagraph(False)
                cursor.gotoEndOfParagraph(True)
                return str(cursor.getString() or "")
        except Exception:
            pass
    for _style, text in _paragraphs(doc):
        if text.strip().startswith("In [") or f"Cell {cell.index + 1}: Code" in text:
            return text
    return ""


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_small_numpy_button_rerun_stays_in_cell_and_counts_from_one(ctx, doc):
    """Live ▶ on the small NumPy fixture: in-cell replace, tight Output, In [1] then [2]."""
    assert _SMALL_IPYNB.is_file(), f"missing fixture {_SMALL_IPYNB}"

    from plugin.notebook.notebook_controls import (
        ensure_form_design_mode_off,
        form_run_listeners,
        wire_all_notebook_run_buttons,
    )

    boxes: list = []

    def _capture(_c, title, message, *, box_type=1):
        boxes.append((str(title), str(message), box_type))

    with patch("plugin.notebook.notebook_runner.msgbox", _capture):
        import_ipynb_to_writer(doc, str(_SMALL_IPYNB), ctx=ctx)
        flush_ui_idle(ctx)

        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 3
        assert state.next_execution_count == 1, (
            f"new kernel must start at 1, not max(saved)+1; got {state.next_execution_count}"
        )
        cell = state.code_cells[0]
        hex_id = cell_id_to_hex(cell.cell_id)
        bm_name = cell.output_start_bookmark
        assert doc.getBookmarks().hasByName(bm_name), f"missing {bm_name}"

        ensure_form_design_mode_off(doc)
        wire_all_notebook_run_buttons(ctx, doc)
        wire_all_notebook_run_buttons(ctx, doc)
        assert len(form_run_listeners(doc)) == 1, (
            f"extra wire_all attached duplicate listeners: {len(form_run_listeners(doc))}"
        )
        _assert_controls_present(doc, cell)

        fake_result = {"status": "ok", "stdout": "NumPy Version: 2.5.2\n", "result": None}
        with patch("plugin.notebook.notebook_runner.execute_code", return_value=fake_result):
            _fire_run_button_via_get_control(ctx, doc, hex_id)
            flush_ui_idle(ctx)
            state = load_registry(doc)
            assert state is not None
            cell = state.code_cells[0]
            assert cell.execution_count == 1, f"first live run must be In [1], got {cell.execution_count}"
            assert state.next_execution_count == 2
            assert "In [1]:" in _gutter_line_for_cell(doc, cell)
            assert doc.getBookmarks().hasByName(bm_name), "bookmark vanished after first run"
            out1 = _output_text_for_cell(doc, cell)
            body = doc.getText().getString() or ""
            print(
                f"first ▶ status_out={out1!r} gap={_empty_paras_between_output_and_content(doc)} "
                f"paras={_paragraphs(doc)!r} boxes={boxes!r}",
                flush=True,
            )
            assert out1.strip(), f"first ▶ produced no in-cell output: {out1!r} boxes={boxes!r}"
            assert _empty_paras_between_output_and_content(doc) <= 1, (
                f"extra blank paras under cell: {_paragraphs(doc)!r}"
            )
            assert "Cell 3: Markdown" not in body
            assert "1. Creating Arrays" in body
            assert not any(t.strip() == "Output" for _s, t in _paragraphs(doc)), (
                f"visible Output heading after run: {_paragraphs(doc)!r}"
            )
            _assert_controls_present(doc, cell)
            needle = "NumPy Version"
            assert needle in out1, f"expected in-cell stdout, got {out1!r}"
            assert body.count(needle) == 1, f"stdout dumped outside the cell: tail={body[-400:]!r}"

            _fire_run_button_via_get_control(ctx, doc, hex_id)
            flush_ui_idle(ctx)
            state = load_registry(doc)
            assert state is not None
            cell = state.code_cells[0]
            assert cell.execution_count == 2, f"re-click must increment by 1, got {cell.execution_count}"
            assert state.next_execution_count == 3
            assert "In [2]:" in _gutter_line_for_cell(doc, cell)
            assert doc.getBookmarks().hasByName(bm_name), "bookmark vanished after re-click"
            out2 = _output_text_for_cell(doc, cell)
            body2 = doc.getText().getString() or ""
            print(f"second ▶ out={out2!r} tail={body2[-400:]!r} paras={_paragraphs(doc)!r}", flush=True)
            assert out2.count(needle) == 1, f"re-click duplicated in-cell stdout: {out2!r}"
            assert body2.count(needle) == 1, f"re-click appended at document end: {body2[-400:]!r}"
            assert "Cell 3: Markdown" not in body2
            assert "1. Creating Arrays" in body2
            _assert_controls_present(doc, cell)
            assert _empty_paras_between_output_and_content(doc) <= 1

            _fire_run_button_via_get_control(ctx, doc, hex_id)
            flush_ui_idle(ctx)
            state = load_registry(doc)
            assert state is not None
            cell = state.code_cells[0]
            assert cell.execution_count == 3, f"third click must be 3, got {cell.execution_count}"
            assert "In [3]:" in _gutter_line_for_cell(doc, cell)
            assert doc.getBookmarks().hasByName(bm_name)
            out3 = _output_text_for_cell(doc, cell)
            body3 = doc.getText().getString() or ""
            assert out3.count(needle) == 1
            assert body3.count(needle) == 1, f"third click dumped extra copies at end: {body3[-400:]!r}"
            _assert_controls_present(doc, cell)

    import plugin.scripting.session_manager as sm

    with (
        patch.object(sm, "_msgbox", lambda *args, **kwargs: None),
        patch.object(sm, "_call_reset_python_session", return_value={"status": "ok"}),
    ):
        sm.reset_workbook_python_session(ctx, doc)
    state = load_registry(doc)
    assert state is not None
    assert state.next_execution_count == 1, (
        f"Restart Kernel must reset In count to 1, got {state.next_execution_count}"
    )


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_cell_execution_error_no_msgbox(ctx, doc):
    """Failed ▶ writes traceback under the cell; no WriterAgent modal."""
    from plugin.notebook.notebook_runner import run_cell_for_doc_hex

    ipynb = _tiny_failing_ipynb_path()
    boxes: list = []

    def _capture(_c, title, message, *, box_type=1):
        boxes.append((str(title), str(message), box_type))

    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and state.code_cells
        cell = state.code_cells[0]
        fake_err = {
            "status": "error",
            "message": "InterpreterError: name 'car' is not defined",
            "stdout": "",
            "traceback": "InterpreterError: name 'car' is not defined",
        }
        with (
            patch("plugin.notebook.notebook_runner.msgbox", _capture),
            patch("plugin.notebook.notebook_runner.execute_code", return_value=fake_err),
        ):
            run_cell_for_doc_hex(ctx, doc, cell_id_to_hex(cell.cell_id))
            flush_ui_idle(ctx)
        assert boxes == [], f"execution error opened msgbox: {boxes!r}"
        body = doc.getText().getString() or ""
        assert "InterpreterError: name 'car' is not defined" in body, body
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


def _two_cell_kernel_ipynb_path() -> Path:
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "wa_nb_runall_x = 41\n",
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print(wa_nb_runall_x + 1)\n",
            },
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


def _three_cell_stop_ipynb_path() -> Path:
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('WA_NB_FIRST')\n",
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('WA_NB_LONG')\n",
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('WA_NB_SKIPPED')\n",
            },
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_all_two_cells_share_kernel(ctx, doc):
    """Run All: cell 2 sees cell 1's binding on the shared notebook kernel."""
    from plugin.notebook.notebook_runner import run_all_for_doc

    ipynb = _two_cell_kernel_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        with patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None):
            result = run_all_for_doc(ctx, doc)
        assert result is not None
        assert result.status == "ok"
        assert result.cells_run == 2
        body = doc.getText().getString() or ""
        assert "42" in body, f"cell 2 did not see cell 1 binding: {body!r}"
        state = load_registry(doc)
        assert state is not None
        assert state.code_cells[0].execution_count == 1
        assert state.code_cells[1].execution_count == 2
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_all_stop_skips_remaining_cells(ctx, doc):
    """Stop after the first cell must not start the long / later cells."""
    from plugin.notebook.notebook_runner import run_all_for_doc

    ipynb = _three_cell_stop_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 3

        def _flush(*_a, **_k):
            # Tip: Stop from ≡ menu runs when get_active_document is None; stop request must be durable.
            from plugin.notebook.notebook_runner import stop_from_menu
            stop_from_menu(ctx, None)

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.flush_ui_idle", side_effect=_flush),
        ):
            result = run_all_for_doc(ctx, doc)
        assert result is not None, "run_all_for_doc returned None"
        assert result.status == "stopped", f"expected stopped, got {result!r}"
        assert result.cells_run == 1, f"expected 1 cell, got {result!r}"
        body = doc.getText().getString() or ""
        assert "WA_NB_FIRST" in body
        assert "WA_NB_LONG" not in body, f"long cell ran after Stop: {body!r}"
        assert "WA_NB_SKIPPED" not in body, f"later cell ran after Stop: {body!r}"
        state = load_registry(doc)
        assert state is not None
        assert state.code_cells[0].execution_count == 1
        assert state.code_cells[1].execution_count is None
        assert state.code_cells[2].execution_count is None
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


def _tiny_failing_ipynb_path() -> Path:
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "car[:,:,:3].shape\n",
            },
            {"cell_type": "markdown", "metadata": {}, "source": "## After fail\n"},
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_paragraph_has_frame_true_on_imported_control_paragraphs(ctx, doc):
    """_paragraph_has_frame must see TextPortionType Frame on ▶ and the code field.

    A text cursor enumerates paragraphs. Reading TextPortionType there raises
    UnknownPropertyException and the old helper returned False for every cell.
    """
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        text = doc.getText()

        def para_cursor(shape_name: str):
            shape = find_control_shape_by_name(doc, shape_name)
            assert shape is not None, shape_name
            cursor = text.createTextCursorByRange(shape.getAnchor())
            return cursor

        run_name = f"nb_run_{cell_id_to_hex(cell.cell_id)}"
        gutter = para_cursor(run_name)
        field = para_cursor(cell.code_field_name)
        assert _paragraph_has_frame(gutter) is True
        assert _paragraph_has_frame(field) is True

        heading = None
        enum = text.createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            if "Before code" in str(el.getString() or ""):
                heading = el
                break
        assert heading is not None
        heading_cursor = text.createTextCursorByRange(heading.getStart())
        assert _paragraph_has_frame(heading_cursor) is False

        gutter.gotoStartOfParagraph(False)
        gutter.gotoEndOfParagraph(True)
        leading = _leading_text_cursor(text, gutter)
        assert leading is not None
        assert str(leading.getString() or "").strip().startswith("In [")
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_image_output_keeps_one_image(ctx, doc):
    """Re-running an image-only cell replaces the image and never inserts it into the next heading."""
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        result = {"status": "ok", "stdout": "", "result": pack_image_envelope(_PNG_1X1, "png")}

        for run_idx in range(3):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)
            count = doc.getGraphicObjects().getCount()
            assert count == 1, f"run {run_idx + 1}: expected 1 graphic, got {count}"

        rows = _layout(doc)
        heading_matches = [(i, t, f) for i, (t, f) in enumerate(rows) if _AFTER_HEADING in t]
        assert len(heading_matches) == 1, f"expected one heading row, got {rows!r}"
        i_heading, heading_text, heading_has_frame = heading_matches[0]
        assert heading_text == _AFTER_HEADING, f"heading text corrupted: {heading_text!r}"
        assert heading_has_frame is False, f"heading carried a Frame portion: {rows!r}"
        _assert_controls_present(doc, cell)

        i_gutter = next(i for i, (t, _f) in enumerate(rows) if t.strip().startswith("In ["))
        i_field = i_gutter + 1
        assert rows[i_field] == ("", True), f"expected field row after gutter: {rows!r}"
        between = rows[i_field + 1 : i_heading]
        frame_only = [r for r in between if r == ("", True)]
        assert len(frame_only) == 1, f"expected one image paragraph between field and heading: {rows!r}"
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_stdout_then_image_in_separate_paragraphs(ctx, doc):
    """Stdout sits in its own frameless paragraph with the output image directly below it."""
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        result = {"status": "ok", "stdout": f"{_SENTINEL}\n", "result": pack_image_envelope(_PNG_1X1, "png")}

        for run_idx in range(2):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)
            count = doc.getGraphicObjects().getCount()
            assert count == 1, f"run {run_idx + 1}: expected 1 graphic, got {count}"

        rows = _layout(doc)
        sentinel_indices = [i for i, (t, _f) in enumerate(rows) if _SENTINEL in t]
        assert len(sentinel_indices) == 1, f"expected one stdout paragraph: {rows!r}"
        i_sent = sentinel_indices[0]
        assert rows[i_sent][1] is False, f"stdout paragraph carried a Frame: {rows!r}"
        assert i_sent + 1 < len(rows) and rows[i_sent + 1] == ("", True), (
            f"expected frame-only image paragraph after stdout: {rows!r}"
        )
        _assert_stdout_own_paragraph(doc)
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_clear_removes_imported_output_image_keeps_markdown_image(ctx, doc):
    """Clearing a cell removes its imported output image and trailing stdout, but keeps a following markdown image."""
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": "# Before\n"},
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": 1,
                "outputs": [
                    {"output_type": "display_data", "data": {"image/png": _PNG_1X1_B64}, "metadata": {}},
                    {"output_type": "stream", "name": "stdout", "text": "PRINTED_AFTER\n"},
                ],
                "source": "x = 1\n",
            },
            {"cell_type": "markdown", "metadata": {}, "source": "![pic](pic.png)\n"},
            {"cell_type": "markdown", "metadata": {}, "source": "## After\n"},
        ],
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / "pic.png").write_bytes(_PNG_1X1)
        ipynb = tmp / "nb.ipynb"
        ipynb.write_text(json.dumps(payload), encoding="utf-8")

        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        assert doc.getGraphicObjects().getCount() == 2
        assert "PRINTED_AFTER" in (doc.getText().getString() or "")

        clear_cell_output(doc, cell)
        graphics = doc.getGraphicObjects()
        assert graphics.getCount() == 1, f"expected only markdown image after clear, got {graphics.getCount()}"
        kept_title = str(graphics.getByIndex(0).getPropertyValue("Title") or "")
        assert kept_title != OUTPUT_IMAGE_TITLE, f"kept image had output title: {kept_title!r}"
        assert "PRINTED_AFTER" not in (doc.getText().getString() or "")

        result = {"status": "ok", "stdout": "", "result": pack_image_envelope(_PNG_1X1, "png")}
        for run_idx in range(2):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)
            graphics = doc.getGraphicObjects()
            assert graphics.getCount() == 2, f"run {run_idx + 1}: expected 2 graphics (output + markdown), got {graphics.getCount()}"
            titles = [str(graphics.getByIndex(i).getPropertyValue("Title") or "") for i in range(graphics.getCount())]
            assert titles.count(OUTPUT_IMAGE_TITLE) == 1, f"expected 1 output image title: {titles!r}"
            assert any(t != OUTPUT_IMAGE_TITLE for t in titles), f"markdown image missing: {titles!r}"


def _write_code_then_markdown_image_ipynb(tmp: Path) -> Path:
    """Write a notebook with an empty-output code cell followed by a markdown image cell."""
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "x = 1\n",
            },
            {"cell_type": "markdown", "metadata": {}, "source": "![pic](pic.png)\n"},
            {"cell_type": "markdown", "metadata": {}, "source": "## After\n"},
        ],
    }
    (tmp / "pic.png").write_bytes(_PNG_1X1)
    ipynb = tmp / "nb.ipynb"
    ipynb.write_text(json.dumps(payload), encoding="utf-8")
    return ipynb


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_stdout_rerun_keeps_following_markdown_image_paragraph_unstyled(ctx, doc):
    """Entering the break after the code field must not advance into and restyle a following markdown image."""
    with tempfile.TemporaryDirectory() as tmpdir:
        ipynb = _write_code_then_markdown_image_ipynb(Path(tmpdir))
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]

        result = {"status": "ok", "stdout": "HELLO\n", "result": None}
        for _idx in range(2):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)

        graphics = doc.getGraphicObjects()
        md_graphics = [
            graphics.getByIndex(i)
            for i in range(graphics.getCount())
            if str(graphics.getByIndex(i).getPropertyValue("Title") or "") != OUTPUT_IMAGE_TITLE
        ]
        assert len(md_graphics) == 1, f"expected 1 markdown graphic, got {len(md_graphics)}"
        cur = doc.getText().createTextCursorByRange(md_graphics[0].getAnchor())
        cur.gotoStartOfParagraph(False)
        cur.gotoEndOfParagraph(True)
        assert str(cur.getString() or "") == "", f"markdown image paragraph gained text: {cur.getString()!r}"
        style = str(cur.getPropertyValue("ParaStyleName") or "")
        out_style = output_para_style(doc)
        assert style != out_style, f"markdown image paragraph styled as output ({out_style!r}): {style!r}"
        assert (doc.getText().getString() or "").count("HELLO") == 1


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_image_output_leaves_blank_spacer_before_markdown_image(ctx, doc):
    """Image-only output keeps one blank frameless paragraph before a following markdown-image cell."""
    with tempfile.TemporaryDirectory() as tmpdir:
        ipynb = _write_code_then_markdown_image_ipynb(Path(tmpdir))
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]

        result = {"status": "ok", "stdout": "", "result": pack_image_envelope(_PNG_1X1, "png")}
        for run_idx in range(2):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)
            count = doc.getGraphicObjects().getCount()
            assert count == 2, f"run {run_idx + 1}: expected 2 graphics, got {count}"

        rows = _layout(doc)
        i_gutter = next(i for i, (t, _f) in enumerate(rows) if t.strip().startswith("In ["))
        i_field = i_gutter + 1
        assert rows[i_field] == ("", True), f"expected field row after gutter: {rows!r}"
        i_out_img = i_field + 1
        assert rows[i_out_img] == ("", True), f"expected output image row after field: {rows!r}"
        assert i_out_img + 2 < len(rows), f"unexpected layout after output image: {rows!r}"
        assert rows[i_out_img + 1] == ("", False), (
            f"expected empty frameless spacer between output image and markdown image: {rows!r}"
        )
        assert rows[i_out_img + 2] == ("", True), (
            f"expected markdown image row after spacer: {rows!r}"
        )


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_failed_run_image_writes_omitted_placeholder_cleared_on_rerun(ctx, doc):
    """A failed image insert on rerun writes an output-styled placeholder that the next rerun replaces."""
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        result = {"status": "ok", "stdout": "", "result": pack_image_envelope(_PNG_1X1, "png")}

        clear_cell_output(doc, cell)
        apply_run_result(doc, cell, result, ctx=ctx)
        assert doc.getGraphicObjects().getCount() == 1

        with patch("plugin.notebook.notebook_runner.insert_run_image", return_value=False):
            clear_cell_output(doc, cell)
            apply_run_result(doc, cell, result, ctx=ctx)

        assert doc.getGraphicObjects().getCount() == 0
        omitted_paras = [t for _s, t in _paragraphs(doc) if t == IMAGE_OMITTED_TEXT]
        assert len(omitted_paras) == 1, f"expected one omitted placeholder paragraph, got {_paragraphs(doc)!r}"

        clear_cell_output(doc, cell)
        apply_run_result(doc, cell, result, ctx=ctx)
        assert doc.getGraphicObjects().getCount() == 1
        assert not any(IMAGE_OMITTED_TEXT in t for _s, t in _paragraphs(doc)), (
            f"omitted placeholder survived rerun: {_paragraphs(doc)!r}"
        )
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


def _two_print_cells_ipynb_path() -> Path:
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('WA_NB_CELL_ONE')\n",
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": "print('WA_NB_CELL_TWO')\n",
            },
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    return Path(handle.name)


def _empty_paragraph_count(doc) -> int:
    return sum(1 for _style, text in _paragraphs(doc) if not text.strip())


def _insert_note_after_output(ctx, doc, output_text: str, note: str) -> None:
    """Place the view at the end of *output_text* and insert *note* the way Enter does."""
    text = doc.getText()
    enum = text.createEnumeration()
    found = None
    while enum_has_more(enum):
        para = enum.nextElement()
        if output_text in str(para.getString() or ""):
            found = para
            break
    assert found is not None, f"output {output_text!r} missing: {_paragraphs(doc)!r}"
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(found.getEnd(), False)
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:InsertPara")
    vc = doc.getCurrentController().getViewCursor()
    text.insertString(vc, note, False)


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_keeps_notes_typed_after_output(ctx, doc):
    """Enter after an output starts Text Body, so Run All keeps the note and replaces stdout."""
    from plugin.notebook.notebook_runner import run_all_for_doc

    ipynb = _two_print_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)

        def _exec(_ctx, _doc, code):
            if "WA_NB_CELL_ONE" in code:
                return {"status": "ok", "stdout": "WA_NB_CELL_ONE\n", "result": None}
            return {"status": "ok", "stdout": "WA_NB_CELL_TWO\n", "result": None}

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            first = run_all_for_doc(ctx, doc)
            assert first is not None and first.status == "ok"
            _insert_note_after_output(ctx, doc, "WA_NB_CELL_TWO", "My conclusion.")
            _insert_note_after_output(ctx, doc, "WA_NB_CELL_ONE", "Note under first.")
            second = run_all_for_doc(ctx, doc)
            assert second is not None and second.status == "ok"

        body = doc.getText().getString() or ""
        paras = _paragraphs(doc)
        assert body.count("My conclusion.") == 1, f"last-cell note lost or duplicated: {paras!r}"
        assert body.count("Note under first.") == 1, f"first-cell note lost or duplicated: {paras!r}"
        assert body.count("WA_NB_CELL_ONE") == 1, f"first output stacked: {paras!r}"
        assert body.count("WA_NB_CELL_TWO") == 1, f"second output stacked: {paras!r}"
        empties_after_second = _empty_paragraph_count(doc)

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            third = run_all_for_doc(ctx, doc)
            assert third is not None and third.status == "ok"

        body = doc.getText().getString() or ""
        paras = _paragraphs(doc)
        assert body.count("My conclusion.") == 1, f"third run lost last-cell note: {paras!r}"
        assert body.count("Note under first.") == 1, f"third run lost first-cell note: {paras!r}"
        assert body.count("WA_NB_CELL_ONE") == 1, f"third run stacked first output: {paras!r}"
        assert body.count("WA_NB_CELL_TWO") == 1, f"third run stacked second output: {paras!r}"
        one_at = body.find("WA_NB_CELL_ONE")
        note_one_at = body.find("Note under first.")
        two_at = body.find("WA_NB_CELL_TWO")
        note_two_at = body.find("My conclusion.")
        assert 0 <= one_at < note_one_at < two_at < note_two_at, f"note/output order wrong: {paras!r}"
        empties_after_third = _empty_paragraph_count(doc)
        assert empties_after_third == empties_after_second, (
            f"empty paragraphs accumulated: second={empties_after_second} third={empties_after_third} paras={paras!r}"
        )
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


def _paragraph_containing(doc, output_text: str):
    """Return the body paragraph whose text contains *output_text*."""
    text = doc.getText()
    enum = text.createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        if para.supportsService("com.sun.star.text.Paragraph") and output_text in str(para.getString() or ""):
            return para
    raise AssertionError(f"output {output_text!r} missing: {_paragraphs(doc)!r}")


def _insert_table_after_output(doc, output_text: str, cell_text: str):
    """Insert a 1x1 table immediately after the paragraph that contains *output_text*."""
    text = doc.getText()
    found = _paragraph_containing(doc, output_text)
    cursor = text.createTextCursorByRange(found.getEnd())
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)
    table.getCellByName("A1").setString(cell_text)
    return table


def _insert_blank_then_table_after_output(doc, output_text: str, cell_text: str):
    """Insert a 1x1 table after *output_text*, with one blank paragraph between them."""
    table = _insert_table_after_output(doc, output_text, cell_text)
    text = doc.getText()
    found = _paragraph_containing(doc, output_text)
    cursor = text.createTextCursorByRange(found.getEnd())
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    return table


def _blank_count_between_output_and_table(doc, output_text: str) -> int:
    """Count empty paragraphs between *output_text* and the next body table."""
    text = doc.getText()
    enum = text.createEnumeration()
    seen_output = False
    blanks = 0
    while enum_has_more(enum):
        element = enum.nextElement()
        if element.supportsService("com.sun.star.text.TextTable"):
            if seen_output:
                return blanks
            continue
        if not element.supportsService("com.sun.star.text.Paragraph"):
            continue
        content = str(element.getString() or "")
        if not seen_output:
            if output_text in content:
                seen_output = True
            continue
        if content.strip():
            break
        blanks += 1
    raise AssertionError(
        f"no table after {output_text!r}: blanks={blanks} paras={_paragraphs(doc)!r}"
    )


def _table_cell_texts(doc) -> list[str]:
    tables = doc.getTextTables()
    texts: list[str] = []
    for i in range(tables.getCount()):
        table = tables.getByIndex(i)
        texts.append(str(table.getCellByName("A1").getString() or ""))
    return texts


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_clear_and_rewrite_keeps_tables_under_output(ctx, doc):
    """Rewriting cell output keeps a table under each cell and one blank above a table that started with one."""
    ipynb = _two_print_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        first, second = state.code_cells
        apply_run_result(doc, first, {"status": "ok", "stdout": "WA_NB_CELL_ONE\n", "result": None}, ctx=ctx)
        apply_run_result(doc, second, {"status": "ok", "stdout": "WA_NB_CELL_TWO\n", "result": None}, ctx=ctx)
        _insert_table_after_output(doc, "WA_NB_CELL_TWO", "Table under last.")
        _insert_blank_then_table_after_output(doc, "WA_NB_CELL_ONE", "Table under first.")
        blanks = _blank_count_between_output_and_table(doc, "WA_NB_CELL_ONE")
        assert blanks == 1, (
            f"setup did not leave one blank above the first table: blanks={blanks} paras={_paragraphs(doc)!r}"
        )

        for rewrite in (1, 2):
            clear_cell_output(doc, first)
            apply_run_result(doc, first, {"status": "ok", "stdout": "WA_NB_CELL_ONE\n", "result": None}, ctx=ctx)
            clear_cell_output(doc, second)
            apply_run_result(doc, second, {"status": "ok", "stdout": "WA_NB_CELL_TWO\n", "result": None}, ctx=ctx)

            body = doc.getText().getString() or ""
            paras = _paragraphs(doc)
            cells = _table_cell_texts(doc)
            blanks = _blank_count_between_output_and_table(doc, "WA_NB_CELL_ONE")
            assert doc.getTextTables().getCount() == 2, (
                f"table lost after rewrite {rewrite}: {cells!r} paras={paras!r}"
            )
            assert "Table under first." in cells, f"first-cell table text lost on rewrite {rewrite}: {cells!r}"
            assert "Table under last." in cells, f"last-cell table text lost on rewrite {rewrite}: {cells!r}"
            assert body.count("WA_NB_CELL_ONE") == 1, f"first output stacked on rewrite {rewrite}: {paras!r}"
            assert body.count("WA_NB_CELL_TWO") == 1, f"second output stacked on rewrite {rewrite}: {paras!r}"
            assert blanks == 1, (
                f"rewrite {rewrite} did not keep exactly one blank above the first table: "
                f"blanks={blanks} paras={paras!r}"
            )
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test(nightly=True)
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_keeps_tables_under_output(ctx, doc):
    """Run All keeps a table under the first output and under the last output."""
    from plugin.notebook.notebook_runner import run_all_for_doc

    ipynb = _two_print_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)

        def _exec(_ctx, _doc, code):
            if "WA_NB_CELL_ONE" in code:
                return {"status": "ok", "stdout": "WA_NB_CELL_ONE\n", "result": None}
            return {"status": "ok", "stdout": "WA_NB_CELL_TWO\n", "result": None}

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            first = run_all_for_doc(ctx, doc)
            assert first is not None and first.status == "ok"
            _insert_table_after_output(doc, "WA_NB_CELL_TWO", "Table under last.")
            _insert_table_after_output(doc, "WA_NB_CELL_ONE", "Table under first.")
            second = run_all_for_doc(ctx, doc)
            assert second is not None and second.status == "ok"

        body = doc.getText().getString() or ""
        paras = _paragraphs(doc)
        cells = _table_cell_texts(doc)
        assert doc.getTextTables().getCount() == 2, f"table lost after second run: {cells!r} paras={paras!r}"
        assert "Table under first." in cells, f"first-cell table text lost: {cells!r}"
        assert "Table under last." in cells, f"last-cell table text lost: {cells!r}"
        assert body.count("WA_NB_CELL_ONE") == 1, f"first output stacked: {paras!r}"
        assert body.count("WA_NB_CELL_TWO") == 1, f"second output stacked: {paras!r}"
        empties_after_second = _empty_paragraph_count(doc)

        with (
            patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
            patch("plugin.notebook.notebook_runner.execute_code", side_effect=_exec),
        ):
            third = run_all_for_doc(ctx, doc)
            assert third is not None and third.status == "ok"

        body = doc.getText().getString() or ""
        paras = _paragraphs(doc)
        cells = _table_cell_texts(doc)
        assert doc.getTextTables().getCount() == 2, f"third run lost a table: {cells!r} paras={paras!r}"
        assert "Table under first." in cells, f"third run lost first-cell table: {cells!r}"
        assert "Table under last." in cells, f"third run lost last-cell table: {cells!r}"
        assert body.count("WA_NB_CELL_ONE") == 1, f"third run stacked first output: {paras!r}"
        assert body.count("WA_NB_CELL_TWO") == 1, f"third run stacked second output: {paras!r}"
        one_at = body.find("WA_NB_CELL_ONE")
        table_one_at = body.find("Table under first.")
        two_at = body.find("WA_NB_CELL_TWO")
        table_two_at = body.find("Table under last.")
        assert 0 <= one_at < table_one_at < two_at < table_two_at, f"table/output order wrong: {paras!r} cells={cells!r}"
        empties_after_third = _empty_paragraph_count(doc)
        assert empties_after_third == empties_after_second, (
            f"empty paragraphs accumulated: second={empties_after_second} third={empties_after_third} paras={paras!r}"
        )
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


def _body_element_order(doc, needle: str) -> list[str]:
    """Return ordered tags (``'table'`` or paragraph text) for tables and paragraphs matching *needle*."""
    out: list[str] = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable"):
            out.append("table")
        elif el.supportsService("com.sun.star.text.Paragraph"):
            content = str(el.getString() or "")
            if needle in content:
                out.append(content)
    return out


def _gutter_paragraph_for_cell(doc, cell):
    shape = find_control_shape_by_name(doc, cell.code_field_name)
    assert shape is not None
    cursor = doc.getText().createTextCursorByRange(shape.getAnchor())
    assert cursor.gotoPreviousParagraph(False)
    cursor.gotoStartOfParagraph(False)
    cursor.gotoEndOfParagraph(True)
    return cursor


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_keeps_table_directly_after_code_field(ctx, doc):
    """Output writes before a table placed directly after a code field and leaves output-styled notes below it alone."""
    ipynb = _two_print_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        first, _second = state.code_cells
        end = _code_field_paragraph_end(doc, first)
        assert end is not None
        text = doc.getText()
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 1)
        text.insertTextContent(end, table, False)

        apply_run_result(doc, first, {"status": "ok", "stdout": "WA_NB_BEFORE_TABLE\n", "result": None}, ctx=ctx)
        order = _body_element_order(doc, "WA_NB_BEFORE_TABLE")
        assert order == ["WA_NB_BEFORE_TABLE", "table"], f"stdout did not stay before table: {order!r}"

        # Write NOTE BELOW TABLE into the first paragraph below the table with output style.
        enum = text.createEnumeration()
        seen_table = False
        below = None
        while enum_has_more(enum):
            el = enum.nextElement()
            if el.supportsService("com.sun.star.text.TextTable"):
                seen_table = True
                continue
            if seen_table and el.supportsService("com.sun.star.text.Paragraph"):
                below = el
                break
        assert below is not None
        below_cur = text.createTextCursorByRange(below.getStart())
        below_cur.setPropertyValue("ParaStyleName", output_para_style(doc))
        text.insertString(below_cur, "NOTE BELOW TABLE", False)

        for _idx in range(2):
            clear_cell_output(doc, first)
            apply_run_result(doc, first, {"status": "ok", "stdout": "WA_NB_BEFORE_TABLE\n", "result": None}, ctx=ctx)

        body = doc.getText().getString() or ""
        assert doc.getTextTables().getCount() == 1
        assert "NOTE BELOW TABLE" in body
        assert body.count("WA_NB_BEFORE_TABLE") == 1
        order = _body_element_order(doc, "WA_NB_BEFORE_TABLE")
        assert order == ["WA_NB_BEFORE_TABLE", "table"], f"rerun moved stdout past table: {order!r}"
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_run_from_here_with_cursor_in_table(ctx, doc):
    """Run From Here resolves a cursor in a body table (or range) to the next cell, and a header table to 0."""
    ipynb = _two_print_cells_ipynb_path()
    page_style = None
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        first, second = state.code_cells
        apply_run_result(doc, first, {"status": "ok", "stdout": "WA_NB_ONE\n", "result": None}, ctx=ctx)
        apply_run_result(doc, second, {"status": "ok", "stdout": "WA_NB_TWO\n", "result": None}, ctx=ctx)

        text = doc.getText()
        in_paras = []
        enum = text.createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            if el.supportsService("com.sun.star.text.Paragraph") and str(el.getString() or "").startswith("In ["):
                in_paras.append(el)
        assert len(in_paras) == 2
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(2, 2)
        text.insertTextContent(text.createTextCursorByRange(in_paras[1].getStart()), table, False)

        ctrl = doc.getCurrentController()
        ctrl.select(table.getCellByName("A1").createTextCursor())
        assert find_run_from_here_index(doc, state) == 1
        ctrl.select(table.getCellRangeByName("A1:B2"))
        assert find_run_from_here_index(doc, state) == 1

        start_cur = text.createTextCursor()
        start_cur.gotoStart(False)
        style_name = str(start_cur.getPropertyValue("PageDescName") or "Standard")
        page_style = doc.getStyleFamilies().getByName("PageStyles").getByName(style_name)
        page_style.HeaderIsOn = True
        hdr_text = page_style.HeaderText
        hdr_table = doc.createInstance("com.sun.star.text.TextTable")
        hdr_table.initialize(1, 1)
        hdr_text.insertTextContent(hdr_text.createTextCursor(), hdr_table, False)
        ctrl.select(hdr_table.getCellByName("A1").createTextCursor())
        assert find_run_from_here_index(doc, state) == 0
    finally:
        if page_style is not None:
            page_style.HeaderIsOn = False
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_is_one_undo_step(ctx, doc):
    """A single-cell rerun adds one Undo entry titled 'Run notebook cell', and undoing restores the prior output."""
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        um = doc.getUndoManager()

        with patch(
            "plugin.notebook.notebook_runner.execute_code",
            return_value={"status": "ok", "stdout": "FIRST_RUN_OUT\n", "result": None},
        ):
            _execute_and_apply(ctx, doc, state, cell, "print('FIRST_RUN_OUT')")
        titles_before = list(um.getAllUndoActionTitles() or ())

        with patch(
            "plugin.notebook.notebook_runner.execute_code",
            return_value={"status": "ok", "stdout": "SECOND_RUN_OUT\n", "result": None},
        ):
            _execute_and_apply(ctx, doc, state, cell, "print('SECOND_RUN_OUT')")
        titles_after = list(um.getAllUndoActionTitles() or ())
        assert len(titles_after) == len(titles_before) + 1
        assert titles_after[0] == "Run notebook cell"
        body = doc.getText().getString() or ""
        assert "SECOND_RUN_OUT" in body and "FIRST_RUN_OUT" not in body

        um.undo()
        body = doc.getText().getString() or ""
        assert "FIRST_RUN_OUT" in body and "SECOND_RUN_OUT" not in body
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_update_in_prompt_keeps_note_between_gutter_and_field(ctx, doc):
    """update_in_prompt leaves an intervening note paragraph untouched and keeps text typed after the prompt."""
    ipynb = _two_print_cells_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 2
        first, second = state.code_cells
        text = doc.getText()

        gutter1 = _gutter_paragraph_for_cell(doc, first)
        end_cur = text.createTextCursorByRange(gutter1.getEnd())
        text.insertControlCharacter(end_cur, PARAGRAPH_BREAK, False)
        note_cur = text.createTextCursorByRange(end_cur)
        note_cur.setPropertyValue("ParaStyleName", resolve_para_style(doc, "Text Body"))
        text.insertString(note_cur, "USER NOTE", False)
        update_in_prompt(doc, first, 9)
        paras = [t for _s, t in _paragraphs(doc)]
        assert "USER NOTE" in paras, f"intervening note overwritten: {paras!r}"
        assert not any(t.strip() == "In [9]:" for t in paras), f"unexpected In [9]: {paras!r}"

        gutter2 = _gutter_paragraph_for_cell(doc, second)
        leading = _leading_text_cursor(text, gutter2)
        assert leading is not None
        leading.collapseToEnd()
        text.insertString(leading, " user note", False)
        update_in_prompt(doc, second, 5)
        updated = str(_gutter_paragraph_for_cell(doc, second).getString() or "")
        assert updated.startswith("In [5]: user note"), f"expected updated prefix with kept text, got {updated!r}"
    finally:
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_update_in_prompt_counts_with_track_changes_on(ctx, doc):
    """With Track Changes enabled, update_in_prompt keeps updating the In [n]: prefix on subsequent reruns."""
    ipynb = _tiny_ipynb_path()
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        doc.RecordChanges = True
        update_in_prompt(doc, cell, 1)
        update_in_prompt(doc, cell, 2)
        gutter = str(_gutter_paragraph_for_cell(doc, cell).getString() or "")
        assert gutter.startswith("In [2]:"), f"expected In [2]: prefix with Track Changes on, got {gutter!r}"
    finally:
        doc.RecordChanges = False
        try:
            ipynb.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_rerun_after_docx_reopen_keeps_one_image(ctx, doc):
    """After .docx save/reopen merges Title into Description, rerunning still clears the old output image."""
    ipynb = _tiny_ipynb_path()
    reopened = None
    try:
        import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
        flush_ui_idle(ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        apply_run_result(
            doc,
            cell,
            {"status": "ok", "stdout": "OLD_DOCX_STDOUT\n", "result": pack_image_envelope(_PNG_1X1, "png")},
            ctx=ctx,
        )
        assert doc.getGraphicObjects().getCount() == 1

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_url = uno.systemPathToFileUrl(str(Path(tmpdir) / "nb.docx"))
            doc.storeToURL(docx_url, (PropertyValue(Name="FilterName", Value="MS Word 2007 XML"),))
            desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            reopened = desktop.loadComponentFromURL(
                docx_url,
                "_blank",
                0,
                (PropertyValue(Name="Hidden", Value=True),),
            )
            assert reopened is not None
            reopened_state = load_registry(reopened)
            assert reopened_state is not None and len(reopened_state.code_cells) == 1
            rcell = reopened_state.code_cells[0]
            clear_cell_output(reopened, rcell)
            apply_run_result(
                reopened,
                rcell,
                {"status": "ok", "stdout": "NEW_DOCX_STDOUT\n", "result": pack_image_envelope(_PNG_1X1, "png")},
                ctx=ctx,
            )
            assert reopened.getGraphicObjects().getCount() == 1
            body = reopened.getText().getString() or ""
            assert "OLD_DOCX_STDOUT" not in body
            assert "NEW_DOCX_STDOUT" in body
    finally:
        if reopened is not None:
            close_scratch_document(reopened)
        try:
            ipynb.unlink()
        except OSError:
            pass
