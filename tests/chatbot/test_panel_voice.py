from __future__ import annotations

import io
import queue
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.audio.recorder_service import Recording
from plugin.chatbot.panel_voice import PanelVoiceController, stop_tts
from plugin.chatbot.record_gesture import RecordGesture
from plugin.chatbot.send_state import SendButtonState, SendEvent, SendEventKind, SendMode
from plugin.chatbot.sidebar_state import SidebarCompositeState
from plugin.chatbot.tool_loop_actions import assign_send_outcome
from plugin.framework.async_stream import DrainOutcome, defer_until_drain_done
from plugin.framework.managed_subprocess import ManagedSubprocess
from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.text_tokens import utf16_units
from tests.chatbot.test_audio_recorder import _settle
from tests.chatbot.test_panel import _AskBox, _make_send_listener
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


def test_async_stt_stop_in_flight_restores_ask_and_skips_send(tmp_path):
    import threading

    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF")

    panel, scope, posted = _make_async_stt_panel(str(wav))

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


@pytest.mark.parametrize("failed", [False, True])
def test_start_stt_worker_runs_on_done_under_send_scope(tmp_path, failed: bool):
    from plugin.framework.send_cancellation import SendCancellation, get_current_send_cancellation, send_scope

    wav = tmp_path / "scoped.wav"
    wav.write_bytes(b"RIFF")

    panel = DummyPanel()
    panel.audio_wav_path = str(wav)
    panel._stt_inflight = False
    panel._append_response = MagicMock()
    scope = SendCancellation()
    outer = SendCancellation()
    panel._send_cancellation = scope

    posted: list[Any] = []
    panel.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    workers: list[Any] = []
    seen_scope: list[Any] = []

    def on_done(_cancel_scope: Any, _transcript: str, _err: Exception | None) -> None:
        seen_scope.append(get_current_send_cancellation())

    transcribe_kwargs: dict[str, Any] = (
        {"side_effect": RuntimeError("stt broke")} if failed else {"return_value": "words"}
    )
    ctrl = PanelVoiceController(panel)
    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: workers.append(fn)),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", **transcribe_kwargs),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
    ):
        assert ctrl.start_stt_worker(str(wav), "whisper-1", on_done) is True
        workers[0]()
        with send_scope(outer):
            posted[0]()
            assert get_current_send_cancellation() is outer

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


@pytest.mark.parametrize("during_init", [False, True])
def test_stop_rec_then_cleanup_leaves_panel_idle(tmp_path, during_init: bool):
    """Stop Rec followed by release_open_microphone returns the panel to idle."""
    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF$\x00\x00\x00WAVEfmt " + b"\x00" * 40)
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = io.StringIO("")
    child = Recording(ManagedSubprocess.wrap_existing(proc, label="audio-recorder"))

    entered = threading.Event()
    gate = threading.Event()

    def gated_wait(*_args: Any, **_kwargs: Any) -> str:
        entered.set()
        assert gate.wait(timeout=5.0)
        return str(wav)

    listener = _make_send_listener()
    listener.query_control = None
    recorder = listener.audio_recorder
    assert recorder is not None

    seen_paths: list[str | None] = []
    orig_on_stopped = listener._voice.on_capture_stopped

    def _record_and_forward(path: str | None) -> None:
        seen_paths.append(path)
        orig_on_stopped(path)

    listener._voice.on_capture_stopped = _record_and_forward

    ready_patch = (
        patch.object(child, "wait_ready", side_effect=gated_wait)
        if during_init
        else patch.object(child, "wait_ready")
    )
    finish_patch = (
        patch.object(child, "terminate")
        if during_init
        else patch.object(child, "finish", side_effect=gated_wait)
    )
    with (
        patch("plugin.chatbot.audio_recorder.resolve_recording_python", return_value=("/usr/bin/python", "")),
        patch("plugin.chatbot.audio_recorder.make_temp_wav_path", return_value=str(wav)),
        patch("plugin.chatbot.audio_recorder.spawn_recording_process", return_value=child),
        patch("plugin.chatbot.panel.stop_tts"),
        patch("plugin.chatbot.panel_voice.get_config", return_value=False),
        ready_patch,
        finish_patch,
    ):
        try:
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
            if during_init:
                assert entered.wait(timeout=5.0)
            else:
                _settle(recorder)
            assert listener.sidebar_state.send.is_recording is True

            listener.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))
            listener.queue_executor.process_queue()
            assert listener._wait_for_take is True
            assert listener.is_busy() is True
            if not during_init:
                assert entered.wait(timeout=5.0)

            listener._voice.release_open_microphone()
            gate.set()
            _settle(recorder)
            listener.queue_executor.process_queue()
        finally:
            gate.set()
            _settle(recorder)

    assert seen_paths == [None]
    assert not wav.exists()
    assert listener._wait_for_take is False
    assert listener._send_cancellation is None
    assert listener.sidebar_state.send.is_busy is False
    assert listener.is_busy() is False


@pytest.mark.parametrize("path_is_none", [True, False])
def test_on_capture_stopped_clears_send_cancellation_before_close(tmp_path, path_is_none: bool):
    """Both early-close branches of on_capture_stopped clear _send_cancellation before closing."""
    listener = _make_send_listener()
    listener.query_control = None
    listener._wait_for_take = True
    listener.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.BUSY, False, False, True),
        tool_loop=None,
    )
    scope = SendCancellation()
    listener._send_cancellation = scope
    assert listener.is_busy() is True

    wav_path: str | None = None
    if not path_is_none:
        wav = tmp_path / "stopped.wav"
        wav.write_bytes(b"RIFF")
        wav_path = str(wav)
        scope.cancel()

    seen_scope_on_close: list[Any] = []
    orig_close = listener._close_turn_ui

    def _spy_close(*, speak: bool) -> None:
        seen_scope_on_close.append(listener._send_cancellation)
        orig_close(speak=speak)

    listener._close_turn_ui = _spy_close
    with (
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value=None),
    ):
        listener._voice.on_capture_stopped(wav_path)

    assert seen_scope_on_close == [None]
    assert listener._send_cancellation is None
    assert listener.is_busy() is False


def test_close_turn_ui_clears_audio_wav_when_stopped(tmp_path):
    """A native-audio turn ended by Stop deletes audio_wav_path before the next typed send."""
    wav = tmp_path / "native.wav"
    wav.write_bytes(b"RIFF")

    listener = _make_send_listener()
    listener.query_control = None
    listener.audio_wav_path = str(wav)
    listener._send_cancellation = SendCancellation()
    listener._send_cancellation.cancel()
    listener.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.BUSY, False, False, True),
        tool_loop=None,
    )
    assign_send_outcome(listener, "stopped")

    with patch("plugin.chatbot.panel_voice.get_config", return_value=False):
        listener._close_turn_ui(speak=True)

    assert listener.audio_wav_path is None
    assert not wav.exists()


def _listener_with_ask(text: str) -> tuple[Any, _AskBox]:
    listener = _make_send_listener()
    box = _AskBox(text)
    listener.query_control = box
    listener._append_response = MagicMock()
    return listener, box


def test_apply_stt_transcript_sends_before_plus_transcript_and_leaves_ask() -> None:
    listener, box = _listener_with_ask("after")
    query, should_exit = listener._voice._apply_stt_transcript("V", "before")
    assert query == "before\nV"
    assert should_exit is False
    assert box.getText() == "after"

    empty_query, empty_exit = listener._voice._apply_stt_transcript("", "before")
    assert empty_query == "before"
    assert empty_exit is False
    assert box.getText() == "after"


def test_stop_during_transcription_puts_before_transcript_and_after_in_ask() -> None:
    listener, box = _listener_with_ask("after")
    assign_send_outcome(listener, "stopped")
    listener._voice._apply_stt_transcript("V", "before")
    assert box.getText() == "before\nV\nafter"


def test_transcription_error_keeps_text_typed_during_stt() -> None:
    listener, box = _listener_with_ask("after")
    listener._voice._record_stt_error(RuntimeError("stt failed"), "before", append_ui=False)
    assert box.getText() == "before\nafter"


def test_reap_stopped_take_appends_transcript_after_typed_text() -> None:
    listener, box = _listener_with_ask("before")
    listener.audio_wav_path = "/tmp/take.wav"
    with (
        patch.object(listener._voice, "transcribe_audio", return_value="V"),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value=""),
    ):
        listener._voice._reap_stopped_take_into_ask()
    assert box.getText() == "before\nV"


def test_nothing_to_restore_leaves_typed_draft_untouched() -> None:
    listener, box = _listener_with_ask("typing now ")
    box.writes = 0
    listener._voice._record_stt_error(RuntimeError("x"), "", append_ui=False)
    assert box.getText() == "typing now "
    assert box.writes == 0


def test_restore_merge_puts_caret_at_end() -> None:
    from types import SimpleNamespace

    listener, box = _listener_with_ask("next 😀😀 ok")

    def _selection(_name: str, *args: Any, **kwargs: Any) -> Any:
        if args:
            return SimpleNamespace(Min=args[0], Max=args[1])
        return SimpleNamespace(**kwargs)

    with patch("plugin.chatbot.panel.uno.createUnoStruct", side_effect=_selection):
        listener._restore_query_text("before")
    merged = "before\nnext 😀😀 ok"
    utf16_len = utf16_units(merged)
    assert box.getText() == merged
    assert utf16_len > len(merged)
    assert box.selection.Min == utf16_len
    assert box.selection.Max == utf16_len


def test_async_stt_send_raise_restores_before_transcript_and_after(tmp_path: Any) -> None:
    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF")
    listener = _make_send_listener()
    box = _AskBox("after")
    listener.query_control = box
    listener.audio_wav_path = str(wav)
    listener._append_response = MagicMock()
    posted: list[Any] = []
    listener.queue_executor.post = lambda fn, **_kw: posted.append(fn)
    listener.queue_executor.is_marshal_ready = lambda: True

    def _boom(_query: str) -> None:
        raise RuntimeError("x")

    with (
        patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **_kw: fn()),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
        patch("plugin.audio.stt_service.transcribe", return_value="V"),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing audio..."),
        patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
        patch("plugin.framework.config.get_current_endpoint", return_value="https://example"),
        patch("plugin.chatbot.panel_voice.get_current_endpoint", return_value="https://example"),
    ):
        assert listener._voice.try_start_async_stt("before", on_resolved=_boom) is True
        assert len(posted) == 1
        posted[0]()

    assert box.getText() == "before\nV\nafter"
