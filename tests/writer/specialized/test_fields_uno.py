# WriterAgent - Native UNO Test for Fields
from typing import Any, cast

import uno

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import get_string_without_tracked_deletions
from plugin.framework.config import get_config, save
from plugin.framework.uno_context import enum_has_more, uno_any
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.fields import DocumentPropertiesSet, FieldsDelete, FieldsInsert
from tests.writer.doc_builders import (
    accept_all_changes,
    find_first,
    list_redlines,
    recording_as,
    reject_all_changes,
    review_mode,
    set_body_text,
)
from com.sun.star.text.PageNumberType import CURRENT, NEXT


def _count_text_fields(doc):
    enum = doc.getTextFields().createEnumeration()
    count = 0
    while enum_has_more(enum):
        field = enum.nextElement()
        if not field.supportsService("com.sun.star.text.textfield.Annotation"):
            count += 1
    return count


@native_test
@with_native_doc("writer")
def test_fields_delete_body_and_footer(ctx, doc):
    """Field delete in body and footer: words stay, field count drops, no tracked deletions on neighbors."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    # 1. Body field between two words
    set_body_text(doc, "alpha omega")
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.goRight(6, False)  # after "alpha "
    field1 = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    doc.getText().insertTextContent(cur, field1, False)

    # 2. Footer field between two words
    style_families = doc.getStyleFamilies()
    page_styles = style_families.getByName("PageStyles")
    style = page_styles.getByName("Standard")
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("left right")
    f_cur = footer.createTextCursor()
    f_cur.gotoStart(False)
    f_cur.goRight(5, False)  # after "left "
    field2 = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer.insertTextContent(f_cur, field2, False)

    count_before = _count_text_fields(doc)
    assert count_before == 2

    # Delete body field (ID 1)
    res1 = FieldsDelete().execute(tool_ctx, ids=[1])
    assert res1["status"] == "ok"
    assert res1["deleted_count"] == 1
    assert _count_text_fields(doc) == count_before - 1
    assert "alpha omega" in doc.getText().getString()

    # Repeat with RecordChanges on for footer field
    doc.setPropertyValue("RecordChanges", True)
    try:
        res2 = FieldsDelete().execute(tool_ctx, ids=[1])  # remaining footer field is ID 1
        assert res2["status"] == "ok"
        assert res2["deleted_count"] == 1
        # Assert footer text still has neighboring words and they are not tracked deletions
        assert "left right" in footer.getString()
        footer_clean = get_string_without_tracked_deletions(footer)
        assert "left" in footer_clean and "right" in footer_clean
        body_clean = get_string_without_tracked_deletions(doc.getText())
        assert "alpha" in body_clean and "omega" in body_clean
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_fields_insert_search_absorb(ctx, doc):
    """Search insert replaces TARGET with field; neighbors stay and field count increases."""
    set_body_text(doc, "alpha TARGET omega")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    count_before = _count_text_fields(doc)
    res = FieldsInsert().execute(tool_ctx, field="PageNumber", target="search", old_content="TARGET")
    assert res["status"] == "ok", res
    assert "tracked" not in res
    assert _count_text_fields(doc) == count_before + 1

    body = doc.getText().getString()
    assert "TARGET" not in body
    assert "alpha" in body
    assert "omega" in body


@native_test
@with_native_doc("writer")
def test_fields_insert_page_number_visible_default(ctx, doc):
    """PageNumber inserted with no properties defaults to NumberingType=4 and SubType=CURRENT, visible on page 1."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = FieldsInsert().execute(tool_ctx, field="PageNumber", target="end")
    assert res["status"] == "ok", res

    enum = doc.getTextFields().createEnumeration()
    page_field = None
    while enum_has_more(enum):
        f = enum.nextElement()
        if f.supportsService("com.sun.star.text.textfield.PageNumber"):
            page_field = f
            break

    assert page_field is not None, "PageNumber field was not inserted"
    assert page_field.getPropertyValue("NumberingType") == 4
    assert page_field.getPropertyValue("SubType") == CURRENT
    # Must be visible (renders '1' on page 1), not blank
    assert page_field.getPresentation(False) == "1"


@native_test
@with_native_doc("writer")
def test_fields_insert_recorded_accept_reject_and_token_uno(ctx, doc):
    """PageCount, Input, and merge fields record cleanly in RecordChanges and Record mode."""
    from plugin.writer.specialized.mail_merge import InsertField

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    # 1. User recording: PageCount and Input Accept/Reject cleanly
    for field_name, props in (("PageCount", {}), ("Input", {"Content": "prompt"})):
        set_body_text(doc, "hello MATCH world")
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = FieldsInsert().execute(
                tool_ctx, field=field_name, properties=props, target="search", old_content="MATCH"
            )
            assert res["status"] == "ok", res
            assert res["tracked"] is True and res["pending_review"] is True, res
            reject_all_changes(doc, ctx)
            assert doc.getText().getString() == "hello MATCH world"
            assert _count_text_fields(doc) == 0

            res2 = FieldsInsert().execute(
                tool_ctx, field=field_name, properties=props, target="search", old_content="MATCH"
            )
            assert res2["status"] == "ok", res2
            assert res2["tracked"] is True and res2["pending_review"] is True, res2
            accept_all_changes(doc, ctx)
            body_accept = doc.getText().getString()
            assert "MATCH" not in body_accept
            assert "hello " in body_accept and " world" in body_accept
            assert _count_text_fields(doc) == 1
        finally:
            doc.setPropertyValue("RecordChanges", False)

    # 2. Record mode tags agent token for PageCount, Input, and merge field
    with __import__("unittest.mock").mock.patch(
        "plugin.writer.recorded_edit.review_recording_enabled", return_value=True
    ):
        for field_name, props in (("PageCount", {}), ("Input", {"Content": "prompt"})):
            set_body_text(doc, "hello MATCH world")
            res_f = FieldsInsert().execute(
                tool_ctx, field=field_name, properties=props, target="search", old_content="MATCH"
            )
            assert res_f["status"] == "ok", res_f
            assert res_f["tracked"] is True and res_f["pending_review"] is True, res_f
            comments = [rl["RedlineComment"] for rl in list_redlines(doc)]
            assert any(c.startswith("wa-review:") for c in comments), (field_name, comments)
            reject_all_changes(doc, ctx)
            assert doc.getText().getString() == "hello MATCH world"

        set_body_text(doc, "dear NAME,")
        res_m = InsertField().execute(
            tool_ctx, column_name="First", data_source_name="Bib", table_name="biblio",
            command_type="table", target="search", old_content="NAME",
        )
        assert res_m["status"] == "ok", res_m
        assert res_m["tracked"] is True and res_m["pending_review"] is True, res_m
        comments = [rl["RedlineComment"] for rl in list_redlines(doc)]
        assert any(c.startswith("wa-review:") for c in comments), comments
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "dear NAME,"


@native_test
@with_native_doc("writer")
def test_fields_insert_refuses_crossing_deletion_uno(ctx, doc):
    from plugin.doc.text_helpers import visible_range_text

    set_body_text(doc, "Word OLD here")
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("Word "), False)
    cur.goRight(len("OLD "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = FieldsInsert().execute(tool_ctx, field="PageCount", target="search", old_content="Word here")
    assert res["status"] == "error" and res["code"] == "MATCH_CROSSES_DELETION", res
    assert visible_range_text(doc, doc.getText()) == "Word here"
    assert doc.getRedlines().getCount() == 1
    assert _count_text_fields(doc) == 0

    doc.setPropertyValue("RecordChanges", True)
    try:
        ok = FieldsInsert().execute(tool_ctx, field="PageCount", target="search", old_content="Word here")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert ok["status"] == "ok", ok
    assert _count_text_fields(doc) == 1
    reject_all_changes(doc, ctx)
    assert doc.getText().getString() == "Word OLD here"


@native_test
@with_native_doc("writer")
def test_field_delete_in_record_mode_strikes_the_field_and_reject_restores_uno(ctx, doc):
    """Record mode: field_delete is a tagged tracked deletion, reported as one, and Reject All puts the field back."""
    set_body_text(doc, "alpha omega")
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.goRight(6, False)
    doc.getText().insertTextContent(cur, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = FieldsDelete().execute(tool_ctx, ids=[1])
    finally:
        save({"doc.agent_edit_review_mode": prev})

    assert res["status"] == "ok", res
    assert res.get("tracked") is True and res.get("pending_review") is True, res
    assert "marked for deletion" in res["message"], res
    redlines = list_redlines(doc)
    assert [rl["type"] for rl in redlines] == ["Delete"], redlines
    assert redlines[0]["RedlineComment"].startswith("wa-review:"), redlines
    assert doc.getPropertyValue("RecordChanges") is False

    reject_all_changes(doc, ctx)
    assert _count_text_fields(doc) == 1


@native_test
@with_native_doc("writer")
def test_field_list_flags_field_inside_pending_deletion_uno(ctx, doc):
    """A field inside struck text is flagged pending_deletion; a live field is not."""
    set_body_text(doc, "")
    text = doc.getText()
    cur = text.createTextCursor()
    for word in ("KEEPF", "GONEF"):
        text.insertString(cur, " %s " % word.lower(), False)
        field = doc.createInstance("com.sun.star.text.textfield.Input")
        field.setPropertyValue("Content", word)
        text.insertTextContent(cur, field, False)
    # The field is one character: strike " gonef " and the field after it.
    struck = text.createTextCursorByRange(text.getEnd())
    struck.goLeft(len(" gonef ") + 1, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        struck.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res = TestingFactory.execute_tool(doc, ctx, "field_list", {}, doc_type="writer")
    flagged = {row["presentation"]: row.get("pending_deletion", False) for row in res["fields"]}
    assert flagged == {"KEEPF": False, "GONEF": True}, res


@native_test
@with_native_doc("writer")
def test_field_insert_bare_count_fields_arabic_uno(ctx, doc):
    """Bare PageCount and WordCount from field_insert default to Arabic digits, not letters."""
    set_body_text(doc, "alpha beta ")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for field_name in ("PageCount", "WordCount"):
        res = FieldsInsert().execute(tool_ctx, field=field_name, target="end")
        assert res["status"] == "ok", res
    doc.getTextFields().refresh()

    numbering_types = []
    para_enum = doc.getText().createEnumeration()
    while enum_has_more(para_enum):
        para = para_enum.nextElement()
        portion_enum = para.createEnumeration()
        while enum_has_more(portion_enum):
            portion = portion_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") == "TextField":
                numbering_types.append(portion.getPropertyValue("TextField").getPropertyValue("NumberingType"))
    assert numbering_types == [4, 4]
    rendered = doc.getText().getString()
    assert rendered.startswith("alpha beta "), repr(rendered)
    assert rendered[len("alpha beta "):].isdigit(), repr(rendered)


@native_test
@with_native_doc("writer", reuse=False)
def test_fields_insert_refuses_other_authors_insertion_and_format_change_uno(ctx, doc):
    """field_insert target=search refuses another author's insertion when unrecorded and Format redline when recorded."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_body_text(doc, "Intro text here.")
    cur = doc.getText().createTextCursorByRange(find_first(doc, "Intro ").getEnd())
    with recording_as(doc, ctx, author="Alice"):
        doc.getText().insertString(cur, "ALICEINS ", False)

    with review_mode("off"):
        res_ins = FieldsInsert().execute(
            tool_ctx, field="PageNumber", target="search", old_content="ALICEINS"
        )
        assert res_ins.get("status") == "error", res_ins
        assert res_ins.get("code") == "MATCH_IN_PENDING_INSERTION", res_ins
        assert _count_text_fields(doc) == 0

    reject_all_changes(doc, ctx)
    set_body_text(doc, "Intro bold here.")
    with recording_as(doc, ctx, author="Bob"):
        find_first(doc, "bold").setPropertyValue("CharWeight", 150.0)

    with review_mode("record"):
        res_fmt = FieldsInsert().execute(
            tool_ctx, field="PageNumber", target="search", old_content="bold"
        )
        assert res_fmt.get("status") == "error", res_fmt
        assert res_fmt.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_fmt
        assert _count_text_fields(doc) == 0

    reject_all_changes(doc, ctx)
    assert find_first(doc, "bold").getPropertyValue("CharWeight") == 100.0


@native_test
@with_native_doc("writer", reuse=False)
def test_document_set_properties_warns_not_undoable_uno(ctx, doc):
    """document_set_properties adds no undo entry and warns that Undo will not revert it."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_body_text(doc, "Keep this text")
    before = undo_titles(doc)
    assert before

    res = DocumentPropertiesSet().execute(tool_ctx, title="Contract", author="Alice")
    assert res["status"] == "ok", res
    assert undo_titles(doc) == before
    warning = res.get("warning", "")
    assert "undo" in warning.lower(), res


@native_test
@with_native_doc("writer", reuse=False)
def test_field_insert_coerces_and_rejects_property_types_uno(ctx, doc):
    """field_insert coerces valid enum/constant strings and rejects wrong-typed values."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    for bad_field, bad_props in (
        ("PageNumber", {"Offset": "2"}),
        ("PageNumber", {"SubType": "BOGUS"}),
        ("FileName", {"FileFormat": "BOGUS"}),
        ("PageCount", {"NumberingType": "ROMAN_INVALID"}),
        ("Chapter", {"ChapterFormat": "99"}),
        ("DateTime", {"IsDate": "true"}),
        ("DropDown", {"Items": "abc"}),
        ("GetReference", {"ReferenceFieldPart": 77, "SourceName": "x"}),
    ):
        err = FieldsInsert().execute(tool_ctx, field=bad_field, properties=bad_props, target="end")
        assert err["status"] == "error" and err["code"] == "INVALID_PARAM", (bad_field, bad_props, err)
    assert _count_text_fields(doc) == 0

    res_default = FieldsInsert().execute(tool_ctx, field="PageNumber", target="end")
    assert res_default["status"] == "ok", res_default
    assert res_default["applied_properties"]["SubType"] == "CURRENT", res_default

    res_next = FieldsInsert().execute(tool_ctx, field="PageNumber", properties={"SubType": "NEXT"}, target="end")
    assert res_next["status"] == "ok", res_next
    assert res_next["applied_properties"]["SubType"] == "NEXT", res_next

    assert FieldsInsert().execute(tool_ctx, field="FileName", properties={"FileFormat": "NAME"}, target="end")["status"] == "ok"
    assert FieldsInsert().execute(tool_ctx, field="PageCount", properties={"NumberingType": "ROMAN_UPPER"}, target="end")["status"] == "ok"
    assert FieldsInsert().execute(tool_ctx, field="Chapter", properties={"ChapterFormat": "NUMBER"}, target="end")["status"] == "ok"

    res_dd = FieldsInsert().execute(tool_ctx, field="DropDown", properties={"Items": ["a", "b"]}, target="end")
    assert res_dd["status"] == "ok", res_dd
    assert res_dd["applied_properties"]["Items"] == ["a", "b"], res_dd

    by_service = {}
    enum = doc.getTextFields().createEnumeration()
    while enum_has_more(enum):
        f = enum.nextElement()
        for name in ("PageNumber", "FileName", "PageCount", "Chapter", "DropDown"):
            if f.supportsService(f"com.sun.star.text.textfield.{name}"):
                by_service[name] = f
    assert by_service["PageNumber"].getPropertyValue("SubType") == NEXT
    assert by_service["FileName"].getPropertyValue("FileFormat") == 2
    assert by_service["PageCount"].getPropertyValue("NumberingType") == 2
    assert by_service["Chapter"].getPropertyValue("ChapterFormat") == 1
    assert by_service["DropDown"].getPropertyValue("Items") == ("a", "b")


@native_test
@with_native_doc("writer", reuse=False)
def test_document_set_properties_missing_remove_and_non_string_udprop_uno(ctx, doc):
    """Missing remove_user_defined and non-string existing user-defined properties fail cleanly upfront."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc_props = doc.getDocumentProperties()
    doc_props.Title = "Original"
    ud = doc_props.UserDefinedProperties
    removable = uno.getConstantByName("com.sun.star.beans.PropertyAttribute.REMOVABLE")
    uno.invoke(ud, "addProperty", cast("Any", ("NumProp", removable, uno_any("double", 42.0))))
    uno.invoke(ud, "addProperty", cast("Any", ("BoolProp", removable, uno_any("boolean", True))))

    res_missing = DocumentPropertiesSet().execute(
        tool_ctx,
        title="Changed",
        remove_user_defined=["DoesNotExist"],
    )
    assert res_missing["status"] == "error" and res_missing["code"] == "REMOVE_PROPERTY_FAILED", res_missing
    assert doc_props.Title == "Original"

    for key in ("NumProp", "BoolProp"):
        res_typed = DocumentPropertiesSet().execute(
            tool_ctx,
            title="Changed",
            user_defined={key: "99"},
        )
        assert res_typed["status"] == "error" and res_typed["code"] == "SET_PROPERTY_FAILED", (key, res_typed)
        assert doc_props.Title == "Original"

    assert ud.getPropertyValue("NumProp") == 42.0
    assert ud.getPropertyValue("BoolProp") is True
