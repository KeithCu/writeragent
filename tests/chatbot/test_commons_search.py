"""Tests for Wikimedia Commons query detection, rewrite, and API search."""

from unittest.mock import patch

from plugin.chatbot.commons_search import (
    SEARCH_ERROR_PREFIX,
    commons_file_page_url,
    format_commons_search_results,
    is_commons_search_query,
    rewrite_commons_search_query,
    search_commons,
)
from plugin.framework.errors import NetworkError
from plugin.framework.send_cancellation import SendCancellation


KEITH_QUERY = (
    'site:commons.wikimedia.org "PC Koubou" OR "PC工房" OR "パソコン工房" '
    '"Akihabara" OR "秋葉原" jpg'
)
KEITH_REWRITTEN = (
    '"PC Koubou" OR "PC工房" OR "パソコン工房" "Akihabara" OR "秋葉原"'
)


def test_detects_commons_site_query():
    assert is_commons_search_query(KEITH_QUERY)
    assert is_commons_search_query("SITE:commons.wikimedia.org cat")
    assert is_commons_search_query("site:www.commons.wikimedia.org/wiki cat")
    assert not is_commons_search_query("PC Koubou Akihabara jpg")
    assert not is_commons_search_query("site:en.wikipedia.org Paris")
    assert not is_commons_search_query("site:commons.wikimedia.org.example cat")


def test_rewrite_strips_site_and_trailing_jpg_keeps_quotes_and_or():
    assert rewrite_commons_search_query(KEITH_QUERY) == KEITH_REWRITTEN
    assert rewrite_commons_search_query(
        'site:commons.wikimedia.org filetype:png "red fox"'
    ) == '"red fox"'
    assert rewrite_commons_search_query(
        'site:commons.wikimedia.org "shop jpg"'
    ) == '"shop jpg"'


def test_file_page_url_encodes_title():
    assert commons_file_page_url("File:PC Koubou Higashi-Osaka.jpg") == (
        "https://commons.wikimedia.org/wiki/File:PC_Koubou_Higashi-Osaka.jpg"
    )


def test_format_results_includes_title_and_description_url():
    html = format_commons_search_results(
        [
            {
                "title": "File:PC Koubou Higashi-Osaka.jpg",
                "snippet": 'Description<span class="searchmatch">PC</span> Koubou',
            }
        ],
        max_results=10,
    )
    assert "File:PC Koubou Higashi-Osaka.jpg" in html
    assert "https://commons.wikimedia.org/wiki/File:PC_Koubou_Higashi-Osaka.jpg" in html
    assert "PC Koubou" in html
    assert "<span" not in html


def test_search_commons_sends_rewritten_query_to_api():
    captured = {}

    def _fake_sync_request(url, data=None, headers=None, **_kwargs):
        captured["url"] = url
        captured["data"] = data
        captured["headers"] = headers or {}
        return {
            "query": {
                "search": [
                    {"title": "File:Pasocon Kobo Osaka Nipponbashi.jpg", "snippet": "shop"},
                ]
            }
        }

    with patch("plugin.chatbot.commons_search.sync_request", side_effect=_fake_sync_request):
        result = search_commons(KEITH_QUERY)

    assert captured["data"] is None
    assert "commons.wikimedia.org/w/api.php" in captured["url"]
    assert "srnamespace=6" in captured["url"]
    assert "site%3Acommons.wikimedia.org" not in captured["url"]
    assert "PC+Koubou" in captured["url"] or "PC%20Koubou" in captured["url"]
    assert "jpg" not in captured["url"].split("srsearch=")[-1].lower()
    assert "File:Pasocon Kobo Osaka Nipponbashi.jpg" in result
    assert "https://commons.wikimedia.org/wiki/File:Pasocon_Kobo_Osaka_Nipponbashi.jpg" in result


def test_search_commons_retries_busy_then_returns_hits():
    calls = {"n": 0}

    def _fake_sync_request(_url, data=None, headers=None, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "error": {
                    "code": "cirrussearch-too-busy-error",
                    "info": "Search is currently too busy. Please try again later.",
                }
            }
        return {"query": {"search": [{"title": "File:PC Koubou Higashi-Osaka.jpg", "snippet": ""}]}}

    with (
        patch("plugin.chatbot.commons_search.sync_request", side_effect=_fake_sync_request),
        patch("plugin.chatbot.commons_search.wait_abortable", return_value=True) as waited,
    ):
        result = search_commons("site:commons.wikimedia.org PC Koubou")

    assert calls["n"] == 2
    waited.assert_called_once()
    assert "File:PC Koubou Higashi-Osaka.jpg" in result


def test_search_commons_busy_exhausted_returns_error_without_hanging():
    busy = {
        "error": {
            "code": "cirrussearch-too-busy-error",
            "info": "Search is currently too busy. Please try again later.",
        }
    }

    with (
        patch("plugin.chatbot.commons_search.sync_request", return_value=busy) as req,
        patch("plugin.chatbot.commons_search.wait_abortable", return_value=True) as waited,
    ):
        result = search_commons("site:commons.wikimedia.org PC Koubou")

    assert result.startswith(SEARCH_ERROR_PREFIX)
    assert "unavailable or busy" in result
    assert req.call_count == 4
    assert waited.call_count == 3


def test_search_commons_stop_during_busy_wait():
    busy = {"error": {"code": "cirrussearch-too-busy-error", "info": "busy"}}
    with (
        patch("plugin.chatbot.commons_search.sync_request", return_value=busy),
        patch("plugin.chatbot.commons_search.wait_abortable", return_value=False),
    ):
        result = search_commons(
            "site:commons.wikimedia.org PC Koubou",
            cancel=SendCancellation(),
        )
    assert result == f"{SEARCH_ERROR_PREFIX} stopped by user."


def test_search_commons_network_stop():
    with patch(
        "plugin.chatbot.commons_search.sync_request",
        side_effect=NetworkError("stopped", code="STOPPED"),
    ):
        result = search_commons("site:commons.wikimedia.org PC Koubou")
    assert result == f"{SEARCH_ERROR_PREFIX} stopped by user."
