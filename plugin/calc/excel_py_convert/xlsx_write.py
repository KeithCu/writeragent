# SPDX-License-Identifier: GPL-3.0-or-later
"""Write Excel OOXML packages for DAG =PY and native Python-in-Excel (_xlws.PY).

Both writers follow the same pipeline: guard -> plan -> ``_patch_cells`` -> ``_write_package``.
Handles atomic ZIP writes, worksheet XML patching,
cell/row ordering in sheetData, and spill range clearing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET  # nosemgrep: use-defused-xml  # local .xlsx ZIP parts
import zipfile

from plugin.calc.excel_py_convert.models import find_sheet_ci
from plugin.calc.excel_py_convert.ooxml_util import (
    CALC_CHAIN_REL_TYPE_SUFFIX,
    CONTENT_TYPES_NS,
    PACKAGE_REL_NS,
    PYTHON_SCRIPT_REL_TYPE,
    SSML_NS,
    find_child,
    local_name,
    parse_and_extract_namespaces,
    rewrite_zip,
    serialize_xml_preserving_namespaces,
    workbook_sheets,
    xml_namespace_lock,
)
from plugin.calc.address_utils import canonical, index_to_column
from plugin.calc.excel_py_convert.parse_excel_ooxml import (
    row_col_1based,
    shared_formula_map,
    a1_span_bounds,
    expand_shared,
    is_xlws_py,
    iter_formula_cells,
)
from plugin.calc.formula_fill import adjust_a1_formula
from plugin.calc.excel_py_convert.to_excel import (
    assign_script_bank,
    deps_for_xlws_export,
    xlws_py_formula,
)
from plugin.calc.python.formula_edit import PyFormula

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from plugin.calc.excel_py_convert.models import ConversionReport, ConvertedCell, SheetInfo

_INVALID_XML_CHARS_RE = re.compile(r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")


def _xml_tag(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def _sheet_lookup(sheets: Sequence[SheetInfo]) -> Callable[[str], SheetInfo | None]:
    """Return a lookup by exact title, then case-folded title, for sheets with a part_name."""
    by_title = {s.title: s for s in sheets if s.part_name}
    return lambda title: find_sheet_ci(by_title, title)


def _shift_a1_formula(body: str, rows: int, cols: int) -> str | None:
    """Shift a non-PY shared-formula master by (rows, cols) using A1 rules.

    Returns None when the shift introduces a ``#REF!`` that the master did not have.
    """
    master_clean = body.lstrip("=")
    shifted_text = adjust_a1_formula(master_clean, cols, rows)
    if "#REF!" in shifted_text and "#REF!" not in master_clean:
        return None
    return shifted_text


def _unshare_groups_touching(ws_root: ET.Element, sheet_title: str, write_addrs: set[str]) -> None:
    """Expand shared formula groups touched by write_addrs so unwritten cells preserve shifted formulas."""
    shared_groups: dict[str, list[tuple[str, ET.Element]]] = {}
    shared_masters: dict[str, tuple[str, str]] = {}
    for a1, f, body in iter_formula_cells(ws_root):
        if (f.attrib.get("t") or "") == "shared":
            si = f.attrib.get("si") or ""
            if body:
                shared_masters[si] = (body, a1)
            shared_groups.setdefault(si, []).append((a1, f))

    for si, members in shared_groups.items():
        if not any(canonical(a1) in write_addrs for a1, _formula_el in members):
            continue
        master_info: tuple[str, str] | None = None
        for a1, formula_el in members:
            if canonical(a1) not in write_addrs:
                if master_info is None:
                    master_info = shared_masters.get(si)
                    if master_info is None:
                        raise ValueError(f"Shared formula group si={si} in {sheet_title!r} has no master body")
                text = expand_shared(master_info, a1, shift_other=_shift_a1_formula)
                if text is None:
                    reason = (
                        f"shifter refused {master_info[0]!r}"
                        if is_xlws_py(master_info[0])
                        else "out-of-bounds shift produced #REF!"
                    )
                    raise ValueError(f"Cannot unshare formula for {sheet_title}!{a1} in si={si}: {reason}")
                formula_el.text = text.lstrip("=")
            for key in ("si", "t", "ref"):
                formula_el.attrib.pop(key, None)


def _patch_content_types(
    data: bytes,
    *,
    strip_python: bool = False,
    ensure_python_scripts: bool = False,
) -> bytes:
    """Remove the calcChain Override and optionally toggle the Python parts."""
    try:
        root, ns_map = parse_and_extract_namespaces(data)
    except ET.ParseError as exc:
        raise ValueError(f"malformed [Content_Types].xml: {exc}") from exc
    changed = False
    for child in list(root):
        if local_name(child.tag) != "Override":
            continue
        part_name = (child.attrib.get("PartName") or "").lstrip("/")
        if part_name == "xl/calcChain.xml" or (
            strip_python
            and (part_name == "xl/pythonScripts.xml" or part_name.startswith("xl/pythonScripts/"))
        ):
            root.remove(child)
            changed = True
    existing = {(c.attrib.get("PartName") or "") for c in root if local_name(c.tag) == "Override"}
    tag = _xml_tag(CONTENT_TYPES_NS, "Override")
    if ensure_python_scripts and "/xl/pythonScripts.xml" not in existing:
        ET.SubElement(root, tag, attrib={"PartName": "/xl/pythonScripts.xml", "ContentType": "application/xml"})
        changed = True
    if not changed:
        return data
    return serialize_xml_preserving_namespaces(root, ns_map)


def _target_basename(rel: ET.Element) -> str:
    return rel.attrib.get("Target", "").replace("\\", "/").rstrip("/").split("/")[-1]


def _is_python_script_rel(rel: ET.Element) -> bool:
    return rel.attrib.get("Type") == PYTHON_SCRIPT_REL_TYPE or _target_basename(rel) == "pythonScripts.xml"


def _next_rid_num(rels_root: ET.Element) -> int:
    best = 0
    for rel in rels_root:
        if local_name(rel.tag) != "Relationship":
            continue
        rid = rel.attrib.get("Id", "")
        if rid.startswith("rId") and rid[3:].isdigit():
            best = max(best, int(rid[3:]))
    return best + 1


def _strip_rels_python(data: bytes) -> bytes:
    """Remove Python-in-Excel and calcChain Relationship elements from .rels files."""
    # Parse the XML: a single-line .rels file loses its whole body under line filtering.
    try:
        root, ns_map = parse_and_extract_namespaces(data)
    except ET.ParseError as exc:
        raise ValueError(f"malformed relationship XML (.rels): {exc}") from exc
    changed = False
    for child in list(root):
        if local_name(child.tag) == "Relationship":
            rel_type = child.attrib.get("Type", "")
            if (
                _is_python_script_rel(child)
                or rel_type.endswith(CALC_CHAIN_REL_TYPE_SUFFIX)
                or _target_basename(child) == "calcChain.xml"
            ):
                root.remove(child)
                changed = True
    if not changed:
        return data
    return serialize_xml_preserving_namespaces(root, ns_map)


def _row_num(el: ET.Element, prev: int) -> int:
    r_attr = el.attrib.get("r")
    if r_attr is None:
        return prev + 1
    try:
        return int(r_attr)
    except ValueError:
        return prev + 1


def _col_num(el: ET.Element, prev: int) -> int:
    c_r = el.attrib.get("r")
    if not c_r:
        return prev + 1
    row, col = row_col_1based(c_r)
    if row == 0 and col == 0:
        return prev + 1
    return col


class _WorksheetCellIndex:
    """Index of rows and cells in a worksheet for ascending-order lookup and insertion."""

    def __init__(self, ws_root: ET.Element) -> None:
        sheet_data = find_child(ws_root, "sheetData")
        if sheet_data is None:
            sheet_data = ET.SubElement(ws_root, _xml_tag(SSML_NS, "sheetData"))
        self.sheet_data: ET.Element = sheet_data
        self.rows: dict[int, ET.Element] = {}
        self.cells_by_row: dict[ET.Element, dict[int, ET.Element]] = {}
        self.max_row: int = 0
        self.max_col_by_row: dict[ET.Element, int] = {}
        self.has_non_row: bool = False
        self.has_non_c_by_row: dict[ET.Element, bool] = {}
        self._build_index()

    def _build_index(self) -> None:
        current_row_num = 0
        for row in list(self.sheet_data):
            if local_name(row.tag) != "row":
                self.has_non_row = True
                continue
            current_row_num = _row_num(row, current_row_num)
            if current_row_num > self.max_row:
                self.max_row = current_row_num
            self.rows[current_row_num] = row
            row_cells: dict[int, ET.Element] = {}
            current_col_num = 0
            max_col = 0
            has_non_c = False
            for c in list(row):
                if local_name(c.tag) != "c":
                    has_non_c = True
                    continue
                current_col_num = _col_num(c, current_col_num)
                if current_col_num > max_col:
                    max_col = current_col_num
                row_cells[current_col_num] = c
            self.cells_by_row[row] = row_cells
            self.max_col_by_row[row] = max_col
            self.has_non_c_by_row[row] = has_non_c

    def ensure_cell(self, a1: str) -> ET.Element:
        target_row, target_col = row_col_1based(a1)
        if target_row == 0 and target_col == 0:
            raise ValueError(f"invalid A1: {a1!r}")

        # 1. Locate or insert <row> in ascending order
        row_el = self.rows.get(target_row)
        if row_el is None:
            row_el = ET.Element(_xml_tag(SSML_NS, "row"), attrib={"r": str(target_row)})

            # Append when the new row sorts after every existing row and the parent
            # holds only rows (no extLst or other children); otherwise insert at the
            # sorted position. Appending keeps a run of ascending writes linear in the row count.
            if not self.has_non_row and target_row > self.max_row:
                self.sheet_data.append(row_el)
                self.max_row = target_row
            else:
                # Insert after the last <row>, not at the end: sheetData may end with extLst.
                insert_row_idx = 0
                current_row_num = 0
                for idx, r in enumerate(list(self.sheet_data)):
                    if local_name(r.tag) != "row":
                        continue
                    insert_row_idx = idx + 1
                    current_row_num = _row_num(r, current_row_num)
                    if current_row_num > target_row:
                        insert_row_idx = idx
                        break
                self.sheet_data.insert(insert_row_idx, row_el)
                if target_row > self.max_row:
                    self.max_row = target_row
            self.rows[target_row] = row_el
            self.cells_by_row[row_el] = {}
            self.max_col_by_row[row_el] = 0
            self.has_non_c_by_row[row_el] = False

        # 2. Locate or insert <c> in ascending order within row_el
        row_cells = self.cells_by_row[row_el]
        if target_col in row_cells:
            return row_cells[target_col]

        col_str = index_to_column(target_col - 1)
        a1_canonical = f"{col_str}{target_row}"

        cell = ET.Element(_xml_tag(SSML_NS, "c"), attrib={"r": a1_canonical})

        max_col = self.max_col_by_row[row_el]
        has_non_c = self.has_non_c_by_row[row_el]

        # Append when the new cell sorts after every existing cell and the parent
        # holds only cells (no extLst or other children); otherwise insert at the
        # sorted position. Appending keeps a run of ascending writes linear in the row count.
        if not has_non_c and target_col > max_col:
            row_el.append(cell)
            self.max_col_by_row[row_el] = target_col
        else:
            insert_col_idx = len(row_el)
            current_col_num = 0
            for idx, c in enumerate(list(row_el)):
                if local_name(c.tag) != "c":
                    insert_col_idx = idx
                    break
                current_col_num = _col_num(c, current_col_num)
                if current_col_num > target_col:
                    insert_col_idx = idx
                    break
            row_el.insert(insert_col_idx, cell)
            if target_col > max_col:
                self.max_col_by_row[row_el] = target_col
        row_cells[target_col] = cell
        return cell


def _insert_before(parent: ET.Element, el: ET.Element, names: tuple[str, ...]) -> None:
    insert_idx = len(parent)
    for idx, child in enumerate(list(parent)):
        if local_name(child.tag) in names:
            insert_idx = idx
            break
    parent.insert(insert_idx, el)


def _set_cell_xlws_formula(
    a1: str,
    formula: str,
    array_ref: str = "",
    *,
    index: _WorksheetCellIndex,
) -> None:
    """Set formula on cell, clearing stale si, ca, v, is, and t attributes."""
    cell = index.ensure_cell(a1)
    # Drop cached value / type so Excel recalculates from the formula.
    for child in list(cell):
        if local_name(child.tag) in ("v", "is"):
            cell.remove(child)
    cell.attrib.pop("t", None)
    f = find_child(cell, "f")
    if f is None:
        f = ET.Element(_xml_tag(SSML_NS, "f"))
        _insert_before(cell, f, ("v", "is", "extLst"))
    body = formula[1:] if formula.startswith("=") else formula
    f.text = body
    f.attrib.pop("si", None)
    f.attrib.pop("ca", None)
    if array_ref:
        f.set("t", "array")
        f.set("ref", array_ref.replace("$", ""))
    else:
        f.attrib.pop("t", None)
        f.attrib.pop("ref", None)


def _clear_spill_xml(anchor: str, array_ref: str, index: _WorksheetCellIndex) -> None:
    """Clear cached/array result cells in *array_ref* from XML, keeping the anchor."""
    bounds = a1_span_bounds(array_ref)
    if bounds is None:
        return
    (col1, row1), (col2, row2) = bounds
    anchor_r, anchor_c = row_col_1based(anchor)

    for r, row_el in index.rows.items():
        if not (row1 <= r <= row2):
            continue
        row_cells = index.cells_by_row[row_el]
        if not row_cells:
            continue
        for col, c in row_cells.items():
            if not (col1 <= col <= col2) or (r, col) == (anchor_r, anchor_c):
                continue
            for child in list(c):
                if local_name(child.tag) in ("f", "v", "is"):
                    c.remove(child)
            c.attrib.pop("t", None)


_WORKBOOK_AFTER_CALC_PR = (
    "oleSize",
    "customWorkbookViews",
    "pivotCaches",
    "smartTagPr",
    "smartTagTypes",
    "webPublishing",
    "fileRecoverPr",
    "webPublishObjects",
    "extLst",
)


def _ensure_workbook_full_calc_on_load(wb: ET.Element) -> None:
    """Ensure workbook has calcPr with fullCalcOnLoad="1" in schema order."""
    calc_pr = find_child(wb, "calcPr")
    if calc_pr is not None:
        calc_pr.attrib["fullCalcOnLoad"] = "1"
        return
    calc_pr = ET.Element(_xml_tag(SSML_NS, "calcPr"), attrib={"fullCalcOnLoad": "1"})
    _insert_before(wb, calc_pr, _WORKBOOK_AFTER_CALC_PR)


def _link_python_scripts(
    wb: ET.Element,
    wb_ns: dict[str, str],
    rels_xml: bytes,
) -> tuple[bytes, bytes]:
    """Set fullCalcOnLoad, drop the calcChain relationship and make sure the pythonScripts relationship exists; return (workbook.xml, workbook.xml.rels) bytes."""
    _ensure_workbook_full_calc_on_load(wb)

    rels, rels_ns = parse_and_extract_namespaces(rels_xml)

    for rel in list(rels):
        if local_name(rel.tag) != "Relationship":
            continue
        rel_type = rel.attrib.get("Type") or ""
        if rel_type.endswith(CALC_CHAIN_REL_TYPE_SUFFIX):
            rels.remove(rel)

    has_py_rel = any(local_name(r.tag) == "Relationship" and _is_python_script_rel(r) for r in rels)
    if not has_py_rel:
        next_rid = f"rId{_next_rid_num(rels)}"
        ET.SubElement(
            rels,
            _xml_tag(PACKAGE_REL_NS, "Relationship"),
            attrib={
                "Id": next_rid,
                "Type": PYTHON_SCRIPT_REL_TYPE,
                "Target": "pythonScripts.xml",
            },
        )

    wb_bytes = serialize_xml_preserving_namespaces(wb, wb_ns)
    rels_bytes = serialize_xml_preserving_namespaces(rels, rels_ns)
    return wb_bytes, rels_bytes


def _require_workbook_sheets(zin: zipfile.ZipFile) -> list[SheetInfo]:
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names:
        raise ValueError("package missing required part: xl/workbook.xml")
    if "xl/_rels/workbook.xml.rels" not in names:
        raise ValueError("package missing required part: xl/_rels/workbook.xml.rels")
    return workbook_sheets(zin)


_PY_NS = "http://schemas.microsoft.com/office/spreadsheetml/2022/pythonscript"


def python_scripts_xml(scripts: Sequence[str]) -> bytes:
    """Serialize ordered script bank to ``xl/pythonScripts.xml`` bytes (UTF-8)."""
    # Built by hand: ElementTree does not escape \r in text, and an XML parser
    # normalizes a raw \r to \n; &#13; keeps CRLF in the script
    # (test_python_scripts_xml_cr_roundtrip_and_invalid_xml_char).
    chunks = ['<?xml version="1.0" encoding="UTF-8"?>\n', f'<pythonScripts xmlns="{_PY_NS}">\n']
    for raw in scripts:
        if _INVALID_XML_CHARS_RE.search(raw):
            raise ValueError(f"script contains invalid XML 1.0 character: {raw!r}")
        escaped = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\r", "&#13;")
        chunks.append(f"  <pythonScript><code>{escaped}</code></pythonScript>\n")
    chunks.append("</pythonScripts>\n")
    return "".join(chunks).encode("utf-8")


def _unwritten_xlws_cells(
    zin: zipfile.ZipFile,
    sheets: Sequence[SheetInfo],
    write_set: set[tuple[str, str]],
) -> list[str]:
    """Return ``Sheet!A1`` strings for ``_xlws.PY`` cells in *zin* absent from *write_set*."""
    unwritten_cells: list[str] = []
    for sh in sheets:
        if not sh.part_name:
            continue
        try:
            ws_bytes = zin.read(sh.part_name)
        except KeyError:
            continue
        if b"_xlws.PY" not in ws_bytes and b"_xlws.py" not in ws_bytes:
            continue
        ws_root = ET.fromstring(ws_bytes)
        shared_masters = shared_formula_map(ws_root)
        for a1, f_el, body in iter_formula_cells(ws_root):
            if (f_el.attrib.get("t") or "") == "shared" and not body:
                si = f_el.attrib.get("si") or ""
                if si in shared_masters:
                    # This scan only decides whether the cell is PY, so no shift is needed.
                    body = shared_masters[si][0]
            if is_xlws_py(body):
                coord = canonical(a1)
                if (sh.title.lower(), coord) not in write_set:
                    unwritten_cells.append(f"{sh.title}!{a1}")
    return unwritten_cells


def _excel_cell_formula(cell: ConvertedCell) -> tuple[str, str]:
    return xlws_py_formula(cell.script_index, cell.return_type, deps_for_xlws_export(cell)), cell.array_ref


def _dag_cell_formula(cell: ConvertedCell) -> tuple[str, str]:
    # OOXML =PY uses comma, not Calc's semicolon.
    formula = PyFormula.compose(cell.converted_code, cell.data_args, separator=",")
    if _INVALID_XML_CHARS_RE.search(formula):
        raise ValueError(f"illegal XML character in formula: {formula!r}")
    # No array ref because Calc's =PY spills at run time.
    return formula, ""


def _patch_cells(
    zin: zipfile.ZipFile,
    by_part: dict[str, list[ConvertedCell]],
    formula_for: Callable[[ConvertedCell], tuple[str, str]],
    errors: list[str],
    *,
    unshare_raises: bool,
) -> dict[str, tuple[ET.Element, dict[str, str]]]:
    """Patch worksheet XML roots for all converted cells, returning ``part -> (root, ns_map)``."""
    patched: dict[str, tuple[ET.Element, dict[str, str]]] = {}
    for part, cells in by_part.items():
        cells.sort(key=lambda c: row_col_1based(c.cell))
        try:
            root, ns_map = parse_and_extract_namespaces(zin.read(part))
        except KeyError:
            errors.append(f"missing worksheet part {part!r}")
            continue

        ws_index = _WorksheetCellIndex(root)
        sheet_title = cells[0].sheet
        sheet_write_set = {canonical(c.cell) for c in cells}

        try:
            _unshare_groups_touching(root, sheet_title, sheet_write_set)
        except Exception as exc:
            # The Excel writer raises here so its caller reports the bare ValueError text.
            # The DAG writer collects the message with the sheet title instead.
            if unshare_raises:
                raise
            errors.append(f"{sheet_title}: {exc}")

        for cell in cells:
            try:
                if cell.array_ref:
                    _clear_spill_xml(cell.cell, cell.array_ref, index=ws_index)
                formula, array_ref = formula_for(cell)
                _set_cell_xlws_formula(cell.cell, formula, array_ref=array_ref, index=ws_index)
            except Exception as exc:
                errors.append(f"{cell.sheet}!{cell.cell}: {exc}")

        patched[part] = (root, ns_map)
    return patched


def _write_package(
    source_xlsx: Path,
    out_path: Path,
    *,
    parts: dict[str, bytes],
    patched: dict[str, tuple[ET.Element, dict[str, str]]],
    drop: Callable[[str], bool],
    content_types: Callable[[bytes], bytes],
    strip_python_rels: bool,
) -> None:
    """Rewrite *source_xlsx* to *out_path*, applying drops, replacements, lazy XML serialization, and appended parts."""
    def _transform(zin: zipfile.ZipFile, zout: zipfile.ZipFile) -> None:
        # Callers must never list a dropped name in `parts`. Because nothing in `parts`
        # is dropped, tracking written names is equivalent to checking whether the source
        # contained the part (for example xl/pythonScripts.xml),
        # and any part in `parts` absent from the source is appended after the copied entries.
        written: set[str] = set()
        for info in zin.infolist():
            name = info.filename
            if drop(name):
                continue
            if name == "[Content_Types].xml":
                zout.writestr(info, content_types(zin.read(name)))
                written.add(name)
                continue
            if name in parts:
                zout.writestr(info, parts[name])
                written.add(name)
                continue
            if name in patched:
                data = serialize_xml_preserving_namespaces(*patched[name])
                zout.writestr(info, data)
                written.add(name)
                continue
            data = zin.read(name)
            if strip_python_rels and name.endswith(".rels"):
                data = _strip_rels_python(data)
            zout.writestr(info, data)
            written.add(name)

        for part_name, part_data in parts.items():
            if part_name not in written and not drop(part_name):
                zout.writestr(part_name, part_data)

    rewrite_zip(source_xlsx, out_path, _transform)


def write_excel_python_xlsx(source_xlsx: str | Path, report: ConversionReport, out_path: str | Path) -> None:
    """Write native Excel Python-in-Excel package (stdlib ZipFile only).

    - Banks ``converted_code`` into ``xl/pythonScripts.xml`` (``xl(%Pn%)`` bodies)
    - Sets each cell to ``_xlfn._xlws.PY(scriptIndex, returnType, deps…)``
    - Patches ``[Content_Types].xml``
    """
    source_xlsx = Path(source_xlsx)
    out_path = Path(out_path)
    if report.direction != "excel":
        raise ValueError("write_excel_python_xlsx requires report.direction == 'excel'")
    scripts = assign_script_bank(report.cells)
    if not scripts or not any(c.converted and c.script_index >= 0 for c in report.cells):
        raise ValueError("write_excel_python_xlsx: no converted Excel PY cells to write")

    errors: list[str] = []

    with xml_namespace_lock(), zipfile.ZipFile(source_xlsx, "r") as zin:
        sheets = _require_workbook_sheets(zin)
        find_sheet = _sheet_lookup(sheets)

        by_part: dict[str, list[ConvertedCell]] = {}
        seen_part_cells: set[tuple[str, str]] = set()
        for cell in report.cells:
            if not cell.converted or cell.script_index < 0:
                continue
            sh_info = find_sheet(cell.sheet)
            if sh_info is None:
                errors.append(f"unmapped sheet {cell.sheet!r}")
                continue
            part = sh_info.part_name
            norm_a1 = canonical(cell.cell)
            if (part, norm_a1) in seen_part_cells:
                raise ValueError(f"duplicate cell {norm_a1} for part {part!r} ({cell.sheet!r})")
            seen_part_cells.add((part, norm_a1))
            by_part.setdefault(part, []).append(cell)

        # 1. Scan worksheet formulas for _xlws.PY not in report's write set
        report_write_set: set[tuple[str, str]] = {
            (c.sheet.lower(), canonical(c.cell))
            for c in report.cells
            if c.converted and c.script_index >= 0
        }
        unwritten_cells = _unwritten_xlws_cells(zin, sheets, report_write_set)
        if unwritten_cells:
            raise ValueError(
                "Found _xlws.PY cells not in conversion report write set:\n"
                + "\n".join(sorted(unwritten_cells))
            )

        wb_root, wb_ns = parse_and_extract_namespaces(zin.read("xl/workbook.xml"))

        # 2. Pre-parse and patch worksheet roots
        patched = _patch_cells(zin, by_part, _excel_cell_formula, errors, unshare_raises=True)

        if errors:
            raise ValueError("write_excel_python_xlsx failed:\n" + "\n".join(errors))

        scripts_bytes = python_scripts_xml(scripts)
        rels_xml = zin.read("xl/_rels/workbook.xml.rels")
        wb_xml, rels_xml = _link_python_scripts(wb_root, wb_ns, rels_xml)

    _write_package(
        source_xlsx,
        out_path,
        parts={
            "xl/pythonScripts.xml": scripts_bytes,
            "xl/workbook.xml": wb_xml,
            "xl/_rels/workbook.xml.rels": rels_xml,
        },
        patched=patched,
        drop=lambda name: name == "xl/calcChain.xml",
        content_types=lambda data: _patch_content_types(data, ensure_python_scripts=True),
        strip_python_rels=False,
    )


def write_dag_formulas_xlsx(
    source_xlsx: str | Path,
    report: ConversionReport,
    out_path: str | Path,
) -> None:
    """Copy *source_xlsx* and replace successfully converted PY cells with DAG formulas.

    - Writes each script inline as ``=PY("…", ranges)``; code over 1,022 UTF-16 units becomes joined literals (``PyFormula.compose``).
    - OOXML formulas use **comma** separators (not Calc ``;``).
    - Clears the source array/spill ``ref`` range (except the anchor) so old
      cached results do not block the new spill.
    - Fails closed on unmapped sheet titles (no silent first-sheet fallback).
    - Strips ``xl/pythonScripts.xml`` and related package parts.
    """
    source_xlsx = Path(source_xlsx)
    out_path = Path(out_path)
    if report.direction != "dag":
        raise ValueError("write_dag_formulas_xlsx requires report.direction == 'dag'")

    errors: list[str] = []

    with xml_namespace_lock(), zipfile.ZipFile(source_xlsx, "r") as zin:
        sheets = _require_workbook_sheets(zin)
        find_sheet = _sheet_lookup(sheets)

        by_part: dict[str, list[ConvertedCell]] = {}
        for cell in report.cells:
            if not cell.converted or not cell.converted_code:
                continue
            sh_info = find_sheet(cell.sheet)
            if sh_info is None:
                errors.append(f"unmapped sheet {cell.sheet!r} for cell {cell.cell}")
                continue
            by_part.setdefault(sh_info.part_name, []).append(cell)

        wb_root, wb_ns = parse_and_extract_namespaces(zin.read("xl/workbook.xml"))
        patched = _patch_cells(zin, by_part, _dag_cell_formula, errors, unshare_raises=False)
        _ensure_workbook_full_calc_on_load(wb_root)
        if errors:
            raise ValueError("write_dag_formulas_xlsx failed:\n" + "\n".join(errors))
        wb_bytes = serialize_xml_preserving_namespaces(wb_root, wb_ns)

    drop_exact = {"xl/calcChain.xml", "xl/pythonScripts.xml"}

    _write_package(
        source_xlsx,
        out_path,
        parts={"xl/workbook.xml": wb_bytes},
        patched=patched,
        drop=lambda name: name in drop_exact or name.startswith("xl/pythonScripts/"),
        content_types=lambda data: _patch_content_types(data, strip_python=True),
        strip_python_rels=True,
    )
