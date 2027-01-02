# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for grammar_work_queue.py."""

from __future__ import annotations

import threading
from typing import Any


from plugin.writer.locale.grammar_obs import GrammarStatus
from plugin.writer.locale.grammar_work_queue import (
    GrammarWorkItem,
    GrammarWorkQueue,
    enqueue_misses,
)
from unittest.mock import MagicMock, patch


def _item(seq: int, key: str = "d|en-US|k1", *, partial: bool = False, text: str = "x") -> GrammarWorkItem:
    return GrammarWorkItem(
        ctx=None,
        text=text,
        grammar_bcp47="en-US",
        partial_sentence=partial,
        doc_id="d",
        inflight_key=key,
        enqueue_seq=seq,
    )


def _make_item(
    text: str,
    *,
    doc_id: str = "doc1",
    locale: str = "en-US",
    seq: int = 1,
    inflight_key: str = "",
    provider: str = "",
    checker_identity: str = "",
) -> GrammarWorkItem:
    """Helper to build a work item with sensible defaults."""
    if not inflight_key:
        inflight_key = f"{doc_id}|{locale}|k1"
    return GrammarWorkItem(
        ctx=None,
        text=text,
        grammar_bcp47=locale,
        partial_sentence=False,
        doc_id=doc_id,
        inflight_key=inflight_key,
        enqueue_seq=seq,
        provider=provider,
        checker_identity=checker_identity,
    )


def test_grammar_inflight_key_complete_uses_full_fingerprint() -> None:
    from plugin.writer.locale.grammar_proofread_locale import fingerprint_for_text
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key

    text = "Hello world."
    assert grammar_inflight_key("doc1", "en-US", text, is_complete=True) == f"doc1|en-US|{fingerprint_for_text(text)}"


def test_grammar_inflight_key_incomplete_stable() -> None:
    from plugin.writer.locale.grammar_work_queue import grammar_inflight_key

    key = grammar_inflight_key("doc1", "en-US", "H", is_complete=False)
    assert key == "doc1|en-US|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    assert key == grammar_inflight_key("doc1", "en-US", "Hello world", is_complete=False)

def test_drain_loop_dispatches_highest_seq_for_same_key() -> None:
    """Drain loop collapses items with the same key to the highest enqueue_seq (seqs 1, 3, 2 -> 3)."""

    q = GrammarWorkQueue()
    key = "doc1|en-US|k1"
    items = [
        _item(1, key=key, partial=False),
        _item(3, key=key, partial=False, text="first 3"),
        _item(3, key=key, partial=False, text="second 3"),
        _item(2, key=key, partial=False),
    ]
    drained: list[list[GrammarWorkItem]] = []
    drain_done = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        q.stop()
        drain_done.set()

    for it in items:
        q._q.put(it)

    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01):
        q._ensure_workers()
        assert drain_done.wait(timeout=2.0)

    assert len(drained) == 1
    assert len(drained[0]) == 1
    assert drained[0][0].enqueue_seq == 3
    assert drained[0][0].text == "first 3"


def test_drain_loop_distinct_keys_both_dispatch() -> None:
    """Distinct inflight keys both survive drain accumulation without cross-key prefix dropping."""

    q = GrammarWorkQueue()
    items = [
        GrammarWorkItem(
            ctx=None,
            text="No.",
            grammar_bcp47="en-US",
            partial_sentence=False,
            doc_id="doc1",
            inflight_key="doc1|en-US|0",
            enqueue_seq=1,
        ),
        GrammarWorkItem(
            ctx=None,
            text="No problem today.",
            grammar_bcp47="en-US",
            partial_sentence=False,
            doc_id="doc1",
            inflight_key="doc1|en-US|4",
            enqueue_seq=2,
        ),
    ]
    drained: list[list[GrammarWorkItem]] = []
    drain_done = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        q.stop()
        drain_done.set()

    for it in items:
        q._q.put(it)

    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01):
        q._ensure_workers()
        assert drain_done.wait(timeout=2.0)

    assert len(drained) == 1
    assert len(drained[0]) == 2
    assert {it.text for it in drained[0]} == {"No.", "No problem today."}


def test_enqueue_updates_latest_seq_and_handles_out_of_order() -> None:
    """Incomplete drafts advance latest_seq. An older seq does not replace a newer one."""
    q = GrammarWorkQueue()
    key = "d|en-US|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    with patch.object(q, "_ensure_workers"):
        q.enqueue(_item(10, key=key, partial=True, text="Hel"))
        assert q._latest_seq[key] == 10

        q.enqueue(_item(5, key=key, partial=True, text="He"))
        assert q._latest_seq[key] == 10

        q.enqueue(_item(15, key=key, partial=True, text="Hello"))
        assert q._latest_seq[key] == 15
        assert q.inflight_superseded(key, 10) is True


def test_complete_reenqueue_keeps_current_generation() -> None:
    """A later enqueue of the same complete sentence does not supersede the first."""
    q = GrammarWorkQueue()
    key = "doc|en-US|same"
    text = "Same sentence."
    with patch.object(q, "_ensure_workers"):
        q.enqueue(_item(1, key=key, partial=False, text=text))
        q.enqueue(_item(2, key=key, partial=False, text=text))
        assert q._latest_seq[key] == 1
        assert q.inflight_superseded(key, 1) is False
        assert q.inflight_superseded(key, 2) is False
        assert q._q.qsize() == 2

        q.note_inflight_generation(key, 8, "")
        assert q._latest_seq[key] == 8
        assert q.inflight_superseded(key, 1) is True
        q.enqueue(_item(9, key=key, partial=False, text=text))
        assert q._latest_seq[key] == 8


def test_complete_reenqueue_new_checker_identity_supersedes() -> None:
    """A new checker identity supersedes the complete sentence's current generation.

    The same sentence under the same checker still keeps that generation, so
    the previous checker's in-flight item is the one that goes stale.
    """
    q = GrammarWorkQueue()
    key = "doc|en-US|same"
    text = "Same sentence."
    with patch.object(q, "_ensure_workers"):
        q.enqueue(_make_item(text, seq=1, inflight_key=key, checker_identity="llm:model-a"))
        q.enqueue(_make_item(text, seq=2, inflight_key=key, checker_identity="languagetool"))
        assert q.inflight_superseded(key, 1) is True
        q.enqueue(_make_item(text, seq=3, inflight_key=key, checker_identity="languagetool"))
        assert q.inflight_superseded(key, 2) is False


# The drain-loop dict accumulator (this test) plus _latest_seq guards
# collapse same-key items and supersede older generations.


def test_drain_loop_collapses_same_key_items_during_burst() -> None:
    """Completes and partials are dispatched in separate batches.
    Completes coalesce for GRAMMAR_COMPLETE_COALESCE_S, while partials
    debounce for GRAMMAR_WORKER_PAUSE_TIMEOUT_S. Same-key collapse still holds.
    """

    q = GrammarWorkQueue()
    incomplete_key = "doc1|en-US|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    complete_a = "doc1|en-US|complete-a"
    complete_b = "doc1|en-US|complete-b"

    items = [
        _item(1, key=incomplete_key, partial=True),
        _item(2, key=complete_a, partial=False),
        _item(3, key=incomplete_key, partial=True),
        _item(4, key=complete_b, partial=False),
        _item(5, key=incomplete_key, partial=True),
    ]

    drained: list[list[GrammarWorkItem]] = []
    drain_done = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        if len(drained) == 2:
            q.stop()
            drain_done.set()

    for it in items:
        q._q.put(it)

    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_WORKER_PAUSE_TIMEOUT_S", 0.05), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01):
        q._ensure_workers()
        assert drain_done.wait(timeout=2.0), "drain loop did not run both batches"

    assert len(drained) == 2
    # Batch 1: completes
    completes_batch = drained[0]
    assert {item.inflight_key for item in completes_batch} == {complete_a, complete_b}
    by_key_completes = {item.inflight_key: item for item in completes_batch}
    assert by_key_completes[complete_a].enqueue_seq == 2
    assert by_key_completes[complete_b].enqueue_seq == 4

    # Batch 2: partials (highest seq 5 kept)
    partials_batch = drained[1]
    assert len(partials_batch) == 1
    assert partials_batch[0].inflight_key == incomplete_key
    assert partials_batch[0].enqueue_seq == 5


def test_drain_loop_complete_latency_under_one_second() -> None:
    """One complete item is handed to the batch runner well under a second (does not wait for 1.0s pause)."""

    q = GrammarWorkQueue()
    drained: list[list[GrammarWorkItem]] = []
    done_evt = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        q.stop()
        done_evt.set()

    with (
        patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run),
        patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_WORKER_PAUSE_TIMEOUT_S", 30.0),
    ):
        # A 30s pause makes any debounce of complete items miss the 2s wait below.
        q._ensure_workers()
        q.enqueue(_item(1, key="doc1|en-US|complete-1", partial=False))
        assert done_evt.wait(timeout=2.0)
    assert len(drained) == 1
    assert drained[0][0].enqueue_seq == 1


def test_drain_loop_partial_debounces_until_quiet_period() -> None:
    """Partial enqueues every 50ms for less than the pause produce no call; after quiet period, one call with newest seq."""
    import time

    q = GrammarWorkQueue()
    drained: list[list[GrammarWorkItem]] = []
    done_evt = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        q.stop()
        done_evt.set()

    key = "doc1|en-US|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_WORKER_PAUSE_TIMEOUT_S", 0.2):
        q._ensure_workers()
        # Send 3 partial enqueues spaced by 50ms (total 100ms < 200ms pause)
        for seq in (1, 2, 3):
            q.enqueue(_item(seq, key=key, partial=True))
            time.sleep(0.05)
            assert len(drained) == 0

        assert done_evt.wait(timeout=2.0)

    assert len(drained) == 1
    assert drained[0][0].enqueue_seq == 3


def test_drain_loop_complete_dispatched_while_partial_pending() -> None:
    """A complete item is dispatched while partial enqueues are still resetting the partial deadline."""
    import time

    q = GrammarWorkQueue()
    drained: list[list[GrammarWorkItem]] = []
    complete_done = threading.Event()
    all_done = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        drained.append(list(group_items))
        if len(drained) == 1:
            complete_done.set()
        elif len(drained) == 2:
            q.stop()
            all_done.set()

    incomplete_key = "doc1|en-US|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    complete_key = "doc1|en-US|complete-key"

    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_WORKER_PAUSE_TIMEOUT_S", 0.4):
        q._ensure_workers()
        q.enqueue(_item(1, key=incomplete_key, partial=True))
        time.sleep(0.02)
        q.enqueue(_item(2, key=complete_key, partial=False))

        assert complete_done.wait(timeout=0.25), "Complete was not dispatched while partial was pending"
        assert len(drained) == 1
        assert drained[0][0].inflight_key == complete_key

        assert all_done.wait(timeout=1.0)
        assert len(drained) == 2
        assert drained[1][0].inflight_key == incomplete_key


def test_drain_loop_exception_resilience() -> None:
    """A raising batch runner does not prevent a later item on that same worker from running."""

    q = GrammarWorkQueue()
    calls: list[int] = []
    first_failed = threading.Event()
    second_done = threading.Event()

    def fake_run(group_items, *, grammar_queue_instance=None):
        seq = group_items[0].enqueue_seq
        calls.append(seq)
        if seq == 1:
            first_failed.set()
            raise RuntimeError("Boom!")
        if seq == 2:
            q.stop()
            second_done.set()

    with patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", side_effect=fake_run), \
         patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01):
        q._ensure_workers()
        q.enqueue(_item(1, key="k1", partial=False))
        assert first_failed.wait(timeout=2.0)
        q.enqueue(_item(2, key="k2", partial=False))
        assert second_done.wait(timeout=2.0)

    assert calls == [1, 2]


def test_inflight_superseded() -> None:
    q = GrammarWorkQueue()
    q._latest_seq["k"] = 9
    assert q.inflight_superseded("k", 7) is True
    assert q.inflight_superseded("k", 9) is False
    assert q.inflight_superseded("other", 1) is False


def test_note_inflight_generation_publishes_key_and_keeps_newer() -> None:
    """A retarget records its key. An older seq does not erase a newer one."""
    q = GrammarWorkQueue()
    assert q.note_inflight_generation("doc|fr-FR|abc", 4, "") is False
    assert q.inflight_superseded("doc|fr-FR|abc", 4) is False
    assert q.inflight_superseded("doc|fr-FR|abc", 3) is True
    assert q.note_inflight_generation("doc|fr-FR|abc", 2, "") is True
    assert q._latest_seq["doc|fr-FR|abc"] == 4
    assert q.note_inflight_generation("doc|fr-FR|abc", 8, "") is False
    assert q.inflight_superseded("doc|fr-FR|abc", 4) is True


def test_done_status_deferred_until_last_parallel_batch() -> None:
    status = GrammarStatus()
    emitted: list[str] = []

    def capture_done(text: str, **kwargs: object) -> None:
        emitted.append(str(kwargs.get("result") or text))

    status.done = capture_done  # type: ignore[method-assign]
    status.begin_status_cycle()
    status.begin_status_cycle()
    status.record_done_status("a", result="first")
    status.end_status_cycle()
    assert emitted == []
    status.record_done_status("b", result="second")
    status.end_status_cycle()
    assert emitted == ["second"]


def test_ensure_workers_spawns_up_to_config() -> None:
    q = GrammarWorkQueue()
    started: list[str] = []

    def track_thread(*_args, **kwargs):
        started.append(kwargs["name"])
        mock_t = MagicMock()
        mock_t.start = MagicMock()
        return mock_t

    def sleep_unlocked(_sec: float) -> None:
        assert not q._lock.locked()

    with patch("plugin.writer.locale.grammar_proofread_locale.grammar_max_in_flight", return_value=3), \
         patch("plugin.writer.locale.grammar_work_queue.threading.Thread", side_effect=track_thread), \
         patch("plugin.writer.locale.grammar_work_queue.time.sleep", side_effect=sleep_unlocked) as sleep_mock:
        q._ensure_workers()
    assert sleep_mock.call_count == 0
    assert q._worker_count == 3
    assert started == ["writeragent-grammar-queue-0", "writeragent-grammar-queue-1", "writeragent-grammar-queue-2"]
    # Idempotent: second call does not spawn more when count already matches desired.
    with patch("plugin.writer.locale.grammar_proofread_locale.grammar_max_in_flight", return_value=3), \
         patch("plugin.writer.locale.grammar_work_queue.threading.Thread", side_effect=track_thread):
        q._ensure_workers()
    assert q._worker_count == 3
    assert len(started) == 3


# ---------------------------------------------------------------------------
# Tests for filter_stale_and_group
# ---------------------------------------------------------------------------

def test_filter_stale_and_group_skips_stale() -> None:
    items = [_item(1, key="k1"), _item(2, key="k2"), _item(3, key="k3")]
    q = GrammarWorkQueue()
    q._latest_seq["k2"] = 3
    groups = q.filter_stale_and_group(items)
    all_items = [it for g in groups.values() for it in g]
    assert len(all_items) == 2
    keys = {it.inflight_key for it in all_items}
    assert "k2" not in keys


def test_filter_stale_and_group_groups_by_doc_locale() -> None:
    a = _make_item("S1.", doc_id="doc_a", locale="en-US", seq=1, inflight_key="a1")
    b = _make_item("S2.", doc_id="doc_b", locale="fr-FR", seq=2, inflight_key="b1")
    c = _make_item("S3.", doc_id="doc_a", locale="en-US", seq=3, inflight_key="a2")
    q = GrammarWorkQueue()
    groups = q.filter_stale_and_group([a, b, c])
    assert ("doc_a", "en-US", "", "") in groups
    assert ("doc_b", "fr-FR", "", "") in groups
    assert len(groups[("doc_a", "en-US", "", "")]) == 2
    assert len(groups[("doc_b", "fr-FR", "", "")]) == 1


def test_filter_stale_and_group_splits_harper_and_llm() -> None:
    h = _make_item("S1.", doc_id="doc_a", locale="en-US", seq=1, inflight_key="h1", provider="harper", checker_identity="harper")
    llm_item = _make_item("S2.", doc_id="doc_a", locale="en-US", seq=2, inflight_key="l1", provider="llm", checker_identity="llm:model-x")
    q = GrammarWorkQueue()
    groups = q.filter_stale_and_group([h, llm_item])
    assert ("doc_a", "en-US", "harper", "harper") in groups
    assert ("doc_a", "en-US", "llm", "llm:model-x") in groups
    assert len(groups) == 2


def test_filter_stale_and_group_all_stale_returns_empty() -> None:
    items = [_item(1), _item(2)]
    q = GrammarWorkQueue()
    q._latest_seq["d|en-US|k1"] = 10
    groups = q.filter_stale_and_group(items)
    assert groups == {}


def test_enqueue_misses() -> None:
    queue = MagicMock()
    ctx = MagicMock()
    uncached = [(0, 14, "Sentence one. "), (14, 27, "Sentence two.")]
    enqueue_misses(
        queue,
        ctx,
        "doc1",
        "en-US",
        uncached,
        provider="custom-prov",
        checker_identity="custom-ident",
        paragraph_text="Sentence one. Sentence two.",
    )
    assert queue.enqueue.call_count == 2
    item1 = queue.enqueue.call_args_list[0][0][0]
    item2 = queue.enqueue.call_args_list[1][0][0]
    assert item1.text == "Sentence one. "
    assert item1.provider == "custom-prov"
    assert item1.checker_identity == "custom-ident"
    assert item1.doc_id == "doc1"
    assert item1.grammar_bcp47 == "en-US"
    assert item2.text == "Sentence two."
    assert item2.provider == "custom-prov"


def test_end_status_cycle_without_done_emits_one_skipped_terminal() -> None:
    status = GrammarStatus()
    mock_done = MagicMock()
    status.done = mock_done  # type: ignore[method-assign]
    status.begin_status_cycle()
    status.end_status_cycle()
    status.end_status_cycle()
    assert mock_done.call_count == 1
    assert mock_done.call_args[0] == ("batch",)
    assert mock_done.call_args[1].get("result") == "skipped"


def test_forget_document_prunes_only_that_document() -> None:
    q = GrammarWorkQueue()
    q.note_inflight_generation("doc1|en-US|k1", 1, "")
    q.note_inflight_generation("doc1|fr-FR|k2", 2, "")
    q.note_inflight_generation("doc2|en-US|k3", 3, "")
    q.forget_document("doc1")
    with q._lock:
        assert "doc1|en-US|k1" not in q._latest_seq
        assert "doc1|fr-FR|k2" not in q._latest_seq
        assert q._latest_seq.get("doc2|en-US|k3") == 3
        assert "doc1|en-US|k1" not in q._generation_identity
        assert "doc1|fr-FR|k2" not in q._generation_identity
        assert q._generation_identity.get("doc2|en-US|k3") == ""


def test_remove_persistence_if_prunes_queue_generations() -> None:
    import time
    from typing import cast
    from plugin.writer.locale.grammar_persistence import grammar_registry
    from plugin.writer.locale.grammar_work_queue import grammar_queue

    doc_id = f"test_doc_k192_{time.time_ns()}"
    fake = MagicMock()
    with grammar_registry.lock:
        grammar_registry.doc_persistence_instances[doc_id] = cast("Any", fake)
    key = f"{doc_id}|en-US|abc"
    grammar_queue.note_inflight_generation(key, 5, "")
    try:
        assert grammar_registry.remove_persistence_if(doc_id, cast("Any", fake)) is True
        with grammar_queue._lock:
            assert key not in grammar_queue._latest_seq
    finally:
        with grammar_registry.lock:
            grammar_registry.doc_persistence_instances.pop(doc_id, None)
            grammar_registry.doc_locales.pop(doc_id, None)
        grammar_queue.forget_document(doc_id)


def test_enqueue_misses_emits_one_queued_status() -> None:
    queue = MagicMock()
    ctx = MagicMock()
    uncached = [(0, 14, "Sentence one. "), (14, 27, "Sentence two.")]
    with patch("plugin.writer.locale.grammar_work_queue.get_grammar_status") as mock_get_status:
        mock_status = mock_get_status.return_value
        enqueue_misses(
            queue,
            ctx,
            "doc1",
            "en-US",
            uncached,
            provider="llm",
            checker_identity="llm:test-model",
            paragraph_text="Sentence one. Sentence two.",
        )
    mock_status.start.assert_called_once_with("2 sentences", result="queued", routine=True)
    assert queue.enqueue.call_count == 2


def test_stop_retires_worker_without_dispatching() -> None:
    q = GrammarWorkQueue()
    worker_threads: list[threading.Thread] = []

    def fake_run_in_background(fn: Any, *args: Any, **kwargs: Any) -> threading.Thread:
        t = threading.Thread(target=fn, args=args, daemon=True)
        worker_threads.append(t)
        t.start()
        return t

    mock_run = MagicMock()
    with (
        patch("plugin.framework.worker_pool.run_in_background", side_effect=fake_run_in_background),
        patch("plugin.writer.locale.grammar_proofread_locale.grammar_max_in_flight", return_value=1),
        patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.5),
        patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", mock_run),
    ):
        q._ensure_workers()
        q.enqueue(_item(1, key="doc1|en-US|complete-stop", partial=False))
        q.stop()
        assert len(worker_threads) == 1
        worker_threads[0].join(timeout=2.0)
        assert not worker_threads[0].is_alive()
        mock_run.assert_not_called()


def test_stop_blocks_new_workers() -> None:
    q = GrammarWorkQueue()
    q.stop()
    assert q._worker_count == 0
    q.enqueue(_item(1, key="doc1|en-US|k", partial=False))
    assert q._worker_count == 0


def test_stop_is_a_quit_hook() -> None:
    from plugin.framework import quit_hooks
    from plugin.writer.locale.grammar_work_queue import grammar_queue

    assert grammar_queue.stop in quit_hooks._hooks


def test_closed_document_blocks_enqueue_note_and_get_persistence() -> None:
    """Teardown closes doc_id so queued/retargeted work stays stale and no zombie is created."""
    from plugin.writer.locale import grammar_persistence as gp

    doc_id = "closed-doc-queue-test"
    key = f"{doc_id}|en-US|sent-fp"
    retarget_key = f"{doc_id}|fr-FR|sent-fp"
    q = GrammarWorkQueue()
    gp.grammar_registry.clear_all()
    try:
        dp = gp.get_persistence(doc_id)
        assert dp is not None
        q.note_inflight_generation(key, 1, "llm:test-model")
        dp._teardown()

        assert gp.get_persistence(doc_id) is None
        assert doc_id not in gp.grammar_registry.doc_persistence_instances
        assert q.inflight_superseded(key, 1) is True
        assert q.note_inflight_generation(retarget_key, 2, "llm:test-model") is True
        with q._lock:
            assert retarget_key not in q._latest_seq
            assert retarget_key not in q._generation_identity

        with patch("plugin.writer.locale.grammar_work_queue.get_grammar_status") as mock_get_status:
            enqueue_misses(
                q,
                None,
                doc_id,
                "en-US",
                [(0, 9, "Sentence.")],
                "llm",
                "llm:test-model",
                "Sentence.",
            )
            mock_get_status.return_value.start.assert_not_called()
        assert q._q.empty()
    finally:
        gp.grammar_registry.clear_all()


def test_enqueue_misses_skips_status_and_queue_for_closed_doc() -> None:
    """enqueue_misses emits no queued status and adds nothing when the document is already closed."""
    from plugin.writer.locale import grammar_persistence as gp

    doc_id = "closed-before-enqueue-misses"
    q = GrammarWorkQueue()
    gp.grammar_registry.clear_all()
    try:
        dp = gp.get_persistence(doc_id)
        assert dp is not None
        dp._teardown()

        with patch("plugin.writer.locale.grammar_work_queue.get_grammar_status") as mock_get_status:
            enqueue_misses(
                q,
                None,
                doc_id,
                "en-US",
                [(0, 10, "A cat sat.")],
                "llm",
                "llm:test-model",
                "A cat sat.",
            )
            mock_get_status.return_value.start.assert_not_called()

        assert q._q.empty()
    finally:
        gp.grammar_registry.clear_all()


def test_drain_loop_closes_status_cycle_when_queued_doc_closed() -> None:
    """A batch dropped because its document closed closes out the sidebar queued status."""
    from plugin.writer.locale import grammar_persistence as gp
    from plugin.writer.locale.grammar_obs import GrammarStatus

    doc_id = "closed-while-queued"
    q = GrammarWorkQueue()
    status = GrammarStatus()
    done_event = threading.Event()
    mock_done = MagicMock(side_effect=lambda *_a, **_kw: done_event.set())
    status.done = mock_done  # type: ignore[method-assign]
    mock_run = MagicMock()
    worker: threading.Thread | None = None

    gp.grammar_registry.clear_all()
    try:
        dp = gp.get_persistence(doc_id)
        assert dp is not None
        with (
            patch("plugin.writer.locale.grammar_work_queue.get_grammar_status", return_value=status),
            patch("plugin.writer.locale.grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S", 0.01),
            patch("plugin.writer.locale.grammar_worker.run_llm_and_cache_batch", mock_run),
            patch.object(q, "_ensure_workers"),
        ):
            enqueue_misses(
                q,
                None,
                doc_id,
                "en-US",
                [(0, 10, "A cat sat.")],
                "llm",
                "llm:test-model",
                "A cat sat.",
            )
            dp._teardown()
            worker = threading.Thread(target=q._drain_loop, daemon=True)
            worker.start()
            assert done_event.wait(timeout=2.0)
            q._q.put(None)
            worker.join(timeout=2.0)
            assert not worker.is_alive()

        mock_run.assert_not_called()
        mock_done.assert_called_once()
        assert mock_done.call_args[1].get("result") == "skipped"
    finally:
        if worker is not None and worker.is_alive():
            q._q.put(None)
            worker.join(timeout=2.0)
        gp.grammar_registry.clear_all()
