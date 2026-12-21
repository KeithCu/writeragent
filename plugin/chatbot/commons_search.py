# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Wikimedia Commons file search for web_search queries aimed at Commons.

The research model still writes DuckDuckGo-style queries such as
``site:commons.wikimedia.org … jpg``. Commons CirrusSearch does not treat
``site:`` or a trailing filetype token as operators, so those queries
return no files. This module detects that intent, rewrites the query, and
calls the Commons MediaWiki search API.
"""

from __future__ import annotations

import html
import logging
import re
import urllib.parse
from typing import TYPE_CHECKING, Any

from plugin.framework.client.request_controls import wait_abortable
from plugin.framework.client.requests import sync_request
from plugin.framework.constants import USER_AGENT
from plugin.framework.errors import NetworkError

if TYPE_CHECKING:
    from plugin.framework.send_cancellation import SendCancellation

log = logging.getLogger(__name__)

# Same prefix DuckDuckGoSearchTool uses so deep-research preview skips errors.
SEARCH_ERROR_PREFIX = "Error fetching search results:"
_SEARCH_STOPPED = f"{SEARCH_ERROR_PREFIX} stopped by user."
_SEARCH_UNAVAILABLE = (
    f"{SEARCH_ERROR_PREFIX} Wikimedia Commons search is unavailable or busy right now. "
    "This is a network or rate-limit problem, not a problem with the query, so rewording the query will not help. "
    "Use visit_webpage on URLs you already have, or call final_answer with what you found and say that Commons search was unavailable."
)

_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_COMMONS_FILE_PAGE = "https://commons.wikimedia.org/wiki/"
_SEARCH_READ_TIMEOUT_SEC = 10
_SEARCH_CONNECT_TIMEOUT_SEC = 5
# CirrusSearch returns this JSON error (HTTP 200) when the cluster is overloaded.
_BUSY_ERROR_CODE = "cirrussearch-too-busy-error"
_BUSY_RETRY_DELAYS_SEC: tuple[float, ...] = (1.0, 2.0, 3.0)

_COMMONS_SITE_RE = re.compile(
    r"(?i)\bsite:(?:www\.)?commons\.wikimedia\.org(?:/\S*)?(?=\s|$)"
)
_FILETYPE_OP_RE = re.compile(r"(?i)(?:(?<=\s)|^)filetype:\S+")
# Trailing DDG image-search tokens such as ``jpg``; quoted phrases stay intact.
_TRAILING_FILETYPE_RE = re.compile(
    r"(?i)(?:(?<=\s)|^)(?:jpe?g|png|gif|svg|webp|tiff?|bmp|pdf|webm|ogv)\s*$"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def is_commons_search_query(query: str) -> bool:
    """True when the query is aimed at Wikimedia Commons via ``site:``."""
    return bool(_COMMONS_SITE_RE.search(str(query or "")))


def rewrite_commons_search_query(query: str) -> str:
    """Drop DuckDuckGo-only operators and keep terms, quotes, and OR."""
    text = _COMMONS_SITE_RE.sub(" ", str(query or ""))
    text = _FILETYPE_OP_RE.sub(" ", text)
    text = _TRAILING_FILETYPE_RE.sub(" ", text)
    return " ".join(text.split())


def commons_file_page_url(title: str) -> str:
    """Description-page URL for a Commons File: title."""
    return _COMMONS_FILE_PAGE + urllib.parse.quote(title.replace(" ", "_"), safe=":()")


def _plain_snippet(snippet: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", snippet or "")).strip()


def format_commons_search_results(hits: list[dict[str, Any]], max_results: int) -> str:
    """HTML result list in the same shape as DuckDuckGoSearchTool."""
    rows = []
    for hit in hits[:max_results]:
        title = str(hit.get("title") or "").strip()
        if not title:
            continue
        url = commons_file_page_url(title)
        snippet = _plain_snippet(str(hit.get("snippet") or ""))
        rows.append(f"<div><h3><a href='{url}'>{html.escape(title)}</a></h3><p>{html.escape(snippet)}</p></div>")
    if not rows:
        return "No results found! Try a less restrictive/shorter query."
    return "<h2>Search Results</h2>\n" + "\n".join(rows)


def _commons_error_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if not isinstance(error, dict):
        return ""
    return str(error.get("code") or "")


def search_commons(
    query: str,
    *,
    max_results: int = 10,
    cancel: SendCancellation | None = None,
) -> str:
    """Search Commons File: pages and return titles plus description URLs."""
    rewritten = rewrite_commons_search_query(query)
    if not rewritten:
        return "No results found! Try a less restrictive/shorter query."

    params = urllib.parse.urlencode(
        {
            "action": "query",
            "list": "search",
            "srnamespace": "6",
            "srsearch": rewritten,
            "srlimit": str(max(1, min(int(max_results), 50))),
            "format": "json",
            "utf8": "1",
        }
    )
    url = f"{_COMMONS_API}?{params}"
    headers = {"User-Agent": USER_AGENT}

    payload: Any = None
    attempts = len(_BUSY_RETRY_DELAYS_SEC) + 1
    for attempt in range(attempts):
        try:
            payload = sync_request(
                url,
                None,
                headers,
                parse_json=True,
                timeout=_SEARCH_READ_TIMEOUT_SEC,
                connect_timeout=_SEARCH_CONNECT_TIMEOUT_SEC,
                cancel=cancel,
            )
        except NetworkError as e:
            if e.code == "STOPPED":
                return _SEARCH_STOPPED
            log.warning("commons search failed: %s", e)
            return _SEARCH_UNAVAILABLE
        except Exception as e:
            log.exception("commons search failed")
            return f"{SEARCH_ERROR_PREFIX} {e}"

        if _commons_error_code(payload) != _BUSY_ERROR_CODE:
            break
        if attempt >= len(_BUSY_RETRY_DELAYS_SEC):
            log.warning("commons search: CirrusSearch still busy after %s attempts", attempts)
            return _SEARCH_UNAVAILABLE
        delay = _BUSY_RETRY_DELAYS_SEC[attempt]
        log.warning(
            "commons search: CirrusSearch busy; retry %s/%s in %.1fs",
            attempt + 1,
            len(_BUSY_RETRY_DELAYS_SEC),
            delay,
        )
        if not wait_abortable(delay, cancel):
            return _SEARCH_STOPPED

    if _commons_error_code(payload):
        info = ""
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            info = str(payload["error"].get("info") or payload["error"].get("code") or "")
        return f"{SEARCH_ERROR_PREFIX} {info or 'Commons search API error'}"

    hits: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        query_block = payload.get("query")
        if isinstance(query_block, dict) and isinstance(query_block.get("search"), list):
            hits = [hit for hit in query_block["search"] if isinstance(hit, dict)]
    return format_commons_search_results(hits, max_results)
