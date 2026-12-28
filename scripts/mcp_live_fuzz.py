#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Several MCP agents and a typing user in a real LibreOffice.

Starts an isolated virtual X11 display and HOME, turns MCP on in that
profile, and drives Writer and Calc from outside: agents over HTTP, the
user with xdotool, and a UNO pipe only to make and read documents.

Linux only. Not part of ``make test``, PR CI, or the nightly run.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Sequence
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.live_fuzz import (  # noqa: E402
    format_missing_tools_message,
    isolated_env,
    missing_tools,
    office_pids_for_home,
    prepare_isolated_profile,
    profile_dir,
    read_debug_log_since,
    save_failure_artifact,
    start_openbox,
    stop_home_office,
    stop_process,
    xvfb_reexec_argv,
)
from scripts.lo_paths import build_child_env, find, find_lo_python  # noqa: E402

DEFAULT_OUT_DIR = Path("build/mcp-live-fuzz")
DEFAULT_MINUTES = 5.0
DEFAULT_REPLAY_TRIES = 10
SESSION_SEC = 8.0
CALL_LIMIT_SEC = 8.0
PING_LIMIT_SEC = 3.0
UNDO_START_SKIP = 95
XDOTOOL_TIMEOUT_SEC = 5.0
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def _occurrences(text: str, name: str) -> int:
    """Count *name* as a whole token so ``b17q`` does not match inside ``b17qx``."""
    if not name:
        return 0
    count = 0
    start = 0
    while True:
        idx = text.find(name, start)
        if idx < 0:
            return count
        before = text[idx - 1] if idx else ""
        after = text[idx + len(name)] if idx + len(name) < len(text) else ""
        if (not before.isalnum()) and (not after.isalnum()):
            count += 1
        start = idx + 1


def check_session(record: dict[str, Any]) -> list[str]:
    """Return the problems in one session record. Empty means the session passed."""
    problems: list[str] = []
    docs = {doc["id"]: doc for doc in record.get("docs") or []}
    relaxed = bool(record.get("relaxed"))
    authors: dict[str, str] = dict(record.get("authors") or {})

    if not record.get("lo_running"):
        problems.append("LibreOffice is not running")

    for call in record.get("calls") or []:
        if call.get("timeout") or float(call.get("elapsed") or 0) > CALL_LIMIT_SEC:
            problems.append("call took over 8 s: %s" % call.get("tool"))
    for ping in record.get("pings") or []:
        if (not ping.get("ok")) or float(ping.get("elapsed") or 0) > PING_LIMIT_SEC:
            problems.append("LibreOffice did not answer within 3 s")
            break
    if not record.get("server_ok"):
        problems.append("MCP server did not answer at the end")

    for call in record.get("calls") or []:
        name = call.get("name")
        if not name or not call.get("mutation"):
            continue
        target = call.get("doc")
        named = call.get("named", True)
        counts = {
            doc_id: _occurrences(doc.get("end") or "", name)
            for doc_id, doc in docs.items()
            if not doc.get("closed")
        }
        in_target = counts.get(target, 0)
        total = sum(counts.values())
        elsewhere = total - in_target if named else 0
        if named and elsewhere:
            problems.append("edit %s is in another document" % name)
        if (not named) and total > 1:
            problems.append("edit %s is in another document" % name)
        if (in_target if named else max(counts.values(), default=0)) > 1:
            problems.append("edit %s is in its document twice" % name)
        if relaxed:
            continue
        target_doc = docs.get(target) or {}
        if named and target_doc.get("closed"):
            continue
        present = in_target if named else total
        if call.get("ok") and present != 1:
            problems.append("ok edit %s is not in its document once" % name)
        if (not call.get("ok")) and present != 0:
            problems.append("failed edit %s changed the document" % name)
        replaced = call.get("replaces")
        if call.get("ok") and replaced:
            replaced_left = (
                _occurrences(target_doc.get("end") or "", replaced)
                if named
                else sum(_occurrences(doc.get("end") or "", replaced) for doc in docs.values() if not doc.get("closed"))
            )
            if replaced_left != 0:
                problems.append("replaced edit %s is still in the document" % replaced)

    if not relaxed:
        for action in record.get("user") or []:
            if action.get("kind") != "type":
                continue
            name = action["name"]
            typed = action["text"]
            doc = docs.get(action.get("doc")) or {}
            if doc.get("closed"):
                continue
            end = doc.get("end") or ""
            if typed not in end or end.count(typed) != 1:
                problems.append("user text %s is missing or split" % name)
            if (doc.get("user_place") or {}).get(name) != typed:
                problems.append("user text %s is not in its place" % name)

        for doc in record.get("docs") or []:
            if doc.get("closed"):
                continue
            for step in doc.get("undo_steps") or []:
                removed = list(step.get("removed") or [])
                owners = {authors.get(token, token) for token in removed}
                if len(owners) > 1:
                    problems.append("undo step took back more than one author")
            if int(doc.get("undo_count") or 0) < UNDO_START_SKIP:
                if (doc.get("after_undo") or "") != (doc.get("start") or ""):
                    problems.append("document %s is not as it was at the start" % doc["id"])
    return problems


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _token(rng: random.Random, prefix: str, used: set[str]) -> str:
    while True:
        name = prefix + "".join(rng.choice(_ALPHABET) for _idx in range(3))
        if name not in used:
            used.add(name)
            return name


def _http_json(
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
    method: str = "POST",
) -> tuple[int, Any, dict[str, str]]:
    req_headers = {"Expect": ""}
    data = None
    if body is not None:
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = int(resp.getcode())
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise TimeoutError(str(exc)) from exc
    parsed: Any = None
    if raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
    return status, parsed, resp_headers


class McpClient:
    """One HTTP MCP connection: initialize once, then tools/call."""

    def __init__(self, base: str) -> None:
        self.mcp_url = base.rstrip("/") + "/mcp"
        self.health_url = base.rstrip("/") + "/health"
        self.session_id = ""
        self.protocol = "2025-03-26"
        self._next_id = 1

    def _headers(self, document_url: str | None) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Mcp-Protocol-Version": self.protocol,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if document_url:
            headers["X-Document-URL"] = document_url
        return headers

    def initialize(self, timeout: float) -> None:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": "initialize",
            "params": {
                "protocolVersion": self.protocol,
                "capabilities": {},
                "clientInfo": {"name": "mcp-live-fuzz", "version": "1"},
            },
        }
        self._next_id += 1
        status, data, headers = _http_json(self.mcp_url, body=payload, headers=self._headers(None), timeout=timeout)
        if status != 200 or not isinstance(data, dict) or "result" not in data:
            raise RuntimeError("MCP initialize failed: HTTP %s %r" % (status, data))
        self.session_id = headers.get("mcp-session-id") or self.session_id
        version = data["result"].get("protocolVersion")
        if isinstance(version, str) and version:
            self.protocol = version

    def call(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        document_url: str | None,
        timeout: float,
    ) -> tuple[dict[str, Any], float]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        self._next_id += 1
        t0 = time.monotonic()
        status, data, _headers = _http_json(
            self.mcp_url,
            body=payload,
            headers=self._headers(document_url),
            timeout=timeout,
        )
        elapsed = time.monotonic() - t0
        if status != 200 or not isinstance(data, dict):
            return {"status": "error", "code": "HTTP_%s" % status, "message": str(data)}, elapsed
        if "error" in data:
            return {"status": "error", "code": "JSONRPC", "message": str(data["error"])}, elapsed
        result = data.get("result") or {}
        content = result.get("content") or []
        text = ""
        if content and isinstance(content[0], dict):
            text = str(content[0].get("text") or "")
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"status": "error", "message": text}
        if not isinstance(parsed, dict):
            parsed = {"status": "error", "message": text}
        if result.get("isError") and parsed.get("status") != "error":
            parsed["status"] = "error"
        return parsed, elapsed

    def health(self, timeout: float) -> bool:
        try:
            status, data, _headers = _http_json(self.health_url, timeout=timeout, method="GET")
        except TimeoutError:
            return False
        return status == 200 and isinstance(data, dict) and data.get("status") == "healthy"


class UnoPipe:
    """Line-JSON client for ``mcp_live_fuzz_uno.py`` under LibreOffice Python."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._lock = threading.Lock()

    def request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError("UNO helper pipes are closed")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
            deadline = time.monotonic() + timeout
            buf = ""
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError("UNO helper exited")
                chunk = self.proc.stdout.readline()
                if chunk:
                    buf = chunk
                    break
            if not buf:
                raise TimeoutError("UNO helper did not answer")
        data = json.loads(buf)
        if not isinstance(data, dict):
            raise RuntimeError("UNO helper returned a non-object")
        return data

    def close(self) -> None:
        try:
            self.request({"op": "quit"}, timeout=2)
        except Exception:
            pass
        stop_process(self.proc)


def _xdotool(env: dict[str, str], *args: str) -> None:
    # windowactivate --sync can wait forever; every call has a time limit.
    subprocess.run(
        ["xdotool", *args],
        env=env,
        check=False,
        timeout=XDOTOOL_TIMEOUT_SEC,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _find_window(env: dict[str, str], title: str) -> str | None:
    try:
        proc = subprocess.run(
            ["xdotool", "search", "--name", title],
            env=env,
            check=False,
            timeout=XDOTOOL_TIMEOUT_SEC,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return None
    ids = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    return ids[-1] if ids else None


def _activate(env: dict[str, str], title: str) -> bool:
    wid = _find_window(env, title)
    if not wid:
        return False
    _xdotool(env, "windowactivate", wid)
    _xdotool(env, "windowfocus", wid)
    return True


def _write_mcp_config(profile: Path, port: int) -> None:
    cfg_dir = profile / "user" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "writeragent.json"
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = {}
    data["mcp.mcp_enabled"] = True
    data["mcp.mcp_port"] = port
    data["mcp.tool_exposure_mode"] = "direct_flat"
    data["mcp.tunnel_enabled"] = False
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _start_soffice(soffice: Path, env: dict[str, str], accept: str) -> subprocess.Popen[bytes]:
    cmd = [
        str(soffice),
        "--norestore",
        "--nofirststartwizard",
        "--nocrashreport",
        "--nologo",
        "--writer",
        "--accept=%s" % accept,
    ]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _wait_health(client: McpClient, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.health(1.0):
            return True
        time.sleep(0.3)
    return False


def _removed_tokens(before: str, after: str, tokens: Sequence[str]) -> list[str]:
    gone: list[str] = []
    for token in tokens:
        if token in before and token not in after:
            gone.append(token)
    return gone


def _user_place(kind: str, dump: str, typed: str) -> str:
    if typed and typed in dump:
        if kind == "calc":
            for line in dump.splitlines():
                if line.startswith("R") and typed in line.split(":", 1)[-1].split("|")[0]:
                    return typed
            return ""
        return typed
    return ""


class Session:
    def __init__(
        self,
        *,
        rng: random.Random,
        env: dict[str, str],
        uno: UnoPipe,
        base_url: str,
        files_dir: Path,
        seed: int,
    ) -> None:
        self.rng = rng
        self.env = env
        self.uno = uno
        self.base_url = base_url
        self.files_dir = files_dir
        self.seed = seed
        self.used: set[str] = set()
        self.authors: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []
        self.user: list[dict[str, Any]] = []
        self.pings: list[dict[str, Any]] = []
        self.docs: list[dict[str, Any]] = []
        self.agent_names: dict[int, list[str]] = {}
        self.calc_rows: dict[str, int] = {}
        self.relaxed = False
        self.lock = threading.Lock()
        self.init_errors: list[str] = []

    def _pick_doc(self, kind: str | None = None) -> dict[str, Any] | None:
        live = [doc for doc in self.docs if not doc.get("closed") and (kind is None or doc["kind"] == kind)]
        if not live:
            return None
        return self.rng.choice(live)

    def _target(self, doc: dict[str, Any]) -> tuple[str | None, str | None]:
        mode = self.rng.choice(("uid", "url", "none"))
        if mode == "uid":
            return doc["uid"], None
        if mode == "url" and doc.get("url"):
            return None, doc["url"]
        return None, None

    def _record_call(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.calls.append(entry)

    def run_agent(self, agent_idx: int, deadline: float) -> None:
        client = McpClient(self.base_url)
        try:
            client.initialize(CALL_LIMIT_SEC)
        except Exception as exc:
            with self.lock:
                self.init_errors.append("agent%d initialize failed: %s" % (agent_idx, exc))
            return
        self.agent_names[agent_idx] = []
        col = chr(ord("B") + agent_idx * 3)
        block_col = chr(ord("B") + agent_idx * 3 + 1)
        row = 1
        while time.monotonic() < deadline:
            time.sleep(self.rng.uniform(0.0, 0.5))
            doc = self._pick_doc()
            if doc is None:
                break
            arg_url, header_url = self._target(doc)
            named = bool(arg_url or header_url)
            name = _token(self.rng, "b", self.used)
            tool, arguments, mutation, replaces = self._plan_call(doc, agent_idx, name, col, block_col, row)
            if arg_url:
                arguments = dict(arguments)
                arguments["document_url"] = arg_url
            t0 = time.monotonic()
            timeout = False
            try:
                result, elapsed = client.call(tool, arguments, document_url=header_url, timeout=CALL_LIMIT_SEC)
            except TimeoutError:
                result, elapsed, timeout = {"status": "error", "code": "TIMEOUT"}, time.monotonic() - t0, True
            ok = result.get("status") == "ok"
            code = result.get("code")
            self._record_call(
                {
                    "who": "agent%d" % agent_idx,
                    "tool": tool,
                    "doc": doc["id"],
                    "named": named,
                    "name": name if mutation else None,
                    "replaces": replaces,
                    "ok": ok,
                    "code": code,
                    "elapsed": elapsed,
                    "timeout": timeout,
                    "mutation": mutation,
                    "answer": result,
                }
            )
            if mutation and ok:
                with self.lock:
                    self.authors[name] = "agent%d" % agent_idx
                    self.agent_names[agent_idx].append(name)
                    if replaces and replaces in self.authors:
                        self.authors.pop(replaces, None)
            if doc["kind"] == "calc":
                row += 2

    def _plan_call(
        self,
        doc: dict[str, Any],
        agent_idx: int,
        name: str,
        col: str,
        block_col: str,
        row: int,
    ) -> tuple[str, dict[str, Any], bool, str | None]:
        if doc["kind"] == "writer":
            own = list(self.agent_names.get(agent_idx) or [])
            choice = self.rng.choice(
                ("end_plain", "end_heading", "before", "replace", "comment", "footnote", "style", "get")
            )
            if choice == "replace" and not own:
                choice = "end_plain"
            if choice == "end_plain":
                return "apply_content", {"content": [name], "target": "end"}, True, None
            if choice == "end_heading":
                html = "<h1>%s</h1><ul><li>item</li></ul>" % name
                return "apply_content", {"content": [html], "target": "end"}, True, None
            if choice == "before":
                return (
                    "apply_content",
                    {"content": [name], "target": "search", "old_content": doc["anchor"], "position": "before"},
                    True,
                    None,
                )
            if choice == "replace":
                old = own[-1]
                return (
                    "apply_content",
                    {"content": [name], "target": "search", "old_content": old},
                    True,
                    old,
                )
            if choice == "comment":
                return "comment_add", {"content": name, "search": doc["anchor"]}, True, None
            if choice == "footnote":
                return "footnote_insert", {"note": "footnote", "text": name, "insert_after": doc["anchor"]}, True, None
            if choice == "style":
                target = own[-1] if own else doc["anchor"]
                return (
                    "style_format_text",
                    {"properties": {"CharWeight": 150}, "target": "search", "old_content": target},
                    False,
                    None,
                )
            return "get_content", {"scope": "full"}, False, None

        choice = self.rng.choice(("cell", "block", "html", "comment", "style", "chart", "sheet", "read"))
        cell = "%s%d" % (col, row)
        if choice == "cell":
            return "write_range", {"range": [cell], "values": [[name]]}, True, None
        if choice == "block":
            other = "%s%d" % (block_col, row)
            return "write_range", {"range": ["%s:%s" % (cell, other)], "values": [[name, "blk"]]}, True, None
        if choice == "html":
            return "insert_html", {"cell": cell, "html": "<b>%s</b>" % name}, True, None
        if choice == "comment":
            return "cell_comment_add", {"cell": cell, "text": name}, True, None
        if choice == "style":
            return "set_style", {"range": [cell], "bold": True}, False, None
        if choice == "chart":
            data = "%s%d:%s%d" % (col, row, block_col, row + 1)
            return (
                "chart_upsert",
                {"name": name, "chart_type": "bar", "data_range": data, "title": name},
                True,
                None,
            )
        if choice == "sheet":
            return "sheet_create", {"sheet": name}, True, None
        return "read_range", {"range": [cell]}, False, None

    def run_user(self, deadline: float) -> None:
        while time.monotonic() < deadline:
            live = [doc for doc in self.docs if not doc.get("closed")]
            if not live:
                break
            doc = self.rng.choice(live)
            if not _activate(self.env, doc["title"]):
                time.sleep(0.1)
                continue
            action = self.rng.choice(
                ("type", "type", "type", "switch", "undo", "redo", "bold", "save", "dialog", "close")
            )
            if action == "type":
                self._user_type(doc)
            elif action == "undo":
                _xdotool(self.env, "key", "--clearmodifiers", "ctrl+z")
                self.user.append({"kind": "undo", "doc": doc["id"]})
                self.relaxed = True
            elif action == "redo":
                _xdotool(self.env, "key", "--clearmodifiers", "ctrl+y")
                self.user.append({"kind": "redo", "doc": doc["id"]})
                self.relaxed = True
            elif action == "bold":
                _xdotool(self.env, "key", "--clearmodifiers", "ctrl+b")
                self.user.append({"kind": "bold", "doc": doc["id"]})
            elif action == "save":
                _xdotool(self.env, "key", "--clearmodifiers", "ctrl+s")
                self.user.append({"kind": "save", "doc": doc["id"]})
            elif action == "dialog":
                self._user_dialog(doc)
            elif action == "close":
                self._user_close(doc)
            else:
                self.user.append({"kind": "switch", "doc": doc["id"]})
            time.sleep(self.rng.uniform(0.05, 0.25))

    def _user_type(self, doc: dict[str, Any]) -> None:
        name = _token(self.rng, "u", self.used)
        word = name + " " + "".join(self.rng.choice(_ALPHABET) for _idx in range(3))
        delay = str(self.rng.choice((8, 20, 40, 80)))
        if doc["kind"] == "writer":
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+End")
            pause_at = self.rng.randrange(1, max(2, len(word)))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[:pause_at])
            time.sleep(self.rng.uniform(0.05, 0.3))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[pause_at:])
            _xdotool(self.env, "key", "--clearmodifiers", "Return")
        else:
            row = self.calc_rows.get(doc["id"], 1)
            # Column A, next free cell: Home then Down (row-1) times from A1.
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+Home")
            for _idx in range(row - 1):
                _xdotool(self.env, "key", "--clearmodifiers", "Down")
            pause_at = self.rng.randrange(1, max(2, len(word)))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[:pause_at])
            time.sleep(self.rng.uniform(0.05, 0.3))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[pause_at:])
            _xdotool(self.env, "key", "--clearmodifiers", "Return")
            self.calc_rows[doc["id"]] = row + 1
        self.authors[name] = "user"
        self.user.append({"kind": "type", "doc": doc["id"], "name": name, "text": word, "place": "end" if doc["kind"] == "writer" else "A"})

    def _user_dialog(self, doc: dict[str, Any]) -> None:
        which = self.rng.choice(("saveas", "find", "props"))
        if which == "saveas":
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+shift+s")
        elif which == "find":
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+h")
        else:
            _xdotool(self.env, "key", "--clearmodifiers", "alt+f")
            time.sleep(0.1)
            _xdotool(self.env, "key", "--clearmodifiers", "i")
        time.sleep(0.2)
        _xdotool(self.env, "key", "--clearmodifiers", "Escape")
        self.user.append({"kind": "dialog", "doc": doc["id"], "dialog": which})

    def _user_close(self, doc: dict[str, Any]) -> None:
        live = [item for item in self.docs if not item.get("closed")]
        if len(live) < 2:
            return
        _xdotool(self.env, "key", "--clearmodifiers", "ctrl+w")
        time.sleep(0.2)
        # Discard unsaved changes if LibreOffice asks.
        _xdotool(self.env, "key", "--clearmodifiers", "alt+d")
        _xdotool(self.env, "key", "--clearmodifiers", "Escape")
        doc["closed"] = True
        self.user.append({"kind": "close", "doc": doc["id"]})
        self.relaxed = True

    def ping_loop(self, deadline: float) -> None:
        while time.monotonic() < deadline:
            t0 = time.monotonic()
            try:
                reply = self.uno.request({"op": "ping"}, timeout=PING_LIMIT_SEC)
                ok = bool(reply.get("ok"))
            except Exception:
                ok = False
            self.pings.append({"elapsed": time.monotonic() - t0, "ok": ok})
            time.sleep(0.4)


def _plan_docs(rng: random.Random, files_dir: Path, seed: int) -> list[dict[str, Any]]:
    count = rng.randint(1, 3)
    specs: list[dict[str, Any]] = []
    files_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        kind = rng.choice(("writer", "calc"))
        saved = rng.random() < 0.5
        doc_id = "d%d" % idx
        title = "WAFuzz-%s-%s" % (seed, doc_id)
        spec: dict[str, Any] = {
            "id": doc_id,
            "kind": kind,
            "title": title,
            "anchor": "ANCHOR%s" % doc_id,
        }
        if saved:
            suffix = ".odt" if kind == "writer" else ".ods"
            spec["save_path"] = str((files_dir / (title + suffix)).resolve())
        specs.append(spec)
    if all(spec["kind"] == "writer" for spec in specs) and count > 1:
        specs[-1]["kind"] = "calc"
        if specs[-1].get("save_path"):
            specs[-1]["save_path"] = str((files_dir / (specs[-1]["title"] + ".ods")).resolve())
    if all(spec["kind"] == "calc" for spec in specs) and count > 1:
        specs[0]["kind"] = "writer"
        if specs[0].get("save_path"):
            specs[0]["save_path"] = str((files_dir / (specs[0]["title"] + ".odt")).resolve())
    return specs


def run_session(
    *,
    seed: int,
    env: dict[str, str],
    uno: UnoPipe,
    base_url: str,
    files_dir: Path,
    home_dir: Path,
) -> tuple[dict[str, Any], list[str]]:
    rng = random.Random(seed)
    session = Session(rng=rng, env=env, uno=uno, base_url=base_url, files_dir=files_dir, seed=seed)
    specs = _plan_docs(rng, files_dir, seed)
    created = uno.request({"op": "create_docs", "docs": specs}, timeout=30)
    if not created.get("ok"):
        record = {"lo_running": bool(office_pids_for_home(home_dir)), "server_ok": False, "docs": [], "calls": [], "user": [], "pings": []}
        return record, ["could not create documents: %s" % created.get("error")]
    session.docs = created["docs"]
    start = uno.request({"op": "snapshot"}, timeout=15)
    start_by_id = {item["id"]: item for item in start.get("docs") or []}
    for doc in session.docs:
        snap = start_by_id.get(doc["id"]) or {}
        doc["start"] = snap.get("text") or ""
        doc["closed"] = False

    deadline = time.monotonic() + SESSION_SEC
    agent_count = rng.randint(2, 3)
    threads = [
        threading.Thread(target=session.run_agent, args=(idx, deadline), name="mcp-agent-%d" % idx)
        for idx in range(agent_count)
    ]
    user_thread = threading.Thread(target=session.run_user, args=(deadline,), name="mcp-user")
    ping_thread = threading.Thread(target=session.ping_loop, args=(deadline,), name="mcp-ping")
    for thread in threads:
        thread.start()
    user_thread.start()
    ping_thread.start()
    for thread in threads:
        thread.join()
    user_thread.join()
    ping_thread.join()

    uno.request({"op": "refresh_open"}, timeout=10)
    end = uno.request({"op": "snapshot"}, timeout=15)
    end_by_id = {item["id"]: item for item in end.get("docs") or []}
    tokens = list(session.authors)
    for doc in session.docs:
        snap = end_by_id.get(doc["id"])
        if snap is None or snap.get("closed"):
            doc["closed"] = True
            doc["end"] = ""
            continue
        doc["end"] = snap.get("text") or ""
        place: dict[str, str] = {}
        for action in session.user:
            if action.get("kind") == "type" and action.get("doc") == doc["id"]:
                place[action["name"]] = _user_place(doc["kind"], doc["end"], action["text"])
        doc["user_place"] = place

    undone = uno.request({"op": "undo_all"}, timeout=60)
    undo_by_id = {item["id"]: item for item in undone.get("docs") or []}
    for doc in session.docs:
        if doc.get("closed"):
            doc["undo_steps"] = []
            doc["after_undo"] = ""
            doc["undo_count"] = 0
            continue
        info = undo_by_id.get(doc["id"]) or {}
        steps = []
        for step in info.get("steps") or []:
            steps.append({"removed": _removed_tokens(step.get("before") or "", step.get("after") or "", tokens)})
        doc["undo_steps"] = steps
        doc["after_undo"] = info.get("after") or ""
        doc["undo_count"] = int(info.get("undo_count") or 0)

    try:
        uno.request({"op": "close_all"}, timeout=15)
    except Exception:
        pass

    health = McpClient(base_url)
    record = {
        "seed": seed,
        "docs": session.docs,
        "calls": session.calls,
        "user": session.user,
        "pings": session.pings,
        "authors": session.authors,
        "relaxed": session.relaxed,
        "server_ok": health.health(PING_LIMIT_SEC),
        "lo_running": bool(office_pids_for_home(home_dir)),
    }
    problems = check_session(record)
    problems.extend(session.init_errors)
    return record, problems


class Office:
    def __init__(self, *, env: dict[str, str], home_dir: Path, lo_python: str, port: int) -> None:
        self.env = env
        self.home_dir = home_dir
        self.lo_python = lo_python
        self.port = port
        self.soffice_proc: subprocess.Popen[bytes] | None = None
        self.uno: UnoPipe | None = None
        self.accept = ""
        soffice = find("soffice")
        if soffice is None:
            raise RuntimeError("LibreOffice soffice not found")
        self.soffice = soffice

    def start(self) -> None:
        self.stop()
        pipe_name = "wafuzz" + os.urandom(4).hex()
        self.accept = "pipe,name=%s;urp;" % pipe_name
        # A new profile ends LibreOffice's first start with exit code 81.
        for attempt in range(3):
            self.soffice_proc = _start_soffice(self.soffice, self.env, self.accept)
            deadline = time.monotonic() + 8.0
            code = None
            while time.monotonic() < deadline:
                code = self.soffice_proc.poll()
                if code is not None:
                    break
                time.sleep(0.2)
            if code == 81:
                continue
            if code is not None:
                raise RuntimeError("LibreOffice exited %s on start" % code)
            break
        else:
            raise RuntimeError("LibreOffice kept exiting 81")
        helper_env = build_child_env(self.lo_python, base_env=self.env)
        helper = subprocess.Popen(
            [self.lo_python, str(REPO_ROOT / "scripts" / "mcp_live_fuzz_uno.py"), self.accept],
            env=helper_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.uno = UnoPipe(helper)
        client = McpClient("http://127.0.0.1:%d" % self.port)
        if not _wait_health(client, 45):
            raise RuntimeError("MCP server did not become healthy")

    def stop(self) -> None:
        if self.uno is not None:
            self.uno.close()
            self.uno = None
        stop_home_office(self.home_dir)
        if self.soffice_proc is not None:
            stop_process(self.soffice_proc)
            self.soffice_proc = None

    def alive(self) -> bool:
        return bool(office_pids_for_home(self.home_dir))


def _run_in_xvfb(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = out_dir / "home"
    debug_log_path = profile_dir(home_dir) / "user" / "config" / "writeragent_debug.log"
    files_dir = out_dir / "docs"
    env = isolated_env(home_dir)
    wm = start_openbox(env)
    time.sleep(0.5)

    replay_seed: int | None = args.replay
    replay_tries = int(args.replay_tries) if replay_seed is not None else 0
    start_seed = replay_seed if replay_seed is not None else (
        int(args.seed) if args.seed is not None else random.SystemRandom().randrange(1, 2**31)
    )
    t_start = time.time()
    deadline = t_start + max(0.1, float(args.minutes)) * 60.0
    current_seed = start_seed
    total_run = 0
    total_failed = 0
    tries_done = 0
    office = Office(env=env, home_dir=home_dir, lo_python=args.lo_python, port=int(args.port))

    try:
        office.start()
        while True:
            if replay_tries > 0:
                if tries_done >= replay_tries:
                    break
            elif total_run > 0 and time.time() >= deadline:
                break
            if not office.alive() or office.uno is None:
                office.start()
            debug_offset = debug_log_path.stat().st_size if debug_log_path.is_file() else 0
            try:
                record, problems = run_session(
                    seed=current_seed,
                    env=env,
                    uno=office.uno,
                    base_url="http://127.0.0.1:%d" % int(args.port),
                    files_dir=files_dir,
                    home_dir=home_dir,
                )
            except Exception as exc:
                record = {"seed": current_seed}
                problems = ["session crashed: %s" % exc]
            total_run += 1
            tries_done += 1
            if problems:
                total_failed += 1
                fail_path = save_failure_artifact(
                    out_dir,
                    seed=current_seed,
                    actions=list(record.get("calls") or []) + list(record.get("user") or []),
                    problems=problems,
                    debug_log=read_debug_log_since(debug_log_path, debug_offset),
                    record=record,
                )
                print("MCP_LIVE_FUZZ seed=%s FAIL %s -> %s" % (current_seed, problems, fail_path), flush=True)
                office.stop()
            else:
                print("MCP_LIVE_FUZZ seed=%s ok" % current_seed, flush=True)
            if replay_tries == 0:
                current_seed += 1
    finally:
        office.stop()
        stop_process(wm)

    elapsed = round(time.time() - t_start, 1)
    if replay_tries > 0:
        print("replay seed=%s: %s/%s failed (%ss)" % (start_seed, total_failed, tries_done, elapsed), flush=True)
    else:
        print(
            "mcp-live-fuzz: %s sessions, %s failed (%ss, start seed=%s)" % (total_run, total_failed, elapsed, start_seed),
            flush=True,
        )
    return 0 if total_failed == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MCP agents and a typing user in real LibreOffice.")
    parser.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help="Run duration in minutes (default 5)")
    parser.add_argument("--seed", type=int, default=None, help="Starting RNG seed (default: random)")
    parser.add_argument("--replay", type=int, default=None, help="Replay one seed 10 times and report failure count")
    parser.add_argument("--replay-tries", type=int, default=DEFAULT_REPLAY_TRIES, help="Number of replay tries (default 10)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output/profile directory (default build/mcp-live-fuzz)")
    parser.add_argument("--lo-python", default="", help="LibreOffice Python interpreter path")
    parser.add_argument("--port", type=int, default=0, help="MCP port (0 picks a free port before start)")
    parser.add_argument("--in-xvfb", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if sys.platform != "linux":
        print("mcp-live-fuzz: Linux only (needs xvfb-run, dbus-run-session, openbox, and xdotool)", file=sys.stderr)
        return 1

    if args.in_xvfb:
        if not args.port:
            print("mcp-live-fuzz: --port is required inside xvfb", file=sys.stderr)
            return 1
        return _run_in_xvfb(args)

    missing = missing_tools()
    if missing:
        print(format_missing_tools_message("mcp-live-fuzz", missing), file=sys.stderr)
        return 1

    lo_python = args.lo_python or str(find_lo_python() or "")
    if not lo_python:
        print("mcp-live-fuzz: LibreOffice Python not found (pass --lo-python or install LibreOffice)", file=sys.stderr)
        return 1
    args.lo_python = lo_python

    out_dir = Path(args.out_dir).resolve()
    home_dir = out_dir / "home"
    profile = prepare_isolated_profile(home_dir, REPO_ROOT)
    port = int(args.port) if args.port else _free_port()
    _write_mcp_config(profile, port)

    extra: list[str] = [
        "--minutes",
        str(args.minutes),
        "--out-dir",
        str(out_dir),
        "--lo-python",
        lo_python,
        "--replay-tries",
        str(args.replay_tries),
        "--port",
        str(port),
    ]
    if args.replay is not None:
        extra.extend(["--replay", str(args.replay)])
    elif args.seed is not None:
        extra.extend(["--seed", str(args.seed)])

    proc = subprocess.run(xvfb_reexec_argv(Path(__file__), extra), cwd=str(REPO_ROOT), check=False)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
