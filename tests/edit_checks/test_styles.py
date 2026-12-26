# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer style edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.styles import STYLE_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot, writer_differences
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME
from tests.edit_checks.writer_helpers import plain_unique_paragraphs


def test_style_actions_are_registered() -> None:
    names = {action.name for action in STYLE_ACTIONS}
    assert "create a conditional paragraph style" in names
    assert "format character properties by selection" in names
    assert "import only missing styles" in names
    assert names <= set(ACTIONS_BY_NAME)


def test_style_create_returns_none_without_a_style_catalog() -> None:
    empty = {"body": [], "parts": {}}
    assert ACTIONS_BY_NAME["create a paragraph style"].make(empty, random.Random(0)) is None


def test_whole_doc_style_rejects_destroyed_paragraph_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["apply a paragraph style to the whole document"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    style = call.args["style"]
    after["body"][0]["ParaStyleName"] = style
    for idx in (1, 2, 3):
        after["body"][idx]["text"] = ""
        after["body"][idx]["runs"] = []
    assert call.landed(before, after) is False


def test_update_emphasis_rejects_destroyed_paragraph_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["update a character style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["CharacterStyles"]["Emphasis"]["CharColor"] = int(call.args["property_updates"]["CharColor"][1:], 16)
    for idx in (1, 2, 3):
        after["body"][idx]["text"] = ""
        after["body"][idx]["runs"] = []
    assert call.landed(before, after) is False


def test_create_style_rejects_missing_weight_and_recolored_heading() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["create a paragraph style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    name = call.args["style"]
    after["parts"]["styles"]["ParagraphStyles"][name] = {"CharWeight": 100.0}
    after["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {
        **before["parts"]["styles"]["ParagraphStyles"]["Heading 1"],
        "CharColor": 0xFF0000,
    }
    after["body"][1]["ParaStyleName"] = "Standard"
    assert call.landed(before, after) is False


def test_import_missing_rejects_overwritten_heading() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["import only missing styles"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["ParagraphStyles"]["AgentImported"] = {"CharWeight": 150.0}
    after["parts"]["styles"]["ParagraphStyles"]["Heading 3"] = {
        **before["parts"]["styles"]["ParagraphStyles"]["Heading 3"],
        "CharColor": 0xFF0000,
    }
    assert call.landed(before, after) is False


def test_clone_page_style_reads_used_standard_from_page_parts() -> None:
    before = sample_writer_snapshot()
    before["parts"]["styles"]["PageStyles"] = {}
    before["parts"]["page"]["styles"]["Standard"] = {"LeftMargin": 2000}
    before["parts"]["header"]["on"]["Standard"] = True
    before["parts"]["header"]["props"] = {"Standard": {"HeaderHeight": 500, "FirstIsShared": True}}
    before["parts"]["footer"]["on"]["Standard"] = True
    before["parts"]["footer"]["props"] = {"Standard": {"FooterHeight": 400}}
    call = ACTIONS_BY_NAME["clone a page style with its headers"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["PageStyles"][call.args["new_style"]] = {
        "LeftMargin": 2000,
        "HeaderIsOn": True,
        "HeaderHeight": 500,
        "FirstIsShared": True,
        "FooterIsOn": True,
        "FooterHeight": 400,
        "FollowStyle": call.args["new_style"],
    }
    assert call.landed(before, after) is True
    after["parts"]["styles"]["PageStyles"][call.args["new_style"]]["LeftMargin"] = 1000
    assert call.landed(before, after) is False


def test_reset_direct_formatting_rejects_colour_cleared_too() -> None:
    before = sample_writer_snapshot()
    crimson = next(b for b in before["body"] if "cells" not in b and "crimson" in b["text"])
    crimson["runs"] = [
        ("text", (), crimson["text"].split("crimson", 1)[0]),
        ("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), "crimson"),
        ("text", (), crimson["text"].split("crimson", 1)[1]),
    ]
    call = ACTIONS_BY_NAME["reset direct formatting"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    target = next(b for b in after["body"] if "cells" not in b and "crimson" in b["text"])
    target["runs"] = [
        ("text", (), target["text"].split("crimson", 1)[0]),
        ("text", (("CharWeight", 100.0),), "crimson"),
        ("text", (), target["text"].split("crimson", 1)[1]),
    ]
    assert call.landed(before, after) is False


def _apply_para_style(snap: dict, style: str) -> dict:
    after = copy.deepcopy(snap)

    def walk(block: dict) -> None:
        if "cells" in block:
            cells = []
            for name, props, els in block["cells"]:
                new_els = []
                for el in els:
                    cloned = copy.deepcopy(el)
                    walk(cloned)
                    new_els.append(cloned)
                cells.append((name, props, new_els))
            block["cells"] = cells
            return
        block["ParaStyleName"] = style

    for block in after["body"]:
        walk(block)
    return after


def test_whole_doc_text_body_allows_outline_headings_to_drop_numbering() -> None:
    before = sample_writer_snapshot()
    before["body"][0]["NumberingStyleName"] = "Outline"
    before["body"][0]["NumberingLevel"] = 0
    before["body"][9]["NumberingStyleName"] = "Outline"
    before["body"][9]["NumberingLevel"] = 1
    call = ACTIONS_BY_NAME["apply Text body to the whole document"].make(before, random.Random(5))
    assert call is not None
    assert call.args["style"] == "Text body"
    after = _apply_para_style(before, "Text body")
    after["body"][0]["NumberingStyleName"] = ""
    after["body"][9]["NumberingStyleName"] = ""
    after["body"][9]["NumberingLevel"] = 0
    assert call.landed(before, after) is True
    after["body"][10]["NumberingStyleName"] = ""
    after["body"][10]["NumberingLevel"] = None
    after["body"][10]["ListLabelString"] = ""
    assert call.landed(before, after) is False


def test_whole_doc_style_rejects_lost_bold_italics_and_mixed_alignment() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["apply a paragraph style to the whole document"].make(before, random.Random(3))
    assert call is not None
    after = _apply_para_style(before, call.args["style"])
    crimson = next(b for b in after["body"] if "cells" not in b and "crimson" in b["text"])
    crimson["runs"] = [("text", (("CharPosture", "ITALIC"),), crimson["text"])]
    crimson["ParaAdjust"] = 3
    after["body"][2]["ParaAdjust"] = 0
    assert call.landed(before, after) is False


def test_format_paragraph_by_search_rejects_extra_colour_and_indent() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["format paragraph properties by search"].make(before, random.Random(7))
    assert call is not None
    after = copy.deepcopy(before)
    idx = next(i for i, block in enumerate(before["body"]) if "cells" not in block and block["text"] == call.args["old_content"])
    after["body"][idx]["ParaAdjust"] = 3
    after["body"][idx]["CharColor"] = 0xC00000
    after["body"][idx]["ParaLeftMargin"] = 500
    assert call.landed(before, after) is False


def test_apply_style_by_selection_rejects_extra_colour_and_indent() -> None:
    before = sample_writer_snapshot()
    rng = random.Random(7)
    paras = plain_unique_paragraphs(
        before, skip_lists=True, skip_anchored=True, skip_comments=True, skip_bookmarks=True, skip_non_text_runs=True
    )
    target, _para = rng.choice(paras)
    call = ACTIONS_BY_NAME["apply a paragraph style by selection"].make(before, random.Random(7))
    assert call is not None
    after = copy.deepcopy(before)
    after["body"][target]["ParaStyleName"] = call.args["style"]
    after["body"][target]["CharColor"] = 0xC00000
    after["body"][target]["ParaLeftMargin"] = 500
    assert call.landed(before, after) is False


def test_format_numbering_rejects_extra_colour_and_indent() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["format numbering"].make(before, random.Random(7))
    assert call is not None
    after = copy.deepcopy(before)
    idx = next(i for i, block in enumerate(before["body"]) if "cells" not in block and block["text"] == call.args["old_content"])
    after["body"][idx]["NumberingStyleName"] = "List 1"
    after["body"][idx]["CharColor"] = 0xC00000
    after["body"][idx]["ParaLeftMargin"] = 500
    assert call.landed(before, after) is False


def test_update_paragraph_style_rejects_lost_parent_and_weight() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["update a paragraph style"].make(before, random.Random(3))
    assert call is not None
    style = call.args["style"]
    after = copy.deepcopy(before)
    size = call.args["property_updates"]["CharHeight"]
    old = before["parts"]["styles"]["ParagraphStyles"][style]
    after["parts"]["styles"]["ParagraphStyles"][style] = {**old, "CharHeight": size}
    for block in after["body"]:
        if "cells" not in block and block.get("ParaStyleName") == style:
            look = dict(block["runs"][0][1]) if block["runs"] else {}
            look["CharHeight"] = size
            block["runs"] = [("text", tuple(sorted(look.items())), block["text"])]
    assert call.landed(before, after) is True
    style_only = copy.deepcopy(before)
    style_only["parts"]["styles"]["ParagraphStyles"][style] = {**old, "CharHeight": size}
    assert call.landed(before, style_only) is False
    after["parts"]["styles"]["ParagraphStyles"][style] = {"CharHeight": size, "CharWeight": 100.0}
    assert call.landed(before, after) is False


def test_whole_doc_style_accepts_merged_bold_run() -> None:
    before = sample_writer_snapshot()
    crimson = next(b for b in before["body"] if "cells" not in b and "crimson" in b["text"])
    pre, post = crimson["text"].split("crimson", 1)
    crimson["runs"] = [
        ("text", (), pre),
        ("text", (("CharWeight", 150.0),), "crimson"),
        ("text", (), post),
    ]
    call = ACTIONS_BY_NAME["apply a paragraph style to the whole document"].make(before, random.Random(3))
    assert call is not None
    after = _apply_para_style(before, call.args["style"])
    merged = next(b for b in after["body"] if "cells" not in b and "crimson" in b["text"])
    merged["runs"] = [("text", (("CharWeight", 150.0),), merged["text"])]
    assert call.landed(before, after) is True
    lost = copy.deepcopy(after)
    lost_para = next(b for b in lost["body"] if "cells" not in b and "crimson" in b["text"])
    lost_para["runs"] = [("text", (), lost_para["text"])]
    assert call.landed(before, lost) is False


def test_whole_doc_style_allows_title_to_lose_heading_colour() -> None:
    before = sample_writer_snapshot()
    color = 0x1F4E79
    before["parts"]["styles"]["ParagraphStyles"]["Heading 1"]["CharColor"] = color
    before["body"][0]["runs"] = [("text", (("CharColor", color),), before["body"][0]["text"])]
    call = ACTIONS_BY_NAME["apply a paragraph style to the whole document"].make(before, random.Random(3))
    assert call is not None
    after = _apply_para_style(before, call.args["style"])
    after["body"][0]["runs"] = [("text", (), after["body"][0]["text"])]
    assert call.landed(before, after) is True
    after_wrong = copy.deepcopy(after)
    after_wrong["body"][1]["runs"] = [("text", (("CharColor", 0xC00000),), after_wrong["body"][1]["text"])]
    assert call.landed(before, after_wrong) is False
    after_red = copy.deepcopy(after)
    after_red["body"][0]["runs"] = [("text", (("CharColor", 0xFF0000),), after_red["body"][0]["text"])]
    assert call.landed(before, after_red) is False


def _recolor_snapshot_text(snap: dict, color: int, *, keep_theme: bool) -> dict:
    after = copy.deepcopy(snap)

    def walk(block: dict) -> None:
        if "cells" in block:
            for _name, _props, els in block["cells"]:
                for el in els:
                    walk(el)
            return
        new_runs = []
        for run in block.get("runs", []):
            if run[0] != "text":
                new_runs.append(run)
                continue
            look = dict(run[1])
            if str(run[2]).strip() and not look.get("HyperLinkURL"):
                look["CharColor"] = color
                if not keep_theme:
                    look.pop("CharColorTheme", None)
            new_runs.append(("text", tuple(sorted(look.items())), run[2]))
        block["runs"] = new_runs

    for block in after["body"]:
        walk(block)
    return after


def test_theme_cleared_is_accepted_and_theme_kept_is_rejected() -> None:
    before = sample_writer_snapshot()
    whole = ACTIONS_BY_NAME["format character properties on the whole document"].make(before, random.Random(3))
    assert whole is not None
    color = int(whole.args["properties"]["CharColor"][1:], 16)
    cleared = _recolor_snapshot_text(before, color, keep_theme=False)
    kept = _recolor_snapshot_text(before, color, keep_theme=True)
    assert whole.landed(before, cleared) is True
    assert whole.landed(before, kept) is False

    overwrite = ACTIONS_BY_NAME["import styles and overwrite"].make(before, random.Random(3))
    assert overwrite is not None
    old_heading = before["parts"]["styles"]["ParagraphStyles"]["Heading 1"]
    after_cleared = copy.deepcopy(before)
    after_cleared["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {
        **old_heading,
        "CharColor": 0x00AA00,
        "CharColorTheme": -1,
    }
    after_cleared["parts"]["styles"]["ParagraphStyles"]["AgentImported"] = {"CharWeight": 150.0}
    after_cleared["body"][0]["runs"] = [("text", (("CharColor", 0x00AA00),), after_cleared["body"][0]["text"])]
    after_kept = copy.deepcopy(after_cleared)
    after_kept["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {
        **old_heading,
        "CharColor": 0x00AA00,
    }
    assert overwrite.landed(before, after_cleared) is True
    assert overwrite.landed(before, after_kept) is False


def test_clear_direct_accepts_theme_cleared_beside_crimson() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["apply a paragraph style and clear direct formatting"].make(before, random.Random(7))
    assert call is not None
    after = copy.deepcopy(before)
    target = next(b for b in after["body"] if "cells" not in b and "crimson" in b["text"])
    target["ParaStyleName"] = "Text body"
    target["runs"] = [("text", (), target["text"])]
    assert call.landed(before, after) is True
    kept = copy.deepcopy(before)
    kept_para = next(b for b in kept["body"] if "cells" not in b and "crimson" in b["text"])
    kept_para["ParaStyleName"] = "Text body"
    kept_para["runs"] = [
        ("text", (), "The "),
        next(run for run in kept_para["runs"] if run[0] == "text" and run[2] == "studio"),
        ("text", (), " delivers crimson hardware on schedule."),
    ]
    assert call.landed(before, kept) is False


def test_overwrite_import_rejects_missing_imported_style_and_lost_parent() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["import styles and overwrite"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {"CharColor": 0x00AA00}
    assert call.landed(before, after) is False


def test_conditional_style_rejects_missing_parent() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["create a conditional paragraph style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["ParagraphStyles"][call.args["style"]] = {
        "CharWeight": 150.0,
        "parent": "",
        "conditions": (("Table", "Text body"),),
    }
    assert call.landed(before, after) is False


def test_character_style_covers_only_the_word() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["apply a character style"].make(before, random.Random(3))
    assert call is not None
    word = call.args["old_content"]
    idx = next(i for i, block in enumerate(before["body"]) if "cells" not in block and word in block["text"])
    para_text = before["body"][idx]["text"]
    after = copy.deepcopy(before)
    after["parts"]["char_styles"] = ((para_text, word, "Strong Emphasis"),)
    assert call.landed(before, after) is True
    whole = copy.deepcopy(before)
    whole["parts"]["char_styles"] = ((para_text, para_text, "Strong Emphasis"),)
    assert call.landed(before, whole) is False
    extra = copy.deepcopy(after)
    extra["parts"]["char_styles"] = (
        (para_text, word, "Strong Emphasis"),
        (para_text, "hardware", "Strong Emphasis"),
    )
    assert call.landed(before, extra) is False


def test_character_style_skips_an_already_styled_word() -> None:
    before = sample_writer_snapshot()
    first = ACTIONS_BY_NAME["apply a character style"].make(before, random.Random(3))
    assert first is not None
    word = first.args["old_content"]
    idx = next(i for i, block in enumerate(before["body"]) if "cells" not in block and word in block["text"])
    before["parts"]["char_styles"] = ((before["body"][idx]["text"], word, "Strong Emphasis"),)
    second = ACTIONS_BY_NAME["apply a character style"].make(before, random.Random(3))
    assert second is not None
    assert second.args["old_content"] != word


def test_recolor_accepts_merged_runs() -> None:
    before = sample_writer_snapshot()
    para = next(block for block in before["body"] if "cells" not in block and "crimson" in block["text"])
    para["runs"] = [
        ("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), "The studio delivers crimson"),
        ("text", (("CharColor", 0x1F4E79), ("CharWeight", 150.0)), " hardware on schedule."),
    ]
    call = ACTIONS_BY_NAME["format character properties on the whole document"].make(before, random.Random(3))
    assert call is not None
    color = int(call.args["properties"]["CharColor"][1:], 16)
    after = _recolor_snapshot_text(before, color, keep_theme=False)
    target = next(block for block in after["body"] if "cells" not in block and "crimson" in block["text"])
    target["runs"] = [("text", (("CharColor", color), ("CharWeight", 150.0)), target["text"])]
    assert call.landed(before, after) is True
    lost = copy.deepcopy(after)
    lost_para = next(block for block in lost["body"] if "cells" not in block and "crimson" in block["text"])
    lost_para["runs"] = [("text", (("CharColor", color),), lost_para["text"])]
    assert call.landed(before, lost) is False


def test_style_size_update_and_overwrite_import_keep_title_look() -> None:
    before = sample_writer_snapshot()
    title_look = dict(before["body"][0]["runs"][0][1])
    title_look["CharWeight"] = 150.0
    before["body"][0]["runs"] = [("text", tuple(sorted(title_look.items())), before["body"][0]["text"])]
    update = ACTIONS_BY_NAME["update a paragraph style"].make(before, random.Random(3))
    assert update is not None
    size = update.args["property_updates"]["CharHeight"]
    after = copy.deepcopy(before)
    style = update.args["style"]
    old = before["parts"]["styles"]["ParagraphStyles"][style]
    after["parts"]["styles"]["ParagraphStyles"][style] = {**old, "CharHeight": size}
    look = dict(after["body"][0]["runs"][0][1])
    look["CharHeight"] = size
    after["body"][0]["runs"] = [("text", tuple(sorted(look.items())), after["body"][0]["text"])]
    assert update.landed(before, after) is True
    dropped = copy.deepcopy(after)
    dropped_look = {k: v for k, v in dict(dropped["body"][0]["runs"][0][1]).items() if k != "CharWeight"}
    dropped["body"][0]["runs"] = [("text", tuple(sorted(dropped_look.items())), dropped["body"][0]["text"])]
    assert update.landed(before, dropped) is False

    overwrite = ACTIONS_BY_NAME["import styles and overwrite"].make(before, random.Random(3))
    assert overwrite is not None
    imported = copy.deepcopy(before)
    old_heading = before["parts"]["styles"]["ParagraphStyles"]["Heading 1"]
    imported["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {
        **old_heading,
        "CharColor": 0x00AA00,
        "CharColorTheme": -1,
    }
    imported["parts"]["styles"]["ParagraphStyles"]["AgentImported"] = {"CharWeight": 150.0}
    imported["body"][0]["runs"] = [("text", (("CharColor", 0x00AA00), ("CharWeight", 150.0)), imported["body"][0]["text"])]
    assert overwrite.landed(before, imported) is True
    lost_bold = copy.deepcopy(imported)
    lost_bold["body"][0]["runs"] = [("text", (("CharColor", 0x00AA00),), lost_bold["body"][0]["text"])]
    assert overwrite.landed(before, lost_bold) is False
    kept_theme = copy.deepcopy(imported)
    kept_theme["body"][0]["runs"] = [
        (
            "text",
            (("CharColor", 0x00AA00), ("CharColorTheme", title_look["CharColorTheme"]), ("CharWeight", 150.0)),
            kept_theme["body"][0]["text"],
        )
    ]
    assert overwrite.landed(before, kept_theme) is False
    recentred = copy.deepcopy(imported)
    recentred["body"][1]["ParaAdjust"] = 3
    assert overwrite.landed(before, recentred) is False


def test_page_style_clone_and_import_report_deleted_header() -> None:
    before = sample_writer_snapshot()
    clone = ACTIONS_BY_NAME["clone a page style with its headers"].make(before, random.Random(3))
    imported = ACTIONS_BY_NAME["import page styles"].make(before, random.Random(3))
    assert clone is not None and imported is not None
    after = copy.deepcopy(before)
    after["parts"]["header"]["regions"] = {}
    assert writer_differences(before, after, clone.allowed)
    assert writer_differences(before, after, imported.allowed)


def test_conditional_style_requires_its_rule() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["create a conditional paragraph style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["ParagraphStyles"][call.args["style"]] = {
        "CharWeight": 150.0,
        "parent": "Standard",
        "conditions": (("Table", "Text body"),),
    }
    assert call.landed(before, after) is True
    missing = copy.deepcopy(after)
    del missing["parts"]["styles"]["ParagraphStyles"][call.args["style"]]["conditions"]
    assert call.landed(before, missing) is False
