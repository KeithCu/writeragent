from plugin.framework.constants import CHAT_DOCUMENT_TRUNCATED_MARKER, truncate_chat_context


def test_truncate_chat_context():
    # Short string returned unchanged
    assert truncate_chat_context("hello world", 50) == "hello world"

    # Truncated string
    assert truncate_chat_context("hello world", 5) == "hello" + CHAT_DOCUMENT_TRUNCATED_MARKER

    # bool limit -> empty prefix plus marker
    assert truncate_chat_context("hello world", True) == CHAT_DOCUMENT_TRUNCATED_MARKER
    assert truncate_chat_context("hello world", False) == CHAT_DOCUMENT_TRUNCATED_MARKER

    # Negative limit -> empty prefix plus marker
    assert truncate_chat_context("hello world", -5) == CHAT_DOCUMENT_TRUNCATED_MARKER

    # Non-int limit -> empty prefix plus marker
    assert truncate_chat_context("hello world", "50") == CHAT_DOCUMENT_TRUNCATED_MARKER
