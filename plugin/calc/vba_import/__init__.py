# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""VBA functions called from cells, turned into Python for ``=PY()``; import from the submodules.

1. ``parser`` reads one module's text into the ``nodes`` tree
2. ``scope`` says what stops a function from being converted
3. ``survey`` reads a workbook's modules and lists its functions with the cells that call them
4. ``translate`` writes the Python for a function
5. ``convert`` tries it in a hidden copy, compares the answers and changes the workbook
6. ``dialog`` is the menu item and its report

How it works: docs/calc/vba-functions-to-python.md.
"""
