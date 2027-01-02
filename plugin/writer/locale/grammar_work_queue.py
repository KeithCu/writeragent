# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Grammar work queue: work items, pure enqueue/stale helpers, parallel LLM drain workers.

Incomplete sentences share one ``inflight_key`` per typing spot, so only the
newest draft (highest ``enqueue_seq``) is sent to the LLM or written to the
cache. A complete sentence's key is the text fingerprint. A later enqueue of
that same sentence under the same checker is the same work: it does not
advance ``_latest_seq``, so the queued or in-flight request is still cached.
A different checker identity is new work and supersedes the older generation.
The duplicate stays on the queue and the cache gate drops it once that result
is stored.

**Staleness: closed documents and supersede map** (``_latest_seq`` and ``_generation_identity``)

    ``inflight_superseded`` checks ``grammar_registry.closed_doc_ids`` first,
    then ``_latest_seq``. The closed-document check is required because
    ``forget_document`` deletes the stamps for a closed document, and a missing
    stamp reads as current. ``enqueue`` records the newest ``enqueue_seq`` for
    an incomplete key, and the first ``enqueue_seq`` for a complete key under
    the same checker, under ``_lock``. ``_generation_identity`` holds the
    ``checker_identity`` of the work that owns each ``_latest_seq`` entry. A
    complete sentence whose checker identity changed is new work and supersedes
    the older generation. Recheck calls ``supersede_document``, which advances
    ``_latest_seq`` and clears ``_generation_identity`` without an enqueue so
    queued and in-flight work is dropped while the next enqueue runs. A worker
    drops an item when ``inflight_superseded`` returns True: once before the LLM
    call and again before writing the cache, which catches an incomplete draft
    superseded (or a document closed) during the HTTP round-trip. In-place
    locale retargets record their new key via ``note_inflight_generation`` and
    still supersede an older generation of that key.

**Batching / debounce policy** (the ``completes`` / ``partials`` dicts in ``_drain_loop``)

    This is scheduling, not a dedup layer. Partial sentences wait out a 1.0s
    quiet period (``GRAMMAR_WORKER_PAUSE_TIMEOUT_S``) reset by each newer seq
    for the same key; complete sentences coalesce for a fixed 50ms window
    (``GRAMMAR_COMPLETE_COALESCE_S``). Keeping only the highest seq per key in
    the dicts drops an incomplete draft the supersede map would drop, and
    collapses complete duplicates that have not started a request yet.

**N workers** (``grammar_max_in_flight``)

    Up to N drain workers share one ``queue.Queue``. Each worker owns its own
    ``completes`` / ``partials`` dicts, so with N > 1 the 1.0s quiet period is
    per worker: two keystrokes for the same incomplete key can land on
    different workers, and each worker debounces only what it pulled. That is
    intentional; the supersede map is shared, so the older incomplete draft is
    still dropped as stale. A repeated complete sentence is not stale, so two
    workers can both call the LLM until the first result is cached.

**``inflight_key``**

    Complete sentences: ``{doc_id}|{locale}|{fingerprint_for_text}`` -- unique
    per sentence, stable while the sentence is unchanged.
    Incomplete sentences: ``{doc_id}|{locale}|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING``
    -- every partial draft at the typing spot shares one key, so each keystroke
    supersedes the previous draft.

**``enqueue_seq``** is a global monotonic generation stamp (``next_enqueue_seq``),
not a queue position: FIFO orders ``get()`` calls, the seq orders supersedes.
"""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from plugin.framework import worker_pool
from plugin.framework.quit_hooks import register_quit_hook
from . import grammar_persistence, grammar_proofread_locale
from .grammar_obs import get_grammar_status, grammar_obs, slice_preview_debug
from .grammar_proofread_locale import looks_complete_sentence


log = logging.getLogger("writeragent.grammar")


@dataclass(frozen=True)
class GrammarWorkItem:
    """One queued grammar job (defined here so dedup tests avoid UNO imports)."""

    ctx: Any
    text: str
    grammar_bcp47: str
    partial_sentence: bool
    doc_id: str
    inflight_key: str
    enqueue_seq: int
    original_bcp47: str = ""
    provider: str = ""
    n_start: int = 0
    checker_identity: str = ""
    paragraph_text: str = ""


def grammar_inflight_key(a_document_identifier: str, loc_key: str, sent_text: str, is_complete: bool) -> str:
    """Queue supersede key: distinct per sentence when complete; stable per document when incomplete.

    - Complete sentences use their text hash to avoid collisions across paragraphs.
    - Incomplete sentences use a fixed 'INCOMPLETE' key to prevent typing floods.
    """
    if is_complete:
        context = grammar_proofread_locale.fingerprint_for_text(sent_text)
    else:
        context = "INCOMPLETE_WRITER_AGENT_INTERNAL_STRING"
    return f"{a_document_identifier}|{loc_key}|{context}"


_ENQUEUE_SEQ_COUNTER = itertools.count(1)


def _doc_id_from_key(inflight_key: str) -> str:
    return inflight_key.split("|", 1)[0]


def next_enqueue_seq() -> int:
    """Monotonic generation stamp for ``GrammarWorkItem.enqueue_seq`` (supersede / stale detection)."""
    return next(_ENQUEUE_SEQ_COUNTER)


def enqueue_misses(
    work_queue: Any,
    ctx: Any,
    a_doc_id: str,
    loc_key: str,
    uncached_spans: list[tuple[int, int, str]],
    provider: str,
    checker_identity: str,
    paragraph_text: str,
) -> None:
    """Enqueue uncached sentences for background processing."""
    if not uncached_spans or grammar_persistence.grammar_registry.is_document_closed(a_doc_id):
        return
    count = len(uncached_spans)
    label = f"{count} sentence" if count == 1 else f"{count} sentences"
    get_grammar_status().start(label, result="queued", routine=True)
    for sent_start, sent_end, sent_text in uncached_spans:
        seq = next_enqueue_seq()
        complete_sentence = looks_complete_sentence(sent_text)
        inflight_key = grammar_inflight_key(a_doc_id, loc_key, sent_text, complete_sentence)
        grammar_obs(
            "do_proofreading_enqueue",
            doc_id=a_doc_id,
            grammar_bcp47=loc_key,
            inflight_key=inflight_key,
            enqueue_seq=seq,
            n_start=sent_start,
            n_end=sent_end,
            slice_len=len(sent_text),
            partial_sentence_arg=not complete_sentence,
        )
        work_queue.enqueue(
            GrammarWorkItem(
                ctx=ctx,
                text=sent_text,
                grammar_bcp47=loc_key,
                partial_sentence=not complete_sentence,
                doc_id=a_doc_id,
                inflight_key=inflight_key,
                enqueue_seq=seq,
                provider=provider,
                n_start=sent_start,
                checker_identity=checker_identity,
                paragraph_text=paragraph_text,
            )
        )


class GrammarWorkQueue:
    """Multi-worker queue for grammar LLM requests (stampede + per-key supersede).

    Up to ``doc.grammar_proofreader_max_in_flight`` daemon drain workers share one
    ``queue.Queue``; each batch still respects ``grammar_llm_request_gate`` for HTTP.
    """

    def __init__(self) -> None:
        self._q: queue.Queue[GrammarWorkItem | None] = queue.Queue()
        self._lock: threading.Lock = threading.Lock()
        self._latest_seq: dict[str, int] = {}
        self._generation_identity: dict[str, str] = {}
        self._worker_count: int = 0
        self._stopping: bool = False

    def inflight_superseded(self, inflight_key: str, enqueue_seq: int) -> bool:
        """True if the document is closed or a newer enqueue exists for this key."""
        if grammar_persistence.grammar_registry.is_document_closed(_doc_id_from_key(inflight_key)):
            return True
        with self._lock:
            latest = self._latest_seq.get(inflight_key)
            return latest is not None and enqueue_seq < latest

    def filter_stale_and_group(
        self,
        items: list[GrammarWorkItem],
    ) -> dict[tuple[str, str, str, str], list[GrammarWorkItem]]:
        """Drop stale items and group the rest by ``(doc_id, grammar_bcp47, provider, checker_identity)``."""
        groups: dict[tuple[str, str, str, str], list[GrammarWorkItem]] = defaultdict(list)
        stale_count = 0
        for item in items:
            if self.inflight_superseded(item.inflight_key, item.enqueue_seq):
                grammar_obs(
                    "queue_stale_skip",
                    doc_id=item.doc_id,
                    locale=item.grammar_bcp47,
                    seq=item.enqueue_seq,
                    inflight_key=item.inflight_key,
                )
                stale_count += 1
                continue
            groups[(item.doc_id, item.grammar_bcp47, item.provider, item.checker_identity)].append(item)
        if stale_count > 0:
            grammar_obs(
                "batch_stats",
                sentences_stale_skipped=stale_count,
                survivor_count=sum(len(v) for v in groups.values()),
            )
        return dict(groups)

    def note_inflight_generation(self, inflight_key: str, enqueue_seq: int, checker_identity: str) -> bool:
        """Record a retargeted generation. True when the document is closed or this seq is stale.

        In-place locale changes do not ``enqueue`` (the worker keeps the item).
        The new key has to land in ``_latest_seq`` so an older generation of
        that key is droppable. An older seq does not replace a newer one. A
        later enqueue of the same complete sentence under the same checker
        keeps this seq.
        """
        if grammar_persistence.grammar_registry.is_document_closed(_doc_id_from_key(inflight_key)):
            return True
        return self._record_generation(inflight_key, enqueue_seq, checker_identity) is not None

    def _record_generation(self, inflight_key: str, enqueue_seq: int, checker_identity: str) -> int | None:
        """Record *enqueue_seq* unless older; return the newer latest seq when stale, else None."""
        with self._lock:
            return self._record_generation_locked(inflight_key, enqueue_seq, checker_identity)

    def _record_generation_locked(self, inflight_key: str, enqueue_seq: int, checker_identity: str) -> int | None:
        """Store this seq and checker unless a newer seq is already recorded.

        The caller holds ``_lock``. An older incoming seq changes neither map
        and is reported by returning the newer seq already stored.
        """
        latest = self._latest_seq.get(inflight_key)
        if latest is not None and enqueue_seq < latest:
            return latest
        self._latest_seq[inflight_key] = enqueue_seq
        self._generation_identity[inflight_key] = checker_identity
        return None

    def _keep_current_complete_generation(self, inflight_key: str, enqueue_seq: int, checker_identity: str) -> bool:
        """True when this text and checker are already the current request.

        The same text and the same checker identity are the same request, so
        the recorded generation stays put and the in-flight result can still
        be cached. A different checker identity is new work and supersedes the
        older generation. An older seq does not replace the recorded one.
        """
        with self._lock:
            if inflight_key in self._latest_seq and self._generation_identity.get(inflight_key) == checker_identity:
                return True
            self._record_generation_locked(inflight_key, enqueue_seq, checker_identity)
            return False

    def forget_document(self, doc_id: str) -> None:
        """Drop generation stamps for a closed document (keys start with ``doc_id + '|'``)."""
        if not doc_id:
            return
        prefix = f"{doc_id}|"
        with self._lock:
            for key in [k for k in self._latest_seq if k.startswith(prefix)]:
                del self._latest_seq[key]
                del self._generation_identity[key]

    def supersede_document(self, doc_id: str) -> None:
        """Advance every recorded generation for ``doc_id`` so in-flight work is dropped.

        Unlike ``forget_document``, the document stays open: bumping
        ``_latest_seq`` and clearing ``_generation_identity`` makes queued and
        in-flight requests stale while letting the next enqueue for the same
        complete sentence run (used by Recheck).
        """
        if not doc_id:
            return
        prefix = f"{doc_id}|"
        with self._lock:
            for key in [k for k in self._latest_seq if k.startswith(prefix)]:
                self._latest_seq[key] = next_enqueue_seq()
                self._generation_identity.pop(key, None)

    def enqueue(self, item: GrammarWorkItem) -> None:
        """Add a work item; starts the drain worker on first call.

        An incomplete draft records a new seq so the previous text is stale.
        A complete sentence records a seq when its key has none, or when the
        checker identity changed. A repeat of the same sentence under the same
        checker still queues, and the cache gate skips the LLM once the first
        result is stored.
        """
        if item.partial_sentence:
            newer_seq = self._record_generation(item.inflight_key, item.enqueue_seq, item.checker_identity)
            if newer_seq is not None:
                log.error(
                    "[grammar] queue enqueue: out-of-order seq detected for key=%s: incoming seq=%s < latest seq=%s; stale detection may be unreliable",
                    item.inflight_key,
                    item.enqueue_seq,
                    newer_seq,
                )
        elif self._keep_current_complete_generation(item.inflight_key, item.enqueue_seq, item.checker_identity):
            grammar_obs(
                "queue_duplicate_complete",
                doc_id=item.doc_id,
                locale=item.grammar_bcp47,
                seq=item.enqueue_seq,
                inflight_key=item.inflight_key,
            )
        grammar_obs(
            "queue_enqueue",
            sentences_queued=1,
            doc_id=item.doc_id,
            locale=item.grammar_bcp47,
            seq=item.enqueue_seq,
            inflight_key=item.inflight_key,
            slice_len=len(item.text),
            partial_sentence=item.partial_sentence,
            preview=slice_preview_debug(item.text),
        )  # fmt: skip

        if item.doc_id and item.grammar_bcp47:
            grammar_persistence.grammar_registry.record_enqueued_locale(item.doc_id, item.grammar_bcp47)
        self._q.put(item)
        self._ensure_workers()

    def stop(self) -> None:
        """Retire every drain worker; runs as a quit hook.

        After this call no batch is dispatched: workers already waiting leave on
        their sentinel, a worker that is mid-batch returns from the batch and
        then leaves, and whatever is still queued or debouncing is dropped.
        Nothing is joined: harper-ls and the LLM are not waited on at quit.
        ``_worker_count`` is read under the lock that ``_ensure_workers``
        increments it under, so every started worker gets exactly one sentinel.
        """
        with self._lock:
            self._stopping = True
            count = self._worker_count
        for _unused in range(count):
            self._q.put(None)

    def _ensure_workers(self) -> None:
        desired = grammar_proofread_locale.grammar_max_in_flight()
        while True:
            with self._lock:
                if self._stopping or self._worker_count >= desired:
                    return
                i = self._worker_count
                self._worker_count += 1
            # Infinite loop: a dedicated daemon thread, never a shared pool slot.
            worker_pool.run_in_background(self._drain_loop, name=f"writeragent-grammar-queue-{i}", dedicated=True)

    def _drain_loop(self) -> None:
        """Block-dequeue, batch-drain pending items (newest seq per key), process one batch.

        ``None`` is the sentinel ``stop`` puts once per worker; the worker returns without dispatching.
        """
        completes: dict[str, GrammarWorkItem] = {}
        partials: dict[str, tuple[float, GrammarWorkItem]] = {}

        def _absorb(item: GrammarWorkItem) -> None:
            if item.partial_sentence:
                prev_partial = partials.get(item.inflight_key)
                if prev_partial is None or item.enqueue_seq > prev_partial[1].enqueue_seq:
                    deadline = time.monotonic() + grammar_proofread_locale.GRAMMAR_WORKER_PAUSE_TIMEOUT_S
                    partials[item.inflight_key] = (deadline, item)
            else:
                prev = completes.get(item.inflight_key)
                if prev is None or item.enqueue_seq > prev.enqueue_seq:
                    completes[item.inflight_key] = item

        def _dispatch(batch: list[GrammarWorkItem]) -> None:
            if not batch or self._stopping:
                return
            # Cycle: grammar_worker imports GrammarWorkItem and GrammarWorkQueue from this module at its top.
            import plugin.writer.locale.grammar_worker as grammar_worker

            grammar_obs(
                "queue_drain_batch",
                batch_size=len(batch),
                seqs=tuple(x.enqueue_seq for x in batch),
                keys=tuple(x.inflight_key for x in batch),
            )
            groups = self.filter_stale_and_group(batch)
            if not groups:
                # Close out the sidebar "queued" line when a document closes before
                # its items start a worker status cycle; leaves an active sibling cycle alone.
                if any(grammar_persistence.grammar_registry.is_document_closed(x.doc_id) for x in batch):
                    status = get_grammar_status()
                    status.begin_status_cycle()
                    status.end_status_cycle()
                return
            for (doc_id, locale, _prov, _ident), group_items in groups.items():
                grammar_obs(
                    "queue_execute_batch",
                    doc_id=doc_id,
                    locale=locale,
                    item_count=len(group_items),
                )
                grammar_worker.run_llm_and_cache_batch(group_items, grammar_queue_instance=self)

        def _slurp(deadline: float) -> bool:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    nxt = self._q.get(timeout=remaining)
                except queue.Empty:
                    return False
                if nxt is None:
                    return True
                _absorb(nxt)

        while True:
            try:
                # 1. Dispatch partial sentences whose quiet period has expired.
                now = time.monotonic()
                ready_keys = [k for k, (dl, _it) in partials.items() if dl <= now]
                if ready_keys:
                    ready_items = [partials.pop(k)[1] for k in ready_keys]
                    _dispatch(ready_items)
                    continue

                # 2. Wait for incoming items if completes is empty.
                if not completes:
                    if partials:
                        wait_timeout = max(0.0, min(dl for dl, _it in partials.values()) - time.monotonic())
                    else:
                        wait_timeout = None

                    try:
                        first = self._q.get(timeout=wait_timeout)
                    except queue.Empty:
                        continue

                    if first is None:
                        return

                    _absorb(first)

                # 3. If completes has items, coalesce for fixed window.
                if completes:
                    # Fixed coalesce window (deadline does not move when more items arrive)
                    coalesce_deadline = time.monotonic() + grammar_proofread_locale.GRAMMAR_COMPLETE_COALESCE_S
                    if _slurp(coalesce_deadline):
                        return

                    batch = list(completes.values())
                    completes.clear()
                    _dispatch(batch)

            except Exception:
                log.exception("[grammar] drain loop error")


grammar_queue = GrammarWorkQueue()
register_quit_hook(grammar_queue.stop)
