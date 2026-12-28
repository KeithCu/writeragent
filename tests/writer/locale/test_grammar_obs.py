# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for grammar observability helpers and C10 batch_stats counters."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.locale import grammar_obs as go
from plugin.writer.locale import harper as harper_module
from plugin.writer.locale.grammar_obs import slice_preview_debug
from plugin.writer.locale.grammar_work_queue import (
    GrammarWorkItem,
    GrammarWorkQueue,
)


@pytest.fixture(autouse=True)
def _reset_status_indicator():
    go.set_grammar_status(None)
    with patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True):
        yield
    go.set_grammar_status(None)


def _item(*, doc_id: str = "d1", key: str = "k1", seq: int = 1, text: str = "Hello.") -> GrammarWorkItem:
    return GrammarWorkItem(
        ctx=MagicMock(),
        text=text,
        grammar_bcp47="en-US",
        partial_sentence=False,
        doc_id=doc_id,
        inflight_key=key,
        enqueue_seq=seq,
    )


def test_slice_preview_debug_collapses_whitespace_and_truncates() -> None:
    assert slice_preview_debug("") == ""
    assert slice_preview_debug("  one   two  ") == "one two"
    long_text = "word " * 40
    preview = slice_preview_debug(long_text, max_len=20)
    assert len(preview) == 21
    assert preview.endswith("\u2026")


def test_filter_stale_and_group_drops_stale_items() -> None:
    items = [_item(key="a", seq=1), _item(key="b", seq=2)]
    q = GrammarWorkQueue()
    q._latest_seq["a"] = 2
    groups = q.filter_stale_and_group(items)
    assert groups == {("d1", "en-US", items[1].provider, items[1].checker_identity): [items[1]]}


def test_sidebar_grammar_status_emits_event_bus_payload() -> None:
    mock_bus = MagicMock()
    sink = go.SidebarGrammarStatus()
    with patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus):
        sink.start("Hello world.", result="queued")
    mock_bus.emit.assert_called_once_with(
        "grammar:status",
        phase="start",
        preview="Hello worl\u2026",
        length=12,
        result="queued",
        elapsed_ms=None,
    )


def test_sidebar_grammar_status_swallows_event_bus_failure() -> None:
    mock_bus = MagicMock()
    sink = go.SidebarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch.object(go.log, "debug") as mock_debug,
    ):
        mock_bus.emit.side_effect = RuntimeError("bus unavailable")
        sink.failed("Hi.")
    mock_debug.assert_called_once()


def test_sidebar_grammar_status_harper_worker_emits_request_payload() -> None:
    mock_bus = MagicMock()
    sink = go.SidebarGrammarStatus()
    with patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus):
        sink.request("They is here.", result="Downloading harper-ls v2.7.0…", preview_source="They is here.")
    mock_bus.emit.assert_called_once_with(
        "grammar:status",
        phase="request",
        preview="They is he\u2026",
        length=13,
        result="Downloading harper-ls v2.7.0…",
        elapsed_ms=None,
    )


def test_status_bar_grammar_status_done_routes_to_status_bar() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    mock_frame = MagicMock()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
    ):
        sink.done("Hello world.", result="clean")
    # Product label prefix differs by build ("LibreHarper:" vs "Grammar:").
    mock_indicator.setText.assert_called_once()
    assert mock_indicator.setText.call_args.args[0].startswith("LibreHarper:")
    mock_indicator.end.assert_called_once()


def test_status_bar_grammar_status_always_posts_to_main_thread() -> None:
    """Linguistic workers can look like VCL; never paint XStatusIndicator inline."""
    sink = go.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None) as mock_post,
    ):
        sink.start("Hello world.", result="Starting Harper…")
    assert mock_post.called
    mock_indicator.start.assert_called_once()


def test_status_bar_grammar_status_skips_routine_libreharper_paints() -> None:
    sink = go.StatusBarGrammarStatus()
    for result in ("steady-state", "another-routine", "enqueue-marker"):
        with (
            patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
            patch.object(sink, "_paint") as mock_paint,
            patch("plugin.framework.queue_executor.main.post") as mock_post,
        ):
            sink.start("Hello world.", result=result, routine=True)
        mock_paint.assert_not_called()
        mock_post.assert_not_called()

    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch.object(sink, "_paint") as mock_paint,
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.done("Hello world.", result="terminal routine summary", routine=True)
    mock_paint.assert_not_called()
    mock_post.assert_not_called()


def test_status_bar_grammar_status_posts_routine_done_when_indicator_active() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    mock_frame = MagicMock()
    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None) as mock_post,
    ):
        sink.done("Hello world.", result="routine terminal", routine=True)
    assert mock_post.called
    mock_indicator.end.assert_called_once()
    assert sink._indicator is None


def test_status_bar_routine_flag_ignores_result_text() -> None:
    sink = go.StatusBarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.done("Hello world.", result="0 issues")
    assert mock_post.call_count >= 1

    with patch("plugin.framework.queue_executor.main.post") as mock_post:
        sink.done("Hello world.", result="0 issues", routine=True)
    mock_post.assert_not_called()

    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    with patch(
        "plugin.framework.queue_executor.main.post",
        side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
    ):
        sink.done("Hello world.", result="0 issues", routine=True)
    mock_indicator.end.assert_called_once()
    mock_indicator.setText.assert_not_called()
    assert sink._indicator is None

    with patch("plugin.framework.queue_executor.main.post") as mock_post:
        sink.request("Hi.", result="", routine=True)
    mock_post.assert_not_called()

    with patch("plugin.framework.queue_executor.main.post") as mock_post:
        sink.request("Hi.", result="")
    assert mock_post.call_count >= 1

    with patch(
        "plugin.framework.queue_executor.main.post",
        side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
    ) as mock_post:
        sink.failed("Hi.", result="")
    mock_post.assert_called()


def test_status_bar_grammar_status_paints_progress_and_failure() -> None:
    cases = (
        ("request", "Downloading harper-ls v2.7.0…"),
        ("request", "Starting harper-ls…"),
        ("failed", "timed out"),
    )
    for phase, result in cases:
        sink = go.StatusBarGrammarStatus()
        mock_indicator = MagicMock()
        mock_frame = MagicMock()
        mock_frame.createStatusIndicator.return_value = mock_indicator
        with (
            patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
            patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
            patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
            patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None) as mock_post,
        ):
            if phase == "request":
                sink.request("Hello world.", result=result)
            else:
                sink.failed("Hello world.", result=result)
        assert mock_post.called
        assert mock_frame.createStatusIndicator.called


def test_status_bar_grammar_status_skips_post_on_no_vcl_helper() -> None:
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch.object(go, "desktop_create_is_unsafe", return_value=True),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.request("Hello world.", result="Starting Harper…")
    mock_post.assert_not_called()


def test_resolve_status_bar_frame_skips_desktop_create_when_helper_or_missing() -> None:
    mock_ctx = MagicMock()
    mock_ctx.getValueByName.return_value = None
    with (
        patch.object(go, "_frame_from_bound_grammar_docs", return_value=None),
        patch.object(go, "desktop_create_is_unsafe", return_value=True),
        patch("plugin.framework.uno_context.get_desktop") as mock_desktop,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        assert go.resolve_status_bar_frame(mock_ctx) is None
        mock_ctx.getValueByName.assert_not_called()
        mock_desktop.assert_not_called()
        mock_doc.assert_not_called()

    mock_ctx.reset_mock()
    with (
        patch.object(go, "_frame_from_bound_grammar_docs", return_value=None),
        patch.object(go, "desktop_create_is_unsafe", return_value=False),
        patch("plugin.framework.uno_context.get_desktop") as mock_desktop,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        assert go.resolve_status_bar_frame(mock_ctx) is None
        mock_ctx.getValueByName.assert_called_once_with("/singletons/com.sun.star.frame.theDesktop")
        mock_desktop.assert_not_called()
        mock_doc.assert_not_called()


def test_frame_from_bound_grammar_docs_reads_registry_model() -> None:
    mock_frame = MagicMock()
    mock_model = MagicMock()
    mock_model.getCurrentController().getFrame.return_value = mock_frame
    mock_persistence = MagicMock()
    mock_persistence.model = mock_model
    mock_registry = MagicMock()
    mock_registry.doc_persistence_instances = {"d1": mock_persistence}
    mock_registry.lock = MagicMock()
    mock_registry.lock.__enter__.return_value = None
    mock_registry.lock.__exit__.return_value = False
    with patch("plugin.writer.locale.grammar_persistence.grammar_registry", mock_registry):
        assert go._frame_from_bound_grammar_docs() is mock_frame


def test_resolve_status_bar_frame_uses_bound_document_without_desktop() -> None:
    mock_frame = MagicMock(name="bound_frame")
    mock_ctx = MagicMock()
    mock_ctx.getValueByName.return_value = None
    with (
        patch.object(go, "_frame_from_bound_grammar_docs", return_value=mock_frame),
        patch.object(go, "desktop_create_is_unsafe", return_value=False),
        patch("plugin.framework.uno_context.get_desktop") as mock_desktop,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        assert go.resolve_status_bar_frame(mock_ctx) is mock_frame
        mock_ctx.getValueByName.assert_called_once_with("/singletons/com.sun.star.frame.theDesktop")
        mock_desktop.assert_not_called()
        mock_doc.assert_not_called()


def test_resolve_status_bar_frame_uses_current_document_when_two_are_open() -> None:
    first_frame = MagicMock(name="first_checked_frame")
    current_frame = MagicMock(name="current_frame")
    mock_desktop = MagicMock()
    mock_desktop.getCurrentFrame.return_value = current_frame
    mock_ctx = MagicMock()
    mock_ctx.getValueByName.return_value = mock_desktop
    with (
        patch.object(go, "_frame_from_bound_grammar_docs", return_value=first_frame),
        patch.object(go, "desktop_create_is_unsafe", return_value=False),
        patch("plugin.framework.uno_context.get_desktop") as mock_create,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        assert go.resolve_status_bar_frame(mock_ctx) is current_frame
        mock_create.assert_not_called()
        mock_doc.assert_not_called()


def test_resolve_status_bar_frame_uses_existing_desktop_singleton() -> None:
    mock_frame = MagicMock(name="singleton_frame")
    mock_desktop = MagicMock()
    mock_desktop.getCurrentFrame.return_value = mock_frame
    mock_ctx = MagicMock()
    mock_ctx.getValueByName.return_value = mock_desktop
    with (
        patch.object(go, "_frame_from_bound_grammar_docs", return_value=None),
        patch.object(go, "desktop_create_is_unsafe", return_value=False),
        patch("plugin.framework.uno_context.get_desktop") as mock_create,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        assert go.resolve_status_bar_frame(mock_ctx) is mock_frame
        mock_ctx.getValueByName.assert_called_once_with("/singletons/com.sun.star.frame.theDesktop")
        mock_create.assert_not_called()
        mock_doc.assert_not_called()


def test_status_bar_paint_skips_paint_when_frame_missing() -> None:
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=None),
        patch("plugin.framework.uno_context.get_desktop") as mock_desktop,
        patch("plugin.framework.uno_context.get_active_document") as mock_doc,
    ):
        sink._paint("request", "Downloading harper-ls v2.7.0…", False)
        mock_desktop.assert_not_called()
        mock_doc.assert_not_called()
        assert sink._indicator is None


def test_status_bar_paint_ends_indicator_on_routine_done() -> None:
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        sink._paint("start", "Downloading harper-ls v2.7.0…", False)
        assert sink._indicator is mock_indicator
        mock_indicator.setText.reset_mock()

        sink._paint("done", "2 issues", True)
        mock_indicator.end.assert_called_once()
        mock_indicator.setText.assert_not_called()
        assert sink._indicator is None


def test_status_bar_paint_routine_done_without_indicator_does_nothing() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_frame = MagicMock()
    with patch.object(go, "resolve_status_bar_frame", return_value=mock_frame) as mock_resolve:
        sink._paint("done", "0 issues", True)
        mock_resolve.assert_not_called()
        mock_frame.createStatusIndicator.assert_not_called()


@pytest.mark.parametrize(
    "result_text",
    ["timed out", ""],
    ids=["with_reason", "empty_reason"],
)
def test_status_bar_paint_shows_failure_without_indicator(result_text: str) -> None:
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        sink._paint("failed", result_text, False)
        mock_indicator.start.assert_called_once()
        assert sink._indicator is mock_indicator
        mock_indicator.end.assert_not_called()


def test_status_bar_paint_failure_updates_active_indicator_without_ending() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    go.set_grammar_status(sink)
    mock_frame = MagicMock()

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        sink._paint("failed", "timed out", False)
        mock_indicator.setText.assert_called_once()
        mock_indicator.setValue.assert_called_once_with(100)
        mock_indicator.end.assert_not_called()


def test_status_bar_paint_lifecycle() -> None:
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        # 1. Start phase (progress, not the per-keystroke "queued" string)
        sink._paint("start", "Downloading harper-ls v2.7.0…", False)
        mock_frame.createStatusIndicator.assert_called_once()
        mock_indicator.start.assert_called_once()

        # 2. Request phase updates text/value
        sink._paint("request", "Starting harper-ls…", False)
        mock_indicator.setText.assert_called()
        mock_indicator.setValue.assert_called_with(50)

        # 3. Done phase ends indicator
        sink._paint("done", "done", False)
        mock_indicator.setText.assert_called()
        mock_indicator.end.assert_called_once()
        assert sink._indicator is None


def test_status_bar_paint_drops_dead_indicator() -> None:
    """A disposed indicator must not stick across later progress paints."""
    sink = go.StatusBarGrammarStatus()
    dead = MagicMock()
    dead.setText.side_effect = RuntimeError("disposed")
    fresh = MagicMock()
    frame = MagicMock()
    frame.createStatusIndicator.return_value = fresh
    sink._indicator = dead
    go.set_grammar_status(sink)
    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=frame),
    ):
        sink._paint("request", "Starting harper-ls…", False)
        assert sink._indicator is None
        sink._paint("start", "Downloading harper-ls v2.7.0…", False)
        frame.createStatusIndicator.assert_called_once()
        assert sink._indicator is fresh


def test_routine_libreharper_status_does_not_call_slice_preview_debug() -> None:
    sink = go.StatusBarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.writer.locale.grammar_obs.slice_preview_debug") as mock_preview,
    ):
        sink.request("Some text.", result="harper check", routine=True)
    mock_preview.assert_not_called()


def test_status_bar_grammar_status_posts_paint_and_repaint() -> None:
    sink = go.StatusBarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
        patch("plugin.framework.queue_executor.main.call") as mock_execute,
    ):
        sink.request("Some text.", result="Downloading harper-ls v2.7.0…")

    # Second post is the VCL idle _pump so setText paints while worker is blocked in harper-ls.
    assert mock_post.call_count == 2
    assert mock_post.call_args_list[0].args[0] == sink._paint_opening
    mock_execute.assert_not_called()


def test_status_bar_grammar_status_skips_post_when_routine_or_unsafe() -> None:
    sink = go.StatusBarGrammarStatus()
    # Routine status with no indicator active
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.request("Some text.", result="harper check", routine=True)
    assert mock_post.call_count == 0

    # Unsafe desktop create
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch.object(go, "desktop_create_is_unsafe", return_value=True),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.request("Some text.", result="Downloading harper-ls v2.7.0…")
    assert mock_post.call_count == 0


def test_writer_agent_grammar_status_is_composite_when_not_libreharper() -> None:
    with patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=False):
        sink = go.get_grammar_status()
    assert isinstance(sink, go.WriterAgentGrammarStatus)


def test_writer_agent_failed_paints_status_bar_with_subscriber() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    sink = go.WriterAgentGrammarStatus()
    mock_indicator = MagicMock()
    sink._status_bar._indicator = mock_indicator
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=MagicMock()),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
    ):
        sink.failed("Harper", result="boom")
    mock_bus.emit.assert_called_once()
    mock_indicator.setText.assert_called()


def test_writer_agent_request_skips_status_bar_when_subscriber_present() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    sink = go.WriterAgentGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.request("Hello.", result="checking", routine=False)
    mock_post.assert_not_called()


def test_writer_agent_request_paints_status_bar_without_subscriber() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = False
    sink = go.WriterAgentGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=MagicMock()),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
    ):
        sink.request("Hello.", result="checking", routine=False)
    mock_bus.emit.assert_called_once()


def test_writer_agent_routine_request_does_not_paint_status_bar() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = False
    sink = go.WriterAgentGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.framework.queue_executor.main.post") as mock_post,
    ):
        sink.request("Hello.", result="checking", routine=True)
    mock_post.assert_not_called()


@contextmanager
def _writer_agent_status_bar() -> Iterator[tuple[go.WriterAgentGrammarStatus, MagicMock, MagicMock]]:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator
    sink = go.WriterAgentGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
    ):
        yield sink, mock_bus, mock_indicator


def test_writer_agent_failed_then_done_clears_status_bar_and_ends_indicator() -> None:
    with _writer_agent_status_bar() as (sink, _mock_bus, mock_indicator):
        sink.begin_status_cycle()
        sink.failed("Grammar check", result="HTTP 400")
        sink.end_status_cycle()
        mock_indicator.start.assert_called_once()
        mock_indicator.end.assert_not_called()

        sink.begin_status_cycle()
        sink.record_done_status("He don't like.", result="1 issue", routine=False)
        sink.end_status_cycle()

    mock_indicator.setText.assert_called_with("Grammar: Grammar check complete")
    mock_indicator.setValue.assert_called_with(100)
    mock_indicator.end.assert_called_once()


def test_end_status_cycle_after_failure_does_not_emit_skipped_done() -> None:
    with _writer_agent_status_bar() as (sink, mock_bus, mock_indicator):
        sink.begin_status_cycle()
        sink.failed("Grammar check", result="HTTP 400")
        sink.end_status_cycle()

    assert mock_bus.emit.call_count == 1
    assert mock_bus.emit.call_args.kwargs["phase"] == "failed"
    mock_indicator.end.assert_not_called()


def test_writer_agent_record_done_then_failed_keeps_failure_on_status_bar_and_bus() -> None:
    with _writer_agent_status_bar() as (sink, mock_bus, mock_indicator):
        sink.begin_status_cycle()
        sink.record_done_status("Chunk 1.", result="0 issues", routine=False)
        sink.failed("Grammar check", result="HTTP 502")
        sink.end_status_cycle()

    assert mock_bus.emit.call_count == 1
    assert mock_bus.emit.call_args.kwargs["phase"] == "failed"
    mock_indicator.end.assert_not_called()


def test_status_bar_grammar_status_swallows_post_errors() -> None:
    sink = go.StatusBarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.framework.queue_executor.main.post", side_effect=RuntimeError("no AsyncCallback")),
    ):
        sink.request("Some text.", result="Downloading harper-ls v2.7.0…")  # must not raise


class _FakeIndicatorFactory:
    """Status-indicator stack matching LibreOffice's StatusIndicatorFactory::start/end/impl_reschedule.

    See ``framework/source/helper/statusindicatorfactory.cxx``: each ``start``, ``setText``,
    and ``end`` calls ``impl_reschedule`` (one nested level via ``m_nInReschedule``), and
    ``end`` reveals the next child still on ``m_aStack`` instead of hiding the bar.
    """

    def __init__(self) -> None:
        self.stack: list[_FakeIndicator] = []
        self.nested: list[Callable[[], None]] = []
        self.indicators: list[_FakeIndicator] = []
        self._in_reschedule = False

    def create(self) -> _FakeIndicator:
        ind = _FakeIndicator(self)
        self.indicators.append(ind)
        return ind

    def shown(self) -> str | None:
        return self.stack[-1].text if self.stack else None

    def reschedule(self) -> None:
        if self._in_reschedule or not self.nested:
            return
        self._in_reschedule = True
        try:
            while self.nested:
                self.nested.pop(0)()
        finally:
            self._in_reschedule = False


class _FakeIndicator:
    def __init__(self, factory: _FakeIndicatorFactory) -> None:
        self._factory = factory
        self.text = ""
        self.last_text = ""

    def start(self, msg: str, _max_val: int) -> None:
        self.text = msg
        self.last_text = msg
        self._factory.stack.append(self)
        self._factory.reschedule()

    def setText(self, msg: str) -> None:
        self.text = msg
        self.last_text = msg
        self._factory.reschedule()

    def setValue(self, _val: int) -> None:
        pass

    def end(self) -> None:
        if self in self._factory.stack:
            self._factory.stack.remove(self)
        self._factory.reschedule()


def test_status_bar_paint_nested_request_during_start_keeps_one_indicator() -> None:
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    factory.nested.append(lambda: sink._paint("request", "Harper ready", False))

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        sink._paint("request", "Starting Harper…", False)
        sink._paint("done", "1 issue", True)

    assert mock_frame.createStatusIndicator.call_count == 1
    assert factory.shown() is None
    assert not sink.is_active()


def test_status_bar_ready_ends_indicator_without_further_lint() -> None:
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create

    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
    ):
        sink.request("Harper", result="Starting Harper…")
        sink.ready("Harper", result="Harper ready")

    assert factory.indicators[0].last_text == "LibreHarper: Harper ready"
    assert factory.shown() is None
    assert not sink.is_active()


def test_status_bar_ready_without_indicator_creates_none() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_frame = MagicMock()
    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
    ):
        sink._paint("ready", "Harper ready", False)

    mock_frame.createStatusIndicator.assert_not_called()


def test_status_bar_paint_done_ends_indicator_when_frame_unresolvable() -> None:
    sink = go.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=None),
    ):
        sink._paint("done", "", False)

    mock_indicator.end.assert_called_once()
    assert sink._indicator is None


def test_writer_agent_ready_with_sidebar_ends_active_status_bar() -> None:
    with _writer_agent_status_bar() as (sink, mock_bus, mock_indicator):
        mock_bus.has_subscribers.return_value = False
        sink.request("Harper", result="Starting Harper…")
        mock_bus.has_subscribers.return_value = True
        sink.ready("Harper", result="Harper ready")

    mock_indicator.end.assert_called_once()
    assert mock_indicator.setText.call_args.args[0] == "Grammar: Harper ready"
    assert mock_bus.emit.call_args.kwargs["phase"] == "ready"


def test_status_bar_routine_done_ends_queued_opening_paint() -> None:
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    queued: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: queued.append((fn, args)),
        ),
    ):
        sink.request("Harper", result="Starting Harper…")
        sink.done("Hello.", result="1 issue", routine=True)
        for fn, args in queued:
            fn(*args)

    assert factory.shown() is None
    assert len(factory.indicators) == 1
    assert not sink.is_active()


def test_status_bar_failed_post_does_not_leave_bar_active() -> None:
    sink = go.StatusBarGrammarStatus()
    with (
        patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=True),
        patch("plugin.framework.queue_executor.main.post", side_effect=TimeoutError("queue full")),
    ):
        sink.request("Harper", result="Starting Harper…")

    assert not sink.is_active()


def test_writer_agent_done_ends_failure_whose_paint_is_queued() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    sink = go.WriterAgentGrammarStatus()
    queued: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: queued.append((fn, args)),
        ),
    ):
        sink.failed("Grammar check", result="HTTP 502")
        sink.done("Hello.", result="0 issues", routine=False)
        for fn, args in queued:
            fn(*args)

    assert factory.shown() is None
    assert len(factory.indicators) == 1
    assert not sink._status_bar.is_active()


@pytest.mark.parametrize(
    "changed_key",
    ["doc.grammar_proofreader_enabled", "doc.grammar_proofreader_model"],
)
def test_writer_agent_engine_setting_change_ends_failed_bar(changed_key: str) -> None:
    from plugin.framework.event_bus import get_event_bus

    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    bus = get_event_bus()
    sink = go.WriterAgentGrammarStatus()

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink.failed("Grammar check", result="HTTP 502")
        assert factory.shown() is not None

        bus.emit("config:changed", key="", keys=frozenset({"unrelated.key"}))
        assert factory.shown() is not None

        bus.emit("config:changed", key="", keys=frozenset({changed_key}))
        assert factory.shown() is None
        assert not sink._status_bar.is_active()


def test_writer_agent_late_failure_after_grammar_off_not_shown() -> None:
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    sink = go.WriterAgentGrammarStatus()

    with (
        patch("plugin.writer.locale.grammar_obs.get_event_bus", return_value=mock_bus),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=False),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink.failed("Grammar check", result="HTTP 502")
        sink.start_failed("reason")

    assert factory.shown() is None
    assert factory.indicators == []
    assert not sink._status_bar.is_active()


@pytest.mark.parametrize("changed_key", ["endpoint", "text_model", "api_keys_by_endpoint"])
def test_writer_agent_chat_model_or_endpoint_change_ends_failed_llm_bar(changed_key: str) -> None:
    from plugin.framework import config
    from plugin.framework.event_bus import get_event_bus
    from plugin.writer.locale import grammar_settings

    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    bus = get_event_bus()
    sink = go.WriterAgentGrammarStatus()

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch.object(grammar_settings, "provider", return_value="llm"),
        patch.object(config, "get_config", return_value=""),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink.failed("Grammar check", result="HTTP 502")
        assert factory.shown() is not None

        bus.emit("config:changed", key="", keys=frozenset({changed_key}))
        assert factory.shown() is None
        assert not sink._status_bar.is_active()


def test_writer_agent_chat_model_or_endpoint_change_keeps_failed_harper_bar() -> None:
    from plugin.framework.event_bus import get_event_bus
    from plugin.writer.locale import grammar_settings

    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    bus = get_event_bus()
    sink = go.WriterAgentGrammarStatus()

    with (
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch.object(grammar_settings, "provider", return_value="harper"),
        patch("plugin.writer.locale.grammar_obs.pump_main_thread_work_queue"),
        patch("plugin.writer.locale.grammar_obs.process_events_to_idle"),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink.failed("Grammar check", result="Harper crashed")
        assert factory.shown() is not None

        bus.emit("config:changed", key="", keys=frozenset({"endpoint", "text_model", "api_keys_by_endpoint"}))
        assert factory.shown() is not None
        assert sink._status_bar.is_active()


def test_get_grammar_status_creates_one_sink_for_concurrent_callers() -> None:
    import threading
    import time

    go.set_grammar_status(None)
    constructions = 0
    orig_cls = go.WriterAgentGrammarStatus
    barrier = threading.Barrier(2)
    results: list[go.GrammarStatus] = []

    class _SlowSink(orig_cls):
        def __init__(self) -> None:
            nonlocal constructions
            constructions += 1
            time.sleep(0.05)
            super().__init__()

    def _caller() -> None:
        barrier.wait(timeout=5.0)
        results.append(go.get_grammar_status())

    try:
        with (
            patch("plugin.writer.locale.grammar_obs.is_libreharper", return_value=False),
            patch.object(go, "WriterAgentGrammarStatus", _SlowSink),
        ):
            t1 = threading.Thread(target=_caller)
            t2 = threading.Thread(target=_caller)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        assert constructions == 1
        assert len(results) == 2
        assert results[0] is results[1]
    finally:
        go.set_grammar_status(None)


def test_writer_agent_grammar_status_config_change_emits_cleared() -> None:
    from plugin.framework.event_bus import get_event_bus

    bus = get_event_bus()
    events: list[dict[str, Any]] = []

    def _on_status(**data: Any) -> None:
        events.append(data)

    bus.subscribe("grammar:status", _on_status)
    try:
        # The event bus holds the sink weakly, so this reference keeps it subscribed.
        sink = go.WriterAgentGrammarStatus()  # noqa: F841
        bus.emit("config:changed", keys=["unrelated_key"])
        assert events == []
        bus.emit("config:changed", keys=["doc.grammar_proofreader_enabled"])
        assert events
        assert all(e.get("phase") == "cleared" for e in events)
    finally:
        bus.unsubscribe("grammar:status", _on_status)


def test_status_bar_paint_translates_status_texts() -> None:
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator
    sink = go.StatusBarGrammarStatus()
    msgids: list[str] = []

    def fake_translate(text: str) -> str:
        msgids.append(text)
        return f"TR:{text}"

    with (
        patch.object(go, "_", side_effect=fake_translate),
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
    ):
        sink._paint("request", "", False)
        mock_indicator.start.assert_called_with("LibreHarper: TR:Checking…", 100)

        sink._paint("failed", "HTTP 500", False)
        mock_indicator.setText.assert_called_with("LibreHarper: TR:Failed (HTTP 500)")

        sink._paint("failed", "", False)
        mock_indicator.setText.assert_called_with("LibreHarper: TR:Grammar check failed")

        sink._paint("done", "", False)
        mock_indicator.setText.assert_called_with("LibreHarper: TR:Grammar check complete")

    assert msgids == [
        "Checking…",
        "Failed ({result})",
        "Grammar check failed",
        "Grammar check complete",
    ]


def test_status_bar_harper_start_failure_shows_reason_then_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("start_failed", reason, False)
        started = mock_indicator.start.call_args.args[0]
        assert "Starting" not in started
        assert reason in started
        handle = sink._dismiss_handle
        assert handle is not None
        handle.join(timeout=2.0)
        mock_indicator.end.assert_called()
        assert sink._indicator is None


def test_status_bar_overlapping_start_failures_end_indicator(monkeypatch: pytest.MonkeyPatch) -> None:
    """A nested second start-failure paint must still end the line after the pause."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."
    factory.nested.append(lambda: sink._paint("start_failed", reason, False))

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("start_failed", reason, False)
        handle = sink._dismiss_handle
        assert handle is not None
        handle.join(timeout=2.0)

    assert factory.shown() is None
    assert sink._indicator is None


def test_status_bar_start_failure_moves_to_current_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start failure ends a progress line on the window behind and paints the current one."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    sink = go.StatusBarGrammarStatus()
    go.set_grammar_status(sink)
    factory_a = _FakeIndicatorFactory()
    factory_b = _FakeIndicatorFactory()
    frame_a = MagicMock()
    frame_b = MagicMock()
    frame_a.createStatusIndicator.side_effect = factory_a.create
    frame_b.createStatusIndicator.side_effect = factory_b.create
    current = {"frame": frame_a}
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", side_effect=lambda _ctx: current["frame"]),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("request", "Downloading", False)
        current["frame"] = frame_b
        sink._paint("start_failed", reason, False)
        handle = sink._dismiss_handle
        assert handle is not None
        handle.join(timeout=2.0)

    assert factory_a.shown() is None
    assert factory_a.indicators
    assert factory_b.indicators
    assert reason in factory_b.indicators[0].last_text
    assert factory_b.shown() is None


def test_ready_inside_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ready nested in the old line's end() must not leave a later failure line open."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("request", "Downloading", False)
        factory.nested.append(lambda: sink._paint("ready", "Harper ready", False))
        sink._paint("start_failed", reason, False)
        handle = sink._dismiss_handle
        if handle is not None:
            handle.join(timeout=2.0)

    assert factory.shown() is None
    assert len(factory.indicators) == 1


def test_old_dismiss_keeps_newer_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 10 s dismiss of an old start-failure line must not end a newer progress line."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch.object(go, "run_in_background") as mock_bg,
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("start_failed", reason, False)
        sink._paint("request", "Starting", False)
        mock_bg.call_args.args[0]()

    assert factory.shown() == "LibreHarper: Starting"


def test_painted_failure_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A painted start-failure line records that this failed try was already shown."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    monkeypatch.setattr(harper_module.runtime, "state", harper_module.HarperRuntimeState.FAILED)
    monkeypatch.setattr(harper_module.runtime, "start_failure_shown", False)
    sink = go.StatusBarGrammarStatus()
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink._paint("start_failed", reason, False)
        handle = sink._dismiss_handle
        assert handle is not None
        handle.join(timeout=2.0)

    assert harper_module.runtime.start_failure_shown


def test_writeragent_bar_with_sidebar(monkeypatch: pytest.MonkeyPatch) -> None:
    """WriterAgent still paints a start failure on the status bar when the sidebar is listening."""
    monkeypatch.setattr(go, "_HARPER_START_FAILURE_VISIBLE_SEC", 0.0)
    factory = _FakeIndicatorFactory()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.side_effect = factory.create
    mock_bus = MagicMock()
    mock_bus.has_subscribers.return_value = True
    reason = "couldn't download the grammar checker (no connection). It tries again while you write."

    with (
        patch.object(go, "get_event_bus", return_value=mock_bus),
        patch.object(go, "get_ctx", return_value=MagicMock()),
        patch.object(go, "resolve_status_bar_frame", return_value=mock_frame),
        patch.object(go, "desktop_create_is_unsafe", return_value=False),
        patch.object(go, "pump_main_thread_work_queue"),
        patch.object(go, "process_events_to_idle"),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        sink = go.WriterAgentGrammarStatus()
        sink.start_failed(reason)
        handle = sink._status_bar._dismiss_handle
        if handle is not None:
            handle.join(timeout=2.0)

    assert [ind.last_text for ind in factory.indicators] == [f"Grammar: {reason}"]
