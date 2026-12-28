# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""WriterAgent smolagents integration: model wrapper, executor, and factory."""

from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING, Any, Callable, Literal, cast

from plugin.contrib.smolagents.agents import ToolCallingAgent
from plugin.contrib.smolagents.memory import ActionStep, FinalAnswerStep, ToolCall
from plugin.contrib.smolagents.models import ChatMessage, Model, TokenUsage, remove_content_after_stop_sequences
from plugin.contrib.smolagents.monitoring import AgentLogger, LogLevel
from plugin.contrib.smolagents.tools import Tool as SmolTool
from plugin.contrib.smolagents.utils import AgentToolExecutionError
from plugin.chatbot import smol_examples
from plugin.chatbot.sticky_reply import StickyReplyToUserTool, interpret_sticky_final_answer
from plugin.chatbot.tool_loop_state import format_running_tool_line
from plugin.chatbot.web_research_chat import clip_sub_agent_history, document_open_step_chat_text
import plugin.framework.config as config
from plugin.framework.constants import READ_DELEGATE_TOOL_NAME
from plugin.framework.errors import (
    ToolExecutionError,
    make_tool_error,
    resolve_exception_message,
    format_error_payload,
)
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.i18n import _
from plugin.framework.logging import format_tool_args_for_thinking
from plugin.framework.log_redaction import redact_log_text
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import is_cancelled
from plugin.framework.tool import field_from_tool_arguments, prepare_tool_call, tracks_tool_undo
from plugin.doc.agent_undo import track_tool_undo
from plugin.doc.specialized_catalog import InnerToolCall


# Test patch seam: tests patch plugin.chatbot.smol_agent.get_api_config / get_config.
def get_api_config() -> dict[str, Any]:
    return config.get_api_config()


def get_config(key: str) -> Any:
    return config.get_config(key)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugin.chatbot.chat_sidebar_mode import SidebarMode
    from plugin.framework.send_cancellation import SendCancellation
    from plugin.framework.tool import ToolBase
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

# Child logger for per-call adapter lines, so they can be filtered apart from the model wrapper.
_spec_log = logging.getLogger(__name__ + ".specialized")

SmolInputsStyle = Literal["librarian", "specialized"]


def to_smol_inputs(parameters: dict[str, Any] | None, *, style: SmolInputsStyle = "librarian") -> dict[str, dict[str, Any]]:
    """Convert ToolBase ``parameters`` (JSON Schema) to smolagents ``inputs`` dict.

    Always copy ``enum`` and ``items`` when present. Default type is ``string`` for
    librarian style, ``any`` for specialized style.
    """
    schema = parameters or {}
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    default_type = "string" if style == "librarian" else "any"
    out: dict[str, dict[str, Any]] = {}
    for param_name, spec in props.items():
        merged = dict(spec)
        merged["type"] = spec.get("type", default_type)
        merged["description"] = spec.get("description", "")
        merged["nullable"] = param_name not in required
        out[param_name] = merged
    return out


class SmolToolAdapter(SmolTool):
    """Wraps a ``ToolBase`` for smolagents with configurable execution semantics."""

    skip_forward_signature_validation: bool = True
    _inner_tool: ToolBase
    _inner_tctx: ToolContext
    _safe: bool
    _on_result: Callable[[str, Any], None] | None
    name: str
    description: str
    is_final_answer_tool: bool
    inputs: dict[str, dict[str, str | type | bool]]
    output_type: str

    def __init__(
        self,
        tool: ToolBase,
        tctx: ToolContext,
        *,
        safe: bool = False,
        inputs_style: SmolInputsStyle = "librarian",
        on_result: Callable[[str, Any], None] | None = None,
    ) -> None:
        self._inner_tool = tool
        self._inner_tctx = tctx
        self._safe = safe
        self._on_result = on_result
        self.name = cast("str", tool.name or "")
        # ToolBaseDummy subclasses (e.g. AnalyzeDataTool) define description as a bare attribute
        # without get_description() or is_final_answer_tool; support them gracefully.
        if hasattr(tool, "get_description"):
            self.description = tool.get_description(tctx.doc_type)
        else:
            self.description = tool.description
        self.is_final_answer_tool = getattr(tool, "is_final_answer_tool", False)
        self.inputs = to_smol_inputs(tool.get_parameters(tctx.doc_type), style=inputs_style)
        self.output_type = "any" if inputs_style == "librarian" else "object"
        super().__init__()

    @property
    def mutating(self) -> bool:
        """Whether the wrapped tool detects document mutation."""
        return self._inner_tool.detects_mutation()

    def forward(self, *args: Any, **kwargs: Any) -> Any:
        # Handle positional args robustly
        if len(args) == 1 and isinstance(args[0], dict):
            kwargs = {**args[0], **kwargs}
        elif args:
            input_keys = list(self.inputs.keys())
            for i, val in enumerate(args):
                if i < len(input_keys):
                    kwargs[input_keys[i]] = val

        tool = self._inner_tool
        ctx = self._inner_tctx

        # prepare_tool_call is the only argument check for this tool (WriterAgentToolCallingAgent
        # skips smolagents' validator): schema filter, coercion, validate(), and the same
        # VALIDATION_ERROR payload as ToolRegistry.execute.
        prepared = prepare_tool_call(tool, ctx, self.name, kwargs)
        if prepared.error is not None:
            result = prepared.error
        elif getattr(ctx, "read_only_target", False) is True and tool.detects_mutation(prepared.kwargs):
            # Refuse a mutating tool on a read-only target before dispatch,
            # with the same flag and code as ToolRegistry.execute.
            result = make_tool_error(
                "This document is open for read-only document_research access; writes are not allowed.",
                code="READ_ONLY_TARGET",
                **prepared.details,
            )
        else:
            kwargs = prepared.kwargs
            if self._safe:
                call_args: tuple[Any, ...] = (ctx,)
                call_kw = kwargs
                runner: Callable[..., Any] = tool.execute_safe
            else:
                call_args = (ctx, kwargs)
                call_kw = {}
                runner = tool.execute_args

            if tool.is_async():
                _spec_log.debug("SmolToolAdapter executing async tool '%s' on worker", self.name)
                result = runner(*call_args, **call_kw)
            else:
                # Note: Even tools that do not strictly require UNO (like Librarian's MemoryTool)
                # are marshalled to the main thread here if they are sync.
                # This sync-default policy is intentional and the extra hop is acceptable.
                _spec_log.debug("SmolToolAdapter executing sync tool '%s' on main thread", self.name)
                # functools.partial keeps tool kwargs out of main.call's timeout/bound_scope
                # parameters; execute_args / positional-only ctx on ToolBase.execute_safe avoid ctx collisions.
                call = functools.partial(runner, *call_args, **call_kw)
                if tracks_tool_undo(tool, ctx, self.name, kwargs):
                    call = track_tool_undo(ctx.doc)(call)
                result = main.call(call)
            # Like ToolRegistry.execute: say which arguments were dropped instead of ignoring them silently.
            if prepared.ignored and isinstance(result, dict):
                result.setdefault("ignored_parameters", prepared.ignored)

        if self._on_result is not None:
            self._on_result(self.name, result)
        return result


class InnerCallRecorder(SmolToolAdapter):
    """SmolToolAdapter that logs every call as InnerToolCall(name, result, mutating) into *calls*.

    Specialized loops hand that log to apply_inner_outcome to grade the delegation.
    ``safe=True`` turns a raising tool into an error result. An exception that leaves
    ``forward`` means the tool did not run (except at interpreter shutdown); it is logged
    as a failed call and re-raised, which ends the model's current turn.
    ``WriterAgentToolCallingAgent`` also calls ``record_not_run`` for a cut-off
    call, for leftover JSON arguments that are refused before the tool runs,
    and for calls it skips after a turn has already failed.
    """

    _calls: list[InnerToolCall]

    def __init__(
        self,
        tool: ToolBase,
        tctx: ToolContext,
        calls: list[InnerToolCall],
    ) -> None:
        super().__init__(tool, tctx, safe=True, inputs_style="specialized")
        self._calls = calls

    def record_not_run(self, reason: str, *, code: str = "TOOL_EXECUTION_ERROR") -> None:
        """Record that this tool did not run so outcome grading counts it as a failed call."""
        error = make_tool_error(f"Tool '{self.name}' did not run: {reason}", code=code)
        # mutating=False: no editing tool ran, so record_edits keeps NO_EDIT_TOOL_NOTE.
        self._calls.append(InnerToolCall(self.name, error, mutating=False))

    def forward(self, *args: Any, **kwargs: Any) -> Any:
        try:
            result = super().forward(*args, **kwargs)
        except Exception as exc:
            self.record_not_run(resolve_exception_message(exc))
            raise
        self._calls.append(InnerToolCall(self.name, result, self.mutating))
        return result


class WriterAgentSmolModel(Model):
    """
    A wrapper that implements `smolagents.models.Model` by delegating
    requests to WriterAgent's `LlmClient` (`plugin.framework.client.llm_client`).
    """

    api: LlmClient
    max_tokens: int
    model_id: str | None
    _status_callback: Callable[[str], None] | None
    _cancel: SendCancellation | None

    def __init__(
        self,
        llm_client: LlmClient,
        max_tokens: int = 1024,
        status_callback: Callable[[str], None] | None = None,
        cancel: SendCancellation | None = None,
    ) -> None:
        # Note: Model.kwargs are intentionally ignored; request_with_tools defines wire keys.
        super().__init__()
        self.api = llm_client
        self.max_tokens = max_tokens
        self.model_id = self.api.config.get("model")
        self._status_callback = status_callback
        self._cancel = cancel

    def generate(
        self,
        messages: list[ChatMessage],
        stop_sequences: list[str] | None = None,
        response_format: dict[str, str] | None = None,
        tools_to_call_from: list[SmolTool] | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        completion_kwargs = self._prepare_completion_kwargs(
            messages=cast("list[ChatMessage | dict[str, Any]]", messages),
            stop_sequences=stop_sequences,
            tools_to_call_from=tools_to_call_from,
            **kwargs,
        )

        msg_dicts = completion_kwargs.get("messages", [])
        tools = completion_kwargs.get("tools", None)
        fmt = completion_kwargs.get("response_format", response_format)

        if self._status_callback:
            self._status_callback("Thinking...")

        # Preserve the known-good smolagents request shape: schemas are both in the
        # smol prompt and on the wire. Some local backends select a different parser
        # path when OpenAI-style tools are present.
        result = self.api.request_with_tools(
            msg_dicts,
            max_tokens=self.max_tokens,
            tools=tools,
            model=self.model_id,
            response_format=fmt,
            prepend_dev_build_system_prefix=False,
            cancel=self._cancel,
        )

        if self._status_callback:
            self._status_callback("Model responded, processing...")

        content = result.get("content") or ""
        if stop_sequences is not None:
            trimmed = remove_content_after_stop_sequences(content, stop_sequences)
            if trimmed is not None:
                content = trimmed

        usage = result.get("usage") or {}
        token_usage = TokenUsage(input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0)) if usage else None
        return ChatMessage.from_dict({"role": "assistant", "content": content, "tool_calls": result.get("tool_calls") or None, "finish_reason": result.get("finish_reason")}, raw=result, token_usage=token_usage)


_FAILED_FINAL_REQUEST_PREFIX = "Error in generating final LLM output:"


def _final_answer_plain_text(final_ans: Any) -> str:
    """Join a wrap-up answer to one string, including a list of content parts."""
    if isinstance(final_ans, list):
        bits: list[str] = []
        for part in final_ans:
            if isinstance(part, dict):
                bits.append(str(part.get("text") or ""))
            else:
                bits.append(str(part))
        return "".join(bits)
    return "" if final_ans is None else str(final_ans)


def _failed_final_request_text(final_ans: Any) -> str | None:
    """Return the wrap-up failure text, or None when *final_ans* is a real answer."""
    text = _final_answer_plain_text(final_ans).strip()
    if text.startswith(_FAILED_FINAL_REQUEST_PREFIX):
        return text
    return None


class SmolAgentExecutor:
    """Executes a smolagent and streams its progress to the document chat UI."""

    ctx: ToolContext

    def __init__(self, ctx: ToolContext) -> None:
        """Initialize the executor with the tool context.

        Args:
            ctx: ToolContext with doc, services, and UI callbacks.
        """
        self.ctx = ctx

    def _abort_if_stopped(self, agent: Any) -> None:
        if is_cancelled(self.ctx.send_cancellation):
            agent.interrupt()
            raise ToolExecutionError("Task stopped by user.", code="USER_STOPPED")

    def run(self, agent: Any, task: str, tool_call_handler: Callable[[ToolCall], Any] | None = None) -> Any:
        """Run the agent and stream its steps.

        Args:
            agent: The smolagents Agent instance to run.
            task: The task string for the agent.
            tool_call_handler: Optional callback to handle ToolCall steps.
                              If provided, it should handle UI reporting for tools.
                              If it returns a value that is not None, the loop exits
                              and returns that value (useful for error payloads).

        Returns:
            The final answer from the agent.

        Raises:
            ToolExecutionError: If the task is stopped by the user or an error occurs.
        """
        final_ans = None
        stream_iter = agent.run(task, stream=True)

        try:
            self._abort_if_stopped(agent)
            for step in stream_iter:
                self._abort_if_stopped(agent)

                if isinstance(step, ToolCall):
                    if tool_call_handler:
                        res = tool_call_handler(step)
                        if res is not None:
                            agent.interrupt()
                            return res
                    else:
                        # Default ToolCall handling
                        if self.ctx.append_thinking_callback:
                            safe_args = format_tool_args_for_thinking(step.arguments)
                            self.ctx.append_thinking_callback(format_running_tool_line(step.name, safe_args))
                        if self.ctx.status_callback:
                            self.ctx.status_callback(_("Tool: %s...") % step.name)

                elif isinstance(step, ActionStep):
                    if self.ctx.append_thinking_callback:
                        msg = f"Step {step.step_number}:\n"
                        text = step.model_output
                        if not text and step.model_output_message is not None:
                            text = step.model_output_message.content
                        if text:
                            msg += f"{str(text).strip()}\n"

                        if step.observations:
                            msg += f"Observation: {str(step.observations).strip()}\n"

                        self.ctx.append_thinking_callback(msg + "\n")

                elif isinstance(step, FinalAnswerStep):
                    final_ans = step.output

                self._abort_if_stopped(agent)

            # At the step limit, provide_final_answer turns a failed last request
            # into answer text. Returning that text would show a provider error as
            # the reply, and web research would cache it as a successful result.
            failed_text = _failed_final_request_text(final_ans)
            if failed_text is not None:
                raise ToolExecutionError(failed_text)
            return final_ans
        finally:
            close_fn = getattr(stream_iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as err:
                    log.debug("Error closing agent run generator: %s", err)

    def execute_safe(self, agent: Any, task: str, tool_call_handler: Callable[[ToolCall], Any] | None = None, *, stop_message: str, error_prefix: str) -> Any:
        """Execute the agent safely, catching errors and formatting them for the UI.

        Args:
            agent: The smolagents Agent instance to run.
            task: The task string for the agent.
            tool_call_handler: Optional callback to handle ToolCall steps.
            stop_message: Message to show if the user stops the task.
            error_prefix: Prefix for general error messages.

        Returns:
            The final answer or a formatted error payload.
        """
        try:
            return self.run(agent, task, tool_call_handler=tool_call_handler)
        except ToolExecutionError as e:
            if e.code == "USER_STOPPED":
                err = ToolExecutionError(stop_message, code="USER_STOPPED")
                return format_error_payload(err)
            log.exception("%s execution failed", error_prefix)
            err = ToolExecutionError(f"{error_prefix}: {str(e)}", code=e.code, details=e.details)
            return format_error_payload(err)
        except Exception as e:
            log.exception("%s failed", error_prefix)
            err = ToolExecutionError(f"{error_prefix}: {str(e)}")
            return format_error_payload(err)


def create_smol_model(
    ctx: ToolContext | None = None,
    *,
    client: LlmClient | None = None,
    max_tokens: int | None = None,
    status_callback: Callable[[str], None] | None = None,
    cancel: SendCancellation | None = None,
) -> WriterAgentSmolModel:
    """Construct a WriterAgentSmolModel with configured client, max tokens, and callbacks."""
    if max_tokens is None:
        max_tokens = int(get_config("chat_max_tokens"))
    if cancel is None and ctx is not None:
        cancel = ctx.send_cancellation
    if status_callback is None and ctx is not None:
        status_callback = ctx.status_callback
    if client is None:
        uno_ctx = ctx.ctx if ctx is not None else None
        api_cfg = get_api_config()
        client = LlmClient(api_cfg, uno_ctx, cancel=cancel)
    return WriterAgentSmolModel(
        client,
        max_tokens=max_tokens,
        status_callback=status_callback,
        cancel=cancel,
    )


def call_tool_unvalidated(
    agent: ToolCallingAgent,
    tool: Any,
    tool_name: str,
    arguments: dict[str, Any] | str,
) -> Any:
    """Substitute state variables and invoke *tool* without schema validation."""
    resolved_args = agent._substitute_state_variables(arguments)
    # parse_json_if_needed leaves cut-off JSON as a string when finish_reason is
    # tool_calls or stop, and passing that string on would write it into the document.
    # Leading whitespace is ignored so a newline or space before the brace still refuses.
    if isinstance(resolved_args, str) and resolved_args.lstrip().startswith(("{", "[")):
        agent.on_call_not_run(ToolCall(tool_name, resolved_args, ""), "its arguments aren't valid JSON")
        raise AgentToolExecutionError(
            f"Tool '{tool_name}' did not run because its arguments aren't valid JSON.",
            agent.logger,
        )
    try:
        if isinstance(resolved_args, dict):
            return tool(**resolved_args, sanitize_inputs_outputs=True)
        return tool(resolved_args, sanitize_inputs_outputs=True)
    except Exception as e:
        # same text as ToolCallingAgent.execute_tool_call's tool branch (plugin/contrib/smolagents/agents.py)
        error_msg = (
            f"Error executing tool '{tool_name}' with arguments {str(resolved_args)}: {type(e).__name__}: {e}\n"
            "Please try again or use another tool"
        )
        raise AgentToolExecutionError(error_msg, agent.logger) from e


class WriterAgentToolCallingAgent(ToolCallingAgent):
    """ToolCallingAgent that skips smolagents' pre-validation for ``SmolToolAdapter`` tools.

    Smolagents validates argument types and unknown keys before the tool runs,
    which would reject coerced values (such as ``"1"`` or ``"true"``) and extra
    keys before WriterAgent's ``prepare_tool_call`` can coerce or drop them.
    """

    def on_call_not_run(
        self,
        call: ToolCall,
        reason: str = "the turn had already failed",
        *,
        code: str = "TOOL_EXECUTION_ERROR",
    ) -> None:
        tool = self.tools.get(call.name)
        # A skipped finish call is already graded as an unfinished run.
        if isinstance(tool, InnerCallRecorder) and not tool.is_final_answer_tool:
            tool.record_not_run(reason, code=code)

    def execute_tool_call(self, tool_name: str, arguments: dict[str, str] | str) -> Any:
        tool = self.tools.get(tool_name)
        if not isinstance(tool, SmolToolAdapter):
            return super().execute_tool_call(tool_name, arguments)

        return call_tool_unvalidated(self, tool, tool_name, arguments)


class StepConsoleLogger(AgentLogger):
    """Prints the sub-agent task and each step to stdout at INFO, with secrets redacted."""

    def __init__(self) -> None:
        super().__init__(level=LogLevel.INFO)

    def log(self, *args: Any, level: int | str | LogLevel = LogLevel.INFO, **kwargs: Any) -> None:
        lines = [redact_log_text(str(a)) for a in args]
        super().log(*lines, level=level, **kwargs)

    def log_task(self, content: str, subtitle: str, title: str | None = None, level: LogLevel = LogLevel.INFO) -> None:
        # AgentLogger.log_task escapes "[...]" before log() runs, which would hide a
        # registered secret containing brackets from the exact-match masker.
        super().log_task(redact_log_text(content), subtitle, title, level)

    def log_error(self, error_message: str) -> None:
        # AgentLogger.log_error escapes "[...]" before log() runs (every AgentError calls it,
        # and tool errors quote the arguments); redact first so the exact-match masker still sees the secret.
        super().log_error(redact_log_text(error_message))


def build_toolcalling_agent(ctx: ToolContext, tools: Sequence[SmolTool], *, instructions: str, final_answer_tool_name: str, examples_block: str) -> WriterAgentToolCallingAgent:
    """Shared construction for smolagents runs (same config as main chat: model, max_tokens, max_steps).

    ``examples_block`` may use ``__FINAL_ANSWER_TOOL__`` or the literal finish tool name.
    """
    max_steps = get_config("chatbot.max_tool_rounds")
    smol_model = create_smol_model(ctx)
    return WriterAgentToolCallingAgent(
        tools=list(tools),
        model=smol_model,
        max_steps=max_steps,
        instructions=instructions,
        final_answer_tool_name=final_answer_tool_name,
        system_prompt_examples=examples_block,
        logger=StepConsoleLogger(),
    )


def run_inner_tool_agent(
    ctx: ToolContext,
    tools: Sequence[SmolTool],
    *,
    instructions: str,
    examples_key: str,
    final_answer_tool_name: str,
    task: str,
    stop_message: str,
    error_prefix: str,
    tool_call_handler: Callable[[ToolCall], Any] | None = None,
) -> Any:
    """Build and execute a tool-calling agent loop safely."""
    examples_block = smol_examples.get_examples_block(examples_key)
    agent = build_toolcalling_agent(
        ctx,
        tools,
        instructions=instructions,
        final_answer_tool_name=final_answer_tool_name,
        examples_block=examples_block,
    )
    # execute_safe calls interrupt() before it reports USER_STOPPED, which
    # closes the model's HTTP client. Returning from this loop without that
    # leaves agent.run() going after the sidebar has stopped.
    return SmolAgentExecutor(ctx).execute_safe(
        agent,
        task,
        tool_call_handler=tool_call_handler,
        stop_message=stop_message,
        error_prefix=error_prefix,
    )


def document_open_tool_handler(ctx: ToolContext) -> Callable[[ToolCall], None]:
    """Brainstorming and writing report each research_delegate_read in the chat.

    The status line is the tool name alone. Deep research does not use this
    handler, so its steps keep the executor default (``Tool: name...``).
    """
    status_callback = ctx.status_callback
    append_thinking_callback = ctx.append_thinking_callback
    chat_append_callback = ctx.chat_append_callback

    def tool_call_handler(step: ToolCall) -> None:
        if step.name == READ_DELEGATE_TOOL_NAME and chat_append_callback:
            chat_append_callback(
                document_open_step_chat_text(field_from_tool_arguments(step.arguments, "path_or_name"))
            )
        if append_thinking_callback:
            safe_args = format_tool_args_for_thinking(step.arguments)
            append_thinking_callback(format_running_tool_line(step.name, safe_args))
        if status_callback:
            status_callback(_("%s...") % step.name)

    return tool_call_handler


def run_smol_side_turn(
    ctx: ToolContext,
    *,
    query: str,
    history_text: str | None,
    tools: Sequence[ToolBase],
    instructions: str,
    examples_key: str,
    mode: SidebarMode | None = None,
    status_message: str,
    stop_message: str,
    error_prefix: str,
    collector_safe: bool = True,
    inputs_style: SmolInputsStyle = "specialized",
    tool_call_handler: Callable[[ToolCall], Any] | None = None,
) -> dict[str, Any]:
    """One smol turn shared by brainstorming, writing plan, and deep research.

    Status text, the stop message, and whether a document open is written into
    the chat stay arguments so deep research can keep the executor's default tool
    status.
    """
    status_callback = ctx.status_callback
    history_text = clip_sub_agent_history(history_text)
    if status_callback:
        status_callback(status_message)

    reply_tool: Any | None = None
    if mode is not None:
        reply_tool = StickyReplyToUserTool(mode)

    on_result = reply_tool.record_tool_result if reply_tool is not None else None
    smol_tools: list[SmolTool] = [
        SmolToolAdapter(t, ctx, safe=collector_safe, inputs_style=inputs_style, on_result=on_result)
        for t in tools
    ]

    if reply_tool is not None:
        smol_tools.append(SmolToolAdapter(reply_tool, ctx, safe=False, inputs_style="librarian"))

    task = f"### CONVERSATION HISTORY:\n{history_text or 'None'}\n\n### CURRENT QUERY:\n{query}"
    res = run_inner_tool_agent(
        ctx,
        smol_tools,
        instructions=instructions,
        examples_key=examples_key,
        final_answer_tool_name="reply_to_user",
        task=task,
        stop_message=stop_message,
        error_prefix=error_prefix,
        tool_call_handler=tool_call_handler,
    )
    if isinstance(res, dict) and res.get("status") == "error":
        return res
    # At the step limit smolagents asks once more for an answer, and the model may send nothing.
    no_answer = _("The agent stopped without an answer.")
    if res is None or not str(res).strip():
        return make_tool_error(no_answer)
    if mode is not None and mode.leave_status is not None:
        outcome = interpret_sticky_final_answer(res, leave_status=mode.leave_status)
        if outcome.get("status") == "ok" and not str(outcome.get("result") or "").strip():
            # Keep status "ok": the error branch sends mode_finished and drops the user out of the mode.
            return {**outcome, "result": no_answer}
        return outcome
    return {"status": "ok", "result": str(res)}
