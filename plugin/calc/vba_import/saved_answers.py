# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The answers that Excel saved in the cells of an .xlsm file, read from the file itself.

LibreOffice does not keep all of them when it opens the file: with macros off it drops those of
filled-down formulas and of cells that depend on an array formula or on TODAY().
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET  # nosemgrep: use-defused-xml  # local .xlsm ZIP parts
import zipfile

from plugin.calc.excel_py_convert.ooxml_util import cell_string_value, find_child, local_name, shared_strings, workbook_sheets

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

ERROR = object()  # any error: Excel shows #VALUE! for each one inside a VBA function, and =PY() the kind of it


def excel_answers(path: str, wanted: AbstractSet[tuple[str, str]]) -> dict[tuple[str, str], object]:
    """The answers for the *wanted* (sheet, address) pairs; empty when Excel did not write the file."""
    answers: dict[tuple[str, str], object] = {}
    sheets = {sheet for sheet, _address in wanted}
    with zipfile.ZipFile(path) as file:
        if "docProps/app.xml" not in file.namelist() or b"<Application>Microsoft Excel</Application>" not in file.read("docProps/app.xml"):
            return {}
        strings = shared_strings(file)
        for sheet in workbook_sheets(file):
            if sheet.title not in sheets:
                continue
            for _event, element in ET.iterparse(file.open(sheet.part_name)):
                tag, place = local_name(element.tag), (sheet.title, element.attrib.get("r", ""))
                if tag == "c" and place in wanted and find_child(element, "v") is not None:
                    text = cell_string_value(element, strings)
                    kind = element.attrib.get("t", "n")
                    if text == "#NAME?" and kind == "e":  # saved while macros were off
                        continue
                    if kind == "e":
                        answers[place] = ERROR
                    elif kind not in ("n", "b"):
                        answers[place] = text
                    elif text:
                        answers[place] = float(text)
                elif tag == "row":
                    element.clear()  # a big sheet does not fit in memory as elements
    return answers
