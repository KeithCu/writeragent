# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the reads behind :func:`tests.edit_checks.writer.writer_snapshot`."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks import writer as writer_checks
from tests.edit_checks.recipes import RECIPES_BY_NAME, build
from tests.writer import roundtrip


def _one_run_at_a_time(obj: Any, names: tuple[str, ...], _include_direct: bool) -> list[Any]:
    return [value for value, _direct in roundtrip._batch_tolerant(obj, names)]


def _one_paragraph_at_a_time(para: Any, _include_direct: bool) -> tuple[list[Any], Any]:
    return _one_run_at_a_time(para, roundtrip._PARA_BATCH, False), para.getPropertyValue("TextSection")


def _old_writer_snapshot(doc: Any) -> Any:
    """``writer_snapshot`` with tolerant property reads and the whole content of every table cell."""

    def with_cell_content(target: Any, **kwargs: Any) -> dict[str, Any]:
        return roundtrip.snapshot(target, **{**kwargs, "cell_content": True})

    with (
        patch.object(roundtrip, "_read_look", _one_run_at_a_time),
        patch.object(roundtrip, "_read_paragraph", _one_paragraph_at_a_time),
        patch.object(writer_checks, "snapshot", with_cell_content),
    ):
        return writer_checks.writer_snapshot(doc)


@native_test(timeout=180)
def test_writer_snapshot_matches_one_read_at_a_time_uno(ctx: Any) -> None:
    """Batched and skipped reads give the same snapshot, on tables, headers, comments and shapes."""
    recipe = RECIPES_BY_NAME["first_page_header_watermark"]
    for make in (writer_checks.basic_document, lambda doc: build(doc, recipe)):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            make(doc)
            # The first snapshot builds the built-in styles, so compare the two after it.
            writer_checks.writer_snapshot(doc)
            new = writer_checks.writer_snapshot(doc)
            assert writer_checks.WRITER_APP.differences(_old_writer_snapshot(doc), new, None) == []
            assert _old_writer_snapshot(doc) == new

            # shape_entry asks for the property list once; it must name what asking per property finds.
            page = doc.getDrawPage()
            for idx in range(page.getCount()):
                info = page.getByIndex(idx).getPropertySetInfo()
                listed = {prop.Name for prop in info.getProperties()}
                for name in (*roundtrip._SHAPE_PROPS, "LineComplexColor"):
                    assert (name in listed) == info.hasPropertyByName(name), name
