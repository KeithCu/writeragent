#!/usr/bin/env python
# coding=utf-8

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Any


from plugin.chatbot.commons_search import (
    is_commons_search_query,
    rewrite_commons_search_query,
    search_commons,
    search_commons_images,
)
from plugin.framework.client.request_controls import wait_abortable
from plugin.framework.client.requests import sync_request
from plugin.framework.constants import BROWSER_USER_AGENT, USER_AGENT
from plugin.framework.errors import NetworkError
from plugin.framework.send_cancellation import SendCancellation, acquire_unless_cancelled
from plugin.framework.url_utils import get_url_hostname, is_pdf_url
try:
    from plugin.chatbot.history_db import HAS_SQLITE, sqlite3
except Exception:
    HAS_SQLITE = False
    sqlite3 = None  # type: ignore[assignment]

from .local_python_executor import (
    BASE_BUILTIN_MODULES,
    BASE_PYTHON_TOOLS,
    MAX_EXECUTION_TIME_SECONDS,
    evaluate_python_code,
)
from .tools import Tool

log = logging.getLogger(__name__)

USE_MARKDOWN = False

# ---------------------------------------------------------------------------
# Disk cache for web_search and visit_webpage (SQLite, shared between processes)
# ---------------------------------------------------------------------------

_WEB_CACHE_LOCK = threading.Lock()
_WEB_CACHE_MAX_RETRIES = 5

# VisitWebpageTool: sample size for garbage detection (binary/unreadable content)
_GARBAGE_CHECK_BYTES = 4096

# Minimum decoded length and garbage ratio threshold to treat content as binary
_GARBAGE_MIN_CHARS = 100
_GARBAGE_RATIO_THRESHOLD = 0.5


def _get_user_agent_for_url(url: str | None = None) -> str:
    """Return the appropriate User-Agent for a given URL.

    - DuckDuckGo, Wikipedia, and Wikimedia: WriterAgent UA (truthful identification).
    - Everything else: browser-style UA (assume random sites are paranoid).
    """
    if not url:
        return BROWSER_USER_AGENT
    try:
        host = get_url_hostname(url).lower()
    except Exception:
        return USER_AGENT

    if "duckduckgo.com" in host or "wikipedia.org" in host or "wikimedia.org" in host:
        return USER_AGENT
    return BROWSER_USER_AGENT


def _is_garbage_text(s: str) -> bool:
    """True if the decoded string looks like binary/garbage (e.g. PDF decoded as UTF-8)."""
    if len(s) < _GARBAGE_MIN_CHARS:
        return False
    garbage_count = sum(
        1 for c in s
        if c == "\ufffd" or (not c.isspace() and not c.isprintable())
    )
    return (garbage_count / len(s)) > _GARBAGE_RATIO_THRESHOLD


def _web_cache_ensure_schema(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS web_cache "
        "(kind TEXT, key TEXT, value TEXT, size INTEGER, created_at REAL, PRIMARY KEY (kind, key))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_cache_created_at ON web_cache(created_at)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS web_cache_embeddings "
        "(kind TEXT, key TEXT, embedding_model TEXT, embedding_text TEXT, text_hash TEXT, dim INTEGER, vector_json TEXT, created_at REAL, "
        "PRIMARY KEY (kind, key, embedding_model))"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(web_cache_embeddings)").fetchall()}
    if "embedding_text" not in columns:
        conn.execute("ALTER TABLE web_cache_embeddings ADD COLUMN embedding_text TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_cache_embeddings_kind_model ON web_cache_embeddings(kind, embedding_model)")


def _web_cache_with_connection(db_path: str, fn):
    """Run fn(conn) with a locked connection; retry on database locked/busy."""
    if not HAS_SQLITE:
        return None
    for attempt in range(_WEB_CACHE_MAX_RETRIES):
        with _WEB_CACHE_LOCK:
            try:
                conn = sqlite3.connect(db_path, timeout=10.0)
                try:
                    _web_cache_ensure_schema(conn)
                    return fn(conn)
                finally:
                    conn.close()
            except sqlite3.OperationalError as e:
                if attempt < _WEB_CACHE_MAX_RETRIES - 1 and ("locked" in str(e).lower() or "busy" in str(e).lower()):
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise


def _web_cache_get(db_path: str, kind: str, key: str, max_age_days: int, *, touch: bool = True) -> str | None:
    """Return cached value for (kind, key), or None. On hit, touch row unless touch=False. No-op when SQLite unavailable."""
    if not HAS_SQLITE or not db_path or not key:
        return None

    def do_get(conn):
        row = conn.execute("SELECT value, created_at FROM web_cache WHERE kind = ? AND key = ?", (kind, key)).fetchone()
        if row is None:
            return None

        value, created_at = row
        max_age_seconds = max_age_days * 86400
        now = time.time()

        if now - created_at > max_age_seconds:
            conn.execute("DELETE FROM web_cache_embeddings WHERE kind = ? AND key = ?", (kind, key))
            conn.execute("DELETE FROM web_cache WHERE kind = ? AND key = ?", (kind, key))
            conn.commit()
            return None

        if touch:
            conn.execute(
                "UPDATE web_cache SET created_at = ? WHERE kind = ? AND key = ?",
                (now, kind, key),
            )
            conn.commit()
        return value

    return _web_cache_with_connection(db_path, do_get)


def _web_cache_list_keys(db_path: str, kind: str, max_age_days: int) -> list[str]:
    """Return sorted cache keys for kind that are still within max_age_days. No-op when SQLite unavailable."""
    if not HAS_SQLITE or not db_path or not kind:
        return []

    def do_list(conn):
        max_age_seconds = max_age_days * 86400
        now = time.time()
        rows = conn.execute("SELECT key, created_at FROM web_cache WHERE kind = ?", (kind,)).fetchall()
        keys = []
        for key, created_at in rows:
            if now - created_at <= max_age_seconds:
                keys.append(key)
        return sorted(keys)

    result = _web_cache_with_connection(db_path, do_list)
    return result if isinstance(result, list) else []


def _web_cache_set(db_path: str, kind: str, key: str, value: str, max_size_bytes: int) -> None:
    """Store (kind, key) -> value; evict oldest entries until total size <= max_size_bytes. No-op when SQLite unavailable."""
    if not HAS_SQLITE or not db_path or not key or max_size_bytes <= 0:
        return
    size = len(value.encode("utf-8"))

    def do_set(conn):
        now = time.time()
        conn.execute(
            "INSERT OR REPLACE INTO web_cache (kind, key, value, size, created_at) VALUES (?, ?, ?, ?, ?)",
            (kind, key, value, size, now),
        )
        total = conn.execute("SELECT COALESCE(SUM(size), 0) FROM web_cache").fetchone()[0]
        if total > max_size_bytes:
            to_delete = []
            for r_kind, r_key, r_size in conn.execute("SELECT kind, key, size FROM web_cache ORDER BY created_at ASC"):
                to_delete.append((r_kind, r_key))
                total -= r_size
                if total <= max_size_bytes:
                    break
            if to_delete:
                conn.executemany("DELETE FROM web_cache WHERE kind = ? AND key = ?", to_delete)
                conn.executemany("DELETE FROM web_cache_embeddings WHERE kind = ? AND key = ?", to_delete)
        conn.commit()

    _web_cache_with_connection(db_path, do_set)


@dataclass
class PreTool:
    name: str
    inputs: dict[str, str]
    output_type: type
    task: str
    description: str
    repo_id: str


'''WriterAgent: unused HuggingFace Hub API (not called).
class PythonInterpreterTool(Tool):
    name = "python_interpreter"
    description = "This is a tool that evaluates python code. It can be used to perform calculations."
    inputs = {
        "code": {
            "type": "string",
            "description": "The python code to run in interpreter",
        }
    }
    output_type = "string"

    def __init__(self, *args, authorized_imports=None, timeout_seconds=MAX_EXECUTION_TIME_SECONDS, **kwargs):
        if authorized_imports is None:
            self.authorized_imports = list(set(BASE_BUILTIN_MODULES))
        else:
            self.authorized_imports = list(set(BASE_BUILTIN_MODULES) | set(authorized_imports))
        self.inputs = {
            "code": {
                "type": "string",
                "description": (
                    "The code snippet to evaluate. All variables used in this snippet must be defined in this same snippet, "
                    f"else you will get an error. This code can only import the following python libraries: {self.authorized_imports}."
                ),
            }
        }
        self.base_python_tools = BASE_PYTHON_TOOLS
        self.python_evaluator = evaluate_python_code
        self.timeout_seconds = timeout_seconds
        super().__init__(*args, **kwargs)

    def forward(self, code: str) -> str:
        state = {}
        output = str(
            self.python_evaluator(
                code,
                state=state,
                static_tools=self.base_python_tools,
                authorized_imports=self.authorized_imports,
                timeout_seconds=self.timeout_seconds,
            )[0]  # The second element is boolean is_final_answer
        )
        return f"Stdout:\n{str(state['_print_outputs'])}\nOutput: {output}"


'''

class FinalAnswerTool(Tool):
    name = "final_answer"
    description = "Provides a final answer to the given problem."
    is_final_answer_tool = True
    inputs = {"answer": {"type": "any", "description": "The final answer to the problem"}}
    output_type = "any"

    def forward(self, answer: Any) -> Any:
        return answer


'''WriterAgent: unused HuggingFace Hub API (not called).
class UserInputTool(Tool):
    name = "user_input"
    description = "Asks for user's input on a specific question"
    inputs = {"question": {"type": "string", "description": "The question to ask the user"}}
    output_type = "string"

    def forward(self, question):
        user_input = input(f"{question} => Type your answer here:")
        return user_input

'''

_RECENCY_TO_DF = {"day": "d", "week": "w", "month": "m", "year": "y"}
_SEARCH_URL = "https://lite.duckduckgo.com/lite/"
_SEARCH_READ_TIMEOUT_SEC = 10
# DDG handshakes succeed in ~0.07 s; a stalled one gets 5 s per attempt instead of waiting the full LLM connect timeout.
_SEARCH_CONNECT_TIMEOUT_SEC = 5
SEARCH_ERROR_PREFIX = "Error fetching search results:"
VISIT_ERROR_PREFIX = "Error fetching the webpage:"
# Fixed message tells the model that rewording the query will not fix a network or rate-limit failure.
_SEARCH_UNAVAILABLE = (
    f"{SEARCH_ERROR_PREFIX} the search service is unavailable or is refusing automated queries right now. "
    "This is a network or rate-limit problem, not a problem with the query, so rewording the query will not help. "
    "Use visit_webpage on URLs you already have, or call final_answer with what you found and say that web search was unavailable."
)
_SEARCH_STOPPED = f"{SEARCH_ERROR_PREFIX} stopped by user."

# DDG Lite answers a bot challenge (HTTP 202 captcha page, occasionally 403)
# to a few percent of requests from one IP; retrying on a fresh connection a
# few seconds later usually succeeds (the IP stays hot for a few seconds after
# a challenge), while parallel bursts (7 q/s) raise challenges to 30 percent.
# Every query in the process goes through one gate that keeps searches serial
# and at least _SEARCH_MIN_GAP_SEC apart, and challenge retries wait inside
# that gate so other workers do not fire into the same window.
_SEARCH_MIN_GAP_SEC: float = 1.5
_SEARCH_CHALLENGE_STATUSES: frozenset[int] = frozenset({202, 403})
_SEARCH_OK_STATUSES: frozenset[int] = frozenset({200}) | _SEARCH_CHALLENGE_STATUSES
_SEARCH_CHALLENGE_DELAYS_SEC: tuple[float, ...] = (3.0, 3.0, 6.0)
# After any challenged attempt, delay the next query so the IP cools down before another worker fires.
_SEARCH_CHALLENGE_COOLDOWN_SEC: float = 3.0
_RECENCY_MAX_AGE_DAYS: dict[str, int] = {"day": 1, "week": 7}
_SEARCH_GATE = threading.Lock()
_search_next_allowed: float = 0.0
_search_connection_challenged: bool = False


def _challenge_delay_sec(retry_index: int) -> float:
    """Return challenge retry wait with ±20% jitter."""
    return _SEARCH_CHALLENGE_DELAYS_SEC[retry_index] * random.uniform(0.8, 1.2)


def _norm_recency(value):
    """Normalize recency to a cache-key token. Unknown or unset values are 'any'."""
    token = str(value or "any").strip().lower()
    if token in _RECENCY_TO_DF or token == "any":
        return token
    return "any"


def _search_cache_key(query, recency):
    """Search cache key includes recency and is case- and trailing-punctuation-insensitive.

    Model rewrites of one query share an entry; quotes and punctuation
    operators such as - and site: are kept because DDG treats them as syntax.
    """
    text = " ".join(str(query).split()).lower().rstrip("?.! ")
    return f"{_norm_recency(recency)}|{text}"


class DuckDuckGoSearchTool(Tool):
    name = "web_search"
    description = (
        "Performs a duckduckgo web search based on your query (think a Google search) then returns the top search results. "
        "Use the optional recency parameter for fast-changing topics (news, prices, model releases) so results are not stale."
    )
    inputs = {
        "query": {"type": "string", "description": "The search query to perform."},
        "recency": {
            "type": "string",
            "enum": ["any", "day", "week", "month", "year"],
            "description": "Restrict results to this period: day, week, month, year, or any (no restriction).",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        cache_max_age_days: int,
        max_results: int = 10,
        cache_path: str | None = None,
        cache_max_mb: int = 50,
        cancel: SendCancellation | None = None,
        **kwargs,
    ):
        super().__init__()
        self.max_results = max_results
        self._cache_path = cache_path
        self._cache_max_mb = max(cache_max_mb, 0)
        self._cache_max_age_days = max(cache_max_age_days, 1)
        self._cancel = cancel

    def _fetch_results_html(self, data: bytes, headers: dict[str, str]) -> str:
        """Fetch DDG Lite HTML through the process-wide search gate, retrying bot challenges."""
        global _search_next_allowed, _search_connection_challenged
        if not acquire_unless_cancelled(_SEARCH_GATE, self._cancel):
            return _SEARCH_STOPPED
        challenged = False
        try:
            if not wait_abortable(_search_next_allowed - time.monotonic(), self._cancel):
                return _SEARCH_STOPPED
            retries = len(_SEARCH_CHALLENGE_DELAYS_SEC)
            for retry_index in range(retries + 1):
                _search_next_allowed = time.monotonic() + _SEARCH_MIN_GAP_SEC
                try:
                    # Connection errors, 429/503, and Stop are handled by the shared transport;
                    # challenge statuses (202/403) come back as HttpResult and are retried here.
                    # Shared transport connects directly; system proxies are not used, same as LLM traffic.
                    # A challenged keep-alive connection stays challenged for ~55 s whatever the
                    # query, so the next request opens a fresh connection; retries also use a plain Lite GET.
                    retry = retry_index > 0
                    url = _SEARCH_URL + "?" + data.decode("ascii") if retry else _SEARCH_URL
                    result = sync_request(
                        url,
                        None if retry else data,
                        {"User-Agent": headers["User-Agent"]} if retry else headers,
                        parse_json=False,
                        timeout=_SEARCH_READ_TIMEOUT_SEC,
                        connect_timeout=_SEARCH_CONNECT_TIMEOUT_SEC,
                        cancel=self._cancel,
                        include_meta=True,
                        ok_statuses=_SEARCH_OK_STATUSES,
                        fresh_connection=_search_connection_challenged,
                    )
                    if result.status == 200:
                        _search_connection_challenged = False
                        return result.body.decode("utf-8")
                except NetworkError as e:
                    if e.code == "STOPPED":
                        return _SEARCH_STOPPED
                    log.warning("web_search failed: %s", e)
                    return _SEARCH_UNAVAILABLE
                except Exception as e:
                    return f"{SEARCH_ERROR_PREFIX} {e}"
                challenged = True
                _search_connection_challenged = True
                if retry_index == retries:
                    break
                delay = _challenge_delay_sec(retry_index)
                log.warning(
                    "web_search: DuckDuckGo bot challenge (HTTP %s); retry %s/%s in %.1fs",
                    result.status,
                    retry_index + 1,
                    retries,
                    delay,
                )
                if not wait_abortable(delay, self._cancel):
                    return _SEARCH_STOPPED
            log.warning(
                "web_search: DuckDuckGo bot challenge (HTTP %s) on %s attempts; giving up",
                result.status,
                retries + 1,
            )
            return _SEARCH_UNAVAILABLE
        finally:
            if challenged:
                _search_next_allowed = max(
                    _search_next_allowed,
                    time.monotonic() + _SEARCH_CHALLENGE_COOLDOWN_SEC,
                )
            _SEARCH_GATE.release()

    def forward(self, query: str, recency: str | None = None) -> str:
        if is_commons_search_query(query):
            return self._forward_commons(query)

        recency_token = _norm_recency(recency)
        cache_key = _search_cache_key(query, recency_token)
        max_age_days = min(
            self._cache_max_age_days,
            _RECENCY_MAX_AGE_DAYS.get(recency_token, self._cache_max_age_days),
        )
        if self._cache_path and self._cache_max_mb > 0 and cache_key:
            # Recency-capped entries (day/week) are freshness limits, not LRU; touching
            # created_at on a hit would let repeat queries keep stale results forever.
            cached = _web_cache_get(
                self._cache_path,
                "search",
                cache_key,
                max_age_days=max_age_days,
                touch=recency_token not in _RECENCY_MAX_AGE_DAYS,
            )
            if cached is not None:
                log.debug("web_cache: search hit: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))
                return cached
            log.debug("web_cache: search miss: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))

        import urllib.parse
        from html.parser import HTMLParser

        params = {"q": query}
        df = _RECENCY_TO_DF.get(recency_token)
        if df:
            params["df"] = df
        data = urllib.parse.urlencode(params).encode("utf-8")
        # http.client does not add Content-Type automatically; without it DDG Lite answers 200 with an empty page.
        headers = {
            "User-Agent": _get_user_agent_for_url(_SEARCH_URL),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        html = self._fetch_results_html(data, headers)
        if html.startswith(SEARCH_ERROR_PREFIX):
            return html

        class SimpleResultParser(HTMLParser):
            """Parses DDG Lite result rows.

            Current layout splits one result across multiple <tr> rows: a title row,
            a snippet row, then a URL/timestamp row. So we accumulate fields across
            rows and emit a result only when title + description + link are all
            present (sponsored <tr class="result-sponsored"> rows are skipped).
            """

            def __init__(self):
                super().__init__()
                self.results = []
                self.current = {}
                self.capture_title = False
                self.capture_description = False
                self.capture_link = False
                self.skip_row = False

            def _flush_current(self):
                if {"title", "description", "link"} <= set(self.current):
                    self.current["description"] = "".join(self.current["description"])
                    self.results.append(self.current)
                self.current = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "tr" and attrs.get("class") == "result-sponsored":
                    self.skip_row = True
                    self.capture_title = self.capture_description = self.capture_link = False
                    self.current = {}
                    return
                if self.skip_row:
                    return
                if tag == "a" and attrs.get("class") == "result-link":
                    if self.current:
                        self._flush_current()
                    self.capture_title = True
                elif tag == "td" and attrs.get("class") == "result-snippet":
                    self.capture_description = True
                elif tag == "span" and attrs.get("class") == "link-text":
                    self.capture_link = True

            def handle_endtag(self, tag):
                if tag == "tr":
                    self.skip_row = False
                elif self.skip_row:
                    return
                elif tag == "a" and self.capture_title:
                    self.capture_title = False
                elif tag == "td" and self.capture_description:
                    self.capture_description = False
                elif tag == "span" and self.capture_link:
                    self.capture_link = False

            def handle_data(self, data):
                if self.capture_title:
                    self.current["title"] = data.strip()
                elif self.capture_description:
                    self.current.setdefault("description", [])
                    self.current["description"].append(data.strip())
                elif self.capture_link:
                    self.current["link"] = "https://" + data.strip()

            def close(self):
                super().close()
                if self.current:
                    self._flush_current()

        parser = SimpleResultParser()
        parser.feed(html)
        parser.close()
        results = parser.results[:self.max_results]

        if len(results) == 0:
            # Do not cache empty search parses—challenge pages would poison the cache for days.
            result = "No results found! Try a less restrictive/shorter query."
        else:
            if USE_MARKDOWN:
                postprocessed_results = [f"[{r['title']}]({r['link']})\n{r['description']}" for r in results]
                result = "## Search Results\n\n" + "\n\n".join(postprocessed_results)
            else:
                postprocessed_results = [f"<div><h3><a href='{r['link']}'>{r['title']}</a></h3><p>{r['description']}</p></div>" for r in results]
                result = "<h2>Search Results</h2>\n" + "\n".join(postprocessed_results)

            if self._cache_path and self._cache_max_mb > 0 and cache_key:
                _web_cache_set(
                    self._cache_path,
                    "search",
                    cache_key,
                    result,
                    self._cache_max_mb * 1024 * 1024,
                )
        return result

    def _forward_commons(self, query: str) -> str:
        """Search Wikimedia Commons directly; recency does not apply."""
        rewritten = rewrite_commons_search_query(query)
        cache_key = "commons|" + " ".join(rewritten.split()).lower()
        if self._cache_path and self._cache_max_mb > 0 and cache_key:
            cached = _web_cache_get(
                self._cache_path,
                "search",
                cache_key,
                max_age_days=self._cache_max_age_days,
            )
            if cached is not None:
                log.debug("web_cache: commons hit: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))
                return cached
            log.debug("web_cache: commons miss: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))

        result = search_commons(query, max_results=self.max_results, cancel=self._cancel)
        if (
            self._cache_path
            and self._cache_max_mb > 0
            and cache_key
            and not result.startswith(SEARCH_ERROR_PREFIX)
            and not result.startswith("No results found")
        ):
            _web_cache_set(
                self._cache_path,
                "search",
                cache_key,
                result,
                self._cache_max_mb * 1024 * 1024,
            )
        return result


def images_search_phrases(query: str | list[str] | tuple[str, ...]) -> list[tuple[str, str]]:
    """Distinct searchable phrases as (cache key, rewritten phrase), in input order.

    Phrases that rewrite to nothing (blank, or only operators such as
    ``filetype:jpg``) are dropped, and phrases that rewrite to the same Commons
    query are kept once.
    """
    phrases = query if isinstance(query, (list, tuple)) else [query]
    unique: list[tuple[str, str]] = []
    seen: set[str] = set()
    for phrase in phrases:
        rewritten = rewrite_commons_search_query(" ".join(str(phrase or "").split()))
        key = " ".join(rewritten.split()).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append((key, rewritten))
    return unique


# One call searches at most this many distinct phrases, so one step cannot start an unbounded batch of Commons requests.
IMAGES_SEARCH_MAX_PHRASES = 5


class ImagesSearchTool(Tool):
    name = "images_search"
    description = (
        "Searches Wikimedia Commons for images matching a plain search phrase and returns file titles "
        "with direct image URLs (upload.wikimedia.org). Use this to find images; do not call the Commons API through visit_webpage."
    )
    inputs = {
        "query": {
            "type": ["string", "array"],
            "items": {"type": "string"},
            "description": "A plain search phrase, or a list of up to 5 phrases to search in one call.",
        },
    }
    output_type = "string"
    # query may be a string or a list of strings.
    skip_forward_signature_validation: bool = True

    def __init__(
        self,
        cache_max_age_days: int = 30,
        max_results: int = 10,
        cache_path: str | None = None,
        cache_max_mb: int = 50,
        cancel: SendCancellation | None = None,
        **kwargs,
    ):
        super().__init__()
        self.max_results = max_results
        self._cache_path = cache_path
        self._cache_max_mb = max(cache_max_mb, 0)
        self._cache_max_age_days = max(cache_max_age_days, 1)
        self._cancel = cancel
        # Results of this run, keyed by normalized phrase, so a repeated phrase is not fetched again.
        self._results: dict[str, str] = {}

    def _cache_enabled(self) -> bool:
        return bool(self._cache_path) and self._cache_max_mb > 0

    def _search_one(self, key: str, rewritten: str) -> str:
        result = self._results.get(key)
        if result is not None:
            return result

        # Same web cache database, size limit and age limit as web_search; kind keeps image results apart.
        cache_key = "images|" + key
        if self._cache_enabled() and self._cache_path:
            cached = _web_cache_get(self._cache_path, "images", cache_key, max_age_days=self._cache_max_age_days)
            if cached is not None:
                log.debug("web_cache: images hit: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))
                self._results[key] = cached
                return cached
            log.debug("web_cache: images miss: %s" % (cache_key[:60] + "..." if len(cache_key) > 60 else cache_key))

        result = search_commons_images(rewritten, max_results=self.max_results, cancel=self._cancel)
        # Keep errors too, so repeating a phrase after a rate limit does not hit Commons again in this run.
        if result != _SEARCH_STOPPED:
            self._results[key] = result
        # Errors (such as HTTP 429) and empty results are not written to the disk cache.
        if (
            self._cache_enabled()
            and self._cache_path
            and not result.startswith(SEARCH_ERROR_PREFIX)
            and not result.startswith("No images found")
        ):
            _web_cache_set(
                self._cache_path,
                "images",
                cache_key,
                result,
                self._cache_max_mb * 1024 * 1024,
            )
        return result

    def forward(self, query: str | list[str]) -> str:
        phrases = images_search_phrases(query)
        if not phrases:
            return "images_search needs a search phrase."
        skipped = len(phrases) - IMAGES_SEARCH_MAX_PHRASES
        phrases = phrases[:IMAGES_SEARCH_MAX_PHRASES]

        blocks = [self._search_one(key, rewritten) for key, rewritten in phrases]
        if skipped > 0:
            blocks.append(
                f"[{skipped} more phrase(s) skipped: images_search searches at most {IMAGES_SEARCH_MAX_PHRASES} phrases per call.]"
            )
        return "\n\n".join(blocks)


class VisitWebpageTool(Tool):
    name = "visit_webpage"
    description = "Visits a webpage at the given url and reads its content as a markdown string. Use this to browse webpages."
    inputs = {"url": {"type": "string", "description": "The url of the webpage to visit."}}
    output_type = "string"

    def __init__(self, cache_max_age_days: int, max_output_length: int = 40000, cache_path: str | None = None, cache_max_mb: int = 50, **kwargs):
        super().__init__()
        self.max_output_length = max_output_length
        self._cache_path = cache_path
        self._cache_max_mb = max(cache_max_mb, 0)
        self._cache_max_age_days = max(cache_max_age_days, 1)

    def _truncate_content(self, content: str, max_length: int) -> str:
        if len(content) <= max_length:
            return content
        return content[:max_length] + f"\n..._This content has been truncated to stay below {max_length} characters_...\n"

    def _return_error(self, key: str, message: str) -> str:
        """Return a fetch error without caching it.

        Transient fetch errors are not cached; successful fetches still write through ``forward``.
        """
        return message

    def forward(self, url: str) -> str:
        key = str(url).strip()

        lower_url = key.lower()
        if not (lower_url.startswith("http://") or lower_url.startswith("https://")):
            return self._return_error(
                key,
                f"{VISIT_ERROR_PREFIX} URL must use http or https scheme.",
            )

        # Cache lookup
        if self._cache_path and self._cache_max_mb > 0 and key:
            cached = _web_cache_get(self._cache_path, "page", key, max_age_days=self._cache_max_age_days)
            if cached is not None:
                log.debug("web_cache: page hit: %s" % (key[:60] + "..." if len(key) > 60 else key))
                return cached
            log.debug("web_cache: page miss: %s" % (key[:60] + "..." if len(key) > 60 else key))

        # Fail fast: URL path ends with .pdf
        if is_pdf_url(url):
            return self._return_error(
                key,
                f"{VISIT_ERROR_PREFIX} URL points to a PDF; text content cannot be extracted.",
            )

        import urllib.request
        from html.parser import HTMLParser
        import re

        try:
            req = urllib.request.Request(url, headers={"User-Agent": _get_user_agent_for_url(url)})
            with urllib.request.urlopen(req, timeout=20) as response:
                # Content-Type: reject application/pdf without reading body
                content_type_header = (response.headers.get("Content-Type") or "").lower()
                if "application/pdf" in content_type_header:
                    return self._return_error(
                        key,
                        f"{VISIT_ERROR_PREFIX} Response is a PDF; text content cannot be extracted.",
                    )

                # Magic bytes: reject PDF by signature
                first_bytes = response.read(8)
                if first_bytes.startswith(b"%PDF-"):
                    return self._return_error(
                        key,
                        f"{VISIT_ERROR_PREFIX} Response is a PDF; text content cannot be extracted.",
                    )

                # Sample first 4096 bytes for garbage detection
                sample = response.read(_GARBAGE_CHECK_BYTES)
                prefix_bytes = first_bytes + sample
                charset = response.headers.get_content_charset() or "utf-8"
                sample_str = prefix_bytes.decode(charset, errors="ignore")
                if _is_garbage_text(sample_str):
                    return self._return_error(
                        key,
                        f"{VISIT_ERROR_PREFIX} Content appears to be binary or unreadable.",
                    )

                # Read remainder and decode full body
                rest = response.read()
                raw_body = prefix_bytes + rest
                html = raw_body.decode(charset, errors="ignore")

            class TextExtractor(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.text = []
                    self.hide = False
                    self.hide_tags = {"script", "style", "noscript", "meta", "head"}

                def handle_starttag(self, tag, attrs):
                    if tag in self.hide_tags:
                        self.hide = True

                def handle_endtag(self, tag):
                    if tag in self.hide_tags:
                        self.hide = False

                def handle_data(self, data):
                    if not self.hide:
                        d = data.strip()
                        if d:
                            self.text.append(d)

            extractor = TextExtractor()
            extractor.feed(html)
            text_content = "\n".join(extractor.text)
            text_content = re.sub(r"\n{3,}", "\n\n", text_content)
            result = self._truncate_content(text_content, self.max_output_length)
            if self._cache_path and self._cache_max_mb > 0 and key:
                _web_cache_set(
                    self._cache_path,
                    "page",
                    key,
                    result,
                    self._cache_max_mb * 1024 * 1024,
                )
            return result

        except Exception as e:
            return self._return_error(key, f"{VISIT_ERROR_PREFIX} {str(e)}")


TOOL_MAPPING = {
    tool_class.name: tool_class
    for tool_class in [
        DuckDuckGoSearchTool,
        ImagesSearchTool,
        VisitWebpageTool,
    ]
}

__all__ = [
    "FinalAnswerTool",
    "DuckDuckGoSearchTool",
    "ImagesSearchTool",
    "VisitWebpageTool",
]
