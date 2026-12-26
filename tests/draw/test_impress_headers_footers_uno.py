# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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

import json
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool_json


@native_test
@with_native_doc("impress")
def test_headers_footers(ctx, doc):
    # 1. Get initial headers/footers
    result_str = exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0})
    result = json.loads(result_str)

    assert result.get("status") == "ok"
    assert "properties" in result

    # 2. Set headers/footers
    set_result_str = exec_tool_json(doc, ctx, "slide_set_header_footer", {
        "page": 0,
        "footer": "This is a test footer",
        "footer_visible": True,
        "page_number_visible": True,
        "date_time": "2024-01-01",
        "date_time_visible": True,
        "date_time_fixed": True
    })
    set_result = json.loads(set_result_str)

    assert set_result.get("status") == "ok"
    assert set_result.get("updated_properties") > 0

    # 3. Verify changes
    result_str = exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0})
    result = json.loads(result_str)

    props = result.get("properties", {})
    assert props.get("FooterText") == "This is a test footer"
    assert props.get("IsFooterVisible") is True
    assert props.get("IsPageNumberVisible") is True
    assert props.get("DateTimeText") == "2024-01-01"
    assert props.get("IsDateTimeVisible") is True
    assert props.get("IsDateTimeFixed") is True

    # 4. Test master page
    set_result_str = exec_tool_json(doc, ctx, "slide_set_header_footer", {
        "page": 0,
        "is_master_page": True,
        "footer": "Master Footer"
    })
    set_result = json.loads(set_result_str)
    assert set_result.get("status") == "ok"

    result_str = exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0, "is_master_page": True})
    result = json.loads(result_str)
    props = result.get("properties", {})
    assert props.get("FooterText") == "Master Footer"


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_footer_undo_redo_uno(ctx, doc):
    """slide_set_header_footer on a slide records one undo step and round-trips through undo/redo."""
    page = doc.getDrawPages().getByIndex(0)
    page.setPropertyValue("IsFooterVisible", False)
    um = doc.getUndoManager()
    um.clear()

    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "slide_set_header_footer",
            {"page": 0, "footer": "Deck Footer", "page_number_visible": True},
        )
    )
    assert res.get("status") == "ok", res
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles
    assert "Header and footer" in titles[0]
    assert page.getPropertyValue("FooterText") == "Deck Footer"
    assert page.getPropertyValue("IsFooterVisible") is True
    assert page.getPropertyValue("IsPageNumberVisible") is True

    um.undo()
    assert page.getPropertyValue("FooterText") == ""
    assert page.getPropertyValue("IsFooterVisible") is False
    assert page.getPropertyValue("IsPageNumberVisible") is False

    um.redo()
    assert page.getPropertyValue("FooterText") == "Deck Footer"
    assert page.getPropertyValue("IsFooterVisible") is True
    assert page.getPropertyValue("IsPageNumberVisible") is True


@native_test
@with_native_doc("impress", reuse=False)
def test_master_header_footer_undo_redo_uno(ctx, doc):
    """slide_set_header_footer on a master records one undo step and keeps footer CharHeight across undo/redo."""
    um = doc.getUndoManager()
    um.clear()
    master = doc.getDrawPages().getByIndex(0).MasterPage

    def _footer_sizes() -> tuple[float, float]:
        footer_shape = next(
            master.getByIndex(i)
            for i in range(master.getCount())
            if master.getByIndex(i).getShapeType() == "com.sun.star.presentation.FooterShape"
        )
        para = footer_shape.createEnumeration().nextElement()
        port = para.createEnumeration().nextElement()
        return float(port.getPropertyValue("CharHeight")), float(port.getPropertyValue("CharHeightAsian"))

    before_sizes = _footer_sizes()
    before = json.loads(exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0, "is_master_page": True}))["properties"]
    new_vis = not bool(before.get("IsFooterVisible"))
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "slide_set_header_footer",
            {"page": 0, "is_master_page": True, "footer": "Master Undo Footer", "footer_visible": new_vis},
        )
    )
    assert res.get("status") == "ok", res
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles
    after = json.loads(exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0, "is_master_page": True}))["properties"]
    assert after["FooterText"] == "Master Undo Footer"
    assert after["IsFooterVisible"] is new_vis

    # No-op master update leaves no extra undo step.
    res_same = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "slide_set_header_footer",
            {"page": 0, "is_master_page": True, "footer": "Master Undo Footer", "footer_visible": new_vis},
        )
    )
    assert res_same.get("status") == "ok", res_same
    assert tuple(um.getAllUndoActionTitles() or ()) == titles

    um.undo()
    undone = json.loads(exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0, "is_master_page": True}))["properties"]
    assert undone["FooterText"] == before["FooterText"]
    assert undone["IsFooterVisible"] is before["IsFooterVisible"]
    assert _footer_sizes() == before_sizes

    um.redo()
    redone = json.loads(exec_tool_json(doc, ctx, "slide_get_header_footer", {"page": 0, "is_master_page": True}))["properties"]
    assert redone["FooterText"] == "Master Undo Footer"
    assert redone["IsFooterVisible"] is new_vis
    assert _footer_sizes() == before_sizes
