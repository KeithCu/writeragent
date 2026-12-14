# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Debug/eval-only config overrides via environment variables.

Eval-2 needs larger tool-round and ``chat_max_tokens`` budgets (Sonnet 5.5 spent
all 16384 tokens on adaptive thinking in Reverse Tenant) without writing
``writeragent.json``. Release OXTs omit this module completely (see
``omit_debug_only_modules`` in ``scripts/strip_code.py`` and ``scripts/build_oxt.py``).
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

# Kept in lockstep with scripts/eval_2_headed.py (ENV_MAX_TOOL_ROUNDS / ENV_CHAT_MAX_TOKENS).
ENV_MAX_TOOL_ROUNDS = "WRITERAGENT_EVAL_MAX_TOOL_ROUNDS"
ENV_CHAT_MAX_TOKENS = "WRITERAGENT_EVAL_CHAT_MAX_TOKENS"

_ENV_BY_KEY = {
    "chatbot.max_tool_rounds": ENV_MAX_TOOL_ROUNDS,
    "chat_max_tokens": ENV_CHAT_MAX_TOKENS,
}
_WARNED_INVALID: set[tuple[str, str]] = set()


def get_eval_config_override(key: str) -> int | None:
    """Return an integer eval override from the environment, or ``None``."""
    env_var = _ENV_BY_KEY.get(key)
    if env_var is None:
        return None
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        value = int(stripped)
    except ValueError:
        _warn_invalid_once(env_var, raw)
        return None
    if value <= 0:
        _warn_invalid_once(env_var, raw)
        return None
    return value


def _warn_invalid_once(env_var: str, raw: str) -> None:
    pair = (env_var, raw)
    if pair not in _WARNED_INVALID:
        _WARNED_INVALID.add(pair)
        log.warning("Ignoring invalid %s=%r (expected positive integer)", env_var, raw)
