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
import http.client
import json
import os
from pathlib import Path
import queue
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
DIALOG_WAIT_SEC = 3.0
# One session in four leaves Undo and Redo out so the strict checks still run.
UNDO_SKIP_EVERY = 4
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_XCU_CAPITAL_ITEM = (
    '<item oor:path="/org.openoffice.Office.Common/AutoCorrect">'
    '<prop oor:name="CapitalAtStartSentence" oor:op="fuse">'
    "<value>false</value></prop></item>"
)


def _count(text: str, name: str) -> int:
    """Count *name* as a plain substring. Names are four characters."""
    if not name:
        return 0
    return text.count(name)


def _added_count(doc: dict[str, Any], name: str) -> int | None:
    """How many times *name* was added after the start dump. None if unread."""
    end = doc["end"]
    if end is None:
        return None
    start = doc["start"] or ""
    return max(0, _count(end, name) - _count(start, name))


def _writer_first_line(dump: str) -> str:
    return dump.splitlines()[0] if dump else ""


def _expected_user_line(user_line: str, words: Sequence[str]) -> str:
    if not words:
        return user_line
    return user_line + "".join(" " + word for word in words)


def check_session(record: dict[str, Any]) -> list[str]:
    """Return the problems in one session record. Empty means the session passed."""
    problems: list[str] = []
    docs = {doc["id"]: doc for doc in record["docs"]}
    authors: dict[str, str] = dict(record["authors"])
    planned = [doc for doc in record["docs"] if not doc["extra"]]
    any_relaxed_or_closed = any(doc["relaxed"] or doc["closed"] for doc in planned)

    if not record["lo_running"]:
        problems.append("LibreOffice is not running")

    for call in record["calls"]:
        if call["timeout"] or call["elapsed"] > CALL_LIMIT_SEC:
            problems.append("call took over 8 s: %s" % call["tool"])
        if call["disconnected"]:
            problems.append("call lost the connection: %s" % call["tool"])
    for ping in record["pings"]:
        if (not ping["ok"]) or ping["elapsed"] > PING_LIMIT_SEC:
            problems.append("LibreOffice did not answer within 3 s")
            break
    if not record["server_ok"]:
        problems.append("MCP server did not answer at the end")

    replaced_ok = {call["replaces"] for call in record["calls"] if call["ok"] and call["replaces"]}
    unread_open = any((not doc["closed"]) and doc["end"] is None for doc in record["docs"])

    for call in record["calls"]:
        name = call["name"]
        if not name or not call["mutation"]:
            continue
        target = call["doc"]
        named = call["named"]
        target_doc = docs[target]
        counts: dict[str, int] = {}
        for doc_id, doc in docs.items():
            if doc["closed"]:
                continue
            added = _added_count(doc, name)
            if added is None:
                continue
            counts[doc_id] = added
        in_target = counts[target] if target in counts else 0
        holders = [doc_id for doc_id, n in counts.items() if n]
        named_elsewhere = any(doc_id != target and counts[doc_id] for doc_id in counts)
        # Text found in a document that was read is proof, even if another
        # document could not be read. An unread document only hides missing text.
        if named and named_elsewhere:
            problems.append("edit %s is in another document" % name)
        if (not named) and len(holders) > 1:
            problems.append("edit %s is in another document" % name)
        if named and target_doc["end"] is not None and in_target > 1:
            problems.append("edit %s is in its document twice" % name)
        if (not named) and any(counts[doc_id] > 1 for doc_id in holders):
            problems.append("edit %s is in its document twice" % name)
        unknown = call["timeout"] or call["disconnected"]
        if named:
            if target_doc["closed"] or target_doc["relaxed"] or target_doc["end"] is None:
                continue
            present = in_target
        else:
            if any_relaxed_or_closed:
                continue
            present = sum(counts.values())
        expected = 0 if name in replaced_ok else 1
        if call["ok"] and present != expected and not ((not named) and unread_open):
            problems.append("ok edit %s is not in its document once" % name)
        if (not call["ok"]) and (not unknown) and present != 0:
            problems.append("failed edit %s changed the document" % name)
        replaced = call["replaces"]
        if call["ok"] and replaced:
            if named:
                if target_doc["end"] is None:
                    continue
                replaced_left = _count(target_doc["end"], replaced)
            else:
                replaced_left = sum(
                    _added_count(doc, replaced) or 0 for doc in docs.values() if not doc["closed"]
                )
            if replaced_left != 0:
                problems.append("replaced edit %s is still in the document" % replaced)

    typed_by_doc: dict[str, list[str]] = {}
    for action in record["user"]:
        if action["kind"] == "no_window":
            problems.append("user window was not found: %s" % action["doc"])
        if action["kind"] == "xdotool_timeout":
            problems.append("xdotool timed out")
        if action["kind"] == "dialog" and action["opened"] and not action["closed"]:
            problems.append("dialog did not close: %s" % action["dialog"])
        if action["kind"] == "close" and not action["gone"]:
            problems.append("document did not close: %s" % action["doc"])
        if action["kind"] != "type":
            continue
        typed_by_doc.setdefault(action["doc"], []).append(action["text"])
        name = action["name"]
        typed = action["text"]
        doc = docs[action["doc"]]
        if doc["closed"] or doc["relaxed"]:
            continue
        end = doc["end"]
        if end is None:
            continue
        if typed not in end or end.count(typed) != 1:
            problems.append("user text %s is missing or split" % name)
        if doc["kind"] == "calc":
            cell = "%s.A%d:%s" % (action["sheet"], action["row"], typed)
            if cell not in end.splitlines():
                problems.append("user text %s is not in its place" % name)

    for doc in record["docs"]:
        if doc["kind"] == "writer" and not doc["closed"] and not doc["relaxed"]:
            words = typed_by_doc[doc["id"]] if doc["id"] in typed_by_doc else []
            expected_line = _expected_user_line(doc["user_line"], words)
            if words and doc["end"] is not None and _writer_first_line(doc["end"]) != expected_line:
                problems.append("user text is not in its place in %s" % doc["id"])
        if doc["closed"]:
            if not doc["extra"] and not doc["user_closed"]:
                problems.append("document %s disappeared" % doc["id"])
            continue
        if doc["error"]:
            problems.append("document %s could not be read: %s" % (doc["id"], doc["error"]))
        if doc["relaxed"]:
            continue
        if doc["end"] is None or doc["after_undo"] is None:
            continue
        prev = doc["end"]
        for step in doc["undo_steps"]:
            after = step["after"]
            if after is None:
                break
            owners: set[str] = set()
            for token, owner in authors.items():
                if token in prev and token not in after:
                    owners.add(owner)
            # Writer undoes typing in pieces, splitting at spaces
            # (sw/source/core/undo/unins.cxx SwUndoInsert::CanGrouping), so a
            # step can take part of a word. Only the user writes in the first
            # paragraph of a planned document.
            if (
                doc["kind"] == "writer"
                and not doc["extra"]
                and _writer_first_line(prev) != _writer_first_line(after)
            ):
                owners.add("user")
            if len(owners) > 1:
                problems.append("undo step took back more than one author")
            prev = after
        if doc["undo_count"] < UNDO_START_SKIP:
            if doc["after_undo"] != doc["start"]:
                problems.append("document %s is not as it was at the start" % doc["id"])

    ok_edits = [call for call in record["calls"] if call["ok"] and call["mutation"]]
    user_actions = [action for action in record["user"] if action["kind"] != "no_window"]
    if not ok_edits:
        problems.append("session had no successful edit")
    if not user_actions:
        problems.append("session had no user action")
    for err in record["thread_errors"]:
        problems.append(err)
    return problems


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _token(rng: random.Random, prefix: str, used: set[str]) -> str:
    width = 4 - len(prefix)
    while True:
        name = prefix + "".join(rng.choice(_ALPHABET) for _idx in range(width))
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
    except (TimeoutError, socket.timeout) as exc:
        raise TimeoutError(str(exc)) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise TimeoutError(str(exc)) from exc
        raise ConnectionError(str(exc)) from exc
    except (http.client.RemoteDisconnected, ConnectionError, OSError) as exc:
        raise ConnectionError(str(exc)) from exc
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

    def list_tools(self, timeout: float) -> list[str]:
        payload = {"jsonrpc": "2.0", "id": self._next_id, "method": "tools/list", "params": {}}
        self._next_id += 1
        status, data, _headers = _http_json(self.mcp_url, body=payload, headers=self._headers(None), timeout=timeout)
        if status != 200 or not isinstance(data, dict) or "result" not in data:
            raise RuntimeError("MCP tools/list failed: HTTP %s %r" % (status, data))
        return [tool["name"] for tool in data["result"]["tools"]]

    def health(self, timeout: float) -> bool:
        try:
            status, data, _headers = _http_json(self.health_url, timeout=timeout, method="GET")
        except (TimeoutError, ConnectionError):
            return False
        return status == 200 and isinstance(data, dict) and data.get("status") == "healthy"


class UnoPipe:
    """Line-JSON client for ``mcp_live_fuzz_uno.py`` under LibreOffice Python."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._lock = threading.Lock()
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._dead = False
        self._reader = threading.Thread(target=self._read_stdout, name="uno-stdout", daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            self._lines.put(None)
            return
        for line in stdout:
            self._lines.put(line)
        self._lines.put(None)

    def request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._dead:
            raise RuntimeError("UNO helper pipe is dead")
        if self.proc.stdin is None:
            raise RuntimeError("UNO helper pipes are closed")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
            try:
                buf = self._lines.get(timeout=timeout)
            except queue.Empty:
                # A late answer would otherwise be taken as the next reply.
                self._dead = True
                raise TimeoutError("UNO helper did not answer")
            if buf is None:
                raise RuntimeError("UNO helper exited")
        data = json.loads(buf)
        if not isinstance(data, dict):
            raise RuntimeError("UNO helper returned a non-object")
        return data

    def close(self) -> None:
        try:
            if not self._dead:
                self.request({"op": "quit"}, timeout=2)
        except Exception:
            pass
        stop_process(self.proc)
        self._reader.join(timeout=2)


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
    proc = subprocess.run(
        ["xdotool", "search", "--name", title],
        env=env,
        check=False,
        timeout=XDOTOOL_TIMEOUT_SEC,
        capture_output=True,
        text=True,
    )
    ids = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    return ids[-1] if ids else None


def _activate(env: dict[str, str], title: str) -> bool:
    wid = _find_window(env, title)
    if not wid:
        return False
    _xdotool(env, "windowactivate", wid)
    _xdotool(env, "windowfocus", wid)
    return True


def _active_window_name(env: dict[str, str]) -> str:
    try:
        proc = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowname"],
            env=env,
            check=False,
            timeout=XDOTOOL_TIMEOUT_SEC,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return ""
    return (proc.stdout or "").strip()


def _other_window_is_active(env: dict[str, str], title: str) -> bool:
    # An empty name is "no window yet" or an xdotool timeout, not a dialog.
    name = _active_window_name(env)
    return bool(name) and name != title


def _wait_until(predicate: Any, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _write_mcp_config(profile: Path, port: int, **more: Any) -> None:
    cfg_dir = profile / "user" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "writeragent.json"
    data = {
        "mcp.mcp_enabled": True,
        "mcp.mcp_port": port,
        "mcp.tool_exposure_mode": "direct_flat",
        "mcp.tunnel_enabled": False,
        **more,
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _disable_capital_at_start_sentence(profile: Path) -> None:
    """Turn off sentence-start capitals so typed names stay as typed.

    Calc turns AutoCorrect on for cell entry (``sc/source/ui/app/inputhdl.cxx``,
    ``ScInputHandler::UpdateAutoCorrFlag``). At the start of a cell there is no
    previous paragraph, so ``SvxAutoCorrect::FnCapitalStartSentence``
    (``editeng/source/misc/svxacorr.cxx``) replaces the first letter. The
    default is on (``officecfg/registry/schema/org/openoffice/Office/Common.xcs``
    ``CapitalAtStartSentence``). Writer does the same when the paragraph
    before is a heading. Keep whatever ``unopkg`` already wrote to the file.
    """
    path = profile / "user" / "registrymodifications.xcu"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry" '
            'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            "</oor:items>\n"
        )
    if "CapitalAtStartSentence" in text and "/org.openoffice.Office.Common/AutoCorrect" in text:
        return
    if "</oor:items>" in text:
        text = text.replace("</oor:items>", _XCU_CAPITAL_ITEM + "\n</oor:items>", 1)
    else:
        text = text + _XCU_CAPITAL_ITEM + "\n"
    path.write_text(text, encoding="utf-8")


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


class Session:
    def __init__(
        self,
        *,
        env: dict[str, str],
        uno: UnoPipe,
        base_url: str,
        allow_undo: bool,
    ) -> None:
        self.env = env
        self.uno = uno
        self.base_url = base_url
        self.allow_undo = allow_undo
        self.authors: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []
        self.user: list[dict[str, Any]] = []
        self.pings: list[dict[str, Any]] = []
        self.docs: list[dict[str, Any]] = []
        self.body_names: dict[tuple[int, str], list[str]] = {}
        self.calc_rows: dict[str, int] = {}
        self.lock = threading.Lock()
        self.init_errors: list[str] = []
        self.thread_errors: list[str] = []

    def _pick_doc(self, rng: random.Random, kind: str | None = None) -> dict[str, Any] | None:
        live = [doc for doc in self.docs if not doc.get("closed") and (kind is None or doc["kind"] == kind)]
        if not live:
            return None
        return rng.choice(live)

    def _target(self, rng: random.Random, doc: dict[str, Any]) -> tuple[str | None, str | None]:
        mode = rng.choice(("uid", "url", "none"))
        if mode == "uid":
            return doc["uid"], None
        if mode == "url" and doc.get("url"):
            return None, doc["url"]
        return None, None

    def _record_call(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.calls.append(entry)

    def _record_user(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.user.append(entry)

    def run_agent(self, agent_idx: int, deadline: float, rng: random.Random) -> None:
        client = McpClient(self.base_url)
        try:
            client.initialize(CALL_LIMIT_SEC)
        except Exception as exc:
            with self.lock:
                self.init_errors.append("agent%d initialize failed: %s" % (agent_idx, exc))
            return
        used: set[str] = set()
        prefix = "b%d" % agent_idx
        col = chr(ord("B") + agent_idx * 3)
        block_col = chr(ord("B") + agent_idx * 3 + 1)
        row = 1
        while time.monotonic() < deadline:
            time.sleep(rng.uniform(0.0, 0.5))
            doc = self._pick_doc(rng)
            if doc is None:
                break
            arg_url, header_url = self._target(rng, doc)
            named = bool(arg_url or header_url)
            name = _token(rng, prefix, used)
            tool, arguments, mutation, replaces, body = self._plan_call(
                rng, doc, agent_idx, name, col, block_col, row
            )
            if arg_url:
                arguments = dict(arguments)
                arguments["document_url"] = arg_url
            t0 = time.monotonic()
            timeout = False
            disconnected = False
            try:
                result, elapsed = client.call(tool, arguments, document_url=header_url, timeout=CALL_LIMIT_SEC)
            except TimeoutError:
                result, elapsed, timeout = {"status": "error", "code": "TIMEOUT"}, time.monotonic() - t0, True
            except ConnectionError:
                result, elapsed, disconnected = (
                    {"status": "error", "code": "DISCONNECTED"},
                    time.monotonic() - t0,
                    True,
                )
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
                    "disconnected": disconnected,
                    "mutation": mutation,
                    "answer": result,
                }
            )
            if mutation and ok:
                with self.lock:
                    self.authors[name] = "agent%d" % agent_idx
                    if body:
                        self.body_names.setdefault((agent_idx, doc["id"]), []).append(name)
                    if replaces:
                        owned = self.body_names.get((agent_idx, doc["id"])) or []
                        if replaces in owned:
                            owned.remove(replaces)
            if doc["kind"] == "calc":
                row += 2

    def _plan_call(
        self,
        rng: random.Random,
        doc: dict[str, Any],
        agent_idx: int,
        name: str,
        col: str,
        block_col: str,
        row: int,
    ) -> tuple[str, dict[str, Any], bool, str | None, bool]:
        if doc["kind"] == "writer":
            own = list(self.body_names.get((agent_idx, doc["id"])) or [])
            choice = rng.choice(
                ("end_plain", "end_heading", "before", "replace", "comment", "footnote", "style", "get")
            )
            if choice == "replace" and not own:
                choice = "end_plain"
            if choice == "end_plain":
                return "apply_content", {"content": [name], "target": "end"}, True, None, True
            if choice == "end_heading":
                html = "<h1>%s</h1><ul><li>item</li></ul>" % name
                return "apply_content", {"content": [html], "target": "end"}, True, None, True
            if choice == "before":
                return (
                    "apply_content",
                    {"content": [name], "target": "search", "old_content": doc["anchor"], "position": "before"},
                    True,
                    None,
                    True,
                )
            if choice == "replace":
                old = own[-1]
                return (
                    "apply_content",
                    {"content": [name], "target": "search", "old_content": old},
                    True,
                    old,
                    True,
                )
            if choice == "comment":
                return "comment_add", {"content": name, "search": doc["anchor"]}, True, None, False
            if choice == "footnote":
                return "footnote_insert", {"note": "footnote", "text": name, "insert_after": doc["anchor"]}, True, None, False
            if choice == "style":
                target = own[-1] if own else doc["anchor"]
                return (
                    "style_format_text",
                    {"properties": {"CharWeight": 150}, "target": "search", "old_content": target},
                    False,
                    None,
                    False,
                )
            return "get_content", {"scope": "full"}, False, None, False

        choice = rng.choice(("cell", "block", "html", "comment", "style", "chart", "sheet", "read"))
        cell = "%s%d" % (col, row)
        if choice == "cell":
            return "write_range", {"range": [cell], "values": [[name]]}, True, None, False
        if choice == "block":
            other = "%s%d" % (block_col, row)
            return "write_range", {"range": ["%s:%s" % (cell, other)], "values": [[name, "blk"]]}, True, None, False
        if choice == "html":
            return "insert_html", {"cell": cell, "html": "<b>%s</b>" % name}, True, None, False
        if choice == "comment":
            return "cell_comment_add", {"cell": cell, "text": name}, True, None, False
        if choice == "style":
            return "set_style", {"range": [cell], "bold": True}, False, None, False
        if choice == "chart":
            data = "%s%d:%s%d" % (col, row, block_col, row + 1)
            return (
                "chart_upsert",
                {"name": name, "chart_type": "bar", "data_range": data, "title": name},
                True,
                None,
                False,
            )
        if choice == "sheet":
            return "sheet_create", {"sheet": name}, True, None, False
        return "read_range", {"range": [cell]}, False, None, False

    def run_user(self, deadline: float, rng: random.Random) -> None:
        used: set[str] = set()
        actions = ["type", "type", "type", "switch", "bold", "save", "dialog", "close"]
        if self.allow_undo:
            actions.extend(("undo", "redo"))
        while time.monotonic() < deadline:
            live = [doc for doc in self.docs if not doc.get("closed")]
            if not live:
                break
            doc = rng.choice(live)
            try:
                found = _activate(self.env, doc["title"])
            except subprocess.TimeoutExpired:
                self._record_user({"kind": "xdotool_timeout", "doc": doc["id"]})
                continue
            if not found:
                self._record_user({"kind": "no_window", "doc": doc["id"]})
                time.sleep(0.1)
                continue
            action = rng.choice(actions)
            try:
                if action == "type":
                    self._user_type(doc, rng, used)
                elif action == "undo":
                    _xdotool(self.env, "key", "--clearmodifiers", "ctrl+z")
                    self._record_user({"kind": "undo", "doc": doc["id"]})
                    doc["relaxed"] = True
                elif action == "redo":
                    _xdotool(self.env, "key", "--clearmodifiers", "ctrl+y")
                    self._record_user({"kind": "redo", "doc": doc["id"]})
                    doc["relaxed"] = True
                elif action == "bold":
                    _xdotool(self.env, "key", "--clearmodifiers", "ctrl+b")
                    self._record_user({"kind": "bold", "doc": doc["id"]})
                elif action == "save":
                    self._user_save(doc)
                elif action == "dialog":
                    self._user_dialog(doc, rng)
                elif action == "close":
                    self._user_close(doc)
                else:
                    self._record_user({"kind": "switch", "doc": doc["id"]})
            except subprocess.TimeoutExpired:
                self._record_user({"kind": "xdotool_timeout", "doc": doc["id"]})
            time.sleep(rng.uniform(0.05, 0.25))

    def _user_type(self, doc: dict[str, Any], rng: random.Random, used: set[str]) -> None:
        name = _token(rng, "u", used)
        # AutoCorrect's replacement table is on by default
        # (officecfg/registry/schema/org/openoffice/Office/Common.xcs
        # UseReplacementTable). No entry is all digits, and no four-letter
        # entry starts with u, so digits cannot be rewritten.
        word = name + " " + "".join(rng.choice("0123456789") for _idx in range(3))
        delay = str(rng.choice((8, 20, 40, 80)))
        row = 0
        sheet = ""
        if doc["kind"] == "writer":
            # User line is the first paragraph. Home, then ctrl+Down and Left
            # to the end of that paragraph: End is .uno:GoToEndOfLine and stops
            # at a wrap, while ctrl+Down is .uno:GoToNextPara on Linux
            # (officecfg/registry/data/org/openoffice/Office/Accelerators.xcu
            # DOWN_MOD1) and Left steps back. No Return, so a later agent
            # insert at the end cannot glue onto the typed text.
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+Home")
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+Down")
            _xdotool(self.env, "key", "--clearmodifiers", "Left")
            typed = " " + word
            pause_at = rng.randrange(1, max(2, len(typed)))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", typed[:pause_at])
            time.sleep(rng.uniform(0.05, 0.3))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", typed[pause_at:])
        else:
            row = self.calc_rows.get(doc["id"], 1)
            sheet = "Sheet1"
            # Column A, next free cell: Home then Down (row-1) times from A1.
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+Home")
            for _idx in range(row - 1):
                _xdotool(self.env, "key", "--clearmodifiers", "Down")
            pause_at = rng.randrange(1, max(2, len(word)))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[:pause_at])
            time.sleep(rng.uniform(0.05, 0.3))
            _xdotool(self.env, "type", "--delay", delay, "--clearmodifiers", word[pause_at:])
            _xdotool(self.env, "key", "--clearmodifiers", "Return")
            self.calc_rows[doc["id"]] = row + 1
        with self.lock:
            self.authors[name] = "user"
        self._record_user(
            {
                "kind": "type",
                "doc": doc["id"],
                "name": name,
                "text": word,
                "row": row,
                "sheet": sheet,
            }
        )

    def _user_save(self, doc: dict[str, Any]) -> None:
        # Save on a document without a file opens Save As
        # (sfx2/source/doc/guisaveas.cxx CheckStateForSave) and leaves it open.
        if not doc.get("saved"):
            self._record_user({"kind": "save_skipped", "doc": doc["id"]})
            return
        _xdotool(self.env, "key", "--clearmodifiers", "ctrl+s")
        self._record_user({"kind": "save", "doc": doc["id"]})

    def _user_dialog(self, doc: dict[str, Any], rng: random.Random) -> None:
        which = rng.choice(("saveas", "find", "props"))
        if which == "saveas":
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+shift+s")
        elif which == "find":
            _xdotool(self.env, "key", "--clearmodifiers", "ctrl+h")
        else:
            _xdotool(self.env, "key", "--clearmodifiers", "alt+f")
            time.sleep(0.1)
            _xdotool(self.env, "key", "--clearmodifiers", "i")
        opened = _wait_until(lambda: _other_window_is_active(self.env, doc["title"]), DIALOG_WAIT_SEC)
        _xdotool(self.env, "key", "--clearmodifiers", "Escape")
        closed = _wait_until(lambda: _active_window_name(self.env) == doc["title"], DIALOG_WAIT_SEC)
        self._record_user(
            {
                "kind": "dialog",
                "doc": doc["id"],
                "dialog": which,
                "opened": opened,
                "closed": closed,
            }
        )

    def _user_close(self, doc: dict[str, Any]) -> None:
        live = [item for item in self.docs if not item.get("closed")]
        if len(live) < 2:
            return
        _xdotool(self.env, "key", "--clearmodifiers", "ctrl+w")
        # An unchanged document closes at once. The Save question uses
        # Don't Save (sfx2/uiconfig/ui/querysavedialog.ui discard, Do_n't Save),
        # so the mnemonic is alt+n. Press it only when that window is still there.
        _wait_until(
            lambda: _find_window(self.env, doc["title"]) is None
            or _other_window_is_active(self.env, doc["title"]),
            DIALOG_WAIT_SEC,
        )
        if _find_window(self.env, doc["title"]) is not None:
            _xdotool(self.env, "key", "--clearmodifiers", "alt+n")
        gone = _wait_until(lambda: _find_window(self.env, doc["title"]) is None, DIALOG_WAIT_SEC)
        if gone:
            doc["closed"] = True
            doc["user_closed"] = True
        self._record_user({"kind": "close", "doc": doc["id"], "gone": gone})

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
    kinds = [rng.choice(("writer", "calc")) for _idx in range(count)]
    if count > 1 and all(kind == "writer" for kind in kinds):
        kinds[-1] = "calc"
    if count > 1 and all(kind == "calc" for kind in kinds):
        kinds[0] = "writer"
    specs: list[dict[str, Any]] = []
    files_dir.mkdir(parents=True, exist_ok=True)
    for idx, kind in enumerate(kinds):
        saved = rng.random() < 0.5
        doc_id = "d%d" % idx
        title = "WAFuzz-%s-%s" % (seed, doc_id)
        spec: dict[str, Any] = {
            "id": doc_id,
            "kind": kind,
            "title": title,
            "anchor": "ANCHOR%s" % doc_id,
            "user_line": "USER%s" % doc_id,
        }
        if saved:
            suffix = ".odt" if kind == "writer" else ".ods"
            spec["save_path"] = str((files_dir / (title + suffix)).resolve())
        specs.append(spec)
    return specs


def _empty_doc_fields(doc: dict[str, Any]) -> None:
    doc.setdefault("closed", False)
    doc.setdefault("user_closed", False)
    doc.setdefault("relaxed", False)
    doc.setdefault("error", "")
    doc.setdefault("extra", False)
    doc.setdefault("start", "")
    doc.setdefault("end", None)
    doc.setdefault("user_line", "")
    doc.setdefault("undo_steps", [])
    doc.setdefault("after_undo", None)
    doc.setdefault("undo_count", 0)
    doc.setdefault("saved", bool(doc.get("url")))


def _uno_ok(uno: UnoPipe, op: str, timeout: float) -> dict[str, Any]:
    reply = uno.request({"op": op}, timeout=timeout)
    if not reply.get("ok"):
        raise RuntimeError("%s failed: %s" % (op, reply.get("error")))
    return reply


def _merge_snapshot(
    planned: list[dict[str, Any]],
    snap_docs: list[dict[str, Any]],
    *,
    field: str,
) -> list[dict[str, Any]]:
    by_id = {item["id"]: item for item in snap_docs if not item.get("extra")}
    extras = [item for item in snap_docs if item.get("extra")]
    for doc in planned:
        snap = by_id.get(doc["id"])
        if snap is None:
            doc["closed"] = True
            if field == "end":
                doc["end"] = None
            continue
        if snap.get("error"):
            doc["error"] = snap["error"]
            # A dump that failed was never read; empty text would look like lost edits.
            doc[field] = None if field == "end" else (snap.get("text") or "")
        else:
            doc[field] = snap.get("text") or ""
    extra_docs: list[dict[str, Any]] = []
    for item in extras:
        err = item.get("error") or ""
        text = item.get("text") or ""
        extra_docs.append(
            {
                "id": item["id"],
                "kind": item.get("kind") or "writer",
                "closed": False,
                "user_closed": False,
                "relaxed": False,
                "extra": True,
                "error": err,
                "start": text if field == "start" else "",
                "end": (None if err else text) if field == "end" else None,
                "user_line": "",
                "undo_steps": [],
                "after_undo": None,
                "undo_count": 0,
                "saved": False,
            }
        )
    return extra_docs


def _record_from_session(
    session: Session,
    *,
    seed: int,
    extras: list[dict[str, Any]],
    home_dir: Path,
    server_ok: bool,
) -> dict[str, Any]:
    docs = []
    for doc in session.docs:
        _empty_doc_fields(doc)
        docs.append(doc)
    for extra in extras:
        _empty_doc_fields(extra)
        docs.append(extra)
    return {
        "seed": seed,
        "docs": docs,
        "calls": session.calls,
        "user": session.user,
        "pings": session.pings,
        "authors": session.authors,
        "server_ok": server_ok,
        "lo_running": bool(office_pids_for_home(home_dir)),
        "thread_errors": list(session.init_errors) + list(session.thread_errors),
    }


def _session_counts(record: dict[str, Any]) -> tuple[int, dict[str, int], int]:
    edits_ok = 0
    refused: dict[str, int] = {}
    for call in record["calls"]:
        if call["ok"] and call["mutation"]:
            edits_ok += 1
        elif not call["ok"]:
            code = str(call["code"] or "error")
            refused[code] = refused.get(code, 0) + 1
    words = sum(1 for action in record["user"] if action["kind"] == "type")
    return edits_ok, refused, words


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
    allow_undo = (seed % UNDO_SKIP_EVERY) != 0
    session = Session(env=env, uno=uno, base_url=base_url, allow_undo=allow_undo)
    extras: list[dict[str, Any]] = []
    try:
        specs = _plan_docs(rng, files_dir, seed)
        created = uno.request({"op": "create_docs", "docs": specs}, timeout=30)
        if not created.get("ok"):
            record = {
                "seed": seed,
                "lo_running": bool(office_pids_for_home(home_dir)),
                "server_ok": False,
                "docs": [],
                "calls": [],
                "user": [],
                "pings": [],
                "authors": {},
                "thread_errors": [],
            }
            return record, ["could not create documents: %s" % created.get("error")]
        session.docs = created["docs"]
        for doc in session.docs:
            _empty_doc_fields(doc)
        start = _uno_ok(uno, "snapshot", 15)
        extras = _merge_snapshot(session.docs, start.get("docs") or [], field="start")
        extra_start = {item["id"]: item for item in extras}

        deadline = time.monotonic() + SESSION_SEC
        agent_count = rng.randint(2, 3)

        def _agent(idx: int) -> None:
            try:
                session.run_agent(idx, deadline, random.Random("%s-agent-%s" % (seed, idx)))
            except Exception as exc:
                with session.lock:
                    session.thread_errors.append("agent%d thread died: %s" % (idx, exc))

        def _user() -> None:
            try:
                session.run_user(deadline, random.Random("%s-user" % seed))
            except Exception as exc:
                with session.lock:
                    session.thread_errors.append("user thread died: %s" % exc)

        def _ping() -> None:
            try:
                session.ping_loop(deadline)
            except Exception as exc:
                with session.lock:
                    session.thread_errors.append("ping thread died: %s" % exc)

        threads = [
            threading.Thread(target=_agent, args=(idx,), name="mcp-agent-%d" % idx)
            for idx in range(agent_count)
        ]
        user_thread = threading.Thread(target=_user, name="mcp-user")
        ping_thread = threading.Thread(target=_ping, name="mcp-ping")
        for thread in threads:
            thread.start()
        user_thread.start()
        ping_thread.start()
        for thread in threads:
            thread.join()
        user_thread.join()
        ping_thread.join()

        _uno_ok(uno, "refresh_open", 10)
        end = _uno_ok(uno, "snapshot", 15)
        end_extras = _merge_snapshot(session.docs, end.get("docs") or [], field="end")
        extras = []
        for item in end_extras:
            started = extra_start.get(item["id"]) or {}
            item["start"] = started.get("start") or ""
            item["error"] = item["error"] or started.get("error") or ""
            extras.append(item)
        # Start-up extras that vanished still need to be in the record for unnamed edits.
        end_ids = {item["id"] for item in extras}
        for item in extra_start.values():
            if item["id"] not in end_ids:
                gone = dict(item)
                gone["end"] = None
                gone["closed"] = True
                extras.append(gone)

        undone = _uno_ok(uno, "undo_all", 60)
        undo_by_id = {item["id"]: item for item in undone.get("docs") or []}
        for doc in session.docs + extras:
            if doc.get("closed"):
                doc["undo_steps"] = []
                doc["after_undo"] = None
                doc["undo_count"] = 0
                continue
            info = undo_by_id.get(doc["id"]) or {}
            if info.get("error"):
                doc["error"] = info["error"]
                doc["undo_steps"] = []
                doc["after_undo"] = None
                doc["undo_count"] = 0
                continue
            doc["undo_steps"] = [{"after": step["after"]} for step in info.get("steps") or []]
            doc["after_undo"] = info.get("after")
            doc["undo_count"] = int(info.get("undo_count") or 0)

        health = McpClient(base_url)
        record = _record_from_session(
            session,
            seed=seed,
            extras=extras,
            home_dir=home_dir,
            server_ok=health.health(PING_LIMIT_SEC),
        )
        problems = check_session(record)
        if not problems:
            try:
                uno.request({"op": "close_all"}, timeout=15)
            except Exception:
                pass
        return record, problems
    except Exception as exc:
        try:
            server_ok = McpClient(base_url).health(PING_LIMIT_SEC)
        except Exception:
            server_ok = False
        record = _record_from_session(
            session,
            seed=seed,
            extras=extras,
            home_dir=home_dir,
            server_ok=server_ok,
        )
        problems = ["session crashed: %s" % exc]
        try:
            if record["docs"]:
                problems.extend(check_session(record))
        except Exception:
            pass
        return record, problems


class Office:
    def __init__(
        self,
        *,
        env: dict[str, str],
        home_dir: Path,
        lo_python: str,
        port: int,
        out_dir: Path,
    ) -> None:
        self.env = env
        self.home_dir = home_dir
        self.lo_python = lo_python
        self.port = port
        self.out_dir = out_dir
        self.soffice_proc: subprocess.Popen[bytes] | None = None
        self.uno: UnoPipe | None = None
        self.helper_err: Any = None
        self.accept = ""
        soffice = find("soffice")
        if soffice is None:
            raise RuntimeError("LibreOffice soffice not found")
        self.soffice = soffice

    def start(self) -> None:
        self.stop()
        pipe_name = "wafuzz" + os.urandom(4).hex()
        self.accept = "pipe,name=%s;urp;" % pipe_name
        client = McpClient("http://127.0.0.1:%d" % self.port)
        # A new profile ends LibreOffice's first start with exit code 81.
        healthy = False
        for attempt in range(3):
            self.soffice_proc = _start_soffice(self.soffice, self.env, self.accept)
            deadline = time.monotonic() + 8.0
            code = None
            while time.monotonic() < deadline:
                code = self.soffice_proc.poll()
                if code is not None:
                    break
                if client.health(0.5):
                    healthy = True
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
        err_path = self.out_dir / "uno-helper.stderr"
        self.helper_err = err_path.open("a", encoding="utf-8")
        helper = subprocess.Popen(
            [self.lo_python, str(REPO_ROOT / "scripts" / "mcp_live_fuzz_uno.py"), self.accept],
            env=helper_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.helper_err,
            text=True,
            bufsize=1,
        )
        self.uno = UnoPipe(helper)
        if not healthy and not _wait_health(client, 45):
            raise RuntimeError("MCP server did not become healthy")

    def stop(self) -> None:
        if self.uno is not None:
            self.uno.close()
            self.uno = None
        stop_home_office(self.home_dir)
        if self.soffice_proc is not None:
            stop_process(self.soffice_proc)
            self.soffice_proc = None
        if self.helper_err is not None:
            self.helper_err.close()
            self.helper_err = None

    def alive(self) -> bool:
        return bool(office_pids_for_home(self.home_dir))


def _run_in_xvfb(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = out_dir / "home"
    debug_log_path = profile_dir(home_dir) / "user" / "config" / "writeragent_debug.log"
    files_dir = out_dir / "docs"
    env = isolated_env(home_dir)
    # Alt-letter dialog keys need an English LibreOffice UI. setdefault would
    # leave a German, Spanish, Japanese or Polish LANG from the host in place.
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    wm = start_openbox(env)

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
    office = Office(
        env=env,
        home_dir=home_dir,
        lo_python=args.lo_python,
        port=int(args.port),
        out_dir=out_dir,
    )

    try:
        office.start()
        while True:
            if replay_tries > 0:
                if tries_done >= replay_tries:
                    break
            elif total_run > 0 and time.time() >= deadline:
                break
            try:
                if not office.alive() or office.uno is None:
                    office.start()
                debug_offset = debug_log_path.stat().st_size if debug_log_path.is_file() else 0
                record, problems = run_session(
                    seed=current_seed,
                    env=env,
                    uno=office.uno,
                    base_url="http://127.0.0.1:%d" % int(args.port),
                    files_dir=files_dir,
                    home_dir=home_dir,
                )
            except Exception as exc:
                record = {
                    "seed": current_seed,
                    "docs": [],
                    "calls": [],
                    "user": [],
                    "pings": [],
                    "authors": {},
                    "server_ok": False,
                    "lo_running": False,
                    "thread_errors": [],
                }
                problems = ["session crashed: %s" % exc]
                debug_offset = 0
            total_run += 1
            tries_done += 1
            edits_ok, refused, words = (0, {}, 0)
            if record.get("calls") is not None and record.get("user") is not None:
                try:
                    edits_ok, refused, words = _session_counts(record)
                except Exception:
                    pass
            counts = "edits_ok=%s refused=%s words=%s" % (edits_ok, refused, words)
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
                print(
                    "MCP_LIVE_FUZZ seed=%s FAIL %s %s -> %s" % (current_seed, counts, problems, fail_path),
                    flush=True,
                )
                office.stop()
            else:
                print("MCP_LIVE_FUZZ seed=%s ok %s" % (current_seed, counts), flush=True)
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
    _disable_capital_at_start_sentence(profile)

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
