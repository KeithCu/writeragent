# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for grammar worker LLM orchestration."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any
import pytest
from unittest.mock import MagicMock, patch

import plugin.writer.locale.grammar_worker as grammar_worker
from plugin.writer.locale.grammar_worker import (
    _detect_lang_instruction,
    _detected_target_bcp47,
    GrammarWorkerContext,
    call_grammar_llm,
    detect_languages_for_chunk,
    language_detect_llm_sync,
    process_grammar_results,
    run_grammar_check,
    run_llm_and_cache_batch,
)
from plugin.writer.locale.grammar_proofread_text import NormalizedProofError
from plugin.writer.locale.grammar_work_queue import GrammarWorkItem, GrammarWorkQueue


def _item(
    text: str = "They is here.",
    *,
    doc_id: str = "d1",
    seq: int = 1,
    inflight_key: str = "k1",
    grammar_bcp47: str = "en-US",
    partial_sentence: bool = False,
    original_bcp47: str = "",
    provider: str = "",
    checker_identity: str = "",
) -> GrammarWorkItem:
    return GrammarWorkItem(
        ctx=MagicMock(),
        text=text,
        grammar_bcp47=grammar_bcp47,
        partial_sentence=partial_sentence,
        doc_id=doc_id,
        inflight_key=inflight_key,
        enqueue_seq=seq,
        original_bcp47=original_bcp47,
        provider=provider,
        checker_identity=checker_identity,
    )


@pytest.fixture(autouse=True)
def _reset_grammar_client_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grammar_worker, "_grammar_worker_tls", threading.local())


def _ec(client: MagicMock | None = None, *, detect_lang_mode: str = "llm",
        gq: GrammarWorkQueue | None = None) -> GrammarWorkerContext:
    return GrammarWorkerContext(ctx=MagicMock(), client=client or MagicMock(),
                                gq=gq if gq is not None else GrammarWorkQueue(), model="test-model",
                                grammar_bcp47="en-US", max_tok=512, detect_lang_mode=detect_lang_mode,
                                spec=None)


def test_detect_lang_instruction_french_only_no_en_us() -> None:
    item = _item("Bonjour le monde.", doc_id="doc-fr", grammar_bcp47="fr-FR")
    instr = _detect_lang_instruction([(item, "Bonjour le monde.")])
    assert "fr-FR" in instr
    assert "en-US" not in instr


def test_call_grammar_llm_single() -> None:
    client = MagicMock()
    client.chat_completion_sync.return_value = '{"errors": []}'
    item = _item()
    ec = _ec(client)
    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_worker.collect_ignored_reasons", return_value=set()):
        results, _elapsed = call_grammar_llm([(item, item.text)], "en-US", ec)
    assert len(results) == 1
    args, kwargs = client.chat_completion_sync.call_args
    assert args[0][1]["content"] == item.text


def test_call_grammar_llm_batch() -> None:
    client = MagicMock()
    client.chat_completion_sync.return_value = '{"results": [{"errors": []}, {"errors": []}]}'
    a, b = _item("A."), _item("B.")
    ec = _ec(client)
    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_worker.collect_ignored_reasons", return_value=set()):
        results, _ = call_grammar_llm([(a, a.text), (b, b.text)], "en-US", ec)
    assert len(results) == 2
    args, kwargs = client.chat_completion_sync.call_args
    assert "1. A.\n2. B." in args[0][1]["content"]
    assert kwargs.get("max_tokens") == ec.max_tok


def test_call_grammar_llm_passes_minimal_reasoning() -> None:
    client = MagicMock()
    client.chat_completion_sync.return_value = '{"errors": []}'
    item = _item()
    ec = _ec(client)
    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_worker.collect_ignored_reasons", return_value=set()):
        call_grammar_llm([(item, item.text)], "en-US", ec)
    _, kwargs = client.chat_completion_sync.call_args
    assert kwargs.get("chat_extra") == {"reasoning": {"effort": "minimal"}}


def test_call_grammar_llm_empty_single_returns_clean_result() -> None:
    client = MagicMock()
    client.chat_completion_sync.return_value = ""
    item = _item()
    ec = _ec(client)
    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_worker.collect_ignored_reasons", return_value=set()):
        results, _ = call_grammar_llm([(item, item.text)], "en-US", ec)
    assert len(results) == 1
    assert results[0] == []
    assert client.chat_completion_sync.call_count == 1


def test_language_detect_llm_sync_retries_on_empty() -> None:
    client = MagicMock()
    client.chat_completion_sync.side_effect = ["", '{"detected_language_bcp47": "en-US"}']
    ec = _ec(client)
    with patch("plugin.framework.llm_lanes.grammar_llm_request_gate"):
        out = language_detect_llm_sync(ec, [{"role": "user", "content": "Hi"}], 64)
    assert "en-US" in out
    assert client.chat_completion_sync.call_count == 2
    assert client.chat_completion_sync.call_args_list[1].kwargs["max_tokens"] >= 256
    assert [call.kwargs.get("chat_extra") for call in client.chat_completion_sync.call_args_list] == [
        {"reasoning": {"effort": "minimal"}},
        {"reasoning": {"effort": "minimal"}},
    ]


def test_detect_languages_for_chunk_langdetect_mode() -> None:
    item = _item("Bonjour le monde.")
    ec = _ec(detect_lang_mode="langdetect")
    with patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", return_value=None), \
         patch("plugin.writer.locale.grammar_worker.persisted_grammar_skip_lang_detect", return_value=False), \
         patch("plugin.writer.locale.langdetect_service.detect_languages", return_value=["fr-FR"]), \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()):
        detected = detect_languages_for_chunk([(item, item.text)], "", ec)
    ec.client.chat_completion_sync.assert_not_called()
    assert detected == ["fr-FR"]


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        # LLM ``ja`` and document ``ja-JP`` must not trigger a locale change.
        pytest.param("ja-JP", "ja", "ja-JP", id="test_decide_language_validation_ja_tag_matches_ja_jp"),
        pytest.param("en-US", "fr-FR", "fr-FR", id="test_decide_language_validation_single_mismatch_updates_target"),
    ],
)
def test_decide_language_validation_ja_tag_matches_ja_jp(value, value_2, expected) -> None:
    assert _detected_target_bcp47(value_2, value) == expected


def test_grammar_check_equivalent_tags_no_locale_change() -> None:
    item = _item("テスト文。", seq=1)
    gq = MagicMock()
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="test-model",
        max_tok=512,
        gq=gq,
        detect_lang_mode="off",
        grammar_bcp47="ja-JP",
        spec=None,
    )
    chunk = [(item, item.text)]
    gq.inflight_superseded.return_value = False
    with patch("plugin.writer.locale.grammar_settings.provider", return_value="ai"), \
         patch("plugin.writer.locale.grammar_worker.call_grammar_llm", return_value=([[]], 50)), \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value=set()), \
         patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()), \
         patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence"), \
         patch("plugin.writer.locale.grammar_worker.apply_language_change") as mock_apply:
        run_grammar_check(chunk, "ja-JP", "ja", ec)
    mock_apply.assert_not_called()

def test_batch_result_summary() -> None:
    from plugin.writer.locale.grammar_worker import _BatchResultSummary

    summary = _BatchResultSummary()
    assert summary.n_written == 0
    assert summary.preview_source() == ""

    summary.record("First sentence.", 2)
    assert summary.n_written == 1
    assert summary.total_issues == 2
    assert summary.chars_checked == 15
    assert summary.preview_source() == "First sentence."

    summary.record("Second sentence.", 1)
    assert summary.n_written == 2
    assert summary.total_issues == 3
    assert summary.chars_checked == 31
    assert summary.preview_source() == "First sentence. \u00b7 Second sentence."

    summary.record("Third sentence.", 0)
    assert summary.n_written == 3
    # Preview source stays first two
    assert summary.preview_source() == "First sentence. \u00b7 Second sentence."


def test_run_grammar_check_single_sentence_provider_dispatch() -> None:
    from plugin.writer.locale.grammar_worker import _SINGLE_SENTENCE_PROVIDERS

    item = _item("Hello world.")
    for provider_name in ("languagetool", "vale"):
        spec = _SINGLE_SENTENCE_PROVIDERS[provider_name]
        ec = GrammarWorkerContext(
            ctx=MagicMock(),
            client=MagicMock(),
            model="test-model",
            max_tok=512,
            gq=MagicMock(),
            detect_lang_mode="off",
            grammar_bcp47="en-US",
            spec=spec,
        )
        with patch("plugin.framework.config.user_config_dir", return_value="/tmp/test"), \
             patch("plugin.writer.locale.grammar_worker.run_single_sentence_provider") as mock_run:
            run_grammar_check([(item, item.text)], "en-US", "en-US", ec)
            mock_run.assert_called_once()


def test_fill_from_cache_and_persistence() -> None:
    from plugin.writer.locale.grammar_worker import _fill_from_cache_and_persistence

    a = _item("Sentence in cache.")
    b = _item("Sentence in persistence.")
    c = _item("Sentence unknown.")
    ec = replace(_ec(), grammar_bcp47="fr-FR")

    with patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", side_effect=lambda t: "en-US" if t == a.text else None), \
         patch("plugin.writer.locale.grammar_worker.persisted_grammar_skip_lang_detect", side_effect=lambda _doc, t, *_rest: t == b.text), \
         patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.put_cached_language") as mock_put:
        res = _fill_from_cache_and_persistence([(a, a.text), (b, b.text), (c, c.text)], ec)

    assert res == ["en-US", "fr-FR", None]
    mock_put.assert_called_once_with(b.text, "fr-FR")


def test_detect_via_llm_batch_success() -> None:
    from plugin.writer.locale.grammar_worker import _detect_via_llm_batch

    client = MagicMock()
    client.chat_completion_sync.return_value = '{"results": [{"detected_language_bcp47": "en-US"}, {"detected_language_bcp47": "de-DE"}]}'
    a, b = _item("Hello."), _item("Guten Tag.")
    ec = _ec(client)

    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.put_cached_language") as mock_put:
        res = _detect_via_llm_batch([a.text, b.text], "Detect language", ec)

    assert res == ["en-US", "de-DE"]
    assert mock_put.call_count == 2


def test_detect_via_llm_batch_mismatch_returns_nones() -> None:
    from plugin.writer.locale.grammar_worker import _detect_via_llm_batch

    client = MagicMock()
    client.chat_completion_sync.return_value = '{"results": [{"detected_language_bcp47": "en-US"}]}'
    a, b = _item("Hello."), _item("Guten Tag.")
    ec = _ec(client)

    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"):
        res = _detect_via_llm_batch([a.text, b.text], "Detect language", ec)

    assert res == [None, None]


def test_detect_via_llm_single_success_and_failure() -> None:
    from plugin.writer.locale.grammar_worker import _detect_via_llm_single

    client = MagicMock()
    client.chat_completion_sync.side_effect = [
        '{"detected_language_bcp47": "es-ES"}',
        'invalid json',
    ]
    ec = _ec(client)

    with patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.put_cached_language") as mock_put:
        res1 = _detect_via_llm_single("Hola mundo.", "Detect language", ec)
        res2 = _detect_via_llm_single("Invalid sentence.", "Detect language", ec)

    assert res1 == "es-ES"
    mock_put.assert_called_once_with("Hola mundo.", "es-ES")
    assert res2 is None


def test_persistence_get_and_put_cached_language() -> None:
    from plugin.writer.locale.grammar_persistence import grammar_registry

    grammar_registry.clear_all()
    assert grammar_registry.get_cached_language("Unknown text") is None

    grammar_registry.put_cached_language("Test text", "en-US")
    assert grammar_registry.get_cached_language("Test text") == "en-US"

    grammar_registry.clear_all()
    assert grammar_registry.get_cached_language("Test text") is None

def test_run_llm_and_cache_batch_success() -> None:
    """Verify that multiple items are batched and results are stored in cache."""
    ctx = MagicMock()
    # Mock config to enable checker
    with patch("plugin.framework.config.get_config", return_value=4), \
         patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"), \
         patch("plugin.framework.client.model_fetcher.get_grammar_model", return_value="test-model"), \
         patch("plugin.framework.config.get_api_config", return_value={}), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.framework.client.llm_client.LlmClient") as mock_client_cls, \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put, \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text") as mock_norm, \
         patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()):

        mock_client = mock_client_cls.return_value
        # Mock LLM response with 2 results
        mock_client.chat_completion_sync.return_value = '{"results": [{"errors": [{"wrong": "is", "correct": "are"}]}, {"errors": []}]}'

        # Mock normalization to return a dummy error for the first sentence
        dummy_error = NormalizedProofError(n_error_start=5, n_error_length=2, suggestions=("are",), short_comment="grammar", full_comment="grammar", rule_identifier="wa_grammar_0_0f61208a")
        mock_norm.side_effect = [[dummy_error], []]

        items = [
            GrammarWorkItem(ctx=ctx, text="They is here.", grammar_bcp47="en-US", partial_sentence=False, doc_id="d1", inflight_key="k1", enqueue_seq=1),
            GrammarWorkItem(ctx=ctx, text="All good.", grammar_bcp47="en-US", partial_sentence=False, doc_id="d1", inflight_key="k2", enqueue_seq=2),
        ]

        run_llm_and_cache_batch(items, grammar_queue_instance=GrammarWorkQueue())

        # Verify LLM was called once with batch prompt
        assert mock_client.chat_completion_sync.call_count == 1
        args, kwargs = mock_client.chat_completion_sync.call_args
        messages = args[0]
        assert "1. They is here.\n2. All good." in messages[1]["content"]

        # Verify cache_put_sentence was called for each sentence
        assert mock_put.call_count == 2
        # First call: "They is here." -> one error
        mock_put.assert_any_call(
            "en-US",
            "They is here.",
            [{"n_error_start": 5, "n_error_length": 2, "suggestions": ("are",), "short_comment": "grammar", "full_comment": "grammar", "rule_identifier": "wa_grammar_0_0f61208a"}],
            doc_id="d1",
            checker_identity=None,
        )
        # Second call: "All good." -> no errors
        mock_put.assert_any_call("en-US", "All good.", [], doc_id="d1", checker_identity=None)


def test_run_llm_and_cache_batch_size_1() -> None:
    """Verify that multiple items are processed individually when batch_size is 1."""
    ctx = MagicMock()
    # Mock batch_size to 1 (the default)
    with patch("plugin.framework.config.get_config", return_value=1), \
         patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"), \
         patch("plugin.framework.client.model_fetcher.get_grammar_model", return_value="test-model"), \
         patch("plugin.framework.config.get_api_config", return_value={}), \
         patch("plugin.framework.llm_lanes.grammar_llm_request_gate"), \
         patch("plugin.framework.client.llm_client.LlmClient") as mock_client_cls, \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put, \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text") as mock_norm, \
         patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()):

        mock_client = mock_client_cls.return_value
        mock_client.chat_completion_sync.return_value = '{"errors": []}'
        mock_norm.return_value = []

        # 3 items -> should result in 3 separate LLM calls
        items = [
            GrammarWorkItem(ctx=ctx, text=f"S{i}.", grammar_bcp47="en-US", partial_sentence=False, doc_id="d1", inflight_key=f"k{i}", enqueue_seq=i)
            for i in range(3)
        ]

        run_llm_and_cache_batch(items, grammar_queue_instance=GrammarWorkQueue())

        # 3 items -> 3 LLM calls
        assert mock_client.chat_completion_sync.call_count == 3

        # Verify first call used the single sentence prompt (not batch prompt)
        args, _ = mock_client.chat_completion_sync.call_args_list[0]
        # args[0] is messages
        assert "S0." == args[0][1]["content"] # args[0][1] is the user message

        assert mock_put.call_count == 3

def test_locale_mismatch_proceeds_and_double_caches(
) -> None:
    """Verify that locale mismatch detected during individual check triggers update and double-caches."""
    ctx = MagicMock()
    with patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"), \
         patch("plugin.framework.config.get_config", return_value=1), \
         patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_cache_put, \
         patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=False) as mock_apply, \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()), \
         patch("plugin.framework.client.llm_client.LlmClient") as mock_llm_client, \
         patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]):

        # Mock LLM client to return Japanese detection then grammar result
        mock_client_inst = mock_llm_client.return_value
        mock_client_inst.chat_completion_sync.side_effect = [
            '{"detected_language_bcp47": "ja-JP"}', # Detection
            '{"errors": [{"wrong": "\u65e5\u672c\u8a9e", "correct": "\u306b\u307b\u3093\u3054", "type": "grammar", "reason": "test"}]}' # Grammar
        ]

        # Track execution order
        call_order = []
        mock_cache_put.side_effect = lambda *args, **kwargs: call_order.append(("cache_put", args[0]))
        mock_apply.side_effect = lambda *args, **kwargs: call_order.append(("apply", args[2]))

        item = GrammarWorkItem(
            ctx=ctx,
            text="\u65e5\u672c\u8a9e\u3067\u66f8\u3044\u3066\u3044\u307e\u3059\u3002",
            grammar_bcp47="zh-CN", # Wrong locale
            partial_sentence=False,
            doc_id="doc123",
            inflight_key="key123",
            enqueue_seq=1,
        )

        run_llm_and_cache_batch([item], grammar_queue_instance=GrammarWorkQueue())

        # 1. Verify document update was triggered with paragraph_text
        mock_apply.assert_called_once_with("doc123", "\u65e5\u672c\u8a9e\u3067\u66f8\u3044\u3066\u3044\u307e\u3059\u3002", "ja-JP", start_pos=0, paragraph_text="")

        # 2. Verify grammar check was done with ja-JP
        args, _ = mock_client_inst.chat_completion_sync.call_args_list[1]
        messages = args[0]
        sys_prompt = messages[0]["content"]
        assert "ja-JP" in sys_prompt
        assert "Japanese" in sys_prompt

        # 3. Verify double caching
        assert mock_cache_put.call_count == 2

        # Check ja-JP cache put
        args_ja, _ = mock_cache_put.call_args_list[0]
        assert args_ja[0] == "ja-JP"

        # Check zh-CN cache put (the loop breaker)
        args_zh, _ = mock_cache_put.call_args_list[1]
        assert args_zh[0] == "zh-CN"

        # 4. Verify call order: caching must happen BEFORE applying language change in LibreOffice
        assert call_order == [
            ("cache_put", "ja-JP"),
            ("cache_put", "zh-CN"),
            ("apply", "ja-JP"),
        ]


def test_language_detect_skips_llm_when_persisted_grammar_exists() -> None:
    """Persisted grammar for sentence (fp) implies skip language-detect LLM (reopen heuristic)."""
    from plugin.writer.locale.grammar_persistence import grammar_registry
    from plugin.writer.locale.grammar_worker import detect_languages_for_chunk

    item = _item("The cat sat.", doc_id="doc99")
    ec = GrammarWorkerContext(
        ctx=object(),
        client=MagicMock(),
        gq=None,
        model="m",
        grammar_bcp47="en-US",
        max_tok=100,
        detect_lang_mode="off",
        spec=None,
    )

    mock_p = MagicMock()
    mock_p.get.return_value = []
    _lang_detect_cache = grammar_registry.lang_detect_cache

    try:
        _lang_detect_cache.pop(item.text, None)
        with patch("plugin.writer.locale.grammar_persistence.get_persistence", return_value=mock_p) as mock_get_p:
            with patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", return_value=None):
                detected = detect_languages_for_chunk([(item, item.text)], "", ec)
        ec.client.chat_completion_sync.assert_not_called()
        assert detected == ["en-US"]
        mock_get_p.assert_called_once()
    finally:
        _lang_detect_cache.pop(item.text, None)


def test_language_detect_calls_llm_when_no_persisted_grammar() -> None:
    from plugin.writer.locale.grammar_persistence import grammar_registry
    from plugin.writer.locale.grammar_worker import detect_languages_for_chunk

    item = _item("Fresh sentence.", doc_id="doc100")
    mock_client = MagicMock()
    mock_client.chat_completion_sync.return_value = '{"detected_language_bcp47": "en-US"}'
    ec = GrammarWorkerContext(
        ctx=object(),
        client=mock_client,
        gq=None,
        model="m",
        grammar_bcp47="en-US",
        max_tok=100,
        detect_lang_mode="off",
        spec=None,
    )

    mock_p = MagicMock()
    mock_p.get.return_value = None
    _lang_detect_cache = grammar_registry.lang_detect_cache

    mock_lane = MagicMock()
    mock_lane.__enter__ = MagicMock(return_value=None)
    mock_lane.__exit__ = MagicMock(return_value=None)

    try:
        _lang_detect_cache.pop(item.text, None)
        with patch("plugin.writer.locale.grammar_persistence.get_persistence", return_value=mock_p):
            with patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", return_value=None):
                with patch("plugin.framework.llm_lanes.grammar_llm_request_gate", return_value=mock_lane):
                    detected = detect_languages_for_chunk([(item, item.text)], "", ec)
        mock_client.chat_completion_sync.assert_called_once()
        assert detected == ["en-US"]
    finally:
        _lang_detect_cache.pop(item.text, None)


def test_worker_chunk_skip_empty_result_chunk_skips_grammar_check() -> None:
    from plugin.writer.locale.grammar_worker import _worker_process_chunk

    item = _item("Hello one.", inflight_key="k1")
    ec = _ec()
    with patch("plugin.writer.locale.grammar_worker._worker_ready_items", return_value=[]), \
         patch("plugin.writer.locale.grammar_worker.run_grammar_check") as mock_grammar:
        _worker_process_chunk([(item, item.text)], ec, "en-US", original_bcp47="en-US")
    mock_grammar.assert_not_called()


def test_grammar_empty_single_response_caches_clean() -> None:
    from plugin.writer.locale.grammar_worker import run_grammar_check

    item = _item("They is here.", seq=1)
    gq = MagicMock()
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="test-model",
        max_tok=512,
        gq=gq,
        detect_lang_mode="off",
        grammar_bcp47="en-US",
        spec=None,
    )
    chunk = [(item, item.text)]
    gq.inflight_superseded.return_value = False
    with patch("plugin.writer.locale.grammar_settings.provider", return_value="ai"), \
         patch("plugin.writer.locale.grammar_worker.call_grammar_llm", return_value=([[]], 50)), \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status") as mock_status_fn, \
         patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value=set()), \
         patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()), \
         patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]), \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put:
        run_grammar_check(chunk, "en-US", "en-US", ec)
    mock_put.assert_called_once()
    gq.enqueue.assert_not_called()
    mock_status_fn.return_value.failed.assert_not_called()


def test_grammar_batch_empty_response_emits_failed_no_requeue() -> None:
    from plugin.writer.locale.grammar_worker import run_grammar_check

    a = _item("First sentence.", seq=1, inflight_key="k1")
    b = _item("Second sentence.", seq=2, inflight_key="k2")
    gq = MagicMock()
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="test-model",
        max_tok=512,
        gq=gq,
        detect_lang_mode="off",
        grammar_bcp47="en-US",
        spec=None,
    )
    chunk = [(a, a.text), (b, b.text)]
    with patch("plugin.writer.locale.grammar_worker.call_grammar_llm", return_value=([], 50)), \
         patch("plugin.writer.locale.grammar_worker.get_grammar_status") as mock_status_fn, \
         patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put:
        run_grammar_check(chunk, "en-US", "en-US", ec)
    mock_status_fn.return_value.failed.assert_called_once_with("Grammar check", result="Empty LLM response")
    mock_put.assert_not_called()
    gq.enqueue.assert_not_called()


def test_persisted_grammar_skip_does_not_adopt_legacy() -> None:
    """A language probe must not retag a locale-blind row."""
    from plugin.writer.locale.grammar_worker import persisted_grammar_skip_lang_detect

    mock_p = MagicMock()
    mock_p.get.return_value = []
    with (
        patch("plugin.writer.locale.grammar_persistence.get_persistence", return_value=mock_p),
        patch("plugin.writer.locale.grammar_proofread_locale.sentence_identity_fp", return_value="fp"),
    ):
        assert persisted_grammar_skip_lang_detect("doc", "Hello.", "en-US") is True
    mock_p.get.assert_called_once_with("fp", "en-US", adopt_legacy=False)


def test_inplace_locale_retarget_mints_seq_and_drops_older() -> None:
    """Detected-locale key is visible to inflight_superseded. An older seq is dropped."""
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key
    from plugin.writer.locale.grammar_worker import _retarget_item_locale

    text = "Bonjour."
    item = _item(text, seq=3, inflight_key="old-key")
    new_key = grammar_inflight_key(item.doc_id, "fr-FR", text, True)
    q = GrammarWorkQueue()
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        gq=q,
        model="m",
        grammar_bcp47="en-US",
        max_tok=64,
        detect_lang_mode="off",
        spec=None,
    )
    retargeted = _retarget_item_locale(item, text, "fr-FR", ec)
    assert retargeted is not None
    assert retargeted.grammar_bcp47 == "fr-FR"
    assert retargeted.inflight_key == new_key
    assert q._latest_seq[new_key] == retargeted.enqueue_seq
    assert q.inflight_superseded(new_key, retargeted.enqueue_seq) is False
    assert q.note_inflight_generation(new_key, retargeted.enqueue_seq + 1, "") is False
    assert q.inflight_superseded(new_key, retargeted.enqueue_seq) is True

    stale = GrammarWorkQueue()
    stale._latest_seq[new_key] = 10**9
    stale_ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        gq=stale,
        model="m",
        grammar_bcp47="en-US",
        max_tok=64,
        detect_lang_mode="off",
        spec=None,
    )
    assert _retarget_item_locale(item, text, "fr-FR", stale_ec) is None
    assert stale._latest_seq[new_key] == 10**9


def test_grammar_batch_count_mismatch_retries_singles_without_requeue() -> None:
    """Batch count mismatch runs each sentence once inline instead of requeuing into a coalescing loop."""
    from plugin.framework import worker_pool

    gq = GrammarWorkQueue()
    handles: list[Any] = []
    orig_run_bg = worker_pool.run_in_background

    def _track_bg(*args: Any, **kwargs: Any) -> Any:
        handle = orig_run_bg(*args, **kwargs)
        handles.append(handle)
        return handle

    prompts_seen: list[str] = []
    cached_sentences: list[str] = []
    done = threading.Event()

    def _fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> str:
        user_msg = messages[1]["content"]
        prompts_seen.append(user_msg)
        if user_msg.startswith("1. "):
            # Always return the wrong count (1 result for a 2-sentence batch).
            return '{"results": [{"errors": []}]}'
        return '{"errors": []}'

    def _record_put(_locale: str, sentence: str, _errors: list[dict[str, Any]], **_kwargs: Any) -> None:
        cached_sentences.append(sentence)
        if len(cached_sentences) >= 2:
            done.set()

    mock_client = MagicMock()
    mock_client.stopped.return_value = False
    mock_client.chat_completion_sync.side_effect = _fake_chat

    a = _item("First sentence.", seq=1, inflight_key="d1|en-US|k1", provider="llm", checker_identity="llm:test-model")
    b = _item("Second sentence.", seq=2, inflight_key="d1|en-US|k2", provider="llm", checker_identity="llm:test-model")

    try:
        with (
            patch("plugin.framework.worker_pool.run_in_background", side_effect=_track_bg),
            patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01),
            patch("plugin.writer.locale.grammar_proofread_locale.grammar_max_in_flight", return_value=1),
            patch("plugin.writer.locale.grammar_proofread_locale.grammar_batch_sentences", return_value=4),
            patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="llm:test-model"),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client),
            patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
            patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence", side_effect=_record_put),
            patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
            patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        ):
            gq.enqueue(a)
            gq.enqueue(b)
            assert done.wait(timeout=3.0), "worker did not finish single-sentence fallback"
    finally:
        gq.stop()
        for handle in handles:
            handle.join(timeout=2.0)

    assert len(prompts_seen) == 3
    assert prompts_seen[0].startswith("1. ")
    assert set(prompts_seen[1:]) == {"First sentence.", "Second sentence."}
    assert set(cached_sentences) == {"First sentence.", "Second sentence."}


def test_batch_count_mismatch_rechecks_cache_and_retags_cached_sibling() -> None:
    """Count-mismatch retry goes through _worker_process_chunk: skips a newly cached sibling and still retags it."""
    a = _item(
        "Bonjour un.",
        doc_id="d1",
        seq=1,
        inflight_key="k1",
        grammar_bcp47="en-US",
        provider="llm",
        checker_identity="llm:model-x",
    )
    b = _item(
        "Bonjour deux.",
        doc_id="d1",
        seq=2,
        inflight_key="k2",
        grammar_bcp47="en-US",
        provider="llm",
        checker_identity="llm:model-x",
    )

    prompts_seen: list[str] = []
    cached: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _cache_get(locale: str, text: str, **_kwargs: Any) -> list[dict[str, Any]] | None:
        return cached.get((locale, text))

    def _fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> str:
        user_msg = messages[1]["content"]
        prompts_seen.append(user_msg)
        if user_msg.startswith("1. "):
            return '{"results": [{"errors": []}]}'
        # Simulate another worker caching the second sentence while the first single call runs.
        cached[("fr-FR", b.text)] = []
        return '{"errors": []}'

    mock_client = MagicMock()
    mock_client.stopped.return_value = False
    mock_client.chat_completion_sync.side_effect = _fake_chat

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="llm:model-x"),
        patch("plugin.framework.config.get_config", return_value=False),
        patch("plugin.framework.config.get_api_config", return_value={}),
        patch("plugin.writer.locale.grammar_proofread_locale.grammar_batch_sentences", return_value=4),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
        patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", side_effect=_cache_get),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put,
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
        patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()),
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", return_value=["fr-FR", "fr-FR"]),
        patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=True) as mock_apply,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
    ):
        run_llm_and_cache_batch([a, b], grammar_queue_instance=GrammarWorkQueue())

    # 1 mismatched batch + 1 single for `a`; `b` was skipped after becoming cached.
    assert len(prompts_seen) == 2
    assert prompts_seen[0].startswith("1. ")
    assert prompts_seen[1] == a.text
    assert [(call.args[0], call.args[1]) for call in mock_put.call_args_list] == [
        ("fr-FR", a.text),
        ("en-US", a.text),
    ]
    retagged = [(call.args[1], call.args[2]) for call in mock_apply.call_args_list]
    assert retagged == [(a.text, "fr-FR"), (b.text, "fr-FR")]


def test_grammar_check_routes_to_languagetool() -> None:
    from plugin.writer.locale.grammar_worker import run_grammar_check

    a = _item("This has an error.", seq=1, inflight_key="k1")
    from plugin.writer.locale.grammar_worker import _SINGLE_SENTENCE_PROVIDERS

    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="test-model",
        max_tok=512,
        gq=MagicMock(),
        detect_lang_mode="off",
        grammar_bcp47="en-US",
        spec=_SINGLE_SENTENCE_PROVIDERS["languagetool"],
    )
    chunk = [(a, a.text)]

    with patch("plugin.scripting.client.run_languagetool_check") as mock_lt_check, \
         patch("plugin.writer.locale.grammar_worker.process_grammar_results") as mock_process:
        mock_lt_check.return_value = {
            "errors": [{"n_error_start": 0, "n_error_length": 4, "wrong": "This", "correct": "That"}]
        }
        run_grammar_check(chunk, "en-US", "en-US", ec)

        mock_lt_check.assert_called_once()
        assert mock_lt_check.call_args.args[1] == "This has an error."
        mock_process.assert_called_once()


def test_grammar_check_routes_to_vale() -> None:
    from plugin.writer.locale.grammar_worker import run_grammar_check

    a = _item("This is a passive voice sentence.", seq=1, inflight_key="k1")
    from plugin.writer.locale.grammar_worker import _SINGLE_SENTENCE_PROVIDERS

    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="test-model",
        max_tok=512,
        gq=MagicMock(),
        detect_lang_mode="off",
        grammar_bcp47="en-US",
        spec=_SINGLE_SENTENCE_PROVIDERS["vale"],
    )
    chunk = [(a, a.text)]

    with patch("plugin.scripting.client.run_vale_check") as mock_vale_check, \
         patch("plugin.framework.config.user_config_dir", return_value="/tmp"), \
         patch("plugin.writer.locale.grammar_worker.process_grammar_results") as mock_process:
        mock_vale_check.return_value = {
            "errors": [{"n_error_start": 0, "n_error_length": 4, "wrong": "This", "correct": "That", "suggestions": ["That"]}]
        }
        run_grammar_check(chunk, "en-US", "en-US", ec)

        mock_vale_check.assert_called_once()
        assert mock_vale_check.call_args.args[1] == "This is a passive voice sentence."
        mock_process.assert_called_once()


def test_thread_llm_client_cached_across_batches() -> None:
    from plugin.writer.locale.grammar_worker import _get_or_create_thread_llm_client

    ctx = MagicMock()
    api_cfg = {"endpoint": "https://api.example.com", "api_key": "k1", "request_timeout": 30}
    with patch("plugin.framework.client.llm_client.LlmClient") as mock_cls:
        mock_instance = MagicMock()
        mock_instance.stopped.return_value = False
        mock_cls.return_value = mock_instance

        c1 = _get_or_create_thread_llm_client(api_cfg, ctx)
        c2 = _get_or_create_thread_llm_client(api_cfg, ctx)

        assert c1 is c2
        assert mock_cls.call_count == 1
        assert mock_cls.call_args[1].get("register_with_send") is False


def test_thread_llm_client_rebuilds_on_endpoint_change() -> None:
    from plugin.writer.locale.grammar_worker import _get_or_create_thread_llm_client

    ctx = MagicMock()
    cfg1 = {"endpoint": "https://api1.example.com", "api_key": "k1", "request_timeout": 30}
    cfg2 = {"endpoint": "https://api2.example.com", "api_key": "k1", "request_timeout": 30}
    with patch("plugin.framework.client.llm_client.LlmClient") as mock_cls:
        inst1 = MagicMock()
        inst1.stopped.return_value = False
        inst2 = MagicMock()
        inst2.stopped.return_value = False
        mock_cls.side_effect = [inst1, inst2]

        c1 = _get_or_create_thread_llm_client(cfg1, ctx)
        c2 = _get_or_create_thread_llm_client(cfg2, ctx)

        assert c1 is inst1
        assert c2 is inst2
        inst1.stop.assert_called_once()
        assert mock_cls.call_count == 2


def test_thread_llm_client_separate_per_thread() -> None:
    from plugin.writer.locale.grammar_worker import _get_or_create_thread_llm_client

    ctx = MagicMock()
    api_cfg = {"endpoint": "https://api.example.com", "api_key": "k1", "request_timeout": 30}
    results: list[Any] = []

    with patch("plugin.framework.client.llm_client.LlmClient", side_effect=lambda *args, **kwargs: MagicMock(stopped=MagicMock(return_value=False))):
        def worker():
            results.append(_get_or_create_thread_llm_client(api_cfg, ctx))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert len(results) == 2
    assert results[0] is not results[1]


def test_thread_llm_client_not_reused_when_stopped() -> None:
    from plugin.writer.locale.grammar_worker import _get_or_create_thread_llm_client

    ctx = MagicMock()
    api_cfg = {"endpoint": "https://api.example.com", "api_key": "k1", "request_timeout": 30}
    with patch("plugin.framework.client.llm_client.LlmClient") as mock_cls:
        inst1 = MagicMock()
        inst1.stopped.return_value = False
        inst2 = MagicMock()
        inst2.stopped.return_value = False
        mock_cls.side_effect = [inst1, inst2]

        c1 = _get_or_create_thread_llm_client(api_cfg, ctx)
        assert c1 is inst1

        inst1._stopped = True
        inst1.stopped.return_value = True

        c2 = _get_or_create_thread_llm_client(api_cfg, ctx)
        assert c2 is inst2
        assert mock_cls.call_count == 2


def test_process_grammar_results_caches_raw_ignored_rule() -> None:
    from plugin.writer.locale.grammar_worker import process_grammar_results

    item = _item("They is here.", doc_id="doc-1")
    ec = _ec()
    errors = [{"wrong": "They is", "correct": "They are", "type": "grammar", "reason": "agr", "rule_identifier": "wa_g_rule||agr"}]
    norm_err = NormalizedProofError(
        n_error_start=0,
        n_error_length=7,
        suggestions=("They are",),
        short_comment="agr",
        full_comment="agr",
        rule_identifier="wa_g_rule||agr",
    )

    mock_status = MagicMock()
    with (
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=mock_status),
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[norm_err]),
        patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value={"agr"}),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put,
    ):
        process_grammar_results([(item, item.text)], [errors], "en-US", "en-GB", 100, ec)

        # Both cache puts (detected and original locale) receive the raw provider error
        assert mock_put.call_count == 2
        payload1 = mock_put.call_args_list[0][0][2]
        payload2 = mock_put.call_args_list[1][0][2]
        assert len(payload1) == 1
        assert payload1[0]["rule_identifier"] == "wa_g_rule||agr"
        assert len(payload2) == 1
        assert payload2[0]["rule_identifier"] == "wa_g_rule||agr"

        mock_status.record_done_status.assert_called_once()


def test_call_grammar_llm_and_cache_cap_prefix() -> None:
    """Keeper 1: LLM boundaries prompt and cache checked prefix while apply_language_change gets full text."""

    full_text = "word1 word2 word3. word4 word5."
    prefix = "word1 word2 word3."

    ctx = MagicMock()
    item = _item(
        full_text,
        seq=1,
        inflight_key="k1",
        grammar_bcp47="fr-FR",
        provider="llm",
        checker_identity="llm:model-x",
    )
    item = replace(item, ctx=ctx)

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="llm:model-x"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_proofread_locale.grammar_max_chars", return_value=20),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", return_value=["en-US"]),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_cache_put,
        patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=True) as mock_apply,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.llm_client.LlmClient") as mock_llm_client,
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
    ):
        mock_client = mock_llm_client.return_value
        mock_client.chat_completion_sync.return_value = '{"errors": []}'

        run_llm_and_cache_batch([item], grammar_queue_instance=GrammarWorkQueue())

        args, _ = mock_client.chat_completion_sync.call_args
        assert args[0][1]["content"] == prefix

        assert any(call.args[1] == prefix for call in mock_cache_put.call_args_list)
        assert not any(call.args[1] == full_text for call in mock_cache_put.call_args_list)

        mock_apply.assert_called_once()
        assert mock_apply.call_args[0][1] == full_text


def test_worker_runs_model_from_checker_identity() -> None:
    """Keeper 2: LLM group sends model from checker_identity and drops the reply if active model moved."""

    ctx = MagicMock()
    item = _item(
        "Hello world.",
        provider="llm",
        checker_identity="llm:model-a",
    )
    item = replace(item, ctx=ctx)
    active = {"model": "model-a"}

    def _fake_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> str:
        active["model"] = "model-b"
        return '{"errors": []}'

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_cache_put,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.model_fetcher.get_grammar_model", side_effect=lambda: active["model"]),
        patch("plugin.framework.client.llm_client.LlmClient") as mock_llm_client,
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
    ):
        mock_client = mock_llm_client.return_value
        mock_client.chat_completion_sync.side_effect = _fake_chat

        run_llm_and_cache_batch([item], grammar_queue_instance=GrammarWorkQueue())

        args, kwargs = mock_client.chat_completion_sync.call_args
        assert kwargs.get("model") == "model-a"

        mock_cache_put.assert_not_called()


def test_worker_batch_gates_provider_rules() -> None:
    """Keeper 2: Queued LanguageTool still runs after live provider is off; empty-provider batch does not."""
    from plugin.writer.locale.grammar_worker import _worker_batch_gates

    item_lt = _item("Hello.", provider="languagetool")
    item_empty = _item("Hello.", provider="")

    with (
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=False),
        patch("plugin.framework.config.get_config", return_value=False),
    ):
        assert _worker_batch_gates([item_lt], "languagetool") is True
        assert _worker_batch_gates([item_empty], "off") is False


def test_worker_detection_superseded_drops_item() -> None:
    """Keeper 4: Detection enqueues a newer generation for the same key before returning; grammar runner not called."""

    gq = GrammarWorkQueue()
    item = _item("Hello world.", doc_id="d1", seq=1, inflight_key="k1", grammar_bcp47="en-US")
    gq.note_inflight_generation("k1", 1, "")

    def _detect_side_effect(*args, **kwargs):
        gq.note_inflight_generation("k1", 2, "")
        return ["en-US"]

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", side_effect=_detect_side_effect),
        patch("plugin.writer.locale.grammar_worker.run_grammar_check") as mock_run_grammar,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.llm_client.LlmClient"),
    ):
        run_llm_and_cache_batch([item], grammar_queue_instance=gq)

    mock_run_grammar.assert_not_called()


def test_worker_detection_cache_hit_applies_locale_without_grammar_call() -> None:
    """Keeper 4: Detection returns fr-FR, fr-FR cache is primed, grammar runner not called, apply_language_change called with fr-FR."""

    ctx = MagicMock()
    item = _item("Bonjour le monde.", doc_id="d1", seq=1, inflight_key="k1", grammar_bcp47="en-US")
    item = replace(item, ctx=ctx)

    def _cache_get(locale, text, **kwargs):
        if locale == "fr-FR":
            return []
        return None

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", side_effect=_cache_get),
        patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=True) as mock_apply,
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", return_value=["fr-FR"]),
        patch("plugin.writer.locale.grammar_worker.run_grammar_check") as mock_run_grammar,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.llm_client.LlmClient"),
    ):
        run_llm_and_cache_batch([item], grammar_queue_instance=GrammarWorkQueue())

    mock_run_grammar.assert_not_called()
    mock_apply.assert_called_once_with("d1", item.text, "fr-FR", start_pos=0, paragraph_text="")


def test_detect_once_per_group_eight_items_batch_1() -> None:
    """Keeper 5: Eight complete items, detection mode llm, batch size 1, exactly one detect call then grammar calls."""

    items = [_item(f"Sentence number {i}.", seq=i, inflight_key=f"k{i}", grammar_bcp47="en-US") for i in range(1, 9)]

    detect_call_count = 0
    grammar_call_count = 0

    def _mock_detect(chunk, instr, ec, **kwargs):
        nonlocal detect_call_count
        detect_call_count += 1
        res = ["en-US"] * len(chunk)
        if len(chunk) == 8:
            res[7] = "fr-FR"
        return res

    def _mock_grammar_check(chunk, current_bcp47, orig_bcp47, ec):
        nonlocal grammar_call_count
        grammar_call_count += 1

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", side_effect=_mock_detect),
        patch("plugin.writer.locale.grammar_worker.run_grammar_check", side_effect=_mock_grammar_check),
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.llm_client.LlmClient"),
    ):
        run_llm_and_cache_batch(items, grammar_queue_instance=GrammarWorkQueue())

    assert detect_call_count == 1
    assert grammar_call_count == 8


def test_detect_batch_parse_failure_affects_only_that_chunk() -> None:
    """Keeper 5: A detect-batch parse failure affects only that detect chunk."""

    items = [_item(f"Sentence {i}.", seq=i, inflight_key=f"k{i}", grammar_bcp47="en-US") for i in range(1, 10)]

    chunks_seen = []

    def _mock_detect(chunk, instr, ec, **kwargs):
        chunks_seen.append(len(chunk))
        if len(chunk) == 8:
            return [None] * len(chunk)
        return ["en-US"]

    grammar_locales = []

    def _mock_grammar_check(chunk, current_bcp47, orig_bcp47, ec):
        grammar_locales.append((len(chunk), current_bcp47))

    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
        patch("plugin.framework.config.get_config", return_value=1),
        patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="llm"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_worker.detect_languages_for_chunk", side_effect=_mock_detect),
        patch("plugin.writer.locale.grammar_worker.run_grammar_check", side_effect=_mock_grammar_check),
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_worker.grammar_obs"),
        patch("plugin.framework.client.llm_client.LlmClient"),
    ):
        run_llm_and_cache_batch(items, grammar_queue_instance=GrammarWorkQueue())

    assert chunks_seen == [8, 1]
    assert len(grammar_locales) == 9
    assert all(loc == "en-US" for _, loc in grammar_locales)


def test_lang_detect_cache_normalizes_trailing_whitespace() -> None:
    """Keeper 5: 'Hello.' and 'Hello. ' share a lang-detect entry; 'Hello' and 'Hello.' do not."""
    from plugin.writer.locale.grammar_persistence import grammar_registry

    grammar_registry.lang_detect_cache.clear()
    grammar_registry.put_cached_language("Hello.", "en-US")

    assert grammar_registry.get_cached_language("Hello. ") == "en-US"
    assert grammar_registry.get_cached_language("Hello.\n\t ") == "en-US"

    assert grammar_registry.get_cached_language("Hello") is None


def test_detect_languages_for_chunk_sends_only_unresolved_to_llm() -> None:
    item_a = _item("Hello world.", inflight_key="k1")
    item_b = _item("Guten Tag.", inflight_key="k2")
    chunk = [(item_a, item_a.text), (item_b, item_b.text)]
    ec = _ec(detect_lang_mode="llm")

    def _get_cached_language(text: str) -> str | None:
        if text == item_a.text:
            return "en-US"
        return None

    with (
        patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", side_effect=_get_cached_language),
        patch("plugin.writer.locale.grammar_worker.persisted_grammar_skip_lang_detect", return_value=False),
        patch("plugin.writer.locale.grammar_worker._detect_via_llm_single", return_value="de-DE") as mock_single,
    ):
        result = detect_languages_for_chunk(chunk, "instruction", ec)

    assert result == ["en-US", "de-DE"]
    mock_single.assert_called_once()
    assert mock_single.call_args.args[0] == item_b.text

    item_c = _item("Auf Wiedersehen.", inflight_key="k3")
    chunk3 = [(item_a, item_a.text), (item_b, item_b.text), (item_c, item_c.text)]
    with (
        patch("plugin.writer.locale.grammar_persistence.GrammarRegistry.get_cached_language", side_effect=_get_cached_language),
        patch("plugin.writer.locale.grammar_worker.persisted_grammar_skip_lang_detect", return_value=False),
        patch("plugin.writer.locale.grammar_worker._detect_via_llm_batch", return_value=["de-DE", "de-DE"]) as mock_batch,
    ):
        result3 = detect_languages_for_chunk(chunk3, "instruction", ec)

    assert result3 == ["en-US", "de-DE", "de-DE"]
    mock_batch.assert_called_once()
    called_chunk = mock_batch.call_args[0][0]
    assert called_chunk == [item_b.text, item_c.text]


def test_retarget_item_locale_inflight_key_completeness() -> None:
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key
    from plugin.writer.locale.grammar_worker import _retarget_item_locale

    cases = [
        ("Hello world", False),
        ("Hello world.", True),
    ]
    for text, expected_complete in cases:
        item = _item(text, partial_sentence=False, doc_id="d1")
        real_gq = GrammarWorkQueue()
        ec_retarget = GrammarWorkerContext(
            ctx=MagicMock(),
            client=MagicMock(),
            gq=real_gq,
            model="m",
            grammar_bcp47="en-US",
            max_tok=64,
            detect_lang_mode="off",
            spec=None,
        )
        retargeted_item = _retarget_item_locale(item, text, "fr-FR", ec_retarget)
        assert retargeted_item is not None
        expected_key = grammar_inflight_key(item.doc_id, "fr-FR", text, expected_complete)
        assert retargeted_item.inflight_key == expected_key


def test_run_grammar_check_uses_carried_spec_not_settings() -> None:
    from plugin.writer.locale.grammar_worker import _SINGLE_SENTENCE_PROVIDERS

    spec = _SINGLE_SENTENCE_PROVIDERS["vale"]
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=MagicMock(),
        model="",
        max_tok=512,
        gq=MagicMock(),
        detect_lang_mode="off",
        grammar_bcp47="en-US",
        spec=spec,
    )
    item = _item("Style check.", provider="")
    with (
        patch("plugin.writer.locale.grammar_settings.provider") as mock_provider,
        patch("plugin.scripting.client.run_vale_check", return_value={"errors": []}) as mock_vale,
        patch("plugin.framework.config.user_config_dir", return_value="/tmp/cfg"),
        patch("plugin.writer.locale.grammar_worker.process_grammar_results"),
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
    ):
        run_grammar_check([(item, item.text)], "en-US", "en-US", ec)
    mock_provider.assert_not_called()
    mock_vale.assert_called_once()


def test_batch_resolves_provider_once() -> None:
    from plugin.writer.locale.grammar_worker import _SINGLE_SENTENCE_PROVIDERS

    item = _item(provider="")
    gq = GrammarWorkQueue()
    with (
        patch("plugin.writer.locale.grammar_settings.provider", return_value="vale") as mock_provider,
        patch("plugin.writer.locale.grammar_proofread_cache.cache_get_sentence", return_value=None),
        patch("plugin.writer.locale.grammar_worker.run_grammar_check") as mock_run,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        patch("plugin.framework.config.get_config", return_value=1),
    ):
        run_llm_and_cache_batch([item], grammar_queue_instance=gq)
    mock_provider.assert_called_once()
    mock_run.assert_called_once()
    ec = mock_run.call_args[0][3]
    assert ec.spec is _SINGLE_SENTENCE_PROVIDERS["vale"]


def test_worker_batch_skips_harper_provider() -> None:
    item = _item(provider="harper")
    with patch("plugin.writer.locale.grammar_worker.run_grammar_check") as mock_run:
        run_llm_and_cache_batch([item], grammar_queue_instance=GrammarWorkQueue())
    mock_run.assert_not_called()


_SUPERSEDE_IDENT = "llm:test-model"


def _clear_sentence_cache() -> None:
    from plugin.writer.locale.grammar_persistence import grammar_registry

    with grammar_registry.lock:
        grammar_registry.sentence_cache.clear()


def test_complete_sentence_reenqueued_during_llm_is_cached() -> None:
    """An unchanged complete sentence enqueued again during the LLM call is still cached.

    The second pass is the same work. Processing that newer item does not call
    the LLM again once the first result is in the sentence cache.
    """
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key

    text = "The queued sentence stays cached."
    key = grammar_inflight_key("d-supersede", "en-US", text, True)
    first = _item(
        text,
        doc_id="",
        seq=1,
        inflight_key=key,
        partial_sentence=False,
        provider="llm",
        checker_identity=_SUPERSEDE_IDENT,
    )
    q = GrammarWorkQueue()
    calls = {"n": 0}
    newer: list[GrammarWorkItem] = []

    def _chat(_messages: list[dict[str, str]], **_kwargs: Any) -> str:
        calls["n"] += 1
        item2 = replace(first, enqueue_seq=2)
        q.enqueue(item2)
        newer.append(item2)
        return '{"errors": []}'

    client = MagicMock()
    client.stopped.return_value = False
    client.chat_completion_sync.side_effect = _chat
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=client,
        gq=q,
        model="test-model",
        grammar_bcp47="en-US",
        max_tok=512,
        detect_lang_mode="off",
        spec=None,
    )
    _clear_sentence_cache()
    try:
        with (
            patch.object(q, "_ensure_workers"),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_SUPERSEDE_IDENT),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=client),
        ):
            q.enqueue(first)
            run_grammar_check([(first, text)], "en-US", "en-US", ec)
            cached = cache_get_sentence("en-US", text, doc_id="", checker_identity=_SUPERSEDE_IDENT)
            assert cached is not None
            assert len(newer) == 1
            run_llm_and_cache_batch([newer[0]], grammar_queue_instance=q)
        assert calls["n"] == 1
        assert q.inflight_superseded(key, 1) is False
    finally:
        _clear_sentence_cache()


def test_complete_sentence_new_checker_during_llm_is_not_cached() -> None:
    """A checker switch during the LLM call drops the old checker's reply.

    The complete-sentence key ignores checker identity. Re-enqueuing the same
    text under a new identity supersedes the in-flight generation, so that
    reply is not written to the sentence cache.
    """
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key

    text = "The old checker reply is dropped."
    key = grammar_inflight_key("d-supersede", "en-US", text, True)
    first = _item(
        text,
        doc_id="",
        seq=1,
        inflight_key=key,
        partial_sentence=False,
        provider="llm",
        checker_identity=_SUPERSEDE_IDENT,
    )
    q = GrammarWorkQueue()

    def _chat(_messages: list[dict[str, str]], **_kwargs: Any) -> str:
        q.enqueue(replace(first, enqueue_seq=2, provider="languagetool", checker_identity="languagetool"))
        return '{"errors": []}'

    client = MagicMock()
    client.stopped.return_value = False
    client.chat_completion_sync.side_effect = _chat
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=client,
        gq=q,
        model="test-model",
        grammar_bcp47="en-US",
        max_tok=512,
        detect_lang_mode="off",
        spec=None,
    )
    _clear_sentence_cache()
    try:
        with (
            patch.object(q, "_ensure_workers"),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=client),
        ):
            q.enqueue(first)
            run_grammar_check([(first, text)], "en-US", "en-US", ec)
            assert cache_get_sentence("en-US", text, doc_id="", checker_identity=_SUPERSEDE_IDENT) is None
    finally:
        _clear_sentence_cache()


def test_incomplete_sentence_changed_text_still_supersedes() -> None:
    """A newer incomplete draft supersedes the older one, so the old text is not cached."""
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key

    old_text = "Typing a draf"
    new_text = "Typing a draft"
    key = grammar_inflight_key("d-supersede", "en-US", old_text, False)
    assert key == grammar_inflight_key("d-supersede", "en-US", new_text, False)
    first = _item(
        old_text,
        doc_id="",
        seq=1,
        inflight_key=key,
        partial_sentence=True,
        provider="llm",
        checker_identity=_SUPERSEDE_IDENT,
    )
    q = GrammarWorkQueue()
    calls = {"n": 0}
    newer: list[GrammarWorkItem] = []

    def _chat(_messages: list[dict[str, str]], **_kwargs: Any) -> str:
        calls["n"] += 1
        if not newer:
            item2 = replace(first, text=new_text, enqueue_seq=2)
            q.enqueue(item2)
            newer.append(item2)
        return '{"errors": []}'

    client = MagicMock()
    client.stopped.return_value = False
    client.chat_completion_sync.side_effect = _chat
    ec = GrammarWorkerContext(
        ctx=MagicMock(),
        client=client,
        gq=q,
        model="test-model",
        grammar_bcp47="en-US",
        max_tok=512,
        detect_lang_mode="off",
        spec=None,
    )
    _clear_sentence_cache()
    try:
        with (
            patch.object(q, "_ensure_workers"),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_SUPERSEDE_IDENT),
        ):
            q.enqueue(first)
            run_grammar_check([(first, old_text)], "en-US", "en-US", ec)
            assert cache_get_sentence("en-US", old_text, doc_id="", checker_identity=_SUPERSEDE_IDENT) is None
            assert q.inflight_superseded(key, 1) is True
            assert len(newer) == 1
            run_grammar_check([(newer[0], new_text)], "en-US", "en-US", ec)
        assert calls["n"] == 2
        assert cache_get_sentence("en-US", new_text, doc_id="", checker_identity=_SUPERSEDE_IDENT) is not None
        assert cache_get_sentence("en-US", old_text, doc_id="", checker_identity=_SUPERSEDE_IDENT) is None
    finally:
        _clear_sentence_cache()


def test_late_ai_result_after_switch_to_harper_preserves_harper_cache() -> None:
    """A late AI reply arriving after switching to Harper is dropped without clearing Harper's cache."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence, cache_put_sentence
    from plugin.writer.locale.grammar_proofread_locale import sentence_identity_fp
    from plugin.writer.locale.grammar_worker import process_grammar_results

    doc_id = "doc-late-ai"
    persistence = DocumentPersistence(doc_id)
    harper_sentences = [f"Harper sentence number {idx}." for idx in range(1, 6)]
    late_sentence = "Late AI sentence that must be dropped."
    late_item = _item(
        late_sentence,
        doc_id=doc_id,
        seq=99,
        inflight_key="late-ai-key",
        provider="llm",
        checker_identity="llm:old-model",
    )
    ec = _ec()

    _clear_sentence_cache()
    try:
        with (
            patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=persistence),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="harper"),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        ):
            for text in harper_sentences:
                cache_put_sentence("en-US", text, [], doc_id=doc_id, checker_identity="harper")

            process_grammar_results(
                [(late_item, late_sentence)],
                [[{"wrong": "Late", "correct": "Early", "type": "grammar", "reason": "test"}]],
                "en-US",
                "en-US",
                50,
                ec,
            )

            for text in harper_sentences:
                assert cache_get_sentence("en-US", text, doc_id=doc_id, checker_identity="harper") is not None
                assert persistence.get(sentence_identity_fp(text), "en-US") is not None
            assert cache_get_sentence("en-US", late_sentence, doc_id=doc_id, checker_identity="llm:old-model") is None
            assert persistence.get(sentence_identity_fp(late_sentence), "en-US") is None
    finally:
        _clear_sentence_cache()


def test_switch_to_harper_during_first_llm_call_keeps_harper_cache_and_skips_second() -> None:
    """Switching to Harper during the first LLM request drops the reply and skips queued LLM items before cache read."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence, cache_put_sentence
    from plugin.writer.locale.grammar_proofread_locale import sentence_identity_fp

    doc_id = "doc-switch-mid-batch"
    persistence = DocumentPersistence(doc_id)
    harper_sentences = [f"Harper cached sentence {idx}." for idx in range(1, 6)]
    first = _item(
        "First queued AI sentence.",
        doc_id=doc_id,
        seq=1,
        inflight_key="k1",
        provider="llm",
        checker_identity="llm:old-model",
    )
    second = _item(
        "Second queued AI sentence.",
        doc_id=doc_id,
        seq=2,
        inflight_key="k2",
        provider="llm",
        checker_identity="llm:old-model",
    )
    active = {"ident": "llm:old-model"}
    llm_calls = {"n": 0}

    def _fake_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> str:
        llm_calls["n"] += 1
        active["ident"] = "harper"
        for text in harper_sentences:
            cache_put_sentence("en-US", text, [], doc_id=doc_id, checker_identity="harper")
        return '{"errors": [{"wrong": "First", "correct": "One", "type": "grammar", "reason": "test"}]}'

    mock_client = MagicMock()
    mock_client.stopped.return_value = False
    mock_client.chat_completion_sync.side_effect = _fake_chat

    _clear_sentence_cache()
    try:
        with (
            patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=persistence),
            patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
            patch("plugin.writer.locale.grammar_settings.checker_identity", side_effect=lambda: active["ident"]),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_config", return_value=1),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        ):
            run_llm_and_cache_batch([first, second], grammar_queue_instance=GrammarWorkQueue())

            assert llm_calls["n"] == 1
            for text in harper_sentences:
                assert cache_get_sentence("en-US", text, doc_id=doc_id, checker_identity="harper") is not None
                assert persistence.get(sentence_identity_fp(text), "en-US") is not None
            assert persistence.get(sentence_identity_fp(first.text), "en-US") is None
            assert persistence.get(sentence_identity_fp(second.text), "en-US") is None
    finally:
        _clear_sentence_cache()


def test_run_grammar_check_retags_only_kept_items_when_superseded() -> None:
    """A superseded item in a retargeted batch is neither cached nor language-retagged."""
    gq = GrammarWorkQueue()
    kept = _item(
        "Bonjour un.",
        doc_id="d-retag-superseded",
        seq=1,
        inflight_key="k-kept",
        grammar_bcp47="fr-FR",
        original_bcp47="en-US",
        provider="llm",
        checker_identity=_SUPERSEDE_IDENT,
    )
    superseded = _item(
        "Bonjour deux.",
        doc_id="d-retag-superseded",
        seq=1,
        inflight_key="k-superseded",
        grammar_bcp47="fr-FR",
        original_bcp47="en-US",
        provider="llm",
        checker_identity=_SUPERSEDE_IDENT,
    )
    gq.note_inflight_generation("k-superseded", 2, _SUPERSEDE_IDENT)
    ec = _ec(gq=gq)

    with (
        patch("plugin.writer.locale.grammar_worker.call_grammar_llm", return_value=([[], []], 50)),
        patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_SUPERSEDE_IDENT),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put,
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
        patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=True) as mock_apply,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
    ):
        run_grammar_check([(kept, kept.text), (superseded, superseded.text)], "fr-FR", "en-US", ec)

    assert {call.args[1] for call in mock_put.call_args_list} == {kept.text}
    assert [(call.args[1], call.args[2]) for call in mock_apply.call_args_list] == [
        (kept.text, "fr-FR"),
    ]


def test_run_grammar_check_does_not_retag_when_checker_changed() -> None:
    """An item dropped because the active checker changed is neither cached nor language-retagged."""
    item = _item(
        "Bonjour un.",
        doc_id="d-retag-checker",
        seq=1,
        inflight_key="k1",
        grammar_bcp47="fr-FR",
        original_bcp47="en-US",
        provider="llm",
        checker_identity="llm:old-model",
    )
    ec = _ec()

    with (
        patch("plugin.writer.locale.grammar_worker.call_grammar_llm", return_value=([[]], 50)),
        patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="harper"),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence") as mock_put,
        patch("plugin.writer.locale.grammar_worker.apply_language_change", return_value=True) as mock_apply,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
    ):
        run_grammar_check([(item, item.text)], "fr-FR", "en-US", ec)

    mock_put.assert_not_called()
    mock_apply.assert_not_called()


def test_closed_document_skips_llm_and_does_not_leak_zombie() -> None:
    """Closing a document via _teardown skips queued LLM work and leaves no zombie persistence."""
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key, grammar_queue, next_enqueue_seq

    doc_id = "closed-doc-worker-test"
    sentence = "This sentence was queued before close."
    ident = "llm:test-model"
    key = grammar_inflight_key(doc_id, "en-US", sentence, True)
    seq = next_enqueue_seq()
    item = _item(
        sentence,
        doc_id=doc_id,
        seq=seq,
        inflight_key=key,
        grammar_bcp47="en-US",
        provider="llm",
        checker_identity=ident,
    )
    mock_client = MagicMock()

    gp.grammar_registry.clear_all()
    try:
        dp = gp.get_persistence(doc_id)
        assert dp is not None
        grammar_queue.note_inflight_generation(key, seq, ident)
        dp._teardown()

        with (
            patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=ident),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_config", return_value=0),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        ):
            run_llm_and_cache_batch([item], grammar_queue_instance=grammar_queue)

        mock_client.chat_completion_sync.assert_not_called()
        assert doc_id not in gp.grammar_registry.doc_persistence_instances
        with grammar_queue._lock:
            assert key not in grammar_queue._latest_seq
    finally:
        grammar_queue.forget_document(doc_id)
        gp.grammar_registry.clear_all()


def test_document_closed_during_llm_call_drops_result_and_leaks_no_zombie() -> None:
    """Closing a document mid-LLM drops the result, skips L1/L2 writes, and leaves no zombie."""
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_proofread_cache import cache_get_sentence
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key, grammar_queue, next_enqueue_seq

    doc_id = "closed-during-llm-test"
    sentence = "A cat sat on the mat."
    ident = "llm:test-model"
    key = grammar_inflight_key(doc_id, "en-US", sentence, True)
    seq = next_enqueue_seq()
    item = _item(
        sentence,
        doc_id=doc_id,
        seq=seq,
        inflight_key=key,
        grammar_bcp47="en-US",
        provider="llm",
        checker_identity=ident,
    )
    mock_client = MagicMock()
    mock_client.stopped.return_value = False

    gp.grammar_registry.clear_all()
    try:
        dp = gp.get_persistence(doc_id)
        assert dp is not None
        grammar_queue.note_inflight_generation(key, seq, ident)

        def _chat_and_close(*_args: Any, **_kwargs: Any) -> str:
            dp._teardown()
            return '{"errors": []}'

        mock_client.chat_completion_sync.side_effect = _chat_and_close

        with (
            patch("plugin.writer.locale.grammar_settings.provider", return_value="llm"),
            patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=ident),
            patch("plugin.writer.locale.grammar_settings.detect_language_mode", return_value="off"),
            patch("plugin.framework.config.get_config", return_value=0),
            patch("plugin.framework.config.get_api_config", return_value={}),
            patch("plugin.framework.llm_lanes.grammar_llm_request_gate"),
            patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client),
            patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
        ):
            run_llm_and_cache_batch([item], grammar_queue_instance=grammar_queue)

        assert mock_client.chat_completion_sync.call_count == 1
        assert doc_id not in gp.grammar_registry.doc_persistence_instances
        assert cache_get_sentence("en-US", sentence, checker_identity=ident) is None
        prefix = f"{doc_id}|"
        with grammar_queue._lock:
            assert not any(k.startswith(prefix) for k in grammar_queue._latest_seq)
    finally:
        grammar_queue.forget_document(doc_id)
        gp.grammar_registry.clear_all()


def test_process_grammar_results_skips_ignore_lookup_when_superseded() -> None:
    """IgnoreSet.for_document is not called when every item in the chunk is already superseded."""
    gq = GrammarWorkQueue()
    gq.inflight_superseded = MagicMock(return_value=True)  # type: ignore[method-assign]
    item = _item("Stale sentence.", doc_id="closed-doc-ignore", seq=1, inflight_key="k1")
    ec = _ec(gq=gq)

    with (
        patch("plugin.writer.locale.grammar_worker.IgnoreSet.for_document") as mock_ignore,
        patch("plugin.writer.locale.grammar_worker.get_grammar_status", return_value=MagicMock()),
    ):
        kept = process_grammar_results([(item, item.text)], [[]], "en-US", "en-US", 10, ec)

    assert kept == []
    mock_ignore.assert_not_called()
