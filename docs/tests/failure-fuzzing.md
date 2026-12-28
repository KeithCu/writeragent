# Process and network failure fuzzing

What happens when something WriterAgent depends on dies, hangs, or answers nonsense in the middle of a call? These fuzzers break one thing after another, in random orders, and check that the user still gets a result or a clear message, that nothing runs twice, and that the next call works again.

The dependencies themselves are not under test. Each one is replaced by a small pretend version that misbehaves on demand. All the WriterAgent code around it is real.

Related: [compute service fuzzing](compute-fuzzing.md) explains the scheduler, the seeds and `planted(...)`, which are used here too. [The mock sidebar tests](mock-llm-sidebar.md) try single failures in a real LibreOffice.

## What is broken, and what stays real

| Area | Real | Pretend | Test file |
|---|---|---|---|
| Python child | the worker manager, the pipes, the child process | nothing; the test kills the child | `tests/scripting/test_killed_child_orders.py` |
| Harper | `HarperRuntime`, its pipes, restarts | a small harper-ls | `tests/writer/locale/test_harper_orders.py` |
| MCP server | the HTTP server, the protocol, the document gates, the main-thread queue | two documents and five tools; rude clients on raw sockets | `tests/mcp_server/test_mcp_server_orders.py` |
| MCP client | the connection, sessions, circuit breaker | a server that drops, hangs, restarts and forgets | `tests/mcp_client/test_mcp_client_orders.py` |
| Reading aloud | `tts_service`, the Kokoro worker, the endpoint code | one pretend engine behind Kokoro, Piper, the endpoint, the players and the system voices | `tests/audio/test_read_aloud_orders.py` |
| Speech input | the recorder process, the Whisper script, the voice downloads | a microphone, faster-whisper, a download server | `tests/audio/test_speech_input_orders.py` |
| Model requests | `LlmClient`, retries, pacing, sockets | a busy server that drops connections | `tests/framework/client/test_busy_server_orders.py` |
| Chat | Send, Stop, the tool loop, the drain | a history database that stops taking writes, tools that fail, odd tool calls | `tests/chatbot/test_chat_failure_orders.py` |
| Sub-agents | `run_smol_side_turn` in every sidebar mode | the model and three tools | `tests/chatbot/test_sub_agent_orders.py` |

A tenth part, the MCP port taken by another program while the server starts, stops and moves, was run once with a throwaway script.

## How it works

**A seed decides everything that can be decided**: who calls, when, what breaks, and when Stop is pressed. The chat part runs on the scheduler with pretend time, so a seed brings the same order back exactly. The others use real processes and real sockets. There a seed repeats the plan but not the exact moment, so a rare failure may need a few tries.

**Limits are made short.** A wait of 30 seconds becomes 1 or 2, so an order takes seconds.

**One pretend speech engine.** Kokoro, Piper and faster-whisper are Python packages, so a venv with a few pretend modules is enough to run our real worker scripts. The players and system voices are small programs on the `PATH`. They all ask one module what to do for the sentence at hand: work, be slow, hang, raise, crash, exit, print junk, or write nothing, an empty file or half a file. The "sound" is a text file with the names of the sentences, so the log of the players shows what was heard, in which order, and when it stopped.

## What is checked

- **Nothing runs twice.** Each script and each tool call counts its runs outside the process that may die. An outside tool can send a mail, so a repeated call matters more than a lost one.
- **The outcome is honest.** "OK" means it ran once and the answer is its own. If a tool may have run but its answer was lost, the error must say so. "Busy" means it didn't run.
- **There is always an end**: a result, or an error with a message, within a set time.
- **Stop works** within a fraction of a second, also in a retry wait or a stalled reply.
- **It recovers.** When the failures end, the next call works, without a visit to Settings.
- **Nothing is left over**: no process, temp file, lock or request.
- **The user is told** when something was left out or replaced.

`planted(...)` puts mistakes into the code to see that the checks notice them. That paid off here. The first version of the Python child test missed a planted mistake completely: a new child takes two seconds to start, and nearly every kill hit that start, where nothing can go wrong. Now the killer waits until a script has begun.

## What was run

On December 28, 2026, with the rough versions:

| Part | Size |
|---|---|
| Python child | 56 orders with 231 kills |
| Harper | 300 orders, and one bad sentence in LibreOffice 26.8 |
| MCP server | 500 orders, 13,600 requests |
| MCP client | 192 orders |
| Reading aloud | 280 orders of 2 to 4 replies |
| Speech input | 120 tries each of Whisper, the endpoint, recording and downloads |
| Model requests | 260 orders |
| MCP port taken | 218 orders |
| Chat with a failing history | 360 orders |
| Chat with failing tools and odd calls | 750 orders |
| Sub-agents | 1,600 turns |

The Python child, the MCP server, the retries, the recorder and the port handling held up. Some of what the rest found, as a record of what this is good for:

- After an outside MCP server lost its answer, the model read a plain failure and could do the same thing again.
- One sentence that crashed harper-ls came back forever, and the ones behind it were never checked.
- A download that broke off counted as whole, so a picture lost its lower part.
- A history that couldn't be written broke the chat in the middle of a turn.

Most false alarms came from the pretend side: a Stop that wasn't wired up as the app does it, a reply marked as replaced when none followed, a model that streamed text and then reported none.

## What isn't covered

- **Windows and macOS.** Their voices, players and way of killing processes are only covered by unit tests. The process tests are skipped there.
- **The phonemizer install.** Kokoro installs Misaki with pip for some languages. A pip that hangs or fails wasn't tried.
- **The engines themselves**, and how they sound.
- **The tunnel** of the MCP server.
- **Failures in a real LibreOffice.** Only the Harper case was tried there.

## Ideas for later

- `[eng S few]` Run the Harper case in LibreOffice over several checking passes. The test saw only the first pass, so what Writer does after a restart isn't confirmed.
- `[eng S few]` Keep a recording when its transcription fails or the microphone is unplugged. The file is fine in both cases, but it's thrown away.
- `[eng S few]` When the MCP port is taken as LibreOffice starts, the server stays off with only a log line. Try again a little later, or show it in the sidebar.
- `[eng M few]` Combine failures: the network drops while the history can't be written and a sub-agent runs.
- `[eng M few]` Put the MCP client and the model requests on the scheduler with a pretend socket. Then a seed repeats exactly, and thousands of orders fit into a minute.
- `[eng M few]` Full disk and read-only folders for the rest of the profile: settings, caches, memory and logs.
- `[eng S few]` Embeddings and vision children, with the same kills as the Python child.
