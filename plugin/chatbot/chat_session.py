from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.chatbot.history_db import get_chat_history
from plugin.framework.client.shim_helpers import snapshot_text
from plugin.framework.html_stripper import strip_html_tags, text_has_real_html_tag

if TYPE_CHECKING:
    from collections.abc import Callable

    from plugin.chatbot.compaction import CompactionState

log = logging.getLogger(__name__)

# Stop stores this banner as its own assistant message (tool_loop_actions.STOP_LINE
# wraps it in newlines). The rich-text renderer matches it to paint the banner as
# the last paragraph of the answer it stopped.
STOP_BANNER = "[Stopped by user]"
# Streamed tokens live in this row until add_assistant_message replaces it;
# not a history write.
OPEN_TRANSCRIPT = "_open_transcript"
# Sidebar-only slash output (/help, /remember). Kept in session.messages for repaint,
# omitted from messages_for_llm (see compaction.sanitize_tool_pairs).
SLASH_LOCAL = "_slash_local"


def strip_legacy_document_suffix(content: str) -> str:
    """Drop the document excerpt that older histories stored at the end of the system message."""
    marker = "\n\n[DOCUMENT CONTENT]\n"
    if content.endswith("\n[END DOCUMENT]") and marker in content:
        return content[: content.rfind(marker)]
    return content


def history_open_failed_text() -> str:
    """Return the user-facing history warning translated at call time for sidebar display and test assertions."""
    from plugin.framework.i18n import _

    return _("Chat history could not be opened. This conversation will not be saved.")


def history_save_failed_text() -> str:
    """Return the user-facing warning shown after a history write fails."""
    from plugin.framework.i18n import _

    return _("Chat history could not be saved. Changes to this chat, including Clear, may not be saved.")


def request_tail(session: ChatSession) -> str:
    """Return dynamic per-request context (such as the document snapshot).

    Everything that changes per request lives after the cache breakpoint so
    earlier history and system prompts stay cacheable across turns.
    """
    return snapshot_text(session.document_context)

# ---------------------------------------------------------------------------
# ChatSession - holds conversation history for multi-turn chat
# ---------------------------------------------------------------------------


class ChatSession:
    """Maintains the message history for one sidebar chat session."""

    session_id: str | None
    db: Any
    _dropped_db: Any
    messages: list[dict[str, Any]]
    base_system_prompt: str
    document_context: str
    compaction: CompactionState | None
    history_notice: str
    history_notice_at: int | None

    def __init__(self, system_prompt: str | None = None, session_id: str | None = None) -> None:
        self.session_id = session_id
        self.db = None
        self._dropped_db = None
        self.history_notice = ""
        self.history_notice_at = None
        self.messages = []
        self.base_system_prompt = system_prompt or ""
        self.document_context = ""

        # Cached view over ChatSession.messages; never persisted.
        # New chat / clear() must drop it or the next send would keep
        # summarizing against a stale first_kept_index.
        self.compaction = None

        if session_id:
            try:
                self.db = get_chat_history(session_id)
                self.messages = self.db.get_messages()
                if self.messages:
                    first = self.messages[0]
                    if isinstance(first, dict) and first.get("role") == "system" and isinstance(first.get("content"), str):
                        first["content"] = strip_legacy_document_suffix(first["content"])
            except Exception:
                log.exception("ChatSession history load failed")
                if self.db is None:
                    # The backend never opened: the session runs in memory and the
                    # sidebar shows history_notice so the user knows nothing is saved.
                    self.history_notice = history_open_failed_text()
                else:
                    # Backend opened, then get_messages raised: drop the handle
                    # so later writes cannot append onto an unreadable file, and
                    # do not insert a system row that would replace that file
                    # with a one-message session. The first write sets
                    # history_notice; open itself stays silent.
                    self._dropped_db = self.db
                    self.db = None
                    return

        # Empty new session still seeds and is written. If the backend never
        # opened, there is no file to protect, so the prompt stays in memory
        # for this run and nothing is written.
        if not self.messages and self.base_system_prompt:
            self._seed_system_message()

    def retarget_session(self, session_id: str) -> None:
        """Point this session at *session_id*'s history and keep the in-memory transcript.

        Save As copies the old rows onto the new id, then the open sidebar
        keeps ``messages``, compaction, and any save-failed notice. Later
        writes go to the new id. When writes are already stopped, Clear
        retries ``_dropped_db``, so that handle moves too.
        """
        self.session_id = session_id
        if self.db is not None:
            self.db = get_chat_history(session_id)
        elif self._dropped_db is not None:
            self._dropped_db = get_chat_history(session_id)

    def _save(self, write: Callable[[Any], None]) -> None:
        """Run one history write, or stop saving until Clear if it fails."""
        if self.db is None:
            # Load parked an unreadable backend in _dropped_db. The first write
            # tells the user the chat is not being saved; later writes stay in
            # memory until Clear retries the backend.
            if self._dropped_db is not None and not self.history_notice:
                self.history_notice = history_save_failed_text()
                self.history_notice_at = len(self.messages)
            return
        try:
            write(self.db)
        except Exception:
            log.exception("ChatSession history write failed")
            # Stop saving so later turns are not written with an earlier row
            # missing between them. Keep the backend so Clear can retry it:
            # replace_messages rewrites the whole session in one transaction.
            self._dropped_db = self.db
            self.db = None
            self.history_notice = history_save_failed_text()
            self.history_notice_at = len(self.messages)

    def _seed_system_message(self) -> None:
        """Reset memory to just the system prompt and write history once."""
        self.messages = []
        self.document_context = ""
        if self.base_system_prompt:
            self.set_system_context(self.base_system_prompt, "")
        self._save(lambda db: db.replace_messages(list(self.messages)))

    def set_system_context(self, base_prompt: str, doc_text: str = "") -> None:
        """Update the system prompt and document context.

        base_system_prompt = base_prompt; document_context = doc_text.
        messages[0] content is base_prompt only. Insert a system row when the
        first row is not a system dict. Do not touch the DB.
        """
        self.base_system_prompt = base_prompt
        self.document_context = doc_text

        # Rows without role=system get a system header inserted; malformed dicts must not raise KeyError.
        first = self.messages[0] if self.messages else None
        if not isinstance(first, dict) or first.get("role") != "system":
            self.messages.insert(0, {"role": "system", "content": base_prompt})
        else:
            first["content"] = base_prompt

    def refresh_document_context(self, model: Any, ctx: Any, *, selection: Any | None = None) -> None:
        """Reload the Chat system prompt and document context from the live document.

        Excerpt is stored on document_context, not messages[0].
        selection: the turn's pinned Writer range, so the markers show where the model's edits land.

        Why this lives on ChatSession, not panel_factory: the factory only wires
        XDL/controls. Mode switch, each send, and mid-loop refresh after a
        mutating tool all need a fresh snapshot. Send/tool_loop call this
        helper; they do not import the builder.
        """
        # Lazy: UNO-free boundary (document_helpers/prompts pull UNO helpers; config/constants grouped here).
        from plugin.doc.document_helpers import get_document_context_for_chat
        from plugin.framework.config import get_config
        from plugin.framework.constants import CHAT_DOCUMENT_CONTEXT_MAX_CHARS
        from plugin.framework.prompts import get_chat_system_prompt_for_document

        extra_instructions = str(get_config("additional_instructions") or "")
        base_prompt = get_chat_system_prompt_for_document(model, extra_instructions, ctx=ctx)
        doc_text = get_document_context_for_chat(
            model, CHAT_DOCUMENT_CONTEXT_MAX_CHARS, include_end=True, include_selection=True, ctx=ctx, selection=selection
        )
        self.set_system_context(base_prompt, doc_text)

    def messages_for_request(self) -> list[dict[str, Any]]:
        """Return the messages to send to the LLM for a request.

        Starts with messages_for_llm(self), then folds request_tail(self)
        into the trailing message:
        - On normal chat turns (ending in a user message), the snapshot is
          placed at the tail of the newest user turn as a content block, keeping
          the newest user turn a consistent shape (list of content blocks) and
          preserving prompt cache prefix stability.
        - On tool rounds (ending in a tool message), the snapshot is folded
          into the last tool result message so models (like gpt-oss-20b) do not
          see an instruction-less trailing user message and enter runaway edit loops.
        Does not mutate self.messages or self.compaction.
        """
        # Lazy: cycle (compaction imports ChatSession from chat_session).
        from plugin.chatbot.compaction import messages_for_llm

        view = [dict(m) for m in messages_for_llm(self)]
        if not view:
            return view

        tail = request_tail(self)
        last = view[-1]
        role = last.get("role")

        if role == "user":
            # Strict-alternation templates reject two adjacent user turns; the tail folds into the last user message.
            content = last.get("content")
            if isinstance(content, str):
                parts = [{"type": "text", "text": content}]
            elif isinstance(content, list):
                parts = list(content)
            else:
                parts = [{"type": "text", "text": str(content or "")}]
            if tail:
                # Many chat templates join text parts with no separator; the blank line keeps the user's last words off the snapshot header.
                parts.append({"type": "text", "text": f"\n\n{tail}"})
            new_last = dict(last, content=parts)
            return view[:-1] + [new_last]

        if role == "tool" and tail:
            # A user turn after a tool result reads as a new request (gpt-oss-20b re-edits in a loop on it);
            # folding the snapshot into the tool result keeps the model in tool-response state.
            content = last.get("content")
            new_content: Any
            if isinstance(content, str):
                new_content = f"{content}\n\n{tail}" if content else tail
            elif isinstance(content, list):
                # Many chat templates join text parts with no separator; keep the same blank line as the user branch.
                new_content = list(content) + [{"type": "text", "text": f"\n\n{tail}"}]
            else:
                new_content = f"{content}\n\n{tail}" if content is not None else tail
            new_last = dict(last, content=new_content)
            return view[:-1] + [new_last]

        return view

    def add_user_message(self, content: Any) -> None:
        self.messages.append({"role": "user", "content": content})
        self._save(lambda db: db.add_message("user", content))

    def save_last_user_content(self, content: Any) -> None:
        """Save content after the caller replaces the last user row in memory (image removed or audio transcribed)."""
        self._save(lambda db: db.update_last_user_content(content))

    def add_assistant_message(self, content: Any = None, tool_calls: Any = None, reasoning_replay: Any = None) -> None:
        msg = {"role": "assistant", "content": content or ""}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        if reasoning_replay:
            msg.update(reasoning_replay)
        # Streamed tokens sit in an open row so the sidebar can paint them.
        # The committed message replaces the open row the sidebar painted from;
        # keeping both would show the answer twice, and the open row is not a
        # history write.
        if self.messages and self.messages[-1].get(OPEN_TRANSCRIPT):
            self.messages.pop()
        self.messages.append(msg)
        # Tool-only turns keep content out of disk history; empty assistant text is not persisted.
        if content:
            self._save(lambda db: db.add_message("assistant", content))

    def add_tool_result(self, tool_call_id: str, content: Any) -> None:
        self.messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": content})
        # Note: We do NOT persist tool results to history_db.
        # This keeps the persistent history clean of tool formatting requirements.

    def clear(self) -> None:
        """Reset to just the system prompt."""
        self.compaction = None
        if self._dropped_db is not None:
            # Clear rewrites the whole session, so it cannot leave a hole in
            # history. Retry the backend that failed; leave sessions that never
            # opened untouched.
            self.db = self._dropped_db
            self._dropped_db = None
            self.history_notice = ""
            self.history_notice_at = None
        self._seed_system_message()


def message_text(content: Any, *, strip_html: bool = False) -> str:
    """Normalize user/assistant message content (string or multimodal parts list) to plain text."""
    if not isinstance(content, (str, list)):
        return ""
    if isinstance(content, str):
        if strip_html:
            return strip_html_tags(content)
        return content
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            if part:
                parts.append(part)
        elif isinstance(part, dict):
            if part.get("type") in ("text", None):
                txt = part.get("text")
                if txt is not None:
                    s = str(txt)
                    if s:
                        parts.append(s)
    text = "\n".join(parts)
    if strip_html:
        return strip_html_tags(text)
    return text


def append_slash_local_message(session: ChatSession, text: str) -> bool:
    """Persist a closed assistant row for local slash output (not an LLM turn)."""
    messages = session.messages
    if not text.strip():
        return False
    messages.append({"role": "assistant", "content": text, SLASH_LOCAL: True})
    return True


def fold_transcript_chunk(session: ChatSession, text: str, role: str = "assistant") -> bool:
    """Record *text* on ``session.messages``. The control is painted afterwards.

    User rows are already stored by the send path. Assistant tokens grow one
    open row until the committed message replaces it. The stop line is a
    separate message the turn writes when it closes, not a chunk matched by
    text. Returns True when the list changed.
    """
    messages = session.messages
    if not text.strip():
        return False
    if role == "user":
        # A user row already in session.messages (add_user_message at send
        # time) is still a paint. Returning False makes panel._paint_from_list
        # skip the session, so 'You:' waits for the first stream chunk and a
        # Stop before that token draws '[Stopped by user]' under the greeting.
        # Return True without appending again.
        if messages and messages[-1].get("role") == "user":
            return True
        messages.append({"role": "user", "content": text})
        return True
    if messages and messages[-1].get(OPEN_TRANSCRIPT):
        messages[-1]["content"] += text
        return True
    messages.append({"role": "assistant", "content": text, OPEN_TRANSCRIPT: True})
    return True


def session_history_items(session: ChatSession, greeting: str = "") -> list[tuple[str, str]]:
    """Build (role, content) pairs for session history display (skips system messages)."""
    # Tool-call lines ("[Running tool: ...]", "[tool: result]") are not restored:
    # they are live status text only. ChatSession.add_assistant_message writes
    # only non-empty content to history_db and add_tool_result writes nothing
    # (panel.py), so a reloaded session has no rows to draw them from.
    items: list[tuple[str, str]] = []
    if greeting:
        items.append(("assistant", greeting))
    notice = session.history_notice
    notice_at = session.history_notice_at if notice else None
    notice_pos: int | None = None
    if notice and notice_at is None:
        # Open failure has no failing message index; keep it under the greeting.
        items.append(("assistant", notice))
    for idx, msg in enumerate(session.messages):
        if notice_at is not None and idx == notice_at:
            notice_pos = len(items)
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            transcript = msg.get("_transcript_text")
            items.append(("user", transcript if isinstance(transcript, str) and transcript else message_text(content)))
        elif role == "assistant":
            if content:
                text = message_text(content)
                if text.strip() == STOP_BANNER:
                    _append_stop_banner(items, text)
                else:
                    items.append(("assistant", text))
            elif msg.get("tool_calls"):
                items.append(("assistant", "[Thinking...]"))
    if notice and notice_at is not None:
        # Insert after the loop so _append_stop_banner still joins a Stop line
        # to the partial answer instead of to the notice.
        if notice_pos is None:
            items.append(("assistant", notice))
        else:
            items.insert(notice_pos, ("assistant", notice))
    return items


def _append_stop_banner(items: list[tuple[str, str]], text: str) -> None:
    """Show the stop line as the last paragraph of the answer it stopped.

    The stop line is a separate assistant message whose content is
    "\n[Stopped by user]\n". Painted as its own row it gives a bold
    "Assistant:" label with nothing after it, the banner on the next line,
    and a double blank gap before the next "You:" row (every full repaint of a
    stopped turn, and the turn-end format after a Stop). Display only:
    session.messages and the model context keep the separate message.
    """
    if items and items[-1][0] == "assistant" and items[-1][1].strip():
        prev = items[-1][1]
        looks_html = text_has_real_html_tag(prev)
        # strip_html_tags joins adjacent blocks, so the blank line keeps the
        # banner on its own line in plain paints; HTML import ignores the whitespace.
        joined = prev + ("\n\n<p>%s</p>" % STOP_BANNER if looks_html else "\n\n" + STOP_BANNER)
        items[-1] = ("assistant", joined)
        return
    # Stop before the first token: no answer to attach to. Keep the row, without
    # the newlines that create the empty label line and the extra gap.
    items.append(("assistant", text.strip()))
