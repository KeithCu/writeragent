# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO tests for inserting a plot result into a document."""

from __future__ import annotations

from typing import Any

import struct
import zlib

from plugin.framework.config import get_config, save
from plugin.scripting.viz import insert_image_payload_for_doc, insert_viz_result_into_doc
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, with_native_doc
from tests.draw.draw_tool_helpers import settled_shapes
from tests.writer.doc_builders import list_redlines, reject_all_changes


def _png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A valid solid RGB PNG of the given pixel size."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    pixel = bytes(rgb)
    rows = b"".join(b"\x00" + pixel * width for _row in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@native_test
@with_native_doc("writer")
def test_writer_plot_insert_in_record_mode_rejects_away_uno(ctx: Any, doc: Any) -> None:
    """Record mode: a Run Python Script plot is a tagged tracked insertion, so Reject All removes the picture."""
    doc.getText().setString("Intro.")
    doc.getCurrentController().getViewCursor().gotoEnd(False)
    with open(logo_32_path(), "rb") as fh:
        payload = {"format": "png", "data": fh.read()}
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        insert_image_payload_for_doc(ctx, doc, payload, title="Plot")
    finally:
        save({"doc.agent_edit_review_mode": prev})
    assert doc.getGraphicObjects().getCount() == 1
    redlines = list_redlines(doc)
    assert redlines and all(rl["RedlineComment"].startswith("wa-review:") for rl in redlines), redlines
    reject_all_changes(doc, ctx)
    assert doc.getGraphicObjects().getCount() == 0


@native_test
@with_native_doc("calc")
def test_calc_viz_each_figure_gets_its_own_slot_uno(ctx: Any, doc: Any) -> None:
    """Two figures from one viz result become WriterAgentPlot and WriterAgentPlot_2."""
    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    controller.select(sheet.getCellByPosition(0, 0))
    png_a = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(12, 8, (255, 0, 0))}
    png_b = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(12, 8, (0, 0, 255))}
    try:
        inserted = insert_viz_result_into_doc(ctx, doc, {"status": "ok", "images": [png_a, png_b]})
        plots = [
            shape
            for shape in settled_shapes(draw_page)
            if str(shape.getPropertyValue("Name")).startswith("WriterAgentPlot")
        ]
        assert inserted == 2
        # Revert target: every image passed with image_index 0. The second figure refreshes the first.
        assert len(plots) == 2
        assert any(str(shape.getPropertyValue("Name")).startswith("WriterAgentPlot_2") for shape in plots)
    finally:
        for shape in settled_shapes(draw_page):
            if str(shape.getPropertyValue("Name")).startswith("WriterAgentPlot"):
                draw_page.remove(shape)
