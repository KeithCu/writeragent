# WriterAgent - stop word coverage for Snowball languages

from plugin.framework.grammar_rule_ids import ISO_TO_SNOWBALL
from plugin.writer.locale.stop_words import STOP_WORDS, raw_tokens, stop_words_for_snowball


def test_stop_words_cover_iso_to_snowball_languages():
    snowball_langs = set(ISO_TO_SNOWBALL.values())
    assert snowball_langs <= set(STOP_WORDS.keys())


def test_unknown_snowball_lang_returns_empty_fallback():
    assert stop_words_for_snowball("klingon") == frozenset()


def test_raw_tokens_lowercases_deaccents_and_filters_short_tokens():
    assert raw_tokens("Café a, B! São-Paulo 1") == ["cafe", "sao", "paulo"]
