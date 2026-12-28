# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.writer.write_report."""

from __future__ import annotations

import pytest

from plugin.writer import write_report


def test_attach_math_objects_all_ok_attaches_list() -> None:
    ok_res = {"status": "ok", "message": "Done"}
    entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {"kind": "mml", "display_block": True, "snippet": "<math></math>", "ok": True},
    ]
    res = write_report.attach_write_report(ok_res, write_report.WriteReport(math=entries))
    assert res["status"] == "ok"
    assert res["math_objects"] == entries
    assert "warnings" not in res


def test_attach_math_objects_any_failure_is_math_import_failed_warning() -> None:
    entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {
            "kind": "tex",
            "display_block": True,
            "snippet": r"\sqrt{",
            "ok": False,
            "error": "NoAvailableTokensError",
        },
    ]
    ok_res = {"status": "ok", "message": "Done", "paragraph_count": 2}
    res = write_report.attach_write_report(ok_res, write_report.WriteReport(math=entries))
    assert res["status"] == "ok"
    assert res["paragraph_count"] == 2
    assert res["math_objects"] == entries
    assert "warnings" in res
    assert len(res["warnings"]) == 1
    diag = res["warnings"][0]
    assert diag["code"] == write_report.MATH_IMPORT_FAILED
    assert r"\sqrt{" in diag["message"]
    assert "NoAvailableTokensError" in diag["message"]

    err_res = {"status": "error", "message": "Failed"}
    expected = {"status": "error", "message": "Failed"}
    assert write_report.attach_write_report(err_res, write_report.WriteReport(math=entries)) == expected
    assert err_res == expected


def test_attach_math_objects_distinguishes_lost_position_from_conversion_failure() -> None:
    lost_entry = {
        "kind": "tex",
        "display_block": True,
        "snippet": "x^2",
        "ok": False,
        "error": write_report.MATH_POSITION_LOST,
    }
    res_lost = write_report.attach_write_report(
        {"status": "ok", "message": "Done"},
        write_report.WriteReport(math=[lost_entry]),
    )
    assert len(res_lost["warnings"]) == 1
    diag_lost = res_lost["warnings"][0]
    assert diag_lost["code"] == write_report.MATH_IMPORT_FAILED
    assert "x^2" in diag_lost["message"]
    assert "[Math import failed]" not in diag_lost["message"]

    mixed_entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {
            "kind": "tex",
            "display_block": True,
            "snippet": r"\sqrt{",
            "ok": False,
            "error": "NoAvailableTokensError",
        },
        lost_entry,
    ]
    res_mixed = write_report.attach_write_report(
        {"status": "ok", "message": "Done"},
        write_report.WriteReport(math=mixed_entries),
    )
    assert res_mixed["math_objects"] == mixed_entries
    assert len(res_mixed["warnings"]) == 1
    diag_mixed = res_mixed["warnings"][0]
    assert diag_mixed["code"] == write_report.MATH_IMPORT_FAILED
    assert r"\sqrt{" in diag_mixed["message"]
    assert "NoAvailableTokensError" in diag_mixed["message"]
    assert "x^2" in diag_mixed["message"]
    assert "[Math import failed]" in diag_mixed["message"]


def test_attach_write_report_style_skip_builds_diagnostic_and_message() -> None:
    """A partial-match style skip with a token builds a diagnostic, suggested call, and updates message."""
    from plugin.framework.errors import suggest_call

    cb_calls: list[tuple[str, int]] = []

    def fake_suggest(token: str, total_matches: int):
        cb_calls.append((token, total_matches))
        return suggest_call("apply_style", style=token, all_matches=True)

    report = write_report.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2"],
    )
    res = {"status": "ok", "message": "Replaced 2 occurrence(s)."}
    out = write_report.attach_write_report(
        res,
        report,
        total_matches=2,
        suggest_style_fix=fake_suggest,
    )
    assert cb_calls == [("Heading2", 2)]
    assert "warnings" in out
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert diag["matches_skipped"] == 1
    assert diag["matches_total"] == 2
    assert diag["suggested_call"] == suggest_call("apply_style", style="Heading2", all_matches=True)
    assert out["message"] == f"Replaced 2 occurrence(s). {diag['message']}"


def test_attach_write_report_skip_without_style_token_only_explains_para() -> None:
    """When content declares no data-lo-style token, a style skip only explains data-lo-para."""
    cb_called = False

    def fake_suggest(_token: str, _total: int):
        nonlocal cb_called
        cb_called = True
        return None

    report = write_report.WriteReport(
        unapplied_para=["margin-left"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
    )
    res = {"status": "ok", "message": "Inserted content."}
    out = write_report.attach_write_report(
        res,
        report,
        total_matches=1,
        suggest_style_fix=fake_suggest,
    )
    assert not cb_called
    assert "warnings" in out
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "PARA_IGNORED_PARTIAL_MATCH"
    assert out["message"] == "Inserted content."


@pytest.mark.parametrize(
    ("list_tokens", "expected_subject"),
    [
        (["Numbering 123"], "data-lo-list='Numbering 123' was not applied"),
        (["Numbering 123", "Bullet 1"], "data-lo-list was not applied"),
    ],
)
def test_attach_write_report_style_skip_with_list_style_only(
    list_tokens: list[str], expected_subject: str
) -> None:
    """A partial-match skip with only data-lo-list emits STYLE_IGNORED_PARTIAL_MATCH for style_format_text."""
    cb_called = False

    def fake_suggest(_token: str, _total: int):
        nonlocal cb_called
        cb_called = True
        return None

    report = write_report.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        list_style_tokens=list_tokens,
    )
    out = write_report.attach_write_report(
        {"status": "ok", "message": "Replaced 1 occurrence(s)."},
        report,
        total_matches=1,
        suggest_style_fix=fake_suggest,
    )
    assert not cb_called
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert expected_subject in diag["message"]
    assert "style_format_text" in diag["message"]
    assert "NumberingStyleName" in diag["message"]
    assert "apply_style" not in diag["message"]
    assert "suggested_call" not in diag
    assert out["message"] == f"Replaced 1 occurrence(s). {diag['message']}"


def test_attach_write_report_style_skip_with_both_style_and_list_tokens() -> None:
    """When both data-lo-style and data-lo-list are dropped, both attributes are named."""
    from plugin.framework.errors import suggest_call

    report = write_report.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2"],
        list_style_tokens=["Numbering 123"],
    )
    out = write_report.attach_write_report(
        {"status": "ok", "message": "Replaced 1 occurrence(s)."},
        report,
        total_matches=1,
        suggest_style_fix=lambda token, _total: suggest_call("apply_style", style=token),
    )
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "data-lo-style='Heading2' and data-lo-list='Numbering 123' were not applied" in diag["message"]
    assert diag["suggested_call"] == suggest_call("apply_style", style="Heading2")


def test_attach_write_report_links_retargeted_and_stale_links() -> None:
    report = write_report.WriteReport(
        links_retargeted=3,
        stale_links={"#Old|outline": "field", "#Gone|outline": "no_heading"},
    )
    out = write_report.attach_write_report({"status": "ok", "message": "Done."}, report)
    assert out["links_retargeted"] == 3
    warnings = out["warnings"]
    assert [(w["code"], w["link_target"]) for w in warnings] == [
        ("LINK_TARGET_STALE", "#Old|outline"),
        ("LINK_TARGET_STALE", "#Gone|outline"),
    ]
    assert "field" in warnings[0]["message"]
    assert "field" not in warnings[1]["message"]


def test_write_report_extend_preserves_order_and_unions_tokens() -> None:
    """extend concatenates unapplied_para, style_skips, math and unions style_tokens preserving order."""
    r1 = write_report.WriteReport(
        unapplied_para=["color", "margin-top"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading1", "Heading2"],
        list_style_tokens=["Numbering 123"],
        math=[{"snippet": "a", "ok": True}],
        formatting=write_report.FORMATTING_FLATTENED,
    )
    r2 = write_report.WriteReport(
        unapplied_para=["margin-bottom", "color"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2", "Heading3", "Heading1"],
        list_style_tokens=["Numbering 123", "Bullet 1"],
        math=[{"snippet": "b", "ok": False}],
        formatting=write_report.FORMATTING_KEPT,
    )
    r1.extend(r2)
    assert r1.unapplied_para == ["color", "margin-top", "margin-bottom", "color"]
    assert r1.style_skips == ["STYLE_IGNORED_PARTIAL_MATCH", "STYLE_IGNORED_PARTIAL_MATCH"]
    assert r1.style_tokens == ["Heading1", "Heading2", "Heading3"]
    assert r1.list_style_tokens == ["Numbering 123", "Bullet 1"]
    assert r1.math == [{"snippet": "a", "ok": True}, {"snippet": "b", "ok": False}]
    assert r1.formatting == write_report.FORMATTING_FLATTENED

    kept = write_report.WriteReport()
    kept.extend(write_report.WriteReport(formatting=write_report.FORMATTING_REMAPPED))
    assert kept.formatting == write_report.FORMATTING_REMAPPED


@pytest.mark.parametrize(
    ("initial", "sequence", "expected"),
    [
        (
            write_report.FORMATTING_UNCHANGED,
            (write_report.FORMATTING_UNCHANGED, write_report.FORMATTING_KEPT),
            write_report.FORMATTING_KEPT,
        ),
        (
            write_report.FORMATTING_UNCHANGED,
            (write_report.FORMATTING_KEPT, write_report.FORMATTING_UNCHANGED),
            write_report.FORMATTING_KEPT,
        ),
        (
            write_report.FORMATTING_UNCHANGED,
            (write_report.FORMATTING_UNCHANGED, write_report.FORMATTING_FLATTENED),
            write_report.FORMATTING_FLATTENED,
        ),
        (
            write_report.FORMATTING_UNCHANGED,
            (write_report.FORMATTING_FLATTENED, write_report.FORMATTING_KEPT),
            write_report.FORMATTING_FLATTENED,
        ),
    ],
)
def test_write_report_note_formatting_precedence(
    initial: write_report.FormattingOutcome,
    sequence: tuple[write_report.FormattingOutcome, ...],
    expected: write_report.FormattingOutcome,
) -> None:
    report = write_report.WriteReport(formatting=initial)
    for outcome in sequence:
        report.note_formatting(outcome)
    assert report.formatting == expected


def test_formatting_outcome_policy_owner() -> None:
    from plugin.framework.errors import ToolExecutionError

    # raise_if_formatting_remapped raises only on FORMATTING_REMAPPED.
    for other in (
        write_report.FORMATTING_KEPT,
        write_report.FORMATTING_FLATTENED,
        write_report.FORMATTING_RESET,
        write_report.FORMATTING_UNCHANGED,
    ):
        write_report.raise_if_formatting_remapped(
            other, subject="footnote at index 0", tool_name="footnote_edit", keep_hint="Keep words,"
        )
    with pytest.raises(ToolExecutionError) as exc_info:
        write_report.raise_if_formatting_remapped(
            write_report.FORMATTING_REMAPPED,
            subject="footnote at index 0",
            tool_name="footnote_edit",
            keep_hint="Keep words,",
        )
    assert exc_info.value.code == "RICH_CONTENT_NOT_SUPPORTED"

    # apply_formatting_outcome: message-based tools (apply_content / footnote_edit).
    kept_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    write_report.apply_formatting_outcome(
        kept_msg, write_report.FORMATTING_KEPT, claim_preserved=True
    )
    assert kept_msg["message"] == "Done. (formatting preserved)"

    remapped_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    write_report.apply_formatting_outcome(
        remapped_msg, write_report.FORMATTING_REMAPPED, claim_preserved=True
    )
    assert remapped_msg["message"] == "Done." + write_report.REMAPPED_WARNING

    reset_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    write_report.apply_formatting_outcome(
        reset_msg, write_report.FORMATTING_RESET, claim_preserved=True
    )
    assert reset_msg["message"] == "Done." + write_report.CELL_RESET_WARNING

    flat_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    write_report.apply_formatting_outcome(flat_msg, write_report.FORMATTING_FLATTENED)
    assert flat_msg["message"] == "Done." + write_report.FLATTENED_WARNING

    # apply_formatting_outcome: structured tools without message (table_set_cell).
    remapped_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    write_report.apply_formatting_outcome(remapped_cell, write_report.FORMATTING_REMAPPED)
    assert remapped_cell["warnings"] == [write_report.REMAPPED_WARNING.strip()]

    flat_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    write_report.apply_formatting_outcome(flat_cell, write_report.FORMATTING_FLATTENED)
    assert flat_cell["warnings"] == [write_report.FLATTENED_WARNING.strip()]

    reset_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    write_report.apply_formatting_outcome(reset_cell, write_report.FORMATTING_RESET)
    assert reset_cell["warnings"] == [write_report.CELL_RESET_WARNING.strip()]

    kept_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    write_report.apply_formatting_outcome(kept_cell, write_report.FORMATTING_KEPT)
    assert "warnings" not in kept_cell

    # WriteReport.note_formatting treats FORMATTING_RESET as stronger than KEPT.
    rep = write_report.WriteReport(formatting=write_report.FORMATTING_KEPT)
    rep.note_formatting(write_report.FORMATTING_RESET)
    assert rep.formatting == write_report.FORMATTING_RESET

    # Error payloads are left untouched.
    err: dict[str, object] = {"status": "error", "message": "Failed."}
    write_report.apply_formatting_outcome(err, write_report.FORMATTING_FLATTENED)
    assert err == {"status": "error", "message": "Failed."}


def test_attach_write_report_style_misses_dedupes_and_formats_messages():
    from plugin.writer.write_report import StyleTokenMiss, WriteReport, attach_write_report

    ambig = StyleTokenMiss("data-lo-style", "AB", "AMBIGUOUS_NAME", ("A B", "A  B"))
    missing_style = StyleTokenMiss("data-lo-style", "Headng1", "STYLE_NOT_FOUND", ("Heading 1", "Heading 2"))
    missing_list = StyleTokenMiss("data-lo-list", "NoList", "STYLE_NOT_FOUND", ())
    report = WriteReport(style_misses=[ambig, missing_style, ambig, missing_list, missing_style])

    res = attach_write_report({"status": "ok"}, report)
    warnings = res["warnings"]
    assert len(warnings) == 3, warnings

    assert warnings[0] == {
        "code": "AMBIGUOUS_NAME",
        "message": (
            "data-lo-style='AB' matches several paragraph styles ('A B', 'A  B'), "
            "so it was not applied and the paragraph has 'Standard'. Use the exact style name."
        ),
    }
    assert warnings[1] == {
        "code": "STYLE_NOT_FOUND",
        "message": (
            "No paragraph style is named data-lo-style='Headng1', "
            "so it was not applied and the paragraph has 'Standard'. "
            "Close names: 'Heading 1', 'Heading 2'."
        ),
    }
    assert warnings[2] == {
        "code": "STYLE_NOT_FOUND",
        "message": "No numbering style is named data-lo-list='NoList', so it was not applied.",
    }


def test_attach_deleted_notes_adds_list_and_warning() -> None:
    report = write_report.WriteReport(deleted_notes=["footnote 1"])
    report.extend(write_report.WriteReport(deleted_notes=["endnote i"]))

    res = write_report.attach_write_report({"status": "ok", "message": "Done"}, report)
    assert res["deleted_notes"] == ["footnote 1", "endnote i"]
    assert "NOTES_DELETED" in [w["code"] for w in res["warnings"]]

    err = write_report.attach_write_report({"status": "error"}, report)
    assert "deleted_notes" not in err
    assert "warnings" not in err


def test_attach_names_missing_pictures_merged_across_matches() -> None:
    report = write_report.WriteReport(missing_pictures=["/tmp/a.png"])
    report.extend(write_report.WriteReport(missing_pictures=["/tmp/a.png", "/tmp/b.png"]))

    res = write_report.attach_write_report({"status": "ok"}, report)

    [diag] = res["warnings"]
    assert diag["code"] == "IMAGE_FILE_MISSING"
    assert "'/tmp/a.png', '/tmp/b.png'" in diag["message"]


def test_attach_warns_on_dropped_datetimes_merged_across_matches() -> None:
    report = write_report.WriteReport(dropped_datetimes=["2024-03-24T10:00"])
    report.extend(write_report.WriteReport(dropped_datetimes=["2024-03-24T10:00", "20240324"]))

    res = write_report.attach_write_report({"status": "ok"}, report)

    [diag] = res["warnings"]
    assert diag["code"] == "FIELD_DATETIME_INVALID"
    assert "'2024-03-24T10:00', '20240324'" in diag["message"]
