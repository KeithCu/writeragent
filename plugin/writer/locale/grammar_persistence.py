# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent storage for grammar check results in user-defined document properties.

Per-document persistence stores sentence results in user-defined document properties
and keeps a process-local map keyed by LibreOffice ``aDocumentIdentifier`` (often a
small integer per open doc, not ``RuntimeUID``). The first ``doProofreading`` resolves
the Writer model on the main thread (the open Writer whose LibreOffice document id
equals it) and passes it to ``get_persistence(doc_id, model=...)``. The model
is not read back from this map. A later call does not replace a bound model or reload
udprops over live edits. ``OnUnload`` / dispose removes map entries so instances can
be garbage-collected.

L2 rows are keyed by CharLocale and sentence fingerprint (schema v4). v2 and v3
blobs have no locale; those rows load under a legacy bucket and adopt the first
locale that reads them. Other locales miss. Unknown schema versions are cleared.

Harper documents get no L2 rows on save, only the document's ignored rules, and no
property at all when there are none (see ``_ROWS_NOT_SAVED``).
"""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import threading
import weakref
from typing import TYPE_CHECKING, Any, NamedTuple

import plugin.doc.udprops as udprops
from plugin.framework.grammar_rule_ids import (
    HARPER_RULE_PREFIX,
    LANGUAGETOOL_RULE_PREFIX,
    VALE_RULE_PREFIX,
)
from plugin.framework.uno_context import get_runtime_uid, uno_same
from plugin.framework.uno_listeners import BaseDocumentEventListener
from plugin.writer.locale import grammar_settings
from .grammar_proofread_locale import (
    GRAMMAR_CACHE_MAX_CHARS,
    GRAMMAR_CACHE_VERSION,
    GRAMMAR_DOC_CACHE_UDPROP,
    normalize_for_sentence_cache,
)

if TYPE_CHECKING:
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

log = logging.getLogger("writeragent.grammar")

# v2 blobs with LLM-style errors have no model id. First `llm:…` identity to
# touch the document adopts the rows (avoids a full recheck on older documents).
_V2_LLM_PENDING = "llm"

# v2/v3 rows have no CharLocale. Empty cannot collide with a BCP-47 tag.
# The first locale-specific read adopts the row; other locales miss.
_LEGACY_LOCALE = ""


# Checkers whose sentence rows stay out of the saved document. Harper runs on this
# computer, so checking the text again costs no request and no money, while saved
# rows (suggested words, rule texts) would reach everyone who gets the file.
_ROWS_NOT_SAVED = frozenset({"harper"})

# Storage key mapping for error objects to reduce JSON footprint.
_ERROR_KEY_MAP = {
    "n_error_start": "s",
    "n_error_length": "l",
    "suggestions": "g",
    "short_comment": "c",
    "full_comment": "f",
    "rule_identifier": "r",
}
_REV_ERROR_KEY_MAP = {v: k for k, v in _ERROR_KEY_MAP.items()}


def compress_error(err: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the error dict with shortened keys for storage."""
    return {_ERROR_KEY_MAP.get(k, k): v for k, v in err.items()}


def decompress_error(err: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the error dict with long keys restored for runtime."""
    return {_REV_ERROR_KEY_MAP.get(k, k): v for k, v in err.items()}


def _blob_model_id(data: dict[str, Any]) -> str | None:
    """Checker identity on a v3+ blob, or None when ``model`` is missing or not a string.

    ``str([1, 2])`` would become a fake identity and silently drop or mis-bind the cache.
    """
    raw = data.get("model")
    if isinstance(raw, str) and raw:
        return raw
    return None

_SNIFF_PREFIXES: tuple[tuple[str, str], ...] = (
    (HARPER_RULE_PREFIX, "harper"),
    (LANGUAGETOOL_RULE_PREFIX, "languagetool"),
    (VALE_RULE_PREFIX, "vale"),
)


def sniff_v2_cache_identity(data: dict[str, Any]) -> str | None:
    """Return a checker class for a v2 udprop blob, or None if it must be dropped.

    Local engines are identified from ``r`` prefixes on *bad* rows. LLM-style
    (``wa_g_rule||`` or unprefixed) errors return ``llm`` (pending adopt).
    Good-only blobs and mixed prefixes return None.
    """
    bad = data.get("bad")
    if not isinstance(bad, dict) or not bad:
        return None
    found: set[str] = set()
    for compressed_errors in bad.values():
        if not isinstance(compressed_errors, list):
            continue
        for err in compressed_errors:
            if not isinstance(err, dict):
                continue
            rule = str(err.get("r") or err.get("rule_identifier") or "")
            matched = False
            for prefix, ident in _SNIFF_PREFIXES:
                if rule.startswith(prefix):
                    found.add(ident)
                    matched = True
                    break
            if not matched:
                found.add(_V2_LLM_PENDING)
    if len(found) != 1:
        return None
    return next(iter(found))

# L1 tuple layout: fingerprint is index 0, errors is index 3. Getters still copy the list themselves.
class SentenceCacheEntry(NamedTuple):
    fingerprint: str
    canonical: str
    complete: bool
    errors: list[dict[str, Any]]


class GrammarRegistry:
    lock: threading.RLock

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.doc_persistence_instances: dict[str, "DocumentPersistence"] = {}
        self.closed_doc_ids: set[str] = set()
        self.sentence_cache: collections.OrderedDict[str, SentenceCacheEntry] = collections.OrderedDict()
        self.ignored_rules: set[str] = set()
        self.doc_locales: dict[str, set[str]] = {}
        self.lang_detect_cache: collections.OrderedDict[str, str] = collections.OrderedDict()
        self.live_proofreaders: weakref.WeakSet[WriterAgentAiGrammarProofreader] = weakref.WeakSet()

    def register_live_proofreader(self, proofreader: WriterAgentAiGrammarProofreader) -> None:
        """Keep the Linguistic-owned proofreader so Settings Recheck can fire PROOFREAD_AGAIN."""
        self.live_proofreaders.add(proofreader)

    def broadcast_proofread_again(self, *, log_prefix: str = "[grammar]") -> None:
        """Ask every registered proofreader to fire PROOFREAD_AGAIN."""
        for pr in list(self.live_proofreaders):
            try:
                pr.broadcast_proofread_again()
            except Exception:
                log.debug("%s PROOFREAD_AGAIN failed", log_prefix, exc_info=True)

    def record_enqueued_locale(self, doc_id: str, locale: str) -> None:
        """Record an enqueued locale tag for doc_id."""
        if not doc_id or not locale:
            return
        with self.lock:
            self.doc_locales.setdefault(doc_id, set()).add(locale)

    def get_doc_locales(self, doc_id: str) -> set[str]:
        """Return the set of enqueued locales for doc_id."""
        with self.lock:
            return set(self.doc_locales.get(doc_id, ()))

    def is_document_closed(self, doc_id: str) -> bool:
        """True while *doc_id* is torn down.

        LibreOffice allocates ids monotonically and does not reuse them for a
        new document (``linguistic/source/gciterator.cxx``: ``NextDocId`` and
        ``GetOrCreateDocId``). One model keeps its id across views, so the next
        bind for a reopened model removes it from ``closed_doc_ids``.
        """
        if not doc_id:
            return False
        with self.lock:
            return doc_id in self.closed_doc_ids

    def remove_persistence_if(self, doc_id: str, instance: "DocumentPersistence") -> bool:
        with self.lock:
            removed = self.doc_persistence_instances.get(doc_id) is instance
            if removed:
                self.doc_persistence_instances.pop(doc_id, None)
                self.doc_locales.pop(doc_id, None)
                self.closed_doc_ids.add(doc_id)
        if removed:
            # Outside self.lock: enqueue() holds the queue lock while taking self.lock.
            # Lazy: grammar_work_queue imports grammar_persistence at top level (cycle).
            from .grammar_work_queue import grammar_queue

            grammar_queue.forget_document(doc_id)
        return removed

    def clear_all(self) -> None:
        with self.lock:
            self.sentence_cache.clear()
            self.ignored_rules.clear()
            self.doc_locales.clear()
            self.lang_detect_cache.clear()
            self.closed_doc_ids.clear()
            snap = list(self.doc_persistence_instances.values())
            self.doc_persistence_instances.clear()

        for dp in snap:
            dp._teardown()

    def get_cached_language(self, text: str) -> str | None:
        norm = normalize_for_sentence_cache(text)
        with self.lock:
            if norm in self.lang_detect_cache:
                self.lang_detect_cache.move_to_end(norm)
                return self.lang_detect_cache[norm]
        return None

    def put_cached_language(self, text: str, lang: str) -> None:
        norm = normalize_for_sentence_cache(text)
        with self.lock:
            self.lang_detect_cache[norm] = lang
            if len(self.lang_detect_cache) > 1000:
                self.lang_detect_cache.popitem(last=False)

grammar_registry = GrammarRegistry()


def get_document_model_for_id(doc_id: str) -> Any | None:
    """Return the Writer model for a proofreading document id, if already bound via get_persistence."""
    with grammar_registry.lock:
        p = grammar_registry.doc_persistence_instances.get(doc_id)
        return p.model if p is not None else None


# XDocumentEventListener extends com.sun.star.lang.XEventListener, so a single
# class handles both document events (incl. OnUnload) and broadcaster disposal.
class _GrammarDocumentEventListener(BaseDocumentEventListener):
    _outer: DocumentPersistence

    def __init__(self, outer: DocumentPersistence) -> None:
        super().__init__()
        self._outer = outer

    def on_document_event(self, Event: Any) -> None:
        name = Event.EventName
        # storeToURL ("Save a Copy") fires OnCopyTo, not OnSaveTo, so the copy
        # would otherwise be written without the grammar cache.
        if name in ("OnPrepareSave", "OnSave", "OnSaveAs", "OnSaveTo", "OnCopyTo"):
            # Writing or removing udprops marks the model modified; storeToURL does
            # not clear that flag, so a clean source document must stay clean.
            self._outer._persist_to_udprops(preserve_unmodified=True)
        elif name == "OnUnload":
            self._outer._teardown()

    def on_disposing(self, Source: Any) -> None:
        self._outer._teardown()


class DocumentPersistence:
    """In-memory grammar sentence persistence backing the unified sentence cache with ODT udprops on save."""

    _lock: threading.Lock
    _doc_id: str
    _teardown_done: bool

    @property
    def doc_id(self) -> str:
        """LibreOffice ``aDocumentIdentifier`` owning this persistence instance."""
        return self._doc_id

    @property
    def _short_id(self) -> str:
        return self._doc_id[:32]

    def __init__(self, doc_id: str, *, model: Any = None) -> None:
        self._session_accessed: set[tuple[str, str]] = set()
        self._ignored_rules: set[str] = set()
        self._lock = threading.Lock()
        self._doc_id = doc_id
        # fingerprint -> locale -> errors. ``_LEGACY_LOCALE`` holds v2/v3 rows.
        self._entries: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._blob_identity: str | None = None
        self._session_identity: str | None = None
        # The Writer model once bound, None until _bind_model runs, written under _lock.
        # get_document_model_for_id and grammar_obs._frame_from_bound_grammar_docs read it.
        self.model: Any = None
        self._doc_listener: Any = None
        self._teardown_done = False
        self._load_done: threading.Event = threading.Event()
        if model is not None:
            self._bind_model(model)
        else:
            log.debug("[grammar] DocumentPersistence: no model for doc_id=%s (in-memory only until resolved)", doc_id[:32])

    def put_if_absent(self, fp: str, locale: str, errors: list[dict[str, Any]]) -> None:
        """Record access for ``(fp, locale)`` and store ``errors`` when absent from L2.

        Adopts a single legacy v2/v3 row before checking presence so a
        one-language document keeps its own row. Cross-document L1 hits have no
        L2 entry in the second document yet, so storing them lets the next save
        persist the result.
        """
        if self._teardown_done:
            return
        with self._lock:
            self._adopt_legacy_locked(fp, locale)
            by_locale = self._entries.setdefault(fp, {})
            if locale not in by_locale:
                if locale:
                    by_locale.pop(_LEGACY_LOCALE, None)
                by_locale[locale] = [dict(e) for e in errors]
            self._session_accessed.add((locale, fp))

    def _bind_model(self, model: Any) -> None:
        """Attach the Writer model after init when ``get_persistence(..., model=...)`` runs."""
        if self._teardown_done:
            return
        with self._lock:
            if self._teardown_done:
                return
            already = self.model is not None
            if not already:
                self.model = model
        if already:
            self._load_done.wait()
            return
        try:
            self._load_from_udprops()
        finally:
            self._register_listeners()
            self._load_done.set()
        log.debug("[grammar] DocumentPersistence: bound model for doc_id=%s", self._short_id)

    def _register_listeners(self) -> None:
        if self.model is None:
            return
        try:
            self._doc_listener = _GrammarDocumentEventListener(self)
            self.model.addDocumentEventListener(self._doc_listener)
        except Exception as e:
            log.warning("[grammar] DocumentPersistence: listener registration failed: %s", e)

    def _unregister_listeners(self) -> None:
        m = self.model
        if m is None:
            return
        try:
            if self._doc_listener is not None:
                m.removeDocumentEventListener(self._doc_listener)
        except Exception as e:
            log.debug("[grammar] removeDocumentEventListener: %s", e)
        self._doc_listener = None

    def _adopt_legacy_locked(self, fp: str, locale: str) -> None:
        """Bind a locale-blind row to ``locale`` when it is the only bucket.

        Caller holds ``_lock``. v2/v3 blobs have no CharLocale. Serving that
        row to every locale returns the wrong errors (or a false "good" hit).
        Adopting it on the first locale that asks keeps single-language
        documents working; any other locale misses and is proofread.
        """
        if not locale:
            return
        by_locale = self._entries.get(fp)
        if not by_locale or locale in by_locale:
            return
        if set(by_locale) != {_LEGACY_LOCALE}:
            return
        by_locale[locale] = by_locale.pop(_LEGACY_LOCALE)

    def _clear_rows_for_identity_switch_locked(self) -> None:
        """Drop sentence rows from the previous checker while keeping ignore rules.

        Caller holds ``_lock``. Ids from a local checker match nothing in another
        local checker, while the LLM receives every kept key as a "do not report
        similar" hint, so keeping the document's ignore-rule list across a
        provider switch preserves user choices (and softens LLM output for
        local-checker codes).
        """
        self._entries.clear()
        self._session_accessed.clear()

    def _reject_unknown_cache(self, version: object) -> None:
        """Drop a blob whose schema this build does not know how to read."""
        log.warning(
            "[grammar] DocumentPersistence: unknown cache version %r on doc_id=%s; clearing",
            version,
            self._short_id,
        )
        with self._lock:
            self._clear_rows_for_identity_switch_locked()
            self._blob_identity = None

    def _load_from_udprops(self) -> None:
        try:
            raw = udprops.get_document_property(self.model, GRAMMAR_DOC_CACHE_UDPROP, None)
            if not raw or not isinstance(raw, str):
                log.debug("[grammar] DocumentPersistence: no cached property on doc_id=%s", self._short_id)
                return
            if len(raw) > GRAMMAR_CACHE_MAX_CHARS:
                self._reject_unknown_cache(f"length {len(raw)} > {GRAMMAR_CACHE_MAX_CHARS}")
                return
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                log.warning("[grammar] DocumentPersistence: load user property JSON decode error: %s", e)
                return
            if not isinstance(data, dict):
                return

            version = data.get("version", 1)
            # Future schemas must not fall through into the v3/v4 reader.
            # ``bool`` is an ``int`` subclass; reject it with other non-ints.
            if type(version) is not int:
                self._reject_unknown_cache(version)
                return
            current = grammar_settings.checker_identity()
            load_entries = False
            blob_identity: str | None = None

            if version in (3, 4):
                blob_identity = _blob_model_id(data)
                load_entries = blob_identity == current
            elif version == 2:
                sniffed = sniff_v2_cache_identity(data)
                if sniffed == _V2_LLM_PENDING:
                    blob_identity = _V2_LLM_PENDING
                    load_entries = True
                elif sniffed is not None:
                    blob_identity = sniffed
                    load_entries = sniffed == current
                else:
                    log.debug(
                        "[grammar] DocumentPersistence: dropping unclassifiable v2 cache on doc_id=%s",
                        self._short_id,
                    )
            elif version < 2:
                log.debug(
                    "[grammar] DocumentPersistence: ignoring old-version cache (v=%s) on doc_id=%s",
                    version,
                    self._short_id,
                )
                return
            else:
                self._reject_unknown_cache(version)
                return

            decoded_entries: dict[str, dict[str, list[dict[str, Any]]]] = {}
            decoded_ignored: set[str] = set()

            def _fill_decoded_from_payload(payload: dict[str, Any], loc: str) -> None:
                good = payload.get("good")
                if isinstance(good, list):
                    for fp in good:
                        if isinstance(fp, str):
                            decoded_entries.setdefault(fp, {})[loc] = []

                bad = payload.get("bad")
                if isinstance(bad, dict):
                    for fp, compressed_errors in bad.items():
                        if not isinstance(fp, str) or not isinstance(compressed_errors, list):
                            continue
                        errs: list[dict[str, Any]] = []
                        for e in compressed_errors:
                            if isinstance(e, dict):
                                errs.append(decompress_error(e))
                        if not errs:
                            continue
                        decoded_entries.setdefault(fp, {})[loc] = errs

            raw_ignored = data.get("ignored_rules")
            if isinstance(raw_ignored, list):
                for r in raw_ignored:
                    if isinstance(r, str):
                        decoded_ignored.add(r)

            if load_entries:
                if version == 4:
                    locales = data.get("locales")
                    if isinstance(locales, dict):
                        for loc, bucket in locales.items():
                            if not isinstance(loc, str) or not loc or not isinstance(bucket, dict):
                                continue
                            _fill_decoded_from_payload(bucket, loc)
                else:
                    _fill_decoded_from_payload(data, _LEGACY_LOCALE)

            # Swap/merge under _lock at the end
            with self._lock:
                # Union: live pre-bind ignores and the saved list are both user choices; neither depends on checker identity.
                if decoded_ignored:
                    self._ignored_rules.update(decoded_ignored)
                adopt = self._session_identity is None or self._session_identity == blob_identity
                if adopt:
                    self._blob_identity = blob_identity
                    if not load_entries:
                        self._entries.clear()
                    else:
                        for fp, by_loc in decoded_entries.items():
                            target_by_loc = self._entries.setdefault(fp, {})
                            for loc, errs in by_loc.items():
                                if loc not in target_by_loc:
                                    target_by_loc[loc] = errs

                loaded_count = sum(len(by_loc) for by_loc in self._entries.values())

            log.debug(
                "[grammar] DocumentPersistence: loaded %s sentences from udprop (doc_id=%s, v=%s, blob=%s, current=%s)",
                loaded_count,
                self._short_id,
                version,
                blob_identity,
                current,
            )
        except Exception:
            log.exception("[grammar] DocumentPersistence: load user property failed")

    def ensure_identity(self, identity: str) -> str | None:
        """Bind this doc's L2 to *identity*. Return the previous identity after a switch."""
        with self._lock:
            previous = self._session_identity
            blob = self._blob_identity

            if blob == _V2_LLM_PENDING and identity.startswith("llm:"):
                self._blob_identity = identity
                self._session_identity = identity
                return None

            if previous is None:
                self._session_identity = identity
                if blob and blob != _V2_LLM_PENDING and blob != identity:
                    self._clear_rows_for_identity_switch_locked()
                    self._blob_identity = identity
                elif not blob:
                    self._blob_identity = identity
                return None

            if previous == identity:
                return None

            self._clear_rows_for_identity_switch_locked()
            self._session_identity = identity
            self._blob_identity = identity
            return previous

    def _persist_to_udprops(self, *, preserve_unmodified: bool = False) -> None:
        # _persist_to_udprops only serializes _session_accessed keys.
        # LibreOffice calls proofreading for the entire document on open, which populates
        # _session_accessed for active sentences and naturally trims old/deleted sentences
        # from the persisted user-defined property payload.
        try:
            # Resolve the checker identity before taking _lock: it imports
            # model_fetcher and reads config.
            current = grammar_settings.checker_identity()
            with self._lock:
                # Capture the model once; _teardown can clear it mid-save and
                # set_document_property(None, ...) would raise.
                model = self.model
                if self._teardown_done or model is None:
                    return
                if self._blob_identity == _V2_LLM_PENDING:
                    log.debug(
                        "[grammar] DocumentPersistence: skip save; v2 LLM blob not yet adopted (doc_id=%s)",
                        self._short_id,
                    )
                    return
                if (
                    self._session_identity is None
                    and self._blob_identity
                    and self._blob_identity != current
                ):
                    log.debug(
                        "[grammar] DocumentPersistence: skip save; unused mismatched blob %s (current %s, doc_id=%s)",
                        self._blob_identity,
                        current,
                        self._short_id,
                    )
                    return
                model_id = self._session_identity or self._blob_identity or current
                ignored_rules_list = list(self._ignored_rules)
                save_rows = model_id not in _ROWS_NOT_SAVED
                locales_out: dict[str, dict[str, Any]] = {}
                for locale, fp in self._session_accessed if save_rows else ():
                    # A legacy row without a CharLocale is not written back: it would be read under every locale.
                    if not locale:
                        continue
                    by_locale = self._entries.get(fp)
                    if by_locale is None:
                        continue
                    errs = by_locale.get(locale)
                    if errs is None:
                        continue
                    bucket = locales_out.setdefault(locale, {"good": [], "bad": {}})
                    if not errs:
                        bucket["good"].append(fp)
                    else:
                        bucket["bad"][fp] = list(errs)

            guard = udprops.keep_unmodified(model) if preserve_unmodified else contextlib.nullcontext()
            if not save_rows and not ignored_rules_list:
                # Nothing to keep. Removing the property also cleans a document
                # that already carries rows from an earlier save.
                with guard:
                    udprops.remove_document_property(model, GRAMMAR_DOC_CACHE_UDPROP)
                return

            for bucket in locales_out.values():
                for fp, errs in bucket["bad"].items():
                    bucket["bad"][fp] = [compress_error(e) for e in errs]

            n_saved = sum(len(bucket["good"]) + len(bucket["bad"]) for bucket in locales_out.values())

            payload_dict = {
                "version": GRAMMAR_CACHE_VERSION,
                "model": model_id,
                "locales": locales_out,
                "ignored_rules": ignored_rules_list,
            }
            payload = json.dumps(payload_dict)
            if len(payload) > GRAMMAR_CACHE_MAX_CHARS:
                log.warning("[grammar] DocumentPersistence: cache JSON too large (%s chars), skip write", len(payload))
                return
            with guard:
                udprops.set_document_property(model, GRAMMAR_DOC_CACHE_UDPROP, payload)
            log.debug(
                "[grammar] DocumentPersistence: saved %s sentences (%s chars) to udprop (doc_id=%s, v=%s, model=%s)",
                n_saved,
                len(payload),
                self._short_id,
                GRAMMAR_CACHE_VERSION,
                model_id,
            )
        except Exception:
            log.exception("[grammar] DocumentPersistence: save user property failed")

    def _reset_session_locked(self) -> None:
        """Drop sentence rows and reset identities. Keeps ignore rules. Caller holds _lock."""
        self._session_accessed.clear()
        self._entries.clear()
        self._blob_identity = None
        self._session_identity = None

    def _teardown(self) -> None:
        # Two listener paths (document event + disposing) can call this at
        # the same time; the flag transition is the once-only gate.
        with self._lock:
            if self._teardown_done:
                return
            self._teardown_done = True
        self._load_done.set()
        self._unregister_listeners()
        with self._lock:
            self._reset_session_locked()
        grammar_registry.remove_persistence_if(self._doc_id, self)
        self.model = None

    def get(
        self,
        fp: str,
        locale: str,
        *,
        adopt_legacy: bool = True,
    ) -> list[dict[str, Any]] | None:
        """Return errors for ``fp`` under ``locale``.

        Rows are keyed by (fingerprint, locale), so the same sentence under another
        CharLocale does not return this locale's diagnostics.

        A single legacy v2/v3 bucket is adopted to ``locale`` when
        ``adopt_legacy`` is true (proofreading). Probes pass false so a
        language-detect check cannot retag that row.
        """
        if self._teardown_done:
            return None
        with self._lock:
            if self._blob_identity == _V2_LLM_PENDING:
                return None
            if (
                self._session_identity is not None
                and self._blob_identity is not None
                and self._session_identity != self._blob_identity
            ):
                return None
            if adopt_legacy:
                self._adopt_legacy_locked(fp, locale)
            errs = (self._entries.get(fp) or {}).get(locale)
            if errs is None:
                return None
            self._session_accessed.add((locale, fp))
            return [dict(e) for e in errs]

    def put(self, fp: str, locale: str, errors: list[dict[str, Any]]) -> None:
        """Store ``errors`` for this fingerprint under ``locale``."""
        if self._teardown_done:
            return
        locale_key = locale
        with self._lock:
            by_locale = self._entries.setdefault(fp, {})
            # A located write retires the blind row so another locale cannot adopt it.
            if locale_key:
                by_locale.pop(_LEGACY_LOCALE, None)
            by_locale[locale_key] = [dict(e) for e in errors]
            self._session_accessed.add((locale_key, fp))

    def clear(self) -> None:
        with self._lock:
            self._reset_session_locked()

    def clear_and_persist(self) -> None:
        """Drop L2 sentence rows and persist (Recheck). Keep ignore rules.

        Writes a udprop blob without sentence rows, or removes the property
        with Harper when there are no ignored rules.
        """
        self.clear()
        self._persist_to_udprops()

    def ignored_rules_snapshot(self) -> set[str]:
        """Return a copy of document-scoped ignored rules under lock."""
        with self._lock:
            return set(self._ignored_rules)

    def add_ignored_rule(self, rule_key: str) -> None:
        """Add a document-scoped ignored rule under lock and persist to udprops."""
        with self._lock:
            self._ignored_rules.add(rule_key)
        self._persist_to_udprops()

    def clear_ignored_rules(self) -> None:
        """Clear document-scoped ignored rules under lock and persist to udprops."""
        with self._lock:
            self._ignored_rules.clear()
        self._persist_to_udprops()


def get_persistence(doc_id: str | None, *, model: Any = None) -> DocumentPersistence | None:
    """Return per-document persistence for grammar sentence cache; empty or closed doc_id returns None.

    Passing *model* comes from the bind path for an open document, so it reopens
    a document id that ``OnUnload`` closed when LibreOffice shows the same model
    in a new frame (e.g. an embedded object).
    """
    if not doc_id:
        return None
    with grammar_registry.lock:
        if doc_id in grammar_registry.closed_doc_ids:
            if model is None:
                return None
            grammar_registry.closed_doc_ids.discard(doc_id)
        existing = grammar_registry.doc_persistence_instances.get(doc_id)
        if existing is None:
            # No model here: binding registers UNO listeners, so it runs after the lock.
            existing = DocumentPersistence(doc_id)
            grammar_registry.doc_persistence_instances[doc_id] = existing
    if model is not None:
        existing._bind_model(model)
    return existing


def persistence_for_model(model: Any) -> DocumentPersistence | None:
    """Return the persistence bound to *model* (RuntimeUID, then identity)."""
    if model is None:
        return None
    uid = get_runtime_uid(model)
    with grammar_registry.lock:
        instances = list(grammar_registry.doc_persistence_instances.values())
    for p in instances:
        other = p.model
        if other is None:
            continue
        if uid:
            other_uid = get_runtime_uid(other)
            if other_uid == uid:
                return p
        if uno_same(other, model):
            return p
    return None
