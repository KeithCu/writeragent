# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit and CLI tests for scripts/check_collabora_diff.py."""

from __future__ import annotations

import io
from pathlib import Path
import sys

import pytest

from scripts.check_collabora_diff import (
    AddedLine,
    DiffHunk,
    Finding,
    check_added_lines,
    check_commit_message,
    main,
    parse_unified_diff,
)
from tests.scripts.script_test_support import git


def _check_lines(path: str, *lines: str, start_line: int = 1) -> list[Finding]:
    added = tuple(AddedLine(line_no=start_line + idx, text=line) for idx, line in enumerate(lines))
    return check_added_lines([DiffHunk(path=path, lines=added)])


def _rule_ids(findings: list[Finding]) -> list[str]:
    return [f.rule_id for f in findings]


def test_parse_unified_diff_tracks_line_numbers_and_skips_dev_null() -> None:
    diff = """\
diff --git a/deleted.cxx b/deleted.cxx
deleted file mode 100644
--- a/deleted.cxx
+++ /dev/null
@@ -1,2 +0,0 @@
-int x = 1;
-int y = 2;
diff --git a/sc/qa/unit/ucalc.cxx b/sc/qa/unit/ucalc.cxx
--- a/sc/qa/unit/ucalc.cxx
+++ b/sc/qa/unit/ucalc.cxx
@@ -10,2 +12,3 @@ void foo()
-    old();
+    ++counter;
+    newLine();
     context();
"""
    hunks = parse_unified_diff(diff)
    assert len(hunks) == 1
    assert hunks[0].path == "sc/qa/unit/ucalc.cxx"
    assert hunks[0].lines == (
        AddedLine(line_no=12, text="    ++counter;"),
        AddedLine(line_no=13, text="    newLine();"),
    )


def test_parse_unified_diff_handles_single_line_and_plus_plus_lines() -> None:
    diff = """\
diff --git a/sc/source/core/a.cxx b/sc/source/core/a.cxx
--- a/sc/source/core/a.cxx
+++ b/sc/source/core/a.cxx
@@ -5 +5 @@
-++i;
+++j;
"""
    hunks = parse_unified_diff(diff)
    assert len(hunks) == 1
    assert hunks[0].lines == (AddedLine(line_no=5, text="++j;"),)


@pytest.mark.parametrize(
    "line",
    [
        "CPPUNIT_ASSERT(a == b);",
        "CPPUNIT_ASSERT((a == b));",
        "CPPUNIT_ASSERT(foo(a, b) == bar);",
        "CPPUNIT_ASSERT(a && b);",
        "CPPUNIT_ASSERT((a && b));",
        'CPPUNIT_ASSERT(s == "&&");',
        'CPPUNIT_ASSERT_MESSAGE("msg", a == b);',
        'CPPUNIT_ASSERT_MESSAGE("a, b", a && b);',
    ],
)
def test_cppunitassertequals_flags_violations(line: str) -> None:
    findings = _check_lines("sc/qa/unit/ucalc.cxx", line)
    assert _rule_ids(findings) == ["cppunitassertequals"]


@pytest.mark.parametrize(
    "line",
    [
        "CPPUNIT_ASSERT_EQUAL(a, b);",
        "CPPUNIT_ASSERT(a != b);",
        "CPPUNIT_ASSERT(a <= b);",
        "CPPUNIT_ASSERT(a >= b);",
        "CPPUNIT_ASSERT(pCell == nullptr);",
        "CPPUNIT_ASSERT(nullptr == pCell);",
        'CPPUNIT_ASSERT(s.contains("&&"));',
        'CPPUNIT_ASSERT(s.contains("=="));',
        'CPPUNIT_ASSERT_MESSAGE("a == b", ok);',
        "// CPPUNIT_ASSERT(a == b);",
    ],
)
def test_cppunitassertequals_allows_valid_assertions(line: str) -> None:
    assert _check_lines("sc/qa/unit/ucalc.cxx", line) == []


@pytest.mark.parametrize(
    "line",
    [
        "std::string s(aOString.getStr());",
        "std::string_view sv(aOString.getStr());",
        "OString copy(aOString.getStr());",
        "OUString copy(aOString.getStr(), len);",
        "bool has = aMap.contains(aOString.getStr());",
        "auto it = aMap.find(aOString.getStr());",
        "auto n = aMap.count(aOString.getStr());",
        "auto& v = aMap.at(aOString.getStr());",
        "aMap.erase(aOString.getStr());",
    ],
)
def test_unnecessarygetstr_flags_violations(line: str) -> None:
    findings = _check_lines("sc/source/core/tool.cxx", line)
    assert _rule_ids(findings) == ["unnecessarygetstr"]


@pytest.mark.parametrize(
    "line",
    [
        "const char* p = aOString.getStr();",
        'fprintf(stderr, "%s", aOString.getStr());',
        "std::string s(format(aOString.getStr()));",
    ],
)
def test_unnecessarygetstr_allows_valid_uses(line: str) -> None:
    assert _check_lines("sc/source/core/tool.cxx", line) == []


def test_uno_namespace_flags_direct_use_and_allows_includes_and_aliases() -> None:
    bad = _check_lines(
        "sc/source/core/foo.cxx",
        "com::sun::star::uno::Reference<com::sun::star::uno::XInterface> xRef;",
    )
    assert _rule_ids(bad) == ["uno-namespace"]

    good = _check_lines(
        "sc/source/core/foo.cxx",
        "#include <com/sun/star/uno/Reference.hxx>",
        "namespace css = ::com::sun::star;",
        "namespace cpo_uno = com::sun::star;",
        "// com::sun::star::uno::Any",
        'const char* svc = "com::sun::star::sheet::Spreadsheet";',
    )
    assert good == []


@pytest.mark.parametrize(
    "line",
    [
        "static void lcl_foo(int x)",
        "bool lcl_bar()",
        "namespace { int lcl_baz(int y)",
        "const OUString& lcl_getName()",
        "std::vector<int> lcl_make()",
        "[[maybe_unused]] static void lcl_unused()",
    ],
)
def test_no_lcl_prefix_flags_declarations(line: str) -> None:
    findings = _check_lines("sc/source/core/foo.cxx", line)
    assert _rule_ids(findings) == ["no-lcl-prefix"]


@pytest.mark.parametrize(
    "line",
    [
        "lcl_HidePrint(x);",
        "return lcl_HidePrint(x);",
        "if (lcl_Check(a))",
        "else lcl_Fallback();",
        "while (lcl_More())",
        "auto r = lcl_Compute(x);",
        "foo(a, lcl_Bar(b));",
        "arr[lcl_Index(x)] = 1;",
        "size_t n = sizeof lcl_Item;",
        "// static void lcl_commented()",
    ],
)
def test_no_lcl_prefix_allows_calls(line: str) -> None:
    assert _check_lines("sc/source/core/foo.cxx", line) == []


def test_config_features_in_header_only_flags_headers() -> None:
    for path in ("sc/inc/document.hxx", "kit/Kit.hpp", "include/foo.h"):
        assert _rule_ids(_check_lines(path, "#include <config_features.h>")) == [
            "config-features-in-header"
        ]
        assert _rule_ids(_check_lines(path, '#include "config_features.h"')) == [
            "config-features-in-header"
        ]

    assert _check_lines("sc/source/core/document.cxx", "#include <config_features.h>") == []


def test_no_mutex_in_addin_scoped_to_pythoncompute() -> None:
    addin_path = "scaddins/source/pythoncompute/bridge.cxx"
    assert _rule_ids(_check_lines(addin_path, "std::mutex gMutex;")) == ["no-mutex-in-addin"]
    assert _rule_ids(_check_lines(addin_path, "std::recursive_mutex m;")) == ["no-mutex-in-addin"]
    assert _rule_ids(_check_lines(addin_path, "#include <mutex>")) == ["no-mutex-in-addin"]

    assert _check_lines("wsd/DocumentBroker.cpp", "std::mutex m;") == []
    assert _check_lines("kit/Kit.cpp", "#include <mutex>") == []


def test_no_sfx_visibility_item_ignores_comments() -> None:
    assert _rule_ids(
        _check_lines("sc/source/ui/view/tabview.cxx", "SfxVisibilityItem aItem(SID_FOO, true);")
    ) == ["no-sfx-visibility-item"]
    assert (
        _check_lines("sc/source/ui/view/tabview.cxx", "// Do not use SfxVisibilityItem here.") == []
    )


def test_test_comment_openers_flags_in_test_files_only() -> None:
    for line in ("// Given: a sheet", "// when: we calculate", "//  THEN: result is 2"):
        assert _rule_ids(_check_lines("sc/qa/unit/ucalc_pythoncompute.cxx", line)) == [
            "test-comment-openers"
        ]
    assert _check_lines("sc/source/core/foo.cxx", "// Given: context") == []


def test_comment_banner_flags_decorations_only() -> None:
    assert _rule_ids(_check_lines("sc/qa/unit/ucalc.cxx", "// --- Error cases ---")) == [
        "comment-banner"
    ]
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", "// ======")) == ["comment-banner"]
    assert _check_lines("sc/qa/unit/ucalc.cxx", "// Error cases: oversized images") == []


@pytest.mark.parametrize(
    "line",
    [
        r'const char* j = "{\"key\": 1}";',
        'const char* j = R"({"key": true})";',
        'const char* j = R"json({"status": "ok"})json";',
        r'const auto j = u"{\"count\": 3}";',
        r'const auto j = u8"{\"ok\": false}";',
    ],
)
def test_json_literal_in_test_flags_json_objects(line: str) -> None:
    assert _rule_ids(_check_lines("scaddins/qa/pythoncompute.cxx", line)) == [
        "json-literal-in-test"
    ]


@pytest.mark.parametrize(
    "line",
    [
        'const char* s = "hello world";',
        'const char* s = "{0}";',
        'const char* s = R"(plain text without json)";',
        r'const OString s = "{ \"ToPoint\": { \"type\": \"string\", \"value\": \"A2\" } }";',
        r'sendCommand(view, "uno .uno:EnterString {\"StringName\":{\"type\":\"string\",\"value\":\"1\"}}");',
        '// const char* j = R"({"key": 1})";',
    ],
)
def test_json_literal_in_test_allows_plain_strings(line: str) -> None:
    assert _check_lines("scaddins/qa/pythoncompute.cxx", line) == []


def test_long_comment_block_flags_40_words_and_skips_mpl_and_split_blocks() -> None:
    words = [f"word{idx}" for idx in range(40)]
    words_40 = " ".join(words)
    line_block = [f"// {' '.join(words[:20])}", f"// {' '.join(words[20:])}"]
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", *line_block)) == ["long-comment-block"]

    c_block = ["/*", f" * {words_40}", " */"]
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", *c_block)) == ["long-comment-block"]

    mpl_header = [
        "/*",
        f" * This file is subject to the terms of the Mozilla Public License {words_40}",
        " */",
    ]
    assert _check_lines("sc/source/core/foo.cxx", *mpl_header) == []

    # Standard wrapped TEMPLATE.SOURCECODE.HEADER splits "Mozilla Public" / "License, v. 2.0."
    wrapped_mpl = [
        "/*",
        " * This file is part of the LibreOffice project.",
        " *",
        " * This Source Code Form is subject to the terms of the Mozilla Public",
        " * License, v. 2.0. If a copy of the MPL was not distributed with this",
        " * file, You can obtain one at http://mozilla.org/MPL/2.0/.",
        " */",
    ]
    assert _check_lines("sc/source/core/foo.cxx", *wrapped_mpl) == []

    # Non-adjacent lines in the same hunk must not be merged into one block.
    half = " ".join(f"word{idx}" for idx in range(25))
    hunk = DiffHunk(
        path="sc/source/core/foo.cxx",
        lines=(AddedLine(1, f"// {half}"), AddedLine(5, f"// {half}")),
    )
    assert check_added_lines([hunk]) == []


def test_in_band_error_string_flags_prod_and_allows_tests() -> None:
    prod_path = "sc/source/core/data/formulacell.cxx"
    for line in (
        'if (sVal == "#BUSY!")',
        'if (sVal != u"#VALUE!"_ustr)',
        'if (u"#N/A"_ustr == s)',
        'if (s == "#DISABLED")',
    ):
        assert _rule_ids(_check_lines(prod_path, line)) == ["in-band-error-string"]

    assert _check_lines("sc/qa/unit/ucalc_pythoncompute.cxx", 'if (sVal == "#BUSY!")') == []
    assert _check_lines(prod_path, 'return "#DISABLED";') == []
    assert _check_lines(prod_path, '// if (sVal == "#BUSY!")') == []


def test_loose_assert_count_flags_ge_one_only() -> None:
    test_path = "sc/qa/unit/ucalc_pythoncompute.cxx"
    for line in (
        "CPPUNIT_ASSERT(takeRequests(a) >= 1);",
        "CPPUNIT_ASSERT(1 <= nCount);",
        'CPPUNIT_ASSERT_MESSAGE("m", v.size() >= 1);',
    ):
        assert _rule_ids(_check_lines(test_path, line)) == ["loose-assert-count"]

    for line in (
        "CPPUNIT_ASSERT(a >= b);",
        "CPPUNIT_ASSERT(n >= 10);",
        "CPPUNIT_ASSERT(f >= 1.5);",
        "CPPUNIT_ASSERT_EQUAL(1, n);",
    ):
        assert _check_lines(test_path, line) == []


def test_test_comment_boilerplate_flags_indented_check_that_and_pre_merge() -> None:
    test_path = "sc/qa/unit/ucalc_pythoncompute.cxx"
    for line in (
        "    // Check that A1 is updated",
        "// passes without this change",
        "/* fails without this fix */",
        "// before this patch",
    ):
        assert _rule_ids(_check_lines(test_path, line)) == ["test-comment-boilerplate"]

    assert _check_lines(test_path, "// Check that rPos is a tracked master.") == []
    assert (
        _check_lines(
            "sc/source/core/foo.cxx",
            "    // Check that A1 is updated",
            "// passes without this change",
        )
        == []
    )


def test_todo_fixme_comment_flags_in_comments_only() -> None:
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", "// TODO: clean up")) == [
        "todo-fixme-comment"
    ]
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", "/* FIXME(foo) */")) == [
        "todo-fixme-comment"
    ]
    assert _check_lines("sc/source/core/foo.cxx", 'const char* s = "TODO: x";') == []
    assert _check_lines("sc/source/core/foo.cxx", "// nothing to do") == []


def test_no_py_guard_in_sc_core_scoped_to_core_and_output() -> None:
    for path in (
        "engine/sc/source/core/data/formulacell.cxx",
        "engine/sc/source/ui/view/output2.cxx",
    ):
        assert _rule_ids(_check_lines(path, "#if HAVE_FEATURE_PYTHON_COMPUTE")) == [
            "no-py-guard-in-sc-core"
        ]

    for path in (
        "engine/sc/source/ui/docshell/docsh.cxx",
        "engine/scaddins/source/pythoncompute/bridge.cxx",
    ):
        assert _check_lines(path, "#if HAVE_FEATURE_PYTHON_COMPUTE") == []


def test_commit_message_rules() -> None:
    clean_msg = (
        "sc: fix spill recalculation\n\n"
        "Now pending resizes run before tile paint.\n\n"
        "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
        "Signed-off-by: Keith Curtis <keithcu@gmail.com>\n"
    )
    assert check_commit_message(clean_msg, for_push=True) == []

    # Missing Change-Id passes non-push check but fails for_push.
    no_change_id = (
        "sc: fix spill recalculation\n\n"
        "Signed-off-by: Keith Curtis\n"
    )
    assert check_commit_message(no_change_id, for_push=False) == []
    assert _rule_ids(check_commit_message(no_change_id, for_push=True)) == ["signed-off-by"]

    # Too long body (> 1690 bytes) fails commit-msg-too-long.
    long_msg = "sc: summary\n\n" + ("a" * 1700) + "\n\nSigned-off-by: Keith Curtis\n"
    assert _rule_ids(check_commit_message(long_msg)) == ["commit-msg-too-long"]

    # Forbidden trailers.
    co_author = "sc: x\n\nBody.\n\nCo-Authored-By: Helper <h@e.com>\n"
    assert _rule_ids(check_commit_message(co_author)) == ["forbidden-trailer"]
    tests_trailer = "sc: x\n\nBody.\n\nTests: sc_ucalc\n"
    assert _rule_ids(check_commit_message(tests_trailer)) == ["forbidden-trailer"]
    cursor_trailer = "sc: x\n\nBody.\n\nReviewed-by: Cursor\n"
    assert _rule_ids(check_commit_message(cursor_trailer)) == ["forbidden-trailer"]

    # Invalid and duplicate Signed-off-by.
    other_sob = "sc: x\n\nBody.\n\nSigned-off-by: Other Person <o@e.com>\n"
    assert _rule_ids(check_commit_message(other_sob)) == ["signed-off-by"]
    dup_sob = (
        "sc: x\n\nBody.\n\n"
        "Signed-off-by: Keith Curtis\n"
        "Signed-off-by: Keith Curtis <keithcu@gmail.com>\n"
    )
    assert _rule_ids(check_commit_message(dup_sob)) == ["signed-off-by"]


def test_cli_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Keith Curtis")
    git(repo, "config", "user.email", "keithcu@gmail.com")

    test_file = repo / "sc" / "qa" / "unit" / "ucalc_pythoncompute.cxx"
    test_file.parent.mkdir(parents=True)
    baseline = "void testOk()\n{\n    CPPUNIT_ASSERT_EQUAL(1, 1);\n}\n"
    test_file.write_text(baseline, encoding="utf-8")
    git(repo, "add", ".")
    git(
        repo,
        "commit",
        "-m",
        "sc: baseline\n\nChange-Id: Iabcdef0123456789abcdef0123456789abcdef01\nSigned-off-by: Keith Curtis",
    )

    # Introduce violation in tracked file and untracked file.
    test_file.write_text(
        baseline + "void testBad()\n{\n    CPPUNIT_ASSERT(a == b);\n}\n",
        encoding="utf-8",
    )
    untracked_hdr = repo / "sc" / "inc" / "bad.hxx"
    untracked_hdr.parent.mkdir(parents=True)
    untracked_hdr.write_text("#include <config_features.h>\n", encoding="utf-8")

    rc = main(["--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "sc/qa/unit/ucalc_pythoncompute.cxx:7: [cppunitassertequals]" in out
    assert "sc/inc/bad.hxx:1: [config-features-in-header]" in out

    # Revert violation and delete untracked header -> clean exit 0.
    test_file.write_text(baseline, encoding="utf-8")
    untracked_hdr.unlink()
    assert main(["--repo", str(repo)]) == 0
    capsys.readouterr()

    # Commit message check with --for-push.
    msg_file = tmp_path / "msg.txt"
    msg_file.write_text("sc: short\n\nSigned-off-by: Keith Curtis\n", encoding="utf-8")
    rc_msg = main(["--commit-msg", str(msg_file), "--for-push"])
    assert rc_msg == 1
    assert "Change-Id" in capsys.readouterr().out

    # Read diff from stdin via --diff-file -.
    sample_diff = (
        "diff --git a/sc/qa/unit/ucalc.cxx b/sc/qa/unit/ucalc.cxx\n"
        "--- a/sc/qa/unit/ucalc.cxx\n"
        "+++ b/sc/qa/unit/ucalc.cxx\n"
        "@@ -1 +1 @@\n"
        "-// ok\n"
        "+// --- bad banner ---\n"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(sample_diff))
    rc_stdin = main(["--diff-file", "-"])
    assert rc_stdin == 1
    assert "[comment-banner]" in capsys.readouterr().out
