# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Real-mouse random click fuzzer for the Writer + Calc chat sidebars.

Runs under ``--user-profile`` on ``mock_llm_harness.py`` (only when explicitly
named in CLI filters; ``make test-mock-sidebar`` skips it). Driven by
``make sidebar-fuzz`` inside an isolated Xvfb + openbox + dbus session.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import threading
import time
import unittest
from typing import Any

from com.sun.star.beans import PropertyValue

from plugin.chatbot.dialogs import set_control_text
from plugin.chatbot.history_db import get_chat_history
from plugin.chatbot.sidebar_test_hooks import (
    adopt_chat_sidebar,
    chat_dialog_controls,
    close_component,
    control_enabled,
    desktop_from_ctx,
    ensure_sidebar_chat_mode,
    find_calc_component,
)
from plugin.framework.config import init_config, user_config_dir
from plugin.testing_runner import native_test, setup, teardown
from scripts.mock_llm_server import Completion, MOCK_MODEL_ID, MockLLMConfig
from scripts.sidebar_fuzz import read_debug_log_since, save_failure_artifact
from tests.chatbot.mock_llm_harness import (
    find_open_writer,
    open_calc_for_dual_sidebar,
    start_mock_sidebar_session,
    stop_mock_sidebar_session,
)
from tests.chatbot.sidebar_click_checks import (
    REST_TIMEOUT_SEC,
    VALID_IDLE_LABELS,
    check_session,
    extract_question_and_round,
    parse_question_id,
    plan_reply,
    plan_session,
    summarize_messages_for_record,
)

# Side-by-side layout on the 2200x1050 Xvfb screen, leaving room for openbox title bars.
_WRITER_RECT = (0, 0, 1100, 1020)
_CALC_RECT = (1100, 0, 1100, 1020)
_POSSIZE_ALL = 15
_CALIBRATION_OFFSETS = (21, 0, 24, 18, 27, 15, 30, 12, 33, 36, 6, -21)
_CALIBRATION_EDGE_INSET = 4
_SEND_CONFIRM_TIMEOUT_SEC = 10.0
_MAX_DEBUG_ERROR_LINES = 6

_session: Any = None
_writer_doc: Any = None
_calc_doc: Any = None
_writer_controls: dict[str, Any] | None = None
_calc_controls: dict[str, Any] | None = None
_y_offset: int = 21


def _require_env() -> None:
    if os.environ.get("WRITERAGENT_UNO_USER_PROFILE") != "1":
        raise unittest.SkipTest("use make sidebar-fuzz or testing_runner --user-profile")
    if shutil.which("xdotool") is None:
        raise unittest.SkipTest("xdotool is required for real-mouse sidebar clicks")


def _position_window(doc: Any, rect: tuple[int, int, int, int]) -> None:
    """Unmaximize *doc*'s container window and place it at *rect*."""
    frame = doc.getCurrentController().getFrame()
    win = frame.getContainerWindow()
    win.IsMaximized = False
    win.setPosSize(rect[0], rect[1], rect[2], rect[3], _POSSIZE_ALL)


def _bring_to_front(ctx: Any, doc: Any) -> None:
    frame = doc.getCurrentController().getFrame()
    frame.getContainerWindow().toFront()
    desktop_from_ctx(ctx).setActiveFrame(frame)


def _control_screen_rect(ctrl: Any) -> tuple[int, int, int, int]:
    """Return ``(x, y, width, height)`` of a UNO control via XAccessibleComponent."""
    acc = ctrl.getAccessibleContext()
    if acc is None:
        raise RuntimeError("control has no accessible context")
    loc = acc.getLocationOnScreen()
    size = acc.getSize()
    return int(loc.X), int(loc.Y), max(1, int(size.Width)), max(1, int(size.Height))


def _control_screen_center(ctrl: Any, y_offset: int) -> tuple[int, int]:
    x, y, w, h = _control_screen_rect(ctrl)
    return x + w // 2, y + h // 2 + y_offset


def _xdotool(*args: str) -> None:
    subprocess.run(["xdotool", *args], check=True, timeout=15)


def _click_point(x: int, y: int) -> None:
    _xdotool("mousemove", "--sync", str(x), str(y), "click", "1")


def _click_control(ctrl: Any, y_offset: int) -> None:
    x, y = _control_screen_center(ctrl, y_offset)
    _click_point(x, y)


def _control_text(ctrl: Any) -> str:
    if ctrl is None:
        return ""
    if hasattr(ctrl, "getText"):
        return str(ctrl.getText() or "")
    model = ctrl.getModel()
    return str(getattr(model, "Text", "") or "")


def _button_label(ctrl: Any) -> str:
    if ctrl is None:
        return ""
    return str(getattr(ctrl.getModel(), "Label", "") or "")


def _stop_enabled(controls: dict[str, Any] | None) -> bool:
    if not controls:
        return False
    return control_enabled(controls.get("stop")) is True


def _is_at_rest(controls: dict[str, Any] | None) -> bool:
    if not controls:
        return False
    return (not _stop_enabled(controls)) and (_button_label(controls.get("send")) in VALID_IDLE_LABELS)


def _shown_text(controls: dict[str, Any] | None) -> str:
    if not controls:
        return ""
    for name in ("response_rich", "response"):
        ctrl = controls.get(name)
        if ctrl is not None:
            text = _control_text(ctrl)
            if text:
                return text
    return ""


def _select_mock_model(controls: dict[str, Any] | None) -> None:
    if controls and "model_selector" in controls:
        set_control_text(controls["model_selector"], MOCK_MODEL_ID)


def _probe_ask_click(query: Any, x: int, y: int) -> bool:
    """Click ``(x, y)``, type one letter, and return True if it lands in *query*."""
    set_control_text(query, "")
    time.sleep(0.05)
    _click_point(x, y)
    _xdotool("type", "--delay", "20", "--clearmodifiers", "z")
    deadline = time.monotonic() + 0.35
    while time.monotonic() < deadline:
        if "z" in _control_text(query):
            _xdotool("key", "--clearmodifiers", "ctrl+a", "BackSpace")
            set_control_text(query, "")
            return True
        time.sleep(0.05)
    return False


def _calibrate_y_offset(controls: dict[str, Any]) -> int:
    """Measure the X11 title-bar offset by probing both top and bottom edges of Ask."""
    query = controls["query"]
    x, y, w, h = _control_screen_rect(query)
    cx = x + w // 2
    inset = min(_CALIBRATION_EDGE_INSET, max(0, (h - 1) // 2))
    top_y = y + inset
    bottom_y = y + h - 1 - inset
    for dy in _CALIBRATION_OFFSETS:
        if _probe_ask_click(query, cx, top_y + dy) and _probe_ask_click(query, cx, bottom_y + dy):
            return dy
    raise RuntimeError("Could not calibrate Ask box y-offset with xdotool (top and bottom edge probe failed)")


def _reset_writer_doc(doc: Any) -> None:
    cursor = doc.getText().createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    cursor.setString("Session start.")


def _reset_calc_doc(doc: Any) -> None:
    sheet = doc.getSheets().getByIndex(0)
    cell_range = sheet.getCellRangeByPosition(0, 0, 5, 29)
    # CellFlags: VALUE(1) | DATETIME(2) | STRING(4) | FORMULA(16) = 23.
    cell_range.clearContents(23)


def _writer_doc_text(doc: Any) -> str:
    return str(doc.getText().getString() or "")


def _calc_doc_text(doc: Any) -> str:
    sheet = doc.getSheets().getByIndex(0)
    data = sheet.getCellRangeByPosition(0, 0, 5, 29).getDataArray()
    vals: list[str] = []
    for row in data:
        for cell in row:
            text = str(cell or "").strip()
            if text:
                vals.append(text)
    return "\n".join(vals)


def _doc_session_id(doc: Any) -> str:
    props = doc.getDocumentProperties().getUserDefinedProperties()
    if props.getPropertySetInfo().hasPropertyByName("WriterAgentSessionID"):
        return str(props.getPropertyValue("WriterAgentSessionID") or "")
    return ""


def _read_stored_rows(session_id: str) -> list[dict[str, Any]]:
    """Read persisted history rows for *session_id* from the isolated profile's DB."""
    if not session_id:
        return []
    db_path = Path(user_config_dir()) / "writeragent_history.db"
    if db_path.is_file():
        rows: list[dict[str, Any]] = []
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cursor = conn.execute(
                "SELECT message FROM message_store WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            )
            for (raw,) in cursor.fetchall():
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    rows.append(parsed)
            return rows
        finally:
            conn.close()
    return list(get_chat_history(session_id).get_messages())


def _debug_log_path() -> Path:
    return Path(user_config_dir()) / "writeragent_debug.log"


def _debug_log_size() -> int:
    try:
        return _debug_log_path().stat().st_size
    except OSError:
        return 0


def _debug_log_error_lines(log_slice: str) -> list[str]:
    hits = [
        line.strip()
        for line in log_slice.splitlines()
        if any(marker in line for marker in (" ERROR ", "Traceback", "CRITICAL"))
    ]
    return hits[-_MAX_DEBUG_ERROR_LINES:]


def _open_and_adopt_calc(
    ctx: Any, writer_doc: Any, fallback_writer_controls: dict[str, Any]
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """Open Calc, adopt its sidebar, and refresh Writer's controls in case its deck rebuilt."""
    calc = open_calc_for_dual_sidebar(ctx, timeout=25.0)
    if calc is None:
        raise RuntimeError("Failed to open Calc window")
    _position_window(calc, _CALC_RECT)
    controls, listener = adopt_chat_sidebar(ctx, calc, timeout=25.0)
    if not controls:
        raise RuntimeError("Calc chat sidebar controls did not appear")
    ensure_sidebar_chat_mode(controls, doc_type="calc", listener=listener)
    _select_mock_model(controls)
    refreshed_writer = chat_dialog_controls(ctx, writer_doc) or fallback_writer_controls
    return calc, controls, refreshed_writer


def _close_calc_via_uno(ctx: Any, calc_doc: Any, writer_doc: Any) -> None:
    """Close Calc with ``.uno:CloseDoc`` (no save prompt), then focus Writer."""
    calc_frame = calc_doc.getCurrentController().getFrame()
    smgr = ctx.getServiceManager()
    helper = smgr.createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    prop = PropertyValue()
    prop.Name = "saveChanges"
    prop.Value = False
    helper.executeDispatch(calc_frame, ".uno:CloseDoc", "", 0, (prop,))

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and find_calc_component(ctx) is not None:
        time.sleep(0.1)

    # Bring Writer to the front so the next OPEN_CALC has a live frame to dispatch from.
    _bring_to_front(ctx, writer_doc)
    time.sleep(0.2)


def _clear_both_sidebars(writer_controls: dict[str, Any], calc_controls: dict[str, Any], y_offset: int) -> None:
    for controls in (writer_controls, calc_controls):
        if "clear" in controls:
            _click_control(controls["clear"], y_offset)
            time.sleep(0.15)


def _ask_question(controls: dict[str, Any], question: str, y_offset: int) -> None:
    """Click Ask, type *question*, wait for Send to arm, and click Send with xdotool."""
    query = controls["query"]
    send = controls["send"]
    _click_control(query, y_offset)
    _xdotool("key", "--clearmodifiers", "ctrl+a", "BackSpace")
    _xdotool("type", "--delay", "10", "--clearmodifiers", question)

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if _button_label(send) == "Send" and question in _control_text(query):
            break
        time.sleep(0.05)
    _click_control(send, y_offset)


def _wait_both_at_rest(
    controls_by_doc: dict[str, dict[str, Any]],
    *,
    timeout: float = REST_TIMEOUT_SEC,
    already_hung: dict[str, float] | None = None,
) -> dict[str, tuple[bool, float]]:
    hung = already_hung or {}
    t0 = time.monotonic()
    deadline = t0 + max(0.0, timeout)
    settled: dict[str, float] = {}
    pending = [doc for doc in controls_by_doc if doc not in hung]
    while pending and time.monotonic() <= deadline:
        for doc in list(pending):
            if _is_at_rest(controls_by_doc[doc]):
                settled[doc] = round(time.monotonic() - t0, 3)
                pending.remove(doc)
        if not pending:
            break
        time.sleep(0.15)
    elapsed = round(time.monotonic() - t0, 3)
    out: dict[str, tuple[bool, float]] = {}
    for doc in controls_by_doc:
        if doc in hung:
            out[doc] = (False, hung[doc])
        elif doc in settled:
            out[doc] = (True, settled[doc])
        else:
            out[doc] = (False, elapsed)
    return out


def _infer_request_doc(payload: dict[str, Any], question: str) -> str:
    tools: set[str] = set()
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            tools.add(str(fn["name"]))
    if "apply_content" in tools:
        return "W"
    if "write_range" in tools or "get_sheet_summary" in tools:
        return "C"
    parsed = parse_question_id(question)
    return parsed[0] if parsed is not None else "W"


def _install_session_hook(
    config: MockLLMConfig,
    seed: int,
    session_t0: float,
    requests_out: list[dict[str, Any]],
    req_lock: threading.Lock,
) -> None:
    def _decide(payload: dict[str, Any], _cfg: MockLLMConfig) -> Completion | None:
        raw_msgs = payload.get("messages")
        if not isinstance(raw_msgs, list):
            return None
        msgs = [m for m in raw_msgs if isinstance(m, dict)]
        question, round_idx = extract_question_and_round(msgs)
        if question is None:
            return None
        doc = _infer_request_doc(payload, question)
        reply = plan_reply(seed, question, round_idx)
        t_rec = round(time.monotonic() - session_t0, 4)

        tc_records: list[dict[str, Any]] = [
            {
                "name": tc["name"],
                "edit_id": tc["edit_id"],
                "cell": tc["cell"],
                "complete": False,
                "t_complete": None,
            }
            for tc in reply["tool_calls"]
        ]
        req_entry: dict[str, Any] = {
            "doc": doc,
            "question": question,
            "round": round_idx,
            "t_received": t_rec,
            "t_done": None,
            "messages": summarize_messages_for_record(msgs),
            "planned_pieces": list(reply["planned_pieces"]),
            "tool_calls": tc_records,
            "broke_off": bool(reply["breaks_off"]),
        }
        with req_lock:
            requests_out.append(req_entry)

        def _on_stream_end(_written: int, completed: bool) -> None:
            t_done = round(time.monotonic() - session_t0, 4)
            with req_lock:
                req_entry["t_done"] = t_done
                if completed:
                    for tc_rec in tc_records:
                        tc_rec["complete"] = True
                        tc_rec["t_complete"] = t_done

        tool_calls = reply["tool_calls"]
        first_name = tool_calls[0]["name"] if tool_calls else None
        first_args = tool_calls[0]["args"] if tool_calls else None
        extra_calls = [(tc["name"], tc["args"]) for tc in tool_calls[1:]]

        return Completion(
            content_pieces=reply["content_pieces"],
            reasoning_pieces=reply["reasoning_pieces"] or None,
            tool_name=first_name,
            tool_args=first_args,
            extra_tool_calls=extra_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            hang=bool(reply["breaks_off"]),
            hang_after_chunks=reply["hang_after_chunks"],
            on_stream_end=_on_stream_end,
        )

    config.decide_hook = _decide


def _write_state(state_file: Path | None, payload: dict[str, Any]) -> None:
    if state_file is None:
        return
    tmp = state_file.with_suffix(state_file.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, state_file)


def _run_one_session(ctx: Any, seed: int, out_dir: Path) -> tuple[list[str], bool, float, Path | None]:
    """Run one deterministic click session. Returns ``(problems, hung, elapsed_s, fail_path)``."""
    global _calc_doc, _calc_controls, _writer_controls
    assert _session is not None
    assert _writer_doc is not None and _writer_controls is not None
    assert _calc_doc is not None and _calc_controls is not None

    plan = plan_session(seed)
    _reset_writer_doc(_writer_doc)
    _reset_calc_doc(_calc_doc)
    _clear_both_sidebars(_writer_controls, _calc_controls, _y_offset)
    _wait_both_at_rest({"W": _writer_controls, "C": _calc_controls}, timeout=15.0)

    debug_offset = _debug_log_size()
    session_t0 = time.monotonic()
    actions: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    req_lock = threading.Lock()
    _install_session_hook(_session.config, seed, session_t0, requests, req_lock)

    active_docs: list[str] = list(plan["active_docs"])
    doc_plans: dict[str, dict[str, Any]] = plan["doc_plans"]
    controls_by_doc: dict[str, dict[str, Any]] = {"W": _writer_controls, "C": _calc_controls}

    q_index: dict[str, int] = {d: 0 for d in active_docs}
    waiting_idle: dict[str, bool] = {d: False for d in active_docs}
    current_q: dict[str, str] = {d: "" for d in active_docs}
    ask_started_at: dict[str, float | None] = {d: None for d in active_docs}
    ask_action_ref: dict[str, dict[str, Any] | None] = {d: None for d in active_docs}
    canceled_current: dict[str, bool] = {d: False for d in active_docs}
    followup_due: dict[str, float | None] = {d: None for d in active_docs}
    second_stop_due: dict[str, float | None] = {d: None for d in active_docs}
    hung_docs: dict[str, float] = {}

    close_calc_due: float | None = (
        session_t0 + float(plan["close_calc_after_s"]) if plan["close_calc"] else None
    )
    calc_closed = False

    def _question_reached_model(doc: str, q_tag: str) -> bool:
        with req_lock:
            return any(r["doc"] == doc and r["question"] == q_tag for r in requests)

    def _ask_confirmed(doc: str, now: float) -> bool:
        if not waiting_idle[doc]:
            return True
        if canceled_current[doc] or _question_reached_model(doc, current_q[doc]):
            return True
        started = ask_started_at[doc]
        if started is not None and (now - started) >= _SEND_CONFIRM_TIMEOUT_SEC:
            ref = ask_action_ref[doc]
            if ref is not None:
                ref["sent"] = False
            return True
        return False

    try:
        while True:
            now = time.monotonic()

            if close_calc_due is not None and now >= close_calc_due:
                close_calc_due = None
                actions.append({"kind": "close_calc", "doc": "C", "t": round(now - session_t0, 4)})
                _close_calc_via_uno(ctx, _calc_doc, _writer_doc)
                calc_closed = True
                _calc_doc, _calc_controls, _writer_controls = _open_and_adopt_calc(
                    ctx, _writer_doc, _writer_controls
                )
                controls_by_doc["C"] = _calc_controls
                controls_by_doc["W"] = _writer_controls

            all_done = close_calc_due is None
            loop_hung = False
            for doc in active_docs:
                if doc == "C" and calc_closed:
                    continue
                dp = doc_plans[doc]
                ctrls = controls_by_doc[doc]

                due = followup_due[doc]
                if due is not None:
                    all_done = False
                    if now >= due:
                        followup_due[doc] = None
                        kind = dp["followup"]
                        if kind == "stop":
                            enabled_before = _stop_enabled(ctrls)
                            t_click = round(time.monotonic() - session_t0, 4)
                            _click_control(ctrls["stop"], _y_offset)
                            canceled_current[doc] = True
                            actions.append(
                                {
                                    "kind": "stop",
                                    "doc": doc,
                                    "t": t_click,
                                    "stop_enabled_before": enabled_before,
                                    "question": current_q[doc],
                                }
                            )
                            if dp["double_stop"]:
                                second_stop_due[doc] = time.monotonic() + float(dp["second_stop_gap_s"])
                        elif kind == "clear":
                            t_click = round(time.monotonic() - session_t0, 4)
                            _click_control(ctrls["clear"], _y_offset)
                            canceled_current[doc] = True
                            actions.append({"kind": "clear", "doc": doc, "t": t_click})

                due2 = second_stop_due[doc]
                if due2 is not None:
                    all_done = False
                    if now >= due2:
                        second_stop_due[doc] = None
                        enabled_before = _stop_enabled(ctrls)
                        t_click = round(time.monotonic() - session_t0, 4)
                        _click_control(ctrls["stop"], _y_offset)
                        canceled_current[doc] = True
                        actions.append(
                            {
                                "kind": "stop",
                                "doc": doc,
                                "t": t_click,
                                "stop_enabled_before": enabled_before,
                                "question": current_q[doc],
                            }
                        )

                # Bound how long the click loop waits on a hung turn so check 1 captures the full record.
                started = ask_started_at[doc]
                if waiting_idle[doc] and started is not None and (now - started) >= REST_TIMEOUT_SEC:
                    if not _is_at_rest(ctrls):
                        hung_docs[doc] = round(now - started, 3)
                        loop_hung = True
                        break

                confirmed = _ask_confirmed(doc, now)
                questions: list[str] = dp["questions"]
                if q_index[doc] < len(questions):
                    all_done = False
                    if (not waiting_idle[doc]) or (confirmed and _is_at_rest(ctrls)):
                        q_text = questions[q_index[doc]]
                        _ask_question(ctrls, q_text, _y_offset)
                        t_now = time.monotonic()
                        ask_rec: dict[str, Any] = {
                            "kind": "ask",
                            "doc": doc,
                            "t": round(t_now - session_t0, 4),
                            "question": q_text,
                        }
                        actions.append(ask_rec)
                        current_q[doc] = q_text
                        ask_started_at[doc] = t_now
                        ask_action_ref[doc] = ask_rec
                        canceled_current[doc] = False
                        if q_index[doc] == dp["followup_q_index"] and dp["followup"] != "none":
                            followup_due[doc] = t_now + float(dp["followup_delay_s"])
                        q_index[doc] += 1
                        waiting_idle[doc] = True
                elif waiting_idle[doc] and not confirmed:
                    # Wait for the last question's Send click to reach the model (or Stop/Clear/timeout)
                    # before exiting to the final rest check.
                    all_done = False

            if loop_hung or all_done:
                break
            time.sleep(0.025)

        final_timeout = 0.0 if hung_docs else REST_TIMEOUT_SEC
        rest_map = _wait_both_at_rest(controls_by_doc, timeout=final_timeout, already_hung=hung_docs)
    finally:
        _session.config.decide_hook = None

    with req_lock:
        req_snapshot = list(requests)

    writer_at_rest, writer_wait = rest_map["W"]
    calc_at_rest, calc_wait = rest_map["C"]
    hung = not (writer_at_rest and calc_at_rest)

    final_state: dict[str, dict[str, Any]] = {
        "W": {
            "at_rest": writer_at_rest,
            "rest_wait_s": writer_wait,
            "stop_enabled": _stop_enabled(_writer_controls),
            "send_label": _button_label(_writer_controls.get("send")),
            "stored_rows": _read_stored_rows(_doc_session_id(_writer_doc)),
            "shown_text": _shown_text(_writer_controls),
            "doc_text": _writer_doc_text(_writer_doc),
            "closed": False,
        },
        "C": {
            "at_rest": calc_at_rest,
            "rest_wait_s": calc_wait,
            "stop_enabled": _stop_enabled(_calc_controls),
            "send_label": _button_label(_calc_controls.get("send")),
            "stored_rows": _read_stored_rows(_doc_session_id(_calc_doc)),
            "shown_text": _shown_text(_calc_controls),
            "doc_text": _calc_doc_text(_calc_doc),
            "closed": calc_closed,
        },
    }
    record: dict[str, Any] = {
        "seed": seed,
        "active_docs": active_docs,
        "actions": actions,
        "requests": req_snapshot,
        "final_state": final_state,
    }
    problems = check_session(record)
    elapsed = round(time.monotonic() - session_t0, 2)
    fail_path: Path | None = None
    if problems:
        debug_slice = read_debug_log_since(_debug_log_path(), debug_offset)
        fail_path = save_failure_artifact(
            out_dir,
            seed=seed,
            actions=record["actions"],
            problems=problems,
            debug_log=debug_slice,
            record=record,
        )
        err_lines = _debug_log_error_lines(debug_slice)
        err_note = f" debug_errors={len(err_lines)}" if err_lines else ""
        print(
            f"SIDEBAR_FUZZ seed={seed} docs={'+'.join(active_docs)} actions={len(actions)} "
            f"FAIL ({len(problems)} problems, {elapsed:.1f}s){err_note} -> {fail_path}",
            flush=True,
        )
        for line in err_lines:
            print(f"  debug_log: {line}", flush=True)
    else:
        print(
            f"SIDEBAR_FUZZ seed={seed} docs={'+'.join(active_docs)} actions={len(actions)} "
            f"OK ({elapsed:.1f}s)",
            flush=True,
        )
    return problems, hung, elapsed, fail_path


@setup
def _setup_sidebar_clicks(ctx: Any) -> None:
    global _session, _writer_doc, _calc_doc, _writer_controls, _calc_controls, _y_offset
    _require_env()
    init_config(ctx)
    _session = start_mock_sidebar_session(
        delay_ms=20,
        offline=True,
        extra_config={
            "chatbot.librarian_invoked": True,
            "chatbot.prompt_for_web_research": False,
            "chatbot.chat_enter_key_sends_message": False,
        },
    )

    writer = find_open_writer(ctx)
    if writer is None:
        writer = desktop_from_ctx(ctx).loadComponentFromURL("private:factory/swriter", "_default", 0, ())
        time.sleep(1.0)
    _writer_doc = writer
    _position_window(_writer_doc, _WRITER_RECT)
    _writer_controls, writer_listener = adopt_chat_sidebar(ctx, _writer_doc, timeout=25.0)
    if not _writer_controls:
        raise AssertionError("Writer chat sidebar controls not wired")
    ensure_sidebar_chat_mode(_writer_controls, doc_type="writer", listener=writer_listener)
    _select_mock_model(_writer_controls)

    _calc_doc, _calc_controls, _writer_controls = _open_and_adopt_calc(ctx, _writer_doc, _writer_controls)
    _y_offset = _calibrate_y_offset(_writer_controls)
    _reset_writer_doc(_writer_doc)
    _reset_calc_doc(_calc_doc)


@teardown
def _teardown_sidebar_clicks() -> None:
    global _session, _writer_doc, _calc_doc, _writer_controls, _calc_controls
    try:
        if _session is not None:
            _session.config.decide_hook = None
    finally:
        stop_mock_sidebar_session(_session)
        _session = None
    close_component(_calc_doc)
    _calc_doc = None
    _writer_doc = None
    _writer_controls = None
    _calc_controls = None


@native_test
def test_sidebar_clicks(ctx: Any) -> None:
    """Run one session directly, or loop sessions under ``make sidebar-fuzz``."""
    out_dir = Path(os.environ.get("WA_SIDEBAR_FUZZ_OUT_DIR") or "build/sidebar-fuzz")
    state_raw = os.environ.get("WA_SIDEBAR_FUZZ_STATE_FILE")
    state_file = Path(state_raw) if state_raw else None
    seed_raw = os.environ.get("WA_SIDEBAR_FUZZ_SEED")
    seed = int(seed_raw) if seed_raw else random.SystemRandom().randrange(1, 2**31)

    if state_file is None:
        problems, _hung, _elapsed, _fail_path = _run_one_session(ctx, seed, out_dir)
        assert not problems, f"seed={seed} failed: {problems}"
        return

    replay_tries = int(os.environ.get("WA_SIDEBAR_FUZZ_REPLAY_TRIES") or "0")
    deadline_raw = os.environ.get("WA_SIDEBAR_FUZZ_DEADLINE")
    deadline = float(deadline_raw) if deadline_raw else (time.time() + 120.0)
    start_try = int(os.environ.get("WA_SIDEBAR_FUZZ_START_TRY") or "0")

    current_seed = seed
    sessions_run = 0
    sessions_failed = 0
    tries_done = start_try
    needs_restart = False

    while True:
        if replay_tries > 0:
            if tries_done >= replay_tries:
                break
        elif sessions_run > 0 and time.time() >= deadline:
            break

        _write_state(
            state_file,
            {
                "status": "running",
                "seed": current_seed,
                "tries_done": tries_done,
                "sessions_run": sessions_run,
                "sessions_failed": sessions_failed,
                "debug_log_offset": _debug_log_size(),
                "needs_restart": False,
                "next_seed": current_seed if replay_tries > 0 else current_seed + 1,
            },
        )
        problems, hung, _elapsed, fail_path = _run_one_session(ctx, current_seed, out_dir)
        sessions_run += 1
        tries_done += 1
        if problems:
            sessions_failed += 1
        next_seed = current_seed if replay_tries > 0 else current_seed + 1
        needs_restart = hung
        _write_state(
            state_file,
            {
                "status": "done_session",
                "seed": current_seed,
                "tries_done": tries_done,
                "sessions_run": sessions_run,
                "sessions_failed": sessions_failed,
                "last_problems": problems,
                "last_fail_path": str(fail_path) if fail_path else None,
                "needs_restart": needs_restart,
                "next_seed": next_seed,
            },
        )
        if needs_restart:
            break
        current_seed = next_seed
