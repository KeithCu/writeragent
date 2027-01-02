#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every MCP tool, one at a time, while the user is in the middle of a word.

Each call in ``mcp_typing_check_cases`` runs in a real LibreOffice in up to
four ways. In all of them the user types half a word, the tool runs, and the
user types on:

- ``cursor``: the user types in the document the tool works on.
- ``selection``: the same, with a word selected that the user types over.
- ``cells``: the same with a block of cells selected (Calc only).
- ``background``: the tool works on a document behind the user's.

First the call runs alone, in a document that already holds the user's word.
Afterwards the document must look exactly the same when the user typed the word
around the call, and the user's own document must be untouched by a call for
another one. Linux only, run by hand: ``make mcp-typing-check``.
"""

from __future__ import annotations

import argparse
from collections import Counter
import difflib
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Sequence
import zlib

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.live_fuzz import (  # noqa: E402
    capture_screenshot,
    format_missing_tools_message,
    isolated_env,
    missing_tools,
    prepare_isolated_profile,
    start_openbox,
    stop_process,
    xvfb_reexec_argv,
)
from scripts.lo_paths import find_lo_python  # noqa: E402
from scripts.mcp_live_fuzz import (  # noqa: E402
    McpClient,
    Office,
    _activate,
    _active_window_name,
    _disable_capital_at_start_sentence,
    _free_port,
    _wait_until,
    _write_mcp_config,
    _xdotool,
)
from scripts.mcp_typing_check_cases import BEFORE, EDITS, FIXTURE, KEEPS, KNOWN, LEFT_OUT, Call  # noqa: E402

DEFAULT_OUT_DIR = Path("build/mcp-typing-check")
KINDS = ("writer", "calc", "draw", "impress")
EXTENSIONS = {"writer": ".odt", "calc": ".ods", "draw": ".odg", "impress": ".odp"}
MODES = ("cursor", "selection", "cells", "background")
CALL_LIMIT_SEC = 30.0
# The user's word: before the call, while it runs, and after its answer. No
# AutoCorrect entry or completion knows it.
WORD = ("qxu", "zkwvjq", "xzu")
OLD_WORD = "oldword"
# These work at the user's cursor and have no other place to go. The rest of the
# document must be right, and the user's word whole, but their object can be
# before or behind the word.
AT_CURSOR = {("writer", tool) for tool in ("bookmark_create", "table_insert", "form_create_control", "form_create", "math_run_symbolic")}


def write_png(path: Path) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = (b"\0" + b"\x50\x90\x20" * 20) * 20
    head = struct.pack(">IIBBBBB", 20, 20, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _is_ok(answer: dict[str, Any]) -> bool:
    # A picture comes back without a status.
    return answer.get("status", "ok") == "ok"


def _tags(xml: str) -> Counter[str]:
    # A mark on a selection has a start and an end, a mark at the cursor is one element.
    # A table can leave an empty paragraph before or behind it, a field a space.
    tags = re.findall(r"<([\w:-]+)", xml)
    return Counter(tag.removesuffix("-start") for tag in tags if tag not in ("text:p", "text:s") and not tag.endswith("-end"))


def _lines(xml: str) -> str:
    xml = re.sub(r"<office:binary-data>.*?</office:binary-data>|<draw:object>.*?</draw:object>", "", xml, flags=re.S)
    return re.sub(r"<[^>]*>", "", re.sub(r"</text:[ph]>", "\n", xml))


def compare(expected: str, got: str, *, loose: bool = False) -> str:
    """The first differences between two documents, or an empty string."""
    if loose:
        word = "".join(WORD)
        exp_text = _lines(expected)
        got_text = _lines(got)
        if got_text.count(word) != 1:
            return "the user's word is not in it once"
        if "".join(exp_text.replace(word, "").split()) != "".join(got_text.replace(word, "").split()):
            return "other text differs"
        exp_tags, got_tags = _tags(expected), _tags(got)
        parts = [label % dict(diff) for label, diff in (("missing %s", exp_tags - got_tags), ("extra %s", got_tags - exp_tags)) if diff]
        if parts:
            return "other elements: " + ", ".join(parts)
        return ""
    if expected == got:
        return ""
    lines = difflib.unified_diff(expected.split("<"), got.split("<"), lineterm="", n=0)
    changes = [line[:160].rstrip() for line in lines if line[0] in "+-" and line[:3] not in ("+++", "---")]
    return " ".join(changes[:6])


def known_reason(kind: str, tool: str, problem: str, args: dict[str, Any]) -> str | None:
    """The KNOWN reason for *problem*, or None if KNOWN does not cover it."""
    mode, _sep, what = problem.partition(": ")
    # Only Calc's Undo and Redo are known to change the document in front, and
    # no KNOWN reason is about a tool that answers with an error.
    if what.startswith("answered ") or (mode.endswith("the user's document") and kind != "calc"):
        return None
    key = (kind, tool, mode.partition(",")[0])
    for (known_kind, known_tool, known_mode, *match), reason in KNOWN.items():
        if (known_kind, known_tool, known_mode) == key and all(args.get(name) == value for name, value in (match[0] if match else ())):
            return reason
    return None


class Checker:
    def __init__(self, office: Office, env: dict[str, str], kind: str, out_dir: Path) -> None:
        self.office = office
        self.env = env
        self.kind = kind
        self.out_dir = out_dir
        self.fixture = str(out_dir / ("fixture" + EXTENSIONS[kind]))
        self.names: dict[str, str] = {}
        self.untouched = ""
        self.serial = 0
        self.refused: list[str] = []

    def uno(self, op: str, **args: Any) -> dict[str, Any]:
        assert self.office.uno is not None
        reply = self.office.uno.request({"op": op, **args}, timeout=CALL_LIMIT_SEC)
        if not reply.get("ok"):
            raise RuntimeError("%s failed: %s" % (op, reply.get("error")))
        return reply

    def connect(self) -> None:
        self.client = McpClient("http://127.0.0.1:%d" % self.office.port)
        self.client.initialize(CALL_LIMIT_SEC)

    def call(self, call: Call, uid: str) -> dict[str, Any]:
        tool, args = call
        text = json.dumps({**args, "document_url": uid})
        for name, value in self.names.items():
            text = text.replace(name, value)
        answer, _elapsed = self.client.call(tool, json.loads(text), document_url=None, timeout=CALL_LIMIT_SEC)
        return answer

    def build_fixture(self) -> list[str]:
        """Make the fixture with the tools themselves. Returns the tools nobody checks."""
        png = self.out_dir / "picture.png"
        temp_png = Path(tempfile.gettempdir()) / ("mcp-typing-check-%s.png" % self.kind)
        write_png(png)
        write_png(temp_png)
        self.names = {"@OUT@": str(self.out_dir), "@PNG@": str(png), "@TEMP_PNG@": str(temp_png), "@EXT@": EXTENSIONS[self.kind]}
        uid = self.uno("new_fixture", kind=self.kind)["uid"]
        for call in FIXTURE[self.kind]:
            answer = self.call(call, uid)
            if not _is_ok(answer):
                raise RuntimeError("fixture: %s answered %s" % (call[0], answer))
        # Loading gives some objects a new name, so ask for the names in a copy.
        self.uno("save_fixture", path=self.fixture)
        self.uno("close_all")
        uid = self.open("names", "", "")
        for mark, tool, key in (("@IMAGE@", "image_list", "images"), ("@TABLE@", "table_list", "tables"), ("@COMMENT@", "comment_list", "comments")):
            names = [row["name"] for row in self.call((tool, {}), uid).get(key, []) if row["name"]]
            if names:
                self.names[mark] = names[0]
        listed = self.client.list_tools(CALL_LIMIT_SEC)
        self.uno("close_all")
        known = {tool for tool, _args in EDITS[self.kind] + KEEPS[self.kind]} | {name.removeprefix(self.kind + ":") for name in LEFT_OUT}
        return sorted(set(listed) - known)

    def open(self, doc_id: str, text: str, select: str) -> str:
        self.serial += 1
        title = "WACheck-%d-%s" % (self.serial, doc_id)
        uid = self.uno("open_case", id=doc_id, path=self.fixture, title=title, text=text, select=select)["uid"]
        if not _wait_until(lambda: _active_window_name(self.env) == title, 1.0):
            _activate(self.env, title)
            if not _wait_until(lambda: _active_window_name(self.env) == title, 3.0):
                raise RuntimeError("window %s did not come to the front" % title)
        return uid

    def xml(self, doc_id: str) -> str:
        return self.uno("xml", id=doc_id, path=str(self.out_dir / "dump.xml"))["xml"]

    def type(self, text: str) -> None:
        _xdotool(self.env, "type", "--delay", "25", text)

    def key(self, *keys: str) -> None:
        _xdotool(self.env, "key", *keys)

    def alone(self, call: Call | None) -> tuple[dict[str, Any], str]:
        """The answer and the document when nobody types around the call."""
        uid = self.open("alone", "".join(WORD), "")
        answer: dict[str, Any] = {"status": "ok"}
        if call is not None:
            for first in BEFORE[self.kind].get(call[0], []):
                self.call(first, uid)
            answer = self.call(call, uid)
        # Pictures and formulas get their size a moment after the answer.
        time.sleep(0.5)
        got = self.xml("alone")
        self.uno("close_all")
        return answer, got

    def while_typing(self, call: Call | None, mode: str) -> tuple[dict[str, Any], str, str]:
        """The answer, the document of the call, and the user's document."""
        uid = self.open("behind", "".join(WORD), "") if mode == "background" else ""
        select = {"selection": "text", "cells": "cells"}.get(mode, "")
        head, middle, tail = WORD
        # LibreOffice gives typed text in an empty shape a style that text set
        # over UNO doesn't get, so there the word has begun already.
        shape = self.kind in ("draw", "impress")
        user_uid = self.open("user", OLD_WORD if select == "text" else head if shape else "", select)
        if shape or (self.kind == "calc" and select == "text"):
            self.key("F2")
        if select == "text" and self.kind != "writer":
            self.key("shift+Home")
        if select:
            # The first letter ends the selection, so all of the word comes after the call.
            head, middle, tail = "", "", "".join(WORD)
        elif not shape:
            self.type(head)
        time.sleep(0.15)
        typing = threading.Thread(target=self.type, args=(middle,))
        answer: dict[str, Any] = {"status": "ok"}
        first_calls = BEFORE[self.kind].get(call[0], []) if call else []
        # An edit by the user between the agent's own two calls would rightly stop its Undo.
        during = bool(middle) and not first_calls
        if during:
            typing.start()
        if call is not None:
            for first in first_calls:
                self.call(first, uid or user_uid)
            answer = self.call(call, uid or user_uid)
        if during:
            typing.join()
        elif middle:
            self.type(middle)
        time.sleep(0.1)
        self.type(tail)
        time.sleep(0.15)
        self.key("Return" if self.kind == "calc" else "Escape")
        time.sleep(0.1)
        user_xml = self.xml("user")
        call_xml = self.xml("behind") if uid else user_xml
        return answer, call_xml, user_xml

    def check(self, call: Call, modes: Sequence[str]) -> list[str]:
        """The problems of one call, one line for each way it went wrong."""
        self.refused = []
        tool = call[0]
        answer, expected = self.alone(call)
        if not _is_ok(answer):
            return ["alone: answered %s" % json.dumps(answer)[:300]]
        if (call in EDITS[self.kind]) != (expected != self.untouched):
            return ["alone: %s" % (compare(self.untouched, expected) or "changed nothing")]
        problems: list[str] = []
        for mode in modes:
            if mode == "cells" and tool in ("insert_structure", "delete_structure"):
                # Nothing is typed yet, so the word rightly goes to the same address, not to the moved cell.
                continue
            answer, got, user_xml = self.while_typing(call, mode)
            # A refusal is a proper answer as long as nothing changed.
            refused = answer.get("code") == "USER_IS_TYPING"
            if refused:
                self.refused.append(mode)
            if not _is_ok(answer) and not refused:
                problems.append("%s: answered %s" % (mode, json.dumps(answer)[:300]))
            want = self.untouched if refused else expected
            undo_refused = refused and tool in BEFORE[self.kind]
            if undo_refused:
                # The agent's edit before it stays, so only the user's word can be checked.
                want = got
            # In the background nobody types in the call's document, and a
            # refused call inserted nothing, so both must match exactly.
            loose = (self.kind, tool) in AT_CURSOR and mode != "background" and not refused
            change = compare(want, got, loose=loose or undo_refused)
            if change:
                problems.append("%s: %s" % (mode, change))
            if mode == "background":
                change = compare(self.untouched, user_xml)
                if change:
                    problems.append("background, the user's document: %s" % change)
            if problems and problems[-1].startswith(mode):
                capture_screenshot(self.out_dir / ("%s-%s.png" % (tool, mode)))
            self.uno("close_all")
        return problems


def _run_kind(args: argparse.Namespace) -> int:
    kind = args.kind
    out_dir = Path(args.out_dir).resolve()
    home_dir = out_dir / "home"
    env = isolated_env(home_dir)
    env["LANG"] = env["LC_ALL"] = "en_US.UTF-8"
    # Opening a document over UNO asks for the clipboard outside the main thread.
    # GTK then sometimes waits 30 seconds for an answer; the plain X11 backend doesn't.
    env["SAL_USE_VCLPLUGIN"] = "gen"
    modes = [mode for mode in MODES if args.mode in ("", mode) and (kind == "calc" or mode != "cells")]
    calls = [call for call in EDITS[kind] + KEEPS[kind] if not args.tool or call[0] in args.tool.split(",")]
    wm = start_openbox(env)
    office = Office(env=env, home_dir=home_dir, lo_python=args.lo_python, port=args.port, out_dir=out_dir)
    checker = Checker(office, env, kind, out_dir)
    failed = 0

    def start() -> None:
        office.start()
        # Opening a document while the start-up window is still coming up can freeze LibreOffice.
        _wait_until(lambda: bool(_active_window_name(env)), 30.0)
        time.sleep(1.0)
        checker.connect()

    try:
        start()
        for tool in checker.build_fixture():
            failed += 1
            print("FAIL %s %s: listed by MCP, but in no table of mcp_typing_check_cases.py" % (kind, tool), flush=True)
        checker.untouched = checker.alone(None)[1]
        for call in calls:
            began = time.monotonic()
            tool = call[0]
            try:
                problems = checker.check(call, modes)
            except Exception as exc:
                problems = ["%s: %s" % (type(exc).__name__, exc)]
                capture_screenshot(out_dir / ("%s-stopped.png" % tool))
                start()
            reasons = [known_reason(kind, tool, problem, call[1]) for problem in problems]
            word = "FAIL" if None in reasons else "known" if problems else "ok"
            failed += word == "FAIL"
            if word == "known":
                problems.insert(0, " / ".join(sorted(set(filter(None, reasons)))))
            line = "%s %s %s (%.1fs)" % (word, kind, tool, time.monotonic() - began)
            if checker.refused:
                line += " refused: " + ", ".join(checker.refused)
            print("\n    ".join([line, json.dumps(call[1])[:200], *problems] if problems else [line]), flush=True)
    finally:
        office.stop()
        stop_process(wm)
    print("mcp-typing-check %s: %d calls, %d failed" % (kind, len(calls), failed), flush=True)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Every MCP tool while the user types, in a real LibreOffice.")
    parser.add_argument("--app", default="", choices=("", *KINDS), help="Only this kind of document (default: all four at once)")
    parser.add_argument("--tool", default="", help="Only these tools, with commas between them")
    parser.add_argument("--mode", default="", choices=("", *MODES), help="Only this way")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--lo-python", default="", help="LibreOffice Python interpreter path")
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--kind", default="", help=argparse.SUPPRESS)
    parser.add_argument("--in-xvfb", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.in_xvfb:
        return _run_kind(args)
    kinds = [args.app] if args.app else list(KINDS)
    if args.mode == "cells" and args.app != "calc":
        parser.error("--mode cells requires --app calc")
    if args.tool:
        known_tools = {tool for kind in kinds for tool, _args in EDITS[kind] + KEEPS[kind]}
        unknown = [name for name in args.tool.split(",") if name not in known_tools]
        if unknown:
            parser.error("unknown tool(s) for %s: %s" % (", ".join(kinds), ", ".join(unknown)))
    if sys.platform != "linux":
        print("mcp-typing-check: Linux only", file=sys.stderr)
        return 1
    missing = missing_tools()
    if missing:
        print(format_missing_tools_message("mcp-typing-check", missing), file=sys.stderr)
        return 1
    lo_python = args.lo_python or str(find_lo_python() or "")
    if not lo_python:
        print("mcp-typing-check: LibreOffice Python not found", file=sys.stderr)
        return 1

    runs = []
    for kind in kinds:
        out_dir = Path(args.out_dir).resolve() / kind
        out_dir.mkdir(parents=True, exist_ok=True)
        profile = prepare_isolated_profile(out_dir / "home", REPO_ROOT)
        port = _free_port()
        # The formula tools need SymPy, which the repo's own venv has.
        _write_mcp_config(profile, port, **{"scripting.python_venv_path": sys.prefix})
        _disable_capital_at_start_sentence(profile)
        extra = ["--kind", kind, "--port", str(port), "--out-dir", str(out_dir), "--lo-python", lo_python]
        extra += ["--tool", args.tool, "--mode", args.mode]
        runs.append(subprocess.Popen(xvfb_reexec_argv(Path(__file__), extra), cwd=str(REPO_ROOT)))
    codes = [run.wait() for run in runs]
    return 1 if any(codes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
