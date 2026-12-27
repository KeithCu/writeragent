# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer section edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_helpers import (
    columns_match,
    list_delta,
    plain_unique_paragraphs,
    same_except,
    select_phrase,
    token,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

FIXTURE_KEYS: dict[str, str] = {"remove a section password": "password_section"}
LEFT_OUT: dict[str, str] = {}

_Maker = Callable[[WriterSnap, random.Random], "Call[WriterSnap, Allowed] | None"]

# The password writer.password_section_document gives CharterSection.
SECTION_PASSWORD = "Sesame12"
_SECTION_PARTS = frozenset({"sections", "section_names"})
# Layout state that follows from the others.
_DERIVED = frozenset({"IsCurrentlyVisible"})


def _section_names(view: WriterSnap, *, password: bool = False) -> list[str]:
    """Names of the sections that hold body text, leaving out the index sections.

    The tools refuse to change a section with a password unless the call supplies it, so only
    the sections whose password state is *password* are returned.
    """
    state = view["parts"]["section_names"]
    return sorted(
        {name for name in view["body_sections"] if name and name != "<index>" and state[name]["password"] is password}
    )


def _make_create(*, by_selection: bool) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        plain = [
            (idx, block)
            for idx, block in plain_unique_paragraphs(view, skip_lists=True)
            if view["body_sections"][idx] is None
        ]
        if not plain:
            return None
        idx, block = rng.choice(plain)
        span = [idx]
        name = f"New {token(rng, 'Sec')}"
        if by_selection:
            if not select_phrase(view, block["text"]):
                return None
            args: dict[str, Any] = {"name": name, "locator": "selection"}
        else:
            args = {"name": name, "locator": f"paragraph:{idx}"}
            following = {i for i, _block in plain}
            if rng.random() < 0.5 and idx + 1 in following:
                span.append(idx + 1)
                args["end_locator"] = f"paragraph:{idx + 1}"

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            expected = tuple(
                name if i in span else section for i, section in enumerate(before["body_sections"])
            )
            removed, added = list_delta(before["parts"]["sections"], after["parts"]["sections"])
            plain_state = {"password": False, "protected": False, "visible": True}
            return (
                after["body_sections"] == expected
                and not removed
                and len(added) == 1
                and after["parts"]["section_names"] == {**before["parts"]["section_names"], name: plain_state}
            )

        return Call(args=args, allowed=Allowed(parts=_SECTION_PARTS), landed=landed)

    return make


def _has_values(section: dict[str, Any], expected: dict[str, Any]) -> bool:
    """True when the *section* entry holds the *expected* properties."""
    for key, value in expected.items():
        got = section.get(key)
        if key == "TextColumns":
            if not columns_match(got, *value):
                return False
        elif isinstance(value, int) and not isinstance(value, bool):
            if not isinstance(got, int) or abs(got - value) > 3:
                return False
        elif got != value:
            return False
    return True


def _changed_section(before: WriterSnap, after: WriterSnap, expected: dict[str, Any]) -> bool:
    """True when exactly one section changed, and only in the *expected* properties."""
    removed, added = list_delta(before["parts"]["sections"], after["parts"]["sections"])
    if len(removed) != 1 or len(added) != 1:
        return False
    old, new = removed[0], added[0]
    return _has_values(new, expected) and same_except(old, new, set(expected) | _DERIVED)


def _setting(
    draw: Callable[[random.Random], tuple[dict[str, Any], dict[str, Any]]], *, only: tuple[str, bool] | None = None
) -> _Maker:
    """Maker that applies the drawn ``(arguments, expected properties)`` to the last section.

    *only* is a ``(section_names state, value)`` pair the section must have, so the
    setting is one it does not have yet.
    """

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        names = _section_names(view)
        state = view["parts"]["section_names"]
        if only is not None:
            names = [name for name in names if state[name][only[0]] is only[1]]
        if not names:
            return None
        args, expected = draw(rng)

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if after["body_sections"] != before["body_sections"]:
                return False
            # A draw can repeat the values a section already has, and then nothing changes. With
            # *only* set, the target is known not to have the value, so it has to change.
            if only is None and after["parts"]["sections"] == before["parts"]["sections"]:
                return any(_has_values(section, expected) for section in before["parts"]["sections"])
            return _changed_section(before, after, expected)

        return Call(args={"name": names[-1], **args}, allowed=Allowed(parts=_SECTION_PARTS), landed=landed)

    return make


def _draw_columns(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any]]:
    count = rng.choice((2, 3, 12))
    spacing = rng.choice((0.0, 5.0, 20.0))
    return {"column_count": count, "spacing_mm": spacing}, {"TextColumns": (count, spacing)}


def _draw_margins(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any]]:
    left, right = rng.choice(((5.0, 0.0), (20.0, 15.0), (-10.0, 40.0)))
    return (
        {"left_mm": left, "right_mm": right},
        {"SectionLeftMargin": round(left * 100), "SectionRightMargin": round(right * 100)},
    )


def _draw_protection(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any]]:
    return {"protected": True}, {"IsProtected": True}


def _draw_hidden(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any]]:
    return {"visible": False}, {"IsVisible": False}


def _draw_hidden_on_condition(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any]]:
    condition = rng.choice(('Lang == "en"', "Count > 3", "1 EQ 1"))
    return {"visible": False, "condition": condition}, {"IsVisible": False, "Condition": condition}


def _make_password(*, remove: bool) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        names = _section_names(view, password=remove)
        if not names:
            return None
        name = names[-1]
        if remove:
            args: dict[str, Any] = {"name": name, "password": "", "current_password": SECTION_PASSWORD}
        else:
            args = {"name": name, "password": rng.choice(("a", SECTION_PASSWORD, "pässwörd " * 8))}

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            state = before["parts"]["section_names"]
            # Setting a password also protects the section; removing one leaves protection on.
            expected = {**state[name], "password": not remove, "protected": True}
            if after["parts"]["section_names"] != {**state, name: expected}:
                return False
            if state[name]["protected"]:
                return after["parts"]["sections"] == before["parts"]["sections"]
            return _changed_section(before, after, {"IsProtected": True})

        return Call(args=args, allowed=Allowed(parts=_SECTION_PARTS), landed=landed)

    return make


def _make_rename(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    names = _section_names(view)
    if not names:
        return None
    old = names[-1]
    new = rng.choice(("S", "Clause — résumé ", "Long " + "name " * 20)) + token(rng, "Rn")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        expected_keys = dict(before["parts"]["section_names"])
        expected_keys[new] = expected_keys.pop(old)
        return (
            after["body_sections"] == tuple(new if s == old else s for s in before["body_sections"])
            and after["parts"]["section_names"] == expected_keys
            and after["parts"]["sections"] == before["parts"]["sections"]
        )

    return Call(args={"name": old, "new_name": new}, allowed=Allowed(parts=_SECTION_PARTS), landed=landed)


def _make_delete(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    names = _section_names(view)
    if not names:
        return None
    name = names[-1]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        removed, added = list_delta(before["parts"]["sections"], after["parts"]["sections"])
        return (
            len(removed) == 1
            and not added
            and after["body_sections"] == tuple(None if s == name else s for s in before["body_sections"])
        )

    return Call(args={"name": name}, allowed=Allowed(parts=_SECTION_PARTS), landed=landed)


SECTION_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    Action("create a section by locator", "section_create", "sections", _make_create(by_selection=False)),
    Action("create a section over a selection", "section_create", "sections", _make_create(by_selection=True)),
    Action("set section columns", "section_set_columns", "sections", _setting(_draw_columns)),
    Action("set section margins", "section_set_margins", "sections", _setting(_draw_margins)),
    Action("protect a section", "section_set_protection", "sections", _setting(_draw_protection, only=("protected", False))),
    Action("hide a section", "section_set_visibility", "sections", _setting(_draw_hidden, only=("visible", True))),
    Action("hide a section on a condition", "section_set_visibility", "sections", _setting(_draw_hidden_on_condition, only=("visible", True))),
    Action("set a section password", "section_set_password", "sections", _make_password(remove=False)),
    Action("remove a section password", "section_set_password", "sections", _make_password(remove=True)),
    Action("rename a section", "section_rename", "sections", _make_rename),
    Action("delete a section", "section_delete", "sections", _make_delete),
]
