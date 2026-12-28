# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO: opening a spreadsheet leaves a clean document unmodified."""

from __future__ import annotations

import os
import tempfile

import uno

from plugin.doc.udprops import get_document_property, remove_document_property
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.scripting.session_manager import PYTHON_WORKBOOK_SESSION_PROP, mint_document_key
from plugin.testing_runner import native_test
from tests.testing_utils import TestingFactory


def _new_calc(ctx):
    return get_desktop(ctx).loadComponentFromURL(
        "private:factory/scalc",
        "_blank",
        0,
        (create_property_value("Hidden", True),),
    )


@native_test
def test_new_spreadsheet_is_unmodified_after_create(ctx):
    """File > New > Spreadsheet must not ask to save an untouched workbook."""
    doc = _new_calc(ctx)
    try:
        # OnCreate mints WriterAgentPythonSessionId; that write must not dirty the file.
        assert get_document_property(doc, PYTHON_WORKBOOK_SESSION_PROP)
        assert doc.isModified() is False
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_saved_ods_with_py_cell_is_unmodified_after_open(ctx):
    """A saved .ods that still holds WriterAgentPythonSessionId stays clean on open."""
    doc = _new_calc(ctx)
    reloaded = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            url = uno.systemPathToFileUrl(os.path.join(tmp, "py-session.ods"))
            sheet = doc.getSheets().getByIndex(0)
            sheet.getCellByPosition(0, 0).setFormula('=PY("result = 1")')
            mint_document_key(doc)
            assert get_document_property(doc, PYTHON_WORKBOOK_SESSION_PROP)
            doc.storeToURL(url, ())
            TestingFactory.close_doc(doc)
            doc = None
            reloaded = get_desktop(ctx).loadComponentFromURL(
                url,
                "_blank",
                0,
                (create_property_value("Hidden", True),),
            )
            assert reloaded.isModified() is False
            assert not get_document_property(reloaded, PYTHON_WORKBOOK_SESSION_PROP)
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)


@native_test
def test_modified_spreadsheet_stays_modified_after_session_property_write(ctx):
    """Restoring isModified after minting a session id must not clear a real edit."""
    doc = _new_calc(ctx)
    try:
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(1)
        assert doc.isModified() is True
        remove_document_property(doc, PYTHON_WORKBOOK_SESSION_PROP)
        mint_document_key(doc)
        assert doc.isModified() is True
    finally:
        TestingFactory.close_doc(doc)
