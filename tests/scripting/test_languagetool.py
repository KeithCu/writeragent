# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for LanguageTool venv helper."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import sys
import threading
import time
from typing import Any

import pytest

from plugin.framework.grammar_rule_ids import LANGUAGETOOL_RULE_PREFIX, make_rule_identifier
from plugin.scripting.venv.languagetool import run_languagetool_check


def test_run_languagetool_check_prefixes_rule_identifier() -> None:
    match = MagicMock()
    match.matched_text = "teh"
    match.context = "teh word"
    match.offset_in_context = 0
    match.error_length = 3
    match.message = "Possible spelling mistake"
    match.sentence = "teh word"
    match.rule_id = "MORFOLOGIK_RULE_EN_US"
    match.replacements = ["the"]

    tool = MagicMock()
    tool.check.return_value = [match]

    with (
        patch.dict(sys.modules, {"language_tool_python": MagicMock()}),
        patch("plugin.scripting.venv.languagetool._LT_CACHE", {"en-US": tool}),
    ):
        res = run_languagetool_check("teh word", "en-US")

    assert len(res["errors"]) == 1
    err = res["errors"][0]
    assert err["rule_identifier"] == make_rule_identifier(LANGUAGETOOL_RULE_PREFIX, "MORFOLOGIK_RULE_EN_US")
    assert err["type"] == "LanguageTool"
    assert err["wrong"] == "teh"


def test_empty_matched_text_is_not_replaced_by_lenient_slice() -> None:
    """``matched_text=""`` reaches the error as ``""`` and is not replaced."""
    matches = [
        SimpleNamespace(
            matched_text="",
            replacements=[],
            offset=0,
            error_length=0,
            message="msg",
            sentence="hello world",
            rule_id="R1",
        ),
        SimpleNamespace(
            matched_text="teh",
            replacements=["the"],
            offset=0,
            error_length=3,
            message="msg",
            sentence="teh",
            rule_id="R2",
        ),
    ]
    tool = MagicMock()
    tool.check.return_value = matches
    with (
        patch.dict(sys.modules, {"language_tool_python": MagicMock()}),
        patch("plugin.scripting.venv.languagetool._LT_CACHE", {"en-US": tool}),
    ):
        res = run_languagetool_check("hello world", "en-US")
    assert [e["wrong"] for e in res["errors"]] == ["", "teh"]


def test_lt_cache_constructs_one_client_under_contention() -> None:
    """Two threads missing the cache must not each start a LanguageTool JVM."""
    constructed = {"n": 0}
    entered = threading.Event()
    release = threading.Event()
    count_lock = threading.Lock()

    class FakeLanguageTool:
        def __init__(self, lang: str) -> None:
            del lang
            with count_lock:
                constructed["n"] += 1
                n = constructed["n"]
            if n == 1:
                entered.set()
                assert release.wait(2.0)
            self.check = MagicMock(return_value=[])

    fake_mod = MagicMock()
    fake_mod.LanguageTool = FakeLanguageTool
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            run_languagetool_check("hello", "en-US")
        except BaseException as exc:
            errors.append(exc)

    with patch.dict(sys.modules, {"language_tool_python": fake_mod}), patch(
        "plugin.scripting.venv.languagetool._LT_CACHE", {}
    ):
        first = threading.Thread(target=worker)
        second = threading.Thread(target=worker)
        first.start()
        assert entered.wait(2.0)
        second.start()
        time.sleep(0.05)
        # First thread is inside LanguageTool() holding the cache lock, so the
        # second must still be waiting rather than constructing its own JVM.
        assert constructed["n"] == 1
        assert second.is_alive()
        release.set()
        first.join(2.0)
        second.join(2.0)
    assert errors == []
    assert constructed["n"] == 1
    assert not first.is_alive()
    assert not second.is_alive()


def test_lt_cache_canonicalizes_locale() -> None:
    calls = []

    def fake_lt_ctor(tag: str) -> MagicMock:
        calls.append(tag)
        m = MagicMock()
        m.check.return_value = []
        return m

    fake_mod = MagicMock()
    fake_mod.LanguageTool = fake_lt_ctor

    cache: dict[str, Any] = {}
    with patch.dict(sys.modules, {"language_tool_python": fake_mod}), patch(
        "plugin.scripting.venv.languagetool._LT_CACHE", cache
    ):
        run_languagetool_check("hello", "en-us")
        run_languagetool_check("hello", "en-US")

    assert calls == ["en-US"]
    assert list(cache.keys()) == ["en-US"]


def test_check_failure_drops_cached_client() -> None:
    tool1 = MagicMock()
    tool1.check.side_effect = RuntimeError("server closed")
    tool2 = MagicMock()
    tool2.check.return_value = []

    tools = [tool1, tool2]

    def fake_lt_ctor(tag: str) -> MagicMock:
        return tools.pop(0)

    fake_mod = MagicMock()
    fake_mod.LanguageTool = fake_lt_ctor

    cache: dict[str, Any] = {}
    with patch.dict(sys.modules, {"language_tool_python": fake_mod}), patch(
        "plugin.scripting.venv.languagetool._LT_CACHE", cache
    ):
        with pytest.raises(RuntimeError) as exc_info:
            run_languagetool_check("hello", "en-US")
        assert "en-US" in str(exc_info.value)
        assert "server closed" in str(exc_info.value)
        assert len(cache) == 0
        tool1.close.assert_called_once_with()

        res = run_languagetool_check("hello", "en-US")
        assert res == {"errors": []}
        assert len(cache) == 1
        assert cache["en-US"] is tool2


def test_check_failure_close_runs_outside_lock_and_ignores_close_error() -> None:
    from plugin.scripting.venv import languagetool

    tool = MagicMock()
    tool.check.side_effect = RuntimeError("jvm died")
    lock_held_during_close: list[bool] = []

    def bad_close() -> None:
        acquired = languagetool._LT_CACHE_LOCK.acquire(blocking=False)
        lock_held_during_close.append(not acquired)
        if acquired:
            languagetool._LT_CACHE_LOCK.release()
        raise OSError("already closed")

    tool.close.side_effect = bad_close
    cache: dict[str, Any] = {"en-US": tool}
    with (
        patch.dict(sys.modules, {"language_tool_python": MagicMock()}),
        patch("plugin.scripting.venv.languagetool._LT_CACHE", cache),
    ):
        with pytest.raises(RuntimeError, match="jvm died"):
            run_languagetool_check("hello", "en-US")
    assert lock_held_during_close == [False]
    assert cache == {}


def test_init_failure_names_locale_and_keeps_cause() -> None:
    cause = RuntimeError("download failed")

    def fake_lt_ctor(tag: str) -> None:
        raise cause

    fake_mod = MagicMock()
    fake_mod.LanguageTool = fake_lt_ctor

    cache: dict[str, Any] = {}
    with patch.dict(sys.modules, {"language_tool_python": fake_mod}), patch(
        "plugin.scripting.venv.languagetool._LT_CACHE", cache
    ):
        with pytest.raises(RuntimeError) as exc_info:
            run_languagetool_check("hello", "fr-FR")
        msg = str(exc_info.value)
        assert "fr-FR" in msg
        assert "download failed" in msg
        assert exc_info.value.__cause__ is cause
        assert len(cache) == 0
