# WriterAgent tests
from plugin.chatbot.chat_session import ChatSession
from plugin.chatbot.web_research_chat import (
    display_name_for_path_or_name,
    document_open_step_chat_text,
    format_sub_agent_conversation_history,
    web_research_cache_chat_text,
)
import pytest


def test_format_sub_agent_history_empty_session():
    session = ChatSession(system_prompt="Observe web search.")
    assert format_sub_agent_conversation_history(session) == ""


def test_format_sub_agent_history_excludes_current_query():
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "user", "content": "follow up question"})
    assert format_sub_agent_conversation_history(session, current_query="follow up question") == ""


def test_format_sub_agent_history_includes_prior_turns_excludes_current():
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "user", "content": "price of inception mercury 2?"})
    session.messages.append({"role": "assistant", "content": "about $500"})
    session.messages.append({"role": "user", "content": "you said that earlier"})
    history = format_sub_agent_conversation_history(session, current_query="you said that earlier")
    assert "price of inception mercury 2?" in history
    assert "about $500" in history
    assert "you said that earlier" not in history


def test_format_sub_agent_history_skips_system_and_tool():
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "tool", "tool_call_id": "x", "content": "result"})
    session.messages.append({"role": "user", "content": "hello"})
    history = format_sub_agent_conversation_history(session, current_query="hello")
    assert "result" not in history
    assert history == ""


def test_format_sub_agent_history_strips_html():
    session = ChatSession(system_prompt="Observe")
    session.messages.append({"role": "user", "content": "hello <strong>bold</strong>"})
    session.messages.append({"role": "assistant", "content": "how <em>are</em> you?"})
    history = format_sub_agent_conversation_history(session)
    assert "<strong>" not in history
    assert "bold" in history
    assert "<em>" not in history
    assert "are" in history


def test_format_sub_agent_history_ignores_whitespace_when_skipping_current_query():
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "user", "content": "  follow up\tquestion "})
    assert format_sub_agent_conversation_history(session, current_query="follow up question") == ""


def test_format_sub_agent_history_prefixes_assistant_turns():
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "user", "content": "q"})
    session.messages.append({"role": "assistant", "content": "a"})
    assert format_sub_agent_conversation_history(session) == "User: q\n\nAssistant: a"


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("/tmp/Budget_2026.ods", "Budget_2026.ods", id="test_display_name_uses_basename_for_absolute_path"),
        pytest.param("Budget.ods", "Budget.ods", id="test_display_name_keeps_relative_name"),
    ],
)
def test_display_name_uses_basename_for_absolute_path(value, expected):
    assert display_name_for_path_or_name(value) == expected

def test_step_zero_tool_and_preview_only():
    q = "/tmp/Budget_2026.ods"
    text = document_open_step_chat_text(q)
    assert "Tool: research_delegate_read" in text
    assert "Budget_2026.ods" in text
    assert "read-only" in text.lower()
    assert "[Document research]" not in text
    assert "[Additional document research]" not in text


@pytest.mark.parametrize(
    "value, expected_fragment",
    [
        pytest.param(None, "Opening '' for read-only access.", id="none"),
        pytest.param("", "Opening '' for read-only access.", id="empty_string"),
        pytest.param(42, "Opening '42' for read-only access.", id="non_string"),
    ],
)
def test_document_open_step_chat_text_normalizes_missing_and_non_string(value: object, expected_fragment: str) -> None:
    text = document_open_step_chat_text(value)
    assert "Tool: research_delegate_read" in text
    assert expected_fragment in text


def test_web_research_cache_chat_text_malformed_score():
    fuzzy_block = web_research_cache_chat_text({
        "research_cache_event": "hit_fuzzy",
        "research_cache_key": "elevator space",
        "research_cache_matched_key": "english|elevator physics",
        "research_cache_jaccard": "high",
    })
    assert "fuzzy" in fuzzy_block.lower()
    assert "0%" in fuzzy_block
    assert "elevator space" in fuzzy_block

    embed_block = web_research_cache_chat_text({
        "research_cache_event": "hit_embedding",
        "research_cache_key": "elevator space",
        "research_cache_matched_key": "english|elevator physics",
        "research_cache_similarity": None,
    })
    assert "embedding" in embed_block.lower()
    assert "0%" in embed_block
    assert "elevator space" in embed_block


def test_web_research_cache_chat_text_unknown_event_is_silent():
    assert web_research_cache_chat_text({
        "research_cache_event": "bogus",
        "research_cache_key": "k",
    }) == ""


def test_web_research_cache_chat_text_missing_event_is_saved():
    block = web_research_cache_chat_text({"research_cache_key": "k"})
    assert "Research cache saved" in block


def test_web_search_engine_step_chat_text():
    from plugin.chatbot.web_research_chat import web_search_engine_step_chat_text

    q = "best pizza test"
    text = web_search_engine_step_chat_text(q)
    assert "Tool: web_search" in text
    assert "best pizza test" in text
    assert "[Web search]" not in text
    assert "[Additional web search]" not in text
    assert "approval required" not in text.lower()


def test_web_search_engine_step_chat_text_commons_shows_rewritten_query():
    from plugin.chatbot.web_research_chat import web_search_engine_step_chat_text

    q = 'site:commons.wikimedia.org "PC Koubou" OR "PC工房" jpg'
    text = web_search_engine_step_chat_text(q)
    assert "Tool: web_search" in text
    assert '"PC Koubou" OR "PC工房"' in text
    assert "site:commons.wikimedia.org" not in text


def test_web_research_cache_chat_text_hit_and_saved():
    assert web_research_cache_chat_text({}) == ""
    hit = web_research_cache_chat_text({
        "research_cache_event": "hit",
        "research_cache_key": "heights madison pizza",
    })
    assert "Research cache hit" in hit
    assert "heights madison pizza" in hit
    saved = web_research_cache_chat_text({
        "research_cache_event": "saved",
        "research_cache_key": "execute",
    })
    assert "Research cache saved" in saved
    assert "execute" in saved


@pytest.mark.parametrize(
    "value, value_2, value_3, value_4, value_5, value_6",
    [
        pytest.param("research_cache_jaccard", "hit_fuzzy", "english|elevator physics", 0.65, "fuzzy", "65%", id="test_web_research_cache_chat_text_fuzzy_hit"),
        pytest.param("research_cache_similarity", "hit_embedding", "english|space elevator physics", 0.82, "embedding", "82%", id="test_web_research_cache_chat_text_embedding_hit"),
    ],
)
def test_web_research_cache_chat_text_fuzzy_hit(value, value_2, value_3, value_4, value_5, value_6):
    block = web_research_cache_chat_text({
        "research_cache_event": value_2,
        "research_cache_key": "elevator space",
        "research_cache_matched_key": value_3,
        "research_cache_lang": "english",
        value: value_4,
    })
    assert value_5 in block.lower()
    assert value_6 in block
    assert "elevator space" in block
