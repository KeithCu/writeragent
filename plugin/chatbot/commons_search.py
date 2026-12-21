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


def _fetch_commons_json(
    params: dict[str, str],
    *,
    cancel: SendCancellation | None,
    label: str,
) -> tuple[Any, str | None]:
    """GET the Commons API with the WriterAgent user agent, retrying a busy CirrusSearch.

    HTTP 429/503 are retried inside ``sync_request`` by the shared transport
    (bounded attempts with backoff that honors Retry-After). Returns
    ``(payload, None)`` on success or ``(None, error_text)``.
    """
    url = f"{_COMMONS_API}?{urllib.parse.urlencode(params)}"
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
                return None, _SEARCH_STOPPED
            log.warning("%s failed: %s", label, e)
            return None, _SEARCH_UNAVAILABLE
        except Exception as e:
            log.exception("%s failed", label)
            return None, f"{SEARCH_ERROR_PREFIX} {e}"

        if _commons_error_code(payload) != _BUSY_ERROR_CODE:
            break
        if attempt >= len(_BUSY_RETRY_DELAYS_SEC):
            log.warning("%s: CirrusSearch still busy after %s attempts", label, attempts)
            return None, _SEARCH_UNAVAILABLE
        delay = _BUSY_RETRY_DELAYS_SEC[attempt]
        log.warning(
            "%s: CirrusSearch busy; retry %s/%s in %.1fs",
            label,
            attempt + 1,
            len(_BUSY_RETRY_DELAYS_SEC),
            delay,
        )
        if not wait_abortable(delay, cancel):
            return None, _SEARCH_STOPPED

    if _commons_error_code(payload):
        info = ""
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            info = str(payload["error"].get("info") or payload["error"].get("code") or "")
        return None, f"{SEARCH_ERROR_PREFIX} {info or 'Commons search API error'}"
    return payload, None


def _search_limit(max_results: int) -> str:
    return str(max(1, min(int(max_results), 50)))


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

    payload, error = _fetch_commons_json(
        {
            "action": "query",
            "list": "search",
            "srnamespace": "6",
            "srsearch": rewritten,
            "srlimit": _search_limit(max_results),
            "format": "json",
            "utf8": "1",
        },
        cancel=cancel,
        label="commons search",
    )
    if error is not None:
        return error

    hits: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        query_block = payload.get("query")
        if isinstance(query_block, dict) and isinstance(query_block.get("search"), list):
            hits = [hit for hit in query_block["search"] if isinstance(hit, dict)]
    return format_commons_search_results(hits, max_results)


def _image_hits(payload: Any) -> list[dict[str, str]]:
    """Image files from a generator=search + prop=imageinfo response, in search rank order."""
    pages: Any = None
    if isinstance(payload, dict) and isinstance(payload.get("query"), dict):
        pages = payload["query"].get("pages")
    if isinstance(pages, dict):
        page_list = list(pages.values())
    elif isinstance(pages, list):
        page_list = pages
    else:
        page_list = []

    ranked: list[tuple[int, dict[str, str]]] = []
    for page in page_list:
        if not isinstance(page, dict):
            continue
        title = str(page.get("title") or "").strip()
        infos = page.get("imageinfo")
        if not title or not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "")
        # Drop the utm_* tracking query the API appends to imageinfo urls.
        url = str(info.get("url") or "").strip().split("?", 1)[0]
        if not url or (mime and not mime.startswith("image/")):
            continue
        index = page.get("index")
        ranked.append((int(index) if isinstance(index, int) else len(ranked), {"title": title, "url": url}))
    ranked.sort(key=lambda item: item[0])
    return [hit for _index, hit in ranked]


def format_commons_image_results(query: str, hits: list[dict[str, str]], max_results: int) -> str:
    if not hits:
        return "No images found! Try a less restrictive/shorter query."
    lines = [f"Image results for {query}:"]
    for n, hit in enumerate(hits[:max_results], start=1):
        lines.append(f"{n}. {hit['title']}")
        lines.append(f"   image: {hit['url']}")
        lines.append(f"   page: {commons_file_page_url(hit['title'])}")
    return "\n".join(lines)


def search_commons_images(
    query: str,
    *,
    max_results: int = 10,
    cancel: SendCancellation | None = None,
) -> str:
    """Search Commons images and return file titles plus direct upload.wikimedia.org URLs."""
    rewritten = rewrite_commons_search_query(query)
    if not rewritten:
        return "No images found! Try a less restrictive/shorter query."

    payload, error = _fetch_commons_json(
        {
            "action": "query",
            "generator": "search",
            "gsrnamespace": "6",
            "gsrsearch": rewritten,
            "gsrlimit": _search_limit(max_results),
            "prop": "imageinfo",
            "iiprop": "url|mime",
            "format": "json",
            "formatversion": "2",
            "utf8": "1",
        },
        cancel=cancel,
        label="commons image search",
    )
    if error is not None:
        return error
    return format_commons_image_results(rewritten, _image_hits(payload), max_results)
