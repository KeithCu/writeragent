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
"""SSE snapshot merge and tool-call repair for streaming and sync responses.

``accumulate_delta`` and ``coalesce_split_tool_calls`` run inside the LLM
client while it builds an assistant message. The UI drain never calls them.
"""

from __future__ import annotations

from typing import Any, cast

from plugin.framework.deal_shim import deal

# ── Streaming Delta Accumulation (OpenAI-Compatible) ───────────────


# Portions below copied from openai-python (https://github.com/openai/openai-python)
# src/openai/lib/streaming/_deltas.py
# License: Apache 2.0 (https://github.com/openai/openai-python/blob/main/LICENSE)


@deal.pre(lambda acc, delta: type(acc) is dict and type(delta) is dict)
@deal.post(lambda result: isinstance(result, dict))
@deal.raises(TypeError)
def accumulate_delta(acc: dict[object, object], delta: dict[object, object]) -> dict[object, object]:
    """Merge a streaming chunk delta into an accumulated message/snapshot.

    Required for tool-calling: used in stream_request_with_tools to build the full
    assistant message from SSE chunks. ``tool_calls`` entries with ``index`` go
    through ``_merge_indexed_tool_call``; other lists merge by ``index``; entries
    without ``index`` merge with the earlier entry that has the same ``id``, or
    are appended; strings are concatenated.
    """
    # Recursive merge of unbounded nested dicts/strings hangs deep check even with
    # a top-level len cap. Pytest still runs @deal; check-all skips this entry.
    # crosshair: off
    if type(acc) is not dict or type(delta) is not dict:
        raise TypeError("accumulate_delta requires plain dict acc and delta")
    for key, delta_value in delta.items():
        # Missing key and explicit None take the delta as-is. `index` is an
        # array slot and `type` is a discriminated-union tag (openai-python
        # streaming/_deltas.py); both are overwritten, not concatenated.
        if acc.get(key) is None or key in ("index", "type"):
            acc[key] = delta_value
            continue

        acc_value = acc[key]

        if isinstance(acc_value, str) and isinstance(delta_value, str):
            acc_value += delta_value
        elif isinstance(acc_value, (int, float)) and isinstance(delta_value, (int, float)):
            acc_value += delta_value
        elif isinstance(acc_value, dict) and isinstance(delta_value, dict):
            acc_value = accumulate_delta(cast("dict[object, object]", acc_value), cast("dict[object, object]", delta_value))
        elif isinstance(acc_value, list) and isinstance(delta_value, list):
            # for lists of non-dictionary items we'll only ever get new entries
            # in the array, existing entries will never be changed
            if all(isinstance(x, (str, int, float)) for x in acc_value):
                cast("list[Any]", acc_value).extend(delta_value)
                continue

            for delta_entry in delta_value:
                if not isinstance(delta_entry, dict):
                    raise TypeError(f"Unexpected list delta entry is not a dictionary: {delta_entry}")

                entries = cast("list[Any]", acc_value)
                if "index" not in delta_entry:
                    # Google's OpenAI-compatible endpoint (generativelanguage.googleapis.com/v1beta/openai)
                    # streams each tool call whole, with an `id` and no `index`. A later entry with the
                    # same `id` continues that call; anything else is a new entry. `id` is left out of
                    # the merge because strings concatenate and the call id must stay intact.
                    entry_id = cast("dict[str, Any]", delta_entry).get("id")
                    match = next(
                        (i for i, e in enumerate(entries) if entry_id and isinstance(e, dict) and e.get("id") == entry_id),
                        None,
                    )
                    if match is None:
                        entries.append(delta_entry)
                    else:
                        rest = {k: v for k, v in delta_entry.items() if k != "id"}
                        entries[match] = accumulate_delta(cast("dict[object, object]", entries[match]), rest)
                    continue
                index = cast("dict[str, Any]", delta_entry)["index"]

                if not isinstance(index, int):
                    raise TypeError(f"Unexpected, list delta entry `index` value is not an integer; {index}")

                if key == "tool_calls":
                    _merge_indexed_tool_call(entries, cast("dict[str, Any]", delta_entry), index)
                    continue

                try:
                    acc_entry = cast("list[Any]", acc_value)[index]
                except IndexError:
                    cast("list[Any]", acc_value).insert(index, delta_entry)
                else:
                    if not isinstance(acc_entry, dict):
                        raise TypeError("not handled yet")

                    cast("list[Any]", acc_value)[index] = accumulate_delta(cast("dict[object, object]", acc_entry), cast("dict[object, object]", delta_entry))

        acc[key] = acc_value

    return acc


def _merge_indexed_tool_call(entries: list[Any], delta_entry: dict[str, Any], index: int) -> None:
    """Merge an indexed ``tool_calls`` fragment into ``entries``.

    Some OpenAI-compatible servers repeat ``id`` and ``function.name`` on every
    fragment, give parallel calls the same ``index`` with distinct ``id``s, or
    start numbering above 0. Match by ``index`` value (preferring a matching
    ``id`` when present, otherwise newest first), append when none matches or
    when a different ``id`` arrives with a ``name``, and drop repeated ``id``
    and equal ``name`` strings so they are not concatenated.
    """
    entry_id = delta_entry.get("id")
    match: int | None = None
    for i in range(len(entries) - 1, -1, -1):
        entry = entries[i]
        if not isinstance(entry, dict) or entry.get("index") != index:
            continue
        if match is None:
            match = i
        if entry_id and entry.get("id") == entry_id:
            match = i
            break
    if match is None:
        entries.append(delta_entry)
        return

    acc_entry = cast("dict[str, Any]", entries[match])
    acc_id = acc_entry.get("id")
    delta_fn_raw = delta_entry.get("function")
    delta_fn = cast("dict[str, Any]", delta_fn_raw) if isinstance(delta_fn_raw, dict) else None
    delta_name = delta_fn.get("name") if delta_fn is not None else None
    if entry_id and acc_id and entry_id != acc_id and delta_name:
        entries.append(delta_entry)
        return

    rest: dict[str, Any] = dict(delta_entry)
    if acc_id:
        rest.pop("id", None)
    acc_fn_raw = acc_entry.get("function")
    if isinstance(acc_fn_raw, dict) and delta_fn is not None:
        acc_name = cast("dict[str, Any]", acc_fn_raw).get("name")
        if acc_name and delta_name == acc_name:
            fn_rest = dict(delta_fn)
            fn_rest.pop("name", None)
            rest["function"] = fn_rest
    entries[match] = accumulate_delta(cast("dict[object, object]", acc_entry), cast("dict[object, object]", rest))


def _tool_name_without_template_suffix(name: str) -> str:
    """Strip a leaked chat-template channel tag from a tool name."""
    # gpt-oss (harmony chat format) sometimes appends its channel tag to the
    # function name (e.g. ``read_range<|channel|>commentary``). ``<|``
    # never appears in a real tool name, so everything from the first ``<|``
    # on is dropped. A name that is only a tag is left alone so the registry
    # reports it as unknown instead of merging it as a split fragment.
    if "<|" not in name:
        return name
    prefix = name.split("<|", 1)[0].strip()
    return prefix or name


def coalesce_split_tool_calls(tool_calls: object) -> list[Any]:
    """Merge provider stream-split phantom tool_calls into the prior real call.

    OpenRouter/gpt-oss-120b:nitro streaming sometimes emits a second tool_call
    delta with a new ``index``, empty ``id``, empty ``function.name``, and the
    remainder of the previous call's JSON ``arguments``. Without coalescing,
    the empty-name call is executed (UNKNOWN_TOOL / ``tool_call_id: ""``) and
    the next API round 400s with ``tool_calls[n].function.name must be a
    non-empty string``.

    Also strips leaked chat-template channel tags (such as
    ``<|channel|>commentary``) from kept function names so both streaming and
    sync tool calls reach the registry with clean names.

    Walks ``tool_calls`` in order. Empty/missing ``function.name`` entries
    append their ``function.arguments`` string onto the previous kept call and
    are dropped. With no previous kept call, the empty-name entry is dropped.
    Kept calls are re-indexed from 0.
    """
    if not isinstance(tool_calls, list):
        return []
    kept: list[dict[str, Any]] = []
    # ty: isinstance(list) on object, then isinstance(dict) on items, infers
    # dict[Never, Never] so .get("function") is invalid-argument-type.
    for raw in cast("list[Any]", tool_calls):
        if not isinstance(raw, dict):
            continue
        tc = cast("dict[str, Any]", raw)
        fn_raw = tc.get("function")
        fn = cast("dict[str, Any]", fn_raw if isinstance(fn_raw, dict) else {})
        name = fn.get("name")
        if name:
            kept_tc = dict(tc)
            kept_fn = dict(fn)
            if isinstance(name, str):
                kept_fn["name"] = _tool_name_without_template_suffix(name)
            kept_tc["function"] = kept_fn
            kept.append(kept_tc)
            continue
        if not kept:
            continue
        prev_fn = kept[-1]["function"]
        prev_args = prev_fn.get("arguments")
        new_args = fn.get("arguments")
        prev_fn["arguments"] = ("" if prev_args is None else str(prev_args)) + ("" if new_args is None else str(new_args))
    for i, tc in enumerate(kept):
        tc["index"] = i
    return kept
