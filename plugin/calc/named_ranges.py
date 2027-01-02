# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Calc named range management tools (domain-first naming: named_range_*)."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Callable
from com.sun.star.sheet.Border import BOTTOM, LEFT, RIGHT, TOP
from com.sun.star.table.CellContentType import EMPTY

from plugin.calc.address_utils import (
    MAX_COL,
    MAX_ROW,
    format_address,
    format_range_address,
    is_cell_token,
    parse_address,
    quote_sheet_name,
    split_sheet_prefix,
)
from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcRangeBase
from plugin.calc.bridge import CalcBridge, NamedRangeHit, filter_agent_sheet_names, is_agent_visible_sheet
from plugin.calc.calc_utils import CELL_CONTENT_FLAGS, range_args
from plugin.calc.formula_dialect import FormulaDialects, make_cell_address, to_api
from plugin.calc.manipulator import (
    SheetRefs,
    check_editable,
    confirm_or_refuse_delete,
    refs_to_named_range,
)
from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback
from plugin.framework.errors import Diagnostic, ToolExecutionError, make_tool_ok, name_miss_details, uno_read
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

# NamedRangeFlag bitmask mappings (com.sun.star.sheet.NamedRangeFlag)
_FLAG_NAME_TO_BIT: dict[str, int] = {"filter_criteria": 1, "print_area": 2, "column_header": 4, "row_header": 8}
# Disjoint NamedRangeFlag bits. sum equals the OR-mask (15).
_FLAG_MASK = sum(_FLAG_NAME_TO_BIT.values())

# Gemini rejects oneOf; advertise the LLM-friendly form. _parse_flags still
# accepts a comma-string or integer bitmask if sent.
_FLAGS_SCHEMA: dict[str, Any] = {"description": ("Range type flags as an array of names: 'filter_criteria', 'print_area', 'column_header', 'row_header'."), "type": "array", "items": {"type": "string", "enum": list(_FLAG_NAME_TO_BIT.keys())}}


def _parse_flags(flags: list[str] | str | int | None) -> int:
    """Parse human-readable flags or integer bitmask into a NamedRangeFlag bitmask.

    Raises ValueError on unknown flag names, invalid types, or out-of-mask values.
    """
    if flags is None:
        return 0

    if isinstance(flags, int):
        mask = flags
    else:
        if isinstance(flags, str):
            tokens = flags.replace(",", " ").split()
        elif isinstance(flags, (list, tuple)):
            tokens = [str(raw) for raw in flags]
        else:
            raise ValueError(f"Invalid flags type: expected int, str, list, or tuple, got {type(flags).__name__}.")

        mask = 0
        for raw in tokens:
            item = raw.strip().lower()
            if not item:
                continue
            if item in _FLAG_NAME_TO_BIT:
                mask |= _FLAG_NAME_TO_BIT[item]
            elif item.isdigit():
                mask |= int(item)
            else:
                raise ValueError(f"Unknown flag '{item}'. Valid flags: {', '.join(_FLAG_NAME_TO_BIT)}.")

    if mask < 0 or mask & ~_FLAG_MASK:
        raise ValueError(f"Invalid flags mask {mask}: only bits 1, 2, 4, and 8 are allowed.")
    return mask


def _format_flags(flag_mask: int) -> list[str]:
    """Format an integer NamedRangeFlag bitmask into human-readable strings."""
    return [name for name, bit in _FLAG_NAME_TO_BIT.items() if flag_mask & bit]


# Messages from ScNamedRangesObj::addNewByName (sc/source/ui/unoobj/nameuno.cxx).
# addNewByName calls ScRangeData::IsNameValid (sc/source/core/tool/rangenam.cxx).
# setName does not validate like addNewByName; reject invalid names before rename.
_NAME_BAD_STRING = "Invalid name. It must start with a letter (excluding c, C, r, or R followed by a number) or underscore. Only letters, numbers, and underscores are permitted."
_NAME_CELL_REF = "Invalid name. Reference to a cell, or a range of cells not allowed."

# R1C1 forms that use only name characters (brackets are not Name chars).
# RC is the current cell. Bare R or C is not a reference.
_R1C1_CELL_NAME = re.compile(r"^(?:R[0-9]*C[0-9]*|R[0-9]+|C[0-9]+)$", re.IGNORECASE)

# Compiler syntax errors from include/formula/errorcodes.hxx. Runtime codes
# such as 502, 512, 516, 518, 522 and 533 depend on the data or on where the
# name is used (sc/source/core/tool/interpr1.cxx, interpr4.cxx, interpr5.cxx).
_SYNTAX_ERROR_CODES = frozenset({501, 507, 508, 509, 510, 511, 520, 539})


def _defined_name_char_ok(ch: str, *, start: bool) -> bool:
    """Match Calc's formula identifier rules for defined-name characters.

    ``ScCompiler`` gives ``?`` ``ScCharFlags::Name`` but not
    ``ScCharFlags::Ident`` (``sc/source/core/tool/compiler.cxx:141``), so Calc's
    formula parser rejects names containing ``?`` with ``Err:509`` even though
    ``ScRangeData::IsNameValid`` accepts them for Excel compatibility.
    Letters and ``_`` may start a name; subsequent characters may also be digits.
    """
    if start:
        return ch.isalpha() or ch == "_"
    return ch.isalnum() or ch == "_"


def _is_calc_cell_ref_name(name: str) -> bool:
    """True when *name* is an A1 or R1C1 address under IsNameValid's parse check."""
    if _R1C1_CELL_NAME.match(name):
        return True
    return is_cell_token(name)


def _defined_name_error(name: str) -> str | None:
    """Return Calc's invalid-name message, or None when IsNameValid would accept *name*."""
    if "." in name or not name or not _defined_name_char_ok(name[0], start=True) or any(not _defined_name_char_ok(ch, start=False) for ch in name[1:]):
        return _NAME_BAD_STRING
    if _is_calc_cell_ref_name(name):
        return _NAME_CELL_REF
    return None


def _resolve_container(doc: Any, scope: str | None) -> tuple[Any, str, Any | None]:
    """Resolve the NamedRanges container and effective scope name.

    Returns:
        (container, effective_scope_str, sheet_obj_or_None)

    Raises get_sheet's UnoObjectError for an unknown scope sheet.
    """
    clean = (scope or "").strip()
    if not clean or clean.lower() == "global":
        return doc.NamedRanges, "global", None

    sheet = CalcBridge(doc).get_sheet(clean)
    return sheet.NamedRanges, sheet.getName(), sheet


def _resolve_named_range_target(
    doc: Any,
    name: str,
    scope: str | None,
) -> NamedRangeHit:
    """Return the resolved named range or raise ToolExecutionError.

    An explicit scope (including ``global``) uses only that container.
    An omitted scope uses :func:`find_named_range`.
    """
    scope_text = "" if scope is None else str(scope).strip()
    if scope_text:
        container, effective_scope, sheet_obj = _resolve_container(doc, scope_text)
        if not container.hasByName(name):
            names = [str(n) for n in container.getElementNames()]
            raise ToolExecutionError(
                f"No named range found with name '{name}' in scope '{effective_scope}'.",
                code="NAMED_RANGE_NOT_FOUND",
                details=name_miss_details(name, names, "named_range_list"),
            )
        return NamedRangeHit(container, effective_scope, sheet_obj, container.getByName(name))

    found = CalcBridge(doc).find_named_range(name)
    if found is None:
        listed = [str(n) for n in doc.NamedRanges.getElementNames()]
        raise ToolExecutionError(
            f"No named range found with name '{name}'.",
            code="NAMED_RANGE_NOT_FOUND",
            details=name_miss_details(name, listed, "named_range_list"),
        )
    return found


def _parse_base_address(doc: Any, base_cell: str | None, sheet_obj: Any = None) -> Any:
    """Create a com.sun.star.table.CellAddress for the base reference.

    *sheet_obj* is the scope sheet. None means global, sheet 0. A prefix on
    *base_cell* overrides it. An unknown prefix raises get_sheet's
    UnoObjectError (sheet 0 would anchor a relative name on the wrong sheet),
    and a bad address raises parse_address's ValueError.
    """
    if sheet_obj is None:
        sheet_idx = 0
    else:
        sheet_idx = sheet_obj.getRangeAddress().Sheet

    col_idx = 0
    row_idx = 0
    if base_cell and base_cell.strip():
        text = base_cell.strip()
        bridge = CalcBridge(doc)
        prefix, address = bridge.split_prefix(text)
        if prefix:
            sheet_idx = bridge.get_sheet(prefix).getRangeAddress().Sheet
        col_idx, row_idx = parse_address(address)

    return make_cell_address(sheet_idx, col_idx, row_idx)


def _part_begins_like_sheet_name(part: str) -> bool:
    """True when an unread formula part looks like it was meant as a sheet prefix."""
    text = part.strip()
    if split_sheet_prefix(text)[0] is not None:
        return True
    body = text[1:] if text.startswith("$") else text
    if body.startswith("'"):
        return True
    # ``$bob`` is an absolute sheet marker plus a name. ``$a$3x`` is a broken cell.
    return bool(text.startswith("$") and body[:1].isalpha() and "$" not in body and not any(ch.isdigit() for ch in body))


def _unread_part_followed_by_bang(part: str, content: str) -> bool:
    """True when *part* is used as an Excel-style ``Sheet!`` prefix in *content*.

    The parser returns unread parts in lower case, so the search ignores case.
    """
    haystack = content.lower()
    needle = part.lower()
    start = 0
    while needle:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        end = idx + len(needle)
        if end < len(haystack) and haystack[end] == "!":
            return True
        start = idx + 1
    return False


def _quoted_sheet_spelling(content: str, sheets: list[str]) -> str | None:
    """Rewrite *content* so every sheet name that needs quotes is quoted.

    Longer names run first so ``Q1 Data 2`` is not rewritten as ``Q1 Data``.
    A sheet name is replaced only where a reference can start, so a missing
    sheet such as ``Q9 Data 2`` is not rewritten as a join of a cell and
    ``Data 2``, and a sheet name inside a string literal is left alone.
    """
    rewritten = content
    for sheet in sorted(sheets, key=len, reverse=True):
        quoted = quote_sheet_name(sheet)
        if quoted == sheet:
            continue
        def _quote_match(match: re.Match[str], quoted: str = quoted) -> str:
            return match.group(1) + quoted

        rewritten = re.sub(
            r"(^|[$=(;,:+\-*/^&<>~{|]\s*)" + re.escape(sheet) + r"(?=[.!])",
            _quote_match,
            rewritten,
        )
    if rewritten == content:
        return None
    return rewritten


def _unreadable_content_error(doc: Any, content: str, parts: list[str], pos: Any) -> tuple[str, dict[str, Any]]:
    """INVALID_PARAM text for unread named-range content, plus sheet-list details."""
    named = ", ".join('"%s"' % part for part in parts)
    message = _("Could not read %s in the named range content.") % named
    details: dict[str, Any] = {}
    if any(_part_begins_like_sheet_name(part) or _unread_part_followed_by_bang(part, content) for part in parts):
        available = filter_agent_sheet_names(doc.getSheets().getElementNames())
        message += " " + _("Available: %s.") % ", ".join(available)
        spelling = _quoted_sheet_spelling(content, available)
        if spelling is not None:
            api_spelling = to_api(doc, spelling, pos)
            if not FormulaDialects(doc).unreadable_parts(api_spelling, pos):
                message += " " + _("Use %s.") % spelling
        details["available"] = available
    return message, details


def _formula_syntax_warning(doc: Any, nr: Any, name: str, sheet_obj: Any) -> Diagnostic | None:
    """Warn when a formula name fails to compile as a syntax error.

    A plain range has referred cells and is skipped: reading a multi-cell
    range as one cell yields ``#VALUE!``, which is not a syntax error.
    The check is also skipped when Record Changes is on (the scratch write
    would be saved as a tracked change), the sheet is protected
    (``ScDocFunc::DeleteContents`` honours protection,
    ``sc/source/ui/docshell/docfunc.cxx``), the last cell is not empty, or a
    sheet-local name would shadow a global one. The scratch formula compiles
    the name without calculating it, so a missing function argument (found
    only while calculating) is not warned. ``#DIV/0!`` and other ``#``
    errors are ordinary results. ``ScGlobal::GetErrorString``
    (``sc/source/core/data/global.cxx``) prints a localized ``Err:`` prefix,
    so the decision uses ``getError()`` and ``_SYNTAX_ERROR_CODES``.
    """
    if uno_read(nr.getReferredCells, None) is not None:
        return None
    if doc.RecordChanges:
        return None
    pos = nr.getReferencePosition()
    sheet = sheet_obj if sheet_obj is not None else doc.getSheets().getByIndex(int(pos.Sheet))
    if sheet.isProtected():
        return None
    if sheet_obj is None and sheet.NamedRanges.hasByName(name):
        return None
    # The last cell is almost never an input of the name. Writing the name into
    # the base cell makes a formula that reads that cell circular (Err:522).
    cell = sheet.getCellByPosition(MAX_COL, MAX_ROW)
    if cell.getType() != EMPTY:
        return None
    try:
        # One UndoLock does not hold across two cell writes: the manager is
        # unlocked after the first setFormula (plugin/calc/sheets.py move_to).
        # IF(TRUE();0;Name) still compiles Name, so a syntax error shows, but
        # Calc never calculates that branch, so PROMPT, PY, and other side
        # effects do not run.
        with UndoLock(doc):
            cell.setFormula("=IF(TRUE();0;" + name + ")")
        err = int(cell.getError())
        shown = str(cell.getString())
    finally:
        with UndoLock(doc):
            cell.clearContents(CELL_CONTENT_FLAGS)
    if err in _SYNTAX_ERROR_CODES:
        return Diagnostic(
            code="NAMED_RANGE_SYNTAX",
            message=_("Named range '%s' has a syntax error (%s). Formulas that use it will show that error.") % (name, shown),
        )
    return None


def _extract_range_info(nr: Any, scope: str, doc: Any) -> dict[str, Any]:
    """Extract structured metadata dictionary from an XNamedRange object."""
    type_code = int(nr.getType())
    pos = nr.getReferencePosition()
    info: dict[str, Any] = {
        "name": nr.getName(),
        "scope": scope,
        "content": nr.getContent(),
        "type_code": type_code,
        "flags": _format_flags(type_code),
        "base_position": {
            "sheet_index": pos.Sheet,
            "column": pos.Column,
            "row": pos.Row,
            "address": format_address(pos.Column, pos.Row),
        },
    }

    # getReferredCells is null for a formula name.
    cells = uno_read(nr.getReferredCells, None)
    if cells is not None:
        addr = cells.getRangeAddress()
        range_str = format_range_address(addr, collapse_single=True)
        info["referred_range"] = {
            "sheet": doc.getSheets().getByIndex(addr.Sheet).getName(),
            "address": range_str,
            "start_column": addr.StartColumn,
            "start_row": addr.StartRow,
            "end_column": addr.EndColumn,
            "end_row": addr.EndRow,
            "rows": addr.EndRow - addr.StartRow + 1,
            "columns": addr.EndColumn - addr.StartColumn + 1,
        }
    return info


class NamedRangeList(ToolCalcRangeBase):
    """List all named ranges in the workbook or for a specific sheet scope."""

    name: str | None = "named_range_list"
    description: str = "Lists named ranges and their formulas/reference targets. Supports filtering by scope ('global', 'all', or a specific sheet name)."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"scope": {"type": "string", "default": "global", "description": "Scope to list: 'global', 'all' (global + visible sheets; skips _-prefixed generated sheets), or a specific sheet name."}}}
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        scope_clean = kwargs["scope"].strip()

        doc = ctx.doc
        result: list[dict[str, Any]] = []
        entries: list[tuple[Any, str]] = []

        if scope_clean.lower() == "all":
            entries.append((doc.NamedRanges, "global"))
            sheets = doc.getSheets()
            for idx in range(sheets.getCount()):
                sheet = sheets.getByIndex(idx)
                s_name = sheet.getName()
                if not is_agent_visible_sheet(s_name):
                    continue
                entries.append((sheet.NamedRanges, s_name))
        else:
            container, effective_scope, _sheet = _resolve_container(doc, scope_clean)
            entries.append((container, effective_scope))

        for container, effective_scope in entries:
            for name in container.getElementNames():
                nr = container.getByName(name)
                result.append(_extract_range_info(nr, effective_scope, doc))

        log.info("Named ranges listed (scope=%s): count=%d", scope_clean, len(result))
        return make_tool_ok(result=result)


class NamedRangeGetInfo(ToolCalcRangeBase):
    """Get detailed metadata for a specific named range."""

    name: str | None = "named_range_get_info"
    description: str = "Retrieves detailed metadata, reference coordinates, flags, and base address for a specific named range."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "The name of the defined range to inspect."}, "scope": {"type": "string", "description": "Omit to prefer the active sheet's local name over a same-spelled global name, then the workbook, then other visible sheets. 'global' or a sheet name forces that container, including a _-prefixed sheet."}},
        "required": ["name"],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        doc = ctx.doc
        _container, effective_scope, _sheet, nr = _resolve_named_range_target(doc, name, kwargs.get("scope"))
        return make_tool_ok(result=_extract_range_info(nr, effective_scope, doc))


class NamedRangeAdd(ToolCalcRangeBase):
    """Add a new named range to the workbook or specific sheet."""

    name: str | None = "named_range_add"
    description: str = "Defines a new named range or formula expression in the workbook (global) or specific sheet. Can specify base reference cell and type flags (e.g. 'print_area', 'filter_criteria')."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the range (e.g. 'TaxRate', 'Q1Sales'). Must start with a letter/underscore with no spaces."},
            "content": {"type": "string", "description": "The formula or cell range address it points to (e.g. '$Sheet1.$A$1:$B$5', '0.0825', 'SUM(A1:A10)')."},
            "scope": {"type": "string", "default": "global", "description": "Scope of the name: 'global' or a specific sheet name (e.g. 'Sheet1')."},
            "base_cell": {"type": "string", "default": "A1", "description": "Base cell reference for relative addresses (e.g. 'A1' or 'Sheet1.A1'). Without a sheet prefix it is on the scope sheet (the first sheet for global scope). An unknown sheet name is an error."},
            "flags": _FLAGS_SCHEMA,
        },
        "required": ["name", "content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        content = kwargs["content"].strip()
        scope = kwargs["scope"]
        base_cell = kwargs["base_cell"]
        flags_arg = kwargs.get("flags")

        invalid = _defined_name_error(name)
        if invalid:
            return self._tool_error(invalid, code="INVALID_NAME")
        try:
            type_mask = _parse_flags(flags_arg)
        except ValueError as e:
            return self._tool_error(str(e), code="INVALID_FLAGS")

        doc = ctx.doc
        container, effective_scope, sheet_obj = _resolve_container(doc, scope)
        if container.hasByName(name):
            return self._tool_error(f"A named range with the name '{name}' already exists in scope '{effective_scope}'.", code="NAMED_RANGE_EXISTS")

        try:
            pos = _parse_base_address(doc, base_cell, sheet_obj)
        except ValueError as ve:
            return self._tool_error(f"Invalid base_cell address '{base_cell}': {ve}", code="INVALID_BASE_CELL")

        content = to_api(doc, content, pos)
        unread = FormulaDialects(doc).unreadable_parts(content, pos)
        if unread:
            message, details = _unreadable_content_error(doc, content, unread, pos)
            return self._tool_error(message, code="INVALID_PARAM", **details)
        container.addNewByName(name, content, pos, type_mask)
        warning = _formula_syntax_warning(doc, container.getByName(name), name, sheet_obj)
        log.info("Named range added: [%s] %s -> %s (flags=%d)", effective_scope, name, content, type_mask)
        return make_tool_ok(
            message=f"Named range '{name}' added successfully in scope '{effective_scope}' pointing to '{content}'.",
            warnings=() if warning is None else (warning,),
        )


class NamedRangeEdit(ToolCalcRangeBase):
    """Edit an existing named range: rename, change content, change base position, or change flags."""

    name: str | None = "named_range_edit"
    description: str = "Modifies an existing named range: rename, update formula/range content, change base reference position, or update flags."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Current name of the range to edit."},
            "new_name": {"type": "string", "description": "New name if renaming. Must start with a letter or underscore; only letters, digits, and underscore; not a cell address (A1, R1C1) and not a name containing '.' or spaces."},
            "content": {"type": "string", "description": "New formula or range address content."},
            "scope": {"type": "string", "description": "Omit to resolve like named_range_get_info (active sheet shadows a same-spelled global name). 'global' or a sheet name forces that container."},
            "base_cell": {"type": "string", "description": "New base cell reference for relative coordinates (e.g. 'A1' or 'Sheet1.A1'). An unknown sheet name is an error."},
            "flags": _FLAGS_SCHEMA,
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        new_name = kwargs.get("new_name")
        content = kwargs.get("content")
        scope = kwargs.get("scope")
        base_cell = kwargs.get("base_cell")
        flags_arg = kwargs.get("flags")

        doc = ctx.doc
        container, effective_scope, sheet_obj, nr = _resolve_named_range_target(doc, name, scope)

        old_name = nr.getName()
        new_clean = new_name.strip() if new_name is not None else ""
        # ScNamedRangesObj::getByName constructs the object with the caller's spelling
        # (sc/source/ui/unoobj/nameuno.cxx), so confirm new_clean matches a stored name
        # from getElementNames before treating the rename as a no-op.
        if new_clean == old_name and new_clean in container.getElementNames():
            new_clean = ""
        # Calc looks names up without case using the active locale (ScNamedRangesObj::hasByName,
        # sc/source/ui/unoobj/nameuno.cxx), so compare TokenIndex instead of Python case folding:
        # the new spelling is a case-only rename only when it resolves to this same entry.
        case_only_rename = (
            bool(new_clean)
            and container.hasByName(new_clean)
            and container.getByName(new_clean).getPropertyValue("TokenIndex") == nr.getPropertyValue("TokenIndex")
        )
        if new_clean:
            # setName does not run IsNameValid, so reject A1, Sales.2026,
            # 1abc, and names with spaces before opening the undo bracket.
            # Rename first so that, when no undo group could be opened (undo
            # manager locked or missing), a failed rename has not yet changed
            # content, type, or position; when a group is open, UndoStepOrRollback
            # undoes everything on failure.
            invalid = _defined_name_error(new_clean)
            if invalid:
                return self._tool_error(invalid, code="INVALID_NAME")
            if not case_only_rename and container.hasByName(new_clean):
                return self._tool_error(f"Cannot rename to '{new_clean}': a named range with that name already exists in scope '{effective_scope}'.", code="NAMED_RANGE_EXISTS")

        try:
            type_mask = _parse_flags(flags_arg) if flags_arg is not None else None
        except ValueError as e:
            return self._tool_error(str(e), code="INVALID_FLAGS")

        pos = None
        if base_cell is not None:
            try:
                pos = _parse_base_address(doc, base_cell, sheet_obj)
            except ValueError as ve:
                return self._tool_error(f"Invalid base_cell address '{base_cell}': {ve}", code="INVALID_BASE_CELL")

        pending: list[tuple[Callable[[Any], Any], Any]] = []
        api_content = None
        if content is not None:
            ref_pos = pos if pos is not None else nr.getReferencePosition()
            api_content = to_api(doc, content.strip(), ref_pos)
            unread = FormulaDialects(doc).unreadable_parts(api_content, ref_pos)
            if unread:
                message, details = _unreadable_content_error(doc, api_content, unread, ref_pos)
                return self._tool_error(message, code="INVALID_PARAM", **details)
            pending.append((nr.setContent, api_content))
        if type_mask is not None:
            pending.append((nr.setType, type_mask))
        if pos is not None:
            pending.append((nr.setReferencePosition, pos))

        # ScNamedRangeObj::setName and Modify_Impl (sc/source/ui/unoobj/nameuno.cxx) preserve the
        # ScRangeData TokenIndex (so other named ranges, conditional formats, and data validations
        # keep resolving by index), but SetNewRangeNames recompiles formula cells via
        # PreprocessRangeNameUpdate + CompileHybridFormula, which turns uses of the old name into
        # #NAME?. Snapshotting each using cell's or array's FormulaToken sequence before setName
        # and writing it back inside the same undo group keeps the TokenIndex bound to the renamed
        # range. Array formulas print the saved tokens after setName and write via setArrayFormula
        # rather than setArrayTokens because ScCellRangeObj::setArrayTokens
        # (sc/source/ui/unoobj/cellsuno.cxx:4867) passes an empty formula string to
        # ScDocFunc::EnterMatrix (sc/source/ui/docshell/docfunc.cxx:4497), leaving
        # ScUndoEnterMatrix::Redo (sc/source/ui/undo/undoblk.cxx:2040-2042) empty on LO 26.2.
        scalar_writes: list[tuple[Any, Any]] = []
        array_writes: list[tuple[Any, Any, Any]] = []
        if new_clean:
            # Refuse any same-spelled name in the other scope without checking uses:
            # a conditional format, a data validation, or a named range whose base
            # cell is on another sheet would switch to the same-spelled name when
            # the file is reloaded or a name is edited. A case-only rename is
            # exempt because the names already match, so it adds no new shadow.
            if not case_only_rename:
                if sheet_obj is None:
                    sheets = doc.getSheets()
                    for idx in range(sheets.getCount()):
                        sh = sheets.getByIndex(idx)
                        if sh.NamedRanges.hasByName(new_clean):
                            return self._tool_error(
                                f"Cannot rename '{old_name}' to '{new_clean}': sheet '{sh.getName()}' already has a local named range '{new_clean}', which would shadow it.",
                                code="INVALID_PARAM",
                            )
                elif doc.NamedRanges.hasByName(new_clean):
                    return self._tool_error(
                        f"Cannot rename '{old_name}' to '{new_clean}': a global named range '{new_clean}' exists, which the renamed local name would shadow.",
                        code="INVALID_PARAM",
                    )
            target_sheet_idx = int(sheet_obj.getRangeAddress().Sheet) if sheet_obj is not None else None
            used_cells, _used_names = refs_to_named_range(doc, nr, target_sheet_idx, effective_scope)
            if used_cells:
                sheets = doc.getSheets()
                seen_arrays: set[tuple[str, int, int, int, int]] = set()
                for s_name, col, row in used_cells:
                    sh = sheets.getByName(s_name)
                    cell = sh.getCellByPosition(col, row)
                    if cell.getArrayFormula():
                        cursor = sh.createCursorByRange(cell)
                        cursor.collapseToCurrentArray()
                        ra = cursor.getRangeAddress()
                        box = (s_name, int(ra.StartColumn), int(ra.StartRow), int(ra.EndColumn), int(ra.EndRow))
                        if box in seen_arrays:
                            continue
                        seen_arrays.add(box)
                        arr_rng = sh.getCellRangeByPosition(*box[1:])
                        check_editable(doc, cell_range=arr_rng)
                        origin = make_cell_address(int(ra.Sheet), int(ra.StartColumn), int(ra.StartRow))
                        array_writes.append((arr_rng, origin, arr_rng.getArrayTokens()))
                    else:
                        check_editable(doc, cell_range=cell)
                        scalar_writes.append((cell, cell.getTokens()))

        with UndoStepOrRollback(doc, _("WriterAgent: Edit named range")):
            if new_clean:
                nr.setName(new_clean)
            for setter, new in pending:
                setter(new)
            for cell, tokens in scalar_writes:
                cell.setTokens(tokens)
            if array_writes:
                dialects = FormulaDialects(doc)
                for arr_rng, origin, tokens in array_writes:
                    arr_rng.setArrayFormula("=" + dialects.print_api(tokens, origin))

        warning = None
        if api_content is not None:
            warning = _formula_syntax_warning(doc, nr, str(nr.getName()), sheet_obj)
        log.info("Named range edited: [%s] %s (new_name=%s)", effective_scope, name, new_name)
        return make_tool_ok(
            message=f"Named range '{new_clean or old_name}' updated successfully in scope '{effective_scope}'.",
            warnings=() if warning is None else (warning,),
        )


class NamedRangeDelete(ToolCalcRangeBase):
    """Delete an existing named range from the workbook or specific sheet."""

    name: str | None = "named_range_delete"
    description: str = (
        "Deletes an existing named range from global or sheet-specific scope. "
        "Refused (nothing deleted) when formulas or named ranges would turn into #NAME? unless confirm=true."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the range to delete."},
            "scope": {
                "type": "string",
                "description": "Omit to resolve like named_range_get_info (active sheet shadows a same-spelled global name). 'global' or a sheet name forces that container.",
            },
            "confirm": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Set true to delete even when formulas or named ranges would turn into #NAME?. "
                    "When false, such a delete is refused and nothing changes."
                ),
            },
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        scope = kwargs.get("scope")
        confirm = kwargs.get("confirm", False) is True

        doc = ctx.doc
        container, effective_scope, sheet_obj, nr = _resolve_named_range_target(doc, name, scope)
        nr_name = str(nr.getName())
        target_sheet_idx = int(sheet_obj.getRangeAddress().Sheet) if sheet_obj is not None else None
        broken, broken_names = refs_to_named_range(doc, nr, target_sheet_idx, effective_scope)
        # Deleting a sheet-local name that shadows a global one silently rebinds formulas
        # to the global name instead of turning them into #NAME?.
        shadows_global = sheet_obj is not None and bool(doc.NamedRanges.hasByName(nr_name))

        def _mutate() -> dict[str, Any]:
            container.removeByName(nr_name)
            log.info("Named range deleted: [%s] %s", effective_scope, name)
            return {"message": f"Named range '{name}' deleted successfully from scope '{effective_scope}'."}

        def _would_break(what: str) -> str:
            if shadows_global:
                return (
                    f"Deleting sheet-local named range '{nr_name}' would rebind {what} "
                    f"to the global name '{nr_name}' or turn them into #NAME?."
                )
            return f"Deleting named range '{nr_name}' would turn {what} into #NAME?."

        def _now_broken(what: str) -> str:
            if shadows_global:
                return f"{what} now refer to the global name '{nr_name}' or show #NAME?. One Ctrl+Z undoes the deletion."
            return f"{what} now show #NAME?. One Ctrl+Z undoes the deletion."

        result = confirm_or_refuse_delete(
            tool_name="named_range_delete",
            confirm=confirm,
            mutate=_mutate,
            refs=SheetRefs(broken, broken_names),
            would_break_msg=_would_break,
            now_broken_msg=_now_broken,
            extra_details={"name": nr_name, "scope": effective_scope},
        )
        return make_tool_ok(**result)


class NamedRangeCreateFromTitles(ToolCalcRangeBase):
    """Batch-create named ranges from header row/column titles."""

    name: str | None = "named_range_create_from_titles"
    description: str = "Automatically creates multiple named ranges based on the content of title cells (headers) in a table range. Border specifies where headers are located ('top', 'bottom', 'left', 'right')."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {"type": "array", "items": {"type": "string"}, "description": f"The table cell range or named range containing both headers and data (A1:D20 or Table). {CALC_SHEET_PREFIX_NOTE}"},
            "border": {"type": "string", "default": "top", "description": "Which edge contains the title labels: 'top', 'bottom', 'left', or 'right'.", "enum": ["top", "bottom", "left", "right"]},
            "scope": {"type": "string", "default": "global", "description": "Container scope for creating the names: 'global' or specific sheet name."},
        },
        "required": ["range"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        range_str = range_args(kwargs.get("range"), exactly_one=True)[0]
        border = kwargs["border"]
        scope = kwargs["scope"]

        # prepare_tool_call checks the schema enum, which admits only these four lower-case values.
        border_map: dict[str, Any] = {"top": TOP, "bottom": BOTTOM, "left": LEFT, "right": RIGHT}

        cell_range = bridge.resolve_range_or_address(range_str)
        range_addr = cell_range.getRangeAddress()

        # ScDocFunc::CreateNames (sc/source/ui/docshell/docfunc.cxx:5411-5416) skips
        # creation when the range has only one row/column along the title axis, and
        # ScNamedRangesObj::addNewFromTitles discards the false return value.
        if border in ("top", "bottom") and int(range_addr.StartRow) == int(range_addr.EndRow):
            return self._tool_error(
                f"Range '{range_str}' needs at least 2 rows to create names from the '{border}' border.",
                code="INVALID_PARAM",
            )
        if border in ("left", "right") and int(range_addr.StartColumn) == int(range_addr.EndColumn):
            return self._tool_error(
                f"Range '{range_str}' needs at least 2 columns to create names from the '{border}' border.",
                code="INVALID_PARAM",
            )

        container, effective_scope, target_sheet = _resolve_container(ctx.doc, scope)
        # ScDocFunc::CreateNames (sc/source/ui/docshell/docfunc.cxx:5421-5477) reads
        # existing names from the source range's sheet and writes them to the target
        # sheet, which overwrites the target sheet's local names on a cross-sheet scope.
        if target_sheet is not None and int(target_sheet.getRangeAddress().Sheet) != int(range_addr.Sheet):
            source_sheet_name = ctx.doc.getSheets().getByIndex(int(range_addr.Sheet)).getName()
            return self._tool_error(
                f"Cannot create sheet-local names in scope '{effective_scope}' from range '{range_str}' on sheet '{source_sheet_name}'. "
                f"Use scope='global' or scope='{source_sheet_name}'.",
                code="INVALID_PARAM",
            )
        container.addNewFromTitles(range_addr, border_map[border])

        log.info("Named ranges created from titles: [%s] range=%s border=%s", effective_scope, range_str, border)
        return make_tool_ok(message=f"Named ranges created from titles along border '{border}' for range '{range_str}' in scope '{effective_scope}'.")
