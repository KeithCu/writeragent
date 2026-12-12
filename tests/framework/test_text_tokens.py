# WriterAgent - pure-string tokenisation helpers

from plugin.framework.text_tokens import raw_tokens


def test_raw_tokens_lowercases_deaccents_and_filters_short_tokens():
    assert raw_tokens("Café a, B! São-Paulo 1") == ["cafe", "sao", "paulo"]
