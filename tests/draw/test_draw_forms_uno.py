# WriterAgent - AI Writing Assistant for LibreOffice
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import settled_shape
from com.sun.star.awt import Point, Size


def _exec_tool(doc, ctx, name, args):
    from plugin.app import get_tools
    from plugin.framework.tool import ToolContext
    tctx = ToolContext(doc, ctx, "draw", {}, "test")
    res = get_tools().execute(name, tctx, **args)
    return res


@native_test
@with_native_doc("draw")
def test_draw_form_lifecycle(ctx, doc):
    # 1. Create a control
    res = _exec_tool(doc, ctx, "form_create_control", {"control": "checkbox", "name": "MyCheck", "label": "Agree"})
    assert res["status"] == "ok", f"create_form_control failed: {res}"

    # 2. List controls
    res = _exec_tool(doc, ctx, "form_list_controls", {})
    assert res["status"] == "ok", f"list_form_controls failed: {res}"
    assert res["count"] == 1
    assert res["controls"][0]["name"] == "MyCheck"

    shape_index = res["controls"][0]["index"]

    # 3. Edit control
    res = _exec_tool(doc, ctx, "form_edit_control", {"index": shape_index, "name": "UpdatedCheck", "label": "Confirmed"})
    assert res["status"] == "ok", f"edit_form_control failed: {res}"

    res = _exec_tool(doc, ctx, "form_list_controls", {})
    assert res["controls"][0]["name"] == "UpdatedCheck"

    # 4. Delete control
    res = _exec_tool(doc, ctx, "form_delete_control", {"index": shape_index})
    assert res["status"] == "ok", f"delete_form_control failed: {res}"

    res = _exec_tool(doc, ctx, "form_list_controls", {})
    assert res["count"] == 0


@native_test
@with_native_doc("draw")
def test_form_edit_by_name_and_checkbox_state(ctx, doc):
    # Non-control between widgets would break index-only addressing.
    from plugin.draw.bridge import DrawBridge

    bridge = DrawBridge(doc)
    from plugin.draw.shapes import create_shape

    page = bridge.get_active_page()
    deco = create_shape(
        doc, page, "com.sun.star.drawing.RectangleShape", Point(200, 200), Size(800, 800), writer=False
    )
    deco.Name = "decoration"

    res = _exec_tool(doc, ctx, "form_create_control", {"control": "checkbox", "name": "MyCheck", "label": "Agree"})
    assert res["status"] == "ok", f"create failed: {res}"

    listed = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed["status"] == "ok"
    assert listed["count"] == 1
    assert listed["controls"][0]["name"] == "MyCheck"
    assert listed["controls"][0]["index"] != 0, "checkbox should not be the first shape on the page"
    assert listed["controls"][0].get("state") == 0

    edited = _exec_tool(doc, ctx, "form_edit_control", {"name": "MyCheck", "state": 1, "label": "Confirmed"})
    assert edited["status"] == "ok", f"edit by name failed: {edited}"
    assert edited.get("state") == 1

    listed2 = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed2["controls"][0]["name"] == "MyCheck"
    assert listed2["controls"][0]["label"] == "Confirmed"
    assert listed2["controls"][0]["state"] == 1

    deleted = _exec_tool(doc, ctx, "form_delete_control", {"name": "MyCheck"})
    assert deleted["status"] == "ok", f"delete by name failed: {deleted}"
    listed3 = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed3["count"] == 0


@native_test
@with_native_doc("draw")
def test_fill_draw_fields_happy_and_miss(ctx, doc):
    page_idx = 0
    try:
        ctrl = doc.getCurrentController()
        if ctrl is not None and hasattr(ctrl, "getCurrentPage"):
            cur = ctrl.getCurrentPage()
            pages = doc.getDrawPages()
            for i in range(pages.getCount()):
                if pages.getByIndex(i) == cur:
                    page_idx = i
                    break
    except Exception:
        page_idx = 0

    page = doc.getDrawPages().getByIndex(page_idx)
    _exec_tool(doc, ctx, "shape_upsert", {
        "action": "create",
        "shape_type": "text",
        "x": 500, "y": 3000, "width": 3500, "height": 800,
        "text": "Lot:",
        "name": "lbl_lot",
        "page": page_idx,
    })
    created_lot = _exec_tool(doc, ctx, "shape_upsert", {
        "action": "create",
        "shape_type": "text",
        "x": 4500, "y": 3000, "width": 5000, "height": 800,
        "text": "",
        "name": "fld_lot",
        "page": page_idx,
    })
    assert created_lot["status"] == "ok", f"create fld_lot: {created_lot!r}"
    # Keep the target shape wrapper alive across shape_fill_fields so SdrObject::getUnoShape reuses it.
    lot_shape = settled_shape(page, created_lot["index"])

    res = _exec_tool(doc, ctx, "shape_fill_fields", {
        "page": page_idx,
        "fields": [
            {"name": "fld_lot", "value": "LOT-42"},
            {"name": "no_such_field", "value": "x"},
        ],
    })
    assert res["status"] == "partial", f"expected partial: {res}"
    assert res["ok_count"] == 1
    assert res["fail_count"] == 1
    assert res["results"][0]["ok"] is True
    assert res["results"][1]["ok"] is False

    assert getattr(lot_shape, "Name", "") == "fld_lot", f"lot_shape name: {getattr(lot_shape, 'Name', None)!r}"
    actual_lot = lot_shape.getString()
    assert actual_lot == "LOT-42", f"post-fill fld_lot text: got={actual_lot!r}"


@native_test
@with_native_doc("draw", reuse=False)
def test_form_create_unknown_control_removes_whole_batch(ctx, doc):
    """A failed Draw batch removes added controls and undoes the form insert."""
    undo_before = doc.getUndoManager().getAllUndoActionTitles()
    res = _exec_tool(doc, ctx, "form_create", {
        "fields": [
            {"control": "text", "name": "ok1"},
            {"control": "bogus", "name": "bad"},
        ],
    })
    assert res["status"] == "error", res
    assert "whole batch was undone" in res["message"], res["message"]

    listed = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed["status"] == "ok", listed
    assert listed["count"] == 0, listed

    page = doc.getDrawPages().getByIndex(0)
    assert page.getCount() == 0
    assert page.Forms.getCount() == 0
    assert doc.getUndoManager().getAllUndoActionTitles() == undo_before

    retry = _exec_tool(doc, ctx, "form_create", {
        "fields": [
            {"control": "text", "name": "ok1"},
            {"control": "text", "name": "ok2"},
        ],
    })
    assert retry["status"] == "ok", retry
    listed_after = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed_after["status"] == "ok", listed_after
    assert [control["name"] for control in listed_after["controls"]] == ["ok1", "ok2"]


@native_test
@with_native_doc("draw", reuse=False)
def test_form_generate_field_error_removes_labels(ctx, doc):
    """A failed Draw form_generate batch removes both label TextShapes and controls."""
    from plugin.framework.tool import ToolContext
    from plugin.writer.specialized.forms import FormGenerate

    tctx = ToolContext(doc, ctx, "draw", {}, "test")
    res = FormGenerate()._process_form_content(
        tctx,
        "<p>Name:</p>{FIELD:control='text',name='nm'}{FIELD:control='nope',name='x'}",
    )
    assert res["status"] == "error", res

    page = doc.getDrawPages().getByIndex(0)
    assert page.getCount() == 0
    assert page.Forms.getCount() == 0


@native_test
@with_native_doc("draw", reuse=False)
def test_form_edit_selects_listbox_item(ctx, doc):
    created = _exec_tool(doc, ctx, "form_create_control", {"control": "listbox", "name": "Risk", "items": ["Low", "Medium", "High"]})
    assert created["status"] == "ok", created
    model = doc.getDrawPages().getByIndex(0).getByIndex(0).Control

    res = _exec_tool(doc, ctx, "form_edit_control", {"name": "Risk", "text": "medium"})
    assert res["status"] == "ok", res
    assert tuple(model.SelectedItems) == (1,)
    assert res["selected_labels"] == ["Medium"], res

    bad = _exec_tool(doc, ctx, "form_edit_control", {"name": "Risk", "text": "Severe"})
    assert bad["status"] == "error", bad
    assert tuple(model.SelectedItems) == (1,)

    # The label resolves against the new items, and the item change does not reset the selection.
    res = _exec_tool(doc, ctx, "form_edit_control", {"name": "Risk", "items": ["None", "Some", "Severe"], "text": "Severe"})
    assert res["status"] == "ok", res
    assert tuple(model.SelectedItems) == (2,)
    assert res["selected_labels"] == ["Severe"], res

    res = _exec_tool(doc, ctx, "form_edit_control", {"name": "Risk", "text": ""})
    assert res["status"] == "ok", res
    assert tuple(model.SelectedItems) == ()
    assert res["selected_labels"] == [], res


@native_test
@with_native_doc("draw", reuse=False)
def test_form_edit_stores_and_clears_date(ctx, doc):
    created = _exec_tool(doc, ctx, "form_create_control", {"control": "date", "name": "Effective"})
    assert created["status"] == "ok", created
    model = doc.getDrawPages().getByIndex(0).getByIndex(0).Control

    res = _exec_tool(doc, ctx, "form_edit_control", {"name": "Effective", "text": "2027-01-15"})
    assert res["status"] == "ok", res
    assert (model.Date.Year, model.Date.Month, model.Date.Day) == (2027, 1, 15)
    assert res["date"] == "2027-01-15", res
    listed = _exec_tool(doc, ctx, "form_list_controls", {})
    assert listed["controls"][0]["date"] == "2027-01-15", listed

    # PyUNO raises CannotConvertException for model.Date = None, so clearing needs a real control to test.
    res = _exec_tool(doc, ctx, "form_edit_control", {"name": "Effective", "text": ""})
    assert res["status"] == "ok", res
    assert model.Date is None
    assert "date" not in res, res


@native_test
@with_native_doc("draw", reuse=False)
def test_fill_draw_fields_undo_redo(ctx, doc):
    page = doc.getDrawPages().getByIndex(0)
    created_text = _exec_tool(doc, ctx, "shape_upsert", {
        "action": "create",
        "shape_type": "text",
        "x": 500, "y": 1000, "width": 5000, "height": 800,
        "text": "old text",
        "name": "fld_text",
        "page": 0,
    })
    assert created_text["status"] == "ok", created_text
    text_shape = settled_shape(page, created_text["index"])

    created_check = _exec_tool(doc, ctx, "form_create_control", {
        "control": "checkbox",
        "name": "fld_check",
        "label": "Agree",
    })
    assert created_check["status"] == "ok", created_check
    edited_check = _exec_tool(doc, ctx, "form_edit_control", {"name": "fld_check", "state": 1})
    assert edited_check["status"] == "ok", edited_check
    check_model = settled_shape(page, page.getCount() - 1).Control

    created_input = _exec_tool(doc, ctx, "form_create_control", {
        "control": "text",
        "name": "fld_input",
    })
    assert created_input["status"] == "ok", created_input
    edited_input = _exec_tool(doc, ctx, "form_edit_control", {"name": "fld_input", "text": "old input"})
    assert edited_input["status"] == "ok", edited_input
    input_model = settled_shape(page, page.getCount() - 1).Control

    created_radio1 = _exec_tool(doc, ctx, "form_create_control", {
        "control": "radio",
        "name": "fld_radio1",
        "group_name": "grp",
        "label": "Yes",
    })
    assert created_radio1["status"] == "ok", created_radio1
    edited_radio1 = _exec_tool(doc, ctx, "form_edit_control", {"name": "fld_radio1", "state": 1})
    assert edited_radio1["status"] == "ok", edited_radio1
    radio1_model = settled_shape(page, page.getCount() - 1).Control

    created_radio2 = _exec_tool(doc, ctx, "form_create_control", {
        "control": "radio",
        "name": "fld_radio2",
        "group_name": "grp",
        "label": "No",
    })
    assert created_radio2["status"] == "ok", created_radio2
    radio2_model = settled_shape(page, page.getCount() - 1).Control
    assert (radio1_model.State, radio2_model.State) == (1, 0)

    um = doc.getUndoManager()
    titles_before = tuple(um.getAllUndoActionTitles() or ())

    res = _exec_tool(doc, ctx, "shape_fill_fields", {
        "page": 0,
        "fields": [
            {"name": "fld_text", "value": "new text"},
            {"name": "no_such_field", "value": "x"},
            {"name": "fld_check", "value": 0},
            {"name": "fld_input", "value": "new input"},
            {"name": "fld_radio2", "value": 1},
        ],
    })
    assert res["status"] == "partial", res
    assert res["ok_count"] == 4, res
    assert res["fail_count"] == 1, res

    titles_after = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles_after) == len(titles_before) + 1, f"before={titles_before!r} after={titles_after!r}"
    assert (text_shape.getString(), check_model.State, input_model.Text, radio1_model.State, radio2_model.State) == (
        "new text", 0, "new input", 0, 1
    )

    um.undo()
    assert (text_shape.getString(), check_model.State, input_model.Text, radio1_model.State, radio2_model.State) == (
        "old text", 1, "old input", 1, 0
    )

    um.redo()
    assert (text_shape.getString(), check_model.State, input_model.Text, radio1_model.State, radio2_model.State) == (
        "new text", 0, "new input", 0, 1
    )
