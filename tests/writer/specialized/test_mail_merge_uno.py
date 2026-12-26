# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import tempfile

import uno

from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.mail_merge import InsertField, RegisterDataSource, RunMerge


def _build_calc_odb(desktop, db_ctx, tmp_dir: str) -> str:
    ods_path = os.path.join(tmp_dir, "people.ods")
    calc = desktop.loadComponentFromURL(
        "private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),)
    )
    try:
        sheet = calc.getSheets().getByIndex(0)
        for r_idx, row in enumerate((("First", "Town"), ("Alice", "Boston"), ("Bob", "Denver"))):
            for c_idx, val in enumerate(row):
                sheet.getCellByPosition(c_idx, r_idx).setString(val)
        calc.storeToURL(uno.systemPathToFileUrl(ods_path), ())
    finally:
        TestingFactory.close_doc(calc)

    odb_path = os.path.join(tmp_dir, "people.odb")
    ds = db_ctx.createInstance()
    ds.URL = "sdbc:calc:" + uno.systemPathToFileUrl(ods_path)
    ds.DatabaseDocument.storeAsURL(uno.systemPathToFileUrl(odb_path), ())
    TestingFactory.close_doc(ds.DatabaseDocument)
    return odb_path


@native_test
@with_native_doc("writer", reuse=False)
def test_mail_merge_insert_field_visible_docx_and_merge_uno(ctx, doc):
    """Inserted merge fields show <Column> before and after .docx reopen, check columns, and still merge."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    db_ctx = ctx.getServiceManager().createInstanceWithContext("com.sun.star.sdb.DatabaseContext", ctx)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    ds_name = "TestMailMergeVisibleDB"

    with tempfile.TemporaryDirectory() as tmp:
        odb_path = _build_calc_odb(desktop, db_ctx, tmp)
        reg = RegisterDataSource().execute(tool_ctx, name=ds_name, file_path=odb_path, action="register")
        assert reg["status"] == "ok", reg
        try:
            doc.getText().setString("Dear NAME, welcome to TOWN.")

            # Unknown column against a readable registered source is rejected with available columns.
            bad = InsertField().execute(
                tool_ctx,
                column_name="NoSuchColumn",
                data_source_name=ds_name,
                table_name="Sheet1",
                command_type="table",
                target="search",
                old_content="NAME",
            )
            assert bad["status"] == "error", bad
            assert bad["code"] == "UNKNOWN_COLUMN"
            assert "First" in bad["message"] and "Town" in bad["message"]

            # A Calc source matches column names without regard to case, so "first" is accepted.
            for old, col in (("NAME", "first"), ("TOWN", "Town")):
                res = InsertField().execute(
                    tool_ctx,
                    column_name=col,
                    data_source_name=ds_name,
                    table_name="Sheet1",
                    command_type="table",
                    target="search",
                    old_content=old,
                )
                assert res["status"] == "ok", res
                assert "warning" not in res

            assert doc.getText().getString() == "Dear <first>, welcome to <Town>."

            # Round-trip through .docx and verify the visible placeholders survive reopen.
            docx_path = os.path.join(tmp, "letter.docx")
            doc.storeToURL(
                uno.systemPathToFileUrl(docx_path),
                (create_property_value("FilterName", "MS Word 2007 XML"),),
            )
            reopened = desktop.loadComponentFromURL(
                uno.systemPathToFileUrl(docx_path),
                "_blank",
                0,
                (create_property_value("Hidden", True),),
            )
            try:
                assert reopened.getText().getString() == "Dear <first>, welcome to <Town>."
            finally:
                TestingFactory.close_doc(reopened)

            # Save template as .odt and run a real mail merge to confirm letters still merge cleanly.
            odt_path = os.path.join(tmp, "letter.odt")
            doc.storeToURL(uno.systemPathToFileUrl(odt_path), ())
            out_dir = os.path.join(tmp, "merged")
            merged = RunMerge().execute(
                tool_ctx,
                data_source_name=ds_name,
                table_name="Sheet1",
                command_type="table",
                output_type="file",
                output_path=out_dir,
                save_as_single_file=True,
                file_format="odt",
                file_name_prefix="Letter",
                file_name_from_column=False,
                document_url=odt_path,
            )
            assert merged["status"] == "ok", merged
            merged_files = sorted(os.listdir(out_dir))
            assert merged_files
            m_doc = desktop.loadComponentFromURL(
                uno.systemPathToFileUrl(os.path.join(out_dir, merged_files[0])),
                "_blank",
                0,
                (create_property_value("Hidden", True),),
            )
            try:
                merged_text = m_doc.getText().getString()
                assert "Dear Alice, welcome to Boston." in merged_text, merged_text
                assert "Dear Bob, welcome to Denver." in merged_text, merged_text
            finally:
                TestingFactory.close_doc(m_doc)

            # Unregistered source still inserts the field and returns a warning.
            warn_res = InsertField().execute(
                tool_ctx,
                column_name="Nick",
                data_source_name="UnregisteredSourceName",
                table_name="Sheet1",
                command_type="table",
                target="end",
            )
            assert warn_res["status"] == "ok", warn_res
            assert warn_res.get("warning"), warn_res
            assert "<Nick>" in doc.getText().getString()
        finally:
            RegisterDataSource().execute(tool_ctx, name=ds_name, action="unregister")
