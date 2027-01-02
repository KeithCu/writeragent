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
"""Web research tool using smolagents sub-agent."""

# Postponed annotations: TYPE_CHECKING names (such as ChatMessage) do not
# raise at class-body time and abort ChatbotModule.initialize.
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol, final

from plugin.framework.errors import ToolExecutionError, best_effort, format_error_payload, user_stopped_payload
from plugin.framework.logging import format_tool_args_for_thinking
from plugin.framework.send_cancellation import SendCancellation, unpack_approval
from plugin.framework.i18n import _
from plugin.framework.tool import ToolBase

if TYPE_CHECKING:
    from collections.abc import Generator
    from plugin.contrib.smolagents.memory import ToolCall
    from plugin.contrib.smolagents.models import ChatMessage
    from plugin.framework.tool import ToolContext
from plugin.framework.client.auth import resolve_auth_for_config
from plugin.framework.client.model_fetcher import resolve_context_window
from plugin.framework.client.shim_helpers import STEP_BUDGET_PREFIX, TRUNCATED_FINISH_REASONS
from plugin.framework.constants import BIDI_BROWSER_TYPE, CDP_BROWSER_TYPES
from plugin.framework.url_utils import get_url_domain, is_http_url
from plugin.contrib.cdp import browser_cdp_tool
from plugin.contrib.smolagents.agents import ToolCallingAgent
from plugin.contrib.smolagents.memory import ActionStep
from plugin.contrib.smolagents.tools import Tool
from plugin.chatbot import web_research_firefox
from plugin.chatbot.tool_loop_state import as_dict, format_running_tool_line
from plugin.chatbot.web_pages import (
    BROWSER_VISIT_ERROR_PREFIX,
    FALLBACK_CONTEXT_TOKENS,
    PAGE_TEXT_MAX_CHARS,
    RECOMMENDED_CONTEXT_TOKENS,
    FindInPageTool,
    PageStore,
    PagedVisitTool,
    ReadPageTool,
    page_budget_chars,
)
from plugin.chatbot.web_research_cache import (
    RESEARCH_CACHE_KIND,
    ordered_unique_query_words,
    format_research_cache_key,
    enqueue_research_cache_embedding_backfill,
    enqueue_research_cache_embedding_for_row,
    resolve_research_locale,
    lookup_research_cache,
)
from plugin.chatbot.web_research_chat import web_search_engine_step_chat_text, clip_sub_agent_history

log = logging.getLogger(__name__)

# Web-research sub-agent only (main chat delegate + web-research checkbox). Facts in plain text;
# main agent applies HTML, memory colors, and apply_content when the user wanted a doc edit.
WEB_RESEARCH_PLAIN_TEXT_FORMAT = """Research output: plain text only in final_answer.
- Use clear section headings (plain lines) and bullet lists (- item).
- Include facts, names, dates, ratings, and sources where relevant.
- No HTML tags, no Markdown (# or **), no JSON."""


@dataclass
class WebAgentRunParams:
    """Shared setup for one shallow ReAct web-research sub-agent run."""

    smol_model: Any
    max_steps: int
    cache_path: str | None
    cache_max_mb: int
    cache_max_age_days: int
    browser: BrowserPageDriver | None
    status_callback: Callable[[str], None] | None
    append_thinking_callback: Callable[[str], None] | None
    approval_callback: Any
    chat_append_callback: Callable[[str], None] | None
    outer_query: str
    # Pool workers do not see the send thread's cancellation thread-local.
    # LlmClient only auto-registers get_current_send_cancellation() on the
    # constructing thread, so each worker must be handed this scope explicitly.
    cancel: SendCancellation | None = None
    # Text of every page this run fetched. dataclasses.replace keeps the same store, so deep-research workers share one store.
    pages: PageStore = field(default_factory=PageStore)


class WebResearchToolCallingAgent(ToolCallingAgent):
    """Subclass of ToolCallingAgent that injects the step budget into the prompt on each step."""

    def execute_tool_call(self, tool_name: str, arguments: dict[str, str] | str) -> Any:
        # When PARALLEL_WEB_FETCH is False, visit_webpage advertises `url` only,
        # but cached or legacy calls may still pass `urls`; route them without failing schema validation.
        if (
            tool_name == "visit_webpage"
            and isinstance(arguments, dict)
            and "urls" in arguments
            and set(arguments).issubset({"url", "urls"})
        ):
            visit_tool = self.tools.get("visit_webpage")
            if visit_tool is not None and "urls" not in visit_tool.inputs:
                from plugin.chatbot.smol_agent import call_tool_unvalidated

                return call_tool_unvalidated(self, visit_tool, tool_name, arguments)
        return super().execute_tool_call(tool_name, arguments)

    def augment_messages_for_step(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        from plugin.contrib.smolagents.models import ChatMessage, MessageRole

        # Re-calculate remaining steps
        current_step = self.step_number
        max_steps = self.max_steps
        remaining = max_steps - current_step + 1
        used = current_step - 1

        budget_msg = f"{STEP_BUDGET_PREFIX} {used} step(s) used, {remaining} step(s) remaining (maximum {max_steps}). You are on step {current_step} of {max_steps}."
        if remaining <= 2:
            budget_msg += " You are almost out of steps! You MUST call final_answer in your next turn with your best summary."

        if messages and messages[-1].role in (MessageRole.USER, MessageRole.TOOL_RESPONSE):
            # Append to last user-equivalent message to avoid consecutive USER roles after conversion
            # and keep the per-request budget line after the cache breakpoint.
            last_msg = messages[-1]
            # Content must be a list of parts: get_clean_message_list (plugin/contrib/smolagents/models.py) asserts that when it merges two same-role messages.
            if isinstance(last_msg.content, str):
                last_msg.content = [{"type": "text", "text": last_msg.content}]
            elif last_msg.content is None:
                last_msg.content = []

            # Many chat templates join text parts with no separator; the blank line keeps the previous text off the step budget header.
            last_msg.content.append({"type": "text", "text": f"\n\n{budget_msg}"})
        else:
            # Use list-of-dicts format to satisfy smolagents' merge-assertion
            messages.append(ChatMessage(role=MessageRole.USER, content=[{"type": "text", "text": budget_msg}]))
        return messages


def _cache_key_inputs(query: str, snowball_lang: str = "english") -> tuple[str, str]:
    """Normalize query terms and return (sorted_unique_key, embedding_text_preserving_order)."""
    words = ordered_unique_query_words(query, snowball_lang=snowball_lang)
    return " ".join(sorted(words)), " ".join(words)


def _research_cache_result_fields(
    event: str,
    cache_key: str,
    *,
    stem_lang: str | None = None,
    matched_key: str | None = None,
    score: float | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "research_cache_event": event,
        "research_cache_key": cache_key,
    }
    if stem_lang:
        fields["research_cache_lang"] = stem_lang
    if event in ("hit_fuzzy", "hit_embedding"):
        if matched_key:
            fields["research_cache_matched_key"] = matched_key
        if score is not None:
            if event == "hit_embedding":
                fields["research_cache_similarity"] = round(score, 2)
            else:
                fields["research_cache_jaccard"] = round(score, 2)
    return fields


def _write_research_cache(
    ctx: Any,
    cache_path: str,
    unique_key: str,
    result_text: str,
    cache_max_mb: int,
    max_age_days: int,
    stem_lang: str,
    embedding_text: str | None = None,
    mode: str = "",
) -> dict[str, Any]:
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    storage_key = format_research_cache_key(stem_lang, unique_key, mode=mode)
    _web_cache_set(cache_path, RESEARCH_CACHE_KIND, storage_key, result_text, cache_max_mb * 1024 * 1024)
    if embedding_text:
        enqueue_research_cache_embedding_for_row(ctx.ctx, cache_path, storage_key, embedding_text)
    enqueue_research_cache_embedding_backfill(ctx.ctx, cache_path, max_age_days)
    return _research_cache_result_fields("saved", unique_key, stem_lang=stem_lang)


_PROFILE_LOCK_NAME = "profile.lock"


@contextmanager
def _profile_lock(browser_type: str) -> Generator[None]:
    """Hold the cross-process lock for *browser_type*'s research profile.

    Two LibreOffice processes must not drive one profile, because Firefox grants one session and the process
    that launched a browser closes it under the other. The OS drops the lock when its holder exits.
    """
    profile_dir = browser_cdp_tool.browser_profile_dir(browser_type)
    with open(os.path.join(profile_dir, _PROFILE_LOCK_NAME), "a", encoding="utf-8") as f:
        # msvcrt and fcntl each exist only on their own platform, so each is imported in its branch.
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"the {browser_type} research profile is in use by another WriterAgent: {exc}") from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


@final
class LocalBrowserRefCount:
    """Shared local browser refcount and condition variable for page visits and teardown."""

    cond: threading.Condition
    visits_inflight: int
    closing: bool
    runs: int
    browser_type: str
    held: ExitStack
    launch_lock: threading.Lock
    timeout_seconds: float

    def __init__(self, timeout_seconds: float = 35.0) -> None:
        self.cond = threading.Condition()
        self.visits_inflight = 0
        self.closing = False
        self.runs = 0
        self.browser_type = ""
        self.held = ExitStack()
        self.launch_lock = threading.Lock()
        self.timeout_seconds = timeout_seconds

    def visit_enter(self) -> bool:
        """Count one in-flight page read. False once teardown has started."""
        with self.cond:
            if self.closing:
                return False
            self.visits_inflight += 1
            return True

    def visit_leave(self) -> None:
        with self.cond:
            self.visits_inflight = max(0, self.visits_inflight - 1)
            if self.visits_inflight == 0:
                self.cond.notify_all()

    def run_enter(self, browser_type: str) -> None:
        """Count one execute() using the shared local browser.

        Waits out a teardown already in progress so this run does not attach to
        a browser process that is about to be killed. The first run takes the
        profile lock; another browser type is refused because the process has
        one ``_LOCAL_BROWSER``, which a dead-client relaunch or the last
        ``finish()`` kills.
        """
        with self.cond:
            start_wait = time.monotonic()
            while self.closing:
                self.cond.wait(1.0)
                if time.monotonic() - start_wait > self.timeout_seconds:
                    raise RuntimeError("previous local browser still closing")
            if self.runs == 0:
                self.held.enter_context(_profile_lock(browser_type))
                self.browser_type = browser_type
            elif self.browser_type != browser_type:
                raise RuntimeError(f"another local browser is already in use for web research ({self.browser_type})")
            self.runs += 1

    def finish(self) -> None:
        """Release this research run's hold on the shared local browser.

        Visit state and the browser process are process-global. Count active
        runs. Only the last one sets the closing flag, waits until in-flight
        visits leave forward, and then terminates the browser.
        """
        with self.cond:
            if self.runs <= 0:
                return
            self.runs -= 1
            if self.runs > 0:
                return
            self.closing = True
            start_wait = time.monotonic()
            while self.visits_inflight > 0:
                self.cond.wait(1.0)
                if time.monotonic() - start_wait > self.timeout_seconds:
                    log.warning("Timeout waiting for in-flight page visits to finish")
                    break
        try:
            web_research_firefox.close_firefox_bidi()
            browser_cdp_tool.cleanup_local_browser()
        except Exception as exc:
            log.warning("Failed to clean up local browser process: %s", exc)
        finally:
            with self.cond:
                # Released only after the kill, so another process cannot adopt a browser being closed.
                best_effort(self.held.close, "local browser: release profile lock")
                self.browser_type = ""
                self.closing = False
                self.cond.notify_all()

    def reset_for_tests(self) -> None:
        with self.cond:
            self.visits_inflight = 0
            self.closing = False
            self.runs = 0
            self.browser_type = ""
            self.held.close()
            self.cond.notify_all()


_browser_refcount = LocalBrowserRefCount()


def _stop_checker_from_cancel(cancel: SendCancellation | None) -> Callable[[], bool] | None:
    return cancel.is_cancelled if cancel is not None else None


class BrowserPageDriver(Protocol):
    """Protocol for driving tabs and reading page text in a local browser."""

    def open_tab(self) -> str: ...
    def navigate(self, tab: str, url: str) -> None: ...
    def page_text(self, tab: str) -> str: ...
    def close_tab(self, tab: str) -> None: ...


@final
class CdpPageDriver:
    """Chromium-family page driver; each method is one stateless browser_cdp call to the endpoint found when the run began."""

    @staticmethod
    def _call(
        method: str,
        params: dict[str, Any],
        fail_prefix: str,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        data = json.loads(browser_cdp_tool.browser_cdp(method, params, target_id=target_id))
        if not data.get("success"):
            raise RuntimeError(f"{fail_prefix}: {data.get('error')}")
        return data

    def open_tab(self) -> str:
        created = self._call("Target.createTarget", {"url": "about:blank"}, "Failed to create page target")
        target_id = created.get("result", {}).get("targetId")
        if not target_id:
            raise RuntimeError("Failed to find or create page target")
        return str(target_id)

    def navigate(self, tab: str, url: str) -> None:
        self._call("Page.navigate", {"url": url}, f"Failed to navigate to {url}", tab)

    def page_text(self, tab: str) -> str:
        eval_res = self._call(
            "Runtime.evaluate",
            {"expression": "document.body.innerText", "returnByValue": True},
            "Failed to retrieve page text content",
            tab,
        )
        inner = eval_res.get("result", {}).get("result", {})
        return str(inner.get("value") or inner.get("description") or "")

    def close_tab(self, tab: str) -> None:
        browser_cdp_tool.browser_cdp("Target.closeTarget", {"targetId": tab})


def _begin_shared_browser(browser_type: str) -> BrowserPageDriver:
    """Attach this run to the process-wide local browser."""
    with _browser_refcount.launch_lock:
        _browser_refcount.run_enter(browser_type)
        try:
            if browser_type == BIDI_BROWSER_TYPE:
                return web_research_firefox.begin_firefox_bidi()
            browser_cdp_tool.get_local_cdp_url(browser_type)
            return CdpPageDriver()
        except Exception:
            _browser_refcount.finish()
            raise


class VisitWebpageBrowserTool(Tool):
    name: str = "visit_webpage"
    description: str = "Visits a webpage in the local browser and returns its text."
    inputs: dict[str, dict[str, Any]] = {"url": {"type": "string", "description": "The url of the webpage to visit."}}
    output_type: str = "string"
    driver: BrowserPageDriver
    stop_checker: Callable[[], bool] | None

    def __init__(self, driver: BrowserPageDriver, *, stop_checker: Callable[[], bool] | None = None) -> None:
        super().__init__()
        self.driver = driver
        self.stop_checker = stop_checker

    def forward(self, url: str) -> str:
        if not is_http_url(str(url).strip()):
            return f"{BROWSER_VISIT_ERROR_PREFIX} URL must use http or https scheme."

        # Each visit opens and closes its own tab, so two deep-research workers
        # never navigate the same document.
        if not _browser_refcount.visit_enter():
            return f"{BROWSER_VISIT_ERROR_PREFIX} browser is closing"
        tab: str | None = None
        try:
            tab = self.driver.open_tab()
            self.driver.navigate(tab, url)

            for _unused in range(12):
                if self.stop_checker and self.stop_checker():
                    return f"{BROWSER_VISIT_ERROR_PREFIX} stopped by user."
                time.sleep(0.25)

            text = self.driver.page_text(tab)
            if len(text) > PAGE_TEXT_MAX_CHARS:
                return (
                    text[:PAGE_TEXT_MAX_CHARS]
                    + f"\n..._This content has been truncated to stay below {PAGE_TEXT_MAX_CHARS} characters_...\n"
                )
            return text
        except Exception as e:
            return f"{BROWSER_VISIT_ERROR_PREFIX} {e}"
        finally:
            if tab:
                best_effort(
                    lambda: self.driver.close_tab(tab),
                    f"visit_webpage: close_tab failed for {tab}",
                )
            _browser_refcount.visit_leave()


def _resolve_web_research_window(client: Any) -> int:
    """Return the context window, in tokens, that sizes this run's pages (once per WebResearchTool.execute).

    An unreported window gets a default (RECOMMENDED_CONTEXT_TOKENS on Ollama,
    FALLBACK_CONTEXT_TOKENS elsewhere). Provider detection goes through
    resolve_auth_for_config so it stays in lockstep with LlmClient.provider()
    and resolve_context_window.
    """
    raw = resolve_context_window(client)
    if raw is not None:
        return raw
    config = client.config
    is_ollama = (
        isinstance(config, dict)
        and best_effort(
            lambda: resolve_auth_for_config(config).get("provider"),
            "web_research: provider",
        )
        == "ollama"
    )
    assumed = RECOMMENDED_CONTEXT_TOKENS if is_ollama else FALLBACK_CONTEXT_TOKENS
    log.info("Web research: context window not reported, assuming %d tokens.", assumed)
    return assumed


WEB_SEARCH_STOPPED_MSG = "Web search stopped by user."


def web_search_stopped_payload() -> dict[str, Any]:
    return user_stopped_payload(WEB_SEARCH_STOPPED_MSG)


def _cut_off_finish_reason(agent: WebResearchToolCallingAgent) -> str | None:
    """Return the truncation finish_reason when the final step's reply was cut off without tool calls.

    The agent returns cut-off prose as a plain final output, so it would otherwise look
    like a finished report. A reply with native tool calls is exempt because
    process_tool_calls already checks those with is_cut_off_tool_args.
    """
    if not agent.memory.steps:
        return None
    last_step = agent.memory.steps[-1]
    if not isinstance(last_step, ActionStep):
        return None
    msg = last_step.model_output_message
    if msg is None or msg.tool_calls:
        return None
    reason = msg.finish_reason
    if reason not in TRUNCATED_FINISH_REASONS:
        return None
    return reason


def _truncated_research_result(text: str, reason: str) -> dict[str, Any]:
    """Return a cut-off prose report as an uncached ok payload with a visible note."""
    note = _("[Note: this research reply was cut off ({0}) before finishing.]").format(reason)
    return {
        "status": "ok",
        "message": _("Web research completed."),
        "result": f"{text}\n\n{note}",
        "cacheable": False,
    }


def _run_web_agent(
    ctx: Any,
    query: str,
    history_text: str | None,
    params: WebAgentRunParams,
    *,
    research_goal: str | None = None,
) -> str | dict[str, Any]:
    """Run one shallow ReAct web-research sub-agent; returns report text or error payload dict."""
    from plugin.chatbot.smol_agent import SmolAgentExecutor, StepConsoleLogger
    from plugin.chatbot.smol_examples import get_examples_block
    from plugin.contrib.smolagents.default_tools import DuckDuckGoSearchTool, ImagesSearchTool, VisitWebpageTool

    max_steps = params.max_steps
    base_intro = (
        "You are a research assistant. "
        "Use the conversation context provided below to resolve any ambiguity in the user's query. "
        "Avoid visiting Yelp (yelp.com) links, as Yelp blocks automated requests and returns 403 errors; rely on other sources instead. "
        "For fast-changing topics (news, prices, model releases), prefer recent sources and pass "
        "recency='day' or recency='week' to web_search so results are not stale. "
        "To find images, use images_search with a plain search phrase; it returns Wikimedia Commons "
        "file titles and direct image URLs."
    )
    if research_goal:
        base_intro += f"\n\nResearch goal for this sub-task: {research_goal.strip()}"
    tool_steps_budget = max_steps - 1
    budget_text = (
        f"Step limit: at most {max_steps} agent steps total (each step is one tool call, "
        "including final_answer). "
        f"Use at most {tool_steps_budget} step(s) for web_search, images_search, visit_webpage, read_page and find_in_page; "
        "reserve your last step for the final_answer tool so the run finishes before the hard limit. "
        "If you have enough evidence earlier, call final_answer sooner."
    )
    if max_steps > 20:
        half_steps = max_steps // 2
        budget_text += (
            f" IMPORTANT: If the user's query is a simple question that does not require deep or extensive research "
            f"(e.g., local recommendations, basic facts, simple translations), try to be highly efficient and finish "
            f"in at most half of your step budget (i.e., {half_steps} steps or fewer). Do not use all steps if a quick search suffices."
        )
    # Quick lookups only: deep-research workers pass research_goal and are meant to dig.
    if not research_goal:
        budget_text += (
            "\n\nThe user is waiting. Web searches are cached but can be rate limited, so use as few "
            "searches as you can to answer quickly for simple questions."
        )
    instructions = (
        f"{base_intro}\n\n{budget_text}\n\n{WEB_RESEARCH_PLAIN_TEXT_FORMAT}\n"
        "Return the full research report as plain text in final_answer; the main agent receives it in the delegate tool result."
    )

    stop_checker = _stop_checker_from_cancel(params.cancel)
    visit_inner = (
        VisitWebpageBrowserTool(params.browser, stop_checker=stop_checker)
        if params.browser
        else VisitWebpageTool(
            cache_path=params.cache_path,
            cache_max_mb=params.cache_max_mb,
            cache_max_age_days=params.cache_max_age_days,
            max_output_length=PAGE_TEXT_MAX_CHARS,
        )
    )
    visit_tool = PagedVisitTool(visit_inner, params.pages, stop_checker=stop_checker)
    agent = WebResearchToolCallingAgent(
        tools=[
            DuckDuckGoSearchTool(
                cache_path=params.cache_path,
                cache_max_mb=params.cache_max_mb,
                cache_max_age_days=params.cache_max_age_days,
                cancel=params.cancel,
            ),
            ImagesSearchTool(
                cache_path=params.cache_path,
                cache_max_mb=params.cache_max_mb,
                cache_max_age_days=params.cache_max_age_days,
                cancel=params.cancel,
            ),
            visit_tool,
            ReadPageTool(params.pages),
            FindInPageTool(params.pages),
        ],
        model=params.smol_model,
        max_steps=max_steps,
        instructions=instructions,
        system_prompt_examples=get_examples_block("web_research"),
        logger=StepConsoleLogger(),
    )

    task = f"### CONVERSATION HISTORY:\n{history_text or 'None'}\n\n### CURRENT QUERY:\n{query}"
    web_search_step_index = 0

    def tool_call_handler(step: ToolCall) -> Any:
        nonlocal web_search_step_index
        if stop_checker and stop_checker():
            return web_search_stopped_payload()
        if params.append_thinking_callback:
            # Show the full page URL for visit_webpage so the user can see which page is being
            # read while still masking userinfo and credential query parameters; other tools'
            # arguments get full URL path/query masking.
            safe_args = format_tool_args_for_thinking(step.arguments, full_urls=step.name == "visit_webpage")
            params.append_thinking_callback(format_running_tool_line(step.name, safe_args))
        if step.name == "web_search":
            def echo(q: str) -> None:
                if params.chat_append_callback:
                    params.chat_append_callback(web_search_engine_step_chat_text(q))

            args = as_dict(step.arguments)
            q = str(args.get("query", ""))

            if params.approval_callback:
                # Show the engine query before blocking on Accept/Change/Reject so the sidebar
                # transcript matches what the user is approving (skip outer-query dedup).
                echo(q)
                approval_result = params.approval_callback(q, "web_search", step.arguments)
                proceed, query_override = unpack_approval(approval_result)

                if not proceed:
                    return web_search_stopped_payload()
                if query_override is not None:
                    args["query"] = query_override
                    step.arguments = args
                    q = query_override
                    echo(q)
            else:
                q_norm = norm_research_query(q)
                query_norm = norm_research_query(params.outer_query)
                if not (web_search_step_index == 0 and q_norm == query_norm):
                    echo(q)

            web_search_step_index += 1
            status_msg = f"Search: {q[:25]}"
        elif step.name == "images_search":
            from plugin.contrib.smolagents.default_tools import IMAGES_SEARCH_MAX_PHRASES, images_search_phrases

            args = as_dict(step.arguments)
            # Preview the rewritten phrases that will actually be sent, one per line.
            shown = [rewritten for _key, rewritten in images_search_phrases(args.get("query", ""))[:IMAGES_SEARCH_MAX_PHRASES]]
            if params.approval_callback and shown:
                preview = "\n".join(shown)

                def echo_images(text: str) -> None:
                    if params.chat_append_callback:
                        params.chat_append_callback(
                            "\n" + _("Tool: %s") % "images_search" + "\n"
                            + _("This search query '%s' will be sent to Wikimedia Commons.") % (text,) + "\n\n"
                        )

                echo_images(preview)
                proceed, query_override = unpack_approval(params.approval_callback(preview, "images_search", step.arguments))
                if not proceed:
                    return web_search_stopped_payload()
                if query_override is not None:
                    # The edit dialog is multiline; each line is one phrase.
                    edited = [line.strip() for line in str(query_override).splitlines() if line.strip()]
                    args["query"] = edited
                    step.arguments = args
                    if "\n".join(edited) != preview:
                        echo_images("\n".join(edited))
            status_msg = "Images: %s" % ((shown[0] if shown else "")[:25],)
        elif step.name == "visit_webpage":
            visit_args = as_dict(step.arguments)
            raw_urls = visit_args["urls"] if "urls" in visit_args else visit_args.get("url")
            urls = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else [str(raw_urls or "")]
            # The handler runs before the tool and only reports status. PageStore
            # records a URL after its fetch returns page text.
            first_domain = get_url_domain(urls[0]) if urls else ""
            extra = f" +{len(urls) - 1}" if len(urls) > 1 else ""
            status_msg = f"Read: {first_domain}{extra}"
        elif step.name in ("read_page", "find_in_page"):
            url = str(as_dict(step.arguments).get("url") or "").strip()
            target = _("all fetched pages") if step.name == "find_in_page" and not url else get_url_domain(url)
            status_msg = f"Read: {target}"
        else:
            status_msg = str(step.name)

        if params.status_callback:
            params.status_callback(f"{status_msg}...")
        return None

    executor = SmolAgentExecutor(ctx)
    result = executor.execute_safe(agent, task, tool_call_handler=tool_call_handler, stop_message=WEB_SEARCH_STOPPED_MSG, error_prefix="Web search failed")
    if not (isinstance(result, dict) and "status" in result):
        reason = _cut_off_finish_reason(agent)
        if reason is not None:
            text = result.strip() if isinstance(result, str) else ""
            if not text or "<tool_call>" in text:
                return format_error_payload(
                    ToolExecutionError(
                        f"Web research reply was cut off ({reason}) before finishing.",
                        code="WEB_RESEARCH_TRUNCATED",
                    )
                )
            return _truncated_research_result(text, reason)
    return result


def _run_deep_web_research(
    ctx: Any,
    query_str: str,
    agent_params: WebAgentRunParams,
) -> tuple[str | dict[str, Any], str]:
    """Breadth/depth research loop; each sub-query reuses the shallow ReAct sub-agent.

    Returns the answer and the query that was actually researched. Change
    replaces the original before the preview, the loop, and the caller's
    cache write.
    """
    # Lazy: heavy smolagents/config/client imports and cycle with web_research_deep.
    from plugin.contrib.smolagents.default_tools import SEARCH_ERROR_PREFIX, DuckDuckGoSearchTool
    from plugin.framework.config import get_config
    from plugin.chatbot.web_research_deep import run_deep_research
    from plugin.framework.client.llm_client import LlmClient

    parent_client = agent_params.smol_model.api

    def _chat_via(
        client: Any,
        completion_out: dict[str, Any] | None = None,
    ) -> Callable[[list[dict[str, str]], int], str]:
        # Planning and synthesis stay on this thread, outside the sub-query pool.
        # chat_completion_sync raises USER_STOPPED when the checker fires; an
        # USER_STOPPED must not become an empty cached plan string.
        def chat(messages: list[dict[str, str]], max_tok: int) -> str:
            return client.chat_completion_sync(
                messages,
                max_tokens=max_tok,
                prepend_dev_build_system_prefix=False,
                cancel=agent_params.cancel,
                completion_out=completion_out,
            )

        return chat

    sub_steps = get_config("chatbot.deep_research_sub_agent_steps")
    if sub_steps > 0:
        run_max_steps = sub_steps
    elif agent_params.max_steps > 0:
        run_max_steps = max(agent_params.max_steps + 1, int(agent_params.max_steps * 1.5))
    else:
        run_max_steps = agent_params.max_steps
    # replace keeps the shared PageStore and cancellation scope by reference, so every
    # deep-research worker reads and adds to one store. A fresh WebAgentRunParams would
    # copy the field list and drop any new field the next time one is added.
    deep_params = replace(
        agent_params,
        max_steps=run_max_steps,
    )

    def worker_factory() -> tuple[Any, Any, Any]:
        # One LlmClient owns one HTTP connection and is not safe on two threads.
        # Each deep worker gets its own LlmClient and explicit cancel scope; the parent socket is not shared.
        worker_client = LlmClient(
            parent_client.config,
            parent_client.ctx,
            cancel=agent_params.cancel,
        )
        from plugin.chatbot.smol_agent import create_smol_model

        worker_model = create_smol_model(
            client=worker_client,
            max_tokens=agent_params.smol_model.max_tokens,
            status_callback=agent_params.status_callback,
            cancel=agent_params.cancel,
        )
        worker_params = replace(deep_params, smol_model=worker_model)

        def run_sub_agent(sub_query: str, research_goal: str) -> str | dict[str, Any]:
            return _run_web_agent(ctx, sub_query, None, worker_params, research_goal=research_goal)

        return run_sub_agent, _chat_via(worker_client), worker_client.stop

    if agent_params.approval_callback:
        # Same tuple-or-bool check as the web_search tool step. Reject or stop
        # skips this planning fetch; there is no second approval UI.
        approval_result = agent_params.approval_callback(query_str, "web_search", {"query": query_str})
        proceed, query_override = unpack_approval(approval_result)
        if not proceed:
            # Reject at planning time returns the same stop payload as a rejected shallow search.
            return (
                web_search_stopped_payload(),
                query_str,
            )
        if query_override is not None:
            query_str = str(query_override)
        # The sidebar has one approval slot. A second web_search prompt from a
        # parallel sub-agent is rejected as USER_STOPPED and aborts the pool.
        # This preview consumed that slot; later searches run without it.
        deep_params = replace(
            deep_params,
            approval_callback=None,
        )

    initial_snippet = ""
    try:
        preview = DuckDuckGoSearchTool(
            cache_path=agent_params.cache_path,
            cache_max_mb=agent_params.cache_max_mb,
            cache_max_age_days=agent_params.cache_max_age_days,
            cancel=agent_params.cancel,
        )
        preview_text = str(preview.forward(query_str))
        # Do not leak tool-level error/stop instructions into the deep planner prompt.
        if not preview_text.startswith(SEARCH_ERROR_PREFIX):
            initial_snippet = preview_text[:4000]
    except Exception as preview_exc:
        log.debug("deep_research preview search skipped: %s", preview_exc)

    if agent_params.status_callback:
        agent_params.status_callback("Deep research: starting...")

    max_rounds = get_config("chatbot.deep_research_max_rounds")

    synthesis_completion: dict[str, Any] = {}
    researched = run_deep_research(
        query_str,
        llm_chat=_chat_via(parent_client, synthesis_completion),
        worker_factory=worker_factory,
        stop_checker=_stop_checker_from_cancel(agent_params.cancel),
        status_callback=agent_params.status_callback,
        breadth=get_config("chatbot.deep_research_breadth"),
        max_rounds=max_rounds,
        concurrency=get_config("chatbot.deep_research_concurrency"),
        max_sub_queries=get_config("chatbot.deep_research_max_sub_queries"),
        quality_threshold=get_config("chatbot.deep_research_quality_threshold"),
        plain_text_format=WEB_RESEARCH_PLAIN_TEXT_FORMAT,
        initial_search_snippet=initial_snippet,
    )
    if isinstance(researched, str) and researched.strip():
        reason = synthesis_completion.get("finish_reason")
        if reason in TRUNCATED_FINISH_REASONS:
            return _truncated_research_result(researched.strip(), str(reason)), query_str
    return researched, query_str


class WebResearchTool(ToolBase):
    name: str | None = "web_research"
    description: str = "Perform deep web research to answer complex questions. Bypasses document context to search the live web."
    doc_types: list[str] | None = ["writer", "calc", "draw", "impress"]
    # Main chat reaches this through delegate_to_subagent(domain="web_research"),
    # and the sidebar Web Research mode and wa.web.research call it by name.
    # MCP clients cannot list or call it. Setting tier on the class rather than
    # inheriting it from a domain base keeps a future base change from putting
    # it back on a list.
    tier: str = "unlisted"
    # Web research only reads the web and the document locale; it never writes
    # the document. The name has no read verb, so without this flag it would be
    # treated as an edit, and the sidebar would re-read the live selection into
    # the context after every result.
    is_mutation: bool | None = False
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "The research query or question."},
            "history_text": {"type": "string", "description": "Recent conversation history for context."},
        },
        "required": ["query"],
    }

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        history_text = kwargs.get("history_text")
        query_str = str(kwargs.get("query") or "")

        stem_lang = resolve_research_locale(ctx.ctx, ctx.doc)[1]
        unique_key, embedding_text = _cache_key_inputs(query_str, stem_lang)

        from plugin.framework.config import get_config, user_config_dir
        cache_enabled = get_config("chatbot.web_research_cache_enabled")
        udir = user_config_dir()
        raw_mb = get_config("chatbot.web_cache_max_mb")
        cache_max_mb = 0 if raw_mb <= 0 else max(1, min(500, raw_mb))
        # web_cache_max_mb 0 disables the shared web cache: cache_path is None,
        # so page, search and research reads and writes all stay off.
        cache_path = os.path.join(udir, "writeragent_web_cache.db") if (udir and cache_max_mb > 0) else None
        cache_max_age_days = get_config("chatbot.web_cache_validity_days")

        from plugin.framework.prompts import get_research_completion_instruction

        instruction = get_research_completion_instruction(ctx.doc_type)

        # cache_mode (deep vs shallow) is part of the lookup key before any cache hit.
        deep = bool(kwargs.get("deep"))
        cache_mode = "deep" if deep else ""

        if cache_enabled and cache_path and os.path.exists(cache_path) and unique_key:
            try:
                jaccard_percent = get_config("chatbot.web_research_cache_jaccard_percent")
                embedding_percent = get_config("chatbot.web_research_cache_embedding_percent")
                min_overlap = get_config("chatbot.web_research_cache_min_overlap")
                enqueue_research_cache_embedding_backfill(ctx.ctx, cache_path, cache_max_age_days)
                hit = lookup_research_cache(
                    cache_path,
                    unique_key,
                    stem_lang,
                    cache_max_age_days,
                    jaccard_percent,
                    min_overlap,
                    ctx=ctx.ctx,
                    embedding_percent=embedding_percent,
                    embedding_text=embedding_text,
                    mode=cache_mode,
                )
                if hit is not None:
                    event, matched_raw_key, score, cached = hit
                    log.debug("web_cache: research %s for cache_entry: %s", event, unique_key)
                    return {
                        "status": "ok",
                        "message": _("Web research completed."),
                        "result": cached,
                        "instruction": instruction,
                        **_research_cache_result_fields(
                            event,
                            unique_key,
                            stem_lang=stem_lang,
                            matched_key=matched_raw_key,
                            score=score,
                        ),
                    }
            except Exception as e:
                log.warning("Failed to lookup web research cache: %s", e)

        status_callback = ctx.status_callback

        history_text = clip_sub_agent_history(history_text)

        if status_callback:
            status_callback("Sub-agent starting web search: " + query_str)

        from plugin.chatbot.smol_agent import create_smol_model

        # Quick research uses its own tighter step cap to bound latency and cost.
        # Deep research runs many sub-agents and stays on the heavier main-loop
        # budget (1.5x chatbot.max_tool_rounds fallback), so the two keys stay separate.
        max_steps = get_config("chatbot.max_tool_rounds" if deep else "chatbot.max_web_research_steps")

        browser_type = get_config("chatbot.web_research_browser")
        browser_enabled = browser_type == BIDI_BROWSER_TYPE or browser_type in CDP_BROWSER_TYPES
        browser: BrowserPageDriver | None = None
        browser_held = False

        smol_model = create_smol_model(ctx, status_callback=status_callback)

        try:
            window_tokens = _resolve_web_research_window(smol_model.api)
            small_window = window_tokens < RECOMMENDED_CONTEXT_TOKENS
            if small_window:
                log.warning("Web research: context window of %d tokens is small (recommended: %d).", window_tokens, RECOMMENDED_CONTEXT_TOKENS)
                if ctx.chat_append_callback:
                    ctx.chat_append_callback(
                        _(
                            "Warning: the model's context window ({0} tokens) is small for web research, so the answer may be "
                            "incomplete. Use a model or setting with at least {1} tokens for better results.\n"
                        ).format(window_tokens, RECOMMENDED_CONTEXT_TOKENS)
                    )
            pages = PageStore(budget_chars=page_budget_chars(window_tokens))

            if browser_enabled:
                try:
                    browser = _begin_shared_browser(browser_type)
                    browser_held = True
                    log.info("Browser web research enabled (%s).", browser_type)
                except Exception as e:
                    log.warning("Failed to launch or connect to local %s browser: %s. Falling back to static HTTP.", browser_type, e)
                    if isinstance(e, ImportError) and browser_type == BIDI_BROWSER_TYPE and ctx.chat_append_callback:
                        ctx.chat_append_callback(
                            _(
                                "Warning: Firefox web research unavailable ({0}; run `make vendor` if deploying from source). "
                                "Falling back to static HTTP.\n"
                            ).format(e)
                        )

            scope = ctx.send_cancellation

            agent_params = WebAgentRunParams(
                smol_model=smol_model,
                max_steps=max_steps,
                cache_path=cache_path,
                cache_max_mb=cache_max_mb,
                cache_max_age_days=cache_max_age_days,
                browser=browser,
                status_callback=status_callback,
                append_thinking_callback=ctx.append_thinking_callback,
                approval_callback=ctx.approval_callback,
                chat_append_callback=ctx.chat_append_callback,
                outer_query=query_str,
                cancel=scope,
                pages=pages,
            )
            if deep:
                final_ans, researched_query = _run_deep_web_research(
                    ctx,
                    query_str,
                    agent_params,
                )
                if researched_query != query_str:
                    # Change edits the query after the original cache lookup.
                    # Store under the query that was actually researched.
                    unique_key, embedding_text = _cache_key_inputs(researched_query, stem_lang)
            else:
                final_ans = _run_web_agent(ctx, query_str, history_text, agent_params)

            cacheable = False
            if isinstance(final_ans, dict) and "status" in final_ans:
                # Synthesis notes set cacheable False. A missing flag still
                # caches a normal ok payload. Pop it before the status check so
                # a stray flag on a non-ok payload never reaches the model.
                cacheable = final_ans.pop("cacheable", True)
                if final_ans.get("status") == "ok":
                    final_ans.setdefault("instruction", instruction)
            else:
                # Sub-agent execution can return None or empty string when it finishes
                # without a final answer. str(None) would be the literal "None", which
                # would return status: ok and cache a blank result.
                result_str = str(final_ans or "")
                if not result_str.strip():
                    return format_error_payload(
                        ToolExecutionError("Web research finished without a result.", code="WEB_RESEARCH_EMPTY_RESULT")
                    )
                final_ans = {"status": "ok", "message": _("Web research completed."), "result": result_str, "instruction": instruction}
                cacheable = True

            cache_fields: dict[str, Any] = {}
            # A small window may have cut the research short; a cached copy would keep being served after the user enlarges it.
            if final_ans.get("status") == "ok" and cacheable and not small_window and cache_enabled and cache_path and unique_key:
                result_text = str(final_ans.get("result", ""))
                if result_text.strip():
                    try:
                        cache_fields = _write_research_cache(ctx, cache_path, unique_key, result_text, cache_max_mb, cache_max_age_days, stem_lang, embedding_text=embedding_text, mode=cache_mode)
                    except Exception as e:
                        log.warning("Failed to write to web research cache: %s", e)
            return {**final_ans, **cache_fields}
        finally:
            if browser_held:
                _browser_refcount.finish()
            best_effort(smol_model.api.stop, "Error stopping smol_model api")


def norm_research_query(q: str) -> str:
    return " ".join(q.lower().split()).rstrip("?").rstrip(".")
