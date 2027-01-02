# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared text splitting for embeddings index (sentence chunks for prose; 512/64 for tabular/slides)."""
from __future__ import annotations

from typing import Any

from plugin.embeddings.embeddings_fs import LocaleTextRun
from plugin.framework.deal_shim import DEAL_MAX_TOKEN, ascii_bounded, deal
from plugin.framework import grammar_rule_ids

CHUNK_SIZE = 512
CHUNK_OVERLAP = 64
MIN_CHUNK = 120
DEFAULT_SENTENCE_LOCALE = "en@ss=standard"


# ascii_bounded(locale) admits control chars (e.g. \x01) that ICU SentenceBreaker rejects.
def _deal_sentence_locale_ok(locale: object) -> bool:
    return locale == DEFAULT_SENTENCE_LOCALE or ascii_bounded(locale, DEAL_MAX_TOKEN)


def _deal_chunk_base_meta_ok(base_meta: object) -> bool:
    """Any plain dict with string keys.

    Paths and titles can be longer than DEAL_MAX_SOURCE, so there is no
    length cap; the body copies the mapping.
    """
    return type(base_meta) is dict and all(type(k) is str for k in base_meta)


def _deal_run_locale_ok(locale: object) -> bool:
    return locale is None or ascii_bounded(locale, DEAL_MAX_TOKEN)


def _deal_locale_run_ok(run: object) -> bool:
    return _deal_run_locale_ok(getattr(run, "locale_bcp47", None))


def _deal_str_ok(text: object) -> bool:
    return isinstance(text, str)


def _deal_span_list_ok(spans: object) -> bool:
    return isinstance(spans, list)


def _embeddings_pip_install_hint() -> str:
    from plugin.embeddings.venv.embeddings_index import EMBEDDINGS_VENV_PIP_INSTALL

    return EMBEDDINGS_VENV_PIP_INSTALL


def _import_splitter() -> Any:
    import importlib

    try:
        mod = importlib.import_module("langchain_text_splitters")
    except ImportError as exc:
        raise ImportError(
            "langchain-text-splitters is not installed in the configured Python venv. "
            f"Install with: {_embeddings_pip_install_hint()}"
        ) from exc
    return mod.RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
        separators=["\n\n", "\n", " ", ""],
    )


@deal.pre(
    lambda text, locale=DEFAULT_SENTENCE_LOCALE, *_unused, **__: _deal_str_ok(text)
    and _deal_sentence_locale_ok(locale)
)
def split_passage_to_sentences(text: str, locale: str = DEFAULT_SENTENCE_LOCALE) -> list[tuple[int, int, str]]:
    """Split *text* into ``(char_start, char_end, sentence)`` relative to *text*."""
    if not text.strip():
        return []

    try:
        from icu4py.breakers import SentenceBreaker
    except ImportError as exc:
        raise ImportError(
            "icu4py is not installed in the configured Python venv. "
            f"Install with: {_embeddings_pip_install_hint()}"
        ) from exc

    sentences: list[tuple[int, int, str]] = []
    search_from = 0
    for piece in SentenceBreaker(text, locale):
        sent = str(piece)
        if not sent:
            continue
        start = text.find(sent, search_from)
        if start < 0:
            start = search_from
        end = start + len(sent)
        sentences.append((start, end, sent))
        search_from = end
    return sentences or [(0, len(text), text)]


@deal.pre(
    lambda passage, spans, base_meta, *_unused, **__: _deal_str_ok(passage)
    and _deal_span_list_ok(spans)
)
@deal.post(lambda result: isinstance(result, list))
def _meta_chunks_from_spans(
    passage: str,
    spans: list[tuple[int, int]],
    base_meta: dict[str, Any],
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for char_start, char_end in spans:
        piece = passage[char_start:char_end]
        if not piece.strip():
            continue
        meta = dict(base_meta)
        meta.update({"char_start": char_start, "char_end": char_end, "text": piece})
        chunks.append(meta)
    return chunks


def _sentences_spans_ok(sentences: object) -> bool:
    """True when *sentences* is ordered ``(start, end, text)`` with ``0 <= start <= end``.

    Successive starts must be ``>=`` the previous end (production splitters are sequential).
    """
    # crosshair: off
    if not isinstance(sentences, list):
        return False
    prev_end: int | None = None
    for item in sentences:
        if not (isinstance(item, tuple) and len(item) == 3):
            return False
        start, end, _sent = item
        if not (isinstance(start, int) and isinstance(end, int) and 0 <= start <= end):
            return False
        if prev_end is not None and start < prev_end:
            return False
        prev_end = end
    return True


def _filter_ordered_sentence_spans(
    sentences: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    """Drop invalid / out-of-order triples (deal_shim is a no-op under LibreOffice)."""
    ordered: list[tuple[int, int, str]] = []
    prev_end: int | None = None
    for start, end, sent in sentences:
        if not (isinstance(start, int) and isinstance(end, int) and 0 <= start <= end):
            continue
        if prev_end is not None and start < prev_end:
            continue
        ordered.append((start, end, sent))
        prev_end = end
    return ordered


@deal.pre(
    lambda passage, sentences, *_unused, **__: _deal_str_ok(passage)
    and _sentences_spans_ok(sentences)
)
@deal.post(lambda result: isinstance(result, list) and all(isinstance(s, tuple) and len(s) == 2 and 0 <= s[0] <= s[1] for s in result))
def _merge_small_sentences_to_spans(
    passage: str,
    sentences: list[tuple[int, int, str]],
    *,
    min_chunk: int = MIN_CHUNK,
) -> list[tuple[int, int]]:
    """One chunk per sentence; glue consecutive sub-*min_chunk* sentences within the passage."""
    sentences = _filter_ordered_sentence_spans(sentences)
    if not sentences:
        return []

    spans: list[tuple[int, int]] = []
    buffer_start: int | None = None
    buffer_end: int | None = None

    def buffer_len() -> int:
        if buffer_start is None or buffer_end is None:
            return 0
        return buffer_end - buffer_start

    def flush_buffer(*, fold_remainder: bool) -> None:
        nonlocal buffer_start, buffer_end
        if buffer_start is None or buffer_end is None:
            return
        if fold_remainder and buffer_len() < min_chunk and spans and buffer_end >= spans[-1][0]:
            prev_start, _prev_end = spans[-1]
            spans[-1] = (prev_start, buffer_end)
        else:
            spans.append((buffer_start, buffer_end))
        buffer_start = None
        buffer_end = None

    for start, end, sent in sentences:
        sent_len = len(sent)
        if buffer_start is None:
            if sent_len >= min_chunk:
                spans.append((start, end))
                continue
            buffer_start = start
            buffer_end = end
            continue

        if sent_len >= min_chunk:
            flush_buffer(fold_remainder=True)
            spans.append((start, end))
            continue

        buffer_end = end
        if buffer_len() >= min_chunk:
            flush_buffer(fold_remainder=False)

    if buffer_start is not None and buffer_end is not None:
        flush_buffer(fold_remainder=True)

    return spans


@deal.pre(lambda passage: _deal_str_ok(passage))
def _split_passage_whitespace_to_sentences(passage: str) -> list[tuple[int, int, str]]:
    # crosshair: off
    from plugin.writer.locale.grammar_proofread_locale import GRAMMAR_WHITESPACE_RUN_RE, split_sentence_chunks_by_separator_regex

    sentences: list[tuple[int, int, str]] = []
    for start, chunk in split_sentence_chunks_by_separator_regex(passage, GRAMMAR_WHITESPACE_RUN_RE):
        end = start + len(chunk)
        sentences.append((start, end, chunk))
    return sentences or [(0, len(passage), passage)]


def bcp47_to_icu_sentence_breaker_locale(bcp47: str) -> str:
    """Map a canonical BCP-47 tag to an ``icu4py`` ``SentenceBreaker`` locale (``@ss=standard``)."""
    tag = grammar_rule_ids.normalize_detected_bcp47(bcp47) or bcp47.strip().replace("_", "-")
    parts = tag.split("-") if tag else []
    lang = parts[0].lower() if parts else ""
    if not lang or lang == "en":
        return DEFAULT_SENTENCE_LOCALE
    script = ""
    country = ""
    for subtag in parts[1:]:
        if len(subtag) == 1:
            break
        if not script and len(subtag) == 4 and subtag.isascii() and subtag.isalpha():
            script = subtag.title()
        elif subtag.isascii() and (
            (len(subtag) == 2 and subtag.isalpha()) or (len(subtag) == 3 and subtag.isdigit())
        ):
            country = subtag.upper()
            break
    base = "_".join(part for part in (lang, script, country) if part)
    return f"{base}@ss=standard"


@deal.pre(
    lambda passage, locale_bcp47=None, *_unused, **__: _deal_str_ok(passage)
    and (locale_bcp47 is None or ascii_bounded(locale_bcp47, DEAL_MAX_TOKEN))
)
def _split_prose_passage_to_spans(passage: str, locale_bcp47: str | None = None) -> list[tuple[int, int]]:
    # crosshair: off
    from plugin.writer.locale.grammar_proofread_locale import (
        is_whitespace_sentence_locale,
    )

    canon = grammar_rule_ids.normalize_detected_bcp47(locale_bcp47) if locale_bcp47 else None
    if canon and is_whitespace_sentence_locale(canon):
        sentences = _split_passage_whitespace_to_sentences(passage)
    elif canon:
        sentences = split_passage_to_sentences(passage, bcp47_to_icu_sentence_breaker_locale(canon))
    else:
        sentences = split_passage_to_sentences(passage)
    if not sentences:
        return []
    if len(sentences) == 1:
        start, end, _sent = sentences[0]
        return [(start, end)]
    return _merge_small_sentences_to_spans(passage, sentences)


@deal.pre(lambda passage, *_unused, **__: _deal_str_ok(passage))
def _split_non_prose_passage_to_spans(passage: str) -> list[tuple[int, int]]:
    if len(passage) <= CHUNK_SIZE:
        return [(0, len(passage))]

    splitter = _import_splitter()
    pieces = splitter.split_text(passage)
    if not pieces:
        return []

    spans: list[tuple[int, int]] = []
    search_from = 0
    for piece in pieces:
        idx = passage.find(piece, search_from)
        if idx < 0:
            idx = search_from
        char_start = idx
        char_end = idx + len(piece)
        spans.append((char_start, char_end))
        search_from = max(0, char_end - CHUNK_OVERLAP)
    return spans


@deal.pre(
    lambda text, runs, base_meta, *args, **kwargs: _deal_str_ok(text)
    and _deal_span_list_ok(runs)
    and _deal_chunk_base_meta_ok(base_meta)
    and all(_deal_locale_run_ok(r) for r in runs)
    and _deal_run_locale_ok(kwargs.get("doc_default_locale"))
)
def split_passage_locale_runs_to_chunk_meta(
    text: str,
    runs: list[LocaleTextRun],
    base_meta: dict[str, Any],
    *,
    doc_default_locale: str | None = None,
) -> list[dict[str, Any]]:
    """Split one passage using per-run locales; MIN_CHUNK glue never crosses locale boundaries."""
    if not text.strip() or not runs:
        return []

    all_spans: list[tuple[int, int]] = []
    for run in runs:
        run_text = text[run.char_start : run.char_end]
        if not run_text.strip():
            continue
        locale = run.locale_bcp47 if run.locale_bcp47 is not None else doc_default_locale
        run_spans = _split_prose_passage_to_spans(run_text, locale)
        for start, end in run_spans:
            all_spans.append((run.char_start + start, run.char_start + end))

    if not all_spans:
        return []

    all_spans.sort()
    return _meta_chunks_from_spans(text, all_spans, base_meta)


@deal.pre(
    lambda text, base_meta, *args, **kwargs: _deal_str_ok(text)
    and _deal_chunk_base_meta_ok(base_meta)
    and _deal_run_locale_ok(kwargs.get("locale_bcp47"))
)
def split_passage_to_chunk_meta(
    text: str,
    base_meta: dict[str, Any],
    *,
    prose: bool = True,
    locale_bcp47: str | None = None,
) -> list[dict[str, Any]]:
    # crosshair: off
    """Split one passage into embed-sized chunks with char offsets relative to passage text."""
    stripped = text.strip()
    if not stripped:
        return []

    if prose:
        runs = [LocaleTextRun(char_start=0, char_end=len(stripped), locale_bcp47=locale_bcp47)]
        return split_passage_locale_runs_to_chunk_meta(
            stripped,
            runs,
            base_meta,
            doc_default_locale=locale_bcp47,
        )

    spans = _split_non_prose_passage_to_spans(stripped)
    return _meta_chunks_from_spans(stripped, spans, base_meta)


__all__ = [
    "CHUNK_OVERLAP",
    "CHUNK_SIZE",
    "DEFAULT_SENTENCE_LOCALE",
    "MIN_CHUNK",
    "split_passage_locale_runs_to_chunk_meta",
    "split_passage_to_chunk_meta",
    "split_passage_to_sentences",
]
