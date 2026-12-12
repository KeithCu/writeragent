# WriterAgent - tests for notebook cell registry

from __future__ import annotations

from dataclasses import asdict
import json
from unittest.mock import MagicMock

import pytest

from plugin.notebook.cell_registry import (
    NOTEBOOK_REGISTRY_UDPROP,
    NOTEBOOK_SOURCE_PATH_UDPROP,
    NotebookCodeCell,
    NotebookDocState,
    cell_id_from_hex,
    find_cell_by_hex,
    has_notebook_registry,
    insert_output_start_bookmark,
    load_registry,
    new_code_cell_entry,
    save_notebook_source_path,
    save_registry,
    state_from_json,
)


from plugin.doc.udprops import get_document_property  # noqa: E402
from tests.doc.udprops_fakes import (  # noqa: E402
    DocWithUserDefinedProperties,
    UserDefinedProperties,
)


def test_state_json_round_trip():
    cell = new_code_cell_entry(0, 1, "nb_cell_0_code")
    state = NotebookDocState(source_path="/tmp/a.ipynb", code_cells=[cell], next_execution_count=2)
    raw = json.dumps(asdict(state), separators=(",", ":"))
    restored = state_from_json(raw)
    assert restored is not None
    assert restored.source_path == "/tmp/a.ipynb"
    assert len(restored.code_cells) == 1
    assert restored.code_cells[0].cell_id == cell.cell_id
    assert restored.code_cells[0].code_field_name == "nb_cell_0_code"
    assert restored.code_cells[0].execution_count == 1
    assert restored.code_cells[0].output_start_bookmark.startswith("nb_out_")
    assert restored.next_execution_count == 2


def test_state_from_json_infers_next_execution_count():
    cell = new_code_cell_entry(0, 3, "nb_cell_0_code")
    raw = json.dumps({"version": 1, "source_path": "", "code_cells": [asdict(cell)]})
    restored = state_from_json(raw)
    assert restored is not None
    assert restored.next_execution_count == 4


def test_state_from_json_bad_next_execution_count_falls_back():
    cell = new_code_cell_entry(0, 3, "nb_cell_0_code")
    raw = json.dumps({"version": 1, "next_execution_count": "n/a", "code_cells": [asdict(cell)]})
    restored = state_from_json(raw)
    assert restored is not None
    assert restored.next_execution_count == 4


def test_new_code_cell_entry_bookmark_name_matches_id():
    cell = new_code_cell_entry(2, None, "nb_cell_2_code")
    assert cell.output_start_bookmark == f"nb_out_{cell.cell_id.replace('-', '')}"


def test_state_from_json_corrupt_returns_none():
    assert state_from_json("{not json") is None
    assert state_from_json('{"version": 99, "code_cells": []}') is None
    assert state_from_json('{"version": true, "code_cells": []}') is None
    assert state_from_json("") is None
    # Self-authored registry is json.dumps; do not accept Python literals via repair.
    assert state_from_json("{'version': 1, 'code_cells': []}") is None


def test_state_from_json_skips_bad_cell_keeps_valid():
    valid_cell = new_code_cell_entry(0, 1, "nb_cell_0_code")
    bad_cell = {"index": 1, "code_field_name": "nb_cell_1_code"}  # missing cell_id
    raw = json.dumps({"version": 1, "code_cells": [bad_cell, asdict(valid_cell)]})
    restored = state_from_json(raw)
    assert restored is not None
    assert len(restored.code_cells) == 1
    assert restored.code_cells[0].cell_id == valid_cell.cell_id


def test_state_from_json_all_bad_cells_returns_empty_code_cells():
    raw = json.dumps({"version": 1, "code_cells": [{"index": 0}]})
    restored = state_from_json(raw)
    assert restored is not None
    assert len(restored.code_cells) == 0


def test_state_from_json_non_list_code_cells():
    raw = json.dumps({"version": 1, "code_cells": {"a": 1}})
    restored = state_from_json(raw)
    assert restored is not None
    assert restored.code_cells == []


def test_load_save_registry_on_mock_doc(monkeypatch):
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    monkeypatch.setattr("plugin.doc.udprops.uno.getConstantByName", lambda _name: 1)

    cell = new_code_cell_entry(0, None, "nb_cell_0_code")
    state = NotebookDocState(source_path="/x.ipynb", code_cells=[cell])
    save_registry(doc, state)
    save_notebook_source_path(doc, "/x.ipynb")

    loaded = load_registry(doc)
    assert loaded is not None
    assert loaded.code_cells[0].cell_id == cell.cell_id
    assert get_document_property(doc, NOTEBOOK_REGISTRY_UDPROP) is not None
    assert get_document_property(doc, NOTEBOOK_SOURCE_PATH_UDPROP) == "/x.ipynb"


def test_save_registry_stamps_current_version(monkeypatch):
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    monkeypatch.setattr("plugin.doc.udprops.uno.getConstantByName", lambda _name: 1)

    state = NotebookDocState(version=99, code_cells=[new_code_cell_entry(0, None, "nb_cell_0_code")])
    save_registry(doc, state)

    loaded = load_registry(doc)
    assert loaded is not None
    assert loaded.version == 1


def test_has_notebook_registry_false_when_missing():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    assert has_notebook_registry(doc) is False


def test_has_notebook_registry_true_with_code_cells(monkeypatch):
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    monkeypatch.setattr("plugin.doc.udprops.uno.getConstantByName", lambda _name: 1)
    save_registry(doc, NotebookDocState(code_cells=[new_code_cell_entry(0, None, "nb_cell_0_code")]))
    assert has_notebook_registry(doc) is True


def test_insert_output_start_bookmark():
    doc = MagicMock()
    bookmarks = MagicMock()
    bookmarks.hasByName.return_value = False
    doc.getBookmarks.return_value = bookmarks
    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor
    doc.getText.return_value = text
    bm = MagicMock()
    doc.createInstance.return_value = bm

    assert insert_output_start_bookmark(doc, "nb_out_abc123") is True
    text.insertTextContent.assert_called_once()
    assert bm.Name == "nb_out_abc123"


def test_insert_output_start_bookmark_existing_name_ok():
    doc = MagicMock()
    bookmarks = MagicMock()
    bookmarks.hasByName.return_value = True
    doc.getBookmarks.return_value = bookmarks
    assert insert_output_start_bookmark(doc, "nb_out_existing") is True
    doc.getText.assert_not_called()


def test_insert_output_start_bookmark_propagates_disposal():
    from plugin.framework.errors import DocumentDisposedError

    doc = MagicMock()
    doc.getBookmarks.side_effect = DocumentDisposedError("closed", object_type="Document")
    with pytest.raises(DocumentDisposedError):
        insert_output_start_bookmark(doc, "nb_out_closed")


def test_insert_output_start_bookmark_runtime_error_returns_false():
    doc = MagicMock()
    doc.getBookmarks.side_effect = RuntimeError("no bookmarks")
    assert insert_output_start_bookmark(doc, "nb_out_error") is False


def test_notebook_code_cell_from_dict():
    d = {
        "cell_id": "a",
        "index": 1,
        "code_field_name": "nb_cell_1_code",
        "execution_count": "3",
        "output_start_bookmark": "nb_out_a",
        "last_run_status": "ok",
    }
    cell = NotebookCodeCell.from_dict(d)
    assert cell is not None
    assert cell.last_run_status == "ok"
    assert cell.execution_count == 3


def test_cell_id_from_hex():
    from plugin.notebook.cell_registry import cell_id_to_hex

    assert cell_id_from_hex("12345678123412341234123456789abc") == "12345678-1234-1234-1234-123456789abc"
    assert cell_id_to_hex("12345678-1234-1234-1234-123456789abc") == "12345678123412341234123456789abc"
    # Uppercase and leading/trailing whitespace
    assert cell_id_from_hex("  12345678123412341234123456789ABC  ") == "12345678-1234-1234-1234-123456789abc"
    # Invalid length
    assert cell_id_from_hex("1234") is None
    assert cell_id_from_hex("12345678123412341234123456789abcdef") is None
    # Non-hex character
    assert cell_id_from_hex("12345678123412341234123456789abg") is None
    # Empty string or None
    assert cell_id_from_hex("") is None
    assert cell_id_from_hex(None) is None


def test_find_cell_by_hex():
    cell1 = new_code_cell_entry(0, 1, "nb_cell_0_code")
    cell2 = new_code_cell_entry(1, 2, "nb_cell_1_code")
    state = NotebookDocState(code_cells=[cell1, cell2])

    hex1 = cell1.cell_id.replace("-", "")
    hex2 = cell2.cell_id.replace("-", "")

    # Exact match lookup
    assert find_cell_by_hex(state, hex1) == cell1
    assert find_cell_by_hex(state, hex2) == cell2

    # Case-insensitive & whitespace tolerant lookup
    assert find_cell_by_hex(state, f"  {hex1.upper()}  ") == cell1

    # Non-existent valid hex ID
    assert find_cell_by_hex(state, "00000000000000000000000000000000") is None

    # Invalid hex string inputs
    assert find_cell_by_hex(state, "invalid_hex") is None
    assert find_cell_by_hex(state, "") is None
