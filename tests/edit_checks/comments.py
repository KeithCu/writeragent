# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer comment edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import SAMPLE_TEXTS, Action, Call
from tests.edit_checks.writer_helpers import list_delta, token
from tests.edit_checks.writer_types import Allowed, WriterSnap

FIXTURE_KEYS: dict[str, str] = {"replace the workflow comment": "workflow_comment"}
LEFT_OUT: dict[str, str] = {}

_Maker = Callable[[WriterSnap, random.Random], "Call[WriterSnap, Allowed] | None"]

_WORKFLOW_AUTHOR = "MCP-WORKFLOW"
_COMMENT_PARTS = frozenset({"comments"})
# A snapshot comment is (author, content, parent key, resolved, marked text, is range).
_AUTHOR, _CONTENT, _PARENT, _RESOLVED = 0, 1, 2, 3


def _listed(view: WriterSnap) -> list[dict[str, Any]]:
    return view["read"]("comment_list")["comments"]


def _draw_text(rng: random.Random) -> str:
    return f"{rng.choice(SAMPLE_TEXTS)} {token(rng, 'Cm')}"


def _leaves(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Comments with no replies, so editing one changes no other comment's parent."""
    parents = {c["parent_name"] for c in comments if c["parent_name"]}
    return [c for c in comments if c["name"] not in parents]


def _keys(comments: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    return [(c[_AUTHOR], c[_CONTENT]) for c in comments]


def _make_reply(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    comments = [c for c in _listed(view) if not c["parent_name"]]
    if not comments:
        return None
    parent = comments[-1]
    content = _draw_text(rng)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        removed, added = list_delta(before["parts"]["comments"], after["parts"]["comments"])
        if removed or len(added) != 1:
            return False
        reply = added[0]
        return (
            reply[_CONTENT] == content
            and reply[_PARENT] is not None
            and reply[_PARENT][:2] == (parent["author"], parent["content"])
        )

    return Call(
        args={"content": content, "parent_name": parent["name"], "author": "Dana"},
        allowed=Allowed(parts=_COMMENT_PARTS),
        landed=landed,
    )


def _one_comment_changed(
    target: dict[str, Any], field: int, value: Any
) -> Callable[[WriterSnap, WriterSnap], bool]:
    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        removed, added = list_delta(before["parts"]["comments"], after["parts"]["comments"])
        if len(removed) != 1 or len(added) != 1:
            return False
        old, new = removed[0], added[0]
        if (old[_AUTHOR], old[_CONTENT]) != (target["author"], target["content"]):
            return False
        return new == (*old[:field], value, *old[field + 1 :])

    return landed


def _make_edit(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    leaves = _leaves(_listed(view))
    if not leaves:
        return None
    target = leaves[-1]
    content = _draw_text(rng)
    return Call(
        args={"name": target["name"], "content": content},
        allowed=Allowed(parts=_COMMENT_PARTS),
        landed=_one_comment_changed(target, _CONTENT, content),
    )


def _make_resolve(*, with_reply: bool) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        leaves = [c for c in _leaves(_listed(view)) if not c["resolved"]]
        if not leaves:
            return None
        target = leaves[-1]
        args: dict[str, Any] = {"name": target["name"]}
        if not with_reply:
            return Call(
                args=args,
                allowed=Allowed(parts=_COMMENT_PARTS),
                landed=_one_comment_changed(target, _RESOLVED, True),
            )
        closing = _draw_text(rng)
        args["resolution"] = closing

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            removed, added = list_delta(before["parts"]["comments"], after["parts"]["comments"])
            if len(removed) != 1 or len(added) != 2:
                return False
            resolved = [c for c in added if (c[_AUTHOR], c[_CONTENT]) == (target["author"], target["content"])]
            replies = [c for c in added if c[_CONTENT] == closing]
            if not (resolved and resolved[0][_RESOLVED] and replies and replies[0][_PARENT] is not None):
                return False
            return replies[0][_PARENT][:2] == (target["author"], target["content"])

        return Call(args=args, allowed=Allowed(parts=_COMMENT_PARTS), landed=landed)

    return make


def _deleted(expected: list[tuple[str, str]]) -> Callable[[WriterSnap, WriterSnap], bool]:
    """True when exactly the comments with these ``(author, content)`` pairs are gone."""

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        removed, added = list_delta(before["parts"]["comments"], after["parts"]["comments"])
        return not added and sorted(_keys(removed)) == sorted(expected)

    return landed


def _thread(comments: list[dict[str, Any]], roots: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """``(author, content)`` of *roots* and every reply below them."""
    found = {c["name"]: c for c in roots}
    grew = True
    while grew:
        grew = False
        for comment in comments:
            if comment["name"] not in found and comment["parent_name"] in found:
                found[comment["name"]] = comment
                grew = True
    return [(c["author"], c["content"]) for c in found.values()]


def _make_delete_by_name(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    comments = _listed(view)
    parents = [c for c in comments if any(o["parent_name"] == c["name"] for o in comments)]
    pool = parents or comments
    if not pool:
        return None
    target = pool[-1]
    return Call(
        args={"name": target["name"]},
        allowed=Allowed(parts=_COMMENT_PARTS),
        landed=_deleted(_thread(comments, [target])),
    )


def _make_delete_by_author(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    comments = _listed(view)
    if not comments:
        return None
    author = rng.choice(sorted({c["author"] for c in comments}))
    return Call(
        args={"author": author},
        allowed=Allowed(parts=_COMMENT_PARTS),
        landed=_deleted(_thread(comments, [c for c in comments if c["author"] == author])),
    )


def _make_workflow(*, replace: bool) -> _Maker:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        existing = [c for c in view["parts"]["comments"] if c[_AUTHOR] == _WORKFLOW_AUTHOR]
        if bool(existing) is not replace:
            return None
        content = f"status: {token(rng, 'Wf')}\nnote: {rng.choice(('', 'ok', 'é — 日本語'))}".strip()

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            removed, added = list_delta(before["parts"]["comments"], after["parts"]["comments"])
            return (
                len(removed) == len(existing)
                and len(added) == 1
                and added[0][_AUTHOR] == _WORKFLOW_AUTHOR
                and added[0][_CONTENT] == content
            )

        return Call(args={"content": content}, allowed=Allowed(parts=_COMMENT_PARTS), landed=landed)

    return make


COMMENT_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    Action("reply to a comment", "comment_add", "comments", _make_reply),
    Action("edit a comment", "comment_edit", "comments", _make_edit),
    Action("resolve a comment", "comment_resolve", "comments", _make_resolve(with_reply=False)),
    Action("resolve a comment with a closing reply", "comment_resolve", "comments", _make_resolve(with_reply=True)),
    Action("delete a comment thread by name", "comment_delete", "comments", _make_delete_by_name),
    Action("delete comments by author", "comment_delete", "comments", _make_delete_by_author),
    Action("create the workflow comment", "comment_set_workflow", "comments", _make_workflow(replace=False)),
    Action("replace the workflow comment", "comment_set_workflow", "comments", _make_workflow(replace=True)),
]
