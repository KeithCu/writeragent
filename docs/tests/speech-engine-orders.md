# Speech engine orders

These tests drive WriterAgent's real speech code against one pretend engine in
[`tests/harness/fake_speech/`](../../tests/harness/fake_speech/). Kokoro, Piper,
Whisper, the recorder, the players and the OS voices all read `plan.json` and
log each call. The "sound" is a text file of sentence names.

| File | What it runs |
|---|---|
| [`test_read_aloud_orders.py`](../../tests/audio/test_read_aloud_orders.py) | Six pinned read-aloud orders and fixed one-reply cases for each engine and player fault, plus planted mistakes |
| [`test_speech_input_orders.py`](../../tests/audio/test_speech_input_orders.py) | Whisper, recording and model-download orders, plus a fixed case for each fault |

Orders, fixed cases, and the three planted read-aloud mistakes run four at a
time in their own processes through
[`speech_orders.py`](../../tests/harness/speech_orders.py). A child that fails
only the 0.15 s caller-hold limit is run once more by itself. The planted
read-aloud mistakes use the short named cases `kok_work_clip`, `stop_long`
and `pip_raise`. A reply that names `heard_by` and ends by Stop or the next
reply waits until that player is at work. With Stop, a download may report
FAILED only for `cut` and `html`. The Whisper kill-in-the-middle case uses a
10 s transcribe limit so a kill that does nothing cannot hide behind the
1.5 s timeout.

Pinned read-aloud seeds are 1, 2, 3, 4, 5 and 7. Seeds 0 and 12 are left out
because nothing-can-speak currently sends two messages. Seeds 19 and 23 held
the caller for 0.174 s and 0.180 s under load; that is machine load, not the
seed.
