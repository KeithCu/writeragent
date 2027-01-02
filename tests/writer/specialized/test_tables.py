# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The 'tables' specialized domain: list/get/set cells + insert/delete + table_manage_structure.
Fakes implement the minimal XTextTable protocol; no LibreOffice required."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.compound_undo import RollbackFailedError, UndoContextLeakError
from plugin.framework.errors import ToolExecutionError
from tests.testing_utils import DisposedException, FakeUndoManager, FakeUnoEnum


from plugin.writer.specialized.tables import (
    TableDelete,
    TableGetCells,
    TableInsert,
    TableList,
    ManageTableStructure,
    TableMergeCells,
    TableSetCell,
    TableSplitCell,
    _TEXT_CONTENT,
    _cell_content,
    _cell_paragraph_write_texts,
    _hosted_in_band,
    _unknown_cell_message,
)
from plugin.writer.table_redlines import record_table_deletions
from plugin.writer.range_copy import (
    writer_cell_position,
    _writer_table_copy_layout,
)
from tests.writer.table_fakes import FakeBodyText, FakeTable, FakeTables, FakeWriterDoc


# 5×4 table after merge A1:D1: covered B1/C1/D1 drop; D2 remains (20 − 3 = 17).
_MERGED_BANNER_NAMES = ["A1"] + [
    "%s%d" % (col, row) for row in range(2, 6) for col in "ABCD"
]


class FakeTextTableElement:
    def __init__(self, name):
        self._name = name

    def supportsService(self, name):
        return name == "com.sun.star.text.TextTable"

    def getSupportedServiceNames(self):
        return ("com.sun.star.text.TextTable",)

    def getName(self):
        return self._name


class FakeParagraph:
    def __init__(self, text="", portions=None, anchored=()):
        self._text = text
        self._portions = list(portions or [])
        self._anchored = list(anchored)

    def supportsService(self, name):
        return name == "com.sun.star.text.Paragraph"

    def getSupportedServiceNames(self):
        return ("com.sun.star.text.Paragraph",)

    def getString(self):
        return self._text

    def setString(self, value):
        self._text = value
        self._portions = []

    def createEnumeration(self):
        if self._portions:
            return FakeUnoEnum(list(self._portions))
        if self._text:
            return FakeUnoEnum([FakePortion(TextPortionType="Text", Text=self._text)])
        return FakeUnoEnum([])

    def createContentEnumeration(self, service):
        return FakeUnoEnum(list(self._anchored))

    def getStart(self):
        return None

    def getEnd(self):
        return None


class FakePortion:
    def __init__(self, **props):
        self._props = props

    def getPropertyValue(self, key):
        if key not in self._props:
            raise RuntimeError(key)
        return self._props[key]

    def getString(self):
        return str(self._props.get("Text", "") or "")


class FakeTextFrame:
    def __init__(self, elements):
        self._elements = list(elements)

    def supportsService(self, name):
        return name == "com.sun.star.text.TextFrame"

    def getSupportedServiceNames(self):
        return ("com.sun.star.text.TextFrame",)

    def getText(self):
        return SimpleNamespace(createEnumeration=lambda: FakeUnoEnum(list(self._elements)))


class FakeParentTable(FakeTable):
    def __init__(self, rows, cols, cells=None, nested_by_cell=None, name="Parent", cell_names=None):
        super().__init__(rows, cols, cells=cells, name=name, cell_names=cell_names)
        self._nested_by_cell = nested_by_cell or {}
        self.cell_inserts = []
        self.cell_removes = []

    def getCellByName(self, name):
        cell = super().getCellByName(name)
        elements = self._nested_by_cell.get(name, [])
        cell.createEnumeration = lambda: FakeUnoEnum(list(elements))
        cell.getEnd = lambda: "CELL_END"
        cell.getStart = lambda: "CELL_START"

        def insertTextContent(cursor, table, absorb):
            self.cell_inserts.append((name, cursor, table, absorb))
            nested_name = ""
            try:
                nested_name = str(table.getName() or "")
            except Exception:
                nested_name = ""
            if nested_name:
                self._nested_by_cell.setdefault(name, []).append(FakeTextTableElement(nested_name))

        def insertString(cursor, text, absorb):
            self._nested_by_cell.setdefault(name, []).insert(0, FakeParagraph(text))

        def removeTextContent(table):
            self.cell_removes.append((name, table))
            nested_name = ""
            try:
                nested_name = str(table.getName() or "")
            except Exception:
                nested_name = ""
            hosted = self._nested_by_cell.get(name, [])
            self._nested_by_cell[name] = [el for el in hosted if el.getName() != nested_name]

        cell.insertTextContent = insertTextContent
        cell.insertString = insertString
        cell.removeTextContent = removeTextContent
        return cell


def _ctx(tables):
    undo_mgr = FakeUndoManager()
    doc = SimpleNamespace(
        getTextTables=lambda: FakeTables(tables),
        getTextFields=lambda: SimpleNamespace(createEnumeration=lambda: FakeUnoEnum([]), refresh=lambda: None),
        getTextSections=lambda: SimpleNamespace(hasElements=lambda: False),
        getRedlines=lambda: SimpleNamespace(getCount=lambda: 0, createEnumeration=lambda: FakeUnoEnum([])),
        getUndoManager=lambda: undo_mgr,
        getCurrentController=lambda: SimpleNamespace(getPropertyValue=lambda _p: 1),
    )
    return SimpleNamespace(doc=doc)


# ---- list / get -------------------------------------------------------------


def test_get_table_cells_optional_cell_one_address():
    t = FakeTable(
        5,
        1,
        cells={"A1": "Title", "D2": "Telèfon responsable"},
        cell_names=_MERGED_BANNER_NAMES,
    )
    res = TableGetCells().execute(_ctx({"T": t}), name="T", cell="D2")
    assert res["status"] == "ok"
    assert res["cell"] == "D2"
    assert res["cells"] == {"D2": "Telèfon responsable"}
    assert res["cell_names"] == ["D2"]
    assert "matrix" not in res
    missing = TableGetCells().execute(_ctx({"T": t}), name="T", cell="B1")
    assert missing["status"] == "error" and "Its cells are:" in missing["message"]
    assert "D2" in missing["message"]


def test_nesting_top_level_table_does_not_walk_other_tables():
    body = FakeBodyText()
    target = FakeTable(2, 2, cells={"A1": "val"}, name="T", anchor_text=body)
    called = []

    def explode(name):
        called.append(name)
        raise AssertionError("unexpected cell scan")

    exploding = FakeTable(2, 2, name="Other")
    exploding.getCellByName = explode
    doc = SimpleNamespace(
        getTextTables=lambda: FakeTables({"T": target, "Other": exploding}),
        getText=lambda: body,
    )
    ctx = SimpleNamespace(doc=doc)
    res = TableGetCells().execute(ctx, name="T", cell="A1")
    assert res["status"] == "ok"
    assert res["cells"] == {"A1": "val"}
    assert res["nesting"]["is_nested"] is False
    assert called == []


def test_delete_top_level_table_nesting_lookup_does_not_walk_other_tables():
    """The formula scan is stubbed because it reads every table by design."""
    body = FakeBodyText()
    target = FakeTable(2, 2, name="T", anchor_text=body)
    called = []

    def explode(name):
        called.append(name)
        raise AssertionError("unexpected cell scan")

    exploding = FakeTable(2, 2, name="Other")
    exploding.getCellByName = explode
    doc = FakeWriterDoc({"T": target, "Other": exploding}, body=body)
    ctx = SimpleNamespace(doc=doc)
    with patch("plugin.writer.specialized.tables.prepare_formulas_for_table_delete", return_value=None):
        res = TableDelete().execute(ctx, name="T")
    assert res["status"] == "ok"
    assert res["nesting"]["is_nested"] is False
    assert body.removed == [target]
    assert called == []


def test_get_table_cells_optional_cell_on_host_cell():
    child = FakeTable(1, 1, cells={"A1": "INNER"}, name="Child")
    parent = FakeParentTable(
        2,
        2,
        cells={"B2": "CAPTIONINNER"},
        nested_by_cell={"B2": [FakeParagraph("CAPTION"), FakeTextTableElement("Child")]},
        name="Parent",
    )
    res = TableGetCells().execute(_ctx({"Parent": parent, "Child": child}), name="Parent", cell="B2")
    assert res["status"] == "ok"
    assert res["cells"] == {"B2": "CAPTION"}
    assert res["nested_in_cells"] == {"B2": ["Child"]}
    assert res["cell"] == "B2"


def test_get_table_cells_optional_cell_unreadable_is_error():
    table = FakeTable(2, 2, name="T")

    def fail_b1(name):
        if name == "B1":
            raise RuntimeError("disk error")
        return SimpleNamespace(getString=lambda: "")

    table.getCellByName = fail_b1
    res = TableGetCells().execute(_ctx({"T": table}), name="T", cell="B1")
    assert res["status"] == "error"
    assert "Could not read cell 'B1'" in res["message"]


def test_get_table_cells_reports_table_inside_frame_portion_as_nested():
    """As-character frames hang off paragraph portions, not cell XEnumeration siblings."""
    child = FakeTable(1, 1)
    frame = FakeTextFrame([FakeTextTableElement("Child")])
    para = FakeParagraph("", portions=[FakePortion(TextFrame=frame, TextContent=None)])
    parent = FakeParentTable(2, 2, nested_by_cell={"B2": [para]})
    res = TableGetCells().execute(_ctx({"Parent": parent, "Child": child}), name="Child")
    assert res["nesting"] == {
        "is_nested": True,
        "parent_table": "Parent",
        "parent_cell": "B2",
    }


def test_get_table_cells_reports_table_inside_frame_as_nested():
    child = FakeTable(1, 1)
    parent = FakeParentTable(
        2, 2,
        nested_by_cell={"B2": [FakeTextFrame([FakeTextTableElement("Child")])]},
    )
    res = TableGetCells().execute(_ctx({"Parent": parent, "Child": child}), name="Child")
    assert res["nesting"] == {
        "is_nested": True,
        "parent_table": "Parent",
        "parent_cell": "B2",
    }
    listed = TableList().execute(_ctx({"Parent": parent, "Child": child}))
    by = {t["name"]: t for t in listed["tables"]}
    assert by["Parent"]["nested_in_cells"] == {"B2": ["Child"]}


def test_get_table_cells_triple_nest_reports_direct_parent():
    """A grandchild reports the mid table, not the outer — no ancestry walk."""
    inner = FakeTable(1, 1, cells={"A1": "deep"})
    mid = FakeParentTable(1, 1, nested_by_cell={"A1": [FakeTextTableElement("Inner")]})
    outer = FakeParentTable(2, 2, nested_by_cell={"B2": [FakeTextTableElement("Mid")]})
    ctx = _ctx({"Outer": outer, "Mid": mid, "Inner": inner})
    inner_res = TableGetCells().execute(ctx, name="Inner")
    assert inner_res["nesting"] == {
        "is_nested": True,
        "parent_table": "Mid",
        "parent_cell": "A1",
    }
    mid_res = TableGetCells().execute(ctx, name="Mid")
    assert mid_res["nesting"] == {
        "is_nested": True,
        "parent_table": "Outer",
        "parent_cell": "B2",
    }
    assert mid_res["nested_in_cells"] == {"A1": ["Inner"]}
    outer_res = TableGetCells().execute(ctx, name="Outer")
    assert outer_res["nesting"]["is_nested"] is False
    assert outer_res["nested_in_cells"] == {"B2": ["Mid"]}


def test_get_table_cells_unknown_table_lists_names():
    res = TableGetCells().execute(_ctx({"Real": FakeTable(1, 1)}), name="Ghost")
    assert res["status"] == "error" and "Real" in res["message"]


# ---- set cell ---------------------------------------------------------------


def test_cell_paragraph_write_texts_keeps_line_breaks_inside_paragraphs():
    """A ``\\n`` in the new text fills a paragraph's current line breaks before it starts a new paragraph."""

    assert _cell_paragraph_write_texts(
        ["Cover Page\nfor the NDA"], "Cover Page\nfor the NDA v2"
    ) == ["Cover Page\nfor the NDA v2"]
    assert _cell_paragraph_write_texts(
        ["Name:\n\nTitle:\nx", "Date:"], "Name: Ann\n\nTitle:\nx\nDate: May 1"
    ) == ["Name: Ann\n\nTitle:\nx", "Date: May 1"]
    assert _cell_paragraph_write_texts(["One\ntwo"], "One\ntwo\nthree") == [
        "One\ntwo",
        "three",
    ]
    assert _cell_paragraph_write_texts(["One\ntwo", "three"], "One") == ["One"]
    assert _cell_paragraph_write_texts(["One", "two"], "One\ntwo B") == ["One", "two B"]
    assert _cell_paragraph_write_texts(
        ["Terms", "Net 30 days"],
        "Terms\n\nNet 30 days",
        attach_following_blank_lines=True,
    ) == ["Terms\n", "Net 30 days"]
    assert _cell_paragraph_write_texts(["One\ntwo", "three"], "One\nthree") == [
        "One",
        "three",
    ]
    assert _cell_paragraph_write_texts(
        ["One\ntwo", "mid", "last"], "One\nmid B\nlast"
    ) == ["One", "mid B", "last"]
    assert _cell_paragraph_write_texts(
        ["Cover Page\nfor the NDA", ""], "Cover Page\nfor the NDA v2"
    ) == ["Cover Page\nfor the NDA v2"]
    assert _cell_paragraph_write_texts(
        ["Cover Page\nfor the NDA", ""], "Cover Page\nfor the NDA v2\n"
    ) == ["Cover Page\nfor the NDA v2", ""]
    assert _cell_paragraph_write_texts(
        ["Name:\nTitle:", "Date:\n"], "Name: Ann\nTitle:\nDate:"
    ) == ["Name: Ann\nTitle:", "Date:"]
    assert _cell_paragraph_write_texts(
        ["One\ntwo", "", "three"], "One\n\nthree"
    ) == ["One", "", "three"]


def test_set_table_cell_host_rewrites_existing_paragraphs():
    from unittest.mock import patch
    from plugin.writer import write_report

    para = FakeParagraph("old-caption")
    child = FakeTable(1, 1, name="Child")
    parent = FakeParentTable(
        2, 2,
        nested_by_cell={"B2": [para, FakeTextTableElement("Child")]},
        name="Parent",
    )
    orig_get_cell = parent.getCellByName

    def _get_cell_with_cursor(name):
        cell = orig_get_cell(name)
        cell.createTextCursorByRange = lambda _r: SimpleNamespace(
            gotoRange=lambda _end, _expand: None,
            para=para,
        )
        return cell

    parent.getCellByName = _get_cell_with_cursor

    def _fake_preserve(_session, _doc, span, new_text, _review, *, allow_host_cell=False):
        span.para.setString(new_text)
        return write_report.FORMATTING_KEPT

    ctx = _ctx({"Parent": parent, "Child": child})
    with patch("plugin.writer.specialized.tables.record_preserve_replace", _fake_preserve):
        res = TableSetCell().execute(ctx, name="Parent", cell="B2", text="new-caption")
    assert res["status"] == "ok", res
    assert res["old_text"] == "old-caption" and res["new_text"] == "new-caption"
    assert res["nested_tables"] == ["Child"]
    assert para.getString() == "new-caption"
    assert parent._nested_by_cell["B2"][-1].getName() == "Child"


def test_set_cell_keeps_nested_table_in_frame():
    parent = FakeParentTable(
        2, 2,
        cells={"B2": "host"},
        nested_by_cell={"B2": [FakeTextFrame([FakeTextTableElement("Child")])]},
    )
    res = TableSetCell().execute(
        _ctx({"Parent": parent, "Child": FakeTable(1, 1)}), name="Parent", cell="B2", text="caption"
    )
    assert res["status"] == "ok", res
    assert res["nested_tables"] == ["Child"]
    # Frame stays; a caption paragraph is inserted at the start.
    assert any(isinstance(el, FakeTextFrame) for el in parent._nested_by_cell["B2"])


def test_set_table_cell_out_of_bounds_lists_real_names():
    res = TableSetCell().execute(_ctx({"T": FakeTable(2, 2)}), name="T", cell="Z9", text="x")
    assert res["status"] == "error" and "Its cells are:" in res["message"] and "A1" in res["message"]


def test_set_table_cell_uno_failure_returns_clean_error():
    """A non-ValueError UNO failure BEFORE cell resolution reaches execute_safe as itself."""
    def boom():
        raise RuntimeError("uno exploded")
    ctx = SimpleNamespace(doc=SimpleNamespace(getTextTables=boom))
    res = TableSetCell().execute_safe(ctx, name="T", cell="A1", text="x")
    assert res["status"] == "error" and "uno exploded" in res["message"]


def test_resolve_cell_name_never_blind_uppercases():
    """Writer names columns A..Z then LOWERCASE a..z: on a wide table 'a1' and 'A1' are DIFFERENT
    cells. An exact lowercase name must be used as-is, never rewritten to uppercase."""
    from plugin.writer.specialized.tables import _resolve_cell_name

    assert _resolve_cell_name("a1", ["A1", "a1"]) == "a1"
    assert _resolve_cell_name("b2", ["B2"]) == "B2"


def test_writer_cell_position_matches_get_cell_position():
    """A, Z, a, AA — Writer base 52, not spreadsheet parse_a1."""
    from plugin.draw.tables import parse_a1

    assert writer_cell_position("A1") == (0, 0)
    assert writer_cell_position("Z1") == (25, 0)
    assert writer_cell_position("a1") == (26, 0)
    assert writer_cell_position("AA1") == (52, 0)
    assert writer_cell_position("D2") == (3, 1)
    assert writer_cell_position("A10") == (0, 9)
    # o3tl::toInt32 stops at the first non-digit: split cell A1.1.1 is row 0.
    assert writer_cell_position("A1.1.1") == (0, 0)
    assert writer_cell_position("D2.1") == (3, 1)
    assert parse_a1("AA1") == (26, 0)
    assert parse_a1("a1") == (0, 0)
    assert writer_cell_position("") is None
    assert writer_cell_position("1A") is None


def test_unknown_cell_message_shared_sample():
    names = ["A1", "A2", "B2", "C2", "D2", "A3", "B3", "C3", "D3"]
    msg = _unknown_cell_message("B1", "T", names)
    assert "Its cells are:" in msg and "A1" in msg and "D3" in msg


def test_writer_table_copy_layout_ignores_split_suffix_for_size():
    """A1.1.1 is the same band as A1 — dest must not grow from the suffix."""
    t = FakeTable(5, 1, cell_names=_MERGED_BANNER_NAMES + ["A1.1.1"])
    dest_rows, dest_cols, names = _writer_table_copy_layout(t)
    assert dest_rows == 5 and dest_cols == 4
    assert "A1.1.1" in names


def test_hosted_in_band_scans_named_cells_not_range_cols():
    """Banner row separators are [] so column 0 spans the whole table and hosts D2's nested table."""
    parent = FakeParentTable(
        5,
        1,
        cell_names=_MERGED_BANNER_NAMES,
        nested_by_cell={"D2": [FakeTextTableElement("Child")]},
    )
    assert _hosted_in_band(parent, "row", 1) == ["Child"]
    assert _hosted_in_band(parent, "row", 0) == []
    assert _hosted_in_band(parent, "column", 0) == ["Child"]


def test_hosted_in_band_sees_nest_in_split_cell_name():
    """Row band includes split cell A1.1.1; column band refuses split-cell tables."""
    parent = FakeParentTable(
        2,
        2,
        cell_names=["A1", "A1.1.1", "B1", "A2", "B2"],
        nested_by_cell={"A1.1.1": [FakeTextTableElement("Child")]},
    )
    assert _hosted_in_band(parent, "row", 0) == ["Child"]
    with pytest.raises(ValueError, match="split cells"):
        _hosted_in_band(parent, "column", 0)
    assert _hosted_in_band(parent, "row", 1) == []


def test_hosted_in_band_raises_on_a_failed_read() -> None:
    """A failed getCellNames raises immediately so callers fail closed."""
    from unittest.mock import MagicMock

    table = MagicMock()
    table.getCellNames.side_effect = RuntimeError("bridge")
    with pytest.raises(RuntimeError, match="bridge"):
        _hosted_in_band(table, "row", 0)


def test_delete_last_column_guard():
    t = FakeTable(2, 1)
    res = ManageTableStructure().execute(
        _ctx({"T": t}), action="delete", axis="column", name="T", index=0
    )
    assert res["status"] == "error" and "last column" in res["message"]
    assert "table_delete" in res["message"]


@pytest.mark.parametrize(
    ("rows", "cols", "cell_names", "nested_factory", "check_other_row"),
    [
        # The other row has no nested table — delete still works.
        pytest.param(2, 2, None, lambda: {"B2": [FakeTextTableElement("Child")]}, True, id="direct_cell"),
        # cols=1 after A1:D1 merge; a nest in D2 must still refuse delete of that row.
        pytest.param(5, 1, _MERGED_BANNER_NAMES, lambda: {"D2": [FakeTextTableElement("Child")]}, False, id="merged_d2"),
        pytest.param(2, 2, None, lambda: {"B2": [FakeTextFrame([FakeTextTableElement("Child")])]}, False, id="in_frame"),
    ],
)
def test_delete_row_refuses_nested_host(rows, cols, cell_names, nested_factory, check_other_row):
    """removeByIndex on the host row would destroy the nested table."""
    parent = FakeParentTable(rows, cols, cell_names=cell_names, nested_by_cell=nested_factory())
    ctx = _ctx({"Parent": parent, "Child": FakeTable(1, 1)})
    tool = ManageTableStructure()
    res = tool.execute(ctx, action="delete", axis="row", name="Parent", index=1)
    assert res["status"] == "error" and "Child" in res["message"]
    assert "table_delete" in res["message"]
    assert parent._rows.n == rows
    if check_other_row:
        ok = tool.execute(ctx, action="delete", axis="row", name="Parent", index=0)
        assert ok["status"] == "ok" and parent._rows.n == rows - 1


def test_insert_row_unaffected_by_nested_table():
    parent = FakeParentTable(2, 2, nested_by_cell={"B2": [FakeTextTableElement("Child")]})
    child = FakeTable(1, 1)
    res = ManageTableStructure().execute(
        _ctx({"Parent": parent, "Child": child}),
        action="insert", axis="row", name="Parent", index=2,
    )
    assert res["status"] == "ok" and res["rows"] == 3


# ---- rows / columns ---------------------------------------------------------

def test_insert_row_appends_and_within_bounds():
    t = FakeTable(2, 2)
    ctx = _ctx({"T": t})
    tool = ManageTableStructure()
    res = tool.execute(ctx, action="insert", axis="row", name="T", index=2)
    assert res["status"] == "ok" and res["rows"] == 3 and res["cols"] == 2
    assert t._rows.inserts[-1] == (2, 1)
    assert tool.execute(ctx, action="insert", axis="row", name="T", index=99)["status"] == "error"


def test_delete_row_bounds_and_last_row_guard():
    t = FakeTable(2, 2)
    ctx = _ctx({"T": t})
    tool = ManageTableStructure()
    res = tool.execute(ctx, action="delete", axis="row", name="T", index=1)
    assert res["status"] == "ok" and res["rows"] == 1 and res["cols"] == 2
    assert t._rows.removes[-1] == (1, 1)
    # now 1 row left -> deleting it is refused
    res = tool.execute(ctx, action="delete", axis="row", name="T", index=0)
    assert res["status"] == "error" and "last row" in res["message"]
    assert "table_delete" in res["message"]


def test_delete_row_out_of_range():
    res = ManageTableStructure().execute(
        _ctx({"T": FakeTable(3, 2)}), action="delete", axis="row", name="T", index=5
    )
    assert res["status"] == "error"


def test_column_ops():
    t = FakeTable(2, 3)
    ctx = _ctx({"T": t})
    tool = ManageTableStructure()
    res = tool.execute(ctx, action="insert", axis="column", name="T", index=1)
    assert res["status"] == "ok" and res["rows"] == 2 and res["cols"] == 4
    assert t._cols.inserts[-1] == (1, 1)
    res = tool.execute(ctx, action="delete", axis="column", name="T", index=0)
    assert res["status"] == "ok" and res["rows"] == 2 and res["cols"] == 3
    assert t._cols.removes[-1] == (0, 1)


def test_negative_index_errors():
    ctx = _ctx({"T": FakeTable(2, 2)})
    tool = ManageTableStructure()
    res = tool.execute(ctx, action="insert", axis="row", name="T", index=-1)
    assert res["status"] == "error" and "non-negative" in res["message"]
    res = tool.execute(ctx, action="delete", axis="column", name="T", index=-2)
    assert res["status"] == "error" and "non-negative" in res["message"]


def test_non_integer_index_errors():
    tool = ManageTableStructure()
    ok, err = tool.validate({"action": "insert", "axis": "row", "index": "two"})
    assert ok is False
    assert err is not None and "Invalid type for index" in err and "integer" in err


# ---- insert / delete --------------------------------------------------------


def test_table_insert_parent_xor_cell_errors():
    parent = FakeParentTable(2, 2, name="Parent")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"Parent": parent}))
    tool = TableInsert()
    only_parent = tool.execute(ctx, rows=1, columns=1, parent="Parent")
    assert only_parent["status"] == "error" and "cell" in only_parent["message"]
    only_cell = tool.execute(ctx, rows=1, columns=1, cell="B2")
    assert only_cell["status"] == "error" and "parent" in only_cell["message"]

def test_table_insert_with_data_validates_dimensions():
    doc = FakeWriterDoc({})
    tool = TableInsert()
    # Too many rows in data
    res_rows = tool.execute(SimpleNamespace(doc=doc), rows=1, columns=2, data=[["A", "B"], ["C", "D"]])
    assert res_rows["status"] == "error" and "table only has 1" in res_rows["message"]
    # Too many columns in data
    res_cols = tool.execute(SimpleNamespace(doc=doc), rows=2, columns=1, data=[["A", "B"]])
    assert res_cols["status"] == "error" and "table only has 1" in res_cols["message"]


def test_table_insert_unknown_parent_or_cell():
    parent = FakeParentTable(2, 2, name="Parent")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"Parent": parent}))
    tool = TableInsert()
    ghost = tool.execute(ctx, rows=1, columns=1, parent="Ghost", cell="A1")
    assert ghost["status"] == "error" and "Ghost" in ghost["message"]
    bad_cell = tool.execute(ctx, rows=1, columns=1, parent="Parent", cell="Z9")
    assert bad_cell["status"] == "error" and "Its cells are:" in bad_cell["message"]


class _FakeRange:
    def __init__(self, text_val, start, end=None):
        self.text_val = text_val
        self.start = start
        self.end = start if end is None else end

    def getStart(self):
        return _FakeRange(self.text_val, self.start, self.start)

    def getText(self):
        return SimpleNamespace(
            createTextCursorByRange=lambda _rng: SimpleNamespace(getPropertyValue=lambda _prop: None),
        )


class _FakeModelCursor:
    def __init__(self, text_val, pos, style="Heading 1"):
        self._text = text_val
        self._pos = pos
        self._sel_start = pos
        self.props = {"ParaStyleName": style}

    def isStartOfParagraph(self):
        return self._pos == 0

    def isEndOfParagraph(self):
        return self._pos == len(self._text)

    def goLeft(self, count, expand):
        if self._pos < count:
            return False
        self._pos -= count
        if not expand:
            self._sel_start = self._pos
        return True

    def getString(self):
        return self._text[self._pos : self._sel_start]

    def getPropertyValue(self, prop):
        return self.props.get(prop)

    def setPropertyValue(self, prop, val):
        self.props[prop] = val


def _make_cursor_body(text_val, style="Heading 1"):
    body = FakeBodyText()
    body.control_chars = []
    body.createTextCursorByRange = lambda rng: _FakeModelCursor(rng.text_val, rng.start, style=style)
    body.insertControlCharacter = lambda cur, char, absorb: body.control_chars.append((cur, char, absorb))
    return body


def _fake_styles(follow_map):
    return SimpleNamespace(
        getByName=lambda _family: SimpleNamespace(
            getByName=lambda style: SimpleNamespace(getPropertyValue=lambda _prop: follow_map[style])
        )
    )


def test_table_insert_body_uses_view_cursor_or_end():
    body = _make_cursor_body("Alpha beta")
    view_cursor = _FakeRange("Alpha beta", 6)
    doc = FakeWriterDoc({}, body=body, view_cursor=view_cursor)
    res = TableInsert().execute(SimpleNamespace(doc=doc, selection_pin=None), rows=1, columns=1)
    assert res["status"] == "ok"
    assert res["nesting"]["is_nested"] is False
    assert doc._body.inserts[-1][0] is view_cursor
    doc_no_view = FakeWriterDoc({}, view_error=RuntimeError("no controller"))
    res_end = TableInsert().execute(SimpleNamespace(doc=doc_no_view, selection_pin=None), rows=1, columns=1)
    assert res_end["status"] == "ok"
    assert doc_no_view._body.inserts[-1][0] == "BODY_END"


@pytest.mark.parametrize(
    ("text_val", "start", "end", "appends", "moved"),
    [
        ("qxu", 3, 3, True, False),
        ("alpha qxu xzu", 8, 8, True, True),
        ("cafe\u0301", 5, 5, True, False),
        ("Alpha b", 7, 7, True, False),
        ("Alpha beta", 7, 9, True, True),
        ("Alpha beta", 6, 6, False, False),
        ("Alpha beta", 6, 10, False, False),
        ("After.", 6, 6, False, False),
        ("Tail", 0, 0, False, False),
        ("", 0, 0, False, False),
    ],
)
def test_table_insert_appends_paragraph_only_after_word_char(text_val, start, end, appends, moved):
    from com.sun.star.text.ControlCharacter import APPEND_PARAGRAPH

    body = _make_cursor_body(text_val, style="Heading 1")
    view_cursor = _FakeRange(text_val, start, end)
    record_changes = {"on": True}
    doc = FakeWriterDoc({}, body=body, view_cursor=view_cursor)
    doc.getPropertyValue = lambda prop: record_changes["on"] if prop == "RecordChanges" else None
    doc.setPropertyValue = lambda prop, val: record_changes.__setitem__("on", val) if prop == "RecordChanges" else None
    doc.getStyleFamilies = lambda: _fake_styles({"Heading 1": "Text body"})

    res = TableInsert().execute(SimpleNamespace(doc=doc, selection_pin=None), rows=2, columns=2)
    assert res["status"] == "ok", res
    inserted_target = body.inserts[-1][0]
    if appends:
        assert len(body.control_chars) == 1
        appended_cur, char, absorb = body.control_chars[0]
        assert char == APPEND_PARAGRAPH
        assert absorb is False
        assert inserted_target is appended_cur
        assert appended_cur.props["ParaStyleName"] == "Text body"
    else:
        assert body.control_chars == []
        assert inserted_target is view_cursor
    assert bool(res.get("snapped_to_paragraph")) is moved
    assert record_changes["on"] is True


def test_table_delete_unknown_name_lists_open_tables():
    res = TableDelete().execute(SimpleNamespace(doc=FakeWriterDoc({"Real": FakeTable(1, 1, name="Real")})), name="Ghost")
    assert res["status"] == "error" and "Real" in res["message"]


def test_table_delete_requires_name():
    res = TableDelete().execute(SimpleNamespace(doc=FakeWriterDoc({})), name="")
    assert res["status"] == "error" and "name is required" in res["message"]


# ---- table_delete under change tracking --------------------------------------
# With tracking on (review mode records every agent edit), table_delete
# records redlines rather than silently removing the table via removeTextContent.

class _TrackingCell:
    def __init__(self, table, cells, name):
        self._table, self._cells, self._name = table, cells, name

    def getString(self):
        return self._cells.get(self._name, "")

    def getPropertyValue(self, prop):
        if prop == "RowSpan":
            return self._table._row_spans.get(self._name, 1)
        if prop == "IsProtected":
            return self._name in self._table._protected
        return None

    def getEnd(self):
        return SimpleNamespace(_table=self._table, _cell_name=self._name)

    def createEnumeration(self):
        text = self.getString()
        if not text:
            return FakeUnoEnum([])
        return FakeUnoEnum([FakeParagraph(text)])

    def createTextCursor(self):
        cells, name = self._cells, self._name
        cursor = SimpleNamespace()
        cursor.gotoStart = lambda expand: None
        cursor.goRight = lambda count, expand: None
        cursor.setString = lambda v: cells.__setitem__(name, v)
        return cursor


class _TrackingTable(FakeTable):
    def getCellByName(self, name):
        return _TrackingCell(self, self._cells, name)


class _TrackingDoc(FakeWriterDoc):
    """RecordChanges on; .uno:DeleteTable behaves like Writer 26.2 (see tables.py)."""

    def __init__(self, tables, *, redlines_per_delete=1, keep_table=True, caret_lands=True):
        super().__init__(tables)
        self.redlines = 0
        self.dispatched = []
        self.selected = []
        self._redlines_per_delete = redlines_per_delete
        self._keep_table = keep_table
        self._caret_lands = caret_lands
        self._vc_table = None
        self._vc_cell_name = None
        self.previous_selection = object()

    def getPropertyValue(self, name):
        assert name == "RecordChanges"
        return True

    def getRedlines(self):
        items = [SimpleNamespace(getPropertyValue=lambda k: "Delete") for _ in range(self.redlines)]
        return SimpleNamespace(
            getCount=lambda: self.redlines,
            createEnumeration=lambda: FakeUnoEnum(items),
        )

    def _select(self, target):
        self.selected.append(target)
        if self._caret_lands and hasattr(target, "_table") and hasattr(target, "_cell_name"):
            self._vc_table = target._table
            self._vc_cell_name = target._cell_name

    def _get_view_cursor(self):
        if self._vc_table is None or self._vc_cell_name is None:
            return SimpleNamespace(TextTable=None, Cell=None)
        return SimpleNamespace(
            TextTable=self._vc_table,
            Cell=SimpleNamespace(CellName=self._vc_cell_name),
        )

    def getCurrentController(self):
        return SimpleNamespace(
            getSelection=lambda: self.previous_selection,
            select=self._select,
            getViewCursor=self._get_view_cursor,
            getFrame=lambda: "frame",
        )

    def dispatch(self, command):
        self.dispatched.append(command)
        table = self._vc_table
        # Writer anchors each empty row with U+200D but records no redline for it.
        for name in table.getCellNames():
            if name.startswith("A") and not table._cells.get(name):
                table._cells[name] = "‍"
        self.redlines += self._redlines_per_delete
        if not self._keep_table:
            self._tables_map.pop(table.getName(), None)


def _uno_ctx_for(doc):
    helper = SimpleNamespace(executeDispatch=lambda frame, cmd, target, flags, args: doc.dispatch(cmd))
    smgr = SimpleNamespace(createInstanceWithContext=lambda name, ctx: helper)
    return SimpleNamespace(ServiceManager=smgr)


def test_tracked_delete_marks_the_empty_row_anchor_too():
    """An empty row got only an unrecorded U+200D: accepting left that row behind."""
    table = _TrackingTable(3, 1, cells={"A1": "Item", "A3": "Custas"}, name="T")
    doc = _TrackingDoc({"T": table})
    TableDelete().execute(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert table._cells["A2"] == "", "the anchor is deleted with tracking on, so its row has a redline"
    assert table._cells["A1"] == "Item", "cells that had text are left to the tracked delete"


def test_tracked_delete_fails_closed_when_nothing_was_recorded():
    table = _TrackingTable(1, 1, cells={"A1": "Item"}, name="T")
    doc = _TrackingDoc({"T": table}, redlines_per_delete=0)
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res["status"] == "error" and "left in place" in res["message"]
    assert res["code"] == "TABLE_DELETE_NOT_TRACKABLE"


def test_tracked_delete_failed_rollback_reports_rollback_failed():
    table = _TrackingTable(1, 1, cells={"A1": "Item"}, name="T")
    doc = _TrackingDoc({"T": table}, redlines_per_delete=0)
    um = FakeUndoManager(undo_error=RuntimeError("undo broke"))
    doc.getUndoManager = lambda: um
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res["status"] == "error"
    assert res["code"] == "ROLLBACK_FAILED"
    assert "undo broke" in res["message"]
    assert "left in place" in res["message"]


def test_tracked_delete_clean_rollback_keeps_refusal():
    table = _TrackingTable(1, 1, cells={"A1": "Item"}, name="T")
    doc = _TrackingDoc({"T": table}, redlines_per_delete=0)
    um = FakeUndoManager()
    doc.getUndoManager = lambda: um
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res["status"] == "error"
    assert res["code"] == "TABLE_DELETE_NOT_TRACKABLE"
    assert um.undone == 1


def test_tracked_delete_reports_an_untracked_removal():
    table = _TrackingTable(1, 1, cells={"A1": "Item"}, name="T")
    doc = _TrackingDoc({"T": table}, redlines_per_delete=0, keep_table=False)
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res["status"] == "error" and "no tracked change" in res["message"]


def test_tracked_delete_restores_selection_when_dispatch_fails():
    def fail_dispatch(name, ctx):
        raise RuntimeError("no dispatch")

    failing_uno_ctx = SimpleNamespace(
        ServiceManager=SimpleNamespace(createInstanceWithContext=fail_dispatch)
    )
    table = _TrackingTable(2, 2, cells={"A1": "Item"}, name="T", anchor_text=FakeBodyText())
    doc = _TrackingDoc({"T": table})
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=failing_uno_ctx), name="T")
    assert res["status"] == "error"
    assert "no dispatch" in res["message"]
    assert doc.selected[-1] is doc.previous_selection


def test_tracked_delete_fails_closed_when_anchor_cleanup_records_nothing():
    table = _TrackingTable(2, 1, cells={"A1": "Item"}, name="T")
    doc = _TrackingDoc({"T": table}, redlines_per_delete=0)
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res["status"] == "error"
    assert "left in place" in res["message"]


def test_tracked_delete_caret_did_not_land_refuses_without_dispatch():
    table = _TrackingTable(2, 2, cells={"A1": "Item", "A2": "Other"}, name="T")
    doc = _TrackingDoc({"T": table}, caret_lands=False)
    res_table = TableDelete().execute_safe(SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), name="T")
    assert res_table["status"] == "error"
    assert res_table["code"] == "TABLE_DELETE_NOT_TRACKABLE"
    assert doc.dispatched == []

    res_row = ManageTableStructure().execute_safe(
        SimpleNamespace(doc=doc, ctx=_uno_ctx_for(doc)), action="delete", axis="row", name="T", index=0
    )
    assert res_row["status"] == "error"
    assert res_row["code"] == "TABLE_DELETE_NOT_TRACKABLE"
    assert doc.dispatched == []


def test_record_table_deletions_accepts_a_bare_context():
    session = SimpleNamespace(record_mutation=lambda fn: fn())
    ctx = SimpleNamespace()
    body = FakeBodyText()
    table = FakeTable(2, 2, name="T", anchor_text=body)
    doc = FakeWriterDoc({"T": table}, body=body)
    res = record_table_deletions(session, doc, ctx, [(table, "T")])
    assert res is False
    assert body.removed == [table]


def test_record_table_deletions_removes_nested_via_body_text():
    body = FakeBodyText()
    child = FakeTable(1, 1, name="Child")  # getAnchor raises
    parent = FakeParentTable(
        2, 2, nested_by_cell={"B2": [FakeTextTableElement("Child")]}, name="Parent"
    )
    orig_remove = body.removeTextContent

    def body_remove(t):
        orig_remove(t)
        if t is parent:
            parent._nested_by_cell.clear()

    body.removeTextContent = body_remove

    doc = FakeWriterDoc({"Parent": parent, "Child": child}, body=body)
    session = SimpleNamespace(record_mutation=lambda fn: fn())
    ctx = SimpleNamespace()
    res = record_table_deletions(session, doc, ctx, [(parent, "Parent"), (child, "Child")])
    assert res is False
    assert body.removed == [parent, child]
    assert parent.cell_removes == []


def test_table_insert_rejects_non_integer_dims_and_non_list_data():
    tool = TableInsert()
    ok, err = tool.validate({"rows": [1], "columns": 2})
    assert ok is False
    assert err is not None and "Invalid type for rows" in err and "integer" in err
    res = tool.execute_safe(SimpleNamespace(doc=FakeWriterDoc({})), rows=[1], columns=2)
    assert res["status"] == "error"
    ok_data, err_data = tool.validate({"rows": 2, "columns": 2, "data": "ab"})
    assert ok_data is False
    assert err_data is not None and "Invalid type for data" in err_data and "array" in err_data


def test_table_set_cell_non_string_cell():
    tool = TableSetCell()
    ok, err = tool.validate({"name": "T", "cell": 123, "text": "new"})
    assert ok is False
    assert err is not None and "cell" in err


def test_table_insert_draw_non_numeric_rows_columns():
    """Bug 2: TableInsert schema rejects non-integer rows/columns, and Draw table dims < 1 are rejected."""
    from unittest.mock import MagicMock
    from plugin.draw.tables import insert_draw_table

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s in ("com.sun.star.drawing.DrawingDocument", "com.sun.star.presentation.PresentationDocument")
    ctx = SimpleNamespace(doc=doc, active_page_index=0)

    tool = TableInsert()
    ok, err = tool.validate({"rows": "invalid", "columns": 2})
    assert ok is False
    assert err and "integer" in err

    with pytest.raises(ToolExecutionError) as exc_info:
        insert_draw_table(ctx, rows=0, columns=2)
    assert "at least 1" in exc_info.value.message
    assert exc_info.value.code == "TOOL_EXECUTION_ERROR"

    res_exec = tool.execute(ctx, rows=0, columns=2)
    assert res_exec["status"] == "error"
    assert "at least 1" in res_exec["message"]
    assert res_exec["code"] == "TOOL_EXECUTION_ERROR"


def test_table_get_cells_cell_read_error_skipped_and_disposal_reraised():
    """Bug 3: TableGetCells skips failing cell on read failure, and re-raises disposal."""
    from unittest.mock import MagicMock

    table = FakeTable(1, 2, cells={"A1": "ok"})
    table._explicit_names = ["A1", "B1"]
    orig_get_cell = table.getCellByName

    def mock_get_cell(name):
        if name == "B1":
            raise RuntimeError("cell read error")
        return orig_get_cell(name)

    table.getCellByName = mock_get_cell

    doc = FakeWriterDoc({"T": table})
    ctx = SimpleNamespace(doc=doc)

    res = TableGetCells().execute(ctx, name="T")
    assert res["status"] == "ok"
    assert "A1" in res["cells"]
    assert "B1" not in res["cells"]

    disposed_table = FakeTable(1, 1)
    disposed_table.getCellByName = MagicMock(side_effect=DisposedException("object disposed"))
    with pytest.raises(DisposedException):
        TableGetCells().execute(SimpleNamespace(doc=FakeWriterDoc({"T": disposed_table})), name="T")


def test_table_list_skips_bad_table_and_reraises_disposal():
    """Bug 4: TableList skips corrupt table that fails _dims, and re-raises disposal."""
    from unittest.mock import MagicMock

    good = FakeTable(2, 2)
    bad = MagicMock()
    bad.getRows.side_effect = RuntimeError("corrupted table rows")

    doc = FakeWriterDoc({"Good": good, "Bad": bad})
    ctx = SimpleNamespace(doc=doc)

    res = TableList().execute(ctx)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["tables"][0]["name"] == "Good"

    disposed_table = MagicMock()
    disposed_table.getRows.side_effect = DisposedException("disposed document")
    doc_disposed = FakeWriterDoc({"Disposed": disposed_table})
    with pytest.raises(DisposedException):
        TableList().execute(SimpleNamespace(doc=doc_disposed))


def test_resolve_uno_context():
    from plugin.framework.uno_context import resolve_uno_context
    ctx = SimpleNamespace(ctx="CUSTOM_UNO_CTX")
    assert resolve_uno_context(ctx) == "CUSTOM_UNO_CTX"


def test_read_helpers_reraise_disposal():
    from unittest.mock import MagicMock
    from plugin.doc.text_helpers import is_text_table
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.table_nesting import cell_hosted_table_names

    disposed_obj = MagicMock()
    disposed_obj.supportsService.side_effect = DisposedException("disposed")
    with pytest.raises(DocumentDisposedError):
        is_text_table(disposed_obj)

    disposed_cell = MagicMock()
    disposed_cell.createEnumeration.side_effect = DisposedException("disposed")
    with pytest.raises(DocumentDisposedError):
        cell_hosted_table_names(disposed_cell)


@pytest.mark.parametrize("cell_range", ["A1", "A1:B2:C3", ":B2", "A1:A1"])
def test_merge_cells_rejects_malformed_range(cell_range):
    table = FakeTable(2, 2, name="T")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"T": table}))
    res = TableMergeCells().execute(ctx, name="T", cell_range=cell_range)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert table.getRows().getCount() == 2


def test_merge_cells_unknown_corner_lists_cells():
    table = FakeTable(2, 2, name="T")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"T": table}))
    res = TableMergeCells().execute(ctx, name="T", cell_range="A1:Z9")
    assert res["status"] == "error"
    assert "Its cells are" in res["message"]


@pytest.mark.parametrize("parts", [1, 21])
def test_split_cell_parts_out_of_range(parts):
    table = FakeTable(2, 2, name="T")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"T": table}))
    res = TableSplitCell().execute(ctx, name="T", cell="A1", direction="rows", parts=parts)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"


def test_merge_cells_reports_lo_refusal():
    class RefusingCursorTable(FakeTable):
        def createCursorByCellName(self, unused_cell_name):
            return SimpleNamespace(
                gotoCellByName=lambda unused_last, unused_expand: True,
                mergeRange=lambda: False,
            )

    table = RefusingCursorTable(2, 2, name="LegacyTbl")
    ctx = SimpleNamespace(doc=FakeWriterDoc({"LegacyTbl": table}))
    res = TableMergeCells().execute(ctx, name="LegacyTbl", cell_range="A1:B1")
    assert res["status"] == "error"
    assert "LegacyTbl" in res["message"]
    assert "table_set_cell" in res["message"]


@pytest.mark.parametrize(
    ("para", "expected_keyword"),
    [
        pytest.param(FakeParagraph("", portions=[FakePortion(TextPortionType="Frame")]), "frame", id="frame_portion"),
        pytest.param(FakeParagraph("", portions=[FakePortion(TextPortionType="TextField")]), "field", id="field_portion"),
        pytest.param(FakeParagraph("", portions=[FakePortion(TextPortionType="Annotation")]), "comment", id="annotation_portion"),
        pytest.param(FakeParagraph("", portions=[FakePortion(TextPortionType="Bookmark")]), "bookmark", id="bookmark_portion"),
        pytest.param(FakeParagraph("", anchored=[object()]), "frame", id="anchored_content"),
    ],
)
def test_row_delete_refuses_tall_cell_with_hosted_content(para, expected_keyword):
    table = FakeParentTable(3, 3, name="T", nested_by_cell={"B1": [para]})
    table._row_spans = {"B1": 2}
    ctx = _ctx({"T": table})
    res = ManageTableStructure().execute(ctx, action="delete", axis="row", name="T", index=0)
    assert res["status"] == "error"
    assert res["code"] == "ROW_HAS_SPANNING_CELL"
    assert expected_keyword in res["message"]
    assert "table_set_cell cannot move" in res["message"]
    assert table._rows.removes == []


def test_delete_column_merged_first_row_is_not_last_column():
    names = [
        "A1",
        "A2", "B2", "C2", "D2",
        "A3", "B3", "C3", "D3",
        "A4", "B4", "C4", "D4",
    ]
    t = FakeTable(4, 1, cell_names=names, name="T")
    ctx = _ctx({"T": t})
    tool = ManageTableStructure()
    expected_reason = {0: "spans 4 columns", 2: "first row has only 1"}
    for idx in (0, 2):
        res = tool.execute(ctx, action="delete", axis="column", name="T", index=idx)
        assert res["status"] == "error"
        assert res["code"] == "COLUMN_HAS_SPANNING_CELL"
        assert expected_reason[idx] in res["message"]
        assert "table_set_cell" in res["message"]
        assert "parts=" not in res["message"]
        assert "table_delete" not in res["message"]
        assert t._cols.removes == []
    oob = tool.execute(ctx, action="delete", axis="column", name="T", index=9)
    assert oob["status"] == "error"
    assert "out of range" in oob["message"]


def test_cell_content_crlf_empty_paragraphs_is_empty():
    empty_cell = SimpleNamespace(
        getString=lambda: "\r\n",
        createEnumeration=lambda: FakeUnoEnum([FakeParagraph(), FakeParagraph()]),
    )
    assert _cell_content(empty_cell) is None

    non_empty_cell = SimpleNamespace(
        getString=lambda: "\r\nx",
        createEnumeration=lambda: FakeUnoEnum([FakeParagraph(), FakeParagraph("x")]),
    )
    assert _cell_content(non_empty_cell) == _TEXT_CONTENT


def test_nesting_for_reads_parent_text_when_anchor_text_is_none():
    body = FakeBodyText()
    target = FakeTable(1, 1, cells={"A1": "ok"}, name="T", anchor_text=body)

    class ExplodingTable:
        def getCellNames(self):
            raise AssertionError("cell walk should not run")

    doc = SimpleNamespace(
        getTextTables=lambda: FakeTables({"T": target, "Other": ExplodingTable()}),
        getText=lambda: body,
    )
    res = TableGetCells().execute(SimpleNamespace(doc=doc), name="T", cell="A1")
    assert res["status"] == "ok"
    assert res["nesting"] == {"is_nested": False, "parent_table": None, "parent_cell": None}


def test_insert_allows_row_at_0_when_only_b2_is_protected():
    body = FakeBodyText()
    table = FakeTable(2, 2, protected={"B2"}, name="T", anchor_text=body)
    doc = FakeWriterDoc({"T": table}, body=body)
    res = ManageTableStructure().execute(
        SimpleNamespace(doc=doc), action="insert", axis="row", name="T", index=0
    )
    assert res["status"] == "ok"
    assert table.getRows().inserts == [(0, 1)]


def test_band_delete_propagates_rollback_failed_and_undo_leak_without_refresh():
    """RollbackFailedError and UndoContextLeakError propagate out of band delete without running refused-delete refresh."""

    class _ActionUndoManager(FakeUndoManager):
        leave_error: Exception | None = None

        def addUndoAction(self, _action):
            pass

        def getParent(self):
            return None

        def leaveUndoContext(self):
            if self.leave_error is not None:
                raise self.leave_error
            super().leaveUndoContext()

    def _run(case: str) -> int:
        calc = FakeTable(4, 2, name="Calc")
        formula_text = ["sum <B2:B3>"]
        formula_cell = SimpleNamespace(
            CellName="B4",
            getType=lambda: SimpleNamespace(value="FORMULA"),
            getFormula=lambda: formula_text[0],
            setFormula=lambda v: formula_text.__setitem__(0, v),
            getString=lambda: "30",
            getPropertyValue=lambda prop: 1 if prop == "RowSpan" else (False if prop == "IsProtected" else None),
        )
        orig_get_cell = calc.getCellByName
        calc.getCellByName = lambda name: formula_cell if name == "B4" else orig_get_cell(name)

        word_cell = SimpleNamespace(CellName="B4")
        word_table = SimpleNamespace(getName=lambda: "Totals")
        word_field = SimpleNamespace(
            Content="sum (<B2:B3>)",
            supportsService=lambda svc: svc == "com.sun.star.text.TextField.TableFormula",
            getAnchor=lambda: SimpleNamespace(
                getPropertyValue=lambda prop: word_cell if prop == "Cell" else (word_table if prop == "TextTable" else None)
            ),
            getPresentation=lambda _show: "$1,500.50",
        )
        fields = MagicMock()
        fields.createEnumeration.side_effect = lambda: FakeUnoEnum([word_field])

        um = _ActionUndoManager()
        if case == "rollback_failed":
            calc._rows.removeByIndex = lambda _idx, _n: None  # LibreOffice leaves the band in place.
            um.undo_error = RuntimeError("undo raised")
        else:
            um.leave_error = RuntimeError("leaveUndoContext raised")

        settings = SimpleNamespace(FieldAutoUpdate=True)
        rec_state = [False]
        doc = SimpleNamespace(
            getTextTables=lambda: FakeTables({"Calc": calc}),
            getTextFields=lambda: fields,
            getTextSections=lambda: SimpleNamespace(hasElements=lambda: False),
            getUndoManager=lambda: um,
            getCurrentController=lambda: SimpleNamespace(getPropertyValue=lambda _p: 1),
            createInstance=lambda svc: settings if svc == "com.sun.star.document.Settings" else None,
            getPropertyValue=lambda name: rec_state[0] if name == "RecordChanges" else None,
            setPropertyValue=lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None,
        )
        expected = RollbackFailedError if case == "rollback_failed" else UndoContextLeakError
        with pytest.raises(expected):
            ManageTableStructure().execute(
                SimpleNamespace(doc=doc), action="delete", axis="row", name="Calc", index=2
            )
        return fields.refresh.call_count

    assert _run("rollback_failed") == 0
    # On undo leak, the delete already succeeded and refreshed once; the error handler must not refresh again.
    assert _run("undo_leak") == 1


def test_table_structure_tools_warn_on_zeroed_word_totals():
    """Every table-structure tool warns via WordTotalsZeroGuard when FieldAutoUpdate is on, and stays quiet when off or tracked-deleted."""

    class _StructTable(FakeTable):
        def __init__(self, *args, merge_ok=True, split_ok=True, **kwargs):
            super().__init__(*args, **kwargs)
            self._merge_ok = merge_ok
            self._split_ok = split_ok

        def createCursorByCellName(self, cell_name):
            return SimpleNamespace(
                gotoCellByName=lambda _last, _expand: True,
                mergeRange=lambda: self._merge_ok,
                splitRange=lambda _cnt, _horiz: self._split_ok,
                getRangeName=lambda: cell_name,
            )

    def _make_doc(*, auto_update: bool, merge_ok: bool = True, split_ok: bool = True):
        body = FakeBodyText()
        table = _StructTable(3, 3, name="Plain", anchor_text=body, merge_ok=merge_ok, split_ok=split_ok)
        pres = ["$1,500.50"]
        word_cell = SimpleNamespace(CellName="B4")
        word_table = SimpleNamespace(getName=lambda: "Totals")
        word_field = SimpleNamespace(
            Content="sum (<B2:B3>)",
            supportsService=lambda svc: svc == "com.sun.star.text.TextField.TableFormula",
            getAnchor=lambda: SimpleNamespace(
                getPropertyValue=lambda prop: word_cell if prop == "Cell" else (word_table if prop == "TextTable" else None)
            ),
            getPresentation=lambda _show: pres[0],
        )
        fields = MagicMock()
        fields.createEnumeration.side_effect = lambda: FakeUnoEnum([word_field])
        fields.refresh.side_effect = lambda: pres.__setitem__(0, "0")
        settings = SimpleNamespace(FieldAutoUpdate=auto_update)
        doc = FakeWriterDoc({"Plain": table}, body=body)
        orig_create = doc.createInstance
        doc.createInstance = lambda svc: settings if svc == "com.sun.star.document.Settings" else orig_create(svc)
        doc.getTextFields = lambda: fields
        doc.getCurrentController = lambda: SimpleNamespace(
            getViewCursor=lambda: None,
            getPropertyValue=lambda _p: 1,
        )
        return doc, fields

    ops = [
        ("insert_row", lambda ctx: ManageTableStructure().execute(ctx, action="insert", axis="row", name="Plain", index=1)),
        ("insert_col", lambda ctx: ManageTableStructure().execute(ctx, action="insert", axis="column", name="Plain", index=1)),
        ("merge", lambda ctx: TableMergeCells().execute(ctx, name="Plain", cell_range="A1:B1")),
        ("split_rows", lambda ctx: TableSplitCell().execute(ctx, name="Plain", cell="A1", direction="rows", parts=2)),
        ("split_cols", lambda ctx: TableSplitCell().execute(ctx, name="Plain", cell="A1", direction="columns", parts=2)),
        ("table_insert", lambda ctx: TableInsert().execute(ctx, rows=2, columns=2)),
        ("table_delete", lambda ctx: TableDelete().execute(ctx, name="Plain")),
    ]

    for label, run_op in ops:
        doc_on, fields_on = _make_doc(auto_update=True)
        res_on = run_op(SimpleNamespace(doc=doc_on, selection_pin=None))
        assert res_on["status"] == "ok", (label, res_on)
        fields_on.refresh.assert_called_once_with()
        warns = res_on.get("warnings") or []
        assert any("Totals" in w and "$1,500.50" in w and "now 0" in w for w in warns), (label, res_on)

        doc_off, fields_off = _make_doc(auto_update=False)
        res_off = run_op(SimpleNamespace(doc=doc_off, selection_pin=None))
        assert res_off["status"] == "ok", (label, res_off)
        fields_off.refresh.assert_not_called()
        assert not any("now 0" in w for w in (res_off.get("warnings") or [])), (label, res_off)

    # Failed merge/split do not refresh fields.
    doc_m, fields_m = _make_doc(auto_update=True, merge_ok=False)
    assert TableMergeCells().execute(SimpleNamespace(doc=doc_m), name="Plain", cell_range="A1:B1")["status"] == "error"
    fields_m.refresh.assert_not_called()

    doc_s, fields_s = _make_doc(auto_update=True, split_ok=False)
    assert TableSplitCell().execute(SimpleNamespace(doc=doc_s), name="Plain", cell="A1", direction="rows", parts=2)["status"] == "error"
    fields_s.refresh.assert_not_called()

    # Tracked table_delete does not call DelTable or dirty fields, so it must not refresh.
    table_tr = _TrackingTable(2, 1, cells={"A1": "Item"}, name="T")
    doc_tr = _TrackingDoc({"T": table_tr})
    word_cell = SimpleNamespace(CellName="B4")
    word_table = SimpleNamespace(getName=lambda: "Totals")
    word_field = SimpleNamespace(
        Content="sum (<B2:B3>)",
        supportsService=lambda svc: svc == "com.sun.star.text.TextField.TableFormula",
        getAnchor=lambda: SimpleNamespace(
            getPropertyValue=lambda prop: word_cell if prop == "Cell" else (word_table if prop == "TextTable" else None)
        ),
        getPresentation=lambda _show: "$1,500.50",
    )
    fields_tr = MagicMock()
    fields_tr.createEnumeration.side_effect = lambda: FakeUnoEnum([word_field])
    doc_tr.getTextFields = lambda: fields_tr
    doc_tr.createInstance = lambda svc: SimpleNamespace(FieldAutoUpdate=True)
    res_tr = TableDelete().execute(SimpleNamespace(doc=doc_tr, ctx=_uno_ctx_for(doc_tr)), name="T")
    assert res_tr["status"] == "ok" and res_tr["tracked"] is True
    fields_tr.refresh.assert_not_called()


def test_insert_band_unchanged_reports_error_and_rolls_back():
    """A silent no-op row or column insert raises TABLE_BAND_NOT_INSERTED, leaves no undo step, and rolls back formula rewrites."""

    class _RollbackUndoManager(FakeUndoManager):
        def __init__(self, on_undo):
            super().__init__(titles=["prior"], drop_empty=True)
            self._on_undo = on_undo
            self.redo_cleared = 0

        def undo(self):
            self._on_undo()
            super().undo()

        def clearRedo(self):
            self.redo_cleared += 1

    def _run(axis: str, *, with_ref: bool, auto_update: bool, recording: bool = False):
        src = FakeTable(3, 2, name="Src")
        band = src.getRows() if axis == "row" else src.getColumns()
        band.insertByIndex = lambda _idx, _n: None  # LibreOffice ignores DDE table inserts.
        tables = {"Src": src}
        formula_state = ["sum <Src.B1:B3>"]
        formula_writes = []
        if with_ref:
            totals = FakeTable(2, 2, name="Totals")
            orig_get_cell = totals.getCellByName

            def _set_formula(val):
                formula_writes.append(val)
                formula_state[0] = "rewritten"
                um.record()

            ref_cell = SimpleNamespace(
                CellName="A2",
                getType=lambda: SimpleNamespace(value="FORMULA"),
                getFormula=lambda: formula_state[0],
                setFormula=_set_formula,
            )
            totals.getCellByName = lambda name: ref_cell if name == "A2" else orig_get_cell(name)
            tables["Totals"] = totals

        um = _RollbackUndoManager(lambda: formula_state.__setitem__(0, "sum <Src.B1:B3>"))
        pres = ["$1,500.50"]
        word_cell = SimpleNamespace(CellName="B4")
        word_table = SimpleNamespace(getName=lambda: "Totals")
        word_field = SimpleNamespace(
            Content="sum (<B2:B3>)",
            supportsService=lambda svc: svc == "com.sun.star.text.TextField.TableFormula",
            getAnchor=lambda: SimpleNamespace(
                getPropertyValue=lambda prop: word_cell if prop == "Cell" else (word_table if prop == "TextTable" else None)
            ),
            getPresentation=lambda _show: pres[0],
        )
        fields = MagicMock()
        fields.createEnumeration.side_effect = lambda: FakeUnoEnum([word_field])
        fields.refresh.side_effect = lambda: pres.__setitem__(0, "0")
        settings = SimpleNamespace(FieldAutoUpdate=auto_update)
        rec_state = [recording]
        doc = SimpleNamespace(
            supportsService=lambda svc: svc == "com.sun.star.text.TextDocument",
            getTextTables=lambda: FakeTables(tables),
            getTextFields=lambda: fields,
            getTextSections=lambda: SimpleNamespace(hasElements=lambda: False),
            getRedlines=lambda: SimpleNamespace(getCount=lambda: 0, createEnumeration=lambda: FakeUnoEnum([])),
            getUndoManager=lambda: um,
            getCurrentController=lambda: SimpleNamespace(getPropertyValue=lambda _p: 1),
            createInstance=lambda svc: settings if svc == "com.sun.star.document.Settings" else None,
            getPropertyValue=lambda name: rec_state[0] if name == "RecordChanges" else None,
            setPropertyValue=lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None,
        )
        res = ManageTableStructure().execute_safe(
            SimpleNamespace(doc=doc), action="insert", axis=axis, name="Src", index=0
        )
        return res, um, fields, formula_state[0], formula_writes

    for axis in ("row", "column"):
        for recording in (False, True):
            res, um, fields, _formula, writes = _run(axis, with_ref=False, auto_update=True, recording=recording)
            assert res["status"] == "error" and res["code"] == "TABLE_BAND_NOT_INSERTED", (axis, recording, res)
            assert axis in res["message"] and "Src" in res["message"] and "DDE" in res["message"], res
            assert "now 0" not in res["message"], res
            assert list(um.getAllUndoActionTitles()) == ["prior"], (axis, recording)
            assert um.undone == 0 and um.redo_cleared == 0, (axis, recording)
            assert writes == []
            fields.refresh.assert_not_called()

    res_ref, um_ref, fields_ref, formula_after, writes_ref = _run("row", with_ref=True, auto_update=True)
    assert res_ref["status"] == "error" and res_ref["code"] == "TABLE_BAND_NOT_INSERTED", res_ref
    assert "Totals" in res_ref["message"] and "$1,500.50" in res_ref["message"], res_ref
    assert writes_ref == ["sum <Src.B1:B3>"]
    assert formula_after == "sum <Src.B1:B3>"
    assert list(um_ref.getAllUndoActionTitles()) == ["prior"]
    assert um_ref.undone == 1 and um_ref.redo_cleared == 1
    fields_ref.refresh.assert_called_once_with()


def test_merge_cells_refuses_protected_cell_added_by_horizontal_expansion():
    """Merging A1:A2 across merged A1:B1 refuses when B2 (inside LibreOffice's expanded merge) is protected."""
    table = FakeTable(
        2,
        3,
        name="MergeExp",
        cell_names=["A1", "B1", "A2", "B2", "C2"],
        seps_by_row={0: [6666], 1: [3333, 6666]},
        protected={"B2"},
    )
    ctx = SimpleNamespace(doc=FakeWriterDoc({"MergeExp": table}))
    res = TableMergeCells().execute(ctx, name="MergeExp", cell_range="A1:A2")
    assert res["status"] == "error", res
    assert res["code"] == "CELLS_PROTECTED", res
    assert "B2" in res["message"], res


def test_table_delete_protected_adds_no_formula_undo_action():
    """Refusing a protected table_delete does not add a formula undo action even when another table refers to it."""
    src = FakeTable(1, 1, name="Src", protected={"A1"})
    sum_cell = SimpleNamespace(
        CellName="A1",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <Src.A1:A1>",
        setFormula=lambda _v: None,
        getPropertyValue=lambda prop: 1 if prop == "RowSpan" else False,
    )
    summary = FakeTable(1, 1, name="Sum")
    summary.getCellByName = lambda _n: sum_cell
    um = FakeUndoManager(titles=["prior"])
    doc = FakeWriterDoc({"Src": src, "Sum": summary})
    doc.getUndoManager = lambda: um
    doc.getPropertyValue = lambda name: False if name == "RecordChanges" else None
    doc.setPropertyValue = lambda _name, _val: None
    res = TableDelete().execute_safe(SimpleNamespace(doc=doc), name="Src")
    assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
    assert list(um.getAllUndoActionTitles()) == ["prior"]
