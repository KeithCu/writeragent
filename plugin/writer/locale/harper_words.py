# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Single words checked by Harper, for LibreOffice's spell checker interface.

LibreOffice asks a spell checker about one word at a time, on the main thread, from the timer
that underlines text in Calc, Impress, Draw, text frames and comments. harper-ls lints documents,
so the words go through a queue to a worker that lints them, one word per paragraph, and the
answers are kept. The main thread waits a moment for a new word. A word that is not answered in
time counts as correct; if Harper then finds it wrong, LibreOffice is asked to check its "correct"
words again, which Writer does and Calc, Impress and Draw ignore until the text changes.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from plugin.framework.worker_pool import BackgroundHandle, run_in_background
from plugin.writer.locale.harper import SPELL_RULE

log = logging.getLogger("writeragent.grammar")

# Only Writer asks again after an answer that came late (SwLinguServiceEventListener::processLinguServiceEvent,
# sw/source/uibase/uno/dlelstnr.cxx). Calc, Impress and Draw keep "correct" until the text changes
# (ImpEditEngine::DoOnlineSpelling, editeng/source/editeng/impedit4.cxx). So the caller waits for an answer, but not for long in total when harper-ls
# is stuck: waiting uses up an allowance that grows back slowly. A word usually takes about 1 ms.
# The allowance at the start covers harper-ls starting up.
_START_ALLOWANCE_SEC: float = 5.0
_MAX_ALLOWANCE_SEC: float = 2.0
_ALLOWANCE_PER_SEC: float = 0.2
# One word alone waits no longer than this once harper-ls has answered anything.
_MAX_WORD_WAIT_SEC: float = 1.0
_MAX_BATCH_WORDS = 400
# harper-ls may be downloading when the first words arrive.
_NOT_READY_PAUSE_SEC: float = 0.5
_MAX_NOT_READY_TRIES = 120
_MAX_CACHED_WORDS = 50_000
_PARAGRAPH_BREAK = "\n\n"


@dataclass(frozen=True)
class WordAnswer:
    valid: bool
    suggestions: tuple[str, ...] = ()


_CORRECT = WordAnswer(True)
_NOT_A_PHRASE = WordAnswer(False)

Lint = Callable[[str, str], "dict[str, Any] | None"]


def checkable(word: str) -> str | None:
    """The word as Harper should see it, or None for a word that is not checked.

    LibreOffice asks about "etc." with the full stop and may leave soft hyphens in. Words with
    digits are left alone, as LibreOffice does by default.
    """
    word = word.replace("\u00ad", "").strip().rstrip(".")
    if not word or len(word) > 64 or not any(ch.isalpha() for ch in word) or any(ch.isdigit() for ch in word):
        return None
    return word


def answers_from_errors(words: list[str], errors: list[dict[str, Any]]) -> dict[str, WordAnswer]:
    """Map the spelling errors of a lint of ``_PARAGRAPH_BREAK.join(words)`` back to the words."""
    starts: list[int] = []
    pos = 0
    for word in words:
        starts.append(pos)
        pos += len(word) + len(_PARAGRAPH_BREAK)
    out = dict.fromkeys(words, _CORRECT)
    for err in errors:
        if err["type"] != SPELL_RULE:
            continue
        start = int(err.get("n_error_start", -1))
        for word, word_start in zip(words, starts):
            if word_start <= start < word_start + len(word):
                out[word] = WordAnswer(False, tuple(s for s in err.get("suggestions", ()) if s))
                break
    return out


class WordChecker:
    """Cache and queue between LibreOffice's word-by-word calls and harper-ls."""

    _lint: Lint
    _on_late_wrong: Callable[[], None] | None
    _answered: bool
    _allowance: float
    _allowance_at: float
    _lock: threading.Lock
    _cache: OrderedDict[tuple[str, str], WordAnswer]
    _pending: dict[tuple[str, str], threading.Event]
    _assumed: set[tuple[str, str]]
    _worker: BackgroundHandle | None

    def __init__(self, lint: Lint, *, on_late_wrong: Callable[[], None] | None = None) -> None:
        self._lint = lint
        self._on_late_wrong = on_late_wrong
        # Until the first answer harper-ls counts as starting.
        self._answered = False
        self._allowance = _START_ALLOWANCE_SEC
        self._allowance_at = time.monotonic()
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        self._pending = {}
        # Words LibreOffice was told are correct before Harper answered.
        self._assumed = set()
        self._worker = None

    def check(self, word: str, bcp47: str, *, wait: float | None = None) -> WordAnswer:
        """The answer for *word*, or "correct" when Harper has not answered within *wait*."""
        cleaned = checkable(word)
        if cleaned is None:
            return _CORRECT
        if any(ch.isspace() for ch in cleaned):
            # After a wrong word Writer asks about it together with the word before and after it, in case a
            # dictionary has the phrase (SwTextFrame::AutoSpell_, sw/source/core/txtnode/txtedt.cxx).
            # "Correct" would take the underline off the wrong word.
            return _NOT_A_PHRASE
        key = (bcp47, cleaned)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
            event = self._pending.get(key)
            if event is None:
                event = self._pending[key] = threading.Event()
            self._start_worker_locked()
            if wait is None:
                wait = self._allowed_wait_locked()
        started = time.monotonic()
        if wait > 0:
            event.wait(wait)
        with self._lock:
            self._allowance = max(0.0, self._allowance - (time.monotonic() - started))
            hit = self._cache.get(key)
            if hit is not None:
                return hit
            self._assumed.add(key)
        return _CORRECT

    def _allowed_wait_locked(self) -> float:
        if not self._answered:
            return self._allowance  # does not grow back: harper-ls may be unable to start at all
        now = time.monotonic()
        if self._allowance < _MAX_ALLOWANCE_SEC:
            self._allowance = min(_MAX_ALLOWANCE_SEC, self._allowance + (now - self._allowance_at) * _ALLOWANCE_PER_SEC)
        self._allowance_at = now
        return min(self._allowance, _MAX_WORD_WAIT_SEC)

    def _start_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = run_in_background(self._run, name="harper-words", dedicated=True)

    def _run(self) -> None:
        misses = 0
        while True:
            with self._lock:
                if not self._pending:
                    self._worker = None
                    return
                bcp47 = next(iter(self._pending))[0]
                words = [w for (tag, w) in self._pending if tag == bcp47][:_MAX_BATCH_WORDS]
            answers: dict[str, WordAnswer] | None = None
            failed = False
            try:
                result = self._lint(_PARAGRAPH_BREAK.join(words), bcp47)
                if result is not None:
                    answers = answers_from_errors(words, list(result.get("errors", ())))
            except Exception:
                log.exception("[harper] word check failed (%d words, %s)", len(words), bcp47)
                failed = True
            if answers is None and not failed and misses < _MAX_NOT_READY_TRIES:
                # harper-ls is starting: keep the words and ask again.
                misses += 1
                time.sleep(_NOT_READY_PAUSE_SEC)
                continue
            misses = 0
            late_wrong = False
            with self._lock:
                for word in words:
                    key = (bcp47, word)
                    event = self._pending.pop(key, None)
                    if answers is not None:
                        self._answered = True
                        answer = answers[word]
                        self._cache[key] = answer
                        if key in self._assumed and not answer.valid:
                            late_wrong = True
                    self._assumed.discard(key)
                    if event is not None:
                        event.set()
                while len(self._cache) > _MAX_CACHED_WORDS:
                    self._cache.popitem(last=False)
            if late_wrong and self._on_late_wrong is not None:
                try:
                    self._on_late_wrong()
                except Exception:
                    log.exception("[harper] word check: could not ask LibreOffice to check again")
