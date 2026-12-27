from __future__ import annotations

import queue
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


from plugin.chatbot.panel_voice import PanelVoiceController, stop_tts
from plugin.chatbot.record_gesture import RecordGesture
from plugin.chatbot.send_state import SendButtonState, SendMode
from plugin.chatbot.sidebar_state import SidebarCompositeState
from plugin.framework.async_stream import DrainOutcome, defer_until_drain_done
from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.stream_batch import StreamQueueKind
from tests.framework.stream_test_helpers import _RecordingRearm, _clear_event_drain, _start_event_drain


class DummyPanel:
    def __init__(self) -> None:
        self.audio_wav_path: str | None = None
        self._stt_kill: Any = None
        self._stt_pending_close: Any = None
        self.audio_recorder: Any = None
        send_state = SendButtonState(
            mode=SendMode.IDLE,
            has_text=False,
            has_audio=False,
            audio_supported=True,
        )
        self.sidebar_state = SidebarCompositeState(
            send=send_state,
            tool_loop=None,
        )
        self._record_gesture = RecordGesture()
        self._sticky_restart_pending = False
        self._empty_take_count = 0
        self._panel_teardown = False
        self._wait_for_take = False
        self.stop_requested = False
        self.ctx: Any = MagicMock()
        self.queue_executor = MagicMock()
        self.dispatch = MagicMock()
        self._set_status = MagicMock()
        self._start_local_error_turn = MagicMock()
        self._interpret_effect = MagicMock()
        self._close_turn_ui = MagicMock()

    def exit_hands_free_record(self) -> None:
        self._record_gesture = RecordGesture(sticky=False)

    def apply_record_gesture(self, step: Any) -> None:
        pass

    def _begin_sticky_rerecord(self) -> None:
        pass

    def _spawn_sticky_tts_wait(self, gen: int) -> None:
        pass

    def sync_audio_slice(self) -> None:
        pass


def test_stop_tts_handles_exceptions():
    with patch("plugin.audio.tts_service.stop_speech", side_effect=RuntimeError("tts error")) as mock_stop:
        stop_tts()
    mock_stop.assert_called_once()


def test_clear_pending_audio_wav():
    from plugin.chatbot.tool_loop_actions import clear_pending_audio_wav

    panel = DummyPanel()
    panel.audio_wav_path = "/tmp/test_nonexistent_audio.wav"
    with patch("os.remove") as mock_remove:
        clear_pending_audio_wav(panel)
        mock_remove.assert_called_once_with("/tmp/test_nonexistent_audio.wav")
    assert panel.audio_wav_path is None


def test_kill_inflight_stt():
    panel = DummyPanel()
    mock_kill = MagicMock()
    panel._stt_kill = mock_kill
    controller = PanelVoiceController(panel)
    controller.kill_inflight_stt()
    mock_kill.assert_called_once()


def test_exit_hands_free_record():
    panel = DummyPanel()
    panel._record_gesture = RecordGesture(sticky=True)
    controller = PanelVoiceController(panel)
    controller._sticky_restart_pending = True
    controller.exit_hands_free_record()
    assert not panel._record_gesture.sticky
    assert not controller._sticky_restart_pending


def test_on_capture_stopped_when_panel_gone():
    panel = DummyPanel()
    panel._panel_teardown = True
    controller = PanelVoiceController(panel)
    controller.on_capture_stopped("/tmp/test.wav")
    assert panel.audio_wav_path is None
    panel._interpret_effect.assert_not_called()


def test_on_capture_stopped_normal_flow():
    from plugin.chatbot.send_state import StartSendEffect

    panel = DummyPanel()
    panel._wait_for_take = True
    controller = PanelVoiceController(panel)
    controller.on_capture_stopped("/tmp/test.wav")
    assert panel._wait_for_take is False
    assert panel.audio_wav_path == "/tmp/test.wav"
    assert panel._interpret_effect.call_count == 1
    assert isinstance(panel._interpret_effect.call_args[0][0], StartSendEffect)


def test_on_capture_stopped_when_stop_requested():
    panel = DummyPanel()
    panel._wait_for_take = True
    panel.stop_requested = True
    controller = PanelVoiceController(panel)
    with patch("plugin.audio.stt_service.uses_local_stt", return_value=False), patch(
        "plugin.framework.client.model_fetcher.get_stt_model", return_value=None
    ):
        controller.on_capture_stopped("/tmp/test.wav")
        assert panel._wait_for_take is False
        panel._interpret_effect.assert_not_called()
        panel._close_turn_ui.assert_called_once_with(speak=False)


def test_on_capture_stopped_when_path_is_none():
    panel = DummyPanel()
    panel._wait_for_take = True
    controller = PanelVoiceController(panel)
    controller.on_capture_stopped(None)
    assert panel._wait_for_take is False
    panel._interpret_effect.assert_not_called()
    panel._close_turn_ui.assert_called_once_with(speak=False)


def test_on_capture_stopped_when_panel_gone_deletes_wav(tmp_path):
    wav = tmp_path / "abandoned.wav"
    wav.write_bytes(b"data")
    panel = DummyPanel()
    panel.ctx = None  # panel gone
    controller = PanelVoiceController(panel)
    controller.on_capture_stopped(str(wav))
    assert not wav.exists()


def test_async_stt_stop_in_flight_restores_ask_and_skips_send(tmp_path):
    import threading
    from plugin.framework.send_cancellation import SendCancellation

    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._stt_defer_close = False
    panel._stt_pending_close = None
    panel._orphan_send_outcome = None
    panel._turn = None
    panel.query_control = None
    panel._append_response = MagicMock()
    panel._restore_query_text = MagicMock()
    panel.sync_has_text_from_query = MagicMock()
    scope = SendCancellation()
    panel._send_cancellation = scope

    posted: list[Any] = []
    panel.queue_executor.is_marshal_ready = lambda: True
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)

    started = threading.Event()
    release = threading.Event()
    resolved: list[str] = []
    closed: list[Any] = []

    def fake_transcribe(*_args, **_kwargs) -> str:
        started.set()
        assert release.wait(timeout=2.0)
        return "Fake STT transcript."

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", side_effect=fake_transcribe),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
        patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
        patch("plugin.framework.config.get_current_endpoint", return_value="https://example"),
    ):
        assert ctrl.try_start_async_stt("", on_resolved=resolved.append) is True
        assert panel._stt_defer_close is True
        panel._stt_pending_close = lambda err=None: closed.append(err)
        assert started.wait(timeout=2.0)
        scope.cancel()
        release.set()

        # Wait for worker to post continuation to queue_executor
        import time
        deadline = time.monotonic() + 2.0
        while not posted and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(posted) == 1
        posted[0]()

    assert resolved == []
    assert closed == [None]
    assert panel._orphan_send_outcome == "stopped"
    panel._restore_query_text.assert_called_once_with("Fake STT transcript.")
    assert not wav.exists()


def test_prepare_stt_reads_keystore_off_main_thread(fake_keystore, tmp_path):
    import threading
    from plugin.framework import config as fw_config, keystore
    from plugin.framework.queue_executor import main
    from plugin.framework.send_cancellation import SendCancellation

    url = "https://openrouter.ai/api"
    fw_config.save({"endpoint": url, "text_model": "chat"})
    fw_config.save({"api_keys_by_endpoint": {url: "sk-stt"}})
    keystore.reset_for_tests(fake_keystore)

    reads: list[bool] = []
    fake_keystore.on_get = lambda _name: reads.append(main.is_current())

    wav = tmp_path / "rec.wav"
    wav.write_bytes(b"RIFF")

    panel = MagicMock()
    panel.ctx = MagicMock()
    panel._stt_inflight = False
    panel._send_cancellation = SendCancellation()

    captured_key: dict[str, Any] = {}

    def fake_transcribe(_wav, *, client=None, **_kw):
        captured_key["api_key"] = client.config.get("api_key") if client is not None else None
        return "hello"

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
        patch("plugin.audio.stt_service.transcribe", side_effect=fake_transcribe),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        prepared = ctrl._prepare_stt(str(wav), "whisper-1")
        assert prepared is not None
        assert reads == []

        _scope, call_fn = prepared
        t = threading.Thread(target=call_fn)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()

    assert reads == [False]
    assert captured_key["api_key"] == "sk-stt"


def test_start_stt_worker_runs_off_main_and_cleans_up_before_on_done(tmp_path):
    from plugin.framework.send_cancellation import SendCancellation

    wav = tmp_path / "fallback.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    scope = SendCancellation()
    panel._send_cancellation = scope

    posted: list[tuple[Any, dict[str, Any]]] = []
    panel.queue_executor.post = lambda fn, **kw: posted.append((fn, kw))
    workers: list[Any] = []
    bg_kwargs: list[dict[str, Any]] = []
    seen_inside_done: list[tuple[Any, str, Exception | None, bool, bool, str | None]] = []

    def on_done(cancel_scope: Any, transcript: str, err: Exception | None) -> None:
        seen_inside_done.append(
            (cancel_scope, transcript, err, wav.exists(), panel._stt_inflight, panel.audio_wav_path)
        )

    ctrl = PanelVoiceController(panel)
    with (
        patch(
            "plugin.chatbot.panel_voice.run_in_background",
            side_effect=lambda fn, **kw: (workers.append(fn), bg_kwargs.append(kw)),
        ),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", return_value="words"),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        assert len(workers) == 1
        assert bg_kwargs[0].get("dedicated") is True
        assert seen_inside_done == []
        assert posted == []

        workers[0]()
        assert len(posted) == 1
        assert posted[0][1] == {"bound_scope": None, "force_queue": True}
        assert seen_inside_done == []

        posted[0][0]()

    assert seen_inside_done == [(scope, "words", None, False, False, None)]
    assert panel.audio_wav_path is None


def test_start_stt_worker_runs_on_done_under_send_scope(tmp_path):
    from plugin.framework.send_cancellation import SendCancellation, get_current_send_cancellation

    wav = tmp_path / "scoped.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    scope = SendCancellation()
    panel._send_cancellation = scope

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    seen_scope: list[Any] = []

    def on_done(_cancel_scope: Any, _transcript: str, _err: Exception | None) -> None:
        seen_scope.append(get_current_send_cancellation())

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", return_value="words"),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        workers[0]()
        posted[0]()

    assert seen_scope == [scope]
    assert get_current_send_cancellation() is None


def test_start_stt_worker_runs_parked_close_after_on_done(tmp_path):
    from plugin.framework.async_stream import clear_drain_capture
    from plugin.framework.send_cancellation import SendCancellation

    clear_drain_capture()
    wav = tmp_path / "fallback_parked.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    panel._send_cancellation = SendCancellation()

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    events: list[str] = []

    def on_done(_scope: Any, _transcript: str, _err: Exception | None) -> None:
        events.append("on_done")

    panel._stt_pending_close = lambda _err: events.append("close")

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", return_value="words"),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        workers[0]()
        posted[0]()

    assert events == ["on_done", "close"]
    assert panel._stt_pending_close is None


def test_start_stt_worker_runs_parked_close_when_on_done_raises(tmp_path):
    from plugin.framework.async_stream import clear_drain_capture
    from plugin.framework.send_cancellation import SendCancellation

    clear_drain_capture()
    wav = tmp_path / "fallback_parked_err.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    panel._send_cancellation = SendCancellation()

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    events: list[str] = []

    def on_done(_scope: Any, _transcript: str, _err: Exception | None) -> None:
        events.append("on_done")
        raise RuntimeError("on_done boom")

    panel._stt_pending_close = lambda _err: events.append("close")

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", return_value="words"),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        workers[0]()
        with pytest.raises(RuntimeError, match="on_done boom"):
            posted[0]()

    assert events == ["on_done", "close"]
    assert panel._stt_pending_close is None


def test_start_stt_worker_error_passes_exception_and_cleans_up(tmp_path):
    from plugin.framework.send_cancellation import SendCancellation

    wav = tmp_path / "fallback_err.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    scope = SendCancellation()
    panel._send_cancellation = scope

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    boom = RuntimeError("stt broke")
    seen_inside_done: list[tuple[Any, str, Exception | None, bool, bool, str | None]] = []

    def on_done(cancel_scope: Any, transcript: str, err: Exception | None) -> None:
        seen_inside_done.append(
            (cancel_scope, transcript, err, wav.exists(), panel._stt_inflight, panel.audio_wav_path)
        )

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", side_effect=boom),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        assert len(workers) == 1
        workers[0]()
        assert len(posted) == 1
        posted[0]()

    assert seen_inside_done == [(scope, "", boom, False, False, None)]
    assert panel.audio_wav_path is None


def test_try_start_async_stt_spawn_failure_cleans_up_inflight_and_wav(tmp_path):
    from plugin.framework.send_cancellation import SendCancellation

    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._stt_defer_close = False
    panel._append_response = MagicMock()
    panel._send_cancellation = SendCancellation()
    panel.queue_executor.is_marshal_ready = lambda: True

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
        patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=RuntimeError("worker pool failed")),
    ):
        with pytest.raises(RuntimeError, match="worker pool failed"):
            ctrl.try_start_async_stt("", on_resolved=lambda _q: None)

    assert panel._stt_inflight is False
    assert panel._stt_defer_close is False
    assert panel.audio_wav_path is None
    assert not wav.exists()


def test_speak_reply_callbacks_noop_when_panel_gone():
    from types import SimpleNamespace

    panel = DummyPanel()
    panel._send_busy = False
    panel._orphan_send_outcome = "ready"
    stop_model = SimpleNamespace(Enabled=True)
    panel.stop_control = MagicMock()
    panel.stop_control.getModel.return_value = stop_model
    spoken = SimpleNamespace(messages=[{"role": "assistant", "content": "Hello"}])
    turn = SimpleNamespace(session=spoken, send_start_msg_count=0)
    panel._turn = turn

    posted: list[tuple[Any, tuple[Any, ...]]] = []
    panel.queue_executor.post = MagicMock(side_effect=lambda fn, *args: posted.append((fn, args)))

    captured: dict[str, Any] = {}

    def _speak(_text: str, **kwargs: Any) -> None:
        captured.update(kwargs)

    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.get_config", return_value=True),
        patch("plugin.chatbot.panel_voice.session_for_turn", return_value=spoken),
        patch("plugin.chatbot.panel_voice.current_turn", return_value=turn),
        patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak),
        patch("plugin.audio.tts_service.is_speaking", return_value=True),
    ):
        ctrl.speak_reply()

    panel._set_status.reset_mock()

    # Worker callbacks post while alive, then ctx clears before the UI tick runs.
    captured["on_status"]("Downloading voice...")
    captured["on_complete"]()
    assert len(posted) == 2

    panel.ctx = None
    for fn, args in posted:
        fn(*args)
    panel._set_status.assert_not_called()
    assert stop_model.Enabled is True


def test_start_stt_worker_finish_does_not_defer_parked_close_onto_other_drain(tmp_path):
    wav = tmp_path / "fallback_cross_doc.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    panel._send_cancellation = SendCancellation()

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    events: list[str] = []
    panel._stt_pending_close = lambda _err: events.append("a-close")

    q_b: queue.Queue[Any] = queue.Queue()
    rearm_b = _RecordingRearm()
    outcome_b = DrainOutcome()

    ctrl = PanelVoiceController(panel)
    _clear_event_drain()
    try:
        with (
            patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.audio.stt_service.transcribe", return_value="words"),
            patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
        ):
            assert ctrl.start_stt_worker(str(wav), "whisper-1", lambda *_a: None) is True
            _start_event_drain(q_b, rearm_b, outcome_b, [])
            defer_until_drain_done(lambda: events.append("b-done"))

            workers[0]()
            posted[0]()

        assert events == ["a-close"]
        q_b.put((StreamQueueKind.STREAM_DONE, "b"))
        rearm_b.pump()
        assert events == ["a-close", "b-done"]
    finally:
        _clear_event_drain()


def _make_async_stt_panel(wav_path: str) -> tuple[DummyPanel, SendCancellation, list[Any]]:
    panel = DummyPanel()
    panel.audio_wav_path = wav_path
    panel._stt_inflight = False
    panel._stt_defer_close = False
    panel._stt_pending_close = None
    panel._orphan_send_outcome = None
    panel._turn = None
    panel.query_control = None
    panel._append_response = MagicMock()
    panel._restore_query_text = MagicMock()
    panel.sync_has_text_from_query = MagicMock()
    scope = SendCancellation()
    panel._send_cancellation = scope
    panel.queue_executor.is_marshal_ready = lambda: True
    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    return panel, scope, posted


def test_async_stt_finish_does_not_defer_close_onto_other_drain(tmp_path):
    wav = tmp_path / "async_cross_doc.wav"
    wav.write_bytes(b"RIFF")

    panel, scope, posted = _make_async_stt_panel(str(wav))
    workers: list[Any] = []
    events: list[str] = []

    q_b: queue.Queue[Any] = queue.Queue()
    rearm_b = _RecordingRearm()
    outcome_b = DrainOutcome()

    ctrl = PanelVoiceController(panel)
    _clear_event_drain()
    try:
        with (
            patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.audio.stt_service.transcribe", return_value="hello"),
            patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
            patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
            patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
            patch("plugin.framework.config.get_current_endpoint", return_value="https://example"),
        ):
            assert ctrl.try_start_async_stt("", on_resolved=lambda _q: events.append("resolved")) is True
            panel._stt_pending_close = lambda _err=None: events.append("a-close")
            scope.cancel()

            _start_event_drain(q_b, rearm_b, outcome_b, [])
            defer_until_drain_done(lambda: events.append("b-done"))

            workers[0]()
            posted[0]()

        assert events == ["a-close"]
        q_b.put((StreamQueueKind.STREAM_DONE, "b"))
        rearm_b.pump()
        assert events == ["a-close", "b-done"]
    finally:
        _clear_event_drain()


def test_async_stt_finish_still_defers_close_onto_own_started_drain(tmp_path):
    wav = tmp_path / "async_own_drain.wav"
    wav.write_bytes(b"RIFF")

    panel, _scope, posted = _make_async_stt_panel(str(wav))
    workers: list[Any] = []
    events: list[str] = []

    q_a: queue.Queue[Any] = queue.Queue()
    rearm_a = _RecordingRearm()
    outcome_a = DrainOutcome()
    q_b: queue.Queue[Any] = queue.Queue()
    rearm_b = _RecordingRearm()
    outcome_b = DrainOutcome()

    ctrl = PanelVoiceController(panel)
    _clear_event_drain()
    try:
        with (
            patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.audio.stt_service.transcribe", return_value="hello"),
            patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
            patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
            patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
            patch("plugin.framework.config.get_current_endpoint", return_value="https://example"),
        ):
            assert (
                ctrl.try_start_async_stt(
                    "",
                    on_resolved=lambda _q: _start_event_drain(q_a, rearm_a, outcome_a, []),
                )
                is True
            )
            panel._stt_pending_close = lambda _err=None: events.append("a-close")

            _start_event_drain(q_b, rearm_b, outcome_b, [])
            defer_until_drain_done(lambda: events.append("b-done"))

            workers[0]()
            posted[0]()

        assert events == []
        q_b.put((StreamQueueKind.STREAM_DONE, "b"))
        rearm_b.pump()
        assert events == ["b-done"]
        q_a.put((StreamQueueKind.STREAM_DONE, "a"))
        rearm_a.pump()
        assert events == ["b-done", "a-close"]
    finally:
        _clear_event_drain()
