#!/usr/bin/env python3
"""Regenerate plugin/writer/locale/stop_words.py from stopwords-iso (MIT).

Usage (repo root):
  python scripts/generate_stop_words.py
"""
from __future__ import annotations

import json
import os
import urllib.request

from plugin.framework.grammar_rule_ids import ISO_TO_SNOWBALL, STOPWORDS_ISO_KEY

# Not in stopwords-iso.
MANUAL: dict[str, list[str]] = {
    "nepali": ["अनि", "इ", "उ", "एक", "कि", "को", "छ", "छन्", "तथा", "तिनी", "त्यो", "देखि", "न", "मा", "मेरो", "यो", "र", "लाई", "हामी", "हो", "हुन्"],
    "tamil": ["அது", "அவர்", "அவள்", "அவர்கள்", "இது", "உம்", "ஒரு", "இந்த", "அந்த", "என்", "நான்", "நாம்", "மற்றும்", "மீது", "இல்", "க்கு", "ஆல்", "ஆக", "என்று", "எனினும்", "போல", "உடன்", "அல்லது", "ஆனால்"],
    "yiddish": ["און", "די", "אין", "פון", "צו", "איז", "עס", "זי", "ער", "מיר", "נישט", "אויף", "מיט", "דער", "דאס", "אָבער", "נאָר", "אַ", "אַז", "וואָס", "ביי", "זיך", "אים", "זיי", "אונז"],
}

STOPWORDS_ISO_URL = "https://raw.githubusercontent.com/stopwords-iso/stopwords-iso/master/stopwords-iso.json"


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _from_iso(words: list[str]) -> list[str]:
    out: list[str] = []
    for w in words:
        if not isinstance(w, str):
            continue
        w = w.lower().strip()
        if len(w) < 2 or len(w) > 24:
            continue
        if any(ch.isdigit() for ch in w):
            continue
        out.append(w)
    return sorted(set(out))


def main() -> None:
    with urllib.request.urlopen(STOPWORDS_ISO_URL, timeout=30) as r:
        all_sw = json.load(r)

    langs = sorted(set(ISO_TO_SNOWBALL.values()))
    data: dict[str, list[str]] = {}
    for lang in langs:
        if lang in MANUAL:
            data[lang] = MANUAL[lang]
        else:
            iso = STOPWORDS_ISO_KEY[lang]
            data[lang] = _from_iso(all_sw[iso])

    lines = [
        "# WriterAgent - AI Writing Assistant for LibreOffice",
        "# Copyright (c) 2024 John Balis",
        "# Copyright (c) 2026 KeithCu (modifications and relicensing)",
        "#",
        "# Stop words keyed by Snowball algorithm name (linguistic index + web-research cache).",
        "# Generated from stopwords-iso (MIT): https://github.com/stopwords-iso/stopwords-iso",
        "# Regenerate: python scripts/generate_stop_words.py",
        "# Serbian -> Croatian (hr). Nepali, Tamil, Yiddish: hand-curated (not in stopwords-iso).",
        "",
        "from __future__ import annotations",
        "",
        "import re",
        "import unicodedata",
        "",
        "STOP_WORDS: dict[str, frozenset[str]] = {",
    ]
    for lang in langs:
        chunk = ", ".join(repr(w) for w in data[lang])
        lines.append(f'    "{lang}": frozenset({{{chunk}}}),')
    lines.extend([
        "}",
        "",
        "_EMPTY: frozenset[str] = frozenset()",
        "",
        "",
        "def stop_words_for_snowball(snowball_lang: str) -> frozenset[str]:",
        '    """Return stop words for a Snowball algorithm name, or empty."""',
        "    return STOP_WORDS.get(snowball_lang, _EMPTY)",
        "",
        "",
        '_PUNCT_RE = re.compile(r"[^\\w\\s]", re.UNICODE)',
        "",
        "",
        "def _deaccent(text: str) -> str:",
        '    nfkd = unicodedata.normalize("NFKD", text)',
        '    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn")',
        "",
        "",
        "def raw_tokens(text: str) -> list[str]:",
        '    """Lowercase, deaccent, strip punctuation, and return tokens of length >= 2."""',
        '    cleaned = _PUNCT_RE.sub(" ", _deaccent(text.lower()))',
        "    return [t for t in cleaned.split() if len(t) >= 2]",
        "",
    ])

    out_path = os.path.join(_repo_root(), "plugin", "writer", "locale", "stop_words.py")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"Wrote {out_path} ({len(langs)} languages)")


if __name__ == "__main__":
    main()
