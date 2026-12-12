# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Text analytics facade. Imports without uno because the user venv loads it for ``writeragent.scripting.text_analytics``.

Writer reads and insert live in ``plugin/writer/text_analytics_egress.py``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from plugin.scripting._lazy_venv import install_lazy_exports
from plugin.scripting.helper_domain import escape_for_html_insert
from plugin.scripting.helper_registry import is_text_diagnostics, names

_TEXT_VENV_EXPORTS = frozenset({"analyze_text", "check_diagnostics", "run_text_analytics"})

install_lazy_exports(globals(), "text_analytics", _TEXT_VENV_EXPORTS)



def is_text_analytics_result(value: Any) -> bool:
    """True when *value* looks like a text analytics helper result."""
    if not isinstance(value, dict):
        return False
    # Error dicts take this insert path so the insert raises; the generic Writer path would insert the raw dict and report success.
    status = value.get("status")
    helper = value.get("helper")

    if status == "error":
        return str(value.get("code") or "") in ("TEXT_ANALYTICS_ERROR", "UNKNOWN_HELPER") or (
            isinstance(helper, str) and helper in names("text")
        )
    if is_text_diagnostics(helper):
        return status == "ok"
    if status != "ok":
        return False
    # Our results have a top-level "result" with known keys, or the helper dispatch shape.
    res = value.get("result")
    if isinstance(res, dict) and any(k in res for k in (
        "readability", "descriptive_stats", "entities", "key_phrases", "topics", "sentiment", "meta",
    )):
        return True
    # Also accept the narrow shapes returned by specific helpers
    return any(k in value for k in ("entities", "key_phrases", "readability", "topics", "sentiment"))


def _result_to_html_table(data: dict[str, Any]) -> str:
    """Shared: turn analysis result data into a compact bordered HTML table.

    Cell text is single-escaped through ``escape_for_html_insert`` so literal
    angle brackets such as ``<script>`` stay text after HTML import.
    """
    rows: list[str] = []

    def _row(label: object, value: object) -> None:
        rows.append(
            f"<tr><td>{escape_for_html_insert(label)}</td><td>{escape_for_html_insert(value)}</td></tr>"
        )

    rd = data.get("readability") or {}
    ds = data.get("descriptive_stats") or {}
    for k, v in {**rd, **ds}.items():
        if isinstance(v, (int, float, str)):
            val = f"{v:.3f}" if isinstance(v, float) else str(v)
            _row(k, val)

    ents = data.get("entities") or []
    if ents:
        counts = Counter(e.get("label", "?") for e in ents)
        for lab, cnt in counts.most_common()[:12]:
            _row(f"entity:{lab}", cnt)

    kps = data.get("key_phrases") or []
    if kps:
        top = ", ".join(kp.get("lemma") or kp.get("text") or "" for kp in kps[:8])
        _row("key_phrases", top)

    # Topics (fancier text analytics): show top terms per topic + section assignments if present.
    topics = data.get("topics") or []
    if topics:
        for t in topics[:6]:
            tid = t.get("id", "?")
            terms = ", ".join(t.get("terms", [])[:5])
            _row(f"topic {tid}", terms)
        assigns = data.get("assignments") or []
        if assigns:
            # Compact: show how many sections map to each topic
            counts = Counter(a.get("dominant_topic") for a in assigns)
            summary = "; ".join(f"t{tid}:{cnt}" for tid, cnt in sorted(counts.items()))
            _row("topic sections", summary)

    # Sentiment: overall + summary of per-section if available
    sent = data.get("sentiment") or {}
    if sent and isinstance(sent, dict) and "score" in sent:
        sc = sent["score"]
        lab = sent.get("label", "neutral")
        _row("sentiment", f"{lab} ({sc})")
    per_sec = data.get("per_section") or []
    if per_sec:
        # Count labels across sections
        labels = Counter(str(p.get("label")) for p in per_sec if isinstance(p, dict) and p.get("label") is not None)
        if labels:
            summary = "; ".join(f"{lab}:{cnt}" for lab, cnt in labels.most_common())
            _row("sections", summary)

    if not rows:
        return ""
    return '<table border="1" style="border-collapse:collapse"><tbody>' + "".join(rows) + "</tbody></table>"


def text_analytics_result_payload(result: Any) -> dict[str, Any]:
    """Extract inner payload dict if present, else outer dict if no result key."""
    if not isinstance(result, dict):
        return {}
    if "result" in result:
        res = result["result"]
        return res if isinstance(res, dict) else {}
    return result


def text_analytics_report_html(result: Any) -> str:
    """Return a compact HTML report table for *result*, or ``""`` when empty/non-ok.

    The text-analytics dialog enables Insert only on a non-empty return, and
    ``insert_text_analytics_result_into_doc`` writes this same table, so the
    two cannot disagree.
    """
    if not isinstance(result, dict) or result.get("status") != "ok":
        return ""
    return _result_to_html_table(text_analytics_result_payload(result))


def text_analytics_payload_error(data: Any) -> str | None:
    """Return a top-level error or note from a payload dict."""
    if not isinstance(data, dict):
        return None
    for key in ("error", "note"):
        val = data.get(key)
        if val:
            return str(val)
    return None
