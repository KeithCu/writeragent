"""Tests for the images_search tool and Commons image search."""

import sqlite3
import time
import urllib.parse
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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


HIT = "Image results for Akihabara shop:\n1. File:X.jpg\n   image: https://upload.wikimedia.org/x.jpg"


def _cached_tool(db, **kwargs):
    return ImagesSearchTool(cache_path=db, cache_max_mb=10, cache_max_age_days=30, **kwargs)


def _rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT kind, key FROM web_cache").fetchall()
    finally:
        conn.close()


def test_disk_cache_serves_later_run_without_calling_commons(tmp_path):
    db = str(tmp_path / "writeragent_web_cache.db")
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=HIT) as search:
        assert _cached_tool(db).forward("Akihabara shop") == HIT
        # A new tool instance stands for a later research run or a restart.
        assert _cached_tool(db).forward("  akihabara   SHOP ") == HIT
        assert _cached_tool(db).forward(["site:commons.wikimedia.org Akihabara shop jpg"]) == HIT
    assert search.call_count == 1
    assert _rows(db) == [("images", "images|akihabara shop")]


def test_disk_cache_is_shared_with_web_search_database(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db = str(tmp_path / "writeragent_web_cache.db")
    _web_cache_set(db, "search", "any|something", "web result", 10 * 1024 * 1024)
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=HIT):
        _cached_tool(db).forward("Akihabara shop")
    assert sorted(_rows(db)) == [("images", "images|akihabara shop"), ("search", "any|something")]


def test_disk_cache_does_not_store_errors_or_empty_results(tmp_path):
    db = str(tmp_path / "writeragent_web_cache.db")
    error = f"{SEARCH_ERROR_PREFIX} Wikimedia Commons search is unavailable or busy right now."
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=error) as search:
        assert _cached_tool(db).forward("Akihabara shop") == error
        # A later run tries Commons again instead of replaying the rate-limit error.
        assert _cached_tool(db).forward("Akihabara shop") == error
    assert search.call_count == 2
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value="No images found! Try a less restrictive/shorter query.") as search:
        _cached_tool(db).forward("nothing here")
        _cached_tool(db).forward("nothing here")
    assert search.call_count == 2
    assert _rows(db) == []


def test_disk_cache_respects_age_limit_and_disabled_cache(tmp_path):
    db = str(tmp_path / "writeragent_web_cache.db")
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=HIT) as search:
        _cached_tool(db).forward("Akihabara shop")
        conn = sqlite3.connect(db)
        conn.execute("UPDATE web_cache SET created_at = ?", (time.time() - 31 * 86400,))
        conn.commit()
        conn.close()
        _cached_tool(db).forward("Akihabara shop")
        assert search.call_count == 2

        off = str(tmp_path / "off.db")
        ImagesSearchTool(cache_path=off, cache_max_mb=0).forward("PC Koubou")
        ImagesSearchTool(cache_path=off, cache_max_mb=0).forward("PC Koubou")
        assert search.call_count == 4
    assert not (tmp_path / "off.db").exists()


def test_operator_only_phrase_is_skipped():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", side_effect=lambda q, **k: f"Image results for {q}:") as search:
        result = ImagesSearchTool().forward(["filetype:jpg", "Akihabara"])
        assert ImagesSearchTool().forward("filetype:jpg") == "images_search needs a search phrase."
    assert [c.args[0] for c in search.call_args_list] == ["Akihabara"]
    assert "No images found" not in result
    assert result == "Image results for Akihabara:"


def test_list_is_bounded_to_five_phrases():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", side_effect=lambda q, **k: f"Image results for {q}:") as search:
        result = ImagesSearchTool().forward([f"phrase {n}" for n in range(7)])
    assert search.call_count == 5
    assert "Image results for phrase 4:" in result
    assert "Image results for phrase 5:" not in result
    assert "2 more phrase(s) skipped" in result


def _run_agent_with_steps(steps, approval, db=None):
    """Drive _run_web_agent's tool_call_handler over fake images_search/web_search steps."""
    from plugin.chatbot import web_research

    calls = []
    outcome = {}

    class _Executor:
        def __init__(self, _ctx):
            pass

        def execute_safe(self, agent, _task, tool_call_handler=None, **_kwargs):
            outcome["tools"] = dict(agent.tools)
            for step in steps:
                res = tool_call_handler(step)
                if res is not None:
                    outcome["stopped"] = res
                    return res
                tool = agent.tools[step.name]
                calls.append((step.name, step.arguments))
                outcome.setdefault("results", []).append(tool(**step.arguments) if isinstance(step.arguments, dict) else None)
            return "done"

    params = SimpleNamespace(
        max_steps=6,
        browser=None,
        cache_path=db,
        cache_max_mb=10 if db else 0,
        cache_max_age_days=30,
        cancel=None,
        pages=web_research.PageStore(),
        smol_model=MagicMock(),
        append_thinking_callback=None,
        chat_append_callback=None,
        approval_callback=approval,
        status_callback=None,
        outer_query="images of Akihabara",
    )
    with patch("plugin.chatbot.smol_agent.SmolAgentExecutor", _Executor):
        web_research._run_web_agent(None, "images of Akihabara", None, params)
    return calls, outcome


def _step(name, arguments):
    return SimpleNamespace(name=name, arguments=arguments)


def test_images_search_asks_approval_with_rewritten_phrases():
    approvals = []

    def approve(preview, tool_name, _args):
        approvals.append((preview, tool_name))
        return True

    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", side_effect=lambda q, **k: f"Image results for {q}:") as search:
        calls, _ = _run_agent_with_steps(
            [_step("images_search", {"query": ["site:commons.wikimedia.org Akihabara jpg", "PC Koubou"]})], approve
        )
    assert approvals == [("Akihabara\nPC Koubou", "images_search")]
    assert search.call_count == 2
    assert calls[0][0] == "images_search"


def test_images_search_rejection_stops_before_sending():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images") as search:
        calls, outcome = _run_agent_with_steps([_step("images_search", {"query": "Akihabara"})], lambda *_a: False)
    search.assert_not_called()
    assert calls == []
    assert "stopped" in outcome


def test_images_search_edit_replaces_phrases():
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", side_effect=lambda q, **k: f"Image results for {q}:") as search:
        calls, _ = _run_agent_with_steps(
            [_step("images_search", {"query": ["Akihabara", "PC Koubou"]})], lambda *_a: (True, "Osaka shop\nKobe shop")
        )
    assert [c.args[0] for c in search.call_args_list] == ["Osaka shop", "Kobe shop"]
    assert calls[0][1]["query"] == ["Osaka shop", "Kobe shop"]


def test_images_search_without_approval_callback_sends_directly():
    # Deep-research workers run with approval_callback cleared after the single run-level approval.
    with patch("plugin.contrib.smolagents.default_tools.search_commons_images", return_value=HIT) as search:
        calls, outcome = _run_agent_with_steps([_step("images_search", {"query": "Akihabara shop"})], None)
    assert search.call_count == 1
    tool = outcome["tools"]["images_search"]
    assert tool._cache_max_age_days == 30
