# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""LibreHarper Linguistic2 XSpellChecker: Harper's spelling wherever LibreOffice spells.

LibreOffice sends whole sentences to a grammar checker only in Writer's body text. Cells,
slides, drawings, text frames and comments get the spell checker alone, one word at a time.
This service answers those words through the same harper-ls as the proofreader.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, cast

# Minimal stdlib-only bootstrap (same walk as harper_proofreader) before plugin imports.
_this = os.path.abspath(__file__)
for _idx in range(4):
    _this = os.path.dirname(_this)
if _this not in sys.path:
    sys.path.insert(0, _this)

from plugin.framework.uno_bootstrap import ensure_plugin_on_path

ensure_plugin_on_path(__file__, levels_up=4, also_add_lib=True)

import unohelper

from plugin.framework.config import init_config, user_config_dir
from plugin.framework.constants import EXTENSION_ID_LIBREHARPER
from plugin.framework.queue_executor import main
from plugin.writer.locale import harper
from plugin.writer.locale.grammar_proofread_locale import uno_locales_for_tags
from plugin.writer.locale.harper_words import WordAnswer, WordChecker

try:
    from com.sun.star.lang import XServiceDisplayName, XServiceInfo
    from com.sun.star.linguistic2 import XLinguServiceEventBroadcaster, XSpellAlternatives, XSpellChecker

    _BASES: tuple[type, ...] = (unohelper.Base, XSpellChecker, XLinguServiceEventBroadcaster, XServiceInfo, XServiceDisplayName)
    _ALT_BASES: tuple[type, ...] = (unohelper.Base, XSpellAlternatives)
except ImportError:  # unit tests without LibreOffice
    _BASES = (object,)
    _ALT_BASES = (object,)

log = logging.getLogger("writeragent.grammar")

IMPLEMENTATION_NAME = f"{EXTENSION_ID_LIBREHARPER}.comp.pyuno.HarperSpellChecker"
SERVICE_NAME = "com.sun.star.linguistic2.SpellChecker"
SERVICE_DISPLAY_NAME = "LibreHarper"
# com.sun.star.linguistic2.LinguServiceEventFlags.SPELL_CORRECT_WORDS_AGAIN
_SPELL_CORRECT_WORDS_AGAIN = 1
# com.sun.star.linguistic2.SpellFailure.SPELLING_ERROR
_SPELLING_ERROR = 4


class _Alternatives(*_ALT_BASES):  # type: ignore[misc]  # pyright: ignore[reportUntypedBaseClass]
    _word: str
    _locale: Any
    _suggestions: tuple[str, ...]

    def __init__(self, word: str, locale: Any, suggestions: tuple[str, ...]) -> None:
        self._word = word
        self._locale = locale
        self._suggestions = suggestions

    def getWord(self) -> str:
        return self._word

    def getLocale(self) -> Any:
        return self._locale

    def getFailureType(self) -> int:
        return _SPELLING_ERROR

    def getAlternativesCount(self) -> int:
        return len(self._suggestions)

    def getAlternatives(self) -> tuple[str, ...]:
        return self._suggestions


class HarperSpellChecker(*_BASES):  # type: ignore[misc]  # pyright: ignore[reportUntypedBaseClass]
    """Answers LibreOffice's word-by-word spelling questions from Harper."""

    ctx: Any
    _listeners: list[Any]
    _locales: tuple[Any, ...] | None
    _user_config_dir: str
    _words: WordChecker

    def __init__(self, ctx: Any, *args: Any) -> None:
        del args
        self.ctx = ctx
        self._listeners = []
        self._locales = None
        self._user_config_dir = ""
        self._words = WordChecker(self._lint, on_late_wrong=self._ask_again)

    def _lint(self, text: str, bcp47: str) -> dict[str, Any] | None:
        return harper.harper_lint_words(text, self._user_config_dir, bcp47)

    def _answer(self, word: str, locale: Any) -> WordAnswer | None:
        """None when Harper does not check *locale*: the word then counts as correct."""
        bcp47 = harper.normalize_harper_locale_to_bcp47(locale)
        if bcp47 is None:
            return None
        if not self._user_config_dir:
            # Needs UNO, so it happens here on LibreOffice's thread: the worker that lints the words
            # must not call into LibreOffice while this thread waits for it.
            init_config(self.ctx)
            self._user_config_dir = user_config_dir() or ""
        return self._words.check(word, bcp47)

    # XSupportedLocales
    def getLocales(self) -> tuple[Any, ...]:
        try:
            if self._locales is None:
                self._locales = uno_locales_for_tags(harper.HARPER_LOCALE_TAGS)
            return self._locales
        except Exception as e:
            log.warning("[harper] spell checker getLocales: %s", e, exc_info=True)
            return ()

    def hasLocale(self, aLocale: Any) -> bool:
        try:
            return aLocale is not None and harper.normalize_harper_locale_to_bcp47(aLocale) is not None
        except Exception as e:
            log.warning("[harper] spell checker hasLocale: %s", e, exc_info=True)
            return False

    # XSpellChecker
    def isValid(self, aWord: str, aLocale: Any, aProperties: Any) -> bool:
        del aProperties
        try:
            answer = self._answer(aWord, aLocale)
            return answer is None or answer.valid
        except Exception:
            log.exception("[harper] spell checker isValid failed; the word counts as correct")
            return True

    def spell(self, aWord: str, aLocale: Any, aProperties: Any) -> Any:
        del aProperties
        try:
            answer = self._answer(aWord, aLocale)
            if answer is None or answer.valid:
                return None
            return _Alternatives(aWord, aLocale, answer.suggestions)
        except Exception:
            log.exception("[harper] spell checker spell failed; the word counts as correct")
            return None

    # XLinguServiceEventBroadcaster
    def addLinguServiceEventListener(self, xLstnr: Any) -> bool:
        if xLstnr is None:
            return False
        self._listeners.append(xLstnr)
        return True

    def removeLinguServiceEventListener(self, xLstnr: Any) -> bool:
        try:
            self._listeners.remove(xLstnr)
        except ValueError:
            return False
        return True

    def _ask_again(self) -> None:
        """Harper found a word wrong after LibreOffice was told it is correct."""
        main.post(self._broadcast_correct_words_again)

    def _broadcast_correct_words_again(self) -> None:
        import uno

        event = cast("Any", uno.createUnoStruct("com.sun.star.linguistic2.LinguServiceEvent"))
        event.Source = self
        event.nEvent = _SPELL_CORRECT_WORDS_AGAIN
        for listener in list(self._listeners):
            try:
                listener.processLinguServiceEvent(event)
            except Exception:
                log.debug("[harper] spell checker listener failed", exc_info=True)

    # XServiceDisplayName
    def getServiceDisplayName(self, aLocale: Any) -> str:
        del aLocale
        return SERVICE_DISPLAY_NAME

    # XServiceInfo
    def getImplementationName(self) -> str:
        return IMPLEMENTATION_NAME

    def supportsService(self, ServiceName: str) -> bool:
        return ServiceName == SERVICE_NAME

    def getSupportedServiceNames(self) -> tuple[str, ...]:
        return (SERVICE_NAME,)


try:
    g_ImplementationHelper = unohelper.ImplementationHelper()
    g_ImplementationHelper.addImplementation(HarperSpellChecker, IMPLEMENTATION_NAME, (SERVICE_NAME,))
except (ImportError, AttributeError):
    g_ImplementationHelper = None  # type: ignore[assignment]
