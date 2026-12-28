# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometric Recalc Order: list-diff, splice, attach map, unanimous-ours strip."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from plugin.calc.calc_addin_data import split_python_addin_data_args
from plugin.calc.python.cell_discovery import MAX_PYTHON_CELLS_FOUND
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.python.function import CellContext
from plugin.calc.python.workbook_state import WorkbookState
from plugin.calc.address_utils import local_a1
from plugin.calc.python.geometric_recalc import (
    GEOMETRIC_REGISTRY_PROP,
    EvalIndexKey,
    GeometricCell,
    GeometricRecord,
    after_py_cell_save,
    compute_eval_index,
    compute_sheet_repair,
    _RUNTIME,
    ensure_geometric_strip_index_for_eval,
    load_geometric_registry_for_doc,
    maybe_geometric_on_document_open,
    maybe_strip_geometric_eval_args,
    notify_geometric_cap_hit,
    reconcile,
    reconcile_geometric_sheet,
    replace_geometric_strip_safe,
    reset_geometric_runtime_for_tests,
    save_geometric_registry_for_doc,
)
from plugin.calc.python.geometric_recalc_core import (
    arg_overlaps_box,
    formula_data_args,
    rebuild_formula_with_data_args,
    same_cell_ref,
)
from plugin.scripting.session_manager import calc_workbook_base_session_id


WB = "calc:file:///pipe.ods"


def _wb_doc(url: str = "file:///pipe.ods") -> object:
    """Caller document stub."""
    from plugin.tests.testing_utils import CalcDocStub

    return CalcDocStub(url=url)


def _eval_cell(doc: object, *, on_main: bool = True) -> CellContext:
    """The CellContext fields the strip reads, as build_cell_context sets them for a =PY() call from *doc*."""
    state = WorkbookState.for_doc(doc) if on_main else WorkbookState.known(doc)
    return CellContext(
        ctx=None,
        on_main=on_main,
        doc=doc,
        state=state,
        session_id=None,
        init_kwargs={},
        scoped_dir=None,
        origin=None,
        is_matrix=False,
    )


def _cell(addr: str, formula: str, code: str | None = None) -> GeometricCell:
    if code is None:
        parts = PyFormula.parse(formula)
        code = parts.code if parts is not None else ""
    return GeometricCell(address=addr, formula=formula, resolved_code=code)


def _repair(
    cells: list[GeometricCell],
    records: dict[str, GeometricRecord] | None = None,
    *,
    sheet_name: str = "Sheet1",
):
    return compute_sheet_repair(
        cells,
        records,
        sheet_name=sheet_name,
    )


def _safe_after_patches(cells: list[GeometricCell], result, workbook_key: str = WB) -> frozenset[EvalIndexKey]:
    patches, records = result
    patches_by_addr = {p.address: p.new_formula for p in patches}
    patched = [
        GeometricCell(
            address=cell.address,
            formula=patches_by_addr.get(cell.address, cell.formula),
            resolved_code=cell.resolved_code,
        )
        for cell in cells
    ]
    return compute_eval_index(patched, records, workbook_key)


def _patch_map(result):
    patches, _records = result
    return {p.address: p for p in patches}


def _key(code: str, n_args: int, workbook_key: str = WB) -> EvalIndexKey:
    return EvalIndexKey(workbook_key, code, n_args)


def test_local_a1_and_same_cell_ref():
    assert local_a1("A1") == "A1"
    assert local_a1("$A$1") == "A1"
    assert local_a1("Sheet1.A1") == "A1"
    assert local_a1("Sheet1.$B$2") == "B2"
    assert same_cell_ref("$A$1", "A1")
    assert same_cell_ref("Sheet1.A1", "A1")
    assert not same_cell_ref("A1", "A2")


def test_empty_list():
    patches, records = _repair([])
    assert patches == ()
    assert records == {}


def test_one_cell_no_predecessor():
    patches, records = _repair([_cell("A1", '=PY("df = load()")')])
    assert patches == ()
    assert records == {}


def test_two_cells_append_predecessor():
    result = _repair(
        [
            _cell("A1", '=PY("df = load()")'),
            _cell("A2", '=PY("df = clean(df)")'),
        ]
    )
    patches = _patch_map(result)
    assert "A1" not in patches
    assert patches["A2"].action == "append"
    assert patches["A2"].new_formula == '=PY("df = clean(df)";A1)'
    _patches, records = result
    assert records["A2"].predecessor == "A1"


def test_other_sheet_ref_is_not_a_local_cycle():
    cells = [
        _cell("A1", '=PY("x"; Sheet2.A2)'),
        _cell("A2", '=PY("y")'),
    ]
    result = _repair(cells, sheet_name="Sheet1")
    patches = _patch_map(result)
    assert "A2" in patches
    assert patches["A2"].new_formula == '=PY("y";A1)'


def test_quoted_same_sheet_ref_is_a_local_cycle():
    cells = [
        _cell("A1", '=PY("x"; \'Sheet1\'.A2)'),
        _cell("A2", '=PY("y")'),
    ]
    result = _repair(cells, sheet_name="Sheet1")
    patches = _patch_map(result)
    assert "A2" not in patches
    _patches, records = result
    assert "A2" not in records


def test_reverse_ref_skips_attach_to_avoid_cycle():
    """A1 already names A2 — do not splice ;A1 onto A2 (Err:522)."""
    result = _repair(
        [
            _cell("A1", '=PY("x = 1"; A2)'),
            _cell("A2", '=PY("y = x")'),
        ]
    )
    assert "A2" not in _patch_map(result)
    _patches, records = result
    assert "A2" not in records


def test_reverse_ref_removes_ours_field():
    """Ours ;A1 on A2 plus A1 naming A2 → remove-field so the cycle is not ours."""
    result = _repair(
        [
            _cell("A1", '=PY("x = 1"; A2)'),
            _cell("A2", '=PY("y = x"; A1)'),
        ],
        {"A2": GeometricRecord(predecessor="A1")},
    )
    patches = _patch_map(result)
    assert patches["A2"].action == "remove"
    _patches, records = result
    assert "A2" not in records


def test_expression_code_gets_no_predecessor():
    result = _repair([_cell("A5", '=PY("x = 1")'), _cell("A6", "=PY(A1&B1;C1)")])
    assert "A6" not in _patch_map(result)
    _patches, records = result
    assert "A6" not in records


def test_expression_code_loses_recorded_predecessor():
    result = _repair(
        [_cell("A5", '=PY("x = 1")'), _cell("A6", "=PY(A1&B1;C1;A5)")],
        {"A6": GeometricRecord(predecessor="A5")},
    )
    patch_a6 = _patch_map(result)["A6"]
    assert patch_a6.action == "remove"
    assert patch_a6.new_formula == "=PY(A1&B1;C1)"
    _patches, records = result
    assert "A6" not in records


def test_expression_code_keeps_user_argument_when_record_does_not_match():
    result = _repair(
        [_cell("A5", '=PY("x = 1")'), _cell("A6", "=PY(A1&B1;C1)")],
        {"A6": GeometricRecord(predecessor="A5")},
    )
    assert "A6" not in _patch_map(result)


def test_pred_range_covering_successor_skips_attach():
    result = _repair(
        [
            _cell("A1", '=PY("np.sum(data)"; A2:A5)'),
            _cell("A2", '=PY("y = 1")'),
        ]
    )
    _patches, records = result
    assert "A2" not in records
    assert "A2" not in _patch_map(result)


def test_pred_code_in_cell_ref_to_successor_skips_attach():
    cells = [
        GeometricCell("A1", "=PY(A2)", resolved_code="x = 1"),
        _cell("A2", '=PY("y = x")'),
    ]
    _patches, records = _repair(cells)
    assert "A2" not in records


@pytest.mark.parametrize("chain_len", [3, 4])
def test_reverse_ref_chain_skips_attach(chain_len: int):
    """A1 -> A{N}; A2..A{N-1} attach sequentially; A{N} must not attach (A1->A{N}->A{N-1}->...->A1 cycle)."""
    cells = [_cell("A1", f'=PY("c1"; A{chain_len})')] + [
        _cell(f"A{idx}", f'=PY("c{idx}")') for idx in range(2, chain_len + 1)
    ]
    result = _repair(cells)
    patches = _patch_map(result)
    for idx in range(2, chain_len):
        addr = f"A{idx}"
        assert addr in patches
        assert patches[addr].new_formula == f'=PY("c{idx}";A{idx - 1})'
    last = f"A{chain_len}"
    assert last not in patches
    _patches, records = result
    assert last not in records


def test_range_arg_3_cell_cycle_skips_attach():
    """A1 -> A2:A4 covers A2; A2 must not attach to A1."""
    cells = [
        _cell("A1", '=PY("x"; A2:A4)'),
        _cell("A2", '=PY("y")'),
        _cell("A3", '=PY("z")'),
    ]
    result = _repair(cells)
    patches = _patch_map(result)
    assert "A2" not in patches
    _patches, records = result
    assert "A2" not in records


def test_code_in_cell_3_cell_cycle_skips_attach():
    """A1 =PY(A3); A2 attaches to A1; A3 must not attach to A2."""
    cells = [
        GeometricCell("A1", "=PY(A3)", resolved_code="x = 1"),
        _cell("A2", '=PY("y")'),
        _cell("A3", '=PY("z")'),
    ]
    result = _repair(cells)
    patches = _patch_map(result)
    assert "A2" in patches
    assert "A3" not in patches
    _patches, records = result
    assert "A3" not in records


def test_diamond_still_attaches():
    """Diamond topology (no cycle): A1, A2(A1), A3(A1), A4(A2, A3) chaining sequentially."""
    cells = [
        _cell("A1", '=PY("a")'),
        _cell("A2", '=PY("b"; A1)'),
        _cell("A3", '=PY("c"; A1)'),
        _cell("A4", '=PY("d")'),
    ]
    result = _repair(cells)
    patches = _patch_map(result)
    # A4 desired is A3; A3 reaches A1 (not A4), so A4 attaching to A3 does not cycle
    assert "A4" in patches
    assert patches["A4"].new_formula == '=PY("d";A3)'


def test_acyclic_after_repair_dfs():
    """All repaired chains across arbitrary configurations produce acyclic graphs."""
    cells = [
        _cell("A1", '=PY("a"; A3)'),
        _cell("A2", '=PY("b")'),
        _cell("A3", '=PY("c")'),
        _cell("A4", '=PY("d"; A1)'),
    ]
    result = _repair(cells)
    patches = _patch_map(result)
    formulas = {c.address: patches[c.address].new_formula if c.address in patches else c.formula for c in cells}
    # Check that following formula_data_args on local cells has no cycle
    adj: dict[str, list[str]] = {}
    for c in cells:
        args = formula_data_args(formulas[c.address]) or []
        adj[local_a1(c.address)] = [local_a1(a) for a in args if local_a1(a) in {local_a1(x.address) for x in cells}]

    visited: set[str] = set()
    rec_stack: set[str] = set()

    def has_cycle(v: str) -> bool:
        visited.add(v)
        rec_stack.add(v)
        for neighbor in adj.get(v, []):
            if neighbor not in visited:
                if has_cycle(neighbor):
                    return True
            elif neighbor in rec_stack:
                return True
        rec_stack.remove(v)
        return False

    for c in cells:
        k = local_a1(c.address)
        if k not in visited:
            assert not has_cycle(k)


def test_insert_in_middle_retargets_successor():
    cells = [
        _cell("A1", '=PY("a")'),
        _cell("A2", '=PY("b")'),
        _cell("A3", '=PY("c";A1)'),
    ]
    records = {"A3": GeometricRecord(predecessor="A1")}
    result = _repair(cells, records)
    patches = _patch_map(result)
    assert patches["A2"].new_formula == '=PY("b";A1)'
    assert patches["A3"].action == "replace"
    assert patches["A3"].new_formula == '=PY("c";A2)'
    _patches, records = result
    assert records["A2"].predecessor == "A1"
    assert records["A3"].predecessor == "A2"


def test_delete_middle_retargets_successor():
    cells = [
        _cell("A1", '=PY("a")'),
        _cell("A3", '=PY("c";A2)'),
    ]
    records = {"A3": GeometricRecord(predecessor="A2")}
    result = _repair(cells, records)
    patches = _patch_map(result)
    assert patches["A3"].action == "replace"
    assert patches["A3"].new_formula == '=PY("c";A1)'
    _patches, records = result
    assert records["A3"].predecessor == "A1"


def test_delete_first_remove_field():
    cells = [_cell("A2", '=PY("b";A1)')]
    records = {"A2": GeometricRecord(predecessor="A1")}
    result = _repair(cells, records)
    patches = _patch_map(result)
    assert patches["A2"].action == "remove"
    assert patches["A2"].new_formula == '=PY("b")'
    _patches, records = result
    assert "A2" not in records


def test_remove_field_is_idempotent():
    first_patches, _first_records = _repair(
        [_cell("A1", '=PY("x";Z9)')],
        {"A1": GeometricRecord(predecessor="Z9")},
    )
    stripped = first_patches[0].new_formula
    second_patches, second_records = _repair([_cell("A1", stripped)])
    assert first_patches[0].action == "remove"
    assert second_patches == ()
    assert second_records == {}


def test_reorder_retargets_to_new_previous():
    cells = [
        _cell("B1", '=PY("first")'),
        _cell("A2", '=PY("second";C9)'),
    ]
    records = {"A2": GeometricRecord(predecessor="C9")}
    result = _repair(cells, records)
    assert _patch_map(result)["A2"].new_formula == '=PY("second";B1)'


def test_splice_no_args_appends():
    result = _repair(
        [_cell("A1", '=PY("x")'), _cell("A2", '=PY("y")')]
    )
    assert _patch_map(result)["A2"].new_formula == '=PY("y";A1)'


def test_splice_preserves_user_range():
    result = _repair(
        [
            _cell("A1", '=PY("x")'),
            _cell("A2", '=PY("np.mean(data)";B1:B10)'),
        ]
    )
    patches, _records = result
    assert _patch_map(result)["A2"].new_formula == '=PY("np.mean(data)";B1:B10;A1)'
    assert formula_data_args(patches[0].new_formula) == ["B1:B10", "A1"]


@pytest.mark.parametrize("ref", ["A1", "$A$1"], ids=["relative", "absolute"])
def test_already_correct_predecessor_is_noop(ref):
    patches, records = _repair(
        [
            _cell("A1", '=PY("x")'),
            _cell("A2", f'=PY("y";{ref})'),
        ],
        {"A2": GeometricRecord(predecessor="A1")},
    )
    assert patches == ()
    assert records["A2"].predecessor == "A1"


def test_row_insert_move_rehomes_orphan_record():
    """Calc already adjusted A2→A3; leftover map key A2 must move to A3."""
    patches, records = _repair(
        [
            _cell("A1", '=PY("a")'),
            _cell("A3", '=PY("c";A1)'),
        ],
        {"A2": GeometricRecord(predecessor="A1")},
    )
    assert patches == ()
    assert records["A3"].predecessor == "A1"
    assert "A2" not in records


def test_user_authored_previous_py_is_not_recorded():
    """§9.5: last==desired with no incoming record must stay unrecorded."""
    patches, records = _repair(
        [
            _cell("A1", '=PY("a")'),
            _cell("A3", '=PY("c";A1)'),
        ]
    )
    assert patches == ()
    assert "A3" not in records


def test_unmatched_orphan_does_not_record_user_authored_cell():
    """Orphan A2 whose pred is not desired must not be stolen onto user-authored A3.

    A2 is gone; A3 already has ``;A1`` because the user typed it (§9.5), not
    because we attached A2. ``orphans[0]`` must not record A3 when the pred does not match.
    A matching pred (A2→A1) is the row-insert rehome case, not this one.
    """
    patches, records = _repair(
        [
            _cell("A1", '=PY("a")'),
            _cell("A3", '=PY("c";A1)'),
        ],
        {"A2": GeometricRecord(predecessor="Z9")},
    )
    assert patches == ()
    assert "A3" not in records
    assert "A2" not in records


def test_only_matching_orphan_rehomes_unmatched_is_dropped():
    """Two orphans: only the pred that equals desired may rehome; the other drops."""
    patches, records = _repair(
        [
            _cell("A1", '=PY("a")'),
            _cell("A3", '=PY("b";A1)'),
            _cell("C1", '=PY("user";A3)'),
        ],
        {
            "A2": GeometricRecord(predecessor="A1"),
            "B9": GeometricRecord(predecessor="Z9"),
        },
    )
    assert patches == ()
    assert records["A3"].predecessor == "A1"
    assert "A2" not in records
    assert "B9" not in records
    assert "C1" not in records


@pytest.mark.parametrize("chain_len", [3, 4])
def test_row_insert_chain_rehomes_all_keys(chain_len: int):
    """A1..A{N} shifted +1 row after A1; every attach record follows its cell."""
    # Row insert after A1 shifts A2.. down one, so old A(idx-1) is now A{idx} (except A1).
    shifted = [(idx, f"A{idx + 1}", "A1" if idx == 2 else f"A{idx}") for idx in range(2, chain_len + 1)]
    cells = [_cell("A1", '=PY("c1")')] + [
        _cell(addr, f'=PY("c{idx}";{pred})') for idx, addr, pred in shifted
    ]
    incoming = {f"A{idx}": GeometricRecord(predecessor=f"A{idx - 1}") for idx in range(2, chain_len + 1)}
    patches, records = _repair(cells, incoming)
    assert patches == ()
    for unused, addr, pred in shifted:
        assert records[addr].predecessor == pred
    assert "A2" not in records


def test_undo_stale_map_keeps_live_successor_record():
    """Undo after delete-middle: stale ``{A3: A1}`` must not be stolen onto A2.

    Live sheet is A1/A2/A3 (formulas already correct). Incoming pred A1 ≠ A3's
    desired A2 must not mark A3 homeless and steal its record onto A2 (pred A1
    == A2's desired). A3 keeps predecessor A2 with ``;A2`` in the formula.
    """
    patches, records = _repair(
        [
            _cell("A1", '=PY("first")'),
            _cell("A2", '=PY("mid";A1)'),
            _cell("A3", '=PY("third";A2)'),
        ],
        {"A3": GeometricRecord(predecessor="A1")},
    )
    assert patches == ()
    assert records["A3"].predecessor == "A2"
    # Do not move A3's record onto A2. A2 has last==desired but no incoming
    # key (delete dropped it); inventing one is §9.5 user-authored ``;A1``.
    assert "A2" not in records

    first_only = _repair(
        [_cell("A3", '=PY("third";A2)')],
        records,
    )
    assert _patch_map(first_only)["A3"].action == "remove"
    _first_patches, first_records = first_only
    assert "A3" not in first_records


def test_user_single_cell_data_is_appended_not_overwritten():
    result = _repair(
        [
            _cell("A1", '=PY("x")'),
            _cell("A2", '=PY("y";C5)'),
        ]
    )
    assert _patch_map(result)["A2"].action == "append"
    assert _patch_map(result)["A2"].new_formula == '=PY("y";C5;A1)'


def test_splice_preserves_absolute_user_data_ref():
    """Existing user args stay verbatim — attach must not strip $ from $C$5."""
    result = _repair(
        [
            _cell("A1", '=PY("x")'),
            _cell("A2", '=PY("y"; $C$5)'),
        ]
    )
    new = _patch_map(result)["A2"].new_formula
    assert "$C$5" in new
    assert formula_data_args(new) == ["$C$5", "A1"]


def test_splice_quoted_code_skips_calc_sanitizer():
    """Geometric splice must not rewrite hand-written float( inside quotes."""
    result = _repair(
        [
            _cell("A1", '=PY("x")'),
            _cell("A2", '=PY("float(1)"; $C$5)'),
        ]
    )
    new = _patch_map(result)["A2"].new_formula
    assert "float(1)" in new
    assert "+0.0" not in new
    assert "$C$5" in new
    assert formula_data_args(new) == ["$C$5", "A1"]
    # Live Classic getFormula() stores =py( (lowercase), not =PY( or OriginalName.
    # parts.prefix must round-trip that spelling — do not force CALC_PYTHON_FN.
    live = rebuild_formula_with_data_args('=py("float(1)"; $C$5)', ["$C$5", "A1"])
    assert live is not None
    assert live.startswith('=py("')
    assert "float(1)" in live
    assert "$C$5" in live


def test_read_code_ref_text_missing_sheet_returns_empty():
    from plugin.calc.python.geometric_recalc import _read_code_ref_text
    from plugin.tests.testing_utils import CalcDocStub

    doc = CalcDocStub(url="file:///code-ref.ods")
    sheet1 = doc.getSheets().getByName("Sheet1")
    sheet1.getCellByPosition(0, 0).setString("default_code")
    assert _read_code_ref_text(doc, sheet1, "Missing.A1") == ""


def test_read_code_ref_text_other_sheet_and_quoted_name():
    from plugin.calc.python.geometric_recalc import _read_code_ref_text
    from plugin.tests.testing_utils import CalcDocStub

    doc = CalcDocStub(url="file:///code-ref.ods")
    sheet1 = doc.getSheets().getByName("Sheet1")
    sheet1.getCellByPosition(0, 0).setString("code1")
    doc.getSheets().insertNewByName("Sheet 2", 1)
    sheet2 = doc.getSheets().getByName("Sheet 2")
    sheet2.getCellByPosition(0, 0).setString("code2")

    assert _read_code_ref_text(doc, sheet1, "A1") == "code1"
    assert _read_code_ref_text(doc, sheet1, "Sheet 2.A1") == "code2"
    assert _read_code_ref_text(doc, sheet1, "'Sheet 2'.A1") == "code2"


def test_code_in_cell_splice_keeps_unquoted_ref():
    raw = "=PY($A$1; B1:B10)"
    parts = PyFormula.parse(raw)
    assert parts is not None
    assert parts.code_is_ref
    rebuilt = rebuild_formula_with_data_args(raw, ["B1:B10", "C1"])
    assert rebuilt is not None
    assert rebuilt.startswith("=PY($A$1")
    assert '"$A$1"' not in rebuilt
    assert "B1:B10" in rebuilt
    assert rebuilt.endswith(";C1)")
    parts = PyFormula.parse(rebuilt)
    assert parts is not None
    assert parts.code == "$A$1"


def test_code_in_cell_repair_and_resolved_source():
    source = "df = clean(df)"
    result = _repair(
        [
            _cell("B1", '=PY("df = load()")'),
            _cell("B2", "=PY($A$1; C1:C10)", source),
        ]
    )
    new = _patch_map(result)["B2"].new_formula
    assert new.startswith("=PY($A$1")
    assert '"$A$1"' not in new
    assert formula_data_args(new) == ["C1:C10", "B1"]
    parts = PyFormula.parse('=PY("df = clean(df)")')
    assert parts is not None and parts.code == "df = clean(df)"
    key = _key(source, 2)
    safe = _safe_after_patches(
        [
            _cell("B1", '=PY("df = load()")'),
            _cell("B2", "=PY($A$1; C1:C10)", source),
        ],
        result,
    )
    assert key in safe


def test_formula_data_args_ignores_semicolons_in_code():
    assert len(formula_data_args('=PY("a; b; c")') or []) == 0
    assert len(formula_data_args('=PY("np.mean(data)"; B1:B10)') or []) == 1
    assert len(formula_data_args('=PY("np.mean(data)"; B1:B10; A1)') or []) == 2
    assert len(formula_data_args("=PY($A$1; B1:B10; C1)") or []) == 2


def test_n_args_matches_split_python_addin_data_args_for_range_plus_1x1():
    """(range, 1×1 pred) stays two args — inner of the 1×1 is a sequence."""
    col = ((1.0,), (2.0,), (3.0,))
    pred = ((0.0,),)
    split = split_python_addin_data_args((col, pred))
    assert len(split) == 2
    assert len(formula_data_args('=PY("np.mean(data)"; B1:B10; A1)') or []) == 2


def test_fill_down_unanimous_ours_is_strip_safe():
    code = "np.mean(data)"
    result = _repair(
        [
            _cell("A1", f'=PY("{code}"; B1:B10)'),
            _cell("A2", f'=PY("{code}"; B1:B10)'),
            _cell("A3", f'=PY("{code}"; B1:B10)'),
        ]
    )
    assert formula_data_args(_patch_map(result)["A2"].new_formula) == ["B1:B10", "A1"]
    assert formula_data_args(_patch_map(result)["A3"].new_formula) == ["B1:B10", "A2"]
    key = _key(code, 2)
    safe = _safe_after_patches(
        [
            _cell("A1", f'=PY("{code}"; B1:B10)'),
            _cell("A2", f'=PY("{code}"; B1:B10)'),
            _cell("A3", f'=PY("{code}"; B1:B10)'),
        ],
        result,
    )
    assert key in safe
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(WB, safe)
    assert maybe_strip_geometric_eval_args(code, [col, pred], _eval_cell(_wb_doc())) == [col]
    reset_geometric_runtime_for_tests()
    first_key = _key(code, 1)
    assert first_key not in safe


def test_mixed_user_last_arg_poisons_the_triple():
    """Same (code, n_args=2), one ours and one not → neither is strip-safe."""

    code = "f"
    cells = [
        GeometricCell("A2", f'=PY("{code}"; B1:B10; A1)', code),
        GeometricCell("A3", f'=PY("{code}"; B1:B10; C5)', code),
    ]
    records = {"A2": GeometricRecord(predecessor="A1")}
    safe = compute_eval_index(cells, records, WB)
    mixed_key = _key(code, 2)
    assert mixed_key not in safe
    replace_geometric_strip_safe(WB, safe)
    args = ["b_data", "c_data"]
    assert maybe_strip_geometric_eval_args(code, args, _eval_cell(_wb_doc())) == args
    reset_geometric_runtime_for_tests()


def test_user_passed_previous_mixed_with_mapped_poisons():
    code = "f"
    cells = [
        _cell("A1", f'=PY("{code}")'),
        _cell("A2", f'=PY("{code}"; A1)', code),
        _cell("A3", f'=PY("{code}"; A2)', code),
    ]
    result = _repair(cells, {"A3": GeometricRecord(predecessor="A2")})
    # A2 last==desired, not ours → not recorded. A3 ours n_args=1. A2 n_args=1.
    key = _key(code, 1)
    _patches, records = result
    assert "A2" not in records
    assert "A3" in records
    safe = _safe_after_patches(cells, result)
    assert key not in safe


def test_two_workbooks_unambiguous_false_no_strip():
    cells = [
        _cell("A1", '=PY("np.mean(data)"; B1:B10)'),
        _cell("A2", '=PY("np.mean(data)"; B1:B10)'),
    ]
    result = _repair(cells)
    safe = _safe_after_patches(cells, result)
    assert _key("np.mean(data)", 2) in safe
    replace_geometric_strip_safe(WB, safe)
    code = "np.mean(data)"
    args = ["range_data", "pred_data"]
    assert maybe_strip_geometric_eval_args(code, args, _eval_cell(None)) == args
    with patch("plugin.framework.queue_executor.main.is_current", return_value=False):
        assert maybe_strip_geometric_eval_args(code, args, _eval_cell(_wb_doc(), on_main=False)) == args
    reset_geometric_runtime_for_tests()


def test_exact_100_without_truncated_is_chained():
    """Phase 3: an exact 100 that finished the scan is not a cap-hit."""
    cells = [_cell(f"A{i + 1}", '=PY("x")') for i in range(MAX_PYTHON_CELLS_FOUND)]
    patches, _records = _repair(cells, sheet_name="Data")
    assert patches  # A2..A100 get a predecessor


def test_notify_geometric_cap_hit_one_box_per_sheet_ui_thread_only():
    reset_geometric_runtime_for_tests()
    # Off-main returns False and must not swallow the later UI box for the same sheet.
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.chatbot.dialogs.msgbox") as mock_box,
    ):
        assert notify_geometric_cap_hit("ctx", "Sheet1", session_id="wb_test") is False
        mock_box.assert_not_called()

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.chatbot.dialogs.msgbox") as mock_box,
    ):
        assert notify_geometric_cap_hit("ctx", "Sheet1", session_id="wb_test")
        assert notify_geometric_cap_hit("ctx", "Sheet1", session_id="wb_test") is False
        assert notify_geometric_cap_hit("ctx", "Sheet2", session_id="wb_test")
        assert mock_box.call_count == 2


def test_cap_hit_user_message_names_the_sheet(monkeypatch):
    boxes = []
    monkeypatch.setattr("plugin.chatbot.dialogs.msgbox", lambda *args, **kw: boxes.append(args))
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    assert notify_geometric_cap_hit("ctx", "Pivots", session_id="calc:wb") is True
    assert len(boxes) == 1
    assert "Pivots" in boxes[0][2]
    assert str(MAX_PYTHON_CELLS_FOUND) in boxes[0][2]


def test_truncated_sheet_installs_empty_index_for_workbook(monkeypatch):
    """K3: a truncated sheet poisons the entire workbook's strip safe index."""
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///truncated-wb.ods")
    # Sheet1 has MAX_PYTHON_CELLS_FOUND + 1 cells
    sheet1 = doc.getSheets().getByName("Sheet1")
    for i in range(MAX_PYTHON_CELLS_FOUND + 1):
        c = sheet1.getCellByPosition(0, i)
        c.setFormula('=PY("np.mean(data)"; B1:B10; C1)')

    # Sheet2 has 2 cells
    doc.getSheets().insertNewByName("Sheet2", 1)
    sheet2 = doc.getSheets().getByName("Sheet2")
    sheet2.getCellByPosition(0, 0).setFormula('=PY("np.mean(data)"; B1:B10)')
    sheet2.getCellByPosition(0, 1).setFormula('=PY("np.mean(data)"; B1:B10)')

    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    col, pred = _mean_range_and_pred()
    with (
        patch("plugin.doc.udprops.read_document_property", return_value=None),
        patch("plugin.calc.python.geometric_recalc.set_document_property"),
        patch("plugin.chatbot.dialogs.msgbox"),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        reconcile("ctx", doc)

    assert _RUNTIME.strip_safe == frozenset()
    assert (
        maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc))
        == [col, pred]
    )


# ---------------------------------------------------------------------------
# Phase 2 — Isolated session record, UDProp, attach on flag-on / save
# ---------------------------------------------------------------------------


def _reset_geo(monkeypatch=None):
    reset_geometric_runtime_for_tests()
    WorkbookState.reset_for_tests()


def test_load_and_save_geometric_registry(monkeypatch):
    import json

    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    saved_payload = None

    def mock_get_prop(model, name, default=None):
        if name == GEOMETRIC_REGISTRY_PROP:
            return json.dumps(
                {"workbook_key": "calc:file:///geo.ods", "sheets": {"Sheet1": {"A2": "A1"}}}
            )
        return default

    def mock_set_prop(model, name, value):
        nonlocal saved_payload
        if name == GEOMETRIC_REGISTRY_PROP:
            saved_payload = value

    monkeypatch.setattr("plugin.doc.udprops.read_document_property", mock_get_prop)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", mock_set_prop)

    doc = CalcDocStub(url="file:///geo.ods", props={"RuntimeUID": "uid-geo"})
    key = "uid-geo"
    load_geometric_registry_for_doc(doc, key)
    from plugin.calc.python.geometric_recalc import records_for_sheet

    recs = records_for_sheet(key, "Sheet1")
    assert recs["A2"].predecessor == "A1"

    recs["A3"] = GeometricRecord(predecessor="A2")
    from plugin.calc.python.geometric_recalc import replace_records_for_sheet

    replace_records_for_sheet(key, "Sheet1", recs)
    save_geometric_registry_for_doc(doc, key)
    assert saved_payload is not None
    data = json.loads(saved_payload)
    assert "workbook_key" not in data
    assert data["sheets"]["Sheet1"]["A2"] == "A1"
    assert data["sheets"]["Sheet1"]["A3"] == "A2"


def test_flag_on_attaches_all_sheets(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub, CalcSheetStub

    _reset_geo()
    sheet1 = CalcSheetStub("Sheet1")
    sheet2 = CalcSheetStub("Data")
    sheet1.getCellByPosition(0, 0).setFormula('=PY("a")')
    sheet1.getCellByPosition(0, 1).setFormula('=PY("b")')
    sheet2.getCellByPosition(0, 0).setFormula('=PY("c")')
    sheet2.getCellByPosition(0, 1).setFormula('=PY("d")')
    doc = CalcDocStub(sheets=[sheet1, sheet2], url="file:///multi-geo.ods")
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    reconcile("ctx", doc)
    assert sheet1.getCellByPosition(0, 1).getFormula() == '=PY("b";A1)'
    assert sheet2.getCellByPosition(0, 1).getFormula() == '=PY("d";A1)'
    assert sheet1.getCellByPosition(0, 0).getFormula() == '=PY("a")'


def test_after_save_attaches_predecessor(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///save-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    cell = sheet.getCellByPosition(0, 1)
    cell.setFormula('=PY("second")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    after_py_cell_save(doc, cell)
    assert cell.getFormula() == '=PY("second";A1)'


def test_flag_off_does_not_attach_on_save(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///off-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    cell = sheet.getCellByPosition(0, 1)
    cell.setFormula('=PY("second")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    after_py_cell_save(doc, cell)
    assert cell.getFormula() == '=PY("second")'


def test_document_open_flag_on_reconciles(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///open-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("a")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("b")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    maybe_geometric_on_document_open("ctx", doc)
    assert sheet.getCellByPosition(0, 1).getFormula() == '=PY("b";A1)'


def test_reentrancy_skips_nested_repair(monkeypatch):
    from plugin.calc.python import geometric_recalc as geo
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///reenter.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("a")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("b")')
    monkeypatch.setattr(geo, "geometric_flag_enabled", lambda: True)
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    geo._RUNTIME.repairing = True
    try:
        geo.reconcile("ctx", doc)
        assert sheet.getCellByPosition(0, 1).getFormula() == '=PY("b")'
    finally:
        geo._RUNTIME.repairing = False


def test_cap_hit_sheet_skipped_on_reconcile(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///cap-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    for i in range(MAX_PYTHON_CELLS_FOUND + 1):
        sheet.getCellByPosition(0, i).setFormula(f'=PY("x{i}")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.chatbot.dialogs.msgbox") as mock_box,
    ):
        reconcile("ctx", doc)
        assert mock_box.call_count == 1
    # First two cells stay unchained (whole sheet skipped).
    assert sheet.getCellByPosition(0, 1).getFormula() == '=PY("x1")'
    assert _RUNTIME.strip_safe == frozenset()


def test_cap_hit_msgbox_persists_across_reconcile_without_shared_set(monkeypatch):
    """Two document reconciles on truncated sheets must not show a second box."""
    from plugin.tests.testing_utils import CalcDocStub, CalcSheetStub

    _reset_geo()
    sheet1 = CalcSheetStub("Sheet1")
    sheet2 = CalcSheetStub("Data")
    for i in range(MAX_PYTHON_CELLS_FOUND + 1):
        sheet1.getCellByPosition(0, i).setFormula(f'=PY("x{i}")')
        sheet2.getCellByPosition(0, i).setFormula(f'=PY("y{i}")')
    doc = CalcDocStub(sheets=[sheet1, sheet2], url="file:///cap-persist.ods")
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.chatbot.dialogs.msgbox") as mock_box,
    ):
        reconcile("ctx", doc)
        reconcile("ctx", doc)
        assert mock_box.call_count == 2
        titles = [c.args[1] for c in mock_box.call_args_list]
        assert all("Experimental" in t for t in titles)
        bodies = " ".join(str(c.args[2]) for c in mock_box.call_args_list)
        assert "Sheet1" in bodies
        assert "Data" in bodies

    _reset_geo()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.chatbot.dialogs.msgbox") as mock_box,
    ):
        reconcile("ctx", doc)
        assert mock_box.call_count == 2


# ---------------------------------------------------------------------------
# Phase 4 — strip before calc_addin_args_from_split packs the inputs
# ---------------------------------------------------------------------------


def _mean_range_and_pred():
    col = ((1.0,), (2.0,), (3.0,))
    pred = ((0.0,),)
    return col, pred


def test_strip_np_mean_data_stays_single_range():
    """=PY("np.mean(data)"; B1:B10; pred) still packs one CalcRange, not a list."""
    from plugin.calc.python.function import execute_python_addin
    from plugin.scripting.payload_codec import is_calc_range_payload, is_multi_data

    _reset_geo()
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(WB, frozenset({_key("np.mean(data)", 2)}))
    with (
        patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run,
        # The caller doc is a stub; keep the strip-safe set this test installed.
        patch("plugin.calc.python.function.ensure_geometric_strip_index_for_eval"),
    ):
        mock_run.return_value = {"status": "ok", "result": 2.0}
        out = execute_python_addin(object(), "np.mean(data)", (col, pred), doc=_wb_doc())
        assert out == 2.0
        wire = mock_run.call_args.kwargs["data"]
        assert not is_multi_data(wire)
        assert is_calc_range_payload(wire)
        assert wire["shape"] == [3, 1]


def test_strip_ranges_minus_one_is_user_range_not_pred():
    """Indexed multi-data branch: ranges[-1] is B1:B10, not the predecessor."""
    from plugin.calc.python.function import execute_python_addin
    from plugin.scripting.payload_codec import is_multi_data

    _reset_geo()
    code = "ranges[-1].shape"
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(WB, frozenset({_key(code, 2)}))
    with (
        patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run,
        # The caller doc is a stub; keep the strip-safe set this test installed.
        patch("plugin.calc.python.function.ensure_geometric_strip_index_for_eval"),
    ):
        mock_run.return_value = {"status": "ok", "result": (3, 1)}
        execute_python_addin(object(), code, (col, pred), doc=_wb_doc())
        wire = mock_run.call_args.kwargs["data"]
        # After strip, only B1:B10 remains. Indexed multi-data must not see pred.
        from plugin.scripting.payload_codec import is_calc_range_payload

        assert not is_multi_data(wire)
        assert is_calc_range_payload(wire)
        assert wire["shape"] == [3, 1]


def test_fill_down_both_strip():
    _reset_geo()
    code = "np.mean(data)"
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(WB, frozenset({_key(code, 2)}))
    stripped = maybe_strip_geometric_eval_args(code, [col, pred], _eval_cell(_wb_doc()))
    assert stripped == [col]
    assert maybe_strip_geometric_eval_args(code, [col, ((1.0,),)], _eval_cell(_wb_doc())) == [col]


def test_mixed_poison_neither_strips():
    _reset_geo()
    # Triple not in the map → no strip (mixed poisons the whole triple).
    col, pred = _mean_range_and_pred()
    assert maybe_strip_geometric_eval_args("f", [col, pred], _eval_cell(_wb_doc())) == [col, pred]


def test_no_caller_doc_no_strip_at_eval():
    _reset_geo()
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(
        "calc:file:///a.ods",
        frozenset({_key("np.mean(data)", 2, "calc:file:///a.ods")}),
    )
    assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(None)) == [col, pred]


def test_two_workbooks_ui_thread_doc_still_strips():
    """The caller doc is a real key — F9 this book even if another is open."""
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    replace_geometric_strip_safe("calc:file:///b.ods", frozenset({_key("np.mean(data)", 2, "calc:file:///b.ods")}))
    doc = CalcDocStub(url="file:///a.ods")
    sid = calc_workbook_base_session_id(doc)
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(sid, frozenset({_key("np.mean(data)", 2, sid)}))
    with patch("plugin.framework.queue_executor.main.is_current", return_value=True):
        assert maybe_strip_geometric_eval_args(
            "np.mean(data)", [col, pred], _eval_cell(doc)
        ) == [col]


def test_two_workbooks_off_main_doc_does_not_strip():
    """Off-main must not use *doc* (UNO), so nothing strips there."""
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///a.ods")
    state = WorkbookState.for_doc(doc)
    assert state is not None
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(state.key, frozenset({_key("np.mean(data)", 2, state.key)}))
    with patch("plugin.framework.queue_executor.main.is_current", return_value=False):
        cell = _eval_cell(doc, on_main=False)
        assert cell.state is not None
        assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], cell) == [col, pred]


def test_isolated_caller_doc_strips():
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///iso-strip.ods")
    with patch(
        "plugin.scripting.session_manager.python_session_mode", return_value="isolated"
    ):
        sid = calc_workbook_base_session_id(doc)
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(sid, frozenset({_key("np.mean(data)", 2, sid)}))
    with patch("plugin.framework.queue_executor.main.is_current", return_value=True):
        assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc)) == [col]


def test_ensure_strip_index_empty_registry_skips_discovery(monkeypatch):
    from unittest.mock import MagicMock
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///empty-reg.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("x = 1")')
    wk = calc_workbook_base_session_id(doc)
    replace_geometric_strip_safe(wk, frozenset({_key("seeded", 1, wk)}))

    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    mock_discover = MagicMock()
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.discover_python_cells_on_sheet",
        mock_discover,
    )
    with (
        patch("plugin.doc.udprops.read_document_property", lambda _doc, _name, default=None: None),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        ensure_geometric_strip_index_for_eval(_eval_cell(doc))

    assert mock_discover.call_count == 0
    assert _RUNTIME.strip_safe == frozenset()


def test_ensure_strip_index_hydrates_from_udprop():
    """UI-thread eval rebuilds the strip-safe index (``GeometricRuntime.strip_safe``) from UDProp (late attach / URP)."""
    import json

    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///hydrate-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("x = 41")')
    sheet.getCellByPosition(0, 2).setFormula('=PY("x";A1)')
    payload = json.dumps(
        {
            "workbook_key": "calc:file:///hydrate-geo.ods",
            "sheets": {"Sheet1": {"A3": "A1"}},
        }
    )
    with (
        patch(
            "plugin.doc.udprops.read_document_property",
            lambda _doc, name, default=None: (
                payload if name == GEOMETRIC_REGISTRY_PROP else default
            ),
        ),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        ensure_geometric_strip_index_for_eval(_eval_cell(doc))
        assert maybe_strip_geometric_eval_args("x", [((41.0,),)], _eval_cell(doc)) == []


def test_flag_off_rebuilds_nonempty_strip_index_and_keeps_user_data(monkeypatch):
    """A non-empty index must not freeze a flag-off book onto a stale triple.

    The user cell shares ``(code, n_args)`` with a mapped leftover and is not
    in the map. Eval has to rescan or it strips that authored argument.
    """
    import json

    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///flag-off-user.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 1).setFormula('=PY("np.mean(data)"; B1:B10; A1)')
    sheet.getCellByPosition(0, 2).setFormula('=PY("np.mean(data)"; B1:B10; C5)')
    wk = calc_workbook_base_session_id(doc)
    payload = json.dumps(
        {
            "workbook_key": wk,
            "sheets": {"Sheet1": {"A2": "A1"}},
        }
    )
    replace_geometric_strip_safe(wk, frozenset({_key("np.mean(data)", 2, wk)}))
    col, pred = _mean_range_and_pred()
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    with (
        patch(
            "plugin.doc.udprops.read_document_property",
            lambda _doc, name, default=None: (
                payload if name == GEOMETRIC_REGISTRY_PROP else default
            ),
        ),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        ensure_geometric_strip_index_for_eval(_eval_cell(doc))
        assert _key("np.mean(data)", 2, wk) not in _RUNTIME.strip_safe
        assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc)) == [
            col,
            pred,
        ]


def test_flag_off_nonempty_index_still_strips_unanimous_leftover(monkeypatch):
    """§9.4: flag-off rescan still strips when every cell with the triple is ours."""
    import json

    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///flag-off-leftover.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 1).setFormula('=PY("np.mean(data)"; B1:B10; A1)')
    wk = calc_workbook_base_session_id(doc)
    payload = json.dumps(
        {
            "workbook_key": wk,
            "sheets": {"Sheet1": {"A2": "A1"}},
        }
    )
    replace_geometric_strip_safe(
        wk,
        frozenset({_key("np.mean(data)", 2, wk), EvalIndexKey(wk, "stale", 2)}),
    )
    col, pred = _mean_range_and_pred()
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    with (
        patch(
            "plugin.doc.udprops.read_document_property",
            lambda _doc, name, default=None: (
                payload if name == GEOMETRIC_REGISTRY_PROP else default
            ),
        ),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        ensure_geometric_strip_index_for_eval(_eval_cell(doc))
        assert EvalIndexKey(wk, "stale", 2) not in _RUNTIME.strip_safe
        assert _key("np.mean(data)", 2, wk) in _RUNTIME.strip_safe
        assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc)) == [col]


def test_flag_on_keeps_nonempty_strip_index_until_reconcile(monkeypatch):
    """Flag-on eval does not rescan. Modify reconcile owns that refresh."""
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///flag-on-frozen.ods")
    wk = calc_workbook_base_session_id(doc)
    seeded = frozenset({_key("np.mean(data)", 2, wk)})
    replace_geometric_strip_safe(wk, seeded)
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    with (
        patch("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
    ):
        ensure_geometric_strip_index_for_eval(_eval_cell(doc))
    assert _RUNTIME.strip_safe == seeded


def test_ensure_strip_index_off_main_is_noop(monkeypatch: pytest.MonkeyPatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///hydrate-off.ods")
    state = WorkbookState.for_doc(doc)
    assert state is not None
    wk = state.key
    seeded_safe = frozenset({_key("np.mean(data)", 2, wk)})
    replace_geometric_strip_safe(wk, seeded_safe)
    seeded_records = {(wk, "Sheet1", "A1"): GeometricRecord(predecessor="")}
    _RUNTIME.records.update(seeded_records)
    # With the flag on, the early return on seeded strip_safe would mask the on_main guard.
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    with (
        patch("plugin.doc.udprops.read_document_property") as mock_get_prop,
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
    ):
        cell = _eval_cell(doc, on_main=False)
        assert cell.state is not None
        ensure_geometric_strip_index_for_eval(cell)
    assert _RUNTIME.strip_safe == seeded_safe
    assert _RUNTIME.records == seeded_records
    mock_get_prop.assert_not_called()


def test_user_1x1_not_in_map_no_strip():
    _reset_geo()
    col, pred = _mean_range_and_pred()
    # User 1×1 last arg, no map record, no mixed chain → do not strip.
    assert maybe_strip_geometric_eval_args("g", [col, pred], _eval_cell(_wb_doc())) == [col, pred]


def test_strip_helper_does_not_use_1x1_or_uniqueness():
    """Never fall back to 1×1, uniqueness, or ≥1-hit — only unanimous-ours."""
    _reset_geo()
    col, pred = _mean_range_and_pred()
    # Unique code + 1×1 last arg is still no-strip without a map mark.
    assert maybe_strip_geometric_eval_args("unique_snippet_xyz", [col, pred], _eval_cell(_wb_doc())) == [col, pred]
    # ≥1-hit would strip if any cell is ours; we require the triple in strip_safe.

    _RUNTIME.records[(WB, "Sheet1", "A2")] = GeometricRecord(predecessor="A1")
    assert maybe_strip_geometric_eval_args("f", [col, pred], _eval_cell(_wb_doc())) == [col, pred]


def test_mixed_same_code_n_args_overpoisons_other_range():
    """Same (code, n_args): mixed on range A also poisons range B.

    Fingerprint isolation is dropped. Residual is safe: no strip on B either,
    so numbers stay correct. A value hash was the worse trade (data edits
    missed the key and skipped strip on the edited cell).
    """
    _reset_geo()
    code = "np.mean(data)"
    range_a = ((1.0,), (2.0,), (3.0,))
    range_b = ((10.0,), (20.0,), (30.0,))
    pred = ((0.0,),)
    cells = [
        GeometricCell("A2", f'=PY("{code}"; B1:B10; A1)', code),
        GeometricCell("A3", f'=PY("{code}"; B1:B10; C5)', code),
        GeometricCell("D2", f'=PY("{code}"; C1:C10; D1)', code),
    ]
    records = {
        "A2": GeometricRecord(predecessor="A1"),
        "D2": GeometricRecord(predecessor="D1"),
    }
    safe = compute_eval_index(cells, records, WB)
    assert _key(code, 2) not in safe
    replace_geometric_strip_safe(WB, safe)
    assert maybe_strip_geometric_eval_args(code, [range_a, pred], _eval_cell(_wb_doc())) == [range_a, pred]
    assert maybe_strip_geometric_eval_args(code, [range_b, pred], _eval_cell(_wb_doc())) == [range_b, pred]


def test_data_value_edit_still_strips():
    """Strip-safe from a formula; eval args have different live range values.

    A value fingerprint of args[:-1] missed after a range edit. The 3-field
    key still strips. Phase 3 rebuilds the index on modify; do not inject
    a fingerprint.
    """
    _reset_geo()
    code = "np.mean(data)"
    replace_geometric_strip_safe(WB, frozenset({_key(code, 2)}))
    edited_col = ((1.0,), (99.0,), (3.0,))
    pred = ((0.0,),)
    assert maybe_strip_geometric_eval_args(code, [edited_col, pred], _eval_cell(_wb_doc())) == [edited_col]


def test_flag_off_still_strips_leftover_attached_arg(monkeypatch):
    """§9.4: flag-off leaves leftover refs; strip must still drop the last arg."""
    _reset_geo()
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    col, pred = _mean_range_and_pred()
    replace_geometric_strip_safe(WB, frozenset({_key("np.mean(data)", 2)}))
    assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(_wb_doc())) == [col]


def test_strip_safe_snapshot_is_rebound_not_mutated():
    """§3.5: swap in a new frozenset; the previous snapshot stays unchanged."""
    _reset_geo()
    first = frozenset({EvalIndexKey(WB, "a", 2)})
    replace_geometric_strip_safe(WB, first)
    old = _RUNTIME.strip_safe
    replace_geometric_strip_safe(WB, frozenset({EvalIndexKey(WB, "b", 2)}))
    new = _RUNTIME.strip_safe
    assert new is not old
    assert EvalIndexKey(WB, "a", 2) in old
    assert EvalIndexKey(WB, "a", 2) not in new
    assert EvalIndexKey(WB, "b", 2) in new


# ---------------------------------------------------------------------------
# Phase 3 — shared sheet-modify dispatcher / debounce
# ---------------------------------------------------------------------------


def test_dispatcher_debounce_coalesces_two_modifies(monkeypatch):
    from types import SimpleNamespace

    from plugin.calc.python.sheet_modify import (
        dispatch_sheet_modified,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///debounce-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)

    event = SimpleNamespace(Source=sheet)
    dispatch_sheet_modified("ctx", "Sheet1", event, doc)
    dispatch_sheet_modified("ctx", "Sheet1", event, doc)
    state = WorkbookState.for_doc(doc)
    assert state is not None
    assert "sheet:Sheet1" in state.debounce.pending_for_tests()
    assert len(state.debounce.pending_for_tests()) == 1


def test_dispatcher_flag_off_does_not_rewrite(monkeypatch):
    from plugin.calc.python.sheet_modify import (
        flush_sheet_modify_pass_for_tests,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///flag-off-mod.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("second")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: False
    )
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    assert sheet.getCellByPosition(0, 1).getFormula() == '=PY("second")'


def test_dispatcher_insert_retargets_successor(monkeypatch):
    from plugin.calc.python.sheet_modify import (
        flush_sheet_modify_pass_for_tests,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///insert-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    sheet.getCellByPosition(0, 2).setFormula('=PY("third")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    third = sheet.getCellByPosition(0, 2).getFormula()
    args = formula_data_args(third)
    assert args and same_cell_ref(args[-1], "A1")

    sheet.getCellByPosition(0, 1).setFormula('=PY("mid")')
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    mid = sheet.getCellByPosition(0, 1).getFormula()
    mid_args = formula_data_args(mid)
    assert mid_args and same_cell_ref(mid_args[-1], "A1")
    third_after = sheet.getCellByPosition(0, 2).getFormula()
    third_args = formula_data_args(third_after)
    assert third_args and same_cell_ref(third_args[-1], "A2")
    assert PyFormula.parse(mid) is not None


def test_dispatcher_delete_first_removes_field(monkeypatch):
    from plugin.calc.python.sheet_modify import (
        flush_sheet_modify_pass_for_tests,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///delete-first.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("second")')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    assert formula_data_args(sheet.getCellByPosition(0, 1).getFormula())

    sheet.getCellByPosition(0, 0).setFormula("")
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    leftover = formula_data_args(sheet.getCellByPosition(0, 1).getFormula())
    assert leftover == []


def test_dispatcher_reentrancy_skips_nested_schedule(monkeypatch):
    from types import SimpleNamespace

    from plugin.calc.python import geometric_recalc as geo
    from plugin.calc.python.sheet_modify import (
        dispatch_sheet_modified,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///reenter-mod.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    geo._RUNTIME.repairing = True
    try:
        dispatch_sheet_modified(
            "ctx", "Sheet1", SimpleNamespace(Source=sheet), doc
        )
        state = WorkbookState.for_doc(doc)
        assert state is not None
        assert "sheet:Sheet1" not in state.debounce.pending_for_tests()
    finally:
        geo._RUNTIME.repairing = False


def test_data_edit_rebuilds_strip_safe_index(monkeypatch):
    """A data-edit that changes the PY list must rebuild unanimous-ours."""
    from plugin.calc.python.sheet_modify import (
        flush_sheet_modify_pass_for_tests,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    reset_sheet_modify_runtime_for_tests()
    doc = CalcDocStub(url="file:///data-edit-idx.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("np.mean(data)"; B1:B10)')
    sheet.getCellByPosition(0, 1).setFormula('=PY("np.mean(data)"; B1:B10)')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    wk = calc_workbook_base_session_id(doc)
    assert _key("np.mean(data)", 2, wk) in _RUNTIME.strip_safe

    # User already passed the previous PY cell as real data — do not record.
    # Same (code, n_args=2) triple, mixed, poisons the chain.
    sheet.getCellByPosition(0, 2).setFormula('=PY("np.mean(data)"; B1:B10; A2)')
    flush_sheet_modify_pass_for_tests("ctx", doc, sheet)
    assert _key("np.mean(data)", 2, wk) not in _RUNTIME.strip_safe


def test_ensure_listener_is_idempotent(monkeypatch):
    from tests.calc.python.calc_workbook_test_access import reset_calc_workbook_states
    from plugin.calc.python.sheet_modify import (
        ensure_sheet_modify_listener,
        reset_sheet_modify_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    reset_sheet_modify_runtime_for_tests()
    reset_calc_workbook_states()
    doc = CalcDocStub(url="file:///one-listener.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    first = ensure_sheet_modify_listener("ctx", doc, sheet)
    second = ensure_sheet_modify_listener("ctx", doc, sheet)
    assert first is second
    assert len(sheet._modify_listeners) == 1
    reset_calc_workbook_states()


def test_repair_one_sheet_reconciles_unapplied_patches_bug1(monkeypatch):
    """BUG 1: _repair_one_sheet must only keep records for patches actually applied."""
    from plugin.calc.python.geometric_recalc import (
        _repair_one_sheet,
        records_for_sheet,
        replace_records_for_sheet,
        reset_geometric_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///bug1-test.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("df = load()")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("df = clean(df)")')
    wk = "calc:file:///bug1-test.ods"

    # Scenario A: Append patch fails (e.g. setFormula throws on protected sheet).
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc._apply_patches_to_sheet",
        lambda _sheet, _patches: set(),  # No patches applied
    )
    _repair_one_sheet("ctx", doc, sheet, wk)
    # The append patch failed to land, so A2 must NOT be recorded with predecessor A1.
    assert "A2" not in records_for_sheet(wk, "Sheet1")

    # Scenario B: Remove patch fails (e.g. stale cell).
    # Pre-seed record: A2 is chained to A1 in the attach map before the failed remove.
    replace_records_for_sheet(wk, "Sheet1", {"A2": GeometricRecord(predecessor="A1")})
    # Now sheet has only A2 (A1 deleted), planning a remove action.
    sheet.getCellByPosition(0, 0).setFormula("")  # clear A1
    sheet.getCellByPosition(0, 1).setFormula('=PY("df = clean(df)"; A1)')
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc._apply_patches_to_sheet",
        lambda _sheet, _patches: set(),  # Remove patch fails to apply
    )
    _repair_one_sheet("ctx", doc, sheet, wk)
    # The remove patch failed, so the incoming record for A2 must be kept in pre-patch state.
    assert records_for_sheet(wk, "Sheet1").get("A2") == GeometricRecord(predecessor="A1")


def test_compute_eval_index_requires_last_arg_equals_predecessor_bug2():
    """BUG 2: compute_eval_index must require live formula last arg equals rec.predecessor."""

    reset_geometric_runtime_for_tests()
    code = "np.mean(data)"
    # A2 has a stale record claiming predecessor is A1.
    records = {"A2": GeometricRecord(predecessor="A1")}

    # Case 1: User replaced formula to pass their own data cell C5 instead of predecessor A1.
    cells_user_cell = [GeometricCell("A2", f'=PY("{code}"; B1:B10; C5)', code)]
    safe1 = compute_eval_index(cells_user_cell, records, WB)
    # Must NOT be marked strip-safe.
    assert _key(code, 2) not in safe1
    replace_geometric_strip_safe(WB, safe1)
    col, user_val = _mean_range_and_pred()
    assert maybe_strip_geometric_eval_args(code, [col, user_val], _eval_cell(_wb_doc())) == [col, user_val]

    # Case 2: User formula has non-cell argument (e.g. range or string).
    cells_range = [GeometricCell("A2", f'=PY("{code}"; B1:B10)', code)]
    safe2 = compute_eval_index(cells_range, records, WB)
    assert _key(code, 1) not in safe2

    # Case 3: Live formula actually has predecessor A1.
    cells_correct = [GeometricCell("A2", f'=PY("{code}"; B1:B10; A1)', code)]
    safe3 = compute_eval_index(cells_correct, records, WB)
    assert _key(code, 2) in safe3
    replace_geometric_strip_safe(WB, safe3)
    assert maybe_strip_geometric_eval_args(code, [col, user_val], _eval_cell(_wb_doc())) == [col]

    # Case 4: Workbook-wide sheet-scoped keys (Sheet1:A2).
    scoped_cells = [GeometricCell("Sheet1:A2", f'=PY("{code}"; B1:B10; A1)', code)]
    scoped_records = {"Sheet1:A2": GeometricRecord(predecessor="A1")}
    safe4 = compute_eval_index(scoped_cells, scoped_records, WB)
    assert _key(code, 2) in safe4


def test_save_geometric_registry_skips_when_unchanged(monkeypatch):
    """save_geometric_registry_for_doc should not call set_document_property when payload matches."""
    import json
    from plugin.calc.python.geometric_recalc import (
        save_geometric_registry_for_doc,
        replace_records_for_sheet,
        reset_geometric_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///save-noop.ods")
    wk = "calc:file:///save-noop.ods"
    replace_records_for_sheet(wk, "Sheet1", {"A2": GeometricRecord(predecessor="A1")})

    expected_payload = json.dumps({"sheets": {"Sheet1": {"A2": "A1"}}})
    set_calls = []

    monkeypatch.setattr(
        "plugin.doc.udprops.read_document_property",
        lambda _doc, prop, default=None: expected_payload if prop == GEOMETRIC_REGISTRY_PROP else default,
    )
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.set_document_property",
        lambda _doc, prop, val: set_calls.append((prop, val)),
    )

    load_geometric_registry_for_doc(doc, wk)
    save_geometric_registry_for_doc(doc, wk)
    assert set_calls == []  # Skipped because payload matches!


def test_save_geometric_registry_skips_empty_when_nothing_stored():
    """An absent registry and no records must not write WriterAgentGeometricRegistry."""
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///geo-empty.ods")
    wk = "uid-geo-empty"
    load_geometric_registry_for_doc(doc, wk)
    save_geometric_registry_for_doc(doc, wk)
    assert GEOMETRIC_REGISTRY_PROP not in doc._user_defined_properties.values


def test_save_geometric_registry_skips_same_content_in_another_sheet_order():
    """Sheet-map key order is not a content change, so save must not rewrite the property."""
    import json

    from plugin.calc.python.geometric_recalc import replace_records_for_sheet
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///geo-order.ods")
    wk = "uid-geo-order"
    stored = json.dumps({"sheets": {"S2": {"A2": "A1"}, "S1": {"A2": "A1"}}})
    doc._user_defined_properties.values[GEOMETRIC_REGISTRY_PROP] = stored
    load_geometric_registry_for_doc(doc, wk)
    for sheet in ("S1", "S2"):
        replace_records_for_sheet(wk, sheet, {"A2": GeometricRecord(predecessor="A1")})
    save_geometric_registry_for_doc(doc, wk)
    assert doc._user_defined_properties.values[GEOMETRIC_REGISTRY_PROP] == stored


def test_save_geometric_registry_overwrites_stored_records_when_none_remain():
    """A stored non-empty registry is still replaced when this workbook has no records left."""
    import json

    from plugin.calc.python.geometric_recalc import replace_records_for_sheet
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///geo-clear.ods")
    wk = "uid-geo-clear"
    stored = json.dumps({"sheets": {"Sheet1": {"A2": "A1"}}})
    doc._user_defined_properties.values[GEOMETRIC_REGISTRY_PROP] = stored
    load_geometric_registry_for_doc(doc, wk)
    replace_records_for_sheet(wk, "Sheet1", {})
    save_geometric_registry_for_doc(doc, wk)
    assert json.loads(doc._user_defined_properties.values[GEOMETRIC_REGISTRY_PROP]) == {"sheets": {}}


def test_two_documents_with_one_url_keep_separate_strip_state(monkeypatch: pytest.MonkeyPatch):
    """Two open documents with the same URL use separate RuntimeUID geometric keys."""
    from plugin.calc.python.geometric_recalc import clear_in_memory_geometric_state
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc_user = CalcDocStub(url="file:///shared.ods", props={"RuntimeUID": "uid-user"})
    doc_copy = CalcDocStub(url="file:///shared.ods", props={"RuntimeUID": "uid-copy"})
    replace_geometric_strip_safe("uid-user", frozenset({EvalIndexKey("uid-user", "np.mean(data)", 2)}))
    _RUNTIME.records[("uid-user", "Sheet1", "A2")] = GeometricRecord(predecessor="A1")

    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_kw: None)
    ensure_geometric_strip_index_for_eval(_eval_cell(doc_copy))
    assert ("uid-user", "Sheet1", "A2") in _RUNTIME.records

    col = ((1.0,), (2.0,))
    pred = ((0.0,),)
    assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc_user)) == [col]
    assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc_copy)) == [col, pred]

    clear_in_memory_geometric_state(workbook_key="uid-copy")
    assert maybe_strip_geometric_eval_args("np.mean(data)", [col, pred], _eval_cell(doc_user)) == [col]


def test_flag_on_reconciles_focused_calc_document(monkeypatch):
    from unittest.mock import MagicMock, patch
    from plugin.calc.python import geometric_recalc
    from plugin.calc.python.geometric_recalc import _on_geometric_config_changed

    ctx = MagicMock()
    doc = MagicMock()
    monkeypatch.setattr(geometric_recalc._RUNTIME, "last_flag", False)
    monkeypatch.setattr(geometric_recalc, "geometric_flag_enabled", lambda: True)

    with (
        patch("plugin.calc.python.geometric_recalc.focused_calc_document", return_value=doc),
        patch("plugin.calc.python.geometric_recalc.reconcile") as mock_reconcile,
    ):
        _on_geometric_config_changed(ctx=ctx)

    mock_reconcile.assert_called_once_with(ctx, doc)


def test_flag_on_without_calc_document_does_nothing(monkeypatch):
    from unittest.mock import MagicMock, patch
    from plugin.calc.python import geometric_recalc
    from plugin.calc.python.geometric_recalc import _on_geometric_config_changed

    ctx = MagicMock()
    monkeypatch.setattr(geometric_recalc._RUNTIME, "last_flag", False)
    monkeypatch.setattr(geometric_recalc, "geometric_flag_enabled", lambda: True)

    with (
        patch("plugin.calc.python.geometric_recalc.focused_calc_document", return_value=None),
        patch("plugin.calc.python.geometric_recalc.reconcile") as mock_reconcile,
    ):
        _on_geometric_config_changed(ctx=ctx)

    mock_reconcile.assert_not_called()


def test_unreadable_sheet_name_is_not_attached(monkeypatch):
    from plugin.tests.testing_utils import CalcDocStub

    _reset_geo()
    doc = CalcDocStub(url="file:///nameless-geo.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PY("first")')
    sheet.getCellByPosition(0, 1).setFormula('=PY("second")')
    sheet.setName("")
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.geometric_flag_enabled", lambda: True
    )
    monkeypatch.setattr("plugin.doc.udprops.read_document_property", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.calc.python.geometric_recalc.set_document_property", lambda *_a, **_k: None)

    reconcile_geometric_sheet("ctx", doc, sheet)

    assert sheet.getCellByPosition(0, 1).getFormula() == '=PY("second")'
    assert all(sname not in ("Sheet", "") for (_wk, sname, _addr) in _RUNTIME.records)


@pytest.mark.parametrize("on_gha", [True, False])
def test_geometric_unregistered_py_525_gate(monkeypatch, on_gha: bool) -> None:
    from types import SimpleNamespace

    from tests.calc.python import test_geometric_recalc_uno as geo_uno

    if on_gha:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    cell = SimpleNamespace(
        getError=lambda: 525,
        getValue=lambda: 0.0,
        getFormula=lambda: '=py("x_geo_live = 41")',
    )
    if on_gha:
        with pytest.raises(AssertionError):
            geo_uno._skip_if_py_unregistered(
                cell, test_name="test_geometric_shared_kernel_a3_reads_a1_f9_stable"
            )
    else:
        assert (
            geo_uno._skip_if_py_unregistered(
                cell, test_name="test_geometric_shared_kernel_a3_reads_a1_f9_stable"
            )
            is True
        )


def test_open_column_data_arg_prevents_cycle_attach():
    """A predecessor whose whole-column data arg covers the successor yields no attach patch."""
    patches, records = _repair(
        [
            _cell("A1", '=PY("first"; B:B)'),
            _cell("B1", '=PY("second")'),
        ],
    )
    assert patches == ()
    assert records == {}


def test_arg_overlaps_box():
    # Box F1:G2 -> (5, 0, 6, 1)
    box = (5, 0, 6, 1)
    assert arg_overlaps_box("G2:G9", box, sheet_name="Sheet1") is True  # touching corner
    assert arg_overlaps_box("H1:H9", box, sheet_name="Sheet1") is False  # disjoint
    assert arg_overlaps_box("3:1", box, sheet_name="Sheet1") is True  # reversed axis range
    assert arg_overlaps_box("G:F", box, sheet_name="Sheet1") is True  # reversed col range
    assert arg_overlaps_box("F:F", box, sheet_name="Sheet1") is True
    assert arg_overlaps_box("2:3", box, sheet_name="Sheet1") is True
    assert arg_overlaps_box("Other.G2:G9", box, sheet_name="Sheet1") is False
    assert arg_overlaps_box("'My Sheet'.G2:G9", box, sheet_name="My Sheet") is True
    assert arg_overlaps_box("'Other Sheet'.G2:G9", box, sheet_name="My Sheet") is False


def test_failed_geometric_registry_read_is_not_overwritten(monkeypatch: pytest.MonkeyPatch):
    """A failed read leaves the workbook unloaded so save_geometric_registry_for_doc does not overwrite it."""
    import json
    from plugin.calc.python.geometric_recalc import (
        records_for_sheet,
        reset_geometric_runtime_for_tests,
    )
    from plugin.tests.testing_utils import CalcDocStub

    reset_geometric_runtime_for_tests()
    doc = CalcDocStub(url="file:///geo-read-fail.ods")
    wk = "uid-geo-read-fail"
    stored_payload = json.dumps({"sheets": {"Sheet1": {"A2": "A1"}}})
    set_calls = []
    fail_read = True

    def _read_prop(_doc, prop, default=None):
        if fail_read:
            raise RuntimeError("UDProp read failed")
        return stored_payload if prop == GEOMETRIC_REGISTRY_PROP else default

    monkeypatch.setattr("plugin.doc.udprops.read_document_property", _read_prop)
    monkeypatch.setattr(
        "plugin.calc.python.geometric_recalc.set_document_property",
        lambda _doc, prop, val: set_calls.append((prop, val)),
    )

    load_geometric_registry_for_doc(doc, wk)
    save_geometric_registry_for_doc(doc, wk)
    assert set_calls == []

    # A later successful read recovers the stored records.
    fail_read = False
    load_geometric_registry_for_doc(doc, wk)
    assert records_for_sheet(wk, "Sheet1")["A2"].predecessor == "A1"


def test_reconcile_returns_early_when_registry_load_fails(monkeypatch):
    from unittest.mock import MagicMock

    from plugin.calc.python import geometric_recalc as gr
    from plugin.calc.python.workbook_state import WorkbookState

    doc = MagicMock()
    doc.RuntimeUID = "uid-reconcile-fail"
    doc.getSheets.return_value.getCount.return_value = 1
    state = WorkbookState.for_doc(doc)
    assert state is not None

    monkeypatch.setattr("plugin.doc.udprops.read_document_property", MagicMock(side_effect=RuntimeError("UDProp read failed")))
    repair_mock = MagicMock()
    monkeypatch.setattr(gr, "_repair_one_sheet", repair_mock)
    save_mock = MagicMock()
    monkeypatch.setattr(gr, "save_geometric_registry_for_doc", save_mock)
    rebuild_mock = MagicMock()
    monkeypatch.setattr(gr, "_rebuild_strip_safe_from_doc", rebuild_mock)

    gr.reconcile(MagicMock(), doc)

    repair_mock.assert_not_called()
    save_mock.assert_not_called()
    rebuild_mock.assert_not_called()


def test_flag_on_saved_from_worker_reconciles_on_ui_thread(tmp_path, monkeypatch):
    import threading

    from plugin.calc.python.geometric_recalc import _on_geometric_config_changed, install_geometric_recalc
    from plugin.calc.python.geometric_recalc_core import CONFIG_KEY
    from plugin.framework.config import reset_config_for_tests, save
    from plugin.framework.event_bus import get_event_bus
    from plugin.framework.queue_executor import MainThread, Policy, main

    _reset_geo()
    cfg_path = tmp_path / "writeragent.json"
    cfg_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("plugin.framework.config.get_config_file_path", lambda: str(cfg_path))
    reset_config_for_tests()

    old_policy = main.policy
    ui_ctx = object()
    doc = _wb_doc("file:///geo-worker.ods")
    reconcile_calls: list[tuple[object, object]] = []

    try:
        MainThread.install(Policy.test_marshal)
        monkeypatch.setattr(MainThread, "_get_async_callback", lambda _self: object())
        monkeypatch.setattr(MainThread, "_poke_main_thread", lambda _self: None)

        install_geometric_recalc()

        worker = threading.Thread(target=lambda: save({CONFIG_KEY: True}))
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()

        monkeypatch.setattr("plugin.calc.python.geometric_recalc.focused_calc_document", lambda _ctx: doc)
        monkeypatch.setattr(
            "plugin.calc.python.geometric_recalc.reconcile",
            lambda ctx, d: reconcile_calls.append((ctx, d)),
        )
        with patch("plugin.framework.config.get_ctx", return_value=ui_ctx):
            main.process_queue()

        assert reconcile_calls == [(ui_ctx, doc)]
    finally:
        get_event_bus().unsubscribe("config:changed", _on_geometric_config_changed)
        _reset_geo()
        MainThread.install(old_policy)
        reset_config_for_tests()


def test_rebuild_formula_with_data_args_keeps_code_expression_unquoted():
    assert rebuild_formula_with_data_args("=PY(A1&B1;C1)", ["C1", "D1"]) == "=PY(A1&B1;C1;D1)"


def test_rebuild_formula_with_data_args_keeps_joined_long_code():
    long_code = "x = '" + "a" * 1500 + "'"
    formula = PyFormula.compose(long_code, ["$B$1"])
    assert '"&"' in formula
    rebuilt = rebuild_formula_with_data_args(formula, ["$B$1", "A1"])
    assert rebuilt is not None
    assert '"&"' in rebuilt
    parsed = PyFormula.parse(rebuilt)
    assert parsed is not None
    assert parsed.code == long_code
    assert parsed.data_args() == ["$B$1", "A1"]
