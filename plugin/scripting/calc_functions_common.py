# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Caps and file-type lists shared by the venv helper domains and the host tools that call them.

Stdlib only, so LibreOffice and the user venv can both import it.
"""
from __future__ import annotations

# --- Scripting Domain Constants ---

ANALYSIS_MAX_TABLE_ROWS = 50
# Cleaned sheets, pivots, decompositions and SQL results are the user's data, so they get a
# larger cap than summary tables (ANALYSIS_MAX_TABLE_ROWS). 200 rows still bounds what one
# result sends back to the sheet or the chat.
ANALYSIS_DATA_TABLE_ROWS = 200
ANALYSIS_MAX_COLS = 40

# Direct DuckDB binders (venv). Sibling .xlsx/.xls/.ods stay on the host LO import path.
FLAT_CSV_EXTS = (".csv", ".tsv")
FLAT_PARQUET_EXTS = (".parquet",)
FLAT_JSON_EXTS = (".json", ".jsonl", ".ndjson")
FLAT_FILE_EXTS = FLAT_CSV_EXTS + FLAT_PARQUET_EXTS + FLAT_JSON_EXTS


def unsupported_flat_type_message(filename: str, ext: str) -> str:
    shown = ext or "(no extension)"
    direct = ", ".join(FLAT_FILE_EXTS)
    return (
        f"Unsupported folder file type {shown} for {filename!r}. "
        f"Direct DuckDB reads: {direct}. "
        f"Spreadsheets (.xlsx, .xls, .ods) use the LibreOffice import path."
    )
