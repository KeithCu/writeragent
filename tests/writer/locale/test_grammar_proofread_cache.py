# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for grammar proofread cache (sentence errors, LRU, prefix compaction)."""

from __future__ import annotations

from typing import Any
import pytest
from unittest.mock import MagicMock, patch
from plugin.writer.locale import grammar_ignore_rules as gir
from plugin.writer.locale import grammar_proofread_cache as gc
from plugin.writer.locale.grammar_proofread_locale import (
    fingerprint_for_text,
    normalize_for_sentence_cache,
    sentence_identity_fp,
)

@pytest.fixture(autouse=True)
def clear_cache():
    gc.grammar_registry.clear_all()
    gir.ignore_rules_clear()
    yield
    gc.grammar_registry.clear_all()
    gir.ignore_rules_clear()

def test_sentence_cache_roundtrip() -> None:
    from plugin.writer.locale.grammar_persistence import SentenceCacheEntry, grammar_registry

    assert gc.cache_get_sentence("en-US", "Hello world.") is None
    errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "wa_test"}]
    gc.cache_put_sentence("en-US", "Hello world.", errors)
    entry = next(reversed(grammar_registry.sentence_cache.values()))
    assert isinstance(entry, SentenceCacheEntry)
    assert entry.fingerprint == entry[0]
    assert entry.errors == errors
    got = gc.cache_get_sentence("en-US", "Hello world.")
    assert got is not None
    assert len(got) == 1
    assert got[0]["n_error_start"] == 0
    assert got == errors
    assert gc.cache_get_sentence("fr-FR", "Hello world.") is None


def test_cache_get_sentence_returns_deep_copy() -> None:
    """Mutating a returned error dict or suggestions must not mutate the cached entry."""
    errors = [{"n_error_start": 0, "n_error_length": 5, "suggestions": ["first"]}]
    gc.cache_put_sentence("en-US", "Hello copy test.", errors)

    got1 = gc.cache_get_sentence("en-US", "Hello copy test.")
    assert got1 is not None
    got1[0]["n_error_start"] = 999
    got1[0]["suggestions"].append("second")

    got2 = gc.cache_get_sentence("en-US", "Hello copy test.")
    assert got2 is not None
    assert got2[0]["n_error_start"] == 0
    assert got2[0]["suggestions"] == ["first"]


def test_sentence_cache_trailing_whitespace() -> None:
    """'Hello.' and 'Hello. ' share the same cache key (preserved behavior)."""
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": 0, "n_error_length": 5}])
    got = gc.cache_get_sentence("en-US", "Hello. ")
    assert got is not None
    assert len(got) == 1

def test_normalize_for_sentence_cache() -> None:
    """Test that first terminator is preserved but additional trailing punctuation is ignored."""
    norm = normalize_for_sentence_cache
    assert norm("Hello.") == "Hello."
    assert norm("Hello. ") == "Hello."
    assert norm("Hello...") == "Hello."
    assert norm("Hello....") == "Hello."
    assert norm("Hello?") == "Hello?"
    assert norm("Hello?...") == "Hello?"
    assert norm("Hello?!!") == "Hello?"
    assert norm("Are you there?") == "Are you there?"
    assert norm("Are you there?!") == "Are you there?"
    assert norm("Really!!!") == "Really!"
    assert norm("Wait……") == "Wait\u2026"
    assert norm("结束。") == "结束。"
    assert norm("结束。！？") == "结束。"
    assert norm("Hello, world.") == "Hello, world."
    assert norm("What? No!") == "What? No!"
    assert norm("") == ""
    assert norm("   ") == ""
    assert norm("Hello world") == "Hello world"
    assert norm("Hello. world") == "Hello. world"
    assert norm("Hello?\n") == "Hello?"
    assert norm("Done!  \t") == "Done!"

def test_sentence_cache_trailing_punctuation() -> None:
    """Test cache behavior with first-terminator preservation."""
    errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "test"}]
    gc.cache_put_sentence("en-US", "Hello.", errors)
    got1 = gc.cache_get_sentence("en-US", "Hello...")
    assert got1 is not None
    assert len(got1) == 1
    gc.cache_put_sentence("en-US", "Hello?", errors)
    got2 = gc.cache_get_sentence("en-US", "Hello?...!!")
    assert got2 is not None
    assert len(got2) == 1
    assert gc.cache_get_sentence("en-US", "Hello?") is not None

def test_sentence_cache_trailing_punctuation_clipping() -> None:
    """Test that errors only on redundant trailing punctuation are clipped."""
    errors = [{"n_error_start": 6, "n_error_length": 3}]
    gc.cache_put_sentence("en-US", "Hello....", errors)
    got = gc.cache_get_sentence("en-US", "Hello.")
    assert got is not None
    assert len(got) == 0, "Error beyond canonical length should be clipped"
    gc.cache_put_sentence("en-US", "Hi there....", [{"n_error_start": 3, "n_error_length": 10}])
    got2 = gc.cache_get_sentence("en-US", "Hi there.")
    assert got2 is not None
    assert len(got2) == 1
    assert got2[0]["n_error_start"] == 3
    assert got2[0]["n_error_length"] == 6
    gc.cache_put_sentence("en-US", "Bad grammar...", [{"n_error_start": 0, "n_error_length": 3}])
    got3 = gc.cache_get_sentence("en-US", "Bad grammar.")
    assert got3 is not None
    assert len(got3) == 1
    assert got3[0]["n_error_length"] == 3

def test_sentence_cache_keeps_zero_width_insert() -> None:
    """An in-window Harper insert must not be stored as a clean sentence."""
    errors = [
        {
            "n_error_start": 5,
            "n_error_length": 0,
            "suggestions": [" "],
            "rule_identifier": "harper||MissingSpace",
            "wrong": "",
            "correct": " ",
        }
    ]
    gc.cache_put_sentence("en-US", "Hello.world", errors)
    got = gc.cache_get_sentence("en-US", "Hello.world")
    assert got is not None
    assert len(got) == 1
    assert got[0]["n_error_start"] == 5
    assert got[0]["n_error_length"] == 0
    assert got[0]["suggestions"] == [" "]
    assert got[0]["rule_identifier"] == "harper||MissingSpace"

    at_end = [{"n_error_start": 6, "n_error_length": 0, "suggestions": ["!"], "rule_identifier": "harper||Punctuation"}]
    gc.cache_put_sentence("en-US", "Hello.", at_end)
    got_end = gc.cache_get_sentence("en-US", "Hello.")
    assert got_end is not None
    assert len(got_end) == 1
    assert got_end[0]["n_error_start"] == 6
    assert got_end[0]["n_error_length"] == 0
    assert got_end[0]["suggestions"] == ["!"]
    assert got_end[0]["rule_identifier"] == "harper||Punctuation"


def test_sentence_cache_drops_invalid_zero_width() -> None:
    """Negative, non-int, bool, and past-the-end points are not inserts."""
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": 7, "n_error_length": 0, "rule_identifier": "x"}])
    assert gc.cache_get_sentence("en-US", "Hello.") == []
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": -1, "n_error_length": 0, "rule_identifier": "x"}])
    assert gc.cache_get_sentence("en-US", "Hello.") == []
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": True, "n_error_length": 0, "rule_identifier": "x"}])
    assert gc.cache_get_sentence("en-US", "Hello.") == []
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": "5", "n_error_length": 0, "rule_identifier": "x"}])
    assert gc.cache_get_sentence("en-US", "Hello.") == []
    gc.cache_put_sentence("en-US", "Hello.", [{"n_error_start": 1, "n_error_length": False, "rule_identifier": "x"}])
    assert gc.cache_get_sentence("en-US", "Hello.") == []


def test_sentence_cache_different_first_terminator_no_cross_hit() -> None:
    """Sentences with different first terminators must not share cache."""
    gc.cache_put_sentence("en-US", "Done.", [{"n_error_start": 0, "n_error_length": 4}])
    assert gc.cache_get_sentence("en-US", "Done?") is None
    assert gc.cache_get_sentence("en-US", "Done!") is None
    assert gc.cache_get_sentence("en-US", "Done.") is not None

def test_ignore_rules_snapshot() -> None:
    gir.ignore_rule_add("rule_a")
    assert "rule_a" in gir.ignored_rules_snapshot()
    gir.ignore_rules_clear()
    assert gir.ignored_rules_snapshot() == set()

def test_sentence_cache_incomplete_prefix_compaction() -> None:
    """Incomplete growing prefixes collapse to one LRU entry (newest wins)."""
    errors = [{"n_error_start": 0, "n_error_length": 3, "rule_identifier": "test"}]
    gc.cache_put_sentence("en-US", "The", errors)
    gc.cache_put_sentence("en-US", "The qu", errors)
    gc.cache_put_sentence("en-US", "The quick", errors)
    gc.cache_put_sentence("en-US", "The quick brown", errors)
    assert gc.cache_get_sentence("en-US", "The") is None
    assert gc.cache_get_sentence("en-US", "The qu") is None
    assert gc.cache_get_sentence("en-US", "The quick") is None
    got = gc.cache_get_sentence("en-US", "The quick brown")
    assert got is not None
    assert len(got) == 1
    gc.cache_put_sentence("en-US", "The quick brown fox.", errors)
    assert gc.cache_get_sentence("en-US", "The quick brown fox.") is not None
    assert gc.cache_get_sentence("en-US", "The quick brown") is not None

def test_sentence_cache_complete_not_evicted() -> None:
    """Complete sentences are protected from eviction by incomplete ones."""
    errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "test"}]
    gc.cache_put_sentence("en-US", "Hello world.", errors)
    gc.cache_put_sentence("en-US", "Hello world", errors)
    gc.cache_put_sentence("en-US", "Hello world is", errors)
    assert gc.cache_get_sentence("en-US", "Hello world.") is not None

def test_sentence_cache_locale_isolation() -> None:
    """Different locales do not interfere with prefix compaction."""
    errors = [{"n_error_start": 0, "n_error_length": 3, "rule_identifier": "test"}]
    gc.cache_put_sentence("en-US", "Hello", errors)
    gc.cache_put_sentence("fr-FR", "Bonjour", errors)
    gc.cache_put_sentence("en-US", "Hello there", errors)
    assert gc.cache_get_sentence("en-US", "Hello") is None
    assert gc.cache_get_sentence("fr-FR", "Bonjour") is not None

def test_should_evict_incomplete_prefix_predecessor() -> None:
    errors = [{"n_error_start": 0, "n_error_length": 2}]
    gc.cache_put_sentence("en-US", "Hello", errors)
    gc.cache_put_sentence("en-US", "Hell", errors)
    assert gc.cache_get_sentence("en-US", "Hello") is not None
    assert gc.cache_get_sentence("en-US", "Hell") is not None

    gc.cache_put_sentence("en-US", "same", errors)
    gc.cache_put_sentence("en-US", "same", errors)
    assert gc.cache_get_sentence("en-US", "same") is not None

def test_whitespace_normalization_cache_key() -> None:
    """Test cache key normalization: whitespace + trailing punctuation after first terminator."""
    key1 = sentence_identity_fp("Hello.")
    key2 = sentence_identity_fp("Hello. ")
    key3 = sentence_identity_fp("Hello.\n")
    key4 = sentence_identity_fp("Hello...")
    key5 = sentence_identity_fp("Hello?...")
    key6 = sentence_identity_fp("Hello?")
    assert key1 == key2 == key3 == key4
    assert key5 == key6
    assert key1 != key6

def test_cache_persistence_fallback() -> None:
    """Test that cache_get_sentence falls back to persistence and populates memory cache."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence

    mock_p = MagicMock(spec=DocumentPersistence)
    errors = [{"wrong": "test", "correct": "TEST", "n_error_start": 0, "n_error_length": 4}]
    mock_p.get.return_value = errors

    with patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=mock_p):
        # 1. Get from persistence (memory miss)
        got = gc.cache_get_sentence("en-US", "Persistence test.", doc_id="doc1")
        assert got == errors
        mock_p.get.assert_called_once()

        # 2. Subsequent call should hit memory (mock_p.get NOT called again)
        got2 = gc.cache_get_sentence("en-US", "Persistence test.", doc_id="doc1")
        assert got2 == errors
        assert mock_p.get.call_count == 1


def test_document_mode_populates_memory_cache() -> None:
    """When a doc_id is set, it uses document persistence but still populates memory cache for speed."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence

    mock_p = MagicMock(spec=DocumentPersistence)
    mock_p.get.return_value = [{"n_error_start": 0, "n_error_length": 1, "rule_identifier": "t"}]

    with patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=mock_p) as mock_gp:
        got = gc.cache_get_sentence("en-US", "Hello.", doc_id="uid-1")
        assert got is not None
        assert len(gc.grammar_registry.sentence_cache) == 1
        mock_gp.assert_called_once_with("uid-1")


def test_l1_miss_across_checker_identity() -> None:
    """Harper and LLM identities do not share L1 rows for the same sentence."""
    errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "harper||SpellCheck"}]
    gc.cache_put_sentence("en-US", "Same sentence here.", errors, checker_identity="harper")
    assert gc.cache_get_sentence("en-US", "Same sentence here.", checker_identity="llm:gpt-test") is None
    got = gc.cache_get_sentence("en-US", "Same sentence here.", checker_identity="harper")
    assert got is not None
    assert got[0]["rule_identifier"] == "harper||SpellCheck"


def test_cross_document_l1_cache_hit() -> None:
    """Doc B hits Tier-1 global LRU after Doc A checked the same sentence (copy-paste scenario)."""

    errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "wa_test"}]
    mock_p_a = MagicMock()
    mock_p_b = MagicMock()
    mock_p_b.get.return_value = None

    def _get_persistence(doc_id: str, **kwargs: object) -> MagicMock | None:
        if doc_id == "doc-a":
            return mock_p_a
        if doc_id == "doc-b":
            return mock_p_b
        return None

    with patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", side_effect=_get_persistence):
        gc.cache_put_sentence("en-US", "Same sentence here.", errors, doc_id="doc-a")
        mock_p_a.put.assert_called_once()
        got = gc.cache_get_sentence("en-US", "Same sentence here.", doc_id="doc-b")
        assert got is not None
        assert len(got) == 1
        mock_p_b.get.assert_not_called()


def test_l1_hit_records_session_accessed_for_doc() -> None:
    """When a sentence hits L1 memory with a doc_id, it marks the sentence as session accessed for that doc."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence

    model = MagicMock()
    with patch("plugin.doc.udprops.get_document_property", return_value=None):
        dp = DocumentPersistence("doc-track", model=model)

    with patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=dp):
        gc.cache_put_sentence("en-US", "Track me.", [])
        assert len(dp._session_accessed) == 0

        got = gc.cache_get_sentence("en-US", "Track me.", doc_id="doc-track")
        assert got == []
        fp = sentence_identity_fp("Track me.")
        assert ("en-US", fp) in dp._session_accessed


def test_cross_document_l1_hit_persists_to_second_doc_l2() -> None:
    """Doc B hitting Doc A's L1 entry writes the sentence into Doc B's saved udprop."""
    import json
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_proofread_locale import GRAMMAR_DOC_CACHE_UDPROP

    sentence = "Shared boilerplate sentence."
    fp = sentence_identity_fp(sentence)
    errors = [{"n_error_start": 0, "n_error_length": 6, "rule_identifier": "wa_shared"}]
    saved: dict[str, dict[str, str]] = {"doc-a": {}, "doc-b": {}}

    def _fake_set(model: Any, prop: str, val: str) -> bool:
        saved[model.tag][prop] = val
        return True

    model_a = MagicMock()
    model_a.tag = "doc-a"
    model_b = MagicMock()
    model_b.tag = "doc-b"

    gp.grammar_registry.clear_all()
    try:
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp_a = gp.get_persistence("doc-a", model=model_a)
            dp_b = gp.get_persistence("doc-b", model=model_b)
        assert dp_a is not None and dp_b is not None

        gc.cache_put_sentence("en-US", sentence, errors, doc_id="doc-a", checker_identity="llm:test-model")
        got = gc.cache_get_sentence("en-US", sentence, doc_id="doc-b", checker_identity="llm:test-model")
        assert got is not None and len(got) == 1

        with patch("plugin.doc.udprops.set_document_property", side_effect=_fake_set):
            dp_a._persist_to_udprops()
            dp_b._persist_to_udprops()

        payload_a = json.loads(saved["doc-a"][GRAMMAR_DOC_CACHE_UDPROP])
        payload_b = json.loads(saved["doc-b"][GRAMMAR_DOC_CACHE_UDPROP])
        assert fp in payload_a["locales"]["en-US"]["bad"]
        assert fp in payload_b["locales"]["en-US"]["bad"]
    finally:
        gp.grammar_registry.clear_all()


def test_l1_hit_keeps_doc_legacy_row() -> None:
    """An L1 hit adopts Doc B's own legacy v2/v3 row instead of overwriting it."""
    from plugin.writer.locale import grammar_persistence as gp

    sentence = "Legacy sentence text."
    fp = sentence_identity_fp(sentence)
    l1_errors = [{"n_error_start": 0, "n_error_length": 6, "rule_identifier": "wa_from_l1"}]
    legacy_errors = [{"n_error_start": 0, "n_error_length": 6, "rule_identifier": "wa_from_legacy"}]

    gp.grammar_registry.clear_all()
    try:
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.get_persistence("doc-legacy", model=MagicMock())
        assert dp is not None
        dp.ensure_identity("llm:test-model")
        dp._entries[fp] = {gp._LEGACY_LOCALE: legacy_errors}

        gc.cache_put_sentence("en-US", sentence, l1_errors, checker_identity="llm:test-model")
        gc.cache_get_sentence("en-US", sentence, doc_id="doc-legacy", checker_identity="llm:test-model")

        assert dp.get(fp, "en-US") == legacy_errors
    finally:
        gp.grammar_registry.clear_all()


def test_recheck_active_document_grammar_supersedes_inflight_generations() -> None:
    """Recheck supersedes in-flight complete sentences so the post-Recheck enqueue runs."""
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_work_queue import grammar_queue, next_enqueue_seq

    doc_id = "doc-recheck-seq"
    key = f"{doc_id}|en-US|sent-fp"
    ident = "llm:test-model"
    model = object()
    gp.grammar_registry.clear_all()
    try:
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            p = gp.DocumentPersistence(doc_id, model=model)
        gp.grammar_registry.doc_persistence_instances[doc_id] = p

        seq1 = next_enqueue_seq()
        assert grammar_queue.note_inflight_generation(key, seq1, ident) is False
        with (
            patch("plugin.writer.locale.grammar_proofread_cache.get_active_document", return_value=model),
            patch("plugin.framework.uno_context.get_runtime_uid", return_value="uid-recheck"),
            patch.object(p, "_persist_to_udprops"),
        ):
            gc.recheck_active_document_grammar(MagicMock())

        assert grammar_queue.inflight_superseded(key, seq1) is True
        seq2 = next_enqueue_seq()
        assert grammar_queue._keep_current_complete_generation(key, seq2, ident) is False
        assert grammar_queue.inflight_superseded(key, seq2) is False
    finally:
        grammar_queue.forget_document(doc_id)
        gp.grammar_registry.clear_all()


def test_dump_grammar_cache_for_recheck_clears_l1_and_active_l2_only() -> None:
    """Recheck dumps all of L1 but only the active document's L2 rows."""
    from plugin.writer.locale import grammar_persistence as gp

    ctx = MagicMock()
    model_a = object()
    model_b = object()
    gp.grammar_registry.clear_all()
    try:
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            pa = gp.DocumentPersistence("doc-a", model=model_a)
            pb = gp.DocumentPersistence("doc-b", model=model_b)
        gp.grammar_registry.doc_persistence_instances["doc-a"] = pa
        gp.grammar_registry.doc_persistence_instances["doc-b"] = pb
        pa.put("fp_a", "en-US", [{"n_error_start": 0, "n_error_length": 1}])
        pb.put("fp_b", "en-US", [{"n_error_start": 0, "n_error_length": 1}])
        gc.cache_put_sentence("en-US", "Hello there everyone.", [{"n_error_start": 0, "n_error_length": 1}])
        assert gc.cache_get_sentence("en-US", "Hello there everyone.") is not None

        def fake_uid(model: object) -> str:
            if model is model_a:
                return "uid-a"
            if model is model_b:
                return "uid-b"
            return ""

        with (
            patch("plugin.writer.locale.grammar_proofread_cache.get_active_document", return_value=model_a),
            patch("plugin.framework.uno_context.get_runtime_uid", side_effect=fake_uid),
            patch.object(pa, "_persist_to_udprops"),
        ):
            gc.recheck_active_document_grammar(ctx)

        assert gc.cache_get_sentence("en-US", "Hello there everyone.") is None
        assert "fp_a" not in pa._entries
        assert "fp_b" in pb._entries
    finally:
        gp.grammar_registry.clear_all()


def test_recheck_active_document_grammar_broadcasts_from_live_proofreader() -> None:
    from plugin.writer.locale.grammar_persistence import grammar_registry

    class _Live:
        def __init__(self) -> None:
            self.broadcast_proofread_again = MagicMock()

    pr = _Live()
    grammar_registry.register_live_proofreader(pr)
    try:
        with patch("plugin.writer.locale.grammar_proofread_cache.get_active_document", return_value=None):
            gc.recheck_active_document_grammar(MagicMock())
        pr.broadcast_proofread_again.assert_called_once()
    finally:
        grammar_registry.live_proofreaders.discard(pr)


def test_l2_same_sentence_is_locale_specific() -> None:
    """L1 miss must not serve another CharLocale's L2 errors or good row."""
    from plugin.writer.locale.grammar_persistence import DocumentPersistence

    model = MagicMock()
    with patch("plugin.doc.udprops.get_document_property", return_value=None):
        dp = DocumentPersistence("doc-locales", model=model)
    en_errors = [{"n_error_start": 0, "n_error_length": 5, "rule_identifier": "en-rule"}]
    fr_errors = [{"n_error_start": 1, "n_error_length": 2, "rule_identifier": "fr-rule"}]
    with patch("plugin.writer.locale.grammar_proofread_cache.get_persistence", return_value=dp):
        gc.cache_put_sentence("en-US", "Bonjour.", en_errors, doc_id="doc-locales")
        gc.cache_put_sentence("fr-FR", "Bonjour.", fr_errors, doc_id="doc-locales")
        gc.cache_put_sentence("en-US", "Clean sentence.", [], doc_id="doc-locales")
        gc.dump_l1_sentence_cache()
        got_en = gc.cache_get_sentence("en-US", "Bonjour.", doc_id="doc-locales")
        got_fr = gc.cache_get_sentence("fr-FR", "Bonjour.", doc_id="doc-locales")
        got_clean_fr = gc.cache_get_sentence("fr-FR", "Clean sentence.", doc_id="doc-locales")
        got_clean_en = gc.cache_get_sentence("en-US", "Clean sentence.", doc_id="doc-locales")
    assert got_en is not None and got_en[0]["rule_identifier"] == "en-rule"
    assert got_fr is not None and got_fr[0]["rule_identifier"] == "fr-rule"
    assert got_clean_fr is None
    assert got_clean_en == []


def test_cache_get_sentence_hashes_once() -> None:
    real = fingerprint_for_text
    with patch("plugin.writer.locale.grammar_proofread_locale.fingerprint_for_text", wraps=real) as fp_mock:
        assert gc.cache_get_sentence("en-US", "Hello.") is None
    assert fp_mock.call_count == 1


def test_store_sentence_result_normalizes_caches_and_filters() -> None:
    ctx = MagicMock()
    raw = [
        {"wrong": "is", "correct": "are", "n_error_start": 5, "n_error_length": 2, "rule_identifier": "harper||Grammar", "suggestions": ["are"]},
        {"wrong": "they", "correct": "They", "n_error_start": 0, "n_error_length": 4, "rule_identifier": "harper||Ignored", "suggestions": ["They"]},
    ]
    with (
        patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value={"Ignored"}),
        patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=set()),
    ):
        active = gc.store_sentence_result(ctx, "d1", "en-US", "they is here.", raw, "harper")
    assert len(active) == 1
    assert active[0]["rule_identifier"] == "harper||Grammar"
    # Cached payload contains all normalized errors
    cached = gc.cache_get_sentence("en-US", "they is here.", doc_id="d1", checker_identity="harper")
    assert cached is not None
    assert len(cached) == 2
