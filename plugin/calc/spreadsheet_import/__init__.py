# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc spreadsheet → Python import pipeline; import from the submodules.

Stage order (orchestrated by ``pipeline.run_sheet_conversion``):
1. ``ingest`` (snapshot into ``SheetModel``, ``graph`` circular groups)
2. ``emit.build_converted_output_model`` (``vectorize`` runs, ``translate``, ``input_names``, ``range_clip``, compose ``=PY()``, report)
3. target sheet (``PythonImport``, a copy of the source, or the source itself)
4. ``preserve.copy_sheet`` and ``apply_formulas_to_sheet``
5. ``verify`` after recalc (optional)

Supporting modules: ``models`` (shared dataclasses and ``ReportCode``), ``preprocess`` (formula normalization), and ``import_dialog`` (options UI).
"""
