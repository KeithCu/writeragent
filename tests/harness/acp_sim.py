# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend ACP agent for sidebar thread-order runs.

Send, Stop, Clear, the drain, ``ACPBackend``, and ``ACPConnection`` stay real.
The CLI is a scheduler process with 64 KB pipes. The sidebar host is
:mod:`tests.harness.chat_sim`.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
import subprocess
import types
from typing import Any
from unittest.mock import patch

from plugin.acp import acp_backend, acp_connection
from plugin.acp.registry import AGENT_BACKEND_REGISTRY
from plugin.chatbot import panel_events, send_handlers
from plugin.chatbot.chat_session import OPEN_TRANSCRIPT
from plugin.framework import config as config_mod
from plugin.framework.i18n import _
from tests.harness.chat_sim import (
    Chat,
    ChatWorld,
    FakeContext,
    _ScenarioSpec,
    _click_clear,
    _click_send,
    _click_stop,
    _close_panel,
    _config_table,
    _note_click,
    _wait_idle,
    check_quiet_world,
    world,
)
from tests.harness.order_runs import OrderRun
from tests.harness.thread_scheduler import Deadlock, Scheduler

_PIPE_CAP = 64 * 1024
_LINE_MAX = 4096
_INIT_SEC = 5.0
_SESSION_SEC = 8.0
_PROMPT_SILENCE_SEC = 30.0
_STOP_END_SEC = 1.0
_DEAD_NOTICE_SEC = 3.0
_CLOSE_GONE_SEC = 6.0
_AWAY_BOX_SEC = 45.0
_IDLE_POLL_SEC = 0.020
_SEND_LIMIT_SEC = 60.0
_SILENCE_AFTER_BOX_SEC = 30.0
_MANUAL = "ACP-SIM-MANUAL"
_APPROVAL_TITLE = "Agent requests approval"
_BACKENDS = ("hermes", "grok", "antigravity")
_MODELS = ("sim-a", "sim-b", "")
_DOC_URLS = (
    "file:///tmp/acp-docs/one.odt",
    "file:///tmp/acp-docs/two.odt",
    "file:///tmp/acp-docs/three.odt",
)
_AFTER_SEND_SEC = (0.0, 0.4, 1.0, 2.0, 3.0, 4.0)
_PAUSE_SEC = (0.0, 0.050, 0.150, 0.400, 1.000)
_SLOW_SEC = (0.200, 0.600, 1.200)
_CANCEL_LATE_SEC = (0.200, 1.000, 2.000, 3.000)
_LONG_TAIL = '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"LONG-TAIL-LEAK"}}}}'
_EMOJI_HI = "\ud83d"
_EMOJI_LO = "\ude00"
_EMOJI = "😀"
_SUCCESS_ENDS = ("done", "blocks", "done_exit", "two", "tokens")
_FAIL_ENDS = ("error", "refusal", "crash", "stdout", "silence", "banner")
_ACP_MODULES = (acp_backend, acp_connection)
_ACP_LINE_FILES = (os.path.realpath(acp_backend.__file__), os.path.realpath(acp_connection.__file__))
_ACTIVE: list[AcpWorld | None] = [None]
_NEXT_PID = 4000


def _acp() -> AcpWorld:
    held = _ACTIVE[0]
    assert held is not None
    return held


class _BytePipe:
    """A 64 KB byte pipe. A full write or an empty read waits on the scheduler."""

    def __init__(self, sched: Scheduler, name: str) -> None:
        self._sched = sched
        self._name = name
        self._buf = bytearray()
        self._wclosed = False
        self._rclosed = False

    def _wake_ready(self) -> bool:
        return bool(self._buf) or self._wclosed or self._rclosed

    def write(self, data: bytes) -> int:
        if self._wclosed or self._rclosed:
            raise ValueError("I/O operation on closed file")
        view = memoryview(data)
        written = 0
        while written < len(data):
            self._sched.block(lambda: len(self._buf) < _PIPE_CAP or self._wclosed or self._rclosed, None, f"{self._name}.write")
            if self._wclosed or self._rclosed:
                raise ValueError("I/O operation on closed file")
            room = _PIPE_CAP - len(self._buf)
            take = min(room, len(data) - written)
            self._buf.extend(view[written : written + take])
            written += take
        return written

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self._wclosed = True
        self._rclosed = True

    def readline(self, limit: int = -1) -> bytes:
        cap = None if limit is None or limit < 0 else int(limit)
        out = bytearray()
        while True:
            self._sched.block(self._wake_ready, None, f"{self._name}.readline")
            if not self._buf:
                return bytes(out)
            if cap is not None and len(out) >= cap:
                return bytes(out)
            byte = self._buf[0:1]
            del self._buf[0]
            out.extend(byte)
            if byte == b"\n":
                return bytes(out)
            if cap is not None and len(out) >= cap:
                return bytes(out)


class _FakePopen:
    """``Popen`` stand-in: pipes, ``poll``, ``wait``, and ``kill``."""

    def __init__(self, agent: PretendAgent) -> None:
        self.agent = agent
        self.stdin = agent.stdin
        self.stdout = agent.stdout
        self.stderr = agent.stderr
        self.pid = agent.pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else self.agent.sched.now + max(0.0, float(timeout))
        ok = self.agent.sched.block(lambda: self.returncode is not None, deadline, f"wait({self.pid})")
        if not ok:
            raise subprocess.TimeoutExpired(cmd=self.agent.cmd_line, timeout=timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        self.agent.die(9)


class _EmptyTail:
    def text(self) -> str:
        return ""

    def finish_text(self, timeout: float = 1.0) -> str:
        del timeout
        return ""


class FakeManagedSubprocess:
    """``ManagedSubprocess`` stand-in that starts a :class:`PretendAgent`."""

    def __init__(self, cmd_line: list[str], env: dict[str, str] | None = None, cwd: str | None = None, command_wrapper: Any = None, **kwargs: Any) -> None:
        del env, cwd, command_wrapper, kwargs
        self._cmd_line = list(cmd_line)
        self._proc: _FakePopen | None = None
        self.stderr_tail = _EmptyTail()

    @property
    def popen(self) -> _FakePopen | None:
        return self._proc

    @property
    def pid(self) -> int | None:
        return None if self._proc is None else self._proc.pid

    def start(self) -> None:
        if self._proc is not None:
            raise RuntimeError("ManagedSubprocess is single-use")
        world = _acp()
        agent = PretendAgent(world, self._cmd_line)
        world.agents.append(agent)
        now = world.sched.now
        # A sidebar that just closed may still be killing its CLI. Count those
        # as still owning a process so a neighbour's new start is not a leak.
        owned = 0
        for chat in world.chat_world.chats.values():
            if not chat.closed:
                owned += 1
                continue
            closed = world.closed_at.get(chat.letter)
            if closed is not None and now - closed <= _CLOSE_GONE_SEC + 1e-9:
                owned += 1
        live = len(world.live_agents())
        # A leftover CLI from a skipped shutdown is still alive when the next
        # sidebar agent starts, so the count has to be taken here.
        if live > owned:
            world.violations.append(f"{live} live agents for {owned} open sidebar(s)")
        self._proc = agent.popen
        agent.start()

    def unregister(self) -> None:
        return None


@dataclass
class PromptRecord:
    """One ``session/prompt`` the pretend agent saw."""

    agent: PretendAgent
    session_id: str
    question: str
    prompt_text: str
    backend_id: str
    model: str
    document_url: str
    mcp_on: bool
    had_manual: bool
    texts: list[str] = field(default_factory=list)
    ended: str = ""
    cancel_count: int = 0
    running_cancels: int = 0
    started_at: float = 0.0
    log_pos: int = 0
    req_id: Any = None
    ended_at: float | None = None
    reply_swallowed: bool = False
    reply_delivered: bool = False


@dataclass
class PermissionRecord:
    req_id: Any
    title: str
    agent: PretendAgent
    prompt: PromptRecord | None = None
    answers: list[Any] = field(default_factory=list)
    waited: bool = False
    log_pos: int = 0
    end_pos: int = 0
    asked_at: float = 0.0
    swallowed: bool = False
    box: dict[str, Any] | None = None


@dataclass
class FsRequest:
    pid: int
    req_id: Any
    agent: PretendAgent
    prompt: PromptRecord | None
    asked_at: float = 0.0
    swallowed: bool = False


@dataclass
class SendSnap:
    """Answer, painted transcript, and stored rows for one send, taken before Clear."""

    answer: str
    painted: str
    stored: str


class PretendAgent:
    """JSON-RPC agent on scheduler pipes. Each prompt runs on its own thread."""

    def __init__(self, world: AcpWorld, cmd_line: list[str]) -> None:
        global _NEXT_PID
        self.world = world
        self.sched = world.sched
        self.cmd_line = cmd_line
        self.pid = _NEXT_PID
        _NEXT_PID += 1
        self.stdin = _BytePipe(self.sched, f"stdin-{self.pid}")
        self.stdout = _BytePipe(self.sched, f"stdout-{self.pid}")
        self.stderr = _BytePipe(self.sched, f"stderr-{self.pid}")
        self.popen = _FakePopen(self)
        self.alive = True
        self.backend_id = _backend_from_cmd(cmd_line)
        self.session_n = 0
        self.session_id = ""
        self.model = ""
        self.models: list[dict[str, str]] = []
        self.pending_client: dict[Any, dict[str, Any]] = {}
        self.next_agent_id = 1000
        self.prompts: list[PromptRecord] = []
        self.current_prompt: PromptRecord | None = None
        self.cancel_plan = "obeys"
        self.start_plan = "ok"
        self.init_plan = "ok"
        self.session_plan = "ok"
        self.model_plan = "ok"
        self.raw_out = bytearray()
        self.model_failed_sessions: set[str] = set()
        self._choose_plans()

    def _choose_plans(self) -> None:
        if self.world.calm:
            self.start_plan = "slow" if self.sched.choose(4, "start") == 0 else "ok"
            return
        # Most agents complete the handshake so prompts, endings, and cancel
        # plans actually run. At most one of start / initialize / session/new /
        # set_model is faulty, and only on about one agent in three.
        self.cancel_plan = ("obeys", "late", "ignores", "more_text", "error", "hangs")[self.sched.choose(6, "cancel")]
        if self.sched.choose(3, "agent_fault") != 0:
            # About half of the agents that handshake cleanly still pause, or
            # send an update or permission before the reply, so Stop and close
            # can land while a step is slow but will succeed.
            if self.sched.choose(2, "handshake_extra") != 0:
                return
            step = self.sched.choose(4, "extra_step")
            if step == 0:
                self.start_plan = "slow"
            elif step == 1:
                self.init_plan = ("slow", "update", "permission")[self.sched.choose(3, "init_extra")]
            elif step == 2:
                self.session_plan = ("slow", "update", "permission", "odd_models")[self.sched.choose(4, "session_extra")]
            else:
                self.model_plan = ("slow", "update", "permission")[self.sched.choose(3, "model_extra")]
            return
        which = self.sched.choose(4, "fault_which")
        if which == 0:
            self.start_plan = ("exit", "silent")[self.sched.choose(2, "start_fault")]
        elif which == 1:
            self.init_plan = ("silent", "error", "crash")[self.sched.choose(3, "init_fault")]
        elif which == 2:
            self.session_plan = ("silent", "error", "crash", "blank")[self.sched.choose(4, "session_fault")]
        else:
            self.model_plan = ("silent", "error", "crash")[self.sched.choose(3, "model_fault")]

    def start(self) -> None:
        self.sched.spawn(self._run, f"acp-agent-{self.pid}")

    def die(self, code: int = 1) -> None:
        if not self.alive:
            return
        self.alive = False
        self.popen.returncode = code
        self.world.deaths.append((self.sched.now, self.pid))
        self.stdin.close()
        self.stdout.close()
        self.stderr.close()
        for waiter in self.pending_client.values():
            waiter["event"].set()
        self.world.chat_world.record(f"t={self.sched.now:.3f} agent {self.pid} died code={code}")

    def _write_stdout(self, data: bytes) -> bool:
        if not self.alive:
            return False
        try:
            self.stdout.write(data)
        except ValueError:
            return False
        self.raw_out.extend(data)
        return True

    def _write_msg(self, msg: dict[str, Any]) -> bool:
        """Write one JSON-RPC line. False when it never fully left, or the reader cannot parse it."""
        raw = (json.dumps(msg, ensure_ascii=True) + "\n").encode("utf-8")
        if self.sched.choose(12, "split_msg") == 0 and len(raw) > 4:
            cut = 1 + self.sched.choose(len(raw) - 2, "split_at")
            if not self._write_stdout(raw[:cut]):
                return False
            pause = _PAUSE_SEC[self.sched.choose(len(_PAUSE_SEC), "split_pause")]
            if pause > 0.0:
                self.sched.sleep(pause)
            if not self._write_stdout(raw[cut:]):
                return False
        elif not self._write_stdout(raw):
            return False
        # Another prompt thread can write between the parts of a line. The
        # reader still sees the message when the combined line parses to it.
        if self.raw_out != raw and not self.raw_out.endswith(b"\n" + raw):
            if not self._combined_line_delivered(msg):
                self.world.note_swallowed(self, msg)
                return False
        return True

    def _combined_line_delivered(self, msg: dict[str, Any]) -> bool:
        """True when the last stdout line still parses to ``msg``."""
        body = bytes(self.raw_out)
        if body.endswith(b"\n"):
            body = body[:-1]
        prev = body.rfind(b"\n")
        line = body[prev + 1 :].decode("utf-8", errors="replace").strip()
        accepted = acp_connection._accept_message(line)
        return accepted is not None and accepted.get("id") == msg.get("id") and accepted.get("method") == msg.get("method")

    def _reply(self, req_id: Any, result: Any = None, error: Any = None) -> bool:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        delivered = self._write_msg(msg)
        rec = next((p for p in self.prompts if p.req_id == req_id), None)
        if rec is not None:
            if delivered:
                rec.reply_delivered = True
            else:
                rec.reply_swallowed = True
        return delivered

    def _run(self) -> None:
        if self.start_plan == "slow":
            self.sched.sleep(_SLOW_SEC[self.sched.choose(len(_SLOW_SEC), "start_slow")])
        if self.start_plan == "exit":
            self.die(1)
            return
        if self.start_plan == "silent":
            while self.alive:
                raw = self.stdin.readline()
                if not raw:
                    return
            return
        while self.alive:
            raw = self.stdin.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            self._dispatch(msg)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method is None and req_id is not None:
            waiter = self.pending_client.pop(req_id, None)
            if waiter is not None:
                waiter["msg"] = msg
                waiter["event"].set()
            rec = self.world.permissions.get((self.pid, req_id))
            payload = msg.get("result") if "result" in msg else msg.get("error")
            if rec is not None:
                rec.answers.append(payload)
                rec.end_pos = self.world.log_pos
            self.world.client_answers.setdefault((self.pid, req_id), []).append(payload)
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            self._handle_initialize(req_id)
            return
        if method == "session/new":
            self._handle_session_new(req_id, params)
            return
        if method in ("session/set_model", "session/set_config_option"):
            self._handle_set_model(req_id, params)
            return
        if method == "session/prompt":
            self.sched.spawn(lambda: self._handle_prompt(req_id, params), f"acp-prompt-{self.pid}-{req_id}")
            return
        if method == "session/cancel":
            self._handle_cancel(params)
            return

    def _handshake_fault(self, plan: str, req_id: Any, method: str) -> bool:
        """Apply a handshake fault. True when the caller must not send a normal reply."""
        if plan == "ok":
            return False
        if plan == "slow":
            self.sched.sleep(_SLOW_SEC[self.sched.choose(len(_SLOW_SEC), f"{method}_slow")])
            return False
        if plan == "silent":
            if method == "set_model":
                self.model_failed_sessions.add(self.session_id)
            return True
        if plan == "error":
            if method == "set_model":
                self.model_failed_sessions.add(self.session_id)
            self._reply(req_id, error={"code": -32000, "message": f"{method} failed"})
            return True
        if plan == "crash":
            if method == "set_model":
                self.model_failed_sessions.add(self.session_id)
            self.die(1)
            return True
        if plan == "blank" and method == "session":
            self._reply(req_id, {"sessionId": ""})
            return True
        if plan == "update":
            self._notify_text("pre-answer")
            return False
        if plan == "permission":
            self._ask_permission(wait=False, title=f"{method}-perm")
            return False
        if plan == "odd_models":
            return False
        return False

    def _handle_initialize(self, req_id: Any) -> None:
        if self._handshake_fault(self.init_plan, req_id, "initialize"):
            return
        self._reply(req_id, {"protocolVersion": 1, "agentCapabilities": {}})

    def _session_models(self) -> dict[str, Any]:
        kind = 0 if self.world.calm else self.sched.choose(5, "model_list")
        if self.session_plan == "odd_models":
            kind = 1 + self.sched.choose(4, "odd_models")
        if kind == 0:
            self.models = [{"modelId": "sim-a", "name": "Sim A"}, {"modelId": "sim-b", "name": "Sim B"}]
            return {"availableModels": self.models, "currentModelId": "sim-a"}
        if kind == 1:
            self.models = []
            return {"availableModels": [], "currentModelId": ""}
        if kind == 2:
            self.models = [{"modelId": "sim-a", "name": "Sim A"}]
            return {"availableModels": "nope"}
        if kind == 3:
            self.models = [{"name": "no-id"}, {"modelId": "sim-b", "name": "Sim B"}]
            return {"availableModels": self.models, "currentModelId": "sim-b"}
        self.models = [{"modelId": "sim-a", "name": "Sim A"}, {"modelId": "sim-a", "name": "Dup"}]
        return {"availableModels": self.models, "currentModelId": "sim-a"}

    def _handle_session_new(self, req_id: Any, params: dict[str, Any]) -> None:
        self.world.session_news.append(
            {
                "pid": self.pid,
                "mcp": params.get("mcpServers"),
                "t": self.sched.now,
                "pos": self.world.log_pos,
            }
        )
        if self._handshake_fault(self.session_plan, req_id, "session"):
            return
        self.session_n += 1
        self.session_id = f"sess-{self.pid}-{self.session_n}"
        models = self._session_models()
        offered = []
        available = models.get("availableModels")
        if isinstance(available, list):
            offered = [str(item.get("modelId") or "") for item in available if isinstance(item, dict)]
        for item in reversed(self.world.session_news):
            if item.get("pid") == self.pid and "session_id" not in item:
                item["session_id"] = self.session_id
                item["offered"] = offered
                break
        self.model = str(models.get("currentModelId") or "")
        self._reply(req_id, {"sessionId": self.session_id, "models": models})

    def _handle_set_model(self, req_id: Any, params: dict[str, Any]) -> None:
        if self._handshake_fault(self.model_plan, req_id, "set_model"):
            return
        chosen = str(params.get("modelId") or params.get("value") or "")
        if chosen:
            self.model = chosen
        self._reply(req_id, {})

    def _prompt_text(self, params: dict[str, Any]) -> str:
        parts: list[str] = []
        prompt = params.get("prompt")
        if isinstance(prompt, list):
            for block in prompt:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
        return "".join(parts)

    def _question_from_prompt(self, text: str) -> str:
        for token in text.replace("\n", " ").split():
            if "-q" in token and token[0] in "AB":
                return token.strip()
        return ""

    def _handle_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        text = self._prompt_text(params)
        question = self._question_from_prompt(text)
        settings = self.world.settings
        rec = PromptRecord(
            agent=self,
            session_id=str(params.get("sessionId") or ""),
            question=question,
            prompt_text=text,
            backend_id=self.backend_id,
            model=self.model,
            document_url=self.world.url_for_question(question),
            mcp_on=bool(settings.get("mcp.mcp_enabled")),
            had_manual=_MANUAL in text,
            started_at=self.sched.now,
            log_pos=self.world.log_pos,
            req_id=req_id,
        )
        self.prompts.append(rec)
        self.current_prompt = rec
        self.world.prompts.append(rec)
        self.world.chat_world.record(f"t={self.sched.now:.3f} prompt {self.pid} {question!r} backend={self.backend_id} model={self.model}")
        n_steps = 1 + (0 if self.world.calm else self.sched.choose(5, "n_steps"))
        piece_i = 0
        cancelled = False
        for _step in range(n_steps):
            if not self.alive:
                rec.ended = "crash"
                rec.ended_at = self.sched.now
                return
            if rec.cancel_count and not cancelled:
                cancelled = True
                if self._after_cancel(req_id, rec):
                    return
            kind = self.sched.choose(9, "step_kind")
            if self.world.calm and kind not in (0, 4):
                kind = 0
            if kind == 0:
                piece = f"{question}.{piece_i}" if question else f"anon.{piece_i}"
                piece_i += 1
                if self._notify_text(piece):
                    rec.texts.append(piece)
            elif kind == 1:
                self._notify_thought(f"think-{question}-{piece_i}")
            elif kind == 2:
                self._notify_tool(question, piece_i)
            elif kind == 3:
                hi_ok = self._notify_text(_EMOJI_HI)
                lo_ok = self._notify_text(_EMOJI_LO)
                if hi_ok and lo_ok:
                    rec.texts.append(_EMOJI)
            elif kind == 4:
                self._ask_permission(wait=self.sched.choose(2, "perm_wait") == 0, title=f"perm-{question}-{piece_i}", prompt=rec)
            elif kind == 5:
                self._ask_fs(rec)
            elif kind == 6:
                self._write_junk()
            else:
                pause = _PAUSE_SEC[self.sched.choose(len(_PAUSE_SEC), "prompt_pause")]
                if pause > 0.0:
                    self.sched.sleep(pause)
        if rec.cancel_count:
            if self._after_cancel(req_id, rec):
                return
        end = "done" if self.world.calm else ("done", "error", "refusal", "tokens", "crash", "stdout", "silence", "blocks", "done_exit", "two", "banner")[self.sched.choose(11, "prompt_end")]
        self._finish_prompt(req_id, rec, end, piece_i)

    def _mark_end(self, rec: PromptRecord, ended: str) -> None:
        # A later reply can still reach WriterAgent after an earlier one was
        # glued to a half line, so silence only when no reply got through.
        if rec.reply_swallowed and not rec.reply_delivered:
            rec.ended = "silence"
        else:
            rec.ended = ended
        rec.ended_at = self.sched.now

    def _after_cancel(self, req_id: Any, rec: PromptRecord) -> bool:
        plan = "obeys" if self.world.calm else self.cancel_plan
        if plan == "obeys":
            self._reply(req_id, {"stopReason": "cancelled"})
            self._mark_end(rec, "cancelled")
            return True
        if plan == "late":
            self.sched.sleep(_CANCEL_LATE_SEC[self.sched.choose(len(_CANCEL_LATE_SEC), "cancel_late")])
            self._reply(req_id, {"stopReason": "cancelled"})
            self._mark_end(rec, "cancelled")
            return True
        if plan == "more_text":
            extra = f"{rec.question}.late"
            if self._notify_text(extra):
                rec.texts.append(extra)
            self._reply(req_id, {"stopReason": "cancelled"})
            self._mark_end(rec, "cancelled")
            return True
        if plan == "error":
            self._reply(req_id, error={"code": -32000, "message": "cancelled with error"})
            self._mark_end(rec, "error")
            return True
        if plan == "hangs":
            rec.ended = "hangs"
            while self.alive:
                self.sched.sleep(0.5)
            rec.ended_at = self.sched.now
            return True
        return False

    def _finish_prompt(self, req_id: Any, rec: PromptRecord, end: str, piece_i: int) -> None:
        if end == "done":
            if not rec.texts:
                piece = f"{rec.question}.{piece_i}" if rec.question else "anon.0"
                if self._notify_text(piece):
                    rec.texts.append(piece)
            self._reply(req_id, {"stopReason": "end_turn"})
        elif end == "error":
            self._reply(req_id, error={"code": -32000, "message": "prompt failed"})
        elif end == "refusal":
            self._reply(req_id, {"stopReason": "refusal"})
        elif end == "tokens":
            self._reply(req_id, {"stopReason": "max_tokens"})
        elif end == "crash":
            rec.ended = "crash"
            rec.ended_at = self.sched.now
            self.die(1)
            return
        elif end == "stdout":
            rec.ended = "stdout"
            rec.ended_at = self.sched.now
            self.stdout.close()
            return
        elif end == "silence":
            rec.ended = "silence"
            while self.alive:
                self.sched.sleep(1.0)
            rec.ended_at = self.sched.now
            return
        elif end == "blocks":
            piece = f"{rec.question}.blk" if rec.question else "anon.blk"
            delivered = self._reply(req_id, {"stopReason": "end_turn", "contentBlocks": [{"type": "text", "text": piece}]})
            if delivered:
                rec.texts.append(piece)
        elif end == "done_exit":
            if not rec.texts:
                piece = f"{rec.question}.0"
                if self._notify_text(piece):
                    rec.texts.append(piece)
            self._reply(req_id, {"stopReason": "end_turn"})
            self._mark_end(rec, "done_exit")
            self.die(0)
            return
        elif end == "two":
            # The first reply ends the turn. Mark it ended before a split
            # second reply can pause, or the next prompt looks overlapping.
            if self._reply(req_id, {"stopReason": "end_turn"}):
                self._mark_end(rec, end)
                self._reply(req_id, {"stopReason": "end_turn"})
                return
            self._reply(req_id, {"stopReason": "end_turn"})
        else:
            banner = acp_backend._AGENT_TERMINATED
            if self._notify_text(banner):
                rec.texts.append(banner)
            self._reply(req_id, {"stopReason": "end_turn"})
            end = "banner"
        self._mark_end(rec, end)

    def _handle_cancel(self, params: dict[str, Any]) -> None:
        del params
        rec = self.current_prompt
        if rec is None:
            return
        rec.cancel_count += 1
        # A Stop that lands after this prompt already returned is charged to
        # current_prompt even though that prompt is no longer running.
        if rec.ended_at is None:
            rec.running_cancels += 1
        self.world.chat_world.record(f"t={self.sched.now:.3f} cancel {self.pid} n={rec.cancel_count}")

    def _notify_text(self, text: str) -> bool:
        return self._write_msg(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": self.session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}},
            }
        )

    def _notify_thought(self, text: str) -> None:
        self._write_msg(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": self.session_id, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}}},
            }
        )

    def _notify_tool(self, question: str, idx: int) -> None:
        call_id = f"tool-{self.pid}-{idx}"
        self._write_msg(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": self.session_id,
                    "update": {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": f"lookup-{question}", "kind": "read", "status": "pending", "rawInput": {"q": question}},
                },
            }
        )
        self._write_msg(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": self.session_id,
                    "update": {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed", "content": {"type": "text", "text": f"tool-result-{question}"}},
                },
            }
        )

    def _ask_permission(self, *, wait: bool, title: str, prompt: PromptRecord | None = None) -> None:
        req_id = self.next_agent_id
        self.next_agent_id += 1
        unique = f"{title}-{req_id}"
        rec = PermissionRecord(
            req_id=req_id,
            title=unique,
            agent=self,
            prompt=prompt,
            waited=wait,
            log_pos=self.world.log_pos,
            asked_at=self.sched.now,
        )
        self.world.permissions[(self.pid, req_id)] = rec
        event = self.sched.threading_facade(passthrough=True).Event()
        self.pending_client[req_id] = {"event": event, "msg": None}
        delivered = self._write_msg(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": self.session_id,
                    "toolCall": {"toolCallId": f"tc-{req_id}", "title": unique, "kind": "edit"},
                    "options": [
                        {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            }
        )
        rec.swallowed = not delivered
        # A split write can take up to a second, and WriterAgent can only answer
        # once the whole line has arrived.
        rec.asked_at = self.sched.now
        if wait:
            while self.alive and not event.is_set():
                if prompt is not None and prompt.cancel_count:
                    break
                event.wait(0.2)

    def _ask_fs(self, prompt: PromptRecord) -> None:
        req_id = self.next_agent_id
        self.next_agent_id += 1
        event = self.sched.threading_facade(passthrough=True).Event()
        self.pending_client[req_id] = {"event": event, "msg": None}
        req = FsRequest(pid=self.pid, req_id=req_id, agent=self, prompt=prompt)
        self.world.fs_requests.append(req)
        delivered = self._write_msg({"jsonrpc": "2.0", "id": req_id, "method": "fs/read_text_file", "params": {"path": "/tmp/nope"}})
        req.swallowed = not delivered
        req.asked_at = self.sched.now
        while self.alive and not event.is_set():
            if prompt.cancel_count:
                break
            event.wait(0.2)

    def _write_junk(self) -> None:
        kind = self.sched.choose(7, "junk")
        if kind == 0:
            self._write_stdout(b"log line from the agent\n")
        elif kind == 1:
            self._write_stdout(b"12\n")
        elif kind == 2:
            # No newline: the next stdout line is glued to this fragment.
            # The reader skips the broken object and can still take a later one.
            self._write_stdout(b'{"jsonrpc":"2.0","method":"session/update"')
        elif kind == 3:
            self._write_stdout(b"\xff\xfe not utf8\n")
        elif kind == 4:
            self._write_msg({"jsonrpc": "2.0", "id": 99999, "result": {}})
        else:
            blob = b"x" * (_LINE_MAX + 8) + _LONG_TAIL.encode("utf-8") + b"\n"
            self._write_stdout(blob)


def _backend_from_cmd(cmd_line: list[str]) -> str:
    blob = " ".join(cmd_line).lower()
    for backend_id, cls in AGENT_BACKEND_REGISTRY.items():
        name = getattr(cls, "binary_name", "")
        if name and name in blob:
            return backend_id
    return "hermes"


def _growing_time(sched: Scheduler) -> types.SimpleNamespace:
    ticks = [0]

    def monotonic() -> float:
        ticks[0] += 1
        return sched.now + ticks[0] * 1e-9

    return types.SimpleNamespace(
        monotonic=monotonic,
        perf_counter=monotonic,
        time=lambda: 1_700_000_000.0 + monotonic(),
        sleep=sched.sleep,
    )


def _kill_tree(proc: Any) -> None:
    proc.kill()


class AcpWorld:
    """ACP state for one chat-sim run: settings, agents, boxes, and prompts."""

    def __init__(self, chat_world: ChatWorld, scenario: str) -> None:
        self.chat_world = chat_world
        self.sched = chat_world.sched
        self.scenario = scenario
        self.calm = scenario == "calm"
        self.settings = _config_table(False)
        self.settings.update(
            {
                "agent_backend.backend_id": "hermes",
                "agent_backend.path": "",
                "agent_backend.args": "",
                "agent_backend.model": "sim-b",
                "agent_backend.prompt_for_permission": True,
                "mcp.mcp_enabled": False,
            }
        )
        self.agents: list[PretendAgent] = []
        self.prompts: list[PromptRecord] = []
        self.session_news: list[dict[str, Any]] = []
        self.permissions: dict[tuple[int, Any], PermissionRecord] = {}
        self.fs_requests: list[FsRequest] = []
        self.client_answers: dict[tuple[int, Any], list[Any]] = {}
        self.clears: list[tuple[float, int, str]] = []
        self.forgets: list[tuple[float, int, str]] = []
        self.prompt_begin_seq: dict[tuple[int, Any], int] = {}
        self.deaths: list[tuple[float, int]] = []
        self.boxes: list[dict[str, Any]] = []
        self.open_box: dict[str, Any] | None = None
        self.question_urls: dict[str, str] = {}
        self.sent_pos: dict[str, int] = {}
        self.snaps: dict[int, SendSnap] = {}
        self.closed_at: dict[str, float] = {}
        self.violations: list[str] = []
        self.setting_log: list[tuple[float, dict[str, Any]]] = []
        self.note_settings()

    @property
    def log_pos(self) -> int:
        return len(self.setting_log) - 1

    def note_settings(self) -> None:
        self.setting_log.append(
            (
                self.sched.now,
                {
                    "backend": self.settings["agent_backend.backend_id"],
                    "model": self.settings["agent_backend.model"],
                    "mcp": bool(self.settings["mcp.mcp_enabled"]),
                    "ask": bool(self.settings["agent_backend.prompt_for_permission"]),
                },
            )
        )

    def note_swallowed(self, agent: PretendAgent, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method")
        if method == "session/request_permission" and req_id is not None:
            rec = self.permissions.get((agent.pid, req_id))
            if rec is not None:
                rec.swallowed = True
        if method == "fs/read_text_file" and req_id is not None:
            for item in self.fs_requests:
                if item.pid == agent.pid and item.req_id == req_id:
                    item.swallowed = True
        self.chat_world.record(f"t={self.sched.now:.3f} swallowed {agent.pid} {method or 'reply'} id={req_id}")

    def url_for_question(self, question: str) -> str:
        return self.question_urls.get(question, "")

    def live_agents(self) -> list[PretendAgent]:
        return [agent for agent in self.agents if agent.alive]

    def diagnostics(self) -> str:
        prompts = "\n".join(
            f"  {p.question!r} backend={p.backend_id} model={p.model} url={p.document_url} mcp={p.mcp_on} manual={p.had_manual} texts={p.texts} end={p.ended} cancel={p.cancel_count} run_cancel={p.running_cancels} swallowed_reply={p.reply_swallowed}"
            for p in self.prompts
        ) or "  (none)"
        agents = "\n".join(
            f"  pid={a.pid} backend={a.backend_id} alive={a.alive} start={a.start_plan} raw={bytes(a.raw_out[-240:])!r}"
            for a in self.agents
        ) or "  (none)"
        return f"{self.chat_world.diagnostics()}\nACP prompts:\n{prompts}\nAgents:\n{agents}"


def _values_between(acp: AcpWorld, key: str, first: int, last: int) -> set[Any]:
    """Settings recorded from *first* through *last* in ``setting_log``."""
    return {snap[key] for _stamp, snap in acp.setting_log[first : last + 1]}


def _fake_get_config(key: str) -> Any:
    table = _acp().settings
    if key not in table:
        raise KeyError(f"acp sim has no fake for config key {key!r}")
    return table[key]


def _fake_manual(doc_type: str | None = "writer") -> str:
    del doc_type
    return _MANUAL


def _fake_mcp_running() -> bool:
    return bool(_acp().settings.get("mcp.mcp_enabled"))


def _fake_find_binary(self: Any) -> str:
    return f"/fake/bin/{self.binary_name}"


def _fake_env(self: Any) -> dict[str, str]:
    del self
    return {}


def _fake_agy_log(self: Any) -> tuple[str | None, bool]:
    del self
    return None, False


def _bind_box(acp: AcpWorld, box: dict[str, Any]) -> None:
    title = str(box.get("description") or "").split("\n", 1)[0]
    # Handshake titles such as session-perm-1000 repeat across agents, so bind
    # the newest unmatched permission with that title.
    for rec in reversed(acp.permissions.values()):
        if rec.title == title and rec.box is None:
            rec.box = box
            return


def _chat_for_events(acp: AcpWorld, controller: Any) -> Chat | None:
    return next((chat for chat in acp.chat_world.chats.values() if chat.listener is not None and chat.listener._events is controller), None)


def _begin_inline_approval(
    self: Any,
    query: str,
    event: Any,
    *,
    allow_change: bool = True,
    on_done: Callable[[bool], None] | None = None,
) -> None:
    acp = _acp()
    _ORIG_BEGIN_APPROVAL(self, query, event, allow_change=allow_change, on_done=on_done)
    title = _(_APPROVAL_TITLE)
    box = {
        "title": title,
        "description": query,
        "answer": None,
        "opened_at": acp.sched.now,
        "closed_at": None,
        "chat": _chat_for_events(acp, self),
        "event": event,
    }
    acp.open_box = box
    acp.boxes.append(box)
    _bind_box(acp, box)
    acp.chat_world.record(f"t={acp.sched.now:.3f} box open {title!r} {query!r}")


def _finish_inline_approval(self: Any, approved: bool, query_override: str | None = None) -> None:
    acp = _acp()
    ev = self._panel._approval_event
    box = next((b for b in reversed(acp.boxes) if b.get("event") is ev), None) if ev is not None else None
    if box is not None:
        box["closed_at"] = acp.sched.now
        if acp.open_box is box:
            acp.open_box = None
        acp.chat_world.record(f"t={acp.sched.now:.3f} box close answer={box['answer']}")
    _ORIG_FINISH_APPROVAL(self, approved, query_override=query_override)


def _install_doc_urls(chat_world: ChatWorld, _ctx: FakeContext | None = None) -> None:
    del _ctx
    for letter, chat in chat_world.chats.items():
        chat.doc._url = _DOC_URLS[0] if letter == "A" else _DOC_URLS[1]  # type: ignore[attr-defined]
        chat.doc.getURL = lambda c=chat: c.doc._url  # type: ignore[attr-defined, method-assign]


def _after_patch(chat_world: ChatWorld, sched: Scheduler) -> None:
    del chat_world
    acp_connection.time = _growing_time(sched)
    acp_connection.ManagedSubprocess = FakeManagedSubprocess  # type: ignore[misc, assignment]
    acp_connection.kill_process_tree = _kill_tree  # type: ignore[assignment]
    acp_connection._STDOUT_LINE_MAX = _LINE_MAX
    acp_backend._INITIALIZE_TIMEOUT_SEC = _INIT_SEC
    acp_backend._SESSION_NEW_TIMEOUT_SEC = _SESSION_SEC
    acp_backend._PROMPT_IDLE_SEC = _PROMPT_SILENCE_SEC
    acp_backend.ACPBackend._find_binary = _fake_find_binary  # type: ignore[method-assign]
    acp_backend.ACPBackend.get_env_vars = _fake_env  # type: ignore[method-assign]
    acp_backend.ACPBackend._resolve_agy_log_path = _fake_agy_log  # type: ignore[method-assign]


def _acp_mock_patches() -> list[Any]:
    """Config and inline approval observers. ``world`` starts these after chat_sim's patches and stops them first."""
    orig_forget = acp_backend.ACPBackend.forget_session
    orig_begin_request = acp_connection.ACPConnection.begin_request

    def _track_forget(backend: Any) -> None:
        orig_forget(backend)
        acp = _acp()
        # orig_forget holds _state_lock; any prompt whose begin_request won that
        # lock has already entered _track_begin_request and taken an earlier seq.
        # No other simulated thread can run between the lock release and
        # next_seq() because acp_sim.py is untraced and lock release does not block.
        letter = next(
            (chat.letter for chat in acp.chat_world.chats.values() if chat.listener is not None and chat.listener._acp_backend is backend),
            "",
        )
        if letter:
            acp.forgets.append((acp.sched.now, acp.chat_world.next_seq(), letter))

    def _track_begin_request(conn: Any, method: str, params: Any = None) -> Any:
        seq = _acp().chat_world.next_seq() if method == "session/prompt" else None
        proc = conn._proc
        handle = orig_begin_request(conn, method, params)
        if seq is not None and proc is not None:
            _acp().prompt_begin_seq[(int(proc.pid), handle[0])] = seq
        return handle

    return [
        patch.object(config_mod, "get_config", _fake_get_config),
        patch.object(send_handlers, "get_config", _fake_get_config),
        patch.object(send_handlers, "full_manual", _fake_manual),
        patch.object(panel_events.PanelEventsController, "begin_inline_web_approval", _begin_inline_approval),
        patch.object(panel_events.PanelEventsController, "finish_inline_web_approval", _finish_inline_approval),
        patch.object(acp_backend.ACPBackend, "forget_session", _track_forget),
        patch.object(acp_connection.ACPConnection, "begin_request", _track_begin_request),
        patch("plugin.mcp_server.is_mcp_server_running", _fake_mcp_running),
        patch("plugin.chatbot.agent_manual.full_manual", _fake_manual),
    ]


def _kill_leftover_agents(acp: AcpWorld) -> None:
    for agent in acp.agents:
        if agent.alive:
            agent.die(0)


def _click_permission_answer(chat: Chat, expected_event: Any, yes: bool) -> None:
    """Click Accept or Reject for one specific ACP card without marking Reject as Stop."""
    if chat.closed or chat.listener is None or chat.listener._approval_event is not expected_event:
        return
    if yes:
        _note_click(chat, "Accept")
        chat.listener.on_action_performed(None)
    elif chat.clear_listener is not None:
        _note_click(chat, "Reject")
        chat.clear_listener.on_action_performed(None)


def _answer_box(acp: AcpWorld, yes: bool) -> None:
    box = acp.open_box
    if box is None or box["answer"] is not None:
        return
    box["answer"] = yes
    chat = box.get("chat")
    event = box.get("event")
    acp.open_box = None
    acp.chat_world.record(f"t={acp.sched.now:.3f} person {'Yes' if yes else 'No'}")
    if chat is not None and not chat.closed:
        _acp_post_and_wait(acp.chat_world, lambda c=chat, ev=event, ok=yes: _click_permission_answer(c, ev, ok))


def _maybe_answer_box(acp: AcpWorld) -> None:
    if acp.open_box is None:
        return
    if acp.scenario == "away" and acp.sched.choose(4, "away_box") == 0:
        acp.sched.sleep(_AWAY_BOX_SEC)
    if acp.open_box is None:
        return
    yes = acp.sched.choose(2, "box_yes") == 0
    _answer_box(acp, yes)


def _acp_post_and_wait(chat_world: ChatWorld, fn: Callable[[], None]) -> None:
    """Post *fn* on the VCL thread. Answer an open box while that click waits."""
    acp = _acp()
    done = acp.sched.threading_facade(passthrough=True).Event()

    def _run() -> None:
        fn()
        done.set()

    chat_world.vcl.post_click(_run)
    while not done.is_set():
        if acp.open_box is not None:
            _maybe_answer_box(acp)
            continue
        done.wait(_IDLE_POLL_SEC)


def _close_chat(chat: Chat) -> None:
    acp = _acp()
    if not chat.closed and chat.letter not in acp.closed_at:
        acp.closed_at[chat.letter] = acp.sched.now
    _close_panel(chat)


def _wait_box_or_idle(chat: Chat) -> str:
    acp = _acp()
    limit = 90.0 if acp.scenario == "away" else _SEND_LIMIT_SEC
    deadline = acp.sched.now + limit
    while True:
        if acp.open_box is not None:
            return "box"
        if chat.idle():
            return "idle"
        if acp.sched.now >= deadline:
            raise AssertionError(f"chat {chat.letter} neither idle nor showing a box\n{acp.diagnostics()}")
        acp.sched.sleep(_IDLE_POLL_SEC)


def _other_sidebar_busy(chat: Chat) -> bool:
    for other in chat.world.chats.values():
        if other is chat or other.closed:
            continue
        if not other.idle():
            return True
    return False


def _change_between(chat: Chat, *, address_only: bool) -> None:
    acp = _acp()
    if address_only:
        chat.doc._url = _DOC_URLS[acp.sched.choose(len(_DOC_URLS), "addr")]  # type: ignore[attr-defined]
        return
    kind = acp.sched.choose(7, "between")
    if kind == 0:
        acp.settings["agent_backend.backend_id"] = _BACKENDS[acp.sched.choose(len(_BACKENDS), "backend")]
    elif kind in (1, 6):
        acp.settings["agent_backend.model"] = _MODELS[acp.sched.choose(len(_MODELS), "model")]
    elif kind == 2:
        chat.doc._url = _DOC_URLS[acp.sched.choose(len(_DOC_URLS), "addr")]  # type: ignore[attr-defined]
    elif kind == 3:
        acp.settings["mcp.mcp_enabled"] = not bool(acp.settings["mcp.mcp_enabled"])
    elif kind == 4:
        acp.settings["agent_backend.prompt_for_permission"] = not bool(acp.settings["agent_backend.prompt_for_permission"])
    elif kind == 5:
        live = acp.live_agents()
        if live:
            live[acp.sched.choose(len(live), "kill_idle")].die(9)
    acp.note_settings()


def _snap_for(acp: AcpWorld, send: Any) -> SendSnap | None:
    return acp.snaps.get(send.send_id)


def _snapshot_send(chat: Chat) -> None:
    # Clear wipes session.messages, so a later snapshot would hide the answer
    # this send already stored. Keep the copy taken before Clear.
    if not chat.sends:
        return
    send = chat.sends[-1]
    if send.cleared:
        return
    acp = _acp()
    acp.snaps[send.send_id] = SendSnap(
        answer=_answer_after(chat, send.question),
        painted=chat.response.getText(),
        stored=_stored_text(chat),
    )


def _sidebar_gone_by_end(acp: AcpWorld, send: Any) -> bool:
    closed = acp.closed_at.get(send.chat.letter)
    return closed is not None and send.ended_at is not None and closed <= send.ended_at + 1e-9


def _check_open_chat(acp: AcpWorld, chat: Chat) -> None:
    """Checks that need this sidebar still open, run just before the person closes it."""

    def fail(msg: str) -> None:
        raise AssertionError(f"{msg}\n{acp.diagnostics()}")

    listener = chat.listener
    assert listener is not None
    if not chat.idle():
        fail(f"chat {chat.letter} is not idle")
    if listener.stop_control.getModel().Enabled:
        fail(f"chat {chat.letter} Stop is still on")
    if listener._send_cancellation is not None:
        fail(f"chat {chat.letter} still has a send scope")
    open_sidebars = sum(1 for item in acp.chat_world.chats.values() if not item.closed)
    live = acp.live_agents()
    if len(live) > open_sidebars:
        fail(f"{len(live)} live agents for {open_sidebars} open sidebar(s)")
    for send in chat.sends:
        prompt = next((p for p in acp.prompts if p.question == send.question), None)
        snap = _snap_for(acp, send)
        answer = snap.answer if snap is not None else _answer_after(chat, send.question)
        if prompt is not None and send.stopped_at is None and prompt.running_cancels:
            fail(f"unstopped prompt {send.question!r} got session/cancel")
        if prompt is not None and prompt.ended in ("error", "refusal", "crash", "stdout", "silence") and send.stopped_at is None:
            if not _looks_error(answer):
                fail(f"failed question {send.question!r} shows no error (got {answer!r})")


def _person(chat: Chat, *, address_only: bool) -> None:
    acp = _acp()
    n_questions = 2 + acp.sched.choose(3, f"{chat.letter}_n_questions")
    for q_idx in range(n_questions):
        if chat.closed:
            break
        if q_idx > 0:
            _change_between(chat, address_only=address_only)
        if chat.closed:
            break
        if acp.scenario == "two":
            while not chat.closed and _other_sidebar_busy(chat):
                if acp.open_box is not None:
                    _maybe_answer_box(acp)
                    continue
                acp.sched.sleep(_IDLE_POLL_SEC)
        if chat.closed:
            break
        question = f"{chat.letter}-q{q_idx}"
        acp.question_urls[question] = str(chat.doc.getURL())  # type: ignore[attr-defined]
        sent = [False]

        def _try_send(q: str = question, out: list[bool] = sent) -> None:
            acp.sent_pos[q] = acp.log_pos
            out[0] = _click_send(chat, q)

        _acp_post_and_wait(acp.chat_world, _try_send)
        if not sent[0] or chat.closed:
            if not chat.closed:
                _wait_idle(chat)
            continue
        delay = _AFTER_SEND_SEC[acp.sched.choose(len(_AFTER_SEND_SEC), "after_send")]
        action = acp.sched.choose(5, "after_action")
        delay_until = acp.sched.now + delay
        while not chat.closed and acp.sched.now < delay_until:
            if acp.open_box is not None:
                _maybe_answer_box(acp)
                continue
            step = min(_IDLE_POLL_SEC, delay_until - acp.sched.now)
            if step > 0.0:
                acp.sched.sleep(step)
        if action in (1, 2) and not chat.closed:
            _acp_post_and_wait(acp.chat_world, lambda: _click_stop(chat))
            if action == 2:
                acp.sched.sleep(_AFTER_SEND_SEC[acp.sched.choose(len(_AFTER_SEND_SEC), "stop_twice")])
                _acp_post_and_wait(acp.chat_world, lambda: _click_stop(chat))
        elif action == 3 and not chat.closed:
            # Snapshot inside the posted click: Clear may wait, and the answer
            # can still grow until the click actually runs.
            _acp_post_and_wait(
                acp.chat_world,
                lambda c=chat: (_snapshot_send(c), _click_clear(c), acp.clears.append((acp.sched.now, acp.chat_world.next_seq(), c.letter))),
            )
        while not chat.closed and not chat.idle():
            state = _wait_box_or_idle(chat)
            if state == "idle" or chat.closed:
                break
            _maybe_answer_box(acp)
        if not chat.closed:
            _wait_idle(chat)
            _snapshot_send(chat)
    # The CLI stays up while the sidebar is open. Close it so the reader,
    # writer, and agent threads can finish and the scheduler can return.
    if not chat.closed:
        _check_open_chat(acp, chat)
        _acp_post_and_wait(acp.chat_world, lambda: _close_chat(chat))
    acp.sched.sleep(_CLOSE_GONE_SEC)


def _killer(chat_world: ChatWorld, _ctx: FakeContext) -> None:
    acp = _acp()
    n_kills = 1 + acp.sched.choose(3, "n_kills")
    for _idx in range(n_kills):
        acp.sched.sleep(_AFTER_SEND_SEC[acp.sched.choose(len(_AFTER_SEND_SEC), "kill_at")])
        live = acp.live_agents()
        if live:
            live[acp.sched.choose(len(live), "kill_pid")].die(9)


def _closer(chat: Chat) -> None:
    acp = _acp()
    delay = _AFTER_SEND_SEC[acp.sched.choose(len(_AFTER_SEND_SEC), "close_delay")]
    if delay > 0.0:
        acp.sched.sleep(delay)
    _acp_post_and_wait(acp.chat_world, lambda: _close_chat(chat))


def _person_actor(letter: str, *, address_only: bool = False) -> tuple[str, Callable[[ChatWorld, FakeContext], None]]:
    return (f"acp-person-{letter}", lambda chat_world, _ctx: _person(chat_world.chats[letter], address_only=address_only))


_KILLER_ACTOR: tuple[str, Callable[[ChatWorld, FakeContext], None]] = ("acp-killer", _killer)

ACP_SCENARIOS: dict[str, _ScenarioSpec] = {
    "calm": _ScenarioSpec(actors=(_person_actor("A"),)),
    "faults": _ScenarioSpec(actors=(_person_actor("A"),)),
    "killed": _ScenarioSpec(actors=(_person_actor("A"), _KILLER_ACTOR)),
    "two": _ScenarioSpec(letters=("A", "B"), actors=(_person_actor("A"), _person_actor("B", address_only=True))),
    "close": _ScenarioSpec(settle=True, actors=(_person_actor("A"), ("acp-closer-A", lambda chat_world, _ctx: _closer(chat_world.chats["A"])))),
    "away": _ScenarioSpec(actors=(_person_actor("A"),)),
}


def _stored_text(chat: Chat) -> str:
    parts: list[str] = []
    for msg in chat.session.messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
    return "\n".join(parts)


def _answer_after(chat: Chat, question: str) -> str:
    messages = [m for m in chat.session.messages if isinstance(m, dict)]
    for idx, msg in enumerate(messages):
        if msg.get("role") == "user" and msg.get("content") == question:
            later: list[str] = []
            for nxt in messages[idx + 1 :]:
                if nxt.get("role") == "user":
                    break
                if nxt.get("role") == "assistant" and not nxt.get(OPEN_TRANSCRIPT):
                    later.append(str(nxt.get("content") or ""))
            return "\n".join(later)
    return ""


def _send_for_question(acp: AcpWorld, question: str) -> Any:
    return next((send for send in acp.chat_world.sends if send.question == question), None)


def _session_new_for(acp: AcpWorld, session_id: str) -> dict[str, Any] | None:
    return next((sn for sn in acp.session_news if sn.get("session_id") == session_id), None)


def _looks_error(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("error", "failed", "refused", "timed out", "not available", "operation failed", "cannot start", "session creation"))


def _outcome_id(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    outcome = result.get("outcome")
    if not isinstance(outcome, dict):
        return ""
    if outcome.get("outcome") == "cancelled":
        return "cancelled"
    return str(outcome.get("optionId") or "")


def check_acp_world(acp: AcpWorld) -> None:
    """ACP-order checks on top of the shared quiet-world checks."""

    def fail(msg: str) -> None:
        raise AssertionError(f"{msg}\n{acp.diagnostics()}")

    def quiet_fail(msg: str) -> None:
        # Away can hold a permission box for 45 s and then hit the 30 s silence
        # limit, so a send may last longer than the chat fuzzer's 60 s budget.
        if acp.scenario == "away" and " took " in msg:
            return
        fail(msg)

    if acp.violations:
        # A cancel-grace kill can overlap the next spawn for a moment. Keep the
        # start-time count only when extra agents are still alive now.
        live_now = acp.live_agents()
        open_now = sum(1 for chat in acp.chat_world.chats.values() if not chat.closed)
        if live_now and (open_now == 0 or len(live_now) > open_now):
            fail(acp.violations[0])

    check_quiet_world(acp.chat_world, quiet_fail)

    # Away can hold two 45 s boxes and then hit the 30 s silence limit.
    send_limit = 150.0 if acp.scenario == "away" else _SEND_LIMIT_SEC
    for send in acp.chat_world.sends:
        if send.ended_at is None:
            fail(f"send {send.send_id} never ended")
        if send.ended_at - send.started_at > send_limit + 1e-6:
            fail(f"send {send.send_id} took {send.ended_at - send.started_at:.3f}s")
        if send.stopped_at is not None:
            box_open = any(box["opened_at"] <= send.stopped_at and (box["closed_at"] is None or box["closed_at"] >= send.stopped_at) for box in acp.boxes)
            if not box_open and send.ended_at - send.stopped_at > _STOP_END_SEC + 1e-6:
                fail(f"send {send.send_id} still running {send.ended_at - send.stopped_at:.3f}s after Stop")

    live_prompts = 0
    for prompt in acp.prompts:
        if prompt.ended_at is None and prompt.ended not in ("silence", "hangs"):
            live_prompts += 1
    if live_prompts:
        fail(f"{live_prompts} prompt(s) still running")

    for chat in acp.chat_world.chats.values():
        stored = _stored_text(chat)
        painted = chat.response.getText()
        blob = stored + "\n" + painted
        for send in chat.sends:
            snap = _snap_for(acp, send)
            if snap is not None:
                blob += "\n" + snap.answer + "\n" + snap.painted + "\n" + snap.stored
        if "LONG-TAIL-LEAK" in blob:
            fail("tail of a line that was too long reached the chat")
        if _EMOJI_HI in blob or _EMOJI_LO in blob:
            fail("half emoji reached the chat")
        for send in chat.sends:
            snap = _snap_for(acp, send)
            answer = snap.answer if snap is not None else _answer_after(chat, send.question)
            stored_send = snap.stored if snap is not None else ""
            if '"sessionUpdate"' in answer or '"toolCallId"' in answer or '"rawInput"' in answer:
                fail("tool JSON reached a stored answer")
            if '"sessionUpdate"' in stored_send or '"toolCallId"' in stored_send:
                fail("tool JSON reached a stored answer")
            if "think-" in answer:
                fail(f"thinking text reached the stored answer for {send.question!r}")
            prompt = next((p for p in acp.prompts if p.question == send.question), None)
            gone = _sidebar_gone_by_end(acp, send)
            if prompt is not None:
                backends = _values_between(acp, "backend", acp.sent_pos[send.question], prompt.log_pos)
                if prompt.backend_id not in backends:
                    fail(f"prompt {send.question!r} went to {prompt.backend_id} not {sorted(backends)}")
                url = acp.question_urls.get(send.question, "")
                if url and url not in prompt.prompt_text:
                    fail(f"prompt {send.question!r} missed address {url}")
                session = _session_new_for(acp, prompt.session_id)
                offered = set(session.get("offered") or []) if session is not None else set()
                models = _values_between(acp, "model", acp.sent_pos[send.question], prompt.log_pos)
                wanted_models = {item for item in models if item and item in offered}
                # Compare the model the prompt actually ran with. Skip when
                # set_model already failed in this session: production does
                # not retry that value there (_model_warn_key).
                if wanted_models and "" not in models and prompt.session_id not in prompt.agent.model_failed_sessions:
                    if prompt.model not in wanted_models:
                        fail(f"prompt {send.question!r} used model {prompt.model!r} not {sorted(wanted_models)}")
                if session is not None:
                    # MCP servers are fixed at session/new, so a reused session must
                    # still match a setting that was in force during this send.
                    created_here = float(session["t"]) + 1e-9 >= send.started_at
                    last = int(session["pos"]) if created_here else prompt.log_pos
                    mcp_vals = _values_between(acp, "mcp", acp.sent_pos[send.question], last)
                    session_mcp = bool(session.get("mcp"))
                    if session_mcp not in mcp_vals:
                        if session_mcp:
                            fail(f"prompt {send.question!r} sent MCP servers while MCP was off")
                        fail(f"prompt {send.question!r} missed the MCP setting")
                if send.stopped_at is not None:
                    in_flight = prompt.ended_at is None or prompt.ended_at > send.stopped_at + 1e-9
                    died_at = next((when for when, pid in acp.deaths if pid == prompt.agent.pid), None)
                    died_before_stop = died_at is not None and died_at <= send.stopped_at + 1e-9
                    if in_flight and not died_before_stop and prompt.ended not in ("crash", "stdout") and prompt.agent.start_plan != "silent":
                        if prompt.cancel_count != 1:
                            fail(f"stopped prompt {send.question!r} got {prompt.cancel_count} session/cancel")
                elif prompt.running_cancels and not gone:
                    fail(f"unstopped prompt {send.question!r} got session/cancel")
            if send.stopped_at is not None:
                continue
            if acp.calm:
                token = f"{send.question}."
                if token not in answer and _EMOJI not in answer:
                    fail(f"calm question {send.question!r} missing its answer (got {answer!r})")
                if _looks_error(answer):
                    fail(f"calm question {send.question!r} stored an error line (got {answer!r})")
            if prompt is not None and prompt.ended in ("error", "refusal", "crash", "stdout", "silence") and send.stopped_at is None and not gone:
                if not _looks_error(answer):
                    fail(f"failed question {send.question!r} shows no error (got {answer!r})")
            if send.stopped_at is None and not gone and prompt is not None and answer:
                pieces = [p for p in prompt.texts if p and p != acp_backend._AGENT_TERMINATED]
                pos = 0
                success = prompt.ended in _SUCCESS_ENDS
                failed = prompt.ended in _FAIL_ENDS
                if success and _looks_error(answer):
                    fail(f"question {send.question!r} ended {prompt.ended} but stored an error line (got {answer!r})")
                expected = {}
                for piece in pieces:
                    expected[piece] = expected.get(piece, 0) + 1
                for piece in pieces:
                    found = answer.find(piece, pos)
                    if found < 0:
                        if success or failed:
                            fail(f"answer for {send.question!r} missing piece {piece!r} in order")
                    else:
                        if success and answer.count(piece) != expected[piece]:
                            fail(f"answer for {send.question!r} stored piece {piece!r} {answer.count(piece)} times")
                        pos = found + len(piece)

        questions = [send.question for send in chat.sends if not send.cleared]
        for question in questions:
            if questions.count(question) != 1:
                fail(f"question {question!r} asked more than once")

    # First prompt of a session carries the manual; later ones on that session do not.
    seen_sessions: dict[tuple[int, str], int] = {}
    for prompt in acp.prompts:
        key = (prompt.agent.pid, prompt.session_id)
        seen_sessions[key] = seen_sessions.get(key, 0) + 1
        if seen_sessions[key] == 1 and prompt.session_id and not prompt.had_manual:
            fail(f"first prompt of session {prompt.session_id} has no manual")
        # session/prompt marks the manual delivered only after a successful reply.
        prior_ok = any(
            earlier.agent.pid == prompt.agent.pid
            and earlier.session_id == prompt.session_id
            and earlier.started_at < prompt.started_at
            and earlier.ended in ("done", "blocks", "done_exit", "two", "banner", "tokens", "refusal")
            for earlier in acp.prompts
        )
        if seen_sessions[key] > 1 and prompt.had_manual and prior_ok:
            fail(f"later prompt of session {prompt.session_id} still has the manual")

    for (_pid, req_id), rec in acp.permissions.items():
        send = None if rec.prompt is None else _send_for_question(acp, rec.prompt.question)
        if send is None:
            # Handshake permissions have no prompt. One send can end at the
            # instant the next starts, so prefer the send whose question is
            # that of the agent's next prompt at or after asked_at.
            hits = [
                item
                for item in acp.chat_world.sends
                if item.started_at - 1e-9 <= rec.asked_at <= (item.ended_at if item.ended_at is not None else rec.asked_at) + 1e-9
            ]
            nxt = next((p for p in rec.agent.prompts if p.started_at + 1e-9 >= rec.asked_at), None)
            send = next((item for item in hits if nxt is not None and item.question == nxt.question), hits[-1] if hits else None)
        owner = rec.prompt or (None if send is None else next((p for p in acp.prompts if p.question == send.question), None))
        died_at = next((when for when, pid in acp.deaths if pid == rec.agent.pid), None)
        if rec.swallowed:
            if rec.answers:
                fail(f"permission {req_id} got {len(rec.answers)} answers")
            continue
        if len(rec.answers) != 1:
            box = rec.box
            # WriterAgent can only answer a request that arrived before the agent died.
            stop_first = send is not None and send.stopped_at is not None and (died_at is None or max(send.stopped_at, rec.asked_at) + 1e-9 < died_at)
            died_before_box = died_at is not None and (box is None or died_at <= float(box["opened_at"]) + 1e-9)
            died_before_close = (
                died_at is not None
                and box is not None
                and box.get("closed_at") is not None
                and died_at <= float(box["closed_at"]) + 1e-9
            )
            if rec.answers or rec.agent.alive or stop_first or not (died_before_box or died_before_close):
                fail(f"permission {req_id} got {len(rec.answers)} answers")
            continue
        result = rec.answers[0]
        option = _outcome_id(result)
        allowed = option == "allow"
        cancelled = option == "cancelled"
        box = rec.box
        closed_at = None if box is None or box.get("closed_at") is None else float(box["closed_at"])
        prompt_ended_first = closed_at is not None and (
            (owner is not None and owner.ended_at is not None and owner.ended_at <= closed_at + 1e-9)
            or (send is not None and send.ended_at is not None and send.ended_at <= closed_at + 1e-9)
        )
        death_first = died_at is not None and (closed_at is None or died_at <= closed_at + 1e-9)
        close_first = send is not None and _sidebar_gone_by_end(acp, send)
        stop_first = send is not None and send.stopped_at is not None and (closed_at is None or send.stopped_at <= closed_at + 1e-9)
        ask_vals = _values_between(acp, "ask", rec.log_pos, rec.end_pos)
        asked = True in ask_vals if box is not None else False not in ask_vals
        # Asking flipped between the request and the answer, and no box opened:
        # either value could have been the one production read.
        if box is None and True in ask_vals and False in ask_vals:
            continue
        cut_short = send is None or send.stopped_at is not None or close_first or (
            died_at is not None and send.ended_at is not None and died_at <= send.ended_at + 1e-9
        )
        # Before the cancelled skip: with no box, death_first is true for any
        # agent that later died, and every agent dies when the sidebar closes.
        if box is None and rec.waited and asked and not allowed and not cut_short:
            fail(f"permission {req_id} answered {option} but the user never saw a box")
        if cancelled and (stop_first or close_first or death_first or prompt_ended_first):
            continue
        if not asked:
            if not allowed:
                fail(f"permission {req_id} asking off but answer was not allow")
            continue
        if box is not None and box.get("answer") is True and not allowed:
            fail(f"permission {req_id} Yes did not arrive as allow")
        if box is not None and box.get("answer") is False and allowed:
            fail(f"permission {req_id} allowed without a Yes in the approval box")
        if allowed and asked and (box is None or box.get("answer") is not True):
            fail(f"permission {req_id} allowed without a Yes in the approval box")

    for req in acp.fs_requests:
        answers = acp.client_answers.get((req.pid, req.req_id), [])
        if req.swallowed:
            if answers:
                fail(f"request {req.req_id} got {len(answers)} answers")
            continue
        died_at = next((when for when, dead_pid in acp.deaths if dead_pid == req.pid), None)
        prompt = req.prompt
        send = None if prompt is None else _send_for_question(acp, prompt.question)
        send_end = None if send is None else send.ended_at
        send_dur = None if send is None or send.ended_at is None else send.ended_at - send.started_at
        # A killer or crash ends the wait within the dead-agent notice. A
        # missing Method-not-found reply sits until the silence limit.
        killed_mid_wait = (
            died_at is not None
            and send_end is not None
            and 0.0 <= send_end - died_at <= _DEAD_NOTICE_SEC + 1e-6
            and send_dur is not None
            and send_dur < _PROMPT_SILENCE_SEC - 1.0
        )
        died_before_reply = died_at is not None and died_at <= req.asked_at + 1e-9
        if len(answers) != 1 and (answers or req.agent.alive or not (killed_mid_wait or died_before_reply)):
            fail(f"request {req.req_id} got {len(answers)} answers")

    for agent in acp.agents:
        prev_end = -1.0
        prev_session = ""
        prev_url = ""
        prev_started = -1.0
        for prompt in agent.prompts:
            if prompt.started_at + 1e-9 < prev_end:
                fail(f"agent {agent.pid} got a prompt while another one ran")
            if prompt.ended_at is not None:
                prev_end = prompt.ended_at
            if prev_session and prompt.session_id:
                url_changed = bool(prev_url and prompt.document_url and prev_url != prompt.document_url)
                letter = prompt.question[:1]
                begin_seq = acp.prompt_begin_seq.get((agent.pid, prompt.req_id))
                cleared_since = any(
                    letter == clear_letter
                    and prev_started < when <= prompt.started_at + 1e-9
                    and (begin_seq is None or clear_seq <= begin_seq)
                    for when, clear_seq, clear_letter in acp.clears
                ) or any(
                    letter == clear_letter
                    and prev_started < when <= prompt.started_at + 1e-9
                    and (begin_seq is None or forget_seq <= begin_seq)
                    for when, forget_seq, clear_letter in acp.forgets
                )
                if (url_changed or cleared_since) and prompt.session_id == prev_session:
                    why = "address" if url_changed else "Clear"
                    fail(f"prompt {prompt.question!r} reused session {prompt.session_id} after a {why} change")
            if prompt.session_id:
                prev_session = prompt.session_id
                prev_url = prompt.document_url
            prev_started = prompt.started_at

    open_sidebars = sum(1 for chat in acp.chat_world.chats.values() if not chat.closed)
    live = acp.live_agents()
    if open_sidebars == 0 and live:
        fail(f"{len(live)} agent(s) still alive after every sidebar closed")

    for death_at, pid in acp.deaths:
        send_pids: dict[int, set[int]] = {}
        for prompt in acp.prompts:
            send = next((s for s in acp.chat_world.sends if s.question == prompt.question), None)
            if send is not None:
                send_pids.setdefault(send.send_id, set()).add(prompt.agent.pid)
        for item in acp.session_news:
            for send in acp.chat_world.sends:
                ended = send.ended_at if send.ended_at is not None else acp.sched.now
                if send.started_at - 1e-6 <= item["t"] <= ended + 1e-6:
                    send_pids.setdefault(send.send_id, set()).add(int(item["pid"]))
        for send in acp.chat_world.sends:
            if pid not in send_pids.get(send.send_id, set()):
                continue
            if send.started_at <= death_at and (send.ended_at is None or send.ended_at >= death_at):
                prompt = next((p for p in acp.prompts if p.question == send.question and p.agent.pid == pid), None)
                waiting_on_agent = prompt is None or prompt.ended_at is None or prompt.ended_at > death_at + 1e-9
                if waiting_on_agent and send.ended_at is not None and send.ended_at - death_at > _DEAD_NOTICE_SEC + 1e-6:
                    fail(f"dead agent {pid} was not noticed within {_DEAD_NOTICE_SEC}s")

    # Silence timeout must not fire while a permission box is open. A timeout
    # well after the box closed is legitimate: the agent may go silent later.
    for box in acp.boxes:
        opened = float(box["opened_at"])
        closed = float(box["closed_at"]) if box["closed_at"] is not None else acp.sched.now
        if closed - opened <= _PROMPT_SILENCE_SEC:
            continue
        for send in acp.chat_world.sends:
            if send.stopped_at is not None or send.ended_at is None:
                continue
            if send.started_at > opened or send.ended_at < opened:
                continue
            snap = _snap_for(acp, send)
            answer = snap.answer if snap is not None else _answer_after(send.chat, send.question)
            if "timed out" in answer.lower() and send.ended_at - closed < _SILENCE_AFTER_BOX_SEC - 1.0:
                fail("silence limit ended a turn while a permission box was open")


@contextmanager
def acp_world(seed: int, run: OrderRun, scenario: str) -> Generator[AcpWorld, None, None]:
    spec = ACP_SCENARIOS[scenario]
    global _NEXT_PID
    _NEXT_PID = 4000
    acp_holder: list[AcpWorld] = []

    def after_patch(chat_world: ChatWorld, sched: Scheduler) -> None:
        acp = AcpWorld(chat_world, scenario)
        acp_holder.append(acp)
        _ACTIVE[0] = acp
        _after_patch(chat_world, sched)

    try:
        with world(
            seed,
            run,
            spec=spec,
            extra_modules=_ACP_MODULES,
            extra_line_files=_ACP_LINE_FILES,
            extra_patches=_acp_mock_patches(),
            after_patch=after_patch,
            before_drive=_install_doc_urls,
        ) as chat_world:
            acp = acp_holder[0]
            if any(chat.closed for chat in chat_world.chats.values()):
                chat_world.sched.sleep(_CLOSE_GONE_SEC)
            yield acp
    except Deadlock as exc:
        if acp_holder and acp_holder[0].violations:
            raise AssertionError(f"{acp_holder[0].violations[0]}\n{acp_holder[0].diagnostics()}") from exc
        raise
    finally:
        if acp_holder:
            _kill_leftover_agents(acp_holder[0])
        _ACTIVE[0] = None
        acp_backend.ACPBackend._find_binary = _ORIG_FIND  # type: ignore[method-assign]
        acp_backend.ACPBackend.get_env_vars = _ORIG_ENV  # type: ignore[method-assign]
        acp_backend.ACPBackend._resolve_agy_log_path = _ORIG_AGY  # type: ignore[method-assign]
        acp_connection.ManagedSubprocess = _ORIG_MANAGED  # type: ignore[misc]
        acp_connection.kill_process_tree = _ORIG_KILL
        acp_connection._STDOUT_LINE_MAX = _ORIG_LINE
        acp_backend._INITIALIZE_TIMEOUT_SEC = _ORIG_INIT
        acp_backend._SESSION_NEW_TIMEOUT_SEC = _ORIG_SESSION
        acp_backend._PROMPT_IDLE_SEC = _ORIG_PROMPT
        acp_connection.time = _ORIG_TIME


_ORIG_FIND = acp_backend.ACPBackend._find_binary
_ORIG_ENV = acp_backend.ACPBackend.get_env_vars
_ORIG_AGY = acp_backend.ACPBackend._resolve_agy_log_path
_ORIG_MANAGED = acp_connection.ManagedSubprocess
_ORIG_KILL = acp_connection.kill_process_tree
_ORIG_LINE = acp_connection._STDOUT_LINE_MAX
_ORIG_INIT = acp_backend._INITIALIZE_TIMEOUT_SEC
_ORIG_SESSION = acp_backend._SESSION_NEW_TIMEOUT_SEC
_ORIG_PROMPT = acp_backend._PROMPT_IDLE_SEC
_ORIG_TIME = acp_connection.time
_ORIG_BEGIN_APPROVAL = panel_events.PanelEventsController.begin_inline_web_approval
_ORIG_FINISH_APPROVAL = panel_events.PanelEventsController.finish_inline_web_approval


def run_acp_order(run: OrderRun, scenario: str) -> list[tuple[float, str, str]]:
    """Run one ACP scenario for *run.seed* and check the quiet state."""
    with acp_world(run.seed, run, scenario) as acp:
        check_acp_world(acp)
        return list(acp.sched.trace)
