# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""RMS-based end-of-speech detection for sidebar microphone capture (venv and host paths)."""

from __future__ import annotations

import logging
import math
import struct
from collections import deque
from dataclasses import dataclass

from plugin.framework.deal_shim import deal

log = logging.getLogger(__name__)


def _deal_pcm_ok_pytest(pcm: object) -> bool:
    # No length cap: a mic buffer is larger than DEAL_MAX_ARGV bytes and the body walks every sample.
    # CrossHair swaps in a 32-byte cap (scripts/crosshair_domains.py).
    return isinstance(pcm, (bytes, bytearray))


_deal_pcm_ok = _deal_pcm_ok_pytest

# Algorithm tuning (not user config — adjust here if mic edge cases appear).
MIN_SPEECH_MS = 500
SPEECH_ONSET_MS = 200
MIN_SILENCE_FLOOR = 0.003
LOUD_ONSET_RMS = 0.03
SPEECH_HYSTERESIS_FACTOR = 1.8
PEAK_SILENCE_FACTOR = 1.5
NOISE_FLOOR_MULTIPLIER = 1.5
NOISE_EMA_TAU_SEC = 0.25
# Flat sub-loud energy of this length is room noise, not a held speech run.
# It stays under MIN_SPEECH_MS so the stretch cannot arm auto-stop by itself.
STEADY_NOISE_MS = 400
DEFAULT_SILENCE_STOP_MS = 3000

# Shared by venv capture and host capture.
SAMPLE_RATE = 16000
CHANNELS = 1
MAX_RECORDING_DURATION_SEC = 4 * 3600  # Cap recording at 4 hours to avoid runaway processes.

# Subprocess recording IPC protocol. The child writes one line-delimited JSON
# status frame per event on stdout, and the host sends one stop command on
# stdin; both processes import this module, so the spelling lives here once.
RECORDER_STATUS_READY = "ready"
RECORDER_STATUS_OK = "ok"
RECORDER_STATUS_ERROR = "error"
RECORDER_STATUS_AUTO_STOPPED = "auto_stopped"
RECORDER_STATUS_SILENCE_PROGRESS = "silence_progress"
RECORDER_COMMAND_STOP = "stop"
AUDIO_DISCONNECTED_ERROR = (
    "Audio capture stopped unexpectedly; the microphone may have been disconnected."
)


def has_enough_audio_to_keep(frames_written: int, sample_rate: int = SAMPLE_RATE) -> bool:
    """True when an early stream end has recorded enough audio to keep instead of failing.

    The WAV on disk is complete up to the moment the stream ended. This threshold
    counts all captured audio (including silence), not committed speech.
    """
    return frames_written * 1000 >= MIN_SPEECH_MS * sample_rate


@dataclass(frozen=True)
class SilenceDetectorConfig:
    """User-facing silence auto-stop (see chatbot.audio_silence_stop_ms in module.yaml)."""

    silence_stop_ms: int = DEFAULT_SILENCE_STOP_MS

    @property
    def enabled(self) -> bool:
        return self.silence_stop_ms > 0


@dataclass(frozen=True)
class SilenceDetectorResult:
    """One chunk's classification plus the running speech and silence counters."""

    rms: float
    is_speech: bool
    silence_ms: int
    speech_ms: int
    should_stop: bool
    heard_speech: bool


@deal.pre(lambda pcm: _deal_pcm_ok(pcm))
@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and 0.0 <= result[0] <= 1.0 and 0.0 <= result[1] <= 1.0)
def pcm_energy_int16(pcm: bytes) -> tuple[float, float]:
    """Return (RMS, peak) of 16-bit little-endian PCM, each normalized to 0.0–1.0."""
    # crosshair: off
    sample_count = len(pcm) // 2
    if sample_count == 0:
        return 0.0, 0.0
    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * 2])
    sum_sq = sum(sample * sample for sample in samples)
    peak = max(abs(sample) for sample in samples)
    rms = (sum_sq / sample_count) ** 0.5
    return min(1.0, rms / 32768.0), min(1.0, peak / 32768.0)


def load_silence_detector_config() -> SilenceDetectorConfig:
    """Build detector settings from writeragent.json. 0 = manual Stop Rec only."""
    # Lazy (boundary): the recorder child imports this module (venv/capture.py) and must not
    # load the host's plugin.framework.config; only the host calls this function.
    from plugin.framework.config import get_config

    try:
        stop_ms = max(0, int(get_config("chatbot.audio_silence_stop_ms")))
    except Exception:
        stop_ms = DEFAULT_SILENCE_STOP_MS
    if stop_ms == 0:
        log.info("audio VAD: auto-stop disabled (silence_stop_ms=0)")
    return SilenceDetectorConfig(silence_stop_ms=stop_ms)


class SilenceDetector:
    """Track consecutive silence after minimum speech; trigger auto-stop without STT."""

    _config: SilenceDetectorConfig
    _sample_rate: int
    _noise_ema: float | None
    _run_samples: int
    _run_committed: bool
    _speech_samples: int
    _silence_samples: int
    _last_reported_silence_ms: int
    _level_window: deque[tuple[int, float]]
    _level_samples: int

    def __init__(self, config: SilenceDetectorConfig, *, sample_rate: int = 16000) -> None:
        self._config = config
        self._sample_rate = sample_rate
        self._noise_ema = None
        self._run_samples = 0
        self._run_committed = False
        self._speech_samples = 0
        self._silence_samples = 0
        self._last_reported_silence_ms = -1
        self._level_window = deque()
        self._level_samples = 0

    @property
    def silence_ms(self) -> int:
        return self._silence_samples * 1000 // self._sample_rate

    @property
    def _speech_ms(self) -> int:
        return self._speech_samples * 1000 // self._sample_rate

    @property
    def _silence_threshold(self) -> float:
        if self._noise_ema is None:
            return MIN_SILENCE_FLOOR
        return max(MIN_SILENCE_FLOOR, self._noise_ema * NOISE_FLOOR_MULTIPLIER)

    @property
    def _speech_threshold(self) -> float:
        return self._silence_threshold * SPEECH_HYSTERESIS_FACTOR

    def _make_result(self, rms: float, is_speech: bool) -> SilenceDetectorResult:
        speech_ms = self._speech_ms
        silence_ms = self.silence_ms
        heard_speech = speech_ms >= MIN_SPEECH_MS
        return SilenceDetectorResult(
            rms=rms,
            is_speech=is_speech,
            silence_ms=silence_ms,
            speech_ms=speech_ms,
            should_stop=heard_speech and silence_ms >= self._config.silence_stop_ms,
            heard_speech=heard_speech,
        )

    def process_chunk(self, pcm: bytes) -> SilenceDetectorResult:
        # crosshair: off
        if not self._config.enabled or len(pcm) < 2:
            return self._make_result(0.0, False)
        sample_count = len(pcm) // 2

        rms, peak = pcm_energy_int16(pcm)
        self._push_level(sample_count, rms)

        # Speech is LOUD_ONSET_RMS, or energy above a floor learned from quieter
        # chunks; runs shorter than SPEECH_ONSET_MS do not count. The floor adapts
        # on every non-speech chunk; a floor fixed by the first chunk would
        # classify steady room noise (amplitude ~328) as speech and auto-stop
        # would never fire. A STEADY_NOISE_MS window of similar sub-loud RMS is ambient:
        # not speech, and the floor snaps to that window's minimum. A shorter
        # dip stays speech because the window still holds the louder audio.
        ambient_low = self._window_ambient()
        is_speech = self._is_speech(rms, peak, ambient_low)
        self._adapt_floor(rms, is_speech, sample_count, ambient_low)

        if is_speech:
            self._run_samples += sample_count
            if self._run_samples * 1000 >= SPEECH_ONSET_MS * self._sample_rate:
                if not self._run_committed:
                    self._speech_samples += self._run_samples
                    self._run_committed = True
                    self._last_reported_silence_ms = -1
                    log.info(
                        "audio VAD: speech started (rms=%.4f peak=%.4f silence_thr=%.4f speech_thr=%.4f)",
                        rms,
                        peak,
                        self._silence_threshold,
                        self._speech_threshold,
                    )
                else:
                    self._speech_samples += sample_count
                self._silence_samples = 0
        else:
            if self._run_committed:
                log.info(
                    "audio VAD: speech ended (speech_ms=%d rms=%.4f peak=%.4f)",
                    self._speech_ms,
                    rms,
                    peak,
                )
            self._run_samples = 0
            self._run_committed = False
            self._silence_samples += sample_count

        result = self._make_result(rms, is_speech)
        if result.should_stop:
            log.info(
                "audio VAD: auto-stop triggered (speech_ms=%d silence_ms=%d)",
                result.speech_ms,
                result.silence_ms,
            )

        return result

    def should_emit_silence_progress(self, result: SilenceDetectorResult) -> bool:
        """Throttle IPC/UI updates to meaningful silence milestones."""
        if result.is_speech:
            return False
        if result.silence_ms < 100:
            return False
        step = max(100, self._config.silence_stop_ms // 4)
        if result.silence_ms - self._last_reported_silence_ms >= step:
            self._last_reported_silence_ms = result.silence_ms
            return True
        return False

    def _push_level(self, sample_count: int, rms: float) -> None:
        self._level_window.append((sample_count, rms))
        self._level_samples += sample_count
        limit = STEADY_NOISE_MS * self._sample_rate // 1000
        while len(self._level_window) > 1 and self._level_samples - self._level_window[0][0] >= limit:
            self._level_samples -= self._level_window.popleft()[0]

    def _window_ambient(self) -> float | None:
        limit = STEADY_NOISE_MS * self._sample_rate // 1000
        if self._level_samples < limit:
            return None
        low = min(level for _count, level in self._level_window)
        high = max(level for _count, level in self._level_window)
        if high >= LOUD_ONSET_RMS:
            return None
        return low if high <= low * NOISE_FLOOR_MULTIPLIER else None

    def _adapt_floor(self, rms: float, is_speech: bool, sample_count: int, ambient_low: float | None) -> None:
        if ambient_low is not None:
            self._noise_ema = ambient_low
            return
        if is_speech:
            return
        if self._noise_ema is None or rms < self._noise_ema:
            self._noise_ema = rms
            return
        dt = sample_count / self._sample_rate
        alpha = 1.0 - math.exp(-dt / NOISE_EMA_TAU_SEC)
        self._noise_ema = (1.0 - alpha) * self._noise_ema + alpha * rms

    def _is_speech(self, rms: float, peak: float, ambient_low: float | None) -> bool:
        if rms >= LOUD_ONSET_RMS:
            return True
        if ambient_low is not None or self._noise_ema is None:
            return False
        if rms >= self._speech_threshold:
            return True
        if rms <= self._silence_threshold and peak <= self._silence_threshold * PEAK_SILENCE_FACTOR:
            return False
        return self._run_committed
