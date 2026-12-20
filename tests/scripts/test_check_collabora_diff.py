# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit and CLI tests for scripts/check_collabora_diff.py."""

from __future__ import annotations

import io
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.check_collabora_diff import (
    AddedLine,
    DiffHunk,
    Finding,
    check_added_lines,
    check_commit_message,
    check_unused_static_helpers,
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
        'if (s.startsWith(u"#BUSY!"_ustr))',
        'if (s.equalsAscii("#VALUE!"))',
        'if (pStr->equals("#N/A"))',
        'if (s.endsWith("#DISABLED"))',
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
        "engine/sc/source/ui/view/CellPrimitiveBuilder.cxx",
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

    # TODO: line requires WIP: prefix.
    todo_no_wip = "sc: add helper\n\nBody.\n\nTODO: handle errors\n"
    assert _rule_ids(check_commit_message(todo_no_wip)) == ["wip-todo-mismatch"]
    todo_with_wip = "WIP: sc: add helper\n\nBody.\n\nTODO: handle errors\n"
    assert check_commit_message(todo_with_wip) == []

    # AI trailers and body meta leaks.
    for trailer in ("Assisted-by: Claude", "Generated-by: Codex"):
        msg = f"sc: x\n\nBody.\n\n{trailer}\n"
        assert _rule_ids(check_commit_message(msg)) == ["forbidden-trailer"]
    for body_line in (
        "Generated with Claude.",
        "Built with Cursor IDE.",
        "Addressed comment from patch set 3.",
        "Fixed after PS2 review.",
    ):
        msg = f"sc: x\n\n{body_line}\n"
        assert _rule_ids(check_commit_message(msg)) == ["commit-meta-leak"]

    # Normal LibreOffice cursor prose is not flagged as an AI tool mention.
    cursor_prose = "sc: show cell cursor reason\n\nCursor cell only, not a selection.\n"
    assert check_commit_message(cursor_prose) == []

    # Subject must carry an area prefix (after optional WIP:).
    for bad_subject in (
        "fix spill recalc",
        "WIP: fix spill recalc",
        "fix a crash when rendering the chart: fallback path",
    ):
        assert _rule_ids(check_commit_message(f"{bad_subject}\n\nBody.\n")) == [
            "commit-subject-prefix"
        ]
    for good_subject in (
        "sc: fix spill",
        "WIP: sc: fix spill",
        "sc/pythoncompute: add helper",
        "scaddins, desktop, kit, browser: show reason",
        "WIP: scaddins, sc, wsd: run init script",
        "WIP: sw HTML import: turn MathML into Math objects",
        "slide sorter: rename section",
        'Revert "sc: fix spill"',
    ):
        assert check_commit_message(f"{good_subject}\n\nBody.\n") == []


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

    # Revert violation and delete untracked header; untracked STATUS.md stays clean -> exit 0.
    test_file.write_text(baseline, encoding="utf-8")
    untracked_hdr.unlink()
    (repo / "STATUS.md").write_text("STATUS: UNBUILT\n", encoding="utf-8")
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


def test_redundant_virtual_override() -> None:
    path = "sc/inc/foo.hxx"
    assert _rule_ids(_check_lines(path, "    virtual void f() override;")) == [
        "redundant-virtual-override"
    ]
    assert _rule_ids(_check_lines(path, "    virtual ~Foo() final;")) == [
        "redundant-virtual-override"
    ]
    wrapped = _check_lines(
        path,
        "    virtual void foo(",
        "        int x) override;",
    )
    assert [(f.line, f.rule_id) for f in wrapped] == [(1, "redundant-virtual-override")]

    for line in (
        "    void f() override;",
        "    virtual void f() = 0;",
        "class Foo final : public virtual Bar { void g() override; };",
    ):
        assert _check_lines(path, line) == []


@pytest.mark.parametrize(
    "line",
    [
        "auto n = (int)x;",
        "double r = (double)n / m;",
        "auto s = (sal_Int32)v;",
        "void* q = (const void*)p;",
        "auto* pCell = (const ScFormulaCell*)pBase;",
        "n = (int)~0;",
        "return (unsigned long)v;",
    ],
)
def test_c_style_cast_flags_violations(line: str) -> None:
    assert _rule_ids(_check_lines("sc/source/core/foo.cxx", line)) == ["c-style-cast"]


@pytest.mark.parametrize(
    "line",
    [
        "(void)unused;",
        "auto n = static_cast<int>(x);",
        "void foo(int) const;",
        "size_t n = sizeof(int);",
        "std::function<void(int)> f;",
        "typedef void (*Fn)(int);",
        "catch (const Foo*)",
        "#define X(a) ((int)(a))",
    ],
)
def test_c_style_cast_allows_valid_code(line: str) -> None:
    assert _check_lines("sc/source/core/foo.cxx", line) == []


def test_no_grfilter_format_dontknow_and_detect_full_scan() -> None:
    prod_path = "scaddins/source/pythoncompute/bridge.cxx"
    assert _rule_ids(
        _check_lines(prod_path, "aFilter.ImportGraphic(aGfx, aStream, GRFILTER_FORMAT_DONTKNOW);")
    ) == ["no-grfilter-format-dontknow"]
    assert (
        _check_lines(
            "scaddins/qa/pythoncompute.cxx",
            "aFilter.ImportGraphic(aGfx, aStream, GRFILTER_FORMAT_DONTKNOW);",
        )
        == []
    )
    assert _check_lines(prod_path, "// GRFILTER_FORMAT_DONTKNOW") == []

    assert _rule_ids(_check_lines(prod_path, "aDescriptor.Detect(true);")) == [
        "no-detect-full-scan"
    ]
    assert _check_lines(prod_path, "aDescriptor.Detect(false);") == []
    assert _check_lines("sc/source/ui/view/tabview.cxx", "aDescriptor.Detect(true);") == []


def test_no_poco_in_core() -> None:
    for path in (
        "sc/source/core/foo.cxx",
        "engine/tools/source/foo.cxx",
        "scaddins/source/pythoncompute/bridge.cxx",
    ):
        assert _rule_ids(_check_lines(path, "#include <Poco/URI.h>")) == ["no-poco-in-core"]
        assert _rule_ids(_check_lines(path, '#include "Poco/JSON/Object.h"')) == [
            "no-poco-in-core"
        ]
        assert _rule_ids(_check_lines(path, "Poco::URI aUri(s);")) == ["no-poco-in-core"]

    for path in ("wsd/DocumentBroker.cpp", "kit/Kit.cpp", "net/Socket.cpp", "tools/Config.cpp"):
        assert _check_lines(path, "#include <Poco/URI.h>", "Poco::URI aUri(s);") == []


def test_no_svx_sc_in_addin_and_no_timer_in_addin() -> None:
    addin_path = "scaddins/source/pythoncompute/bridge.cxx"
    for line in (
        "#include <svx/svdograf.hxx>",
        '#include "sc/inc/document.hxx"',
        "SdrGrafObj aObj;",
    ):
        assert _rule_ids(_check_lines(addin_path, line)) == ["no-svx-sc-in-addin"]

    for line in ("#include <vcl/timer.hxx>", "Idle m_aIdle;"):
        assert _rule_ids(_check_lines(addin_path, line)) == ["no-timer-in-addin"]

    assert (
        _check_lines(
            "sc/source/ui/docshell/docsh.cxx",
            "#include <svx/svdograf.hxx>",
            "SdrGrafObj aObj;",
            "#include <vcl/timer.hxx>",
            "Idle m_aIdle;",
        )
        == []
    )


def test_new_file_license_header() -> None:
    def _new_file_diff(path: str, *lines: str) -> str:
        body = "\n".join(f"+{line}" for line in lines)
        return (
            f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n"
            f"{body}\n"
        )

    missing_mpl = _new_file_diff("sc/source/core/new.cxx", "int x = 1;")
    assert _rule_ids(check_added_lines(parse_unified_diff(missing_mpl))) == [
        "new-file-license-header"
    ]

    gpl_diff = _new_file_diff(
        "sc/source/core/new.cxx",
        "// SPDX-License-Identifier: GPL-3.0-or-later",
        "int x = 1;",
    )
    assert _rule_ids(check_added_lines(parse_unified_diff(gpl_diff))) == [
        "new-file-license-header"
    ]

    no_fill_col = _new_file_diff(
        "sc/source/core/new.cxx",
        "/* SPDX-License-Identifier: MPL-2.0 */",
        "/* This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0. */",
    )
    assert _rule_ids(check_added_lines(parse_unified_diff(no_fill_col))) == [
        "new-file-license-header"
    ]

    good_core = _new_file_diff(
        "sc/source/core/new.cxx",
        "/* -*- Mode: C++; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4; fill-column: 100 -*- */",
        "/*",
        " * This file is part of the LibreOffice project.",
        " *",
        " * This Source Code Form is subject to the terms of the Mozilla Public",
        " * License, v. 2.0. If a copy of the MPL was not distributed with this",
        " * file, You can obtain one at http://mozilla.org/MPL/2.0/.",
        " */",
    )
    assert check_added_lines(parse_unified_diff(good_core)) == []

    good_online = _new_file_diff(
        "wsd/Foo.cpp",
        "/* This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0. */",
    )
    assert check_added_lines(parse_unified_diff(good_online)) == []

    modified_existing = (
        "diff --git a/sc/source/core/foo.cxx b/sc/source/core/foo.cxx\n"
        "--- a/sc/source/core/foo.cxx\n"
        "+++ b/sc/source/core/foo.cxx\n"
        "@@ -1,0 +1,1 @@\n"
        "+int x = 1;\n"
    )
    assert check_added_lines(parse_unified_diff(modified_existing)) == []


def test_test_block_doc_comment() -> None:
    test_path = "sc/qa/unit/ucalc_pythoncompute.cxx"
    single = _check_lines(
        test_path,
        "/** Single-line doc. */",
        "CPPUNIT_TEST_FIXTURE(Test, testOne)",
    )
    assert [(f.line, f.rule_id) for f in single] == [(1, "test-block-doc-comment")]

    multi = _check_lines(
        test_path,
        "/**",
        " * Multi-line doc.",
        " */",
        "CPPUNIT_TEST_FIXTURE(Test, testTwo)",
    )
    assert [(f.line, f.rule_id) for f in multi] == [(1, "test-block-doc-comment")]

    assert (
        _check_lines(
            test_path,
            "// Plain comment.",
            "CPPUNIT_TEST_FIXTURE(Test, testThree)",
            "/** Helper doc. */",
            "void helper() {}",
        )
        == []
    )


def test_history_or_model_comment() -> None:
    path = "sc/source/core/foo.cxx"
    for line in (
        "// Bugfix: guard null pointer.",
        "// This used to crash on empty sheets.",
        "// Previously, we skipped this check.",
        "// Fixed in patch set 3.",
        "// Claude suggested this guard.",
        "// Opus review asked for this.",
    ):
        assert _rule_ids(_check_lines(path, line)) == ["history-or-model-comment"]

    for line in (
        "// Buffer used to hold PNG bytes.",
        "// Reuse previously decoded bitmap.",
        "// Support audio/opus codec.",
    ):
        assert _check_lines(path, line) == []


def test_forbidden_scratch_file() -> None:
    for path in (
        "coolkitconfig.xcu",
        "diff.txt",
        "diff2.txt",
        "gerrit-commit-tree.sh",
        "STATUS.md",
        "PLAN.md",
    ):
        diff = (
            f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{path}\n"
            "@@ -0,0 +1,1 @@\n"
            "+scratch\n"
        )
        assert _rule_ids(check_added_lines(parse_unified_diff(diff))) == [
            "forbidden-scratch-file"
        ]

    untracked_hunk = DiffHunk(
        path="STATUS.md",
        lines=(AddedLine(line_no=1, text="STATUS: UNBUILT"),),
        is_new_file=True,
        is_untracked=True,
    )
    assert check_added_lines([untracked_hunk]) == []


def test_no_new_formula_error() -> None:
    for path in ("include/formula/errorcodes.hxx", "engine/include/formula/errorcodes.hxx"):
        assert _rule_ids(_check_lines(path, "    FooError = 1002,")) == ["no-new-formula-error"]
        assert _rule_ids(_check_lines(path, "    Bar = 0x400,")) == ["no-new-formula-error"]
        assert _check_lines(path, "    // FooError = 1002,") == []
    assert _check_lines("sc/inc/foo.hxx", "    FooError = 1002,") == []


def test_comment_double_space() -> None:
    path = "sc/source/core/foo.cxx"
    assert _rule_ids(_check_lines(path, "// First sentence.  Second sentence.")) == [
        "comment-double-space"
    ]
    assert _rule_ids(_check_lines(path, "/* Wait?  Really! */")) == ["comment-double-space"]
    assert _rule_ids(_check_lines(path, "int x = 1; // One.  Two.")) == ["comment-double-space"]
    for line in (
        "// First sentence. Second sentence.",
        "// Wait...  more",
        "// SPDX-License-Identifier: MPL-2.0.  Note.",
    ):
        assert _check_lines(path, line) == []


def test_test_wall_clock_sleep() -> None:
    test_path = "sc/qa/unit/ucalc_pythoncompute.cxx"
    for line in (
        "std::this_thread::sleep_for(std::chrono::milliseconds(50));",
        "std::this_thread::sleep_until(deadline);",
        "osl::Thread::wait(tv);",
        "usleep(1000);",
    ):
        assert _rule_ids(_check_lines(test_path, line)) == ["test-wall-clock-sleep"]
    assert (
        _check_lines(
            "sc/source/core/foo.cxx",
            "std::this_thread::sleep_for(std::chrono::milliseconds(50));",
        )
        == []
    )
    assert _check_lines(test_path, "// usleep(1000);") == []


def test_test_querystate_bypass() -> None:
    test_path = "sc/qa/unit/tiledrendering/ImageCellTest.cxx"
    for line in (
        "rBindings.QueryState(SID_FOO, pItem);",
        "rBindings.QueryState(nSlot, pState);",
    ):
        assert _rule_ids(_check_lines(test_path, line)) == ["test-querystate-bypass"]
    for line in (
        "// rBindings.QueryState(SID_FOO, pItem);",
        "rBindings.QueryState(SID_TABLE_CELL, pState);",
        "rBindings.QueryState(SID_LANGUAGE_STATUS, pState);",
        "rBindings.QueryState(SID_STATUS_SUM, pState);",
    ):
        assert _check_lines(test_path, line) == []
    assert (
        _check_lines("sc/source/ui/view/tabview.cxx", "rBindings.QueryState(SID_FOO, pItem);")
        == []
    )


def test_json_literal_in_prod() -> None:
    for path in ("sc/source/core/foo.cxx", "scaddins/source/pythoncompute/bridge.cxx"):
        assert _rule_ids(_check_lines(path, 'const char* j = R"({"status": "ok"})";')) == [
            "json-literal-in-prod"
        ]
        assert _rule_ids(_check_lines(path, r'const char* j = "{\"key\": 1}";')) == [
            "json-literal-in-prod"
        ]
        assert (
            _check_lines(
                path,
                r'const OString s = "{ \"ToPoint\": { \"type\": \"string\", \"value\": \"A2\" } }";',
            )
            == []
        )
    for path in ("wsd/DocumentBroker.cpp", "kit/Kit.cpp"):
        assert _check_lines(path, 'const char* j = R"({"status": "ok"})";') == []


def test_unused_static_helper(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Keith Curtis")
    git(repo, "config", "user.email", "keithcu@gmail.com")

    cxx_path = repo / "sc" / "source" / "core" / "foo.cxx"
    cxx_path.parent.mkdir(parents=True)
    cxx_path.write_text("int entry() { return 0; }\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "sc: base")

    added_content = (
        "static void unusedHelper(int x)\n"
        "{\n"
        "    (void)x;\n"
        "}\n"
        "static void usedHelper(int x)\n"
        "{\n"
        "    (void)x;\n"
        "}\n"
        "[[maybe_unused]] static void suppressed()\n"
        "{\n"
        "}\n"
        'static const OUString sName("x");\n'
        "int entry()\n"
        "{\n"
        "    static Foo local(1);\n"
        "    usedHelper(1);\n"
        "    return 0;\n"
        "}\n"
    )
    cxx_path.write_text(added_content, encoding="utf-8")
    hunk = DiffHunk(
        path="sc/source/core/foo.cxx",
        lines=tuple(
            AddedLine(line_no=idx, text=line)
            for idx, line in enumerate(added_content.splitlines(), start=1)
        ),
    )
    hdr_hunk = DiffHunk(
        path="sc/inc/foo.hxx",
        lines=(AddedLine(line_no=1, text="static void hdrHelper() {}"),),
    )
    findings = check_unused_static_helpers([hunk, hdr_hunk], repo)
    assert [(f.path, f.line, f.rule_id) for f in findings] == [
        ("sc/source/core/foo.cxx", 1, "unused-static-helper")
    ]

    rc = main(["--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "sc/source/core/foo.cxx:1: [unused-static-helper]" in out

    # Commit the unused helper with a bad trailer, then remove it in HEAD so
    # --range must inspect the range's end revision rather than the working tree or HEAD.
    git(repo, "add", ".")
    git(repo, "commit", "-m", "sc: add helper\n\nBody.\n\nCo-Authored-By: Helper <h@e.com>")
    bad_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()

    cxx_path.write_text("int entry() { return 0; }\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "sc: remove unused helper")

    rc_range_no_msg = main(
        ["--repo", str(repo), "--range", f"{bad_sha}~1..{bad_sha}", "--no-commit-check"]
    )
    out_range_no_msg = capsys.readouterr().out
    assert rc_range_no_msg == 1
    assert "sc/source/core/foo.cxx:1: [unused-static-helper]" in out_range_no_msg
    assert "[forbidden-trailer]" not in out_range_no_msg

    rc_range_with_msg = main(["--repo", str(repo), "--range", f"{bad_sha}~1..{bad_sha}"])
    out_range_with_msg = capsys.readouterr().out
    assert rc_range_with_msg == 1
    assert "sc/source/core/foo.cxx:1: [unused-static-helper]" in out_range_with_msg
    assert "[forbidden-trailer]" in out_range_with_msg
