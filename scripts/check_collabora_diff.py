#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check Collabora C++ diffs and commit messages against house rules."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
from pathlib import Path
import re
import subprocess
import sys

CPP_SUFFIXES: frozenset[str] = frozenset({".cxx", ".cpp", ".cc", ".c", ".hxx", ".hpp", ".h"})
HEADER_SUFFIXES: frozenset[str] = frozenset({".hxx", ".hpp", ".h"})
TEST_BASENAME_PATTERNS: tuple[str, ...] = (
    "*Test*.cxx",
    "*Tests*.cpp",
    "ucalc*.cxx",
    "tiledrendering*.cxx",
    "pythoncompute.cxx",
)

NON_TYPE_KEYWORDS: frozenset[str] = frozenset({
    "return",
    "if",
    "else",
    "while",
    "for",
    "switch",
    "case",
    "do",
    "sizeof",
    "decltype",
    "co_return",
    "co_yield",
    "co_await",
    "throw",
    "new",
    "delete",
    "and",
    "or",
    "not",
    "true",
    "false",
    "nullptr",
})

MAX_COMMIT_BODY_BYTES = 1690
MAX_COMMENT_BLOCK_WORDS = 40

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CPPUNIT_ASSERT_RE = re.compile(r"\b(CPPUNIT_ASSERT|CPPUNIT_ASSERT_MESSAGE)\s*\(")
UNNECESSARY_GETSTR_CALLEE_RE = re.compile(
    r"(?:\b(?:std::(?:string|string_view)|OString|OUString)(?:\s+[A-Za-z_][A-Za-z0-9_]*)?|\.(?:contains|find|count|at|erase))\s*\("
)
GETSTR_CALL_RE = re.compile(r"\.getStr\s*\(\s*\)")
UNO_NAMESPACE_RE = re.compile(r"\bcom::sun::star::")
UNO_NAMESPACE_ALIAS_RE = re.compile(r"\bnamespace\s+\w+\s*=\s*(?:::)?com::sun::star\b")
LCL_DECL_CANDIDATE_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_:]*|[>*&])\s+(lcl_[A-Za-z0-9_]+)\s*\(")
DECL_DISALLOWED_TOKEN_RE = re.compile(r"[=(,[?]|&&|\|\||<<|>>|!=|<=|>=|==|->")
ATTRIBUTE_RE = re.compile(r"\[\[[^\]]*\]\]")
CONFIG_FEATURES_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*[<"]config_features\.h[>"]')
ADDIN_MUTEX_RE = re.compile(
    r"\bstd::(?:recursive_|shared_|timed_)?mutex\b|^\s*#\s*include\s*<mutex>"
)
SFX_VISIBILITY_ITEM_RE = re.compile(r"\bSfxVisibilityItem\b")
TEST_COMMENT_OPENER_RE = re.compile(r"^\s*(?:Given|When|Then)\s*:", re.IGNORECASE)
TEST_CHECK_THAT_RE = re.compile(r"^\s*Check that\s+")
TEST_PRE_MERGE_COMMENT_RE = re.compile(
    r"\b(?:(?:passes|fails)\s+without\s+this\b|before\s+this\s+(?:fix|change|patch)\b)",
    re.IGNORECASE,
)
TODO_FIXME_RE = re.compile(r"\b(?:TODO|FIXME)\b(?:\s*[:(]|\s+\S)")
COMMENT_BANNER_RE = re.compile(r"^\s*[-=]{3,}")
_ERR_STR_LIT = r'(?<![A-Za-z0-9_])(?:u8|u|U|L)?"(?:#BUSY!|#VALUE!|#N/A|#DISABLED)"(?:_ustr\b)?'
_EQ_NEQ = r"(?<![=!<>])[!=]=(?!=)"
IN_BAND_ERROR_STRING_RE = re.compile(
    rf"(?:{_EQ_NEQ}\s*{_ERR_STR_LIT}|{_ERR_STR_LIT}\s*{_EQ_NEQ})"
)
LOOSE_COUNT_RHS_RE = re.compile(r"1(?![0-9._])")
LOOSE_COUNT_LHS_RE = re.compile(r"(?<![A-Za-z0-9_.])1$")
PY_FEATURE_GUARD_RE = re.compile(r"\bHAVE_FEATURE_PYTHON_COMPUTE\b")
JSON_NORMAL_LITERAL_RE = re.compile(
    r'(?:u8|u|U|L)?"\s*\{\s*\\"[A-Za-z0-9_.-]+\\"\s*:'
)
JSON_RAW_LITERAL_RE = re.compile(
    r'(?:u8|u|U|L)?R"([^()\\\s]{0,16})\(\s*\{\s*"[A-Za-z0-9_.-]+"\s*:'
)
LOK_PROP_VALUE_ESCAPED_RE = re.compile(
    r'\s*\{\s*\\"type\\"\s*:\s*\\"[^"\\]+\\"\s*,\s*\\"value\\"\s*:'
)
LOK_PROP_VALUE_RAW_RE = re.compile(
    r'\s*\{\s*"type"\s*:\s*"[^"]+"\s*,\s*"value"\s*:'
)
RAW_STRING_START_RE = re.compile(r'R"([^()\\\s]{0,16})\(')

TRAILER_RE = re.compile(
    r"^(?:Change-Id|Signed-off-by|Reviewed-on|Reviewed-by|Tested-by|Acked-by|CC|Cc|Co-Authored-By|Tests):",
    re.IGNORECASE,
)
CO_AUTHORED_BY_RE = re.compile(r"^Co-Authored-By:", re.IGNORECASE)
TESTS_TRAILER_RE = re.compile(r"^Tests:", re.IGNORECASE)
CURSOR_RE = re.compile(r"\bCursor\b", re.IGNORECASE)
SIGNED_OFF_BY_RE = re.compile(r"^Signed-off-by:", re.IGNORECASE)
CHANGE_ID_RE = re.compile(r"^Change-Id:", re.IGNORECASE)
VALID_SIGNED_OFF_BY_RE = re.compile(r"^Signed-off-by:\s*Keith Curtis(?:\s+<[^>]+>)?\s*$")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule_id: str
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule_id}] {self.message}"


@dataclass(frozen=True)
class AddedLine:
    line_no: int
    text: str


@dataclass(frozen=True)
class DiffHunk:
    path: str
    lines: tuple[AddedLine, ...]


@dataclass(frozen=True)
class LineParts:
    code: str
    code_no_strings: str
    line_comment: str
    block_comment: str
    is_comment_only: bool
    has_block_comment: bool
    has_line_comment: bool
    next_in_block: bool


def is_cpp_file(path: str) -> bool:
    return Path(path).suffix in CPP_SUFFIXES


def is_header_file(path: str) -> bool:
    return Path(path).suffix in HEADER_SUFFIXES


def is_test_file(path: str) -> bool:
    norm = path.replace("\\", "/")
    padded = f"/{norm}"
    if "/qa/" in padded or "/test/" in padded:
        return True
    name = norm.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in TEST_BASENAME_PATTERNS)


def parse_unified_diff(diff_text: str) -> list[DiffHunk]:
    """Parse unified diff text into hunks containing only added lines."""
    hunks: list[DiffHunk] = []
    current_path: str | None = None
    current_lines: list[AddedLine] = []
    new_line: int | None = None
    old_remaining = 0
    new_remaining = 0

    def flush() -> None:
        nonlocal current_lines
        if current_path is not None and current_lines:
            hunks.append(DiffHunk(path=current_path, lines=tuple(current_lines)))
        current_lines = []

    for raw in diff_text.splitlines():
        if old_remaining > 0 or new_remaining > 0:
            if raw.startswith("+"):
                assert new_line is not None
                current_lines.append(AddedLine(line_no=new_line, text=raw[1:]))
                new_line += 1
                new_remaining -= 1
            elif raw.startswith("-"):
                old_remaining -= 1
            elif raw.startswith(" "):
                assert new_line is not None
                new_line += 1
                old_remaining -= 1
                new_remaining -= 1
            # "\ No newline at end of file" leaves counters unchanged.
            continue

        if raw.startswith("diff --git "):
            flush()
            current_path = None
            new_line = None
        elif raw.startswith("+++ "):
            flush()
            target = raw[4:]
            if target == "/dev/null":
                current_path = None
            elif target.startswith("b/"):
                current_path = target[2:]
            else:
                current_path = target
            new_line = None
        elif raw.startswith("@@ "):
            flush()
            match = HUNK_HEADER_RE.match(raw)
            if match is not None and current_path is not None:
                old_remaining = int(match.group(2)) if match.group(2) is not None else 1
                new_line = int(match.group(3))
                new_remaining = int(match.group(4)) if match.group(4) is not None else 1
            else:
                old_remaining = 0
                new_remaining = 0
                new_line = None

    flush()
    return hunks


def _consume_raw_string(line: str, start: int) -> int | None:
    """Return index immediately after raw string literal starting at *start*, or None."""
    if start > 0 and (line[start - 1].isalnum() or line[start - 1] == "_"):
        return None
    match = RAW_STRING_START_RE.match(line, start)
    if match is None:
        return None
    end_marker = f"){match.group(1)}\""
    end_idx = line.find(end_marker, match.end())
    if end_idx == -1:
        return len(line)
    return end_idx + len(end_marker)


def _consume_quoted_literal(line: str, start: int) -> int:
    """Return index immediately after quoted string or char literal at *start*."""
    quote = line[start]
    idx = start + 1
    length = len(line)
    while idx < length:
        ch = line[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == quote:
            return idx + 1
        idx += 1
    return length


def _split_line_parts(line: str, in_block_comment: bool) -> LineParts:
    code_chars: list[str] = []
    no_str_chars: list[str] = []
    line_comment = ""
    block_chunks: list[str] = []
    has_block = in_block_comment
    has_line = False
    in_block = in_block_comment

    idx = 0
    length = len(line)
    while idx < length:
        if in_block:
            end_idx = line.find("*/", idx)
            if end_idx == -1:
                block_chunks.append(line[idx:])
                idx = length
            else:
                block_chunks.append(line[idx:end_idx])
                idx = end_idx + 2
                in_block = False
            continue

        ch = line[idx]
        if ch == "/" and idx + 1 < length:
            nxt = line[idx + 1]
            if nxt == "/":
                line_comment = line[idx + 2:]
                has_line = True
                break
            if nxt == "*":
                has_block = True
                in_block = True
                idx += 2
                continue

        if ch == "R" and idx + 1 < length and line[idx + 1] == '"':
            raw_end = _consume_raw_string(line, idx)
            if raw_end is not None:
                code_chars.append(line[idx:raw_end])
                no_str_chars.append(" " * (raw_end - idx))
                idx = raw_end
                continue

        if ch in ('"', "'"):
            lit_end = _consume_quoted_literal(line, idx)
            code_chars.append(line[idx:lit_end])
            no_str_chars.append(" " * (lit_end - idx))
            idx = lit_end
            continue

        code_chars.append(ch)
        no_str_chars.append(ch)
        idx += 1

    code = "".join(code_chars)
    code_no_strings = "".join(no_str_chars)
    block_comment = " ".join(block_chunks)
    has_comment = has_block or has_line
    is_comment_only = (code.strip() == "") and has_comment
    return LineParts(
        code=code,
        code_no_strings=code_no_strings,
        line_comment=line_comment,
        block_comment=block_comment,
        is_comment_only=is_comment_only,
        has_block_comment=has_block,
        has_line_comment=has_line,
        next_in_block=in_block,
    )


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Return index of matching ')' for '(' at *open_idx*, or len(text) if unclosed."""
    depth = 0
    idx = open_idx
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "R" and idx + 1 < length and text[idx + 1] == '"':
            raw_end = _consume_raw_string(text, idx)
            if raw_end is not None:
                idx = raw_end
                continue
        if ch in ('"', "'"):
            idx = _consume_quoted_literal(text, idx)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return length


def _find_top_level_comma(expr: str) -> int:
    """Return index of first top-level comma outside literals/nested parens, or -1."""
    depth = 0
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "R" and idx + 1 < length and expr[idx + 1] == '"':
            raw_end = _consume_raw_string(expr, idx)
            if raw_end is not None:
                idx = raw_end
                continue
        if ch in ('"', "'"):
            idx = _consume_quoted_literal(expr, idx)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            return idx
        idx += 1
    return -1


def _strip_outer_parens(expr: str) -> str:
    """Strip whitespace and balanced outer parentheses, respecting string/char literals."""
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        if _find_matching_paren(s, 0) != len(s) - 1:
            break
        s = s[1:-1].strip()
    return s


def _find_top_level_bad_assert_op(expr: str) -> str | None:
    """Return '==' or '&&' if present at top level outside string/char literals."""
    depth = 0
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "R" and idx + 1 < length and expr[idx + 1] == '"':
            raw_end = _consume_raw_string(expr, idx)
            if raw_end is not None:
                idx = raw_end
                continue
        if ch in ('"', "'"):
            idx = _consume_quoted_literal(expr, idx)
            continue
        if ch == "(":
            depth += 1
            idx += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            idx += 1
            continue
        if depth == 0 and idx + 1 < length:
            pair = expr[idx:idx + 2]
            prev_ch = expr[idx - 1] if idx > 0 else ""
            next_ch = expr[idx + 2] if idx + 2 < length else ""
            if pair == "==" and prev_ch not in ("=", "!", "<", ">") and next_ch != "=":
                lhs = _strip_outer_parens(expr[:idx])
                rhs = _strip_outer_parens(expr[idx + 2:])
                if lhs in ("nullptr", "NULL") or rhs in ("nullptr", "NULL"):
                    idx += 2
                    continue
                return "=="
            if pair == "&&" and prev_ch != "&" and next_ch != "&":
                return "&&"
        idx += 1
    return None


def _has_top_level_loose_count_assert(expr: str) -> bool:
    """Return True if expr contains top-level '>= 1' or '1 <=' outside literals."""
    depth = 0
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "R" and idx + 1 < length and expr[idx + 1] == '"':
            raw_end = _consume_raw_string(expr, idx)
            if raw_end is not None:
                idx = raw_end
                continue
        if ch in ('"', "'"):
            idx = _consume_quoted_literal(expr, idx)
            continue
        if ch == "(":
            depth += 1
            idx += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            idx += 1
            continue
        if depth == 0 and idx + 1 < length:
            pair = expr[idx:idx + 2]
            prev_ch = expr[idx - 1] if idx > 0 else ""
            next_ch = expr[idx + 2] if idx + 2 < length else ""
            if (
                pair == ">="
                and prev_ch != ">"
                and next_ch != "="
                and LOOSE_COUNT_RHS_RE.match(expr[idx + 2:].lstrip())
            ):
                return True
            if (
                pair == "<="
                and prev_ch != "<"
                and next_ch != "="
                and LOOSE_COUNT_LHS_RE.search(expr[:idx].rstrip())
            ):
                return True
        idx += 1
    return False


def _has_non_lok_json_literal(code: str) -> bool:
    """Return True if code has a JSON object literal other than a LOK PropertyValue."""
    for match in JSON_NORMAL_LITERAL_RE.finditer(code):
        if not LOK_PROP_VALUE_ESCAPED_RE.match(code, match.end()):
            return True
    for match in JSON_RAW_LITERAL_RE.finditer(code):
        if not LOK_PROP_VALUE_RAW_RE.match(code, match.end()):
            return True
    return False


def _has_top_level_getstr(args: str) -> bool:
    """Return True if args contains a direct top-level .getStr() call."""
    depth = 0
    idx = 0
    length = len(args)
    while idx < length:
        ch = args[idx]
        if ch == "R" and idx + 1 < length and args[idx + 1] == '"':
            raw_end = _consume_raw_string(args, idx)
            if raw_end is not None:
                idx = raw_end
                continue
        if ch in ('"', "'"):
            idx = _consume_quoted_literal(args, idx)
            continue
        if ch == "(":
            depth += 1
            idx += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            idx += 1
            continue
        if depth == 0 and ch == ".":
            match = GETSTR_CALL_RE.match(args, idx)
            if match is not None:
                return True
        idx += 1
    return False


def _has_lcl_declaration(code_no_strings: str) -> str | None:
    """Return the matched lcl_* name if line declares/defines a function with lcl_ prefix."""
    for match in LCL_DECL_CANDIDATE_RE.finditer(code_no_strings):
        prev_token = match.group(1)
        func_name = match.group(2)
        if prev_token in NON_TYPE_KEYWORDS:
            continue
        prefix_start = max(
            code_no_strings.rfind(";", 0, match.start()),
            code_no_strings.rfind("{", 0, match.start()),
            code_no_strings.rfind("}", 0, match.start()),
        )
        segment = code_no_strings[prefix_start + 1:match.start(2)]
        segment = ATTRIBUTE_RE.sub("", segment)
        if DECL_DISALLOWED_TOKEN_RE.search(segment):
            continue
        return func_name
    return None


def _normalize_comment_words(block_lines: list[tuple[int, str]]) -> list[str]:
    words: list[str] = []
    for _idx, text in block_lines:
        cleaned = text.strip()
        if cleaned.startswith("*"):
            cleaned = cleaned[1:].strip()
        if cleaned.startswith("/"):
            cleaned = cleaned.lstrip("/").strip()
        if cleaned:
            words.extend(cleaned.split())
    return words


def _is_license_or_vim_header(text: str) -> bool:
    return (
        "Mozilla Public License" in text
        or "SPDX-License-Identifier:" in text
        or "vim:set" in text
    )


def check_added_lines(hunks: list[DiffHunk]) -> list[Finding]:
    """Run all C++/test diff rules against added lines in *hunks*."""
    findings: list[Finding] = []

    for hunk in hunks:
        path = hunk.path
        if not is_cpp_file(path):
            continue

        header_file = is_header_file(path)
        test_file = is_test_file(path)
        norm_path = path.replace("\\", "/")
        in_pythoncompute_addin = "scaddins/source/pythoncompute/" in norm_path
        in_sc_core_or_output = (
            "sc/source/core/" in norm_path or "sc/source/ui/view/output" in norm_path
        )

        in_block_comment = False
        prev_line_no: int | None = None
        comment_kind: str | None = None
        comment_block: list[tuple[int, str]] = []

        def flush_comment() -> None:
            nonlocal comment_kind, comment_block
            if comment_block:
                words = _normalize_comment_words(comment_block)
                if not _is_license_or_vim_header(" ".join(words)):
                    if len(words) >= MAX_COMMENT_BLOCK_WORDS:
                        findings.append(
                            Finding(
                                path=path,
                                line=comment_block[0][0],
                                rule_id="long-comment-block",
                                message=f"comment block has {len(words)} words (limit < {MAX_COMMENT_BLOCK_WORDS})",
                            )
                        )
                    for line_no, text in comment_block:
                        if TODO_FIXME_RE.search(text):
                            findings.append(
                                Finding(
                                    path=path,
                                    line=line_no,
                                    rule_id="todo-fixme-comment",
                                    message="avoid TODO/FIXME comments in C++",
                                )
                            )
            comment_kind = None
            comment_block = []

        for added in hunk.lines:
            if prev_line_no is not None and added.line_no != prev_line_no + 1:
                flush_comment()
                in_block_comment = False
            prev_line_no = added.line_no

            parts = _split_line_parts(added.text, in_block_comment)
            in_block_comment = parts.next_in_block

            # Track contiguous added comment blocks for long-comment-block.
            if parts.is_comment_only:
                kind = "block" if parts.has_block_comment else "line"
                text = parts.block_comment if kind == "block" else parts.line_comment
                if comment_kind != kind:
                    flush_comment()
                    comment_kind = kind
                comment_block.append((added.line_no, text))
                if kind == "block" and not parts.next_in_block:
                    flush_comment()
            else:
                flush_comment()

            if parts.has_line_comment:
                if test_file and TEST_COMMENT_OPENER_RE.match(parts.line_comment):
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="test-comment-openers",
                            message="avoid Given:/When:/Then: comment openers in tests",
                        )
                    )
                if (
                    test_file
                    and added.text[:1].isspace()
                    and TEST_CHECK_THAT_RE.match(parts.line_comment)
                ):
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="test-comment-boilerplate",
                            message="avoid generic '// Check that ...' step comment in tests",
                        )
                    )
                if COMMENT_BANNER_RE.match(parts.line_comment):
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="comment-banner",
                            message="avoid decorative ---/=== comment banners",
                        )
                    )

            if test_file and (
                (parts.line_comment and TEST_PRE_MERGE_COMMENT_RE.search(parts.line_comment))
                or (parts.block_comment and TEST_PRE_MERGE_COMMENT_RE.search(parts.block_comment))
            ):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="test-comment-boilerplate",
                        message="avoid pre-merge/parent-comparison notes in test comments",
                    )
                )

            if not parts.is_comment_only:
                for comment_text in (parts.line_comment, parts.block_comment):
                    if (
                        comment_text
                        and not _is_license_or_vim_header(comment_text)
                        and TODO_FIXME_RE.search(comment_text)
                    ):
                        findings.append(
                            Finding(
                                path=path,
                                line=added.line_no,
                                rule_id="todo-fixme-comment",
                                message="avoid TODO/FIXME comments in C++",
                            )
                        )
                        break

            code = parts.code
            if not code.strip():
                continue

            code_no_strings = parts.code_no_strings

            # 1. cppunitassertequals & loose-assert-count
            for match in CPPUNIT_ASSERT_RE.finditer(code):
                open_idx = match.end() - 1
                close_idx = _find_matching_paren(code, open_idx)
                inner = code[open_idx + 1:close_idx]
                if match.group(1) == "CPPUNIT_ASSERT_MESSAGE":
                    comma_idx = _find_top_level_comma(inner)
                    if comma_idx == -1:
                        continue
                    expr = inner[comma_idx + 1:]
                else:
                    expr = inner
                expr = _strip_outer_parens(expr)
                bad_op = _find_top_level_bad_assert_op(expr)
                if bad_op is not None:
                    suggestion = (
                        "use CPPUNIT_ASSERT_EQUAL"
                        if bad_op == "=="
                        else "split into separate asserts"
                    )
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="cppunitassertequals",
                            message=f"{match.group(1)} uses top-level '{bad_op}'; {suggestion}",
                        )
                    )
                if _has_top_level_loose_count_assert(expr):
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="loose-assert-count",
                            message="avoid loose '>= 1' count assertion; assert an exact count with CPPUNIT_ASSERT_EQUAL",
                        )
                    )

            # 2. unnecessarygetstr
            for match in UNNECESSARY_GETSTR_CALLEE_RE.finditer(code):
                open_idx = match.end() - 1
                close_idx = _find_matching_paren(code, open_idx)
                if _has_top_level_getstr(code[open_idx + 1:close_idx]):
                    findings.append(
                        Finding(
                            path=path,
                            line=added.line_no,
                            rule_id="unnecessarygetstr",
                            message="avoid passing .getStr() directly into string constructor/lookup",
                        )
                    )
                    break

            # 3. uno-namespace
            stripped_code = code_no_strings.lstrip()
            if (
                not stripped_code.startswith("#include")
                and UNO_NAMESPACE_RE.search(code_no_strings)
                and not UNO_NAMESPACE_ALIAS_RE.search(code_no_strings)
            ):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="uno-namespace",
                        message="use cpo::uno alias instead of com::sun::star::",
                    )
                )

            # 4. no-lcl-prefix
            lcl_name = _has_lcl_declaration(code_no_strings)
            if lcl_name is not None:
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="no-lcl-prefix",
                        message=f"new function '{lcl_name}' uses lcl_ prefix; use lowerCamelCase",
                    )
                )

            # 5. config-features-in-header
            if header_file and CONFIG_FEATURES_INCLUDE_RE.match(code):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="config-features-in-header",
                        message="do not include config_features.h in headers",
                    )
                )

            # 6. no-mutex-in-addin
            if in_pythoncompute_addin and ADDIN_MUTEX_RE.search(code_no_strings):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="no-mutex-in-addin",
                        message="do not use std::mutex or <mutex> in scaddins/source/pythoncompute/",
                    )
                )

            # 7. no-sfx-visibility-item
            if SFX_VISIBILITY_ITEM_RE.search(code_no_strings):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="no-sfx-visibility-item",
                        message="avoid SfxVisibilityItem",
                    )
                )

            # 10. json-literal-in-test
            if test_file and _has_non_lok_json_literal(code):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="json-literal-in-test",
                        message="avoid JSON object string literals in tests; use tools::JsonWriter",
                    )
                )

            # 11. in-band-error-string
            if not test_file and IN_BAND_ERROR_STRING_RE.search(code):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="in-band-error-string",
                        message="do not compare display error strings in production C++; pass state out of band",
                    )
                )

            # 12. no-py-guard-in-sc-core
            if in_sc_core_or_output and PY_FEATURE_GUARD_RE.search(code_no_strings):
                findings.append(
                    Finding(
                        path=path,
                        line=added.line_no,
                        rule_id="no-py-guard-in-sc-core",
                        message="do not guard sc core or cell rendering with HAVE_FEATURE_PYTHON_COMPUTE",
                    )
                )

        flush_comment()

    return findings


def check_commit_message(text: str, for_push: bool = False) -> list[Finding]:
    """Validate commit message length, trailers, and Signed-off-by rules."""
    findings: list[Finding] = []
    source = "<commit-msg>"
    lines = text.splitlines()

    end_idx = len(lines)
    while end_idx > 0 and not lines[end_idx - 1].strip():
        end_idx -= 1

    trailer_entries: list[tuple[int, str]] = []
    trailer_start = end_idx
    while trailer_start > 0 and TRAILER_RE.match(lines[trailer_start - 1]):
        trailer_start -= 1
        trailer_entries.append((trailer_start + 1, lines[trailer_start]))
    trailer_entries.reverse()

    body_end = trailer_start
    while body_end > 0 and not lines[body_end - 1].strip():
        body_end -= 1
    body_text = "\n".join(lines[:body_end])
    body_bytes = len(body_text.encode("utf-8"))
    if body_bytes > MAX_COMMIT_BODY_BYTES:
        findings.append(
            Finding(
                path=source,
                line=1,
                rule_id="commit-msg-too-long",
                message=f"subject + body is {body_bytes} bytes (max {MAX_COMMIT_BODY_BYTES})",
            )
        )

    sob_entries: list[tuple[int, str]] = []
    change_id_entries: list[tuple[int, str]] = []
    for line_no, line in trailer_entries:
        if CO_AUTHORED_BY_RE.match(line):
            findings.append(
                Finding(
                    path=source,
                    line=line_no,
                    rule_id="forbidden-trailer",
                    message=f"forbidden Co-Authored-By trailer: {line}",
                )
            )
        elif TESTS_TRAILER_RE.match(line):
            findings.append(
                Finding(
                    path=source,
                    line=line_no,
                    rule_id="forbidden-trailer",
                    message=f"forbidden Tests trailer: {line}",
                )
            )
        elif CURSOR_RE.search(line):
            findings.append(
                Finding(
                    path=source,
                    line=line_no,
                    rule_id="forbidden-trailer",
                    message=f"forbidden Cursor attribution in trailer: {line}",
                )
            )

        if SIGNED_OFF_BY_RE.match(line):
            sob_entries.append((line_no, line))
        elif CHANGE_ID_RE.match(line):
            change_id_entries.append((line_no, line))

    if len(sob_entries) > 1:
        findings.append(
            Finding(
                path=source,
                line=sob_entries[1][0],
                rule_id="signed-off-by",
                message=f"expected at most one Signed-off-by trailer, found {len(sob_entries)}",
            )
        )
    for line_no, line in sob_entries:
        if not VALID_SIGNED_OFF_BY_RE.match(line):
            findings.append(
                Finding(
                    path=source,
                    line=line_no,
                    rule_id="signed-off-by",
                    message=f"Signed-off-by must be Keith Curtis: {line}",
                )
            )

    if for_push:
        eof_line = len(lines) if lines else 1
        if not sob_entries:
            findings.append(
                Finding(
                    path=source,
                    line=eof_line,
                    rule_id="signed-off-by",
                    message="missing required 'Signed-off-by: Keith Curtis' trailer",
                )
            )
        if not change_id_entries:
            findings.append(
                Finding(
                    path=source,
                    line=eof_line,
                    rule_id="signed-off-by",
                    message="missing required 'Change-Id:' trailer",
                )
            )

    return findings


def _run_git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout


def _load_untracked_hunks(repo: Path) -> list[DiffHunk]:
    output = _run_git(repo, "ls-files", "--others", "--exclude-standard")
    hunks: list[DiffHunk] = []
    for rel_path in output.splitlines():
        if not rel_path or not is_cpp_file(rel_path):
            continue
        file_path = repo / rel_path
        if not file_path.is_file():
            continue
        content = file_path.read_text(encoding="utf-8", errors="replace")
        added = tuple(
            AddedLine(line_no=idx, text=line)
            for idx, line in enumerate(content.splitlines(), start=1)
        )
        if added:
            hunks.append(DiffHunk(path=rel_path, lines=added))
    return hunks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check Collabora C++ diffs and commit messages against house rules."
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Git repository root to inspect (default: .)",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Diff target for `git diff -U0 <REF>` (default: HEAD)",
    )
    parser.add_argument(
        "--range",
        dest="commit_range",
        default=None,
        help="Commit range for `git diff -U0 <RANGE>`",
    )
    parser.add_argument(
        "--diff-file",
        default=None,
        help="Read unified diff from PATH, or '-' for stdin",
    )
    parser.add_argument(
        "--commit-msg",
        default=None,
        help="Validate a commit message file",
    )
    parser.add_argument(
        "--check-head-commit",
        action="store_true",
        help="Validate `git log -1 --format=%%B` in --repo",
    )
    parser.add_argument(
        "--no-commit-check",
        action="store_true",
        help="Skip automatic HEAD commit message check when --range is passed",
    )
    parser.add_argument(
        "--for-push",
        action="store_true",
        help="Require Change-Id and Signed-off-by: Keith Curtis when checking a commit message",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    findings: list[Finding] = []

    commit_only_flags = bool(args.commit_msg or args.check_head_commit)
    explicit_diff = bool(args.commit_range or args.diff_file or args.base is not None)
    run_diff = explicit_diff or not commit_only_flags

    try:
        if run_diff:
            if args.diff_file is not None:
                if args.diff_file == "-":
                    diff_text = sys.stdin.read()
                else:
                    diff_text = Path(args.diff_file).read_text(encoding="utf-8", errors="replace")
                hunks = parse_unified_diff(diff_text)
            elif args.commit_range is not None:
                diff_text = _run_git(repo, "diff", "-U0", args.commit_range)
                hunks = parse_unified_diff(diff_text)
            else:
                base_ref = args.base if args.base is not None else "HEAD"
                diff_text = _run_git(repo, "diff", "-U0", base_ref)
                hunks = parse_unified_diff(diff_text)
                hunks.extend(_load_untracked_hunks(repo))
            findings.extend(check_added_lines(hunks))

        if args.commit_msg is not None:
            msg_text = Path(args.commit_msg).read_text(encoding="utf-8", errors="replace")
            findings.extend(check_commit_message(msg_text, for_push=args.for_push))
        elif args.check_head_commit or (
            args.commit_range is not None and not args.no_commit_check
        ):
            msg_text = _run_git(repo, "log", "-1", "--format=%B")
            findings.extend(check_commit_message(msg_text, for_push=args.for_push))
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() or str(exc)
        print(f"error: git command failed: {stderr}", file=sys.stderr)
        return 2

    for finding in findings:
        print(finding.format())
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
