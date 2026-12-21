"""Tests for the images_search tool and Commons image search."""

import urllib.parse
from unittest.mock import patch

from plugin.chatbot.commons_search import SEARCH_ERROR_PREFIX, search_commons_images
from plugin.contrib.smolagents.default_tools import ImagesSearchTool
from plugin.framework.constants import USER_AGENT
from plugin.framework.errors import NetworkError


def _page(title, index, url, mime="image/jpeg"):
    return {"title": title, "index": index, "imageinfo": [{"url": url, "mime": mime}]}


def _payload(*pages):
    return {"query": {"pages": list(pages)}}


PC_KOUBOU = _payload(
    _page(
        "File:Windows10 Count Down at Pasocon Kobo Higashi-Osaka1.jpg",
        2,
        "https://upload.wikimedia.org/wikipedia/commons/8/8f/Windows10_Count_Down_at_Pasocon_Kobo_Higashi-Osaka1.jpg?utm_source=commons.wikimedia.org",
    ),
    _page(
        "File:PC Koubou Higashi-Osaka.jpg",
        1,
        "https://upload.wikimedia.org/wikipedia/commons/b/b8/PC_Koubou_Higashi-Osaka.jpg?utm_source=commons.wikimedia.org",
    ),
    _page("File:Some clip.webm", 3, "https://upload.wikimedia.org/wikipedia/commons/1/11/Some_clip.webm", "video/webm"),
)


def test_image_search_requests_direct_urls_with_writeragent_user_agent():
    captured = {}

    def _fake(url, data=None, headers=None, **_kwargs):
        captured["url"] = url
        captured["headers"] = headers or {}
        return PC_KOUBOU

    with patch("plugin.chatbot.commons_search.sync_request", side_effect=_fake):
        result = search_commons_images('site:commons.wikimedia.org "PC Koubou" Akihabara jpg')

    params = urllib.parse.parse_qs(urllib.parse.urlparse(captured["url"]).query)
    assert params["generator"] == ["search"]
    assert params["gsrnamespace"] == ["6"]
    assert params["gsrsearch"] == ['"PC Koubou" Akihabara']
    assert params["prop"] == ["imageinfo"]
    assert captured["headers"]["User-Agent"] == USER_AGENT
    assert USER_AGENT == "WriterAgent (https://github.com/KeithCu/writeragent)"

    # Search rank order, direct URLs without tracking query, non-images dropped.
    first = result.index("File:PC Koubou Higashi-Osaka.jpg")
    second = result.index("File:Windows10 Count Down")
    assert first < second
    assert "image: https://upload.wikimedia.org/wikipedia/commons/b/b8/PC_Koubou_Higashi-Osaka.jpg\n" in result
    assert "utm_source" not in result
    assert "webm" not in result
    assert "page: https://commons.wikimedia.org/wiki/File:PC_Koubou_Higashi-Osaka.jpg" in result


def test_image_search_no_hits():
    with patch("plugin.chatbot.commons_search.sync_request", return_value={"batchcomplete": True}):
        assert search_commons_images("nothing here").startswith("No images found")
    assert search_commons_images("   ").startswith("No images found")


def test_image_search_persistent_429_returns_error_after_transport_retries():
    err = NetworkError("HTTP 429", code="HTTP_ERROR", details={"status": 429})
    with patch("plugin.chatbot.commons_search.sync_request", side_effect=err) as req:
        result = search_commons_images("Akihabara")
    assert result.startswith(SEARCH_ERROR_PREFIX)
    assert "unavailable or busy" in result
    # The shared transport does the bounded 429 backoff; the tool itself sends once.
    assert req.call_count == 1


def test_image_search_retries_busy_cirrussearch():
    busy = {"error": {"code": "cirrussearch-too-busy-error", "info": "busy"}}
    with (
        patch("plugin.chatbot.commons_search.sync_request", side_effect=[busy, PC_KOUBOU]) as req,
        patch("plugin.chatbot.commons_search.wait_abortable", return_value=True) as waited,
    ):
        result = search_commons_images("PC Koubou")
    assert req.call_count == 2
    waited.assert_called_once()
    assert "File:PC Koubou Higashi-Osaka.jpg" in result


def test_tool_deduplicates_identical_phrases_in_one_call():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value="Image results for x:\n1. File:X.jpg") as search:
        result = ImagesSearchTool().forward(["Akihabara shop", "akihabara  shop", "Akihabara shop"])
    assert search.call_count == 1
    assert result.count("File:X.jpg") == 1


def test_tool_searches_each_distinct_phrase_in_a_list():
    def _fake(query, **_kwargs):
        return f"Image results for {query}:"

    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", side_effect=_fake) as search:
        result = ImagesSearchTool().forward(["Akihabara shop", "PC Koubou"])
    assert search.call_count == 2
    assert "Image results for Akihabara shop:" in result
    assert "Image results for PC Koubou:" in result


def test_tool_reuses_result_for_repeated_phrase_across_calls():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value="Image results for x:\n1. File:X.jpg") as search:
        tool = ImagesSearchTool()
        first = tool.forward("Akihabara shop")
        second = tool.forward("  akihabara shop ")
    assert search.call_count == 1
    assert first == second


def test_tool_does_not_repeat_request_after_rate_limit_error():
    error = f"{SEARCH_ERROR_PREFIX} Wikimedia Commons search is unavailable or busy right now."
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=error) as search:
        tool = ImagesSearchTool()
        assert tool.forward("Akihabara shop") == error
        assert tool.forward("Akihabara shop") == error
    assert search.call_count == 1


def test_tool_empty_query():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images") as search:
        assert ImagesSearchTool().forward([]) == "images_search needs a search phrase."
    search.assert_not_called()


def test_tool_schema_accepts_string_and_list():
    from plugin.contrib.smolagents.tools import validate_tool_arguments

    tool = ImagesSearchTool()
    validate_tool_arguments(tool, {"query": "Akihabara"})
    validate_tool_arguments(tool, {"query": ["Akihabara", "PC Koubou"]})


def test_web_research_subagent_gets_images_search():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from plugin.chatbot import web_research

    captured = {}

    class _Executor:
        def __init__(self, _ctx):
            pass

        def execute_safe(self, agent, _task, **_kwargs):
            captured["tools"] = dict(agent.tools)
            captured["instructions"] = getattr(agent, "instructions", "")
            return "done"

    params = SimpleNamespace(
        max_steps=6,
        browser=None,
        cache_path=None,
        cache_max_mb=0,
        cache_max_age_days=30,
        cancel=None,
        pages=web_research.PageStore(),
        smol_model=MagicMock(),
        append_thinking_callback=None,
        chat_append_callback=None,
        approval_callback=None,
        status_callback=None,
        outer_query="images of Akihabara",
    )
    with patch("plugin.chatbot.smol_agent.SmolAgentExecutor", _Executor):
        web_research._run_web_agent(None, "images of Akihabara", None, params)

    assert "images_search" in captured["tools"]
    assert isinstance(captured["tools"]["images_search"], ImagesSearchTool)
    assert "web_search" in captured["tools"]
