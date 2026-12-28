from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable, NamedTuple

from plugin.chatbot.record_gesture import (
    EMPTY_TAKES_EXIT,
    RECORD_HOLD_MS,
    STICKY_TTS_POLL_MS,
    exit_sticky,
    gesture_hold_elapsed,
    hands_free_silence_text,
    hands_free_status_text,
)
from plugin.chatbot.dialogs import set_model_enabled
from plugin.chatbot.history_db import AUDIO_ATTACHED_PLACEHOLDER
from plugin.chatbot.send_state import SendEvent, SendEventKind, StartSendEffect, spawn_scope
from plugin.framework.async_stream import clear_drain_capture, defer_until_drain_done
from plugin.framework.blocking_wait import run_blocking_in_thread
from plugin.framework.config import fill_api_key, get_api_config, get_current_endpoint, get_config
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.errors import NetworkError, best_effort
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import is_cancelled, send_scope
from plugin.framework.worker_pool import run_in_background
from plugin.chatbot.tool_loop_actions import (
    assign_send_outcome,
    clear_pending_audio_wav,
    send_outcome_is_stopped,
    send_outcome_terminal_display,
    session_for_turn,
    current_turn,
    STOP_LINE,
)

log = logging.getLogger(__name__)


def stop_tts() -> None:
    """Stop active speech synthesis, logging errors at debug level."""
    try:
        # Lazy: heavy/optional TTS backend.
        from plugin.audio.tts_service import stop_speech

        stop_speech()
    except Exception:
        log.debug("stop_speech failed", exc_info=True)


def is_tts_speaking() -> bool:
    """Return True when TTS speech synthesis or playback is active."""
    # Lazy: heavy/optional TTS backend.
    from plugin.audio.tts_service import is_speaking

    return bool(is_speaking())


def stop_playback_if_speaking(host: Any) -> bool:
    """Stop speech if it is playing. True means this click is used up.

    During a take, leave hands-free and Stop as they are. For a busy send
    this returns False after stopping speech, so the caller also cancels
    the send.
    """
    if is_tts_speaking():
        stop_tts()
        # A take still needs Stop, and the ActionEvent owns the step-down.
        # Exiting hands-free here would make one click both stop speech and
        # leave sticky.
        if host.sidebar_state.send.is_recording:
            return True
        if not host._send_busy:
            # Playback-only Stop does not dispatch STOP_CLICKED. Still leave
            # hands-free, or the TTS poll would arm the mic again.
            host._voice.speaking = False
            host._voice.exit_hands_free_record()
            set_model_enabled(host.stop_control, False, "disable stop on speech stopped")
            return True
    return False


class _CancellableWaiter:
    def __init__(self) -> None:
        self._event: threading.Event | None = None

    def cancel(self) -> None:
        if self._event is not None:
            self._event.set()
            self._event = None

    def wait_and_post(
        self,
        delay_ms: int,
        executor: Any,
        callback: Callable[[], None],
        name: str,
    ) -> None:
        self.cancel()
        ev = threading.Event()
        self._event = ev
        delay_s = delay_ms / 1000.0

        def _fire() -> None:
            if ev is self._event:
                callback()

        def _worker() -> None:
            if not ev.wait(delay_s):
                try:
                    executor.post(_fire)
                except Exception:
                    log.debug("%s post failed", name, exc_info=True)

        run_in_background(_worker, name=name, dedicated=True)


def join_voice_text(a: str, b: str) -> str:
    """Combine two Ask fragments with a newline. Empty sides drop out."""
    if a and b:
        return (a + "\n" + b).strip()
    return a or b


class _SttEligibility(NamedTuple):
    needs_stt: bool
    local_stt: bool
    stt_model: str
    current_model: str

    @property
    def ready(self) -> bool:
        """True when STT is needed and a backend (local Whisper or endpoint STT model) is configured."""
        return self.needs_stt and bool(self.local_stt or self.stt_model)


def _check_stt_eligibility() -> _SttEligibility:
    """Decide whether a voice take needs STT and which backend handles it.

    Local Whisper is the user's STT choice: transcribe in the venv and
    send text, including when the chat model could take input_audio.
    Endpoint STT still waits until the chat model cannot take audio.
    """
    # Lazy: heavy/optional STT backend.
    from plugin.audio.stt_service import uses_local_stt
    from plugin.framework.client.model_fetcher import (
        get_stt_model,
        get_text_model,
        has_native_audio,
    )

    local_stt = uses_local_stt()
    current_model = get_text_model()
    needs_stt = local_stt or has_native_audio(current_model, get_current_endpoint()) is False
    stt_model = get_stt_model() if needs_stt else ""
    return _SttEligibility(
        needs_stt=needs_stt,
        local_stt=local_stt,
        stt_model=stt_model,
        current_model=current_model,
    )


def format_transcription_error(err: Exception) -> str:
    """Format the sidebar banner for a failed transcription."""
    return _("[Transcription error: {0}]").format(str(err))


class PanelVoiceController:
    """Voice controller for STT, TTS, and recording gestures."""

    _panel: Any
    _sticky_restart_pending: bool
    _empty_take_count: int
    _speech_gen: int
    speaking: bool

    def __init__(self, panel: Any) -> None:
        self._panel = panel
        self._sticky_restart_pending = False
        # Empty transcripts in a row while sticky (EMPTY_TAKES_EXIT ends the loop).
        self._empty_take_count = 0
        self._hold_waiter: _CancellableWaiter = _CancellableWaiter()
        self._sticky_waiter: _CancellableWaiter = _CancellableWaiter()
        # Latest speak_reply generation. A cut-off utterance still posts
        # on_complete; only the current generation may grey Stop.
        self._speech_gen = 0
        self.speaking = False

    def note_send_completed(self, was_busy: bool) -> None:
        # Flag only. The drain flushes after speak_text_async so a voice reply
        # is already speaking (or known idle) before we touch the mic.
        if was_busy and self._panel._record_gesture.sticky:
            self._sticky_restart_pending = True

    def note_empty_take(self) -> bool:
        if self._panel._record_gesture.sticky:
            self._empty_take_count += 1
            # End hands-free after EMPTY_TAKES_EXIT empty
            # takes in a row. An empty take finishes as
            # Stopped, not Error, so sticky re-arms Record
            # and noise that trips silence auto-stop loops
            # empty takes forever.
            if self._empty_take_count >= EMPTY_TAKES_EXIT:
                log.info("Hands-free off after %d empty takes", self._empty_take_count)
                self.exit_hands_free_record()
                return True
        return False

    def kill_inflight_stt(self) -> None:
        """Kill the local Whisper child when the sidebar is disposed.

        Stop does not call this: STT runs to completion and ``_do_send`` puts the
        transcript in the Ask box instead of sending it.
        """
        kill = self._panel._stt_kill
        if not kill:
            return
        try:
            kill()
        except Exception:
            log.debug("STT kill failed", exc_info=True)

    def exit_hands_free_record(self) -> None:
        """Drop sticky so the next reply does not arm Record again."""
        self._hold_waiter.cancel()
        self._sticky_waiter.cancel()
        was_sticky = self._panel._record_gesture.sticky
        self._panel._record_gesture = exit_sticky(self._panel._record_gesture)
        self._sticky_restart_pending = False
        self._empty_take_count = 0
        if was_sticky:
            log.info("Hands-free record cleared")

    def stop_during_take(self) -> bool:
        """Stop while a take is recording. True when this click was handled.

        One step down per click. Stop disabled during every take leaves a
        hands-free loop (a take between turns) with no exit short of Clear
        (which wipes the chat) or closing the sidebar. Stop Rec cannot be
        the exit: it is the send, and loud rooms need it when silence never
        fires. A locked take becomes a one-shot take that keeps recording
        (Stop Rec or silence sends it, nothing re-arms); Stop on a one-shot
        take cancels it without sending.
        """
        if not self._panel.sidebar_state.send.is_recording:
            return False
        if self._panel._record_gesture.sticky:
            self.exit_hands_free_record()
            self._panel._set_status(_("Hands-free off"))
        else:
            log.info("Stop during take: recording cancelled")
            self._panel.dispatch(SendEvent(SendEventKind.CANCEL_REC_CLICKED))
        return True

    def apply_record_gesture(self, step: Any) -> None:
        was_sticky = self._panel._record_gesture.sticky
        self._panel._record_gesture = step.gesture
        if step.gesture.sticky and not was_sticky:
            log.info("Hands-free record armed")
        if step.cancel_timer:
            self._hold_waiter.cancel()
        if step.start_timer:
            self._hold_waiter.wait_and_post(
                RECORD_HOLD_MS,
                self._panel.queue_executor,
                self._on_record_hold_elapsed,
                "record-hold",
            )
        if step.dispatch_record:
            stop_tts()
            self._panel.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))

    def _panel_gone(self) -> bool:
        return bool(self._panel._panel_teardown or self._panel.ctx is None)

    def _on_record_hold_elapsed(self) -> None:
        if self._panel_gone():
            return
        self.apply_record_gesture(gesture_hold_elapsed(self._panel._record_gesture))

    def release_open_microphone(self) -> None:
        """Stop capture and leave the Stop Rec label.

        Clear and sidebar close must stop the mic, not only
        exit_hands_free_record. Leaving AudioRecorder running keeps the
        take: recording is not is_busy, so STOP_CLICKED does not apply, and
        the next click sends it. ERROR_OCCURRED clears is_recording without
        starting a send.
        """
        recorder = self._panel.audio_recorder
        if recorder is not None:
            try:
                recorder.cleanup()
            except Exception:
                log.debug("audio recorder cleanup failed", exc_info=True)
        if self._panel.sidebar_state.send.is_recording:
            try:
                self._panel.dispatch(SendEvent(SendEventKind.ERROR_OCCURRED))
            except Exception:
                log.debug("leave Stop Rec on teardown failed", exc_info=True)

    def flush_sticky_restart(self) -> None:
        """Arm Record again if this completed turn left sticky on."""
        pending = self._sticky_restart_pending
        self._sticky_restart_pending = False
        if not pending or not self._panel._record_gesture.sticky:
            return
        self._begin_sticky_rerecord()

    def _begin_sticky_rerecord(self) -> None:
        if self._panel_gone():
            return
        send = self._panel.sidebar_state.send
        if send.is_busy or send.is_recording or not send.audio_supported:
            return
        speaking = False
        try:
            speaking = is_tts_speaking()
        except Exception:
            log.debug("hands-free re-record: is_speaking failed", exc_info=True)
        if speaking:
            log.debug("Hands-free record waiting for TTS")
            self._sticky_waiter.wait_and_post(
                STICKY_TTS_POLL_MS,
                self._panel.queue_executor,
                self._poll_sticky_rerecord,
                "sticky-rerecord",
            )
        else:
            log.info("Hands-free record restarting")
            self._panel.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))

    def _poll_sticky_rerecord(self) -> None:
        if self._panel_gone():
            return
        if not self._panel._record_gesture.sticky:
            return
        self._begin_sticky_rerecord()

    def on_audio_auto_stop(self) -> None:
        """Capture ended on its own (silence, duration cap, or mic disconnect); stop + send."""
        # A post can already be queued when disposing clears the recorder hooks.
        if self._panel_gone():
            return
        if not self._panel.sidebar_state.send.is_recording:
            log.info("audio auto-stop ignored (not recording)")
            return
        log.info("Audio capture ended automatically — treating as Stop Rec")
        self._panel.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))

    def on_capture_stopped(self, path: str | None) -> None:
        """Handle completion of background stop reap and WAV commit."""
        if self._panel_gone():
            if path:
                best_effort(lambda: os.remove(path), "delete abandoned capture wav")
            return
        self._panel._wait_for_take = False
        self._panel.audio_wav_path = path

        # Neither branch below runs a send drain, so nothing else clears the
        # scope StartSendEffect armed. Clear it before _close_turn_ui so the
        # peer kick in that function sees is_busy() as False.
        if path is None:
            # Init-time Stop Rec (or failed capture) with no audio: end turn quietly.
            clear_pending_audio_wav(self._panel)
            assign_send_outcome(self._panel, "stopped")
            self._panel._send_cancellation = None
            self._panel._close_turn_ui(speak=False)
            return

        if self._panel.stop_requested:
            assign_send_outcome(self._panel, "stopped")
            try:
                self._reap_stopped_take_into_ask()
            finally:
                clear_pending_audio_wav(self._panel)
                self._panel._send_cancellation = None
                self._panel._close_turn_ui(speak=False)
            return

        self._panel._interpret_effect(StartSendEffect())

    def on_audio_recorder_error(self, msg: str) -> None:
        """Child error after ready, on the UI thread.

        The stdout monitor only posts here. The recorder event is applied here
        on the UI thread; applied on the monitor thread it raises out of
        ReportErrorEffect and the button stays on Stop Rec. ERROR_OCCURRED
        drops the recording label.
        """
        # A post can already be queued when disposing clears the recorder hooks.
        if self._panel_gone():
            return
        recorder = self._panel.audio_recorder
        if recorder is not None:
            recorder.apply_recording_error(msg)

        # Recorder errors dispatch only while is_recording; do not clear is_busy during a text send drain.
        if not self._panel.sidebar_state.send.is_recording:
            log.warning("audio recorder error while not recording: %s", msg)
            return

        self._panel._start_local_error_turn("\n[Audio error: %s]\n" % msg)
        self._panel.dispatch(SendEvent(SendEventKind.ERROR_OCCURRED))

    def on_audio_silence_progress(self, silence_ms: int) -> None:
        if self._panel_gone():
            return
        if self._panel.sidebar_state.send.is_recording:
            if self._panel._record_gesture.sticky:
                self._panel._set_status(hands_free_silence_text(silence_ms))
            else:
                self._panel._set_status(_("Recording audio… (%d ms silence)") % silence_ms)

    def _cleanup_stt(self, wav_path: str) -> None:
        self._panel._stt_inflight = False
        self._panel._stt_kill = None
        best_effort(lambda: os.remove(wav_path), "cleanup audio wav")
        self._panel.audio_wav_path = None

    def _prepare_stt(
        self, wav_path: str, stt_model: str
    ) -> tuple[Any, Callable[[], str]] | None:
        """Prepare STT client/status and return ``(cancel_scope, _call)`` or ``None``."""
        # Lazy: heavy/optional STT backend.
        from plugin.audio.stt_service import (
            status_for_transcription,
            terminate_stt_process,
            transcribe,
            uses_local_stt,
        )

        # getattr: a duck-typed host (the smol _do_send double) has no field
        # until this call sets it. Missing means nothing is in flight.
        if getattr(self._panel, "_stt_inflight", False):
            log.info("Ignoring re-entrant STT; the in-flight transcription keeps the first Stop")
            return None

        self._panel._stt_inflight = True
        try:
            # Worker closes over this scope; the drain clears host._send_cancellation.
            cancel_scope = spawn_scope(self._panel)
            if is_cancelled(cancel_scope):
                assign_send_outcome(self._panel, "stopped")
                self._cleanup_stt(wav_path)
                return None

            if uses_local_stt():
                client = None
            else:
                # Always create a fresh client to avoid reusing previous STT endpoint/key;
                # omit the key here so a locked keyring does not block the UI thread.
                api_config = get_api_config(with_api_key=False)
                client = LlmClient(
                    api_config,
                    self._panel.ctx,
                    cancel=cancel_scope,
                    register_with_send=False,
                )
                if not is_cancelled(cancel_scope):
                    client.clear_stop()

            transcribing = status_for_transcription()
            self._panel._set_status(transcribing)
            self._panel._append_response("\n[" + transcribing + "]\n")

            def on_status(message: str) -> None:
                # Whisper download status must post to the UI thread via main.post.
                main.post(self._panel._set_status, message)

            def _on_spawn(managed: Any) -> None:
                def _kill() -> None:
                    terminate_stt_process(managed)

                # Sidebar teardown (kill_inflight_stt) calls this. Stop does
                # not: the transcript is kept for the Ask box.
                self._panel._stt_kill = _kill

            def _call() -> str:
                if client is not None:
                    # Read the key on this transcription worker so a locked keyring
                    # prompt does not block the UI thread; a locked key surfaces as
                    # a transcription error.
                    fill_api_key(client.config)
                return transcribe(
                    wav_path,
                    client=client,
                    model=stt_model,
                    on_status=on_status,
                    on_spawn=_on_spawn,
                )

            return cancel_scope, _call
        except BaseException:
            self._cleanup_stt(wav_path)
            raise

    def transcribe_audio(self, wav_path: str, stt_model: str) -> str:
        """Transcribe audio synchronously using event pumping on the main thread.

        The send-scoped checker is taken via ``spawn_scope(self._panel)`` on this
        thread before blocking work, and the
        checker is read once more after the transcript returns. Without
        that checker, ``run_blocking_in_thread`` pumps the UI, so Stop can
        cancel the send scope and a nested send can replace
        the panel's cancellation field, while Whisper's ``subprocess.run`` still
        waits out 900s and the transcript is posted anyway. Stop does
        not kill local Whisper or close the endpoint socket: transcription
        finishes and ``_do_send`` puts the words back in the Ask box instead
        of sending them (see the StopSendEffect invariant in ``panel``).
        Only sidebar teardown kills the child, through ``_stt_kill``. A
        re-entrant call returns without deleting the first WAV or clearing
        the first client's stop latch. The STT client is not registered with
        the send scope for the same reason.
        """
        prepared = self._prepare_stt(wav_path, stt_model)
        if prepared is None:
            return ""
        cancel_scope, _call = prepared
        try:
            try:
                # Runs to the end: Stop keeps the transcript.
                transcript_text = run_blocking_in_thread(self._panel.ctx, _call)
            except Exception as e:
                log.exception("Transcription error in transcribe_audio")
                self._panel._append_response("\n%s\n" % format_transcription_error(e))
                raise
            if is_cancelled(cancel_scope):
                log.info("Speech-to-text finished after Stop; preserving transcript for query box")
                assign_send_outcome(self._panel, "stopped")
            return transcript_text
        finally:
            self._cleanup_stt(wav_path)

    def _apply_stt_transcript(self, transcript: str, query_text: str) -> tuple[str, bool]:
        """Join the pre-record Ask text with the transcript. Leave the live Ask box alone.

        Send emptied Ask before transcription, so anything now in the box is
        the next draft and is not part of this voice question.
        """
        if send_outcome_is_stopped(self._panel):
            # Do not auto-send late transcript into the new typed turn.
            # Put it back in Ask so it is not silently lost.
            self._put_stopped_transcript_in_ask(transcript, query_text)
            return query_text, True

        if transcript:
            self._empty_take_count = 0
            query_text = join_voice_text(query_text, transcript)

        # WAV is deleted in transcribe_audio finally. Empty STT must not
        # fall through into a chat POST with a blank user message.
        if not query_text.strip():
            self._panel._append_response("\n" + _("[No speech detected.]") + "\n")
            assign_send_outcome(self._panel, "stopped")
            if self.note_empty_take():
                self._panel._append_response(_("[Hands-free off: no speech heard.]") + "\n")
            return query_text, True
        return query_text, False

    def _record_stt_error(self, e: Exception, query_text: str, *, append_ui: bool) -> None:
        if append_ui:
            self._panel._append_response("\n%s\n" % format_transcription_error(e))
        if isinstance(e, NetworkError):
            log.exception("NetworkError during STT fallback")
        else:
            log.exception("Error during STT fallback")
        assign_send_outcome(self._panel, "error")
        self._panel._restore_query_text(query_text)

    def start_stt_worker(
        self,
        wav_path: str,
        stt_model: str,
        on_done: Callable[[Any, str, Exception | None], None],
    ) -> bool:
        """Run STT on a worker thread and invoke *on_done* on the main thread after cleanup.

        Returns False without starting a worker if STT is already in flight or
        the send scope is already cancelled. Cleanup runs on the main thread
        before *on_done*, via an unscoped post so Stop's ``cancel_pending_work``
        cannot drop WAV or ``_stt_inflight`` cleanup; ``on_done`` runs inside
        ``send_scope(cancel_scope)`` because it is still a callback of this
        send. ``on_done`` always runs,
        including after Stop or teardown; callers decide whether the result
        still applies. ``_finish`` clears the drain capture slot first (see
        the comment there). After ``on_done``, ``_finish`` runs any turn close
        that a drain parked while STT was in flight.
        """
        prepared = self._prepare_stt(wav_path, stt_model)
        if prepared is None:
            return False
        cancel_scope, _call = prepared

        def _finish(transcript: str, err: Exception | None) -> None:
            # Forget the drain in the capture slot so defer_until_drain_done
            # below (and in on_done) attaches only to a drain started during
            # this callback. With another document streaming, the parked turn
            # close would otherwise wait on that stream, and this sidebar would
            # stay on "Stopping…" and refuse Send and Record until the other
            # document finishes.
            clear_drain_capture()
            self._cleanup_stt(wav_path)
            try:
                # The post is unscoped so Stop cannot drop cleanup, but on_done
                # continues this send and must run under its scope.
                with send_scope(cancel_scope):
                    on_done(cancel_scope, transcript, err)
            finally:
                close = self._panel._stt_pending_close
                if close is not None:
                    self._panel._stt_pending_close = None
                    defer_until_drain_done(lambda: close(None))

        def _worker() -> None:
            transcript = ""
            err: Exception | None = None
            try:
                transcript = _call()
            except Exception as exc:
                err = exc
            self._panel.queue_executor.post(
                lambda: _finish(transcript, err),
                bound_scope=None,
                force_queue=True,
            )

        try:
            run_in_background(_worker, name="stt-transcribe", dedicated=True)
        except BaseException:
            self._cleanup_stt(wav_path)
            raise
        return True

    def try_start_async_stt(self, query_text: str, *, on_resolved: Callable[[str], None]) -> bool:
        """Start STT off the UI thread when AsyncCallback is available so SolarMutex is not held.

        Returns True when STT was started asynchronously (caller should exit and
        let ``on_resolved`` continue the turn when STT completes).
        """
        qe = self._panel.queue_executor
        if qe is None or not qe.is_marshal_ready():
            return False
        wav_path = self._panel.audio_wav_path
        if not wav_path:
            return False

        eligibility = _check_stt_eligibility()
        if not eligibility.ready:
            return False

        def _finish_on_main(cancel_scope: Any, transcript: str, err: Exception | None) -> None:
            close_drain = self._panel._stt_pending_close
            self._panel._stt_pending_close = None
            self._panel._stt_defer_close = False
            exit_err: BaseException | None = None
            resolved_query = query_text
            try:
                if self._panel._panel_teardown:
                    return
                if err is not None:
                    self._record_stt_error(err, query_text, append_ui=True)
                    return
                if is_cancelled(cancel_scope):
                    log.info("Speech-to-text finished after Stop; preserving transcript for query box")
                    assign_send_outcome(self._panel, "stopped")
                new_query, should_exit = self._apply_stt_transcript(transcript, query_text)
                if should_exit:
                    return
                resolved_query = new_query
                on_resolved(new_query)
            except BaseException as exc:
                exit_err = exc

                turn = current_turn(self._panel)
                if turn is None or not turn.stored_user_row():
                    self._panel._restore_query_text(resolved_query)
                log.exception("Async STT continuation unhandled exception")
            finally:
                if close_drain is not None:
                    defer_until_drain_done(lambda: close_drain(exit_err))

        if not self.start_stt_worker(wav_path, eligibility.stt_model, _finish_on_main):
            return False
        self._panel._stt_defer_close = True
        return True

    def _put_stopped_transcript_in_ask(self, transcript: str, query_text: str) -> None:
        """Put a finished transcript in Ask when the send was stopped (not auto-send)."""
        self._panel._restore_query_text(join_voice_text(query_text, transcript))
        self._panel.sync_has_text_from_query()

    def _reap_stopped_take_into_ask(self) -> None:
        """Transcribe the committed WAV into Ask when Stop finished during stop reap."""
        from plugin.audio.stt_service import uses_local_stt
        from plugin.framework.client.model_fetcher import get_stt_model

        local_stt = uses_local_stt()
        stt_model = get_stt_model()
        if not (local_stt or stt_model) or not self._panel.audio_wav_path:
            return

        try:
            transcript = self.transcribe_audio(self._panel.audio_wav_path, stt_model)
            if transcript:
                # Ask was never emptied on this path. Read it after transcription
                # so typing during that wait stays, then append the transcript.
                self._panel._append_query_text(transcript)
                self._panel.sync_has_text_from_query()
        except Exception as exc:
            log.debug("Transcription failed on stop during reap: %s", exc)

    def resolve_voice_query(self, query_text: str) -> tuple[str, bool]:
        """Resolve query from audio_wav_path via STT fallback if needed.

        Returns (query_text, should_exit_send).
        """
        if not self._panel.audio_wav_path:
            return query_text, False

        eligibility = _check_stt_eligibility()
        if eligibility.needs_stt:
            if eligibility.ready:
                if eligibility.local_stt:
                    log.info("_do_send: local Whisper STT (chat model %s)", eligibility.current_model)
                else:
                    log.warning(
                        "_do_send: model %s has no native audio, using stt fallback %s",
                        eligibility.current_model,
                        eligibility.stt_model,
                    )
                try:
                    transcript = self.transcribe_audio(self._panel.audio_wav_path, eligibility.stt_model)
                except Exception as e:
                    self._record_stt_error(e, query_text, append_ui=False)
                    return query_text, True

                return self._apply_stt_transcript(transcript, query_text)
            else:
                err_msg = _(
                    "[Model {0} does not support native audio. Please select an STT Model in Settings.]"
                ).format(eligibility.current_model)
                self._panel._append_response("\n%s\n" % err_msg)
                assign_send_outcome(self._panel, "error")
                self._panel._set_status(_("Error"))
                self._panel._restore_query_text(query_text)
                return query_text, True
        else:
            log.debug("_do_send: model %s supports native audio, proceeding", eligibility.current_model)
            if send_outcome_is_stopped(self._panel):
                self._panel._restore_query_text(query_text)
                return query_text, True

        return query_text, False

    def speak_reply(self) -> None:
        """Optional TTS after send completion; toggles Stop while speech runs."""
        if self._panel._panel_teardown:
            return
        terminal = send_outcome_terminal_display(self._panel)
        if terminal:
            self._panel._set_status(_(terminal))
        try:
            # Speak from session_for_turn(self._panel) (valid until drop_turn) when TTS is enabled and
            # terminal status is not Stopped. An alive-turn check fails here: the tool-loop finally
            # already ran abort_turn(self._panel).
            if get_config("audio.tts_enabled") and terminal != "Stopped":
                spoken = session_for_turn(self._panel)
                turn = current_turn(self._panel)
                if (
                    turn is not None
                    and spoken is turn.session
                    and spoken is not None
                    and spoken.messages
                ):
                    start_count = turn.send_start_msg_count
                    last_msg = spoken.messages[-1]
                    # Speak only when an assistant message exists and this send appended a new message.
                    # A whitespace-only query or a cancelled send otherwise replays the previous turn: the
                    # session's last message is still that reply.
                    has_new_assistant_msg = (
                        last_msg.get("role") == "assistant"
                        and bool(last_msg.get("content"))
                        and len(spoken.messages) > start_count
                    )
                    if has_new_assistant_msg:
                        content_to_speak = last_msg["content"].replace(STOP_LINE, "")
                        if content_to_speak.strip():
                            from plugin.audio.tts_service import speak_text_async

                            # Restore the send-complete status after download/fallback lines.
                            prior_status = terminal or "Ready"
                            self._speech_gen += 1
                            speech_gen = self._speech_gen

                            last_tts_status: str | None = None
                            tts_status_final = False

                            def _disable_stop() -> None:
                                if speech_gen != self._speech_gen:
                                    return
                                self.speaking = False
                                if self._panel_gone():
                                    return
                                if not self._panel._send_busy:
                                    # A take may still be recording (sticky restart or a manual take).
                                    # Ready would hide that status or "Hands-free off", so only restore it after.
                                    if self._panel.sidebar_state.send.is_recording:
                                        if self._panel._record_gesture.sticky:
                                            self._panel._set_status(hands_free_status_text())
                                    else:
                                        set_model_enabled(self._panel.stop_control, False, "disable stop after speech")
                                        # Restore only while this speech's last line is still showing
                                        # and was not marked final (e.g. no working speech program).
                                        # A failed send, Record error, or Clear may already have replaced it.
                                        if not tts_status_final and last_tts_status is not None and self._panel.status_control:
                                            if self._panel.status_control.getText() == last_tts_status:
                                                self._panel._set_status(_(prior_status))

                            def _apply_tts_status(message: str, is_final: bool = False) -> None:
                                nonlocal last_tts_status, tts_status_final
                                if self._panel_gone():
                                    return
                                if tts_status_final and not is_final:
                                    return
                                if is_final:
                                    tts_status_final = True
                                last_tts_status = message
                                self._panel._set_status(message)

                            def _post_tts_status(message: str, is_final: bool) -> None:
                                # Speech runs on a worker; the status control is a UNO widget.
                                try:
                                    self._panel.queue_executor.post(_apply_tts_status, message, is_final)
                                except Exception:
                                    log.debug("TTS status post failed", exc_info=True)

                            class _SidebarTtsStatus:
                                def __call__(self, message: str) -> None:
                                    _post_tts_status(message, False)

                                def final(self, message: str) -> None:
                                    _post_tts_status(message, True)

                            speak_text_async(
                                content_to_speak,
                                on_complete=lambda: self._panel.queue_executor.post(_disable_stop),
                                on_status=_SidebarTtsStatus(),
                                # Sentence breaks use BreakIterator on this UI
                                # thread. The audio worker only receives the list.
                                ctx=self._panel.ctx,
                            )
                            if is_tts_speaking():
                                self.speaking = True
                                set_model_enabled(self._panel.stop_control, True, "enable stop for speech")
        except Exception as e:
            log.debug("TTS playback trigger: %s", e)


def strip_audio_from_last_user_message(host: Any, *, speak: bool) -> None:
    """Remove input_audio parts from the last user row once per turn (deferred drain close)."""
    if not speak:
        return
    sess = session_for_turn(host) or host.session
    if sess and sess.messages:
        # Ensure in-memory audio is not resent on the next turn.
        # Iterate backwards to find the last user message.
        for msg in reversed(sess.messages):
            if msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, list) and any(c.get("type") == "input_audio" for c in content):
                    kept_parts = [c for c in content if c.get("type") != "input_audio"]
                    if kept_parts:
                        msg["content"] = kept_parts
                    else:
                        msg["content"] = AUDIO_ATTACHED_PLACEHOLDER
                break
