# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend microphone, transcription, and speech for voice thread-order runs.

AudioRecorder, Record gestures, PanelVoiceController, the TTS sentence queue,
and the sidebar stay real. The recorder child, Whisper/endpoint STT, and the
speech synthesizer/player run as scheduler-timed fakes on
:mod:`tests.harness.chat_sim`.
"""

from __future__ import annotations

import base64
import os
import struct
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

from plugin.audio import recorder_service, stt_service, tts_models, tts_service, tts_voices
from plugin.chatbot import audio_recorder, panel_voice
from plugin.chatbot.send_state import SendEvent, SendEventKind
from plugin.framework import thread_guard, worker_pool
from plugin.framework import managed_subprocess
from plugin.framework.managed_subprocess import ManagedSubprocess
from tests.harness.chat_sim import (
    Chat,
    ChatWorld,
    FakeContext,
    FakeLlmClient,
    _ScenarioSpec,
    _click_clear,
    _click_stop,
    _close_panel,
    _config_table,
    _note_click,
    _post_and_wait,
    _start_send_record,
    check_quiet_world,
    world,
)
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderRun, run_orders
from tests.harness.thread_scheduler import Scheduler

_READY_SEC = (0.0, 0.4, 1.0, 1.8, 2.5)
_SILENCE_SEC = (0.1, 0.3, 0.6, 1.5, 4.0)
_CLOSE_SEC = (0.0, 0.2, 0.5, 1.0)
_STT_SEC = (0.0, 0.5, 1.2, 2.0, 3.0)
_SYNTH_SEC = (0.0, 0.3, 0.8, 1.5)
_PLAY_SEC = (0.0, 0.2, 0.6, 1.2)
_PERSON_WAIT_SEC = (0.0, 0.3, 0.8, 1.5, 2.5)
_HOLD_SEC = 2.4
_MIC_GRACE_SEC = 3.0
_IDLE_POLL_SEC = 0.05
_SETTLE_SEC = 60.0
_WAV_HEADER = 44

VOICE_SCENARIOS: dict[str, str] = {
    "voice_rec_one": "mix",
    "voice_rec_two": "mix",
    "voice_rec_local": "local",
    "voice_rec_endpoint": "endpoint",
    "voice_rec_native": "native",
    "voice_rec_refused": "refused",
    "voice_rec_unknown": "unknown",
}

# Stuck sidebar: AudioRecorder.wait_ready can fail in the same instant Stop Rec
# commits the take. Stale-start cleanup then runs before the stop commit token
# is set, so on_capture_stopped never fires and the sidebar stays busy.
# voice_rec_refused seed 55 hits that path.
#
# Dropped mouse-up: a mouse-up that lands while the big button is grey is never
# delivered, so the Record gesture stays in FIRED or DOWN and the next keyboard
# activation is swallowed. voice_rec_one and voice_rec_native seed 12 hit that
# path.
VOICE_SKIP_SEEDS: dict[str, frozenset[int]] = {
    "voice_rec_one": frozenset({12}),  # dropped mouse-up
    "voice_rec_native": frozenset({12}),  # dropped mouse-up
    "voice_rec_refused": frozenset({55}),  # stuck sidebar
}


def voice_seed_skipped(scenario: str, seed: int) -> bool:
    return seed in VOICE_SKIP_SEEDS.get(scenario, frozenset())


_PATCH_MODULES = (
    audio_recorder,
    recorder_service,
    tts_service,
    stt_service,
    tts_models,
    tts_voices,
    worker_pool,
    thread_guard,
    managed_subprocess,
)
_ACTIVE: list[Any] = [None]


def write_take_wav(path: str, name: str) -> None:
    """Write a tiny PCM WAV whose data chunk is *name*."""
    payload = name.encode("ascii")
    if len(payload) % 2:
        payload += b"\x00"
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(payload),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        len(payload),
    )
    with open(path, "wb") as handle:
        handle.write(header + payload)


def read_take_name(path: str) -> str:
    """Return the take name stored in a WAV written by :func:`write_take_wav`."""
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) <= _WAV_HEADER:
        raise RuntimeError(f"WAV {path!r} has no take name")
    return data[_WAV_HEADER:].decode("ascii").rstrip("\x00")


def _choose_sec(world: ChatWorld, choices: tuple[float, ...], kind: str) -> float:
    return choices[world.sched.choose(len(choices), kind)]


class FakeRecording:
    """Stand-in for :class:`plugin.audio.recorder_service.Recording`."""

    def __init__(self, voice: VoiceWorld, wav_path: str, take_name: str) -> None:
        self.voice = voice
        self.wav_path = wav_path
        self.take_name = take_name
        self.monitor: Any = None
        self._alive = True
        self._stop = voice.world.sched.threading_facade(passthrough=True).Event()
        self._on_auto_stopped: Callable[[str], None] | None = None
        self._on_error: Callable[[str], None] | None = None
        self._wrote = False
        voice.live_mics.append(self)
        voice.world.record(f"t={voice.world.sched.now:.3f} rec spawn {take_name}")

    @property
    def monitor_started(self) -> bool:
        return self.monitor is not None

    def is_alive(self) -> bool:
        return self._alive

    def wait_ready(self, *, timeout_sec: float | None = None) -> None:
        del timeout_sec
        delay = _choose_sec(self.voice.world, _READY_SEC, "rec_ready")
        if delay > 0.0:
            self.voice.world.sched.sleep(delay)
        if self.voice.world.sched.choose(14, "rec_ready_fail") == 0:
            self._alive = False
            self._drop_mic()
            raise RuntimeError("Recording subprocess failed to start.")
        if not self._alive:
            raise RuntimeError("Recording subprocess ended before responding.")

    def start_monitor(
        self,
        *,
        on_auto_stopped: Callable[[str], None],
        on_silence_progress: Callable[[int], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        del on_silence_progress
        if self.monitor is not None:
            raise RuntimeError("Recording stdout monitor already started.")
        self._on_auto_stopped = on_auto_stopped
        self._on_error = on_error
        end_kind = self.voice.world.sched.choose(3, "rec_end")
        silence_after = _choose_sec(self.voice.world, _SILENCE_SEC, "rec_silence")

        def _reader() -> None:
            if end_kind == 0:
                self.voice.world.sched.sleep(silence_after)
                if self._stop.is_set() or not self._alive:
                    return
                self._write_wav()
                self._alive = False
                self._drop_mic()
                if self._on_auto_stopped is not None:
                    self._on_auto_stopped(self.wav_path)
                return
            if end_kind == 1:
                self.voice.world.sched.sleep(silence_after)
                if self._stop.is_set() or not self._alive:
                    return
                self._alive = False
                self._drop_mic()
                if self._on_error is not None:
                    self._on_error("Recording subprocess exited unexpectedly.")
                return
            self._stop.wait()

        self.monitor = recorder_service.run_in_background(_reader, name="audio-rec-stdout-monitor", dedicated=True)

    def signal_stop(self) -> None:
        self._stop.set()

    def finish(self, *, timeout_sec: float | None = None) -> str:
        del timeout_sec
        self._stop.set()
        delay = _choose_sec(self.voice.world, _CLOSE_SEC, "rec_close")
        if delay > 0.0:
            self.voice.world.sched.sleep(delay)
        # Real Recording.finish raises when the child already exited without a
        # WAV path (plugin/audio/recorder_service.py:271-298).
        if not self._alive and not self._wrote:
            self._drop_mic()
            raise RuntimeError("Recording subprocess already exited without a WAV path.")
        if not self._wrote:
            self._write_wav()
        self._alive = False
        self._drop_mic()
        return self.wav_path

    def terminate(self) -> None:
        self._stop.set()
        delay = _choose_sec(self.voice.world, _CLOSE_SEC, "rec_term")
        if delay > 0.0:
            self.voice.world.sched.sleep(delay)
        self._alive = False
        self._drop_mic()

    def kill_tree(self) -> None:
        self._stop.set()
        self._alive = False
        self._drop_mic()

    def _drop_mic(self) -> None:
        if self in self.voice.live_mics:
            self.voice.live_mics.remove(self)

    def _write_wav(self) -> None:
        write_take_wav(self.wav_path, self.take_name)
        self._wrote = True


class FakePopen:
    """Pretend synthesizer or player process."""

    _next_pid = 4000

    def __init__(self, cmd: list[str], voice: VoiceWorld, *, stdin_text_holder: list[str | None]) -> None:
        FakePopen._next_pid += 1
        self.pid = FakePopen._next_pid
        self.args = list(cmd)
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.returncode: int | None = None
        self._voice = voice
        self._stdin_text_holder = stdin_text_holder
        self._killed = False
        self._done = voice.world.sched.threading_facade(passthrough=True).Event()
        voice.speech_procs.append(self)
        kind = _speech_kind(cmd)
        voice.world.record(f"t={voice.world.sched.now:.3f} speech spawn {kind} pid={self.pid}")

        def _run() -> None:
            delay = _choose_sec(voice.world, _SYNTH_SEC if kind == "synth" else _PLAY_SEC, f"speech_{kind}")
            if delay > 0.0:
                voice.world.sched.sleep(delay)
            if self._killed:
                self.returncode = -9
                self._done.set()
                return
            if kind == "synth":
                if voice.world.sched.choose(8, "synth_fail") == 0:
                    self.returncode = 1
                    self._done.set()
                    return
                out = _output_file(cmd)
                text = self._stdin_text_holder[0] or ""
                if out:
                    parent = os.path.dirname(out)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(out, "w", encoding="utf-8") as handle:
                        handle.write(text)
                self.returncode = 0
            else:
                path = cmd[-1] if cmd else ""
                spoken = ""
                if path and os.path.isfile(path):
                    with open(path, encoding="utf-8") as handle:
                        spoken = handle.read()
                voice.world.record(f"t={voice.world.sched.now:.3f} speech play {spoken!r}")
                self.returncode = 0
            self._done.set()

        voice.world.sched.spawn(_run, f"speech-{self.pid}")

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if timeout is None:
            self._done.wait()
        else:
            self._done.wait(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout if timeout is not None else 0)
        return self.returncode

    def communicate(self, input: str | None = None, timeout: float | None = None) -> tuple[str, str]:
        if input is not None:
            self._stdin_text_holder[0] = input
        self.wait(timeout)
        return ("", "")

    def kill(self) -> None:
        self._killed = True
        self.returncode = -9
        self._done.set()
        self._voice.world.record(f"t={self._voice.world.sched.now:.3f} speech kill pid={self.pid}")

    def terminate(self) -> None:
        self.kill()


def _speech_kind(cmd: list[str]) -> str:
    return "synth" if "--output_file" in cmd else "play"


def _output_file(cmd: list[str]) -> str | None:
    if "--output_file" in cmd:
        idx = cmd.index("--output_file")
        if idx + 1 < len(cmd):
            return str(cmd[idx + 1])
    return None


class VoiceLlmClient(FakeLlmClient):
    """Chat model that notes recordings and can refuse sound."""

    def request_with_tools(self, messages: list[Any], max_tokens: int = 512, tools: Any = None, append_callback: Any = None, append_thinking_callback: Any = None, cancel: Any = None, status_callback: Any = None, **kwargs: Any) -> dict[str, Any]:
        voice: VoiceWorld = self.world.voice
        names = _audio_take_names(messages)
        if names:
            send = self.chat.current_send
            voice.world.record(f"t={voice.world.sched.now:.3f} request audio {self.chat.letter} {names}")
            voice.request_audio.append(names)
            if send is not None:
                for name in names:
                    voice.take_sends.setdefault(name, set()).add(send.send_id)
            if voice.mode == "refused":
                raise RuntimeError("unsupported modality")
            if voice.mode == "unknown" and voice.world.sched.choose(4, "unknown_refuse") == 0:
                raise RuntimeError("unsupported modality")
        return super().request_with_tools(
            messages,
            max_tokens,
            tools,
            append_callback,
            append_thinking_callback,
            cancel,
            status_callback,
            **kwargs,
        )


def _audio_take_names(messages: list[Any]) -> list[str]:
    names: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "input_audio":
                continue
            payload = part.get("input_audio") or {}
            raw = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(raw, str):
                continue
            wav = base64.b64decode(raw)
            names.append(wav[_WAV_HEADER:].decode("ascii").rstrip("\x00"))
    return names


class VoiceWorld:
    """Per-run voice fakes, typed words, takes, and speech notes."""

    def __init__(self, chat_world: ChatWorld, mode: str) -> None:
        self.world = chat_world
        self.mode = mode
        self.live_mics: list[FakeRecording] = []
        self.speech_procs: list[FakePopen] = []
        self.typed: dict[str, list[str]] = {letter: [] for letter in chat_world.spec.letters}
        self.takes: dict[str, str] = {}
        self.take_letters: dict[str, str] = {}
        self.take_sends: dict[str, set[int]] = {}
        self.request_audio: list[list[str]] = []
        self.transcribed: dict[str, list[str]] = {letter: [] for letter in chat_world.spec.letters}
        self.transcribed_when: dict[str, list[float]] = {letter: [] for letter in chat_world.spec.letters}
        self.take_n = 0
        self.word_n = 0
        self.cleared_at: dict[str, float] = {}
        self.mic_mismatch_since: dict[str, float | None] = {letter: None for letter in chat_world.spec.letters}
        self.piper_model = ""
        self.watching = True
        self.persons_left = len(chat_world.spec.letters)
        self.temp_wavs: set[str] = set()
        chat_world.voice = self


def _voice_spec(scenario: str) -> _ScenarioSpec:
    letters = ("A", "B") if scenario == "voice_rec_two" else ("A",)
    actors = tuple((f"voice-{letter}", lambda chat_world, ctx, let=letter: _voice_person(chat_world.chats[let])) for letter in letters)
    closer = (("closer-A", lambda chat_world, _ctx: _maybe_close(chat_world.chats["A"])),) if scenario != "voice_rec_two" else (
        ("closer-A", lambda chat_world, _ctx: _maybe_close(chat_world.chats["A"])),
        ("closer-B", lambda chat_world, _ctx: _maybe_close(chat_world.chats["B"])),
    )
    watcher = (("mic-watch", lambda chat_world, _ctx: _mic_watch(chat_world)),)
    return _ScenarioSpec(letters=letters, actors=actors + closer + watcher, recorder=True, settle=True)


def _enabled(control: Any) -> bool:
    model = control.getModel()
    return bool(model is not None and model.Enabled)


def _fire_mouse(control: Any, method: str) -> None:
    for listener in list(control._mouse_listeners):
        getattr(listener, method)(None)


def _action_big(chat: Chat) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None
    listener.on_action_performed(None)


def _press_big(chat: Chat, *, hold: bool, keyboard: bool) -> None:
    world = chat.world
    if keyboard:
        if chat.closed or not _enabled(chat.send_btn):
            return
        label = chat.send_btn.getModel().Label
        before = _live_speech()
        _note_click(chat, "KeySend")
        _post_and_wait(world, lambda: _action_big(chat))
        if label in ("Record", "Send") and not chat.closed:
            _assert_speech_killed(before)
        return
    label = chat.send_btn.getModel().Label
    before = _live_speech()
    pressed = False

    def _note_press() -> None:
        nonlocal pressed
        if chat.closed or not _enabled(chat.send_btn):
            return
        pressed = True
        _note_click(chat, "Press")
        _fire_mouse(chat.send_btn, "mousePressed")

    _post_and_wait(world, _note_press)
    if hold:
        world.sched.sleep(_HOLD_SEC)
    # ImplHandleMouseEvent (vcl/source/window/winproc.cxx:421-446) tests the
    # window once per mouse event. Release and action both come from that
    # one mouse-up (vclxwindow.cxx:727-737, vclxwindows.cxx:574-591), so the
    # first half greying the button must not drop the second half.
    up_ok: bool | None = None

    def _mouse_up_ok() -> bool:
        nonlocal up_ok
        if up_ok is None:
            up_ok = (not chat.closed) and _enabled(chat.send_btn)
        return up_ok

    def _release() -> None:
        if _mouse_up_ok() and not chat.closed:
            _fire_mouse(chat.send_btn, "mouseReleased")

    def _action() -> None:
        # A button that greys and comes back while it is held is not modelled:
        # the sim still delivers the click; LibreOffice delivers only the
        # release (Window::Enable, vcl/source/window/window.cxx:2442-2449;
        # PushButton::Tracking, vcl/source/control/button.cxx:1297-1302).
        if _mouse_up_ok() and pressed and not chat.closed:
            _action_big(chat)

    action_first = world.sched.choose(3, "action_before_release") == 0
    if action_first:
        _post_and_wait(world, _action)
        _post_and_wait(world, _release)
    else:
        _post_and_wait(world, _release)
        _post_and_wait(world, _action)
    # Record's ActionEvent is often swallowed; stop_tts runs on release or
    # the hold timer. Check after the whole gesture, not after the action.
    # Two documents: A's reply may still be read while B records.
    two_docs = len(world.chats) > 1
    click_delivered = bool(up_ok) and pressed
    if click_delivered and label in ("Record", "Send") and not chat.closed and not (two_docs and label == "Record"):
        _assert_speech_killed(before)


def _type_word(chat: Chat) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None
    voice: VoiceWorld = chat.world.voice
    voice.word_n += 1
    word = f"{chat.letter}-w{voice.word_n:03d}"
    current = chat.query.getText()
    chat.query.setText((current + " " + word).strip())
    voice.typed[chat.letter].append(word)
    listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
    _note_click(chat, f"Type {word}")


def _maybe_close(chat: Chat) -> None:
    world = chat.world
    world.sched.sleep(_choose_sec(world, _PERSON_WAIT_SEC, "close_wait"))
    if world.sched.choose(8, "do_close") == 0:
        _post_and_wait(world, lambda: _close_panel(chat))


def _voice_person(chat: Chat) -> None:
    world = chat.world
    voice: VoiceWorld = world.voice
    try:
        n_acts = 6 + world.sched.choose(5, f"{chat.letter}_n_acts")
        for _idx in range(n_acts):
            if chat.closed:
                return
            pause = _choose_sec(world, _PERSON_WAIT_SEC, "voice_pause")
            if pause > 0.0:
                world.sched.sleep(pause)
            if chat.closed:
                return
            kind = world.sched.choose(7, "voice_act")
            if kind == 0:
                hold = world.sched.choose(3, "hold_kind") == 0
                keyboard = world.sched.choose(4, "key_kind") == 0
                _press_big(chat, hold=hold, keyboard=keyboard)
            elif kind == 1:
                _post_and_wait(world, lambda: _type_word(chat))
            elif kind == 2:
                if _enabled(chat.stop_btn):
                    _post_and_wait(world, lambda: _click_stop(chat))
            elif kind == 3:
                _press_clear(chat)
            elif kind == 4:
                world.sched.sleep(_choose_sec(world, _PERSON_WAIT_SEC, "voice_wait"))
            elif kind == 5:
                _press_big(chat, hold=True, keyboard=False)
            else:
                _press_big(chat, hold=False, keyboard=False)
        # Keep watching past the last click so a silence auto-stop that never
        # leaves RECORDING still trips the 3 s microphone check.
        world.sched.sleep(_MIC_GRACE_SEC + 0.2)
        _stop_until_quiet(chat)
    finally:
        voice.persons_left -= 1
        if voice.persons_left <= 0:
            voice.watching = False


def _stop_until_quiet(chat: Chat) -> None:
    world = chat.world
    for _idx in range(12):
        if chat.closed:
            return
        listener = chat.listener
        if listener is None:
            return
        recording = listener.sidebar_state.send.is_recording
        speaking = tts_service.is_speaking()
        busy = listener.is_busy() or listener._stt_inflight
        # Hands-free re-arms Record 200 ms later (plugin/chatbot/panel_voice.py:305-326).
        if not recording and not speaking and not busy and not _recorder_jobs_alive(chat) and not listener._record_gesture.sticky:
            return
        if _enabled(chat.stop_btn) or recording or speaking:
            _post_and_wait(world, lambda: _click_stop(chat))
        world.sched.sleep(0.2)
    _wait_voice_settled(chat)


def _sidebar_recording(chat: Chat) -> bool:
    listener = chat.listener
    if listener is None or chat.closed:
        return False
    return bool(listener.sidebar_state.send.is_recording)


def _mic_on_for(chat: Chat) -> bool:
    voice: VoiceWorld = chat.world.voice
    return any(voice.take_letters.get(rec.wav_path) == chat.letter for rec in voice.live_mics)


def _press_clear(chat: Chat) -> None:
    if not _enabled(chat.clear_btn):
        return
    world = chat.world
    voice: VoiceWorld = world.voice

    def _do_clear() -> None:
        # Note the time when the click runs: a transcript that lands while
        # this callback waits in the queue is wiped by Clear.
        voice.cleared_at[chat.letter] = world.sched.now
        voice.typed[chat.letter].clear()
        _click_clear(chat)

    _post_and_wait(world, _do_clear)


def _mic_watch(chat_world: ChatWorld) -> None:
    voice: VoiceWorld = chat_world.voice
    while voice.watching:
        for chat in chat_world.chats.values():
            if chat.closed:
                continue
            says = _sidebar_recording(chat)
            mic = _mic_on_for(chat)
            mismatch = says != mic
            since = voice.mic_mismatch_since[chat.letter]
            if mismatch:
                if since is None:
                    voice.mic_mismatch_since[chat.letter] = chat_world.sched.now
                elif chat_world.sched.now - since > _MIC_GRACE_SEC:
                    raise AssertionError(
                        f"chat {chat.letter} microphone {'on' if mic else 'off'} while sidebar "
                        f"{'records' if says else 'does not record'} for more than {_MIC_GRACE_SEC}s"
                    )
            else:
                voice.mic_mismatch_since[chat.letter] = None
        chat_world.sched.sleep(0.2)
    # is_speaking() is already False after _end_utterance and before
    # _notify_complete posts the sidebar callback. Stay until tts-speak
    # finishes so that callback is queued before the driver closes the VCL loop.
    while chat_world.sched.is_running("tts-speak"):
        chat_world.sched.sleep(_IDLE_POLL_SEC)


def _recorder_jobs_alive(chat: Chat) -> bool:
    recorder = None if chat.listener is None else chat.listener.audio_recorder
    if recorder is None:
        return False
    start_job = recorder._start_job
    stop_job = recorder._stop_job
    return (start_job is not None and start_job.is_alive()) or (stop_job is not None and stop_job.is_alive())


def _voice_quiet(chat: Chat) -> bool:
    listener = chat.listener
    if listener is None:
        return True
    if _recorder_jobs_alive(chat):
        return False
    if chat.closed:
        return not listener._stt_inflight
    if listener.is_busy() or listener._stt_inflight or listener.sidebar_state.send.is_recording:
        return False
    if tts_service.is_speaking():
        return False
    return chat.idle()


def _wait_voice_settled(chat: Chat) -> None:
    world = chat.world
    deadline = world.sched.now + _SETTLE_SEC
    while not _voice_quiet(chat):
        if world.sched.now >= deadline:
            raise AssertionError(f"chat {chat.letter} still busy after {_SETTLE_SEC}s\n{world.diagnostics()}")
        world.sched.sleep(_IDLE_POLL_SEC)


def _install_voice(chat_world: ChatWorld, sched: Scheduler, mode: str) -> None:
    voice = VoiceWorld(chat_world, mode)
    tf = sched.threading_facade(passthrough=True)
    tts_service._speech_lock = tf.Lock()
    tts_service._procs = []
    tts_service._speech_active = False
    tts_service._current = None
    FakePopen._next_pid = 4000
    fd, model_path = tempfile.mkstemp(suffix=".onnx")
    os.close(fd)
    voice.piper_model = model_path
    _ACTIVE[0] = voice


def _after_build(chat_world: ChatWorld, _ctx: FakeContext) -> None:
    for chat in chat_world.chats.values():
        assert chat.listener is not None
        assert chat.stop_listener is not None
        assert chat.clear_listener is not None
        chat.listener.client = VoiceLlmClient(chat_world, chat)
        orig_stop = chat.stop_listener.on_action_performed
        orig_clear = chat.clear_listener.on_action_performed
        orig_close = chat.listener.disposing

        def _wrap_stop(event: Any, orig: Any = orig_stop) -> None:
            before = _live_speech()
            orig(event)
            _assert_speech_killed(before)

        def _wrap_clear(event: Any, orig: Any = orig_clear) -> None:
            before = _live_speech()
            orig(event)
            _assert_speech_killed(before)

        def _wrap_close(source: Any = None, orig: Any = orig_close) -> None:
            before = _live_speech()
            orig(source)
            _assert_speech_killed(before)

        chat.stop_listener.on_action_performed = _wrap_stop  # type: ignore[method-assign]
        chat.clear_listener.on_action_performed = _wrap_clear  # type: ignore[method-assign]
        chat.listener.disposing = _wrap_close  # type: ignore[method-assign]

        orig_do_send = chat.listener._do_send

        def _voice_do_send(chat: Chat = chat, orig: Any = orig_do_send) -> None:
            if chat.current_send is None or chat.current_send.ended_at is not None:
                question = chat.query.getText().strip() or "voice"
                send = _start_send_record(chat, question, is_voice=True, scope=chat.listener._send_cancellation if chat.listener is not None else None)
                chat.world.record(f"t={chat.world.sched.now:.3f} {chat.letter} VoiceSend {question!r} send={send.send_id}")
            orig()

        chat.listener._do_send = _voice_do_send  # type: ignore[method-assign]
        chat.listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=False))


def _live_speech() -> list[Any]:
    """Return speech processes Stop has to kill.

    A process which has spawned but is not in ``_procs`` yet is left out,
    because ``_popen_for_speech`` kills it itself.
    """
    return [proc for proc in tts_service._procs if proc.poll() is None]


def _assert_speech_killed(before: list[Any]) -> None:
    # Stop, Clear, close, Send, and Record must kill every speech process that
    # was already in _procs. A process that has spawned but is not in _procs
    # yet is killed by _popen_for_speech itself.
    for proc in before:
        if proc.poll() is None:
            raise AssertionError(f"speech process {proc.pid} still alive after Stop/Clear/Send/Record/close")


def _voice_patches(mode: str) -> list[Any]:
    voice_box = _ACTIVE

    def fake_resolve() -> tuple[str | None, str]:
        return ("/fake/venv/bin/python", "")

    def fake_spawn(exe: str, output_path: str, *, silence_config: Any = None) -> FakeRecording:
        del exe, silence_config
        voice: VoiceWorld = voice_box[0]
        voice.take_n += 1
        name = f"take{voice.take_n:03d}"
        rec = FakeRecording(voice, output_path, name)
        voice.takes[output_path] = name
        return rec

    def fake_transcribe(wav_path: str, **kwargs: Any) -> str:
        del kwargs
        voice: VoiceWorld = voice_box[0]
        delay = _choose_sec(voice.world, _STT_SEC, "stt_delay")
        if delay > 0.0:
            voice.world.sched.sleep(delay)
        if not os.path.isfile(wav_path):
            raise RuntimeError("audio file is gone")
        name = read_take_name(wav_path)
        roll = voice.world.sched.choose(10, "stt_result")
        if roll == 0:
            raise RuntimeError("stt failed")
        if roll in (1, 2):
            return ""
        letter = voice.take_letters[wav_path]
        voice.transcribed[letter].append(name)
        voice.transcribed_when[letter].append(voice.world.sched.now)
        return name

    def fake_which(name: str) -> str | None:
        if name in {"mpv", "ffplay", "paplay", "aplay", "play", "piper", "espeak", "espeak-ng", "spd-say"}:
            return f"/usr/bin/{name}"
        return None

    orig_make_temp = audio_recorder.make_temp_wav_path

    def fake_make_temp() -> str:
        path = orig_make_temp()
        voice_box[0].temp_wavs.add(path)
        return path

    orig_take_wav = audio_recorder.AudioRecorder._take_new_temp_wav

    def fake_take_wav(self: Any, epoch: int) -> str | None:
        path = orig_take_wav(self, epoch)
        if path is None:
            return None
        voice: VoiceWorld = voice_box[0]
        for chat in voice.world.chats.values():
            if chat.listener is not None and chat.listener.audio_recorder is self:
                voice.take_letters[path] = chat.letter
                break
        return path

    orig_speech_temp = tts_service._new_speech_temp

    def fake_speech_temp(suffix: str, cancel: Any) -> str | None:
        path = orig_speech_temp(suffix, cancel)
        if path is not None:
            voice_box[0].temp_wavs.add(path)
        return path

    orig_start = ManagedSubprocess.start

    def fake_ms_start(self: ManagedSubprocess) -> None:
        if not self._raw_spawn:
            orig_start(self)
            return
        holder: list[str | None] = [None]
        proc = FakePopen(list(self._cmd_line), voice_box[0], stdin_text_holder=holder)
        self._proc = proc

    native = {"local": False, "endpoint": False, "native": True, "refused": True, "unknown": None}[mode]
    local = mode == "local"
    patches = [
        patch.object(audio_recorder, "resolve_recording_python", fake_resolve),
        patch.object(audio_recorder, "make_temp_wav_path", fake_make_temp),
        patch.object(audio_recorder.AudioRecorder, "_take_new_temp_wav", fake_take_wav),
        patch.object(audio_recorder, "spawn_recording_process", fake_spawn),
        patch.object(tts_service, "_new_speech_temp", fake_speech_temp),
        patch.object(stt_service, "transcribe", fake_transcribe),
        patch.object(stt_service, "uses_local_stt", lambda: local),
        patch.object(stt_service, "status_for_transcription", lambda: "Transcribing"),
        patch("plugin.framework.client.model_fetcher.has_native_audio", lambda *a, **k: native),
        patch("plugin.framework.client.model_fetcher.get_stt_model", lambda: "stt-sim"),
        # Native-audio fallback reads get_stt_model from tool_loop's import binding.
        patch("plugin.chatbot.tool_loop.get_stt_model", lambda: "stt-sim"),
        # A real write of audio_support_map emits config:changed on the first
        # native-audio turn and is a no-op on the next run of the same seed.
        patch("plugin.chatbot.tool_loop.set_native_audio_support", lambda *a, **k: None),
        patch("plugin.chatbot.tool_loop_actions.set_native_audio_support", lambda *a, **k: None),
        patch("plugin.chatbot.panel_voice.get_config", lambda key: _voice_config(key, mode)),
        patch("plugin.chatbot.panel_voice.fill_api_key", lambda cfg, cancel=None: cfg.setdefault("api_key", "k")),
        patch.object(tts_service.shutil, "which", fake_which),
        patch.object(tts_service, "configured_venv_python", lambda: "/fake/venv/bin/python"),
        patch.object(tts_service, "resolve_piper_model_file", lambda *a, **k: voice_box[0].piper_model),
        patch.object(tts_service, "wrap_command_for_sandbox", lambda cmd, **k: list(cmd)),
        patch.object(ManagedSubprocess, "start", fake_ms_start),
        patch(
            "plugin.writer.locale.grammar_proofread_text.split_into_sentences",
            lambda ctx, locale_key, text: [(0, part.strip()) for part in text.replace("?", ".").replace("!", ".").split(".") if part.strip()],
        ),
        patch(
            "plugin.writer.locale.grammar_proofread_text.merge_dialogue_sentences",
            lambda pairs: pairs,
        ),
    ]
    return patches


def _voice_config(key: str, mode: str) -> Any:
    table = {
        "audio.tts_enabled": True,
        "audio.stt_provider": "local" if mode == "local" else "endpoint",
        "endpoint": "http://sim.invalid",
    }
    if key in table:
        return table[key]
    full = _config_table(False, recorder=True)
    if key not in full:
        raise KeyError(f"voice sim has no fake for config key {key!r}")
    return full[key]


def _stored_has_sound(chat: Chat) -> bool:
    for msg in chat.session.messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "input_audio" for p in content):
            return True
    return False


def _places_for_word(chat: Chat, word: str) -> list[str]:
    places: list[str] = []
    ask = chat.query.getText()
    if word in ask:
        places.append("ask")
    for msg in chat.session.messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        text = content if isinstance(content, str) else ""
        if isinstance(content, list):
            text = " ".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in content)
        if word in str(text):
            places.append("question")
    return places


def _stopped_during_refused_stt(chat: Chat, name: str) -> bool:
    voice: VoiceWorld = chat.world.voice
    send_ids = voice.take_sends.get(name, set())
    for send in chat.sends:
        if send.send_id in send_ids and send.stopped_at is not None:
            return True
    return False


def check_voice_world(chat_world: ChatWorld) -> None:
    """Voice checks plus the quiet-state checks of the chat orders."""
    voice: VoiceWorld = chat_world.voice

    def fail(msg: str) -> None:
        raise AssertionError(f"{msg}\n{chat_world.diagnostics()}")

    check_quiet_world(chat_world, fail)

    if tts_service.is_speaking() or any(proc.poll() is None for proc in voice.speech_procs):
        fail("speech still running at the end")
    if voice.live_mics:
        fail("microphone still on at the end")

    for path in sorted(voice.temp_wavs | set(voice.takes)):
        if os.path.isfile(path):
            fail(f"temp wav left behind: {path}")
    if voice.piper_model and os.path.isfile(voice.piper_model):
        try:
            os.remove(voice.piper_model)
        except OSError:
            pass

    for names in voice.request_audio:
        if len(names) != 1:
            fail(f"request held recordings {names!r}")
    for name, send_ids in voice.take_sends.items():
        if len(send_ids) > 1:
            fail(f"take {name!r} went out with send ids {sorted(send_ids)!r}")

    for chat in chat_world.chats.values():
        if chat.closed:
            continue
        listener = chat.listener
        assert listener is not None
        send_label = listener.send_control.getModel().Label
        ask = chat.query.getText().strip()
        if ask:
            if send_label != "Send":
                fail(f"chat {chat.letter} button says {send_label!r} over Ask text {ask!r}")
        elif send_label != "Record":
            fail(f"chat {chat.letter} button says {send_label!r} over an empty Ask box")
        if _stored_has_sound(chat):
            fail(f"chat {chat.letter} stored a question that holds sound")
        for word in voice.typed[chat.letter]:
            places = _places_for_word(chat, word)
            if len(places) != 1:
                fail(f"typed word {word!r} is in {places!r}")
        ask = chat.query.getText()
        stored_user = []
        for msg in chat.session.messages:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content")
            text = content if isinstance(content, str) else ""
            if isinstance(content, list):
                text = " ".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in content)
            stored_user.append(str(text))
        stored = "\n".join(stored_user)
        cleared_at = voice.cleared_at.get(chat.letter)
        for name, when in zip(voice.transcribed[chat.letter], voice.transcribed_when[chat.letter]):
            if cleared_at is not None and when <= cleared_at:
                continue
            in_ask = name in ask
            in_q = name in stored
            places = int(in_ask) + int(in_q)
            if places == 0 and _stopped_during_refused_stt(chat, name):
                # Stop during transcription after a refused recording drops the words.
                continue
            if places != 1:
                fail(f"transcribed take {name!r} is in {places} place(s)")


def run_voice_order(run: OrderRun, scenario: str, *, line_trace: bool | None = None, early_jump: float = 0.0) -> list[tuple[float, str, str]]:
    """Run one voice scenario for *run.seed* and check the quiet state."""
    mode = VOICE_SCENARIOS[scenario]
    if mode == "mix":
        mode = ("local", "endpoint", "native", "refused", "unknown")[run.seed % 5]
    spec = _voice_spec(scenario)
    patches = _voice_patches(mode)

    def after_patch(chat_world: ChatWorld, sched: Scheduler) -> None:
        _install_voice(chat_world, sched, mode)

    orig_lock = tts_service._speech_lock
    orig_procs = tts_service._procs
    orig_active = tts_service._speech_active
    orig_current = tts_service._current
    try:
        with world(
            run.seed,
            run,
            scenario=scenario,
            spec=spec,
            line_trace=line_trace,
            early_jump=early_jump,
            extra_modules=_PATCH_MODULES,
            # Odd seeds switch threads between the lines of these files too,
            # so orders interleave inside the recorder, the voice controller
            # and the speech queue, not only in the chat pipeline.
            extra_line_files=(
                os.path.realpath(audio_recorder.__file__),
                os.path.realpath(panel_voice.__file__),
                os.path.realpath(tts_service.__file__),
            ),
            extra_patches=patches,
            after_patch=after_patch,
            before_drive=_after_build,
        ) as chat_world:
            check_voice_world(chat_world)
            return list(chat_world.sched.trace)
    finally:
        tts_service._speech_lock = orig_lock
        tts_service._procs = orig_procs
        tts_service._speech_active = orig_active
        tts_service._current = orig_current
        voice = _ACTIVE[0]
        if voice is not None:
            if voice.piper_model and os.path.isfile(voice.piper_model):
                try:
                    os.remove(voice.piper_model)
                except OSError:
                    pass
            # The end check has already reported a file the product left behind.
            for path in voice.temp_wavs | set(voice.takes):
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        _ACTIVE[0] = None


def run_voice_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    """Run *orders* of one voice scenario. Replay points at test_chat_mode_orders."""
    run_orders(
        lambda run: run_voice_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/chatbot/test_chat_mode_orders.py::test_{scenario}_orders",
        skip=lambda seed, scenario=scenario: voice_seed_skipped(scenario, seed),
    )
