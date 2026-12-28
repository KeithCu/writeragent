# Model stream and sidebar fuzzing

Two fuzzers for the two ends of the chat. One sends the client random replies over a real connection and breaks them off. The other clicks at random in the real sidebar, in two windows, against the mock server. [Chat fuzzing](chat-and-editor-fuzzing.md) covers what lies between.

| | Model streams | Real sidebar |
|---|---|---|
| Real | `LlmClient`, its connection, the parsers, retries, a socket | LibreOffice, the extension, the sidebar, the mouse, both documents, the client |
| Pretend | the server | the model |
| Speed | 50 replies a second | a session of 10 seconds |
| LibreOffice | not needed | needed, with its own screen |
| Runs | in every pull request, a short share | by hand |

## Model streams

[`test_model_streams.py`](../../tests/framework/client/test_model_streams.py) with [`stream_sim.py`](../../tests/harness/stream_sim.py)

Providers send the same answer in many shapes. A tool call comes whole or in fragments, with or without a number, with its name once or every time. Thinking has six different places: `reasoning`, `reasoning_content`, `reasoning_details`, `<think>` tags, an Anthropic thinking block, and a Responses reasoning event. The end is a finish reason, with or without `[DONE]` after it. Then the network cuts all that into pieces that have nothing to do with the lines.

A seed picks the reply, how it's written down (chat completions, Anthropic messages, OpenAI responses), how it's cut, and where it breaks: the server closes, resets, or goes silent until the user presses Stop.

**What is checked**

- A whole reply arrives as it was sent: text, thinking, calls, usage.
- A reply that broke off never looks finished. Either the user sees an error below what has come so far, or the client asks again, and only when nothing had been shown.
- A reply that was complete before the break is kept, and not paid for twice.
- Stop works within a second, also when the server says nothing.
- The next request on the same client works.
- No half emoji gets through. LibreOffice crashes on one.
- No tool runs on arguments that were cut off.

**Running it**

| To run | Command |
|---|---|
| The usual share | `.venv/bin/python -m pytest tests/framework/client/test_model_streams.py` |
| More | `WRITERAGENT_STREAM_ORDERS=5000 .venv/bin/python -m pytest --timeout=0 …` |
| One seed | `WRITERAGENT_STREAM_SEED=17 .venv/bin/python -m pytest …` |

## Real sidebar

[`test_sidebar_clicks_uno.py`](../../tests/chatbot/test_sidebar_clicks_uno.py)

A Writer and a Calc window stand side by side on a screen of their own. One window or both ask questions. The mouse clicks into the Ask box, types, clicks Send, then Stop or Clear at some moment, or neither. In some sessions the spreadsheet is closed while its chat, or the other one, is running. The mock server answers with text and edits, and each piece carries a name, so it's plain where it belongs.

At the end of a session everything is compared: what the model sent, what is stored, what the sidebar shows, and what is in the documents.

**Running it**

| To run | Command |
|---|---|
| For some time | `make sidebar-fuzz MINUTES=15` |
| One session again, ten times | `make sidebar-fuzz REPLAY=<seed>` |

Failed sessions are saved under `build/sidebar-fuzz/`. More options are in [section 5 of the mock server doc](mock-llm-sidebar.md#5-real-mouse-random-click-fuzzer-make-sidebar-fuzz).

It needs Linux, `xvfb-run`, `dbus-run-session`, `openbox` and `xdotool`, and `import` or `scrot` for a screenshot. It has its own profile and screen, so you can go on working.

A seed brings back the clicks, their times and the replies, but not LibreOffice's own timing. A bug that shows once in 30 sessions needs about 30 replays. What helps then is to narrow the session down: one document, one question, and the close at the moment that failed.

## What was run

On December 27, 2026, with throwaway versions of both and trial fixes for what they found:

| Run | Size |
|---|---|
| Model streams | about 18,000 replies, whole, broken off, reset or stopped |
| Real sidebar | more than 1,100 sessions, in 650 of them a document was closed |

With the trial fixes, none of the replies failed in the last round, and neither did the sidebar sessions, apart from false alarms of the checks.

What it found shows what it's good for:

- **Half an edit that ran.** A tool call cut off by the output limit replaced the document with the part that had arrived.
- **An emoji cut in two.** Its halves came in two chunks, and the first half crashed LibreOffice.
- **A Stop that waited.** With some servers, Stop took as long as the time limit while nothing arrived.
- **A chat that hung for good.** For a moment while a window closes, LibreOffice refuses to list its open documents. A few closings in a hundred hit a running chat in that moment.

The pretend sidebar finds many more bugs for each hour. The real one found what no pretend part had thought of.

## What isn't covered

- **A real provider.** The shapes come from what providers are known to send. A new one has to be added by hand.
- **Slow networks,** proxies and encrypted connections.
- **Other sidebar controls** in the real one: Record, Edit Selection, approval cards, pictures, the model list.
- **Other systems.** The clicks run on Linux only.

## Ideas for later

### Open

- `[eng S few]` Broken streams for the other callers of the client: pictures, speech, transcription.
- `[eng S few]` Let the mock server of the real sidebar break its replies as the stream bench does. Now it only ends some early.
- `[eng M few]` Approval cards and Edit Selection in the real sidebar.
- `[eng M few]` Close and reopen the sidebar itself, and switch between decks, while a chat runs.
- `[eng M few]` The clicks in the nightly run, 15 minutes with new seeds.

## Extending it

**A provider sends something new.** Add the shape to the dialect in `stream_sim.py` with a small weight. Take it from a real log, with the text replaced.

**A new control in the sidebar.** Add it to the clicks, put what happened into the session's record, and add the check to the function that reads it, with one bad record in its unit test.

**A failure.** For a stream, the message shows the bytes around the cut. For a session, read what the person did first, then the requests, then the debug log.
