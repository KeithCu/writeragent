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
"""Writer Mail Merge — specialized mail_merge domain.

Provides tools for data source registration and discovery, inserting database
merge fields, listing document merge fields, and executing mail merge operations
using LibreOffice's com.sun.star.text.MailMerge and DatabaseContext services.
"""

import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..recorded_edit import flag_tracked
from ..record_changes import insert_recorded_content
from ..specialized_base import ToolWriterMailMergeBase, enum_param, target_params
from ..target_resolver import insert_at_target
from plugin.doc.text_helpers import iter_elements
from plugin.framework.errors import make_tool_error, reraise_if_disposed
from plugin.framework.uno_context import get_service_manager, resolve_uno_context
from plugin.framework.url_utils import normalize_file_url, path_to_file_url

import uno

log = logging.getLogger("writeragent.writer")


def _to_file_url(path_or_url: str) -> str:
    """Convert a filesystem path or URL string into a normalized file:/// URL."""
    if not path_or_url:
        return ""
    if path_or_url.startswith("file:"):
        return normalize_file_url(path_or_url)
    try:
        return uno.systemPathToFileUrl(os.path.abspath(path_or_url))
    except Exception:
        log.debug("systemPathToFileUrl failed", exc_info=True)
    return path_to_file_url(path_or_url)


def _to_system_path(path_or_url: str) -> str:
    """Convert a filesystem path or ``file:`` URL to a system path."""
    if not path_or_url:
        return ""
    if not path_or_url.startswith("file:"):
        return path_or_url
    url = normalize_file_url(path_or_url)
    try:
        return str(uno.fileUrlToSystemPath(url))
    except Exception:
        log.debug("fileUrlToSystemPath failed", exc_info=True)
    return unquote(urlparse(url).path)


_COMMAND_TYPES = {"table": 0, "query": 1, "command": 2}
_OUTPUT_TYPES = {"printer": 1, "file": 2}


def _create_global_service(ctx: Any, service_name: str) -> Any:
    """Obtain a service from the global service manager.

    A document ``createInstance("com.sun.star.sdb.DatabaseContext")``
    cannot create this service. It is the global single-instance
    ``com.sun.star.comp.dba.ODatabaseContext`` (``services.rdb``).
    LibreOffice 26's document factory raises
    ``ServiceNotRegisteredException: unknown service``. Only
    ``getServiceManager().createInstanceWithContext`` creates it.
    """
    comp_ctx = resolve_uno_context(ctx)
    smgr = get_service_manager(comp_ctx)
    if smgr is None:
        raise RuntimeError("UNO service manager is unavailable.")
    return smgr.createInstanceWithContext(service_name, comp_ctx)


class _DataSourceConnection:
    """``with _DataSourceConnection(db_ctx, name) as conn:`` opens a registered data source and closes it.

    Class, not generator (docs/framework/exception-policy.md): a generator context manager
    turns a UNO error raised in the block into a traceback-conversion error.
    """

    _db_ctx: Any
    _name: str
    _conn: Any

    def __init__(self, db_ctx: Any, name: str) -> None:
        self._db_ctx = db_ctx
        self._name = name
        self._conn = None

    def __enter__(self) -> Any:
        self._conn = self._db_ctx.getByName(self._name).getConnection("", "")
        return self._conn

    def __exit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        try:
            self._conn.close()
        except Exception as close_exc:
            # The block's own error is the one to report.
            if exc is None:
                reraise_if_disposed(close_exc)
            log.debug("mail merge: closing data-source connection failed", exc_info=True)


class ListDataSources(ToolWriterMailMergeBase):
    """List all registered LibreOffice data sources and inspect tables and columns."""

    name: str | None = "mail_merge_list_sources"
    description: str = (
        "List all registered LibreOffice data sources (e.g. databases, registered spreadsheets, CSVs). "
        "Optionally inspect tables/sheets and columns by setting include_tables=True."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "include_tables": {
                "type": "boolean",
                "description": "Whether to connect to each data source and list its tables and column names.",
                "default": False,
            },
            "data_source_name": {
                "type": "string",
                "description": "Optional name to inspect a specific data source instead of all registered ones.",
            },
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        include_tables = kwargs["include_tables"]
        target_ds_name = kwargs.get("data_source_name")

        db_ctx = _create_global_service(ctx, "com.sun.star.sdb.DatabaseContext")

        available_names = list(db_ctx.getElementNames())

        if target_ds_name:
            if target_ds_name not in available_names:
                return self._tool_error(
                    f"Data source '{target_ds_name}' is not registered in LibreOffice. "
                    f"Available sources: {available_names}"
                )
            selected_names = [target_ds_name]
        else:
            selected_names = available_names

        results = []
        for name in selected_names:
            source_entry: dict[str, Any] = {"name": name}
            try:
                location = db_ctx.getDatabaseLocation(name)
            except Exception as exc:
                reraise_if_disposed(exc)
                location = ""
            source_entry["location"] = str(location or "")
            if include_tables:
                try:
                    with _DataSourceConnection(db_ctx, name) as conn:
                        tables_container = conn.getTables()
                        table_names = list(tables_container.getElementNames())

                        tables_info = []
                        for t_name in table_names:
                            try:
                                tbl = tables_container.getByName(t_name)
                                cols = list(tbl.getColumns().getElementNames())
                                tables_info.append({"table": t_name, "columns": cols})
                            except Exception as tbl_exc:
                                reraise_if_disposed(tbl_exc)
                                tables_info.append({"table": t_name, "columns": []})

                        source_entry["tables"] = tables_info
                except Exception as exc:
                    reraise_if_disposed(exc)
                    source_entry["tables_error"] = str(exc)

            results.append(source_entry)

        return {
            "status": "ok",
            "count": len(results),
            "data_sources": results,
            "registered_names": available_names,
        }


class RegisterDataSource(ToolWriterMailMergeBase):
    """Register or unregister an .odb database file in LibreOffice."""

    name: str | None = "mail_merge_register_source"
    description: str = (
        "Register or unregister an .odb database file as a named data source in LibreOffice, "
        "making it available for mail merge operations and merge fields."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The unique registration name for the data source (e.g., 'Customers', 'NewsletterList').",
            },
            "file_path": {
                "type": "string",
                "description": "Path to the .odb file to register. Required when action is 'register'.",
            },
            "action": enum_param(
                ["register", "unregister"],
                "Action to perform: 'register' to add/update, or 'unregister' to remove.",
                default="register",
            ),
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"]
        file_path = kwargs.get("file_path")
        action = kwargs["action"]

        if not name:
            return self._tool_error("Data source name is required.")

        # XDatabaseRegistrations methods registerDatabaseLocation / changeDatabaseLocation
        # manage named database locations by URL.
        db_ctx = _create_global_service(ctx, "com.sun.star.sdb.DatabaseContext")

        if action == "unregister":
            if db_ctx.hasByName(name):
                try:
                    db_ctx.revokeDatabaseLocation(name)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    return self._tool_error(
                        f"Failed to unregister data source '{name}': {exc}",
                        code="UNREGISTER_FAILED",
                        name=name,
                    )
                return {"status": "ok", "message": f"Data source '{name}' unregistered successfully."}
            return {"status": "ok", "message": f"Data source '{name}' was not registered."}

        # action == "register"
        if not file_path:
            return self._tool_error("file_path is required when action='register'.")

        path = _to_system_path(file_path)
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            return self._tool_error(
                f"Data source file not found or not readable: '{path}'.",
                code="FILE_NOT_FOUND",
                path=path,
            )

        # DatabaseContext.getByName loads registered locations as office database documents (.odb).
        # Raw .ods/.csv files cannot be registered directly without an .odb wrapper.
        if Path(path).suffix.lower() != ".odb":
            return self._tool_error(
                "Only .odb database files can be registered. Register a spreadsheet or CSV through an .odb wrapper first.",
                code="INVALID_FILE_TYPE",
            )

        file_url = _to_file_url(path)

        # Change an existing registration in place: revoke-then-register would
        # lose it if the register call fails.
        try:
            if db_ctx.hasByName(name):
                db_ctx.changeDatabaseLocation(name, file_url)
            else:
                db_ctx.registerDatabaseLocation(name, file_url)
        except Exception as exc:
            reraise_if_disposed(exc)
            return self._tool_error(
                f"Failed to register data source '{name}': {exc}",
                code="REGISTRATION_FAILED",
                name=name,
                file_url=file_url,
            )

        return {
            "status": "ok",
            "message": f"Data source '{name}' registered successfully pointing to '{file_path}'.",
            "name": name,
            "file_url": file_url,
        }


def _verify_merge_column(
    ctx: Any,
    data_source_name: str,
    table_name: str,
    column_name: str,
    command_type: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Check *column_name* against a registered source's table/query when readable.

    Returns ``(error_payload, warning_text)``: an error listing available columns (or tables)
    when the source is readable and does not contain the target, or a warning when the
    source is unregistered or unreadable so the caller can still insert the field.
    """
    if not data_source_name or not table_name or command_type not in ("table", "query"):
        return None, None

    try:
        db_ctx = _create_global_service(ctx, "com.sun.star.sdb.DatabaseContext")
        if not db_ctx.hasByName(data_source_name):
            return None, (
                f"Data source '{data_source_name}' is not registered; "
                f"inserted field without verifying column '{column_name}'."
            )
        with _DataSourceConnection(db_ctx, data_source_name) as conn:
            container = conn.getTables() if command_type == "table" else conn.getQueries()
            if not container.hasByName(table_name):
                available_tables = list(container.getElementNames())
                kind_label = "Table" if command_type == "table" else "Query"
                message = (
                    f"{kind_label} '{table_name}' was not found in data source '{data_source_name}'. "
                    f"Available: {', '.join(available_tables) or '(none)'}."
                )
                if command_type == "table" and conn.getQueries().hasByName(table_name):
                    message += f" '{table_name}' is a query: pass command_type=\"query\"."
                return (
                    make_tool_error(message, code="UNKNOWN_TABLE", available_tables=available_tables),
                    None,
                )
            # The column container decides, because it matches names the way the merge does
            # (a Calc table ignores case).
            columns = container.getByName(table_name).getColumns()
            if not columns.hasByName(column_name):
                available_columns = list(columns.getElementNames())
                if not available_columns:
                    # A query whose SQL cannot run has no columns and raises nothing
                    # (OQuery::rebuildColumns, dbaccess/source/core/api/query.cxx).
                    return None, (
                        f"Could not read the columns of '{data_source_name}.{table_name}'; "
                        f"inserted field without verifying column '{column_name}'."
                    )
                return (
                    make_tool_error(
                        f"Column '{column_name}' was not found in '{data_source_name}.{table_name}'. "
                        f"Available columns: {', '.join(available_columns)}.",
                        code="UNKNOWN_COLUMN",
                        available_columns=available_columns,
                    ),
                    None,
                )
    except Exception as exc:
        reraise_if_disposed(exc)
        return None, (
            f"Could not read data source '{data_source_name}' ({exc}); "
            f"inserted field without verifying column '{column_name}'."
        )
    return None, None


class InsertField(ToolWriterMailMergeBase):
    """Insert a database mail merge field at the specified document location."""

    name: str | None = "mail_merge_insert_field"
    description: str = (
        "Insert a database mail merge field (e.g. <FirstName>, <Address>) at the specified position. "
        "Use target='beginning', 'end', or 'selection' to insert at those positions. "
        "Use target='search' with old_content to find and replace text with the merge field."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "column_name": {
                "type": "string",
                "description": "Name of the column/field to merge (e.g., 'FirstName', 'Company', 'Address').",
            },
            "data_source_name": {
                "type": "string",
                "description": "Name of the registered data source. Empty means the active data source.",
                "default": "",
            },
            "table_name": {
                "type": "string",
                "description": "Name of the table or sheet (e.g., 'Sheet1', 'Contacts').",
                "default": "",
            },
            "command_type": enum_param(
                ["table", "query", "command"],
                "Data command type: 'table' (0), 'query' (1), or 'command' (2).",
                default="table",
            ),
            **target_params("the field", default="selection"),
        },
        "required": ["column_name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        column_name = kwargs["column_name"]
        data_source_name = kwargs["data_source_name"]
        table_name = kwargs["table_name"]
        command_type_str = kwargs["command_type"]

        if not column_name:
            return self._tool_error("column_name is required.")

        col_err, col_warning = _verify_merge_column(
            ctx, data_source_name, table_name, column_name, command_type_str
        )
        if col_err is not None:
            return col_err

        doc = ctx.doc

        cmd_type_val = _COMMAND_TYPES[command_type_str]

        master = None
        master_service_name = "com.sun.star.text.fieldmaster.Database"
        master_id = f"com.sun.star.text.fieldmaster.Database.{data_source_name}.{table_name}.{column_name}"

        masters = doc.getTextFieldMasters()
        if masters.hasByName(master_id):
            master = masters.getByName(master_id)

        if master is None:
            master = doc.createInstance(master_service_name)
            master.setPropertyValue("DataBaseName", data_source_name)
            master.setPropertyValue("DataTableName", table_name)
            master.setPropertyValue("DataColumnName", column_name)
            master.setPropertyValue("DataCommandType", cmd_type_val)

        field = doc.createInstance("com.sun.star.text.textfield.Database")
        field.attachTextFieldMaster(master)
        # SwXTextField::attach (sw/source/core/unocore/unofield.cxx:1737) calls
        # SwDBField::InitContent(sPar1); leaving sPar1 empty renders the field invisible
        # until a merge runs, whereas LibreOffice's dialog sets "<Column>". Both Content
        # and CurrentPresentation map to FIELD_PROP_PAR1 (unomap.cxx:1117-1118).
        placeholder = f"<{column_name}>"
        field.setPropertyValue("Content", placeholder)
        field.setPropertyValue("CurrentPresentation", placeholder)

        def insert(cursor: Any) -> None:
            insert_recorded_content(doc, cursor.getText(), cursor, field)

        err, recorded = insert_at_target(
            ctx,
            kwargs,
            insert,
            what="the merge field",
        )
        if err is not None:
            return err

        result: dict[str, Any] = {
            "status": "ok",
            "message": f"Successfully inserted merge field '<{column_name}>'.",
            "field": {
                "column_name": column_name,
                "data_source_name": data_source_name,
                "table_name": table_name,
                "command_type": command_type_str,
            },
        }
        if col_warning:
            result["warning"] = col_warning
        if recorded:
            flag_tracked(result)
        return result


class ListFields(ToolWriterMailMergeBase):
    """List all database mail merge fields placed in the active document."""

    name: str | None = "mail_merge_list_fields"
    description: str = (
        "List all database merge fields currently placed in the active Writer document, "
        "including their column names, data source names, and table names."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc

        fields_container = doc.getTextFields()
        enum = fields_container.createEnumeration()
        merge_fields = []
        field_idx = 0

        for field in iter_elements(enum):
            field_idx += 1

            is_db_field = False
            try:
                is_db_field = field.supportsService("com.sun.star.text.textfield.Database")
            except Exception as exc:
                reraise_if_disposed(exc)

            db_name = ""
            tbl_name = ""
            col_name = ""

            try:
                info = field.getPropertySetInfo()
                if info.hasPropertyByName("DataColumnName"):
                    is_db_field = True
                    col_name = field.getPropertyValue("DataColumnName") or ""
                if info.hasPropertyByName("DataBaseName"):
                    db_name = field.getPropertyValue("DataBaseName") or ""
                if info.hasPropertyByName("DataTableName"):
                    tbl_name = field.getPropertyValue("DataTableName") or ""
            except Exception as exc:
                reraise_if_disposed(exc)
                log.debug("mail merge: database field properties unreadable", exc_info=True)

            if is_db_field:
                content = ""
                try:
                    presentation = field.getPresentation(False)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    presentation = f"<{col_name}>" if col_name else "DatabaseField"

                try:
                    content = field.getPresentation(True)
                except Exception as exc:
                    reraise_if_disposed(exc)

                merge_fields.append({
                    "id": field_idx,
                    "column_name": col_name,
                    "data_source_name": db_name,
                    "table_name": tbl_name,
                    "presentation": presentation,
                    "content": content,
                })

        return {
            "status": "ok",
            "count": len(merge_fields),
            "fields": merge_fields,
        }


class RunMerge(ToolWriterMailMergeBase):
    """Execute mail merge workflow to files or printer using com.sun.star.text.MailMerge."""

    name: str | None = "mail_merge_run"
    description: str = (
        "Execute a mail merge operation using LibreOffice's native MailMerge engine. "
        "Merges data from a registered data source into the document template and generates "
        "output files (ODT or PDF) or prints/emails."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "data_source_name": {
                "type": "string",
                "description": "Name of the registered data source to merge from.",
            },
            "table_name": {
                "type": "string",
                "description": "Name of the table, query, or sheet in the data source.",
            },
            "command_type": enum_param(
                ["table", "query", "command"],
                "Command type: 'table' (0), 'query' (1), or 'command' (2).",
                default="table",
            ),
            "output_type": enum_param(
                ["file", "printer"],
                "Destination for merge results: 'file' or 'printer'.",
                default="file",
            ),
            "output_path": {
                "type": "string",
                "description": "Directory path to save output files when output_type='file'.",
            },
            "save_as_single_file": {
                "type": "boolean",
                "description": "If True, merges all records into a single multi-page document. If False, creates separate files per record.",
                "default": False,
            },
            "file_format": enum_param(
                ["odt", "pdf"],
                "Output file format: 'odt' or 'pdf'.",
                default="odt",
            ),
            "file_name_prefix": {
                "type": "string",
                "description": "Base filename prefix for output files, or column name when file_name_from_column=True.",
                "default": "MergedDocument",
            },
            "file_name_from_column": {
                "type": "boolean",
                "description": "If True, uses values from the column specified in file_name_prefix to name individual files.",
                "default": False,
            },
            "filter": {
                "type": "string",
                "description": "Optional SQL WHERE filter clause to select specific records (e.g. \"City = 'London'\").",
            },
            "document_url": {
                "type": "string",
                "description": "Optional URL/path to template document. Defaults to the active document.",
            },
        },
        "required": ["data_source_name", "table_name"],
    }
    is_mutation: bool | None = True
    long_running: bool = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        data_source_name = kwargs["data_source_name"]
        table_name = kwargs["table_name"]
        command_type_str = kwargs["command_type"]
        output_type_str = kwargs["output_type"]
        output_path = kwargs.get("output_path")
        save_as_single_file = kwargs["save_as_single_file"]
        file_format = kwargs["file_format"]
        file_name_prefix = kwargs["file_name_prefix"]
        file_name_from_column = kwargs["file_name_from_column"]
        filter_clause = kwargs.get("filter")
        doc_url_arg = kwargs.get("document_url")

        if not data_source_name or not table_name:
            return self._tool_error("data_source_name and table_name are required.")

        doc = ctx.doc

        doc_url = ""
        out_dir = ""
        if doc_url_arg:
            template_path = _to_system_path(doc_url_arg)
            if not os.path.isfile(template_path):
                return self._tool_error(
                    f"Template not found: {doc_url_arg}", code="FILE_NOT_FOUND", path=template_path
                )
            doc_url = _to_file_url(template_path)
        else:
            try:
                modified = doc.isModified()
                url = doc.getURL()
            except Exception as exc:
                reraise_if_disposed(exc)
                return self._tool_error("Cannot read the active document before mail merge.")
            # MailMerge reads the template from disk (DocumentURL), so unsaved edits would be ignored.
            if modified is True:
                return self._tool_error(
                    "The active document has unsaved changes. Save it first, or pass document_url "
                    "for a saved template; mail merge reads the template from disk.",
                    code="DOCUMENT_MODIFIED",
                )
            if url:
                doc_url = url
        if not doc_url:
            return self._tool_error(
                "Document must be saved or a valid document_url provided before running mail merge."
            )

        # MailMerge is SwXMailMerge on the global service manager, not a document-factory
        # service. doc.createInstance raises ServiceNotRegisteredException (same class of
        # bug as ShapeCollection / DatabaseContext).
        mail_merge = _create_global_service(ctx, "com.sun.star.text.MailMerge")

        cmd_type = _COMMAND_TYPES[command_type_str]
        out_type = _OUTPUT_TYPES[output_type_str]

        mail_merge.DocumentURL = doc_url
        mail_merge.DataSourceName = data_source_name
        mail_merge.CommandType = cmd_type
        mail_merge.Command = table_name
        mail_merge.OutputType = out_type

        output_url = None
        if output_type_str == "file":
            # No output_path: leave OutputURL unset so LO writes next to the template (cwd may be /).
            if output_path:
                out_dir = _to_system_path(output_path)
                try:
                    if os.path.exists(out_dir) and not os.path.isdir(out_dir):
                        return self._tool_error(
                            f"Output path exists and is not a directory: '{output_path}'",
                            code="INVALID_OUTPUT_PATH",
                            path=out_dir,
                        )
                    os.makedirs(out_dir, exist_ok=True)
                except OSError as exc:
                    return self._tool_error(
                        f"Cannot use output directory '{output_path}': {exc}",
                        code="INVALID_OUTPUT_PATH",
                        path=out_dir,
                    )
                output_url = _to_file_url(out_dir)
                if not output_url.endswith("/"):
                    output_url += "/"
                mail_merge.OutputURL = output_url
            else:
                out_dir = os.path.dirname(_to_system_path(doc_url))
            mail_merge.SaveAsSingleFile = save_as_single_file
            mail_merge.FileNamePrefix = file_name_prefix
            mail_merge.FileNameFromColumn = file_name_from_column

            if file_format == "pdf":
                mail_merge.SaveFilter = "writer_pdf_export"
            else:
                mail_merge.SaveFilter = "writer8"

        if filter_clause:
            mail_merge.Filter = filter_clause

        mail_merge.execute([])

        dest_msg = (
            f"Output directory: {out_dir or output_url} ({file_format.upper()})."
            if output_type_str == "file"
            else "Output destination: printer."
        )

        return {
            "status": "ok",
            "message": (
                f"Mail merge completed successfully using data source '{data_source_name}' ({table_name}). "
                f"{dest_msg}"
            ),
            "output_type": output_type_str,
            "output_path": output_path,
            "output_url": output_url,
            "output_directory": out_dir if output_type_str == "file" else None,
            "save_as_single_file": save_as_single_file,
            "file_format": file_format,
        }
