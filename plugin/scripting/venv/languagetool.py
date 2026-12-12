# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted LanguageTool grammar checker executing inside the user's virtual environment."""

import logging
import threading
from typing import Any

from plugin.framework.grammar_rule_ids import (
    LANGUAGETOOL_RULE_PREFIX,
    grammar_match,
    make_rule_identifier,
    normalize_detected_bcp47,
)

log = logging.getLogger(__name__)

# Global cache of initialized LanguageTool clients to avoid JVM startup/restart overhead.
# Check-then-set must be locked: two threads that both miss the key would
# each construct LanguageTool(), and the loser's JVM would be orphaned.
_LT_CACHE: dict[str, Any] = {}
_LT_CACHE_LOCK = threading.Lock()


def _cached_languagetool(bcp47_clean: str) -> Any:
    """Return the cached client, constructing at most one per locale."""
    try:
        import language_tool_python  # type: ignore
    except ImportError:
        raise RuntimeError(
            "The 'language-tool-python' package is not installed in the venv. "
            "Please run 'uv pip install language-tool-python' or equivalent in your configured virtual environment."
        )

    with _LT_CACHE_LOCK:
        tool = _LT_CACHE.get(bcp47_clean)
        if tool is not None:
            return tool
        try:
            # Starts local Java server (or queries existing one)
            tool = language_tool_python.LanguageTool(bcp47_clean)
        except Exception as e:
            raise RuntimeError(
                f"Failed to initialize LanguageTool for locale {bcp47_clean}. "
                "Java 17+ is required by language-tool-python 3.x, and the first run "
                f"downloads the LanguageTool distribution. Error: {e}"
            ) from e
        _LT_CACHE[bcp47_clean] = tool
        return tool


def run_languagetool_check(text: str, bcp47: str) -> dict[str, Any]:
    """Execute grammar check on text using language_tool_python in the venv."""
    # The action is public: "en", "en-us", and "en_US" are one LanguageTool
    # language and must not start three JVMs.
    bcp47_clean = normalize_detected_bcp47(bcp47) or bcp47.replace("_", "-")
    tool = _cached_languagetool(bcp47_clean)

    try:
        matches = tool.check(text)
        errors = [
            grammar_match(
                # matched_text of "" is a real value; do not or-fallback.
                wrong=m.matched_text,
                correct=m.replacements[0] if m.replacements else "",
                n_error_start=m.offset,
                n_error_length=m.error_length,
                short_comment=m.message,
                full_comment=m.sentence,
                rule_identifier=make_rule_identifier(LANGUAGETOOL_RULE_PREFIX, m.rule_id),
                suggestions=m.replacements[:5],
                reason=m.message,
                type="LanguageTool",
            )
            for m in matches
        ]
    except Exception as e:
        # A cached client whose JVM exited must not be reused for every later
        # sentence; forget it so the next check starts a fresh one.
        # Identity check: another thread may already have stored a replacement.
        evicted = False
        with _LT_CACHE_LOCK:
            if _LT_CACHE.get(bcp47_clean) is tool:
                _LT_CACHE.pop(bcp47_clean, None)
                evicted = True
        if evicted:
            # Close the evicted client so its JVM does not outlive it; outside
            # the lock because close() waits for the JVM to exit. Only the
            # thread that popped it closes it.
            try:
                tool.close()
            except Exception:
                log.debug("LanguageTool close failed", exc_info=True)
        raise RuntimeError(f"LanguageTool check failed for {bcp47_clean}: {e}") from e
    return {"errors": errors}
