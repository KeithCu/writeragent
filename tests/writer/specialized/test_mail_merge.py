# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest.mock import MagicMock, patch

import pytest
from com.sun.star.lang import DisposedException

from plugin.writer.specialized.mail_merge import (
    _DataSourceConnection,
    ListDataSources,
    RegisterDataSource,
    InsertField,
    ListFields,
    RunMerge,
)


@pytest.fixture(autouse=True)
def _fill_mail_merge_defaults(monkeypatch):
    """Inject schema defaults for direct tool.execute() calls in unit tests."""
    for cls in (ListDataSources, RegisterDataSource, InsertField, RunMerge):
        orig = cls.execute
        props = (cls.parameters or {}).get("properties", {})
        defaults = {k: v["default"] for k, v in props.items() if "default" in v}

        def _wrapped(self, ctx, _orig=orig, _defaults=defaults, **kwargs):
            return _orig(self, ctx, **{**_defaults, **kwargs})

        monkeypatch.setattr(cls, "execute", _wrapped)


def _create_mock_ctx():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    ctx.doc = doc
    comp_ctx = MagicMock()
    ctx.ctx = comp_ctx
    smgr = MagicMock()
    comp_ctx.ServiceManager = smgr
    return ctx, doc, comp_ctx, smgr


def test_list_data_sources_basic():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.getElementNames.return_value = ("Bibliography", "Customers")
    db_ctx.getDatabaseLocation.side_effect = lambda n: f"file:///tmp/{n}.odb"

    tool = ListDataSources()
    res = tool.execute(ctx)

    assert res["status"] == "ok"
    assert res["count"] == 2
    assert res["registered_names"] == ["Bibliography", "Customers"]
    assert res["data_sources"][0]["name"] == "Bibliography"
    assert res["data_sources"][1]["name"] == "Customers"
    assert res["data_sources"][1]["location"] == "file:///tmp/Customers.odb"


def test_list_data_sources_with_tables():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.getElementNames.return_value = ("Customers",)

    ds = MagicMock()
    db_ctx.getByName.return_value = ds
    conn = MagicMock()
    ds.getConnection.return_value = conn
    tables_container = MagicMock()
    conn.getTables.return_value = tables_container
    tables_container.getElementNames.return_value = ("Contacts",)

    table_obj = MagicMock()
    tables_container.getByName.return_value = table_obj
    cols_container = MagicMock()
    table_obj.getColumns.return_value = cols_container
    cols_container.getElementNames.return_value = ("FirstName", "LastName", "Email")

    tool = ListDataSources()
    res = tool.execute(ctx, include_tables=True)

    assert res["status"] == "ok"
    assert res["count"] == 1
    source_entry = res["data_sources"][0]
    assert source_entry["name"] == "Customers"
    assert len(source_entry["tables"]) == 1
    assert source_entry["tables"][0]["table"] == "Contacts"
    assert source_entry["tables"][0]["columns"] == ["FirstName", "LastName", "Email"]
    conn.close.assert_called_once()


def test_list_data_sources_closes_connection_on_failure():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.getElementNames.return_value = ("Customers",)

    ds = MagicMock()
    db_ctx.getByName.return_value = ds
    conn = MagicMock()
    ds.getConnection.return_value = conn
    conn.getTables.side_effect = RuntimeError("no schema")

    tool = ListDataSources()
    res = tool.execute(ctx, include_tables=True)

    assert res["status"] == "ok"
    assert res["count"] == 1
    source_entry = res["data_sources"][0]
    assert "tables_error" in source_entry
    assert "no schema" in source_entry["tables_error"]
    conn.close.assert_called_once()


def test_list_data_sources_specific_name_not_found():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.getElementNames.return_value = ("Bibliography",)

    tool = ListDataSources()
    res = tool.execute(ctx, data_source_name="NonExistent")

    assert res["status"] == "error"
    assert "not registered" in res["message"]


def test_register_data_source(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = False

    odb_file = tmp_path / "clients.odb"
    odb_file.write_text("")

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", file_path=str(odb_file), action="register")

    assert res["status"] == "ok"
    assert res["name"] == "Clients"
    assert "file://" in res["file_url"]
    db_ctx.registerDatabaseLocation.assert_called_once_with("Clients", res["file_url"])
    db_ctx.registerObject.assert_not_called()
    db_ctx.revokeObject.assert_not_called()


def test_register_existing_source_changes_location(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True

    odb_file = tmp_path / "clients.odb"
    odb_file.write_text("")

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", file_path=str(odb_file), action="register")

    assert res["status"] == "ok"
    db_ctx.changeDatabaseLocation.assert_called_once_with("Clients", res["file_url"])
    db_ctx.registerDatabaseLocation.assert_not_called()
    db_ctx.revokeObject.assert_not_called()
    db_ctx.registerObject.assert_not_called()


def test_unregister_data_source():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", action="unregister")

    assert res["status"] == "ok"
    assert "unregistered successfully" in res["message"]
    db_ctx.revokeDatabaseLocation.assert_called_with("Clients")
    db_ctx.revokeObject.assert_not_called()


def test_register_missing_file_rejected():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", file_path="/nonexistent/x.odb", action="register")

    assert res["status"] == "error"
    assert res["code"] == "FILE_NOT_FOUND"
    db_ctx.registerDatabaseLocation.assert_not_called()
    db_ctx.changeDatabaseLocation.assert_not_called()


def test_register_non_odb_rejected(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx

    ods_file = tmp_path / "x.ods"
    ods_file.write_text("")

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", file_path=str(ods_file), action="register")

    assert res["status"] == "error"
    assert res["code"] == "INVALID_FILE_TYPE"
    db_ctx.registerDatabaseLocation.assert_not_called()
    db_ctx.changeDatabaseLocation.assert_not_called()


def test_unregister_failure_surfaces():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    db_ctx.revokeDatabaseLocation.side_effect = RuntimeError("read-only")

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Clients", action="unregister")

    assert res["status"] == "error"
    assert res["code"] == "UNREGISTER_FAILED"
    assert "read-only" in res["message"]


def test_file_url_with_one_slash_is_normalized(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = False

    odb_file = tmp_path / "test.odb"
    odb_file.write_text("")

    tool = RegisterDataSource()
    res = tool.execute(ctx, name="Normalized", file_path=f"file:{odb_file}", action="register")

    assert res["status"] == "ok"
    assert res["file_url"].startswith("file:///")
    assert not res["file_url"].startswith("file:////")
    db_ctx.registerDatabaseLocation.assert_called_once_with("Normalized", res["file_url"])


def test_insert_field_basic():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    conn = MagicMock()
    db_ctx.getByName.return_value.getConnection.return_value = conn
    tables = MagicMock()
    tables.hasByName.return_value = True
    tables.getByName.return_value.getColumns.return_value.hasByName.side_effect = lambda n: n in ("FirstName", "Town")
    conn.getTables.return_value = tables

    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock
    doc.getTextFieldMasters.return_value = MagicMock(hasByName=lambda name: False)

    master_mock = MagicMock()
    field_mock = MagicMock()
    doc.createInstance.side_effect = [master_mock, field_mock]

    tool = InsertField()
    res = tool.execute(
        ctx,
        column_name="FirstName",
        data_source_name="Clients",
        table_name="Sheet1",
        target="beginning",
    )

    assert res["status"] == "ok"
    assert "warning" not in res
    assert res["field"]["column_name"] == "FirstName"
    master_mock.setPropertyValue.assert_any_call("DataBaseName", "Clients")
    master_mock.setPropertyValue.assert_any_call("DataTableName", "Sheet1")
    master_mock.setPropertyValue.assert_any_call("DataColumnName", "FirstName")
    field_mock.attachTextFieldMaster.assert_called_with(master_mock)
    field_mock.setPropertyValue.assert_any_call("Content", "<FirstName>")
    field_mock.setPropertyValue.assert_any_call("CurrentPresentation", "<FirstName>")
    conn.close.assert_called_once()

    text_mock = cursor_mock.getText()
    text_mock.insertTextContent.assert_called_with(cursor_mock, field_mock, False)


def test_insert_field_rejects_unknown_column_and_lists_available():
    ctx, doc, _comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    conn = MagicMock()
    db_ctx.getByName.return_value.getConnection.return_value = conn
    tables = MagicMock()
    tables.hasByName.return_value = True
    columns = tables.getByName.return_value.getColumns.return_value
    columns.hasByName.side_effect = lambda n: n in ("First", "Town")
    columns.getElementNames.return_value = ("First", "Town")
    conn.getTables.return_value = tables

    res = InsertField().execute(
        ctx,
        column_name="MissingCol",
        data_source_name="Clients",
        table_name="Sheet1",
        target="beginning",
    )

    assert res["status"] == "error"
    assert res["code"] == "UNKNOWN_COLUMN"
    assert "First" in res["message"]
    assert "Town" in res["message"]
    doc.createInstance.assert_not_called()
    conn.close.assert_called_once()


def test_insert_field_table_miss_points_to_query_command_type():
    ctx, doc, _comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    conn = MagicMock()
    db_ctx.getByName.return_value.getConnection.return_value = conn
    conn.getTables.return_value.hasByName.return_value = False
    conn.getTables.return_value.getElementNames.return_value = ("Sheet1",)
    conn.getQueries.return_value.hasByName.side_effect = lambda n: n == "Names"

    res = InsertField().execute(
        ctx,
        column_name="First",
        data_source_name="Clients",
        table_name="Names",
        target="beginning",
    )

    assert res["code"] == "UNKNOWN_TABLE", res
    assert 'command_type="query"' in res["message"]
    doc.createInstance.assert_not_called()


def test_data_source_close_failure_does_not_replace_the_block_error():
    db_ctx = MagicMock()
    conn = db_ctx.getByName.return_value.getConnection.return_value
    conn.close.side_effect = DisposedException("connection gone", None)

    with pytest.raises(KeyError):
        with _DataSourceConnection(db_ctx, "Clients"):
            raise KeyError("table")


def test_insert_field_warns_when_source_cannot_be_read():
    ctx, doc, _comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    db_ctx.getByName.return_value.getConnection.side_effect = RuntimeError("driver failed")

    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock
    doc.getTextFieldMasters.return_value = MagicMock(hasByName=lambda name: False)

    master_mock = MagicMock()
    field_mock = MagicMock()
    doc.createInstance.side_effect = [master_mock, field_mock]

    res = InsertField().execute(
        ctx,
        column_name="First",
        data_source_name="Clients",
        table_name="Sheet1",
        target="beginning",
    )

    assert res["status"] == "ok"
    assert "driver failed" in res["warning"]
    field_mock.setPropertyValue.assert_any_call("Content", "<First>")
    field_mock.setPropertyValue.assert_any_call("CurrentPresentation", "<First>")


def test_insert_field_warns_when_query_columns_cannot_be_read():
    ctx, doc, _comp_ctx, smgr = _create_mock_ctx()
    db_ctx = MagicMock()
    smgr.createInstanceWithContext.return_value = db_ctx
    db_ctx.hasByName.return_value = True
    conn = db_ctx.getByName.return_value.getConnection.return_value
    conn.getQueries.return_value.hasByName.return_value = True
    columns = conn.getQueries.return_value.getByName.return_value.getColumns.return_value
    columns.hasByName.return_value = False
    columns.getElementNames.return_value = ()

    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock
    doc.getTextFieldMasters.return_value = MagicMock(hasByName=lambda name: False)

    master_mock = MagicMock()
    field_mock = MagicMock()
    doc.createInstance.side_effect = [master_mock, field_mock]

    res = InsertField().execute(
        ctx,
        column_name="First",
        data_source_name="Clients",
        table_name="Names",
        command_type="query",
        target="beginning",
    )

    assert res["status"] == "ok", res
    assert "Clients.Names" in res["warning"]
    field_mock.setPropertyValue.assert_any_call("Content", "<First>")


def test_insert_field_search_rolls_back_failed_insert(monkeypatch):
    from plugin.tests.testing_utils import FakeUndoManager

    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getTextFieldMasters.return_value = MagicMock(hasByName=lambda name: False)

    master_mock = MagicMock()
    field_mock = MagicMock()
    doc.createInstance.side_effect = [master_mock, field_mock]

    mgr = FakeUndoManager()
    doc.getUndoManager.return_value = mgr

    text_mock = MagicMock()
    text_mock.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    cursor_mock.getText.return_value = text_mock

    def _fail_insert(*_args, **_kwargs):
        mgr.record()
        raise RuntimeError("insert failed")

    text_mock.insertTextContent.side_effect = _fail_insert

    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda ctx, t, o, **k: cursor_mock)

    tool = InsertField()
    res = tool.execute(ctx, column_name="FirstName", target="search", old_content="TARGET", data_source_name="")

    assert res["status"] == "error"
    assert "rolled back" in res["message"]
    assert "insert failed" in res["message"]
    cursor_mock.setString.assert_called_once_with("")
    assert mgr.undone == 1


def test_insert_field_search_locked_undo_does_not_delete(monkeypatch):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getTextFieldMasters.return_value = MagicMock(hasByName=lambda name: False)

    master_mock = MagicMock()
    field_mock = MagicMock()
    doc.createInstance.side_effect = [master_mock, field_mock]

    mgr = MagicMock()
    mgr.isLocked.return_value = True
    doc.getUndoManager.return_value = mgr

    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda ctx, t, o, **k: cursor_mock)

    tool = InsertField()
    res = tool.execute(ctx, column_name="FirstName", target="search", old_content="TARGET", data_source_name="")

    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    cursor_mock.setString.assert_not_called()


def test_list_fields():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    fields_container = MagicMock()
    doc.getTextFields.return_value = fields_container
    enum_mock = MagicMock()
    fields_container.createEnumeration.return_value = enum_mock

    field1 = MagicMock()
    field1.supportsService.return_value = True
    info1 = MagicMock()
    info1.hasPropertyByName.side_effect = lambda name: name in ("DataColumnName", "DataBaseName", "DataTableName")
    field1.getPropertySetInfo.return_value = info1
    field1.getPropertyValue.side_effect = lambda name: {
        "DataColumnName": "FirstName",
        "DataBaseName": "Clients",
        "DataTableName": "Sheet1",
    }.get(name)
    field1.getPresentation.side_effect = ["<FirstName>", "John"]

    enum_mock.hasMoreElements.side_effect = [True, False]
    enum_mock.nextElement.return_value = field1

    tool = ListFields()
    res = tool.execute(ctx)

    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["fields"][0]["column_name"] == "FirstName"
    assert res["fields"][0]["data_source_name"] == "Clients"
    assert res["fields"][0]["table_name"] == "Sheet1"
    assert res["fields"][0]["presentation"] == "<FirstName>"
    assert res["fields"][0]["content"] == "John"


def test_list_fields_stops_on_non_true_has_more_elements():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    fields_container = MagicMock()
    doc.getTextFields.return_value = fields_container
    enum_mock = MagicMock()
    fields_container.createEnumeration.return_value = enum_mock

    field1 = MagicMock()
    field1.supportsService.return_value = True
    info1 = MagicMock()
    info1.hasPropertyByName.return_value = False
    field1.getPropertySetInfo.return_value = info1
    field1.getPresentation.return_value = ""

    enum_mock.hasMoreElements.side_effect = [True, MagicMock()]
    enum_mock.nextElement.return_value = field1

    tool = ListFields()
    res = tool.execute(ctx)

    assert res["status"] == "ok"
    assert res["count"] == 1
    enum_mock.nextElement.assert_called_once()


def test_run_merge_file_output(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    out_dir = tmp_path / "output_docs"

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="file",
        output_path=str(out_dir),
        save_as_single_file=True,
        file_format="pdf",
        filter="City = 'London'",
    )

    assert res["status"] == "ok"
    assert res["save_as_single_file"] is True
    assert res["file_format"] == "pdf"
    assert mail_merge_mock.DocumentURL == "file:///tmp/template.odt"
    assert mail_merge_mock.DataSourceName == "Clients"
    assert mail_merge_mock.Command == "Sheet1"
    assert mail_merge_mock.OutputType == 2
    assert mail_merge_mock.SaveFilter == "writer_pdf_export"
    assert mail_merge_mock.SaveAsSingleFile is True
    assert mail_merge_mock.Filter == "City = 'London'"
    mail_merge_mock.execute.assert_called_once_with([])
    doc.createInstance.assert_not_called()


def test_run_merge_modified_active_doc_rejected():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.isModified.return_value = True
    doc.getURL.return_value = "file:///tmp/template.odt"

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    tool = RunMerge()
    res = tool.execute(ctx, data_source_name="Clients", table_name="Sheet1", output_type="file", file_format="odt")

    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_MODIFIED"
    mail_merge_mock.execute.assert_not_called()


def test_run_merge_missing_document_url_rejected():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        document_url="/nonexistent/t.odt",
        output_type="file",
        file_format="odt",
    )

    assert res["status"] == "error"
    assert res["code"] == "FILE_NOT_FOUND"
    smgr.createInstanceWithContext.assert_not_called()


def test_run_merge_without_output_path_leaves_output_url_unset():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="file",
        file_format="odt",
    )

    assert res["status"] == "ok"
    assert "OutputURL" not in vars(mail_merge_mock)
    assert res["output_url"] is None
    assert mail_merge_mock.SaveAsSingleFile is False
    assert mail_merge_mock.SaveFilter == "writer8"


def test_run_merge_output_path_file_rejected(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    file_path = tmp_path / "not_a_dir.txt"
    file_path.write_text("hello")

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="file",
        output_path=str(file_path),
        file_format="odt",
    )

    assert res["status"] == "error"
    assert res["code"] == "INVALID_OUTPUT_PATH"
    mail_merge_mock.execute.assert_not_called()


def test_run_merge_creates_output_directory(tmp_path):
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    nested_dir = tmp_path / "new" / "nested"

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="file",
        output_path=str(nested_dir),
        file_format="odt",
    )

    assert res["status"] == "ok"
    assert nested_dir.is_dir()
    assert res["output_url"].endswith("/")
    assert mail_merge_mock.OutputURL == res["output_url"]


def test_run_merge_printer_message_has_no_file_format():
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False

    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock

    tool = RunMerge()
    res = tool.execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="printer",
        file_format="odt",
    )

    assert res["status"] == "ok"
    assert res["output_directory"] is None
    assert "printer" in res["message"]
    assert "ODT" not in res["message"]
    assert "OutputURL" not in vars(mail_merge_mock)


def test_database_context_and_mail_merge_are_not_document_factory_services(tmp_path):
    """Writer doc.createInstance does not provide DatabaseContext or MailMerge (LO 26)."""
    ctx, doc, comp_ctx, smgr = _create_mock_ctx()
    doc.createInstance.side_effect = RuntimeError("unknown service")

    db_ctx = MagicMock()
    db_ctx.getElementNames.return_value = ()
    smgr.createInstanceWithContext.return_value = db_ctx
    listed = ListDataSources().execute(ctx)
    assert listed["status"] == "ok", listed
    smgr.createInstanceWithContext.assert_called_with("com.sun.star.sdb.DatabaseContext", comp_ctx)
    doc.createInstance.assert_not_called()

    doc.getURL.return_value = "file:///tmp/template.odt"
    doc.isModified.return_value = False
    mail_merge_mock = MagicMock()
    smgr.createInstanceWithContext.return_value = mail_merge_mock
    out_dir = tmp_path / "output_docs"
    merged = RunMerge().execute(
        ctx,
        data_source_name="Clients",
        table_name="Sheet1",
        output_type="file",
        output_path=str(out_dir),
        file_format="odt",
    )
    assert merged["status"] == "ok", merged
    smgr.createInstanceWithContext.assert_called_with("com.sun.star.text.MailMerge", comp_ctx)
    doc.createInstance.assert_not_called()


@pytest.mark.parametrize("recording", [True, False])
def test_insert_field_flags_tracked_only_when_recorded(recording: bool):
    ctx, doc, _comp_ctx, smgr = _create_mock_ctx()
    smgr.createInstanceWithContext.return_value.hasByName.return_value = False
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    with (
        patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.recorded_edit.is_recording_changes", return_value=recording),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=recording),
    ):
        res = InsertField().execute(
            ctx,
            column_name="First",
            data_source_name="Bib",
            table_name="biblio",
            target="selection",
        )

    assert res["status"] == "ok"
    if recording:
        assert res["tracked"] is True
        assert res["pending_review"] is True
    else:
        assert "tracked" not in res
        assert "pending_review" not in res
