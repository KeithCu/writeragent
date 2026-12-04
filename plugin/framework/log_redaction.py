# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Word-bounded secret key matching (_is_word_start, _is_word_end, is_secret_key)
# adapted from Hermes Agent (agent/redact.py), MIT License.
"""Masks secret key/value pairs and URLs in log text.

Stdlib only, because the venv worker imports it and must not load
``plugin.framework.config`` or ``uno``.
"""

from __future__ import annotations

import logging
import re
import threading
import urllib.parse
from typing import TYPE_CHECKING, TypedDict

from plugin.framework.process_global import process_global

if TYPE_CHECKING:
    from collections.abc import Iterable

LOG_REDACT_SECRET_PLACEHOLDER = "<redacted>"
# UUIDs, hex keys, base64 and nanoid links are longer than this.
_OPAQUE_SEGMENT_MIN_CHARS = 16
# A model id follows these segments and errors must show it.
_MODEL_ID_PARENTS = frozenset({"models", "deployments"})
# Global log redaction uses a higher floor than per-request redact_secrets so short
# placeholder keys (e.g. "ollama", "test") do not blank out hosts, models, or paths.
_MIN_KNOWN_SECRET_LEN = 8


class _KnownSecretsState(TypedDict):
    lock: threading.Lock
    secrets: set[str]


def _known_secrets_state() -> _KnownSecretsState:
    return process_global("known_secrets_state", lambda: _KnownSecretsState(lock=threading.Lock(), secrets=set()))

_SECRET_KEY_WORD_RE = re.compile(
    r"api[_.\-]?key|token|secret|password|passwd|passphrase|private[_.\-]?key|authorization|bearer|credentials?|cookie",
    re.IGNORECASE,
)
_KEY_WORD_RE = re.compile(r"key", re.IGNORECASE)


def _is_word_start(key: str, idx: int) -> bool:
    if idx == 0:
        return True
    prev = key[idx - 1]
    if not prev.isalnum():
        return True
    if prev.islower() and key[idx].isupper():
        return True
    return prev.isupper() and key[idx].isupper() and idx + 1 < len(key) and key[idx + 1].islower()


def _is_word_end(key: str, end: int) -> bool:
    if end == len(key):
        return True
    nxt = key[end]
    if not nxt.isalnum():
        return True
    if key[end - 1].islower() and nxt.isupper():
        return True
    return key[end - 1].isupper() and nxt.isupper() and end + 1 < len(key) and key[end + 1].islower()


def is_secret_key(key: str) -> bool:
    """Return True if *key* contains a word-bounded secret identifier (e.g. token, apiKey, db_password)."""
    for match in _SECRET_KEY_WORD_RE.finditer(key):
        if _is_word_start(key, match.start()) and _is_word_end(key, match.end()):
            return True
    return False


# One quoted key, then ":" and either an opening quote (with its own escape run) or a number.
# Group 1 is the key's backslash run; group 4 is the value's opening backslash run, which can
# differ when a Python repr is inside JSON or JSON is inside a Python repr.
_SECRET_PAIR_RE = re.compile(r"""(?<!\\)(\\*)(["'])([^"'\\\n]{1,64})\1\2\s*:\s*(?:(\\*)(["'])|(-?\d[\d.eE+-]*))""")
_CLOSING_QUOTE_RES = {
    '"': re.compile(r'(?<!\\)(\\*)"'),
    "'": re.compile(r"(?<!\\)(\\*)'"),
}
_AFTER_VALUE_RE = re.compile(r"""\s*(?:[,}\])"']|\\n|$)""")
# Stop at delimiters, quotes, backslashes, and < > so JSON/repr closers survive and <redacted> stays idempotent.
# Case-sensitive on bare "Bearer" so lowercase English prose ("the bearer of bad news") is untouched;
# a capitalised "Bearer" starting a sentence masks the next word, which is acceptable for logs.
# "Authorization: bearer <tok>" is handled case-insensitively by _redact_bare_secret_pairs.
_BEARER_HEADER_RE = re.compile(r"""\b(Bearer[ \t]+)([^\s,;'"\\<>\]})]+)""")
# Match only key[:=] first so a non-secret key never hides a secret inside its value;
# skip URL query keys (? and &), comparisons ((?!=)), and URL schemes / :: (:(?![/:])).
# Horizontal whitespace only so a trailing ":" or "=" never swallows the next line.
# The unquoted class stops at backslashes, quotes, delimiters, and < > so JSON/repr
# escapes survive and <redacted> stays idempotent.
_BARE_KEY_RE = re.compile(r"(?<![a-zA-Z0-9_.?&])([a-zA-Z][a-zA-Z0-9_.\-]{0,63})[ \t]*(?:=(?!=)|:(?![/:]))[ \t]*")
# Keep only known auth schemes; any other first word is masked as the credential.
# Whitespace after a known scheme may include a line break.
_AUTH_SCHEME_RE = re.compile(r"""(?:basic|bearer|negotiate|ntlm|token)\s+(?=[^\s,;'"\\\]})])""", re.IGNORECASE)
_BARE_OPEN_QUOTE_RE = re.compile(r"""(\\*)(["'])""")
_BARE_UNQUOTED_RE = re.compile(r"""[^\s,;'"\\<>\]})]+""")
# Mask a cookie header through its `; name=value` runs; cookie octets cannot hold space, comma, `;`, quotes, or backslash (RFC 6265 §4.1.1).
_COOKIE_VALUE_RE = re.compile(r"""[^\s,;'"\\<>\]})]+(?:;[ \t]*[^\s,;'"\\<>\]})]+)*""")
_NON_SECRET_LITERALS = frozenset({"true", "false", "none", "null"})


def _find_closing_quote(
    text: str,
    quote_char: str,
    start: int,
    depth: int,
    *,
    after: re.Pattern[str] | None = None,
) -> int | None:
    """Return the end index of the matching closing quote at *depth*, or None if unterminated.

    A closing quote has the value's own escape run plus whole escaped backslashes,
    which come in multiples of ``2 * (depth + 1)``.
    """
    mod = 2 * (depth + 1)
    for c in _CLOSING_QUOTE_RES[quote_char].finditer(text, start):
        if len(c[1]) % mod == depth and (after is None or after.match(text, c.end())):
            return c.end()
    return None


def _redact_quoted_secret_pairs(text: str) -> str:
    """Mask quoted and numeric JSON/Python-repr secret pairs at any escape depth."""
    out: list[str] = []
    pos = at = 0
    while (m := _SECRET_PAIR_RE.search(text, at)) is not None:
        escape = m[1]
        if not is_secret_key(m[3]):
            # Resume at the value: it may be a string that holds another, escaped pair.
            at = m.end(3) + len(escape) + 1
            continue
        if m[5] is None:
            quote = escape + m[2]
            out.append(text[pos : m.start(6)] + quote + LOG_REDACT_SECRET_PLACEHOLDER + quote)
            pos = at = m.end()
            continue
        depth = len(m[4])
        end = _find_closing_quote(text, m[5], m.end(), depth, after=_AFTER_VALUE_RE)
        stop = len(text) if end is None else end - 1 - depth
        out.append(text[pos : m.end()] + LOG_REDACT_SECRET_PLACEHOLDER)
        pos = at = stop
    out.append(text[pos:])
    return "".join(out)


def _redact_bare_secret_pairs(text: str) -> str:
    """Mask bare key[:=]value pairs whose key is a credential name."""
    out: list[str] = []
    pos = 0
    for m in _BARE_KEY_RE.finditer(text):
        if m.start() < pos or not is_credential_name(m[1]):
            continue
        val_start = m.end()
        if m[1].lower().endswith("authorization") and (scheme := _AUTH_SCHEME_RE.match(text, val_start)):
            val_start = scheme.end()
        if q := _BARE_OPEN_QUOTE_RE.match(text, val_start):
            escape, quote_char = q[1], q[2]
            end = _find_closing_quote(text, quote_char, q.end(), len(escape))
            if end is not None:
                close_quote = escape + quote_char
            else:
                # No closing quote anywhere ahead: stop at the line end so an unclosed quote cannot swallow the rest of the record.
                nl = text.find("\n", q.end())
                end = len(text) if nl == -1 else nl
                close_quote = ""
            out.append(text[pos:val_start] + escape + quote_char + LOG_REDACT_SECRET_PLACEHOLDER + close_quote)
            pos = end
        elif u := (_COOKIE_VALUE_RE if m[1].lower().endswith("cookie") else _BARE_UNQUOTED_RE).match(text, val_start):
            if u[0].lower() in _NON_SECRET_LITERALS:
                continue
            out.append(text[pos:val_start] + LOG_REDACT_SECRET_PLACEHOLDER)
            pos = u.end()
    out.append(text[pos:])
    return "".join(out)


def redact_secret_pairs_in_text(text: str) -> str:
    """Mask secret-named key/value pairs, credential headers, and bare Bearer tokens in log text.

    Log lines hold tool arguments as text (raw argument strings, sub-agent replay
    messages, error text), where redact_sensitive_payload_for_log cannot see the keys.
    Handles JSON/Python-repr pairs at any escape depth, bare ``Bearer <tok>`` tokens,
    and bare ``key[:=]value`` pairs/headers (such as ``X-Api-Key: value``,
    ``Authorization: Basic <tok>``, ``Cookie: a=1; b=2``, ``password = value``, and ``access_key=value``).
    Separate from redact_sensitive_payload_for_log because approval cards round-trip
    that function's output through restore_masked, so a partly masked string could be
    sent to the remote server.
    An unterminated JSON or repr value is masked to the end of the text; a quoted bare value
    is masked to its matching closing quote (including across lines), or to the end of its
    line when no closing quote exists.
    """
    has_secret_word = bool(_SECRET_KEY_WORD_RE.search(text))
    if not has_secret_word and not _KEY_WORD_RE.search(text):
        return text
    result = _BEARER_HEADER_RE.sub(rf"\1{LOG_REDACT_SECRET_PLACEHOLDER}", _redact_quoted_secret_pairs(text)) if has_secret_word else text
    return _redact_bare_secret_pairs(result)


_URL_RE = re.compile(r"https?://\S+")


def redact_urls_in_text(text: str) -> str:
    """Mask every http(s) URL in *text*, host included.

    For messages that can hold the MCP tunnel URL: the server has no auth, so the host alone is the credential.
    """
    return _URL_RE.sub(LOG_REDACT_SECRET_PLACEHOLDER, text)


def is_credential_name(name: str) -> bool:
    """True when an HTTP header or bare log field called *name* carries a credential.

    Also used by bare ``key[:=]value`` log redaction (so ``key=`` and ``*key:`` are masked)
    and as the base of ``is_credential_query_name``. Broader than ``is_secret_key``, which also
    judges tool arguments, where names such as ``sort_key`` are data. ``max_tokens`` and
    ``output_modalities`` are not credentials.
    """
    return is_secret_key(name) or name.lower().endswith(("key", "token"))


def is_credential_query_name(name: str) -> bool:
    """True when a URL query parameter called *name* carries a credential.

    Azure Functions passes its key as ``code`` and signed URLs use ``sig``, ``signature`` or
    ``X-Amz-Signature``. Headers with those names are ordinary data.
    """
    low = name.lower()
    return is_credential_name(name) or low in ("code", "sig") or low.endswith("signature")


def redact_secrets(
    text: str,
    secrets: Iterable[str] | None,
    *,
    min_len: int = 4,
) -> str:
    """Replace credential strings with ``<redacted>``. Longer values first."""
    if not text or not secrets:
        return text
    # A short key would punch holes through ordinary text ("k", "1", "test").
    ordered = sorted({secret for secret in secrets if secret and len(secret) >= min_len}, key=len, reverse=True)
    for secret in ordered:
        if secret in text:
            text = text.replace(secret, LOG_REDACT_SECRET_PLACEHOLDER)
    return text


def opaque_segments(segments: list[str]) -> list[str]:
    """Path segments that look like opaque credentials, as written and percent-decoded."""
    secrets: list[str] = []
    for segment in segments:
        decoded = urllib.parse.unquote(segment)
        # All-lowercase segments without digits are words ("model-context-protocol").
        if len(decoded) >= _OPAQUE_SEGMENT_MIN_CHARS and any(ch.isdigit() or ch.isupper() for ch in decoded):
            secrets.extend((segment, decoded))
    return secrets


def request_path_secrets(path: str) -> list[str]:
    """Opaque credential segments in *path* before any model-id parent segment."""
    segments = path.split("/")
    for idx, segment in enumerate(segments):
        if segment in _MODEL_ID_PARENTS:
            segments = segments[:idx]
            break
    return opaque_segments(segments)


def public_path(path: str) -> str:
    """Return *path* with opaque credential segments replaced by ``<redacted>``."""
    return redact_secrets(path, request_path_secrets(path))


def bracket_ipv6_host(host: str) -> str:
    """Put brackets back around an IPv6 literal so the origin can be parsed again.

    ``ParseResult.hostname`` strips the brackets RFC 3986 requires. Rebuilding
    ``http://[::1]:11434`` as ``http://::1:11434`` makes the next parse read
    ``:1:11434`` as the port, and ``_explicit_port`` raises ``INVALID_URL``.
    A colon in the host is an IPv6 literal; wrap it once.
    """
    if ":" not in host or host.startswith("["):
        return host
    return f"[{host}]"


def without_userinfo(rest: str, tail: str) -> str:
    """What follows the last "@" of *rest*, or "" when the cut-off query or fragment *tail* has an "@".

    For text that does not parse as an absolute URL: a raw "/" may be part of the password (keep only
    what follows the last "@"), and a raw "?" or "#" in the password hides the "@" in *tail*.
    """
    return "" if "@" in tail else rest.rpartition("@")[2]


# Userinfo is stripped for any scheme up to whitespace, `\`, `/`, `?`, or `#` (raw spaces
# or `\` inside a password are not spanned). Without the lookbehind, each character of a
# long unbroken run starts a new scan (quadratic time). Path/query masking runs only on
# http(s)/ws(s) URLs up to whitespace, `"`, `\`, `<`, or `>`, leaving file:// and
# vnd.sun.star.* paths intact. Span `<redacted>` placeholders so URLs containing an
# already-masked known secret still have their trailing path segments and queries masked.
# Apostrophes and closing parens stay allowed; over-masking a log line is acceptable,
# under-masking is not. `#` is included in `_QUERY_CREDENTIAL_RE` because URL fragments
# carry OAuth tokens (e.g. `#access_token=...`).
_SCHEME_USERINFO_RE = re.compile(r"(?<![a-z0-9+.-])([a-z0-9+.-]+://)([^\s\\/?#]+)@", re.IGNORECASE)
_SCHEME_URL_RE = re.compile(
    rf"(?:https?|wss?)://(?:{re.escape(LOG_REDACT_SECRET_PLACEHOLDER)}|[^\s\"\\<>])+",
    re.IGNORECASE,
)
_QUERY_CREDENTIAL_RE = re.compile(r"([?&#])([a-zA-Z0-9_.-]+)=([^&\s\"\\<>#]+)")


def _mask_scheme_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    # Strip trailing sentence/quote delimiters so wrapped URLs keep their closing punctuation.
    stripped = raw.rstrip(".,;:!?'\")]}")
    suffix = raw[len(stripped) :]
    if not stripped:
        return raw
    try:
        parsed = urllib.parse.urlparse(stripped)
        host = bracket_ipv6_host(parsed.hostname or "")
        port = parsed.port
        port_str = f":{port}" if port else ""
        scheme = parsed.scheme or "http"
        path = public_path(parsed.path or "")
        return f"{scheme}://{host}{port_str}{path}{suffix}"
    except ValueError:
        base, *tail = re.split(r"[?#]", stripped, maxsplit=1)
        scheme, sep, rest = base.partition("://")
        rest = without_userinfo(rest, tail[0] if tail else "")
        host_part, slash, path_part = rest.partition("/")
        masked_path = public_path(path_part) if slash else ""
        path_str = f"/{masked_path}" if slash else ""
        return f"{scheme}{sep}{host_part}{path_str}{suffix}"


def _mask_query_credential(match: re.Match[str]) -> str:
    if is_credential_query_name(match.group(2)):
        return f"{match.group(1)}{match.group(2)}={LOG_REDACT_SECRET_PLACEHOLDER}"
    return match.group(0)


def _strip_url_userinfo(text: str) -> str:
    """Shared userinfo-stripping step for URL redaction, guarded by a cheap ``://`` pre-check."""
    if "://" in text:
        return _SCHEME_USERINFO_RE.sub(r"\1", text)
    return text


def _mask_query_credentials(text: str) -> str:
    """Shared query/fragment credential-masking step for URL redaction, guarded by a delimiter pre-check."""
    if "?" in text or "&" in text or "#" in text:
        return _QUERY_CREDENTIAL_RE.sub(_mask_query_credential, text)
    return text


def redact_url_credentials_in_text(text: str) -> str:
    """Strip userinfo from any scheme URL, mask http(s)/ws(s) path/query, and mask credential query params."""
    if not text:
        return text
    text = _strip_url_userinfo(text)
    if "://" in text:
        text = _SCHEME_URL_RE.sub(_mask_scheme_url, text)
    return _mask_query_credentials(text)


def strip_url_credentials(text: str) -> str:
    """Strip userinfo from scheme URLs and mask credential query values; host, path and other query parameters stay."""
    if not text:
        return text
    return _mask_query_credentials(_strip_url_userinfo(text))


def register_known_secret(secret: str | None) -> None:
    """Register a runtime secret value so RedactingFormatter masks it in every log record."""
    if not secret or len(secret) < _MIN_KNOWN_SECRET_LEN or secret == LOG_REDACT_SECRET_PLACEHOLDER or secret.isspace():
        return
    stripped = secret.strip()
    state = _known_secrets_state()
    with state["lock"]:
        state["secrets"].add(secret)
        if stripped != secret and len(stripped) >= _MIN_KNOWN_SECRET_LEN and stripped != LOG_REDACT_SECRET_PLACEHOLDER:
            state["secrets"].add(stripped)


def clear_known_secrets() -> None:
    """Clear registered runtime secrets (for test isolation)."""
    state = _known_secrets_state()
    with state["lock"]:
        state["secrets"].clear()


def redact_known_secrets_in_text(text: str) -> str:
    """Replace any registered known secret values in *text* with ``<redacted>``."""
    if not text:
        return text
    state = _known_secrets_state()
    with state["lock"]:
        if not state["secrets"]:
            return text
        snapshot = list(state["secrets"])
    return redact_secrets(text, snapshot, min_len=_MIN_KNOWN_SECRET_LEN)


def redact_log_text(text: str) -> str:
    """Mask secret key/value pairs, URL credentials/queries, and known secrets in *text*."""
    # Known secrets first: pattern passes stop at delimiters and would mask only a prefix,
    # hiding the rest from exact matching; _SCHEME_URL_RE spans <redacted> for trailing segments.
    text = redact_known_secrets_in_text(text)
    text = redact_secret_pairs_in_text(text)
    return redact_url_credentials_in_text(text)


class RedactingFormatter(logging.Formatter):
    """Masks secrets in the finished line (``redact_log_text``)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))
