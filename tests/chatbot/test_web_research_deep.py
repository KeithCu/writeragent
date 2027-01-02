# WriterAgent - tests for deep web research (adaptive loop + orchestrator)

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.web_research_deep import (
    ResearchProgress,
    _ResearchAccumulator,
    _coerce_agent_result,
    _process_one_sub_query,
    _run_sub_queries_parallel,
    _trim_evidence,
    assess_research_coverage,
    parse_assessment_response,
    parse_research_results_response,
    parse_search_queries_response,
    run_deep_research,
)
from plugin.framework.errors import ToolExecutionError
from plugin.framework.send_cancellation import SendCancellation
from plugin.tests.testing_utils import cancelled_scope


def _research_config_side_effect(cfg_int, *, cache_enabled=True, cache_max_mb=50):
    def side_effect(key: str):
        if key == "chatbot.web_research_cache_enabled":
            return cache_enabled
        if key == "chatbot.web_cache_max_mb":
            return cache_max_mb
        if key == "chatbot.web_research_browser":
            return "off"
        if key == "chatbot.prompt_for_web_research":
            return False
        if key == "chat_max_tokens":
            return 2048
        return cfg_int(key)
    return side_effect


class TestDeepResearchParsers:
    @pytest.mark.parametrize(
        "value, value_2, value_3",
        [
            pytest.param('[{"query": "foo bar", "researchGoal": "learn foo"}]', "foo bar", "learn foo", id="test_parse_search_queries_json_array"),
            pytest.param('[{"query": "foo bar"}]', "foo bar", "Research: foo bar", id="test_parse_search_queries_missing_goal"),
            pytest.param("Query: climate policy\nResearch Goal: survey regulations", "climate policy", "survey regulations", id="test_parse_search_queries_line_fallback"),
        ],
    )
    def test_parse_search_queries_json_array(self, value, value_2, value_3):
        raw = value
        out = parse_search_queries_response(raw, 3)
        assert out == [{"query": value_2, "researchGoal": value_3}]

    def test_parse_search_queries_bare_strings(self):
        raw = '["foo bar", "climate policy"]'
        out = parse_search_queries_response(raw, 3)
        assert out == [
            {"query": "foo bar", "researchGoal": "Research: foo bar"},
            {"query": "climate policy", "researchGoal": "Research: climate policy"}
        ]

    def test_parse_research_results_json_duplicate_learnings(self):
        raw = (
            '{"learnings": ['
            '{"insight": "Alpha found", "sourceUrl": "https://example.com/1"}, '
            '{"insight": "Alpha found", "sourceUrl": "https://example.com/2"}'
            ']}'
        )
        out = parse_research_results_response(raw, 3)
        assert out["learnings"] == ["Alpha found", "Alpha found"]
        assert out["citations"]["Alpha found"] == ["https://example.com/1", "https://example.com/2"]

    def test_parse_research_results_json(self):
        raw = (
            '{"learnings": [{"insight": "Alpha found", "sourceUrl": "https://example.com"}], '
            '"followUpQuestions": ["What about beta?"]}'
        )
        out = parse_research_results_response(raw, 3)
        assert out["learnings"] == ["Alpha found"]
        assert out["citations"]["Alpha found"] == ["https://example.com"]
        assert out["followUpQuestions"] == ["What about beta?"]

    def test_parse_research_results_string_follow_up_is_not_character_split(self):
        for key in ("followUpQuestions", "questions"):
            raw = (
                '{"learnings": [{"insight": "Alpha found", "sourceUrl": "https://example.com"}], "'
                + key
                + '": "What about beta?"}'
            )
            out = parse_research_results_response(raw, 3)
            assert out["learnings"] == ["Alpha found"]
            assert out["followUpQuestions"] == []

    def test_parse_assessment_response(self):
        raw = '{"score": 8, "knowledge_gaps": ["gap1"], "suggested_queries": ["q1"], "stop": false, "reasoning": "ok"}'
        out = parse_assessment_response(raw)
        assert out["score"] == 8.0
        assert out["knowledge_gaps"] == ["gap1"]
        assert out["suggested_queries"] == ["q1"]
        assert out["stop"] is False

    def test_parse_assessment_string_false_stop_is_not_true(self):
        # bool("false") is True; these tokens must not end the research loop.
        for token in ("false", "0", "no"):
            raw = (
                '{"score": 3, "knowledge_gaps": ["gap1"], "suggested_queries": ["q1"], "stop": "%s"}'
                % token
            )
            assert parse_assessment_response(raw)["stop"] is False
        raw_true = '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": "true"}'
        assert parse_assessment_response(raw_true)["stop"] is True

    def test_trim_context_to_word_limit(self):
        learnings = ["l1 l2"]
        chunks = ["one two three", "four five"]
        _trimmed_learnings, trimmed = _trim_evidence(learnings, chunks, max_words=4)
        assert trimmed == ["four five"]

        assert _trim_evidence([], chunks, max_words=2)[1] == ["four five"]
        assert _trim_evidence(learnings, chunks, max_words=10)[1] == ["one two three", "four five"]

        learnings_long = ["one two three", "four five six"]
        assert _trim_evidence(learnings_long, chunks, max_words=4)[1] == []

    def test_sub_query_citations_contribute_urls_not_learnings(self):
        learning = "Elevators need a counterweight"
        url = "https://example.com/elevators"
        payload = (
            '{"learnings": [{"insight": "%s", "sourceUrl": "%s"}], "followUpQuestions": []}'
            % (learning, url)
        )

        def llm_chat(messages, max_tokens=0):
            return payload

        branch = _process_one_sub_query(
            {"query": "elevator physics", "researchGoal": "mass"},
            run_web_agent=lambda query, goal: "prose without a url",
            llm_chat=llm_chat,
            stop_checker=None,
            acc=_ResearchAccumulator(),
            progress=ResearchProgress(max_sub_queries=3),
            status_callback=None,
        )
        assert branch is not None
        assert url in branch["sources"]
        assert learning not in branch["sources"]


class TestRunDeepResearch:
    def _llm_router(self, messages):
        combined = "\n".join(m["content"] for m in messages)
        if "search queries" in combined and "JSON array" in combined:
            return '[{"query": "sub one", "researchGoal": "goal one"}]'
        if "extract key learnings" in combined:
            return '{"learnings": [{"insight": "Finding X", "sourceUrl": "https://a.test"}], "followUpQuestions": []}'
        if "evaluate whether web research" in combined or "Quality threshold" in combined:
            return '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": true, "reasoning": "sufficient"}'
        if "plain-text research report" in combined or "Collected evidence" in combined:
            return "Final synthesized report."
        return "{}"

    def test_run_deep_research_happy_path(self):
        calls: list[tuple[str, str]] = []

        def run_web_agent(sub_query, research_goal):
            calls.append((sub_query, research_goal))
            return "Sub-agent context for " + sub_query

        def llm_chat(msgs, _max=None):
            return self._llm_router(msgs)

        result = run_deep_research(
            "main topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            plain_text_format="Use plain text.",
            initial_search_snippet="preview hit",
            max_sub_queries=5,
        )
        assert result == "Final synthesized report."
        assert len(calls) == 1
        assert calls[0][0] == "sub one"
        assert calls[0][1] == "goal one"

    def test_run_deep_research_stop_checker(self):
        def run_web_agent(_sub_query, _goal):
            return "should not run"

        def llm_chat(msgs, _max=None):
            return self._llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=cancelled_scope().is_cancelled,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            plain_text_format="plain",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        assert result.get("code") == "USER_STOPPED"

    def test_max_sub_queries_caps_parallel_runs(self):
        call_count = 0

        def run_web_agent(_sub_query, _goal):
            nonlocal call_count
            call_count += 1
            return "context"

        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "expert researcher analyzing search results" in combined:
                return '{"learnings": [{"insight": "fact", "sourceUrl": "https://example.com"}]}'
            if "search queries" in combined and "JSON array" in combined:
                return (
                    '[{"query": "q1", "researchGoal": "g1"}, '
                    '{"query": "q2", "researchGoal": "g2"}, '
                    '{"query": "q3", "researchGoal": "g3"}]'
                )
            if "extract key learnings" in combined:
                return '{"learnings": [{"insight": "L", "sourceUrl": ""}], "followUpQuestions": []}'
            if "evaluate whether web research" in combined:
                return '{"score": 9, "stop": true, "knowledge_gaps": [], "suggested_queries": []}'
            return "Report."

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=3,
            max_rounds=1,
            max_sub_queries=2,
            concurrency=3,
            plain_text_format="plain",
            initial_search_snippet="x",
        )
        assert call_count == 2

    def test_all_sub_queries_fail_returns_error_not_report(self):
        def run_web_agent(_sub_query, _goal):
            return {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "fetch failed"}

        def llm_chat(msgs, _max=None):
            return self._llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=3,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        assert "fetch failed" in str(result.get("message") or "")

    def test_partial_sub_query_failure_still_synthesizes(self):
        def run_web_agent(sub_query, _goal):
            if sub_query == "q1":
                raise RuntimeError("branch exploded")
            return "Sub-agent context for survivor"

        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "expert researcher analyzing search results" in combined:
                return '{"learnings": [{"insight": "fact", "sourceUrl": "https://example.com"}]}'
            if "search queries" in combined and "JSON array" in combined:
                return (
                    '[{"query": "q1", "researchGoal": "g1"}, '
                    '{"query": "q2", "researchGoal": "g2"}]'
                )
            return self._llm_router(messages)

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=2,
            max_rounds=1,
            max_sub_queries=5,
            concurrency=2,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert result == "Final synthesized report."

    def test_user_stopped_during_sub_agent_returns_stop_payload(self):
        def run_web_agent(_sub_query, _goal):
            return {
                "status": "error",
                "code": "USER_STOPPED",
                "message": "Web search stopped by user.",
            }

        def llm_chat(msgs, _max=None):
            return self._llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=3,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        assert result.get("code") == "USER_STOPPED"

    def test_synthesis_failure_returns_collected_learnings(self):
        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "plain-text research report" in combined or "Collected evidence" in combined:
                raise TimeoutError("synthesis timed out")
            return self._llm_router(messages)

        def run_web_agent(sub_query, research_goal):
            return "Sub-agent context for " + sub_query

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        result = run_deep_research(
            "main topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=5,
            plain_text_format="Use plain text.",
            initial_search_snippet="preview hit",
        )
        assert isinstance(result, dict)
        assert result.get("cacheable") is False
        assert result.get("status") == "ok"
        text = str(result.get("result") or "")
        assert "Finding X" in text
        assert "https://a.test" in text
        assert "synthesis failed" in text.lower() or "automatic synthesis" in text.lower()

    def test_extraction_failure_keeps_sub_context_and_sources(self):
        extract_calls = {"n": 0}

        def llm_router(messages):
            if "expert researcher analyzing search results" in messages[0]["content"]:
                extract_calls["n"] += 1
                raise Exception("JSON decode error from LLM")
            return self._llm_router(messages)

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        def run_web_agent(sub_query, _goal=None, _history=None):
            return "Extracted failure context https://source.test for " + sub_query

        result = run_deep_research(
            "main topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=1,
            plain_text_format="Use plain text.",
            initial_search_snippet="preview hit",
        )
        assert result == "Final synthesized report."
        assert extract_calls["n"] == 1

    def test_extraction_failure_without_context_still_errors(self):
        extract_calls = {"n": 0}

        def llm_router(messages):
            if "expert researcher analyzing search results" in messages[0]["content"]:
                extract_calls["n"] += 1
                raise Exception("JSON decode error from LLM")
            return self._llm_router(messages)

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        def run_web_agent(sub_query, _goal=None, _history=None):
            return ""

        result = run_deep_research(
            "main topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=1,
            plain_text_format="Use plain text.",
            initial_search_snippet="preview hit",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        # Empty sub-agent output with failed extraction counts as a failed branch.
        assert result.get("message") in ("All research sub-queries failed.", "Web research collected no usable evidence.")
        assert extract_calls["n"] == 1

    def test_user_stopped_during_extraction_is_not_partial_success(self):
        extract_calls = {"n": 0}
        synth_calls = {"n": 0}

        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "extract key learnings" in combined:
                extract_calls["n"] += 1
                if extract_calls["n"] == 1:
                    raise ToolExecutionError("Web search stopped by user.", code="USER_STOPPED")
                return '{"learnings": [{"insight": "Finding X", "sourceUrl": "https://a.test"}], "followUpQuestions": []}'
            if "plain-text research report" in combined or "Collected evidence" in combined:
                synth_calls["n"] += 1
                return "partial report that must not be cached"
            return self._llm_router(messages)

        def query_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "search queries" in combined and "JSON array" in combined:
                return (
                    '[{"query": "q1", "researchGoal": "g1"}, '
                    '{"query": "q2", "researchGoal": "g2"}]'
                )
            return llm_router(messages)

        def llm_chat(msgs, _max=None):
            return query_router(msgs)

        def run_web_agent(*_args):
            return "sub context"

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=2,
            max_rounds=1,
            max_sub_queries=5,
            concurrency=1,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        assert result.get("code") == "USER_STOPPED"
        assert synth_calls["n"] == 0
        assert "partial report" not in str(result.get("message") or "")

    def test_user_stopped_during_synthesis_is_not_partial_report(self):
        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "plain-text research report" in combined or "Collected evidence" in combined:
                raise ToolExecutionError("Web search stopped by user.", code="USER_STOPPED")
            return self._llm_router(messages)

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        def run_web_agent(sub_query, _goal=None, _history=None):
            return "Sub-agent context for " + sub_query

        result = run_deep_research(
            "main topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            max_sub_queries=5,
            plain_text_format="Use plain text.",
            initial_search_snippet="preview hit",
        )
        assert isinstance(result, dict)
        assert result.get("code") == "USER_STOPPED"
        assert "Finding X" not in str(result.get("message") or "")
        assert "automatic synthesis" not in str(result.get("message") or "").lower()

    def test_coverage_assessment_rounds_count(self):
        assess_count = {"n": 0}

        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "expert researcher analyzing search results" in combined:
                return '{"learnings": [{"insight": "fact", "sourceUrl": "https://example.com"}]}'
            if "search queries" in combined and "JSON array" in combined:
                return '[{"query": "q1", "researchGoal": "g1"}]'
            if "evaluate whether web research" in combined or "Quality threshold" in combined:
                assess_count["n"] += 1
                return '{"score": 5, "stop": false, "knowledge_gaps": ["gap 1"], "suggested_queries": ["gap 1"]}'
            if '"questions"' in combined:
                return '{"questions": ["q?"]}'
            return "Report."

        def run_web_agent(sub_query, _goal):
            return "Context for " + sub_query

        # max_rounds = 1 -> 0 assessments
        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        assess_count["n"] = 0
        run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=1,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert assess_count["n"] == 0

        # max_rounds = 2 -> 1 assessment
        assess_count["n"] = 0
        run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=2,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert assess_count["n"] == 1

    def test_worker_clients_count_and_cleanup_breadth_4_concurrency_2(self):
        worker_created = 0
        cleanup_calls = []

        def worker_factory():
            nonlocal worker_created
            worker_created += 1
            idx = worker_created

            def cleanup():
                cleanup_calls.append(idx)

            def run_agent(sub_query, _goal):
                return "Context for " + sub_query

            def llm_chat(msgs, max_tokens):
                return '{"learnings": [{"insight": "fact", "sourceUrl": "https://example.com"}]}'

            return run_agent, llm_chat, cleanup

        def supervisor_llm(messages, max_tokens):
            combined = "\n".join(m["content"] for m in messages)
            if "search queries" in combined and "JSON array" in combined:
                return '[{"query": "q1"}, {"query": "q2"}, {"query": "q3"}, {"query": "q4"}]'
            if '"questions"' in combined:
                return '{"questions": ["q?"]}'
            return "Synthesized report."

        result = run_deep_research(
            "topic",
            llm_chat=supervisor_llm,
            worker_factory=worker_factory,
            stop_checker=None,
            status_callback=None,
            breadth=4,
            max_rounds=1,
            concurrency=2,
            max_sub_queries=10,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert result == "Synthesized report."
        assert worker_created <= 2
        assert len(cleanup_calls) == worker_created
        assert len(set(cleanup_calls)) == worker_created

    def test_same_suggested_query_submits_nothing_in_second_round(self):
        queries_planned = []

        def llm_router(messages):
            combined = "\n".join(m["content"] for m in messages)
            if "expert researcher analyzing search results" in combined:
                return '{"learnings": [{"insight": "fact", "sourceUrl": "https://example.com"}]}'
            if "search queries" in combined and "JSON array" in combined:
                return '[{"query": "repeated query", "researchGoal": "goal"}]'
            if "evaluate whether web research" in combined or "Quality threshold" in combined:
                return '{"score": 5, "stop": false, "knowledge_gaps": ["repeated query"], "suggested_queries": ["repeated query"]}'
            if '"questions"' in combined:
                return '{"questions": ["q?"]}'
            return "Report."

        def run_web_agent(sub_query, _goal):
            queries_planned.append(sub_query)
            return "Context for " + sub_query

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=2,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert queries_planned == ["repeated query"]
        assert result == "Report."

    def test_all_branches_fail_with_max_rounds_3_stops_after_round_1_no_assessment(self):
        assess_called = False

        def llm_router(messages):
            nonlocal assess_called
            combined = "\n".join(m["content"] for m in messages)
            if "search queries" in combined and "JSON array" in combined:
                return '[{"query": "q1", "researchGoal": "g1"}]'
            if "evaluate whether web research" in combined or "Quality threshold" in combined:
                assess_called = True
                return '{"score": 9, "stop": true, "knowledge_gaps": [], "suggested_queries": []}'
            if '"questions"' in combined:
                return '{"questions": ["q?"]}'
            return "Report."

        def run_web_agent(_sub_query, _goal):
            return {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "all fail"}

        def llm_chat(msgs, _max=None):
            return llm_router(msgs)

        result = run_deep_research(
            "topic",
            llm_chat=llm_chat,
            worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
            stop_checker=None,
            status_callback=None,
            breadth=1,
            max_rounds=3,
            plain_text_format="plain",
            initial_search_snippet="preview",
        )
        assert isinstance(result, dict)
        assert result.get("status") == "error"
        assert "all fail" in str(result.get("message") or "")
        assert assess_called is False


def _tool_execute_get_config(key: str):
    if key == "chatbot.web_research_cache_enabled":
        return True
    if key == "chatbot.web_cache_max_mb":
        return 50
    if key == "chatbot.web_cache_validity_days":
        return 30
    if key == "chatbot.web_research_browser":
        return "off"
    if key == "chat_max_tokens":
        return 2048
    if key == "chatbot.max_tool_rounds":
        return 15
    if "breadth" in key:
        return 4
    if "depth" in key:
        return 2
    if "sub_agent" in key:
        return 0
    return 50


class TestWebResearchExecuteDeepKwarg:
    @patch("plugin.chatbot.web_research._run_web_agent")
    def test_default_calls_run_web_agent_once(self, mock_run):
        from plugin.chatbot.web_research import WebResearchTool

        mock_run.return_value = "shallow report"
        tool = WebResearchTool()
        ctx = MagicMock()
        ctx.ctx = MagicMock()
        ctx.doc = None
        ctx.status_callback = None
        ctx.append_thinking_callback = None
        ctx.approval_callback = None
        ctx.chat_append_callback = None
        ctx.send_cancellation = None

        with (
            patch("plugin.chatbot.web_research.resolve_research_locale", return_value=("en", "english")),
            patch("plugin.framework.config.user_config_dir", return_value=None),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.config.get_config", side_effect=_tool_execute_get_config),
            patch("plugin.framework.client.llm_client.LlmClient"),
            patch("plugin.chatbot.smol_agent.WriterAgentSmolModel"),
        ):
            out = tool.execute(ctx, query="test query")

        assert out["status"] == "ok"
        assert out["result"] == "shallow report"
        mock_run.assert_called_once()

    @patch("plugin.chatbot.web_research._run_web_agent")
    @patch("plugin.chatbot.web_research._run_deep_web_research")
    def test_deep_kwarg_calls_run_deep_web_research(self, mock_deep, mock_run):
        from plugin.chatbot.web_research import WebResearchTool

        mock_deep.return_value = ("deep report", "test query")
        tool = WebResearchTool()
        ctx = MagicMock()
        ctx.ctx = MagicMock()
        ctx.doc = None
        ctx.status_callback = None
        ctx.append_thinking_callback = None
        ctx.approval_callback = None
        ctx.chat_append_callback = None
        ctx.send_cancellation = None

        with (
            patch("plugin.chatbot.web_research.resolve_research_locale", return_value=("en", "english")),
            patch("plugin.framework.config.user_config_dir", return_value=None),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.config.get_config", side_effect=_tool_execute_get_config),
            patch("plugin.framework.client.llm_client.LlmClient"),
            patch("plugin.chatbot.smol_agent.WriterAgentSmolModel"),
        ):
            out = tool.execute(ctx, query="deep topic", deep=True)

        assert out["status"] == "ok"
        assert out["result"] == "deep report"
        mock_deep.assert_called_once()
        mock_run.assert_not_called()


def test_deep_change_writes_cache_under_the_edited_query(tmp_path):
    from plugin.chatbot.web_research import WebResearchTool, _cache_key_inputs

    tool = WebResearchTool()
    ctx = MagicMock()
    ctx.ctx = MagicMock()
    ctx.doc = None
    ctx.status_callback = None
    ctx.append_thinking_callback = None
    ctx.approval_callback = None
    ctx.chat_append_callback = None
    ctx.send_cancellation = None
    edited = "edited paris bistro"
    written: dict[str, str] = {}

    def _write(_ctx, _path, unique_key, result_text, *_args, **_kwargs):
        written["key"] = unique_key
        written["text"] = result_text
        return {}

    with (
        patch("plugin.chatbot.web_research._run_deep_web_research", return_value=("REPORT", edited)),
        patch("plugin.chatbot.web_research._write_research_cache", side_effect=_write),
        patch("plugin.chatbot.web_research.resolve_research_locale", return_value=("en_US", "english")),
        patch("plugin.framework.config.user_config_dir", return_value=str(tmp_path)),
        patch("plugin.framework.config.get_api_config", return_value={}),
        patch("plugin.framework.config.get_config", side_effect=_tool_execute_get_config),
        patch("plugin.framework.client.llm_client.LlmClient"),
        patch("plugin.chatbot.smol_agent.WriterAgentSmolModel"),
    ):
        out = tool.execute(ctx, query="paris restaurants", deep=True)

    assert out["result"] == "REPORT"
    assert written["key"] == _cache_key_inputs(edited, snowball_lang="english")[0]
    assert written["key"] != _cache_key_inputs("paris restaurants", snowball_lang="english")[0]


def test_assess_research_coverage_parses_score():
    def llm(_msgs, _max):
        return '{"score": 8, "knowledge_gaps": [], "suggested_queries": [], "stop": true}'

    out = assess_research_coverage(llm, "topic", ["finding"], {}, quality_threshold=7)
    assert out["score"] == 8.0
    assert out["stop"] is True

def test_assess_research_coverage_most_recent_40():
    def llm(msgs, _max):
        # We need a proper JSON dump since replace fails on newlines
        import json
        return json.dumps({"score": 8, "knowledge_gaps": [], "suggested_queries": [], "stop": True, "reasoning": msgs[1]["content"]})

    learnings = [f"Item {i}" for i in range(50)]
    out = assess_research_coverage(llm, "topic", learnings, {}, quality_threshold=7)
    reasoning = out.get("reasoning", "")
    assert "Item 0" not in reasoning
    assert "Item 9" not in reasoning
    assert "Item 10" in reasoning
    assert "Item 49" in reasoning

def test_merge_branch_results_duplicate_learnings():
    from plugin.chatbot.web_research_deep import _merge_branch_results, _ResearchAccumulator
    acc = _ResearchAccumulator()

    branch1 = {"learnings": ["Alpha"], "citations": {"Alpha": ["url1"]}, "context": "", "sources": []}
    branch2 = {"learnings": ["Alpha"], "citations": {"Alpha": ["url2"]}, "context": "", "sources": []}

    _merge_branch_results(acc, branch1)
    _merge_branch_results(acc, branch2)

    assert acc.learnings == ["Alpha", "Alpha"]
    assert acc.citations["Alpha"] == ["url1", "url2"]


def _frozen_clock_stamp():
    from datetime import datetime, timezone

    frozen = datetime(2026, 8, 24, 19, 14, 5, tzinfo=timezone.utc)
    return frozen, frozen.strftime("%A, %Y-%m-%d %H:%M:%S")


def test_generate_search_queries_includes_local_clock_stamp():
    from plugin.chatbot.web_research_deep import generate_search_queries

    captured: dict[str, str] = {}

    def fake_llm(messages, max_tokens):
        captured["user"] = messages[-1]["content"]
        return '[{"query": "q1", "researchGoal": "g1"}, {"query": "q2", "researchGoal": "g2"}]'

    frozen, stamp = _frozen_clock_stamp()
    with patch("plugin.chatbot.web_research_deep.now_aware", return_value=frozen):
        out = generate_search_queries(fake_llm, "some topic", 2)

    assert len(out) == 2
    assert stamp in captured["user"]


def _deep_preview_params(approval_callback):
    from plugin.chatbot.web_research import WebAgentRunParams

    api = MagicMock()
    api.config = {}
    api.ctx = object()
    model = MagicMock()
    model.api = api
    model.max_tokens = 32
    return WebAgentRunParams(
        smol_model=model,
        max_steps=4,
        cache_path=None,
        cache_max_mb=0,
        cache_max_age_days=30,
        browser=None,
        status_callback=None,
        append_thinking_callback=None,
        approval_callback=approval_callback,
        chat_append_callback=None,
        outer_query="topic",
        cancel=SendCancellation(),
    )


def test_deep_preview_reject_stops_the_run():
    from plugin.chatbot.web_research import _run_deep_web_research

    for decision in (False, (False, None)):
        params = _deep_preview_params(lambda q, tool, args, decision=decision: decision)
        with patch("plugin.contrib.smolagents.default_tools.DuckDuckGoSearchTool") as ddg, \
             patch("plugin.chatbot.web_research_deep.run_deep_research", return_value="report") as run_deep, \
             patch("plugin.framework.config.get_config", return_value=1):
            out = _run_deep_web_research(MagicMock(), "topic", params)
        answer, used_query = out
        assert isinstance(answer, dict)
        assert answer.get("code") == "USER_STOPPED"
        assert used_query == "topic"
        ddg.assert_not_called()
        run_deep.assert_not_called()


def test_deep_preview_approval_uses_edited_query():
    from plugin.chatbot.web_research import _run_deep_web_research

    def approval(query, tool, args):
        assert tool == "web_search"
        assert query == "topic"
        return True, "edited topic"

    params = _deep_preview_params(approval)
    captured: dict[str, object] = {}

    def _capture_agent(_ctx, _query, _history, sub_params, research_goal=None):
        captured["approval"] = sub_params.approval_callback
        return "sub"

    with patch("plugin.contrib.smolagents.default_tools.DuckDuckGoSearchTool") as ddg, \
         patch("plugin.chatbot.web_research_deep.run_deep_research", return_value="report") as run_deep, \
         patch("plugin.framework.config.get_config", return_value=1), \
         patch("plugin.framework.client.llm_client.LlmClient", return_value=MagicMock()), \
         patch("plugin.chatbot.smol_agent.WriterAgentSmolModel", return_value=MagicMock()), \
         patch("plugin.chatbot.web_research._run_web_agent", side_effect=_capture_agent):
        ddg.return_value.forward.return_value = "snippet text"
        out = _run_deep_web_research(MagicMock(), "topic", params)
        run_sub, _chat, _cleanup = run_deep.call_args.kwargs["worker_factory"]()
        run_sub("q", "goal")
    answer, used_query = out
    assert answer == "report"
    assert used_query == "edited topic"
    ddg.return_value.forward.assert_called_once_with("edited topic")
    assert run_deep.call_args.args[0] == "edited topic"
    assert run_deep.call_args.kwargs["initial_search_snippet"] == "snippet text"
    assert captured["approval"] is None


def test_deep_preview_search_honours_stop():
    from plugin.chatbot.web_research import _run_deep_web_research

    params = _deep_preview_params(None)
    params.cancel.cancel()
    with patch("plugin.chatbot.web_research_deep.run_deep_research", return_value="report") as run_deep, \
         patch("plugin.framework.config.get_config", return_value=1), \
         patch("plugin.framework.client.llm_client.LlmClient", return_value=MagicMock()), \
         patch("plugin.chatbot.smol_agent.WriterAgentSmolModel", return_value=MagicMock()), \
         patch("http.client.HTTPSConnection") as https_conn:
        out = _run_deep_web_research(MagicMock(), "topic", params)
    assert out == ("report", "topic")
    https_conn.assert_not_called()
    assert run_deep.call_args.kwargs["initial_search_snippet"] == ""


class _RecordingClient:
    instances: list["_RecordingClient"] = []

    def __init__(self, config, ctx, cancel=None):
        self.config = config
        self.ctx = ctx
        self.cancel = cancel
        self._owned = SendCancellation()
        self.kinds: list[str] = []
        self.saw_cancel = False
        _RecordingClient.instances.append(self)

    def stop(self):
        self._owned.cancel()

    def stopped(self) -> bool:
        return self._owned.is_cancelled()

    def chat_completion_sync(self, messages, max_tokens=512, **kwargs):
        self.saw_cancel = "cancel" in kwargs
        combined = "\n".join(str(m.get("content") or "") for m in messages)
        if "extract key learnings" in combined:
            self.kinds.append("extract")
            if _RecordingClient.extract_raises:
                raise ToolExecutionError("Web search stopped by user.", code="USER_STOPPED")
            return '{"learnings": [{"insight": "Finding X", "sourceUrl": "https://a.test"}], "followUpQuestions": []}'
        if "plain-text research report" in combined or "Collected evidence" in combined:
            self.kinds.append("synth")
            if _RecordingClient.synth_raises:
                raise ToolExecutionError("Web search stopped by user.", code="USER_STOPPED")
            return "Final synthesized report."
        if "search queries" in combined and "JSON array" in combined:
            self.kinds.append("queries")
            return '[{"query": "sub one", "researchGoal": "goal one"}]'
        if "evaluate whether web research" in combined or "Quality threshold" in combined:
            self.kinds.append("assess")
            return '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": true}'
        self.kinds.append("other")
        return "{}"


_RecordingClient.extract_raises = False
_RecordingClient.synth_raises = False


def _execute_deep_with_recording_client(tmp_path, *, extract_raises: bool, synth_raises: bool):
    from plugin.chatbot.web_research import WebResearchTool
    from plugin.tests.testing_utils import MockContext

    _RecordingClient.instances = []
    _RecordingClient.extract_raises = extract_raises
    _RecordingClient.synth_raises = synth_raises
    ctx = MagicMock()
    ctx.ctx = MockContext()
    ctx.doc = None
    ctx.status_callback = None
    ctx.append_thinking_callback = None
    ctx.approval_callback = None
    ctx.chat_append_callback = None

    scope = SendCancellation()
    ctx.send_cancellation = scope

    def _cfg_int(key):
        if key == "chatbot.web_cache_validity_days":
            return 30
        if "breadth" in key:
            return 1
        if key == "chatbot.web_cache_max_mb":
            return 50
        if "max_rounds" in key:
            return 1
        if "sub_agent" in key:
            return 0
        return 8

    with patch("plugin.framework.config.user_config_dir", return_value=str(tmp_path)), \
         patch("plugin.framework.config.get_config", side_effect=_research_config_side_effect(_cfg_int)), \
         patch("plugin.framework.config.get_api_config", return_value={"model": "test-model"}), \
         patch("plugin.chatbot.web_research.resolve_research_locale", return_value=("en_US", "english")), \
         patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=False), \
         patch("plugin.framework.client.llm_client.LlmClient", _RecordingClient), \
         patch("plugin.chatbot.smol_agent.LlmClient", _RecordingClient), \
         patch("plugin.chatbot.web_research._run_web_agent", return_value="sub context"), \
         patch("plugin.contrib.smolagents.default_tools.DuckDuckGoSearchTool") as ddg:
        ddg.return_value.forward.return_value = "preview"
        result = WebResearchTool().execute(ctx, query="Execute a new search query", deep=True)
    return result, scope


def test_user_stopped_during_sub_query_or_synthesis_is_not_cached(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_get, _web_cache_list_keys

    db_file = str(tmp_path / "writeragent_web_cache.db")
    for extract_raises, synth_raises in ((True, False), (False, True)):
        result, scope = _execute_deep_with_recording_client(tmp_path, extract_raises=extract_raises, synth_raises=synth_raises)
        assert result.get("status") == "error"
        assert result.get("code") == "USER_STOPPED"
        assert "Finding X" not in str(result.get("result") or "")
        assert "automatic synthesis" not in str(result.get("message") or "").lower()
        assert _web_cache_list_keys(db_file, "research", 30) == []
        assert _web_cache_get(db_file, "research", "deep|english|execute", max_age_days=30) is None
        assert _web_cache_get(db_file, "research", "english|execute", max_age_days=30) is None

        instances = _RecordingClient.instances
        assert len(instances) >= 2
        parent = instances[0]
        workers = instances[1:]
        assert parent.cancel is scope
        assert all(worker.cancel is scope for worker in workers)
        assert all(worker.config is parent.config for worker in workers)
        assert "extract" not in parent.kinds
        assert any("extract" in worker.kinds for worker in workers)
        assert parent.saw_cancel
        if synth_raises:
            assert "synth" in parent.kinds
        else:
            assert "synth" not in parent.kinds
            assert all("synth" not in worker.kinds for worker in workers)


@pytest.mark.parametrize("finish_reason", ("length", "content_filter"))
def test_deep_research_cut_off_synthesis_is_marked_and_not_cached(tmp_path, finish_reason):
    from plugin.chatbot.web_research import WebResearchTool
    from plugin.contrib.smolagents.default_tools import _web_cache_list_keys
    from plugin.framework.client.llm_client import LlmClient
    from plugin.tests.testing_utils import MockContext

    partial_report = "Full report: the first half"

    class _CutOffSynthClient(LlmClient):
        def __init__(self, config, ctx=None, cancel=None):
            self.config = config
            self.ctx = ctx
            self._cancel = cancel

        def stop(self):
            pass

        def _stop_latched(self, cancel=None):
            return False

        def request_with_tools(self, messages, max_tokens=512, **kwargs):
            combined = "\n".join(str(m.get("content") or "") for m in messages)
            if "extract key learnings" in combined:
                return {"content": '{"learnings": [{"insight": "Finding X", "sourceUrl": "https://a.test"}], "followUpQuestions": []}', "finish_reason": "stop"}
            if "plain-text research report" in combined or "Collected evidence" in combined:
                return {"content": partial_report, "finish_reason": finish_reason}
            if "search queries" in combined and "JSON array" in combined:
                return {"content": '[{"query": "sub one", "researchGoal": "goal one"}]', "finish_reason": "stop"}
            if "evaluate whether web research" in combined or "Quality threshold" in combined:
                return {"content": '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": true}', "finish_reason": "stop"}
            return {"content": "{}", "finish_reason": "stop"}

    ctx = MagicMock()
    ctx.ctx = MockContext()
    ctx.doc = None
    ctx.doc_type = "writer"
    ctx.status_callback = None
    ctx.append_thinking_callback = None
    ctx.approval_callback = None
    ctx.chat_append_callback = None
    ctx.send_cancellation = None

    def _cfg_int(key):
        if key == "chatbot.web_cache_validity_days":
            return 30
        if "breadth" in key:
            return 1
        if "max_rounds" in key:
            return 1
        if "sub_agent" in key:
            return 0
        return 8

    with patch("plugin.framework.config.user_config_dir", return_value=str(tmp_path)), \
         patch("plugin.framework.config.get_config", side_effect=_research_config_side_effect(_cfg_int)), \
         patch("plugin.framework.config.get_api_config", return_value={"model": "test-model"}), \
         patch("plugin.chatbot.web_research.resolve_research_locale", return_value=("en_US", "english")), \
         patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=False), \
         patch("plugin.framework.client.llm_client.LlmClient", _CutOffSynthClient), \
         patch("plugin.chatbot.smol_agent.LlmClient", _CutOffSynthClient), \
         patch("plugin.chatbot.web_research._run_web_agent", return_value="sub context"), \
         patch("plugin.contrib.smolagents.default_tools.DuckDuckGoSearchTool") as ddg:
        ddg.return_value.forward.return_value = "preview"
        result = WebResearchTool().execute(ctx, query="quantum entanglement research", deep=True)

    assert result["status"] == "ok"
    assert partial_report in result["result"]
    assert len(result["result"]) > len(partial_report)
    assert "cacheable" not in result
    db_file = str(tmp_path / "writeragent_web_cache.db")
    assert _web_cache_list_keys(db_file, "research", 30) == []


def test_deep_research_cut_off_sub_report_reaches_synthesis():
    from plugin.chatbot.web_research import WebAgentRunParams, _run_web_agent
    from plugin.contrib.smolagents.models import ChatMessage, MessageRole, Model

    sub_text = "Long evidence-rich report with https://x.y facts, cut he"
    synth_prompts: list[str] = []

    class _CutOffModel(Model):
        def __init__(self) -> None:
            super().__init__()
            self.api = MagicMock()

        def generate(self, messages, stop_sequences=None, response_format=None, tools_to_call_from=None, **kwargs):
            return ChatMessage(role=MessageRole.ASSISTANT, content=sub_text, finish_reason="length")

    def _run_sub(sub_query: str, research_goal: str):
        params = WebAgentRunParams(
            smol_model=_CutOffModel(),
            max_steps=2,
            cache_path=None,
            cache_max_mb=0,
            cache_max_age_days=30,
            browser=None,
            status_callback=None,
            append_thinking_callback=None,
            approval_callback=None,
            chat_append_callback=None,
            outer_query=sub_query,
        )
        return _run_web_agent(MagicMock(), sub_query, None, params, research_goal=research_goal)

    def _llm_chat(messages, _max=0):
        combined = "\n".join(str(m.get("content") or "") for m in messages)
        if "search queries" in combined and "JSON array" in combined:
            return '[{"query": "sub one", "researchGoal": "goal one"}]'
        if "extract key learnings" in combined:
            return '{"learnings": [], "followUpQuestions": []}'
        if "evaluate whether web research" in combined or "Quality threshold" in combined:
            return '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": true}'
        if "plain-text research report" in combined or "Collected evidence" in combined:
            synth_prompts.append(combined)
            return "Synthesized final report."
        return "{}"

    result = run_deep_research(
        "topic",
        llm_chat=_llm_chat,
        worker_factory=lambda: (_run_sub, _llm_chat, lambda: None),
        stop_checker=None,
        status_callback=None,
        breadth=1,
        max_rounds=1,
        concurrency=1,
        plain_text_format="plain text",
    )

    assert result == "Synthesized final report."
    assert len(synth_prompts) == 1
    assert sub_text in synth_prompts[0]


def test_deep_research_blank_synthesis_returns_collected_notes_uncached():
    def _llm_chat(messages, _max=0):
        combined = "\n".join(str(m.get("content") or "") for m in messages)
        if "search queries" in combined and "JSON array" in combined:
            return '[{"query": "sub one", "researchGoal": "goal one"}]'
        if "extract key learnings" in combined:
            return '{"learnings": [{"insight": "Finding X", "sourceUrl": "https://a.test"}], "followUpQuestions": []}'
        if "evaluate whether web research" in combined or "Quality threshold" in combined:
            return '{"score": 9, "knowledge_gaps": [], "suggested_queries": [], "stop": true}'
        if "plain-text research report" in combined or "Collected evidence" in combined:
            return "   "
        return "{}"

    result = run_deep_research(
        "topic",
        llm_chat=_llm_chat,
        worker_factory=lambda: (lambda _q, _g: "evidence text", _llm_chat, lambda: None),
        stop_checker=None,
        status_callback=None,
        breadth=1,
        max_rounds=1,
        concurrency=1,
        plain_text_format="plain text",
    )

    assert isinstance(result, dict)
    assert result["status"] == "ok"
    assert result["cacheable"] is False
    assert "Finding X" in result["result"]


def test_coerce_agent_result():
    assert _coerce_agent_result("text") == "text"
    assert _coerce_agent_result({"status": "ok", "result": "x"}) == "x"
    assert _coerce_agent_result({"result": 3}) == "3"
    assert _coerce_agent_result(None) == ""

    with pytest.raises(ToolExecutionError) as exc_info:
        _coerce_agent_result({"status": "error", "code": "USER_STOPPED", "message": "stopped"})
    assert exc_info.value.code == "USER_STOPPED"

    with pytest.raises(ToolExecutionError):
        _coerce_agent_result({"unexpected": 1})


def test_process_one_sub_query_extracts_unique_urls_from_context():
    branch = _process_one_sub_query(
        {"query": "links", "researchGoal": "links"},
        run_web_agent=lambda _query, _goal: "see https://a.test/1 and https://b.test/2 and https://a.test/1",
        llm_chat=lambda _messages, _max=0: '{"learnings": []}',
        stop_checker=None,
        acc=_ResearchAccumulator(),
        progress=ResearchProgress(max_sub_queries=3),
        status_callback=None,
    )
    assert branch is not None
    assert branch["sources"] == [
        "https://a.test/1",
        "https://b.test/2",
    ]


def test_parse_assessment_response_prose_fallback():
    assert parse_assessment_response("not json at all") == {
        "score": 0.0,
        "knowledge_gaps": [],
        "suggested_queries": [],
        "stop": False,
        "reasoning": "",
    }


def _alive_deep_threads():
    return [thread for thread in threading.enumerate() if thread.name.startswith("deep-research") and thread.is_alive()]


def _run_parallel(queries, run_web_agent, stop_checker, *, concurrency, llm_chat=None):
    if llm_chat is None:
        def llm_chat(_messages, _max_tokens):
            raise AssertionError("extraction started")

    return _run_sub_queries_parallel(
        queries,
        worker_factory=lambda: (run_web_agent, llm_chat, lambda: None),
        stop_checker=stop_checker,
        acc=_ResearchAccumulator(),
        concurrency=concurrency,
        progress=ResearchProgress(max_sub_queries=5),
        status_callback=None,
    )


def test_stop_cancels_sub_query_that_has_not_started():
    calls = []
    stop = {"on": False}

    def run_web_agent(query, _goal):
        calls.append(query)
        stop["on"] = True
        return "context"

    with pytest.raises(ToolExecutionError) as exc_info:
        _run_parallel(
            [{"query": "q1", "researchGoal": "g1"}, {"query": "q2", "researchGoal": "g2"}],
            run_web_agent,
            lambda: stop["on"],
            concurrency=1,
        )
    assert exc_info.value.code == "USER_STOPPED"
    assert calls == ["q1"]
    assert _alive_deep_threads() == []


def test_stop_loop_returns_promptly_when_checker_flips(monkeypatch):
    monkeypatch.setattr("plugin.chatbot.web_research_deep._STOP_POOL_JOIN_SEC", 0.2)

    started = threading.Event()
    release = threading.Event()
    stop = {"on": False}
    errors: list[ToolExecutionError] = []

    def slow_web_agent(query, _g):
        started.set()
        release.wait(timeout=3.0)
        return "Slow"

    def worker_thread():
        try:
            _run_parallel(
                [{"query": "q1", "researchGoal": "g1"}],
                slow_web_agent,
                lambda: {"code": "USER_STOPPED", "status": "error"} if stop["on"] else None,
                concurrency=1,
            )
        except ToolExecutionError as exc:
            errors.append(exc)

    t = threading.Thread(target=worker_thread)
    t.start()

    started.wait(timeout=2.0)
    stop["on"] = True

    t.join(timeout=2.0)

    try:
        assert not t.is_alive(), "Run loop did not exit promptly"
        assert len(errors) == 1
        assert errors[0].code == "USER_STOPPED"
    finally:
        # Release the worker so it exits immediately, then reap any remaining deep-research threads.
        release.set()
        for thread in _alive_deep_threads():
            thread.join(timeout=2)
    assert _alive_deep_threads() == []


def test_stop_joins_the_running_pool_worker():
    """A sibling already inside run_web_agent must finish before Stop returns.

    The parent leaves the wait loop when the first future completes after
    Stop. cancel_futures does not stop that sibling. It sleeps, then
    returns because it sees the same checker. The join waits for that.
    """
    entered = threading.Event()
    stop = {"on": False}
    finished = {"q2": False}

    def run_web_agent(query, _goal):
        if query == "q2":
            entered.set()
            while not stop["on"]:
                time.sleep(0.01)
            time.sleep(0.35)
            finished["q2"] = True
            return "ctx2"
        assert entered.wait(timeout=2)
        stop["on"] = True
        return "ctx1"

    with pytest.raises(ToolExecutionError) as exc_info:
        _run_parallel(
            [{"query": "q1", "researchGoal": "g1"}, {"query": "q2", "researchGoal": "g2"}],
            run_web_agent,
            lambda: {"code": "USER_STOPPED", "status": "error"} if stop["on"] else None,
            concurrency=2,
        )
    assert exc_info.value.code == "USER_STOPPED"
    assert finished["q2"] is True
    assert _alive_deep_threads() == []


def test_stop_join_is_bounded_when_a_worker_ignores_the_checker(monkeypatch):
    """A worker stuck in HTTP must not hold Stop for the full request.

    The function returns while that thread is still alive. The test then
    releases it so the non-daemon pool thread does not outlive the process.
    """
    monkeypatch.setattr("plugin.chatbot.web_research_deep._STOP_POOL_JOIN_SEC", 0.2)
    entered = threading.Event()
    release = threading.Event()
    stop = {"on": False}

    def run_web_agent(query, _goal):
        if query == "stuck":
            entered.set()
            release.wait(timeout=3)
            return "late"
        assert entered.wait(timeout=2)
        stop["on"] = True
        return "fast"

    try:
        with pytest.raises(ToolExecutionError) as exc_info:
            _run_parallel(
                [{"query": "fast", "researchGoal": "g1"}, {"query": "stuck", "researchGoal": "g2"}],
                run_web_agent,
                lambda: stop["on"],
                concurrency=2,
            )
        alive = _alive_deep_threads()
        assert exc_info.value.code == "USER_STOPPED"
        assert alive
    finally:
        release.set()
        for thread in _alive_deep_threads():
            thread.join(timeout=2)
    assert _alive_deep_threads() == []


def test_deep_workers_share_the_run_page_store():
    from plugin.chatbot.web_research import WebAgentRunParams, _run_deep_web_research

    parent_client = MagicMock()
    parent_client.config = MagicMock()
    parent_client.ctx = MagicMock()
    smol_model = MagicMock()
    smol_model.api = parent_client
    smol_model.max_tokens = 2048

    agent_params = WebAgentRunParams(
        smol_model=smol_model,
        max_steps=6,
        cache_path=None,
        cache_max_mb=0,
        cache_max_age_days=30,
        browser=None,
        status_callback=None,
        append_thinking_callback=None,
        approval_callback=None,
        chat_append_callback=None,
        outer_query="topic",
    )

    captured_factory = []
    captured_params = []

    def fake_run_deep(*args, worker_factory=None, **kwargs):
        captured_factory.append(worker_factory)
        run_worker = worker_factory()[0]
        run_worker("q", "g")
        return "synthesized"

    def fake_run_web_agent(ctx, query, history, params, *, research_goal=None):
        captured_params.append(params)
        return "sub-report"

    with patch("plugin.chatbot.web_research_deep.run_deep_research", side_effect=fake_run_deep), \
         patch("plugin.chatbot.smol_agent.create_smol_model", return_value=MagicMock()), \
         patch("plugin.chatbot.web_research._run_web_agent", side_effect=fake_run_web_agent):
        _run_deep_web_research(MagicMock(), "topic", agent_params)

    assert len(captured_factory) == 1
    assert len(captured_params) == 1
    assert captured_params[0].pages is agent_params.pages
