# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Dialog and execution logic for Tools → Run Python Script (Writer, Calc, and Draw/Impress).

LibrePy and WriterAgent both register this menu. Writer inserts HTML at the
selection; Calc writes values from the active selection; Draw/Impress shows a
message only.

Execution preparation returns an EarlyOutcome, PreparedVision, or PreparedScript record,
and downstream steps switch on type rather than inspect dictionary keys.

Concurrency: _monaco_run_in_flight is a process-wide set of document RuntimeUIDs.
Monaco on_save checks and updates it on the UI thread only. It is not locked.
"""

from dataclasses import dataclass
import logging
import time
from typing import Any, Callable, TypeGuard

from plugin.framework.uno_context import get_ctx, get_desktop, get_runtime_uid
from plugin.framework.config import get_config
from plugin.framework.errors import reraise_if_disposed
from plugin.framework.i18n import _
from plugin.chatbot.dialogs import msgbox, msgbox_with_report
from plugin.scripting.editor_errors import (
    editor_error_markers,
    exception_traceback,
    failure_message,
)
from plugin.scripting.editor_host import DeferredEditorResult, launch_monaco_editor, monaco_editor_available
from plugin.scripting.venv_worker import run_code_in_user_venv
from plugin.framework.worker_pool import run_in_background
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import SendCancellation
from plugin.scripting.python_runner_ui import show_python_input_dialog
from plugin.writer.html_import import run_writer_mutation_with_optional_review
from plugin.writer.html_insert import insert_content_at_position
from plugin.framework.doc_type import is_calc, is_writer, is_draw
from plugin.doc.text_helpers import get_document_directory
from plugin.calc.address_utils import format_address
from plugin.calc.bridge import calc_selection_to_a1
from plugin.calc.calc_addin_data import resolve_python_data
from plugin.calc.python.formula_edit import parse_data_binding_text
from plugin.calc.python.workbook_lifecycle import ensure_python_session_cleared_on_unload
from plugin.calc.rich_html import insert_cell_html_rich
from plugin.scripting.domain_registry import DomainWiring, get_post_venv_domains
from plugin.scripting.payload_codec import is_dataframe_payload
from plugin.scripting.session_manager import (
    pin_script_document,
    release_script_document,
    rps_session_id,
)
from plugin.writer.text_analytics_egress import resolve_text_analytics_document_inputs
from plugin.scripting.viz import try_insert_plot_result
from plugin.scripting.document_scripts import (
    build_xdl_script_picker_state,
    document_scripts_identity,
    get_user_scripts,
    resolve_run_script_name_config_key,
    resolve_run_script_selection,
    run_skips_script_save,
    save_selected_script,
)
from plugin.scripting.helper_domain import (
    ScriptFacts,
    escape_for_html_insert,
    format_elapsed_time,
    plot_insert_ok_outcome,
    rps_error_outcome,
    rps_insert_failed_outcome,
    rps_ok_outcome,
    rps_stopped_outcome,
)
from plugin.vision.vision_common import merge_vision_params
from plugin.vision.vision_egress import (
    VisionInsertOutcome,
    insert_vision_item,
    ocr_found_content,
    source_image_note,
    vision_dialog_error_message,
)
from plugin.vision.vision_runner import run_and_insert_vision_for_selection, supports_vision_manual

log = logging.getLogger("writeragent.scripting")

_monaco_run_in_flight: set[str] = set()


@dataclass(frozen=True, slots=True, kw_only=True)
class EarlyOutcome:
    """Prepare refused the run on the main thread. ``outcome`` is the finished run outcome."""

    outcome: dict[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedVision:
    """A run_vision script: the OCR wait runs off-thread, the insert on the main thread."""

    ctx: Any
    doc: Any
    t0: float
    helper_name: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedScript:
    """A general script for the venv worker, with the document reads already done."""

    ctx: Any
    doc: Any
    code: str
    t0: float
    bindings: dict[str, Any] | None
    py_data: Any
    session_id: str | None
    script_session_id: str | None


PreparedRun = PreparedVision | PreparedScript


def _html_row(cells: list[Any] | tuple[Any, ...], tag: str = "td") -> str:
    """One ``<tr>`` of ``th`` or ``td`` cells, each escaped for HTML insert."""
    inner = "".join(f"<{tag}>{escape_for_html_insert(cell)}</{tag}>" for cell in cells)
    return "<tr>" + inner + "</tr>"


def _html_table(body: list[str], header: list[Any] | None = None) -> str:
    """A bordered ``<table>`` of *body* rows. No header means no thead/tbody."""
    if header is None:
        return '<table border="1">' + "".join(body) + "</table>"
    return '<table border="1"><thead>' + _html_row(header, "th") + "</thead><tbody>" + "".join(body) + "</tbody></table>"


def _format_list_to_table(data: list[Any], *, headers: list[Any] | None = None) -> str:
    """Convert a list of dicts or lists to an HTML table.

    With headers (dataframe egress), always emit <table>, including a
    one-column series. Without headers, a flat list of scalars is
    <br>-joined text; that is intentional.
    """
    if not data:
        return ""

    # Explicit headers (e.g. from dataframe payload) take precedence for order and 1-col cases.
    if headers:
        # data may be list of lists (2d) or flat list (1-col series-like)
        if isinstance(data[0], (list, tuple)):
            body = [_html_row(row) for row in data]
        else:
            body = [_html_row([v]) for v in data]
        return _html_table(body, headers)

    # Handle list of dicts (e.g. pandas records)
    # Dict headers must come from the first-seen union of every dict row.
    # Header strings map back to the original dict key objects so numeric keys like {1: "a"} still render cells correctly.
    if any(isinstance(row, dict) for row in data):
        seen_keys: dict[str, Any] = {}
        for row in data:
            if isinstance(row, dict):
                for k in row.keys():
                    seen_keys.setdefault(str(k), k)
        keys = list(seen_keys.keys())
        body = []
        for row in data:
            if isinstance(row, dict):
                rowmap: dict[str, Any] = {}
                for k, v in row.items():
                    rowmap.setdefault(str(k), v)
                cells = [
                    row[orig] if orig in row else rowmap.get(key, "")
                    for key, orig in seen_keys.items()
                ]
                body.append(_html_row(cells))
            else:
                body.append(_html_row([row, *[""] * (len(keys) - 1)]))
        return _html_table(body, keys)

    # Handle list of lists (table)
    if isinstance(data[0], (list, tuple)):
        body = []
        for row in data:
            if isinstance(row, (list, tuple)):
                body.append(_html_row(row))
            else:
                body.append(_html_row([row]))
        return _html_table(body)

    # Fallback: list of primitives
    return "<br>".join(escape_for_html_insert(x) for x in data)


def is_shape_tool_status_result(result: Any) -> TypeGuard[dict[str, Any]]:
    """True for shape_upsert/edit status dicts that must not be HTML-dumped into Writer."""
    if not isinstance(result, dict) or not result:
        return False
    if "geometry_applied" in result or "shape_count_after" in result or "custom_shape_engine" in result:
        return True
    msg = str(result.get("message") or "")
    if result.get("status") == "ok" and ("index" in result or "page" in result):
        if msg.startswith("Created ") or msg == "Shape updated":
            return True
    return False


def format_result_for_writer(result: Any) -> str:
    """Format the Python execution result for insertion into Writer.

    - Lists of dicts/lists become HTML tables.
    - Dicts become a series of sections (with tables for nested lists).
    - Strings/primitives are returned as-is (with newline conversion).
    """
    if result is None or (isinstance(result, (str, list, dict)) and not result):
        return ""

    if isinstance(result, dict) and is_dataframe_payload(result):
        cols = result.get("columns") or []
        data = result.get("data") or []
        return _format_list_to_table(data if isinstance(data, list) else [], headers=cols if cols else None)

    if isinstance(result, list):
        return _format_list_to_table(result)

    if isinstance(result, dict):
        html_parts = []
        # Priority keys to show without a bold label if they are strings
        priority_keys = ("title", "summary", "summary_text", "message", "text", "result")

        # Use original insertion order. Skip underscores.
        visible_keys = [k for k in result.keys() if not str(k).startswith("_")]

        for key in visible_keys:
            val = result[key]
            if isinstance(val, list) and val:
                table = _format_list_to_table(val)
                if table:
                    html_parts.append(f"<h3>{escape_for_html_insert(key)}</h3>")
                    html_parts.append(table)
            else:
                escaped = escape_for_html_insert(val).replace("\n", "<br>")
                lower_key = str(key).lower()
                if lower_key in priority_keys:
                    html_parts.append(f"<p><b>{escaped}</b></p>")
                else:
                    html_parts.append(f"<p><b>{escape_for_html_insert(key)}:</b> {escaped}</p>")

        return "\n".join(html_parts)

    return escape_for_html_insert(result).replace("\n", "<br>")


def insert_result_into_calc(doc: Any, uno_ctx: Any, result: Any) -> None:
    """Insert the result of a Python script into a Calc document.

    Formats structured and tabular data via HTML and inserts via
    ``insert_cell_html_rich``, whose ``UndoStepOrRollback`` bracket groups
    the cell clear and transferable paste into a single Ctrl+Z step.
    """
    if result is None:
        return

    # Determine anchor cell from selection
    controller = doc.getCurrentController()
    selection = controller.getSelection() if controller else None

    start_col = 0
    start_row = 0
    if selection and hasattr(selection, "getRangeAddress"):
        addr = selection.getRangeAddress()
        start_col = addr.StartColumn
        start_row = addr.StartRow

    anchor_addr = format_address(start_col, start_row)
    formatted = format_result_for_writer(result)
    if formatted:
        insert_cell_html_rich(doc, uno_ctx, anchor_addr, formatted)


def _prepare_vision(ctx: Any, doc: Any, facts: ScriptFacts, t0: float) -> PreparedVision | EarlyOutcome | None:
    """Return prepared vision execution record, EarlyOutcome on error, or None if not a vision script."""
    if "run_vision" not in facts.code or not facts.calls("run_vision"):
        return None

    if not supports_vision_manual(doc):
        return EarlyOutcome(
            outcome=rps_error_outcome(_("Vision helpers require a Writer, Calc, Draw, or Impress document."), t0=None)
        )
    call_spec = facts.first_run_spec("run_vision") or {}
    raw_params = call_spec.get("params") if isinstance(call_spec.get("params"), dict) else None
    params = merge_vision_params(raw_params)
    helper_name = str(call_spec.get("helper") or "extract_text").strip() or "extract_text"

    return PreparedVision(
        ctx=ctx,
        doc=doc,
        t0=t0,
        helper_name=helper_name,
        params=params,
    )


def _prepare_rps_execution(
    ctx: Any, doc: Any, code: str, *, data_range: str | None = None, pin_token: str | None = None
) -> PreparedRun | EarlyOutcome:
    """Main-thread document reads before the venv wait.

    Returns ``EarlyOutcome`` when the script should not start. Otherwise the
    record is the input for :func:`_run_prepared_rps` and :func:`_finish_rps_execution`.
    The native dialog runs only :func:`_run_prepared_rps` off the UNO thread.
    """
    t0 = time.perf_counter()

    facts = ScriptFacts.from_source(code)

    # Vision does not use py_data, so this runs before resolve_python_data: with a graphic selected, resolving Calc data returns an early error.
    vis = _prepare_vision(ctx, doc, facts, t0)
    if vis is not None:
        return vis

    py_data = None
    bindings: dict[str, Any] | None = None
    if is_calc(doc):
        # =PY() binds the same folder in build_cell_context, and folder SQL in a cell reads files only from it.
        folder = get_document_directory(doc)
        bindings = {"scoped_dir": folder} if folder else None
        binding = str(data_range).strip() if data_range else ""
        if binding:
            drs = parse_data_binding_text(binding) or [binding]
        else:
            sel = calc_selection_to_a1(doc)
            drs = [sel] if sel else None
        if drs:
            # Pass the full address list so multi Data: bindings become data / ranges.
            py_data, err = resolve_python_data(doc, data_range=drs, data=None)
            if err:
                return EarlyOutcome(outcome=rps_error_outcome(err, t0=None))

    # A substring search matches comments and docstrings. Check the import
    # with ScriptFacts (AST), or document bindings get prepended
    # for a mention that is not an import.
    if is_writer(doc) and (
        facts.calls("run_text_analytics")
        or facts.imports_module("writeragent.scripting.text_analytics")
    ):
        call_spec = facts.first_run_spec("run_text_analytics") or {}
        # topics/sentiment return list[str]. Do not str() that list.
        text, document_context = resolve_text_analytics_document_inputs(doc, call_spec.get("helper"))
        bindings = {"text": text, "document_context": document_context}

    try:
        rps_sid = rps_session_id(doc)
        ensure_python_session_cleared_on_unload(doc, rps_sid)
    except Exception as e:
        log.exception("prepare Run Python Script failed")
        return EarlyOutcome(outcome=rps_error_outcome(str(e), t0=t0, traceback=exception_traceback(e)))

    return PreparedScript(
        ctx=ctx,
        doc=doc,
        code=code,
        t0=t0,
        bindings=bindings,
        py_data=py_data,
        session_id=rps_sid,
        script_session_id=pin_token,
    )


def _run_prepared_rps(
    prepared: PreparedRun,
    *,
    cancel: SendCancellation | None = None,
) -> dict[str, Any]:
    """Blocking venv IPC. Callers must not touch the document model here.

    *cancel* is the dialog's Stop scope; the worker read loop maps a triggered
    scope to response code ``CANCELLED``.
    """
    if isinstance(prepared, PreparedVision):
        # run_and_insert_vision_for_selection safely marshals document operations to the main thread
        # while keeping the OCR wait, which can take minutes, on this background thread.
        found: list[tuple[str, Any | None]] = []
        result = run_and_insert_vision_for_selection(
            prepared.ctx,
            prepared.doc,
            helper=prepared.helper_name,
            params=prepared.params,
            insert_into_document=False,
            cancel=cancel,
            on_discovered=found.extend,
        )

        return {"status": "ok", "vision_selection_result": result, "vision_graphics": found}

    return run_code_in_user_venv(
        prepared.code,
        data=prepared.py_data,
        bindings=prepared.bindings,
        session_id=prepared.session_id,
        script_session_id=prepared.script_session_id,
        cancel=cancel,
    )


def _finish_vision_execution(prepared: PreparedVision, response: dict[str, Any]) -> dict[str, Any]:
    """Main-thread result insert for vision helpers."""
    t0 = prepared.t0
    result = response.get("vision_selection_result") or {}

    outcomes: list[VisionInsertOutcome] = []
    if not is_draw(prepared.doc):
        # Perform UNO document mutations on main thread
        indiv_results = result.get("individual_results", [])
        graphics = response["vision_graphics"]
        try:
            outcomes = [insert_vision_item(prepared.ctx, prepared.doc, indiv_res, prepared.params, graphics) for indiv_res in indiv_results]
        except Exception as e:
            reraise_if_disposed(e)
            return rps_insert_failed_outcome(e, t0=t0)

    note = source_image_note(outcomes)

    # A stop after image N keeps results 1..N (inserted above) and reports the run as stopped.
    if result.get("stopped") or result.get("code") == "USER_STOPPED":
        outcome = rps_stopped_outcome(t0=t0)
        if note:
            outcome["message"] = f"{outcome['message']} {note}"
        return outcome
    # A multi-image vision run that fails on image N must still insert results 1..N-1.
    if result.get("status") == "error":
        return rps_error_outcome(vision_dialog_error_message(result, note), t0=t0)

    helper_name = prepared.helper_name
    formatted_time = format_elapsed_time(time.perf_counter() - t0)
    count = int(result.get("images_processed") or 0)
    inserted = any(o != "empty" for o in outcomes)
    has_text = any(ocr_found_content(r) for r in result.get("individual_results", []))
    if count > 1:
        if inserted:
            status_ok = _("Vision '{helper}' completed. Inserted formatted HTML for {count} images. (took {time})").format(
                helper=helper_name, count=count, time=formatted_time
            )
        elif has_text:
            status_ok = _(
                "Vision '{helper}' completed for {count} images. Text returned only (not inserted). (took {time})"
            ).format(helper=helper_name, count=count, time=formatted_time)
        else:
            status_ok = _(
                "Vision '{helper}' completed for {count} images. No text detected. (took {time})"
            ).format(helper=helper_name, count=count, time=formatted_time)
    elif inserted:
        status_ok = _("Vision '{helper}' completed. Inserted formatted HTML. (took {time})").format(
            helper=helper_name, time=formatted_time
        )
    elif has_text:
        status_ok = _("Vision '{helper}' completed. Text returned only (not inserted). (took {time})").format(
            helper=helper_name, time=formatted_time
        )
    else:
        status_ok = _("Vision '{helper}' completed. No text detected. (took {time})").format(
            helper=helper_name, time=formatted_time
        )
    if inserted and note:
        status_ok += " " + note
    return rps_ok_outcome(status_ok, result=result, stdout=None)


def try_rps_post_venv(
    spec: DomainWiring,
    *,
    ctx: Any,
    doc: Any,
    result_data: Any,
    t0: float,
    stdout: str | None,
    code: str | None = None,
) -> dict[str, Any] | None:
    """Route a generic venv result through domain is_result + insert, or None."""
    if spec.post_venv_calc_only and not is_calc(doc):
        return None
    if not spec.is_result(result_data):
        return None
    insert_kwargs: dict[str, Any] = {}
    if code:
        insert_kwargs = spec.insert_kwargs(ctx, code)
    try:
        insert_outcome = spec.insert(ctx, doc, result_data, **insert_kwargs)
    except Exception as e:
        reraise_if_disposed(e)
        return rps_insert_failed_outcome(e, t0=t0)

    return spec.format_ok(result=result_data, t0=t0, insert_outcome=insert_outcome, stdout=stdout)


def _finish_script_execution(prepared: PreparedScript, response: dict[str, Any]) -> dict[str, Any]:
    """Main-thread result insert for general Python scripts."""
    ctx = prepared.ctx
    doc = prepared.doc
    code = prepared.code
    t0 = prepared.t0
    elapsed = time.perf_counter() - t0
    formatted_time = format_elapsed_time(elapsed)

    if response.get("status") != "ok":
        if response.get("code") == "CANCELLED":
            log.info("Python script stopped by user")
            return rps_stopped_outcome(t0=t0)
        error_msg = response.get("message", _("Unknown error"))
        log.error("Python script failed: %s", error_msg)
        return rps_error_outcome(str(error_msg), t0=t0)

    result_data = response.get("result")
    stdout = response.get("stdout")

    if result_data is None and not stdout:
        return rps_ok_outcome(
            _("Script executed successfully, but returned no result and produced no output. (took {time})").format(time=formatted_time),
            result=result_data,
            stdout=stdout,
            no_output=True,
        )

    # A stdout-only run (result_data is None) has nothing to insert and reports through the ok outcome below.
    if doc and result_data is not None:
        try:
            # Domain-shaped results from generic venv execution (ordered registry).
            for spec in get_post_venv_domains():
                # Viz domain result first; raw matplotlib envelope is the plot fallback.
                post = try_rps_post_venv(spec, ctx=ctx, doc=doc, result_data=result_data, t0=t0, stdout=stdout, code=code)
                if post is not None:
                    return post
                if spec.id == "viz" and try_insert_plot_result(ctx, doc, result_data):
                    return plot_insert_ok_outcome(helper="", title="Plot", t0=t0, stdout=stdout, result=result_data)

            if is_shape_tool_status_result(result_data):
                log.debug("Skipping result insert for shape tool status dict (keys=%s)", sorted(result_data.keys()))
            elif is_calc(doc):
                insert_result_into_calc(doc, ctx, result_data)
            elif is_writer(doc):
                formatted = format_result_for_writer(result_data)
                if formatted:
                    run_writer_mutation_with_optional_review(doc, ctx, lambda: insert_content_at_position(doc, ctx, formatted, "selection"))
            elif is_draw(doc):
                msgbox(ctx, _("Info"), _("Result insertion into Draw/Impress is not yet supported. PRs welcome!"))
            else:
                return rps_error_outcome(_("Unsupported document type for result insertion."), t0=t0)
        except Exception as e:
            reraise_if_disposed(e)
            # rps_insert_failed_outcome logs failure detail for the debug log as well as the dialog message.
            return rps_insert_failed_outcome(e, t0=t0)

    if stdout:
        log.info("Python script stdout: %s", stdout)

    return rps_ok_outcome(
        _("Script executed successfully. (took {time})").format(time=formatted_time),
        result=result_data,
        stdout=stdout,
    )


def _finish_rps_execution(prepared: PreparedRun, response: dict[str, Any]) -> dict[str, Any]:
    """Main-thread result insert. *response* is the venv worker payload."""
    if isinstance(prepared, PreparedVision):
        return _finish_vision_execution(prepared, response)
    return _finish_script_execution(prepared, response)


def start_native_script_run(
    ctx: Any,
    doc: Any,
    code: str,
    *,
    on_complete: Callable[[dict[str, Any]], None],
    data_range: str | None = None,
    cancel: SendCancellation | None = None,
) -> None:
    """Run a script without blocking the UNO event thread.

    The native Run button and Monaco Run both call this. The venv wait
    (``_run_prepared_rps``: worker spawn and the IPC round trip) must not run
    on the dialog dispatch thread or inside the editor save handler, or the
    native XDL dialog and LibreOffice freeze until the script finishes.
    ``data_range`` is the Monaco data-binding text; the native dialog leaves
    it empty and uses the current selection. Document prep and result insert
    stay on the main thread (``main.call``). Only the venv IPC
    wait runs in the background. ``on_complete`` is posted back to the main
    thread. After the worker is scheduled, ``on_complete`` is called exactly
    once on the main thread. Stop sets ``cancel``; the worker holding the pipe
    lease decides whether the run ends ``CANCELLED`` or with its result, and
    ``on_complete`` still fires exactly once.
    """
    def _native_script_run_worker() -> None:
        pin_token = pin_script_document(doc)
        try:
            try:
                prepared = main.call(
                    _prepare_rps_execution, ctx, doc, code, data_range=data_range, pin_token=pin_token
                )
                if isinstance(prepared, EarlyOutcome):
                    main.post(on_complete, prepared.outcome)
                    return
                try:
                    response = _run_prepared_rps(prepared, cancel=cancel)
                except Exception as exc:
                    log.exception("native script run failed")
                    main.post(
                        on_complete, rps_error_outcome(str(exc), t0=prepared.t0, traceback=exception_traceback(exc))
                    )
                    return
                outcome = main.call(_finish_rps_execution, prepared, response)
                main.post(on_complete, outcome)
            except Exception as exc:
                log.exception("native script run failed")
                main.post(on_complete, rps_error_outcome(str(exc), t0=None, traceback=exception_traceback(exc)))
        finally:
            release_script_document(pin_token)

    run_in_background(_native_script_run_worker, name="native-run-python-script", dedicated=True)


def _monaco_editor_run_payload(
    outcome: dict[str, Any], run_ok_text: str, code: str = "", *, persisted: bool = True
) -> dict[str, Any]:
    """Map a native-run outcome to the Monaco saved or error frame.

    When *persisted* is False (unnamed script, read-only template, or missing sample — see
    ``run_skips_script_save``), omit nothing from execution status but tag ``persisted: False``
    so the shell keeps the buffer dirty; other ``on_save`` callers omit the key and default to
    persisted.
    """
    if not outcome.get("ok"):
        message = outcome.get("message") or _("Unknown error")
        traceback_text = outcome.get("traceback") or None
        payload: dict[str, Any] = {
            "type": "error",
            "message": message,
            "markers": editor_error_markers(message, traceback_text or "", code),
        }
        if traceback_text:
            payload["traceback"] = traceback_text
        return payload
    status = outcome.get("status_ok_text") or run_ok_text
    stdout = outcome.get("stdout")
    if isinstance(stdout, str) and stdout.strip():
        status = _("{status} ({count} line(s) printed.)").format(status=status, count=len(stdout.splitlines()))
    result: dict[str, Any] = {"type": "saved", "ok": True, "status_ok_text": status, "markers": []}
    if not persisted:
        result["persisted"] = False
    return result


def _run_python_monaco(ctx: Any, doc: Any, *, initial_code: str, selected_script_name: str, exe: str) -> bool:
    """Open Monaco for Run Python Script. Return True when the editor session started."""
    run_ok_text = _("Script executed successfully.")
    save_ok_text = _("Script saved.")
    initial_binding = ""
    if is_calc(doc):
        initial_binding = calc_selection_to_a1(doc) or ""
    show_binding = ScriptFacts.from_source(initial_code).needs_data_binding(doc=doc)
    session_doc_url = document_scripts_identity(doc)
    # The one document key: the run flag below and the editor session's target both use it.
    # It needs no fallback: LibreOffice gives every document model a RuntimeUID when it is constructed
    # (IMPL_SfxBaseModel_DataContainer, sfx2/source/doc/sfxbasemodel.cxx), so only test doubles have an
    # empty one, and those share one key.
    doc_uid = get_runtime_uid(doc)

    def on_save(
        code: str,
        _save_as_plain: bool,
        data_binding: str | None = None,
        action: str = "run",
        script_name: str | None = None,
    ) -> dict[str, Any] | DeferredEditorResult:
        # Per-document _monaco_run_in_flight blocks overlapping Run actions so two menu opens cannot insert concurrently.
        if action != "save" and doc_uid in _monaco_run_in_flight:
            return {"type": "error", "message": _("A script is already running.")}
        # The page always sends script_name in Run Script mode; only direct save frames without it reach the config fallback (tests today).
        if script_name is None:
            name_config_key = resolve_run_script_name_config_key(doc)
            last_name = str(get_config(name_config_key) or "").strip()
        else:
            last_name = script_name.strip()
        persisted = False
        if not last_name:
            if action == "save":
                # Save with no selected script returns an error so dirty buffer is not cleared without writing a file.
                return {"type": "error", "message": _("No script is selected. Use New or Save As to keep this code.")}
        else:
            err = save_selected_script(
                doc,
                last_name,
                code,
                allow_builtin_skip=(action != "save"),
                only_if_changed=(action != "save"),
                session_doc_url=session_doc_url,
            )
            if err:
                return {"type": "error", "message": err}
            # Run reports persisted=False when it skipped the write (read-only template
            # or missing sample) so the editor keeps the buffer dirty; Calc/LaTeX
            # on_save frames omit the key and default to persisted.
            persisted = not run_skips_script_save(last_name)
        if action == "save":
            return {"type": "saved", "ok": True, "status_ok_text": save_ok_text}
        # The pipe reader marshals on_save onto the UI thread and blocks until
        # it returns, so waiting on the venv here would freeze LibreOffice.
        # The library write above stays on the UI thread; the run goes through
        # start_native_script_run (the native Run button's prepare/finish split),
        # and the Monaco frame is delivered when that run finishes.
        _monaco_run_in_flight.add(doc_uid)
        cancel = SendCancellation()

        def _start(deliver: Callable[[dict[str, Any]], None]) -> None:
            def _on_complete(outcome: dict[str, Any]) -> None:
                _monaco_run_in_flight.discard(doc_uid)
                deliver(_monaco_editor_run_payload(outcome, run_ok_text, code, persisted=persisted))

            try:
                start_native_script_run(
                    ctx, doc, code, data_range=data_binding, on_complete=_on_complete, cancel=cancel
                )
            except Exception:
                _monaco_run_in_flight.discard(doc_uid)
                raise

        return DeferredEditorResult(_start, stop=cancel.cancel, stored_name=last_name if persisted else "")

    load_msg: dict[str, Any] = {
        "type": "load",
        "mode": "run_script",
        "language": "python",
        "code": initial_code,
        "selected_script_name": selected_script_name,
        "title": _("Run Python Script"),
        "run_label": _("Run"),
        "save_label": _("Save"),
        "close_label": _("Close"),
        "show_plain_text": False,
        "show_data_binding": show_binding,
        "data_binding": initial_binding,
        "data_binding_title": _("Select data range or enter A1 address (injected as data)."),
        "status_ok_text": run_ok_text,
        "saved_ok_text": save_ok_text,
        "run_script_doc": doc,
        "script_name": selected_script_name,
        "doc_url": session_doc_url,
        "doc_uid": doc_uid,
        "resource": "run_script",
    }
    return launch_monaco_editor(ctx, exe=exe, load_message=load_msg, on_save=on_save)


def _report_run_python_open_failed(ctx: Any, reason: str, *, detail: str | None = None, exc: BaseException | None = None) -> None:
    message = failure_message(reason, detail=detail, exc=exc)
    msgbox_with_report(ctx, _("Error"), message, reportable=True, report_title="Run Python Script failed to open", report_extra=message if exc is None else exception_traceback(exc))


def run_python_dialog(uno_ctx: Any = None) -> None:
    """Entry point for the 'Run Python Script...' menu command."""
    if uno_ctx is None:
        uno_ctx = get_ctx()

    exe, monaco_expected = monaco_editor_available()

    try:
        desktop = get_desktop(uno_ctx)
        doc = desktop.getCurrentComponent()

        last_name, initial_code = resolve_run_script_selection(
            doc, build_xdl_script_picker_state(doc, get_user_scripts())
        )

        user_alerted = False
        if monaco_expected and exe:
            monaco_launch_ok = False
            try:
                # launch_monaco_editor confirms or flushes a dirty buffer
                # (calc cell, this script, init script, or LaTeX) before it
                # replaces the window. Cancel and a queued save both return
                # True so the native dialog stays closed.
                monaco_launch_ok = _run_python_monaco(uno_ctx, doc, initial_code=initial_code, selected_script_name=last_name, exe=exe)
            except Exception as exc:
                log.exception("run_python_dialog: editor path raised; trying native dialog")
                _report_run_python_open_failed(uno_ctx, _("Run Python Script failed to open the editor."), exc=exc)
                user_alerted = True
            else:
                if monaco_launch_ok:
                    return
                # launch_monaco_editor already reported spawn/ready/IPC failures.
                user_alerted = True

        opened, native_detail = show_python_input_dialog(uno_ctx, doc=doc)
        if opened:
            return

        log.error("run_python_dialog: native script dialog failed to open")
        if not user_alerted:
            _report_run_python_open_failed(uno_ctx, _("Could not open the built-in script dialog."), detail=native_detail)
    except Exception as exc:
        # Always report open failures so users see an error when Monaco is off and the native dialog path breaks.
        log.exception("run_python_dialog failed")
        _report_run_python_open_failed(uno_ctx, _("An unexpected error occurred while opening Run Python Script."), exc=exc)
