# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer footnote, field, index and bookmark edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from typing import Any

from tests.edit_checks.core import SAMPLE_TEXTS, Action, Call
from tests.edit_checks.writer_helpers import (
    comparable_block,
    list_delta,
    same_except,
    select_phrase,
    token,
    unique_word_candidates,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

FIXTURE_KEYS: dict[str, str] = {
    "update the indexes": "stale_toc",
    "change a contents row's link": "outline_link_toc",
    "clean up heading bookmarks": "mcp_bookmark",
}
LEFT_OUT: dict[str, str] = {
    "field_update_all": (
        "fields recompute as soon as their source changes, so refreshing them changes nothing that can be checked"
    ),
    "mail_merge_insert_field": "needs a data source registered in the LibreOffice profile",
}

_Maker = Callable[[WriterSnap, random.Random], "Call[WriterSnap, Allowed] | None"]

# Snapshot note kind and footnote_list note type.
_NOTE_KINDS = {"footnote": "Footnotes", "endnote": "Endnotes"}
_ONE_LINE_TEXTS = tuple(text for text in SAMPLE_TEXTS if "\n" not in text)
_LABELS = ("*", "†", "Note-A")
_INDEX = "<index>"
# Index entry rows, not the index title.
_ROW_STYLE_PREFIX = "Contents "
_ROW_TITLE_STYLE = "Contents Heading"


def _notes_of(view: WriterSnap, note_type: str) -> list[tuple[str, str]]:
    """``(label, text)`` of each note of *note_type* in ``footnote_list`` index order."""
    return [
        (label, "\n".join(el["text"] for el in els if "cells" not in el))
        for kind, label, els in view["parts"]["notes"]
        if kind == _NOTE_KINDS[note_type]
    ]


# --- footnote_insert, footnote_edit, footnote_delete, footnote_update_settings


def _make_insert_note(note_type: str, *, at_caret: bool = False, with_label: bool = False) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        candidates = unique_word_candidates(view)
        if not candidates:
            return None
        idx, word = rng.choice(candidates)
        text = f"{rng.choice(SAMPLE_TEXTS)} {token(rng, 'Nt')}"
        label = rng.choice(_LABELS) if with_label else ""
        args: dict[str, Any] = {"note": note_type, "text": text}
        if label:
            args["label"] = label
        if at_caret:
            if not select_phrase(view, word, caret=True, after=True):
                return None
        else:
            args["insert_after"] = word

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            removed, added = list_delta(_notes_of(before, note_type), _notes_of(after, note_type))
            if removed or added != [(label, text)]:
                return False
            para = after["body"][idx]
            return "cells" not in para and para["text"] == before["body"][idx]["text"].replace(
                word, f"{word}\x00fn\x00", 1
            )

        return Call(args=args, allowed=Allowed(replaced=1, parts=frozenset({"notes"})), landed=landed)

    return make


def _make_edit_note(note_type: str, what: str) -> _Maker:
    """Maker that edits the last note's text or label."""

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        notes = _notes_of(view, note_type)
        if not notes:
            return None
        index = len(notes) - 1
        label, text = notes[index]
        args: dict[str, Any] = {"note": note_type, "index": index}
        if what == "text":
            text = f"{rng.choice(_ONE_LINE_TEXTS)} {token(rng, 'Ed')}"
            args["text"] = text
        else:
            label = rng.choice(_LABELS)
            args["label"] = label
        expected = [*notes[:index], (label, text)]

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            body_texts = [[b["text"] for b in snap["body"] if "cells" not in b] for snap in (before, after)]
            return _notes_of(after, note_type) == expected and body_texts[0] == body_texts[1]

        # The note's mark in the body records the note's text, so that one paragraph changes with it.
        return Call(args=args, allowed=Allowed(replaced=1, parts=frozenset({"notes"})), landed=landed)

    return make


def _make_delete_note(note_type: str) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        notes = _notes_of(view, note_type)
        if not notes:
            return None
        index = len(notes) - 1

        def markers(snap: WriterSnap) -> int:
            return sum(block["text"].count("\x00fn\x00") for block in snap["body"] if "cells" not in block)

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            return _notes_of(after, note_type) == notes[:index] and markers(after) == markers(before) - 1

        return Call(
            args={"note": note_type, "index": index},
            allowed=Allowed(replaced=1, parts=frozenset({"notes"})),
            landed=landed,
        )

    return make


def _make_note_settings(note_type: str) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        start_at = rng.choice((1, 5, 32768))
        updates = {
            "Prefix": rng.choice(("[", "(", "Note ")),
            "Suffix": rng.choice(("]", ")", ".")),
            "StartAt": start_at,
            "NumberingType": rng.choice((0, 1, 2)),
        }
        # The document stores StartAt as an offset from 1.
        expected = {**updates, "StartAt": start_at - 1}

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            b_all, a_all = before["parts"]["note_settings"], after["parts"]["note_settings"]
            return (
                all(a_all[note_type].get(key) == value for key, value in expected.items())
                and same_except(b_all[note_type], a_all[note_type], set(expected))
                and same_except(b_all, a_all, {note_type})
            )

        return Call(
            args={"note": note_type, "properties": updates},
            allowed=Allowed(parts=frozenset({"note_settings"})),
            landed=landed,
        )

    return make


# --- field_insert, field_delete -----------------------------------------------

_FIELD_TYPES = ("PageNumber", "PageCount", "Author")


def _count_field_runs(view: WriterSnap) -> int:
    """Count field portions in the body, its tables, and every header and footer."""

    def count(blocks: Sequence[dict[str, Any]]) -> int:
        total = 0
        for block in blocks:
            if "cells" in block:
                total += sum(count(els) for _name, _props, els in block["cells"])
            else:
                total += sum(1 for run in block["runs"] if run[0] == "TextField")
        return total

    total = count(view["body"])
    for part in ("header", "footer"):
        total += sum(count(els) for els in view["parts"][part]["regions"].values())
    return total


def _position_target(view: WriterSnap, rng: random.Random) -> tuple[dict[str, Any], bool] | None:
    """Draw ``beginning``, ``end`` or ``selection``, placing the caret for the last one."""
    target = rng.choice(("beginning", "end", "selection"))
    if target == "selection":
        words = unique_word_candidates(view)
        if not words or not select_phrase(view, rng.choice(words)[1], caret=True, after=True):
            return None
    return {"target": target}, target != "selection"


def _make_insert_field(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    drawn = _position_target(view, rng)
    if drawn is None:
        return None
    args = {"field": rng.choice(_FIELD_TYPES), **drawn[0]}

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return _count_field_runs(after) == _count_field_runs(before) + 1

    return Call(args=args, allowed=Allowed(replaced=1), landed=landed)


def _make_field_over_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = unique_word_candidates(view)
    if not candidates:
        return None
    idx, word = rng.choice(candidates)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        para = after["body"][idx]
        return (
            _count_field_runs(after) == _count_field_runs(before) + 1
            and "cells" not in para
            and word not in para["text"]
        )

    return Call(
        args={"field": rng.choice(_FIELD_TYPES), "target": "search", "old_content": word},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_field(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    read = view["read"]("field_list")
    if not read.get("fields"):
        return None
    field_id = read["fields"][-1]["id"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return _count_field_runs(after) < _count_field_runs(before)

    return Call(
        args={"ids": [field_id]},
        allowed=Allowed(replaced=1, parts=frozenset({"header", "footer"})),
        landed=landed,
    )


# --- index_create, index_add_mark, index_update_all, TOC entries --------------


def _outside_index(view: WriterSnap) -> list[dict[str, Any]]:
    return [
        comparable_block(block)
        for block, section in zip(view["body"], view["body_sections"])
        if section != _INDEX
    ]


def _plain_text_outside_index(view: WriterSnap) -> str:
    # Splitting a paragraph trims the space at the cut, so spaces are left out.
    return "".join(block["text"] for block in _outside_index(view) if "cells" not in block).replace(" ", "")


def _index_rows(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    return [
        (idx, block)
        for idx, (block, section) in enumerate(zip(view["body"], view["body_sections"]))
        if section == _INDEX
        and block["ParaStyleName"].startswith(_ROW_STYLE_PREFIX)
        and block["ParaStyleName"] != _ROW_TITLE_STYLE
    ]


def _make_create_index(kind: str, *, over_text: bool = False) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        args: dict[str, Any] = {"kind": kind, "title": f"Index {token(rng, 'Ix')}"}
        removed_word = ""
        if over_text:
            candidates = [
                (idx, word) for idx, word in unique_word_candidates(view) if view["body_sections"][idx] is None
            ]
            if not candidates:
                return None
            _idx, removed_word = rng.choice(candidates)
            args.update(target="search", old_content=removed_word)
        else:
            drawn = _position_target(view, rng)
            if drawn is None:
                return None
            args.update(drawn[0])

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            return (
                after["parts"]["indexes"] == before["parts"]["indexes"] + 1
                and _plain_text_outside_index(after) == _plain_text_outside_index(before).replace(removed_word, "", 1)
            )

        return Call(
            args=args,
            allowed=Allowed(
                replaced=1, added=60, parts=frozenset({"indexes", "sections", "section_names"})
            ),
            landed=landed,
        )

    return make


def _make_add_mark(kind: str) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        mark = f"{rng.choice(_ONE_LINE_TEXTS)} {token(rng, 'Mk')}"
        args: dict[str, Any] = {"kind": kind, "text": mark}
        if kind == "bibliography":
            args.update(target=rng.choice(("beginning", "end")), author="Ada", title="On Testing", year=1999)
        else:
            candidates = unique_word_candidates(view)
            if not candidates:
                return None
            _idx, word = rng.choice(candidates)
            if kind == "alphabetical":
                args.update(target="search", old_content=word, primary_key=rng.choice(("", "Keys")))
            elif select_phrase(view, word):
                args["target"] = "selection"
            else:
                return None

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if kind == "bibliography":
                return _count_field_runs(after) == _count_field_runs(before) + 1
            removed, added = list_delta(before["parts"]["index_marks"], after["parts"]["index_marks"])
            return not removed and len(added) == 1

        return Call(
            args=args,
            allowed=Allowed(replaced=1, parts=frozenset({"index_marks"})),
            landed=landed,
        )

    return make


def _make_update_indexes(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    rows = _index_rows(view)
    titles = {row["text"].split("\t")[0] for _idx, row in rows}
    missing = [
        block["text"]
        for block, section in zip(view["body"], view["body_sections"])
        if "cells" not in block
        and section != _INDEX
        and block["ParaStyleName"].startswith("Heading")
        and block["text"] not in titles
    ]
    if not missing:
        return None

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        new_titles = {row["text"].split("\t")[0] for _idx, row in _index_rows(after)}
        return set(missing) <= new_titles and _outside_index(after) == _outside_index(before)

    return Call(args={}, allowed=Allowed(replaced=len(rows), added=20), landed=landed)


def _rows_changed(before: WriterSnap, after: WriterSnap) -> tuple[list[str], list[str]]:
    return list_delta(
        [row["text"] for _idx, row in _index_rows(before)], [row["text"] for _idx, row in _index_rows(after)]
    )


def _make_insert_toc_entry(position: str) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        rows = _index_rows(view)
        if not rows:
            return None
        title = f"{rng.choice(_ONE_LINE_TEXTS)} {token(rng, 'Row')}"
        page = rng.choice(("1", "42", "999"))
        line = f"{title}\t{page}"
        args: dict[str, Any] = {"content": line, "position": position, "level": rng.choice((1, 2, 10))}
        order = [row["text"] for _idx, row in rows]
        if position != "end":
            at = rng.randrange(len(order))
            args["old_content"] = order[at].split("\t")[0]
        else:
            at = len(order) - 1
        expected = order[: at + (position != "before")] + [line] + order[at + (position != "before") :]

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            removed, added = list_delta(before["parts"]["char_styles"], after["parts"]["char_styles"])
            # A new row copies its neighbour's link character style.
            return (
                [row["text"] for _idx, row in _index_rows(after)] == expected
                and not removed
                and all(entry[0] == line for entry in added)
            )

        return Call(args=args, allowed=Allowed(added=1, parts=frozenset({"char_styles"})), landed=landed)

    return make


def _make_refresh_toc_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    rows = _index_rows(view)
    if not rows:
        return None
    idx, row = rng.choice(rows)
    old = row["text"].split("\t")[0]
    new = f"{rng.choice(_ONE_LINE_TEXTS)} {token(rng, 'Row')}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        removed, added = _rows_changed(before, after)
        return removed == [row["text"]] and added == [row["text"].replace(old, new, 1)]

    return Call(args={"old_content": old, "content": new}, allowed=Allowed(replaced=1), landed=landed)


def _row_links(block: dict[str, Any]) -> set[str]:
    return {
        url for run in block["runs"] if run[0] == "text" and (url := dict(run[1]).get("HyperLinkURL"))
    }


def _make_refresh_toc_link(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    # The tool retargets only an outline link.
    rows = [
        (idx, row)
        for idx, row in _index_rows(view)
        if len(_row_links(row)) == 1 and next(iter(_row_links(row))).endswith("|outline")
    ]
    headings = [
        block["text"]
        for block, section in zip(view["body"], view["body_sections"])
        if "cells" not in block and section != _INDEX and block["ParaStyleName"].startswith("Heading")
    ]
    if not rows or not headings:
        return None
    idx, row = rng.choice(rows)
    title = row["text"].split("\t")[0]
    others = [url for heading in headings if (url := f"#{heading}|outline") not in _row_links(row)]
    url = rng.choice(others)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        rows_after = dict(_index_rows(after))
        return idx in rows_after and rows_after[idx]["text"] == row["text"] and _row_links(rows_after[idx]) == {url}

    return Call(
        args={"old_content": title, "content": title, "hyperlink_url": url},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_toc_entry(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    rows = _index_rows(view)
    if not rows:
        return None
    _idx, row = rng.choice(rows)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return _rows_changed(before, after) == ([row["text"]], [])

    return Call(args={"old_content": row["text"].split("\t")[0]}, allowed=Allowed(removed=1), landed=landed)


# --- bookmark_create, bookmark_rename, bookmark_delete, bookmark_cleanup ------

_BOOKMARK_PARTS = frozenset({"bookmarks"})


def _draw_bookmark_name(rng: random.Random) -> str:
    return rng.choice(("m", "Clause 4 — résumé ", "Long " + "name " * 20)) + token(rng, "Bm")


def _make_create_bookmark(*, spanning: bool) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        candidates = unique_word_candidates(view)
        if not candidates:
            return None
        _idx, word = rng.choice(candidates)
        if not select_phrase(view, word, caret=not spanning):
            return None
        name = _draw_bookmark_name(rng)
        expected = (True, word) if spanning else (False, "")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            b_marks, a_marks = before["parts"]["bookmarks"], after["parts"]["bookmarks"]
            return a_marks == {**b_marks, name: expected}

        return Call(args={"name": name}, allowed=Allowed(parts=_BOOKMARK_PARTS), landed=landed)

    return make


def _make_rename_bookmark(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    names = sorted(view["parts"]["bookmarks"])
    if not names:
        return None
    old = names[-1]
    new = _draw_bookmark_name(rng)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        marks = dict(before["parts"]["bookmarks"])
        marks[new] = marks.pop(old)
        return after["parts"]["bookmarks"] == marks

    return Call(args={"old_name": old, "new_name": new}, allowed=Allowed(parts=_BOOKMARK_PARTS), landed=landed)


def _make_delete_bookmark(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    names = sorted(view["parts"]["bookmarks"])
    if not names:
        return None
    name = names[-1]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return after["parts"]["bookmarks"] == {k: v for k, v in before["parts"]["bookmarks"].items() if k != name}

    return Call(args={"name": name}, allowed=Allowed(parts=_BOOKMARK_PARTS), landed=landed)


def _make_cleanup_bookmarks(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not any(name.startswith("_mcp_") for name in view["parts"]["bookmarks"]):
        return None

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        kept = {k: v for k, v in before["parts"]["bookmarks"].items() if not k.startswith("_mcp_")}
        return after["parts"]["bookmarks"] == kept

    return Call(args={}, allowed=Allowed(parts=_BOOKMARK_PARTS), landed=landed)


_INDEX_KINDS = ("toc", "alphabetical", "user", "illustration", "table", "object", "bibliography")

NOTE_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    Action("add an endnote", "footnote_insert", "notes", _make_insert_note("endnote")),
    Action("add a footnote at the caret", "footnote_insert", "notes", _make_insert_note("footnote", at_caret=True)),
    Action("add an endnote at the caret", "footnote_insert", "notes", _make_insert_note("endnote", at_caret=True)),
    Action("add a footnote with its own label", "footnote_insert", "notes", _make_insert_note("footnote", with_label=True)),
    Action("add an endnote with its own label", "footnote_insert", "notes", _make_insert_note("endnote", with_label=True)),
    Action("edit a footnote's text", "footnote_edit", "notes", _make_edit_note("footnote", "text")),
    Action("edit an endnote's text", "footnote_edit", "notes", _make_edit_note("endnote", "text")),
    Action("give a footnote a label", "footnote_edit", "notes", _make_edit_note("footnote", "label")),
    Action("give an endnote a label", "footnote_edit", "notes", _make_edit_note("endnote", "label")),
    Action("delete a footnote", "footnote_delete", "notes", _make_delete_note("footnote")),
    Action("delete an endnote", "footnote_delete", "notes", _make_delete_note("endnote")),
    Action("change the footnote settings", "footnote_update_settings", "notes", _make_note_settings("footnote")),
    Action("change the endnote settings", "footnote_update_settings", "notes", _make_note_settings("endnote")),
    Action("insert a field at a position", "field_insert", "notes", _make_insert_field),
    Action("insert a field in place of text", "field_insert", "notes", _make_field_over_text),
    Action("delete a field", "field_delete", "notes", _make_delete_field),
    *[
        Action(f"create a {kind} index", "index_create", "notes", _make_create_index(kind))
        for kind in _INDEX_KINDS
    ],
    Action("create an index in place of text", "index_create", "notes", _make_create_index("alphabetical", over_text=True)),
    *[
        Action(f"add a {kind} index mark", "index_add_mark", "notes", _make_add_mark(kind))
        for kind in ("alphabetical", "user", "bibliography")
    ],
    Action("update the indexes", "index_update_all", "notes", _make_update_indexes),
    *[
        Action(f"insert a contents row {position}", "index_insert_toc_entry", "notes", _make_insert_toc_entry(position))
        for position in ("before", "after", "end")
    ],
    Action("change a contents row's text", "index_refresh_toc_entry", "notes", _make_refresh_toc_text),
    Action("change a contents row's link", "index_refresh_toc_entry", "notes", _make_refresh_toc_link),
    Action("delete a contents row", "index_delete_toc_entry", "notes", _make_delete_toc_entry),
    Action("bookmark a selection", "bookmark_create", "notes", _make_create_bookmark(spanning=True)),
    Action("bookmark the caret", "bookmark_create", "notes", _make_create_bookmark(spanning=False)),
    Action("rename a bookmark", "bookmark_rename", "notes", _make_rename_bookmark),
    Action("delete a bookmark", "bookmark_delete", "notes", _make_delete_bookmark),
    Action("clean up heading bookmarks", "bookmark_cleanup", "notes", _make_cleanup_bookmarks),
]
