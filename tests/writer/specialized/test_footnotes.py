from unittest.mock import MagicMock

from plugin.writer.search_normalize import escape_for_lo_regex
from plugin.writer.specialized.footnotes import (
    FootnotesInsert, FootnotesList, FootnotesEdit, FootnotesDelete,
    FootnotesSettingsGet, FootnotesSettingsUpdate
)

# Fake Context
class FakeCtx:
    def __init__(self, doc):
        self.doc = doc
        self.ctx = MagicMock()
        self.selection_pin = None


def test_footnotes_insert_with_insert_after_text():
    doc = MagicMock()
    doc.supportsService.return_value = True

    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd

    found_range = MagicMock()
    text_mock = MagicMock()
    t_cursor = MagicMock()
    insert_surface = MagicMock()
    found_range.getText.return_value = text_mock
    text_mock.createTextCursorByRange.return_value = t_cursor
    t_cursor.getText.return_value = insert_surface

    doc.findFirst.return_value = found_range

    note = MagicMock()
    note.getLabel.return_value = ""
    doc.createInstance.return_value = note

    tool = FootnotesInsert()
    ctx = FakeCtx(doc)

    res = tool.execute(
        ctx,
        note="footnote",
        text="This sentence is\r\nonly a test.",
        insert_after="This is a test.",
        occurrence=0,
    )

    assert res["status"] == "ok"
    assert res["matched_case_sensitive"] is True
    doc.createSearchDescriptor.assert_called_once()
    assert sd.SearchRegularExpression is True
    assert sd.SearchString == escape_for_lo_regex("This is a test.", fold=True)
    assert sd.SearchCaseSensitive is True
    doc.findFirst.assert_called_once_with(sd)
    text_mock.createTextCursorByRange.assert_called_once_with(found_range)
    t_cursor.collapseToEnd.assert_called_once()
    doc.getCurrentController.assert_not_called()
    insert_surface.insertTextContent.assert_called_once_with(t_cursor, note, False)
    # Writer would write a raw \r\n as two breaks: a new paragraph, then a line break.
    note.setString.assert_called_once_with("This sentence is\nonly a test.")


def test_footnotes_insert_after_wrapped_text_uses_the_chained_fallback():
    doc = MagicMock()
    doc.supportsService.return_value = True

    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd

    found_range = MagicMock()
    text_mock = MagicMock()
    t_cursor = MagicMock()
    insert_surface = MagicMock()
    found_range.getText.return_value = text_mock
    text_mock.createTextCursorByRange.return_value = t_cursor
    t_cursor.getText.return_value = insert_surface

    doc.findFirst.side_effect = [None, None, found_range]

    note = MagicMock()
    note.getLabel.return_value = ""
    doc.createInstance.return_value = note

    tool = FootnotesInsert()
    ctx = FakeCtx(doc)

    res = tool.execute(
        ctx,
        note="footnote",
        text="This sentence is only a test.",
        insert_after="alpha\nbeta",
        occurrence=0,
    )

    assert res["status"] == "ok"
    assert sd.SearchString == escape_for_lo_regex("alpha beta", fold=True)


def test_footnotes_insert_failed_create_is_a_tool_error():
    doc = MagicMock()
    doc.supportsService.return_value = True

    ctrl = MagicMock()
    v_cursor = MagicMock()
    t_cursor = MagicMock()

    ctrl.getSelection.return_value = None
    ctrl.getViewCursor.return_value = v_cursor
    v_cursor.getText.return_value.createTextCursorByRange.return_value = t_cursor

    doc.getCurrentController.return_value = ctrl
    doc.createInstance.return_value = None

    tool = FootnotesInsert()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", text="My footnote text", label="*")

    assert res["status"] == "error"
    assert "Failed to create" in res["message"]
    t_cursor.getText.return_value.insertTextContent.assert_not_called()


def test_footnotes_insert_anchor_no_match():
    doc = MagicMock()
    doc.getDrawPage.return_value = None
    doc.supportsService.return_value = True
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = None

    res = FootnotesInsert().execute(
        FakeCtx(doc),
        note="footnote",
        text="x",
        insert_after="not in document",
        occurrence=0,
    )
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res["matched_case_sensitive"] is False
    assert "insert_after not found in document" in res["message"]


def test_footnotes_insert_anchor_occurrence_too_high():
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.createSearchDescriptor.return_value = MagicMock()
    m1 = MagicMock()
    doc.findFirst.return_value = m1
    doc.findNext.return_value = None

    res = FootnotesInsert().execute(
        FakeCtx(doc),
        note="footnote",
        text="x",
        insert_after="foo",
        occurrence=1,
    )
    assert res["status"] == "error"
    assert res["code"] == "OCCURRENCE_OUT_OF_RANGE"
    assert res["matched_case_sensitive"] is True
    assert res["matched_folded"] is False
    assert "use 0..0" in res["message"]


def test_footnotes_list():
    doc = MagicMock()
    doc.supportsService.return_value = True

    supplier = MagicMock()
    supplier.getCount.return_value = 2

    note1 = MagicMock()
    note1.getLabel.return_value = ""
    note1.getString.return_value = "Auto numbered note"

    note2 = MagicMock()
    note2.getLabel.return_value = "*"
    note2.getString.return_value = "Custom marked note"

    def side_effect(idx):
        if idx == 0: return note1
        if idx == 1: return note2

    supplier.getByIndex.side_effect = side_effect
    doc.getFootnotes.return_value = supplier

    tool = FootnotesList()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote")

    assert res["status"] == "ok"
    assert res["count"] == 2
    assert len(res["notes"]) == 2
    assert res["notes"][0]["label"] == ""
    assert res["notes"][1]["label"] == "*"


def test_footnotes_edit_missing_text_and_label_reports_error():
    doc = MagicMock()
    doc.supportsService.return_value = True
    tool = FootnotesEdit()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", index=0)
    assert res["status"] == "error"
    assert "Provide text and/or label." in res["message"]


def test_footnotes_delete_unchanged_count_without_recording_is_an_error():
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getPropertyValue.return_value = False

    supplier = MagicMock()
    supplier.getCount.side_effect = [1, 1, 1]

    note = MagicMock()
    anchor = MagicMock()
    note.getAnchor.return_value = anchor

    supplier.getByIndex.return_value = note
    doc.getFootnotes.return_value = supplier

    tool = FootnotesDelete()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", index=0)

    assert res["status"] == "error"
    assert "still in the document" in res["message"]
    anchor.setString.assert_called_with("")

def test_invalid_note_type():
    tool = FootnotesList()
    ok, message = tool.validate({"note": "invalid_type"})
    assert ok is False
    assert message is not None and "note" in message

def test_footnotes_settings_get():
    doc = MagicMock()
    doc.supportsService.return_value = True

    settings = MagicMock()

    def get_property_value(name):
        if name == "StartAt":
            return 0
        return f"value_for_{name}"

    settings.getPropertyValue.side_effect = get_property_value
    doc.getFootnoteSettings.return_value = settings

    tool = FootnotesSettingsGet()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote")

    assert res["status"] == "ok"
    assert res["settings"]["Prefix"] == "value_for_Prefix"
    assert res["settings"]["BeginNotice"] == "value_for_BeginNotice"
    assert res["settings"]["StartAt"] == 1

def test_footnotes_settings_update():
    doc = MagicMock()
    doc.supportsService.return_value = True

    settings = MagicMock()
    doc.getFootnoteSettings.return_value = settings

    tool = FootnotesSettingsUpdate()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "Suffix": "]", "StartAt": 1})

    assert res["status"] == "ok"
    assert res["updated_properties"] == ["Prefix", "Suffix", "StartAt"]
    settings.setPropertyValue.assert_any_call("Prefix", "[")
    settings.setPropertyValue.assert_any_call("Suffix", "]")
    settings.setPropertyValue.assert_any_call("StartAt", 0)


def test_footnotes_disposal_is_document_disposed():
    from plugin.framework.errors import DocumentDisposedError
    tool = FootnotesList()
    ctx = FakeCtx(MagicMock())
    ctx.doc.getFootnotes.side_effect = DocumentDisposedError("gone")
    res = tool.execute_safe(ctx, note="footnote")
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_footnotes_settings_update_rejects_unknown_name_before_setting():
    doc = MagicMock()
    doc.supportsService.return_value = True

    settings = MagicMock()
    doc.getFootnoteSettings.return_value = settings
    doc.getEndnoteSettings.return_value = settings

    tool = FootnotesSettingsUpdate()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "Nope": 3})
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert res["updated_properties"] == []
    assert "Nope" in res["message"]
    settings.setPropertyValue.assert_not_called()

    # Footnote-only setting rejected upfront for endnotes too.
    res_end = tool.execute(ctx, note="endnote", properties={"Prefix": "[", "BeginNotice": "..."})
    assert res_end["status"] == "error" and res_end["code"] == "INVALID_PARAM"
    assert res_end["updated_properties"] == []
    settings.setPropertyValue.assert_not_called()

    # Invalid StartAt rejected upfront without setting earlier properties.
    for bad in (0, -1, True):
        res_bad = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "StartAt": bad})
        assert res_bad["status"] == "error" and res_bad["code"] == "INVALID_PARAM"
        assert res_bad["updated_properties"] == []
        settings.setPropertyValue.assert_not_called()


def test_footnotes_settings_update_runtime_value_failure():
    doc = MagicMock()
    doc.supportsService.return_value = True

    settings = MagicMock()

    def fake_set_property_value(name, val):
        if name == "ParaStyleName":
            raise RuntimeError("Unknown style")

    settings.setPropertyValue.side_effect = fake_set_property_value
    doc.getFootnoteSettings.return_value = settings

    tool = FootnotesSettingsUpdate()
    ctx = FakeCtx(doc)

    res = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "ParaStyleName": "NoSuchStyle"})

    assert res["status"] == "error"
    assert res["updated_properties"] == ["Prefix"]
    assert "Prefix" in res["message"]
    assert "ParaStyleName" in res["message"]


def test_footnotes_settings_update_rolls_back_on_later_failure():
    class _FakeUndoManager:
        def __init__(self) -> None:
            self._stack: list[str] = []
            self._open: str | None = None
            self.undone = False

        def isLocked(self) -> bool:
            return False

        def isUndoPossible(self) -> bool:
            return self._open is None and bool(self._stack)

        def getAllUndoActionTitles(self) -> tuple[str, ...]:
            return tuple(self._stack)

        def enterUndoContext(self, title: str) -> None:
            self._open = title

        def leaveUndoContext(self) -> None:
            assert self._open is not None
            self._stack.insert(0, self._open)
            self._open = None

        def undo(self) -> None:
            self._stack.pop(0)
            self.undone = True

        def clearRedo(self) -> None:
            pass

    um = _FakeUndoManager()
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getUndoManager.return_value = um

    settings = MagicMock()

    def fake_set_property_value(name, val):
        if name == "ParaStyleName":
            raise RuntimeError("Unknown style")

    settings.setPropertyValue.side_effect = fake_set_property_value
    doc.getFootnoteSettings.return_value = settings

    res = FootnotesSettingsUpdate().execute(
        FakeCtx(doc), note="footnote", properties={"Prefix": "[", "ParaStyleName": "NoSuchStyle"}
    )

    assert res["status"] == "error"
    assert um.undone is True
    assert res["updated_properties"] == []
    assert "Already updated" not in res["message"]


def test_footnotes_settings_update_rejects_unknown_and_unapplied_style_names():
    doc = MagicMock()
    doc.supportsService.return_value = True

    families = {}
    for fam_name, known in (
        ("CharacterStyles", ["Emphasis", "Footnote Characters"]),
        ("ParagraphStyles", ["Footnote", "Standard"]),
        ("PageStyles", ["Endnote", "Standard"]),
    ):
        fam = MagicMock()
        fam.hasByName.side_effect = lambda name, k=known: name in k
        fam.getElementNames.return_value = tuple(known)
        fam.getByName.side_effect = lambda name: MagicMock(getName=MagicMock(return_value=name))
        families[fam_name] = fam
    doc.getStyleFamilies.return_value.getByName.side_effect = lambda name: families[name]

    settings = MagicMock()
    doc.getFootnoteSettings.return_value = settings
    tool = FootnotesSettingsUpdate()
    ctx = FakeCtx(doc)

    # Unknown style names across all four style properties fail upfront before setting anything.
    for prop in ("CharStyleName", "AnchorCharStyleName", "ParaStyleName", "PageStyleName"):
        res = tool.execute(ctx, note="footnote", properties={"Prefix": "[", prop: "No such"})
        assert res["status"] == "error", res
        assert res["code"] == "STYLE_NOT_FOUND", res
        assert res["updated_properties"] == [], res
        assert "No such" in res["message"], res
        assert "style_list" in res["message"], res
        settings.setPropertyValue.assert_not_called()

    # Non-string and blank names are rejected upfront without calling close_style_names ("Did you mean").
    for bad_val in (123, "", "   "):
        res_bad = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "CharStyleName": bad_val})
        assert res_bad["status"] == "error" and res_bad["code"] == "STYLE_NOT_FOUND", res_bad
        assert "Did you mean" not in res_bad["message"], res_bad
        assert "style_list" in res_bad["message"], res_bad
        settings.setPropertyValue.assert_not_called()

    # Root character style names explain the constraint without a misleading "Did you mean".
    for root_name in ("Standard", "No Character Style"):
        res_root = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "CharStyleName": root_name})
        assert res_root["status"] == "error" and res_root["code"] == "STYLE_NOT_FOUND", res_root
        assert "root character style" in res_root["message"], res_root
        assert "Did you mean" not in res_root["message"], res_root
        assert "style_list" in res_root["message"], res_root
        settings.setPropertyValue.assert_not_called()

    # If LibreOffice silently ignores a style name during setPropertyValue, post-write readback reports
    # the actual value without saying the style is invalid or suggesting the same name.
    settings.getPropertyValue.return_value = "Footnote Characters"
    res_ignored = tool.execute(ctx, note="footnote", properties={"CharStyleName": "Emphasis"})
    assert res_ignored["status"] == "error", res_ignored
    assert res_ignored["code"] == "STYLE_NOT_FOUND", res_ignored
    assert "Emphasis" in res_ignored["message"], res_ignored
    assert "Footnote Characters" in res_ignored["message"], res_ignored
    assert "did not keep" in res_ignored["message"], res_ignored
    assert "serve only one" in res_ignored["message"], res_ignored
    assert "not a valid" not in res_ignored["message"], res_ignored
    assert "Did you mean" not in res_ignored["message"], res_ignored
    assert "style_list" in res_ignored["message"], res_ignored
    assert res_ignored["updated_properties"] == [], res_ignored

    # Round-tripping an unset ("") character style must not write the default style or add a custom undo action.
    um = MagicMock()
    um.isLocked.return_value = False
    um.getAllUndoActionTitles.return_value = ()
    doc.getUndoManager.return_value = um
    settings.setPropertyValue.reset_mock()
    settings.getPropertyValue.return_value = ""
    res_rt = tool.execute(ctx, note="footnote", properties={"Prefix": "[", "CharStyleName": ""})
    assert res_rt["status"] == "ok", res_rt
    assert ("CharStyleName", "Footnote Symbol") not in [c.args for c in settings.setPropertyValue.call_args_list]
    um.addUndoAction.assert_not_called()


def test_footnotes_out_of_range_index():
    doc = MagicMock()
    doc.supportsService.return_value = True

    supplier = MagicMock()
    supplier.getCount.return_value = 2
    doc.getFootnotes.return_value = supplier

    ctx = FakeCtx(doc)

    res_edit = FootnotesEdit().execute(ctx, note="footnote", index=5, text="abc")
    assert res_edit["status"] == "error"
    assert "Invalid index 5. The document has 2 footnote(s)." in res_edit["message"]

    res_delete = FootnotesDelete().execute(ctx, note="footnote", index=-1)
    assert res_delete["status"] == "error"
    assert "Invalid index -1. The document has 2 footnote(s)." in res_delete["message"]


def test_footnotes_schema_validation():
    tool = FootnotesEdit()
    ok, message = tool.validate({"note": "footnote", "index": "non_numeric", "text": "abc"})
    assert ok is False
    assert message is not None and "index" in message


def test_footnotes_missing_note_raises():
    import pytest

    tool = FootnotesList()
    ctx = FakeCtx(MagicMock())
    with pytest.raises(KeyError):
        tool.execute(ctx)
