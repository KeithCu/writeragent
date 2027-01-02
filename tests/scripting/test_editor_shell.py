# SPDX-License-Identifier: GPL-3.0-or-later
"""Node-harness tests for editor_shell.js dirty tracking across async saves/runs."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_PAGE_JS = Path(__file__).resolve().parents[2] / "tests" / "harness" / "editor_page.js"


def _run_shell_scenario(script_body: str, *, include_scripts_manager: bool = False) -> dict:
    proc = subprocess.run(
        ["node", str(_PAGE_JS), "--driver", "1" if include_scripts_manager else "0"],
        input=script_body,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    "edit_during_save",
    [
        'text = "abc"; onCh();',
        'el("data-binding-input").value = "D1"; el("data-binding-input").trigger("input");',
        'el("chk-plain-text").checked = true; el("chk-plain-text").trigger("change");',
    ],
    ids=["code", "data-binding", "plain-checkbox"],
)
def test_editor_shell_stays_dirty_when_edited_during_save(edit_during_save: str) -> None:
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "calc_cell", code: "a", data_binding: "C1", session_id: "s"}});
        text = "ab"; onCh();
        el("btn-save").click();
        {edit_during_save}
        await deliver({{type: "saved", session_id: "s"}});
        """
    )
    assert out["dirty"] is True
    assert out["sent"][out["sent"].index("save") + 1 :] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_clears_dirty_and_applies_rewritten_code_when_untouched() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s"});
        text = "ab"; onCh();
        el("btn-save").click();
        await deliver({type: "saved", code: "rewritten", data_binding: "A1", session_id: "s"});
        """
    )
    assert out["dirty"] is False
    assert out["sent"][-1] is False
    assert out["text"] == "rewritten"
    assert out["dataBinding"] == "A1"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_edited_during_run_stays_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "a", session_id: "s"});
        text = "ab"; onCh();
        el("btn-run").click();
        text = "abc"; onCh();
        await deliver({type: "saved", session_id: "s"});
        """
    )
    assert out["dirty"] is True
    assert out["sent"][out["sent"].index("run") + 1 :] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_no_typing_clears_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "a", session_id: "s"});
        text = "ab"; onCh();
        el("btn-run").click();
        await deliver({type: "saved", session_id: "s"});
        """
    )
    assert out["dirty"] is False
    assert out["sent"][-1] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_clean_after_save_script_stays_clean_on_late_run_reply() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "a", session_id: "s"});
        text = "ab"; onCh();
        el("btn-run").click();
        text = "abc"; onCh();
        el("btn-save").click();
        win.waEditorUi.markDirty(false);
        await deliver({type: "saved", session_id: "s"});
        """
    )
    assert out["dirty"] is False
    assert out["sent"][-1] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_request_save_locks_until_load() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s1"});
        type("ab");
        await deliver({type: "request_save", session_id: "s1"});
        type("typed_while_locked");
        snap("after_request_save");
        await deliver({type: "saved", session_id: "s1", load_follows: true});
        type("typed_before_load");
        snap("after_saved");
        await deliver({type: "load", mode: "calc_cell", code: "next", session_id: "s2"});
        type("next_edited");
        """
    )
    expected_locked = {
        "text": "ab",
        "readOnly": True,
        "dataDisabled": True,
        "plainDisabled": True,
    }
    assert out["snaps"]["after_request_save"] == expected_locked
    assert out["snaps"]["after_saved"] == expected_locked
    assert out["text"] == "next_edited"
    assert out["readOnly"] is False
    assert out["dataDisabled"] is False
    assert out["plainDisabled"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_request_save_error_unlocks_and_keeps_text() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s1"});
        type("ab");
        await deliver({type: "request_save", session_id: "s1"});
        type("ignored");
        await deliver({type: "error", session_id: "s1", message: "boom"});
        """
    )
    assert out["text"] == "ab"
    assert out["readOnly"] is False
    assert out["dataDisabled"] is False
    assert out["plainDisabled"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_saved_without_load_follows_unlocks_and_normal_save_does_not_lock() -> None:
    locked_then_unlocked = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s1"});
        type("ab");
        await deliver({type: "request_save", session_id: "s1"});
        type("ignored");
        snap("before_saved");
        await deliver({type: "saved", session_id: "s1"});
        type("after_saved");
        """
    )
    assert locked_then_unlocked["snaps"]["before_saved"]["readOnly"] is True
    assert locked_then_unlocked["snaps"]["before_saved"]["text"] == "ab"
    assert locked_then_unlocked["text"] == "after_saved"
    assert locked_then_unlocked["readOnly"] is False

    run_script_locked = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "a", session_id: "s1"});
        type("ab");
        await deliver({type: "request_save", session_id: "s1"});
        type("ignored");
        snap("before_saved");
        await deliver({type: "saved", session_id: "s1"});
        type("after_saved");
        """
    )
    assert run_script_locked["snaps"]["before_saved"]["readOnly"] is True
    assert run_script_locked["snaps"]["before_saved"]["text"] == "ab"
    assert "save_script" in run_script_locked["sent"]
    assert run_script_locked["text"] == "after_saved"
    assert run_script_locked["readOnly"] is False

    normal_save = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s1"});
        type("ab");
        el("btn-save").click();
        type("still_editable");
        """
    )
    assert normal_save["text"] == "still_editable"
    assert normal_save["readOnly"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_requested_named_save_locks_until_load_and_updates_dropdown() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0", "A": "ab"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("ab");
        await deliver({{type: "request_save", session_id: "s1"}});
        type("ignored_while_locked");
        snap("after_request_save");
        await deliverBatch([
          {{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_b)}, status_ok_text: "Saved.", load_follows: true}},
          {{type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "s2"}},
        ]);
        snap("after_load");
        await deliver({{type: "scripts_list", session_id: "s2", sections: {json.dumps(sections_b)}, selected_script_name: "B"}});
        """,
        include_scripts_manager=True,
    )
    assert out["snaps"]["after_request_save"]["readOnly"] is True
    assert out["snaps"]["after_request_save"]["text"] == "ab"
    save_calls = [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert save_calls == [{"type": "save_script", "name": "A", "code": "ab", "origin": "user", "requested": True}]
    # Between load_follows list and load, no dirty=false or select_script was emitted.
    save_idx = out["sent"].index(save_calls[0])
    req_idx = out["sent"].index("request_scripts", save_idx)
    assert out["sent"][save_idx + 1 : req_idx] == []
    assert out["snaps"]["after_load"]["readOnly"] is False
    assert out["snaps"]["after_load"]["text"] == "b0"
    assert out["selectValue"] == "B"

    # Error list unlocks and keeps the edited text.
    err_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("ab");
        await deliver({{type: "request_save", session_id: "s1"}});
        type("ignored");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a)}, status_error_text: "Read-only"}});
        """,
        include_scripts_manager=True,
    )
    assert err_out["readOnly"] is False
    assert err_out["text"] == "ab"

    # Normal Save does not lock and sends requested=false.
    norm_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("ab");
        el("btn-save").click();
        type("still_editable");
        """,
        include_scripts_manager=True,
    )
    assert norm_out["readOnly"] is False
    assert norm_out["text"] == "still_editable"
    norm_saves = [m for m in norm_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert norm_saves == [{"type": "save_script", "name": "A", "code": "ab", "origin": "user", "requested": False}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_saved_load_follows_ignores_stale_session_and_save_targets_active_script() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0", "R": "r_user"}}]
    sections_doc = [
        {"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0", "R": "r_user"}},
        {"id": "document", "title": "This Document", "scripts": {"[Doc] X": "x0"}},
    ]

    # 1. saved with load_follows followed by load in one batch: no notify_dirty carries ended session s1.
    batch_out = _run_shell_scenario(
        """
        win.pywebview.api.notify_dirty = (dirty, sid) => {
          sent.push({type: "dirty", dirty, sid});
        };
        await deliver({type: "load", mode: "calc_cell", code: "a0", session_id: "s1"});
        type("a1");
        await deliverBatch([
          {type: "saved", session_id: "s1", code: "a1", load_follows: true},
          {type: "load", mode: "calc_cell", code: "b0", session_id: "s2"},
        ]);
        """,
    )
    assert [(m["dirty"], m["sid"]) for m in batch_out["sent"] if isinstance(m, dict) and m.get("type") == "dirty"] == [(True, "s1"), (False, "s2")]

    # 2. Save between load B and its scripts_list saves B; [Doc] X saves with origin document;
    #    a load with no script sends the plain notify_save_script.
    load_save_out = _run_shell_scenario(
        """
        win.pywebview.api.notify_save_script = (code) => sent.push({type: "save_script_plain", code});
        await deliver({type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"});
        await deliver({type: "scripts_list", session_id: "s1", sections: %s, selected_script_name: "A"});
        await deliver({type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "s2"});
        el("btn-save").click();
        await deliver({type: "load", mode: "run_script", code: "x0", selected_script_name: "[Doc] X", session_id: "s3"});
        el("btn-save").click();
        await deliver({type: "load", mode: "run_script", code: "anon", selected_script_name: "", session_id: "s4"});
        el("btn-save").click();
        """
        % json.dumps(sections_doc),
        include_scripts_manager=True,
    )
    saves = [m for m in load_save_out["sent"] if isinstance(m, dict) and m.get("type") in ("save_script", "save_script_plain")]
    assert saves == [
        {"type": "save_script", "name": "B", "code": "b0", "origin": "user", "requested": False},
        {"type": "save_script", "name": "[Doc] X", "code": "x0", "origin": "document", "requested": False},
        {"type": "save_script_plain", "code": "anon"},
    ]

    # 3. New "R" attached to document while My Scripts has "R": after scripts_list confirms it,
    #    typing and Save targets ("[Doc] R", "document").
    sections_doc_r = sections_a + [
        {"id": "document", "title": "This Document", "scripts": {"[Doc] R": '# A simple script\nresult = "Hello from Python!"\n'}}
    ]
    new_doc_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", document_available: true, sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "R";
        el("new-script-attach-check").checked = true;
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, document_available: true, sections: {json.dumps(sections_doc_r)}, selected_script_name: "[Doc] R", status_ok_text: "Saved"}});
        type("doc_r");
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    new_saves = [(m["name"], m["origin"]) for m in new_doc_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert new_saves == [("R", "document"), ("[Doc] R", "document")]

    # 4. Delete A then Save before scripts_list: targets A and never the plain path.
    del_out = _run_shell_scenario(
        f"""
        win.pywebview.api.delete_script = (name, origin) => sent.push({{type: "delete_script", name, origin}});
        ctx.confirm = () => true;
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    del_saves = [m for m in del_out["sent"] if isinstance(m, dict) and m.get("type") in ("save_script", "save_script_plain")]
    assert del_saves == [{"type": "save_script", "name": "A", "code": "a0", "origin": "user", "requested": False}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_new_script_failure_keeps_script_and_text() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0"}}]
    out = _run_shell_scenario(
        f"""
        win.pywebview.api.notify_dirty = (dirty) => sent.push({{type: "dirty", dirty}});
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "discard"}});
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a)}, selected_script_name: "A", status_error_text: "Failed to save"}});
        sent.push({{type: "state", value: win.editor.getValue(), dirty: win.waEditorUi.isDirty()}});
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    states = [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "state"]
    assert states == [{"type": "state", "value": "a_edit", "dirty": True}]
    saves = [(m["name"], m["code"]) for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves == [("B", '# A simple script\nresult = "Hello from Python!"\n'), ("A", "a_edit")]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_new_script_shows_template_only_after_list() -> None:
    template = '# A simple script\nresult = "Hello from Python!"\n'
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0"}}]
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": template}}]

    # 1. Success list switches to B with the template.
    ok_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        sent.push({{type: "before", value: win.editor.getValue()}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ab)}, selected_script_name: "B", status_ok_text: "Saved"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in ok_out["sent"] if isinstance(m, dict) and m.get("type") == "before"] == [{"type": "before", "value": "a0"}]
    assert [m for m in ok_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": template, "selected": "B"}]

    # 2. Typing while New is in flight keeps the typed text and leaves A selected.
    typed_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        type("a_typing");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ab)}, selected_script_name: "B", status_ok_text: "Saved"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in typed_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": "a_typing", "selected": "A"}]

    # 3. Unrelated list first is ignored; later B list switches.
    unrelated_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        sent.push({{type: "mid", value: win.editor.getValue(), selected: el("script-select").value}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ab)}, selected_script_name: "B", status_ok_text: "Saved"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in unrelated_out["sent"] if isinstance(m, dict) and m.get("type") == "mid"] == [{"type": "mid", "value": "a0", "selected": "A"}]
    assert [m for m in unrelated_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": template, "selected": "B"}]

    # 4. Error frame (timeout) then Save targets A with its own text.
    timeout_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_before_timeout");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "discard"}});
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "error", message: "timeout"}});
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    timeout_saves = [(m["name"], m["code"]) for m in timeout_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert timeout_saves == [("B", template), ("A", "a_before_timeout")]

    # 4b. Error frame during Yes-before-New save clears the pending slot so later New asks and late Save does not open New.
    save_timeout_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "save"}});
        await deliver({{type: "error", reply_to: lastReq, message: "timeout"}});
        el("btn-save").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps([{"id": "user", "title": "My Scripts", "scripts": {"A": "a_edit"}}])}, selected_script_name: "A", status_ok_text: "Saved"}});
        sent.push({{type: "modal_after_save", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        type("a_edit2");
        el("btn-new-script").click();
        """,
        include_scripts_manager=True,
    )
    assert [m for m in save_timeout_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_after_save"] == [
        {"type": "modal_after_save", "hidden": True}
    ]
    assert len([m for m in save_timeout_out["sent"] if isinstance(m, dict) and m.get("type") == "ask_unsaved"]) == 2

    # 5. Empty first list (no script selected) still switches to B on success.
    empty_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "", selected_script_name: "", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: [], selected_script_name: ""}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps([{"id": "user", "title": "My Scripts", "scripts": {"B": template}}])}, selected_script_name: "B", status_ok_text: "Saved"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in empty_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": template, "selected": "B"}]

    # 6. load_follows (without load) and load (without load_follows) each clear pendingNew.
    lf_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", load_follows: true}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in lf_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": "a0", "selected": "A"}]

    load_clear_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s2"}});
        await deliver({{type: "scripts_list", session_id: "s2", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        sent.push({{type: "after", value: win.editor.getValue(), selected: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in load_clear_out["sent"] if isinstance(m, dict) and m.get("type") == "after"] == [{"type": "after", "value": "a0", "selected": "A"}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_new_script_prompts_when_dirty() -> None:
    template = '# A simple script\nresult = "Hello from Python!"\n'
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0"}}]
    sections_a_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a_edit"}}]
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a_edit", "B": template}}]

    # 1. Cancel keeps dirty edits and does not open the modal.
    cancel_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        sent.push({{type: "modal_before", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        await deliver({{type: "unsaved_choice", choice: "cancel"}});
        sent.push({{type: "modal_after", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in cancel_out["sent"] if isinstance(m, dict) and m.get("type") == "ask_unsaved"] == [
        {"type": "ask_unsaved", "name": "A"}
    ]
    assert [m for m in cancel_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_before"] == [
        {"type": "modal_before", "hidden": True}
    ]
    assert [m for m in cancel_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_after"] == [
        {"type": "modal_after", "hidden": True}
    ]
    assert cancel_out["dirty"] is True
    assert cancel_out["text"] == "a_edit"

    # 2. Save saves A first, opens modal once scripts_list confirms, then creates B.
    save_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "save"}});
        sent.push({{type: "modal_while_saving", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        sent.push({{type: "modal_after_save", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ab)}, selected_script_name: "B", status_ok_text: "Saved"}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_while_saving"] == [
        {"type": "modal_while_saving", "hidden": True}
    ]
    assert [m for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_after_save"] == [
        {"type": "modal_after_save", "hidden": False}
    ]
    saves = [(m["name"], m["code"]) for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves == [("A", "a_edit"), ("B", template)]
    assert save_out["text"] == template
    assert save_out["selectValue"] == "B"
    assert save_out["dirty"] is False

    # 3. Failed Save keeps modal closed and buffer dirty.
    fail_save_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "save"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a)}, selected_script_name: "A", status_error_text: "Save failed"}});
        sent.push({{type: "modal_after_fail", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in fail_save_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_after_fail"] == [
        {"type": "modal_after_fail", "hidden": True}
    ]
    assert fail_save_out["dirty"] is True
    assert fail_save_out["text"] == "a_edit"

    # 4. Discard then modal Cancel keeps edits and dirty state.
    discard_cancel_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "discard"}});
        sent.push({{type: "modal_open", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        el("btn-new-script-cancel").click();
        sent.push({{type: "modal_closed", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in discard_cancel_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_open"] == [
        {"type": "modal_open", "hidden": False}
    ]
    assert [m for m in discard_cancel_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_closed"] == [
        {"type": "modal_closed", "hidden": True}
    ]
    assert discard_cancel_out["dirty"] is True
    assert discard_cancel_out["text"] == "a_edit"

    # 5. Clean buffer opens modal directly without ask_unsaved.
    clean_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        el("btn-new-script").click();
        sent.push({{type: "modal_clean", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in clean_out["sent"] if isinstance(m, dict) and m.get("type") == "ask_unsaved"] == []
    assert [m for m in clean_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_clean"] == [
        {"type": "modal_clean", "hidden": False}
    ]

    # 6. Yes with no selected script sets an error status, keeps modal closed, and leaves New usable.
    empty_yes_out = _run_shell_scenario(
        """
        backend.focus = () => {};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({type: "load", mode: "run_script", code: "", selected_script_name: "", session_id: "s1"});
        await deliver({type: "scripts_list", session_id: "s1", sections: [], selected_script_name: ""});
        type("unsaved_orphan");
        el("btn-new-script").click();
        await deliver({type: "unsaved_choice", choice: "save"});
        sent.push({
            type: "after_empty_yes",
            hidden: el("new-script-modal").classList.contains("toolbar-hidden"),
            isError: el("status").classList.contains("status-error"),
        });
        el("btn-new-script").click();
        """,
        include_scripts_manager=True,
    )
    assert [m for m in empty_yes_out["sent"] if isinstance(m, dict) and m.get("type") == "after_empty_yes"] == [
        {"type": "after_empty_yes", "hidden": True, "isError": True}
    ]
    assert [m for m in empty_yes_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"] == []
    assert len([m for m in empty_yes_out["sent"] if isinstance(m, dict) and m.get("type") == "ask_unsaved"]) == 2

    # 7. Unrelated error while ask_unsaved is open does not drop the pending action.
    open_box_error_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "error", message: "run failed"}});
        await deliver({{type: "unsaved_choice", choice: "save"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        sent.push({{type: "modal_after_err", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        """,
        include_scripts_manager=True,
    )
    assert [(m["name"], m["code"]) for m in open_box_error_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"] == [
        ("A", "a_edit")
    ]
    assert [m for m in open_box_error_out["sent"] if isinstance(m, dict) and m.get("type") == "modal_after_err"] == [
        {"type": "modal_after_err", "hidden": False}
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_switch_script_prompts_when_dirty() -> None:
    template = '# A simple script\nresult = "Hello from Python!"\n'
    sections_ac = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "C": "c0"}}]
    sections_abc = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": template, "C": "c0"}}]
    sections_ac_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a_edit", "C": "c0"}}]

    # 1. Cancel restores previous selection and keeps edits.
    cancel_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ac)}, selected_script_name: "A"}});
        type("a_edit");
        el("script-select").value = "C";
        el("script-select").trigger("change");
        await deliver({{type: "unsaved_choice", choice: "cancel"}});
        """,
        include_scripts_manager=True,
    )
    assert cancel_out["selectValue"] == "A"
    assert cancel_out["text"] == "a_edit"
    assert cancel_out["dirty"] is True

    # 2. Discard switches to C and clears dirty.
    discard_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ac)}, selected_script_name: "A"}});
        type("a_edit");
        el("script-select").value = "C";
        el("script-select").trigger("change");
        await deliver({{type: "unsaved_choice", choice: "discard"}});
        """,
        include_scripts_manager=True,
    )
    assert discard_out["selectValue"] == "C"
    assert discard_out["text"] == "c0"
    assert discard_out["dirty"] is False

    # 3. Save saves A first, ignores late pendingNew list while prompt is open, then switches to C.
    save_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ac)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-new-script").click();
        await deliver({{type: "unsaved_choice", choice: "discard"}});
        el("new-script-name-input").value = "B";
        el("btn-new-script-create").click();
        el("script-select").value = "C";
        el("script-select").trigger("change");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_abc)}, selected_script_name: "B"}});
        sent.push({{type: "during_prompt", value: win.editor.getValue(), selected: el("script-select").value}});
        await deliver({{type: "unsaved_choice", choice: "save"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ac_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "during_prompt"] == [
        {"type": "during_prompt", "value": "a_edit", "selected": "A"}
    ]
    saves = [(m["name"], m["code"]) for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves == [("B", template), ("A", "a_edit")]
    assert save_out["selectValue"] == "C"
    assert save_out["text"] == "c0"
    assert save_out["dirty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    "reply_frame",
    [
        '{type: "error", session_id: "s1", message: "Script stopped."}',
        '{type: "saved", session_id: "s1"}',
    ],
    ids=["error", "saved"],
)
def test_editor_shell_run_button_is_stop_until_reply_and_stop_sends_stop_run(reply_frame: str) -> None:
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "x = 1", session_id: "s1"}});
        sent.push({{label: el("btn-run").textContent}});
        el("btn-run").click();
        sent.push({{label: el("btn-run").textContent}});
        el("btn-run").click();
        await deliver({reply_frame});
        """
    )
    assert out["sent"][:4] == [
        {"label": "Run"},
        "run",
        {"label": "Stop"},
        "stop_run",
    ]
    assert out["runLabel"] == "Run"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    "save_reply",
    [
        '{type: "saved", action: "save", session_id: "s1", status_ok_text: "Script saved."}',
        '{type: "error", action: "save", session_id: "s1", message: "No script is selected."}',
    ],
    ids=["save-ok", "save-error"],
)
def test_editor_shell_save_during_run_keeps_stop_button_until_run_reply(save_reply: str) -> None:
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "x = 1", session_id: "s1"}});
        el("btn-run").click();
        el("btn-save").click();
        await deliver({save_reply});
        sent.push({{labelAfterSave: el("btn-run").textContent}});
        await deliver({{type: "saved", action: "run", session_id: "s1", status_ok_text: "Script executed successfully."}});
        sent.push({{labelAfterRun: el("btn-run").textContent, statusAfterRun: el("status").value}});
        """
    )
    assert out["sent"][-2:] == [
        {"labelAfterSave": "Stop"},
        {"labelAfterRun": "Run", "statusAfterRun": "Status: Script executed successfully."},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    "run_reply",
    [
        '{type: "saved", action: "run", session_id: "s1"}',
        '{type: "error", action: "run", session_id: "s1", message: "boom"}',
    ],
    ids=["run-saved", "run-error"],
)
def test_editor_shell_run_reply_does_not_release_requested_save_lock(run_reply: str) -> None:
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a", session_id: "s1"}});
        el("btn-run").click();
        type("ab");
        await deliver({{type: "request_save", session_id: "s1"}});
        await deliver({run_reply});
        type("lost");
        snap("after_run_reply");
        await deliver({{type: "error", action: "save", session_id: "s1", message: "x"}});
        """
    )
    assert out["snaps"]["after_run_reply"]["readOnly"] is True
    assert out["snaps"]["after_run_reply"]["text"] == "ab"
    assert out["readOnly"] is False
    assert out["runLabel"] == "Run"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_unnamed_save_during_run_forgets_run_snapshot() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x", session_id: "s1"});
        type("A");
        el("btn-run").click();
        type("B");
        el("btn-save").click();
        await deliver({type: "saved", action: "save", session_id: "s1"});
        type("A");
        await deliver({type: "saved", action: "run", session_id: "s1"});
        """
    )
    assert out["dirty"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_named_save_during_run_forgets_run_snapshot() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0"}}]
    sections_b1 = [{"id": "user", "title": "My Scripts", "scripts": {"A": "B1"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("A1");
        el("btn-run").click();
        type("B1");
        el("btn-save").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_b1)}, selected_script_name: "A"}});
        type("A1");
        await deliver({{type: "saved", action: "run", session_id: "s1"}});
        """,
        include_scripts_manager=True,
    )
    assert out["dirty"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_reply_before_failed_save_stays_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x", session_id: "s1"});
        type("A");
        el("btn-run").click();
        type("B");
        el("btn-save").click();
        await deliver({type: "saved", action: "run", session_id: "s1"});
        await deliver({type: "error", action: "save", session_id: "s1", message: "save failed"});
        """
    )
    assert out["dirty"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_plain_run_script_save_clears_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x", session_id: "s1"});
        type("A");
        el("btn-save").click();
        await deliver({type: "saved", action: "save", session_id: "s1"});
        """
    )
    assert out["dirty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_non_persisted_run_keeps_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x", session_id: "s1"});
        type("A");
        el("btn-run").click();
        await deliver({type: "saved", action: "run", persisted: false, session_id: "s1"});
        """
    )
    assert out["dirty"] is True
    assert out["runLabel"] == "Run"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_cell_mode_run_then_failed_save_stays_dirty() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "calc_cell", code: "x", session_id: "s1"});
        type("A");
        el("btn-run").click();
        type("B");
        el("btn-save").click();
        await deliver({type: "saved", action: "run", session_id: "s1"});
        await deliver({type: "error", action: "cell_save", session_id: "s1", message: "save failed"});
        """
    )
    assert out["dirty"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_clears_save_snapshot() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x", session_id: "s1"});
        type("A");
        el("btn-save").click();
        type("B");
        el("btn-run").click();
        type("A");
        await deliver({type: "saved", action: "save", session_id: "s1"});
        """
    )
    assert out["dirty"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_load_keeps_stop_when_run_in_flight() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "x = 1", session_id: "s1", run_in_flight: true});
        sent.push({labelAfterLoad: el("btn-run").textContent, statusAfterLoad: el("status").value});
        el("btn-run").click();
        await deliver({type: "saved", action: "run", session_id: "s1"});
        sent.push({labelAfterRun: el("btn-run").textContent});
        """
    )
    assert out["sent"] == [
        {"labelAfterLoad": "Stop", "statusAfterLoad": "Status: Running…"},
        "stop_run",
        {"labelAfterRun": "Run"},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_poll_serializes_slow_load_before_run_reply() -> None:
    out = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "a", session_id: "s1"});
        let releaseLoad;
        win.pywebview.api.poll_messages = () => {
          const batch = queue.splice(0);
          if (batch.some((m) => m.type === "load")) {
            return new Promise((r) => { releaseLoad = () => r(batch); });
          }
          return Promise.resolve(batch);
        };
        queue.push({type: "load", mode: "run_script", code: "b", session_id: "s1", run_in_flight: true});
        poll();
        queue.push({type: "saved", action: "run", session_id: "s1"});
        poll();
        releaseLoad();
        await tick();
        await tick();
        poll();
        await tick();
        await tick();
        """
    )
    assert out["runLabel"] == "Run"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_jedi_hint_does_not_replace_running_status() -> None:
    out = _run_shell_scenario(
        """
        win.pywebview.api.is_jedi_available = () => Promise.resolve(false);
        await deliver({type: "load", mode: "run_script", code: "x = 1", session_id: "s1", run_in_flight: true});
        sent.push(el("status").value);
        await deliver({type: "load", mode: "run_script", code: "x = 2", session_id: "s1", run_in_flight: false});
        sent.push(el("status").value);
        """
    )
    assert out["sent"] == [
        "Status: Running…",
        "Status: Install jedi in the Python venv for completions.",
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_run_error_does_not_cancel_pending_switch_after_save() -> None:
    sections_ac = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "C": "c0"}}]
    sections_ac_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a_edit", "C": "c0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ac)}, selected_script_name: "A"}});
        type("a_edit");
        el("script-select").value = "C";
        el("script-select").trigger("change");
        await deliver({{type: "unsaved_choice", choice: "save"}});
        await deliver({{type: "error", action: "run", message: "boom", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_ac_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        """,
        include_scripts_manager=True,
    )
    assert out["text"] == "c0"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_error_markers_skip_replaced_script_but_apply_on_reload() -> None:
    switched = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "alpha", session_id: "s1"});
        el("btn-run").click();
        await deliver({type: "load", mode: "run_script", code: "beta", session_id: "s1", run_in_flight: true});
        await deliver({type: "error", action: "run", markers: [{line: 1}], session_id: "s1"});
        """
    )
    assert switched["markers"] == []
    assert switched["runLabel"] == "Run"

    reloaded = _run_shell_scenario(
        """
        await deliver({type: "load", mode: "run_script", code: "alpha", session_id: "s1"});
        el("btn-run").click();
        await deliver({type: "load", mode: "run_script", code: "alpha", session_id: "s1", run_in_flight: true});
        await deliver({type: "error", action: "run", markers: [{line: 1}], session_id: "s1"});
        """
    )
    assert reloaded["markers"] == [{"line": 1}]
    assert reloaded["runLabel"] == "Run"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_script_stored_keeps_new_text_across_switch() -> None:
    sections_old = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a0", "b": "b0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_old)}, selected_script_name: "a"}});
        type("a1");
        el("btn-run").click();
        await deliver({{type: "script_stored", session_id: "s1", name: "a", code: "a1"}});
        await deliver({{type: "saved", action: "run", ok: true, status_ok_text: "done", session_id: "s1"}});
        el("script-select").value = "b";
        el("script-select").trigger("change");
        snap("on_b");
        el("script-select").value = "a";
        el("script-select").trigger("change");
        """,
        include_scripts_manager=True,
    )
    assert out["snaps"]["on_b"]["text"] == "b0"
    assert out["text"] == "a1"
    assert out["dirty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_script_stored_does_not_answer_delete() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a0", "b": "b0"}}]
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"b": "b0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        win.pywebview.api.delete_script = (_name, _origin, _sid, req) => {{ lastReq = req; }};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "a"}});
        type("a1");
        el("btn-run").click();
        el("btn-delete-script").click();
        await deliver({{type: "script_stored", session_id: "s1", name: "a", code: "a1"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_b)}, selected_script_name: "b"}});
        """,
        include_scripts_manager=True,
    )
    assert out["text"] == "b0"
    assert out["selectValue"] == "b"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_run_names_shown_script_after_new_and_delete() -> None:
    template = '# A simple script\nresult = "Hello from Python!"\n'
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a0"}}]
    sections_ac = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a0", "c": template}}]

    new_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "a"}});
        el("btn-new-script").click();
        el("new-script-name-input").value = "c";
        el("btn-new-script-create").click();
        type("a1");
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ac)}, selected_script_name: "c"}});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    runs = [m for m in new_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert runs == [{"type": "run", "code": "a1", "scriptName": "a"}]
    selects = [m for m in new_out["sent"] if isinstance(m, dict) and m.get("type") == "select_script"]
    assert selects == [{"type": "select_script", "name": "a"}]

    delete_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        win.pywebview.api.delete_script = () => {{}};
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "a"}});
        el("btn-delete-script").click();
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    del_runs = [m for m in delete_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert del_runs == [{"type": "run", "code": "a0", "scriptName": ""}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_keeps_shown_script_name_when_omitted_from_list() -> None:
    sections_both = [
        {"id": "user", "title": "My Scripts", "scripts": {"mine": "MINE"}},
        {"id": "document", "title": "This Document", "scripts": {"[Doc] a": "a0"}},
    ]
    sections_stale = [{"id": "user", "title": "My Scripts", "scripts": {"mine": "MINE"}}]
    stale_msg = {
        "type": "scripts_list",
        "session_id": "s1",
        "sections": sections_stale,
        "selected_script_name": "mine",
        "document_available": True,
        "document_stale": True,
        "status_error_text": "Document changed",
    }

    # Scenario A: stale list drops [Doc] a; Run and Save must keep naming [Doc] a across repeated stale lists.
    stale_out = _run_shell_scenario(
        f"""
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "[Doc] a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true}});
        type("a1");
        el("btn-save").click();
        await deliver({json.dumps(stale_msg)});
        el("btn-run").click();
        await deliver({{type: "error", action: "run", message: "Document changed", session_id: "s1"}});
        el("btn-save").click();
        await deliver({json.dumps(stale_msg)});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    actions_a = [
        (m["type"], m.get("name", m.get("scriptName")), m["code"])
        for m in stale_out["sent"]
        if isinstance(m, dict) and m.get("type") in ("save_script", "run")
    ]
    assert actions_a == [
        ("save_script", "[Doc] a", "a1"),
        ("run", "[Doc] a", "a1"),
        ("save_script", "[Doc] a", "a1"),
        ("run", "[Doc] a", "a1"),
    ]
    assert stale_out["selectValue"] == ""
    assert stale_out["text"] == "a1"

    # Scenario B: a refused Save As from a listed script returns to that script.
    refused_ok_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "[Doc] a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true}});
        type("a1");
        el("btn-save-as").click();
        el("new-script-name-input").value = "bad";
        el("btn-new-script-create").click();
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true, status_error_text: "Invalid name"}});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    runs_b = [m for m in refused_ok_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert runs_b == [{"type": "run", "code": "a1", "scriptName": "[Doc] a"}]
    assert refused_ok_out["selectValue"] == "[Doc] a"

    # Scenario C: after a stale list, Save As prefills the storage name and a refused Save As still returns to [Doc] a.
    refused_stale_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "[Doc] a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true}});
        type("a1");
        el("btn-save").click();
        await deliver({json.dumps(stale_msg)});
        el("btn-save-as").click();
        sent.push({{type: "prefill", value: el("new-script-name-input").value}});
        el("new-script-name-input").value = "bad";
        el("btn-new-script-create").click();
        await deliver({{...{json.dumps(stale_msg)}, reply_to: lastReq}});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    prefills_c = [m["value"] for m in refused_stale_out["sent"] if isinstance(m, dict) and m.get("type") == "prefill"]
    assert prefills_c == ["a"]
    runs_c = [m for m in refused_stale_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert runs_c == [{"type": "run", "code": "a1", "scriptName": "[Doc] a"}]
    assert refused_stale_out["selectValue"] == ""

    # Scenario D: switching scripts before a Save As refusal arrives stays on the picked script.
    switched_refused_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "[Doc] a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true}});
        el("btn-save-as").click();
        el("new-script-name-input").value = "[Doc] copy";
        el("new-script-attach-check").checked = false;
        el("btn-new-script-create").click();
        el("script-select").value = "mine";
        el("script-select").trigger("change");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_both)}, selected_script_name: "[Doc] a", document_available: true, status_error_text: "Reserved prefix"}});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    runs_d = [m for m in switched_refused_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert runs_d == [{"type": "run", "code": "MINE", "scriptName": "mine"}]
    assert switched_refused_out["selectValue"] == "mine"

    # Scenario E: picking the Save As target again loads its stored text, so a late refusal keeps that name.
    sections_other = [
        {"id": "user", "title": "My Scripts", "scripts": {"mine": "MINE", "other": "OTHER"}},
        {"id": "document", "title": "This Document", "scripts": {"[Doc] a": "a0"}},
    ]
    returned_refused_out = _run_shell_scenario(
        f"""
        backend.focus = () => {{}};
        ctx.confirm = () => true;
        win.pywebview.api.notify_run = (code, _sid, _mode, _target, scriptName) => sent.push({{type: "run", code, scriptName}});
        await deliver({{type: "load", mode: "run_script", code: "MINE", selected_script_name: "mine", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_other)}, selected_script_name: "mine", document_available: true}});
        el("btn-save-as").click();
        el("new-script-name-input").value = "a";
        el("new-script-attach-check").checked = true;
        el("btn-new-script-create").click();
        el("script-select").value = "other";
        el("script-select").trigger("change");
        el("script-select").value = "[Doc] a";
        el("script-select").trigger("change");
        await deliver({json.dumps(stale_msg)});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    runs_e = [m for m in returned_refused_out["sent"] if isinstance(m, dict) and m.get("type") == "run"]
    assert runs_e == [{"type": "run", "code": "a0", "scriptName": "[Doc] a"}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_stamps_later_load_and_skips_save_run_before_session() -> None:
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0", "C": "c0"}}]
    before = _run_shell_scenario(
        """
        win.pywebview.api.notify_save = () => sent.push("save");
        win.pywebview.api.notify_run = () => sent.push("run");
        el("btn-save").click();
        el("btn-run").click();
        """,
    )
    assert before["sent"] == []

    recorded = _run_shell_scenario(
        f"""
        function note(kind, sid) {{ sent.push({{kind, sid}}); }}
        ctx.confirm = () => true;
        win.pywebview.api.notify_dirty = (dirty, sid) => note("dirty", sid);
        win.pywebview.api.notify_save_script = (code, sid) => note("save_script", sid);
        win.pywebview.api.notify_run = (code, sid) => note("run", sid);
        win.pywebview.api.notify_cancel = (sid) => note("cancel", sid);
        win.pywebview.api.notify_stop_run = (sid) => note("stop_run", sid);
        win.pywebview.api.request_scripts = (sid) => note("request_scripts", sid);
        win.pywebview.api.save_script = (name, code, origin, requested, sid) => note("save_script", sid);
        win.pywebview.api.select_script = (name, sid) => note("select_script", sid);
        win.pywebview.api.delete_script = (name, origin, sid) => note("delete_script", sid);
        win.pywebview.api.ask_unsaved = (name, sid) => note("ask_unsaved", sid);
        await deliverBatch([
          {{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "a"}},
          {{type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "b"}},
        ]);
        sent.length = 0;
        await deliver({{type: "scripts_list", session_id: "b", sections: {json.dumps(sections_b)}, selected_script_name: "B"}});
        type("b1");
        el("btn-save").click();
        el("btn-run").click();
        el("btn-cancel").click();
        el("script-select").value = "C";
        el("script-select").trigger("change");
        el("btn-delete-script").click();
        await deliver({{type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "b", run_in_flight: true}});
        el("btn-run").click();
        """,
        include_scripts_manager=True,
    )
    after = [m for m in recorded["sent"] if isinstance(m, dict) and "sid" in m]
    assert after
    assert all(m["sid"] == "b" for m in after)
    kinds = {m["kind"] for m in after}
    assert {"ask_unsaved", "delete_script", "stop_run"} <= kinds


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_save_ignores_unrelated_list_and_stays_dirty_on_own_error() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-save").click();
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_a)}, selected_script_name: "A", status_error_text: "Read-only"}});
        el("script-select").value = "B";
        el("script-select").trigger("change");
        """,
        include_scripts_manager=True,
    )
    assert out["dirty"] is True
    assert [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "ask_unsaved"] == [
        {"type": "ask_unsaved", "name": "A"}
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_save_as_keeps_new_name_across_stale_first_save_list() -> None:
    sections_a = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0"}}]
    sections_a_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a1"}}]
    for first_reply_error in ("", "First save failed"):
        err_field = f', status_error_text: {json.dumps(first_reply_error)}' if first_reply_error else ""
        out = _run_shell_scenario(
            f"""
            backend.focus = () => {{}};
            await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
            await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_a)}, selected_script_name: "A"}});
            type("a1");
            el("btn-save").click();
            const firstReq = lastReq;
            el("btn-save-as").click();
            el("new-script-name-input").value = "three";
            el("btn-new-script-create").click();
            await deliver({{type: "scripts_list", session_id: "s1", reply_to: firstReq, sections: {json.dumps(sections_a_saved)}, selected_script_name: "A"{err_field}}});
            sent.push({{type: "shown", name: win.waShownScript()}});
            el("btn-save").click();
            """,
            include_scripts_manager=True,
        )
        assert [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "shown"] == [
            {"type": "shown", "name": "three"}
        ]
        saves = [(m["name"], m["code"]) for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
        assert saves == [("A", "a1"), ("three", "a1"), ("three", "a1")]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_unsaved_question_save_locks_until_matching_reply_or_error() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a1", "B": "b0"}}]

    # Unrelated list and run error keep editor locked; matching list unlocks and switches to B.
    ok_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a1");
        el("script-select").value = "B";
        el("script-select").trigger("change");
        await deliver({{type: "unsaved_choice", choice: "save"}});
        type("lost");
        snap("after_save_choice");
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("still_lost");
        snap("after_unrelated_list");
        await deliver({{type: "error", action: "run", message: "run boom", session_id: "s1"}});
        snap("after_run_error");
        await deliver({{type: "error", reply_to: lastReq - 1, message: "old save boom", session_id: "s1"}});
        snap("after_stale_error");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        """,
        include_scripts_manager=True,
    )
    for key in ("after_save_choice", "after_unrelated_list", "after_run_error", "after_stale_error"):
        assert ok_out["snaps"][key]["readOnly"] is True
        assert ok_out["snaps"][key]["text"] == "a1"
    assert ok_out["readOnly"] is False
    assert ok_out["selectValue"] == "B"
    assert ok_out["text"] == "b0"

    # Matching error unlocks and keeps edited text on A.
    err_out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a1");
        el("script-select").value = "B";
        el("script-select").trigger("change");
        await deliver({{type: "unsaved_choice", choice: "save"}});
        type("lost");
        await deliver({{type: "error", reply_to: lastReq, message: "save timed out", session_id: "s1"}});
        """,
        include_scripts_manager=True,
    )
    assert err_out["readOnly"] is False
    assert err_out["selectValue"] == "A"
    assert err_out["text"] == "a1"
    assert err_out["dirty"] is True

    # A second Save or Save As under the unsaved-question lock moves the lock to the new request number.
    for trigger in (
        'el("btn-save").click();',
        'el("btn-save-as").click(); el("new-script-name-input").value = "C"; el("btn-new-script-create").click();',
    ):
        sections_c = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a1", "B": "b0", "C": "a1"}}]
        second_out = _run_shell_scenario(
            f"""
            backend.focus = () => {{}};
            await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
            await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
            type("a1");
            el("script-select").value = "B";
            el("script-select").trigger("change");
            await deliver({{type: "unsaved_choice", choice: "save"}});
            const r1 = lastReq;
            {trigger}
            const r2 = lastReq;
            await deliver({{type: "scripts_list", session_id: "s1", reply_to: r1, sections: {json.dumps(sections_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
            snap("after_reply1");
            type("typed_in_gap");
            snap("typed");
            await deliver({{type: "scripts_list", session_id: "s1", reply_to: r2, sections: {json.dumps(sections_c)}, selected_script_name: "A", status_ok_text: "Saved"}});
            """,
            include_scripts_manager=True,
        )
        assert second_out["snaps"]["after_reply1"] == {
            "text": "a1",
            "readOnly": True,
            "dataDisabled": True,
            "plainDisabled": True,
        }
        assert second_out["snaps"]["typed"]["text"] == "a1"
        assert second_out["snaps"]["typed"]["readOnly"] is True
        assert second_out["readOnly"] is False
        assert second_out["selectValue"] == "B"
        assert second_out["text"] == "b0"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_delete_tagged_error_restores_name_across_late_list() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0"}}]

    late_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        const delReq = lastReq;
        await deliver({{type: "error", reply_to: delReq, message: "The script list update timed out.", session_id: "s1"}});
        sent.push({{shown_after_error: win.waShownScript()}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: delReq, sections: {json.dumps(sections_b)}, selected_script_name: "B"}});
        sent.push({{shown_after_late_list: win.waShownScript()}});
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"shown_after_error": "A"} in late_out["sent"]
    assert {"shown_after_late_list": "A"} in late_out["sent"]
    assert [m for m in late_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"] == [
        {"type": "save_script", "name": "A", "code": "a0", "origin": "user", "requested": False}
    ]

    save_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-delete-script").click();
        await deliver({{type: "error", reply_to: lastReq, message: "Delete failed", session_id: "s1"}});
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert [m for m in save_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"] == [
        {"type": "save_script", "name": "A", "code": "a_edit", "origin": "user", "requested": False}
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_delete_ignores_unrelated_list_before_own_reply() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a_edit");
        el("btn-delete-script").click();
        const delReq = lastReq;
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        sent.push({{shown_after_unrelated: win.waShownScript(), text}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: delReq, sections: {json.dumps(sections_b)}, selected_script_name: "B", status_ok_text: "deleted"}});
        sent.push({{shown_after_delete_reply: win.waShownScript(), text}});
        """,
        include_scripts_manager=True,
    )
    assert {"shown_after_unrelated": "", "text": "a_edit"} in out["sent"]
    assert {"shown_after_delete_reply": "B", "text": "b0"} in out["sent"]
    assert out["selectValue"] == "B"
    assert out["text"] == "b0"
    assert [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "select_script" and m.get("name") == ""] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_untagged_error_keeps_pending_save_dirty_clear() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_saved = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a1", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a1");
        el("btn-save").click();
        await deliver({{type: "error", message: "The script list update timed out.", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(sections_saved)}, selected_script_name: "A", status_ok_text: "Saved"}});
        """,
        include_scripts_manager=True,
    )
    assert out["dirty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_load_hides_open_script_modal_without_focusing_editor() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        let focused = 0;
        backend.focus = () => {{ focused += 1; }};
        el("new-script-modal").classList.add("toolbar-hidden");
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-save-as").click();
        sent.push({{type: "before", hidden: el("new-script-modal").classList.contains("toolbar-hidden")}});
        await deliver({{type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "s2"}});
        sent.push({{type: "after", hidden: el("new-script-modal").classList.contains("toolbar-hidden"), focused}});
        """,
        include_scripts_manager=True,
    )
    assert [m for m in out["sent"] if isinstance(m, dict) and m.get("type") in ("before", "after")] == [
        {"type": "before", "hidden": False},
        {"type": "after", "hidden": True, "focused": 0},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_delete_reply_keeps_text_typed_after_switching_scripts() -> None:
    sections = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0", "C": "c0"}}]
    after_delete = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0", "C": "c0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        const delReq = lastReq;
        el("script-select").value = "B";
        el("script-select").trigger("change");
        type("b_typed");
        await deliver({{type: "scripts_list", session_id: "s1", reply_to: delReq, sections: {json.dumps(after_delete)}, selected_script_name: "B", status_ok_text: "deleted"}});
        """,
        include_scripts_manager=True,
    )
    assert out["text"] == "b_typed"
    assert out["dirty"] is True
    assert out["selectValue"] == "B"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_older_list_does_not_rename_script_while_delete_is_in_flight() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    sections_b = [{"id": "user", "title": "My Scripts", "scripts": {"B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_b)}, selected_script_name: "B"}});
        sent.push({{shown: win.waShownScript(), text}});
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"shown": "", "text": "a0"} in out["sent"]
    saves = [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves == [{"type": "save_script", "name": "A", "code": "a0", "origin": "user", "requested": False}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_request_save_keeps_current_name_when_later_load_shares_the_poll() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        type("a_edit");
        await deliverBatch([
          {{type: "request_save", session_id: "s1"}},
          {{type: "load", mode: "run_script", code: "b0", selected_script_name: "B", session_id: "s2"}},
        ]);
        """,
        include_scripts_manager=True,
    )
    saves = [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves == [{"type": "save_script", "name": "A", "code": "a_edit", "origin": "user", "requested": True}]
    assert out["text"] == "b0"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_run_stored_then_save_list_in_one_poll_keeps_saved_text() -> None:
    sections = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a0", "b": "b0"}}]
    saved = [{"id": "user", "title": "My Scripts", "scripts": {"a": "a2", "b": "b0"}}]
    out = _run_shell_scenario(
        f"""
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "a", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections)}, selected_script_name: "a"}});
        type("a1");
        el("btn-run").click();
        type("a2");
        el("btn-save").click();
        await deliverBatch([
          {{type: "script_stored", session_id: "s1", name: "a", code: "a1"}},
          {{type: "scripts_list", session_id: "s1", reply_to: lastReq, sections: {json.dumps(saved)}, selected_script_name: "a", status_ok_text: "Saved"}},
        ]);
        snap("after_save");
        el("script-select").value = "b";
        el("script-select").trigger("change");
        el("script-select").value = "a";
        el("script-select").trigger("change");
        """,
        include_scripts_manager=True,
    )
    assert out["snaps"]["after_save"]["text"] == "a2"
    assert out["text"] == "a2"
    assert out["dirty"] is False
    assert out["selectValue"] == "a"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_delete_error_keeps_newer_selection() -> None:
    sections = [
        {"id": "user", "title": "My Scripts", "scripts": {"B": "b0"}},
        {"id": "document", "title": "This Document", "scripts": {"[Doc] A": "a0"}},
    ]
    switch_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "[Doc] A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", document_available: true, sections: {json.dumps(sections)}, selected_script_name: "[Doc] A"}});
        el("btn-delete-script").click();
        const delReq = lastReq;
        el("script-select").value = "B";
        el("script-select").trigger("change");
        await deliver({{type: "error", reply_to: delReq, message: "Delete failed", session_id: "s1"}});
        // Save As's attach checkbox reflects currentOrigin; Save itself reads scriptIndex.
        el("btn-save-as").click();
        sent.push({{shown: win.waShownScript(), attach: el("new-script-attach-check").checked}});
        el("btn-new-script-cancel").click();
        type("b_edit");
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"shown": "B", "attach": False} in switch_out["sent"]
    assert switch_out["selectValue"] == "B"
    assert [m for m in switch_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"] == [
        {"type": "save_script", "name": "B", "code": "b_edit", "origin": "user", "requested": False}
    ]

    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    save_as_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        const delReq = lastReq;
        el("btn-save-as").click();
        el("new-script-name-input").value = "X";
        el("btn-new-script-create").click();
        await deliver({{type: "error", reply_to: delReq, message: "Delete failed", session_id: "s1"}});
        sent.push({{shown: win.waShownScript()}});
        type("x_edit");
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"shown": "X"} in save_as_out["sent"]
    saves = [m for m in save_as_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves[-1] == {"type": "save_script", "name": "X", "code": "x_edit", "origin": "user", "requested": False}

    both_fail_out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        const delReq = lastReq;
        el("btn-save-as").click();
        el("new-script-name-input").value = "X";
        el("btn-new-script-create").click();
        const saveReq = lastReq;
        await deliver({{type: "error", reply_to: delReq, message: "Delete failed", session_id: "s1"}});
        sent.push({{afterDeleteError: win.waShownScript()}});
        await deliver({{type: "error", reply_to: saveReq, message: "Save failed", session_id: "s1"}});
        sent.push({{afterSaveAsError: win.waShownScript()}});
        type("edit");
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"afterDeleteError": "X"} in both_fail_out["sent"]
    assert {"afterSaveAsError": "A"} in both_fail_out["sent"]
    both_fail_saves = [m for m in both_fail_out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert both_fail_saves[-1] == {"type": "save_script", "name": "A", "code": "edit", "origin": "user", "requested": False}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_delete_error_then_list_in_one_poll_keeps_shown_script() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        await deliverBatch([
          {{type: "error", session_id: "s1", reply_to: lastReq, message: "The script list update timed out."}},
          {{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}},
        ]);
        sent.push({{shown: win.waShownScript(), select: el("script-select").value}});
        """,
        include_scripts_manager=True,
    )
    assert {"shown": "A", "select": "A"} in out["sent"]
    assert [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "select_script" and m.get("name") == ""] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_save_as_during_delete_keeps_new_name_across_older_list() -> None:
    sections_ab = [{"id": "user", "title": "My Scripts", "scripts": {"A": "a0", "B": "b0"}}]
    out = _run_shell_scenario(
        f"""
        ctx.confirm = () => true;
        backend.focus = () => {{}};
        await deliver({{type: "load", mode: "run_script", code: "a0", selected_script_name: "A", session_id: "s1"}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        el("btn-delete-script").click();
        el("btn-save-as").click();
        el("new-script-name-input").value = "X";
        el("btn-new-script-create").click();
        sent.push({{shown_after_save_as: win.waShownScript()}});
        await deliver({{type: "scripts_list", session_id: "s1", sections: {json.dumps(sections_ab)}, selected_script_name: "A"}});
        sent.push({{shown_after_old_list: win.waShownScript()}});
        type("x_more");
        el("btn-save").click();
        """,
        include_scripts_manager=True,
    )
    assert {"shown_after_save_as": "X"} in out["sent"]
    assert {"shown_after_old_list": "X"} in out["sent"]
    saves = [m for m in out["sent"] if isinstance(m, dict) and m.get("type") == "save_script"]
    assert saves[-1] == {"type": "save_script", "name": "X", "code": "x_more", "origin": "user", "requested": False}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_earlier_save_reply_does_not_clear_dirty_or_unlock() -> None:
    out = _run_shell_scenario(
        """
        win.pywebview.api.notify_save = (code, _plain, _binding, _action, _sid, _mode, _target, _name, req) => {
          sent.push({type: "save", code, req});
        };
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s"});
        type("ab");
        el("btn-save").click();
        type("abc");
        await deliver({type: "request_save", session_id: "s"});
        const req1 = sent.find((m) => typeof m === "object" && m.type === "save").req;
        const req2 = sent.filter((m) => typeof m === "object" && m.type === "save")[1].req;
        await deliver({type: "saved", session_id: "s", reply_to: req1});
        snap("after_first_reply");
        await deliver({type: "error", session_id: "s", reply_to: req2, message: "failed"});
        snap("after_second_error");
        """
    )
    assert out["snaps"]["after_first_reply"]["readOnly"] is True
    assert out["dirty"] is True
    assert out["snaps"]["after_second_error"]["readOnly"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_editor_shell_notify_dirty_carries_increasing_seq() -> None:
    out = _run_shell_scenario(
        """
        win.pywebview.api.notify_dirty = (dirty, _sid, _mode, _target, seq) => {
          sent.push({dirty, seq});
        };
        await deliver({type: "load", mode: "calc_cell", code: "a", session_id: "s"});
        type("ab");
        el("btn-save").click();
        await deliver({type: "saved", session_id: "s"});
        type("abc");
        """
    )
    dirty_events = [m for m in out["sent"] if isinstance(m, dict) and "seq" in m]
    assert dirty_events == [{"dirty": True, "seq": 1}, {"dirty": False, "seq": 2}, {"dirty": True, "seq": 3}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_shell_save_error_does_not_collide_with_save_as_request_id() -> None:
    out = _run_shell_scenario(
        """
        backend.focus = () => {};
        win.pywebview.api.notify_dirty = (dirty) => sent.push({type: "dirty", dirty});
        win.pywebview.api.notify_save_script = (code, _sid, _mode, _target, name, req) => {
          sent.push({type: "shell_save", name, req});
        };
        win.pywebview.api.save_script = (name, code, origin, requested, _sid, request) => {
          lastReq = request;
          sent.push({type: "save_script", name, code, request});
        };
        await deliver({type: "load", mode: "run_script", code: "", selected_script_name: "", session_id: "s1"});
        await deliver({type: "scripts_list", session_id: "s1", sections: [], selected_script_name: ""});
        type("mine");
        el("btn-save").click();
        el("btn-save-as").click();
        el("new-script-name-input").value = "X";
        el("btn-new-script-create").click();
        const shellReq = sent.find((m) => m.type === "shell_save").req;
        await deliver({type: "error", session_id: "s1", action: "save", reply_to: shellReq, message: "No script is selected."});
        sent.push({type: "after_error", shown: win.waShownScript()});
        await deliver({
          type: "scripts_list",
          session_id: "s1",
          reply_to: lastReq,
          sections: [{"id": "user", "title": "My Scripts", "scripts": {"X": "mine"}}],
          selected_script_name: "X",
          status_ok_text: "Saved",
        });
        sent.push({type: "after_list", value: win.editor.getValue(), shown: win.waShownScript(), dirty: win.waEditorUi.isDirty()});
        """,
        include_scripts_manager=True,
    )
    dicts = [m for m in out["sent"] if isinstance(m, dict)]
    shell_save = next(m for m in dicts if m.get("type") == "shell_save")
    save_as = next(m for m in dicts if m.get("type") == "save_script")
    after_error = next(m for m in dicts if m.get("type") == "after_error")
    after_list = next(m for m in dicts if m.get("type") == "after_list")
    assert shell_save["req"] != save_as["request"]
    assert after_error == {"type": "after_error", "shown": "X"}
    assert after_list == {"type": "after_list", "value": "mine", "shown": "X", "dirty": False}
