# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""GitHub bug-report URL builder and browser launcher.

Opens https://github.com/KeithCu/writeragent/issues/new with a pre-filled body
(OS, LibreOffice, endpoint, chat model, etc.). No GitHub CLI required.

Browser open order:
1. UNO ``com.sun.star.system.SystemShellExecute`` with ``URIS_ONLY``
2. stdlib ``webbrowser.open`` fallback
"""

from __future__ import annotations

import logging
import os
import platform
import sys
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit
import uno
from com.sun.star.system import SystemShellExecuteFlags

from plugin.framework.client.http_security import collect_secrets, redact_secrets, secrets_from_target
from plugin.framework.errors import best_effort

log = logging.getLogger(__name__)

BUG_REPORT_ISSUES_URL = "https://github.com/KeithCu/writeragent/issues/new"

# The cap is on the encoded URL because percent-encoding expands newlines and
# non-ASCII; GitHub/proxy request lines sit near 8 KB.
_MAX_URL_CHARS = 8000
_TRUNCATED = "[truncated]"


def _redact_endpoint(endpoint: str) -> str:
    """Drop userinfo, query and fragment (they can carry credentials) before publishing."""
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return "<redacted endpoint>"
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def _get_lo_product_info(ctx: Any) -> dict[str, str]:
    """Read LibreOffice version strings from setup configuration."""
    def _read() -> dict[str, str]:
        out: dict[str, str] = {}
        smgr = ctx.getServiceManager()
        config_provider = smgr.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
        node = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="nodepath", Value="/org.openoffice.Setup/Product")
        ca = config_provider.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", (node,))
        info = ca.getPropertySetInfo()
        for key, prop in (
            ("name", "ooName"),
            ("about", "ooSetupVersionAboutBox"),
            ("version", "ooSetupVersion"),
            ("suffix", "ooSetupVersionAboutBoxSuffix"),
        ):
            if info.hasPropertyByName(prop):
                val = ca.getPropertyValue(prop)
                if val is not None:
                    text = str(val).strip()
                    if text:
                        out[key] = text
        return out

    return best_effort(_read, "bug_report: read LO product info", {})


def _format_lo_version(product: dict[str, str]) -> str:
    about = product.get("about", "")
    if about:
        suffix = product.get("suffix", "")
        return f"{about} {suffix}".strip()
    name = product.get("name", "")
    version = product.get("version", "")
    nv = " ".join(part for part in (name, version) if part)
    return nv or "unknown"


def _issue_sections(ctx: Any | None = None) -> tuple[str, str]:
    """Return (header, rest) sections for environment and issue body."""
    from plugin.framework.config import get_config, get_current_endpoint, user_config_dir
    from plugin.framework.i18n import get_lo_locale
    from plugin.framework.constants import EXTENSION_ID_LIBREPY
    from plugin.framework.logging import get_debug_log_path
    from plugin.framework.uno_context import product_display_name, resolve_package_extension_id
    from plugin.version import EXTENSION_VERSION

    ext_id = resolve_package_extension_id(ctx)
    product_label = product_display_name(ctx)

    lines = [
        "### Environment",
        f"- {product_label}: {EXTENSION_VERSION}",
    ]

    product = _get_lo_product_info(ctx)
    lines.append(f"- LibreOffice: {_format_lo_version(product)}")
    lines.append(f"- OS: {platform.platform()} ({platform.machine()})")

    locale = get_lo_locale(ctx)
    lines.append(f"- Locale: {locale}")

    lines.append(f"- Python: {sys.version.split()[0]} ({sys.platform})")

    if ext_id == EXTENSION_ID_LIBREPY:
        venv_path = get_config("scripting.python_venv_path") or "(not set)"
        lines.append(f"- Python venv path: {venv_path}")
    else:
        endpoint = _redact_endpoint(get_current_endpoint()) or "(not set)"
        # model_fetcher is WriterAgent-only; LibrePy AST guard requires try/except
        # (best_effort alone is invisible to test_librepy_import_graph).
        model = "(not set)"
        try:
            # Lazy: LibrePy bundle boundary (bug_report ships without model_fetcher).
            from plugin.framework.client.model_fetcher import get_text_model

            model = get_text_model() or "(not set)"
        except Exception:
            log.debug("bug_report: get_text_model unavailable", exc_info=True)
        lines.append(f"- Endpoint: {endpoint}")
        lines.append(f"- Chat model: {model}")

    header = "\n".join(lines)

    rest_lines = []
    log_path = get_debug_log_path()
    if not log_path:
        log_dir = best_effort(user_config_dir, "bug_report: user_config_dir")
        if log_dir:
            log_path = os.path.join(log_dir, "writeragent_debug.log")
    if log_path:
        rest_lines.extend(
            [
                "### Debug log",
                f"{product_label} debug log: `{log_path}`",
                "If you can, open that file and skim it for errors or stack traces from around the time of the bug; paste anything useful under Additional context below.",
                "",
            ]
        )

    rest_lines.extend(
        [
            "### Description",
            "(Please describe the bug)",
            "",
            "### Steps to reproduce",
            "1.",
            "",
            "### Additional context",
        ]
    )
    rest = "\n".join(rest_lines)
    return header, rest


def _issue_url(body: str, title: str) -> str:
    params: dict[str, str] = {"body": body}
    if title:
        params["title"] = title[:200]
    return f"{BUG_REPORT_ISSUES_URL}?{urlencode(params)}"


def _fit_section(base: str, section: str, title: str, *, keep_head: bool) -> str:
    """Append the largest part of *section* that keeps the encoded URL in budget."""
    def cut(n: int) -> str:
        return section[:n] + "\n\n" + _TRUNCATED if keep_head else _TRUNCATED + "\n\n" + section[-n:]

    sep = "\n\n" if base else ""
    lo, hi = 0, len(section)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_issue_url(base + sep + cut(mid), title)) <= _MAX_URL_CHARS:
            lo = mid
        else:
            hi = mid - 1
    if lo == 0:
        return base
    return base + sep + cut(lo)


def _compose_issue_body(header: str, rest: str, extra_body: str, *, title: str = "") -> str:
    """Keep the environment header, then the exception tail within the encoded URL budget.

    The header is reserved. The exception tail fills what remains. The rest of
    the template (description prompts) is included only when both fit.
    """
    body = ""
    sections = (
        (header, True),
        (extra_body, False),
        (rest, True),
    )
    for section, keep_head in sections:
        if not section:
            continue
        sep = "\n\n" if body else ""
        whole = f"{body}{sep}{section}"
        if len(_issue_url(whole, title)) <= _MAX_URL_CHARS:
            body = whole
            continue
        body = _fit_section(body, section, title, keep_head=keep_head)
        break
    return body


def build_github_issue_url(*, title: str = "", extra_body: str = "", ctx: Any | None = None) -> str:
    """Build a GitHub new-issue URL with title and pre-filled body."""
    from plugin.framework.config import api_key_needs_keystore_read, get_api_key_for_endpoint, get_current_endpoint

    header, rest = _issue_sections(ctx)
    title_clean = title.strip()

    endpoint = get_current_endpoint()
    # An uncached ref means this session never read the key, so it cannot be in
    # the text, and reading it here would open the unlock prompt from an error box.
    key_secrets = [] if api_key_needs_keystore_read(endpoint) else [get_api_key_for_endpoint(endpoint)]
    secrets = collect_secrets(secrets_from_target(endpoint), key_secrets)

    header = redact_secrets(header, secrets)
    rest = redact_secrets(rest, secrets)
    extra_body = redact_secrets(extra_body, secrets).strip()
    title_clean = redact_secrets(title_clean, secrets)

    body = _compose_issue_body(header, rest, extra_body, title=title_clean)
    return _issue_url(body, title_clean)


def open_url_in_browser(ctx: Any, url: str) -> bool:
    """Open *url* in the system browser (SystemShellExecute, then webbrowser)."""
    if not url:
        return False

    if ctx:
        def _open_shell() -> bool:
            smgr = ctx.getServiceManager()
            shell = smgr.createInstanceWithContext("com.sun.star.system.SystemShellExecute", ctx)
            shell.execute(url, "", SystemShellExecuteFlags.URIS_ONLY)
            return True

        if best_effort(_open_shell, f"bug_report: SystemShellExecute failed for {url}"):
            return True

    def _open_browser() -> bool:
        # Lazy: optional stdlib browser launcher only needed when user reports a bug.
        import webbrowser

        return bool(webbrowser.open(url))

    if best_effort(_open_browser, f"bug_report: webbrowser.open failed for {url}"):
        return True

    log.warning("bug_report: could not open URL in browser: %s", url)
    return False


def open_bug_report_in_browser(ctx: Any, *, title: str = "", extra_body: str = "") -> bool:
    """Open a pre-filled GitHub new-issue page."""
    url = build_github_issue_url(title=title, extra_body=extra_body, ctx=ctx)
    return open_url_in_browser(ctx, url)
