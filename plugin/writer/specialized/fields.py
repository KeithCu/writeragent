# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Writer text fields — specialized fields domain."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, ClassVar, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

import uno

from plugin.doc.compound_undo import next_agent_edit_undo_title
from plugin.doc.text_helpers import TrackedDeletions, iter_elements, textfield_service_name
from plugin.doc.udprops import (
    get_document_property,
    list_user_defined_document_properties,
    read_builtin_document_properties,
    remove_document_property,
    set_document_property,
    user_defined_property_types,
    write_builtin_document_properties,
)
from plugin.framework.errors import UnoObjectError, is_disposal, reraise_if_disposed
from plugin.framework.tool import ToolBase
from plugin.framework.uno_context import supports_service, uno_any

from ..html_export import (
    CHAPTER_FORMAT_VALS,
    FILE_FORMAT_VALS,
    PAGE_NUMBER_NUMBERING_TYPE_VALS,
)
from ..recorded_edit import commit_recorded_mutation, flag_tracked, flag_tracked_delete
from ..record_changes import insert_recorded_content
from ..match_location import LocationLabeler
from ..specialized_base import ToolWriterFieldBase, target_params
from ..target_resolver import insert_at_target


KNOWN_PROPERTIES = (
    "NumberingType", "IsDate", "SubType", "Format", "IsFixed", "DateTimeValue",
    "Content", "Author", "Level", "Offset", "Condition",
    "Placeholder", "Hint", "VariableName", "Value", "SequenceValue", "URL",
    "TargetFrame", "Name", "Representation", "Formula", "NumberFormat",
    "IsVisible", "Title", "Subject", "Initials", "SourceName",
    "ReferenceFieldPart", "ChapterFormat", "UserDataType",
    "DataBaseName", "DataTableName", "DataColumnName",
)


def _iter_body_field_identity(doc: Any, hasher: Any) -> Iterator[tuple[int, Any, str, str, str]]:
    fields = doc.getTextFields()
    enum = fields.createEnumeration()
    labeler = LocationLabeler(doc)
    count = 0
    for field in iter_elements(enum):
        if supports_service(field, "com.sun.star.text.textfield.Annotation"):
            continue
        count += 1
        try:
            service = textfield_service_name(field)
        except Exception:
            service = ""
        try:
            presentation = field.getPresentation(False)
        except Exception as e:
            reraise_if_disposed(e)
            presentation = ""
        try:
            location = labeler.describe(field.getAnchor())
        except Exception as e:
            reraise_if_disposed(e)
            location = "unknown"
        hasher.update(f"{service}|{location}\n".encode("utf-8"))
        yield count, field, service, presentation, location


class FieldsUpdateAll(ToolWriterFieldBase):
    name: str | None = "field_update_all"
    description: str = "Refresh all text fields (dates, page numbers, cross-references). Call after changes that affect computed fields."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        fields = doc.getTextFields()
        fields.refresh()

        enum = fields.createEnumeration()
        count = sum(1 for _f in iter_elements(enum))

        return {"status": "ok", "fields_refreshed": count}


class FieldsList(ToolWriterFieldBase):
    name: str | None = "field_list"
    description: str = "List all text fields in the document. Returns their types and text content, allowing you to identify and inspect fields like page numbers or dates. pending_deletion=true marks a field inside a pending tracked deletion."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        results = []
        hasher = hashlib.sha256()
        service_props: dict[str, set[str]] = {}
        deletions = TrackedDeletions(doc)
        for field_id, field, service, presentation, location in _iter_body_field_identity(doc, hasher):
            try:
                content = field.getPresentation(True)
            except Exception as e:
                reraise_if_disposed(e)
                content = ""

            props = {}
            if service not in service_props:
                try:
                    info = field.getPropertySetInfo()
                    service_props[service] = {p.Name for p in info.getProperties()}
                except Exception as e:
                    reraise_if_disposed(e)
                    service_props[service] = set()

            valid_props = service_props[service]
            for prop_name in KNOWN_PROPERTIES:
                if prop_name in valid_props:
                    try:
                        val = field.getPropertyValue(prop_name)
                        if isinstance(val, (int, float, str, bool)):
                            props[prop_name] = val
                    except Exception as e:
                        reraise_if_disposed(e)

            row: dict[str, Any] = {"id": field_id, "presentation": presentation, "content": content,
                                   "location": location, "properties": props}
            # A field inside struck text goes when the deletion is accepted.
            if deletions.overlaps(field.getAnchor()):
                row["pending_deletion"] = True
            results.append(row)

        return {"status": "ok", "field_count": len(results), "snapshot": hasher.hexdigest(), "fields": results}


def _field_count(doc: Any) -> int:
    return sum(1 for _field in iter_elements(doc.getTextFields().createEnumeration()))


class FieldsDelete(ToolWriterFieldBase):
    name: str | None = "field_delete"
    description: str = (
        "Deletes one or more text fields from the document by their 1-based ID in the field_list snapshot. "
        "Pass the snapshot string from field_list to ensure IDs have not shifted."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "A list of 1-based IDs representing the text fields to delete."},
            "snapshot": {"type": "string", "description": "Optional snapshot hash from field_list to prevent deleting shifted fields."},
        },
        "required": ["ids"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        snapshot = kwargs.get("snapshot")
        raw_ids: list[Any] = kwargs["ids"]

        for item in raw_ids:
            if isinstance(item, bool) or not isinstance(item, int):
                return self._tool_error("Parameter 'ids' must contain only integers (no booleans).")

        cleaned_ids = list(dict.fromkeys(raw_ids))
        requested_count = len(cleaned_ids)
        if requested_count == 0:
            return self._tool_error("No field IDs provided.", requested_count=0, missing_ids=[])

        wanted = set(cleaned_ids)
        doc = ctx.doc
        hasher = hashlib.sha256()
        found: dict[int, tuple[Any, str]] = {}

        for field_id, field, _service, _presentation, location in _iter_body_field_identity(doc, hasher):
            if field_id in wanted:
                found[field_id] = (field, location)

        if snapshot is not None:
            current_snapshot = hasher.hexdigest()
            if current_snapshot != snapshot:
                return self._tool_error(
                    "Document fields have changed since field_list. Call field_list again.",
                    code="FIELD_LIST_STALE",
                    top_level={"deleted_count": 0},
                )

        missing_ids = [fid for fid in cleaned_ids if fid not in found]

        if not found:
            return self._tool_error(
                f"No matching text fields found to delete (missing IDs: {missing_ids}). Use comment_delete to delete comments.",
                code="FIELD_NOT_FOUND",
                top_level={
                    "deleted_count": 0,
                    "requested_count": requested_count,
                    "missing_ids": missing_ids,
                },
            )

        anchors = []
        deleted: list[dict[str, Any]] = []
        for field, where in found.values():
            anchor = field.getAnchor()
            try:
                what = field.getPresentation(True)
            except Exception as e:
                reraise_if_disposed(e)
                what = ""
            anchors.append(anchor)
            deleted.append({"content": what, "location": where})

        undo_title = next_agent_edit_undo_title()
        count_before = _field_count(doc)

        def delete_all() -> None:
            for anchor in anchors:
                # setString("") on the anchor removes only the field (same as footnote_delete); see test_fields_uno.py.
                anchor.setString("")

        err, recorded = commit_recorded_mutation(
            doc,
            ctx.ctx,
            undo_title,
            delete_all,
            what="this field deletion",
            rollback_msg="Failed to delete fields; the change was rolled back",
            deleted_count=0,
        )
        if err is not None:
            return err

        result: dict[str, Any] = {
            "status": "ok",
            "message": f"Successfully deleted {len(deleted)} field(s).",
            "deleted_count": len(deleted),
            "requested_count": requested_count,
            "missing_ids": missing_ids,
            "deleted": deleted,
        }
        # A recorded delete strikes the field and leaves it in the document, except inside the
        # agent's own pending insertion, where LibreOffice removes it outright.
        struck = len(deleted) - (count_before - _field_count(doc))
        if recorded and struck > 0:
            removed = len(deleted) - struck
            prefix = f"{removed} field(s) were deleted and " if removed else ""
            flag_tracked_delete(result, f"{prefix}{struck} field(s) are")
        return result


_ARABIC_COUNT_FIELDS = frozenset({
    "PageCount",
    "PageCountRange",
    "WordCount",
    "CharacterCount",
    "ParagraphCount",
    "TableCount",
    "GraphicObjectCount",
    "EmbeddedObjectCount",
})


_INT_ENUM_TABLES: dict[str, dict[str, int]] = {
    "NumberingType": PAGE_NUMBER_NUMBERING_TYPE_VALS,
    "FileFormat": FILE_FORMAT_VALS,
    "ChapterFormat": CHAPTER_FORMAT_VALS,
}
_INT_TYPE_BOUNDS: dict[str, tuple[int, int]] = {
    "byte": (-128, 127),
    "short": (-32768, 32767),
    # SwXTextField::setPropertyValue extracts sal_Int16 for FIELD_PROP_USHORT*
    # (sw/source/core/unocore/unofield.cxx:2281-2293).
    "unsigned short": (0, 32767),
    "long": (-2147483648, 2147483647),
    "unsigned long": (0, 4294967295),
    "hyper": (-(1 << 63), (1 << 63) - 1),
    "unsigned hyper": (0, (1 << 64) - 1),
}
# Narrower than sal_Int16; offapi ReferenceFieldPart, ReferenceFieldSource, PlaceholderType.
# Integer NumberingType stays open because LibreOffice accepts more values than the table lists.
_INT_PROP_BOUNDS: dict[str, tuple[int, int]] = {
    "FileFormat": (min(FILE_FORMAT_VALS.values()), max(FILE_FORMAT_VALS.values())),
    "ChapterFormat": (min(CHAPTER_FORMAT_VALS.values()), max(CHAPTER_FORMAT_VALS.values())),
    "ReferenceFieldPart": (0, 10),
    "ReferenceFieldSource": (0, 5),
    "PlaceHolderType": (0, 4),
}


def _coerce_field_property(prop_info: Any, key: str, value: Any) -> tuple[Any, str | None]:
    """Validate and coerce JSON property *value* against the field's UNO property type.

    Unattached ``SwXTextField`` descriptors silently ignore mismatched types via ``>>=``
    and ``SWUnoHelper::GetEnumAsInt32`` (sw/source/core/unocore/unofield.cxx:2224-2315).
    """
    if not prop_info.hasPropertyByName(key):
        return value, f"Unknown property '{key}'."
    prop_type = prop_info.getPropertyByName(key).Type
    type_name = prop_type.typeName
    if prop_type.typeClass.value == "ENUM":
        if isinstance(value, uno.Enum):
            actual_type = cast("Any", value).typeName
            if actual_type != type_name:
                return value, f"Property '{key}' expects enum '{type_name}', got '{actual_type}'."
            return value, None
        if isinstance(value, str):
            try:
                return uno.Enum(type_name, value.strip().upper()), None
            except Exception:
                return value, f"Invalid value {value!r} for enum property '{key}' ({type_name})."
        return value, f"Property '{key}' expects a '{type_name}' enum name string."
    if type_name in _INT_TYPE_BOUNDS:
        enum_table = _INT_ENUM_TABLES.get(key)
        if isinstance(value, str) and enum_table is not None:
            mapped = enum_table.get(value.strip().upper())
            if mapped is None:
                allowed = ", ".join(sorted(enum_table))
                return value, f"Invalid value {value!r} for '{key}'. Valid names: {allowed}."
            return mapped, None
        if isinstance(value, bool) or not isinstance(value, int):
            return value, f"Property '{key}' expects an integer ({type_name}), got {type(value).__name__}."
        lo, hi = _INT_PROP_BOUNDS.get(key, _INT_TYPE_BOUNDS[type_name])
        if not (lo <= value <= hi):
            return value, f"Property '{key}' value {value} is out of range ({lo}..{hi})."
        return value, None
    if type_name == "boolean":
        if not isinstance(value, bool):
            return value, f"Property '{key}' expects a boolean, got {type(value).__name__}."
        return value, None
    if type_name == "string":
        if not isinstance(value, str):
            return value, f"Property '{key}' expects a string, got {type(value).__name__}."
        return value, None
    if type_name == "[]string":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            return value, f"Property '{key}' expects a list of strings."
        return value, None
    if type_name in ("float", "double"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value, f"Property '{key}' expects a number ({type_name}), got {type(value).__name__}."
        return float(value), None
    if type_name in ("com.sun.star.util.DateTime", "com.sun.star.util.Date"):
        if getattr(value, "typeName", None) != type_name:
            return value, f"Property '{key}' expects a {type_name} struct."
        return value, None
    return value, f"Unsupported UNO property type '{type_name}' for '{key}'."


class FieldsInsert(ToolWriterFieldBase):
    name: str | None = "field_insert"
    description: str = (
        "Insert a text field at the specified target position. "
        "Use target='beginning', 'end', or 'selection' to insert at those positions. "
        "Use target='search' with old_content to find and replace text. "
        "Supports various field types natively provided by LibreOffice. Common field types include: "
        "'PageNumber', 'PageCount', 'DateTime', 'Author', 'FileName', 'WordCount', "
        "'CharacterCount', 'ParagraphCount', 'TableCount', 'GraphicObjectCount', "
        "and 'EmbeddedObjectCount'. Specify optional properties to configure the field."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "field": {"type": "string", "description": ("The exact name of the text field service to create, excluding the 'com.sun.star.text.textfield.' prefix. Examples: 'PageNumber', 'PageCount', 'DateTime', 'Author', 'FileName', 'WordCount'.")},
            "properties": {"type": "object", "description": ("Optional dictionary of UNO properties to apply to the field. Example: {'NumberingType': 4} for Arabic numbering, or {'IsDate': true} to force a date display on a DateTime field."), "default": {}},
            **target_params("the field"),
        },
        "required": ["field"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        field_type = kwargs["field"]
        if field_type.lower() == "annotation":
            return self._tool_error(
                "Use comment_add to insert comments instead of field_insert(field='Annotation').",
                code="INVALID_PARAM",
                parameter="field",
            )
        doc = ctx.doc

        properties = dict(kwargs.get("properties") or {})
        if field_type == "PageNumber" or field_type in _ARABIC_COUNT_FIELDS:
            # Bare UNO PageNumber/DocStat count fields default to NumberingType=0 (CHARS_UPPER_LETTER)
            # and PageNumber defaults to SubType=PREV (blank on page 1).
            properties.setdefault("NumberingType", 4)
        if field_type == "PageNumber" and "SubType" not in properties:
            properties["SubType"] = uno.Enum("com.sun.star.text.PageNumberType", "CURRENT")

        full_service_name = f"com.sun.star.text.textfield.{field_type}"

        field = doc.createInstance(full_service_name)
        if not field:
            return self._tool_error(f"Failed to create field of type '{field_type}'.")

        # Validate and coerce JSON property values before writing; SwXTextField descriptors
        # silently ignore wrong types instead of raising.
        prop_info = field.getPropertySetInfo()
        coerced: dict[str, Any] = {}
        for key, value in properties.items():
            coerced_val, prop_err = _coerce_field_property(prop_info, key, value)
            if prop_err is not None:
                return self._tool_error(prop_err, code="INVALID_PARAM", parameter="properties")
            coerced[key] = coerced_val
        properties = coerced

        # Apply properties
        for key, value in properties.items():
            try:
                if isinstance(value, list):
                    # PyUNO wraps a Python list in an Any[] sequence unless typed explicitly as []string.
                    uno.invoke(field, "setPropertyValue", cast("Any", (key, uno_any("[]string", tuple(value)))))
                else:
                    field.setPropertyValue(key, value)
            except Exception as e:
                # A closed document still reaches execute_safe as DOCUMENT_DISPOSED.
                if is_disposal(e):
                    raise
                return self._tool_error(f"Failed to set property '{key}' to '{value}': {e}")

        def insert(cursor: Any) -> None:
            insert_recorded_content(doc, cursor.getText(), cursor, field)

        err, recorded = insert_at_target(
            ctx,
            kwargs,
            insert,
            what="the field",
        )
        if err is not None:
            return err

        # Return enum names instead of raw uno.Enum instances so Python workers can unpickle
        # the reply and chat/MCP callers see the member name.
        applied_properties = {
            k: cast("Any", v).value if isinstance(v, uno.Enum) else v
            for k, v in properties.items()
        }
        result: dict[str, Any] = {
            "status": "ok",
            "message": f"Successfully inserted {field_type} field.",
            "applied_properties": applied_properties,
        }
        if recorded:
            flag_tracked(result)
        return result


_EXCEL_PY_DAG_META = "ExcelPyDagMeta"


def _is_product_udprop(name: str) -> bool:
    return name.startswith("WriterAgent") or name == _EXCEL_PY_DAG_META


class DocumentPropertiesGet(ToolBase):
    """Read built-in and user-defined document metadata."""

    # ToolBase, not ToolWriterFieldBase: document properties exist in Calc and Draw too.
    # specialized_cross_cutting is required because ToolBase leaves is_app_specialized_tool
    # False; without it, _is_specialized_domain_tool drops this tool from domain="fields".

    name: str | None = "document_get_properties"
    description: str = (
        "Read document metadata: title, subject, author, description, keywords, and custom "
        "user-defined properties. Internal WriterAgent product properties are listed by name only."
    )
    tier: str = "specialized"
    specialized_domain: str | None = "fields"
    specialized_cross_cutting: ClassVar[bool] = True
    is_mutation: bool | None = False
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        builtins = read_builtin_document_properties(ctx.doc)
        user_defined: dict[str, str] = {}
        internal_omitted: list[str] = []
        for prop_name in list_user_defined_document_properties(ctx.doc):
            if _is_product_udprop(prop_name):
                internal_omitted.append(prop_name)
                continue
            val = get_document_property(ctx.doc, prop_name, default="")
            user_defined[prop_name] = str(val) if val is not None else ""
        return {
            "status": "ok",
            **builtins,
            "user_defined": user_defined,
            "internal_omitted": sorted(internal_omitted),
        }


# LibreOffice's SfxDocumentMetaData (sfx2/source/doc/SfxDocumentMetaData.cxx) writes
# metadata directly with no undo entry, so Undo / document_undo would revert an earlier
# edit instead.
_DOC_PROPERTIES_NO_UNDO_WARNING = (
    "LibreOffice does not record document property changes in Undo: "
    "Ctrl+Z and document_undo will not take this back (they would undo an earlier edit instead). "
    "Call document_set_properties again to change or clear them."
)


class DocumentPropertiesSet(ToolBase):
    """Update built-in and user-defined document metadata."""

    # Inherits ToolBase with specialized_cross_cutting for the same reason as DocumentPropertiesGet.

    name: str | None = "document_set_properties"
    description: str = (
        "Update document metadata. Pass only fields to change. Empty string clears a built-in text "
        "field; an empty keywords array clears keywords. User-defined values must be strings."
    )
    tier: str = "specialized"
    specialized_domain: str | None = "fields"
    specialized_cross_cutting: ClassVar[bool] = True
    is_mutation: bool | None = True
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Document title (empty clears)."},
            "subject": {"type": "string", "description": "Subject (empty clears)."},
            "author": {"type": "string", "description": "Author (empty clears)."},
            "description": {"type": "string", "description": "Description (empty clears)."},
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Keyword list (empty array clears).",
            },
            "user_defined": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Custom property names and string values to set.",
            },
            "remove_user_defined": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Custom property names to remove.",
            },
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        title = kwargs.get("title")
        subject = kwargs.get("subject")
        author = kwargs.get("author")
        description = kwargs.get("description")
        keywords = kwargs.get("keywords")
        user_defined = kwargs.get("user_defined")
        remove_user_defined = kwargs.get("remove_user_defined")

        # The validator checks top-level JSON types, but not items inside arrays and objects.
        if keywords is not None and any(not isinstance(item, str) for item in keywords):
            return self._tool_error(
                "keywords must be an array of strings.",
                code="INVALID_PARAM",
                parameter="keywords",
            )

        ud_writes: dict[str, str] = {}
        if user_defined is not None:
            for key, val in user_defined.items():
                if not isinstance(key, str) or not isinstance(val, str):
                    return self._tool_error(
                        "user_defined keys and values must be strings.",
                        code="INVALID_PARAM",
                        parameter="user_defined",
                    )
                if _is_product_udprop(key):
                    return self._tool_error(
                        "Cannot set internal property %r." % key,
                        code="INVALID_PARAM",
                        parameter="user_defined",
                    )
                ud_writes[key] = val

        ud_removes: list[str] = []
        if remove_user_defined is not None:
            for key in remove_user_defined:
                if not isinstance(key, str):
                    return self._tool_error(
                        "remove_user_defined entries must be strings.",
                        code="INVALID_PARAM",
                        parameter="remove_user_defined",
                    )
                if key in ud_writes:
                    return self._tool_error(
                        "Cannot set and remove the same user-defined property %r." % key,
                        code="INVALID_PARAM",
                        parameter="user_defined",
                    )
                if _is_product_udprop(key):
                    return self._tool_error(
                        "Cannot remove internal property %r." % key,
                        code="INVALID_PARAM",
                        parameter="remove_user_defined",
                    )
                if key not in ud_removes:
                    ud_removes.append(key)

        builtin_fields: dict[str, Any] = {
            k: v
            for k, v in (
                ("title", title),
                ("subject", subject),
                ("author", author),
                ("description", description),
                ("keywords", keywords),
            )
            if v is not None
        }

        if not builtin_fields and not ud_writes and not ud_removes:
            return self._tool_error("No properties to set.", code="NO_CHANGES")

        # Validate existing user-defined property presence and types before writing any built-in
        # metadata, because SfxDocumentMetaData writes have no Undo entry.
        if ud_writes or ud_removes:
            existing_types = user_defined_property_types(ctx.doc)
            if ud_removes:
                missing_removes = [key for key in ud_removes if key not in existing_types]
                if missing_removes:
                    names = ", ".join(repr(k) for k in missing_removes)
                    return self._tool_error(
                        f"User-defined property {names} not found.",
                        code="REMOVE_PROPERTY_FAILED",
                        parameter="remove_user_defined",
                        missing=missing_removes,
                    )
            for key in ud_writes:
                prop_type = existing_types.get(key)
                if prop_type is not None and prop_type != "string":
                    return self._tool_error(
                        f"Cannot overwrite non-string user-defined property {key!r} (type {prop_type!r}) with a string. "
                        "Remove it first with remove_user_defined if you want to replace it as a string.",
                        code="SET_PROPERTY_FAILED",
                        parameter="user_defined",
                    )

        updated: list[str] = list(write_builtin_document_properties(ctx.doc, **builtin_fields))
        removed: list[str] = []

        def _partial_error(message: str, code: str) -> dict[str, Any]:
            top_level = {"warning": _DOC_PROPERTIES_NO_UNDO_WARNING} if (updated or removed) else None
            return self._tool_error(
                message,
                code=code,
                top_level=top_level,
                updated=updated,
                removed=removed,
            )

        for key, val in ud_writes.items():
            try:
                wrote = set_document_property(ctx.doc, key, val)
            except UnoObjectError as e:
                return _partial_error(
                    "Could not write user-defined property %r: %s" % (key, e),
                    code="SET_PROPERTY_FAILED",
                )
            if not wrote:
                return _partial_error(
                    "Could not write user-defined property %r." % key,
                    code="SET_PROPERTY_FAILED",
                )
            updated.append("user_defined:%s" % key)
        for key in ud_removes:
            if remove_document_property(ctx.doc, key):
                removed.append(key)
            else:
                return _partial_error(
                    "Could not remove user-defined property %r." % key,
                    code="REMOVE_PROPERTY_FAILED",
                )
        return {
            "status": "ok",
            "updated": updated,
            "removed": removed,
            "warning": _DOC_PROPERTIES_NO_UNDO_WARNING,
        }
