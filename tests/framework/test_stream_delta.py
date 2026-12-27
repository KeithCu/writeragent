import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from plugin.framework.stream_delta import accumulate_delta, coalesce_split_tool_calls


def test_accumulate_delta_simple():
    acc = {"a": "hello"}
    delta = {"a": " world"}
    result = accumulate_delta(acc, delta)
    assert result == {"a": "hello world"}
    assert acc is result


def test_accumulate_delta_new_key():
    acc = {"a": "hello"}
    delta = {"b": 42}
    result = accumulate_delta(acc, delta)
    assert result == {"a": "hello", "b": 42}


def test_accumulate_delta_null_base():
    acc = {"a": None}
    delta = {"a": "value"}
    result = accumulate_delta(acc, delta)
    assert result == {"a": "value"}


def test_accumulate_delta_special_keys():
    acc = {"index": 1, "type": "old"}
    delta = {"index": 2, "type": "new"}
    result = accumulate_delta(acc, delta)
    assert result == {"index": 2, "type": "new"}


def test_accumulate_delta_numeric():
    acc = {"num": 10, "float": 1.5}
    delta = {"num": 5, "float": 2.5}
    result = accumulate_delta(acc, delta)
    assert result == {"num": 15, "float": 4.0}


def test_accumulate_delta_nested_dict():
    acc = {"obj": {"x": "a"}}
    delta = {"obj": {"y": "b", "x": "c"}}
    result = accumulate_delta(acc, delta)
    assert result == {"obj": {"x": "ac", "y": "b"}}


def test_accumulate_delta_list_simple():
    acc = {"list": ["a", 1]}
    delta = {"list": ["b", 2]}
    result = accumulate_delta(acc, delta)
    assert result == {"list": ["a", 1, "b", 2]}


def test_accumulate_delta_list_objects():
    acc = {"items": []}
    delta = {"items": [{"index": 0, "val": "a"}]}
    result = accumulate_delta(acc, delta)
    assert result == {"items": [{"index": 0, "val": "a"}]}

    delta2 = {"items": [{"index": 0, "val": "b"}]}
    result2 = accumulate_delta(result, delta2)
    assert result2 == {"items": [{"index": 0, "val": "ab"}]}

    delta3 = {"items": [{"index": 1, "val": "c"}]}
    result3 = accumulate_delta(result2, delta3)
    assert result3 == {"items": [{"index": 0, "val": "ab"}, {"index": 1, "val": "c"}]}


def test_accumulate_delta_errors():
    acc = {"items": [{"index": 0, "val": "a"}]}

    # Bad index type
    with pytest.raises(TypeError):
        accumulate_delta(acc, {"items": [{"index": "0", "val": "b"}]})

    # Non-dict delta entry
    with pytest.raises(TypeError):
        accumulate_delta(acc, {"items": ["bad"]})


def test_accumulate_delta_appends_entry_without_index_or_id():
    acc: dict[object, object] = {"items": [{"index": 0, "val": "a"}]}
    result = accumulate_delta(acc, {"items": [{"val": "b"}]})
    assert result == {"items": [{"index": 0, "val": "a"}, {"val": "b"}]}


def test_accumulate_delta_google_parallel_tool_calls_without_index():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "page_get_objects", "arguments": '{"page":0}'},
                }
            ],
        },
    )
    accumulate_delta(
        acc,
        {
            "tool_calls": [
                {
                    "id": "call_7244459947610570831",
                    "type": "function",
                    "function": {"name": "page_get_objects", "arguments": '{"page":0}'},
                }
            ]
        },
    )
    calls = coalesce_split_tool_calls(acc["tool_calls"])
    assert len(calls) == 2
    assert calls[0]["id"] == "call_1"
    assert calls[0]["index"] == 0
    assert calls[0]["function"] == {"name": "page_get_objects", "arguments": '{"page":0}'}
    assert calls[1]["id"] == "call_7244459947610570831"
    assert calls[1]["index"] == 1
    assert calls[1]["function"] == {"name": "page_get_objects", "arguments": '{"page":0}'}


def test_accumulate_delta_same_id_without_index_merges():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q":'},
                }
            ]
        },
    )
    accumulate_delta(
        acc,
        {
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {"arguments": '"x"}'},
                }
            ]
        },
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["id"] == "call_1"
    assert calls[0]["function"]["name"] == "lookup"
    assert calls[0]["function"]["arguments"] == '{"q":"x"}'


def test_accumulate_delta_multiple_no_index_calls_in_one_chunk_then_follow_up():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "first", "arguments": '{"a":1}'}},
                {"id": "c2", "type": "function", "function": {"name": "second", "arguments": '{"b":'}},
            ]
        },
    )
    accumulate_delta(
        acc,
        {
            "tool_calls": [
                {"id": "c2", "function": {"arguments": "2}"}},
                {"id": "c3", "type": "function", "function": {"name": "third", "arguments": "{}"}},
            ]
        },
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 3
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"]["arguments"] == '{"a":1}'
    assert calls[1]["id"] == "c2"
    assert calls[1]["function"]["arguments"] == '{"b":2}'
    assert calls[2]["id"] == "c3"
    assert calls[2]["function"]["arguments"] == "{}"


def test_accumulate_delta_indexed_tool_call_repeated_id_and_name():
    acc: dict[object, object] = {}
    second = {"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '"x"}'}}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(acc, {"tool_calls": [second]})
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}
    assert second["id"] == "c1"
    assert second["function"]["name"] == "search"


def test_accumulate_delta_indexed_tool_call_repeated_id_only():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "function": {"arguments": '"x"}'}}]},
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}


def test_accumulate_delta_indexed_tool_call_same_index_distinct_ids():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":"x"}'}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c2", "type": "function", "function": {"name": "get_tree", "arguments": '{"a":'}}]},
    )
    # Follow-up without id must reach the newest call with index 0 (c2).
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 2
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}
    assert calls[1]["id"] == "c2"
    assert calls[1]["function"] == {"name": "get_tree", "arguments": '{"a":1}'}


def test_accumulate_delta_indexed_tool_call_alternating_fragments():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 1, "id": "c2", "type": "function", "function": {"name": "get_tree", "arguments": '{"a":'}}]},
    )
    accumulate_delta(acc, {"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]})
    accumulate_delta(acc, {"tool_calls": [{"index": 1, "function": {"arguments": "1}"}}]})
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 2
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}
    assert calls[1]["id"] == "c2"
    assert calls[1]["function"] == {"name": "get_tree", "arguments": '{"a":1}'}

    # Same index (0) with alternating fragments carrying their own ids.
    same_idx: dict[object, object] = {}
    accumulate_delta(
        same_idx,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(
        same_idx,
        {"tool_calls": [{"index": 0, "id": "c2", "type": "function", "function": {"name": "get_tree", "arguments": '{"a":'}}]},
    )
    accumulate_delta(same_idx, {"tool_calls": [{"index": 0, "id": "c1", "function": {"arguments": '"x"}'}}]})
    accumulate_delta(same_idx, {"tool_calls": [{"index": 0, "id": "c2", "function": {"arguments": "1}"}}]})
    same_calls = same_idx["tool_calls"]
    assert isinstance(same_calls, list)
    assert len(same_calls) == 2
    assert same_calls[0]["id"] == "c1"
    assert same_calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}
    assert same_calls[1]["id"] == "c2"
    assert same_calls[1]["function"] == {"name": "get_tree", "arguments": '{"a":1}'}


def test_accumulate_delta_indexed_tool_call_first_index_one():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 1, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 1, "function": {"arguments": '"x"}'}}]},
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["index"] == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"}'}


def test_accumulate_delta_indexed_tool_call_name_in_two_pieces():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "get_", "arguments": ""}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "tree", "arguments": "{}"}}]},
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "get_tree", "arguments": "{}"}


def test_accumulate_delta_indexed_tool_call_empty_id_and_name_fragments():
    acc: dict[object, object] = {}
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q":'}}]},
    )
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "", "function": {"name": "", "arguments": '"x"}'}}]},
    )
    # A differing id with empty name is not treated as a new call, and id is not concatenated.
    accumulate_delta(
        acc,
        {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "", "arguments": " "}}]},
    )
    calls = acc["tool_calls"]
    assert isinstance(calls, list)
    assert len(calls) == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"] == {"name": "search", "arguments": '{"q":"x"} '}


def test_accumulate_delta_rejects_non_plain_dict():
    """Mapping subclasses that isinstance(dict) must be rejected (plain dict only)."""
    from collections import UserDict

    from tests.harness.strip_bundle import expect_pre_or_body

    expect_pre_or_body(
        lambda: accumulate_delta(UserDict({"a": 1}), {"a": 2}),  # type: ignore[arg-type]
        body_exc=TypeError,
    )
    expect_pre_or_body(
        lambda: accumulate_delta({"a": 1}, UserDict({"a": 2})),  # type: ignore[arg-type]
        body_exc=TypeError,
    )


def test_coalesce_split_tool_calls_merges_empty_name_continuation():
    tool_calls = [
        {
            "index": 0,
            "id": "chatcmpl-tool-abc",
            "type": "function",
            "function": {
                "name": "delegate_to_subagent",
                "arguments": '{"message": "back to the Writer',
            },
        },
        {
            "index": 1,
            "id": "",
            "type": "function",
            "function": {"name": "", "arguments": ' sidebar."\n}'},
        },
    ]
    out = coalesce_split_tool_calls(tool_calls)
    assert len(out) == 1
    assert out[0]["id"] == "chatcmpl-tool-abc"
    assert out[0]["function"]["name"] == "delegate_to_subagent"
    assert out[0]["function"]["arguments"] == '{"message": "back to the Writer sidebar."\n}'
    assert out[0]["index"] == 0


def test_coalesce_split_tool_calls_merges_cerebras_lookup_stream_split():
    # Same OpenRouter/Cerebras gpt-oss shape as the client stream fixture:
    # new index, empty id/name, remainder of arguments.
    out = coalesce_split_tool_calls(
        [
            {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"query":"part'},
            },
            {
                "index": 1,
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ' two"}'},
            },
        ]
    )
    assert len(out) == 1
    assert out[0]["id"] == "call_1"
    assert out[0]["function"]["name"] == "lookup"
    assert out[0]["function"]["arguments"] == '{"query":"part two"}'
    assert out[0]["index"] == 0


def test_coalesce_split_tool_calls_lone_empty_name_dropped():
    assert coalesce_split_tool_calls([
        {"index": 0, "id": "", "function": {"name": "", "arguments": " orphan"}},
    ]) == []
    assert coalesce_split_tool_calls(None) == []
    assert coalesce_split_tool_calls([]) == []


def test_coalesce_strips_harmony_suffix_from_tool_name():
    out = coalesce_split_tool_calls([
        {"id": "c1", "function": {"name": "read_range<|channel|>commentary", "arguments": "{}"}},
    ])
    assert len(out) == 1
    assert out[0]["id"] == "c1"
    assert out[0]["function"]["name"] == "read_range"
    assert out[0]["function"]["arguments"] == "{}"


def test_coalesce_keeps_tag_only_name_as_its_own_call():
    out = coalesce_split_tool_calls([
        {"id": "c1", "function": {"name": "a", "arguments": "{"}},
        {"id": "c2", "function": {"name": "<|channel|>x", "arguments": "}"}},
    ])
    assert len(out) == 2
    assert out[0]["function"]["name"] == "a"
    assert out[0]["function"]["arguments"] == "{"
    assert out[1]["function"]["name"] == "<|channel|>x"
    assert out[1]["function"]["arguments"] == "}"


@pytest.mark.verification
@given(parts=st.lists(st.text(max_size=20), min_size=1, max_size=6))
@settings(max_examples=60)
def test_hypothesis_content_concat(parts: list[str]) -> None:
    acc: dict = {}
    for part in parts:
        accumulate_delta(acc, {"content": part})
    assert acc["content"] == "".join(parts)
