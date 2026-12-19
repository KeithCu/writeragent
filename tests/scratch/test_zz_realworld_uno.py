# Throwaway harness: run the spreadsheet importer over real workbooks and record
# every formula cell's outcome. Not part of the repo's test suite.
#
# Env: RW_FILE=<workbook path>, RW_OUT=<json output path>, RW_VECTORIZE=1|0
from __future__ import annotations

import json
import os
import time
import traceback

from plugin.framework.uno_context import get_desktop
from plugin.testing_runner import native_test


def _func_names(formula):
    from plugin.contrib.calc_formula_parser import FunctionNode, parse_formula
    from plugin.calc.spreadsheet_import.preprocess import normalize_lo_formula_for_parse

    try:
        ast = parse_formula(normalize_lo_formula_for_parse(formula))
    except Exception:
        return None
    names = []
    try:
        for node in ast:
            if isinstance(node, FunctionNode):
                names.append(str(node.tvalue).upper().replace("_XLFN.", ""))
    except Exception:
        return None
    return names


def _why(formula, addr):
    """Re-run translation to get the TranslationError message."""
    from plugin.contrib.calc_formula_parser import parse_formula
    from plugin.calc.spreadsheet_import.preprocess import normalize_lo_formula_for_parse
    from plugin.calc.spreadsheet_import import translate as tr

    try:
        ast = parse_formula(normalize_lo_formula_for_parse(formula))
    except Exception as exc:
        return "parse: %s: %s" % (type(exc).__name__, str(exc)[:200])
    try:
        tr._emit_expr(ast, tr._CodegenState(addr))
        return "ok"
    except tr.TranslationError as exc:
        return str(exc)[:300]
    except RecursionError:
        return "RecursionError"
    except Exception as exc:
        return "%s: %s" % (type(exc).__name__, str(exc)[:200])


def _jsonable(v):
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return repr(v)
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return repr(v)


def _convert_sheet(doc, sheet, vectorize):
    from plugin.calc.bridge import used_range_address
    from plugin.calc.address_utils import parse_address
    from plugin.calc.spreadsheet_import.emit import build_converted_output_model
    from plugin.calc.spreadsheet_import.ingest import ingest_sheet
    from plugin.calc.spreadsheet_import.pipeline import _unique_sheet_name, fetch_actual_values
    from plugin.calc.spreadsheet_import.preserve import enrich_number_formats
    from plugin.calc.spreadsheet_import.verify import verify_converted_cells

    model = ingest_sheet(sheet)
    try:
        from plugin.calc.spreadsheet_import.pipeline import document_search_mode
        model.search_mode = document_search_mode(doc)
    except ImportError:
        pass
    enrich_number_formats(sheet, model)
    sheet_bounds = {}
    sheets = doc.getSheets()
    for i in range(sheets.getCount()):
        sh = sheets.getByIndex(i)
        a = used_range_address(sh)
        sheet_bounds[sh.getName().upper()] = (a.EndColumn, a.EndRow)
    output, report = build_converted_output_model(model, vectorize=vectorize, sheet_bounds=sheet_bounds)
    # Isolated evaluation: every converted =PY() goes on a scratch sheet at its own
    # address, with unqualified data ranges pointed at the source sheet, so each
    # conversion reads only original values (no knock-on failures).
    import re as _re
    from plugin.calc.python.formula_edit import PyFormula

    target_name = _unique_sheet_name(sheets, "PythonImport")
    sheets.insertNewByName(target_name, sheets.getCount())
    target = sheets.getByName(target_name)
    qual = "$'%s'." % sheet.getName().replace("'", "''")
    ref_re = _re.compile(r"^\$?[A-Za-z]{1,3}\$?\d+(:\$?[A-Za-z]{1,3}\$?\d+)?$|^\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}$|^\$?\d+:\$?\d+$")
    converted = list(report.converted)
    for a in converted:
        pf = PyFormula.parse(output.cells[a].formula)
        args = [(qual + x) if ref_re.match(x.strip()) else x for x in pf.data_args()]
        col, row = parse_address(a)
        target.getCellByPosition(col, row).setFormula(PyFormula.compose(pf.code, args))
    t0 = time.time()
    doc.calculateAll()
    calc_secs = time.time() - t0
    actual = fetch_actual_values(target, converted)
    mismatches = {}
    for m in verify_converted_cells(model, output, report, actual_values=actual):
        col, row = parse_address(m.address)
        cell = target.getCellByPosition(col, row)
        mismatches[m.address] = (m, cell.getString(), cell.getError())
    cascade = set()
    cells = []
    skipped = {t.address: t.reason for t in report.skipped}
    conv = set(converted)
    for addr, rec in model.cells.items():
        if rec.type not in ("formula", "error", "array_formula", "prompt", "py_formula") or not rec.formula:
            continue
        row = {"addr": addr, "formula": rec.formula, "expected": _jsonable(rec.value), "type": rec.type}
        if addr in conv:
            oc = output.cells.get(addr)
            row["py"] = oc.formula if oc else None
            if addr in mismatches:
                m, text, err = mismatches[addr]
                row["status"] = "mismatch"
                row["actual"] = _jsonable(m.actual)
                row["actual_text"] = text[:300]
                row["actual_err"] = err
                row["msg"] = m.message
            else:
                row["status"] = "ok"
                if addr in cascade:
                    row["cascade"] = True
        elif addr in skipped:
            row["status"] = "skipped"
            row["reason"] = skipped[addr]
            if skipped[addr] in ("UNSUPPORTED_FUNCTION", "UNSUPPORTED_ARITY", "PARSE_ERROR", "EMIT_ERROR"):
                row["why"] = _why(rec.formula, addr)
        else:
            row["status"] = "native"  # no function: stays Calc on purpose
        row["funcs"] = _func_names(rec.formula)
        cells.append(row)
    sheets.removeByName(target_name)
    return {"cells": cells, "calc_secs": calc_secs}


@native_test
def test_realworld(ctx):
    import uno
    from plugin.framework.config import save

    save({"scripting.python_venv_path": "/opt/pyvenv"})
    path = os.environ["RW_FILE"]
    out_path = os.environ["RW_OUT"]
    vectorize = os.environ.get("RW_VECTORIZE", "1") == "1"
    result = {"file": os.path.basename(path), "vectorize": vectorize, "sheets": []}
    desktop = get_desktop(ctx)
    hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True)
    doc = desktop.loadComponentFromURL(uno.systemPathToFileUrl(path), "_blank", 0, (hidden, uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="ReadOnly", Value=True)))
    try:
        # Recalculate first so the snapshot is LibreOffice's own value, not a cached Excel one.
        doc.calculateAll()
        sheets = doc.getSheets()
        names = [sheets.getByIndex(i).getName() for i in range(sheets.getCount())]
        for name in names:
            entry = {"sheet": name}
            t0 = time.time()
            try:
                entry.update(_convert_sheet(doc, sheets.getByName(name), vectorize))
            except Exception:
                entry["crash"] = traceback.format_exc()[-3000:]
            entry["secs"] = round(time.time() - t0, 2)
            result["sheets"].append(entry)
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(result, fh)
    finally:
        try:
            doc.close(True)
        except Exception:
            pass
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
