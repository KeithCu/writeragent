# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Word queue between LibreOffice's spell checker calls and harper-ls."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from plugin.writer.locale import harper, harper_spellchecker, harper_words
from plugin.writer.locale.harper_words import WordAnswer, WordChecker, answers_from_errors, checkable


def _errors_for(text: str, wrong: dict[str, list[str]], *, rule: str = "SpellCheck") -> dict[str, Any]:
    """What harper_lint_words returns for *text* when the words in *wrong* are misspelled."""
    errors = []
    pos = 0
    for word in text.split("\n\n"):
        if word in wrong:
            errors.append({"type": rule, "n_error_start": pos, "n_error_length": len(word), "suggestions": wrong[word]})
        pos += len(word) + 2
    return {"errors": errors}


@pytest.mark.parametrize(
    ("word", "expected"),
    [("house", "house"), ("etc.", "etc"), ("to\u00adday", "today"), ("2nd", None), ("2027", None), ("...", None), ("", None)],
)
def test_checkable(word: str, expected: str | None) -> None:
    assert checkable(word) == expected


def test_answers_from_errors_maps_each_word_and_ignores_other_rules() -> None:
    words = ["speling", "house", "alot"]
    errors = _errors_for("\n\n".join(words), {"speling": ["spelling"], "alot": ["a lot", ""]})["errors"]
    errors.append({"type": "SentenceCapitalization", "n_error_start": 7, "n_error_length": 3, "suggestions": ["House"]})
    assert answers_from_errors(words, errors) == {
        "speling": WordAnswer(False, ("spelling",)),
        "house": WordAnswer(True),
        "alot": WordAnswer(False, ("a lot",)),
    }


def test_check_waits_for_harper_and_then_answers_from_the_cache() -> None:
    texts: list[str] = []

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        texts.append(text)
        return _errors_for(text, {"speling": ["spelling"]})

    checker = WordChecker(lint)
    assert checker.check("speling", "en-US", wait=2.0) == WordAnswer(False, ("spelling",))
    assert checker.check("house", "en-US", wait=2.0) == WordAnswer(True)
    assert checker.check("speling", "en-US", wait=0.0) == WordAnswer(False, ("spelling",))
    assert texts == ["speling", "house"]


def test_a_phrase_is_not_in_the_dictionary() -> None:
    """Writer asks about "speling test" after "speling"; "correct" would take the underline off "speling"."""

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        raise AssertionError("nothing to ask Harper")

    assert WordChecker(lint).check("speling test.", "en-US") == WordAnswer(False, ())


def test_late_answer_counts_as_correct_and_asks_libreoffice_again(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    asked_again = threading.Event()

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        release.wait(5.0)
        return _errors_for(text, {"speling": ["spelling"]})

    checker = WordChecker(lint, on_late_wrong=asked_again.set)
    assert checker.check("speling", "en-US", wait=0.0).valid
    release.set()
    assert asked_again.wait(5.0)
    assert checker.check("speling", "en-US", wait=0.0) == WordAnswer(False, ("spelling",))


def test_late_correct_answer_does_not_ask_again(monkeypatch: pytest.MonkeyPatch) -> None:
    asked_again = threading.Event()
    done = threading.Event()

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        done.set()
        return {"errors": []}

    checker = WordChecker(lint, on_late_wrong=asked_again.set)
    assert checker.check("house", "en-US", wait=0.0).valid
    assert done.wait(5.0)
    time.sleep(0.05)
    assert not asked_again.is_set()


def test_a_slow_word_does_not_cost_the_next_ones_their_wait() -> None:
    """Calc never asks again, so the words after a slow one still have to wait for their answer."""
    slow = iter([0.3])

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        time.sleep(next(slow, 0.0))
        return _errors_for(text, {"speling": ["spelling"], "wrng": []})

    checker = WordChecker(lint)
    assert not checker.check("speling", "en-US").valid
    assert not checker.check("wrng", "en-US").valid


def test_a_stuck_harper_holds_libreoffice_for_a_limited_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harper_words, "_START_ALLOWANCE_SEC", 0.2)
    monkeypatch.setattr(harper_words, "_ALLOWANCE_PER_SEC", 0.0)
    release = threading.Event()

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        release.wait(5.0)
        return {"errors": []}

    checker = WordChecker(lint)
    started = time.monotonic()
    for number in range(50):
        assert checker.check("word" + "abcdefghij"[number % 10] * (number // 10 + 1), "en-US").valid
    assert time.monotonic() - started < 1.0
    release.set()


def test_the_allowance_grows_back_up_to_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    checker = WordChecker(lambda _text, _bcp47: {"errors": []})
    checker._allowance = 0.0
    now = checker._allowance_at
    monkeypatch.setattr(harper_words.time, "monotonic", lambda: now + 2.0)
    assert checker._allowed_wait_locked() == 0.0  # harper-ls has never answered
    checker._answered = True
    assert checker._allowed_wait_locked() == pytest.approx(0.4)
    monkeypatch.setattr(harper_words.time, "monotonic", lambda: now + 1000.0)
    assert checker._allowed_wait_locked() == harper_words._MAX_WORD_WAIT_SEC
    assert checker._allowance == harper_words._MAX_ALLOWANCE_SEC


def test_words_wait_while_harper_is_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harper_words, "_NOT_READY_PAUSE_SEC", 0.01)
    calls: list[str] = []

    def lint(text: str, bcp47: str) -> dict[str, Any] | None:
        calls.append(text)
        return None if len(calls) < 3 else _errors_for(text, {"speling": []})

    checker = WordChecker(lint)
    assert checker.check("speling", "en-US", wait=5.0) == WordAnswer(False, ())
    assert len(calls) == 3


def test_dialects_are_linted_apart_and_words_together() -> None:
    gate = threading.Event()
    seen: list[tuple[str, str]] = []

    def lint(text: str, bcp47: str) -> dict[str, Any]:
        gate.wait(5.0)
        seen.append((bcp47, text))
        return {"errors": []}

    checker = WordChecker(lint)
    checker.check("first", "en-US", wait=0.0)
    for word, tag in (("house", "en-US"), ("colour", "en-GB"), ("tree", "en-US")):
        checker.check(word, tag, wait=0.0)
    gate.set()
    deadline = time.monotonic() + 5.0
    while len(seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert ("en-GB", "colour") in seen
    american = [text for tag, text in seen if tag == "en-US"]
    assert "\n\n".join(american).split("\n\n") == ["first", "house", "tree"]
    assert len(american) <= 2


def test_failed_lint_does_not_block_the_queue() -> None:
    def lint(text: str, bcp47: str) -> dict[str, Any]:
        raise RuntimeError("harper-ls closed")

    checker = WordChecker(lint)
    assert checker.check("speling", "en-US", wait=2.0).valid


def test_spell_checker_answers_libreoffice(monkeypatch: pytest.MonkeyPatch) -> None:
    """The UNO service: a wrong word gets alternatives, a language Harper does not check counts as correct."""
    monkeypatch.setattr(harper, "harper_lint_words", lambda text, _dir, _tag: _errors_for(text, {"speling": ["spelling"]}))
    monkeypatch.setattr(harper_spellchecker, "init_config", lambda _ctx: None)
    monkeypatch.setattr(harper_spellchecker, "user_config_dir", lambda: "/tmp/lo-user")
    checker = harper_spellchecker.HarperSpellChecker(None)
    english = SimpleNamespace(Language="en", Country="US", Variant="")
    polish = SimpleNamespace(Language="pl", Country="PL", Variant="")

    assert checker.hasLocale(english)
    assert not checker.hasLocale(polish)
    assert not checker.isValid("speling", english, ())
    assert checker.isValid("house", english, ())
    assert checker.isValid("speling", polish, ())
    found = checker.spell("speling", english, ())
    assert (found.getWord(), found.getLocale(), found.getAlternatives(), found.getAlternativesCount()) == ("speling", english, ("spelling",), 1)
    assert checker.spell("house", english, ()) is None
