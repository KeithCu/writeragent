# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Calc formula evaluation messages (no soffice)."""

import pytest

from plugin.calc.calc_utils import FORMULA, VALUE
from plugin.calc.error_detector import ERROR_TYPES
from plugin.calc.formulas import EvaluateFormula, formula_evaluation_error_message
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.tool import ToolContext, prepare_tool_call
from plugin.tests.testing_utils import DisposedException


@pytest.fixture(autouse=True)
def _identity_formula_dialects(monkeypatch):
    monkeypatch.setattr("plugin.calc.formulas.to_api", lambda _doc, text, _pos=None: text)


def test_error_503_is_num_not_div_zero():
    # 503 is #NUM!; it must not share 532's #DIV/0! message.
    message = formula_evaluation_error_message(503)
    assert message == "Formula evaluation error: #NUM! (Invalid numeric value, code 503)"
    assert "#DIV/0!" not in message
    assert "532" not in message


def test_error_532_is_div_zero():
    message = formula_evaluation_error_message(532)
    assert "#DIV/0!" in message
    assert "code 532" in message
    assert "#NUM!" not in message


def test_other_formula_error_codes_keep_their_labels():
    assert "Pair missing bracket (code 508)" in formula_evaluation_error_message(508)
    assert "#REF!" in formula_evaluation_error_message(524)
    assert "#VALUE!" in formula_evaluation_error_message(519)
    assert "Circular reference" in formula_evaluation_error_message(522)
    msg_538 = formula_evaluation_error_message(538)
    assert "Err:" not in msg_538 and "#VALUE!" not in msg_538 and "Array or matrix size" in msg_538
    msg_539 = formula_evaluation_error_message(539)
    assert "Err:" not in msg_539 and "#VALUE!" not in msg_539 and "Unsupported inline array content" in msg_539
    assert formula_evaluation_error_message(9999) == "Formula evaluation error: code 9999"


def test_all_error_types_contain_code():
    for code in ERROR_TYPES:
        msg = formula_evaluation_error_message(code)
        assert msg
        assert f"code {code}" in msg


class _EvalCell:
    """Cell that records setFormula. getCellRangeByName is not used."""

    def __init__(self) -> None:
        self.formulas: list[str] = []
        self.Error = 0
        self.FormulaResultType2 = 1
        self.kind = None
        self.value: float | str = 7
        self.text = "7"
        self.raise_on_set_formula: Exception | None = None

    def setFormula(self, formula: str) -> None:
        if self.raise_on_set_formula is not None:
            raise self.raise_on_set_formula
        self.formulas.append(formula)

    def getType(self):
        return VALUE if self.kind is None else self.kind

    def getValue(self):
        return self.value

    def getString(self) -> str:
        return self.text


class _EmptyNamedRanges:
    def getElementNames(self) -> tuple[str, ...]:
        return ()


class _EvalSheet:
    def __init__(self, name: str, cell: _EvalCell, foreign: _EvalCell | None = None) -> None:
        self.name = name
        self.cell = cell
        self.foreign = foreign if foreign is not None else cell
        self.positions: list[tuple[int, int]] = []
        self.range_calls: list[str] = []
        self.NamedRanges = _EmptyNamedRanges()

    def getName(self) -> str:
        return self.name

    def getRangeAddress(self):
        from types import SimpleNamespace

        return SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=0, EndRow=0)

    def getCellByPosition(self, col: int, row: int) -> _EvalCell:
        self.positions.append((col, row))
        return self.cell

    def queryContentCells(self, _flags: int):
        class _EmptyRanges:
            def getRangeAddresses(self):
                return ()

        return _EmptyRanges()

    def getCellRangeByName(self, name: str):
        # Document-wide resolution: a qualified name or defined name returns
        # the live cell, which is the bug evaluate_formula must not hit.
        self.range_calls.append(name)

        class _Range:
            def __init__(self, target: _EvalCell) -> None:
                self.target = target

            def getCellByPosition(self, _col: int, _row: int) -> _EvalCell:
                return self.target

        return _Range(self.foreign)


class _EvalSheets:
    def __init__(self, live: _EvalSheet, temp: _EvalSheet) -> None:
        self.live = live
        self.temp = temp
        self.names = {live.name}
        self.copied: list[tuple[str, str, int]] = []
        self.removed: list[str] = []
        self.raise_on_remove: Exception | None = None

    def hasByName(self, name: str) -> bool:
        return name in self.names

    def getCount(self) -> int:
        return len(self.names)

    def copyByName(self, src: str, dest: str, index: int) -> None:
        self.copied.append((src, dest, index))
        self.names.add(dest)

    def getByName(self, name: str) -> _EvalSheet:
        if name == self.live.name:
            return self.live
        return self.temp

    def removeByName(self, name: str) -> None:
        if self.raise_on_remove is not None:
            raise self.raise_on_remove
        self.removed.append(name)
        self.names.discard(name)

    def getElementNames(self) -> tuple[str, ...]:
        return tuple(self.names)


class _EvalUndoManager:
    def __init__(self, possible: bool = False) -> None:
        self.possible = possible
        self.hidden_contexts_entered = 0
        self.hidden_contexts_left = 0
        self.cleared = False

    def isUndoPossible(self) -> bool:
        return self.possible

    def enterHiddenUndoContext(self) -> None:
        self.hidden_contexts_entered += 1

    def leaveUndoContext(self) -> None:
        self.hidden_contexts_left += 1

    def clear(self) -> None:
        self.cleared = True


class _EvalDoc:
    def __init__(
        self,
        undo_possible: bool = False,
        modified: bool = False,
        auto_calc: bool = True,
    ) -> None:
        self.live_cell = _EvalCell()
        self.temp_cell = _EvalCell()
        self.live = _EvalSheet("Sheet1", self.live_cell)
        # Qualifying a name on the copy still yields the live cell.
        self.temp = _EvalSheet("temp", self.temp_cell, foreign=self.live_cell)
        self.sheets = _EvalSheets(self.live, self.temp)
        self.undo_mgr = _EvalUndoManager(possible=undo_possible)
        self._modified = modified
        self.set_modified_calls: list[bool] = []
        self.NamedRanges = _EmptyNamedRanges()
        self._auto_calc = auto_calc
        self.auto_calc_calls: list[bool] = []

    def isAutomaticCalculationEnabled(self) -> bool:
        return self._auto_calc

    def enableAutomaticCalculation(self, enabled: bool) -> None:
        self._auto_calc = enabled
        self.auto_calc_calls.append(enabled)

    def supportsService(self, service: str) -> bool:
        return service == CALC_DOCUMENT_SERVICE

    def getSheets(self) -> _EvalSheets:
        return self.sheets

    def getCurrentController(self):
        return self

    def getActiveSheet(self) -> _EvalSheet:
        return self.live

    def getUndoManager(self) -> _EvalUndoManager:
        return self.undo_mgr

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, val: bool) -> None:
        self._modified = val
        self.set_modified_calls.append(val)


def _eval_ctx(doc: _EvalDoc) -> ToolContext:
    return ToolContext(doc, None, "calc", None)


def test_evaluate_formula_sheet_qualified_cell_does_not_write_the_live_sheet():
    # getCellRangeByName("Sheet1.C5") resolves the live sheet. The context
    # is only the bare coordinate on the temporary copy.
    doc = _EvalDoc()
    result = EvaluateFormula().execute(_eval_ctx(doc), formula="=A1+1", cell="Sheet1.C5")

    assert result["status"] == "ok"
    assert result["result"] == 7
    assert doc.live_cell.formulas == []
    assert doc.live.positions == []
    assert doc.live.range_calls == []
    assert doc.temp.range_calls == []
    assert doc.temp.positions == [(2, 4)]
    assert doc.temp_cell.formulas == ["=A1+1"]
    assert doc.sheets.removed  # the copy is deleted afterwards


def test_evaluate_formula_apostrophe_sheet_prefix_uses_bare_coordinate():
    doc = _EvalDoc()
    doc.sheets.names.add("Bob's list")
    result = EvaluateFormula().execute(_eval_ctx(doc), formula="=A1+1", cell="Bob's list.C5")

    assert result["status"] == "ok"
    assert result["result"] == 7
    assert doc.live_cell.formulas == []
    assert doc.temp.positions == [(2, 4)]
    assert doc.temp_cell.formulas == ["=A1+1"]


def test_evaluate_formula_defined_name_does_not_write_the_live_sheet():
    doc = _EvalDoc()
    result = EvaluateFormula().execute(_eval_ctx(doc), formula="=1", cell="TaxRate")

    assert result["status"] == "error"
    assert "TaxRate" in result["message"] or "TAXRATE" in result["message"]
    assert doc.live_cell.formulas == []
    assert doc.temp_cell.formulas == []
    assert doc.sheets.copied == []
    assert doc.temp.range_calls == []


def test_evaluate_formula_nonzero_result_skips_the_result_type_read():
    # A non-zero getValue() is always a number, so formula_cell_result returns it
    # before reading FormulaResultType2. The fake has no such property, so a read
    # would raise instead of returning 5.0.
    doc = _EvalDoc()
    doc.temp_cell.kind = FORMULA
    doc.temp_cell.value = 5
    doc.temp_cell.text = "5"
    del doc.temp_cell.FormulaResultType2

    result = EvaluateFormula().execute(_eval_ctx(doc), formula="=2+3", cell="A1")

    assert result["status"] == "ok"
    assert result["result"] == 5.0
    assert isinstance(result["result"], float)
    assert result["result_type"] == "formula"


def test_evaluate_formula_numeric_zero_stays_a_number():
    doc = _EvalDoc()
    doc.temp_cell.kind = FORMULA
    doc.temp_cell.value = 0.0
    doc.temp_cell.text = "0"
    doc.temp_cell.FormulaResultType2 = 1

    result = EvaluateFormula().execute(_eval_ctx(doc), formula="=1-1", cell="A1")

    assert result["status"] == "ok"
    assert result["result"] == 0.0
    assert result["result_type"] == "formula"
    assert not isinstance(result["result"], str)

    text_doc = _EvalDoc()
    text_doc.temp_cell.kind = FORMULA
    text_doc.temp_cell.value = 0.0
    text_doc.temp_cell.text = "hello"
    text_doc.temp_cell.FormulaResultType2 = 2
    text = EvaluateFormula().execute(_eval_ctx(text_doc), formula='="hello"', cell="A1")
    assert text["status"] == "ok"
    assert text["result"] == "hello"


def test_evaluate_formula_string_zero_stays_a_string():
    """A formula whose result is text "0", "0.0", "-0" must remain a string when result type is not VALUE."""
    for text_val in ("0", "0.0", "0.00", "-0", "-0.0"):
        doc = _EvalDoc()
        doc.temp_cell.kind = FORMULA
        doc.temp_cell.value = 0.0
        doc.temp_cell.text = text_val
        doc.temp_cell.FormulaResultType2 = 2  # STRING, not VALUE

        result = EvaluateFormula().execute(_eval_ctx(doc), formula=f'="{text_val}"', cell="A1")
        assert result["status"] == "ok"
        assert result["result"] == text_val
        assert isinstance(result["result"], str)


def test_evaluate_formula_undo_guard_when_undo_possible():
    doc = _EvalDoc(undo_possible=True)
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["status"] == "ok"
    assert doc.undo_mgr.hidden_contexts_entered == 1
    assert doc.undo_mgr.hidden_contexts_left == 1
    assert doc.undo_mgr.cleared is False


def test_evaluate_formula_undo_guard_when_undo_not_possible():
    doc = _EvalDoc(undo_possible=False, modified=False)
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["status"] == "ok"
    assert doc.undo_mgr.hidden_contexts_entered == 0
    assert doc.undo_mgr.cleared is True
    assert False in doc.set_modified_calls


def test_evaluate_formula_cleanup_failure_no_clear_and_warns():
    doc = _EvalDoc(undo_possible=False, modified=False)
    doc.sheets.raise_on_remove = RuntimeError("Lock contention")
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["status"] == "ok"
    assert "warning" in res
    assert "Failed to clean up" in res["warning"]
    assert doc.undo_mgr.cleared is False
    assert False not in doc.set_modified_calls


def test_evaluate_formula_cleanup_failure_when_eval_fails_returns_error(monkeypatch):
    doc = _EvalDoc(undo_possible=False, modified=False)
    doc.sheets.raise_on_remove = RuntimeError("Lock contention")

    def _broken_get_by_name(_name: str):
        raise RuntimeError("Sheet retrieval failure")

    monkeypatch.setattr(doc.sheets, "getByName", _broken_get_by_name)
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["status"] == "error"
    assert "Failed to clean up" in res["message"]


def test_evaluate_formula_none_parameters():
    doc = _EvalDoc()
    res1 = EvaluateFormula().execute(_eval_ctx(doc), formula="", cell="A1")
    assert res1["status"] == "error"
    assert "formula is required" in res1["message"]

    prep = prepare_tool_call(EvaluateFormula(), _eval_ctx(doc), "evaluate_formula", {"formula": "=2+3", "cell": None})
    assert prep.error is None and prep.kwargs["cell"] == "A1"
    res2 = EvaluateFormula().execute(_eval_ctx(doc), **prep.kwargs)
    assert res2["status"] == "ok"
    assert res2["result"] == 7


def test_evaluate_formula_set_formula_raising():
    doc = _EvalDoc()
    doc.temp_cell.raise_on_set_formula = RuntimeError("Unexpected syntax error")
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=BAD()", cell="B2")
    assert res["status"] == "error"
    assert "=BAD()" in res["message"]
    assert "B2" in res["message"]
    assert "Unexpected syntax error" in res["message"]

    from plugin.framework.errors import DocumentDisposedError

    disposed_doc = _EvalDoc()
    disposed_doc.temp_cell.raise_on_set_formula = DisposedException("Sheet disposed")
    with pytest.raises(DocumentDisposedError):
        EvaluateFormula().execute(_eval_ctx(disposed_doc), formula="=1+1", cell="A1")


def test_evaluate_formula_holds_doc_lock_despite_read_only():
    """EvaluateFormula inserts and removes a temporary sheet, so it must hold the document lock."""
    assert EvaluateFormula().requires_document_lock() is True


def test_evaluate_formula_flags_array_results():
    res = EvaluateFormula().execute(_eval_ctx(_EvalDoc()), formula="=SORT(A1:A5)", cell="A1")
    assert res["status"] == "ok"
    assert res["requires_array"] is True
    assert "only the top-left value" in res["note"]
    plain = EvaluateFormula().execute(_eval_ctx(_EvalDoc()), formula="=2+3", cell="A1")
    assert "requires_array" not in plain
    filter_res = EvaluateFormula().execute(_eval_ctx(_EvalDoc()), formula="=FILTER(A1:A5;A1:A5>0)", cell="A1")
    assert filter_res["status"] == "ok"
    assert filter_res["requires_array"] is True
    nested_py = EvaluateFormula().execute(_eval_ctx(_EvalDoc()), formula='=TRANSPOSE(PY("result = [1, 2]"))', cell="A1")
    assert nested_py["status"] == "ok"
    assert nested_py["requires_array"] is True
    assert "only the top-left value" in nested_py["note"]
    assert "write_range" not in nested_py["note"]


def test_evaluate_formula_cleanup_failure_still_propagates_disposed_document(monkeypatch):
    # A return inside finally would turn a DisposedException from the
    # evaluation into a "Failed to clean up" tool error.
    doc = _EvalDoc(undo_possible=False, modified=False)
    doc.sheets.raise_on_remove = RuntimeError("Lock contention")

    def _disposed_get_by_name(_name: str):
        raise DisposedException("gone")

    monkeypatch.setattr(doc.sheets, "getByName", _disposed_get_by_name)
    with pytest.raises(DisposedException):
        EvaluateFormula().execute(_eval_ctx(doc), formula="=1+1", cell="A1")


def test_evaluate_formula_cleanup_disposal_is_document_disposed():
    doc = _EvalDoc(undo_possible=False, modified=False)
    doc.sheets.raise_on_remove = DisposedException("gone")

    res = EvaluateFormula().execute_safe(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_evaluate_formula_cell_lookup_disposal_is_document_disposed(monkeypatch):
    doc = _EvalDoc(undo_possible=False, modified=False)

    def _disposed_cell(_col: int, _row: int):
        raise DisposedException("gone")

    monkeypatch.setattr(doc.temp, "getCellByPosition", _disposed_cell)
    res = EvaluateFormula().execute_safe(_eval_ctx(doc), formula="=1+1", cell="A1")
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_evaluate_formula_empty_formula_and_calc_error_codes():
    from plugin.app import get_tools

    doc = _EvalDoc()
    tool = get_tools().get("evaluate_formula")

    res_empty = tool.execute_safe(_eval_ctx(doc), formula="  ", cell="A1")
    assert res_empty["status"] == "error"
    assert res_empty["code"] == "INVALID_PARAM"
    assert doc.temp_cell.formulas == []

    doc.temp_cell.Error = 532
    res_err = tool.execute_safe(_eval_ctx(doc), formula="=1/0", cell="A1")
    assert res_err["status"] == "error"
    assert res_err["code"] == "CALC_ERROR"
    assert res_err["error_code"] == 532
    assert res_err["message"] == formula_evaluation_error_message(532)


def test_evaluate_formula_repairs_py_literal_newlines():
    doc = _EvalDoc()
    res = EvaluateFormula().execute(_eval_ctx(doc), formula='=PY("x = 2\\nresult = x")', cell="A1")
    assert res["status"] == "ok"
    assert doc.temp_cell.formulas == ['=PY("x = 2\nresult = x")']


def test_evaluate_formula_writes_calc_grammar(monkeypatch):
    monkeypatch.setattr(
        "plugin.calc.formulas.to_api",
        lambda _doc, text, _pos=None: "=SUM(A1;B1)" if text == "=SUM(A1,B1)" else text,
    )
    doc = _EvalDoc()
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=SUM(A1,B1)", cell="A1")
    assert res["status"] == "ok"
    assert doc.temp_cell.formulas == ["=SUM(A1;B1)"]
    assert res["formula"] == "=SUM(A1;B1)"


def test_evaluate_formula_restores_copied_formulas_before_eval(monkeypatch):
    calls: list[tuple[str, object, object, list[str]]] = []
    unfixed_formulas: list[str] = []
    unfixed_names: list[str] = []

    def _record_names(doc_arg, src, dst, _src_idx, _dst_idx):
        assert doc_arg is doc
        calls.append(("names", src, dst, list(doc.temp_cell.formulas)))
        return list(unfixed_names)

    def _record_formulas(src, dst, **_kwargs):
        calls.append(("formulas", src, dst, list(doc.temp_cell.formulas)))
        return list(unfixed_formulas)

    monkeypatch.setattr("plugin.calc.formulas.restore_copied_named_ranges", _record_names)
    monkeypatch.setattr("plugin.calc.formulas.restore_copied_formulas", _record_formulas)

    doc = _EvalDoc(undo_possible=True, modified=False)
    res = EvaluateFormula().execute(_eval_ctx(doc), formula="=A1", cell="C1")
    assert res["status"] == "ok"
    assert "warning" not in res
    assert calls == [
        ("names", doc.live, doc.temp, []),
        ("formulas", doc.live, doc.temp, []),
    ]
    assert doc.temp_cell.formulas == ["=A1"]
    assert doc.sheets.removed
    assert doc.undo_mgr.hidden_contexts_entered == 1
    assert doc.undo_mgr.hidden_contexts_left == 1

    calls.clear()
    unfixed_names[:] = ["named range 'LocalRel'"]
    unfixed_formulas[:] = ["array formula C1:C2"]
    doc = _EvalDoc(undo_possible=True, modified=False)
    doc.sheets.raise_on_remove = RuntimeError("Lock contention")
    warned = EvaluateFormula().execute(_eval_ctx(doc), formula="=C1", cell="E1")
    assert warned["status"] == "ok"
    assert calls == [
        ("names", doc.live, doc.temp, []),
        ("formulas", doc.live, doc.temp, []),
    ]
    assert "2 copied references" in warned["warning"]
    assert "named range 'LocalRel'" in warned["warning"]
    assert "Failed to clean up" in warned["warning"]
    assert doc.undo_mgr.hidden_contexts_entered == 1
    assert doc.undo_mgr.hidden_contexts_left == 1


def test_evaluate_formula_temporarily_enables_autocalc():
    doc_on = _EvalDoc(auto_calc=True)
    res_on = EvaluateFormula().execute(_eval_ctx(doc_on), formula="=1+1", cell="A1")
    assert res_on["status"] == "ok"
    assert doc_on.auto_calc_calls == []

    doc_off = _EvalDoc(auto_calc=False)
    res_off = EvaluateFormula().execute(_eval_ctx(doc_off), formula="=1+1", cell="A1")
    assert res_off["status"] == "ok"
    assert doc_off.auto_calc_calls == [True, False]
    assert doc_off.isAutomaticCalculationEnabled() is False

    doc_err = _EvalDoc(auto_calc=False)
    doc_err.temp_cell.raise_on_set_formula = RuntimeError("boom")
    res_err = EvaluateFormula().execute(_eval_ctx(doc_err), formula="=BAD()", cell="A1")
    assert res_err["status"] == "error"
    assert doc_err.auto_calc_calls == [True, False]
    assert doc_err.isAutomaticCalculationEnabled() is False
