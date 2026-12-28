# SPDX-License-Identifier: GPL-3.0-or-later
"""Import-closure tests for plugin.scripting.session_manager."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import plugin.scripting.session_manager as session_manager


def test_session_manager_module_avoids_document_helpers_and_dialogs() -> None:
    """workbook_session_id is on the =PY() path; Reset Session may lazy-load dialogs."""
    tree = ast.parse(Path(session_manager.__file__).read_text(encoding="utf-8"))
    mods: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
        elif isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
    assert "plugin.doc.document_helpers" not in mods
    assert "plugin.calc.analyzer" not in mods
    assert "plugin.chatbot.dialogs" not in mods
    assert "plugin.scripting.venv_worker" not in mods
    assert "plugin.framework.doc_type" in mods
    assert "plugin.doc.udprops" in mods


def test_focused_calc_document_enumerates_when_nothing_focused() -> None:
    """When getCurrentComponent() is None (e.g. headless), fallback to getComponents enumeration."""

    ctx = MagicMock()
    mock_desktop = MagicMock()
    mock_desktop.getCurrentComponent.return_value = None

    mock_elem = MagicMock()
    mock_elem.getURL.return_value = "file:///test.ods"
    mock_elem.getSheets.return_value = MagicMock()

    mock_comps = MagicMock()
    mock_enum = MagicMock()
    mock_enum.hasMoreElements.side_effect = [True, False]
    mock_enum.nextElement.return_value = mock_elem
    mock_comps.createEnumeration.return_value = mock_enum
    mock_desktop.getComponents.return_value = mock_comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=mock_desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        doc = session_manager.focused_calc_document(ctx)
        assert doc is mock_elem


def test_workbook_session_id_with_explicit_doc() -> None:
    """Explicit doc argument avoids desktop lookups and works regardless of thread affinity."""

    mock_doc = MagicMock()
    mock_doc.getURL.return_value = "file:///custom_sheet.ods"

    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
    ):
        sid = session_manager.workbook_session_id(doc=mock_doc)
        assert sid == "calc:file:///custom_sheet.ods"


def test_workbook_session_id_without_doc_is_none() -> None:
    """No caller document means no shared session; the front window is not consulted."""

    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.get_desktop") as get_desktop,
    ):
        assert session_manager.workbook_session_id(doc=None) is None
    get_desktop.assert_not_called()


def test_reset_workbook_python_session_prefers_calc() -> None:
    """With no focused window, reset still prefers an open Calc workbook."""

    ctx = MagicMock()
    mock_calc = MagicMock()
    mock_writer = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, False]
    enum.nextElement.side_effect = [mock_calc, mock_writer]
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.return_value = comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", side_effect=lambda doc: doc is mock_calc),
        patch("plugin.scripting.session_manager.is_writer", side_effect=lambda doc: doc is mock_writer),
        patch("plugin.scripting.session_manager._reset_calc_python_sessions") as mock_reset_calc,
        patch("plugin.scripting.session_manager._reset_writer_sessions") as mock_reset_writer,
    ):
        session_manager.reset_workbook_python_session(ctx)
        mock_reset_calc.assert_called_once_with(ctx, mock_calc)
        mock_reset_writer.assert_not_called()


@pytest.mark.parametrize(
    ("is_calc_val", "is_writer_val", "is_draw_val", "reset_target"),
    [
        pytest.param(True, False, False, "plugin.scripting.session_manager._reset_calc_python_sessions", id="calc"),
        pytest.param(False, True, False, "plugin.scripting.session_manager.reset_notebook_python_session", id="writer"),
        pytest.param(False, False, True, "plugin.scripting.session_manager._reset_rps_python_session", id="draw"),
    ],
)
def test_reset_headless_refuses_several_documents(
    is_calc_val: bool,
    is_writer_val: bool,
    is_draw_val: bool,
    reset_target: str,
) -> None:
    ctx = MagicMock()
    doc1 = MagicMock()
    doc2 = MagicMock()

    def _create_enum():
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True, True, False]
        enum.nextElement.side_effect = [doc1, doc2]
        return enum

    comps = MagicMock()
    comps.createEnumeration.side_effect = _create_enum
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.return_value = comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=is_calc_val),
        patch("plugin.scripting.session_manager.is_writer", return_value=is_writer_val),
        patch("plugin.scripting.session_manager.is_draw", return_value=is_draw_val),
        patch(reset_target) as mock_reset,
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        session_manager.reset_workbook_python_session(ctx)

    mock_msgbox.assert_called_once()
    mock_reset.assert_not_called()


def test_reset_workbook_python_session_uses_focused_writer() -> None:
    """Menubar reset follows the focused window instead of a background Calc workbook."""

    ctx = MagicMock()
    writer = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = writer

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_writer", side_effect=lambda doc: doc is writer),
        patch("plugin.scripting.session_manager.is_draw", return_value=False),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager.has_notebook_registry", return_value=False),
        patch("plugin.scripting.session_manager._reset_rps_python_session") as mock_rps,
        patch("plugin.scripting.session_manager._reset_calc_python_sessions") as mock_calc,
    ):
        session_manager.reset_workbook_python_session(ctx)
    mock_rps.assert_called_once_with(ctx, writer)
    mock_calc.assert_not_called()


def test_document_for_script_session_matches_ppt_master_url() -> None:
    focused = MagicMock()
    focused.getURL.return_value = "file:///focused.odp"
    deck = MagicMock()
    deck.getURL.return_value = "file:///deck-b.odp"
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, False]
    enum.nextElement.side_effect = [focused, deck]
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps
    focused_only = MagicMock()
    focused_only.hasMoreElements.side_effect = [True, False]
    focused_only.nextElement.return_value = focused
    focused_comps = MagicMock()
    focused_comps.createEnumeration.return_value = focused_only
    focused_desktop = MagicMock()
    focused_desktop.getComponents.return_value = focused_comps
    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        found = session_manager.document_for_script_session(MagicMock(), "ppt_master:file:///deck-b.odp")
    with patch("plugin.scripting.session_manager.get_desktop", return_value=focused_desktop):
        missing = session_manager.document_for_script_session(MagicMock(), "ppt_master:active")
    assert found is deck
    assert missing is None


def test_document_for_script_session_returns_pinned_doc_not_desktop() -> None:
    deck = MagicMock(name="deck")
    token = session_manager.pin_script_document(deck)
    assert token is not None and token.startswith("doc:")
    try:
        with patch("plugin.scripting.session_manager.get_desktop") as mock_desktop:
            found = session_manager.document_for_script_session(MagicMock(), token)
        mock_desktop.assert_not_called()
        assert found is deck
    finally:
        session_manager.release_script_document(token)
    with patch("plugin.scripting.session_manager.get_desktop") as mock_desktop:
        missing = session_manager.document_for_script_session(MagicMock(), token)
    mock_desktop.assert_not_called()
    assert missing is None
    assert session_manager.pin_script_document(None) is None


def test_document_for_script_session_matches_url_not_focused() -> None:
    focused = MagicMock()
    focused.getURL.return_value = "file:///focused.ods"
    other = MagicMock()
    other.getURL.return_value = "file:///other.ods"
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, False]
    enum.nextElement.side_effect = [focused, other]
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps
    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        found = session_manager.document_for_script_session(MagicMock(), "calc:file:///other.ods")
    assert found is other


def test_document_for_script_session_wraps_model() -> None:
    deck = MagicMock()
    deck.getURL.return_value = "file:///deck.odp"
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = deck
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps
    wrapped = MagicMock(name="wrapped")
    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.guard_uno", return_value=wrapped) as mock_guard,
    ):
        found = session_manager.document_for_script_session(MagicMock(), "ppt_master:file:///deck.odp")
    mock_guard.assert_called_once_with(deck)
    assert found is wrapped


def _run_calc_reset_with_init(
    *,
    reset_side_effect: list[dict[str, Any]] | None = None,
    run_code_result: dict[str, Any] | None = None,
    doc_dir: str | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Run ``_reset_calc_python_sessions`` for a Calc workbook with an init script."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///wb.ods"
    init_kwargs = {
        "init_script": "FACTOR = 1",
        "init_session_id": "calc:file:///wb.ods:init",
        "init_script_hash": "h",
    }
    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value=None),
        patch(
            "plugin.scripting.venv_worker.reset_python_session",
            return_value={"status": "ok"},
            side_effect=reset_side_effect,
        ),
        patch("plugin.scripting.document_scripts.build_python_eval_init_kwargs", return_value=init_kwargs),
        patch("plugin.scripting.document_scripts.get_calc_init_script", return_value="FACTOR = 1"),
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch(
            "plugin.scripting.venv_worker.run_code_in_user_venv",
            return_value=run_code_result or {"status": "ok"},
        ) as mock_run_code,
        patch("plugin.scripting.session_manager.get_document_directory", return_value=doc_dir),
        patch("plugin.scripting.session_manager._msgbox") as msgbox,
    ):
        session_manager._reset_calc_python_sessions(ctx, doc)
    return mock_run_code, msgbox


def test_reset_reports_init_reseed_failure() -> None:
    _mock_run_code, msgbox = _run_calc_reset_with_init(
        run_code_result={"status": "error", "message": "init boom"}
    )
    msgbox.assert_called_once()
    assert "init boom" in msgbox.call_args[0][1]


def test_reset_replays_init_with_document_folder() -> None:
    """Reset Python Session replays the init script with the document folder."""
    mock_run_code, _msgbox = _run_calc_reset_with_init(doc_dir="/docs/wb")
    assert mock_run_code.call_args.kwargs["bindings"] == {"scoped_dir": "/docs/wb"}


def test_reset_calc_reports_init_session_failure() -> None:
    mock_run_code, msgbox = _run_calc_reset_with_init(
        reset_side_effect=[{"status": "ok"}, {"status": "error", "message": "init session busy"}]
    )
    msgbox.assert_called_once()
    assert "init session busy" in msgbox.call_args[0][1]
    mock_run_code.assert_not_called()


def test_reset_calc_reseeds_init_with_tool_rpc_disabled() -> None:
    mock_run_code, _msgbox = _run_calc_reset_with_init()
    mock_run_code.assert_called_once()
    assert mock_run_code.call_args.kwargs["python_tool_domain"] == ""
    assert mock_run_code.call_args.kwargs["init_script"] == "FACTOR = 1"



def test_workbook_session_id_is_calc_failure_returns_none() -> None:
    """is_calc raising must not mint a session id from the raw document."""
    mock_doc = MagicMock()
    mock_doc.getURL.return_value = "file:///fallback_sheet.ods"

    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.is_calc", side_effect=RuntimeError("UNO thread error")),
        patch("plugin.scripting.session_manager.calc_workbook_base_session_id") as mint,
    ):
        sid = session_manager.workbook_session_id(doc=mock_doc)
    assert sid is None
    mint.assert_not_called()


def test_workbook_session_id_guarded_failure_does_not_retry() -> None:
    """One guarded lookup. A second call would be calc_workbook_base_session_id(doc) with no guard_uno."""
    doc = MagicMock()
    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
        patch(
            "plugin.scripting.session_manager.calc_workbook_base_session_id",
            side_effect=RuntimeError("UNO thread violation"),
        ) as mint,
    ):
        assert session_manager.workbook_session_id(doc=doc) is None
    assert mint.call_count == 1


def test_workbook_session_id_non_calc_does_not_record() -> None:
    writer = MagicMock()
    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager.calc_workbook_base_session_id") as mint,
    ):
        assert session_manager.workbook_session_id(doc=writer) is None
    mint.assert_not_called()


@pytest.mark.parametrize("setter_mode", ["silent", "raises"])
def test_workbook_session_key_unsaved_when_property_does_not_stick(setter_mode: str) -> None:
    """A no-op or raising property write must fall back to distinct unsaved UUID keys."""
    import uuid as uuid_mod

    mock_doc = MagicMock()
    mock_doc.getURL.return_value = ""
    written: list[str] = []

    def _setter(_doc, _name, value) -> None:
        written.append(str(value))
        if setter_mode == "raises":
            raise RuntimeError("no props")

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value=""),
        patch("plugin.scripting.session_manager.set_document_property", side_effect=_setter),
    ):
        key1 = session_manager.mint_document_key(mock_doc)
        key2 = session_manager.mint_document_key(mock_doc)

    assert len(written) == 2
    assert key1 != key2
    for key in (key1, key2):
        assert key.startswith("unsaved:")
        rest = key.removeprefix("unsaved:")
        uuid_mod.UUID(rest)
        assert rest != str(id(mock_doc))


def test_workbook_session_key_returns_id_when_property_sticks() -> None:
    import uuid as uuid_mod

    mock_doc = MagicMock()
    mock_doc.getURL.return_value = ""
    stored: dict[str, str] = {}

    def _get(_doc, name, default=None):
        return stored.get(name, default)

    def _set(_doc, name, value):
        stored[name] = str(value)

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=_get),
        patch("plugin.scripting.session_manager.set_document_property", side_effect=_set),
    ):
        key = session_manager.mint_document_key(mock_doc)
    uuid_mod.UUID(key.replace("unsaved:", ""))
    assert stored[session_manager.PYTHON_WORKBOOK_SESSION_PROP] == key


def test_find_document_headless_controller_none_still_matches() -> None:
    """Headless getCurrentController() is None; that must not hide the model."""

    ctx = MagicMock()
    doc = MagicMock()
    doc.getCurrentController.return_value = None
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc
    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        found = session_manager.focused_calc_document(ctx)
    from plugin.framework.thread_guard import unwrap_uno

    assert unwrap_uno(found) is doc


def test_find_document_skips_controller_without_frame() -> None:
    ctx = MagicMock()
    doc = MagicMock()
    ctrl = MagicMock()
    ctrl.getFrame.return_value = None
    doc.getCurrentController.return_value = ctrl
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc
    desktop.getComponents.return_value = None
    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        assert session_manager.focused_calc_document(ctx) is None


def test_find_document_enumeration_accepts_headless_controller_none() -> None:
    ctx = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    elem = MagicMock()
    elem.getCurrentController.return_value = None
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = elem
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop.getComponents.return_value = comps
    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        from plugin.framework.thread_guard import unwrap_uno

        assert unwrap_uno(session_manager.focused_calc_document(ctx)) is elem


def test_find_document_enumeration_returns_none_when_several_match() -> None:
    ctx = MagicMock()
    calc1 = MagicMock()
    calc2 = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, False]
    enum.nextElement.side_effect = [calc1, calc2]
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop.getComponents.return_value = comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        assert session_manager.focused_calc_document(ctx) is None


def test_find_document_current_component_wins_over_other_calcs() -> None:
    from plugin.framework.thread_guard import unwrap_uno

    ctx = MagicMock()
    calc_a = MagicMock(name="calc_a")
    calc_a.getCurrentController.return_value = None
    calc_b = MagicMock(name="calc_b")

    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = calc_a

    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = calc_b
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop.getComponents.return_value = comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        found = session_manager.focused_calc_document(ctx)
    assert unwrap_uno(found) is calc_a


def test_document_for_script_session_stops_on_magicmock_enum() -> None:
    enum = MagicMock()
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps
    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        found = session_manager.document_for_script_session(MagicMock(), "calc:file:///never.ods")
    assert found is None
    enum.nextElement.assert_not_called()


def test_document_for_script_session_walks_bool_has_more() -> None:
    first = MagicMock()
    first.getURL.return_value = "file:///first.ods"
    second = MagicMock()
    second.getURL.return_value = "file:///other.ods"
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, False]
    enum.nextElement.side_effect = [first, second]
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps

    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        found = session_manager.document_for_script_session(MagicMock(), "calc:file:///other.ods")
    from plugin.framework.thread_guard import unwrap_uno

    assert unwrap_uno(found) is second


def test_document_for_script_session_finds_document_past_32() -> None:
    from plugin.framework.thread_guard import unwrap_uno

    others = [MagicMock(name=f"other_{i}") for i in range(39)]
    for i, m in enumerate(others):
        m.getURL.return_value = f"file:///other_{i}.ods"
    wanted = MagicMock(name="wanted")
    wanted.getURL.return_value = "file:///wanted.ods"
    items = [*others, wanted]

    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True] * len(items) + [False]
    enum.nextElement.side_effect = items
    comps = MagicMock()
    comps.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getComponents.return_value = comps
    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        found = session_manager.document_for_script_session(MagicMock(), "calc:file:///wanted.ods")
    assert unwrap_uno(found) is wanted







def test_ppt_master_unsaved_decks_unique_session_id() -> None:
    from plugin.scripting.session_manager import ppt_master_session_id

    deck1 = MagicMock()
    deck1.getURL.return_value = ""
    # Simulate missing/failing UserDefinedProperties for unsaved document
    def prop_err(*args, **kwargs):
        raise Exception()
    deck1.getPropertyValue.side_effect = prop_err
    deck1.getDocumentProperties.side_effect = prop_err

    deck2 = MagicMock()
    deck2.getURL.return_value = ""
    deck2.getPropertyValue.side_effect = prop_err
    deck2.getDocumentProperties.side_effect = prop_err

    id1 = ppt_master_session_id(deck1)
    id2 = ppt_master_session_id(deck2)

    assert id1 != id2
    assert id1.startswith("ppt_master:unsaved:")
    assert id2.startswith("ppt_master:unsaved:")


def test_reset_workbook_python_session_returns_early_without_existing_key():
    """Bug 3: Reset on a doc that never ran Python returns early without dirtying/creating session key."""

    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""

    with (
        patch("plugin.scripting.session_manager.is_writer", return_value=True),
        patch("plugin.scripting.session_manager.is_draw", return_value=False),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager.has_notebook_registry", return_value=False),
        patch("plugin.scripting.session_manager.get_document_property", return_value=None),
        patch("plugin.scripting.session_manager.set_document_property") as mock_set_prop,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        from plugin.scripting.session_manager import reset_workbook_python_session

        reset_workbook_python_session(ctx, doc)

    mock_msgbox.assert_called_once()
    mock_set_prop.assert_not_called()
    mock_reset.assert_not_called()


def test_reset_workbook_python_session_rejects_non_writer_calc_draw():
    """Bug 3: If current component is not Writer/Draw/Calc, show message to user and return."""

    ctx = MagicMock()
    doc = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_writer", return_value=False),
        patch("plugin.scripting.session_manager.is_draw", return_value=False),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
        patch("plugin.scripting.session_manager.focused_calc_document") as mock_calc_doc,
        patch("plugin.scripting.session_manager._reset_calc_python_sessions") as mock_reset_calc,
    ):
        from plugin.scripting.session_manager import reset_workbook_python_session

        reset_workbook_python_session(ctx)

    mock_msgbox.assert_called_once()
    mock_calc_doc.assert_not_called()
    mock_reset_calc.assert_not_called()


def test_save_as_url_resets_orphaned_unsaved_session():
    """Save As: When document transitions from unsaved to URL, old unsaved session is reset."""
    from unittest.mock import MagicMock, call, patch

    doc = MagicMock()
    doc.getURL.return_value = "file:///saved_doc.ods"

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=["unsaved:1234-uuid", None]),
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
    ):
        from plugin.scripting.session_manager import mint_document_key

        key = mint_document_key(doc)

    assert key == "file:///saved_doc.ods"
    mock_remove.assert_called_once()
    assert mock_reset.call_args_list == [
        call("calc:unsaved:1234-uuid"),
        call("rps:unsaved:1234-uuid"),
        call("notebook:unsaved:1234-uuid"),
        call("ppt_master:unsaved:1234-uuid"),
    ]


def test_save_as_skips_orphan_reset_when_property_remains() -> None:
    doc = MagicMock()
    doc.getURL.return_value = "file:///saved_doc.ods"

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value="unsaved:1234-uuid"),
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
    ):
        from plugin.scripting.session_manager import mint_document_key

        key1 = mint_document_key(doc)
        key2 = mint_document_key(doc)

    assert key1 == "file:///saved_doc.ods"
    assert key2 == "file:///saved_doc.ods"
    assert mock_remove.call_count == 2
    mock_reset.assert_not_called()


class _DirtyingSessionDoc:
    """Minimal unsaved/saved document whose session-property writes mark it modified."""

    def __init__(self, *, url: str = "", modified: bool = False) -> None:
        self.url = url
        self._modified = modified
        self.props: dict[str, str] = {}

    def getURL(self) -> str:
        return self.url

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, modified: bool) -> None:
        self._modified = bool(modified)


def test_mint_document_key_leaves_a_clean_unsaved_document_unmodified() -> None:
    doc = _DirtyingSessionDoc()

    def _get(_doc: Any, name: str, default: Any = None) -> Any:
        return doc.props.get(name, default)

    def _set(_doc: Any, name: str, value: Any) -> None:
        doc.props[name] = str(value)
        doc.setModified(True)

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=_get),
        patch("plugin.scripting.session_manager.set_document_property", side_effect=_set),
    ):
        session_manager.mint_document_key(doc)

    assert session_manager.PYTHON_WORKBOOK_SESSION_PROP in doc.props
    assert doc.isModified() is False


def test_mint_document_key_keeps_an_already_modified_document_modified() -> None:
    doc = _DirtyingSessionDoc(modified=True)

    def _get(_doc: Any, name: str, default: Any = None) -> Any:
        return doc.props.get(name, default)

    def _set(_doc: Any, name: str, value: Any) -> None:
        doc.props[name] = str(value)
        doc.setModified(True)

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=_get),
        patch("plugin.scripting.session_manager.set_document_property", side_effect=_set),
    ):
        session_manager.mint_document_key(doc)

    assert doc.isModified() is True


def test_retire_orphaned_session_leaves_a_clean_saved_document_unmodified() -> None:
    doc = _DirtyingSessionDoc(url="file:///saved.ods")
    doc.props[session_manager.PYTHON_WORKBOOK_SESSION_PROP] = "unsaved:1234-uuid"

    def _get(_doc: Any, name: str, default: Any = None) -> Any:
        return doc.props.get(name, default)

    def _remove(_doc: Any, name: str) -> bool:
        doc.props.pop(name, None)
        doc.setModified(True)
        return True

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=_get),
        patch("plugin.scripting.session_manager.remove_document_property", side_effect=_remove),
        patch("plugin.scripting.venv_worker.reset_python_session"),
    ):
        key = session_manager.mint_document_key(doc)

    assert key == "file:///saved.ods"
    assert session_manager.PYTHON_WORKBOOK_SESSION_PROP not in doc.props
    assert doc.isModified() is False


def test_retire_orphaned_session_keeps_an_already_modified_document_modified() -> None:
    doc = _DirtyingSessionDoc(url="file:///saved.ods", modified=True)
    doc.props[session_manager.PYTHON_WORKBOOK_SESSION_PROP] = "unsaved:1234-uuid"

    def _get(_doc: Any, name: str, default: Any = None) -> Any:
        return doc.props.get(name, default)

    def _remove(_doc: Any, name: str) -> bool:
        doc.props.pop(name, None)
        doc.setModified(True)
        return True

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=_get),
        patch("plugin.scripting.session_manager.remove_document_property", side_effect=_remove),
        patch("plugin.scripting.venv_worker.reset_python_session"),
    ):
        session_manager.mint_document_key(doc)

    assert doc.isModified() is True


def test_reset_off_main_marshals_body_once() -> None:
    ctx = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False) as mock_main,
        patch("plugin.framework.queue_executor.main.call") as mock_exec,
    ):
        session_manager.reset_workbook_python_session(ctx)
    mock_main.assert_called_once()
    mock_exec.assert_called_once()
    assert mock_exec.call_args[0][0] is session_manager._reset_on_main


def test_reset_off_main_runs_body_when_hop_lands_on_main() -> None:
    ctx = MagicMock()
    non_target_doc = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = non_target_doc

    with (
        patch("plugin.framework.queue_executor.main.is_current", side_effect=[False, True]),
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)) as mock_exec,
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_writer", return_value=False),
        patch("plugin.scripting.session_manager.is_draw", return_value=False),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        session_manager.reset_workbook_python_session(ctx)

    mock_exec.assert_called_once()
    mock_msgbox.assert_called_once()


def test_existing_workbook_session_key_does_not_retire_orphan() -> None:
    doc = MagicMock()
    doc.getURL.return_value = "file:///saved.ods"
    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value="unsaved:abc") as mock_get_prop,
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove_prop,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
    ):
        key = session_manager.document_key(doc)
    assert key == "file:///saved.ods"
    mock_get_prop.assert_not_called()
    mock_remove_prop.assert_not_called()
    mock_reset.assert_not_called()


def test_reset_calc_retires_unsaved_orphan_then_resets_url() -> None:
    from unittest.mock import MagicMock, call, patch

    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///saved.ods"

    with (
        patch("plugin.scripting.session_manager.get_document_property", side_effect=["unsaved:abc", None]),
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove,
        patch("plugin.scripting.venv_worker.reset_python_session", return_value={"status": "ok"}) as mock_reset,
        patch("plugin.scripting.document_scripts.build_python_eval_init_kwargs", return_value={}),
        patch("plugin.scripting.document_scripts.get_calc_init_script", return_value=""),
        patch("plugin.scripting.session_manager.python_session_mode", return_value="isolated"),
        patch("plugin.scripting.session_manager._msgbox"),
    ):
        session_manager._reset_calc_python_sessions(ctx, doc)

    mock_remove.assert_called_once()
    assert mock_reset.call_args_list == [
        call("calc:unsaved:abc"),
        call("rps:unsaved:abc"),
        call("notebook:unsaved:abc"),
        call("ppt_master:unsaved:abc"),
        call("calc:file:///saved.ods"),
        call("calc:file:///saved.ods:init"),
    ]


def test_reset_calc_skips_orphan_ipc_when_property_remains() -> None:
    from unittest.mock import MagicMock, call, patch

    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///saved.ods"

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value="unsaved:abc"),
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove,
        patch("plugin.scripting.venv_worker.reset_python_session", return_value={"status": "ok"}) as mock_reset,
        patch("plugin.scripting.document_scripts.build_python_eval_init_kwargs", return_value={}),
        patch("plugin.scripting.document_scripts.get_calc_init_script", return_value=""),
        patch("plugin.scripting.session_manager.python_session_mode", return_value="isolated"),
        patch("plugin.scripting.session_manager._msgbox"),
    ):
        session_manager._reset_calc_python_sessions(ctx, doc)

    mock_remove.assert_called_once()
    assert mock_reset.call_args_list == [
        call("calc:file:///saved.ods"),
        call("calc:file:///saved.ods:init"),
    ]


def test_reset_calc_unsaved_doc_does_not_quadruple_reset() -> None:
    from unittest.mock import MagicMock, call, patch

    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value="unsaved:abc"),
        patch("plugin.scripting.session_manager.remove_document_property") as mock_remove,
        patch("plugin.scripting.venv_worker.reset_python_session", return_value={"status": "ok"}) as mock_reset,
        patch("plugin.scripting.document_scripts.build_python_eval_init_kwargs", return_value={}),
        patch("plugin.scripting.document_scripts.get_calc_init_script", return_value=""),
        patch("plugin.scripting.session_manager.python_session_mode", return_value="isolated"),
        patch("plugin.scripting.session_manager._msgbox"),
    ):
        session_manager._reset_calc_python_sessions(ctx, doc)

    mock_remove.assert_not_called()
    assert mock_reset.call_args_list == [
        call("calc:unsaved:abc"),
        call("calc:unsaved:abc:init"),
    ]


def test_reset_calc_no_key_shows_dialog() -> None:
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value=None),
        patch("plugin.scripting.session_manager.set_document_property") as mock_set_prop,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        session_manager._reset_calc_python_sessions(ctx, doc)

    mock_reset.assert_not_called()
    mock_set_prop.assert_not_called()
    mock_msgbox.assert_called_once()


def test_reset_rps_no_key_shows_dialog_only_when_notify() -> None:
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""

    with (
        patch("plugin.scripting.session_manager.get_document_property", return_value=None),
        patch("plugin.scripting.session_manager.set_document_property") as mock_set_prop,
        patch("plugin.scripting.venv_worker.reset_python_session") as mock_reset,
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        session_manager._reset_rps_python_session(ctx, doc, notify=True)
        mock_msgbox.assert_called_once()
        mock_msgbox.reset_mock()

        session_manager._reset_rps_python_session(ctx, doc, notify=False)
        mock_msgbox.assert_not_called()

        mock_reset.assert_not_called()
        mock_set_prop.assert_not_called()


def test_reset_headless_one_draw_resets_rps() -> None:
    ctx = MagicMock()
    draw_doc = MagicMock()

    def _create_enum():
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True, False]
        enum.nextElement.return_value = draw_doc
        return enum

    comps = MagicMock()
    comps.createEnumeration.side_effect = _create_enum
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.return_value = comps

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=False),
        patch("plugin.scripting.session_manager.is_writer", return_value=False),
        patch("plugin.scripting.session_manager.is_draw", return_value=True),
        patch("plugin.scripting.session_manager._reset_rps_python_session") as mock_reset_rps,
        patch("plugin.scripting.session_manager._reset_calc_python_sessions") as mock_reset_calc,
    ):
        session_manager.reset_workbook_python_session(ctx)

    mock_reset_rps.assert_called_once_with(ctx, draw_doc)
    mock_reset_calc.assert_not_called()


def test_reset_headless_no_document_is_generic() -> None:
    ctx = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.return_value = None

    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager._reset_calc_python_sessions") as mock_reset_calc,
        patch("plugin.scripting.session_manager._msgbox") as mock_msgbox,
    ):
        session_manager.reset_workbook_python_session(ctx)

    mock_msgbox.assert_called_once()
    mock_reset_calc.assert_not_called()


def test_find_document_reraises_disposed_focused() -> None:
    from plugin.framework.errors import DocumentDisposedError

    ctx = MagicMock()
    doc = MagicMock()
    doc.getCurrentController.side_effect = DocumentDisposedError("closed", object_type="document")
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc
    with (
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        with pytest.raises(DocumentDisposedError):
            session_manager.focused_calc_document(ctx)


def test_rps_session_id_calc_uses_calc_namespace() -> None:
    doc = MagicMock()
    doc.getURL.return_value = "file:///wb.ods"
    with (
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.is_calc", return_value=True),
    ):
        assert session_manager.rps_session_id(doc) == "calc:file:///wb.ods"


def test_isolated_workbook_key_never_empty() -> None:
    """Isolated UI load/repair keys on calc:+mint_document_key (same string eval reads)."""
    from plugin.tests.testing_utils import CalcDocStub

    doc = CalcDocStub(url="file:///isolated.ods")
    with patch(
        "plugin.scripting.session_manager.python_session_mode", return_value="isolated"
    ):
        assert session_manager.workbook_session_id(doc) is None
        sid = session_manager.calc_workbook_base_session_id(doc)
    assert sid == "calc:file:///isolated.ods"
    assert sid == session_manager.calc_workbook_base_session_id(doc)


def test_unsaved_workbook_key_is_never_empty() -> None:
    from plugin.tests.testing_utils import CalcDocStub

    doc = CalcDocStub(url="")
    with patch(
        "plugin.scripting.session_manager.mint_document_key",
        return_value="unsaved-stable-id",
    ):
        sid = session_manager.calc_workbook_base_session_id(doc)
        assert session_manager.calc_workbook_base_session_id(doc) == sid
    assert sid == "calc:unsaved-stable-id"


def test_focused_component_without_model_falls_back_to_single_calc(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from plugin.framework.thread_guard import unwrap_uno

    ctx = MagicMock()
    controller_only = MagicMock(spec=["getFrame", "getModel"])
    calc_model = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = calc_model
    components = MagicMock()
    components.createEnumeration.return_value = enum
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = controller_only
    desktop.getComponents.return_value = components

    with (
        caplog.at_level(logging.DEBUG, logger="plugin.scripting.session_manager"),
        patch("plugin.scripting.session_manager.get_desktop", return_value=desktop),
        patch("plugin.scripting.session_manager.is_calc", side_effect=lambda m: m is calc_model),
    ):
        found = session_manager.focused_calc_document(ctx)
    assert unwrap_uno(found) is calc_model
    assert "focused component unusable" not in caplog.text


def test_enumerated_matching_models_empty_when_desktop_or_walk_fails() -> None:
    ctx = MagicMock()
    with patch("plugin.scripting.session_manager.get_desktop", side_effect=RuntimeError("no desktop")):
        assert session_manager._enumerated_matching_models(ctx, lambda _m: True) == []

    desktop = MagicMock()
    desktop.getComponents.side_effect = RuntimeError("walk failed")
    with patch("plugin.scripting.session_manager.get_desktop", return_value=desktop):
        assert session_manager._enumerated_matching_models(ctx, lambda _m: True) == []


def _components_enum(*models: Any) -> MagicMock:
    def _create_enum():
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True] * len(models) + [False]
        enum.nextElement.side_effect = list(models)
        return enum

    comps = MagicMock()
    comps.createEnumeration.side_effect = _create_enum
    return comps


def test_focused_calc_document_ignores_scratch_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    import plugin.framework.scratch_writer as scratch_writer
    from plugin.framework.thread_guard import unwrap_uno

    user_doc = MagicMock()
    scratch_doc = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.side_effect = lambda: _components_enum(user_doc, scratch_doc)

    monkeypatch.setattr(session_manager, "get_desktop", lambda _ctx: desktop)
    monkeypatch.setattr(session_manager, "is_calc", lambda m: m in (user_doc, scratch_doc))
    monkeypatch.setattr(scratch_writer, "is_scratch_document", lambda m: m is scratch_doc)

    assert unwrap_uno(session_manager.focused_calc_document(MagicMock())) is user_doc

    desktop.getComponents.side_effect = lambda: _components_enum(scratch_doc)
    assert session_manager.focused_calc_document(MagicMock()) is None


def test_reset_headless_ignores_scratch_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    import plugin.framework.scratch_writer as scratch_writer

    user_doc = MagicMock()
    scratch_doc = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = None
    desktop.getComponents.side_effect = lambda: _components_enum(user_doc, scratch_doc)

    monkeypatch.setattr(session_manager, "get_desktop", lambda _ctx: desktop)
    monkeypatch.setattr(session_manager, "is_calc", lambda m: m in (user_doc, scratch_doc))
    monkeypatch.setattr(session_manager, "is_writer", lambda _m: False)
    monkeypatch.setattr(session_manager, "is_draw", lambda _m: False)
    monkeypatch.setattr(scratch_writer, "is_scratch_document", lambda m: m is scratch_doc)

    reset_calls: list[Any] = []
    msgbox_calls: list[str] = []
    monkeypatch.setattr(session_manager, "_reset_calc_python_sessions", lambda _ctx, d: reset_calls.append(d))
    monkeypatch.setattr(session_manager, "_msgbox", lambda _ctx, msg: msgbox_calls.append(msg))

    session_manager.reset_workbook_python_session(MagicMock())
    assert [session_manager.unwrap_uno(d) for d in reset_calls] == [user_doc]
    assert msgbox_calls == []


def test_document_for_script_session_ignores_scratch_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    import plugin.framework.scratch_writer as scratch_writer
    from plugin.framework.thread_guard import unwrap_uno

    user_doc = MagicMock()
    user_doc.getURL.return_value = "file:///doc.ods"
    scratch_doc = MagicMock()
    scratch_doc.getURL.return_value = "file:///doc.ods"
    desktop = MagicMock()
    desktop.getComponents.side_effect = lambda: _components_enum(scratch_doc, user_doc)

    monkeypatch.setattr(session_manager, "get_desktop", lambda _ctx: desktop)
    monkeypatch.setattr(session_manager, "is_calc", lambda m: m in (user_doc, scratch_doc))
    monkeypatch.setattr(scratch_writer, "is_scratch_document", lambda m: m is scratch_doc)

    found = session_manager.document_for_script_session(MagicMock(), "calc:file:///doc.ods")
    assert unwrap_uno(found) is user_doc


def test_enumerated_matching_models_skips_model_whose_predicate_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework.thread_guard import unwrap_uno

    broken = MagicMock()
    valid = MagicMock()
    desktop = MagicMock()
    desktop.getComponents.side_effect = lambda: _components_enum(broken, valid)

    def _pred(model: Any) -> bool:
        if model is broken:
            raise RuntimeError("disposed")
        return model is valid

    monkeypatch.setattr(session_manager, "get_desktop", lambda _ctx: desktop)

    results = session_manager._enumerated_matching_models(MagicMock(), _pred)
    assert [unwrap_uno(m) for m in results] == [valid]


def test_reset_rereads_the_settings_block_and_reseeds_under_it() -> None:
    """Reset Python Session reads the document's settings again and runs the init script under them."""
    from plugin.calc.python.workbook_state import WorkbookState

    doc = MagicMock()
    doc.getURL.return_value = "file:///wb.ods"
    state = WorkbookState(key="reset-settings", calc_settings={"search": "r"})
    with (
        patch.object(WorkbookState, "known", classmethod(lambda _cls, _doc: state)),
        patch("plugin.scripting.session_manager.get_document_property", return_value=None),
        patch("plugin.scripting.venv_worker.reset_python_session", return_value={"status": "ok"}),
        patch("plugin.calc.python.doc_settings.read_calc_settings", return_value={"search": "p"}),
        patch("plugin.scripting.document_scripts.build_python_eval_init_kwargs", return_value={"init_script": "X = 1", "init_session_id": "calc:file:///wb.ods:init", "init_script_hash": "h"}),
        patch("plugin.scripting.session_manager.python_session_mode", return_value="shared"),
        patch("plugin.scripting.session_manager.get_document_directory", return_value=None),
        patch("plugin.scripting.venv_worker.run_code_in_user_venv", return_value={"status": "ok"}) as mock_run_code,
        patch("plugin.scripting.session_manager._msgbox"),
    ):
        from plugin.scripting.session_manager import _reset_calc_python_sessions

        _reset_calc_python_sessions(MagicMock(), doc)
    assert state.calc_settings == {"search": "p"}
    assert mock_run_code.call_args.kwargs["calc_settings"] == {"search": "p"}
