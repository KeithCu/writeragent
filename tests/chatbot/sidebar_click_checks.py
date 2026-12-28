# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure session planner and invariant checks for real-sidebar random click fuzzing.

Kept free of UNO imports (only importing pure-Python constants from ``plugin``)
so unit tests can exercise every check directly against plain JSON-serializable
session records without launching LibreOffice.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import random
import re
from typing import Any

from plugin.chatbot.chat_session import STOP_BANNER
from plugin.framework.client.shim_helpers import SNAPSHOT_HEADER

STOP_GRACE_SEC = 0.5
REST_TIMEOUT_SEC = 150.0
VALID_IDLE_LABELS = frozenset({"Send", "Record"})

QUESTION_RE = re.compile(r"\bQ-([WC])(\d+)\b")
PIECE_RE = re.compile(r"\bt([WC])(\d+)\.(\d+)\.(\d+)\b")
EDIT_RE = re.compile(r"\bE-([WC])(\d+)-(\d+)-(\d+)\b")
DOC_WORD_RE: dict[str, re.Pattern[str]] = {
    "W": re.compile(r"\b(?:Q-W\d+|tW\d+\.\d+\.\d+|E-W\d+-\d+-\d+|thinkW\d+\.\d+\.\d+)\b"),
    "C": re.compile(r"\b(?:Q-C\d+|tC\d+\.\d+\.\d+|E-C\d+-\d+-\d+|thinkC\d+\.\d+\.\d+)\b"),
}


def _seeded_rng(*parts: object) -> random.Random:
    digest = hashlib.sha256(":".join(str(p) for p in parts).encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def parse_question_id(question: str) -> tuple[str, int] | None:
    """Return ``(doc_code, q_num)`` for a question token like ``Q-W3``."""
    match = QUESTION_RE.search(question or "")
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text") is not None:
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _strip_snapshot(text: str) -> str:
    pos = text.find(SNAPSHOT_HEADER)
    return text[:pos] if pos >= 0 else text


def extract_question_and_round(messages: list[dict[str, Any]]) -> tuple[str | None, int]:
    """Return ``(question_id, round_idx)`` for the current turn in *messages*.

    ``round_idx`` is the number of assistant tool-call turns after the most
    recent ``role == "user"`` message.
    """
    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "user":
            last_user_idx = idx
            break
    if last_user_idx < 0:
        return None, 0
    user_text = _strip_snapshot(_message_text(messages[last_user_idx].get("content")))
    matches = list(QUESTION_RE.finditer(user_text))
    if not matches:
        return None, 0
    question = matches[-1].group(0)
    round_idx = 0
    for msg in messages[last_user_idx + 1 :]:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            round_idx += 1
    return question, round_idx


def calc_cell_for_edit(q_num: int, round_idx: int, call_idx: int) -> str:
    """Deterministic unique Calc cell address for one edit call."""
    col = chr(ord("A") + call_idx)
    row = (q_num - 1) * 6 + round_idx + 1
    return f"{col}{row}"


def plan_reply(seed: int, question: str, round_idx: int) -> dict[str, Any]:
    """Plan one deterministic mock-model reply from ``(seed, question, round_idx)``.

    Returns a plain dict describing thinking pieces, text pieces (0..25 with
    0..90 ms gaps), 1..3 tool calls across up to four rounds (``apply_content``
    at the end, ``write_range`` in its own cell, or a read tool), and a 1-in-16
    mid-stream break-off.
    """
    parsed = parse_question_id(question)
    if parsed is None:
        raise ValueError(f"invalid question id: {question!r}")
    doc, q_num = parsed

    q_rng = _seeded_rng(seed, question, "rounds")
    # 0..4 tool rounds (weighted slightly lower so sessions average ~10 s while still exercising 4 rounds).
    total_tool_rounds = q_rng.choice((0, 1, 1, 2, 3, 4))

    rng = _seeded_rng(seed, question, round_idx)
    n_pieces = rng.randint(0, 25)
    content_pieces: list[tuple[str, float]] = [
        (f"t{doc}{q_num}.{round_idx}.{i} ", round(rng.uniform(0.0, 0.090), 4))
        for i in range(n_pieces)
    ]
    planned_piece_tokens = [f"t{doc}{q_num}.{round_idx}.{i}" for i in range(n_pieces)]

    reasoning_pieces: list[tuple[str, float]] = []
    if rng.random() < 0.4:
        n_think = rng.randint(1, 4)
        reasoning_pieces = [
            (f"think{doc}{q_num}.{round_idx}.{i} ", round(rng.uniform(0.0, 0.045), 4))
            for i in range(n_think)
        ]

    tool_calls: list[dict[str, Any]] = []
    if round_idx < total_tool_rounds:
        n_calls = rng.randint(1, 3)
        for call_idx in range(n_calls):
            is_edit = rng.random() < (2.0 / 3.0)
            edit_id = f"E-{doc}{q_num}-{round_idx}-{call_idx}"
            if doc == "W":
                if is_edit:
                    tool_calls.append(
                        {
                            "name": "apply_content",
                            "args": {"target": "end", "content": [f"<p>{edit_id}</p>"]},
                            "edit_id": edit_id,
                            "cell": None,
                        }
                    )
                else:
                    tool_calls.append(
                        {
                            "name": "get_tree",
                            "args": {"strategy": "heading_only", "depth": 1},
                            "edit_id": None,
                            "cell": None,
                        }
                    )
            else:
                if is_edit:
                    cell = calc_cell_for_edit(q_num, round_idx, call_idx)
                    tool_calls.append(
                        {
                            "name": "write_range",
                            "args": {"range": [cell], "values": [[edit_id]]},
                            "edit_id": edit_id,
                            "cell": cell,
                        }
                    )
                else:
                    tool_calls.append(
                        {
                            "name": "get_sheet_summary",
                            "args": {},
                            "edit_id": None,
                            "cell": None,
                        }
                    )

    breaks_off = rng.randrange(16) == 0
    hang_after_chunks: int | None = None
    if breaks_off:
        total_chunks = len(reasoning_pieces) + len(content_pieces) + (len(tool_calls) * 2 if tool_calls else 0)
        hang_after_chunks = rng.randint(0, max(0, total_chunks - 1)) if total_chunks > 0 else 0

    return {
        "doc": doc,
        "question": question,
        "round": round_idx,
        "total_tool_rounds": total_tool_rounds,
        "reasoning_pieces": reasoning_pieces,
        "content_pieces": content_pieces,
        "planned_pieces": planned_piece_tokens,
        "tool_calls": tool_calls,
        "breaks_off": breaks_off,
        "hang_after_chunks": hang_after_chunks,
    }


def plan_session(seed: int) -> dict[str, Any]:
    """Build a deterministic click schedule for one fuzzing session from *seed*.

    One document or both; each active document asks 1 to 3 questions; each
    active document then does nothing, presses Stop after 0 to 4 s (one in five
    clicks Stop twice), or presses Clear; one session in three closes Calc after
    0.3 to 5 s with ``.uno:CloseDoc`` and opens a new one afterwards.
    """
    rng = _seeded_rng(seed, "session")
    mode = rng.randrange(4)
    if mode == 0:
        active_docs = ["W"]
    elif mode == 1:
        active_docs = ["C"]
    else:
        active_docs = ["W", "C"]

    doc_plans: dict[str, dict[str, Any]] = {}
    for doc in active_docs:
        n_questions = rng.randint(1, 3)
        questions = [f"Q-{doc}{i}" for i in range(1, n_questions + 1)]
        followup_kind = rng.choice(("none", "stop", "clear"))
        followup_q_idx = rng.randint(0, n_questions - 1)
        followup_delay_s = round(rng.uniform(0.0, 4.0), 3) if followup_kind != "none" else 0.0
        double_stop = followup_kind == "stop" and (rng.randrange(5) == 0)
        second_stop_gap_s = round(rng.uniform(0.05, 0.25), 3) if double_stop else 0.0
        doc_plans[doc] = {
            "questions": questions,
            "followup": followup_kind,
            "followup_q_index": followup_q_idx,
            "followup_delay_s": followup_delay_s,
            "double_stop": double_stop,
            "second_stop_gap_s": second_stop_gap_s,
        }

    close_calc = rng.randrange(3) == 0
    close_calc_after_s = round(rng.uniform(0.3, 5.0), 3) if close_calc else None

    return {
        "seed": seed,
        "active_docs": active_docs,
        "doc_plans": doc_plans,
        "close_calc": close_calc,
        "close_calc_after_s": close_calc_after_s,
    }


def _extract_piece_tokens(text: str) -> list[str]:
    return [m.group(0) for m in PIECE_RE.finditer(text or "")]


def _extract_edit_tokens(text: str, doc: str) -> list[str]:
    return [m.group(0) for m in EDIT_RE.finditer(text or "") if m.group(1) == doc]


def _is_prefix(actual: list[str], expected: list[str]) -> bool:
    return len(actual) <= len(expected) and expected[: len(actual)] == actual


def _doc_actions(actions: list[dict[str, Any]], doc: str) -> list[dict[str, Any]]:
    return [a for a in actions if a.get("doc") == doc]


def _last_clear_index(doc_actions: list[dict[str, Any]]) -> int:
    for idx in range(len(doc_actions) - 1, -1, -1):
        if doc_actions[idx].get("kind") == "clear":
            return idx
    return -1


def _question_windows(doc_actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build per-question time windows and stop/clear classifications for one doc."""
    ask_indices = [i for i, a in enumerate(doc_actions) if a.get("kind") == "ask"]
    windows: list[dict[str, Any]] = []
    for pos, idx in enumerate(ask_indices):
        ask = doc_actions[idx]
        next_idx = ask_indices[pos + 1] if pos + 1 < len(ask_indices) else len(doc_actions)
        between = doc_actions[idx + 1 : next_idx]
        effective_stops = [
            float(a["t"])
            for a in between
            if a.get("kind") == "stop" and a.get("stop_enabled_before") is True
        ]
        grey_stops = [
            float(a["t"])
            for a in between
            if a.get("kind") == "stop" and a.get("stop_enabled_before") is False
        ]
        clears = [float(a["t"]) for a in between if a.get("kind") == "clear"]
        windows.append(
            {
                "action_idx": idx,
                "question": str(ask["question"]),
                "sent": ask.get("sent", True),
                "effective_stops": effective_stops,
                "grey_stops": grey_stops,
                "clears": clears,
            }
        )
    return windows


def _check_rest(final_state: dict[str, dict[str, Any]], problems: list[str]) -> None:
    """Check 1: both chats come to rest within 150 s (Stop grey, Send or Record)."""
    for doc, state in final_state.items():
        if not state.get("at_rest"):
            problems.append(
                f"check1({doc}): chat did not come to rest within {REST_TIMEOUT_SEC:.0f}s "
                f"(waited {state.get('rest_wait_s', '?')}s)"
            )
        if state.get("stop_enabled") is not False:
            problems.append(f"check1({doc}): Stop button is not grey (stop_enabled={state.get('stop_enabled')!r})")
        label = str(state.get("send_label") or "")
        if label not in VALID_IDLE_LABELS:
            problems.append(f"check1({doc}): primary button label is {label!r}, expected Send or Record")


def _parse_stored_turns(stored_rows: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """Group non-system stored rows into ``(user_content, [assistant_contents...])``."""
    turns: list[tuple[str, list[str]]] = []
    for row in stored_rows:
        role = row.get("role")
        if role == "system":
            continue
        text = _message_text(row.get("content"))
        if role == "user":
            turns.append((text, []))
        elif role == "assistant":
            if turns:
                turns[-1][1].append(text)
            else:
                turns.append(("", [text]))
    return turns


def _check_stored_and_shown(
    actions: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    final_state: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    """Check 2: each question stored once with an answer row; stored & shown match model output."""
    for doc, state in final_state.items():
        if state.get("closed"):
            continue
        d_actions = _doc_actions(actions, doc)
        clear_idx = _last_clear_index(d_actions)
        clear_t = float(d_actions[clear_idx]["t"]) if clear_idx >= 0 else -1.0
        windows = _question_windows(d_actions)

        cleared_qs = [w["question"] for w in windows if w["action_idx"] < clear_idx]
        kept_windows = [w for w in windows if w["action_idx"] > clear_idx]

        stored_rows = list(state.get("stored_rows") or [])
        shown_text = str(state.get("shown_text") or "")
        turns = _parse_stored_turns(stored_rows)

        # Cleared questions must not survive Clear in stored history (user or assistant rows) or on screen.
        stored_all_text = "\n".join(
            _message_text(row.get("content")) for row in stored_rows if row.get("role") != "system"
        )
        for cq in cleared_qs:
            parsed = parse_question_id(cq)
            prefix = f"t{parsed[0]}{parsed[1]}." if parsed else ""
            if any(QUESTION_RE.search(u) and cq in u for u, _a in turns):
                problems.append(f"check2({doc}): cleared question {cq} still present in stored rows")
            elif prefix and prefix in stored_all_text:
                problems.append(f"check2({doc}): cleared question {cq} tokens still present in stored rows")
            if cq in shown_text or (prefix and prefix in shown_text):
                problems.append(f"check2({doc}): cleared question {cq} still present in shown text")

        # Count stored user rows per question tag and reject orphan assistant rows.
        stored_by_q: dict[str, list[list[str]]] = {}
        stored_q_order: list[str] = []
        for user_text, assistant_texts in turns:
            if not user_text and assistant_texts:
                problems.append(f"check2({doc}): orphan stored assistant row without a preceding user row")
                continue
            found_qs = [m.group(0) for m in QUESTION_RE.finditer(user_text)]
            if not found_qs:
                if user_text.strip():
                    problems.append(f"check2({doc}): unexpected stored user row without question id: {user_text[:60]!r}")
                continue
            if len(found_qs) > 1:
                problems.append(f"check2({doc}): stored user row contains multiple questions {found_qs}")
            q_tag = found_qs[0]
            stored_q_order.append(q_tag)
            stored_by_q.setdefault(q_tag, []).append(assistant_texts)

        expected_q_order = [w["question"] for w in kept_windows]
        expected_set = set(expected_q_order)
        for q_tag in stored_by_q:
            if q_tag not in expected_set and q_tag not in cleared_qs:
                problems.append(f"check2({doc}): unexpected question {q_tag} in stored rows")

        if stored_q_order != expected_q_order:
            # Also report exact per-question multiplicity issues below when helpful.
            for q_tag in expected_q_order:
                cnt = len(stored_by_q.get(q_tag, []))
                if cnt != 1:
                    problems.append(f"check2({doc}): question {q_tag} stored {cnt} times, expected 1")
            if all(len(stored_by_q.get(q_tag, [])) == 1 for q_tag in expected_q_order) and len(stored_q_order) == len(expected_q_order):
                problems.append(
                    f"check2({doc}): stored question order {stored_q_order} != expected {expected_q_order}"
                )

        # Extract all piece tokens in shown_text for cross-question ordering checks.
        shown_all_tokens = [tok for tok in _extract_piece_tokens(shown_text) if tok.startswith(f"t{doc}")]
        shown_by_q: dict[str, list[str]] = {q_tag: [] for q_tag in expected_q_order}
        seen_q_rank: dict[str, int] = {q_tag: i for i, q_tag in enumerate(expected_q_order)}
        last_rank = -1
        for tok in shown_all_tokens:
            m = PIECE_RE.match(tok)
            if m is None:
                continue
            tok_q = f"Q-{m.group(1)}{m.group(2)}"
            if tok_q not in seen_q_rank:
                if tok_q not in cleared_qs:
                    problems.append(f"check2({doc}): unexpected token {tok} in shown text")
                continue
            rank = seen_q_rank[tok_q]
            if rank < last_rank:
                problems.append(f"check2({doc}): shown token {tok} appears out of question order")
            last_rank = rank
            shown_by_q[tok_q].append(tok)

        for w in kept_windows:
            q_tag = w["question"]
            if w["sent"] is False:
                problems.append(f"check2({doc}): question {q_tag} never reached the model")
            q_reqs = [
                r
                for r in requests
                if r.get("doc") == doc
                and r.get("question") == q_tag
                and float(r.get("t_received", 0.0)) >= clear_t
            ]
            q_reqs.sort(key=lambda r: (int(r.get("round", 0)), float(r.get("t_received", 0.0))))
            expected_tokens: list[str] = []
            for r in q_reqs:
                pieces = r.get("planned_pieces") or []
                expected_tokens.extend(str(p) for p in pieces)

            broke_off = any(bool(r.get("broke_off")) for r in q_reqs)
            allow_prefix = bool(w["effective_stops"] or w["grey_stops"] or broke_off)

            # Check stored assistant rows for this question.
            entries = stored_by_q.get(q_tag, [])
            if len(entries) == 1:
                assistant_texts = entries[0]
                if not assistant_texts:
                    problems.append(f"check2({doc}): question {q_tag} has no stored answer row")
                else:
                    stored_tokens = _extract_piece_tokens("\n".join(assistant_texts))
                    foreign = [
                        tok for tok in stored_tokens
                        if (m := PIECE_RE.match(tok)) is not None and f"Q-{m.group(1)}{m.group(2)}" != q_tag
                    ]
                    if foreign:
                        problems.append(f"check2({doc}): stored answer for {q_tag} contains tokens from another turn: {foreign[:5]}")
                    elif allow_prefix:
                        if not _is_prefix(stored_tokens, expected_tokens):
                            problems.append(
                                f"check2({doc}): stored tokens for {q_tag} are not a prefix of model output "
                                f"(stored={stored_tokens[:8]}, expected={expected_tokens[:8]})"
                            )
                    else:
                        if stored_tokens != expected_tokens:
                            problems.append(
                                f"check2({doc}): stored tokens for {q_tag} mismatch model output "
                                f"(stored={len(stored_tokens)} vs expected={len(expected_tokens)})"
                            )

            # Check shown text tokens for this question.
            shown_tokens = shown_by_q.get(q_tag, [])
            if allow_prefix:
                if not _is_prefix(shown_tokens, expected_tokens):
                    problems.append(
                        f"check2({doc}): shown tokens for {q_tag} are not a prefix of model output "
                        f"(shown={shown_tokens[:8]}, expected={expected_tokens[:8]})"
                    )
            else:
                if shown_tokens != expected_tokens:
                    problems.append(
                        f"check2({doc}): shown tokens for {q_tag} mismatch model output "
                        f"(shown={len(shown_tokens)} vs expected={len(expected_tokens)})"
                    )


def _check_edits_and_post_stop(
    actions: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    final_state: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    """Check 3: each edit in its doc once; after Stop no new request and no incomplete edit."""
    all_docs = sorted(set(final_state.keys()) | {str(a.get("doc")) for a in actions if a.get("doc") in ("W", "C")})
    for doc in all_docs:
        d_actions = _doc_actions(actions, doc)
        windows = _question_windows(d_actions)
        window_by_q = {w["question"]: w for w in windows}
        doc_reqs = [r for r in requests if r.get("doc") == doc]

        # Post-Stop request check: after an effective Stop (or Clear), no new request goes out
        # for that turn after STOP_GRACE_SEC (0.5 s).
        for w in windows:
            cancel_times = w["effective_stops"] + w["clears"]
            if not cancel_times:
                continue
            first_cancel = min(cancel_times)
            cutoff = first_cancel + STOP_GRACE_SEC
            for req in doc_reqs:
                t_rec = float(req.get("t_received", 0.0))
                if t_rec > cutoff and req.get("question") == w["question"]:
                    problems.append(
                        f"check3({doc}): request for {w['question']} round {req.get('round')} "
                        f"sent at {t_rec:.3f}s after Stop/Clear at {first_cancel:.3f}s"
                    )

        state = final_state.get(doc)
        if state is None or state.get("closed"):
            continue

        doc_text = str(state.get("doc_text") or "")
        edit_counts = Counter(_extract_edit_tokens(doc_text, doc))
        seen_planned_edits: set[str] = set()

        for req in doc_reqs:
            q_tag = str(req.get("question") or "")
            w = window_by_q.get(q_tag)
            effective_cancels = (w["effective_stops"] + w["clears"]) if w else []
            grey_stops = w["grey_stops"] if w else []
            first_cancel = min(effective_cancels) if effective_cancels else None

            for tc in req.get("tool_calls") or []:
                edit_id = tc.get("edit_id")
                if not edit_id:
                    continue
                seen_planned_edits.add(edit_id)
                count = edit_counts.get(edit_id, 0)
                if count > 1:
                    problems.append(f"check3({doc}): edit {edit_id} appears {count} times in document")
                    continue

                complete = bool(tc.get("complete"))
                t_complete = tc.get("t_complete")

                if not complete:
                    if count > 0:
                        problems.append(f"check3({doc}): incomplete tool call edit {edit_id} landed in document")
                    continue

                if first_cancel is not None:
                    # Call must not land if it completed after Stop + grace window.
                    if t_complete is None or float(t_complete) > first_cancel + STOP_GRACE_SEC:
                        if count > 0:
                            problems.append(
                                f"check3({doc}): edit {edit_id} landed after Stop/Clear "
                                f"(t_complete={t_complete}, cancel={first_cancel:.3f}s)"
                            )
                elif grey_stops:
                    # Grey Stop: check only what holds with and without Stop (count in {0, 1}).
                    pass
                else:
                    if count != 1:
                        problems.append(f"check3({doc}): completed edit {edit_id} missing from document")

        for edit_id, count in edit_counts.items():
            if edit_id not in seen_planned_edits:
                problems.append(f"check3({doc}): unexpected edit {edit_id} ({count}x) in document")


def _request_text_blob(req: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in req.get("messages") or []:
        parts.append(_message_text(msg.get("content")))
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(fn, dict):
                parts.append(str(fn.get("arguments") or ""))
    return "\n".join(parts)


def _check_no_cross_doc_leaks(
    requests: list[dict[str, Any]],
    final_state: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    """Check 4: neither document, chat, nor request holds a word of the other document's,
    and a replacement opened after closing a document holds none of the closed document's words.
    """
    for doc in ("W", "C"):
        other = "C" if doc == "W" else "W"
        other_re = DOC_WORD_RE[other]
        state = final_state.get(doc)
        if state is not None:
            doc_hits = other_re.findall(str(state.get("doc_text") or ""))
            if doc_hits:
                problems.append(f"check4({doc}): document contains {other} word(s): {doc_hits[:5]}")
            shown_hits = other_re.findall(str(state.get("shown_text") or ""))
            if shown_hits:
                problems.append(f"check4({doc}): shown chat contains {other} word(s): {shown_hits[:5]}")
            for row in state.get("stored_rows") or []:
                row_hits = other_re.findall(_message_text(row.get("content")))
                if row_hits:
                    problems.append(f"check4({doc}): stored chat contains {other} word(s): {row_hits[:5]}")
                    break
            if state.get("closed"):
                own_re = DOC_WORD_RE[doc]
                closed_hits = own_re.findall(str(state.get("doc_text") or ""))
                closed_hits.extend(own_re.findall(str(state.get("shown_text") or "")))
                for row in state.get("stored_rows") or []:
                    closed_hits.extend(own_re.findall(_message_text(row.get("content"))))
                if closed_hits:
                    problems.append(
                        f"check4({doc}): replacement holds word(s) of the closed document: {closed_hits[:5]}"
                    )

    for idx, req in enumerate(requests):
        doc = str(req.get("doc") or "")
        if doc not in ("W", "C"):
            continue
        other = "C" if doc == "W" else "W"
        hits = DOC_WORD_RE[other].findall(_request_text_blob(req))
        if hits:
            problems.append(f"check4({doc}): request #{idx} contains {other} word(s): {hits[:5]}")


def _check_requests_well_formed(requests: list[dict[str, Any]], problems: list[str]) -> None:
    """Check 5: in every request, each tool call has its result and no question appears twice."""
    for idx, req in enumerate(requests):
        msgs = list(req.get("messages") or [])
        doc = req.get("doc", "?")

        pending_ids: list[str] = []
        seen_tool_results: set[str] = set()
        for msg in msgs:
            role = msg.get("role")
            if role == "assistant":
                if pending_ids:
                    problems.append(
                        f"check5({doc}): request #{idx} missing tool result(s) {pending_ids} before next assistant turn"
                    )
                    pending_ids = []
                    seen_tool_results.clear()
                tcs = msg.get("tool_calls") or []
                if tcs:
                    ids = [str(tc.get("id") or "") for tc in tcs if isinstance(tc, dict)]
                    pending_ids = ids
                    seen_tool_results = set()
            elif role == "tool":
                call_id = str(msg.get("tool_call_id") or "")
                if not call_id or call_id not in pending_ids:
                    problems.append(f"check5({doc}): request #{idx} has unmatched tool result id={call_id!r}")
                elif call_id in seen_tool_results:
                    problems.append(f"check5({doc}): request #{idx} has duplicate tool result id={call_id!r}")
                else:
                    seen_tool_results.add(call_id)
                    pending_ids = [cid for cid in pending_ids if cid != call_id]
            else:
                if pending_ids:
                    problems.append(
                        f"check5({doc}): request #{idx} missing tool result(s) {pending_ids} before {role!r} turn"
                    )
                    pending_ids = []
                    seen_tool_results.clear()
        if pending_ids:
            problems.append(f"check5({doc}): request #{idx} ends with unresolved tool call(s) {pending_ids}")

        q_counts: Counter[str] = Counter()
        for msg in msgs:
            if msg.get("role") != "user":
                continue
            text = _strip_snapshot(_message_text(msg.get("content")))
            for m in QUESTION_RE.finditer(text):
                q_counts[m.group(0)] += 1
        for q_tag, count in q_counts.items():
            if count > 1:
                problems.append(f"check5({doc}): request #{idx} contains question {q_tag} {count} times")


def _check_stopped_banner(
    actions: list[dict[str, Any]],
    final_state: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    """Check 6: ``[Stopped by user]`` is only present when the person pressed Stop."""
    for doc, state in final_state.items():
        if state.get("closed"):
            continue
        d_actions = _doc_actions(actions, doc)
        clear_idx = _last_clear_index(d_actions)
        stops_after_clear = [a for a in d_actions[clear_idx + 1 :] if a.get("kind") == "stop"]
        if stops_after_clear:
            # Either Stop was active or Stop was grey (intersection of with/without Stop).
            continue
        shown = str(state.get("shown_text") or "")
        stored_has_stop = any(
            STOP_BANNER in _message_text(row.get("content")) for row in (state.get("stored_rows") or [])
        )
        if STOP_BANNER in shown or stored_has_stop:
            problems.append(f"check6({doc}): {STOP_BANNER} present even though Stop was not pressed")


def check_session(record: dict[str, Any]) -> list[str]:
    """Run all six sidebar-click checks on one plain session *record*.

    Returns a list of human-readable problem descriptions (empty means pass).
    """
    problems: list[str] = []
    actions = list(record.get("actions") or [])
    requests = list(record.get("requests") or [])
    final_state: dict[str, dict[str, Any]] = dict(record.get("final_state") or {})

    _check_rest(final_state, problems)
    _check_stored_and_shown(actions, requests, final_state, problems)
    _check_edits_and_post_stop(actions, requests, final_state, problems)
    _check_no_cross_doc_leaks(requests, final_state, problems)
    _check_requests_well_formed(requests, problems)
    _check_stopped_banner(actions, final_state, problems)
    return problems


def summarize_messages_for_record(messages: list[Any]) -> list[dict[str, Any]]:
    """Convert raw OpenAI chat payload messages to a compact JSON-safe list."""
    out: list[dict[str, Any]] = []
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        entry: dict[str, Any] = {
            "role": str(raw.get("role") or ""),
            "content": _message_text(raw.get("content")),
        }
        if raw.get("tool_call_id") is not None:
            entry["tool_call_id"] = str(raw["tool_call_id"])
        raw_tcs = raw.get("tool_calls")
        if isinstance(raw_tcs, list) and raw_tcs:
            tcs: list[dict[str, Any]] = []
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                args = fn.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                tcs.append(
                    {
                        "id": str(tc.get("id") or ""),
                        "function": {
                            "name": str(fn.get("name") or ""),
                            "arguments": args,
                        },
                    }
                )
            entry["tool_calls"] = tcs
        out.append(entry)
    return out
