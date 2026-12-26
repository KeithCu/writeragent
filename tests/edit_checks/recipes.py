# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Data-driven Writer document recipes, UNO builder, snapshot verifier, and random generator."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import uno
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.framework.uno_context import enum_has_more
from plugin.writer.range_copy import writer_cell_name
from tests.edit_checks.writer_actions import WriterSnap
from tests.testing_utils import logo_32_path
from tests.writer.doc_builders import (
    RESET_PARA_PROPS,
    add_comment,
    add_range_bookmark,
    body_elements,
    body_paragraphs,
    insert_footnote,
    insert_named_table,
    insert_page_number_field,
    insert_picture,
    insert_section,
    insert_text_frame,
    insert_toc,
    insert_watermark_shape,
    select_phrase,
    wipe_writer_doc,
)

# com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_PARAGRAPH_BREAK = 0
# com.sun.star.style.ParagraphAdjust.CENTER
_PARA_ADJUST_CENTER = 3
_MISSING_PIC_URL = "file:///nonexistent/writeragent-missing-picture.png"

PLACES: tuple[str, ...] = (
    "body",
    "list_item",
    "table_cell",
    "nested_table_cell",
    "header",
    "first_page_header",
    "footer",
    "footnote",
    "text_frame",
    "section",
)
_ALL_PLACES = frozenset(PLACES)
_FLOW_PLACES = _ALL_PLACES - frozenset({"list_item"})
_BODY_LIKE_PLACES = frozenset({"body", "section", "table_cell", "nested_table_cell"})
_NOTE_HOST_PLACES = frozenset({"body", "list_item", "table_cell", "nested_table_cell", "section"})
_HF_PLACES = frozenset({"header", "first_page_header", "footer"})

# Single compatibility table of what LibreOffice Writer can hold in each place.
# Both Recipe validation and random_recipe() draw exclusively from this table.
ALLOWED_PLACES: dict[str, frozenset[str]] = {
    "paragraph": _FLOW_PLACES,
    "formatted_paragraph": _FLOW_PLACES,
    "heading": frozenset({"body", "section", "table_cell", "nested_table_cell", "text_frame"}),
    "bullet_list": _FLOW_PLACES,
    "numbered_list": _FLOW_PLACES,
    "table": frozenset({"body", "section", "header", "first_page_header", "footer", "text_frame"}),
    "nested_table": frozenset({"table_cell"}),
    "picture": _ALL_PLACES - frozenset({"footnote"}),
    "link": _ALL_PLACES,
    "page_number": _ALL_PLACES,
    "footnote": _NOTE_HOST_PLACES,
    "comment": _NOTE_HOST_PLACES,
    "bookmark": _ALL_PLACES,
    "toc": frozenset({"body"}),
    "page_break": frozenset({"body"}),
    "section": frozenset({"body"}),
    "frame": frozenset({"body", "section", "list_item", "table_cell", "header", "first_page_header", "footer"}),
    "watermark": frozenset({"header", "first_page_header"}),
}
KINDS: tuple[str, ...] = tuple(ALLOWED_PLACES)
# Kinds that append their own top-level blocks to the body, in recipe order.
_BODY_BLOCK_KINDS = frozenset({"paragraph", "formatted_paragraph", "heading", "bullet_list", "numbered_list", "table", "page_break"})

# 100 distinct 5-8 letter words with no word a substring of any other, so Writer search
# actions (which match [A-Za-z]{4,} with substring uniqueness) can target every part.
_WORDS: tuple[str, ...] = (
    "acorn", "alder", "amber", "anvil", "apron", "aspen", "atlas", "badge", "barge", "basil",
    "birch", "bison", "bloom", "bluff", "bough", "boxer", "briar", "brine", "brook", "cairn",
    "camel", "cedar", "chalk", "chime", "cider", "clasp", "cliff", "cloak", "clover", "cobalt",
    "comet", "coral", "crane", "creek", "crest", "crown", "cypress", "daisy", "delta", "dingo",
    "drift", "druid", "eagle", "ebony", "egret", "elder", "ember", "fable", "falcon", "ferry",
    "finch", "fjord", "flint", "flora", "flute", "forge", "frost", "gable", "garnet", "gecko",
    "glade", "gleam", "goose", "gorse", "granite", "grove", "harbor", "hazel", "heath", "heron",
    "holly", "hound", "ivory", "jasper", "juniper", "kayak", "kelp", "kestrel", "knoll", "larch",
    "laurel", "lemur", "lilac", "linden", "llama", "lotus", "magpie", "maple", "marsh", "meadow",
    "mirth", "mocha", "moose", "myrtle", "nectar", "newt", "nickel", "nutmeg", "ochre", "olive",
)


def _int_option(opts: Mapping[str, Any], key: str, default: int, *, kind: str) -> int:
    """Read an integer option from *opts*, raising ``ValueError`` for non-int values (including bool/None)."""
    if key not in opts:
        return default
    val = opts[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{kind} option {key!r} must be an integer, got {val!r}")
    return val


def _alpha_code(num: int) -> str:
    """Encode non-negative *num* as a fixed-width lowercase alphabetic tag."""
    chars: list[str] = []
    n = num
    for _idx in range(3):
        chars.append(chr(ord("a") + (n % 26)))
        n //= 26
    return "".join(reversed(chars))


@dataclass(frozen=True)
class Part:
    """One document element in a :class:`Recipe`, placed in document order."""

    kind: str
    place: str = "body"
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", dict(self.options))

    def to_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"kind": self.kind, "place": self.place}
        if self.options:
            entry["options"] = dict(self.options)
        return entry

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Part:
        if not isinstance(raw, Mapping) or "kind" not in raw:
            raise ValueError(f"invalid recipe part: {raw!r}")
        opts = raw.get("options", {})
        if not isinstance(opts, Mapping):
            raise ValueError(f"part options must be a mapping, got {type(opts).__name__}")
        return cls(
            kind=str(raw["kind"]),
            place=str(raw.get("place", "body")),
            options=dict(opts),
        )


def validate_part(part: Part) -> None:
    """Raise ``ValueError`` with a clear message when *part* cannot exist in LibreOffice Writer."""
    if part.kind not in ALLOWED_PLACES:
        raise ValueError(f"unknown part kind {part.kind!r}; valid kinds: {', '.join(KINDS)}")
    if part.place not in _ALL_PLACES:
        raise ValueError(f"unknown place {part.place!r}; valid places: {', '.join(PLACES)}")
    allowed = ALLOWED_PLACES[part.kind]
    if part.place not in allowed:
        valid_places = ", ".join(p for p in PLACES if p in allowed)
        raise ValueError(
            f"LibreOffice cannot hold {part.kind!r} in {part.place!r} (allowed places: {valid_places})"
        )

    opts = part.options
    if part.kind == "heading":
        level = _int_option(opts, "level", 1, kind=part.kind)
        if level not in (1, 2, 3):
            raise ValueError(f"heading level must be 1, 2, or 3, got {level!r}")
    elif part.kind in ("table", "nested_table"):
        rows = _int_option(opts, "rows", 2, kind=part.kind)
        cols = _int_option(opts, "cols", 2, kind=part.kind)
        if rows < 1 or cols < 1:
            raise ValueError(f"{part.kind} requires rows >= 1 and cols >= 1, got {rows}x{cols}")
        if opts.get("merged") and cols < 2:
            raise ValueError(f"merged {part.kind} requires cols >= 2, got {cols}")
        if opts.get("repeat_heading") and rows < 2:
            raise ValueError(f"repeated heading {part.kind} requires rows >= 2, got {rows}")
        if "cells" in opts:
            raw_cells = opts["cells"]
            if not isinstance(raw_cells, Mapping) or not raw_cells:
                raise ValueError(f"{part.kind} option 'cells' must be a non-empty mapping, got {raw_cells!r}")
    elif part.kind == "section":
        columns = _int_option(opts, "columns", 2, kind=part.kind)
        if columns < 1:
            raise ValueError(f"section columns must be >= 1, got {columns}")
    elif part.kind == "comment":
        paragraphs = _int_option(opts, "paragraphs", 1, kind=part.kind)
        if paragraphs not in (1, 2):
            raise ValueError(f"comment paragraphs must be 1 or 2, got {paragraphs}")
        if paragraphs == 2 and part.place not in _BODY_LIKE_PLACES:
            raise ValueError(f"two-paragraph comment cannot be placed in {part.place!r}")
    elif part.kind in ("picture", "frame"):
        for dim in ("width", "height"):
            if dim in opts and _int_option(opts, dim, 1, kind=part.kind) < 1:
                raise ValueError(f"{part.kind} option {dim!r} must be >= 1, got {opts[dim]!r}")
    elif part.kind == "bullet_list":
        if "items" in opts:
            items = opts["items"]
            if isinstance(items, list):
                if not items:
                    raise ValueError("bullet_list items list cannot be empty")
            elif _int_option(opts, "items", 2, kind=part.kind) < 1:
                raise ValueError(f"bullet_list requires at least 1 item, got {items!r}")
    elif part.kind == "numbered_list":
        raw_levels = opts.get("levels")
        if "levels" in opts:
            if not isinstance(raw_levels, list) or not raw_levels:
                raise ValueError(f"numbered_list levels must be a non-empty list of non-negative ints, got {raw_levels!r}")
            for entry in raw_levels:
                if isinstance(entry, bool) or not isinstance(entry, int) or entry < 0:
                    raise ValueError(
                        f"numbered_list option 'levels' entries must be non-negative integers, got {entry!r}"
                    )
        if "items" in opts:
            raw_items = opts["items"]
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError(f"numbered_list option 'items' must be a non-empty list, got {raw_items!r}")
            if raw_levels is not None and len(raw_items) != len(raw_levels):
                raise ValueError(
                    f"numbered_list items ({len(raw_items)}) and levels ({len(raw_levels)}) must have equal length"
                )


@dataclass(frozen=True)
class Recipe:
    """Plain-data description of a Writer test document."""

    name: str
    parts: tuple[Part, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("recipe name must be a non-empty string")
        parts_tuple = tuple(self.parts)
        if not parts_tuple:
            raise ValueError("recipe must contain at least one part")
        for part in parts_tuple:
            if not isinstance(part, Part):
                raise ValueError(f"recipe parts must be Part instances, got {type(part).__name__}")
            validate_part(part)
        object.__setattr__(self, "parts", parts_tuple)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "parts": [part.to_dict() for part in self.parts]}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Recipe:
        if not isinstance(raw, Mapping) or "name" not in raw or "parts" not in raw:
            raise ValueError("recipe JSON must be an object with 'name' and 'parts'")
        raw_parts = raw["parts"]
        if not isinstance(raw_parts, list):
            raise ValueError("recipe 'parts' must be a list")
        return cls(name=str(raw["name"]), parts=tuple(Part.from_dict(p) for p in raw_parts))

    @classmethod
    def from_json(cls, text: str) -> Recipe:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid recipe JSON: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ValueError("recipe JSON must be an object")
        return cls.from_dict(raw)


# --- Deterministic per-part text / identifier allocation --------------------


@dataclass(frozen=True)
class _PartSpec:
    """Expected texts, names, and attributes shared by :func:`build` and :func:`problems`."""

    index: int  # 1-based part number
    part: Part
    text: str = ""
    items: tuple[str, ...] = ()
    levels: tuple[int, ...] = ()
    cells: dict[str, str] = field(default_factory=dict)
    name: str = ""
    title: str | None = None
    url: str = ""
    author: str = ""
    content: str = ""
    phrase: str = ""
    width: int = 1200
    height: int = 1200


def _recipe_specs(recipe: Recipe) -> list[_PartSpec]:
    """Deterministically assign unique words and identifiers to every part of *recipe*."""
    slot = 0

    def next_word() -> str:
        nonlocal slot
        idx = slot
        slot += 1
        if idx < len(_WORDS):
            return _WORDS[idx]
        return f"word{_alpha_code(idx - len(_WORDS))}"

    def make_text(part_num: int, label: str = "") -> str:
        w = next_word()
        return f"{w.capitalize()} {label} p{part_num}" if label else f"{w.capitalize()} p{part_num}"

    specs: list[_PartSpec] = []
    for idx, part in enumerate(recipe.parts, start=1):
        opts = part.options
        kind = part.kind
        if kind == "paragraph":
            if opts.get("empty"):
                text = ""
            elif "text" in opts:
                text = str(opts["text"])
            else:
                text = make_text(idx)
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "formatted_paragraph":
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "heading":
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "bullet_list":
            raw_items = opts.get("items", 2)
            if isinstance(raw_items, list):
                items = tuple(str(x) for x in raw_items)
            else:
                items = tuple(make_text(idx) for _i in range(int(raw_items)))
            specs.append(_PartSpec(idx, part, items=items))
        elif kind == "numbered_list":
            raw_levels = opts.get("levels")
            raw_items = opts.get("items")
            if isinstance(raw_items, list):
                items = tuple(str(x) for x in raw_items)
                levels = tuple(int(v) for v in raw_levels) if raw_levels is not None else tuple(0 for _i in items)
            else:
                levels = tuple(int(v) for v in raw_levels) if raw_levels is not None else (0, 1)
                items = tuple(make_text(idx) for _i in levels)
            specs.append(_PartSpec(idx, part, items=items, levels=levels))
        elif kind in ("table", "nested_table"):
            rows = int(opts.get("rows", 2))
            cols = int(opts.get("cols", 2))
            merged = bool(opts.get("merged", False))
            name = str(opts["name"]) if "name" in opts else f"RecipeTable_{idx}"
            if "cells" in opts and isinstance(opts["cells"], Mapping):
                cells = {str(k): str(v) for k, v in opts["cells"].items()}
            else:
                cells = {}
                for r in range(rows):
                    for c in range(cols):
                        if merged and r == 0 and c > 0:
                            continue
                        cells[writer_cell_name(c, r)] = make_text(idx)
            specs.append(_PartSpec(idx, part, cells=cells, name=name))
        elif kind == "picture":
            name = str(opts["name"]) if "name" in opts else f"RecipePic_{idx}"
            # Keep BASIC_RECIPE's CharterLogo free of Title when custom name is given without title.
            title: str | None
            if "title" in opts:
                title = str(opts["title"])
            elif "name" in opts:
                title = None
            else:
                title = f"RecipePicTitle_{idx}"
            width = int(opts.get("width", 1000 + idx * 10))
            height = int(opts.get("height", 1000))
            specs.append(_PartSpec(idx, part, name=name, title=title, width=width, height=height))
        elif kind == "link":
            phrase = str(opts["phrase"]) if "phrase" in opts else make_text(idx)
            url = str(opts.get("url", f"https://example.invalid/p{idx}"))
            specs.append(_PartSpec(idx, part, phrase=phrase, url=url))
        elif kind == "page_number":
            text = str(opts["text"]) if "text" in opts else ("" if opts.get("inline") else make_text(idx))
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "footnote":
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "comment":
            author = str(opts.get("author", "Reviewer"))
            content = str(opts["content"]) if "content" in opts else make_text(idx)
            phrase = str(opts.get("phrase", ""))
            specs.append(_PartSpec(idx, part, author=author, content=content, phrase=phrase))
        elif kind == "bookmark":
            name = str(opts["name"]) if "name" in opts else f"RecipeMark_{idx}"
            phrase = str(opts.get("phrase", ""))
            specs.append(_PartSpec(idx, part, name=name, phrase=phrase))
        elif kind == "toc":
            title_str = str(opts.get("title", make_text(idx)))
            specs.append(_PartSpec(idx, part, text=title_str))
        elif kind == "page_break":
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            specs.append(_PartSpec(idx, part, text=text))
        elif kind == "section":
            name = str(opts.get("name", f"RecipeSection_{idx}"))
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            specs.append(_PartSpec(idx, part, name=name, text=text))
        elif kind == "frame":
            name = str(opts.get("name", f"RecipeFrame_{idx}"))
            title = str(opts.get("title", f"RecipeFrameTitle_{idx}"))
            text = str(opts["text"]) if "text" in opts else make_text(idx)
            width = int(opts.get("width", 4500 + idx * 10))
            height = int(opts.get("height", 2500))
            specs.append(_PartSpec(idx, part, name=name, title=title, text=text, width=width, height=height))
        elif kind == "watermark":
            name = str(opts.get("name", f"PowerPlusWaterMarkObject{idx}"))
            text = str(opts["text"]) if "text" in opts else make_text(idx).upper()
            specs.append(_PartSpec(idx, part, name=name, text=text))
    return specs


# --- UNO builder ------------------------------------------------------------


def _reset_cursor_props(cur: Any, default_style: str, dirty: set[str]) -> None:
    if "NumberingStyleName" in dirty:
        cur.setPropertyValue("NumberingStyleName", "")
    if "ParaStyleName" in dirty:
        cur.setPropertyValue("ParaStyleName", default_style)
    for prop in RESET_PARA_PROPS:
        if prop in dirty:
            cur.setPropertyToDefault(prop)


def _configure_table(tbl: Any, cols: int, *, merged: bool = False, repeat_heading: bool = False) -> None:
    """Apply optional row-0 merge and repeated-heading settings to *tbl*."""
    if merged and cols >= 2:
        tcur = tbl.createCursorByCellName("A1")
        tcur.goRight(cols - 1, True)
        tcur.mergeRange()
    if repeat_heading:
        tbl.setPropertyValue("RepeatHeadline", True)
        tbl.setPropertyValue("HeaderRowCount", 1)


def _nested_host_cell(outer: Any) -> Any:
    """Pick the cell of *outer* where nested tables live (avoiding A1 when another cell exists)."""
    cell_names = outer.getCellNames()
    host_name = "A2" if "A2" in cell_names else ("B1" if "B1" in cell_names else cell_names[0])
    return outer.getCellByName(host_name)


def _apply_cursor_content(
    text_obj: Any,
    cur: Any,
    content: str,
    *,
    style: str | None = None,
    bold_phrase: str | None = None,
    direct_format: bool = False,
    numbering_style: str | None = None,
    numbering_level: int = 0,
    break_type: str | None = None,
    page_desc: str | None = None,
) -> set[str]:
    """Write *content* and paragraph/run properties onto collapsed *cur* and return the set of dirtied properties."""
    dirty: set[str] = set()
    if style is not None:
        cur.setPropertyValue("ParaStyleName", style)
        dirty.add("ParaStyleName")
    if page_desc is not None:
        cur.setPropertyValue("PageDescName", page_desc)
        dirty.add("PageDescName")
    if break_type is not None:
        cur.setPropertyValue("BreakType", uno.Enum("com.sun.star.style.BreakType", break_type))
        dirty.add("BreakType")
    if content:
        cur.setString(content)
    if bold_phrase:
        start = content.index(bold_phrase)
        bcur = text_obj.createTextCursorByRange(cur.getStart())
        bcur.goRight(start, False)
        bcur.goRight(len(bold_phrase), True)
        bcur.setPropertyValue("CharWeight", 150.0)
        dirty.add("CharWeight")
    if direct_format:
        cur.setPropertyValue("ParaBottomMargin", 400)
        cur.setPropertyValue("ParaAdjust", _PARA_ADJUST_CENTER)
        cur.setPropertyValue("CharWeight", 150.0)
        dirty.update(("ParaBottomMargin", "ParaAdjust", "CharWeight"))
    if numbering_style is not None:
        cur.setPropertyValue("NumberingStyleName", numbering_style)
        dirty.add("NumberingStyleName")
        uno.invoke(cur, "setPropertyValue", ("NumberingLevel", uno.Any("short", numbering_level)))
    return dirty


class _TextFlow:
    """Sequential block appender for one ``XText`` (body, header, footer, cell, frame, or footnote)."""

    def __init__(self, doc: Any, xtext: Any, *, default_style: str = "Standard", unused_tail: bool = True) -> None:
        self.doc = doc
        self.text = xtext
        self.default_style = default_style
        self.unused_tail = unused_tail
        self.dirty: set[str] = set()
        self.has_para = not unused_tail

    def append_paragraph(
        self,
        content: str,
        *,
        style: str | None = None,
        bold_phrase: str | None = None,
        direct_format: bool = False,
        numbering_style: str | None = None,
        numbering_level: int = 0,
        break_type: str | None = None,
        page_desc: str | None = None,
    ) -> None:
        cur = self.text.createTextCursor()
        cur.gotoEnd(False)
        if self.unused_tail:
            self.unused_tail = False
        else:
            self.text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
            _reset_cursor_props(cur, style or self.default_style, self.dirty)
        self.dirty = _apply_cursor_content(
            self.text,
            cur,
            content,
            style=style,
            bold_phrase=bold_phrase,
            direct_format=direct_format,
            numbering_style=numbering_style,
            numbering_level=numbering_level,
            break_type=break_type,
            page_desc=page_desc,
        )
        self.has_para = True

    def _ensure_unused_tail(self) -> Any:
        cur = self.text.createTextCursor()
        cur.gotoEnd(False)
        if not self.unused_tail:
            self.text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
            _reset_cursor_props(cur, self.default_style, self.dirty)
            self.dirty = set()
            self.unused_tail = True
        return cur.getStart()

    def append_table(
        self,
        name: str,
        rows: int,
        cols: int,
        cells: dict[str, str],
        *,
        merged: bool = False,
        repeat_heading: bool = False,
    ) -> Any:
        at = self._ensure_unused_tail()
        tbl = insert_named_table(self.doc, name, rows, cols, cells, at=at)
        _configure_table(tbl, cols, merged=merged, repeat_heading=repeat_heading)
        return tbl

    def append_toc(self, title: str) -> Any:
        at = self._ensure_unused_tail()
        return insert_toc(self.doc, at, title=title)

    def ensure_host_para(self, fallback_text: str) -> Any:
        if self.unused_tail:
            self.append_paragraph(fallback_text)
        return body_paragraphs(self.text)[-1]


class _SectionFlow:
    """Block-appender view over the active ``TextSection`` in :class:`_RecipeBuilder`."""

    def __init__(self, builder: _RecipeBuilder) -> None:
        self._builder = builder

    def append_paragraph(
        self,
        content: str,
        *,
        style: str | None = None,
        bold_phrase: str | None = None,
        direct_format: bool = False,
        numbering_style: str | None = None,
        numbering_level: int = 0,
    ) -> None:
        self._builder._append_section_paragraph(
            content,
            style=style,
            bold_phrase=bold_phrase,
            direct_format=direct_format,
            numbering_style=numbering_style,
            numbering_level=numbering_level,
        )

    def append_table(
        self,
        name: str,
        rows: int,
        cols: int,
        cells: dict[str, str],
        *,
        merged: bool = False,
        repeat_heading: bool = False,
    ) -> Any:
        return self._builder._append_section_table(
            name, rows, cols, cells, merged=merged, repeat_heading=repeat_heading
        )


class _RecipeBuilder:
    """Builds a :class:`Recipe` into a live Writer document."""

    def __init__(self, doc: Any, recipe: Recipe) -> None:
        self.doc = doc
        self.recipe = recipe
        self.body = _TextFlow(doc, doc.getText(), default_style="Standard")
        self._hf_flows: dict[str, _TextFlow] = {}
        self.last_body_table: Any = None
        self.table_cell_flow: _TextFlow | None = None
        self.last_nested_table: Any = None
        self.nested_cell_flow: _TextFlow | None = None
        self.last_footnote_flow: _TextFlow | None = None
        self.last_frame_flow: _TextFlow | None = None
        self.last_section_name: str | None = None
        self.tocs: list[Any] = []
        self._host_seq = 0

    def _next_host_label(self, tag: str) -> str:
        self._host_seq += 1
        return f"Host{tag}h{self._host_seq}"

    def _prepare_headers_footers(self) -> None:
        places = {p.place for p in self.recipe.parts}
        page_style = self.doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        if "first_page_header" in places:
            page_style.setPropertyValue("HeaderIsOn", True)
            page_style.setPropertyValue("FirstIsShared", False)
        elif "header" in places:
            page_style.setPropertyValue("HeaderIsOn", True)
        if "footer" in places:
            page_style.setPropertyValue("FooterIsOn", True)

    def _hf_flow(self, place: str) -> _TextFlow:
        if place not in self._hf_flows:
            page_style = self.doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
            prop_map = {
                "header": ("HeaderText", "Header"),
                "first_page_header": ("HeaderTextFirst", "Header"),
                "footer": ("FooterText", "Footer"),
            }
            prop_name, style_name = prop_map[place]
            xtext = page_style.getPropertyValue(prop_name)
            self._hf_flows[place] = _TextFlow(self.doc, xtext, default_style=style_name)
        return self._hf_flows[place]

    def _ensure_body_table(self) -> Any:
        if self.last_body_table is None:
            tag = self._next_host_label("Table")
            tbl = self.body.append_table(
                tag,
                2,
                2,
                {"A1": f"{tag} a1", "B1": f"{tag} b1", "A2": f"{tag} a2", "B2": f"{tag} b2"},
            )
            self._register_body_table(tbl)
        return self.last_body_table

    def _register_body_table(self, tbl: Any) -> None:
        self.last_body_table = tbl
        first_cell = tbl.getCellByName(tbl.getCellNames()[0])
        self.table_cell_flow = _TextFlow(self.doc, first_cell, default_style="Standard", unused_tail=False)

    def _ensure_nested_table(self) -> Any:
        if self.last_nested_table is None:
            outer = self._ensure_body_table()
            host_cell = _nested_host_cell(outer)
            host_flow = _TextFlow(self.doc, host_cell, default_style="Standard", unused_tail=False)
            tag = self._next_host_label("Nested")
            inner = host_flow.append_table(tag, 1, 1, {"A1": f"{tag} a1"})
            self._register_nested_table(inner)
        return self.last_nested_table

    def _register_nested_table(self, tbl: Any) -> None:
        self.last_nested_table = tbl
        first_cell = tbl.getCellByName(tbl.getCellNames()[0])
        self.nested_cell_flow = _TextFlow(self.doc, first_cell, default_style="Standard", unused_tail=False)

    def _ensure_list_para(self) -> Any:
        for para in reversed(body_paragraphs(self.body.text)):
            if para.getPropertyValue("NumberingStyleName") and para.getPropertyValue("TextSection") is None:
                return para
        self.body.append_paragraph(self._next_host_label("List"), numbering_style="List 1")
        return body_paragraphs(self.body.text)[-1]

    def _ensure_footnote_flow(self) -> _TextFlow:
        if self.last_footnote_flow is None:
            host = self.body.ensure_host_para(self._next_host_label("Body"))
            fn = insert_footnote(self.doc, host.getEnd(), self._next_host_label("Note"))
            self._register_footnote(fn)
        assert self.last_footnote_flow is not None
        return self.last_footnote_flow

    def _register_footnote(self, fn: Any) -> None:
        self.last_footnote_flow = _TextFlow(self.doc, fn.getText(), default_style="Footnote", unused_tail=False)

    def _ensure_frame_flow(self) -> _TextFlow:
        if self.last_frame_flow is None:
            host = self.body.ensure_host_para(self._next_host_label("Body"))
            tag = self._next_host_label("Frame")
            frame = insert_text_frame(
                self.doc,
                host.getEnd(),
                width=4500,
                height=2500,
                text=tag,
                name=tag,
                surround=uno.Enum("com.sun.star.text.WrapTextMode", "PARALLEL"),
            )
            self._register_frame(frame)
        assert self.last_frame_flow is not None
        return self.last_frame_flow

    def _register_frame(self, frame: Any) -> None:
        self.last_frame_flow = _TextFlow(self.doc, frame.getText(), default_style="Standard", unused_tail=False)

    def _section_paras(self) -> list[Any]:
        assert self.last_section_name is not None
        return [
            el
            for el in body_elements(self.body.text)
            if el.supportsService("com.sun.star.text.Paragraph")
            and el.getPropertyValue("TextSection") is not None
            and el.getPropertyValue("TextSection").getName() == self.last_section_name
        ]

    def _create_section(self, name: str, text_str: str, columns: int) -> None:
        self.body.append_paragraph(text_str)
        # Insert a trailing body paragraph BEFORE wrapping the section, then re-fetch [-2]
        # because SwDoc::SplitNode shifts the old paragraph proxy onto the new trailing node.
        self.body._ensure_unused_tail()
        sec_para = body_elements(self.body.text)[-2]
        insert_section(self.doc, name, sec_para, sec_para, columns=columns)
        self.last_section_name = name

    def _ensure_section(self) -> None:
        if self.last_section_name is None:
            tag = self._next_host_label("Sec")
            self._create_section(tag, tag, columns=2)

    def _append_section_paragraph(
        self,
        content: str,
        *,
        style: str | None = None,
        bold_phrase: str | None = None,
        direct_format: bool = False,
        numbering_style: str | None = None,
        numbering_level: int = 0,
    ) -> None:
        self._ensure_section()
        body_text = self.body.text
        last_sec_para = self._section_paras()[-1]
        cur = body_text.createTextCursorByRange(last_sec_para.getEnd())
        body_text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
        _reset_cursor_props(cur, style or "Standard", set(RESET_PARA_PROPS) | {"ParaStyleName", "NumberingStyleName"})
        _apply_cursor_content(
            body_text,
            cur,
            content,
            style=style,
            bold_phrase=bold_phrase,
            direct_format=direct_format,
            numbering_style=numbering_style,
            numbering_level=numbering_level,
        )

    def _append_section_table(
        self,
        name: str,
        rows: int,
        cols: int,
        cells: dict[str, str],
        *,
        merged: bool = False,
        repeat_heading: bool = False,
    ) -> Any:
        self._ensure_section()
        body_text = self.body.text
        last_sec_para = self._section_paras()[-1]
        cur = body_text.createTextCursorByRange(last_sec_para.getEnd())
        body_text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
        _reset_cursor_props(cur, "Standard", set(RESET_PARA_PROPS) | {"ParaStyleName", "NumberingStyleName"})
        tbl = insert_named_table(self.doc, name, rows, cols, cells, at=cur.getStart())
        _configure_table(tbl, cols, merged=merged, repeat_heading=repeat_heading)
        return tbl

    def _flow_for(self, place: str) -> _TextFlow:
        if place == "body":
            return self.body
        if place in _HF_PLACES:
            return self._hf_flow(place)
        if place == "table_cell":
            self._ensure_body_table()
            assert self.table_cell_flow is not None
            return self.table_cell_flow
        if place == "nested_table_cell":
            self._ensure_nested_table()
            assert self.nested_cell_flow is not None
            return self.nested_cell_flow
        if place == "footnote":
            return self._ensure_footnote_flow()
        if place == "text_frame":
            return self._ensure_frame_flow()
        raise ValueError(f"no text flow for place {place!r}")

    def _block_flow_for(self, place: str) -> _TextFlow | _SectionFlow:
        return _SectionFlow(self) if place == "section" else self._flow_for(place)

    def _host_para_for(self, place: str) -> tuple[Any, Any]:
        """Return ``(xtext, paragraph)`` with non-empty text to attach an inline or anchored part in *place*."""
        if place == "list_item":
            return self.body.text, self._ensure_list_para()
        if place == "section":
            self._ensure_section()
            para = self._section_paras()[-1]
            if not para.getString().strip():
                self._append_section_paragraph(self._next_host_label("SecPara"))
                para = self._section_paras()[-1]
            return self.body.text, para
        flow = self._flow_for(place)
        para = flow.ensure_host_para(self._next_host_label("Para"))
        if not para.getString().strip():
            flow.append_paragraph(self._next_host_label("Para"))
            para = body_paragraphs(flow.text)[-1]
        return flow.text, para

    def _two_host_paras(self, place: str) -> tuple[Any, Any, Any]:
        """Return ``(xtext, first_para, second_para)`` for a two-paragraph comment in *place*."""
        if place == "section":
            self._ensure_section()
            all_els = body_elements(self.body.text)
            sec_indices = [
                i
                for i, el in enumerate(all_els)
                if el.supportsService("com.sun.star.text.Paragraph")
                and el.getPropertyValue("TextSection") is not None
                and el.getPropertyValue("TextSection").getName() == self.last_section_name
            ]
            if (
                len(sec_indices) >= 2
                and sec_indices[-1] == sec_indices[-2] + 1
                and all_els[sec_indices[-2]].getString().strip()
                and all_els[sec_indices[-1]].getString().strip()
            ):
                return self.body.text, all_els[sec_indices[-2]], all_els[sec_indices[-1]]
            self._append_section_paragraph(self._next_host_label("SecSpanA"))
            self._append_section_paragraph(self._next_host_label("SecSpanB"))
            sec_paras = self._section_paras()
            return self.body.text, sec_paras[-2], sec_paras[-1]

        flow = self._flow_for(place)

        def _usable_para(el: Any) -> bool:
            if not el.supportsService("com.sun.star.text.Paragraph") or not el.getString().strip():
                return False
            if place == "body" and el.getPropertyValue("TextSection") is not None:
                return False
            return True

        els = body_elements(flow.text)
        if len(els) >= 2 and _usable_para(els[-2]) and _usable_para(els[-1]):
            return flow.text, els[-2], els[-1]
        flow.append_paragraph(self._next_host_label("SpanA"))
        flow.append_paragraph(self._next_host_label("SpanB"))
        els = body_elements(flow.text)
        return flow.text, els[-2], els[-1]

    def _select_target_range(self, xtext: Any, para: Any, phrase: str) -> Any:
        if phrase:
            return select_phrase(xtext, para, phrase)
        # Select the first non-empty Text portion so footnotes and fields are never pulled into the anchor.
        enum = para.createEnumeration()
        while enum_has_more(enum):
            portion = enum.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString().strip():
                cur = xtext.createTextCursorByRange(portion.getStart())
                cur.gotoRange(portion.getEnd(), True)
                return cur
        host = self._next_host_label("Mark")
        cur = xtext.createTextCursorByRange(para.getEnd())
        xtext.insertString(cur, host, False)
        return select_phrase(xtext, para, host)

    def build_all(self) -> None:
        wipe_writer_doc(self.doc)
        self._prepare_headers_footers()

        for spec in _recipe_specs(self.recipe):
            part = spec.part
            kind = part.kind
            place = part.place
            opts = part.options

            if kind == "paragraph":
                self._block_flow_for(place).append_paragraph(
                    spec.text, style=opts.get("style"), bold_phrase=opts.get("bold")
                )

            elif kind == "formatted_paragraph":
                self._block_flow_for(place).append_paragraph(spec.text, direct_format=True)

            elif kind == "heading":
                style = f"Heading {_int_option(opts, 'level', 1, kind=kind)}"
                self._block_flow_for(place).append_paragraph(spec.text, style=style)

            elif kind == "bullet_list":
                flow = self._block_flow_for(place)
                for item in spec.items:
                    flow.append_paragraph(item, numbering_style="List 1")

            elif kind == "numbered_list":
                flow = self._block_flow_for(place)
                for item, lvl in zip(spec.items, spec.levels):
                    flow.append_paragraph(item, numbering_style="Numbering 123", numbering_level=lvl)

            elif kind == "table":
                rows = _int_option(opts, "rows", 2, kind=kind)
                cols = _int_option(opts, "cols", 2, kind=kind)
                tbl = self._block_flow_for(place).append_table(
                    spec.name,
                    rows,
                    cols,
                    spec.cells,
                    merged=bool(opts.get("merged", False)),
                    repeat_heading=bool(opts.get("repeat_heading", False)),
                )
                if place == "body":
                    self._register_body_table(tbl)

            elif kind == "nested_table":
                outer = self._ensure_body_table()
                host_cell = _nested_host_cell(outer)
                host_flow = _TextFlow(self.doc, host_cell, default_style="Standard", unused_tail=False)
                inner = host_flow.append_table(
                    spec.name,
                    _int_option(opts, "rows", 2, kind=kind),
                    _int_option(opts, "cols", 2, kind=kind),
                    spec.cells,
                    merged=bool(opts.get("merged", False)),
                    repeat_heading=bool(opts.get("repeat_heading", False)),
                )
                self._register_nested_table(inner)

            elif kind == "picture":
                _xtext, para = self._host_para_for(place)
                url = _MISSING_PIC_URL if opts.get("linked") else uno.systemPathToFileUrl(logo_32_path())
                insert_picture(
                    self.doc,
                    para.getEnd(),
                    url,
                    width=spec.width,
                    height=spec.height,
                    anchor=AT_PARAGRAPH,
                    name=spec.name,
                    title=spec.title,
                )

            elif kind == "link":
                xtext, para = self._host_para_for(place)
                if "phrase" in opts:
                    select_phrase(xtext, para, spec.phrase).setPropertyValue("HyperLinkURL", spec.url)
                else:
                    prefix = " " if para.getString() else ""
                    cur = xtext.createTextCursorByRange(para.getEnd())
                    xtext.insertString(cur, prefix + spec.phrase, False)
                    select_phrase(xtext, para, spec.phrase).setPropertyValue("HyperLinkURL", spec.url)

            elif kind == "page_number":
                xtext, para = self._host_para_for(place)
                if spec.text:
                    prefix = " " if para.getString() else ""
                    cur = xtext.createTextCursorByRange(para.getEnd())
                    xtext.insertString(cur, prefix + spec.text + " ", False)
                insert_page_number_field(self.doc, para.getEnd())

            elif kind == "footnote":
                _xtext, para = self._host_para_for(place)
                fn = insert_footnote(self.doc, para.getEnd(), spec.text)
                self._register_footnote(fn)

            elif kind == "comment":
                paragraphs = _int_option(opts, "paragraphs", 1, kind=kind)
                if paragraphs == 2:
                    xtext, p1, p2 = self._two_host_paras(place)
                    cur = xtext.createTextCursorByRange(p1.getStart())
                    cur.gotoRange(p2.getEnd(), True)
                else:
                    xtext, para = self._host_para_for(place)
                    cur = self._select_target_range(xtext, para, spec.phrase)
                add_comment(self.doc, cur, spec.author, spec.content)

            elif kind == "bookmark":
                xtext, para = self._host_para_for(place)
                cur = self._select_target_range(xtext, para, spec.phrase)
                add_range_bookmark(self.doc, xtext, cur.getStart(), cur.getEnd(), spec.name)

            elif kind == "toc":
                self.tocs.append(self.body.append_toc(spec.text))

            elif kind == "page_break":
                page_style = opts.get("page_style")
                # Keep the first body paragraph on Standard so headers/footers stay in the snapshot.
                if page_style and not self.body.has_para:
                    self.body.append_paragraph(self._next_host_label("FirstPage"))
                self.body.append_paragraph(
                    spec.text,
                    break_type="PAGE_BEFORE",
                    page_desc=str(page_style) if page_style else None,
                )

            elif kind == "section":
                self._create_section(spec.name, spec.text, columns=_int_option(opts, "columns", 2, kind=kind))

            elif kind == "frame":
                _xtext, para = self._host_para_for(place)
                frame = insert_text_frame(
                    self.doc,
                    para.getEnd(),
                    width=spec.width,
                    height=spec.height,
                    anchor=AT_PARAGRAPH,
                    text=spec.text,
                    name=spec.name,
                    title=spec.title,
                    surround=uno.Enum("com.sun.star.text.WrapTextMode", "PARALLEL"),
                )
                if place not in _HF_PLACES:
                    self._register_frame(frame)

            elif kind == "watermark":
                _xtext, para = self._host_para_for(place)
                insert_watermark_shape(self.doc, para.getEnd(), spec.text, name=spec.name)

        for toc in self.tocs:
            toc.update()
        self.doc.getUndoManager().clear()


def build(doc: Any, recipe: Recipe) -> None:
    """Empty *doc* and build *recipe* into it."""
    _RecipeBuilder(doc, recipe).build_all()


# --- Snapshot verification: problems(snapshot, recipe) ----------------------


def _is_list_para(para: Mapping[str, Any]) -> bool:
    return bool(para.get("NumberingStyleName") or para.get("ListLabelString"))


def partition_snapshot(
    snap: WriterSnap,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], list[dict[str, Any]]]:
    """Partition a ``writer_snapshot`` into per-place elements, per-place objects, and TOC-index blocks."""
    by_place: dict[str, list[dict[str, Any]]] = {p: [] for p in PLACES}
    objs_by_place: dict[str, list[Any]] = {p: [] for p in PLACES}
    index_blocks: list[dict[str, Any]] = []

    body_sections: Sequence[str | None] = snap["body_sections"]
    for idx, block in enumerate(snap["body"]):
        sec_name = body_sections[idx]
        if sec_name == "<index>":
            index_blocks.append(block)
            continue
        target_place = "section" if sec_name else "body"
        by_place[target_place].append(block)
        if "cells" in block:
            for _cname, _cprops, cell_els in block["cells"]:
                for cell_el in cell_els:
                    by_place["table_cell"].append(cell_el)
                    if "cells" in cell_el:
                        for _icname, _icprops, inner_els in cell_el["cells"]:
                            by_place["nested_table_cell"].extend(inner_els)
        elif target_place == "body" and _is_list_para(block):
            by_place["list_item"].append(block)

    parts = snap["parts"]
    hdr = parts["header"]
    hdr_props = hdr.get("props", {})
    for region_key, els in hdr["regions"].items():
        sname, prop = region_key.split("/", 1)
        if prop == "HeaderText":
            by_place["header"].extend(els)
        elif prop == "HeaderTextFirst" and hdr_props.get(sname, {}).get("FirstIsShared") is False:
            by_place["first_page_header"].extend(els)
    for region_key, objs in hdr["objects"].items():
        sname, prop = region_key.split("/", 1)
        if prop == "HeaderText":
            objs_by_place["header"].extend(objs)
        elif prop == "HeaderTextFirst" and hdr_props.get(sname, {}).get("FirstIsShared") is False:
            objs_by_place["first_page_header"].extend(objs)

    ftr = parts["footer"]
    for region_key, els in ftr["regions"].items():
        _sname, prop = region_key.split("/", 1)
        if prop == "FooterText":
            by_place["footer"].extend(els)
    for region_key, objs in ftr["objects"].items():
        _sname, prop = region_key.split("/", 1)
        if prop == "FooterText":
            objs_by_place["footer"].extend(objs)

    for note_kind, _lbl, els in parts["notes"]:
        if note_kind == "Footnotes":
            by_place["footnote"].extend(els)

    for _anchor, _fprops, fels in parts["frames"]:
        by_place["text_frame"].extend(fels)

    return by_place, objs_by_place, index_blocks


def _paras_in(els: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [el for el in els if "cells" not in el]


def _tables_in(els: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [el for el in els if "cells" in el]


def _table_all_texts(tbl: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for _cname, _cprops, cell_els in tbl["cells"]:
        for el in cell_els:
            if "cells" not in el:
                out.append(el["text"])
    return out


def _contains_token(haystack: str, needle: str) -> bool:
    if not needle:
        return haystack == ""
    # Word-boundary check on the trailing token so "p1" never matches "p10".
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack) is not None


def _count_in_places(
    by_place: Mapping[str, list[dict[str, Any]]],
    predicate: Any,
    *,
    exclude_list_alias: bool = True,
) -> dict[str, int]:
    """Count matching elements per place (excluding the ``list_item`` alias of ``body`` when checking block places)."""
    counts: dict[str, int] = {}
    for place, els in by_place.items():
        if exclude_list_alias and place == "list_item":
            continue
        c = sum(1 for el in els if predicate(el))
        if c:
            counts[place] = c
    return counts


def _count_para_matches(
    by_place: Mapping[str, list[dict[str, Any]]],
    expected_place: str,
    predicate: Any,
) -> dict[str, int]:
    """Count matching paragraphs per place, separating ``list_item`` from non-list ``body`` when requested."""
    if expected_place != "list_item":
        return _count_in_places(by_place, lambda el: "cells" not in el and predicate(el))
    counts: dict[str, int] = {}
    for p_name, els in by_place.items():
        paras = _paras_in(els)
        if p_name == "body":
            paras = [p for p in paras if not _is_list_para(p)]
        c = sum(1 for p in paras if predicate(p))
        if c:
            counts[p_name] = c
    return counts


def _count_anchored_objects(
    by_place: Mapping[str, list[dict[str, Any]]],
    expected_place: str,
    cand_places: Sequence[str],
    obj_kind: str,
    width: int,
    height: int,
) -> dict[str, int]:
    """Pin non-header/footer anchored objects to places by matching ``(kind, width, height)`` within ±2."""
    places = ("list_item", *cand_places) if expected_place == "list_item" else cand_places
    hits_by_place: dict[str, int] = {}
    for cand_place in places:
        paras = _paras_in(by_place[cand_place])
        if cand_place == "body" and expected_place == "list_item":
            paras = [p for p in paras if not _is_list_para(p)]
        hits = sum(
            1
            for p in paras
            for anc in p.get("anchored", ())
            if anc[0] == obj_kind and abs(int(anc[2]) - width) <= 2 and abs(int(anc[3]) - height) <= 2
        )
        if hits:
            hits_by_place[cand_place] = hits
    return hits_by_place


def _report_count(
    errs: list[str],
    label: str,
    expected_place: str,
    counts: Mapping[str, int],
) -> None:
    here = counts.get(expected_place, 0)
    elsewhere = {p: c for p, c in counts.items() if p != expected_place and c > 0}
    if here == 0:
        if elsewhere:
            errs.append(f"{label}: expected in {expected_place!r}, found in wrong place {elsewhere!r}")
        else:
            errs.append(f"{label}: missing in {expected_place!r}")
    elif here > 1:
        errs.append(f"{label}: doubled in {expected_place!r} (found {here}x)")
    if here >= 1 and elsewhere:
        errs.append(f"{label}: also found in unexpected place(s) {elsewhere!r}")


def _para_is_bold(para: Mapping[str, Any]) -> bool:
    return any(run[0] == "text" and dict(run[1]).get("CharWeight", 100.0) >= 150.0 for run in para.get("runs", ()))


def _para_has_link(para: Mapping[str, Any], phrase: str, url: str) -> bool:
    target = url.rstrip("/")
    # visible_elements() splits blank runs so multi-word links span consecutive text runs with the same URL.
    buf: list[str] = []
    for run in para.get("runs", ()):
        if run[0] == "text" and str(dict(run[1]).get("HyperLinkURL", "")).rstrip("/") == target:
            buf.append(run[2])
        else:
            if buf and phrase in "".join(buf):
                return True
            buf.clear()
    return bool(buf) and phrase in "".join(buf)


def _para_has_page_number(para: Mapping[str, Any], label: str) -> bool:
    has_field = any(run[0] == "TextField" and "PageNumber" in run[1] for run in para.get("runs", ()))
    if not has_field:
        return False
    return _contains_token(para["text"], label) if label else True


def _para_has_footnote(para: Mapping[str, Any], fn_text: str) -> bool:
    return any(run[0] == "Footnote" and _contains_token(str(run[1]), fn_text) for run in para.get("runs", ()))


def _place_of_marked_text(
    by_place: Mapping[str, list[dict[str, Any]]],
    marked: str,
    expected_place: str,
) -> dict[str, int]:
    """Find which place(s) hold paragraph text matching *marked* (splitting multiline anchors on line breaks)."""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", marked) if ln.strip()]
    if not lines:
        return {}
    counts: dict[str, int] = {}
    places_to_check = PLACES if expected_place == "list_item" else tuple(p for p in PLACES if p != "list_item")
    for place in places_to_check:
        paras = _paras_in(by_place[place])
        if place == "body" and expected_place == "list_item":
            paras = [p for p in paras if not _is_list_para(p)]
        if all(any(ln in p["text"] for p in paras) for ln in lines):
            counts[place] = 1
    return counts


def problems(snap: WriterSnap, recipe: Recipe) -> list[str]:
    """Compare *snap* (from ``writer_snapshot()``) against *recipe*; return a list of problems (empty means valid)."""
    errs: list[str] = []
    by_place, objs_by_place, index_blocks = partition_snapshot(snap)
    specs = _recipe_specs(recipe)
    parts_snap = snap["parts"]

    # Special guard for single-empty-paragraph recipe.
    if len(specs) == 1 and specs[0].part.kind == "paragraph" and specs[0].part.options.get("empty") and specs[0].part.place == "body":
        body = snap["body"]
        if len(body) != 1 or "cells" in body[0] or body[0]["text"] != "":
            errs.append(f"part 1 (empty paragraph): expected exactly one empty body paragraph, got {len(body)} block(s)")
        return errs

    toc_count_expected = sum(1 for s in specs if s.part.kind == "toc")
    actual_indexes = parts_snap.get("indexes", 0)
    if actual_indexes != toc_count_expected:
        errs.append(f"indexes: expected {toc_count_expected}, got {actual_indexes}")

    section_specs = [s for s in specs if s.part.kind == "section"]
    first_sec_kind = next((i for i, s in enumerate(specs) if s.part.kind == "section"), len(specs))
    first_sec_place = next((i for i, s in enumerate(specs) if s.part.place == "section"), len(specs))
    expected_sections = len(section_specs) + (1 if first_sec_place < first_sec_kind else 0)
    # ContentIndex creates internal TextSections ("<name>" and "<name>_Head") listed in doc.getTextSections().
    actual_sections = parts_snap.get("sections", [])
    index_section_count = int(snap["index_section_count"])
    real_section_count = max(0, len(actual_sections) - index_section_count)
    if real_section_count != expected_sections:
        errs.append(f"sections: expected {expected_sections}, got {real_section_count}")

    for spec in specs:
        part = spec.part
        kind = part.kind
        place = part.place
        opts = part.options
        label = f"part {spec.index} ({kind}@{place})"

        if kind == "paragraph":
            if opts.get("empty"):
                matches = [p for p in _paras_in(by_place[place]) if p["text"] == ""]
                if not matches:
                    errs.append(f"{label}: missing empty paragraph in {place!r}")
            else:
                counts = _count_in_places(
                    by_place,
                    lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
                )
                _report_count(errs, label, place, counts)

        elif kind == "formatted_paragraph":
            counts = _count_in_places(
                by_place,
                lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
            )
            _report_count(errs, label, place, counts)
            here = [p for p in _paras_in(by_place[place]) if _contains_token(p["text"], spec.text)]
            if len(here) == 1:
                p = here[0]
                if p.get("ParaBottomMargin", 0) <= 0:
                    errs.append(f"{label}: missing space below (ParaBottomMargin={p.get('ParaBottomMargin')!r})")
                if p.get("ParaAdjust") != _PARA_ADJUST_CENTER:
                    errs.append(f"{label}: not centered (ParaAdjust={p.get('ParaAdjust')!r})")
                if not _para_is_bold(p):
                    errs.append(f"{label}: not bold")

        elif kind == "heading":
            expected_style = f"Heading {int(opts.get('level', 1))}"
            counts = _count_in_places(
                by_place,
                lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
            )
            _report_count(errs, label, place, counts)
            here = [p for p in _paras_in(by_place[place]) if _contains_token(p["text"], spec.text)]
            if len(here) == 1 and here[0].get("ParaStyleName") != expected_style:
                errs.append(f"{label}: expected style {expected_style!r}, got {here[0].get('ParaStyleName')!r}")

        elif kind == "bullet_list":
            for item_idx, item_text in enumerate(spec.items):
                counts = _count_in_places(
                    by_place,
                    lambda el, t=item_text: "cells" not in el and _contains_token(el["text"], t),
                )
                _report_count(errs, f"{label}[{item_idx}]", place, counts)
                here = [p for p in _paras_in(by_place[place]) if _contains_token(p["text"], item_text)]
                if len(here) == 1:
                    p = here[0]
                    if not _is_list_para(p):
                        errs.append(f"{label}[{item_idx}]: paragraph is not a list item")
                    elif p.get("NumberingLevel") != 0:
                        errs.append(
                            f"{label}[{item_idx}]: expected NumberingLevel=0, got {p.get('NumberingLevel')!r}"
                        )

        elif kind == "numbered_list":
            for item_idx, (item_text, lvl) in enumerate(zip(spec.items, spec.levels)):
                counts = _count_in_places(
                    by_place,
                    lambda el, t=item_text: "cells" not in el and _contains_token(el["text"], t),
                )
                _report_count(errs, f"{label}[{item_idx}]", place, counts)
                here = [p for p in _paras_in(by_place[place]) if _contains_token(p["text"], item_text)]
                if len(here) == 1:
                    p = here[0]
                    if not _is_list_para(p):
                        errs.append(f"{label}[{item_idx}]: paragraph is not numbered")
                    elif p.get("NumberingLevel") != lvl:
                        errs.append(
                            f"{label}[{item_idx}]: expected NumberingLevel={lvl}, got {p.get('NumberingLevel')!r}"
                        )

        elif kind in ("table", "nested_table"):
            anchor_text = next(iter(spec.cells.values()))
            target_place = "table_cell" if kind == "nested_table" else place
            counts = _count_in_places(
                by_place,
                lambda el, t=anchor_text: "cells" in el and any(_contains_token(ct, t) for ct in _table_all_texts(el)),
            )
            _report_count(errs, label, target_place, counts)
            here_tables = [
                t for t in _tables_in(by_place[target_place])
                if any(_contains_token(ct, anchor_text) for ct in _table_all_texts(t))
            ]
            if len(here_tables) == 1:
                tbl = here_tables[0]
                exp_rows = int(opts.get("rows", 2))
                exp_cols = int(opts.get("cols", 2))
                # LibreOffice's SwXTableColumns::getCount reports row 0's cell count, which shrinks when row 0 is merged.
                if opts.get("merged"):
                    if tbl["rows"] != exp_rows or tbl["cols"] > exp_cols:
                        errs.append(f"{label}: expected {exp_rows} rows and <= {exp_cols} cols, got {tbl['rows']}x{tbl['cols']}")
                    if len(tbl["cell_names"]) >= exp_rows * exp_cols:
                        errs.append(f"{label}: expected merged cells (< {exp_rows * exp_cols}), got {len(tbl['cell_names'])}")
                elif tbl["rows"] != exp_rows or tbl["cols"] != exp_cols:
                    errs.append(f"{label}: expected {exp_rows}x{exp_cols}, got {tbl['rows']}x{tbl['cols']}")
                if opts.get("repeat_heading") and not (tbl.get("RepeatHeadline") and tbl.get("HeaderRowCount", 0) >= 1):
                    errs.append(f"{label}: expected RepeatHeadline=True and HeaderRowCount>=1")
                cell_texts = {cell[0]: _table_all_texts({"cells": [cell]}) for cell in tbl["cells"]}
                for cname, ctext in spec.cells.items():
                    # A merge renames the cells after it, so a merged table is searched as a whole.
                    texts = _table_all_texts(tbl) if opts.get("merged") else cell_texts.get(cname, [])
                    if not any(_contains_token(ct, ctext) for ct in texts):
                        errs.append(f"{label}: missing cell {cname} text {ctext!r}")

        elif kind == "picture":
            want_missing = bool(opts.get("linked", False))
            pic_counts: dict[str, int] = {}
            matched_gprops: list[dict[str, Any]] = []

            def _pic_matches(g: tuple[Any, ...]) -> bool:
                _anc, w, h, gprops = g
                if spec.title is not None:
                    return gprops.get("Title") == spec.title
                return w in (spec.width, spec.width - 1, spec.width + 1) and h in (spec.height, spec.height - 1, spec.height + 1)

            for hf_place in ("header", "first_page_header", "footer"):
                for obj_kind, obj_val in objs_by_place[hf_place]:
                    if obj_kind == "graphic" and _pic_matches(obj_val):
                        pic_counts[hf_place] = pic_counts.get(hf_place, 0) + 1
                        matched_gprops.append(obj_val[3])

            body_gfxs = [g for g in parts_snap.get("graphics", ()) if _pic_matches(g)]
            if body_gfxs:
                for g in body_gfxs:
                    matched_gprops.append(g[3])
                anchored_hits = _count_anchored_objects(
                    by_place,
                    place,
                    ("body", "section", "table_cell", "nested_table_cell", "text_frame", "footnote"),
                    "graphic",
                    spec.width,
                    spec.height,
                )
                if anchored_hits:
                    for p_key, c_val in anchored_hits.items():
                        pic_counts[p_key] = pic_counts.get(p_key, 0) + c_val
                else:
                    pic_counts["body"] = pic_counts.get("body", 0) + len(body_gfxs)

            _report_count(errs, label, place, pic_counts)
            if len(matched_gprops) == 1:
                is_missing = matched_gprops[0].get("graphic") is None
                if want_missing and not is_missing:
                    errs.append(f"{label}: expected missing linked picture (graphic=None), got embedded image")
                elif not want_missing and is_missing:
                    errs.append(f"{label}: expected embedded picture, got missing graphic")

        elif kind == "link":
            counts = _count_para_matches(
                by_place, place, lambda p, ph=spec.phrase, u=spec.url: _para_has_link(p, ph, u)
            )
            _report_count(errs, label, place, counts)

        elif kind == "page_number":
            counts = _count_para_matches(by_place, place, lambda p, t=spec.text: _para_has_page_number(p, t))
            _report_count(errs, label, place, counts)

        elif kind == "footnote":
            note_matches = [
                n for n in parts_snap.get("notes", ())
                if n[0] == "Footnotes" and any(_contains_token(p["text"], spec.text) for p in _paras_in(n[2]))
            ]
            if len(note_matches) == 0:
                errs.append(f"{label}: footnote body missing from parts['notes']")
            elif len(note_matches) > 1:
                errs.append(f"{label}: footnote body doubled in parts['notes'] ({len(note_matches)}x)")

            counts = _count_para_matches(by_place, place, lambda p, t=spec.text: _para_has_footnote(p, t))
            _report_count(errs, label, place, counts)

        elif kind == "comment":
            matches = [
                c for c in parts_snap.get("comments", ())
                if c[0] == spec.author and c[1] == spec.content
            ]
            if len(matches) == 0:
                errs.append(f"{label}: missing from parts['comments']")
            elif len(matches) > 1:
                errs.append(f"{label}: doubled in parts['comments'] ({len(matches)}x)")
            else:
                marked = str(matches[0][4])
                if int(opts.get("paragraphs", 1)) == 2 and ("\n" not in marked and "\r" not in marked):
                    errs.append(f"{label}: expected comment covering two paragraphs, got single-line anchor {marked!r}")
                place_hits = _place_of_marked_text(by_place, marked, place)
                if place not in place_hits:
                    errs.append(f"{label}: comment anchor {marked!r} not in {place!r} (found in {place_hits!r})")

        elif kind == "bookmark":
            bms = parts_snap.get("bookmarks", {})
            if spec.name not in bms:
                errs.append(f"{label}: missing bookmark {spec.name!r}")
            else:
                is_range, marked = bms[spec.name]
                if not is_range or not marked:
                    errs.append(f"{label}: bookmark {spec.name!r} has empty anchor")
                else:
                    place_hits = _place_of_marked_text(by_place, marked, place)
                    if place not in place_hits:
                        errs.append(f"{label}: bookmark {spec.name!r} anchor {marked!r} not in {place!r} (found in {place_hits!r})")

        elif kind == "toc":
            # A ContentIndex's title sits inside index_blocks when body_sections is present, or in body otherwise.
            toc_matches = sum(
                1
                for el in (*index_blocks, *by_place["body"])
                if "cells" not in el and _contains_token(el["text"], spec.text)
            )
            other_counts = {
                p: c
                for p, c in _count_in_places(
                    by_place,
                    lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
                ).items()
                if p != "body"
            }
            if toc_matches:
                other_counts["body"] = toc_matches
            _report_count(errs, label, "body", other_counts)

        elif kind == "page_break":
            counts = _count_in_places(
                by_place,
                lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
            )
            _report_count(errs, label, place, counts)
            positions = [
                (i, b) for i, b in enumerate(snap["body"])
                if "cells" not in b and _contains_token(b["text"], spec.text)
            ]
            if len(positions) == 1:
                _b_idx, para = positions[0]
                page_style = opts.get("page_style")
                actual_pdesc = para.get("PageDescName")
                if page_style:
                    if actual_pdesc != page_style:
                        errs.append(f"{label}: expected PageDescName={page_style!r}, got {actual_pdesc!r}")
                    if page_style == "Landscape":
                        ls_style = parts_snap.get("page", {}).get("styles", {}).get("Landscape", {})
                        if ls_style.get("IsLandscape") is not True:
                            errs.append(f"{label}: Landscape page style missing IsLandscape=True")
                elif para.get("BreakType") != "PAGE_BEFORE":
                    errs.append(f"{label}: expected BreakType='PAGE_BEFORE', got {para.get('BreakType')!r}")

        elif kind == "section":
            counts = _count_in_places(
                by_place,
                lambda el, t=spec.text: "cells" not in el and _contains_token(el["text"], t),
            )
            _report_count(errs, label, "section", counts)
            wanted_cols = int(opts.get("columns", 2))
            if wanted_cols > 1 and not any(
                (sec.get("TextColumns") or {}).get("count") == wanted_cols for sec in actual_sections
            ):
                errs.append(f"{label}: no section with {wanted_cols} columns in parts['sections']")

        elif kind == "frame":
            frame_counts: dict[str, int] = {}

            def _frame_has_text(fels: Sequence[dict[str, Any]], t: str = spec.text) -> bool:
                return any("cells" not in el and _contains_token(el["text"], t) for el in fels)

            for hf_place in ("header", "first_page_header", "footer"):
                for obj_kind, obj_val in objs_by_place[hf_place]:
                    if obj_kind == "frame" and _frame_has_text(obj_val[2]):
                        frame_counts[hf_place] = frame_counts.get(hf_place, 0) + 1

            body_frames = [f for f in parts_snap.get("frames", ()) if _frame_has_text(f[2])]
            if body_frames:
                anchored_hits = _count_anchored_objects(
                    by_place, place, ("body", "section", "table_cell"), "frame", spec.width, spec.height
                )
                if anchored_hits:
                    for p_key, c_val in anchored_hits.items():
                        frame_counts[p_key] = frame_counts.get(p_key, 0) + c_val
                else:
                    frame_counts["body"] = frame_counts.get("body", 0) + len(body_frames)

            _report_count(errs, label, place, frame_counts)

        elif kind == "watermark":
            wm_counts: dict[str, int] = {}
            matched_shapes: list[dict[str, Any]] = []
            for hf_place in ("header", "first_page_header", "footer"):
                for obj_kind, obj_val in objs_by_place[hf_place]:
                    if obj_kind == "shape" and obj_val.get("text") == spec.text:
                        wm_counts[hf_place] = wm_counts.get(hf_place, 0) + 1
                        matched_shapes.append(obj_val)
            for shp in parts_snap.get("shapes", ()):
                if shp.get("text") == spec.text:
                    wm_counts["body"] = wm_counts.get("body", 0) + 1
                    matched_shapes.append(shp)
            _report_count(errs, label, place, wm_counts)
            if len(matched_shapes) == 1:
                if matched_shapes[0].get("Opaque") is not False:
                    errs.append(f"{label}: watermark shape is not behind text (Opaque={matched_shapes[0].get('Opaque')!r})")

    # Verify body block order matches recipe document order.
    body_block_positions: list[tuple[int, int]] = []
    for spec in specs:
        if spec.part.place != "body" or spec.part.kind not in _BODY_BLOCK_KINDS:
            continue
        for text in spec.items or tuple(spec.cells.values())[:1] or (spec.text,):
            pos = [
                i for i, b in enumerate(snap["body"])
                if text and any(_contains_token(t, text) for t in (_table_all_texts(b) if "cells" in b else [b["text"]]))
            ]
            if len(pos) == 1:
                body_block_positions.append((spec.index, pos[0]))
    for (idx_a, pos_a), (idx_b, pos_b) in zip(body_block_positions, body_block_positions[1:]):
        if pos_a >= pos_b:
            errs.append(f"body order: part {idx_a} (at {pos_a}) should precede part {idx_b} (at {pos_b})")

    return errs


# --- Random recipe generator ------------------------------------------------


def random_recipe(rng: random.Random, size: int) -> Recipe:
    """Draw a valid random :class:`Recipe` of *size* parts using :data:`ALLOWED_PLACES`."""
    if size < 1:
        raise ValueError(f"size must be >= 1, got {size}")
    tag = rng.randrange(100000, 999999)
    parts: list[Part] = []
    for _idx in range(size):
        kind = rng.choice(KINDS)
        allowed_places = tuple(p for p in PLACES if p in ALLOWED_PLACES[kind])
        place = rng.choice(allowed_places)
        opts: dict[str, Any] = {}
        if kind == "heading":
            opts["level"] = rng.choice((1, 2, 3))
        elif kind == "bullet_list":
            opts["items"] = rng.choice((2, 3))
        elif kind == "numbered_list":
            opts["levels"] = list(rng.choice(([0, 1], [0, 1, 1], [0, 0, 1])))
        elif kind == "table":
            rows = rng.choice((2, 3))
            cols = rng.choice((2, 3))
            opts["rows"] = rows
            opts["cols"] = cols
            if rng.choice((False, True)):
                opts["merged"] = True
            if rng.choice((False, True)):
                opts["repeat_heading"] = True
        elif kind == "nested_table":
            opts["rows"] = rng.choice((1, 2))
            opts["cols"] = rng.choice((1, 2))
        elif kind == "picture":
            opts["linked"] = rng.choice((False, True))
        elif kind == "comment":
            if place in _BODY_LIKE_PLACES and rng.choice((False, True)):
                opts["paragraphs"] = 2
        elif kind == "page_break":
            style = rng.choice((None, "Landscape", "Standard"))
            if style is not None:
                opts["page_style"] = style
        elif kind == "section":
            opts["columns"] = rng.choice((2, 3))
        parts.append(Part(kind, place, opts))
    return Recipe(name=f"random_{size}_{tag}", parts=tuple(parts))


# --- Basic document recipe and 15 hand-written recipes ----------------------


BASIC_RECIPE = Recipe(
    name="basic",
    parts=(
        Part("heading", "body", {"level": 1, "text": "Quarterly Project Charter"}),
        Part(
            "paragraph",
            "body",
            {
                "style": "Text body",
                "text": "The studio delivers crimson hardware on schedule.",
                "bold": "crimson",
            },
        ),
        Part("paragraph", "body", {"style": "Text body", "text": "Review the portal guide before launch."}),
        Part("link", "body", {"phrase": "portal guide", "url": "https://example.com/portal"}),
        Part("paragraph", "body", {"style": "Text body", "text": "Standard widget billing applies each quarter."}),
        Part("paragraph", "body", {"style": "Text body", "text": "Secondary widget inspection follows delivery."}),
        Part("paragraph", "body", {"style": "Text body", "text": "Confidentiality survives termination of this charter."}),
        Part("comment", "body", {"phrase": "survives termination", "author": "Alice", "content": "Verify duration"}),
        Part("paragraph", "body", {"style": "Text body", "text": "Payment terms follow standard invoicing."}),
        Part("footnote", "body", {"text": "Net thirty days from receipt."}),
        Part("paragraph", "body", {"style": "Text body", "text": "Archive marker anchor stays intact."}),
        Part("bookmark", "body", {"phrase": "marker anchor", "name": "MarkerAnchor"}),
        Part("paragraph", "body", {"style": "Text body", "text": "Diagram preview accompanies this section."}),
        Part("picture", "body", {"name": "CharterLogo", "width": 1200, "height": 1200}),
        Part("heading", "body", {"level": 2, "text": "Milestones and Schedules"}),
        Part("bullet_list", "body", {"items": ["Alpha bullet scope", "Bravo bullet scope"]}),
        Part("numbered_list", "body", {"items": ["First numbered phase", "Second numbered phase"], "levels": [0, 0]}),
        Part(
            "table",
            "body",
            {
                "name": "ScheduleTable",
                "rows": 2,
                "cols": 2,
                "cells": {"A1": "Task", "B1": "Owner", "A2": "Design", "B2": "Nora"},
            },
        ),
        Part("paragraph", "body", {"style": "Text body", "text": "Transition paragraph between both tables."}),
        Part(
            "table",
            "body",
            {
                "name": "BudgetTable",
                "rows": 2,
                "cols": 2,
                "cells": {"A1": "Item", "B1": "Cost", "A2": "Hosting", "B2": "Fifty"},
            },
        ),
        Part("paragraph", "body", {"style": "Text body", "text": "Closing summary for final approval."}),
        Part("paragraph", "header", {"text": "Charter Header Banner"}),
        Part("paragraph", "footer", {"text": "Charter Footer Notice — Page "}),
        Part("page_number", "footer", {"inline": True}),
    ),
)

RECIPES: tuple[Recipe, ...] = (
    # 1. Only one empty paragraph.
    Recipe("empty_paragraph", (Part("paragraph", "body", {"empty": True}),)),
    # 2. A table first, nothing before it.
    Recipe("table_first", (Part("table", "body", {"rows": 2, "cols": 2}), Part("paragraph", "body"))),
    # 3. Two tables with nothing between them.
    Recipe(
        "two_adjacent_tables",
        (Part("table", "body", {"rows": 2, "cols": 2}), Part("table", "body", {"rows": 2, "cols": 2})),
    ),
    # 4. A table last, with the paragraph that LibreOffice adds.
    Recipe("table_last", (Part("paragraph", "body"), Part("table", "body", {"rows": 2, "cols": 2}))),
    # 5. A list between two directly formatted paragraphs.
    Recipe(
        "list_between_formatted",
        (
            Part("formatted_paragraph", "body"),
            Part("bullet_list", "body", {"items": 2}),
            Part("formatted_paragraph", "body"),
        ),
    ),
    # 6. A numbered list with two levels, broken by a plain paragraph, then going on.
    Recipe(
        "broken_numbered_list",
        (
            Part("numbered_list", "body", {"levels": [0, 1, 1]}),
            Part("paragraph", "body"),
            Part("numbered_list", "body", {"levels": [0, 1]}),
        ),
    ),
    # 7. A table in the header and one in the body.
    Recipe(
        "header_and_body_tables",
        (
            Part("table", "header", {"rows": 1, "cols": 2}),
            Part("paragraph", "body"),
            Part("table", "body", {"rows": 2, "cols": 2}),
        ),
    ),
    # 8. A different header on the first page, with a picture, and a watermark behind the text.
    Recipe(
        "first_page_header_watermark",
        (
            Part("paragraph", "body"),
            Part("page_break", "body"),
            Part("paragraph", "body"),
            Part("paragraph", "first_page_header"),
            Part("picture", "first_page_header", {"linked": False}),
            Part("paragraph", "header"),
            Part("watermark", "header"),
        ),
    ),
    # 9. Two sections with different page styles, landscape in the middle.
    Recipe(
        "landscape_middle_sections",
        (
            Part("section", "body", {"columns": 2}),
            Part("page_break", "body", {"page_style": "Landscape"}),
            Part("section", "body", {"columns": 2}),
            Part("page_break", "body", {"page_style": "Standard"}),
            Part("paragraph", "body"),
        ),
    ),
    # 10. A nested table with a list in the inner cell.
    Recipe(
        "nested_table_with_list",
        (
            Part("paragraph", "body"),
            Part("table", "body", {"rows": 2, "cols": 2}),
            Part("nested_table", "table_cell", {"rows": 2, "cols": 2}),
            Part("bullet_list", "nested_table_cell", {"items": 2}),
        ),
    ),
    # 11. A merged header row over a table with a repeated heading row.
    Recipe(
        "merged_repeated_heading_table",
        (
            Part("paragraph", "body"),
            Part("table", "body", {"rows": 3, "cols": 3, "merged": True, "repeat_heading": True}),
        ),
    ),
    # 12. A picture linked to a missing file, next to an embedded one.
    Recipe(
        "missing_and_embedded_pictures",
        (
            Part("paragraph", "body"),
            Part("picture", "body", {"linked": True}),
            Part("picture", "body", {"linked": False}),
        ),
    ),
    # 13. Footnotes in a paragraph, a list item and a table cell.
    Recipe(
        "footnotes_in_three_places",
        (
            Part("paragraph", "body"),
            Part("footnote", "body"),
            Part("bullet_list", "body", {"items": 2}),
            Part("footnote", "list_item"),
            Part("table", "body", {"rows": 2, "cols": 2}),
            Part("footnote", "table_cell"),
        ),
    ),
    # 14. A frame with a table and text around it, and a comment that covers two paragraphs.
    Recipe(
        "frame_table_and_two_para_comment",
        (
            Part("paragraph", "body"),
            Part("frame", "body"),
            Part("table", "text_frame", {"rows": 2, "cols": 2}),
            Part("paragraph", "body"),
            Part("paragraph", "body"),
            Part("comment", "body", {"paragraphs": 2}),
        ),
    ),
    # 15. A contents list, headings on three levels and a bookmark on one of them.
    Recipe(
        "toc_headings_and_bookmark",
        (
            Part("toc", "body"),
            Part("heading", "body", {"level": 1}),
            Part("paragraph", "body"),
            Part("heading", "body", {"level": 2}),
            Part("bookmark", "body"),
            Part("paragraph", "body"),
            Part("heading", "body", {"level": 3}),
            Part("paragraph", "body"),
        ),
    ),
)

RECIPES_BY_NAME: dict[str, Recipe] = {recipe.name: recipe for recipe in (*RECIPES, BASIC_RECIPE)}


def parse_recipe_spec(spec: str) -> Recipe:
    """Resolve a ``--recipe`` CLI value: recipe name, JSON text, or ``random:SEED:SIZE``."""
    stripped = spec.strip()
    if not stripped:
        raise ValueError("--recipe value cannot be empty")
    if stripped.startswith("{"):
        return Recipe.from_json(stripped)
    if stripped.startswith("random:"):
        pieces = stripped.split(":")
        if len(pieces) != 3:
            raise ValueError(f"invalid random recipe spec {spec!r}; expected random:SEED:SIZE")
        try:
            seed = int(pieces[1])
            size = int(pieces[2])
        except ValueError as exc:
            raise ValueError(f"invalid random recipe spec {spec!r}; SEED and SIZE must be integers") from exc
        return random_recipe(random.Random(seed), size)
    if stripped in RECIPES_BY_NAME:
        return RECIPES_BY_NAME[stripped]
    valid = ", ".join(RECIPES_BY_NAME)
    raise ValueError(f"unknown recipe {spec!r}. Valid names: {valid} (or JSON, or random:SEED:SIZE)")
