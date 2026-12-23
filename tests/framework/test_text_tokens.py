# WriterAgent - pure-string tokenisation helpers

from plugin.framework.text_tokens import raw_tokens, utf16_units


def test_raw_tokens_lowercases_deaccents_and_filters_short_tokens():
    assert raw_tokens("Café a, B! São-Paulo 1") == ["cafe", "sao", "paulo"]


def test_utf16_units_counts_surrogate_pairs_as_two():
    assert utf16_units("") == 0
    assert utf16_units("Café") == 4
    assert utf16_units("a\U0001F600b") == 4
