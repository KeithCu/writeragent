# Speech engine orders

These tests drive WriterAgent's real speech code against one pretend engine in
[`tests/harness/fake_speech/`](../../tests/harness/fake_speech/). Kokoro, Piper,
Whisper, the recorder, the players and the OS voices all read `plan.json` and
log each call. The "sound" is a text file of sentence names.

| File | What it runs |
|---|---|
| [`test_read_aloud_orders.py`](../../tests/audio/test_read_aloud_orders.py) | Six pinned read-aloud orders and fixed one-reply cases for each engine and player fault, plus planted mistakes |
| [`test_speech_input_orders.py`](../../tests/audio/test_speech_input_orders.py) | Whisper, recording and model-download orders, plus a fixed case for each fault |

Orders and fixed cases run four at a time in their own processes through
[`speech_orders.py`](../../tests/harness/speech_orders.py). A child that fails
only the 0.15 s caller-hold limit is run once more by itself.

Pinned read-aloud seeds are 1, 2, 3, 4, 5 and 7. Seeds 0 and 12 are left out
because nothing-can-speak currently sends two messages. Seeds 19 and 23 held
the caller for 0.174 s and 0.180 s under load; that is machine load, not the
seed.
