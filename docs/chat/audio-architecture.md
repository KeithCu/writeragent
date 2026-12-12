# Audio Recording Architecture

This document explains the technical decisions, challenges, and implementation details for the audio recording feature in WriterAgent.

## The Challenge: Native Dependencies in LibreOffice

WriterAgent is a LibreOffice extension. It runs embedded inside LibreOffice's internal Python interpreter. That environment is highly constrained:

1. **No reliable pip stack:** Users cannot safely install C-extension packages (NumPy, PortAudio bindings, etc.) into LibreOffice's embedded Python without ABI crashes.
2. **Cross-platform constraints:** The extension is distributed as a single `.oxt` file that must work universally across Windows, macOS, and Linux.
3. **C-extensions:** Recording audio requires native libraries (PortAudio) to interface with the OS audio subsystem.

## Strategy: user venv subprocess (2026)

Microphone capture runs in the **user-provided Python venv** configured under **Settings → Python** (`scripting.python_venv_path`), not in LibreOffice embedded Python. This matches the NumPy / Vision / Harper pattern documented in [enabling_numpy_in_libreoffice.md](../enabling_numpy_in_libreoffice.md).

| Layer | Runtime | Role |
|-------|---------|------|
| **Host (LO embedded Python)** | Sidebar UI, FSM, temp WAV path | Spawns/stops recording child |
| **Dedicated venv subprocess** | User venv + `sounddevice` | Captures 16 kHz mono PCM to WAV |
| **Remote HTTP** | LLM API | Endpoint STT or native `input_audio` chat |
| **Local STT** | User venv + `faster-whisper` | When STT Provider is Local Whisper |

**Why not the warm worker?** Recording is interactive and can last minutes. Blocking [`PythonWorkerManager`](../../plugin/scripting/venv_worker.py) would stall `=PYTHON()`, chat scripts, and other trusted helpers. A **short-lived dedicated child** is spawned per recording session instead.

### User setup

1. Create/configure a venv in **Settings → Python** (same venv as NumPy / Monaco).
2. Install capture dependency:

```bash
uv pip install sounddevice
```

3. **Linux only:** install the system PortAudio package from your distribution. The Python package `sounddevice` needs that library; the package name differs (for example `portaudio` or `libportaudio2`).
4. Use **Settings → Python → Test** — the **Audio Recording & Speech** group reports `sounddevice` and microphone availability.

Implementation modules:

- Host adapter: [`plugin/chatbot/audio_recorder.py`](../../plugin/chatbot/audio_recorder.py)
- Host spawn/IPC: [`plugin/audio/recorder_service.py`](../../plugin/audio/recorder_service.py)
- Venv capture: [`plugin/audio/venv/capture.py`](../../plugin/audio/venv/capture.py)
- Child entry: [`plugin/audio/venv/record_main.py`](../../plugin/audio/venv/record_main.py)

### Subprocess IPC (line-delimited JSON)

Host spawns `{venv_python} record_main.py --output /tmp/….wav` through `ManagedSubprocess` (`text=True`, `bufsize=1`, stdin/stdout/stderr pipes, POSIX `start_new_session`, Windows `CREATE_NO_WINDOW`). The env is `scrub_subprocess_env(dict(os.environ))` passed as `base_env`. `spawn_recording_process` passes an inline `command_wrapper` calling `wrap_command_for_sandbox(..., watch_bus=True)`. Under Flatpak that is `flatpak-spawn --host --watch-bus`, so killing the spawn helper also ends the host Python that holds the microphone. The helper's default stays false for the long-lived venv worker. The child is not registered for `shutdown_all()`.

The status words and the stop command are the `RECORDER_*` constants defined in [`plugin/audio/silence_detector.py`](../../plugin/audio/silence_detector.py).

| Direction | Payload |
|-----------|---------|
| child → host | `{"status":"ready"}` after the input stream starts |
| host → child | `{"command":"stop"}` on stdin. The stdin thread sets the stop event from a `finally`: stop command, EOF, and a raised read (`UnicodeDecodeError` or `OSError`). A dead reader must not sit in the 4-hour cap. |
| child → host | `{"status":"ok","path":"/abs/path.wav"}` or `{"status":"error","message":"…"}` |

The JSON-line framing uses [`plugin/framework/ipc.py`](../../plugin/framework/ipc.py), which also enforces the host-side ready/stop read timeouts so a hung recorder cannot block forever waiting on `readline()`. The child does not write `silence_progress` until `on_stream_started` has returned, because that callback writes `ready` and `Recording.wait_ready` reads one line. The PortAudio callback may run inside `RawInputStream.start()`; those samples are written and fed to the silence detector, and the progress line is held.

Capture uses `sounddevice.RawInputStream` with `dtype='int16'` and Python's built-in `wave` module — no NumPy required for recording. Future **analysis** helpers (librosa, spectrograms) stay in the venv per [scripting/numpy-domains.md § Audio / Signal](../scripting/numpy-domains.md#audio-signal).

### Silence auto-stop (end-of-speech)

Recording can end automatically after the user stops talking, without waiting for STT. Detection uses **local RMS + peak energy** in the capture callback (venv subprocess and host-side downloaded `sounddevice` path).

**Settings → Sidebar → Silence before send (ms)** (`chatbot.audio_silence_stop_ms`):

| Value | Behavior |
|-------|----------|
| **3000** (default) | Auto-stop and send after 3s of silence following speech |
| **0** | Wait until you click **Stop Rec** (auto-stop off) |

Algorithm constants live in [`silence_detector.py`](../../plugin/audio/silence_detector.py), not in user config. Auto-stop still needs at least `MIN_SPEECH_MS` (500) of committed speech before silence can send. There is no startup delay and no calibration window: a chunk at or above `LOUD_ONSET_RMS` (0.03) is speech immediately, so talking right after Record still arms auto-stop. Energy below that level updates the noise-floor EMA (time constant `NOISE_EMA_TAU_SEC` seconds, and a quieter chunk snaps the floor down) and counts as silence when it does not clear the adapted speech threshold, except for the steady-ambient window below. A quieter chunk used to pin that floor for the rest of the take. Later steady room noise sat above the speech threshold, so it was classified as speech, the floor was not allowed to rise, and auto-stop never fired. A full `STEADY_NOISE_MS` (400) window whose chunk RMS values stay within `NOISE_FLOOR_MULTIPLIER` (1.5) of each other and below `LOUD_ONSET_RMS` is ambient even when the stale speech threshold still says speech. That window is not speech, and the floor snaps to the window's minimum RMS. Because that bound equals the floor multiplier, the snap places every chunk in the window at or below the silence threshold. Hysteresis still keeps a committed run alive through a shorter dip in the band between the silence and speech thresholds, while the window still contains louder audio. `STEADY_NOISE_MS` stays below `MIN_SPEECH_MS`, so a flat room that looks like speech only until the window fills cannot arm auto-stop. Steady energy at or above 0.03 never looks like silence. Stop Rec still sends either take. A run joins the 500 ms total only after `SPEECH_ONSET_MS` (200) of speech-classified audio, so a click does not add time or clear the silence timer. Peak alone is not speech. Chunk time is `len(pcm) // 2` samples, accumulated, then converted to milliseconds once.

Implementation:

- Shared detector: [`plugin/audio/silence_detector.py`](../../plugin/audio/silence_detector.py)
- Venv capture: [`plugin/audio/venv/capture.py`](../../plugin/audio/venv/capture.py)
- Host capture (no venv, downloaded binaries): [`plugin/chatbot/audio_recorder.py`](../../plugin/chatbot/audio_recorder.py)

**Venv IPC** (in addition to `ready` / `stop` / `ok`):

| child → host | Meaning |
|--------------|---------|
| `{"status":"silence_progress","ms":750}` | Optional UI status while silence accumulates |
| `{"status":"auto_stopped","path":"/tmp/….wav"}` | VAD triggered stop; host dispatches the same FSM path as **Stop Rec** |

The capture callback wraps the silence detector and the progress IPC write: an exception there stops capture and, after the WAV is closed, becomes an error frame.
A stream that finishes before Stop is reported as an error (the microphone may have been disconnected).
Reaching MAX_RECORDING_DURATION_SEC is reported as auto_stop, so the host commits the partial take instead of leaving the recorder in "recording".

The host runs one stdout monitor thread ([`Recording.start_monitor`](../../plugin/audio/recorder_service.py)). `spawn_recording_process` returns a `Recording` owning the process, the monitor and the handoff, with `wait_ready`, `signal_stop`, `finish`, `terminate`. After `ready`, that thread is the only reader of the child stdout. It forwards `silence_progress` and `auto_stopped`, and it stashes the final `{"status":"ok","path":…}` on a `RecordingStopHandoff`. An `error` line is stored on the handoff even with no error callback; a callback exception is logged and the reader continues. The panel still applies the error on the recorder FSM always, and still dispatches send-button `ERROR_OCCURRED` only while `SendButtonState.is_recording`. That transition emits `CancelRecordingEffect` and then an `UpdateUIEffect` with status `Error`, so the interpreter runs `recorder.cleanup()` and `clear_pending_audio_wav()`. A late error after Stop Rec, or while idle, still returns before that dispatch: it does not clear `is_busy`, does not paint `"Error"`, and does not delete the temp WAV. A failed send still dispatches `ERROR_OCCURRED` from the drain while `is_busy` and does not emit `CancelRecordingEffect`. Device initialization (spawning the venv subprocess, waiting for `ready`, or opening host sounddevice) runs off the UI thread on `audio-rec-start`. A start job whose epoch no longer matches deletes only the WAV it created and does not clear a later take's process, file, or stop commit. Manual **Stop Rec** writes `{"command":"stop"}` on the UI thread and returns immediately; waiting for the WAV path on that handoff and reaping run in the background on `audio-rec-stop`. The send drain is posted when the path is delivered via callback. After the path wait, reap waits 2s and then the existing terminate/kill steps, and it does not repeat the 15s; after the 2s reap wait and the existing terminate/kill steps, reap sets the handoff's monitor-stop event and joins the stdout monitor for 1 second, unless that join would be on the monitor thread, and only then closes the pipe fds. A closed stdout used to raise `ValueError: I/O operation on closed file` and the monitor continued. That message, a JSON line over the IPC cap, and a truncated JSON line now end the monitor. A non-JSON line is still skipped; the stderr drain is that object's stderr tail (thread name `audio-rec-stderr-{pid}`), joined only after that reap. It does not read stdout itself: a second reader used to take the `ok` line, the monitor ignored it, and the send never started. If that wait fails but the temp WAV already has bytes, Stop Rec sends that file. A child error after ready still leaves a non-empty temp WAV on the recorder until something deletes it. An open take's `ERROR_OCCURRED` deletes it in that `cleanup`. A late error that does not dispatch `ERROR_OCCURRED` leaves the file, and the next recording deletes it before creating another. `stop_recording` still returns its path and clears the pointer, so a take already handed to the sidebar is not deleted here. If there is still no file, the sidebar shows an audio error instead of returning from send with an empty status. `has_audio` means Stop Rec committed the take; `audio_wav_path` is the file; a missing file is the `_do_send` error path, which clears the flag via `ERROR_OCCURRED`. Silence auto-stop posts `STOP_REC_CLICKED` on the LibreOffice main thread via [`main.post`](../../plugin/framework/queue_executor.py). The host sounddevice path notifies auto-stop once per take. That same stop is the pause in hands-free mode (see [Hands-free (sticky) Record](#hands-free-sticky-record)); it does not clear the sticky flag. When the child exits without an `ok` or `error` line (EOF, or a read timeout after exit, once the lines it queued are drained), or a fatal IPC read ends the monitor, the monitor settles the handoff with `"Recording subprocess exited unexpectedly."` and calls `on_error`. This does not happen once the handoff is settled or reap has asked the monitor to stop, and reap asks before it terminates or kills the child. `finish()` on a child that has already exited raises the child's stored error when there is one.

## Implementation Details

### 1. UI: The Dynamic Send/Record Button

We attach an `XTextListener` (`QueryTextListener` in `panel.py`) to the text input box.

- If the box is empty and a venv path is configured, the button says **Record**.
- The moment the user types a character, it swaps to **Send**.
- Clicking **Record** swaps the label to **Stop Rec**.
- **Hold Record about 2 seconds** to arm hands-free (sticky) mode. The status line switches to "Hands-free recording...". A shorter click is unchanged.

### Hands-free (sticky) Record

Sticky is a panel flag on `SendButtonListener`, not a send-FSM state. `SendButtonState.mode` keeps busy and recording mutually exclusive; `is_busy` and `is_recording` are read-only properties.

| Gesture | Result |
|---------|--------|
| Click **Record** | Start one take. **Stop Rec** or silence (`chatbot.audio_silence_stop_ms`, default 3000) sends, then the button returns to idle. |
| Hold **Record** ~2s | Set sticky and start the take once. Silence and **Stop Rec** still send. After the assistant reply, Record starts again. |
| **Stop**, **Clear**, cancel, or an error that ends the turn | Clear sticky so it does not loop. |
| **Stop Rec** during a sticky take | Send, and leave sticky on for the restart. |
| **Stop** during a take | One step down per click. A sticky take becomes a one-shot take: sticky off, status "Hands-free off", and the mic keeps recording, so **Stop Rec** or silence still sends it once and nothing re-arms. **Stop** on a one-shot take cancels it (`CANCEL_REC_CLICKED`: recorder cleanup, WAV deleted, status "Recording cancelled", nothing sent). |
| Two empty takes in a row while sticky | "[No speech detected.]" twice clears sticky (`EMPTY_TAKES_EXIT` in `record_gesture.py`), so noise that trips silence auto-stop cannot loop forever. A non-empty transcript resets the count. |

Stop is enabled during every take; it is the only state where Send (as **Stop Rec**) and Stop are both enabled. The step-down runs in `StopButtonListener.on_action_performed` (`SendButtonListener.stop_during_take`). Stop's mousePressed hook only acts while a send is busy, so one click is one step. While sticky, the silence-progress status reads "Hands-free… (N ms silence)". Send and Stop carry tooltips that explain **Stop Rec** = send and **Stop** = leave hands-free / cancel; the labels themselves are unchanged so the 1x button row does not clip.

The mouse listener owns press / hold / release while the label is **Record**. The button's ActionEvent still fires; after a mouse start the label is already **Stop Rec**, so that event is swallowed. Keyboard activation (no mouse press) still goes through ActionEvent.

Restart runs from the send drain after `speak_text_async`, not inside the pure FSM. If speech output is on and `is_speaking()` is true, the panel posts a short wait and arms Record only once speech has stopped. Voice off, or not speaking, arms Record on that same completion. Stop during playback clears sticky as well (that click stops speech and does not go through `STOP_CLICKED`). The silence detector is not duplicated — auto-stop still posts `STOP_REC_CLICKED`.

`SendButtonState.audio_supported` is true when Settings → Python resolves to a venv `python` executable (cheap config check; full package probe is on **Test**).

### 2. Payload and History Database

When recording stops, the host reads the `.wav` file and converts it to base64 for the OpenAI multimodal format (`{"type": "input_audio", ...}`).

**Database optimization:** In `history_db.py` → `message_to_dict`, `input_audio` blobs are stripped before SQLite save; a `[Audio Attached]` tag is appended to the text instead.

## The Fallback System: Two API Endpoints for Audio

WriterAgent can send recorded audio to a model in **two different ways**. They use **different HTTP endpoints** and suit **different model types**. The name `has_native_audio()` means “use the chat endpoint with `input_audio`,” **not** “this model can transcribe.”

| Path | HTTP endpoint | Payload | Typical models | When used |
|------|---------------|---------|----------------|-----------|
| **Chat audio** (`has_native_audio` = true) | `POST /v1/chat/completions` | Message content includes `{"type": "input_audio", "input_audio": {"data": "<base64>", "format": "wav"}}` | Chat models with audio input (e.g. Gemini) | Chat model supports hearing audio in conversation |
| **STT transcription** | `POST /v1/audio/transcriptions` | Provider-specific (see below) | Dedicated STT models (Voxtral, Whisper) | Chat model cannot take `input_audio`, or STT-only model |

`has_native_audio` is `False` when the catalog row is `AUDIO` without `CHAT`, and for uncatalogued ids whose name contains `whisper` or `parakeet`. `None` (unknown) still tries chat so an uncatalogued Gemini-like model is not skipped. `False` must not be treated as unknown: that posted Whisper-class files as `input_audio` and waited out `request_timeout`.

```mermaid
flowchart TD
    record[User stops recording] --> chatCheck{Chat model: has_native_audio?}
    chatCheck -->|Yes| chatPath["POST /chat/completions with input_audio"]
    chatCheck -->|No| sttStep[Transcribe via STT model]
    sttStep --> sttCheck{STT model: chat + audio?}
    sttCheck -->|Yes e.g. Gemini as STT| chatTranscribe["POST /chat/completions: Transcribe exactly"]
    sttCheck -->|No e.g. Voxtral| sttPath["POST /audio/transcriptions"]
    chatTranscribe -->|network error| sttPath
    sttPath --> textChat[Send transcript as text to chat model]
    chatPath --> done[Assistant reply]
    textChat --> done
```

Capability detection and the pre-send STT check live in [`model_fetcher.py`](../../plugin/framework/client/model_fetcher.py), [`llm_client.py`](../../plugin/framework/client/llm_client.py), and [`panel.py`](../../plugin/chatbot/panel.py). After a native-audio chat error, runtime recovery is [`tool_loop.try_native_audio_stt_fallback`](../../plugin/chatbot/tool_loop.py), called from the tool-loop error handler. The WAV is attached with `append_wav_as_input_audio` in [`tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py). A transcript respawns the worker when the handler returns `StreamErrorOutcome.SPAWNED`; `stream_error_keeps_drain` keeps the drain only for that outcome. Empty speech shows `[No speech detected.]` and returns `StreamErrorOutcome.END`, which ends the drain. It does not leave the sidebar on Stop.

`transcribe_audio` tries chat when `has_native_audio` is not `False`. A `NetworkError` that is not Stop falls through to `POST /audio/transcriptions`. `AuthError`, Stop, and any other exception (a parse error or a bug in that path) propagate. They are not posted to the transcription endpoint.

**STT providers:** Settings → Speech `audio.stt_provider` chooses where the transcript comes from. The default `endpoint` is the path below. `local` (aliases `whisper` and `faster-whisper` in `writeragent.json`) transcribes in the Settings → Python venv and does not call `/audio/transcriptions`. A missing key stays `endpoint`.

OpenRouter uses JSON + base64 `input_audio`; most other providers (OpenAI Whisper, Z.ai, local servers) use multipart `file` + `model`. Z.ai default STT model is `glm-asr-2512` via `POST /api/paas/v4/audio/transcriptions`.

### Local Whisper (faster-whisper)

`audio.stt_provider` = `local` runs [`plugin/audio/whisper_transcribe.py`](../../plugin/audio/whisper_transcribe.py) with the venv interpreter (`scripting.python_venv_path`). LibreOffice's Python never imports `faster-whisper` and never receives a `pip install`. The host dispatcher is [`plugin/audio/stt_service.py`](../../plugin/audio/stt_service.py) `transcribe()`; sidebar Record calls it from `send_handlers.transcribe_audio`.

The `faster-whisper` package is not installed on Record. Install it in the Settings → Python venv (`uv pip install faster-whisper "av<14"`). Settings → Python Test lists `faster_whisper` with the other Audio optional packages. Model weights still download on first use of a size into the Hugging Face cache (`~/.cache/huggingface`) — the same binary-fetch pattern as Kokoro and Piper voice files. `audio.stt_local_model` is `tiny`, `base` (default, about 150 MB), `small` (~500 MB), or `medium` (~1.5 GB). Those names are the faster-whisper aliases for `Systran/faster-whisper-<size>`. CPU `int8` is what the child requests. The sidebar status line names that size. It adds that the first run downloads the model only when that size (or HF id) is not already in the cache (`model.bin` under `models--Systran--faster-whisper-<size>/snapshots`). A later Record of a cached size does not say it is downloading. The sidebar line is set only in `transcribe_audio`.

Local Whisper transcribes even when the chat model can take `input_audio`, then sends the transcript as text. Endpoint STT is unchanged: native chat audio when the chat model supports it, otherwise `audio.stt_model` and `/audio/transcriptions`.

**Stop during transcription.** The sidebar reads `panel._send_cancellation` on the send thread before the blocking transcribe call, but neither STT path uses it to abort transcription. Endpoint STT calls `LlmClient.transcribe_audio` without a stop checker, and local Whisper does not poll one, so Stop does not kill the venv child. The transcription finishes, the transcript is kept, and `_do_send` puts it back in the Ask box instead of sending it. Only sidebar teardown kills the local child, through `_stt_kill` (`PanelVoiceController.kill_inflight_stt`). A nested send while the child is alive is ignored. Kokoro Stop during the ready handshake is different. The warm child is published before the handshake, and the cancel hook registered on the utterance scope (`KokoroProcessPool._on_cancel`) kills it. `execute` returns `WORKER_CANCELLED`, so speech does not fall through to a one-shot clip.

**Mock soak:** [`scripts/mock_llm_server.py`](../../scripts/mock_llm_server.py) (`make mock-llm`) treats `writeragent-mock` as a **chat+audio** model: sidebar Record is native `input_audio` on `/v1/chat/completions` and returns a canned transcript in HTML. It also implements `/v1/audio/transcriptions` and lists `writeragent-mock-whisper` for STT-only fallback. See [rich-text-control-sidebar.md — Mock LLM](rich-text-control-sidebar.md#mock-llm-for-sidebar-soak).

## Build flag: `--no-recording`

Release builds may pass `--no-recording` to [`scripts/build_oxt.py`](../../scripts/build_oxt.py) to omit the seven sidebar recording files (`plugin/chatbot/audio_recorder.py`, `plugin/chatbot/audio_recorder_state.py`, `plugin/audio/recorder_service.py`, `plugin/audio/silence_detector.py`, `plugin/audio/venv/__init__.py`, `plugin/audio/venv/capture.py`, `plugin/audio/venv/record_main.py`). The panel still loads because only the `plugin.chatbot.audio_recorder` try-import gates Record. This is a **code-path** toggle, not a vendored-binary size knob.

## Speech settings

Settings → **Speech** (the tab was titled Audio / Speech) holds the speech-to-text model and speech output. The tab is the first module tab, immediately after Image.

**STT Provider** (`audio.stt_provider`) sits above Audio Model. **LLM Endpoint** (default) enables **Audio Model** (`audio__stt_model`). **Local Whisper** enables **Local Model** (`audio.stt_local_model`) and disables Audio Model, the same way TTS Model is only enabled for the endpoint TTS provider. The switch uses enable/disable, not `setVisible`. Each Settings open builds a new dialog and used to call `setVisible(True)` on Audio Model after the peer existed and before `execute()`. That paints the Speech-step control on General, on top of API Key, every time — closing and reopening brings it back. Tab buttons only assign dialog Step (Image is 2, General is 1) and do not refresh those controls; leaving General for Image and coming back re-filters and hides the stray label.

**Audio Model** is the endpoint STT combobox (`widget: combo` in [`plugin/audio/module.yaml`](../../plugin/audio/module.yaml), control id `audio__stt_model`). It used to sit on the General page as `stt_model`. Saves write **`audio.stt_model`** and leave a pre-existing top-level `stt_model` in place. [`get_stt_model()`](../../plugin/framework/client/model_fetcher.py) prefers a non-empty `audio.stt_model`, then legacy `stt_model`, then the provider default. The endpoint-scoped LRU list is still `audio_model_lru`. Changing the endpoint refreshes that list on `audio__stt_model` (the old `stt_model` control id is still recognized). Local Whisper does not use that id.

Hosted model lists on this tab:

- **OpenRouter** fills TTS from `GET /v1/models?output_modalities=speech` and STT from `output_modalities=transcription` (`fetch_available_tts_models` / `fetch_available_stt_models`). Those GETs, OpenRouter `GET /v1/images/models`, and Together `GET /v1/voices` run in the Settings background catalog fetch. If this process already cached a successful list for the endpoint and key, opening Settings does not call them again. **Test Connection** on the General tab is the recheck. `output_modalities=audio` is music and gpt-audio, not the TTS combo. Kokoro stays the default when nothing is selected. The speech list spells that slug `hexgrad/kokoro-82m`; the curated catalog still says `hexgrad/Kokoro-82M`. The combo keeps the API id, and endpoint speak sends the API id when the speech list is cached, otherwise the saved id, so either casing works.
- **Together** has no `output_modalities` filter. `GET /v1/models` types are chat, language, code, image, embedding, moderation, and rerank, so that call is not how TTS or STT models are discovered. The Speech tab uses the documented serverless audio catalog: TTS is Orpheus 3B (`canopylabs/orpheus-3b-0.1-ft`), Kokoro (`hexgrad/Kokoro-82M`), and Cartesia Sonic, Sonic 2, and Sonic 3; STT is Whisper Large v3, Parakeet TDT 0.6B v3, and the two Nemotron ASR models. Kokoro and Parakeet stay the defaults. A `/v1/models` id in one of those families is included as well. Voices are not in that catalog. `GET /v1/voices` (every model, warmed when the Speech model list refreshes) and `GET /v1/voices?model=<id>` (the selected TTS model, on a cache miss) copy tokens into the same process-lifetime map as OpenRouter `supported_voices` (`cached_tts_supported_voices`). Orpheus and Kokoro use the voice `name`. Cartesia uses the voice `id` when the row has one, otherwise the name. The Voice combo lists those tokens. A visible voice that is not in the list is replaced with the first token and saved with `set_scoped_tts_voice` (`audio.tts_voice_together`, so it does not overwrite the OpenAI `alloy` voice). Endpoint Kokoro still stores its choice in `audio.tts_voice_kokoro`. Nothing is written into `voice_catalog.json`.

## Text-to-speech (speech output)

Assistant replies can be spoken when `audio.tts_enabled` is on. Providers are OS speech, local Kokoro, local Piper, or LLM Endpoint (the current chat endpoint's `/audio/speech`).

**Keep replies brief** (`audio.tts_short_answers`, default on) is a checkbox on this page, with Enable Speech Output and Speak sentence by sentence. When it is checked and `audio.tts_enabled` is on, `get_chat_system_prompt_for_document` appends a speech addendum to the shared short-reply rule (and the rule itself for Writer, whose template has none) at the end of the system prompt. The checkbox stays visible when speech output is off, and then nothing is injected. It does not rewrite Additional Instructions, and it does not use provider verbosity or `max_tokens`, so the same text reaches OpenRouter, Together, and local endpoints. Hover text on the checkbox is the yaml helper, the same as other Settings fields.

**Speak sentence by sentence (Local)** (`audio.tts_sentence_mode`, default on) applies only to local Kokoro and Piper (`uses_sentence_by_sentence`). It splits the finished assistant reply with the grammar checker’s sentence splitter and plays those sentences in order while synthesis keeps going. The split runs on the sidebar’s UI thread (`speak_text_async(..., ctx=self.ctx)` in `panel.py` after send completes) because `split_into_sentences` uses LibreOffice’s BreakIterator. The audio worker never calls UNO; it only receives the sentence list. Short incomplete fragments are kept — `filter_sentence_spans_for_thresholds` is a grammar-churn filter and is not used here. Turn the checkbox off to speak the whole reply as one clip. A missing key stays on; a saved `false` is left alone. LLM Endpoint (`/audio/speech`, including OpenRouter and Together) and OS speech ignore the checkbox. Endpoint speech is one POST unless the cleaned reply is longer than 4000 characters. A reply longer than 4000 characters uses a first piece capped near 600 characters and then 4000-character pieces, and the next piece is fetched while the current one plays. Both short replies and multi-chunk replies share the same prefetch and ready playback pipeline. Split boundaries prefer a sentence end in the latter half of the window, otherwise a space. A failed piece still falls back to OS speech for the unplayed remainder, and download failure status is reported for every piece (`download_endpoint_speech` calls `on_status` only for an HTTP error or an empty body, so a later piece does not emit a success line). Windows plays an mp3 with WinRT `Windows.Media.Playback.MediaPlayer` (Media Foundation) via `powershell -STA -EncodedCommand`, and a wav with SoundPlayer. The script is base64 so PowerShell does not reparse quotes, and the file path stays in `WA_AUDIO_PATH`. Playback that finds no working player still falls back to OS speech. Those PowerShell children start with `CREATE_NO_WINDOW`, so no console appears. `spd-say` uses that same split when its argument would be long. A non-zero `spd-say` exit is logged and no later chunk of that call is spoken. An exit after Stop has cancelled the scope is not that warning. The other OS speakers already take the text on stdin or from a file.

The ready queue holds several clips (count, and a byte cap) so a one-word sentence does not stall the long sentence after it. When the cap is full the synthesizer waits. Stop cancels playback and any in-flight synth, drops clips that have not started, and deletes their temp files. The cancel flag is set while `_speech_lock` is held; hooks run after that lock is released and before `stop_speech` or `_begin_utterance` returns. If playback raises, the consumer closes that queue and deletes the same unplayed clips, so the synthesizer is not left blocked in `put()` until some later stop. A cancelled scope makes a late wav a no-op.

Local Kokoro on CPU does not start a new `python -c` process per sentence. `plugin/audio/kokoro_worker.py` is a long-lived venv process using the same Pickle 5 length-prefix frames as the compute-service workers (`plugin/framework/ipc.py`). The parent is a `WarmChild` on the process-wide `Supervisor`, not `BaseProcessWorker`. The handshake is capped at 15 s (`SPAWN_READY_TIMEOUT_SEC`) inside the job's own deadline; the child sends `ready` before importing kokoro-onnx; the first job loads the model under a timeout of `max(120s, one-shot timeout)` capped at 10 minutes; later jobs reuse it; the response is still a wav path (not the samples — those can exceed the 16MiB frame cap); child stderr is still the worker log. The supervisor reaper evicts the idle child so the ONNX model does not stay resident. The worker is killed only while a job runs, because `_on_cancel` is registered for the length of that job; the Send button’s stop (before a reply exists) leaves an idle model loaded. Stop calls `WarmChild.kill` on the cancelling thread, which kills the process tree at once (SIGKILL to the group on POSIX, `taskkill /F /T` on Windows). It does not touch pipes another thread is reading. The thread inside `execute` then closes stdin and stdout and reaps the child, or abandons it to the reaper. `execute` holds one job lock across the pipe so a second speak waits instead of interleaving frames. Spawn and the in-flight job result follow that scope's `is_cancelled()`; `shutdown` takes the job lock, so it waits for a running job. A later `execute` on that pool returns `WORKER_SHUTDOWN`. Desktop quit does not call it; `supervisor.shutdown_all` abandons the child. The child claims fd 1 with `claim_ipc_channel` and exits when a frame read fails. If the worker cannot start, or `execute` raises, speech falls back to `kokoro_worker.py --once`. Those waits are bounded (60 seconds plus a fifth of a second per character, capped at 10 minutes) and the child is killed when the wait fails, the same way Piper's wait already is. Those one-shot children, Piper, and the OS players are started by `_popen_for_speech` through `ManagedSubprocess(..., raw_spawn=True)`. Player stdout and stderr stay discarded. Synth `communicate` still owns its pipes, in text mode for Piper and Kokoro, so a worker stderr drain is not attached. Stop does not use worker `close()`. It still closes stdin and kills the direct child, then reaps on a dedicated thread named `tts-cleanup` (a spawn that loses the cancel race reaps on `tts-reap`). If `tts-cleanup` cannot be started, that same reap, `spd-say -S`, and temp unlink run on the caller, and `stop_speech` still returns. Those waits are not the shared pool: each reap can block for 5 seconds, and Windows adds `taskkill`. `spd-say -S` (timeout 2s) and the Windows reap `taskkill /F /T` (timeout 5s) go through `ManagedSubprocess.run` with the same arguments as before. A non-zero Piper exit is not played, even when the wav file is non-empty. Endpoint speech never uses this process. Piper still launches once per sentence; those jobs share the prefetch queue so playback and the next synth overlap.

Piper’s default for the LibreOffice UI locale is defined authoritatively by `piper.locale_defaults` in [`voice_catalog.json`](../../plugin/audio/data/voice_catalog.json). A language with no map entry falls back to the first catalog voice whose label says Female for that language; languages with only male voices stay on the first voice for that language, then Lessac. Kokoro keeps its `locale_defaults` map, including English `af_sky`, and uses the first female id only when a language has voices but no map entry. A saved scoped voice wins over both. Voice lists for local Kokoro, Piper, OpenAI, and OS speech are not hardcoded in Python. [`plugin/audio/data/voice_catalog.json`](../../plugin/audio/data/voice_catalog.json) is that catalog (Piper ONNX paths, Kokoro voices, locale defaults, OpenAI aliases). Piper and Kokoro Voice rows still store the voice id. The list shows only the parenthetical (`US English Female - Lessac`, `US Female - Heart`), and a leading `Kokoro ` in that phrase is dropped because the provider control already names the engine. OpenAI catalog rows and harvested endpoint voices are left as returned. [`plugin/audio/voice_catalog.py`](../../plugin/audio/voice_catalog.py) loads it once. `get_voice_catalog` / `get_default_voice_for_locale` and Settings both read that data. Together endpoint voices are the exception: they come from `GET /v1/voices` into `cached_tts_supported_voices`, not from the JSON file.

When the TTS provider is LLM Endpoint and the speech list harvested `supported_voices` for the selected model, Settings → Voice uses those ids (`cached_tts_supported_voices`). That is how Grok and Gemini voices show up without a hand-maintained list. Those rows, Together `GET /v1/voices` tokens, and the OpenAI alloy/nova catalog (other hosts with no harvested list) are sorted by display label, case-insensitively, before they go in the combo. A voice that is already in the list stays selected. Local Kokoro (including an endpoint model id that uses the Kokoro catalog) and Piper keep catalog and locale order. A model that is on the OpenRouter speech list but omitted voices, or an OpenRouter endpoint whose speech list has not been fetched yet, leaves the combo editable instead of substituting the OpenAI alloy list. Together uses `GET /v1/voices` instead of that alloy list, except endpoint Kokoro when Together returns no voices. If the saved voice is not in the new list, Gemini uses Aoede when the harvested list includes that id (case-insensitive; the list's spelling is kept). Aoede is the closest Gemini voice to Kokoro's `af_sky`, and it is used only when the model advertises it. Otherwise speech and Settings both take the first id after the label sort. A saved voice that is still in the list wins over that fallback. The choice is stored with `set_scoped_tts_voice` (`audio.tts_voice_openrouter` or `audio.tts_voice_together`, so it does not overwrite `audio.tts_voice_openai`). Refreshing TTS models refreshes that voice list; the fetch already fills `_tts_supported_voices`.

Endpoint `/audio/speech` (OpenRouter and Together) asks for `mp3` unless this process has already learned another `response_format` for that model id. The memory is `cached_tts_response_format` / `remember_tts_response_format` next to the speech-list voice cache in [`model_fetcher.py`](../../plugin/framework/client/model_fetcher.py) — process lifetime, not `writeragent.json`. A pcm-only (or wav) error retries once and remembers the format detected from the successful body, including when `Content-Type` is missing or generic, so the next clip does not ask for mp3 again. A retry used to be stored only for an `audio/pcm` or `audio/wav` content type. A body whose `Content-Type` is `audio/pcm` (optional `rate=`) is wrapped as 16-bit mono WAV before playback; the temp file extension matches the bytes. Test voice shows the HTTP error body. An empty successful body is the same failure: it is not written to a temp file and it is not wrapped as PCM, so playback does not start. Previously that failure was only in the log.

**Speech speed** (`audio.tts_speed`): Local Kokoro (`"speed"`) and Piper (`length_scale`) apply speed during synthesis and play at 1.0x. For networked `/audio/speech`, `download_endpoint_speech` calls `endpoint_honors_speed(endpoint_url, model)` to decide whether the server or the local player applies speed: OpenAI's API (documented 0.25–4.0) and Kokoro on non-Together hosts (live 1.5x check on OpenRouter `hexgrad/kokoro-82m` shortened a 4.656s clip to 3.000s) receive `"speed"` in the JSON payload (capped at 4.0 via `_SPEECH_API_MAX_SPEED`) and play at 1.0x. Together's `/audio/speech` schema (`together-ai` 0.40.0 `speech.ts`) has no `speed` field, and OpenRouter's `google/gemini-3.1-flash-tts-preview`, `x-ai/grok-voice-tts-1.0`, `canopylabs/orpheus-3b-0.1-ft`, and `mistralai/voxtral-mini-tts-2603` all ignored `"speed"` in live 1.5x checks; for those, `"speed"` is omitted from the request and the clip's playback `rate` is clamped to `0.5`–`2.0` (`_LOCAL_RATE_MIN`–`_LOCAL_RATE_MAX`) and applied by the local player: `ffplay -af atempo=<rate>` or `mpv --speed=<rate>` on Linux (`pw-play`, `paplay`, `aplay`, and `mpg123` have no tempo control and stay at 1.0x), `afplay -r <rate> -q 1` on macOS, and WinRT `Windows.Media.Playback.MediaPlayer` `PlaybackSession.PlaybackRate` (`WA_AUDIO_RATE`) on Windows (WAV with `rate != 1.0` also uses that player instead of `SoundPlayer`).

Settings → Voice does not keep a hand-copied multilingual list in [`plugin/audio/module.yaml`](../../plugin/audio/module.yaml). The yaml `options` stub is only the XDL fallback. At dialog open, `options_provider: plugin.audio.tts_service:settings_voice_options` fills the control from the catalog for the saved provider, locale-prioritized the same way as `sync_tts_ui` in [`dialog_views.py`](../../plugin/chatbot/dialog_views.py). Switching provider still refreshes the list.

**Test voice** sits on the Voice row, to the right of the select column (`audio__test_voice`, not saved). Voice keeps the same left and width as TTS Provider, TTS Model, and Speech Speed; the button starts past that shared right edge. It speaks `Hello, I'm your LibreOffice WriterAgent.` through `speak_text_async` using the provider, model, voice, speed, and Enable Speech Output checkbox currently on the page (OK has not necessarily written them). The sentence and the button label go through gettext, so they follow the LibreOffice UI locale. If speech output is off, or playback throws, the dialog stays open and the reason is logged (and shown in a message box).

The first local speak may download a Piper or Kokoro model. Each attempt writes its own temp beside the destination and renames it into place, so Stop plus a new speak cannot truncate the file the new speak is writing. Stop during a model download is not remembered as a failure and does not announce OS speech. A short body versus `Content-Length` is not kept, and an under-min canonical file is fetched again without deleting an existing env override. Sentence-by-sentence Kokoro does not start that download when no venv Python is configured. It logs the same venv warning as a one-shot Kokoro speak, once, and each sentence uses OS speech. Piper already returned before its download in that case. That used to be log-only, including the fallback to Lessac or OS speech. `speak_text_async(..., on_status=)` now also reports short lines ("Downloading Piper voice Thorsten…", "Couldn't download Thorsten; using Lessac", "Couldn't download Kokoro; using OS speech"). The sidebar posts those onto the existing status field and restores the previous status when speech finishes.

Settings → Test voice sends download lines through the status sink’s `progress` method (a modeless box) and `clear()` closes that box when the download finishes. The sidebar callback is a plain function, so `clear()` does nothing there and the line stays until speech ends.

Local Kokoro and Piper share the on-disk cache other apps already use ([`plugin/audio/model_cache_paths.py`](../../plugin/audio/model_cache_paths.py)). The root is `$XDG_CACHE_HOME` when that variable is set to an absolute path (`~` is expanded first), otherwise `~/.cache`. A blank, whitespace-only, or relative value is ignored. On Windows `~` is `%USERPROFILE%`, so the directories are `%USERPROFILE%\.cache\...` — the same Unix-style layout Hugging Face uses there, not `%LOCALAPPDATA%\WriterAgent` and not `~/Library/Caches`. Existing files are read in place; nothing is copied into a WriterAgent-only tree.

**Kokoro** looks for `kokoro-v1.0.onnx` and `voices-v1.0.bin` in this order: `KOKORO_MODEL_PATH` / `KOKORO_VOICES_PATH` when set (after stripping whitespace and expanding `~`; a path that is set but missing stays that expanded path — no probe, and no download unless it is the canonical file), then `<cache>/kokoro/`, `<cache>/kokoro-tts/`, `<cache>/pipecat/kokoro-onnx/`. The first existing non-empty file wins. If neither file is found, both are downloaded into `<cache>/kokoro/` from the kokoro-onnx `model-files-v1.1` release (54 voices, including `jf_alpha` and the other non-English catalog ids). If one file is already in a probed directory and the other is missing, the missing file is downloaded beside it when that directory is writable; otherwise it goes to `<cache>/kokoro/` and the two paths may differ. An older English-only cache (`kokoro-v0_19.onnx`, `voices.bin` from the `model-files` release) is left on disk; the next speak fetches the v1.0 filenames when they are missing.

**Piper** looks for `{voice}.onnx` and `{voice}.onnx.json` together. An absolute voice path that already exists is used as-is. Otherwise the pair is probed in `<cache>/piper/`, then `<cache>/pipecat/piper/`. Missing voices, including the Lessac fallback, download into `<cache>/piper/`.

Local Kokoro chooses the phonemizer with `kokoro_g2p_lang` on every utterance, including chat replies, sentence clips, and the Test voice sample. English voices (`a*`, `b*`) use kokoro-onnx's built-in espeak path (`en-us` or `en-gb`). For Asian voices with non-Latin scripts (`jf_*`, `zf_*`, `hf_*`), Latin-script text falls back to English G2P so English on `jf_alpha` is not forced through Japanese Misaki. Romance voices (`ff_*`, `ef_*`, `if_*`, `pf_*`) use their native Misaki language (`fr-fr`, `es`, `it`, `pt-br`).

Non-English Kokoro languages are phonemized with [Misaki](https://github.com/hexgrad/misaki) in the Settings → Python venv, then `Kokoro.create(..., is_phonemes=True)`. kokoro-onnx's built-in espeak-ng reads Japanese kanji as the words "chinese letter" (`espeak-ng -v ja -x` has no kanji lexicon) and does not apply Kokoro's phoneme map, so French and Spanish sound wrong too. Japanese uses `misaki[ja]` (`JAG2P`), Chinese uses `misaki[zh]` (`ZHG2P()` legacy frontend; `version="1.1"` is the separate v1.1-zh model), and Spanish, French, Italian, Hindi, and Brazilian Portuguese use `misaki.espeak.EspeakG2P`. English (`en-us` / `en-gb`) stays on espeak-ng so `misaki[en]` (which installs torch) does not change shipped English audio. The first speak of a language installs the matching extra when it is missing (`uv pip install 'misaki[ja]'`, `'misaki[zh]'`, or `misaki phonemizer-fork espeakng-loader`). A successful Misaki probe is remembered for that venv path and language until the configured venv path changes, including across replies. A failed probe is not remembered. Sentence-by-sentence playback still uses the per-reply cache and does not pip-install again for the same language. Stop during the install does not fall through to OS speech. If the install fails, speech still runs and may misread the language. The warm worker constructs each Misaki frontend once per language (`JAG2P()`, legacy `ZHG2P()` with no version, `EspeakG2P(language=...)`) and reuses it for later sentences in that process, then calls `Kokoro.create(..., is_phonemes=True)`. If the worker cannot start, kokoro_worker.py --once calls the same handle_kokoro_job as the warm worker (same voice fallback and Misaki frontend).

## Related docs

- [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md) — venv settings, Test diagnostics, trusted worker pattern
- [NumPy domains — Audio / Signal (future analysis)](../scripting/numpy-domains.md#audio-signal)
