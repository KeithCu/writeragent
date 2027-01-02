# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""PPT-Master smol sub-agent executed inside the user venv worker."""

from __future__ import annotations

import logging
from typing import Any, Iterable, cast

from plugin.contrib.smolagents.agents import FAILED_FINAL_REQUEST_PREFIX, ToolCallingAgent, ToolOutput
from plugin.contrib.smolagents.memory import ActionStep, FinalAnswerStep, ToolCall
from plugin.contrib.smolagents.monitoring import LogLevel
from plugin.contrib.smolagents.tools import Tool
from plugin.chatbot.smol_examples import get_examples_block
from plugin.chatbot.web_research_chat import clip_sub_agent_history
from plugin.framework.errors import user_stopped_payload
from plugin.framework.prompts import get_chat_response_format_instructions
from plugin.ppt_master.venv.ipc import PPT_MASTER_STOPPED_MSG, UserStopped, emit_worker_event, rpc_tool
from plugin.ppt_master.venv.model import HostRpcModel
from plugin.ppt_master.venv.path_ops import resolve_project_file, resolve_under_root, run_script
from plugin.ppt_master.venv.skill_context import load_skill_context, resolve_data_root_from_env

log = logging.getLogger(__name__)


class _RpcHostTool(Tool):
    """Base for tools that call WriterAgent on the LO host."""

    skip_forward_signature_validation: bool = True
    name: str
    description: str
    inputs: dict[str, dict[str, str | type[Any] | bool]]
    output_type: str

    def __init__(self, host_tool_name: str, *, description: str, inputs: dict[str, dict[str, Any]]) -> None:
        self.name = host_tool_name
        self.description = description
        self.inputs = inputs
        self.output_type = "object"
        super().__init__()

    def forward(self, **kwargs: Any) -> Any:
        return rpc_tool(self.name, **kwargs)


class RunPptMasterScript(Tool):
    name: str = "run_ppt_master_script"
    description: str = "Run an upstream ppt-master Python script under scripts/ (e.g. scripts/project_manager.py)."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "script_relative": {"type": "string", "description": "Path under scripts/, e.g. project_manager.py or source_to_md/pdf_to_md.py"},
        "args": {"type": "array", "description": "CLI arguments after the script path.", "nullable": True},
    }
    output_type: str = "object"
    skip_forward_signature_validation: bool = True

    def forward(self, script_relative: str, args: list[str] | None = None) -> Any:
        root = resolve_data_root_from_env()
        argv = [str(a) for a in (args or [])]
        return run_script(root, script_relative, argv)


class ReadPptMasterWorkflowFile(Tool):
    name: str = "read_ppt_master_workflow_file"
    description: str = "Read a file under the ppt-master data root (SKILL.md, references/, workflows/)."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "relative_path": {"type": "string", "description": "e.g. references/executor-base.md"},
    }
    output_type: str = "object"
    skip_forward_signature_validation: bool = True

    def forward(self, relative_path: str) -> Any:
        root = resolve_data_root_from_env()
        path = resolve_under_root(root, relative_path)
        if path is None or not path.is_file():
            return {"status": "error", "message": f"Not found: {relative_path}"}
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > 32_000:
            text = text[:32_000] + "\n[truncated]"
        return {"status": "ok", "path": str(path), "content": text}


class ReadProjectFile(Tool):
    name: str = "read_project_file"
    description: str = "Read a file inside a ppt-master project directory."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "project_path": {"type": "string", "description": "Absolute path to project folder."},
        "relative_path": {"type": "string", "description": "Path relative to project root."},
    }
    output_type: str = "object"
    skip_forward_signature_validation: bool = True

    def forward(self, project_path: str, relative_path: str) -> Any:
        path = resolve_project_file(project_path, relative_path)
        if path is None or not path.is_file():
            return {"status": "error", "message": "File not found."}
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > 64_000:
            text = text[:64_000] + "\n[truncated]"
        return {"status": "ok", "path": str(path), "content": text}


class WriteProjectFile(Tool):
    name: str = "write_project_file"
    description: str = "Write or overwrite a file inside a ppt-master project directory."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "project_path": {"type": "string", "description": "Absolute path to project folder."},
        "relative_path": {"type": "string", "description": "Path relative to project root."},
        "content": {"type": "string", "description": "File contents."},
    }
    output_type: str = "object"
    skip_forward_signature_validation: bool = True

    def forward(self, project_path: str, relative_path: str, content: str) -> Any:
        path = resolve_project_file(project_path, relative_path)
        if path is None:
            return {"status": "error", "message": "Invalid project path or relative path."}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {"status": "ok", "path": str(path), "bytes": len(content.encode("utf-8"))}


class ReplyToUserTool(Tool):
    name: str = "reply_to_user"
    description: str = "Continue the PPT-Master session with an HTML message to the user."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "answer": {"type": "string", "description": "HTML reply.", "nullable": True},
        "message": {"type": "string", "description": "HTML reply.", "nullable": True},
    }
    output_type: str = "string"
    is_final_answer_tool: bool = True
    skip_forward_signature_validation: bool = True

    def forward(self, message: str | None = None, answer: str | None = None) -> str:
        # smolagents' plain-text fallback and sidebar modes send `answer`; keep `message` for existing callers.
        text = answer if (answer and answer.strip()) else message
        if not text or not text.strip():
            raise ValueError("reply_to_user requires a non-empty 'answer' or 'message'.")
        return text


class PptMasterFinishedTool(Tool):
    name: str = "ppt_master_finished"
    description: str = "End the PPT-Master session. message must be HTML."
    inputs: dict[str, dict[str, str | type[Any] | bool]] = {
        "message": {"type": "string", "description": "HTML handoff."},
    }
    output_type: str = "object"
    is_final_answer_tool: bool = True
    skip_forward_signature_validation: bool = True

    def forward(self, message: str) -> dict[str, Any]:
        return {"status": "finished", "result": message or "PPT-Master complete."}


def _build_tools() -> list[Tool]:
    host_tools = [
        _RpcHostTool(
            "validate_ppt_master_project",
            description="Check ppt-master project folder artifacts.",
            inputs={"project_path": {"type": "string", "description": "Project directory path."}},
        ),
        _RpcHostTool(
            "export_presentation_project",
            description="Import project exports/*.pptx into active Impress/Draw document.",
            inputs={"project_path": {"type": "string", "description": "Project directory path."}},
        ),
        _RpcHostTool(
            "apply_ppt_master_template_fill",
            description="Apply fill_plan.json to active presentation.",
            inputs={"fill_plan_path": {"type": "string", "description": "Path to fill_plan.json."}},
        ),
        _RpcHostTool(
            "apply_ppt_master_native_enhance",
            description="Apply native enhancement from project folder.",
            inputs={"project_path": {"type": "string", "description": "Enhancement project path."}},
        ),
    ]
    return [
        RunPptMasterScript(),
        ReadPptMasterWorkflowFile(),
        ReadProjectFile(),
        WriteProjectFile(),
        *host_tools,
        ReplyToUserTool(),
        PptMasterFinishedTool(),
    ]


def _build_instructions(*, topic: str | None, ctx_block: str) -> str:
    parts = [
        "PPT-MASTER MODE (venv worker):\n",
        "Follow the loaded SKILL workflow. Use scripts and project files on disk; export via host UNO tools.\n",
        ctx_block,
        get_chat_response_format_instructions(),
    ]
    if topic and topic.strip():
        parts.append(f"\n[PPT-MASTER TOPIC]\n{topic.strip()}\n")
    return "\n\n".join(parts)


def _is_user_stopped(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, UserStopped):
            return True
        current = current.__cause__
    return False


def run_turn(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute one PPT-Master user turn inside the venv worker (called from worker_harness)."""
    query = str(payload.get("query") or "")
    history_text = payload.get("history_text")
    topic = payload.get("topic")
    model = payload.get("model")
    max_steps = int(payload["max_steps"])
    max_tokens = int(payload["max_tokens"])

    skill = load_skill_context()
    if not skill.get("ok"):
        return {"status": "error", "message": skill["block"]}

    instructions = _build_instructions(topic=topic, ctx_block=str(skill["block"]))
    tools = _build_tools()
    smol_model = HostRpcModel(model_id=model, max_tokens=max_tokens, status_callback=lambda s: emit_worker_event({"kind": "status", "text": s}))

    # Pass system_prompt_examples. ToolCallingAgent otherwise fills in the
    # web-research demo (web_search / final_answer). This agent finishes with
    # ppt_master_finished.
    # stdout is dup'd onto stderr here and the host quotes the stderr tail in errors,
    # so the agent console stays off.
    agent = ToolCallingAgent(
        tools=tools,
        model=smol_model,
        max_steps=max_steps,
        instructions=instructions,
        final_answer_tool_name="reply_to_user",
        system_prompt_examples=get_examples_block("ppt-master"),
        verbosity_level=LogLevel.OFF,
    )

    history_text = clip_sub_agent_history(history_text)
    task = f"### CONVERSATION HISTORY:\n{history_text or 'None'}\n\n### CURRENT QUERY:\n{query}"

    final_ans = None
    finished: dict[str, Any] | None = None
    run_stream = cast("Iterable[Any]", agent.run(task, stream=True))
    try:
        for step in run_stream:
            if isinstance(step, ToolCall):
                emit_worker_event({"kind": "tool", "name": step.name, "arguments": str(step.arguments)[:500]})
            elif isinstance(step, ToolOutput):
                # final_answer_tool_name is reply_to_user, so smolagents does not stop on
                # ppt_master_finished; keep its result until the turn is known to have succeeded.
                if finished is None and step.tool_call.name == PptMasterFinishedTool.name:
                    finished = step.output
            elif isinstance(step, ActionStep):
                # Smol wraps a host Stop inside the step error and would take
                # another step. Return the same payload as the pre-turn check.
                if _is_user_stopped(step.error):
                    return user_stopped_payload(PPT_MASTER_STOPPED_MSG)
                parts = [f"Step {step.step_number}:\n"]
                if step.model_output:
                    parts.append(f"{str(step.model_output).strip()}\n")
                if step.observations:
                    parts.append(f"Observation: {str(step.observations).strip()}\n")
                parts.append("\n")
                emit_worker_event({"kind": "thinking", "text": "".join(parts)})
                if step.error is None and finished is not None:
                    return finished
                # A failed turn rejects its finish call; the model gets another step.
                finished = None
            elif isinstance(step, FinalAnswerStep):
                final_ans = step.output
    except Exception as exc:
        if _is_user_stopped(exc):
            return user_stopped_payload(PPT_MASTER_STOPPED_MSG)
        raise

    # At the step limit, provide_final_answer turns a failed last request into
    # answer text. Returning that text as ok would show a provider error as the reply.
    if isinstance(final_ans, str) and final_ans.startswith(FAILED_FINAL_REQUEST_PREFIX):
        return {"status": "error", "code": "FINAL_REQUEST_FAILED", "message": str(final_ans)}

    return {"status": "ok", "result": str(final_ans) if final_ans is not None else ""}
