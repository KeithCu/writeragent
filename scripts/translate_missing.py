#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and updates)

"""
Script to automatically translate missing strings using AI.
Adds a completeness report at start and processes strings in batches.
Leading/trailing whitespace is stripped before the API call and restored on the result.

``--execute`` uses default model ``gemini-3.8-flash`` when ``--model`` is omitted,
prints rejected batch/entry totals at the end, and exits nonzero if any batch is
rejected (zero accepted translations).
``--review`` requires ``--model`` (use another model than gap-fill for useful critiques)
and writes a JSON report (never modifies ``.po`` files): stdout lists every string including
``No Errors`` rows; the file's ``suggestions`` array lists only ``suggest`` / ``error`` rows.
``--apply-review LOCALE`` reads ``translation_review_<LOCALE>.json`` (or ``--review-json``)
and applies remaining ``suggest`` rows to ``locales/<LOCALE>/LC_MESSAGES/writeragent.po``;
by default skips rows whose ``current_msgstr`` no longer matches the PO (use
``--force-apply-review`` to apply anyway).
``--execute`` checks every selected catalog with ``msgfmt``, even when nothing needed translating,
and ``--apply-review`` checks the one it updated. If ``msgfmt`` is missing or fails, the ``.po``
edits stay saved and the script exits nonzero. The shipped ``.mo`` files come from
``scripts/compile_translations.py``.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import string
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Ensure polib is available
try:
    import polib
except ImportError:
    print("Error: `polib` is required. Run: pip install polib")
    sys.exit(1)

from plugin.framework.client.llm_client import LlmClient

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
log = logging.getLogger("translate_missing")

DEFAULT_TRANSLATE_MODEL = "gemini-3.8-flash"
DEFAULT_GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_REASONING_EFFORT = "medium"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_REQUEST_TIMEOUT = 120
# Fixed phrase for acceptable strings in dense review JSON (model must use this verbatim for "ok").
REVIEW_NO_ERRORS = "No Errors"

# Matches Python brace placeholders ({0}, {name}, {0:.1f}) and printf placeholders (%s, %(name)s, %d),
# while skipping escaped literals ({{, }}, %%) and bare percent signs such as "50% done".
_PLACEHOLDER_RE = re.compile(
    r"\{\{|\}\}|%%"
    r"|("
    r"\{(?:[0-9]+|[A-Za-z_][A-Za-z0-9_.\[\]]*)?(?:![rsa])?(?::[^{}]*)?\}"
    r"|%(?:\([A-Za-z_][A-Za-z0-9_]*\))?[#0\-+]?(?:\*|\d+)?(?:\.(?:\*|\d+))?[diouxXeEfFgGcrsa]"
    r")"
)


def _libreoffice_gettext_rules_text() -> str:
    """Shared gettext/UI rules for translate and review prompts (WriterAgent inside LibreOffice)."""
    return (
        "WriterAgent is a LibreOffice extension: these English msgids are translated for UI that appears "
        "in LibreOffice Writer, Calc, Draw, and Impress next to native menus and dialogs. Use standard "
        "LibreOffice terminology for the target locale when the string is clearly UI chrome (menus, "
        "options, common actions).\n\n"
        "Preserve placeholders, format tokens (e.g. {0}, %s, %(name)s), and single-character menu "
        "accelerators where present. Do not corrupt product names: Writer, Calc, Draw, and Impress are "
        "proper names (Calc is not the verb \"calculate\"; in many locales Writer must not become the word "
        "for \"printer\")."
    )


def _pot_nonheader_count(pot_file: polib.POFile) -> int:
    return sum(1 for e in pot_file if e.msgid != "")


def print_status_report(locales_dir: str = "locales", pot_path: str = "locales/writeragent.pot"):
    """Print an aligned table: vs POT (same basis as find_missing) when writeragent.pot exists, else msgfmt."""
    files = glob_po_files(locales_dir)
    rows = []
    headers: List[str]
    pot_file: Optional[polib.POFile] = None
    p = Path(pot_path)
    if p.exists():
        try:
            pot_file = polib.pofile(str(p))
        except Exception:
            pot_file = None

    if pot_file:
        total_pot = _pot_nonheader_count(pot_file)
        for lang, f_path in sorted(files):
            pending = len(find_missing_translations(f_path, pot_file))
            done = total_pot - pending
            pct = (done / total_pot) * 100 if total_pot > 0 else 0.0
            rows.append([lang, str(total_pot), str(pending), str(done), f"{pct:.1f}%"])
        headers = ["Language", "POT total", "Pending", "Done", "Completion %"]
    else:
        for lang, f_path in sorted(files):
            stats = get_stats(f_path)
            if stats:
                t, fz, u, tot = stats
                pct = (t / tot) * 100 if tot > 0 else 0.0
                rows.append([lang, str(t), str(fz), str(u), str(tot), f"{pct:.1f}%"])
        headers = ["Language", "Translated", "Fuzzy", "Untranslated", "Total", "Completion %"]

    if not rows:
        print("No localization files found.")
        return

    widths = [len(h) for h in headers]
    for r in rows:
        for i, val in enumerate(r):
            widths[i] = max(widths[i], len(val))

    print("\n=== Current Localization Status ===")

    header_line = " | ".join(f"{headers[i]:<{widths[i]}}" for i in range(len(headers)))
    print(f"| {header_line} |")

    sep_line = " | ".join("-" * widths[i] for i in range(len(headers)))
    print(f"| {sep_line} |")

    for r in rows:
        row_line = " | ".join(f"{r[i]:<{widths[i]}}" for i in range(len(headers)))
        print(f"| {row_line} |")

    print("===================================\n")




def glob_po_files(locales_dir: str) -> List[Tuple[str, str]]:
    po_files = []
    locales_path = Path(locales_dir)
    if not locales_path.exists():
        return []
    for lang_dir in locales_path.iterdir():
        if lang_dir.is_dir():
            po_file = lang_dir / "LC_MESSAGES" / "writeragent.po"
            if po_file.exists():
                po_files.append((lang_dir.name, str(po_file)))
    return po_files


def get_stats(path: str) -> Optional[Tuple[int, int, int, int]]:
    """Get msgfmt statistics for a PO file."""
    try:
        result = subprocess.run(['msgfmt', '--statistics', path], stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        output = result.stderr.strip()

        translated = fuzzy = untranslated = 0
        match_t = re.search(r'(\d+)\s+translated', output)
        match_f = re.search(r'(\d+)\s+fuzzy', output)
        match_u = re.search(r'(\d+)\s+untranslated', output)

        if match_t: translated = int(match_t.group(1))
        if match_f: fuzzy = int(match_f.group(1))
        if match_u: untranslated = int(match_u.group(1))

        total = translated + fuzzy + untranslated
        return translated, fuzzy, untranslated, total
    except Exception:
        return None


def load_pot_file(pot_path: str = "locales/writeragent.pot") -> polib.POFile:
    pot_file = Path(pot_path)
    if not pot_file.exists():
        raise FileNotFoundError(f"POT file not found: {pot_path}")
    return polib.pofile(str(pot_file))


def find_missing_translations(po_file: str, pot_file: polib.POFile) -> List[Dict[str, str]]:
    po = polib.pofile(po_file)
    # One scan of the PO: msgid -> entries (duplicates are rare but must match old any() semantics).
    po_by_msgid: Dict[str, List[polib.POEntry]] = defaultdict(list)
    for po_entry in po:
        if po_entry.msgid == "":
            continue
        po_by_msgid[po_entry.msgid].append(po_entry)

    missing = []
    for entry in pot_file:
        if entry.msgid == "":
            continue
        matches = po_by_msgid.get(entry.msgid)
        if matches is None:
            is_missing = True
        else:
            # Re-translate fuzzy rows; treat empty msgstr as untranslated.
            is_missing = any("fuzzy" in e.flags for e in matches) or not any(
                e.msgstr for e in matches
            )
        if is_missing:
            missing.append({
                "msgid": entry.msgid,
                "context": entry.comment if entry.comment else "",
            })
    return missing


def peel_edge_whitespace(s: str) -> Tuple[str, str, str]:
    """Split s into (leading_ws, core, trailing_ws). Core has no leading/trailing str.strip() whitespace."""
    m0 = re.match(r"^(\s*)", s, re.UNICODE)
    leading = m0.group(1) if m0 else ""
    rest = s[len(leading) :]
    m1 = re.search(r"(\s*)$", rest)
    trailing = m1.group(1) if m1 else ""
    core = rest[: len(rest) - len(trailing)] if trailing else rest
    return leading, core, trailing


def _strip_json_fenced_content(content: str) -> str:
    """Strip optional ``` / ```json markdown fences from a model message body."""
    c = content.strip()
    if c.startswith("```json"):
        c = c[7:].strip()
    elif c.startswith("```"):
        c = c[3:].strip()
    if c.endswith("```"):
        c = c[:-3].strip()
    return c


def _parse_json_array(content: str, expected_len: Optional[int] = None) -> Optional[List[Any]]:
    """Parse a model JSON array without repair; allows literal newlines inside strings."""
    stripped = _strip_json_fenced_content(content)
    if not stripped:
        return None
    # strict=False: multiline UI strings (e.g. Calc Python errors) arrive with literal newlines,
    # which strict RFC JSON rejects as "invalid control character".
    # No repair: safe_json_loads's LaTeX-escape, literal_eval, and json_repair fallbacks can
    # silently alter or fabricate translated text; a rejected batch is simply retried next run.
    try:
        data = json.loads(stripped, strict=False)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    if expected_len is not None and len(data) != expected_len:
        return None
    return data


def _extract_placeholders(text: str) -> Counter[str]:
    """Return a multiset of Python brace and printf placeholder tokens in ``text``."""
    return Counter(m.group(1) for m in _PLACEHOLDER_RE.finditer(text) if m.group(1))


def _braces_parse(text: str) -> bool:
    """True when ``str.format`` accepts the brace syntax of ``text``."""
    try:
        list(string.Formatter().parse(text))
    except ValueError:
        return False
    return True


def placeholder_mismatch(msgid: str, msgstr: str) -> bool:
    """True when ``msgstr`` changes the placeholders of ``msgid`` (their order is not checked) or breaks its braces."""
    wanted = _extract_placeholders(msgid)
    if wanted != _extract_placeholders(msgstr):
        return True
    has_fields = any(token.startswith("{") for token in wanted)
    return has_fields and _braces_parse(msgid) and not _braces_parse(msgstr)


def _resolve_api_key(api_key: Optional[str]) -> Optional[str]:
    """Return ``api_key`` if set, else ``GEMINI_API_KEY`` from the environment."""
    key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key:
        log.error("No API key available. Provide --api-key or set GEMINI_API_KEY.")
        return None
    return key


def _build_llm_client(model: str, endpoint: str, api_key: str) -> LlmClient:
    """Create a fresh LlmClient for a single batch call (never shared across threads)."""
    config = {
        "endpoint": endpoint,
        "api_key": api_key,
        "model": model,
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
        "request_timeout": DEFAULT_REQUEST_TIMEOUT,
    }
    return LlmClient(config, None, register_with_send=False)


def _request_llm_content(
    prompt: str,
    *,
    locale: str,
    kind: str,
    model: str,
    endpoint: str,
    api_key: str,
) -> Optional[str]:
    """Send one sync batch request via LlmClient; accept only non-empty content with finish_reason=='stop'."""
    client = _build_llm_client(model, endpoint, api_key)
    try:
        result = client.request_with_tools(
            [{"role": "user", "content": prompt}],
            max_tokens=DEFAULT_MAX_TOKENS,
            tools=None,
            stream=False,
            model=model,
            prepend_dev_build_system_prefix=False,
        )
    except Exception as e:
        err_text = str(e).replace(api_key, "[REDACTED]")
        log.error("%s batch failed (%s, model=%s): %s", kind, locale, model, err_text)
        return None
    finally:
        client.close_connection()

    finish_reason = result.get("finish_reason")
    if finish_reason != "stop":
        log.error("%s batch rejected (%s): finish_reason=%r (expected 'stop')", kind, locale, finish_reason)
        return None

    content = result.get("content")
    if not isinstance(content, str) or not content.strip():
        log.error("%s batch rejected (%s): empty or non-string content", kind, locale)
        return None

    return content


def _sanitize_msgstr(s: str) -> str:
    """Remove C0 control chars except tab/newline from model output before writing PO."""
    return "".join(c for c in s if c in "\n\t" or ord(c) >= 32 or ord(c) == 127)


def _parse_string_array(content: str, expected_len: int, locale: str) -> Optional[List[str]]:
    """Parse model output into a JSON list of ``expected_len`` strings, rejecting any non-string element."""
    data = _parse_json_array(content, expected_len=expected_len)
    if data is None:
        log.error("Translate batch rejected (%s): expected JSON array of %d strings", locale, expected_len)
        return None
    for idx, item in enumerate(data):
        if not isinstance(item, str):
            log.error(
                "Translate batch rejected (%s): element %d has non-string type %s",
                locale,
                idx,
                type(item).__name__,
            )
            return None
    return data


def _build_translate_batch_prompt(texts: List[str], target_lang: str) -> str:
    """Build gap-fill prompt with msgids as a JSON array (safe for newlines and embedded quotes)."""
    rules = _libreoffice_gettext_rules_text()
    payload = json.dumps(texts, ensure_ascii=False, indent=2)
    return (
        f"{rules}\n\n"
        f"You translate the following English gettext source strings into the language "
        f"'{target_lang}' for the WriterAgent extension catalogs (same rules as automated review uses).\n\n"
        "Return ONLY a strictly formatted JSON array containing the translated strings in the same "
        "order as the input array. Do not add commentary or markdown fences.\n\n"
        f"Texts to translate (JSON array, same order):\n{payload}\n"
    )


def call_translate_batch(
    texts: List[str],
    target_lang: str,
    model: str = DEFAULT_TRANSLATE_MODEL,
    endpoint: str = DEFAULT_GEMINI_ENDPOINT,
    api_key: Optional[str] = None,
) -> List[Optional[str]]:
    """Call AI with a list of strings and return validated translations (None for rejected entries)."""
    if not texts:
        return []

    resolved_key = _resolve_api_key(api_key)
    if not resolved_key:
        return [None] * len(texts)

    prompt = _build_translate_batch_prompt(texts, target_lang)
    content = _request_llm_content(
        prompt,
        locale=target_lang,
        kind="Translate",
        model=model,
        endpoint=endpoint,
        api_key=resolved_key,
    )
    if content is None:
        return [None] * len(texts)

    translations = _parse_string_array(content, len(texts), target_lang)
    if translations is None:
        return [None] * len(texts)

    validated: List[Optional[str]] = []
    for source, raw_translated in zip(texts, translations):
        translated = _sanitize_msgstr(raw_translated)
        if source.strip() and not translated.strip():
            log.error("Translate entry rejected (%s): empty translation for %r", target_lang, source)
            validated.append(None)
            continue
        if placeholder_mismatch(source, translated):
            log.error(
                "Translate entry rejected (%s): placeholder mismatch for %r (expected %s, got %s in %r)",
                target_lang,
                source,
                dict(_extract_placeholders(source)),
                dict(_extract_placeholders(translated)),
                translated,
            )
            validated.append(None)
            continue
        validated.append(translated)
    return validated


def entry_is_translated(entry: polib.POEntry) -> bool:
    if entry.msgid == "":
        return False
    if entry.msgid_plural:
        forms = entry.msgstr_plural or {}
        return any((v or "").strip() for v in forms.values())
    return bool((entry.msgstr or "").strip())


def collect_translated_entries(po_path: str) -> List[Dict[str, Any]]:
    """All catalog rows with non-empty translation(s), including fuzzy."""
    po = polib.pofile(po_path)
    out: List[Dict[str, Any]] = []
    for entry in po:
        if not entry_is_translated(entry):
            continue
        row: Dict[str, Any] = {
            "msgid": entry.msgid,
            "fuzzy": "fuzzy" in entry.flags,
        }
        if entry.msgid_plural:
            row["msgid_plural"] = entry.msgid_plural
            row["msgstr"] = entry.msgstr
            row["msgstr_plural"] = dict(entry.msgstr_plural) if entry.msgstr_plural else {}
        else:
            row["msgid_plural"] = None
            row["msgstr"] = entry.msgstr
            row["msgstr_plural"] = None
        out.append(row)
    return out


def parse_review_dense_response(content: str, batch_len: int) -> List[Optional[Dict[str, Any]]]:
    """Parse model JSON: ``batch_len`` objects in order, or reorder by ``index`` when lengths match."""
    none_row: List[Optional[Dict[str, Any]]] = [None] * batch_len
    data = _parse_json_array(content, expected_len=batch_len)
    if data is None:
        log.error("Review batch rejected: expected JSON array of %d objects", batch_len)
        return none_row

    if not all(isinstance(item, dict) for item in data):
        log.error("Review batch rejected: non-object element in JSON array")
        return none_row

    indexed: Dict[int, Dict[str, Any]] = {}
    for item in data:
        raw = item.get("index")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            idx0 = int(raw) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= idx0 < batch_len:
            indexed[idx0] = item

    if len(indexed) == batch_len:
        return [indexed[i] for i in range(batch_len)]

    return data


def _review_error_row(base: Dict[str, Any], reason: str) -> Dict[str, Any]:
    return {
        **base,
        "action": "error",
        "suggested_msgstr": None,
        "suggested_msgstr_plural": None,
        "reasoning_en": reason,
    }


def _validate_review_suggestion(
    orig: Dict[str, Any], mr: Dict[str, Any]
) -> Union[Tuple[Optional[str], Optional[Dict[Any, str]]], str]:
    """Validate a review ``suggest`` row; return ``(msgstr, msgstr_plural)`` or an error reason."""
    sug = mr.get("suggested_msgstr")
    if sug is not None and not isinstance(sug, str):
        return "Non-string suggested_msgstr in review response."
    sanitized_sug = _sanitize_msgstr(sug) if isinstance(sug, str) else None
    clean_sug = sanitized_sug if sanitized_sug and sanitized_sug.strip() else None

    sug_pl = mr.get("suggested_msgstr_plural")
    clean_pl: Optional[Dict[Any, str]] = None
    if sug_pl is not None:
        if not isinstance(sug_pl, dict) or not all(isinstance(v, str) for v in sug_pl.values()):
            return "Invalid suggested_msgstr_plural in review response."
        sanitized_pl = {k: _sanitize_msgstr(v) for k, v in sug_pl.items()}
        if any(v.strip() for v in sanitized_pl.values()):
            clean_pl = sanitized_pl

    if clean_sug is None and clean_pl is None:
        return "Suggest action missing non-empty suggestion."

    if clean_sug and not orig.get("msgid_plural"):
        if placeholder_mismatch(orig["msgid"], clean_sug):
            return "Suggested translation has mismatched placeholders."

    return clean_sug, clean_pl


def merge_review_dense(
    batch: List[Dict[str, Any]],
    model_rows: List[Optional[Dict[str, Any]]],
    locale: str,
) -> List[Dict[str, Any]]:
    """One report row per catalog string; ``action`` ``ok`` uses literal ``REVIEW_NO_ERRORS`` reasoning."""
    merged: List[Dict[str, Any]] = []
    for i, orig in enumerate(batch):
        mr = model_rows[i] if i < len(model_rows) else None
        base: Dict[str, Any] = {
            "locale": locale,
            "msgid": orig["msgid"],
            "fuzzy": orig["fuzzy"],
            "current_msgstr": orig["msgstr"],
            "msgid_plural": orig.get("msgid_plural"),
            "current_msgstr_plural": orig.get("msgstr_plural"),
        }
        if mr is None:
            merged.append(_review_error_row(base, "Model or parse error for this entry."))
            continue

        raw_act = mr.get("action")
        if not isinstance(raw_act, str):
            merged.append(_review_error_row(base, "Invalid or missing action in review response."))
            continue
        act = raw_act.strip().lower()
        if act in ("ok", "keep", "no_error"):
            merged.append(
                {
                    **base,
                    "action": "ok",
                    "suggested_msgstr": None,
                    "suggested_msgstr_plural": None,
                    "reasoning_en": REVIEW_NO_ERRORS,
                }
            )
            continue
        if act != "suggest":
            merged.append(_review_error_row(base, f"Unexpected review action: {raw_act!r}."))
            continue

        validated = _validate_review_suggestion(orig, mr)
        if isinstance(validated, str):
            merged.append(_review_error_row(base, validated))
            continue

        clean_sug, clean_pl = validated
        raw_reason = mr.get("reasoning_en")
        reason = raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip() else "Suggested alternative (no reason given)."
        merged.append(
            {
                **base,
                "action": "suggest",
                "suggested_msgstr": clean_sug,
                "suggested_msgstr_plural": clean_pl,
                "reasoning_en": reason,
            }
        )
    return merged


def call_review_batch(
    batch: List[Dict[str, Any]],
    locale_code: str,
    model: str,
    endpoint: str = DEFAULT_GEMINI_ENDPOINT,
    api_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Dense review: ``len(batch)`` model objects in, same count of report rows out."""
    n = len(batch)
    if n == 0:
        return []

    resolved_key = _resolve_api_key(api_key)
    if not resolved_key:
        return merge_review_dense(batch, [None] * n, locale_code)

    items: List[Dict[str, Any]] = []
    for i, ent in enumerate(batch):
        item: Dict[str, Any] = {
            "index": i + 1,
            "msgid": ent["msgid"],
            "current_msgstr": ent["msgstr"],
            "fuzzy": ent["fuzzy"],
        }
        if ent.get("msgid_plural"):
            item["msgid_plural"] = ent["msgid_plural"]
            item["current_msgstr_plural"] = ent.get("msgstr_plural") or {}
        items.append(item)

    schema = (
        f"Return ONLY a JSON array of exactly {n} objects, in the same order as the input (indices 1..{n}). "
        'Each object must have: "index" (1-based int), "action" ("ok" or "suggest"), '
        f'"reasoning_en" (string). '
        f'If the translation is acceptable, use "action": "ok" and set "reasoning_en" to exactly '
        f'"{REVIEW_NO_ERRORS}" with no extra words. '
        'If you flag a clear mistake (wrong meaning, product name, placeholder, or seriously bad phrasing), '
        'use "action": "suggest", set "suggested_msgstr" and/or "suggested_msgstr_plural" as needed, '
        'and brief English in "reasoning_en" (why the current string is wrong). '
        "Preserve placeholders, format tokens, and single-& menu accelerators. "
        "Do not wrap in markdown."
    )

    rules = _libreoffice_gettext_rules_text()
    prompt = (
        f"You review LibreOffice UI gettext translations for locale '{locale_code}'.\n"
        f"{rules}\n\n"
        f"{schema}\n\n"
        "Strings to review (JSON):\n"
        f"{json.dumps(items, ensure_ascii=False)}"
    )

    content = _request_llm_content(
        prompt,
        locale=locale_code,
        kind="Review",
        model=model,
        endpoint=endpoint,
        api_key=resolved_key,
    )
    if content is None:
        return merge_review_dense(batch, [None] * n, locale_code)

    parsed = parse_review_dense_response(content, n)
    return merge_review_dense(batch, parsed, locale_code)


def review_batch_worker(
    locale: str, batch: List[Dict[str, Any]], model: str, api_key: Optional[str] = None
) -> List[Dict[str, Any]]:
    return call_review_batch(batch, locale, model, api_key=api_key)


def default_review_output_path(locale_codes: List[str]) -> str:
    tag = "_".join(sorted(locale_codes))
    return f"translation_review_{tag}.json"


def _elide_for_terminal(s: str, max_len: int = 100) -> str:
    t = s.replace("\r", "").replace("\n", " ")
    t = " ".join(t.split())
    if len(t) <= max_len:
        return t
    return t[: max_len - 1] + "…"


def print_review_rows_live(rows: List[Dict[str, Any]]) -> None:
    """Echo one line per string in a dense review batch (``ok`` rows show only ``No Errors``)."""
    if not rows:
        print(REVIEW_NO_ERRORS, flush=True)
        return
    for r in rows:
        loc = str(r.get("locale", "?"))
        msgid_e = _elide_for_terminal(str(r.get("msgid", "")))
        cur_e = _elide_for_terminal(str(r.get("current_msgstr", "")), 72)
        reason_e = _elide_for_terminal(str(r.get("reasoning_en", "")), 100)
        fz = " fuzzy" if r.get("fuzzy") else ""
        act = str(r.get("action", "")).lower()
        if act == "ok":
            print(f"[{loc}{fz}] {msgid_e} | {REVIEW_NO_ERRORS}", flush=True)
            continue
        sug = r.get("suggested_msgstr")
        sug_s = str(sug).strip() if sug is not None else ""
        spl = r.get("suggested_msgstr_plural")
        if sug_s:
            sug_e = _elide_for_terminal(sug_s, 72)
            print(
                f"[{loc}{fz}] {msgid_e} | {cur_e} -> {sug_e} | {reason_e}",
                flush=True,
            )
        elif spl:
            spl_e = _elide_for_terminal(json.dumps(spl, ensure_ascii=False), 72)
            print(
                f"[{loc}{fz}] {msgid_e} | {cur_e} -> {spl_e} | {reason_e}",
                flush=True,
            )
        else:
            print(
                f"[{loc}{fz}] {msgid_e} | {cur_e} | {reason_e}",
                flush=True,
            )


def review_rows_for_json_report(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Strip ``ok`` / no-issue rows; JSON file keeps only ``suggest`` and ``error``."""
    out: List[Dict[str, Any]] = []
    for r in rows:
        act = str(r.get("action", "")).lower()
        if act in ("suggest", "error"):
            out.append(r)
    return out


def load_review_report(path: Path) -> Dict[str, Any]:
    """Load a ``--review`` JSON report; must contain a ``suggestions`` list."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Review JSON must be a JSON object: {path}")
    if "suggestions" not in data or not isinstance(data["suggestions"], list):
        raise ValueError(f"Review JSON must contain key 'suggestions' with a list: {path}")
    return data


def _preserve_msgid_edges(msgid: str, new_val: str) -> str:
    """Give *new_val* exactly the edge whitespace of *msgid*; ``msgfmt`` rejects a newline on only one side."""
    leading, _core, trailing = peel_edge_whitespace(msgid)
    return leading + new_val.strip() + trailing


def _normalize_plural_dict(d: Any) -> Dict[str, str]:
    if not isinstance(d, dict):
        return {}
    return {str(k): str(v) for k, v in d.items()}


def _row_msgid_plural_key(row: Dict[str, Any]) -> Optional[str]:
    mp = row.get("msgid_plural")
    if mp is None or mp == "":
        return None
    return str(mp)


def _find_matching_po_entries(
    po: polib.POFile, msgid: str, msgid_plural_key: Optional[str]
) -> List[polib.POEntry]:
    matches: List[polib.POEntry] = []
    for entry in po:
        if entry.msgid == "":
            continue
        if entry.msgid != msgid:
            continue
        ep = entry.msgid_plural or None
        if msgid_plural_key is None:
            if ep is None:
                matches.append(entry)
        elif ep == msgid_plural_key:
            matches.append(entry)
    return matches


def apply_review_rows_to_po(
    po_path: str,
    rows: List[Dict[str, Any]],
    *,
    strict_current: bool = True,
) -> Tuple[int, int, List[str]]:
    """Apply review ``suggest`` rows to one PO file.

    Returns ``(applied_count, skipped_count, warning_messages)``.
    """
    po = polib.pofile(po_path)
    applied = 0
    skipped = 0
    warnings: List[str] = []
    changed = False

    for row in rows:
        act = str(row.get("action", "")).lower()
        if act != "suggest":
            skipped += 1
            continue

        sug = row.get("suggested_msgstr")
        sug_pl = row.get("suggested_msgstr_plural")
        has_sug = sug is not None and str(sug).strip() != ""
        has_pl = isinstance(sug_pl, dict) and any(str(v).strip() for v in sug_pl.values())
        if not has_sug and not has_pl:
            skipped += 1
            continue

        msgid = str(row.get("msgid", ""))
        pk = _row_msgid_plural_key(row)
        matches = _find_matching_po_entries(po, msgid, pk)
        if len(matches) == 0:
            w = f"No PO entry for msgid={msgid!r} msgid_plural={pk!r}"
            log.warning(w)
            warnings.append(w)
            skipped += 1
            continue
        if len(matches) > 1:
            w = f"Multiple PO entries for msgid={msgid!r} msgid_plural={pk!r}; skipping"
            log.error(w)
            warnings.append(w)
            skipped += 1
            continue

        entry = matches[0]

        if strict_current:
            if entry.msgid_plural:
                cur_po_pl = _normalize_plural_dict(entry.msgstr_plural or {})
                cur_js_pl = _normalize_plural_dict(row.get("current_msgstr_plural") or {})
                if cur_po_pl != cur_js_pl:
                    w = (
                        f"Stale plural current_msgstr_plural for msgid={msgid!r}; "
                        "PO changed since review (skip; use --force-apply-review)"
                    )
                    log.warning(w)
                    warnings.append(w)
                    skipped += 1
                    continue
                # Do not compare ``current_msgstr`` to ``entry.msgstr`` here: polib often
                # round-trips plural entries with an empty ``msgstr`` while forms live in
                # ``msgstr_plural`` only.
            else:
                cur_po = entry.msgstr or ""
                cur_js = row.get("current_msgstr")
                if cur_js is not None and str(cur_js) != cur_po:
                    w = (
                        f"Stale current_msgstr for msgid={msgid!r}; "
                        "PO changed since review (skip; use --force-apply-review)"
                    )
                    log.warning(w)
                    warnings.append(w)
                    skipped += 1
                    continue

        if entry.msgid_plural:
            if has_pl:
                assert isinstance(sug_pl, dict)
                entry.msgstr_plural = {
                    int(k): _preserve_msgid_edges(entry.msgid, str(v)) for k, v in sug_pl.items()
                }
            if has_sug:
                entry.msgstr = _preserve_msgid_edges(entry.msgid, str(sug))
        else:
            if has_sug:
                entry.msgstr = _preserve_msgid_edges(entry.msgid, str(sug))

        if "fuzzy" in entry.flags:
            entry.flags.remove("fuzzy")
        applied += 1
        changed = True

    if changed:
        po.save(po_path)
        log.info("Saved %s", po_path)

    return applied, skipped, warnings


def update_po_file(po_file: str, translations_dict: Dict[str, str]) -> bool:
    po = polib.pofile(po_file)
    updated = False

    # Track which msgids were updated
    for entry in po:
        is_fuzzy = 'fuzzy' in entry.flags
        if entry.msgid in translations_dict and (not entry.msgstr or entry.msgstr == "" or is_fuzzy):
            entry.msgstr = _preserve_msgid_edges(entry.msgid, translations_dict[entry.msgid])

            # Remove fuzzy flag if it exists since we supply a real translation
            if is_fuzzy:
                entry.flags.remove('fuzzy')
            updated = True



    # Add completely new entries from the template if not present in .po
    po_msgids = {entry.msgid for entry in po}
    for msgid, msgstr in translations_dict.items():
        if msgid not in po_msgids:
            entry = polib.POEntry(msgid=msgid, msgstr=_preserve_msgid_edges(msgid, msgstr))
            po.append(entry)
            updated = True


    if updated:
        po.save(po_file)
        log.info(f"Saved {po_file}")
    return updated


def _check_po(po_path: str) -> bool:
    """Check that *po_path* passes ``msgfmt -c``, discarding the output; log and return False if ``msgfmt`` is missing or fails."""
    try:
        proc = subprocess.run(["msgfmt", "-c", "-o", os.devnull, po_path])
    except OSError as e:
        log.error("msgfmt failed for %s: %s", po_path, e)
        return False
    if proc.returncode != 0:
        log.error("msgfmt failed for %s (exit %s)", po_path, proc.returncode)
        return False
    return True


def _check_po_files(po_files: List[Tuple[str, str]]) -> bool:
    """Check every ``(lang, path)`` catalog, so each broken one is logged; return False if any fails."""
    results = [_check_po(f_path) for _lang, f_path in po_files]
    return all(results)


def translate_batch_worker(texts: List[str], lang: str, model: str, api_key: Optional[str] = None) -> Dict[str, str]:
    """Worker for thread pool to translate a batch and return a map (original msgid -> msgstr)."""
    try:
        edges = [peel_edge_whitespace(t) for t in texts]
        cores = [c for _, c, _ in edges]
        results = call_translate_batch(cores, lang, model=model, api_key=api_key)
        batch_map: Dict[str, str] = {}
        for original, (leading, _core, trailing), result in zip(texts, edges, results):
            if not isinstance(result, str):
                continue
            batch_map[original] = leading + result + trailing
        return batch_map
    except Exception as e:
        log.error("Batch worker error (%s): %s", lang, e)
        return {}


def main():
    parser = argparse.ArgumentParser(description="Auto-translate missing strings with AI")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="Perform actual updates")
    mode.add_argument(
        "--preview",
        action="store_true",
        help="Print localization status table only (does not modify .po files)",
    )
    mode.add_argument(
        "--review",
        action="store_true",
        help="Review existing translations with a model; write JSON report only (no .po changes)",
    )
    mode.add_argument(
        "--apply-review",
        metavar="LOCALE",
        type=str,
        default=None,
        help=(
            "Apply remaining suggest rows from translation_review_<LOCALE>.json "
            "to locales/<LOCALE>/LC_MESSAGES/writeragent.po (override JSON path with --review-json)"
        ),
    )
    parser.add_argument("--batch-size", type=int, default=10, help="Batch size (default: 10)")
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=5,
        help="Max concurrent API translation requests across all languages and batches (default: 5)",
    )
    parser.add_argument("--delay", type=float, default=0.05, help="Delay in seconds between thread starts (default: 0.05)")
    parser.add_argument("--lang", type=str, default=None, help="Filter for single language (e.g. 'fr')")

    parser.add_argument(
        "--model",
        type=str,
        default=None,
        metavar="NAME",
        help=(
            "Chat model id. Required with --review. For --execute only, defaults to "
            + DEFAULT_TRANSLATE_MODEL
            + " when omitted."
        ),
    )
    parser.add_argument("--api-key", type=str, default=None, help="API key (overrides GEMINI_API_KEY)")
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="With --review: JSON report path (default: translation_review_<locales>.json)",
    )
    parser.add_argument(
        "--review-json",
        type=str,
        default=None,
        metavar="PATH",
        help="With --apply-review: read this JSON file instead of translation_review_<LOCALE>.json",
    )
    parser.add_argument(
        "--force-apply-review",
        action="store_true",
        help="With --apply-review: apply even when current_msgstr / current_msgstr_plural differs from the PO",
    )
    parser.add_argument(
        "--skip-initial-status",
        action="store_true",
        help="Do not print the localization table at start (e.g. second phase of make auto-translate after status preview)",
    )
    args = parser.parse_args()

    if args.review:
        if not args.model or not str(args.model).strip():
            parser.error(
                "--review requires --model NAME (required so you pick a reviewer model; "
                "gap-fill default applies only to --execute)."
            )
    elif args.execute and not args.model:
        args.model = DEFAULT_TRANSLATE_MODEL

    if args.apply_review is not None:
        locale = str(args.apply_review).strip()
        if not locale:
            parser.error("--apply-review requires a non-empty LOCALE (e.g. de, zh_CN).")
        json_path = Path(args.review_json) if args.review_json else Path(default_review_output_path([locale]))
        if not args.skip_initial_status:
            print_status_report()
        if not json_path.is_file():
            log.error("Review JSON not found: %s", json_path.resolve())
            raise SystemExit(1)
        po_path = Path("locales") / locale / "LC_MESSAGES" / "writeragent.po"
        if not po_path.is_file():
            log.error("PO file not found: %s", po_path.resolve())
            raise SystemExit(1)
        try:
            report = load_review_report(json_path)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            log.error("Invalid review JSON %s: %s", json_path, e)
            raise SystemExit(1)
        rows = [
            r
            for r in report["suggestions"]
            if isinstance(r, dict) and str(r.get("locale", "")) == locale
        ]
        if not rows:
            log.info("No suggestions for locale %s in %s — nothing to apply.", locale, json_path)
            return
        strict = not args.force_apply_review
        applied, skipped, warns = apply_review_rows_to_po(str(po_path), rows, strict_current=strict)
        print(
            f"apply-review: locale={locale} applied={applied} skipped={skipped} warnings={len(warns)}",
            flush=True,
        )
        for w in warns:
            print(w, flush=True)
        if applied and not _check_po(str(po_path)):
            raise SystemExit(1)
        return

    if args.review:
        if not args.skip_initial_status:
            print_status_report()

        po_files = glob_po_files("locales")
        review_work_items: List[Tuple[str, str, List[Dict[str, Any]]]] = []
        for lang, f_path in sorted(po_files):
            if args.lang and args.lang != lang:
                continue
            entries = collect_translated_entries(f_path)
            if not entries:
                log.info("%s: no translated strings to review, skipping.", lang)
                continue
            review_work_items.append((lang, f_path, entries))

        if not review_work_items:
            log.error("No locales with translated strings to review (check --lang).")
            raise SystemExit(1)

        resolved_key = _resolve_api_key(args.api_key)
        if not resolved_key:
            raise SystemExit(1)

        locale_codes = [lang for lang, _, _ in review_work_items]
        out_path = args.output or default_review_output_path(locale_codes)

        review_tasks: List[Tuple[str, List[Dict[str, Any]]]] = []
        for lang, _f_path, entries in review_work_items:
            for i in range(0, len(entries), args.batch_size):
                review_tasks.append((lang, entries[i : i + args.batch_size]))

        suggestions: List[Dict[str, Any]] = []
        total_tasks = len(review_tasks)
        completed = 0
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {}
            for lang, batch in review_tasks:
                fut = pool.submit(review_batch_worker, lang, batch, args.model, resolved_key)
                futures[fut] = lang
                if args.delay > 0:
                    time.sleep(args.delay)
            for fut in as_completed(futures):
                lang = futures[fut]
                try:
                    part = fut.result()
                    suggestions.extend(part)
                    completed += 1
                    log.info("Review batch (%s/%s) complete (%s).", completed, total_tasks, lang)
                    print_review_rows_live(part)
                except Exception as e:
                    log.error("Review batch failed (%s): %s", lang, e)

        issues_only = review_rows_for_json_report(suggestions)
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": args.model,
            "endpoint": DEFAULT_GEMINI_ENDPOINT,
            "mode": "review",
            "locales": locale_codes,
            "reviewed_string_count": len(suggestions),
            "suggestions": issues_only,
        }
        Path(out_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info(
            "Wrote review report to %s (%s issue rows, %s strings reviewed on screen)",
            out_path,
            len(issues_only),
            len(suggestions),
        )
        return

    if not args.skip_initial_status:
        print_status_report()

    if args.preview:
        return

    if not args.execute:
        print(
            "Dry run active. Run with `--execute` to perform updates, "
            "`--preview` to show localization status only, "
            "or `--review --model ...` to write a translation review JSON report, "
            "or `--apply-review LOCALE` to apply a curated review JSON to a PO file."
        )
        return

    pot_file = load_pot_file()
    po_files = [(lang, f_path) for lang, f_path in glob_po_files("locales") if not args.lang or args.lang == lang]

    work_items: List[Tuple[str, str, List[Dict[str, str]]]] = []
    for lang, f_path in po_files:
        log.info(f"Checking {lang}...")
        missing = find_missing_translations(f_path, pot_file)
        if not missing:
            log.info(f"{lang} is up to date.")
            continue

        log.info(f"Queued {len(missing)} strings for {lang} (batch size {args.batch_size})...")
        work_items.append((lang, f_path, missing))

    if not work_items:
        if not _check_po_files(po_files):
            raise SystemExit(1)
        if not args.skip_initial_status:
            print("\n=== All locales up to date. ===\n")
        return

    resolved_key = _resolve_api_key(args.api_key)
    if not resolved_key:
        raise SystemExit(1)

    batch_size = args.batch_size
    tasks: List[Tuple[str, str, List[str]]] = []
    for lang, f_path, missing in work_items:
        for i in range(0, len(missing), batch_size):
            batch = missing[i : i + batch_size]
            texts = [item["msgid"] for item in batch]
            tasks.append((f_path, lang, texts))

    aggregated: Dict[str, Dict[str, str]] = defaultdict(dict)
    total_tasks = len(tasks)
    completed_batches = 0
    rejected_batches = 0
    rejected_entries = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {}
        for f_path, lang, texts in tasks:
            fut = pool.submit(translate_batch_worker, texts, lang, args.model, resolved_key)
            futures[fut] = (f_path, lang, texts)
            if args.delay > 0:
                time.sleep(args.delay)

        for fut in as_completed(futures):
            f_path, lang, texts = futures[fut]
            try:
                batch_res = fut.result()
                aggregated[f_path].update(batch_res)
                completed_batches += 1
                rejected_entries += sum(1 for orig in texts if orig not in batch_res)
                if not batch_res:
                    rejected_batches += 1
                log.info(f"Batch ({completed_batches}/{total_tasks}) complete ({lang}).")
                for orig, res in batch_res.items():
                    print(f"{orig} - {res}", flush=True)
            except Exception as e:
                rejected_batches += 1
                rejected_entries += len(texts)
                log.error(f"Batch failed with exception: {e}")

    did_update = False
    for f_path, translations in aggregated.items():
        if translations and update_po_file(f_path, translations):
            did_update = True
    catalogs_ok = _check_po_files(po_files)

    if did_update:
        print("\n=== Post Translation Status ===")
        print_status_report()

    print(
        f"Summary: {rejected_batches}/{total_tasks} batches rejected, "
        f"{rejected_entries} entries rejected.",
        flush=True,
    )
    if rejected_batches > 0 or not catalogs_ok:
        # Exit nonzero when any batch yields zero accepted translations, or a catalog does not
        # compile, so release builds notice.
        raise SystemExit(1)



if __name__ == "__main__":
    main()
