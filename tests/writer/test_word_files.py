# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the Word-files read-then-write helpers."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

from plugin.writer.page import REGION_PROPS
from tests.writer import test_word_files_uno as word_files
from tests.writer.test_word_files_uno import (
    _CELL_EXTRA_LETTER,
    _at_most,
    _batch_wrote,
    _batches,
    _blank_region_holds_only_objects,
    _check_cells,
    _html_is_blank,
    _only_cell_last_char_look_changed,
    _outcome,
    _regions_in_use,
    _stable_snapshot,
    _write_cell_batch,
    _write_cell_for_real,
)


def test_at_most_keeps_every_nth_the_same_way() -> None:
    items = list(range(61))
    assert _at_most(items, 60) == [i * 61 // 60 for i in range(60)]
    assert _at_most(list(range(10)), 60) == list(range(10))


def test_batches_of_fifteen() -> None:
    assert list(_batches(list(range(16)), 15)) == [list(range(15)), [15]]
    assert list(_batches([], 15)) == []


def test_html_is_blank_for_empty_header_markup() -> None:
    assert _html_is_blank("") is True
    assert _html_is_blank("<p></p>") is True
    assert _html_is_blank("<p>Title</p>") is False
    assert _html_is_blank('<p><img src="x"/></p>') is False
    assert _html_is_blank('<p><span title="page-number">1</span></p>') is False


def test_blank_region_with_only_a_watermark_is_left_unwritten() -> None:
    read = {"content": "<p></p>", "images": ["Watermark"]}
    assert _blank_region_holds_only_objects(read) is True
    assert _blank_region_holds_only_objects({"content": "<p></p>", "fields": [{"presentation": "1"}]}) is True
    assert _blank_region_holds_only_objects({"content": "<p>Hi</p>"}) is False
    assert _blank_region_holds_only_objects({"content": ""}) is False


def _page_para(shown: str, prefix: str = "Page ") -> dict[str, Any]:
    return {
        "text": f"{prefix}#",
        "runs": [("text", (), prefix), ("TextField", ("PageNumber",), shown, ())],
        "anchored": [],
    }


def test_page_numbers_compare_as_a_fixed_sign() -> None:
    def snap(shown: str) -> dict[str, Any]:
        return {
            "page_regions": {"Standard/HeaderText": [_page_para(shown)]},
            "frames": [],
            "fields": [(("PageNumber",), shown, ())],
            "embedded": [],
        }

    assert _stable_snapshot(snap("1")) == _stable_snapshot(snap("7"))
    assert _stable_snapshot(snap("1"))["page_regions"]["Standard/HeaderText"][0]["text"] == "Page #"


def test_version_digit_is_kept_when_the_page_number_is_masked() -> None:
    def snap(shown: str) -> dict[str, Any]:
        prefix = "Version 1 - Page "
        return {
            "page_regions": {"Standard/HeaderText": [_page_para(shown, prefix)]},
            "frames": [],
            "fields": [(("PageNumber",), shown, ())],
            "embedded": [],
        }

    assert _stable_snapshot(snap("1")) == _stable_snapshot(snap("2"))


def test_page_number_in_a_header_table_masks_the_cell_text() -> None:
    def snap(shown: str) -> dict[str, Any]:
        para = _page_para(shown)
        return {
            "page_regions": {
                "Standard/HeaderText": [
                    {
                        "table": "HeaderTable",
                        "cells": [("A1", f"Page {shown}", {}, [para])],
                    }
                ]
            },
            "frames": [],
            "fields": [(("PageNumber",), shown, ())],
            "embedded": [],
        }

    left, right = _stable_snapshot(snap("1")), _stable_snapshot(snap("2"))
    assert left == right
    assert left["page_regions"]["Standard/HeaderText"][0]["cells"][0][1] == ""
    assert left["page_regions"]["Standard/HeaderText"][0]["cells"][0][3][0]["text"] == "Page #"


def test_page_number_in_a_footer_frame_compares_as_a_fixed_sign() -> None:
    def snap(shown: str) -> dict[str, Any]:
        frame_para = _page_para(shown)
        host = {
            "text": "",
            "runs": [("object", "frame", "PageFrame", "AT_PARAGRAPH", 100, 100, "Page #")],
            "anchored": [("frame", "PageFrame", "AT_PARAGRAPH", 100, 100, "Page #")],
        }
        return {
            "page_regions": {"Standard/FooterText": [host]},
            "frames": [("PageFrame", "AT_PARAGRAPH", {}, [frame_para])],
            "fields": [(("PageNumber",), shown, ())],
            "embedded": [],
        }

    left, right = _stable_snapshot(snap("1")), _stable_snapshot(snap("2"))
    assert left == right
    assert left["frames"][0][3][0]["text"] == "Page #"
    host = left["page_regions"]["Standard/FooterText"][0]
    assert host["runs"][0][-1] == "Page #"
    assert host["anchored"][0][-1] == "Page #"


def test_two_page_number_formats_keep_their_order_after_masking() -> None:
    def snap(arabic: str, roman: str) -> dict[str, Any]:
        fields = sorted(
            [
                (("PageNumber",), arabic, (("NumberingType", 4),)),
                (("PageNumber",), roman, (("NumberingType", 2),)),
            ],
            key=repr,
        )
        return {"page_regions": {}, "frames": [], "fields": fields, "embedded": []}

    assert _stable_snapshot(snap("1", "ii")) == _stable_snapshot(snap("3", "2"))


def test_missing_chart_subtitle_matches_an_empty_one() -> None:
    def snap(sub: str | None) -> dict[str, Any]:
        chart = {"titles": {"main": "T", "sub": sub, "x": None, "y": None}}
        return {
            "page_regions": {},
            "frames": [],
            "fields": [],
            "embedded": [("Chart", None, "clsid", (1, 1), {}, chart)],
        }

    assert _stable_snapshot(snap(None)) == _stable_snapshot(snap(""))
    kept = _stable_snapshot(snap("Notes"))
    assert kept["embedded"][0][5]["titles"]["sub"] == "Notes"


def test_batch_result_is_kept_when_no_cell_alone_shows_it(monkeypatch: Any) -> None:
    @contextmanager
    def opened(*_args: Any, **_kwargs: Any) -> Any:
        yield object(), "", {}

    monkeypatch.setattr(word_files, "_opened_and_read", opened)
    monkeypatch.setattr(word_files, "_write_cell_batch", lambda *_a, **_k: [{"status": "ok"}, {"status": "ok"}])
    monkeypatch.setattr(word_files, "_undo_count", lambda _doc: 0)
    monkeypatch.setattr(word_files, "_undo_back", lambda *_a, **_k: None)
    monkeypatch.setattr(word_files, "_restored", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(word_files, "_tool", lambda *_a, **_k: {"status": "ok"})

    def lines_for(batch: tuple[str, str], first_cell: tuple[str, str] = ("same", "")) -> list[tuple[str, str, str]]:
        outcomes = iter([batch, first_cell, ("same", "")])
        monkeypatch.setattr(word_files, "_outcome", lambda *_a, **_k: next(outcomes))
        return list(_check_cells(None, None, [("T1", "A1", "x"), ("T1", "B1", "y")]))

    visible = lines_for(("VISIBLE", "batch moved"))
    assert ("T1 A1", "same", "") in visible
    assert ("T1 B1", "same", "") in visible
    assert ("T1 A1 to T1 B1", "VISIBLE", "batch moved") in visible

    failed = lines_for(("FAILED", "tool error"))
    assert ("T1 A1", "same", "") in failed
    assert ("T1 B1", "same", "") in failed
    assert ("T1 A1 to T1 B1", "FAILED", "tool error") in failed

    # A cell that is only hidden or refused alone does not account for the batch's result.
    for batch in (("VISIBLE", "batch moved"), ("FAILED", "tool error")):
        for first_cell in (("hidden", ""), ("refused", "CELL_PROTECTED")):
            assert ("T1 A1 to T1 B1", *batch) in lines_for(batch, first_cell)
    # A cell that shows the same result alone names it, so the batch line is left out.
    assert len(lines_for(("VISIBLE", "batch moved"), ("VISIBLE", "cell moved"))) == 2


def test_cell_write_adds_a_letter_then_puts_the_original_back(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    def tool(_ctx: Any, _doc: Any, _name: str, /, **args: Any) -> dict[str, Any]:
        calls.append(args)
        return {"status": "ok"}

    monkeypatch.setattr(word_files, "_tool", tool)
    assert _write_cell_for_real(None, None, "T1", "A1", "Hello") == [{"status": "ok"}, {"status": "ok"}]
    assert calls == [
        {"name": "T1", "cell": "A1", "text": "Hello" + _CELL_EXTRA_LETTER},
        {"name": "T1", "cell": "A1", "text": "Hello"},
    ]
    calls.clear()
    _write_cell_batch(None, None, [("T1", "A1", "Hello"), ("T1", "B1", "World")])
    assert [call["text"] for call in calls] == [
        "Hello" + _CELL_EXTRA_LETTER,
        "Hello",
        "World" + _CELL_EXTRA_LETTER,
        "World",
    ]


def _raw_run(text: str, look: tuple[Any, ...] = ()) -> tuple[Any, ...]:
    return ("text", look, text)


def _cmp_run(text: str, look: tuple[Any, ...] = ()) -> list[Any]:
    return ["text", list(look), text]


def _raw_para(text: str, *runs: tuple[Any, ...]) -> dict[str, Any]:
    return {"text": text, "runs": list(runs)}


def _cmp_para(text: str, *runs: list[Any]) -> dict[str, Any]:
    return {"text": text, "runs": list(runs)}


def _raw_table(*paras: dict[str, Any]) -> dict[str, Any]:
    return {"table": "T1", "cells": [("A1", "", {}, list(paras))]}


def _compared_table(*paras: dict[str, Any]) -> dict[str, Any]:
    return {"cells": [("A1", {}, list(paras))]}


def test_one_character_last_run_look_change_is_known_only_in_a_cell() -> None:
    bold = (("CharWeight", 150.0),)
    raw_filled = _raw_para("Filled4", _raw_run("Filled", bold), _raw_run("4"))
    cmp_filled_before = _cmp_para("Filled4", _cmp_run("Filled", bold), _cmp_run("4"))
    cmp_filled_after = _cmp_para("Filled4", _cmp_run("Filled4", bold))
    raw = {"body": [_raw_table(raw_filled)]}
    assert _only_cell_last_char_look_changed(
        raw, {"body": [_compared_table(cmp_filled_before)]}, {"body": [_compared_table(cmp_filled_after)]}
    )

    raw_letter = _raw_para("A", _raw_run("A"))
    cmp_letter_before = _cmp_para("A", _cmp_run("A"))
    cmp_letter_after = _cmp_para("A", _cmp_run("A", bold))
    assert _only_cell_last_char_look_changed(
        {"body": [_raw_table(raw_letter)]},
        {"body": [_compared_table(cmp_letter_before)]},
        {"body": [_compared_table(cmp_letter_after)]},
    )

    # A subscript lost in the middle of H₂O is still visible after the last character is dropped.
    sub = (("CharEscapement", (False, 58)),)
    raw_h2o = _raw_para("H2O", _raw_run("H"), _raw_run("2", sub), _raw_run("O"))
    cmp_h2o_before = _cmp_para("H2O", _cmp_run("H"), _cmp_run("2", sub), _cmp_run("O"))
    cmp_h2o_after = _cmp_para("H2O", _cmp_run("H2O"))
    assert not _only_cell_last_char_look_changed(
        {"body": [_raw_table(raw_h2o)]},
        {"body": [_compared_table(cmp_h2o_before)]},
        {"body": [_compared_table(cmp_h2o_after)]},
    )

    # Words lost in the next paragraph stay visible; paragraph text is kept.
    raw_two = (
        raw_filled,
        _raw_para("Payable in USD", _raw_run("Payable in USD")),
    )
    cmp_two_before = (
        cmp_filled_before,
        _cmp_para("Payable in USD", _cmp_run("Payable in USD")),
    )
    cmp_two_after = (
        cmp_filled_after,
        _cmp_para("Payable", _cmp_run("Payable")),
    )
    assert not _only_cell_last_char_look_changed(
        {"body": [_raw_table(*raw_two)]},
        {"body": [_compared_table(*cmp_two_before)]},
        {"body": [_compared_table(*cmp_two_after)]},
    )

    # The same last-character look change in a body paragraph is not the cell case.
    assert not _only_cell_last_char_look_changed(
        {"body": [raw_letter]},
        {"body": [cmp_letter_before]},
        {"body": [cmp_letter_after]},
    )


def test_visible_detail_keeps_the_refusal_code(monkeypatch: Any) -> None:
    compared = {"body": []}
    monkeypatch.setattr("tests.writer.test_word_files_uno._refresh_fields_and_layout", lambda _doc: None)
    monkeypatch.setattr("tests.writer.test_word_files_uno._snapshot", lambda _doc: compared)
    monkeypatch.setattr("tests.writer.test_word_files_uno._compared", lambda _snap: compared)
    monkeypatch.setattr(
        "tests.writer.test_word_files_uno.differences",
        lambda _before, _after: ["body[0].text: 'Hello' -> 'Hellox'"],
    )
    outcome, detail = _outcome({"body": []}, None, {"status": "error", "code": "CELL_PROTECTED"})
    assert outcome == "VISIBLE"
    assert "CELL_PROTECTED" in detail
    assert "Hellox" in detail
    ok_outcome, ok_detail = _outcome({"body": []}, None, {"status": "ok"})
    assert ok_outcome == "VISIBLE"
    assert "CELL_PROTECTED" not in ok_detail


def test_known_detail_keeps_the_original_difference(monkeypatch: Any) -> None:
    compared = {"body": []}
    monkeypatch.setattr("tests.writer.test_word_files_uno._refresh_fields_and_layout", lambda _doc: None)
    monkeypatch.setattr("tests.writer.test_word_files_uno._snapshot", lambda _doc: compared)
    monkeypatch.setattr("tests.writer.test_word_files_uno._compared", lambda _snap: compared)
    monkeypatch.setattr(
        "tests.writer.test_word_files_uno.differences",
        lambda _before, _after: ["body[0].cells[0][2][0].runs[1][1]"],
    )
    monkeypatch.setattr(
        "tests.writer.test_word_files_uno._only_cell_last_char_look_changed",
        lambda *_a, **_k: True,
    )
    outcome, detail = _outcome({"body": []}, None, {"status": "ok"}, cell_write=True)
    assert outcome == "known"
    assert "body[0].cells[0][2][0].runs[1][1]" in detail


def test_batch_reports_an_unplanned_error_before_a_refusal() -> None:
    ok = {"status": "ok"}
    refusal = {"status": "error", "code": "CELL_PROTECTED"}
    error = {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "boom"}
    assert _batch_wrote([ok, refusal, error]) is error
    assert _batch_wrote([ok, refusal]) is refusal
    assert _batch_wrote([ok, ok]) == ok


def _style(*, in_use: bool, header: bool, footer: bool, first_shared: bool, header_shared: bool, footer_shared: bool) -> MagicMock:
    style = MagicMock()
    style.isInUse.return_value = in_use
    props = {
        "HeaderIsOn": header,
        "FooterIsOn": footer,
        "FirstIsShared": first_shared,
        "HeaderIsShared": header_shared,
        "FooterIsShared": footer_shared,
    }
    style.getPropertyValue.side_effect = props.__getitem__
    return style


def test_regions_in_use_skip_a_first_or_left_mirror() -> None:
    styles = MagicMock()
    styles.getElementNames.return_value = ("Standard", "Unused")
    styles.getByName.side_effect = lambda name: {
        "Standard": _style(in_use=True, header=True, footer=True, first_shared=True, header_shared=True, footer_shared=False),
        "Unused": _style(in_use=False, header=True, footer=True, first_shared=False, header_shared=False, footer_shared=False),
    }[name]
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = styles
    found = _regions_in_use(doc)
    assert found == [("Standard", "header"), ("Standard", "footer"), ("Standard", "footer_left")]
    assert "header_first" not in {region for _style, region in found}
    assert set(REGION_PROPS) >= {region for _style, region in found}
